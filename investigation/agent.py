"""One ReAct-style LangGraph agent: model -> tools -> model ... -> finalize.

Nodes:
- model:    enforce budgets (rounds, elapsed time, input/output tokens, live-token budget), call the
            provider with bounded retries for transient errors, append the assistant turn.
- tools:    execute the requested read-only tools (validated arguments, authorization inside each
            tool, bounded results), append observations, register returned evidence IDs.
            A turn without a tool call is malformed and gets a bounded number of repair prompts.
- finalize: validate the submit_findings payload (schema, case ID, every evidence reference was
            returned by a tool). Rejected submissions get repair prompts; then the run ends
            incomplete. Reference validation proves an ID exists, not that a claim is supported.

LangGraph checkpoints state after every node in PostgreSQL (thread_id = job ID), so a restarted
worker resumes from the last completed node. Tools are read-only, so re-running an interrupted
node is safe; an interrupted provider call may be repeated (and is recorded again).
"""

import json
import re
import time
from decimal import Decimal
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from investigation import prompts
from investigation.budget import input_upper_bound
from investigation.money import evidence_amounts, money_mentions, unsupported_money_mentions
from investigation.providers import ProviderError
from investigation.schemas import (
    EVIDENCE_TOOLS,
    REQUIRED_EVIDENCE,
    RESULT_SCHEMA_VERSION,
    InvestigationResult,
    QuestionAnswer,
)
from investigation.tools import ToolContext, execute, tool_schemas

SUBMIT = "submit_findings"


class AgentState(TypedDict, total=False):
    job_id: str
    kind: str
    merchant_id: str
    case_id: str
    transaction_id: str
    allowed_tools: list[str]
    max_rounds: int
    messages: list[dict]
    evidence: dict[str, str]
    pending: list[dict]
    rounds: int
    tool_calls: int
    repairs: int
    input_tokens: int
    output_tokens: int
    provider_calls: int
    retries: int
    started_at: float
    actions: list[dict]
    money_values: list[list[str]]  # [currency, amount_major] pairs returned by tools
    finish_reason: str | None
    intent: str | None
    outcome: dict | None


def initial_state(job: dict, settings) -> AgentState:
    from investigation.schemas import QUESTION_INTENTS
    from investigation.tools import TOOLS

    case_id = str(job["case_id"])
    if job["kind"] == "question":
        question = job["question"]
        allowed = QUESTION_INTENTS[question["intent"]]
        user = prompts.QUESTION.format(case_id=case_id, intent=question["intent"],
                                       question=question["question"].replace("<", "‹").replace(">", "›"))
        max_rounds = settings.investigation_question_max_rounds
    else:
        allowed, user, max_rounds = sorted(TOOLS), prompts.INVESTIGATE.format(case_id=case_id), \
            settings.investigation_max_rounds
    return AgentState(
        job_id=str(job["id"]), kind=job["kind"], intent=(job.get("question") or {}).get("intent"),
        merchant_id=job["merchant_id"], case_id=case_id,
        transaction_id=str(job["transaction_id"]), allowed_tools=allowed, max_rounds=max_rounds,
        messages=[{"role": "system", "content": prompts.SYSTEM.format(case_id=case_id)},
                  {"role": "user", "content": user}],
        evidence={}, pending=[], rounds=0, tool_calls=0, repairs=0, input_tokens=0, output_tokens=0,
        provider_calls=0, retries=0, started_at=time.time(), actions=[], money_values=[], finish_reason=None,
        outcome=None)


GUIDANCE_WORDS = re.compile(r"\b(playbooks?|guidance)\b", re.IGNORECASE)
NOVELTY_WORDS = re.compile(r"\b(first[- ]?(time|ever)|for the first time|never (before|previously)|"
                           r"new to (the|this) account)\b", re.IGNORECASE)


NEGATION_WORDS = re.compile(r"\b(no|not|never|without|unavailable|could not|cannot|missing|absent)\b",
                            re.IGNORECASE)


