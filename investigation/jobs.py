"""Investigation job persistence: idempotent creation, leased claiming, fenced completion, audit."""

import hashlib
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from investigation.prompts import PROMPT_VERSION
from investigation.versions import AGENT_VERSION

TERMINAL = ("completed", "incomplete", "failed")
VIEW_COLUMNS = ("id, merchant_id, case_id, transaction_id, kind, status, status_reason, question, attempts, versions, "
                "result, usage, actions, created_at, started_at, finished_at")


class Conflict(Exception):
    pass


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def audit(connection, merchant_id, transaction_id, event_type, payload):
    connection.execute(
        "INSERT INTO audit_records (merchant_id, transaction_id, event_type, payload) VALUES (%s,%s,%s,%s)",
        (merchant_id, transaction_id, event_type, Jsonb(payload)))


def find_case(connection, merchant_id: str, case_id) -> dict | None:
    return connection.execute("SELECT id, transaction_id FROM review_cases WHERE id=%s AND merchant_id=%s",
                              (str(case_id), merchant_id)).fetchone()


def create_job(connection, merchant_id: str, case: dict, kind: str, dedup_key: str, question: dict | None):
    """Insert or return the existing job for (merchant, dedup_key). Returns (job, created)."""
    request = {"kind": kind, "case_id": str(case["id"]), "question": question}
    request_hash = _hash(request)
    with connection.transaction():
        row = connection.execute(
            f"INSERT INTO investigation_jobs (id, merchant_id, case_id, transaction_id, kind, dedup_key, request_hash, "
            f"question) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (merchant_id, dedup_key) DO NOTHING "
            f"RETURNING {VIEW_COLUMNS}",
            (str(uuid4()), merchant_id, str(case["id"]), str(case["transaction_id"]), kind, dedup_key, request_hash,
             Jsonb(question) if question else None)).fetchone()
        if row is not None:
            audit(connection, merchant_id, case["transaction_id"], f"{kind}.requested",
                  {"job_id": str(row["id"]), "case_id": str(case["id"]), "kind": kind, "question": question})
            return row, True
    existing = connection.execute(
        f"SELECT {VIEW_COLUMNS}, request_hash FROM investigation_jobs WHERE merchant_id=%s AND dedup_key=%s",
        (merchant_id, dedup_key)).fetchone()
    if existing["request_hash"] != request_hash:
        raise Conflict("Idempotency key already used for a different request")
    existing.pop("request_hash")
    return existing, False


def investigation_dedup_key(case_id) -> str:
    # One investigation per case and agent/prompt version; a new version allows a new run.
    return f"investigation:{case_id}:{AGENT_VERSION}:{PROMPT_VERSION}"


def get_job(connection, merchant_id: str, case_id, job_id, kind: str) -> dict | None:
    return connection.execute(
        f"SELECT {VIEW_COLUMNS} FROM investigation_jobs WHERE id=%s AND merchant_id=%s AND case_id=%s AND kind=%s",
        (str(job_id), merchant_id, str(case_id), kind)).fetchone()


def claim(connection, worker_id: str, lease_seconds: int) -> dict | None:
    """Claim the oldest queued job, or a running job whose lease expired (worker died)."""
    return connection.execute(
        "UPDATE investigation_jobs SET status='running', attempts=attempts+1, lease_owner=%s, "
        "lease_expires_at = now() + make_interval(secs => %s), started_at=coalesce(started_at, now()), "
        "updated_at=now() WHERE id = (SELECT id FROM investigation_jobs WHERE status='queued' OR "
        "(status='running' AND lease_expires_at < now()) ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1) "
        "RETURNING *", (worker_id, lease_seconds)).fetchone()


def heartbeat(connection, job_id, worker_id: str, lease_seconds: int) -> bool:
    return connection.execute(
        "UPDATE investigation_jobs SET lease_expires_at = now() + make_interval(secs => %s), updated_at=now() "
        "WHERE id=%s AND lease_owner=%s AND status='running' RETURNING id",
        (lease_seconds, str(job_id), worker_id)).fetchone() is not None


def set_versions(connection, job_id, worker_id: str, versions: dict) -> bool:
    return connection.execute(
        "UPDATE investigation_jobs SET versions=%s, updated_at=now() WHERE id=%s AND lease_owner=%s "
        "AND status='running' RETURNING id", (Jsonb(versions), str(job_id), worker_id)).fetchone() is not None


def finish(connection, job: dict, worker_id: str, status: str, reason: str, result, usage, actions) -> bool:
    """Fenced: only the current lease owner can finish the job. Returns False if the lease was lost."""
    assert status in TERMINAL
    with connection.transaction():
        row = connection.execute(
            "UPDATE investigation_jobs SET status=%s, status_reason=%s, result=%s, usage=%s, actions=%s, "
            "finished_at=now(), updated_at=now(), lease_owner=NULL, lease_expires_at=NULL "
            "WHERE id=%s AND lease_owner=%s AND status='running' RETURNING id",
            (status, reason, Jsonb(result) if result is not None else None, Jsonb(usage or {}),
             Jsonb(actions or []), str(job["id"]), worker_id)).fetchone()
        if row is None:
            return False
        audit(connection, job["merchant_id"], job["transaction_id"], f"{job['kind']}.finished",
              {"job_id": str(job["id"]), "status": status, "reason": reason, "usage": usage,
               "versions": job.get("versions")})
    return True
