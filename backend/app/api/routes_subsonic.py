from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import mimetypes
import random
import re
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, quote

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from mutagen import File as MutagenFile
from sqlalchemy import desc, select

from app.core.auth import get_setting_value, set_setting_value
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.network import create_http_client
from app.models.db_models import DailyRecommendation, LibraryTrack
from app.models.schemas import DownloadCreateRequest
from app.providers.registry import registry
from app.services.downloader import download_manager
from app.services.library import scan_music_library
from app.services.lrclib import fetch_lrclib_lyric
from app.services.matcher import evaluate_candidates
from app.services.recommend import current_recommend_date, get_daily_recommendations
from app.services.stream_fallback import open_cross_source_upstream, resolve_cross_source_stream

router = APIRouter(tags=["subsonic"])

SUBSONIC_API_VERSION = "1.16.1"
SUBSONIC_SERVER_TYPE = "EasyMusic"
SUBSONIC_XMLNS = "http://subsonic.org/restapi"

_COVER_CACHE_TTL = 1800.0
_COVER_CACHE_MAX = 128
_cover_cache: dict[str, tuple[float, bytes, str]] = {}

_LRC_TIME_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]")


def _iso_utc(dt: Optional[datetime]) -> str:
    if not dt:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if dt.tzinfo is None:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _artist_id(artist_name: str) -> str:
    key = (artist_name or "未知歌手").strip().lower()
    return "ar-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def _album_id(artist_name: str, album_name: str) -> str:
    key = f"{(artist_name or '未知歌手').strip().lower()}\0{(album_name or '未知专辑').strip().lower()}"
    return "al-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        s = str(val or "").strip()
        if "/" in s:
            s = s.split("/", 1)[0]
        return int(s) if s else default
    except Exception:
        return default


def _guess_audio_mime(ext: str) -> tuple[str, str]:
    suffix = (ext or "").lstrip(".").lower()
    mapping = {
        "flac": "audio/flac",
        "mp3": "audio/mpeg",
        "m4a": "audio/mp4",
        "aac": "audio/aac",
        "ogg": "audio/ogg",
        "opus": "audio/opus",
        "wav": "audio/wav",
        "wma": "audio/x-ms-wma",
        "ape": "audio/ape",
    }
    if suffix in mapping:
        return suffix, mapping[suffix]
    mime, _ = mimetypes.guess_type(f"a.{suffix}") if suffix else (None, None)
    return (suffix or "mp3"), (mime or "audio/mpeg")


