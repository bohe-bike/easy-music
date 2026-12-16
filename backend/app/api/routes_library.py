from __future__ import annotations

import asyncio
import json
import mimetypes
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from mutagen import File as MutagenFile
from sqlalchemy import desc, select

from app.core.auth import require_auth
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.db_models import LibraryTrack
from app.models.schemas import LyricRepairRequest, QualityUpgradeRequest
from app.services.library import (
    commit_sqmusic_import,
    get_library_stats,
    preview_sqmusic_import,
    scan_music_library,
)
from app.services.lyric_repair import get_repair_status, preview_lyric_repair, start_lyric_repair
from app.services.quality_upgrade import (
    cancel_quality_upgrade,
    get_upgrade_status,
    preview_quality_upgrade,
    start_quality_upgrade,
)

router = APIRouter(prefix="/api", tags=["library"])


def _lib_track_to_dict(t: LibraryTrack) -> dict:
    return {
        "id": t.id,
        "rel_path": t.rel_path,
        "file_size": t.file_size,
        "title": t.title,
        "artist": t.artist,
        "album": t.album,
        "year": t.year,
        "version_tag": t.version_tag,
        "duration_ms": t.duration_ms,
        "audio_format": t.audio_format,
        "bitrate_kbps": t.bitrate_kbps,
        "has_lyric": t.has_lyric,
        "has_cover": t.has_cover,
        "origin_source": t.origin_source,
        "origin_song_id": t.origin_song_id,
        "scan_status": t.scan_status,
        "is_favorite": t.is_favorite,
        "is_offline": t.is_offline,
        "cover_url": f"/api/library/{t.id}/cover" if t.has_cover else "",
    }


@router.get("/library/stats", dependencies=[Depends(require_auth)])
async def library_stats():
    return await get_library_stats()


@router.post("/library/scan", dependencies=[Depends(require_auth)])
async def trigger_library_scan():
    asyncio.create_task(scan_music_library())
    return {"started": True}


@router.get("/library/tracks", dependencies=[Depends(require_auth)])
async def list_library_tracks(
    q: Optional[str] = None,
    artist: Optional[str] = None,
    missing_lyric: bool = False,
    favorites_only: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
):
    async with AsyncSessionLocal() as session:
        stmt = select(LibraryTrack).order_by(desc(LibraryTrack.updated_at))
        if missing_lyric:
            stmt = stmt.where(LibraryTrack.has_lyric == False)  # noqa: E712
        if favorites_only:
            stmt = stmt.where(LibraryTrack.is_favorite == True)  # noqa: E712
        if artist:
            stmt = stmt.where(LibraryTrack.artist.contains(artist))
        rows = (await session.execute(stmt)).scalars().all()

    if q:
        kw = q.lower().strip()
        rows = [
            r
            for r in rows
            if kw in r.title.lower() or kw in r.artist.lower() or kw in r.album.lower() or kw in r.rel_path.lower()
        ]

    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    return {"total": total, "page": page, "page_size": page_size, "items": [_lib_track_to_dict(r) for r in page_rows]}


@router.post("/library/{track_id}/favorite", dependencies=[Depends(require_auth)])
async def toggle_favorite(track_id: int):
    async with AsyncSessionLocal() as session:
        tr = await session.get(LibraryTrack, track_id)
        if not tr:
            raise HTTPException(status_code=404, detail="曲目不存在")
        tr.is_favorite = not tr.is_favorite
        await session.commit()
        return {"id": tr.id, "is_favorite": tr.is_favorite}


@router.get("/library/{track_id}/stream", dependencies=[Depends(require_auth)])
async def stream_local_track(track_id: int, request: Request):
    """Serve local audio file with full HTTP Range (206 Partial Content) support (§5.5)."""
    async with AsyncSessionLocal() as session:
        tr = await session.get(LibraryTrack, track_id)
        if not tr:
            raise HTTPException(status_code=404, detail="曲目不存在")
        file_path = Path(settings.music_dir) / tr.rel_path

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="音频文件不存在，请检查挂载目录")

    file_size = file_path.stat().st_size
    mime, _ = mimetypes.guess_type(str(file_path))
    if not mime:
        mime = "audio/flac" if file_path.suffix.lower() == ".flac" else "audio/mpeg"

    range_header = request.headers.get("range")
    start = 0
    end = file_size - 1
    status_code = 200
    headers = {"Accept-Ranges": "bytes", "Content-Type": mime}

    if range_header and range_header.startswith("bytes="):
        parts = range_header.replace("bytes=", "").split("-")
        try:
            start = int(parts[0]) if parts[0] else 0
            end = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
        except ValueError:
            start, end = 0, file_size - 1
        start = max(0, min(start, file_size - 1))
        end = max(start, min(end, file_size - 1))
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    content_length = end - start + 1
    headers["Content-Length"] = str(content_length)

    def _file_iter():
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


