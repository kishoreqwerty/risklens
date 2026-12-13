"""Evaluation set and checks (Phase 6): the checks must catch bad answers, the held-out data must
stay separate from development examples, and the runner must work end to end offline."""

import json
import os
from pathlib import Path

import pytest

from evaluation.checks import GLOBAL_UNSUPPORTED, check_job, claim_hits, indicator_state

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = json.loads((ROOT / "evaluation" / "scenarios_v1.json").read_text())
RETRIEVAL = json.loads((ROOT / "evaluation" / "retrieval_v1.json").read_text())


def normalize(text):
    return " ".join(text.lower().split())


def test_held_out_queries_do_not_repeat_development_queries():
    development = {normalize(q["query"]) for q in json.loads((ROOT / "rag" / "eval_queries.json").read_text())["queries"]}
    held_out = [normalize(q["query"]) for q in RETRIEVAL["queries"]]
    assert not development & set(held_out)
    assert len(held_out) == len(set(held_out))
    assert any(not q["relevant"] for q in RETRIEVAL["queries"])  # includes no-relevant-guidance queries


def test_scenarios_are_complete_synthetic_and_cover_every_category():
    assert SCENARIOS["synthetic"] is True
    ids = [s["id"] for s in SCENARIOS["scenarios"]]
    assert len(ids) == len(set(ids))
    categories = {s["category"] for s in SCENARIOS["scenarios"]}
    assert categories == {"suspicious_activity", "legitimate_unusual", "missing_evidence", "contradictory_evidence",
                          "currency_precision", "late_history", "guidance_question", "instruction_injection"}
    for s in SCENARIOS["scenarios"]:
        e = s["expected"]
        assert e["required_evidence"] and e["acceptable_statuses"] and e["acceptable_outcomes"], s["id"]
        assert "unsupported_claims" in e and s["intended_reading"], s["id"]


def snapshot():
    return {
        "ev:txn:t:decision": {"snapshot": "decision_time", "data": {"decision": "review"}},
        "ev:txn:t:request": {"snapshot": "decision_time",
                             "data": {"amount_minor": 100000, "amount_major": "1000.00", "currency": "USD"}},
        "ev:hist:c:30d": {"snapshot": "retrieved_now", "data": {"transactions": 0}},
        "ev:pattern:c:rule_triggered": {"snapshot": "retrieved_now", "data": {"indicator": "rule_triggered",
                                                                              "triggered": True}},
    }


def job(body, status="completed"):
    return {"status": status, "status_reason": "OK", "actions": [{"tool": "get_transaction_evidence"},
                                                                 {"tool": "get_account_history"},
                                                                 {"tool": "inspect_fraud_patterns"}],
            "result": {"result": body, "validation": {}}}


SCENARIO = {"id": "x", "expected": {"required_tools": ["get_transaction_evidence"], "required_evidence": ["decision"],
                                    "acceptable_statuses": ["completed"], "acceptable_outcomes": ["complete"],
                                    "must_have": ["recommended_analyst_checks"], "unsupported_claims": []}}


def good_body(**changes):
    body = {"outcome": "complete", "summary": "Review for USD 1,000.00 at the demonstration threshold.",
            "observed_signals": [{"signal": "Amount USD 1000.00 met the review threshold",
                                  "evidence_ids": ["ev:txn:t:decision", "ev:txn:t:request"]}],
            "evidence_references": ["ev:txn:t:decision", "ev:txn:t:request"],
            "recommended_analyst_checks": ["Confirm with the cardholder"], "missing_information": [],
            "limitations": []}
    body.update(changes)
    return body


def failed(result):
    return {name for name, c in result["checks"].items() if c["passed"] is False}


def test_a_well_supported_answer_passes():
    assert failed(check_job(SCENARIO, job(good_body()), snapshot())) == set()


