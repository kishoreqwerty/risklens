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
from concurrent.futures import ThreadPoolExecutor
from importlib import metadata
from uuid import uuid4

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from investigation import agent, jobs, prompts
from investigation.budget import LiveBudget
from investigation.providers import FakeProvider, OpenAIProvider
from investigation.rag import Retriever
from investigation.schemas import RESULT_SCHEMA_VERSION
from investigation.settings import InvestigationSettings
from investigation.tools import TOOL_SCHEMA_VERSION, tool_schema_sha256
from investigation.versions import AGENT_VERSION, execution_versions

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
    def __init__(self, settings, provider=None, retriever=None, worker_id=None, sleep=None):
        self.refused: set = set()  # jobs already reported as requested for other versions
        self.settings = settings
        self.provider = provider if provider is not None else make_provider(settings)
        self.retriever = retriever if retriever is not None else Retriever(settings)
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid4().hex[:8]}"
        self.pool = ConnectionPool(settings.database_url, min_size=1, max_size=4, open=True,
                                   kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        self.checkpointer = PostgresSaver(self.pool)
        self.checkpointer.setup()
        options = {"sleep": sleep} if sleep else {}
        self.budget = LiveBudget(self.connect, settings.investigation_live_token_budget)
        self.graph = agent.build_graph(settings, self.provider, self.retriever, self.connect, self.record_call,
                                       self.budget, self.checkpointer, **options) if self.provider else None

    def connect(self):
        return psycopg.connect(self.settings.database_url, row_factory=dict_row, autocommit=True,
                               connect_timeout=self.settings.db_connect_timeout,
                               options=f"-c statement_timeout={self.settings.db_statement_timeout_ms}")

    def record_call(self, job_id, **fields):
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO provider_calls (job_id, provider, model, live, outcome, request_id, input_tokens, "
                "output_tokens, latency_ms) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (job_id, fields["provider"], fields["model"], fields["live"], fields["outcome"],
                 fields["request_id"], fields["input_tokens"], fields["output_tokens"], fields["latency_ms"]))

    def versions(self) -> dict:
        with self.connect() as connection:
            try:
                corpus = [dict(r) for r in self.retriever.corpus_versions(connection)]
            except psycopg.Error:
                corpus = []
        return {
            "agent_version": AGENT_VERSION, "prompt_version": prompts.PROMPT_VERSION,
            "prompt_sha256": prompts.prompt_sha256(), "tool_schema_version": TOOL_SCHEMA_VERSION,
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
        compatible = execution_versions()
        with self.connect() as connection:
            job = jobs.claim(connection, self.worker_id, self.settings.investigation_lease_seconds, compatible)
            if job is None:
                self._report_incompatible(connection, compatible)
        if job is None:
            return None
        return self.process(job)

    def _report_incompatible(self, connection, compatible: dict):
        """Log each waiting job this worker refuses because it was requested for other versions."""
        for row in jobs.incompatible_waiting(connection, compatible):
            if row["id"] in self.refused:
                continue
            if len(self.refused) > 10000:
                self.refused.clear()
            self.refused.add(row["id"])
            log.warning("Not running %s job %s: requested for %s, but this worker runs %s. Rebuild and recreate "
                        "the investigation worker from the same source as the API.", row["kind"], row["id"],
                        row["requested_versions"], compatible)

    def process(self, job: dict) -> dict:
        def finish(status, reason, result=None, usage=None, actions=None, evidence=None):
            with self.connect() as connection:
                if not jobs.finish(connection, job, self.worker_id, status, reason, result, usage, actions,
                                   evidence):
                    log.warning("Lost the lease on job %s; result discarded", job["id"])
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
            state, resumed = agent.run(self.graph, job, self.settings)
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
    worker = Worker(settings)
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
