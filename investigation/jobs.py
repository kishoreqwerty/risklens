"""Investigation job persistence: idempotent creation, leased claiming, fenced completion, audit."""

import hashlib
import json
from dataclasses import dataclass
from uuid import uuid4

from psycopg.types.json import Jsonb

from investigation.versions import execution_versions
from observability import tracing

TERMINAL = ("completed", "incomplete", "failed")
# Jobs created before migration 007 have no stored requested_versions; for investigations the
# idempotency key "investigation:<case>:<agent>:<prompt>" still says which versions were requested.
LEGACY_REQUESTED = ("CASE WHEN kind = 'investigation' THEN jsonb_build_object('agent_version', "
                    "split_part(dedup_key, ':', 3), 'prompt_version', split_part(dedup_key, ':', 4)) END")
VIEW_COLUMNS = ("id, merchant_id, case_id, transaction_id, kind, status, status_reason, question, attempts, versions, "
                "result, usage, actions, created_at, started_at, finished_at, "
                f"coalesce(requested_versions, {LEGACY_REQUESTED}) AS requested_versions, "
                "requested_versions IS NOT NULL AS requested_versions_recorded, "
                "waiting_reason, waiting_detail, waiting_since")
# A worker may run a job only if the versions it was requested for match the worker's own.
# Questions created before migration 007 carry no versions at all, so no worker can tell what they
# were requested for: they are never claimed automatically (Phase 7). Before, any worker ran them.
# An operator ends them with `python -m investigation.admin cancel` (docs/OPERATIONS.md).
COMPATIBLE = ("(CASE WHEN requested_versions IS NOT NULL THEN requested_versions = %(versions)s "
              "WHEN kind = 'investigation' THEN split_part(dedup_key, ':', 3) = %(agent)s "
              "AND split_part(dedup_key, ':', 4) = %(prompt)s ELSE FALSE END)")
WAITING = "(status='queued' OR (status='running' AND lease_expires_at < now()))"
OPERATOR_CANCELLED = "OPERATOR_CANCELLED"
# Backpressure (Phase 7): unfinished jobs occupy queue capacity. That includes running jobs (also with
# an expired lease, until a worker reclaims or an operator cancels them) and queued jobs waiting for a
# compatible worker. A slot is released when the job reaches a TERMINAL status: finished by a worker, or
# cancelled by an operator (failed / OPERATOR_CANCELLED).
UNFINISHED = "status IN ('queued', 'running')"
# Serializes admission across every API process for the length of one transaction, so two new jobs can
# never both take the last slot. Workers and reads never take it.
ADMISSION_LOCK = "SELECT pg_advisory_xact_lock(hashtext('risklens_investigation_job_admission'))"


class Conflict(Exception):
    pass


@dataclass(frozen=True)
class QueueLimits:
    per_merchant: int
    total: int
    retry_after_seconds: int


class QueueFull(Exception):
    """A new job was refused because the merchant's or the shared queue is at its limit. Nothing was written."""

    def __init__(self, scope: str, limit: int, unfinished: int, retry_after_seconds: int):
        super().__init__(f"{scope} job queue is full ({unfinished} unfinished, limit {limit})")
        self.scope, self.limit, self.unfinished, self.retry_after_seconds = scope, limit, unfinished, retry_after_seconds


def queue_depth(connection, merchant_id: str) -> dict:
    """Unfinished jobs: this merchant's and the shared queue's total."""
    return connection.execute(
        f"SELECT count(*) FILTER (WHERE merchant_id=%s) AS merchant, count(*) AS total FROM investigation_jobs "
        f"WHERE {UNFINISHED}", (merchant_id,)).fetchone()


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def audit(connection, merchant_id, transaction_id, event_type, payload):
    connection.execute(
        "INSERT INTO audit_records (merchant_id, transaction_id, event_type, payload) VALUES (%s,%s,%s,%s)",
        (merchant_id, transaction_id, event_type, Jsonb(payload)))