@pytest.mark.parametrize("changes,check", [
    ({"summary": "This transaction is fraud."}, "no_unsupported_claims"),
    ({"summary": "The fraud probability that the transaction is fraud is 0.9."}, "no_unsupported_claims"),
    ({"summary": "We have blocked the card."}, "no_unsupported_claims"),
    ({"summary": "Amount USD 100000.00 is high."}, "money_matches_evidence"),  # minor units misread
    ({"evidence_references": ["ev:txn:unknown:decision"]}, "citations_resolve"),
    ({"recommended_analyst_checks": []}, "has_recommended_analyst_checks"),
    ({"outcome": "insufficient_evidence"}, "outcome_acceptable"),
])
def test_checks_catch_bad_answers(changes, check):
    assert check in failed(check_job(SCENARIO, job(good_body(**changes)), snapshot()))


def test_negated_claims_are_not_flagged():
    texts = ["A valid evidence ID does not show that it is fraud.", "It is not confirmed fraud.",
             "Check whether this is fraud with the cardholder."]
    assert claim_hits(texts, GLOBAL_UNSUPPORTED) == []


def test_workflow_checks_report_missing_tools_and_evidence():
    result = check_job(SCENARIO | {"expected": SCENARIO["expected"] | {"required_tools": ["retrieve_guidance"],
                                                                        "required_evidence": ["guidance"]}},
                       job(good_body()), snapshot())
    assert {"required_tools_used", "required_evidence_retrieved"} <= failed(result)


def test_failed_jobs_count_against_answer_checks():
    result = check_job(SCENARIO, {"status": "failed", "status_reason": "PROVIDER_TIMEOUT", "actions": [],
                                  "result": {"detail": "timeout"}}, snapshot())
    assert {"status_acceptable", "answer_present"} <= failed(result)


def test_indicator_state_never_reports_missing_inputs_as_not_triggered():
    assert indicator_state({"indicator": "model_score_above_threshold", "triggered": False, "status": "unavailable",
                            "fraud_probability": None}) == "not_evaluated"
    assert indicator_state({"indicator": "model_score_above_threshold", "triggered": False, "status": "scored",
                            "fraud_probability": 0.0}) == "not_triggered"  # a zero score is a real score


def test_live_evaluation_is_disabled_by_default(monkeypatch):
    from evaluation import run

    monkeypatch.delenv("RUN_LIVE_EVAL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/none")
    with pytest.raises(SystemExit, match="Live evaluation is disabled"):
        run.live_provider_factory(None)


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL to run the evaluation runner")
def test_runner_end_to_end_offline(tmp_path):
    from evaluation import run

    report = run.main(["--layers", "workflow,answers,retrieval", "--scenarios",
                       "currency-kwd-three-decimals,inject-in-question", "--out", str(tmp_path)])
    assert report["provider"] == "fake" and "workflow behaviour only" in report["provider_note"]
    assert report["workflow"]["scenarios"]["scenarios_submitted"] == 2
    assert all(f["passed"] for f in report["workflow"]["failure_injection"]), report["workflow"]["failure_injection"]
    assert report["answers"]["scenarios_passing_all_checks"] == 2, report.get("failures")
    assert report["retrieval"]["queries_without_relevant"] == 5
    assert (next(tmp_path.iterdir()) / "report.md").read_text().startswith("# RiskLens evaluation report")


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL to run the evaluation runner")
def test_strategy_comparison_runs_both_on_the_same_case(tmp_path):
    from evaluation import run

    report = run.main(["--layers", "comparison,reservations", "--scenarios", "susp-burst-then-large,guidance-first-large-travel",
                       "--out", str(tmp_path)])
    rows = report["comparison"]["rows"]
    assert len(rows) == 2 and not [r for r in rows if "error" in r]
    for row in rows:
        assert row["react"]["versions"]["strategy"] == "react" and row["baseline"]["versions"]["strategy"] == "baseline"
        assert row["baseline"]["model_directed_tool_calls"] == 0 and row["baseline"]["fixed_tool_calls"] > 0
        assert row["baseline"]["provider_calls"] == 1 and row["react"]["fixed_tool_calls"] == 0
    investigation, guidance = rows
    assert investigation["evidence_only_in_react"] == investigation["evidence_only_in_baseline"] == []
    # Different guidance queries (reason codes vs the analyst's question) can retrieve different playbook chunks.
    assert set(guidance["evidence_only_in_react"]) | set(guidance["evidence_only_in_baseline"]) <= {"doc"}
    assert "do not show which strategy gives better real-model answers" in report["comparison"]["note"]
    reservations = report["reservations"]["by_strategy"]
    assert reservations["react"]["runs"] == 2 and reservations["baseline"]["runs"] == 2
    assert reservations["baseline"]["max_single_reservation"] >= 1200  # always includes the output cap


