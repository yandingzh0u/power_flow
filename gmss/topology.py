"""Browser payloads derived from original DAT identities and computed results."""
from __future__ import annotations
from collections import defaultdict, deque
from copy import deepcopy
import colorsys
import json
import math
from pathlib import Path

import networkx as nx
import numpy as np

from .expansion import expanded_layout, split_bus_name

ROOT = Path(__file__).resolve().parents[1]
LAYOUT_VERSION = 'v4_dispersed'
DEFAULT_LAYOUT_CACHE_DIR = ROOT / 'runtime' / 'layout_cache'

# 24 high-contrast perceptual colors calibrated for a crisp white engineering canvas (#ffffff).
# Pure crimson (#dc2626) is reserved for overload alerts and vivid amber (#d97706)
# is reserved for cross-partition boundary highlights.
_BASE_PALETTE_HSL = [
    (174, 0.84, 0.36),  # deep SG teal
    (204, 0.86, 0.42),  # cerulean blue
    (148, 0.72, 0.37),  # emerald green
    (268, 0.72, 0.50),  # royal violet
    (326, 0.74, 0.46),  # rose magenta
    (24,  0.86, 0.46),  # burnt tangerine
    (190, 0.84, 0.38),  # deep cyan
    (244, 0.72, 0.52),  # indigo iris
    (112, 0.62, 0.38),  # forest leaf
    (294, 0.66, 0.46),  # orchid purple
    (14,  0.80, 0.48),  # vermilion coral
    (160, 0.78, 0.36),  # jade pine
    (220, 0.80, 0.46),  # cobalt blue
    (338, 0.72, 0.48),  # berry pink
    (82,  0.66, 0.37),  # olive lime
    (280, 0.68, 0.48),  # amethyst
    (182, 0.80, 0.35),  # sea turquoise
    (256, 0.70, 0.51),  # slate violet
    (132, 0.68, 0.36),  # malachite
    (310, 0.68, 0.45),  # plum magenta
    (198, 0.82, 0.40),  # ocean blue
    (32,  0.80, 0.44),  # copper ochre
    (166, 0.72, 0.40),  # verdigris
    (234, 0.74, 0.48),  # sapphire indigo
]


def _hsl_to_rgb255(h_deg: float, s: float, l: float) -> tuple[int, int, int]:
    h = (h_deg % 360.0) / 360.0
    s = max(0.45, min(0.92, s))
    l = max(0.32, min(0.54, l))
    r, g, b = colorsys.hls_to_rgb(h, l, s)
    return int(round(r * 255)), int(round(g * 255)), int(round(b * 255))


def _hue_dist(h1: float, h2: float) -> float:
    d = abs((h1 - h2) % 360.0)
    return min(d, 360.0 - d)


def assign_partition_colors(parts, edges_part_pairs=None, lines=None, trafos=None, membership=None):
    """Assign a unique, graph-colored RGB hex to every partition.

    Touching partitions maximize circular hue distance so adjacent islands
    always read with strong visual contrast on a dark navy canvas.
    """
    if not parts:
        return {}, np.zeros((0, 3), dtype=np.uint8)
    part_ids = [p['id'] for p in parts]
    pid_to_idx = {pid: idx for idx, pid in enumerate(part_ids)}
    n_parts = len(part_ids)
    adj = [set() for _ in range(n_parts)]

    if edges_part_pairs is not None:
        for pa, pb in edges_part_pairs:
            if pa is not None and pb is not None and pa != pb:
                ia, ib = pid_to_idx.get(pa), pid_to_idx.get(pb)
                if ia is not None and ib is not None:
                    adj[ia].add(ib)
                    adj[ib].add(ia)
    elif membership is not None:
        for seq in (lines or (), trafos or ()):
            for e in seq:
                pa, pb = membership.get(e['from']), membership.get(e['to'])
                if pa is not None and pb is not None and pa != pb:
                    ia, ib = pid_to_idx.get(pa), pid_to_idx.get(pb)
                    if ia is not None and ib is not None:
                        adj[ia].add(ib)
                        adj[ib].add(ia)

    # Also honor explicit neighbor_partition_ids if provided on partitions.
    for idx, p in enumerate(parts):
        for nb in p.get('neighbor_partition_ids') or ():
            ib = pid_to_idx.get(nb)
            if ib is not None and ib != idx:
                adj[idx].add(ib)
                adj[ib].add(idx)

    # Greedy degree-first coloring (breaks ties deterministically by partition id).
    order = sorted(range(n_parts), key=lambda i: (-len(adj[i]), part_ids[i]))
    n_base = len(_BASE_PALETTE_HSL)
    slot_of = [-1] * n_parts
    slot_usage = [0] * n_base

    # Prefer orchid/violet/cyan-distinctive hues for microgrid domains so MG stars pop.
    mg_flags = [p.get('subsystem_type') == 'microgrid' for p in parts]

    for i in order:
        nb_slots = [slot_of[nb] for nb in adj[i] if slot_of[nb] >= 0]
        nb_hues = [_BASE_PALETTE_HSL[s][0] for s in nb_slots]
        best_slot = 0
        best_score = -1e18
        for s in range(n_base):
            h, _, _ = _BASE_PALETTE_HSL[s]
            if nb_hues:
                min_hd = min(_hue_dist(h, nh) for nh in nb_hues)
                sum_hd = sum(_hue_dist(h, nh) for nh in nb_hues) / len(nb_hues)
            else:
                min_hd = 180.0
                sum_hd = 180.0
            # Penalize reusing the exact same slot globally to spread colors evenly.
            reuse_penalty = slot_usage[s] * 14.0
            # Microgrids get a gentle preference toward luminous purple/cyan-orchid slots
            # when no conflict exists, while still staying uniquely colored.
            mg_bonus = 8.0 if (mg_flags[i] and (255 <= h <= 325)) else 0.0
            # Deterministic golden-angle tie-breaker.
            tie = -((s * 13 + part_ids[i] * 7) % n_base) * 1e-3
            score = min_hd * 4.0 + sum_hd * 0.45 - reuse_penalty + mg_bonus + tie
            if score > best_score:
                best_score = score
                best_slot = s
        slot_of[i] = best_slot
        slot_usage[best_slot] += 1

    # Generate unique RGB per partition using deterministic subtle HSL offsets per slot occurrence.
    rgb = np.empty((n_parts, 3), dtype=np.uint8)
    hex_map = {}
    used_rgb = set()
    slot_seen = [0] * n_base
    phi = 0.6180339887498949
    for i in range(n_parts):
        s = slot_of[i]
        occ = slot_seen[s]
        slot_seen[s] += 1
        bh, bs, bl = _BASE_PALETTE_HSL[s]
        if occ == 0:
            r, g, b = _hsl_to_rgb255(bh, bs, bl)
        else:
            frac_h = ((occ * phi) % 1.0) * 2.0 - 1.0
            frac_s = (((occ * 0.38196601125) + 0.25) % 1.0) * 2.0 - 1.0
            frac_l = (((occ * 0.75487766624) + 0.5) % 1.0) * 2.0 - 1.0
            r, g, b = _hsl_to_rgb255(bh + frac_h * 9.5, bs + frac_s * 0.09, bl + frac_l * 0.08)
        # Guarantee uniqueness even for 586+ partitions.
        step = 1
        while (r, g, b) in used_rgb and step < 64:
            dr = ((step * 5) % 7) - 3
            dg = ((step * 3) % 7) - 3
            db = ((step * 2) % 7) - 3
            r = max(28, min(220, r + dr))
            g = max(28, min(220, g + dg))
            b = max(28, min(220, b + db))
            step += 1
        used_rgb.add((r, g, b))
        rgb[i] = (r, g, b)
        hex_map[part_ids[i]] = f'#{r:02x}{g:02x}{b:02x}'
    return hex_map, rgb


def _cache_path(source_sha256: str, cache_dir: Path | None = None) -> Path:
    base = Path(cache_dir) if cache_dir is not None else DEFAULT_LAYOUT_CACHE_DIR
    safe_sha = ''.join(c for c in str(source_sha256) if c.isalnum())[:64]
    return base / f'{safe_sha}_{LAYOUT_VERSION}.npz'


def load_cached_layout_array(source_sha256: str | None, bus_count: int,
                             cache_dir: Path | None = None) -> np.ndarray | None:
    if not source_sha256:
        return None
    path = _cache_path(source_sha256, cache_dir)
    if not path.is_file():
        return None
    try:
        with np.load(path) as data:
            coords = data['coords']
            if coords.shape == (bus_count, 2) and np.isfinite(coords).all():
                return np.ascontiguousarray(coords, dtype=np.float32)
    except Exception:
        return None
    return None


