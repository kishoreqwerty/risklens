"""Per-job run diagnostics, exported before the evaluation harness deletes its rows.

One JSON file per job: status, versions, usage, the action log (exact tool arguments, tool errors,
validation failures with the rejection message and the rejected output, repairs), every provider
call (outcome, finish reason, tokens, latency, reservation and charge) and, when a ledger is used,
its ledger calls. Counts of initial requests, repairs and transport retries are derived from them.

Usage wording: tokens of live calls are provider-reported usage; tokens of the fake provider are
estimates (characters / 4); ledger charges are budget accounting (reported usage, or the full
reservation for ambiguous outcomes), not usage.

Files are written atomically and checked for configured secret values first; on any failure the
caller keeps the job's rows for recovery instead of deleting them. Output goes to the git-ignored
artifacts/ directory.
"""

import json
import os
import re
from pathlib import Path

SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)", re.IGNORECASE)


class ExportError(Exception):
    pass


def secret_values() -> set[str]:
    """Values of configured credentials (environment variables and the API's merchant keys)."""
    values = {v for k, v in os.environ.items() if SECRET_NAME.search(k) and v and len(v) >= 12}
    try:
        keys = json.loads(os.environ.get("MERCHANT_API_KEYS", "{}"))
        values |= {str(v) for v in keys.values() if len(str(v)) >= 12}
    except ValueError:
        pass
    return values


def derived_counts(job: dict, calls: list[dict]) -> dict:
    usage = job.get("usage") or {}
    rounds, repairs = usage.get("rounds") or 0, usage.get("repairs") or 0
    return {
        "provider_attempts": len(calls),
        "answered_requests": rounds,  # one per round; includes repair rounds
        "initial_requests": rounds - repairs,
        "repairs": repairs,
        "transport_retries": usage.get("retries") or 0,
        "unanswered_attempts": sum(1 for c in calls if c["outcome"] != "ok"),
        "validation_failures": [{k: a.get(k) for k in ("round", "tool", "error", "problem", "finish_reason")}
                                for a in job.get("actions") or [] if a.get("accepted") is False],
    }


def collect(db, job_id: str, ledger=None) -> dict:
    job = db.execute(
        "SELECT id, merchant_id, case_id, kind, status, status_reason, attempts, versions, requested_versions, usage, "
        "actions, result, created_at, started_at, finished_at FROM investigation_jobs WHERE id=%s",
        (str(job_id),)).fetchone()
    if job is None:
        raise ExportError(f"job {job_id} not found")
    calls = db.execute(
        "SELECT id, provider, model, live, outcome, finish_reason, input_tokens, output_tokens, reasoning_tokens, "
        "reserved_tokens, charged_tokens, settled, latency_ms, request_id, created_at FROM provider_calls "
        "WHERE job_id=%s ORDER BY id", (str(job_id),)).fetchall()
    # The reservation dry run accounts the fake provider as if live: its tokens are still estimates.
    live = any(c["live"] and c["provider"] != "fake" for c in calls)
    ledger_calls = None
    if ledger is not None:
        with ledger.connect() as connection:
            ledger_calls = [dict(r) for r in connection.execute(
                "SELECT id, outcome, reserved_tokens, charged_tokens, input_tokens, output_tokens, reasoning_tokens, "
                "latency_ms, settled, created_at, settled_at FROM ledger_calls WHERE ledger_id=%s AND job_id=%s "
                "ORDER BY id", (ledger.ledger_id, str(job_id))).fetchall()]
    job = dict(job)
    return {
        "job": {k: job[k] for k in ("id", "case_id", "kind", "status", "status_reason", "attempts", "versions",
                                    "requested_versions", "usage", "created_at", "started_at", "finished_at")},
        "token_basis": ("provider-reported usage" if live else
                        "estimates (characters / 4) from the fake or scripted provider; not usage"),
        "actions": job.get("actions") or [],
        "result": job.get("result"),
        "provider_calls": [dict(c) for c in calls],
        "ledger_calls": ledger_calls,
        "ledger_note": None if ledger_calls is None else (
            "Ledger charges are budget accounting: reported usage for answered calls, the full reservation for "
            "ambiguous outcomes, 0 for definitive refusals. Reservations are upper bounds, not usage."),
        "counts": derived_counts(job, [dict(c) for c in calls]),
    }


def export(db, job_id: str, path: Path, ledger=None) -> Path:
    """Write one job's diagnostics atomically. Raises ExportError (nothing written) on any problem."""
    try:
        text = json.dumps(collect(db, job_id, ledger), indent=2, default=str)
    except ExportError:
        raise
    except Exception as error:
        raise ExportError(f"could not collect diagnostics for {job_id}: {type(error).__name__}") from error
    leaked = [v for v in secret_values() if v in text]
    if leaked:
        raise ExportError(f"diagnostics for {job_id} contain {len(leaked)} configured secret value(s); not written")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text)
        tmp.replace(path)
    except OSError as error:
        raise ExportError(f"could not write {path}: {type(error).__name__}") from error
    return path
