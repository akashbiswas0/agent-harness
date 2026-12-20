import os
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import yaml
from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from sqlmodel import Session, select

from harness import batch, daemon, reflection, runner, watcher
from harness.aggregation import is_benchmark_run
from harness.api import credentials, jobs, sidecar
from harness.api.deps import Settings, get_settings, require_auth
from harness.api.schemas import (
    ArchetypesResponse,
    PromptArchetypeRequest,
    PromptArchetypeResponse,
    CredentialsRequest,
    CredentialsSaveResult,
    CredentialSetting,
    CredentialSettingsRequest,
    CredentialsStatus,
    CredentialsTestRequest,
    CredentialsTestResult,
    CostEstimate,
    EstimateRequest,
    SpendSummary,
    DeleteResponse,
    FieldError,
    GenerateWalletResult,
    JobInfo,
    LaunchBatchRequest,
    LaunchRunRequest,
    LibraryConfig,
    LibraryConfigDetail,
    LibraryListResponse,
    LiquidateActionResult,
    LiquidateRequest,
    NetworksInfo,
    RedeemActionResult,
    RedeemRequest,
    SaveConfigRequest,
    SaveConfigResponse,
    SidecarStartRequest,
    SidecarStatus,
    StopAllResponse,
    StopRunResponse,
    SettleResponse,
    ValidateRequest,
    ValidateResponse,
    WatchStatus,
)
from harness.config import (
    ConfigError,
    HarnessConfig,
    assert_continuous_session_bounds,
    assert_max_steps_bounds,
    bounds,
    daily_spend_cap_usd,
    is_live_mode,
    load_config,
)
from harness.delphi import preflight
from harness.delphi.client import DelphiError, HttpDelphiClient
from harness.llm.openrouter_client import list_openrouter_models
from harness.scaffolds import REGISTRY
from harness.estimate import estimate_cost
from harness.spend import day_start
from harness.store.models import Run, iso_utc
from harness.store.repository import Repository

"""
Control plane (write): build/validate/save configs and launch/stop agents.
"""

router = APIRouter(tags=["control"])


def _field_errors(e: ValidationError) -> list[FieldError]:
    return [
        FieldError(loc=".".join(str(p) for p in err["loc"]) or "<root>", msg=err["msg"])
        for err in e.errors()
    ]


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()) or "config"


def _resolve_in_dir(configs_dir: str, name: str) -> Path:
    """Resolve `name` (stem or filename) to an existing .yaml inside `configs_dir`.

    Guards against path traversal — the resolved file must live directly in the
    directory and be a YAML config. Raises HTTPException(400/404) otherwise.
    """
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise HTTPException(status_code=400, detail=f"invalid config name: {name!r}")
    base = Path(configs_dir).resolve()
    for cand in (base / name, base / f"{name}.yaml", base / f"{name}.yml"):
        rc = cand.resolve()
        if rc.parent == base and rc.suffix in (".yaml", ".yml") and rc.is_file():
            return rc
    raise HTTPException(status_code=404, detail=f"config not found in {configs_dir}: {name}")


def _build_fleet_items(configs_dir: str, names: list[str] | None):
    """Fleet items for either a selected subset (`names`) or the whole directory."""
    if names:
        return [(p.stem, load_config(p)) for p in (_resolve_in_dir(configs_dir, n) for n in names)]
    return batch.load_fleet(configs_dir)


def _live_run_active_in_db(db_path: str) -> bool:
    """True if a live run is currently `running` per the shared DB."""
    if not Path(db_path).exists():
        return False
    repo = Repository.from_sqlite(db_path)
    try:
        return any(r.status == "running" and is_live_mode(r.mode) for r in repo.list_runs())
    finally:
        repo.engine.dispose()


def _batch_pid_log(settings: Settings) -> tuple[Path, Path]:
    data_dir = Path(settings.db_path).parent
    return data_dir / "batch.pid", data_dir / "batch.log"


def _live_marker(db_path: str) -> Path:
    """Marker recording that the current watch daemon includes a LIVE agent."""
    return Path(db_path).parent / "batch.live"


def _live_watch_active(db_path: str) -> bool:
    """True if a watch daemon started with a live agent is running.
    """
    pid_file = Path(db_path).parent / "batch.pid"
    running, _ = daemon.status(pid_file)
    return running and _live_marker(db_path).exists()


def _live_active(db_path: str) -> bool:
    return (
        jobs.has_active_live_job()
        or _live_run_active_in_db(db_path)
        or _live_watch_active(db_path)
    )


def _reject_unacked_mainnet(cfg: HarnessConfig) -> None:
    """Mirror the runner's MainnetAckError as an upfront 422 (so a direct API/fleet launch
    fails fast instead of spawning a job that errors out asynchronously)."""
    if cfg.network == "mainnet" and is_live_mode(cfg.mode) and not cfg.mainnet_ack:
        raise HTTPException(
            status_code=422,
            detail="mainnet live run requires `mainnet_ack: true` (this trades REAL money)",
        )


# Sent as `X-Error-Code` so the UI can recognise this failure without parsing the message.
SIDECAR_DOWN = "sidecar_down"


def _require_sidecar_up(settings: Settings) -> None:
    """Fail fast if the sidecar (chain connection) isn't reachable. Every run probes the
    chain at start (runner.run -> client.health()), so without the sidecar up a launch
    would spawn a job that immediately errors with a Connection-refused DelphiError. Catch
    it here and return an actionable message instead of a silent background failure. The
    `X-Error-Code` header lets the UI offer a link to Start sidecar without matching text."""
    if not sidecar.is_healthy(settings.sidecar_base_url):
        raise HTTPException(
            status_code=409,
            headers={"X-Error-Code": SIDECAR_DOWN},
            detail="The sidecar (chain connection) isn't running, so the agent can't reach "
            "the markets. Start it first on the Live page — \"Start sidecar\" under "
            "Sidecar (chain access) — then launch.",
        )


def _last_runs(db_path: str) -> dict[str, datetime]:
    """config_hash -> start of its latest run. Empty when the dashboard DB doesn't exist yet."""
    if not Path(db_path).exists():
        return {}
    repo = Repository.from_sqlite(db_path)
    try:
        return repo.last_run_by_config()
    finally:
        repo.engine.dispose()