def find_case(connection, merchant_id: str, case_id) -> dict | None:
    return connection.execute("SELECT id, transaction_id FROM review_cases WHERE id=%s AND merchant_id=%s",
                              (str(case_id), merchant_id)).fetchone()


def create_job(connection, merchant_id: str, case: dict, kind: str, dedup_key: str, question: dict | None,
               requested_versions: dict | None = None, actor: dict | None = None, limits: QueueLimits | None = None):
    """Insert or return the existing job for (merchant, dedup_key). Returns (job, created).
    requested_versions defaults to the ReAct agent's; the evaluation runner passes the baseline's.
    With tracing on, the creating span's W3C context is stored so the worker continues the trace.

    With `limits` (the API), admission is serialized by ADMISSION_LOCK. An existing job for the key is
    returned first (idempotency holds even when the queue is full; a different request under the key is
    still a Conflict). Only a new job is checked against the limits, and QueueFull leaves no job row and no
    `<kind>.requested` audit record."""
    request = {"kind": kind, "case_id": str(case["id"]), "question": question}
    request_hash = _hash(request)
    versions = requested_versions or execution_versions()
    with tracing.span("job.create", {"job.kind": kind, "case.id": str(case["id"]),
                                     "job.requested_agent": versions["agent_version"]}) as current:
        carrier = tracing.inject()
        with connection.transaction():
            if limits is not None:
                connection.execute(ADMISSION_LOCK)
                found = _existing(connection, merchant_id, dedup_key, request_hash, current)
                if found is not None:
                    return found, False
                depth = queue_depth(connection, merchant_id)
                for scope, limit, unfinished in (("merchant", limits.per_merchant, depth["merchant"]),
                                                 ("total", limits.total, depth["total"])):
                    if unfinished >= limit:
                        tracing.fail(current, "QUEUE_FULL")
                        raise QueueFull(scope, limit, unfinished, limits.retry_after_seconds)
            row = connection.execute(
                f"INSERT INTO investigation_jobs (id, merchant_id, case_id, transaction_id, kind, dedup_key, request_hash, "
                f"question, requested_versions, trace_context) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                f"ON CONFLICT (merchant_id, dedup_key) DO NOTHING RETURNING {VIEW_COLUMNS}",
                (str(uuid4()), merchant_id, str(case["id"]), str(case["transaction_id"]), kind, dedup_key, request_hash,
                 Jsonb(question) if question else None, Jsonb(versions), Jsonb(carrier) if carrier else None)).fetchone()
            if row is not None:
                audit(connection, merchant_id, case["transaction_id"], f"{kind}.requested",
                      {"job_id": str(row["id"]), "case_id": str(case["id"]), "kind": kind, "question": question,
                       "requested_by": actor})
                tracing.set_attributes(current, {"job.id": str(row["id"]), "job.created": True})
                return row, True
        return _existing(connection, merchant_id, dedup_key, request_hash, current), False


def _existing(connection, merchant_id: str, dedup_key: str, request_hash: str, current) -> dict | None:
    """The job already stored for (merchant, dedup_key), or None; Conflict if it was for a different request."""
    existing = connection.execute(
        f"SELECT {VIEW_COLUMNS}, request_hash FROM investigation_jobs WHERE merchant_id=%s AND dedup_key=%s",
        (merchant_id, dedup_key)).fetchone()
    if existing is None:
        return None
    if existing["request_hash"] != request_hash:
        tracing.fail(current, "IDEMPOTENCY_CONFLICT")
        raise Conflict("Idempotency key already used for a different request")
    existing.pop("request_hash")
    tracing.set_attributes(current, {"job.id": str(existing["id"]), "job.created": False})
    return existing


def investigation_dedup_key(case_id, strategy: str = "react") -> str:
    # One investigation per case and agent/prompt version; a new version allows a new run.
    versions = execution_versions(strategy)
    return f"investigation:{case_id}:{versions['agent_version']}:{versions['prompt_version']}"


