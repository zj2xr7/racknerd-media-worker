from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.disk import dir_size_bytes, sanitize_path_segment


@dataclass
class RcloneProgress:
    transferred_bytes: int = 0
    total_bytes: int = 0
    percent: float = 0.0
    speed_bytes_per_sec: int = 0
    eta_seconds: float | None = None


class RcloneError(RuntimeError):
    """Raised when rclone move or health check fails."""


def build_remote_path(
    remote: str, base_path: str, actress_name: str, code: str
) -> str:
    clean_remote = remote.strip().rstrip(":")
    clean_base = base_path.strip().strip("/")
    safe_actress = sanitize_path_segment(actress_name, "UnknownActress")
    safe_code = sanitize_path_segment(code.upper(), "UNKNOWN")
    if clean_base:
        return f"{clean_remote}:{clean_base}/{safe_actress}/{safe_code}"
    return f"{clean_remote}:{safe_actress}/{safe_code}"


def parse_rclone_json_log_line(line: str) -> RcloneProgress | None:
    text = (line or "").strip()
    if not text or not text.startswith("{"):
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None

    stats = payload.get("stats")
    if not isinstance(stats, dict):
        return None

    transferred = int(stats.get("bytes", 0) or 0)
    total = int(stats.get("totalBytes", 0) or 0)
    speed = int(float(stats.get("speed", 0) or 0))
    eta = stats.get("eta")
    percent = (transferred / total * 100.0) if total > 0 else 0.0
    return RcloneProgress(
        transferred_bytes=transferred,
        total_bytes=total,
        percent=min(100.0, round(percent, 2)),
        speed_bytes_per_sec=max(0, speed),
        eta_seconds=float(eta) if isinstance(eta, (int, float)) else None,
    )


class RcloneUploader:
    def __init__(
        self,
        binary: str = "rclone",
        config_path: str = "",
        transfers: int = 2,
        onedrive_chunk_size: str = "20M",
        tpslimit: float = 4.0,
    ) -> None:
        self.binary = binary
        self.config_path = config_path.strip()
        self.transfers = transfers
        self.onedrive_chunk_size = onedrive_chunk_size
        self.tpslimit = tpslimit
        self._active_procs: dict[int, asyncio.subprocess.Process] = {}

    def _base_cmd(self) -> list[str]:
        cmd = [self.binary]
        if self.config_path:
            cmd.extend(["--config", self.config_path])
        return cmd

    async def cancel_task_upload(self, task_id: int) -> None:
        proc = self._active_procs.get(task_id)
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                proc.kill()

    async def move_directory(
        self,
        task_id: int,
        local_dir: Path,
        remote_path: str,
        on_progress: Callable[[RcloneProgress], Awaitable[None]] | None = None,
    ) -> int:
        """
        Upload local_dir to OneDrive via `rclone move` (which verifies hash and deletes source files).
        Only removes remaining excluded debris (.aria2/.torrent/empty dirs) after exit code 0.
        Returns total uploaded bytes.
        """
        if not local_dir.exists():
            raise RcloneError(f"本地目录不存在: {local_dir}")

        initial_bytes = dir_size_bytes(local_dir)
        cmd = self._base_cmd() + [
            "move",
            str(local_dir),
            remote_path,
            "--delete-empty-src-dirs",
            "--stats=2s",
            "--stats-log-level=NOTICE",
            "--use-json-log",
            f"--transfers={self.transfers}",
            f"--onedrive-chunk-size={self.onedrive_chunk_size}",
            f"--tpslimit={self.tpslimit}",
            "--retries=5",
            "--low-level-retries=10",
            "--exclude=*.aria2",
            "--exclude=*.torrent",
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_procs[task_id] = proc
        error_lines: list[str] = []
        last_transferred = 0

        try:
            assert proc.stderr is not None
            while True:
                raw_line = await proc.stderr.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                progress = parse_rclone_json_log_line(line)
                if progress is not None:
                    last_transferred = max(last_transferred, progress.transferred_bytes)
                    if on_progress:
                        await on_progress(progress)
                elif line:
                    try:
                        parsed = json.loads(line)
                        if parsed.get("level") in {"error", "warning"}:
                            error_lines.append(str(parsed.get("msg", line)))
                    except json.JSONDecodeError:
                        error_lines.append(line)

            rc = await proc.wait()
        finally:
            self._active_procs.pop(task_id, None)

        if rc != 0:
            detail = " | ".join(error_lines[-5:]) or f"rclone exited with code {rc}"
            raise RcloneError(detail)

        # Clean up any leftover excluded files (.aria2, .torrent) and empty dirs ONLY on rc == 0
        shutil.rmtree(local_dir, ignore_errors=True)
        return max(last_transferred, initial_bytes)

    async def health_check(self, remote: str) -> dict[str, Any]:
        clean_remote = remote.strip().rstrip(":")
        cmd = self._base_cmd() + ["about", f"{clean_remote}:", "--json"]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        except FileNotFoundError:
            return {"ok": False, "error": f"未找到 rclone 可执行文件 ({self.binary})"}
        except asyncio.TimeoutError:
            return {"ok": False, "error": "rclone about 超时（20s）"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            return {"ok": False, "error": err or f"rclone 返回错误码 {proc.returncode}"}

        try:
            info = json.loads(stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            info = {}
        return {"ok": True, "remote": clean_remote, "quota": info}
