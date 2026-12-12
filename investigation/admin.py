"""Operator commands for investigation and question jobs that will not run.

    python -m investigation.admin waiting                 # unfinished jobs, with why each is waiting
    python -m investigation.admin cancel --job <id> --note "worker v2 retired"

A worker records on each waiting job it refuses why (VERSION_MISMATCH: requested for other agent or
prompt versions; LEGACY_UNVERSIONED: a question created before versions were recorded). Prefer fixing
the deployment (run a worker built from the same source as the API); cancel only jobs that should not
run. Cancelling marks the job failed with reason OPERATOR_CANCELLED and appends an audit record naming
the operator; the job row and its history are kept. An analyst can then request a new investigation or
ask again, which creates a new job for the current versions. A job held by a live worker (running with
an unexpired lease) cannot be cancelled.
"""

import argparse
import getpass
import json
import sys

import psycopg
from psycopg.rows import dict_row

from investigation import jobs
from investigation.settings import InvestigationSettings


def main(argv=None, settings: InvestigationSettings | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    waiting = sub.add_parser("waiting", help="list unfinished jobs and why they wait")
    waiting.add_argument("--limit", type=int, default=100)
    cancel = sub.add_parser("cancel", help="cancel one waiting job (audited)")
    cancel.add_argument("--job", required=True)
    cancel.add_argument("--note", required=True, help="why (stored in the audit record)")
    cancel.add_argument("--operator", default=None, help="recorded name (default: the OS user)")
    args = parser.parse_args(argv)
    settings = settings or InvestigationSettings()
    with psycopg.connect(settings.database_url, row_factory=dict_row, autocommit=True) as connection:
        if args.command == "waiting":
            rows = jobs.waiting_jobs(connection, args.limit)
            print(json.dumps([{**r, "id": str(r["id"]), "case_id": str(r["case_id"])} for r in rows], indent=2,
                             default=str))
            return 0
        operator = f"operator:{args.operator or getpass.getuser()}"
        row = jobs.cancel(connection, args.job, operator, args.note.strip()[:500])
        if row is None:
            print(json.dumps({"cancelled": False, "job_id": args.job,
                              "reason": "not waiting (finished, or held by a live worker), or unknown"}))
            return 1
        print(json.dumps({"cancelled": True, "job_id": str(row["id"]), "kind": row["kind"],
                          "merchant_id": row["merchant_id"], "case_id": str(row["case_id"]), "by": operator}))
        return 0


if __name__ == "__main__":
    sys.exit(main())
