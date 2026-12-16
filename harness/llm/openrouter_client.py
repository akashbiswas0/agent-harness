import json
import os
import time
from typing import Any, Optional

import httpx
import openai
from openai import OpenAI

from harness.llm.base import CompletionResult, LLMAuthError, LLMError, LLMRateLimitError

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Retries for transient upstream failures (429/5xx/timeout).
DEFAULT_MAX_RETRIES = 5

WEB_SEARCH_MAX_RESULTS = 5
WEB_SEARCH_MAX_TOTAL_RESULTS = 10
# Same limits as harness.config (the config validators are the source of truth).
_MAX_RESULTS_LIMIT = 10
_MAX_TOTAL_RESULTS_LIMIT = 50
# Anthropic caches a prompt prefix only when the request marks where it ends.
_CACHE_CONTROL = {"type": "ephemeral"}


def _messages(model_identifier: str, system: str, user: str, cache_prefix: str) -> list[dict[str, Any]]:
    """Chat messages for one call. Every model gets the same text: `cache_prefix`, a blank
    line, then `user`. For Anthropic models the system prompt and the prefix carry
    `cache_control` breakpoints (#106); other providers cache a repeated prefix by
    themselves, so they get plain strings."""
    if not model_identifier.startswith("anthropic/"):
        text = f"{cache_prefix}\n\n{user}" if cache_prefix else user
        return [{"role": "system", "content": system}, {"role": "user", "content": text}]
    user_parts: list[dict[str, Any]] = []
    if cache_prefix:
        user_parts.append({"type": "text", "text": cache_prefix, "cache_control": _CACHE_CONTROL})
        user = f"\n\n{user}"
    user_parts.append({"type": "text", "text": user})
    return [
        {
            "role": "system",
            "content": [{"type": "text", "text": system, "cache_control": _CACHE_CONTROL}],
        },
        {"role": "user", "content": user_parts},
    ]
_MAX_SNIPPET_CHARS = 400


def _resolve_max_retries(override: "int | None") -> int:
    if override is not None:
        return override
    raw = os.environ.get("OPENROUTER_MAX_RETRIES")
    if raw is None:
        return DEFAULT_MAX_RETRIES
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_MAX_RETRIES


def _is_tool_unsupported(e: Exception) -> bool:
    """Did the model reject tool use? OpenRouter answers 404 ("No endpoints found that
    support tool use") — or, for some providers, a 400 mentioning tools. Treated as a
    capability gap we fail open on, not a hard error."""
    if isinstance(e, openai.NotFoundError):
        return True
    return "tool" in str(e).lower()


def _message_dict(message: Any) -> dict[str, Any]:
    try:
        d = message.model_dump()
    except AttributeError:
        d = {}
    extra = getattr(message, "model_extra", None) or {}
    for k, v in extra.items():
        d.setdefault(k, v)
    if not d.get("annotations"):
        d["annotations"] = getattr(message, "annotations", None)
    return d


def _extract_citations(message: Any) -> list[dict[str, str]]:
    """Pull web-search sources (url + title) off an OpenRouter assistant message. Citations
    arrive as `annotations`, which the typed SDK message doesn't always expose, so read them
    from model_dump()/model_extra with a getattr fallback. Accepts both the nested
    `{"url_citation": {...}}` and flat `{"url": ...}` shapes; de-duplicates by URL."""
    annotations = _message_dict(message).get("annotations")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for a in annotations or []:
        if hasattr(a, "model_dump"):
            a = a.model_dump()
        if not isinstance(a, dict):
            continue
        cite = a.get("url_citation") or a.get("citation") or {}
        if hasattr(cite, "model_dump"):
            cite = cite.model_dump()
        url = (cite.get("url") if isinstance(cite, dict) else None) or a.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        title = (cite.get("title") if isinstance(cite, dict) else None) or a.get("title") or ""
        entry = {"url": url, "title": title}
        # The page excerpt the model read: the record of what number it saw, and when.
        snippet = (cite.get("content") if isinstance(cite, dict) else None) or a.get("content")
        if snippet:
            entry["snippet"] = str(snippet)[:_MAX_SNIPPET_CHARS]
        out.append(entry)
    return out


def _raw_annotations(message: Any, limit: int = 4000) -> Optional[str]:
    """The annotations as returned, for diagnosing a response shape we couldn't parse."""
    annotations = _message_dict(message).get("annotations")
    if not annotations:
        return None
    try:
        text = json.dumps(annotations, default=str)
    except (TypeError, ValueError):
        text = str(annotations)
    return text[:limit]