def claims_guidance(result) -> bool:
    """True if a sentence positively refers to playbooks/guidance. Sentences that state it was not
    retrieved or unavailable, and the missing_information/limitations fields, are allowed."""
    data = result.model_dump(mode="json")
    texts = [text for key, value in data.items() if key not in ("missing_information", "limitations")
             for text in (_strings(value) if not isinstance(value, str) else [value])]
    for text in texts:
        for sentence in re.split(r"(?<=[.;!?])\s+", text):
            if GUIDANCE_WORDS.search(sentence) and not NEGATION_WORDS.search(sentence):
                return True
    return False


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() if k != "evidence_ids" for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def evidence_categories(state) -> set[str]:
    """Required-evidence categories actually returned by tools in this run."""
    ids, transaction, case = state["evidence"], state["transaction_id"], state["case_id"]
    found = set()
    if f"ev:txn:{transaction}:decision" in ids:
        found.add("decision")
    if f"ev:txn:{transaction}:request" in ids:
        found.add("request")
    if any(e.startswith(f"ev:hist:{case}:") for e in ids):
        found.add("history")
    if any(e.startswith(f"ev:pattern:{case}:") for e in ids):
        found.add("patterns")
    if any(e.startswith("ev:doc:") for e in ids):
        found.add("guidance")
    return found


def result_texts(result) -> list[str]:
    """Every free-text field of a submitted result."""
    data = result.model_dump(mode="json")
    texts = [data.get("summary", ""), data.get("answer", "")]
    for key in ("observed_signals", "supporting_evidence"):
        texts += [item["signal"] for item in data.get(key, [])]
    texts += [item["explanation"] for item in data.get("plausible_legitimate_explanations", [])]
    texts += [item["description"] for item in data.get("conflicting_evidence", [])]
    for key in ("recommended_analyst_checks", "missing_information", "limitations"):
        texts += data.get(key, [])
    return [text for text in texts if text]


def submit_schema(kind: str) -> dict:
    model = QuestionAnswer if kind == "question" else InvestigationResult
    return {"type": "function", "function": {
        "name": SUBMIT, "description": "Submit the final structured result. Call exactly once, at the end.",
        "parameters": model.model_json_schema()}}


def ended(status: str, reason: str, **details) -> dict:
    return {"status": status, "reason": reason, **details}


