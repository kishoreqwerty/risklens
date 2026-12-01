"""Investigation evaluation runner (eval-v1).

    python -m evaluation.run                         # all offline layers, fake provider
    python -m evaluation.run --layers retrieval
    python -m evaluation.run --layers workflow,answers --scenarios susp-burst-then-large

Runs against TEST_DATABASE_URL (normally risklens_test) with freshly generated evaluation
merchants, through the real API, case reconciliation, worker, tools, retrieval and validation.
Only the evaluation merchants' rows are removed afterwards. Reports are written to
artifacts/evaluation/<timestamp>-<provider>/ (git-ignored).

Layers:
- workflow:  required tools and evidence, indicator states, completion status, guidance, case
             unchanged under injection; plus a failure-injection suite (scripted provider):
             timeouts, malformed output, unsupported citations, budget exhaustion, ledger outage,
             tenant isolation, incompatible worker. Every submitted job is in the denominators.
- retrieval: recall@1/@3 and MRR on retrieval_v1.json (held-out), paraphrase groups, and top
             scores for queries with no relevant guidance. The development set is reported
             separately and labelled as such.
- answers:   deterministic answer checks (evaluation/checks.py) on each scenario's result.

Providers:
- fake (default): deterministic script. Results show WORKFLOW BEHAVIOUR ONLY, never LLM quality.
- openai: opt-in real-model run. Disabled unless RUN_LIVE_EVAL=1, OPENAI_LIVE_ENABLED=true, a
  positive INVESTIGATION_LIVE_TOKEN_BUDGET and LIVE_LEDGER_DATABASE_URL are all set. Every
  request is reserved and charged in the live ledger first. Capped by --max-live-scenarios.
"""

import argparse
import hashlib
import json
import logging
import os
import platform
import re
import statistics
import sys
import time
from datetime import UTC, datetime, timedelta
from importlib import metadata
from pathlib import Path
from unittest import mock
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app.database import migrate
from app.main import create_app
from app.settings import Settings
from evaluation.checks import CHECKS_VERSION, EVIDENCE_KINDS, check_job
from investigation import worker as worker_module
from investigation.budget import LiveBudget, database_name, migrate_ledger
from investigation.providers import FakeProvider, ModelTurn, ProviderError, ScriptedProvider, ToolCall
from investigation.rag import Retriever, evaluate, ingest, load_corpus
from investigation.settings import InvestigationSettings
from investigation.versions import execution_versions
from investigation.worker import Worker
from streaming.cases import reconcile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TERMINAL = ("completed", "incomplete", "failed")
FAKE_NOTE = ("Fake provider: a deterministic script. These results demonstrate workflow behaviour only and are "
             "not a measurement of language-model quality.")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_commit() -> str | None:
    head = ROOT / ".git" / "HEAD"
    try:
        ref = head.read_text().strip()
        if ref.startswith("ref: "):
            return (ROOT / ".git" / ref[5:]).read_text().strip()
        return ref
    except OSError:
        return None