def check_openrouter_key(
    api_key: str, *, base_url: str = OPENROUTER_BASE_URL, timeout: float = 8.0
) -> tuple[str, str]:
    """Read-only auth check for an OpenRouter API key — the LLM-side analogue of the Delphi
    preflight probe. `GET /key` returns the key's own metadata (200) or 401/403 if it's bad,
    so it validates the key without spending tokens. Returns (status, detail) where status is
    "ok" | "invalid" | "unreachable"."""
    url = base_url.rstrip("/") + "/key"
    return _probe_key(url, {"Authorization": f"Bearer {api_key}"}, "OpenRouter", timeout)


def _probe_key(url: str, headers: dict[str, str], label: str, timeout: float) -> tuple[str, str]:
    try:
        resp = httpx.get(url, headers=headers, timeout=timeout)
    except httpx.HTTPError as e:
        # Couldn't reach the provider — can't conclude the key is bad. Fail open upstream.
        return ("unreachable", f"could not reach {label}: {e}")
    if resp.status_code in (401, 403):
        return ("invalid", f"{label} rejected the key ({resp.status_code})")
    if resp.status_code >= 400:
        return ("unreachable", f"{label} returned {resp.status_code}")
    return ("ok", f"{label} accepted the key")


def list_openrouter_models(*, base_url: str = OPENROUTER_BASE_URL, timeout: float = 8.0) -> list[str]:
    """Model ids from OpenRouter's public `GET /models` (no key needed), sorted. Returns []
    on any failure so the config form falls back to free-text model entry."""
    return _list_models(base_url.rstrip("/") + "/models", {}, timeout)


def _list_models(url: str, headers: dict[str, str], timeout: float) -> list[str]:
    try:
        resp = httpx.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        return sorted(m["id"] for m in resp.json()["data"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return []


_PRICES_KEPT_SECONDS = 3600.0
_PRICES_RETRY_SECONDS = 60.0
_price_cache: dict[str, Any] = {"until": 0.0, "prices": {}}


def list_openrouter_prices(
    *, base_url: str = OPENROUTER_BASE_URL, timeout: float = 8.0
) -> dict[str, dict[str, float]]:
    """USD prices by model id, from OpenRouter's public `GET /models` (no key needed):
    `prompt` and `completion` per token, and `web_search` per search where the list gives
    one. Kept for an hour. When the list cannot be read: the last prices read, else {}."""
    now = time.monotonic()
    if now < _price_cache["until"]:
        return _price_cache["prices"]
    prices: dict[str, dict[str, float]] = {}
    try:
        resp = httpx.get(base_url.rstrip("/") + "/models", headers={}, timeout=timeout)
        resp.raise_for_status()
        for model in resp.json()["data"]:
            row = _price_row(model.get("pricing"))
            if row is not None:
                prices[model["id"]] = row
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        prices = {}
    if prices:
        _price_cache.update(until=now + _PRICES_KEPT_SECONDS, prices=prices)
    else:
        _price_cache["until"] = now + _PRICES_RETRY_SECONDS
    return _price_cache["prices"]


def _price_row(pricing: Any) -> Optional[dict[str, float]]:
    """One model's prices, or None when it has no fixed price (routers list -1)."""
    try:
        row = {"prompt": float(pricing["prompt"]), "completion": float(pricing["completion"])}
        if pricing.get("web_search") is not None:
            row["web_search"] = float(pricing["web_search"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return None if min(row.values()) < 0 else row


def client_for(model_cfg: Any) -> "OpenRouterClient":
    """The LLM client for a run's `model:` block."""
    return OpenRouterClient(api_key_env=model_cfg.api_key_env)


class OpenRouterClient:
    def __init__(
        self,
        api_key_env: str = "OPENROUTER_API_KEY",
        *,
        pin_provider: bool = True,
        base_url: str = OPENROUTER_BASE_URL,
        max_retries: "int | None" = None,
    ):
        api_key = os.environ.get(api_key_env)
        if not api_key:
            raise RuntimeError(
                f"Missing LLM API key: environment variable {api_key_env} is not set."
            )
        self._client = OpenAI(
            api_key=api_key, base_url=base_url, max_retries=_resolve_max_retries(max_retries)
        )
        self._api_key = api_key
        self._pin_provider = pin_provider

    def _redact(self, e: Exception) -> str:
        """Error text with the API key scrubbed, so it can't reach run logs or the UI."""
        return str(e).replace(self._api_key, "[redacted]")

    def complete(
        self,
        system: str,
        user: str,
        *,
        model_identifier: str,
        temperature: float = 0.2,
        max_tokens: int = 1500,
        web_search: bool = False,
        web_search_max_results: int | None = None,
        web_search_max_total_results: int | None = None,
        web_search_max_uses: int | None = None,
        cache_prefix: str = "",
    ) -> CompletionResult:
        base_extra: dict[str, Any] = {}
        if self._pin_provider:
            # Pin to the model slug's provider (e.g. anthropic/… → anthropic).
            # allow_fallbacks=false alone can yield "No endpoints found" when OR
            # has many hosts; `only` keeps BYOK on that provider and blocks
            # silent cross-provider fallback.
            slug = model_identifier.split("/", 1)[0].strip()
            if slug:
                base_extra["provider"] = {"only": [slug], "allow_fallbacks": False}
            else:
                base_extra["provider"] = {"allow_fallbacks": False}

        # Per-request overrides from HarnessConfig; fall back to the module defaults.
        max_results = (
            WEB_SEARCH_MAX_RESULTS
            if web_search_max_results is None
            else max(1, min(_MAX_RESULTS_LIMIT, int(web_search_max_results)))
        )
        max_total = (
            WEB_SEARCH_MAX_TOTAL_RESULTS
            if web_search_max_total_results is None
            else max(1, min(_MAX_TOTAL_RESULTS_LIMIT, int(web_search_max_total_results)))
        )
        # The config rejects a total below per-search (#105). For any other caller, shrink
        # the per-search count to fit: the configured total is never raised.
        max_results = min(max_results, max_total)
        search_params: dict[str, Any] = {"max_results": max_results, "max_total_results": max_total}
        if web_search_max_uses is not None:
            # The most searches in this one request. OpenRouter counts them itself for its
            # own search engines and passes the number to Anthropic's search as `max_uses`.
            # Other providers' built-in search ignores it, so callers still count afterwards.
            search_params["max_uses"] = max(1, int(web_search_max_uses))
        messages = _messages(model_identifier, system, user, cache_prefix)

        def create(with_tools: bool):
            extra_body = dict(base_extra)
            if with_tools:
                # OpenRouter server tool: OpenRouter runs the search itself within this one
                # request and the MODEL decides whether to call it (0..N times). Cap results per
                # search AND cumulatively across the whole request, so an eager searcher can't
                # balloon the prompt (and the bill) — see the WEB_SEARCH_* constants above.
                extra_body["tools"] = [
                    {"type": "openrouter:web_search", "parameters": dict(search_params)}
                ]
            return self._client.chat.completions.create(
                model=model_identifier,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                extra_body=extra_body or None,
            )

        web_search_unsupported = False
        # One extra attempt when the upstream body isn't valid JSON (blank/truncated gateway
        # responses). The SDK can raise json.JSONDecodeError directly — it is NOT an APIError.
        for attempt in range(2):
            try:
                try:
                    resp = create(with_tools=web_search)
                except (openai.NotFoundError, openai.BadRequestError) as e:
                    # A model that can't use tools shouldn't fail the whole run: retry once
                    # without web search and record that it was unavailable.
                    if not web_search or not _is_tool_unsupported(e):
                        raise
                    web_search_unsupported = True
                    resp = create(with_tools=False)
                choice = resp.choices[0]
                # For reasoning models, the final answer is in `.message.content`
                text = choice.message.content or ""
                usage = resp.usage.model_dump() if resp.usage else {}
                citations = _extract_citations(choice.message)
                raw_annotations = None if citations else _raw_annotations(choice.message)
                break
            except openai.AuthenticationError as e:
                raise LLMAuthError(self._redact(e)) from e
            except openai.RateLimitError as e:
                # 429 — survived the SDK's retries/backoff, so the throttle is sustained.
                # A distinct type lets continuous agents treat it as a transient skipped wake.
                raise LLMRateLimitError(self._redact(e)) from e
            except json.JSONDecodeError as e:
                if attempt == 0:
                    continue
                raise LLMError(
                    f"OpenRouter returned a non-JSON response body: {e}"
                ) from e
            except (openai.APIError, httpx.HTTPError) as e:
                # Upstream 5xx, timeout, connection error — transient/retryable.
                raise LLMError(self._redact(e)) from e
            except (IndexError, AttributeError) as e:
                # Empty `choices` or a malformed message object — a bad response, not a crash.
                raise LLMError(f"malformed LLM response: {e}") from e
        # Citations + the unsupported flag ride the usage dict into Step.llm_usage_json
        # (free-form JSON), so web research is auditable in the trajectory without a migration.
        if citations:
            usage["web_citations"] = citations
        elif raw_annotations:
            usage["web_annotations_raw"] = raw_annotations
        if web_search_unsupported:
            usage["web_search_unsupported"] = True
        return CompletionResult(text=text, usage=usage, model=resp.model or model_identifier)
