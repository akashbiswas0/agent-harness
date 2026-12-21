import itertools
import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from harness import pnl, risk
from harness.config import DEFAULT_MAX_STEPS, HarnessConfig
from harness.spend import SpendGuard, allow_unpriced
from harness.delphi.client import (
    DelphiClientProtocol,
    DelphiError,
    HttpDelphiClient,
    Market,
)
from harness.executor import (
    Fill,
    LiveExecutor,
    PaperExecutor,
    StopRecorded,
    VirtualPortfolio,
    spot_price,
)
from harness.llm.base import Decision, LLMAuthError, LLMClient, LLMError, LLMRateLimitError
from harness.reference_prices import describe, reference_price
from harness.market_selection import closes_within
from harness.metrics import (
    mark_to_market,
    open_positions_from_trades,
    reconstruct_portfolio_state,
    usage_cost,
    usage_counts,
)
from harness.scaffolds import get_scaffold
from harness.scaffolds.base import Scaffold, sanitize_rules
from harness.settlement import market_closes_at
from harness.store.repository import Repository

"""
The agent loop: observe -> think -> act -> log -> finalize.
"""

logger = logging.getLogger(__name__)


class FundingError(RuntimeError):
    """Raised when a live run is attempted with an unfunded wallet."""


class NetworkMismatchError(RuntimeError):
    """Raised when the sidecar is on a different chain than the config declares."""


class MainnetAckError(RuntimeError):
    """Raised when a mainnet live run is attempted without `mainnet_ack: true`."""


# Soft per-trade size above which a mainnet live run emits an advisory warning (the
# config's own risk caps are still honored — this never blocks the run).
MAINNET_WARN_USDC = 5.0

# A rejection is cheap for the harness but costs a model call, so an agent that keeps
# proposing blocked trades (e.g. re-buying a market already at its position cap) must
# not spin for a whole evaluation. A fill clears the counter.
MAX_CONSECUTIVE_REJECTIONS = 3

# Holds in a row before the evaluation ends (`scaffold.params.max_consecutive_holds`,
# clamped to 1-5). Without it a cautious model re-asked the same question to max_steps.
DEFAULT_MAX_CONSECUTIVE_HOLDS = 2

# A buy decided on market data older than this is rejected, not placed: the next step
# re-observes fresh prices. Long web-search reasoning is the usual way to get here (#27).
# Sells are exempt: exiting must not be blocked by a slow model.
MAX_DECISION_DATA_AGE_S = 900


@dataclass
class RunResult:
    run_id: str
    status: str
    mode: str
    trades: int
    final_pnl_usdc: Optional[float]
    export_path: Optional[str] = None
    notes: list[str] = field(default_factory=list)
    error: Optional[str] = None
    holds_positions: bool = False  # the watcher wakes a position review while this is true
    # Why the evaluation ended early, as a code the watcher acts on: spend_cap_run /
    # spend_cap_session / spend_cap_day / session_runtime_reached / markets_unpriced end
    # the session; no_actionable_markets / no_new_information / holds_exhausted pause
    # timer wakes (#113).
    stop_code: Optional[str] = None
    spend_usd: float = 0.0


def _market_by_id(markets: list[Market], market_id: str) -> Optional[Market]:
    for m in markets:
        if m.id.lower() == (market_id or "").lower():
            return m
    return None


def _market_is_open(market: Market) -> bool:
    # Delphi can lag in flipping status after the close time, so check both.
    closes_at = market_closes_at(market)
    if closes_at is not None and closes_at <= datetime.now(timezone.utc):
        return False
    return (market.status or "open").lower() == "open"


def _closed_buy_message(market: Market) -> str:
    """Readable stand-in for the raw MarketNotOpen revert."""
    msg = f"Buy order failed at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC"
    closes_at = market_closes_at(market)
    if closes_at is None:
        return msg + " — this market is no longer open"
    return msg + f" — this market closed at {closes_at:%Y-%m-%d %H:%M} UTC"


def _is_market_not_open_error(err: str | None) -> bool:
    if not err:
        return False
    compact = err.lower().replace("_", "")
    return "marketnotopen" in compact or "market is not open" in compact


def _refresh_open_market(
    client: DelphiClientProtocol, market: Market
) -> tuple[Optional[Market], Optional[str]]:
    """Re-read status before a buy. Closed / missing markets are not actionable."""
    try:
        fresh = client.get_market(market.id, with_prices=True)
    except DelphiError as e:
        if _is_market_not_open_error(f"{e.code}: {e.message}"):
            return None, _closed_buy_message(market)
        raise
    if not _market_is_open(fresh):
        return None, _closed_buy_message(fresh)
    return fresh, None


def _outcome_label(market: Market, outcome_idx: Optional[int]) -> Optional[str]:
    """The named outcome (e.g. "Yes") for an index, or None if metadata is absent."""
    outcomes = market.outcomes or []
    if outcome_idx is not None and 0 <= outcome_idx < len(outcomes):
        return outcomes[outcome_idx]
    return None