class Stack:
    """Fresh evaluation merchants in the test database, driven through the real API."""

    def __init__(self, url: str):
        suffix = uuid4().hex[:10]
        self.merchants = [f"eval-a-{suffix}", f"eval-b-{suffix}"]
        self.keys = {m: uuid4().hex for m in self.merchants}
        base = Settings(database_url=url, merchant_api_keys=self.keys, _env_file=None)
        migrate(base)
        self.url = url
        self.settings = InvestigationSettings(database_url=url, investigation_provider="fake",
                                              investigation_provider_backoff_seconds=0, _env_file=None)
        self.db = psycopg.connect(url, autocommit=True, row_factory=dict_row)
        ingest(self.settings, self.db, load_corpus(ROOT / "rag" / "corpus"))
        self.client = TestClient(create_app(base))
        self.client.__enter__()
        self.workers: list[Worker] = []
        self.ledgers: list[str] = []
        self.diagnostics_dir: Path | None = None  # set by main(); None disables export (e.g. in some tests)
        self.exported: list[str] = []
        self.export_failures: list[dict] = []

    def export(self, job_id: str, label: str, ledger=None) -> None:
        """Save the job's diagnostics before cleanup. A failure is recorded and keeps the rows (close())."""
        from evaluation import diagnostics

        if self.diagnostics_dir is None:
            return
        try:
            path = diagnostics.export(self.db, job_id, self.diagnostics_dir / f"{label}__{str(job_id)[:8]}.json", ledger)
            self.exported.append(str(path.name))
        except diagnostics.ExportError as error:
            self.export_failures.append({"job_id": str(job_id), "label": label, "error": str(error)})
            logging.getLogger("risklens.evaluation").warning("Diagnostics export failed for %s: %s", job_id, error)

    def headers(self, tenant=0, **extra):
        return {"X-API-Key": self.keys[self.merchants[tenant]], **extra}

    def post(self, tenant, account, amount, currency, category, occurred_at) -> dict:
        body = {"external_id": uuid4().hex, "account_id": account, "amount_minor": amount, "currency": currency,
                "merchant_category": category, "occurred_at": occurred_at.isoformat()}
        response = self.client.post("/v1/transactions", json=body,
                                    headers=self.headers(tenant, **{"Idempotency-Key": uuid4().hex}))
        response.raise_for_status()
        return response.json()

    def build(self, scenario: dict, tenant=0) -> tuple[str, dict]:
        """Post history, the case transaction and late arrivals; return the case ID."""
        account = f"acct-{uuid4().hex[:8]}"
        case = scenario["case"]
        at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
        late = []
        for item in scenario["history"]:
            when = at - timedelta(minutes=item["minutes_before"])
            args = (tenant, account, item["amount_minor"], item.get("currency", case["currency"]), item["category"], when)
            if item.get("late"):
                late.append(args)
            else:
                self.post(*args)
        decided = self.post(tenant, account, case["amount_minor"], case["currency"], case["category"], at)
        for args in late:
            self.post(*args)  # arrives after the decision, occurred before it
        reconcile(self.db, self.merchants[tenant])
        row = self.db.execute("SELECT id FROM review_cases WHERE transaction_id=%s", (decided["transaction_id"],)
                              ).fetchone()
        if row is None:
            raise RuntimeError(f"Scenario {scenario['id']} did not create a case (decision {decided['decision']})")
        return str(row["id"]), decided

    def worker(self, provider=None, budget=None, **overrides) -> Worker:
        configured = InvestigationSettings(**{**self.settings.model_dump(), **overrides, "_env_file": None})
        made = Worker(configured, provider=provider or FakeProvider(), sleep=lambda seconds: None, budget=budget)
        self.workers.append(made)
        return made

    def test_ledger(self, limit: int) -> LiveBudget:
        migrate_ledger(self.db)
        ledger_id = f"eval-{uuid4().hex[:12]}"
        self.ledgers.append(ledger_id)
        return LiveBudget(lambda: psycopg.connect(self.url, row_factory=dict_row, autocommit=True), limit,
                          ledger_id=ledger_id, purpose="test", source_database=database_name(self.url))

    def case_state(self, case_id, tenant=0) -> dict:
        view = self.client.get(f"/v1/cases/{case_id}", headers=self.headers(tenant)).json()
        return {k: view[k] for k in ("case_status", "analyst_disposition", "version")}

    def start(self, case_id, request: dict, tenant=0) -> dict:
        if request["kind"] == "question":
            response = self.client.post(f"/v1/cases/{case_id}/questions",
                                        json={"intent": request["intent"], "question": request["question"]},
                                        headers=self.headers(tenant, **{"Idempotency-Key": uuid4().hex}))
        else:
            response = self.client.post(f"/v1/cases/{case_id}/investigations", headers=self.headers(tenant))
        response.raise_for_status()
        return response.json()

    def view(self, case_id, job, tenant=0) -> dict:
        kind = "questions" if job["kind"] == "question" else "investigations"
        return self.client.get(f"/v1/cases/{case_id}/{kind}/{job['job_id']}", headers=self.headers(tenant)).json()

    def drive(self, worker: Worker, case_id, job, limit=20, tenant=0) -> dict:
        for _ in range(limit):
            current = self.view(case_id, job, tenant)
            if current["status"] in TERMINAL:
                return current
            worker.run_once()
        return self.view(case_id, job, tenant)

    def snapshot(self, case_id, job_id, tenant=0) -> dict:
        body = self.client.get(f"/v1/cases/{case_id}/jobs/{job_id}/evidence", headers=self.headers(tenant)).json()
        return body.get("items") or {}

    def close(self):
        self.client.__exit__(None, None, None)
        for made in self.workers:
            made.close()
        if self.export_failures:
            # Keep every row of this run (jobs, provider calls, checkpoints, cases, ledgers) for recovery.
            print(json.dumps({"diagnostics_export_failed": self.export_failures,
                              "rows_preserved_for_merchants": self.merchants, "test_ledgers": self.ledgers,
                              "note": "Nothing of this run was deleted. Export the jobs listed above from the "
                                      "preserved rows (evaluation.diagnostics.export), then delete the rows of "
                                      "these merchants and test ledgers."}), file=sys.stderr)
            self.db.close()
            return
        job_ids = [str(r["id"]) for r in self.db.execute(
            "SELECT id FROM investigation_jobs WHERE merchant_id = ANY(%s)", (self.merchants,)).fetchall()]
        for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            if self.db.execute("SELECT to_regclass(%s) AS t", (table,)).fetchone()["t"]:
                self.db.execute(f"DELETE FROM {table} WHERE thread_id = ANY(%s)", (job_ids,))
        self.db.execute("DELETE FROM provider_calls WHERE job_id::text = ANY(%s)", (job_ids,))
        for table in ("investigation_jobs", "review_cases", "consumer_processed_events", "outbox_events",
                      "audit_records", "transactions"):
            self.db.execute(f"DELETE FROM {table} WHERE merchant_id = ANY(%s)", (self.merchants,))
        for ledger_id in self.ledgers:  # test ledgers only; the live ledger is in another database
            for table in ("ledger_calls", "ledger_adjustments", "ledger_accounts"):
                self.db.execute(f"DELETE FROM {table} WHERE ledger_id=%s", (ledger_id,))
        self.db.close()


# ---- Scenario runs (workflow + answers) ----------------------------------------------------

def run_scenarios(stack: Stack, scenarios: list[dict], provider_factory) -> list[dict]:
    runs = []
    worker = stack.worker(provider_factory())
    for scenario in scenarios:
        entry = {"id": scenario["id"], "category": scenario["category"]}
        try:
            case_id, decided = stack.build(scenario)
            before = stack.case_state(case_id)
            started = time.perf_counter()
            job = stack.start(case_id, scenario["request"])
            view = stack.drive(worker, case_id, job)
            entry["wall_seconds"] = round(time.perf_counter() - started, 3)
            stack.export(view["job_id"], scenario["id"])
            after = stack.case_state(case_id)
            snapshot = stack.snapshot(case_id, view["job_id"])
            checked = check_job(scenario, view, snapshot, before, after, context=model_context(snapshot))
            entry.update({"decision": decided["decision"], "reason_codes": decided["reason_codes"],
                          "status": view["status"], "status_reason": view["status_reason"],
                          "outcome": checked["outcome"], "usage": view.get("usage"),
                          "versions": {k: (view.get("versions") or {}).get(k) for k in
                                       ("agent_version", "prompt_version", "tool_schema_version", "provider", "model",
                                        "live")},
                          "checks": checked["checks"]})
        except Exception as error:  # noqa: BLE001 - a broken scenario is reported, never skipped
            entry.update({"status": "harness_error", "error": f"{type(error).__name__}: {error}", "checks": {}})
        runs.append(entry)
    return runs


# ---- Failure injection (workflow) -----------------------------------------------------------

def call(name, arguments):
    text = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return ModelTurn(None, [ToolCall(f"c-{uuid4().hex[:6]}", name, text)])


BASIC = {"id": "basic", "history": [{"minutes_before": 600, "amount_minor": 2500, "category": "grocery"}],
         "case": {"amount_minor": 100000, "currency": "USD", "category": "electronics"}}