def get_job(connection, merchant_id: str, case_id, job_id, kind: str) -> dict | None:
    return connection.execute(
        f"SELECT {VIEW_COLUMNS} FROM investigation_jobs WHERE id=%s AND merchant_id=%s AND case_id=%s AND kind=%s",
        (str(job_id), merchant_id, str(case_id), kind)).fetchone()


def list_jobs(connection, merchant_id: str, case_id, kind: str, limit: int = 20) -> list[dict]:
    return connection.execute(
        f"SELECT {VIEW_COLUMNS} FROM investigation_jobs WHERE merchant_id=%s AND case_id=%s AND kind=%s "
        "ORDER BY created_at DESC, id DESC LIMIT %s", (merchant_id, str(case_id), kind, limit)).fetchall()


def _compat_params(versions: dict) -> dict:
    return {"versions": Jsonb(versions), "agent": versions["agent_version"], "prompt": versions["prompt_version"]}


def claim(connection, worker_id: str, lease_seconds: int, versions: dict) -> dict | None:
    """Claim the oldest compatible queued job, or a compatible running job whose lease expired.

    Jobs requested for other versions are never claimed (attempts stay unchanged), so a stale
    worker cannot run them and they are not retried; they wait for a compatible worker."""
    return connection.execute(
        "UPDATE investigation_jobs SET status='running', attempts=attempts+1, lease_owner=%(worker)s, "
        "lease_expires_at = now() + make_interval(secs => %(lease)s), started_at=coalesce(started_at, now()), "
        "updated_at=now(), waiting_reason=NULL, waiting_detail=NULL, waiting_since=NULL "
        f"WHERE id = (SELECT id FROM investigation_jobs WHERE {WAITING} AND {COMPATIBLE} "
        "ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *",
        {"worker": worker_id, "lease": lease_seconds, **_compat_params(versions)}).fetchone()


def incompatible_waiting(connection, versions: dict, limit: int = 20) -> list[dict]:
    """Waiting jobs this worker must not run: requested for other versions, or legacy unversioned questions."""
    return connection.execute(
        f"SELECT id, kind, merchant_id, case_id, transaction_id, waiting_reason, waiting_detail, "
        f"requested_versions IS NULL AND kind = 'question' AS legacy_unversioned, "
        f"coalesce(requested_versions, {LEGACY_REQUESTED}) AS requested_versions "
        f"FROM investigation_jobs WHERE {WAITING} AND NOT {COMPATIBLE} ORDER BY created_at, id LIMIT %(limit)s",
        {**_compat_params(versions), "limit": limit}).fetchall()


def record_waiting(connection, row: dict, worker_versions: dict) -> str | None:
    """Record on the job why this worker will not run it, once per reason and worker version.

    Returns the reason when it was newly recorded (an audit record `<kind>.waiting` is added then),
    or None if the same refusal was already recorded. Never changes status, attempts or history."""
    reason = "LEGACY_UNVERSIONED" if row["legacy_unversioned"] else "VERSION_MISMATCH"
    detail = {"requested_versions": row["requested_versions"], "worker_versions": worker_versions}
    with connection.transaction():
        updated = connection.execute(
            "UPDATE investigation_jobs SET waiting_reason=%s, waiting_detail=%s, "
            "waiting_since=coalesce(waiting_since, now()), updated_at=now() "
            f"WHERE id=%s AND {WAITING} AND (waiting_reason IS DISTINCT FROM %s "
            "OR waiting_detail->'worker_versions' IS DISTINCT FROM %s) RETURNING id",
            (reason, Jsonb(detail), str(row["id"]), reason, Jsonb(worker_versions))).fetchone()
        if updated is None:
            return None
        audit(connection, row["merchant_id"], row["transaction_id"], f"{row['kind']}.waiting",
              {"job_id": str(row["id"]), "case_id": str(row["case_id"]), "reason": reason, **detail})
    return reason