def build_graph(settings, provider, retriever, connect, record_call, budget, checkpointer, sleep=time.sleep):
    """connect() -> psycopg connection for tool execution; record_call(job_id, **fields) stores a
    non-live provider call; budget (investigation.budget.LiveBudget) reserves and settles every
    live request, including retries."""

    def account(state, reservation, outcome, started, turn=None, request_id=None):
        latency = (time.perf_counter() - started) * 1000
        usage = {"input_tokens": turn.input_tokens if turn else None,
                 "output_tokens": turn.output_tokens if turn else None}
        if reservation is not None:
            budget.settle(reservation, outcome, reasoning_tokens=turn.reasoning_tokens if turn else None,
                          request_id=(turn.request_id if turn else request_id), latency_ms=latency, **usage)
        else:
            record_call(state["job_id"], provider=provider.name, model=provider.model, live=provider.live,
                        outcome=outcome, request_id=(turn.request_id if turn else request_id), latency_ms=latency,
                        **usage)

    def model_node(state: AgentState) -> dict:
        elapsed = time.time() - state["started_at"]
        limits = [
            (state["rounds"] >= state["max_rounds"], "ROUND_LIMIT"),
            (elapsed >= settings.investigation_max_seconds, "TIME_LIMIT"),
            (state["output_tokens"] >= settings.investigation_max_output_tokens, "OUTPUT_TOKEN_BUDGET"),
            (state["input_tokens"] >= settings.investigation_max_input_tokens, "INPUT_TOKEN_BUDGET"),
        ]
        for hit, reason in limits:
            if hit:
                return {"outcome": ended("incomplete", reason, detail=f"Execution budget reached: {reason}")}
        tools = tool_schemas(state["allowed_tools"]) + [submit_schema(state["kind"])]
        max_tokens = min(settings.investigation_max_output_tokens_per_call,
                         settings.investigation_max_output_tokens - state["output_tokens"])
        retries = 0
        for attempt in range(settings.investigation_provider_max_retries + 1):
            reservation = None
            if provider.live:
                # Upper bound for this request: input bytes + the output cap (which includes reasoning).
                reservation, budget_state = budget.reserve(
                    state["job_id"], provider.name, provider.model,
                    input_upper_bound(state["messages"], tools) + max_tokens)
                if reservation is None:
                    return {"outcome": ended("failed", "LIVE_TOKEN_BUDGET_EXHAUSTED", budget=budget_state,
                                             detail="The next request could exceed INVESTIGATION_LIVE_TOKEN_BUDGET"),
                            "provider_calls": state["provider_calls"] + attempt,
                            "retries": state["retries"] + retries}
            started = time.perf_counter()
            try:
                turn = provider.complete(state["messages"], tools, max_tokens)
            except ProviderError as error:
                account(state, reservation, error.kind, started, request_id=error.request_id)
                if not error.transient:
                    return {"outcome": ended("failed", f"PROVIDER_{error.kind.upper()}", detail=str(error)),
                            "provider_calls": state["provider_calls"] + attempt + 1,
                            "retries": state["retries"] + retries}
                remaining = settings.investigation_max_seconds - (time.time() - state["started_at"])
                delay = settings.investigation_provider_backoff_seconds * 2 ** attempt
                if attempt == settings.investigation_provider_max_retries or delay >= remaining:
                    return {"outcome": ended("failed", f"PROVIDER_{error.kind.upper()}_RETRIES_EXHAUSTED",
                                             detail=f"{attempt + 1} attempts: {error}"),
                            "provider_calls": state["provider_calls"] + attempt + 1,
                            "retries": state["retries"] + retries}
                retries += 1
                sleep(delay)
                continue
            except Exception as error:  # noqa: BLE001 - any other provider failure is recorded, not raised
                account(state, reservation, "error", started)
                return {"outcome": ended("failed", "PROVIDER_ERROR", detail=type(error).__name__)}
            account(state, reservation, "ok", started, turn)
            break
        message = {"role": "assistant", "content": turn.content}
        calls = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                 for c in turn.tool_calls]
        if calls:
            message["tool_calls"] = calls
        return {"messages": state["messages"] + [message], "pending": calls, "rounds": state["rounds"] + 1,
                "finish_reason": turn.finish_reason,
                "input_tokens": state["input_tokens"] + (turn.input_tokens or 0),
                "output_tokens": state["output_tokens"] + (turn.output_tokens or 0),
                "provider_calls": state["provider_calls"] + attempt + 1, "retries": state["retries"] + retries}

    def repair(state, messages, problem, reason, instruction=None) -> dict:
        if state["repairs"] >= settings.investigation_max_repairs:
            return {"messages": messages, "pending": [],
                    "outcome": ended("incomplete", reason, detail=problem)}
        text = instruction or prompts.REPAIR.format(problem=problem)
        return {"messages": messages + [{"role": "user", "content": text}], "pending": [],
                "repairs": state["repairs"] + 1}

    def truncated(state) -> bool:
        # Provider-reported output-limit stop (OpenAI finish_reason "length"), not a JSON guess.
        return state.get("finish_reason") == "length"

    def truncation_instruction() -> str:
        return prompts.TRUNCATED.format(limit=settings.investigation_max_output_tokens_per_call)

    def tools_node(state: AgentState) -> dict:
        messages, evidence, actions = list(state["messages"]), dict(state["evidence"]), list(state["actions"])
        calls, count = state["pending"], state["tool_calls"]
        if not calls:
            if truncated(state):
                return repair(state, messages, "output limit reached before a tool call", "OUTPUT_TRUNCATED",
                              truncation_instruction())
            return repair(state, messages, "no tool call was made", "MALFORMED_MODEL_OUTPUT")
        money_values = list(state.get("money_values", []))
        connection = connect()
        try:
            for call in calls:
                name, raw = call["function"]["name"], call["function"]["arguments"]
                started = time.perf_counter()
                if count >= settings.investigation_max_tool_calls:
                    observation, ids = {"error": {"code": "TOOL_CALL_LIMIT", "message":
                                                  "Tool-call budget used; call submit_findings now"}}, []
                elif name not in state["allowed_tools"]:
                    observation, ids = {"error": {"code": "TOOL_NOT_ALLOWED",
                                                  "message": f"{name!r} is not available here"}}, []
                else:
                    context = ToolContext(connection, state["merchant_id"], state["case_id"], retriever)
                    observation, ids = execute(context, name, raw, settings.investigation_tool_result_max_chars)
                    count += 1
                for evidence_id in ids:
                    evidence[evidence_id] = name
                for currency, value in sorted(evidence_amounts(observation.get("evidence", []))):
                    if [currency, str(value)] not in money_values:
                        money_values.append([currency, str(value)])
                try:
                    shown = json.loads(raw) if raw else {}
                except ValueError:
                    shown = {"unparsed": raw[:200]}
                actions.append({"round": state["rounds"], "tool": name, "arguments": shown,
                                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                                "evidence_ids": ids[:50], "error": (observation.get("error") or {}).get("code")})
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(observation)})
        finally:
            connection.close()
        return {"messages": messages, "evidence": evidence, "actions": actions, "pending": [], "tool_calls": count,
                "money_values": money_values}

    def finalize_node(state: AgentState) -> dict:
        messages = list(state["messages"])
        submit = next(c for c in state["pending"] if c["function"]["name"] == SUBMIT)
        for call in state["pending"]:
            if call is not submit:
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(
                    {"error": {"code": "NOT_EXECUTED", "message": "submit_findings must be called alone"}})})
        schema = QuestionAnswer if state["kind"] == "question" else InvestigationResult
        problem, reason, result, instruction = None, None, None, None
        try:
            result = schema.model_validate(json.loads(submit["function"]["arguments"] or ""))
        except ValueError as error:  # JSON or schema error (pydantic ValidationError is a ValueError)
            if truncated(state):
                problem, reason = "output cut off at the output-token limit", "OUTPUT_TRUNCATED"
                instruction = truncation_instruction()
            else:
                problem, reason = f"invalid submission: {str(error)[:600]}", "INVALID_FINAL_OUTPUT"
        if result is not None and str(result.case_id) != state["case_id"]:
            problem, reason = "case_id does not match the case under investigation", "INVALID_FINAL_OUTPUT"
        if result is not None and problem is None:
            unknown = sorted(set(result.evidence_references) - set(state["evidence"]))
            if unknown:
                problem = f"evidence IDs not returned by any tool: {unknown[:10]}"
                reason = "INVALID_EVIDENCE_REFERENCES"
        guidance_retrieved = any(e.startswith("ev:doc:") for e in state["evidence"])
        unsupported_money = []
        if result is not None and problem is None:
            texts = result_texts(result)
            known = {(currency, Decimal(value)) for currency, value in state.get("money_values", [])}
            unsupported_money = unsupported_money_mentions(texts, known)
            if unsupported_money:
                problem = (f"money amounts not found among the amount_major values returned by tools: "
                           f"{unsupported_money[:5]}. Quote amount_major with its currency code.")
                reason = "UNSUPPORTED_MONEY_AMOUNTS"
            elif not guidance_retrieved and claims_guidance(result):
                problem = ("no playbook guidance was retrieved in this run; do not mention playbooks or guidance "
                           "unless retrieve_guidance returned it")
                reason = "UNRETRIEVED_GUIDANCE_CLAIM"
            elif any(NOVELTY_WORDS.search(text) for text in texts):
                problem = ("history covers only the retrieved window; describe novelty as 'not seen in the retrieved "
                           "window' and do not say first-time, first-ever or new to the account")
                reason = "UNSUPPORTED_NOVELTY_CLAIM"
        # Outcome semantics are decided here from the evidence actually returned, not on the model's word.
        required = REQUIRED_EVIDENCE[state.get("intent") or state["kind"]]
        present = evidence_categories(state)
        missing = [category for category in required if category not in present]
        if result is not None and problem is None:
            if result.outcome == "complete" and missing:
                tools_needed = sorted({EVIDENCE_TOOLS[c] for c in missing})
                problem, reason = f"required evidence missing: {missing}", "REQUIRED_EVIDENCE_MISSING"
                instruction = prompts.REQUIRED_MISSING.format(missing=", ".join(missing), tools=", ".join(tools_needed))
            elif result.outcome == "insufficient_evidence" and not missing:
                problem, reason = "required evidence was retrieved", "MODEL_REPORTED_INSUFFICIENT_EVIDENCE"
                instruction = prompts.NOT_INSUFFICIENT
        actions = state["actions"] + [{"round": state["rounds"], "tool": SUBMIT, "accepted": problem is None,
                                       "error": reason}]
        if problem:
            messages.append({"role": "tool", "tool_call_id": submit["id"],
                             "content": json.dumps({"error": {"code": "SUBMISSION_REJECTED", "message": problem}})})
            update = repair(state, messages, problem, reason, instruction)
            if update.get("outcome"):
                update["outcome"]["rejected_submission"] = submit["function"]["arguments"][:4000]
            return {**update, "actions": actions}
        messages.append({"role": "tool", "tool_call_id": submit["id"], "content": json.dumps({"accepted": True})})
        decision_id = f"ev:txn:{state['transaction_id']}:decision"
        unavailable = sorted({a["tool"] for a in state["actions"] if a.get("error") and a["tool"] != SUBMIT
                              and a["tool"] in {EVIDENCE_TOOLS[c] for c in missing}})
        validation = {
            "result_schema_version": RESULT_SCHEMA_VERSION,
            "required_evidence": list(required), "required_evidence_missing": missing,
            "required_tools_that_reported_errors": unavailable,
            "schema_valid": True, "case_id_matches": True,
            "references_checked": len(result.evidence_references), "all_references_returned_by_tools": True,
            "decision_evidence_retrieved": decision_id in state["evidence"],
            "money_mentions_checked": len(money_mentions(" ".join(result_texts(result)))),
            "money_mentions_match_evidence": True,
            "guidance_retrieved": guidance_retrieved,
            "guidance_note": None if guidance_retrieved else "No playbook guidance was retrieved in this run.",
            "note": "Checks: schema, case ID, every cited ID was returned by a tool, every money mention equals "
                    "an amount_major returned by a tool, novelty wording, and required-evidence availability. They "
                    "do not prove that claims are supported and do not establish that other claims are correct. "
                    "Completion means the required evidence was gathered and summarized, not a fraud verdict. "
                    "Analyst review is required.",
        }
        payload = {"result": result.model_dump(mode="json"), "validation": validation}
        if missing:  # only reachable with outcome insufficient_evidence (complete+missing is rejected above)
            outcome = ended("incomplete", "INSUFFICIENT_EVIDENCE",
                            detail=f"Required evidence unavailable: {missing}", **payload)
        else:
            outcome = ended("completed", "OK", **payload)
        return {"messages": messages, "pending": [], "actions": actions, "outcome": outcome}

    def after_model(state: AgentState) -> str:
        if state.get("outcome"):
            return END
        if any(c["function"]["name"] == SUBMIT for c in state["pending"]):
            return "finalize"
        return "tools"

    def after_step(state: AgentState) -> str:
        return END if state.get("outcome") else "model"

    graph = StateGraph(AgentState)
    graph.add_node("model", model_node)
    graph.add_node("tools", tools_node)
    graph.add_node("finalize", finalize_node)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", after_model, ["tools", "finalize", END])
    graph.add_conditional_edges("tools", after_step, ["model", END])
    graph.add_conditional_edges("finalize", after_step, ["model", END])
    return graph.compile(checkpointer=checkpointer)