def _merge_usage(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Sum numeric token-usage fields across LLM calls; keep other keys as-is."""
    out = dict(a)
    for k, v in (b or {}).items():
        if isinstance(v, (int, float)) and isinstance(out.get(k), (int, float)):
            out[k] = out[k] + v
        else:
            out.setdefault(k, v)
    return out


def _think(
    scaffold: Scaffold,
    llm: LLMClient,
    system: str,
    user: str,
    *,
    model_identifier: str,
    temperature: float,
    max_tokens: int,
    web_search: bool = False,
    web_search_max_results: int | None = None,
    web_search_max_total_results: int | None = None,
    web_search_max_uses: int | None = None,
    cache_prefix: str = "",
    on_usage: Optional[Callable[[dict[str, Any]], None]] = None,
    may_retry: Optional[Callable[[], bool]] = None,
) -> tuple[Decision, str, dict[str, Any], bool, Optional[str]]:
    """LLM call + parse, with one validate-and-retry, then fall back to hold.

    `on_usage` gets each model call's usage as soon as it returns. `may_retry` returning
    False forbids the retry (a spend cap or the session deadline was reached).
    """

    def call(u: str, *, use_web_search: bool):
        result = llm.complete(
            system,
            u,
            cache_prefix=cache_prefix,
            model_identifier=model_identifier,
            temperature=temperature,
            max_tokens=max_tokens,
            web_search=use_web_search,
            web_search_max_results=web_search_max_results,
            web_search_max_total_results=web_search_max_total_results,
            web_search_max_uses=web_search_max_uses,
        )
        if on_usage is not None:
            on_usage(result.usage)
        return result

    result = call(user, use_web_search=web_search)
    decision = scaffold.parse_decision(result.text)
    retried = False
    first_attempt_raw: Optional[str] = None
    usage = dict(result.usage)
    if decision is None and may_retry is not None and not may_retry():
        return (
            Decision(action="hold", reasoning="unparseable model output; no retry (limit reached)"),
            result.text, usage, False, result.text,
        )
    if decision is None:
        retried = True
        first_attempt_raw = result.text
        nudge = (
            user
            + "\n\nIMPORTANT: your previous response could not be parsed. "
            "Respond with ONLY the JSON object, no prose, no code fences."
        )
        # Retry WITHOUT web search. A reasoning model can spend its whole generation budget
        # on searching + reasoning and return EMPTY content; re-searching just repeats that
        # failure (and re-bills the searches). Dropping the tool frees the budget to emit the
        # JSON it already has the context to produce.
        result = call(nudge, use_web_search=False)
        usage = _merge_usage(usage, result.usage)
        decision = scaffold.parse_decision(result.text)
    if decision is None:
        # Distinguish "model said nothing" (budget exhausted on reasoning/web-search) from
        # "model said something we couldn't parse" — the two need different operator fixes.
        reason = (
            "model returned no content (likely exhausted token budget on reasoning/web-search)"
            if not result.text.strip()
            else "unparseable model output"
        )
        decision = Decision(action="hold", reasoning=reason)
    return decision, result.text, usage, retried, first_attempt_raw


def run(
    config: HarnessConfig,
    *,
    client: Optional[DelphiClientProtocol] = None,
    llm: Optional[LLMClient] = None,
    repo: Optional[Repository] = None,
    stop_event: Optional[threading.Event] = None,
    on_started: Optional[Callable[[str], None]] = None,
    session_id: Optional[str] = None,
    wake_reason: Optional[str] = None,
    cycle_idx: Optional[int] = None,
    deadline: Optional[float] = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> RunResult:
    """One evaluation. `deadline` (on the `monotonic` clock) is when the continuous
    session's time limit runs out: no model call is started after it (#113)."""
    model_identifier = config.model.resolve_model_identifier()

    # Lazy real dependencies (tests inject mocks).
    owns_client = client is None
    if client is None:
        client = HttpDelphiClient()
    if llm is None:
        from harness.llm.openrouter_client import client_for

        llm = client_for(config.model)
    if repo is None:
        repo = Repository.from_sqlite(config.logging.sqlite_path)

    notes: list[str] = []
    try:
        health = client.health()
        # The sidecar alone decides the chain (its DELPHI_NETWORK)
        if health.network.lower() != config.network.lower():
            raise NetworkMismatchError(
                f"Sidecar is on network '{health.network}' but the config declares "
                f"'{config.network}'. Point the sidecar (DELPHI_NETWORK) at the right "
                "chain or fix the config, then retry."
            )
        # Real-money intent must be acknowledged in the config before any mainnet trade.
        if config.network == "mainnet" and config.mode == "live" and not config.mainnet_ack:
            raise MainnetAckError(
                "Refusing a mainnet LIVE run: this trades REAL money. Set `mainnet_ack: true` "
                "in the config to confirm (the dashboard's typed-MAINNET confirmation does this), "
                "and start the sidecar with ALLOW_MAINNET=1."
            )
        if config.mode == "live" and (health.eth <= 0 or health.token <= 0):
            raise FundingError(
                f"Live run on '{config.network}' requires a funded wallet. "
                f"Wallet {health.wallet_address} has eth={health.eth}, token={health.token}. "
                "Fund USDC + ETH for gas, then retry. Run `harness doctor` to re-check balances."
            )
        # Advisory only — a large mainnet trade is worth flagging.
        if (
            config.network == "mainnet"
            and config.mode == "live"
            and config.risk.max_trade_usdc > MAINNET_WARN_USDC
        ):
            notes.append(
                f"WARNING: mainnet live run with max_trade_usdc={config.risk.max_trade_usdc} "
                f"(> {MAINNET_WARN_USDC} advisory) — real money at risk."
            )

        # Portfolio baseline: paper starts from the configured capital; a real
        # run starts from the wallet's ACTUAL USDC, so % return is comparable across
        # money models. Both seed the VirtualPortfolio so portfolio.cash tracks the
        # store-derived cash trajectory (baseline − Σ fills) for mark-to-market.
        starting_capital = (
            config.risk.starting_capital_usdc if config.mode == "paper" else health.token
        )
        run_id = repo.start_run(
            config,
            model_identifier,
            wallet_address=health.wallet_address,
            starting_capital_usdc=starting_capital,
            session_id=session_id,
            wake_reason=wake_reason,
            cycle_idx=cycle_idx,
        )
        if on_started is not None:
            try:
                on_started(run_id)
            except Exception:  # noqa: BLE001 — job bookkeeping must not crash a run
                logging.getLogger(__name__).exception("on_started callback failed")
        scaffold = get_scaffold(config)

        # LEARN (optional)
        # Settle past bets and curate the journal before deciding. Learning is
        # auxiliary: a reflection failure must never crash a trading run.
        journal_text = ""
        guard = SpendGuard(config, repo, run_id, session_id, model_identifier)
        stop_code: Optional[str] = None
        if config.memory.enabled:
            from harness import reflection

            try:
                # Reflection is a model call too: not made once a spend cap is reached.
                limit_now = guard.stop()
                if limit_now is not None:
                    raise RuntimeError(f"spend cap reached ({limit_now[0]})")
                out = reflection.reflect(config, client=client, llm=llm, repo=repo)
                if out.seed_note:
                    notes.append(out.seed_note)
                if out.usage is not None:
                    repo.set_run_llm_usage(run_id, out.usage)
                    guard.record(out.usage)
                if out.reflected:
                    notes.append(
                        f"reflection: updated journal from {out.reflected} settled trade(s)"
                    )
            except Exception as e:  # noqa: BLE001 — never break a run over learning
                notes.append(f"reflection skipped: {type(e).__name__}: {e}")
            journal_text = reflection.load_journal(config)

        # Paper CONTINUES across wakes: a continuous agent starts a fresh run per wake, so
        # without replay each wake would reset to the baseline and the leaderboard line would
        # saw-tooth back to the starting capital, discarding accrued P&L. Reconstruct the
        # agent's prior cash + open positions from the store so the in-run snapshots form one
        # continuous portfolio line. (Live re-reads the wallet each run — the chain is its
        # source of truth — so no replay there.)
        portfolio = VirtualPortfolio(starting_cash=starting_capital)
        if config.mode == "paper":
            _seed_paper_portfolio(repo, config, portfolio, current_run_id=run_id)
        else:
            # A live run's cash is the chain (health.token), but on-chain positions carry
            # no cost basis — so seed the agent's currently-held positions from the store.
            # Without this a restarted/woken live agent is blind to what it already holds:
            # the decision prompt would show no positions, and the per-market position cap
            # would count from zero (lettable over-fill across wakes). Cash is untouched.
            _seed_live_portfolio(
                repo,
                config,
                portfolio,
                wallet_address=health.wallet_address,
            )

        def _recorded_stop() -> Optional[str]:
            # Order-time backstop (#72): the agent's stop switch (a background-fleet
            # switch also reads its stop files), then the run row, which a Stop from any
            # process may have finalized.
            if stop_event is not None and stop_event.is_set():
                return "a Stop is recorded for this agent"
            row_status = repo.get_run_status(run_id)
            if row_status != "running":
                return f"run row is marked {row_status!r}"
            return None

        executor = (
            PaperExecutor(portfolio, stop_check=_recorded_stop)
            if config.mode == "paper"
            else LiveExecutor(portfolio, stop_check=_recorded_stop)
        )

        # Realized P&L this agent has booked so far (from prior SETTLED trades). It is
        # constant within a run — the daemon, not the runner, settles markets — so compute
        # it once and stamp every snapshot with it. This matches the daemon's cumulative
        # realized figure so runner-written and daemon-written points form ONE consistent
        # series instead of flipping between 0 (runner) and the real value (daemon).
        realized_to_date = reconstruct_portfolio_state(
            [t.model_dump() for t in repo.get_agent_trades(config.agent.name, status="filled")],
            0.0,
        )[1]

        max_steps = int(config.scaffold.params.get("max_steps", DEFAULT_MAX_STEPS))
        buys_done = 0
        sells_done = 0
        skipped_closed: set[str] = set()
        consecutive_rejections = 0
        max_holds = min(5, max(1, int(config.scaffold.params.get(
            "max_consecutive_holds", DEFAULT_MAX_CONSECUTIVE_HOLDS
        ))))
        consecutive_holds = 0
        last_hold_fingerprint: Optional[str] = None
        # Why web search is off for the rest of this evaluation, if it is (#105).
        search_off: Optional[str] = None
        if (
            config.model.web_search
            and wake_reason == "position_review"
            and not config.model.web_search_on_position_review
        ):
            search_off = "position review"
        status = "completed"
        interrupted: Optional[str] = None  # transient provider failure after partial progress
        recorded_stop: Optional[str] = None

        # max_steps = -1 means "no step cap": iterate until another stop condition fires
        # (buy/sell caps, an error, or — in continuous mode — the process is stopped).
        step_iter = itertools.count() if max_steps < 0 else range(max_steps)

        try:
            for step_idx in step_iter:
                if stop_event is not None and stop_event.is_set():
                    notes.append("stopped: user requested stop")
                    status = "stopped"
                    break
                stop_reason = _fill_caps_stop_reason(
                    config,
                    buys_done=buys_done,
                    sells_done=sells_done,
                    portfolio=portfolio,
                    one_shot=session_id is None,
                )
                if stop_reason:
                    notes.append(stop_reason)
                    break
                session_stop = _session_caps_stop_reason(
                    config, repo=repo, session_id=session_id, wake_buys_done=buys_done
                )
                if session_stop:
                    notes.append(session_stop)
                    break
                # Before every model call: the three spend caps, then the session clock.
                limit = guard.stop()
                if limit is None and deadline is not None and monotonic() >= deadline:
                    limit = (
                        "session_runtime_reached",
                        "stopped: session_runtime_reached (the session's time limit ran out "
                        "during this evaluation)",
                    )
                if limit is not None:
                    stop_code, recorded_stop = limit
                    notes.append(recorded_stop)
                    break

                # OBSERVE. Once this evaluation's buy budget is exhausted, only show held
                # markets: new opportunities are not actionable, and continuing to advertise
                # them caused unbounded rejected-buy loops instead of exit management.
                buys_exhausted = (
                    config.risk.max_buys >= 0 and buys_done >= config.risk.max_buys
                )
                observed_at = datetime.now(timezone.utc)
                markets = [] if buys_exhausted else scaffold.select_markets(client)
                markets = [m for m in markets if _market_is_open(m)]
                # A market the SDK cannot price cannot be traded: never show it (#112),
                # and stop before the first model call when most of the list is like
                # that (#128), which means the SDK does not know these contracts.
                unpriced = [m for m in markets if not m.spot_prices]
                markets = [m for m in markets if m.spot_prices]
                if unpriced:
                    logger.warning(
                        "%d of %d listed markets came back without a price and were left out",
                        len(unpriced), len(unpriced) + len(markets),
                    )
                if (
                    step_idx == 0
                    and len(unpriced) > len(markets)
                    and not allow_unpriced()
                ):
                    stop_code = "markets_unpriced"
                    recorded_stop = (
                        f"stopped: markets_unpriced (the SDK cannot price {len(unpriced)} of "
                        f"{len(unpriced) + len(markets)} listed markets; check the Delphi SDK "
                        "version. Set HARNESS_ALLOW_UNPRICED=1 on the server to trade the "
                        "priced ones anyway)"
                    )
                    notes.append(recorded_stop)
                    break
                # Always observe markets the agent already holds, even if they fall outside
                # the scaffold's top-N selection, so it can assess (e.g. hold) existing
                # positions instead of being blind to them.
                markets = _include_held_markets(client, markets, portfolio)
                held_ids = portfolio.open_market_ids()
                markets = [
                    m
                    for m in markets
                    if m.id.lower() in held_ids or m.id.lower() not in skipped_closed
                ]
                if config.mode == "live":
                    # Re-probe the chain each step — and re-assert the network, so a sidecar
                    # restarted out-of-band onto a different chain mid-run can't keep trading
                    # (the start-of-run check alone wouldn't catch an in-flight swap).
                    health = client.health()
                    if health.network.lower() != config.network.lower():
                        raise NetworkMismatchError(
                            f"Sidecar network changed to '{health.network}' mid-run but the config "
                            f"declares '{config.network}'. Aborting before the next trade."
                        )
                available_usdc = (
                    portfolio.cash if config.mode == "paper" else health.token
                )
                # The settlement instrument's current price, read fresh every step (#27).
                # Markets with the same sources (e.g. many ZEC strikes) share one fetch.
                by_sources = {tuple(m.data_sources): m for m in markets}
                with ThreadPoolExecutor(max_workers=8) as pool:
                    fetched = dict(zip(by_sources, pool.map(reference_price, by_sources.values())))
                references = {m.id.lower(): fetched[tuple(m.data_sources)] for m in markets}
                # Re-read every step so a fill earlier in this wake is in the next prompt.
                entries, recent_trades = _trade_memory(repo, config, health.wallet_address)
                observation = _build_observation(
                    config,
                    markets,
                    portfolio,
                    available_usdc,
                    scaffold,
                    journal_text,
                    buys_done=buys_done,
                    sells_done=sells_done,
                    observed_at=observed_at,
                    references=references,
                    entries=entries,
                    recent_trades=recent_trades,
                    research=_prior_research(repo, config),
                )
                # Web search for this step (#105): off on a position review unless asked
                # for, off once a call searched more than its allowance, and off when
                # every market shown was already researched at the price it has now.
                search_on = config.model.web_search and search_off is None
                if search_on and _all_researched(observation):
                    search_on = False
                observation["web_search"] = search_on

                # Skip the model call when it has nothing it could do.
                if not _has_actionable_market(observation):
                    stop_code = "no_actionable_markets"
                    notes.append("stopped: no_actionable_markets (no buyable market and no sellable position)")
                    break

                # The model already held on this exact observation; asking again buys nothing.
                fingerprint = _observation_fingerprint(observation)
                if fingerprint == last_hold_fingerprint:
                    stop_code = "no_new_information"
                    recorded_stop = "stopped: no_new_information (observation unchanged since last hold)"
                    notes.append(recorded_stop)
                    break

                # THINK
                prompt = scaffold.build_prompt(observation)
                per_search = config.model.web_search_max_results
                think_kw: dict[str, Any] = dict(
                    model_identifier=model_identifier,
                    temperature=config.model.temperature,
                    max_tokens=config.model.max_tokens,
                    web_search=search_on,
                    web_search_max_results=per_search,
                    # Results across the whole call: at most the allowed searches' worth.
                    web_search_max_total_results=min(
                        config.model.web_search_max_total_results,
                        per_search * config.model.web_search_max_calls_per_step,
                    ),
                    # Sent to the provider, so the limit holds during the call where the
                    # provider honours it. The count after the call (below) covers the rest.
                    web_search_max_uses=config.model.web_search_max_calls_per_step,
                    cache_prefix=prompt.cache_prefix,
                )

                def _may_retry() -> bool:
                    # The parse retry is a second model call: the limits apply to it too.
                    return guard.stop() is None and (deadline is None or monotonic() < deadline)

                t0 = time.monotonic()
                try:
                    decision, raw_text, usage, retried, first_parse_raw = _think(
                        scaffold, llm, prompt.system, prompt.user,
                        on_usage=guard.record, may_retry=_may_retry, **think_kw
                    )
                except LLMAuthError:
                    raise
                except LLMRateLimitError:
                    raise
                except LLMError as e:
                    # A transient upstream failure (malformed JSON body, 5xx, timeout) must
                    # not discard filled trades from earlier steps in this wake.
                    interrupted = f"LLM provider error: {e}"
                    notes.append(f"step {step_idx}: LLM call failed — stopping early ({e})")
                    break
                latency_ms = int((time.monotonic() - t0) * 1000)
                step_cost = usage_cost(usage) or 0.0
                step_searches = usage_counts(usage)["web_searches"]
                if search_on and step_searches > config.model.web_search_max_calls_per_step:
                    search_off = (
                        f"a call made {step_searches} searches "
                        f"(limit {config.model.web_search_max_calls_per_step})"
                    )
                    notes.append(f"step {step_idx}: web search off for the rest of the evaluation — {search_off}")
                print(
                    f"run: step {step_idx} action={decision.action} cost=${step_cost:.2f} "
                    f"{guard.summary()} searches={step_searches}",
                    flush=True,
                )

                # A stop requested while the model was thinking (which can take minutes
                # with web search) must win over the decision it produced — never place
                # a trade after the user asked the agent to stop.
                if stop_event is not None and stop_event.is_set():
                    notes.append("stopped: user requested stop (decision discarded, no trade placed)")
                    status = "stopped"
                    break

                # ACT
                action_type = decision.action
                action_params: dict[str, Any] = {
                    "market_address": decision.market_address,
                    "outcome_idx": decision.outcome_idx,
                    "size_usdc": decision.size_usdc,
                    "reasoning": decision.reasoning,
                    # Persisted for Brier / calibration
                    "estimates": decision.estimates,
                    "evidence": (
                        [e.model_dump() for e in decision.evidence] if decision.evidence else None
                    ),
                    "official_source_checked": decision.official_source_checked,
                    # What the harness actually showed the model for the chosen market.
                    "data_used": _data_used(observation, decision.market_address),
                    # The chosen market's prices now: later steps compare against them
                    # to tell whether this research is still current (#105).
                    "spot_prices": _spot_of(observation, decision.market_address),
                    "retried_parse": retried,
                    "first_parse_attempt_raw": first_parse_raw,
                }
                action_result: dict[str, Any] = {}
                tx_hash: Optional[str] = None
                trade_row: Optional[dict[str, Any]] = None
                stop_after_policy_rejection = False

                if decision.action == "hold":
                    # Hold = no trade this step. Keep looping until max_consecutive_holds,
                    # an unchanged observation, fill caps, max_steps or stop.
                    action_result = {"status": "hold"}
                    repo.write_step(
                        run_id,
                        step_idx=step_idx,
                        observation=observation,
                        prompt=prompt.stored(),
                        llm_response_raw=raw_text,
                        llm_usage=usage,
                        action_type="hold",
                        action_params=action_params,
                        action_result=action_result,
                        latency_ms=latency_ms,
                    )
                    _write_snapshot(repo, run_id, portfolio, markets, realized_pnl_usdc=realized_to_date)
                    if buys_exhausted:
                        notes.append(
                            f"step {step_idx}: hold with buy budget exhausted — evaluation complete"
                        )
                        break
                    consecutive_holds += 1
                    last_hold_fingerprint = fingerprint
                    if consecutive_holds >= max_holds:
                        stop_code = "holds_exhausted"
                        recorded_stop = f"stopped: holds_exhausted ({consecutive_holds} holds in a row)"
                        notes.append(recorded_stop)
                        break
                    notes.append(f"step {step_idx}: hold — continuing")
                    continue
                consecutive_holds = 0
                last_hold_fingerprint = None

                if decision.action not in ("buy", "sell"):
                    action_result = {
                        "status": "rejected",
                        "reason": f"action '{decision.action}' not supported (buy/sell/hold)",
                    }
                    repo.write_step(
                        run_id,
                        step_idx=step_idx,
                        observation=observation,
                        prompt=prompt.stored(),
                        llm_response_raw=raw_text,
                        llm_usage=usage,
                        action_type=decision.action,
                        action_params=action_params,
                        action_result=action_result,
                        latency_ms=latency_ms,
                    )
                    _write_snapshot(repo, run_id, portfolio, markets, realized_pnl_usdc=realized_to_date)
                    notes.append(f"step {step_idx}: {decision.action} not supported — skipping")
                    continue

                market = _market_by_id(markets, decision.market_address or "")
                data_age_s = (datetime.now(timezone.utc) - observed_at).total_seconds()
                if market is None:
                    action_type = "hold"
                    action_result = {
                        "status": "rejected",
                        "reason": "model chose a market not in the observed set",
                    }
                elif decision.action == "buy" and data_age_s > MAX_DECISION_DATA_AGE_S:
                    action_type = "hold"
                    action_result = {
                        "status": "rejected",
                        "reason": (
                            f"decision used market data fetched {int(data_age_s)}s ago "
                            f"(limit {MAX_DECISION_DATA_AGE_S}s); not placed, re-observing"
                        ),
                        "policy_code": "stale_data",
                    }
                elif decision.action == "sell":
                    held_shares = portfolio.position_shares(
                        market.id, decision.outcome_idx or 0
                    )
                    spot = spot_price(market, decision.outcome_idx or 0) or 0.0
                    mark = held_shares * spot if spot > 0 else 0.0
                    rr = (
                        risk.enforce_sell(
                            decision,
                            config,
                            held_shares=held_shares,
                            position_mark_usdc=mark,
                            sells_done=sells_done,
                        )
                        if _market_is_open(market)
                        else risk.RiskResult(
                            approved=False,
                            reason="this market has closed; a position can't be sold until it resolves",
                            code="market_not_open",
                        )
                    )
                    if not rr.approved:
                        action_result = {
                            "status": "rejected",
                            "reason": rr.reason,
                            "policy_code": rr.code,
                        }
                        stop_after_policy_rejection = rr.code == "max_sells"
                        trade_row = {
                            "market_address": market.id,
                            "market_question": market.question,
                            "outcome_idx": decision.outcome_idx,
                            "outcome_label": _outcome_label(market, decision.outcome_idx),
                            "market_url": market.market_url,
                            "side": "sell",
                            "shares": 0.0,
                            "quoted_usdc": None,
                            "fill_usdc": None,
                            "slippage_pct": config.risk.slippage_pct,
                            "mode": config.mode,
                            "simulated": config.mode == "paper",
                            "tx_hash": None,
                            "status": "rejected",
                            "error": rr.reason,
                        }
                    else:
                        fill = _execute_sell(
                            executor, client, market, decision.outcome_idx, rr
                        )
                        tx_hash = fill.tx_hash
                        action_result = {
                            "status": "filled" if fill.ok else "failed",
                            "shares": fill.shares,
                            "fill_usdc": fill.fill_usdc,
                            "quoted_usdc": fill.quoted_usdc,
                            "cost_basis_usdc": fill.cost_basis_usdc,
                            "tx_hash": fill.tx_hash,
                            "approval_tx_hash": fill.approval_tx_hash,
                            "error": fill.error,
                            "approved_size_usdc": rr.size_usdc,
                        }
                        trade_row = {
                            "market_address": market.id,
                            "market_question": market.question,
                            "outcome_idx": decision.outcome_idx,
                            "outcome_label": _outcome_label(market, decision.outcome_idx),
                            "market_url": market.market_url,
                            "side": "sell",
                            "shares": fill.shares,
                            "quoted_usdc": fill.quoted_usdc,
                            "fill_usdc": fill.fill_usdc,
                            "slippage_pct": rr.slippage_pct,
                            "mode": config.mode,
                            "simulated": fill.simulated,
                            "tx_hash": fill.tx_hash,
                            "status": "filled" if fill.ok else "failed",
                            "error": fill.error,
                        }
                        if fill.ok:
                            # Realize exit P&L immediately: fill=proceeds, payout=cost basis.
                            cost = float(fill.cost_basis_usdc or 0.0)
                            trade_row["market_settled"] = True
                            trade_row["winning_outcome_idx"] = None
                            trade_row["won"] = fill.fill_usdc >= cost
                            trade_row["payout_usdc"] = round(cost, 6)
                            realized_to_date = round(
                                realized_to_date + (fill.fill_usdc - cost), 6
                            )
                            sells_done += 1
                            label = _outcome_label(market, decision.outcome_idx)
                            mkt_desc = f'"{market.question}"' if market.question else market.id
                            oc_desc = f"outcome {decision.outcome_idx}" + (
                                f' "{label}"' if label else ""
                            )
                            notes.append(
                                f"step {step_idx}: sold {fill.shares:.4f} sh of "
                                f"{mkt_desc} {oc_desc} for "
                                f"{fill.fill_usdc:.4f} USDC"
                                + (f" tx={fill.tx_hash}" if fill.tx_hash else " (paper)")
                            )
                else:
                    closed_reason = None
                    if market.id.lower() in skipped_closed:
                        closed_reason = _closed_buy_message(market)
                    else:
                        fresh, closed_reason = _refresh_open_market(client, market)
                        if fresh is not None:
                            market = fresh
                    policy_code = "market_not_open"
                    max_hours = config.market_selection.max_hours_to_close
                    if not closed_reason and not closes_within(
                        market, datetime.now(timezone.utc), max_hours
                    ):
                        closed_reason = (
                            f"this market closes after the Max time to close window "
                            f"({max_hours}h); buy refused"
                        )
                        policy_code = "max_time_to_close"
                    if closed_reason:
                        skipped_closed.add(market.id.lower())
                        action_result = {
                            "status": "rejected",
                            "reason": closed_reason,
                            "policy_code": policy_code,
                        }
                        trade_row = {
                            "market_address": market.id,
                            "market_question": market.question,
                            "outcome_idx": decision.outcome_idx,
                            "outcome_label": _outcome_label(market, decision.outcome_idx),
                            "market_url": market.market_url,
                            "side": "buy",
                            "shares": 0.0,
                            "quoted_usdc": None,
                            "fill_usdc": None,
                            "slippage_pct": config.risk.slippage_pct,
                            "mode": config.mode,
                            "simulated": config.mode == "paper",
                            "tx_hash": None,
                            "status": "rejected",
                            "error": closed_reason,
                        }
                    else:
                        current_pos_usdc = portfolio.market_invested(market.id)
                        rr = risk.enforce(
                            decision,
                            config,
                            available_usdc=available_usdc,
                            current_position_usdc=current_pos_usdc,
                            buys_done=buys_done,
                            current_open_markets=len(portfolio.open_market_ids()),
                            target_market_is_open=market.id.lower() in portfolio.open_market_ids(),
                            spot_price=spot_price(market, decision.outcome_idx or 0),
                            edge_threshold=scaffold.edge_threshold(),
                        )
                        if not rr.approved:
                            action_result = {
                                "status": "rejected",
                                "reason": rr.reason,
                                "policy_code": rr.code,
                            }
                            # Only caps that block every market end the evaluation.
                            # position_full is per-market: other markets may have room,
                            # and a sell here frees this one.
                            stop_after_policy_rejection = rr.code in {
                                "max_buys",
                                "max_open_markets",
                                "insufficient_funds",
                            }
                            trade_row = {
                                "market_address": market.id,
                                "market_question": market.question,
                                "outcome_idx": decision.outcome_idx,
                                "outcome_label": _outcome_label(market, decision.outcome_idx),
                                "market_url": market.market_url,
                                "side": "buy",
                                "shares": 0.0,
                                "quoted_usdc": None,
                                "fill_usdc": None,
                                "slippage_pct": config.risk.slippage_pct,
                                "mode": config.mode,
                                "simulated": config.mode == "paper",
                                "tx_hash": None,
                                "status": "rejected",
                                "error": rr.reason,
                            }
                        else:
                            fill = _execute_buy(
                                executor, client, market, decision.outcome_idx, rr
                            )
                            tx_hash = fill.tx_hash
                            if not fill.ok and _is_market_not_open_error(fill.error):
                                skipped_closed.add(market.id.lower())
                                closed_reason = _closed_buy_message(market)
                                action_result = {
                                    "status": "rejected",
                                    "reason": closed_reason,
                                    "policy_code": "market_not_open",
                                }
                                trade_row = {
                                    "market_address": market.id,
                                    "market_question": market.question,
                                    "outcome_idx": decision.outcome_idx,
                                    "outcome_label": _outcome_label(market, decision.outcome_idx),
                                    "market_url": market.market_url,
                                    "side": "buy",
                                    "shares": 0.0,
                                    "quoted_usdc": None,
                                    "fill_usdc": None,
                                    "slippage_pct": config.risk.slippage_pct,
                                    "mode": config.mode,
                                    "simulated": config.mode == "paper",
                                    "tx_hash": None,
                                    "status": "rejected",
                                    "error": closed_reason,
                                }
                            else:
                                action_result = {
                                    "status": "filled" if fill.ok else "failed",
                                    "shares": fill.shares,
                                    "fill_usdc": fill.fill_usdc,
                                    "quoted_usdc": fill.quoted_usdc,
                                    "tx_hash": fill.tx_hash,
                                    "approval_tx_hash": fill.approval_tx_hash,
                                    "error": fill.error,
                                    "approved_size_usdc": rr.size_usdc,
                                }
                                trade_row = {
                                    "market_address": market.id,
                                    "market_question": market.question,
                                    "outcome_idx": decision.outcome_idx,
                                    "outcome_label": _outcome_label(market, decision.outcome_idx),
                                    "market_url": market.market_url,
                                    "side": "buy",
                                    "shares": fill.shares,
                                    "quoted_usdc": fill.quoted_usdc,
                                    "fill_usdc": fill.fill_usdc,
                                    "slippage_pct": rr.slippage_pct,
                                    "mode": config.mode,
                                    "simulated": fill.simulated,
                                    "tx_hash": fill.tx_hash,
                                    "status": "filled" if fill.ok else "failed",
                                    "error": fill.error,
                                }
                                if fill.ok:
                                    buys_done += 1
                                    label = _outcome_label(market, decision.outcome_idx)
                                    mkt_desc = f'"{market.question}"' if market.question else market.id
                                    oc_desc = f"outcome {decision.outcome_idx}" + (
                                        f' "{label}"' if label else ""
                                    )
                                    notes.append(
                                        f"step {step_idx}: bought {fill.shares:.4f} sh of "
                                        f"{mkt_desc} {oc_desc} for "
                                        f"{fill.fill_usdc:.4f} USDC"
                                        + (f" tx={fill.tx_hash}" if fill.tx_hash else " (paper)")
                                    )

                repo.write_step(
                    run_id,
                    step_idx=step_idx,
                    observation=observation,
                    prompt=prompt.stored(),
                    llm_response_raw=raw_text,
                    llm_usage=usage,
                    action_type=action_type,
                    action_params=action_params,
                    action_result=action_result,
                    tx_hash=tx_hash,
                    latency_ms=latency_ms,
                    trade=trade_row,
                )
                _write_snapshot(repo, run_id, portfolio, markets, realized_pnl_usdc=realized_to_date)
                if stop_after_policy_rejection:
                    notes.append(
                        f"step {step_idx}: non-retryable policy rejection "
                        f"({action_result.get('policy_code')}) — evaluation complete"
                    )
                    break
                if action_result.get("status") == "rejected":
                    consecutive_rejections += 1
                elif trade_row is not None and trade_row.get("status") == "filled":
                    consecutive_rejections = 0
                if consecutive_rejections >= MAX_CONSECUTIVE_REJECTIONS:
                    notes.append(
                        f"stopped: {consecutive_rejections} consecutive rejected actions "
                        f"(last: {action_result.get('policy_code') or 'rejected'}) — "
                        "the agent is not making progress this evaluation"
                    )
                    break
        except StopRecorded as e:
            notes.append(f"stopped: order refused, {e} (no trade placed)")
            status = "stopped"
        except LLMAuthError as e:
            err = f"LLM provider rejected the API key: {e}"
            repo.finalize_run(run_id, "failed", error=err)
            notes.append(f"run failed — {err}")
            return RunResult(
                run_id, "failed", config.mode, buys_done + sells_done, None, notes=notes, error=err
            )
        except LLMRateLimitError as e:
            # The LLM provider throttled us (429) past the client's retries. This is
            # transient, not a real fault: record the wake as failed but label it clearly so
            # a continuous agent surfaces "rate-limited, will retry" rather than a buried crash.
            err = f"LLM provider rate-limited the request (429): {e}"
            repo.finalize_run(run_id, "failed", error=err)
            notes.append(f"run skipped — {err} (transient; retries on the next wake)")
            return RunResult(
                run_id, "failed", config.mode, buys_done + sells_done, None, notes=notes, error=err
            )
        except Exception as e:  # noqa: BLE001 — a crashed run must leave a consistent record
            err = f"{type(e).__name__}: {e}"
            repo.finalize_run(run_id, "failed", error=err)
            notes.append(f"run failed: {err}")
            return RunResult(
                run_id, "failed", config.mode, buys_done + sells_done, None, notes=notes, error=err
            )

        if interrupted and buys_done + sells_done == 0:
            repo.finalize_run(run_id, "failed", error=interrupted)
            notes.append(f"run failed — {interrupted}")
            return RunResult(
                run_id, "failed", config.mode, 0, None, notes=notes, error=interrupted
            )

        # FINALIZE
        final_pnl: Optional[float] = None
        if config.mode == "paper":
            try:
                final_pnl = pnl.finalize_paper_pnl(client, portfolio)
            except Exception as e:  # noqa: BLE001 — end-of-run mark is auxiliary
                notes.append(f"final PnL estimate skipped: {type(e).__name__}: {e}")
        fills_done = buys_done + sells_done
        if interrupted:
            notes.append(
                f"run interrupted — {interrupted} (transient; {fills_done} filled trade(s) retained)"
            )
        repo.finalize_run(run_id, status, pnl=final_pnl, stop_reason=recorded_stop)

        export_path: Optional[str] = None
        if config.logging.export_jsonl:
            out = Path(config.logging.sqlite_path).parent / "exports" / f"{run_id}.jsonl"
            export_path = str(repo.export_jsonl(run_id, out))

        return RunResult(
            run_id, status, config.mode, fills_done, final_pnl, export_path, notes,
            holds_positions=bool(portfolio.open_market_ids()),
            stop_code=stop_code,
            spend_usd=round(guard.spent, 6),
        )
    finally:
        if owns_client:
            client.close()


def _seed_paper_portfolio(
    repo: Repository,
    config: HarnessConfig,
    portfolio: VirtualPortfolio,
    *,
    current_run_id: str,
) -> None:
    """Replay a paper agent's prior store-derived cash + open positions onto a fresh
    VirtualPortfolio so a continuous agent's equity carries across wakes (each wake is a
    new run). A first-ever run finds no prior trades and is left untouched (cash =
    starting capital, no positions). Best-effort: replay must never
    block a run."""
    try:
        prior = [
            t.model_dump()
            for t in repo.get_agent_trades(
                config.agent.name,
                status="filled",
                settled=None,
                mode="paper",
                network=config.network,
            )
            if t.run_id != current_run_id
        ]
        if not prior:
            return
        cash, _realized, positions = reconstruct_portfolio_state(prior, portfolio.starting_cash)
        portfolio.cash = cash
        for (mkt, idx), pos in positions.items():
            portfolio.positions[(mkt, idx)] = {"shares": pos["shares"], "cost": pos["cost_usdc"]}
            portfolio.invested[mkt] = portfolio.invested.get(mkt, 0.0) + pos["cost_usdc"]
    except Exception as e:  # noqa: BLE001 — replay is auxiliary, never fatal
        logger.warning(
            "paper portfolio replay failed for %s: %s: %s",
            config.agent.name, type(e).__name__, e,
        )


def _seed_live_portfolio(
    repo: Repository,
    config: HarnessConfig,
    portfolio: VirtualPortfolio,
    *,
    wallet_address: str,
) -> None:
    """Seed a live run with this agent's positions on this network and signer.

    Scoping all four dimensions matters: an agent name can be reused by paper tests,
    across testnet/mainnet, or against another wallet. Mixing any of those histories
    makes the prompt claim the agent holds shares it cannot actually sell.

    Cash is deliberately NOT set — the chain (`health.token`) is the source of truth
    for spendable USDC; only cost basis/attribution comes from the store. Best-effort:
    seeding must never block a run.
    """
    try:
        trades = [
            t.model_dump()
            for t in repo.get_agent_trades(
                config.agent.name,
                status="filled",
                settled=None,
                mode="live",
                network=config.network,
                wallet_address=wallet_address,
            )
        ]
        for (mkt, idx), pos in open_positions_from_trades(trades).items():
            # `mkt` is already lowercased by open_positions_from_trades; VirtualPortfolio
            # keys are lowercase too, so a raw `market.id` lookup later resolves it.
            portfolio.positions[(mkt, idx)] = {"shares": pos["shares"], "cost": pos["cost_usdc"]}
            portfolio.invested[mkt] = portfolio.invested.get(mkt, 0.0) + pos["cost_usdc"]
    except Exception as e:  # noqa: BLE001 — seeding is auxiliary, never fatal
        logger.warning(
            "live portfolio seed failed for %s: %s: %s",
            config.agent.name, type(e).__name__, e,
        )


# Research younger than this is shown again in the prompt, so the model does not repeat
# the same searches for a market whose price has not moved (#105).
RESEARCH_REUSE_HOURS = 6
RESEARCH_ITEMS_SHOWN = 4
# A price within this many probability points of the price at research time is "unchanged".
RESEARCH_PRICE_TOLERANCE = 0.02


def _prior_research(repo: Repository, config: HarnessConfig) -> dict[str, dict[str, Any]]:
    """Per market (lowercased id): the evidence this agent last recorded for it and the
    prices it saw then. Best-effort: reuse must never block a run."""
    try:
        since = datetime.now(timezone.utc) - timedelta(hours=RESEARCH_REUSE_HOURS)
        out: dict[str, dict[str, Any]] = {}
        for ts, params in repo.recent_decisions(
            config.agent.name, network=config.network, mode=config.mode, since=since
        ):
            market = (params.get("market_address") or "").lower()
            evidence = params.get("evidence") or []
            if not market or not evidence or market in out:
                continue
            out[market] = {
                "at": ts.isoformat(timespec="seconds"),
                "spot_prices": params.get("spot_prices"),
                "evidence": [
                    {k: str(e.get(k))[:200] for k in ("claim", "value", "source_url", "as_of")}
                    for e in evidence[:RESEARCH_ITEMS_SHOWN]
                    if isinstance(e, dict)
                ],
            }
        return out
    except Exception as e:  # noqa: BLE001 — research reuse is auxiliary, never fatal
        logger.warning("prior research skipped for %s: %s: %s", config.agent.name, type(e).__name__, e)
        return {}


def _research_view(found: Optional[dict[str, Any]], spot: Optional[list[float]]) -> Optional[dict[str, Any]]:
    if not found:
        return None
    then = found.get("spot_prices") or []
    now = spot or []
    unchanged = bool(then) and len(then) == len(now) and all(
        isinstance(a, (int, float)) and isinstance(b, (int, float))
        and abs(a - b) < RESEARCH_PRICE_TOLERANCE
        for a, b in zip(then, now)
    )
    return {"at": found["at"], "evidence": found["evidence"], "unchanged": unchanged}


def _all_researched(observation: dict[str, Any]) -> bool:
    """True when every market the model could act on was already researched at the price
    it has now, so a search this step would only repeat one."""
    actionable = [m for m in observation["markets"] if m["buy_allowed"] or m["position"]]
    return bool(actionable) and all(
        (m.get("prior_research") or {}).get("unchanged") for m in actionable
    )


RECENT_TRADES_SHOWN = 5
_REASONING_CHARS = 400


def _trade_memory(
    repo: Repository, config: HarnessConfig, wallet_address: str
) -> tuple[dict[tuple[str, int], dict[str, Any]], list[dict[str, Any]]]:
    """The agent's own fills, fed back into the prompt (#49): its last few trades with
    the reasoning it gave, and per held (market, outcome) when it last bought and why,
    so a later step or wake can revisit that thesis (#50). Same scoping as the portfolio
    seed. Best-effort: memory must never block a run."""
    try:
        trades = repo.get_agent_trades(
            config.agent.name,
            status="filled",
            mode=config.mode,
            network=config.network,
            wallet_address=wallet_address if config.mode == "live" else None,
        )
        last_buy = {
            (t.market_address.lower(), t.outcome_idx): t for t in trades if t.side == "buy"
        }
        recent = trades[-RECENT_TRADES_SHOWN:]
        steps = repo.get_steps_by_ids(
            [t.step_id for t in [*last_buy.values(), *recent] if t.step_id is not None]
        )

        def why(t: Any) -> Optional[str]:
            step = steps.get(t.step_id) if t.step_id is not None else None
            r = ((step.action_params_json or {}).get("reasoning") if step else None) or ""
            return r[:_REASONING_CHARS] or None

        entries = {
            key: {
                "last_bought_at": t.created_at.isoformat(timespec="seconds"),
                "entry_reasoning": why(t),
            }
            for key, t in last_buy.items()
        }
        recent_rows = [
            {
                "at": t.created_at.isoformat(timespec="seconds"),
                "side": t.side,
                "market_address": t.market_address,
                "question": t.market_question,
                "outcome_idx": t.outcome_idx,
                "usdc": round(t.fill_usdc or 0.0, 6),
                "price": round(t.fill_usdc / t.shares, 4) if t.fill_usdc and t.shares else None,
                "reasoning": why(t),
            }
            for t in recent
        ]
        return entries, recent_rows
    except Exception as e:  # noqa: BLE001 — memory is auxiliary, never fatal
        logger.warning("trade memory skipped for %s: %s: %s", config.agent.name, type(e).__name__, e)
        return {}, []


def _include_held_markets(
    client: DelphiClientProtocol,
    markets: list[Market],
    portfolio: VirtualPortfolio,
) -> list[Market]:
    """Append any held-but-unselected markets to the observed set so the agent always sees
    positions it holds. Held market ids come from the (seeded) portfolio; each missing one is
    fetched with prices. Best-effort: a held market that won't fetch (closed window, etc.) is
    skipped — its absence never crashes the step."""
    held = {
        mkt for (mkt, _idx), p in portfolio.positions.items() if p.get("shares", 0.0) > 0
    }
    if not held:
        return markets
    seen = {m.id.lower() for m in markets}
    extra: list[Market] = []
    for mid in held - seen:
        try:
            extra.append(client.get_market(mid, with_prices=True))
        except DelphiError as e:
            logger.debug("held market %s not observable this step: %s", mid, e)
    return markets + extra


def _write_snapshot(
    repo: Repository,
    run_id: str,
    portfolio: VirtualPortfolio,
    markets: list[Market],
    *,
    realized_pnl_usdc: float = 0.0,
) -> None:
    """Mark the live portfolio to the step's observed spot and persist an
    EquitySnapshot. Best-effort: a snapshot must never crash a trading run, but a
    persistent failure is logged (it would silently freeze the leaderboard otherwise).
    `realized_pnl_usdc` is the agent's cumulative realized P&L (computed once per run), so
    these points line up with the daemon's; held markets not in this step's observed set
    are marked by the daemon instead."""
    try:
        spot = {m.id.lower(): (m.spot_prices or []) for m in markets}
        positions = {
            (mkt.lower(), idx): {"shares": p["shares"], "cost_usdc": p["cost"]}
            for (mkt, idx), p in portfolio.positions.items()
            if p.get("shares", 0.0) > 0
        }
        val = mark_to_market(
            positions, spot, cash_usdc=portfolio.cash, realized_pnl_usdc=realized_pnl_usdc
        )
        repo.write_equity_snapshot(
            run_id,
            portfolio_value_usdc=val.portfolio_value_usdc,
            cash_usdc=val.cash_usdc,
            positions_value_usdc=val.positions_value_usdc,
            realized_pnl_usdc=val.realized_pnl_usdc,
            unrealized_pnl_usdc=val.unrealized_pnl_usdc,
        )
    except Exception as e:  # noqa: BLE001 — a snapshot is auxiliary, never fatal
        logger.warning("equity snapshot failed for run %s: %s: %s", run_id, type(e).__name__, e)


def _closes_in(market: Market, now: datetime) -> Optional[str]:
    """Time to close as "6h" / "12d", so the agent can compare markets at a glance."""
    close = market_closes_at(market)  # same anchor the closes_soon ordering ranks by
    if close is None:
        return None
    hours = (close - now).total_seconds() / 3600
    if hours <= 0:
        return "past close time"
    return f"{max(1, round(hours))}h" if hours < 48 else f"{round(hours / 24)}d"


def _build_observation(
    config: HarnessConfig,
    markets: list[Market],
    portfolio: VirtualPortfolio,
    available_usdc: float,
    scaffold: Scaffold,
    journal: str = "",
    *,
    buys_done: int = 0,
    sells_done: int = 0,
    observed_at: Optional[datetime] = None,
    references: Optional[dict[str, dict[str, Any]]] = None,
    entries: Optional[dict[tuple[str, int], dict[str, Any]]] = None,
    recent_trades: Optional[list[dict[str, Any]]] = None,
    research: Optional[dict[str, dict[str, Any]]] = None,
) -> dict[str, Any]:
    risk_cfg = config.risk
    research = research or {}
    entries = entries or {}
    observed_at = observed_at or datetime.now(timezone.utc)
    references = references or {}
    open_market_ids = portfolio.open_market_ids()
    buys_remaining = (
        None if risk_cfg.max_buys < 0 else max(0, risk_cfg.max_buys - buys_done)
    )
    sells_remaining = (
        None if risk_cfg.max_sells < 0 else max(0, risk_cfg.max_sells - sells_done)
    )
    sells_enabled = sells_remaining is None or sells_remaining > 0
    open_market_slots_remaining = (
        None
        if risk_cfg.max_open_markets < 0
        else max(0, risk_cfg.max_open_markets - len(open_market_ids))
    )
    buys_enabled = buys_remaining is None or buys_remaining > 0
    market_views = []
    for m in markets:
        market_id = m.id.lower()
        already_open = market_id in open_market_ids
        slot_available = (
            already_open
            or open_market_slots_remaining is None
            or open_market_slots_remaining > 0
        )
        position_room = max(
            0.0,
            risk_cfg.max_position_per_market_usdc - portfolio.market_invested(m.id),
        )
        priced = bool(m.spot_prices)
        # A held market stays listed after it closes, but it can't be traded until it resolves.
        market_open = _market_is_open(m)
        min_buy = risk.min_buy_usdc(config)
        buy_allowed = (
            market_open
            and priced
            and buys_enabled
            and slot_available
            and available_usdc >= min_buy
            and position_room >= min_buy
        )
        buy_block_reason = None
        if not market_open:
            buy_block_reason = "market closed"
        elif not priced:
            buy_block_reason = "no price"
        elif not buys_enabled:
            buy_block_reason = "max_buys reached for this evaluation"
        elif not slot_available:
            buy_block_reason = "max_open_markets reached; fully exit a market first"
        elif position_room < min_buy:
            buy_block_reason = "max_position_per_market_usdc reached"
        elif available_usdc < min_buy:
            buy_block_reason = "insufficient available USDC"
        positions = []
        for o in range(len(m.outcomes)):
            shares = portfolio.position_shares(m.id, o)
            if shares <= 0:
                continue
            cost = portfolio.position_cost(m.id, o)
            positions.append(
                {
                    "outcome_idx": o,
                    "shares": round(shares, 8),
                    "cost_usdc": round(cost, 6),
                    "avg_entry_price": round(cost / shares, 4),
                    **entries.get((market_id, o), {}),
                }
            )
        market_views.append(
            {
                "id": m.id,
                "question": m.question,
                "market_url": m.market_url,
                "outcomes": m.outcomes,
                "implied_probabilities": m.implied_probabilities,
                "spot_prices": m.spot_prices,
                "resolves_at": m.resolves_at,
                "closes_in": _closes_in(m, observed_at),
                "data_sources": m.data_sources,
                # Rules only matter for a market the agent can trade or holds.
                "resolution_rules": (
                    sanitize_rules(m.prompt_context) or None
                    if buy_allowed or positions
                    else None
                ),
                "position": positions or None,
                "buy_allowed": buy_allowed,
                "buy_block_reason": buy_block_reason,
                "market_open": market_open,
                "position_room_usdc": round(position_room, 6),
                "prices_as_of": observed_at.isoformat(timespec="seconds"),
                "reference_price": references.get(market_id, {"status": "missing"}),
                "prior_research": _research_view(research.get(market_id), m.spot_prices),
            }
        )
    unpriced = sum(1 for m in markets if not m.spot_prices)
    if unpriced:
        logger.warning("%d of %d markets came back without a price", unpriced, len(markets))
    return {
        "mode": config.mode,
        "observed_at": observed_at.isoformat(timespec="seconds"),
        "markets": market_views,
        "portfolio": portfolio.to_dict(),
        "budget_usdc": round(available_usdc, 6),
        "journal": journal,
        "recent_trades": recent_trades or [],
        "order_by": config.market_selection.order_by,
        "web_search": config.model.web_search,  # gates the scaffold's web-search prompt block
        "trade_permissions": {
            "buys_done": buys_done,
            "max_buys": risk_cfg.max_buys,
            "buys_remaining": buys_remaining,
            "buys_enabled": buys_enabled,
            "sells_done": sells_done,
            "max_sells": risk_cfg.max_sells,
            "sells_remaining": sells_remaining,
            "sells_enabled": sells_enabled,
            "open_markets": len(open_market_ids),
            "max_open_markets": risk_cfg.max_open_markets,
            "open_market_slots_remaining": open_market_slots_remaining,
            "slippage_pct": risk_cfg.slippage_pct,
        },
        "risk": {
            "max_trade_usdc": risk_cfg.max_trade_usdc,
            "max_position_per_market_usdc": risk_cfg.max_position_per_market_usdc,
            "max_open_markets": risk_cfg.max_open_markets,
            "max_buys": risk_cfg.max_buys,
            "max_sells": risk_cfg.max_sells,
            "edge_threshold": float(config.scaffold.params.get("edge_threshold", 0.08)),
        },
    }


def _observation_fingerprint(observation: dict[str, Any]) -> str:
    """Market set, prices, positions and trade permissions — what a new decision could
    depend on. Timestamps and live reference prices are left out: they always move."""
    return json.dumps(
        {
            "markets": sorted(
                (
                    {"id": m["id"].lower(), "spot_prices": m["spot_prices"], "position": m["position"]}
                    for m in observation["markets"]
                ),
                key=lambda m: m["id"],
            ),
            "trade_permissions": observation["trade_permissions"],
        },
        sort_keys=True,
        default=str,
    )


def _has_actionable_market(observation: dict[str, Any]) -> bool:
    """True when the model could act: a buyable market, or a priced held position it may sell."""
    sells_enabled = observation["trade_permissions"]["sells_enabled"]
    return any(
        m["buy_allowed"]
        or (sells_enabled and m["position"] and m["spot_prices"] and m.get("market_open", True))
        for m in observation["markets"]
    )


def _spot_of(observation: dict[str, Any], market_address: Optional[str]) -> Optional[list[float]]:
    for m in observation.get("markets", []):
        if m["id"].lower() == (market_address or "").lower():
            return m.get("spot_prices")
    return None


def _data_used(observation: dict[str, Any], market_address: Optional[str]) -> Optional[list[dict[str, Any]]]:
    """The prices the harness fed the model for the chosen market, as evidence-shaped
    items (claim / value / source_url / as_of), saved next to the model's own evidence."""
    view = next(
        (m for m in observation.get("markets", []) if m["id"].lower() == (market_address or "").lower()),
        None,
    )
    if view is None:
        return None
    items: list[dict[str, Any]] = []
    spot = view.get("spot_prices") or []
    for i, name in enumerate(view.get("outcomes") or []):
        if i < len(spot) and isinstance(spot[i], (int, float)):
            items.append({
                "claim": f'Delphi price, outcome {i} "{name}"',
                "value": f"{spot[i]:.4f} USDC/share",
                "source_url": view.get("market_url"),
                "as_of": view.get("prices_as_of"),
            })
    ref = view.get("reference_price") or {"status": "missing"}
    status = ref.get("status")
    if status in ("ok", "stale"):
        stale = f" (STALE, {int(ref.get('age_s') or 0) // 60} min old)" if status == "stale" else ""
        items.append({
            "claim": "reference price" + stale,
            "value": describe(ref),
            "source_url": ref.get("source"),
            "as_of": ref.get("as_of"),
        })
    else:
        why = ref.get("error") if status == "error" else "no priceable data source"
        items.append({
            "claim": "reference price",
            "value": f"not available ({why})",
            "source_url": ref.get("source"),
            "as_of": None,
        })
    return items


def _fill_caps_stop_reason(
    config: HarnessConfig,
    *,
    buys_done: int,
    sells_done: int,
    portfolio: VirtualPortfolio,
    one_shot: bool,
) -> Optional[str]:
    """Return a stop note when buy/sell fill caps leave nothing useful to do."""
    buys_capped = config.risk.max_buys >= 0 and buys_done >= config.risk.max_buys
    if buys_capped and one_shot:
        return f"completed: max_buys ({config.risk.max_buys}) reached on a one-shot run"
    sells_capped = config.risk.max_sells >= 0 and sells_done >= config.risk.max_sells
    if buys_capped and sells_capped:
        return (
            f"stopped: max_buys ({config.risk.max_buys}) and "
            f"max_sells ({config.risk.max_sells}) reached"
        )
    if buys_capped:
        has_pos = any(p.get("shares", 0) > 0 for p in portfolio.positions.values())
        if not has_pos:
            return f"stopped: max_buys ({config.risk.max_buys}) reached and book is flat"
        if sells_capped:
            return f"stopped: max_buys ({config.risk.max_buys}) reached"
    if config.risk.max_open_markets == 0 and not portfolio.open_market_ids():
        return "stopped: max_open_markets (0) permits no entries and book is flat"
    return None


def _session_caps_stop_reason(
    config: HarnessConfig,
    *,
    repo: Repository,
    session_id: Optional[str],
    wake_buys_done: int,
) -> Optional[str]:
    """End this evaluation when the continuous session's buy allowance is gone."""
    if not session_id:
        return None
    stats = repo.session_stats(session_id)
    buy_cap = config.risk.max_session_buys
    # stats includes this run's already-persisted fills; wake_buys_done covers the
    # same run before they are queried again at the top of the next step.
    if buy_cap >= 0 and max(stats["filled_buys"], float(wake_buys_done)) >= buy_cap:
        return f"stopped: max_session_buys ({buy_cap}) reached"
    return None


def _execute_buy(
    executor: PaperExecutor | LiveExecutor,
    client: DelphiClientProtocol,
    market: Market,
    outcome_idx: int,
    rr: "risk.RiskResult",
) -> Fill:
    try:
        return executor.buy(client, market, outcome_idx, rr.size_usdc, rr.slippage_pct)
    except DelphiError as e:
        return Fill(False, error=f"{e.code}: {e.message}", simulated=executor.mode == "paper")


def _execute_sell(
    executor: PaperExecutor | LiveExecutor,
    client: DelphiClientProtocol,
    market: Market,
    outcome_idx: int,
    rr: "risk.RiskResult",
) -> Fill:
    try:
        return executor.sell(client, market, outcome_idx, rr.size_usdc, rr.slippage_pct)
    except DelphiError as e:
        return Fill(False, error=f"{e.code}: {e.message}", simulated=executor.mode == "paper")
