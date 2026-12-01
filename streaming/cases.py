"""Review-case consumer: one durable case per review or simulated-block decision.

Per message, in one PostgreSQL transaction:
1. Insert (consumer, event_id) into consumer_processed_events. A conflict means this event
   was already processed (duplicate delivery or republication): nothing else happens.
2. Load the stored transaction by id. Its merchant must equal the event's merchant, and
   its stored decision must equal the event's decision; otherwise the event is
   dead-lettered (tenant isolation, tamper check).
3. For review/block, insert the case built from the stored decision.
   UNIQUE (merchant_id, transaction_id) guarantees one case per transaction even if
   different events referenced the same transaction.
The Kafka offset is committed only after this transaction commits.

Case fields keep three concepts apart: `decision` (engine output), `simulated_action`
(simulated effect; no real payment action exists) and `analyst_disposition` (human
outcome, NULL until Phase 5).

Run: python -m streaming.cases            (consume)
     python -m streaming.cases --reconcile (create any missing cases directly from PostgreSQL)
"""

import argparse
import json
import logging
import signal
import threading
from uuid import uuid4

from psycopg.types.json import Jsonb

from observability import metrics as obs
from streaming.consumer import Database, run_consumer
from streaming.kafka import EventError, ensure_topic, parse_event
from streaming.settings import StreamingSettings

log = logging.getLogger("risklens.cases")
CONSUMER = "case_consumer"


def case_values(merchant_id, transaction_id, account_id, decision, created_by, event_id=None, schema_version=None):
    action = decision["decision"]
    return (
        str(uuid4()), merchant_id, transaction_id, account_id, event_id, schema_version, created_by, action,
        "simulated_block" if action == "block" else "none", Jsonb(decision["reason_codes"]),
        decision["rules_version"], decision["rules_digest"],
        Jsonb(decision["model_assessment"]) if decision.get("model_assessment") is not None else None,
        decision["created_at"],
    )


INSERT_CASE = (
    "INSERT INTO review_cases (id, merchant_id, transaction_id, account_id, source_event_id, "
    "source_event_schema_version, created_by, decision, simulated_action, reason_codes, rules_version, "
    "rules_digest, model_assessment, decision_created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
    "ON CONFLICT (merchant_id, transaction_id) DO NOTHING RETURNING id"
)


def process_event(connection, event: dict, partition=None, offset=None) -> str:
    """Apply one validated event idempotently. Returns the outcome label."""
    transaction_id = event["decision"]["transaction_id"]
    with connection.transaction():
        claimed = connection.execute(
            "INSERT INTO consumer_processed_events (consumer, event_id, merchant_id, transaction_id, outcome, "
            "kafka_partition, kafka_offset) VALUES (%s,%s,%s,%s,'processing',%s,%s) "
            "ON CONFLICT (consumer, event_id) DO NOTHING RETURNING event_id",
            (CONSUMER, event["event_id"], event["merchant_id"], transaction_id, partition, offset),
        ).fetchone()
        if claimed is None:
            return "duplicate_event"
        stored = connection.execute(
            "SELECT merchant_id, account_id, decision FROM transactions WHERE id = %s", (transaction_id,)
        ).fetchone()
        if stored is None:
            raise EventError("Event references an unknown transaction")
        if stored["merchant_id"] != event["merchant_id"] or stored["account_id"] != event["account_id"]:
            raise EventError("Event merchant/account does not match the stored transaction")
        if stored["decision"] != event["decision"]:
            raise EventError("Event decision does not match the stored decision")
        decision = stored["decision"]
        if decision["decision"] in ("review", "block"):
            created = connection.execute(INSERT_CASE, case_values(
                stored["merchant_id"], transaction_id, stored["account_id"], decision, "case_consumer",
                event["event_id"], event["schema_version"])).fetchone()
            outcome = "case_created" if created else "case_exists"
        else:
            outcome = "no_case"
        connection.execute(
            "UPDATE consumer_processed_events SET outcome = %s WHERE consumer = %s AND event_id = %s",
            (outcome, CONSUMER, event["event_id"]),
        )
    return outcome


def reconcile(connection, merchant_id: str | None = None) -> int:
    """Create cases for qualifying transactions that have none (for example if Kafka data
    or consumer offsets were lost). Idempotent; never changes existing cases."""
    created = 0
    rows = connection.execute(
        "SELECT t.merchant_id, t.id, t.account_id, t.decision FROM transactions t "
        "WHERE t.decision->>'decision' IN ('review', 'block') AND (%s::text IS NULL OR t.merchant_id = %s) "
        "AND NOT EXISTS (SELECT 1 FROM review_cases c WHERE c.merchant_id = t.merchant_id AND c.transaction_id = t.id)",
        (merchant_id, merchant_id),
    ).fetchall()
    for row in rows:
        with connection.transaction():
            if connection.execute(INSERT_CASE, case_values(row["merchant_id"], row["id"], row["account_id"],
                                                           row["decision"], "reconciliation")).fetchone():
                created += 1
    return created


def make_handler(database: Database):
    def handle(message):
        event = parse_event(message.value())
        process_event(database.get(), event, message.partition(), message.offset())

    return handle


def run(settings, stop, **options) -> dict:
    ensure_topic(settings)
    database = Database(settings)
    try:
        return run_consumer(CONSUMER, settings, settings.case_consumer_group, make_handler(database), stop,
                            database, **options)
    finally:
        database.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--merchant")
    args = parser.parse_args()
    settings = StreamingSettings()
    if args.reconcile:
        database = Database(settings)
        print(json.dumps({"cases_created_by_reconciliation": reconcile(database.get(), args.merchant)}))
        database.close()
        return
    obs.start_server_from_env()  # only when METRICS_PORT is set
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        try:
            log.info("Case consumer stopped: %s", run(settings, stop))
        except Exception:
            log.exception("Case consumer failed; restarting in 5s")
            stop.wait(5)


if __name__ == "__main__":
    main()
