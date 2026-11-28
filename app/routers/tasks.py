from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.auth import require_auth
from app.models import EnqueueRequest, TaskRecord, TaskStatus

router = APIRouter(
    prefix="/api", tags=["tasks"], dependencies=[Depends(require_auth)]
)


@router.get("/tasks", response_model=list[TaskRecord])
async def list_tasks(
    request: Request,
    status_filter: TaskStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=200, ge=1, le=500),
) -> list[TaskRecord]:
    return await request.app.state.db.list_tasks(status=status_filter, limit=limit)


@router.post("/tasks/enqueue", response_model=list[TaskRecord])
async def enqueue_tasks(payload: EnqueueRequest, request: Request) -> list[TaskRecord]:
    db = request.app.state.db
    worker = request.app.state.worker
    created = await db.create_tasks(payload.items)
    await db.add_log("INFO", f"新增 {len(created)} 个作品任务至下载队列")
    await worker.broadcast_snapshot()
    return created


@router.post("/tasks/{task_id}/cancel", response_model=TaskRecord)
async def cancel_task(task_id: int, request: Request) -> TaskRecord:
    updated = await request.app.state.worker.cancel_task(task_id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在")
    return updated


@router.post("/tasks/{task_id}/retry", response_model=TaskRecord)
async def retry_task(task_id: int, request: Request) -> TaskRecord:
    updated = await request.app.state.worker.retry_task(task_id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在")
    return updated


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: int, request: Request) -> dict:
    db = request.app.state.db
    worker = request.app.state.worker
    task = await db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在")
    if task.status in {
        TaskStatus.FETCHING_PREVIEWS,
        TaskStatus.DOWNLOADING,
        TaskStatus.UPLOADING,
    }:
        await worker.cancel_task(task_id)
    elif task.local_dir:
        request.app.state.disk.cleanup_task_dir(task.local_dir)
    await db.delete_task(task_id)
    await worker.broadcast_snapshot()
    return {"ok": True}


@router.post("/queue/pause")
async def pause_queue(request: Request) -> dict:
    worker = request.app.state.worker
    worker.pause_queue()
    await request.app.state.db.add_log("INFO", "队列已暂停（当前进行中的任务不受影响）")
    await worker.broadcast_snapshot()
    return {"queue_paused": True}


@router.post("/queue/resume")
async def resume_queue(request: Request) -> dict:
    worker = request.app.state.worker
    worker.resume_queue()
    await request.app.state.db.add_log("INFO", "队列已恢复运行")
    await worker.broadcast_snapshot()
    return {"queue_paused": False}
