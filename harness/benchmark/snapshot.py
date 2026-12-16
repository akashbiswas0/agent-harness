import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from harness.benchmark.models import DECIDED_PROBABILITY, MAX_MARKETS, MIN_MARKETS, SnapshotMarket
from harness.benchmark.store import BenchmarkStore
from harness.config import DELPHI_CATEGORIES
from harness.delphi.client import DelphiClientProtocol, DelphiError, Market
from harness.market_selection import closes_within
from harness.settlement import market_closes_at

"""
Generating a snapshot: a fixed list of markets, chosen once by filters and saved.

No model is involved. The sidecar lists open markets, unpriced ones are retried, and the
result is stored so every contestant of a benchmark is asked about the same markets.
"""

logger = logging.getLogger(__name__)

PAGE_SIZE = 50
# Rows read per category before giving up on finding more matches.
POOL_CAP = 400
PRICE_RETRIES = 2
# A market closing sooner than this cannot be reached by an opening round that asks about
# one market after another.
MIN_LEAD = timedelta(hours=1)


class SnapshotError(Exception):
    """No snapshot could be generated (nothing matched, or the sidecar could not be read)."""


class SnapshotRequest(BaseModel):
    name: Optional[str] = None
    # Empty = every category.
    categories: list[str] = Field(default_factory=list)
    # Only markets closing within this many hours. None = no window.
    closes_within_hours: Optional[int] = Field(72, ge=1)
    count: int = Field(20, ge=MIN_MARKETS, le=MAX_MARKETS)
    choose_by: Literal["random", "closes_soon", "liquidity"] = "random"
    # Leave out markets with an outcome already priced at 0.95 or more.
    skip_decided: bool = True
    # Seed of the random draw. None = pick one and store it.
    seed: Optional[int] = None

    @model_validator(mode="after")
    def _known_categories(self) -> "SnapshotRequest":
        bad = sorted({c for c in self.categories if c not in DELPHI_CATEGORIES})
        if bad:
            raise ValueError(f"unknown categories {bad}; allowed: {sorted(DELPHI_CATEGORIES)}")
        return self


def is_priced(market: Market) -> bool:
    """A usable price for every outcome."""
    n = len(market.outcomes)
    for values in (market.spot_prices, market.implied_probabilities):
        if not values or len(values) != n or n == 0:
            return False
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
            return False
    return True


def is_decided(probabilities: Optional[list[float]]) -> bool:
    return bool(probabilities) and max(probabilities) >= DECIDED_PROBABILITY


def read_prices(client: DelphiClientProtocol, market: Market, *, retries: int = PRICE_RETRIES) -> bool:
    """Fill in a market's prices when the list call returned none. True once it is priced.
    The sidecar's price read fails now and then; this is where that is absorbed."""
    if is_priced(market):
        return True
    for _ in range(retries):
        try:
            prices = client.get_prices(market.id)
        except DelphiError as e:
            logger.info("snapshot: price retry for %s failed: %s", market.id, e)
            continue
        market.spot_prices = list(prices.spot_prices)
        market.implied_probabilities = list(prices.implied_probabilities)
        if is_priced(market):
            return True
    return False


def _fetch_pool(
    client: DelphiClientProtocol, req: SnapshotRequest, now: datetime
) -> list[Market]:
    """Every open market that passes the filters, in the API's order, per category."""
    api_sort = "liquidity" if req.choose_by == "liquidity" else "settles_at"
    earliest = now + MIN_LEAD

    def keep(m: Market) -> bool:
        if (m.status or "open").lower() != "open":
            return False
        closes_at = market_closes_at(m)
        if closes_at is None or closes_at <= earliest:
            return False
        return closes_within(m, now, req.closes_within_hours)

    by_id: dict[str, Market] = {}
    errors: list[DelphiError] = []
    for category in list(req.categories) or [None]:
        skip = 0
        while skip < POOL_CAP:
            try:
                page = client.list_markets(
                    status="open",
                    category=category,
                    verifiable=True,
                    limit=PAGE_SIZE,
                    skip=skip,
                    order_by=api_sort,
                    with_prices=True,
                )
            except DelphiError as e:
                logger.warning("snapshot: list_markets(category=%s, skip=%d) failed: %s", category, skip, e)
                errors.append(e)
                break
            for m in page:
                if keep(m):
                    by_id.setdefault(m.id.lower(), m)
            raw = getattr(page, "raw_count", len(page))
            skip += raw
            if raw < PAGE_SIZE:
                break
    if not by_id and errors:
        raise SnapshotError(f"the sidecar could not list markets: {errors[0]}")
    return list(by_id.values())


