from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import httpx
from sqlalchemy import select

from app.core.auth import get_setting_value, set_setting_value
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.network import create_http_client
from app.models.db_models import DailyRecommendation, LibraryTrack
from app.providers.registry import registry
from app.services.library import register_downloaded_file
from app.services.lrclib import fetch_lrclib_lyric
from app.services.matcher import evaluate_candidates
from app.services.recommend import current_recommend_date, get_daily_recommendations
from app.services.stream_fallback import resolve_cross_source_stream
from app.services.tagger import build_target_path, sanitize_filename, verify_audio_file, write_audio_tags

DEFAULT_STAGING_SUBDIR = "_DailyRecommend"
DEFAULT_PLAYLIST_NAME = "今日每日推荐"
_SAFE_SUBDIR_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]+$")
_AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".wav", ".ogg", ".opus", ".ape", ".alac"}


def sanitize_staging_subdir(raw: str) -> str:
    cleaned = (raw or "").strip().strip("/\\")
    if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned:
        return DEFAULT_STAGING_SUBDIR
    if not _SAFE_SUBDIR_RE.match(cleaned):
        return DEFAULT_STAGING_SUBDIR
    return cleaned


def mask_token(token: str) -> str:
    t = (token or "").strip()
    if not t:
        return ""
    if len(t) <= 6:
        return "***"
    return f"{t[:3]}***{t[-3:]}"


@dataclass
class PlexSyncConfig:
    enabled: bool = False
    url: str = ""
    token: str = ""
    section_id: str = ""
    playlist_name: str = DEFAULT_PLAYLIST_NAME
    staging_subdir: str = DEFAULT_STAGING_SUBDIR
    quality: str = "320k"  # 320k | auto | flac
    promote_rated: bool = True
    auto_cleanup: bool = True
    auto_sync_daily: bool = True


@dataclass
class PlexSyncState:
    running: bool = False
    stage: str = "idle"
    progress: int = 0
    total: int = 0
    message: str = ""
    last_sync_at: str = ""
    last_batch_date: str = ""
    last_result: dict[str, Any] = field(default_factory=dict)
    error: str = ""


_sync_state = PlexSyncState()
_sync_lock = asyncio.Lock()


async def load_plex_config() -> PlexSyncConfig:
    async with AsyncSessionLocal() as session:
        enabled = (await get_setting_value(session, "plex.enabled", "false")).lower() == "true"
        url = (await get_setting_value(session, "plex.url", "")).strip().rstrip("/")
        token = (await get_setting_value(session, "plex.token", "")).strip()
        section_id = (await get_setting_value(session, "plex.section_id", "")).strip()
        playlist_name = (await get_setting_value(session, "plex.playlist_name", DEFAULT_PLAYLIST_NAME)).strip() or DEFAULT_PLAYLIST_NAME
        staging_subdir = sanitize_staging_subdir(await get_setting_value(session, "plex.staging_subdir", DEFAULT_STAGING_SUBDIR))
        quality = (await get_setting_value(session, "plex.quality", "320k")).strip() or "320k"
        promote_rated = (await get_setting_value(session, "plex.promote_rated", "true")).lower() != "false"
        auto_cleanup = (await get_setting_value(session, "plex.auto_cleanup", "true")).lower() != "false"
        auto_sync_daily = (await get_setting_value(session, "plex.auto_sync_daily", "true")).lower() != "false"

        if not _sync_state.last_sync_at:
            last_json = await get_setting_value(session, "plex.last_sync_json", "")
            if last_json:
                try:
                    saved = json.loads(last_json)
                    _sync_state.last_sync_at = saved.get("last_sync_at", "")
                    _sync_state.last_batch_date = saved.get("last_batch_date", "")
                    _sync_state.last_result = saved.get("last_result", {})
                    _sync_state.message = saved.get("message", "")
                    _sync_state.error = saved.get("error", "")
                except Exception:
                    pass

    return PlexSyncConfig(
        enabled=enabled,
        url=url,
        token=token,
        section_id=section_id,
        playlist_name=playlist_name,
        staging_subdir=staging_subdir,
        quality=quality,
        promote_rated=promote_rated,
        auto_cleanup=auto_cleanup,
        auto_sync_daily=auto_sync_daily,
    )


