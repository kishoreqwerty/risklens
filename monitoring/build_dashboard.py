"""Generate monitoring/grafana/dashboards/risklens.json (run after changing panels):

    python3 monitoring/build_dashboard.py
"""

import json
from pathlib import Path

DS = {"type": "prometheus", "uid": "risklens-prometheus"}
panels = []
cursor = {"x": 0, "y": 0, "h": 0}


def _newline():
    if cursor["x"]:
        cursor["y"] += cursor["h"]
        cursor["x"] = cursor["h"] = 0


def row(title):
    _newline()
    panels.append({"type": "row", "title": title, "collapsed": False, "id": len(panels) + 1, "panels": [],
                   "gridPos": {"h": 1, "w": 24, "x": 0, "y": cursor["y"]}})
    cursor["y"] += 1


def panel(title, exprs, kind="timeseries", w=8, h=8, unit=None, description=None):
    if cursor["x"] + w > 24:
        _newline()
    item = {"type": kind, "title": title, "datasource": DS, "id": len(panels) + 1,
            "gridPos": {"h": h, "w": w, "x": cursor["x"], "y": cursor["y"]},
            "targets": [{"datasource": DS, "expr": expr, "legendFormat": legend, "refId": chr(65 + i)}
                        for i, (expr, legend) in enumerate(exprs)],
            "fieldConfig": {"defaults": {"unit": unit} if unit else {}, "overrides": []}, "options": {}}
    if description:
        item["description"] = description
    panels.append(item)
    cursor["x"] += w
    cursor["h"] = max(cursor["h"], h)


def text(title, content, h=5):
    _newline()
    panels.append({"type": "text", "title": title, "id": len(panels) + 1,
                   "gridPos": {"h": h, "w": 24, "x": 0, "y": cursor["y"]},
                   "options": {"mode": "markdown", "content": content}})
    cursor["y"] += h


text("How to read this dashboard", (
    "Synthetic data, local development system. Counters and histograms describe each process **since it started**; "
    "job, outbox and token *gauges* are read from the job database at scrape time. **Fake-provider** runs are "
    "deterministic test output: their tokens are estimates and their completions say nothing about model quality. "
    "Live usage is shown separately: *reported* provider usage, *conservative* full-reservation charges and "
    "*historical carry-over* in the live ledger. Estimated cost appears only when prices are configured. "
    "Labels never contain merchant, account, case or job IDs."))
row("Services")
panel("Scrape targets up", [("up", "{{job}}")], kind="stat", w=24, h=4)
row("API")
panel("Requests by route", [("sum by (route, status_class) (rate(risklens_http_requests_total[5m]))",
                             "{{route}} {{status_class}}")], unit="reqps")
panel("Error ratio (5xx)", [(("sum(rate(risklens_http_requests_total{status_class=\"5xx\"}[5m])) / "
                             "clamp_min(sum(rate(risklens_http_requests_total[5m])), 1e-9)"), "5xx share")],
      unit="percentunit")
panel("Latency p95 by route", [(("histogram_quantile(0.95, sum by (le, route) "
                                "(rate(risklens_http_request_duration_seconds_bucket[5m])))"), "{{route}}")], unit="s")
row("Decisions and feature fallbacks")
panel("Decisions", [("sum by (decision) (rate(risklens_decisions_total[5m]))", "{{decision}}")], w=12, unit="ops")
panel("Model fallbacks by reason", [(("sum by (model_status, fallback_reason) (rate(risklens_decisions_total"
                                     "{fallback_reason!=\"none\"}[15m]))"), "{{model_status}} {{fallback_reason}}")],
      w=12, unit="ops", description="Rule-only decisions and why the model did not score (MODEL_NOT_CONFIGURED "
                                    "is the default rules-only setup).")
