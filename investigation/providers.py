"""Model providers for the investigation agent.

`OpenAIProvider` calls the Chat Completions API with function tools. `FakeProvider`
(deterministic, offline) and `ScriptedProvider` (tests) implement the same interface.
Fake-provider runs exercise the agent loop, tools and validation; they say nothing about
real model quality.
"""

import json
import time
from dataclasses import dataclass, field


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON text exactly as the model produced it


@dataclass
class ModelTurn:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int | None = None
    output_tokens: int | None = None
    request_id: str | None = None
    finish_reason: str | None = None
    reasoning_tokens: int | None = None  # included in output_tokens when the provider reports it


class ProviderError(Exception):
    """kind: timeout | rate_limited | unavailable (transient) or bad_request | auth | invalid_response."""

    def __init__(self, kind: str, message: str, transient: bool, request_id: str | None = None):
        super().__init__(message)
        self.kind, self.transient, self.request_id = kind, transient, request_id


class OpenAIProvider:
    name = "openai"
    live = True

    def __init__(self, settings):
        from openai import OpenAI

        if not settings.openai_live_enabled:
            raise RuntimeError("OPENAI_LIVE_ENABLED is false; live calls are disabled")
        if settings.openai_api_key is None or not settings.openai_model:
            raise RuntimeError("OPENAI_API_KEY and OPENAI_MODEL are required for the OpenAI provider")
        self.model = settings.openai_model
        # The SDK's own retries are disabled; the agent applies its bounded retry policy.
        self.client = OpenAI(api_key=settings.openai_api_key.get_secret_value(), base_url=settings.openai_base_url,
                             timeout=settings.investigation_provider_timeout_seconds, max_retries=0)

    def complete(self, messages: list[dict], tools: list[dict], max_output_tokens: int) -> ModelTurn:
        import openai

        try:
            response = self.client.chat.completions.create(
                model=self.model, messages=messages, tools=tools, tool_choice="required",
                parallel_tool_calls=False, max_completion_tokens=max_output_tokens)
        except openai.APITimeoutError as error:
            raise ProviderError("timeout", "Provider request timed out", True) from error
        except openai.RateLimitError as error:
            raise ProviderError("rate_limited", "Provider rate limit or quota reached", True,
                                getattr(error, "request_id", None)) from error
        except (openai.APIConnectionError, openai.InternalServerError) as error:
            raise ProviderError("unavailable", "Provider unavailable", True, getattr(error, "request_id", None)) from error
        except openai.AuthenticationError as error:
            raise ProviderError("auth", "Provider rejected the credentials", False) from error
        except openai.APIStatusError as error:
            raise ProviderError("bad_request", f"Provider rejected the request ({error.status_code})", False,
                                getattr(error, "request_id", None)) from error
        choice = response.choices[0]
        message = choice.message
        calls = [ToolCall(c.id, c.function.name, c.function.arguments or "") for c in (message.tool_calls or [])]
        usage = response.usage
        details = getattr(usage, "completion_tokens_details", None)
        # completion_tokens includes reasoning tokens; the breakdown is kept for reporting.
        return ModelTurn(message.content, calls, getattr(usage, "prompt_tokens", None),
                         getattr(usage, "completion_tokens", None), getattr(response, "_request_id", None),
                         choice.finish_reason, getattr(details, "reasoning_tokens", None))


