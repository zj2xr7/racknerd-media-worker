from __future__ import annotations

from enum import Enum
from pydantic import BaseModel, Field


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    WAITING_DISK = "WAITING_DISK"
    FETCHING_PREVIEWS = "FETCHING_PREVIEWS"
    DOWNLOADING = "DOWNLOADING"
    UPLOADING = "UPLOADING"
    COMPLETED = "COMPLETED"
    PAUSED = "PAUSED"
    CANCELLED = "CANCELLED"
    SKIPPED_TOO_LARGE = "SKIPPED_TOO_LARGE"
    FAILED_DOWNLOAD = "FAILED_DOWNLOAD"
    FAILED_UPLOAD = "FAILED_UPLOAD"
    FAILED_STALLED = "FAILED_STALLED"


ACTIVE_STATUSES = {
    TaskStatus.FETCHING_PREVIEWS,
    TaskStatus.DOWNLOADING,
    TaskStatus.UPLOADING,
}

TERMINAL_STATUSES = {
    TaskStatus.COMPLETED,
    TaskStatus.CANCELLED,
    TaskStatus.SKIPPED_TOO_LARGE,
}


class TorrentCandidate(BaseModel):
    title: str
    torrent_url: str = ""
    magnet_uri: str = ""
    info_hash: str = ""
    size_text: str = ""
    size_bytes: int = 0
    seeders: int = 0
    leechers: int = 0
    uploader: str = "offkab"
    pub_date: str = ""
    has_chinese_sub: bool = False
    fits_disk_limit: bool = True


class WorkPreviewItem(BaseModel):
    code: str
    title: str = ""
    actress_name: str = ""
    release_date: str = ""
    cover_url: str = ""
    preview_urls: list[str] = Field(default_factory=list)
    source_url: str = ""
    source_page: int = 1
    torrents: list[TorrentCandidate] = Field(default_factory=list)
    selected_torrent_index: int | None = None
    already_completed: bool = False


class ActressSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, description="女优名称或 Netflav 页面链接")
    start_page: int = Field(default=1, ge=1, le=200)
    end_page: int | None = Field(default=None, ge=1, le=200)
    max_pages: int | None = Field(default=None, ge=1, le=50)
    uploader: str | None = None
    fetch_torrents: bool = True

    def resolved_page_range(self) -> tuple[int, int]:
        start = self.start_page
        if self.end_page is not None:
            end = max(start, self.end_page)
        elif self.max_pages is not None:
            end = start + self.max_pages - 1
        else:
            end = start
        # Guard against accidentally scraping too many pages in a single request
        if end - start + 1 > 20:
            end = start + 19
        return start, end


class ActressSearchResponse(BaseModel):
    actress_name: str
    source_mode: str = "netflav"
    blocked: bool = False
    warning: str = ""
    works: list[WorkPreviewItem] = Field(default_factory=list)
    usable_disk_bytes: int = 0
    total_works: int | None = None
    total_pages: int | None = None


class ImportWorksRequest(BaseModel):
    actress_name: str = Field(..., min_length=1)
    raw_content: str = Field(..., min_length=1)
    uploader: str | None = None
    fetch_torrents: bool = True


class TorrentLookupRequest(BaseModel):
    code: str = Field(..., min_length=2)
    uploader: str | None = None


class EnqueueTaskItem(BaseModel):
    actress_name: str = Field(..., min_length=1)
    code: str = Field(..., min_length=2)
    title: str = ""
    release_date: str = ""
    cover_url: str = ""
    preview_urls: list[str] = Field(default_factory=list)
    source_url: str = ""
    torrent_title: str = ""
    torrent_url: str = ""
    magnet_uri: str = ""
    info_hash: str = ""
    expected_size_bytes: int = 0


class EnqueueRequest(BaseModel):
    items: list[EnqueueTaskItem] = Field(..., min_length=1)


class TaskRecord(BaseModel):
    id: int
    actress_name: str
    code: str
    title: str = ""
    release_date: str = ""
    cover_url: str = ""
    preview_urls: list[str] = Field(default_factory=list)
    source_url: str = ""
    torrent_title: str = ""
    torrent_url: str = ""
    magnet_uri: str = ""
    info_hash: str = ""
    expected_size_bytes: int = 0
    aria2_gid: str = ""
    local_dir: str = ""
    remote_path: str = ""
    status: TaskStatus = TaskStatus.PENDING
    download_progress: float = 0.0
    download_speed: int = 0
    downloaded_bytes: int = 0
    upload_progress: float = 0.0
    upload_speed: int = 0
    uploaded_bytes: int = 0
    seeders: int = 0
    error_message: str = ""
    created_at: str = ""
    updated_at: str = ""
    completed_at: str = ""


class DiskStatus(BaseModel):
    total_bytes: int
    used_bytes: int
    free_bytes: int
    min_free_bytes: int
    usable_bytes: int
    local_download_dir_bytes: int = 0


class BandwidthSummary(BaseModel):
    today_downloaded_bytes: int = 0
    today_uploaded_bytes: int = 0
    month_downloaded_bytes: int = 0
    month_uploaded_bytes: int = 0
    total_downloaded_bytes: int = 0
    total_uploaded_bytes: int = 0


class RuntimeSettingsModel(BaseModel):
    rclone_remote: str = "onedrive"
    rclone_base_path: str = "MediaArchive"
    min_free_disk_gb: float = Field(default=3.5, ge=0.5, le=100.0)
    max_torrent_size_gb: float = Field(default=16.5, ge=0.5, le=500.0)
    stall_timeout_minutes: int = Field(default=20, ge=2, le=240)
    sukebei_uploader: str = "offkab"
    prefer_chinese_sub: bool = True


class RuntimeSettingsUpdate(BaseModel):
    rclone_remote: str | None = None
    rclone_base_path: str | None = None
    min_free_disk_gb: float | None = Field(default=None, ge=0.5, le=100.0)
    max_torrent_size_gb: float | None = Field(default=None, ge=0.5, le=500.0)
    stall_timeout_minutes: int | None = Field(default=None, ge=2, le=240)
    sukebei_uploader: str | None = None
    prefer_chinese_sub: bool | None = None


class LogEntry(BaseModel):
    id: int
    level: str
    task_id: int | None = None
    message: str
    created_at: str


class SystemStatusResponse(BaseModel):
    queue_paused: bool
    disk: DiskStatus
    bandwidth: BandwidthSummary
    active_download_speed: int = 0
    active_upload_speed: int = 0
    counts: dict[str, int] = Field(default_factory=dict)


class LoginRequest(BaseModel):
    password: str
