"""Compact little-endian binary frames for instant 100k+ topology preview and results.

Frame format (magic = b'GMS2'):
  - bytes [0:4]   : b'GMS2'
  - bytes [4:8]   : uint32 header_len (multiple of 4, UTF-8 JSON padded with ASCII spaces)
  - bytes [8:8+H] : UTF-8 header JSON containing metadata and `arrays` descriptor map:
                    {name: {dtype, offset, length, byte_length}}
                    where `offset` is relative to byte (8 + header_len) and 4-byte aligned.
  - bytes [8+H:]  : concatenated 4-byte-aligned raw typed-array payloads.
"""
from __future__ import annotations
from collections import defaultdict, deque
import hashlib
import json
import math
from pathlib import Path
import struct
import time

import numpy as np

from .microgrid import microgrids_from_dat
from .raw_solver import parse_model, DEFAULT_TRANSFORMER_BASE_MVA
from .topology import (
    ROOT,
    assign_partition_colors,
    compute_layout_array,
    layout_dict_to_coords_array,
)

MAGIC = b'GMS2'

_DTYPE_MAP = {
    np.dtype('<f4'): 'f32',
    np.dtype('<i4'): 'i32',
    np.dtype('<u4'): 'u32',
    np.dtype('<u2'): 'u16',
    np.dtype('<u1'): 'u8',
}

# Bit flags for bus_flags (uint8)
BUS_FLAG_BOUNDARY = 1 << 0
BUS_FLAG_PCC = 1 << 1
BUS_FLAG_MAIN_IF = 1 << 2
BUS_FLAG_LV = 1 << 3
BUS_FLAG_HAS_TIE = 1 << 4

# Bit flags for edge_flags (uint8)
EDGE_FLAG_MAIN_DIST = 1 << 0
EDGE_FLAG_DIST_MG = 1 << 1
EDGE_FLAG_CUT = 1 << 2
EDGE_FLAG_OVERLOAD = 1 << 3
EDGE_FLAG_IDEAL = 1 << 4
EDGE_FLAG_MG_INT = 1 << 5
EDGE_FLAG_CROSS_PART = 1 << 6


