"""Investigation worker: claims jobs, runs or resumes the LangGraph agent, records the outcome.

    python -m investigation.worker

Restart safety:
- Jobs are claimed with a lease (SKIP LOCKED). A heartbeat extends it while the agent runs.
- If a worker dies, its lease expires and another worker claims the job (attempts + 1) and
  resumes the graph from its last PostgreSQL checkpoint (thread_id = job ID).
- Completion is fenced on the lease owner, so a worker that lost its lease cannot overwrite
  the result. A job claimed more than INVESTIGATION_MAX_ATTEMPTS times fails with
  ATTEMPTS_EXHAUSTED.
Investigations never touch transaction scoring: they only read stored data and write job,
provider-call, checkpoint and audit rows.
"""

import json
import logging
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from importlib import metadata
from uuid import uuid4

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from investigation import agent, jobs, prompts
from investigation.budget import LedgerError, LiveBudget, database_name
from investigation.providers import FakeProvider, OpenAIProvider
from investigation.rag import Retriever
from investigation.schemas import RESULT_SCHEMA_VERSION
from investigation.settings import InvestigationSettings
from investigation.tools import tool_schema_sha256
from investigation.versions import execution_versions
from observability import metrics as obs
from observability import tracing

log = logging.getLogger("risklens.investigation")


def evidence_snapshot(state: dict) -> dict:
    """Evidence items exactly as the tools returned them during this run, keyed by evidence ID."""
    registered = set(state.get("evidence", {}))
    items = {}
    for message in state.get("messages", []):
        if message.get("role") != "tool":
            continue
        try:
            observation = json.loads(message["content"])
        except (TypeError, ValueError):
            continue
        for item in observation.get("evidence", []) if isinstance(observation, dict) else []:
            if item.get("evidence_id") in registered:
                items[item["evidence_id"]] = item
    return items


def make_provider(settings):
    if settings.investigation_provider == "fake":
        return FakeProvider()
    if settings.investigation_provider == "openai":
        return OpenAIProvider(settings)
    return None


