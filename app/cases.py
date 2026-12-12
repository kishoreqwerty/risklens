"""Case queue, overview counts and analyst dispositions (Phase 5).

Every query is scoped by merchant_id (derived from the API key). The API key identifies a
merchant, not an individual analyst, so dispositions record the actor as the merchant's API
key and never claim a personal identity.

Disposition semantics. The fraud label and case closure are separate:
    action          allowed when status is       effect
    confirm_fraud   open, in_review, escalated   label = confirmed_fraud; open -> in_review
    false_positive  open, in_review, escalated   label = legitimate;      open -> in_review
    escalate        open, in_review              status = escalated (label unchanged)
    close           open, in_review, escalated   status = closed (label unchanged; may stay unlabeled)
Closed cases accept no further actions. A label can be changed while the case is not closed.
Every change requires expected_version (optimistic concurrency) and writes, in one
transaction: the case update (version + 1), an audit record and a case.disposition_changed
outbox event (published to the feedback topic, not the decision topic).
"""

from uuid import uuid4

from psycopg.types.json import Jsonb

from investigation.money import money

ACTIONS = {
    "confirm_fraud": {"from": ("open", "in_review", "escalated"), "label": "confirmed_fraud"},
    "false_positive": {"from": ("open", "in_review", "escalated"), "label": "legitimate"},
    "escalate": {"from": ("open", "in_review"), "status": "escalated"},
    "close": {"from": ("open", "in_review", "escalated"), "status": "closed"},
}
SORTS = {
    "created_desc": "c.created_at DESC, c.id DESC",
    "created_asc": "c.created_at ASC, c.id ASC",
    "amount_desc": "(t.request->>'amount_minor')::bigint DESC, c.id DESC",
    "amount_asc": "(t.request->>'amount_minor')::bigint ASC, c.id ASC",
}


class TransitionError(Exception):
    pass


class VersionConflict(Exception):
    def __init__(self, current):
        super().__init__("Case was changed by another request")
        self.current = current


def allowed_actions(status: str) -> list[str]:
    return [name for name, rule in ACTIONS.items() if status in rule["from"]]


CASE_SELECT = """
SELECT c.*, t.request, t.external_id, li.id AS inv_id, li.status AS inv_status,
       li.status_reason AS inv_reason, li.versions->>'provider' AS inv_provider
FROM review_cases c
JOIN transactions t ON t.merchant_id = c.merchant_id AND t.id = c.transaction_id
LEFT JOIN LATERAL (
    SELECT id, status, status_reason, versions FROM investigation_jobs j
    WHERE j.merchant_id = c.merchant_id AND j.case_id = c.id AND j.kind = 'investigation'
    ORDER BY j.created_at DESC, j.id DESC LIMIT 1) li ON TRUE
"""


def case_row_to_view(row) -> dict:
    request = row["request"]
    return {
        "case_id": str(row["id"]), "transaction_id": str(row["transaction_id"]), "account_id": row["account_id"],
        "external_id": row["external_id"], "decision": row["decision"], "simulated_action": row["simulated_action"],
        "reason_codes": row["reason_codes"], "rules_version": row["rules_version"], "rules_digest": row["rules_digest"],
        "model_assessment": row["model_assessment"], "case_status": row["case_status"],
        "analyst_disposition": row["analyst_disposition"], "disposition_by": row["disposition_by"],
        "disposition_at": row["disposition_at"], "closed_at": row["closed_at"], "version": row["version"],
        "created_by": row["created_by"], "decision_created_at": row["decision_created_at"],
        "created_at": row["created_at"], "merchant_category": request.get("merchant_category"),
        "occurred_at": request.get("occurred_at"), **money(request["amount_minor"], request["currency"]),
        "allowed_actions": allowed_actions(row["case_status"]),
        "latest_investigation": None if row["inv_id"] is None else {
            "job_id": str(row["inv_id"]), "status": row["inv_status"], "status_reason": row["inv_reason"],
            "provider": row["inv_provider"]},
    }


def list_cases(connection, merchant_id, *, status=None, decision=None, disposition=None, investigation=None,
               sort="created_desc", limit=20, offset=0) -> tuple[list[dict], int]:
    where, params = ["c.merchant_id = %s"], [merchant_id]
    if status:
        where.append("c.case_status = %s")
        params.append(status)
    if decision:
        where.append("c.decision = %s")
        params.append(decision)
    if disposition == "unlabeled":
        where.append("c.analyst_disposition IS NULL")
    elif disposition:
        where.append("c.analyst_disposition = %s")
        params.append(disposition)
    if investigation == "none":
        where.append("li.id IS NULL")
    elif investigation:
        where.append("li.status = %s")
        params.append(investigation)
    clause = " AND ".join(where)
    # Sort expressions come only from the fixed SORTS mapping.
    rows = connection.execute(f"{CASE_SELECT} WHERE {clause} ORDER BY {SORTS[sort]} LIMIT %s OFFSET %s",
                              (*params, limit, offset)).fetchall()
    total = connection.execute(f"SELECT count(*) AS n FROM ({CASE_SELECT} WHERE {clause}) q", params).fetchone()["n"]
    return [case_row_to_view(r) for r in rows], total


