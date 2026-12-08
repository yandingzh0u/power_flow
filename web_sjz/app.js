'use strict';
const $ = id => document.getElementById(id);

const state = {
  dataset: null,
  snapshot: null,
  previewMeta: null,
  summary: null,
  run: null,
  task: null,
  selected: null,        // {kind: 'bus'|'line'|'trafo', idx, id}
  selectedDetail: null,
  color: 'partition',
  running: false,
  importing: false,
  source: '等待上传数据',
  phase: '等待上传数据',
  log: [],
  clientElapsedMs: null,
  overloadCursor: 0,
  elementPage: 0,
  partitionPage: 0,
  boundaryNodePage: 0,
  boundaryTiePage: 0,
  drawerOpen: false,
  drawerTab: 'detail',
};

let stream = null;
let timer = null;
let started = null;
let pendingLogRows = [];
let logFrame = null;
let previewAbort = null;
let detailAbort = null;

const fmt = (v, d = 2) => v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toLocaleString('zh-CN', { maximumFractionDigits: d });
const exp = v => v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toExponential(3);
const busTypeLabel = t => t === 'E' || t === 1 ? 'PV' : t === 'S' || t === 2 ? '平衡' : 'PQ';
const tieTypeLabel = k => k === 'main-dist' ? '主配联络' : k === 'dist-mg' ? '配微联络' : '配网域间';

function selectedSnapshot() {
  return state.dataset?.snapshots.find(s => s.id === state.snapshot) || null;
}

function partLabelById(id) {
  if (id == null) return '主网协调域';
  const p = trace.partIndex.get(id);
  return p?.display_name || `P${String(id).padStart(2, '0')}`;
}

// ── Initialize Native WebGL2 100k Engine ──────────────────────────────
const engine = new window.GridTopologyEngine($('topology'), $('topologyOverlay'), {
  onSelect(hit, isDouble) {
    state.selected = hit;
    $('clearHighlightBtn').hidden = !(engine.selectedPartIdx >= 0 || hit);
    openDrawer('detail');
    renderSelectionImmediate(hit);
    if (state.task && state.run) fetchElementDetail(hit);
  },
  onClear() {
    state.selected = null;
    state.selectedDetail = null;
    $('clearHighlightBtn').hidden = true;
    renderSelectionEmpty();
  },
  onStageChange(st, t, iterIdx, beat) {
    updateStageButtons(st);
    if (st === 1) {
      if (t >= 1 && !engine.g?.solved) {
        const snap = selectedSnapshot();
        stage(
          `拓扑已就绪 · ${snap ? snap.label : ''}`,
          `${fmt(engine.g?.n, 0)} 母线 · ${fmt(engine.g?.m, 0)} 支路 · 请点击「运行潮流校核」`
        );
        $('replayLabel').textContent = '① 拓扑预览完成 · 点击右上「运行潮流校核」开始求解';
      } else {
        $('replayLabel').textContent = '① 分层径向点亮中：主网正方形 → 边界 → 配网 → 微网五角星';
      }
    } else if (st === 2) {
      $('replayLabel').textContent = '② 2.2 加权分区演进：耦合权重扫描 → 选边切分 → 唯一图着色扩散';
      stage('② 分区演化动画', '耦合权重 → 选边切分闪烁 → 相邻高对比度着色');
    } else if (st === 3) {
      const f = trace.frames[iterIdx];
      const beatTxt = ['局部并行消元', '边界等值协调', '修正回传回代'][beat] || '';
      if ($('replaySlider') && trace.frames.length) $('replaySlider').value = Math.min(iterIdx, trace.frames.length - 1);
      $('replayLabel').textContent = f
        ? `③ 第 ${f.iteration ?? iterIdx + 1} 轮 · 共 ${trace.frames.length} 轮 · ${beatTxt} · 残差 ${exp(f.residual_mva)} MVA`
        : `③ 并行 Newton–Schur 三拍迭代 · ${beatTxt}`;
      stage(`③ 第 ${f?.iteration ?? iterIdx + 1} 轮 · ${beatTxt}`, f ? `最大残差 ${exp(f.residual_mva)} MVA` : '并行消元 → 边界协调 → 回代');
    } else if (st === 4) {
      pauseReplay();
      trace.viewing = false;
      const r = state.run;
      const ov = state.summary?.overload_count || 0;
      if ($('replaySlider') && trace.frames.length) $('replaySlider').value = trace.frames.length - 1;
      $('replayLabel').textContent = r
        ? `④ 稳态潮流 · ${r.iterations} 轮收敛 · 残差 ${exp(r.residual_mva)} MVA${ov ? ` · ${ov} 越限闪烁` : ''}`
        : '④ 稳态潮流';
      if (r && !state.running) {
        stage(
          r.partition_failed > 0 ? '全网收敛 · 部分分区未通过' : '本次潮流计算完成',
          `残差 ${exp(r.residual_mva)} MVA · ${r.iterations} 轮${ov ? ` · ${ov} 个越限` : ''}`,
          r.partition_failed > 0
        );
      }
    }
  },
  onStageTick(st, t, iterIdx, beat) {
    if (st === 2) {
      if (t < 0.32) $('replayLabel').textContent = '② 切网步骤 1 · 评估支路耦合度与候选边界节点';
      else if (t < 0.62) $('replayLabel').textContent = `② 切网步骤 2 · 锁定边界节点并切断 ${fmt(engine.g?.cutEdges?.length || 0, 0)} 条跨区联络`;
      else $('replayLabel').textContent = `② 切网步骤 3 · ${fmt(engine.g?.partCount || 0, 0)} 个计算域逐块独立着色`;
    } else if (st === 3) {
      const f = trace.frames[iterIdx];
      const beatTxt = ['① 局部消元', '② 边界协调', '③ 修正回代'][beat] || '';
      if ($('replaySlider') && trace.frames.length) $('replaySlider').value = Math.min(iterIdx, trace.frames.length - 1);
      if (f) {
        $('replayLabel').textContent = `③ 第 ${f.iteration ?? iterIdx + 1} 轮 · 共 ${trace.frames.length} 轮 · ${beatTxt} · 残差 ${exp(f.residual_mva)} MVA`;
      }
    }
  },
});

// ── Drawer Management ─────────────────────────────────────────────────
function openDrawer(tab = null) {
  if (tab) state.drawerTab = tab;
  state.drawerOpen = true;
  $('sideDrawer').classList.remove('is-collapsed');
  $('drawerToggleBtn').classList.add('active');
  $('drawerToggleBtn').setAttribute('aria-expanded', 'true');
  syncDrawerTabs();
  setTimeout(() => engine.resize(), 220);
}

function closeDrawer() {
  state.drawerOpen = false;
  $('sideDrawer').classList.add('is-collapsed');
  $('drawerToggleBtn').classList.remove('active');
  $('drawerToggleBtn').setAttribute('aria-expanded', 'false');
  setTimeout(() => engine.resize(), 220);
}

function syncDrawerTabs() {
  document.querySelectorAll('.dtab').forEach(b => b.classList.toggle('active', b.dataset.dtab === state.drawerTab));
  document.querySelectorAll('.drawer-body').forEach(p => p.classList.toggle('active', p.id === `dpanel-${state.drawerTab}`));
}

// ── Logging ───────────────────────────────────────────────────────────
function flushLogs() {
  if (logFrame !== null) cancelAnimationFrame(logFrame);
  logFrame = null;
  if (!pendingLogRows.length) return;
  const box = $('log');
  const follow = box.scrollTop + box.clientHeight >= box.scrollHeight - 45;
  const frag = document.createDocumentFragment();
  for (const row of pendingLogRows) frag.appendChild(row);
  pendingLogRows = [];
  box.appendChild(frag);
  while (box.childElementCount > 800) box.firstElementChild.remove();
  if (follow) box.scrollTop = box.scrollHeight;
  $('logFollow').textContent = state.log.length > 800 ? '显示最近 800 条 · 下载含全部' : '自动跟随';
  $('logCount').textContent = state.log.length;
  $('logBadge').textContent = state.log.length;
}

function cleanUiText(s) {
  return String(s ?? '')
    .replace(/\s*\/\s*/g, ' · ')
    .replace(/[（(]/g, ' · ')
    .replace(/[）)]/g, '')
    .replace(/(\s*·\s*){2,}/g, ' · ')
    .replace(/^\s*·\s*|\s*·\s*$/g, '');
}

function addLog(message, kind = 'log', event = {}) {
  if (!message) return;
  const shown = cleanUiText(message);
  const record = { message: shown, kind, timestamp: event.timestamp || new Date().toISOString(), elapsed_ms: event.elapsed_ms };
  state.log.push(record);
  const row = document.createElement('div');
  const stamp = document.createElement('span');
  row.className = `log-row event-${kind}`;
  stamp.className = 'time';
  stamp.textContent = new Date(record.timestamp).toLocaleTimeString('zh-CN', { hour12: false })
    + (record.elapsed_ms != null ? ` +${(record.elapsed_ms / 1000).toFixed(2)}s` : '');
  row.append(stamp, document.createTextNode(shown));
  pendingLogRows.push(row);
  if (logFrame === null) logFrame = requestAnimationFrame(flushLogs);
}

function stage(text, sub = '', failed = false) {
  $('stageText').textContent = text;
  $('stageSub').textContent = sub;
  $('stageDot').className = `stage-dot${state.running ? ' running' : ''}${failed ? ' failed' : ''}`;
  state.phase = text;
  if ($('runPhase')) $('runPhase').textContent = text;
}

function origin(text, kind = '') {
  const el = $('resultOrigin');
  el.textContent = text;
  el.className = `origin-tag ${kind}`;
}