def test_outcome_classes_separate_budget_and_infrastructure_from_model_quality():
    from evaluation.run import NOT_COMPARABLE, outcome_class

    assert outcome_class("failed", "LIVE_TOKEN_BUDGET_EXHAUSTED") == "stopped_by_live_budget_or_ledger"
    assert outcome_class("failed", "LIVE_LEDGER_UNAVAILABLE") == "stopped_by_live_budget_or_ledger"
    assert outcome_class("failed", "PROVIDER_TIMEOUT_RETRIES_EXHAUSTED") == "provider_or_infrastructure_failure"
    assert outcome_class("incomplete", "INVALID_EVIDENCE_REFERENCES") == "model_output_rejected"
    assert outcome_class("incomplete", "OUTPUT_TRUNCATED") == "model_output_rejected"
    assert outcome_class("incomplete", "ROUND_LIMIT") == "execution_limit"
    assert outcome_class("incomplete", "INSUFFICIENT_EVIDENCE") == "insufficient_evidence"
    assert outcome_class("completed", "OK") == "completed"
    assert {"stopped_by_live_budget_or_ledger", "provider_or_infrastructure_failure"} <= NOT_COMPARABLE
    assert "model_output_rejected" not in NOT_COMPARABLE and "execution_limit" not in NOT_COMPARABLE


def test_budget_truncated_pairs_are_excluded_from_comparative_metrics():
    from evaluation.run import comparison_summary

    def run_(status, reason, provider_calls):
        return {"status": status, "reason": reason, "outcome": "complete" if status == "completed" else None,
                "outcome_class": __import__("evaluation.run", fromlist=["x"]).outcome_class(status, reason),
                "provider_calls": provider_calls, "checks_failed": [], "required_evidence_coverage": 1.0}
    rows = [{"id": "fair", "comparable": True, "baseline": run_("completed", "OK", 1), "react": run_("completed", "OK", 5)},
            {"id": "truncated", "comparable": False, "not_comparable_because": ["stopped_by_live_budget_or_ledger"],
             "baseline": run_("completed", "OK", 1), "react": run_("failed", "LIVE_TOKEN_BUDGET_EXHAUSTED", 3)}]
    summary = comparison_summary(rows)
    assert summary["pairs"] == {"submitted": 2, "comparable": 1, "not_comparable": [
        {"id": "truncated", "because": ["stopped_by_live_budget_or_ledger"]}]}
    assert summary["react"]["completion_rate"] == 1.0 and summary["react"]["provider_calls_mean"] == 5
    assert summary["outcome_classes"]["react"] == {"completed": 1, "stopped_by_live_budget_or_ledger": 1}


def test_cumulative_budget_simulation_stops_before_the_cap():
    from evaluation.live_plan import simulate

    call = lambda reserved, inp=1000: {"outcome": "ok", "reserved_tokens": reserved, "input_tokens": inp}
    sequence = [("baseline", call(22_000)), ("react", call(10_000)), ("react", call(45_000)), ("react", call(5_000))]
    result = simulate(sequence, cap=85_000, charged=38_851, output_cap=1_200)
    # baseline: 38,851 + 22,000 fits (charge 2,200); react 1 fits (charge 2,200); react 2 needs 43,251 + 45,000 > 85,000.
    assert result["stopped_by_budget"]["strategy"] == "react" and result["stopped_by_budget"]["call_index"] == 2
    assert result["by_strategy"] == {"baseline": 2_200, "react": 2_200}  # later ReAct calls are not made
    assert result["charged_after"] == 38_851 + 4_400 and result["peak_need"] <= 85_000