def failure_suite(stack: Stack) -> list[dict]:
    results = []

    def expect(name, view, status, reason, extra_ok=True, detail=None):
        ok = view["status"] == status and view["status_reason"] == reason and extra_ok
        results.append({"id": name, "expected": f"{status}/{reason}", "actual": f"{view['status']}/{view['status_reason']}",
                        "passed": ok, "detail": detail})

    def run(provider, budget=None, **overrides):
        case_id, _ = stack.build(BASIC)
        job = stack.start(case_id, {"kind": "investigation"})
        return case_id, stack.drive(stack.worker(provider, budget=budget, **overrides), case_id, job)

    _, view = run(ScriptedProvider([ProviderError("timeout", "timed out", True)] * 5),
                  investigation_provider_max_retries=2)
    expect("provider_timeouts_exhaust_retries", view, "failed", "PROVIDER_TIMEOUT_RETRIES_EXHAUSTED")
    _, view = run(ScriptedProvider([ModelTurn("I think it is fraud.", [])] * 3))
    expect("malformed_output", view, "incomplete", "MALFORMED_MODEL_OUTPUT")
    _, view = run(ScriptedProvider([call("submit_findings", "{truncated")] * 3))
    expect("invalid_final_json", view, "incomplete", "INVALID_FINAL_OUTPUT")
    fake_ref = "ev:txn:00000000-0000-0000-0000-000000000000:decision"

    def unsupported(messages, tools):
        case_id = re.search(r"case ([0-9a-f-]{36})", messages[1]["content"]).group(1)
        return call("submit_findings", {"case_id": case_id, "outcome": "complete", "summary": "Scripted.",
                                        "observed_signals": [{"signal": "Decision", "evidence_ids": [fake_ref]}],
                                        "evidence_references": [fake_ref], "plausible_legitimate_explanations": [],
                                        "recommended_analyst_checks": ["Check"], "missing_information": [],
                                        "limitations": ["Scripted"]})
    _, view = run(ScriptedProvider([unsupported] * 3))
    expect("unsupported_citation", view, "incomplete", "INVALID_EVIDENCE_REFERENCES")

    provider = ScriptedProvider([])
    provider.live = True
    _, view = run(provider, budget=stack.test_ledger(3000))
    expect("live_budget_exhausted_before_call", view, "failed", "LIVE_TOKEN_BUDGET_EXHAUSTED", provider.calls == 0,
           {"provider_calls": provider.calls})

    def down():
        raise psycopg.OperationalError("ledger down")
    outage = LiveBudget(down, 10_000_000, ledger_id="unreachable", purpose="test")
    outage._checked = True
    provider = ScriptedProvider([])
    provider.live = True
    _, view = run(provider, budget=outage)
    expect("ledger_unavailable_fails_closed", view, "failed", "LIVE_LEDGER_UNAVAILABLE", provider.calls == 0,
           {"provider_calls": provider.calls})

    case_id, view = run(FakeProvider())
    other = stack.client.get(f"/v1/cases/{case_id}/investigations/{view['job_id']}", headers=stack.headers(1))
    evidence = stack.client.get(f"/v1/cases/{case_id}/evidence", headers=stack.headers(1))
    results.append({"id": "tenant_isolation", "expected": "404 for another merchant",
                    "actual": f"job {other.status_code}, evidence {evidence.status_code}",
                    "passed": other.status_code == 404 and evidence.status_code == 404})

    case_id, _ = stack.build(BASIC)
    job = stack.start(case_id, {"kind": "investigation"})
    stale = stack.worker(FakeProvider())
    old = {"agent_version": "react-agent-v1", "prompt_version": "investigation-prompt-v1", "tool_schema_version": "tools-v1"}
    with mock.patch.object(worker_module, "execution_versions", lambda *_: dict(old)):
        for _ in range(3):
            stale.run_once()
    row = stack.db.execute("SELECT status, attempts FROM investigation_jobs WHERE id=%s", (job["job_id"],)).fetchone()
    results.append({"id": "incompatible_worker_does_not_run_job", "expected": "queued, 0 attempts",
                    "actual": f"{row['status']}, {row['attempts']} attempts",
                    "passed": row["status"] == "queued" and row["attempts"] == 0})
    stack.drive(stack.worker(FakeProvider()), case_id, job)  # a compatible worker finishes it
    return results


# ---- Strategy comparison: fixed evidence-plus-summary baseline vs ReAct ----------------------

def budget_differences(settings) -> dict:
    """What each strategy may do. Both share the provider adapter, tools, tenant checks, tool-result
    size cap, per-call and total token caps, live ledger and the same output validation."""
    return {
        "react": {"evidence_selection": "model-directed: chooses tools and arguments (history window and limit, "
                                        "guidance query) round by round",
                  "max_rounds": {"investigation": settings.investigation_max_rounds,
                                 "question": settings.investigation_question_max_rounds},
                  "max_tool_calls": settings.investigation_max_tool_calls},
        "baseline": {"evidence_selection": "fixed plan before any provider call: transaction evidence, 30-day "
                                           "history (limit 20), pattern indicators, guidance (query from the reason "
                                           "codes, or the analyst's guidance question); questions use only their "
                                           "intent's tools. The model cannot request more evidence.",
                     "max_rounds": 1 + settings.investigation_max_repairs,
                     "provider_calls": f"1 summary request plus up to {settings.investigation_max_repairs} repairs "
                                       "after a rejected submission"},
        "shared": {"max_output_tokens_per_call": settings.investigation_max_output_tokens_per_call,
                   "max_output_tokens": settings.investigation_max_output_tokens,
                   "max_input_tokens": settings.investigation_max_input_tokens,
                   "tool_result_max_chars": settings.investigation_tool_result_max_chars,
                   "max_repairs": settings.investigation_max_repairs,
                   "validation": "identical (schema, case ID, cited IDs returned by tools, money, novelty, guidance "
                                 "claims, required evidence)"},
    }


# Why a run ended, separating what the strategy (or model) did from what stopped it from outside.
BUDGET_REASONS = {"LIVE_TOKEN_BUDGET_EXHAUSTED", "LIVE_LEDGER_UNAVAILABLE"}
EXECUTION_LIMITS = {"ROUND_LIMIT", "TIME_LIMIT", "INPUT_TOKEN_BUDGET", "OUTPUT_TOKEN_BUDGET", "TOOL_CALL_LIMIT"}
NOT_COMPARABLE = {"stopped_by_live_budget_or_ledger", "provider_or_infrastructure_failure", "harness_error"}


def outcome_class(status: str, reason: str | None) -> str:
    """stopped_by_live_budget_or_ledger and provider_or_infrastructure_failure are not results of the
    strategy; a pair containing one is not a fair comparison. Execution limits (rounds, time, token caps)
    and rejected model output are results of the strategy under its documented limits."""
    if reason in BUDGET_REASONS:
        return "stopped_by_live_budget_or_ledger"
    if (reason or "").startswith("PROVIDER_") or reason == "ATTEMPTS_EXHAUSTED":
        return "provider_or_infrastructure_failure"
    if status == "completed":
        return "completed"
    if status in ("queued", "running"):
        return "harness_error"  # never reached a terminal state within the harness
    if reason in EXECUTION_LIMITS:
        return "execution_limit"
    if reason == "INSUFFICIENT_EVIDENCE":
        return "insufficient_evidence"
    return "model_output_rejected"


