'use strict';
/**
 * Iteration telemetry & 4-stage replay controller (works seamlessly for both
 * 2k-bus Shijiazhuang and 100k+ F-1 using lightweight compact iteration records).
 */
const trace = {
  frames: [],
  current: null,
  partIndex: new Map(),
  viewing: false,
  playing: false,
  phase: null,
  index: 0,
  playbackTimer: null,
};

const phaseNames = {
  'local-elimination': '各区并行消元',
  'boundary-coordination': '边界等值方程协调',
  'back-substitution': '边界修正回传与局部回代',
};

const beatStageKeys = ['local-elimination', 'boundary-coordination', 'back-substitution'];

function traceText(parent, tag, text, className = '') {
  const el = document.createElement(tag);
  el.textContent = text;
  if (className) el.className = className;
  parent.append(el);
  return el;
}

function resetTrace() {
  pauseReplay();
  trace.frames = [];
  trace.current = null;
  trace.viewing = false;
  trace.phase = null;
  trace.index = 0;
  const slider = $('replaySlider');
  if (slider) { slider.value = 0; slider.max = 0; }
  ['replayPrev', 'replayPlay', 'replayNext', 'replaySlider', 'replayLive', 'stBtn2', 'stBtn3', 'stBtn4'].forEach(id => {
    const el = $(id);
    if (el) el.disabled = true;
  });
  if ($('replayLabel')) $('replayLabel').textContent = '导入 DAT 后可预览拓扑，运行后可逐轮重播';
  if ($('replayCount')) $('replayCount').textContent = '待运行';
}

function receiveCompactIteration(ev) {
  const frame = {
    iteration: ev.iteration,
    stage: ev.stage,
    residual_mva: ev.residual_mva,
    workers: ev.workers,
    available_cpus: ev.available_cpus,
    coordination: ev.coordination,
    converged_parts: ev.converged_parts,
    partition_count: ev.partition_count,
    partition_states: ev.partition_states || [],
    microgrid_states: ev.microgrid_states || [],
  };
  trace.frames.push(frame);
  trace.current = frame;
  trace.index = trace.frames.length - 1;
  const slider = $('replaySlider');
  if (slider) { slider.max = Math.max(0, trace.frames.length - 1); slider.value = trace.index; }
  if ($('replayCount')) $('replayCount').textContent = `${trace.frames.length} 轮记录中`;
  if ($('replayLabel')) {
    $('replayLabel').textContent = `第 ${frame.iteration} 轮 · 残差 ${exp(frame.residual_mva)} MVA`;
  }
  if ($('workerStatus')) {
    $('workerStatus').textContent = ev.workers
      ? `可用 ${ev.available_cpus ?? ev.workers} 逻辑 CPU · 配置 ${ev.workers} 线程 · 本轮实际 ${ev.coordination?.active_worker_threads ?? '—'} 线程`
      : '本次采用全网算法 · 已记录逐轮残差';
  }
}

function syncTraceFromSummary(summary) {
  const hist = summary?.iteration_history || [];
  if (hist.length) {
    trace.frames = hist;
    trace.current = hist[hist.length - 1];
    trace.index = hist.length - 1;
  }
  trace.partIndex = new Map((summary?.scenario?.partitions || []).map(p => [p.id, p]));
  const hasFrames = trace.frames.length > 0;
  const slider = $('replaySlider');
  if (slider) {
    slider.max = Math.max(0, trace.frames.length - 1);
    slider.value = Math.max(0, trace.frames.length - 1);
    slider.disabled = !hasFrames;
  }
  ['replayPlay', 'replayLive', 'stBtn1', 'stBtn2', 'stBtn3', 'stBtn4'].forEach(id => {
    const el = $(id);
    if (el) el.disabled = (id === 'stBtn1') ? !engine?.g : !summary;
  });
  if ($('replayPrev')) $('replayPrev').disabled = trace.frames.length < 2;
  if ($('replayNext')) $('replayNext').disabled = trace.frames.length < 2;
  if ($('replayCount')) {
    $('replayCount').textContent = hasFrames ? `${trace.frames.length} 轮已记录` : '已完成';
  }
}

