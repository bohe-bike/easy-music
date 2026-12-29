from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import httpx
from mutagen import File as MutagenFile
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
from app.services.recommend import current_recommend_date, get_daily_recommendations, load_reserves
from app.services.stream_fallback import resolve_cross_source_stream
from app.services.tagger import build_target_path, sanitize_filename, verify_audio_file, write_audio_tags

DEFAULT_STAGING_SUBDIR = "_DailyRecommend"
DEFAULT_PLAYLIST_NAME = "今日每日推荐"
DEFAULT_TRASH_RETENTION_DAYS = 7
MIN_AUTO_PARTIAL_RATIO = 0.8
_KUWO_UNKNOWN_DURATION_SHORT_MS = 35_000
STAGING_MARKER_FILE = ".easy_music_plex_staging.json"
BATCH_MANIFEST_FILE = ".easy_music_batch.json"
TRASH_MANIFEST_FILE = ".easy_music_trash.json"
STAGING_PREP_DIR = ".staging"
STAGING_TRASH_DIR = ".trash"
_SAFE_SUBDIR_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]+$")
_TRASH_DATE_DIR_RE = re.compile(r"^(?:staging-)?(\d{4}-\d{2}-\d{2})$")
_AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".wav", ".ogg", ".opus", ".ape", ".alac"}


def _ensure_managed_staging_root(staging_root: Path) -> None:
    """Verify staging_root is either newly created or explicitly marked as managed by Easy Music (P0-01, P2-09)."""
    if staging_root.exists() and not staging_root.is_dir():
        raise ValueError(f"暂存目录路径「{staging_root.name}」已被同名文件占用，请更换暂存目录或清理该文件")
    marker = staging_root / STAGING_MARKER_FILE
    if staging_root.exists() and not marker.exists():
        # Refuse to take over any non-empty directory that lacks our management marker!
        existing_entries = [p for p in staging_root.iterdir()]
        if existing_entries:
            raise ValueError(
                f"暂存目录「{staging_root.name}」非空且不含 Easy Music 管理标记，已拒绝接管以防误删现有音乐/文件"
            )
    staging_root.mkdir(parents=True, exist_ok=True)
    if not marker.exists():
        marker.write_text(
            json.dumps({"managed_by": "easy_music", "created_at": datetime.utcnow().isoformat()}, ensure_ascii=False),
            encoding="utf-8",
        )


def _load_batch_manifest(batch_dir: Path) -> Optional[dict[str, Any]]:
    mf = batch_dir / BATCH_MANIFEST_FILE
    if not mf.exists():
        return None
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("managed_by") == "easy_music":
            data.setdefault("entries", {})
            return data
    except Exception:
        return None
    return None


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write bytes to a sibling temp file and atomically replace target so hardlinks are never mutated."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_text(target: Path, text: str, encoding: str = "utf-8") -> None:
    _atomic_write_bytes(target, text.encode(encoding))


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """Create an independent copy via temp file + atomic replace (never hardlink sidecars)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        shutil.copy2(src, tmp)
        tmp.replace(dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _rel_posix(base_dir: Path, path: Path) -> str:
    return path.relative_to(base_dir).as_posix()


def _is_under_dir(base_dir: Path, path: Path) -> bool:
    try:
        path.relative_to(base_dir)
        return True
    except ValueError:
        return False


def _iter_batch_audio_files(dir_path: Path) -> list[Path]:
    """Return audio files directly inside dir_path (legacy flat) or 1-level track subdirs."""
    out: list[Path] = []
    if not dir_path.exists() or not dir_path.is_dir():
        return out
    for p in dir_path.iterdir():
        if p.is_file() and p.suffix.lower() in _AUDIO_EXTS:
            out.append(p)
        elif p.is_dir() and not p.name.startswith("."):
            for sub in p.iterdir():
                if sub.is_file() and sub.suffix.lower() in _AUDIO_EXTS:
                    out.append(sub)
    return out


def _save_batch_manifest(batch_dir: Path, batch_date: str, entries: dict[str, Any]) -> None:
    mf = batch_dir / BATCH_MANIFEST_FILE
    payload = {
        "managed_by": "easy_music",
        "batch_date": batch_date,
        "updated_at": datetime.utcnow().isoformat(),
        "entries": entries,
    }
    mf.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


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
    auto_empty_trash: bool = False
    auto_sync_daily: bool = True
    auto_allow_partial: bool = False


@dataclass
class PlexSyncState:
    running: bool = False
    stage: str = "idle"
    run_id: str = ""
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
        # Shared libraries must NOT auto-empty Plex trash by default (P1-04)
        auto_empty_trash = (await get_setting_value(session, "plex.auto_empty_trash", "false")).lower() == "true"
        auto_sync_daily = (await get_setting_value(session, "plex.auto_sync_daily", "true")).lower() != "false"
        auto_allow_partial = (await get_setting_value(session, "plex.auto_allow_partial", "false")).lower() == "true"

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
        auto_empty_trash=auto_empty_trash,
        auto_sync_daily=auto_sync_daily,
        auto_allow_partial=auto_allow_partial,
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
            new_sub = sanitize_staging_subdir(str(updates["staging_subdir"]))
            cand_root = Path(settings.music_dir) / new_sub
            if cand_root.exists() and not cand_root.is_dir():
                raise ValueError(f"暂存目录「{new_sub}」被同名文件占用")
            if cand_root.exists() and not (cand_root / STAGING_MARKER_FILE).exists() and any(cand_root.iterdir()):
                raise ValueError(f"目录「{new_sub}」非空且未由 Easy Music 接管，请选择空目录或专用子目录")
            await set_setting_value(session, "plex.staging_subdir", new_sub)
        if "quality" in updates and updates["quality"] is not None:
            q = str(updates["quality"]).strip().lower()
            if q in ("auto", "flac", "320k", "128k"):
                await set_setting_value(session, "plex.quality", q)
        if "promote_rated" in updates and updates["promote_rated"] is not None:
            await set_setting_value(session, "plex.promote_rated", "true" if updates["promote_rated"] else "false")
        if "auto_cleanup" in updates and updates["auto_cleanup"] is not None:
            await set_setting_value(session, "plex.auto_cleanup", "true" if updates["auto_cleanup"] else "false")
        if "auto_empty_trash" in updates and updates["auto_empty_trash"] is not None:
            await set_setting_value(session, "plex.auto_empty_trash", "true" if updates["auto_empty_trash"] else "false")
        if "auto_sync_daily" in updates and updates["auto_sync_daily"] is not None:
            await set_setting_value(session, "plex.auto_sync_daily", "true" if updates["auto_sync_daily"] else "false")
        if "auto_allow_partial" in updates and updates["auto_allow_partial"] is not None:
            await set_setting_value(session, "plex.auto_allow_partial", "true" if updates["auto_allow_partial"] else "false")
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


async def _validate_reusable_file(
    existing: Path,
    rec: DailyRecommendation,
    prev_entry: Optional[dict[str, Any]],
    local_match: Optional[LibraryTrack],
) -> bool:
    """Strictly validate cached/staged audio before reusing it (P1-07)."""
    try:
        st = existing.stat()
    except OSError:
        return False
    if st.st_size <= 0:
        return False

    # Check recorded identity/source consistency when manifest metadata exists
    if isinstance(prev_entry, dict) and prev_entry:
        prev_nk = str(prev_entry.get("norm_key") or "").strip()
        cur_nk = str(rec.norm_key or "").strip()
        if prev_nk and cur_nk and prev_nk != cur_nk:
            return False
        prev_src = str(prev_entry.get("source") or "").strip()
        prev_sid = str(prev_entry.get("song_id") or "").strip()
        if prev_src and rec.source and prev_src != rec.source:
            return False
        if prev_sid and rec.song_id and prev_sid != rec.song_id:
            return False
        if prev_entry.get("origin") == "linked_local" and local_match is None:
            return False
        prev_size = prev_entry.get("file_size")
        prev_mtime = prev_entry.get("mtime")
        prev_ver = prev_entry.get("verified_duration_ms")
        # Fast-path reuse ONLY if file size, mtime, and prior verification all match exactly
        if (
            prev_size is not None
            and prev_mtime is not None
            and int(prev_size) == st.st_size
            and abs(float(prev_mtime) - st.st_mtime) < 0.001
            and prev_ver is not None
        ):
            return True

    # Otherwise (missing metadata or file modified on disk): re-verify audio format & duration!
    ok_ver, _ = await asyncio.to_thread(verify_audio_file, existing, rec.duration_ms or 0)
    return ok_ver


@dataclass
class _BatchHealth:
    # Shared only by workers of this sync. Never change the user's provider order.
    kw_short_streak: int = 0
    kw_last: bool = False
    reasons: dict[str, int] = field(default_factory=dict)

    def record(self, reason: str) -> None:
        self.reasons[reason] = self.reasons.get(reason, 0) + 1

    def rejected(self, source: str, expected: int, info: dict) -> None:
        actual = info.get("duration_ms")
        is_kw_short = (
            source == "kw"
            and actual
            and actual <= _KUWO_UNKNOWN_DURATION_SHORT_MS
            and (
                (expected > 0 and actual * 2 < expected)
                or (expected <= 0 and bool(info.get("unknown_duration_short")))
            )
        )
        if is_kw_short:
            self.record("酷我疑似提示音")
            self.kw_short_streak += 1
            if self.kw_short_streak >= 3:
                self.kw_last = True
        else:
            self.record("音频校验失败")


async def _materialize_rec_track(
    rec: DailyRecommendation,
    pos_1based: int,
    work_dir: Path,
    quality: str,
    local_match: Optional[LibraryTrack],
    reuse_dir: Optional[Path] = None,
    manifest_entries: Optional[dict[str, Any]] = None,
    health: Optional[_BatchHealth] = None,
) -> tuple[Optional[Path], str]:
    """
    Ensure a daily recommendation track exists inside `work_dir` (or already in `reuse_dir`).
    Writes all new/linked files into `work_dir` (typically `.staging/<date>` protected by `.plexignore`)
    so Plex never scans half-finished batches prematurely.
    Returns (file_path, status) where status is 'reused' | 'linked_local' | 'downloaded' | 'failed'.
    """
    safe_artist = sanitize_filename(rec.artist.split("&")[0].split("/")[0].strip() if rec.artist else "群星", "群星")
    safe_title = sanitize_filename(rec.title, f"Track_{pos_1based}")
    stem_prefix = f"{pos_1based:02d} - {safe_artist} - {safe_title}"

    def _dir_name(stem: str) -> str:
        return stem.rstrip(". ") or f"Track_{pos_1based:02d}"

    # A private file or dir can share today's generated name. Keep it outside our manifest.
    if reuse_dir and reuse_dir.exists():
        published = (_load_batch_manifest(reuse_dir) or {}).get("entries", {})
        base = stem_prefix
        index = 1
        while True:
            dn = _dir_name(stem_prefix)
            flat_conflict = any(
                (reuse_dir / f"{stem_prefix}{ext}").exists() and f"{stem_prefix}{ext}" not in published
                for ext in _AUDIO_EXTS
            )
            dir_file_conflict = (reuse_dir / dn).exists() and (reuse_dir / dn).is_file()
            nested_conflict = any(
                (reuse_dir / dn / f"{stem_prefix}{ext}").exists()
                and f"{dn}/{stem_prefix}{ext}" not in published
                for ext in _AUDIO_EXTS
            )
            if not (flat_conflict or dir_file_conflict or nested_conflict):
                break
            index += 1
            stem_prefix = f"{base} ({index})"

    track_dir_name = _dir_name(stem_prefix)
    track_dir = work_dir / track_dir_name

    # Check if already materialized in work_dir or already-published reuse_dir (nested first, legacy flat fallback)
    search_dirs = [work_dir]
    if reuse_dir is not None and reuse_dir != work_dir and reuse_dir.exists():
        search_dirs.append(reuse_dir)
    for d in search_dirs:
        for ext in _AUDIO_EXTS:
            candidates = (
                (d / track_dir_name / f"{stem_prefix}{ext}", f"{track_dir_name}/{stem_prefix}{ext}", True),
                (d / f"{stem_prefix}{ext}", f"{stem_prefix}{ext}", False),
            )
            for existing, rel_key, is_nested in candidates:
                if existing.exists() and existing.is_file():
                    prev_entry = None
                    if isinstance(manifest_entries, dict):
                        prev_entry = manifest_entries.get(rel_key) or (manifest_entries.get(existing.name) if not is_nested else None)
                    if await _validate_reusable_file(existing, rec, prev_entry, local_match):
                        return existing, "reused"
                    # Corrupted/mismatched file inside private work_dir can be removed safely before re-fetching
                    if d == work_dir:
                        existing.unlink(missing_ok=True)
                        if is_nested and existing.parent.exists():
                            try:
                                if not any(existing.parent.iterdir()):
                                    existing.parent.rmdir()
                            except OSError:
                                pass

    # If already in local library, hard-link (or copy) into per-track subdir so Plex creates a distinct album/cover
    if local_match:
        src_fp = Path(settings.music_dir) / local_match.rel_path
        if src_fp.is_file() and (await asyncio.to_thread(verify_audio_file, src_fp, rec.duration_ms or 0))[0]:
            track_dir.mkdir(parents=True, exist_ok=True)
            dst_fp = track_dir / f"{stem_prefix}{src_fp.suffix.lower()}"
            try:
                os.link(src_fp, dst_fp)
            except OSError:
                shutil.copy2(src_fp, dst_fp)
            src_lrc = src_fp.with_suffix(".lrc")
            if src_lrc.exists():
                dst_lrc = dst_fp.with_suffix(".lrc")
                if not dst_lrc.exists():
                    _atomic_copy_file(src_lrc, dst_lrc)
            src_cover = src_fp.parent / "cover.jpg"
            if src_cover.is_file():
                dst_cover = track_dir / "cover.jpg"
                if not dst_cover.exists():
                    _atomic_copy_file(src_cover, dst_cover)
            return dst_fp, "linked_local"

    health = health or _BatchHealth()
    tried: set[str] = set()
    defer_kw = health.kw_last
    # Try other sources first during a streak, but keep Kuwo as a last resort.
    for attempt in range(3 if defer_kw else 2):
        excluded = tried | ({"kw"} if defer_kw and attempt == 0 else set())
        stream_res, alt = await resolve_cross_source_stream(
            source=rec.source,
            song_id=rec.song_id,
            title=rec.title,
            artist=rec.artist,
            album=rec.album,
            duration_ms=rec.duration_ms,
            quality=quality,
            excluded_sources=frozenset(excluded),
            use_cache=not excluded,
        )
        if not stream_res or not stream_res.url or stream_res.is_trial:
            if defer_kw and attempt == 0:
                continue
            health.record("仅有试听版" if stream_res and stream_res.is_trial else "无可用音源")
            break

        source = stream_res.resolved_source or (alt.source if alt else rec.source)
        tried.add(source)

        ext = (stream_res.audio_format or "mp3").lstrip(".").lower()
        if f".{ext}" not in _AUDIO_EXTS:
            ext = "mp3"
        track_dir.mkdir(parents=True, exist_ok=True)
        part_path = track_dir / f"{stem_prefix}.{ext}.part"

        try:
            is_ov = source == "ytmusic"
            client = await create_http_client(
                overseas=is_ov,
                url_hint=stream_res.url,
                timeout=httpx.Timeout(15.0, read=45.0),
                headers=dict(stream_res.headers or {}),
            )
            async with client:
                async with client.stream("GET", stream_res.url, headers=dict(stream_res.headers or {})) as resp:
                    resp.raise_for_status()
                    with open(part_path, "wb") as f:
                        async for chunk in resp.aiter_bytes(65536):
                            f.write(chunk)

            effective_expected_ms = int(rec.duration_ms or 0)
            if effective_expected_ms <= 0 and alt is not None and getattr(alt, "duration_ms", 0):
                effective_expected_ms = int(alt.duration_ms)
            if effective_expected_ms <= 0 and source == "kw":
                try:
                    kw_provider = registry.get("kw")
                    if kw_provider is not None:
                        detail = await kw_provider.get_song_detail(stream_res.resolved_song_id or rec.song_id)
                        if detail and detail.duration_ms:
                            effective_expected_ms = int(detail.duration_ms)
                except Exception:
                    pass

            reject_unknown_short = _KUWO_UNKNOWN_DURATION_SHORT_MS if source == "kw" else 0
            ok_ver, ver_info = await asyncio.to_thread(
                verify_audio_file,
                part_path,
                effective_expected_ms,
                reject_unknown_duration_short_ms=reject_unknown_short,
            )
            if not ok_ver:
                health.rejected(source, effective_expected_ms, ver_info)
                part_path.unlink(missing_ok=True)
                continue
            if source == "kw":
                health.kw_short_streak = 0

            real_ext = (ver_info.get("format") or ext).lstrip(".").lower()
            final_path = track_dir / f"{stem_prefix}.{real_ext}"
            part_path.replace(final_path)

            # Fetch cover & lyric and write clean tags + sibling cover.jpg atomically so hardlinks are never mutated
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
                _atomic_write_text(final_path.with_suffix(".lrc"), lrc_text, encoding="utf-8")
            if cover_bytes:
                _atomic_write_bytes(track_dir / "cover.jpg", cover_bytes)

            return final_path, "downloaded"
        except httpx.HTTPStatusError as exc:
            health.record(f"音源 HTTP {exc.response.status_code}")
            part_path.unlink(missing_ok=True)
        except httpx.RequestError:
            health.record("音源网络异常")
            part_path.unlink(missing_ok=True)
        except Exception:
            health.record("音频处理失败")
            part_path.unlink(missing_ok=True)
            continue

    try:
        if track_dir.exists() and not any(track_dir.iterdir()):
            track_dir.rmdir()
    except OSError:
        pass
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


def _read_embedded_track_tags(file_path: Path) -> dict[str, str]:
    """Read authoritative title/artist/album directly from the audio file's embedded tags."""
    out: dict[str, str] = {}
    try:
        audio = MutagenFile(file_path, easy=True)
        if audio and audio.tags:
            for key in ("title", "artist", "album"):
                val = audio.tags.get(key)
                if val:
                    s = str(val[0]).strip()
                    if s:
                        out[key] = s
    except Exception:
        pass
    return out


