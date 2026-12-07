"""Dataset registry and isolated calculation jobs with replayable real events."""
from __future__ import annotations
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import threading
import time
import uuid

from .core import ROOT, run_case, ALGORITHMS
from .raw_solver import parse_model, DEFAULT_TRANSFORMER_BASE_MVA
from .expansion import MARKER, read_expansion
from .uploads import archive_files, MAX_FILE_BYTES
from .binary_pack import (
    build_preview_bundle,
    build_run_summary,
    pack_result_binary,
    query_run_element,
    query_run_table,
)


def snapshot_metadata(filename):
    """Recognize explicitly labelled times; never infer one from file order."""
    match = re.search(r'(?<!\d)([01]?\d|2[0-3])(?:点|时)(?:([0-5]\d)分?)?', filename)
    if not match:
        match = re.search(r'(?<!\d)([01]?\d|2[0-3])[:：]([0-5]\d)(?!\d)', filename)
    clock = f'{int(match[1]):02d}:{int(match[2] or 0):02d}' if match else None
    return {'time': clock, 'label': clock or filename, 'time_source': 'filename' if clock else None}


def file_metadata(path):
    path = PurePosixPath(path)
    if path.suffix.lower() == '.dat':
        return {'kind': 'snapshot', 'role': '运行断面 DAT', 'usage': 'select_one'}
    if '馈线' in path.name and '目录' in path.name:
        kind, role = 'feeder_catalog', '馈线分类目录'
    elif any('馈线' in part for part in path.parts[:-1]):
        kind, role = 'feeder', '10kV 馈线详细数据'
    else:
        kind, role = 'supplement', '配套数据表'
    return {'kind': kind, 'role': role, 'usage': 'reference_only'}


def finish_dataset(dataset):
    dataset['snapshots'].sort(key=lambda s: (s.get('time') or '99:99', s['filename'], s['id']))
    counts = {kind: sum(f['kind'] == kind for f in dataset['files'])
              for kind in ('snapshot', 'feeder', 'feeder_catalog', 'supplement')}
    dataset['summary'] = {'file_count': len(dataset['files']), 'snapshot_count': len(dataset['snapshots']),
                          'feeder_file_count': counts['feeder'], 'catalog_file_count': counts['feeder_catalog'],
                          'supplement_file_count': counts['supplement']}
    dataset['schema_version'] = 2
    return dataset


def public_dataset(dataset):
    return {**dataset, 'snapshots': [{k:v for k,v in s.items() if k != 'path'} for s in dataset['snapshots']]}


def normalize_datasets(records):
    """Group historical per-DAT registrations by upload folder, preserving bytes."""
    grouped = {}
    for record in records:
        if record.get('synthetic') or record.get('builtin'):
            continue
        if 'snapshots' in record:
            dataset = {**record, 'files': [{**f, **file_metadata(f['path'])} for f in record['files']],
                       'snapshots': [s for s in record['snapshots'] if not s.get('synthetic')]}
            if dataset['snapshots']:
                grouped[dataset['id']] = finish_dataset(dataset)
            continue
        folder_id = record.get('folder_id', record['id'])
        dataset_id = f'upload-{folder_id}'
        if dataset_id not in grouped:
            name = record.get('folder_name', record.get('label', '上传数据集'))
            files = [{**f, **file_metadata(f['path'])} for f in record.get('files', [])]
            grouped[dataset_id] = {'id': dataset_id, 'label': name, 'folder_name': name,
                                   'builtin': False, 'files': files, 'snapshots': []}
        snapshot = {k: record[k] for k in ('id', 'filename', 'path', 'sha256', 'bus_count', 'branch_count', 'model_parse_ms') if k in record}
        snapshot.update(snapshot_metadata(record['filename']))
        snapshot['relative_path'] = next((f['path'] for f in grouped[dataset_id]['files']
                                          if PurePosixPath(f['path']).name == record['filename']), record['filename'])
        grouped[dataset_id]['snapshots'].append(snapshot)
    return [finish_dataset(d) for d in grouped.values()]


