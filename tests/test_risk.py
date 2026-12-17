"""Risk gate tests."""

import pytest
from pydantic import ValidationError

from harness import risk
from harness.config import RiskCfg, load_config
from harness.llm.base import Decision
from tests.test_config import EXAMPLE


def _cfg():
    return load_config(EXAMPLE)  # max_trade=5, max_pos=20, max_buys=3, max_sells=-1, slippage=2


def _buy(size):
    return Decision(action="buy", market_address="0x1", outcome_idx=0, size_usdc=size)


def test_caps_to_max_trade():
    rr = risk.enforce(_buy(50), _cfg(), available_usdc=1000, current_position_usdc=0, buys_done=0)
    assert rr.approved and rr.size_usdc == 5.0
    assert rr.slippage_pct == 2.0


def test_caps_to_available_budget():
    rr = risk.enforce(_buy(5), _cfg(), available_usdc=3.0, current_position_usdc=0, buys_done=0)
    assert rr.approved and rr.size_usdc == 3.0


def test_caps_to_position_room():
    rr = risk.enforce(_buy(5), _cfg(), available_usdc=1000, current_position_usdc=18.0, buys_done=0)
    assert rr.approved and rr.size_usdc == 2.0  # 20 - 18 room


def test_rejects_when_position_full():
    rr = risk.enforce(_buy(5), _cfg(), available_usdc=1000, current_position_usdc=20.0, buys_done=0)
    assert not rr.approved and rr.code == "position_full"
    assert "max_position_per_market_usdc" in (rr.reason or "")


def test_empty_budget_is_distinct_from_a_full_market():
    rr = risk.enforce(_buy(5), _cfg(), available_usdc=0.0, current_position_usdc=0.0, buys_done=0)
    assert not rr.approved and rr.code == "insufficient_funds"


def test_dust_request_is_rejected_below_the_minimum():
    rr = risk.enforce(
        _buy(0.001), _cfg(), available_usdc=1000, current_position_usdc=0.0, buys_done=0
    )
    assert not rr.approved and rr.code == "below_minimum"


def test_rejects_at_max_buys():
    rr = risk.enforce(_buy(5), _cfg(), available_usdc=1000, current_position_usdc=0, buys_done=3)
    assert not rr.approved and "max_buys" in (rr.reason or "")


def test_unlimited_max_buys_never_caps_on_count():
    cfg = _cfg()
    cfg.risk.max_buys = -1  # unlimited
    rr = risk.enforce(_buy(5), cfg, available_usdc=1000, current_position_usdc=0, buys_done=999)
    assert rr.approved and rr.size_usdc == 5.0


def test_max_open_markets_blocks_only_a_new_market():
    cfg = _cfg()
    cfg.risk.max_open_markets = 2

    blocked = risk.enforce(
        _buy(5),
        cfg,
        available_usdc=1000,
        current_position_usdc=0,
        buys_done=0,
        current_open_markets=2,
        target_market_is_open=False,
    )
    assert not blocked.approved
    assert blocked.code == "max_open_markets"

    # Capacity limits breadth, not depth: adding to either existing market remains
    # legal and is still bounded by max_position_per_market_usdc.
    existing = risk.enforce(
        _buy(5),
        cfg,
        available_usdc=1000,
        current_position_usdc=10,
        buys_done=0,
        current_open_markets=2,
        target_market_is_open=True,
    )
    assert existing.approved and existing.size_usdc == 5.0


def test_unlimited_open_markets_preserves_existing_behavior():
    cfg = _cfg()
    cfg.risk.max_open_markets = -1
    rr = risk.enforce(
        _buy(5),
        cfg,
        available_usdc=1000,
        current_position_usdc=0,
        buys_done=0,
        current_open_markets=999,
        target_market_is_open=False,
    )
    assert rr.approved


def test_rejects_zero_budget():
    rr = risk.enforce(_buy(5), _cfg(), available_usdc=0.0, current_position_usdc=0, buys_done=0)
    assert not rr.approved


def _sell(size):
    return Decision(action="sell", market_address="0x1", outcome_idx=0, size_usdc=size)


