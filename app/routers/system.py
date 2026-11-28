from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from app.auth import require_auth
from app.models import (
    LogEntry,
    RuntimeSettingsModel,
    RuntimeSettingsUpdate,
    SystemStatusResponse,
)

router = APIRouter(prefix="/api", tags=["system"])


@router.get("/health")
async def health() -> dict:
    return {"ok": True}


@router.get(
    "/system/status",
    response_model=SystemStatusResponse,
    dependencies=[Depends(require_auth)],
)
async def system_status(request: Request) -> SystemStatusResponse:
    return await request.app.state.worker.build_status()


@router.get(
    "/system/logs",
    response_model=list[LogEntry],
    dependencies=[Depends(require_auth)],
)
async def system_logs(
    request: Request, limit: int = Query(default=100, ge=1, le=500)
) -> list[LogEntry]:
    return await request.app.state.db.get_recent_logs(limit=limit)


@router.post("/system/cleanup", dependencies=[Depends(require_auth)])
async def cleanup_orphans(request: Request) -> dict:
    return await request.app.state.worker.cleanup_orphans()


@router.get("/system/health-check", dependencies=[Depends(require_auth)])
async def dependency_health_check(request: Request) -> dict:
    db = request.app.state.db
    settings = request.app.state.settings
    aria2 = request.app.state.aria2
    rclone = request.app.state.rclone
    rt = await db.get_runtime_settings(settings)

    async def _check_aria2() -> dict:
        try:
            ver = await aria2.get_version()
            stat = await aria2.get_global_stat()
            return {"ok": True, "version": ver.get("version", ""), "stat": stat}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    aria2_res, rclone_res = await asyncio.gather(
        _check_aria2(), rclone.health_check(rt.rclone_remote)
    )
    return {"aria2": aria2_res, "rclone": rclone_res}


@router.get(
    "/settings",
    response_model=RuntimeSettingsModel,
    dependencies=[Depends(require_auth)],
)
async def get_settings(request: Request) -> RuntimeSettingsModel:
    return await request.app.state.db.get_runtime_settings(request.app.state.settings)


@router.put(
    "/settings",
    response_model=RuntimeSettingsModel,
    dependencies=[Depends(require_auth)],
)
async def update_settings(
    payload: RuntimeSettingsUpdate, request: Request
) -> RuntimeSettingsModel:
    updated = await request.app.state.db.update_runtime_settings(
        request.app.state.settings, payload
    )
    await request.app.state.db.add_log("INFO", "运行参数设置已更新")
    await request.app.state.worker.broadcast_snapshot()
    return updated


@router.get("/events", dependencies=[Depends(require_auth)])
async def sse_events(request: Request) -> StreamingResponse:
    worker = request.app.state.worker

    async def event_stream():
        async for snapshot in worker.subscribe():
            if await request.is_disconnected():
                break
            yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
