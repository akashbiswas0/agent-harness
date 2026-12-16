import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from harness import risk, runner
from harness.benchmark.client import SnapshotClient
from harness.benchmark.models import (
    MAX_TOKENS,
    TEMPERATURE,
    Benchmark,
    BenchmarkContestant,
    BenchmarkForecast,
    BenchmarkRules,
    PriceReading,
    SnapshotMarket,
)
from harness.benchmark.snapshot import is_priced, market_from_row, read_prices
from harness.benchmark.store import BenchmarkStore
from harness.config import (
    AgentCfg,
    HarnessConfig,
    LoggingCfg,
    MarketSelectionCfg,
    MemoryCfg,
    ModelCfg,
    RiskCfg,
    ScaffoldCfg,
    WatchCfg,
)
from harness.delphi.client import DelphiClientProtocol, DelphiError, Market
from harness.executor import PaperExecutor, VirtualPortfolio, spot_price
from harness.llm.base import Decision, LLMAuthError, LLMClient, LLMError
from harness.reference_prices import reference_price
from harness.scaffolds import get_scaffold
from harness.scaffolds.base import Prompt, Scaffold
from harness.settlement import market_closes_at
from harness.spend import SpendGuard
from harness.store.repository import Repository

"""
The rounds of a guided benchmark.

The harness walks the snapshot one market at a time. For each market it takes one price
reading and asks every contestant about that market at the same moment, so the only things
that differ between contestants are the model and the strategy. A contestant's answer is a
probability for every outcome plus an optional bet, filled at the reading.
"""

logger = logging.getLogger(__name__)

# A market this close to its close when its turn comes is left out for everyone.
CLOSING_MARGIN = timedelta(minutes=5)
_REASONING_CHARS = 2000
# Marks a contestant's run in the runs table, so benchmark calls can be told from Trade's.
BENCHMARK_WAKE_REASON = "benchmark"


class BenchmarkError(Exception):
    """The benchmark could not start or continue (wrong network, nothing to ask about)."""


def effective_budget(rules: BenchmarkRules, market_count: int) -> float:
    """Trading budget per contestant: the set amount, or markets x largest position."""
    if rules.budget_usdc is not None:
        return rules.budget_usdc
    return round(market_count * rules.max_position_usdc, 6)


def contestant_config(
    bench: Benchmark,
    rules: BenchmarkRules,
    contestant: BenchmarkContestant,
    *,
    market_ids: list[str],
    budget: float,
    db_path: str,
) -> HarnessConfig:
    """The contestant as a `HarnessConfig`, so the risk gate, the strategy prompt and the
    spend caps are the ones Trade uses. Everything but model and archetype comes from the
    benchmark's shared rules."""
    return HarnessConfig(
        agent=AgentCfg(name=contestant.agent_name),
        network=bench.network,  # type: ignore[arg-type]
        mode="paper",
        model=ModelCfg(
            model_identifier=contestant.model_identifier,
            temperature=TEMPERATURE,
            max_tokens=MAX_TOKENS,
            web_search=rules.web_search,
            max_spend_usd=rules.spend_cap_usd,
        ),
        scaffold=ScaffoldCfg(
            archetype=contestant.archetype,
            params={"edge_threshold": rules.min_edge, "max_steps": 1},
        ),
        market_selection=MarketSelectionCfg(mode="explicit", market_ids=market_ids, order_by="liquidity"),
        risk=RiskCfg(
            max_trade_usdc=rules.max_position_usdc,
            max_position_per_market_usdc=rules.max_position_usdc,
            max_open_markets=-1,
            max_buys=-1,
            max_sells=-1,
            # Paper trades fill at the reading, so the edge is judged at that price too.
            slippage_pct=0.0,
            min_trade_usdc=min(1.0, rules.max_position_usdc),
            starting_capital_usdc=budget,
        ),
        logging=LoggingCfg(
            sqlite_path=db_path, export_jsonl=False, tags=["benchmark", bench.benchmark_id]
        ),
        # The spend cap covers the whole benchmark: every run of a contestant shares its
        # id as the session, and the session cap is summed over them.
        watch=WatchCfg(max_session_spend_usd=rules.spend_cap_usd),
        memory=MemoryCfg(enabled=False),
    )


