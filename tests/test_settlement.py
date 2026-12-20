"""Chain-driven settlement — fully offline.

Covers the two halves separately: the pure scheduling rule (when to next ask the chain
about a market) and the pass itself (what it writes, what it skips, what it survives).
"""

from datetime import datetime, timedelta, timezone

import pytest

from harness import settlement
from harness.config import load_config
from harness.delphi.client import DelphiError
from harness.delphi.mock import MockDelphiClient
from harness.store.db import make_engine
from harness.metrics import reconstruct_portfolio_state
from harness.store.repository import Repository
from tests.test_config import EXAMPLE

MARKET = "0x1111111111111111111111111111111111111111"
OTHER = "0x2222222222222222222222222222222222222222"
NOW = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)


def _cfg():
    cfg = load_config(EXAMPLE)
    cfg.model.model_identifier = "test/model"
    return cfg


def _seed_trade(repo, cfg, *, market=MARKET, outcome_idx=0, shares=10.0, fill_usdc=4.0):
    run_id = repo.start_run(cfg, "test/model")
    repo.write_step(
        run_id,
        step_idx=0,
        action_type="buy",
        trade={
            "market_address": market,
            "outcome_idx": outcome_idx,
            "side": "buy",
            "shares": shares,
            "fill_usdc": fill_usdc,
            "mode": "live",
            "simulated": False,
            "status": "filled",
        },
    )
    return run_id


def _resolve(client, market, winning_idx):
    client._markets[market].winning_outcome_idx = winning_idx
    client._markets[market].status = "resolved"


def _seed_exit(repo, cfg, *, shares, proceeds, cost):
    """A filled sell booked the way runner.py books an exit: settled at once, payout = cost basis."""
    run_id = repo.start_run(cfg, "test/model")
    repo.write_step(
        run_id,
        step_idx=0,
        action_type="sell",
        trade={
            "market_address": MARKET, "outcome_idx": 0, "side": "sell", "shares": shares,
            "fill_usdc": proceeds, "mode": "live", "simulated": False, "status": "filled",
            "market_settled": True, "winning_outcome_idx": None, "won": proceeds >= cost,
            "payout_usdc": cost,
        },
    )


@pytest.mark.parametrize(
    ("sold", "proceeds", "cost", "realized"),
    [
        (10.0, 5.0, 4.0, 1.0),  # fully exited: only the sell's gain is realized
        (5.0, 2.5, 2.0, 3.5),   # half exited: 0.5 from the sell, 5 - 2 on the 5 shares redeemed
    ],
)
def test_shares_already_sold_are_not_paid_out_again(sold, proceeds, cost, realized):
    cfg, repo, client = _cfg(), Repository(make_engine(":memory:")), MockDelphiClient()
    _seed_trade(repo, cfg, outcome_idx=0, shares=10.0, fill_usdc=4.0)
    _seed_exit(repo, cfg, shares=sold, proceeds=proceeds, cost=cost)
    _resolve(client, MARKET, 0)

    settlement.run_pass(repo, client, now=NOW)

    trades = [t.model_dump() for t in repo.get_agent_trades(cfg.agent.name)]
    _cash, got, _open = reconstruct_portfolio_state(trades, 100.0)
    assert got == pytest.approx(realized)


# ----------------------------------------------------------------- scheduling #
def test_first_check_waits_twelve_hours_past_close():
    closes = NOW + timedelta(hours=3)  # market hasn't closed yet
    assert settlement.next_check_after_miss(closes, NOW) == closes + timedelta(hours=12)


def test_retries_every_four_hours_once_the_grace_window_has_passed():
    closes = NOW - timedelta(days=2)  # long closed, still unresolved
    assert settlement.next_check_after_miss(closes, NOW) == NOW + timedelta(hours=4)


def test_unknown_close_time_falls_back_to_the_retry_cadence():
    assert settlement.next_check_after_miss(None, NOW) == NOW + timedelta(hours=4)


def test_unreadable_market_backs_off_to_daily():
    assert settlement.next_check_after_error(NOW, 1) == NOW + timedelta(hours=4)
    assert settlement.next_check_after_error(NOW, 6) == NOW + timedelta(hours=24)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-09-11T23:45:00Z", datetime(2026, 9, 11, 23, 45, tzinfo=timezone.utc)),
        ("2026-09-11T23:45:00+00:00", datetime(2026, 9, 11, 23, 45, tzinfo=timezone.utc)),
        (1_757_634_300, datetime(2025, 9, 11, 23, 45, tzinfo=timezone.utc)),
        (1_757_634_300_000, datetime(2025, 9, 11, 23, 45, tzinfo=timezone.utc)),
        ("not a date", None),
        (None, None),
    ],
)
def test_market_timestamps_parse_across_sdk_formats(raw, expected):
    assert settlement.parse_market_time(raw) == expected


