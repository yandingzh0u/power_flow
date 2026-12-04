"""Browser payloads derived from original DAT identities and computed results."""
from __future__ import annotations
from collections import defaultdict, deque
from pathlib import Path
import json
import math
from copy import deepcopy

import networkx as nx
from .expansion import expanded_layout, split_bus_name

ROOT = Path(__file__).resolve().parents[1]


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

    # Connected components of the 0.4 kV distribution subgraph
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


def _radial_tree_place(root_id, root_pos, base_angle, wedge_span, children, weights, step_fn, layout):
    """Lay out a tree radially outward from root_pos using subtree-weighted angular wedges."""
    stack = [(root_id, root_pos, base_angle - wedge_span / 2, base_angle + wedge_span / 2, 0)]
    while stack:
        u, (ux, uy), a_lo, a_hi, depth = stack.pop()
        kids = children.get(u)
        if not kids:
            continue
        total_w = sum(weights[c] for c in kids)
        cursor = a_lo
        step = step_fn(depth)
        for c in kids:
            share = (a_hi - a_lo) * (weights[c] / total_w)
            mid = cursor + share / 2
            cx = ux + step * math.cos(mid)
            cy = uy + step * math.sin(mid)
            layout[str(c)] = [cx, cy]
            stack.append((c, (cx, cy), cursor, cursor + share, depth + 1))
            cursor += share


