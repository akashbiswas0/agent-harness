import random
from dataclasses import dataclass, field
from typing import Any, Optional

"""
Scoring a benchmark: a pure function of the snapshot's results, the price record, and
each contestant's forecasts and fills. No database, no chain, no model.

Per market, not per trade: a contestant gets one result for each resolved market, however
many times it traded it. Every resolved market counts for every contestant; a market it
gave no usable forecast for is scored at the market's own price.
"""

BASELINE_ID = "market"
BASELINE_LABEL = "Market price"
# A winning share pays 1 USDC; the accounting approximation used throughout the harness.
WINNING_SHARE_USDC = 1.0
# Fewer resolved markets than this and the verdict only says how many it is waiting for.
MIN_RESOLVED_FOR_VERDICT = 10
# The smallest buy is 1 USDC, so a real position is always more than one share. Less than
# that is what a sale sized from rounded numbers left behind, not a bet still held.
LEFTOVER_SHARES = 1.0
_BOOTSTRAP_ROUNDS = 2000
_CONFIDENT = 0.95


@dataclass
class MarketResult:
    address: str
    question: Optional[str]
    outcomes: list[str]
    winner: Optional[int] = None  # None until the market resolves


@dataclass
class Reading:
    reading_id: int
    address: str
    probabilities: list[float]
    kind: str = "opening"  # opening | recheck


@dataclass
class Forecast:
    """One contestant's answer about one market. Rows must be given in the order made."""

    contestant_id: str
    address: str
    kind: str = "opening"
    probabilities: Optional[list[float]] = None
    reading_id: Optional[int] = None
    action: str = "hold"
    status: str = "hold"
    outcome_idx: Optional[int] = None
    shares: float = 0.0
    fill_usdc: float = 0.0


@dataclass
class Contestant:
    contestant_id: str
    label: str
    model_identifier: str = ""
    archetype: str = ""
    status: str = "ok"
    note: Optional[str] = None
    spend_usd: float = 0.0
    model_calls: int = 0


@dataclass
class _Book:
    """A contestant's money in one market."""

    bought: float = 0.0
    sold: float = 0.0
    shares: dict[int, float] = field(default_factory=dict)
    buys: int = 0
    sells: int = 0


def brier(probabilities: list[float], winner: int) -> float:
    """Sum over outcomes of (probability - result)^2. 0 is perfect; lower is better."""
    return sum((p - (1.0 if i == winner else 0.0)) ** 2 for i, p in enumerate(probabilities))


def _normalised(probabilities: Optional[list[float]], n: int) -> Optional[list[float]]:
    if not probabilities or len(probabilities) != n:
        return None
    total = sum(probabilities)
    return [p / total for p in probabilities] if total > 0 else None


def _key(address: str) -> str:
    return address.lower()


def paired_confidence(differences: list[float], *, seed: int = 0) -> float:
    """How often a resample of the per-market differences keeps the sign of their mean
    (a paired bootstrap). Near 1: the gap holds up; near 0.5: chance could explain it."""
    n = len(differences)
    if n == 0:
        return 0.0
    observed = sum(differences) / n
    if observed == 0:
        return 0.5
    rng = random.Random(seed)
    same = 0
    for _ in range(_BOOTSTRAP_ROUNDS):
        mean = sum(differences[rng.randrange(n)] for _ in range(n)) / n
        if (mean > 0) == (observed > 0) and mean != 0:
            same += 1
    return same / _BOOTSTRAP_ROUNDS


