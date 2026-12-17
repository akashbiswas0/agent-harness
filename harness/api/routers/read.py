from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from harness import learning, reflection
from harness.config import MemoryCfg
from harness.learning import LearningSummary
from harness.aggregation import (
    ConfigSummary,
    history_for_config,
    is_benchmark_run,
    summarize_by_config,
    with_reasoning,
)
from harness.api.deps import Settings, get_repo, get_settings
from harness.api.schemas import (
    ActivityEvent,
    AgentJournal,
    ConfigHistory,
    HealthInfo,
    RunSummary,
    SettlementStatus,
)
from harness.metrics import RunMetrics, compute_run_metrics
from harness.settlement import as_utc
from harness.store.models import iso_utc
from harness.store.repository import Repository
from harness.scaffolds.base import current_name

"""
Read-only views, served PURELY from the SQLite store
"""

router = APIRouter(tags=["read"])


@router.get("/health", response_model=HealthInfo)
def health(settings: Settings = Depends(get_settings)) -> HealthInfo:
    return HealthInfo(
        ok=True,
        db_path=settings.db_path,
        db_exists=Path(settings.db_path).exists(),
        sidecar_base_url=settings.sidecar_base_url,
        configs_dir=settings.configs_dir,
    )


@router.get("/configs", response_model=list[ConfigSummary])
def configs(repo: Repository = Depends(get_repo)) -> list[ConfigSummary]:
    """The fleet/overview grid: runs grouped by config with rolled-up stats."""
    return summarize_by_config(repo)


@router.get("/configs/{config_hash}/history", response_model=ConfigHistory)
def config_history(
    config_hash: str, repo: Repository = Depends(get_repo)
) -> ConfigHistory:
    """Metrics, recent trades, and recent decisions for every wake of one config.

    The run page opens a single wake. Continuous agents need this so that page can
    show the record the fleet row already summed.
    """
    payload = history_for_config(repo, config_hash)
    if payload is None:
        raise HTTPException(status_code=404, detail=f"no runs for config: {config_hash}")
    trades_by_step = repo.trades_by_step_ids([step.step_id for step, _ in payload["steps"]])
    return ConfigHistory(
        metrics=payload["metrics"],
        trades=payload["trades"],
        trade_count=payload["trade_count"],
        decisions=[
            ActivityEvent.from_step(step, run, trades_by_step.get(step.step_id), trim=False)
            for step, run in payload["steps"]
        ],
        step_count=payload["step_count"],
    )


def _agent_memory(agent_name: str, repo: Repository, settings: Settings) -> tuple[dict, str]:
    """(memory settings, sqlite path) from the agent's newest run; 404 if it never ran."""
    latest = next((r for r in repo.list_runs() if r.agent_name == agent_name), None)
    if latest is None:
        raise HTTPException(status_code=404, detail=f"no runs for agent: {agent_name}")
    cfg = latest.config_json or {}
    return cfg.get("memory") or {}, (cfg.get("logging") or {}).get("sqlite_path") or settings.db_path


@router.get("/agents/{agent_name}/learning", response_model=LearningSummary)
def agent_learning(
    agent_name: str,
    repo: Repository = Depends(get_repo),
    settings: Settings = Depends(get_settings),
) -> LearningSummary:
    """Process metrics: official-source use, calibration, diagnosed error categories."""
    mem, sqlite_path = _agent_memory(agent_name, repo, settings)
    path = reflection.cases_path_for(agent_name, mem.get("journal_path"), sqlite_path)
    return learning.summarize(repo, agent_name, path)


