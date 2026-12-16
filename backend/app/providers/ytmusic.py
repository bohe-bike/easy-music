from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Optional

from app.core.network import create_http_client, get_overseas_proxy, get_overseas_proxy_info
from app.models.schemas import AlbumItem, ArtistItem, StreamResult, TrackItem
from app.providers.base import CapabilityCheck, MusicProvider, PlaylistParseResult
from app.services.lrclib import fetch_lrclib_lyric
from app.services.matcher import extract_version_tag


def _parse_duration_str(dur: str) -> int:
    if not dur:
        return 0
    parts = [p for p in str(dur).split(":") if p.isdigit()]
    if len(parts) == 2:
        return (int(parts[0]) * 60 + int(parts[1])) * 1000
    if len(parts) == 3:
        return (int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])) * 1000
    return 0


def _best_thumb(thumbs: Any) -> str:
    if isinstance(thumbs, list) and thumbs:
        url = str(thumbs[-1].get("url") or "")
        return re.sub(r"=w\d+-h\d+", "=w544-h544", url)
    return ""


class YouTubeMusicProvider(MusicProvider):
    """Overseas music provider powered by ytmusicapi (search/metadata) + yt-dlp (pure audio stream)."""

    name = "ytmusic"
    display_name = "YouTube Music"
    default_enabled = True
    requires_login_for_download = False

    def __init__(self) -> None:
        super().__init__()
        # Short-TTL append-only search snapshot cache keyed by (kind, keyword, proxy_mode, proxy_url)
        self._search_cache: dict[tuple[str, str, str, str], tuple[float, list[Any], int]] = {}

    def _build_ytmusic(self, proxy: str, direct: bool = False):
        import requests
        from requests.adapters import HTTPAdapter
        from ytmusicapi import YTMusic

        # Enforce explicit connect/read timeout even when callers pass timeout=None (#13)
        class _TimeoutAdapter(HTTPAdapter):
            def send(self, request, **kwargs):
                if kwargs.get("timeout") is None:
                    kwargs["timeout"] = (5, 10)
                return super().send(request, **kwargs)

        sess = requests.Session()
        adapter = _TimeoutAdapter()
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        if direct:
            sess.trust_env = False
            sess.proxies = {}
        elif proxy:
            sess.proxies = {"http": proxy, "https": proxy}
        return YTMusic(requests_session=sess)

    def _row_to_track(self, row: dict[str, Any], default_album: str = "", default_cover: str = "") -> Optional[TrackItem]:
        vid = str(row.get("videoId") or "").strip()
        if not vid:
            return None
        title = str(row.get("title") or "").strip()
        if not title:
            return None
        artists_raw = row.get("artists") or []
        artists = [str(a.get("name") or "").strip() for a in artists_raw if isinstance(a, dict) and a.get("name")]
        album_obj = row.get("album")
        album_name = (
            str(album_obj.get("name") or "").strip()
            if isinstance(album_obj, dict)
            else (str(album_obj).strip() if isinstance(album_obj, str) else default_album)
        )
        album_id = str(album_obj.get("id") or "") if isinstance(album_obj, dict) else ""
        dur_sec = row.get("duration_seconds")
        dur_ms = int(dur_sec) * 1000 if dur_sec else _parse_duration_str(str(row.get("duration") or ""))
        cover = _best_thumb(row.get("thumbnails")) or default_cover
        return TrackItem(
            source=self.name,
            song_id=vid,
            title=title,
            artist=" & ".join(artists),
            artists=artists,
            album=album_name or default_album,
            album_id=album_id,
            cover_url=cover,
            duration_ms=dur_ms,
            # Do NOT claim fake 320k before stream extraction (#05)
            qualities=[],
            version_tag=extract_version_tag(title),
        )

    async def _cached_search(
        self,
        filter_kind: str,
        keyword: str,
        want: int,
        parser_fn,
        id_fn,
        bypass_cache: bool = False,
    ) -> list[Any]:
        pinfo = await get_overseas_proxy_info()
        proxy = pinfo["effective_url"]
        mode = pinfo["mode"]
        direct = mode == "direct"

        cache_key = (filter_kind, keyword.strip().lower(), mode, proxy)
        now = time.monotonic()
        cached = None if bypass_cache else self._search_cache.get(cache_key)
        if cached and (now - cached[0]) < 120.0 and (len(cached[1]) >= want or cached[2] >= want):
            return cached[1]

        fetch_limit = max(want, 60)

        def _do():
            ytm = self._build_ytmusic(proxy, direct=direct)
            return ytm.search(keyword, filter=filter_kind, limit=fetch_limit)

        raw = await asyncio.to_thread(_do)
        fresh = parser_fn(raw or [])

        # Append-only merge when expanding an existing fresh cache so already-displayed pages NEVER shift or repeat (#08)
        if cached and (now - cached[0]) < 120.0:
            merged = list(cached[1])
            seen_ids = {id_fn(x) for x in merged}
            for item in fresh:
                iid = id_fn(item)
                if iid not in seen_ids:
                    seen_ids.add(iid)
                    merged.append(item)
            items = merged
        else:
            items = fresh

        if not bypass_cache:
            if len(self._search_cache) >= 64:
                oldest_key = min(self._search_cache, key=lambda k: self._search_cache[k][0])
                self._search_cache.pop(oldest_key, None)
            self._search_cache[cache_key] = (now, items, fetch_limit)
        return items

    async def search_songs(
        self, keyword: str, page: int = 1, page_size: int = 20, bypass_cache: bool = False
    ) -> tuple[list[TrackItem], int]:
        want = page * page_size + 1

        def _parse(raw):
            seen: set[str] = set()
            out: list[TrackItem] = []
            for r in raw:
                t = self._row_to_track(r)
                if t and t.song_id not in seen:
                    seen.add(t.song_id)
                    out.append(t)
            return out

        tracks = await self._cached_search(
            "songs", keyword, want, _parse, id_fn=lambda x: x.song_id, bypass_cache=bypass_cache
        )
        start = max(0, (page - 1) * page_size)
        return tracks[start : start + page_size], len(tracks)

    async def search_artists(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[ArtistItem], int]:
        want = page * page_size + 1

        def _parse(raw):
            seen: set[str] = set()
            out: list[ArtistItem] = []
            for a in raw:
                bid = str(a.get("browseId") or "")
                if bid and bid not in seen:
                    seen.add(bid)
                    out.append(
                        ArtistItem(
                            source=self.name,
                            artist_id=bid,
                            name=str(a.get("artist") or a.get("title") or "").strip(),
                            cover_url=_best_thumb(a.get("thumbnails")),
                        )
                    )
            return out

        items = await self._cached_search("artists", keyword, want, _parse, id_fn=lambda x: x.artist_id)
        start = max(0, (page - 1) * page_size)
        return items[start : start + page_size], len(items)

    async def search_albums(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[AlbumItem], int]:
        want = page * page_size + 1

        def _parse(raw):
            seen: set[str] = set()
            out: list[AlbumItem] = []
            for al in raw:
                bid = str(al.get("browseId") or "")
                if not bid or bid in seen:
                    continue
                seen.add(bid)
                artists = [str(a.get("name") or "") for a in (al.get("artists") or []) if isinstance(a, dict) and a.get("name")]
                out.append(
                    AlbumItem(
                        source=self.name,
                        album_id=bid,
                        name=str(al.get("title") or "").strip(),
                        artist=" & ".join(artists),
                        cover_url=_best_thumb(al.get("thumbnails")),
                        publish_time=str(al.get("year") or ""),
                    )
                )
            return out

        items = await self._cached_search("albums", keyword, want, _parse, id_fn=lambda x: x.album_id)
        start = max(0, (page - 1) * page_size)
        return items[start : start + page_size], len(items)

    async def get_album_detail(self, album_id: str) -> tuple[Optional[AlbumItem], list[TrackItem]]:
        pinfo = await get_overseas_proxy_info()
        proxy, direct = pinfo["effective_url"], pinfo["mode"] == "direct"

        def _do():
            ytm = self._build_ytmusic(proxy, direct=direct)
            return ytm.get_album(album_id)

        data = await asyncio.to_thread(_do)
        if not data:
            return None, []
        cover = _best_thumb(data.get("thumbnails"))
        artists = [str(a.get("name") or "") for a in (data.get("artists") or []) if isinstance(a, dict) and a.get("name")]
        album = AlbumItem(
            source=self.name,
            album_id=album_id,
            name=str(data.get("title") or "").strip(),
            artist=" & ".join(artists),
            cover_url=cover,
            publish_time=str(data.get("year") or ""),
            song_count=int(data.get("trackCount") or len(data.get("tracks") or [])),
            description=str(data.get("description") or ""),
        )
        tracks = [
            t
            for r in (data.get("tracks") or [])
            if (t := self._row_to_track(r, default_album=album.name, default_cover=cover)) is not None
        ]
        return album, tracks

    async def get_artist_songs(self, artist_id: str, page: int = 1, page_size: int = 50) -> list[TrackItem]:
        pinfo = await get_overseas_proxy_info()
        proxy, direct = pinfo["effective_url"], pinfo["mode"] == "direct"
        want_unique = page * page_size + 1

        def _do():
            ytm = self._build_ytmusic(proxy, direct=direct)
            data = ytm.get_artist(artist_id) or {}
            songs_section = data.get("songs") or {}
            browse_id = str(songs_section.get("browseId") or "").strip()
            if browse_id:
                fetch_limit = max(120, want_unique + 25)
                last_tracks: list[Any] = []
                for _ in range(3):
                    try:
                        pl = ytm.get_playlist(browse_id, limit=fetch_limit)
                        raw_tracks = (pl or {}).get("tracks") or []
                    except Exception:
                        break
                    last_tracks = raw_tracks
                    uniq_cnt = len({str(r.get("videoId") or "").strip() for r in raw_tracks if r.get("videoId")})
                    if uniq_cnt >= want_unique or len(raw_tracks) < fetch_limit:
                        break
                    fetch_limit = max(fetch_limit * 2, want_unique + 60)
                if last_tracks:
                    return last_tracks
            return songs_section.get("results") or []

        results = await asyncio.to_thread(_do)
        seen: set[str] = set()
        tracks: list[TrackItem] = []
        for r in results:
            t = self._row_to_track(r)
            if t and t.song_id not in seen:
                seen.add(t.song_id)
                tracks.append(t)
        start = max(0, (page - 1) * page_size)
        return tracks[start : start + page_size]

    async def get_lyric(self, song_id: str) -> str:
        pinfo = await get_overseas_proxy_info()
        proxy, direct = pinfo["effective_url"], pinfo["mode"] == "direct"
        try:
            def _do():
                ytm = self._build_ytmusic(proxy, direct=direct)
                wp = ytm.get_watch_playlist(videoId=song_id)
                return wp

            wp = await asyncio.to_thread(_do)
            wp_tracks = (wp or {}).get("tracks") or []
            if wp_tracks:
                t0 = wp_tracks[0]
                t_name = str(t0.get("title") or "")
                t_ar = " & ".join(str(a.get("name") or "") for a in (t0.get("artists") or []) if a.get("name"))
                dur_ms = _parse_duration_str(str(t0.get("length") or ""))
                synced = await fetch_lrclib_lyric(t_name, t_ar, duration_ms=dur_ms)
                if synced:
                    return synced
        except Exception:
            pass
        return ""

    async def get_stream_url(self, song_id: str, quality: str = "auto") -> Optional[StreamResult]:
        """Extract pure-audio M4A/MP4 stream via yt-dlp; reject video or unsupported containers (#05)."""
        pinfo = await get_overseas_proxy_info()
        proxy = pinfo["effective_url"]
        direct = pinfo["mode"] == "direct"

        def _extract():
            import yt_dlp

            opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                # Strictly pure audio in mutagen-taggable M4A/MP4 container (#05)
                "format": "bestaudio[ext=m4a][vcodec=none]/bestaudio[ext=mp4][vcodec=none]",
                "socket_timeout": 12,
            }
            if direct:
                # Explicitly bypass environment HTTP_PROXY / HTTPS_PROXY in direct mode
                opts["proxy"] = ""
            elif proxy:
                opts["proxy"] = proxy
            url = f"https://music.youtube.com/watch?v={song_id}"
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=False)

        try:
            info = await asyncio.to_thread(_extract)
            if not info or not info.get("url"):
                return None
            vcodec = str(info.get("vcodec") or "none").lower()
            if vcodec != "none":
                return None
            ext = str(info.get("ext") or "").lower()
            if ext not in ("m4a", "mp4"):
                return None
            abr_raw = info.get("abr")
            bitrate = f"~{int(abr_raw)}k" if abr_raw else "未知码率"
            http_headers = dict(info.get("http_headers") or {})
            return StreamResult(
                url=str(info["url"]),
                audio_format="m4a",
                bitrate=bitrate,
                resolved_source=self.name,
                resolved_song_id=song_id,
                headers=http_headers,
            )
        except Exception:
            return None

    def can_handle_url(self, url: str) -> bool:
        u = (url or "").lower()
        return "music.youtube.com" in u or "youtube.com/playlist" in u

    async def parse_url(self, url: str) -> Optional[PlaylistParseResult]:
        pinfo = await get_overseas_proxy_info()
        proxy, direct = pinfo["effective_url"], pinfo["mode"] == "direct"

        # 1. Album browse URL: music.youtube.com/browse/MPRE... (#11)
        m_browse = re.search(r"music\.youtube\.com/browse/(MPRE[A-Za-z0-9_-]+)", url)
        if m_browse:
            album, tracks = await self.get_album_detail(m_browse.group(1))
            if album:
                return PlaylistParseResult(
                    name=album.name,
                    source=self.name,
                    cover_url=album.cover_url,
                    tracks=tracks,
                )

        # 2. Playlist URL: ?list=...
        m_list = re.search(r"[?&]list=([A-Za-z0-9_-]+)", url)
        if m_list:
            pid = m_list.group(1)

            def _do():
                ytm = self._build_ytmusic(proxy, direct=direct)
                return ytm.get_playlist(pid, limit=None)

            data = await asyncio.to_thread(_do)
            if not data:
                return None
            cover = _best_thumb(data.get("thumbnails"))
            tracks = [t for r in (data.get("tracks") or []) if (t := self._row_to_track(r, default_cover=cover)) is not None]
            raw_tc = data.get("trackCount") or 0
            try:
                expected_total = int(str(raw_tc).replace(",", "").strip() or 0)
            except Exception:
                expected_total = 0
            is_complete = True
            incomplete_reason = ""
            if expected_total > 0 and len(tracks) < expected_total:
                is_complete = False
                incomplete_reason = f"YouTube Music 歌单仅获取到 {len(tracks)}/{expected_total} 首（可能未完整拉取）"
            return PlaylistParseResult(
                name=str(data.get("title") or "YouTube Music 歌单"),
                source=self.name,
                cover_url=cover,
                tracks=tracks,
                is_complete=is_complete,
                expected_total=expected_total or len(tracks),
                incomplete_reason=incomplete_reason,
            )
        return None

    async def check_health(self) -> list[CapabilityCheck]:
        """Independently verify search, stream Range 206, playlist, and LRCLIB (#12)."""
        results: list[CapabilityCheck] = []
        t0 = time.perf_counter()
        sample_id = ""
        sample_album_id = ""
        try:
            songs, total = await self.search_songs("YOASOBI", page=1, page_size=3, bypass_cache=True)
            ms = int((time.perf_counter() - t0) * 1000)
            if songs:
                sample_id = songs[0].song_id
                sample_album_id = songs[0].album_id or ""
                results.append(CapabilityCheck("search", True, "ok", ms, f"海外搜索正常（返回 {total} 条）"))
            else:
                results.append(CapabilityCheck("search", False, "failed", ms, "搜索返回空结果"))
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            hint = "（若 NAS 无法直连外网，请在下方配置「海外音源代理」）"
            results.append(CapabilityCheck("search", False, "failed", ms, f"连接失败{hint}: {exc}"))
            for cap in ("playlist", "stream", "download", "lyric"):
                results.append(CapabilityCheck(cap, False, "pending", 0, "搜索失败，跳过检测"))
            return results

        # Stream + bounded Range read rejecting HTML, tiny payloads, and non-audio bytes (#09, #12)
        if sample_id:
            t0 = time.perf_counter()
            st = await self.get_stream_url(sample_id)
            if st and st.url:
                try:
                    async with await create_http_client(
                        overseas=True, url_hint=st.url, timeout=10.0, headers={**st.headers, "Range": "bytes=0-2047"}
                    ) as client:
                        async with client.stream("GET", st.url) as resp:
                            chunks = bytearray()
                            async for chunk in resp.aiter_bytes(1024):
                                chunks.extend(chunk)
                                if len(chunks) >= 2048:
                                    break
                            sample_bytes = bytes(chunks[:2048])
                            status_code = resp.status_code
                            ct = (resp.headers.get("content-type") or "").lower()
                        ms = int((time.perf_counter() - t0) * 1000)
                        head = sample_bytes[:64].lstrip().lower()
                        is_html = ("text/html" in ct) or head.startswith((b"<!doctype", b"<html", b"<head", b"<?xml", b"{"))
                        has_audio_magic = (
                            (len(sample_bytes) >= 8 and sample_bytes[4:8] == b"ftyp")
                            or sample_bytes.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"fLaC", b"OggS", b"RIFF", b"\x1a\x45\xdf\xa3"))
                        )
                        # Require real audio container header (never trust Content-Type alone on text errors, #09)
                        ok_audio = (
                            status_code in (200, 206)
                            and len(sample_bytes) >= 16
                            and not is_html
                            and has_audio_magic
                        )
                        if ok_audio:
                            results.append(CapabilityCheck("stream", True, "ok", ms, f"试听流可读 ({st.audio_format.upper()} {st.bitrate})"))
                            results.append(CapabilityCheck("download", True, "ok", ms, f"纯音频下载可用 ({st.audio_format.upper()} {st.bitrate})"))
                        else:
                            reason = f"返回非音频内容 ({ct or '无媒体类型'}, {len(sample_bytes)} 字节)"
                            results.append(CapabilityCheck("stream", False, "failed", ms, reason))
                            results.append(CapabilityCheck("download", False, "failed", ms, reason))
                except Exception as exc:
                    ms = int((time.perf_counter() - t0) * 1000)
                    results.append(CapabilityCheck("stream", False, "failed", ms, f"音频读取失败: {exc}"))
                    results.append(CapabilityCheck("download", False, "failed", ms, f"音频读取失败: {exc}"))
            else:
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(CapabilityCheck("stream", False, "failed", ms, "未能提取纯音频流"))
                results.append(CapabilityCheck("download", False, "failed", ms, "未能提取纯音频流"))
        else:
            results.append(CapabilityCheck("stream", False, "pending", 0, "无样本歌曲，待检测"))
            results.append(CapabilityCheck("download", False, "pending", 0, "无样本歌曲，待检测"))

        # Independent LRCLIB lyric check (#12)
        t0 = time.perf_counter()
        try:
            lrc = await fetch_lrclib_lyric("Yellow", "Coldplay", "Parachutes", 266000)
            ms = int((time.perf_counter() - t0) * 1000)
            results.append(
                CapabilityCheck("lyric", bool(lrc), "ok" if lrc else "degraded", ms, "LRCLIB 同步歌词正常" if lrc else "LRCLIB 未返回歌词")
            )
        except Exception as exc:
            results.append(CapabilityCheck("lyric", False, "failed", int((time.perf_counter() - t0) * 1000), str(exc)))

        # Honestly distinguish album probe vs playlist probe (#09): album probe does not claim playlist ok
        if sample_album_id:
            t0 = time.perf_counter()
            try:
                alb, alb_tracks = await self.get_album_detail(sample_album_id)
                ms = int((time.perf_counter() - t0) * 1000)
                if alb and alb_tracks:
                    results.append(CapabilityCheck("playlist", False, "pending", ms, f"专辑解析正常（{len(alb_tracks)} 首）；歌单接口待实际链接验证"))
                else:
                    results.append(CapabilityCheck("playlist", False, "degraded", ms, "专辑详情返回为空，歌单待验证"))
            except Exception as exc:
                results.append(CapabilityCheck("playlist", False, "failed", int((time.perf_counter() - t0) * 1000), f"专辑探测失败: {exc}"))
        else:
            results.append(CapabilityCheck("playlist", False, "pending", 0, "未单独探测歌单接口"))
        return results