def save_cached_layout_array(source_sha256: str | None, coords: np.ndarray,
                             cache_dir: Path | None = None) -> None:
    if not source_sha256 or coords is None or coords.size == 0:
        return
    try:
        path = _cache_path(source_sha256, cache_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp.npz')
        np.savez(tmp, coords=np.ascontiguousarray(coords, dtype=np.float32))
        tmp.replace(path)
    except Exception:
        pass


def coords_array_to_layout_dict(coords: np.ndarray) -> dict[str, list[float]]:
    xs = coords[:, 0].tolist()
    ys = coords[:, 1].tolist()
    return {str(i + 1): [xs[i], ys[i]] for i in range(len(xs))}


def layout_dict_to_coords_array(layout: dict[str, list[float]], bus_count: int) -> np.ndarray:
    arr = np.zeros((bus_count, 2), dtype=np.float32)
    for i in range(bus_count):
        pt = layout.get(str(i + 1))
        if pt is not None:
            arr[i, 0] = pt[0]
            arr[i, 1] = pt[1]
    return arr


def _decongest_coords(coords: np.ndarray, kvs: np.ndarray, is_mg: np.ndarray,
                      microgrids: list[dict]) -> np.ndarray:
    """Open crushed urban center of saved geographic/schematic layouts while keeping orientation.

    Uses radial power expansion r' = R95 * (r / R95)^gamma plus fast uniform-grid
    collision push so Shijiazhuang (~2,145 buses) reads cleanly at both overview and zoom.
    """
    n = len(coords)
    if n < 20:
        return coords.astype(np.float32, copy=True)
    pts = coords.astype(np.float64, copy=True)

    # Identify non-microgrid buses for center/scale calculation.
    base_mask = ~is_mg
    if not np.any(base_mask):
        base_mask = np.ones(n, dtype=bool)
    mx = float(np.median(pts[base_mask, 0]))
    my = float(np.median(pts[base_mask, 1]))
    dx = pts[:, 0] - mx
    dy = pts[:, 1] - my
    r = np.hypot(dx, dy)
    r95 = float(np.percentile(r[base_mask], 95))
    if r95 < 1e-6:
        return pts.astype(np.float32)

    # Smooth nonlinear radial expansion: opens dense core ~2.8x while preserving outer compass order.
    gamma = 0.58
    u = r / r95
    scale_r = np.where(u > 1e-8, (u ** (gamma - 1.0)), 1.0)
    # Gently taper extreme outliers so they don't fly off canvas.
    scale_r = np.where(u > 1.25, (1.25 ** (gamma - 1.0)) * (1.0 + 0.35 * (u - 1.25)) / u, scale_r)
    pts[:, 0] = mx + dx * scale_r
    pts[:, 1] = my + dy * scale_r

    # Re-normalize into a wide-screen friendly coordinate span around (0, 0).
    cx = 0.5 * (pts[:, 0].min() + pts[:, 0].max())
    cy = 0.5 * (pts[:, 1].min() + pts[:, 1].max())
    pts[:, 0] -= cx
    pts[:, 1] -= cy
    span = max(pts[:, 0].max() - pts[:, 0].min(), pts[:, 1].max() - pts[:, 1].min(), 1e-6)
    pts *= (6.0 / span)
    # Slight horizontal stretch to match 16:9 dispatch canvas.
    pts[:, 0] *= 1.18

    # Fast uniform-grid minimum-distance repulsion for non-microgrid buses (O(N), ~10 ms for 2k buses).
    if n <= 8000:
        min_d = 0.048 if n <= 3500 else 0.032
        cell = min_d * 1.15
        active_idx = np.flatnonzero(~is_mg)
        is_main = kvs >= 35.0
        for it in range(10):
            damp = 0.42 * (1.0 - it / 12.0)
            buckets = defaultdict(list)
            gx = np.floor(pts[active_idx, 0] / cell).astype(np.int64)
            gy = np.floor(pts[active_idx, 1] / cell).astype(np.int64)
            for k, idx in enumerate(active_idx):
                buckets[(int(gx[k]), int(gy[k]))].append(int(idx))
            disp_x = np.zeros(n, dtype=np.float64)
            disp_y = np.zeros(n, dtype=np.float64)
            for (bx, by), members in buckets.items():
                cand = []
                for ox in (-1, 0, 1):
                    for oy in (-1, 0, 1):
                        nb = buckets.get((bx + ox, by + oy))
                        if nb:
                            cand.extend(nb)
                for u_i in members:
                    ux, uy = pts[u_i, 0], pts[u_i, 1]
                    u_main = bool(is_main[u_i])
                    for v_i in cand:
                        if v_i <= u_i:
                            continue
                        ddx = ux - pts[v_i, 0]
                        ddy = uy - pts[v_i, 1]
                        dist2 = ddx * ddx + ddy * ddy
                        req = min_d * (1.55 if (u_main and is_main[v_i]) else 1.0)
                        if dist2 < req * req:
                            if dist2 < 1e-12:
                                ang = ((u_i * 73 + v_i * 37) % 360) * (math.pi / 180.0)
                                nx_v, ny_v, dist = math.cos(ang), math.sin(ang), 0.0
                            else:
                                dist = math.sqrt(dist2)
                                nx_v, ny_v = ddx / dist, ddy / dist
                            push = (req - dist) * damp
                            disp_x[u_i] += nx_v * push
                            disp_y[u_i] += ny_v * push
                            disp_x[v_i] -= nx_v * push
                            disp_y[v_i] -= ny_v * push
            pts[active_idx, 0] += disp_x[active_idx]
            pts[active_idx, 1] += disp_y[active_idx]

    # Fan each microgrid cleanly outward from its de-congested PCC so 5-point stars shine.
    pcc_seen = defaultdict(int)
    for mg in microgrids or ():
        pcc_idx = int(mg['pcc_bus']) - 1
        if not (0 <= pcc_idx < n):
            continue
        px, py = float(pts[pcc_idx, 0]), float(pts[pcc_idx, 1])
        slot = pcc_seen[pcc_idx]
        pcc_seen[pcc_idx] += 1
        base_ang = math.atan2(py, px) if (abs(px) > 1e-5 or abs(py) > 1e-5) else (slot * 0.9)
        base_ang += (slot * 0.48)
        internals = [int(b) - 1 for b in mg.get('internal_buses', ()) if 0 <= int(b) - 1 < n]
        m = len(internals)
        if m == 4:
            # Crisp radial kite matching 4-bus microgrid circuit.
            offsets = [(0.16, 0.0), (0.30, 0.0), (0.44, 0.12), (0.44, -0.12)]
            ca, sa = math.cos(base_ang), math.sin(base_ang)
            for node_i, (along, perp) in zip(internals, offsets):
                pts[node_i, 0] = px + along * ca - perp * sa
                pts[node_i, 1] = py + along * sa + perp * ca
        else:
            ca, sa = math.cos(base_ang), math.sin(base_ang)
            for k, node_i in enumerate(internals):
                ring = 1 + k // 5
                pos_in_ring = k % 5
                ring_cnt = min(5, m - (ring - 1) * 5)
                perp = (pos_in_ring - 0.5 * (ring_cnt - 1)) * 0.13
                along = 0.16 * ring
                pts[node_i, 0] = px + along * ca - perp * sa
                pts[node_i, 1] = py + along * sa + perp * ca

    return pts.astype(np.float32)


def _hierarchical_layout_arrays(n_buses: int, kvs: np.ndarray, is_mg: np.ndarray,
                                edge_u: np.ndarray, edge_v: np.ndarray,
                                microgrids: list[dict], edge_ids: np.ndarray | None = None) -> np.ndarray | None:
    """Fast, globally non-overlapping multi-tier radial-sector schematic for up to 100k+ buses.

    - Main Grid (kv >= 35, non-MG): generously spaced meshed core inside radius ~2.3.
    - Global 360° angular sectors allocated strictly non-overlapping to active substations
      proportional to total subtree nodes (MV + all 0.4 kV LV + all Microgrids) with 14% gap.
    - MV feeders occupy middle annulus r ∈ [3.1, 6.2] with sibling gaps between big branches.
    - 0.4 kV LV clusters expand into spacious outer annulus r ∈ [6.5, 13.8] using area-preserving
      radial shells (r ∝ √cum_nodes) inside their parent MV bus's exclusive sub-wedge.
    - Microgrids radiate cleanly off their PCCs with visible clearance for 5-point star markers.
    """
    is_main = (~is_mg) & (kvs >= 35.0)
    is_mv = (~is_mg) & (kvs >= 1.0) & (kvs < 35.0)
    is_lv = (~is_mg) & (kvs < 1.0)

    main_ids = np.flatnonzero(is_main)
    mv_ids = np.flatnonzero(is_mv)
    if len(main_ids) == 0 or len(mv_ids) == 0:
        return None

    coords = np.zeros((n_buses, 2), dtype=np.float32)
    placed = np.zeros(n_buses, dtype=bool)

    # 1. Meshed Main Grid core (220 / 110 / 35 kV)
    main_g = nx.Graph()
    main_g.add_nodes_from(main_ids.tolist())
    m_mask = is_main[edge_u] & is_main[edge_v]
    if np.any(m_mask):
        main_g.add_edges_from(zip(edge_u[m_mask].tolist(), edge_v[m_mask].tolist()))

    n_main = len(main_ids)
    if n_main == 1:
        raw_xy = np.array([[0.0, 0.0]], dtype=np.float64)
    else:
        k_val = 2.4 / math.sqrt(max(n_main, 1))
        raw = nx.spring_layout(main_g, seed=42, k=k_val, iterations=80)
        raw_xy = np.array([raw[int(nid)] for nid in main_ids], dtype=np.float64)
        cxy = 0.5 * (raw_xy.min(axis=0) + raw_xy.max(axis=0))
        raw_xy -= cxy
        max_r = max(float(np.hypot(raw_xy[:, 0], raw_xy[:, 1]).max()), 1e-6)
        # Generous core radius scaled to sqrt(n_main) so main-grid squares never crowd.
        core_r = max(2.2, min(4.6, 0.28 * math.sqrt(n_main))) if n_buses > 15000 else max(1.75, min(2.8, 0.24 * math.sqrt(n_main)))
        raw_xy *= (core_r / max_r)
        # Keep slight breathing hole only for tiny cores; large cores spread evenly across disk.
        if 6 <= n_main <= 28:
            rr = np.hypot(raw_xy[:, 0], raw_xy[:, 1])
            min_core = core_r * 0.28
            for i in range(n_main):
                if rr[i] < min_core:
                    ang = (2.0 * math.pi * i) / n_main
                    raw_xy[i, 0] = min_core * math.cos(ang)
                    raw_xy[i, 1] = min_core * math.sin(ang)
        # Fast pairwise / grid minimum-distance repulsion on main grid core.
        min_sep = max(0.24, (core_r * 1.58) / math.sqrt(max(n_main, 2)))
        iters_rep = 28 if n_main <= 280 else 16
        for _ in range(iters_rep):
            dx_m = raw_xy[:, 0:1] - raw_xy[None, :, 0]
            dy_m = raw_xy[:, 1:2] - raw_xy[None, :, 1]
            d2 = dx_m * dx_m + dy_m * dy_m
            np.fill_diagonal(d2, 1e9)
            close = d2 < (min_sep * min_sep)
            if np.any(close):
                d = np.sqrt(np.where(close, np.maximum(d2, 1e-12), 1.0))
                push = np.where(close, (min_sep - d) * 0.24, 0.0)
                ux = np.where(close, dx_m / d, 0.0)
                uy = np.where(close, dy_m / d, 0.0)
                raw_xy[:, 0] += (ux * push).sum(axis=1)
                raw_xy[:, 1] += (uy * push).sum(axis=1)
            rr = np.hypot(raw_xy[:, 0], raw_xy[:, 1])
            over = rr > core_r
            if np.any(over):
                raw_xy[over] *= (core_r / rr[over])[:, None]

    coords[main_ids] = raw_xy.astype(np.float32)
    placed[main_ids] = True

    # 2. Build full adjacency lists cleanly using lightweight Python lists (fast for 100k edges).
    mv_adj = [[] for _ in range(n_buses)]
    lv_adj = [[] for _ in range(n_buses)]
    mg_adj = [[] for _ in range(n_buses)]
    mv_roots = defaultdict(list)
    lv_links = defaultdict(list)  # mv/main node -> list of lv nodes

    eu_list = edge_u.tolist()
    ev_list = edge_v.tolist()
    is_main_l = is_main.tolist()
    is_mv_l = is_mv.tolist()
    is_lv_l = is_lv.tolist()
    is_mg_l = is_mg.tolist()

    for u, v in zip(eu_list, ev_list):
        if is_mg_l[u] and is_mg_l[v]:
            mg_adj[u].append(v)
            mg_adj[v].append(u)
        elif is_mv_l[u] and is_mv_l[v]:
            mv_adj[u].append(v)
            mv_adj[v].append(u)
        elif is_main_l[u] and is_mv_l[v]:
            mv_roots[u].append(v)
        elif is_main_l[v] and is_mv_l[u]:
            mv_roots[v].append(u)
        elif is_lv_l[u] and is_lv_l[v]:
            lv_adj[u].append(v)
            lv_adj[v].append(u)
        elif is_lv_l[u] and (is_mv_l[v] or is_main_l[v]):
            lv_links[v].append(u)
        elif is_lv_l[v] and (is_mv_l[u] or is_main_l[u]):
            lv_links[u].append(v)

    # 3. Discover LV components & map each to its primary HV (MV/main) parent bus.
    lv_visited = bytearray(n_buses)
    hv_lv_trees = defaultdict(list)  # hv_idx -> list of (root_lv, comp_size)
    lv_children = {}
    lv_subsize = np.ones(n_buses, dtype=np.int32)
    orphan_lv_roots = []

    def _bfs_lv_tree(root: int) -> int:
        lv_visited[root] = 1
        q = deque([root])
        order = []
        while q:
            u = q.popleft()
            order.append(u)
            kids = []
            for w in lv_adj[u]:
                if not lv_visited[w]:
                    lv_visited[w] = 1
                    kids.append(w)
                    q.append(w)
            if kids:
                lv_children[u] = kids
        for u in reversed(order):
            kids = lv_children.get(u)
            if kids:
                lv_subsize[u] = 1 + sum(int(lv_subsize[c]) for c in kids)
        return len(order)

    for hv in sorted(lv_links):
        for lv_node in sorted(set(lv_links[hv])):
            if not lv_visited[lv_node]:
                sz = _bfs_lv_tree(lv_node)
                hv_lv_trees[hv].append((lv_node, sz))

    for lv_node in np.flatnonzero(is_lv).tolist():
        if not lv_visited[lv_node]:
            sz = _bfs_lv_tree(lv_node)
            orphan_lv_roots.append((lv_node, sz))

    # Map microgrids to their PCC parent bus.
    pcc_mgs = defaultdict(list)
    edge_id_to_pair = {}
    if edge_ids is not None:
        for idx, eid in enumerate(edge_ids.tolist()):
            edge_id_to_pair[eid] = (eu_list[idx], ev_list[idx])
    for mg in microgrids or ():
        pcc_idx = int(mg['pcc_bus']) - 1
        if 0 <= pcc_idx < n_buses:
            pcc_mgs[pcc_idx].append(mg)

    # 4. Multi-source BFS spanning forest for MV feeders from main substations.
    mv_visited = bytearray(n_buses)
    mv_children = defaultdict(list)
    mv_depth = np.zeros(n_buses, dtype=np.int32)
    bfs = deque()
    for root in sorted(mv_roots):
        for child in sorted(set(mv_roots[root])):
            if not mv_visited[child]:
                mv_visited[child] = 1
                mv_depth[child] = 1
                mv_children[root].append(child)
                bfs.append(child)

    mv_order = []
    while bfs:
        u = bfs.popleft()
        mv_order.append(u)
        d_next = int(mv_depth[u]) + 1
        for w in sorted(mv_adj[u]):
            if not mv_visited[w]:
                mv_visited[w] = 1
                mv_depth[w] = d_next
                mv_children[u].append(w)
                bfs.append(w)

    # Compute exact total weight (MV + attached LV + attached MG) for every MV bus.
    has_lv = bool(np.any(is_lv))
    mv_weight = np.ones(n_buses, dtype=np.float64)
    mv_lv_total = np.zeros(n_buses, dtype=np.int32)
    mv_max_depth = mv_depth.copy()
    for u in reversed(mv_order):
        lv_cnt = sum(sz for _, sz in hv_lv_trees.get(u, ()))
        mg_cnt = sum(len(mg.get('internal_buses', ())) for mg in pcc_mgs.get(u, ()))
        # Give LV clusters true proportional area weight; boost MG slightly for visual clarity.
        w = 1.6 + lv_cnt * 1.0 + mg_cnt * 3.2
        md = int(mv_depth[u])
        for c in mv_children.get(u, ()):
            w += mv_weight[c]
            lv_cnt += int(mv_lv_total[c])
            if mv_max_depth[c] > md:
                md = int(mv_max_depth[c])
        mv_weight[u] = w
        mv_lv_total[u] = lv_cnt
        mv_max_depth[u] = md

    # 5. Global strictly non-overlapping 360° angular sector allocation across active substations.
    active_roots = [r for r in mv_roots if mv_children.get(r)]
    # Also include main substations that feed LV directly without MV.
    for r in main_ids.tolist():
        if r not in mv_roots and hv_lv_trees.get(r):
            active_roots.append(r)

    if active_roots:
        # Sort around core circle by outward angle to minimize crossing from main substations.
        active_roots.sort(key=lambda r: math.atan2(float(coords[r, 1]), float(coords[r, 0])))
        root_raw_w = []
        for r in active_roots:
            w = sum(mv_weight[c] for c in mv_children.get(r, ()))
            w += sum(sz for _, sz in hv_lv_trees.get(r, ()))
            w += sum(len(mg.get('internal_buses', ())) * 3.0 for mg in pcc_mgs.get(r, ()))
            # Slightly sublinear exponent so small feeders remain legible while big ones get wide sectors.
            root_raw_w.append(max(w, 1.0) ** 0.84)

        n_roots = len(active_roots)
        total_gap = min(0.18 * 2.0 * math.pi, n_roots * 0.055) if n_roots > 1 else 0.0
        gap_each = total_gap / n_roots if n_roots > 1 else 0.0
        usable_angle = 2.0 * math.pi - total_gap
        sum_w = max(sum(root_raw_w), 1e-9)

        # Rotate starting angle so mean angular offset against actual main-substation angles is minimized.
        spans = [usable_angle * (w / sum_w) for w in root_raw_w]
        cum_mid = []
        cur = 0.0
        for sp in spans:
            cum_mid.append(cur + 0.5 * sp)
            cur += sp + gap_each
        sin_sum = cos_sum = 0.0
        for r, cm in zip(active_roots, cum_mid):
            actual = math.atan2(float(coords[r, 1]), float(coords[r, 0]))
            diff = actual - cm
            sin_sum += math.sin(diff)
            cos_sum += math.cos(diff)
        start_angle = math.atan2(sin_sum, cos_sum)

        # Dynamic radial shells scaled outward from actual main core_r.
        r_core_eff = float(np.hypot(coords[main_ids, 0], coords[main_ids, 1]).max()) if n_main > 1 else 1.2
        r_mv_in = r_core_eff + (1.05 if has_lv else 0.85)
        r_mv_out = r_mv_in + (3.45 if has_lv else 4.95)
        r_lv_in = r_mv_out + 0.65
        r_lv_out = r_lv_in + (8.20 if n_buses > 40000 else 5.60)

        mv_wedge = {}  # mv_idx -> (a_lo, a_hi)

        # Place MV feeders inside each root's exclusive sector.
        cur = start_angle
        for r, sp in zip(active_roots, spans):
            a_lo = cur
            a_hi = cur + sp
            cur += sp + gap_each

            kids = mv_children.get(r, [])
            if not kids:
                mv_wedge[r] = (a_lo, a_hi)
                continue

            # Root max MV depth for smooth annulus spanning.
            root_max_d = max(int(mv_max_depth[c]) for c in kids)
            root_max_d = max(root_max_d, 1)

            # Distribute root sector among outgoing MV feeders with visible feeder-island gap.
            stack = [(r, a_lo, a_hi, 0)]
            while stack:
                u, lo, hi, depth = stack.pop()
                ukids = mv_children.get(u, [])
                if not ukids:
                    continue
                span_u = hi - lo
                # Reserve subtle gap between major sibling branches (creates distinct partition islands).
                n_k = len(ukids)
                if n_k > 1:
                    major_gap = (0.09 if depth == 0 else 0.05 if depth <= 2 else 0.02)
                    g_tot = span_u * min(major_gap, 0.025 * n_k if depth > 0 else 0.14)
                    g_step = g_tot / (n_k - 1)
                    avail = span_u - g_tot
                else:
                    g_step = 0.0
                    avail = span_u
                kw = [max(mv_weight[c], 1.0) ** 0.92 for c in ukids]
                kw_sum = max(sum(kw), 1e-9)
                cursor = lo
                for c, w_c in zip(ukids, kw):
                    share = avail * (w_c / kw_sum)
                    c_lo, c_hi = cursor, cursor + share
                    mid = 0.5 * (c_lo + c_hi)
                    d_c = int(mv_depth[c])
                    t = d_c / root_max_d
                    # Mild stagger across sibling indices so concentric rings don't look artificially rigid.
                    rad = r_mv_in + (r_mv_out - r_mv_in) * (t ** 0.80)
                    coords[c, 0] = rad * math.cos(mid)
                    coords[c, 1] = rad * math.sin(mid)
                    placed[c] = True
                    mv_wedge[c] = (c_lo, c_hi)
                    stack.append((c, c_lo, c_hi, depth + 1))
                    cursor = c_hi + g_step

            # Give root itself its wedge in case direct LV clusters hang off it.
            mv_wedge[r] = (a_lo, a_hi)

        # Place any orphan MV buses cleanly on a middle dashed ring.
        orphan_mv = [nid for nid in mv_ids.tolist() if not placed[nid]]
        for idx, nid in enumerate(orphan_mv):
            ang = 2.0 * math.pi * idx / max(1, len(orphan_mv))
            rad = 0.5 * (r_mv_in + r_mv_out)
            coords[nid, 0] = rad * math.cos(ang)
            coords[nid, 1] = rad * math.sin(ang)
            placed[nid] = True
            sp = 2.0 * math.pi / max(8, len(orphan_mv))
            mv_wedge[nid] = (ang - 0.4 * sp, ang + 0.4 * sp)

        # 6. Place 0.4 kV LV clusters in the spacious outer annulus using area-preserving shells!
        # Collect ALL LV clusters per MV parent, preserving angular order strictly from mv_wedge.
        if has_lv:
            # Assign non-overlapping sub-wedges strictly inside each parent's exclusive wedge,
            # splitting a node's own wedge between its own LV clusters and its MV descendants' LV!
            # Actually simpler & strictly 100% overlap-free: collect all (hv, lv_root, sz) sorted by
            # mid-angle of hv inside each root sector, then pack them across concentric radial bands
            # (or direct angular sub-slices with area-preserving multi-shell BFS)!
            # Direct angular sub-slices sorted by hv angle inside each root sector guarantees:
            #   (a) ZERO overlap between any two LV clusters anywhere in the 100k network!
            #   (b) Transformer drop lines from MV -> LV point straight radially outward (minimal crossing)!
            #   (c) Every cluster gets area ∝ its exact bus count!
            cur = start_angle
            r_in2 = r_lv_in * r_lv_in
            r_out2 = r_lv_out * r_lv_out

            # Map each MV node back to its root substation.
            mv_to_root = {}
            for r in active_roots:
                mv_to_root[r] = r
                st = list(mv_children.get(r, ()))
                while st:
                    u = st.pop()
                    mv_to_root[u] = r
                    st.extend(mv_children.get(u, ()))

            root_clusters = defaultdict(list)
            for hv, cl_list in hv_lv_trees.items():
                r = mv_to_root.get(hv)
                if r is None:
                    for lv_root, sz in cl_list:
                        orphan_lv_roots.append((lv_root, sz))
                    continue
                w_lo, w_hi = mv_wedge.get(hv, (0.0, 0.01))
                hv_ang = 0.5 * (w_lo + w_hi)
                hv_rad = math.hypot(float(coords[hv, 0]), float(coords[hv, 1]))
                for lv_root, sz in cl_list:
                    root_clusters[r].append((hv_ang, hv_rad, hv, lv_root, sz))

            def _place_lv_sector(lv_root: int, a0: float, a1: float, r0: float, r1: float):
                """Area-preserving concentric BFS tree layout inside annular sector [a0,a1] x [r0,r1]."""
                # Small padding inside sector so neighboring clusters show crisp dark-navy borders.
                pad = (a1 - a0) * 0.07
                aa0, aa1 = a0 + pad, a1 - pad
                if aa1 <= aa0:
                    aa0, aa1 = a0, a1
                # Gather BFS levels preserving DFS angular order (so tree edges never cross!).
                levels = defaultdict(list)
                dfs = [(lv_root, 0, aa0, aa1)]
                max_lvl = 0
                while dfs:
                    u, d, lo, hi = dfs.pop()
                    if d > max_lvl:
                        max_lvl = d
                    mid = 0.5 * (lo + hi)
                    levels[d].append((u, mid, lo, hi))
                    kids = lv_children.get(u)
                    if kids:
                        tot = sum(int(lv_subsize[c]) for c in kids)
                        c_cur = lo
                        for c in kids:
                            sh = (hi - lo) * (int(lv_subsize[c]) / tot)
                            dfs.append((c, d + 1, c_cur, c_cur + sh))
                            c_cur += sh

                # Place root at inner arc center.
                mid_r = 0.5 * (aa0 + aa1)
                coords[lv_root, 0] = r0 * math.cos(mid_r)
                coords[lv_root, 1] = r0 * math.sin(mid_r)
                placed[lv_root] = True
                if max_lvl == 0:
                    return

                # Allocate radial thickness per depth weighted by node count so area density stays uniform!
                # Use r^2 linear accumulation for exact 2D area preservation.
                lvl_counts = [len(levels[d]) for d in range(1, max_lvl + 1)]
                tot_nonroot = max(sum(lvl_counts), 1)
                c0_2, c1_2 = r0 * r0, r1 * r1
                cum = 0
                for d in range(1, max_lvl + 1):
                    items = levels[d]
                    cnt = len(items)
                    band_lo2 = c0_2 + (c1_2 - c0_2) * (cum / tot_nonroot)
                    cum += cnt
                    band_hi2 = c0_2 + (c1_2 - c0_2) * (cum / tot_nonroot)
                    r_mid = math.sqrt(0.5 * (band_lo2 + band_hi2))
                    r_lo = math.sqrt(band_lo2)
                    r_hi = math.sqrt(band_hi2)
                    # If arc length per node at this depth is tight, stagger into sub-rows cleanly!
                    arc_len = r_mid * (aa1 - aa0)
                    sub_rows = max(1, min(6, int(math.ceil((cnt * 0.068) / max(arc_len, 1e-4)))))
                    if sub_rows == 1 or (r_hi - r_lo) < 0.04:
                        for u, mid, _, _ in items:
                            coords[u, 0] = r_mid * math.cos(mid)
                            coords[u, 1] = r_mid * math.sin(mid)
                            placed[u] = True
                    else:
                        items.sort(key=lambda it: it[1])
                        for k, (u, mid, _, _) in enumerate(items):
                            sr = k % sub_rows
                            frac = (sr + 0.5) / sub_rows
                            rr = r_lo + (r_hi - r_lo) * frac
                            coords[u, 0] = rr * math.cos(mid)
                            coords[u, 1] = rr * math.sin(mid)
                            placed[u] = True

            # Allocate the FULL 360° outer annulus ONLY across roots that actually host LV clusters
            # so LV-less substations (e.g. MG-only feeders) never leave a huge empty pie gap!
            lv_roots = [r for r in active_roots if root_clusters.get(r)]
            if lv_roots:
                lv_root_sizes = [max(sum(it[4] for it in root_clusters[r]), 1) for r in lv_roots]
                n_lr = len(lv_roots)
                lv_gap_tot = min(0.14 * 2.0 * math.pi, n_lr * 0.042) if n_lr > 1 else 0.0
                lv_gap_each = lv_gap_tot / n_lr if n_lr > 1 else 0.0
                lv_usable = 2.0 * math.pi - lv_gap_tot
                lv_sum_sz = max(sum(lv_root_sizes), 1)
                lv_spans = [lv_usable * (sz / lv_sum_sz) for sz in lv_root_sizes]
                # Align outer LV ring start angle with the MV root angles to keep drop-lines radial.
                cm_lv = []
                cc_lv = 0.0
                for sp_l in lv_spans:
                    cm_lv.append(cc_lv + 0.5 * sp_l)
                    cc_lv += sp_l + lv_gap_each
                ss_l = cs_l = 0.0
                for r_l, cm_a in zip(lv_roots, cm_lv):
                    w_lo, w_hi = mv_wedge.get(r_l, (0.0, 0.0))
                    act_a = 0.5 * (w_lo + w_hi)
                    ss_l += math.sin(act_a - cm_a)
                    cs_l += math.cos(act_a - cm_a)
                cur_lv = math.atan2(ss_l, cs_l)
            else:
                lv_spans = []
                lv_gap_each = 0.0
                cur_lv = start_angle

            for r, sp in zip(lv_roots, lv_spans):
                sec_lo = cur_lv
                sec_hi = cur_lv + sp
                cur_lv += sp + lv_gap_each
                items = root_clusters.get(r)
                if not items:
                    continue
                # Sort by parent MV angle so drop-lines radiate cleanly without crossing.
                items.sort(key=lambda it: (it[0], it[1], it[3]))
                total_sz = sum(it[4] for it in items)
                # Decide how many radial tiers (1, 2, or 3 concentric bands) make each cluster
                # roughly square-ish (aspect ratio ~ 1:1 to 2:1) instead of skinny slivers!
                n_cl = len(items)
                avg_arc = 0.5 * (r_lv_in + r_lv_out) * sp / max(n_cl, 1)
                radial_span = r_lv_out - r_lv_in
                if avg_arc < 0.32 and n_cl >= 18:
                    n_bands = 3
                elif avg_arc < 0.72 and n_cl >= 6:
                    n_bands = 2
                else:
                    n_bands = 1

                # Assign bands using round-robin along sorted angle so adjacent HV buses stagger radially!
                bands = [[] for _ in range(n_bands)]
                for idx_it, it in enumerate(items):
                    bands[idx_it % n_bands].append(it)

                # Compute exact area-preserving radial boundaries for each band.
                band_sizes = [max(sum(it[4] for it in b), 1) for b in bands]
                bs_tot = sum(band_sizes)
                cum_b = 0
                for b_idx, b_items in enumerate(bands):
                    if not b_items:
                        continue
                    b_r0 = math.sqrt(r_in2 + (r_out2 - r_in2) * (cum_b / bs_tot))
                    cum_b += band_sizes[b_idx]
                    b_r1 = math.sqrt(r_in2 + (r_out2 - r_in2) * (cum_b / bs_tot))
                    # Small radial gap between concentric bands.
                    r_gap = 0.16 if n_bands > 1 else 0.0
                    br0 = b_r0 + (0.5 * r_gap if b_idx > 0 else 0.0)
                    br1 = max(br0 + 0.25, b_r1 - (0.5 * r_gap if b_idx < n_bands - 1 else 0.0))
                    b_tot_sz = max(sum(it[4] for it in b_items), 1)
                    a_cur = sec_lo
                    for _, _, _, lv_root, sz in b_items:
                        a_sh = (sec_hi - sec_lo) * (sz / b_tot_sz)
                        _place_lv_sector(lv_root, a_cur, a_cur + a_sh, br0, br1)
                        a_cur += a_sh

            # Place any orphan LV trees neatly outside r_lv_out.
            if orphan_lv_roots:
                tot_o = max(sum(sz for _, sz in orphan_lv_roots), 1)
                a_cur = 0.0
                for lv_root, sz in orphan_lv_roots:
                    a_sh = 2.0 * math.pi * (sz / tot_o)
                    _place_lv_sector(lv_root, a_cur, a_cur + a_sh, r_lv_out + 0.5, r_lv_out + 2.0)
                    a_cur += a_sh

    # 7. Place Microgrids with proud clearance outward from their MV PCC buses so 5-point stars pop!
    pcc_seen = defaultdict(int)
    for mg in microgrids or ():
        pcc = int(mg['pcc_bus']) - 1
        px, py = (float(coords[pcc, 0]), float(coords[pcc, 1])) if (0 <= pcc < n_buses and placed[pcc]) else (0.0, 0.0)
        slot = pcc_seen[pcc]
        pcc_seen[pcc] += 1
        cnt_at_pcc = max(1, len(pcc_mgs.get(pcc, ())))
        base_ang = math.atan2(py, px) if (abs(px) > 1e-5 or abs(py) > 1e-5) else (slot * 0.7)
        base_ang += (slot - 0.5 * (cnt_at_pcc - 1)) * 0.36
        internals = [int(b) - 1 for b in mg.get('internal_buses', ()) if 0 <= int(b) - 1 < n_buses]
        if not internals:
            continue
        inlet = internals[0]
        iface_pair = edge_id_to_pair.get(mg.get('interface_branch_id'))
        if iface_pair is not None:
            ia, ib = iface_pair
            if ia == pcc and ib in internals:
                inlet = ib
            elif ib == pcc and ia in internals:
                inlet = ia

        # Place microgrid inside a clean glowing pocket slightly outside its PCC.
        step0 = 0.52 if has_lv else 0.42
        ix = px + step0 * math.cos(base_ang)
        iy = py + step0 * math.sin(base_ang)
        coords[inlet, 0] = ix
        coords[inlet, 1] = iy
        placed[inlet] = True

        mg_set = set(internals)
        seen = {inlet}
        q = deque([inlet])
        kids_map = defaultdict(list)
        m_order = []
        while q:
            u = q.popleft()
            m_order.append(u)
            for w in sorted(mg_adj[u]):
                if w in mg_set and w not in seen:
                    seen.add(w)
                    kids_map[u].append(w)
                    q.append(w)
        mw = {}
        for u in reversed(m_order):
            mw[u] = 1.0 + sum(mw[c] for c in kids_map[u])

        st = [(inlet, ix, iy, base_ang - 0.72, base_ang + 0.72, 0)]
        while st:
            u, ux, uy, lo, hi, d = st.pop()
            ks = kids_map.get(u)
            if not ks:
                continue
            tw = sum(mw[c] for c in ks)
            cc = lo
            step = 0.24 if d == 0 else max(0.14, 0.22 / (1.0 + 0.22 * d))
            for c in ks:
                sh = (hi - lo) * (mw[c] / tw)
                mid = cc + 0.5 * sh
                cx_v = ux + step * math.cos(mid)
                cy_v = uy + step * math.sin(mid)
                coords[c, 0] = cx_v
                coords[c, 1] = cy_v
                placed[c] = True
                st.append((c, cx_v, cy_v, cc, cc + sh, d + 1))
                cc += sh
        for k, bid in enumerate(internals):
            if not placed[bid]:
                ang = base_ang + 0.35 * (k + 1)
                coords[bid, 0] = ix + 0.24 * math.cos(ang)
                coords[bid, 1] = iy + 0.24 * math.sin(ang)
                placed[bid] = True

    # Place any leftover disconnected buses on an outer clean halo.
    unplaced = np.flatnonzero(~placed)
    if len(unplaced) > 0:
        rad = float(np.hypot(coords[placed, 0], coords[placed, 1]).max()) + 1.0 if np.any(placed) else 2.0
        for i, bid in enumerate(unplaced.tolist()):
            ang = 2.0 * math.pi * i / max(1, len(unplaced))
            coords[bid, 0] = rad * math.cos(ang)
            coords[bid, 1] = rad * math.sin(ang)

    # Gentle horizontal aspect boost (1.22x) to fill widescreen 16:9 dispatch monitors harmoniously.
    coords[:, 0] *= 1.22
    return coords


def compute_layout_array(buses_raw, branches_raw, microgrids, source_sha256: str | None = None,
                         use_saved_layout: bool = False, cache_dir: Path | None = None) -> tuple[np.ndarray, bool]:
    """Compute or load cached (N, 2) float32 coordinates directly from parsed DAT records.

    Returns (coords, cache_hit).
    """
    n_buses = len(buses_raw)
    cached = load_cached_layout_array(source_sha256, n_buses, cache_dir)
    if cached is not None:
        return cached, True

    kvs = np.fromiter((float(b['key'][1]) for b in buses_raw), dtype=np.float32, count=n_buses)
    is_mg = np.fromiter((bool(b.get('microgrid_id')) for b in buses_raw), dtype=bool, count=n_buses)
    saved = ROOT / 'gmss/assets/layout.json'

    coords = None
    if use_saved_layout and saved.is_file():
        raw_layout = json.loads(saved.read_text(encoding='utf-8'))
        # Expand microgrids beside their PCC if missing from saved layout.
        for mg in microgrids or ():
            pt = raw_layout.get(str(mg['pcc_bus']))
            if pt is not None:
                for node, (dx, dy) in zip(mg['internal_buses'], ((.04, .025), (.08, .025), (.12, .05), (.12, 0))):
                    raw_layout.setdefault(str(node), [pt[0] + dx, pt[1] + dy])
        if all(str(i + 1) in raw_layout for i in range(n_buses)):
            base_arr = layout_dict_to_coords_array(raw_layout, n_buses)
            coords = _decongest_coords(base_arr, kvs, is_mg, microgrids)

    if coords is None:
        lookup = {b['key']: i for i, b in enumerate(buses_raw)}
        m = len(branches_raw)
        eu = np.empty(m, dtype=np.int32)
        ev = np.empty(m, dtype=np.int32)
        eids = np.empty(m, dtype=np.int32)
        for i, e in enumerate(branches_raw):
            eu[i] = lookup[e['from']]
            ev[i] = lookup[e['to']]
            eids[i] = int(e['source_line'])
        coords = _hierarchical_layout_arrays(n_buses, kvs, is_mg, eu, ev, microgrids, edge_ids=eids)

    if coords is None:
        # Fallback BFS schematic when no HV/MV hierarchy is present.
        lookup = {b['key']: i for i, b in enumerate(buses_raw)}
        graph = nx.Graph()
        graph.add_nodes_from(range(n_buses))
        graph.add_edges_from((lookup[e['from']], lookup[e['to']]) for e in branches_raw)
        coords = np.zeros((n_buses, 2), dtype=np.float32)
        for comp_idx, comp in enumerate(nx.connected_components(graph)):
            root = next((i for i in comp if buses_raw[i].get('subtype') == 'S'), min(comp))
            levels = defaultdict(list)
            for node, depth in nx.single_source_shortest_path_length(graph.subgraph(comp), root).items():
                levels[depth].append(node)
            max_d = max(levels, default=1) or 1
            for d, members in levels.items():
                members.sort()
                for row, node in enumerate(members):
                    coords[node, 0] = (d / max_d) * 4.0 - 2.0
                    coords[node, 1] = comp_idx * 3.0 + ((row + 0.5) / len(members)) * 3.0 - 1.5

    save_cached_layout_array(source_sha256, coords, cache_dir)
    return np.ascontiguousarray(coords, dtype=np.float32), False


def _voltage_tier(bus):
    if bus.get('microgrid_id'):
        return 'microgrid'
    kv = bus['key'][1]
    if kv >= 35:
        return 'main'
    if kv >= 1.0:
        return 'mv'
    return 'lv'


def _build_lv_clusters(buses, busmap, lines, trafos):
    """Group 0.4 kV non-microgrid distribution buses into transformer-fed LV clusters."""
    lv_ids = [b['id'] for b in buses if b['voltage_tier'] == 'lv']
    if not lv_ids:
        return []
    lv_set = set(lv_ids)
    adj = defaultdict(list)
    for e in lines:
        a, b = e['from'], e['to']
        if a in lv_set and b in lv_set:
            adj[a].append(b)
            adj[b].append(a)
    for e in trafos:
        a, b = e['from'], e['to']
        if a in lv_set and b in lv_set:
            adj[a].append(b)
            adj[b].append(a)

    visited = set()
    components = []
    for root in lv_ids:
        if root in visited:
            continue
        comp = []
        queue = deque([root])
        visited.add(root)
        while queue:
            u = queue.popleft()
            comp.append(u)
            for v in adj[u]:
                if v not in visited:
                    visited.add(v)
                    queue.append(v)
        components.append(comp)

    bus_comp = {node: idx for idx, comp in enumerate(components) for node in comp}
    comp_trafos = defaultdict(list)
    for e in trafos + lines:
        a, b = e['from'], e['to']
        a_lv, b_lv = a in lv_set, b in lv_set
        if a_lv != b_lv:
            lv_node = a if a_lv else b
            hv_node = b if a_lv else a
            if busmap[hv_node]['voltage_tier'] in ('mv', 'main'):
                comp_trafos[bus_comp[lv_node]].append((hv_node, lv_node, e))

    raw_clusters = []
    for idx, comp in enumerate(components):
        ties = comp_trafos.get(idx, [])
        if ties:
            ties.sort(key=lambda item: (item[0], item[1], item[2]['id']))
            hv_bus, lv_root, rep_edge = ties[0]
            trafo_ids = [item[2]['id'] for item in ties]
            hv_buses = sorted({item[0] for item in ties})
        else:
            hv_bus, lv_root, rep_edge = None, min(comp), None
            trafo_ids, hv_buses = [], []
        raw_clusters.append((hv_bus or 0, lv_root, comp, hv_bus, hv_buses, trafo_ids, rep_edge))

    raw_clusters.sort(key=lambda item: (item[0], item[1]))
    width = 4 if len(raw_clusters) >= 1000 else 3
    clusters = []
    for c_idx, (_, lv_root, comp, hv_bus, hv_buses, trafo_ids, rep_edge) in enumerate(raw_clusters, 1):
        cid = f'LV-{c_idx:0{width}d}'
        part_counts = defaultdict(int)
        load_mw = 0.0
        vms = []
        for bid in comp:
            b = busmap[bid]
            b['lv_cluster_id'] = cid
            if b['partition_id'] is not None:
                part_counts[b['partition_id']] += 1
            load_mw += b['load_mw'] or 0.0
            if b['vm'] is not None:
                vms.append(b['vm'])
        primary_part = max(part_counts, key=part_counts.get) if part_counts else None
        hv_name = busmap[hv_bus]['name'] if hv_bus is not None else '独立低压'
        hv_kv = busmap[hv_bus]['kv'] if hv_bus is not None else 0.4
        clusters.append({
            'id': cid,
            'name': f'台区 {c_idx:0{width}d} · {hv_name}',
            'hv_bus': hv_bus,
            'hv_buses': hv_buses,
            'hv_name': hv_name,
            'hv_kv': hv_kv,
            'lv_root_bus': lv_root,
            'trafo_id': rep_edge['id'] if rep_edge else None,
            'trafo_ids': trafo_ids,
            'bus_count': len(comp),
            'internal_line_count': 0,
            'partition_ids': sorted(part_counts),
            'primary_partition_id': primary_part,
            'load_mw': round(load_mw, 4),
            'min_vm': min(vms) if vms else None,
            'max_vm': max(vms) if vms else None,
            'max_loading': rep_edge.get('loading') if rep_edge else None,
            'center': [0.0, 0.0],
        })

    cluster_by_id = {c['id']: c for c in clusters}
    for e in lines:
        ca = busmap[e['from']].get('lv_cluster_id')
        cb = busmap[e['to']].get('lv_cluster_id')
        if ca and ca == cb:
            e['lv_cluster_id'] = ca
            e['is_lv_internal'] = True
            cluster_by_id[ca]['internal_line_count'] += 1
    for e in trafos:
        ca = busmap[e['from']].get('lv_cluster_id')
        cb = busmap[e['to']].get('lv_cluster_id')
        if ca and ca == cb:
            e['lv_cluster_id'] = ca
            e['is_lv_internal'] = True
        elif ca or cb:
            cid = ca or cb
            e['lv_cluster_id'] = cid
            e['is_lv_trafo'] = True
            loading = e.get('loading')
            if loading is not None:
                prev = cluster_by_id[cid]['max_loading']
                if prev is None or loading > prev:
                    cluster_by_id[cid]['max_loading'] = loading
    return clusters


def _hierarchical_layout(buses, busmap, lines, trafos, microgrids, lv_clusters):
    """Compatibility wrapper exposing the upgraded dispersed radial-sector layout."""
    n_buses = len(buses)
    if not n_buses:
        return None
    kvs = np.fromiter((float(b['kv']) for b in buses), dtype=np.float32, count=n_buses)
    is_mg = np.fromiter((b['layer'] == 'microgrid' for b in buses), dtype=bool, count=n_buses)
    all_edges = lines + trafos
    m = len(all_edges)
    eu = np.empty(m, dtype=np.int32)
    ev = np.empty(m, dtype=np.int32)
    eids = np.empty(m, dtype=np.int32)
    id_to_idx = {b['id']: i for i, b in enumerate(buses)}
    for i, e in enumerate(all_edges):
        eu[i] = id_to_idx[e['from']]
        ev[i] = id_to_idx[e['to']]
        eids[i] = int(e['id'])
    coords = _hierarchical_layout_arrays(n_buses, kvs, is_mg, eu, ev, microgrids, edge_ids=eids)
    if coords is None:
        return None
    xs = coords[:, 0].tolist()
    ys = coords[:, 1].tolist()
    return {str(buses[i]['id']): [xs[i], ys[i]] for i in range(n_buses)}


def topology(model, parts, label, result=None, use_saved_layout=True, prepared_layout=None,
             source_sha256: str | None = None, cache_dir: Path | None = None):
    expansion = model.get('expansion')
    lookup = {b['key']: i + 1 for i, b in enumerate(model['buses'])}
    membership = {node: p['id'] for p in parts for node in p['internal_buses']}
    boundaries = {node for p in parts for node in p.get('boundary_internal_buses', [])}
    if parts and not any('boundary_internal_buses' in p for p in parts):
        boundaries = {node for p in parts for node in p['boundary_buses']}
    group_sizes = np.bincount(model['group_index'])
    rows = result.get('bus_results', []) if result else []
    buses = []
    for i, b in enumerate(model['buses']):
        r = rows[i] if rows else {}
        tier = _voltage_tier(b)
        buses.append({'id': i + 1, 'name': b['key'][0], 'kv': b['key'][1],
                      'type': b['subtype'].strip() or 'PQ',
                      'layer': 'microgrid' if b.get('microgrid_id') else 'main' if b['key'][1] >= 35 else 'distribution',
                      'voltage_tier': tier, 'lv_cluster_id': None,
                      'microgrid_id': b.get('microgrid_id'), 'data_origin': b.get('data_origin', 'source_dat'),
                      'partition_id': membership.get(i + 1), 'is_boundary': i + 1 in boundaries or b['key'][1] >= 35,
                      'solver_role': 'coordinator' if b['key'][1] >= 35 else 'boundary' if i + 1 in boundaries else 'interior',
                      'merged_group_count': int(group_sizes[model['group_index'][i]]),
                      'neighbor_partition_ids': [], 'interface_ids': [], 'has_main_interface': False,
                      'vm': r.get('vm_pu'), 'va': r.get('va_degree'),
                      'p': r.get('net_p_injection_mw'), 'q': r.get('net_q_injection_mvar'),
                      'load_mw': b['load_p'], 'load_q_mvar': b['load_q'], 'sgen_mw': b['gen_p'],
                      'kind': 'slack' if b['subtype'] == 'S' else 'source' if b['gen_p'] else 'load' if b['load_p'] else 'bus'})
        if expansion:
            area, original_name = split_bus_name(expansion, b['key'][0])
            buses[-1].update(area_id=area, original_name=original_name)
    busmap = {b['id']: b for b in buses}
    flows = {r['source_line']: r for r in result.get('branch_results', [])} if result else {}
    lines, trafos = [], []
    tie_pairs = {(tie['from'], tie['to']) for tie in expansion['interties']} if expansion else set()
    for edge in model['branches']:
        a, b = lookup[edge['from']], lookup[edge['to']]
        r = flows.get(edge['source_line'], {})
        row = {'id': edge['source_line'], 'source_line': edge['source_line'],
               'name': f"{'LINE' if edge['kind']=='L' else 'TRAFO'}-{edge['source_line']}",
               'input_source_line': edge.get('input_source_line', edge['source_line']),
               'data_origin': edge.get('data_origin', 'source_dat'), 'microgrid_id': edge.get('microgrid_id'),
               'from': a, 'to': b, 'loading': r.get('current_loading_percent'),
               'p': r.get('p_from_mw'), 'q': r.get('q_from_mvar'),
               'p_to': r.get('p_to_mw'), 'q_to': r.get('q_to_mvar'),
               'rate_mva': edge['rate_mva'], 'r_pu': edge['r'], 'x_pu': edge['x'],
               'input_r_pu': edge['input_r_pu'], 'input_x_pu': edge['input_x_pu'],
               'impedance_base_mva': edge['impedance_base_mva'], 'impedance_scale': edge['impedance_scale'],
               'apparent_power_loading_percent': r.get('apparent_power_loading_percent'),
               'tap': edge['tap'], 'ideal': edge['regularized'],
               'half_g_pu': edge['half_y'].real, 'half_b_pu': edge['half_y'].imag,
               'from_layer': busmap[a]['layer'], 'to_layer': busmap[b]['layer'],
               'from_tier': busmap[a]['voltage_tier'], 'to_tier': busmap[b]['voltage_tier'],
               'is_cut_edge': membership.get(a) is not None and membership.get(b) is not None and membership.get(a) != membership.get(b),
               'in_service': True}
        if membership.get(a) != membership.get(b):
            for own, other in ((a, b), (b, a)):
                busmap[own]['interface_ids'].append(edge['source_line'])
                other_part = membership.get(other)
                if other_part is not None and other_part not in busmap[own]['neighbor_partition_ids']:
                    busmap[own]['neighbor_partition_ids'].append(other_part)
                if other_part is None:
                    busmap[own]['has_main_interface'] = True
        if expansion:
            row['is_intertie'] = (edge['from'][0], edge['to'][0]) in tie_pairs
        if edge['kind'] == 'L':
            row['max_i_ka'] = edge['rate_mva'] / (math.sqrt(3) * edge['from'][1]) if edge['rate_mva'] else None
            lines.append(row)
        else:
            row.update(hv=a, lv=b, hv_kv=edge['from'][1], lv_kv=edge['to'][1], sn_mva=edge['rate_mva'],
                       p_hv=row['p'], q_hv=row['q'], hv_layer=row['from_layer'], lv_layer=row['to_layer'],
                       is_interface={row['from_layer'], row['to_layer']} == {'main', 'distribution'},
                       is_microgrid_interface='microgrid' in (row['from_layer'], row['to_layer']) and row['from_layer'] != row['to_layer'],
                       vm_hv=busmap[a]['vm'], vm_lv=busmap[b]['vm'])
            trafos.append(row)
    microgrids = deepcopy(model.get('microgrids', []))
    for mg in microgrids:
        busmap[mg['pcc_bus']]['microgrid_name'] = mg['name']
        busmap[mg['pcc_bus']]['connected_microgrid_id'] = mg['id']
        for node in mg['internal_buses']:
            busmap[node]['microgrid_name'] = mg['name']
        if expansion:
            for node in mg['internal_buses']:
                busmap[node]['area_id'] = busmap[mg['pcc_bus']]['area_id']
    lv_clusters = _build_lv_clusters(buses, busmap, lines, trafos)

    # Layout resolution: prepared_layout -> expansion -> persistent .npz cache -> dispersed solver.
    if prepared_layout is not None:
        if isinstance(prepared_layout, np.ndarray):
            layout = coords_array_to_layout_dict(prepared_layout)
        else:
            layout = dict(prepared_layout)
    elif expansion:
        layout = dict(expanded_layout(expansion, buses) or {})
        missing = {str(b['id']) for b in buses} - set(layout)
        if missing:
            coords, _ = compute_layout_array(
                model['buses'], model['branches'], microgrids,
                source_sha256=source_sha256, use_saved_layout=False, cache_dir=cache_dir,
            )
            layout = coords_array_to_layout_dict(coords)
    else:
        coords, _ = compute_layout_array(
            model['buses'], model['branches'], microgrids,
            source_sha256=source_sha256, use_saved_layout=use_saved_layout, cache_dir=cache_dir,
        )
        layout = coords_array_to_layout_dict(coords)

    layout = {str(b['id']): layout[str(b['id'])] for b in buses}
    for cl in lv_clusters:
        pt = layout.get(str(cl['lv_root_bus']))
        if pt is not None:
            cl['center'] = pt

    # Per-voltage-level device counts & transformer voltage pairs
    vl_map = {}
    for b in buses:
        kv = round(float(b['kv']), 4)
        rec = vl_map.get(kv)
        if rec is None:
            rec = {'kv': kv, 'bus_count': 0, 'line_count': 0, 'trafo_hv_count': 0,
                   'trafo_connected_count': 0, 'main_buses': 0, 'dist_buses': 0, 'mg_buses': 0}
            vl_map[kv] = rec
        rec['bus_count'] += 1
        if b['layer'] == 'main':
            rec['main_buses'] += 1
        elif b['layer'] == 'microgrid':
            rec['mg_buses'] += 1
        else:
            rec['dist_buses'] += 1
    for e in lines:
        kv = round(float(busmap[e['from']]['kv']), 4)
        if kv in vl_map:
            vl_map[kv]['line_count'] += 1
    trafo_pairs = defaultdict(int)
    for e in trafos:
        hv_kv = round(float(e['hv_kv']), 4)
        lv_kv = round(float(e['lv_kv']), 4)
        hi_kv, lo_kv = (hv_kv, lv_kv) if hv_kv >= lv_kv else (lv_kv, hv_kv)
        trafo_pairs[(hi_kv, lo_kv)] += 1
        if hi_kv in vl_map:
            vl_map[hi_kv]['trafo_hv_count'] += 1
            vl_map[hi_kv]['trafo_connected_count'] += 1
        if lo_kv in vl_map and lo_kv != hi_kv:
            vl_map[lo_kv]['trafo_connected_count'] += 1
    total_bus_n = max(1, len(buses))
    voltage_levels = []
    for kv in sorted(vl_map, reverse=True):
        rec = vl_map[kv]
        rec['bus_ratio_pct'] = round(rec['bus_count'] * 100.0 / total_bus_n, 4)
        voltage_levels.append(rec)
    transformer_voltage_pairs = [
        {'hv_kv': hi, 'lv_kv': lo, 'pair': f'{hi:g} / {lo:g} kV', 'count': cnt}
        for (hi, lo), cnt in sorted(trafo_pairs.items(), key=lambda x: (-x[0][0], -x[0][1]))
    ]
    main_dist_ties = dist_dist_ties = dist_mg_ties = 0
    for e in lines + trafos:
        pa, pb = membership.get(e['from']), membership.get(e['to'])
        if pa != pb:
            la, lb = e['from_layer'], e['to_layer']
            if 'microgrid' in (la, lb):
                dist_mg_ties += 1
            elif pa is None or pb is None:
                main_dist_ties += 1
            else:
                dist_dist_ties += 1
    boundary_endpoint_count = sum(bool(b['interface_ids']) for b in buses)

    # Distinct, adjacent-contrasting graph-colored hex palette per partition.
    color_hex, _ = assign_partition_colors(parts, lines=lines, trafos=trafos, membership=membership)
    serial_parts = []
    for p in parts:
        sp = {k: v for k, v in p.items() if k not in ('internal', 'boundary')}
        sp['color'] = color_hex.get(p['id'], '#38bdf8')
        serial_parts.append(sp)

    finite_vm = [p['max_vm_delta_vs_full_pu'] for p in parts if p.get('max_vm_delta_vs_full_pu') is not None]
    finite_va = [p['max_va_delta_vs_full_deg'] for p in parts if p.get('max_va_delta_vs_full_deg') is not None]
    scenario = {'label': label, 'bus_count': len(buses), 'line_count': len(lines), 'trafo_count': len(trafos),
                'load_count': sum(bool(b['load_mw']) for b in buses),
                'load_mw': sum(b['load_mw'] for b in buses), 'sgen_mw': sum(b['sgen_mw'] for b in buses),
                'buses': buses, 'lines': lines, 'trafos': trafos, 'microgrids': microgrids,
                'lv_clusters': lv_clusters, 'partitions': serial_parts,
                'voltage_levels': voltage_levels, 'transformer_voltage_pairs': transformer_voltage_pairs,
                'layers': {'main_bus_count': sum(b['layer'] == 'main' for b in buses),
                           'distribution_bus_count': sum(b['layer'] == 'distribution' for b in buses),
                           'mv_bus_count': sum(b['voltage_tier'] == 'mv' for b in buses),
                           'lv_bus_count': sum(b['voltage_tier'] == 'lv' for b in buses),
                           'lv_cluster_count': len(lv_clusters),
                           'microgrid_bus_count': sum(b['layer'] == 'microgrid' for b in buses),
                           'microgrid_interface_count': len(microgrids),
                           'interface_trafo_count': sum(t['is_interface'] for t in trafos)},
                'summary': {'parts': len(parts), 'converged': sum(p['converged'] is True for p in parts),
                            'distribution_parts': sum(p.get('subsystem_type') != 'microgrid' for p in parts),
                            'microgrid_parts': len(microgrids),
                            'boundary_buses': len(boundaries),
                            'boundary_endpoint_buses': boundary_endpoint_count,
                            'cut_edges': sum(e['is_cut_edge'] for e in lines),
                            'boundary_trafos': sum(t['is_interface'] for t in trafos),
                            'total_boundary_ties': main_dist_ties + dist_dist_ties + dist_mg_ties,
                            'main_dist_ties': main_dist_ties,
                            'dist_dist_ties': dist_dist_ties,
                            'dist_mg_ties': dist_mg_ties,
                            'max_vm_error': max(finite_vm, default=None), 'max_va_error': max(finite_va, default=None)},
                'result_status': 'computed' if result else 'waiting', 'coordinate_source': 'electrical_graph_layout',
                'base_mva': model['base'], 'impedance_policy': model.get('impedance_policy'),
                'loading_summary': {k: result[k] for k in ('L_loading', 'T_loading')} if result else {},
                'partitioning': model.get('partitioning'),
                'source_bus_count': model.get('source_bus_count', len(buses)),
                'source_branch_count': model.get('source_branch_count', len(lines) + len(trafos)),
                'microgrid_note': f"DAT 包含 {len(microgrids)} 个微网子系统" if microgrids else 'DAT 未定义微网子系统'}
    if expansion:
        scenario['expansion'] = expansion
        scenario['areas'] = []
        for prefix in expansion['area_prefixes']:
            members = [b for b in buses if b['area_id'] == prefix]
            coords_m = [layout[str(b['id'])] for b in members]
            scenario['areas'].append({'id': prefix, 'label': f'{prefix} 区', 'bus_count': len(members),
                                      'center': [(min(p[0] for p in coords_m) + max(p[0] for p in coords_m)) / 2,
                                                 (min(p[1] for p in coords_m) + max(p[1] for p in coords_m)) / 2]})
    return {'layout': layout, 'scenario': scenario}


def apply_results_to_topology(initial_payload, model, parts, result):
    """Return a new solved topology payload without recomputing static layout/clusters."""
    init_scen = initial_payload['scenario']
    bus_rows = result.get('bus_results', [])
    buses = []
    vm_by_id = {}
    cl_min_vm = {}
    cl_max_vm = {}
    for b, r in zip(init_scen['buses'], bus_rows):
        vm = r.get('vm_pu')
        nb = dict(b)
        nb['vm'] = vm
        nb['va'] = r.get('va_degree')
        nb['p'] = r.get('net_p_injection_mw')
        nb['q'] = r.get('net_q_injection_mvar')
        buses.append(nb)
        vm_by_id[nb['id']] = vm
        cid = nb.get('lv_cluster_id')
        if cid is not None and vm is not None:
            prev_min = cl_min_vm.get(cid)
            if prev_min is None or vm < prev_min:
                cl_min_vm[cid] = vm
            prev_max = cl_max_vm.get(cid)
            if prev_max is None or vm > prev_max:
                cl_max_vm[cid] = vm

    flows = {r['source_line']: r for r in result.get('branch_results', [])}
    lines = []
    for e in init_scen['lines']:
        r = flows.get(e['source_line'], {})
        ne = dict(e)
        ne['loading'] = r.get('current_loading_percent')
        ne['p'] = r.get('p_from_mw')
        ne['q'] = r.get('q_from_mvar')
        ne['p_to'] = r.get('p_to_mw')
        ne['q_to'] = r.get('q_to_mvar')
        ne['apparent_power_loading_percent'] = r.get('apparent_power_loading_percent')
        lines.append(ne)

    cl_max_loading = {}
    trafos = []
    for e in init_scen['trafos']:
        r = flows.get(e['source_line'], {})
        loading = r.get('current_loading_percent')
        ne = dict(e)
        ne['loading'] = loading
        ne['p'] = r.get('p_from_mw')
        ne['q'] = r.get('q_from_mvar')
        ne['p_to'] = r.get('p_to_mw')
        ne['q_to'] = r.get('q_to_mvar')
        ne['apparent_power_loading_percent'] = r.get('apparent_power_loading_percent')
        ne['p_hv'] = ne['p']
        ne['q_hv'] = ne['q']
        ne['vm_hv'] = vm_by_id.get(ne['hv'])
        ne['vm_lv'] = vm_by_id.get(ne['lv'])
        trafos.append(ne)
        if ne.get('is_lv_trafo') and loading is not None:
            cid = ne.get('lv_cluster_id')
            if cid is not None:
                prev = cl_max_loading.get(cid)
                if prev is None or loading > prev:
                    cl_max_loading[cid] = loading

    lv_clusters = []
    for cl in init_scen.get('lv_clusters', []):
        nc = dict(cl)
        cid = nc['id']
        nc['min_vm'] = cl_min_vm.get(cid)
        nc['max_vm'] = cl_max_vm.get(cid)
        ml = cl_max_loading.get(cid)
        if ml is None and nc.get('trafo_id') is not None:
            ml = flows.get(nc['trafo_id'], {}).get('current_loading_percent')
        nc['max_loading'] = ml
        lv_clusters.append(nc)

    init_color_map = {p['id']: p.get('color') for p in init_scen.get('partitions', ())}
    serial_parts = []
    for p in parts:
        sp = {k: v for k, v in p.items() if k not in ('internal', 'boundary')}
        sp['color'] = init_color_map.get(p['id']) or p.get('color') or '#38bdf8'
        serial_parts.append(sp)

    finite_vm = [p['max_vm_delta_vs_full_pu'] for p in parts if p.get('max_vm_delta_vs_full_pu') is not None]
    finite_va = [p['max_va_delta_vs_full_deg'] for p in parts if p.get('max_va_delta_vs_full_deg') is not None]
    summary = dict(init_scen['summary'])
    summary['converged'] = sum(p['converged'] is True for p in parts)
    summary['max_vm_error'] = max(finite_vm, default=None)
    summary['max_va_error'] = max(finite_va, default=None)

    scenario = dict(init_scen)
    scenario['buses'] = buses
    scenario['lines'] = lines
    scenario['trafos'] = trafos
    scenario['microgrids'] = [dict(m) for m in init_scen.get('microgrids', [])]
    scenario['lv_clusters'] = lv_clusters
    scenario['partitions'] = serial_parts
    scenario['summary'] = summary
    scenario['result_status'] = 'computed'
    scenario['loading_summary'] = {k: result[k] for k in ('L_loading', 'T_loading')}
    scenario['partitioning'] = model.get('partitioning')
    return {'layout': initial_payload['layout'], 'scenario': scenario}