def _hierarchical_layout(buses, busmap, lines, trafos, microgrids, lv_clusters):
    """Fast multi-tier 2D engineering schematic: meshed main core -> radial MV -> MG & LV clusters."""
    main_ids = [b['id'] for b in buses if b['voltage_tier'] == 'main']
    mv_ids = [b['id'] for b in buses if b['voltage_tier'] == 'mv']
    if not main_ids or not mv_ids:
        return None
    main_set = set(main_ids)
    mv_set = set(mv_ids)
    layout = {}

    # 1. Meshed Main Grid core (220/110 kV) using deterministic spring layout
    main_g = nx.Graph()
    main_g.add_nodes_from(main_ids)
    for e in lines + trafos:
        if e['from'] in main_set and e['to'] in main_set:
            main_g.add_edge(e['from'], e['to'])
    k_val = 2.0 / math.sqrt(max(len(main_ids), 1))
    raw_main = nx.spring_layout(main_g, seed=42, k=k_val, iterations=50)
    xs = [p[0] for p in raw_main.values()]
    ys = [p[1] for p in raw_main.values()]
    cx = (min(xs) + max(xs)) / 2
    cy = (min(ys) + max(ys)) / 2
    span_x = max(max(xs) - min(xs), 1e-6)
    span_y = max(max(ys) - min(ys), 1e-6)
    for nid, (px, py) in raw_main.items():
        layout[str(nid)] = [(px - cx) / span_x * 1.15, (py - cy) / span_y * 0.90]

    # 2. MV Feeders (10/20 kV) radiating cleanly outward from main-grid substations
    mv_adj = defaultdict(list)
    mv_roots = defaultdict(list)
    for e in lines + trafos:
        a, b = e['from'], e['to']
        if a in mv_set and b in mv_set:
            mv_adj[a].append(b)
            mv_adj[b].append(a)
        elif a in main_set and b in mv_set:
            mv_roots[a].append(b)
        elif b in main_set and a in mv_set:
            mv_roots[b].append(a)

    # Multi-source BFS from main substations to form a spanning forest of MV feeders
    mv_children = defaultdict(list)
    mv_visited = set()
    bfs = deque()
    for root in sorted(mv_roots):
        for child in sorted(set(mv_roots[root])):
            if child not in mv_visited:
                mv_visited.add(child)
                mv_children[root].append(child)
                bfs.append(child)
    order = []
    while bfs:
        u = bfs.popleft()
        order.append(u)
        for v in sorted(mv_adj[u]):
            if v not in mv_visited:
                mv_visited.add(v)
                mv_children[u].append(v)
                bfs.append(v)

    # Boost angular weight slightly for MV buses hosting LV clusters or microgrids
    mg_pcc_count = defaultdict(int)
    for mg in microgrids:
        mg_pcc_count[mg['pcc_bus']] += 1
    lv_hv_count = defaultdict(int)
    for cl in lv_clusters:
        if cl['hv_bus'] is not None:
            lv_hv_count[cl['hv_bus']] += 1

    mv_weights = {}
    for u in reversed(order):
        w = 1.0 + 0.6 * lv_hv_count[u] + 1.2 * mg_pcc_count[u]
        mv_weights[u] = w + sum(mv_weights[c] for c in mv_children[u])

    # Sort substations around the main grid by outward angle so neighboring feeders don't collide
    active_roots = [r for r in mv_roots if mv_children[r]]
    for root in active_roots:
        rx, ry = layout[str(root)]
        base_ang = math.atan2(ry, rx) if (abs(rx) > 1e-6 or abs(ry) > 1e-6) else 0.0
        tot_w = sum(mv_weights[c] for c in mv_children[root])
        wedge = min(1.45, max(0.32, 0.24 + 0.035 * math.sqrt(tot_w)))
        _radial_tree_place(
            root, (rx, ry), base_ang, wedge, mv_children, mv_weights,
            lambda d: 0.095 if d == 0 else max(0.018, 0.042 / (1.0 + 0.16 * d)),
            layout,
        )

    # Place any unvisited MV nodes gracefully on an outer ring
    orphan_mv = [nid for nid in mv_ids if str(nid) not in layout]
    for idx, nid in enumerate(orphan_mv):
        ang = 2 * math.pi * idx / max(1, len(orphan_mv))
        layout[str(nid)] = [1.45 * math.cos(ang), 1.15 * math.sin(ang)]

    # 3. Microgrids anchored off their MV PCC buses
    mg_adj = defaultdict(list)
    for e in lines:
        if e.get('microgrid_id'):
            mg_adj[e['from']].append(e['to'])
            mg_adj[e['to']].append(e['from'])
    pcc_mg_seen = defaultdict(int)
    for mg in microgrids:
        pcc = mg['pcc_bus']
        px, py = layout.get(str(pcc), [0.0, 0.0])
        slot = pcc_mg_seen[pcc]
        pcc_mg_seen[pcc] += 1
        base_ang = math.atan2(py, px) + (slot - 0.5 * (mg_pcc_count[pcc] - 1)) * 0.45
        inlet = mg['internal_buses'][0]
        # Find actual inlet connected by interface transformer
        iface = next((e for e in trafos if e['id'] == mg['interface_branch_id']), None)
        if iface is not None:
            inlet = iface['to'] if iface['from'] == pcc else iface['from']
        ix = px + 0.036 * math.cos(base_ang)
        iy = py + 0.036 * math.sin(base_ang)
        layout[str(inlet)] = [ix, iy]
        mg_set = set(mg['internal_buses'])
        kids = defaultdict(list)
        seen = {inlet}
        q = deque([inlet])
        m_order = []
        while q:
            u = q.popleft()
            m_order.append(u)
            for v in sorted(mg_adj[u]):
                if v in mg_set and v not in seen:
                    seen.add(v)
                    kids[u].append(v)
                    q.append(v)
        m_weights = {}
        for u in reversed(m_order):
            m_weights[u] = 1.0 + sum(m_weights[c] for c in kids[u])
        _radial_tree_place(
            inlet, (ix, iy), base_ang, 1.35, kids, m_weights,
            lambda d: 0.022 if d == 0 else 0.016, layout,
        )
        for bid in mg['internal_buses']:
            layout.setdefault(str(bid), [ix, iy])

    # 4. LV Clusters (0.4 kV substations) anchored right beside their parent MV bus,
    # with clean compact radial trees inside each cluster for instant crisp drill-down.
    lv_adj = defaultdict(list)
    for e in lines + trafos:
        if e.get('is_lv_internal'):
            lv_adj[e['from']].append(e['to'])
            lv_adj[e['to']].append(e['from'])
    hv_seen = defaultdict(int)
    for cl in lv_clusters:
        hv = cl['hv_bus']
        hx, hy = layout.get(str(hv), [0.0, 0.0]) if hv is not None else [0.0, 0.0]
        slot = hv_seen[hv]
        hv_seen[hv] += 1
        total_at_hv = max(1, lv_hv_count.get(hv, 1))
        base_ang = math.atan2(hy, hx) if (abs(hx) > 1e-6 or abs(hy) > 1e-6) else 0.0
        ang = base_ang + (slot - (total_at_hv - 1) / 2) * 0.42
        cx_l = hx + 0.026 * math.cos(ang)
        cy_l = hy + 0.026 * math.sin(ang)
        cl['center'] = [cx_l, cy_l]
        root = cl['lv_root_bus']
        layout[str(root)] = [cx_l, cy_l]
        kids = defaultdict(list)
        seen = {root}
        q = deque([root])
        c_order = []
        while q:
            u = q.popleft()
            c_order.append(u)
            for v in lv_adj[u]:
                if v not in seen:
                    seen.add(v)
                    kids[u].append(v)
                    q.append(v)
        c_weights = {}
        for u in reversed(c_order):
            c_weights[u] = 1.0 + sum(c_weights[c] for c in kids[u])
        _radial_tree_place(
            root, (cx_l, cy_l), ang, 2 * math.pi * 0.92, kids, c_weights,
            lambda d: max(0.0022, 0.0085 / (1.0 + 0.28 * d)), layout,
        )

    return layout


