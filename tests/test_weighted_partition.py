"""Electrical cuts, unchanged equations and truthful iteration measurements."""
from copy import deepcopy
import base64
from pathlib import Path
import unittest

import numpy as np
from scipy.sparse.csgraph import connected_components

from gmss.core import ROOT, run_case
from gmss.coupled import DomainPlan, solve_coupled, clear_structure_cache
from gmss.dat import newton, stamp
from gmss.partition import build_partitions, available_cpus, clear_partition_cache
from gmss.raw_solver import parse_model, DEFAULT_TRANSFORMER_BASE_MVA
from gmss.microgrid import microgrids_from_dat


class WeightedPartitionTests(unittest.TestCase):
    def setUp(self):
        clear_partition_cache()

    def test_strong_connections_stay_inside_connected_domains(self):
        buses = [{'key': (str(i), 110 if i == 0 else 10), 'subtype': 'S' if i == 0 else ' ',
                  'p': 0., 'q': 0., 'vm': 1., 'va': 0., 'gs': 0., 'bs': 0.} for i in range(9)]
        edges = [{'from': buses[i]['key'], 'to': buses[i+1]['key'], 'r': .0001,
                  'x': .5 if i == 4 else .001, 'tap': 1., 'half_y': 0j} for i in range(8)]
        y = stamp(100, buses, edges)
        model = {'buses': buses, 'reduced': buses, 'branches': edges,
                 'group_index': np.arange(9), 'y_reduced': y}
        original = deepcopy(edges)
        parts = build_partitions(model, target_size=4)
        membership = {node: p['id'] for p in parts for node in p['internal']}
        self.assertEqual(set(membership),set(range(1,9)))
        self.assertEqual(len(parts),2)
        self.assertNotEqual(membership[4],membership[5])
        graph=y.copy();graph.data=np.ones(len(graph.data))
        for part in parts:
            self.assertEqual(connected_components(graph[part['internal']][:,part['internal']],directed=False)[0],1)
        self.assertEqual(edges,original)
        self.assertEqual(model['partitioning']['strategy'],'weighted')
        self.assertEqual(model['partitioning']['available_cpus'],available_cpus())
        self.assertFalse(model['partitioning']['structure_cache_hit'])
        parts[0]['converged'] = True
        reused = build_partitions(model, target_size=4)
        self.assertTrue(model['partitioning']['structure_cache_hit'])
        self.assertIsNone(reused[0]['converged'])
        reused[0]['internal_buses'].clear()
        self.assertTrue(build_partitions(model, target_size=4)[0]['internal_buses'])
        model['branches'][4]['x'] = .001
        build_partitions(model, target_size=4)
        self.assertFalse(model['partitioning']['structure_cache_hit'])

    def test_iteration_boundary_powers_and_group_injections_match_final_equations(self):
        events=[]
        result=run_case(ROOT/'datasets/shijiazhuang/20点sim2合并anony.dat',
                        emit=lambda k,e:events.append((k,e)),builtin=True)
        last=[e for k,e in events if k=='iteration'][-1]
        flows={e['id']:e for e in result['scenario']['lines']+result['scenario']['trafos']}
        for row in last['boundary_flows']:
            expected=flows[row[0]]
            np.testing.assert_allclose(row[1:],[expected[k] for k in ('p','q','p_to','q_to','loading')],atol=1e-8)
        self.assertEqual(last['node_state_count'], len(result['scenario']['buses']))
        states = np.frombuffer(base64.b64decode(last['node_state_base64']), dtype='<f8').reshape(-1, 4)
        for bus,values in zip(result['scenario']['buses'], states):
            np.testing.assert_allclose(values[:2],[bus['vm'],bus['va']],atol=1e-10)
            if bus['merged_group_count']==1:
                np.testing.assert_allclose(values[2:],[bus['p'],bus['q']],atol=1e-5)
        self.assertTrue(all(p['residual_mva']<1e-4 for p in last['partition_states']))
        self.assertTrue(any(p['worker_id'] is not None for p in last['partition_states']))
        before=[e for k,e in events if k=='iteration'][0]
        self.assertGreater(max(p['residual_mva'] for p in before['partition_states']),1)

    def test_star_hub_tree_prevents_cascade_overflow_and_stays_connected(self):
        # 12 MV hubs along a spine, each with 9 LV branches of 10 buses (all < min_cut for T=64)
        buses = [{'key': ('MAIN', 110.0), 'subtype': 'S', 'p': 0., 'q': 0., 'vm': 1., 'va': 0., 'gs': 0., 'bs': 0.}]
        edges = []
        prev_mv = 0
        for h in range(12):
            mv_idx = len(buses)
            buses.append({'key': (f'MV{h}', 10.0), 'subtype': ' ', 'p': 0., 'q': 0., 'vm': 1., 'va': 0., 'gs': 0., 'bs': 0.})
            edges.append({'from': buses[prev_mv]['key'], 'to': buses[mv_idx]['key'], 'r': 0.002, 'x': 0.008, 'tap': 1., 'half_y': 0j})
            prev_mv = mv_idx
            lv_root = len(buses)
            buses.append({'key': (f'LVH{h}', 0.4), 'subtype': ' ', 'p': 0., 'q': 0., 'vm': 1., 'va': 0., 'gs': 0., 'bs': 0.})
            edges.append({'from': buses[mv_idx]['key'], 'to': buses[lv_root]['key'], 'r': 0.01, 'x': 0.06, 'tap': 1., 'half_y': 0j})
            for b in range(9):
                parent_idx = lv_root
                for s in range(10):
                    cur = len(buses)
                    buses.append({'key': (f'L{h}_{b}_{s}', 0.4), 'subtype': ' ', 'p': -0.001, 'q': -0.0005, 'vm': 1., 'va': 0., 'gs': 0., 'bs': 0.})
                    edges.append({'from': buses[parent_idx]['key'], 'to': buses[cur]['key'], 'r': 0.003, 'x': 0.004, 'tap': 1., 'half_y': 0j})
                    parent_idx = cur
        y = stamp(100.0, buses, edges)
        model = {'buses': buses, 'reduced': buses, 'branches': edges,
                 'group_index': np.arange(len(buses)), 'y_reduced': y}
        parts = build_partitions(model, target_size=64)
        sizes = [len(p['internal']) for p in parts]
        self.assertLessEqual(max(sizes), 100)
        graph = y.copy()
        graph.data = np.ones(len(graph.data))
        for part in parts:
            self.assertEqual(connected_components(graph[part['internal']][:, part['internal']], directed=False)[0], 1)

    def test_auto_selection_adapts_to_workers_and_matches_full_nr(self):
        clear_structure_cache()
        src = ROOT / 'datasets/shijiazhuang/13点sim2合并anony.dat'
        base, buses, branches, _, _ = parse_model(src, DEFAULT_TRANSFORMER_BASE_MVA)
        mgs = microgrids_from_dat(buses, branches)
        lookup = {b['key']: i for i, b in enumerate(buses)}
        parent = list(range(len(buses)))
        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        ordinary = []
        for b in branches:
            if b['regularized']:
                b['x'] = 0.0
                b['f'], b['t'] = lookup[b['from']], lookup[b['to']]
                parent[find(b['t'])] = find(b['f'])
            else:
                ordinary.append(b)
        groups = {}
        for i in range(len(buses)):
            groups.setdefault(find(i), []).append(i)
        gi = np.empty(len(buses), dtype=int)
        red = []
        for j, m in enumerate(groups.values()):
            gi[m] = j
            ctrl = [i for i in m if buses[i]['subtype'] != ' ']
            anc = ctrl[0] if ctrl else m[0]
            b = dict(buses[anc])
            b['p'] = sum(buses[i]['p'] for i in m)
            b['q'] = sum(buses[i]['q'] for i in m)
            b['gs'] = sum(buses[i]['gs'] for i in m)
            b['bs'] = sum(buses[i]['bs'] for i in m)
            red.append(b)
        from scipy.sparse import coo_matrix
        c = coo_matrix((np.ones(len(buses)), (np.arange(len(buses)), gi)), shape=(len(buses), len(red))).tocsr()
        y_red = (c.T @ stamp(base, buses, ordinary) @ c).tocsr()
        model = {'base': base, 'buses': buses, 'reduced': red, 'branches': branches,
                 'group_index': gi, 'y_reduced': y_red, 'microgrids': mgs}

        chosen = {}
        for w in (4, 8):
            clear_partition_cache()
            parts = build_partitions(model, workers=w)
            info = model['partitioning']
            self.assertEqual(info['effective_workers'], min(w, available_cpus()))
            self.assertEqual(info['available_cpus'], available_cpus())
            for cand in info['candidates']:
                self.assertGreater(cand['schur_lu_nnz'], 0)
                self.assertGreater(cand['schur_lu_flops'], 0)
                self.assertAlmostEqual(cand['coordinator_ops'], cand['schur_lu_flops'] + cand['schur_lu_nnz'], places=1)
                self.assertAlmostEqual(cand['estimated_cost'], cand['local_ops_max'] + cand['coordinator_ops'], places=1)
            chosen[w] = (info['target_size'], parts)

        if available_cpus() >= 8:
            self.assertLessEqual(chosen[8][0], chosen[4][0])
            # Verify unified full-graph BTC-MEP-FM eliminates tiny fragments cleanly
            parts8 = chosen[8][1]
            dist_sizes = [len(p['internal']) for p in parts8 if p.get('subsystem_type') != 'microgrid']
            self.assertGreaterEqual(min(dist_sizes), 80)
            self.assertLessEqual(max(dist_sizes) / min(dist_sizes), 3.0)
            # Verify unconstrained LPT worker_offsets balance and exact NR agreement
            plan = DomainPlan(red, y_red, parts8)
            plan.schedule_workers(8)
            self.assertEqual(len(plan.worker_offsets), 9)
            self.assertEqual(int(plan.worker_offsets[0]), 0)
            self.assertEqual(int(plan.worker_offsets[-1]), len(plan.domain_interior_counts))
            bin_costs = [float(plan.domain_costs[plan.schedule[plan.worker_offsets[i]:plan.worker_offsets[i + 1]]].sum()) for i in range(8)]
            self.assertLess(max(bin_costs) / (sum(bin_costs) / 8.0), 1.25)
            v_part, _ = solve_coupled(base, red, y_red, parts8, workers=8)
            v_nr, _ = newton(base, red, y_red)
            np.testing.assert_allclose(v_part, v_nr, atol=1e-10)


if __name__=='__main__':
    unittest.main()