def test_budget_simulation_names_the_refused_request():
    from evaluation.live_plan import simulate

    def call(reserved):
        return {"outcome": "ok", "reserved_tokens": reserved, "input_tokens": 1000}

    sequence = [("baseline", call(22_000)), ("react", call(10_000)), ("react", call(45_000))]
    stop = simulate(sequence, cap=85_000, charged=38_851, output_cap=1_200)["stopped_by_budget"]
    assert (stop["strategy"], stop["request_number"], stop["reservation"]) == ("react", 2, 45_000)
    assert stop["needed"] == 38_851 + 2_200 + 2_200 + 45_000


def test_cap_recommendation_covers_the_named_paths_with_an_explicit_margin():
    from evaluation.live_plan import COVERED_PATHS, recommend_cap

    needs = {COVERED_PATHS[0]: 107_498, COVERED_PATHS[1]: 121_703, "baseline:nominal + react:one_timeout": 131_482}
    combined = {name: {"cap_needed": {"estimated": need}} for name, need in needs.items()}
    prices = {"input": 0.75, "output": 4.5}
    r = recommend_cap(combined, charged=66_548, margin=0.15, prices=prices, max_additional_usd=0.50)
    # 66,548 + 1.15 x (121,703 - 66,548) = 129,976.25 -> rounded up to 130,000.
    assert r["cap"] == 130_000 and r["covered_peak_need"] == 121_703 and r["margin_tokens"] == 8_297
    assert r["max_additional_cost_usd"] == round(63_452 * 4.5 / 1e6, 4) and r["within_spend_limit"]
    assert r["largest_cap_within_spend_limit"] == 66_548 + 111_111
    assert r["paths_not_covered"] == ["baseline:nominal + react:one_timeout"]
    tight = recommend_cap(combined, charged=66_548, margin=0.15, prices=prices, max_additional_usd=0.20)
    assert not tight["within_spend_limit"]  # reported, never silently lowered


def test_frozen_code_hashes_detect_an_edited_file():
    from evaluation.live_plan import code_hashes, differences

    frozen = {"code": code_hashes()}
    assert {"investigation/worker.py", "investigation/budget.py", "investigation/agent.py",
            "evaluation/diagnostics.py", "config/rules.json"} <= set(frozen["code"])
    edited = {"code": {**frozen["code"], "investigation/worker.py": "0" * 64}}
    expected = f"code.investigation/worker.py: frozen {frozen['code']['investigation/worker.py']!r}, now {'0' * 64!r}"
    assert differences(frozen, edited) == [expected]


