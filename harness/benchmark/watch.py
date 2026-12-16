import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from harness.benchmark import service
from harness.benchmark.models import (
    DECIDED_PROBABILITY,
    DEFAULT_MAX_RECHECKS_PER_MARKET,
    BenchmarkContestant,
    BenchmarkRules,
    PriceReading,
)
from harness.benchmark.rounds import CLOSING_MARGIN, Round, build_states, read_live
from harness.benchmark.store import BenchmarkStore
from harness.config import HarnessConfig
from harness.delphi.client import DelphiClientProtocol, DelphiError, HttpDelphiClient
from harness.llm.base import LLMClient
from harness.settlement import parse_market_time
from harness.store.repository import Repository

"""
After the opening round: one poller per dashboard watches every running benchmark.

It reads the prices of a benchmark's open markets. When a market has moved by the
benchmark's trigger since the contestants were last shown it, the new prices are stored
as a reading and EVERY contestant is asked about that market again at that reading. The
trigger belongs to the market, never to a contestant, so nobody is woken alone and nobody
sees a price the others did not. The poller also records how markets resolved.
"""

logger = logging.getLogger(__name__)

POLL_SECONDS = 300.0
# Results are asked for on every Nth pass: a closed market can take hours to resolve.
# 6 x 300s = 30 minutes; the results page tells the user this number (fmt.ts).
RESULTS_EVERY = 6

LLMFactory = Callable[[BenchmarkContestant, HarnessConfig], LLMClient]


def moved_by(shown: list[float], current: list[float]) -> float:
    """The largest change of any outcome's probability between two readings."""
    if not shown or len(shown) != len(current):
        return 0.0
    return max(abs(a - b) for a, b in zip(shown, current))


def slot_open(
    *,
    opened_at: datetime,
    closes_at: Optional[datetime],
    recheck_times: list[datetime],
    now: datetime,
    max_rechecks: int = DEFAULT_MAX_RECHECKS_PER_MARKET,
) -> bool:
    """Whether a re-check may still happen now. The time between the opening reading and
    the close is cut into as many equal parts as re-checks are allowed, and each part may
    hold one: with two, one in each half. That spreads them over the market's life instead
    of spending them all in its first hours."""
    if len(recheck_times) >= max_rechecks:
        return False
    if closes_at is None or closes_at <= opened_at:
        return not recheck_times  # no known close: the whole time counts as the first part
    part = (closes_at - opened_at) / max_rechecks

    def part_of(t: datetime) -> int:
        return min(max_rechecks - 1, max(0, int((t - opened_at) / part)))

    return part_of(now) not in {part_of(t) for t in recheck_times}


def recheck_due(
    rules: BenchmarkRules,
    *,
    shown: list[float],
    current: list[float],
    opened_at: datetime,
    closes_at: Optional[datetime],
    recheck_times: list[datetime],
    now: datetime,
) -> bool:
    """Whether every contestant should be asked about this market again."""
    if not rules.recheck_points or not current:
        return False
    if max(current) >= DECIDED_PROBABILITY:
        return False  # decided: nothing left to forecast
    if moved_by(shown, current) < rules.recheck_points - 1e-9:
        return False
    return slot_open(
        opened_at=opened_at, closes_at=closes_at, recheck_times=recheck_times, now=now,
        max_rechecks=rules.max_rechecks_per_market,
    )


