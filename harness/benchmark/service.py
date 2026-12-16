import logging
from datetime import datetime, timezone
from statistics import mean
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlmodel import Session, select

from harness.benchmark import scoring
from harness.benchmark.models import (
    MAX_CONTESTANTS,
    Benchmark,
    BenchmarkContestant,
    BenchmarkRules,
)
from harness.benchmark.rounds import BENCHMARK_WAKE_REASON, effective_budget
from harness.benchmark.store import BenchmarkStore
from harness.config import max_run_spend_usd
from harness.delphi.client import DelphiClientProtocol, DelphiError
from harness.estimate import DEFAULT_COST_PER_CALL_USD, SPEND_ACK_THRESHOLD_USD
from harness.metrics import usage_cost, usage_counts
from harness.scaffolds.base import current_name
from harness.settlement import parse_market_time
from harness.store.models import Run, Step, iso_utc

"""
What the API does with a benchmark besides running its rounds: check a new benchmark's
settings, estimate its cost, record how its markets resolved, and assemble its results.
"""

logger = logging.getLogger(__name__)



class BenchmarkInvalid(Exception):
    """The requested benchmark cannot be created; the message says why."""


class ContestantSpec(BaseModel):
    label: Optional[str] = None
    model_identifier: str = Field(min_length=1)
    archetype: str = "default"

    @field_validator("archetype")
    @classmethod
    def _current_name(cls, v: str) -> str:
        return current_name(v)


def label_contestants(contestants: list[ContestantSpec]) -> list[ContestantSpec]:
    """Give every contestant a label of its own, in place: its own, else the model's short
    name. The same model entered twice gets "name" and "name (2)"."""
    seen: set[str] = set()
    for c in contestants:
        label = (c.label or "").strip() or c.model_identifier.split("/")[-1]
        base, n = label, 2
        while label.lower() in seen:
            label = f"{base} ({n})"
            n += 1
        seen.add(label.lower())
        c.label = label
    return contestants


class BenchmarkRequest(BaseModel):
    name: Optional[str] = None
    snapshot_id: str
    # paper, or live: test tokens on testnet, real money on mainnet.
    money: Literal["paper", "live"] = "paper"
    contestants: list[ContestantSpec] = Field(min_length=1, max_length=MAX_CONTESTANTS)
    rules: BenchmarkRules = Field(default_factory=BenchmarkRules)
    # Confirms a benchmark whose model spend can pass the confirmation threshold.
    spend_ack: bool = False

    @model_validator(mode="after")
    def _labels(self) -> "BenchmarkRequest":
        label_contestants(self.contestants)
        return self


def validate_request(store: BenchmarkStore, req: BenchmarkRequest) -> int:
    """Raise BenchmarkInvalid unless this benchmark can be created. Returns the number of
    markets in its snapshot."""
    from harness.scaffolds import REGISTRY
    from harness.scaffolds.prompt_library import load_prompt_archetypes

    snapshot = store.get_snapshot(req.snapshot_id)
    if snapshot is None:
        raise BenchmarkInvalid(f"snapshot not found: {req.snapshot_id}")
    market_count = len(store.snapshot_markets(req.snapshot_id))
    if market_count == 0:
        raise BenchmarkInvalid("the snapshot has no markets")
    if req.money != "paper":
        raise BenchmarkInvalid(
            "benchmarks with test tokens or real money are not built yet; use paper for now"
        )
    load_prompt_archetypes()
    for c in req.contestants:
        if c.archetype not in REGISTRY:
            raise BenchmarkInvalid(
                f"unknown strategy '{c.archetype}' for {c.label}; available: {sorted(REGISTRY)}"
            )
    limit = max_run_spend_usd()
    if req.rules.spend_cap_usd > limit:
        raise BenchmarkInvalid(
            f"the spend cap per contestant must be at most {limit:g} (server limit), "
            f"got {req.rules.spend_cap_usd:g}"
        )
    return market_count


