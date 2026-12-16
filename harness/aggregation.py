from typing import Any, Optional

from pydantic import BaseModel

from harness.metrics import llm_usages, metrics_from_trajectory, model_spend, realized_pnl, win_record
from harness.store.models import iso_utc
from harness.store.repository import Repository

"""
Config-level aggregation
"""


class ConfigSummary(BaseModel):
    """One row per distinct config (`config_hash`), aggregated across its runs."""

    config_hash: str
    agent_name: str
    archetype: str
    mode: str
    model_identifier: str
    runs: int
    total_trades: int          # filled trades across all runs of this config
    settled_trades: int        # of those, how many markets resolved
    won_trades: int            # of settled, how many won
    win_rate: Optional[float]  # won/settled from `metrics.win_record`, None when nothing settled
    last_pnl_usdc: Optional[float]   # cumulative settled P&L across this config's trades, not the latest run
    last_run_id: str
    last_started_at: Optional[str]   # ISO timestamp of the newest run
    last_status: str
    run_ids: list[str]


def is_benchmark_run(run: Any) -> bool:
    """A benchmark contestant's run. These are shown on the benchmark's own page, not in
    the lists of Trade agents."""
    tags = getattr(run, "tags_json", None) or []
    return bool(tags) and tags[0] == "benchmark" and (run.agent_name or "").startswith("bench-")


def summarize_by_config(repo: Repository) -> list[ConfigSummary]:
    """Group `repo.list_runs()` (newest first) by config_hash and aggregate.

    The representative row per config is the NEWEST run (runs come newest-first),
    so `last_*` fields reflect the most recent run while counts span every run.
    """
    runs = [r for r in repo.list_runs() if not is_benchmark_run(r)]  # newest first
    groups: dict[str, list] = {}
    for run in runs:
        groups.setdefault(run.config_hash, []).append(run)

    summaries: list[ConfigSummary] = []
    for chash, grp in groups.items():
        rep = grp[0]  # newest run for this config
        run_ids: list[str] = []
        filled: list = []
        for run in grp:
            run_ids.append(run.run_id)
            filled += [t for t in repo.get_trades_for_run(run.run_id) if t.status == "filled"]
        settled_rows = [t.model_dump() for t in filled if t.market_settled]
        won, settled, win_rate = win_record(filled)
        cum_pnl = realized_pnl(settled_rows) if settled_rows else None
        summaries.append(
            ConfigSummary(
                config_hash=chash,
                agent_name=rep.agent_name,
                archetype=rep.archetype,
                mode=rep.mode,
                model_identifier=rep.model_identifier,
                runs=len(grp),
                total_trades=len(filled),
                settled_trades=settled,
                won_trades=won,
                win_rate=win_rate,
                last_pnl_usdc=cum_pnl,
                last_run_id=rep.run_id,
                last_started_at=iso_utc(rep.started_at),
                last_status=rep.status,
                run_ids=run_ids,
            )
        )
    return summaries


def with_reasoning(trades: list[dict[str, Any]], steps: Any) -> list[dict[str, Any]]:
    """Copy the rationale the agent wrote for each trade's decision onto the trade row."""
    why = {s.get("step_id"): (s.get("action_params_json") or {}).get("reasoning") for s in steps}
    for t in trades:
        r = why.get(t.get("step_id"))
        t["reasoning"] = r if isinstance(r, str) else None
    return trades


def history_for_config(
    repo: Repository,
    config_hash: str,
    *,
    trade_limit: int = 80,
    step_limit: int = 60,
) -> Optional[dict]:
    """Stats, recent trades, and recent decisions for every wake of one config.

    A continuous agent stores each wake as its own run, so the newest run is often
    a short evaluation. The fleet row already sums those wakes; this is the same
    record, with the charts and the decision list the newest wake does not have.
    """
    sample = repo.any_run_for_config(config_hash)
    if sample is None:
        return None
    trade_rows = repo.trades_for_config(config_hash)
    trades = [t.model_dump(mode="json") for t in trade_rows]
    step_ids = [int(t["step_id"]) for t in trades if t.get("step_id") is not None]
    steps_by_id = {
        s.step_id: s.model_dump(mode="json")
        for s in repo.steps_by_ids(step_ids)
        if s.step_id is not None
    }
    snap = repo.latest_equity_for_config(config_hash)
    metrics = metrics_from_trajectory(
        {
            "run_id": config_hash,
            "mode": sample.mode,
            "status": sample.status,
            # Live wakes usually leave final_pnl empty. The last mark is the open book.
            "final_pnl_usdc": snap.unrealized_pnl_usdc if snap is not None else None,
        },
        trades,
        steps_by_id,
    )
    spend, unreported = model_spend(llm_usages(repo.llm_usage_rows_for_config(config_hash)))
    metrics = metrics.model_copy(update={"model_spend_usd": spend, "model_calls_unreported": unreported})
    recent_trades = with_reasoning(list(reversed(trades[-trade_limit:])), steps_by_id.values())
    recent_steps = repo.recent_steps_for_config(config_hash, limit=step_limit)
    return {
        "metrics": metrics,
        "trades": recent_trades,
        "trade_count": len(trades),
        "steps": recent_steps,
        "step_count": repo.count_steps_for_config(config_hash),
    }
