"""Re-apply the current answer checks to saved snapshots, without modifying them.

    python -m evaluation.reevaluate artifacts/live-runs/2026-12-01-live-comparison

Reads snapshots/<scenario>__<strategy>.json and the run's report.json, applies the current evaluator
(evaluation.checks.CHECKS_VERSION) to the saved answer and evidence, and writes checks-<version>.json
next to them. The originally recorded checks stay in report.json. Only answer-layer checks are
re-applied: workflow checks need the job's action log, which older snapshots did not keep.
"""

import json
import sys
from pathlib import Path

from evaluation.checks import CHECKS_VERSION, check_job

HERE = Path(__file__).resolve().parent


def reevaluate(run_dir: Path) -> dict:
    from evaluation.run import model_context

    scenarios = {s["id"]: s for s in json.loads((HERE / "scenarios_v1.json").read_text())["scenarios"]}
    report = json.loads((run_dir / "report.json").read_text())
    recorded = {(row["id"], strategy): {"checks_failed": row[strategy].get("checks_failed"),
                                        "checks_version": row[strategy].get("checks_version", "checks-v1")}
                for row in report.get("comparison", {}).get("rows", []) for strategy in ("baseline", "react")
                if strategy in row}
    out = {"evaluator": CHECKS_VERSION, "source": str(run_dir), "runs": []}
    for path in sorted((run_dir / "snapshots").glob("*.json")):
        saved = json.loads(path.read_text())
        scenario = scenarios[saved["scenario"]]
        job = {"status": "completed" if saved.get("result", {}).get("result") else "failed",
               "status_reason": None, "actions": [], "result": saved.get("result")}
        checked = check_job(scenario, job, saved["evidence_snapshot"], context=model_context(saved["evidence_snapshot"]))
        answers = {name: c for name, c in checked["checks"].items() if c["layer"] == "answers"}
        out["runs"].append({
            "scenario": saved["scenario"], "strategy": saved["strategy"],
            "recorded": recorded.get((saved["scenario"], saved["strategy"])),
            "current": {"failed": sorted(n for n, c in answers.items() if c["passed"] is False),
                        "not_applicable": sorted(n for n, c in answers.items() if c["passed"] is None),
                        "details": {n: c for n, c in answers.items() if c["passed"] is not True}},
            "not_reevaluated": "workflow checks (the action log was not retained in this snapshot)"})
    target = run_dir / f"{CHECKS_VERSION}.json"
    target.write_text(json.dumps(out, indent=2, default=str))
    return out


def corrected_report(run_dir: Path) -> Path:
    """Regenerate the Markdown report with the current wording from the recorded report.json and the
    saved snapshots. Recorded values are not changed; report.json and report.md stay as they were."""
    from evaluation.run import comparison_note, markdown

    report = json.loads((run_dir / "report.json").read_text())
    if "comparison" in report:
        report["comparison"]["note"] = comparison_note(report["provider"], report.get("provider_note", ""))
        for row in report["comparison"]["rows"]:
            for strategy in ("baseline", "react"):
                r = row.get(strategy)
                snapshot = run_dir / "snapshots" / f"{row['id']}__{strategy}.json"
                if r is not None and "retries" not in r and snapshot.exists():
                    r["retries"] = (json.loads(snapshot.read_text()).get("usage") or {}).get("retries")
    target = run_dir / "report.corrected.md"
    target.write_text(markdown(report))
    return target


if __name__ == "__main__":
    run_dir = Path(sys.argv[1])
    print(json.dumps(reevaluate(run_dir), indent=2, default=str))
    print(json.dumps({"corrected_report": str(corrected_report(run_dir))}))