def recent_call_costs(
    store: BenchmarkStore,
    model_identifier: str,
    *,
    max_searches: Optional[int] = None,
    limit: int = 200,
) -> list[float]:
    """Reported cost of this model's latest benchmark calls. With `max_searches`, only of
    the calls that made no more web searches than that, which is what a call costs under
    that limit. Trade calls are left out: they carry a whole market list and cost several
    times as much."""
    with Session(store.engine) as s:
        rows = s.exec(
            select(Step.llm_usage_json)
            .join(Run, Run.run_id == Step.run_id)  # type: ignore[arg-type]
            .where(
                Run.model_identifier == model_identifier,
                Run.wake_reason == BENCHMARK_WAKE_REASON,
            )
            .order_by(Step.step_id.desc())  # type: ignore[union-attr]
            .limit(limit)
        ).all()
    return [
        cost
        for cost, searches in ((usage_cost(u), usage_counts(u)["web_searches"]) for u in rows)
        if cost and (max_searches is None or searches <= max_searches)
    ]


# What one benchmark call uses, until calls of the model itself are recorded. Measured on
# the first real benchmark (30 calls with web search, 2026-12-10): the prompt is about
# 1,700 tokens, a call makes 2 to 3 searches, and the search results are billed as about
# 35,000 more input tokens on average. At list prices these counts gave $0.071 a call
# where $0.067 was charged.
PROMPT_TOKENS = 1_700
SEARCH_INPUT_TOKENS = 35_000
SEARCHES_PER_CALL = 2.7
OUTPUT_TOKENS = 1_500
# One search, when OpenRouter's list gives no search price for the model.
DEFAULT_SEARCH_PRICE_USD = 0.01


MIN_MEASURED_CALLS = 5


def _kept_to(allowed: Optional[int]) -> str:
    """Which recorded calls an estimate was measured on, for its basis text."""
    if allowed is None:
        return ""
    if allowed == 0:
        return " that made no web search"
    return f" that made at most {allowed} web search{'' if allowed == 1 else 'es'}"


def typical_searches(rules: BenchmarkRules) -> float:
    """Searches a typical call makes under these rules: the measured number, or the
    benchmark's own limit when that is lower."""
    if not rules.web_search:
        return 0.0
    limit = rules.max_searches_per_call
    return SEARCHES_PER_CALL if limit is None else min(SEARCHES_PER_CALL, float(limit))


def priced_call(price: dict[str, float], *, searches: float) -> float:
    """Cost of one typical benchmark call at a model's list prices. Search results are
    billed as input tokens, so fewer searches also mean a shorter prompt."""
    tokens_in = PROMPT_TOKENS + SEARCH_INPUT_TOKENS * searches / SEARCHES_PER_CALL
    cost = tokens_in * price["prompt"] + OUTPUT_TOKENS * price["completion"]
    return cost + searches * price.get("web_search", DEFAULT_SEARCH_PRICE_USD)


def _typical_call(searches: float) -> str:
    if not searches:
        return f"a typical call without web search (about {PROMPT_TOKENS:,} tokens in, {OUTPUT_TOKENS:,} out)"
    tokens_in = round(PROMPT_TOKENS + SEARCH_INPUT_TOKENS * searches / SEARCHES_PER_CALL, -2)
    count = "2 to 3 searches" if searches == SEARCHES_PER_CALL else f"{searches:g} search{'' if searches == 1 else 'es'}"
    return f"a typical call with web search (about {tokens_in:,.0f} tokens in, {OUTPUT_TOKENS:,} out, {count})"


