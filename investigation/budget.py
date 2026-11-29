"""Live-provider token budget: reserve an upper bound before each request, settle after.

    python -m investigation.budget status
    python -m investigation.budget settle-stale --older-than-seconds 600

Rules (INVESTIGATION_LIVE_TOKEN_BUDGET is the limit on charged + reserved tokens):
- Before every live request, including each retry, reserve
  input_upper_bound(messages, tools) + max_completion_tokens.
  max_completion_tokens caps visible output *and* reasoning tokens, and the input bound
  counts UTF-8 bytes (no token is shorter than one byte) plus per-message overhead and a
  margin, so the reservation is never below the true cost of the request.
- The reservation is taken under a row lock on live_token_budget, so concurrent jobs and
  workers cannot spend the same budget twice.
- Settling replaces the reservation by the charge:
    * success with usage: input + output tokens as reported (output includes reasoning);
    * definitive rejections (rate_limited, auth, bad_request): 0, the request was refused;
    * ambiguous outcomes (timeout, unavailable, invalid_response, error, success without
      usage): the full reservation, because the provider may have processed and billed it.
- If a worker dies between reserving and settling, the reservation stays counted
  (provider_calls.settled = false). `settle-stale` converts old ones into charges; it never
  frees budget.
"""

import argparse
import json

import psycopg
from psycopg.rows import dict_row

DEFINITIVE_REJECTIONS = ("rate_limited", "auth", "bad_request")
INPUT_MARGIN = 1.10
INPUT_OVERHEAD_TOKENS = 256
PER_MESSAGE_TOKENS = 8


def input_upper_bound(messages: list[dict], tools: list[dict]) -> int:
    payload = len(json.dumps(messages, ensure_ascii=False).encode()) + len(json.dumps(tools).encode())
    return int(payload * INPUT_MARGIN) + PER_MESSAGE_TOKENS * len(messages) + INPUT_OVERHEAD_TOKENS


class LiveBudget:
    def __init__(self, connect, limit: int):
        self.connect = connect
        self.limit = limit

    def reserve(self, job_id, provider: str, model: str, tokens: int) -> tuple[int | None, dict]:
        """Returns (call_id, state). call_id is None when the reservation would exceed the limit."""
        with self.connect() as connection, connection.transaction():
            row = connection.execute("SELECT reserved_tokens, charged_tokens FROM live_token_budget WHERE id = 1 "
                                     "FOR UPDATE").fetchone()
            state = {"limit": self.limit, "reserved": row["reserved_tokens"], "charged": row["charged_tokens"],
                     "requested": tokens}
            if row["reserved_tokens"] + row["charged_tokens"] + tokens > self.limit:
                return None, state
            connection.execute("UPDATE live_token_budget SET reserved_tokens = reserved_tokens + %s, "
                               "updated_at = now() WHERE id = 1", (tokens,))
            call_id = connection.execute(
                "INSERT INTO provider_calls (job_id, provider, model, live, outcome, reserved_tokens, settled, "
                "latency_ms) VALUES (%s,%s,%s,TRUE,'reserved',%s,FALSE,0) RETURNING id",
                (job_id, provider, model, tokens)).fetchone()["id"]
        return call_id, state

    def settle(self, call_id: int, outcome: str, *, input_tokens=None, output_tokens=None, reasoning_tokens=None,
               request_id=None, latency_ms=0.0) -> int:
        """Replace the reservation by the charge. Returns the charged tokens."""
        with self.connect() as connection, connection.transaction():
            call = connection.execute("SELECT reserved_tokens, settled FROM provider_calls WHERE id = %s FOR UPDATE",
                                      (call_id,)).fetchone()
            if call["settled"]:
                return 0
            reserved = call["reserved_tokens"]
            if outcome == "ok" and input_tokens is not None and output_tokens is not None:
                charge = input_tokens + output_tokens
            elif outcome in DEFINITIVE_REJECTIONS:
                charge = 0
            else:
                charge = reserved
            connection.execute(
                "UPDATE live_token_budget SET reserved_tokens = reserved_tokens - %s, "
                "charged_tokens = charged_tokens + %s, updated_at = now() WHERE id = 1", (reserved, charge))
            connection.execute(
                "UPDATE provider_calls SET outcome=%s, input_tokens=%s, output_tokens=%s, reasoning_tokens=%s, "
                "request_id=%s, latency_ms=%s, charged_tokens=%s, settled=TRUE WHERE id=%s",
                (outcome, input_tokens, output_tokens, reasoning_tokens, request_id, latency_ms, charge, call_id))
        return charge

    def settle_stale(self, older_than_seconds: float) -> int:
        """Charge the full reservation of calls whose worker never settled them."""
        with self.connect() as connection:
            ids = [r["id"] for r in connection.execute(
                "SELECT id FROM provider_calls WHERE live AND NOT settled AND created_at < now() - "
                "make_interval(secs => %s)", (older_than_seconds,)).fetchall()]
        for call_id in ids:
            self.settle(call_id, "stale_reservation")
        return len(ids)

    def status(self) -> dict:
        with self.connect() as connection:
            row = connection.execute("SELECT reserved_tokens, charged_tokens FROM live_token_budget WHERE id = 1"
                                     ).fetchone()
            unsettled = connection.execute("SELECT count(*) AS n FROM provider_calls WHERE live AND NOT settled"
                                           ).fetchone()["n"]
        return {"limit": self.limit, "charged_tokens": row["charged_tokens"], "reserved_tokens": row["reserved_tokens"],
                "remaining": self.limit - row["charged_tokens"] - row["reserved_tokens"], "unsettled_calls": unsettled}


def main():
    from investigation.settings import InvestigationSettings

    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["status", "settle-stale"])
    parser.add_argument("--older-than-seconds", type=float, default=600)
    args = parser.parse_args()
    settings = InvestigationSettings()

    def connect():
        return psycopg.connect(settings.database_url, row_factory=dict_row, autocommit=True)

    budget = LiveBudget(connect, settings.investigation_live_token_budget)
    if args.command == "settle-stale":
        print(json.dumps({"settled": budget.settle_stale(args.older_than_seconds)}))
    print(json.dumps(budget.status()))


if __name__ == "__main__":
    main()
