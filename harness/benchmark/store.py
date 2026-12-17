import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy.engine import Engine
from sqlmodel import Session, func, select

from harness.benchmark.models import (
    Benchmark,
    BenchmarkContestant,
    BenchmarkForecast,
    BenchmarkRules,
    PriceReading,
    Snapshot,
    SnapshotMarket,
)
from harness.store.models import Run, Step

"""
Persistence for snapshots and benchmarks. Shares the engine (and the database file) of
the trajectory `Repository`, so a contestant's steps and trades sit beside its forecasts.
"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BenchmarkStore:
    def __init__(self, engine: Engine):
        self.engine = engine

    # ------------------------------------------------------------- snapshots #
    def create_snapshot(
        self,
        *,
        name: str,
        network: str,
        filters: dict[str, Any],
        requested_count: int,
        matched_count: int,
        unpriced_count: int,
        markets: list[dict[str, Any]],
    ) -> str:
        snapshot_id = uuid.uuid4().hex
        with Session(self.engine) as s:
            s.add(
                Snapshot(
                    snapshot_id=snapshot_id,
                    name=name,
                    network=network,
                    filters_json=filters,
                    requested_count=requested_count,
                    matched_count=matched_count,
                    unpriced_count=unpriced_count,
                )
            )
            for position, row in enumerate(markets):
                s.add(SnapshotMarket(snapshot_id=snapshot_id, position=position, **row))
            s.commit()
        return snapshot_id

    def get_snapshot(self, snapshot_id: str) -> Optional[Snapshot]:
        with Session(self.engine) as s:
            return s.get(Snapshot, snapshot_id)

    def list_snapshots(self) -> list[Snapshot]:
        with Session(self.engine) as s:
            return list(s.exec(select(Snapshot).order_by(Snapshot.created_at.desc())).all())  # type: ignore[attr-defined]

    def snapshot_markets(self, snapshot_id: str) -> list[SnapshotMarket]:
        with Session(self.engine) as s:
            return list(
                s.exec(
                    select(SnapshotMarket)
                    .where(SnapshotMarket.snapshot_id == snapshot_id)
                    .order_by(SnapshotMarket.position)  # type: ignore[arg-type]
                ).all()
            )

    def remove_snapshot_market(self, snapshot_id: str, market_address: str) -> bool:
        """Take one market out of a snapshot no benchmark has started on. False if absent."""
        with Session(self.engine) as s:
            rows = s.exec(
                select(SnapshotMarket).where(SnapshotMarket.snapshot_id == snapshot_id)
            ).all()
            hit = [r for r in rows if r.market_address.lower() == market_address.lower()]
            for r in hit:
                s.delete(r)
            s.commit()
        return bool(hit)

    def lock_snapshot(self, snapshot_id: str) -> None:
        with Session(self.engine) as s:
            snap = s.get(Snapshot, snapshot_id)
            if snap is not None and not snap.locked:
                snap.locked = True
                s.add(snap)
                s.commit()

    def set_winner(self, snapshot_id: str, market_address: str, winning_outcome_idx: int) -> None:
        with Session(self.engine) as s:
            rows = s.exec(
                select(SnapshotMarket).where(SnapshotMarket.snapshot_id == snapshot_id)
            ).all()
            for r in rows:
                if r.market_address.lower() == market_address.lower() and r.winning_outcome_idx is None:
                    r.winning_outcome_idx = winning_outcome_idx
                    r.resolved_at = _utcnow()
                    s.add(r)
            s.commit()

    # ------------------------------------------------------------ benchmarks #
    def create_benchmark(
        self,
        *,
        name: str,
        snapshot_id: str,
        network: str,
        money: str,
        rules: BenchmarkRules,
        contestants: list[dict[str, str]],
    ) -> str:
        """`contestants` are {label, model_identifier, archetype}, in display order."""
        benchmark_id = uuid.uuid4().hex
        with Session(self.engine) as s:
            s.add(
                Benchmark(
                    benchmark_id=benchmark_id,
                    name=name,
                    snapshot_id=snapshot_id,
                    network=network,
                    money=money,
                    rules_json=rules.model_dump(mode="json"),
                    dropped_json=[],
                )
            )
            for position, c in enumerate(contestants):
                s.add(
                    BenchmarkContestant(
                        contestant_id=uuid.uuid4().hex,
                        benchmark_id=benchmark_id,
                        position=position,
                        label=c["label"],
                        model_identifier=c["model_identifier"],
                        archetype=c["archetype"],
                        agent_name=f"bench-{benchmark_id[:8]}-{position + 1}",
                    )
                )
            s.commit()
        return benchmark_id

    def get_benchmark(self, benchmark_id: str) -> Optional[Benchmark]:
        with Session(self.engine) as s:
            return s.get(Benchmark, benchmark_id)

    def list_benchmarks(self) -> list[Benchmark]:
        with Session(self.engine) as s:
            return list(s.exec(select(Benchmark).order_by(Benchmark.created_at.desc())).all())  # type: ignore[attr-defined]

    def update_benchmark(self, benchmark_id: str, **fields: Any) -> None:
        with Session(self.engine) as s:
            bench = s.get(Benchmark, benchmark_id)
            if bench is None:
                raise KeyError(f"benchmark not found: {benchmark_id}")
            for key, value in fields.items():
                setattr(bench, key, value)
            s.add(bench)
            s.commit()

    def add_dropped(self, benchmark_id: str, market: SnapshotMarket, reason: str) -> None:
        with Session(self.engine) as s:
            bench = s.get(Benchmark, benchmark_id)
            if bench is None:
                return
            bench.dropped_json = list(bench.dropped_json or []) + [
                {
                    "market_address": market.market_address,
                    "question": market.question,
                    "reason": reason,
                }
            ]
            s.add(bench)
            s.commit()

    def contestants(self, benchmark_id: str) -> list[BenchmarkContestant]:
        with Session(self.engine) as s:
            return list(
                s.exec(
                    select(BenchmarkContestant)
                    .where(BenchmarkContestant.benchmark_id == benchmark_id)
                    .order_by(BenchmarkContestant.position)  # type: ignore[arg-type]
                ).all()
            )

    def update_contestant(self, contestant_id: str, **fields: Any) -> None:
        with Session(self.engine) as s:
            c = s.get(BenchmarkContestant, contestant_id)
            if c is None:
                return
            for key, value in fields.items():
                setattr(c, key, value)
            s.add(c)
            s.commit()

    # -------------------------------------------------------------- readings #
    def add_reading(
        self,
        benchmark_id: str,
        market_address: str,
        *,
        kind: str,
        spot_prices: list[float],
        implied_probabilities: list[float],
        reference: Optional[dict[str, Any]] = None,
        ts: Optional[datetime] = None,
    ) -> PriceReading:
        row = PriceReading(
            benchmark_id=benchmark_id,
            market_address=market_address,
            kind=kind,
            ts=ts or _utcnow(),
            spot_prices_json=list(spot_prices),
            implied_probabilities_json=list(implied_probabilities),
            reference_json=reference,
        )
        with Session(self.engine, expire_on_commit=False) as s:
            s.add(row)
            s.commit()
        return row

    def readings(self, benchmark_id: str) -> list[PriceReading]:
        with Session(self.engine) as s:
            return list(
                s.exec(
                    select(PriceReading)
                    .where(PriceReading.benchmark_id == benchmark_id)
                    .order_by(PriceReading.reading_id)  # type: ignore[arg-type]
                ).all()
            )

    def contestant_run(self, contestant_id: str) -> Optional[tuple[str, int]]:
        """(run id, number of steps so far) of the contestant's run, or None before its
        opening round."""
        with Session(self.engine) as s:
            run_id = s.exec(
                select(Run.run_id)
                .where(Run.session_id == contestant_id)
                .order_by(Run.started_at)  # type: ignore[arg-type]
            ).first()
            if run_id is None:
                return None
            steps = s.exec(select(func.count()).select_from(Step).where(Step.run_id == run_id)).one()
            return run_id, int(steps)

    # ------------------------------------------------------------- forecasts #
    def add_forecast(self, **fields: Any) -> BenchmarkForecast:
        row = BenchmarkForecast(**fields)
        with Session(self.engine, expire_on_commit=False) as s:
            s.add(row)
            s.commit()
        return row

    def forecasts(
        self, benchmark_id: str, contestant_id: Optional[str] = None
    ) -> list[BenchmarkForecast]:
        stmt = select(BenchmarkForecast).where(BenchmarkForecast.benchmark_id == benchmark_id)
        if contestant_id is not None:
            stmt = stmt.where(BenchmarkForecast.contestant_id == contestant_id)
        with Session(self.engine) as s:
            return list(s.exec(stmt.order_by(BenchmarkForecast.forecast_id)).all())  # type: ignore[arg-type]

    # ----------------------------------------------------------------- spend #
    def contestant_spend(self, contestant_ids: list[str]) -> dict[str, dict[str, float]]:
        """Model spend and call count per contestant, summed over its runs (a contestant's
        runs share its id as their session)."""
        out: dict[str, dict[str, float]] = {
            cid: {"spend_usd": 0.0, "model_calls": 0, "web_searches": 0} for cid in contestant_ids
        }
        if not contestant_ids:
            return out
        with Session(self.engine) as s:
            runs = s.exec(select(Run).where(Run.session_id.in_(contestant_ids))).all()  # type: ignore[union-attr]
        for r in runs:
            agg = out.get(r.session_id or "")
            if agg is None:
                continue
            agg["spend_usd"] = round(agg["spend_usd"] + (r.spend_usd or 0.0), 6)
            agg["model_calls"] += r.model_calls or 0
            agg["web_searches"] += r.web_searches or 0
        return out
