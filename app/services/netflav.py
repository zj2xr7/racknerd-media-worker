from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

from app.models import WorkPreviewItem

MAX_PROXY_IMAGE_BYTES = 10 * 1024 * 1024

CODE_RE = re.compile(
    r"\b(?:FC2-?PPV-?\d{5,8}|[A-Z]{2,6}-\d{2,5})\b", re.IGNORECASE
)
COMPACT_CODE_RE = re.compile(r"\b([A-Z]{2,6})(\d{3,5})\b", re.IGNORECASE)
CHALLENGE_MARKERS = (
    "just a moment...",
    "cf-browser-verification",
    "challenge-platform",
    "attention required! | cloudflare",
    "verify you are human",
)


class SourceBlockedError(RuntimeError):
    """Raised when the upstream website responds with an access/anti-bot challenge."""


def normalize_work_code(raw: str) -> str:
    text = (raw or "").strip().upper()
    if text.startswith("FC2"):
        digits = re.sub(r"\D+", "", text[3:])
        return f"FC2-PPV-{digits}" if digits else text
    m = CODE_RE.search(text)
    if m:
        return m.group(0).upper()
    m2 = COMPACT_CODE_RE.fullmatch(text)
    if m2:
        return f"{m2.group(1).upper()}-{m2.group(2)}"
    return text


def _is_challenge_response(status_code: int, body: str) -> bool:
    lower = (body or "")[:4000].lower()
    if any(marker in lower for marker in CHALLENGE_MARKERS):
        return True
    if status_code in {403, 503} and ("cloudflare" in lower or "ray id" in lower):
        return True
    return False


def _extract_image_list(doc: dict[str, Any]) -> tuple[str, list[str]]:
    cover = ""
    for key in ("preview", "preview_hp", "cover", "poster", "image", "thumbnail"):
        val = doc.get(key)
        if isinstance(val, str) and val.startswith("http"):
            cover = val
            break

    previews: list[str] = []
    for key in ("previewImages", "preview_images", "images", "samples", "screenshots"):
        val = doc.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.startswith("http"):
                    previews.append(item)
                elif isinstance(item, dict):
                    for subkey in ("url", "src", "image", "large", "original"):
                        subval = item.get(subkey)
                        if isinstance(subval, str) and subval.startswith("http"):
                            previews.append(subval)
                            break

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique_previews: list[str] = []
    for url in previews:
        if url not in seen and url != cover:
            seen.add(url)
            unique_previews.append(url)

    return cover, unique_previews


def _extract_doc_to_work(
    doc: dict[str, Any], actress_name: str, base_url: str
) -> WorkPreviewItem | None:
    raw_code = str(doc.get("code") or doc.get("videoCode") or "").strip()
    title = str(
        doc.get("title_zh")
        or doc.get("title")
        or doc.get("title_en")
        or doc.get("title_ja")
        or ""
    ).strip()

    if not raw_code and title:
        m = CODE_RE.search(title)
        if m:
            raw_code = m.group(0)
    if not raw_code:
        return None

    code = normalize_work_code(raw_code)
    release_date = str(
        doc.get("sourceDate")
        or doc.get("releaseDate")
        or doc.get("release_date")
        or doc.get("createdAt")
        or ""
    )[:10]

    cover_url, preview_urls = _extract_image_list(doc)
    video_id = str(doc.get("videoId") or doc.get("id") or doc.get("_id") or "").strip()
    source_url = str(doc.get("source_url") or doc.get("url") or "").strip()
    if not source_url and video_id:
        source_url = f"{base_url.rstrip('/')}/video?id={video_id}"

    return WorkPreviewItem(
        code=code,
        title=title,
        actress_name=actress_name,
        release_date=release_date,
        cover_url=cover_url,
        preview_urls=preview_urls,
        source_url=source_url,
    )


