from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query

from harness.aggregation import is_benchmark_run
from harness.api.deps import Settings, get_repo, get_settings
from harness.api.position_books import build_position_books
from harness.api.schemas import (
    AgentBookSummary,
    BookPosition,
    PositionBooks,
    PreflightResult,
    RunSummary,
    SdkInfo,
    WalletInfo,
    WalletPosition,
    position_action_flags,
)
from harness.delphi.client import DelphiError, HttpDelphiClient, Market
from harness.delphi.preflight import check_credentials, resolve_active_network, sdk_status
from harness.store.repository import Repository

"""
Live state.
"""

router = APIRouter(tags=["live"])


def _outcome_label(market: Optional[Market], outcome_idx: int) -> Optional[str]:
    """Human outcome name (e.g. "Yes"/"No") for this position, or None if the market's
    metadata doesn't carry labels — the UI then falls back to the raw index."""
    if market and 0 <= outcome_idx < len(market.outcomes):
        return market.outcomes[outcome_idx]
    return None


def _position_value(
    market: Optional[Market], outcome_idx: int, shares: float, won: Optional[bool]
) -> Optional[float]:
    """Mark-to-market USDC value of the held shares. Settled markets pay ~1 USDC per
    winning share and 0 for losers; otherwise value at the current spot price. None when
    no price is available (e.g. expired/unresolved with no spot)."""
    if won is not None:  # settled and we know which side won
        return shares if won else 0.0
    if market and market.spot_prices and 0 <= outcome_idx < len(market.spot_prices):
        return shares * market.spot_prices[outcome_idx]
    return None


def _market_url(network: str, market_address: str, market: Optional[Market]) -> str:
    """Keep a complete, copyable market link even when the current API/factory can no
    longer resolve the position's market."""
    if market and market.market_url:
        return market.market_url
    origin = "https://testnet.delphi.fyi" if network == "testnet" else "https://delphi.fyi"
    return f"{origin}/markets/{market_address}"


@router.get("/preflight", response_model=PreflightResult)
def preflight(settings: Settings = Depends(get_settings)) -> PreflightResult:
    """Validate the active network's credentials with a read-only probe — the dashboard's
    launch gate. The active network is the chain the sidecar is on (if it's up); else an
    explicit DELPHI_NETWORK, else a fully-configured network (so a mainnet-only setup isn't
    blocked for a testnet key), else testnet — see resolve_active_network."""
    sidecar_network = None
    client = HttpDelphiClient(base_url=settings.sidecar_base_url)
    try:
        sidecar_network = client.health().network
    except DelphiError:
        sidecar_network = None  # sidecar not up yet → fall back below
    finally:
        client.close()
    network = resolve_active_network(sidecar_network)
    outcome = check_credentials(network)
    if outcome.status in ("invalid", "not_configured"):
        # The setup form saves with one working network, so the gate opens on the same
        # condition. A bad or missing key for the other network must not lock the dashboard.
        other = "mainnet" if network == "testnet" else "testnet"
        if check_credentials(other).status == "ok":
            return PreflightResult(
                ok=True, network=other, status="ok",
                detail=f"{other} key accepted by the Delphi API. {network}: {outcome.detail}",
            )
    return PreflightResult(
        ok=outcome.status == "ok", network=network, status=outcome.status, detail=outcome.detail
    )


@router.get("/sdk", response_model=SdkInfo)
def sdk_info() -> SdkInfo:
    """Is the sidecar's Delphi SDK the latest release? Shown as a warning when it is not."""
    from dataclasses import asdict

    return SdkInfo(**asdict(sdk_status()))


