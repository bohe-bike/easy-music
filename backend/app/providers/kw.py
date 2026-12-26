from __future__ import annotations

import base64
import json
import re
import time
import urllib.parse
import zlib
from typing import Optional

import httpx

from app.models.schemas import AlbumItem, ArtistItem, StreamResult, TrackItem
from app.providers.base import CapabilityCheck, MusicProvider, PlaylistParseResult
from app.services.matcher import extract_version_tag
from app.services.kuwo_media import is_notice

KW_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Referer": "https://www.kuwo.cn/",
}

KW_COVER_BASE = "https://img3.kuwo.cn/star/albumcover/"
KW_ARTIST_HEAD_BASE = "https://star.kuwo.cn/star/starheads/"
KW_BR_MAP = {
    "flac": ("2000kflac", "flac"),
    "320k": ("320kmp3", "mp3"),
    "128k": ("128kmp3", "mp3"),
}


def _safe_json(text: str) -> dict:
    """Kuwo occasionally returns single-quoted JS-like JSON; parse robustly."""
    text = text.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Fallback for Kuwo's single-quote JSON responses
        fixed = text.replace("'", '"')
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            return {}


def _parse_n_minfo(n_minfo: str) -> list[str]:
    qualities: list[str] = []
    if not n_minfo:
        return ["320k", "128k"]
    for segment in n_minfo.split(";"):
        for kv in segment.split(","):
            parts = kv.split(":")
            if len(parts) == 2 and parts[0].strip() == "bitrate":
                br = parts[1].strip()
                if br == "2000" and "flac" not in qualities:
                    qualities.append("flac")
                elif br == "320" and "320k" not in qualities:
                    qualities.append("320k")
                elif br == "128" and "128k" not in qualities:
                    qualities.append("128k")
    return qualities or ["320k", "128k"]


def _build_cover(short_path: str, is_artist: bool = False) -> str:
    if not short_path:
        return ""
    if short_path.startswith("http"):
        return short_path.replace("/120", "/500").replace("/240", "/500")
    base = KW_ARTIST_HEAD_BASE if is_artist else KW_COVER_BASE
    return (base + short_path.lstrip("/")).replace("/120", "/500").replace("/240", "/500")


def _decrypt_kuwo_lyric(raw_bytes: bytes) -> str:
    """Ported from sqmusic NKwSearchHander.queryLyric & LrcUtils."""
    if not raw_bytes or not raw_bytes[:10].startswith(b"tp=content"):
        return ""
    sep = raw_bytes.find(b"\r\n\r\n")
    if sep < 0:
        return ""
    compressed = raw_bytes[sep + 4 :]
    try:
        decompressed = zlib.decompress(compressed)
    except zlib.error:
        return ""
    try:
        decoded_b64 = base64.b64decode(decompressed.decode("utf-8", errors="ignore"))
    except Exception:
        return decompressed.decode("gb18030", errors="ignore")

    key = b"yeelion"
    key_len = len(key)
    out = bytes(b ^ key[i % key_len] for i, b in enumerate(decoded_b64))
    lrc_text = out.decode("gb18030", errors="ignore")
    # Strip word-level <n1,n2> timing pairs and keep clean line LRC
    lrc_text = re.sub(r"<\d+,-?\d+>", "", lrc_text)
    lrc_text = re.sub(r"\[kuwo:\d+\]\r?\n?", "", lrc_text)
    return lrc_text.strip()


