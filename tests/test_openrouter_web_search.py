"""Offline unit tests for OpenRouter web search wiring in OpenRouterClient.complete().

Covers: the server tool is injected into extra_body only when web_search is on; the model's
web-search citations are captured into the returned usage dict; and a model that rejects tool
use fails open (retry once without the tool) instead of failing the run.
"""

import httpx
import openai
import pytest

from harness.llm.base import LLMError
from harness.llm.openrouter_client import (
    WEB_SEARCH_MAX_RESULTS,
    WEB_SEARCH_MAX_TOTAL_RESULTS,
    OpenRouterClient,
)

REQ = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
WEB_TOOL = {
    "type": "openrouter:web_search",
    "parameters": {
        "max_results": WEB_SEARCH_MAX_RESULTS,
        "max_total_results": WEB_SEARCH_MAX_TOTAL_RESULTS,
    },
}


class _Msg:
    def __init__(self, content, annotations=None):
        self.content = content
        self._annotations = annotations

    def model_dump(self):
        d = {"role": "assistant", "content": self.content}
        if self._annotations is not None:
            d["annotations"] = self._annotations
        return d


class _Usage:
    def __init__(self, d):
        self._d = d

    def model_dump(self):
        return dict(self._d)


class _Resp:
    def __init__(self, content="{}", annotations=None, model="openai/gpt-4o-mini"):
        self.choices = [type("C", (), {"message": _Msg(content, annotations)})()]
        self.usage = _Usage({"total_tokens": 5})
        self.model = model


def _client(monkeypatch, outcomes):
    """Client whose create() yields `outcomes` in order (a _Resp to return or an Exception to
    raise); records the kwargs of each call so tests can assert what was sent."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    c = OpenRouterClient()
    calls: list[dict] = []
    queue = list(outcomes)

    def fake_create(*args, **kwargs):
        calls.append(kwargs)
        out = queue.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(c._client.chat.completions, "create", fake_create)
    return c, calls


def test_web_search_injects_server_tool(monkeypatch):
    c, calls = _client(monkeypatch, [_Resp()])
    c.complete("s", "u", model_identifier="m", web_search=True)
    assert calls[0]["extra_body"]["tools"] == [WEB_TOOL]
    # The result caps must be present — they're the guard against prompt/cost blowup.
    params = calls[0]["extra_body"]["tools"][0]["parameters"]
    assert params["max_results"] == WEB_SEARCH_MAX_RESULTS
    assert params["max_total_results"] == WEB_SEARCH_MAX_TOTAL_RESULTS


def test_web_search_respects_per_call_caps(monkeypatch):
    c, calls = _client(monkeypatch, [_Resp()])
    c.complete(
        "s",
        "u",
        model_identifier="m",
        web_search=True,
        web_search_max_results=8,
        web_search_max_total_results=30,
    )
    params = calls[0]["extra_body"]["tools"][0]["parameters"]
    assert params["max_results"] == 8
    assert params["max_total_results"] == 30


def test_the_search_limit_is_sent_only_when_one_is_given(monkeypatch):
    c, calls = _client(monkeypatch, [_Resp(), _Resp()])
    c.complete("s", "u", model_identifier="m", web_search=True, web_search_max_uses=3)
    c.complete("s", "u", model_identifier="m", web_search=True)
    limited, unlimited = (call["extra_body"]["tools"][0]["parameters"] for call in calls)
    assert limited["max_uses"] == 3
    assert "max_uses" not in unlimited  # nothing new is sent for a caller that sets no limit


def test_web_search_never_raises_the_configured_total(monkeypatch):
    c, calls = _client(monkeypatch, [_Resp()])
    c.complete(
        "s",
        "u",
        model_identifier="m",
        web_search=True,
        web_search_max_results=10,
        web_search_max_total_results=3,
    )
    params = calls[0]["extra_body"]["tools"][0]["parameters"]
    # #105: a total of 3 used to be raised to 10 silently. Now the per-search count shrinks.
    assert params["max_results"] == 3
    assert params["max_total_results"] == 3


def test_no_tool_when_web_search_off(monkeypatch):
    c, calls = _client(monkeypatch, [_Resp()])
    c.complete("s", "u", model_identifier="m")  # default web_search=False
    assert "tools" not in (calls[0]["extra_body"] or {})


def test_web_citations_captured_into_usage(monkeypatch):
    annotations = [
        {"type": "url_citation", "url_citation": {"url": "https://ex.com/a", "title": "A"}},
        {"type": "url_citation", "url_citation": {"url": "https://ex.com/b"}},  # title missing
    ]
    c, _ = _client(monkeypatch, [_Resp(annotations=annotations)])
    res = c.complete("s", "u", model_identifier="m", web_search=True)
    assert res.usage["web_citations"] == [
        {"url": "https://ex.com/a", "title": "A"},
        {"url": "https://ex.com/b", "title": ""},
    ]


def test_no_citations_key_when_none(monkeypatch):
    c, _ = _client(monkeypatch, [_Resp(annotations=None)])
    res = c.complete("s", "u", model_identifier="m", web_search=True)
    assert "web_citations" not in res.usage


def test_fails_open_when_model_rejects_tools(monkeypatch):
    err = openai.NotFoundError(
        "No endpoints found that support tool use",
        response=httpx.Response(404, request=REQ),
        body=None,
    )
    c, calls = _client(monkeypatch, [err, _Resp()])
    res = c.complete("s", "u", model_identifier="m", web_search=True)
    assert len(calls) == 2  # retried once
    assert calls[0]["extra_body"]["tools"] == [WEB_TOOL]  # first attempt carried the tool
    assert "tools" not in (calls[1]["extra_body"] or {})  # retry dropped it
    assert res.usage["web_search_unsupported"] is True


def test_not_found_without_web_search_does_not_retry(monkeypatch):
    # A 404 unrelated to tools (web search off) must surface, not silently retry.
    err = openai.NotFoundError(
        "model not found", response=httpx.Response(404, request=REQ), body=None
    )
    c, calls = _client(monkeypatch, [err])
    with pytest.raises(LLMError):
        c.complete("s", "u", model_identifier="m")  # web_search defaults off
    assert len(calls) == 1  # no fail-open retry
