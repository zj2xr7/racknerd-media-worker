from __future__ import annotations

import re
import shutil
from pathlib import Path

from app.models import DiskStatus

GB = 1024 ** 3
INVALID_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def sanitize_path_segment(name: str, fallback: str = "unknown") -> str:
    cleaned = INVALID_PATH_CHARS_RE.sub("_", (name or "").strip())
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return fallback
    return cleaned[:120]


def dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                continue
    return total


class DiskGuard:
    """Enforces strict disk budget for low-storage VPS environments (e.g. 20.94 GB)."""

    def __init__(self, download_dir: Path) -> None:
        self.download_dir = download_dir

    def get_disk_status(
        self, min_free_disk_gb: float, max_torrent_size_gb: float
    ) -> DiskStatus:
        self.download_dir.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(self.download_dir)
        min_free_bytes = int(min_free_disk_gb * GB)
        max_cfg_bytes = int(max_torrent_size_gb * GB)
        dynamic_usable = max(0, usage.free - min_free_bytes)
        usable_bytes = min(dynamic_usable, max_cfg_bytes)
        return DiskStatus(
            total_bytes=usage.total,
            used_bytes=usage.used,
            free_bytes=usage.free,
            min_free_bytes=min_free_bytes,
            usable_bytes=usable_bytes,
            local_download_dir_bytes=dir_size_bytes(self.download_dir),
        )

    def max_allowed_task_bytes(
        self, min_free_disk_gb: float, max_torrent_size_gb: float
    ) -> int:
        """Theoretical max single-torrent size assuming download_dir is empty."""
        status = self.get_disk_status(min_free_disk_gb, max_torrent_size_gb)
        free_if_empty = status.free_bytes + status.local_download_dir_bytes
        theoretical_usable = max(0, free_if_empty - status.min_free_bytes)
        return min(theoretical_usable, int(max_torrent_size_gb * GB))

    def can_start_download(
        self,
        expected_size_bytes: int,
        min_free_disk_gb: float,
        max_torrent_size_gb: float,
    ) -> tuple[bool, str]:
        status = self.get_disk_status(min_free_disk_gb, max_torrent_size_gb)
        max_cfg_bytes = int(max_torrent_size_gb * GB)
        if expected_size_bytes > max_cfg_bytes:
            return (
                False,
                f"种子体积 ({expected_size_bytes / GB:.2f} GB) 超过单任务上限 ({max_torrent_size_gb:.2f} GB)",
            )
        if expected_size_bytes > 0 and (
            status.free_bytes - expected_size_bytes < status.min_free_bytes
        ):
            return (
                False,
                f"当前可用空间不足：剩余 {status.free_bytes / GB:.2f} GB，"
                f"需要 {expected_size_bytes / GB:.2f} GB + 安全余量 {min_free_disk_gb:.2f} GB",
            )
        if status.free_bytes <= status.min_free_bytes:
            return (
                False,
                f"磁盘剩余空间 ({status.free_bytes / GB:.2f} GB) 已低于安全余量 ({min_free_disk_gb:.2f} GB)",
            )
        return True, "ok"

    def build_task_dir(self, task_id: int, actress_name: str, code: str) -> Path:
        safe_actress = sanitize_path_segment(actress_name, "actress")
        safe_code = sanitize_path_segment(code.upper(), f"task_{task_id}")
        task_dir = self.download_dir / f"task_{task_id}_{safe_actress}_{safe_code}"
        task_dir.mkdir(parents=True, exist_ok=True)
        return task_dir

    def cleanup_task_dir(self, task_dir: Path | str) -> int:
        if not task_dir:
            return 0
        path = Path(task_dir)
        try:
            resolved = path.resolve()
            base_resolved = self.download_dir.resolve()
            if base_resolved not in resolved.parents and resolved != base_resolved:
                return 0
        except OSError:
            return 0
        if not path.exists():
            return 0
        freed = dir_size_bytes(path)
        shutil.rmtree(path, ignore_errors=True)
        return freed

    def cleanup_orphans(self, active_dirs: set[str]) -> tuple[int, int]:
        """Remove stale task folders and leftover .aria2/.torrent files not owned by active tasks."""
        self.download_dir.mkdir(parents=True, exist_ok=True)
        normalized_active: set[Path] = set()
        for d in active_dirs:
            if d:
                try:
                    normalized_active.add(Path(d).resolve())
                except OSError:
                    continue

        removed_items = 0
        freed_bytes = 0
        for child in list(self.download_dir.iterdir()):
            try:
                resolved = child.resolve()
            except OSError:
                continue
            if resolved in normalized_active:
                continue
            if child.is_dir():
                freed_bytes += dir_size_bytes(child)
                shutil.rmtree(child, ignore_errors=True)
                removed_items += 1
            elif child.is_file() and child.suffix.lower() in {".aria2", ".torrent", ".tmp"}:
                try:
                    freed_bytes += child.stat().st_size
                    child.unlink()
                    removed_items += 1
                except OSError:
                    continue
        return removed_items, freed_bytes
