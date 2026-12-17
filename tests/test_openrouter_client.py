import httpx
import openai
import pytest

from harness.llm.base import LLMAuthError, LLMError, LLMRateLimitError
from harness.llm.openrouter_client import (
    DEFAULT_MAX_RETRIES,
    OpenRouterClient,
    list_openrouter_models,
    list_openrouter_prices,
)

"""
Offline unit tests for OpenRouterClient's error wrapping: SDK/transport failures must surface
as the provider-agnostic LLMError / LLMAuthError so call sites (e.g. the guide endpoint) can
map them to retryable HTTP statuses instead of leaking a raw SDK exception as a 500.
"""

REQ = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")


def _client(monkeypatch, raises=None, returns=None, key="test-key"):
    monkeypatch.setenv("OPENROUTER_API_KEY", key)
    c = OpenRouterClient()

    def fake_create(*args, **kwargs):
        if raises is not None:
            raise raises
        return returns

    monkeypatch.setattr(c._client.chat.completions, "create", fake_create)
    return c


def _complete(c):
    return c.complete("sys", "usr", model_identifier="openai/gpt-4o-mini")


def test_auth_error_becomes_llm_auth_error(monkeypatch):
    err = openai.AuthenticationError("bad key", response=httpx.Response(401, request=REQ), body=None)
    c = _client(monkeypatch, raises=err)
    with pytest.raises(LLMAuthError):
        _complete(c)


def test_api_key_is_redacted_from_errors(monkeypatch):
    key = "sk-or-secret-0123456789abcd"
    err = openai.AuthenticationError(
        f"Incorrect API key provided: {key}", response=httpx.Response(401, request=REQ), body=None
    )
    c = _client(monkeypatch, raises=err, key=key)
    with pytest.raises(LLMAuthError) as e:
        _complete(c)
    assert key not in str(e.value)


def test_rate_limit_becomes_llm_rate_limit_error(monkeypatch):
    # A 429 surviving the SDK retries must map to the distinct (still LLMError-subclass) type
    # so continuous agents can treat it as a transient skipped wake.
    err = openai.RateLimitError("slow down", response=httpx.Response(429, request=REQ), body=None)
    c = _client(monkeypatch, raises=err)
    with pytest.raises(LLMRateLimitError):
        _complete(c)
    assert issubclass(LLMRateLimitError, LLMError)


def test_default_max_retries_above_sdk_default(monkeypatch):
    monkeypatch.delenv("OPENROUTER_MAX_RETRIES", raising=False)
    c = _client(monkeypatch)
    assert c._client.max_retries == DEFAULT_MAX_RETRIES


def test_max_retries_env_override(monkeypatch):
    monkeypatch.setenv("OPENROUTER_MAX_RETRIES", "9")
    c = _client(monkeypatch)
    assert c._client.max_retries == 9


def test_max_retries_invalid_env_falls_back(monkeypatch):
    monkeypatch.setenv("OPENROUTER_MAX_RETRIES", "not-a-number")
    c = _client(monkeypatch)
    assert c._client.max_retries == DEFAULT_MAX_RETRIES


def test_transport_error_becomes_llm_error(monkeypatch):
    c = _client(monkeypatch, raises=httpx.ConnectError("connection refused"))
    with pytest.raises(LLMError):
        _complete(c)


def test_json_decode_error_becomes_llm_error(monkeypatch):
    import json

    c = _client(monkeypatch, raises=json.JSONDecodeError("Expecting value", "", 0))
    with pytest.raises(LLMError, match="non-JSON"):
        _complete(c)