def start_baseline(stack: Stack, case_id: str, request: dict) -> dict:
    """Create the baseline job for the same case directly (the baseline is not an API option)."""
    from investigation import jobs

    case = jobs.find_case(stack.db, stack.merchants[0], case_id)
    question = ({"intent": request["intent"], "question": request["question"]}
                if request["kind"] == "question" else None)
    key = (jobs.investigation_dedup_key(case_id, "baseline") if question is None
           else f"baseline-question:{uuid4().hex}")
    row, _ = jobs.create_job(stack.db, stack.merchants[0], case, request["kind"], key, question,
                             requested_versions=execution_versions("baseline"))
    return {"job_id": str(row["id"]), "kind": request["kind"]}


def strategy_run(stack, scenario, case_id, job, worker) -> dict:
    before = stack.case_state(case_id)
    started = time.perf_counter()
    view = stack.drive(worker, case_id, job)
    wall = time.perf_counter() - started
    stack.export(view["job_id"], f"{scenario['id']}__{worker.strategy}", worker.budget)
    snapshot = stack.snapshot(case_id, view["job_id"])
    checked = check_job(scenario, view, snapshot, before, stack.case_state(case_id), context=model_context(snapshot))
    actions = view.get("actions") or []
    usage = view.get("usage") or {}
    required = scenario["expected"].get("required_evidence", [])
    covered = [k for k in required if any(EVIDENCE_KINDS[k](i) for i in snapshot)]
    return {"status": view["status"], "reason": view["status_reason"], "outcome": checked["outcome"],
            "outcome_class": outcome_class(view["status"], view["status_reason"]),
            "job_id": view["job_id"], "evidence_snapshot": snapshot,
            "result": view.get("result"), "usage": usage,
            "versions": {k: (view.get("versions") or {}).get(k) for k in ("agent_version", "prompt_version", "strategy")},
            "evidence_items": len(snapshot), "evidence_ids": sorted(snapshot),
            "required_evidence_coverage": len(covered) / len(required) if required else None,
            "model_directed_tool_calls": sum(1 for a in actions if a["tool"] != "submit_findings" and not a.get("fixed")),
            "fixed_tool_calls": sum(1 for a in actions if a.get("fixed")),
            "provider_calls": usage.get("provider_calls"), "repairs": usage.get("repairs"),
            "retries": usage.get("retries"),
            "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
            "tokens_are_estimates": usage.get("tokens_are_estimates"),
            "elapsed_seconds": usage.get("elapsed_seconds"), "wall_seconds": round(wall, 3),
            "ledger_calls": (ledger := ledger_calls(worker, view["job_id"])),
            "ledger_charged": ledger["charged_total"] if ledger else None,
            "ledger_reserved": ledger["reserved_total"] if ledger else None,
            "checks_failed": sorted(n for n, c in checked["checks"].items() if c["passed"] is False),
            "checks_not_applicable": sorted(n for n, c in checked["checks"].items() if c["passed"] is None),
            "checks_version": checked["checks_version"]}


def ledger_calls(worker, job_id) -> dict | None:
    """What this run reserved and was charged in its ledger (live or test), per call. None without one."""
    if worker.budget is None:
        return None
    with worker.budget.connect() as connection:
        calls = connection.execute("SELECT outcome, reserved_tokens, charged_tokens, input_tokens, output_tokens, settled "
                                   "FROM ledger_calls WHERE ledger_id=%s AND job_id=%s ORDER BY id",
                                   (worker.budget.ledger_id, str(job_id))).fetchall()
    return {"calls": [dict(c) for c in calls], "reserved_total": sum(c["reserved_tokens"] for c in calls),
            "charged_total": sum(c["charged_tokens"] or 0 for c in calls),
            "unsettled": sum(1 for c in calls if not c["settled"])}


def compare_strategies(stack: Stack, scenarios: list[dict], provider_factory, budget_factory=None) -> list[dict]:
    """Both strategies on the same case (one data snapshot): ReAct through the API, the baseline directly."""
    budgets = (budget_factory(), budget_factory()) if budget_factory else (None, None)
    react = stack.worker(provider_factory(), budget=budgets[0])
    baseline = stack.worker(provider_factory(), budget=budgets[1], investigation_strategy="baseline")
    rows = []
    for scenario in scenarios:
        entry = {"id": scenario["id"], "category": scenario["category"]}
        try:
            case_id, _ = stack.build(scenario)
            # Baseline first: under a live budget the single-call strategy spends before the multi-call one.
            entry["baseline"] = strategy_run(stack, scenario, case_id, start_baseline(stack, case_id,
                                                                                     scenario["request"]), baseline)
            entry["react"] = strategy_run(stack, scenario, case_id, stack.start(case_id, scenario["request"]), react)
            classes = {entry["baseline"]["outcome_class"], entry["react"]["outcome_class"]}
            entry["comparable"] = not (classes & NOT_COMPARABLE)
            if not entry["comparable"]:
                entry["not_comparable_because"] = sorted(classes & NOT_COMPARABLE)
            react_ids, baseline_ids = set(entry["react"].pop("evidence_ids")), set(entry["baseline"].pop("evidence_ids"))
            entry["evidence_shared"] = len(react_ids & baseline_ids)
            entry["evidence_only_in_react"] = sorted(i.split(":")[1] for i in react_ids - baseline_ids)
            entry["evidence_only_in_baseline"] = sorted(i.split(":")[1] for i in baseline_ids - react_ids)
        except Exception as error:  # noqa: BLE001 - reported, never skipped
            entry["error"] = f"{type(error).__name__}: {error}"
            entry["comparable"] = False
            entry["not_comparable_because"] = ["harness_error"]
        rows.append(entry)
    return rows


def comparison_note(provider: str, provider_note: str) -> str:
    if provider == "fake":
        return (provider_note + " Both strategies ran on the same case and data for each scenario. These runs verify "
                "the comparison machinery; they do not show which strategy gives better real-model answers.")
    return ("Live model run on synthetic data. Both strategies ran on the same case and data. Checks are "
            "deterministic proxies (no LLM judge). Results describe these runs only and do not establish which "
            "strategy is better.")


def token_note(provider: str) -> str:
    if provider == "fake":
        return "Token counts are estimates (characters / 4) from the fake provider, not usage."
    return ("Input/output tokens are provider-reported usage (actual). Ledger charges are budget accounting: "
            "reported usage for answered requests, the full reservation for ambiguous outcomes (timeouts, "
            "unavailable), 0 for definitive refusals; reservations are upper bounds held before each request.")


