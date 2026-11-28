from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from app.auth import require_auth
from app.models import (
    ActressSearchRequest,
    ActressSearchResponse,
    ImportWorksRequest,
    TorrentCandidate,
    TorrentLookupRequest,
    WorkPreviewItem,
)
from app.services.netflav import SourceBlockedError, parse_imported_content

router = APIRouter(
    prefix="/api/search", tags=["search"], dependencies=[Depends(require_auth)]
)


async def _enrich_works_with_torrents(
    request: Request,
    works: list[WorkPreviewItem],
    uploader_override: str | None,
    fetch_torrents: bool,
) -> tuple[list[WorkPreviewItem], int]:
    db = request.app.state.db
    settings = request.app.state.settings
    disk = request.app.state.disk
    sukebei = request.app.state.sukebei

    rt = await db.get_runtime_settings(settings)
    usable_max = disk.max_allowed_task_bytes(rt.min_free_disk_gb, rt.max_torrent_size_gb)
    completed_codes = await db.get_completed_codes()
    uploader = (
        uploader_override.strip()
        if uploader_override is not None
        else rt.sukebei_uploader
    )

    torrents_map: dict[str, list[TorrentCandidate]] = {}
    if fetch_torrents and works:
        torrents_map = await sukebei.batch_search_codes(
            [w.code for w in works],
            uploader=uploader,
            max_size_bytes=usable_max,
            prefer_chinese_sub=rt.prefer_chinese_sub,
        )

    for work in works:
        work.already_completed = work.code.upper() in completed_codes
        candidates = torrents_map.get(work.code.upper(), [])
        work.torrents = candidates
        if candidates:
            # Prefer first candidate that fits disk limit, otherwise fall back to 0 for visibility
            best_idx = 0
            for idx, cand in enumerate(candidates):
                if cand.fits_disk_limit and cand.seeders > 0:
                    best_idx = idx
                    break
            work.selected_torrent_index = best_idx
        else:
            work.selected_torrent_index = None

    return works, usable_max


@router.post("/actress", response_model=ActressSearchResponse)
async def search_actress(
    payload: ActressSearchRequest, request: Request
) -> ActressSearchResponse:
    netflav = request.app.state.netflav
    db = request.app.state.db
    disk = request.app.state.disk
    settings = request.app.state.settings
    rt = await db.get_runtime_settings(settings)
    usable_max = disk.max_allowed_task_bytes(rt.min_free_disk_gb, rt.max_torrent_size_gb)

    start_page, end_page = payload.resolved_page_range()
    try:
        actress_name, works, meta = await netflav.search_actress(
            payload.query, start_page=start_page, end_page=end_page
        )
    except SourceBlockedError as exc:
        await db.add_log("WARNING", f"Netflav 抓取受阻: {exc}")
        return ActressSearchResponse(
            actress_name=payload.query.strip(),
            source_mode="netflav",
            blocked=True,
            warning=str(exc),
            works=[],
            usable_disk_bytes=usable_max,
        )
    except Exception as exc:
        await db.add_log("ERROR", f"Netflav 抓取失败: {exc}")
        return ActressSearchResponse(
            actress_name=payload.query.strip(),
            source_mode="netflav",
            blocked=False,
            warning=f"抓取 Netflav 失败：{exc}。你也可以切换到“手动导入”模式粘贴页面 HTML 或番号列表。",
            works=[],
            usable_disk_bytes=usable_max,
        )

    enriched, usable_max = await _enrich_works_with_torrents(
        request, works, payload.uploader, payload.fetch_torrents
    )
    warning = ""
    if not enriched:
        warning = "未在 Netflav 解析到作品列表，请尝试粘贴完整女优页 URL（如 netflav.com/all?actress=...）或使用“手动导入”模式。"
    elif meta.get("used_fallback_search"):
        warning = "未精确匹配到 Netflav 女优专页（/all?actress=...），已自动回退到搜索接口（排序可能与女优专页不同）。如需严格按女优页由新到旧抓取，请直接输入 Netflav 上的完整日文女优名或粘贴女优页 URL。"
    return ActressSearchResponse(
        actress_name=actress_name,
        source_mode="netflav",
        blocked=False,
        warning=warning,
        works=enriched,
        usable_disk_bytes=usable_max,
        total_works=meta.get("total_works"),
        total_pages=meta.get("total_pages"),
    )


@router.post("/import", response_model=ActressSearchResponse)
async def import_works(
    payload: ImportWorksRequest, request: Request
) -> ActressSearchResponse:
    settings = request.app.state.settings
    works = parse_imported_content(
        payload.raw_content,
        actress_name=payload.actress_name.strip(),
        base_url=settings.netflav_base_url,
    )
    enriched, usable_max = await _enrich_works_with_torrents(
        request, works, payload.uploader, payload.fetch_torrents
    )
    warning = "" if enriched else "未能从粘贴内容中识别出有效番号，请检查格式。"
    return ActressSearchResponse(
        actress_name=payload.actress_name.strip(),
        source_mode="import",
        blocked=False,
        warning=warning,
        works=enriched,
        usable_disk_bytes=usable_max,
    )


@router.post("/torrents", response_model=list[TorrentCandidate])
async def lookup_torrents(
    payload: TorrentLookupRequest, request: Request
) -> list[TorrentCandidate]:
    db = request.app.state.db
    settings = request.app.state.settings
    disk = request.app.state.disk
    sukebei = request.app.state.sukebei

    rt = await db.get_runtime_settings(settings)
    usable_max = disk.max_allowed_task_bytes(rt.min_free_disk_gb, rt.max_torrent_size_gb)
    uploader = (
        payload.uploader.strip()
        if payload.uploader is not None
        else rt.sukebei_uploader
    )
    return await sukebei.search_code(
        payload.code,
        uploader=uploader,
        max_size_bytes=usable_max,
        prefer_chinese_sub=rt.prefer_chinese_sub,
    )


@router.get("/image-proxy")
async def image_proxy(
    request: Request,
    url: str = Query(..., min_length=8, max_length=2048),
) -> Response:
    """Proxy Netflav cover/preview images via VPS with proper Referer to avoid hotlink blocks."""
    netflav = request.app.state.netflav
    try:
        data, content_type = await netflav.fetch_image_bytes(url)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=f"拉取图片失败: {exc}"
        ) from exc

    return Response(
        content=data,
        media_type=content_type,
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )
