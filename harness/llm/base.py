import json
import re
from typing import Any, Literal, Optional, Protocol

from pydantic import BaseModel, field_validator, model_validator

"""
Provider-agnostic LLM interface + the structured `Decision` schema.
"""

class LLMError(Exception):
    """A provider call failed (transport error, rate limit, upstream 5xx, malformed
    response). Lets call sites handle provider failures without importing a concrete SDK's
    exception types — the provider client is responsible for wrapping its own errors in this."""


class LLMAuthError(LLMError):
    """The provider rejected the API key (401/403). Distinct from a transient LLMError
    because a bad key is not retryable — it needs reconfiguration, not a retry."""


class LLMRateLimitError(LLMError):
    """The provider throttled the request (HTTP 429). Transient and retryable — distinct
    from a generic LLMError so a continuous agent can treat a throttled wake as 'skip and
    retry next wake' rather than a hard failure, and the dashboard can label it as such."""


class CompletionResult(BaseModel):
    """What every provider returns: verbatim text + token usage + model string."""

    text: str
    usage: dict[str, Any] = {}
    model: str = ""


def _as_prob(x: Any) -> Optional[float]:
    """Coerce a model's probability value to a float, tolerating numeric strings
    and percent strings ("70%" -> 0.7). Returns None if it isn't usable."""
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, str):
        s = x.strip()
        is_pct = s.endswith("%")
        try:
            f = float(s.rstrip("%").strip())
        except ValueError:
            return None
        return f / 100 if is_pct else f
    return None


MAX_EVIDENCE_ITEMS = 8
_MAX_EVIDENCE_FIELD_CHARS = 300


class Evidence(BaseModel):
    """One checkable fact the decision relied on: what, how much, where from, as of when."""

    claim: str
    value: Optional[str] = None
    source_url: Optional[str] = None
    as_of: Optional[str] = None


def _evidence_items(v: Any) -> Optional[list[Evidence]]:
    if not isinstance(v, list):
        return None
    out: list[Evidence] = []
    for item in v[:MAX_EVIDENCE_ITEMS]:
        if not isinstance(item, dict):
            continue
        fields = {
            k: (str(item[k])[:_MAX_EVIDENCE_FIELD_CHARS] if item.get(k) is not None else None)
            for k in ("claim", "value", "source_url", "as_of")
        }
        if fields["claim"]:
            out.append(Evidence(**fields))
    return out or None


class Decision(BaseModel):
    """Structured agent decision parsed from model output."""

    reasoning: str = ""
    action: Literal["buy", "sell", "hold"]
    market_address: Optional[str] = None
    outcome_idx: Optional[int] = None
    size_usdc: Optional[float] = None
    # The agent's OWN probability estimate per outcome, {outcome_idx: prob in 0..1}. captured for Brier calibration scoring of the agent (not the market). 
    estimates: Optional[dict[int, float]] = None
    # Facts the decision rests on, so reflection can check them against how the market settled.
    # Optional and lenient: malformed evidence is dropped, never rejects the decision.
    evidence: Optional[list[Evidence]] = None
    official_source_checked: Optional[bool] = None

    @field_validator("evidence", mode="before")
    @classmethod
    def _coerce_evidence(cls, v: Any) -> Optional[list[Evidence]]:
        return _evidence_items(v)

    @field_validator("official_source_checked", mode="before")
    @classmethod
    def _coerce_checked(cls, v: Any) -> Optional[bool]:
        if isinstance(v, bool):
            return v
        if isinstance(v, str) and v.strip().lower() in ("true", "yes", "false", "no"):
            return v.strip().lower() in ("true", "yes")
        return None

    @field_validator("estimates", mode="before")
    @classmethod
    def _coerce_estimates(cls, v: Any) -> Optional[dict[int, float]]:
        if v is None:
            return None
        if isinstance(v, dict):
            items = list(v.items())
        elif isinstance(v, (list, tuple)):  # array aligned to outcome index
            items = list(enumerate(v))
        else:
            return None
        out: dict[int, float] = {}
        for k, val in items:
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue  # drop non-index keys (e.g. "yes")
            prob = _as_prob(val)
            if prob is not None:
                out[idx] = prob
        return out or None

    @model_validator(mode="after")
    def _trade_actions_need_target(self) -> "Decision":
        if self.action in ("buy", "sell"):
            if self.market_address is None or self.outcome_idx is None:
                raise ValueError(f"{self.action} requires market_address and outcome_idx")
            if self.size_usdc is None or self.size_usdc <= 0:
                raise ValueError(f"{self.action} requires a positive size_usdc")
        return self


class LLMClient(Protocol):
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
    ) -> CompletionResult: ...


# Robust JSON extraction (cheaper/reasoning models often wrap or prepend text).
def extract_json_object(text: str) -> Optional[dict[str, Any]]:
    """Best-effort: parse the first valid top-level JSON object in `text`."""
    if not text:
        return None
    text = text.strip()
    # 1) the whole thing
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # 2) a fenced ```json ... ``` block
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        try:
            obj = json.loads(fence.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    # 3) the first balanced {...} span. Track string/escape state so braces
    #    inside string values (e.g. reasoning="buy if p > {x}") aren't counted.
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start : i + 1]
                    try:
                        obj = json.loads(candidate)
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    return None


def parse_decision(text: str) -> Optional[Decision]:
    """Parse `text` into a validated Decision, or None if it can't be parsed."""
    obj = extract_json_object(text)
    if obj is None:
        return None
    # tolerate common key drift
    if "outcome_idx" not in obj and "outcome" in obj:
        try:
            obj["outcome_idx"] = int(obj["outcome"])
        except (TypeError, ValueError):
            pass
    try:
        return Decision.model_validate(obj)
    except Exception:
        return None