@router.get("/agents/{agent_name}/journal", response_model=AgentJournal)
def agent_journal(
    agent_name: str,
    repo: Repository = Depends(get_repo),
    settings: Settings = Depends(get_settings),
) -> AgentJournal:
    """The journal the agent's next wake will read, resolved from its newest run's config."""
    mem, sqlite_path = _agent_memory(agent_name, repo, settings)
    defaults = MemoryCfg()
    path = reflection.journal_path_for(agent_name, mem.get("journal_path"), sqlite_path)
    try:
        text = path.read_text()
        updated_at = iso_utc(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
    except FileNotFoundError:
        text, updated_at = "", None
    min_fill = float(mem.get("min_trade_usdc", defaults.min_trade_usdc))
    reflected, waiting = repo.count_reflection_queue(agent_name, min_fill_usdc=min_fill)
    return AgentJournal(
        agent_name=agent_name,
        memory_enabled=bool(mem.get("enabled", defaults.enabled)),
        text=text,
        updated_at=updated_at,
        max_chars=int(mem.get("max_chars", defaults.max_chars)),
        reflected_trades=reflected,
        waiting_trades=waiting,
        batch_size=int(mem.get("max_trades_per_reflection", defaults.max_trades_per_reflection)),
    )


@router.get("/runs", response_model=list[RunSummary])
def runs(repo: Repository = Depends(get_repo)) -> list[RunSummary]:
    return [RunSummary.from_run(r) for r in repo.list_runs() if not is_benchmark_run(r)]


@router.get("/activity", response_model=list[ActivityEvent])
def activity(
    limit: int = 80, since_id: int | None = None, repo: Repository = Depends(get_repo)
) -> list[ActivityEvent]:
    """Recent decision/trade steps across ALL runs (newest first) — the Live page's
    collective activity feed, so the whole fleet is watchable without opening each run.
    `since_id` (a step_id cursor) returns only newer events for incremental polling."""
    limit = max(1, min(limit, 300))
    rows = repo.recent_activity(limit=limit, since_id=since_id)
    trades = repo.trades_by_step_ids([step.step_id for step, _ in rows])
    return [ActivityEvent.from_step(step, run, trades.get(step.step_id)) for step, run in rows]


@router.get("/settlement", response_model=SettlementStatus)
def settlement_status(
    request: Request, run_id: str | None = None, repo: Repository = Depends(get_repo)
) -> SettlementStatus:
    """What settlement is still waiting on, and when the chain gets asked next. Lets the
    UI say "pending because the market hasn't resolved yet", not just "pending"."""
    pending = repo.get_unsettled_trades(run_id=run_id)
    markets = sorted({t.market_address for t in pending})
    checks = repo.get_settlement_checks(markets)
    next_at = min((as_utc(c.next_check_at) for c in checks.values()), default=None)
    last_at = max(
        (as_utc(c.last_checked_at) for c in checks.values() if c.last_checked_at is not None),
        default=None,
    )
    return SettlementStatus(
        polling=getattr(request.app.state, "settle_loop", None) is not None,
        unsettled_trades=len(pending),
        unsettled_markets=len(markets),
        next_check_at=iso_utc(next_at),
        last_checked_at=iso_utc(last_at),
    )


@router.get("/runs/{run_id}")
def trajectory(run_id: str, repo: Repository = Depends(get_repo)) -> dict:
    """Full trajectory (run + steps + trades) for the decision drill-down.

    Store only: no sidecar calls. Asking Delphi about each of the agent's open markets
    here (paced 400ms apart by the sidecar) held the run page for seconds (#40). The
    settle loop and "Refresh settlement" keep settlement current instead.
    """
    try:
        traj = repo.get_trajectory(run_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no such run: {run_id}") from None
    with_reasoning(traj["trades"], traj["steps"])
    if isinstance(traj.get("run"), dict) and traj["run"].get("archetype"):
        traj["run"]["archetype"] = current_name(traj["run"]["archetype"])
    return traj


@router.get("/runs/{run_id}/metrics", response_model=RunMetrics)
def run_metrics(run_id: str, repo: Repository = Depends(get_repo)) -> RunMetrics:
    try:
        return compute_run_metrics(repo, run_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no such run: {run_id}") from None