def _find_primary_docs_section(
    payload: Any,
) -> tuple[list[dict[str, Any]] | None, int | None, int | None]:
    """
    Locate the primary paginated `docs` list in Netflav __NEXT_DATA__ so we preserve
    exact Netflav page ordering (newest -> oldest) without mixing in sidebar/recommended items.
    Returns (docs, total_works, total_pages).
    """
    if not isinstance(payload, dict):
        return None, None, None

    page_props = (
        payload.get("props", {}).get("pageProps")
        if isinstance(payload.get("props"), dict)
        else None
    )
    search_roots = [page_props, payload]

    def _to_int(val: Any) -> int | None:
        try:
            n = int(val)
            return n if n > 0 else None
        except (TypeError, ValueError):
            return None

    for root in search_roots:
        if not isinstance(root, dict):
            continue
        containers: list[dict[str, Any]] = []
        for key in ("result", "videos", "data"):
            node = root.get(key)
            if isinstance(node, dict) and isinstance(node.get("docs"), list):
                containers.append(node)
        init_state = root.get("initialState")
        if isinstance(init_state, dict):
            priority_keys = (
                "all",
                "actress",
                "search",
                "censored",
                "uncensored",
                "chinese",
                "video",
                "videos",
            )
            seen_keys: set[str] = set()
            for key in priority_keys:
                sec = init_state.get(key)
                seen_keys.add(key)
                if isinstance(sec, dict) and isinstance(sec.get("docs"), list):
                    containers.append(sec)
            for key, sec in init_state.items():
                if key not in seen_keys and isinstance(sec, dict) and isinstance(sec.get("docs"), list):
                    containers.append(sec)

        for container in containers:
            raw_list = container.get("docs") or []
            docs = [
                d
                for d in raw_list
                if isinstance(d, dict) and ("code" in d or "videoId" in d)
            ]
            if docs:
                total = _to_int(container.get("total") or container.get("totalDocs"))
                pages = _to_int(container.get("pages") or container.get("totalPages"))
                return docs, total, pages
    return None, None, None


def extract_works_with_meta_from_json(
    payload: Any,
    actress_name: str,
    base_url: str = "https://netflav.com",
    source_page: int = 1,
) -> tuple[list[WorkPreviewItem], int | None, int | None]:
    """Discover video work records and pagination metadata from __NEXT_DATA__ or JSON."""
    collected: dict[str, WorkPreviewItem] = {}

    def _add_doc(node: dict[str, Any]) -> None:
        work = _extract_doc_to_work(node, actress_name, base_url)
        if work and work.code:
            work.source_page = source_page
            existing = collected.get(work.code)
            if existing is None:
                collected[work.code] = work
            else:
                if not existing.cover_url and work.cover_url:
                    existing.cover_url = work.cover_url
                if work.preview_urls:
                    existing.preview_urls = list(
                        dict.fromkeys(existing.preview_urls + work.preview_urls)
                    )
                if not existing.source_url and work.source_url:
                    existing.source_url = work.source_url
                if not existing.title and work.title:
                    existing.title = work.title

    primary_docs, total_works, total_pages = _find_primary_docs_section(payload)
    if primary_docs:
        for doc in primary_docs:
            _add_doc(doc)
        return list(collected.values()), total_works, total_pages

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if "code" in node or "videoId" in node:
                _add_doc(node)
            for val in node.values():
                if isinstance(val, (dict, list)):
                    _walk(val)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    _walk(item)

    _walk(payload)
    return list(collected.values()), None, None


def extract_works_from_json_payload(
    payload: Any,
    actress_name: str,
    base_url: str = "https://netflav.com",
    source_page: int = 1,
) -> list[WorkPreviewItem]:
    works, _, _ = extract_works_with_meta_from_json(
        payload, actress_name, base_url=base_url, source_page=source_page
    )
    return works


def extract_works_with_meta_from_html(
    html: str,
    actress_name: str,
    base_url: str = "https://netflav.com",
    source_page: int = 1,
) -> tuple[list[WorkPreviewItem], int | None, int | None]:
    soup = BeautifulSoup(html or "", "html.parser")

    # 1. Preferred: Next.js __NEXT_DATA__ embedded JSON
    next_script = soup.find("script", id="__NEXT_DATA__")
    if next_script and next_script.string:
        try:
            data = json.loads(next_script.string)
            works, total_works, total_pages = extract_works_with_meta_from_json(
                data, actress_name, base_url, source_page=source_page
            )
            if works:
                return works, total_works, total_pages
        except json.JSONDecodeError:
            pass

    # 2. Fallback: scan video cards / anchor tags containing codes
    collected: dict[str, WorkPreviewItem] = {}
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"])
        text = anchor.get_text(" ", strip=True)
        match = CODE_RE.search(text) or CODE_RE.search(href)
        if not match:
            continue
        code = normalize_work_code(match.group(0))
        img = anchor.find("img")
        cover_url = ""
        if img:
            for attr in ("src", "data-src", "data-original"):
                src = img.get(attr)
                if isinstance(src, str) and src.startswith("http"):
                    cover_url = src
                    break
        full_url = urljoin(base_url, href)
        if code not in collected:
            collected[code] = WorkPreviewItem(
                code=code,
                title=text,
                actress_name=actress_name,
                cover_url=cover_url,
                source_url=full_url,
                source_page=source_page,
            )
    return list(collected.values()), None, None