def list_transactions(connection, merchant_id, *, decision=None, limit=20, offset=0) -> tuple[list[dict], int]:
    """Recent decisions with amount, account and (if one exists yet) the review case; merchant-scoped."""
    where, params = ["t.merchant_id = %s"], [merchant_id]
    if decision:
        where.append("t.decision->>'decision' = %s")
        params.append(decision)
    clause = " AND ".join(where)
    select = ("SELECT t.id, t.external_id, t.request, t.decision, t.created_at, c.id AS case_id, c.case_status "
              "FROM transactions t LEFT JOIN review_cases c ON c.merchant_id = t.merchant_id AND c.transaction_id = t.id "
              f"WHERE {clause}")
    rows = connection.execute(f"{select} ORDER BY t.created_at DESC, t.id DESC LIMIT %s OFFSET %s",
                              (*params, limit, offset)).fetchall()
    total = connection.execute(f"SELECT count(*) AS n FROM transactions t WHERE {clause}", params).fetchone()["n"]
    views = []
    for row in rows:
        request, decided = row["request"], row["decision"]
        assessment = decided.get("model_assessment") or {}
        views.append({
            "transaction_id": str(row["id"]), "external_id": row["external_id"], "account_id": request["account_id"],
            "merchant_category": request.get("merchant_category"), "occurred_at": request.get("occurred_at"),
            **money(request["amount_minor"], request["currency"]),
            "decision": decided["decision"],
            "simulated_action": "simulated_block" if decided["decision"] == "block" else "none",
            "reason_codes": decided["reason_codes"], "rules_version": decided["rules_version"],
            # Absent on decisions stored before model scoring existed; a missing score stays null.
            "model_status": assessment.get("status"), "fraud_probability": assessment.get("fraud_probability"),
            "decided_at": row["created_at"],
            "case_id": str(row["case_id"]) if row["case_id"] else None, "case_status": row["case_status"],
        })
    return views, total


def get_case(connection, merchant_id, case_id) -> dict | None:
    row = connection.execute(f"{CASE_SELECT} WHERE c.merchant_id = %s AND c.id = %s",
                             (merchant_id, str(case_id))).fetchone()
    return case_row_to_view(row) if row else None


def overview(connection, merchant_id, start=None, end=None) -> dict:
    """Counts from stored rows only. Range applies to decision time (transactions.created_at)."""
    rng = "AND t.created_at >= coalesce(%s::timestamptz, '-infinity') AND t.created_at < coalesce(%s::timestamptz, 'infinity')"
    params = (merchant_id, start, end)

    def grouped(sql):
        return {str(r["k"]): r["n"] for r in connection.execute(sql, params).fetchall()}

    decisions = grouped(f"SELECT t.decision->>'decision' AS k, count(*) AS n FROM transactions t "
                        f"WHERE t.merchant_id = %s {rng} GROUP BY 1")
    case_join = f"FROM review_cases c JOIN transactions t ON t.merchant_id=c.merchant_id AND t.id=c.transaction_id WHERE c.merchant_id = %s {rng}"
    statuses = grouped(f"SELECT c.case_status AS k, count(*) AS n {case_join} GROUP BY 1")
    labels = grouped(f"SELECT coalesce(c.analyst_disposition, 'unlabeled') AS k, count(*) AS n {case_join} GROUP BY 1")
    actions = grouped(f"SELECT c.simulated_action AS k, count(*) AS n {case_join} GROUP BY 1")
    job_join = (f"FROM investigation_jobs j JOIN transactions t ON t.merchant_id=j.merchant_id AND "
                f"t.id=j.transaction_id WHERE j.merchant_id = %s {rng} AND j.kind='investigation'")
    investigations = grouped(f"SELECT j.status AS k, count(*) AS n {job_join} GROUP BY 1")
    # Which provider actually ran each job, from the versions the worker recorded. Fake-provider
    # completions are deterministic test output and say nothing about live-model investigations.
    provider = ("CASE WHEN j.versions->>'provider' IS NULL THEN 'no_provider' "
                "WHEN (j.versions->>'live')::boolean THEN 'live_model' ELSE j.versions->>'provider' END")
    by_provider: dict[str, dict[str, int]] = {}
    for r in connection.execute(f"SELECT {provider} AS p, j.status AS k, count(*) AS n {job_join} GROUP BY 1, 2",
                                params).fetchall():
        by_provider.setdefault(r["p"], {})[r["k"]] = r["n"]
    return {
        "range": {"field": "decision time (transactions.created_at)", "from": start, "to": end,
                  "label": "All time" if not (start or end) else None,
                  "basis": ("Every count is filtered by when the transaction was decided. Cases and investigation "
                            "jobs are counted by their transaction's decision time, not by when the case was "
                            "created or the job was requested or run.")},
        "transactions": {"total": sum(decisions.values()), "by_decision": decisions},
        "cases": {"total": sum(statuses.values()), "by_status": statuses, "by_disposition": labels,
                  "by_simulated_action": actions},
        "investigations": {"total": sum(investigations.values()), "by_status": investigations,
                           "by_provider": by_provider},
        "data_note": "Synthetic data; payment actions are simulated.",
    }