async def _promote_rated_staging_tracks(
    client: httpx.AsyncClient,
    cfg: PlexSyncConfig,
    staging_root: Path,
) -> tuple[int, bool, str]:
    """
    Promote managed staging tracks rated >= 6.0 (3+ stars / Plexamp loved=10.0) into main library (P0-01, P1-08).
    Returns (promoted_count, ok, error_msg):
    - Rating query failure returns ok=False so cleanup is NEVER executed on unknown ratings.
    - Tracks originating from local library (linked_local) or already in LibraryTrack only get is_favorite=True (no duplicate!).
    - Tracks already marked promoted in the batch manifest are skipped idempotently.
    """
    promoted = 0
    if not staging_root.exists():
        return 0, True, ""
    try:
        plex_tracks = await _fetch_section_tracks(client, cfg)
    except Exception as exc:
        return 0, False, f"读取 Plex 评分失败：{exc}"

    async with AsyncSessionLocal() as session:
        template = await get_setting_value(session, "download.file_template", "${artist}/${album}/${title}")

    subdir_token = f"/{cfg.staging_subdir}/"
    subdir_token_win = f"\\{cfg.staging_subdir}\\"
    any_error = ""
    ok = True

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
            rel_after = norm_fp.split(subdir_token, 1)[1].lstrip("/") if subdir_token in norm_fp else raw_fp.split(subdir_token_win, 1)[1].lstrip("\\").replace("\\", "/")
            if rel_after.startswith(f"{STAGING_PREP_DIR}/") or rel_after.startswith(f"{STAGING_TRASH_DIR}/"):
                continue
            local_file = staging_root / rel_after
            if not local_file.exists():
                continue

            rel_parts = [p for p in rel_after.split("/") if p]
            if len(rel_parts) < 2:
                continue
            batch_dir = staging_root / rel_parts[0]
            rel_key = "/".join(rel_parts[1:])
            manifest = _load_batch_manifest(batch_dir)
            if manifest is None:
                # Never touch unmanaged files outside Easy Music batch manifests (P0-01)
                continue
            entries = manifest.get("entries") or {}
            entry = entries.get(rel_key)
            if not isinstance(entry, dict) and len(rel_parts) == 2:
                entry = entries.get(local_file.name)
            if not isinstance(entry, dict):
                continue
            if entry.get("promoted"):
                continue

            norm_key = str(entry.get("norm_key") or "").strip()
            origin = str(entry.get("origin") or "")
            lib_id = entry.get("library_track_id")

            # Check if this track already exists in the online main library (P1-08)
            existing_lib: Optional[LibraryTrack] = None
            async with AsyncSessionLocal() as session:
                if lib_id:
                    existing_lib = await session.get(LibraryTrack, int(lib_id))
                    if existing_lib and existing_lib.is_offline:
                        existing_lib = None
                if existing_lib is None and norm_key:
                    existing_lib = (
                        await session.execute(
                            select(LibraryTrack).where(
                                LibraryTrack.norm_key == norm_key,
                                LibraryTrack.is_offline == False,  # noqa: E712
                            )
                        )
                    ).scalars().first()
                if existing_lib is not None or origin == "linked_local":
                    if existing_lib is not None:
                        existing_lib.is_favorite = True
                        await session.commit()
                        entry["library_track_id"] = existing_lib.id
                    entry["promoted"] = True
                    _save_batch_manifest(batch_dir, manifest.get("batch_date", batch_dir.name), entries)
                    continue

            # Genuine newly-downloaded staging track -> move into permanent main library once.
            # Prefer embedded file tags -> manifest metadata -> Plex metadata (skipping bogus
            # "Various Artists" / compilation album guesses created by Plex folder scanning).
            embedded = _read_embedded_track_tags(local_file)
            plex_artist = str(meta.get("originalTitle") or "").strip()
            if not plex_artist:
                gp = str(meta.get("grandparentTitle") or "").strip()
                if gp and gp.lower() != "various artists":
                    plex_artist = gp

            eff_title = embedded.get("title") or str(entry.get("title") or "").strip() or title or local_file.stem
            eff_artist = embedded.get("artist") or str(entry.get("artist") or "").strip() or plex_artist or "群星"
            eff_album = embedded.get("album") or str(entry.get("album") or "").strip() or (album if not (album and str(meta.get("grandparentTitle") or "").strip().lower() == "various artists") else "") or "单曲"

            target = build_target_path(
                settings.music_dir,
                title=eff_title,
                artist=eff_artist,
                album=eff_album,
                ext=local_file.suffix.lstrip("."),
                template=template,
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            final_target = _non_colliding_path(target)
            try:
                shutil.move(str(local_file), str(final_target))
                src_lrc = local_file.with_suffix(".lrc")
                if src_lrc.exists():
                    dst_lrc = final_target.with_suffix(".lrc")
                    if not dst_lrc.exists():
                        shutil.move(str(src_lrc), str(dst_lrc))
                if local_file.parent != batch_dir and local_file.parent.exists():
                    try:
                        if not any(local_file.parent.iterdir()):
                            local_file.parent.rmdir()
                    except OSError:
                        pass
                new_row = await register_downloaded_file(final_target)
                if new_row:
                    async with AsyncSessionLocal() as session:
                        db_row = await session.get(LibraryTrack, new_row.id)
                        if db_row:
                            db_row.is_favorite = True
                            await session.commit()
                    entry["library_track_id"] = new_row.id
                entry["promoted"] = True
                _save_batch_manifest(batch_dir, manifest.get("batch_date", batch_dir.name), entries)
                promoted += 1
            except Exception as exc:
                ok = False
                any_error = f"留存曲目失败（{local_file.name}）：{exc}"
                continue

    return promoted, ok, any_error


def _load_trash_manifest(batch_trash: Path) -> Optional[dict[str, Any]]:
    mf = batch_trash / TRASH_MANIFEST_FILE
    if not mf.exists():
        return None
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("managed_by") == "easy_music" and isinstance(data.get("entries"), dict):
            return data
    except Exception:
        return None
    return None


def _save_trash_manifest(batch_trash: Path, entries: dict[str, Any]) -> None:
    mf = batch_trash / TRASH_MANIFEST_FILE
    payload = {
        "managed_by": "easy_music",
        "updated_at": datetime.utcnow().isoformat(),
        "entries": entries,
    }
    mf.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _record_trashed_file(batch_trash: Path, filename: str, origin_batch: str, moved_at: Optional[datetime] = None) -> None:
    data = _load_trash_manifest(batch_trash) or {"managed_by": "easy_music", "entries": {}}
    entries = dict(data.get("entries") or {})
    entries[filename] = {
        "moved_at": (moved_at or datetime.utcnow()).isoformat(),
        "origin_batch": origin_batch,
    }
    _save_trash_manifest(batch_trash, entries)


def _cleanup_old_staging_dirs_with_paths(
    staging_root: Path,
    keep_date: str,
    exclude_paths: Optional[set[str]] = None,
) -> tuple[int, set[str]]:
    """
    Safely move ONLY manifest-tracked files from previous Easy Music batches into recoverable `.trash/` (P0-01, P0-02).
    Records per-file `moved_at` timestamps inside `.trash/<batch>/.easy_music_trash.json` so retention is
    calculated from actual recycle time, never original batch date!
    Returns `(removed_audio_count, removed_managed_suffixes)`.
    """
    removed = 0
    removed_suffixes: set[str] = set()
    if not staging_root.exists() or not (staging_root / STAGING_MARKER_FILE).exists():
        return 0, removed_suffixes
    excluded = {p.replace("\\", "/").lower() for p in (exclude_paths or set())}
    trash_root = staging_root / STAGING_TRASH_DIR
    if trash_root.exists():
        _ensure_trash_plexignore(trash_root)
    now_utc = datetime.utcnow()
    for child in list(staging_root.iterdir()):
        if child.name in (keep_date, STAGING_TRASH_DIR, STAGING_PREP_DIR, STAGING_MARKER_FILE):
            continue
        if not child.is_dir():
            continue
        manifest = _load_batch_manifest(child)
        if manifest is None:
            # Unmanaged directory (e.g. user album) -> NEVER touch!
            continue
        entries = manifest.get("entries") or {}
        batch_trash = trash_root / child.name
        remaining_entries: dict[str, Any] = {}
        try:
            for fname, entry in list(entries.items()):
                tracked_files = list(entry.get("files") or [fname]) if isinstance(entry, dict) else [fname]
                still_kept = False
                for rel_name in tracked_files:
                    src = child / rel_name
                    norm_src = src.resolve().as_posix().lower() if src.exists() else src.as_posix().lower()
                    rel_suffix = f"/{staging_root.name}/{child.name}/{rel_name}".lower()
                    if any(ex == norm_src or ex.endswith(rel_suffix) for ex in excluded):
                        still_kept = True
                        continue
                    if src.exists() and src.is_file():
                        _ensure_trash_plexignore(trash_root)
                        batch_trash.mkdir(parents=True, exist_ok=True)
                        dst = _non_colliding_path(batch_trash / src.name)
                        shutil.move(str(src), str(dst))
                        _record_trashed_file(batch_trash, dst.name, child.name, moved_at=now_utc)
                        if src.suffix.lower() in _AUDIO_EXTS:
                            removed += 1
                            removed_suffixes.add(rel_suffix)
                        if src.parent != child and src.parent.exists():
                            try:
                                if not any(src.parent.iterdir()):
                                    src.parent.rmdir()
                            except OSError:
                                pass
                if still_kept:
                    remaining_entries[fname] = entry
            if remaining_entries:
                _save_batch_manifest(child, manifest.get("batch_date", child.name), remaining_entries)
            else:
                mf = child / BATCH_MANIFEST_FILE
                mf.unlink(missing_ok=True)
                if not any(child.iterdir()):
                    child.rmdir()
        except Exception:
            continue

    # Also move stale managed incomplete batches inside `.staging/` (other than keep_date) to `.trash/`
    prep_root = staging_root / STAGING_PREP_DIR
    if prep_root.exists() and prep_root.is_dir():
        _ensure_plexignore(prep_root)
        for child in list(prep_root.iterdir()):
            if child.name in (keep_date, ".plexignore") or not child.is_dir():
                continue
            manifest = _load_batch_manifest(child)
            if manifest is None:
                continue
            entries = manifest.get("entries") or {}
            batch_trash = trash_root / f"staging-{child.name}"
            try:
                for fname, entry in list(entries.items()):
                    tracked_files = list(entry.get("files") or [fname]) if isinstance(entry, dict) else [fname]
                    for rel_name in tracked_files:
                        src = child / rel_name
                        if src.exists() and src.is_file():
                            _ensure_trash_plexignore(trash_root)
                            batch_trash.mkdir(parents=True, exist_ok=True)
                            dst = _non_colliding_path(batch_trash / src.name)
                            shutil.move(str(src), str(dst))
                            _record_trashed_file(batch_trash, dst.name, f"staging-{child.name}", moved_at=now_utc)
                            if src.suffix.lower() in _AUDIO_EXTS:
                                removed += 1
                            if src.parent != child and src.parent.exists():
                                try:
                                    if not any(src.parent.iterdir()):
                                        src.parent.rmdir()
                                except OSError:
                                    pass
                (child / BATCH_MANIFEST_FILE).unlink(missing_ok=True)
                if not any(child.iterdir()):
                    child.rmdir()
            except Exception:
                continue

    return removed, removed_suffixes


def _cleanup_expired_trash_dirs(
    trash_root: Path,
    retention_days: int = DEFAULT_TRASH_RETENTION_DAYS,
    ref_date_str: str = "",
    now_utc: Optional[datetime] = None,
) -> int:
    """
    Remove ONLY manifest-tracked files inside `.trash/` whose actual `moved_at` recycle timestamp is
    older than `retention_days` (P0-02).
    - Files missing a reliable `moved_at` or not present in `.easy_music_trash.json` (e.g. manual files) are ALWAYS kept!
    - Directories are only removed after becoming completely empty.
    Returns count of deleted expired files.
    """
    if not trash_root.exists() or not trash_root.is_dir():
        return 0
    ref_now = now_utc or datetime.utcnow()
    cutoff_dt = ref_now - timedelta(days=max(1, retention_days))
    removed_files = 0
    for child in list(trash_root.iterdir()):
        if not child.is_dir():
            continue
        manifest = _load_trash_manifest(child)
        if manifest is None:
            # No per-file recycle timestamp evidence -> keep everything untouched!
            continue
        entries = dict(manifest.get("entries") or {})
        changed = False
        for fname, info in list(entries.items()):
            if not isinstance(info, dict):
                continue
            moved_raw = str(info.get("moved_at") or "").strip()
            if not moved_raw:
                continue
            try:
                moved_dt = datetime.fromisoformat(moved_raw.replace("Z", "+00:00"))
                if moved_dt.tzinfo is not None:
                    moved_dt = moved_dt.replace(tzinfo=None)
            except Exception:
                continue
            if moved_dt <= cutoff_dt:
                fp = child / fname
                try:
                    if fp.exists() and fp.is_file():
                        fp.unlink()
                        removed_files += 1
                    entries.pop(fname, None)
                    changed = True
                except Exception:
                    continue
        if changed:
            if entries:
                _save_trash_manifest(child, entries)
            else:
                (child / TRASH_MANIFEST_FILE).unlink(missing_ok=True)
                try:
                    if not any(child.iterdir()):
                        child.rmdir()
                except Exception:
                    pass
    return removed_files


def _cleanup_old_staging_dirs(
    staging_root: Path,
    keep_date: str,
    exclude_paths: Optional[set[str]] = None,
) -> int:
    removed, _ = _cleanup_old_staging_dirs_with_paths(
        staging_root, keep_date=keep_date, exclude_paths=exclude_paths
    )
    return removed


def _ensure_plexignore(dir_path: Path) -> None:
    """Ensure `.plexignore` containing `*` exists inside `dir_path` before writing any media files."""
    dir_path.mkdir(parents=True, exist_ok=True)
    ignore_file = dir_path / ".plexignore"
    if not ignore_file.exists():
        ignore_file.write_text("*\n", encoding="utf-8")


def _ensure_trash_plexignore(trash_root: Path) -> None:
    """Ensure `.trash/.plexignore` exists so Plex never scans recoverable old batches back into the library."""
    try:
        _ensure_plexignore(trash_root)
    except Exception:
        pass


def _publish_work_dir_to_batch_dir(
    work_dir: Path,
    batch_dir: Path,
    batch_date: str,
    manifest_entries: dict[str, Any],
    ordered_files: list[Optional[Path]],
) -> list[Optional[Path]]:
    """
    Promote verified files from isolated `.staging/<date>` into Plex-visible `<date>/`.
    - When `batch_dir` does not exist yet: saves manifest and atomically renames the directory (`work_dir.replace(batch_dir)`).
    - When `batch_dir` already exists (e.g. completing a previous partial batch): moves only newly prepared files
      from `work_dir` into `batch_dir`, merges the manifest, and removes empty `work_dir`.
    """
    # Remove any stray incomplete `.part` files before exposing work_dir to Plex
    for stray_part in list(work_dir.rglob("*.part")):
        stray_part.unlink(missing_ok=True)

    def _entry_key(fp: Path) -> str:
        if _is_under_dir(work_dir, fp):
            return _rel_posix(work_dir, fp)
        if batch_dir.exists() and _is_under_dir(batch_dir, fp):
            return _rel_posix(batch_dir, fp)
        return fp.name

    # A retry may recover an original after a reserve was staged. Never expose
    # obsolete staging files to Plex by renaming the entire directory in that case.
    selected = {_entry_key(fp) for fp in ordered_files if fp is not None}
    stray_audio = any(_rel_posix(work_dir, p) not in selected for p in _iter_batch_audio_files(work_dir))
    if not batch_dir.exists() and not stray_audio:
        _save_batch_manifest(work_dir, batch_date, {k: v for k, v in manifest_entries.items() if k in selected})
        try:
            work_dir.replace(batch_dir)
            return [batch_dir / _entry_key(fp) if fp is not None else None for fp in ordered_files]
        except OSError:
            pass

    batch_dir.mkdir(parents=True, exist_ok=True)
    # Only the previously published manifest proves ownership, not the incoming one.
    published = (_load_batch_manifest(batch_dir) or {}).get("entries", {})
    updated_ordered: list[Optional[Path]] = []
    for fp in ordered_files:
        if fp is None:
            updated_ordered.append(None)
            continue
        rel_key = _entry_key(fp)
        prior = published.get(rel_key)
        prior_files = set(prior.get("files") or []) if isinstance(prior, dict) else set()
        if _is_under_dir(batch_dir, fp):
            owned = [rel_key] + [
                f for f in (prior.get("files") or []) if isinstance(prior, dict) and f != rel_key and (batch_dir / f).is_file()
            ]
            base_entry = dict(manifest_entries.get(rel_key) or (prior if isinstance(prior, dict) else {}))
            base_entry["files"] = owned
            published[rel_key] = base_entry
            updated_ordered.append(fp)
            continue
        dst_fp = batch_dir / rel_key
        dst_fp.parent.mkdir(parents=True, exist_ok=True)
        if dst_fp.exists():
            if not isinstance(prior, dict) or rel_key not in prior_files or dst_fp.is_symlink():
                raise RuntimeError(f"发布时发现未受管同名文件，已保留原件：{rel_key}")
            expected = int(manifest_entries[rel_key].get("verified_duration_ms") or 0)
            if not verify_audio_file(fp, expected)[0]:
                raise RuntimeError(f"修复音频未通过发布校验：{rel_key}")
            trash_root = batch_dir.parent / STAGING_TRASH_DIR
            _ensure_plexignore(trash_root)
            backup_dir = trash_root / batch_date
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup = _non_colliding_path(backup_dir / dst_fp.name)
            shutil.copy2(dst_fp, backup)
            _record_trashed_file(backup_dir, backup.name, batch_date)
            fp.replace(dst_fp)
            if not verify_audio_file(dst_fp, expected)[0]:
                backup.replace(dst_fp)
                raise RuntimeError(f"发布后校验失败，已恢复原件：{rel_key}")
        else:
            shutil.move(str(fp), str(dst_fp))

        owned = [rel_key]
        src_lrc = fp.with_suffix(".lrc")
        dst_lrc = dst_fp.with_suffix(".lrc")
        rel_lrc = _rel_posix(batch_dir, dst_lrc)
        if src_lrc.exists():
            if not dst_lrc.exists():
                shutil.move(str(src_lrc), str(dst_lrc))
                owned.append(rel_lrc)
            else:
                src_lrc.unlink(missing_ok=True)
                if rel_lrc in prior_files:
                    owned.append(rel_lrc)
        elif rel_lrc in prior_files and dst_lrc.exists():
            owned.append(rel_lrc)

        if fp.parent != work_dir:
            src_cover = fp.parent / "cover.jpg"
            dst_cover = dst_fp.parent / "cover.jpg"
            rel_cov = _rel_posix(batch_dir, dst_cover)
            if src_cover.exists():
                if not dst_cover.exists():
                    shutil.move(str(src_cover), str(dst_cover))
                    owned.append(rel_cov)
                else:
                    src_cover.unlink(missing_ok=True)
                    if rel_cov in prior_files:
                        owned.append(rel_cov)
            elif rel_cov in prior_files and dst_cover.exists():
                owned.append(rel_cov)
            try:
                if fp.parent.exists() and not any(fp.parent.iterdir()):
                    fp.parent.rmdir()
            except OSError:
                pass

        entry_copy = dict(manifest_entries.get(rel_key) or {})
        entry_copy["files"] = owned
        published[rel_key] = entry_copy
        updated_ordered.append(dst_fp)

    _save_batch_manifest(batch_dir, batch_date, published)
    if stray_audio:
        _save_batch_manifest(work_dir, batch_date, {k: v for k, v in manifest_entries.items() if (work_dir / k).is_file()})
    else:
        (work_dir / BATCH_MANIFEST_FILE).unlink(missing_ok=True)
    try:
        if work_dir.exists() and not any(work_dir.iterdir()):
            work_dir.rmdir()
    except OSError:
        pass
    return updated_ordered


def _track_matches_suffix(meta: dict[str, Any], target_suffixes: set[str]) -> bool:
    if not target_suffixes:
        return False
    for raw_fp in _extract_track_filepaths(meta):
        norm = raw_fp.replace("\\", "/").lower()
        if any(norm.endswith(suf) for suf in target_suffixes):
            return True
    return False


def _track_is_deleted_managed_old_batch(
    meta: dict[str, Any],
    staging_subdir: str,
    keep_date: str,
) -> bool:
    if not meta.get("deletedAt"):
        return False
    if not staging_subdir:
        return False
    marker = f"/{staging_subdir.lower()}/"
    keep_marker = f"/{staging_subdir.lower()}/{keep_date.lower()}/" if keep_date else ""
    for raw_fp in _extract_track_filepaths(meta):
        norm = raw_fp.replace("\\", "/").lower()
        if marker in norm and (not keep_marker or keep_marker not in norm):
            return True
    return False


async def _is_plex_section_scanning(client: httpx.AsyncClient, cfg: PlexSyncConfig) -> Optional[bool]:
    """
    Check whether Plex is currently scanning/refreshing the target section.
    Inspects both `/library/sections` (`refreshing`) and `/activities` (`library.update.section`)
    because Plex silently drops a new `/refresh` while a previous scan's Media Analysis activity is still active!
    Returns True if busy, False if idle, None if the server/mock does not expose section status.
    """
    saw_status = False
    busy = False
    try:
        resp = await client.get(
            f"{cfg.url}/library/sections",
            headers=_plex_headers(cfg.token),
        )
        if getattr(resp, "status_code", 200) < 400:
            data = resp.json()
            dirs = (data or {}).get("MediaContainer", {}).get("Directory", []) or []
            for d in dirs:
                if str(d.get("key") or "") == str(cfg.section_id):
                    saw_status = True
                    val = d.get("refreshing")
                    if isinstance(val, bool):
                        busy = busy or val
                    elif isinstance(val, str):
                        busy = busy or val.lower() in ("1", "true", "yes")
                    elif isinstance(val, (int, float)):
                        busy = busy or bool(val)
                    break
    except Exception:
        pass

    try:
        act_resp = await client.get(
            f"{cfg.url}/activities",
            headers=_plex_headers(cfg.token),
        )
        if getattr(act_resp, "status_code", 200) < 400:
            act_data = act_resp.json()
            acts = (act_data or {}).get("MediaContainer", {}).get("Activity", []) or []
            for act in acts:
                if not isinstance(act, dict):
                    continue
                act_type = str(act.get("type") or "")
                ctx = act.get("Context") if isinstance(act.get("Context"), dict) else {}
                ctx_sid = str(ctx.get("librarySectionID") or "")
                if act_type.startswith("library.update.section") and (
                    not ctx_sid or ctx_sid == str(cfg.section_id)
                ):
                    saw_status = True
                    busy = True
                    break
    except Exception:
        pass

    if not saw_status:
        return None
    return busy


async def _refresh_and_empty_plex_trash(
    client: httpx.AsyncClient,
    cfg: PlexSyncConfig,
    wait_seconds: float = 3.0,
    removed_suffixes: Optional[set[str]] = None,
    keep_date: str = "",
    timeout_seconds: float = 45.0,
) -> tuple[bool, str]:
    """
    Safely rescan Plex after moving old staging batches to `.trash/` and empty section trash (P1-04):
    - NEVER calls `PUT /emptyTrash` while scanning is active or unknown (`None`), when track listing
      cannot be read, when there are NO managed removed/deleted targets, or when unrelated unmanaged
      tracks in the same section carry `deletedAt`.
    - Always verifies post-emptyTrash readability and removal before reporting `(True, "")`.
    """
    target_suffixes = {s.replace("\\", "/").lower() for s in (removed_suffixes or set()) if s}
    poll_step = 1.0 if timeout_seconds >= 6 else 0.1
    loop = asyncio.get_event_loop()
    deadline = loop.time() + max(1.0, timeout_seconds)

    # Step 1: Wait until target section is CONFIRMED idle (scanning is False, never unknown/busy!)
    scanning_state: Optional[bool] = None
    while True:
        scanning_state = await _is_plex_section_scanning(client, cfg)
        if scanning_state is False:
            break
        if loop.time() >= deadline:
            reason = "Plex 仍在扫描中" if scanning_state is True else "无法确认 Plex 扫描状态"
            return False, f"{reason}，已跳过清空回收站"
        await asyncio.sleep(poll_step)

    async def _inspect_tracks() -> tuple[bool, int, int, int]:
        """Returns (ok, managed_unmarked_count, managed_deleted_count, unmanaged_deleted_count)."""
        try:
            tracks = await _fetch_section_tracks(client, cfg)
        except Exception:
            return False, 0, 0, 0
        managed_unmarked = 0
        managed_deleted = 0
        unmanaged_deleted = 0
        for m in tracks:
            if not isinstance(m, dict):
                continue
            is_removed_match = _track_matches_suffix(m, target_suffixes)
            is_stale_deleted = _track_is_deleted_managed_old_batch(m, cfg.staging_subdir, keep_date)
            if is_removed_match:
                if m.get("deletedAt"):
                    managed_deleted += 1
                else:
                    managed_unmarked += 1
            elif is_stale_deleted:
                managed_deleted += 1
            elif m.get("deletedAt"):
                unmanaged_deleted += 1
        return True, managed_unmarked, managed_deleted, unmanaged_deleted

    ok_read, unmarked_cnt, deleted_cnt, unmanaged_del_cnt = await _inspect_tracks()
    if not ok_read:
        return False, "无法读取 Plex 曲目列表，已跳过清空回收站"

    if unmanaged_del_cnt > 0:
        return False, f"检测到 {unmanaged_del_cnt} 首非受管已删除曲目，已跳过整库清空回收站"

    if not target_suffixes and deleted_cnt == 0:
        return False, "无受管待清理目标，已跳过清空回收站"

    # Step 2: If there are unmarked removed tracks, trigger /refresh and wait until Plex flags them deletedAt
    if unmarked_cnt > 0:
        refresh_attempts = 0
        max_refresh_attempts = 3
        last_refresh_at = 0.0
        min_retry_gap = 4.0 if timeout_seconds >= 6 else 0.25

        while True:
            now = loop.time()
            scanning = await _is_plex_section_scanning(client, cfg)
            can_send_refresh = (
                refresh_attempts < max_refresh_attempts
                and scanning is False
                and (refresh_attempts == 0 or (now - last_refresh_at) >= min_retry_gap)
            )
            if can_send_refresh:
                try:
                    refresh_resp = await client.get(
                        f"{cfg.url}/library/sections/{cfg.section_id}/refresh",
                        headers=_plex_headers(cfg.token),
                    )
                    status_code = getattr(refresh_resp, "status_code", 200)
                    if status_code >= 400:
                        return False, f"刷新返回 HTTP {status_code}"
                except Exception as exc:
                    return False, f"刷新请求异常：{exc}"
                refresh_attempts += 1
                last_refresh_at = loop.time()

            await asyncio.sleep(poll_step)

            ok_read, unmarked_cnt, deleted_cnt, unmanaged_del_cnt = await _inspect_tracks()
            if not ok_read:
                return False, "等待扫描期间无法读取 Plex 曲目列表，已跳过清空回收站"
            if unmanaged_del_cnt > 0:
                return False, f"检测到 {unmanaged_del_cnt} 首非受管已删除曲目，已跳过整库清空回收站"
            scanning_after = await _is_plex_section_scanning(client, cfg)
            if unmarked_cnt == 0 and scanning_after is False:
                break
            if loop.time() >= deadline:
                break

        final_scanning = await _is_plex_section_scanning(client, cfg)
        if final_scanning is not False:
            return False, "Plex 扫描未结束或状态未知，已跳过清空回收站"
        if unmarked_cnt > 0:
            return False, f"Plex 扫描未及时标记旧批次失效（待标记 {unmarked_cnt} 首，待清空 {deleted_cnt} 首），已跳过清空回收站"

    if deleted_cnt == 0:
        # All removed tracks already vanished cleanly from Plex without needing emptyTrash
        return True, ""

    # Step 3: Empty section trash and strictly verify removal via fresh readback
    for trash_try in range(2):
        try:
            trash_resp = await client.put(
                f"{cfg.url}/library/sections/{cfg.section_id}/emptyTrash",
                headers=_plex_headers(cfg.token),
            )
            status_code = getattr(trash_resp, "status_code", 200)
            if status_code >= 400:
                return False, f"清空回收站返回 HTTP {status_code}"
        except Exception as exc:
            return False, f"清空回收站异常：{exc}"

        ok_verify, left_unmarked, left_deleted, _ = await _inspect_tracks()
        if not ok_verify:
            return False, "清空回收站后无法回读复核曲目列表"
        if left_unmarked == 0 and left_deleted == 0:
            return True, ""
        if trash_try == 0 and left_deleted > 0:
            await asyncio.sleep(poll_step)
            continue
        left_total = left_unmarked + left_deleted
        if left_unmarked > 0:
            return False, f"Plex 扫描未及时标记旧批次失效（待标记 {left_unmarked} 首，待清空 {left_deleted} 首）"
        return False, f"清空回收站后仍残留 {left_total} 首旧批次曲目"

    return False, "清空回收站未完全清除旧批次曲目"


async def _load_pending_delete_playlists(session) -> list[dict[str, str]]:
    raw = await get_setting_value(session, "plex.pending_delete_playlists_json", "[]")
    try:
        items = json.loads(raw or "[]")
    except Exception:
        return []
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    if isinstance(items, list):
        for it in items:
            if not isinstance(it, dict):
                continue
            pid = str(it.get("id") or "").strip()
            sid = str(it.get("server_id") or "").strip()
            bdate = str(it.get("batch_date") or "").strip()
            if pid and sid and (sid, pid) not in seen:
                seen.add((sid, pid))
                result.append({"id": pid, "server_id": sid, "batch_date": bdate})
    return result


async def _save_pending_delete_playlists(session, items: list[dict[str, str]], commit: bool = True) -> None:
    await set_setting_value(
        session,
        "plex.pending_delete_playlists_json",
        json.dumps(items, ensure_ascii=False),
        commit=commit,
    )


async def _verify_plex_playlist_items(
    client: httpx.AsyncClient,
    cfg: PlexSyncConfig,
    pl_id: str,
    expected_keys: list[str],
    max_attempts: int = 4,
) -> tuple[bool, int, str]:
    """Read back playlist items from Plex and strictly verify track IDs, count, and order."""
    delays = [0.0, 0.15, 0.3, 0.5]
    last_count = 0
    last_err = "回读歌单曲目失败"
    for attempt in range(max(1, max_attempts)):
        if attempt > 0:
            await asyncio.sleep(delays[min(attempt, len(delays) - 1)])
        try:
            resp = await client.get(
                f"{cfg.url}/playlists/{pl_id}/items",
                headers=_plex_headers(cfg.token),
            )
        except Exception as exc:
            last_err = f"请求歌单曲目异常：{exc}"
            continue

        status_code = getattr(resp, "status_code", 200)
        if status_code != 200:
            last_err = f"回读歌单曲目返回 HTTP {status_code}"
            continue

        try:
            data = resp.json()
        except Exception:
            last_err = "回读歌单曲目响应不是有效 JSON"
            continue

        meta = (data or {}).get("MediaContainer", {}).get("Metadata", []) or []
        actual_keys = [
            str(m.get("ratingKey") or "").strip()
            for m in meta
            if isinstance(m, dict) and str(m.get("ratingKey") or "").strip()
        ]
        last_count = len(actual_keys)
        if actual_keys == expected_keys:
            return True, last_count, ""
        if len(actual_keys) != len(expected_keys):
            last_err = f"曲目数量不一致（期望 {len(expected_keys)} 首，回读 {len(actual_keys)} 首）"
        else:
            last_err = "曲目 ID 或顺序不一致"

    return False, last_count, last_err


async def _delete_and_confirm_plex_playlist(
    client: httpx.AsyncClient,
    cfg: PlexSyncConfig,
    pl_id: str,
) -> tuple[bool, str]:
    """Delete a managed Plex playlist and verify HTTP response + disappearance from GET /playlists."""
    try:
        resp = await client.delete(
            f"{cfg.url}/playlists/{pl_id}",
            headers=_plex_headers(cfg.token),
        )
    except Exception as exc:
        return False, f"删除请求异常：{exc}"

    status_code = getattr(resp, "status_code", 200)
    if status_code != 404 and status_code >= 400:
        return False, f"DELETE 返回 HTTP {status_code}"

    # Confirm the playlist is actually gone from Plex even when DELETE returned 404 (P1-06)
    for check_idx in range(2):
        if check_idx > 0:
            await asyncio.sleep(0.15)
        try:
            pl_after = await _plex_get_json(client, f"{cfg.url}/playlists", cfg.token, params={"playlistType": "audio"})
            after_pls = pl_after.get("MediaContainer", {}).get("Metadata", []) or []
            remaining_ids = {str(pl.get("ratingKey") or "").strip() for pl in after_pls if pl.get("ratingKey")}
            if pl_id not in remaining_ids:
                return True, ""
        except Exception as exc:
            return False, f"删除（HTTP {status_code}）后复核歌单列表异常：{exc}"

    return False, f"DELETE 返回 HTTP {status_code} 但歌单 #{pl_id} 仍存在于 Plex"


async def _try_cleanup_temp_playlist(client: httpx.AsyncClient, cfg: PlexSyncConfig, pl_id: str) -> None:
    if not pl_id:
        return
    try:
        await client.delete(f"{cfg.url}/playlists/{pl_id}", headers=_plex_headers(cfg.token))
    except Exception:
        pass


async def _update_plex_playlist(
    client: httpx.AsyncClient,
    cfg: PlexSyncConfig,
    machine_id: str,
    rating_keys: list[str],
    batch_date: str = "",
) -> dict[str, Any]:
    """
    Create and verify a NEW Plex playlist BEFORE deleting only our previously managed playlist ID (P0, P1):
    1. Reuses an already-verified managed playlist when retrying a partial sync for the same batch & tracks
       so retries only complete pending deletions/cleanup without creating duplicate playlists.
    2. Creates new playlists under a unique per-sync temporary title (`{target} [EM-{nonce}]`) so delayed
       visibility + concurrent user playlists with the same title/count can NEVER be misclaimed.
    3. Strictly reads back `GET /playlists/{id}/items` to verify exact track IDs, count, and order BEFORE
       renaming to `target_title` or touching the old managed playlist.
    4. Checks DELETE HTTP status + confirms removal; failed deletions are queued in
       `plex.pending_delete_playlists_json` and signal the caller to skip old-batch cleanup.
    """
    if not rating_keys or not machine_id:
        return {
            "playlist_updated": False,
            "playlist_id": "",
            "playlist_name": cfg.playlist_name,
            "verified_in_playlist": 0,
            "reused_playlist": False,
            "old_playlist_deleted": True,
            "pending_delete_ids": [],
            "delete_error": "",
        }

    async with AsyncSessionLocal() as session:
        managed_pl_id = (await get_setting_value(session, "plex.managed_playlist_id", "")).strip()
        managed_srv_id = (await get_setting_value(session, "plex.managed_server_id", "")).strip()
        # Require independent v3 nonce-verified ownership proof; legacy v2 records are NOT trusted for deletion (P0-03)
        verified_proof_v3 = (await get_setting_value(session, "plex.managed_playlist_verified_v3", "")).strip()
        managed_batch_date = (await get_setting_value(session, "plex.managed_playlist_batch_date", "")).strip()
        managed_keys_raw = await get_setting_value(session, "plex.managed_playlist_keys_json", "[]")
        pending_deletes = await _load_pending_delete_playlists(session)

    try:
        managed_keys = [str(k) for k in json.loads(managed_keys_raw or "[]")]
    except Exception:
        managed_keys = []

    is_verified_managed = bool(
        managed_pl_id
        and managed_srv_id == machine_id
        and verified_proof_v3 == f"{machine_id}:{managed_pl_id}"
    )
    if not is_verified_managed:
        managed_pl_id = ""
        managed_batch_date = ""
        managed_keys = []

    # Snapshot ALL pre-existing playlist IDs BEFORE creation
    pl_data = await _plex_get_json(client, f"{cfg.url}/playlists", cfg.token, params={"playlistType": "audio"})
    existing_pls = pl_data.get("MediaContainer", {}).get("Metadata", []) or []
    pre_existing_ids = {str(pl.get("ratingKey") or "").strip() for pl in existing_pls if pl.get("ratingKey")}
    existing_by_id = {str(pl.get("ratingKey") or "").strip(): pl for pl in existing_pls if pl.get("ratingKey")}

    server_pending_ids = {
        it["id"] for it in pending_deletes if it.get("server_id") == machine_id and it.get("id")
    }
    known_managed_ids = ({managed_pl_id} if managed_pl_id else set()) | server_pending_ids

    old_managed_exists = bool(is_verified_managed and managed_pl_id and managed_pl_id in pre_existing_ids)
    unmanaged_same_name = [
        pl for pl in existing_pls
        if (pl.get("title") or "").strip() == cfg.playlist_name
        and str(pl.get("ratingKey") or "").strip() not in known_managed_ids
    ]

    # If user already has an unmanaged playlist with the same title, write to a non-colliding managed title
    target_title = f"{cfg.playlist_name} (Easy Music)" if unmanaged_same_name else cfg.playlist_name

    active_pl_id = ""
    verified_count = 0
    reused_playlist = False

    # Retry optimization: if our verified managed playlist ALREADY exists on Plex for this exact batch & tracks,
    # verify its items and reuse it instead of creating a duplicate playlist!
    if (
        old_managed_exists
        and batch_date
        and managed_batch_date == batch_date
        and managed_keys == rating_keys
    ):
        ok_reuse, v_cnt, _ = await _verify_plex_playlist_items(
            client, cfg, managed_pl_id, rating_keys, max_attempts=2
        )
        if ok_reuse:
            active_pl_id = managed_pl_id
            verified_count = v_cnt
            reused_playlist = True
            cur_title = (existing_by_id.get(active_pl_id, {}).get("title") or "").strip()
            if cur_title != target_title:
                rename_resp = await client.put(
                    f"{cfg.url}/playlists/{active_pl_id}",
                    headers=_plex_headers(cfg.token),
                    params={"title": target_title},
                )
                rename_resp.raise_for_status()

    if not active_pl_id:
        # Step 1: Create NEW playlist using a unique per-sync temporary title (P0)
        nonce = uuid.uuid4().hex[:8]
        temp_title = f"{target_title} [EM-{nonce}]"
        uri = f"server://{machine_id}/com.plexapp.plugins.library/library/metadata/{','.join(rating_keys)}"
        resp = await client.post(
            f"{cfg.url}/playlists",
            headers=_plex_headers(cfg.token),
            params={
                "type": "audio",
                "title": temp_title,
                "smart": "0",
                "uri": uri,
            },
        )
        resp.raise_for_status()

        new_pl_id = ""
        try:
            created_data = resp.json()
            meta_list = (created_data or {}).get("MediaContainer", {}).get("Metadata", []) or []
            if meta_list and isinstance(meta_list[0], dict):
                cand_id = str(meta_list[0].get("ratingKey") or "").strip()
                cand_title = str(meta_list[0].get("title") or "").strip()
                if cand_id and cand_id not in pre_existing_ids and (not cand_title or cand_title == temp_title):
                    new_pl_id = cand_id
        except Exception:
            new_pl_id = ""

        if not new_pl_id:
            # Fallback lookup when POST returned empty body: match ONLY unique brand-new ID with temp_title!
            lookup_delays = [0.0, 0.15, 0.3, 0.5]
            for attempt, delay in enumerate(lookup_delays):
                if attempt > 0:
                    await asyncio.sleep(delay)
                pl_after = await _plex_get_json(
                    client, f"{cfg.url}/playlists", cfg.token, params={"playlistType": "audio"}
                )
                after_pls = pl_after.get("MediaContainer", {}).get("Metadata", []) or []
                brand_new = []
                for pl in after_pls:
                    rk = str(pl.get("ratingKey") or "").strip()
                    if not rk or rk in pre_existing_ids:
                        continue
                    if (pl.get("title") or "").strip() != temp_title:
                        continue
                    brand_new.append(rk)
                if len(brand_new) == 1:
                    new_pl_id = brand_new[0]
                    break
                if len(brand_new) > 1:
                    break

        if not new_pl_id or new_pl_id in pre_existing_ids:
            raise RuntimeError("新建 Plex 歌单后无法通过唯一临时名确认新歌单归属，已停止替换并保留原有歌单")

        # Step 2: Read back & strictly verify playlist items, count, and order BEFORE renaming or replacing (P1)
        items_ok, v_cnt, verify_err = await _verify_plex_playlist_items(
            client, cfg, new_pl_id, rating_keys, max_attempts=4
        )
        if not items_ok:
            await _try_cleanup_temp_playlist(client, cfg, new_pl_id)
            raise RuntimeError(
                f"新 Plex 歌单曲目回读校验失败（{verify_err}，已验证 {v_cnt}/{len(rating_keys)} 首），已保留原有歌单并暂停清理"
            )

        # Step 3: Rename verified temporary playlist to target_title BEFORE saving ownership or deleting old (P0)
        try:
            rename_resp = await client.put(
                f"{cfg.url}/playlists/{new_pl_id}",
                headers=_plex_headers(cfg.token),
                params={"title": target_title},
            )
            rename_resp.raise_for_status()
        except Exception as exc:
            await _try_cleanup_temp_playlist(client, cfg, new_pl_id)
            raise RuntimeError(f"新 Plex 歌单改名失败（{exc}），已清理临时歌单并保留原有歌单")

        # Step 4: Atomically persist new verified ownership + enqueue old managed playlist ID for deletion
        if old_managed_exists and managed_pl_id and managed_pl_id != new_pl_id:
            if not any(it.get("server_id") == machine_id and it.get("id") == managed_pl_id for it in pending_deletes):
                pending_deletes.append(
                    {"id": managed_pl_id, "server_id": machine_id, "batch_date": managed_batch_date}
                )

        async with AsyncSessionLocal() as session:
            await set_setting_value(session, "plex.managed_playlist_id", new_pl_id, commit=False)
            await set_setting_value(session, "plex.managed_server_id", machine_id, commit=False)
            await set_setting_value(
                session, "plex.managed_playlist_verified_v3", f"{machine_id}:{new_pl_id}", commit=False
            )
            await set_setting_value(session, "plex.managed_playlist_batch_date", batch_date, commit=False)
            await set_setting_value(
                session, "plex.managed_playlist_keys_json", json.dumps(rating_keys, ensure_ascii=False), commit=False
            )
            await set_setting_value(session, "plex.managed_playlist_title", target_title, commit=False)
            await _save_pending_delete_playlists(session, pending_deletes, commit=False)
            await session.commit()

        active_pl_id = new_pl_id
        verified_count = v_cnt

    # Step 5: Delete & confirm ALL pending old managed playlist IDs for this server (never touching active_pl_id)
    remaining_pending: list[dict[str, str]] = []
    delete_errors: list[str] = []
    for item in pending_deletes:
        if item.get("server_id") != machine_id:
            remaining_pending.append(item)
            continue
        pid = str(item.get("id") or "").strip()
        if not pid or pid == active_pl_id:
            continue
        del_ok, del_err = await _delete_and_confirm_plex_playlist(client, cfg, pid)
        if not del_ok:
            remaining_pending.append(item)
            delete_errors.append(f"#{pid}({del_err})")

    async with AsyncSessionLocal() as session:
        await _save_pending_delete_playlists(session, remaining_pending, commit=True)

    server_remaining_ids = [
        it["id"] for it in remaining_pending if it.get("server_id") == machine_id and it.get("id")
    ]
    return {
        "playlist_updated": True,
        "playlist_id": active_pl_id,
        "playlist_name": target_title,
        "verified_in_playlist": verified_count,
        "reused_playlist": reused_playlist,
        "old_playlist_deleted": len(server_remaining_ids) == 0,
        "pending_delete_ids": server_remaining_ids,
        "delete_error": "；".join(delete_errors),
    }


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


async def sync_daily_to_plex(
    trigger: str = "manual",
    scan_wait_seconds: int = 45,
    allow_partial: bool = False,
) -> dict[str, Any]:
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

        run_id = uuid.uuid4().hex[:12]
        batch_date = current_recommend_date()
        _sync_state.running = True
        _sync_state.run_id = run_id
        _sync_state.stage = "connecting"
        _sync_state.progress = 0
        _sync_state.total = 0
        _sync_state.error = ""
        _sync_state.message = "正在连接 Plex 服务器..."
        # Reset last_result immediately at start of every run so stale partial_prepare_blocked can never linger (P2-09)
        _sync_state.last_result = {
            "ok": False,
            "run_id": run_id,
            "batch_date": batch_date,
            "total": 0,
            "prepared": 0,
            "failed": 0,
            "plex_unscanned": 0,
            "matched_in_plex": 0,
            "verified_in_playlist": 0,
            "partial_prepare_blocked": False,
            "partial_scan_blocked": False,
            "auto_cleanup": cfg.auto_cleanup,
        }

        promoted = 0
        promote_ok = True
        promote_err = ""
        cleaned = 0
        trash_expired = 0
        downloaded = 0
        linked_local = 0
        reused = 0
        failed = 0
        health = _BatchHealth()
        replacements = 0
        total_recs = 0
        prepared_count = 0
        matched_in_plex = 0
        verified_in_playlist = 0
        plex_unscanned = 0
        partial_prepare_blocked = False
        partial_scan_blocked = False
        auto_partial_used = False
        playlist_updated = False
        effective_playlist_name = cfg.playlist_name

        try:
            # Validate & prepare managed staging root INSIDE try/finally so running always resets (P0-01, P2-09)
            staging_root = Path(settings.music_dir) / cfg.staging_subdir
            _ensure_managed_staging_root(staging_root)

            async with httpx.AsyncClient(timeout=httpx.Timeout(15.0), verify=False) as client:
                # 1. Verify Plex server & machineIdentifier
                root = await _plex_get_json(client, f"{cfg.url}/", cfg.token)
                machine_id = root.get("MediaContainer", {}).get("machineIdentifier") or ""
                if not machine_id:
                    raise RuntimeError("无法获取 Plex machineIdentifier")

                # 2. Promote rated / loved tracks from managed staging batches (P0-01, P1-08)
                if cfg.promote_rated:
                    _sync_state.stage = "promoting"
                    _sync_state.message = "正在检查 Plexamp 点赞/高评分曲目并保留至主曲库..."
                    promoted, promote_ok, promote_err = await _promote_rated_staging_tracks(client, cfg, staging_root)
                    if promoted > 0:
                        try:
                            async with AsyncSessionLocal() as session:
                                main_sid = (await get_setting_value(session, "plex.style_section_id", "")).strip()
                            if main_sid and main_sid != str(cfg.section_id):
                                await client.get(
                                    f"{cfg.url}/library/sections/{main_sid}/refresh",
                                    headers=_plex_headers(cfg.token),
                                )
                        except Exception:
                            pass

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
                                )
                                .order_by(DailyRecommendation.batch_no.desc(), DailyRecommendation.position.asc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if recs:
                        latest_b = max(r.batch_no for r in recs)
                        recs = [r for r in recs if r.batch_no == latest_b and not r.dismissed]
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
                total_recs = len(recs)

                # 4. Materialize files concurrently into isolated `.staging/<batch_date>/` (protected by `.plexignore`)
                # so Plex NEVER prematurely scans an incomplete batch before completeness verification passes.
                prep_root = staging_root / STAGING_PREP_DIR
                _ensure_plexignore(prep_root)
                work_dir = prep_root / batch_date
                work_dir.mkdir(parents=True, exist_ok=True)
                batch_dir = staging_root / batch_date

                pub_manifest = (_load_batch_manifest(batch_dir) or {"entries": {}}) if batch_dir.exists() else {"entries": {}}
                pub_entries = dict(pub_manifest.get("entries") or {})
                work_manifest = _load_batch_manifest(work_dir) or {"entries": {}}
                manifest_entries: dict[str, Any] = dict(pub_entries)
                for k, v in (work_manifest.get("entries") or {}).items():
                    if k in manifest_entries and isinstance(manifest_entries[k], dict) and isinstance(v, dict):
                        merged = dict(v)
                        merged["promoted"] = bool(manifest_entries[k].get("promoted") or v.get("promoted"))
                        merged["library_track_id"] = manifest_entries[k].get("library_track_id") or v.get("library_track_id")
                        manifest_entries[k] = merged
                    else:
                        manifest_entries[k] = v

                _sync_state.stage = "downloading"
                _sync_state.total = len(recs)
                _sync_state.progress = 0
                _sync_state.message = f"正在下载今日推荐曲目 (0/{len(recs)})..."

                sem = asyncio.Semaphore(3)
                ordered_files: list[Optional[Path]] = [None] * len(recs)

                async def _worker(idx: int, rec_item: DailyRecommendation, *, reserve: bool = False) -> None:
                    nonlocal downloaded, linked_local, reused, failed, replacements
                    async with sem:
                        loc_match = local_map.get(rec_item.norm_key)
                        fp, st = await _materialize_rec_track(
                            rec_item,
                            idx + 1,
                            work_dir,
                            cfg.quality,
                            loc_match,
                            reuse_dir=batch_dir if batch_dir.exists() else None,
                            manifest_entries=manifest_entries,
                            health=health,
                        )
                        ordered_files[idx] = fp
                        if fp is not None:
                            base_root = batch_dir if (batch_dir.exists() and _is_under_dir(batch_dir, fp)) else work_dir
                            rel_key = _rel_posix(base_root, fp)
                            if base_root == batch_dir:
                                pub_entry = pub_entries.get(rel_key) if isinstance(pub_entries.get(rel_key), dict) else {}
                                prior_owned = set(pub_entry.get("files") or [])
                                tracked = [rel_key]
                                if fp.with_suffix(".lrc").exists():
                                    rel_lrc = _rel_posix(base_root, fp.with_suffix(".lrc"))
                                    if rel_lrc in prior_owned:
                                        tracked.append(rel_lrc)
                                if fp.parent != base_root and (fp.parent / "cover.jpg").exists():
                                    rel_cov = _rel_posix(base_root, fp.parent / "cover.jpg")
                                    if rel_cov in prior_owned:
                                        tracked.append(rel_cov)
                            else:
                                tracked = [rel_key]
                                if fp.with_suffix(".lrc").exists():
                                    tracked.append(_rel_posix(base_root, fp.with_suffix(".lrc")))
                                if fp.parent != base_root and (fp.parent / "cover.jpg").exists():
                                    tracked.append(_rel_posix(base_root, fp.parent / "cover.jpg"))
                            prev_entry = manifest_entries.get(rel_key) or manifest_entries.get(fp.name) or {}
                            origin_kind = (
                                "linked_local"
                                if (st == "linked_local" or loc_match is not None or prev_entry.get("origin") == "linked_local")
                                else "downloaded"
                            )
                            try:
                                fstat = fp.stat()
                                fsize, fmtime = fstat.st_size, fstat.st_mtime
                            except OSError:
                                fsize, fmtime = 0, 0.0
                            manifest_entries[rel_key] = {
                                "files": tracked,
                                "origin": origin_kind,
                                "source": rec_item.source or prev_entry.get("source") or "",
                                "song_id": rec_item.song_id or prev_entry.get("song_id") or "",
                                "library_track_id": loc_match.id if loc_match else prev_entry.get("library_track_id"),
                                "norm_key": rec_item.norm_key or "",
                                "title": rec_item.title or prev_entry.get("title") or "",
                                "artist": rec_item.artist or prev_entry.get("artist") or "",
                                "album": rec_item.album or prev_entry.get("album") or "",
                                "file_size": fsize,
                                "mtime": fmtime,
                                "verified_duration_ms": rec_item.duration_ms or 0,
                                "promoted": bool(prev_entry.get("promoted", False)),
                            }
                        if st == "downloaded":
                            downloaded += 1
                        elif st == "linked_local":
                            linked_local += 1
                        elif st == "reused":
                            reused += 1
                        elif not reserve:
                            failed += 1
                        if not reserve:
                            _sync_state.progress += 1
                            _sync_state.message = f"正在准备今日推荐音频 ({_sync_state.progress}/{len(recs)})..."
                        elif fp is not None:
                            replacements += 1
                            failed -= 1

                await asyncio.gather(*(_worker(i, r) for i, r in enumerate(recs)))
                if failed and trigger == "scheduled":
                    reserves = await load_reserves(batch_date, latest_b)
                    if health.kw_last:
                        reserves.sort(key=lambda r: r.source == "kw")
                    # One candidate per vacant slot per round. A failed reserve never
                    # increases the denominator or weakens the partial-publish gate.
                    while reserves and failed:
                        holes = [i for i, fp in enumerate(ordered_files) if fp is None]
                        group, reserves = reserves[:len(holes)], reserves[len(holes):]
                        _sync_state.message = f"正在用备用曲目补位，剩余 {failed} 首"
                        await asyncio.gather(*(_worker(i, r, reserve=True) for i, r in zip(holes, group)))
                _save_batch_manifest(work_dir, batch_date, manifest_entries)

                ready_files = [fp for fp in ordered_files if fp is not None]
                prepared_count = len(ready_files)
                if not ready_files:
                    raise RuntimeError("今日推荐曲目全部准备失败，已中止同步并保留往期文件与旧歌单")

                auto_partial_prepare_ok = (
                    trigger == "scheduled"
                    and cfg.auto_allow_partial
                    and len(recs) > 0
                    and (len(ready_files) / len(recs)) >= MIN_AUTO_PARTIAL_RATIO
                )
                if len(ready_files) < len(recs) and not allow_partial and not auto_partial_prepare_ok:
                    partial_prepare_blocked = True
                    isolation_note = (
                        f"已隔离在 {STAGING_PREP_DIR}/{batch_date}（未暴露给 Plex）"
                        if not batch_dir.exists()
                        else f"新增待补曲目已隔离在 {STAGING_PREP_DIR}/{batch_date}"
                    )
                    threshold_note = (
                        "（低于 80% 自动部分发布安全阈值）"
                        if trigger == "scheduled" and cfg.auto_allow_partial
                        else ""
                    )
                    raise RuntimeError(
                        f"今日推荐准备不完整（已准备 {len(ready_files)}/{len(recs)} 首，缺失 {len(recs) - len(ready_files)} 首）{threshold_note}，"
                        f"{isolation_note}，已保留旧歌单并暂停清理（如需发布部分结果请显式启用 allow_partial）"
                    )
                if len(ready_files) < len(recs) and auto_partial_prepare_ok:
                    auto_partial_used = True

                # All required tracks are ready (or allow_partial=True): atomically expose batch_dir to Plex!
                _sync_state.stage = "publishing"
                _sync_state.message = f"音频校验通过，正在将今日批次 ({len(ready_files)} 首) 移出暂存隔离区..."
                ordered_files = await asyncio.to_thread(
                    _publish_work_dir_to_batch_dir,
                    work_dir=work_dir,
                    batch_dir=batch_dir,
                    batch_date=batch_date,
                    manifest_entries=manifest_entries,
                    ordered_files=ordered_files,
                )
                ready_files = [fp for fp in ordered_files if fp is not None]

                # 5. Trigger Plex scan and wait for tracks to appear
                _sync_state.stage = "scanning_plex"
                _sync_state.message = f"已就绪 {len(ready_files)} 首，正在通知 Plex 扫描音乐库..."
                await client.get(
                    f"{cfg.url}/library/sections/{cfg.section_id}/refresh",
                    headers=_plex_headers(cfg.token),
                )

                # Match STRICTLY by /{staging_subdir}/{batch_date}/{rel_path} — supports per-track subdirs & legacy flat
                expected_full_suffixes = [
                    f"/{cfg.staging_subdir}/{batch_date}/{_rel_posix(batch_dir, fp)}".lower()
                    for fp in ready_files
                ]
                subdir_marker = f"/{cfg.staging_subdir.lower()}/"
                matched_keys: list[str] = []
                matched_plex_paths: set[str] = set()

                poll_interval = 3.0 if scan_wait_seconds >= 6 else 0.2
                deadline = asyncio.get_event_loop().time() + max(1, scan_wait_seconds)
                prev_matched = -1
                stable_rounds = 0

                while True:
                    await asyncio.sleep(poll_interval)
                    plex_tracks = await _fetch_section_tracks(client, cfg)
                    by_managed_suffix: dict[str, tuple[str, str]] = {}
                    for m in plex_tracks:
                        rk = str(m.get("ratingKey") or "")
                        if not rk:
                            continue
                        for raw_fp in _extract_track_filepaths(m):
                            norm = raw_fp.replace("\\", "/").lower()
                            idx_m = norm.find(subdir_marker)
                            if idx_m >= 0:
                                managed_key = norm[idx_m:]
                                by_managed_suffix[managed_key] = (rk, norm)

                    matched_keys = []
                    matched_plex_paths = set()
                    for full_suf in expected_full_suffixes:
                        hit = by_managed_suffix.get(full_suf)
                        if hit:
                            matched_keys.append(hit[0])
                            matched_plex_paths.add(hit[1])

                    matched_in_plex = len(matched_keys)
                    _sync_state.message = f"等待 Plex 扫描入库 ({matched_in_plex}/{len(ready_files)})..."

                    if matched_in_plex >= len(ready_files) and len(ready_files) > 0:
                        break
                    scanning_now = await _is_plex_section_scanning(client, cfg)
                    if matched_in_plex > 0 and matched_in_plex == prev_matched and not scanning_now:
                        stable_rounds += 1
                        if stable_rounds >= 3:
                            break
                    else:
                        stable_rounds = 0
                    prev_matched = matched_in_plex
                    if asyncio.get_event_loop().time() >= deadline:
                        break

                if not matched_keys:
                    raise RuntimeError("Plex 未扫描到今日批次路径下的新音频，已保留旧歌单并跳过清理")

                plex_unscanned = len(ready_files) - matched_in_plex
                auto_partial_scan_ok = (
                    trigger == "scheduled"
                    and cfg.auto_allow_partial
                    and len(ready_files) > 0
                    and (matched_in_plex / len(ready_files)) >= MIN_AUTO_PARTIAL_RATIO
                )
                if plex_unscanned > 0 and not allow_partial and not auto_partial_scan_ok:
                    partial_scan_blocked = True
                    threshold_note = (
                        "（低于 80% 自动部分发布安全阈值）"
                        if trigger == "scheduled" and cfg.auto_allow_partial
                        else ""
                    )
                    raise RuntimeError(
                        f"Plex 扫描不完整（仅匹配今日批次 {matched_in_plex}/{len(ready_files)} 首，缺失 {plex_unscanned} 首）{threshold_note}，已保留旧歌单并跳过清理（如需发布已扫入歌曲请显式启用 allow_partial）"
                    )
                if plex_unscanned > 0 and auto_partial_scan_ok:
                    auto_partial_used = True

                # 6. Safely create/verify new managed Plex playlist BEFORE removing old managed playlist (P0, P1)
                _sync_state.stage = "updating_playlist"
                _sync_state.message = f"正在更新并校验 Plex 歌单「{cfg.playlist_name}」..."
                pl_res = await _update_plex_playlist(
                    client, cfg, machine_id, matched_keys, batch_date=batch_date
                )
                playlist_updated = bool(pl_res.get("playlist_updated"))
                effective_playlist_name = str(pl_res.get("playlist_name") or cfg.playlist_name)
                verified_in_playlist = int(pl_res.get("verified_in_playlist") or 0)
                old_playlist_deleted = bool(pl_res.get("old_playlist_deleted", True))
                pending_delete_ids = list(pl_res.get("pending_delete_ids") or [])
                delete_error = str(pl_res.get("delete_error") or "")
                reused_playlist = bool(pl_res.get("reused_playlist"))

                # 7. Cleanup old managed batches ONLY AFTER promotion, playlist verification, AND old playlist deletion ALL succeed!
                cleanup_skipped_reason = ""
                plex_trash_emptied = False
                plex_trash_error = ""
                if not old_playlist_deleted:
                    cleanup_skipped_reason = (
                        f"旧受管歌单（{', '.join(pending_delete_ids)}）删除失败（{delete_error}），"
                        "已保留旧暂存批次以保护旧歌单引用，重试同步将仅补完删除与清理"
                    )
                elif cfg.auto_cleanup:
                    if not promote_ok:
                        cleanup_skipped_reason = f"评分/留存异常（{promote_err}），已暂停清理旧暂存文件"
                    elif not playlist_updated:
                        cleanup_skipped_reason = "歌单未更新，已暂停清理旧暂存文件"
                    else:
                        _sync_state.stage = "cleaning"
                        _sync_state.message = "正在将往期未收藏的受管临时文件移入可恢复区..."
                        cleaned, removed_suffixes = _cleanup_old_staging_dirs_with_paths(
                            staging_root, keep_date=batch_date, exclude_paths=matched_plex_paths
                        )
                        trash_root = staging_root / STAGING_TRASH_DIR
                        trash_expired = _cleanup_expired_trash_dirs(
                            trash_root, retention_days=DEFAULT_TRASH_RETENTION_DAYS, ref_date_str=batch_date
                        )
                        if cleaned > 0 or trash_root.exists():
                            _ensure_trash_plexignore(trash_root)
                            if cfg.auto_empty_trash:
                                _sync_state.message = "正在等待 Plex 扫描完成并清空回收站残留..."
                                wait_sec = 3.0 if scan_wait_seconds >= 6 else 0.15
                                timeout_sec = max(30.0, float(scan_wait_seconds)) if scan_wait_seconds >= 6 else 1.5
                                plex_trash_emptied, plex_trash_error = await _refresh_and_empty_plex_trash(
                                    client,
                                    cfg,
                                    wait_seconds=wait_sec,
                                    removed_suffixes=removed_suffixes,
                                    keep_date=batch_date,
                                    timeout_seconds=timeout_sec,
                                )

                trash_empty_failed = bool(cfg.auto_empty_trash and plex_trash_error)
                partial_success = (not old_playlist_deleted) or (not promote_ok) or trash_empty_failed
                sync_ok = not partial_success

                counts_text = (
                    f"准备 {len(ready_files)}/{len(recs)} 首 · "
                    f"Plex 扫描 {matched_in_plex} 首 · "
                    f"已验证入列 {verified_in_playlist} 首"
                )
                details_parts = [f"新下载 {downloaded} · 复用 {reused + linked_local}"]
                if reused_playlist:
                    details_parts.append("复用已验证歌单")
                if failed:
                    details_parts.append(f"失败 {failed}")
                if plex_unscanned > 0:
                    details_parts.append(f"Plex 未扫入 {plex_unscanned}")
                if promoted:
                    details_parts.append(f"留存主库 {promoted}")
                if cleaned:
                    details_parts.append(f"移入回收区 {cleaned}")
                if cfg.auto_cleanup and trash_expired:
                    details_parts.append(f"过期清理回收区文件 {trash_expired}")
                if plex_trash_emptied:
                    details_parts.append("已清空 Plex 回收站")
                elif plex_trash_error:
                    details_parts.append(f"清空 Plex 回收站跳过/失败（{plex_trash_error}）")
                if cleanup_skipped_reason:
                    details_parts.append(cleanup_skipped_reason)

                status_prefix = "部分成功" if partial_success else "同步完成"
                summary_msg = f"{status_prefix}：歌单「{effective_playlist_name}」{counts_text}（{' · '.join(details_parts)}）"

                _sync_state.stage = "partial" if partial_success else "completed"
                _sync_state.error = (
                    cleanup_skipped_reason
                    or (f"清空 Plex 回收站跳过/失败：{plex_trash_error}" if trash_empty_failed else "")
                    or (promote_err if not promote_ok else "")
                ) if partial_success else ""
                _sync_state.message = summary_msg
                _sync_state.last_sync_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                _sync_state.last_batch_date = batch_date
                _sync_state.last_result = {
                    "ok": sync_ok,
                    "replacements": replacements,
                    "source_issues": health.reasons,
                    "kw_deprioritized": health.kw_last,
                    "run_id": run_id,
                    "partial_success": partial_success,
                    "partial_prepare_blocked": False,
                    "partial_scan_blocked": False,
                    "auto_partial_used": auto_partial_used,
                    "batch_date": batch_date,
                    "total": len(recs),
                    "prepared": len(ready_files),
                    "downloaded": downloaded,
                    "linked_local": linked_local,
                    "reused": reused,
                    "failed": failed,
                    "plex_unscanned": plex_unscanned,
                    "promoted": promoted,
                    "promote_ok": promote_ok,
                    "cleaned": cleaned,
                    "trash_expired": trash_expired,
                    "plex_trash_emptied": plex_trash_emptied,
                    "plex_trash_error": plex_trash_error,
                    "cleanup_skipped_reason": cleanup_skipped_reason,
                    "matched_in_plex": matched_in_plex,
                    "verified_in_playlist": verified_in_playlist,
                    "playlist_updated": playlist_updated,
                    "reused_playlist": reused_playlist,
                    "old_playlist_deleted": old_playlist_deleted,
                    "pending_delete_ids": pending_delete_ids,
                    "delete_error": delete_error,
                    "playlist_name": effective_playlist_name,
                }
                await _persist_last_sync_state()
                return _sync_state.last_result

        except Exception as exc:
            failed_stage = _sync_state.stage
            _sync_state.stage = "error"
            _sync_state.error = str(exc)
            _sync_state.message = f"同步失败：{exc}"
            _sync_state.last_sync_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _sync_state.last_batch_date = batch_date
            _sync_state.last_result = {
                "ok": False,
                "failed_stage": failed_stage,
                "replacements": replacements,
                "source_issues": health.reasons,
                "kw_deprioritized": health.kw_last,
                "run_id": run_id,
                "stage": _sync_state.stage,
                "error": str(exc),
                "batch_date": batch_date,
                "total": total_recs,
                "prepared": prepared_count,
                "downloaded": downloaded,
                "linked_local": linked_local,
                "reused": reused,
                "failed": failed,
                "plex_unscanned": plex_unscanned,
                "matched_in_plex": matched_in_plex,
                "verified_in_playlist": verified_in_playlist,
                "partial_prepare_blocked": partial_prepare_blocked,
                "partial_scan_blocked": partial_scan_blocked,
                "auto_partial_used": auto_partial_used,
                "auto_cleanup": cfg.auto_cleanup,
            }
            await _persist_last_sync_state()
            return dict(_sync_state.last_result)
        finally:
            _sync_state.running = False
