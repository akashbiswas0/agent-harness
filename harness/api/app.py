import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from harness.api import credentials
from harness.api.deps import build_settings
from harness.api.routers import benchmark, control, guide, live, read
from harness.api.settle_loop import SettleLoop
from harness.benchmark.watch import BenchmarkLoop
from harness.api.static import frontend_file
from harness.store.repository import Repository

"""
FastAPI app factory for the dashboard.

Routers are mounted under /api. If a built SPA exists (services/dashboard-ui/dist),
it is served at / with a client-side-routing fallback, so one process/origin serves
both API and UI in "prod". In dev the SPA runs under Vite and proxies /api here.
"""

API_VERSION = "0.2.0"


def _default_dist_dir() -> Optional[str]:
    # harness/api/app.py -> parents[2] is the repo root.
    candidate = Path(__file__).resolve().parents[2] / "services" / "dashboard-ui" / "dist"
    return str(candidate) if candidate.is_dir() else None


def _settle_loop_enabled(explicit: Optional[bool]) -> bool:
    """Background settle while the API is up. Off via enable_settle_loop=False or
    DASHBOARD_SETTLE_LOOP=0 (tests set the env so TestClient lifespan stays quiet)."""
    if explicit is not None:
        return explicit
    raw = os.environ.get("DASHBOARD_SETTLE_LOOP", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def create_app(
    *,
    db_path: str = "./data/batch.db",
    configs_dir: str = "./configs/ui",
    sidecar_base_url: Optional[str] = None,
    auth_token: Optional[str] = None,
    cors_origins: Optional[list[str]] = None,
    dist_dir: Optional[str] = None,
    enable_settle_loop: Optional[bool] = None,
) -> FastAPI:
    settings = build_settings(
        db_path=db_path,
        configs_dir=configs_dir,
        sidecar_base_url=sidecar_base_url,
        auth_token=auth_token,
        cors_origins=cors_origins,
        dist_dir=dist_dir if dist_dir is not None else _default_dist_dir(),
    )

    # Load any UI-set credentials from the dashboard-owned store into os.environ, so preflight
    # and the sidecar spawn read them by name as if they'd come from `.env`. override=False means
    # a real exported env / `--env-file .env` still wins — existing setups are unaffected.
    credentials.load_into_environ()

    # Create the trajectory schema once, before serving. 
    Repository.from_sqlite(settings.db_path).engine.dispose()
    # No opening round survives a restart: one left unfinished is marked failed.
    benchmark.fail_interrupted(settings.db_path)

    start_settle = _settle_loop_enabled(enable_settle_loop)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop: Optional[SettleLoop] = None
        benchmark_loop: Optional[BenchmarkLoop] = None
        if start_settle:
            loop = SettleLoop(
                db_path=settings.db_path,
                sidecar_base_url=settings.sidecar_base_url,
            )
            app.state.settle_loop = loop
            loop.start()
            # Watches running benchmarks: re-asks contestants when a price moves, and
            # records results. Runs only while the dashboard is up.
            benchmark_loop = BenchmarkLoop(
                db_path=settings.db_path, sidecar_base_url=settings.sidecar_base_url
            )
            benchmark_loop.start()
        try:
            yield
        finally:
            if loop is not None:
                loop.stop()
            if benchmark_loop is not None:
                benchmark_loop.stop()
            app.state.settle_loop = None

    app = FastAPI(
        title="Gensyn Delphi Agent Dashboard",
        version=API_VERSION,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.settle_loop = None

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Error-Code"],  # a cross-origin UI may read the error code
    )

    app.include_router(read.router, prefix="/api")
    app.include_router(live.router, prefix="/api")
    app.include_router(control.router, prefix="/api")
    app.include_router(guide.router, prefix="/api")
    app.include_router(benchmark.router, prefix="/api")

    _mount_frontend(app, settings.dist_dir)
    return app


def _mount_frontend(app: FastAPI, dist_dir: Optional[str]) -> None:
    if not dist_dir:
        return
    dist = Path(dist_dir).resolve()
    index = dist / "index.html"
    if not index.is_file():
        return

    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    # index.html must never be cached: it's the pointer to the hashed asset bundle. A
    # cached shell keeps referencing an old bundle after a rebuild, so UI fixes silently
    # don't show up until a hard refresh. The hashed /assets files themselves are safe
    # to cache (a rebuild changes their names).
    _NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}

    def _index_response() -> FileResponse:
        return FileResponse(str(index), headers=_NO_CACHE)

    @app.get("/", include_in_schema=False)
    def _spa_root() -> FileResponse:
        return _index_response()

    # Client-side routing fallback: any non-/api path returns index.html.
    @app.get("/{full_path:path}", include_in_schema=False)
    def _spa_fallback(full_path: str) -> FileResponse:
        # Never let the SPA shell shadow the API or asset namespaces — an unknown
        # /api/* or /assets/* path must be a real 404 (JSON), not a 200 of HTML
        # (which would make the frontend's res.json() choke instead of erroring).
        if full_path == "api" or full_path.startswith(("api/", "assets/")):
            raise HTTPException(status_code=404, detail="Not Found")
        # A real static file (favicon, etc.) is served directly; everything else
        # falls back to the SPA shell.
        candidate = frontend_file(dist, full_path)
        if candidate is not None:
            return FileResponse(str(candidate))
        return _index_response()