function fillMetrics(targetId, rows) {
  const root = $(targetId);
  if (!root) return;
  root.replaceChildren();
  for (const [label, value, wide] of rows) {
    const row = document.createElement('div');
    row.className = `detail-metric${wide ? ' wide' : ''}`;
    traceText(row, 'span', label);
    traceText(row, 'strong', value);
    root.appendChild(row);
  }
}

// ── Top Single-Line Status Strip Update ───────────────────────────────
function renderStatusStrip() {
  const meta = state.summary?.scenario || state.previewMeta;
  const snap = selectedSnapshot();
  const r = state.run;

  if (meta) {
    $('busKpi').textContent = fmt(meta.bus_count, 0);
    $('busSub').textContent = `总负荷 ${fmt(meta.load_mw, 2)} MW`;
    $('edgeKpi').textContent = `${fmt(meta.line_count, 0)} · ${fmt(meta.trafo_count, 0)}`;
    const ly = meta.layers || {};
    $('mainCount').textContent = fmt(ly.main_bus_count || 0, 0);
    $('interfaceCount').textContent = fmt(ly.interface_trafo_count || 0, 0);
    $('distributionCount').textContent = fmt(ly.distribution_bus_count || 0, 0);
    $('microCount').textContent = fmt(meta.microgrids?.length ?? ly.microgrid_interface_count ?? 0, 0);
  } else if (snap) {
    $('busKpi').textContent = fmt(snap.bus_count, 0);
    $('busSub').textContent = '加载拓扑中…';
    $('edgeKpi').textContent = fmt(snap.branch_count, 0);
  } else {
    $('busKpi').textContent = '—';
    $('busSub').textContent = '等待导入 DAT';
    $('edgeKpi').textContent = '—';
    ['mainCount', 'interfaceCount', 'distributionCount', 'microCount'].forEach(id => $(id).textContent = '0');
  }

  if (state.summary && r) {
    const mt = state.summary.max_trafo_loading;
    const ml = state.summary.max_line_loading;
    const ov = state.summary.overload_count || 0;
    $('loadingKpi').textContent = mt != null ? `T ${fmt(mt, 1)}%` : ml != null ? `L ${fmt(ml, 1)}%` : '—';
    $('loadingSub').textContent = ml != null ? `L ${fmt(ml, 1)}%` : '无额定支路';
    $('jumpOverloadBtn').hidden = ov <= 0;
    $('overloadCountTxt').textContent = fmt(ov, 0);

    const q = state.summary.scenario.summary || {};
    $('partitionKpi').textContent = `${q.converged ?? 0} 域 · 共 ${q.parts ?? 0}`;
    $('partitionSub').textContent = r.algorithm === 'partitioned-nr'
      ? `${r.workers || 1} 线程 · ${r.boundary_iterations || r.iterations} 轮`
      : `${r.iterations} 轮全网求解`;
  } else {
    $('loadingKpi').textContent = '—';
    $('loadingSub').textContent = meta ? '待运行计算' : '线路与变分别统计';
    $('jumpOverloadBtn').hidden = true;
    $('partitionKpi').textContent = '—';
    $('partitionSub').textContent = meta ? '点击「运行」划分' : '主配微协同';
  }

  const hasResult = !!state.run;
  $('exportBtn').disabled = !hasResult;
  $('exportBtn').classList.toggle('is-ready', hasResult);
  if ($('exportAnalysisBtn')) {
    $('exportAnalysisBtn').disabled = !hasResult;
    $('exportAnalysisBtn').classList.toggle('is-ready', hasResult);
  }

  $('mapEmpty').hidden = !!engine.g;
  if (!engine.g) {
    $('mapEmptyTitle').textContent = state.dataset ? '请选择运行断面时刻' : '请导入 DAT 潮流算例文件';
    $('mapEmptyDesc').textContent = state.dataset
      ? '在顶部选择计算时刻后，立即呈现全量 WebGL2 拓扑'
      : '支持 2,000 至 100,000+ 节点全量同屏 WebGL2 渲染 · 导入后即刻呈现拓扑，无需等待求解';
  }
}

// ── Element & Partition Selection Drawer ──────────────────────────────
function renderSelectionEmpty() {
  $('detailTitle').textContent = '节点与元件状态';
  $('detailTag').textContent = '等待选择';
  $('detailEmpty').hidden = false;
  $('detailGrid').hidden = true;
  $('flyPartBtn').hidden = true;
  $('detailUpdated').textContent = `状态来源：${state.source}`;
  $('partitionTrace').textContent = '点击配网或微网节点，查看所属计算域、相邻分区、工作线程、残差及跨区联络有功无功。';
}

function renderSelectionImmediate(hit) {
  const g = engine.g;
  if (!g || !hit) { renderSelectionEmpty(); return; }
  $('detailEmpty').hidden = true;
  $('detailGrid').hidden = false;
  $('detailUpdated').textContent = `${state.source} · ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`;

  if (hit.kind === 'bus') {
    const i = hit.idx;
    const layer = g.busLayer[i];
    const fl = g.busFlags[i];
    const pi = g.partIdx[i];
    const isPcc = (fl & window.GMSS_FLAGS.BUS_FLAG_PCC) !== 0;
    $('detailTitle').textContent = g.busNames[i] || `母线 #${i + 1}`;
    $('detailTag').textContent = layer === 2 ? '★ 微网母线' : isPcc ? '◆ 微网 PCC' : layer === 0 ? '■ 主网母线' : '● 配网母线';
    const partName = pi >= 0 ? g.partNames[pi] : (layer === 0 ? '主网协调域' : '待求解分区');
    const roleTxt = layer === 0 ? '主网协调变量' : (fl & (window.GMSS_FLAGS.BUS_FLAG_BOUNDARY | window.GMSS_FLAGS.BUS_FLAG_HAS_TIE)) ? '分区边界节点' : '分区内部节点';
    const rows = [
      ['母线编号与电压', `#${i + 1} · ${fmt(g.busKv[i], 3)} kV · ${busTypeLabel(g.busType[i])}`],
      ['所属计算域', partName],
      ['求解角色', roleTxt],
      ['负荷与发电', `${fmt(g.busLoad[i], 3)} · ${fmt(g.busSgen[i], 3)} MW`],
      ['电压幅值', g.vm && Number.isFinite(g.vm[i]) ? `${fmt(g.vm[i], 6)} pu` : '待运行'],
      ['电压相角', g.va && Number.isFinite(g.va[i]) ? `${fmt(g.va[i], 4)}°` : '待运行'],
      ['有功净注入', g.busP && Number.isFinite(g.busP[i]) ? `${fmt(g.busP[i], 4)} MW` : '待运行'],
      ['无功净注入', g.busQ && Number.isFinite(g.busQ[i]) ? `${fmt(g.busQ[i], 4)} Mvar` : '待运行'],
    ];
    fillMetrics('detailGrid', rows);
    renderLocalPartitionHint(pi);
  } else {
    const ei = hit.idx;
    const u = g.edgeFrom[ei], v = g.edgeTo[ei];
    const isT = g.edgeKind[ei] === 1;
    const ld = g.edgeLoading ? g.edgeLoading[ei] : NaN;
    $('detailTitle').textContent = `${isT ? 'TRAFO' : 'LINE'}-${g.edgeId[ei]}`;
    $('detailTag').textContent = (Number.isFinite(ld) && ld > 100) ? '⚠ 越限支路' : (isT ? '变压器 T' : '线路 L');
    const rows = [
      ['起点母线', `${g.busNames[u]} · ${fmt(g.busKv[u], 2)} kV`],
      ['终点母线', `${g.busNames[v]} · ${fmt(g.busKv[v], 2)} kV`],
      ['电流负载率', Number.isFinite(ld) ? `${fmt(ld, 2)} %` : '—'],
      ['额定容量', Number.isFinite(g.edgeRate[ei]) ? `${fmt(g.edgeRate[ei], 3)} MVA` : '未设'],
      ['首端有功无功', g.edgeP && Number.isFinite(g.edgeP[ei]) ? `${fmt(g.edgeP[ei], 3)} MW · ${fmt(g.edgeQ[ei], 3)} Mvar` : '待运行'],
      ['末端有功无功', g.edgePTo && Number.isFinite(g.edgePTo[ei]) ? `${fmt(g.edgePTo[ei], 3)} MW · ${fmt(g.edgeQTo[ei], 3)} Mvar` : '待运行'],
      ['DAT 来源行号', `第 ${g.edgeId[ei]} 行`],
      ['耦合权重', `${fmt(g.edgeWeight[ei] * 100, 1)} %`],
    ];
    fillMetrics('detailGrid', rows);
    const pa = g.partIdx[u], pb = g.partIdx[v];
    renderLocalPartitionHint(pa >= 0 ? pa : pb);
  }
}

function renderLocalPartitionHint(pi) {
  const root = $('partitionTrace');
  root.replaceChildren();
  const g = engine.g;
  if (!g?.solved) {
    $('flyPartBtn').hidden = true;
    root.textContent = '当前为导入预览模式。点击顶部「运行潮流校核」后，将展示该节点所属计算域的完整着色高亮与边界交换有功无功。';
    return;
  }
  if (pi == null || pi < 0 || pi >= g.partCount) {
    $('flyPartBtn').hidden = true;
    root.textContent = '主网协调域节点 · 由边界协调器与所有分区 Schur 等值方程联立统一求解。';
    return;
  }
  $('flyPartBtn').hidden = false;
  $('flyPartBtn').onclick = () => engine.flyToPartition(pi, true);

  const p = document.createElement('p');
  const sw = document.createElement('i');
  sw.className = 'part-swatch';
  sw.style.background = g.partColors[pi] || '#38bdf8';
  p.append(sw, `${g.partNames[pi]} · ${g.partTypes[pi] === 'microgrid' ? '微网计算域' : '配网计算域'} · ${fmt(g.partBusCounts[pi], 0)} 节点`);
  root.append(p);

  const ties = engine.partTieEdges[pi] || [];
  traceText(root, 'div', `已高亮整区全部节点与支路及 ${ties.length} 条金色跨区联络线 · 正在加载精确迭代明细…`, 'trace-note');
}