row("Outbox and Kafka")
panel("Pending outbox events", [("risklens_outbox_pending_events", "{{event_type}}")])
panel("Oldest pending event age", [("risklens_outbox_oldest_pending_age_seconds", "{{event_type}}")], unit="s")
panel("Publication failures", [("sum by (event_type) (rate(risklens_outbox_publish_failures_total[5m]))",
                                 "{{event_type}}"), ("sum(rate(risklens_outbox_batch_errors_total[5m]))", "batch errors"),
                                ("risklens_outbox_retrying_events", "retrying {{event_type}}")])
panel("Consumer lag", [("risklens_consumer_lag_messages", "{{consumer}}")], w=12)
panel("Consumer messages", [("sum by (consumer, result) (rate(risklens_consumer_messages_total[5m]))",
                             "{{consumer}} {{result}}")], w=12, unit="ops")
row("Investigations")
panel("Queue (queued / running)", [("sum by (kind, status) (risklens_investigation_jobs{status=~\"queued|running\"})",
                                    "{{kind}} {{status}}")])
panel("Oldest queued job age", [("risklens_investigation_queue_oldest_age_seconds", "{{kind}}")], unit="s")
panel("Version mismatches", [("risklens_investigation_version_mismatch_jobs", "{{state}}"),
                             ("increase(risklens_investigation_jobs_refused_total[1h])", "refused by a worker (1h)")],
      description="waiting: queued jobs requested for versions other than this API's; executed: finished jobs that "
                  "ran with versions other than those requested (an outdated worker).")
panel("Job outcomes by provider class", [(("sum by (provider_class, status) (risklens_investigation_jobs"
                                          "{status=~\"completed|incomplete|failed\"})"), "{{provider_class}} {{status}}")],
      kind="bargauge", w=12)
panel("Execution duration p50 / p95", [
    ("histogram_quantile(0.5, sum by (le, provider_class) (rate(risklens_investigation_duration_seconds_bucket[15m])))",
     "p50 {{provider_class}}"),
    ("histogram_quantile(0.95, sum by (le, provider_class) (rate(risklens_investigation_duration_seconds_bucket[15m])))",
     "p95 {{provider_class}}")], w=12, unit="s")
row("Provider usage, ledger and cost")
panel("Tokens recorded per call (job database)", [(("sum by (provider_class, direction, basis) "
                                                   "(risklens_provider_tokens_recorded)"),
                                                   "{{provider_class}} {{direction}} ({{basis}})")],
      kind="bargauge", description="Fake-provider tokens are estimates (len/4). Test cleanup can remove rows; the "
                                   "live ledger is authoritative for paid usage.")
panel("Live ledger charged tokens by basis", [("risklens_live_ledger_charged_tokens", "{{basis}}"),
                                              ("risklens_live_ledger_reserved_tokens", "reserved")], kind="bargauge",
      description="Only a worker with a live provider exports these. reported_usage: provider-reported; "
                  "conservative_charges: full reservations for ambiguous outcomes; historical_carryover: spending "
                  "recorded before the ledger existed.")
panel("Live ledger remaining / limit", [("risklens_live_ledger_remaining_tokens", "remaining"),
                                        ("risklens_live_ledger_limit_tokens", "limit"),
                                        ("risklens_live_ledger_up", "ledger up")], kind="stat")
panel("Estimated cost (live, configured prices)", [("risklens_investigation_estimated_cost_usd", "estimated USD")],
      kind="stat", unit="currencyUSD", description="Absent unless prices are configured; an estimate, not a bill.")
panel("Database metrics readable", [("risklens_metrics_database_up", "job database")], kind="stat")

dashboard = {"uid": "risklens-overview", "title": "RiskLens operations", "tags": ["risklens"], "timezone": "utc",
             "schemaVersion": 39, "version": 1, "editable": False, "refresh": "30s",
             "time": {"from": "now-1h", "to": "now"}, "panels": panels}
out = Path(__file__).resolve().parent / "grafana" / "dashboards" / "risklens.json"
out.write_text(json.dumps(dashboard, indent=2) + "\n")
print(f"{out}: {len(panels)} panels")
