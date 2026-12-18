from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import httpx
from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from app.core.auth import get_setting_value
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.events import event_bus
from app.core.locks import reserve_target_path
from app.core.network import create_http_client
from app.models.db_models import DownloadTask, LibraryTrack, PendingFavorite
from app.models.schemas import DownloadCreateRequest
from app.providers.registry import registry
from app.services.library import register_downloaded_file
from app.services.lrclib import fetch_lrclib_lyric
from app.services.matcher import build_norm_key, evaluate_candidates, extract_version_tag
from app.services.tagger import (
    build_target_path,
    duration_tolerance_ms,
    verify_audio_file,
    write_audio_tags,
)

MAX_RETRIES = 2
LOSSLESS_FORMATS = {"flac", "wav", "ape", "alac"}

# Per-norm_key lock serializing Subsonic star/unstar intent with download completion commit (P1)
_favorite_locks: dict[str, asyncio.Lock] = {}


def get_favorite_lock(norm_key: str) -> asyncio.Lock:
    k = (norm_key or "").strip().lower()
    lock = _favorite_locks.get(k)
    if lock is None:
        lock = asyncio.Lock()
        _favorite_locks[k] = lock
    return lock


async def add_pending_favorite(session, norm_key: str) -> None:
    """Atomically insert a single per-track pending favorite row (conflict-free across concurrent tracks)."""
    nk = (norm_key or "").strip()
    if not nk:
        return
    await session.execute(
        sqlite_insert(PendingFavorite)
        .values(norm_key=nk, created_at=datetime.utcnow())
        .on_conflict_do_nothing(index_elements=["norm_key"])
    )


async def remove_pending_favorite(session, norm_key: str) -> bool:
    """Atomically remove a single per-track pending favorite row; returns True if a row existed."""
    nk = (norm_key or "").strip()
    if not nk:
        return False
    res = await session.execute(delete(PendingFavorite).where(PendingFavorite.norm_key == nk))
    return (res.rowcount or 0) > 0


async def load_pending_favorite_keys(session) -> set[str]:
    """Load all currently pending favorite norm_keys from the per-track table."""
    rows = (await session.execute(select(PendingFavorite.norm_key))).scalars().all()
    return {str(k) for k in rows if k}


def _parse_bitrate_kbps(bitrate_str: str) -> int:
    if not bitrate_str:
        return 0
    digits = "".join(ch for ch in str(bitrate_str) if ch.isdigit())
    return int(digits) if digits else 0


def _normalize_quality_code(audio_format: str, bitrate_str: str) -> str:
    fmt = (audio_format or "").lstrip(".").lower()
    if fmt in LOSSLESS_FORMATS:
        return "flac"
    kbps = _parse_bitrate_kbps(bitrate_str)
    if kbps >= 300:
        return "320k"
    if kbps > 0:
        return "128k"
    return "auto"


def compute_task_idem_key(
    title: str,
    artist: str,
    version_tag: str,
    quality: str,
    allow_fallback: bool,
    source: str,
    song_id: str,
) -> str:
    ver = extract_version_tag(title or "", version_tag or "")
    nk = build_norm_key(title or "", artist or "", ver)
    eff_q = quality or "auto"
    if allow_fallback:
        return f"{nk}|{eff_q}|fb"
    return f"{nk}|{eff_q}|strict|{source}:{song_id}"


def _non_colliding_path(base_path: Path) -> Path:
    """Never silently overwrite an existing audio file; pick a non-colliding sibling name."""
    if not base_path.exists():
        return base_path
    stem = base_path.stem
    suffix = base_path.suffix
    for i in range(2, 100):
        cand = base_path.with_name(f"{stem} ({i}){suffix}")
        if not cand.exists():
            return cand
    return base_path.with_name(f"{stem} ({uuid.uuid4().hex[:6]}){suffix}")


class DurationMismatchError(Exception):
    """Raised when a manual supplement file differs clearly from the task's expected duration."""

    def __init__(self, expected_duration_ms: int, actual_duration_ms: int, tolerance_ms: int):
        self.expected_duration_ms = expected_duration_ms
        self.actual_duration_ms = actual_duration_ms
        self.tolerance_ms = tolerance_ms
        super().__init__(
            f"音频时长与原曲差异较大（原曲 {expected_duration_ms // 1000}s / 实际 {actual_duration_ms // 1000}s），请确认后再入库"
        )


def task_to_dict(t: DownloadTask) -> dict[str, Any]:
    extra = json.loads(t.extra_json or "{}")
    return {
        "id": t.id,
        "origin_source": extra.get("origin_source") or t.source,
        "origin_song_id": extra.get("origin_song_id") or t.song_id,
        "source": t.source,
        "resolved_source": t.resolved_source or t.source,
        "song_id": t.song_id,
        "resolved_song_id": t.resolved_song_id or t.song_id,
        "title": t.title,
        "artist": t.artist,
        "album": t.album,
        "album_id": t.album_id,
        "version_tag": t.version_tag,
        "cover_url": t.cover_url,
        "duration_ms": t.duration_ms,
        "quality": t.quality,
        "actual_format": t.actual_format,
        "actual_bitrate": t.actual_bitrate,
        "status": t.status,
        "stage": t.stage,
        "progress": t.progress,
        "speed_bps": t.speed_bps,
        "downloaded_bytes": t.downloaded_bytes,
        "total_bytes": t.total_bytes,
        "file_path": t.file_path,
        "file_size": t.file_size,
        "message": t.message,
        "retry_count": t.retry_count,
        "candidates": json.loads(t.candidates_json or "[]"),
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
    }


