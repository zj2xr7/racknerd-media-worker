from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus

import httpx

from app.models import TorrentCandidate

NYAA_NS = {"nyaa": "https://nyaa.si/xmlns/nyaa"}

SIZE_RE = re.compile(r"([\d.]+)\s*(TiB|GiB|MiB|KiB|TB|GB|MB|KB|B)\b", re.IGNORECASE)
CHINESE_SUB_RE = re.compile(
    r"(?:-C\b|_C\b|\[C\]|中字|中文|字幕|subbed|chs|cht)", re.IGNORECASE
)

UNIT_MULTIPLIERS = {
    "B": 1,
    "KB": 1000,
    "MB": 1000 ** 2,
    "GB": 1000 ** 3,
    "TB": 1000 ** 4,
    "KIB": 1024,
    "MIB": 1024 ** 2,
    "GIB": 1024 ** 3,
    "TIB": 1024 ** 4,
}


def parse_size_to_bytes(size_text: str) -> int:
    match = SIZE_RE.search(size_text or "")
    if not match:
        return 0
    value = float(match.group(1))
    unit = match.group(2).upper()
    return int(value * UNIT_MULTIPLIERS.get(unit, 1))


def normalize_code(code: str) -> str:
    return re.sub(r"\s+", "", (code or "").strip().upper())


def code_matches_title(code: str, title: str) -> bool:
    """Strictly match code like SSIS-001 or SSIS001 without matching SSIS-0010."""
    norm = normalize_code(code)
    if not norm:
        return False
    compact = norm.replace("-", "")
    title_upper = (title or "").upper()

    if "-" in norm:
        prefix, number = norm.split("-", 1)
        pattern = rf"(?<![A-Z0-9]){re.escape(prefix)}[-_\s]?0*{re.escape(number.lstrip('0') or '0')}(?!\d)"
        exact_pattern = rf"(?<![A-Z0-9]){re.escape(prefix)}[-_\s]?{re.escape(number)}(?!\d)"
        return bool(re.search(exact_pattern, title_upper) or re.search(pattern, title_upper))

    pattern = rf"(?<![A-Z0-9]){re.escape(compact)}(?!\d)"
    return bool(re.search(pattern, title_upper))


def build_magnet_uri(info_hash: str, title: str) -> str:
    if not info_hash:
        return ""
    dn = quote_plus(title or info_hash)
    return (
        f"magnet:?xt=urn:btih:{info_hash.lower()}&dn={dn}"
        "&tr=http%3A%2F%2Fsukebei.tracker.wf%3A8888%2Fannounce"
        "&tr=udp%3A%2F%2Fopen.stealth.si%3A80%2Fannounce"
        "&tr=udp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce"
    )


def _find_local_text(elem: ET.Element, local_name: str, default: str = "") -> str:
    """Find child element text by local tag name regardless of XML namespace URI."""
    target = local_name.lower()
    for child in elem:
        tag = child.tag
        if "}" in tag:
            tag = tag.rsplit("}", 1)[1]
        if tag.lower() == target:
            return (child.text or "").strip()
    return default


def parse_rss_xml(
    xml_text: str,
    code: str,
    uploader: str = "offkab",
    max_size_bytes: int = 0,
    prefer_chinese_sub: bool = True,
) -> list[TorrentCandidate]:
    if not xml_text or not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    candidates: list[TorrentCandidate] = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        if not title or not code_matches_title(code, title):
            continue

        torrent_url = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        try:
            seeders = int(_find_local_text(item, "seeders", "0") or 0)
        except ValueError:
            seeders = 0
        try:
            leechers = int(_find_local_text(item, "leechers", "0") or 0)
        except ValueError:
            leechers = 0
        size_text = _find_local_text(item, "size", "")
        info_hash = _find_local_text(item, "infoHash", "").lower()

        size_bytes = parse_size_to_bytes(size_text)
        # Treat unknown size (0) as allowed during preview; worker still guards real size from aria2
        fits_disk = (
            True
            if (max_size_bytes <= 0 or size_bytes <= 0)
            else (size_bytes <= max_size_bytes)
        )
        has_sub = bool(CHINESE_SUB_RE.search(title))

        candidates.append(
            TorrentCandidate(
                title=title,
                torrent_url=torrent_url,
                magnet_uri=build_magnet_uri(info_hash, title),
                info_hash=info_hash,
                size_text=size_text,
                size_bytes=size_bytes,
                seeders=seeders,
                leechers=leechers,
                uploader=uploader or "all",
                pub_date=pub_date,
                has_chinese_sub=has_sub,
                fits_disk_limit=fits_disk,
            )
        )

    candidates.sort(
        key=lambda c: (
            1 if c.fits_disk_limit else 0,
            1 if c.seeders > 0 else 0,
            1 if (prefer_chinese_sub and c.has_chinese_sub) else 0,
            c.seeders,
            c.size_bytes,
        ),
        reverse=True,
    )
    return candidates


class SukebeiService:
    def __init__(
        self,
        base_url: str = "https://sukebei.nyaa.si",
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
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
            },
        )

    async def search_code(
        self,
        code: str,
        uploader: str = "offkab",
        max_size_bytes: int = 0,
        prefer_chinese_sub: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> list[TorrentCandidate]:
        norm_code = normalize_code(code)
        params: dict[str, str] = {"page": "rss", "q": norm_code}
        if uploader and uploader.strip():
            params["u"] = uploader.strip()

        owns_client = client is None
        http = client or self._create_client()
        try:
            resp = await http.get(f"{self.base_url}/", params=params)
            resp.raise_for_status()
            return parse_rss_xml(
                resp.text,
                code=norm_code,
                uploader=uploader,
                max_size_bytes=max_size_bytes,
                prefer_chinese_sub=prefer_chinese_sub,
            )
        finally:
            if owns_client:
                await http.aclose()

    async def batch_search_codes(
        self,
        codes: list[str],
        uploader: str = "offkab",
        max_size_bytes: int = 0,
        prefer_chinese_sub: bool = True,
        concurrency: int = 3,
        delay_seconds: float = 0.35,
    ) -> dict[str, list[TorrentCandidate]]:
        sem = asyncio.Semaphore(max(1, concurrency))
        results: dict[str, list[TorrentCandidate]] = {}

        async with self._create_client() as client:
            async def _fetch_one(code: str) -> None:
                norm = normalize_code(code)
                async with sem:
                    try:
                        results[norm] = await self.search_code(
                            norm,
                            uploader=uploader,
                            max_size_bytes=max_size_bytes,
                            prefer_chinese_sub=prefer_chinese_sub,
                            client=client,
                        )
                    except Exception:
                        results[norm] = []
                    if delay_seconds > 0:
                        await asyncio.sleep(delay_seconds)

            await asyncio.gather(*(_fetch_one(c) for c in codes))

        return results