def _active_agents(db_path: str) -> set[str]:
    """Agent names that have a run executing right now (status == 'running')."""
    if not Path(db_path).exists():
        return set()
    repo = Repository.from_sqlite(db_path)
    try:
        return {r.agent_name for r in repo.list_runs() if r.status == "running"}
    finally:
        repo.engine.dispose()


def _job_spend(db_path: str, run_ids: list[str]) -> Optional[float]:
    """Model spend of a job's runs so far, read from the run rows (updated every step)."""
    if not run_ids or not Path(db_path).exists():
        return None
    try:
        repo = Repository.from_sqlite(db_path)
        with Session(repo.engine) as s:
            rows = s.exec(select(Run.spend_usd).where(Run.run_id.in_(run_ids))).all()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 — a spend read must never break the jobs list
        return None
    return round(sum(float(v or 0.0) for v in rows), 6)


def _job_view(job: dict, active_agents: set[str], db_path: Optional[str] = None) -> dict:
    """Display status for a job: an alive watch agent reads 'idle' while sleeping
    between wakes, and 'running' only while it's actually evaluating. The stored
    registry status is left untouched (the <=1-live-trader guard depends on it)."""
    j = dict(job)
    if j.get("kind") == "watch" and j.get("status") == "running":
        j["status"] = "running" if j.get("label") in active_agents else "idle"
    if db_path is not None:
        j["spend_usd"] = _job_spend(db_path, j.get("run_ids") or [])
    return j


# --------------------------------------------------------------------------- read-ish
def _archetype_response() -> ArchetypesResponse:
    from harness.scaffolds.prompt_library import is_prompt_archetype, load_prompt_archetypes

    load_prompt_archetypes()
    return ArchetypesResponse(
        archetypes=sorted(REGISTRY),
        summaries={name: cls.summary for name, cls in sorted(REGISTRY.items())},
        custom=sorted(name for name in REGISTRY if is_prompt_archetype(name)),
        edge_defaults={
            name: float(getattr(cls, "default_edge", 0.03))
            for name, cls in REGISTRY.items()
        },
    )


@router.get("/archetypes", response_model=ArchetypesResponse)
def archetypes() -> ArchetypesResponse:
    """Registered scaffold archetypes — the config-form dropdown source of truth."""
    return _archetype_response()


@router.get("/models", response_model=list[str])
def models() -> list[str]:
    """OpenRouter model ids for the config-form model picker. [] if unreachable, and the form
    falls back to a free-text id."""
    return list_openrouter_models()


@router.get("/archetypes/{name}", response_model=PromptArchetypeResponse)
def get_archetype(name: str) -> PromptArchetypeResponse:
    """The saved prompt and edge bar for a dashboard archetype (built-ins are not editable)."""
    from harness.scaffolds.prompt_library import (
        load_prompt_archetypes,
        prompt_spec_for,
    )

    load_prompt_archetypes()
    spec = prompt_spec_for(name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"no saved archetype '{name}'")
    return PromptArchetypeResponse(
        name=spec.name,
        summary=spec.summary,
        system_prompt=spec.system_prompt,
        edge_threshold=spec.edge_threshold,
        closing_line=spec.closing_line,
        path=str((Path(os.environ.get("ARCHETYPES_DIR", "data/archetypes")) / f"{spec.name}.yaml")),
    )


@router.post(
    "/archetypes",
    response_model=PromptArchetypeResponse,
    dependencies=[Depends(require_auth)],
)
def save_archetype(req: PromptArchetypeRequest) -> PromptArchetypeResponse:
    """Create or update a prompt archetype. Markets, size, and paper/live stay on the launch form."""
    from harness.scaffolds.prompt_library import (
        PromptArchetypeError,
        PromptSpec,
        save_prompt_archetype,
    )

    try:
        path = save_prompt_archetype(
            PromptSpec(
                name=req.name,
                summary=req.summary,
                system_prompt=req.system_prompt,
                edge_threshold=req.edge_threshold,
                closing_line=req.closing_line,
            )
        )
    except PromptArchetypeError as e:
        raise HTTPException(status_code=422, detail=str(e))
    spec = prompt_spec_of(req.name)
    return PromptArchetypeResponse(
        name=spec.name,
        summary=spec.summary,
        system_prompt=spec.system_prompt,
        edge_threshold=spec.edge_threshold,
        closing_line=spec.closing_line,
        path=str(path),
    )


def prompt_spec_of(name: str):
    from harness.scaffolds.prompt_library import prompt_spec_for

    spec = prompt_spec_for(name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"no saved archetype '{name}'")
    return spec


@router.delete("/archetypes/{name}", dependencies=[Depends(require_auth)])
def delete_archetype(name: str) -> dict:
    from harness.scaffolds.prompt_library import PromptArchetypeError, delete_prompt_archetype

    try:
        delete_prompt_archetype(name)
    except PromptArchetypeError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"deleted": name}


@router.post("/configs/validate", response_model=ValidateResponse)
def validate_config(req: ValidateRequest) -> ValidateResponse:
    try:
        cfg = HarnessConfig.model_validate(req.config)
    except ValidationError as e:
        return ValidateResponse(valid=False, errors=_field_errors(e))
    return ValidateResponse(
        valid=True, config_hash=cfg.config_hash(), canonical=cfg.canonical_dict()
    )