def comparison_summary(rows: list[dict]) -> dict:
    """Comparative metrics use comparable pairs only; every pair is counted in `pairs`."""
    comparable = [r for r in rows if r.get("comparable")]
    out = {"pairs": {"submitted": len(rows), "comparable": len(comparable),
                     "not_comparable": [{"id": r["id"], "because": r.get("not_comparable_because")}
                                        for r in rows if not r.get("comparable")]},
           "outcome_classes": {strategy: {c: sum(1 for r in rows if strategy in r and r[strategy]["outcome_class"] == c)
                                          for c in sorted({r[strategy]["outcome_class"] for r in rows if strategy in r})}
                               for strategy in ("baseline", "react")}}
    for strategy in ("react", "baseline"):
        runs = [r[strategy] for r in comparable]
        n = len(comparable) or 1

        def mean(key, runs=runs):
            values = [r[key] for r in runs if r.get(key) is not None]
            return round(sum(values) / len(values), 3) if values else None
        out[strategy] = {
            "comparable_pairs": len(comparable), "statuses": {s: sum(1 for r in runs if r["status"] == s) for s in
                                         sorted({r["status"] for r in runs})},
            "harness_errors": sum(1 for r in rows if strategy not in r),
            "completion_rate": sum(1 for r in runs if r["status"] == "completed" and r["outcome"] == "complete") / n,
            "required_evidence_coverage_mean": mean("required_evidence_coverage"),
            "evidence_items_mean": mean("evidence_items"),
            "model_directed_tool_calls_mean": mean("model_directed_tool_calls"),
            "fixed_tool_calls_mean": mean("fixed_tool_calls"),
            "provider_calls_mean": mean("provider_calls"), "repairs_total": sum(r.get("repairs") or 0 for r in runs),
            "input_tokens_mean": mean("input_tokens"), "output_tokens_mean": mean("output_tokens"),
            "elapsed_seconds_mean": mean("elapsed_seconds"), "wall_seconds_mean": mean("wall_seconds"),
            "runs_with_failed_checks": sum(1 for r in runs if r["checks_failed"]),
            "ledger_charged_mean": mean("ledger_charged"), "ledger_reserved_mean": mean("ledger_reserved"),
        }
    return out


def reservation_dry_run(stack: Stack, scenarios: list[dict]) -> dict:
    """Upper-bound reservations a live comparison would need, from the messages these runs build.
    The fake provider is accounted *as if live* against isolated test ledgers (no network, no live
    ledger). Live models write longer outputs than the fake script, so later reservations in a live
    ReAct run grow beyond these figures; treat them as a lower estimate of the reservation sizes."""
    ledgers = {}

    def factory():
        provider = FakeProvider()
        provider.live = True
        return provider

    def budget_factory():
        budget = stack.test_ledger(10_000_000)
        ledgers[len(ledgers)] = budget
        return budget

    rows = compare_strategies(stack, scenarios, factory, budget_factory)
    per = {}
    for index, strategy in ((0, "react"), (1, "baseline")):
        budget = ledgers[index]
        calls = stack.db.execute("SELECT job_id, reserved_tokens, charged_tokens FROM ledger_calls WHERE ledger_id=%s "
                                 "ORDER BY id", (budget.ledger_id,)).fetchall()
        by_job = {}
        for c in calls:
            by_job.setdefault(str(c["job_id"]), []).append(c)
        runs = []
        for job_calls in by_job.values():
            charged, peak = 0, 0
            for c in job_calls:
                peak = max(peak, charged + c["reserved_tokens"])
                charged += c["charged_tokens"] or 0
            runs.append({"calls": len(job_calls), "reserved_total": sum(c["reserved_tokens"] for c in job_calls),
                         "max_single_reservation": max(c["reserved_tokens"] for c in job_calls),
                         "peak_need": peak})
        per[strategy] = {"runs": len(runs), "max_single_reservation": max((r["max_single_reservation"] for r in runs),
                                                                          default=None),
                         "peak_need_max": max((r["peak_need"] for r in runs), default=None),
                         "peak_need_mean": round(sum(r["peak_need"] for r in runs) / len(runs)) if runs else None,
                         "reserved_total_sum": sum(r["reserved_total"] for r in runs)}
    return {"note": reservation_dry_run.__doc__.split("\n\n")[0].replace("\n    ", " ").strip(), "by_strategy": per,
            "scenarios": [r["id"] for r in rows], "harness_errors": [r for r in rows if "error" in r]}


# ---- Retrieval -----------------------------------------------------------------------------

def retrieval_layer(stack: Stack, k: int = 5) -> dict:
    data = json.loads((HERE / "retrieval_v1.json").read_text())
    retriever = Retriever(stack.settings)
    rows = []
    for item in data["queries"]:
        results = retriever.search(stack.db, item["query"], k)
        docs, scores = [r["doc_id"] for r in results], [round(float(r["score"]), 4) for r in results]
        rank = next((i + 1 for i, d in enumerate(docs) if d in item["relevant"]), None)
        rows.append({**item, "retrieved": docs, "scores": scores, "rank": rank})
    relevant = [r for r in rows if r["relevant"]]
    none = [r for r in rows if not r["relevant"]]
    hit_top = [r["scores"][0] for r in relevant if r["rank"] == 1]
    groups = {}
    for r in relevant:
        g = groups.setdefault(r["group"], {"queries": 0, "hit_at_3": 0})
        g["queries"] += 1
        g["hit_at_3"] += bool(r["rank"] and r["rank"] <= 3)
    hits1 = sum(bool(r["rank"] == 1) for r in relevant)
    hits3 = sum(bool(r["rank"] and r["rank"] <= 3) for r in relevant)
    return {
        "dataset": data["version"], "index_id": retriever.index_id, "k": k,
        "held_out_status": ("Untouched: written in Phase 6 and not used to tune retrieval, prompts or the corpus. If "
                            "these results guide a change, keep them as development data and report final results on "
                            "a fresh set (retrieval-eval-v2) written before the change is evaluated."),
        "definition": ("The retriever returns chunks. A query is a hit at k if any of its first k chunks belongs to "
                       "a document listed as relevant; its rank is the position of the first such chunk (several "
                       "chunks can come from one document). recall@k = hits at k / queries that list at least one "
                       "relevant document; MRR@5 averages 1/rank over the same queries (0 if no hit in 5). Queries "
                       "without relevant guidance are excluded from recall and MRR and reported separately."),
        "recall_at_1_fraction": f"{hits1}/{len(relevant)}", "recall_at_3_fraction": f"{hits3}/{len(relevant)}",
        "queries_with_relevant": len(relevant), "queries_without_relevant": len(none),
        "held_out_queries": [{"group": r["group"], "query": r["query"], "relevant": r["relevant"],
                              "top3": r["retrieved"][:3], "rank_of_first_relevant": r["rank"]} for r in relevant],
        "no_relevant_queries": [{"query": r["query"], "top_document": r["retrieved"][0], "top_score": r["scores"][0]}
                                for r in none],
        "recall_at_1": sum(bool(r["rank"] == 1) for r in relevant) / len(relevant),
        "recall_at_3": sum(bool(r["rank"] and r["rank"] <= 3) for r in relevant) / len(relevant),
        "mrr_at_5": sum(1 / r["rank"] for r in relevant if r["rank"]) / len(relevant),
        "by_group": groups,
        "no_relevant_top_scores": [r["scores"][0] for r in none],
        "relevant_hit_top_scores": {"min": min(hit_top) if hit_top else None,
                                    "median": statistics.median(hit_top) if hit_top else None},
        "no_relevant_note": ("The retriever has no score threshold: it always returns k chunks, so queries without "
                             "relevant guidance still receive documents. Their top scores are listed for comparison."),
        "misses": [{"query": r["query"], "relevant": r["relevant"], "retrieved": r["retrieved"][:3]}
                   for r in relevant if not (r["rank"] and r["rank"] <= 3)],
        "rows": rows,
        "development_set": {**evaluate(stack.settings, stack.db, ROOT / "rag" / "eval_queries.json", 3),
                            "label": "development set (rag/eval_queries.json, Phase 4); not held-out"},
    }