def _approx_tokens(value) -> int:
    return max(1, len(json.dumps(value, default=str)) // 4)


class ScriptedProvider:
    """Plays a list of steps. Each step is a ModelTurn, an exception to raise, or a callable
    (messages, tools) -> ModelTurn. Used by tests to drive exact agent behaviour."""

    name = "fake"
    model = "scripted"
    live = False

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = 0

    def complete(self, messages, tools, max_output_tokens) -> ModelTurn:
        self.calls += 1
        if not self.steps:
            raise ProviderError("invalid_response", "Script exhausted", False)
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step = step(messages, tools)
        if step.input_tokens is None:
            step.input_tokens = _approx_tokens(messages)
        if step.output_tokens is None:
            step.output_tokens = _approx_tokens([c.arguments for c in step.tool_calls]) + _approx_tokens(step.content)
        return step


class FakeProvider:
    """Deterministic offline policy: evidence, history, patterns, guidance, then a summary built
    mechanically from the returned evidence. Token counts are approximations (len/4)."""

    name = "fake"
    model = "fake-heuristic-v1"
    live = False

    def __init__(self, delay_seconds: float = 0.0):
        self.delay = delay_seconds

    def complete(self, messages, tools, max_output_tokens) -> ModelTurn:
        if self.delay:
            time.sleep(self.delay)
        case_id = _case_id(messages)
        allowed = [t["function"]["name"] for t in tools]
        used = {c["function"]["name"] for m in messages if m["role"] == "assistant" for c in m.get("tool_calls", [])}
        plan = [("get_transaction_evidence", {"case_id": case_id}),
                ("get_account_history", {"case_id": case_id, "window_days": 30, "limit": 20}),
                ("inspect_fraud_patterns", {"case_id": case_id}),
                ("retrieve_guidance", {"case_id": case_id, "query": _query(messages)})]
        for name, arguments in plan:
            if name in allowed and name not in used:
                return self._turn(messages, f"call-{len(used) + 1}", name, arguments)
        return self._turn(messages, f"call-{len(used) + 1}", "submit_findings", _summarise(messages, case_id))

    def _turn(self, messages, call_id, name, arguments):
        text = json.dumps(arguments)
        return ModelTurn(None, [ToolCall(call_id, name, text)], _approx_tokens(messages), _approx_tokens(text),
                         None, "tool_calls")


def _case_id(messages) -> str:
    import re

    match = re.search(r"case ([0-9a-f-]{36})", messages[1]["content"])
    return match.group(1)


def _observations(messages) -> list[dict]:
    items = []
    for message in messages:
        if message["role"] == "tool":
            try:
                items.extend(json.loads(message["content"]).get("evidence", []))
            except (ValueError, AttributeError):
                continue
    return items


def _query(messages) -> str:
    reasons = []
    for item in _observations(messages):
        if item["evidence_id"].endswith(":decision"):
            reasons = item["data"]["reason_codes"]
    return ("guidance for " + " ".join(reasons).replace("_", " ").lower())[:200] or "case review guidance"


def _summarise(messages, case_id) -> dict:
    items = _observations(messages)
    is_question = "<analyst_question>" in messages[1]["content"]
    decision = next((i for i in items if i["evidence_id"].endswith(":decision")), None)
    signals = [{"signal": f"Indicator {i['data']['indicator']} triggered", "evidence_ids": [i["evidence_id"]]}
               for i in items if i["evidence_id"].startswith("ev:pattern:") and i["data"].get("triggered")]
    request = next((i for i in items if i["evidence_id"].endswith(":request")), None)
    if decision:
        amount = (f" for {request['data']['currency']} {request['data']['amount_major']}"
                  if request and request["data"].get("amount_major") else "")
        ids = [decision["evidence_id"]] + ([request["evidence_id"]] if amount else [])
        signals.insert(0, {"signal": f"Decision {decision['data']['decision']}{amount} with reasons "
                                     f"{', '.join(decision['data']['reason_codes'])}", "evidence_ids": ids})
    references = sorted({e for s in signals for e in s["evidence_ids"]})
    outcome = "complete" if decision else "insufficient_evidence"
    common = {"case_id": case_id, "outcome": outcome, "evidence_references": references,
              "missing_information": ["Cardholder confirmation", "Device, location and login data (not stored)"],
              "limitations": ["Generated by the deterministic fake provider; not a model assessment"]}
    if is_question:
        return {**common, "answer": "Summary of the stored evidence for this question (fake provider).",
                "supporting_evidence": signals[:8]}
    explanations = [{"explanation": text, "evidence_ids": [i["evidence_id"]]}
                    for i in items if i["evidence_id"].startswith("ev:pattern:")
                    for text in i["data"].get("plausible_legitimate_explanations", [])[:1]][:8]
    references = sorted(set(references) | {e for x in explanations for e in x["evidence_ids"]})
    return {**common, "evidence_references": references,
            "summary": f"Fake-provider summary of case {case_id} from {len(items)} evidence items.",
            "observed_signals": signals[:10], "plausible_legitimate_explanations": explanations,
            "recommended_analyst_checks": ["Confirm the purchase with the cardholder",
                                           "Compare with the account's recent activity"]}