@router.post("/configs", response_model=SaveConfigResponse, dependencies=[Depends(require_auth)])
def save_config(
    req: SaveConfigRequest, settings: Settings = Depends(get_settings)
) -> SaveConfigResponse:
    """Validate + persist a config to the UI library (reusable by `run-batch`)."""
    try:
        cfg = HarnessConfig.model_validate(req.config)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=[fe.model_dump() for fe in _field_errors(e)])
    out_dir = Path(settings.configs_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{_safe_name(req.name)}.yaml"
    path.write_text(yaml.safe_dump(cfg.canonical_dict(), sort_keys=False))
    return SaveConfigResponse(name=req.name, path=str(path), config_hash=cfg.config_hash())


# --------------------------------------------------------------------------- library
@router.get("/configs/library", response_model=LibraryListResponse)
def list_library(
    settings: Settings = Depends(get_settings), dir: str | None = None
) -> LibraryListResponse:
    """List saved configs in a directory (default: the UI library) with metadata, most
    recently run first. Configs that never ran follow, by name.

    Invalid files are still listed (valid=False) so they can be deleted/fixed.
    """
    d = Path(dir or settings.configs_dir)
    out: list[LibraryConfig] = []
    last_runs = _last_runs(settings.db_path)
    if d.is_dir():
        for p in sorted(d.iterdir()):
            if p.suffix not in (".yaml", ".yml"):
                continue
            item = LibraryConfig(name=p.stem, file=p.name, path=str(p))
            try:
                cfg = load_config(p)
                item.agent_name = cfg.agent.name
                item.archetype = cfg.scaffold.archetype
                item.network = cfg.network
                item.mode = cfg.mode
                item.mainnet_ack = cfg.mainnet_ack
                item.model_identifier = cfg.model.model_identifier
                item.config_hash = cfg.config_hash()
                item.last_run_at = iso_utc(last_runs.get(item.config_hash))
            except Exception as e:  # noqa: BLE001 — a broken file should still be visible
                item.valid = False
                item.error = f"{type(e).__name__}: {e}"
            out.append(item)
    ran = sorted(
        (c for c in out if c.last_run_at), key=lambda c: last_runs[c.config_hash], reverse=True
    )
    never = sorted((c for c in out if not c.last_run_at), key=lambda c: (c.name.casefold(), c.name))
    return LibraryListResponse(dir=str(d), configs=ran + never)


@router.get("/configs/library/item", response_model=LibraryConfigDetail)
def get_library_item(
    name: str, settings: Settings = Depends(get_settings), dir: str | None = None
) -> LibraryConfigDetail:
    """The canonical config for one library entry — used to load it into the form."""
    p = _resolve_in_dir(dir or settings.configs_dir, name)
    try:
        cfg = load_config(p)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}")
    return LibraryConfigDetail(name=p.stem, config=cfg.canonical_dict())


@router.delete(
    "/configs/library/item", response_model=DeleteResponse, dependencies=[Depends(require_auth)]
)
def delete_library_item(
    name: str, settings: Settings = Depends(get_settings), dir: str | None = None
) -> DeleteResponse:
    p = _resolve_in_dir(dir or settings.configs_dir, name)
    p.unlink()
    return DeleteResponse(deleted=p.name)


def _estimate_repo(settings: Settings) -> Optional[Repository]:
    """The dashboard DB for the estimate's cost history; None before the first run."""
    if not Path(settings.db_path).exists():
        return None
    try:
        return Repository.from_sqlite(settings.db_path)
    except Exception:  # noqa: BLE001 — the estimate falls back to its default cost
        return None


@router.get("/config/bounds")
def config_bounds() -> dict[str, Any]:
    """Limits and defaults of the bounded settings (#109). The launch form reads them
    here; `harness/config.py` is where they are defined and enforced."""
    return bounds()


@router.post("/runs/estimate", response_model=CostEstimate)
def estimate_run(req: EstimateRequest, settings: Settings = Depends(get_settings)) -> CostEstimate:
    """What a launch of this config is likely to spend on model calls, and at most (#108)."""
    try:
        config = HarnessConfig.model_validate(req.config)
        return CostEstimate(
            **estimate_cost(config, continuous=req.continuous, repo=_estimate_repo(settings))
        )
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=[fe.model_dump() for fe in _field_errors(e)])
    except ConfigError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/spend", response_model=SpendSummary)
def spend_summary(settings: Settings = Depends(get_settings)) -> SpendSummary:
    """Model spend today and in the last hour across all agents, with the daily cap (#107)."""
    repo = _estimate_repo(settings)
    now = datetime.now(timezone.utc)
    return SpendSummary(
        today_usd=round(repo.spend_since(day_start(now)), 4) if repo else 0.0,
        last_hour_usd=round(repo.spend_since(now - timedelta(hours=1)), 4) if repo else 0.0,
        daily_cap_usd=daily_spend_cap_usd(),
    )


# --------------------------------------------------------------------------- launches
@router.post("/runs/launch", response_model=JobInfo, dependencies=[Depends(require_auth)])
def launch_run(req: LaunchRunRequest, settings: Settings = Depends(get_settings)) -> JobInfo:
    try:
        config = HarnessConfig.model_validate(req.config)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=[fe.model_dump() for fe in _field_errors(e)])
    _reject_unacked_mainnet(config)
    try:
        if req.continuous:
            assert_continuous_session_bounds(config)
        else:
            assert_max_steps_bounds(config)
    except ConfigError as e:
        raise HTTPException(status_code=422, detail=str(e))
    estimate = estimate_cost(config, continuous=req.continuous, repo=_estimate_repo(settings))
    if estimate["needs_confirmation"] and not req.spend_ack:
        raise HTTPException(
            status_code=422,
            detail=(
                f"this launch can spend up to ${estimate['worst_case_usd']:.2f} on model calls "
                f"(above ${estimate['confirm_threshold_usd']:.0f}); confirm it with spend_ack"
            ),
        )
    _require_sidecar_up(settings)
    config.logging.sqlite_path = settings.db_path  # launched runs land in the dashboard DB

    def _spawn() -> str:
        if req.continuous:
            # Continuous: keep a long-running watcher up (one normal run per wake).
            # In-process thread + a stop Event; the job stays "running" (so it also
            # counts toward the <=1-live-trader guard) until stopped or it errors.
            runtime = config.watch.max_runtime_seconds
            job_id = jobs.create_job(
                "watch",
                config.agent.name,
                mode=config.mode,
                status="running",
                agent_names=[config.agent.name],
                spend_cap_usd=config.watch.max_session_spend_usd,
                ends_at=(
                    (datetime.now(timezone.utc) + timedelta(seconds=runtime)).isoformat()
                    if runtime
                    else None
                ),
            )
            stop = threading.Event()
            wake = threading.Event()
            jobs.register_stop(job_id, stop)
            jobs.register_wake(job_id, wake)

            def _work() -> None:
                # Record each wake's run on the job so every decision the continuous
                # agent makes is retrievable (latest -> run_id, history -> run_ids),
                # even while it sits idle between wakes.
                def _record(cfg, **kw):
                    # Recorded at the start, so the Live page shows spend while it runs.
                    res = runner.run(
                        cfg, on_started=lambda rid: jobs.record_run(job_id, rid), **kw
                    )
                    jobs.record_run(job_id, res.run_id)
                    # Surface a throttled/failed wake on the still-alive agent (cleared by
                    # the next good wake) so a 429 isn't invisible behind the "idle" badge.
                    jobs.update_job(
                        job_id,
                        last_wake_error=res.error if res.status != "completed" else None,
                    )
                    return res

                try:
                    watcher.watch(
                        config, stop_event=stop, wake_event=wake,
                        max_cycles=req.max_cycles, run_fn=_record,
                        on_session_stop=lambda note: jobs.update_job(job_id, stop_reason=note),
                    )
                    jobs.update_job(job_id, status="completed", finished_at=jobs._now())
                except Exception as e:  # noqa: BLE001
                    jobs.update_job(
                        job_id, status="error", error=f"{type(e).__name__}: {e}",
                        finished_at=jobs._now(),
                    )

            threading.Thread(target=_work, name=f"watch-{job_id}", daemon=True).start()
            return job_id

        job_id = jobs.create_job(
            "run",
            config.agent.name,
            mode=config.mode,
            status="running",
            agent_names=[config.agent.name],
            spend_cap_usd=config.model.max_spend_usd,
        )
        stop = threading.Event()
        jobs.register_stop(job_id, stop)

        def _work() -> None:
            try:
                def _on_started(run_id: str) -> None:
                    jobs.update_job(job_id, run_id=run_id)
                    jobs.record_run(job_id, run_id)

                res = runner.run(config, stop_event=stop, on_started=_on_started)
                jobs.update_job(
                    job_id, status=res.status, run_id=res.run_id, error=res.error,
                    finished_at=jobs._now(),
                )
            except Exception as e:  # noqa: BLE001 — surface as a failed job, never crash the server
                jobs.update_job(
                    job_id, status="error", error=f"{type(e).__name__}: {e}",
                    finished_at=jobs._now(),
                )

        threading.Thread(target=_work, name=f"launch-{job_id}", daemon=True).start()
        return job_id

    # Serialize launch against sidecar start/stop/network switching. Multiple live agents
    # are allowed; the sidecar serializes their wallet mutations.
    if config.mode == "live":
        with jobs.LIVE_LOCK:
            job_id = _spawn()
    else:
        job_id = _spawn()
    return JobInfo(**jobs.get_job(job_id))


