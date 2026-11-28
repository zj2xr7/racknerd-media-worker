from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "RackNerd Media Worker"
    host: str = "0.0.0.0"
    port: int = 8080

    # Authentication
    admin_password: str = "changeme"
    session_secret: str = "change-this-random-secret-key"
    session_ttl_hours: int = 168
    cookie_secure: bool = False

    # Storage paths
    database_path: Path = Path("./data/worker.db")
    download_dir: Path = Path("./data/downloads")

    # aria2 JSON-RPC
    aria2_rpc_url: str = "http://127.0.0.1:6800/jsonrpc"
    aria2_rpc_secret: str = ""

    # rclone -> OneDrive
    rclone_binary: str = "rclone"
    rclone_config_path: str = ""
    rclone_remote: str = "onedrive"
    rclone_base_path: str = "MediaArchive"
    rclone_transfers: int = 2
    rclone_onedrive_chunk_size: str = "20M"
    rclone_tpslimit: float = 4.0

    # Disk safety budget (tuned for ~20.94 GB free VPS disk)
    min_free_disk_gb: float = 3.5
    max_torrent_size_gb: float = 16.5
    stall_timeout_minutes: int = 20

    # Metadata & torrent sources
    sukebei_base_url: str = "https://sukebei.nyaa.si"
    sukebei_uploader: str = "offkab"
    netflav_base_url: str = "https://netflav.com"
    prefer_chinese_sub: bool = True
    http_proxy: str = ""

    # Worker runtime
    worker_poll_interval_seconds: float = 2.0
    enable_background_worker: bool = True

    def ensure_directories(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.download_dir.mkdir(parents=True, exist_ok=True)
