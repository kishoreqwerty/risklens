"""Live-provider token ledger: reserve an upper bound before each request, settle after.

    python -m investigation.budget migrate                      # create/upgrade the ledger schema
    python -m investigation.budget status
    python -m investigation.budget settle-stale --older-than-seconds 600
    python -m investigation.budget carry-over --from-dbname risklens_test --confirm

Where the accounting lives (Phase 6). Paid-call accounting is kept in a separate ledger database
(LIVE_LEDGER_DATABASE_URL, normally `risklens_ledger`), not in the job database. Test fixtures
delete jobs and provider calls from the job database; they never connect to the ledger database,
and ledger rows of a live ledger cannot be deleted, reset or decreased (database triggers in
migrations_ledger/). Offline tests use separate `test` ledgers.

Rules (INVESTIGATION_LIVE_TOKEN_BUDGET is the limit on charged + reserved tokens of the ledger,
cumulative over its whole history, including any historical carry-over):
- Before every live request, including each retry, reserve
  input_upper_bound(messages, tools) + max_completion_tokens.
  max_completion_tokens caps visible output *and* reasoning tokens, and the input bound
  counts UTF-8 bytes (no token is shorter than one byte) plus per-message overhead and a
  margin, so the reservation is never below the true cost of the request.
- The reservation is taken under a row lock on the ledger account, so concurrent jobs and
  workers cannot spend the same budget twice.
- If the ledger cannot be reached, no live request is made (fail closed).
- Settling replaces the reservation by the charge:
    * success with usage: input + output tokens as reported (output includes reasoning);
    * definitive rejections (rate_limited, auth, bad_request): 0, the request was refused;
    * ambiguous outcomes (timeout, unavailable, invalid_response, error, success without
      usage): the full reservation, because the provider may have processed and billed it.
- If a worker dies between reserving and settling, the reservation stays counted
  (ledger_calls.settled = false). `settle-stale` converts old ones into charges; it never
  frees budget.
- `carry-over` records spending that predates this ledger (the old singleton
  live_token_budget row) as one explicit, append-only adjustment with its source. It does not
  create per-call rows, and it never lowers or replenishes a budget.
"""

import argparse
import hashlib
import json
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

DEFINITIVE_REJECTIONS = ("rate_limited", "auth", "bad_request")
INPUT_MARGIN = 1.10
INPUT_OVERHEAD_TOKENS = 256
PER_MESSAGE_TOKENS = 8
LEDGER_MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations_ledger"


class LedgerError(Exception):
    """The ledger is misconfigured (for example a live ledger in the job database)."""


class LedgerUnavailable(Exception):
    """The ledger database could not be reached; no live request may be made."""


def input_upper_bound(messages: list[dict], tools: list[dict]) -> int:
    payload = len(json.dumps(messages, ensure_ascii=False).encode()) + len(json.dumps(tools).encode())
    return int(payload * INPUT_MARGIN) + PER_MESSAGE_TOKENS * len(messages) + INPUT_OVERHEAD_TOKENS


def migrate_ledger(connection) -> None:
    """Apply migrations_ledger/*.sql once each, digest-checked like the main migrations."""
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('risklens_ledger_migrations'))")
        connection.execute("CREATE TABLE IF NOT EXISTS ledger_schema_migrations (name TEXT PRIMARY KEY, "
                           "digest TEXT NOT NULL)")
        for path in sorted(LEDGER_MIGRATIONS.glob("*.sql")):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            row = connection.execute("SELECT digest FROM ledger_schema_migrations WHERE name=%s",
                                     (path.name,)).fetchone()
            if row:
                if row["digest"] != digest:
                    raise LedgerError(f"Applied ledger migration changed: {path.name}")
                continue
            connection.execute(path.read_text())
            connection.execute("INSERT INTO ledger_schema_migrations VALUES (%s,%s)", (path.name, digest))