def extract_works_from_html(
    html: str,
    actress_name: str,
    base_url: str = "https://netflav.com",
    source_page: int = 1,
) -> list[WorkPreviewItem]:
    works, _, _ = extract_works_with_meta_from_html(
        html, actress_name, base_url=base_url, source_page=source_page
    )
    return works


def parse_imported_content(
    raw_content: str, actress_name: str, base_url: str = "https://netflav.com"
) -> list[WorkPreviewItem]:
    """Parse user-pasted Netflav JSON, saved HTML, or plain-text code list."""
    text = (raw_content or "").strip()
    if not text:
        return []

    # Try JSON first
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
            works = extract_works_from_json_payload(data, actress_name, base_url)
            if works:
                return works
        except json.JSONDecodeError:
            pass

    # Try HTML if tags present
    if "<html" in text.lower() or "__next_data__" in text.lower() or "<a " in text.lower():
        works = extract_works_from_html(text, actress_name, base_url)
        if works:
            return works

    # Plain-text code extraction (one per line or mixed text)
    collected: dict[str, WorkPreviewItem] = {}
    for line in re.split(r"[\r\n,;]+", text):
        cleaned = line.strip()
        if not cleaned:
            continue
        matches = CODE_RE.findall(cleaned)
        if matches:
            for m in matches:
                code = normalize_work_code(m)
                if code not in collected:
                    collected[code] = WorkPreviewItem(
                        code=code,
                        title=cleaned if cleaned.upper() != code else "",
                        actress_name=actress_name,
                    )
        else:
            compact = COMPACT_CODE_RE.fullmatch(cleaned)
            if compact:
                code = f"{compact.group(1).upper()}-{compact.group(2)}"
                if code not in collected:
                    collected[code] = WorkPreviewItem(
                        code=code, actress_name=actress_name
                    )

    return list(collected.values())


def _with_page_param(url: str, page: int) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    qs["page"] = [str(page)]
    return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))