def to_probabilities(estimates: Optional[dict[int, float]], n_outcomes: int) -> Optional[list[float]]:
    """The contestant's estimates as one probability per outcome summing to 1, or None
    when they cannot be used (missing outcomes, out of range, all zero)."""
    if not estimates or n_outcomes < 2:
        return None
    values = {i: v for i, v in estimates.items() if 0 <= i < n_outcomes}
    if any(not 0.0 <= v <= 1.0 for v in values.values()):
        return None
    if len(values) == n_outcomes - 1 and n_outcomes == 2:
        (idx, p), = values.items()
        values[1 - idx] = 1.0 - p  # a two-outcome market: the other side follows
    if len(values) != n_outcomes:
        return None
    total = sum(values.values())
    if total <= 0:
        return None
    return [round(values[i] / total, 6) for i in range(n_outcomes)]


@dataclass
class ContestantState:
    """One contestant during a round: its config, its paper book and its spend."""

    contestant: BenchmarkContestant
    config: HarnessConfig
    sell_config: HarnessConfig
    scaffold: Scaffold
    llm: LLMClient
    portfolio: VirtualPortfolio
    run_id: str
    guard: SpendGuard
    budget: float
    step_idx: int = 0
    active: bool = True
    # (market, outcome) -> when and why it was bought, shown again at a re-check.
    entries: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    # market -> what the contestant found and forecast last time.
    last: dict[str, dict[str, Any]] = field(default_factory=dict)


def replay_portfolio(budget: float, forecasts: list[BenchmarkForecast]) -> VirtualPortfolio:
    """A contestant's paper book, rebuilt from its filled bets in order."""
    portfolio = VirtualPortfolio(starting_cash=budget)
    for f in forecasts:
        if f.status != "filled" or f.outcome_idx is None:
            continue
        if f.action == "buy":
            portfolio.apply_buy(f.market_address, f.outcome_idx, f.shares, f.fill_usdc)
        elif f.action == "sell":
            portfolio.apply_sell(f.market_address, f.outcome_idx, f.shares, f.fill_usdc)
    return portfolio


def _benchmark_block(
    state: ContestantState,
    rules: BenchmarkRules,
    market: Market,
    *,
    kind: str,
    markets_left: int,
    previous: Optional[dict[str, Any]],
) -> str:
    lines = [
        "This is a benchmark. You are asked about ONE market, shown below. Every contestant "
        "is shown this market at these same prices.",
        '- Always give "estimates" for EVERY outcome of this market, also when your action is "hold".',
        f"- You may buy an outcome of this market, sell shares of it that you hold, or hold. "
        f"Use market_address {market.id}.",
        f"- Trading budget left: {max(0.0, state.portfolio.cash):.2f} USDC of {state.budget:.2f}. "
        f"Largest position in one market: {rules.max_position_usdc:.2f} USDC.",
    ]
    limit = rules.search_limit()
    if limit is not None:
        lines.append(
            f"- You may make at most {limit} web search{'' if limit == 1 else 'es'} in this call."
        )
    if kind == "opening":
        lines.append(f"- Markets still to come after this one: {markets_left}.")
    else:
        lines.append("- This is a re-check: you are asked about this market again because its price moved.")
    if previous:
        then = ", ".join(
            f'"{name}" {p:.3f}' for name, p in zip(market.outcomes, previous.get("market_probabilities") or [])
        )
        now = ", ".join(
            f'"{name}" {p:.3f}' for name, p in zip(market.outcomes, market.implied_probabilities or [])
        )
        lines.append("")
        lines.append(
            f"The price of this market has moved since you were last asked ({previous.get('at')})."
        )
        lines.append(f"- Market probabilities then: {then}")
        lines.append(f"- Market probabilities now: {now}")
        if previous.get("probabilities"):
            mine = ", ".join(
                f'"{name}" {p:.3f}' for name, p in zip(market.outcomes, previous["probabilities"])
            )
            lines.append(f"- Your estimates then: {mine}")
        if previous.get("reasoning"):
            lines.append(f"- Your reasoning then: {previous['reasoning'][:600]}")
        lines.append(
            "Look for news that explains the move. Then update your estimates and decide: "
            "buy more, sell, or hold."
        )
    return "\n".join(lines) + "\n\n"