def database_name(url: str) -> str:
    return conninfo_to_dict(url).get("dbname") or ""


class LiveBudget:
    """Ledger-backed budget. purpose='live' for paid calls, 'test' for offline tests."""

    def __init__(self, connect, limit: int, *, ledger_id: str = "openai-live", purpose: str = "live",
                 source_database: str = ""):
        if purpose not in ("live", "test"):
            raise LedgerError(f"Unknown ledger purpose {purpose!r}")
        self.connect = connect
        self.limit = limit
        self.ledger_id = ledger_id
        self.purpose = purpose
        self.source_database = source_database
        self._checked = False

    def _connection(self):
        try:
            return self.connect()
        except psycopg.OperationalError as error:
            raise LedgerUnavailable(f"Ledger database unavailable: {type(error).__name__}") from error

    def ensure(self) -> None:
        """Create the ledger account if missing and check it is the kind this caller expects."""
        with self._connection() as connection:
            current = connection.execute("SELECT current_database() AS db").fetchone()["db"]
            if self.purpose == "live" and self.source_database and current == self.source_database:
                raise LedgerError("A live ledger must not live in the job database "
                                  f"({current}); set LIVE_LEDGER_DATABASE_URL to the ledger database")
            connection.execute("INSERT INTO ledger_accounts (ledger_id, purpose) VALUES (%s,%s) "
                               "ON CONFLICT (ledger_id) DO NOTHING", (self.ledger_id, self.purpose))
            row = connection.execute("SELECT purpose FROM ledger_accounts WHERE ledger_id=%s",
                                     (self.ledger_id,)).fetchone()
            if row["purpose"] != self.purpose:
                raise LedgerError(f"Ledger {self.ledger_id!r} is a {row['purpose']} ledger, not {self.purpose}")
        self._checked = True

    def reserve(self, job_id, provider: str, model: str, tokens: int) -> tuple[int | None, dict]:
        """Returns (call_id, state). call_id is None when the reservation would exceed the limit.
        Raises LedgerUnavailable if the ledger cannot be reached (the caller must not call the provider)."""
        if not self._checked:
            self.ensure()
        try:
            with self._connection() as connection, connection.transaction():
                row = connection.execute("SELECT reserved_tokens, charged_tokens FROM ledger_accounts "
                                         "WHERE ledger_id=%s FOR UPDATE", (self.ledger_id,)).fetchone()
                state = {"ledger_id": self.ledger_id, "limit": self.limit, "reserved": row["reserved_tokens"],
                         "charged": row["charged_tokens"], "requested": tokens}
                if row["reserved_tokens"] + row["charged_tokens"] + tokens > self.limit:
                    return None, state
                connection.execute("UPDATE ledger_accounts SET reserved_tokens = reserved_tokens + %s, "
                                   "updated_at = now() WHERE ledger_id=%s", (tokens, self.ledger_id))
                call_id = connection.execute(
                    "INSERT INTO ledger_calls (ledger_id, source_database, job_id, provider, model, outcome, "
                    "reserved_tokens) VALUES (%s,%s,%s,%s,%s,'reserved',%s) RETURNING id",
                    (self.ledger_id, self.source_database, str(job_id), provider, model, tokens)).fetchone()["id"]
        except psycopg.OperationalError as error:
            raise LedgerUnavailable(f"Ledger database unavailable: {type(error).__name__}") from error
        return call_id, state

    def settle(self, call_id: int, outcome: str, *, input_tokens=None, output_tokens=None, reasoning_tokens=None,
               request_id=None, latency_ms=0.0) -> dict:
        """Replace the reservation by the charge. Returns {reserved, charged, basis}."""
        with self._connection() as connection, connection.transaction():
            call = connection.execute("SELECT reserved_tokens, settled, charged_tokens FROM ledger_calls "
                                      "WHERE id = %s FOR UPDATE", (call_id,)).fetchone()
            if call["settled"]:
                return {"reserved": call["reserved_tokens"], "charged": 0, "basis": "already_settled"}
            reserved = call["reserved_tokens"]
            if outcome == "ok" and input_tokens is not None and output_tokens is not None:
                charge, basis = input_tokens + output_tokens, "reported_usage"
            elif outcome in DEFINITIVE_REJECTIONS:
                charge, basis = 0, "rejected"
            else:
                charge, basis = reserved, "full_reservation"
            connection.execute(
                "UPDATE ledger_accounts SET reserved_tokens = reserved_tokens - %s, "
                "charged_tokens = charged_tokens + %s, updated_at = now() WHERE ledger_id=%s",
                (reserved, charge, self.ledger_id))
            connection.execute(
                "UPDATE ledger_calls SET outcome=%s, input_tokens=%s, output_tokens=%s, reasoning_tokens=%s, "
                "request_id=%s, latency_ms=%s, charged_tokens=%s, settled=TRUE, settled_at=now() WHERE id=%s",
                (outcome, input_tokens, output_tokens, reasoning_tokens, request_id, latency_ms, charge, call_id))
        return {"reserved": reserved, "charged": charge, "basis": basis}

    def settle_stale(self, older_than_seconds: float) -> int:
        """Charge the full reservation of calls whose worker never settled them."""
        with self._connection() as connection:
            ids = [r["id"] for r in connection.execute(
                "SELECT id FROM ledger_calls WHERE ledger_id=%s AND NOT settled AND created_at < now() - "
                "make_interval(secs => %s)", (self.ledger_id, older_than_seconds)).fetchall()]
        for call_id in ids:
            self.settle(call_id, "stale_reservation")
        return len(ids)

    def status(self) -> dict:
        """Charged tokens split by basis: reported provider usage, conservative full-reservation
        charges, and historical carry-over. Never includes cost estimates."""
        with self._connection() as connection:
            row = connection.execute("SELECT reserved_tokens, charged_tokens, purpose FROM ledger_accounts "
                                     "WHERE ledger_id=%s", (self.ledger_id,)).fetchone()
            if row is None:
                return {"ledger_id": self.ledger_id, "exists": False, "limit": self.limit}
            calls = connection.execute(
                "SELECT count(*) AS calls, count(*) FILTER (WHERE NOT settled) AS unsettled, "
                "coalesce(sum(charged_tokens) FILTER (WHERE outcome='ok' AND input_tokens IS NOT NULL "
                "AND output_tokens IS NOT NULL), 0) AS reported_usage, "
                "coalesce(sum(charged_tokens) FILTER (WHERE settled AND NOT (outcome='ok' AND input_tokens IS NOT "
                "NULL AND output_tokens IS NOT NULL)), 0) AS conservative "
                "FROM ledger_calls WHERE ledger_id=%s", (self.ledger_id,)).fetchone()
            adjustments = connection.execute(
                "SELECT kind, tokens, source, note, created_at FROM ledger_adjustments WHERE ledger_id=%s "
                "ORDER BY id", (self.ledger_id,)).fetchall()
        return {
            "ledger_id": self.ledger_id, "exists": True, "purpose": row["purpose"], "limit": self.limit,
            "charged_tokens": row["charged_tokens"], "reserved_tokens": row["reserved_tokens"],
            "remaining": self.limit - row["charged_tokens"] - row["reserved_tokens"],
            "calls": calls["calls"], "unsettled_calls": calls["unsettled"],
            "charged_by_basis": {"reported_usage": int(calls["reported_usage"]),
                                 "conservative_charges": int(calls["conservative"]),
                                 "historical_carryover": sum(int(a["tokens"]) for a in adjustments)},
            "adjustments": [{**a, "created_at": a["created_at"].isoformat()} for a in adjustments],
        }

    def carry_over(self, legacy_connection, source: str, note: str) -> dict:
        """Record the old singleton live_token_budget charge once, as an explicit adjustment."""
        legacy = legacy_connection.execute("SELECT reserved_tokens, charged_tokens, updated_at "
                                           "FROM live_token_budget WHERE id = 1").fetchone()
        if legacy is None:
            raise LedgerError(f"No legacy live_token_budget row in {source}")
        if legacy["reserved_tokens"]:
            raise LedgerError(f"{source} still has {legacy['reserved_tokens']} reserved tokens; settle them first")
        if not self._checked:
            self.ensure()
        with self._connection() as connection, connection.transaction():
            connection.execute("SELECT 1 FROM ledger_accounts WHERE ledger_id=%s FOR UPDATE", (self.ledger_id,))
            existing = connection.execute(
                "SELECT tokens, created_at FROM ledger_adjustments WHERE ledger_id=%s AND kind='historical_carryover' "
                "AND source=%s", (self.ledger_id, source)).fetchone()
            if existing:
                return {"recorded": False, "already_recorded": True, "tokens": existing["tokens"], "source": source}
            tokens = legacy["charged_tokens"]
            full_note = f"{note} (legacy row last updated {legacy['updated_at'].isoformat()})"
            connection.execute(
                "INSERT INTO ledger_adjustments (ledger_id, kind, tokens, source, note) "
                "VALUES (%s,'historical_carryover',%s,%s,%s)", (self.ledger_id, tokens, source, full_note))
            connection.execute("UPDATE ledger_accounts SET charged_tokens = charged_tokens + %s, updated_at = now() "
                               "WHERE ledger_id=%s", (tokens, self.ledger_id))
        return {"recorded": True, "tokens": tokens, "source": source}


