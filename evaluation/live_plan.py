"""Prepare the one-scenario live strategy comparison. Never calls a provider.

    python -m evaluation.live_plan freeze --scenario susp-new-category-high-amount \\
        --model gpt-5.4-mini-2026-03-17 --input-usd-per-mtok 0.75 --output-usd-per-mtok 4.50 \\
        --cap 85000 --charged 38851
    python -m evaluation.live_plan plan                  # uses evaluation/live_comparison_v1.json

`freeze` writes evaluation/live_comparison_v1.json: the scenario (and its hash), model, prices, both
strategies' agent/prompt versions and prompt hashes, tool and result schemas, retrieval index and
corpus hash, execution limits, evaluation-check hashes, the budget cap and the ledger state the plan
assumes. The live runner refuses to start unless the current values equal the manifest.

`plan` replays the frozen scenario offline with the fake provider accounted *as if live* against
isolated test ledgers (no network, no live ledger), on three paths per strategy: nominal, maximum
repairs (each repair re-sends the conversation plus a rejected full-length output), and one transport
timeout on the largest request (charged as a full reservation, then retried). It then simulates the
cumulative live ledger: baseline first, then ReAct, from the frozen charged total up to the cap.
"""

import argparse
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from investigation import prompts
from investigation.providers import FakeProvider, ProviderError, ToolCall
from investigation.rag import Retriever
from investigation.schemas import RESULT_SCHEMA_VERSION
from investigation.tools import TOOL_SCHEMA_VERSION, tool_schema_sha256
from investigation.versions import execution_versions

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
def manifests() -> list[Path]:
    return sorted(HERE.glob("live_comparison_v*.json"), key=lambda p: int(p.stem.rsplit("_v", 1)[1]))


def latest_manifest() -> Path:
    """The newest frozen manifest. Earlier ones are kept unchanged as the record of runs made with them."""
    found = manifests()
    if not found:
        raise SystemExit("No frozen manifest; run `freeze` first")
    return found[-1]


def next_manifest() -> Path:
    found = manifests()
    return HERE / f"live_comparison_v{int(found[-1].stem.rsplit('_v', 1)[1]) + 1 if found else 1}.json"
LIMIT_FIELDS = ("investigation_max_rounds", "investigation_question_max_rounds", "investigation_max_repairs",
                "investigation_provider_max_retries", "investigation_max_tool_calls",
                "investigation_max_output_tokens_per_call", "investigation_max_output_tokens",
                "investigation_max_input_tokens", "investigation_max_seconds",
                "investigation_provider_timeout_seconds", "investigation_tool_result_max_chars")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def frozen_values(db, settings, scenario_id: str, model: str, input_price: float, output_price: float) -> dict:
    """Everything that must not change between planning and the live run (no secrets)."""
    scenario = next(s for s in json.loads((HERE / "scenarios_v1.json").read_text())["scenarios"] if s["id"] == scenario_id)
    retriever = Retriever(settings)
    chunks = db.execute(
        "SELECT string_agg(c.chunk_id || ':' || c.text_sha256, ',' ORDER BY c.chunk_id) AS h, count(*) AS n "
        "FROM rag_chunks c JOIN rag_embeddings e ON e.chunk_id = c.chunk_id WHERE e.index_id = %s",
        (retriever.index_id,)).fetchone()
    return {
        "scenario": {"id": scenario_id, "sha256": sha256_text(canonical(scenario)), "request": scenario["request"]},
        "model": model, "prices_usd_per_mtok": {"input": input_price, "output": output_price},
        "strategies": {"order": ["baseline", "react"],
                       "baseline": {**execution_versions("baseline"), "prompt_sha256": prompts.baseline_prompt_sha256()},
                       "react": {**execution_versions("react"), "prompt_sha256": prompts.prompt_sha256()}},
        "tools": {"tool_schema_version": TOOL_SCHEMA_VERSION, "tool_schema_sha256": tool_schema_sha256()},
        "result_schema_version": RESULT_SCHEMA_VERSION,
        "retrieval": {"index_id": retriever.index_id,
                      "corpus": [dict(r) for r in retriever.corpus_versions(db)],
                      "chunks": chunks["n"], "chunks_sha256": sha256_text(chunks["h"] or "")},
        "limits": {k: getattr(settings, k) for k in LIMIT_FIELDS},
        "evaluation": {name: hashlib.sha256((HERE / name).read_bytes()).hexdigest()
                       for name in ("scenarios_v1.json", "checks.py", "run.py", "live_plan.py")},
    }