async function fetchElementDetail(hit) {
  if (!state.task || !hit) return;
  if (detailAbort) detailAbort.abort();
  detailAbort = new AbortController();
  try {
    const res = await fetch(
      `/api/runs/${state.task}/element?kind=${encodeURIComponent(hit.kind)}&id=${encodeURIComponent(hit.id)}`,
      { signal: detailAbort.signal, cache: 'no-store' }
    );
    if (!res.ok) return;
    const data = await res.json();
    if (!state.selected || state.selected.kind !== hit.kind || state.selected.id !== hit.id) return;
    state.selectedDetail = data;
    renderFullElementDetail(data);
  } catch (err) {
    if (err.name !== 'AbortError') console.warn('element detail error:', err);
  }
}

function renderFullElementDetail(data) {
  const item = data.item;
  if (data.kind === 'bus') {
    const nbs = [...(item.neighbor_partition_ids || []).map(partLabelById), ...(item.has_main_interface ? ['主网'] : [])].join('、') || '无跨区连接';
    const rows = [
      ['母线编号与电压', `#${item.id} · ${fmt(item.kv, 3)} kV · ${busTypeLabel(item.type)}`],
      ['所属计算域', item.partition_id ? partLabelById(item.partition_id) : '主网协调域'],
      ['求解角色', item.solver_role === 'coordinator' ? '主网协调变量' : item.is_boundary ? '分区边界节点' : '分区内部节点'],
      ['相邻计算域', nbs],
      ['电压幅值', `${fmt(item.vm, 6)} pu`],
      ['电压相角', `${fmt(item.va, 5)}°`],
      ['有功净注入', `${fmt(item.p, 4)} MW`],
      ['无功净注入', `${fmt(item.q, 4)} Mvar`],
      ['负荷有功无功', `${fmt(item.load_mw, 3)} MW · ${fmt(item.load_q_mvar, 3)} Mvar`],
      ['发电与光伏', `${fmt(item.sgen_mw, 3)} MW`],
    ];
    if (item.microgrid_name) rows.push(['关联微网', item.microgrid_name, true]);
    if (item.merged_group_count > 1) rows.push(['理想连接合并数', String(item.merged_group_count)]);
    fillMetrics('detailGrid', rows);
  } else {
    const isT = data.kind === 'trafo';
    const rows = [
      ['起点母线', `${item.from_name} · ${fmt(item.from_kv, 2)} kV`],
      ['终点母线', `${item.to_name} · ${fmt(item.to_kv, 2)} kV`],
      ['电流负载率', `${fmt(item.loading, 3)} %`],
      ['视在容量比', `${fmt(item.apparent_power_loading_percent, 3)} %`],
      ['首端有功', `${fmt(item.p, 4)} MW`],
      ['首端无功', `${fmt(item.q, 4)} Mvar`],
      ['末端有功', `${fmt(item.p_to, 4)} MW`],
      ['末端无功', `${fmt(item.q_to, 4)} Mvar`],
      ['额定容量', `${fmt(item.rate_mva, 3)} MVA`],
      ['设备基准与倍率', `${fmt(item.impedance_base_mva)} MVA · ${fmt(item.impedance_scale)}×`],
      ['电阻与电抗 · 系统 pu', `${fmt(item.r_pu, 6)} · ${fmt(item.x_pu, 6)}`, true],
      ['DAT 来源行号', `第 ${item.source_line} 行${isT && item.tap ? ` · 变比 ${fmt(item.tap, 4)}` : ''}`, true],
    ];
    fillMetrics('detailGrid', rows);
  }

  const root = $('partitionTrace');
  root.replaceChildren();
  const pd = data.partition;
  if (!pd) {
    $('flyPartBtn').hidden = true;
    root.textContent = '主网协调域节点 · 由边界协调器统一联立求解，无独立内部消元子块。';
    return;
  }
  const pIdx = engine.g?.partIds?.indexOf(pd.id) ?? -1;
  $('flyPartBtn').hidden = pIdx < 0;
  if (pIdx >= 0) $('flyPartBtn').onclick = () => engine.flyToPartition(pIdx, true);

  const head = document.createElement('p');
  const sw = document.createElement('i');
  sw.className = 'part-swatch';
  sw.style.background = pd.color || '#38bdf8';
  const nbList = [...(pd.neighbors || []), ...(pd.has_main_interface ? ['主网'] : [])].join('、') || '无';
  head.append(sw, `${pd.display_name} · ${pd.subsystem_type === 'microgrid' ? '微网域' : '配网域'} · ${fmt(pd.bus_count, 0)} 节点`);
  root.append(head);

  const m = pd.last_measurement;
  const grid = traceText(root, 'div', '', 'trace-metrics');
  for (const txt of [
    `状态：${pd.converged ? '✓ 收敛' : pd.converged === false ? '✕ 未收敛' : '—'}`,
    `方程残差 ${exp(pd.max_equation_residual_mva)} MVA`,
    `自身边界 ${fmt(pd.boundary_internal_count, 0)} 节点`,
    `邻区：${nbList}`,
    `工作线程 #${m?.worker_id ?? '—'} · 消元 ${fmt(m?.local_ms, 3)} ms`,
    `末轮 ΔV ${exp(m?.delta_vm_pu)} pu`,
  ]) traceText(grid, 'span', txt);

  if (pd.ties?.length) {
    const scroll = traceText(root, 'div', '', 'trace-scroll');
    const tbl = traceText(scroll, 'table', '');
    const thr = tbl.createTHead().insertRow();
    ['联络与邻区', '首端有功无功', '负载率'].forEach(h => traceText(thr, 'th', h));
    const tb = tbl.createTBody();
    for (const t of pd.ties) {
      const tr = tb.insertRow();
      traceText(tr, 'td', `${t.from_name}→${t.to_name} · ${t.neighbor}`);
      traceText(tr, 'td', `${fmt(t.p, 2)} · ${fmt(t.q, 2)}`);
      const lc = traceText(tr, 'td', t.loading == null ? '—' : `${fmt(t.loading, 1)}%`);
      if (t.loading > 100) lc.style.color = '#ff7080';
      tr.onclick = () => locateElement(t.kind, t.id, true);
    }
    traceText(root, 'div', `P: MW, Q: Mvar · 显示 ${pd.ties.length} 条跨区联络，点击即可定位。`, 'trace-note');
  }

  if (pd.history?.length) {
    const det = traceText(root, 'details', '');
    traceText(det, 'summary', `逐轮收敛轨迹 · ${pd.history.length} 轮`);
    for (const h of pd.history) {
      traceText(det, 'div', `第 ${h.iteration} 轮：${exp(h.residual_mva)} MVA · ΔV ${exp(h.delta_vm_pu)} · Δθ ${exp(h.delta_va_deg)}°`);
    }
  }
}

function locateElement(kind, id, fly = true) {
  if (!engine.g) return;
  let hit = null;
  if (kind === 'bus') {
    const idx = Number(id) - 1;
    if (idx >= 0 && idx < engine.g.n) hit = { kind: 'bus', idx, id: Number(id) };
  } else {
    const idx = engine.g.edgeIdMap?.get(`${kind}:${id}`);
    if (idx !== undefined) hit = { kind, idx, id: Number(id) };
  }
  if (!hit) return;
  activateTab('topology');
  state.selected = hit;
  engine.setSelection(hit.kind, hit.idx, true);
  $('clearHighlightBtn').hidden = false;
  if (fly) {
    if (hit.kind === 'bus') engine.flyToBus(hit.idx, true);
    else engine.flyToEdge(hit.idx, true);
  }
  openDrawer('detail');
  renderSelectionImmediate(hit);
  if (state.task && state.run) fetchElementDetail(hit);
}

// ── API Helpers ───────────────────────────────────────────────────────
async function api(path, options = {}) {
  const { timeoutMs = 25000, ...req } = options;
  const controller = new AbortController();
  const to = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, { ...req, signal: controller.signal, cache: 'no-store' });
    let data;
    try { data = await response.json(); }
    catch (err) {
      if (err.name === 'AbortError') throw err;
      throw new Error('计算服务未启动，或当前端口仅提供静态网页');
    }
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  } catch (err) {
    if (err.name === 'AbortError') throw new Error('计算服务响应超时，请确认本地服务已启动');
    throw err;
  } finally {
    clearTimeout(to);
  }
}

