from __future__ import annotations

import asyncio
import shutil
from collections import namedtuple
from pathlib import Path

import pytest

from app.config import Settings
from app.database import Database
from app.models import EnqueueTaskItem, TaskStatus
from app.services.disk import DiskGuard, GB
from app.services.rclone import RcloneError, RcloneProgress
from app.services.worker import PipelineWorker

DiskUsage = namedtuple("usage", ["total", "used", "free"])


class FakeNetflav:
    async def fetch_detail_previews(self, source_url: str) -> tuple[str, list[str]]:
        return "", []

    async def download_previews(self, cover_url, preview_urls, dest_dir: Path):
        (dest_dir / "cover.jpg").write_bytes(b"jpg-data")
        return 1, 8


class FakeAria2:
    def __init__(self) -> None:
        self.add_calls: list[tuple[str, Path]] = []
        self.statuses: dict[str, dict] = {}
        self.removed: list[str] = []

    async def add_work_torrent(self, torrent_url: str, magnet_uri: str, save_dir: Path) -> str:
        gid = f"gid-{len(self.add_calls) + 1}"
        self.add_calls.append((torrent_url or magnet_uri, save_dir))
        self.statuses[gid] = {
            "gid": gid,
            "status": "active",
            "totalLength": str(5 * GB),
            "completedLength": str(1 * GB),
            "downloadSpeed": str(50 * 1024 * 1024),
            "numSeeders": "10",
        }
        return gid

    async def tell_status(self, gid: str) -> dict:
        return self.statuses[gid]

    async def force_remove(self, gid: str) -> None:
        self.removed.append(gid)

    async def remove_download_result(self, gid: str) -> None:
        self.removed.append(gid)


class FakeRclone:
    def __init__(self, on_complete_hook=None) -> None:
        self.fail_next = False
        self.release_event = asyncio.Event()
        self.started_event = asyncio.Event()
        self.calls: list[tuple[int, Path, str]] = []
        self.on_complete_hook = on_complete_hook

    async def cancel_task_upload(self, task_id: int) -> None:
        pass

    async def move_directory(self, task_id: int, local_dir: Path, remote_path: str, on_progress=None) -> int:
        self.calls.append((task_id, local_dir, remote_path))
        self.started_event.set()
        await self.release_event.wait()
        if self.fail_next:
            self.fail_next = False
            raise RcloneError("temporary OneDrive 503")
        if on_progress:
            await on_progress(
                RcloneProgress(
                    transferred_bytes=5 * GB,
                    total_bytes=5 * GB,
                    percent=100.0,
                    speed_bytes_per_sec=40 * 1024 * 1024,
                )
            )
        shutil.rmtree(local_dir, ignore_errors=True)
        if self.on_complete_hook:
            self.on_complete_hook()
        return 5 * GB


