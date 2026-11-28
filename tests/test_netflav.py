from __future__ import annotations

import json

from app.services.netflav import (
    _is_challenge_response,
    extract_works_from_html,
    parse_imported_content,
)


def test_extract_works_from_next_data_html() -> None:
    next_data = {
        "props": {
            "pageProps": {
                "result": {
                    "docs": [
                        {
                            "videoId": "vid123",
                            "code": "ssis-123",
                            "title_zh": "测试作品标题 A",
                            "sourceDate": "2025-06-15T00:00:00.000Z",
                            "preview_hp": "https://cdn.example.com/ssis123_cover.jpg",
                            "previewImages": [
                                "https://cdn.example.com/ssis123_01.jpg",
                                "https://cdn.example.com/ssis123_02.jpg",
                            ],
                        },
                        {
                            "videoId": "vid456",
                            "code": "SSIS-456",
                            "title": "Sample Work B",
                            "sourceDate": "2025-07-01",
                            "preview": "https://cdn.example.com/ssis456_cover.jpg",
                        },
                    ]
                }
            }
        }
    }
    html = (
        f'<html><body><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(next_data)}</script></body></html>"
    )
    works = extract_works_from_html(html, actress_name="测试女优")
    assert len(works) == 2
    assert works[0].code == "SSIS-123"
    assert works[0].title == "测试作品标题 A"
    assert works[0].release_date == "2025-06-15"
    assert works[0].cover_url == "https://cdn.example.com/ssis123_cover.jpg"
    assert len(works[0].preview_urls) == 2
    assert works[0].source_url == "https://netflav.com/video?id=vid123"


def test_extract_prefers_primary_docs_over_sidebar_and_keeps_order() -> None:
    next_data = {
        "props": {
            "pageProps": {
                "recommended": [
                    {"videoId": "old99", "code": "OLD-999", "sourceDate": "2017-01-01"}
                ],
                "initialState": {
                    "actress": {
                        "docs": [
                            {
                                "videoId": "v1",
                                "code": "MIDV-900",
                                "sourceDate": "2025-11-01",
                                "preview": "https://cdn.example.com/midv900_full.jpg",
                                "preview_hp": "https://cdn.example.com/midv900_hp.jpg",
                            },
                            {
                                "videoId": "v2",
                                "code": "MIDV-850",
                                "sourceDate": "2025-10-01",
                                "preview": "https://cdn.example.com/midv850_full.jpg",
                            },
                        ]
                    }
                },
            }
        }
    }
    html = (
        f'<html><body><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(next_data)}</script></body></html>"
    )
    works = extract_works_from_html(html, actress_name="Actress", source_page=2)
    assert [w.code for w in works] == ["MIDV-900", "MIDV-850"]
    assert all(w.source_page == 2 for w in works)
    assert works[0].cover_url == "https://cdn.example.com/midv900_full.jpg"


def test_parse_imported_plain_text_and_json() -> None:
    raw = """
    ssis-001
    ABP123
    FC2-PPV-1234567
    SSIS-001
    """
    works = parse_imported_content(raw, actress_name="Demo")
    codes = [w.code for w in works]
    assert codes == ["SSIS-001", "ABP-123", "FC2-PPV-1234567"]

    json_raw = json.dumps(
        [{"code": "SONE-088", "title": "Imported JSON", "preview": "https://img/a.jpg"}]
    )
    works_json = parse_imported_content(json_raw, actress_name="Demo")
    assert len(works_json) == 1
    assert works_json[0].code == "SONE-088"
    assert works_json[0].cover_url == "https://img/a.jpg"


def test_cloudflare_challenge_detection() -> None:
    assert _is_challenge_response(403, "<title>Just a moment...</title>") is True
    assert _is_challenge_response(503, "Cloudflare Ray ID: 12345") is True
    assert _is_challenge_response(200, "<html><body>Normal page</body></html>") is False