def topology(model, parts, label, result=None, use_saved_layout=True, prepared_layout=None):
    expansion = model.get('expansion')
    lookup = {b['key']: i + 1 for i, b in enumerate(model['buses'])}
    membership = {node: p['id'] for p in parts for node in p['internal_buses']}
    boundaries = {node for p in parts for node in p.get('boundary_internal_buses', [])}
    # Compatibility with saved/legacy partitions.
    if parts and not any('boundary_internal_buses' in p for p in parts):
        boundaries = {node for p in parts for node in p['boundary_buses']}
    import numpy as np
    group_sizes = np.bincount(model['group_index'])
    rows = result.get('bus_results', []) if result else []
    buses = []
    for i, b in enumerate(model['buses']):
        r = rows[i] if rows else {}
        tier = _voltage_tier(b)
        buses.append({'id': i+1, 'name': b['key'][0], 'kv': b['key'][1],
                      'type': b['subtype'].strip() or 'PQ',
                      'layer': 'microgrid' if b.get('microgrid_id') else 'main' if b['key'][1] >= 35 else 'distribution',
                      'voltage_tier': tier, 'lv_cluster_id': None,
                      'microgrid_id': b.get('microgrid_id'), 'data_origin': b.get('data_origin', 'source_dat'),
                      'partition_id': membership.get(i+1), 'is_boundary': i+1 in boundaries or b['key'][1] >= 35,
                      'solver_role': 'coordinator' if b['key'][1] >= 35 else 'boundary' if i+1 in boundaries else 'interior',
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
    saved = ROOT / 'gmss/assets/layout.json'
    if prepared_layout is not None:
        layout = prepared_layout
    elif expansion:
        layout = expanded_layout(expansion, buses) or {}
    elif use_saved_layout and saved.exists():
        layout = json.loads(saved.read_text())
    else:
        layout = {}
    layout = dict(layout)
    # Keep existing coordinates stable when DAT contains additional buses.
    # Spread each four-bus circuit beside its PCC; these are electrical drawings.
    for mg in microgrids:
        point = layout.get(str(mg['pcc_bus']))
        if point is not None:
            for node, (dx, dy) in zip(mg['internal_buses'], ((.04, .025), (.08, .025), (.12, .05), (.12, 0))):
                layout.setdefault(str(node), [point[0] + dx, point[1] + dy])
    missing = {str(b['id']) for b in buses} - set(layout)
    if missing:
        hier = _hierarchical_layout(buses, busmap, lines, trafos, microgrids, lv_clusters)
        if hier is not None:
            layout = hier
            missing = {str(b['id']) for b in buses} - set(layout)
    if missing:
        graph = nx.Graph()
        graph.add_nodes_from(b['id'] for b in buses)
        graph.add_edges_from((e['from'], e['to']) for e in lines + trafos)
        # Fallback BFS schematic layout when no HV/MV hierarchy is present.
        layout = {}
        for component_index, component in enumerate(nx.connected_components(graph)):
            root = next((b['id'] for b in buses if b['type'] == 'S' and b['id'] in component), min(component))
            levels = {}
            for node, depth in nx.single_source_shortest_path_length(graph.subgraph(component), root).items():
                levels.setdefault(depth, []).append(node)
            max_depth = max(levels, default=1) or 1
            for depth, members in levels.items():
                for row, node in enumerate(members):
                    layout[str(node)] = [depth/max_depth*2-1, component_index*2.5 + (row+.5)/len(members)*2-1]
    layout = {str(b['id']): layout[str(b['id'])] for b in buses}
    # Sync cluster centers with final layout (including when prepared_layout is reused)
    for cl in lv_clusters:
        pt = layout.get(str(cl['lv_root_bus']))
        if pt is not None:
            cl['center'] = pt
    # Per-voltage-level device counts & transformer voltage pairs (Table F-1 ZPW-PF-FQ-001)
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

    serial_parts = [{k: v for k, v in p.items() if k not in ('internal', 'boundary')} for p in parts]
    finite_vm = [p['max_vm_delta_vs_full_pu'] for p in parts if p.get('max_vm_delta_vs_full_pu') is not None]
    finite_va = [p['max_va_delta_vs_full_deg'] for p in parts if p.get('max_va_delta_vs_full_deg') is not None]
    scenario = {'label': label, 'bus_count': len(buses), 'line_count': len(lines), 'trafo_count': len(trafos),
                'load_count': sum(bool(b['load_mw']) for b in buses),
                'load_mw': sum(b['load_mw'] for b in buses), 'sgen_mw': sum(b['sgen_mw'] for b in buses),
                'buses': buses, 'lines': lines, 'trafos': trafos, 'microgrids': microgrids,
                'lv_clusters': lv_clusters, 'partitions': serial_parts,
                'voltage_levels': voltage_levels, 'transformer_voltage_pairs': transformer_voltage_pairs,
                'layers': {'main_bus_count': sum(b['layer']=='main' for b in buses),
                           'distribution_bus_count': sum(b['layer']=='distribution' for b in buses),
                           'mv_bus_count': sum(b['voltage_tier']=='mv' for b in buses),
                           'lv_bus_count': sum(b['voltage_tier']=='lv' for b in buses),
                           'lv_cluster_count': len(lv_clusters),
                           'microgrid_bus_count': sum(b['layer']=='microgrid' for b in buses),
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
            coords = [layout[str(b['id'])] for b in members]
            scenario['areas'].append({'id': prefix, 'label': f'{prefix} 区', 'bus_count': len(members),
                                      'center': [(min(p[0] for p in coords) + max(p[0] for p in coords))/2,
                                                 (min(p[1] for p in coords) + max(p[1] for p in coords))/2]})
    return {'layout': layout, 'scenario': scenario}


def apply_results_to_topology(initial_payload, model, parts, result):
    """Return a new solved topology payload without recomputing static layout/clusters.

    Preserves initial_payload immutably so previously emitted 'network' events stay untouched.
    """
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

    serial_parts = [{k: v for k, v in p.items() if k not in ('internal', 'boundary')} for p in parts]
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