def test_json_decode_error_retries_once(monkeypatch):
    import json

    from harness.llm.base import CompletionResult

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    c = OpenRouterClient()
    calls = {"n": 0}

    def fake_create(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise json.JSONDecodeError("Expecting value", "", 0)
        msg = type("M", (), {"content": '{"action":"hold","reasoning":"ok"}'})()
        choice = type("C", (), {"message": msg})()
        usage = type("U", (), {"model_dump": lambda self: {"total_tokens": 1}})()
        return type("R", (), {"choices": [choice], "usage": usage, "model": "m"})()

    monkeypatch.setattr(c._client.chat.completions, "create", fake_create)
    out = _complete(c)
    assert calls["n"] == 2
    assert "hold" in out.text


def test_auth_error_is_an_llm_error_subclass():
    # Call sites may catch the broad LLMError; auth must still match it.
    assert issubclass(LLMAuthError, LLMError)


def test_pin_provider_sets_only_from_model_slug(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    c = OpenRouterClient(pin_provider=True)
    captured: dict = {}

    def fake_create(*args, **kwargs):
        captured.update(kwargs)
        msg = type("M", (), {"content": "ok"})()
        choice = type("C", (), {"message": msg})()
        usage = type("U", (), {"model_dump": lambda self: {}})()
        return type("R", (), {"choices": [choice], "usage": usage, "model": "m"})()

    monkeypatch.setattr(c._client.chat.completions, "create", fake_create)
    c.complete("s", "u", model_identifier="anthropic/claude-sonnet-5")
    assert captured["extra_body"]["provider"] == {
        "only": ["anthropic"],
        "allow_fallbacks": False,
    }


def test_list_models_sorted_ids(monkeypatch):
    def fake_get(url, timeout, headers=None):
        assert url.endswith("/models")
        return httpx.Response(200, json={"data": [{"id": "z/b"}, {"id": "a/c"}]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    assert list_openrouter_models() == ["a/c", "z/b"]


@pytest.mark.parametrize(
    "outcome",
    [httpx.ConnectError("down"), httpx.Response(503), httpx.Response(200, text="not json"), httpx.Response(200, json={})],
)
def test_list_models_falls_back_to_empty(monkeypatch, outcome):
    """Any OpenRouter failure yields [] so the config form keeps its free-text model field."""

    def fake_get(url, timeout, headers=None):
        if isinstance(outcome, Exception):
            raise outcome
        outcome.request = httpx.Request("GET", url)
        return outcome

    monkeypatch.setattr(httpx, "get", fake_get)
    assert list_openrouter_models() == []


def _models_response(url, data):
    return httpx.Response(200, json={"data": data}, request=httpx.Request("GET", url))


def test_list_prices_reads_token_and_search_prices(monkeypatch):
    from harness.llm import openrouter_client

    calls = []

    def fake_get(url, timeout, headers=None):
        calls.append(url)
        return _models_response(url, [
            {"id": "lab/a", "pricing": {"prompt": "0.000002", "completion": "0.00001", "web_search": "0.01"}},
            {"id": "lab/b", "pricing": {"prompt": "0.00000015", "completion": "0.0000006"}},
            {"id": "lab/router", "pricing": {"prompt": "-1", "completion": "-1"}},  # no fixed price
            {"id": "lab/broken", "pricing": {"prompt": "n/a"}},
            {"id": "lab/none"},
        ])

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(openrouter_client, "_price_cache", {"until": 0.0, "prices": {}})
    prices = list_openrouter_prices()
    assert prices == {
        "lab/a": {"prompt": 0.000002, "completion": 0.00001, "web_search": 0.01},
        "lab/b": {"prompt": 0.00000015, "completion": 0.0000006},
    }
    assert list_openrouter_prices() == prices and len(calls) == 1  # kept, not fetched again


def test_list_prices_keeps_the_last_good_list_when_openrouter_is_down(monkeypatch):
    from harness.llm import openrouter_client

    def down(url, timeout, headers=None):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "get", down)
    monkeypatch.setattr(openrouter_client, "_price_cache", {"until": 0.0, "prices": {}})
    assert list_openrouter_prices() == {}

    known = {"lab/a": {"prompt": 0.000002, "completion": 0.00001}}
    monkeypatch.setattr(openrouter_client, "_price_cache", {"until": 0.0, "prices": known})
    assert list_openrouter_prices() == known
