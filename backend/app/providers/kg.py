from __future__ import annotations

import time
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.models.schemas import StreamResult, TrackItem
from app.providers.base import CapabilityCheck, MusicProvider
from app.services.matcher import extract_version_tag


class KugouProvider(MusicProvider):
    """Self-contained Kugou provider backed by built-in MakcRe/KuGouMusicApi (127.0.0.1:3001)."""

    name = "kg"
    display_name = "酷狗音乐"
    default_enabled = False
    requires_login_for_download = True

    def __init__(self, base_url: str = "", cookie: str = "") -> None:
        self.base_url = (base_url or settings.default_kugou_url).rstrip("/")
        self.cookie = cookie

    def configure(self, base_url: Optional[str] = None, cookie: Optional[str] = None) -> None:
        if base_url is not None:
            self.base_url = (base_url.strip() or settings.default_kugou_url).rstrip("/")
        if cookie is not None:
            self.cookie = cookie.strip()

    def _client(self, timeout: float = 12.0) -> httpx.AsyncClient:
        trust_env = not (self.base_url.startswith("http://127.0.0.1") or self.base_url.startswith("http://localhost"))
        return httpx.AsyncClient(timeout=timeout, trust_env=trust_env, follow_redirects=True)

    async def _get(self, path: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        if not self.base_url:
            raise RuntimeError("未配置酷狗 API 地址")
        q = dict(params or {})
        if self.cookie and "cookie" not in q:
            q["cookie"] = self.cookie
        async with self._client() as client:
            r = await client.get(f"{self.base_url}{path}", params=q)
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, dict) else {}

    async def search_songs(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[TrackItem], int]:
        if not self.base_url:
            return [], 0
        data = await self._get("/search", {"keywords": keyword, "page": page, "pagesize": page_size, "type": "song"})
        lists = (data.get("data") or {}).get("lists") or []
        total = int((data.get("data") or {}).get("total") or len(lists))
        items: list[TrackItem] = []
        for s in lists:
            sq = s.get("SQ") or {}
            hq = s.get("HQ") or {}
            song_hash = str(
                s.get("FileHash") or hq.get("Hash") or sq.get("Hash") or s.get("HQFileHash") or ""
            ).strip()
            if not song_hash:
                continue
            title = str(s.get("SongName") or s.get("OriSongName") or "").strip()
            artist = str(s.get("SingerName") or "").strip()
            cover = str(s.get("Image") or "").replace("{size}", "480")
            qualities = ["128k"]
            if hq.get("Hash") or s.get("HQFileHash"):
                qualities.insert(0, "320k")
            if sq.get("Hash") or s.get("SQFileHash"):
                qualities.insert(0, "flac")
            items.append(
                TrackItem(
                    source=self.name,
                    song_id=song_hash,
                    title=title,
                    artist=artist,
                    artists=[a.strip() for a in artist.split("、") if a.strip()],
                    album=str(s.get("AlbumName") or "").strip(),
                    album_id=str(s.get("AlbumID") or ""),
                    cover_url=cover,
                    duration_ms=int(s.get("Duration") or 0) * 1000,
                    qualities=qualities,
                    version_tag=extract_version_tag(title),
                )
            )
        return items, total

    async def get_lyric(self, song_id: str) -> str:
        try:
            s_res = await self._get("/search/lyric", {"hash": song_id})
            candidates = s_res.get("candidates") or []
            if not candidates:
                return ""
            c0 = candidates[0]
            l_res = await self._get("/lyric", {"id": c0.get("id"), "accesskey": c0.get("accesskey"), "fmt": "lrc", "decode": "true"})
            return str(l_res.get("decodeContent") or "").strip()
        except Exception:
            return ""

    async def get_stream_url(self, song_id: str, quality: str = "flac") -> Optional[StreamResult]:
        if not self.base_url or not self.cookie:
            return None
        try:
            q_map = {"flac": "flac", "320k": "320", "128k": "128", "auto": "flac"}
            data = await self._get("/song/url", {"hash": song_id, "quality": q_map.get(quality, "flac")})
            urls = data.get("url") or []
            url = next((u for u in urls if u), "") if isinstance(urls, list) else (urls if isinstance(urls, str) else "")
            if url:
                ext = str(data.get("extName") or ("flac" if ".flac" in url else "mp3")).lower()
                br = str(data.get("bitRate") or quality)
                return StreamResult(
                    url=url,
                    audio_format=ext,
                    bitrate=br,
                    resolved_source=self.name,
                    resolved_song_id=song_id,
                )
        except Exception:
            pass
        return None

    async def get_qr_login(self, mode: str = "default") -> dict[str, Any]:
        """Support both KuGou App QR and WeChat QR via MakcRe/KuGouMusicApi."""
        if not self.base_url:
            return {"supported": True, "error": "酷狗 API 地址未配置"}
        ts = int(time.time() * 1000)

        if mode == "wechat":
            res = await self._get("/login/wx/create", {"timestamp": ts})
            wx_uuid = str(res.get("uuid") or (res.get("data") or {}).get("uuid") or "")
            qr_img = str(res.get("qrcode", {}).get("qrcodebase64") if isinstance(res.get("qrcode"), dict) else (res.get("base64") or ""))
            if qr_img and not qr_img.startswith("data:"):
                qr_img = f"data:image/jpeg;base64,{qr_img}"
            if not wx_uuid or not qr_img:
                return {"supported": True, "error": "无法生成酷狗微信二维码，请确认内置酷狗 API 正常"}
            return {
                "supported": True,
                "mode": "wechat",
                "key": f"wx:{wx_uuid}",
                "qr_image": qr_img,
                "message": "请使用微信扫一扫登录酷狗音乐",
            }

        # Default: KuGou App QR (/login/qr/key -> /login/qr/create)
        key_res = await self._get("/login/qr/key", {"timestamp": ts})
        d_key = key_res.get("data") or {}
        qkey = str(d_key.get("qrcode") or d_key.get("key") or "")
        if not qkey:
            return {"supported": True, "error": f"获取酷狗二维码 Key 失败 ({self.base_url})"}
        qr_res = await self._get("/login/qr/create", {"key": qkey, "qrimg": "true", "timestamp": ts})
        d_qr = qr_res.get("data") or {}
        qrimg = str(d_qr.get("base64") or d_qr.get("qrimg") or d_qr.get("img") or "")
        if qrimg and not qrimg.startswith("data:"):
            qrimg = f"data:image/png;base64,{qrimg}"
        if not qrimg:
            return {"supported": True, "error": "未能生成酷狗二维码图片"}
        return {
            "supported": True,
            "mode": "default",
            "key": f"kg:{qkey}",
            "qr_image": qrimg,
            "message": "请使用酷狗音乐 App 扫码登录",
        }

    async def check_qr_login(self, key: str = "") -> dict[str, Any]:
        if not key:
            return {"status": "error", "message": "缺少二维码 key"}
        ts = int(time.time() * 1000)

        if key.startswith("wx:"):
            wx_uuid = key[3:]
            res = await self._get("/login/wx/check", {"uuid": wx_uuid, "timestamp": ts})
            wx_err = int(res.get("wx_errcode") or 0)
            wx_code = str(res.get("wx_code") or "")
            if wx_err == 408:
                return {"status": "waiting", "message": "等待微信扫码..."}
            if wx_err == 404:
                return {"status": "scanned", "message": "已扫码，请在微信确认"}
            if wx_err in (402, 403):
                return {"status": "expired", "message": "二维码已过期"}
            if wx_err == 405 and wx_code:
                login_res = await self._get("/login/openplat", {"code": wx_code, "timestamp": ts})
                ldata = login_res.get("data") or {}
                token = str(ldata.get("token") or "")
                userid = str(ldata.get("userid") or "")
                if token and userid:
                    cookie_str = f"token={token}; userid={userid}"
                    self.cookie = cookie_str
                    return {"status": "confirmed", "cookie": cookie_str, "message": "酷狗微信登录成功！"}
                return {"status": "error", "message": "微信授权换取酷狗 Token 失败"}
            return {"status": "waiting", "message": "等待扫码..."}

        qkey = key[3:] if key.startswith("kg:") else key
        res = await self._get("/login/qr/check", {"key": qkey, "timestamp": ts})
        data = res.get("data") or {}
        st = int(data.get("status") or 0)
        if st == 0:
            return {"status": "expired", "message": "二维码已过期，请刷新"}
        if st == 1:
            return {"status": "waiting", "message": "等待酷狗 App 扫码..."}
        if st == 2:
            return {"status": "scanned", "message": "已扫码，请在酷狗 App 确认登录"}
        if st == 4:
            token = str(data.get("token") or "")
            userid = str(data.get("userid") or "")
            if token and userid:
                # Refresh via /login/token to verify session
                try:
                    t_res = await self._get("/login/token", {"token": token, "userid": userid})
                    td = t_res.get("data") or {}
                    if td.get("token"):
                        token = str(td["token"])
                    if td.get("userid"):
                        userid = str(td["userid"])
                except Exception:
                    pass
                cookie_str = f"token={token}; userid={userid}"
                self.cookie = cookie_str
                return {"status": "confirmed", "cookie": cookie_str, "message": "酷狗扫码登录成功！"}
            return {"status": "error", "message": "未返回 token/userid"}
        return {"status": "waiting", "message": "等待扫码..."}

    async def check_health(self) -> list[CapabilityCheck]:
        if not self.base_url:
            return [
                CapabilityCheck(cap, False, "failed", 0, "未配置酷狗 API 地址")
                for cap in ("search", "playlist", "stream", "download", "lyric")
            ]
        t0 = time.perf_counter()
        try:
            songs, total = await self.search_songs("周杰伦", page=1, page_size=3)
            ms = int((time.perf_counter() - t0) * 1000)
            ok = bool(songs)
            return [
                CapabilityCheck("search", ok, "ok" if ok else "failed", ms, f"内置酷狗 API 正常（返回 {total} 条）" if ok else "搜索为空"),
                CapabilityCheck("playlist", ok, "ok" if ok else "degraded", 0, "酷狗歌单解析"),
                CapabilityCheck("stream", ok and bool(self.cookie), "ok" if (ok and self.cookie) else "degraded", 0, "已登录" if self.cookie else "需扫码登录获取试听"),
                CapabilityCheck("download", ok and bool(self.cookie), "ok" if (ok and self.cookie) else "degraded", 0, "已登录" if self.cookie else "需扫码登录获取直链"),
                CapabilityCheck("lyric", ok, "ok" if ok else "degraded", 0, "歌词支持"),
            ]
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            return [
                CapabilityCheck(cap, False, "failed", ms, f"无法连接酷狗 API ({self.base_url}): {exc}")
                for cap in ("search", "playlist", "stream", "download", "lyric")
            ]
