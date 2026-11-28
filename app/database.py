from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from app.config import Settings
from app.models import (
    BandwidthSummary,
    EnqueueTaskItem,
    LogEntry,
    RuntimeSettingsModel,
    RuntimeSettingsUpdate,
    TaskRecord,
    TaskStatus,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actress_name TEXT NOT NULL,
    code TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    release_date TEXT NOT NULL DEFAULT '',
    cover_url TEXT NOT NULL DEFAULT '',
    preview_urls_json TEXT NOT NULL DEFAULT '[]',
    source_url TEXT NOT NULL DEFAULT '',
    torrent_title TEXT NOT NULL DEFAULT '',
    torrent_url TEXT NOT NULL DEFAULT '',
    magnet_uri TEXT NOT NULL DEFAULT '',
    info_hash TEXT NOT NULL DEFAULT '',
    expected_size_bytes INTEGER NOT NULL DEFAULT 0,
    aria2_gid TEXT NOT NULL DEFAULT '',
    local_dir TEXT NOT NULL DEFAULT '',
    remote_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING',
    download_progress REAL NOT NULL DEFAULT 0.0,
    download_speed INTEGER NOT NULL DEFAULT 0,
    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
    upload_progress REAL NOT NULL DEFAULT 0.0,
    upload_speed INTEGER NOT NULL DEFAULT 0,
    uploaded_bytes INTEGER NOT NULL DEFAULT 0,
    seeders INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_code ON tasks(code);

CREATE TABLE IF NOT EXISTS bandwidth_daily (
    day TEXT PRIMARY KEY,
    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
    uploaded_bytes INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS runtime_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL DEFAULT 'INFO',
    task_id INTEGER,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    @staticmethod
    def _row_to_task(row: aiosqlite.Row) -> TaskRecord:
        try:
            preview_urls = json.loads(row["preview_urls_json"] or "[]")
            if not isinstance(preview_urls, list):
                preview_urls = []
        except json.JSONDecodeError:
            preview_urls = []

        return TaskRecord(
            id=row["id"],
            actress_name=row["actress_name"],
            code=row["code"],
            title=row["title"],
            release_date=row["release_date"],
            cover_url=row["cover_url"],
            preview_urls=preview_urls,
            source_url=row["source_url"],
            torrent_title=row["torrent_title"],
            torrent_url=row["torrent_url"],
            magnet_uri=row["magnet_uri"],
            info_hash=row["info_hash"],
            expected_size_bytes=row["expected_size_bytes"],
            aria2_gid=row["aria2_gid"],
            local_dir=row["local_dir"],
            remote_path=row["remote_path"],
            status=TaskStatus(row["status"]),
            download_progress=row["download_progress"],
            download_speed=row["download_speed"],
            downloaded_bytes=row["downloaded_bytes"],
            upload_progress=row["upload_progress"],
            upload_speed=row["upload_speed"],
            uploaded_bytes=row["uploaded_bytes"],
            seeders=row["seeders"],
            error_message=row["error_message"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
        )

    async def create_tasks(self, items: list[EnqueueTaskItem]) -> list[TaskRecord]:
        now = utc_now_iso()
        created_ids: list[int] = []
        async with self._lock:
            for item in items:
                cursor = await self.conn.execute(
                    """
                    INSERT INTO tasks (
                        actress_name, code, title, release_date, cover_url,
                        preview_urls_json, source_url, torrent_title, torrent_url,
                        magnet_uri, info_hash, expected_size_bytes, status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.actress_name.strip(),
                        item.code.strip().upper(),
                        item.title.strip(),
                        item.release_date.strip(),
                        item.cover_url.strip(),
                        json.dumps(item.preview_urls, ensure_ascii=False),
                        item.source_url.strip(),
                        item.torrent_title.strip(),
                        item.torrent_url.strip(),
                        item.magnet_uri.strip(),
                        item.info_hash.strip().lower(),
                        max(0, int(item.expected_size_bytes)),
                        TaskStatus.PENDING.value,
                        now,
                        now,
                    ),
                )
                if cursor.lastrowid is not None:
                    created_ids.append(cursor.lastrowid)
            await self.conn.commit()

        result: list[TaskRecord] = []
        for tid in created_ids:
            rec = await self.get_task(tid)
            if rec:
                result.append(rec)
        return result

    async def get_task(self, task_id: int) -> TaskRecord | None:
        async with self.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return self._row_to_task(row) if row else None

    async def list_tasks(
        self, status: TaskStatus | None = None, limit: int = 200
    ) -> list[TaskRecord]:
        if status is not None:
            query = "SELECT * FROM tasks WHERE status = ? ORDER BY id DESC LIMIT ?"
            params: tuple[Any, ...] = (status.value, limit)
        else:
            query = "SELECT * FROM tasks ORDER BY id DESC LIMIT ?"
            params = (limit,)
        async with self.conn.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [self._row_to_task(r) for r in rows]

    async def list_tasks_by_statuses(
        self, statuses: list[TaskStatus]
    ) -> list[TaskRecord]:
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        query = f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY id ASC"
        async with self.conn.execute(
            query, tuple(s.value for s in statuses)
        ) as cursor:
            rows = await cursor.fetchall()
            return [self._row_to_task(r) for r in rows]

    async def update_task(self, task_id: int, **fields: Any) -> TaskRecord | None:
        if not fields:
            return await self.get_task(task_id)

        allowed = {
            "title",
            "cover_url",
            "preview_urls_json",
            "aria2_gid",
            "local_dir",
            "remote_path",
            "status",
            "download_progress",
            "download_speed",
            "downloaded_bytes",
            "upload_progress",
            "upload_speed",
            "uploaded_bytes",
            "seeders",
            "error_message",
            "completed_at",
            "expected_size_bytes",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k == "preview_urls":
                updates["preview_urls_json"] = json.dumps(v, ensure_ascii=False)
            elif k in allowed:
                updates[k] = v.value if isinstance(v, TaskStatus) else v

        if not updates:
            return await self.get_task(task_id)

        updates["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [task_id]

        async with self._lock:
            await self.conn.execute(
                f"UPDATE tasks SET {cols} WHERE id = ?", tuple(values)
            )
            await self.conn.commit()
        return await self.get_task(task_id)

    async def delete_task(self, task_id: int) -> bool:
        async with self._lock:
            cursor = await self.conn.execute(
                "DELETE FROM tasks WHERE id = ?", (task_id,)
            )
            await self.conn.commit()
            return cursor.rowcount > 0

    async def get_completed_codes(self) -> set[str]:
        async with self.conn.execute(
            "SELECT DISTINCT code FROM tasks WHERE status = ?",
            (TaskStatus.COMPLETED.value,),
        ) as cursor:
            rows = await cursor.fetchall()
            return {row["code"].upper() for row in rows}

    async def get_task_counts(self) -> dict[str, int]:
        async with self.conn.execute(
            "SELECT status, COUNT(*) as cnt FROM tasks GROUP BY status"
        ) as cursor:
            rows = await cursor.fetchall()
            return {row["status"]: int(row["cnt"]) for row in rows}

    async def add_bandwidth(
        self, downloaded_delta: int = 0, uploaded_delta: int = 0
    ) -> None:
        dl = max(0, int(downloaded_delta))
        ul = max(0, int(uploaded_delta))
        if dl == 0 and ul == 0:
            return
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO bandwidth_daily (day, downloaded_bytes, uploaded_bytes)
                VALUES (?, ?, ?)
                ON CONFLICT(day) DO UPDATE SET
                    downloaded_bytes = downloaded_bytes + excluded.downloaded_bytes,
                    uploaded_bytes = uploaded_bytes + excluded.uploaded_bytes
                """,
                (day, dl, ul),
            )
            await self.conn.commit()

    async def get_bandwidth_summary(self) -> BandwidthSummary:
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        month_prefix = now.strftime("%Y-%m") + "%"

        async with self.conn.execute(
            "SELECT downloaded_bytes, uploaded_bytes FROM bandwidth_daily WHERE day = ?",
            (today,),
        ) as cur:
            row = await cur.fetchone()
            today_dl = int(row["downloaded_bytes"]) if row else 0
            today_ul = int(row["uploaded_bytes"]) if row else 0

        async with self.conn.execute(
            """
            SELECT COALESCE(SUM(downloaded_bytes), 0) AS dl,
                   COALESCE(SUM(uploaded_bytes), 0) AS ul
            FROM bandwidth_daily WHERE day LIKE ?
            """,
            (month_prefix,),
        ) as cur:
            row = await cur.fetchone()
            month_dl = int(row["dl"]) if row else 0
            month_ul = int(row["ul"]) if row else 0

        async with self.conn.execute(
            """
            SELECT COALESCE(SUM(downloaded_bytes), 0) AS dl,
                   COALESCE(SUM(uploaded_bytes), 0) AS ul
            FROM bandwidth_daily
            """
        ) as cur:
            row = await cur.fetchone()
            total_dl = int(row["dl"]) if row else 0
            total_ul = int(row["ul"]) if row else 0

        return BandwidthSummary(
            today_downloaded_bytes=today_dl,
            today_uploaded_bytes=today_ul,
            month_downloaded_bytes=month_dl,
            month_uploaded_bytes=month_ul,
            total_downloaded_bytes=total_dl,
            total_uploaded_bytes=total_ul,
        )

    async def get_runtime_settings(self, defaults: Settings) -> RuntimeSettingsModel:
        base = {
            "rclone_remote": defaults.rclone_remote,
            "rclone_base_path": defaults.rclone_base_path,
            "min_free_disk_gb": defaults.min_free_disk_gb,
            "max_torrent_size_gb": defaults.max_torrent_size_gb,
            "stall_timeout_minutes": defaults.stall_timeout_minutes,
            "sukebei_uploader": defaults.sukebei_uploader,
            "prefer_chinese_sub": defaults.prefer_chinese_sub,
        }
        async with self.conn.execute(
            "SELECT key, value FROM runtime_settings"
        ) as cursor:
            rows = await cursor.fetchall()
            for row in rows:
                if row["key"] in base:
                    try:
                        base[row["key"]] = json.loads(row["value"])
                    except json.JSONDecodeError:
                        base[row["key"]] = row["value"]
        return RuntimeSettingsModel(**base)

    async def update_runtime_settings(
        self, defaults: Settings, patch: RuntimeSettingsUpdate
    ) -> RuntimeSettingsModel:
        data = patch.model_dump(exclude_none=True)
        if data:
            async with self._lock:
                for key, value in data.items():
                    await self.conn.execute(
                        """
                        INSERT INTO runtime_settings (key, value) VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        """,
                        (key, json.dumps(value)),
                    )
                await self.conn.commit()
        return await self.get_runtime_settings(defaults)

    async def add_log(
        self, level: str, message: str, task_id: int | None = None
    ) -> LogEntry:
        now = utc_now_iso()
        async with self._lock:
            cursor = await self.conn.execute(
                """
                INSERT INTO event_logs (level, task_id, message, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (level.upper(), task_id, message, now),
            )
            # Keep log table bounded on low-disk VPS (max 1000 rows)
            await self.conn.execute(
                """
                DELETE FROM event_logs
                WHERE id NOT IN (SELECT id FROM event_logs ORDER BY id DESC LIMIT 1000)
                """
            )
            await self.conn.commit()
            log_id = cursor.lastrowid or 0
        return LogEntry(
            id=log_id,
            level=level.upper(),
            task_id=task_id,
            message=message,
            created_at=now,
        )

    async def get_recent_logs(self, limit: int = 100) -> list[LogEntry]:
        async with self.conn.execute(
            "SELECT * FROM event_logs ORDER BY id DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
            return [
                LogEntry(
                    id=row["id"],
                    level=row["level"],
                    task_id=row["task_id"],
                    message=row["message"],
                    created_at=row["created_at"],
                )
                for row in rows
            ]