@pytest.mark.asyncio
async def test_20_94gb_disk_budget_and_serial_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate RackNerd VPS with exactly 20.94 GB free disk
    simulated_free = {"bytes": int(20.94 * GB)}

    def fake_disk_usage(_path):
        total = int(30.0 * GB)
        free = simulated_free["bytes"]
        return DiskUsage(total=total, used=total - free, free=free)

    monkeypatch.setattr(shutil, "disk_usage", fake_disk_usage)

    cfg = Settings(
        database_path=tmp_path / "test.db",
        download_dir=tmp_path / "downloads",
        min_free_disk_gb=3.5,
        max_torrent_size_gb=16.5,
        enable_background_worker=False,
    )
    cfg.ensure_directories()
    db = Database(cfg.database_path)
    await db.connect()

    def free_disk_after_upload() -> None:
        simulated_free["bytes"] = int(20.94 * GB)

    aria2 = FakeAria2()
    rclone = FakeRclone(on_complete_hook=free_disk_after_upload)
    worker = PipelineWorker(
        settings=cfg,
        db=db,
        disk=DiskGuard(cfg.download_dir),
        netflav=FakeNetflav(),  # type: ignore[arg-type]
        aria2=aria2,  # type: ignore[arg-type]
        rclone=rclone,  # type: ignore[arg-type]
    )

    try:
        tasks = await db.create_tasks(
            [
                # Task 1: 19 GB -> exceeds 16.5 GB budget -> SKIPPED_TOO_LARGE
                EnqueueTaskItem(
                    actress_name="ActressA",
                    code="SSIS-999",
                    torrent_title="SSIS-999 4K 19GB",
                    magnet_uri="magnet:?xt=urn:btih:1111",
                    expected_size_bytes=int(19.0 * GB),
                ),
                # Task 2: 10 GB -> fits in 20.94 GB
                EnqueueTaskItem(
                    actress_name="ActressA",
                    code="SSIS-001",
                    torrent_title="SSIS-001 10GB",
                    magnet_uri="magnet:?xt=urn:btih:2222",
                    expected_size_bytes=int(10.0 * GB),
                ),
                # Task 3: 9 GB -> cannot start while Task 2 occupies 10 GB (10.94 - 9 < 3.5 GB)
                EnqueueTaskItem(
                    actress_name="ActressA",
                    code="SSIS-002",
                    torrent_title="SSIS-002 9GB",
                    magnet_uri="magnet:?xt=urn:btih:3333",
                    expected_size_bytes=int(9.0 * GB),
                ),
            ]
        )

        # Tick 1: Task 1 is skipped as too large
        await worker.step_once()
        t1 = await db.get_task(tasks[0].id)
        assert t1 is not None and t1.status == TaskStatus.SKIPPED_TOO_LARGE
        assert len(aria2.add_calls) == 0

        # Tick 2: Task 2 starts downloading
        await worker.step_once()
        t2 = await db.get_task(tasks[1].id)
        assert t2 is not None and t2.status == TaskStatus.DOWNLOADING
        assert len(aria2.add_calls) == 1

        # Simulate Task 2 occupying 10 GB and completing download
        simulated_free["bytes"] = int(10.94 * GB)
        aria2.statuses[t2.aria2_gid]["status"] = "complete"
        aria2.statuses[t2.aria2_gid]["completedLength"] = str(10 * GB)
        aria2.statuses[t2.aria2_gid]["totalLength"] = str(10 * GB)

        # Tick 3: Task 2 moves to UPLOADING (defers next dispatch by one tick)
        await worker.step_once()
        await asyncio.wait_for(rclone.started_event.wait(), timeout=2.0)
        t2_up = await db.get_task(tasks[1].id)
        assert t2_up is not None and t2_up.status == TaskStatus.UPLOADING

        # Tick 4: While Task 2 uploads, Task 3 checks disk and enters WAITING_DISK
        await worker.step_once()
        t3_wait = await db.get_task(tasks[2].id)
        assert t3_wait is not None and t3_wait.status == TaskStatus.WAITING_DISK
        assert len(aria2.add_calls) == 1  # Task 3 MUST NOT start yet!

        # Release upload -> deletes Task 2 files & restores 20.94 GB free disk
        rclone.release_event.set()
        await asyncio.sleep(0.05)

        t2_done = await db.get_task(tasks[1].id)
        assert t2_done is not None and t2_done.status == TaskStatus.COMPLETED

        # Tick 4: Now disk is free again -> Task 3 transitions WAITING_DISK -> DOWNLOADING
        await worker.step_once()
        t3_dl = await db.get_task(tasks[2].id)
        assert t3_dl is not None and t3_dl.status == TaskStatus.DOWNLOADING
        assert len(aria2.add_calls) == 2

        # Bandwidth summary reflects downloaded + uploaded bytes
        bw = await db.get_bandwidth_summary()
        assert bw.today_downloaded_bytes > 0
        assert bw.today_uploaded_bytes >= 5 * GB
    finally:
        await worker.stop()
        await db.close()


