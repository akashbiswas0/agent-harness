from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from harness.api import credentials
from harness.api.deps import build_settings
from harness.api.routers import control, live, read
from harness.api.static import frontend_file
from harness.leaderboard import competition_router
from harness.leaderboard import router as leaderboard_router
from harness.store.repository import Repository

"""
The leaderboard app — a self-serve local competition host.

On top of the read + leaderboard routers it mounts the dashboard's `control` + `live` routers
(credentials, config validate/save, sidecar lifecycle) and the `competition` router (status /
launch / stop), so a local user can configure credentials and a roster from the browser and the
agents run in the background. Serves the SEPARATE Vite app from services/leaderboard-ui/dist.
"""

API_VERSION = "0.2.0"


def _default_dist_dir() -> Optional[str]:
    # harness/leaderboard/app.py -> parents[2] is the repo root.
    candidate = Path(__file__).resolve().parents[2] / "services" / "leaderboard-ui" / "dist"
    return str(candidate) if candidate.is_dir() else None


def create_leaderboard_app(
    *,
    db_path: str = "./data/leaderboard.db",
    configs_dir: str = "./configs/leaderboard",
    sidecar_base_url: Optional[str] = None,
    cors_origins: Optional[list[str]] = None,
    dist_dir: Optional[str] = None,
) -> FastAPI:
    settings = build_settings(
        db_path=db_path,
        configs_dir=configs_dir,  # control's config library + the competition roster
        sidecar_base_url=sidecar_base_url,
        cors_origins=cors_origins,
        dist_dir=dist_dir if dist_dir is not None else _default_dist_dir(),
    )

    # Load any UI-set credentials from data/credentials.json into os.environ 
    credentials.load_into_environ()
    # Create the trajectory schema once before serving.
    Repository.from_sqlite(settings.db_path).engine.dispose()

    app = FastAPI(title="Gensyn Delphi Leaderboard", version=API_VERSION)
    app.state.settings = settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(read.router, prefix="/api")
    app.include_router(leaderboard_router.router, prefix="/api")
    # The write surface: credentials + config build/validate/save + sidecar lifecycle (control),
    # preflight/wallet (live), and the competition control plane.
    app.include_router(live.router, prefix="/api")
    app.include_router(control.router, prefix="/api")
    app.include_router(competition_router.router, prefix="/api")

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

    @app.get("/", include_in_schema=False)
    def _spa_root() -> FileResponse:
        return FileResponse(str(index))

    @app.get("/{full_path:path}", include_in_schema=False)
    def _spa_fallback(full_path: str) -> FileResponse:
        # Keep /api and /assets as real 404s (JSON), never the SPA shell.
        if full_path == "api" or full_path.startswith(("api/", "assets/")):
            raise HTTPException(status_code=404, detail="Not Found")
        candidate = frontend_file(dist, full_path)
        if candidate is not None:
            return FileResponse(str(candidate))
        return FileResponse(str(index))