class Worker:
    def __init__(self, settings, provider=None, retriever=None, worker_id=None, sleep=None, budget=None):
        self.refused: set = set()  # jobs already reported as requested for other versions
        self.settings = settings
        self.strategy = settings.investigation_strategy
        self.provider = provider if provider is not None else make_provider(settings)
        self.retriever = retriever if retriever is not None else Retriever(settings)
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid4().hex[:8]}"
        # Before opening the pool: a live worker without a ledger refuses to start, leaving nothing open.
        self.budget = budget if budget is not None else self.live_budget()
        self.pool = ConnectionPool(settings.database_url, min_size=1, max_size=4, open=True,
                                   kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        self.checkpointer = PostgresSaver(self.pool)
        self.checkpointer.setup()
        options = {"sleep": sleep} if sleep else {}
        self.graph = agent.build_graph(settings, self.provider, self.retriever, self.connect, self.record_call,
                                       self.budget, self.checkpointer, strategy=self.strategy,
                                       **options) if self.provider else None

    def live_budget(self):
        """Ledger for paid calls. Live providers need a separate ledger database (fail closed)."""
        if not (self.provider and self.provider.live):
            return None
        url = self.settings.live_ledger_database_url
        if not url:
            raise LedgerError("LIVE_LEDGER_DATABASE_URL is required for a live provider (the ledger database, "
                              "e.g. dbname=risklens_ledger); refusing to start without live-call accounting")
        timeout = self.settings.db_connect_timeout
        budget = LiveBudget(lambda: psycopg.connect(url, row_factory=dict_row, autocommit=True, connect_timeout=timeout),
                            self.settings.investigation_live_token_budget, ledger_id=self.settings.live_ledger_id,
                            purpose="live", source_database=database_name(self.settings.database_url))
        budget.ensure()
        return budget

    def connect(self):
        return psycopg.connect(self.settings.database_url, row_factory=dict_row, autocommit=True,
                               connect_timeout=self.settings.db_connect_timeout,
                               options=f"-c statement_timeout={self.settings.db_statement_timeout_ms}")

    def record_call(self, job_id, **fields):
        """Per-call metadata in the job database (all providers). For live calls the authoritative
        accounting is the ledger database; reserved/charged here are a copy for monitoring."""
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO provider_calls (job_id, provider, model, live, outcome, request_id, input_tokens, "
                "output_tokens, latency_ms, reserved_tokens, charged_tokens, reasoning_tokens, settled, finish_reason) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (job_id, fields["provider"], fields["model"], fields["live"], fields["outcome"],
                 fields["request_id"], fields["input_tokens"], fields["output_tokens"], fields["latency_ms"],
                 fields.get("reserved_tokens"), fields.get("charged_tokens"), fields.get("reasoning_tokens"),
                 fields.get("settled", True), fields.get("finish_reason")))
        obs.record_provider_call(fields["provider"], fields["live"], fields["outcome"], fields["latency_ms"],
                                 fields["input_tokens"], fields["output_tokens"])

    def versions(self) -> dict:
        with self.connect() as connection:
            try:
                corpus = [dict(r) for r in self.retriever.corpus_versions(connection)]
            except psycopg.Error:
                corpus = []
        return {
            **execution_versions(self.strategy), "strategy": self.strategy,
            "prompt_sha256": prompts.baseline_prompt_sha256() if self.strategy == "baseline" else prompts.prompt_sha256(),
            "tool_schema_sha256": tool_schema_sha256(), "result_schema_version": RESULT_SCHEMA_VERSION,
            "provider": self.provider.name if self.provider else None,
            "model": self.provider.model if self.provider else None,
            "live": bool(self.provider and self.provider.live),
            "rag_index_id": self.retriever.index_id, "corpus": corpus,
            "langgraph": metadata.version("langgraph"), "openai_sdk": metadata.version("openai"),
            "limits": {k: getattr(self.settings, k) for k in (
                "investigation_max_rounds", "investigation_question_max_rounds", "investigation_max_tool_calls",
                "investigation_max_output_tokens_per_call", "investigation_max_output_tokens",
                "investigation_max_input_tokens", "investigation_max_seconds", "investigation_max_repairs",
                "investigation_provider_timeout_seconds", "investigation_provider_max_retries")},
        }

    def run_once(self) -> dict | None:
        """Claim and process one job. Returns the job's final row values, or None if idle."""
        compatible = execution_versions(self.strategy)
        with self.connect() as connection:
            job = jobs.claim(connection, self.worker_id, self.settings.investigation_lease_seconds, compatible)
            if job is None:
                self._report_incompatible(connection, compatible)
        if job is None:
            return None
        if job["attempts"] == 1 and job.get("created_at") is not None:
            waited = (datetime.now(UTC) - job["created_at"]).total_seconds()
            obs.QUEUE_WAIT.labels(obs.bounded(job["kind"], obs.JOB_KINDS)).observe(max(waited, 0))
        return self.process(job)

    def _report_incompatible(self, connection, compatible: dict):
        """Record on each waiting job this worker refuses why it will not run it (shown by the API and
        the dashboard, and appended once to the case's audit history), and log it once per process."""
        for row in jobs.incompatible_waiting(connection, compatible):
            recorded = jobs.record_waiting(connection, row, compatible)
            if row["id"] in self.refused:
                continue
            if len(self.refused) > 10000:
                self.refused.clear()
            self.refused.add(row["id"])
            reason = recorded or row["waiting_reason"] or "VERSION_MISMATCH"
            obs.JOBS_REFUSED.labels("legacy_unversioned" if reason == "LEGACY_UNVERSIONED" else "version_mismatch").inc()
            if reason == "LEGACY_UNVERSIONED":
                log.warning("Not running question job %s: it was created before versions were recorded, so no "
                            "worker can tell what it was requested for. An operator can cancel it "
                            "(python -m investigation.admin cancel).", row["id"])
            else:
                log.warning("Not running %s job %s: requested for %s, but this worker runs %s. Rebuild and recreate "
                            "the investigation worker from the same source as the API, or cancel the job "
                            "(python -m investigation.admin cancel).", row["kind"], row["id"],
                            row["requested_versions"], compatible)

    def process(self, job: dict) -> dict:
        """Run one claimed job inside a span whose parent is the trace context stored at creation."""
        attributes = {"job.id": str(job["id"]), "job.kind": job["kind"], "case.id": str(job["case_id"]),
                      "job.strategy": self.strategy, "job.attempts": job["attempts"]}
        with tracing.span("job.execute", attributes, parent=tracing.extract(job.get("trace_context"))) as current:
            outcome = self._process(job)
            tracing.set_attributes(current, {"job.status": outcome["status"], "job.reason": outcome["reason"]})
            if outcome["status"] == "failed":
                tracing.fail(current, outcome["reason"])
            return outcome

    def _process(self, job: dict) -> dict:
        started = time.perf_counter()

        def finish(status, reason, result=None, usage=None, actions=None, evidence=None):
            with self.connect() as connection:
                if not jobs.finish(connection, job, self.worker_id, status, reason, result, usage, actions,
                                   evidence):
                    log.warning("Lost the lease on job %s; result discarded", job["id"])
            pclass = obs.provider_class(self.provider.name, self.provider.live) if self.provider else "none"
            kind = obs.bounded(job["kind"], obs.JOB_KINDS)
            obs.INVESTIGATION_RUNS.labels(kind, pclass, status, obs.code(reason)).inc()
            obs.INVESTIGATION_DURATION.labels(kind, pclass, status).observe(time.perf_counter() - started)
            return {"job_id": str(job["id"]), "status": status, "reason": reason}

        if job["attempts"] > self.settings.investigation_max_attempts:
            return finish("failed", "ATTEMPTS_EXHAUSTED", {"detail": f"Claimed {job['attempts']} times"})
        if self.provider is None:
            return finish("failed", "PROVIDER_DISABLED",
                          {"detail": "Set INVESTIGATION_PROVIDER to fake or openai and restart the worker"})
        versions = self.versions()
        job["versions"] = versions
        with self.connect() as connection:
            jobs.set_versions(connection, job["id"], self.worker_id, versions)
            jobs.audit(connection, job["merchant_id"], job["transaction_id"], f"{job['kind']}.started",
                       {"job_id": str(job["id"]), "attempt": job["attempts"], "worker": self.worker_id})
        stop = threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(job["id"], stop), daemon=True)
        beat.start()
        try:
            state, resumed = agent.run(self.graph, job, self.settings, self.strategy)
        finally:
            stop.set()
            beat.join(5)
        outcome = state.get("outcome") or agent.ended("incomplete", "NO_OUTCOME")
        usage = {**agent.usage_summary(state, self.settings, self.provider), "resumed": resumed}
        result = {k: v for k, v in outcome.items() if k not in ("status", "reason")}
        return finish(outcome["status"], outcome["reason"], result, usage, state.get("actions", []),
                      evidence_snapshot(state))

    def _heartbeat(self, job_id, stop: threading.Event):
        interval = max(1.0, self.settings.investigation_lease_seconds / 3)
        while not stop.wait(interval):
            try:
                with self.connect() as connection:
                    jobs.heartbeat(connection, job_id, self.worker_id, self.settings.investigation_lease_seconds)
            except psycopg.Error:
                log.warning("Heartbeat failed for job %s", job_id, exc_info=True)

    def close(self):
        self.pool.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = InvestigationSettings()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    tracing.configure("risklens-investigation-worker")  # only when RISKLENS_TRACING is set
    worker = Worker(settings)
    if obs.start_server_from_env() and worker.budget is not None:
        obs.register_once("ledger", obs.LedgerCollector(worker.budget))
    log.info("Investigation worker %s: provider=%s model=%s live=%s concurrency=%d", worker.worker_id,
             settings.investigation_provider, worker.provider.model if worker.provider else None,
             bool(worker.provider and worker.provider.live), settings.investigation_worker_concurrency)

    def loop():
        while not stop.is_set():
            try:
                if worker.run_once() is None:
                    stop.wait(settings.investigation_poll_seconds)
            except Exception:
                log.exception("Investigation job failed unexpectedly; the lease will expire and it will be retried")
                stop.wait(settings.investigation_poll_seconds)

    with ThreadPoolExecutor(settings.investigation_worker_concurrency) as pool:
        for _ in range(settings.investigation_worker_concurrency):
            pool.submit(loop)
    worker.close()


if __name__ == "__main__":
    main()
