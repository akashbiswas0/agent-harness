import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from harness.delphi.client import DelphiClientProtocol, DelphiError, Market
from harness.store.models import Trade
from harness.store.repository import Repository

logger = logging.getLogger(__name__)

"""
Chain-driven settlement: keep a trade's won/lost columns in step with the chain.

`Trade.market_settled` is a backfill. A market resolves on its own clock, typically long
after the run that traded it has ended, and nothing re-opens a finished run — so without
a standing poll a resolved market reads "pending" in the UI forever.

This pass is deliberately LLM-free and idempotent: it asks the chain for each unsettled
market's winning outcome and writes the result. Curating the agent's journal from those
outcomes (`harness.reflection.reflect`) is a separate, optional concern that builds on it.

Polling is scheduled per market, not per tick: the first query waits until
FIRST_CHECK_AFTER_CLOSE past the market's close, then retries every RETRY_INTERVAL until
the chain names a winner. A market the chain can't read at all (e.g. dropped from the
current factory) backs off to ERROR_BACKOFF_MAX so a dead address can't spin forever.
"""

# A winning share redeems for ~1 USDC of collateral; a losing share for 0. The exact
# amount lives behind /redeem — this is the accounting approximation used throughout.
_WINNING_SHARE_USDC = 1.0

FIRST_CHECK_AFTER_CLOSE = timedelta(hours=12)
RETRY_INTERVAL = timedelta(hours=4)
ERROR_BACKOFF_AFTER = 6           # consecutive unreadable checks before slowing down
ERROR_BACKOFF_MAX = timedelta(hours=24)

# How often a long-running process should look for markets that have come due. This is
# the resolution of the poll, not its cadence — the cadence is per market, above.
DEFAULT_POLL_SECONDS = 900.0


@dataclass
class SettlementResult:
    """Counts from one pass — what the CLI prints and the API returns."""

    checked: int = 0            # markets queried on the chain
    settled_markets: int = 0
    settled_trades: int = 0
    pending_markets: int = 0    # queried, chain hasn't named a winner yet
    not_due: int = 0            # unsettled markets whose next check is still in the future
    errors: int = 0             # markets the chain couldn't read


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """SQLite hands back naive datetimes; everything here is written as UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def parse_market_time(raw: object) -> Optional[datetime]:
    """Best-effort UTC datetime from whatever the chain reports for a timestamp.

    The SDK has used ISO-8601 (with and without a `Z`) and epoch seconds/milliseconds
    across versions, and the field is optional — an unparseable value just means we fall
    back to a trade-time anchor rather than failing the pass.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return as_utc(raw)
    if isinstance(raw, (int, float)):
        seconds = float(raw)
        if seconds > 1e11:  # milliseconds
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return parse_market_time(int(text))
    try:
        return as_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        return None


def market_closes_at(market: Market) -> Optional[datetime]:
    """When the market's outcome becomes knowable — the anchor for the first check."""
    return parse_market_time(market.resolves_at) or parse_market_time(market.settles_at)


def next_check_after_miss(closes_at: Optional[datetime], now: datetime) -> datetime:
    """Schedule the next query for a market the chain hasn't resolved yet.

    Before the close (+ grace) there's nothing to learn, so wait for it; after it, ask
    again on the retry cadence. With no reported close time we can only use the cadence.
    """
    if closes_at is not None:
        first = closes_at + FIRST_CHECK_AFTER_CLOSE
        if first > now:
            return first
    return now + RETRY_INTERVAL


def next_check_after_error(now: datetime, consecutive_errors: int) -> datetime:
    """Back off a market the chain can't read, so a dead address costs ~1 call/day."""
    if consecutive_errors >= ERROR_BACKOFF_AFTER:
        return now + ERROR_BACKOFF_MAX
    return now + RETRY_INTERVAL


def _payout(trade: Trade, won: bool) -> float:
    return round((trade.shares or 0.0) * _WINNING_SHARE_USDC if won else 0.0, 6)


def _open_shares(repo: Repository, trades: list[Trade]) -> dict[int, float]:
    """Shares each buy still holds after its agent's sells, spending the sells on the oldest
    buys first, as reflection.settle_trades does, so exited size is not paid out again."""
    agent_of = {r.run_id: r.agent_name for r in repo.list_runs()}
    held: dict[int, float] = {}
    for agent in {agent_of.get(t.run_id) for t in trades} - {None}:
        filled = repo.get_agent_trades(agent, status="filled", settled=None)
        sold: dict[tuple[str, int], float] = {}
        for t in filled:
            if t.side == "sell":
                key = ((t.market_address or "").lower(), int(t.outcome_idx))
                sold[key] = sold.get(key, 0.0) + float(t.shares or 0.0)
        for t in filled:
            if t.side != "buy":
                continue
            key = ((t.market_address or "").lower(), int(t.outcome_idx))
            shares = float(t.shares or 0.0)
            spent = min(shares, sold.get(key, 0.0))
            sold[key] = sold.get(key, 0.0) - spent
            held[t.trade_id] = shares - spent
    return held