async def save_plex_config(updates: dict[str, Any]) -> PlexSyncConfig:
    async with AsyncSessionLocal() as session:
        if "enabled" in updates and updates["enabled"] is not None:
            await set_setting_value(session, "plex.enabled", "true" if updates["enabled"] else "false")
        if "url" in updates and updates["url"] is not None:
            await set_setting_value(session, "plex.url", str(updates["url"]).strip().rstrip("/"))
        if "token" in updates and updates["token"] is not None:
            raw_tok = str(updates["token"]).strip()
            if raw_tok and "***" not in raw_tok:
                await set_setting_value(session, "plex.token", raw_tok)
            elif raw_tok == "":
                await set_setting_value(session, "plex.token", "")
        if "section_id" in updates and updates["section_id"] is not None:
            await set_setting_value(session, "plex.section_id", str(updates["section_id"]).strip())
        if "playlist_name" in updates and updates["playlist_name"] is not None:
            pn = str(updates["playlist_name"]).strip() or DEFAULT_PLAYLIST_NAME
            await set_setting_value(session, "plex.playlist_name", pn)
        if "staging_subdir" in updates and updates["staging_subdir"] is not None:
            await set_setting_value(session, "plex.staging_subdir", sanitize_staging_subdir(str(updates["staging_subdir"])))
        if "quality" in updates and updates["quality"] is not None:
            q = str(updates["quality"]).strip().lower()
            if q in ("auto", "flac", "320k", "128k"):
                await set_setting_value(session, "plex.quality", q)
        if "promote_rated" in updates and updates["promote_rated"] is not None:
            await set_setting_value(session, "plex.promote_rated", "true" if updates["promote_rated"] else "false")
        if "auto_cleanup" in updates and updates["auto_cleanup"] is not None:
            await set_setting_value(session, "plex.auto_cleanup", "true" if updates["auto_cleanup"] else "false")
        if "auto_sync_daily" in updates and updates["auto_sync_daily"] is not None:
            await set_setting_value(session, "plex.auto_sync_daily", "true" if updates["auto_sync_daily"] else "false")
    return await load_plex_config()


def get_plex_sync_status() -> dict[str, Any]:
    return asdict(_sync_state)


async def get_plex_staging_subdir_cached() -> str:
    async with AsyncSessionLocal() as session:
        raw = await get_setting_value(session, "plex.staging_subdir", DEFAULT_STAGING_SUBDIR)
    return sanitize_staging_subdir(raw)


# -------------------- Plex HTTP Client Helpers --------------------
def _plex_headers(token: str) -> dict[str, str]:
    return {
        "X-Plex-Token": token,
        "Accept": "application/json",
        "X-Plex-Client-Identifier": "easy-music-plex-sync",
        "X-Plex-Product": "Easy Music",
        "X-Plex-Version": settings.app_version,
    }


async def _plex_get_json(client: httpx.AsyncClient, url: str, token: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    resp = await client.get(url, headers=_plex_headers(token), params=params)
    resp.raise_for_status()
    return resp.json()


async def test_plex_connection(url: str = "", token: str = "") -> dict[str, Any]:
    cfg = await load_plex_config()
    eff_url = (url or cfg.url).strip().rstrip("/")
    eff_token = (token if (token and "***" not in token) else cfg.token).strip()
    if not eff_url or not eff_token:
        return {"ok": False, "error": "请先填写 Plex 服务器地址和 X-Plex-Token", "sections": []}

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0), verify=False) as client:
            root = await _plex_get_json(client, f"{eff_url}/", eff_token)
            mc = root.get("MediaContainer", {})
            server_name = mc.get("friendlyName") or "Plex Media Server"
            machine_id = mc.get("machineIdentifier") or ""
            version = mc.get("version") or ""

            sec_data = await _plex_get_json(client, f"{eff_url}/library/sections", eff_token)
            raw_dirs = sec_data.get("MediaContainer", {}).get("Directory", []) or []
            sections = []
            for d in raw_dirs:
                if d.get("type") == "artist":
                    locs = [loc.get("path", "") for loc in (d.get("Location") or []) if loc.get("path")]
                    sections.append(
                        {
                            "id": str(d.get("key", "")),
                            "title": d.get("title") or f"音乐库 #{d.get('key')}",
                            "locations": locs,
                        }
                    )
        return {
            "ok": True,
            "server_name": server_name,
            "machine_id": machine_id,
            "version": version,
            "sections": sections,
        }
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            return {"ok": False, "error": "X-Plex-Token 鉴权失败 (401)，请检查 Token 是否正确", "sections": []}
        return {"ok": False, "error": f"Plex 返回 HTTP {exc.response.status_code}", "sections": []}
    except Exception as exc:
        return {
            "ok": False,
            "error": f"无法连接 Plex 服务器（容器内请填 NAS 局域网 IP，不要填 127.0.0.1）：{exc}",
            "sections": [],
        }