def poll_benchmark(
    benchmark_id: str,
    *,
    repo: Repository,
    live: DelphiClientProtocol,
    db_path: str,
    llm_for: Optional[LLMFactory] = None,
    now: Optional[datetime] = None,
    check_results: bool = True,
    stop_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """One pass over one benchmark that is waiting for results: record results, then
    re-ask everyone about each market whose price moved. Returns what it did."""
    store = BenchmarkStore(repo.engine)
    bench = store.get_benchmark(benchmark_id)
    out: dict[str, Any] = {"rechecked": [], "resolved_now": 0, "status": bench.status if bench else None}
    if bench is None or bench.status != "watching" or bench.money != "paper":
        return out
    now = now or datetime.now(timezone.utc)
    if check_results:
        out["resolved_now"] = service.record_results(store, bench, live, now=now)["resolved_now"]
        bench = store.get_benchmark(benchmark_id)
        assert bench is not None
        out["status"] = bench.status
    rules = bench.rules()
    if bench.status != "watching" or not rules.recheck_points:
        return out

    by_market: dict[str, list[PriceReading]] = {}
    for r in store.readings(benchmark_id):
        by_market.setdefault(r.market_address.lower(), []).append(r)
    rows = service.asked_markets(store, bench)
    recheck: Optional[Round] = None
    try:
        for row in rows:
            if stop_event is not None and stop_event.is_set():
                break
            seen = by_market.get(row.market_address.lower())
            if row.winning_outcome_idx is not None or not seen:
                continue
            closes_at = parse_market_time(row.resolves_at)
            if closes_at is not None and closes_at <= now + CLOSING_MARGIN:
                continue
            timing = {
                "opened_at": seen[0].ts,
                "closes_at": closes_at,
                "recheck_times": [r.ts for r in seen if r.kind == "recheck"],
                "now": now,
            }
            if not slot_open(**timing, max_rechecks=rules.max_rechecks_per_market):
                continue  # no price read needed: no re-check could happen now anyway
            shown, _why = read_live(live, row, now)
            if shown is None:
                continue
            if not recheck_due(
                rules,
                shown=list(seen[-1].implied_probabilities_json or []),
                current=list(shown.implied_probabilities or []),
                **timing,
            ):
                continue
            if recheck is None:
                # Built on the first market that needs it: a quiet pass costs nothing.
                recheck = Round(
                    bench, repo=repo, store=store, live=live, kind="recheck", stop_event=stop_event,
                    states=build_states(
                        bench, repo=repo, store=store, db_path=db_path, resume=True, llm_for=llm_for,
                        market_ids=[m.market_address for m in store.snapshot_markets(bench.snapshot_id)],
                    ),
                )
            # The stop could have come during the previous market's calls.
            current = store.get_benchmark(benchmark_id)
            if current is None or current.status != "watching":
                break
            reading = recheck.store_reading(shown, now)
            recheck.ask_everyone(shown, reading, markets_left=0)
            out["rechecked"].append(row.market_address)
    finally:
        if recheck is not None:
            for state in recheck.states:
                try:
                    repo.finalize_run(state.run_id, "completed")  # moves the run's end time
                except Exception:  # noqa: BLE001
                    logger.exception("benchmark %s: could not update run %s", benchmark_id, state.run_id)
    return out


def poll_all(
    *,
    repo: Repository,
    live: DelphiClientProtocol,
    db_path: str,
    llm_for: Optional[LLMFactory] = None,
    check_results: bool = True,
    stop_event: Optional[threading.Event] = None,
) -> list[dict[str, Any]]:
    """One pass over every benchmark that is waiting for results."""
    store = BenchmarkStore(repo.engine)
    watching = [b for b in store.list_benchmarks() if b.status == "watching" and b.money == "paper"]
    if not watching:
        return []
    network = live.health().network.lower()
    done: list[dict[str, Any]] = []
    for bench in watching:
        if stop_event is not None and stop_event.is_set():
            break
        if bench.network.lower() != network:
            continue  # the sidecar reads another network now: no readings, for anyone
        try:
            done.append(
                {
                    "benchmark_id": bench.benchmark_id,
                    **poll_benchmark(
                        bench.benchmark_id, repo=repo, live=live, db_path=db_path, llm_for=llm_for,
                        check_results=check_results, stop_event=stop_event,
                    ),
                }
            )
        except Exception:  # noqa: BLE001 — one benchmark must not stop the others
            logger.exception("benchmark %s: poll failed", bench.benchmark_id)
    return done


class BenchmarkLoop:
    """Daemon thread: polls running benchmarks while the dashboard is up. When the
    dashboard is down nothing is read and no contestant is asked, so everyone misses the
    same re-checks."""

    def __init__(
        self,
        *,
        db_path: str,
        sidecar_base_url: str,
        interval_s: float = POLL_SECONDS,
        llm_for: Optional[LLMFactory] = None,
    ):
        self.db_path = db_path
        self.sidecar_base_url = sidecar_base_url
        self.interval_s = interval_s
        self.llm_for = llm_for
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._passes = 0
        self.last_pass_at: Optional[float] = None
        self.last_error: Optional[str] = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="benchmark-loop", daemon=True)
        self._thread.start()
        logger.info("benchmark loop started (interval=%.0fs)", self.interval_s)

    def stop(self, *, join_timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=join_timeout)
        self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            self.one_pass()
            self._stop.wait(self.interval_s)

    def one_pass(self) -> None:
        repo = Repository.from_sqlite(self.db_path)
        client: Optional[HttpDelphiClient] = None
        try:
            if not any(b.status == "watching" for b in BenchmarkStore(repo.engine).list_benchmarks()):
                return  # nothing to watch: the sidecar is not touched
            client = HttpDelphiClient(base_url=self.sidecar_base_url, timeout=60.0)
            poll_all(
                repo=repo, live=client, db_path=self.db_path, llm_for=self.llm_for,
                check_results=self._passes % RESULTS_EVERY == 0, stop_event=self._stop,
            )
            self.last_error = None
        except DelphiError as e:
            self.last_error = f"sidecar unavailable: [{e.code}] {e.message}"  # next pass retries
        except Exception as e:  # noqa: BLE001 — the loop must outlive any one pass
            logger.exception("benchmark loop: pass failed")
            self.last_error = f"{type(e).__name__}: {e}"
        finally:
            self._passes += 1
            self.last_pass_at = time.time()
            if client is not None:
                client.close()
            repo.engine.dispose()