@router.post("/batch/launch", response_model=JobInfo, dependencies=[Depends(require_auth)])
def launch_batch(req: LaunchBatchRequest, settings: Settings = Depends(get_settings)) -> JobInfo:
    configs_dir = req.configs_dir or settings.configs_dir
    try:
        items = _build_fleet_items(configs_dir, req.names)
        if not items:
            raise batch.BatchError("no configs selected")
        # The dashboard can select any number of live traders (or none = all paper).
        batch.resolve_modes(items, all_paper=(req.live is None), live=req.live)
        for _, cfg in items:
            _reject_unacked_mainnet(cfg)
            try:
                assert_max_steps_bounds(cfg)
            except ConfigError as e:
                raise HTTPException(status_code=422, detail=str(e))
        _require_sidecar_up(settings)
    except HTTPException:
        raise
    except batch.BatchError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001 — config load/validation errors
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}")

    has_live = bool(req.live)

    def _spawn() -> str:
        label = Path(configs_dir).name
        job_id = jobs.create_job(
            "batch",
            label,
            mode="live" if has_live else "paper",
            status="running",
            agent_names=[cfg.agent.name for _, cfg in items],
        )
        stop = batch.FleetStop(cfg.agent.name for _, cfg in items)  # one switch per agent
        jobs.register_stop(job_id, stop)

        def _work() -> None:
            try:
                def _on_started(run_id: str) -> None:
                    # Attach each agent as soon as its run row exists — otherwise the Live
                    # page treats in-flight fleet members as "orphaned" until the whole
                    # batch returns.
                    jobs.record_run(job_id, run_id)

                results = batch.run_batch(
                    items,
                    db_path=settings.db_path,
                    stop_event=stop,
                    on_started=_on_started,
                )
                for r in results:
                    if r.run_id:
                        jobs.record_run(job_id, r.run_id)
                if stop.is_set():
                    jobs.update_job(
                        job_id,
                        status="stopped",
                        finished_at=jobs._now(),
                        error="stopped: user requested stop",
                    )
                    return
                ok = all(r.status in ("completed", "stopped") for r in results)
                any_stopped = any(r.status == "stopped" for r in results)
                jobs.update_job(
                    job_id,
                    status=("stopped" if any_stopped else ("completed" if ok else "failed")),
                    finished_at=jobs._now(),
                )
            except Exception as e:  # noqa: BLE001
                jobs.update_job(
                    job_id, status="error", error=f"{type(e).__name__}: {e}",
                    finished_at=jobs._now(),
                )

        threading.Thread(target=_work, name=f"batch-{job_id}", daemon=True).start()
        return job_id

    if has_live:
        with jobs.LIVE_LOCK:
            job_id = _spawn()
    else:
        job_id = _spawn()
    return JobInfo(**jobs.get_job(job_id))


@router.get("/jobs", response_model=list[JobInfo])
def list_jobs(settings: Settings = Depends(get_settings)) -> list[JobInfo]:
    active = _active_agents(settings.db_path)
    return [JobInfo(**_job_view(j, active, settings.db_path)) for j in jobs.list_jobs()]


@router.get("/jobs/{job_id}", response_model=JobInfo)
def get_job(job_id: str, settings: Settings = Depends(get_settings)) -> JobInfo:
    j = jobs.get_job(job_id)
    if j is None:
        raise HTTPException(status_code=404, detail=f"no such job: {job_id}")
    return JobInfo(**_job_view(j, _active_agents(settings.db_path), settings.db_path))


@router.post("/jobs/{job_id}/stop", response_model=JobInfo, dependencies=[Depends(require_auth)])
def stop_job(job_id: str, agent: str | None = None) -> JobInfo:
    """Stop a running agent job (one-shot, batch, or continuous). Takes effect between steps/wakes.
    With `agent`, a fleet job stops only that agent and the rest keep running."""
    j = jobs.get_job(job_id)
    if j is None:
        raise HTTPException(status_code=404, detail=f"no such job: {job_id}")
    if j.get("finished_at"):
        raise HTTPException(status_code=409, detail="job already finished")
    _signal_stop(job_id, agent)
    return JobInfo(**jobs.get_job(job_id))