def _round_robin(groups: list[list[Market]], count: int) -> list[Market]:
    """Take one market from each group in turn, so no group fills the result."""
    out: list[Market] = []
    queues = [list(g) for g in groups if g]
    while queues and len(out) < count:
        for q in list(queues):
            if len(out) >= count:
                break
            out.append(q.pop(0))
            if not q:
                queues.remove(q)
    return out


def _close_key(m: Market) -> tuple:
    closes = market_closes_at(m)
    return (closes is None, closes.timestamp() if closes else 0.0, m.id.lower())


def choose(markets: list[Market], req: SnapshotRequest, seed: int) -> list[Market]:
    """Pick `req.count` markets from the priced pool, then put them in asking order
    (soonest close first)."""
    if req.choose_by == "closes_soon":
        picked = sorted(markets, key=_close_key)[: req.count]
    else:
        by_category: dict[str, list[Market]] = {}
        for m in markets:
            by_category.setdefault(m.category or "", []).append(m)
        groups = [by_category[c] for c in sorted(by_category)]
        if req.choose_by == "random":
            rng = random.Random(seed)
            for g in groups:
                g.sort(key=lambda m: m.id.lower())  # a stable start, whatever the API order
                rng.shuffle(g)
        # liquidity: each group is already in the API's liquidity order.
        picked = _round_robin(groups, req.count)
    return sorted(picked, key=_close_key)


def market_row(m: Market) -> dict[str, Any]:
    return {
        "market_address": m.id,
        "question": m.question,
        "category": m.category,
        "outcomes_json": list(m.outcomes),
        "resolves_at": m.resolves_at or m.settles_at,
        "rules": m.prompt_context,
        "data_sources_json": list(m.data_sources),
        "market_url": m.market_url,
        "spot_prices_json": list(m.spot_prices or []),
        "implied_probabilities_json": list(m.implied_probabilities or []),
    }


def market_from_row(
    row: SnapshotMarket,
    *,
    spot_prices: Optional[list[float]] = None,
    implied_probabilities: Optional[list[float]] = None,
) -> Market:
    """The `Market` a contestant is shown: the snapshot's fixed text with one reading's prices."""
    return Market(
        id=row.market_address,
        status="open",
        category=row.category,
        question=row.question,
        outcomes=list(row.outcomes_json or []),
        spot_prices=list(spot_prices if spot_prices is not None else row.spot_prices_json or []),
        implied_probabilities=list(
            implied_probabilities
            if implied_probabilities is not None
            else row.implied_probabilities_json or []
        ),
        resolves_at=row.resolves_at,
        market_url=row.market_url,
        prompt_context=row.rules,
        data_sources=list(row.data_sources_json or []),
        winning_outcome_idx=row.winning_outcome_idx,
    )


def generate(
    client: DelphiClientProtocol,
    store: BenchmarkStore,
    req: SnapshotRequest,
    *,
    now: Optional[datetime] = None,
) -> str:
    """Generate and save a snapshot. Returns its id. Raises SnapshotError when nothing matches."""
    now = now or datetime.now(timezone.utc)
    try:
        network = client.health().network
    except DelphiError as e:
        raise SnapshotError(f"the sidecar is not reachable: {e}") from e

    pool = _fetch_pool(client, req, now)
    matched = len(pool)
    priced = [m for m in pool if read_prices(client, m)]
    unpriced = matched - len(priced)
    decided = 0
    if req.skip_decided:
        open_question = [m for m in priced if not is_decided(m.implied_probabilities)]
        decided = len(priced) - len(open_question)
        priced = open_question
    if not priced:
        raise SnapshotError(
            f"no markets to choose from: {matched} matched the filters, {unpriced} had no "
            f"price and {decided} were already decided"
        )

    seed = req.seed if req.seed is not None else random.SystemRandom().randrange(2**31)
    chosen = choose(priced, req, seed)
    filters = req.model_dump(mode="json")
    filters["seed"] = seed
    filters["decided_skipped"] = decided
    name = (req.name or "").strip() or f"{len(chosen)} markets, {now.strftime('%b %d %H:%M')} UTC"
    return store.create_snapshot(
        name=name,
        network=network,
        filters=filters,
        requested_count=req.count,
        matched_count=matched,
        unpriced_count=unpriced,
        markets=[market_row(m) for m in chosen],
    )