def estimate(
    store: BenchmarkStore,
    rules: BenchmarkRules,
    market_count: int,
    contestants: list[ContestantSpec],
    *,
    prices: Optional[dict[str, dict[str, float]]] = None,
) -> dict[str, Any]:
    """Model spend before launch, per contestant and in total: the opening round, and the
    most it can reach if every market is re-checked as often as allowed. Both stop at the
    spend cap, which is the only exact figure here.

    The cost of one call is, in this order: the mean of the model's recorded benchmark
    calls that kept to these rules' search limit; the model's list price (`prices`, by
    model id) times a typical call; a placeholder when neither is known."""
    calls_per_market = rules.calls_per_market()
    cap = rules.spend_cap_usd
    rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    for c in contestants:
        # Searches a call may make under these rules: 0 with search off, None for any number.
        allowed = rules.search_limit() if rules.web_search else 0
        costs = recent_call_costs(store, c.model_identifier, max_searches=allowed)
        price = (prices or {}).get(c.model_identifier)
        # A handful of recorded calls is enough; fewer are used only when there is no price.
        if len(costs) >= MIN_MEASURED_CALLS or (costs and price is None):
            per_call, source = mean(costs), "measured"
            basis = f"measured on {len(costs)} recorded benchmark calls of this model{_kept_to(allowed)}"
        elif price is not None:
            searches = typical_searches(rules)
            per_call, source = priced_call(price, searches=searches), "priced"
            basis = f"OpenRouter's price for this model × {_typical_call(searches)}"
        else:
            per_call, source = DEFAULT_COST_PER_CALL_USD, "placeholder"
            basis = "a rough placeholder, because OpenRouter's price for this model could not be read"
        opening = per_call * market_count
        ceiling = opening * calls_per_market
        rows.append(
            {
                "label": c.label,
                "model_identifier": c.model_identifier,
                "per_call_usd": round(per_call, 4),
                "source": source,
                "basis": basis,
                "opening_usd": round(min(cap, opening), 2),
                "ceiling_usd": round(min(cap, ceiling), 2),
                "capped": ceiling > cap,
            }
        )
        if opening > cap:
            warnings.append(
                f"{c.label}: the first round alone is estimated at ${opening:.2f}, above the "
                f"${cap:.2f} spend cap. It would stop after about {int(cap // per_call)} of the "
                f"{market_count} markets and have no forecast for the rest. Raise the spend "
                "cap or use fewer markets."
            )
    opening_total = round(sum(r["opening_usd"] for r in rows), 2)
    ceiling_total = round(sum(r["ceiling_usd"] for r in rows), 2)
    return {
        "markets": market_count,
        "calls_per_market": calls_per_market,
        "max_rechecks_per_market": rules.rechecks_allowed(),
        "contestants": rows,
        "opening_usd": opening_total,
        "ceiling_usd": ceiling_total,
        "spend_cap_usd": cap,
        "hard_limit_usd": round(cap * len(rows), 2),
        "needs_confirmation": ceiling_total > SPEND_ACK_THRESHOLD_USD,
        "confirm_threshold_usd": SPEND_ACK_THRESHOLD_USD,
        "warnings": warnings,
    }


def create(store: BenchmarkStore, req: BenchmarkRequest) -> str:
    """Validate and store a new benchmark (status `created`). Returns its id."""
    market_count = validate_request(store, req)
    snapshot = store.get_snapshot(req.snapshot_id)
    assert snapshot is not None
    rules = req.rules.model_copy(update={"budget_usdc": effective_budget(req.rules, market_count)})
    name = (req.name or "").strip() or " vs ".join(c.label or "" for c in req.contestants)
    return store.create_benchmark(
        name=name[:200],
        snapshot_id=req.snapshot_id,
        network=snapshot.network,
        money=req.money,
        rules=rules,
        contestants=[
            {"label": c.label or "", "model_identifier": c.model_identifier, "archetype": c.archetype}
            for c in req.contestants
        ],
    )


def asked_markets(store: BenchmarkStore, bench: Benchmark) -> list[Any]:
    """The snapshot's markets minus those left out for every contestant."""
    dropped = {str(d.get("market_address", "")).lower() for d in (bench.dropped_json or [])}
    return [
        m for m in store.snapshot_markets(bench.snapshot_id) if m.market_address.lower() not in dropped
    ]


