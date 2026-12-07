"""One local HTTP server for the UI, folder uploads, jobs, and SSE logs."""
from __future__ import annotations
import argparse
import base64
from functools import partial
import hashlib
import gzip
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .core import ALGORITHMS, ROOT
from .service import JobService


def _dump_json_bytes(payload, pretty=False):
    if not pretty:
        return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    if isinstance(payload, dict) and (
        len(payload.get('buses') or ()) > 10000 or len(payload.get('branches') or ()) > 10000
    ):
        # For 100k-bus exports, keep one record per line in large arrays so Linux
        # text editors never choke on a 76 MB single line while avoiding 4M-line bloat.
        chunks = ['{\n']
        items = list(payload.items())
        for idx, (key, value) in enumerate(items):
            comma = ',' if idx < len(items) - 1 else ''
            k_json = json.dumps(key, ensure_ascii=False)
            if isinstance(value, list) and len(value) > 200:
                if not value:
                    chunks.append(f'  {k_json}: []{comma}\n')
                else:
                    rows = ',\n    '.join(
                        json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(',', ': '))
                        for row in value
                    )
                    chunks.append(f'  {k_json}: [\n    {rows}\n  ]{comma}\n')
            else:
                v_json = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)
                v_indented = v_json.replace('\n', '\n  ')
                chunks.append(f'  {k_json}: {v_indented}{comma}\n')
        chunks.append('}\n')
        return ''.join(chunks).encode('utf-8')
    return (json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode('utf-8')


class Handler(SimpleHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def end_headers(self):
        if not urlparse(self.path).path.startswith(('/api/', '/health')):
            self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def send_head(self):
        if urlparse(self.path).path in ('/', '/index.html'):
            root = Path(self.directory)
            html = (root / 'index.html').read_text(encoding='utf-8')
            for name in ('styles.css', 'webgl.js', 'trace.js', 'app.js'):
                asset = root / name
                if asset.is_file():
                    version = hashlib.sha256(asset.read_bytes()).hexdigest()[:16]
                    html = html.replace(f'{name}?v=__ASSET_VERSION__', f'{name}?v={version}')
            data = html.encode('utf-8')
            # Always send current HTML, including when the browser has an old page.
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            return BytesIO(data)
        return super().send_head()

    @property
    def service(self):
        return self.server.service

    def _accepts_gzip(self, size_bytes):
        for item in self.headers.get('Accept-Encoding', '').split(','):
            name, *options = item.strip().split(';')
            if name != 'gzip':
                continue
            quality = next((p.strip()[2:] for p in options if p.strip().startswith('q=')), '1')
            try:
                return float(quality) > 0 and size_bytes >= 1024
            except ValueError:
                pass
        return False

    def send_binary(self, code, data, content_type='application/octet-stream'):
        compress = self._accepts_gzip(len(data))
        if compress:
            data = gzip.compress(data, compresslevel=1)
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Vary', 'Accept-Encoding')
        if compress:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, code, payload, filename=None, pretty=False):
        data = _dump_json_bytes(payload, pretty=pretty)
        compress = self._accepts_gzip(len(data))
        if compress:
            data = gzip.compress(data, compresslevel=1)
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Vary', 'Accept-Encoding')
        if filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        if compress:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_body(self, limit=48 * 1024**2):
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= limit:
            self.close_connection = True
            raise ValueError('请求为空或超过上传大小限制')
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError('上传内容不完整，请重新上传')
        return data

    def payload(self):
        return json.loads(self.read_body())

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ('/health', '/api/v1/health'):
                return self.send_json(200, {'status':'ok'})
            if path == '/api/datasets':
                return self.send_json(200, {'datasets':self.service.datasets(), 'algorithms':ALGORITHMS})
            parts = path.strip('/').split('/')
            if len(parts) == 6 and parts[:2] == ['api', 'datasets'] and parts[3] == 'snapshots' and parts[5] == 'preview.bin':
                frame = self.service.preview_snapshot(parts[2], parts[4])
                return self.send_binary(200, frame)
            if len(parts) == 4 and parts[:2] == ['api','runs']:
                task = self.service.get(parts[2])
                query = parse_qs(urlparse(self.path).query)
                if parts[3] == 'events':
                    compact = query.get('compact', ['0'])[0].lower() in ('1', 'true', 'yes')
                    return self.stream(task, compact=compact)
                if parts[3] == 'result':
                    if task['status'] != 'completed':
                        return self.send_json(409, {'status':task['status']})
                    return self.send_json(200, self.service.result(task))
                if parts[3] == 'binary':
                    if task['status'] != 'completed':
                        return self.send_json(409, {'status':task['status']})
                    return self.send_binary(200, self.service.result_binary(task))
                if parts[3] == 'summary':
                    if task['status'] != 'completed':
                        return self.send_json(409, {'status':task['status']})
                    return self.send_json(200, self.service.result_summary(task))
                if parts[3] == 'element':
                    if task['status'] != 'completed':
                        return self.send_json(409, {'status':task['status']})
                    kind = query.get('kind', ['bus'])[0]
                    eid = int(query.get('id', ['0'])[0])
                    return self.send_json(200, self.service.result_element(task, kind, eid))
                if parts[3] == 'table':
                    if task['status'] != 'completed':
                        return self.send_json(409, {'status':task['status']})
                    kind = query.get('kind', ['elements'])[0]
                    page = int(query.get('page', ['0'])[0])
                    page_size = int(query.get('page_size', ['100'])[0])
                    q_txt = query.get('q', [''])[0]
                    tie_type = query.get('tie_type', ['all'])[0]
                    return self.send_json(200, self.service.result_table(task, kind, page, page_size, q_txt, tie_type))
                if parts[3] == 'export':
                    if task['status'] != 'completed':
                        return self.send_json(409, {'status':task['status']})
                    pretty = query.get('pretty', ['1'])[0].lower() not in ('0', 'false', 'no')
                    return self.send_json(200, self.service.export_result(task),
                                          f"powerflow-{task['id']}-result.json", pretty=pretty)
                if parts[3] == 'trace':
                    # A plain HTTP download preserves full structured telemetry,
                    # even if the browser's visible log has been cleared.
                    with task['condition']:
                        snapshot = {'task_id': task['id'], 'status': task['status'], 'events': list(self.service.events(task))}
                    return self.send_json(200, snapshot, f"powerflow-{task['id']}-trace.json", pretty=True)
            if path.startswith('/api/'):
                return self.send_json(404, {'error':'接口不存在'})
            return super().do_GET()
        except KeyError as error:
            self.send_json(404, {'error':str(error)})
        except (ValueError, TypeError) as error:
            self.send_json(400, {'error':str(error)})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            if path == '/api/datasets/import-archive':
                name = parse_qs(urlparse(self.path).query).get('name', [''])[0]
                return self.send_json(201, {'dataset': self.service.import_archive(name, self.read_body(32 * 1024**2))})
            if path == '/api/solve':
                query = parse_qs(urlparse(self.path).query)
                ctype = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                if ctype == 'application/json':
                    body = self.payload()
                    filename = str(body.get('filename') or 'input.dat')
                    raw = base64.b64decode(str(body.get('content_base64') or ''), validate=True)
                    algorithm = str(body.get('algorithm') or 'partitioned-nr')
                    tbase_raw = body.get('transformer_base_mva', 100.0)
                else:
                    filename = query.get('filename', ['input.dat'])[0]
                    raw = self.read_body(16 * 1024**2)
                    algorithm = query.get('algorithm', ['partitioned-nr'])[0]
                    tbase_raw = query.get('transformer_base_mva', ['100'])[0]
                tbase = None if (tbase_raw is None or str(tbase_raw).lower() in ('none', 'system', '')) else float(tbase_raw)
                pretty = query.get('pretty', ['0'])[0].lower() in ('1', 'true', 'yes')
                exported = self.service.solve_dat_bytes(filename, raw, algorithm=algorithm, transformer_base_mva=tbase)
                return self.send_json(200, exported, pretty=pretty)
            payload = self.payload()
            if path == '/api/datasets/import':
                return self.send_json(201, {'dataset':self.service.import_folder(payload.get('files'))})
            if path == '/api/runs':
                task = self.service.create(str(payload.get('dataset_id') or ''), str(payload.get('algorithm','partitioned-nr')),
                                           str(payload.get('snapshot_id') or ''))
                return self.send_json(202, {'task_id':task['id'], 'status':task['status'],
                                            'dataset_id':task['dataset_id'], 'snapshot_id':task['snapshot_id']})
            return self.send_json(404, {'error':'接口不存在'})
        except (ValueError, KeyError, TypeError, UnicodeError) as error:
            self.send_json(400, {'error':str(error)})
        except Exception as error:
            self.send_json(500, {'error':str(error)})

    def stream(self, task, compact=False):
        if task.get('archived'):
            task = {**task, 'events': self.service.events(task), 'event_frames': None, 'compact_frames': None}
        last = self.headers.get('Last-Event-ID','0')
        index = max(0, int(last))
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream; charset=utf-8')
        self.send_header('Cache-Control','no-cache')
        self.send_header('Connection','close')
        self.send_header('X-Accel-Buffering','no')
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                with task['condition']:
                    if index >= len(task['events']) and task['status'] not in ('completed','failed'):
                        task['condition'].wait(timeout=1)
                    events = task['events'][index:]
                    base_idx = index
                for offset, event in enumerate(events):
                    pos = base_idx + offset
                    frame = (self.service.compact_frame_for(task, pos, event)
                             if compact else self.service.full_frame_for(task, pos, event))
                    self.wfile.write(frame)
                    index = event['id']
                self.wfile.write(b': heartbeat\n\n')
                self.wfile.flush()
                if task['status'] in ('completed','failed') and index >= len(task['events']):
                    break
        except (BrokenPipeError, ConnectionResetError):
            pass


def make_server(host='127.0.0.1', port=4173, runtime=None, raw_dir=None):
    server = ThreadingHTTPServer((host,port), partial(Handler, directory=str(ROOT/'web_sjz')))
    server.daemon_threads = True
    server.service = JobService(runtime, raw_dir)
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host',default='127.0.0.1')
    parser.add_argument('--port',type=int,default=4173)
    args = parser.parse_args()
    server = make_server(args.host,args.port)
    print(f'石家庄潮流系统：http://{args.host}:{server.server_port}/',flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.service.executor.shutdown(wait=True)


if __name__ == '__main__':
    main()