def differences(expected: dict, actual: dict, prefix="") -> list[str]:
    out = []
    for key in sorted(set(expected) | set(actual)):
        e, a = expected.get(key), actual.get(key)
        if isinstance(e, dict) and isinstance(a, dict):
            out += differences(e, a, f"{prefix}{key}.")
        elif e != a:
            out.append(f"{prefix}{key}: frozen {e!r}, now {a!r}")
    return out


# ---- Offline reservation plan ------------------------------------------------------------------

class PlannedProvider:
    """The fake provider accounted as live, with optional rejected submissions and one timeout."""

    name = "fake"
    model = "fake-heuristic-v1"
    live = True

    def __init__(self, invalid_submissions: int = 0, timeout_on_submit: bool = False, output_cap: int = 1200):
        self.fake = FakeProvider()
        self.invalid_left = invalid_submissions
        self.timeout_left = 1 if timeout_on_submit else 0
        self.output_cap = output_cap

    def complete(self, messages, tools, max_output_tokens):
        turn = self.fake.complete(messages, tools, max_output_tokens)
        submitting = any(c.name == "submit_findings" for c in turn.tool_calls)
        if submitting and self.timeout_left:
            self.timeout_left -= 1
            raise ProviderError("timeout", "planned timeout", True)
        if submitting and self.invalid_left:
            self.invalid_left -= 1
            # A rejected, full-length output: it stays in the conversation the repair request re-sends.
            text = "{" + "x" * (self.output_cap * 4)
            turn.tool_calls = [ToolCall(turn.tool_calls[0].id, "submit_findings", text)]
            turn.output_tokens = self.output_cap
        return turn


PATHS = {"nominal": {}, "max_repairs": {"invalid": True}, "one_timeout": {"timeout": True}}


def replay(stack, scenario: dict, settings) -> dict:
    """Per-call reservations and estimated usage for each strategy and path (isolated test ledgers)."""
    from evaluation.run import start_baseline

    out = {}
    for path, options in PATHS.items():
        for strategy in ("baseline", "react"):
            budget = stack.test_ledger(10_000_000)
            provider = PlannedProvider(settings.investigation_max_repairs if options.get("invalid") else 0,
                                       bool(options.get("timeout")), settings.investigation_max_output_tokens_per_call)
            worker = stack.worker(provider, budget=budget,
                                  **({"investigation_strategy": "baseline"} if strategy == "baseline" else {}))
            case_id, _ = stack.build(scenario)
            job = (start_baseline(stack, case_id, scenario["request"]) if strategy == "baseline"
                   else stack.start(case_id, scenario["request"]))
            view = stack.drive(worker, case_id, job)
            calls = stack.db.execute(
                "SELECT outcome, reserved_tokens, input_tokens, output_tokens FROM ledger_calls WHERE ledger_id=%s "
                "ORDER BY id", (budget.ledger_id,)).fetchall()
            out[(path, strategy)] = {"status": view["status"], "reason": view["status_reason"],
                                     "usage": view.get("usage"), "calls": [dict(c) for c in calls]}
    return out


def live_charge(call: dict, output_cap: int) -> int:
    """Estimated live charge for one call. Ambiguous outcomes are charged the full reservation (ledger
    rule). For answered calls: the estimated input (characters / 4 of the same messages) plus the full
    output cap, capped at the reservation; a conservative estimate for a model writing longer outputs."""
    if call["outcome"] != "ok":
        return call["reserved_tokens"]
    return min(call["reserved_tokens"], (call["input_tokens"] or 0) + output_cap)


