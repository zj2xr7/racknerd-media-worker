from __future__ import annotations

from app.services.sukebei import (
    code_matches_title,
    parse_rss_xml,
    parse_size_to_bytes,
)

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:atom="http://www.w3.org/2005/Atom" xmlns:nyaa="https://nyaa.si/xmlns/nyaa" version="2.0">
  <channel>
    <title>Sukebei - offkab</title>
    <item>
      <title>[offkab] SSIS-001 4K UHD Raw</title>
      <link>https://sukebei.nyaa.si/download/1001.torrent</link>
      <pubDate>Sat, 01 Nov 2025 10:00:00 -0000</pubDate>
      <nyaa:seeders>35</nyaa:seeders>
      <nyaa:leechers>4</nyaa:leechers>
      <nyaa:size>19.5 GiB</nyaa:size>
      <nyaa:infoHash>aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa</nyaa:infoHash>
    </item>
    <item>
      <title>[offkab] SSIS-001 1080p MP4</title>
      <link>https://sukebei.nyaa.si/download/1002.torrent</link>
      <pubDate>Sat, 01 Nov 2025 11:00:00 -0000</pubDate>
      <nyaa:seeders>18</nyaa:seeders>
      <nyaa:leechers>2</nyaa:leechers>
      <nyaa:size>4.5 GiB</nyaa:size>
      <nyaa:infoHash>bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb</nyaa:infoHash>
    </item>
    <item>
      <title>[offkab] SSIS-001-C 中文字幕 1080p</title>
      <link>https://sukebei.nyaa.si/download/1003.torrent</link>
      <pubDate>Sat, 01 Nov 2025 12:00:00 -0000</pubDate>
      <nyaa:seeders>12</nyaa:seeders>
      <nyaa:leechers>1</nyaa:leechers>
      <nyaa:size>4.8 GiB</nyaa:size>
      <nyaa:infoHash>cccccccccccccccccccccccccccccccccccccccc</nyaa:infoHash>
    </item>
    <item>
      <title>[offkab] SSIS-0010 Different Work</title>
      <link>https://sukebei.nyaa.si/download/1004.torrent</link>
      <pubDate>Sat, 01 Nov 2025 12:00:00 -0000</pubDate>
      <nyaa:seeders>99</nyaa:seeders>
      <nyaa:leechers>1</nyaa:leechers>
      <nyaa:size>3.2 GiB</nyaa:size>
      <nyaa:infoHash>dddddddddddddddddddddddddddddddddddddddd</nyaa:infoHash>
    </item>
  </channel>
</rss>
"""


def test_parse_size_to_bytes() -> None:
    assert parse_size_to_bytes("1.5 GiB") == int(1.5 * 1024 ** 3)
    assert parse_size_to_bytes("500 MiB") == 500 * 1024 ** 2
    assert parse_size_to_bytes("2.0 GB") == 2_000_000_000
    assert parse_size_to_bytes("invalid") == 0


def test_code_matches_title_strict_boundary() -> None:
    assert code_matches_title("SSIS-001", "[offkab] SSIS-001 1080p")
    assert code_matches_title("SSIS-001", "SSIS001-C.mp4")
    assert not code_matches_title("SSIS-001", "[offkab] SSIS-0010 Different Work")
    assert not code_matches_title("SSIS-001", "[offkab] ASSIS-001 Fake")


def test_parse_rss_xml_ranks_disk_fit_and_chinese_sub() -> None:
    max_limit = int(16.5 * 1024 ** 3)
    candidates = parse_rss_xml(
        SAMPLE_RSS,
        code="SSIS-001",
        uploader="offkab",
        max_size_bytes=max_limit,
        prefer_chinese_sub=True,
    )
    # SSIS-0010 must be excluded
    assert len(candidates) == 3
    # First choice: fits disk limit + has Chinese sub
    assert candidates[0].info_hash == "cccccccccccccccccccccccccccccccccccccccc"
    assert candidates[0].has_chinese_sub is True
    assert candidates[0].fits_disk_limit is True
    assert "magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc" in candidates[0].magnet_uri

    # Second choice: fits disk limit without sub
    assert candidates[1].info_hash == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    assert candidates[1].fits_disk_limit is True

    # Last choice: 19.5 GiB exceeds 16.5 GiB disk limit
    assert candidates[2].info_hash == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert candidates[2].fits_disk_limit is False


def test_parse_rss_xml_with_sukebei_namespace_uri() -> None:
    """Sukebei RSS uses xmlns:nyaa='https://sukebei.nyaa.si/xmlns/nyaa'."""
    sukebei_rss = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:nyaa="https://sukebei.nyaa.si/xmlns/nyaa" version="2.0">
  <channel>
    <item>
      <title>+++ [FHD] SNIS-960 Sample Release</title>
      <link>https://sukebei.nyaa.si/download/9999.torrent</link>
      <nyaa:seeders>14</nyaa:seeders>
      <nyaa:leechers>3</nyaa:leechers>
      <nyaa:size>5.2 GiB</nyaa:size>
      <nyaa:infoHash>1234567890abcdef1234567890abcdef12345678</nyaa:infoHash>
    </item>
  </channel>
</rss>
"""
    candidates = parse_rss_xml(
        sukebei_rss,
        code="SNIS-960",
        uploader="offkab",
        max_size_bytes=int(15.2 * 1024 ** 3),
    )
    assert len(candidates) == 1
    c = candidates[0]
    assert c.size_text == "5.2 GiB"
    assert c.size_bytes == int(5.2 * 1024 ** 3)
    assert c.seeders == 14
    assert c.leechers == 3
    assert c.fits_disk_limit is True
    assert c.info_hash == "1234567890abcdef1234567890abcdef12345678"
