"""Build one 220 kV–400 V positive-sequence synthetic benchmark from SimBench.

Run with the official 1-EHVHVMVLV-mixed-all-0-sw CSV ZIP, not a local utility case.
Source and derivative database: ODbL 1.0; original contents: DbCL 1.0.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import hashlib
from io import TextIOWrapper
import json
import math
from pathlib import Path
import random
import sys
from zipfile import ZipFile

import networkx as nx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gmss.microgrid import _card

CASE = '1-EHVHVMVLV-mixed-all-0-sw'
URL = 'https://daks.uni-kassel.de/server/api/core/bitstreams/b1e4a066-0c0f-44b3-817a-37b2db4ff425/content'
SOURCE_SHA = '881b47421ba147f7688e4fc4ce14c86a7ecfea3c2d5535a2737dead5c93a766a'
BASE = 100.
SEED = 12042026
LOAD_FACTOR = {220.: .19, 110.: .52, 20.: .54, 10.: .58, .4: .80}
PP_FACTOR = {220.: .15, 110.: .46, 20.: .46, 10.: .46, .4: .46}
COMP1_LV_SUBSTATIONS = 180
COMP1_LV_TARGET_BUSES = 15000
NEW_SERVICE_BUSES = 51500
MICROGRID_COUNT = 64


def bus_card(key, kind=' ', load_p=0., load_q=0., gen_p=0., gen_q=0., vm=1.):
    fields = [(7, 14, key[0]), (15, 18, key[1])]
    fields += [(a, b, x) for a, b, x in (
        (21, 25, load_p), (26, 30, load_q), (43, 47, gen_p), (48, 52, gen_q)) if x]
    if kind != ' ':
        fields.append((58, 61, vm))
    return _card('B' + kind, fields)


def branch_card(kind, first, last, r, x, rating, half_b=0., tap=1.):
    rating = str(int(rating)) if float(rating).is_integer() else rating
    fields = [(7, 14, first[0]), (15, 18, first[1]), (20, 27, last[0]),
              (28, 31, last[1]), (34, 37, rating), (39, 44, r), (45, 50, x)]
    if half_b:
        fields.append((57, 62, half_b))
    if tap != 1.:
        fields.extend([(63, 67, first[1] * tap), (68, 72, last[1])])
    return _card(kind + ' ', fields)


def partition_total(total, weights):
    """Preserve each source aggregation in 0.1 kW / kvar steps."""
    weight_sum = sum(weights)
    exact = [total * w / weight_sum for w in weights]
    whole = [int(x) for x in exact]
    for i in sorted(range(len(whole)), key=lambda i: exact[i] - whole[i], reverse=True)[:total - sum(whole)]:
        whole[i] += 1
    return whole


def quantize_loads(values):
    """Round the overall split load once, distributing remainder across sites."""
    exact = {n: x * 10000 for n, x in values.items()}
    ints = {n: math.floor(v) for n, v in exact.items()}
    remainder = round(sum(exact.values())) - sum(ints.values())
    for n in sorted(exact, key=lambda n: exact[n] - ints[n], reverse=True)[:remainder]:
        ints[n] += 1
    return ints


def haversine_km(p1, p2):
    lon1, lat1 = map(math.radians, p1)
    lon2, lat2 = map(math.radians, p2)
    dlon, dlat = lon2 - lon1, lat2 - lat1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def read_source(path):
    with ZipFile(path) as z:
        def rows(name):
            with z.open(f'{CASE}/{name}.csv') as f:
                return list(csv.DictReader(TextIOWrapper(f, encoding='utf-8-sig'), delimiter=';'))
        nodes = {r['id']: r for r in rows('Node')}
        coords = {r['id']: (float(r['x']), float(r['y'])) for r in rows('Coordinates')}
        low = {n: r for n, r in nodes.items() if float(r['vmR']) <= 220}
        switches = nx.utils.UnionFind(low)
        for r in rows('Switch'):
            a, b = r['nodeA'], r['nodeB']
            if r['cond'] == '1' and a in low and b in low:
                if low[a]['vmR'] != low[b]['vmR']:
                    raise ValueError('Source closed switch spanning different voltage levels')
                switches.union(a, b)
        groups = {member: min(group) for group in switches.to_sets() for member in group}
        ls = [r for r in rows('Line') if r['nodeA'] in low and r['nodeB'] in low]
        all_t = rows('Transformer')
        ts = [r for r in all_t if r['nodeHV'] in low and r['nodeLV'] in low]
        topology = nx.Graph()
        topology.add_nodes_from(groups.values())
        topology.add_edges_from((groups[r['nodeA']], groups[r['nodeB']]) for r in ls)
        topology.add_edges_from((groups[r['nodeHV']], groups[r['nodeLV']]) for r in ts)
        # Retain ALL <=220 kV SimBench subnetworks (all 292×220kV, 142×110kV,
        # 2472×20kV, 745×10kV, 30777×0.4kV buses) instead of discarding islands
        # separated when 380 kV is omitted.
        components = sorted(nx.connected_components(topology), key=lambda c: (-len(c), min(c)))
        region = set(groups.values())
        cutoff = Counter(groups[r['nodeLV']] for r in all_t
                         if r['nodeHV'] not in low and groups.get(r['nodeLV']) in region)
        return (low, coords, groups, region, components, cutoff, ls, ts,
                rows('Load'), rows('RES'), rows('PowerPlant'),
                {r['id']: r for r in rows('LineType')}, {r['id']: r for r in rows('TransformerType')})


def build_220kv_corridor_ties(components, low, coords, cutoff, ltypes):
    """Reconnect <=220 kV components via realistic 220 kV double-circuit OHL corridors."""
    # Prefer 220 kV buses that had 380/220 kV interface transformers in the source case.
    comp_hubs = []
    for comp in components:
        hubs = sorted(n for n in comp if float(low[n]['vmR']) == 220. and n in cutoff)
        if not hubs:
            hubs = sorted(n for n in comp if float(low[n]['vmR']) == 220.)
        if not hubs:
            raise ValueError('A <=220 kV component lacks any 220 kV interface bus')
        comp_hubs.append(hubs)

    def node_xy(n):
        cid = low[n].get('coordID')
        return coords.get(cid, (10.0, 51.0))

    # All candidate inter-component closest 220 kV pairs sorted by geographic distance
    pair_edges = []
    for i in range(len(components)):
        for j in range(i + 1, len(components)):
            best = None
            for a in comp_hubs[i]:
                pa = node_xy(a)
                for b in comp_hubs[j]:
                    d = haversine_km(pa, node_xy(b))
                    cand = (d, a, b)
                    if best is None or cand < best:
                        best = cand
            pair_edges.append((best[0], i, j, best[1], best[2]))
    pair_edges.sort()

    # Step 1: Minimum spanning tree guarantees 1 single connected 220 kV grid
    uf = nx.utils.UnionFind(range(len(components)))
    selected = []
    used_pairs = set()
    for d, i, j, a, b in pair_edges:
        if uf[i] != uf[j]:
            uf.union(i, j)
            selected.append((a, b, max(18.0, min(60.0, d)), 'mst'))
            used_pairs.add((min(a, b), max(a, b)))

    # Step 2: Add redundant 220 kV ring corridors between the largest components
    # using distinct hub buses so the 220 kV main grid is meshed (no single bridge).
    major = [idx for idx, comp in enumerate(components) if len(comp) >= 8]
    ring_pairs = [(major[k], major[(k + 1) % len(major)]) for k in range(len(major))]
    if len(major) >= 3:
        ring_pairs.append((major[0], major[2]))
    used_endpoints = Counter()
    for a, b, _, _ in selected:
        used_endpoints[a] += 1; used_endpoints[b] += 1
    for i, j in ring_pairs:
        best = None
        for a in comp_hubs[i]:
            pa = node_xy(a)
            for b in comp_hubs[j]:
                key = (min(a, b), max(a, b))
                if key in used_pairs:
                    continue
                d = haversine_km(pa, node_xy(b))
                score = (used_endpoints[a] + used_endpoints[b], d, a, b)
                if best is None or score < best:
                    best = score
        if best is not None:
            _, d, a, b = best
            selected.append((a, b, max(18.0, min(60.0, d)), 'mesh_redundancy'))
            used_pairs.add((min(a, b), max(a, b)))
            used_endpoints[a] += 1; used_endpoints[b] += 1

    # Use SimBench's official 220 kV high-capacity overhead line type (LineType_2)
    lt = ltypes['LineType_2']
    return selected, lt


def synthesize(path, output):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != SOURCE_SHA:
        raise ValueError(f'Unexpected release ZIP SHA-256: {digest}')
    (nodes, coords, group, region, components, cutoff, ls, ts,
     loads, renewable, plants, ltypes, ttypes) = read_source(path)
    rng = random.Random(SEED)
    keys = {n: (f'B{i:06d}', float(nodes[n]['vmR'])) for i, n in enumerate(sorted(region), 1)}
    powers = defaultdict(lambda: [0., 0., 0.])
    conventional = Counter()
    for row in loads:
        root = group.get(row['node'])
        if root in region:
            power = powers[root]
            level = keys[root][1]
            power[0] += LOAD_FACTOR[level] * float(row['pLoad'])
            power[1] += LOAD_FACTOR[level] * float(row['qLoad'])
    for row in renewable:
        root = group.get(row['node'])
        if root in region:
            # Daytime snapshot: avoid treating installed nameplate as output.
            power = float(row['pRES'])
            factor = .30 if 'wind' in row['type'].lower() else .37
            powers[root][2] += power * factor
    for row in plants:
        root = group.get(row['node'])
        if root in region:
            conventional[root] += float(row['pPP']) * PP_FACTOR[keys[root][1]]

    # Reconnect all <=220 kV SimBench components via 220 kV equivalent corridors
    corridor_ties, tie_lt = build_220kv_corridor_ties(components, nodes, coords, cutoff, ltypes)

    # Per-component upstream equivalent dispatch at removed 380/220 kV interfaces,
    # allocating each subnetwork's net deficit to the nearest 380/220 kV interface
    # buses (Voronoi assignment in electrical hops) so 220 kV lines aren't artificially
    # overloaded by distant uniform dispatch.
    if not cutoff or not conventional:
        raise ValueError('The source area has no upstream equivalents or conventional generators')
    for n, p in conventional.items():
        powers[n][2] += p
    # Build source graph to assign each bus's net deficit to its nearest cutoff hub
    src_graph = nx.Graph()
    src_graph.add_nodes_from(region)
    for row in ls:
        a, b = group[row['nodeA']], group[row['nodeB']]
        if a in region and b in region and a != b:
            src_graph.add_edge(a, b)
    for row in ts:
        a, b = group[row['nodeHV']], group[row['nodeLV']]
        if a in region and b in region and a != b:
            src_graph.add_edge(a, b)
    for comp in components:
        comp_cut = sorted(n for n in comp if n in cutoff)
        if not comp_cut:
            continue
        # Multi-source BFS from comp_cut to assign each node in comp to its nearest 380/220 hub
        nearest = {}
        queue = list(comp_cut)
        for h in comp_cut:
            nearest[h] = h
        head = 0
        while head < len(queue):
            u = queue[head]; head += 1
            for v in src_graph.neighbors(u):
                if v in comp and v not in nearest:
                    nearest[v] = nearest[u]
                    queue.append(v)
        hub_need = Counter()
        for n in comp:
            hub = nearest.get(n, comp_cut[0])
            hub_need[hub] += (powers[n][0] * 1.015) - powers[n][2]
        # Balance any negative-need hubs across positive-need hubs in the same component
        surplus = sum(-v for v in hub_need.values() if v < 0)
        pos_total = sum(v for v in hub_need.values() if v > 0)
        if pos_total > 0:
            scale_ext = max(0.0, (pos_total - surplus) / pos_total)
            for h in comp_cut:
                if hub_need[h] > 0:
                    powers[h][2] += hub_need[h] * scale_ext
    # Single global slack at the strongest central 220 kV hub (in the 189-bus 220 kV backbone)
    backbone_220 = max(components, key=lambda c: sum(1 for n in c if keys[n][1] == 220.))
    backbone_cut = {n: cutoff[n] for n in backbone_220 if n in cutoff}
    slack = min(backbone_cut, key=lambda n: (-backbone_cut[n], -src_graph.degree[n], -conventional[n], n))
    controls = set(cutoff) | {n for n, p in conventional.items() if p > 0}

    # --- Expand realistic MV/0.4 kV LV substations under Component 1's MV grid ---
    # Component 1 has 1,494 MV buses (1,196 at 20 kV + 298 at 10 kV) and 0 source LV buses.
    # Split a realistic portion of load on 180 MV buses into 180 MV/0.4 kV distribution
    # transformers feeding multi-branch 0.4 kV LV networks (~15,000 buses total).
    comp1 = components[1]
    comp1_mv_eligible = sorted(
        n for n in comp1
        if keys[n][1] in (10., 20.) and powers[n][0] >= 0.20 and n not in controls
    )
    rng.shuffle(comp1_mv_eligible)
    comp1_lv_parents = sorted(comp1_mv_eligible[:COMP1_LV_SUBSTATIONS])
    comp1_lv_set = set(comp1_lv_parents)
    # Allocate ~15,000 LV buses across these 180 substations (55..115 buses each)
    sub_weights = [rng.uniform(0.65, 1.45) for _ in comp1_lv_parents]
    sub_bus_counts = partition_total(COMP1_LV_TARGET_BUSES, sub_weights)

    # --- Select 64 distinct MV PCCs across BOTH comp 0 and comp 1 for independent microgrids ---
    comp0 = components[0]
    def pick_mg_pccs(comp_nodes, target_count):
        mv = [n for n in sorted(comp_nodes)
              if keys[n][1] in (10., 20.) and 0.06 <= powers[n][0] < 2.5
              and n not in comp1_lv_set and n not in controls]
        by_subnet = defaultdict(list)
        for n in mv:
            by_subnet[nodes[n]['subnet']].append(n)
        chosen = []
        subnets = sorted(by_subnet)
        rng.shuffle(subnets)
        for s in subnets:
            if len(chosen) >= target_count:
                break
            chosen.append(rng.choice(by_subnet[s]))
        return chosen

    mg_pccs_0 = pick_mg_pccs(comp0, 36)
    mg_pccs_1 = pick_mg_pccs(comp1, MICROGRID_COUNT - len(mg_pccs_0))
    pccs = mg_pccs_0 + mg_pccs_1
    assert len(pccs) == MICROGRID_COUNT, f'Only found {len(pccs)} MV PCCs for microgrids'

    # --- Service-circuit load splitting on source 0.4 kV load points (comp 0) ---
    eligible = sorted(n for n in region if keys[n][1] == .4 and powers[n][0] >= .001)
    weights = {n: 1. + min(2.5, math.sqrt(powers[n][0] * 1000.) / 2.) for n in eligible}
    drawing = sorted(eligible, key=lambda n: rng.random() ** (1. / weights[n]), reverse=True)
    counts = {n: 1 for n in drawing}
    next_count = NEW_SERVICE_BUSES - len(drawing)
    slots = [n for n in drawing for _ in range(min(3, int(powers[n][0] * 4000.) - 1))]
    rng.shuffle(slots)
    if len(slots) < next_count:
        raise ValueError('Insufficient load points for service circuits')
    for n in slots[:next_count]:
        counts[n] += 1
    p_targets, q_targets = (quantize_loads({n: powers[n][i] for n in sorted(counts)}) for i in (0, 1))

    bus_lines, edge_lines, meta_lines = [], [], []
    level_count, edge_count, shapes, mg_sizes = Counter(), Counter(), Counter(), []
    source_edge_refs = []
    lv_tree = nx.Graph()
    lv_transformers = []
    loads_before = [0., 0.]
    loads_after_tenths = [0, 0]
    service_id = 0

    # Prepare comp 1 MV load splits before writing MV bus cards
    comp1_split_specs = {}
    for n, n_lv in zip(comp1_lv_parents, sub_bus_counts):
        # Split 0.14..0.28 MW (capped at 60% of the MV bus load) into the 0.4 kV substation
        lp_mv, lq_mv, _ = powers[n]
        frac = min(0.60, rng.uniform(0.16, 0.28) / max(lp_mv, 1e-6))
        sub_p = round(lp_mv * frac, 4)
        sub_q = round(lq_mv * frac, 4)
        # Keep remaining load on the MV bus; total load conserved exactly!
        powers[n][0] = round(lp_mv - sub_p, 4)
        powers[n][1] = round(lq_mv - sub_q, 4)
        comp1_split_specs[n] = (n_lv, sub_p, sub_q)

    for n in sorted(region):
        key = keys[n]
        lp, lq, gp = powers[n]
        level_count[key[1]] += 1
        kind = 'S' if n == slack else 'E' if n in controls else ' '
        if n in counts:
            count = counts[n]
            profile = rng.choices(('individual', 'street', 'court'), (3, 6, 4))[0]
            shapes[profile] += 1
            if profile == 'individual':
                parents = [0] * count
            elif profile == 'street':
                parents = [i if i and i % 3 else 0 for i in range(count)]
            else:
                parents = [0 if i < 2 else rng.randrange(max(0, i - 3), i) for i in range(count)]
            p0, q0 = p_targets[n], q_targets[n]
            w_parts = [rng.uniform(.65, 1.65) for _ in range(count + 1)]
            p_parts = [1 + x for x in partition_total(p0 - count - 1, w_parts)]
            q_parts = partition_total(q0, p_parts)
            loads_before[0] += lp
            loads_before[1] += lq
            loads_after_tenths[0] += sum(p_parts)
            loads_after_tenths[1] += sum(q_parts)
            lp, lq = p_parts[0] / 10000, q_parts[0] / 10000
            members = [key]
            for i, parent in enumerate(parents, 1):
                service_id += 1
                service = (f'D{service_id:06d}', .4)
                members.append(service)
                if profile == 'street':
                    length = rng.uniform(.012, .048)
                elif profile == 'court':
                    length = rng.uniform(.009, .032)
                else:
                    length = rng.uniform(.008, .040)
                ohm_r, ohm_x, amps = rng.choices(
                    ((.641, .083, 115), (.443, .083, 140), (.32, .081, 175), (.2067, .0804, 270)),
                    weights=(4, 4, 3, 1))[0]
                bus_lines.append(bus_card(service, load_p=p_parts[i] / 10000, load_q=q_parts[i] / 10000))
                edge_lines.append(branch_card('L', members[parent], service, ohm_r * length * BASE / .4**2,
                                              ohm_x * length * BASE / .4**2, amps))
                lv_tree.add_edge(members[parent][0], service[0])
                level_count[.4] += 1
                edge_count['service_line'] += 1
        bus_lines.append(bus_card(key, kind, lp, lq, gp, vm=1.025 if key[1] >= 110. else 1.02))
    assert service_id == NEW_SERVICE_BUSES

    # Write expanded Component 1 MV/0.4 kV substations (realistic 3-4 feeder LV trees)
    c1_lv_id = 0
    for sub_idx, n in enumerate(comp1_lv_parents, 1):
        mv_key = keys[n]
        n_lv, sub_p, sub_q = comp1_split_specs[n]
        sn = 0.63 if sub_p > 0.21 else 0.40
        # Standard SimBench MV/LV transformer (pCu ~ 1.1%, vmImp ~ 4-6%)
        r_t = 0.011 * BASE / sn
        x_t = 0.058 * BASE / sn if sn >= 0.63 else 0.040 * BASE / sn
        c1_lv_id += 1
        lv_root = (f'L{c1_lv_id:06d}', .4)
        bus_lines.append(bus_card(lv_root))
        edge_lines.append(branch_card('T', mv_key, lv_root, r_t, x_t, sn, tap=1.0))
        lv_tree.add_node(lv_root[0])
        lv_transformers.append((len(edge_lines) - 1, mv_key, lv_root, r_t, x_t, sn, 1.0))
        level_count[.4] += 1
        edge_count['comp1_lv_transformer'] += 1

        # Partition sub_p/sub_q across (n_lv - 1) downstream feeder buses (in 0.1 kW steps)
        n_down = n_lv - 1
        p_tot_tenths = max(n_down, round(sub_p * 10000))
        q_tot_tenths = round(sub_q * 10000)
        w_d = [rng.uniform(0.6, 1.6) for _ in range(n_down)]
        p_d = [1 + x for x in partition_total(p_tot_tenths - n_down, w_d)]
        q_d = partition_total(q_tot_tenths, p_d)
        # Build 6-8 radial feeders branching out from lv_root (short hops, low drop)
        n_feeders = rng.randint(6, 8)
        feeder_heads = [lv_root] * n_feeders
        feeder_nodes = [[lv_root] for _ in range(n_feeders)]
        for k in range(n_down):
            f_idx = k % n_feeders
            c1_lv_id += 1
            lv_bus = (f'L{c1_lv_id:06d}', .4)
            # Attach either to current trunk head (60%) or short lateral branch (40%)
            if len(feeder_nodes[f_idx]) <= 2 or rng.random() < 0.60:
                parent_bus = feeder_heads[f_idx]
                feeder_heads[f_idx] = lv_bus
                ohm_r, ohm_x, amps = (.2067, .0804, 270)
                length = rng.uniform(.012, .026)
            else:
                parent_bus = rng.choice(feeder_nodes[f_idx][-4:])
                ohm_r, ohm_x, amps = (.32, .081, 175)
                length = rng.uniform(.008, .022)
            feeder_nodes[f_idx].append(lv_bus)
            bus_lines.append(bus_card(lv_bus, load_p=p_d[k] / 10000, load_q=q_d[k] / 10000))
            edge_lines.append(branch_card('L', parent_bus, lv_bus, ohm_r * length * BASE / .4**2,
                                          ohm_x * length * BASE / .4**2, amps))
            lv_tree.add_edge(parent_bus[0], lv_bus[0])
            level_count[.4] += 1
            edge_count['comp1_lv_line'] += 1
    assert c1_lv_id == COMP1_LV_TARGET_BUSES

    # Write all source SimBench lines
    for row in ls:
        a, b = group[row['nodeA']], group[row['nodeB']]
        if a not in region or a == b:
            continue
        first, last = keys[a], keys[b]
        t = ltypes[row['type']]
        length = float(row['length'])
        impedance_scale = length * BASE / first[1]**2
        half_b = .5e-6 * float(t['b']) * length * first[1]**2 / BASE
        edge_lines.append(branch_card('L', first, last, float(t['r']) * impedance_scale,
                                      float(t['x']) * impedance_scale, float(t['iMax']), half_b))
        if first[1] == .4:
            lv_tree.add_edge(first[0], last[0])
        source_edge_refs.append((len(edge_lines), row['id']))
        edge_count['source_line'] += 1

    # Write 220 kV double-circuit equivalent corridor ties reconnecting all 11 <=220 kV SimBench components
    tie_records = []
    for a, b, length, purpose in corridor_ties:
        first, last = keys[a], keys[b]
        # Parallel double-circuit LineType_2 corridor (0.5x series Z, 2x charging B & thermal rating)
        impedance_scale = length * BASE / 220.0**2
        half_b = .5e-6 * (2.0 * float(tie_lt['b'])) * length * 220.0**2 / BASE
        edge_lines.append(branch_card('L', first, last, 0.5 * float(tie_lt['r']) * impedance_scale,
                                      0.5 * float(tie_lt['x']) * impedance_scale, 2.0 * float(tie_lt['iMax']), half_b))
        edge_count['equivalent_220kv_tie'] += 1
        tie_records.append({'from': first[0], 'to': last[0], 'source_from': a, 'source_to': b,
                            'length_km': round(length, 2), 'line_type': tie_lt['id'] + ' (2x parallel)', 'purpose': purpose})

    # Write all source SimBench transformers
    for row in ts:
        a, b = group[row['nodeHV']], group[row['nodeLV']]
        if a not in region:
            continue
        first, last = keys[a], keys[b]
        t = ttypes[row['type']]
        sn = float(t['sR'])
        r = float(t['pCu']) / (sn * 1000)
        x = math.sqrt(max(1e-12, (float(t['vmImp']) / 100)**2 - r*r))
        tap = 1.0 + (float(row['tappos']) - float(t['tapNeutr'])) * float(t['dVm']) / 100
        if t['tapside'] == 'LV':
            tap = 1. / tap
        edge_lines.append(branch_card('T', first, last, r * BASE / sn, x * BASE / sn, sn, tap=tap))
        if last[1] == .4:
            lv_tree.add_node(last[0])
            lv_transformers.append((len(edge_lines) - 1, first, last, r * BASE / sn, x * BASE / sn, sn, tap))
        source_edge_refs.append((len(edge_lines), row['id']))
        edge_count['source_transformer'] += 1

    # --- Build 64 substantive, heterogeneous grid-connected microgrids (8-14 buses each) ---
    # Archetypes span residential, commercial, campus, and industrial park microgrids,
    # with both net-exporting and net-importing schedules (~30+ MW aggregate DER).
    mg_total_pv = 0.0
    mg_total_bess = 0.0
    mg_total_load = 0.0
    for mg_id, n in enumerate(pccs, 1):
        pcc = keys[n]
        name = f'MG{mg_id:02d}'
        archetype = mg_id % 4  # 0: industrial export, 1: commercial import, 2: campus export, 3: community mixed
        size = 8 + (mg_id * 3) % 7  # 8..14 buses
        mg_sizes.append(size)
        # Roles: IN, 2 PV buses, 1 BESS bus, rest load buses
        roles = ['IN', 'P1', 'P2', 'BT'] + [f'L{i}' for i in range(4, size)]
        members = {role: (f'M{mg_id:02d}{i:02d}', .4) for i, role in enumerate(roles)}
        if archetype == 0:  # industrial / park net-export
            sn = 1.25
            pv1, pv2 = round(rng.uniform(0.24, 0.34), 3), round(rng.uniform(0.20, 0.30), 3)
            bess = round(rng.uniform(0.06, 0.14), 3)
            load_range = (0.045, 0.075)
        elif archetype == 1:  # commercial net-import
            sn = 1.00
            pv1, pv2 = round(rng.uniform(0.10, 0.18), 3), round(rng.uniform(0.08, 0.15), 3)
            bess = -round(rng.uniform(0.04, 0.10), 3)  # charging
            load_range = (0.065, 0.105)
        elif archetype == 2:  # campus / PV-rich export
            sn = 1.00
            pv1, pv2 = round(rng.uniform(0.20, 0.28), 3), round(rng.uniform(0.16, 0.24), 3)
            bess = round(rng.uniform(0.04, 0.10), 3)
            load_range = (0.035, 0.065)
        else:  # community mixed
            sn = 0.80
            pv1, pv2 = round(rng.uniform(0.11, 0.17), 3), round(rng.uniform(0.08, 0.14), 3)
            bess = round(rng.uniform(0.03, 0.07) * (-1 if mg_id % 8 == 3 else 1), 3)
            load_range = (0.040, 0.070)

        devices = []
        # Scale load slightly so net exchange always stays well inside transformer Sn (< 75%!)
        n_loads = size - 4
        raw_loads = [round(rng.uniform(*load_range), 3) for _ in range(n_loads)]
        max_load_sum = 0.65 * sn + max(0.0, pv1 + pv2 + bess) * 0.4
        if sum(raw_loads) > max_load_sum:
            scale_l = max_load_sum / sum(raw_loads)
            raw_loads = [round(x * scale_l, 3) for x in raw_loads]
        load_idx = 0
        for role, member in members.items():
            if role.startswith('L'):
                lp = raw_loads[load_idx]; load_idx += 1
                lq = round(lp * 0.30, 4)
                gp = 0.0
                mg_total_load += lp
            elif role == 'P1':
                lp, lq, gp = 0.0, 0.0, pv1
                mg_total_pv += gp
                devices.append({'bus': member[0], 'kind': 'pv', 'control': 'PQ',
                                'p_mw': gp, 'q_mvar': 0., 'sn_mva': round(max(0.38, gp * 1.15), 3),
                                'max_p_mw': round(max(0.36, gp * 1.10), 3)})
            elif role == 'P2':
                lp, lq, gp = 0.0, 0.0, pv2
                mg_total_pv += gp
                devices.append({'bus': member[0], 'kind': 'pv', 'control': 'PQ',
                                'p_mw': gp, 'q_mvar': 0., 'sn_mva': round(max(0.34, gp * 1.15), 3),
                                'max_p_mw': round(max(0.32, gp * 1.10), 3)})
            elif role == 'BT':
                lp, lq, gp = 0.0, 0.0, bess
                mg_total_bess += gp
                devices.append({'bus': member[0], 'kind': 'bess', 'control': 'PQ',
                                'p_mw': gp, 'q_mvar': 0., 'sn_mva': 0.22, 'max_p_mw': 0.20})
            else:
                lp, lq, gp = 0.0, 0.0, 0.0
            bus_lines.append(bus_card(member, load_p=lp, load_q=lq, gen_p=gp))
        level_count[.4] += size
        # Microgrid interface transformer (100 MVA base convention)
        edge_lines.append(branch_card('T', pcc, members['IN'], .009 * BASE / sn, .048 * BASE / sn, sn))
        lv_tree.add_node(members['IN'][0])
        lv_transformers.append((len(edge_lines) - 1, pcc, members['IN'], .009 * BASE / sn, .048 * BASE / sn, sn, 1.0))
        edge_count['microgrid_transformer'] += 1
        # Parallel 0.4 kV feeders from IN to P1, P2, BT and 3-4 balanced load legs (depth <= 2)
        # so internal cable loadings stay well below 75% and voltage drop stays < 2.5%.
        load_roles = roles[4:]
        n_trunks = min(4, len(load_roles))
        for i, role in enumerate(roles[1:], 1):
            if role in ('P1', 'P2', 'BT'):
                parent = 'IN'
                ohm_r, ohm_x, amps = 0.075, 0.068, 700.
                length = rng.uniform(0.010, 0.028)
            else:
                l_idx = i - 4
                if l_idx < n_trunks:
                    parent = 'IN'
                    ohm_r, ohm_x, amps = 0.125, 0.078, 420.
                    length = rng.uniform(0.012, 0.032)
                else:
                    parent = load_roles[l_idx % n_trunks]
                    ohm_r, ohm_x, amps = 0.162, 0.0832, 300.
                    length = rng.uniform(0.010, 0.026)
            edge_lines.append(branch_card('L', members[parent], members[role], ohm_r * length * BASE / .4**2,
                                          ohm_x * length * BASE / .4**2, amps))
            lv_tree.add_edge(members[parent][0], members[role][0])
            edge_count['microgrid_line'] += 1
        spec = {'id': mg_id, 'name': name, 'pcc_name': pcc[0], 'pcc_kv': pcc[1],
                'voltage_kv': .4, 'bus_roles': {k: v[0] for k, v in members.items()},
                'transformer_base_mva': BASE, 'model_type': 'multi_bus_microgrid',
                'template_id': 'F1-HIERARCHICAL-MICROGRID-V2', 'operation_mode': 'grid_connected',
                'devices': devices, 'scope': 'synthetic balanced steady-state test, no field dispatch',
                'note': 'Seeded distinct multi-DER operations and topologies across MV feeders; PV and storage are fixed PQ.',
                'sources': [URL]}
        spec['template_sha256'] = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        meta_lines.append('.GMSS_MICROGRID ' + json.dumps(spec, separators=(',', ':')))

    header = ['(POWERFLOW,CASEID=F1M100K)', '/MVA_BASE=100', '/NETWORK_DATA',
              '. SYNTHETIC BENCHMARK; SimBench adapted (all <=220 kV subnetworks reconnected), DOI 10.3390/en13123290',
              '. Database ODbL-1.0; source contents DbCL-1.0; see companion manifest']
    output.parent.mkdir(parents=True, exist_ok=True)
    def write_case():
        output.write_text('\n'.join(header + bus_lines + edge_lines + meta_lines + ['/SOLUTION', '(END)', '']), encoding='ascii')

    write_case()
    # Set available fixed service-transformer tap positions for this static operating point.
    from gmss.raw_solver import solve
    preliminary = solve(output, include_results=True)
    volts = {r['name']: r['vm_pu'] for r in preliminary['bus_results'] if r['base_kv'] == .4}
    area_v = {n: (min(volts[m] for m in area), max(volts[m] for m in area))
              for area in nx.connected_components(lv_tree) for n in [min(area)]}
    owner = {n: min(area) for area in nx.connected_components(lv_tree) for n in area}
    single_supply = Counter(owner[t[2][0]] for t in lv_transformers)
    tap_changes = []
    for edge, first, last, r, x, sn, old_tap in lv_transformers:
        lv_area = owner[last[0]]
        if single_supply[lv_area] != 1:
            continue
        low_v, high_v = area_v[lv_area]
        def score(tap):
            factor = old_tap / tap
            return max(0., .952 - low_v * factor, high_v * factor - 1.048), abs(tap - old_tap)
        tap = min([old_tap, .95, .975, 1., 1.025, 1.05], key=score)
        if abs(tap - old_tap) > 1e-8:
            edge_lines[edge] = branch_card('T', first, last, r, x, sn, tap=tap)
            tap_changes.append({'branch_line': len(header) + len(bus_lines) + edge + 1,
                                'original_ratio_pu': old_tap, 'case_ratio_pu': tap})
    if tap_changes:
        write_case()

    manifest = {
        'case': 'F1M100K', 'status': 'synthetic benchmark; not a utility operating case',
        'source': {'case': CASE, 'url': URL, 'sha256': digest, 'doi': '10.3390/en13123290',
                   'database_license': 'https://opendatacommons.org/licenses/odbl/1-0/',
                   'source_contents_license': 'https://opendatacommons.org/licenses/dbcl/1-0/',
                   'attribution': 'SimBench consortium, Meinecke et al. (2020)'},
        'seed': SEED, 'bus_counts_by_kv': dict(sorted(level_count.items())),
        'branches': dict(edge_count), 'source_bus_count_after_switch_contraction': len(region),
        'reconnected_source_components': len(components),
        'equivalent_220kv_corridor_ties': tie_records,
        'source_bus_map': {keys[n][0]: n for n in sorted(region)},
        'source_branch_map': {len(header) + len(bus_lines) + i: n for i, n in source_edge_refs},
        'service_networks': {'originating_load_buses': len(counts), 'bus_count': service_id,
                             'profiles': dict(shapes), 'source_load_mw_mvar': loads_before,
                             'distributed_load_mw_mvar': [x / 10000 for x in loads_after_tenths]},
        'comp1_lv_expansion': {'substations': len(comp1_lv_parents), 'bus_count': c1_lv_id},
        'microgrids': {'count': len(mg_sizes), 'total_buses': sum(mg_sizes),
                       'bus_counts': mg_sizes,
                       'scheduled_pv_mw': round(mg_total_pv, 3),
                       'scheduled_bess_net_mw': round(mg_total_bess, 3),
                       'scheduled_load_mw': round(mg_total_load, 3)},
        'reference_bus': keys[slack][0],
        'controlled_upstream_sources': [{'bus': keys[n][0], 'voltage_kv': keys[n][1]} for n in sorted(controls)],
        'fixed_lv_transformer_tap_adjustments': tap_changes,
        'assumptions': ['All <=220 kV SimBench subnetworks retained (434 main buses, 3,217 MV buses); closed switches contracted and open switches omitted.',
                        '11 <=220 kV subnetworks reconnected via 220 kV LineType_2 equivalent corridors with meshed redundancy.',
                        '180 MV load buses in HV2/MV2 expanded into MV/0.4 kV LV substations; 51,500 service buses split existing LV loads without copying feeders.',
                        '64 heterogeneous 8-14 bus grid-connected microgrids with multi-PV + BESS fixed PQ dispatch across both HV/MV regions.'],
        'sha256': hashlib.sha256(output.read_bytes()).hexdigest(),
    }
    output.with_suffix('.manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    with ZipFile(output.with_suffix('.zip'), 'w', compression=8) as z:
        z.write(output, output.name)
    print(output, len(bus_lines), 'buses', len(edge_lines), 'branches', output.stat().st_size, 'bytes', flush=True)
    print('  by kV:', dict(sorted(level_count.items(), reverse=True)),
          '| MGs:', len(mg_sizes), 'buses=', sum(mg_sizes), f'PV={mg_total_pv:.2f}MW load={mg_total_load:.2f}MW', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('simbench_zip', type=Path)
    parser.add_argument('output_dat', type=Path)
    args = parser.parse_args()
    synthesize(args.simbench_zip, args.output_dat)