def apply_disposition(connection, merchant_id, case_id, action: str, expected_version: int, note: str | None, *,
                      actor: dict, actor_label: str):
    """actor: who did it (app.auth.Principal.actor()); actor_label: stored as disposition_by, e.g.
    "analyst:ana@example.com". Records made before Phase 7 keep their merchant-key attribution."""
    rule = ACTIONS[action]
    with connection.transaction():
        current = connection.execute("SELECT * FROM review_cases WHERE id=%s AND merchant_id=%s FOR UPDATE",
                                     (str(case_id), merchant_id)).fetchone()
        if current is None:
            return None
        if current["version"] != expected_version:
            raise VersionConflict(current)
        if current["case_status"] not in rule["from"]:
            raise TransitionError(f"Action {action} is not allowed when the case is {current['case_status']}")
        status = rule.get("status") or ("in_review" if current["case_status"] == "open" else current["case_status"])
        label = rule.get("label", current["analyst_disposition"])
        labelled = "label" in rule
        updated = connection.execute(
            "UPDATE review_cases SET case_status=%s, analyst_disposition=%s, "
            "disposition_by = CASE WHEN %s THEN %s ELSE disposition_by END, "
            "disposition_at = CASE WHEN %s THEN now() ELSE disposition_at END, "
            "closed_at = CASE WHEN %s = 'closed' THEN now() ELSE closed_at END, version = version + 1 "
            "WHERE id=%s AND merchant_id=%s AND version=%s RETURNING *",
            (status, label, labelled, actor_label, labelled, status, str(case_id), merchant_id,
             expected_version)).fetchone()
        change = {
            "case_id": str(case_id), "transaction_id": str(current["transaction_id"]), "action": action,
            "note": note, "previous": {"case_status": current["case_status"],
                                       "analyst_disposition": current["analyst_disposition"],
                                       "version": current["version"]},
            "current": {"case_status": updated["case_status"], "analyst_disposition": updated["analyst_disposition"],
                        "version": updated["version"]},
            "actor": actor,
        }
        connection.execute(
            "INSERT INTO audit_records (merchant_id, transaction_id, event_type, payload) VALUES (%s,%s,%s,%s)",
            (merchant_id, current["transaction_id"], "case.disposition_changed", Jsonb(change)))
        event_id = str(uuid4())
        connection.execute(
            "INSERT INTO outbox_events (id, merchant_id, transaction_id, event_type, schema_version, payload) "
            "VALUES (%s,%s,%s,'case.disposition_changed',1,%s)",
            (event_id, merchant_id, current["transaction_id"],
             Jsonb({"event_id": event_id, "schema_version": 1, "event_type": "case.disposition_changed",
                    "merchant_id": merchant_id, "account_id": current["account_id"], **change})))
    return get_case(connection, merchant_id, case_id)


def history(connection, merchant_id, case_id) -> list[dict] | None:
    case = connection.execute("SELECT transaction_id FROM review_cases WHERE id=%s AND merchant_id=%s",
                              (str(case_id), merchant_id)).fetchone()
    if case is None:
        return None
    rows = connection.execute(
        "SELECT id, event_type, payload, created_at FROM audit_records WHERE merchant_id=%s AND transaction_id=%s "
        "ORDER BY created_at, id", (merchant_id, case["transaction_id"])).fetchall()
    return [{"audit_id": r["id"], "event_type": r["event_type"], "payload": r["payload"],
             "created_at": r["created_at"]} for r in rows]
