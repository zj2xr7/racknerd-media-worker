from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.services.rclone import (
    RcloneError,
    RcloneProgress,
    RcloneUploader,
    build_remote_path,
    parse_rclone_json_log_line,
)


def test_build_remote_path_sanitizes_illegal_chars() -> None:
    path = build_remote_path("onedrive:", "/MediaArchive/", 'Actress:Name/1?', "ssis-001")
    assert path == "onedrive:MediaArchive/Actress_Name_1_/SSIS-001"


def test_parse_rclone_json_log_line() -> None:
    line = json.dumps(
        {
            "level": "notice",
            "msg": "Transferred stats",
            "stats": {
                "bytes": 524288000,
                "totalBytes": 1048576000,
                "speed": 26214400.5,
                "eta": 20,
            },
        }
    )
    prog = parse_rclone_json_log_line(line)
    assert prog is not None
    assert prog.transferred_bytes == 524288000
    assert prog.total_bytes == 1048576000
    assert prog.percent == 50.0
    assert prog.speed_bytes_per_sec == 26214400
    assert prog.eta_seconds == 20.0
    assert parse_rclone_json_log_line("not json") is None


@pytest.mark.asyncio
async def test_rclone_move_cleans_local_only_on_success(tmp_path: Path) -> None:
    # Build a tiny Python wrapper script simulating rclone CLI
    fake_rclone = tmp_path / "fake_rclone.py"
    fake_rclone.write_text(
        """
import json, sys
mode = sys.argv[1]
if "--fail" in sys.argv:
    sys.stderr.write(json.dumps({"level": "error", "msg": "token expired"}) + "\\n")
    sys.exit(1)
sys.stderr.write(json.dumps({"level": "notice", "stats": {"bytes": 500, "totalBytes": 1000, "speed": 500}}) + "\\n")
sys.stderr.write(json.dumps({"level": "notice", "stats": {"bytes": 1000, "totalBytes": 1000, "speed": 1000}}) + "\\n")
sys.exit(0)
""".strip(),
        encoding="utf-8",
    )

    # Case 1: Success -> reports progress and deletes local directory
    task_dir_ok = tmp_path / "task_ok"
    task_dir_ok.mkdir()
    (task_dir_ok / "video.mp4").write_bytes(b"0" * 1000)
    (task_dir_ok / "video.mp4.aria2").write_bytes(b"meta")

    uploader = RcloneUploader(binary=sys.executable)
    # Inject script path via config_path trick? Better: subclass _base_cmd cleanly.
    uploader._base_cmd = lambda: [sys.executable, str(fake_rclone)]  # type: ignore[method-assign]

    seen: list[RcloneProgress] = []

    async def on_prog(p: RcloneProgress) -> None:
        seen.append(p)

    uploaded = await uploader.move_directory(
        task_id=1,
        local_dir=task_dir_ok,
        remote_path="onedrive:Media/A/SSIS-001",
        on_progress=on_prog,
    )
    assert uploaded >= 1000
    assert len(seen) == 2
    assert seen[-1].percent == 100.0
    assert not task_dir_ok.exists()

    # Case 2: Failure -> raises RcloneError and PRESERVES local directory!
    task_dir_fail = tmp_path / "task_fail"
    task_dir_fail.mkdir()
    (task_dir_fail / "video.mp4").write_bytes(b"1" * 1000)
    uploader._base_cmd = lambda: [sys.executable, str(fake_rclone), "--fail"]  # type: ignore[method-assign]

    with pytest.raises(RcloneError, match="token expired"):
        await uploader.move_directory(
            task_id=2,
            local_dir=task_dir_fail,
            remote_path="onedrive:Media/A/SSIS-002",
        )
    assert task_dir_fail.exists()
    assert (task_dir_fail / "video.mp4").exists()
