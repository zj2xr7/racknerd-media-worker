from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import create_app
from app.models import TorrentCandidate


@pytest.mark.asyncio
async def test_auth_import_enqueue_and_settings_flow(tmp_path: Path) -> None:
    cfg = Settings(
        admin_password="secret-password",
        session_secret="test-session-secret-key",
        database_path=tmp_path / "api.db",
        download_dir=tmp_path / "downloads",
        enable_background_worker=False,
    )
    app = create_app(cfg)

    async with app.router.lifespan_context(app):
        # Mock sukebei batch search so test runs fully offline
        async def fake_batch_search(codes, **_kwargs):
            return {
                c.upper(): [
                    TorrentCandidate(
                        title=f"[offkab] {c.upper()} 1080p",
                        torrent_url=f"https://sukebei.nyaa.si/download/{c}.torrent",
                        magnet_uri=f"magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        info_hash="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        size_text="4.2 GiB",
                        size_bytes=int(4.2 * 1024 ** 3),
                        seeders=25,
                        leechers=3,
                        uploader="offkab",
                        fits_disk_limit=True,
                    )
                ]
                for c in codes
            }

        app.state.sukebei.batch_search_codes = fake_batch_search

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Public healthcheck
            r = await client.get("/api/health")
            assert r.status_code == 200 and r.json()["ok"] is True

            # Protected endpoint rejects anonymous requests
            r = await client.get("/api/tasks")
            assert r.status_code == 401

            # Wrong password rejected
            r = await client.post("/api/auth/login", json={"password": "wrong"})
            assert r.status_code == 401

            # Correct password sets session cookie
            r = await client.post("/api/auth/login", json={"password": "secret-password"})
            assert r.status_code == 200
            assert r.json()["ok"] is True

            r = await client.get("/api/auth/me")
            assert r.status_code == 200 and r.json()["authenticated"] is True

            # Import fallback works + matches mocked offkab torrents
            r = await client.post(
                "/api/search/import",
                json={
                    "actress_name": "测试女优",
                    "raw_content": "SSIS-001\nSSIS-002",
                    "uploader": "offkab",
                    "fetch_torrents": True,
                },
            )
            assert r.status_code == 200
            data = r.json()
            assert len(data["works"]) == 2
            assert data["works"][0]["torrents"][0]["uploader"] == "offkab"

            # Enqueue first work
            w0 = data["works"][0]
            t0 = w0["torrents"][0]
            r = await client.post(
                "/api/tasks/enqueue",
                json={
                    "items": [
                        {
                            "actress_name": "测试女优",
                            "code": w0["code"],
                            "torrent_title": t0["title"],
                            "torrent_url": t0["torrent_url"],
                            "magnet_uri": t0["magnet_uri"],
                            "info_hash": t0["info_hash"],
                            "expected_size_bytes": t0["size_bytes"],
                        }
                    ]
                },
            )
            assert r.status_code == 200
            task_id = r.json()[0]["id"]

            # Pause and resume queue
            r = await client.post("/api/queue/pause")
            assert r.status_code == 200 and r.json()["queue_paused"] is True
            r = await client.post("/api/queue/resume")
            assert r.status_code == 200 and r.json()["queue_paused"] is False

            # Update runtime settings
            r = await client.put(
                "/api/settings",
                json={"min_free_disk_gb": 4.0, "rclone_base_path": "MyVideos"},
            )
            assert r.status_code == 200
            assert r.json()["min_free_disk_gb"] == 4.0
            assert r.json()["rclone_base_path"] == "MyVideos"

            # Cancel and delete task
            r = await client.post(f"/api/tasks/{task_id}/cancel")
            assert r.status_code == 200 and r.json()["status"] == "CANCELLED"

            r = await client.delete(f"/api/tasks/{task_id}")
            assert r.status_code == 200

            # Static index.html, favicon, and robots.txt serve cleanly
            r = await client.get("/")
            assert r.status_code == 200
            assert "RackNerd" in r.text

            r = await client.get("/favicon.ico")
            assert r.status_code == 200
            assert "svg" in r.headers["content-type"]

            r = await client.get("/robots.txt")
            assert r.status_code == 200
            assert "Disallow: /" in r.text

            # Image proxy rejects loopback / private SSRF targets
            r = await client.get(
                "/api/search/image-proxy", params={"url": "http://127.0.0.1:8080/api/health"}
            )
            assert r.status_code == 400

            # Login brute-force protection returns 429 after repeated failures
            await client.post("/api/auth/logout")
            for _ in range(5):
                r = await client.post(
                    "/api/auth/login",
                    json={"password": "bad"},
                    headers={"X-Real-IP": "203.0.113.99"},
                )
                assert r.status_code == 401
            r = await client.post(
                "/api/auth/login",
                json={"password": "secret-password"},
                headers={"X-Real-IP": "203.0.113.99"},
            )
            assert r.status_code == 429