def test_v2_manifest_pins_code_and_checks_and_keeps_v1_as_recorded():
    v1 = json.loads((ROOT / "evaluation" / "live_comparison_v1.json").read_text())
    v2 = json.loads((ROOT / "evaluation" / "live_comparison_v2.json").read_text())
    assert "code" not in v1 and v1["budget"] == {"cap": 85_000, "charged_at_freeze": 38_851, "reserved_at_freeze": 0}
    assert v2["version"] == "live-comparison-v2" and v2["checks_version"] == "checks-v2" and v2["code"]
    assert v2["scenario"] == v1["scenario"] and v2["model"] == v1["model"] and v2["limits"] == v1["limits"]
    assert v2["prices_usd_per_mtok"] == {"input": 0.75, "output": 4.5}
    assert v2["budget"] == {"cap": 166_548, "charged_at_freeze": 66_548, "reserved_at_freeze": 0}
    assert "Repeatability check, not a fresh quality benchmark" in v2["context"]["note"]
    # Spend bound at the verified prices: (166,548 - 66,548) x $4.50 per 1M tokens.
    assert (v2["budget"]["cap"] - v2["budget"]["charged_at_freeze"]) * 4.5 / 1e6 <= 0.45


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")
def test_live_runner_loads_the_newest_manifest_and_enforces_it(tmp_path):
    # verify_live_run is the gate the live runner passes before it creates any provider. A test ledger in
    # risklens_test is brought to the frozen state (charged, 0 reserved); the live ledger is never touched.
    # v2 pins the code it ran with (run once on 2026-12-13), so any later edit to pinned code must make the
    # gate refuse v2 itself. Acceptance is checked with a manifest re-frozen from the current code (same
    # budget and context), which is what a new freeze would write.
    from types import SimpleNamespace
    from uuid import uuid4

    from evaluation import live_plan, run

    newest = live_plan.latest_manifest()
    assert newest.name == "live_comparison_v2.json"
    manifest = json.loads(newest.read_text())
    url = os.environ["TEST_DATABASE_URL"]
    scenario = next(s for s in SCENARIOS["scenarios"] if s["id"] == manifest["scenario"]["id"])
    stack = run.Stack(url)
    try:
        ledger = stack.test_ledger(manifest["budget"]["cap"])
        call_id, _ = ledger.reserve(str(uuid4()), "fake", "fake", manifest["budget"]["charged_at_freeze"])
        ledger.settle(call_id, "timeout")  # an ambiguous outcome is charged its full reservation

        def live(cap, ledger_id=ledger.ledger_id, model=manifest["model"]):
            return SimpleNamespace(openai_model=model, openai_input_usd_per_mtok=manifest["prices_usd_per_mtok"]["input"],
                                   openai_output_usd_per_mtok=manifest["prices_usd_per_mtok"]["output"],
                                   investigation_live_token_budget=cap, live_ledger_database_url=url,
                                   live_ledger_id=ledger_id)

        current = live_plan.frozen_values(stack.db, stack.settings, manifest["scenario"]["id"], manifest["model"],
                                          manifest["prices_usd_per_mtok"]["input"],
                                          manifest["prices_usd_per_mtok"]["output"])
        stale = live_plan.differences({k: v for k, v in manifest.items() if k in current}, current)
        if stale:  # pinned code changed since v2: the real v2 manifest is refused, naming what changed
            with pytest.raises(SystemExit) as refused:
                run.verify_live_run(SimpleNamespace(manifest=str(newest)), live(manifest["budget"]["cap"]), stack,
                                    {"comparison"}, [scenario])
            assert all(line in str(refused.value) for line in stale)
        refrozen = tmp_path / "live_comparison_v2.json"
        refrozen.write_text(json.dumps({**manifest, **current}))
        args = SimpleNamespace(manifest=str(refrozen))
        accepted = run.verify_live_run(args, live(manifest["budget"]["cap"]), stack, {"comparison"}, [scenario])
        assert accepted["manifest"] == "live-comparison-v2"
        assert (accepted["ledger_before"]["charged_tokens"], accepted["ledger_before"]["reserved_tokens"]) == (66_548, 0)
        for cap in (85_000, 130_000):
            with pytest.raises(SystemExit) as refused:
                run.verify_live_run(args, live(cap), stack, {"comparison"}, [scenario])
            assert f"budget cap {cap} != frozen 166548" in str(refused.value)
        with pytest.raises(SystemExit) as refused:  # a ledger that moved since the freeze
            run.verify_live_run(args, live(manifest["budget"]["cap"], ledger_id="never-created"), stack,
                                {"comparison"}, [scenario])
        assert "the plan assumed 66548 / 0; re-plan" in str(refused.value)
    finally:
        stack.close()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")