// ── Instant Binary Topology Preview on Import / Snapshot Select ───────
async function loadSnapshotPreview(datasetId, snapshotId) {
  if (previewAbort) previewAbort.abort();
  previewAbort = new AbortController();
  const snap = selectedSnapshot();
  stage(`正在加载 ${snap?.label || ''} 全网拓扑…`, `${fmt(snap?.bus_count, 0)} 母线 · 生成分散布局与 WebGL 缓冲`);
  const t0 = performance.now();
  try {
    const res = await fetch(
      `/api/datasets/${encodeURIComponent(datasetId)}/snapshots/${encodeURIComponent(snapshotId)}/preview.bin`,
      { signal: previewAbort.signal, cache: 'no-store' }
    );
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try { msg = (await res.json()).error || msg; } catch (_) {}
      throw new Error(msg);
    }
    const buf = await res.arrayBuffer();
    if (state.dataset?.id !== datasetId || state.snapshot !== snapshotId) return;
    const header = engine.loadPreview(buf);
    state.previewMeta = header;
    state.source = 'DAT 导入预览 · 尚未求解';
    const dt = performance.now() - t0;
    $('stBtn1').disabled = false;
    updateStageButtons(1);
    renderStatusStrip();
    renderSelectionEmpty();
    addLog(
      `拓扑预览已加载：${fmt(header.bus_count, 0)} 母线、${fmt(header.line_count, 0)} 线路、${fmt(header.trafo_count, 0)} 变压器`
      + ` · 后端布局 ${fmt(header.layout_ms, 1)} ms${header.layout_cache_hit ? ' · 命中缓存' : ''} · 端到端 ${fmt(dt, 0)} ms。请手动点击「运行潮流校核」。`,
      'completed'
    );
    origin(`${state.dataset.label} · ${snap?.label || ''} · 拓扑已加载`);
  } catch (err) {
    if (err.name === 'AbortError') return;
    stage('拓扑预览加载失败', err.message, true);
    addLog(`拓扑预览失败：${err.message}`, 'failed');
  }
}

function renderDataset() {
  const ds = state.dataset, snap = selectedSnapshot();
  $('datasetInfoBtn').disabled = !ds;
  $('snapshotGroup').hidden = !ds || ds.snapshots.length <= 1;
  $('datasetComposition').hidden = !ds;
  $('dataUsageNote').hidden = !ds;
  $('fileList').replaceChildren();
  $('snapshotChoices').replaceChildren();
  $('datasetComposition').replaceChildren();

  if (!ds) {
    $('folderName').textContent = '尚未上传';
    $('folderSummary').textContent = '请选择 DAT 文件或压缩包，每次上传作为一套数据集';
    $('fileCount').textContent = '0 项';
    return;
  }
  const c = ds.summary;
  $('folderName').textContent = ds.label;
  $('folderSummary').textContent = `已上传数据集 · ${ds.label} · 共 ${c.file_count} 个文件`;
  for (const [label, val] of [
    ['运行断面 DAT', c.snapshot_count],
    ['10kV 馈线表', c.feeder_file_count],
    ['馈线目录', c.catalog_file_count],
    ['配套表', c.supplement_file_count],
  ]) {
    if (val) traceText($('datasetComposition'), 'span', `${label} ${val} 份`);
  }
  $('fileCount').textContent = `${ds.files.length} 项`;
  for (const f of ds.files) {
    const li = traceText($('fileList'), 'li', `${f.role} · ${cleanUiText(f.path)} · ${fmt(f.size_bytes / 1024, 1)} KiB`);
    const u = f.kind === 'snapshot'
      ? (snap?.relative_path === f.path ? '本次求解输入' : snap ? '本次未选用' : '待选择')
      : '原字节保留 · 未参与求解';
    traceText(li, 'div', u, 'file-usage');
  }
  for (const item of ds.snapshots) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = `snapshot-option${item.id === state.snapshot ? ' active' : ''}`;
    btn.setAttribute('aria-pressed', String(item.id === state.snapshot));
    traceText(btn, 'strong', item.label);
    btn.title = `${item.filename} · ${fmt(item.bus_count, 0)} 母线 · ${fmt(item.branch_count, 0)} 支路`;
    btn.onclick = () => changeSnapshot(item.id);
    btn.disabled = state.running || state.importing;
    $('snapshotChoices').append(btn);
  }
  $('snapshotHint').textContent = snap
    ? `当前断面：${snap.label} · ${snap.filename} · ${fmt(snap.bus_count, 0)} 母线 · ${fmt(snap.branch_count, 0)} 支路`
    : '请在顶部选择计算时刻。';
  $('datasetNote').textContent = `当前数据集：${ds.label} · T 卡阻抗按 100 MVA 假设，L 卡采用文件系统基准`;
}

function changeSnapshot(id) {
  if (!state.dataset || state.running || (id != null && !state.dataset.snapshots.some(s => s.id === id))) return;
  resetTrace();
  state.snapshot = id;
  state.run = null;
  state.summary = null;
  state.previewMeta = null;
  state.task = null;
  state.selected = null;
  state.selectedDetail = null;
  state.overloadCursor = 0;
  state.elementPage = state.partitionPage = state.boundaryNodePage = state.boundaryTiePage = 0;
  $('search').value = '';
  $('clearHighlightBtn').hidden = true;
  started = null;
  state.clientElapsedMs = null;
  $('timingBtn').disabled = true;
  $('timingDialog').close();
  $('timeKpi').textContent = '—';
  $('timeSub').textContent = '待运行';
  $('runElapsed').textContent = '0.000 s';
  $('workerStatus').textContent = 'CPU 资源在运行时自动识别';
  engine.clear();
  renderDataset();
  disableControls(state.importing);
  renderStatusStrip();
  renderSelectionEmpty();
  const snap = selectedSnapshot();
  if (snap) {
    addLog(`选中断面：${state.dataset.label} · ${snap.label} · ${snap.filename}`);
    loadSnapshotPreview(state.dataset.id, snap.id);
  } else {
    stage('数据集已导入', '请在顶部选择一个计算时刻，立即加载全网拓扑');
    origin(`${state.dataset.label} · 待选时刻`);
  }
}

// ── File Upload ───────────────────────────────────────────────────────
function transferSize(bytes) {
  return bytes < 1024 ** 2 ? `${(bytes / 1024).toFixed(1)} KiB` : `${(bytes / 1024 ** 2).toFixed(2)} MiB`;
}

function setUploadStatus(phase, title, detail, percent = null) {
  const bar = $('uploadStatus');
  bar.hidden = false;
  bar.dataset.phase = phase;
  $('uploadStage').textContent = title;
  $('uploadDetail').textContent = detail;
  if (percent === null) $('uploadProgress').removeAttribute('value');
  else $('uploadProgress').value = Math.max(0, Math.min(100, percent));
  $('uploadPercent').textContent = phase === 'failed' ? '失败' : percent === null ? '识别中' : `${Math.floor(percent)}%`;
}

function uploadDataset(body, path = '/api/datasets/import', archive = false) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', path);
    xhr.responseType = 'json';
    xhr.timeout = 120000;
    xhr.setRequestHeader('Content-Type', archive ? 'application/octet-stream' : 'application/json');
    xhr.upload.onprogress = ev => {
      const d = ev.lengthComputable ? `${transferSize(ev.loaded)} · 共 ${transferSize(ev.total)}` : transferSize(ev.loaded);
      setUploadStatus('uploading', '正在上传算例', d, ev.lengthComputable ? (ev.loaded / ev.total) * 100 : null);
    };
    xhr.upload.onload = () => setUploadStatus('recognizing', '正在校验识别 DAT', '服务端解析卡片并保留原字节');
    xhr.onload = () => {
      if (xhr.status < 200 || xhr.status >= 300) {
        reject(new Error(xhr.response?.error || `HTTP ${xhr.status}`));
        return;
      }
      if (!xhr.response?.dataset?.snapshots?.length) {
        reject(new Error('服务端未返回有效断面'));
        return;
      }
      resolve(xhr.response);
    };
    xhr.onerror = () => reject(new Error('上传连接中断'));
    xhr.ontimeout = () => reject(new Error('上传或识别超时'));
    setUploadStatus('uploading', '正在上传算例', '建立连接', 0);
    xhr.send(body);
  });
}

async function importFiles(event) {
  if (!event.target.files.length) return;
  if (state.running || state.importing) { event.target.value = ''; return; }
  state.importing = true;
  disableControls(true);
  try {
    const picked = [...event.target.files];
    const isArchive = picked.length === 1 && /\.(zip|tar|tar\.gz|tgz)$/i.test(picked[0].name);
    const files = isArchive ? picked : picked.filter(f => /\.(dat|xls|xlsx)$/i.test(f.name));
    if (!isArchive && !files.some(f => /\.dat$/i.test(f.name))) throw new Error('请选择有效的 .dat 文件或压缩包');
    if (files.length > 500) throw new Error('文件数量超过 500 个');
    if (files.reduce((n, f) => n + f.size, 0) > 32 * 1024 ** 2 || (!isArchive && files.some(f => f.size > 16 * 1024 ** 2))) {
      throw new Error('上传总大小限 32 MiB，单文件限 16 MiB');
    }
    setUploadStatus('preparing', '准备文件', `共 ${files.length} 个`);
    await new Promise(requestAnimationFrame);
    const payload = [];
    const rootName = files.length === 1 ? files[0].name.replace(/\.dat$/i, '') : `多断面_${files.length}文件`;
    for (const file of isArchive ? [] : files) {
      setUploadStatus('preparing', '读取文件', `${file.name}`);
      const bytes = new Uint8Array(await file.arrayBuffer());
      let raw = '';
      for (let i = 0; i < bytes.length; i += 16384) raw += String.fromCharCode(...bytes.subarray(i, i + 16384));
      payload.push({ path: file.webkitRelativePath || `${rootName}/${file.name}`, content: btoa(raw) });
    }
    const res = isArchive
      ? await uploadDataset(files[0], `/api/datasets/import-archive?name=${encodeURIComponent(files[0].name)}`, true)
      : await uploadDataset(JSON.stringify({ files: payload }));
    state.dataset = res.dataset;
    // Auto-select first snapshot if single DAT so topology displays immediately!
    const autoId = state.dataset.snapshots.length === 1 ? state.dataset.snapshots[0].id : state.dataset.snapshots[0].id;
    changeSnapshot(autoId);
    setUploadStatus('completed', '导入完成', `${state.dataset.label} · ${state.dataset.snapshots.length} 个断面`, 100);
    setTimeout(() => { if ($('uploadStatus').dataset.phase === 'completed') $('uploadStatus').hidden = true; }, 2600);
  } catch (err) {
    setUploadStatus('failed', '导入失败', err.message, 0);
    addLog(`导入失败：${err.message}`, 'failed');
  } finally {
    state.importing = false;
    disableControls(false);
    event.target.value = '';
  }
}

