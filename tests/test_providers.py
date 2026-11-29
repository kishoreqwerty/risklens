"""Provider behaviour without network access."""

from types import SimpleNamespace

import httpx
import openai
import pytest

from investigation.providers import OpenAIProvider, ProviderError
from investigation.settings import InvestigationSettings

KEY = "fake-provider-key-for-tests-0123456789"  # not a real key; deliberately not key-shaped


def settings(**overrides):
    values = {"database_url": "postgresql://unused/unused", "investigation_provider": "openai",
              "openai_api_key": KEY, "openai_model": "test-model", "openai_live_enabled": True, **overrides}
    return InvestigationSettings(_env_file=None, **values)


def test_live_calls_are_disabled_by_default():
    assert InvestigationSettings(database_url="x", _env_file=None).openai_live_enabled is False
    with pytest.raises(RuntimeError, match="disabled"):
        OpenAIProvider(settings(openai_live_enabled=False))
    with pytest.raises(RuntimeError, match="required"):
        OpenAIProvider(settings(openai_model=None))


def test_api_key_is_never_rendered():
    configured = settings()
    assert KEY not in repr(configured) and KEY not in str(configured.model_dump())
    assert configured.openai_api_key.get_secret_value() == KEY


def provider_raising(error):
    provider = OpenAIProvider(settings())
    provider.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kwargs: (_ for _ in ()).throw(error))))
    return provider


REQUEST = httpx.Request("POST", "https://api.openai.invalid/v1/chat/completions")


@pytest.mark.parametrize("error,kind,transient", [
    (openai.APITimeoutError(request=REQUEST), "timeout", True),
    (openai.RateLimitError("rate", response=httpx.Response(429, request=REQUEST), body=None), "rate_limited", True),
    (openai.InternalServerError("down", response=httpx.Response(503, request=REQUEST), body=None), "unavailable",
     True),
    (openai.APIConnectionError(request=REQUEST), "unavailable", True),
    (openai.AuthenticationError("bad", response=httpx.Response(401, request=REQUEST), body=None), "auth", False),
    (openai.BadRequestError("bad", response=httpx.Response(400, request=REQUEST), body=None), "bad_request", False),
])
def test_sdk_errors_map_to_retry_policy(error, kind, transient):
    with pytest.raises(ProviderError) as raised:
        provider_raising(error).complete([], [], 10)
    assert (raised.value.kind, raised.value.transient) == (kind, transient)


def test_successful_response_is_parsed():
    provider = OpenAIProvider(settings())
    message = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(
        id="call_1", function=SimpleNamespace(name="get_transaction_evidence", arguments='{"case_id": "x"}'))])
    response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                               usage=SimpleNamespace(prompt_tokens=120, completion_tokens=15), _request_id="req_abc")
    seen = {}

    def create(**kwargs):
        seen.update(kwargs)
        return response

    provider.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    turn = provider.complete([{"role": "user", "content": "hi"}], [], 77)
    assert (turn.tool_calls[0].name, turn.input_tokens, turn.output_tokens, turn.request_id) == (
        "get_transaction_evidence", 120, 15, "req_abc")
    assert seen["max_completion_tokens"] == 77 and seen["tool_choice"] == "required" and seen["model"] == "test-model"
