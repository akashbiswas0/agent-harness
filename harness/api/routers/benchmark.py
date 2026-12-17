import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from harness.api import sidecar
from harness.api.deps import Settings, get_settings, require_auth
from harness.benchmark import service
from harness.benchmark.models import (
    DECIDED_PROBABILITY,
    DEFAULT_MAX_POSITION_USDC,
    DEFAULT_MAX_RECHECKS_PER_MARKET,
    DEFAULT_MIN_EDGE,
    DEFAULT_SEARCHES_PER_CALL,
    DEFAULT_SPEND_CAP_USD,
    MAX_CONTESTANTS,
    MAX_MARKETS,
    MAX_RECHECKS_LIMIT,
    MAX_SEARCHES_PER_CALL,
    MAX_TOKENS,
    MIN_MARKETS,
    RECHECK_CHOICES,
    TEMPERATURE,
    Benchmark,
    BenchmarkRules,
    Snapshot,
    SnapshotMarket,
)
from harness.benchmark.rounds import effective_budget, run_opening_round
from harness.benchmark.service import (
    BenchmarkInvalid,
    BenchmarkRequest,
    ContestantSpec,
)
from harness.benchmark.snapshot import SnapshotError, SnapshotRequest, generate
from harness.benchmark.store import BenchmarkStore
from harness.config import DELPHI_CATEGORY_LABELS, max_run_spend_usd
from harness.delphi.client import DelphiClientProtocol, HttpDelphiClient
from harness.llm import openrouter_client
from harness.scaffolds.base import current_name
from harness.store.models import iso_utc
from harness.store.repository import Repository

"""
Benchmark mode: generate a snapshot of markets, run contestants on it, read the results.
"""

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/benchmarks", tags=["benchmark"])

SIDECAR_DOWN = "sidecar_down"

# Opening rounds running in this process: their stop switches and threads.
_STOPS: dict[str, threading.Event] = {}
_THREADS: dict[str, threading.Thread] = {}
_LOCK = threading.Lock()

# Replaced in tests.
_llm_for: Optional[Callable[..., Any]] = None


def _live_client(settings: Settings) -> DelphiClientProtocol:
    return HttpDelphiClient(settings.sidecar_base_url)


def _require_sidecar_up(settings: Settings) -> None:
    if not sidecar.is_healthy(settings.sidecar_base_url):
        raise HTTPException(
            status_code=409,
            headers={"X-Error-Code": SIDECAR_DOWN},
            detail="The sidecar (chain connection) isn't running, so markets can't be read. "
            "Start it in Settings, then try again.",
        )


def get_store(settings: Settings = Depends(get_settings)):
    repo = Repository.from_sqlite(settings.db_path)
    try:
        yield BenchmarkStore(repo.engine)
    finally:
        repo.engine.dispose()


# ------------------------------------------------------------------- schemas
class BenchmarkEstimateRequest(BaseModel):
    snapshot_id: Optional[str] = None
    # Used when no snapshot exists yet, so the estimate can follow the form.
    market_count: Optional[int] = Field(None, ge=1, le=MAX_MARKETS)
    contestants: list[ContestantSpec] = Field(min_length=1, max_length=MAX_CONTESTANTS)
    rules: BenchmarkRules = Field(default_factory=BenchmarkRules)


def _market_view(m: SnapshotMarket) -> dict[str, Any]:
    return {
        "market_address": m.market_address,
        "position": m.position,
        "question": m.question,
        "category": m.category,
        "outcomes": list(m.outcomes_json or []),
        "resolves_at": m.resolves_at,
        "market_url": m.market_url,
        "implied_probabilities": list(m.implied_probabilities_json or []),
        "winning_outcome_idx": m.winning_outcome_idx,
    }


def _snapshot_view(s: Snapshot, markets: Optional[list[SnapshotMarket]] = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "snapshot_id": s.snapshot_id,
        "name": s.name,
        "network": s.network,
        "created_at": iso_utc(s.created_at),
        "filters": s.filters_json or {},
        "requested_count": s.requested_count,
        "matched_count": s.matched_count,
        "unpriced_count": s.unpriced_count,
        "locked": s.locked,
    }
    if markets is not None:
        out["market_count"] = len(markets)
        out["markets"] = [_market_view(m) for m in markets]
        if len(markets) < s.requested_count:
            out["note"] = (
                f"{len(markets)} markets match these filters; you asked for {s.requested_count}."
            )
    return out