def record_results(
    store: BenchmarkStore,
    bench: Benchmark,
    live: DelphiClientProtocol,
    *,
    now: Optional[datetime] = None,
) -> dict[str, int]:
    """Ask the chain how each closed, unresolved market of the benchmark came out, and
    mark the benchmark final once every market it asked about has a result."""
    now = now or datetime.now(timezone.utc)
    markets = asked_markets(store, bench)
    checked = newly = errors = 0
    for m in markets:
        if m.winning_outcome_idx is not None:
            continue
        closes_at = parse_market_time(m.resolves_at)
        if closes_at is not None and closes_at > now:
            continue  # still trading: nothing to learn yet
        checked += 1
        try:
            fresh = live.get_market(m.market_address, with_prices=False)
        except DelphiError as e:
            errors += 1
            logger.info("benchmark %s: result of %s unreadable: %s", bench.benchmark_id, m.market_address, e)
            continue
        if fresh.winning_outcome_idx is not None:
            store.set_winner(bench.snapshot_id, m.market_address, fresh.winning_outcome_idx)
            newly += 1
    resolved = sum(1 for m in asked_markets(store, bench) if m.winning_outcome_idx is not None)
    if bench.status == "watching" and markets and resolved == len(markets):
        store.update_benchmark(bench.benchmark_id, status="final", ended_at=now)
    return {"checked": checked, "resolved_now": newly, "resolved": resolved, "errors": errors}


def calls_over_search_limit(
    store: BenchmarkStore, contestants: list[BenchmarkContestant], limit: int
) -> dict[str, int]:
    """Per contestant label: calls that made more searches than the benchmark allows. A
    provider whose own search ignores the limit shows up here."""
    labels = {c.contestant_id: c.label for c in contestants}
    if not labels:
        return {}
    with Session(store.engine) as s:
        rows = s.exec(
            select(Run.session_id, Step.llm_usage_json)
            .join(Run, Run.run_id == Step.run_id)  # type: ignore[arg-type]
            .where(Run.session_id.in_(list(labels)))  # type: ignore[union-attr]
        ).all()
    over: dict[str, int] = {}
    for session_id, usage in rows:
        if usage_counts(usage)["web_searches"] > limit:
            over[labels[session_id]] = over.get(labels[session_id], 0) + 1
    return over


def _search_note(
    store: BenchmarkStore, rules: BenchmarkRules, contestants: list[BenchmarkContestant]
) -> str:
    """What the results cannot tell you about web search, for the results page."""
    if not rules.web_search:
        return "Web search was off for every contestant."
    same_way = "With web search on, models do not all search the same way."
    limit = rules.max_searches_per_call
    if limit is None:
        return same_way
    over = calls_over_search_limit(store, contestants, limit)
    if not over:
        return same_way
    who = ", ".join(f"{label} in {n} call{'' if n == 1 else 's'}" for label, n in sorted(over.items()))
    return (
        f"{same_way} The limit of {limit} search{'' if limit == 1 else 'es'} per call was not "
        f"kept by every provider: {who} made more, so it had more to go on."
    )