# -------------------- Staging Track Materialization --------------------
def _non_colliding_path(base_path: Path) -> Path:
    if not base_path.exists():
        return base_path
    stem = base_path.stem
    suffix = base_path.suffix
    for i in range(2, 100):
        cand = base_path.with_name(f"{stem} ({i}){suffix}")
        if not cand.exists():
            return cand
    return base_path.with_name(f"{stem}_{int(datetime.utcnow().timestamp())}{suffix}")


async def _fetch_lyric_for_rec(rec: DailyRecommendation, resolved_source: str, resolved_song_id: str) -> str:
    lrc = ""
    for src, sid in ((resolved_source, resolved_song_id), (rec.source, rec.song_id)):
        if not src or not sid:
            continue
        p = registry.get(src)
        if p and registry.is_enabled(src):
            try:
                lrc = await p.get_lyric(sid)
                if lrc:
                    return lrc
            except Exception:
                pass
    if rec.title:
        for pname in registry.priority_order:
            if pname in (resolved_source, rec.source) or not registry.is_enabled(pname):
                continue
            alt_p = registry.get(pname)
            if not alt_p:
                continue
            try:
                found, _ = await alt_p.search_songs(f"{rec.title} {rec.artist}".strip(), page=1, page_size=5)
                dec = evaluate_candidates(rec.title, rec.artist, rec.album, rec.duration_ms, "", found, requested_quality="auto")
                if dec.status == "auto_ready" and dec.selected:
                    lrc = await alt_p.get_lyric(dec.selected.track.song_id)
                    if lrc:
                        return lrc
            except Exception:
                continue
        try:
            lrc = await fetch_lrclib_lyric(rec.title, rec.artist, album=rec.album, duration_ms=rec.duration_ms)
        except Exception:
            lrc = ""
    return lrc


async def _fetch_cover_bytes(cover_url: str) -> Optional[bytes]:
    if not cover_url:
        return None
    try:
        client = await create_http_client(overseas=False, url_hint=cover_url, timeout=httpx.Timeout(10.0))
        async with client:
            resp = await client.get(cover_url)
            if resp.status_code == 200 and resp.content:
                return resp.content
    except Exception:
        pass
    return None


