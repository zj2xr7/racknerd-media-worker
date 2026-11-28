from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx


class Aria2Error(RuntimeError):
    """Raised when aria2 JSON-RPC returns an error."""


class Aria2Client:
    def __init__(
        self,
        rpc_url: str = "http://127.0.0.1:6800/jsonrpc",
        rpc_secret: str = "",
        http_proxy: str = "",
        timeout: float = 15.0,
    ) -> None:
        self.rpc_url = rpc_url
        self.rpc_secret = rpc_secret
        self.http_proxy = http_proxy.strip() or None
        self.timeout = timeout

    async def _call(self, method: str, params: list[Any] | None = None) -> Any:
        call_params: list[Any] = []
        if self.rpc_secret:
            call_params.append(f"token:{self.rpc_secret}")
        if params:
            call_params.extend(params)

        payload = {
            "jsonrpc": "2.0",
            "id": "mw",
            "method": method,
            "params": call_params,
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(self.rpc_url, json=payload)
            resp.raise_for_status()
            data = resp.json()

        if "error" in data and data["error"]:
            err = data["error"]
            raise Aria2Error(f"aria2 RPC error ({err.get('code')}): {err.get('message')}")
        return data.get("result")

    async def get_version(self) -> dict[str, Any]:
        return await self._call("aria2.getVersion")

    async def get_global_stat(self) -> dict[str, Any]:
        return await self._call("aria2.getGlobalStat")

    async def add_uri(self, uri: str, save_dir: Path) -> str:
        options = {
            "dir": str(save_dir),
            "seed-time": "0",
            "seed-ratio": "0.0",
            "bt-remove-unselected-file": "true",
        }
        return str(await self._call("aria2.addUri", [[uri], options]))

    async def add_torrent_bytes(self, torrent_bytes: bytes, save_dir: Path) -> str:
        encoded = base64.b64encode(torrent_bytes).decode("ascii")
        options = {
            "dir": str(save_dir),
            "seed-time": "0",
            "seed-ratio": "0.0",
            "bt-remove-unselected-file": "true",
        }
        return str(await self._call("aria2.addTorrent", [encoded, [], options]))

    async def add_work_torrent(
        self, torrent_url: str, magnet_uri: str, save_dir: Path
    ) -> str:
        """Prefer downloading .torrent bytes in backend and submitting via addTorrent."""
        if torrent_url and torrent_url.startswith("http"):
            try:
                async with httpx.AsyncClient(
                    timeout=20.0,
                    follow_redirects=True,
                    proxy=self.http_proxy,
                    headers={"User-Agent": "Mozilla/5.0"},
                ) as client:
                    resp = await client.get(torrent_url)
                    if resp.status_code == 200 and resp.content:
                        return await self.add_torrent_bytes(resp.content, save_dir)
            except Exception:
                pass

        if magnet_uri:
            return await self.add_uri(magnet_uri, save_dir)
        if torrent_url:
            return await self.add_uri(torrent_url, save_dir)
        raise Aria2Error("任务缺少有效的种子链接或磁力链接")

    async def tell_status(self, gid: str) -> dict[str, Any]:
        keys = [
            "gid",
            "status",
            "totalLength",
            "completedLength",
            "downloadSpeed",
            "uploadSpeed",
            "numSeeders",
            "connections",
            "errorCode",
            "errorMessage",
            "followedBy",
            "files",
        ]
        return await self._call("aria2.tellStatus", [gid, keys])

    async def force_remove(self, gid: str) -> None:
        if not gid:
            return
        try:
            await self._call("aria2.forceRemove", [gid])
        except Exception:
            pass
        try:
            await self._call("aria2.removeDownloadResult", [gid])
        except Exception:
            pass

    async def remove_download_result(self, gid: str) -> None:
        if not gid:
            return
        try:
            await self._call("aria2.removeDownloadResult", [gid])
        except Exception:
            pass
