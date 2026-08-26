#!/usr/bin/env python3
"""capture-proxy: 透明流式转发 + 记录 agent 请求关键字段与响应字段。

用法: python3 capture-proxy.py <listen_port> <target_host> <target_port>
例:   python3 capture-proxy.py 15799 127.0.0.1 15721
日志: /home/xuefeiz2/deploy/vllm-profiling/capture_<port>.jsonl
"""
import http.client
import http.server
import json
import sys

LISTEN_PORT = int(sys.argv[1])
TARGET_HOST = sys.argv[2]
TARGET_PORT = int(sys.argv[3])
LOG = f"/home/xuefeiz2/deploy/vllm-profiling/capture_{LISTEN_PORT}.jsonl"


def record(rec):
    try:
        with open(LOG, 'a') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _forward(self, body):
        rec = {'path': self.path, 'method': self.command}
        try:
            j = json.loads(body or b'{}')
            msgs = j.get('messages') or []
            rec.update({
                'model': j.get('model'),
                'max_tokens': j.get('max_tokens'),
                'max_completion_tokens': j.get('max_completion_tokens'),
                'max_output_tokens': j.get('max_output_tokens'),
                'stream': j.get('stream'),
                'msg_count': len(msgs),
                'reasoning_roundtrip': any(
                    (m.get('reasoning_content') or m.get('reasoning'))
                    for m in msgs if isinstance(m, dict)
                ),
                'has_tools': bool(j.get('tools')),
                'body_keys': sorted(j.keys()),
            })
        except Exception:
            if body:
                rec['raw_head'] = body[:200].decode('utf-8', 'replace')

        hdrs = {k: v for k, v in self.headers.items()
                if k.lower() not in ('host', 'content-length', 'connection', 'transfer-encoding')}
        hdrs['host'] = f'{TARGET_HOST}:{TARGET_PORT}'
        try:
            conn = http.client.HTTPConnection(TARGET_HOST, TARGET_PORT, timeout=3600)
            conn.request(self.command, self.path, body=body, headers=hdrs)
            resp = conn.getresponse()
        except Exception as e:
            record({**rec, 'error': str(e)})
            try:
                self.send_response(502)
                self.end_headers()
            except Exception:
                pass
            return

        rec['status'] = resp.status
        try:
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in ('transfer-encoding', 'connection', 'content-length'):
                    continue
                self.send_header(k, v)
            self.send_header('Connection', 'close')
            self.end_headers()
        except Exception:
            pass

        fields = set()
        events = {}
        try:
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except Exception:
                    break
                for line in chunk.decode('utf-8', 'replace').splitlines():
                    line = line.strip()
                    if not line.startswith('data:'):
                        continue
                    try:
                        d = json.loads(line[5:])
                    except Exception:
                        continue
                    t = d.get('type')
                    if t:
                        events[t] = events.get(t, 0) + 1
                    ch = d.get('choices') or []
                    if ch and isinstance(ch[0], dict):
                        delta = ch[0].get('delta')
                        if isinstance(delta, dict):
                            fields.update(delta.keys())
        finally:
            try:
                self.close_connection = True
            except Exception:
                pass
            conn.close()
        rec['sse_events'] = events
        rec['delta_fields'] = sorted(fields)
        record(rec)

    def do_POST(self):
        n = int(self.headers.get('Content-Length', 0) or 0)
        body = self.rfile.read(n) if n else b''
        self._forward(body)

    def do_GET(self):
        self._forward(b'')

    def do_DELETE(self):
        self._forward(b'')


if __name__ == '__main__':
    print(f'capture-proxy {LISTEN_PORT} -> {TARGET_HOST}:{TARGET_PORT}, log {LOG}', flush=True)
    http.server.ThreadingHTTPServer(('127.0.0.1', LISTEN_PORT), Handler).serve_forever()