// ── Solve Execution (Manual Click「运行潮流校核」) ────────────────────
function disableControls(locked) {
  const ready = !!selectedSnapshot();
  $('runBtn').disabled = locked || !ready;
  $('algorithmSelect').disabled = locked || !ready;
  $('uploadBtn').disabled = locked;
  if ($('emptyUploadBtn')) $('emptyUploadBtn').disabled = locked;
  document.querySelectorAll('.snapshot-option').forEach(b => b.disabled = locked);
}

function lockControls(locked) {
  disableControls(locked);
  $('runText').textContent = locked ? '正在求解…' : '运行潮流校核';
  $('runIcon').textContent = locked ? '◌' : '▶';
  $('runIcon').className = locked ? 'spinner' : '';
}

function updateElapsed() {
  if (!state.running || started === null) return;
  state.clientElapsedMs = performance.now() - started;
  $('timeKpi').textContent = `${(state.clientElapsedMs / 1000).toFixed(2)} s`;
  $('runElapsed').textContent = `${(state.clientElapsedMs / 1000).toFixed(3)} s`;
}

function timingBreakdown() {
  const r = state.run, t = r?.service_timing, total = state.clientElapsedMs;
  if (!t || total === null) return null;
  const safeTotal = Math.max(total, t.ready_ms);
  const backend = t.execution_ms + t.persistence_ms;
  return {
    total: safeTotal,
    backend,
    rows: [
      ['排队等待', t.queue_ms, '任务在服务器等待计算线程的时间'],
      ['数值求解', r.solver_ms, '求解结构准备、牛顿–舒尔迭代与遥测'],
      ['后端其他处理', Math.max(0, backend - r.solver_ms), '读取 DAT、建模、分区与结果组装持久化'],
      ['通信与页面渲染差额', Math.max(0, safeTotal - t.ready_ms), '事件流、二进制帧下载与 GPU 缓冲上传'],
    ],
  };
}

function renderTiming() {
  const timing = timingBreakdown();
  $('timingRows').replaceChildren();
  if (!timing) return;
  $('timingTotal').textContent = `${timing.total.toFixed(1)} ms`;
  for (const [label, ms, desc] of timing.rows) {
    const row = traceText($('timingRows'), 'div', '', 'timing-row');
    const head = traceText(row, 'div', '', 'timing-row-head');
    traceText(head, 'span', label);
    traceText(head, 'strong', `${ms.toFixed(1)} ms`);
    const bar = traceText(row, 'div', '', 'timing-bar');
    traceText(bar, 'i', '').style.width = `${Math.min(100, (ms / Math.max(timing.total, 0.1)) * 100)}%`;
    traceText(row, 'p', desc);
  }
  $('timingBackend').textContent = `后端处理 ${timing.backend.toFixed(1)} ms · 含数值求解 ${fmt(state.run?.solver_ms, 1)} ms`;
}

function finishRun() {
  flushLogs();
  updateElapsed();
  state.running = false;
  lockControls(false);
  if (timer) { clearInterval(timer); timer = null; }
  if (stream) { stream.close(); stream = null; }
}

function failRun(message) {
  engine.stopLiveMode();
  finishRun();
  addLog(message, 'failed');
  origin('本次计算失败', 'failed');
  stage('本次计算失败', message, true);
  $('timeSub').textContent = '计算失败';
}

async function run() {
  const snap = selectedSnapshot();
  if (!snap || state.running || state.importing) return;
  resetTrace();
  state.running = true;
  state.run = null;
  state.summary = null;
  state.task = null;
  state.overloadCursor = 0;
  state.clientElapsedMs = 0;
  started = performance.now();
  $('timingBtn').disabled = true;
  $('timingDialog').close();
  $('uploadStatus').hidden = true;
  $('jumpOverloadBtn').hidden = true;
  $('timeSub').textContent = '求解中…';
  lockControls(true);
  activateTab('topology');
  stage('正在提交计算任务', `${snap.label} · ${$('algorithmSelect').selectedOptions[0].textContent}`);
  origin('现场求解中');
  addLog(`提交任务：${state.dataset.label} · ${snap.label} · ${$('algorithmSelect').selectedOptions[0].textContent}`);
  timer = setInterval(updateElapsed, 70);

  // Immediately launch LIVE GPU coupling-weight radar scan while backend reads & partitions!
  if (engine.g) {
    $('clearHighlightBtn').hidden = true;
    engine.startLivePartitionScan();
    updateStageButtons(2);
    $('replayLabel').textContent = '② 分区中 · 识别弱耦合支路与边界节点…';
  } else {
    loadSnapshotPreview(state.dataset.id, snap.id).then(() => {
      if (state.running && engine.g) engine.startLivePartitionScan();
    });
  }

  try {
    const task = await api('/api/runs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        dataset_id: state.dataset.id,
        snapshot_id: state.snapshot,
        algorithm: $('algorithmSelect').value,
      }),
    });
    state.task = task.task_id;
    // Use compact=1 SSE so 100k networks stream instantaneously without a 25 MB inline JSON stall!
    stream = new EventSource(`/api/runs/${task.task_id}/events?compact=1`);
    stream.onmessage = async message => {
      if (!state.running || state.task !== task.task_id) return;
      try {
        const e = JSON.parse(message.data);
        if (e.message) addLog(e.message, e.type, e);
        if (e.type === 'network') {
          engine.setLivePartitionCut(e.partition_count || 0);
          updateStageButtons(2);
          $('replayLabel').textContent = `② 实时切网完成 · ${fmt(e.partition_count, 0)} 个计算域 · 启动并行求解`;
          stage('分区与结构准备完成', `${fmt(e.partition_count, 0)} 个计算域 · 启动并行迭代`);
        }
        if (e.type === 'phase') {
          const ph = phaseNames[e.stage] || e.stage;
          const beatIdx = e.stage === 'local-elimination' ? 0 : e.stage === 'boundary-coordination' ? 1 : 2;
          engine.setLiveSolvePhase(e.iteration, beatIdx, `第 ${e.iteration} 轮 · ${ph}`);
          updateStageButtons(3);
          $('replayLabel').textContent = `③ 实时求解 · 第 ${e.iteration} 轮 · ${ph}`;
          stage(`第 ${e.iteration} 轮 · ${ph}`, `${e.partition_count} 分区 · ${e.workers} 线程`);
        }
        if (e.type === 'iteration') {
          receiveCompactIteration(e);
          const coupled = e.stage === 'partition-schur';
          if (!coupled) {
            engine.setLiveSolvePhase(e.iteration, (e.iteration || 0) % 3, `全网求解 · 第 ${e.iteration} 轮`);
            updateStageButtons(3);
          }
          engine.pushLiveIteration(e.iteration, e.residual_mva);
          if (coupled) $('partitionKpi').textContent = `${e.converged_parts ?? 0} 域 · 共 ${e.partition_count ?? 0}`;
          stage(
            `${coupled ? '并行边界协调' : '全网求解'} · 第 ${e.iteration} 轮`,
            `最大残差 ${exp(e.residual_mva)} MVA`
          );
        }
        if (e.type === 'completed') {
          stream.close();
          stream = null;
          stage('正在装载二进制潮流结果…', '同步分区染色、能量流与越限闪烁标');
          const timeoutMs = (snap.bus_count > 20000) ? 60000 : 20000;
          const [binRes, summary] = await Promise.all([
            fetch(`/api/runs/${task.task_id}/binary`, { cache: 'no-store' }).then(r => {
              if (!r.ok) throw new Error(`binary HTTP ${r.status}`);
              return r.arrayBuffer();
            }),
            api(`/api/runs/${task.task_id}/summary`, { timeoutMs }),
          ]);
          if (state.task !== task.task_id) return;

          // If user hit Run before preview finished, fetch preview synchronously first
          if (!engine.g) {
            const pBuf = await fetch(
              `/api/datasets/${encodeURIComponent(state.dataset.id)}/snapshots/${encodeURIComponent(snap.id)}/preview.bin`,
              { cache: 'no-store' }
            ).then(r => r.arrayBuffer());
            state.previewMeta = engine.loadPreview(pBuf);
          }

          state.summary = summary;
          state.run = summary.run;
          state.source = '本次现场计算结果';
          syncTraceFromSummary(summary);
          finishRun();

          const timing = timingBreakdown();
          $('timingBtn').disabled = !timing;
          $('timeSub').textContent = `求解 ${fmt(state.run.solver_ms, 1)} ms`;
          renderStatusStrip();
          origin(`${summary.scenario.label} · 已收敛`, state.run.partition_failed > 0 ? 'failed' : 'live');

          // KPIs & Export JSON are ALREADY live immediately!
          // Play one brisk partition-color bloom (~0.8–1.1 s) into Stage ④ steady state (zero 6s stall!).
          engine.applyResult(binRes, 'bloom');
          const ovCnt = summary.overload_count || 0;
          stage(
            state.run.partition_failed > 0 ? '全网收敛 · 部分分区未通过' : '本次潮流计算完成',
            `残差 ${exp(state.run.residual_mva)} MVA · ${state.run.iterations} 轮${ovCnt ? ` · ${ovCnt} 个越限` : ''}`,
            state.run.partition_failed > 0
          );
          if (state.selected) {
            renderSelectionImmediate(state.selected);
            fetchElementDetail(state.selected);
          }
          if ($('view-analysis').classList.contains('active')) renderAnalysis();
        }
        if (e.type === 'failed') failRun(e.message || '计算失败');
      } catch (err) {
        failRun(`结果处理失败：${err.message}`);
      }
    };
    stream.onerror = () => {
      if (state.running) failRun('实时事件流中断，任务日志已保存在服务端。');
    };
  } catch (err) {
    failRun(`任务未能提交：${err.message}`);
  }
}

