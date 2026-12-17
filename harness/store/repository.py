import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import delete, func
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from harness.config import HarnessConfig
from harness.store.db import init_db, make_engine
from harness.store.models import (
    EquitySnapshot,
    MarketSettlementCheck,
    Run,
    Step,
    Trade,
    iso_utc,
)

"""
Repository = the only persistence surface the rest of the harness imports.
"""

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Repository:
    def __init__(self, engine: Engine):
        self.engine = engine
        init_db(engine)

    @classmethod
    def from_sqlite(
        cls, sqlite_path: str = "./data/harness.db", *, must_exist: bool = False
    ) -> "Repository":
        return cls(make_engine(sqlite_path, must_exist=must_exist))

    # ------------------------------------------------------------------ runs #
    def start_run(
        self,
        config: HarnessConfig,
        model_identifier: str,
        wallet_address: Optional[str] = None,
        starting_capital_usdc: Optional[float] = None,
        session_id: Optional[str] = None,
        wake_reason: Optional[str] = None,
        cycle_idx: Optional[int] = None,
    ) -> str:
        run_id = uuid.uuid4().hex
        run = Run(
            run_id=run_id,
            agent_name=config.agent.name,
            archetype=config.scaffold.archetype,
            model_identifier=model_identifier,
            network=config.network,
            mode=config.mode,
            wallet_address=wallet_address,
            config_json=config.canonical_dict(),
            config_hash=config.config_hash(),
            status="running",
            started_at=_utcnow(),
            starting_capital_usdc=starting_capital_usdc,
            tags_json=list(config.logging.tags),
            session_id=session_id,
            wake_reason=wake_reason,
            cycle_idx=cycle_idx,
        )
        with Session(self.engine) as s:
            s.add(run)
            s.commit()
        return run_id

    def session_stats(self, session_id: str) -> dict[str, float]:
        """Return the filled-buy count for a continuous session."""
        empty = {"filled_buys": 0.0}
        if not session_id:
            return empty
        with Session(self.engine) as s:
            runs = s.exec(select(Run).where(Run.session_id == session_id)).all()
            run_ids = [r.run_id for r in runs]
            if not run_ids:
                return empty
            trades = list(
                s.exec(
                    select(Trade).where(
                        Trade.run_id.in_(run_ids),  # type: ignore[attr-defined]
                        Trade.status == "filled",
                        Trade.side == "buy",
                    )
                ).all()
            )
        return {"filled_buys": float(len(trades))}

    def add_run_usage(self, run_id: str, usage: Optional[dict[str, Any]]) -> None:
        """Add one model call to the run's running totals (spend, calls, searches, tokens)."""
        from harness.metrics import usage_cost, usage_counts

        counts = usage_counts(usage)
        with Session(self.engine) as s:
            run = s.get(Run, run_id)
            if run is None:
                return
            run.spend_usd = round((run.spend_usd or 0.0) + (usage_cost(usage) or 0.0), 6)
            run.model_calls = (run.model_calls or 0) + 1
            for key, value in counts.items():
                setattr(run, key, (getattr(run, key) or 0) + value)
            s.add(run)
            s.commit()

    def session_spend(self, session_id: Optional[str]) -> float:
        """Model spend of every evaluation in a continuous session so far."""
        if not session_id:
            return 0.0
        with Session(self.engine) as s:
            total = s.exec(
                select(func.coalesce(func.sum(Run.spend_usd), 0.0)).where(
                    Run.session_id == session_id
                )
            ).one()
        return float(total or 0.0)

    def spend_since(self, since: datetime) -> float:
        """Model spend of every run that started at or after `since`, across all agents.
        Other processes on the same database are included."""
        with Session(self.engine) as s:
            total = s.exec(
                select(func.coalesce(func.sum(Run.spend_usd), 0.0)).where(Run.started_at >= since)
            ).one()
        return float(total or 0.0)

    def recent_call_costs(self, model_identifier: str, *, limit: int = 200) -> list[float]:
        """Reported cost of this model's latest decision calls, newest first: the basis of
        the launch estimate (#108). Read from the steps, so it also covers runs from before
        spend was kept on the run row."""
        from harness.metrics import usage_cost

        with Session(self.engine) as s:
            rows = s.exec(
                select(Step.llm_usage_json)
                .join(Run, Run.run_id == Step.run_id)  # type: ignore[arg-type]
                .where(Run.model_identifier == model_identifier)
                .order_by(Step.step_id.desc())  # type: ignore[union-attr]
                .limit(limit)
            ).all()
        costs = [usage_cost(u) for u in rows]
        return [c for c in costs if c]

    def recent_decisions(
        self, agent_name: str, *, network: str, mode: str, since: datetime, limit: int = 60
    ) -> list[tuple[datetime, dict[str, Any]]]:
        """(time, action params) of this agent's latest decisions since `since`, newest
        first: what it already researched, for reuse in the next prompt (#105)."""
        with Session(self.engine) as s:
            rows = s.exec(
                select(Step.timestamp, Step.action_params_json)
                .join(Run, Run.run_id == Step.run_id)  # type: ignore[arg-type]
                .where(
                    Run.agent_name == agent_name,
                    Run.network == network,
                    Run.mode == mode,
                    Step.timestamp >= since,
                )
                .order_by(Step.step_id.desc())  # type: ignore[union-attr]
                .limit(limit)
            ).all()
        return [(ts, params or {}) for ts, params in rows]

    def finalize_run(
        self,
        run_id: str,
        status: str,
        pnl: Optional[float] = None,
        error: Optional[str] = None,
        stop_reason: Optional[str] = None,
    ) -> None:
        with Session(self.engine) as s:
            run = s.get(Run, run_id)
            if run is None:
                raise KeyError(f"run not found: {run_id}")
            run.status = status
            run.ended_at = _utcnow()
            if pnl is not None:
                run.final_pnl_usdc = pnl
            if error is not None:
                run.error = error
            if stop_reason is not None:
                run.stop_reason = stop_reason
            s.add(run)
            s.commit()

    # ----------------------------------------------------------------- steps #
    def write_step(
        self,
        run_id: str,
        *,
        step_idx: int,
        observation: Optional[dict[str, Any]] = None,
        prompt: Optional[dict[str, Any]] = None,
        llm_response_raw: Optional[str] = None,
        llm_usage: Optional[dict[str, Any]] = None,
        action_type: str = "hold",
        action_params: Optional[dict[str, Any]] = None,
        action_result: Optional[dict[str, Any]] = None,
        tx_hash: Optional[str] = None,
        latency_ms: Optional[int] = None,
        trade: Optional[dict[str, Any]] = None,
    ) -> int:
        """Persist one step (and an optional linked trade) atomically."""
        with Session(self.engine) as s:
            step = Step(
                run_id=run_id,
                step_idx=step_idx,
                timestamp=_utcnow(),
                observation_json=observation,
                prompt_json=prompt,
                llm_response_raw=llm_response_raw,
                llm_usage_json=llm_usage,
                action_type=action_type,
                action_params_json=action_params,
                action_result_json=action_result,
                tx_hash=tx_hash,
                latency_ms=latency_ms,
            )
            s.add(step)
            s.flush()  # assigns step.step_id
            step_id = step.step_id
            if trade is not None:
                s.add(Trade(run_id=run_id, step_id=step_id, **trade))
            s.commit()
        assert step_id is not None
        return step_id

    # ------------------------------------------------------------ retrieval #
    def get_run_status(self, run_id: str) -> Optional[str]:
        with Session(self.engine) as s:
            run = s.get(Run, run_id)
            return run.status if run is not None else None

    def list_runs(self) -> list[Run]:
        """All runs, newest first — used by `report --by-config`."""
        with Session(self.engine) as s:
            return list(s.exec(select(Run).order_by(Run.started_at.desc())).all())

    def reset_all(self) -> None:
        """Delete every trajectory row (steps, trades, equity snapshots, runs) — a full
        competition wipe. The schema (and the engine) survive; only the data goes, so the
        leaderboard empties and `list_runs()` reports nothing. Children first, runs last."""
        with Session(self.engine) as s:
            for model in (Step, Trade, EquitySnapshot, Run):
                s.exec(delete(model))
            s.commit()

    def recent_activity(
        self,
        *,
        limit: int = 80,
        since_id: Optional[int] = None,
        within_seconds: Optional[int] = 43_200,
    ) -> list[tuple[Step, Run]]:
        """Most-recent steps across ALL runs (newest first), each paired with its run.

        `step_id` is a global autoincrement key, so it both orders activity across the
        whole fleet and doubles as an incremental cursor (`since_id`) for cheap polling.
        Powers the dashboard's collective activity feed.
        """
        with Session(self.engine) as s:
            stmt = select(Step, Run).join(Run, Step.run_id == Run.run_id)
            if since_id is not None:
                stmt = stmt.where(Step.step_id > since_id)
            if within_seconds is not None:
                cutoff = _utcnow() - timedelta(seconds=within_seconds)
                stmt = stmt.where(Step.timestamp >= cutoff)
            stmt = stmt.order_by(Step.step_id.desc()).limit(limit)
            return [(step, run) for step, run in s.exec(stmt).all()]

    def trades_by_step_ids(self, step_ids: list[int]) -> dict[int, Trade]:
        """The trade row each step wrote (at most one per step), keyed by step_id."""
        ids = [i for i in step_ids if i is not None]
        if not ids:
            return {}
        with Session(self.engine) as s:
            rows = s.exec(select(Trade).where(Trade.step_id.in_(ids))).all()  # type: ignore[union-attr]
            return {t.step_id: t for t in rows if t.step_id is not None}

    def get_trades_for_run(self, run_id: str) -> list[Trade]:
        """Trades for a run (light; no steps) — used to compute per-config stats."""
        with Session(self.engine) as s:
            return list(
                s.exec(select(Trade).where(Trade.run_id == run_id).order_by(Trade.trade_id)).all()
            )

    def any_run_for_config(self, config_hash: str) -> Optional[Run]:
        with Session(self.engine) as s:
            return s.exec(select(Run).where(Run.config_hash == config_hash).limit(1)).first()

    def last_run_by_config(self) -> dict[str, datetime]:
        """config_hash -> the start time of that config's most recent run, in one query."""
        with Session(self.engine) as s:
            rows = s.exec(
                select(Run.config_hash, func.max(Run.started_at)).group_by(Run.config_hash)
            ).all()
        return {h: started for h, started in rows if h and started is not None}

    def trades_for_config(self, config_hash: str) -> list[Trade]:
        """Every trade belonging to runs of one config, oldest first."""
        with Session(self.engine) as s:
            return list(
                s.exec(
                    select(Trade)
                    .join(Run, Trade.run_id == Run.run_id)  # type: ignore[arg-type]
                    .where(Run.config_hash == config_hash)
                    .order_by(Trade.trade_id)
                ).all()
            )

    def set_run_llm_usage(self, run_id: str, usage: dict[str, Any]) -> None:
        with Session(self.engine) as s:
            run = s.get(Run, run_id)
            if run is not None:
                run.llm_usage_json = usage
                s.add(run)
                s.commit()

    def llm_usage_rows_for_config(self, config_hash: str) -> list[dict[str, Any]]:
        """Just the usage-bearing columns of every run and step of one config, for summing
        model spend across wakes without loading observations."""
        with Session(self.engine) as s:
            runs = s.exec(
                select(Run.llm_usage_json).where(Run.config_hash == config_hash)
            ).all()
            steps = s.exec(
                select(Step.llm_usage_json, Step.action_params_json)
                .join(Run, Step.run_id == Run.run_id)  # type: ignore[arg-type]
                .where(Run.config_hash == config_hash)
            ).all()
        return [{"llm_usage_json": u} for u in runs] + [
            {"llm_usage_json": u, "action_params_json": p} for u, p in steps
        ]

    def steps_by_ids(self, step_ids: list[int]) -> list[Step]:
        """Steps by primary key. Used to score settled trades without loading every wake."""
        if not step_ids:
            return []
        with Session(self.engine) as s:
            return list(s.exec(select(Step).where(Step.step_id.in_(step_ids))).all())  # type: ignore[attr-defined]

    def recent_steps_for_config(
        self, config_hash: str, *, limit: int
    ) -> list[tuple[Step, Run]]:
        """Newest decisions for one config, across every wake."""
        with Session(self.engine) as s:
            stmt = (
                select(Step, Run)
                .join(Run, Step.run_id == Run.run_id)  # type: ignore[arg-type]
                .where(Run.config_hash == config_hash)
                .order_by(Step.step_id.desc())  # type: ignore[attr-defined]
                .limit(limit)
            )
            return [(step, run) for step, run in s.exec(stmt).all()]

    def count_steps_for_config(self, config_hash: str) -> int:
        with Session(self.engine) as s:
            rows = s.exec(
                select(Step.step_id)
                .join(Run, Step.run_id == Run.run_id)  # type: ignore[arg-type]
                .where(Run.config_hash == config_hash)
            ).all()
            return len(rows)

    def latest_equity_for_config(self, config_hash: str) -> Optional[EquitySnapshot]:
        """Newest mark across every wake of a config. Live runs often leave final_pnl empty."""
        with Session(self.engine) as s:
            return s.exec(
                select(EquitySnapshot)
                .join(Run, EquitySnapshot.run_id == Run.run_id)  # type: ignore[arg-type]
                .where(Run.config_hash == config_hash)
                .order_by(EquitySnapshot.ts.desc(), EquitySnapshot.id.desc())
            ).first()

    # --------------------------------------------------- equity snapshots #
    def write_equity_snapshot(
        self,
        run_id: str,
        *,
        portfolio_value_usdc: float,
        cash_usdc: float,
        positions_value_usdc: float,
        realized_pnl_usdc: float,
        unrealized_pnl_usdc: float,
        ts: Optional[datetime] = None,
    ) -> int:
        """Persist one mark-to-market portfolio snapshot for a run."""
        with Session(self.engine) as s:
            snap = EquitySnapshot(
                run_id=run_id,
                ts=ts or _utcnow(),
                portfolio_value_usdc=portfolio_value_usdc,
                cash_usdc=cash_usdc,
                positions_value_usdc=positions_value_usdc,
                realized_pnl_usdc=realized_pnl_usdc,
                unrealized_pnl_usdc=unrealized_pnl_usdc,
            )
            s.add(snap)
            s.flush()
            snap_id = snap.id
            s.commit()
        assert snap_id is not None
        return snap_id

    def get_equity_series(self, run_id: str) -> list[dict[str, Any]]:
        """A run's equity snapshots, oldest first (the chart's time series)."""
        with Session(self.engine) as s:
            rows = s.exec(
                select(EquitySnapshot)
                .where(EquitySnapshot.run_id == run_id)
                .order_by(EquitySnapshot.ts, EquitySnapshot.id)
            ).all()
            # SQLite drops tzinfo on read, so model_dump would emit an offset-less
            # `ts` that the chart's `new Date(ts)` misreads as local time. Re-stamp
            # it as the UTC it was written in.
            out: list[dict[str, Any]] = []
            for r in rows:
                d = r.model_dump(mode="json")
                d["ts"] = iso_utc(r.ts)
                out.append(d)
            return out

    def get_latest_equity_snapshot(self, run_id: str) -> Optional[EquitySnapshot]:
        """A run's most recent equity snapshot (None if it has none) — lets the daemon
        skip writing an identical point when nothing moved (bounds snapshot growth)."""
        with Session(self.engine) as s:
            return s.exec(
                select(EquitySnapshot)
                .where(EquitySnapshot.run_id == run_id)
                .order_by(EquitySnapshot.ts.desc(), EquitySnapshot.id.desc())
            ).first()

    def get_trajectory(self, run_id: str) -> dict[str, Any]:
        with Session(self.engine) as s:
            run = s.get(Run, run_id)
            if run is None:
                raise KeyError(f"run not found: {run_id}")
            steps = s.exec(
                select(Step).where(Step.run_id == run_id).order_by(Step.step_idx)
            ).all()
            trades = s.exec(
                select(Trade).where(Trade.run_id == run_id).order_by(Trade.trade_id)
            ).all()
            return {
                "run": run.model_dump(mode="json"),
                "steps": [st.model_dump(mode="json") for st in steps],
                "trades": [t.model_dump(mode="json") for t in trades],
            }

    # ---------------------------------------------------- learning / memory #
    def get_agent_trades(
        self,
        agent_name: str,
        *,
        status: Optional[str] = "filled",
        settled: Optional[bool] = None,
        mode: Optional[str] = None,
        network: Optional[str] = None,
        wallet_address: Optional[str] = None,
    ) -> list[Trade]:
        """Trades placed by an agent across all of its runs.

        `status` filters Trade.status (None = any). `settled` filters on the
        settlement backfill: None = no filter, False = not yet settled
        (`market_settled IS NULL`), True = settled (`market_settled IS NOT NULL`).
        `mode`, `network`, and `wallet_address` scope portfolio replay so a paper
        experiment, another chain, or another signer that reused the same agent name
        cannot masquerade as a position held by the current live wallet.
        """
        with Session(self.engine) as s:
            stmt = (
                select(Trade)
                .join(Run, Trade.run_id == Run.run_id)
                .where(Run.agent_name == agent_name)
            )
            if status is not None:
                stmt = stmt.where(Trade.status == status)
            if mode is not None:
                stmt = stmt.where(Run.mode == mode)
            if network is not None:
                stmt = stmt.where(Run.network == network)
            if wallet_address is not None:
                stmt = stmt.where(Run.wallet_address == wallet_address)
            if settled is True:
                stmt = stmt.where(Trade.market_settled.is_not(None))
            elif settled is False:
                stmt = stmt.where(Trade.market_settled.is_(None))
            return list(s.exec(stmt.order_by(Trade.created_at)).all())

    def update_trade_settlement(
        self,
        trade_id: int,
        *,
        market_settled: Optional[bool],
        winning_outcome_idx: Optional[int],
        won: Optional[bool],
        payout_usdc: Optional[float],
    ) -> None:
        """Backfill the settlement columns on a trade."""
        with Session(self.engine) as s:
            trade = s.get(Trade, trade_id)
            if trade is None:
                raise KeyError(f"trade not found: {trade_id}")
            trade.market_settled = market_settled
            trade.winning_outcome_idx = winning_outcome_idx
            trade.won = won
            trade.payout_usdc = payout_usdc
            s.add(trade)
            s.commit()

    def _unreflected_stmt(self, agent_name: str, min_fill_usdc: float):
        return (
            select(Trade)
            .join(Run, Trade.run_id == Run.run_id)
            .where(Run.agent_name == agent_name)
            .where(Trade.status == "filled")
            .where(Trade.side == "buy")
            .where(Trade.winning_outcome_idx.is_not(None))
            .where(Trade.reflected_at.is_(None))
            .where(Trade.fill_usdc >= min_fill_usdc)
        )

    def get_unreflected_trades(
        self, agent_name: str, *, min_fill_usdc: float = 0.0, limit: Optional[int] = None
    ) -> list[Trade]:
        """Resolved buys not yet fed into the agent's journal, oldest first — however
        (and by whichever process) they were settled."""
        with Session(self.engine) as s:
            stmt = self._unreflected_stmt(agent_name, min_fill_usdc).order_by(Trade.created_at)
            if limit is not None:
                stmt = stmt.limit(limit)
            return list(s.exec(stmt).all())

    def count_reflection_queue(self, agent_name: str, *, min_fill_usdc: float = 0.0) -> tuple[int, int]:
        """(reflected, waiting) counts of resolved buys for the agent's journal."""
        with Session(self.engine) as s:
            waiting = s.exec(
                select(func.count()).select_from(
                    self._unreflected_stmt(agent_name, min_fill_usdc).subquery()
                )
            ).one()
            reflected = s.exec(
                select(func.count())
                .select_from(Trade)
                .join(Run, Trade.run_id == Run.run_id)
                .where(Run.agent_name == agent_name)
                .where(Trade.reflected_at.is_not(None))
            ).one()
            return int(reflected), int(waiting)

    def trade_decision_steps(self, agent_name: str, *, limit: int = 5000) -> list[Step]:
        """The agent's newest buy/sell decisions, oldest first."""
        with Session(self.engine) as s:
            stmt = (
                select(Step)
                .join(Run, Step.run_id == Run.run_id)
                .where(Run.agent_name == agent_name)
                .where(Step.action_type.in_(("buy", "sell")))
                .order_by(Step.step_id.desc())
                .limit(limit)
            )
            return list(reversed(s.exec(stmt).all()))

    def resolved_outcomes(self, market_addresses: list[str]) -> dict[str, int]:
        """market_address (lowercased) -> winning outcome, for markets the chain has resolved."""
        wanted = {m.lower() for m in market_addresses if m}
        if not wanted:
            return {}
        with Session(self.engine) as s:
            rows = s.exec(
                select(Trade.market_address, Trade.winning_outcome_idx)
                .where(Trade.winning_outcome_idx.is_not(None))
                .where(func.lower(Trade.market_address).in_(wanted))
                .distinct()
            ).all()
        return {addr.lower(): int(widx) for addr, widx in rows}

    def mark_trades_reflected(self, trade_ids: list[int]) -> None:
        if not trade_ids:
            return
        now = datetime.now(timezone.utc)
        with Session(self.engine) as s:
            for t in s.exec(select(Trade).where(Trade.trade_id.in_(trade_ids))).all():
                t.reflected_at = now
                s.add(t)
            s.commit()

    # -------------------------------------------------------- settlement #
    def get_unsettled_trades(
        self, *, status: Optional[str] = "filled", run_id: Optional[str] = None
    ) -> list[Trade]:
        """Filled-but-unsettled trades across every agent — the settlement poller's queue.

        `get_agent_trades` answers the same question for one agent (the reflection path);
        this is the fleet-wide view, so a completed run nobody revisits still gets settled.
        """
        with Session(self.engine) as s:
            stmt = select(Trade).where(Trade.market_settled.is_(None))
            if status is not None:
                stmt = stmt.where(Trade.status == status)
            if run_id is not None:
                stmt = stmt.where(Trade.run_id == run_id)
            return list(s.exec(stmt.order_by(Trade.created_at)).all())

    def get_settlement_checks(
        self, market_addresses: Optional[list[str]] = None
    ) -> dict[str, MarketSettlementCheck]:
        """Polling state keyed by market address (missing = never checked)."""
        with Session(self.engine) as s:
            stmt = select(MarketSettlementCheck)
            if market_addresses is not None:
                if not market_addresses:
                    return {}
                stmt = stmt.where(MarketSettlementCheck.market_address.in_(market_addresses))
            return {c.market_address: c for c in s.exec(stmt).all()}

    def record_settlement_check(
        self,
        market_address: str,
        *,
        next_check_at: datetime,
        closes_at: Optional[datetime] = None,
        settled: bool = False,
        error: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> MarketSettlementCheck:
        """Upsert one market's polling state after a chain query."""
        checked_at = now or _utcnow()
        with Session(self.engine) as s:
            check = s.get(MarketSettlementCheck, market_address)
            if check is None:
                check = MarketSettlementCheck(market_address=market_address)
            check.next_check_at = next_check_at
            check.last_checked_at = checked_at
            check.checks = (check.checks or 0) + 1
            check.consecutive_errors = 0 if error is None else (check.consecutive_errors or 0) + 1
            check.last_error = error
            if closes_at is not None:
                check.closes_at = closes_at
            if settled:
                check.settled_at = checked_at
            s.add(check)
            s.commit()
            s.refresh(check)
            return check

    def get_steps_by_ids(self, step_ids: list[int]) -> dict[int, Step]:
        """Steps keyed by step_id (to recover a trade's original reasoning)."""
        ids = [i for i in step_ids if i is not None]
        if not ids:
            return {}
        with Session(self.engine) as s:
            steps = s.exec(select(Step).where(Step.step_id.in_(ids))).all()
            return {st.step_id: st for st in steps}

    # -------------------------------------------------------------- export #
    def export_jsonl(self, run_id: str, out_path: str | Path) -> Path:
        """One JSONL record per step in the shape downstream SFT/RL wants."""
        traj = self.get_trajectory(run_id)
        run = traj["run"]
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w") as f:
            for step in traj["steps"]:
                prompt = step.get("prompt_json") or {}
                messages = []
                if prompt.get("system"):
                    messages.append({"role": "system", "content": prompt["system"]})
                if prompt.get("user"):
                    messages.append({"role": "user", "content": prompt["user"]})
                if step.get("llm_response_raw"):
                    messages.append({"role": "assistant", "content": step["llm_response_raw"]})
                record = {
                    "messages": messages,
                    "tool_calls": [
                        {
                            "name": step.get("action_type"),
                            "arguments": step.get("action_params_json") or {},
                        }
                    ],
                    "action": {
                        "type": step.get("action_type"),
                        "params": step.get("action_params_json") or {},
                    },
                    "result": step.get("action_result_json") or {},
                    "metadata": {
                        "run_id": run_id,
                        "step_idx": step.get("step_idx"),
                        "model_identifier": run.get("model_identifier"),
                        "mode": run.get("mode"),
                        "network": run.get("network"),
                        "config_hash": run.get("config_hash"),
                        "tags": run.get("tags_json") or [],
                        "tx_hash": step.get("tx_hash"),
                        "latency_ms": step.get("latency_ms"),
                        "usage": step.get("llm_usage_json"),
                    },
                }
                f.write(json.dumps(record) + "\n")
        return out
