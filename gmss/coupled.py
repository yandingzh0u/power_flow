"""Parallel distribution-domain Newton with an exact AC Schur interface.

Every Newton step evaluates nodal mismatches, assembles the polar AC Jacobian,
eliminates distribution/microgrid interiors in parallel (Tinney-2 minimum-degree
ordering with growth-guarded pivoting), solves the pre-patterned Schur
coordinator, and back-substitutes locally. All hot kernels execute in native
Numba/OpenMP threads outside the Python GIL, with int32 structural templates,
island-aligned slack initialization, non-monotone L2-Armijo / Iwamoto damping,
and pivoted LU fallback so well-posed cases never fail due to partitioning.
"""
from __future__ import annotations

from collections import OrderedDict
import math
from operator import itemgetter
import os
import threading
import time

import numpy as np
# Prefer the bundled OpenMP runtime over an unrelated, older system TBB.
os.environ.setdefault('NUMBA_THREADING_LAYER', 'omp')
from numba import get_num_threads, get_thread_id, njit, prange, set_num_threads
from scipy.sparse import coo_matrix, csc_matrix, csr_matrix
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import splu, spsolve

from .partition import available_cpus, select_worker_count


_structure_cache = OrderedDict()
_structure_cache_lock = threading.Lock()
_thread_config_lock = threading.Lock()
_STRUCTURE_CACHE_BYTES = 256 * 1024 * 1024
_STRUCTURE_CACHE_ENTRIES = 6


def clear_structure_cache():
    """Drop structural templates only; used for uncached benchmarks/tests."""
    with _structure_cache_lock:
        _structure_cache.clear()


# clock_gettime is available on the supported Ubuntu platform. Keep the clock
# outside object mode, so timing does not serialize worker threads through GIL.
from numba.extending import intrinsic
from llvmlite import ir


@intrinsic
def _wall_time(typingctx):
    from numba import types
    signature = types.float64()
    def codegen(context, builder, sig, args):
        timespec = ir.LiteralStructType([ir.IntType(64), ir.IntType(64)])
        pointer = builder.alloca(timespec)
        function_type = ir.FunctionType(ir.IntType(32), [ir.IntType(32), timespec.as_pointer()])
        function = builder.module.globals.get('clock_gettime')
        if function is None:
            function = ir.Function(builder.module, function_type, name='clock_gettime')
        builder.call(function, [ir.Constant(ir.IntType(32), 1), pointer])
        stamp = builder.load(pointer)
        seconds = builder.sitofp(builder.extract_value(stamp, 0), ir.DoubleType())
        nanos = builder.sitofp(builder.extract_value(stamp, 1), ir.DoubleType())
        return builder.fadd(seconds, builder.fmul(nanos, ir.Constant(ir.DoubleType(), 1e-9)))
    return signature, codegen


@njit(cache=True, parallel=True)
def _spmv_mismatch(y_indptr, y_indices, y_re, y_im, vm, va, spec_p, spec_q,
                   ns, pq, v_re, v_im, cur_re, cur_im, residual):
    n = len(vm)
    for i in prange(n):
        v_re[i] = vm[i] * math.cos(va[i])
        v_im[i] = vm[i] * math.sin(va[i])
    mis_p = np.empty(n, dtype=np.float64)
    mis_q = np.empty(n, dtype=np.float64)
    for i in prange(n):
        cr = 0.0
        ci = 0.0
        for p in range(y_indptr[i], y_indptr[i + 1]):
            j = y_indices[p]
            yr = y_re[p]
            yi = y_im[p]
            vr = v_re[j]
            vi = v_im[j]
            cr += yr * vr - yi * vi
            ci += yr * vi + yi * vr
        cur_re[i] = cr
        cur_im[i] = ci
        vr = v_re[i]
        vi = v_im[i]
        mis_p[i] = (vr * cr + vi * ci) - spec_p[i]
        mis_q[i] = (vi * cr - vr * ci) - spec_q[i]
    n_ns = len(ns)
    n_pq = len(pq)
    for k in prange(n_ns):
        residual[k] = mis_p[ns[k]]
    for k in prange(n_pq):
        residual[n_ns + k] = mis_q[pq[k]]
    norm_inf = 0.0
    sum_sq = 0.0
    total = n_ns + n_pq
    for k in range(total):
        val = residual[k]
        aval = abs(val)
        if aval > norm_inf:
            norm_inf = aval
        sum_sq += val * val
    return norm_inf, 0.5 * sum_sq


@njit(cache=True, parallel=True)
def _scatter_step(step, interface, interface_step, interior_rows, interior_cols, local_step):
    for i in prange(len(interface)):
        step[interface[i]] = interface_step[i]
    for i in prange(len(interior_rows)):
        step[interior_rows[i]] = local_step[interior_cols[i]]


@njit(cache=True, parallel=True)
def _apply_pv_mask_to_jacobian(row, col, data, pv_v_mask):
    for k in prange(len(row)):
        r = row[k]
        if pv_v_mask[r]:
            data[k] = 1.0 if r == col[k] else 0.0


@njit(cache=True)
def _mask_pv_residual(residual, pv_v_mask):
    norm_inf = 0.0
    sum_sq = 0.0
    for k in range(len(residual)):
        if pv_v_mask[k]:
            residual[k] = 0.0
        else:
            val = residual[k]
            aval = abs(val)
            if aval > norm_inf:
                norm_inf = aval
            sum_sq += val * val
    return norm_inf, 0.5 * sum_sq


@njit(cache=True, parallel=True)
def _jacobian_data_numba(yrow, ycol, yre, yim, diag_mask, vre, vim, vm, cur_re, cur_im,
                         idx0, idx1, idx2, idx3, out):
    n0 = len(idx0)
    n1 = len(idx1)
    n2 = len(idx2)
    n3 = len(idx3)
    o1 = n0
    o2 = n0 + n1
    o3 = n0 + n1 + n2

    # Block 0: dP / dtheta
    for k in prange(n0):
        e = idx0[k]
        i = yrow[e]
        j = ycol[e]
        yr = yre[e]
        yi = yim[e]
        ai = vre[i]
        bi = vim[i]
        aj = vre[j]
        bj = vim[j]
        zr = yr * aj - yi * bj
        zi = yr * bj + yi * aj
        if diag_mask[e]:
            ur = cur_re[i] - zr
            ui = cur_im[i] - zi
            out[k] = ai * ui - bi * ur
        else:
            out[k] = bi * zr - ai * zi

    # Block 1: dP / dV
    for k in prange(n1):
        e = idx1[k]
        i = yrow[e]
        j = ycol[e]
        yr = yre[e]
        yi = yim[e]
        ai = vre[i]
        bi = vim[i]
        aj = vre[j]
        bj = vim[j]
        zr = yr * aj - yi * bj
        zi = yr * bj + yi * aj
        sr = ai * zr + bi * zi
        if diag_mask[e]:
            pi = ai * cur_re[i] + bi * cur_im[i]
            out[o1 + k] = (sr + pi) / vm[i]
        else:
            out[o1 + k] = sr / vm[j]

    # Block 2: dQ / dtheta
    for k in prange(n2):
        e = idx2[k]
        i = yrow[e]
        j = ycol[e]
        yr = yre[e]
        yi = yim[e]
        ai = vre[i]
        bi = vim[i]
        aj = vre[j]
        bj = vim[j]
        zr = yr * aj - yi * bj
        zi = yr * bj + yi * aj
        if diag_mask[e]:
            ur = cur_re[i] - zr
            ui = cur_im[i] - zi
            out[o2 + k] = ai * ur + bi * ui
        else:
            out[o2 + k] = -(ai * zr + bi * zi)

    # Block 3: dQ / dV
    for k in prange(n3):
        e = idx3[k]
        i = yrow[e]
        j = ycol[e]
        yr = yre[e]
        yi = yim[e]
        ai = vre[i]
        bi = vim[i]
        aj = vre[j]
        bj = vim[j]
        zr = yr * aj - yi * bj
        zi = yr * bj + yi * aj
        si = bi * zr - ai * zi
        if diag_mask[e]:
            qi = bi * cur_re[i] - ai * cur_im[i]
            out[o3 + k] = (si + qi) / vm[i]
        else:
            out[o3 + k] = si / vm[j]


@njit(cache=True, parallel=True)
def _prepare_domain_workspace(values, rhs, data, residual, gather_cells, gather_entries,
                              rhs_rows, initial_rhs):
    nv = len(values)
    for i in prange(nv):
        values[i] = 0.0
    nr = len(rhs)
    for i in prange(nr):
        rhs[i] = 0.0
    ng = len(gather_cells)
    for i in prange(ng):
        values[gather_cells[i]] = data[gather_entries[i]]
    ni = len(rhs_rows)
    for i in prange(ni):
        rhs[rhs_rows[i]] = -residual[initial_rhs[i]]


@njit(cache=True, parallel=True)
def _eliminate(values, rhs, blocks, pivots, lowers, uppers, updates, failed, worker_ids, durations, schedule, worker_offsets):
    n_workers = len(worker_offsets) - 1
    for wid in prange(n_workers):
        tid = get_thread_id()
        for task in range(worker_offsets[wid], worker_offsets[wid + 1]):
            part = schedule[task]
            worker_ids[part] = tid
            started = _wall_time()
            for k in range(blocks[part], blocks[part + 1]):
                diagonal = pivots[k, 0]
                row = pivots[k, 1]
                ls = pivots[k, 2]
                le = pivots[k, 3]
                us = pivots[k, 4]
                ue = pivots[k, 5]
                target = pivots[k, 6]
                d = values[diagonal]
                if not np.isfinite(d) or abs(d) < 1e-12:
                    failed[part] = 1
                    break
                inv_d = 1.0 / d
                rhs_row = rhs[row]
                bad = False
                for l in range(ls, le):
                    cell = lowers[l, 0]
                    other = lowers[l, 1]
                    factor = values[cell] * inv_d
                    # Relative multiplier growth guard: routes near-cancelled pivots
                    # (e.g., negative-X star points or high-R compensation) to pivoted LU.
                    if not np.isfinite(factor) or abs(factor) > 1e6:
                        bad = True
                        break
                    rhs[other] -= factor * rhs_row
                    for u in range(us, ue):
                        values[updates[target]] -= factor * values[uppers[u, 0]]
                        target += 1
                if bad:
                    failed[part] = 1
                    break
            durations[part] = (_wall_time() - started) * 1000.0


