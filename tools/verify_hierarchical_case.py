#!/usr/bin/env python3
"""Audit F-1 topology and compare the centralized and partitioned AC solutions."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import json
from pathlib import Path
import sys
import time

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gmss.dat import read_dat
from gmss.microgrid import microgrid_states
from gmss.partition import build_partitions
from gmss.raw_solver import DEFAULT_TRANSFORMER_BASE_MVA, solve, validate_bpa_scope


FLOW_FIELDS = ('p_from_mw', 'q_from_mvar', 'p_to_mw', 'q_to_mvar')
BUS_FIELDS = ('vm_pu', 'va_degree')
TOLERANCES = {'voltage_pu': 1e-6, 'angle_degree': 1e-4,
              'branch_end_flow_mva': 1e-3, 'bus_balance_mva': 1e-4}


def _write_csv(path, fields, rows):
    with path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(fields)
        writer.writerows(rows)


def _graph(count, starts, ends):
    return coo_matrix((np.ones(2 * len(starts), dtype=bool),
                       (np.r_[starts, ends], np.r_[ends, starts])),
                      shape=(count, count)).tocsr()


def _branch_parameters(branch):
    return (branch['r'], branch['x'], branch['half_y'].real, branch['half_y'].imag,
            branch['tap'], branch['rate_mva'])


def _survey(source, out_dir):
    started = time.perf_counter()
    base, buses, branches, _ = read_dat(source, transformer_base_mva=DEFAULT_TRANSFORMER_BASE_MVA)
    validate_bpa_scope(source, buses)
    parse_ms = (time.perf_counter() - started) * 1000
    # Count the physical records directly and check that every one reached the parser.
    with source.open(encoding='gbk') as stream:
        record_counts = Counter(line[:2] for line in stream if line[:2] in ('B ', 'BS', 'BE', 'L ', 'T '))
    card_bus_count = sum(record_counts[card] for card in ('B ', 'BS', 'BE'))
    card_branch_count = record_counts['L '] + record_counts['T ']
    if (card_bus_count, card_branch_count) != (len(buses), len(branches)):
        raise ValueError('设备记录数和解析结果不一致')
    if not buses or not branches:
        raise ValueError('输入模型必须包含母线及支路')
    keys = [b['key'] for b in buses]
    lookup = {key: i for i, key in enumerate(keys)}
    if len(lookup) != len(keys) or any(not name for name, _ in keys):
        raise ValueError('母线键为空或重复')
    injections = np.array([(b['p'], b['q'], b['gs'], b['bs'], b['vm'], b['va']) for b in buses])
    if not np.isfinite(injections).all():
        raise ValueError('母线参数必须为有限值')
    kv = np.array([key[1] for key in keys])
    if not np.isfinite(kv).all() or (kv <= 0).any():
        raise ValueError('母线额定电压必须为有限正值')
    try:
        starts, ends = (np.fromiter((lookup[b[side]] for b in branches), dtype=np.int64)
                        for side in ('from', 'to'))
    except KeyError as error:
        raise ValueError(f'支路端点未出现在输入母线清单: {error}') from error
    if np.any(starts == ends):
        raise ValueError('模型包含自环支路')
    ideal = np.array([b['regularized'] for b in branches], dtype=bool)
    transformer = np.array([b['kind'] == 'T' for b in branches], dtype=bool)
    parameters = np.array([_branch_parameters(b) for b in branches])
    if not np.isfinite(parameters).all() or np.any(parameters[:, 4] <= 0):
        raise ValueError('支路的阻抗、导纳、分接比和额定值必须可解析')
    if np.any((kv[starts] != kv[ends]) & ~transformer):
        raise ValueError('跨额定电压的接线必须通过变压器')
    if np.any((parameters[:, 0] == 0) & (parameters[:, 1] == 0) & ~ideal):
        raise ValueError('模型包含不能作为理想母联处理的零阻抗支路')
    component_count = int(connected_components(_graph(len(keys), starts, ends), directed=False,
                                               return_labels=False))
    effective_count, ideal_group = connected_components(_graph(len(keys), starts[ideal], ends[ideal]),
                                                       directed=False)
    _, anchors = np.unique(ideal_group, return_index=True)
    bus_counts = Counter(kv)
    effective_counts = Counter(kv[anchors])
    line_counts = Counter(kv[starts[~transformer]])
    high_kv = np.maximum(kv[starts[transformer]], kv[ends[transformer]])
    low_kv = np.minimum(kv[starts[transformer]], kv[ends[transformer]])
    trafo_counts = Counter(zip(high_kv, low_kv))
    trafo_high = Counter(high_kv)
    trafo_low = Counter(low_kv)
    voltage_rows = [(float(level), bus_counts[level], effective_counts[level], line_counts[level],
                     trafo_high[level], trafo_low[level]) for level in sorted(bus_counts, reverse=True)]
    _write_csv(out_dir / 'voltage_levels.csv', ('voltage_kv', 'model_buses', 'effective_buses', 'lines',
                                                'transformers_high_side', 'transformers_low_side'), voltage_rows)
    _write_csv(out_dir / 'transformer_voltage_pairs.csv', ('high_kv', 'low_kv', 'transformers'),
               ((high, low, count) for (high, low), count in sorted(trafo_counts.items(), reverse=True)))
    hvmask = kv >= 35
    hvedges = hvmask[starts] & hvmask[ends]
    hv_ids = np.flatnonzero(hvmask)
    hv_graph = _graph(len(keys), starts[hvedges], ends[hvedges])[hv_ids][:, hv_ids]
    hv_count = int(connected_components(hv_graph, directed=False, return_labels=False)) if len(hv_ids) else 0
    topology = {'base_mva': base, 'source_buses': len(keys), 'source_branches': len(branches),
                'effective_buses': int(effective_count), 'zero_impedance_line_count': int(ideal.sum()),
                'components': component_count, 'slack_count': record_counts['BS'],
                'voltage_levels_kv': sorted(map(float, bus_counts), reverse=True),
                'model_bus_count_by_voltage': dict(bus_counts),
                'effective_bus_count_by_voltage': dict(effective_counts),
                'line_count': record_counts['L '], 'transformer_count': record_counts['T '],
                'unrated_branch_count': int((parameters[:, 5] <= 0).sum()),
                'main_grid_connected_components': hv_count,
                'main_grid_independent_cycle_count': int(hvedges.sum()) - len(hv_ids) + hv_count,
                'model_parse_ms': parse_ms,
                'parse_timing_scope': 'Read/decode/network records and validate supported card types; '
                                      'excludes archive handling, Ybus, partitioning, and solving.'}
    expected = {'keys': keys, 'starts': starts, 'ends': ends, 'parameters': parameters,
                'ideal': ideal, 'transformer': transformer, 'ideal_group': ideal_group,
                'bus_line': np.array([b['source_line'] for b in buses]),
                'branch_line': np.array([b['source_line'] for b in branches])}
    return topology, expected


def _audit_model(model, expected):
    starts, ends, keys = (expected[k] for k in ('starts', 'ends', 'keys'))
    if [(b['key'], b['source_line']) for b in model['buses']] != list(zip(keys, expected['bus_line'])):
        raise ValueError('求解模型和输入解析的母线记录不一致')
    if len(model['branches']) != len(starts):
        raise ValueError('求解模型和输入解析的支路数不一致')
    for i, branch in enumerate(model['branches']):
        kind = 'T' if expected['transformer'][i] else 'L'
        if (branch['kind'], branch['from'], branch['to'], branch['source_line']) != (
                kind, keys[starts[i]], keys[ends[i]], expected['branch_line'][i]):
            raise ValueError('求解模型的支路类型、端点或编号与输入不一致')
    parameters = np.array([_branch_parameters(branch) for branch in model['branches']])
    expected_parameters = expected['parameters'].copy()
    # The raw parser uses a temporary epsilon for an ideal line; solve removes it.
    expected_parameters[expected['ideal'], 1] = 0
    if not np.array_equal(parameters, expected_parameters):
        raise ValueError('求解模型的电气参数与输入解析不一致')
    pairing = np.unique(np.column_stack((model['group_index'], expected['ideal_group'])), axis=0)
    if len(pairing) != len(model['reduced']) or len(pairing) != len(np.unique(expected['ideal_group'])):
        raise ValueError('求解模型的理想连线合并结果与独立拓扑核查不一致')


def _cross_domain(model, expected, out_dir):
    keys, starts, ends = (expected[k] for k in ('keys', 'starts', 'ends'))
    parts = model['parts']
    owners = np.zeros(len(keys), dtype=np.int32)  # partition 0 is the main grid
    kinds = {0: 'main'}
    for part in parts:
        nodes = np.asarray(part['internal_buses'], dtype=np.int64) - 1
        if len(nodes) == 0 or len(np.unique(nodes)) != len(nodes) or np.any(owners[nodes]):
            raise ValueError('分区空置或母线归属重复')
        owners[nodes] = part['id']
        kinds[part['id']] = part['subsystem_type']
    if not np.array_equal(owners == 0, np.array([kv >= 35 for _, kv in keys])):
        raise ValueError('部分配微母线未划分或主网母线被划入配微区域')
    if np.any(owners[starts[expected['ideal']]] != owners[ends[expected['ideal']]]):
        raise ValueError('理想母联两端分在不同计算区域')
    cut = np.flatnonzero(owners[starts] != owners[ends])
    cross = defaultdict(set)
    directed = defaultdict(set)
    ties = Counter()
    tie_types = {}
    for index in cut:
        a, b = int(starts[index]), int(ends[index])
        oa, ob = int(owners[a]), int(owners[b])
        cross[a].add(ob)
        cross[b].add(oa)
        directed[oa].add(b)
        directed[ob].add(a)
        pair = {kinds[oa], kinds[ob]}
        kind = ('distribution_microgrid' if 'microgrid' in pair else 'main_distribution'
                if 'main' in pair else 'distribution_distribution')
        tie_types[index] = kind
        ties[kind] += 1
    # The software lists all original aliases of a reduced boundary bus; expand
    # our cut endpoints to verify that exact list when ideal contacts are present.
    aliases_by_group = defaultdict(list)
    for bus, group in enumerate(model['group_index']):
        aliases_by_group[int(group)].append(bus)
    def expand(nodes):
        groups = {int(model['group_index'][node]) for node in nodes}
        return {node + 1 for group in groups for node in aliases_by_group[group]}

    for part in parts:
        part_id = part['id']
        local = np.asarray(part['internal'], dtype=np.int64)
        local_graph = model['y_reduced'][local][:, local]
        local_graph.data = np.ones(len(local_graph.data), dtype=np.int8)
        if connected_components(local_graph, directed=False, return_labels=False) != 1:
            raise ValueError(f'分区 {part_id} 的内部母线不连通')
        outside = directed[part_id]
        neighbors = set(int(owners[node]) for node in outside)
        if (set(part['boundary_buses']) != expand(outside)
                or set(part['neighbor_partition_ids']) != neighbors - {0}
                or part['has_main_interface'] != (0 in neighbors)):
            raise ValueError(f'分区 {part_id} 的边界母线或相邻区域与跨区支路端点不一致')
    groups = defaultdict(set)
    for node, neighbors in cross.items():
        groups[int(model['group_index'][node])].update(neighbors)
    boundary_buses = {node: tuple(sorted(groups[group])) for group in groups for node in aliases_by_group[group]}
    _write_csv(out_dir / 'partition_membership.csv',
               ('model_bus_id', 'name', 'voltage_kv', 'partition_id', 'subsystem', 'is_boundary'),
               ((i + 1, *key, p, kinds[p], int(i in boundary_buses)) for i, (key, p) in enumerate(zip(keys, owners))))
    _write_csv(out_dir / 'boundary_nodes.csv',
               ('model_bus_id', 'name', 'voltage_kv', 'partition_id', 'subsystem', 'neighbor_partition_ids'),
               ((i + 1, *keys[i], owners[i], kinds[owners[i]], ';'.join(map(str, p)))
                for i, p in sorted(boundary_buses.items())))
    _write_csv(out_dir / 'partitions.csv', ('partition_id', 'subsystem', 'bus_count', 'external_boundary_bus_count'),
               ((pid, kinds[pid], count, len(expand(directed[pid]))) for pid, count in sorted(Counter(owners).items())))
    return {'owners': owners, 'cut': cut, 'tie_types': tie_types,
            'summary': {'main_grid_domains': int(0 in kinds),
                        'distribution_domains': sum(kind == 'distribution' for kind in kinds.values()),
                        'microgrid_domains': sum(kind == 'microgrid' for kind in kinds.values()),
                        'partition_count_including_main_grid': len(kinds), 'boundary_nodes': len(boundary_buses),
                        'cross_domain_branches': len(cut), 'cross_domain_branch_count_by_type': dict(ties)}}


def _measure(source, algorithm, expected, out_dir):
    observed = {}

    def collect(event):
        if event['kind'] == 'model':
            _audit_model(event, expected)
            if algorithm == 'partitioned-nr':
                event['parts'] = build_partitions(event)
                observed['domains'] = _cross_domain(event, expected, out_dir)
            observed['model'] = event
        elif event['kind'] == 'iteration':
            observed['voltage'] = event['voltage']

    result = solve(source, algorithm=algorithm, observer=collect, include_results=True)
    microgrids = microgrid_states(observed.pop('model'), observed.pop('voltage'))
    bus_results, branch_results = result.pop('bus_results'), result.pop('branch_results')
    if (not np.array_equal(np.array([r['source_line'] for r in bus_results]), expected['bus_line'])
            or not np.array_equal(np.array([r['source_line'] for r in branch_results]), expected['branch_line'])):
        raise ValueError('潮流输出记录与输入卡片编号不一致')
    bus_values = np.array([[r[k] for k in BUS_FIELDS] for r in bus_results])
    branch_values = np.array([[r[k] for k in FLOW_FIELDS] for r in branch_results])
    summary_fields = ('algorithm', 'converged', 'iterations', 'numerical_solve_ms', 'source_sha256',
                      'original_bus_equation_residual_mva', 'voltage_min', 'voltage_max', 'L_loading', 'T_loading')
    summary = {k: result[k] for k in summary_fields}
    if 'model_parse_ms' in result:
        summary['model_parse_ms'] = result['model_parse_ms']
    details = result.get('solver_details', {})
    if 'workers' in details:
        summary['workers'] = details['workers']
    summary['microgrids'] = microgrids
    summary['power_balance_check_scope'] = 'All original-bus constrained AC equations.'
    return summary, bus_values, branch_values, observed.get('domains')


def verify(source, out_dir, min_nodes=100_000):
    source, out_dir = Path(source).resolve(), Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    topology, expected = _survey(source, out_dir)
    reference, ref_v, ref_f, _ = _measure(source, 'nr', expected, out_dir)
    parallel, par_v, par_f, domains = _measure(source, 'partitioned-nr', expected, out_dir)
    if not (reference['source_sha256'] == parallel['source_sha256'] == sha256):
        raise ValueError('两个算法所用输入不一致')
    angles = (par_v[:, 1] - ref_v[:, 1] + 180) % 360 - 180
    fv = par_f - ref_f
    flow_errors = np.hypot(fv[:, 0::2], fv[:, 1::2]).max(axis=1)
    cut = domains['cut']
    differences = {'max_voltage_magnitude_pu': float(np.max(np.abs(par_v[:, 0] - ref_v[:, 0]))),
                   'max_voltage_angle_degree': float(np.max(np.abs(angles))),
                   'max_branch_end_flow_mva': float(flow_errors.max()),
                   'max_cross_domain_branch_end_flow_mva': float(flow_errors[cut].max(initial=0))}
    keys, starts, ends = (expected[k] for k in ('keys', 'starts', 'ends'))
    owners = domains['owners']
    _write_csv(out_dir / 'boundary_ties.csv',
               ('input_line', 'kind', 'interface_type', 'from_bus', 'from_kv', 'from_partition',
                'to_bus', 'to_kv', 'to_partition', 'r_pu', 'x_pu', 'half_g_pu', 'half_b_pu', 'tap_pu',
                'rate_mva', *(f'nr_{key}' for key in FLOW_FIELDS), *(f'schur_{key}' for key in FLOW_FIELDS),
                'max_end_flow_difference_mva'),
               ((expected['branch_line'][i], 'T' if expected['transformer'][i] else 'L', domains['tie_types'][i],
                 *keys[starts[i]], owners[starts[i]], *keys[ends[i]], owners[ends[i]], *expected['parameters'][i],
                 *ref_f[i], *par_f[i], flow_errors[i]) for i in cut))
    mg_ref = {row['id']: row for row in reference['microgrids']}
    if set(mg_ref) != {row['id'] for row in parallel['microgrids']}:
        raise ValueError('两个求解结果的微网标识不一致')
    microgrid_rows = []
    for row in parallel['microgrids']:
        mg_id = row['id']
        ref_row = mg_ref[mg_id]
        microgrid_rows.append((mg_id, row['partition_id'], row['parent_partition_id'], *keys[row['pcc_bus'] - 1],
                               row['pcc_vm_pu'], row['pcc_va_degree'], ref_row['import_p_mw'], ref_row['import_q_mvar'],
                               row['import_p_mw'], row['import_q_mvar'], row['balance_p_mw'], row['balance_q_mvar'],
                               row['max_equation_residual_mva']))
    _write_csv(out_dir / 'microgrid_interfaces.csv',
               ('microgrid_id', 'partition_id', 'parent_partition_id', 'pcc_bus', 'pcc_voltage_kv',
                'pcc_vm_pu', 'pcc_va_degree', 'nr_p_mw', 'nr_q_mvar', 'schur_p_mw', 'schur_q_mvar',
                'schur_balance_p_mw', 'schur_balance_q_mvar', 'schur_max_equation_residual_mva'), microgrid_rows)
    checks = {'single_connected_grid_one_slack': topology['components'] == 1 and topology['slack_count'] == 1,
              'scale_after_ideal_connection_merge': topology['effective_buses'] >= min_nodes,
              'exact_voltage_range': topology['voltage_levels_kv'][0] == 220.0 and topology['voltage_levels_kv'][-1] == 0.4,
              'partition_and_boundary_consistency': len(cut) > 0,
              'main_distribution_microgrid_coupling': all(
                  domains['summary']['cross_domain_branch_count_by_type'].get(kind, 0) > 0
                  for kind in ('main_distribution', 'distribution_microgrid')) and bool(microgrid_rows),
              'ac_solution_comparison': (differences['max_voltage_magnitude_pu'] <= TOLERANCES['voltage_pu']
                                         and differences['max_voltage_angle_degree'] <= TOLERANCES['angle_degree']
                                         and differences['max_branch_end_flow_mva'] <= TOLERANCES['branch_end_flow_mva']),
              'all_bus_power_balance': max(run['original_bus_equation_residual_mva'] for run in (reference, parallel))
              <= TOLERANCES['bus_balance_mva']}
    evidence = {'case': source.name, 'sha256': sha256, 'min_effective_buses': min_nodes,
                'scope': 'Synthetic benchmark evidence; formal acceptance and real-network validity are separate.',
                'topology': topology, 'partitioning': domains['summary'], 'centralized_nr': reference,
                'partitioned_newton_schur': parallel, 'comparison': differences, 'tolerances': TOLERANCES,
                'checks': checks, 'passed': all(checks.values())}
    (out_dir / 'f1_evidence.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2, allow_nan=False) + '\n',
                                              encoding='utf-8')
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case', type=Path, help='汇交或验收使用的静态 DAT 算例')
    parser.add_argument('--out-dir', type=Path, required=True, help='写入核查清单和 JSON 证据的目录')
    parser.add_argument('--min-nodes', type=int, default=100_000, help='理想母联归并后的有效节点数阈值')
    args = parser.parse_args()
    report = verify(args.case, args.out_dir, args.min_nodes)
    print(json.dumps({'evidence': str(args.out_dir / 'f1_evidence.json'), 'passed': report['passed'],
                      'checks': report['checks']}, ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
