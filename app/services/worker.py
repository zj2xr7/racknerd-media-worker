from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from app.config import Settings
from app.database import Database, utc_now_iso
from app.models import (
    ACTIVE_STATUSES,
    RuntimeSettingsModel,
    SystemStatusResponse,
    TaskRecord,
    TaskStatus,
)
from app.services.aria2 import Aria2Client
from app.services.disk import DiskGuard, GB
from app.services.netflav import NetflavService
from app.services.rclone import RcloneProgress, RcloneUploader, build_remote_path


FATAL_UPLOAD_ERROR_MARKERS = (
    "quotalimitreached",
    "quota limit reached",
    "insufficient storage",
    "invalid_grant",
    "token expired",
    "unauthenticated",
    "accessdenied",
)


def _is_fatal_upload_error(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return any(marker in lower for marker in FATAL_UPLOAD_ERROR_MARKERS)


class PipelineWorker:
    """
    Space-aware background scheduler coordinating:
      Netflav previews -> aria2 download -> rclone move (OneDrive) -> local deletion.
    Designed specifically for low-disk VPS servers (~20.94 GB free).
    """

    def __init__(
        self,
        settings: Settings,
        db: Database,
        disk: DiskGuard,
        netflav: NetflavService,
        aria2: Aria2Client,
        rclone: RcloneUploader,
    ) -> None:
        self.settings = settings
        self.db = db
        self.disk = disk
        self.netflav = netflav
        self.aria2 = aria2
        self.rclone = rclone

        self.queue_paused: bool = False
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._upload_jobs: dict[int, asyncio.Task[None]] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

        # Runtime tracking for stall detection and incremental bandwidth counters
        self._last_progress_ts: dict[int, float] = {}
        self._last_downloaded_bytes: dict[int, int] = {}
        self._last_uploaded_bytes: dict[int, int] = {}

    async def start(self) -> None:
        await self._recover_on_startup()
        self._stop_event.clear()
        if self.settings.enable_background_worker:
            self._loop_task = asyncio.create_task(self._run_loop(), name="pipeline-worker")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None
        for task_id, job in list(self._upload_jobs.items()):
            await self.rclone.cancel_task_upload(task_id)
            job.cancel()
        self._upload_jobs.clear()

    async def _recover_on_startup(self) -> None:
        """Recover tasks left mid-flight if the server restarted."""
        mid_flight = await self.db.list_tasks_by_statuses(
            [TaskStatus.FETCHING_PREVIEWS, TaskStatus.UPLOADING, TaskStatus.WAITING_DISK]
        )
        for task in mid_flight:
            if task.status == TaskStatus.UPLOADING:
                if task.local_dir and Path(task.local_dir).exists():
                    # Re-launch upload automatically without re-downloading
                    await self._start_upload_job(task)
                else:
                    await self.db.update_task(
                        task.id,
                        status=TaskStatus.FAILED_UPLOAD,
                        error_message="服务重启后未找到本地临时文件，请点击重试重新下载",
                    )
            else:
                await self.db.update_task(task.id, status=TaskStatus.PENDING)

    def pause_queue(self) -> None:
        self.queue_paused = True

    def resume_queue(self) -> None:
        self.queue_paused = False

    async def subscribe(self) -> AsyncGenerator[dict[str, Any], None]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)
        self._subscribers.add(queue)
        try:
            yield await self.build_snapshot()
            while not self._stop_event.is_set():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=5.0)
                    yield event
                except asyncio.TimeoutError:
                    yield await self.build_snapshot()
        finally:
            self._subscribers.discard(queue)

    async def broadcast_snapshot(self) -> None:
        if not self._subscribers:
            return
        snapshot = await self.build_snapshot()
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(snapshot)
            except asyncio.QueueFull:
                pass

    async def build_status(self) -> SystemStatusResponse:
        rt = await self.db.get_runtime_settings(self.settings)
        disk_status = self.disk.get_disk_status(
            rt.min_free_disk_gb, rt.max_torrent_size_gb
        )
        bw = await self.db.get_bandwidth_summary()
        counts = await self.db.get_task_counts()
        active = await self.db.list_tasks_by_statuses(list(ACTIVE_STATUSES))
        dl_speed = sum(
            t.download_speed for t in active if t.status == TaskStatus.DOWNLOADING
        )
        ul_speed = sum(
            t.upload_speed for t in active if t.status == TaskStatus.UPLOADING
        )
        return SystemStatusResponse(
            queue_paused=self.queue_paused,
            disk=disk_status,
            bandwidth=bw,
            active_download_speed=dl_speed,
            active_upload_speed=ul_speed,
            counts=counts,
        )

    async def build_snapshot(self) -> dict[str, Any]:
        status = await self.build_status()
        tasks = await self.db.list_tasks(limit=150)
        logs = await self.db.get_recent_logs(limit=40)
        return {
            "status": status.model_dump(),
            "tasks": [t.model_dump() for t in tasks],
            "logs": [l.model_dump() for l in logs],
        }

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.step_once()
                await self.broadcast_snapshot()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.db.add_log("ERROR", f"调度循环异常: {exc}")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.settings.worker_poll_interval_seconds,
                )
            except asyncio.TimeoutError:
                continue

    async def step_once(self) -> None:
        """Single deterministic scheduler tick (also invoked directly by unit tests)."""
        rt = await self.db.get_runtime_settings(self.settings)

        # 1. Monitor active aria2 download(s)
        downloading = await self.db.list_tasks_by_statuses([TaskStatus.DOWNLOADING])
        transitioned_to_upload = False
        for task in downloading:
            if await self._poll_aria2_download(task, rt):
                transitioned_to_upload = True

        # 2. Ensure any UPLOADING task has an active upload coroutine
        uploading = await self.db.list_tasks_by_statuses([TaskStatus.UPLOADING])
        for task in uploading:
            if task.id not in self._upload_jobs:
                await self._start_upload_job(task)

        # Give newly started upload a tick to start / detect immediate quota or auth errors
        # before dispatching the next download
        if transitioned_to_upload:
            return

        # 3. Dispatch next queued task if queue is running and no download is active
        if self.queue_paused:
            return

        still_downloading = await self.db.list_tasks_by_statuses(
            [TaskStatus.FETCHING_PREVIEWS, TaskStatus.DOWNLOADING]
        )
        if still_downloading:
            return

        candidates = await self.db.list_tasks_by_statuses(
            [TaskStatus.WAITING_DISK, TaskStatus.PENDING]
        )
        if not candidates:
            return

        next_task = candidates[0]
        await self._try_dispatch_task(next_task, rt)

    async def _try_dispatch_task(
        self, task: TaskRecord, rt: RuntimeSettingsModel
    ) -> None:
        # Step A: Check hard configured max torrent size first
        max_cfg_bytes = int(rt.max_torrent_size_gb * GB)
        if task.expected_size_bytes > max_cfg_bytes:
            msg = (
                f"种子体积 {task.expected_size_bytes / GB:.2f} GB 超过单任务上限 "
                f"{rt.max_torrent_size_gb:.2f} GB，已自动跳过防爆盘"
            )
            await self.db.update_task(
                task.id, status=TaskStatus.SKIPPED_TOO_LARGE, error_message=msg
            )
            await self.db.add_log("WARNING", f"[{task.code}] {msg}", task_id=task.id)
            return

        # Step B: Check real-time available disk space
        ok, reason = self.disk.can_start_download(
            task.expected_size_bytes, rt.min_free_disk_gb, rt.max_torrent_size_gb
        )
        if not ok:
            # If an upload is currently in progress, always wait for it to release disk space
            uploading = await self.db.list_tasks_by_statuses([TaskStatus.UPLOADING])
            if uploading:
                if task.status != TaskStatus.WAITING_DISK or task.error_message != reason:
                    await self.db.update_task(
                        task.id, status=TaskStatus.WAITING_DISK, error_message=reason
                    )
                    await self.db.add_log(
                        "INFO", f"[{task.code}] 等待上一任务上传释放磁盘空间: {reason}", task_id=task.id
                    )
                return

            # No upload is running; check if disk can ever fit this torrent when download_dir is empty
            max_possible = self.disk.max_allowed_task_bytes(
                rt.min_free_disk_gb, rt.max_torrent_size_gb
            )
            if task.expected_size_bytes > max_possible:
                msg = (
                    f"种子体积 {task.expected_size_bytes / GB:.2f} GB 超过当前服务器可用空间上限 "
                    f"{max_possible / GB:.2f} GB，已自动跳过防爆盘"
                )
                await self.db.update_task(
                    task.id, status=TaskStatus.SKIPPED_TOO_LARGE, error_message=msg
                )
                await self.db.add_log("WARNING", f"[{task.code}] {msg}", task_id=task.id)
                return

            if task.status != TaskStatus.WAITING_DISK or task.error_message != reason:
                await self.db.update_task(
                    task.id, status=TaskStatus.WAITING_DISK, error_message=reason
                )
                await self.db.add_log(
                    "INFO", f"[{task.code}] 等待磁盘释放空间: {reason}", task_id=task.id
                )
            return

        # Step C: Prepare local directory, fetch previews, and write metadata.json
        task_dir = self.disk.build_task_dir(task.id, task.actress_name, task.code)
        remote_path = build_remote_path(
            rt.rclone_remote, rt.rclone_base_path, task.actress_name, task.code
        )
        await self.db.update_task(
            task.id,
            status=TaskStatus.FETCHING_PREVIEWS,
            local_dir=str(task_dir),
            remote_path=remote_path,
            error_message="",
        )
        await self.db.add_log(
            "INFO", f"[{task.code}] 开始抓取预览图并提交 aria2 下载", task_id=task.id
        )

        cover_url = task.cover_url
        preview_urls = list(task.preview_urls)
        if not preview_urls and task.source_url:
            try:
                det_cover, det_previews = await self.netflav.fetch_detail_previews(
                    task.source_url
                )
                if not cover_url and det_cover:
                    cover_url = det_cover
                if det_previews:
                    preview_urls = det_previews
                    await self.db.update_task(
                        task.id, cover_url=cover_url, preview_urls=preview_urls
                    )
            except Exception:
                pass

        try:
            saved_imgs, img_bytes = await self.netflav.download_previews(
                cover_url, preview_urls, task_dir
            )
            if img_bytes > 0:
                await self.db.add_bandwidth(downloaded_delta=img_bytes)
            if saved_imgs > 0:
                await self.db.add_log(
                    "INFO", f"[{task.code}] 已保存 {saved_imgs} 张封面/预览图", task_id=task.id
                )
        except Exception as exc:
            await self.db.add_log(
                "WARNING", f"[{task.code}] 预览图下载部分失败（继续视频下载）: {exc}", task_id=task.id
            )

        # Save structured metadata.json alongside media files
        metadata_file = task_dir / "metadata.json"
        metadata_file.write_text(
            json.dumps(
                {
                    "code": task.code,
                    "actress_name": task.actress_name,
                    "title": task.title,
                    "release_date": task.release_date,
                    "source_url": task.source_url,
                    "torrent_title": task.torrent_title,
                    "info_hash": task.info_hash,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        # Step D: Submit torrent to aria2
        try:
            gid = await self.aria2.add_work_torrent(
                task.torrent_url, task.magnet_uri, task_dir
            )
        except Exception as exc:
            self.disk.cleanup_task_dir(task_dir)
            await self.db.update_task(
                task.id,
                status=TaskStatus.FAILED_DOWNLOAD,
                error_message=f"提交 aria2 失败: {exc}",
            )
            await self.db.add_log(
                "ERROR", f"[{task.code}] 提交 aria2 失败: {exc}", task_id=task.id
            )
            return

        self._last_progress_ts[task.id] = time.monotonic()
        self._last_downloaded_bytes[task.id] = 0
        await self.db.update_task(
            task.id,
            status=TaskStatus.DOWNLOADING,
            aria2_gid=gid,
            download_progress=0.0,
            download_speed=0,
        )

    async def _poll_aria2_download(
        self, task: TaskRecord, rt: RuntimeSettingsModel
    ) -> bool:
        if not task.aria2_gid:
            await self.db.update_task(
                task.id,
                status=TaskStatus.FAILED_DOWNLOAD,
                error_message="缺少 aria2 GID",
            )
            return False

        try:
            info = await self.aria2.tell_status(task.aria2_gid)
        except Exception as exc:
            await self.db.add_log(
                "WARNING", f"[{task.code}] 查询 aria2 状态失败: {exc}", task_id=task.id
            )
            return False

        # Handle magnet metadata -> actual torrent GID transition
        followed_by = info.get("followedBy") or []
        if followed_by:
            new_gid = str(followed_by[0])
            await self.aria2.remove_download_result(task.aria2_gid)
            await self.db.update_task(task.id, aria2_gid=new_gid)
            return False

        aria_status = str(info.get("status", ""))
        total_len = int(info.get("totalLength", 0) or 0)
        completed_len = int(info.get("completedLength", 0) or 0)
        dl_speed = int(info.get("downloadSpeed", 0) or 0)
        seeders = int(info.get("numSeeders", 0) or 0)
        progress = (completed_len / total_len * 100.0) if total_len > 0 else 0.0

        prev_bytes = self._last_downloaded_bytes.get(task.id, task.downloaded_bytes)
        delta = max(0, completed_len - prev_bytes)
        if delta > 0:
            await self.db.add_bandwidth(downloaded_delta=delta)
            self._last_downloaded_bytes[task.id] = completed_len
            self._last_progress_ts[task.id] = time.monotonic()
        elif dl_speed > 0:
            self._last_progress_ts[task.id] = time.monotonic()
        elif task.id not in self._last_progress_ts:
            self._last_progress_ts[task.id] = time.monotonic()

        # Guard: if actual torrent size discovered via magnet exceeds disk limit, abort immediately!
        if total_len > 0:
            max_cfg = int(rt.max_torrent_size_gb * GB)
            if total_len > max_cfg:
                await self.aria2.force_remove(task.aria2_gid)
                self.disk.cleanup_task_dir(task.local_dir)
                msg = (
                    f"种子实际体积 ({total_len / GB:.2f} GB) 超过单任务限制 "
                    f"({rt.max_torrent_size_gb:.2f} GB)，已自动中止并清理空间"
                )
                await self.db.update_task(
                    task.id,
                    status=TaskStatus.SKIPPED_TOO_LARGE,
                    expected_size_bytes=total_len,
                    download_speed=0,
                    error_message=msg,
                )
                await self.db.add_log("WARNING", f"[{task.code}] {msg}", task_id=task.id)
                return False

        if aria_status == "complete":
            await self.aria2.remove_download_result(task.aria2_gid)
            self._last_progress_ts.pop(task.id, None)
            self._last_downloaded_bytes.pop(task.id, None)
            updated = await self.db.update_task(
                task.id,
                status=TaskStatus.UPLOADING,
                download_progress=100.0,
                download_speed=0,
                downloaded_bytes=max(completed_len, total_len),
                seeders=seeders,
                expected_size_bytes=total_len or task.expected_size_bytes,
            )
            await self.db.add_log(
                "INFO",
                f"[{task.code}] aria2 下载完成，开始 rclone 上传至 OneDrive",
                task_id=task.id,
            )
            if updated:
                await self._start_upload_job(updated)
            return True

        if aria_status in {"error", "removed"}:
            err_msg = info.get("errorMessage") or f"aria2 任务异常结束 ({aria_status})"
            await self.aria2.remove_download_result(task.aria2_gid)
            self.disk.cleanup_task_dir(task.local_dir)
            self._last_progress_ts.pop(task.id, None)
            self._last_downloaded_bytes.pop(task.id, None)
            await self.db.update_task(
                task.id,
                status=TaskStatus.FAILED_DOWNLOAD,
                download_speed=0,
                error_message=err_msg,
            )
            await self.db.add_log(
                "ERROR", f"[{task.code}] 下载失败并已清理临时文件: {err_msg}", task_id=task.id
            )
            return False

        # Stall timeout detection
        idle_seconds = time.monotonic() - self._last_progress_ts[task.id]
        if idle_seconds >= rt.stall_timeout_minutes * 60:
            await self.aria2.force_remove(task.aria2_gid)
            self.disk.cleanup_task_dir(task.local_dir)
            self._last_progress_ts.pop(task.id, None)
            self._last_downloaded_bytes.pop(task.id, None)
            msg = f"连续 {rt.stall_timeout_minutes} 分钟无下载速度（疑似死种），已中止并释放磁盘空间"
            await self.db.update_task(
                task.id,
                status=TaskStatus.FAILED_STALLED,
                download_speed=0,
                error_message=msg,
            )
            await self.db.add_log("WARNING", f"[{task.code}] {msg}", task_id=task.id)
            return False

        await self.db.update_task(
            task.id,
            download_progress=round(progress, 2),
            download_speed=dl_speed,
            downloaded_bytes=completed_len,
            seeders=seeders,
            expected_size_bytes=total_len or task.expected_size_bytes,
        )
        return False

    async def _start_upload_job(self, task: TaskRecord) -> None:
        if task.id in self._upload_jobs:
            return
        self._last_uploaded_bytes[task.id] = 0
        job = asyncio.create_task(
            self._run_upload(task), name=f"rclone-upload-{task.id}"
        )
        self._upload_jobs[task.id] = job

    async def _run_upload(self, task: TaskRecord) -> None:
        async def _on_progress(prog: RcloneProgress) -> None:
            prev = self._last_uploaded_bytes.get(task.id, 0)
            delta = max(0, prog.transferred_bytes - prev)
            if delta > 0:
                await self.db.add_bandwidth(uploaded_delta=delta)
                self._last_uploaded_bytes[task.id] = prog.transferred_bytes
            await self.db.update_task(
                task.id,
                upload_progress=prog.percent,
                upload_speed=prog.speed_bytes_per_sec,
                uploaded_bytes=prog.transferred_bytes,
            )

        try:
            rt = await self.db.get_runtime_settings(self.settings)
            # Always rebuild remote_path from latest runtime settings so switching
            # rclone_remote (e.g. onedrive -> sharepoint) takes effect on retry!
            remote_path = build_remote_path(
                rt.rclone_remote, rt.rclone_base_path, task.actress_name, task.code
            )
            if remote_path != task.remote_path:
                await self.db.update_task(task.id, remote_path=remote_path)
            total_uploaded = await self.rclone.move_directory(
                task_id=task.id,
                local_dir=Path(task.local_dir),
                remote_path=remote_path,
                on_progress=_on_progress,
            )
            prev = self._last_uploaded_bytes.get(task.id, 0)
            if total_uploaded > prev:
                await self.db.add_bandwidth(uploaded_delta=total_uploaded - prev)

            await self.db.update_task(
                task.id,
                status=TaskStatus.COMPLETED,
                remote_path=remote_path,
                upload_progress=100.0,
                upload_speed=0,
                uploaded_bytes=total_uploaded,
                error_message="",
                completed_at=utc_now_iso(),
            )
            await self.db.add_log(
                "INFO",
                f"[{task.code}] 已上传至 {remote_path} 并清理 VPS 本地文件",
                task_id=task.id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_text = str(exc)
            fatal = _is_fatal_upload_error(err_text)
            if fatal:
                self.queue_paused = True
                hint = (
                    "检测到 OneDrive 空间已满或授权失效，已自动暂停队列以防占满 VPS 磁盘。"
                    "请清理 OneDrive（含两级回收站）/ 扩容或切换 Drive 后，点击“续传 OneDrive”并恢复队列。"
                )
                msg = f"{hint} 原始错误: {err_text}"
            else:
                msg = f"rclone 上传失败（本地文件已保留，可重试上传）: {err_text}"
            await self.db.update_task(
                task.id,
                status=TaskStatus.FAILED_UPLOAD,
                upload_speed=0,
                error_message=msg,
            )
            await self.db.add_log(
                "ERROR", f"[{task.code}] rclone 上传失败: {msg}", task_id=task.id
            )
        finally:
            self._upload_jobs.pop(task.id, None)
            self._last_uploaded_bytes.pop(task.id, None)
            await self.broadcast_snapshot()

    async def cancel_task(self, task_id: int) -> TaskRecord | None:
        task = await self.db.get_task(task_id)
        if not task:
            return None

        if task.aria2_gid:
            await self.aria2.force_remove(task.aria2_gid)
        if task_id in self._upload_jobs:
            await self.rclone.cancel_task_upload(task_id)
            self._upload_jobs[task_id].cancel()
        if task.local_dir:
            self.disk.cleanup_task_dir(task.local_dir)

        updated = await self.db.update_task(
            task_id,
            status=TaskStatus.CANCELLED,
            download_speed=0,
            upload_speed=0,
            error_message="用户已手动取消并清理本地文件",
        )
        await self.db.add_log(
            "INFO", f"[{task.code}] 任务已取消并清理本地临时文件", task_id=task_id
        )
        await self.broadcast_snapshot()
        return updated

    async def retry_task(self, task_id: int) -> TaskRecord | None:
        task = await self.db.get_task(task_id)
        if not task:
            return None

        # If upload failed and local files still exist, retry upload directly without re-downloading!
        if (
            task.status == TaskStatus.FAILED_UPLOAD
            and task.local_dir
            and Path(task.local_dir).exists()
            and any(Path(task.local_dir).iterdir())
        ):
            rt = await self.db.get_runtime_settings(self.settings)
            new_remote_path = build_remote_path(
                rt.rclone_remote, rt.rclone_base_path, task.actress_name, task.code
            )
            updated = await self.db.update_task(
                task_id,
                status=TaskStatus.UPLOADING,
                remote_path=new_remote_path,
                upload_progress=0.0,
                upload_speed=0,
                error_message="",
            )
            if updated:
                await self._start_upload_job(updated)
            await self.db.add_log(
                "INFO",
                f"[{task.code}] 检测到本地文件完好，直接重试 rclone 上传至 {new_remote_path}",
                task_id=task_id,
            )
            await self.broadcast_snapshot()
            return updated

        # Otherwise clean local remnants and re-queue from start
        if task.local_dir:
            self.disk.cleanup_task_dir(task.local_dir)
        updated = await self.db.update_task(
            task_id,
            status=TaskStatus.PENDING,
            aria2_gid="",
            download_progress=0.0,
            download_speed=0,
            upload_progress=0.0,
            upload_speed=0,
            error_message="",
        )
        await self.db.add_log("INFO", f"[{task.code}] 已重新加入下载队列", task_id=task_id)
        await self.broadcast_snapshot()
        return updated

    async def cleanup_orphans(self) -> dict[str, int]:
        active = await self.db.list_tasks_by_statuses(
            [
                TaskStatus.FETCHING_PREVIEWS,
                TaskStatus.DOWNLOADING,
                TaskStatus.UPLOADING,
                TaskStatus.FAILED_UPLOAD,
            ]
        )
        active_dirs = {t.local_dir for t in active if t.local_dir}
        removed_items, freed_bytes = self.disk.cleanup_orphans(active_dirs)
        if removed_items > 0:
            await self.db.add_log(
                "INFO",
                f"清理孤立残留文件 {removed_items} 项，释放 {freed_bytes / GB:.2f} GB 空间",
            )
        await self.broadcast_snapshot()
        return {"removed_items": removed_items, "freed_bytes": freed_bytes}