class JobService:
    def __init__(self, runtime=None, raw_dir=None):
        self.runtime = Path(runtime or ROOT / 'runtime')
        self.raw_dir = Path(raw_dir or ROOT / 'datasets/shijiazhuang')
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.jobs = {}
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='powerflow')
        self.registry_path = self.runtime / 'datasets.json'
        self.layout_cache_dir = self.runtime / 'layout_cache'
        self.preview_cache = {}
        self.preview_coords = {}
        self.imported = normalize_datasets(json.loads(self.registry_path.read_text()) if self.registry_path.exists() else [])
        self.retained_jobs = max(1, int(os.environ.get('GMSS_RETAIN_JOBS', '2')))

    def preview_snapshot(self, dataset_id, snapshot_id):
        """Return GMS2 binary topology preview for instant import display (no solve required)."""
        dataset, snapshot, source = self.resolve(dataset_id, snapshot_id)
        if not source.is_file():
            raise ValueError('数据文件不存在')
        sha = snapshot.get('sha256') or hashlib.sha256(source.read_bytes()).hexdigest()
        label = f"{dataset['label']} · {snapshot['label']}"
        key = (sha, label)
        with self.lock:
            cached = self.preview_cache.get(key)
            if cached is not None:
                return cached
        frame, coords, _ = build_preview_bundle(source, label=label, cache_dir=self.layout_cache_dir)
        with self.lock:
            if len(self.preview_cache) >= 3:
                oldest = next(iter(self.preview_cache))
                self.preview_cache.pop(oldest, None)
            if len(self.preview_coords) >= 4:
                oldest_c = next(iter(self.preview_coords))
                self.preview_coords.pop(oldest_c, None)
            self.preview_cache[key] = frame
            self.preview_coords[sha] = coords
        return frame

    def _compact_event(self, event):
        kind = event.get('type')
        if kind == 'network':
            scen = event.get('scenario') or {}
            return {
                'id': event['id'], 'type': 'network',
                'timestamp': event['timestamp'], 'elapsed_ms': event['elapsed_ms'],
                'compact': True,
                'bus_count': scen.get('bus_count', len(scen.get('buses') or ())),
                'line_count': scen.get('line_count', len(scen.get('lines') or ())),
                'trafo_count': scen.get('trafo_count', len(scen.get('trafos') or ())),
                'partition_count': len(scen.get('partitions') or ()),
                'layers': scen.get('layers') or {},
            }
        if kind == 'iteration':
            ps = event.get('partition_states') or ()
            compact = {
                k: v for k, v in event.items()
                if k not in ('node_state_base64', 'node_states', 'voltages', 'boundary_flows')
            }
            compact['converged_parts'] = sum(1 for p in ps if (p.get('residual_mva') or 1.0) < 1e-4)
            if len(ps) > 120:
                compact['partition_states'] = []
            return compact
        return event

    def compact_frame_for(self, task, idx, event):
        cframes = task.get('compact_frames')
        if cframes is not None and idx < len(cframes) and cframes[idx] is not None:
            return cframes[idx]
        data = json.dumps(self._compact_event(event), ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        frame = f"id: {event['id']}\ndata: {data}\n\n".encode()
        if cframes is not None and idx < len(cframes):
            cframes[idx] = frame
        return frame

    def full_frame_for(self, task, idx, event):
        frames = task.get('event_frames')
        if frames is not None and idx < len(frames) and frames[idx] is not None:
            return frames[idx]
        data = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        frame = f"id: {event['id']}\ndata: {data}\n\n".encode()
        if frames is not None and idx < len(frames):
            frames[idx] = frame
        return frame

    def datasets(self):
        # Historical registrations remain on disk, but are never default inputs.
        return [public_dataset(d) for d in self.imported]

    def resolve(self, dataset_id, snapshot_id=None):
        if not dataset_id or dataset_id in ('13', '20'):
            raise ValueError('请先上传原始数据文件夹，再选择本次 DAT 断面')
        for dataset in self.imported:
            if dataset['id'] == dataset_id:
                if not snapshot_id:
                    raise ValueError('请选择这套数据集的计算时刻或运行断面')
                snapshot = next((s for s in dataset['snapshots'] if s['id'] == snapshot_id), None)
                if snapshot is None:
                    raise ValueError('所选断面不属于这套数据集，请重新选择计算时刻')
                path = self.runtime / snapshot['path']
                if path.is_file() and read_expansion(path):
                    raise ValueError('复制扩展算例已停用，请上传原始 DAT 数据')
                return dataset, snapshot, path
        raise ValueError('未找到所选数据集，请重新导入')

    def import_archive(self, name, data):
        files = archive_files(name, data)
        return self.import_folder([{'path': str(path), 'content': base64.b64encode(content).decode('ascii')}
                                   for path, content in files])

    def import_folder(self, files):
        if not isinstance(files, list) or not 1 <= len(files) <= 500:
            raise ValueError('文件夹必须包含 1～500 个 DAT/XLS/XLSX 文件')
        decoded, seen, total = [], set(), 0
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get('path'), str) or not isinstance(item.get('content'), str):
                raise ValueError('上传文件必须包含 path 和 base64 content')
            path = PurePosixPath(str(item['path']).replace('\\', '/'))
            if path.is_absolute() or not path.parts or any(p in ('..', '.') or p.startswith('.') for p in path.parts) or ':' in str(path):
                raise ValueError('上传文件路径无效')
            if path.suffix.lower() not in ('.dat', '.xls', '.xlsx'):
                raise ValueError('仅导入 DAT 和配套 XLS/XLSX；文档不参与计算')
            if str(path) in seen:
                raise ValueError('上传路径重复')
            seen.add(str(path))
            data = base64.b64decode(item['content'], validate=True)
            total += len(data)
            if total > 32 * 1024**2 or len(data) > 16 * 1024**2:
                raise ValueError('上传总大小限 32 MiB，单文件限 16 MiB')
            if path.suffix.lower() == '.dat' and data.startswith(MARKER.encode('ascii')):
                raise ValueError('复制扩展算例已停用，请上传原始两千余节点的 DAT 数据')
            decoded.append((path, data))
        if not any(p.suffix.lower()=='.dat' for p,_ in decoded):
            raise ValueError('文件夹中没有 DAT 潮流文件')
        roots = {p.parts[0] for p,_ in decoded if len(p.parts) > 1}
        if len(roots) > 1 or (roots and any(len(p.parts) == 1 for p,_ in decoded)):
            raise ValueError('一次只能上传一个数据集文件夹，请保留共同的顶层目录')
        folder_name = next(iter(roots), '上传数据集')
        folder_id = uuid.uuid4().hex
        root = self.runtime / 'uploads' / folder_id
        root.mkdir(parents=True)
        snapshots = []
        file_list = [{'path': str(p), 'size_bytes': len(data),
                      'sha256': hashlib.sha256(data).hexdigest(),
                      **file_metadata(p)} for p, data in decoded]
        try:
            for relative, data in decoded:
                target = root / str(relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                if target.suffix.lower() == '.dat':
                    _, buses, branches, _, model_parse_ms = parse_model(target)
                    if not buses or not branches:
                        raise ValueError(f'{relative.name} 没有可计算的节点或支路')
                    snapshots.append({'id': f'snapshot-{uuid.uuid4().hex}', 'filename': relative.name,
                                      **snapshot_metadata(relative.name), 'relative_path': str(relative),
                                      'bus_count': len(buses), 'branch_count': len(branches),
                                      'model_parse_ms': model_parse_ms,
                                      'path': str(target.relative_to(self.runtime)),
                                      'sha256': hashlib.sha256(data).hexdigest()})
            dataset = finish_dataset({'id': f'upload-{folder_id}', 'label': folder_name, 'folder_name': folder_name,
                                      'builtin': False, 'files': file_list, 'snapshots': snapshots})
            with self.lock:
                registry = self.imported + [dataset]
                temporary = self.registry_path.with_suffix('.tmp')
                temporary.write_text(json.dumps(registry, ensure_ascii=False, indent=2)+'\n')
                temporary.replace(self.registry_path)
                self.imported = registry
        except Exception:
            shutil.rmtree(root)
            raise
        return public_dataset(dataset)

    def create(self, dataset_id, algorithm, snapshot_id=None):
        from .core import ALGORITHMS
        if algorithm not in ALGORITHMS:
            raise ValueError('请选择支持的潮流算法')
        dataset, snapshot, source = self.resolve(dataset_id, snapshot_id)
        if not source.is_file():
            raise ValueError('数据文件不存在')
        task_id = uuid.uuid4().hex
        task = {'id': task_id, 'dataset_id': dataset_id, 'dataset_name': dataset['label'],
                'snapshot_id': snapshot['id'], 'snapshot_time': snapshot['time'], 'snapshot_label': snapshot['label'],
                'dataset_file_count': len(dataset['files']), 'reference_file_count': sum(f['usage']=='reference_only' for f in dataset['files']),
                'algorithm': algorithm, 'status': 'queued', 'bus_count_hint': int(snapshot.get('bus_count') or 0),
                'snapshot_sha256': snapshot.get('sha256'),
                'events': [], 'event_frames': [], 'compact_frames': [],
                'condition': threading.Condition(), 'result': None,
                'result_binary': None, 'result_summary': None,
                'started': time.perf_counter()}
        with self.lock:
            self.jobs[task_id] = task
        self.emit(task, 'log', {'message': '任务已创建，等待求解器', 'status': 'queued'})
        self.emit(task, 'log', {'message': f"数据集：{dataset['label']}；计算时刻／断面：{snapshot['label']}；输入 DAT：{snapshot['filename']}"})
        if task['reference_file_count']:
            self.emit(task, 'log', {'message': f"同一数据集的 {task['reference_file_count']} 份 Excel 已按原字节保存，当前未接入求解模型；网架、断面和微网设备均取自所选 DAT"})
        self.executor.submit(self._work, task, source, f"{dataset['label']} · {snapshot['label']}", False)
        return task

    def emit(self, task, kind, data):
        with task['condition']:
            if kind in ('completed', 'failed'):
                task['status'] = kind
            event = {'id': len(task['events'])+1, 'type': kind,
                     'timestamp': datetime.now(timezone.utc).isoformat(),
                     'elapsed_ms': (time.perf_counter()-task['started'])*1000, **data}
            large = task.get('bus_count_hint', 0) > 15000
            if large and kind in ('network', 'iteration'):
                # Defer huge multi-megabyte full JSON serialization so compact WebGL SSE streams immediately.
                task['event_frames'].append(None)
                cdata = json.dumps(self._compact_event(event), ensure_ascii=False, allow_nan=False, separators=(',', ':'))
                task['compact_frames'].append(f"id: {event['id']}\ndata: {cdata}\n\n".encode())
            else:
                encoded = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
                frame = f"id: {event['id']}\ndata: {encoded}\n\n".encode()
                task['event_frames'].append(frame)
                task['compact_frames'].append(None if kind in ('network', 'iteration') else frame)
            task['events'].append(event)
            task['condition'].notify_all()

    def _work(self, task, source, label, builtin):
        work_started = time.perf_counter()
        task['status'] = 'running'
        deferred_result_write = None
        try:
            with self.lock:
                cached_coords = self.preview_coords.get(task.get('snapshot_sha256'))
            result = run_case(
                source, task['algorithm'], lambda k, d: self.emit(task, k, d), label, builtin,
                prepared_layout=cached_coords, cache_dir=self.layout_cache_dir,
            )
            calculation_done = time.perf_counter()
            result['run'].update(task_id=task['id'], **{k:task[k] for k in (
                'dataset_id', 'dataset_name', 'snapshot_id', 'snapshot_time', 'snapshot_label',
                'dataset_file_count', 'reference_file_count')}, excel_integrated=False)
            task_dir = self.runtime / 'runs' / task['id']
            task_dir.mkdir(parents=True, exist_ok=True)
            is_large = result['scenario']['bus_count'] > 20000
            if not is_large:
                (task_dir / 'result.json').write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':'))+'\n')
            else:
                deferred_result_write = (task_dir / 'result.json', result)
            ready = time.perf_counter()
            task['timing'] = {'queue_ms': (work_started-task['started'])*1000,
                              'execution_ms': (calculation_done-work_started)*1000,
                              'persistence_ms': (ready-calculation_done)*1000,
                              'ready_ms': (ready-task['started'])*1000}
            (task_dir / 'timing.json').write_text(json.dumps(task['timing'])+'\n')
            task['result'] = result
            self.emit(task, 'completed', {'run': self.result(task)['run'], 'message': '本次真实计算结果已就绪'})
        except Exception as error:
            self.emit(task, 'failed', {'message': f'计算失败：{error}', 'error': str(error)})
        finally:
            task_dir = self.runtime / 'runs' / task['id']
            task_dir.mkdir(parents=True, exist_ok=True)
            if deferred_result_write is not None:
                r_path, r_obj = deferred_result_write
                t_p = time.perf_counter()
                r_path.write_text(json.dumps(r_obj, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n')
                if task.get('timing'):
                    task['timing']['persistence_ms'] += (time.perf_counter() - t_p) * 1000
                    (task_dir / 'timing.json').write_text(json.dumps(task['timing']) + '\n')
            with (task_dir / 'events.jsonl').open('wb') as output:
                for idx, ev in enumerate(task['events']):
                    frame = self.full_frame_for(task, idx, ev)
                    output.write(frame[frame.index(b'\n') + len(b'\ndata: '):-1])
            self.prune_completed()

    def prune_completed(self):
        """Bound 100k payloads in memory; retain every result and event on disk."""
        with self.lock:
            resident = [t for t in self.jobs.values() if t['status'] in ('completed','failed') and not t.get('archived')]
            for old in resident[:-self.retained_jobs]:
                self.jobs[old['id']] = {
                    **old, 'result': None, 'result_binary': None, 'result_summary': None,
                    'events': [], 'event_frames': [], 'compact_frames': [], 'archived': True,
                }

    def result_binary(self, task):
        if task.get('result_binary') is not None:
            return task['result_binary']
        res = self.result(task)
        if res is None:
            return None
        packed = pack_result_binary(res, self.events(task))
        if not task.get('archived'):
            task['result_binary'] = packed
        return packed

    def result_summary(self, task):
        if task.get('result_summary') is not None:
            return task['result_summary']
        res = self.result(task)
        if res is None:
            return None
        summary = build_run_summary(res, self.events(task))
        if not task.get('archived'):
            task['result_summary'] = summary
        return summary

    def result_table(self, task, kind, page=0, page_size=100, query='', tie_type='all'):
        res = self.result(task)
        if res is None:
            return None
        return query_run_table(res, kind, page=page, page_size=page_size, query=query, tie_type=tie_type)

    def result_element(self, task, kind, element_id):
        res = self.result(task)
        if res is None:
            return None
        return query_run_element(res, self.events(task), kind, element_id)

    def result(self, task):
        if task.get('archived'):
            result = json.loads((self.runtime/'runs'/task['id']/'result.json').read_text(encoding='utf-8'))
        else:
            result = task['result']
        if result is not None and task.get('timing'):
            return {**result, 'run': {**result['run'], 'service_timing': task['timing']}}
        return result

    def events(self, task):
        if task.get('archived'):
            with (self.runtime/'runs'/task['id']/'events.jsonl').open(encoding='utf-8') as source:
                return [json.loads(line) for line in source]
        return task['events']

    def export_result(self, task):
        return build_export_payload(self.result(task))

    def solve_dat_bytes(self, filename, data, algorithm='partitioned-nr',
                        transformer_base_mva=DEFAULT_TRANSFORMER_BASE_MVA):
        """Synchronous single-file solve: 1 DAT in -> 1 self-contained JSON out."""
        if algorithm not in ALGORITHMS:
            raise ValueError('请选择支持的潮流算法')
        if not data or len(data) > MAX_FILE_BYTES:
            raise ValueError('DAT 文件为空或超过 16 MiB 限制')
        if data.startswith(MARKER.encode('ascii')):
            raise ValueError('复制扩展算例已停用，请上传原始 DAT 数据')
        safe_name = PurePosixPath(str(filename or 'input.dat').replace('\\', '/')).name
        if not safe_name.lower().endswith('.dat'):
            safe_name = f'{safe_name}.dat'

        def _exec():
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / safe_name
                path.write_bytes(data)
                result = run_case(path, algorithm=algorithm, label=safe_name,
                                  transformer_base_mva=transformer_base_mva)
            return build_export_payload(result)

        return self.executor.submit(_exec).result()

    def get(self, task_id):
        with self.lock:
            if task_id not in self.jobs:
                raise KeyError('计算任务不存在或服务已重启')
            return self.jobs[task_id]


def build_export_payload(result):
    """Build one clean, self-contained JSON result file without UI layout bloat."""
    scen = result['scenario']
    bus_by_id = {b['id']: b for b in scen['buses']}
    buses = [{
        'id': b['id'], 'name': b['name'], 'kv': b['kv'], 'type': b['type'],
        'layer': b['layer'], 'voltage_tier': b.get('voltage_tier'),
        'partition_id': b['partition_id'], 'is_boundary': b['is_boundary'],
        'solver_role': b.get('solver_role'),
        'vm_pu': b['vm'], 'va_deg': b['va'],
        'p_mw': b['p'], 'q_mvar': b['q'],
        'load_mw': b['load_mw'], 'load_q_mvar': b['load_q_mvar'], 'sgen_mw': b['sgen_mw'],
    } for b in scen['buses']]

    branches = []
    boundary_ties = []
    for kind, items in (('L', scen['lines']), ('T', scen['trafos'])):
        for e in items:
            a, b = bus_by_id[e['from']], bus_by_id[e['to']]
            row = {
                'kind': kind, 'id': e['id'], 'name': e['name'],
                'from': e['from'], 'to': e['to'],
                'from_name': a['name'], 'from_kv': a['kv'],
                'to_name': b['name'], 'to_kv': b['kv'],
                'rate_mva': e['rate_mva'], 'r_pu': e['r_pu'], 'x_pu': e['x_pu'],
                'tap': e['tap'], 'p_from_mw': e['p'], 'q_from_mvar': e['q'],
                'p_to_mw': e['p_to'], 'q_to_mvar': e['q_to'],
                'current_loading_percent': e['loading'],
                'apparent_power_loading_percent': e.get('apparent_power_loading_percent'),
                'is_cut_edge': e['is_cut_edge'],
            }
            branches.append(row)
            if a['partition_id'] != b['partition_id']:
                tie_cat = ('dist-mg' if ('microgrid' in (a['layer'], b['layer']))
                           else 'main-dist' if (a['partition_id'] is None or b['partition_id'] is None)
                           else 'dist-dist')
                boundary_ties.append({
                    'kind': kind, 'id': e['id'], 'name': e['name'],
                    'from': e['from'], 'to': e['to'],
                    'from_name': a['name'], 'from_kv': a['kv'],
                    'to_name': b['name'], 'to_kv': b['kv'],
                    'from_partition_id': a['partition_id'], 'to_partition_id': b['partition_id'],
                    'tie_category': tie_cat,
                    'p_from_mw': e['p'], 'q_from_mvar': e['q'],
                    'current_loading_percent': e['loading'],
                })

    boundary_nodes = [{
        'id': b['id'], 'name': b['name'], 'kv': b['kv'], 'type': b['type'],
        'layer': b['layer'], 'partition_id': b['partition_id'],
        'neighbor_partition_ids': b.get('neighbor_partition_ids', []),
        'has_main_interface': b.get('has_main_interface', False),
        'tie_count': len(b.get('interface_ids', [])),
        'vm_pu': b['vm'], 'va_deg': b['va'],
    } for b in scen['buses'] if b.get('interface_ids')]

    partitions = [{
        'id': p['id'], 'display_name': p['display_name'],
        'subsystem_type': p.get('subsystem_type', 'distribution'),
        'bus_count': len(p.get('internal_buses', [])),
        'boundary_bus_count': len(p.get('boundary_internal_buses', p.get('boundary_buses', []))),
        'neighbor_partition_ids': p.get('neighbor_partition_ids', []),
        'has_main_interface': p.get('has_main_interface', False),
        'converged': p.get('converged'),
        'max_equation_residual_mva': p.get('max_equation_residual_mva'),
        'iterations': p.get('iterations'),
        'solve_mode': p.get('solve_mode'),
    } for p in scen['partitions']]

    return {
        'schema_version': '1.0',
        'run': result['run'],
        'summary': {
            'label': scen['label'],
            'base_mva': scen['base_mva'],
            'bus_count': scen['bus_count'],
            'line_count': scen['line_count'],
            'trafo_count': scen['trafo_count'],
            'load_mw': scen['load_mw'],
            'sgen_mw': scen['sgen_mw'],
            'layers': scen['layers'],
            'loading_summary': scen.get('loading_summary', {}),
            **scen['summary'],
        },
        'voltage_levels': scen.get('voltage_levels', []),
        'transformer_voltage_pairs': scen.get('transformer_voltage_pairs', []),
        'buses': buses,
        'branches': branches,
        'partitions': partitions,
        'boundary_nodes': boundary_nodes,
        'boundary_ties': boundary_ties,
        'microgrids': scen.get('microgrids', []),
    }
