"""Monitoring CLI & lightweight HTTP sidecar (/health and /metrics for Docker/Prometheus)."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from papertech.monitoring import collect_metrics, evaluate_alerts, export_prometheus, health_check
from papertech.settings import settings


def make_handler(root, window_hours=24, check_neo4j=True):
    class MonitorHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code, body, content_type):
            data = body.encode('utf-8') if isinstance(body, str) else body
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            cfg = settings(root)
            if self.path in ('/health', '/healthz'):
                h = health_check(root, cfg, check_neo4j=check_neo4j)
                code = 200 if h['status'] in ('healthy', 'degraded') else 503
                self._send(code, json.dumps(h, ensure_ascii=False, indent=2), 'application/json; charset=utf-8')
            elif self.path == '/metrics':
                h = health_check(root, cfg, check_neo4j=check_neo4j)
                m = collect_metrics(root, window_hours=window_hours)
                a = evaluate_alerts(h, m)
                self._send(200, export_prometheus(h, m, a), 'text/plain; version=0.0.4; charset=utf-8')
            elif self.path == '/status':
                h = health_check(root, cfg, check_neo4j=check_neo4j)
                m = collect_metrics(root, window_hours=window_hours)
                a = evaluate_alerts(h, m)
                self._send(200, json.dumps(dict(health=h, metrics=m, alerts=a), ensure_ascii=False, indent=2),
                           'application/json; charset=utf-8')
            else:
                self._send(404, '{"error":"not_found"}', 'application/json; charset=utf-8')

    return MonitorHandler


def main():
    parser = argparse.ArgumentParser(description='PaperTech monitoring CLI and Prometheus/Health HTTP server.')
    parser.add_argument('command', choices=('status', 'health', 'prometheus', 'serve'), default='status', nargs='?')
    parser.add_argument('--window-hours', type=float, default=24.0, help='Metrics lookback window in hours (0 = all time)')
    parser.add_argument('--skip-neo4j', action='store_true', help='Skip live Neo4j connectivity probe')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=9108)
    args = parser.parse_args()

    cfg = settings(ROOT)
    check_neo = not args.skip_neo4j
    if args.command == 'serve':
        server = ThreadingHTTPServer((args.host, args.port), make_handler(ROOT, args.window_hours, check_neo))
        print(f'PaperTech monitor listening on http://{args.host}:{args.port} (/health, /metrics, /status)', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    h = health_check(ROOT, cfg, check_neo4j=check_neo)
    if args.command == 'health':
        print(json.dumps(h, ensure_ascii=False, indent=2))
        return 0 if h['status'] in ('healthy', 'degraded') else 1

    m = collect_metrics(ROOT, window_hours=args.window_hours)
    a = evaluate_alerts(h, m)
    if args.command == 'prometheus':
        print(export_prometheus(h, m, a), end='')
        return 0

    print(json.dumps(dict(health=h, metrics=m, alerts=a), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