def score(
    markets: list[MarketResult],
    readings: list[Reading],
    contestants: list[Contestant],
    forecasts: list[Forecast],
    *,
    budget_usdc: float,
    min_resolved: int = MIN_RESOLVED_FOR_VERDICT,
) -> dict[str, Any]:
    """Standings, the market-by-market table and the verdict line."""
    n_outcomes = {_key(m.address): len(m.outcomes) for m in markets}
    by_reading = {r.reading_id: r for r in readings}
    opening_price: dict[str, list[float]] = {}
    latest_price: dict[str, list[float]] = {}
    for r in readings:  # in reading order
        probs = _normalised(r.probabilities, n_outcomes.get(_key(r.address), 0))
        if probs is None:
            continue
        opening_price.setdefault(_key(r.address), probs)
        latest_price[_key(r.address)] = probs

    # Per contestant and market: forecasts in order, and the money.
    asked: dict[str, dict[str, list[Forecast]]] = {c.contestant_id: {} for c in contestants}
    books: dict[str, dict[str, _Book]] = {c.contestant_id: {} for c in contestants}
    for f in forecasts:
        if f.contestant_id not in asked:
            continue
        key = _key(f.address)
        asked[f.contestant_id].setdefault(key, []).append(f)
        if f.status != "filled" or f.outcome_idx is None:
            continue
        book = books[f.contestant_id].setdefault(key, _Book())
        if f.action == "buy":
            book.bought += f.fill_usdc
            book.buys += 1
            book.shares[f.outcome_idx] = book.shares.get(f.outcome_idx, 0.0) + f.shares
        elif f.action == "sell":
            book.sold += f.fill_usdc
            book.sells += 1
            book.shares[f.outcome_idx] = max(0.0, book.shares.get(f.outcome_idx, 0.0) - f.shares)

    def forecast_for(cid: str, key: str, *, opening_only: bool) -> tuple[Optional[list[float]], Optional[list[float]]]:
        """(the contestant's probabilities, the market's probabilities it was shown then),
        from its last usable answer, or its opening answer only."""
        rows = asked[cid].get(key, [])
        if opening_only:
            rows = [f for f in rows if f.kind == "opening"]
        for f in reversed(rows):
            probs = _normalised(f.probabilities, n_outcomes.get(key, 0))
            if probs is not None:
                shown = by_reading.get(f.reading_id) if f.reading_id is not None else None
                shown_probs = (
                    _normalised(shown.probabilities, n_outcomes.get(key, 0)) if shown else None
                )
                return probs, shown_probs
        return None, None

    resolved = [m for m in markets if m.winner is not None and _key(m.address) in opening_price]
    scored_keys = [_key(m.address) for m in resolved]
    winners = {_key(m.address): m.winner for m in resolved}

    # The baseline: a contestant whose forecast is always the price, and who never bets.
    market_final = {k: brier(latest_price[k], winners[k]) for k in scored_keys}  # type: ignore[arg-type]
    market_opening = {k: brier(opening_price[k], winners[k]) for k in scored_keys}  # type: ignore[arg-type]

    standings: list[dict[str, Any]] = []
    per_market_final: dict[str, dict[str, float]] = {BASELINE_ID: market_final}
    cells: dict[str, dict[str, dict[str, Any]]] = {}

    for c in contestants:
        cid = c.contestant_id
        final_scores: dict[str, float] = {}
        opening_scores: dict[str, float] = {}
        closer = compared = missing = 0
        for k in scored_keys:
            w = winners[k]
            probs, shown = forecast_for(cid, k, opening_only=False)
            if probs is None:
                missing += 1
                final_scores[k] = market_final[k]  # no forecast: scored at the market price
            else:
                final_scores[k] = brier(probs, w)  # type: ignore[arg-type]
                reference = shown or latest_price[k]
                compared += 1
                if final_scores[k] < brier(reference, w):  # type: ignore[arg-type]
                    closer += 1
            first, _ = forecast_for(cid, k, opening_only=True)
            opening_scores[k] = brier(first, w) if first is not None else market_opening[k]  # type: ignore[arg-type]
        per_market_final[cid] = final_scores

        profit = at_stake = 0.0
        traded = won = lost = sold_early = still_open = 0
        cells[cid] = {}
        for m in markets:
            k = _key(m.address)
            book = books[cid].get(k)
            probs, _ = forecast_for(cid, k, opening_only=False)
            first, _ = forecast_for(cid, k, opening_only=True)
            cell: dict[str, Any] = {
                "probabilities": probs,
                "opening_probabilities": first,
                "calls": len(asked[cid].get(k, [])),
                "bought_usdc": 0.0,
                "sold_usdc": 0.0,
                "shares": {},
                "profit_usdc": None,
                "result": None,
            }
            if book is not None and (book.buys or book.sells):
                traded += 1
                held = {i: s for i, s in book.shares.items() if s > 1e-9}
                cell.update(
                    bought_usdc=round(book.bought, 6),
                    sold_usdc=round(book.sold, 6),
                    shares={str(i): round(s, 6) for i, s in held.items()},
                )
                # Sold out: the money is made or lost already, whatever the market does next.
                sold_out = sum(held.values()) < LEFTOVER_SHARES
                if m.winner is not None or sold_out:
                    payout = held.get(m.winner, 0.0) * WINNING_SHARE_USDC if m.winner is not None else 0.0
                    market_profit = book.sold + payout - book.bought
                    profit += market_profit
                    cell["profit_usdc"] = round(market_profit, 6)
                    if sold_out:
                        sold_early += 1
                        cell["result"] = "sold"
                    elif payout > 0:
                        won += 1
                        cell["result"] = "won"
                    else:
                        lost += 1
                        cell["result"] = "lost"
                else:
                    still_open += 1
                    at_stake += max(0.0, book.bought - book.sold)
                    cell["result"] = "open"
            cells[cid][m.address] = cell

        n = len(scored_keys)
        standings.append(
            {
                "contestant_id": cid,
                "label": c.label,
                "model_identifier": c.model_identifier,
                "archetype": c.archetype,
                "status": c.status,
                "note": c.note,
                "baseline": False,
                "profit_usdc": round(profit, 4),
                "return_pct": round(100.0 * profit / budget_usdc, 3) if budget_usdc > 0 else None,
                "open_stake_usdc": round(at_stake, 4),
                "forecast_accuracy": round(sum(final_scores.values()) / n, 4) if n else None,
                "opening_accuracy": round(sum(opening_scores.values()) / n, 4) if n else None,
                "closer_than_market": closer,
                "compared_with_market": compared,
                "forecasts_missing": missing,
                "markets_traded": traded,
                "won": won,
                "lost": lost,
                "sold_early": sold_early,
                "still_open": still_open,
                "model_cost_usd": round(c.spend_usd, 4),
                "model_calls": c.model_calls,
                "cost_per_market_usd": round(c.spend_usd / len(markets), 4) if markets else None,
            }
        )

    n = len(scored_keys)
    standings.append(
        {
            "contestant_id": BASELINE_ID,
            "label": BASELINE_LABEL,
            "model_identifier": "",
            "archetype": "",
            "status": "ok",
            "note": "Its forecast is always the latest price reading, and it never bets.",
            "baseline": True,
            "profit_usdc": 0.0,
            "return_pct": 0.0,
            "open_stake_usdc": 0.0,
            "forecast_accuracy": round(sum(market_final.values()) / n, 4) if n else None,
            "opening_accuracy": round(sum(market_opening.values()) / n, 4) if n else None,
            "closer_than_market": None,
            "compared_with_market": None,
            "forecasts_missing": 0,
            "markets_traded": 0,
            "won": 0,
            "lost": 0,
            "sold_early": 0,
            "still_open": 0,
            "model_cost_usd": 0.0,
            "model_calls": 0,
            "cost_per_market_usd": 0.0,
        }
    )
    # Best forecast accuracy first; before any market resolves, the setup order.
    if n:
        standings.sort(key=lambda row: (row["forecast_accuracy"], row["baseline"]))

    market_rows = [
        {
            "market_address": m.address,
            "question": m.question,
            "outcomes": m.outcomes,
            "winning_outcome_idx": m.winner,
            "opening_probabilities": opening_price.get(_key(m.address)),
            "latest_probabilities": latest_price.get(_key(m.address)),
            "rechecks": sum(
                1 for r in readings if r.kind == "recheck" and _key(r.address) == _key(m.address)
            ),
            "contestants": {cid: cells[cid].get(m.address) for cid in cells},
        }
        for m in markets
    ]

    return {
        "markets_total": len(markets),
        "markets_resolved": n,
        "verdict": _verdict(standings, per_market_final, scored_keys, len(markets), min_resolved),
        "standings": standings,
        "markets": market_rows,
    }


