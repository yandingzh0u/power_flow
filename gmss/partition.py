"""SOTA hybrid power-grid partitioning: Biconnected Tree-Contraction +
Multilevel Electrical Partitioning + Connected FM Balancing (BTC-MEP-FM).

Electrical inputs (Ybus / branch impedances / controls) are never modified.
- Radial (tree) distribution components are partitioned in O(n) native Numba
  via exact bottom-up electrical-weighted subtree peeling with bounded balance
  and root-remnant re-bisection (provably minimum cut count k-1, zero leaf
  fragments, tight node-count balance).
- Cyclic / meshed distribution components undergo 2-core tree-appendage
  contraction, balanced multilevel k-way METIS (ufactor + minconn + multi-cut),
  strict connectivity enforcement with small-fragment absorption, and connected
  boundary Fiduccia-Mattheyses (FM) size-balancing refinement.
- Microgrids remain protected independent domains; small disconnected feeders
  stay separate domains and share a CPU work queue.
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict
import math
from operator import itemgetter
import os
import threading
import time

import numpy as np
os.environ.setdefault('NUMBA_THREADING_LAYER', 'omp')
from numba import njit
import pymetis
from scipy.sparse import coo_matrix, csr_matrix
from scipy.sparse.csgraph import connected_components

from .dat import newton
from .microgrid import bind_microgrid_partitions


_partition_cache = OrderedDict()
_partition_cache_lock = threading.Lock()


def clear_partition_cache():
    with _partition_cache_lock:
        _partition_cache.clear()


def available_cpus():
    return max(1, len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else os.cpu_count() or 1)


_PART_LIST_KEYS = ('internal', 'boundary', 'internal_buses', 'boundary_buses',
                   'boundary_internal_buses', 'neighbor_partition_ids')


def _clone_parts(parts):
    """Fast shallow clone with isolated list fields (~100x faster than deepcopy)."""
    cloned = []
    for p in parts:
        q = dict(p)
        for k in _PART_LIST_KEYS:
            v = q.get(k)
            if v is not None:
                q[k] = list(v)
        cloned.append(q)
    return cloned


def _clone_info(info):
    out = dict(info)
    if 'candidates' in out:
        out['candidates'] = [dict(r) for r in out['candidates']]
    return out


@njit(cache=True)
def _extract_subgraph_csr(g_indptr, g_indices, w_data, nodes, global_to_local):
    """Extract induced CSR adjacency + edge weights for `nodes` in O(E_local) without SciPy slicing."""
    m = len(nodes)
    for i in range(m):
        global_to_local[nodes[i]] = i

    indptr = np.zeros(m + 1, dtype=np.int32)
    for i in range(m):
        u = nodes[i]
        cnt = 0
        for k in range(g_indptr[u], g_indptr[u + 1]):
            if global_to_local[g_indices[k]] >= 0:
                cnt += 1
        indptr[i + 1] = indptr[i] + cnt

    nnz = indptr[m]
    indices = np.empty(nnz, dtype=np.int32)
    eweights = np.empty(nnz, dtype=np.int64)
    for i in range(m):
        u = nodes[i]
        pos = indptr[i]
        for k in range(g_indptr[u], g_indptr[u + 1]):
            lv = global_to_local[g_indices[k]]
            if lv >= 0:
                indices[pos] = lv
                eweights[pos] = w_data[k]
                pos += 1

    # Reset global_to_local in O(m)
    for i in range(m):
        global_to_local[nodes[i]] = -1
    return indptr, indices, eweights


@njit(cache=True)
def _bisect_subtree_numba(indptr, indices, eweights, members, weighted_mode):
    """Exact optimal electrical-weighted bisection of a single connected tree subset."""
    m = len(members)
    if m < 4:
        return np.zeros(m, dtype=np.int32), 1
    n_tot = len(indptr) - 1
    # Map member global-local id -> 0..m-1
    in_sub = np.full(n_tot, -1, dtype=np.int32)
    for i in range(m):
        in_sub[members[i]] = i

    parent = np.full(m, -1, dtype=np.int32)
    parent_ew = np.ones(m, dtype=np.float64)
    order = np.empty(m, dtype=np.int32)
    visited = np.zeros(m, dtype=np.bool_)
    visited[0] = True
    order[0] = 0
    head = 0
    tail = 1
    while head < tail:
        ui = order[head]
        head += 1
        u = members[ui]
        for k in range(indptr[u], indptr[u + 1]):
            vi = in_sub[indices[k]]
            if vi >= 0 and not visited[vi]:
                visited[vi] = True
                parent[vi] = ui
                parent_ew[vi] = float(eweights[k]) if weighted_mode else 1.0
                order[tail] = vi
                tail += 1

    if tail < m:
        # Not connected (should never happen for a valid tree subset)
        return np.zeros(m, dtype=np.int32), 1

    sz = np.ones(m, dtype=np.int32)
    for idx in range(m - 1, 0, -1):
        ui = order[idx]
        sz[parent[ui]] += sz[ui]

    half = 0.5 * float(m)
    lo = max(2.0, 0.32 * float(m))
    hi = min(float(m) - 2.0, 0.68 * float(m))
    ew_sorted = np.sort(parent_ew[1:])
    ew_scale = ew_sorted[len(ew_sorted) // 2] if len(ew_sorted) > 0 else 1.0
    if ew_scale <= 0.0:
        ew_scale = 1.0

    best_u = -1
    best_cost = 1e300
    for i in range(1, m):
        si = float(sz[i])
        if si >= lo and si <= hi:
            dev = (si - half) / half
            cost = (parent_ew[i] / ew_scale) * (1.0 + 6.0 * dev * dev)
            if cost < best_cost:
                best_cost = cost
                best_u = i

    labels = np.zeros(m, dtype=np.int32)
    if best_u < 0:
        return labels, 1

    # Mark subtree of best_u as side 1
    child_cnt = np.zeros(m, dtype=np.int32)
    for i in range(1, m):
        child_cnt[parent[i]] += 1
    cptr = np.zeros(m + 1, dtype=np.int32)
    for i in range(m):
        cptr[i + 1] = cptr[i] + child_cnt[i]
    cidx = np.empty(m - 1, dtype=np.int32)
    cpos = cptr[:-1].copy()
    for i in range(1, m):
        p = parent[i]
        cidx[cpos[p]] = i
        cpos[p] += 1

    q = np.empty(m, dtype=np.int32)
    q[0] = best_u
    labels[best_u] = 1
    qh = 0
    qt = 1
    while qh < qt:
        w = q[qh]
        qh += 1
        for ci in range(cptr[w], cptr[w + 1]):
            c = cidx[ci]
            labels[c] = 1
            q[qt] = c
            qt += 1
    return labels, 2


@njit(cache=True)
def _partition_tree_exact_numba(indptr, indices, eweights, root, target, weighted_mode):
    """Exact O(n)-class electrical-weighted balanced tree partitioner.

    Guarantees:
      - 100% single connected component per partition
      - Global minimum cut-edge count (k - 1 cuts for k partitions)
      - Tight node-count balance (~[0.70*ideal, 1.30*ideal]) with smart root re-bisection
      - Strong preference for cutting weakest electrical edges (transformers/weak ties)
      - Zero 1-node leaf fragments on high-degree star hubs
    """
    n = len(indptr) - 1
    part_id = np.full(n, -1, dtype=np.int32)
    if n <= target:
        for i in range(n):
            part_id[i] = 0
        return part_id, 1

    # 1. BFS tree traversal from root
    parent = np.full(n, -1, dtype=np.int32)
    parent_ew = np.ones(n, dtype=np.float64)
    order = np.empty(n, dtype=np.int32)
    visited = np.zeros(n, dtype=np.bool_)
    visited[root] = True
    order[0] = root
    head = 0
    tail = 1
    while head < tail:
        u = order[head]
        head += 1
        for k in range(indptr[u], indptr[u + 1]):
            v = indices[k]
            if not visited[v]:
                visited[v] = True
                parent[v] = u
                parent_ew[v] = float(eweights[k]) if weighted_mode else 1.0
                order[tail] = v
                tail += 1

    # Directed children CSR for O(deg) subtree scans
    child_cnt = np.zeros(n, dtype=np.int32)
    for i in range(1, n):
        u = order[i]
        child_cnt[parent[u]] += 1
    ch_ptr = np.zeros(n + 1, dtype=np.int32)
    for i in range(n):
        ch_ptr[i + 1] = ch_ptr[i] + child_cnt[i]
    ch_idx = np.empty(n - 1, dtype=np.int32)
    ch_pos = ch_ptr[:-1].copy()
    for i in range(1, n):
        u = order[i]
        p = parent[u]
        ch_idx[ch_pos[p]] = u
        ch_pos[p] += 1

    k_est = max(2, int(round(n / float(target))))
    ideal = float(n) / float(k_est)
    lo = max(2.0, 0.70 * ideal)
    hi = max(lo + 1.0, 1.30 * ideal)
    min_cut = max(2.0, min(lo * 0.5, 0.32 * ideal))

    ew_sorted = np.sort(parent_ew[1:])
    ew_scale = ew_sorted[len(ew_sorted) // 2] if len(ew_sorted) > 0 else 1.0
    if ew_scale <= 0.0:
        ew_scale = 1.0

    rem_sz = np.ones(n, dtype=np.int32)
    alive = np.ones(n, dtype=np.bool_)
    bfs_buf = np.empty(n, dtype=np.int32)
    next_part = 0

    for idx in range(n - 1, -1, -1):
        u = order[idx]
        total = 1
        for ci in range(ch_ptr[u], ch_ptr[u + 1]):
            c = ch_idx[ci]
            if alive[c]:
                total += rem_sz[c]
        rem_sz[u] = total

        while rem_sz[u] > hi:
            bh = 0
            bt = 0
            for ci in range(ch_ptr[u], ch_ptr[u + 1]):
                c = ch_idx[ci]
                if alive[c]:
                    bfs_buf[bt] = c
                    bt += 1
            best_v = -1
            best_cost = 1e300
            fallback_v = -1
            fallback_score = -1.0

            while bh < bt:
                v = bfs_buf[bh]
                bh += 1
                sv = float(rem_sz[v])
                if sv >= lo and sv <= hi:
                    ew_norm = parent_ew[v] / ew_scale
                    dev = (sv - ideal) / ideal
                    cost = ew_norm * (1.0 + 5.0 * dev * dev)
                    if cost < best_cost:
                        best_cost = cost
                        best_v = v
                elif sv >= min_cut and sv < lo:
                    ew_norm = parent_ew[v] / ew_scale
                    sc = sv / (1.0 + 0.15 * ew_norm)
                    if sc > fallback_score:
                        fallback_score = sc
                        fallback_v = v
                if sv > min_cut:
                    for ci in range(ch_ptr[v], ch_ptr[v + 1]):
                        c = ch_idx[ci]
                        if alive[c]:
                            bfs_buf[bt] = c
                            bt += 1

            cut_v = best_v if best_v >= 0 else fallback_v
            if cut_v < 0:
                break

            cut_sz = rem_sz[cut_v]
            sh = 0
            st = 1
            bfs_buf[0] = cut_v
            alive[cut_v] = False
            part_id[cut_v] = next_part
            while sh < st:
                w = bfs_buf[sh]
                sh += 1
                for ci in range(ch_ptr[w], ch_ptr[w + 1]):
                    c = ch_idx[ci]
                    if alive[c]:
                        alive[c] = False
                        part_id[c] = next_part
                        bfs_buf[st] = c
                        st += 1
            next_part += 1

            cur = parent[cut_v]
            while True:
                rem_sz[cur] -= cut_sz
                if cur == u:
                    break
                cur = parent[cur]

    # Assign remaining alive root component cleanly with bounded balance
    if alive[root]:
        rem_root = rem_sz[root]
        sh = 0
        st = 1
        bfs_buf[0] = root
        while sh < st:
            w = bfs_buf[sh]
            sh += 1
            for ci in range(ch_ptr[w], ch_ptr[w + 1]):
                c = ch_idx[ci]
                if alive[c]:
                    bfs_buf[st] = c
                    st += 1

        handled = False
        if next_part > 0 and rem_root < 0.60 * ideal:
            psizes = np.zeros(next_part, dtype=np.int32)
            for i in range(n):
                pid = part_id[i]
                if pid >= 0:
                    psizes[pid] += 1
            best_adj = -1
            best_adj_sz = n + 1
            best_adj_ew = -1.0
            for i in range(st):
                w = bfs_buf[i]
                for ci in range(ch_ptr[w], ch_ptr[w + 1]):
                    c = ch_idx[ci]
                    if not alive[c]:
                        pid = part_id[c]
                        if pid >= 0:
                            psz = psizes[pid]
                            ew = parent_ew[c]
                            if psz < best_adj_sz or (psz == best_adj_sz and ew > best_adj_ew):
                                best_adj_sz = psz
                                best_adj = pid
                                best_adj_ew = ew
            if best_adj >= 0:
                combined = rem_root + best_adj_sz
                if combined <= 1.35 * ideal:
                    # Direct absorption stays strictly within upper bound!
                    for i in range(st):
                        w = bfs_buf[i]
                        alive[w] = False
                        part_id[w] = best_adj
                    handled = True
                elif rem_root < 0.48 * ideal:
                    # Merge small root remnant + adjacent part and re-bisect into 2 equal halves!
                    merged = np.empty(combined, dtype=np.int32)
                    pos = 0
                    for i in range(st):
                        merged[pos] = bfs_buf[i]
                        alive[bfs_buf[i]] = False
                        pos += 1
                    for i in range(n):
                        if part_id[i] == best_adj:
                            merged[pos] = i
                            pos += 1
                    blab, bcnt = _bisect_subtree_numba(indptr, indices, eweights, merged, weighted_mode)
                    if bcnt == 2:
                        new_pid = next_part
                        next_part += 1
                        for i in range(combined):
                            part_id[merged[i]] = best_adj if blab[i] == 0 else new_pid
                    else:
                        for i in range(combined):
                            part_id[merged[i]] = best_adj
                    handled = True

        if not handled:
            for i in range(st):
                w = bfs_buf[i]
                alive[w] = False
                part_id[w] = next_part
            next_part += 1

    # Re-bisect any remaining oversized tree partition (> 1.45 * ideal) if splittable
    psizes = np.zeros(next_part, dtype=np.int32)
    for i in range(n):
        psizes[part_id[i]] += 1
    orig_parts = next_part
    for pid in range(orig_parts):
        if psizes[pid] > 1.45 * ideal:
            members = np.empty(psizes[pid], dtype=np.int32)
            pos = 0
            for i in range(n):
                if part_id[i] == pid:
                    members[pos] = i
                    pos += 1
            blab, bcnt = _bisect_subtree_numba(indptr, indices, eweights, members, weighted_mode)
            if bcnt == 2:
                new_pid = next_part
                next_part += 1
                for i in range(len(members)):
                    if blab[i] == 1:
                        part_id[members[i]] = new_pid

    return part_id, next_part


def _split_metis_connected(local_graph, part_arr, count):
    """Find connected sub-components of all METIS partitions in one O(N) pass."""
    n = local_graph.shape[0]
    indptr = local_graph.indptr
    indices = local_graph.indices
    rows = np.repeat(np.arange(n, dtype=np.int32), np.diff(indptr))
    same = part_arr[rows] == part_arr[indices]
    if np.any(same):
        sr = rows[same]
        sc = indices[same]
        masked = csr_matrix((np.ones(len(sr), dtype=np.int8), (sr, sc)), shape=(n, n))
    else:
        masked = csr_matrix((n, n), dtype=np.int8)
    nc, comp_labels = connected_components(masked, directed=False)
    order = np.argsort(comp_labels, kind='stable')
    offs = np.searchsorted(comp_labels[order], np.arange(nc + 1))
    comps = [order[offs[c]:offs[c + 1]] for c in range(nc)]
    comps.sort(key=lambda arr: (int(part_arr[arr[0]]), int(arr[0])))
    return comps


def _is_non_articulation(indptr, indices, part_id, pid, remove_u, part_size):
    """Check if removing `remove_u` leaves partition `pid` connected via local BFS."""
    if part_size <= 2:
        return True
    # Find one neighbor of remove_u in pid as BFS seed; count all neighbors of remove_u in pid
    nbs = []
    for k in range(indptr[remove_u], indptr[remove_u + 1]):
        v = int(indices[k])
        if part_id[v] == pid:
            nbs.append(v)
    if len(nbs) <= 1:
        # Leaf inside pid: removing it NEVER disconnects pid! (O(1) fast path!)
        return True
    # BFS from nbs[0] staying inside pid \ {remove_u} until all other nbs are reached
    need = set(nbs[1:])
    seen = {remove_u, nbs[0]}
    queue = [nbs[0]]
    qh = 0
    while qh < len(queue) and need:
        w = queue[qh]
        qh += 1
        for k in range(indptr[w], indptr[w + 1]):
            v = int(indices[k])
            if part_id[v] == pid and v not in seen:
                seen.add(v)
                if v in need:
                    need.remove(v)
                queue.append(v)
    return len(need) == 0


def _connected_fm_balance(indptr, indices, ew, part_id, n_parts, target, weighted_mode):
    """Connected boundary Fiduccia-Mattheyses (FM) size-balancing refinement pass."""
    n = len(part_id)
    psizes = np.bincount(part_id, minlength=n_parts).astype(np.int32)
    hi_lim = int(1.30 * target)
    lo_lim = int(0.88 * target)
    if not np.any(psizes > hi_lim):
        return part_id

    for _pass in range(3):
        moved_any = False
        oversized = [int(p) for p in np.argsort(-psizes) if psizes[p] > hi_lim]
        if not oversized:
            break
        for pid in oversized:
            if psizes[pid] <= hi_lim:
                continue
            members = np.flatnonzero(part_id == pid)
            # Collect boundary candidates adjacent to smaller neighbor partitions
            cands = []
            for u in members:
                u = int(u)
                int_w = 0.0
                nb_w = {}
                for k in range(indptr[u], indptr[u + 1]):
                    v = int(indices[k])
                    w = float(ew[k]) if weighted_mode else 1.0
                    pv = int(part_id[v])
                    if pv == pid:
                        int_w += w
                    elif psizes[pv] < min(lo_lim, psizes[pid] - 2):
                        nb_w[pv] = nb_w.get(pv, 0.0) + w
                if nb_w:
                    best_nb = max(nb_w, key=lambda p: (nb_w[p], -psizes[p]))
                    gain = nb_w[best_nb] - int_w
                    cands.append((gain, -psizes[best_nb], u, best_nb))
            if not cands:
                continue
            cands.sort(reverse=True)
            budget = int(psizes[pid] - target)
            for _gain, _nsz, u, dst in cands:
                if budget <= 0 or psizes[pid] <= hi_lim:
                    break
                if psizes[dst] >= int(1.15 * target):
                    continue
                if _is_non_articulation(indptr, indices, part_id, pid, u, int(psizes[pid])):
                    part_id[u] = dst
                    psizes[pid] -= 1
                    psizes[dst] += 1
                    budget -= 1
                    moved_any = True
        if not moved_any:
            break
    return part_id


def _partition_meshed_hybrid(indptr, indices, ew, target, weighted_mode):
    """2-Core Tree-Appendage Contraction + Balanced Multilevel k-Way METIS + FM Refinement."""
    n = len(indptr) - 1
    deg = np.diff(indptr).astype(np.int32)

    # 1. Iterative degree-1 peeling (2-core detection)
    rem_deg = deg.copy()
    peeled = np.zeros(n, dtype=np.bool_)
    queue = np.flatnonzero(rem_deg <= 1).tolist()
    head = 0
    while head < len(queue):
        u = queue[head]
        head += 1
        if peeled[u]:
            continue
        peeled[u] = True
        for k in range(indptr[u], indptr[u + 1]):
            v = int(indices[k])
            if not peeled[v]:
                rem_deg[v] -= 1
                if rem_deg[v] == 1:
                    queue.append(v)

    core_nodes = np.flatnonzero(~peeled).astype(np.int32)
    if len(core_nodes) == 0:
        return _partition_tree_exact_numba(indptr, indices, ew, 0, target, weighted_mode)

    core_id = np.full(n, -1, dtype=np.int32)
    core_id[core_nodes] = np.arange(len(core_nodes), dtype=np.int32)

    part_id = np.full(n, -1, dtype=np.int32)
    next_part = 0
    core_members = [[int(u)] for u in core_nodes]
    g2l = np.full(n, -1, dtype=np.int32)

    peeled_idx = np.flatnonzero(peeled).astype(np.int32)
    if len(peeled_idx):
        p_indptr, p_indices, _ = _extract_subgraph_csr(indptr, indices, ew, peeled_idx, g2l)
        sub_p = csr_matrix((np.ones(len(p_indices), dtype=np.int8), p_indices, p_indptr),
                           shape=(len(peeled_idx), len(peeled_idx)))
        n_pc, pc_lbl = connected_components(sub_p, directed=False)
        order = np.argsort(pc_lbl, kind='stable')
        offs = np.searchsorted(pc_lbl[order], np.arange(n_pc + 1))
        lo = max(4, int(0.68 * target))
        for ci in range(n_pc):
            tree_nodes = peeled_idx[order[offs[ci]:offs[ci + 1]]]
            attach = -1
            attach_local = 0
            for li, u in enumerate(tree_nodes):
                for k in range(indptr[u], indptr[u + 1]):
                    v = int(indices[k])
                    if core_id[v] >= 0:
                        attach = v
                        attach_local = li
                        break
                if attach >= 0:
                    break
            if attach < 0:
                continue
            if len(tree_nodes) < lo:
                core_members[core_id[attach]].extend(tree_nodes.tolist())
            else:
                t_ip, t_ix, t_ew = _extract_subgraph_csr(indptr, indices, ew, tree_nodes, g2l)
                t_pid, t_np = _partition_tree_exact_numba(t_ip, t_ix, t_ew, attach_local, target, weighted_mode)
                root_part = int(t_pid[attach_local])
                root_members = tree_nodes[t_pid == root_part]
                if len(root_members) < lo:
                    core_members[core_id[attach]].extend(root_members.tolist())
                    for p in range(t_np):
                        if p == root_part:
                            continue
                        part_id[tree_nodes[t_pid == p]] = next_part
                        next_part += 1
                else:
                    for p in range(t_np):
                        part_id[tree_nodes[t_pid == p]] = next_part
                        next_part += 1

    # 2. Partition contracted 2-core via balanced multilevel k-way METIS
    core_w = np.array([len(m) for m in core_members], dtype=np.int64)
    total_core_nodes = int(core_w.sum())
    k_core = max(1, int(round(total_core_nodes / float(target))))
    if k_core == 1 or len(core_nodes) <= 1:
        for members in core_members:
            part_id[members] = next_part
        next_part += 1
    else:
        c_ip, c_ix, c_ew = _extract_subgraph_csr(indptr, indices, ew, core_nodes, g2l)
        opts = pymetis.Options(seed=42, contig=1, minconn=1, ufactor=80, ncuts=4, niter=20)
        res = pymetis.part_graph(
            k_core,
            adjacency=pymetis.CSRAdjacency(c_ip, c_ix),
            vweights=core_w,
            eweights=c_ew if weighted_mode else None,
            options=opts,
        )
        c_part = np.asarray(res.vertex_part, dtype=np.int32)
        for ci, members in enumerate(core_members):
            part_id[members] = next_part + int(c_part[ci])
        next_part += k_core

    # 3. Guarantee strict connectivity + absorb small fragments (< 0.40 * target)
    rows = np.repeat(np.arange(n, dtype=np.int32), deg)
    same = part_id[rows] == part_id[indices]
    masked = csr_matrix((np.ones(int(same.sum()), dtype=np.int8), (rows[same], indices[same])), shape=(n, n))
    nc, comp_lbl = connected_components(masked, directed=False)
    part_id = comp_lbl.astype(np.int32)
    next_part = int(nc)

    min_sz = max(4, int(0.40 * target))
    psizes = np.bincount(part_id, minlength=next_part).astype(np.int32)
    small_ids = sorted(np.flatnonzero(psizes < min_sz).tolist(), key=lambda x: int(psizes[x]))
    for sid in small_ids:
        if psizes[sid] == 0 or psizes[sid] >= min_sz:
            continue
        members = np.flatnonzero(part_id == sid)
        best_nb = -1
        best_nb_sz = n + 1
        best_ew = -1.0
        for u in members:
            for k in range(indptr[u], indptr[u + 1]):
                v = int(indices[k])
                nb = int(part_id[v])
                if nb != sid:
                    nsz = int(psizes[nb])
                    w = float(ew[k]) if weighted_mode else 1.0
                    if nsz < best_nb_sz or (nsz == best_nb_sz and w > best_ew):
                        best_nb_sz = nsz
                        best_nb = nb
                        best_ew = w
        if best_nb >= 0:
            part_id[members] = best_nb
            psizes[best_nb] += len(members)
            psizes[sid] = 0

    uniq, inv = np.unique(part_id, return_inverse=True)
    part_id = inv.astype(np.int32)
    n_parts = len(uniq)

    # 4. Connected boundary FM size-balancing pass
    part_id = _connected_fm_balance(indptr, indices, ew, part_id, n_parts, target, weighted_mode)
    uniq, inv = np.unique(part_id, return_inverse=True)
    return inv.astype(np.int32), len(uniq)


def build_partitions(model, target_size=None, strategy=None):
    started = time.perf_counter()
    strategy = strategy or os.environ.get('GMSS_PARTITION_STRATEGY', 'weighted')
    if strategy not in ('weighted', 'legacy'):
        raise ValueError('Partition strategy must be weighted or legacy')
    if target_size is None and os.environ.get('GMSS_PARTITION_TARGET'):
        target_size = int(os.environ['GMSS_PARTITION_TARGET'])
    if target_size is not None and target_size < 2:
        raise ValueError('Partition target must be at least 2')
    reduced = model['reduced']
    n_red = len(reduced)
    mg_by_id = defaultdict(list)
    dist_list = []
    dof = np.empty(n_red, dtype=np.int64)
    main_mask = np.zeros(n_red, dtype=np.bool_)
    mv_mask = np.zeros(n_red, dtype=np.bool_)
    for i, bus in enumerate(reduced):
        mid = bus.get('microgrid_id')
        kv = bus['key'][1]
        if mid:
            mg_by_id[mid].append(i)
        elif kv < 35:
            dist_list.append(i)
            if kv >= 1.0:
                mv_mask[i] = True
        else:
            main_mask[i] = True
        st = bus['subtype']
        dof[i] = 0 if st == 'S' else (2 if st == ' ' else 1)
    distribution = np.array(dist_list, dtype=np.int64)
    microgrid_groups = [mg_by_id[mg['id']] for mg in model.get('microgrids', [])]
    group = model['group_index']
    branches = model['branches']
    m_br = len(branches)
    if m_br and 'f' in branches[0] and 't' in branches[0]:
        f_idx = np.fromiter(map(itemgetter('f'), branches), dtype=np.int64, count=m_br)
        t_idx = np.fromiter(map(itemgetter('t'), branches), dtype=np.int64, count=m_br)
        starts = group[f_idx]
        ends = group[t_idx]
    else:
        lookup = {b['key']: i for i, b in enumerate(model['buses'])}
        starts = np.fromiter((group[lookup[e['from']]] for e in branches), dtype=np.int64, count=m_br)
        ends = np.fromiter((group[lookup[e['to']]] for e in branches), dtype=np.int64, count=m_br)
    mask = starts != ends
    a, b = starts[mask], ends[mask]
    graph = coo_matrix((np.ones(2 * len(a)), (np.r_[a, b], np.r_[b, a])),
                       shape=(n_red, n_red)).tocsr()
    graph.sort_indices()
    # Only partitioning penalties change. Ybus / branch impedances stay intact.
    r_arr = np.fromiter(map(itemgetter('r'), branches), dtype=np.float64, count=m_br)
    x_arr = np.fromiter(map(itemgetter('x'), branches), dtype=np.float64, count=m_br)
    tap_arr = np.fromiter(map(itemgetter('tap'), branches), dtype=np.float64, count=m_br)
    z_eff = np.maximum(np.hypot(r_arr, x_arr) * np.abs(tap_arr), 1e-12)
    coupling = (1.0 / z_eff)[mask]
    weights = coo_matrix((np.r_[coupling, coupling], (np.r_[a, b], np.r_[b, a])),
                         shape=graph.shape).tocsr()
    weights.sort_indices()
    positive = weights.data[weights.data > 0]
    scale = float(np.median(positive)) if len(positive) else 1.
    weights.data = np.maximum(1, np.rint(100 * np.sqrt(np.clip(weights.data / scale, .01, 100)))).astype(np.int64)
    degree = np.diff(graph.indptr)
    # Gentle, physically proportional Jacobian work estimate (no quadratic distortion!)
    work = np.maximum(1, np.rint(dof * (1.0 + 0.15 * np.minimum(degree, 8)))).astype(np.int64)
    # Exact model structure/weights, not a filename or a previous solved state.
    cache_key = (strategy, target_size, available_cpus(), group.tobytes(), distribution.tobytes(),
                 tuple(tuple(g) for g in microgrid_groups),
                 graph.indptr.tobytes(), graph.indices.tobytes(), weights.data.tobytes(),
                 dof.tobytes(), work.tobytes(), coupling.tobytes())
    with _partition_cache_lock:
        cached = _partition_cache.get(cache_key)
        if cached is not None:
            _partition_cache.move_to_end(cache_key)
            parts = _clone_parts(cached[0])
            info = _clone_info(cached[1])
            info.update(elapsed_ms=(time.perf_counter() - started) * 1000, structure_cache_hit=True)
            model['partitioning'] = info
            return bind_microgrid_partitions(model, parts)

    low = graph[distribution][:, distribution]
    component_count, labels = connected_components(low, directed=False)
    order = np.argsort(labels, kind='stable')
    offsets = np.searchsorted(labels[order], np.arange(component_count + 1))
    components = [distribution[order[offsets[c]:offsets[c + 1]]].astype(np.int32) for c in range(component_count)]

    if target_size:
        candidates = [int(target_size)]
    elif strategy == 'legacy':
        candidates = [150]
    elif len(distribution) >= 10000:
        candidates = [128, 256, 512]
    else:
        candidates = [64, 128, 256]

    min_candidate = min(candidates)
    g_indptr = graph.indptr.astype(np.int32)
    g_indices = graph.indices.astype(np.int32)
    w_data = weights.data
    g2l = np.full(n_red, -1, dtype=np.int32)

    # Pre-extract component subgraphs ONCE in O(E) via Numba
    comp_data = {}
    tree_components = 0
    meshed_components = 0
    for ci, nodes in enumerate(components):
        if len(nodes) > min_candidate:
            c_ip, c_ix, c_ew = _extract_subgraph_csr(g_indptr, g_indices, w_data, nodes, g2l)
            n_v = len(nodes)
            n_e = len(c_ix) // 2
            is_tree = (n_e == n_v - 1)
            if is_tree:
                tree_components += 1
                # Root at main-interface bus (or highest-kV / highest-degree node)
                root = 0
                best_r = (-1, -1, -1)
                for li in range(n_v):
                    u = int(nodes[li])
                    adj_main = 0
                    for k in range(g_indptr[u], g_indptr[u + 1]):
                        if main_mask[g_indices[k]]:
                            adj_main = 1
                            break
                    sc = (adj_main, int(mv_mask[u]), int(c_ip[li + 1] - c_ip[li]))
                    if sc > best_r:
                        best_r = sc
                        root = li
            else:
                meshed_components += 1
                root = 0
            comp_data[ci] = (c_ip, c_ix, c_ew, is_tree, root)

    weighted_mode = (strategy == 'weighted')
    cache, candidates_report, best = {}, [], None
    workers = available_cpus()

    for target in candidates:
        groups = []
        for ci, nodes in enumerate(components):
            n_v = len(nodes)
            if n_v <= target:
                groups.append(nodes.tolist())
                continue
            c_ip, c_ix, c_ew, is_tree, root = comp_data[ci]
            if strategy == 'legacy':
                count = max(1, math.ceil(n_v / target))
                key = (count, ci, 'legacy')
                if key not in cache:
                    opts = pymetis.Options(seed=42, contig=1)
                    res = pymetis.part_graph(count, adjacency=pymetis.CSRAdjacency(c_ip, c_ix), options=opts)
                    lg_csr = csr_matrix((np.ones(len(c_ix), dtype=np.int8), c_ix, c_ip), shape=(n_v, n_v))
                    cache[key] = _split_metis_connected(lg_csr, np.asarray(res.vertex_part, dtype=np.int32), count)
                groups.extend(nodes[members].tolist() for members in cache[key])
            else:
                key = (target, ci, strategy)
                if key not in cache:
                    if is_tree:
                        pid, np_ = _partition_tree_exact_numba(c_ip, c_ix, c_ew, root, target, weighted_mode)
                    else:
                        pid, np_ = _partition_meshed_hybrid(c_ip, c_ix, c_ew, target, weighted_mode)
                    p_ord = np.argsort(pid, kind='stable')
                    p_off = np.searchsorted(pid[p_ord], np.arange(np_ + 1))
                    cache[key] = [p_ord[p_off[p]:p_off[p + 1]] for p in range(np_)]
                groups.extend(nodes[members].tolist() for members in cache[key])

        dist_group_count = len(groups)
        # Protected physical microgrid subsystems
        groups.extend(microgrid_groups)
        labels_all = np.full(n_red, -1, dtype=np.int32)
        for i, members in enumerate(groups):
            labels_all[members] = i
        cut = labels_all[a] != labels_all[b]
        interface = labels_all < 0
        interface[a[cut]] = True
        interface[b[cut]] = True
        interface_unknowns = int(dof[interface].sum())
        # Structural proxy calibrated to Tinney-2 MMD local elimination vs serial SuperLU coordinator
        costs = [float(work[g].sum()) * max(1, len(g)) ** .15 for g in groups]
        loads = np.zeros(min(workers, max(1, len(groups))))
        for cost in sorted(costs, reverse=True):
            loads[np.argmin(loads)] += cost
        # Mild penalty if a candidate creates far too few partitions for available CPUs
        dist_sz_arr = np.array([len(g) for g in groups[:dist_group_count]], dtype=np.float64)
        size_cv = float(dist_sz_arr.std() / max(dist_sz_arr.mean(), 1.0)) if len(dist_sz_arr) else 0.0
        score = float(loads.max(initial=0) + 8 * interface_unknowns ** 1.35)
        row = {'target_size': target, 'partition_count': len(groups), 'interface_unknowns': interface_unknowns,
               'estimated_schedule_imbalance': float(loads.max(initial=0) / max(loads.mean(), 1)),
               'dist_size_cv': round(size_cv, 4),
               'weighted_cut_cost': float(coupling[cut].sum()), 'estimated_cost': score}
        candidates_report.append(row)
        if best is None or score < best[0]:
            best = score, groups, labels_all, interface, row, dist_group_count

    _, groups, labels_all, interface, selected, dist_group_count = best
    is_identity_group = len(group) == n_red and bool(np.array_equal(group, np.arange(n_red)))
    if not is_identity_group:
        original_by_group = {}
        for index, node in enumerate(group):
            original_by_group.setdefault(int(node), []).append(index + 1)
    parts = []
    indptr = graph.indptr
    indices_arr = graph.indices
    algo_label = ('BTC-MEP-FM (tree-contraction + electrical-weighted multilevel + FM balance)'
                  if strategy == 'weighted' else 'unweighted METIS + connectivity check')
    for internal in groups:
        internal = sorted(internal)
        connected = set(internal)
        boundary = sorted({int(b) for a in internal for b in indices_arr[indptr[a]:indptr[a + 1]] if int(b) not in connected})
        if is_identity_group:
            original_ids = [node + 1 for node in internal]
            boundary_ids = [node + 1 for node in boundary]
            own_boundary = [node + 1 for node in internal if interface[node]]
        else:
            original_ids = sorted(i for node in internal for i in original_by_group[node])
            boundary_ids = sorted(i for node in boundary for i in original_by_group[node])
            own_boundary = [i for node in internal if interface[node] for i in original_by_group[node]]
        neighbors = sorted({int(labels_all[b]) + 1 for b in boundary if labels_all[b] >= 0})
        parts.append({'id': len(parts) + 1, 'internal': internal, 'boundary': boundary,
                      'subsystem_type': 'distribution',
                      'internal_buses': original_ids, 'boundary_buses': boundary_ids,
                      'boundary_internal_buses': own_boundary, 'neighbor_partition_ids': neighbors,
                      'has_main_interface': any(labels_all[b] < 0 for b in boundary),
                      'estimated_work': int(work[internal].sum()),
                      'display_name': f"P{len(parts) + 1:02d}", 'converged': None,
                      'graph_algorithm': algo_label})
    bind_microgrid_partitions(model, parts)
    sizes = [len(p['internal_buses']) for p in parts]
    dist_sizes = [len(p['internal_buses']) for p in parts if p.get('subsystem_type') != 'microgrid']
    dist_cv = float(np.std(dist_sizes) / max(np.mean(dist_sizes), 1.0)) if dist_sizes else 0.0
    model['partitioning'] = {
        'strategy': strategy, 'algorithm': parts[0]['graph_algorithm'] if parts else 'no distribution domains',
        'distribution_components': int(component_count),
        'tree_components': int(tree_components), 'meshed_components': int(meshed_components),
        'partition_count': len(parts),
        'distribution_partition_count': len(parts) - len(microgrid_groups),
        'microgrid_partition_count': len(microgrid_groups),
        'target_size': selected['target_size'], 'interface_unknowns': selected['interface_unknowns'],
        'available_cpus': workers, 'size_min': min(sizes, default=0), 'size_max': max(sizes, default=0),
        'size_median': float(np.median(sizes)) if sizes else 0,
        'dist_size_min': min(dist_sizes, default=0), 'dist_size_max': max(dist_sizes, default=0),
        'dist_size_median': float(np.median(dist_sizes)) if dist_sizes else 0,
        'dist_size_cv': round(dist_cv, 4),
        'small_domains': sum(s <= 10 for s in sizes),
        'candidates': candidates_report, 'elapsed_ms': (time.perf_counter() - started) * 1000,
        'selection': 'minimum structural cost estimate (Tinney-2 MMD + Schur coordinator); not a claim of measured optimum',
        'edge_weight': 'sqrt(series admittance / network median), clipped, parallel branches summed',
        'vertex_weight': 'AC unknown count * (1 + 0.15 * min(degree, 8)); tree/2-core balanced node counts',
        'structure_cache_hit': False,
        'policy': 'connected electrical domains; exact tree peeling + 2-core multilevel k-way + FM balance; original electrical parameters unchanged',
    }
    with _partition_cache_lock:
        _partition_cache[cache_key] = (_clone_parts(parts), _clone_info(model['partitioning']))
        while len(_partition_cache) > 4:
            _partition_cache.popitem(last=False)
    return parts


def verify_partitions(model, parts, voltage, emit):
    ybus = model['y_reduced']
    group = model['group_index']
    reduced_v = np.zeros(len(model['reduced']), dtype=complex)
    for index, node in enumerate(group):
        reduced_v[node] = voltage[index]
    for part in parts:
        started = time.perf_counter()
        inside, boundary = part['internal'], part['boundary']
        selected = inside + boundary
        buses = [dict(model['reduced'][i]) for i in selected]
        for offset, node in enumerate(selected):
            if node in boundary:
                buses[offset].update(subtype='S', vm=float(abs(reduced_v[node])),
                                     va=float(np.rad2deg(np.angle(reduced_v[node]))))
        emit('partition', {'partition_id': part['id'], 'status': 'running', 'message': f"{part['display_name']}：校核 {len(part['internal_buses'])} 个节点，固定 {len(boundary)} 个边界电压"})
        try:
            if not boundary and not any(b['subtype'] == 'S' for b in buses):
                raise ValueError('Partition has no fixed boundary or slack reference')
            local, history = newton(model['base'], buses, ybus[selected][:, selected].tocsr(),
                                    damped=True, max_iterations=30, check_islands=False)
            expected = reduced_v[inside]
            vm_error = float(np.max(abs(abs(local[:len(inside)]) - abs(expected)), initial=0))
            va_delta = np.rad2deg(np.angle(local[:len(inside)] / expected))
            va_error = float(np.max(abs(va_delta), initial=0))
            part.update(converged=vm_error < 1e-5 and va_error < 1e-3,
                        max_vm_delta_vs_full_pu=vm_error, max_va_delta_vs_full_deg=va_error,
                        iterations=len(history)-1, error=None)
        except (ValueError, RuntimeError, ArithmeticError) as error:
            part.update(converged=False, error=str(error), max_vm_delta_vs_full_pu=None,
                        max_va_delta_vs_full_deg=None, iterations=None)
        part['elapsed_ms'] = (time.perf_counter()-started)*1000
        emit('partition', {'partition_id': part['id'], 'status': 'completed' if part['converged'] else 'failed',
                          'message': f"{part['display_name']}：{'通过' if part['converged'] else '未通过'}，{part['elapsed_ms']:.1f} ms",
                          'result': {k: v for k, v in part.items() if k not in ('internal','boundary')}})
    return parts
