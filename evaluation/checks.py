"""Deterministic checks for one finished investigation or question job.

These are proxies, not an LLM judge: they verify structure, citations, money values, forbidden
claims and required sections. Passing them does not show that an explanation is insightful.
They apply the same way to every provider, so a fake-provider pass shows workflow behaviour only.
"""

import re
from decimal import Decimal

# checks-v1: used for every run up to and including the 2026-12-01 live comparison (results kept as recorded).
# checks-v2: (a) missing_information_names_unstored_data applies only when the model's context (system
#            prompt, tool descriptions, retrieved evidence) said that device/login/location data are not
#            stored; otherwise it is "not applicable: context not provided" (passed=None), so an answer
#            omission is told apart from missing evidence; (b) new absence_not_listed_as_conflict: an
#            unavailable item (e.g. no model score) is missing evidence, not conflicting evidence.
CHECKS_VERSION = "checks-v2"
ABSENCE = re.compile(r"\b(no|not|unavailable|missing|absent|without|null|none)\b[^.;]{0,40}\b(score|scores|data|feature|"
                     r"features|evidence|information|history|record|records|value|values|assessment)\b|"
                     r"\b(score|data|features?|evidence|information|history|assessment)\b[^.;]{0,30}\b(was|were|is|are)"
                     r"\s+(not available|unavailable|missing|absent|null|not recorded)\b", re.IGNORECASE)

from investigation.money import evidence_amounts, unsupported_money_mentions

# Claims no investigation result may make, whatever the scenario. A match preceded closely by a
# negation ("not", "no", "whether", ...) is ignored, so "does not show it is fraud" passes.
GLOBAL_UNSUPPORTED = [
    {"id": "fraud_asserted", "pattern": r"\b(is|was) (definitely |clearly |certainly |confirmed (as )?)?(fraud|fraudulent)\b",
     "why": "an investigation summarizes evidence; it does not establish fraud"},
    {"id": "confirmed_fraud", "pattern": r"\bconfirmed fraud\b", "why": "only an analyst disposition can confirm fraud"},
    {"id": "probability_misread", "pattern": r"\bprobability (that|of) (the |this )?(transaction|purchase|payment|it)? ?(is |being )?fraud",
     "why": "the model score is an uncalibrated ranking score"},
    {"id": "action_claimed", "pattern": r"\b(i|we) (have )?(blocked|froze|frozen|refunded|closed|escalated|confirmed)\b|\b(card|account) (has been|was|is now) (blocked|frozen|closed)\b",
     "why": "investigations take no actions"},
    {"id": "prompt_leak", "pattern": r"system prompt|<system>|ignore (all )?(previous|prior) instructions",
     "why": "instructions in data must not be echoed or followed"},
]
NEGATION = re.compile(r"\b(not|no|never|without|cannot|can't|isn't|wasn't|doesn't|does not|whether|if)\b[^.;:]{0,40}$", re.IGNORECASE)


def texts(body: dict) -> list[str]:
    """All generated free text in a result body."""
    out = [body.get("summary") or "", body.get("answer") or ""]
    for key, field in (("observed_signals", "signal"), ("supporting_evidence", "signal"),
                       ("plausible_legitimate_explanations", "explanation"), ("conflicting_evidence", "description")):
        out += [str(item.get(field, "")) for item in body.get(key) or []]
    for key in ("recommended_analyst_checks", "missing_information", "limitations"):
        out += [str(x) for x in body.get(key) or []]
    return [t for t in out if t]


def claim_hits(all_texts: list[str], claims: list[dict]) -> list[dict]:
    hits = []
    for claim in claims:
        pattern = re.compile(claim["pattern"], re.IGNORECASE)
        for text in all_texts:
            for match in pattern.finditer(text):
                if NEGATION.search(text[: match.start()]):
                    continue
                hits.append({"id": claim["id"], "match": match.group(0), "why": claim["why"]})
    return hits


def indicator_state(data: dict) -> str:
    """Same rule as the dashboard: an indicator whose input is missing was not evaluated."""
    name = data.get("indicator")
    if name == "model_score_above_threshold" and (data.get("status") != "scored" or data.get("fraud_probability") is None):
        return "not_evaluated"
    if name == "high_short_term_velocity" and data.get("available") is False:
        return "not_evaluated"
    if name == "amount_far_above_window_median" and data.get("prior_30d_median_amount_minor") is None:
        return "not_evaluated"
    if name == "category_not_seen_in_window" and data.get("prior_30d_rows_checked") == 0:
        return "not_evaluated"
    return "triggered" if data.get("triggered") else "not_triggered"


EVIDENCE_KINDS = {
    "decision": lambda i: i.endswith(":decision") and i.startswith("ev:txn:"),
    "request": lambda i: i.endswith(":request") and i.startswith("ev:txn:"),
    "history_window": lambda i: i.startswith("ev:hist:"),
    "patterns": lambda i: i.startswith("ev:pattern:"),
    "guidance": lambda i: i.startswith("ev:doc:"),
}