def simulate(calls_in_order: list[tuple[str, dict]], cap: int, charged: int, output_cap: int,
             charge=None) -> dict:
    """Walk the calls through the cumulative ledger: a reservation is refused when charged + reservation
    would exceed the cap (the strategy then stops with LIVE_TOKEN_BUDGET_EXHAUSTED)."""
    charge = charge or (lambda c: live_charge(c, output_cap))
    start, peak, stopped = charged, charged, None
    per = {"baseline": 0, "react": 0}
    for index, (strategy, call) in enumerate(calls_in_order):
        if stopped and stopped["strategy"] == strategy:
            continue
        need = charged + call["reserved_tokens"]
        if need > cap:
            stopped = stopped or {"strategy": strategy, "call_index": index, "needed": need, "cap": cap}
            continue
        peak = max(peak, need)
        amount = charge(call)
        charged += amount
        per[strategy] += amount
    return {"additional_charged": charged - start, "charged_after": charged, "remaining_after": cap - charged,
            "peak_need": peak, "by_strategy": per, "stopped_by_budget": stopped}


def plan(stack, manifest: dict, settings) -> dict:
    scenario = next(s for s in json.loads((HERE / "scenarios_v1.json").read_text())["scenarios"]
                    if s["id"] == manifest["scenario"]["id"])
    cap, charged = manifest["budget"]["cap"], manifest["budget"]["charged_at_freeze"]
    output_cap = settings.investigation_max_output_tokens_per_call
    runs = replay(stack, scenario, settings)
    per_path = {}
    for (path, strategy), run_ in runs.items():
        calls = run_["calls"]
        per_path.setdefault(path, {})[strategy] = {
            "status": run_["status"], "reason": run_["reason"], "requests": len(calls),
            "outcomes": [c["outcome"] for c in calls], "reservations": [c["reserved_tokens"] for c in calls],
            "estimated_live_charges": [live_charge(c, output_cap) for c in calls],
            "largest_reservation": max((c["reserved_tokens"] for c in calls), default=0)}
    combined = {}
    for b_path in PATHS:
        for r_path in PATHS:
            sequence = ([("baseline", c) for c in runs[(b_path, "baseline")]["calls"]]
                        + [("react", c) for c in runs[(r_path, "react")]["calls"]])
            combined[f"baseline:{b_path} + react:{r_path}"] = {
                "estimated": simulate(sequence, cap, charged, output_cap),
                "every_call_charged_full_reservation": simulate(sequence, cap, charged, output_cap,
                                                                charge=lambda c: c["reserved_tokens"])}
    prices = manifest["prices_usd_per_mtok"]
    remaining = cap - charged
    return {
        "scenario": manifest["scenario"]["id"], "model": manifest["model"], "cap": cap, "charged_at_freeze": charged,
        "remaining_at_freeze": remaining, "per_strategy_paths": per_path, "combined": combined,
        "maximum_additional_tokens": remaining,
        "maximum_additional_cost_usd": round(remaining * max(prices["input"], prices["output"]) / 1e6, 4),
        "notes": [
            ("Reservations come from the messages these offline replays build; a live model may take more rounds "
            "(ReAct up to the round limit) or write longer outputs, which grows later reservations."),
            ("Estimated live charges: ambiguous outcomes = full reservation; answered calls = estimated input "
            "(characters / 4) + the full output cap. Real token counts can differ."),
            ("The ledger refuses any reservation that would exceed the cap before the request is sent, so no path "
            "can charge more than the remaining tokens."),
            ("Maximum additional cost = remaining tokens x the higher of the input and output price (every token "
            "billed at the output price); an upper bound, not an estimate."),
        ],
    }


def markdown(result: dict) -> str:
    lines = [f"# Live comparison plan: {result['scenario']} ({result['model']})", "",
             (f"Cap {result['cap']:,} (cumulative); charged at freeze {result['charged_at_freeze']:,}; "
             f"remaining {result['remaining_at_freeze']:,}. Maximum additional tokens {result['maximum_additional_tokens']:,}; "
             f"maximum additional cost ${result['maximum_additional_cost_usd']}."), "", "## Per strategy and path", "",
             "| Path | Strategy | Requests | Outcomes | Reservations | Estimated live charges | Offline status |",
             "|---|---|---|---|---|---|---|"]
    for path, strategies in result["per_strategy_paths"].items():
        for strategy, v in strategies.items():
            lines.append(f"| {path} | {strategy} | {v['requests']} | {', '.join(v['outcomes'])} | "
                         f"{', '.join(f'{x:,}' for x in v['reservations'])} | "
                         f"{', '.join(f'{x:,}' for x in v['estimated_live_charges'])} | {v['status']}/{v['reason']} |")
    lines += ["", "## Combined, cumulative (baseline first, then ReAct)", "",
              ("| Paths | Additional charged (est.) | Peak need | Remaining after | Stopped by budget | "
              "If every call were charged its full reservation |"), "|---|---|---|---|---|---|"]
    for name, v in result["combined"].items():
        e, w = v["estimated"], v["every_call_charged_full_reservation"]
        stop = e["stopped_by_budget"]
        wstop = w["stopped_by_budget"]
        lines.append(f"| {name} | {e['additional_charged']:,} | {e['peak_need']:,} | {e['remaining_after']:,} | "
                     f"{(stop['strategy'] + ' at call ' + str(stop['call_index'])) if stop else 'no'} | "
                     f"{w['additional_charged']:,} charged; "
                     f"{('stopped: ' + wstop['strategy']) if wstop else 'not stopped'} |")
    lines += ["", "Notes:", ""] + [f"- {n}" for n in result["notes"]]
    return "\n".join(lines) + "\n"


