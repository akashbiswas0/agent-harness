import pytest

from harness.benchmark.scoring import (
    BASELINE_ID,
    Contestant,
    Forecast,
    MarketResult,
    Reading,
    brier,
    paired_confidence,
    score,
)

"""Scoring is a pure function: these tests build the inputs by hand and check the numbers."""


def _market(i: int, winner=None) -> MarketResult:
    return MarketResult(address=f"0x{i}", question=f"Q{i}", outcomes=["Yes", "No"], winner=winner)


def _opening(i: int, yes: float, reading_id=None) -> Reading:
    return Reading(reading_id=reading_id or i, address=f"0x{i}", probabilities=[yes, 1 - yes])


def _forecast(cid: str, i: int, yes, **kw) -> Forecast:
    probs = None if yes is None else [yes, 1 - yes]
    return Forecast(contestant_id=cid, address=f"0x{i}", probabilities=probs, reading_id=kw.pop("reading_id", i), **kw)


def _row(result: dict, cid: str) -> dict:
    return next(r for r in result["standings"] if r["contestant_id"] == cid)


def test_brier_is_zero_for_a_perfect_forecast_and_two_for_the_worst():
    assert brier([1.0, 0.0], 0) == 0.0
    assert brier([0.0, 1.0], 0) == 2.0
    assert brier([0.7, 0.3], 0) == pytest.approx(0.18)


def test_profit_counts_each_market_once_with_buys_sells_and_payouts():
    markets = [_market(1, winner=0), _market(2, winner=1), _market(3, winner=0), _market(4)]
    readings = [_opening(i, 0.5) for i in range(1, 5)]
    forecasts = [
        # Market 1: two buys of the winning side. 100 shares for 50 -> pays 100.
        _forecast("a", 1, 0.8, action="buy", status="filled", outcome_idx=0, shares=60, fill_usdc=30),
        _forecast("a", 1, 0.8, kind="recheck", action="buy", status="filled", outcome_idx=0, shares=40, fill_usdc=20),
        # Market 2: bought the losing side.
        _forecast("a", 2, 0.7, action="buy", status="filled", outcome_idx=0, shares=40, fill_usdc=20),
        # Market 3: bought, then sold everything before it resolved.
        _forecast("a", 3, 0.6, action="buy", status="filled", outcome_idx=1, shares=20, fill_usdc=10),
        _forecast("a", 3, 0.6, kind="recheck", action="sell", status="filled", outcome_idx=1, shares=20, fill_usdc=14),
        # Market 4: still open. A refused bet moves no money.
        _forecast("a", 4, 0.6, action="buy", status="filled", outcome_idx=0, shares=10, fill_usdc=5),
        _forecast("a", 4, 0.6, kind="recheck", action="buy", status="rejected", outcome_idx=0),
    ]
    result = score(markets, readings, [Contestant("a", "A", spend_usd=1.2, model_calls=7)], forecasts, budget_usdc=200)

    a = _row(result, "a")
    # (100 - 50) + (0 - 20) + (14 - 10) = 34
    assert a["profit_usdc"] == pytest.approx(34.0)
    assert a["return_pct"] == pytest.approx(17.0)
    assert (a["markets_traded"], a["won"], a["lost"], a["sold_early"], a["still_open"]) == (4, 1, 1, 1, 1)
    assert a["open_stake_usdc"] == pytest.approx(5.0)
    assert a["model_cost_usd"] == 1.2 and a["cost_per_market_usd"] == pytest.approx(0.3)
    cell = result["markets"][0]["contestants"]["a"]
    assert cell["result"] == "won" and cell["profit_usdc"] == pytest.approx(50.0) and cell["calls"] == 2
    assert result["markets_resolved"] == 3 and result["markets_total"] == 4


def test_a_position_sold_down_to_crumbs_is_sold_early_not_a_bet_won():
    # "Sell everything" sized from rounded numbers: 0.26 of a share was left when it resolved.
    forecasts = [
        _forecast("a", 1, 0.92, action="buy", status="filled", outcome_idx=0, shares=73.9545, fill_usdc=50),
        _forecast("a", 1, 0.01, kind="recheck", action="sell", status="filled", outcome_idx=0, shares=73.6918, fill_usdc=61.5),
    ]
    result = score([_market(1, winner=0)], [_opening(1, 0.68)], [Contestant("a", "A")], forecasts, budget_usdc=200)

    a = _row(result, "a")
    assert (a["won"], a["lost"], a["sold_early"]) == (0, 0, 1)
    cell = result["markets"][0]["contestants"]["a"]
    # The crumbs still pay: 61.5 from the sale + 0.2627 paid out - 50 spent.
    assert cell["result"] == "sold" and cell["profit_usdc"] == pytest.approx(11.7627)


