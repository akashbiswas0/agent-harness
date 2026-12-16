from dataclasses import dataclass

from harness.config import HarnessConfig
from harness.llm.base import Decision

"""
Pre-trade risk gate.

Called before any fill (paper or testnet). Limits live in Python so they're
testable and shared across modes — the sidecar executes, it does not police.
"""


MIN_TRADE_USDC = 0.01  # below this, a "trade" is dust; reject instead.


@dataclass
class RiskResult:
    approved: bool
    size_usdc: float = 0.0
    slippage_pct: float = 0.0
    reason: str | None = None
    code: str | None = None


def enforce(
    decision: Decision,
    config: HarnessConfig,
    *,
    available_usdc: float,
    current_position_usdc: float,
    buys_done: int,
    current_open_markets: int = 0,
    target_market_is_open: bool = False,
    spot_price: float | None = None,
    edge_threshold: float = 0.0,
) -> RiskResult:
    """Cap buy size to limits + budget + per-market room; clamp slippage; reject when full."""
    if decision.action == "sell":
        raise ValueError("use enforce_sell for sell decisions")

    risk = config.risk
    floor = min_buy_usdc(config)

    if risk.max_buys >= 0 and buys_done >= risk.max_buys:
        return RiskResult(
            False,
            reason=f"max_buys ({risk.max_buys}) reached for this evaluation",
            code="max_buys",
        )

    if (
        risk.max_open_markets >= 0
        and not target_market_is_open
        and current_open_markets >= risk.max_open_markets
    ):
        return RiskResult(
            False,
            reason=(
                f"max_open_markets ({risk.max_open_markets}) reached; fully exit a market "
                "before opening another"
            ),
            code="max_open_markets",
        )

    requested = decision.size_usdc or 0.0
    if requested <= 0:
        return RiskResult(False, reason="non-positive size requested", code="invalid_size")

    size = min(requested, risk.max_trade_usdc)          # per-trade cap
    budget = max(0.0, available_usdc)
    size = min(size, budget)                             # remaining budget/balance
    room = max(0.0, risk.max_position_per_market_usdc - current_position_usdc)
    size = min(size, room)                               # per-market position cap

    # Which cap binds decides whether the agent can keep trading at all: a full market
    # is per-market (another market — or a sell here — still works), an empty budget
    # is not. The runner needs that distinction to know when to end an evaluation.
    if budget < floor:
        return RiskResult(
            False,
            reason=f"insufficient available USDC (available={budget:.4f})",
            code="insufficient_funds",
        )
    if room < floor:
        return RiskResult(
            False,
            reason=(
                f"max_position_per_market_usdc ({risk.max_position_per_market_usdc}) "
                f"reached for this market (position={current_position_usdc:.4f}); "
                "sell to free room or buy a different market"
            ),
            code="position_full",
        )
    if size < floor:
        return RiskResult(
            False,
            reason=(
                f"buy size below the {floor} USDC minimum after caps "
                f"(requested={requested}, available={budget:.4f}, position_room={room:.4f})"
            ),
            code="below_minimum",
        )

    # Edge is judged at the price actually paid (spot plus slippage), not at the implied
    # probability: on multi-outcome markets whose spot prices sum above 1 the two differ
    # a lot, and a buy can look like an edge while losing money at the fill.
    estimate = (decision.estimates or {}).get(decision.outcome_idx or 0)
    if estimate is not None and spot_price:
        fill = spot_price * (1 + risk.slippage_pct / 100)
        edge = estimate - fill
        if edge < edge_threshold:
            return RiskResult(
                False,
                reason=(
                    f"edge at the fill price is {edge:+.3f} (estimate {estimate:.3f} - "
                    f"fill price {fill:.3f}), below edge_threshold {edge_threshold}"
                ),
                code="edge_below_threshold",
            )

    return RiskResult(True, size_usdc=round(size, 6), slippage_pct=risk.slippage_pct)


def min_buy_usdc(config: HarnessConfig) -> float:
    return max(MIN_TRADE_USDC, config.risk.min_trade_usdc)


def enforce_sell(
    decision: Decision,
    config: HarnessConfig,
    *,
    held_shares: float,
    position_mark_usdc: float,
    sells_done: int,
) -> RiskResult:
    """Cap sell notional to max_trade and held mark; reject when nothing is held."""
    risk = config.risk

    if risk.max_sells >= 0 and sells_done >= risk.max_sells:
        return RiskResult(
            False,
            reason=f"max_sells ({risk.max_sells}) reached for this evaluation",
            code="max_sells",
        )

    if held_shares <= 0 or position_mark_usdc <= 0:
        return RiskResult(False, reason="no open position to sell", code="no_position")

    requested = decision.size_usdc or 0.0
    if requested <= 0:
        return RiskResult(False, reason="non-positive size requested", code="invalid_size")

    # size_usdc = approx USDC notional to exit (full exit when >= mark).
    size = min(requested, risk.max_trade_usdc, position_mark_usdc)
    # A sell that would leave less than the smallest buy sells the whole position. A model
    # sizes "sell everything" from rounded numbers, and the crumbs it leaves are not a bet.
    if position_mark_usdc <= risk.max_trade_usdc and position_mark_usdc - size < min_buy_usdc(config):
        size = position_mark_usdc

    if size < MIN_TRADE_USDC:
        return RiskResult(
            False,
            reason=(
                "sell size below minimum after caps "
                f"(requested={requested}, mark={position_mark_usdc:.4f})"
            ),
            code="sell_below_minimum",
        )

    return RiskResult(True, size_usdc=round(size, 6), slippage_pct=risk.slippage_pct)