# ---------------------------------------------------------------- the pass #
def test_resolved_market_settles_every_trade_on_it():
    cfg, repo, client = _cfg(), Repository(make_engine(":memory:")), MockDelphiClient()
    _seed_trade(repo, cfg, outcome_idx=0, shares=10.0)
    _seed_trade(repo, cfg, outcome_idx=1, shares=4.0)
    _resolve(client, MARKET, 0)

    result = settlement.run_pass(repo, client, now=NOW)
    assert (result.settled_markets, result.settled_trades) == (1, 2)

    trades = repo.get_agent_trades(cfg.agent.name, settled=True)
    assert {t.outcome_idx: (t.won, t.payout_usdc) for t in trades} == {
        0: (True, 10.0),   # 10 winning shares ≈ 1 USDC each
        1: (False, 0.0),
    }
    # idempotent: a second pass has nothing left to do
    assert settlement.run_pass(repo, client, now=NOW).settled_trades == 0


def test_unresolved_market_stays_pending_and_is_rescheduled():
    cfg, repo, client = _cfg(), Repository(make_engine(":memory:")), MockDelphiClient()
    _seed_trade(repo, cfg)
    client._markets[MARKET].resolves_at = "2026-09-15T18:00:00Z"

    result = settlement.run_pass(repo, client, now=NOW)
    assert (result.pending_markets, result.settled_trades) == (1, 0)

    check = repo.get_settlement_checks([MARKET])[MARKET]
    # closes 18:00, so the first real look is 12h later — not on the next tick.
    assert settlement.as_utc(check.next_check_at) == datetime(
        2026, 9, 16, 6, 0, tzinfo=timezone.utc
    )


def test_pass_skips_markets_that_are_not_due_yet():
    cfg, repo, client = _cfg(), Repository(make_engine(":memory:")), MockDelphiClient()
    _seed_trade(repo, cfg)
    repo.record_settlement_check(MARKET, next_check_at=NOW + timedelta(hours=4), now=NOW)
    _resolve(client, MARKET, 0)  # resolved, but we're not due to look yet

    result = settlement.run_pass(repo, client, now=NOW)
    assert (result.not_due, result.checked, result.settled_trades) == (1, 0, 0)

    # ...and the manual trigger ignores the schedule.
    forced = settlement.run_pass(repo, client, now=NOW, force=True)
    assert forced.settled_trades == 1


def test_due_market_is_checked_when_its_time_arrives():
    cfg, repo, client = _cfg(), Repository(make_engine(":memory:")), MockDelphiClient()
    _seed_trade(repo, cfg)
    repo.record_settlement_check(MARKET, next_check_at=NOW - timedelta(minutes=1), now=NOW)
    _resolve(client, MARKET, 0)

    assert settlement.run_pass(repo, client, now=NOW).settled_trades == 1


def test_unreadable_market_is_recorded_not_raised():
    """A market dropped from the current factory 404s forever — it must not stall the
    pass or the markets behind it."""
    cfg, repo, client = _cfg(), Repository(make_engine(":memory:")), MockDelphiClient()
    _seed_trade(repo, cfg, market=MARKET)
    _seed_trade(repo, cfg, market=OTHER)
    _resolve(client, OTHER, 1)
    real_get_market = client.get_market

    def flaky(market_id, *, with_prices=True):
        if market_id == MARKET:
            raise DelphiError("NOT_FOUND", "market not found", status=404)
        return real_get_market(market_id, with_prices=with_prices)

    client.get_market = flaky

    result = settlement.run_pass(repo, client, now=NOW)
    assert result.errors == 1
    assert result.settled_trades == 1  # the healthy market still settled

    check = repo.get_settlement_checks([MARKET])[MARKET]
    assert check.consecutive_errors == 1
    assert "NOT_FOUND" in (check.last_error or "")


def test_pass_can_be_scoped_to_one_run():
    cfg, repo, client = _cfg(), Repository(make_engine(":memory:")), MockDelphiClient()
    first = _seed_trade(repo, cfg, market=MARKET)
    _seed_trade(repo, cfg, market=OTHER)
    _resolve(client, MARKET, 0)
    _resolve(client, OTHER, 0)

    result = settlement.run_pass(repo, client, now=NOW, run_id=first)
    assert result.settled_trades == 1
    assert len(repo.get_unsettled_trades()) == 1


def test_rejected_trades_are_never_settled():
    cfg, repo = _cfg(), Repository(make_engine(":memory:"))
    run_id = repo.start_run(cfg, "test/model")
    repo.write_step(
        run_id,
        step_idx=0,
        action_type="buy",
        trade={
            "market_address": MARKET,
            "outcome_idx": 0,
            "side": "buy",
            "shares": 0.0,
            "fill_usdc": 0.0,
            "mode": "live",
            "simulated": False,
            "status": "rejected",
        },
    )
    assert repo.get_unsettled_trades() == []