def test_sell_caps_to_position_mark():
    rr = risk.enforce_sell(
        _sell(50), _cfg(), held_shares=10.0, position_mark_usdc=4.0, sells_done=0
    )
    assert rr.approved and rr.size_usdc == 4.0  # mark, not max_trade (5)


def test_sell_that_would_leave_crumbs_sells_the_whole_position():
    # The model meant "everything" and worked the value out from rounded numbers.
    rr = risk.enforce_sell(
        _sell(3.8), _cfg(), held_shares=10.0, position_mark_usdc=4.0, sells_done=0
    )
    assert rr.approved and rr.size_usdc == 4.0


def test_sell_that_leaves_a_real_position_stays_partial():
    rr = risk.enforce_sell(
        _sell(2), _cfg(), held_shares=10.0, position_mark_usdc=4.0, sells_done=0
    )
    assert rr.approved and rr.size_usdc == 2.0


def test_sell_never_goes_over_the_trade_cap_to_clear_crumbs():
    rr = risk.enforce_sell(
        _sell(5), _cfg(), held_shares=10.0, position_mark_usdc=5.5, sells_done=0
    )
    assert rr.approved and rr.size_usdc == 5.0  # max_trade is 5; 0.5 stays


def test_sell_rejects_with_no_position():
    rr = risk.enforce_sell(
        _sell(5), _cfg(), held_shares=0.0, position_mark_usdc=0.0, sells_done=0
    )
    assert not rr.approved and "position" in (rr.reason or "")


def test_sell_unlimited_by_default_ignores_buy_count():
    # Default max_sells=-1: many prior buys must not block a sell.
    rr = risk.enforce_sell(
        _sell(5), _cfg(), held_shares=10.0, position_mark_usdc=4.0, sells_done=99
    )
    assert rr.approved and rr.size_usdc == 4.0


def test_sell_respects_max_sells():
    cfg = _cfg()
    cfg.risk.max_sells = 2
    rr = risk.enforce_sell(
        _sell(5), cfg, held_shares=10.0, position_mark_usdc=4.0, sells_done=2
    )
    assert not rr.approved and "max_sells" in (rr.reason or "")


def test_buy_below_min_trade_usdc_is_rejected():
    # Step 28 of the post-mortem run: $0.0326 of room left under the position cap.
    rr = risk.enforce(
        _buy(0.03), _cfg(), available_usdc=1000, current_position_usdc=19.9674, buys_done=0
    )
    assert not rr.approved and rr.code == "position_full"
    rr = risk.enforce(_buy(0.5), _cfg(), available_usdc=1000, current_position_usdc=0, buys_done=0)
    assert not rr.approved and rr.code == "below_minimum"


def _estimate_buy(size, estimate):
    return Decision(
        action="buy", market_address="0x1", outcome_idx=0, size_usdc=size,
        estimates={0: estimate},
    )


def test_edge_is_priced_at_the_fill_on_a_multi_outcome_market():
    # Spot prices sum to 1.98: implied 0.207 looks like +0.19 edge, but the fill is 0.464.
    rr = risk.enforce(
        _estimate_buy(5, 0.40), _cfg(), available_usdc=1000, current_position_usdc=0,
        buys_done=0, spot_price=0.464,
    )
    assert not rr.approved and rr.code == "edge_below_threshold"


def test_positive_edge_at_the_fill_is_approved():
    rr = risk.enforce(
        _estimate_buy(5, 0.70), _cfg(), available_usdc=1000, current_position_usdc=0,
        buys_done=0, spot_price=0.464,
    )
    assert rr.approved and rr.size_usdc == 5.0


def test_edge_below_scaffold_threshold_is_rejected():
    # +0.05 at the 0.473 fill clears 0 but not the scaffold's 0.08.
    rr = risk.enforce(
        _estimate_buy(5, 0.523), _cfg(), available_usdc=1000, current_position_usdc=0,
        buys_done=0, spot_price=0.464, edge_threshold=0.08,
    )
    assert not rr.approved and rr.code == "edge_below_threshold"


def test_min_trade_above_max_trade_fails_at_load():
    risk_cfg = _cfg().risk.model_dump()
    with pytest.raises(ValidationError, match="min_trade_usdc"):
        RiskCfg(**{**risk_cfg, "max_trade_usdc": 0.5, "min_trade_usdc": 1.0})
