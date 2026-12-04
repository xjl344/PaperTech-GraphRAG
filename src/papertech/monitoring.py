"""Lightweight production monitoring: health checks, SQLite telemetry aggregation, alerts, and Prometheus export."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from .evaluation import linear_quantile
from .settings import settings

DEFAULT_THRESHOLDS = dict(
    max_error_rate=0.05,
    max_citation_error_rate=0.10,
    max_p95_seconds=30.0,
    max_trace_pending=50,
    max_provider_error_rate=0.10,
)


def _open_ro(path):
    if not path.exists():
        return None
    conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def health_check(root, cfg=None, check_neo4j=True):
    """Inspect local audit DB, LangSmith outbox, billing blocks, and optional Neo4j connectivity."""
    root = Path(root)
    cfg = settings(root) if cfg is None else cfg
    components = {}
    rag_db = root / 'data/rag.sqlite3'
    trace_db = root / 'data/live-traces.sqlite3'

    # 1. SQLite audit database + billing blocks
    blocks = []
    if rag_db.exists():
        try:
            conn = _open_ro(rag_db)
            try:
                req_count = conn.execute('SELECT count(*) FROM requests').fetchone()[0]
                blocks = [dict(r) for r in conn.execute('SELECT provider, reason, created FROM blocks')]
                components['audit_db'] = dict(status='ok', requests_total=req_count, billing_blocks=len(blocks))
            finally:
                conn.close()
        except Exception as exc:
            components['audit_db'] = dict(status='error', error=type(exc).__name__)
    else:
        components['audit_db'] = dict(status='not_initialized', requests_total=0, billing_blocks=0)

    # 2. LangSmith live trace outbox
    if trace_db.exists():
        try:
            conn = _open_ro(trace_db)
            try:
                rows = conn.execute('SELECT status, count(*) AS cnt FROM events GROUP BY status').fetchall()
                counts = {r['status']: r['cnt'] for r in rows}
                pending = counts.get('pending', 0)
                components['trace_outbox'] = dict(
                    status='degraded' if pending > DEFAULT_THRESHOLDS['max_trace_pending'] else 'ok',
                    pending=pending, sent=counts.get('sent', 0),
                )
            finally:
                conn.close()
        except Exception as exc:
            components['trace_outbox'] = dict(status='error', error=type(exc).__name__)
    else:
        components['trace_outbox'] = dict(status='not_initialized', pending=0, sent=0)

    # 3. Neo4j connectivity (optional in offline/CI checks)
    if check_neo4j:
        if not cfg.get('NEO4J_URI') or not cfg.get('NEO4J_PASSWORD'):
            components['neo4j'] = dict(status='not_configured')
        else:
            try:
                from neo4j import GraphDatabase
                driver = GraphDatabase.driver(cfg['NEO4J_URI'], auth=(cfg.get('NEO4J_USER') or 'neo4j', cfg['NEO4J_PASSWORD']),
                                              connection_timeout=3)
                try:
                    with driver.session() as session:
                        row = session.run(
                            'MATCH (c:Chunk) RETURN count(c) AS chunks, count(DISTINCT c.paper_id) AS papers'
                        ).single()
                        indexes = [dict(name=r['name'], state=r['state'])
                                   for r in session.run('SHOW INDEXES YIELD name, state')]
                    online = all(idx.get('state') == 'ONLINE' for idx in indexes) if indexes else True
                    components['neo4j'] = dict(
                        status='ok' if online else 'degraded',
                        chunks=int(row['chunks']) if row else 0,
                        papers=int(row['papers']) if row else 0,
                        indexes_online=online,
                    )
                finally:
                    driver.close()
            except Exception as exc:
                components['neo4j'] = dict(status='unhealthy', error=type(exc).__name__)
    else:
        components['neo4j'] = dict(status='skipped')

    # Overall status
    statuses = [c.get('status') for c in components.values()]
    if 'unhealthy' in statuses or 'error' in statuses:
        overall = 'unhealthy'
    elif 'degraded' in statuses or blocks:
        overall = 'degraded'
    else:
        overall = 'healthy'

    return dict(
        status=overall,
        checked_at=datetime.now(timezone.utc).isoformat(),
        billing_blocks=blocks,
        components=components,
    )


def collect_metrics(root, window_hours=24):
    """Aggregate request, latency, provider, token, and trace outbox metrics from local SQLite ledgers."""
    root = Path(root)
    rag_db = root / 'data/rag.sqlite3'
    trace_db = root / 'data/live-traces.sqlite3'
    cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours) if window_hours and window_hours > 0 else None

    statuses = Counter()
    wall_seconds = []
    stage_durations = {}
    provider_stats = {}
    total_prompt_tokens = 0
    total_completion_tokens = 0
    window_req_ids = set()

    conn = _open_ro(rag_db)
    if conn is not None:
        try:
            for row in conn.execute('SELECT id, started, finished, question, status FROM requests'):
                q = row['question'] or ''
                # Exclude internal metadata/warmup synthetic records from user request KPIs.
                if q.startswith('[') and q.endswith(']'):
                    continue
                st_dt = _parse_iso(row['started'])
                if cutoff is not None and (st_dt is None or st_dt < cutoff):
                    continue
                window_req_ids.add(row['id'])
                statuses[row['status'] or 'unknown'] += 1
                fin_dt = _parse_iso(row['finished'])
                if st_dt and fin_dt:
                    elapsed = (fin_dt - st_dt).total_seconds()
                    if elapsed >= 0:
                        wall_seconds.append(elapsed)

            if window_req_ids:
                for row in conn.execute('SELECT request_id, name, seconds FROM stages WHERE seconds IS NOT NULL'):
                    if row['request_id'] not in window_req_ids:
                        continue
                    stage_durations.setdefault(row['name'], []).append(float(row['seconds']))

                for row in conn.execute('SELECT request_id, provider, status, seconds, usage FROM calls'):
                    if row['request_id'] not in window_req_ids:
                        continue
                    prov = row['provider'] or 'unknown'
                    p = provider_stats.setdefault(prov, dict(calls=0, errors=0, prompt_tokens=0, completion_tokens=0, latencies=[]))
                    p['calls'] += 1
                    if row['status'] not in ('ok', 'usage_unknown'):
                        p['errors'] += 1
                    if row['seconds'] is not None:
                        p['latencies'].append(float(row['seconds']))
                    if row['usage']:
                        try:
                            usage = json.loads(row['usage'])
                            pt = int(usage.get('prompt_tokens') or usage.get('input_tokens') or 0)
                            ct = int(usage.get('completion_tokens') or usage.get('output_tokens') or 0)
                            p['prompt_tokens'] += pt
                            p['completion_tokens'] += ct
                            total_prompt_tokens += pt
                            total_completion_tokens += ct
                        except (ValueError, TypeError):
                            pass
        finally:
            conn.close()

    trace_pending = 0
    trace_sent = 0
    tconn = _open_ro(trace_db)
    if tconn is not None:
        try:
            for row in tconn.execute('SELECT status, count(*) AS cnt FROM events GROUP BY status'):
                if row['status'] == 'pending':
                    trace_pending = int(row['cnt'])
                elif row['status'] == 'sent':
                    trace_sent = int(row['cnt'])
        finally:
            tconn.close()

    total_requests = sum(statuses.values())
    error_count = statuses.get('error', 0)
    citation_error_count = statuses.get('citation_error', 0)

    stage_summary = {}
    for name, vals in sorted(stage_durations.items()):
        stage_summary[name] = dict(
            count=len(vals),
            p50=round(linear_quantile(vals, 0.5), 4),
            p95=round(linear_quantile(vals, 0.95), 4),
        )

    provider_summary = {}
    for prov, p in sorted(provider_stats.items()):
        lats = p['latencies']
        provider_summary[prov] = dict(
            calls=p['calls'],
            errors=p['errors'],
            error_rate=round(p['errors'] / p['calls'], 4) if p['calls'] else 0.0,
            prompt_tokens=p['prompt_tokens'],
            completion_tokens=p['completion_tokens'],
            p50=round(linear_quantile(lats, 0.5), 4) if lats else None,
            p95=round(linear_quantile(lats, 0.95), 4) if lats else None,
        )

    return dict(
        window_hours=window_hours,
        requests_total=total_requests,
        statuses=dict(statuses),
        error_rate=round(error_count / total_requests, 4) if total_requests else 0.0,
        citation_error_rate=round(citation_error_count / total_requests, 4) if total_requests else 0.0,
        wall_p50=round(linear_quantile(wall_seconds, 0.5), 4) if wall_seconds else None,
        wall_p95=round(linear_quantile(wall_seconds, 0.95), 4) if wall_seconds else None,
        stages=stage_summary,
        providers=provider_summary,
        tokens=dict(
            prompt=total_prompt_tokens,
            completion=total_completion_tokens,
            total=total_prompt_tokens + total_completion_tokens,
        ),
        trace_outbox=dict(pending=trace_pending, sent=trace_sent),
    )


def evaluate_alerts(health, metrics, thresholds=None):
    """Evaluate deterministic alerting rules from health + metrics snapshots."""
    rules = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        rules.update(thresholds)
    alerts = []

    neo = (health.get('components') or {}).get('neo4j') or {}
    if neo.get('status') in ('unhealthy', 'degraded'):
        alerts.append(dict(severity='critical', code='neo4j_unhealthy',
                           message=f"Neo4j 状态异常：{neo.get('status')} ({neo.get('error', 'index_not_online')})"))

    for blk in health.get('billing_blocks') or []:
        alerts.append(dict(severity='critical', code='provider_billing_blocked',
                           message=f"供应商 {blk['provider']} 已被 402 账单熔断，需人工重置"))

    if metrics.get('requests_total', 0) >= 5:
        if metrics['error_rate'] > rules['max_error_rate']:
            alerts.append(dict(severity='critical', code='high_error_rate',
                               message=f"请求失败率 {metrics['error_rate']*100:.1f}% 超过阈值 {rules['max_error_rate']*100:.1f}%"))
        if metrics['citation_error_rate'] > rules['max_citation_error_rate']:
            alerts.append(dict(severity='warning', code='high_citation_error_rate',
                               message=f"引用校验失败率 {metrics['citation_error_rate']*100:.1f}% 超过阈值 {rules['max_citation_error_rate']*100:.1f}%"))

    if metrics.get('wall_p95') is not None and metrics['wall_p95'] > rules['max_p95_seconds']:
        alerts.append(dict(severity='warning', code='high_p95_latency',
                           message=f"请求 P95 耗时 {metrics['wall_p95']:.2f}s 超过阈值 {rules['max_p95_seconds']:.1f}s"))

    pending = (metrics.get('trace_outbox') or {}).get('pending', 0)
    if pending > rules['max_trace_pending']:
        alerts.append(dict(severity='warning', code='trace_outbox_backlog',
                           message=f"LangSmith Trace 待补传队列积压 {pending} 条（阈值 {rules['max_trace_pending']}）"))

    for prov, p in (metrics.get('providers') or {}).items():
        if p['calls'] >= 5 and p['error_rate'] > rules['max_provider_error_rate']:
            alerts.append(dict(severity='warning', code='provider_high_error_rate',
                               message=f"供应商 {prov} 调用错误率 {p['error_rate']*100:.1f}% 超过阈值"))

    return alerts


def export_prometheus(health, metrics, alerts=None):
    """Render standard Prometheus text exposition format (version 0.0.4)."""
    alerts = evaluate_alerts(health, metrics) if alerts is None else alerts
    lines = [
        '# HELP papertech_up Overall PaperTech health (1=healthy, 0.5=degraded, 0=unhealthy).',
        '# TYPE papertech_up gauge',
        f"papertech_up {1 if health['status'] == 'healthy' else (0.5 if health['status'] == 'degraded' else 0)}",
        '# HELP papertech_neo4j_up Neo4j connectivity status (1=ok, 0=down/unconfigured).',
        '# TYPE papertech_neo4j_up gauge',
        f"papertech_neo4j_up {1 if (health.get('components') or {}).get('neo4j', {}).get('status') == 'ok' else 0}",
        '# HELP papertech_requests_total Request count by terminal status in window.',
        '# TYPE papertech_requests_total gauge',
    ]
    for st, cnt in sorted((metrics.get('statuses') or {}).items()):
        lines.append(f'papertech_requests_total{{status="{st}"}} {cnt}')
    lines.extend([
        '# HELP papertech_error_rate Request error rate in window.',
        '# TYPE papertech_error_rate gauge',
        f"papertech_error_rate {metrics.get('error_rate', 0.0)}",
        '# HELP papertech_citation_error_rate Citation validation failure rate in window.',
        '# TYPE papertech_citation_error_rate gauge',
        f"papertech_citation_error_rate {metrics.get('citation_error_rate', 0.0)}",
        '# HELP papertech_request_wall_seconds Request wall-clock latency quantiles.',
        '# TYPE papertech_request_wall_seconds gauge',
    ])
    if metrics.get('wall_p50') is not None:
        lines.append(f'papertech_request_wall_seconds{{quantile="0.5"}} {metrics["wall_p50"]}')
    if metrics.get('wall_p95') is not None:
        lines.append(f'papertech_request_wall_seconds{{quantile="0.95"}} {metrics["wall_p95"]}')
    lines.extend([
        '# HELP papertech_stage_latency_seconds Workflow stage latency quantiles.',
        '# TYPE papertech_stage_latency_seconds gauge',
    ])
    for name, st_m in sorted((metrics.get('stages') or {}).items()):
        lines.append(f'papertech_stage_latency_seconds{{stage="{name}",quantile="0.5"}} {st_m["p50"]}')
        lines.append(f'papertech_stage_latency_seconds{{stage="{name}",quantile="0.95"}} {st_m["p95"]}')
    lines.extend([
        '# HELP papertech_provider_tokens_total Provider tokens in window.',
        '# TYPE papertech_provider_tokens_total gauge',
        f'papertech_provider_tokens_total{{kind="prompt"}} {(metrics.get("tokens") or {}).get("prompt", 0)}',
        f'papertech_provider_tokens_total{{kind="completion"}} {(metrics.get("tokens") or {}).get("completion", 0)}',
        '# HELP papertech_trace_outbox_pending Pending LangSmith live trace events.',
        '# TYPE papertech_trace_outbox_pending gauge',
        f'papertech_trace_outbox_pending {(metrics.get("trace_outbox") or {}).get("pending", 0)}',
        '# HELP papertech_active_alerts Active monitoring alerts count.',
        '# TYPE papertech_active_alerts gauge',
        f'papertech_active_alerts {len(alerts)}',
    ])
    return '\n'.join(lines) + '\n'
