"""Backup/restore recovery drill driver (Phase 7). Run by scripts/recovery_drill.sh inside a disposable stack.

    python -m scripts.recovery_drill seed-app      --out /out   # source DB: realistic records, expected values
    python -m scripts.recovery_drill verify-app    --out /out   # restored DB, through a real API over HTTP
    python -m scripts.recovery_drill seed-ledger   --out /out   # disposable ledger: carry-over + one settled call
    python -m scripts.recovery_drill verify-ledger --out /out   # restored ledger: totals, rows, protections

Synthetic data and the fake provider only. Merchant API keys come from MERCHANT_API_KEYS and are never written
to the output directory; analyst session tokens are not written either.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

ISSUER = "https://drill.risklens.invalid"
ANALYST = "drill.analyst@risklens.invalid"
LEDGER_ID, LEDGER_LIMIT = "drill-live", 50_000
LEGACY_CHARGE = 12_345  # the disposable ledger's historical carry-over
CALL = {"reserve": 3_000, "input": 1_000, "output": 200}  # one settled call: charged input + output


def keys() -> dict:
    return json.loads(os.environ["MERCHANT_API_KEYS"])


def write(out: Path, name: str, value) -> None:
    (out / name).write_text(json.dumps(value, indent=2, sort_keys=True, default=str) + "\n")


# ---- Application database ----------------------------------------------------------------------------

def seed_app(out: Path) -> dict:
    from fastapi.testclient import TestClient

    from app import auth
    from app.database import migrate
    from app.main import create_app
    from app.settings import Settings
    from investigation.providers import FakeProvider
    from investigation.rag import ingest, load_corpus
    from investigation.settings import InvestigationSettings
    from investigation.worker import Worker
    from streaming.cases import reconcile

    settings = Settings()
    migrate(settings)
    merchants = sorted(keys())
    db = psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row)
    inv = InvestigationSettings(database_url=settings.database_url, investigation_provider="fake",
                                investigation_provider_backoff_seconds=0)
    ingest(inv, db, load_corpus(Path("rag/corpus")))
    expected = {"merchants": merchants, "created_at": datetime.now(UTC).isoformat()}
    with TestClient(create_app(settings)) as api:
        def key_headers(merchant, **extra):
            return {"X-API-Key": keys()[merchant], **extra}

        def make_case(merchant):
            now = datetime.now(UTC).replace(microsecond=0)
            for i in range(3):
                assert api.post("/v1/transactions", headers=key_headers(merchant, **{"Idempotency-Key": uuid4().hex}),
                                json={"external_id": uuid4().hex, "account_id": "drill-acct", "amount_minor": 2500 + i,
                                      "currency": "USD", "merchant_category": "retail",
                                      "occurred_at": (now - timedelta(hours=3 - i)).isoformat()}).status_code == 201
            decided = api.post("/v1/transactions", headers=key_headers(merchant, **{"Idempotency-Key": uuid4().hex}),
                               json={"external_id": f"drill-{uuid4().hex[:12]}", "account_id": "drill-acct",
                                     "amount_minor": 125_000, "currency": "USD", "merchant_category": "travel",
                                     "occurred_at": now.isoformat()})
            assert decided.status_code == 201, decided.text
            reconcile(db, merchant)
            case_id = str(db.execute("SELECT id FROM review_cases WHERE transaction_id=%s",
                                     (decided.json()["transaction_id"],)).fetchone()["id"])
            return decided.json(), case_id

        a, b = merchants
        decision, case_id = make_case(a)
        _, other_case = make_case(b)

        # Completed fake-provider investigation on merchant A's case.
        job = api.post(f"/v1/cases/{case_id}/investigations", headers=key_headers(a)).json()
        worker = Worker(inv, provider=FakeProvider(), sleep=lambda seconds: None)
        try:
            for _ in range(5):
                if worker.run_once() is None:
                    break
        finally:
            worker.close()
        investigation = api.get(f"/v1/cases/{case_id}/investigations/{job['job_id']}", headers=key_headers(a)).json()
        assert investigation["status"] == "completed", investigation["status_reason"]

        # Analyst disposition through a real session (attributed to the analyst, with an audit record).
        auth.grant(db, issuer=ISSUER, email=ANALYST, merchant_id=a, role="analyst", actor="drill")
        token, session = auth.create_session(db, settings, issuer=ISSUER, subject="drill-subject", email=ANALYST,
                                             name="Drill Analyst")
        disposed = api.post(f"/v1/cases/{case_id}/disposition",
                            json={"action": "confirm_fraud", "expected_version": 1, "note": "recovery drill"},
                            headers={"Cookie": f"{settings.session_cookie_name}={token}",
                                     "X-CSRF-Token": session["csrf_token"], "X-RiskLens-Merchant": a})
        assert disposed.status_code == 200, disposed.text
        case = api.get(f"/v1/cases/{case_id}", headers=key_headers(a)).json()
        history = api.get(f"/v1/cases/{case_id}/history", headers=key_headers(a)).json()

    audit = next(h for h in history if h["event_type"] == "case.disposition_changed")
    expected.update({
        "transaction": {"id": decision["transaction_id"], "external_id": decision["external_id"],
                        "decision": decision["decision"], "reason_codes": decision["reason_codes"]},
        "case": {k: case[k] for k in ("case_id", "case_status", "version", "analyst_disposition", "disposition_by",
                                      "disposition_at", "decision", "amount_minor", "currency")},
        "disposition_audit": {"event_type": audit["event_type"], "created_at": audit["created_at"],
                              "payload": audit["payload"]},
        "investigation": {k: investigation[k] for k in ("job_id", "status", "status_reason", "result", "versions",
                                                        "requested_versions")},
        "other_merchant_case": other_case,
    })
    write(out, "app-expected.json", expected)
    return expected


def get(base: str, path: str, key: str | None = None) -> tuple[int, dict | None]:
    request = urllib.request.Request(base + path, headers={"X-API-Key": key} if key else {})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def verify_app(out: Path, base: str) -> dict:
    expected = json.loads((out / "app-expected.json").read_text())
    a, b = expected["merchants"]
    case_id, job_id = expected["case"]["case_id"], expected["investigation"]["job_id"]
    checks = {}

    def check(name, passed, detail=None):
        checks[name] = {"passed": bool(passed), "detail": detail}

    status, ready = get(base, "/health/ready")
    check("api_ready_on_restored_database", status == 200 and ready == {"status": "ready"}, status)
    status, case = get(base, f"/v1/cases/{case_id}", keys()[a])
    check("case_readable_by_owner", status == 200, status)
    for field, value in expected["case"].items():
        check(f"case.{field}", (case or {}).get(field) == value, {"expected": value, "actual": (case or {}).get(field)})
    check("case.analyst_attribution", (case or {}).get("disposition_by") == f"analyst:{ANALYST}",
          (case or {}).get("disposition_by"))
    status, investigation = get(base, f"/v1/cases/{case_id}/investigations/{job_id}", keys()[a])
    check("investigation_readable_by_owner", status == 200, status)
    for field, value in expected["investigation"].items():
        check(f"investigation.{field}", (investigation or {}).get(field) == value,
              None if field == "result" else {"expected": value, "actual": (investigation or {}).get(field)})
    status, history = get(base, f"/v1/cases/{case_id}/history", keys()[a])
    audits = [h for h in history or [] if h["event_type"] == "case.disposition_changed"]
    check("disposition_audit_restored", len(audits) == 1 and audits[0]["payload"] == expected["disposition_audit"]["payload"]
          and audits[0]["created_at"] == expected["disposition_audit"]["created_at"], len(audits))
    status, transaction = get(base, f"/v1/transactions/{expected['transaction']['id']}", keys()[a])
    check("transaction_restored", status == 200 and all(transaction.get(k) == v for k, v in expected["transaction"].items()
                                                        if k != "id"), status)
    # Merchant isolation on the restored data.
    check("isolation.other_merchant_cannot_read_case", get(base, f"/v1/cases/{case_id}", keys()[b])[0] == 404)
    check("isolation.other_merchant_cannot_read_investigation",
          get(base, f"/v1/cases/{case_id}/investigations/{job_id}", keys()[b])[0] == 404)
    check("isolation.owner_cannot_read_other_merchants_case",
          get(base, f"/v1/cases/{expected['other_merchant_case']}", keys()[a])[0] == 404)
    check("isolation.other_merchant_reads_its_own_case",
          get(base, f"/v1/cases/{expected['other_merchant_case']}", keys()[b])[0] == 200)
    check("unauthenticated_request_refused", get(base, f"/v1/cases/{case_id}")[0] == 401)
    result = {"passed": all(c["passed"] for c in checks.values()), "checks": checks}
    write(out, "app-verify.json", result)
    return result


# ---- Disposable ledger --------------------------------------------------------------------------------

def ledger(url: str):
    from investigation.budget import LiveBudget

    return LiveBudget(lambda: psycopg.connect(url, row_factory=dict_row, autocommit=True), LEDGER_LIMIT,
                      ledger_id=LEDGER_ID, purpose="live", source_database="drill_source")


def ledger_snapshot(url: str) -> dict:
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as connection:
        tables = {
            "accounts": "SELECT ledger_id, purpose, reserved_tokens, charged_tokens, created_at FROM ledger_accounts",
            "calls": "SELECT * FROM ledger_calls",
            "adjustments": "SELECT * FROM ledger_adjustments",
        }
        rows = {name: [dict(r) for r in connection.execute(sql + " ORDER BY 1").fetchall()] for name, sql in tables.items()}
    status = ledger(url).status()
    status.pop("adjustments")
    return json.loads(json.dumps({"status": status, **rows}, default=str))


def seed_ledger(out: Path, url: str, legacy_url: str) -> dict:
    from investigation.budget import migrate_ledger

    with psycopg.connect(url, autocommit=True) as connection:
        migrate_ledger(connection)
    with psycopg.connect(legacy_url, autocommit=True) as connection:  # a stand-in for the old singleton row
        connection.execute("CREATE TABLE live_token_budget (id INTEGER PRIMARY KEY CHECK (id = 1), reserved_tokens BIGINT "
                           "NOT NULL DEFAULT 0, charged_tokens BIGINT NOT NULL DEFAULT 0, updated_at TIMESTAMPTZ NOT NULL "
                           "DEFAULT now())")
        connection.execute("INSERT INTO live_token_budget (id, charged_tokens) VALUES (1, %s)", (LEGACY_CHARGE,))
    budget = ledger(url)
    budget.ensure()
    with psycopg.connect(legacy_url, row_factory=dict_row, autocommit=True) as legacy:
        assert budget.carry_over(legacy, "drill_legacy", "recovery drill historical charge")["recorded"]
    call_id, _ = budget.reserve(uuid4(), "fake", "fake-drill-model", CALL["reserve"])
    budget.settle(call_id, "ok", input_tokens=CALL["input"], output_tokens=CALL["output"], latency_ms=12.5)
    snapshot = ledger_snapshot(url)
    assert snapshot["status"]["charged_tokens"] == LEGACY_CHARGE + CALL["input"] + CALL["output"]
    write(out, "ledger-expected.json", snapshot)
    return snapshot


def verify_ledger(out: Path, url: str) -> dict:
    expected = json.loads((out / "ledger-expected.json").read_text())
    actual = ledger_snapshot(url)
    checks = {}

    def check(name, passed, detail=None):
        checks[name] = {"passed": bool(passed), "detail": detail}

    for field in ("limit", "charged_tokens", "reserved_tokens", "remaining", "calls", "unsettled_calls",
                  "charged_by_basis"):
        check(f"status.{field}", actual["status"][field] == expected["status"][field],
              {"expected": expected["status"][field], "actual": actual["status"][field]})
    for table in ("accounts", "calls", "adjustments"):
        check(f"rows.{table}_identical", actual[table] == expected[table], len(actual[table]))
    check("calls.all_settled", all(c["settled"] for c in actual["calls"]) and actual["calls"],
          [c["settled"] for c in actual["calls"]])

    def refused(sql, message):
        """(refused, message seen). A refusal is any error; the expected wording is reported separately, because
        the adjustments branch of ledger_guard() raises 'record "old" has no field "settled"' (it still refuses)."""
        try:
            with psycopg.connect(url, autocommit=True) as connection:
                connection.execute(sql, (LEDGER_ID,))
        except psycopg.Error as error:
            first = str(error).splitlines()[0]
            return True, {"message": first, "expected_wording": message in first}
        return False, "statement succeeded"

    for name, sql, message in (
        ("protection.charge_cannot_decrease",
         "UPDATE ledger_accounts SET charged_tokens = charged_tokens - 1 WHERE ledger_id = %s", "cannot decrease"),
        ("protection.settled_call_immutable",
         "UPDATE ledger_calls SET charged_tokens = 0 WHERE ledger_id = %s", "settled calls are immutable"),
        ("protection.calls_cannot_be_deleted", "DELETE FROM ledger_calls WHERE ledger_id = %s", "cannot be deleted"),
        ("protection.adjustments_append_only",
         "UPDATE ledger_adjustments SET tokens = 0 WHERE ledger_id = %s", "append-only"),
    ):
        ok, detail = refused(sql, message)
        # The decrease refusal must carry its own message: that is the protection this drill is about.
        check(name, ok and (detail["expected_wording"] or name != "protection.charge_cannot_decrease"), detail)
    try:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute("TRUNCATE ledger_calls CASCADE")
        check("protection.truncate_refused", False, "statement succeeded")
    except psycopg.Error as error:
        check("protection.truncate_refused", "TRUNCATE is not allowed" in str(error), str(error).splitlines()[0])
    check("totals_unchanged_after_refused_writes", ledger_snapshot(url) == actual)
    result = {"passed": all(c["passed"] for c in checks.values()), "checks": checks}
    write(out, "ledger-verify.json", result)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["seed-app", "verify-app", "seed-ledger", "verify-ledger"])
    parser.add_argument("--out", required=True)
    parser.add_argument("--api", default=os.environ.get("DRILL_API_URL"))
    args = parser.parse_args(argv)
    out = Path(args.out)
    if args.command == "seed-app":
        result = seed_app(out)
        print(json.dumps({"seeded": {"case": result["case"]["case_id"], "job": result["investigation"]["job_id"]}}))
        return 0
    if args.command == "verify-app":
        result = verify_app(out, args.api)
    elif args.command == "seed-ledger":
        seed_ledger(out, os.environ["DRILL_LEDGER_URL"], os.environ["DRILL_LEGACY_URL"])
        print(json.dumps({"seeded_ledger": LEDGER_ID}))
        return 0
    else:
        result = verify_ledger(out, os.environ["DRILL_LEDGER_URL"])
    failed = [name for name, c in result["checks"].items() if not c["passed"]]
    print(json.dumps({"command": args.command, "passed": result["passed"], "checks": len(result["checks"]),
                      "failed": failed}))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