@njit(cache=True, parallel=True)
def _back_substitute(values, rhs, blocks, pivots, uppers, solution, failed, schedule, worker_offsets):
    n_workers = len(worker_offsets) - 1
    for wid in prange(n_workers):
        for task in range(worker_offsets[wid], worker_offsets[wid + 1]):
            part = schedule[task]
            if failed[part]:
                continue
            for k in range(blocks[part + 1] - 1, blocks[part] - 1, -1):
                diagonal = pivots[k, 0]
                row = pivots[k, 1]
                us = pivots[k, 4]
                ue = pivots[k, 5]
                value = rhs[row]
                for u in range(us, ue):
                    value -= values[uppers[u, 0]] * solution[uppers[u, 1]]
                solution[row] = value / values[diagonal]


@njit(cache=True)
def _assemble_schur_system(schur_data, data, domain_values, domain_rhs,
                           central_src, central_dst, schur_src, schur_dst,
                           rhs_out, residual, iface, iface_rhs, iface_rhs_rows):
    for i in range(len(schur_data)):
        schur_data[i] = 0.0
    for i in range(len(central_src)):
        schur_data[central_dst[i]] += data[central_src[i]]
    for i in range(len(schur_src)):
        schur_data[schur_dst[i]] += domain_values[schur_src[i]]
    for i in range(len(iface)):
        rhs_out[i] = -residual[iface[i]]
    for i in range(len(iface_rhs)):
        rhs_out[iface_rhs[i]] += domain_rhs[iface_rhs_rows[i]]


@njit(cache=True, parallel=True)
def _linear_residual_csr(j_indptr, j_col, j_data_idx, data, step, residual, err_out):
    n = len(residual)
    for i in prange(n):
        acc = residual[i]
        for p in range(j_indptr[i], j_indptr[i + 1]):
            acc += data[j_data_idx[p]] * step[j_col[p]]
        err_out[i] = acc
    norm = 0.0
    for i in range(n):
        a = abs(err_out[i])
        if a > norm:
            norm = a
    return norm


@njit(cache=True)
def _symbolic_mmd_dense(rows, cols, size, interior):
    """Tinney-2 minimum-degree symbolic fill for domains up to 512 unknowns."""
    pattern = np.zeros((size, size), dtype=np.bool_)
    for i in range(size):
        pattern[i, i] = True
    for idx in range(len(rows)):
        r = rows[idx]
        c = cols[idx]
        pattern[r, c] = True
        pattern[c, r] = True

    # Tinney-2 minimum degree ordering among interior variables 0..interior-1
    active = np.ones(size, dtype=np.bool_)
    deg = np.zeros(interior, dtype=np.int32)
    for i in range(interior):
        d = 0
        for j in range(size):
            if j != i and pattern[i, j]:
                d += 1
        deg[i] = d

    perm = np.empty(size, dtype=np.int32)
    for i in range(interior, size):
        perm[i] = i
    elim_adj_buf = np.empty(size, dtype=np.int32)
    for step_idx in range(interior):
        best = -1
        best_d = size + 1
        for i in range(interior):
            if active[i] and deg[i] < best_d:
                best_d = deg[i]
                best = i
                if best_d <= 1:
                    break
        perm[step_idx] = best
        active[best] = False
        cnt = 0
        for j in range(size):
            if active[j] and pattern[best, j]:
                elim_adj_buf[cnt] = j
                cnt += 1
        for a in range(cnt):
            u = elim_adj_buf[a]
            if u < interior:
                deg[u] -= 1
            for b in range(a + 1, cnt):
                v = elim_adj_buf[b]
                if not pattern[u, v]:
                    pattern[u, v] = True
                    pattern[v, u] = True
                    if u < interior:
                        deg[u] += 1
                    if v < interior:
                        deg[v] += 1

    # Inverse permutation: old -> new (ordered interior 0..interior-1, boundary unchanged)
    inv = np.empty(size, dtype=np.int32)
    for new_i in range(size):
        inv[perm[new_i]] = new_i

    # Permute filled pattern into elimination order and assign cell slots
    slots = np.full((size, size), -1, dtype=np.int32)
    cell = 0
    boundary_count = 0
    for i in range(size):
        oi = perm[i]
        for j in range(size):
            if pattern[oi, perm[j]]:
                slots[i, j] = cell
                cell += 1
                if i >= interior and j >= interior:
                    boundary_count += 1

    counts = np.zeros(interior, dtype=np.int32)
    for k in range(interior):
        c = 0
        for j in range(k + 1, size):
            if slots[k, j] >= 0:
                c += 1
        counts[k] = c

    total_lu = 0
    total_upd = 0
    for k in range(interior):
        c = counts[k]
        total_lu += c
        total_upd += c * c

    pivots = np.empty((interior, 7), dtype=np.int32)
    lower = np.empty((total_lu, 2), dtype=np.int32)
    upper = np.empty((total_lu, 2), dtype=np.int32)
    updates = np.empty(total_upd, dtype=np.int32)
    boundary_cells = np.empty((boundary_count, 3), dtype=np.int32)

    offset = 0
    upd_off = 0
    adj = np.empty(size, dtype=np.int32)
    for k in range(interior):
        cnt = 0
        for j in range(k + 1, size):
            if slots[k, j] >= 0:
                adj[cnt] = j
                cnt += 1
        end = offset + cnt
        pivots[k, 0] = slots[k, k]
        pivots[k, 1] = k
        pivots[k, 2] = offset
        pivots[k, 3] = end
        pivots[k, 4] = offset
        pivots[k, 5] = end
        pivots[k, 6] = upd_off
        for a in range(cnt):
            n = adj[a]
            lower[offset, 0] = slots[n, k]
            lower[offset, 1] = n
            upper[offset, 0] = slots[k, n]
            upper[offset, 1] = n
            offset += 1
            for b in range(cnt):
                updates[upd_off] = slots[n, adj[b]]
                upd_off += 1

    bc = 0
    for i in range(interior, size):
        for j in range(interior, size):
            s = slots[i, j]
            if s >= 0:
                boundary_cells[bc, 0] = s
                boundary_cells[bc, 1] = i - interior
                boundary_cells[bc, 2] = j - interior
                bc += 1

    entry_cells = np.empty(len(rows), dtype=np.int32)
    for idx in range(len(rows)):
        entry_cells[idx] = slots[inv[rows[idx]], inv[cols[idx]]]
    return perm, entry_cells, cell, pivots, lower, upper, updates, boundary_cells