def test_a_position_sold_before_the_result_counts_at_once():
    # The market has no result yet, but nothing is held: the profit is already made.
    forecasts = [
        _forecast("a", 1, 0.9, action="buy", status="filled", outcome_idx=0, shares=100, fill_usdc=50),
        _forecast("a", 1, 0.9, kind="recheck", action="sell", status="filled", outcome_idx=0, shares=100, fill_usdc=87.87),
        # A second market it still holds, so one stake stays open.
        _forecast("a", 2, 0.7, action="buy", status="filled", outcome_idx=0, shares=40, fill_usdc=20),
    ]
    result = score(
        [_market(1), _market(2)], [_opening(1, 0.5), _opening(2, 0.5)], [Contestant("a", "A")], forecasts,
        budget_usdc=200,
    )

    a = _row(result, "a")
    assert a["profit_usdc"] == pytest.approx(37.87)
    assert (a["sold_early"], a["still_open"]) == (1, 1) and a["open_stake_usdc"] == pytest.approx(20.0)
    cell = result["markets"][0]["contestants"]["a"]
    assert cell["result"] == "sold" and cell["profit_usdc"] == pytest.approx(37.87)


def test_every_resolved_market_is_scored_and_a_missing_forecast_gets_the_market_price():
    markets = [_market(1, winner=0), _market(2, winner=0)]
    readings = [_opening(1, 0.6), _opening(2, 0.6)]
    forecasts = [
        _forecast("a", 1, 0.9),
        _forecast("a", 2, None, status="failed"),  # no usable answer about market 2
    ]
    result = score(markets, readings, [Contestant("a", "A")], forecasts, budget_usdc=100)
    a, market = _row(result, "a"), _row(result, BASELINE_ID)

    market_brier = brier([0.6, 0.4], 0)
    assert market["forecast_accuracy"] == pytest.approx(market_brier)
    assert a["forecast_accuracy"] == pytest.approx((brier([0.9, 0.1], 0) + market_brier) / 2)
    assert a["forecasts_missing"] == 1
    assert (a["closer_than_market"], a["compared_with_market"]) == (1, 1)
    assert market["baseline"] and market["profit_usdc"] == 0.0


def test_opening_accuracy_shows_whether_reacting_helped():
    markets = [_market(1, winner=0)]
    readings = [
        _opening(1, 0.5, reading_id=1),
        Reading(reading_id=2, address="0x1", probabilities=[0.7, 0.3], kind="recheck"),
    ]
    forecasts = [
        _forecast("a", 1, 0.4, reading_id=1),                      # wrong side at the start
        _forecast("a", 1, 0.9, kind="recheck", reading_id=2),      # corrected after the move
        _forecast("b", 1, 0.6, reading_id=1),
        _forecast("b", 1, None, kind="recheck", status="failed", reading_id=2),  # keeps its last forecast
    ]
    result = score(markets, readings, [Contestant("a", "A"), Contestant("b", "B")], forecasts, budget_usdc=100)

    a, b, market = _row(result, "a"), _row(result, "b"), _row(result, BASELINE_ID)
    assert a["opening_accuracy"] == pytest.approx(brier([0.4, 0.6], 0))
    assert a["forecast_accuracy"] == pytest.approx(brier([0.9, 0.1], 0))
    assert b["forecast_accuracy"] == b["opening_accuracy"] == pytest.approx(brier([0.6, 0.4], 0))
    # The market row uses the opening price, then the latest reading.
    assert market["opening_accuracy"] == pytest.approx(0.5)
    assert market["forecast_accuracy"] == pytest.approx(brier([0.7, 0.3], 0))
    assert result["markets"][0]["rechecks"] == 1
    assert result["standings"][0]["contestant_id"] == "a"  # best forecast accuracy first


def test_verdict_waits_until_enough_markets_have_resolved():
    markets = [_market(i, winner=0 if i <= 6 else None) for i in range(1, 21)]
    readings = [_opening(i, 0.5) for i in range(1, 21)]
    forecasts = [_forecast("a", i, 0.9) for i in range(1, 21)] + [_forecast("b", i, 0.2) for i in range(1, 21)]
    contestants = [Contestant("a", "A"), Contestant("b", "B")]

    waiting = score(markets, readings, contestants, forecasts, budget_usdc=100)["verdict"]
    assert waiting["kind"] == "waiting"
    assert waiting["text"].startswith("Waiting: 6 of 20 markets have resolved.")
    assert "at least 10" in waiting["text"]

    none_yet = score([_market(1)], [_opening(1, 0.5)], contestants, [], budget_usdc=100)["verdict"]
    assert none_yet["kind"] == "waiting" and "none of the 1 markets" in none_yet["text"]