# ------------------------------------------------------------------ shared stop path
# Every Stop control in the dashboard ends in these helpers: `_signal_stop` for an
# in-process job, `_stop_daemon` for the detached background fleet, and
# `_finalize_orphaned_runs` so no dead worker's row keeps the live-run lock held.
def _signal_stop(job_id: str, agent_name: str | None = None) -> bool:
    """Signal one in-process job to stop. True if a cooperative stop was signaled.
    With `agent_name`, a fleet job stops only that agent (a single-agent job is the agent)."""
    if agent_name is not None and jobs.request_agent_stop(job_id, agent_name):
        return True
    if jobs.request_stop(job_id):
        # Mark intent immediately so the UI doesn't wait for the next step boundary.
        jobs.update_job(job_id, status="stopping")
        return True
    # Legacy / bug: job thread started without a stop Event (old batch launches). Clear the
    # registry so Stop unsticks the UI; a process restart is still required to kill a
    # worker that never checks a stop flag.
    jobs.update_job(
        job_id,
        status="stopped",
        finished_at=jobs._now(),
        error="stopped: no cooperative stop handler on this job (marked stopped)",
    )
    return False


def _stop_daemon(settings: Settings) -> bool:
    """Stop the background fleet daemon (if up), then release rows it left behind.
    True if a running daemon was signaled."""
    pid_file, _log = _batch_pid_log(settings)
    # Only rows started after the daemon (minus launch slack) can be its own; an older
    # `running` row is another process's (e.g. a CLI run) and is left alone.
    st = pid_file.stat() if pid_file.exists() else None
    since = _daemon_since(pid_file)
    stopping = pid_file.with_name("batch.stopping")  # PID an earlier Stop already SIGTERM'd
    if daemon.status(pid_file)[0]:
        # Durable record first: every agent's order-time check refuses trades from now on,
        # even if SIGTERM never reaches a stop check (the next fleet launch clears it).
        f = batch.stop_all_file(settings.db_path)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.touch()
    stopped, pid = daemon.stop(pid_file)
    if stopped and daemon._is_alive(pid):
        if daemon.read_pid(stopping) == pid:
            # Second Stop and it is still up: it is wedged (e.g. hung in an RPC or LLM
            # call), not finishing a step. Force it down so the live-run lock can release.
            daemon.force_kill(pid)
        else:
            # Still finishing its current step past daemon.stop's timeout: keep its record
            # so the live-run lock holds until it exits (it removes its own PID file then).
            daemon.write_pid(stopping, pid)
            daemon.write_pid(pid_file, pid)
            if st:  # keep the launch mtime so a later Stop's sweep scope still covers its rows
                try:
                    os.utime(pid_file, (st.st_atime, st.st_mtime))
                except FileNotFoundError:
                    pass  # daemon exited and removed its own record in between
            return True
    stopping.unlink(missing_ok=True)
    _live_marker(settings.db_path).unlink(missing_ok=True)
    if stopped:
        # A one-shot fleet killed mid-run, or a crashed one, leaves its rows `running`.
        _finalize_orphaned_runs(
            settings, "stopped: background fleet stopped before the run ended", started_after=since
        )
    return stopped


def _daemon_since(pid_file: Path) -> datetime | None:
    """When the background fleet daemon launched (PID file mtime, minus launch slack)."""
    try:
        return datetime.fromtimestamp(pid_file.stat().st_mtime, timezone.utc) - timedelta(seconds=5)
    except FileNotFoundError:
        return None


def _finalize_orphaned_runs(
    settings: Settings, error: str, started_after: datetime | None = None
) -> int:
    """Finalize DB runs still marked `running` that no live worker owns (dashboard
    restart, daemon crashed/killed). Leaves everything alone while a daemon is up."""
    pid_file, _log = _batch_pid_log(settings)
    if daemon.status(pid_file)[0] or not Path(settings.db_path).exists():
        return 0
    finalized = 0
    repo = Repository.from_sqlite(settings.db_path)
    try:
        for run in repo.list_runs():
            if run.status != "running" or is_benchmark_run(run):
                continue  # a benchmark's own thread, or its startup clean-up, ends its runs
            if _find_alive_job_for_run(run.run_id, run.agent_name, run.started_at) is not None:
                continue  # a live job owns it — its thread finalizes the row itself
            if started_after is not None and _as_utc(run.started_at) < started_after:
                continue
            repo.finalize_run(run.run_id, "stopped", error=error)
            finalized += 1
    finally:
        repo.engine.dispose()
    return finalized


def _as_utc(ts) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return _as_utc(datetime.fromisoformat(str(ts).replace("Z", "+00:00")))


def _find_alive_job_for_run(
    run_id: str, agent_name: str | None = None, started_at=None
) -> dict | None:
    """Match an unfinished in-memory job to a DB run (by run_id history or agent name).

    The agent-name fallback covers a run whose id the job hasn't recorded yet, so it only
    matches a job that started before the run — an older row with the same agent name
    (left over from a restart or a dead daemon) is an orphan, not that job's run."""
    for j in jobs.list_jobs():
        if j.get("finished_at"):
            continue
        if j.get("run_id") == run_id or run_id in (j.get("run_ids") or []):
            return j
    if agent_name:
        for j in jobs.list_jobs():
            if j.get("finished_at"):
                continue
            if started_at is not None and _as_utc(started_at) < _as_utc(j["started_at"]):
                continue
            names = j.get("agent_names") or []
            if j.get("label") == agent_name or agent_name in names:
                return j
    return None


@router.post(
    "/jobs/stop-all",
    response_model=StopAllResponse,
    dependencies=[Depends(require_auth)],
)
def stop_all_runs(settings: Settings = Depends(get_settings)) -> StopAllResponse:
    """Stop every live job, the background fleet daemon if one is up, and finalize
    every DB run still marked `running`. "Stop all" must mean ALL of them."""
    signaled = 0
    forced = 0
    for j in jobs.list_jobs():
        if j.get("finished_at"):
            continue
        if _signal_stop(j["job_id"]):
            signaled += 1
        else:
            forced += 1

    # The detached background fleet daemon is a separate process — in-memory job stops
    # never reach it, which used to leave its agents trading after a "Stop all".
    daemon_stopped = _stop_daemon(settings)
    if daemon_stopped:
        signaled += 1

    finalized = _finalize_orphaned_runs(
        settings, "stopped: user requested stop-all (orphaned after restart)"
    )

    parts = [f"Signaled {signaled} live job(s)"]
    if daemon_stopped:
        parts.append("stopped the background fleet daemon")
    if forced:
        parts.append(f"force-cleared {forced} unstoppable job(s)")
    parts.append(f"finalized {finalized} orphaned run(s)")
    return StopAllResponse(
        ok=True,
        signaled_jobs=signaled,
        finalized_runs=finalized,
        message="; ".join(parts) + ".",
    )