def run(graph, job: dict, settings) -> tuple[dict, bool]:
    """Run or resume the job's graph. Returns (final_state, resumed)."""
    config = {"configurable": {"thread_id": str(job["id"])}, "recursion_limit": 500}
    snapshot = graph.get_state(config)
    if snapshot.values and not snapshot.next:
        return snapshot.values, True  # finished before a crash; only the job update was lost
    if snapshot.values:
        return graph.invoke(None, config), True
    return graph.invoke(initial_state(job, settings), config), False


def usage_summary(state: dict, settings, provider) -> dict[str, Any]:
    cost = None
    if provider.live and settings.openai_input_usd_per_mtok is not None and settings.openai_output_usd_per_mtok \
            is not None:
        cost = round(state["input_tokens"] / 1e6 * settings.openai_input_usd_per_mtok
                     + state["output_tokens"] / 1e6 * settings.openai_output_usd_per_mtok, 6)
    return {"rounds": state["rounds"], "tool_calls": state["tool_calls"], "provider_calls": state["provider_calls"],
            "retries": state["retries"], "repairs": state["repairs"], "input_tokens": state["input_tokens"],
            "output_tokens": state["output_tokens"], "tokens_are_estimates": not provider.live,
            "estimated_cost_usd": cost, "elapsed_seconds": round(time.time() - state["started_at"], 3)}