def test_verdict_names_a_leader_only_when_the_gap_holds_up():
    markets = [_market(i, winner=0) for i in range(1, 16)]
    readings = [_opening(i, 0.5) for i in range(1, 16)]
    contestants = [Contestant("a", "Model A"), Contestant("b", "Model B")]

    clear = [_forecast("a", i, 0.85) for i in range(1, 16)] + [_forecast("b", i, 0.35) for i in range(1, 16)]
    verdict = score(markets, readings, contestants, clear, budget_usdc=100)["verdict"]
    assert verdict["kind"] == "ahead" and verdict["leader"] == "a"
    assert verdict["text"].startswith("Model A is ahead of Model B on forecast accuracy on 15 markets")

    # B is better on eight markets and worse on seven by the same margin: nothing to call.
    mixed = [_forecast("a", i, 0.6) for i in range(1, 16)]
    mixed += [_forecast("b", i, 0.7 if i <= 8 else 0.5) for i in range(1, 16)]
    verdict = score(markets, readings, contestants, mixed, budget_usdc=100)["verdict"]
    assert verdict["kind"] == "too_close" and "Too close to call on 15 markets" in verdict["text"]


def test_the_verdict_says_when_the_market_price_beat_every_contestant():
    markets = [_market(i, winner=0) for i in range(1, 13)]
    readings = [_opening(i, 0.9) for i in range(1, 13)]  # the price was nearly right
    forecasts = [_forecast("a", i, 0.7) for i in range(1, 13)] + [_forecast("b", i, 0.3) for i in range(1, 13)]
    result = score(markets, readings, [Contestant("a", "A"), Contestant("b", "B")], forecasts, budget_usdc=100)
    assert result["standings"][0]["contestant_id"] == BASELINE_ID
    verdict = result["verdict"]
    assert verdict["kind"] == "ahead" and verdict["leader"] == "a"
    assert verdict["text"].startswith("A is ahead of B")
    assert verdict["text"].endswith("The market price was more accurate than every contestant.")

    # One contestant that the price beats: the price is named as the one ahead.
    solo = score(markets, readings, [Contestant("a", "A")], forecasts[:12], budget_usdc=100)["verdict"]
    assert solo["text"].startswith("Market price is ahead of A") and solo["leader"] == BASELINE_ID


def test_the_same_forecasts_twice_are_too_close_to_call():
    markets = [_market(i, winner=i % 2) for i in range(1, 13)]
    readings = [_opening(i, 0.5) for i in range(1, 13)]
    forecasts = [_forecast(cid, i, 0.7) for cid in ("a", "b") for i in range(1, 13)]
    verdict = score(markets, readings, [Contestant("a", "A"), Contestant("b", "A (2)")], forecasts, budget_usdc=100)["verdict"]
    assert verdict["kind"] == "too_close"


def test_one_contestant_is_compared_with_the_market_price():
    markets = [_market(i, winner=0) for i in range(1, 13)]
    readings = [_opening(i, 0.5) for i in range(1, 13)]
    forecasts = [_forecast("a", i, 0.9) for i in range(1, 13)]
    result = score(markets, readings, [Contestant("a", "Solo")], forecasts, budget_usdc=100)
    assert [r["contestant_id"] for r in result["standings"]] == ["a", BASELINE_ID]
    assert result["verdict"]["kind"] == "ahead"
    assert "Solo is ahead of Market price" in result["verdict"]["text"]


def test_a_small_snapshot_needs_all_of_its_markets_not_ten():
    markets = [_market(i, winner=0) for i in range(1, 6)]
    readings = [_opening(i, 0.5) for i in range(1, 6)]
    forecasts = [_forecast("a", i, 0.9) for i in range(1, 6)]
    verdict = score(markets, readings, [Contestant("a", "A")], forecasts, budget_usdc=100)["verdict"]
    assert verdict["kind"] != "waiting"


def test_paired_confidence_is_repeatable_and_bounded():
    steady = [0.2] * 12
    assert paired_confidence(steady) == 1.0
    noisy = [0.3, -0.3, 0.2, -0.25, 0.1, -0.05]
    assert paired_confidence(noisy) == paired_confidence(noisy)  # seeded
    assert 0.0 <= paired_confidence(noisy) < 0.95
    assert paired_confidence([]) == 0.0 and paired_confidence([0.0, 0.0]) == 0.5