def _benchmark_view(store: BenchmarkStore, b: Benchmark) -> dict[str, Any]:
    rules = b.rules()
    markets = store.snapshot_markets(b.snapshot_id)
    dropped = list(b.dropped_json or [])
    asked = len(markets) - len(dropped)
    resolved = sum(
        1
        for m in markets
        if m.winning_outcome_idx is not None
        and m.market_address.lower() not in {str(d.get("market_address", "")).lower() for d in dropped}
    )
    return {
        "benchmark_id": b.benchmark_id,
        "name": b.name,
        "snapshot_id": b.snapshot_id,
        "network": b.network,
        "money": b.money,
        "status": b.status,
        "error": b.error,
        "created_at": iso_utc(b.created_at),
        "started_at": iso_utc(b.started_at),
        "opened_at": iso_utc(b.opened_at),
        "ended_at": iso_utc(b.ended_at),
        "rules": rules.model_dump(mode="json"),
        "budget_usdc": effective_budget(rules, len(markets)),
        "markets_total": asked,
        "markets_resolved": resolved,
        "dropped": dropped,
        "contestants": [
            {
                "contestant_id": c.contestant_id,
                "label": c.label,
                "model_identifier": c.model_identifier,
                "archetype": current_name(c.archetype),
                "status": c.status,
                "note": c.note,
                # Its run page. None until it has given its first answer.
                "run_id": (store.contestant_run(c.contestant_id) or (None,))[0],
            }
            for c in store.contestants(b.benchmark_id)
        ],
        "held_constant": {
            "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS,
            "max_rechecks_per_market": rules.rechecks_allowed(),
            "memory": False,
            "one_price_record": True,
        },
    }


def _get_benchmark(store: BenchmarkStore, benchmark_id: str) -> Benchmark:
    bench = store.get_benchmark(benchmark_id)
    if bench is None:
        raise HTTPException(status_code=404, detail=f"benchmark not found: {benchmark_id}")
    return bench


# ------------------------------------------------------------------- options
@router.get("/options")
def options() -> dict[str, Any]:
    """Choices, limits and defaults of the benchmark setup form."""
    return {
        "categories": [{"value": k, "label": v} for k, v in sorted(DELPHI_CATEGORY_LABELS.items())],
        "closes_within_hours": {"choices": [24, 72, 168], "default": 72},
        "market_count": {"min": MIN_MARKETS, "max": MAX_MARKETS, "default": 20},
        "choose_by": {"choices": ["random", "closes_soon", "liquidity"], "default": "random"},
        "decided_probability": DECIDED_PROBABILITY,
        "contestants": {"min": 1, "max": MAX_CONTESTANTS},
        "money": {"choices": ["paper"], "default": "paper", "planned": ["live"]},
        "rules": {
            "max_position_usdc": {"default": DEFAULT_MAX_POSITION_USDC},
            "min_edge": {"default": DEFAULT_MIN_EDGE},
            "recheck_points": {"choices": [None, *RECHECK_CHOICES], "default": 0.10},
            "max_rechecks_per_market": {
                "min": 1, "max": MAX_RECHECKS_LIMIT, "default": DEFAULT_MAX_RECHECKS_PER_MARKET,
            },
            "web_search": {"default": True},
            "max_searches_per_call": {
                "min": 1, "max": MAX_SEARCHES_PER_CALL, "default": DEFAULT_SEARCHES_PER_CALL,
            },
            "spend_cap_usd": {"default": DEFAULT_SPEND_CAP_USD, "max": max_run_spend_usd()},
        },
    }


# ----------------------------------------------------------------- snapshots
@router.post("/snapshots", dependencies=[Depends(require_auth)])
def generate_snapshot(
    req: SnapshotRequest,
    settings: Settings = Depends(get_settings),
    store: BenchmarkStore = Depends(get_store),
) -> dict[str, Any]:
    """Generate a snapshot: choose markets by the filters and save the list."""
    _require_sidecar_up(settings)
    client = _live_client(settings)
    try:
        snapshot_id = generate(client, store, req)
    except SnapshotError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        client.close()
    snap = store.get_snapshot(snapshot_id)
    assert snap is not None
    return _snapshot_view(snap, store.snapshot_markets(snapshot_id))