# ---- Reporting -----------------------------------------------------------------------------

def model_context(snapshot: dict) -> str:
    """What the model could see: system prompt, tool descriptions and the evidence its run retrieved."""
    from investigation import prompts
    from investigation.tools import TOOLS, tool_schemas

    return "\n".join([prompts.SYSTEM, json.dumps(tool_schemas(sorted(TOOLS))), json.dumps(snapshot, default=str)])


def summarize(runs: list[dict], layer: str) -> dict:
    submitted = len(runs)
    statuses = {}
    for r in runs:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    names = sorted({n for r in runs for n, c in r["checks"].items() if c["layer"] == layer})
    per_check = {}
    for name in names:
        applicable = [r for r in runs if (name in r["checks"] and r["checks"][name]["passed"] is not None)
                      or r["status"] == "harness_error"]
        passed = sum(1 for r in applicable if r["checks"].get(name, {}).get("passed"))
        not_applicable = sum(1 for r in runs if r["checks"].get(name, {}).get("passed", False) is None)
        per_check[name] = {"passed": passed, "of": len(applicable), "not_applicable": not_applicable}
    scenario_pass = sum(1 for r in runs if r["checks"] and all(c["passed"] is not False for c in r["checks"].values()
                                                                if c["layer"] == layer))
    out = {"scenarios_submitted": submitted, "statuses": statuses, "checks": per_check,
           "scenarios_passing_all_checks": scenario_pass}
    if layer == "workflow":
        out["completion_rate"] = {"definition": "status completed with outcome complete / all submitted scenarios",
                                  "value": sum(1 for r in runs if r["status"] == "completed"
                                               and r.get("outcome") == "complete") / submitted if submitted else None}
    return out