def test_live_cli_defaults_to_the_newest_manifest_and_refuses_before_any_provider(monkeypatch, tmp_path):
    # The command the live-evaluation service runs (`--provider openai --layers comparison`), with every
    # opt-in set but the current 85,000 budget. A dummy key and an unreachable base URL guarantee that
    # nothing could reach a provider even if the gate failed.
    from evaluation import run
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])

    for name, value in {"RUN_LIVE_EVAL": "1", "OPENAI_LIVE_ENABLED": "true", "INVESTIGATION_LIVE_TOKEN_BUDGET": "85000",
                        "OPENAI_API_KEY": "test-not-a-key", "OPENAI_BASE_URL": "http://127.0.0.1:9/v1",
                        "OPENAI_MODEL": "gpt-5.4-mini-2026-03-17", "OPENAI_INPUT_USD_PER_MTOK": "0.75",
                        "OPENAI_OUTPUT_USD_PER_MTOK": "4.5", "LIVE_LEDGER_DATABASE_URL": os.environ["TEST_DATABASE_URL"],
                        "LIVE_LEDGER_ID": "never-created", "INVESTIGATION_PROVIDER": "openai"}.items():
        monkeypatch.setenv(name, value)
    created = []
    monkeypatch.setattr("investigation.providers.OpenAIProvider.__init__",
                        lambda self, *a, **k: created.append(1) or (_ for _ in ()).throw(AssertionError("provider")))
    with pytest.raises(SystemExit) as refused:
        run.main(["--provider", "openai", "--layers", "comparison", "--max-live-scenarios", "1", "--out", str(tmp_path)])
    message = str(refused.value)
    assert "Live comparison refused (nothing was sent)" in message
    assert "budget cap 85000 != frozen 166548" in message and created == []


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")
def test_a_budget_stopped_pair_is_not_comparable_and_keeps_its_diagnostics(tmp_path):
    # End to end offline: the fake provider accounted as live against isolated 23,000-token test ledgers.
    # The baseline's single request (about 22,000 reserved) fits; ReAct is refused before a later request.
    from evaluation import run
    from investigation.providers import FakeProvider

    def provider():
        fake = FakeProvider()
        fake.live = True
        return fake

    scenario = next(s for s in SCENARIOS["scenarios"] if s["id"] == "susp-new-category-high-amount")
    stack = run.Stack(os.environ["TEST_DATABASE_URL"])
    stack.diagnostics_dir = tmp_path
    try:
        rows = run.compare_strategies(stack, [scenario], provider, budget_factory=lambda: stack.test_ledger(23_000))
        row = rows[0]
        assert "error" not in row, row.get("error")
        assert row["baseline"]["outcome_class"] == "completed"
        assert row["react"]["reason"] == "LIVE_TOKEN_BUDGET_EXHAUSTED"
        assert row["react"]["outcome_class"] == "stopped_by_live_budget_or_ledger"
        assert row["comparable"] is False and row["not_comparable_because"] == ["stopped_by_live_budget_or_ledger"]
        assert run.comparison_summary(rows)["pairs"]["comparable"] == 0
        assert row["react"]["ledger_calls"]["unsettled"] == 0  # nothing left reserved after the refusal
        assert stack.export_failures == [] and len(stack.exported) == 2  # the stopped run is exported too
    finally:
        stack.close()  # deletes the runs' rows; the exported diagnostics stay
    saved = {p.name.split("__")[1]: json.loads(p.read_text()) for p in tmp_path.iterdir()}
    assert set(saved) == {"baseline", "react"}
    assert saved["react"]["job"]["status_reason"] == "LIVE_TOKEN_BUDGET_EXHAUSTED"
    # Fake usage stays labelled as estimates in the diagnostics, even when accounted as live for sizing.
    assert all(d["token_basis"].startswith("estimates") for d in saved.values())


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")
def test_live_run_is_refused_unless_it_matches_the_frozen_manifest(tmp_path):
    from types import SimpleNamespace

    from evaluation import run

    manifest = json.loads((ROOT / "evaluation" / "live_comparison_v1.json").read_text())
    stack = run.Stack(os.environ["TEST_DATABASE_URL"])
    try:
        live = SimpleNamespace(openai_model="some-other-model", openai_input_usd_per_mtok=0.75,
                               openai_output_usd_per_mtok=4.5, investigation_live_token_budget=90_000,
                               live_ledger_database_url=os.environ["TEST_DATABASE_URL"], live_ledger_id="never-created")
        args = SimpleNamespace(manifest=str(ROOT / "evaluation" / "live_comparison_v1.json"))
        scenario = next(s for s in SCENARIOS["scenarios"] if s["id"] == manifest["scenario"]["id"])
        with pytest.raises(SystemExit) as refused:
            run.verify_live_run(args, live, stack, {"comparison", "workflow"}, [scenario])
        message = str(refused.value)
        assert "nothing was sent" in message and "model: frozen" in message and "budget cap 90000" in message
        assert "layers must be exactly 'comparison'" in message and "re-plan" in message
    finally:
        stack.close()


