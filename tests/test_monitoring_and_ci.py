"""Unit tests for production monitoring, alert rules, Prometheus export, and HTTP health/metrics endpoints."""
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request

from papertech.audit import Audit
from papertech.monitoring import collect_metrics, evaluate_alerts, export_prometheus, health_check

ROOT = Path(__file__).resolve().parents[1]


def _load_monitor_script():
    spec = importlib.util.spec_from_file_location('monitor_script', ROOT / 'scripts/monitor.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class MonitoringTests(unittest.TestCase):
    def test_empty_root_is_healthy_with_zero_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            h = health_check(root, cfg={}, check_neo4j=False)
            m = collect_metrics(root, window_hours=24)
            alerts = evaluate_alerts(h, m)
            self.assertEqual(h['status'], 'healthy')
            self.assertEqual(m['requests_total'], 0)
            self.assertEqual(alerts, [])
            prom = export_prometheus(h, m, alerts)
            self.assertIn('papertech_up 1', prom)
            self.assertIn('papertech_active_alerts 0', prom)

    def test_metrics_aggregation_alerts_and_prometheus_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audit = Audit(root, defer_live_flush=True)
            try:
                now_dt = datetime.now(timezone.utc)
                for idx, st in enumerate(('ok', 'ok', 'ok', 'citation_error', 'error', 'ok')):
                    rid = f'req-{idx}'
                    s_ts = (now_dt - timedelta(seconds=50 + idx)).isoformat()
                    f_ts = (now_dt - timedelta(seconds=10 + idx)).isoformat()  # 40s wall -> triggers p95 alert
                    audit.conn.execute('INSERT INTO requests VALUES (?,?,?,?,?,?)',
                                       (rid, s_ts, f_ts, f'question {idx}', st, '{}'))
                    audit.conn.execute('INSERT INTO stages VALUES (?,?,?,?,?,?,?,?)',
                                       (f'st-{idx}', rid, 'retrieve', s_ts, f_ts, 0.5 + idx * 0.1, 'ok', '{}'))
                    audit.conn.execute('INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                                       (f'c-{idx}', rid, 'deepseek', 1, s_ts, f_ts, 2.0,
                                        'http_500' if st == 'error' else 'ok',
                                        500 if st == 'error' else 200,
                                        json.dumps(dict(prompt_tokens=100, completion_tokens=50)), None))
                # Synthetic metadata record must be excluded from user request KPIs
                audit.conn.execute('INSERT INTO requests VALUES (?,?,?,?,?,?)',
                                   ('meta-1', now_dt.isoformat(), now_dt.isoformat(), '[gpu warmup]', 'completed', '{}'))
                audit.block('deepseek')
                audit.conn.commit()
            finally:
                audit.close()

            h = health_check(root, cfg={}, check_neo4j=False)
            m = collect_metrics(root, window_hours=24)
            alerts = evaluate_alerts(h, m)
            codes = {a['code'] for a in alerts}
            self.assertEqual(h['status'], 'degraded')
            self.assertEqual(m['requests_total'], 6)
            self.assertEqual(m['statuses']['ok'], 4)
            self.assertEqual(m['statuses']['citation_error'], 1)
            self.assertEqual(m['statuses']['error'], 1)
            self.assertEqual(m['tokens']['prompt'], 600)
            self.assertEqual(m['tokens']['completion'], 300)
            self.assertIn('provider_billing_blocked', codes)
            self.assertIn('high_error_rate', codes)
            self.assertIn('high_citation_error_rate', codes)
            self.assertIn('high_p95_latency', codes)
            prom = export_prometheus(h, m, alerts)
            self.assertIn('papertech_requests_total{status="ok"} 4', prom)
            self.assertIn('papertech_stage_latency_seconds{stage="retrieve",quantile="0.5"}', prom)
            self.assertIn('papertech_provider_tokens_total{kind="prompt"} 600', prom)

    def test_monitor_http_endpoints(self):
        mod = _load_monitor_script()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = ThreadingHTTPServer(('127.0.0.1', 0), mod.make_handler(root, window_hours=24, check_neo4j=False))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode('utf-8'))
                    self.assertEqual(body['status'], 'healthy')
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/metrics', timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    text = resp.read().decode('utf-8')
                    self.assertIn('papertech_up 1', text)
            finally:
                server.shutdown()
                server.server_close()

    def test_load_benchmark_accepts_lf_checkout_of_crlf_frozen_hash_but_rejects_edits(self):
        import hashlib
        from papertech.evaluation_datasets import load_benchmark
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / 'artifacts/eval/stage-4/benchmark-test-eol'
            bdir.mkdir(parents=True)
            crlf_bytes = b'{\r\n  "version": "benchmark-test-eol",\r\n  "cases": []\r\n}\r\n'
            lf_bytes = crlf_bytes.replace(b'\r\n', b'\n')
            expected = hashlib.sha256(crlf_bytes).hexdigest()
            (bdir / 'benchmark.json').write_bytes(lf_bytes)
            (bdir / 'benchmark.sha256').write_text(expected + '\n', encoding='utf-8')
            bench, digest, _ = load_benchmark(root, 'benchmark-test-eol')
            self.assertEqual(bench['version'], 'benchmark-test-eol')
            self.assertEqual(digest, expected)
            # Real content modification must still raise benchmark_modified
            (bdir / 'benchmark.json').write_bytes(lf_bytes.replace(b'[]', b'[1]'))
            with self.assertRaisesRegex(ValueError, 'benchmark_modified'):
                load_benchmark(root, 'benchmark-test-eol')


if __name__ == '__main__':
    unittest.main()
