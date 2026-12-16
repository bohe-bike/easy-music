from __future__ import annotations

import re
import time
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.models.schemas import AlbumItem, ArtistItem, StreamResult, TrackItem
from app.providers.base import CapabilityCheck, MusicProvider, PlaylistParseResult
from app.services.matcher import extract_version_tag

NE_LEVEL_MAP = {
    "flac": "lossless",
    "320k": "exhigh",
    "128k": "standard",
    "auto": "lossless",
}


class NeteaseProvider(MusicProvider):
    """Self-contained NetEase provider talking to built-in @neteasecloudmusicapienhanced/api (127.0.0.1:3000)."""

    name = "netease"
    display_name = "网易云音乐"
    default_enabled = True
    requires_login_for_download = False  # Free tracks work; VIP tracks require QR login or fallback

    def __init__(self, base_url: str = "", cookie: str = "") -> None:
        self.base_url = (base_url or settings.default_netease_url).rstrip("/")
        self.cookie = cookie

    def configure(self, base_url: Optional[str] = None, cookie: Optional[str] = None) -> None:
        if base_url is not None:
            self.base_url = (base_url.strip() or settings.default_netease_url).rstrip("/")
        if cookie is not None:
            self.cookie = cookie.strip()

    def _client(self, timeout: float = 12.0) -> httpx.AsyncClient:
        # Bypass host proxy for local loopback built-in API
        trust_env = not (self.base_url.startswith("http://127.0.0.1") or self.base_url.startswith("http://localhost"))
        return httpx.AsyncClient(timeout=timeout, trust_env=trust_env, follow_redirects=True)

    async def _get(self, path: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        q = dict(params or {})
        headers: dict[str, str] = {}
        if self.cookie:
            headers["Cookie"] = self.cookie
        url = f"{self.base_url}{path}"
        async with self._client() as client:
            if self.cookie and len(self.cookie) > 500:
                # Pass long NetEase cookies via POST + Cookie header to avoid URL length limits
                r = await client.post(url, params=q, json={"cookie": self.cookie}, headers=headers)
            else:
                if self.cookie:
                    q["cookie"] = self.cookie
                r = await client.get(url, params=q, headers=headers)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict):
                # Capture Set-Cookie header fallback for QR login
                set_cookies = r.headers.get_list("set-cookie")
                if set_cookies and not data.get("cookie"):
                    data["_set_cookie"] = "; ".join(c.split(";", 1)[0] for c in set_cookies)
                return data
            return {}

    def _parse_song_obj(self, s: dict[str, Any]) -> TrackItem:
        song_id = str(s.get("id") or "")
        title = str(s.get("name") or "").strip()
        ar_list = s.get("ar") or s.get("artists") or []
        artists = [str(a.get("name") or "").strip() for a in ar_list if a.get("name")]
        al = s.get("al") or s.get("album") or {}
        album_name = str(al.get("name") or "").strip()
        album_id = str(al.get("id") or "")
        cover = str(al.get("picUrl") or "")
        if cover.startswith("http://"):
            cover = cover.replace("http://", "https://", 1)
        dur_ms = int(s.get("dt") or s.get("duration") or 0)

        qualities: list[str] = []
        if s.get("sq") or s.get("hr"):
            qualities.append("flac")
        if s.get("h"):
            qualities.append("320k")
        if s.get("l") or s.get("m") or not qualities:
            qualities.append("128k")

        fee = int(s.get("fee") or 0)
        is_vip = fee == 1
        return TrackItem(
            source=self.name,
            song_id=song_id,
            title=title,
            artist=" & ".join(artists),
            artists=artists,
            album=album_name,
            album_id=album_id,
            cover_url=cover,
            duration_ms=dur_ms,
            qualities=qualities,
            version_tag=extract_version_tag(title),
            is_trial_only=(is_vip and not bool(self.cookie)),
            trial_duration_ms=30000 if (is_vip and not bool(self.cookie)) else 0,
            extra={"fee": fee},
        )

    async def search_tips(self, keyword: str) -> list[str]:
        try:
            data = await self._get("/search/suggest", {"keywords": keyword})
            songs = (data.get("result") or {}).get("songs") or []
            tips = []
            for s in songs:
                name = s.get("name", "")
                artists = s.get("artists") or []
                ar = artists[0].get("name", "") if artists else ""
                tips.append(f"{name} {ar}".strip())
            return tips[:10]
        except Exception:
            return []

    async def search_songs(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[TrackItem], int]:
        data = await self._get(
            "/cloudsearch",
            {"keywords": keyword, "type": 1, "limit": page_size, "offset": max(0, page - 1) * page_size},
        )
        res = data.get("result") or {}
        total = int(res.get("songCount") or 0)
        songs = [self._parse_song_obj(s) for s in (res.get("songs") or [])]
        return songs, total

    async def search_artists(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[ArtistItem], int]:
        data = await self._get(
            "/cloudsearch",
            {"keywords": keyword, "type": 100, "limit": page_size, "offset": max(0, page - 1) * page_size},
        )
        res = data.get("result") or {}
        total = int(res.get("artistCount") or 0)
        items = [
            ArtistItem(
                source=self.name,
                artist_id=str(a.get("id") or ""),
                name=str(a.get("name") or ""),
                cover_url=str(a.get("img1v1Url") or a.get("picUrl") or ""),
                album_count=int(a.get("albumSize") or 0),
            )
            for a in (res.get("artists") or [])
        ]
        return items, total

    async def search_albums(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[AlbumItem], int]:
        data = await self._get(
            "/cloudsearch",
            {"keywords": keyword, "type": 10, "limit": page_size, "offset": max(0, page - 1) * page_size},
        )
        res = data.get("result") or {}
        total = int(res.get("albumCount") or 0)
        items = [
            AlbumItem(
                source=self.name,
                album_id=str(al.get("id") or ""),
                name=str(al.get("name") or ""),
                artist=str((al.get("artist") or {}).get("name") or ""),
                artist_id=str((al.get("artist") or {}).get("id") or ""),
                cover_url=str(al.get("picUrl") or ""),
                song_count=int(al.get("size") or 0),
            )
            for al in (res.get("albums") or [])
        ]
        return items, total

    async def get_song_detail(self, song_id: str) -> Optional[TrackItem]:
        data = await self._get("/song/detail", {"ids": song_id})
        songs = data.get("songs") or []
        return self._parse_song_obj(songs[0]) if songs else None

    async def get_artist_albums(self, artist_id: str) -> list[AlbumItem]:
        data = await self._get("/artist/album", {"id": artist_id, "limit": 50})
        return [
            AlbumItem(
                source=self.name,
                album_id=str(al.get("id") or ""),
                name=str(al.get("name") or ""),
                artist=str((al.get("artist") or {}).get("name") or ""),
                artist_id=artist_id,
                cover_url=str(al.get("picUrl") or ""),
                song_count=int(al.get("size") or 0),
            )
            for al in (data.get("hotAlbums") or [])
        ]

    async def get_artist_songs(self, artist_id: str, page: int = 1, page_size: int = 50) -> list[TrackItem]:
        data = await self._get("/artist/top/song", {"id": artist_id})
        return [self._parse_song_obj(s) for s in (data.get("songs") or [])[:page_size]]

    async def get_album_detail(self, album_id: str) -> tuple[Optional[AlbumItem], list[TrackItem]]:
        data = await self._get("/album", {"id": album_id})
        al = data.get("album") or {}
        if not al:
            return None, []
        album = AlbumItem(
            source=self.name,
            album_id=str(al.get("id") or album_id),
            name=str(al.get("name") or ""),
            artist=str((al.get("artist") or {}).get("name") or ""),
            artist_id=str((al.get("artist") or {}).get("id") or ""),
            cover_url=str(al.get("picUrl") or ""),
            song_count=int(al.get("size") or len(data.get("songs") or [])),
            description=str(al.get("description") or ""),
        )
        tracks = [self._parse_song_obj(s) for s in (data.get("songs") or [])]
        return album, tracks

    async def get_lyric(self, song_id: str) -> str:
        try:
            data = await self._get("/lyric", {"id": song_id})
            return str((data.get("lrc") or {}).get("lyric") or "").strip()
        except Exception:
            return ""

    async def get_stream_url(self, song_id: str, quality: str = "flac") -> Optional[StreamResult]:
        level = NE_LEVEL_MAP.get(quality, "lossless")
        data: dict[str, Any] = {}
        try:
            data = await self._get("/song/url/v1", {"id": song_id, "level": level})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                br = 999000 if quality in ("auto", "flac") else (320000 if quality == "320k" else 128000)
                data = await self._get("/song/url", {"id": song_id, "br": br})
            else:
                raise
        items = data.get("data") or []
        if not items:
            return None
        row = items[0]
        url = str(row.get("url") or "").strip()
        if not url:
            return None
        free_trial = row.get("freeTrialInfo")
        is_trial = bool(free_trial)
        trial_ms = 0
        if isinstance(free_trial, dict):
            trial_ms = max(0, int((free_trial.get("end") or 30) - (free_trial.get("start") or 0)) * 1000)
        fmt = str(row.get("type") or "mp3").lower()
        br = f"{int(row.get('br') or 0) // 1000}k" if row.get("br") else quality
        return StreamResult(
            url=url,
            audio_format=fmt,
            bitrate=br,
            is_trial=is_trial,
            trial_duration_ms=trial_ms,
            resolved_source=self.name,
            resolved_song_id=str(song_id),
        )

    def can_handle_url(self, url: str) -> bool:
        return "music.163.com" in url.lower() or "163cn.tv" in url.lower()

    async def parse_url(self, url: str) -> Optional[PlaylistParseResult]:
        target_url = url
        if "163cn.tv" in url.lower():
            try:
                async with httpx.AsyncClient(follow_redirects=True, timeout=8.0) as client:
                    r = await client.get(url)
                    target_url = str(r.url)
            except Exception:
                pass

        m_pl = re.search(r"playlist\?id=(\d+)|playlist/(\d+)", target_url)
        if m_pl:
            pid = m_pl.group(1) or m_pl.group(2)
            detail = await self._get("/playlist/detail", {"id": pid})
            pl = detail.get("playlist") or {}
            tracks_res = await self._get("/playlist/track/all", {"id": pid, "limit": 500, "offset": 0})
            tracks = [self._parse_song_obj(s) for s in (tracks_res.get("songs") or [])]
            return PlaylistParseResult(
                name=str(pl.get("name") or f"网易云歌单 {pid}"),
                source=self.name,
                cover_url=str(pl.get("coverImgUrl") or ""),
                tracks=tracks,
            )

        m_al = re.search(r"album\?id=(\d+)|album/(\d+)", target_url)
        if m_al:
            aid = m_al.group(1) or m_al.group(2)
            album, tracks = await self.get_album_detail(aid)
            if album:
                return PlaylistParseResult(name=album.name, source=self.name, cover_url=album.cover_url, tracks=tracks)

        return None

    async def get_similar_songs(self, song_id: str) -> list[TrackItem]:
        try:
            data = await self._get("/simi/song", {"id": song_id})
            return [self._parse_song_obj(s) for s in (data.get("songs") or [])]
        except Exception:
            return []

    async def get_similar_artists(self, artist_id: str) -> list[ArtistItem]:
        try:
            data = await self._get("/simi/artist", {"id": artist_id})
            return [
                ArtistItem(
                    source=self.name,
                    artist_id=str(a.get("id") or ""),
                    name=str(a.get("name") or ""),
                    cover_url=str(a.get("picUrl") or ""),
                )
                for a in (data.get("artists") or [])
            ]
        except Exception:
            return []

    async def get_native_daily_recommend(self) -> list[TrackItem]:
        if not self.cookie:
            return []
        try:
            data = await self._get("/recommend/songs")
            daily = (data.get("data") or {}).get("dailySongs") or []
            return [self._parse_song_obj(s) for s in daily]
        except Exception:
            return []

    async def get_qr_login(self, mode: str = "default") -> dict[str, Any]:
        ts = int(time.time() * 1000)
        key_res = await self._get("/login/qr/key", {"timestamp": ts})
        unikey = str((key_res.get("data") or {}).get("unikey") or "")
        if not unikey:
            return {"supported": True, "error": "无法获取网易云二维码 Key"}
        qr_res = await self._get("/login/qr/create", {"key": unikey, "qrimg": "true", "timestamp": ts})
        qrimg = str((qr_res.get("data") or {}).get("qrimg") or "")
        return {"supported": True, "key": unikey, "qr_image": qrimg, "message": "请使用网易云音乐 App 扫码"}

    async def check_qr_login(self, key: str = "") -> dict[str, Any]:
        if not key:
            return {"status": "error", "message": "缺少二维码 key"}
        res = await self._get("/login/qr/check", {"key": key, "timestamp": int(time.time() * 1000)})
        code = int(res.get("code") or 0)
        if code == 800:
            return {"status": "expired", "message": "二维码已过期"}
        if code == 801:
            return {"status": "waiting", "message": "等待扫码"}
        if code == 802:
            return {"status": "scanned", "message": "已扫码，请在手机确认"}
        if code == 803:
            cookie = str(res.get("cookie") or res.get("_set_cookie") or "").strip()
            self.cookie = cookie
            return {"status": "confirmed", "cookie": cookie, "message": "网易云登录成功，账号已持久化保存"}
        return {"status": "waiting", "message": str(res.get("message") or "")}

    async def check_health(self) -> list[CapabilityCheck]:
        results: list[CapabilityCheck] = []
        t0 = time.perf_counter()
        sample_id = ""
        try:
            songs, total = await self.search_songs("周杰伦", page=1, page_size=3)
            ms = int((time.perf_counter() - t0) * 1000)
            if songs:
                sample_id = songs[0].song_id
                results.append(CapabilityCheck("search", True, "ok", ms, f"内置 API 正常，返回 {total} 条"))
            else:
                results.append(CapabilityCheck("search", False, "failed", ms, "搜索返回空结果"))
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            msg = f"无法连接网易云 API ({self.base_url}): {exc}"
            for cap in ("search", "playlist", "stream", "download", "lyric"):
                results.append(CapabilityCheck(cap, False, "failed", ms, msg))
            return results

        results.append(CapabilityCheck("playlist", True, "ok", 0, "支持网易云歌单/专辑解析与相似推荐"))
        if sample_id:
            t0 = time.perf_counter()
            try:
                stream = await self.get_stream_url(sample_id, "320k")
                ms = int((time.perf_counter() - t0) * 1000)
                if stream and not stream.is_trial:
                    results.append(CapabilityCheck("stream", True, "ok", ms, "试听直链正常"))
                    results.append(CapabilityCheck("download", True, "ok", ms, "完整版下载可用"))
                elif stream and stream.is_trial:
                    results.append(CapabilityCheck("stream", True, "degraded", ms, "VIP 曲目仅试听，需扫码登录"))
                    results.append(CapabilityCheck("download", False, "degraded", ms, "未登录/无 VIP，下载将自动跨源匹配酷我"))
                else:
                    results.append(CapabilityCheck("stream", False, "degraded", ms, "未获取到直链，建议扫码登录"))
                    results.append(CapabilityCheck("download", False, "degraded", ms, "未登录，下载将自动跨源匹配酷我"))
            except Exception as exc:
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(CapabilityCheck("stream", False, "failed", ms, str(exc)))
                results.append(CapabilityCheck("download", False, "failed", ms, str(exc)))

            t0 = time.perf_counter()
            try:
                lrc = await self.get_lyric(sample_id)
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(CapabilityCheck("lyric", bool(lrc), "ok" if lrc else "degraded", ms, "歌词正常" if lrc else "无歌词"))
            except Exception as exc:
                results.append(CapabilityCheck("lyric", False, "failed", int((time.perf_counter() - t0) * 1000), str(exc)))
        return results