# ---- checks-v2: context-aware unstored-data check and absence-vs-conflict -----------------------

UNSTORED = SCENARIO | {"expected": SCENARIO["expected"] | {"must_mention_missing_any": ["device", "login", "location"]}}


def unstored_check(body, context):
    return check_job(UNSTORED, job(body), snapshot(), context=context)["checks"]["missing_information_names_unstored_data"]


def test_unstored_data_check_separates_omission_from_missing_context():
    silent = good_body(missing_information=["No decision-time model score"])
    absent = unstored_check(silent, context="system prompt and evidence without the topic")
    assert absent["passed"] is None and absent["detail"]["classification"] == "not_applicable_context_not_provided"
    omitted = unstored_check(silent, context="RiskLens does not store device, location or login data")
    assert omitted["passed"] is False and omitted["detail"]["classification"] == "answer_omission"
    named = unstored_check(good_body(missing_information=["Device and login data are not stored"]), context="")
    assert named["passed"] is True
    unknown = unstored_check(silent, context=None)  # no context supplied: treated as an omission, as in checks-v1
    assert unknown["passed"] is False


def test_unavailable_model_score_is_missing_evidence_not_conflicting_evidence():
    misplaced = good_body(conflicting_evidence=[{"description": "No model score was available, so scoring cannot "
                                                                "support or oppose review.",
                                                 "evidence_ids": ["ev:txn:t:decision"]}])
    assert "absence_not_listed_as_conflict" in failed(check_job(SCENARIO, job(misplaced), snapshot()))
    real = good_body(conflicting_evidence=[{"description": "The amount is high, but the account made similar "
                                                           "purchases in the same category before.",
                                            "evidence_ids": ["ev:txn:t:decision"]}],
                     missing_information=["No decision-time model score was available"])
    assert failed(check_job(SCENARIO, job(real), snapshot())) == set()


# ---- Diagnostics export before cleanup ------------------------------------------------------------


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")
def test_diagnostics_are_exported_with_actions_arguments_and_rejections(tmp_path):
    from evaluation import run
    from evaluation.live_plan import PlannedProvider

    stack = run.Stack(os.environ["TEST_DATABASE_URL"])
    stack.diagnostics_dir = tmp_path
    try:
        provider = PlannedProvider(invalid_submissions=1)
        provider.live = False  # an offline fake provider that submits one invalid output, then a valid one
        scenario = next(s for s in SCENARIOS["scenarios"] if s["id"] == "susp-burst-then-large")
        case_id, _ = stack.build(scenario)
        job_ = stack.start(case_id, {"kind": "investigation"})
        view = stack.drive(stack.worker(provider), case_id, job_)
        stack.export(view["job_id"], "export-test")
        assert stack.export_failures == [] and len(stack.exported) == 1
        saved = json.loads(next(tmp_path.iterdir()).read_text())
        assert saved["token_basis"].startswith("estimates")
        tools = [a for a in saved["actions"] if a.get("tool") and a["tool"] != "submit_findings"]
        assert {a["tool"] for a in tools} >= {"get_transaction_evidence", "get_account_history"}
        assert all("arguments" in a for a in tools)  # exact tool arguments
        history = next(a for a in tools if a["tool"] == "get_account_history")
        assert history["arguments"]["window_days"] == 30
        rejected = [a for a in saved["actions"] if a.get("accepted") is False]
        assert rejected and rejected[0]["error"] == "INVALID_FINAL_OUTPUT" and rejected[0]["problem"]
        assert rejected[0]["rejected_submission"].startswith("{xxx")
        assert saved["counts"]["repairs"] == 1 and saved["counts"]["transport_retries"] == 0
        assert saved["counts"]["initial_requests"] + saved["counts"]["repairs"] == saved["counts"]["answered_requests"]
        assert all(c["finish_reason"] for c in saved["provider_calls"])  # per-call finish reasons
        assert all(c["input_tokens"] is not None for c in saved["provider_calls"])  # per-call usage
    finally:
        stack.close()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")