// ── Analysis Tab (Server-Paginated, Fast even for 100k!) ──────────────
const SVG_NS = 'http://www.w3.org/2000/svg';
function svgNode(tag, attrs = {}, text = '') {
  const n = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text) n.textContent = text;
  return n;
}
function chartEmpty(root, msg) {
  root.replaceChildren();
  traceText(root, 'div', msg, 'chart-empty');
}

function renderCharts() {
  const rRoot = $('residualChart'), lRoot = $('loadingChart');
  if (!rRoot || !lRoot) return;
  const frames = trace.frames.filter(f => Number.isFinite(Number(f.residual_mva)));
  if (!frames.length) {
    chartEmpty(rRoot, '运行潮流后显示每轮残差收敛曲线');
  } else {
    const vals = frames.map(f => Math.max(Number(f.residual_mva), 1e-12));
    const w = 640, h = 240, left = 58, right = 18, top = 18, bottom = 32;
    const svg = svgNode('svg', { viewBox: `0 0 ${w} ${h}` });
    const lo = Math.log10(Math.min(...vals)), hi = Math.log10(Math.max(...vals)), span = Math.max(hi - lo, 1);
    for (let i = 0; i < 4; i++) {
      const y = top + ((h - top - bottom) * i) / 3;
      const v = 10 ** (hi - (span * i) / 3);
      svg.append(svgNode('line', { x1: left, x2: w - right, y1: y, y2: y, class: 'chart-grid' }));
      svg.append(svgNode('text', { x: left - 8, y: y + 4, 'text-anchor': 'end', class: 'chart-axis' }, v.toExponential(1)));
    }
    const pts = vals.map((v, i) => [
      left + (w - left - right) * (frames.length === 1 ? 0.5 : i / (frames.length - 1)),
      top + ((h - top - bottom) * (hi - Math.log10(v))) / span,
    ]);
    svg.append(svgNode('line', { x1: left, x2: left, y1: top, y2: h - bottom, class: 'chart-axis-line' }));
    svg.append(svgNode('line', { x1: left, x2: w - right, y1: h - bottom, y2: h - bottom, class: 'chart-axis-line' }));
    svg.append(svgNode('polyline', { points: pts.map(p => p.join(',')).join(' '), class: 'chart-line' }));
    pts.forEach(([x, y]) => svg.append(svgNode('circle', { cx: x, cy: y, r: 4, class: 'chart-point' })));
    svg.append(svgNode('text', { x: left, y: h - 10, class: 'chart-axis' }, '第 1 轮'));
    svg.append(svgNode('text', { x: w - right, y: h - 10, 'text-anchor': 'end', class: 'chart-axis' }, `第 ${frames.at(-1).iteration ?? frames.length} 轮`));
    rRoot.replaceChildren(svg);
  }

  const ranked = (state.summary?.top_loading_branches || []).slice(0, 10);
  if (!ranked.length) {
    chartEmpty(lRoot, '运行潮流后显示设备电流负载率排行');
  } else {
    const w = 640, h = 240, left = 165, right = 48, top = 14, bottom = 26;
    const maxV = Math.max(100, ...ranked.map(e => Number(e.loading)));
    const barH = Math.min(16, (h - top - bottom) / ranked.length - 5);
    const svg = svgNode('svg', { viewBox: `0 0 ${w} ${h}` });
    [0, 50, 100].forEach(val => {
      const x = left + ((w - left - right) * val) / maxV;
      svg.append(svgNode('line', { x1: x, x2: x, y1: top, y2: h - bottom, class: 'chart-grid' }));
      svg.append(svgNode('text', { x, y: h - 7, 'text-anchor': 'middle', class: 'chart-axis' }, `${val}%`));
    });
    ranked.forEach((e, i) => {
      const y = top + i * ((h - top - bottom) / ranked.length) + 4;
      const bw = Math.max(2, ((w - left - right) * Number(e.loading)) / maxV);
      const lbl = `${e.name} · ${e.from_name}→${e.to_name}`;
      svg.append(svgNode('text', { x: left - 8, y: y + barH - 3, 'text-anchor': 'end', class: 'chart-label' }, lbl.length > 24 ? `${lbl.slice(0, 24)}…` : lbl));
      const rect = svgNode('rect', { x: left, y, width: bw, height: barH, rx: 3, class: Number(e.loading) > 100 ? 'chart-bar danger-bar' : 'chart-bar' });
      rect.onclick = () => locateElement(e.kind, e.id, true);
      svg.append(rect);
      svg.append(svgNode('text', { x: left + bw + 6, y: y + barH - 3, class: 'chart-value' }, `${fmt(e.loading, 1)}%`));
    });
    lRoot.replaceChildren(svg);
  }
}

function updatePager(key, total, page, pageSize) {
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const start = page * pageSize, end = Math.min(start + pageSize, total);
  $(`${key}PageInfo`).textContent = `共 ${fmt(total, 0)} 条 · 显示 ${total ? start + 1 : 0}–${end} · 第 ${page + 1} 页 · 共 ${pages} 页`;
  $(`${key}Prev`).disabled = page <= 0;
  $(`${key}Next`).disabled = page >= pages - 1;
  $(`${key}Prev`).hidden = $(`${key}Next`).hidden = pages <= 1;
}

async function fetchAnalysisTable(kind) {
  if (!state.task || !state.run) return;
  const pageSize = 80;
  if (kind === 'elements') {
    const q = $('elementSearch').value.trim();
    const res = await api(`/api/runs/${state.task}/table?kind=elements&page=${state.elementPage}&page_size=${pageSize}&q=${encodeURIComponent(q)}`);
    const tb = $('elementTable');
    tb.replaceChildren();
    for (const e of res.rows) {
      const tr = tb.insertRow();
      const vals = [e.kind === 'line' ? '线路 L' : '变压器 T', e.name, `${e.from_name} → ${e.to_name}`, fmt(e.rate_mva, 3), fmt(e.p, 3), fmt(e.q, 3), e.loading == null ? '—' : `${fmt(e.loading, 2)}%`];
      vals.forEach((v, i) => {
        const td = tr.insertCell();
        td.textContent = v;
        if (i === 6 && e.loading > 100) td.className = 'danger';
      });
      tr.onclick = () => locateElement(e.kind, e.id, true);
    }
    updatePager('element', res.total, res.page, pageSize);
  } else if (kind === 'boundary_nodes') {
    const q = $('boundaryNodeSearch').value.trim();
    const res = await api(`/api/runs/${state.task}/table?kind=boundary_nodes&page=${state.boundaryNodePage}&page_size=${pageSize}&q=${encodeURIComponent(q)}`);
    const tb = $('boundaryNodeTable');
    tb.replaceChildren();
    for (const b of res.rows) {
      const tr = tb.insertRow();
      for (const v of [`${b.name} · #${b.id}`, fmt(b.kv, 3), busTypeLabel(b.type), b.domain, b.neighbors, String(b.tie_count), fmt(b.vm, 5), fmt(b.va, 3)]) {
        tr.insertCell().textContent = v;
      }
      tr.onclick = () => locateElement('bus', b.id, true);
    }
    updatePager('boundaryNode', res.total, res.page, pageSize);
  } else if (kind === 'boundary_ties') {
    const q = $('boundaryTieSearch').value.trim();
    const tt = $('boundaryTieType').value || 'all';
    const res = await api(`/api/runs/${state.task}/table?kind=boundary_ties&page=${state.boundaryTiePage}&page_size=${pageSize}&q=${encodeURIComponent(q)}&tie_type=${encodeURIComponent(tt)}`);
    const tb = $('boundaryTieTable');
    tb.replaceChildren();
    for (const e of res.rows) {
      const tr = tb.insertRow();
      const cells = [e.kind === 'line' ? '线路 L' : '变压器 T', e.name, `${e.from_name} ${fmt(e.from_kv, 2)}kV → ${e.to_name} ${fmt(e.to_kv, 2)}kV`, `${e.from_domain} ↔ ${e.to_domain}`, '', fmt(e.p, 3), fmt(e.q, 3), e.loading == null ? '—' : `${fmt(e.loading, 2)}%`];
      cells.forEach((v, i) => {
        const td = tr.insertCell();
        if (i === 4) traceText(td, 'span', tieTypeLabel(e.tie_kind), `tie-badge tie-${e.tie_kind}`);
        else { td.textContent = v; if (i === 7 && e.loading > 100) td.className = 'danger'; }
      });
      tr.onclick = () => locateElement(e.kind, e.id, true);
    }
    updatePager('boundaryTie', res.total, res.page, pageSize);
  }
}