def _is_safe_public_url(url: str) -> bool:
    """Prevent SSRF by ensuring image proxy only fetches public http(s) hosts."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        addr_str = info[4][0]
        try:
            ip = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    return True


class NetflavService:
    def __init__(
        self,
        base_url: str = "https://netflav.com",
        http_proxy: str = "",
        timeout: float = 20.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.http_proxy = http_proxy.strip() or None
        self.timeout = timeout

    def _create_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=True,
            proxy=self.http_proxy,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": f"{self.base_url}/",
            },
        )

    async def fetch_image_bytes(self, url: str) -> tuple[bytes, str]:
        """Fetch cover/preview image via VPS with proper Netflav Referer header."""
        if not _is_safe_public_url(url):
            raise ValueError("不允许的图片地址")
        async with self._create_client() as client:
            resp = await client.get(
                url,
                headers={
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                    "Referer": f"{self.base_url}/",
                },
            )
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
            if not content_type.startswith("image/"):
                raise ValueError(f"上游返回的不是图片类型: {content_type}")
            if len(resp.content) > MAX_PROXY_IMAGE_BYTES:
                raise ValueError("图片体积超过 10MB 限制")
            return resp.content, content_type

    async def _scrape_pages(
        self,
        client: httpx.AsyncClient,
        base_target: str,
        actress_name: str,
        p_start: int,
        p_end: int,
    ) -> tuple[list[WorkPreviewItem], int | None, int | None]:
        collected: dict[str, WorkPreviewItem] = {}
        total_works: int | None = None
        total_pages: int | None = None

        for page in range(p_start, p_end + 1):
            page_url = _with_page_param(base_target, page)
            resp = await client.get(page_url)
            if _is_challenge_response(resp.status_code, resp.text):
                raise SourceBlockedError(
                    "Netflav 对当前服务器 IP 返回了访问校验页（如 Cloudflare）。"
                    "请在本页切换到“导入兜底模式”，粘贴浏览器保存的页面 HTML/JSON 或番号列表。"
                )
            resp.raise_for_status()
            page_works, p_total, p_pages = extract_works_with_meta_from_html(
                resp.text,
                actress_name=actress_name,
                base_url=self.base_url,
                source_page=page,
            )
            if p_total is not None and total_works is None:
                total_works = p_total
            if p_pages is not None and total_pages is None:
                total_pages = p_pages
            if not page_works:
                break
            new_count = 0
            for work in page_works:
                if work.code not in collected:
                    collected[work.code] = work
                    new_count += 1
            if new_count == 0:
                break
            if page < p_end:
                await asyncio.sleep(0.4)

        return list(collected.values()), total_works, total_pages

    async def search_actress(
        self,
        query: str,
        start_page: int = 1,
        end_page: int | None = None,
        max_pages: int | None = None,
    ) -> tuple[str, list[WorkPreviewItem], dict[str, Any]]:
        raw = query.strip()
        is_url = raw.startswith("http://") or raw.startswith("https://")
        if is_url:
            parsed = urlparse(raw)
            qs = parse_qs(parsed.query)
            actress_name = (
                qs.get("actress", [""])[0]
                or qs.get("keyword", [""])[0]
                or qs.get("name", [""])[0]
                or Path(parsed.path).name
                or "Actress"
            )
            primary_target = raw
            fallback_target = None
        else:
            actress_name = raw
            # Matches Netflav's actual actress page (/all?actress=<name>&page=1, sorted newest -> oldest)
            primary_target = f"{self.base_url}/all?actress={quote(actress_name)}"
            fallback_target = (
                f"{self.base_url}/search?type=actress&keyword={quote(actress_name)}"
            )

        p_start = max(1, start_page)
        if end_page is not None:
            p_end = max(p_start, end_page)
        elif max_pages is not None:
            p_end = p_start + max(1, max_pages) - 1
        else:
            p_end = p_start

        meta: dict[str, Any] = {
            "used_fallback_search": False,
            "total_works": None,
            "total_pages": None,
        }
        async with self._create_client() as client:
            works, total_works, total_pages = await self._scrape_pages(
                client, primary_target, actress_name, p_start, p_end
            )
            if not works and fallback_target:
                works, total_works, total_pages = await self._scrape_pages(
                    client, fallback_target, actress_name, p_start, p_end
                )
                if works:
                    meta["used_fallback_search"] = True

        meta["total_works"] = total_works
        meta["total_pages"] = total_pages
        return actress_name, works, meta

    async def fetch_detail_previews(self, source_url: str) -> tuple[str, list[str]]:
        if not source_url or not source_url.startswith("http"):
            return "", []
        async with self._create_client() as client:
            resp = await client.get(source_url)
            if _is_challenge_response(resp.status_code, resp.text):
                return "", []
            if resp.status_code >= 400:
                return "", []
            works = extract_works_from_html(
                resp.text, actress_name="", base_url=self.base_url
            )
            if works:
                return works[0].cover_url, works[0].preview_urls

            # Fallback image scan inside detail page
            soup = BeautifulSoup(resp.text, "html.parser")
            imgs: list[str] = []
            for img in soup.find_all("img"):
                src = img.get("src") or img.get("data-src") or ""
                if isinstance(src, str) and src.startswith("http") and any(
                    ext in src.lower() for ext in (".jpg", ".jpeg", ".png", ".webp")
                ):
                    imgs.append(src)
            imgs = list(dict.fromkeys(imgs))
            if not imgs:
                return "", []
            return imgs[0], imgs[1:25]

    async def download_previews(
        self,
        cover_url: str,
        preview_urls: list[str],
        dest_dir: Path,
        concurrency: int = 4,
    ) -> tuple[int, int]:
        """Download cover + preview images to dest_dir. Returns (saved_count, total_bytes)."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        previews_dir = dest_dir / "previews"
        targets: list[tuple[str, Path]] = []

        if cover_url and cover_url.startswith("http"):
            ext = Path(urlparse(cover_url).path).suffix.lower()
            if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
                ext = ".jpg"
            targets.append((cover_url, dest_dir / f"cover{ext}"))

        if preview_urls:
            previews_dir.mkdir(parents=True, exist_ok=True)
            for idx, url in enumerate(preview_urls, start=1):
                if not url or not url.startswith("http"):
                    continue
                ext = Path(urlparse(url).path).suffix.lower()
                if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
                    ext = ".jpg"
                targets.append((url, previews_dir / f"{idx:02d}{ext}"))

        if not targets:
            return 0, 0

        sem = asyncio.Semaphore(max(1, concurrency))
        saved_count = 0
        total_bytes = 0

        async with self._create_client() as client:
            async def _dl(url: str, target_path: Path) -> None:
                nonlocal saved_count, total_bytes
                async with sem:
                    try:
                        resp = await client.get(url)
                        if resp.status_code == 200 and resp.content:
                            target_path.write_bytes(resp.content)
                            saved_count += 1
                            total_bytes += len(resp.content)
                    except Exception:
                        return

            await asyncio.gather(*(_dl(u, p) for u, p in targets))

        return saved_count, total_bytes
