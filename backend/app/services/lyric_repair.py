from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.db_models import LibraryTrack
from app.providers.registry import registry
from app.services.lrclib import fetch_lrclib_lyric
from app.services.matcher import normalize_base_title, normalize_text, split_artists


@dataclass
class LyricRepairJob:
    job_id: str
    status: str = "running"  # running | completed | failed
    total: int = 0
    processed: int = 0
    repaired: int = 0
    skipped: int = 0
    ambiguous: int = 0
    failed: int = 0
    details: list[dict[str, Any]] = field(default_factory=list)


_active_job: Optional[LyricRepairJob] = None
_jobs: dict[str, LyricRepairJob] = {}


async def preview_lyric_repair(overwrite_existing: bool = False) -> dict[str, Any]:
    async with AsyncSessionLocal() as session:
        query = select(LibraryTrack).where(
            LibraryTrack.scan_status != "unreadable",
            LibraryTrack.is_offline == False,  # noqa: E712
        )
        if not overwrite_existing:
            query = query.where(LibraryTrack.has_lyric == False)  # noqa: E712
        tracks = (await session.execute(query.order_by(LibraryTrack.artist, LibraryTrack.title))).scalars().all()

    return {
        "total": len(tracks),
        "tracks": [
            {
                "id": t.id,
                "title": t.title,
                "artist": t.artist,
                "album": t.album,
                "rel_path": t.rel_path,
                "has_lyric": t.has_lyric,
                "origin_source": t.origin_source,
                "origin_song_id": t.origin_song_id,
            }
            for t in tracks
        ],
    }


async def start_lyric_repair(
    overwrite_existing: bool = False,
    cross_source_search: bool = True,
    track_ids: Optional[list[int]] = None,
) -> dict[str, Any]:
    global _active_job
    if _active_job and _active_job.status == "running":
        raise RuntimeError("当前已有一个歌词补全任务正在运行")

    job_id = uuid.uuid4().hex[:10]
    job = LyricRepairJob(job_id=job_id)
    _active_job = job
    _jobs[job_id] = job
    asyncio.create_task(_run_repair(job, overwrite_existing, cross_source_search, track_ids or []))
    return {"job_id": job_id, "status": job.status}


def get_repair_status(job_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    job = _jobs.get(job_id) if job_id else _active_job
    if not job:
        return None
    return {
        "job_id": job.job_id,
        "status": job.status,
        "total": job.total,
        "processed": job.processed,
        "repaired": job.repaired,
        "skipped": job.skipped,
        "ambiguous": job.ambiguous,
        "failed": job.failed,
        "details": job.details[-100:],
    }


async def _run_repair(
    job: LyricRepairJob,
    overwrite_existing: bool,
    cross_source_search: bool,
    track_ids: list[int],
) -> None:
    music_root = Path(settings.music_dir)
    try:
        async with AsyncSessionLocal() as session:
            q = select(LibraryTrack).where(
                LibraryTrack.scan_status != "unreadable",
                LibraryTrack.is_offline == False,  # noqa: E712
            )
            if track_ids:
                q = q.where(LibraryTrack.id.in_(track_ids))
            elif not overwrite_existing:
                q = q.where(LibraryTrack.has_lyric == False)  # noqa: E712
            tracks = (await session.execute(q)).scalars().all()

        job.total = len(tracks)
        for tr in tracks:
            audio_path = music_root / tr.rel_path
            lrc_path = audio_path.with_suffix(".lrc")
            if not overwrite_existing and lrc_path.exists() and lrc_path.stat().st_size > 10:
                job.skipped += 1
                job.processed += 1
                continue

            lrc_text = ""
            # 1. Try origin source ID first
            if tr.origin_source and tr.origin_song_id:
                p = registry.get(tr.origin_source)
                if p and registry.is_enabled(tr.origin_source):
                    try:
                        lrc_text = await p.get_lyric(tr.origin_song_id)
                    except Exception:
                        lrc_text = ""

            # 2. Strict cross-source match (exact title + >=1 artist; album disambiguates)
            ambiguous = False
            if not lrc_text and cross_source_search:
                t_norm = normalize_base_title(tr.title)
                t_artists = {normalize_text(a) for a in split_artists(tr.artist) if normalize_text(a)}
                t_album = normalize_text(tr.album)
                for p in registry.enabled_providers():
                    try:
                        found, _ = await p.search_songs(f"{tr.title} {tr.artist}".strip(), page=1, page_size=5)
                    except Exception:
                        continue
                    exact_matches = []
                    for c in found:
                        c_norm = normalize_base_title(c.title)
                        c_artists = {normalize_text(a) for a in split_artists(c.artist) if normalize_text(a)}
                        if c_norm == t_norm and (not t_artists or bool(t_artists & c_artists)):
                            exact_matches.append(c)
                    if len(exact_matches) == 1:
                        lrc_text = await p.get_lyric(exact_matches[0].song_id)
                    elif len(exact_matches) > 1 and t_album:
                        album_matches = [c for c in exact_matches if t_album in normalize_text(c.album)]
                        if len(album_matches) == 1:
                            lrc_text = await p.get_lyric(album_matches[0].song_id)
                        else:
                            ambiguous = True
                    elif len(exact_matches) > 1:
                        ambiguous = True
                    if lrc_text:
                        break

            # 3. Global LRCLIB fallback for overseas/foreign songs
            if not lrc_text and cross_source_search:
                lrc_text = await fetch_lrclib_lyric(tr.title, tr.artist, tr.album, tr.duration_ms)

            if lrc_text:
                lrc_path.write_text(lrc_text, encoding="utf-8")
                async with AsyncSessionLocal() as session:
                    row = await session.get(LibraryTrack, tr.id)
                    if row:
                        row.has_lyric = True
                        row.lyric_path = lrc_path.relative_to(music_root).as_posix()
                        await session.commit()
                job.repaired += 1
                job.details.append({"id": tr.id, "title": tr.title, "status": "repaired", "message": "补全成功"})
            elif ambiguous:
                job.ambiguous += 1
                job.details.append({"id": tr.id, "title": tr.title, "status": "ambiguous", "message": "存在多个同名版本，已跳过写入"})
            else:
                job.failed += 1
                job.details.append({"id": tr.id, "title": tr.title, "status": "failed", "message": "未找到匹配歌词"})
            job.processed += 1

        job.status = "completed"
    except Exception as exc:
        job.status = "failed"
        job.details.append({"status": "error", "message": str(exc)})