async def _materialize_rec_track(
    rec: DailyRecommendation,
    pos_1based: int,
    batch_dir: Path,
    quality: str,
    local_match: Optional[LibraryTrack],
) -> tuple[Optional[Path], str]:
    """
    Ensure a daily recommendation track exists inside `batch_dir`.
    Returns (file_path, status) where status is 'reused' | 'linked_local' | 'downloaded' | 'failed'.
    """
    safe_artist = sanitize_filename(rec.artist.split("&")[0].split("/")[0].strip() if rec.artist else "群星", "群星")
    safe_title = sanitize_filename(rec.title, f"Track_{pos_1based}")
    stem_prefix = f"{pos_1based:02d} - {safe_artist} - {safe_title}"

    # Check if already materialized in today's batch dir
    for ext in _AUDIO_EXTS:
        existing = batch_dir / f"{stem_prefix}{ext}"
        if existing.exists() and existing.stat().st_size > 16384:
            return existing, "reused"

    # If already in local library, hard-link (or copy) into staging dir so standalone Plex libraries see all 25 tracks
    if local_match:
        src_fp = Path(settings.music_dir) / local_match.rel_path
        if src_fp.exists():
            dst_fp = batch_dir / f"{stem_prefix}{src_fp.suffix.lower()}"
            try:
                os.link(src_fp, dst_fp)
            except OSError:
                shutil.copy2(src_fp, dst_fp)
            src_lrc = src_fp.with_suffix(".lrc")
            if src_lrc.exists():
                dst_lrc = dst_fp.with_suffix(".lrc")
                if not dst_lrc.exists():
                    try:
                        os.link(src_lrc, dst_lrc)
                    except OSError:
                        shutil.copy2(src_lrc, dst_lrc)
            return dst_fp, "linked_local"

    # Download cross-source full audio
    stream_res, _ = await resolve_cross_source_stream(
        source=rec.source,
        song_id=rec.song_id,
        title=rec.title,
        artist=rec.artist,
        album=rec.album,
        duration_ms=rec.duration_ms,
        quality=quality,
        use_cache=True,
    )
    if not stream_res or not stream_res.url or stream_res.is_trial:
        return None, "failed"

    ext = (stream_res.audio_format or "mp3").lstrip(".").lower()
    if f".{ext}" not in _AUDIO_EXTS:
        ext = "mp3"
    part_path = batch_dir / f"{stem_prefix}.{ext}.part"

    try:
        is_ov = (stream_res.resolved_source or rec.source) == "ytmusic"
        client = await create_http_client(
            overseas=is_ov,
            url_hint=stream_res.url,
            timeout=httpx.Timeout(20.0, read=120.0),
            headers=dict(stream_res.headers or {}),
        )
        async with client:
            async with client.stream("GET", stream_res.url, headers=dict(stream_res.headers or {})) as resp:
                resp.raise_for_status()
                with open(part_path, "wb") as f:
                    async for chunk in resp.aiter_bytes(65536):
                        f.write(chunk)

        ok_ver, ver_info = await asyncio.to_thread(verify_audio_file, part_path, rec.duration_ms or 0)
        if not ok_ver:
            part_path.unlink(missing_ok=True)
            return None, "failed"

        real_ext = (ver_info.get("format") or ext).lstrip(".").lower()
        final_path = batch_dir / f"{stem_prefix}.{real_ext}"
        part_path.replace(final_path)

        # Fetch cover & lyric and write clean tags so Plexamp displays rich metadata & synced lyrics
        cover_bytes, lrc_text = await asyncio.gather(
            _fetch_cover_bytes(rec.cover_url),
            _fetch_lyric_for_rec(rec, stream_res.resolved_source or rec.source, stream_res.resolved_song_id or rec.song_id),
        )
        await asyncio.to_thread(
            write_audio_tags,
            final_path,
            title=rec.title,
            artist=rec.artist,
            album=rec.album or "今日每日推荐",
            track_number=str(pos_1based),
            cover_bytes=cover_bytes,
            lyric_text=lrc_text,
        )
        if lrc_text:
            final_path.with_suffix(".lrc").write_text(lrc_text, encoding="utf-8")

        return final_path, "downloaded"
    except Exception:
        part_path.unlink(missing_ok=True)
        return None, "failed"


# -------------------- Plex Library Matching, Promotion & Playlist Sync --------------------
async def _fetch_section_tracks(client: httpx.AsyncClient, cfg: PlexSyncConfig) -> list[dict[str, Any]]:
    data = await _plex_get_json(
        client,
        f"{cfg.url}/library/sections/{cfg.section_id}/all",
        cfg.token,
        params={"type": 10},
    )
    return data.get("MediaContainer", {}).get("Metadata", []) or []


def _extract_track_filepaths(meta: dict[str, Any]) -> list[str]:
    out = []
    for media in meta.get("Media") or []:
        for part in media.get("Part") or []:
            fp = part.get("file")
            if fp:
                out.append(str(fp))
    return out