@router.get("/snapshots")
def list_snapshots(store: BenchmarkStore = Depends(get_store)) -> list[dict[str, Any]]:
    return [
        {**_snapshot_view(s), "market_count": len(store.snapshot_markets(s.snapshot_id))}
        for s in store.list_snapshots()
    ]


@router.get("/snapshots/{snapshot_id}")
def get_snapshot(snapshot_id: str, store: BenchmarkStore = Depends(get_store)) -> dict[str, Any]:
    snap = store.get_snapshot(snapshot_id)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"snapshot not found: {snapshot_id}")
    return _snapshot_view(snap, store.snapshot_markets(snapshot_id))


@router.delete(
    "/snapshots/{snapshot_id}/markets/{market_address}", dependencies=[Depends(require_auth)]
)
def remove_snapshot_market(
    snapshot_id: str, market_address: str, store: BenchmarkStore = Depends(get_store)
) -> dict[str, Any]:
    """Take one market out of a snapshot. Refused once a benchmark has started on it."""
    snap = store.get_snapshot(snapshot_id)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"snapshot not found: {snapshot_id}")
    if snap.locked:
        raise HTTPException(
            status_code=409,
            detail="a benchmark has started on this snapshot, so its markets can no longer change",
        )
    if not store.remove_snapshot_market(snapshot_id, market_address):
        raise HTTPException(status_code=404, detail=f"market not in this snapshot: {market_address}")
    return _snapshot_view(snap, store.snapshot_markets(snapshot_id))


# ---------------------------------------------------------------- benchmarks
@router.post("/estimate")
def estimate_benchmark(
    req: BenchmarkEstimateRequest, store: BenchmarkStore = Depends(get_store)
) -> dict[str, Any]:
    """Model spend of a benchmark before it starts: opening round and ceiling."""
    if req.snapshot_id is not None:
        if store.get_snapshot(req.snapshot_id) is None:
            raise HTTPException(status_code=404, detail=f"snapshot not found: {req.snapshot_id}")
        market_count = len(store.snapshot_markets(req.snapshot_id))
    elif req.market_count is not None:
        market_count = req.market_count
    else:
        raise HTTPException(status_code=422, detail="give a snapshot_id or a market_count")
    return service.estimate(
        store,
        req.rules,
        market_count,
        service.label_contestants(req.contestants),
        prices=openrouter_client.list_openrouter_prices(),
    )


@router.post("", dependencies=[Depends(require_auth)])
def start_benchmark(
    req: BenchmarkRequest,
    settings: Settings = Depends(get_settings),
    store: BenchmarkStore = Depends(get_store),
) -> dict[str, Any]:
    """Create a benchmark and start its opening round in the background."""
    try:
        market_count = service.validate_request(store, req)
    except BenchmarkInvalid as e:
        raise HTTPException(status_code=422, detail=str(e))
    cost = service.estimate(
        store,
        req.rules,
        market_count,
        req.contestants,
        prices=openrouter_client.list_openrouter_prices(),
    )
    if cost["needs_confirmation"] and not req.spend_ack:
        raise HTTPException(
            status_code=422,
            detail=(
                f"this benchmark can spend up to ${cost['ceiling_usd']:.2f} on model calls "
                f"(above ${cost['confirm_threshold_usd']:.0f}); confirm it with spend_ack"
            ),
        )
    _require_sidecar_up(settings)
    benchmark_id = service.create(store, req)
    stop = threading.Event()

    def _work() -> None:
        repo = Repository.from_sqlite(settings.db_path)
        client = _live_client(settings)
        try:
            run_opening_round(
                benchmark_id, repo=repo, live=client, db_path=settings.db_path,
                llm_for=_llm_for, stop_event=stop,
            )
        except Exception as e:  # noqa: BLE001 — never crash the server thread silently
            logger.exception("benchmark %s: opening round crashed", benchmark_id)
            try:
                BenchmarkStore(repo.engine).update_benchmark(
                    benchmark_id, status="failed", error=f"{type(e).__name__}: {e}"[:1000],
                    ended_at=datetime.now(timezone.utc),
                )
            except Exception:  # noqa: BLE001
                logger.exception("benchmark %s: could not record the failure", benchmark_id)
        finally:
            client.close()
            with _LOCK:
                _STOPS.pop(benchmark_id, None)
            if stop.is_set():  # Stop pressed after the round's own last check
                _stop_if_watching(BenchmarkStore(repo.engine), benchmark_id)
            repo.engine.dispose()

    thread = threading.Thread(target=_work, name=f"benchmark-{benchmark_id[:8]}", daemon=True)
    with _LOCK:
        _STOPS[benchmark_id] = stop
        _THREADS[benchmark_id] = thread
    thread.start()
    return _benchmark_view(store, _get_benchmark(store, benchmark_id))