function renderPartitionTable() {
  const parts = state.summary?.scenario?.partitions || [];
  const tb = $('partitionTable');
  tb.replaceChildren();
  const pageSize = 100;
  const pages = Math.max(1, Math.ceil(parts.length / pageSize));
  state.partitionPage = Math.max(0, Math.min(state.partitionPage, pages - 1));
  const chunk = parts.slice(state.partitionPage * pageSize, (state.partitionPage + 1) * pageSize);
  for (const p of chunk) {
    const tr = tb.insertRow();
    const c0 = tr.insertCell();
    const sw = document.createElement('i');
    sw.className = 'part-swatch';
    sw.style.background = p.color || '#38bdf8';
    c0.append(sw, p.display_name);
    for (const v of [
      fmt(p.bus_count, 0),
      `${p.boundary_internal_count ?? '—'} · ${fmt(p.boundary_bus_count, 0)}`,
      p.converged == null ? '未校核' : p.converged ? '✓ 收敛' : '✕ 未通过',
      exp(p.max_equation_residual_mva),
      p.iterations ?? '—',
      p.solve_mode === 'coupled Schur Newton' ? '并行边界协调' : '全网算法',
    ]) tr.insertCell().textContent = v;
    tr.onclick = () => {
      if (p.sample_bus_id != null) {
        activateTab('topology');
        const pIdx = engine.g?.partIds?.indexOf(p.id) ?? -1;
        const hit = { kind: 'bus', idx: p.sample_bus_id - 1, id: p.sample_bus_id };
        state.selected = hit;
        engine.setSelection('bus', hit.idx, true);
        if (pIdx >= 0) engine.flyToPartition(pIdx, true);
        $('clearHighlightBtn').hidden = false;
        openDrawer('detail');
        renderSelectionImmediate(hit);
        fetchElementDetail(hit);
      }
    };
  }
  updatePager('partition', parts.length, state.partitionPage, pageSize);
}

function renderAnalysis() {
  if (!$('view-analysis').classList.contains('active')) return;
  const r = state.run;
  const s = state.summary?.scenario || state.previewMeta;

  $('runRecordTag').textContent = r ? '本次现场求解' : s ? '拓扑已预览 · 待求解' : '等待上传';
  fillMetrics('runRecord', r ? [
    ['求解算法', r.algorithm_label],
    ['迭代与协调轮数', `${r.iterations} · ${r.boundary_iterations || 0}`],
    ['CPU 计算线程', String(r.workers || 1)],
    ['最终残差 MVA', exp(r.residual_mva)],
    ['数值求解耗时', `${fmt(r.solver_ms, 2)} ms`],
    ['后端总耗时', `${fmt(r.total_ms, 2)} ms`],
    ['页面总用时', state.clientElapsedMs == null ? '—' : `${(state.clientElapsedMs / 1000).toFixed(3)} s`],
    ['模型解析耗时', `${fmt(r.model_parse_ms, 2)} ms`],
    ['分区失败数', String(r.partition_failed)],
    ['数据集与断面', `${r.dataset_name || '—'} · ${r.snapshot_label || '—'}`],
    ['微网子系统', r.microgrid_count ? `${r.microgrid_count} 个` : '无'],
    ['阻抗基准', cleanUiText(r.impedance_policy?.label || '—')],
    ['输入 SHA-256 · 原字节未变', r.source_sha256, true],
  ] : [
    ['当前状态', state.source, true],
    ['操作提示', selectedSnapshot() ? '点击顶部「运行潮流校核」生成完整潮流与分区分析结果' : '请先导入 DAT 文件', true],
  ]);

  // Loading distribution bars
  const bins = [['≤50%', '#00b89c'], ['50–80%', '#38bdf8'], ['80–100%', '#f5b731'], ['>100% 越限', '#ff4d5e']];
  const counts = state.summary?.loading_bins || [0, 0, 0, 0];
  const maxC = Math.max(1, ...counts);
  const dist = $('loadingDistribution');
  dist.replaceChildren();
  bins.forEach(([lbl, col], i) => {
    const row = traceText(dist, 'div', '', 'dist-row');
    traceText(row, 'span', lbl);
    const bar = traceText(row, 'div', '');
    const fill = traceText(bar, 'i', '');
    fill.style.width = `${(counts[i] / maxC) * 100}%`;
    fill.style.background = col;
    traceText(row, 'b', fmt(counts[i], 0));
  });

  // Model summary & voltage levels (works even in pre-solve preview mode!)
  const strip = $('f1SummaryStrip');
  strip.replaceChildren();
  const vls = s?.voltage_levels || [];
  const sum = s?.summary || {};
  const vRange = vls.length ? `${fmt(vls[0].kv, 3)} 至 ${fmt(vls.at(-1).kv, 3)} kV · ${vls.length} 级` : '—';
  const hasMain = (s?.layers?.main_bus_count || 0) > 0;
  const partTxt = state.summary
    ? `${fmt((s.partitions?.length || 0) + (hasMain ? 1 : 0), 0)} 域 · ${hasMain ? '主网 1 · ' : ''}配网 ${fmt(sum.distribution_parts || 0, 0)} · 微网 ${fmt(sum.microgrid_parts || 0, 0)}`
    : '待求解划分';
  for (const [k, v] of [
    ['有效母线数', s ? fmt(s.bus_count, 0) : '—'],
    ['支路 · 线路与变压器', s ? `${fmt(s.line_count + s.trafo_count, 0)} · 线 ${fmt(s.line_count, 0)} · 变 ${fmt(s.trafo_count, 0)}` : '—'],
    ['电压等级覆盖', vRange],
    ['计算域划分', partTxt],
    ['边界节点与联络支路', state.summary ? `${fmt(sum.boundary_endpoint_buses || 0, 0)} 节点 · ${fmt(sum.total_boundary_ties || 0, 0)} 支路` : '待求解'],
    ['总负荷与发电', s ? `${fmt(s.load_mw, 2)} · ${fmt(s.sgen_mw, 2)} MW` : '—'],
  ]) {
    const pill = traceText(strip, 'div', '', 'f1-pill');
    traceText(pill, 'span', k);
    traceText(pill, 'strong', v);
  }

  const vlBody = $('voltageLevelTable');
  vlBody.replaceChildren();
  if (!vls.length) {
    const td = vlBody.insertRow().insertCell();
    td.colSpan = 8;
    td.textContent = '导入 DAT 后即刻展示各电压等级设备统计。';
  } else {
    for (const v of vls) {
      const tr = vlBody.insertRow();
      tr.style.cursor = 'default';
      for (const val of [`${fmt(v.kv, 3)} kV`, fmt(v.bus_count, 0), `${fmt(v.bus_ratio_pct, 3)}%`, fmt(v.line_count, 0), `${fmt(v.trafo_hv_count, 0)} · ${fmt(v.trafo_connected_count, 0)}`, fmt(v.main_buses, 0), fmt(v.dist_buses, 0), fmt(v.mg_buses, 0)]) {
        tr.insertCell().textContent = val;
      }
    }
    const tot = vlBody.insertRow();
    tot.className = 'total-row';
    for (const val of ['合计', fmt(s.bus_count, 0), '100%', fmt(s.line_count, 0), `${fmt(s.trafo_count, 0)} 台`, fmt(s.layers?.main_bus_count || 0, 0), fmt(s.layers?.distribution_bus_count || 0, 0), fmt(s.layers?.microgrid_bus_count || 0, 0)]) {
      tot.insertCell().textContent = val;
    }
  }

  const pairsEl = $('trafoPairChips');
  pairsEl.replaceChildren();
  if (s?.transformer_voltage_pairs?.length) {
    traceText(pairsEl, 'span', '跨电压等级变压器：');
    for (const p of s.transformer_voltage_pairs) traceText(pairsEl, 'span', `${String(p.pair).replace(/\s*\/\s*/g, ' 至 ')} · ${fmt(p.count, 0)} 台`, 'pair-chip');
  }

  // Microgrids table
  const mgBody = $('microgridTable');
  mgBody.replaceChildren();
  const mgs = s?.microgrids || [];
  if (!mgs.length) {
    const td = mgBody.insertRow().insertCell();
    td.colSpan = 9;
    td.textContent = s ? '当前 DAT 未定义独立微网子系统。' : '等待导入 DAT。';
  } else {
    for (const m of mgs) {
      const tr = mgBody.insertRow();
      for (const v of [
        `${m.name} · ${m.pcc_name || ''}`,
        fmt(m.internal_buses?.length || 0, 0),
        m.parent_partition_id ? partLabelById(m.parent_partition_id) : '—',
        fmt(m.pcc_vm_pu, 6), fmt(m.import_p_mw, 5), fmt(m.import_q_mvar, 5),
        fmt(m.loss_p_mw, 5), fmt(m.voltage_min_pu, 6), exp(m.max_equation_residual_mva),
      ]) tr.insertCell().textContent = v;
      tr.onclick = () => locateElement('bus', m.internal_buses?.[0] || m.pcc_bus, true);
    }
  }

  // Partition method
  const pm = $('partitionMethod');
  pm.replaceChildren();
  const partInfo = r?.partitioning || s?.partitioning;
  if (partInfo) {
    traceText(pm, 'div', `加权混合分区：${partInfo.distribution_components} 连通块 → ${partInfo.distribution_partition_count ?? partInfo.partition_count} 个配网域 + ${partInfo.microgrid_partition_count || 0} 个独立微网域 · 节点 ${partInfo.size_min} 至 ${partInfo.size_max} · 中位 ${partInfo.size_median} · 分区耗时 ${fmt(partInfo.elapsed_ms, 2)} ms。`);
    const wrap = traceText(pm, 'div', '');
    for (const c of partInfo.candidates || []) {
      const sp = traceText(wrap, 'span', `粒度 ${c.target_size}：${c.partition_count} 区 · ${c.interface_unknowns} 边界量${c.target_size === partInfo.target_size ? ' ✓' : ''}`, 'candidate');
      if (c.target_size === partInfo.target_size) { sp.style.borderColor = '#00d8b6'; sp.style.color = '#8fffe9'; }
    }
  } else {
    pm.textContent = '运行潮流后显示加权分区依据与候选粒度评估。';
  }

  renderCharts();
  renderPartitionTable();

  if (state.task && state.run) {
    fetchAnalysisTable('elements');
    fetchAnalysisTable('boundary_nodes');
    fetchAnalysisTable('boundary_ties');
  } else {
    for (const [id, cols] of [['elementTable', 7], ['boundaryNodeTable', 8], ['boundaryTieTable', 8]]) {
      const tb = $(id);
      tb.replaceChildren();
      const td = tb.insertRow().insertCell();
      td.colSpan = cols;
      td.textContent = '运行潮流校核后加载明细清单。';
    }
    ['element', 'boundaryNode', 'boundaryTie'].forEach(k => updatePager(k, 0, 0, 80));
  }
}