def results(store: BenchmarkStore, bench: Benchmark) -> dict[str, Any]:
    """The results page of one benchmark: verdict, standings and the market-by-market table."""
    rules = bench.rules()
    markets = asked_markets(store, bench)
    contestants = store.contestants(bench.benchmark_id)
    spend = store.contestant_spend([c.contestant_id for c in contestants])
    scored = scoring.score(
        [
            scoring.MarketResult(
                address=m.market_address,
                question=m.question,
                outcomes=list(m.outcomes_json or []),
                winner=m.winning_outcome_idx,
            )
            for m in markets
        ],
        [
            scoring.Reading(
                reading_id=r.reading_id or 0,
                address=r.market_address,
                probabilities=list(r.implied_probabilities_json or []),
                kind=r.kind,
            )
            for r in store.readings(bench.benchmark_id)
        ],
        [
            scoring.Contestant(
                contestant_id=c.contestant_id,
                label=c.label,
                model_identifier=c.model_identifier,
                archetype=current_name(c.archetype),
                status=c.status,
                note=c.note,
                spend_usd=float(spend[c.contestant_id]["spend_usd"]),
                model_calls=int(spend[c.contestant_id]["model_calls"]),
            )
            for c in contestants
        ],
        [
            scoring.Forecast(
                contestant_id=f.contestant_id,
                address=f.market_address,
                kind=f.kind,
                probabilities=f.probabilities_json,
                reading_id=f.reading_id,
                action=f.action,
                status=f.status,
                outcome_idx=f.outcome_idx,
                shares=f.shares,
                fill_usdc=f.fill_usdc,
            )
            for f in store.forecasts(bench.benchmark_id)
        ],
        budget_usdc=effective_budget(rules, len(markets)),
    )
    by_address = {m.market_address: m for m in markets}
    for row in scored["markets"]:
        m = by_address[row["market_address"]]
        row.update(category=m.category, resolves_at=m.resolves_at, market_url=m.market_url)
    if bench.status == "opening":
        scored["verdict"] = {"kind": "opening", "text": "The opening round is running."}
    elif bench.status == "failed":
        # The provider's own message, when there is one, follows "Reason:" and is shown
        # apart from the verdict.
        summary = (bench.error or "No reason was recorded.").split(" Reason: ")[0]
        scored["verdict"] = {"kind": "failed", "text": f"The benchmark failed. {summary}"}
    scored["limits"] = [
        "Trades fill at the price reading. Real orders move the price, so profit is "
        "optimistic for large trades on thin markets.",
        _search_note(store, rules, contestants),
        f"{len(markets)} markets is a small sample. Several benchmarks are needed before a "
        "ranking is trustworthy.",
        "Markets in one snapshot can be related, so the verdict can sound surer than it should.",
    ]
    return scored


def market_detail(store: BenchmarkStore, bench: Benchmark, market_address: str) -> Optional[dict[str, Any]]:
    """Everything said about one market of a benchmark: the price readings, and each
    contestant's answers in the order they were given. None if the market is not in it."""
    key = market_address.lower()
    row = next(
        (m for m in store.snapshot_markets(bench.snapshot_id) if m.market_address.lower() == key), None
    )
    if row is None:
        return None
    answers: dict[str, list[dict[str, Any]]] = {}
    for f in store.forecasts(bench.benchmark_id):
        if f.market_address.lower() != key:
            continue
        answers.setdefault(f.contestant_id, []).append(
            {
                "kind": f.kind,
                "at": iso_utc(f.created_at),
                "reading_id": f.reading_id,
                "probabilities": f.probabilities_json,
                "action": f.action,
                "outcome_idx": f.outcome_idx,
                "requested_usdc": f.requested_usdc,
                "status": f.status,
                "reason": f.reason,
                "shares": f.shares,
                "fill_usdc": f.fill_usdc,
                "fill_price": f.fill_price,
                "reasoning": f.reasoning,
                "run_id": f.run_id,
                "step_id": f.step_id,
            }
        )
    return {
        "market_address": row.market_address,
        "question": row.question,
        "outcomes": list(row.outcomes_json or []),
        "resolves_at": row.resolves_at,
        "market_url": row.market_url,
        "rules": row.rules,
        "winning_outcome_idx": row.winning_outcome_idx,
        "readings": [
            {
                "reading_id": r.reading_id,
                "kind": r.kind,
                "at": iso_utc(r.ts),
                "implied_probabilities": list(r.implied_probabilities_json or []),
            }
            for r in store.readings(bench.benchmark_id)
            if r.market_address.lower() == key
        ],
        "contestants": [
            {"contestant_id": c.contestant_id, "label": c.label, "answers": answers.get(c.contestant_id, [])}
            for c in store.contestants(bench.benchmark_id)
        ],
    }