def _verdict(
    standings: list[dict[str, Any]],
    per_market: dict[str, dict[str, float]],
    scored_keys: list[str],
    total: int,
    min_resolved: int,
) -> dict[str, Any]:
    """One plain sentence: waiting, too close to call, or who is ahead."""
    n = len(scored_keys)
    needed = min(min_resolved, total)
    if n == 0:
        return {"kind": "waiting", "text": f"Waiting: none of the {total} markets has resolved yet."}
    if n < needed:
        return {
            "kind": "waiting",
            "text": f"Waiting: {n} of {total} markets have resolved. Results are provisional "
            f"until at least {needed} have.",
        }
    # The verdict is about the contestants: the best two of them. With one contestant the
    # comparison is against the market price, whichever of the two is ahead.
    entrants = [row for row in standings if not row["baseline"]]
    baseline = next(row for row in standings if row["baseline"])
    if len(entrants) > 1:
        leader, runner_up = entrants[0], entrants[1]
    else:
        leader, runner_up = sorted(
            [entrants[0], baseline], key=lambda row: (row["forecast_accuracy"], row["baseline"])
        )
    differences = [
        per_market[runner_up["contestant_id"]][k] - per_market[leader["contestant_id"]][k]
        for k in scored_keys
    ]
    confidence = paired_confidence(differences)
    a, b = leader["label"], runner_up["label"]
    # Being ahead of another model says nothing about being better than the price.
    market_note = ""
    if len(entrants) > 1 and baseline["forecast_accuracy"] < entrants[0]["forecast_accuracy"]:
        market_note = " The market price was more accurate than every contestant."
    if not differences or sum(differences) == 0 or confidence < _CONFIDENT:
        return {
            "kind": "too_close",
            "confidence": round(confidence, 3),
            "leader": leader["contestant_id"],
            "text": f"Too close to call on {n} markets: the gap between {a} and {b} is "
            f"within what chance produces.{market_note}",
        }
    return {
        "kind": "ahead",
        "confidence": round(confidence, 3),
        "leader": leader["contestant_id"],
        "text": f"{a} is ahead of {b} on forecast accuracy on {n} markets, and the gap is "
        f"larger than chance usually produces.{market_note}",
    }