@router.get("/library/{track_id}/cover", dependencies=[Depends(require_auth)])
async def get_local_cover(track_id: int):
    async with AsyncSessionLocal() as session:
        tr = await session.get(LibraryTrack, track_id)
        if not tr:
            raise HTTPException(status_code=404, detail="曲目不存在")
        file_path = Path(settings.music_dir) / tr.rel_path

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="文件不存在")

    try:
        audio = MutagenFile(file_path)
        if audio:
            if hasattr(audio, "pictures") and audio.pictures:
                pic = audio.pictures[0]
                return Response(content=pic.data, media_type=pic.mime or "image/jpeg")
            if audio.tags:
                for k, v in audio.tags.items():
                    if str(k).startswith("APIC"):
                        return Response(content=v.data, media_type=v.mime or "image/jpeg")
                    if str(k) == "covr" and v:
                        return Response(content=bytes(v[0]), media_type="image/jpeg")
    except Exception:
        pass

    folder_cover = file_path.parent / "cover.jpg"
    if folder_cover.exists():
        return Response(content=folder_cover.read_bytes(), media_type="image/jpeg")
    raise HTTPException(status_code=404, detail="无封面")


@router.get("/library/{track_id}/lyric", dependencies=[Depends(require_auth)])
async def get_local_lyric(track_id: int):
    async with AsyncSessionLocal() as session:
        tr = await session.get(LibraryTrack, track_id)
        if not tr:
            raise HTTPException(status_code=404, detail="曲目不存在")
        lrc_path = (Path(settings.music_dir) / tr.rel_path).with_suffix(".lrc")
    if lrc_path.exists():
        return {"lyric": lrc_path.read_text(encoding="utf-8", errors="ignore")}
    return {"lyric": ""}


# ---------------- Lyric Repair (§5.2) ----------------
@router.post("/lyric-repair/preview", dependencies=[Depends(require_auth)])
async def lyric_repair_preview(payload: LyricRepairRequest):
    return await preview_lyric_repair(
        overwrite_existing=payload.overwrite_existing,
        track_ids=payload.track_ids,
    )


@router.post("/lyric-repair/start", dependencies=[Depends(require_auth)])
async def lyric_repair_start(payload: LyricRepairRequest):
    try:
        return await start_lyric_repair(
            overwrite_existing=payload.overwrite_existing,
            cross_source_search=payload.cross_source_search,
            track_ids=payload.track_ids,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/lyric-repair/status", dependencies=[Depends(require_auth)])
async def lyric_repair_status(job_id: Optional[str] = None):
    st = get_repair_status(job_id)
    return st or {"status": "idle"}


# ---------------- Quality Upgrade / 洗版 ----------------
@router.post("/library/upgrade/preview", dependencies=[Depends(require_auth)])
async def upgrade_preview(payload: QualityUpgradeRequest):
    return await preview_quality_upgrade(scope=payload.scope, page=payload.page, page_size=payload.page_size)


@router.post("/library/upgrade/start", dependencies=[Depends(require_auth)])
async def upgrade_start(payload: QualityUpgradeRequest):
    try:
        return await start_quality_upgrade(
            scope=payload.scope,
            delete_old_file=payload.delete_old_file,
            track_ids=payload.track_ids,
            apply_all=payload.apply_all,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/library/upgrade/cancel", dependencies=[Depends(require_auth)])
async def upgrade_cancel():
    return cancel_quality_upgrade()


@router.get("/library/upgrade/status", dependencies=[Depends(require_auth)])
async def upgrade_status(job_id: Optional[str] = None):
    st = get_upgrade_status(job_id)
    return st or {"status": "idle"}


# ---------------- SQMusic Migration (§6.1) ----------------
@router.post("/migrate/preview", dependencies=[Depends(require_auth)])
async def migrate_preview(file: UploadFile = File(...)):
    raw = await file.read()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="无法解析 JSON 文件")
    return preview_sqmusic_import(payload)


@router.post("/migrate/commit", dependencies=[Depends(require_auth)])
async def migrate_commit(file: UploadFile = File(...)):
    raw = await file.read()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="无法解析 JSON 文件")
    return await commit_sqmusic_import(payload)