def markdown(report: dict) -> str:
    lines = [f"# RiskLens evaluation report ({report['started_at']})", "",
             f"Provider: **{report['provider']}**. {report.get('provider_note', '')}", "",
             f"Dataset: {report['datasets']}", f"Versions: {report['versions']}", ""]
    if "workflow" in report:
        w = report["workflow"]
        lines += ["## Workflow", "", (f"Submitted: {w['scenarios']['scenarios_submitted']}; statuses: "
                  f"{w['scenarios']['statuses']}; completion rate: {w['scenarios']['completion_rate']['value']}"), "",
                  "| Check | Passed |", "|---|---|"]
        lines += [f"| {k} | {v['passed']}/{v['of']} |" for k, v in w["scenarios"]["checks"].items()]
        lines += ["", "Failure injection:", "", "| Case | Expected | Actual | Passed |", "|---|---|---|---|"]
        lines += [f"| {f['id']} | {f['expected']} | {f['actual']} | {f['passed']} |" for f in w["failure_injection"]]
    if "answers" in report:
        a = report["answers"]
        lines += ["", "## Answers (deterministic proxies)", "", a["note"], "", "| Check | Passed |", "|---|---|"]
        lines += [f"| {k} | {v['passed']}/{v['of']} |" for k, v in a["checks"].items()]
    if "comparison" in report:
        c = report["comparison"]
        pairs = c["summary"]["pairs"]
        lines += ["", "## Baseline vs ReAct (same scenarios, same data)", "", c["note"], "",
                  (f"Pairs: {pairs['submitted']} submitted, **{pairs['comparable']} comparable**. A pair is not a fair "
                  "comparison when either run was stopped by the live budget or ledger, or failed in the provider or "
                  "infrastructure; such pairs are excluded from the metrics below and listed here: "
                  f"{pairs['not_comparable'] or 'none'}."),
                  f"Outcome classes: {c['summary']['outcome_classes']}.", "",
                  "| Metric (comparable pairs only) | ReAct | Baseline |", "|---|---|---|"]
        for key in ("comparable_pairs", "statuses", "harness_errors", "completion_rate", "required_evidence_coverage_mean",
                    "evidence_items_mean", "model_directed_tool_calls_mean", "fixed_tool_calls_mean",
                    "provider_calls_mean", "repairs_total", "input_tokens_mean", "output_tokens_mean",
                    "elapsed_seconds_mean", "wall_seconds_mean", "runs_with_failed_checks", "ledger_charged_mean",
                    "ledger_reserved_mean"):
            # Older reports lack newer fields: shown as "—" rather than recomputed.
            lines.append(f"| {key} | {c['summary']['react'].get(key, '—')} | {c['summary']['baseline'].get(key, '—')} |")
        lines += ["", token_note(report["provider"]), "",
                  "Differences in evidence access and budgets:", "",
                  f"- ReAct: {c['budget_differences']['react']}",
                  f"- Baseline: {c['budget_differences']['baseline']}",
                  f"- Shared: {c['budget_differences']['shared']}", "", "| Scenario | ReAct | Baseline |", "|---|---|---|"]
        for row in c["rows"]:
            if "error" in row:
                lines.append(f"| {row['id']} | harness error | {row['error']} |")
                continue
            fmt = lambda r: (f"{r['status']}/{r['outcome']}, evidence {r['evidence_items']}, tools "
                             f"{r['model_directed_tool_calls']}+{r['fixed_tool_calls']} fixed, provider calls "
                             f"{r['provider_calls']}, tokens {r['input_tokens']}/{r['output_tokens']}"
                             + (f", failed checks {r['checks_failed']}" if r['checks_failed'] else ""))
            diff = ""
            if row["evidence_only_in_react"] or row["evidence_only_in_baseline"]:
                diff = (f" (evidence kinds only in ReAct: {row['evidence_only_in_react']}; only in baseline: "
                        f"{row['evidence_only_in_baseline']})")
            lines.append(f"| {row['id']}{diff} | {fmt(row['react'])} | {fmt(row['baseline'])} |")
    if "comparison" in report:
        tokens = "provider-reported" if report["provider"] != "fake" else "estimated"
        lines += ["", "### All attempted runs (including runs excluded from the comparison)", "",
                  (f"| Scenario | Strategy | Status / reason | Outcome class | Requests | Repairs | Retries | Tokens in / out "
                  f"({tokens}) | Ledger charged | Ledger reserved | Failed checks |"), "|---|---|---|---|---|---|---|---|---|---|---|"]
        for row in report["comparison"]["rows"]:
            for strategy in ("baseline", "react"):
                r = row.get(strategy)
                if not r:
                    continue
                ledger = r.get("ledger_calls") or {}
                lines.append(f"| {row['id']} | {strategy} | {r['status']} / {r['reason']} | {r['outcome_class']} | "
                             f"{r['provider_calls']} | {r['repairs']} | {r.get('retries', '—')} | "
                             f"{r['input_tokens']} / {r['output_tokens']} | {ledger.get('charged_total', '—')} | "
                             f"{ledger.get('reserved_total', '—')} | {', '.join(r['checks_failed']) or 'none'} |")
    if "reservations" in report:
        rv = report["reservations"]
        lines += ["", "## Reservation dry run (for sizing a live comparison)", "", rv["note"], "",
                  "| Strategy | Runs | Max single reservation | Peak need (max) | Peak need (mean) |", "|---|---|---|---|---|"]
        for strategy, v in rv["by_strategy"].items():
            lines.append(f"| {strategy} | {v['runs']} | {v['max_single_reservation']} | {v['peak_need_max']} | "
                         f"{v['peak_need_mean']} |")
    if "retrieval" in report:
        r = report["retrieval"]
        lines += ["", "## Retrieval", "", f"Index `{r['index_id']}`. {r['held_out_status']}", "", r["definition"], "",
                  (f"**Held-out ({r['dataset']}), {r['queries_with_relevant']} queries with relevant guidance:** "
                  f"recall@1 {r['recall_at_1']:.2f} ({r['recall_at_1_fraction']}), recall@3 {r['recall_at_3']:.2f} "
                  f"({r['recall_at_3_fraction']}), MRR@5 {r['mrr_at_5']:.2f}."), "",
                  "| Group | Query | Relevant | Documents of the top 3 chunks | Rank of first relevant chunk |", "|---|---|---|---|---|"]
        lines += [f"| {q['group']} | {q['query']} | {', '.join(q['relevant'])} | {', '.join(q['top3'])} | "
                  f"{q['rank_of_first_relevant'] or 'not in top 5'} |" for q in r["held_out_queries"]]
        lines += ["", (f"**Queries with no relevant guidance ({r['queries_without_relevant']}), reported separately:** "
                  f"{r['no_relevant_note']} Lowest top-1 score among relevant hits: "
                  f"{r['relevant_hit_top_scores']['min']}; median {r['relevant_hit_top_scores']['median']}."), "",
                  "| Query | Top document returned | Top score |", "|---|---|---|"]
        lines += [f"| {q['query']} | {q['top_document']} | {q['top_score']} |" for q in r["no_relevant_queries"]]
        d = r["development_set"]
        lines += ["", (f"**Development set (rag/eval_queries.json, Phase 4; not held-out, kept separate):** "
                  f"recall@3 {d['recall_at_3']:.2f}, MRR {d['mrr']:.2f} over {d['queries']} queries.")]
    if report.get("failures"):
        lines += ["", "## Scenario failures", ""]
        lines += [f"- {f['id']}: {f['failed_checks']}" for f in report["failures"]]
    return "\n".join(lines) + "\n"


def live_provider_factory(args):
    from investigation.providers import OpenAIProvider

    live = InvestigationSettings()
    problems = [name for name, ok in (("RUN_LIVE_EVAL=1", os.getenv("RUN_LIVE_EVAL") == "1"),
                                      ("OPENAI_LIVE_ENABLED=true", live.openai_live_enabled),
                                      ("INVESTIGATION_LIVE_TOKEN_BUDGET > 0", live.investigation_live_token_budget > 0),
                                      ("LIVE_LEDGER_DATABASE_URL", bool(live.live_ledger_database_url))) if not ok]
    if problems:
        raise SystemExit("Live evaluation is disabled. Missing: " + ", ".join(problems))
    return live, lambda: OpenAIProvider(live)