class KuwoProvider(MusicProvider):
    name = "kw"
    display_name = "酷我音乐"
    default_enabled = True
    requires_login_for_download = False

    def _client(self, timeout: float = 12.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(headers=KW_HEADERS, timeout=timeout, follow_redirects=True)

    async def search_tips(self, keyword: str) -> list[str]:
        url = f"https://kuwo.cn/openapi/v1/www/search/searchKey?key={urllib.parse.quote(keyword)}&httpsStatus=1"
        try:
            async with self._client(6.0) as client:
                r = await client.get(url)
                data = r.json()
                if data.get("code") == 200 and isinstance(data.get("data"), list):
                    tips: list[str] = []
                    for row in data["data"]:
                        m = re.search(r"RELWORD=([^\r\n]*)", str(row))
                        if m:
                            tips.append(m.group(1).strip())
                    return tips[:10]
        except Exception:
            pass
        return []

    async def search_songs(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[TrackItem], int]:
        pn = max(0, page - 1)
        url = (
            f"http://search.kuwo.cn/r.s?client=kt&encoding=utf8&rformat=json&mobi=1&vipver=1"
            f"&pn={pn}&rn={page_size}&correct=1&all={urllib.parse.quote(keyword)}&ft=music"
        )
        async with self._client() as client:
            r = await client.get(url)
            data = _safe_json(r.text)
        total = int(data.get("TOTAL") or 0)
        items: list[TrackItem] = []
        for e in data.get("abslist") or []:
            song_id = str(e.get("MUSICRID") or "").replace("MUSIC_", "").strip()
            if not song_id:
                continue
            title = str(e.get("NAME") or e.get("SONGNAME") or "").strip()
            artist_raw = str(e.get("ARTIST") or "").strip()
            artists = [a.strip() for a in artist_raw.split("&") if a.strip()]
            album = str(e.get("ALBUM") or "").strip()
            try:
                dur_ms = int(float(e.get("DURATION") or 0) * 1000)
            except (ValueError, TypeError):
                dur_ms = 0
            cover = _build_cover(e.get("web_albumpic_short") or "")
            if not cover and e.get("web_artistpic_short"):
                cover = _build_cover(e.get("web_artistpic_short"), is_artist=True)
            qualities = _parse_n_minfo(str(e.get("N_MINFO") or ""))
            items.append(
                TrackItem(
                    source=self.name,
                    song_id=song_id,
                    title=title,
                    artist=" & ".join(artists) if artists else artist_raw,
                    artists=artists,
                    album=album,
                    album_id=str(e.get("ALBUMID") or ""),
                    cover_url=cover,
                    duration_ms=dur_ms,
                    qualities=qualities,
                    version_tag=extract_version_tag(title),
                )
            )
        return items, total

    async def search_artists(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[ArtistItem], int]:
        pn = max(0, page - 1)
        url = (
            f"http://search.kuwo.cn/r.s?client=kt&encoding=utf8&rformat=json&mobi=1&vipver=1"
            f"&pn={pn}&rn={page_size}&correct=1&all={urllib.parse.quote(keyword)}&ft=artist"
        )
        async with self._client() as client:
            r = await client.get(url)
            data = _safe_json(r.text)
        total = int(data.get("TOTAL") or 0)
        items: list[ArtistItem] = []
        for e in data.get("abslist") or []:
            items.append(
                ArtistItem(
                    source=self.name,
                    artist_id=str(e.get("ARTISTID") or ""),
                    name=str(e.get("ARTIST") or "").strip(),
                    cover_url=_build_cover(e.get("hts_PICPATH") or "", is_artist=True),
                    album_count=int(e.get("ALBUMNUM") or 0),
                )
            )
        return items, total

    async def search_albums(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[AlbumItem], int]:
        pn = max(0, page - 1)
        url = (
            f"http://search.kuwo.cn/r.s?client=kt&encoding=utf8&rformat=json&mobi=1&vipver=1"
            f"&pn={pn}&rn={page_size}&correct=1&all={urllib.parse.quote(keyword)}&ft=album"
        )
        async with self._client() as client:
            r = await client.get(url)
            data = _safe_json(r.text)
        total = int(data.get("TOTAL") or 0)
        items: list[AlbumItem] = []
        for e in data.get("albumlist") or []:
            items.append(
                AlbumItem(
                    source=self.name,
                    album_id=str(e.get("albumid") or ""),
                    name=str(e.get("name") or "").strip(),
                    artist=str(e.get("artist") or "").strip(),
                    artist_id=str(e.get("artistid") or ""),
                    cover_url=_build_cover(e.get("pic") or ""),
                    publish_time=str(e.get("pub") or ""),
                )
            )
        return items, total

    async def get_song_detail(self, song_id: str) -> Optional[TrackItem]:
        url = (
            "http://musicpay.kuwo.cn/music.pay?newver=2&uid=0&sid=&android_id=76a84aed3ff799de&from=ar"
            "&deviceid=76a84aed3ff799de&ver=11.1.9.1&src=kwplayer_ar_11.1.9.1_kwtest.apk&appuid=2752816366"
            "&allpay=1&notrace=0&oaid=bbcdcf642ce70f13&op=query&action=play&signver=new&filter=no"
            f"&apiversion=2&local=0&quality=H&preload=0&ids={song_id}"
        )
        img_url = (
            "http://artistpicserver.kuwo.cn/pic.web?prod=kwplayer_ar_11.3.4.1&corp=kuwo"
            f"&source=kwplayer_ar_11.3.4.1_hw.apk&type=rid_pic&pictype=url&content=list&size=500&rid={song_id}&jfencv=user,android_id"
        )
        async with self._client() as client:
            r = await client.get(url)
            data = _safe_json(r.text)
            songs = data.get("songs") or []
            if not songs:
                return None
            info = songs[0]
            cover = ""
            try:
                ir = await client.get(img_url)
                if ir.text.strip().startswith("http"):
                    cover = ir.text.strip()
            except Exception:
                pass
        title = str(info.get("name") or "").strip()
        artist = str(info.get("artist") or "").strip()
        try:
            dur_ms = int(float(info.get("duration") or 0) * 1000)
        except (ValueError, TypeError):
            dur_ms = 0
        return TrackItem(
            source=self.name,
            song_id=str(song_id),
            title=title,
            artist=artist,
            artists=[a.strip() for a in artist.split("&") if a.strip()],
            album=str(info.get("album") or "").strip(),
            album_id=str(info.get("albumid") or ""),
            cover_url=cover,
            duration_ms=dur_ms,
            qualities=["flac", "320k", "128k"],
            version_tag=extract_version_tag(title),
        )

    async def get_artist_albums(self, artist_id: str) -> list[AlbumItem]:
        url = (
            f"https://search.kuwo.cn/r.s?pn=0&rn=100&artistid={artist_id}&stype=albumlist"
            "&sortby=1&alflac=1&show_copyright_off=1&pcmp4=1&encoding=utf8&plat=pc&thost=search.kuwo.cn"
            "&vipver=MUSIC_9.1.1.2_BCS2&devid=38668888&pcjson=1"
        )
        async with self._client() as client:
            r = await client.get(url)
            data = _safe_json(r.text)
        items: list[AlbumItem] = []
        for e in data.get("albumlist") or []:
            items.append(
                AlbumItem(
                    source=self.name,
                    album_id=str(e.get("albumid") or ""),
                    name=str(e.get("name") or "").strip(),
                    artist=str(e.get("artist") or "").strip(),
                    artist_id=str(e.get("artistid") or artist_id),
                    cover_url=_build_cover(e.get("pic") or ""),
                    publish_time=str(e.get("pub") or ""),
                    description=str(e.get("info") or ""),
                )
            )
        return items

    async def get_artist_songs(self, artist_id: str, page: int = 1, page_size: int = 50) -> list[TrackItem]:
        pn = max(0, page - 1)
        url = (
            f"https://search.kuwo.cn/r.s?pn={pn}&rn={page_size}&artistid={artist_id}&stype=artist2music"
            "&sortby=0&alflac=1&show_copyright_off=1&pcmp4=1&encoding=utf8&plat=pc&thost=search.kuwo.cn"
            "&vipver=MUSIC_9.1.1.2_BCS2&devid=38668888&newver=1&pcjson=1"
        )
        async with self._client() as client:
            r = await client.get(url)
            data = _safe_json(r.text)
        artist_name = str(data.get("artist") or "").strip()
        items: list[TrackItem] = []
        for e in data.get("musiclist") or []:
            rid = str(e.get("musicrid") or "").replace("MUSIC_", "").strip()
            if not rid:
                continue
            title = str(e.get("name") or "").strip()
            try:
                dur_ms = int(float(e.get("duration") or 0) * 1000)
            except (ValueError, TypeError):
                dur_ms = 0
            cover = _build_cover(e.get("web_albumpic_short") or "")
            items.append(
                TrackItem(
                    source=self.name,
                    song_id=rid,
                    title=title,
                    artist=artist_name or str(e.get("artist") or "").strip(),
                    artists=[a.strip() for a in (artist_name or str(e.get("artist") or "")).split("&") if a.strip()],
                    album=str(e.get("album") or "").strip(),
                    album_id=str(e.get("albumid") or ""),
                    cover_url=cover,
                    duration_ms=dur_ms,
                    qualities=_parse_n_minfo(str(e.get("N_MINFO") or "")),
                    version_tag=extract_version_tag(title),
                )
            )
        return items

    async def get_album_detail(self, album_id: str) -> tuple[Optional[AlbumItem], list[TrackItem]]:
        url = (
            f"https://search.kuwo.cn/r.s?pn=0&rn=100&albumid={album_id}&stype=albuminfo"
            "&show_copyright_off=1&alflac=1&pcmp4=1&encoding=utf8&plat=pc"
            "&vipver=MUSIC_9.1.1.2_BCS2&devid=38668888&newver=1&pcjson=1"
        )
        async with self._client() as client:
            r = await client.get(url)
            data = _safe_json(r.text)
        if not data:
            return None, []
        album_cover = _build_cover(data.get("img") or data.get("pic") or "")
        album = AlbumItem(
            source=self.name,
            album_id=str(data.get("albumid") or album_id),
            name=str(data.get("name") or "").strip(),
            artist=str(data.get("artist") or "").strip(),
            artist_id=str(data.get("artistid") or ""),
            cover_url=album_cover,
            publish_time=str(data.get("pub") or ""),
            song_count=int(data.get("songnum") or len(data.get("musiclist") or [])),
            description=str(data.get("info") or ""),
        )
        tracks: list[TrackItem] = []
        for e in data.get("musiclist") or []:
            rid = str(e.get("id") or "").replace("MUSIC_", "").strip()
            if not rid:
                continue
            title = str(e.get("name") or "").strip()
            artist_raw = str(e.get("artist") or album.artist).strip()
            try:
                dur_ms = int(float(e.get("duration") or 0) * 1000)
            except (ValueError, TypeError):
                dur_ms = 0
            tracks.append(
                TrackItem(
                    source=self.name,
                    song_id=rid,
                    title=title,
                    artist=artist_raw,
                    artists=[a.strip() for a in artist_raw.split("&") if a.strip()],
                    album=album.name,
                    album_id=album.album_id,
                    cover_url=_build_cover(e.get("web_albumpic_short") or "") or album_cover,
                    duration_ms=dur_ms,
                    qualities=_parse_n_minfo(str(e.get("N_MINFO") or "")),
                    version_tag=extract_version_tag(title),
                )
            )
        return album, tracks

    async def get_lyric(self, song_id: str) -> str:
        # 1) Try encrypted PC lyric endpoint (supports bilingual translation)
        key = b"yeelion"
        params = f"user=12345,web,web,web&requester=localhost&req=1&rid=MUSIC_{song_id}&lrcx=1".encode("utf-8")
        xored = bytes(b ^ key[i % len(key)] for i, b in enumerate(params))
        encoded = base64.b64encode(xored).decode("ascii")
        url = f"http://newlyric.kuwo.cn/newlyric.lrc?{encoded}"
        try:
            async with self._client(10.0) as client:
                r = await client.get(url)
                lrc = _decrypt_kuwo_lyric(r.content)
                if lrc:
                    return lrc
        except Exception:
            pass

        # 2) Fallback to H5 songinfoandlrc endpoint
        h5_url = f"https://m.kuwo.cn/newh5/singles/songinfoandlrc?musicId={song_id}&httpsStatus=1"
        try:
            async with self._client(10.0) as client:
                r = await client.get(h5_url)
                data = r.json()
                lrc_list = (data.get("data") or {}).get("lrclist") or []
                lines: list[str] = []
                for row in lrc_list:
                    t = float(row.get("time") or 0)
                    mins = int(t // 60)
                    secs = t % 60
                    lines.append(f"[{mins:02d}:{secs:05.2f}]{row.get('lineLyric', '')}")
                return "\n".join(lines).strip()
        except Exception:
            return ""

    async def get_stream_url(self, song_id: str, quality: str = "flac") -> Optional[StreamResult]:
        order = ["flac", "320k", "128k"] if quality in ("auto", "flac") else [quality, "320k", "128k"]
        seen: set[str] = set()
        for q in order:
            if q in seen:
                continue
            seen.add(q)
            br_val, default_fmt = KW_BR_MAP.get(q, ("320kmp3", "mp3"))
            url = (
                "https://mobi.kuwo.cn/mobi.s?f=web&user=0&source=kwplayer_ar_5.0.0.0_B_jiakong_vh.apk"
                f"&type=convert_url_with_sign&rid={song_id}&br={br_val}"
            )
            try:
                async with self._client(10.0) as client:
                    r = await client.get(url)
                    data = r.json()
                    payload = data.get("data") or {}
                    stream_url = str(payload.get("url") or "").strip()
                    if stream_url:
                        fmt = str(payload.get("format") or default_fmt).lower().strip()
                        bitrate = str(payload.get("bitrate") or q).strip()
                        return StreamResult(
                            url=stream_url,
                            audio_format=fmt,
                            bitrate=bitrate,
                            resolved_source=self.name,
                            resolved_song_id=str(song_id),
                        )
            except Exception:
                continue
        return None

    def can_handle_url(self, url: str) -> bool:
        return "kuwo.cn" in url.lower()

    async def parse_url(self, url: str) -> Optional[PlaylistParseResult]:
        # Album URL
        m_album = re.search(r"album(?:_detail)?/(\d+)", url)
        if m_album:
            album, tracks = await self.get_album_detail(m_album.group(1))
            if album:
                return PlaylistParseResult(
                    name=album.name,
                    source=self.name,
                    cover_url=album.cover_url,
                    tracks=tracks,
                )

        # Playlist URL
        m_pl = re.search(r"playlist(?:_detail)?/(\d+)|pid=(\d+)", url)
        if m_pl:
            pid = m_pl.group(1) or m_pl.group(2)
            tracks: list[TrackItem] = []
            pl_name = f"酷我歌单 {pid}"
            cover_url = ""
            async with self._client() as client:
                pn = 0
                while True:
                    api_url = (
                        f"http://nplserver.kuwo.cn/pl.svc?op=getlistinfo&pid={pid}&pn={pn}&rn=100"
                        "&encode=utf8&keyset=pl2012&vipver=MUSIC_9.1.1.2_BCS2&newver=1"
                    )
                    r = await client.get(api_url)
                    data = _safe_json(r.text)
                    if pn == 0:
                        pl_name = str(data.get("title") or pl_name)
                        cover_url = str(data.get("pic") or "")
                    musiclist = data.get("musiclist") or []
                    for e in musiclist:
                        rid = str(e.get("id") or "").replace("MUSIC_", "").strip()
                        if not rid:
                            continue
                        title = str(e.get("name") or "").strip()
                        artist = str(e.get("artist") or "").strip()
                        try:
                            dur_ms = int(float(e.get("duration") or 0) * 1000)
                        except (ValueError, TypeError):
                            dur_ms = 0
                        tracks.append(
                            TrackItem(
                                source=self.name,
                                song_id=rid,
                                title=title,
                                artist=artist,
                                artists=[a.strip() for a in artist.split("&") if a.strip()],
                                album=str(e.get("album") or "").strip(),
                                album_id=str(e.get("albumid") or ""),
                                duration_ms=dur_ms,
                                qualities=_parse_n_minfo(str(e.get("N_MINFO") or "")),
                                version_tag=extract_version_tag(title),
                            )
                        )
                    total = int(data.get("total") or 0)
                    if len(tracks) >= total or not musiclist:
                        break
                    pn += 1
            return PlaylistParseResult(name=pl_name, source=self.name, cover_url=cover_url, tracks=tracks)

        return None

    async def check_health(self) -> list[CapabilityCheck]:
        results: list[CapabilityCheck] = []
        # 1. Search
        t0 = time.perf_counter()
        sample_id = ""
        try:
            songs, total = await self.search_songs("周杰伦 晴天", page=1, page_size=3)
            ms = int((time.perf_counter() - t0) * 1000)
            if songs:
                sample_id = songs[0].song_id
                results.append(CapabilityCheck("search", True, "ok", ms, f"返回 {total} 条结果"))
            else:
                results.append(CapabilityCheck("search", False, "failed", ms, "搜索结果为空"))
        except Exception as exc:
            results.append(CapabilityCheck("search", False, "failed", int((time.perf_counter() - t0) * 1000), str(exc)))

        # 2. Stream / Download URL
        if sample_id:
            t0 = time.perf_counter()
            try:
                stream = await self.get_stream_url(sample_id, "flac")
                if stream and stream.url:
                    async with self._client(10.0) as client:
                        async with client.stream("GET", stream.url, headers={**stream.headers, "Range": "bytes=0-2047"}) as resp:
                            resp.raise_for_status()
                            if await is_notice(client, resp, songs[0].duration_ms):
                                raise ValueError("酷我返回异常短音频或非音频内容，可能为提示音")
                            head = await anext(resp.aiter_bytes(2048), b"")
                            if len(head) < 16 or not (
                                head.startswith((b"fLaC", b"ID3", b"RIFF", b"OggS"))
                                or head[4:8] == b"ftyp"
                                or (head[0] == 0xFF and head[1] & 0xE0 == 0xE0)
                            ):
                                raise ValueError("酷我直链未返回可识别的音频头")
                ms = int((time.perf_counter() - t0) * 1000)
                if stream and stream.url:
                    results.append(CapabilityCheck("stream", True, "ok", ms, f"音频片段可读 ({stream.audio_format})"))
                    results.append(CapabilityCheck("download", True, "ok", ms, "音频片段可读，完整性在下载后校验"))
                else:
                    results.append(CapabilityCheck("stream", False, "failed", ms, "未获取到直链"))
                    results.append(CapabilityCheck("download", False, "failed", ms, "未获取到下载直链"))
            except Exception as exc:
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(CapabilityCheck("stream", False, "failed", ms, str(exc)))
                results.append(CapabilityCheck("download", False, "failed", ms, str(exc)))

            # 3. Lyric
            t0 = time.perf_counter()
            try:
                lrc = await self.get_lyric(sample_id)
                ms = int((time.perf_counter() - t0) * 1000)
                results.append(
                    CapabilityCheck("lyric", bool(lrc), "ok" if lrc else "degraded", ms, "歌词解析正常" if lrc else "示例歌曲无歌词")
                )
            except Exception as exc:
                results.append(CapabilityCheck("lyric", False, "failed", int((time.perf_counter() - t0) * 1000), str(exc)))
        else:
            for cap in ("stream", "download", "lyric"):
                results.append(CapabilityCheck(cap, False, "failed", 0, "依赖搜索失败"))

        results.append(CapabilityCheck("playlist", True, "ok", 0, "支持酷我歌单与专辑链接解析"))
        return results