def settle_trades_for_market(
    repo: Repository, trades: list[Trade], winning_outcome_idx: int
) -> list[Trade]:
    """Write won/lost/payout for every given trade on a resolved market. A buy is paid only
    for the shares its agent has not sold; one fully exited by sells is cash-neutral."""
    held = _open_shares(repo, trades)
    settled: list[Trade] = []
    for t in trades:
        shares = float(t.shares or 0.0)
        open_shares = held.get(t.trade_id, shares)
        widx: int | None = winning_outcome_idx
        won: bool | None = t.outcome_idx == winning_outcome_idx
        if open_shares <= 1e-12:
            # Fully exited: the P&L is on the sell rows, so the buy pays back its fill.
            widx, won, payout = None, None, float(t.fill_usdc or 0.0)
        elif open_shares < shares:
            # Partly exited: redeem the shares left; the sold cost is already on the sells.
            fill = float(t.fill_usdc or 0.0)
            sold_cost = fill - fill * (open_shares / shares)
            redemption = open_shares * _WINNING_SHARE_USDC if won else 0.0
            payout = round(redemption + sold_cost, 6)
        else:
            payout = _payout(t, bool(won))
        repo.update_trade_settlement(
            t.trade_id,
            market_settled=True,
            winning_outcome_idx=widx,
            won=won,
            payout_usdc=payout,
        )
        # Enrich the detached row so callers (e.g. reflection) see the outcome.
        t.market_settled, t.winning_outcome_idx, t.won, t.payout_usdc = (
            True,
            widx,
            won,
            payout,
        )
        settled.append(t)
    return settled


def _group_by_market(trades: list[Trade]) -> dict[str, list[Trade]]:
    grouped: dict[str, list[Trade]] = {}
    for t in trades:
        grouped.setdefault(t.market_address, []).append(t)
    return grouped


def settle_now(
    repo: Repository,
    client: DelphiClientProtocol,
    trades: list[Trade],
    *,
    now: Optional[datetime] = None,
    result: Optional[SettlementResult] = None,
) -> list[Trade]:
    """Query the chain for every market in `trades` and settle what has resolved.

    Ignores the schedule — this is the "ask right now" path used by the manual button,
    the CLI, and reflection. Returns the trades that resolved on this pass; each market's
    polling state is updated either way so the background poller stays in sync.
    """
    at = now or _utcnow()
    counts = result if result is not None else SettlementResult()
    newly: list[Trade] = []
    checks = repo.get_settlement_checks(list(_group_by_market(trades)))

    for address, market_trades in _group_by_market(trades).items():
        counts.checked += 1
        try:
            market = client.get_market(address, with_prices=False)
        except DelphiError as e:
            counts.errors += 1
            prior = checks.get(address)
            errors = (prior.consecutive_errors or 0) if prior else 0
            repo.record_settlement_check(
                address,
                next_check_at=next_check_after_error(at, errors + 1),
                error=f"[{e.code}] {e.message}",
                now=at,
            )
            continue
        except Exception as e:  # noqa: BLE001 — one bad market must not end the pass
            counts.errors += 1
            logger.warning("settlement: %s unreadable: %s: %s", address, type(e).__name__, e)
            repo.record_settlement_check(
                address,
                next_check_at=at + RETRY_INTERVAL,
                error=f"{type(e).__name__}: {e}",
                now=at,
            )
            continue

        closes_at = market_closes_at(market)
        widx = market.winning_outcome_idx
        if widx is None:
            counts.pending_markets += 1
            repo.record_settlement_check(
                address,
                next_check_at=next_check_after_miss(closes_at, at),
                closes_at=closes_at,
                now=at,
            )
            continue

        settled = settle_trades_for_market(repo, market_trades, widx)
        newly.extend(settled)
        counts.settled_markets += 1
        counts.settled_trades += len(settled)
        repo.record_settlement_check(
            address,
            # Nothing left to poll, but keep a far-future date so a stray row is inert.
            next_check_at=at + ERROR_BACKOFF_MAX,
            closes_at=closes_at,
            settled=True,
            now=at,
        )
    return newly


def run_pass(
    repo: Repository,
    client: DelphiClientProtocol,
    *,
    now: Optional[datetime] = None,
    force: bool = False,
    run_id: Optional[str] = None,
) -> SettlementResult:
    """One settlement pass over every filled-but-unsettled trade in the DB.

    Honours each market's schedule unless `force` (the manual trigger), and can be scoped
    to a single run so the dashboard's per-run button doesn't sweep the whole fleet.
    """
    at = now or _utcnow()
    counts = SettlementResult()
    pending = repo.get_unsettled_trades(run_id=run_id)
    if not pending:
        return counts

    grouped = _group_by_market(pending)
    checks = repo.get_settlement_checks(list(grouped))
    due: list[Trade] = []
    for address, market_trades in grouped.items():
        check = checks.get(address)
        if force or check is None:
            # Never queried: ask once now — that's also how we learn its close time.
            due.extend(market_trades)
            continue
        if (as_utc(check.next_check_at) or at) <= at:
            due.extend(market_trades)
        else:
            counts.not_due += 1

    if due:
        settle_now(repo, client, due, now=at, result=counts)
    return counts