@router.post(
    "/settle",
    response_model=SettleResponse,
    dependencies=[Depends(require_auth)],
)
def settle_resolved_trades(
    agent_name: str | None = None,
    settings: Settings = Depends(get_settings),
) -> SettleResponse:
    """Backfill settlement on filled trades whose markets have resolved on Delphi.

    Optional `agent_name` limits the pass to one agent; otherwise every agent in the DB
    is checked. Safe to call repeatedly (idempotent — already-settled trades are skipped).
    """
    _require_sidecar_up(settings)
    client = HttpDelphiClient(base_url=settings.sidecar_base_url)
    repo = Repository.from_sqlite(settings.db_path)
    try:
        if agent_name:
            n = len(reflection.settle_trades(repo, client, agent_name))
            by_agent = {agent_name: n} if n else {}
        else:
            by_agent = reflection.settle_all_agents(repo, client)
        total = sum(by_agent.values())
    except DelphiError as e:
        raise HTTPException(status_code=502, detail=f"[{e.code}] {e.message}") from e
    finally:
        client.close()
        repo.engine.dispose()

    return SettleResponse(
        ok=True,
        settled_by_agent=by_agent,
        total_settled=total,
        message=(
            f"Settled {total} trade(s) across {len(by_agent)} agent(s)."
            if total
            else "No newly resolved trades (markets still open, or already settled)."
        ),
    )


@router.post(
    "/runs/{run_id}/stop",
    response_model=StopRunResponse,
    dependencies=[Depends(require_auth)],
)
def stop_run(run_id: str, settings: Settings = Depends(get_settings)) -> StopRunResponse:
    """Stop an agent by run id.

    If a live in-memory job owns the run, signal it (clean exit between steps).
    Otherwise finalize the DB row — covers orphans left `running` after a dashboard
    restart killed the worker thread.
    """
    repo = Repository.from_sqlite(settings.db_path)
    try:
        try:
            traj = repo.get_trajectory(run_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"no such run: {run_id}") from None
        run = traj["run"]
        agent_name = run.get("agent_name")
        if is_benchmark_run(SimpleNamespace(**run)):
            raise HTTPException(
                status_code=409,
                detail="this run belongs to a benchmark; stop it from the benchmark's page",
            )

        job = _find_alive_job_for_run(run_id, agent_name, run.get("started_at"))
        if job is not None:
            _signal_stop(job["job_id"], agent_name)
            return StopRunResponse(
                ok=True,
                mode="signal",
                run_id=run_id,
                job_id=job["job_id"],
                message="Stop signaled — agent will exit after the current step.",
            )

        if run.get("status") != "running":
            raise HTTPException(
                status_code=409,
                detail=f"run is already {run.get('status')!r} (nothing to stop)",
            )

        # Not one of this process's jobs. If the detached background fleet daemon is up
        # and the row started after it, the row is the daemon's — finalizing it here would
        # only repaint the UI while the daemon keeps trading. Drop this agent's stop file
        # instead: the daemon polls it and stops only this agent. A row older than the
        # daemon is an orphan (e.g. a crashed earlier fleet); its stop file would stop the
        # new same-name agent instead, so it falls through and is finalized.
        pid_file, _log = _batch_pid_log(settings)
        daemon_running, _pid = daemon.status(pid_file)
        since = _daemon_since(pid_file)
        if daemon_running and (since is None or _as_utc(run["started_at"]) >= since):
            f = batch.stop_file(settings.db_path, agent_name)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.touch()
            return StopRunResponse(
                ok=True,
                mode="daemon",
                run_id=run_id,
                job_id=None,
                message="Stop sent to this background-fleet agent; it exits after its current step.",
            )

        repo.finalize_run(
            run_id,
            "stopped",
            error="stopped: user requested stop (no live job — orphaned after restart)",
        )
        return StopRunResponse(
            ok=True,
            mode="finalize",
            run_id=run_id,
            job_id=None,
            message="Orphaned run marked stopped (worker was no longer alive).",
        )
    finally:
        repo.engine.dispose()


@router.post("/jobs/{job_id}/wake", response_model=JobInfo, dependencies=[Depends(require_auth)])
def wake_job(job_id: str, settings: Settings = Depends(get_settings)) -> JobInfo:
    """Force a continuous (watch) agent to evaluate now, instead of waiting for its next
    price-move/timer wake. Works while the agent is sleeping (the 'idle' badge) — that's the
    point. The stored status stays 'running' (alive) across wakes, so gate on that, not on the
    display status."""
    j = jobs.get_job(job_id)
    if j is None:
        raise HTTPException(status_code=404, detail=f"no such job: {job_id}")
    if j.get("kind") != "watch" or j.get("status") != "running":
        raise HTTPException(
            status_code=409, detail="only a running continuous agent can be woken"
        )
    if not jobs.request_wake(job_id):
        raise HTTPException(status_code=400, detail="job is not a wakeable (continuous) job")
    return JobInfo(**_job_view(jobs.get_job(job_id), _active_agents(settings.db_path)))