@njit(cache=True)
def _symbolic_mmd_sparse(rows, cols, size, interior):
    """Native Numba sparse Tinney-2 minimum-degree symbolic fill for large domains (>512).

    Replaces Python dict/set symbolic fill so large/meshed domains avoid any
    quadratic dense allocation AND any Python overhead.
    """
    # Build initial symmetric undirected adjacency in an arena pool
    init_cap = max(len(rows) * 4 + size * 8, 1024)
    pool = np.empty(init_cap, dtype=np.int32)
    pool_used = 0
    starts = np.empty(size, dtype=np.int32)
    lengths = np.zeros(size, dtype=np.int32)
    caps = np.empty(size, dtype=np.int32)

    # First pass: count raw incident entries per vertex
    raw_deg = np.zeros(size, dtype=np.int32)
    for idx in range(len(rows)):
        r = rows[idx]
        c = cols[idx]
        if r != c:
            raw_deg[r] += 1
            raw_deg[c] += 1
    for i in range(size):
        cap = max(8, raw_deg[i] * 2)
        if pool_used + cap > len(pool):
            new_pool = np.empty(max(len(pool) * 2, pool_used + cap + 1024), dtype=np.int32)
            new_pool[:pool_used] = pool[:pool_used]
            pool = new_pool
        starts[i] = pool_used
        caps[i] = cap
        pool_used += cap

    # Insert deduplicated undirected edges
    mark = np.zeros(size, dtype=np.int32)
    mark_stamp = 0
    for idx in range(len(rows)):
        r = rows[idx]
        c = cols[idx]
        if r == c:
            continue
        # Add c to r if absent
        sr = starts[r]
        lr = lengths[r]
        found = False
        for t in range(lr):
            if pool[sr + t] == c:
                found = True
                break
        if not found:
            if lr == caps[r]:
                nc = caps[r] * 2
                if pool_used + nc > len(pool):
                    new_pool = np.empty(max(len(pool) * 2, pool_used + nc + 1024), dtype=np.int32)
                    new_pool[:pool_used] = pool[:pool_used]
                    pool = new_pool
                pool[pool_used:pool_used + lr] = pool[sr:sr + lr]
                starts[r] = pool_used
                caps[r] = nc
                pool_used += nc
                sr = starts[r]
            pool[sr + lr] = c
            lengths[r] = lr + 1
            # Add r to c
            sc = starts[c]
            lc = lengths[c]
            if lc == caps[c]:
                nc = caps[c] * 2
                if pool_used + nc > len(pool):
                    new_pool = np.empty(max(len(pool) * 2, pool_used + nc + 1024), dtype=np.int32)
                    new_pool[:pool_used] = pool[:pool_used]
                    pool = new_pool
                pool[pool_used:pool_used + lc] = pool[sc:sc + lc]
                starts[c] = pool_used
                caps[c] = nc
                pool_used += nc
                sc = starts[c]
            pool[sc + lc] = r
            lengths[c] = lc + 1

    # Degree buckets for O(1) Tinney-2 minimum-degree selection
    max_bkt = size + 1
    bhead = np.full(max_bkt, -1, dtype=np.int32)
    bprev = np.full(interior, -1, dtype=np.int32)
    bnext = np.full(interior, -1, dtype=np.int32)
    cur_deg = np.empty(interior, dtype=np.int32)
    min_deg = size
    for i in range(interior):
        d = lengths[i]
        cur_deg[i] = d
        if d < min_deg:
            min_deg = d
        h = bhead[d]
        bnext[i] = h
        bprev[i] = -1
        if h >= 0:
            bprev[h] = i
        bhead[d] = i

    active = np.ones(size, dtype=np.bool_)
    perm = np.empty(size, dtype=np.int32)
    for i in range(interior, size):
        perm[i] = i
    # Store each elimination step's neighbor list in a flat buffer
    step_ptr = np.empty(interior + 1, dtype=np.int32)
    step_ptr[0] = 0
    step_nb = np.empty(max(len(rows) * 2, 1024), dtype=np.int32)
    step_used = 0
    adj = np.empty(size, dtype=np.int32)

    for step_idx in range(interior):
        while min_deg < max_bkt and bhead[min_deg] < 0:
            min_deg += 1
        best = bhead[min_deg]
        # Remove best from bucket min_deg
        nxt = bnext[best]
        bhead[min_deg] = nxt
        if nxt >= 0:
            bprev[nxt] = -1
        active[best] = False
        perm[step_idx] = best

        # Gather active neighbors of best
        sb = starts[best]
        lb = lengths[best]
        cnt = 0
        for t in range(lb):
            nb = pool[sb + t]
            if active[nb]:
                adj[cnt] = nb
                cnt += 1

        if step_used + cnt > len(step_nb):
            new_sn = np.empty(max(len(step_nb) * 2, step_used + cnt + 1024), dtype=np.int32)
            new_sn[:step_used] = step_nb[:step_used]
            step_nb = new_sn
        for a in range(cnt):
            step_nb[step_used + a] = adj[a]
        step_used += cnt
        step_ptr[step_idx + 1] = step_used

        # Form clique among adj[0..cnt-1] and update degrees in bucket structure
        for a in range(cnt):
            u = adj[a]
            su = starts[u]
            lu = lengths[u]
            mark_stamp += 1
            # Compact out inactive entries from u's list and mark existing active neighbors
            w = 0
            for t in range(lu):
                v = pool[su + t]
                if active[v]:
                    pool[su + w] = v
                    mark[v] = mark_stamp
                    w += 1
            mark[u] = mark_stamp
            # Append missing clique neighbors
            for b in range(cnt):
                v = adj[b]
                if mark[v] != mark_stamp:
                    mark[v] = mark_stamp
                    if w == caps[u]:
                        nc = max(caps[u] * 2, w + cnt)
                        if pool_used + nc > len(pool):
                            new_pool = np.empty(max(len(pool) * 2, pool_used + nc + 1024), dtype=np.int32)
                            new_pool[:pool_used] = pool[:pool_used]
                            pool = new_pool
                        pool[pool_used:pool_used + w] = pool[su:su + w]
                        starts[u] = pool_used
                        caps[u] = nc
                        pool_used += nc
                        su = starts[u]
                    pool[su + w] = v
                    w += 1
            lengths[u] = w
            if u < interior:
                old_d = cur_deg[u]
                if w != old_d:
                    # Remove u from bucket old_d
                    pu = bprev[u]
                    nu = bnext[u]
                    if pu >= 0:
                        bnext[pu] = nu
                    else:
                        bhead[old_d] = nu
                    if nu >= 0:
                        bprev[nu] = pu
                    # Insert u into bucket w
                    h = bhead[w]
                    bnext[u] = h
                    bprev[u] = -1
                    if h >= 0:
                        bprev[h] = u
                    bhead[w] = u
                    cur_deg[u] = w
                    if w < min_deg:
                        min_deg = w

    # Inverse permutation: old -> new elimination index
    inv = np.empty(size, dtype=np.int32)
    for new_i in range(size):
        inv[perm[new_i]] = new_i

    # Remap step_nb to new indices and sort each step's neighbors ascending
    for k in range(interior):
        s0 = step_ptr[k]
        s1 = step_ptr[k + 1]
        for t in range(s0, s1):
            step_nb[t] = inv[step_nb[t]]
        # Insertion sort (cnt is small, typically 1..30)
        for t in range(s0 + 1, s1):
            key = step_nb[t]
            j = t - 1
            while j >= s0 and step_nb[j] > key:
                step_nb[j + 1] = step_nb[j]
                j -= 1
            step_nb[j + 1] = key

    # Collect all filled matrix positions (row, col) as packed int64 keys
    # Sources: diagonal (size), original entries (len(rows)), lower+upper+updates from each pivot
    total_lu = step_used
    total_upd = 0
    for k in range(interior):
        c = step_ptr[k + 1] - step_ptr[k]
        total_upd += c * c
    raw_count = size + len(rows) + 2 * total_lu + total_upd
    keys = np.empty(raw_count, dtype=np.int64)
    pos = 0
    stride = np.int64(size)
    for i in range(size):
        keys[pos] = np.int64(i) * stride + np.int64(i)
        pos += 1
    for idx in range(len(rows)):
        keys[pos] = np.int64(inv[rows[idx]]) * stride + np.int64(inv[cols[idx]])
        pos += 1
    for k in range(interior):
        s0 = step_ptr[k]
        s1 = step_ptr[k + 1]
        kk = np.int64(k)
        for a in range(s0, s1):
            na = np.int64(step_nb[a])
            keys[pos] = na * stride + kk
            pos += 1
            keys[pos] = kk * stride + na
            pos += 1
            for b in range(s0, s1):
                keys[pos] = na * stride + np.int64(step_nb[b])
                pos += 1

    keys.sort()
    # Deduplicate sorted keys into unique cells
    u_count = 0
    if raw_count > 0:
        u_count = 1
        for i in range(1, raw_count):
            if keys[i] != keys[u_count - 1]:
                keys[u_count] = keys[i]
                u_count += 1
    uniq = keys[:u_count]

    # Build row pointers into uniq for O(log deg) lookup
    row_ptr = np.zeros(size + 1, dtype=np.int32)
    col_arr = np.empty(u_count, dtype=np.int32)
    boundary_count = 0
    for cell in range(u_count):
        val = uniq[cell]
        r = np.int32(val // stride)
        c = np.int32(val - np.int64(r) * stride)
        row_ptr[r + 1] += 1
        col_arr[cell] = c
        if r >= interior and c >= interior:
            boundary_count += 1
    for r in range(size):
        row_ptr[r + 1] += row_ptr[r]

    # Binary search helper inline via small loop
    pivots = np.empty((interior, 7), dtype=np.int32)
    lower = np.empty((total_lu, 2), dtype=np.int32)
    upper = np.empty((total_lu, 2), dtype=np.int32)
    updates = np.empty(total_upd, dtype=np.int32)
    boundary_cells = np.empty((boundary_count, 3), dtype=np.int32)

    offset = 0
    upd_off = 0
    for k in range(interior):
        # Find (k, k)
        lo_i = row_ptr[k]
        hi_i = row_ptr[k + 1] - 1
        while lo_i <= hi_i:
            mid = (lo_i + hi_i) >> 1
            mc = col_arr[mid]
            if mc < k:
                lo_i = mid + 1
            elif mc > k:
                hi_i = mid - 1
            else:
                diag_cell = mid
                break
        s0 = step_ptr[k]
        s1 = step_ptr[k + 1]
        end = offset + (s1 - s0)
        pivots[k, 0] = diag_cell
        pivots[k, 1] = k
        pivots[k, 2] = offset
        pivots[k, 3] = end
        pivots[k, 4] = offset
        pivots[k, 5] = end
        pivots[k, 6] = upd_off
        for a in range(s0, s1):
            na = step_nb[a]
            # Find (na, k)
            lo_i = row_ptr[na]
            hi_i = row_ptr[na + 1] - 1
            while lo_i <= hi_i:
                mid = (lo_i + hi_i) >> 1
                mc = col_arr[mid]
                if mc < k:
                    lo_i = mid + 1
                elif mc > k:
                    hi_i = mid - 1
                else:
                    lc = mid
                    break
            # Find (k, na)
            lo_i = row_ptr[k]
            hi_i = row_ptr[k + 1] - 1
            while lo_i <= hi_i:
                mid = (lo_i + hi_i) >> 1
                mc = col_arr[mid]
                if mc < na:
                    lo_i = mid + 1
                elif mc > na:
                    hi_i = mid - 1
                else:
                    uc = mid
                    break
            lower[offset, 0] = lc
            lower[offset, 1] = na
            upper[offset, 0] = uc
            upper[offset, 1] = na
            offset += 1
            for b in range(s0, s1):
                nb = step_nb[b]
                lo_i = row_ptr[na]
                hi_i = row_ptr[na + 1] - 1
                while lo_i <= hi_i:
                    mid = (lo_i + hi_i) >> 1
                    mc = col_arr[mid]
                    if mc < nb:
                        lo_i = mid + 1
                    elif mc > nb:
                        hi_i = mid - 1
                    else:
                        tc = mid
                        break
                updates[upd_off] = tc
                upd_off += 1

    bc = 0
    for r in range(interior, size):
        for cell in range(row_ptr[r], row_ptr[r + 1]):
            c = col_arr[cell]
            if c >= interior:
                boundary_cells[bc, 0] = cell
                boundary_cells[bc, 1] = r - interior
                boundary_cells[bc, 2] = c - interior
                bc += 1

    entry_cells = np.empty(len(rows), dtype=np.int32)
    for idx in range(len(rows)):
        r = inv[rows[idx]]
        c = inv[cols[idx]]
        lo_i = row_ptr[r]
        hi_i = row_ptr[r + 1] - 1
        while lo_i <= hi_i:
            mid = (lo_i + hi_i) >> 1
            mc = col_arr[mid]
            if mc < c:
                lo_i = mid + 1
            elif mc > c:
                hi_i = mid - 1
            else:
                entry_cells[idx] = mid
                break

    return perm, entry_cells, u_count, pivots, lower, upper, updates, boundary_cells


def _symbolic(rows, cols, size, interior):
    """Native Tinney-2 minimum-degree symbolic fill for all domain sizes."""
    rr = np.asarray(rows, dtype=np.int32)
    cc = np.asarray(cols, dtype=np.int32)
    if size <= 512:
        return _symbolic_mmd_dense(rr, cc, size, interior)
    return _symbolic_mmd_sparse(rr, cc, size, interior)


class _LazyDomainsView:
    """Compact on-demand view of per-domain metadata (saves ~31 MB in cache)."""
    def __init__(self, plan):
        self._plan = plan

    def __len__(self):
        return int(len(self._plan.domain_interior_counts))

    def __getitem__(self, part):
        p = self._plan
        if part < 0:
            part += len(self)
        e0, e1 = int(p.domain_entry_offsets[part]), int(p.domain_entry_offsets[part + 1])
        entries = p.domain_entries[e0:e1]
        id0, id1 = int(p.domain_id_offsets[part]), int(p.domain_id_offsets[part + 1])
        local_ids = p.domain_local_ids[id0:id1]
        count = int(p.domain_interior_counts[part])
        vo = int(p.domain_val_offsets[part])
        ro = int(p.domain_row_offsets[part])
        bc0, bc1 = int(p.domain_bcell_offsets[part]), int(p.domain_bcell_offsets[part + 1])
        bcells = p.domain_bcells[bc0:bc1]
        # Map global row/col to local indices 0..len(local_ids)-1 on demand
        loc = {int(g): i for i, g in enumerate(local_ids)}
        rr = np.fromiter((loc[int(r)] for r in p.row[entries]), dtype=np.int32, count=len(entries))
        cc = np.fromiter((loc[int(c)] for c in p.col[entries]), dtype=np.int32, count=len(entries))
        return (entries, rr, cc, count, local_ids, vo, ro, bcells)


class DomainPlan:
    """Compact int32 structural assembly plan plus private, per-solve numeric workspace."""
    def __init__(self, buses, ybus, parts):
        started = time.perf_counter()
        n = len(buses)
        self.pq = np.flatnonzero([b['subtype'] == ' ' for b in buses]).astype(np.int32)
        self.ns = np.flatnonzero([b['subtype'] != 'S' for b in buses]).astype(np.int32)
        theta = np.full(n, -1, dtype=np.int32)
        magnitude = theta.copy()
        theta[self.ns] = np.arange(len(self.ns), dtype=np.int32)
        magnitude[self.pq] = len(self.ns) + np.arange(len(self.pq), dtype=np.int32)
        self.unknowns = int(len(self.ns) + len(self.pq))

        ycsr = ybus.tocsr()
        self.y_indptr = np.asarray(ycsr.indptr, dtype=np.int32)
        self.y_indices = np.asarray(ycsr.indices, dtype=np.int32)
        coo = ycsr.tocoo()
        self.yrow = np.asarray(coo.row, dtype=np.int32)
        self.ycol = np.asarray(coo.col, dtype=np.int32)
        self.ydata = np.asarray(coo.data, dtype=np.complex128)
        self.yre = np.ascontiguousarray(self.ydata.real, dtype=np.float64)
        self.yim = np.ascontiguousarray(self.ydata.imag, dtype=np.float64)
        self.diagonal = (self.yrow == self.ycol)

        row_parts, col_parts, yidx_parts = [], [], []
        self.masks = []
        for a, b in ((theta, theta), (theta, magnitude), (magnitude, theta), (magnitude, magnitude)):
            mask = (a[self.yrow] >= 0) & (b[self.ycol] >= 0)
            self.masks.append(mask)
            idx = np.flatnonzero(mask).astype(np.int32)
            yidx_parts.append(idx)
            row_parts.append(a[self.yrow[idx]])
            col_parts.append(b[self.ycol[idx]])
        self.yidx0, self.yidx1, self.yidx2, self.yidx3 = yidx_parts
        self.row = np.concatenate(row_parts).astype(np.int32)
        self.col = np.concatenate(col_parts).astype(np.int32)

        # Precompute CSR row-order of the global Jacobian for fast parallel residual check
        j_order = np.argsort(self.row, kind='stable').astype(np.int32)
        self.j_indptr = np.zeros(self.unknowns + 1, dtype=np.int32)
        np.add.at(self.j_indptr, self.row + 1, 1)
        np.cumsum(self.j_indptr, out=self.j_indptr)
        self.j_col = self.col[j_order]
        self.j_data_idx = j_order

        labels = np.full(n, -1, dtype=np.int32)
        for i, part in enumerate(parts):
            labels[part['internal']] = i
        # BOTH endpoints of every inter-domain edge become coordinator buses.
        boundary = labels < 0
        cut = labels[self.yrow] != labels[self.ycol]
        boundary[self.yrow[cut]] = True
        boundary[self.ycol[cut]] = True
        unknown_bus = np.r_[self.ns, self.pq]
        self.interface = np.flatnonzero(boundary[unknown_bus]).astype(np.int32)
        self.interface_buses = np.flatnonzero(boundary).astype(np.int32)
        self.interface_theta_mask = boundary[self.ns]
        self.interface_magnitude_mask = boundary[self.pq]
        central = np.full(self.unknowns, -1, dtype=np.int32)
        central[self.interface] = np.arange(len(self.interface), dtype=np.int32)
        owner = labels[unknown_bus].copy()
        owner[boundary[unknown_bus]] = -1
        self.central_entries = np.flatnonzero((owner[self.row] < 0) & (owner[self.col] < 0)).astype(np.int32)
        self.central_rows = central[self.row[self.central_entries]]
        self.central_cols = central[self.col[self.central_entries]]
        entry_owner = np.maximum(owner[self.row], owner[self.col])
        if np.any((owner[self.row] >= 0) & (owner[self.col] >= 0) & (owner[self.row] != owner[self.col])):
            raise ValueError('A cross-partition edge was not promoted to the interface')

        indices = np.argsort(entry_owner, kind='stable').astype(np.int32)
        sorted_owners = entry_owner[indices]
        offsets = np.searchsorted(sorted_owners, np.arange(len(parts) + 1))

        # Group interior unknowns per domain (no global RCM needed; each domain runs Tinney-2 MMD!)
        interior_unknowns = np.flatnonzero(owner >= 0).astype(np.int32)
        interior_order = interior_unknowns[np.argsort(owner[interior_unknowns], kind='stable')]
        inside_offsets = np.searchsorted(owner[interior_order], np.arange(len(parts) + 1))

        self.domain_part_ids = []
        domain_costs = []
        self.symbolic_cache_hits = 0
        symbolic_cache = {}
        values_count = rows_count = lower_count = upper_count = update_count = 0
        locator = np.empty(self.unknowns, dtype=np.int32)
        vp, lo, up, ud = [], [], [], []
        blocks = [0]
        gather_entries, gather_cells, initial_rhs, rhs_rows = [], [], [], []
        schur_cells, schur_rows, schur_cols = [], [], []
        interface_rhs, interface_rhs_rows = [], []
        boundary_solution_rows, boundary_solution_cols = [], []
        interior_solution_rows, interior_solution_cols = [], []

        dom_entries_list, dom_entry_offs = [], [0]
        dom_ids_list, dom_id_offs = [], [0]
        dom_counts, dom_val_offs, dom_row_offs = [], [], []
        dom_bcells_list, dom_bcell_offs = [], [0]

        for part_id, part in enumerate(parts):
            entries = indices[offsets[part_id]:offsets[part_id + 1]]
            inside = interior_order[inside_offsets[part_id]:inside_offsets[part_id + 1]]
            if not len(inside):
                continue
            neighbors = np.unique(np.concatenate((self.row[entries], self.col[entries])))
            neighbors = neighbors[central[neighbors] >= 0]
            raw_local_ids = np.concatenate((inside, neighbors)).astype(np.int32)
            locator[raw_local_ids] = np.arange(len(raw_local_ids), dtype=np.int32)
            rr = locator[self.row[entries]]
            cc = locator[self.col[entries]]
            count = len(inside)
            key = (count, len(raw_local_ids), rr.tobytes(), cc.tobytes())
            if key not in symbolic_cache:
                symbolic_cache[key] = _symbolic(rr, cc, len(raw_local_ids), count)
            else:
                self.symbolic_cache_hits += 1
            perm, cells, value_count, pivots, lower, upper, updates, boundary_cells = symbolic_cache[key]
            # Reorder local_ids into Tinney-2 elimination order!
            local_ids = raw_local_ids[perm]

            gather_entries.append(entries)
            gather_cells.append(cells + values_count)
            p = pivots.copy()
            p[:, 0] += values_count
            p[:, 1] += rows_count
            p[:, 2:4] += lower_count
            p[:, 4:6] += upper_count
            p[:, 6] += update_count
            vp.append(p)
            l, u = lower.copy(), upper.copy()
            l[:, 0] += values_count; l[:, 1] += rows_count
            u[:, 0] += values_count; u[:, 1] += rows_count
            lo.append(l); up.append(u); ud.append(updates + values_count)
            lower_count += len(l); upper_count += len(u); update_count += len(updates)
            blocks.append(blocks[-1] + count)
            initial_rhs.append(local_ids[:count]); rhs_rows.append(rows_count + np.arange(count, dtype=np.int32))
            ci = central[local_ids[count:]]
            boundary_cells = np.asarray(boundary_cells, dtype=np.int32).reshape(-1, 3)
            schur_cells.append(boundary_cells[:, 0] + values_count)
            schur_rows.append(ci[boundary_cells[:, 1]]); schur_cols.append(ci[boundary_cells[:, 2]])
            interface_rhs.append(ci); interface_rhs_rows.append(rows_count + np.arange(count, len(local_ids), dtype=np.int32))
            boundary_solution_rows.append(rows_count + np.arange(count, len(local_ids), dtype=np.int32))
            boundary_solution_cols.append(ci)
            interior_solution_rows.append(local_ids[:count]); interior_solution_cols.append(rows_count + np.arange(count, dtype=np.int32))

            dom_entries_list.append(entries)
            dom_entry_offs.append(dom_entry_offs[-1] + len(entries))
            dom_ids_list.append(local_ids)
            dom_id_offs.append(dom_id_offs[-1] + len(local_ids))
            dom_counts.append(count)
            dom_val_offs.append(values_count)
            dom_row_offs.append(rows_count)
            dom_bcells_list.append(boundary_cells)
            dom_bcell_offs.append(dom_bcell_offs[-1] + len(boundary_cells))

            self.domain_part_ids.append(part.get('id', part_id + 1))
            domain_costs.append(len(updates) + len(lower) + len(upper) + 2 * count + 24)
            values_count += int(value_count); rows_count += len(local_ids)

        def i32(x): return np.asarray(x, dtype=np.int32)
        self.pivots = np.concatenate(vp) if vp else np.empty((0, 7), dtype=np.int32)
        self.lowers = np.concatenate(lo) if lo else np.empty((0, 2), dtype=np.int32)
        self.uppers = np.concatenate(up) if up else np.empty((0, 2), dtype=np.int32)
        self.updates = np.concatenate(ud) if ud else i32([])
        self.blocks = i32(blocks)
        for name in ('gather_entries', 'gather_cells', 'initial_rhs', 'rhs_rows', 'schur_cells', 'schur_rows', 'schur_cols',
                     'interface_rhs', 'interface_rhs_rows', 'boundary_solution_rows', 'boundary_solution_cols',
                     'interior_solution_rows', 'interior_solution_cols'):
            source = locals()[name]
            setattr(self, name, np.concatenate(source).astype(np.int32) if source else i32([]))

        self.domain_entries = np.concatenate(dom_entries_list).astype(np.int32) if dom_entries_list else i32([])
        self.domain_entry_offsets = i32(dom_entry_offs)
        self.domain_local_ids = np.concatenate(dom_ids_list).astype(np.int32) if dom_ids_list else i32([])
        self.domain_id_offsets = i32(dom_id_offs)
        self.domain_interior_counts = i32(dom_counts)
        self.domain_val_offsets = i32(dom_val_offs)
        self.domain_row_offsets = i32(dom_row_offs)
        self.domain_bcells = np.concatenate(dom_bcells_list).astype(np.int32) if dom_bcells_list else np.empty((0, 3), dtype=np.int32)
        self.domain_bcell_offsets = i32(dom_bcell_offs)

        # Precompute fixed CSC sparsity pattern for the Schur coordinator!
        size = len(self.interface)
        if size > 0:
            all_r = np.r_[self.central_rows, self.schur_rows]
            all_c = np.r_[self.central_cols, self.schur_cols]
            # Sort by (col, row) to build canonical CSC with unique entries
            keys = all_c.astype(np.int64) * np.int64(size) + all_r.astype(np.int64)
            order = np.argsort(keys, kind='mergesort')
            skeys = keys[order]
            is_new = np.empty(len(skeys), dtype=np.bool_)
            if len(skeys):
                is_new[0] = True
                is_new[1:] = skeys[1:] != skeys[:-1]
            dst_sorted = np.cumsum(is_new, dtype=np.int32) - 1
            dst_all = np.empty(len(skeys), dtype=np.int32)
            dst_all[order] = dst_sorted
            uniq_keys = skeys[is_new]
            uniq_cols = (uniq_keys // np.int64(size)).astype(np.int32)
            uniq_rows = (uniq_keys - uniq_cols.astype(np.int64) * np.int64(size)).astype(np.int32)
            indptr = np.zeros(size + 1, dtype=np.int32)
            np.add.at(indptr, uniq_cols + 1, 1)
            np.cumsum(indptr, out=indptr)
            self.schur_csc_indptr = indptr
            self.schur_csc_indices = uniq_rows
            self.schur_csc_nnz = int(len(uniq_rows))
            nc = len(self.central_entries)
            self.central_to_csc = dst_all[:nc]
            self.schur_to_csc = dst_all[nc:]
        else:
            self.schur_csc_indptr = np.zeros(1, dtype=np.int32)
            self.schur_csc_indices = i32([])
            self.schur_csc_nnz = 0
            self.central_to_csc = i32([])
            self.schur_to_csc = i32([])

        self.values = np.zeros(values_count, dtype=np.float64)
        self.rhs = np.zeros(rows_count, dtype=np.float64)
        self.local_step = np.zeros(rows_count, dtype=np.float64)
        self.step_buf = np.empty(self.unknowns, dtype=np.float64)
        self.jac_buf = np.empty(len(self.row), dtype=np.float64)
        self.schur_data = np.zeros(self.schur_csc_nnz, dtype=np.float64)
        self.schur_csc = csc_matrix((self.schur_data, self.schur_csc_indices, self.schur_csc_indptr),
                                    shape=(size, size)) if size else None
        self.coord_rhs = np.zeros(size, dtype=np.float64)
        self.lin_err_buf = np.empty(self.unknowns, dtype=np.float64)
        self.domain_costs = np.array(domain_costs, dtype=np.int64)
        self.schedule = np.arange(len(self.domain_interior_counts), dtype=np.int32)
        self.worker_offsets = np.arange(len(self.domain_interior_counts) + 1, dtype=np.int32)
        self.setup_ms = (time.perf_counter() - started) * 1000.0

    @property
    def domains(self):
        return _LazyDomainsView(self)

    def schedule_workers(self, workers):
        n_dom = len(self.domain_interior_counts)
        if n_dom == 0:
            self.schedule = np.empty(0, dtype=np.int32)
            self.worker_offsets = np.zeros(1, dtype=np.int32)
            return
        n_bins = max(1, min(int(workers), n_dom))
        bins = [[] for _ in range(n_bins)]
        loads = np.zeros(n_bins, dtype=np.float64)
        # True unconstrained LPT bin-packing: heavy domains run solo while small stubs fill light bins
        for task in np.argsort(-self.domain_costs, kind='stable'):
            worker = int(np.argmin(loads))
            bins[worker].append(int(task))
            loads[worker] += float(self.domain_costs[task])
        offsets = [0]
        flat = []
        for group in bins:
            flat.extend(group)
            offsets.append(len(flat))
        self.schedule = np.asarray(flat, dtype=np.int32)
        self.worker_offsets = np.asarray(offsets, dtype=np.int32)

    def jacobian_data(self, voltage, vm, current):
        vre = np.ascontiguousarray(voltage.real, dtype=np.float64)
        vim = np.ascontiguousarray(voltage.imag, dtype=np.float64)
        cre = np.ascontiguousarray(current.real, dtype=np.float64)
        cim = np.ascontiguousarray(current.imag, dtype=np.float64)
        out = np.empty(len(self.row), dtype=np.float64)
        _jacobian_data_numba(self.yrow, self.ycol, self.yre, self.yim, self.diagonal,
                             vre, vim, vm, cre, cim,
                             self.yidx0, self.yidx1, self.yidx2, self.yidx3, out)
        return out

    def jacobian_data_into(self, vre, vim, vm, cre, cim):
        _jacobian_data_numba(self.yrow, self.ycol, self.yre, self.yim, self.diagonal,
                             vre, vim, vm, cre, cim,
                             self.yidx0, self.yidx1, self.yidx2, self.yidx3, self.jac_buf)
        return self.jac_buf

    def _solve_schur_rhs(self, data, residual, factor_state, progress=None):
        """Factor (if factor_state is None) and solve J * step = -residual via BBD Schur."""
        n_dom = len(self.domain_interior_counts)
        if factor_state is None:
            _prepare_domain_workspace(self.values, self.rhs, data, residual,
                                      self.gather_cells, self.gather_entries,
                                      self.rhs_rows, self.initial_rhs)
            failed = np.zeros(n_dom, dtype=np.int32)
            worker_ids = np.zeros(n_dom, dtype=np.int32)
            durations = np.zeros(n_dom, dtype=np.float64)
            if progress:
                progress('local-elimination', {})
            started = time.perf_counter()
            if n_dom:
                _eliminate(self.values, self.rhs, self.blocks, self.pivots, self.lowers, self.uppers,
                           self.updates, failed, worker_ids, durations, self.schedule, self.worker_offsets)
            # Pivoted sparse LU fallback for any domain with unstable/small scalar pivot.
            fallback = []
            for part in np.flatnonzero(failed):
                entries, rr, cc, count, ids, vo, ro, boundary_cells = self.domains[int(part)]
                local = coo_matrix((data[entries], (rr, cc)), shape=(len(ids), len(ids))).tocsc()
                factor = splu(local[:count, :count], permc_spec='MMD_AT_PLUS_A')
                transfer = factor.solve(local[:count, count:].toarray())
                forcing = factor.solve(-residual[ids[:count]])
                schur_blk = -local[count:, :count] @ transfer
                for cell, i, j in boundary_cells:
                    self.values[vo + int(cell)] = schur_blk[int(i), int(j)]
                self.rhs[ro + count:ro + len(ids)] = -local[count:, :count] @ forcing
                fallback.append((int(part), ids, ro, count, forcing, transfer, factor, local))
            eliminated = time.perf_counter()
            if progress:
                progress('boundary-coordination', {'local_ms': (eliminated - started) * 1000.0,
                    'domain_part_ids': self.domain_part_ids, 'domain_worker_ids': worker_ids.tolist(),
                    'domain_local_ms': durations.tolist()})
            coordination_started = time.perf_counter()
            size = len(self.interface)
            if size:
                _assemble_schur_system(self.schur_data, data, self.values, self.rhs,
                                       self.central_entries, self.central_to_csc,
                                       self.schur_cells, self.schur_to_csc,
                                       self.coord_rhs, residual, self.interface,
                                       self.interface_rhs, self.interface_rhs_rows)
                coord_lu = splu(self.schur_csc, permc_spec='MMD_AT_PLUS_A')
                interface_step = coord_lu.solve(self.coord_rhs)
            else:
                coord_lu = None
                interface_step = np.empty(0, dtype=np.float64)
            coordinated = time.perf_counter()
            if progress:
                progress('back-substitution', {'coordinator_ms': (coordinated - coordination_started) * 1000.0,
                    'max_interface_step': float(np.max(np.abs(interface_step), initial=0.0))})
            back_started = time.perf_counter()
            local_step = self.local_step
            local_step.fill(0.0)
            if size:
                local_step[self.boundary_solution_rows] = interface_step[self.boundary_solution_cols]
            if n_dom:
                _back_substitute(self.values, self.rhs, self.blocks, self.pivots, self.uppers,
                                 local_step, failed, self.schedule, self.worker_offsets)
            for part, ids, ro, count, forcing, transfer, _, _ in fallback:
                local_step[ro:ro + count] = forcing - transfer @ local_step[ro + count:ro + len(ids)]
            step = self.step_buf
            _scatter_step(step, self.interface, interface_step,
                          self.interior_solution_rows, self.interior_solution_cols, local_step)
            finished = time.perf_counter()
            timing = {
                'local_ms': (eliminated - started) * 1000.0,
                'coordinator_ms': (coordinated - coordination_started) * 1000.0,
                'back_substitution_ms': (finished - back_started) * 1000.0,
                'pivoted_local_fallbacks': len(fallback),
                'global_lu_fallbacks': 0,
                'active_worker_threads': len(np.unique(worker_ids)) if n_dom else 1,
                'worker_thread_ids': np.unique(worker_ids).tolist() if n_dom else [0],
                'domain_part_ids': self.domain_part_ids,
                'domain_worker_ids': worker_ids.tolist(),
                'domain_local_ms': durations.tolist(),
                'worker_local_ms': np.bincount(worker_ids, weights=durations).tolist() if n_dom else [],
            }
            return step, timing, (failed, fallback, coord_lu)
        return None, None, factor_state

    def step(self, data, residual, progress=None):
        data = np.ascontiguousarray(data, dtype=np.float64)
        residual = np.ascontiguousarray(residual, dtype=np.float64)
        res_inf = float(np.max(np.abs(residual), initial=0.0))
        tol = max(1e-8, res_inf * 1e-7)
        try:
            step, timing, _ = self._solve_schur_rhs(data, residual, None, progress)
            norm = float(_linear_residual_csr(self.j_indptr, self.j_col, self.j_data_idx,
                                              data, step, residual, self.lin_err_buf))
        except RuntimeError:
            step = np.full(self.unknowns, np.nan)
            norm = np.inf
            timing = {'local_ms': 0.0, 'coordinator_ms': 0.0, 'back_substitution_ms': 0.0,
                      'pivoted_local_fallbacks': 0, 'global_lu_fallbacks': 0,
                      'active_worker_threads': 1, 'worker_thread_ids': [0],
                      'domain_part_ids': self.domain_part_ids, 'domain_worker_ids': [],
                      'domain_local_ms': [], 'worker_local_ms': []}

        # Safety net: if Schur linear solve ever exceeds tolerance (e.g., extreme
        # ill-conditioning in coordinator), rescue via global pivoted sparse LU + refinement.
        if not np.isfinite(step).all() or norm > tol:
            t0 = time.perf_counter()
            j_csc = coo_matrix((data, (self.row, self.col)), shape=(self.unknowns, self.unknowns)).tocsc()
            lu = splu(j_csc, permc_spec='MMD_AT_PLUS_A')
            step = lu.solve(-residual)
            norm = float(_linear_residual_csr(self.j_indptr, self.j_col, self.j_data_idx,
                                              data, step, residual, self.lin_err_buf))
            if np.isfinite(step).all() and norm > tol:
                # One iterative refinement step
                step -= lu.solve(self.lin_err_buf)
                norm = float(_linear_residual_csr(self.j_indptr, self.j_col, self.j_data_idx,
                                                  data, step, residual, self.lin_err_buf))
            timing['coordinator_ms'] += (time.perf_counter() - t0) * 1000.0
            timing['global_lu_fallbacks'] = timing.get('global_lu_fallbacks', 0) + 1

        if not np.isfinite(step).all() or norm > max(1e-7, res_inf * 1e-6):
            raise RuntimeError(f'Partition Schur linear residual too large: {norm:.3e}')
        timing['linear_residual_pu'] = norm
        return step, timing


def _domain_plan(buses, ybus, parts, subtypes_str=None):
    """Reuse only an exact sparsity/type/domain match, binding fresh Y values.

    Every request has its own mutable numeric work arrays. Cached arrays are
    read-only, bounded in memory, and contain no voltage, admittance or factor.
    """
    started = time.perf_counter()
    if not isinstance(ybus, csr_matrix):
        ybus = ybus.tocsr()
    ownership = np.full(len(buses), -1, dtype=np.int32)
    for i, part in enumerate(parts):
        ownership[part['internal']] = i
    if subtypes_str is None:
        subtypes_str = ''.join(map(itemgetter('subtype'), buses))
    key = (ybus.shape, ybus.indptr.tobytes(), ybus.indices.tobytes(),
           subtypes_str, ownership.tobytes(),
           tuple(p.get('id', i + 1) for i, p in enumerate(parts)))
    with _structure_cache_lock:
        cached = _structure_cache.get(key)
        if cached is not None:
            _structure_cache.move_to_end(key)
    hit = cached is not None
    if not hit:
        plan = DomainPlan(buses, ybus, parts)
        seen = {}
        def freeze(value):
            if isinstance(value, np.ndarray):
                if id(value) not in seen:
                    frozen = value.view()
                    frozen.flags.writeable = False
                    seen[id(value)] = frozen
                return seen[id(value)]
            if isinstance(value, (tuple, list)):
                return tuple(freeze(v) for v in value)
            return value
        excluded = {'values', 'rhs', 'local_step', 'step_buf', 'ydata', 'yre', 'yim',
                    'jac_buf', 'schur_data', 'schur_csc', 'coord_rhs', 'lin_err_buf',
                    'setup_ms', 'schedule', 'worker_offsets'}
        structure = {k: freeze(v) for k, v in vars(plan).items() if k not in excluded}
        size = sum(v.nbytes for v in seen.values()) + sum(len(v) for v in key if isinstance(v, (bytes, str)))
        cached = (structure, len(plan.values), len(plan.rhs), plan.setup_ms, size)
        if size <= _STRUCTURE_CACHE_BYTES:
            with _structure_cache_lock:
                _structure_cache[key] = cached
                _structure_cache.move_to_end(key)
                while (len(_structure_cache) > _STRUCTURE_CACHE_ENTRIES or
                       sum(v[4] for v in _structure_cache.values()) > _STRUCTURE_CACHE_BYTES):
                    _structure_cache.popitem(last=False)
    structure, values_count, rows_count, build_ms, size = cached
    plan = object.__new__(DomainPlan)
    vars(plan).update(structure)
    ydata = np.asarray(ybus.data, dtype=np.complex128)
    plan.ydata = ydata
    plan.yre = np.ascontiguousarray(ydata.real, dtype=np.float64)
    plan.yim = np.ascontiguousarray(ydata.imag, dtype=np.float64)
    plan.values = np.zeros(values_count, dtype=np.float64)
    plan.rhs = np.zeros(rows_count, dtype=np.float64)
    plan.local_step = np.zeros(rows_count, dtype=np.float64)
    plan.step_buf = np.empty(plan.unknowns, dtype=np.float64)
    plan.jac_buf = np.empty(len(plan.row), dtype=np.float64)
    plan.schur_data = np.zeros(plan.schur_csc_nnz, dtype=np.float64)
    iface_sz = len(plan.interface)
    plan.schur_csc = csc_matrix((plan.schur_data, plan.schur_csc_indices, plan.schur_csc_indptr),
                                shape=(iface_sz, iface_sz)) if iface_sz else None
    plan.coord_rhs = np.zeros(iface_sz, dtype=np.float64)
    plan.lin_err_buf = np.empty(plan.unknowns, dtype=np.float64)
    plan.schedule = np.arange(len(plan.domain_interior_counts), dtype=np.int32)
    plan.worker_offsets = np.arange(len(plan.domain_interior_counts) + 1, dtype=np.int32)
    plan.setup_ms = (time.perf_counter() - started) * 1000.0
    plan.structure_cache_hit = hit
    plan.structure_build_ms = build_ms
    plan.structure_bytes = size
    return plan


def _select_dynamic_workers(requested, n_domains, unknowns):
    """Hardware-adaptive worker selection (delegates to shared partition/solver helper)."""
    return select_worker_count(requested, n_domains, unknowns)


def _harmonic_voltage_init(ybus, buses, vm, pq):
    """Linear harmonic voltage interpolation between controlled PV/BS targets for rescue."""
    if not len(pq):
        return vm.copy()
    ctrl = np.flatnonzero([b['subtype'] != ' ' for b in buses])
    if not len(ctrl):
        return vm.copy()
    b_mat = -ybus.imag.tocsc()
    try:
        rhs = -(b_mat[pq][:, ctrl] @ vm[ctrl])
        vm_pq = spsolve(b_mat[pq][:, pq], rhs)
        if np.isfinite(vm_pq).all() and (vm_pq > 0.4).all() and (vm_pq < 1.5).all():
            out = vm.copy()
            out[pq] = vm_pq
            return out
    except Exception:
        pass
    return vm.copy()


def solve_coupled(base, buses, ybus, parts, observer=None, workers=None, tolerance=1e-8,
                  max_iterations=30, enforce_q_limits=False):
    explicit_workers = workers if workers is not None else os.environ.get('GMSS_WORKERS')
    if explicit_workers is not None:
        if int(explicit_workers) < 1:
            raise ValueError('GMSS_WORKERS must be positive')
    requested_workers = int(explicit_workers) if explicit_workers is not None else available_cpus()

    if not isinstance(ybus, csr_matrix):
        ybus = ybus.tocsr()
    if np.any(ybus.data == 0):
        graph = ybus.copy()
        graph.eliminate_zeros()
        graph_adj = csr_matrix((np.ones(len(graph.indices), dtype=np.int8), graph.indices, graph.indptr),
                               shape=graph.shape)
    else:
        graph_adj = csr_matrix((np.ones(len(ybus.indices), dtype=np.int8), ybus.indices, ybus.indptr),
                               shape=ybus.shape)
    island_count, island_labels = connected_components(graph_adj, directed=False)
    n_bus = len(buses)
    subtypes_str = ''.join(map(itemgetter('subtype'), buses))
    sub_bytes = np.frombuffer(subtypes_str.encode('ascii'), dtype=np.uint8)
    slack = np.flatnonzero(sub_bytes == ord('S'))
    if not np.all(np.bincount(island_labels[slack], minlength=island_count) == 1):
        raise ValueError('Each AC island must have exactly one BS reference')

    # Optional constant-sparsity PV<->PQ reactive power limit enforcement (disabled by default)
    if enforce_q_limits:
        return _solve_coupled_qlimits(base, buses, ybus, parts, observer, workers, tolerance,
                                      max_iterations, island_count, island_labels, slack, sub_bytes)

    plan = _domain_plan(buses, ybus, parts, subtypes_str=subtypes_str)
    n_dom = len(plan.domain_interior_counts)
    target_workers = _select_dynamic_workers(explicit_workers, n_dom, plan.unknowns)

    with _thread_config_lock:
        previous_threads = get_num_threads()
        set_num_threads(target_workers)
        actual_workers = get_num_threads()
        try:
            plan.schedule_workers(actual_workers)
            if observer:
                observer({'kind': 'setup', 'setup_ms': plan.setup_ms,
                          'structure_cache_hit': plan.structure_cache_hit,
                          'structure_build_ms': plan.structure_build_ms,
                          'structure_bytes': plan.structure_bytes,
                          'workers': actual_workers}, None)
            iteration_started = time.perf_counter()

            # Island-aligned slack angle initialization (fixes non-zero BS angle divergence!)
            island_va = np.zeros(island_count, dtype=np.float64)
            for s_idx in slack:
                island_va[island_labels[s_idx]] = np.deg2rad(buses[int(s_idx)]['va'])
            base_vm = np.ones(n_bus, dtype=np.float64)
            ctrl_idx = np.flatnonzero(sub_bytes != ord(' '))
            for ci in ctrl_idx:
                base_vm[ci] = buses[int(ci)]['vm']
            base_va = island_va[island_labels].copy()
            inv_base = 1.0 / base
            spec_p = np.fromiter(map(itemgetter('p'), buses), dtype=np.float64, count=n_bus) * inv_base
            spec_q = np.fromiter(map(itemgetter('q'), buses), dtype=np.float64, count=n_bus) * inv_base

            n_ns = len(plan.ns)
            v_re = np.empty(n_bus, dtype=np.float64)
            v_im = np.empty(n_bus, dtype=np.float64)
            cur_re = np.empty(n_bus, dtype=np.float64)
            cur_im = np.empty(n_bus, dtype=np.float64)
            residual = np.empty(plan.unknowns, dtype=np.float64)
            trial_v_re = np.empty(n_bus, dtype=np.float64)
            trial_v_im = np.empty(n_bus, dtype=np.float64)
            trial_cur_re = np.empty(n_bus, dtype=np.float64)
            trial_cur_im = np.empty(n_bus, dtype=np.float64)
            trial_res = np.empty(plan.unknowns, dtype=np.float64)

            def run_newton_pass(init_vm, init_va, emit_observer):
                nonlocal v_re, v_im, cur_re, cur_im, residual
                nonlocal trial_v_re, trial_v_im, trial_cur_re, trial_cur_im, trial_res
                vm = init_vm.copy()
                va = init_va.copy()
                history, timings = [], []
                recent_phi = []
                damped_steps = 0
                norm, phi = _spmv_mismatch(
                    plan.y_indptr, plan.y_indices, plan.yre, plan.yim,
                    vm, va, spec_p, spec_q, plan.ns, plan.pq,
                    v_re, v_im, cur_re, cur_im, residual)
                for iteration in range(max_iterations + 1):
                    history.append(float(norm))
                    recent_phi.append(float(phi))
                    if len(recent_phi) > 4:
                        recent_phi.pop(0)
                    if emit_observer and observer:
                        observer({'stage': 'partition-schur', 'iteration': iteration, 'max_mismatch_pu': float(norm),
                                  'workers': actual_workers, 'partition_count': len(parts),
                                  'available_cpus': available_cpus(),
                                  'interface_unknowns': len(plan.interface), 'boundary_exchange': iteration > 0,
                                  'coordination': timings[-1] if timings else None},
                                 (v_re + 1j * v_im).copy())
                    if norm < tolerance:
                        return (v_re + 1j * v_im), history, timings, iteration, damped_steps
                    if iteration == max_iterations:
                        break
                    def progress(stage, detail):
                        if emit_observer and observer:
                            observer({'kind': 'phase', 'stage': stage, 'iteration': iteration + 1,
                                      'workers': actual_workers, 'partition_count': len(parts),
                                      'interface_unknowns': len(plan.interface), **detail}, None)
                    jdata = plan.jacobian_data_into(v_re, v_im, vm, cur_re, cur_im)
                    step, timing = plan.step(jdata, residual, progress if (emit_observer and observer) else None)
                    dva = step[:n_ns]
                    dvm = step[n_ns:]

                    # Fast path: try full Newton step (alpha = 1.0) first and reuse its SpMV
                    # directly as the next iteration's state (zero wasted SpMV!).
                    alpha = 1.0
                    t_va = va.copy()
                    t_vm = vm.copy()
                    t_va[plan.ns] += dva
                    t_vm[plan.pq] += dvm
                    full_valid = bool(np.isfinite(t_vm).all() and np.isfinite(t_va).all() and (t_vm > 0.1).all())
                    accept_full = False
                    t_norm = np.inf
                    t_phi = np.inf
                    if full_valid:
                        t_norm, t_phi = _spmv_mismatch(
                            plan.y_indptr, plan.y_indices, plan.yre, plan.yim,
                            t_vm, t_va, spec_p, spec_q, plan.ns, plan.pq,
                            trial_v_re, trial_v_im, trial_cur_re, trial_cur_im, trial_res)
                        phi_ref = max(recent_phi)
                        max_dva = float(np.max(np.abs(dva), initial=0.0))
                        max_dvm = float(np.max(np.abs(dvm), initial=0.0))
                        if np.isfinite(t_phi) and (t_norm < tolerance or t_phi <= (1.0 - 1e-4) * phi
                                                   or (t_phi <= 2.5 * phi_ref and max_dva < 0.8 and max_dvm < 0.25)):
                            accept_full = True

                    if not accept_full:
                        # Non-monotone L2-Armijo / quadratic-fit optimal multiplier backtracking
                        damped_steps += 1
                        max_dva = float(np.max(np.abs(dva), initial=0.0))
                        max_dvm = float(np.max(np.abs(dvm), initial=0.0))
                        alpha = 1.0
                        if max_dva > 1.2:
                            alpha = min(alpha, 1.2 / max_dva)
                        if max_dvm > 0.35:
                            alpha = min(alpha, 0.35 / max_dvm)
                        if not full_valid:
                            alpha = min(alpha, 0.5)
                        phi_ref = max(recent_phi)
                        found = False
                        for _ in range(18):
                            t_va = va.copy()
                            t_vm = vm.copy()
                            t_va[plan.ns] += alpha * dva
                            t_vm[plan.pq] += alpha * dvm
                            if np.isfinite(t_vm).all() and (t_vm > 0.08).all():
                                t_norm, t_phi = _spmv_mismatch(
                                    plan.y_indptr, plan.y_indices, plan.yre, plan.yim,
                                    t_vm, t_va, spec_p, spec_q, plan.ns, plan.pq,
                                    trial_v_re, trial_v_im, trial_cur_re, trial_cur_im, trial_res)
                                if np.isfinite(t_phi) and (t_norm < tolerance or t_phi <= (1.0 - 2e-4 * alpha) * phi_ref):
                                    found = True
                                    break
                                # Quadratic interpolation step shrink bounded in [0.25, 0.5]
                                denom = 2.0 * (t_phi - phi + 2.0 * alpha * phi)
                                if denom > 0.0:
                                    q_alpha = (2.0 * phi * alpha * alpha) / denom
                                    alpha = max(0.25 * alpha, min(0.5 * alpha, q_alpha))
                                else:
                                    alpha *= 0.5
                            else:
                                alpha *= 0.5
                        if not found:
                            return None, history, timings, iteration, damped_steps

                    timing['damping'] = float(alpha)
                    timing['boundary_max_delta_angle_deg'] = float(np.rad2deg(np.max(np.abs(alpha * dva[plan.interface_theta_mask]), initial=0.0)))
                    timing['boundary_max_delta_voltage_pu'] = float(np.max(np.abs(alpha * dvm[plan.interface_magnitude_mask]), initial=0.0))
                    timings.append(timing)
                    va = t_va
                    vm = t_vm
                    v_re, trial_v_re = trial_v_re, v_re
                    v_im, trial_v_im = trial_v_im, v_im
                    cur_re, trial_cur_re = trial_cur_re, cur_re
                    cur_im, trial_cur_im = trial_cur_im, cur_im
                    residual, trial_res = trial_res, residual
                    norm, phi = t_norm, t_phi
                    if not np.isfinite(vm).all() or (vm <= 0.0).any():
                        return None, history, timings, iteration, damped_steps
                return None, history, timings, max_iterations, damped_steps

            voltage, history, timings, iters, damped_steps = run_newton_pass(base_vm, base_va, True)
            used_rescue = False
            if voltage is None and max_iterations >= 3:
                # Rescue pass: harmonic voltage interpolation between PV/BS targets
                rescue_vm = _harmonic_voltage_init(ybus, buses, base_vm, plan.pq)
                if not np.allclose(rescue_vm, base_vm, atol=1e-4):
                    voltage, r_hist, r_tim, r_it, r_damp = run_newton_pass(rescue_vm, base_va, False)
                    if voltage is not None:
                        used_rescue = True
                        history, timings, iters, damped_steps = r_hist, r_tim, r_it, r_damp

            if voltage is None:
                if history and (not np.isfinite(history[-1])):
                    raise RuntimeError('Partition Newton left the admissible voltage range')
                raise RuntimeError(f'Partition Newton did not converge: {history}')

            return voltage, {'solver': 'parallel distribution/microgrid Schur-complement AC Newton',
                             'microgrid_domains': sum(p.get('subsystem_type') == 'microgrid' for p in parts),
                             'distribution_domains': sum(p.get('subsystem_type') != 'microgrid' for p in parts),
                             'microgrid_coupling': 'independent microgrid AC domains; exact Schur response in the shared Newton coordinator; no separate fixed-point outer loop',
                             'newton_iterations': iters, 'history': history, 'workers': actual_workers,
                             'damped_steps': damped_steps, 'harmonic_init_rescue': used_rescue,
                             'partition_count': len(parts), 'local_domains': n_dom,
                             'interface_bus_count': len(plan.interface_buses), 'interface_unknowns': len(plan.interface),
                             'setup_ms': plan.setup_ms, 'steps': timings,
                             'iteration_ms': (time.perf_counter() - iteration_started) * 1000.0,
                             'structure_cache_hit': plan.structure_cache_hit,
                             'structure_build_ms': plan.structure_build_ms,
                             'structure_bytes': plan.structure_bytes,
                             'cache_policy': 'exact sparse pattern, bus types and domain ownership; int32 structural indices only; fresh numerical workspace and island-aligned flat start',
                             'available_cpus': available_cpus(), 'requested_workers': requested_workers,
                             'execution': 'Numba OpenMP CPU threads; Tinney-2 domain LU, pre-patterned AC Schur coordinator, fused Jacobian/SpMV',
                             'initialization': 'flat PQ voltage; raw PV/BS voltage and island-aligned BS angle; no global warm start'}
        finally:
            set_num_threads(previous_threads)


def _solve_coupled_qlimits(base, buses, ybus, parts, observer, workers, tolerance,
                           max_iterations, island_count, island_labels, slack, sub_bytes):
    """Constant-sparsity zero-rebuild PV<->PQ reactive power limit enforcement.

    Builds ONE fixed DomainPlan treating all limited PV buses structurally as PQ
    (retaining their V unknown slots) and enforces active PV voltage targets in-place
    via row masking (`J[r,r]=1, J[r,c!=r]=0, res[r]=0`). Switching PV<->PQ flips a
    boolean mask with ZERO DomainPlan rebuilds and warm-starts from the current voltage.
    """
    pv_candidates = []
    for i in np.flatnonzero(sub_bytes == ord('E')):
        b = buses[int(i)]
        qmax = float(b.get('raw_qmax_mvar', 0.0))
        qmin = float(b.get('raw_qmin_mvar', 0.0))
        if qmax > qmin and (qmax != 0.0 or qmin != 0.0):
            pv_candidates.append((int(i), qmin, qmax, float(b['vm']), float(b.get('load_q', 0.0))))

    if not pv_candidates:
        v, details = solve_coupled(base, buses, ybus, parts, observer=observer, workers=workers,
                                   tolerance=tolerance, max_iterations=max_iterations, enforce_q_limits=False)
        details['pv_pq_switches'] = 0
        details['pv_limited_buses'] = []
        details['structure_rebuilds'] = 0
        return v, details

    explicit_workers = workers if workers is not None else os.environ.get('GMSS_WORKERS')
    requested_workers = int(explicit_workers) if explicit_workers is not None else available_cpus()

    # Build ONE structural DomainPlan with all candidate PV buses structurally PQ
    struct_buses = list(buses)
    pv_set = {idx for idx, *_ in pv_candidates}
    for idx in pv_set:
        sb = dict(buses[idx])
        sb['subtype'] = ' '
        struct_buses[idx] = sb

    plan = _domain_plan(struct_buses, ybus, parts)
    n_dom = len(plan.domain_interior_counts)
    target_workers = _select_dynamic_workers(explicit_workers, n_dom, plan.unknowns)

    n_bus = len(buses)
    n_ns = len(plan.ns)
    pq_pos = np.full(n_bus, -1, dtype=np.int32)
    pq_pos[plan.pq] = np.arange(len(plan.pq), dtype=np.int32)

    # Mask of V-unknown rows currently locked as PV
    pv_v_mask = np.zeros(plan.unknowns, dtype=np.bool_)
    pv_state = {}   # bus_idx -> 0 (PV), +1 (Qmax), -1 (Qmin)
    pv_switch_count = {}
    for idx, _, _, _, _ in pv_candidates:
        pv_v_mask[n_ns + pq_pos[idx]] = True
        pv_state[idx] = 0
        pv_switch_count[idx] = 0

    with _thread_config_lock:
        previous_threads = get_num_threads()
        set_num_threads(target_workers)
        actual_workers = get_num_threads()
        try:
            plan.schedule_workers(actual_workers)
            iteration_started = time.perf_counter()

            island_va = np.zeros(island_count, dtype=np.float64)
            for s_idx in slack:
                island_va[island_labels[s_idx]] = np.deg2rad(buses[int(s_idx)]['va'])
            vm = np.ones(n_bus, dtype=np.float64)
            for ci in np.flatnonzero(sub_bytes != ord(' ')):
                vm[ci] = buses[int(ci)]['vm']
            va = island_va[island_labels].copy()
            inv_base = 1.0 / base
            spec_p = np.fromiter(map(itemgetter('p'), buses), dtype=np.float64, count=n_bus) * inv_base
            spec_q = np.fromiter(map(itemgetter('q'), buses), dtype=np.float64, count=n_bus) * inv_base

            v_re = np.empty(n_bus, dtype=np.float64)
            v_im = np.empty(n_bus, dtype=np.float64)
            cur_re = np.empty(n_bus, dtype=np.float64)
            cur_im = np.empty(n_bus, dtype=np.float64)
            residual = np.empty(plan.unknowns, dtype=np.float64)
            trial_v_re = np.empty(n_bus, dtype=np.float64)
            trial_v_im = np.empty(n_bus, dtype=np.float64)
            trial_cur_re = np.empty(n_bus, dtype=np.float64)
            trial_cur_im = np.empty(n_bus, dtype=np.float64)
            trial_res = np.empty(plan.unknowns, dtype=np.float64)

            history, timings = [], []
            total_iters = 0
            damped_steps = 0
            switches = 0

            for _outer in range(25):
                converged_inner = False
                recent_phi = []
                _spmv_mismatch(plan.y_indptr, plan.y_indices, plan.yre, plan.yim,
                               vm, va, spec_p, spec_q, plan.ns, plan.pq,
                               v_re, v_im, cur_re, cur_im, residual)
                norm, phi = _mask_pv_residual(residual, pv_v_mask)
                for _it in range(max_iterations + 1):
                    history.append(float(norm))
                    recent_phi.append(float(phi))
                    if len(recent_phi) > 4:
                        recent_phi.pop(0)
                    if norm < tolerance:
                        converged_inner = True
                        break
                    if _it == max_iterations:
                        break
                    jdata = plan.jacobian_data_into(v_re, v_im, vm, cur_re, cur_im)
                    _apply_pv_mask_to_jacobian(plan.row, plan.col, jdata, pv_v_mask)
                    step, timing = plan.step(jdata, residual, None)
                    dva = step[:n_ns]
                    dvm = step[n_ns:]
                    alpha = 1.0
                    t_va = va.copy()
                    t_vm = vm.copy()
                    t_va[plan.ns] += dva
                    t_vm[plan.pq] += dvm
                    full_valid = bool(np.isfinite(t_vm).all() and np.isfinite(t_va).all() and (t_vm > 0.1).all())
                    accept_full = False
                    t_norm = np.inf
                    t_phi = np.inf
                    if full_valid:
                        _spmv_mismatch(plan.y_indptr, plan.y_indices, plan.yre, plan.yim,
                                       t_vm, t_va, spec_p, spec_q, plan.ns, plan.pq,
                                       trial_v_re, trial_v_im, trial_cur_re, trial_cur_im, trial_res)
                        t_norm, t_phi = _mask_pv_residual(trial_res, pv_v_mask)
                        phi_ref = max(recent_phi)
                        if np.isfinite(t_phi) and (t_norm < tolerance or t_phi <= (1.0 - 1e-4) * phi
                                                   or (t_phi <= 2.5 * phi_ref and float(np.max(np.abs(dva), initial=0.0)) < 0.8
                                                       and float(np.max(np.abs(dvm), initial=0.0)) < 0.25)):
                            accept_full = True
                    if not accept_full:
                        damped_steps += 1
                        alpha = 1.0
                        max_dva = float(np.max(np.abs(dva), initial=0.0))
                        max_dvm = float(np.max(np.abs(dvm), initial=0.0))
                        if max_dva > 1.2:
                            alpha = min(alpha, 1.2 / max_dva)
                        if max_dvm > 0.35:
                            alpha = min(alpha, 0.35 / max_dvm)
                        if not full_valid:
                            alpha = min(alpha, 0.5)
                        phi_ref = max(recent_phi)
                        found = False
                        for _ in range(18):
                            t_va = va.copy()
                            t_vm = vm.copy()
                            t_va[plan.ns] += alpha * dva
                            t_vm[plan.pq] += alpha * dvm
                            if np.isfinite(t_vm).all() and (t_vm > 0.08).all():
                                _spmv_mismatch(plan.y_indptr, plan.y_indices, plan.yre, plan.yim,
                                               t_vm, t_va, spec_p, spec_q, plan.ns, plan.pq,
                                               trial_v_re, trial_v_im, trial_cur_re, trial_cur_im, trial_res)
                                t_norm, t_phi = _mask_pv_residual(trial_res, pv_v_mask)
                                if np.isfinite(t_phi) and (t_norm < tolerance or t_phi <= (1.0 - 2e-4 * alpha) * phi_ref):
                                    found = True
                                    break
                            alpha *= 0.5
                        if not found:
                            raise RuntimeError(f'Constant-sparsity PV/PQ Newton failed to find descent step: {history[-3:]}')
                    timing['damping'] = float(alpha)
                    timings.append(timing)
                    total_iters += 1
                    va, vm = t_va, t_vm
                    v_re, trial_v_re = trial_v_re, v_re
                    v_im, trial_v_im = trial_v_im, v_im
                    cur_re, trial_cur_re = trial_cur_re, cur_re
                    cur_im, trial_cur_im = trial_cur_im, cur_im
                    residual, trial_res = trial_res, residual
                    norm, phi = t_norm, t_phi

                if not converged_inner:
                    raise RuntimeError(f'Constant-sparsity PV/PQ Newton did not converge: {history[-5:]}')

                # Check reactive power limits and release hysteresis
                changed = False
                for idx, qmin, qmax, vm_tgt, load_q in pv_candidates:
                    v_unk = n_ns + pq_pos[idx]
                    st = pv_state[idx]
                    if st == 0:
                        q_gen = (v_im[idx] * cur_re[idx] - v_re[idx] * cur_im[idx]) * base + load_q
                        if q_gen > qmax + 1e-4:
                            pv_v_mask[v_unk] = False
                            spec_q[idx] = (qmax - load_q) * inv_base
                            pv_state[idx] = 1
                            pv_switch_count[idx] += 1
                            switches += 1
                            changed = True
                        elif q_gen < qmin - 1e-4:
                            pv_v_mask[v_unk] = False
                            spec_q[idx] = (qmin - load_q) * inv_base
                            pv_state[idx] = -1
                            pv_switch_count[idx] += 1
                            switches += 1
                            changed = True
                    elif pv_switch_count[idx] < 2:
                        if (st == 1 and vm[idx] > vm_tgt + 1e-4) or (st == -1 and vm[idx] < vm_tgt - 1e-4):
                            pv_v_mask[v_unk] = True
                            vm[idx] = vm_tgt
                            pv_state[idx] = 0
                            pv_switch_count[idx] += 1
                            switches += 1
                            changed = True
                if not changed:
                    limited = [{'bus_index': idx, 'limit': 'Qmax' if st == 1 else 'Qmin'}
                               for idx, st in pv_state.items() if st != 0]
                    return (v_re + 1j * v_im), {
                        'solver': 'parallel distribution/microgrid Schur-complement AC Newton (fixed-sparsity PV/PQ)',
                        'microgrid_domains': sum(p.get('subsystem_type') == 'microgrid' for p in parts),
                        'distribution_domains': sum(p.get('subsystem_type') != 'microgrid' for p in parts),
                        'newton_iterations': total_iters, 'history': history, 'workers': actual_workers,
                        'damped_steps': damped_steps, 'pv_pq_switches': switches,
                        'pv_limited_buses': limited, 'structure_rebuilds': 0,
                        'partition_count': len(parts), 'local_domains': n_dom,
                        'interface_bus_count': len(plan.interface_buses), 'interface_unknowns': len(plan.interface),
                        'setup_ms': plan.setup_ms, 'steps': timings,
                        'iteration_ms': (time.perf_counter() - iteration_started) * 1000.0,
                        'structure_cache_hit': plan.structure_cache_hit,
                        'structure_build_ms': plan.structure_build_ms,
                        'structure_bytes': plan.structure_bytes,
                        'available_cpus': available_cpus(), 'requested_workers': requested_workers,
                    }
            raise RuntimeError('PV<->PQ reactive power limit switching did not stabilize')
        finally:
            set_num_threads(previous_threads)