def _encode_frame(header: dict, arrays: dict[str, np.ndarray | bytes]) -> bytes:
    """Pack JSON metadata + 4-byte aligned typed arrays into one contiguous buffer."""
    descriptors = {}
    blobs = []
    offset = 0
    for name, raw in arrays.items():
        if isinstance(raw, (bytes, bytearray, memoryview)):
            b = bytes(raw)
            dtype_tag = 'u8'
            length = len(b)
        else:
            arr = np.ascontiguousarray(raw)
            if arr.dtype.byteorder == '>' or (arr.dtype.byteorder == '=' and arr.dtype.itemsize > 1 and struct.pack('<I', 1) != struct.pack('=I', 1)):
                arr = arr.astype(arr.dtype.newbyteorder('<'))
            dt = np.dtype(arr.dtype.newbyteorder('<')) if arr.dtype.itemsize > 1 else np.dtype('<u1')
            if arr.dtype != dt:
                arr = arr.astype(dt, copy=False)
            dtype_tag = _DTYPE_MAP[dt]
            b = arr.tobytes()
            length = int(arr.size)
        pad = (-len(b)) & 3
        descriptors[name] = {
            'dtype': dtype_tag,
            'offset': offset,
            'length': length,
            'byte_length': len(b),
        }
        blobs.append(b)
        if pad:
            blobs.append(b'\x00' * pad)
        offset += len(b) + pad

    header_out = {**header, 'arrays': descriptors}
    h_bytes = json.dumps(header_out, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    h_pad = (-len(h_bytes)) & 3
    if h_pad:
        h_bytes += b' ' * h_pad
    return b''.join([MAGIC, struct.pack('<I', len(h_bytes)), h_bytes, *blobs])


def _known_shijiazhuang_layout(source_size: int, sha256: str) -> bool:
    sjz_dir = ROOT / 'datasets/shijiazhuang'
    if not sjz_dir.is_dir():
        return False
    for p in sjz_dir.glob('*.dat'):
        try:
            if p.stat().st_size == source_size and hashlib.sha256(p.read_bytes()).hexdigest() == sha256:
                return True
        except OSError:
            continue
    return False


def _compute_radial_reveal_depth(coords: np.ndarray, is_main: np.ndarray,
                                 edge_u: np.ndarray, edge_v: np.ndarray) -> np.ndarray:
    """Normalized [0, 1] reveal depth radiating smoothly outward from main grid core."""
    n = len(coords)
    if n == 0:
        return np.zeros(0, dtype=np.float32)
    r = np.hypot(coords[:, 0].astype(np.float64), coords[:, 1].astype(np.float64))
    r_max = max(float(r.max()), 1e-6)
    rad_norm = (r / r_max).astype(np.float32)
    # Give main grid slight priority lead [0.0..0.22], rest [0.18..1.0] for crisp ripple.
    depth = np.where(is_main, rad_norm * 0.22, 0.16 + rad_norm * 0.84)
    return np.clip(depth, 0.0, 1.0).astype(np.float32)


def build_preview_bundle(source: Path, label: str | None = None,
                         transformer_base_mva: float = DEFAULT_TRANSFORMER_BASE_MVA,
                         cache_dir: Path | None = None) -> tuple[bytes, np.ndarray, dict]:
    """Parse DAT + load/compute dispersed layout + pack GMS2 preview frame.

    Returns (frame_bytes, coords_xy_f32, header_meta).
    """
    source = Path(source).resolve()
    t0 = time.perf_counter()
    raw_bytes = source.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode('gbk')
    base, buses, branches, _, model_parse_ms = parse_model(source, transformer_base_mva, text=text)
    microgrids = microgrids_from_dat(buses, branches)

    t_lay = time.perf_counter()
    use_saved = _known_shijiazhuang_layout(len(raw_bytes), sha256)
    coords, cache_hit = compute_layout_array(
        buses, branches, microgrids,
        source_sha256=sha256,
        use_saved_layout=use_saved,
        cache_dir=cache_dir,
    )
    layout_ms = (time.perf_counter() - t_lay) * 1000.0

    n = len(buses)
    lookup = {b['key']: i for i, b in enumerate(buses)}
    bus_kv = np.empty(n, dtype=np.float32)
    bus_layer = np.empty(n, dtype=np.uint8)
    bus_type = np.empty(n, dtype=np.uint8)
    bus_flags = np.zeros(n, dtype=np.uint8)
    bus_load = np.empty(n, dtype=np.float32)
    bus_sgen = np.empty(n, dtype=np.float32)
    names = []

    main_cnt = dist_cnt = mv_cnt = lv_cnt = mg_cnt = 0
    vl_map = {}
    for i, b in enumerate(buses):
        name, kv = b['key']
        names.append(str(name).replace('\n', ' '))
        kv_f = float(kv)
        bus_kv[i] = kv_f
        st = (b.get('subtype') or '').strip()
        bus_type[i] = 2 if st == 'S' else 1 if st == 'E' else 0
        bus_load[i] = float(b.get('load_p') or 0.0)
        bus_sgen[i] = float(b.get('gen_p') or 0.0)

        kv_key = round(kv_f, 4)
        rec = vl_map.get(kv_key)
        if rec is None:
            rec = {'kv': kv_key, 'bus_count': 0, 'line_count': 0, 'trafo_hv_count': 0,
                   'trafo_connected_count': 0, 'main_buses': 0, 'dist_buses': 0, 'mg_buses': 0}
            vl_map[kv_key] = rec
        rec['bus_count'] += 1

        if b.get('microgrid_id'):
            bus_layer[i] = 2
            mg_cnt += 1
            rec['mg_buses'] += 1
        elif kv_f >= 35.0:
            bus_layer[i] = 0
            bus_flags[i] |= BUS_FLAG_BOUNDARY
            main_cnt += 1
            rec['main_buses'] += 1
        else:
            bus_layer[i] = 1
            dist_cnt += 1
            rec['dist_buses'] += 1
            if kv_f >= 1.0:
                mv_cnt += 1
            else:
                lv_cnt += 1
                bus_flags[i] |= BUS_FLAG_LV

    for mg in microgrids:
        pcc_i = int(mg['pcc_bus']) - 1
        if 0 <= pcc_i < n:
            bus_flags[pcc_i] |= (BUS_FLAG_PCC | BUS_FLAG_BOUNDARY)

    # Order lines first, then trafos — matches scenario['lines'] + scenario['trafos'] exactly!
    line_branches = [e for e in branches if e['kind'] == 'L']
    trafo_branches = [e for e in branches if e['kind'] != 'L']
    ordered = line_branches + trafo_branches
    n_lines = len(line_branches)
    n_trafos = len(trafo_branches)
    m = len(ordered)

    edge_from = np.empty(m, dtype=np.uint32)
    edge_to = np.empty(m, dtype=np.uint32)
    edge_id = np.empty(m, dtype=np.int32)
    edge_kind = np.empty(m, dtype=np.uint8)
    edge_flags = np.zeros(m, dtype=np.uint8)
    edge_weight = np.empty(m, dtype=np.float32)
    edge_rate = np.empty(m, dtype=np.float32)

    if_trafo_cnt = 0
    trafo_pairs = defaultdict(int)
    for idx, e in enumerate(ordered):
        u = lookup[e['from']]
        v = lookup[e['to']]
        edge_from[idx] = u
        edge_to[idx] = v
        edge_id[idx] = int(e['source_line'])
        is_t = 1 if e['kind'] != 'L' else 0
        edge_kind[idx] = is_t
        fl = 0
        la, lb = int(bus_layer[u]), int(bus_layer[v])
        if la != lb:
            if la == 2 or lb == 2:
                fl |= EDGE_FLAG_DIST_MG
                bus_flags[u] |= BUS_FLAG_BOUNDARY
                bus_flags[v] |= BUS_FLAG_BOUNDARY
            elif (la == 0 and lb == 1) or (la == 1 and lb == 0):
                fl |= EDGE_FLAG_MAIN_DIST
                bus_flags[u] |= (BUS_FLAG_BOUNDARY | BUS_FLAG_MAIN_IF)
                bus_flags[v] |= (BUS_FLAG_BOUNDARY | BUS_FLAG_MAIN_IF)
                if is_t:
                    if_trafo_cnt += 1
        if e.get('microgrid_id'):
            fl |= EDGE_FLAG_MG_INT
        if e.get('regularized'):
            fl |= EDGE_FLAG_IDEAL
        edge_flags[idx] = fl
        r_v = float(e.get('r') or 0.0)
        x_v = float(e.get('x') or 0.0)
        z = math.hypot(r_v, x_v)
        y_mag = 1.0 / max(z, 1e-4) if not e.get('regularized') else 1e4
        edge_weight[idx] = math.log1p(y_mag)
        rmva = e.get('rate_mva')
        edge_rate[idx] = float(rmva) if rmva else np.nan

        if not is_t:
            kv_k = round(float(e['from'][1]), 4)
            if kv_k in vl_map:
                vl_map[kv_k]['line_count'] += 1
        else:
            hk = round(float(e['from'][1]), 4)
            lk = round(float(e['to'][1]), 4)
            hi, lo = (hk, lk) if hk >= lk else (lk, hk)
            trafo_pairs[(hi, lo)] += 1
            if hi in vl_map:
                vl_map[hi]['trafo_hv_count'] += 1
                vl_map[hi]['trafo_connected_count'] += 1
            if lo in vl_map and lo != hi:
                vl_map[lo]['trafo_connected_count'] += 1

    if m > 0:
        w_lo = float(np.percentile(edge_weight, 2))
        w_hi = float(np.percentile(edge_weight, 98))
        span = max(w_hi - w_lo, 1e-6)
        edge_weight = np.clip((edge_weight - w_lo) / span, 0.05, 1.0).astype(np.float32)

    bus_depth = _compute_radial_reveal_depth(coords, bus_layer == 0, edge_from, edge_to)
    min_x = float(coords[:, 0].min()) if n else -1.0
    max_x = float(coords[:, 0].max()) if n else 1.0
    min_y = float(coords[:, 1].min()) if n else -1.0
    max_y = float(coords[:, 1].max()) if n else 1.0

    voltage_levels = []
    tot_n = max(1, n)
    for kv_k in sorted(vl_map, reverse=True):
        rec = vl_map[kv_k]
        rec['bus_ratio_pct'] = round(rec['bus_count'] * 100.0 / tot_n, 4)
        voltage_levels.append(rec)
    trafo_voltage_pairs = [
        {'hv_kv': hi, 'lv_kv': lo, 'pair': f'{hi:g} / {lo:g} kV', 'count': cnt}
        for (hi, lo), cnt in sorted(trafo_pairs.items(), key=lambda x: (-x[0][0], -x[0][1]))
    ]

    mg_meta = [{
        'id': mg['id'],
        'name': mg['name'],
        'pcc_bus': int(mg['pcc_bus']),
        'pcc_name': mg.get('pcc_name', ''),
        'internal_buses': [int(x) for x in mg.get('internal_buses', ())],
        'interface_branch_id': int(mg['interface_branch_id']) if mg.get('interface_branch_id') is not None else None,
    } for mg in microgrids]

    header = {
        'kind': 'preview',
        'label': label or source.name,
        'source_sha256': sha256,
        'base_mva': float(base),
        'bus_count': n,
        'edge_count': m,
        'line_count': n_lines,
        'trafo_count': n_trafos,
        'load_mw': float(bus_load.sum()),
        'sgen_mw': float(bus_sgen.sum()),
        'bounds': [min_x, max_x, min_y, max_y],
        'model_parse_ms': round(float(model_parse_ms), 2),
        'layout_ms': round(float(layout_ms), 2),
        'layout_cache_hit': bool(cache_hit),
        'total_preview_ms': round((time.perf_counter() - t0) * 1000.0, 2),
        'layers': {
            'main_bus_count': main_cnt,
            'distribution_bus_count': dist_cnt,
            'mv_bus_count': mv_cnt,
            'lv_bus_count': lv_cnt,
            'microgrid_bus_count': mg_cnt,
            'microgrid_interface_count': len(microgrids),
            'interface_trafo_count': if_trafo_cnt,
        },
        'voltage_levels': voltage_levels,
        'transformer_voltage_pairs': trafo_voltage_pairs,
        'microgrids': mg_meta,
    }

    names_bytes = '\n'.join(names).encode('utf-8')
    frame = _encode_frame(header, {
        'pos': coords.reshape(-1),
        'bus_kv': bus_kv,
        'bus_layer': bus_layer,
        'bus_type': bus_type,
        'bus_flags': bus_flags,
        'bus_load_mw': bus_load,
        'bus_sgen_mw': bus_sgen,
        'bus_depth': bus_depth,
        'edge_from': edge_from,
        'edge_to': edge_to,
        'edge_id': edge_id,
        'edge_kind': edge_kind,
        'edge_flags': edge_flags,
        'edge_weight': edge_weight,
        'edge_rate': edge_rate,
        'bus_names': names_bytes,
    })
    return frame, coords, header


def _parse_hex_rgb(color_hex: str) -> tuple[int, int, int]:
    s = (color_hex or '').lstrip('#')
    if len(s) == 6:
        try:
            return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
        except ValueError:
            pass
    return (56, 189, 248)


def pack_result_binary(result: dict, events: list[dict] | None = None) -> bytes:
    """Pack solved topology + graph-colored partitions + BFS wave coords + overloads into GMS2."""
    scen = result['scenario']
    buses = scen['buses']
    lines = scen['lines']
    trafos = scen['trafos']
    parts = scen.get('partitions') or []
    n = len(buses)
    n_lines = len(lines)
    n_trafos = len(trafos)
    m = n_lines + n_trafos
    p_cnt = len(parts)

    coords = layout_dict_to_coords_array(result['layout'], n)
    pid_to_pidx = {p['id']: i for i, p in enumerate(parts)}

    part_idx = np.full(n, -1, dtype=np.int32)
    bus_flags = np.zeros(n, dtype=np.uint8)
    vm = np.empty(n, dtype=np.float32)
    va = np.empty(n, dtype=np.float32)
    bus_p = np.empty(n, dtype=np.float32)
    bus_q = np.empty(n, dtype=np.float32)

    for i, b in enumerate(buses):
        pid = b.get('partition_id')
        if pid is not None and pid in pid_to_pidx:
            part_idx[i] = pid_to_pidx[pid]
        fl = 0
        if b.get('is_boundary'):
            fl |= BUS_FLAG_BOUNDARY
        if b.get('connected_microgrid_id'):
            fl |= BUS_FLAG_PCC
        if b.get('has_main_interface'):
            fl |= BUS_FLAG_MAIN_IF
        if b.get('voltage_tier') == 'lv':
            fl |= BUS_FLAG_LV
        if b.get('interface_ids'):
            fl |= BUS_FLAG_HAS_TIE
        bus_flags[i] = fl
        v_m = b.get('vm')
        v_a = b.get('va')
        bp = b.get('p')
        bq = b.get('q')
        vm[i] = float(v_m) if v_m is not None else np.nan
        va[i] = float(v_a) if v_a is not None else np.nan
        bus_p[i] = float(bp) if bp is not None else np.nan
        bus_q[i] = float(bq) if bq is not None else np.nan

    all_edges = lines + trafos
    edge_flags = np.zeros(m, dtype=np.uint8)
    edge_loading = np.empty(m, dtype=np.float32)
    edge_p = np.empty(m, dtype=np.float32)
    edge_q = np.empty(m, dtype=np.float32)
    edge_p_to = np.empty(m, dtype=np.float32)
    edge_q_to = np.empty(m, dtype=np.float32)

    overloads = []
    cut_edges = []
    p_adj_in = [[] for _ in range(n)]
    part_idx_l = part_idx.tolist()

    for idx, e in enumerate(all_edges):
        u = int(e['from']) - 1
        v = int(e['to']) - 1
        pa, pb = part_idx_l[u], part_idx_l[v]
        fl = 0
        la, lb = e.get('from_layer'), e.get('to_layer')
        if la != lb:
            if 'microgrid' in (la, lb):
                fl |= EDGE_FLAG_DIST_MG
            else:
                fl |= EDGE_FLAG_MAIN_DIST
        if e.get('is_cut_edge'):
            fl |= EDGE_FLAG_CUT
        if pa != pb:
            fl |= EDGE_FLAG_CROSS_PART
            cut_edges.append(idx)
        elif pa >= 0:
            p_adj_in[u].append(v)
            p_adj_in[v].append(u)
        if e.get('microgrid_id'):
            fl |= EDGE_FLAG_MG_INT
        if e.get('ideal'):
            fl |= EDGE_FLAG_IDEAL
        ld = e.get('loading')
        if ld is not None and math.isfinite(float(ld)):
            ld_f = float(ld)
            edge_loading[idx] = ld_f
            if ld_f > 100.0:
                fl |= EDGE_FLAG_OVERLOAD
                overloads.append((ld_f, idx))
        else:
            edge_loading[idx] = np.nan
        edge_flags[idx] = fl
        ep = e.get('p')
        eq = e.get('q')
        ept = e.get('p_to')
        eqt = e.get('q_to')
        edge_p[idx] = float(ep) if ep is not None else np.nan
        edge_q[idx] = float(eq) if eq is not None else np.nan
        edge_p_to[idx] = float(ept) if ept is not None else np.nan
        edge_q_to[idx] = float(eqt) if eqt is not None else np.nan

    overloads.sort(key=lambda item: -item[0])
    overload_idx = np.array([idx for _, idx in overloads], dtype=np.uint32)
    cut_idx = np.array(cut_edges, dtype=np.uint32)

    # Compute normalized per-partition BFS wave distance [0=deep interior, 1=boundary].
    # This drives authentic Stage 2 color diffusion and Stage 3 elimination / back-substitution waves!
    bus_wave = np.full(n, 0.5, dtype=np.float32)
    dist_arr = np.full(n, -1, dtype=np.int32)
    q = deque()
    for i in range(n):
        if part_idx_l[i] < 0:
            bus_wave[i] = 1.0
        elif bus_flags[i] & (BUS_FLAG_HAS_TIE | BUS_FLAG_BOUNDARY | BUS_FLAG_PCC):
            dist_arr[i] = 0
            q.append(i)
    while q:
        u = q.popleft()
        du = int(dist_arr[u]) + 1
        for w in p_adj_in[u]:
            if dist_arr[w] < 0:
                dist_arr[w] = du
                q.append(w)
    if p_cnt > 0:
        max_d_part = np.ones(p_cnt, dtype=np.int32)
        valid_mask = (part_idx >= 0) & (dist_arr >= 0)
        if np.any(valid_mask):
            np.maximum.at(max_d_part, part_idx[valid_mask], dist_arr[valid_mask])
        for i in np.flatnonzero(valid_mask).tolist():
            md = max(1, int(max_d_part[part_idx_l[i]]))
            # 1.0 right at boundary, 0.0 deepest inside the partition.
            bus_wave[i] = 1.0 - (dist_arr[i] / md)

    # Ensure unique graph-colored RGB per partition.
    if parts and all(p.get('color') for p in parts):
        part_rgb = np.array([_parse_hex_rgb(p['color']) for p in parts], dtype=np.uint8)
        part_colors = [p['color'] for p in parts]
    else:
        hex_map, part_rgb = assign_partition_colors(parts)
        part_colors = [hex_map.get(p['id'], '#38bdf8') for p in parts]

    # Per-partition centroid & bounding box for instant smooth double-click flyTo!
    part_centers = []
    part_bounds = []
    for p_i in range(p_cnt):
        members = [int(bid) - 1 for bid in parts[p_i].get('internal_buses', ()) if 1 <= int(bid) <= n]
        if members:
            pts_m = coords[members]
            x0, x1 = float(pts_m[:, 0].min()), float(pts_m[:, 0].max())
            y0, y1 = float(pts_m[:, 1].min()), float(pts_m[:, 1].max())
            part_centers.append([round(0.5 * (x0 + x1), 4), round(0.5 * (y0 + y1), 4)])
            part_bounds.append([round(x0, 4), round(x1, 4), round(y0, 4), round(y1, 4)])
        else:
            part_centers.append([0.0, 0.0])
            part_bounds.append([0.0, 0.0, 0.0, 0.0])

    # Compact iteration-level partition residual table for Stage 3 / replay playback.
    iter_events = [e for e in (events or ()) if e.get('type') == 'iteration']
    n_iter = len(iter_events)
    iter_part_res = np.full((n_iter, p_cnt), np.nan, dtype=np.float32) if (n_iter and p_cnt) else np.zeros(0, dtype=np.float32)
    iter_residuals = []
    iter_numbers = []
    for k, ev in enumerate(iter_events):
        iter_numbers.append(int(ev.get('iteration', k + 1)))
        rv = ev.get('residual_mva')
        iter_residuals.append(float(rv) if rv is not None and math.isfinite(float(rv)) else 0.0)
        if p_cnt:
            for ps in ev.get('partition_states') or ():
                pi = pid_to_pidx.get(ps.get('id'))
                if pi is not None and ps.get('residual_mva') is not None:
                    iter_part_res[k, pi] = float(ps['residual_mva'])

    header = {
        'kind': 'result',
        'bus_count': n,
        'edge_count': m,
        'line_count': n_lines,
        'trafo_count': n_trafos,
        'part_count': p_cnt,
        'overload_count': len(overloads),
        'cut_edge_count': len(cut_edges),
        'part_ids': [int(p['id']) for p in parts],
        'part_names': [p.get('display_name') or f"P{p['id']:02d}" for p in parts],
        'part_colors': part_colors,
        'part_types': [p.get('subsystem_type', 'distribution') for p in parts],
        'part_bus_counts': [len(p.get('internal_buses', ())) for p in parts],
        'part_centers': part_centers,
        'part_bounds': part_bounds,
        'iter_count': n_iter,
        'iter_numbers': iter_numbers,
        'iter_residuals': iter_residuals,
    }

    return _encode_frame(header, {
        'pos': coords.reshape(-1),
        'part_idx': part_idx,
        'bus_flags': bus_flags,
        'bus_wave': bus_wave,
        'vm': vm,
        'va': va,
        'bus_p': bus_p,
        'bus_q': bus_q,
        'edge_flags': edge_flags,
        'edge_loading': edge_loading,
        'edge_p': edge_p,
        'edge_q': edge_q,
        'edge_p_to': edge_p_to,
        'edge_q_to': edge_q_to,
        'part_rgb': part_rgb.reshape(-1),
        'overload_edges': overload_idx,
        'cut_edges': cut_idx,
        'iter_part_res': iter_part_res.reshape(-1),
    })


def build_run_summary(result: dict, events: list[dict] | None = None) -> dict:
    """Compact JSON summary (< 250 KB even for 100k buses) for KPIs and Analysis tab."""
    scen = result['scenario']
    buses = scen['buses']
    bus_by_id = {b['id']: b for b in buses}
    lines = scen['lines']
    trafos = scen['trafos']

    c0 = c1 = c2 = c3 = 0
    max_l = None
    max_t = None
    top_cand = []
    for kind, seq in (('line', lines), ('trafo', trafos)):
        for e in seq:
            ld = e.get('loading')
            if ld is None or not math.isfinite(float(ld)):
                continue
            lf = float(ld)
            if kind == 'line':
                if max_l is None or lf > max_l:
                    max_l = lf
            else:
                if max_t is None or lf > max_t:
                    max_t = lf
            if lf <= 50.0:
                c0 += 1
            elif lf <= 80.0:
                c1 += 1
            elif lf <= 100.0:
                c2 += 1
            else:
                c3 += 1
            top_cand.append((lf, kind, e))

    top_cand.sort(key=lambda it: -it[0])
    top_loading = []
    for lf, kind, e in top_cand[:12]:
        a = bus_by_id.get(e['from'], {})
        b = bus_by_id.get(e['to'], {})
        top_loading.append({
            'kind': kind,
            'id': e['id'],
            'name': e['name'],
            'from': e['from'],
            'to': e['to'],
            'from_name': a.get('name', str(e['from'])),
            'to_name': b.get('name', str(e['to'])),
            'loading': lf,
            'p': e.get('p'),
            'q': e.get('q'),
            'rate_mva': e.get('rate_mva'),
        })

    parts_compact = []
    for p in scen.get('partitions') or ():
        internals = p.get('internal_buses') or ()
        b_int = p.get('boundary_internal_buses')
        b_ext = p.get('boundary_buses') or ()
        parts_compact.append({
            'id': p['id'],
            'display_name': p.get('display_name') or f"P{p['id']:02d}",
            'subsystem_type': p.get('subsystem_type', 'distribution'),
            'color': p.get('color', '#38bdf8'),
            'bus_count': len(internals),
            'sample_bus_id': int(internals[0]) if internals else None,
            'boundary_internal_count': len(b_int) if b_int is not None else None,
            'boundary_bus_count': len(b_ext),
            'neighbor_partition_ids': list(p.get('neighbor_partition_ids') or ()),
            'has_main_interface': bool(p.get('has_main_interface', False)),
            'converged': p.get('converged'),
            'max_equation_residual_mva': p.get('max_equation_residual_mva'),
            'iterations': p.get('iterations'),
            'solve_mode': p.get('solve_mode'),
        })

    iter_history = []
    for ev in events or ():
        if ev.get('type') != 'iteration':
            continue
        p_states = ev.get('partition_states') or ()
        iter_history.append({
            'iteration': ev.get('iteration'),
            'stage': ev.get('stage'),
            'residual_mva': ev.get('residual_mva'),
            'workers': ev.get('workers'),
            'available_cpus': ev.get('available_cpus'),
            'coordination': ev.get('coordination'),
            'converged_parts': sum(1 for ps in p_states if (ps.get('residual_mva') or 1.0) < 1e-4),
            'partition_count': ev.get('partition_count') or len(p_states),
            'microgrid_states': ev.get('microgrid_states') or [],
            # Keep partition_states lightweight when partition count is moderate
            'partition_states': p_states if len(p_states) <= 120 else [],
        })

    return {
        'run': result['run'],
        'scenario': {
            'label': scen['label'],
            'result_status': scen.get('result_status', 'computed'),
            'bus_count': scen['bus_count'],
            'line_count': scen['line_count'],
            'trafo_count': scen['trafo_count'],
            'source_bus_count': scen.get('source_bus_count', scen['bus_count']),
            'source_branch_count': scen.get('source_branch_count', scen['line_count'] + scen['trafo_count']),
            'load_count': scen.get('load_count', 0),
            'load_mw': scen.get('load_mw', 0.0),
            'sgen_mw': scen.get('sgen_mw', 0.0),
            'base_mva': scen.get('base_mva', 1000.0),
            'layers': scen.get('layers', {}),
            'summary': scen.get('summary', {}),
            'voltage_levels': scen.get('voltage_levels', []),
            'transformer_voltage_pairs': scen.get('transformer_voltage_pairs', []),
            'loading_summary': scen.get('loading_summary', {}),
            'partitioning': scen.get('partitioning'),
            'impedance_policy': scen.get('impedance_policy'),
            'microgrids': scen.get('microgrids', []),
            'partitions': parts_compact,
        },
        'loading_bins': [c0, c1, c2, c3],
        'overload_count': c3,
        'max_line_loading': max_l,
        'max_trafo_loading': max_t,
        'top_loading_branches': top_loading,
        'iteration_history': iter_history,
    }


def query_run_table(result: dict, kind: str, page: int = 0, page_size: int = 100,
                    query: str = '', tie_type: str = 'all') -> dict:
    """Fast server-side filtered/paginated table query for 100k Analysis tab."""
    scen = result['scenario']
    buses = scen['buses']
    bus_by_id = {b['id']: b for b in buses}
    part_names = {p['id']: (p.get('display_name') or f"P{p['id']:02d}") for p in scen.get('partitions') or ()}
    q = (query or '').strip().lower()
    page = max(0, int(page))
    page_size = max(1, min(500, int(page_size)))

    def dname(pid):
        return '主网协调域' if pid is None else part_names.get(pid, f'P{pid:02d}')

    if kind == 'elements':
        rows = []
        for ek, seq in (('line', scen['lines']), ('trafo', scen['trafos'])):
            for e in seq:
                a = bus_by_id.get(e['from'], {})
                b = bus_by_id.get(e['to'], {})
                an = a.get('name', str(e['from']))
                bn = b.get('name', str(e['to']))
                if q and q not in f"{e['name']} {an} {bn} {e['id']}".lower():
                    continue
                ld = e.get('loading')
                rows.append((ld if ld is not None else -1.0, ek, e, an, bn))
        rows.sort(key=lambda it: -it[0])
        total = len(rows)
        chunk = rows[page * page_size:(page + 1) * page_size]
        out = [{
            'kind': ek, 'id': e['id'], 'name': e['name'],
            'from': e['from'], 'to': e['to'], 'from_name': an, 'to_name': bn,
            'rate_mva': e.get('rate_mva'), 'p': e.get('p'), 'q': e.get('q'),
            'loading': e.get('loading'),
        } for _, ek, e, an, bn in chunk]
        return {'kind': kind, 'total': total, 'page': page, 'page_size': page_size, 'rows': out}

    if kind == 'boundary_nodes':
        rows = []
        for b in buses:
            iids = b.get('interface_ids')
            if not iids:
                continue
            own = dname(b.get('partition_id'))
            nbs = [part_names.get(nb, f'P{nb:02d}') for nb in (b.get('neighbor_partition_ids') or ())]
            if b.get('has_main_interface'):
                nbs.append('主网协调域')
            nb_str = '、'.join(nbs) if nbs else '—'
            if q and q not in f"{b['name']} {b['id']} {b['kv']} {own} {nb_str}".lower():
                continue
            rows.append({
                'id': b['id'], 'name': b['name'], 'kv': b['kv'], 'type': b['type'],
                'partition_id': b.get('partition_id'), 'domain': own, 'neighbors': nb_str,
                'tie_count': len(iids), 'vm': b.get('vm'), 'va': b.get('va'),
            })
        total = len(rows)
        chunk = rows[page * page_size:(page + 1) * page_size]
        return {'kind': kind, 'total': total, 'page': page, 'page_size': page_size, 'rows': chunk}

    if kind == 'boundary_ties':
        rows = []
        for ek, seq in (('line', scen['lines']), ('trafo', scen['trafos'])):
            for e in seq:
                a = bus_by_id.get(e['from'])
                b = bus_by_id.get(e['to'])
                if not a or not b or a.get('partition_id') == b.get('partition_id'):
                    continue
                tk = ('dist-mg' if ('microgrid' in (a['layer'], b['layer']))
                      else 'main-dist' if (a.get('partition_id') is None or b.get('partition_id') is None)
                      else 'dist-dist')
                if tie_type != 'all' and tk != tie_type:
                    continue
                da, db = dname(a.get('partition_id')), dname(b.get('partition_id'))
                tk_label = '主配联络' if tk == 'main-dist' else '配微联络' if tk == 'dist-mg' else '配网域间'
                if q and q not in f"{e['name']} {a['name']} {b['name']} {da} {db} {tk_label}".lower():
                    continue
                rows.append({
                    'kind': ek, 'id': e['id'], 'name': e['name'],
                    'from': e['from'], 'to': e['to'],
                    'from_name': a['name'], 'from_kv': a['kv'],
                    'to_name': b['name'], 'to_kv': b['kv'],
                    'from_domain': da, 'to_domain': db,
                    'tie_kind': tk, 'p': e.get('p'), 'q': e.get('q'), 'loading': e.get('loading'),
                })
        total = len(rows)
        chunk = rows[page * page_size:(page + 1) * page_size]
        return {'kind': kind, 'total': total, 'page': page, 'page_size': page_size, 'rows': chunk}

    raise ValueError(f'不支持的表格类型：{kind}')


def query_run_element(result: dict, events: list[dict] | None, kind: str, element_id: int) -> dict:
    """Return full single-element detail plus its partition & cross-partition interface flows."""
    scen = result['scenario']
    buses = scen['buses']
    eid = int(element_id)
    item = None
    part_id = None
    if kind == 'bus':
        if 1 <= eid <= len(buses) and buses[eid - 1]['id'] == eid:
            item = buses[eid - 1]
        else:
            item = next((b for b in buses if b['id'] == eid), None)
        if item is not None:
            part_id = item.get('partition_id')
    elif kind == 'line':
        item = next((e for e in scen['lines'] if e['id'] == eid), None)
    elif kind == 'trafo':
        item = next((e for e in scen['trafos'] if e['id'] == eid), None)
    else:
        raise ValueError(f'不支持的元件类型：{kind}')
    if item is None:
        raise KeyError('未找到指定元件')

    bus_by_id = None
    if kind in ('line', 'trafo'):
        fa = buses[item['from'] - 1] if 1 <= item['from'] <= len(buses) and buses[item['from'] - 1]['id'] == item['from'] else None
        fb = buses[item['to'] - 1] if 1 <= item['to'] <= len(buses) and buses[item['to'] - 1]['id'] == item['to'] else None
        part_id = (fa.get('partition_id') if fa else None) or (fb.get('partition_id') if fb else None)
        item_out = {
            **item,
            'from_name': fa['name'] if fa else str(item['from']),
            'from_kv': fa['kv'] if fa else None,
            'to_name': fb['name'] if fb else str(item['to']),
            'to_kv': fb['kv'] if fb else None,
        }
    else:
        item_out = dict(item)

    part_detail = None
    if part_id is not None:
        part = next((p for p in scen.get('partitions') or () if p['id'] == part_id), None)
        if part is not None:
            p_map = {p['id']: (p.get('display_name') or f"P{p['id']:02d}") for p in scen.get('partitions') or ()}
            ties = []
            for ek, seq in (('line', scen['lines']), ('trafo', scen['trafos'])):
                for e in seq:
                    u, v = e['from'], e['to']
                    bu = buses[u - 1]
                    bv = buses[v - 1]
                    pu, pv = bu.get('partition_id'), bv.get('partition_id')
                    if pu != pv and (pu == part_id or pv == part_id):
                        other_pid = pv if pu == part_id else pu
                        ties.append({
                            'kind': ek, 'id': e['id'], 'name': e['name'],
                            'from': u, 'to': v, 'from_name': bu['name'], 'to_name': bv['name'],
                            'neighbor': '主网' if other_pid is None else p_map.get(other_pid, f'P{other_pid:02d}'),
                            'p': e.get('p'), 'q': e.get('q'),
                            'p_to': e.get('p_to'), 'q_to': e.get('q_to'),
                            'loading': e.get('loading'),
                        })
                        if len(ties) >= 24:
                            break
                if len(ties) >= 24:
                    break

            history = []
            last_meas = None
            last_coord = None
            for ev in events or ():
                if ev.get('type') == 'iteration':
                    ps = next((x for x in (ev.get('partition_states') or ()) if x.get('id') == part_id), None)
                    if ps is not None:
                        last_meas = ps
                        last_coord = ev.get('coordination')
                        history.append({
                            'iteration': ev.get('iteration'),
                            'residual_mva': ps.get('residual_mva'),
                            'delta_vm_pu': ps.get('delta_vm_pu'),
                            'delta_va_deg': ps.get('delta_va_deg'),
                            'local_ms': ps.get('local_ms'),
                            'worker_id': ps.get('worker_id'),
                        })
            part_detail = {
                'id': part['id'],
                'display_name': part.get('display_name') or f"P{part['id']:02d}",
                'subsystem_type': part.get('subsystem_type', 'distribution'),
                'color': part.get('color', '#38bdf8'),
                'bus_count': len(part.get('internal_buses') or ()),
                'boundary_internal_count': len(part.get('boundary_internal_buses') or ()),
                'neighbors': [p_map.get(nb, f'P{nb:02d}') for nb in (part.get('neighbor_partition_ids') or ())],
                'has_main_interface': bool(part.get('has_main_interface', False)),
                'converged': part.get('converged'),
                'max_equation_residual_mva': part.get('max_equation_residual_mva'),
                'last_measurement': last_meas,
                'boundary_max_delta_voltage_pu': (last_coord or {}).get('boundary_max_delta_voltage_pu'),
                'ties': ties,
                'history': history,
            }

    return {'kind': kind, 'item': item_out, 'partition': part_detail}