def main(argv=None):
    from evaluation.run import Stack

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["freeze", "plan", "check"])
    parser.add_argument("--scenario", default="susp-new-category-high-amount")
    parser.add_argument("--model")
    parser.add_argument("--input-usd-per-mtok", type=float)
    parser.add_argument("--output-usd-per-mtok", type=float)
    parser.add_argument("--cap", type=int)
    parser.add_argument("--charged", type=int, help="live ledger charged tokens at freeze (read-only check)")
    parser.add_argument("--out", default=str(ROOT / "artifacts" / "evaluation"))
    args = parser.parse_args(argv)
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        raise SystemExit("Set TEST_DATABASE_URL")
    stack = Stack(url)
    try:
        if args.command == "freeze":
            missing = [n for n in ("model", "input_usd_per_mtok", "output_usd_per_mtok", "cap", "charged")
                       if getattr(args, n) is None]
            if missing:
                raise SystemExit(f"freeze needs --{', --'.join(m.replace('_', '-') for m in missing)}")
            if os.environ.get("LIVE_LEDGER_DATABASE_URL"):  # read-only check that --charged is the real state
                import psycopg
                from psycopg.rows import dict_row

                from investigation.budget import LiveBudget

                url_ = os.environ["LIVE_LEDGER_DATABASE_URL"]
                status = LiveBudget(lambda: psycopg.connect(url_, row_factory=dict_row, autocommit=True), args.cap,
                                    ledger_id="openai-live", purpose="live").status()
                if (status.get("charged_tokens"), status.get("reserved_tokens")) != (args.charged, 0):
                    raise SystemExit(f"live ledger is at {status.get('charged_tokens')} charged / "
                                     f"{status.get('reserved_tokens')} reserved, not {args.charged} / 0")
            target = next_manifest()  # never overwrites a manifest a run may have used
            manifest = {"version": target.stem.replace("_", "-"), "frozen_at": datetime.now(UTC).isoformat(),
                        **frozen_values(stack.db, stack.settings, args.scenario, args.model, args.input_usd_per_mtok,
                                        args.output_usd_per_mtok),
                        "budget": {"cap": args.cap, "charged_at_freeze": args.charged, "reserved_at_freeze": 0}}
            target.write_text(json.dumps(manifest, indent=2) + "\n")
            print(json.dumps({"manifest": str(target.relative_to(ROOT))}))
            return manifest
        manifest = json.loads(latest_manifest().read_text())
        current = frozen_values(stack.db, stack.settings, manifest["scenario"]["id"], manifest["model"],
                                manifest["prices_usd_per_mtok"]["input"], manifest["prices_usd_per_mtok"]["output"])
        diff = differences({k: v for k, v in manifest.items() if k in current}, current)
        if args.command == "check":
            print(json.dumps({"matches_manifest": not diff, "differences": diff}, indent=2))
            return {"differences": diff}
        result = plan(stack, manifest, stack.settings)
        result["manifest_differences"] = diff
        out = Path(args.out) / f"live-plan-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
        out.mkdir(parents=True, exist_ok=True)
        (out / "plan.json").write_text(json.dumps(result, indent=2, default=str))
        (out / "plan.md").write_text(markdown(result))
        print(json.dumps({"plan": str(out), "manifest_differences": diff}, indent=2))
        return result
    finally:
        stack.close()


if __name__ == "__main__":
    sys.exit(0 if main() is not None else 1)
