from __future__ import annotations

import asyncio
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.locks import reserve_target_path
from app.core.network import create_http_client
from app.models.db_models import LibraryTrack
from app.providers.registry import registry
from app.services.library import register_downloaded_file
from app.services.matcher import evaluate_candidates
from app.services.tagger import verify_audio_file, write_audio_tags

LOSSLESS_FORMATS = {"flac", "wav", "ape", "alac"}


@dataclass
class UpgradeJob:
    job_id: str
    status: str = "running"  # running | completed | failed | cancelled
    total: int = 0
    processed: int = 0
    upgraded: int = 0
    skipped_no_better: int = 0
    skipped_ambiguous: int = 0
    skipped_conflict: int = 0
    failed: int = 0
    current_title: str = ""
    details: list[dict[str, Any]] = field(default_factory=list)


_active_job: Optional[UpgradeJob] = None
_jobs: dict[str, UpgradeJob] = {}
_cancel_flag: bool = False


def _is_upgradable(t: LibraryTrack, scope: str) -> bool:
    fmt = (t.audio_format or "").lower()
    if fmt in LOSSLESS_FORMATS:
        return False
    if scope == "low_bitrate":
        return t.bitrate_kbps <= 0 or t.bitrate_kbps < 280
    return True  # "non_lossless": all MP3 / M4A / OGG etc.


async def preview_quality_upgrade(scope: str = "non_lossless", page: int = 1, page_size: int = 100) -> dict[str, Any]:
    async with AsyncSessionLocal() as session:
        rows = (
            await session.execute(
                select(LibraryTrack)
                .where(
                    LibraryTrack.scan_status != "unreadable",
                    LibraryTrack.is_offline == False,  # noqa: E712
                )
                .order_by(LibraryTrack.bitrate_kbps.asc(), LibraryTrack.artist.asc(), LibraryTrack.title.asc())
            )
        ).scalars().all()

    candidates = [t for t in rows if _is_upgradable(t, scope)]
    total = len(candidates)
    p = max(1, page)
    ps = max(1, min(300, page_size))
    start = (p - 1) * ps
    page_items = candidates[start : start + ps]
    return {
        "scope": scope,
        "total": total,
        "page": p,
        "page_size": ps,
        "has_more": start + ps < total,
        "tracks": [
            {
                "id": t.id,
                "title": t.title,
                "artist": t.artist,
                "album": t.album,
                "audio_format": t.audio_format,
                "bitrate_kbps": t.bitrate_kbps,
                "file_size": t.file_size,
                "rel_path": t.rel_path,
            }
            for t in page_items
        ],
    }


async def start_quality_upgrade(
    scope: str = "non_lossless",
    delete_old_file: bool = False,
    track_ids: Optional[list[int]] = None,
    apply_all: bool = False,
) -> dict[str, Any]:
    """
    Start safe quality upgrade job (#01):
    - Empty/omitted track_ids with apply_all=False processes 0 tracks (rejects silent full-library expansion).
    - Default delete_old_file=False preserves originals.
    """
    global _active_job, _cancel_flag
    if _active_job and _active_job.status == "running":
        raise RuntimeError("当前已有一个高品质洗版任务正在运行")

    ids = list(track_ids or [])
    if not ids and not apply_all:
        # Explicitly process 0 tracks (#01)
        job_id = uuid.uuid4().hex[:10]
        job = UpgradeJob(job_id=job_id, status="completed", total=0, processed=0)
        _jobs[job_id] = job
        return {"job_id": job_id, "status": "completed", "total": 0}

    _cancel_flag = False
    job_id = uuid.uuid4().hex[:10]
    job = UpgradeJob(job_id=job_id)
    _active_job = job
    _jobs[job_id] = job
    asyncio.create_task(_run_upgrade(job, scope, delete_old_file, ids, apply_all))
    return {"job_id": job_id, "status": job.status}


def cancel_quality_upgrade() -> dict[str, Any]:
    global _cancel_flag
    _cancel_flag = True
    return {"ok": True}


