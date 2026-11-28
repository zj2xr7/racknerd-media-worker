from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings
from app.database import Database
from app.routers import auth as auth_router
from app.routers import search as search_router
from app.routers import system as system_router
from app.routers import tasks as tasks_router
from app.services.aria2 import Aria2Client
from app.services.disk import DiskGuard
from app.services.netflav import NetflavService
from app.services.rclone import RcloneUploader
from app.services.sukebei import SukebeiService
from app.services.worker import PipelineWorker

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg.ensure_directories()
        db = Database(cfg.database_path)
        await db.connect()

        disk = DiskGuard(cfg.download_dir)
        netflav = NetflavService(
            base_url=cfg.netflav_base_url, http_proxy=cfg.http_proxy
        )
        sukebei = SukebeiService(
            base_url=cfg.sukebei_base_url, http_proxy=cfg.http_proxy
        )
        aria2 = Aria2Client(
            rpc_url=cfg.aria2_rpc_url,
            rpc_secret=cfg.aria2_rpc_secret,
            http_proxy=cfg.http_proxy,
        )
        rclone = RcloneUploader(
            binary=cfg.rclone_binary,
            config_path=cfg.rclone_config_path,
            transfers=cfg.rclone_transfers,
            onedrive_chunk_size=cfg.rclone_onedrive_chunk_size,
            tpslimit=cfg.rclone_tpslimit,
        )
        worker = PipelineWorker(
            settings=cfg,
            db=db,
            disk=disk,
            netflav=netflav,
            aria2=aria2,
            rclone=rclone,
        )

        app.state.settings = cfg
        app.state.db = db
        app.state.disk = disk
        app.state.netflav = netflav
        app.state.sukebei = sukebei
        app.state.aria2 = aria2
        app.state.rclone = rclone
        app.state.worker = worker

        await worker.start()
        try:
            yield
        finally:
            await worker.stop()
            await db.close()

    app = FastAPI(title=cfg.app_name, lifespan=lifespan)
    app.include_router(auth_router.router)
    app.include_router(search_router.router)
    app.include_router(tasks_router.router)
    app.include_router(system_router.router)

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            '<rect width="64" height="64" rx="14" fill="#1d4ed8"/>'
            '<path d="M24 20l22 12-22 12z" fill="#ffffff"/>'
            "</svg>"
        )
        return Response(
            content=svg,
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/robots.txt", include_in_schema=False)
    async def robots_txt() -> PlainTextResponse:
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    if FRONTEND_DIR.exists():
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")

    return app


app = create_app()
