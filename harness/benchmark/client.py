import threading

from harness.delphi.client import (
    Balances,
    DelphiError,
    Health,
    LiquidateResult,
    Market,
    Position,
    Prices,
    Quote,
    RedeemResult,
    SubgraphTrade,
    TradeResult,
)

"""
`DelphiClientProtocol` served from a benchmark's snapshot and its shared price record.

Contestants never reach live data through it: it only knows the markets of the snapshot,
each at the latest reading the benchmark took. A quote is the reading's price times the
shares, so a paper trade fills at exactly the price every contestant was shown.
"""

_TOKEN_DECIMALS = 6


class SnapshotClient:
    def __init__(self, network: str, markets: list[Market] | None = None):
        self._network = network
        self._lock = threading.Lock()
        self._markets: dict[str, Market] = {}
        for m in markets or []:
            self.set_market(m)

    def set_market(self, market: Market) -> None:
        """Show this market, at this reading, from now on."""
        with self._lock:
            self._markets[market.id.lower()] = market

    def _get(self, market_id: str) -> Market:
        with self._lock:
            market = self._markets.get(market_id.lower())
        if market is None:
            raise DelphiError("not_in_snapshot", f"market {market_id} is not in this snapshot", 404)
        return market

    # reads
    def health(self) -> Health:
        return Health(
            ok=True, network=self._network, walletAddress="", eth=0.0, token=0.0,
            tokenDecimals=_TOKEN_DECIMALS,
        )

    def list_markets(
        self,
        *,
        status: str | None = "open",
        category: str | None = None,
        verifiable: bool | None = None,
        limit: int | None = None,
        skip: int | None = None,
        order_by: str | None = None,
        with_prices: bool = True,
    ) -> list[Market]:
        with self._lock:
            out = list(self._markets.values())
        if category is not None:
            out = [m for m in out if m.category == category]
        out = out[skip or 0 :]
        return out[:limit] if limit is not None else out

    def get_market(self, market_id: str, *, with_prices: bool = True) -> Market:
        return self._get(market_id)

    def get_prices(self, market_id: str) -> Prices:
        m = self._get(market_id)
        return Prices(
            market_address=m.id,
            spot_prices=list(m.spot_prices or []),
            implied_probabilities=list(m.implied_probabilities or []),
            outcomes=list(m.outcomes),
        )

    def positions(self, wallet: str | None = None) -> list[Position]:
        return []  # a contestant's positions live in its own paper book

    def balances(self) -> Balances:
        return Balances(
            walletAddress="", eth=0.0, ethRaw="0", token=0.0, tokenRaw="0",
            tokenDecimals=_TOKEN_DECIMALS,
        )

    # quotes: the reading's price, with no price impact and no spread
    def _quote(self, side: str, market_address: str, outcome_idx: int, shares: float) -> Quote:
        prices = self._get(market_address).spot_prices or []
        if not 0 <= outcome_idx < len(prices):
            raise DelphiError("bad_outcome", f"outcome {outcome_idx} has no price in this reading", 400)
        # Whole micro-USDC, as on chain. Without it float error can put a quote a hair
        # over the budget it was sized for, and the executor then shrinks the order.
        tokens = round(shares * prices[outcome_idx], _TOKEN_DECIMALS)
        return Quote(
            market_address=market_address,
            outcome_idx=outcome_idx,
            side=side,
            shares=shares,
            shares_raw=str(int(shares * 10**18)),
            tokens_usdc=tokens,
            tokens_raw=str(int(tokens * 10**_TOKEN_DECIMALS)),
            token_decimals=_TOKEN_DECIMALS,
        )

    def quote_buy(self, market_address: str, outcome_idx: int, shares: float) -> Quote:
        return self._quote("buy", market_address, outcome_idx, shares)

    def quote_sell(self, market_address: str, outcome_idx: int, shares: float) -> Quote:
        return self._quote("sell", market_address, outcome_idx, shares)

    # nothing here touches the chain
    def _read_only(self, what: str):
        raise DelphiError("read_only", f"a snapshot cannot {what}; it holds stored market data only", 400)

    def trade_buy(
        self, market_address: str, outcome_idx: int, shares: float, slippage_pct: float
    ) -> TradeResult:
        self._read_only("place a trade")

    def trade_sell(
        self, market_address: str, outcome_idx: int, shares: float, slippage_pct: float
    ) -> TradeResult:
        self._read_only("place a trade")

    def redeem(self, market_address: str) -> RedeemResult:
        self._read_only("redeem")

    def liquidate(self, market_address: str, outcome_indices: list[int]) -> LiquidateResult:
        self._read_only("liquidate")

    def subgraph_trades(
        self, market_address: str, *, first: int = 50, skip: int = 0
    ) -> list[SubgraphTrade]:
        return []

    def close(self) -> None:
        pass