function updateStageButtons(activeStage) {
  document.querySelectorAll('.sp-btn').forEach(btn => {
    btn.classList.toggle('active', Number(btn.dataset.stage) === activeStage);
  });
}

function pauseReplay() {
  trace.playing = false;
  if (trace.playbackTimer) { clearTimeout(trace.playbackTimer); trace.playbackTimer = null; }
  if ($('replayPlay')) $('replayPlay').textContent = '▶ 回放';
}

function restoreFinal() {
  pauseReplay();
  trace.viewing = false;
  trace.phase = null;
  trace.index = Math.max(0, trace.frames.length - 1);
  if ($('replaySlider')) $('replaySlider').value = trace.index;
  if (engine?.g?.solved) {
    engine.setStage(4, 1.0, false);
    updateStageButtons(4);
    const r = state.run;
    if ($('replayLabel')) {
      $('replayLabel').textContent = r
        ? `④ 稳态潮流 · ${r.iterations} 轮收敛 · 残差 ${exp(r.residual_mva)} MVA`
        : '④ 稳态潮流 · 最终结果';
    }
    if (r) {
      const ov = state.summary?.overload_count || 0;
      stage(
        r.partition_failed > 0 ? '全网收敛 · 部分分区未通过' : '本次潮流计算完成',
        `残差 ${exp(r.residual_mva)} MVA · ${r.iterations} 轮${ov ? ` · ${ov} 越限闪烁` : ''}`,
        r.partition_failed > 0
      );
    }
  }
}

function showReplayFrame(index, beat = 2) {
  if (state.running || !trace.frames.length || !engine?.g?.solved) return;
  trace.viewing = true;
  trace.index = Math.max(0, Math.min(index, trace.frames.length - 1));
  trace.current = trace.frames[trace.index];
  if ($('replaySlider')) $('replaySlider').value = trace.index;
  engine.setManualIteration(trace.index, beat);
  updateStageButtons(3);
  const f = trace.current;
  const ph = phaseNames[beatStageKeys[beat]] || '边界协调';
  if ($('replayLabel')) {
    $('replayLabel').textContent = `③ 第 ${f.iteration ?? trace.index + 1} 轮 · 共 ${trace.frames.length} 轮 · ${ph} · 残差 ${exp(f.residual_mva)} MVA`;
  }
  stage(`迭代回放 · 第 ${f.iteration ?? trace.index + 1} 轮`, `${ph} · 残差 ${exp(f.residual_mva)} MVA`);
}

function playReplay() {
  if (trace.playing) {
    pauseReplay();
    if (engine) engine.stagePlaying = false;
    return;
  }
  if (state.running || !engine?.g?.solved) return;
  const n = Math.max(1, trace.frames.length);
  trace.playing = true;
  trace.viewing = true;
  if ($('replayPlay')) $('replayPlay').textContent = 'Ⅱ 暂停';
  const speed = Number($('replaySpeed')?.value || 1);
  engine.setSpeed(speed);
  const iterDur = Math.max(1800, Math.min(5400, n * 850));
  engine.playStageSequence([
    { stage: 3, durationMs: iterDur },
    { stage: 4, durationMs: 0 },
  ]);
  updateStageButtons(3);
}

function triggerStage(stageNum) {
  if (!engine?.g || state.running) return;
  pauseReplay();
  const s = Number(stageNum);
  const speed = Number($('replaySpeed')?.value || 1);
  engine.setSpeed(speed);
  if (s === 1) {
    engine.playStageSequence([{ stage: 1, durationMs: 900 }]);
    updateStageButtons(1);
    stage('① 拓扑分层点亮', '主网正方形 → 边界变菱形 → 配网馈线 → 微网五角星');
  } else if (s === 2 && engine.g.solved) {
    engine.playStageSequence([{ stage: 2, durationMs: 3200 }, { stage: 4, durationMs: 0 }]);
    updateStageButtons(2);
    stage('② 加权选边切分与分区染色', '耦合权重扫描 → 割边金红闪烁 → 计算域逐区着色');
  } else if (s === 3 && engine.g.solved) {
    playReplay();
  } else if (s === 4 && engine.g.solved) {
    restoreFinal();
  }
}