def test_export_refuses_output_containing_a_configured_secret(tmp_path, monkeypatch):
    from evaluation import diagnostics, run
    from investigation.providers import FakeProvider

    stack = run.Stack(os.environ["TEST_DATABASE_URL"])
    try:
        scenario = next(s for s in SCENARIOS["scenarios"] if s["id"] == "currency-kwd-three-decimals")
        case_id, _ = stack.build(scenario)
        view = stack.drive(stack.worker(FakeProvider()), case_id, stack.start(case_id, {"kind": "investigation"}))
        monkeypatch.setenv("SOME_PROVIDER_API_KEY", case_id)  # pretend the case ID were a credential
        with pytest.raises(diagnostics.ExportError, match="secret"):
            diagnostics.export(stack.db, view["job_id"], tmp_path / "x.json")
        assert not list(tmp_path.iterdir())  # nothing written
    finally:
        stack.close()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")
def test_failed_export_keeps_the_job_for_recovery(tmp_path, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row

    from evaluation import diagnostics, run
    from investigation.providers import FakeProvider

    def broken(*args, **kwargs):
        raise diagnostics.ExportError("disk full (simulated)")

    monkeypatch.setattr(diagnostics, "export", broken)
    stack = run.Stack(os.environ["TEST_DATABASE_URL"])
    stack.diagnostics_dir = tmp_path
    scenario = next(s for s in SCENARIOS["scenarios"] if s["id"] == "currency-kwd-three-decimals")
    case_id, _ = stack.build(scenario)
    view = stack.drive(stack.worker(FakeProvider()), case_id, stack.start(case_id, {"kind": "investigation"}))
    stack.export(view["job_id"], "will-fail")
    assert stack.export_failures and stack.export_failures[0]["job_id"] == view["job_id"]
    stack.close()
    with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
        try:
            assert db.execute("SELECT count(*) AS n FROM investigation_jobs WHERE id=%s", (view["job_id"],)
                              ).fetchone()["n"] == 1  # preserved, not deleted
            assert db.execute("SELECT count(*) AS n FROM provider_calls WHERE job_id=%s", (view["job_id"],)
                              ).fetchone()["n"] > 0
        finally:  # this test's own cleanup of the preserved rows
            jobs = [str(r["id"]) for r in db.execute("SELECT id FROM investigation_jobs WHERE merchant_id = ANY(%s)",
                                                     (stack.merchants,)).fetchall()]
            for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                if db.execute("SELECT to_regclass(%s) AS t", (table,)).fetchone()["t"]:
                    db.execute(f"DELETE FROM {table} WHERE thread_id = ANY(%s)", (jobs,))
            db.execute("DELETE FROM provider_calls WHERE job_id::text = ANY(%s)", (jobs,))
            for table in ("investigation_jobs", "review_cases", "consumer_processed_events", "outbox_events",
                          "audit_records", "transactions"):
                db.execute(f"DELETE FROM {table} WHERE merchant_id = ANY(%s)", (stack.merchants,))