def read_live(
    live: DelphiClientProtocol, row: SnapshotMarket, now: datetime
) -> tuple[Optional[Market], str]:
    """The snapshot's market with its live prices: the stored text, the prices of this
    moment. (None, reason) when it cannot be asked about: closed, about to close, unpriced."""
    try:
        fresh = live.get_market(row.market_address, with_prices=True)
    except DelphiError as e:
        return None, f"the market could not be read ({e.code})"
    if (fresh.status or "open").lower() != "open":
        return None, f"the market is no longer open (status {fresh.status})"
    closes_at = market_closes_at(fresh) or market_closes_at(market_from_row(row))
    if closes_at is not None and closes_at <= now + CLOSING_MARGIN:
        return None, "the market closed before its turn"
    # Prices are read against the snapshot's outcome list, so a reading always has one
    # price per outcome the contestants were told about.
    fresh.outcomes = list(row.outcomes_json or fresh.outcomes)
    if not read_prices(live, fresh) or not is_priced(fresh):
        return None, "no price could be read"
    shown = market_from_row(
        row, spot_prices=fresh.spot_prices, implied_probabilities=fresh.implied_probabilities
    )
    return shown, ""


class Round:
    """Asks every contestant about markets, one market at a time."""

    def __init__(
        self,
        bench: Benchmark,
        *,
        repo: Repository,
        store: BenchmarkStore,
        live: DelphiClientProtocol,
        states: list[ContestantState],
        kind: str,
        stop_event: Optional[threading.Event] = None,
    ):
        self.bench = bench
        self.rules = bench.rules()
        self.repo = repo
        self.store = store
        self.live = live
        self.states = states
        self.kind = kind
        self.stop_event = stop_event
        self.snapshot_client = SnapshotClient(bench.network)
        # (contestant label, reason) for every model call that returned no answer.
        self.call_failures: list[tuple[str, str]] = []

    def stopped(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    # ---------------------------------------------------------------- reading #
    def take_reading(self, row: SnapshotMarket) -> tuple[Optional[PriceReading], Optional[Market], str]:
        """One reading of one market, for everyone. (None, None, reason) when the market
        cannot be asked about: it closed, is about to close, or has no price."""
        now = datetime.now(timezone.utc)
        shown, why = read_live(self.live, row, now)
        if shown is None:
            return None, None, why
        return self.store_reading(shown, now), shown, ""

    def store_reading(self, shown: Market, now: datetime) -> PriceReading:
        """Record the prices every contestant is about to be shown for this market."""
        reading = self.store.add_reading(
            self.bench.benchmark_id,
            shown.id,
            kind=self.kind,
            spot_prices=shown.spot_prices or [],
            implied_probabilities=shown.implied_probabilities or [],
            reference=reference_price(shown, now=now),
            ts=now,
        )
        self.snapshot_client.set_market(shown)
        return reading

    # ----------------------------------------------------------------- asking #
    def ask_everyone(self, market: Market, reading: PriceReading, *, markets_left: int) -> None:
        """Every contestant answers about this market at this reading, side by side."""
        if len(self.states) == 1:
            self._ask_safely(self.states[0], market, reading, markets_left)
            return
        with ThreadPoolExecutor(max_workers=len(self.states), thread_name_prefix="bench") as pool:
            futures = [
                pool.submit(self._ask_safely, state, market, reading, markets_left)
                for state in self.states
            ]
            for f in futures:
                f.result()

    def _ask_safely(
        self, state: ContestantState, market: Market, reading: PriceReading, markets_left: int
    ) -> None:
        try:
            self._ask(state, market, reading, markets_left)
        except Exception as e:  # noqa: BLE001 — one contestant's failure must not end the round
            logger.exception("benchmark: %s failed on %s", state.contestant.label, market.id)
            self._record(
                state, market, reading, status="failed", reason=f"{type(e).__name__}: {e}"[:500]
            )

    def _record(
        self,
        state: ContestantState,
        market: Market,
        reading: PriceReading,
        *,
        status: str,
        reason: Optional[str] = None,
        **fields: Any,
    ) -> None:
        self.store.add_forecast(
            benchmark_id=self.bench.benchmark_id,
            contestant_id=state.contestant.contestant_id,
            market_address=market.id,
            reading_id=reading.reading_id,
            kind=self.kind,
            status=status,
            reason=reason,
            run_id=state.run_id,
            **fields,
        )

    def _retire(self, state: ContestantState, status: str, note: str) -> None:
        state.active = False
        state.contestant.status = status
        state.contestant.note = note
        self.store.update_contestant(state.contestant.contestant_id, status=status, note=note)

    def _ask(
        self, state: ContestantState, market: Market, reading: PriceReading, markets_left: int
    ) -> None:
        rules = self.rules
        config = state.config
        if not state.active:
            self._record(state, market, reading, status="skipped", reason=state.contestant.note)
            return
        limit = state.guard.stop()
        if limit is not None:
            self._retire(state, "capped", limit[1])
            self._record(state, market, reading, status="skipped", reason=limit[1])
            return

        market_key = market.id.lower()
        previous = state.last.get(market_key) if self.kind == "recheck" else None
        research = (
            {market_key: {k: previous[k] for k in ("at", "spot_prices", "evidence")}}
            if previous and previous.get("evidence")
            else None
        )
        observation = runner._build_observation(
            config,
            [market],
            state.portfolio,
            max(0.0, state.portfolio.cash),
            state.scaffold,
            observed_at=reading.ts,
            references={market_key: reading.reference_json or {"status": "missing"}},
            entries={k: v for k, v in state.entries.items() if k[0] == market_key},
            research=research,
        )
        observation["benchmark"] = {
            "benchmark_id": self.bench.benchmark_id,
            "kind": self.kind,
            "reading_id": reading.reading_id,
            "markets_left": markets_left,
        }
        built = state.scaffold.build_prompt(observation)
        prompt = Prompt(
            system=built.system,
            user=_benchmark_block(
                state, rules, market, kind=self.kind, markets_left=markets_left, previous=previous
            )
            + built.user,
            cache_prefix=built.cache_prefix,
        )

        search_limit = rules.search_limit()
        t0 = time.monotonic()
        try:
            decision, raw_text, usage, retried, first_raw = runner._think(
                state.scaffold,
                state.llm,
                prompt.system,
                prompt.user,
                model_identifier=state.contestant.model_identifier,
                temperature=config.model.temperature,
                max_tokens=config.model.max_tokens,
                web_search=config.model.web_search,
                web_search_max_results=config.model.web_search_max_results,
                # Results across the whole call: room for every search the rules allow.
                web_search_max_total_results=(
                    config.model.web_search_max_results * search_limit
                    if search_limit
                    else config.model.web_search_max_total_results
                ),
                web_search_max_uses=search_limit,
                cache_prefix=prompt.cache_prefix,
                on_usage=state.guard.record,
                may_retry=lambda: state.guard.stop() is None,
            )
        except LLMAuthError as e:
            # A rejected key fails every later call too: stop asking this contestant.
            self._retire(state, "failed", f"the model provider rejected the API key: {e}"[:1000])
            self._record(state, market, reading, status="failed", reason=state.contestant.note)
            self.call_failures.append((state.contestant.label, state.contestant.note or ""))
            return
        except LLMError as e:
            reason = f"model call failed: {e}"[:1000]
            self._record(state, market, reading, status="failed", reason=reason)
            self.call_failures.append((state.contestant.label, reason))
            return
        latency_ms = int((time.monotonic() - t0) * 1000)

        probabilities = to_probabilities(decision.estimates, len(market.outcomes))
        action_params: dict[str, Any] = {
            "market_address": market.id,
            "outcome_idx": decision.outcome_idx,
            "size_usdc": decision.size_usdc,
            "reasoning": decision.reasoning,
            "estimates": decision.estimates,
            "evidence": [e.model_dump() for e in decision.evidence] if decision.evidence else None,
            "official_source_checked": decision.official_source_checked,
            "data_used": runner._data_used(observation, market.id),
            "spot_prices": list(market.spot_prices or []),
            "retried_parse": retried,
            "first_parse_attempt_raw": first_raw,
        }
        outcome = self._trade(state, market, decision)
        step_id = self.repo.write_step(
            state.run_id,
            step_idx=state.step_idx,
            observation=observation,
            prompt=prompt.stored(),
            llm_response_raw=raw_text,
            llm_usage=usage,
            action_type=decision.action,
            action_params=action_params,
            action_result=outcome["result"],
            latency_ms=latency_ms,
            trade=outcome["trade"],
        )
        state.step_idx += 1
        state.last[market_key] = {
            "at": reading.ts.isoformat(timespec="seconds"),
            "spot_prices": list(market.spot_prices or []),
            "market_probabilities": list(market.implied_probabilities or []),
            "probabilities": probabilities,
            "reasoning": decision.reasoning,
            "evidence": [
                {k: str(e.get(k))[:200] for k in ("claim", "value", "source_url", "as_of")}
                for e in (action_params["evidence"] or [])[:4]
            ],
        }
        self._record(
            state,
            market,
            reading,
            status=outcome["status"],
            reason=outcome["reason"],
            probabilities_json=probabilities,
            action=decision.action,
            outcome_idx=decision.outcome_idx if decision.action in ("buy", "sell") else None,
            requested_usdc=decision.size_usdc if decision.action in ("buy", "sell") else None,
            shares=outcome["shares"],
            fill_usdc=outcome["fill_usdc"],
            fill_price=outcome["fill_price"],
            reasoning=(decision.reasoning or "")[:_REASONING_CHARS],
            step_id=step_id,
        )

    # ---------------------------------------------------------------- trading #
    def _trade(self, state: ContestantState, market: Market, decision: Decision) -> dict[str, Any]:
        """Send the decision through the risk gate and fill it at the reading. Returns the
        forecast status and the step's result and trade rows."""
        out: dict[str, Any] = {
            "status": "hold", "reason": None, "shares": 0.0, "fill_usdc": 0.0,
            "fill_price": None, "result": {"status": "hold"}, "trade": None,
        }
        if decision.action == "hold":
            return out

        def rejected(reason: str, code: str) -> dict[str, Any]:
            out.update(
                status="rejected",
                reason=reason,
                result={"status": "rejected", "reason": reason, "policy_code": code},
                trade=self._trade_row(state, market, decision, status="rejected", error=reason),
            )
            return out

        idx = decision.outcome_idx
        if (decision.market_address or "").lower() != market.id.lower():
            return rejected("the bet named a different market than the one asked about", "wrong_market")
        if idx is None or not 0 <= idx < len(market.outcomes):
            return rejected(f"outcome {idx} does not exist in this market", "bad_outcome")
        price = spot_price(market, idx)
        executor = PaperExecutor(state.portfolio)

        if decision.action == "buy":
            open_ids = state.portfolio.open_market_ids()
            rr = risk.enforce(
                decision,
                state.config,
                available_usdc=max(0.0, state.portfolio.cash),
                current_position_usdc=state.portfolio.market_invested(market.id),
                buys_done=0,
                current_open_markets=len(open_ids),
                target_market_is_open=market.id.lower() in open_ids,
                spot_price=price,
                edge_threshold=self.rules.min_edge,
            )
            if not rr.approved:
                return rejected(rr.reason or "refused by the risk gate", rr.code or "rejected")
            fill = executor.buy(self.snapshot_client, market, idx, rr.size_usdc, rr.slippage_pct)
        else:
            held = state.portfolio.position_shares(market.id, idx)
            rr = risk.enforce_sell(
                decision,
                state.sell_config,
                held_shares=held,
                position_mark_usdc=held * (price or 0.0),
                sells_done=0,
            )
            if not rr.approved:
                return rejected(rr.reason or "refused by the risk gate", rr.code or "rejected")
            fill = executor.sell(self.snapshot_client, market, idx, rr.size_usdc, rr.slippage_pct)

        if not fill.ok:
            reason = fill.error or "the fill failed"
            out.update(
                status="rejected",
                reason=reason,
                result={"status": "failed", "error": reason},
                trade=self._trade_row(state, market, decision, status="failed", error=reason),
            )
            return out

        if decision.action == "buy":
            state.entries[(market.id.lower(), idx)] = {
                "last_bought_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "entry_reasoning": (decision.reasoning or "")[:600],
            }
        out.update(
            status="filled",
            shares=fill.shares,
            fill_usdc=fill.fill_usdc,
            fill_price=price,
            result={
                "status": "filled",
                "shares": fill.shares,
                "fill_usdc": fill.fill_usdc,
                "quoted_usdc": fill.quoted_usdc,
                "approved_size_usdc": rr.size_usdc,
            },
            trade=self._trade_row(
                state, market, decision, status="filled", shares=fill.shares,
                quoted_usdc=fill.quoted_usdc, fill_usdc=fill.fill_usdc,
            ),
        )
        return out

    def _trade_row(
        self,
        state: ContestantState,
        market: Market,
        decision: Decision,
        *,
        status: str,
        shares: float = 0.0,
        quoted_usdc: Optional[float] = None,
        fill_usdc: Optional[float] = None,
        error: Optional[str] = None,
    ) -> dict[str, Any]:
        idx = decision.outcome_idx if decision.outcome_idx is not None else 0
        label = market.outcomes[idx] if 0 <= idx < len(market.outcomes) else None
        return {
            "market_address": market.id,
            "market_question": market.question,
            "outcome_idx": idx,
            "outcome_label": label,
            "market_url": market.market_url,
            "side": decision.action,
            "shares": shares,
            "quoted_usdc": quoted_usdc,
            "fill_usdc": fill_usdc,
            "slippage_pct": state.config.risk.slippage_pct,
            "mode": "paper",
            "simulated": True,
            "tx_hash": None,
            "status": status,
            "error": error,
        }


def _default_llm(contestant: BenchmarkContestant, config: HarnessConfig) -> LLMClient:
    from harness.llm.openrouter_client import client_for

    return client_for(config.model)


def restore_history(
    state: ContestantState,
    forecasts: list[BenchmarkForecast],
    readings: dict[int, PriceReading],
    repo: Repository,
) -> None:
    """Fill in what the contestant said and bought earlier, from the stored rows, so a
    re-check can show it. Needed because a re-check can come days after the opening round,
    in another process."""
    latest: dict[str, BenchmarkForecast] = {}
    for f in forecasts:
        key = f.market_address.lower()
        if f.status == "filled" and f.action == "buy" and f.outcome_idx is not None:
            state.entries[(key, f.outcome_idx)] = {
                "last_bought_at": f.created_at.isoformat(timespec="seconds"),
                "entry_reasoning": (f.reasoning or "")[:600],
            }
        if f.probabilities_json or f.reasoning:
            latest[key] = f  # an answer; a skipped or failed call leaves the earlier one
    steps = repo.get_steps_by_ids([f.step_id for f in latest.values() if f.step_id is not None])
    for key, f in latest.items():
        reading = readings.get(f.reading_id) if f.reading_id is not None else None
        step = steps.get(f.step_id) if f.step_id is not None else None
        evidence = ((step.action_params_json or {}).get("evidence") if step else None) or []
        state.last[key] = {
            "at": (reading.ts if reading else f.created_at).isoformat(timespec="seconds"),
            "spot_prices": list(reading.spot_prices_json or []) if reading else [],
            "market_probabilities": list(reading.implied_probabilities_json or []) if reading else [],
            "probabilities": f.probabilities_json,
            "reasoning": f.reasoning,
            "evidence": [
                {k: str(e.get(k))[:200] for k in ("claim", "value", "source_url", "as_of")}
                for e in evidence[:4]
                if isinstance(e, dict)
            ],
        }


def build_states(
    bench: Benchmark,
    *,
    repo: Repository,
    store: BenchmarkStore,
    market_ids: list[str],
    db_path: str,
    resume: bool = False,
    llm_for: Optional[Callable[[BenchmarkContestant, HarnessConfig], LLMClient]] = None,
) -> list[ContestantState]:
    """One state per contestant with the paper book it has built so far. A contestant has
    one run for the whole benchmark: the opening round starts it, and with `resume` a
    re-check adds its steps to that run."""
    rules = bench.rules()
    budget = effective_budget(rules, len(market_ids))
    readings = {r.reading_id: r for r in store.readings(bench.benchmark_id)} if resume else {}
    states: list[ContestantState] = []
    for contestant in store.contestants(bench.benchmark_id):
        config = contestant_config(
            bench, rules, contestant, market_ids=market_ids, budget=budget, db_path=db_path
        )
        sell_config = config.model_copy(deep=True)
        # A sell may exit a whole position, whatever it has grown to be worth.
        sell_config.risk.max_trade_usdc = float("inf")
        earlier = store.contestant_run(contestant.contestant_id) if resume else None
        if earlier is not None:
            run_id, step_idx = earlier
        else:
            run_id, step_idx = (
                repo.start_run(
                    config,
                    contestant.model_identifier,
                    starting_capital_usdc=budget,
                    # The spend cap is counted per session, and the session is the contestant.
                    session_id=contestant.contestant_id,
                    wake_reason=BENCHMARK_WAKE_REASON,
                ),
                0,
            )
        forecasts = store.forecasts(bench.benchmark_id, contestant.contestant_id)
        state = ContestantState(
            contestant=contestant,
            config=config,
            sell_config=sell_config,
            scaffold=get_scaffold(config),
            llm=(llm_for or _default_llm)(contestant, config),
            portfolio=replay_portfolio(budget, forecasts),
            run_id=run_id,
            guard=SpendGuard(
                config, repo, run_id, contestant.contestant_id, contestant.model_identifier
            ),
            budget=budget,
            step_idx=step_idx,
            active=contestant.status == "ok",
        )
        if resume:
            restore_history(state, forecasts, readings, repo)
        states.append(state)
    return states


def first_market_failure(failures: list[tuple[str, str]]) -> str:
    """Why a benchmark was stopped after its first market, for the person who started it."""
    names = ", ".join(label for label, _ in failures)
    return (
        f"Stopped after the first market: {names} could not be called, so there is nothing "
        f"to compare. Nothing more was spent. Fix it or choose another model, then start "
        f"again. Reason: {failures[0][1]}"
    )[:1500]


def run_opening_round(
    benchmark_id: str,
    *,
    repo: Repository,
    live: DelphiClientProtocol,
    db_path: str,
    llm_for: Optional[Callable[[BenchmarkContestant, HarnessConfig], LLMClient]] = None,
    stop_event: Optional[threading.Event] = None,
) -> str:
    """Ask every contestant about every market of the snapshot once. Returns the
    benchmark's status afterwards: `watching` (waiting for results) or `stopped`."""
    store = BenchmarkStore(repo.engine)
    bench = store.get_benchmark(benchmark_id)
    if bench is None:
        raise BenchmarkError(f"benchmark not found: {benchmark_id}")
    if bench.money != "paper":
        raise BenchmarkError("only paper benchmarks can run so far; test tokens and real money are not built yet")
    if bench.status != "created":
        raise BenchmarkError(f"the opening round already ran (status {bench.status})")
    rows = store.snapshot_markets(bench.snapshot_id)
    if not rows:
        raise BenchmarkError("the snapshot has no markets")

    states: list[ContestantState] = []
    status = "failed"
    error: Optional[str] = None
    try:
        health = live.health()
        if health.network.lower() != bench.network.lower():
            raise BenchmarkError(
                f"the sidecar is on '{health.network}' but this benchmark reads '{bench.network}' markets"
            )
        store.lock_snapshot(bench.snapshot_id)
        store.update_benchmark(benchmark_id, status="opening", started_at=datetime.now(timezone.utc))
        states = build_states(
            bench, repo=repo, store=store, market_ids=[r.market_address for r in rows],
            db_path=db_path, llm_for=llm_for,
        )
        if not states:
            raise BenchmarkError("the benchmark has no contestants")
        opening = Round(
            bench, repo=repo, store=store, live=live, states=states, kind="opening",
            stop_event=stop_event,
        )
        status = "watching"
        asked = 0
        for i, row in enumerate(rows):
            if opening.stopped():
                status = "stopped"
                break
            reading, market, why = opening.take_reading(row)
            if reading is None or market is None:
                store.add_dropped(benchmark_id, row, why)
                continue
            opening.ask_everyone(market, reading, markets_left=len(rows) - i - 1)
            asked += 1
            if asked == 1 and opening.call_failures:
                # A model that cannot be called on the first market (wrong key, unknown model
                # id, no credit) will not answer the others either. Stop before the rest of
                # the contestants spend on a comparison that cannot be made.
                status, error = "failed", first_market_failure(opening.call_failures)
                break
        if status == "watching" and opening.stopped():  # Stop pressed during the last market
            status = "stopped"
    except Exception as e:  # noqa: BLE001 — recorded on the benchmark, never left as "opening"
        logger.exception("benchmark %s: opening round failed", benchmark_id)
        status, error = "failed", f"{type(e).__name__}: {e}"[:1000]
    finally:
        run_status = {"watching": "completed", "stopped": "stopped"}.get(status, "failed")
        for state in states:
            try:
                repo.finalize_run(state.run_id, run_status, error=error)
            except Exception:  # noqa: BLE001
                logger.exception("benchmark %s: could not finalize run %s", benchmark_id, state.run_id)
        now = datetime.now(timezone.utc)
        fields: dict[str, Any] = {"status": status, "error": error}
        if status == "watching":
            fields["opened_at"] = now
        else:
            fields["ended_at"] = now
        store.update_benchmark(benchmark_id, **fields)
    return status