async def _promote_rated_staging_tracks(
    client: httpx.AsyncClient,
    cfg: PlexSyncConfig,
    staging_root: Path,
) -> int:
    """Move any staging track rated >= 6.0 (3+ stars / Plexamp loved=10.0) into permanent main library."""
    promoted = 0
    if not staging_root.exists():
        return 0
    try:
        plex_tracks = await _fetch_section_tracks(client, cfg)
    except Exception:
        return 0

    async with AsyncSessionLocal() as session:
        template = await get_setting_value(session, "download.file_template", "${artist}/${album}/${title}")

    subdir_token = f"/{cfg.staging_subdir}/"
    subdir_token_win = f"\\{cfg.staging_subdir}\\"

    for meta in plex_tracks:
        rating = float(meta.get("userRating") or 0)
        if rating < 6.0:
            continue

        title = str(meta.get("title") or "").strip()
        artist = str(meta.get("originalTitle") or meta.get("grandparentTitle") or "").strip()
        album = str(meta.get("parentTitle") or "").strip()

        for raw_fp in _extract_track_filepaths(meta):
            norm_fp = raw_fp.replace("\\", "/")
            if subdir_token not in norm_fp and subdir_token_win not in raw_fp:
                continue
            rel_after = norm_fp.split(subdir_token, 1)[1].lstrip("/")
            local_file = staging_root / rel_after
            if not local_file.exists():
                continue

            target = build_target_path(
                settings.music_dir,
                title=title or local_file.stem,
                artist=artist or "群星",
                album=album or "单曲",
                ext=local_file.suffix.lstrip("."),
                template=template,
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            final_target = _non_colliding_path(target)
            try:
                shutil.move(str(local_file), str(final_target))
                src_lrc = local_file.with_suffix(".lrc")
                if src_lrc.exists():
                    shutil.move(str(src_lrc), str(final_target.with_suffix(".lrc")))
                await register_downloaded_file(final_target)
                promoted += 1
            except Exception:
                continue

    return promoted


def _cleanup_old_staging_dirs(staging_root: Path, keep_date: str) -> int:
    removed = 0
    if not staging_root.exists():
        return 0
    for child in list(staging_root.iterdir()):
        if child.name == keep_date:
            continue
        try:
            if child.is_dir():
                for p in child.rglob("*"):
                    if p.is_file() and p.suffix.lower() in _AUDIO_EXTS:
                        removed += 1
                shutil.rmtree(child, ignore_errors=True)
            elif child.is_file() and child.suffix.lower() in _AUDIO_EXTS:
                child.unlink(missing_ok=True)
                removed += 1
        except Exception:
            continue
    return removed


async def _update_plex_playlist(
    client: httpx.AsyncClient,
    cfg: PlexSyncConfig,
    machine_id: str,
    rating_keys: list[str],
) -> bool:
    if not rating_keys or not machine_id:
        return False

    # Delete existing playlist with the same name so order & contents match today's batch cleanly
    try:
        pl_data = await _plex_get_json(client, f"{cfg.url}/playlists", cfg.token, params={"playlistType": "audio"})
        existing_pls = pl_data.get("MediaContainer", {}).get("Metadata", []) or []
        for pl in existing_pls:
            if (pl.get("title") or "").strip() == cfg.playlist_name:
                pl_key = pl.get("ratingKey")
                if pl_key:
                    await client.delete(f"{cfg.url}/playlists/{pl_key}", headers=_plex_headers(cfg.token))
    except Exception:
        pass

    uri = f"server://{machine_id}/com.plexapp.plugins.library/library/metadata/{','.join(rating_keys)}"
    resp = await client.post(
        f"{cfg.url}/playlists",
        headers=_plex_headers(cfg.token),
        params={
            "type": "audio",
            "title": cfg.playlist_name,
            "smart": "0",
            "uri": uri,
        },
    )
    resp.raise_for_status()
    return True


async def _persist_last_sync_state() -> None:
    payload = {
        "last_sync_at": _sync_state.last_sync_at,
        "last_batch_date": _sync_state.last_batch_date,
        "last_result": _sync_state.last_result,
        "message": _sync_state.message,
        "error": _sync_state.error,
    }
    try:
        async with AsyncSessionLocal() as session:
            await set_setting_value(session, "plex.last_sync_json", json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass


async def sync_daily_to_plex(trigger: str = "manual", scan_wait_seconds: int = 45) -> dict[str, Any]:
    """Download today's daily recommendations into staging dir, refresh Plex, and update playlist."""
    if _sync_lock.locked():
        raise RuntimeError("Plex 每日推荐同步正在进行中，请稍候")

    async with _sync_lock:
        cfg = await load_plex_config()
        if not cfg.enabled and trigger == "scheduled":
            return {"ok": False, "skipped": True, "message": "Plex 同步未启用"}
        if not cfg.url or not cfg.token or not cfg.section_id:
            err = "请先在设置中填写 Plex 地址、Token 并选择音乐库"
            _sync_state.error = err
            _sync_state.message = err
            return {"ok": False, "error": err}

        _sync_state.running = True
        _sync_state.stage = "connecting"
        _sync_state.progress = 0
        _sync_state.total = 0
        _sync_state.error = ""
        _sync_state.message = "正在连接 Plex 服务器..."

        staging_root = Path(settings.music_dir) / cfg.staging_subdir
        staging_root.mkdir(parents=True, exist_ok=True)

        promoted = 0
        cleaned = 0
        downloaded = 0
        linked_local = 0
        reused = 0
        failed = 0
        matched_in_plex = 0
        playlist_updated = False
        batch_date = current_recommend_date()

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(15.0), verify=False) as client:
                # 1. Verify Plex server & machineIdentifier
                root = await _plex_get_json(client, f"{cfg.url}/", cfg.token)
                machine_id = root.get("MediaContainer", {}).get("machineIdentifier") or ""
                if not machine_id:
                    raise RuntimeError("无法获取 Plex machineIdentifier")

                # 2. Promote rated / loved tracks from previous daily staging batches
                if cfg.promote_rated:
                    _sync_state.stage = "promoting"
                    _sync_state.message = "正在检查 Plexamp 点赞/高评分曲目并保留至主曲库..."
                    promoted = await _promote_rated_staging_tracks(client, cfg, staging_root)

                # 3. Ensure today's daily recommendations exist
                _sync_state.stage = "loading_recommendations"
                _sync_state.message = "正在加载今日每日推荐列表..."
                await get_daily_recommendations()
                batch_date = current_recommend_date()

                async with AsyncSessionLocal() as session:
                    recs = list(
                        (
                            await session.execute(
                                select(DailyRecommendation)
                                .where(
                                    DailyRecommendation.batch_date == batch_date,
                                    DailyRecommendation.dismissed == False,  # noqa: E712
                                )
                                .order_by(DailyRecommendation.batch_no.desc(), DailyRecommendation.position.asc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if recs:
                        latest_b = max(r.batch_no for r in recs)
                        recs = [r for r in recs if r.batch_no == latest_b]
                        recs.sort(key=lambda r: r.position)

                    nks = [r.norm_key for r in recs if r.norm_key]
                    local_map: dict[str, LibraryTrack] = {}
                    if nks:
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

                if not recs:
                    raise RuntimeError("今日暂无每日推荐曲目，请先确认主曲库不为空")

                # 4. Materialize files concurrently into /music/{staging_subdir}/{batch_date}/
                batch_dir = staging_root / batch_date
                batch_dir.mkdir(parents=True, exist_ok=True)
                _sync_state.stage = "downloading"
                _sync_state.total = len(recs)
                _sync_state.progress = 0
                _sync_state.message = f"正在下载今日推荐曲目 (0/{len(recs)})..."

                sem = asyncio.Semaphore(3)
                ordered_files: list[Optional[Path]] = [None] * len(recs)

                async def _worker(idx: int, rec_item: DailyRecommendation) -> None:
                    nonlocal downloaded, linked_local, reused, failed
                    async with sem:
                        fp, st = await _materialize_rec_track(
                            rec_item,
                            idx + 1,
                            batch_dir,
                            cfg.quality,
                            local_map.get(rec_item.norm_key),
                        )
                        ordered_files[idx] = fp
                        if st == "downloaded":
                            downloaded += 1
                        elif st == "linked_local":
                            linked_local += 1
                        elif st == "reused":
                            reused += 1
                        else:
                            failed += 1
                        _sync_state.progress += 1
                        _sync_state.message = f"正在准备今日推荐音频 ({_sync_state.progress}/{len(recs)})..."

                await asyncio.gather(*(_worker(i, r) for i, r in enumerate(recs)))

                # 5. Cleanup old dates before triggering Plex scan so removed files vanish cleanly
                if cfg.auto_cleanup:
                    _sync_state.stage = "cleaning"
                    _sync_state.message = "正在清理往期未收藏的临时推荐文件..."
                    cleaned = _cleanup_old_staging_dirs(staging_root, keep_date=batch_date)

                # 6. Trigger Plex scan and wait for tracks to appear
                ready_files = [fp for fp in ordered_files if fp is not None]
                _sync_state.stage = "scanning_plex"
                _sync_state.message = f"已就绪 {len(ready_files)} 首，正在通知 Plex 扫描音乐库..."
                await client.get(
                    f"{cfg.url}/library/sections/{cfg.section_id}/refresh",
                    headers=_plex_headers(cfg.token),
                )

                expected_suffixes = [f"{batch_date}/{fp.name}".lower() for fp in ready_files]
                expected_names = [fp.name.lower() for fp in ready_files]
                matched_keys: list[str] = []

                poll_interval = 3.0 if scan_wait_seconds >= 6 else 0.2
                deadline = asyncio.get_event_loop().time() + max(1, scan_wait_seconds)
                prev_matched = -1
                stable_rounds = 0

                while True:
                    await asyncio.sleep(poll_interval)
                    plex_tracks = await _fetch_section_tracks(client, cfg)
                    by_suffix: dict[str, str] = {}
                    by_name: dict[str, str] = {}
                    for m in plex_tracks:
                        rk = str(m.get("ratingKey") or "")
                        if not rk:
                            continue
                        for raw_fp in _extract_track_filepaths(m):
                            norm = raw_fp.replace("\\", "/").lower()
                            parts = norm.split("/")
                            if len(parts) >= 2:
                                by_suffix[f"{parts[-2]}/{parts[-1]}"] = rk
                            if parts:
                                by_name[parts[-1]] = rk

                    matched_keys = []
                    for suf, nm in zip(expected_suffixes, expected_names):
                        rk = by_suffix.get(suf) or by_name.get(nm)
                        if rk:
                            matched_keys.append(rk)

                    matched_in_plex = len(matched_keys)
                    _sync_state.message = f"等待 Plex 扫描入库 ({matched_in_plex}/{len(ready_files)})..."

                    if matched_in_plex >= len(ready_files) and len(ready_files) > 0:
                        break
                    if matched_in_plex > 0 and matched_in_plex == prev_matched:
                        stable_rounds += 1
                        if stable_rounds >= 3:
                            break
                    else:
                        stable_rounds = 0
                    prev_matched = matched_in_plex
                    if asyncio.get_event_loop().time() >= deadline:
                        break

                # 7. Rebuild Plex playlist with exact recommendation order
                if matched_keys:
                    _sync_state.stage = "updating_playlist"
                    _sync_state.message = f"正在更新 Plex 歌单「{cfg.playlist_name}」..."
                    playlist_updated = await _update_plex_playlist(client, cfg, machine_id, matched_keys)

                summary_msg = (
                    f"同步完成：歌单「{cfg.playlist_name}」已入列 {matched_in_plex}/{len(recs)} 首"
                    f"（新下载 {downloaded} · 复用 {reused + linked_local}"
                    + (f" · 失败 {failed}" if failed else "")
                    + (f" · 留存主库 {promoted}" if promoted else "")
                    + (f" · 清理旧文件 {cleaned}" if cleaned else "")
                    + "）"
                )
                _sync_state.stage = "completed"
                _sync_state.message = summary_msg
                _sync_state.last_sync_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                _sync_state.last_batch_date = batch_date
                _sync_state.last_result = {
                    "ok": True,
                    "batch_date": batch_date,
                    "total": len(recs),
                    "downloaded": downloaded,
                    "linked_local": linked_local,
                    "reused": reused,
                    "failed": failed,
                    "promoted": promoted,
                    "cleaned": cleaned,
                    "matched_in_plex": matched_in_plex,
                    "playlist_updated": playlist_updated,
                    "playlist_name": cfg.playlist_name,
                }
                await _persist_last_sync_state()
                return _sync_state.last_result

        except Exception as exc:
            _sync_state.stage = "error"
            _sync_state.error = str(exc)
            _sync_state.message = f"同步失败：{exc}"
            _sync_state.last_sync_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            await _persist_last_sync_state()
            return {"ok": False, "error": str(exc)}
        finally:
            _sync_state.running = False