def main():
    from investigation.settings import InvestigationSettings

    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["migrate", "status", "settle-stale", "carry-over"])
    parser.add_argument("--older-than-seconds", type=float, default=600)
    parser.add_argument("--from-dbname", help="carry-over: database holding the legacy live_token_budget row")
    parser.add_argument("--confirm", action="store_true", help="carry-over: actually record the adjustment")
    args = parser.parse_args()
    settings = InvestigationSettings()
    if not settings.live_ledger_database_url:
        raise SystemExit("Set LIVE_LEDGER_DATABASE_URL (the ledger database, e.g. dbname=risklens_ledger)")
    url = settings.live_ledger_database_url

    def connect():
        return psycopg.connect(url, row_factory=dict_row, autocommit=True)

    if args.command == "migrate":
        with connect() as connection:
            migrate_ledger(connection)
        print(json.dumps({"migrated": database_name(url)}))
        return
    budget = LiveBudget(connect, settings.investigation_live_token_budget, ledger_id=settings.live_ledger_id,
                        purpose="live", source_database=database_name(settings.database_url))
    if args.command == "settle-stale":
        print(json.dumps({"settled": budget.settle_stale(args.older_than_seconds)}))
    elif args.command == "carry-over":
        if not args.from_dbname:
            raise SystemExit("--from-dbname is required")
        legacy_url = make_conninfo(settings.database_url, dbname=args.from_dbname)
        with psycopg.connect(legacy_url, row_factory=dict_row, autocommit=True) as legacy:
            preview = legacy.execute("SELECT reserved_tokens, charged_tokens FROM live_token_budget WHERE id=1"
                                     ).fetchone()
            if not args.confirm:
                print(json.dumps({"would_record": dict(preview), "source": f"{args.from_dbname}.live_token_budget",
                                  "hint": "rerun with --confirm"}))
                return
            result = budget.carry_over(
                legacy, f"{args.from_dbname}.live_token_budget",
                "Aggregate live-call charge recorded before the ledger database existed; per-call rows were not "
                "retained (the live test ran inside a test fixture that deleted them). See docs/STATUS.md.")
        print(json.dumps(result))
    print(json.dumps(budget.status(), default=str))


if __name__ == "__main__":
    main()