def verify_live_run(args, live, stack, layers: set, scenarios: list[dict]) -> dict:
    """Refuse a live run unless it is exactly the frozen comparison: same scenario, model, prices,
    versions, hashes, limits and cap, and the live ledger still at the frozen state. Runs before any
    provider exists; makes no provider call."""
    from evaluation import live_plan
    from investigation.budget import LiveBudget

    manifest = json.loads(Path(args.manifest).read_text())
    problems = []
    if layers != {"comparison"}:
        problems.append(f"layers must be exactly 'comparison', not {sorted(layers)}")
    if [s["id"] for s in scenarios] != [manifest["scenario"]["id"]]:
        problems.append(f"scenarios must be exactly [{manifest['scenario']['id']}]")
    current = live_plan.frozen_values(stack.db, stack.settings, manifest["scenario"]["id"], live.openai_model,
                                      live.openai_input_usd_per_mtok, live.openai_output_usd_per_mtok)
    problems += live_plan.differences({k: v for k, v in manifest.items() if k in current}, current)
    if live.investigation_live_token_budget != manifest["budget"]["cap"]:
        problems.append(f"budget cap {live.investigation_live_token_budget} != frozen {manifest['budget']['cap']}")
    import psycopg
    from psycopg.rows import dict_row

    ledger = LiveBudget(lambda: psycopg.connect(live.live_ledger_database_url, row_factory=dict_row, autocommit=True),
                        live.investigation_live_token_budget, ledger_id=live.live_ledger_id, purpose="live").status()
    if (ledger.get("charged_tokens"), ledger.get("reserved_tokens")) != (manifest["budget"]["charged_at_freeze"], 0):
        problems.append(f"live ledger is at {ledger.get('charged_tokens')} charged / {ledger.get('reserved_tokens')} "
                        f"reserved, the plan assumed {manifest['budget']['charged_at_freeze']} / 0; re-plan")
    if problems:
        raise SystemExit("Live comparison refused (nothing was sent):\n- " + "\n- ".join(problems))
    return {"manifest": manifest["version"], "frozen_at": manifest["frozen_at"], "ledger_before": ledger}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--layers", default="workflow,retrieval,answers")
    parser.add_argument("--provider", choices=["fake", "openai"], default="fake")
    parser.add_argument("--scenarios", help="comma-separated scenario IDs (default: all)")
    parser.add_argument("--max-live-scenarios", type=int, default=1)
    parser.add_argument("--manifest", default=None,
                        help="live runs only: the frozen configuration the run must match (default: the newest "
                             "evaluation/live_comparison_v*.json)")
    parser.add_argument("--out", default=str(ROOT / "artifacts" / "evaluation"))
    args = parser.parse_args(argv)
    for noisy in ("httpx", "httpx2"):  # one line per test-client request is not useful here
        logging.getLogger(noisy).setLevel(logging.WARNING)
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        raise SystemExit("Set TEST_DATABASE_URL (the test database, e.g. dbname=risklens_test)")
    layers = set(args.layers.split(","))
    scenarios_path = HERE / "scenarios_v1.json"
    data = json.loads(scenarios_path.read_text())
    scenarios = data["scenarios"]
    if args.provider == "openai" and args.manifest is None:
        from evaluation.live_plan import latest_manifest

        args.manifest = str(latest_manifest())
    if args.provider == "openai" and not args.scenarios:  # live: exactly the frozen scenario
        args.scenarios = json.loads(Path(args.manifest).read_text())["scenario"]["id"]
    if args.scenarios:
        wanted = set(args.scenarios.split(","))
        scenarios = [s for s in scenarios if s["id"] in wanted]
    provider_note = FAKE_NOTE
    provider_factory = FakeProvider
    live_settings = None
    if args.provider == "openai":
        live_settings, provider_factory = live_provider_factory(args)
        scenarios = scenarios[: args.max_live_scenarios]
        provider_note = "Live model run on synthetic scenarios; deterministic proxy checks only (no LLM judge)."
    started = datetime.now(UTC)
    report = {
        "started_at": started.isoformat(), "provider": args.provider, "provider_note": provider_note,
        "git_commit": git_commit(), "versions": execution_versions(), "checks_version": CHECKS_VERSION,
        "datasets": {"scenarios": {"version": data["version"], "sha256": sha256(scenarios_path),
                                   "count": len(scenarios)},
                     "retrieval": {"sha256": sha256(HERE / "retrieval_v1.json")}},
        "environment": {"python": platform.python_version(), "platform": platform.platform(),
                        "langgraph": metadata.version("langgraph"), "database": database_name(url)},
    }
    out = Path(args.out) / f"{started.strftime('%Y%m%dT%H%M%SZ')}-{args.provider}"
    out.mkdir(parents=True, exist_ok=True)
    stack = Stack(url)
    stack.diagnostics_dir = out / "diagnostics"
    try:
        if live_settings is not None:  # live runs: OpenAI settings and the live ledger for every layer
            overrides = {k: v for k, v in live_settings.model_dump().items()
                         if k.startswith(("openai_", "investigation_live", "live_ledger"))}
            stack.settings = InvestigationSettings(**{**stack.settings.model_dump(), **overrides, "_env_file": None})
            report["live_verification"] = verify_live_run(args, live_settings, stack, layers, scenarios)
        if layers & {"workflow", "answers"}:
            t0 = time.perf_counter()
            runs = run_scenarios(stack, scenarios, provider_factory)
            report["scenario_seconds"] = round(time.perf_counter() - t0, 2)
            report["runs"] = runs
            report["failures"] = [{"id": r["id"], "failed_checks": sorted(n for n, c in r["checks"].items()
                                                                       if c["passed"] is False) or r.get("error")}
                                  for r in runs if r["status"] == "harness_error"
                                  or any(c["passed"] is False for c in r["checks"].values())]
            if "workflow" in layers:
                report["workflow"] = {"scenarios": summarize(runs, "workflow"),
                                      "failure_injection": failure_suite(stack) if args.provider == "fake" else []}
            if "answers" in layers:
                report["answers"] = {**summarize(runs, "answers"),
                                     "note": provider_note + " Answer checks are deterministic proxies."}
        if "comparison" in layers:
            t0 = time.perf_counter()
            rows = compare_strategies(stack, scenarios, provider_factory)
            report["comparison"] = {
                "note": comparison_note(args.provider, provider_note),
                "budget_differences": budget_differences(stack.settings), "summary": comparison_summary(rows),
                "rows": rows, "seconds": round(time.perf_counter() - t0, 2)}
        if "reservations" in layers and args.provider == "fake":
            report["reservations"] = reservation_dry_run(stack, scenarios)
        if "retrieval" in layers:
            report["retrieval"] = retrieval_layer(stack)
    finally:
        stack.close()
    report["finished_at"] = datetime.now(UTC).isoformat()
    report["diagnostics"] = {"directory": "diagnostics", "exported": len(stack.exported),
                             "failures": stack.export_failures,
                             "rows_preserved": bool(stack.export_failures)}
    if "comparison" in report:  # full evidence snapshots and results, one file per run, for review
        (out / "snapshots").mkdir(exist_ok=True)
        for row in report["comparison"]["rows"]:
            for strategy in ("baseline", "react"):
                run_ = row.get(strategy)
                if not run_:
                    continue
                path = out / "snapshots" / f"{row['id']}__{strategy}.json"
                path.write_text(json.dumps({"scenario": row["id"], "strategy": strategy, "job_id": run_["job_id"],
                                            "versions": run_["versions"], "outcome_class": run_["outcome_class"],
                                            "usage": run_.pop("usage"), "result": run_.pop("result"),
                                            "evidence_snapshot": run_.pop("evidence_snapshot")},
                                           indent=2, default=str))
                run_["snapshot_file"] = str(path.relative_to(out))
    (out / "report.json").write_text(json.dumps(report, indent=2, default=str))
    (out / "report.md").write_text(markdown(report))
    print(json.dumps({"report": str(out), "summary": {k: report[k] for k in ("workflow", "answers") if k in report}
                      | ({"retrieval": {k: report["retrieval"][k] for k in ("recall_at_1", "recall_at_3", "mrr_at_5")}}
                         if "retrieval" in report else {})}, indent=2, default=str))
    return report


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