# --------------------------------------------------------------------------- watch (daemon)
@router.post("/watch/start", response_model=WatchStatus, dependencies=[Depends(require_auth)])
def watch_start(
    req: LaunchBatchRequest, settings: Settings = Depends(get_settings)
) -> WatchStatus:
    """Launch a fleet as a detached background daemon (survives a dashboard restart).

    Scoped to the selected `names` (or the whole dir if none). `continuous=True` runs it
    under `--watch` (re-evaluates on price-move/timer until stopped); `continuous=False`
    runs the fleet once end-to-end in the background (`--background`), then exits.
    """
    configs_dir = req.configs_dir or settings.configs_dir
    try:
        items = _build_fleet_items(configs_dir, req.names)
        if not items:
            raise batch.BatchError("no configs selected")
        # Validate the live selection up front (the daemon will apply it itself).
        batch.resolve_modes(items, all_paper=(req.live is None), live=req.live)
        for _, cfg in items:
            _reject_unacked_mainnet(cfg)
            try:
                if req.continuous:
                    assert_continuous_session_bounds(cfg)
                else:
                    assert_max_steps_bounds(cfg)
            except ConfigError as e:
                raise HTTPException(status_code=422, detail=str(e))
        _require_sidecar_up(settings)
    except HTTPException:
        raise
    except batch.BatchError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}")

    pid_file, log_file = _batch_pid_log(settings)
    marker = _live_marker(settings.db_path)
    has_live = bool(req.live)
    argv = [
        sys.executable, "-m", "harness.cli", "run-batch",
        "--watch" if req.continuous else "--background", "--foreground",
        "--db", settings.db_path, "--pid-file", str(pid_file),
    ]
    # Scope the daemon to the selected configs (explicit paths), else the whole dir.
    if req.names:
        for n in req.names:
            argv += ["--config", str(_resolve_in_dir(configs_dir, n))]
    else:
        argv += ["--configs-dir", configs_dir]
    if req.live:
        live_names = [req.live] if isinstance(req.live, str) else req.live
        for live_name in live_names:
            argv += ["--live", live_name]
    else:
        argv.append("--all-paper")

    def _start() -> int:
        try:
            started = daemon.start(argv, pid_file=pid_file, log_file=log_file)
        except RuntimeError as e:  # a daemon is already running
            raise HTTPException(status_code=409, detail=str(e))
        # Record/clear whether THIS daemon is a live trader, for _live_watch_active.
        if has_live:
            marker.write_text("1")
        else:
            marker.unlink(missing_ok=True)
        return started

    # Serialize launch against sidecar start/stop/network switching. Wallet writes from
    # the fleet itself are serialized inside the sidecar.
    if has_live:
        with jobs.LIVE_LOCK:
            pid = _start()
    else:
        pid = _start()
    return WatchStatus(running=True, pid=pid)


@router.post("/watch/stop", response_model=WatchStatus, dependencies=[Depends(require_auth)])
def watch_stop(settings: Settings = Depends(get_settings)) -> WatchStatus:
    pid_file, _ = _batch_pid_log(settings)
    pid = daemon.read_pid(pid_file)
    _stop_daemon(settings)
    running, _ = daemon.status(pid_file)
    return WatchStatus(running=running, pid=pid)


@router.get("/watch/status", response_model=WatchStatus)
def watch_status(settings: Settings = Depends(get_settings)) -> WatchStatus:
    pid_file, _ = _batch_pid_log(settings)
    running, pid = daemon.status(pid_file)
    return WatchStatus(running=running, pid=pid)


# --------------------------------------------------------------- wallet actions
def _reject_if_market_open(client: HttpDelphiClient, market_address: str) -> None:
    """Redeem/liquidate run beside live agents (#21): the sidecar's single signer already
    queues every wallet write (buy/sell/redeem/liquidate) from every process, so nonces
    can't collide. What a live run could still race is the same position, and agents only
    trade OPEN markets, so refuse just those. Unknown markets fall through to the sidecar."""
    try:
        m = client.get_market(market_address, with_prices=False)
    except DelphiError:
        return
    if runner._market_is_open(m):
        raise HTTPException(
            status_code=409,
            detail="this market is still open for trading (a live agent may be trading it); "
            "redeem/liquidate only apply once it has resolved or expired",
        )


def _delphi_http_error(e: DelphiError) -> HTTPException:
    # Surface the sidecar's own status (e.g. 403 trades-disabled, 400 contract revert).
    status = e.status if e.status and e.status >= 400 else 502
    return HTTPException(status_code=status, detail=f"[{e.code}] {e.message}"        )


@router.post("/live/redeem", response_model=RedeemActionResult, dependencies=[Depends(require_auth)])
def live_redeem(req: RedeemRequest, settings: Settings = Depends(get_settings)) -> RedeemActionResult:
    """Claim collateral from a resolved winning position. Real on-chain tx (REAL money on
    mainnet) — the sidecar gates it on ALLOW_TRADES (+ ALLOW_MAINNET on mainnet)."""
    with jobs.LIVE_LOCK:
        client = HttpDelphiClient(base_url=settings.sidecar_base_url)
        try:
            _reject_if_market_open(client, req.market_address)
            r = client.redeem(req.market_address)
        except DelphiError as e:
            raise _delphi_http_error(e)
        finally:
            client.close()
    return RedeemActionResult(
        transaction_hash=r.transaction_hash,
        market_address=r.market_address,
        tokens_out_usdc=r.tokens_out_usdc,
    )


@router.post(
    "/live/liquidate", response_model=LiquidateActionResult, dependencies=[Depends(require_auth)]
)
def live_liquidate(
    req: LiquidateRequest, settings: Settings = Depends(get_settings)
) -> LiquidateActionResult:
    """Reclaim collateral from an expired market across the given outcomes. Real on-chain
    tx, gated by the sidecar exactly like redeem."""
    if not req.outcome_indices:
        raise HTTPException(status_code=422, detail="outcome_indices must be non-empty")
    with jobs.LIVE_LOCK:
        client = HttpDelphiClient(base_url=settings.sidecar_base_url)
        try:
            _reject_if_market_open(client, req.market_address)
            r = client.liquidate(req.market_address, req.outcome_indices)
        except DelphiError as e:
            raise _delphi_http_error(e)
        finally:
            client.close()
    return LiquidateActionResult(
        transaction_hash=r.transaction_hash,
        market_address=r.market_address,
        total_tokens_out_usdc=r.total_tokens_out_usdc,
    )


# --------------------------------------------------------------------------- sidecar
@router.get("/sidecar/status", response_model=SidecarStatus)
def sidecar_status(settings: Settings = Depends(get_settings)) -> SidecarStatus:
    return SidecarStatus(**sidecar.status(settings.db_path, settings.sidecar_base_url))