@router.get("")
def list_benchmarks(store: BenchmarkStore = Depends(get_store)) -> list[dict[str, Any]]:
    return [_benchmark_view(store, b) for b in store.list_benchmarks()]


@router.get("/{benchmark_id}")
def get_benchmark(benchmark_id: str, store: BenchmarkStore = Depends(get_store)) -> dict[str, Any]:
    """One benchmark with its results: verdict, standings and the market-by-market table."""
    bench = _get_benchmark(store, benchmark_id)
    return {**_benchmark_view(store, bench), "results": service.results(store, bench)}


@router.get("/{benchmark_id}/markets/{market_address}")
def get_benchmark_market(
    benchmark_id: str, market_address: str, store: BenchmarkStore = Depends(get_store)
) -> dict[str, Any]:
    """One market of a benchmark: its price readings and what each contestant answered,
    with reasoning, opening round and re-checks in order."""
    detail = service.market_detail(store, _get_benchmark(store, benchmark_id), market_address)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"market not in this benchmark: {market_address}")
    return detail


@router.post("/{benchmark_id}/stop", dependencies=[Depends(require_auth)])
def stop_benchmark(benchmark_id: str, store: BenchmarkStore = Depends(get_store)) -> dict[str, Any]:
    """Stop a benchmark. During the opening round it stops before the next market; after
    it, the benchmark simply stops waiting for results."""
    bench = _get_benchmark(store, benchmark_id)
    with _LOCK:  # set under the lock, so the worker either sees it or has already let go
        stop = _STOPS.get(benchmark_id)
        if stop is not None:
            stop.set()
    if stop is None and bench.status in ("created", "opening", "watching"):
        store.update_benchmark(benchmark_id, status="stopped", ended_at=datetime.now(timezone.utc))
    return _benchmark_view(store, _get_benchmark(store, benchmark_id))


def _stop_if_watching(store: BenchmarkStore, benchmark_id: str) -> None:
    bench = store.get_benchmark(benchmark_id)
    if bench is not None and bench.status == "watching":
        store.update_benchmark(benchmark_id, status="stopped", ended_at=datetime.now(timezone.utc))


@router.post("/{benchmark_id}/results/check", dependencies=[Depends(require_auth)])
def check_results(
    benchmark_id: str,
    settings: Settings = Depends(get_settings),
    store: BenchmarkStore = Depends(get_store),
) -> dict[str, Any]:
    """Ask the chain now how this benchmark's closed markets came out."""
    bench = _get_benchmark(store, benchmark_id)
    _require_sidecar_up(settings)
    client = _live_client(settings)
    try:
        counts = service.record_results(store, bench, client)
    finally:
        client.close()
    return {**counts, "benchmark": _benchmark_view(store, _get_benchmark(store, benchmark_id))}


def fail_interrupted(db_path: str) -> int:
    """Mark benchmarks left mid-opening-round by an earlier process as failed. Called once
    at startup, when no opening round can be running."""
    repo = Repository.from_sqlite(db_path)
    try:
        store = BenchmarkStore(repo.engine)
        stale = [b for b in store.list_benchmarks() if b.status in ("created", "opening")]
        error = "interrupted: the dashboard stopped during the opening round"
        for b in stale:
            store.update_benchmark(
                b.benchmark_id, status="failed", error=error, ended_at=datetime.now(timezone.utc)
            )
            # The Trade side's orphan clean-up skips benchmark runs, so end them here.
            for c in store.contestants(b.benchmark_id):
                run = store.contestant_run(c.contestant_id)
                if run is not None and repo.get_run_status(run[0]) == "running":
                    repo.finalize_run(run[0], "failed", error=error)
        return len(stale)
    finally:
        repo.engine.dispose()