@pytest.mark.asyncio
async def test_failed_upload_retry_skips_redownload(tmp_path: Path) -> None:
    cfg = Settings(
        database_path=tmp_path / "retry.db",
        download_dir=tmp_path / "downloads",
        enable_background_worker=False,
    )
    cfg.ensure_directories()
    db = Database(cfg.database_path)
    await db.connect()

    aria2 = FakeAria2()
    rclone = FakeRclone()
    rclone.fail_next = True
    rclone.release_event.set()

    worker = PipelineWorker(
        settings=cfg,
        db=db,
        disk=DiskGuard(cfg.download_dir),
        netflav=FakeNetflav(),  # type: ignore[arg-type]
        aria2=aria2,  # type: ignore[arg-type]
        rclone=rclone,  # type: ignore[arg-type]
    )

    try:
        created = await db.create_tasks(
            [
                EnqueueTaskItem(
                    actress_name="ActressB",
                    code="ABP-100",
                    torrent_title="ABP-100",
                    magnet_uri="magnet:?xt=urn:btih:9999",
                    expected_size_bytes=int(2 * GB),
                )
            ]
        )
        task = created[0]

        await worker.step_once()  # Dispatches to aria2
        task_dl = await db.get_task(task.id)
        assert task_dl is not None
        (Path(task_dl.local_dir) / "video.mp4").write_bytes(b"video-content")
        aria2.statuses[task_dl.aria2_gid]["status"] = "complete"

        await worker.step_once()  # Enters UPLOADING and fails once
        await asyncio.sleep(0.05)

        failed = await db.get_task(task.id)
        assert failed is not None and failed.status == TaskStatus.FAILED_UPLOAD
        assert Path(failed.local_dir).exists()

        # Switch runtime remote from onedrive -> sharepoint before retrying
        from app.models import RuntimeSettingsUpdate

        await db.update_runtime_settings(
            cfg, RuntimeSettingsUpdate(rclone_remote="sharepoint", rclone_base_path="Vault")
        )

        # Retry should resume upload directly to the NEW remote without calling aria2 again
        await worker.retry_task(task.id)
        await asyncio.sleep(0.05)

        completed = await db.get_task(task.id)
        assert completed is not None and completed.status == TaskStatus.COMPLETED
        assert completed.remote_path == "sharepoint:Vault/ActressB/ABP-100"
        assert rclone.calls[-1][2] == "sharepoint:Vault/ActressB/ABP-100"
        assert len(aria2.add_calls) == 1
        assert len(rclone.calls) == 2
        assert not Path(failed.local_dir).exists()
    finally:
        await worker.stop()
        await db.close()


@pytest.mark.asyncio
async def test_quota_limit_upload_error_auto_pauses_queue(tmp_path: Path) -> None:
    cfg = Settings(
        database_path=tmp_path / "quota.db",
        download_dir=tmp_path / "downloads",
        enable_background_worker=False,
    )
    cfg.ensure_directories()
    db = Database(cfg.database_path)
    await db.connect()

    class QuotaFullRclone(FakeRclone):
        async def move_directory(self, task_id, local_dir, remote_path, on_progress=None):
            raise RcloneError("failed to make directory: quotaLimitReached: Quota limit reached")

    aria2 = FakeAria2()
    worker = PipelineWorker(
        settings=cfg,
        db=db,
        disk=DiskGuard(cfg.download_dir),
        netflav=FakeNetflav(),  # type: ignore[arg-type]
        aria2=aria2,  # type: ignore[arg-type]
        rclone=QuotaFullRclone(),  # type: ignore[arg-type]
    )

    try:
        created = await db.create_tasks(
            [
                EnqueueTaskItem(
                    actress_name="ActressC",
                    code="MIDA-669",
                    torrent_title="MIDA-669",
                    magnet_uri="magnet:?xt=urn:btih:aaaa",
                    expected_size_bytes=int(5 * GB),
                ),
                EnqueueTaskItem(
                    actress_name="ActressC",
                    code="MIDA-633",
                    torrent_title="MIDA-633",
                    magnet_uri="magnet:?xt=urn:btih:bbbb",
                    expected_size_bytes=int(5 * GB),
                ),
            ]
        )
        await worker.step_once()  # Dispatches MIDA-669
        t1 = await db.get_task(created[0].id)
        assert t1 is not None
        (Path(t1.local_dir) / "video.mp4").write_bytes(b"data")
        aria2.statuses[t1.aria2_gid]["status"] = "complete"

        await worker.step_once()  # Starts upload -> hits quotaLimitReached
        await asyncio.sleep(0.05)

        assert worker.queue_paused is True
        t1_failed = await db.get_task(created[0].id)
        assert t1_failed is not None and t1_failed.status == TaskStatus.FAILED_UPLOAD
        assert Path(t1_failed.local_dir).exists()

        # Subsequent tick must NOT start MIDA-633 while queue is auto-paused
        await worker.step_once()
        t2 = await db.get_task(created[1].id)
        assert t2 is not None and t2.status == TaskStatus.PENDING
        assert len(aria2.add_calls) == 1
    finally:
        await worker.stop()
        await db.close()