@router.get("/live/wallet", response_model=WalletInfo)
def wallet(settings: Settings = Depends(get_settings)) -> WalletInfo:
    client = HttpDelphiClient(base_url=settings.sidecar_base_url)
    try:
        h = client.health()
        positions = client.positions()
        # Enrich each position with its market: the human question + outcome label for
        # display, spot prices to mark its USDC value, and (for settled/expired markets)
        # the resolved outcome so the UI can offer redeem/liquidate. Markets are read
        # once each (cached, deduped across a market's outcomes), with prices so the
        # value column is live.
        market_cache: dict[str, Market | None] = {}

        def _market(mid: str) -> Market | None:
            if mid not in market_cache:
                try:
                    market_cache[mid] = client.get_market(mid, with_prices=True)
                except DelphiError:
                    market_cache[mid] = None
            return market_cache[mid]

        wallet_positions: list[WalletPosition] = []
        for p in positions:
            status = (p.market_status or "").lower()
            m = _market(p.market_address)
            winning = m.winning_outcome_idx if (m and status in ("settled", "expired")) else None
            redeemable, liquidatable, won = position_action_flags(
                p.market_status,
                p.redeemed_or_liquidated,
                p.outcome_idx,
                winning,
                market_available=m is not None,
            )
            wallet_positions.append(
                WalletPosition(
                    market_address=p.market_address,
                    outcome_idx=p.outcome_idx,
                    outcome_label=_outcome_label(m, p.outcome_idx),
                    shares=p.shares,
                    value_usdc=_position_value(m, p.outcome_idx, p.shares, won),
                    market_status=p.market_status,
                    market_question=m.question if m else None,
                    market_url=_market_url(h.network, p.market_address, m),
                    market_available=m is not None,
                    redeemable=redeemable,
                    liquidatable=liquidatable,
                    won=won,
                )
            )
        return WalletInfo(
            available=True,
            network=h.network,
            wallet_address=h.wallet_address,
            eth=h.eth,
            token=h.token,
            positions=wallet_positions,
        )
    except DelphiError as e:
        return WalletInfo(available=False, error=f"[{e.code}] {e.message}")
    finally:
        client.close()


@router.get("/live/books", response_model=PositionBooks)
def position_books(
    network: Literal["mainnet", "testnet"] = Query(...),
    repo: Repository = Depends(get_repo),
    settings: Settings = Depends(get_settings),
) -> PositionBooks:
    """Live + Paper position books for one network.

    When the sidecar is on `network`, live rows are chain-backed and attributed to agents
    via SQLite fills. Otherwise live rows are reconstructed from trade history
    (`sync_status=history_only`) so mainnet positions stay visible while the sidecar
    runs on testnet (and vice versa). Paper is always store-backed.
    """
    client = HttpDelphiClient(base_url=settings.sidecar_base_url)
    sidecar_network: Optional[str] = None
    wallet_address: Optional[str] = None
    eth: Optional[float] = None
    token: Optional[float] = None
    chain = None
    try:
        try:
            h = client.health()
            sidecar_network = h.network
            wallet_address = h.wallet_address
            eth = h.eth
            token = h.token
            if (sidecar_network or "").lower() == network:
                chain = client.positions()
        except DelphiError:
            # Sidecar down — still return store-backed books.
            pass
        books = build_position_books(
            repo,
            client if chain is not None else None,
            network=network,
            sidecar_network=sidecar_network,
            wallet_address=wallet_address,
            eth=eth,
            token=token,
            chain_positions=chain,
        )
        return PositionBooks(
            network=books.network,
            sidecar_network=books.sidecar_network,
            sync_status=books.sync_status,
            fetched_at=books.fetched_at,
            wallet_address=books.wallet_address,
            eth=books.eth,
            token=books.token,
            live=[BookPosition(**p.to_dict()) for p in books.live],
            paper=[BookPosition(**p.to_dict()) for p in books.paper],
            agents=[AgentBookSummary(**a.to_dict()) for a in books.agents],
        )
    finally:
        client.close()


@router.get("/live/runs", response_model=list[RunSummary])
def live_runs(repo: Repository = Depends(get_repo)) -> list[RunSummary]:
    """Currently-running Trade agents (status == 'running'). Benchmark contestants are shown
    and stopped on their benchmark's page."""
    return [
        RunSummary.from_run(r) for r in repo.list_runs()
        if r.status == "running" and not is_benchmark_run(r)
    ]