// ── Tab Switch & Export ───────────────────────────────────────────────
function activateTab(name) {
  document.body.classList.toggle('mode-topology', name === 'topology');
  document.body.classList.toggle('mode-analysis', name === 'analysis');
  document.querySelectorAll('.nav-tabs .tab').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.view').forEach(v => v.classList.toggle('active', v.id === `view-${name}`));
  if (name === 'analysis') renderAnalysis();
  else requestAnimationFrame(() => engine.resize());
}

function exportUnifiedJSON() {
  if (!state.task) return;
  const prefix = `${state.dataset?.label || 'powerflow'}_${(selectedSnapshot()?.time || selectedSnapshot()?.filename || 'result').replaceAll(':', '-')}`;
  const a = document.createElement('a');
  a.href = `/api/runs/${state.task}/export`;
  a.download = `${prefix}_result.json`;
  a.click();
}

function downloadText(name, text, type = 'application/json;charset=utf-8') {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement('a');
  a.href = url; a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 500);
}

// ── Wire DOM Events ───────────────────────────────────────────────────
$('uploadBtn').onclick = () => $('datInput').click();
$('emptyUploadBtn').onclick = () => $('datInput').click();
$('datInput').onchange = importFiles;
$('runBtn').onclick = run;
$('exportBtn').onclick = exportUnifiedJSON;
$('exportAnalysisBtn').onclick = exportUnifiedJSON;

$('datasetInfoBtn').onclick = () => $('datasetDialog').showModal();
$('closeDatasetInfo').onclick = () => $('datasetDialog').close();
$('timingBtn').onclick = () => { renderTiming(); $('timingDialog').showModal(); };
$('closeTiming').onclick = () => $('timingDialog').close();

$('drawerToggleBtn').onclick = () => state.drawerOpen ? closeDrawer() : openDrawer();
$('closeDrawerBtn').onclick = closeDrawer;
document.querySelectorAll('.dtab').forEach(b => {
  b.onclick = () => { state.drawerTab = b.dataset.dtab; syncDrawerTabs(); };
});

document.querySelectorAll('[data-tab]').forEach(b => { b.onclick = () => activateTab(b.dataset.tab); });

$('colorSelect').onchange = e => { state.color = e.target.value; engine.setColorMode(e.target.value); };
document.querySelectorAll('[data-layer]').forEach(b => {
  b.onclick = () => {
    const l = b.dataset.layer;
    const next = !b.classList.contains('active');
    b.classList.toggle('active', next);
    engine.setLayer(l, next);
  };
});

$('clearHighlightBtn').onclick = () => {
  engine.clearHighlight();
  state.selected = null;
  state.selectedDetail = null;
  $('clearHighlightBtn').hidden = true;
  renderSelectionEmpty();
};

$('jumpOverloadBtn').onclick = () => {
  const g = engine.g;
  if (!g || !g.overloadEdges.length) return;
  const idx = g.overloadEdges[state.overloadCursor % g.overloadEdges.length];
  state.overloadCursor = (state.overloadCursor + 1) % g.overloadEdges.length;
  const kind = g.edgeKind[idx] ? 'trafo' : 'line';
  const id = g.edgeId[idx];
  locateElement(kind, id, true);
};

$('search').onkeydown = e => {
  if (e.key !== 'Enter') return;
  const hit = engine.searchFirst($('search').value);
  if (!hit) {
    addLog(`未找到匹配元件：「${$('search').value.trim()}」`);
    return;
  }
  state.selected = hit;
  engine.setSelection(hit.kind, hit.idx, true);
  $('clearHighlightBtn').hidden = false;
  if (hit.partIdx != null) engine.flyToPartition(hit.partIdx, true);
  else if (hit.kind === 'bus') engine.flyToBus(hit.idx, true);
  else engine.flyToEdge(hit.idx, true);
  openDrawer('detail');
  renderSelectionImmediate(hit);
  if (state.task && state.run) fetchElementDetail(hit);
};

$('fitBtn').onclick = () => engine.fit(true);
$('zoomIn').onclick = () => engine.zoomAt(1.32, engine.width * 0.5, engine.height * 0.5);
$('zoomOut').onclick = () => engine.zoomAt(0.76, engine.width * 0.5, engine.height * 0.5);

document.querySelectorAll('.sp-btn').forEach(b => { b.onclick = () => triggerStage(b.dataset.stage); });
$('replayPlay').onclick = playReplay;
$('replayLive').onclick = restoreFinal;
$('replaySlider').oninput = e => { pauseReplay(); showReplayFrame(Number(e.target.value), 2); };
$('replayPrev').onclick = () => { pauseReplay(); showReplayFrame(trace.index - 1, 2); };
$('replayNext').onclick = () => { pauseReplay(); showReplayFrame(trace.index + 1, 2); };
$('replaySpeed').onchange = e => engine.setSpeed(Number(e.target.value));

$('clearLog').onclick = () => {
  pendingLogRows = [];
  if (logFrame !== null) cancelAnimationFrame(logFrame);
  logFrame = null;
  $('log').replaceChildren();
  $('logCount').textContent = '0';
  $('logBadge').textContent = '0';
};
$('downloadLog').onclick = () => {
  if (state.task) {
    const a = document.createElement('a');
    a.href = `/api/runs/${state.task}/trace`;
    a.download = `powerflow-${state.task}-trace.json`;
    a.click();
  } else {
    downloadText('powerflow_session_log.json', JSON.stringify(state.log, null, 2));
  }
};

// Debounced search for server-paginated analysis tables
function debounce(fn, ms = 180) {
  let h = null;
  return (...args) => { clearTimeout(h); h = setTimeout(() => fn(...args), ms); };
}
$('elementSearch').oninput = debounce(() => { state.elementPage = 0; fetchAnalysisTable('elements'); });
$('boundaryNodeSearch').oninput = debounce(() => { state.boundaryNodePage = 0; fetchAnalysisTable('boundary_nodes'); });
$('boundaryTieSearch').oninput = debounce(() => { state.boundaryTiePage = 0; fetchAnalysisTable('boundary_ties'); });
$('boundaryTieType').onchange = () => { state.boundaryTiePage = 0; fetchAnalysisTable('boundary_ties'); };

$('elementPrev').onclick = () => { state.elementPage = Math.max(0, state.elementPage - 1); fetchAnalysisTable('elements'); };
$('elementNext').onclick = () => { state.elementPage++; fetchAnalysisTable('elements'); };
$('boundaryNodePrev').onclick = () => { state.boundaryNodePage = Math.max(0, state.boundaryNodePage - 1); fetchAnalysisTable('boundary_nodes'); };
$('boundaryNodeNext').onclick = () => { state.boundaryNodePage++; fetchAnalysisTable('boundary_nodes'); };
$('boundaryTiePrev').onclick = () => { state.boundaryTiePage = Math.max(0, state.boundaryTiePage - 1); fetchAnalysisTable('boundary_ties'); };
$('boundaryTieNext').onclick = () => { state.boundaryTiePage++; fetchAnalysisTable('boundary_ties'); };
$('partitionPrev').onclick = () => { state.partitionPage = Math.max(0, state.partitionPage - 1); renderPartitionTable(); };
$('partitionNext').onclick = () => { state.partitionPage++; renderPartitionTable(); };

// Keyboard shortcuts: ESC clears partition highlight, F fits network
window.addEventListener('keydown', ev => {
  if (ev.target.tagName === 'INPUT' || ev.target.tagName === 'SELECT' || ev.target.tagName === 'TEXTAREA') return;
  if (ev.key === 'Escape') {
    if (engine.selectedPartIdx >= 0 || state.selected) {
      engine.clearHighlight();
      state.selected = null;
      state.selectedDetail = null;
      $('clearHighlightBtn').hidden = true;
      renderSelectionEmpty();
    }
  } else if (ev.key === 'f' || ev.key === 'F') {
    engine.fit(true);
  }
});

new ResizeObserver(() => engine.resize()).observe($('mapWrap'));
window.addEventListener('resize', () => engine.resize());

// ── Boot ──────────────────────────────────────────────────────────────
engine.resize();
renderDataset();
renderStatusStrip();
disableControls(false);
window.SJZ_BOOT?.ready();
addLog('平台已就绪：WebGL2 全量同屏引擎已加载 · 主网 ■ · 配网 ● · 微网 ★ · 边界 ◆ · 越限 ▲ 闪烁。');
addLog('建模基准：T 卡按 100 MVA 假设，L 卡按文件系统基准；导入 DAT 后即刻预览全网拓扑，点击「运行潮流校核」执行计算。');

api('/health')
  .then(() => {
    $('connectionDot').className = 'online';
    $('connectionText').textContent = '已连接';
  })
  .catch(err => {
    $('connectionDot').className = 'offline';
    $('connectionText').textContent = '未连接';
    addLog(err.message, 'failed');
  });