def get_upgrade_status(job_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    job = _jobs.get(job_id) if job_id else _active_job
    if not job:
        return None
    return {
        "job_id": job.job_id,
        "status": job.status,
        "total": job.total,
        "processed": job.processed,
        "upgraded": job.upgraded,
        "skipped_no_better": job.skipped_no_better,
        "skipped_ambiguous": job.skipped_ambiguous,
        "skipped_conflict": job.skipped_conflict,
        "failed": job.failed,
        "current_title": job.current_title,
        "details": job.details[-100:],
    }


def _non_colliding_path(base_path: Path) -> Path:
    """When preserving originals (delete_old_file=False), generate a non-colliding sibling path (#01)."""
    if not base_path.exists():
        return base_path
    stem = base_path.stem
    suffix = base_path.suffix
    for i in range(1, 50):
        cand = base_path.with_name(f"{stem} (upgraded{'' if i == 1 else f' {i}'}){suffix}")
        if not cand.exists():
            return cand
    return base_path.with_name(f"{stem} ({uuid.uuid4().hex[:6]}){suffix}")


async def _run_upgrade(
    job: UpgradeJob,
    scope: str,
    delete_old_file: bool,
    track_ids: list[int],
    apply_all: bool,
) -> None:
    music_root = Path(settings.music_dir)
    try:
        if not track_ids and not apply_all:
            job.status = "completed"
            return

        async with AsyncSessionLocal() as session:
            stmt = select(LibraryTrack).where(
                LibraryTrack.scan_status != "unreadable",
                LibraryTrack.is_offline == False,  # noqa: E712
            )
            if track_ids:
                stmt = stmt.where(LibraryTrack.id.in_(track_ids))
            rows = (await session.execute(stmt)).scalars().all()
            targets = [t for t in rows if _is_upgradable(t, scope)]

        job.total = len(targets)
        for tr in targets:
            if _cancel_flag:
                job.status = "cancelled"
                return

            job.current_title = f"{tr.title} - {tr.artist}"
            old_path = music_root / tr.rel_path
            if not old_path.exists():
                job.failed += 1
                job.details.append({"id": tr.id, "title": tr.title, "status": "failed", "message": "原文件不存在"})
                job.processed += 1
                continue

            # Require known duration before automatic overwrite/upgrade (#02)
            if tr.duration_ms <= 0:
                job.skipped_ambiguous += 1
                job.details.append({"id": tr.id, "title": tr.title, "status": "skipped", "message": "原文件缺少时长信息，禁止自动洗版"})
                job.processed += 1
                continue

            # 1. Search enabled providers (prefer domestic lossless sources; exclude ytmusic for FLAC-only)
            query = f"{tr.title} {tr.artist.split('&')[0].strip()}".strip()
            raw_candidates = []
            for pname in registry.priority_order:
                if not registry.is_enabled(pname):
                    continue
                if pname == "qqvip" and not registry.qqvip.has_valid_cookie():
                    continue
                if pname == "ytmusic":
                    # YouTube Music does not provide FLAC or verifiable 320K MP3 (#05)
                    continue
                p = registry.get(pname)
                if not p:
                    continue
                try:
                    found, _ = await p.search_songs(query, page=1, page_size=5)
                    raw_candidates.extend([s for s in found if not s.is_trial_only])
                except Exception:
                    continue

            # 2. Strict §3.3 version & quality check (NEVER auto-pick needs_review candidates, #01)
            requested_q = "flac" if scope == "non_lossless" else "auto"
            decision = evaluate_candidates(
                orig_title=tr.title,
                orig_artist=tr.artist,
                orig_album=tr.album,
                orig_duration_ms=tr.duration_ms,
                orig_version_tag=tr.version_tag,
                raw_candidates=raw_candidates,
                requested_quality=requested_q,
            )

            if decision.status != "auto_ready" or not decision.selected:
                if decision.status == "needs_review":
                    job.skipped_ambiguous += 1
                    job.details.append({"id": tr.id, "title": tr.title, "status": "skipped", "message": f"跳过：{decision.reason}"})
                else:
                    job.skipped_no_better += 1
                    job.details.append({"id": tr.id, "title": tr.title, "status": "skipped", "message": "未找到可自动确认的更高音质版本"})
                job.processed += 1
                continue

            chosen_track = decision.selected.track
            target_q = decision.selected.chosen_quality
            provider = registry.get(chosen_track.source)
            stream = await provider.get_stream_url(chosen_track.song_id, target_q) if provider else None
            if not stream or not stream.url or stream.is_trial:
                job.skipped_no_better += 1
                job.details.append({"id": tr.id, "title": tr.title, "status": "skipped", "message": "未获取到完整直链"})
                job.processed += 1
                continue

            new_ext = stream.audio_format.lstrip(".").lower()
            old_ext = (tr.audio_format or "").lower()

            # Enforce strict upgrade proof (#01):
            # - non_lossless mode requires genuine lossless container
            # - low_bitrate mode allows lossless OR same-codec higher bitrate (NEVER cross-codec lossy like MP3 -> M4A)
            if new_ext not in LOSSLESS_FORMATS:
                if scope == "non_lossless":
                    job.skipped_no_better += 1
                    job.details.append({"id": tr.id, "title": tr.title, "status": "skipped", "message": f"线上最高仅 {new_ext.upper()}，未替换"})
                    job.processed += 1
                    continue
                if new_ext != old_ext:
                    job.skipped_ambiguous += 1
                    job.details.append(
                        {"id": tr.id, "title": tr.title, "status": "skipped", "message": f"跨编码有损 ({old_ext.upper()}→{new_ext.upper()}) 需手动确认，已跳过"}
                    )
                    job.processed += 1
                    continue

            desired_path = old_path.with_suffix(f".{new_ext}")
            same_path = desired_path.resolve() == old_path.resolve()

            # Check path collision BEFORE writing (#01):
            # - If a DIFFERENT file already occupies desired_path (e.g., sibling M4A already exists) -> skip!
            if not same_path and desired_path.exists():
                job.skipped_conflict += 1
                job.details.append({"id": tr.id, "title": tr.title, "status": "skipped", "message": f"目标路径已存在同名文件 ({desired_path.name})，已跳过保护"})
                job.processed += 1
                continue

            # - If same_path and delete_old_file=False -> NEVER overwrite original; write to sibling upgraded path!
            if same_path and not delete_old_file:
                new_path = _non_colliding_path(desired_path)
            else:
                new_path = desired_path

            # Unique temporary files per job item (#01)
            uid = uuid.uuid4().hex[:8]
            part_path = old_path.with_name(f".{old_path.stem}.{uid}.part")
            tagged_tmp = old_path.with_name(f".{old_path.stem}.{uid}.tmp.{new_ext}")
            backup_path: Optional[Path] = None

            async with reserve_target_path(new_path):
                try:
                    # Unified HTTP client preserving stream.headers & overseas proxy (#10)
                    is_ov = (stream.resolved_source or chosen_track.source) == "ytmusic"
                    async with await create_http_client(
                        overseas=is_ov,
                        url_hint=stream.url,
                        timeout=httpx.Timeout(20.0, read=90.0),
                        headers=stream.headers,
                    ) as client:
                        async with client.stream("GET", stream.url) as resp:
                            resp.raise_for_status()
                            expected_bytes = int(resp.headers.get("content-length") or 0)
                            with open(part_path, "wb") as f:
                                async for chunk in resp.aiter_bytes(65536):
                                    f.write(chunk)

                    # Strict mutagen audio verification (#02): real container + duration tolerance + byte length
                    ok, info = await asyncio.to_thread(
                        verify_audio_file,
                        part_path,
                        tr.duration_ms,
                        new_ext,
                        expected_bytes,
                    )
                    if not ok:
                        part_path.unlink(missing_ok=True)
                        job.failed += 1
                        job.details.append({"id": tr.id, "title": tr.title, "status": "failed", "message": f"校验失败：{info.get('reason')}"})
                        job.processed += 1
                        continue

                    real_fmt = str(info.get("format") or new_ext).lower()
                    new_bitrate = int(info.get("bitrate_kbps") or 0)
                    if real_fmt not in LOSSLESS_FORMATS and new_bitrate <= tr.bitrate_kbps + 32:
                        part_path.unlink(missing_ok=True)
                        job.skipped_no_better += 1
                        job.details.append({"id": tr.id, "title": tr.title, "status": "skipped", "message": f"实测码率 ({new_bitrate}K) 未明显高于原文件 ({tr.bitrate_kbps}K)"})
                        job.processed += 1
                        continue

                    # Fetch cover with unified proxy client (#10)
                    cover_bytes: Optional[bytes] = None
                    if chosen_track.cover_url:
                        try:
                            async with await create_http_client(url_hint=chosen_track.cover_url, timeout=10.0) as client:
                                cr = await client.get(chosen_track.cover_url)
                                if cr.status_code == 200 and len(cr.content) > 1000:
                                    cover_bytes = cr.content
                        except Exception:
                            pass

                    # Preserve existing manual .lrc untouched (#01)
                    old_lrc = old_path.with_suffix(".lrc")
                    lrc_text = old_lrc.read_text(encoding="utf-8", errors="ignore") if old_lrc.exists() else ""

                    os.replace(part_path, tagged_tmp)
                    await asyncio.to_thread(
                        write_audio_tags,
                        tagged_tmp,
                        title=tr.title,
                        artist=tr.artist,
                        album=tr.album,
                        year=tr.year,
                        track_number=tr.track_number,
                        disc_number=tr.disc_number,
                        cover_bytes=cover_bytes,
                        lyric_text=lrc_text,
                    )

                    # Recoverable backup & swap (#01): backup original before replacing; rollback on any error
                    if delete_old_file and new_path.resolve() == old_path.resolve():
                        backup_path = old_path.with_name(f".{old_path.name}.{uid}.bak")
                        os.replace(old_path, backup_path)
                    os.replace(tagged_tmp, new_path)

                    # Register new file FIRST & preserve favorite / metadata before removing old (#01)
                    try:
                        new_row = await register_downloaded_file(new_path, chosen_track.source, chosen_track.song_id)
                        if new_row and tr.is_favorite:
                            async with AsyncSessionLocal() as session:
                                db_new = await session.get(LibraryTrack, new_row.id)
                                if db_new:
                                    db_new.is_favorite = True
                                    await session.commit()
                    except Exception as reg_exc:
                        # Rollback swap cleanly if DB registration fails!
                        if backup_path and backup_path.exists():
                            os.replace(backup_path, old_path)
                        elif new_path.exists() and new_path.resolve() != old_path.resolve():
                            new_path.unlink(missing_ok=True)
                        raise reg_exc

                    # If sibling upgraded file was created (delete_old_file=False) and old had .lrc, copy .lrc too
                    if not delete_old_file and old_lrc.exists() and new_path.with_suffix(".lrc") != old_lrc:
                        if not new_path.with_suffix(".lrc").exists():
                            shutil.copy2(old_lrc, new_path.with_suffix(".lrc"))

                    # Now safely clean up backup / old file ONLY when delete_old_file=True and DB succeeded
                    if delete_old_file:
                        if backup_path and backup_path.exists():
                            backup_path.unlink(missing_ok=True)
                        elif old_path.exists() and old_path.resolve() != new_path.resolve():
                            old_path.unlink(missing_ok=True)
                            async with AsyncSessionLocal() as session:
                                old_row = await session.get(LibraryTrack, tr.id)
                                if old_row:
                                    await session.delete(old_row)
                                    await session.commit()

                    old_desc = f"{old_ext.upper()} {tr.bitrate_kbps}K"
                    new_desc = f"{real_fmt.upper()} {new_bitrate}K"
                    extra_note = "" if delete_old_file else " · 已保留原件"
                    job.upgraded += 1
                    job.details.append(
                        {
                            "id": tr.id,
                            "title": tr.title,
                            "status": "upgraded",
                            "message": f"{old_desc} → {new_desc}{extra_note}",
                        }
                    )
                except Exception as exc:
                    part_path.unlink(missing_ok=True)
                    tagged_tmp.unlink(missing_ok=True)
                    if backup_path and backup_path.exists() and not old_path.exists():
                        os.replace(backup_path, old_path)
                    job.failed += 1
                    job.details.append({"id": tr.id, "title": tr.title, "status": "failed", "message": str(exc)})

            job.processed += 1

        job.status = "completed"
        job.current_title = ""
    except Exception as exc:
        job.status = "failed"
        job.details.append({"status": "error", "message": str(exc)})