@router.get("/sidecar/networks", response_model=NetworksInfo)
def sidecar_networks(settings: Settings = Depends(get_settings)) -> NetworksInfo:
    """Which networks have credentials configured (booleans only — never the secrets),
    whether mainnet trading is permitted, and which chain the sidecar is on right now."""
    return NetworksInfo(**sidecar.networks_info(settings.sidecar_base_url))


@router.post("/sidecar/start", response_model=SidecarStatus, dependencies=[Depends(require_auth)])
def sidecar_start(
    req: SidecarStartRequest, settings: Settings = Depends(get_settings)
) -> SidecarStatus:
    """Spawn the TS sidecar process (reads its own secrets) so balances/positions load.

    `req.network` picks the chain (testnet/mainnet); the sidecar reads the matching
    wallet key + API key from the harness env. Swapping the network is blocked while a
    live run is active, so an in-flight live trade can't be moved onto another chain.
    """
    # Hold LIVE_LOCK across the check + spawn so this can't interleave with a concurrent
    # live launch (which serializes on the same lock) and swap the chain out from under it.
    with jobs.LIVE_LOCK:
        if _live_active(settings.db_path):
            raise HTTPException(
                status_code=409,
                detail="a live run is in progress; stop it before (re)starting or switching "
                "the sidecar network",
            )
        try:
            info = sidecar.start(
                settings.db_path, settings.sidecar_base_url,
                allow_trades=req.allow_trades, network=req.network,
            )
        except (FileNotFoundError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))
    return SidecarStatus(**info)


@router.post("/sidecar/stop", response_model=SidecarStatus, dependencies=[Depends(require_auth)])
def sidecar_stop(settings: Settings = Depends(get_settings)) -> SidecarStatus:
    with jobs.LIVE_LOCK:
        if _live_active(settings.db_path):
            raise HTTPException(
                status_code=409,
                detail="a live run is in progress; stop it before stopping the sidecar",
            )
        return SidecarStatus(**sidecar.stop(settings.db_path, settings.sidecar_base_url))


# --------------------------------------------------------------------------- credentials
@router.post("/credentials", response_model=CredentialsSaveResult,
             dependencies=[Depends(require_auth)])
def set_credentials(req: CredentialsRequest) -> CredentialsSaveResult:
    """Set wallet/API credentials from the dashboard so a user never has to hand-edit `.env`.

    Writes into THIS process's env (so the next preflight / sidecar start reads them by name)
    and persists to the git-ignored, 0600 `data/credentials.json`. Returns booleans only — the
    secrets are never echoed back. The protected harness<->sidecar wire is unchanged; the
    frontend re-runs `GET /api/preflight` after this to validate the keys live.
    """
    try:
        credentials.save_credentials(
            testnet_api_key=req.testnet_api_key,
            testnet_wallet_key=req.testnet_wallet_key,
            mainnet_api_key=req.mainnet_api_key,
            mainnet_wallet_key=req.mainnet_wallet_key,
            openrouter_api_key=req.openrouter_api_key,
            allow_mainnet=req.allow_mainnet,
        )
    except ValueError as e:
        # Message references field FORMAT, never the value — safe to surface.
        raise HTTPException(status_code=422, detail=str(e))
    return CredentialsSaveResult(status=CredentialsStatus(**credentials.configured_status()))


@router.get("/credentials/status", response_model=CredentialsStatus)
def credentials_status() -> CredentialsStatus:
    """Which credentials are configured (booleans only — never the secrets). Unauthenticated,
    same posture as `/sidecar/networks`."""
    return CredentialsStatus(**credentials.configured_status())


@router.get("/credentials/settings", response_model=list[CredentialSetting],
            dependencies=[Depends(require_auth)])
def credential_settings() -> list[CredentialSetting]:
    """Every env-level setting for the Credentials page. Secrets come back masked (last 4 chars
    at most) plus set/not set; the full value never leaves the server."""
    return [CredentialSetting(**row) for row in credentials.list_settings()]


@router.post("/credentials/settings", response_model=list[CredentialSetting],
             dependencies=[Depends(require_auth)])
def save_credential_settings(req: CredentialSettingsRequest) -> list[CredentialSetting]:
    """Save any subset of settings. Empty fields leave the existing value alone. Same store and
    precedence as `POST /credentials`; nothing is echoed back except the masked listing."""
    try:
        credentials.save_settings(req.values)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return credential_settings()


@router.post("/credentials/generate-testnet-wallet", response_model=GenerateWalletResult,
             dependencies=[Depends(require_auth)])
def generate_testnet_wallet() -> GenerateWalletResult:
    """Mint a fresh throwaway testnet private key for the user to save. NOT persisted here — it
    only takes effect once POSTed back via `/credentials`. The derived address appears from the
    sidecar `/health` after it starts."""
    return GenerateWalletResult(wallet_key=credentials.generate_testnet_wallet())


@router.post("/credentials/test", response_model=CredentialsTestResult,
             dependencies=[Depends(require_auth)])
def test_credentials(req: CredentialsTestRequest) -> CredentialsTestResult:
    """Read-only "do these creds work?" probe for one target. For `testnet`/`mainnet`: authenticate
    the API key against the Delphi REST API (the programmatic form of FUNDING.md's
    `curl -H X-API-Key .../markets`). For `openrouter`: authenticate the LLM
    key with a read-only call that spends no tokens. Tests the key the user is typing (`api_key`)
    if given, else whatever is already configured. No secrets are persisted or echoed."""
    net = req.network.lower()
    if net == "openrouter":
        from harness.llm.openrouter_client import check_openrouter_key

        key = (req.api_key or "").strip() or os.environ.get("OPENROUTER_API_KEY")
        if not key:
            return CredentialsTestResult(
                network=net, ok=False, status="not_configured",
                detail="no OpenRouter API key to test",
            )
        status, detail = check_openrouter_key(key)
        return CredentialsTestResult(network=net, ok=status == "ok", status=status, detail=detail)
    if net not in ("testnet", "mainnet"):
        raise HTTPException(status_code=422, detail=f"unknown target: {req.network!r}")
    key = (req.api_key or "").strip() or preflight.api_key_for(net)
    if not key:
        return CredentialsTestResult(
            network=net, ok=False, status="not_configured",
            detail=f"no Delphi API access key to test for {net}",
        )
    outcome = preflight.probe_api_key(net, key)
    return CredentialsTestResult(
        network=net, ok=outcome.status == "ok", status=outcome.status, detail=outcome.detail
    )