class DownloadManager:
    """Single-scheduler async download manager with atomic writes, verification, and SSE events."""

    def __init__(self) -> None:
        self._running = False
        self._worker_task: Optional[asyncio.Task] = None
        self._active_tasks: dict[int, asyncio.Task] = {}
        self._paused_ids: set[int] = set()
        self._current_speeds: dict[int, int] = {}
        self._enqueue_locks: dict[str, asyncio.Lock] = {}
        self._fulfill_locks: dict[int, asyncio.Lock] = {}
        self._fulfill_inflight: dict[int, tuple[str, asyncio.Task]] = {}

    def _get_enqueue_lock(self, key: str) -> asyncio.Lock:
        lock = self._enqueue_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._enqueue_locks[key] = lock
        return lock

    def _get_fulfill_lock(self, task_id: int) -> asyncio.Lock:
        lock = self._fulfill_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._fulfill_locks[task_id] = lock
        return lock

    @property
    def total_speed_bps(self) -> int:
        return sum(self._current_speeds.values())

    async def start(self) -> None:
        if self._running:
            return
        # Reset any orphaned downloading/tagging tasks from unexpected container restart
        async with AsyncSessionLocal() as session:
            rows = (
                await session.execute(
                    select(DownloadTask).where(DownloadTask.status.in_(["downloading", "tagging"]))
                )
            ).scalars().all()
            for r in rows:
                r.status = "waiting"
                r.stage = "服务重启后重新排队"
                r.speed_bps = 0
            await session.commit()

        self._running = True
        self._worker_task = asyncio.create_task(self._scheduler_loop())

    async def stop(self) -> None:
        self._running = False
        if self._worker_task:
            self._worker_task.cancel()
        for t in list(self._active_tasks.values()):
            t.cancel()
        self._active_tasks.clear()

    async def enqueue(self, req: DownloadCreateRequest) -> tuple[DownloadTask, bool]:
        """Enqueue a track idempotently with per-key lock + DB unique index; includes source+song_id when allow_fallback=False (#02, #06)."""
        version_tag = extract_version_tag(req.title, req.version_tag)
        nk = build_norm_key(req.title, req.artist, version_tag)

        async with AsyncSessionLocal() as session:
            eff_quality = req.quality if req.quality is not None else await get_setting_value(session, "download.default_quality", "auto")
            if req.allow_fallback is not None:
                eff_fallback = req.allow_fallback
            else:
                eff_fallback = (await get_setting_value(session, "download.allow_fallback", "true")) == "true"

        eff_q = eff_quality or "auto"
        # Include platform + song_id when allow_fallback=False so different platforms never collide (#02)
        if eff_fallback:
            idem_key = f"{nk}|{eff_q}|fb"
        else:
            idem_key = f"{nk}|{eff_q}|strict|{req.source}:{req.song_id}"

        async with self._get_enqueue_lock(idem_key):
            async with AsyncSessionLocal() as session:
                existing = (
                    await session.execute(
                        select(DownloadTask).where(
                            DownloadTask.idempotency_key == idem_key,
                            DownloadTask.status.in_(["waiting", "downloading", "tagging", "paused"]),
                        )
                    )
                ).scalars().first()
                if existing:
                    return existing, False

                task = DownloadTask(
                    idempotency_key=idem_key,
                    source=req.source,
                    song_id=req.song_id,
                    title=req.title,
                    artist=req.artist,
                    album=req.album,
                    album_id=req.album_id,
                    version_tag=version_tag,
                    cover_url=req.cover_url,
                    duration_ms=req.duration_ms,
                    quality=eff_q,
                    allow_fallback=eff_fallback,
                    status="waiting",
                    stage="等待调度",
                    extra_json=json.dumps(req.extra or {}, ensure_ascii=False),
                )
                session.add(task)
                try:
                    await session.commit()
                    await session.refresh(task)
                except IntegrityError:
                    await session.rollback()
                    existing2 = (
                        await session.execute(
                            select(DownloadTask).where(
                                DownloadTask.idempotency_key == idem_key,
                                DownloadTask.status.in_(["waiting", "downloading", "tagging", "paused"]),
                            )
                        )
                    ).scalars().first()
                    if existing2:
                        return existing2, False
                    raise
                event_bus.publish("task_update", task_to_dict(task))
                return task, True

    async def pause_task(self, task_id: int) -> Optional[dict]:
        self._paused_ids.add(task_id)
        running = self._active_tasks.get(task_id)
        if running and not running.done():
            running.cancel()
        inflight = self._fulfill_inflight.get(task_id)
        if inflight and not inflight[1].done():
            inflight[1].cancel()
        async with AsyncSessionLocal() as session:
            task = await session.get(DownloadTask, task_id)
            if not task:
                return None
            if task.status in ("waiting", "downloading"):
                task.status = "paused"
                task.stage = "已暂停"
                task.speed_bps = 0
                await session.commit()
                d = task_to_dict(task)
                event_bus.publish("task_update", d)
                return d
            return task_to_dict(task)

    async def resume_task(self, task_id: int, force_source: Optional[str] = None) -> Optional[dict]:
        """
        Retry/resume task. When force_source differs from task.source (#09):
        - NEVER reuse original platform's song_id on the new source!
        - Search force_source using original metadata and evaluate_candidates.
        - Update (source, song_id) as a pair only on verified match; ambiguous -> needs_review; missing -> keep original & report.
        """
        self._paused_ids.discard(task_id)
        async with AsyncSessionLocal() as session:
            task = await session.get(DownloadTask, task_id)
            if not task:
                return None

            if force_source and force_source != task.source:
                target_provider = registry.get(force_source)
                if not target_provider or not registry.is_enabled(force_source):
                    task.message = f"目标音源 {force_source} 未启用"
                    await session.commit()
                    d = task_to_dict(task)
                    event_bus.publish("task_update", d)
                    return d

                query = f"{task.title} {task.artist.split('&')[0].strip()}".strip()
                try:
                    found, _ = await target_provider.search_songs(query, page=1, page_size=6)
                except Exception as exc:
                    task.message = f"在 {target_provider.display_name} 检索失败: {exc}"
                    await session.commit()
                    d = task_to_dict(task)
                    event_bus.publish("task_update", d)
                    return d

                decision = evaluate_candidates(
                    orig_title=task.title,
                    orig_artist=task.artist,
                    orig_album=task.album,
                    orig_duration_ms=task.duration_ms,
                    orig_version_tag=task.version_tag,
                    raw_candidates=[s for s in found if not s.is_trial_only],
                    requested_quality=task.quality,
                )

                if decision.status == "auto_ready" and decision.selected:
                    alt = decision.selected.track
                    # Preserve original source & song_id before switching source (#03)
                    extra = json.loads(task.extra_json or "{}")
                    if not extra.get("origin_source"):
                        extra["origin_source"] = task.source
                    if not extra.get("origin_song_id"):
                        extra["origin_song_id"] = task.song_id
                    task.extra_json = json.dumps(extra, ensure_ascii=False)

                    new_ver = "" if alt.version_tag in ("录音室版", "原版") else alt.version_tag
                    new_key = compute_task_idem_key(
                        task.title, task.artist, new_ver or task.version_tag,
                        task.quality, bool(task.allow_fallback), alt.source, alt.song_id,
                    )
                    conflict = (
                        await session.execute(
                            select(DownloadTask).where(
                                DownloadTask.id != task.id,
                                DownloadTask.idempotency_key == new_key,
                                DownloadTask.status.in_(["waiting", "downloading", "tagging", "paused"]),
                            )
                        )
                    ).scalars().first()
                    if conflict:
                        d = task_to_dict(conflict)
                        d["conflict_reused"] = True
                        return d

                    task.source = alt.source
                    task.song_id = alt.song_id
                    task.resolved_source = ""
                    task.resolved_song_id = ""
                    task.idempotency_key = new_key
                    task.candidates_json = "[]"
                    task.status = "waiting"
                    task.stage = f"已切换至 {target_provider.display_name} 排队"
                    task.message = ""
                    task.retry_count = 0
                elif decision.status == "needs_review" and decision.candidates:
                    task.status = "needs_review"
                    task.stage = f"{target_provider.display_name} 待核对版本"
                    task.message = f"换源核对：{decision.reason}"
                    task.candidates_json = json.dumps([c.to_dict() for c in decision.candidates], ensure_ascii=False)
                else:
                    task.message = f"在 {target_provider.display_name} 未找到匹配的候选歌曲（保留原任务）"
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    existing = (
                        await session.execute(
                            select(DownloadTask).where(
                                DownloadTask.idempotency_key == task.idempotency_key,
                                DownloadTask.status.in_(["waiting", "downloading", "tagging", "paused"]),
                            )
                        )
                    ).scalars().first()
                    if existing:
                        d = task_to_dict(existing)
                        d["conflict_reused"] = True
                        return d
                    raise
                d = task_to_dict(task)
                event_bus.publish("task_update", d)
                return d

            new_key = compute_task_idem_key(
                task.title, task.artist, task.version_tag,
                task.quality, bool(task.allow_fallback), task.source, task.song_id,
            )
            conflict = (
                await session.execute(
                    select(DownloadTask).where(
                        DownloadTask.id != task.id,
                        DownloadTask.idempotency_key == new_key,
                        DownloadTask.status.in_(["waiting", "downloading", "tagging", "paused"]),
                    )
                )
            ).scalars().first()
            if conflict:
                d = task_to_dict(conflict)
                d["conflict_reused"] = True
                return d

            task.idempotency_key = new_key
            task.status = "waiting"
            task.stage = "重新排队"
            task.message = ""
            task.retry_count = 0
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                existing = (
                    await session.execute(
                        select(DownloadTask).where(
                            DownloadTask.idempotency_key == new_key,
                            DownloadTask.status.in_(["waiting", "downloading", "tagging", "paused"]),
                        )
                    )
                ).scalars().first()
                if existing:
                    d = task_to_dict(existing)
                    d["conflict_reused"] = True
                    return d
                raise
            d = task_to_dict(task)
            event_bus.publish("task_update", d)
            return d

    async def retry_lyric_only(self, task_id: int) -> Optional[dict]:
        """Retry fetching & writing .lrc only without re-downloading audio (§5.3 / §8.1)."""
        async with AsyncSessionLocal() as session:
            task = await session.get(DownloadTask, task_id)
            if not task or not task.file_path:
                return None
            audio_path = Path(settings.music_dir) / task.file_path
            if not audio_path.exists():
                return None

            lrc_path = audio_path.with_suffix(".lrc")
            # Protect existing non-empty manual .lrc before querying any remote source
            if lrc_path.exists() and lrc_path.stat().st_size > 0:
                task.status = "completed"
                task.stage = "已完成"
                task.message = "已保留现有本地歌词文件"
                await session.commit()
                await register_downloaded_file(audio_path, task.resolved_source or task.source, task.resolved_song_id or task.song_id)
                d = task_to_dict(task)
                event_bus.publish("task_update", d)
                return d

            src_name = task.resolved_source or task.source
            provider = registry.get(src_name) if registry.is_enabled(src_name) else None
            lrc = ""
            if provider:
                try:
                    lrc = await provider.get_lyric(task.resolved_song_id or task.song_id)
                except Exception:
                    lrc = ""
            if not lrc and registry.is_enabled("kw"):
                # Verified Kuwo fallback only — never blindly grab songs[0]
                kw = registry.get("kw")
                if kw:
                    try:
                        songs, _ = await kw.search_songs(f"{task.title} {task.artist}", page=1, page_size=5)
                        clean_ver = "" if task.version_tag in ("录音室版", "原版") else task.version_tag
                        dec = evaluate_candidates(
                            orig_title=task.title,
                            orig_artist=task.artist,
                            orig_album=task.album,
                            orig_duration_ms=task.duration_ms,
                            orig_version_tag=clean_ver,
                            raw_candidates=songs,
                            requested_quality="auto",
                        )
                        if dec.status == "auto_ready" and dec.selected:
                            lrc = await kw.get_lyric(dec.selected.track.song_id)
                    except Exception:
                        lrc = ""
            if not lrc:
                # Global LRCLIB fallback for overseas/foreign tracks
                lrc = await fetch_lrclib_lyric(
                    task.title, task.artist, task.album, task.duration_ms, task.version_tag
                )
            if lrc:
                async with reserve_target_path(lrc_path):
                    if not (lrc_path.exists() and lrc_path.stat().st_size > 0):
                        lrc_path.write_text(lrc, encoding="utf-8")
                        task.message = "歌词补全成功"
                    else:
                        task.message = "已保留现有本地歌词文件"
                task.status = "completed"
                task.stage = "已完成"
                await session.commit()
                await register_downloaded_file(audio_path, task.resolved_source or task.source, task.resolved_song_id or task.song_id)
            else:
                task.message = "仍未找到匹配歌词"
                await session.commit()
            d = task_to_dict(task)
            event_bus.publish("task_update", d)
            return d

    async def _run_exclusive_fulfill(self, task_id: int, fingerprint: str, coro_factory) -> dict[str, Any]:
        """Per-task exclusive fulfill coordinator: reuses identical in-flight request, rejects conflicting concurrent requests (#06)."""
        inflight = self._fulfill_inflight.get(task_id)
        if inflight and not inflight[1].done():
            if inflight[0] == fingerprint:
                return await asyncio.shield(inflight[1])
            raise ValueError("该任务当前已有另一项补档操作正在进行，请等待完成后再试")

        runner = asyncio.create_task(coro_factory())
        self._fulfill_inflight[task_id] = (fingerprint, runner)
        try:
            return await asyncio.shield(runner)
        finally:
            cur = self._fulfill_inflight.get(task_id)
            if cur and cur[1] is runner and runner.done():
                self._fulfill_inflight.pop(task_id, None)

    async def fulfill_from_url(
        self,
        task_id: int,
        media_url: str,
        confirm_duration: bool = False,
    ) -> dict[str, Any]:
        """Deduplicated, pause-aware, atomic URL audio extraction & library registration (#03, #04, #05, #06)."""
        fp = f"url|{media_url.strip()}|{bool(confirm_duration)}"
        return await self._run_exclusive_fulfill(
            task_id,
            fp,
            lambda: self._fulfill_from_url_impl(task_id, media_url, confirm_duration=confirm_duration),
        )

    async def _fulfill_from_url_impl(
        self,
        task_id: int,
        media_url: str,
        confirm_duration: bool = False,
    ) -> dict[str, Any]:
        """Extract pure audio from a user-supplied Bilibili / YouTube / SoundCloud URL via yt-dlp and tag with task metadata."""
        self._paused_ids.discard(task_id)
        async with AsyncSessionLocal() as session:
            task = await session.get(DownloadTask, task_id)
            if not task:
                raise KeyError("任务不存在")
            template = await get_setting_value(session, "download.file_template", "${artist}/${album}/${title}")
            dl_lyric = (await get_setting_value(session, "download.lyric", "true")) == "true"
            embed_lyric = (await get_setting_value(session, "download.embed_lyric", "true")) == "true"
            prev_state = {
                "status": task.status,
                "stage": task.stage,
                "message": task.message,
                "progress": task.progress,
                "downloaded_bytes": task.downloaded_bytes,
                "total_bytes": task.total_bytes,
                "file_path": task.file_path,
                "file_size": task.file_size,
                "resolved_source": task.resolved_source,
                "actual_format": task.actual_format,
                "actual_bitrate": task.actual_bitrate,
            }
            task.status = "downloading"
            task.stage = "正在解析链接音频流..."
            task.progress = 0
            task.downloaded_bytes = 0
            task.total_bytes = 0
            task.speed_bps = 0
            task.message = ""
            await session.commit()
            event_bus.publish("task_update", task_to_dict(task))

        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
        from app.core.network import get_overseas_proxy_info, is_overseas_url

        # Strip YouTube playlist/radio mix params (&list=RD...) so yt-dlp extracts only the single video
        clean_url = media_url.strip()
        try:
            sp = urlsplit(clean_url)
            if "youtube.com" in sp.netloc.lower() and sp.path.rstrip("/") == "/watch":
                qparams = dict(parse_qsl(sp.query, keep_blank_values=True))
                if "v" in qparams:
                    clean_url = urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode({"v": qparams["v"]}), ""))
        except Exception:
            pass

        part_path: Optional[Path] = None
        try:
            ov = is_overseas_url(clean_url)
            pinfo = await get_overseas_proxy_info() if ov else {"mode": "inherit", "effective_url": ""}
            proxy = pinfo["effective_url"]
            direct = ov and pinfo["mode"] == "direct"

            def _extract():
                import yt_dlp

                opts: dict[str, Any] = {
                    "quiet": True,
                    "no_warnings": True,
                    "skip_download": True,
                    "noplaylist": True,
                    "playlist_items": "1",
                    "format": "bestaudio[ext=m4a][vcodec=none]/bestaudio[ext=mp3][vcodec=none]/bestaudio[vcodec=none]/bestaudio",
                    "socket_timeout": 15,
                    "extractor_retries": 1,
                }
                if direct:
                    opts["proxy"] = ""
                elif proxy:
                    opts["proxy"] = proxy
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(clean_url, download=False)

            try:
                info = await asyncio.wait_for(asyncio.to_thread(_extract), timeout=45.0)
            except asyncio.TimeoutError:
                raise ValueError("解析链接超时（45秒），请检查海外代理配置或链接是否可访问")

            if isinstance(info, dict) and not info.get("url") and info.get("entries"):
                entries = [e for e in info["entries"] if isinstance(e, dict)]
                info = entries[0] if entries else None

            if not info or not info.get("url"):
                raise ValueError("未能从该链接提取到有效音频流，请检查链接是否公开有效")

            ext = str(info.get("ext") or "m4a").lower()
            if ext not in ("m4a", "mp3", "flac", "ogg", "opus", "wav"):
                ext = "m4a"
            headers = dict(info.get("http_headers") or {})

            async with AsyncSessionLocal() as session:
                task = await session.get(DownloadTask, task_id)
                if not task:
                    raise KeyError("任务不存在")
                task.stage = "正在下载音频..."
                await session.commit()
                event_bus.publish("task_update", task_to_dict(task))

                target_path = build_target_path(
                    settings.music_dir,
                    title=task.title,
                    artist=task.artist,
                    album=task.album,
                    ext=ext,
                    template=template,
                    version_tag=task.version_tag,
                )
                target_path.parent.mkdir(parents=True, exist_ok=True)
                uid = uuid.uuid4().hex[:8]
                part_path = target_path.with_name(f".{target_path.stem}.{uid}.part")

                downloaded = 0
                total = 0
                last_emit = time.monotonic()
                last_bytes = 0

                async with await create_http_client(
                    overseas=ov,
                    url_hint=str(info["url"]),
                    timeout=httpx.Timeout(20.0, read=120.0),
                    headers=headers,
                ) as client:
                    async with client.stream("GET", str(info["url"])) as resp:
                        resp.raise_for_status()
                        total = int(resp.headers.get("content-length") or 0)
                        task.total_bytes = total
                        with open(part_path, "wb") as f:
                            async for chunk in resp.aiter_bytes(65536):
                                if task_id in self._paused_ids:
                                    raise asyncio.CancelledError()
                                f.write(chunk)
                                downloaded += len(chunk)
                                now = time.monotonic()
                                if now - last_emit >= 0.35:
                                    dt = max(0.05, now - last_emit)
                                    speed = int((downloaded - last_bytes) / dt)
                                    pct = min(99, int(downloaded * 100 / total)) if total > 0 else 50
                                    task.progress = pct
                                    task.downloaded_bytes = downloaded
                                    task.speed_bps = speed
                                    event_bus.publish("task_progress", task_to_dict(task))
                                    last_emit = now
                                    last_bytes = downloaded

                if task_id in self._paused_ids:
                    raise asyncio.CancelledError()

                task.progress = 100
                task.downloaded_bytes = downloaded
                task.speed_bps = 0
                task.stage = "校验音频与写入标签..."
                await session.commit()
                event_bus.publish("task_update", task_to_dict(task))

                # Verify readable & intact audio first, then compare with original duration (#P1-01).
                ok, vinfo = await asyncio.to_thread(verify_audio_file, part_path, 0, "", 0)
                if not ok:
                    part_path.unlink(missing_ok=True)
                    raise ValueError(f"音频文件校验失败：{vinfo.get('reason')}")

                actual_duration_ms = int(vinfo.get("duration_ms") or 0)
                duration_note = ""
                if task.duration_ms > 0 and actual_duration_ms > 0:
                    tolerance_ms = duration_tolerance_ms(task.duration_ms)
                    if abs(actual_duration_ms - task.duration_ms) > tolerance_ms:
                        if not confirm_duration:
                            part_path.unlink(missing_ok=True)
                            raise DurationMismatchError(task.duration_ms, actual_duration_ms, tolerance_ms)
                        duration_note = (
                            f"已确认时长差异（原曲 {task.duration_ms // 1000}s / 实际 {actual_duration_ms // 1000}s）"
                        )

                real_fmt = str(vinfo.get("format") or ext).lower()
                desired_path = target_path.with_suffix(f".{real_fmt}") if real_fmt else target_path

                cover_bytes: Optional[bytes] = None
                if task.cover_url:
                    try:
                        async with await create_http_client(url_hint=task.cover_url, timeout=10.0) as client:
                            cr = await client.get(task.cover_url)
                            if cr.status_code == 200 and len(cr.content) > 1000:
                                cover_bytes = cr.content
                    except Exception:
                        pass

                lyric_text = ""
                if dl_lyric:
                    lyric_text = await fetch_lrclib_lyric(
                        task.title, task.artist, task.album, task.duration_ms, task.version_tag
                    )

                # Lock the TRUE final path and never silently overwrite an existing file
                async with reserve_target_path(desired_path):
                    if task_id in self._paused_ids:
                        raise asyncio.CancelledError()
                    final_path = _non_colliding_path(desired_path)
                    tagged_tmp = final_path.with_name(f".{final_path.stem}.{uid}.tmp{final_path.suffix}")
                    os.replace(part_path, tagged_tmp)
                    part_path = tagged_tmp
                    try:
                        await asyncio.to_thread(
                            write_audio_tags,
                            tagged_tmp,
                            title=task.title,
                            artist=task.artist,
                            album=task.album,
                            cover_bytes=cover_bytes,
                            lyric_text=lyric_text if embed_lyric else "",
                        )
                    except Exception:
                        pass

                    if task_id in self._paused_ids:
                        raise asyncio.CancelledError()

                    os.replace(tagged_tmp, final_path)
                    part_path = None
                    created_lrc: Optional[Path] = None
                    try:
                        if dl_lyric and lyric_text:
                            lrc_target = final_path.with_suffix(".lrc")
                            if not (lrc_target.exists() and lrc_target.stat().st_size > 0):
                                lrc_target.write_text(lyric_text, encoding="utf-8")
                                created_lrc = lrc_target

                        # Register in library IN THE SAME DB TRANSACTION as task=completed (#05)
                        await register_downloaded_file(final_path, "custom_url", task.song_id, session=session)

                        task.resolved_source = "custom_url"
                        task.actual_format = real_fmt
                        task.actual_bitrate = f"{vinfo.get('bitrate_kbps', 0)}k" if vinfo.get("bitrate_kbps") else ""
                        task.file_path = final_path.relative_to(Path(settings.music_dir)).as_posix()
                        task.file_size = final_path.stat().st_size
                        task.progress = 100
                        task.status = "completed"
                        task.stage = "已从自定义链接补充入库"
                        task.message = duration_note
                        await session.commit()
                    except BaseException:
                        await session.rollback()
                        final_path.unlink(missing_ok=True)
                        if created_lrc and created_lrc.exists():
                            created_lrc.unlink(missing_ok=True)
                        raise
                    d = task_to_dict(task)
                    event_bus.publish("task_update", d)
                    return d
        except asyncio.CancelledError:
            if part_path and part_path.exists():
                part_path.unlink(missing_ok=True)
            async with AsyncSessionLocal() as session:
                task = await session.get(DownloadTask, task_id)
                if task:
                    task.status = "paused"
                    task.stage = "已暂停"
                    task.progress = 0
                    task.downloaded_bytes = 0
                    task.file_path = ""
                    task.file_size = 0
                    task.speed_bps = 0
                    await session.commit()
                    d = task_to_dict(task)
                    event_bus.publish("task_update", d)
                    return d
            raise
        except Exception:
            if part_path and part_path.exists():
                part_path.unlink(missing_ok=True)
            async with AsyncSessionLocal() as session:
                task = await session.get(DownloadTask, task_id)
                if task:
                    for k, v in prev_state.items():
                        setattr(task, k, v)
                    task.speed_bps = 0
                    await session.commit()
                    event_bus.publish("task_update", task_to_dict(task))
            raise

    async def fulfill_from_upload(
        self,
        task_id: int,
        filename: str,
        content: bytes,
        confirm_duration: bool = False,
    ) -> dict[str, Any]:
        """Deduplicated, exclusive, single-TX upload fulfillment (#05, #06)."""
        digest = hashlib.sha256(content).hexdigest()
        fp = f"upload|{digest}|{bool(confirm_duration)}"
        return await self._run_exclusive_fulfill(
            task_id,
            fp,
            lambda: self._fulfill_from_upload_impl(task_id, filename, content, confirm_duration=confirm_duration),
        )

    async def _fulfill_from_upload_impl(
        self,
        task_id: int,
        filename: str,
        content: bytes,
        confirm_duration: bool = False,
    ) -> dict[str, Any]:
        """Save user-uploaded local audio file for a failed task, tag it with task metadata, and index into library."""
        ext = Path(filename).suffix.lstrip(".").lower() or "mp3"
        async with AsyncSessionLocal() as session:
            task = await session.get(DownloadTask, task_id)
            if not task:
                raise KeyError("任务不存在")
            if task.status == "completed" and task.file_path:
                raise ValueError("该任务已入库完成，无需重复补档")
            template = await get_setting_value(session, "download.file_template", "${artist}/${album}/${title}")
            dl_lyric = (await get_setting_value(session, "download.lyric", "true")) == "true"
            embed_lyric = (await get_setting_value(session, "download.embed_lyric", "true")) == "true"

            target_path = build_target_path(
                settings.music_dir,
                title=task.title,
                artist=task.artist,
                album=task.album,
                ext=ext,
                template=template,
                version_tag=task.version_tag,
            )
            target_path.parent.mkdir(parents=True, exist_ok=True)
            uid = uuid.uuid4().hex[:8]
            part_path = target_path.with_name(f".{target_path.stem}.{uid}.part")

            tmp_file: Optional[Path] = part_path
            try:
                part_path.write_bytes(content)
                ok, vinfo = await asyncio.to_thread(verify_audio_file, part_path, 0, "", 0)
                if not ok:
                    raise ValueError(f"上传的音频文件无效：{vinfo.get('reason')}")

                actual_duration_ms = int(vinfo.get("duration_ms") or 0)
                duration_note = ""
                if task.duration_ms > 0 and actual_duration_ms > 0:
                    tolerance_ms = duration_tolerance_ms(task.duration_ms)
                    if abs(actual_duration_ms - task.duration_ms) > tolerance_ms:
                        if not confirm_duration:
                            raise DurationMismatchError(task.duration_ms, actual_duration_ms, tolerance_ms)
                        duration_note = (
                            f"已确认时长差异（原曲 {task.duration_ms // 1000}s / 实际 {actual_duration_ms // 1000}s）"
                        )

                real_fmt = str(vinfo.get("format") or ext).lower()
                desired_path = target_path.with_suffix(f".{real_fmt}") if real_fmt else target_path

                cover_bytes: Optional[bytes] = None
                if task.cover_url:
                    try:
                        async with await create_http_client(url_hint=task.cover_url, timeout=10.0) as client:
                            cr = await client.get(task.cover_url)
                            if cr.status_code == 200 and len(cr.content) > 1000:
                                cover_bytes = cr.content
                    except Exception:
                        pass

                lyric_text = ""
                if dl_lyric:
                    lyric_text = await fetch_lrclib_lyric(
                        task.title, task.artist, task.album, task.duration_ms, task.version_tag
                    )

                # Lock the TRUE final path and never silently overwrite an existing file
                async with reserve_target_path(desired_path):
                    final_path = _non_colliding_path(desired_path)
                    tagged_tmp = final_path.with_name(f".{final_path.stem}.{uid}.tmp{final_path.suffix}")
                    os.replace(part_path, tagged_tmp)
                    tmp_file = tagged_tmp
                    try:
                        await asyncio.to_thread(
                            write_audio_tags,
                            tagged_tmp,
                            title=task.title,
                            artist=task.artist,
                            album=task.album,
                            cover_bytes=cover_bytes,
                            lyric_text=lyric_text if embed_lyric else "",
                        )
                    except Exception:
                        pass

                    os.replace(tagged_tmp, final_path)
                    tmp_file = None
                    created_lrc: Optional[Path] = None
                    try:
                        if dl_lyric and lyric_text:
                            lrc_target = final_path.with_suffix(".lrc")
                            if not (lrc_target.exists() and lrc_target.stat().st_size > 0):
                                lrc_target.write_text(lyric_text, encoding="utf-8")
                                created_lrc = lrc_target

                        # Register in library IN THE SAME DB TRANSACTION as task=completed (#05)
                        await register_downloaded_file(final_path, "upload", task.song_id, session=session)

                        task.resolved_source = "upload"
                        task.actual_format = real_fmt
                        task.actual_bitrate = f"{vinfo.get('bitrate_kbps', 0)}k" if vinfo.get("bitrate_kbps") else ""
                        task.file_path = final_path.relative_to(Path(settings.music_dir)).as_posix()
                        task.file_size = final_path.stat().st_size
                        task.progress = 100
                        task.status = "completed"
                        task.stage = "已手动上传入库"
                        task.message = duration_note
                        await session.commit()
                    except BaseException:
                        await session.rollback()
                        final_path.unlink(missing_ok=True)
                        if created_lrc and created_lrc.exists():
                            created_lrc.unlink(missing_ok=True)
                        raise
                    d = task_to_dict(task)
                    event_bus.publish("task_update", d)
                    return d
            except Exception:
                if tmp_file and tmp_file.exists():
                    tmp_file.unlink(missing_ok=True)
                raise

    async def _scheduler_loop(self) -> None:
        while self._running:
            try:
                async with AsyncSessionLocal() as session:
                    conc_str = await get_setting_value(session, "download.concurrency", "3")
                    concurrency = max(1, min(8, int(conc_str or "3")))

                    # Clean finished active handles
                    for tid in [k for k, v in self._active_tasks.items() if v.done()]:
                        self._active_tasks.pop(tid, None)
                        self._current_speeds.pop(tid, None)

                    slots = concurrency - len(self._active_tasks)
                    if slots > 0:
                        waiting = (
                            await session.execute(
                                select(DownloadTask)
                                .where(DownloadTask.status == "waiting")
                                .order_by(DownloadTask.created_at.asc())
                                .limit(slots)
                            )
                        ).scalars().all()
                        for task in waiting:
                            if task.id in self._active_tasks or task.id in self._paused_ids:
                                continue
                            task.status = "downloading"
                            task.stage = "正在解析下载链接..."
                            await session.commit()
                            event_bus.publish("task_update", task_to_dict(task))
                            self._active_tasks[task.id] = asyncio.create_task(self._execute_task(task.id))
            except asyncio.CancelledError:
                break
            except Exception:
                pass
            await asyncio.sleep(0.8)

    async def _resolve_stream(self, task: DownloadTask) -> tuple[Optional[Any], str, Optional[list[dict]]]:
        """Resolve stream URL from primary source, or version-verified cross-source fallback."""
        primary = registry.get(task.source)
        if primary and registry.is_enabled(task.source):
            try:
                st = await primary.get_stream_url(task.song_id, task.quality)
                if st and st.url and not st.is_trial:
                    st_fmt = (st.audio_format or "").lstrip(".").lower()
                    st_kbps = _parse_bitrate_kbps(st.bitrate)
                    # Check quality downgrade if user explicitly requested FLAC or 320k (strict >= 300k for 320k)
                    if task.quality == "flac" and st_fmt not in LOSSLESS_FORMATS:
                        if not task.allow_fallback:
                            return None, "原源无 FLAC 无损版本（已禁用自动换源）", None
                    elif task.quality == "320k" and st_fmt not in LOSSLESS_FORMATS and 0 < st_kbps < 300:
                        if not task.allow_fallback:
                            return None, f"原源仅提供 {st_fmt.upper()} {st.bitrate}（低于指定的 320K，且已禁用自动换源）", None
                    else:
                        return st, "", None
            except Exception:
                pass

        if not task.allow_fallback:
            return None, "主源无法获取完整下载链接", None

        # Cross-source fallback with strict §3.3 version check (prefer Kuwo first, skip trial-only)
        query = f"{task.title} {task.artist.split('&')[0].strip()}".strip()
        gathered = []
        for pname in registry.priority_order:
            if pname == task.source or not registry.is_enabled(pname):
                continue
            if pname == "qqvip" and not registry.qqvip.has_valid_cookie():
                continue
            p = registry.get(pname)
            if not p:
                continue
            try:
                songs, _ = await p.search_songs(query, page=1, page_size=5)
                gathered.extend([s for s in songs if not s.is_trial_only])
            except Exception:
                continue

        # Treat "录音室版" as canonical empty version tag
        clean_ver = "" if task.version_tag in ("录音室版", "原版") else task.version_tag
        decision = evaluate_candidates(
            orig_title=task.title,
            orig_artist=task.artist,
            orig_album=task.album,
            orig_duration_ms=task.duration_ms,
            orig_version_tag=clean_ver,
            raw_candidates=gathered,
            requested_quality=task.quality,
        )

        # Try auto-selected & all other strict-matching candidates in ranked order (#08)
        if decision.status == "auto_ready" and decision.candidates:
            orig_ver = extract_version_tag(task.title, clean_ver)
            downgraded_cands: list[dict] = []
            downgrade_msg = ""
            for cand in decision.candidates:
                if not (
                    cand.title_exact
                    and cand.artist_exact
                    and cand.version_tag.lower() == orig_ver.lower()
                    and cand.both_durations_known
                    and cand.duration_diff_ms <= 3000
                    and not cand.track.is_trial_only
                ):
                    continue
                alt_track = cand.track
                alt_provider = registry.get(alt_track.source)
                if not alt_provider:
                    continue
                try:
                    st = await alt_provider.get_stream_url(alt_track.song_id, cand.chosen_quality)
                except Exception:
                    continue
                if not st or not st.url or st.is_trial:
                    continue
                st_fmt = (st.audio_format or "").lstrip(".").lower()
                st_kbps = _parse_bitrate_kbps(st.bitrate)
                if task.quality == "flac" and st_fmt not in LOSSLESS_FORMATS:
                    cand_dict = cand.to_dict()
                    cand_dict["chosen_quality"] = _normalize_quality_code(st_fmt, st.bitrate)
                    cand_dict["diff_summary"] = f"实际直链仅 {st_fmt.upper()} {st.bitrate}（非 FLAC），请确认降质"
                    downgraded_cands.append(cand_dict)
                    downgrade_msg = downgrade_msg or "跨源直链非 FLAC 无损，需确认降质"
                    continue
                if task.quality == "320k" and st_fmt not in LOSSLESS_FORMATS and 0 < st_kbps < 300:
                    cand_dict = cand.to_dict()
                    cand_dict["chosen_quality"] = _normalize_quality_code(st_fmt, st.bitrate)
                    cand_dict["diff_summary"] = f"实际直链仅 {st_fmt.upper()} {st.bitrate}（低于 320K），请确认降质"
                    downgraded_cands.append(cand_dict)
                    downgrade_msg = downgrade_msg or "跨源直链低于 320K，需确认降质"
                    continue
                return st, f"已跨源匹配 {alt_provider.display_name}", None
            if downgraded_cands:
                return None, downgrade_msg, downgraded_cands

        if decision.status == "needs_review" and decision.candidates:
            # Filter out candidates whose stream URL is unavailable/trial before bothering the user
            usable = [c.to_dict() for c in decision.candidates]
            return None, f"跨源存在版本/音质差异需核对：{decision.reason}", usable

        return None, "主源及跨源均未找到可下载的完整版本", None

    async def _execute_task(self, task_id: int) -> None:
        part_path: Optional[Path] = None
        try:
            async with AsyncSessionLocal() as session:
                task = await session.get(DownloadTask, task_id)
                if not task:
                    return
                template = await get_setting_value(session, "download.file_template", "${artist}/${album}/${title}")
                dl_lyric = (await get_setting_value(session, "download.lyric", "true")) == "true"
                embed_lyric = (await get_setting_value(session, "download.embed_lyric", "true")) == "true"
                save_cover = (await get_setting_value(session, "download.save_cover", "false")) == "true"

                # Check disk space (require at least 50MB free)
                try:
                    usage = shutil.disk_usage(settings.music_dir)
                    if usage.free < 50 * 1024 * 1024:
                        task.status = "paused"
                        task.stage = "磁盘空间不足"
                        task.message = "音乐目录剩余空间不足 50MB，已暂停写入"
                        await session.commit()
                        event_bus.publish("task_update", task_to_dict(task))
                        return
                except OSError:
                    pass

                stream, note, review_candidates = await self._resolve_stream(task)
                if review_candidates is not None:
                    task.status = "needs_review"
                    task.stage = "待核对版本"
                    task.message = note
                    task.candidates_json = json.dumps(review_candidates, ensure_ascii=False)
                    await session.commit()
                    event_bus.publish("task_update", task_to_dict(task))
                    return

                if not stream or not stream.url:
                    task.status = "failed"
                    task.stage = "获取链接失败"
                    task.message = note or "无法获取有效下载链接"
                    await session.commit()
                    event_bus.publish("task_update", task_to_dict(task))
                    return

                task.resolved_source = stream.resolved_source or task.source
                task.resolved_song_id = stream.resolved_song_id or task.song_id
                task.actual_format = stream.audio_format
                task.actual_bitrate = stream.bitrate
                # Clear stale error text from any previous failed attempt (P2)
                task.message = note or ""
                task.stage = "正在下载音频"
                await session.commit()
                event_bus.publish("task_update", task_to_dict(task))

                target_path = build_target_path(
                    settings.music_dir,
                    title=task.title,
                    artist=task.artist,
                    album=task.album,
                    ext=stream.audio_format,
                    template=template,
                    version_tag=task.version_tag,
                )
                target_path.parent.mkdir(parents=True, exist_ok=True)
                uid = uuid.uuid4().hex[:8]
                part_path = target_path.with_name(f".{target_path.stem}.{uid}.part")

                # Stream download to unique same-directory .part temp file (#01, #10)
                downloaded = 0
                total = 0
                last_emit = time.monotonic()
                last_bytes = 0
                is_ov = (stream.resolved_source or task.source) == "ytmusic"

                async with await create_http_client(
                    overseas=is_ov,
                    url_hint=stream.url,
                    timeout=httpx.Timeout(20.0, read=60.0),
                    headers=stream.headers,
                ) as client:
                    async with client.stream("GET", stream.url) as resp:
                        resp.raise_for_status()
                        total = int(resp.headers.get("content-length") or 0)
                        task.total_bytes = total
                        with open(part_path, "wb") as f:
                            async for chunk in resp.aiter_bytes(65536):
                                if task_id in self._paused_ids:
                                    raise asyncio.CancelledError()
                                f.write(chunk)
                                downloaded += len(chunk)
                                now = time.monotonic()
                                if now - last_emit >= 0.35:
                                    dt = max(0.05, now - last_emit)
                                    speed = int((downloaded - last_bytes) / dt)
                                    self._current_speeds[task_id] = speed
                                    pct = min(99, int(downloaded * 100 / total)) if total > 0 else 50
                                    task.progress = pct
                                    task.downloaded_bytes = downloaded
                                    task.speed_bps = speed
                                    event_bus.publish("task_progress", task_to_dict(task))
                                    last_emit = now
                                    last_bytes = downloaded

                self._current_speeds.pop(task_id, None)
                task.progress = 100
                task.downloaded_bytes = downloaded
                task.speed_bps = 0
                task.stage = "校验音频与写入标签"
                task.status = "tagging"
                await session.commit()
                event_bus.publish("task_update", task_to_dict(task))

                # Strict mutagen audio verification (#02)
                ok, verify_info = await asyncio.to_thread(
                    verify_audio_file,
                    part_path,
                    task.duration_ms,
                    stream.audio_format,
                    total,
                )
                if not ok:
                    part_path.unlink(missing_ok=True)
                    task.status = "failed"
                    task.stage = "文件校验失败"
                    task.message = verify_info.get("reason", "音频校验未通过")
                    await session.commit()
                    event_bus.publish("task_update", task_to_dict(task))
                    return

                # Update actual format & bitrate from real verified file (#05)
                real_fmt = str(verify_info.get("format") or stream.audio_format).lower()
                real_br = int(verify_info.get("bitrate_kbps") or 0)
                task.actual_format = real_fmt
                if real_br > 0:
                    task.actual_bitrate = f"{real_br}k"

                # Guard against silent quality downgrade after real-file verification (#06)
                # Populate a selectable downgrade candidate so user can accept measured quality or switch source
                downgrade_reason = ""
                if task.quality == "flac" and real_fmt not in LOSSLESS_FORMATS:
                    downgrade_reason = f"实测音频仅 {real_fmt.upper()} {real_br or '未知'}K（非指定的 FLAC 无损），请确认接受降质或换源"
                elif task.quality == "320k" and real_fmt not in LOSSLESS_FORMATS and real_br < 300:
                    br_label = f"{real_br}K" if real_br > 0 else "未知码率"
                    downgrade_reason = f"实测音频仅 {real_fmt.upper()} {br_label}（未达指定的 320K），请确认接受降质或换源"

                if downgrade_reason:
                    part_path.unlink(missing_ok=True)
                    measured_q = _normalize_quality_code(real_fmt, f"{real_br}k" if real_br > 0 else "")
                    if measured_q == task.quality:
                        measured_q = "auto"
                    accept_cand = {
                        "track": {
                            "source": task.resolved_source or task.source,
                            "song_id": task.resolved_song_id or task.song_id,
                            "title": task.title,
                            "artist": task.artist,
                            "album": task.album,
                            "cover_url": task.cover_url,
                            "duration_ms": int(verify_info.get("duration_ms") or task.duration_ms or 0),
                            "version_tag": task.version_tag,
                        },
                        "version_tag": task.version_tag or "录音室版",
                        "chosen_quality": measured_q,
                        "quality_downgraded": True,
                        "diff_summary": f"接受实测版本（{real_fmt.upper()} {real_br}K）" if real_br > 0 else f"接受实测版本（{real_fmt.upper()} 未知码率）",
                    }
                    task.status = "needs_review"
                    task.stage = "待核对音质"
                    task.message = downgrade_reason
                    task.candidates_json = json.dumps([accept_cand], ensure_ascii=False)
                    await session.commit()
                    event_bus.publish("task_update", task_to_dict(task))
                    return

                desired_path = target_path.with_suffix(f".{real_fmt}") if real_fmt else target_path

                # Fetch cover bytes using unified proxy client (#10)
                cover_bytes: Optional[bytes] = None
                cover_mime = "image/jpeg"
                if task.cover_url:
                    try:
                        async with await create_http_client(url_hint=task.cover_url, timeout=10.0) as client:
                            cr = await client.get(task.cover_url)
                            if cr.status_code == 200 and len(cr.content) > 1000:
                                cover_bytes = cr.content
                                ct = cr.headers.get("content-type", "")
                                if "png" in ct:
                                    cover_mime = "image/png"
                    except Exception:
                        pass

                # Lock the TRUE final path AFTER format verification and never silently overwrite existing files
                async with reserve_target_path(desired_path):
                    final_path = _non_colliding_path(desired_path)

                    # Fetch lyrics (preserve existing manual .lrc if already present, #01)
                    lyric_text = ""
                    lyric_failed = False
                    lrc_target = final_path.with_suffix(".lrc")
                    if dl_lyric:
                        if lrc_target.exists() and lrc_target.stat().st_size > 0:
                            lyric_text = lrc_target.read_text(encoding="utf-8", errors="ignore")
                        else:
                            task.stage = "获取歌词"
                            event_bus.publish("task_update", task_to_dict(task))
                            prov = registry.get(task.resolved_source or task.source)
                            if prov:
                                try:
                                    lyric_text = await prov.get_lyric(task.resolved_song_id or task.song_id)
                                except Exception:
                                    lyric_text = ""
                            if not lyric_text:
                                lyric_text = await fetch_lrclib_lyric(
                                    task.title, task.artist, task.album, task.duration_ms, task.version_tag
                                )
                            if not lyric_text:
                                lyric_failed = True

                    # Write tags onto unique temp file
                    tagged_tmp = final_path.with_name(f".{final_path.stem}.{uid}.tmp{final_path.suffix}")
                    os.replace(part_path, tagged_tmp)
                    part_path = tagged_tmp

                    try:
                        await asyncio.to_thread(
                            write_audio_tags,
                            tagged_tmp,
                            title=task.title,
                            artist=task.artist,
                            album=task.album,
                            cover_bytes=cover_bytes,
                            cover_mime=cover_mime,
                            lyric_text=lyric_text if embed_lyric else "",
                        )
                    except Exception:
                        pass

                    # Atomic rename to final destination
                    os.replace(tagged_tmp, final_path)
                    part_path = None

                    created_lrc: Optional[Path] = None
                    created_cover: Optional[Path] = None
                    track_nk = build_norm_key(task.title, task.artist, task.version_tag)
                    async with get_favorite_lock(track_nk):
                        try:
                            # Save sidecar .lrc only if not already present (protects manual lyrics, #01)
                            if dl_lyric and lyric_text and not (lrc_target.exists() and lrc_target.stat().st_size > 0):
                                lrc_target.write_text(lyric_text, encoding="utf-8")
                                created_lrc = lrc_target
                            if save_cover and cover_bytes:
                                cover_file = final_path.parent / "cover.jpg"
                                if not cover_file.exists():
                                    cover_file.write_bytes(cover_bytes)
                                    created_cover = cover_file

                            # Register in library IN THE SAME DB TRANSACTION as task=completed (#05)
                            lib_track = await register_downloaded_file(
                                final_path,
                                origin_source=task.resolved_source or task.source,
                                origin_song_id=task.resolved_song_id or task.song_id,
                                session=session,
                            )
                            # Consume per-track pending Subsonic star intent atomically inside the SAME DB transaction (P1)
                            if lib_track and lib_track.norm_key:
                                if await remove_pending_favorite(session, lib_track.norm_key):
                                    lib_track.is_favorite = True

                            rel_path = final_path.relative_to(Path(settings.music_dir)).as_posix()
                            task.file_path = rel_path
                            task.file_size = final_path.stat().st_size
                            task.status = "completed_no_lyric" if (dl_lyric and lyric_failed) else "completed"
                            task.stage = "已入库 · 缺歌词" if lyric_failed else "已完成"
                            if lyric_failed:
                                task.message = (note + " · " if note else "") + "音频已入库，未获取到歌词，可单独重试补歌词"
                            else:
                                task.message = note or ""
                            await session.commit()
                        except BaseException:
                            await session.rollback()
                            final_path.unlink(missing_ok=True)
                            if created_lrc and created_lrc.exists():
                                created_lrc.unlink(missing_ok=True)
                            if created_cover and created_cover.exists():
                                created_cover.unlink(missing_ok=True)
                            raise
                    d = task_to_dict(task)
                    if lib_track:
                        d["library_track_id"] = lib_track.id
                    event_bus.publish("task_update", d)

        except asyncio.CancelledError:
            self._current_speeds.pop(task_id, None)
            if part_path and part_path.exists():
                part_path.unlink(missing_ok=True)
        except Exception as exc:
            self._current_speeds.pop(task_id, None)
            if part_path and part_path.exists():
                part_path.unlink(missing_ok=True)
            async with AsyncSessionLocal() as session:
                task = await session.get(DownloadTask, task_id)
                if task:
                    if task.retry_count < MAX_RETRIES:
                        task.retry_count += 1
                        task.status = "waiting"
                        task.stage = f"准备第 {task.retry_count} 次重试"
                        task.message = str(exc)
                    else:
                        task.status = "failed"
                        task.stage = "下载失败"
                        task.message = str(exc)
                    task.progress = 0
                    task.downloaded_bytes = 0
                    task.file_path = ""
                    task.file_size = 0
                    task.speed_bps = 0
                    await session.commit()
                    event_bus.publish("task_update", task_to_dict(task))


download_manager = DownloadManager()