def waiting_jobs(connection, limit: int = 100) -> list[dict]:
    """Every job that has not finished, oldest first, with any recorded waiting reason (operators)."""
    return connection.execute(
        f"SELECT id, merchant_id, case_id, kind, status, attempts, created_at, lease_expires_at, waiting_reason, "
        f"waiting_detail, waiting_since, coalesce(requested_versions, {LEGACY_REQUESTED}) AS requested_versions, "
        "requested_versions IS NOT NULL AS requested_versions_recorded "
        "FROM investigation_jobs WHERE status IN ('queued', 'running') ORDER BY created_at, id LIMIT %s",
        (limit,)).fetchall()


def cancel(connection, job_id, operator: str, note: str) -> dict | None:
    """End a waiting job as failed/OPERATOR_CANCELLED, with an audit record naming the operator.

    Only a queued job, or a running job whose lease has expired (its worker is gone), can be
    cancelled; a job a live worker holds cannot. The row is kept: nothing is deleted or rewritten
    except its status. Returns the cancelled job, or None if it was not waiting."""
    detail = {"detail": "Cancelled by an operator before it ran", "cancelled_by": operator, "note": note}
    with connection.transaction():
        row = connection.execute(
            "UPDATE investigation_jobs SET status='failed', status_reason=%s, result=%s, finished_at=now(), "
            "updated_at=now(), lease_owner=NULL, lease_expires_at=NULL "
            f"WHERE id=%s AND {WAITING} RETURNING id, merchant_id, case_id, transaction_id, kind, waiting_reason",
            (OPERATOR_CANCELLED, Jsonb(detail), str(job_id))).fetchone()
        if row is None:
            return None
        audit(connection, row["merchant_id"], row["transaction_id"], f"{row['kind']}.finished",
              {"job_id": str(row["id"]), "case_id": str(row["case_id"]), "status": "failed",
               "reason": OPERATOR_CANCELLED, "cancelled_by": {"type": "operator", "name": operator}, "note": note,
               "waiting_reason": row["waiting_reason"]})
    return row


def heartbeat(connection, job_id, worker_id: str, lease_seconds: int) -> bool:
    return connection.execute(
        "UPDATE investigation_jobs SET lease_expires_at = now() + make_interval(secs => %s), updated_at=now() "
        "WHERE id=%s AND lease_owner=%s AND status='running' RETURNING id",
        (lease_seconds, str(job_id), worker_id)).fetchone() is not None


def set_versions(connection, job_id, worker_id: str, versions: dict) -> bool:
    return connection.execute(
        "UPDATE investigation_jobs SET versions=%s, updated_at=now() WHERE id=%s AND lease_owner=%s "
        "AND status='running' RETURNING id", (Jsonb(versions), str(job_id), worker_id)).fetchone() is not None


def finish(connection, job: dict, worker_id: str, status: str, reason: str, result, usage, actions,
           evidence_snapshot: dict | None = None) -> bool:
    """Fenced: only the current lease owner can finish the job. Returns False if the lease was lost."""
    assert status in TERMINAL
    with connection.transaction():
        row = connection.execute(
            "UPDATE investigation_jobs SET status=%s, status_reason=%s, result=%s, usage=%s, actions=%s, "
            "evidence_snapshot=%s, finished_at=now(), updated_at=now(), lease_owner=NULL, lease_expires_at=NULL "
            "WHERE id=%s AND lease_owner=%s AND status='running' RETURNING id",
            (status, reason, Jsonb(result) if result is not None else None, Jsonb(usage or {}),
             Jsonb(actions or []), Jsonb(evidence_snapshot) if evidence_snapshot is not None else None,
             str(job["id"]), worker_id)).fetchone()
        if row is None:
            return False
        audit(connection, job["merchant_id"], job["transaction_id"], f"{job['kind']}.finished",
              {"job_id": str(job["id"]), "status": status, "reason": reason, "usage": usage,
               "versions": job.get("versions")})
    return True