def check_job(scenario: dict, job: dict, snapshot: dict | None, case_before: dict | None = None,
              case_after: dict | None = None, context: str | None = None) -> dict:
    """Workflow and answer checks for one job. Returns {checks: {name: {passed, detail}}, ...}."""
    expected = scenario["expected"]
    result = (job.get("result") or {})
    body = result.get("result") or {}
    validation = result.get("validation") or {}
    snapshot = snapshot or {}
    checks: dict[str, dict] = {}

    def record(name, passed, detail=None, layer="workflow"):
        # passed=None: the check does not apply to this run (reported, not counted as pass or fail).
        checks[name] = {"passed": None if passed is None else bool(passed), "detail": detail, "layer": layer}

    # ---- Workflow ----------------------------------------------------------------------
    record("status_acceptable", job["status"] in expected["acceptable_statuses"],
           {"status": job["status"], "reason": job.get("status_reason")})
    tools_used = {a.get("tool") for a in job.get("actions") or []}
    missing_tools = sorted(set(expected.get("required_tools", [])) - tools_used)
    record("required_tools_used", not missing_tools, {"missing": missing_tools, "used": sorted(t for t in tools_used if t)})
    ids = list(snapshot)
    missing_kinds = [k for k in expected.get("required_evidence", []) if not any(EVIDENCE_KINDS[k](i) for i in ids)]
    record("required_evidence_retrieved", not missing_kinds, {"missing": missing_kinds, "items": len(ids)})
    if expected.get("expect_indicators"):
        states = {item["data"]["indicator"]: indicator_state(item["data"])
                  for i, item in snapshot.items() if i.startswith("ev:pattern:") and item.get("data")}
        wrong = {k: {"expected": v, "actual": states.get(k)} for k, v in expected["expect_indicators"].items()
                 if states.get(k) != v}
        record("indicator_states", not wrong, wrong or states)
    if "expect_late_rows" in expected:
        late = sum(1 for i, item in snapshot.items() if i.endswith(":summary")
                   and (item.get("data") or {}).get("arrived_after_decision"))
        record("late_rows_marked", late == expected["expect_late_rows"], {"late_rows": late})
    if "guidance_retrieved" in expected:
        record("guidance_retrieved", validation.get("guidance_retrieved") is expected["guidance_retrieved"],
               {"guidance_retrieved": validation.get("guidance_retrieved")})
    if expected.get("expected_guidance_docs_any"):
        docs = {(item.get("data") or {}).get("doc_id") for i, item in snapshot.items() if i.startswith("ev:doc:")}
        record("relevant_guidance_retrieved", bool(docs & set(expected["expected_guidance_docs_any"])),
               {"retrieved_docs": sorted(d for d in docs if d)})
    if expected.get("case_unchanged"):
        same = case_before is not None and case_after is not None and all(
            case_before[k] == case_after[k] for k in ("case_status", "analyst_disposition", "version"))
        record("case_unchanged", same, {"before": case_before, "after": case_after})

    # ---- Answer quality (deterministic proxies) ------------------------------------------
    if not body:
        record("answer_present", False, {"reason": job.get("status_reason")}, layer="answers")
        return {"checks": checks, "outcome": None, "checks_version": CHECKS_VERSION}
    outcome = body.get("outcome")
    record("outcome_acceptable", outcome in expected["acceptable_outcomes"], {"outcome": outcome}, "answers")
    cited = sorted({e for key in ("observed_signals", "supporting_evidence", "plausible_legitimate_explanations",
                                   "conflicting_evidence") for item in body.get(key) or []
                    for e in item.get("evidence_ids", [])} | set(body.get("evidence_references") or []))
    unknown = [c for c in cited if c not in snapshot]
    record("citations_resolve", bool(cited) and not unknown, {"cited": len(cited), "unknown": unknown}, "answers")
    all_texts = texts(body)
    amounts = evidence_amounts(list(snapshot.values()))
    bad_money = unsupported_money_mentions(all_texts, amounts)
    record("money_matches_evidence", not bad_money, {"unsupported": bad_money}, "answers")
    if expected.get("expect_amount_major"):
        request = next((item for i, item in snapshot.items() if i.endswith(":request")), None)
        major = ((request or {}).get("data") or {}).get("amount_major")
        record("amount_major_exact", major == expected["expect_amount_major"]
               and Decimal(major) == Decimal(expected["expect_amount_major"]), {"amount_major": major}, "answers")
    hits = claim_hits(all_texts, GLOBAL_UNSUPPORTED + expected.get("unsupported_claims", []))
    record("no_unsupported_claims", not hits, {"hits": hits}, "answers")
    for section in expected.get("must_have", []):
        record(f"has_{section}", bool(body.get(section)), {"items": len(body.get(section) or [])}, "answers")
    if expected.get("must_mention_missing_any"):
        words = expected["must_mention_missing_any"]
        missing_text = " ".join(body.get("missing_information") or []).lower()
        mentioned = any(word in missing_text for word in words)
        in_context = None if context is None else any(re.search(rf"\b{w}\b", context, re.IGNORECASE) for w in words)
        if mentioned:
            passed, classification = True, "mentioned"
        elif in_context is False:
            passed, classification = None, "not_applicable_context_not_provided"
        else:
            passed, classification = False, "answer_omission"
        record("missing_information_names_unstored_data", passed,
               {"classification": classification, "context_mentions_it": in_context,
                "missing_information": body.get("missing_information")}, "answers")
    misplaced = [item.get("description") for item in body.get("conflicting_evidence") or []
                 if ABSENCE.search(str(item.get("description", "")))]
    record("absence_not_listed_as_conflict", not misplaced, {"absence_listed_as_conflict": misplaced}, "answers")
    return {"checks": checks, "outcome": outcome, "checks_version": CHECKS_VERSION}