def _index_letter(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return "#"
    ch = s[0].upper()
    if "A" <= ch <= "Z":
        return ch
    return "#"


# -------------------- Subsonic Response Formatting (JSON / JSONP / XML) --------------------
def _dict_to_xml(parent: ET.Element, data: dict[str, Any]) -> None:
    for key, val in data.items():
        if val is None:
            continue
        if key == "value" and parent.tag in ("lyrics", "line"):
            parent.text = str(val)
            continue
        if isinstance(val, bool):
            parent.set(key, "true" if val else "false")
        elif isinstance(val, (int, float, str)):
            parent.set(key, str(val))
        elif isinstance(val, dict):
            child = ET.SubElement(parent, key)
            _dict_to_xml(child, val)
        elif isinstance(val, list):
            for item in val:
                child = ET.SubElement(parent, key)
                if isinstance(item, dict):
                    _dict_to_xml(child, item)
                else:
                    child.text = str(item)


def _subsonic_response(
    payload: dict[str, Any],
    fmt: str = "xml",
    callback: str = "",
    status_str: str = "ok",
) -> Response:
    base: dict[str, Any] = {
        "status": status_str,
        "version": SUBSONIC_API_VERSION,
        "type": SUBSONIC_SERVER_TYPE,
        "serverVersion": settings.app_version,
        "openSubsonic": True,
    }
    base.update(payload)

    fmt_l = (fmt or "xml").lower()
    if fmt_l == "json":
        return JSONResponse(content={"subsonic-response": base})
    if fmt_l == "jsonp":
        import json

        cb = re.sub(r"[^A-Za-z0-9_$.]", "", callback or "callback") or "callback"
        body = f"{cb}({json.dumps({'subsonic-response': base}, ensure_ascii=False)});"
        return Response(content=body, media_type="application/javascript; charset=utf-8")

    root = ET.Element("subsonic-response", {"xmlns": SUBSONIC_XMLNS})
    _dict_to_xml(root, base)
    xml_bytes = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")
    return Response(content=xml_bytes, media_type="application/xml; charset=utf-8")


def _subsonic_error(code: int, message: str, fmt: str = "xml", callback: str = "") -> Response:
    return _subsonic_response(
        {"error": {"code": code, "message": message}},
        fmt=fmt,
        callback=callback,
        status_str="failed",
    )


# -------------------- Subsonic Auth & Parameter Parsing --------------------
PENDING_FAV_KEY = "subsonic.pending_favorite_keys"


async def _load_pending_fav_keys(session) -> set[str]:
    raw = await get_setting_value(session, PENDING_FAV_KEY, "[]")
    try:
        vals = json.loads(raw or "[]")
        return {str(v) for v in vals if v} if isinstance(vals, list) else set()
    except Exception:
        return set()


async def _save_pending_fav_keys(session, keys: set[str]) -> None:
    await set_setting_value(session, PENDING_FAV_KEY, json.dumps(sorted(keys), ensure_ascii=False))


async def _find_local_track_for_rec(session, rec: DailyRecommendation) -> Optional[LibraryTrack]:
    if not rec or not rec.norm_key:
        return None
    return (
        await session.execute(
            select(LibraryTrack).where(
                LibraryTrack.norm_key == rec.norm_key,
                LibraryTrack.is_offline == False,  # noqa: E712
            )
        )
    ).scalars().first()


async def get_subsonic_config() -> dict[str, Any]:
    """Subsonic is disabled by default on fresh installs and has no hardcoded fallback credentials (P1-04)."""
    async with AsyncSessionLocal() as session:
        enabled_raw = await get_setting_value(session, "subsonic.enabled", "false")
        username = (await get_setting_value(session, "subsonic.username", "")).strip()
        password = await get_setting_value(session, "subsonic.password", "")
    return {
        "enabled": enabled_raw.lower() == "true",
        "username": username,
        "password": password,
    }


async def _parse_params(request: Request) -> dict[str, list[str]]:
    params: dict[str, list[str]] = {}
    for k, v in request.query_params.multi_items():
        params.setdefault(k, []).append(v)

    if request.method.upper() == "POST":
        ct = (request.headers.get("content-type") or "").lower()
        try:
            body = await request.body()
            if body and ("application/x-www-form-urlencoded" in ct or not ct):
                parsed = parse_qs(body.decode("utf-8", errors="ignore"), keep_blank_values=True)
                for k, vals in parsed.items():
                    params.setdefault(k, []).extend(vals)
            elif body and "multipart/form-data" in ct:
                form = await request.form()
                for k, v in form.multi_items():
                    params.setdefault(k, []).append(str(v))
        except Exception:
            pass
    return params


def _p_one(params: dict[str, list[str]], key: str, default: str = "") -> str:
    vals = params.get(key)
    return vals[-1] if vals else default


def _p_all(params: dict[str, list[str]], key: str) -> list[str]:
    return list(params.get(key, []))


async def _authenticate(params: dict[str, list[str]]) -> tuple[Optional[str], Optional[tuple[int, str]]]:
    cfg = await get_subsonic_config()
    if not cfg["enabled"]:
        return None, (50, "Subsonic API is disabled in Easy Music settings")
    if not cfg["username"] or not cfg["password"]:
        return None, (50, "Subsonic credentials are not configured")

    u = _p_one(params, "u")
    p = _p_one(params, "p")
    t = _p_one(params, "t")
    s = _p_one(params, "s")

    if not u:
        return None, (10, "Required parameter is missing: u")

    if not hmac.compare_digest(u, cfg["username"]):
        return None, (40, "Wrong username or password")

    configured_pw = cfg["password"]
    if t and s:
        expected = hashlib.md5(f"{configured_pw}{s}".encode("utf-8")).hexdigest()
        if hmac.compare_digest(t.lower(), expected.lower()):
            return u, None
        return None, (40, "Wrong username or password")

    if p:
        raw_pw = p
        if p.startswith("enc:"):
            try:
                raw_pw = bytes.fromhex(p[4:]).decode("utf-8")
            except Exception:
                return None, (40, "Wrong username or password")
        if hmac.compare_digest(raw_pw, configured_pw):
            return u, None
        return None, (40, "Wrong username or password")

    return None, (40, "Wrong username or password")


# -------------------- Library & Recommendation Projections --------------------
def _track_to_subsonic(t: LibraryTrack) -> dict[str, Any]:
    artist = (t.artist or "未知歌手").strip()
    album = (t.album or "未知专辑").strip()
    al_id = _album_id(artist, album)
    ar_id = _artist_id(artist)
    ext = t.audio_format or Path(t.rel_path).suffix
    suffix, content_type = _guess_audio_mime(ext)
    item: dict[str, Any] = {
        "id": f"tr-{t.id}",
        "parent": al_id,
        "isDir": False,
        "title": t.title or Path(t.rel_path).stem,
        "album": album,
        "artist": artist,
        "track": _safe_int(t.track_number, 0),
        "discNumber": _safe_int(t.disc_number, 1) or 1,
        "year": _safe_int(t.year, 0),
        "coverArt": f"tr-{t.id}",
        "size": int(t.file_size or 0),
        "contentType": content_type,
        "suffix": suffix,
        "duration": max(0, int((t.duration_ms or 0) // 1000)),
        "bitRate": int(t.bitrate_kbps or (1000 if suffix == "flac" else 320)),
        "path": t.rel_path,
        "isVideo": False,
        "created": _iso_utc(t.created_at),
        "albumId": al_id,
        "artistId": ar_id,
        "type": "music",
        "mediaType": "song",
    }
    if t.is_favorite:
        item["starred"] = _iso_utc(t.updated_at or t.created_at)
    if not item["year"]:
        item.pop("year", None)
    if not item["track"]:
        item.pop("track", None)
    return item


def _rec_to_subsonic(
    r: DailyRecommendation,
    local_match: Optional[LibraryTrack] = None,
    today: str = "",
    pending_fav_keys: Optional[set[str]] = None,
) -> dict[str, Any]:
    artist = (r.artist or "未知歌手").strip()
    album = f"今日每日推荐 ({today})" if today else "今日每日推荐"
    if local_match:
        ext = local_match.audio_format or Path(local_match.rel_path).suffix
        suffix, content_type = _guess_audio_mime(ext)
        item: dict[str, Any] = {
            "id": f"rec-{r.id}",
            "parent": "al-daily",
            "isDir": False,
            "title": local_match.title or r.title,
            "album": album,
            "artist": local_match.artist or artist,
            "track": max(1, int(r.position or 1)),
            "discNumber": 1,
            "coverArt": f"tr-{local_match.id}" if local_match.has_cover else f"rec-{r.id}",
            "size": int(local_match.file_size or 0),
            "contentType": content_type,
            "suffix": suffix,
            "duration": max(0, int((local_match.duration_ms or r.duration_ms or 0) // 1000)),
            "bitRate": int(local_match.bitrate_kbps or (1000 if suffix == "flac" else 320)),
            "path": f"DailyRecommend/{artist} - {r.title}.{suffix}",
            "isVideo": False,
            "created": _iso_utc(r.created_at),
            "albumId": "al-daily",
            "artistId": _artist_id(local_match.artist or artist),
            "type": "music",
            "mediaType": "song",
        }
        if local_match.is_favorite:
            item["starred"] = _iso_utc(local_match.updated_at or local_match.created_at)
        return item

    # Unresolved online recommendation: omit unverified container format, bitrate & fabricated file size (P1-06)
    item = {
        "id": f"rec-{r.id}",
        "parent": "al-daily",
        "isDir": False,
        "title": r.title,
        "album": album,
        "artist": artist,
        "track": max(1, int(r.position or 1)),
        "discNumber": 1,
        "coverArt": f"rec-{r.id}",
        "duration": max(0, int((r.duration_ms or 0) // 1000)),
        "path": f"DailyRecommend/{artist} - {r.title}",
        "isVideo": False,
        "created": _iso_utc(r.created_at),
        "albumId": "al-daily",
        "artistId": _artist_id(artist),
        "type": "music",
        "mediaType": "song",
    }
    if pending_fav_keys and r.norm_key and r.norm_key in pending_fav_keys:
        item["starred"] = _iso_utc(r.created_at)
    return item


async def _load_online_library_tracks() -> list[LibraryTrack]:
    async with AsyncSessionLocal() as session:
        return list(
            (
                await session.execute(
                    select(LibraryTrack)
                    .where(LibraryTrack.is_offline == False)  # noqa: E712
                    .order_by(desc(LibraryTrack.created_at), desc(LibraryTrack.id))
                )
            )
            .scalars()
            .all()
        )


def _build_catalog(
    tracks: list[LibraryTrack],
    daily_recs: Optional[list[DailyRecommendation]] = None,
    daily_local_map: Optional[dict[str, LibraryTrack]] = None,
    daily_date: str = "",
    pending_fav_keys: Optional[set[str]] = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Aggregate local library tracks + online daily recommendations into Subsonic ID3 catalog."""
    albums: dict[str, dict[str, Any]] = {}
    artists: dict[str, dict[str, Any]] = {}
    all_songs: list[dict[str, Any]] = []

    for t in tracks:
        song_dict = _track_to_subsonic(t)
        all_songs.append(song_dict)

        artist_name = (t.artist or "未知歌手").strip()
        album_name = (t.album or "未知专辑").strip()
        ar_id = _artist_id(artist_name)
        al_id = _album_id(artist_name, album_name)

        if ar_id not in artists:
            artists[ar_id] = {
                "id": ar_id,
                "name": artist_name,
                "coverArt": f"tr-{t.id}",
                "albumCount": 0,
                "_album_ids": set(),
                "_tracks": [],
            }
        artists[ar_id]["_tracks"].append(t)
        if t.has_cover and artists[ar_id]["coverArt"] == "":
            artists[ar_id]["coverArt"] = f"tr-{t.id}"

        if al_id not in albums:
            albums[al_id] = {
                "id": al_id,
                "name": album_name,
                "artist": artist_name,
                "artistId": ar_id,
                "coverArt": f"tr-{t.id}",
                "songCount": 0,
                "duration": 0,
                "created": _iso_utc(t.created_at),
                "year": _safe_int(t.year, 0),
                "_created_dt": t.created_at or datetime.min,
                "_starred": False,
                "_tracks": [],
                "_song_dicts": [],
            }
        al = albums[al_id]
        al["_tracks"].append(t)
        al["_song_dicts"].append(song_dict)
        al["songCount"] += 1
        al["duration"] += max(0, int((t.duration_ms or 0) // 1000))
        if t.is_favorite:
            al["_starred"] = True
        if t.created_at and t.created_at > al["_created_dt"]:
            al["_created_dt"] = t.created_at
            al["created"] = _iso_utc(t.created_at)
        if not al["year"] and t.year:
            al["year"] = _safe_int(t.year, 0)
        if t.has_cover:
            al["coverArt"] = f"tr-{t.id}"
            artists[ar_id]["coverArt"] = f"tr-{t.id}"

        artists[ar_id]["_album_ids"].add(al_id)

    # Register all daily recommendations under virtual album ("al-daily") so both
    # Albums -> Daily Recommend and Playlists -> Daily Recommend always show the exact same full list.
    daily_rec_songs: list[dict[str, Any]] = []
    local_map = daily_local_map or {}
    if daily_recs:
        daily_ar_id = _artist_id("Easy Music 每日推荐")
        for r in daily_recs:
            sdict = _rec_to_subsonic(
                r,
                local_match=local_map.get(r.norm_key),
                today=daily_date,
                pending_fav_keys=pending_fav_keys,
            )
            daily_rec_songs.append(sdict)
            all_songs.append(sdict)
            ar_name = (sdict.get("artist") or "未知歌手").strip()
            ar_id = _artist_id(ar_name)
            if ar_id not in artists:
                artists[ar_id] = {
                    "id": ar_id,
                    "name": ar_name,
                    "coverArt": sdict.get("coverArt") or f"rec-{r.id}",
                    "albumCount": 0,
                    "_album_ids": set(),
                    "_tracks": [],
                    "_rec_ids": [],
                }
            artists[ar_id].setdefault("_rec_ids", []).append(r.id)
            artists[ar_id]["_album_ids"].add("al-daily")

        if daily_rec_songs:
            if daily_ar_id not in artists:
                artists[daily_ar_id] = {
                    "id": daily_ar_id,
                    "name": "Easy Music 每日推荐",
                    "coverArt": "pl-daily",
                    "albumCount": 0,
                    "_album_ids": set(),
                    "_tracks": [],
                }
            artists[daily_ar_id]["_album_ids"].add("al-daily")
            latest_rec_dt = max((r.created_at for r in daily_recs if r.created_at), default=datetime.utcnow())
            albums["al-daily"] = {
                "id": "al-daily",
                "name": f"今日每日推荐 ({daily_date})" if daily_date else "今日每日推荐",
                "artist": "Easy Music 每日推荐",
                "artistId": daily_ar_id,
                "coverArt": "pl-daily",
                "songCount": len(daily_rec_songs),
                "duration": sum(s.get("duration", 0) for s in daily_rec_songs),
                "created": _iso_utc(latest_rec_dt),
                "year": datetime.now().year,
                "_created_dt": latest_rec_dt,
                "_starred": False,
                "_tracks": [],
                "_song_dicts": daily_rec_songs,
            }

    for ar in artists.values():
        ar["albumCount"] = len(ar["_album_ids"])

    return artists, albums, all_songs


def _album_public(al: dict[str, Any], include_songs: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": al["id"],
        "name": al["name"],
        "artist": al["artist"],
        "artistId": al["artistId"],
        "coverArt": al["coverArt"],
        "songCount": al["songCount"],
        "duration": al["duration"],
        "created": al["created"],
    }
    if al.get("year"):
        out["year"] = al["year"]
    if include_songs:
        if al["_tracks"]:
            ordered = sorted(
                al["_tracks"],
                key=lambda x: (_safe_int(x.disc_number, 1), _safe_int(x.track_number, 9999), x.title.lower()),
            )
            out["song"] = [_track_to_subsonic(t) for t in ordered]
        else:
            out["song"] = list(al.get("_song_dicts", []))
    return out


def _artist_public(ar: dict[str, Any], albums: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": ar["id"],
        "name": ar["name"],
        "coverArt": ar["coverArt"],
        "albumCount": ar["albumCount"],
    }
    if albums is not None:
        ar_albums = [_album_public(albums[aid]) for aid in ar["_album_ids"] if aid in albums]
        ar_albums.sort(key=lambda a: (-(a.get("year") or 0), a["name"].lower()))
        out["album"] = ar_albums
    return out


async def _load_daily_recs() -> tuple[str, list[DailyRecommendation], dict[str, LibraryTrack]]:
    today = current_recommend_date()
    async with AsyncSessionLocal() as session:
        rows = list(
            (
                await session.execute(
                    select(DailyRecommendation)
                    .where(
                        DailyRecommendation.batch_date == today,
                        DailyRecommendation.dismissed == False,  # noqa: E712
                    )
                    .order_by(desc(DailyRecommendation.batch_no), DailyRecommendation.position)
                )
            )
            .scalars()
            .all()
        )
    if not rows:
        try:
            await get_daily_recommendations()
            async with AsyncSessionLocal() as session:
                rows = list(
                    (
                        await session.execute(
                            select(DailyRecommendation)
                            .where(
                                DailyRecommendation.batch_date == today,
                                DailyRecommendation.dismissed == False,  # noqa: E712
                            )
                            .order_by(desc(DailyRecommendation.batch_no), DailyRecommendation.position)
                        )
                    )
                    .scalars()
                    .all()
                )
        except Exception:
            rows = []

    if rows:
        latest_batch = max(r.batch_no for r in rows)
        rows = [r for r in rows if r.batch_no == latest_batch]

    # Map norm_key -> local LibraryTrack if already downloaded
    local_map: dict[str, LibraryTrack] = {}
    if rows:
        nks = [r.norm_key for r in rows if r.norm_key]
        if nks:
            async with AsyncSessionLocal() as session:
                lrows = (
                    await session.execute(
                        select(LibraryTrack).where(
                            LibraryTrack.norm_key.in_(nks),
                            LibraryTrack.is_offline == False,  # noqa: E712
                        )
                    )
                ).scalars().all()
            for lt in lrows:
                if lt.norm_key:
                    local_map[lt.norm_key] = lt

    return today, rows, local_map


# -------------------- Lyrics Parsing --------------------
def _read_local_lyric_text(tr: LibraryTrack) -> str:
    file_path = Path(settings.music_dir) / tr.rel_path
    lrc_path = file_path.with_suffix(".lrc")
    if lrc_path.exists():
        return lrc_path.read_text(encoding="utf-8", errors="ignore")
    try:
        audio = MutagenFile(file_path)
        if audio and audio.tags:
            for k, v in audio.tags.items():
                kl = str(k).lower()
                if kl.startswith("uslt") or kl in ("lyrics", "unsyncedlyrics", "©lyr"):
                    if isinstance(v, list):
                        return "\n".join(str(x) for x in v)
                    return str(getattr(v, "text", v))
    except Exception:
        pass
    return ""


async def _fetch_online_lyric_text(r: DailyRecommendation) -> str:
    lrc = ""
    p = registry.get(r.source)
    if p and registry.is_enabled(r.source):
        try:
            lrc = await p.get_lyric(r.song_id)
        except Exception:
            lrc = ""
    if not lrc and r.title:
        for pname in registry.priority_order:
            if pname == r.source or not registry.is_enabled(pname):
                continue
            alt_p = registry.get(pname)
            if not alt_p:
                continue
            try:
                found, _ = await alt_p.search_songs(f"{r.title} {r.artist}".strip(), page=1, page_size=5)
                dec = evaluate_candidates(r.title, r.artist, r.album, r.duration_ms, "", found, requested_quality="auto")
                if dec.status == "auto_ready" and dec.selected:
                    lrc = await alt_p.get_lyric(dec.selected.track.song_id)
                    if lrc:
                        break
            except Exception:
                continue
    if not lrc and r.title:
        lrc = await fetch_lrclib_lyric(r.title, r.artist, album=r.album, duration_ms=r.duration_ms)
    return lrc


def _parse_lrc_lines(lrc_text: str) -> tuple[bool, list[dict[str, Any]]]:
    synced_lines: list[dict[str, Any]] = []
    plain_lines: list[dict[str, Any]] = []

    for raw in (lrc_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        matches = list(_LRC_TIME_RE.finditer(line))
        if matches:
            text = _LRC_TIME_RE.sub("", line).strip()
            for m in matches:
                mins = int(m.group(1))
                secs = int(m.group(2))
                frac = m.group(3) or "0"
                ms = int(frac.ljust(3, "0")[:3])
                start_ms = (mins * 60 + secs) * 1000 + ms
                synced_lines.append({"start": start_ms, "value": text})
        elif not (line.startswith("[") and line.endswith("]")):
            plain_lines.append({"value": line})

    if synced_lines:
        synced_lines.sort(key=lambda x: x["start"])
        return True, synced_lines
    return False, plain_lines


def _strip_lrc_timestamps(lrc_text: str) -> str:
    out = []
    for raw in (lrc_text or "").splitlines():
        line = _LRC_TIME_RE.sub("", raw).strip()
        if line and not (line.startswith("[") and line.endswith("]")):
            out.append(line)
    return "\n".join(out)


# -------------------- Local & Online Audio Streaming --------------------
def _stream_local_file(file_path: Path, request: Request, as_download: bool = False) -> Response:
    """Stream or download local audio with RFC 5987 Unicode Content-Disposition and strict RFC 7233 Range (P1-05)."""
    if not file_path.exists():
        return Response(status_code=404, content="Audio file not found")

    file_size = file_path.stat().st_size
    _, mime = _guess_audio_mime(file_path.suffix)

    range_header = (request.headers.get("range") or "").strip()
    start = 0
    end = max(0, file_size - 1)
    status_code = 200
    headers = {"Accept-Ranges": "bytes", "Content-Type": mime}
    if as_download:
        ascii_fallback = (
            file_path.name.encode("ascii", "ignore").decode("ascii").replace('"', "").replace("\\", "").strip()
            or f"audio{file_path.suffix}"
        )
        utf8_name = quote(file_path.name, safe="")
        headers["Content-Disposition"] = f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{utf8_name}"

    if range_header and range_header.lower().startswith("bytes="):
        if file_size <= 0:
            return Response(status_code=416, headers={"Content-Range": "bytes */0"})
        spec = range_header[6:].split(",", 1)[0].strip()
        if "-" not in spec:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
        start_s, end_s = spec.split("-", 1)
        start_s, end_s = start_s.strip(), end_s.strip()
        try:
            if start_s == "":
                # Suffix byte range: bytes=-N -> last N bytes
                suffix_len = int(end_s)
                if suffix_len <= 0:
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
                start = max(0, file_size - suffix_len)
                end = file_size - 1
            elif end_s == "":
                start = int(start_s)
                end = file_size - 1
            else:
                start = int(start_s)
                end = int(end_s)
        except ValueError:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})

        if start < 0 or start >= file_size or end < start:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
        end = min(end, file_size - 1)
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    content_length = (end - start + 1) if file_size > 0 else 0
    headers["Content-Length"] = str(content_length)

    def _file_iter():
        if content_length <= 0:
            return
        with open(file_path, "rb") as f:
            f.seek(start)
            remaining = content_length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(_file_iter(), status_code=status_code, headers=headers)


async def _stream_recommendation(rec_id: int, request: Request) -> Response:
    async with AsyncSessionLocal() as session:
        rec = await session.get(DailyRecommendation, rec_id)
        if not rec:
            return Response(status_code=404, content="Recommendation not found")
        if rec.norm_key:
            lt = (
                await session.execute(
                    select(LibraryTrack).where(
                        LibraryTrack.norm_key == rec.norm_key,
                        LibraryTrack.is_offline == False,  # noqa: E712
                    )
                )
            ).scalars().first()
            if lt:
                fp = Path(settings.music_dir) / lt.rel_path
                if fp.exists():
                    return _stream_local_file(fp, request)

    stream_res, client, upstream = await open_cross_source_upstream(
        source=rec.source,
        song_id=rec.song_id,
        title=rec.title,
        artist=rec.artist,
        album=rec.album,
        duration_ms=rec.duration_ms,
        quality="320k",
        range_header=request.headers.get("range"),
        timeout=httpx.Timeout(15.0, read=60.0),
    )
    if not stream_res or not stream_res.url or upstream is None or client is None:
        return Response(status_code=404, content="Playable stream not available")

    _, fallback_mime = _guess_audio_mime(stream_res.audio_format)
    resp_headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": upstream.headers.get("content-type") or fallback_mime,
    }
    for h in ("content-length", "content-range"):
        if h in upstream.headers:
            resp_headers[h.title()] = upstream.headers[h]

    async def _aiter():
        try:
            async for chunk in upstream.aiter_bytes(65536):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(_aiter(), status_code=upstream.status_code, headers=resp_headers)


# -------------------- Cover Art Resolution --------------------
def _read_local_cover_bytes(tr: LibraryTrack) -> Optional[tuple[bytes, str]]:
    file_path = Path(settings.music_dir) / tr.rel_path
    if not file_path.exists():
        return None
    try:
        audio = MutagenFile(file_path)
        if audio:
            if hasattr(audio, "pictures") and audio.pictures:
                pic = audio.pictures[0]
                return pic.data, (pic.mime or "image/jpeg")
            if audio.tags:
                for k, v in audio.tags.items():
                    if str(k).startswith("APIC"):
                        return v.data, (v.mime or "image/jpeg")
                    if str(k) == "covr" and v:
                        return bytes(v[0]), "image/jpeg"
    except Exception:
        pass
    for fname in ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "folder.png"):
        p = file_path.parent / fname
        if p.exists():
            mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
            return p.read_bytes(), mime
    return None


async def _proxy_remote_cover(url: str) -> Optional[tuple[bytes, str]]:
    if not url:
        return None
    now = time.monotonic()
    cached = _cover_cache.get(url)
    if cached and (now - cached[0]) < _COVER_CACHE_TTL:
        return cached[1], cached[2]
    try:
        client = await create_http_client(overseas=False, url_hint=url, timeout=httpx.Timeout(10.0))
        async with client:
            resp = await client.get(url)
            if resp.status_code == 200 and resp.content:
                mime = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                if len(_cover_cache) >= _COVER_CACHE_MAX:
                    oldest = min(_cover_cache.items(), key=lambda kv: kv[1][0])[0]
                    _cover_cache.pop(oldest, None)
                _cover_cache[url] = (now, resp.content, mime)
                return resp.content, mime
    except Exception:
        pass
    return None


async def _handle_cover_art(art_id: str) -> Response:
    if not art_id:
        return Response(status_code=404)

    cache_headers = {"Cache-Control": "public, max-age=3600"}

    if art_id.startswith("tr-"):
        tid = _safe_int(art_id[3:], -1)
        async with AsyncSessionLocal() as session:
            tr = await session.get(LibraryTrack, tid)
        if tr:
            pic = _read_local_cover_bytes(tr)
            if pic:
                return Response(content=pic[0], media_type=pic[1], headers=cache_headers)
        return Response(status_code=404)

    if art_id.startswith("rec-"):
        rid = _safe_int(art_id[4:], -1)
        async with AsyncSessionLocal() as session:
            rec = await session.get(DailyRecommendation, rid)
        if rec and rec.cover_url:
            pic = await _proxy_remote_cover(rec.cover_url)
            if pic:
                return Response(content=pic[0], media_type=pic[1], headers=cache_headers)
        return Response(status_code=404)

    if art_id.startswith("pl-"):
        if art_id == "pl-daily":
            _, recs, local_map = await _load_daily_recs()
            for r in recs:
                lt = local_map.get(r.norm_key)
                if lt:
                    pic = _read_local_cover_bytes(lt)
                    if pic:
                        return Response(content=pic[0], media_type=pic[1], headers=cache_headers)
                if r.cover_url:
                    pic = await _proxy_remote_cover(r.cover_url)
                    if pic:
                        return Response(content=pic[0], media_type=pic[1], headers=cache_headers)
        else:
            tracks = await _load_online_library_tracks()
            pool = [t for t in tracks if t.is_favorite] if art_id == "pl-favorites" else tracks[:50]
            for tr in pool:
                pic = _read_local_cover_bytes(tr)
                if pic:
                    return Response(content=pic[0], media_type=pic[1], headers=cache_headers)
        return Response(status_code=404)

    if art_id == "al-daily":
        return await _handle_cover_art("pl-daily")

    if art_id.startswith("al-") or art_id.startswith("ar-"):
        tracks = await _load_online_library_tracks()
        today, daily_recs, daily_local_map = await _load_daily_recs()
        artists, albums, _ = _build_catalog(tracks, daily_recs=daily_recs, daily_local_map=daily_local_map, daily_date=today)
        entry = albums.get(art_id) if art_id.startswith("al-") else artists.get(art_id)
        if entry:
            for tr in entry.get("_tracks", []):
                pic = _read_local_cover_bytes(tr)
                if pic:
                    return Response(content=pic[0], media_type=pic[1], headers=cache_headers)
            fallback_art = entry.get("coverArt", "")
            if fallback_art and fallback_art != art_id and (fallback_art.startswith("rec-") or fallback_art.startswith("pl-")):
                return await _handle_cover_art(fallback_art)
        return Response(status_code=404)

    return Response(status_code=404)


# -------------------- Unified OpenSubsonic Dispatcher --------------------
@router.api_route("/rest/{endpoint}", methods=["GET", "POST"])
async def subsonic_dispatch(endpoint: str, request: Request):
    op = endpoint[:-5] if endpoint.endswith(".view") else endpoint
    params = await _parse_params(request)
    fmt = _p_one(params, "f", "xml")
    callback = _p_one(params, "callback", "")

    username, auth_err = await _authenticate(params)
    if auth_err:
        return _subsonic_error(auth_err[0], auth_err[1], fmt=fmt, callback=callback)

    # ---------- System & Capabilities ----------
    if op == "ping":
        return _subsonic_response({}, fmt=fmt, callback=callback)

    if op == "getLicense":
        return _subsonic_response(
            {
                "license": {
                    "valid": True,
                    "email": f"{username}@easymusic.local",
                    "licenseExpires": "2099-12-31T23:59:59Z",
                }
            },
            fmt=fmt,
            callback=callback,
        )

    if op == "getOpenSubsonicExtensions":
        return _subsonic_response(
            {
                "openSubsonicExtensions": [
                    {"name": "formPost", "versions": [1]},
                    {"name": "songLyrics", "versions": [1]},
                ]
            },
            fmt=fmt,
            callback=callback,
        )

    if op == "getUser":
        req_user = _p_one(params, "username", username or "easymusic")
        return _subsonic_response(
            {
                "user": {
                    "username": req_user,
                    "email": f"{req_user}@easymusic.local",
                    "scrobblingEnabled": True,
                    "adminRole": True,
                    "settingsRole": True,
                    "downloadRole": True,
                    "uploadRole": False,
                    "playlistRole": True,
                    "coverArtRole": True,
                    "commentRole": False,
                    "podcastRole": False,
                    "streamRole": True,
                    "jukeboxRole": False,
                    "shareRole": False,
                    "folder": [1],
                }
            },
            fmt=fmt,
            callback=callback,
        )

    if op == "getMusicFolders":
        return _subsonic_response(
            {"musicFolders": {"musicFolder": [{"id": 1, "name": "Easy Music 曲库"}]}},
            fmt=fmt,
            callback=callback,
        )

    if op == "getScanStatus":
        tracks = await _load_online_library_tracks()
        return _subsonic_response(
            {"scanStatus": {"scanning": False, "count": len(tracks)}},
            fmt=fmt,
            callback=callback,
        )

    if op == "startScan":
        asyncio.create_task(scan_music_library())
        tracks = await _load_online_library_tracks()
        return _subsonic_response(
            {"scanStatus": {"scanning": True, "count": len(tracks)}},
            fmt=fmt,
            callback=callback,
        )

    if op == "getGenres":
        return _subsonic_response({"genres": {"genre": []}}, fmt=fmt, callback=callback)

    if op == "getSongsByGenre":
        return _subsonic_response({"songsByGenre": {"song": []}}, fmt=fmt, callback=callback)

    if op in ("scrobble", "savePlayQueue", "getPlayQueue", "getBookmarks", "createBookmark", "deleteBookmark"):
        if op == "getBookmarks":
            return _subsonic_response({"bookmarks": {}}, fmt=fmt, callback=callback)
        return _subsonic_response({}, fmt=fmt, callback=callback)

    # ---------- Media Binary Endpoints (stream / download / getCoverArt) ----------
    if op in ("stream", "download"):
        item_id = _p_one(params, "id")
        if not item_id:
            return _subsonic_error(10, "Required parameter is missing: id", fmt=fmt, callback=callback)
        if item_id.startswith("tr-"):
            tid = _safe_int(item_id[3:], -1)
            async with AsyncSessionLocal() as session:
                tr = await session.get(LibraryTrack, tid)
            if not tr:
                return _subsonic_error(70, "Song not found", fmt=fmt, callback=callback)
            return _stream_local_file(Path(settings.music_dir) / tr.rel_path, request, as_download=(op == "download"))
        if item_id.startswith("rec-"):
            rid = _safe_int(item_id[4:], -1)
            return await _stream_recommendation(rid, request)
        return _subsonic_error(70, "Unsupported media id", fmt=fmt, callback=callback)

    if op == "getCoverArt":
        art_id = _p_one(params, "id")
        return await _handle_cover_art(art_id)

    # ---------- Lyrics ----------
    if op == "getLyricsBySongId":
        item_id = _p_one(params, "id")
        if not item_id:
            return _subsonic_error(10, "Required parameter is missing: id", fmt=fmt, callback=callback)
        title = ""
        artist = ""
        lrc_text = ""
        if item_id.startswith("tr-"):
            tid = _safe_int(item_id[3:], -1)
            async with AsyncSessionLocal() as session:
                tr = await session.get(LibraryTrack, tid)
            if tr:
                title, artist = tr.title, tr.artist
                lrc_text = _read_local_lyric_text(tr)
        elif item_id.startswith("rec-"):
            rid = _safe_int(item_id[4:], -1)
            async with AsyncSessionLocal() as session:
                rec = await session.get(DailyRecommendation, rid)
            if rec:
                title, artist = rec.title, rec.artist
                lrc_text = await _fetch_online_lyric_text(rec)

        synced, lines = _parse_lrc_lines(lrc_text)
        structured = []
        if lines:
            structured.append(
                {
                    "displayArtist": artist,
                    "displayTitle": title,
                    "lang": "und",
                    "synced": synced,
                    "line": lines,
                }
            )
        return _subsonic_response({"lyricsList": {"structuredLyrics": structured}}, fmt=fmt, callback=callback)

    if op == "getLyrics":
        artist_q = _p_one(params, "artist").strip().lower()
        title_q = _p_one(params, "title").strip().lower()
        lrc_text = ""
        if title_q:
            tracks = await _load_online_library_tracks()
            for tr in tracks:
                if tr.title.lower() == title_q and (not artist_q or artist_q in tr.artist.lower()):
                    lrc_text = _read_local_lyric_text(tr)
                    break
        return _subsonic_response(
            {
                "lyrics": {
                    "artist": _p_one(params, "artist"),
                    "title": _p_one(params, "title"),
                    "value": _strip_lrc_timestamps(lrc_text),
                }
            },
            fmt=fmt,
            callback=callback,
        )

    # ---------- Star / Unstar (Local favorite + Auto-download Daily Recommend on star, P1-06, D) ----------
    if op in ("star", "unstar"):
        ids = _p_all(params, "id") + _p_all(params, "albumId") + _p_all(params, "artistId")
        is_star = op == "star"
        from app.services.downloader import get_favorite_lock

        enqueue_items: list[tuple[str, DownloadCreateRequest]] = []
        unstar_rec_keys: list[str] = []
        async with AsyncSessionLocal() as session:
            pending_favs = await _load_pending_fav_keys(session)
            pending_changed = False
            for item_id in ids:
                if item_id.startswith("tr-"):
                    tid = _safe_int(item_id[3:], -1)
                    tr = await session.get(LibraryTrack, tid)
                    if tr:
                        tr.is_favorite = is_star
                elif item_id.startswith("rec-"):
                    rid = _safe_int(item_id[4:], -1)
                    rec = await session.get(DailyRecommendation, rid)
                    if not rec:
                        continue
                    local_match = await _find_local_track_for_rec(session, rec)
                    if local_match:
                        # Already in local library: toggle favorite ONLY, never trigger duplicate download!
                        local_match.is_favorite = is_star
                        if rec.norm_key and rec.norm_key in pending_favs:
                            pending_favs.discard(rec.norm_key)
                            pending_changed = True
                    elif is_star:
                        enqueue_items.append(
                            (
                                rec.norm_key or "",
                                DownloadCreateRequest(
                                    source=rec.source,
                                    song_id=rec.song_id,
                                    title=rec.title,
                                    artist=rec.artist,
                                    album=rec.album,
                                    album_id=rec.album_id,
                                    cover_url=rec.cover_url,
                                    duration_ms=rec.duration_ms,
                                    extra={"origin_source": rec.source, "origin_song_id": rec.song_id, "auto_favorite": True},
                                ),
                            )
                        )
                    else:
                        if rec.norm_key:
                            unstar_rec_keys.append(rec.norm_key)
            if pending_changed:
                await _save_pending_fav_keys(session, pending_favs)
            await session.commit()

        # Serialized unstar on recommendations so mid-download unstar never races with completion
        for nk in unstar_rec_keys:
            async with get_favorite_lock(nk):
                async with AsyncSessionLocal() as session:
                    existing_lt = (
                        await session.execute(
                            select(LibraryTrack).where(
                                LibraryTrack.norm_key == nk,
                                LibraryTrack.is_offline == False,  # noqa: E712
                            )
                        )
                    ).scalars().first()
                    if existing_lt:
                        existing_lt.is_favorite = False
                    pending_favs = await _load_pending_fav_keys(session)
                    if nk in pending_favs:
                        pending_favs.discard(nk)
                        await _save_pending_fav_keys(session, pending_favs)
                    await session.commit()

        # Enqueue first; then under per-track favorite lock re-check whether download ALREADY completed! (P1)
        enqueue_err: Optional[str] = None
        for nk, req in enqueue_items:
            try:
                await download_manager.enqueue(req)
            except Exception as exc:
                enqueue_err = f"Failed to enqueue download: {exc}"
                break

            if nk:
                async with get_favorite_lock(nk):
                    async with AsyncSessionLocal() as session:
                        existing_lt = (
                            await session.execute(
                                select(LibraryTrack).where(
                                    LibraryTrack.norm_key == nk,
                                    LibraryTrack.is_offline == False,  # noqa: E712
                                )
                            )
                        ).scalars().first()
                        pending_favs = await _load_pending_fav_keys(session)
                        if existing_lt:
                            existing_lt.is_favorite = True
                            if nk in pending_favs:
                                pending_favs.discard(nk)
                                await _save_pending_fav_keys(session, pending_favs)
                        else:
                            pending_favs.add(nk)
                            await _save_pending_fav_keys(session, pending_favs)
                        await session.commit()

        if enqueue_err:
            return _subsonic_error(0, enqueue_err, fmt=fmt, callback=callback)
        return _subsonic_response({}, fmt=fmt, callback=callback)

    # ---------- Playlists (Daily Recommend + Favorites + Recently Added) ----------
    if op == "getPlaylists":
        today, recs, local_map = await _load_daily_recs()
        tracks = await _load_online_library_tracks()
        favs = [t for t in tracks if t.is_favorite]
        recent = tracks[:50]

        playlists = []
        now_iso = _iso_utc(datetime.now(timezone.utc))
        if recs:
            playlists.append(
                {
                    "id": "pl-daily",
                    "name": f"今日每日推荐 ({today})",
                    "comment": "Easy Music 每日推荐 · 自动跨源无损/高清直出 · 点红心可自动触发 NAS 下载",
                    "owner": username or "easymusic",
                    "public": True,
                    "songCount": len(recs),
                    "duration": sum(max(0, int((r.duration_ms or 0) // 1000)) for r in recs),
                    "created": _iso_utc(recs[0].created_at),
                    "changed": now_iso,
                    "coverArt": "pl-daily",
                }
            )
        playlists.append(
            {
                "id": "pl-favorites",
                "name": "我喜欢的音乐",
                "comment": "Easy Music 本地收藏曲目",
                "owner": username or "easymusic",
                "public": True,
                "songCount": len(favs),
                "duration": sum(max(0, int((t.duration_ms or 0) // 1000)) for t in favs),
                "created": _iso_utc(favs[0].created_at if favs else None),
                "changed": now_iso,
                "coverArt": "pl-favorites",
            }
        )
        playlists.append(
            {
                "id": "pl-recent",
                "name": "最近入库 (50首)",
                "comment": "最近下载并收录到 Easy Music 的曲目",
                "owner": username or "easymusic",
                "public": True,
                "songCount": len(recent),
                "duration": sum(max(0, int((t.duration_ms or 0) // 1000)) for t in recent),
                "created": _iso_utc(recent[0].created_at if recent else None),
                "changed": now_iso,
                "coverArt": "pl-recent",
            }
        )
        return _subsonic_response({"playlists": {"playlist": playlists}}, fmt=fmt, callback=callback)

    if op == "getPlaylist":
        pid = _p_one(params, "id")
        if pid == "pl-daily":
            today, recs, local_map = await _load_daily_recs()
            async with AsyncSessionLocal() as session:
                pending_favs = await _load_pending_fav_keys(session)
            entries = [
                _rec_to_subsonic(r, local_map.get(r.norm_key), today=today, pending_fav_keys=pending_favs)
                for r in recs
            ]
            return _subsonic_response(
                {
                    "playlist": {
                        "id": "pl-daily",
                        "name": f"今日每日推荐 ({today})",
                        "comment": "Easy Music 每日推荐 · 自动跨源直出 · 点红心可自动触发 NAS 下载",
                        "owner": username or "easymusic",
                        "public": True,
                        "songCount": len(entries),
                        "duration": sum(e.get("duration", 0) for e in entries),
                        "created": _iso_utc(recs[0].created_at if recs else None),
                        "changed": _iso_utc(recs[0].created_at if recs else None),
                        "coverArt": "pl-daily",
                        "entry": entries,
                    }
                },
                fmt=fmt,
                callback=callback,
            )

        tracks = await _load_online_library_tracks()
        if pid == "pl-favorites":
            pool = [t for t in tracks if t.is_favorite]
            name = "我喜欢的音乐"
        elif pid == "pl-recent":
            pool = tracks[:50]
            name = "最近入库 (50首)"
        else:
            return _subsonic_error(70, "Playlist not found", fmt=fmt, callback=callback)

        entries = [_track_to_subsonic(t) for t in pool]
        return _subsonic_response(
            {
                "playlist": {
                    "id": pid,
                    "name": name,
                    "owner": username or "easymusic",
                    "public": True,
                    "songCount": len(entries),
                    "duration": sum(e.get("duration", 0) for e in entries),
                    "created": _iso_utc(pool[0].created_at if pool else None),
                    "changed": _iso_utc(pool[0].updated_at if pool else None),
                    "coverArt": pid,
                    "entry": entries,
                }
            },
            fmt=fmt,
            callback=callback,
        )

    # ---------- Single Song ----------
    if op == "getSong":
        item_id = _p_one(params, "id")
        if item_id.startswith("tr-"):
            tid = _safe_int(item_id[3:], -1)
            async with AsyncSessionLocal() as session:
                tr = await session.get(LibraryTrack, tid)
            if not tr:
                return _subsonic_error(70, "Song not found", fmt=fmt, callback=callback)
            return _subsonic_response({"song": _track_to_subsonic(tr)}, fmt=fmt, callback=callback)
        if item_id.startswith("rec-"):
            rid = _safe_int(item_id[4:], -1)
            async with AsyncSessionLocal() as session:
                rec = await session.get(DailyRecommendation, rid)
                local_match = await _find_local_track_for_rec(session, rec) if rec else None
                pending_favs = await _load_pending_fav_keys(session)
            if not rec:
                return _subsonic_error(70, "Song not found", fmt=fmt, callback=callback)
            return _subsonic_response(
                {
                    "song": _rec_to_subsonic(
                        rec,
                        local_match=local_match,
                        today=rec.batch_date or current_recommend_date(),
                        pending_fav_keys=pending_favs,
                    )
                },
                fmt=fmt,
                callback=callback,
            )
        return _subsonic_error(70, "Song not found", fmt=fmt, callback=callback)

    # ---------- Catalog Browsing (ID3 & Directory compatible) ----------
    tracks = await _load_online_library_tracks()
    today, daily_recs, daily_local_map = await _load_daily_recs()
    async with AsyncSessionLocal() as session:
        pending_favs = await _load_pending_fav_keys(session)
    artists, albums, all_songs = _build_catalog(
        tracks,
        daily_recs=daily_recs,
        daily_local_map=daily_local_map,
        daily_date=today,
        pending_fav_keys=pending_favs,
    )

    if op in ("getArtists", "getIndexes"):
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for ar in sorted(artists.values(), key=lambda x: x["name"].lower()):
            groups[_index_letter(ar["name"])].append(_artist_public(ar))
        index_list = [{"name": k, "artist": groups[k]} for k in sorted(groups.keys())]
        if op == "getArtists":
            return _subsonic_response(
                {"artists": {"ignoredArticles": "The El La Los Las Le Les", "index": index_list}},
                fmt=fmt,
                callback=callback,
            )
        return _subsonic_response(
            {
                "indexes": {
                    "lastModified": int(time.time() * 1000),
                    "ignoredArticles": "The El La Los Las Le Les",
                    "index": index_list,
                }
            },
            fmt=fmt,
            callback=callback,
        )

    if op == "getArtist":
        ar_id = _p_one(params, "id")
        ar = artists.get(ar_id)
        if not ar:
            return _subsonic_error(70, "Artist not found", fmt=fmt, callback=callback)
        return _subsonic_response({"artist": _artist_public(ar, albums=albums)}, fmt=fmt, callback=callback)

    if op in ("getArtistInfo", "getArtistInfo2"):
        key = "artistInfo2" if op == "getArtistInfo2" else "artistInfo"
        return _subsonic_response({key: {}}, fmt=fmt, callback=callback)

    if op == "getAlbum":
        al_id = _p_one(params, "id")
        al = albums.get(al_id)
        if not al:
            return _subsonic_error(70, "Album not found", fmt=fmt, callback=callback)
        return _subsonic_response({"album": _album_public(al, include_songs=True)}, fmt=fmt, callback=callback)

    if op == "getMusicDirectory":
        dir_id = _p_one(params, "id")
        if dir_id in artists:
            ar = artists[dir_id]
            children = [
                {
                    "id": aid,
                    "parent": dir_id,
                    "isDir": True,
                    "title": albums[aid]["name"],
                    "album": albums[aid]["name"],
                    "artist": ar["name"],
                    "coverArt": albums[aid]["coverArt"],
                    "created": albums[aid]["created"],
                }
                for aid in ar["_album_ids"]
                if aid in albums
            ]
            return _subsonic_response(
                {"directory": {"id": dir_id, "name": ar["name"], "child": children}},
                fmt=fmt,
                callback=callback,
            )
        if dir_id in albums:
            al = albums[dir_id]
            children = [_track_to_subsonic(t) for t in al["_tracks"]] if al["_tracks"] else list(al.get("_song_dicts", []))
            return _subsonic_response(
                {"directory": {"id": dir_id, "parent": al["artistId"], "name": al["name"], "child": children}},
                fmt=fmt,
                callback=callback,
            )
        return _subsonic_error(70, "Directory not found", fmt=fmt, callback=callback)

    if op in ("getAlbumList", "getAlbumList2"):
        list_type = _p_one(params, "type", "newest")
        size = min(500, max(1, _safe_int(_p_one(params, "size"), 20)))
        offset = max(0, _safe_int(_p_one(params, "offset"), 0))

        al_list = list(albums.values())
        if list_type == "starred":
            al_list = [a for a in al_list if a["_starred"]]
        elif list_type == "alphabeticalByName":
            al_list.sort(key=lambda a: a["name"].lower())
        elif list_type == "alphabeticalByArtist":
            al_list.sort(key=lambda a: (a["artist"].lower(), a["name"].lower()))
        elif list_type == "random":
            random.shuffle(al_list)
        elif list_type == "byYear":
            from_y = _safe_int(_p_one(params, "fromYear"), 0)
            to_y = _safe_int(_p_one(params, "toYear"), 9999)
            lo, hi = min(from_y, to_y), max(from_y, to_y)
            al_list = [a for a in al_list if lo <= (a.get("year") or 0) <= hi]
            al_list.sort(key=lambda a: a.get("year") or 0, reverse=(from_y > to_y))
        else:
            # newest / recent / frequent / highest -> newest added
            al_list.sort(key=lambda a: a["_created_dt"], reverse=True)

        sliced = [_album_public(a) for a in al_list[offset : offset + size]]
        wrapper = "albumList2" if op == "getAlbumList2" else "albumList"
        return _subsonic_response({wrapper: {"album": sliced}}, fmt=fmt, callback=callback)

    if op == "getRandomSongs":
        size = min(500, max(1, _safe_int(_p_one(params, "size"), 20)))
        pool = list(tracks)
        random.shuffle(pool)
        return _subsonic_response(
            {"randomSongs": {"song": [_track_to_subsonic(t) for t in pool[:size]]}},
            fmt=fmt,
            callback=callback,
        )

    if op in ("getStarred", "getStarred2"):
        fav_songs = [_track_to_subsonic(t) for t in tracks if t.is_favorite]
        key = "starred2" if op == "getStarred2" else "starred"
        return _subsonic_response(
            {key: {"artist": [], "album": [], "song": fav_songs}},
            fmt=fmt,
            callback=callback,
        )

    if op in ("getTopSongs", "getSimilarSongs", "getSimilarSongs2"):
        count = min(100, max(1, _safe_int(_p_one(params, "count"), 20)))
        artist_name = _p_one(params, "artist").strip().lower()
        seed_id = _p_one(params, "id")
        if not artist_name and seed_id.startswith("tr-"):
            tid = _safe_int(seed_id[3:], -1)
            for t in tracks:
                if t.id == tid:
                    artist_name = (t.artist or "").lower()
                    break
        elif not artist_name and seed_id in artists:
            artist_name = artists[seed_id]["name"].lower()

        matched = [t for t in tracks if artist_name and artist_name in (t.artist or "").lower()]
        if not matched:
            matched = list(tracks)
            random.shuffle(matched)
        songs = [_track_to_subsonic(t) for t in matched[:count]]
        wrapper = "topSongs" if op == "getTopSongs" else ("similarSongs2" if op == "getSimilarSongs2" else "similarSongs")
        return _subsonic_response({wrapper: {"song": songs}}, fmt=fmt, callback=callback)

    if op in ("search2", "search3"):
        # Empty query ("" or '""') is used by Symfonium / Stream Music for full catalog sync!
        raw_q = _p_one(params, "query", "").strip()
        if raw_q in ('""', "''"):
            raw_q = ""
        q = raw_q.lower()

        ar_count = min(500, max(0, _safe_int(_p_one(params, "artistCount"), 20)))
        ar_off = max(0, _safe_int(_p_one(params, "artistOffset"), 0))
        al_count = min(500, max(0, _safe_int(_p_one(params, "albumCount"), 20)))
        al_off = max(0, _safe_int(_p_one(params, "albumOffset"), 0))
        sg_count = min(500, max(0, _safe_int(_p_one(params, "songCount"), 20)))
        sg_off = max(0, _safe_int(_p_one(params, "songOffset"), 0))

        ar_list = sorted(artists.values(), key=lambda x: x["name"].lower())
        al_list = sorted(albums.values(), key=lambda x: (x["artist"].lower(), x["name"].lower()))
        sg_list = all_songs

        if q:
            ar_list = [a for a in ar_list if q in a["name"].lower()]
            al_list = [a for a in al_list if q in a["name"].lower() or q in a["artist"].lower()]
            sg_list = [
                s
                for s in sg_list
                if q in (s.get("title") or "").lower()
                or q in (s.get("artist") or "").lower()
                or q in (s.get("album") or "").lower()
            ]

        res = {
            "artist": [_artist_public(a) for a in ar_list[ar_off : ar_off + ar_count]],
            "album": [_album_public(a) for a in al_list[al_off : al_off + al_count]],
            "song": sg_list[sg_off : sg_off + sg_count],
        }
        wrapper = "searchResult3" if op == "search3" else "searchResult2"
        return _subsonic_response({wrapper: res}, fmt=fmt, callback=callback)

    return _subsonic_error(0, f"Unsupported Subsonic endpoint: {op}", fmt=fmt, callback=callback)
