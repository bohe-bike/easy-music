from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from mutagen import File as MutagenFile
from sqlalchemy import func, select

from app.core.config import check_directories, settings
from app.core.database import AsyncSessionLocal
from app.core.events import event_bus
from app.models.db_models import DownloadTask, LibraryTrack, PlaylistMonitor
from app.services.matcher import build_norm_key, extract_version_tag

AUDIO_EXTENSIONS = {".flac", ".mp3", ".m4a", ".wav", ".ogg", ".opus", ".ape", ".alac"}
OLD_PREFIX_RE = re.compile(r"^\d+\s*[-._]\s*")


@dataclass
class ScanState:
    running: bool = False
    discovered: int = 0
    processed: int = 0
    added: int = 0
    updated: int = 0
    unreadable: int = 0
    error: str = ""


scan_state = ScanState()


def _has_nonempty_lyric(lrc_file: Path) -> bool:
    """Any non-empty .lrc (including short manual lyrics) counts as present (#P0-02)."""
    try:
        return lrc_file.exists() and lrc_file.stat().st_size > 0
    except OSError:
        return False


def _read_track_metadata(file_path: Path, rel_path: str) -> dict[str, Any]:
    """Read metadata via mutagen; fallback to Artist/Album/Song folder layout (supports old '1- 歌曲.flac')."""
    stat = file_path.stat()
    parts = Path(rel_path).parts
    fallback_title = OLD_PREFIX_RE.sub("", file_path.stem).strip() or file_path.stem
    fallback_artist = parts[-3] if len(parts) >= 3 else (parts[-2] if len(parts) == 2 else "")
    fallback_album = parts[-2] if len(parts) >= 3 else ""

    title = fallback_title
    artist = fallback_artist
    album = fallback_album
    year = ""
    track_no = ""
    disc_no = ""
    duration_ms = 0
    bitrate_kbps = 0
    has_cover = False
    scan_status = "ok"

    try:
        audio = MutagenFile(file_path, easy=True)
        raw = MutagenFile(file_path)
        if raw is None or raw.info is None:
            scan_status = "unreadable"
        else:
            duration_ms = int(getattr(raw.info, "length", 0) * 1000)
            bitrate_kbps = int(getattr(raw.info, "bitrate", 0) // 1000)
            if audio and audio.tags:
                t_val = audio.tags.get("title")
                a_val = audio.tags.get("artist")
                al_val = audio.tags.get("album")
                y_val = audio.tags.get("date")
                tr_val = audio.tags.get("tracknumber")
                d_val = audio.tags.get("discnumber")
                if t_val:
                    title = str(t_val[0]).strip() or fallback_title
                if a_val:
                    artist = str(a_val[0]).strip() or fallback_artist
                if al_val:
                    album = str(al_val[0]).strip() or fallback_album
                if y_val:
                    year = str(y_val[0]).strip()[:16]
                if tr_val:
                    track_no = str(tr_val[0]).strip()[:16]
                if d_val:
                    disc_no = str(d_val[0]).strip()[:16]
            else:
                scan_status = "untagged"

            # Detect embedded cover
            if hasattr(raw, "pictures") and raw.pictures:
                has_cover = True
            elif raw.tags:
                keys = list(raw.tags.keys())
                if any(str(k).startswith("APIC") or str(k) == "covr" for k in keys):
                    has_cover = True
    except Exception:
        scan_status = "unreadable"

    lrc_file = file_path.with_suffix(".lrc")
    has_lyric = _has_nonempty_lyric(lrc_file)
    lrc_rel = lrc_file.relative_to(Path(settings.music_dir)).as_posix() if has_lyric else ""

    version_tag = extract_version_tag(title)
    norm_key = build_norm_key(title, artist, version_tag)

    return {
        "rel_path": rel_path,
        "file_size": stat.st_size,
        "mtime": stat.st_mtime,
        "title": title,
        "artist": artist,
        "album": album,
        "year": year,
        "track_number": track_no,
        "disc_number": disc_no,
        "version_tag": version_tag,
        "norm_key": norm_key,
        "duration_ms": duration_ms,
        "audio_format": file_path.suffix.lstrip(".").lower(),
        "bitrate_kbps": bitrate_kbps,
        "has_lyric": has_lyric,
        "lyric_path": lrc_rel,
        "has_cover": has_cover,
        "scan_status": scan_status,
    }


async def scan_music_library() -> dict[str, Any]:
    """Incremental read-only scan of /music. Preserves previous index if mount is unreadable."""
    global scan_state
    if scan_state.running:
        return {"status": "already_running", "discovered": scan_state.discovered, "processed": scan_state.processed}

    dirs = check_directories()
    if not dirs["music"]["exists"] or not dirs["music"]["readable"]:
        scan_state.error = f"音乐目录不可读: {dirs['music'].get('error') or settings.music_dir}"
        # Preserve all indexed metadata; only mark records offline while the mount is unavailable.
        try:
            async with AsyncSessionLocal() as session:
                rows = (await session.execute(select(LibraryTrack))).scalars().all()
                changed = False
                for row in rows:
                    if not row.is_offline:
                        row.is_offline = True
                        changed = True
                if changed:
                    await session.commit()
        except Exception:
            pass
        return {"status": "mount_error", "error": scan_state.error}

    scan_state = ScanState(running=True)
    event_bus.publish("library_scan", {"running": True, "discovered": 0, "processed": 0})
    music_root = Path(settings.music_dir)

    try:
        # Discover audio files in background thread
        def _walk() -> list[tuple[Path, str]]:
            found: list[tuple[Path, str]] = []
            for p in music_root.rglob("*"):
                if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS and not p.name.endswith(".part"):
                    found.append((p, p.relative_to(music_root).as_posix()))
            return found

        files = await asyncio.to_thread(_walk)
        scan_state.discovered = len(files)
        event_bus.publish("library_scan", {"running": True, "discovered": scan_state.discovered, "processed": 0})

        async with AsyncSessionLocal() as session:
            existing_rows = (await session.execute(select(LibraryTrack))).scalars().all()
            existing_map = {r.rel_path: r for r in existing_rows}
            seen_paths: set[str] = set()

            for idx, (full_path, rel_path) in enumerate(files, start=1):
                try:
                    st = full_path.stat()
                except OSError:
                    scan_state.unreadable += 1
                    scan_state.processed = idx
                    continue
                seen_paths.add(rel_path)
                existing = existing_map.get(rel_path)
                if existing and existing.file_size == st.st_size and abs(existing.mtime - st.st_mtime) < 0.5:
                    # Also refresh lrc presence quickly
                    lrc_file = full_path.with_suffix(".lrc")
                    has_lrc = _has_nonempty_lyric(lrc_file)
                    if existing.has_lyric != has_lrc:
                        existing.has_lyric = has_lrc
                        existing.lyric_path = lrc_file.relative_to(music_root).as_posix() if has_lrc else ""
                    existing.is_offline = False
                    scan_state.processed = idx
                    continue

                meta = await asyncio.to_thread(_read_track_metadata, full_path, rel_path)
                if meta["scan_status"] == "unreadable":
                    scan_state.unreadable += 1

                if existing is None:
                    session.add(LibraryTrack(**meta))
                    scan_state.added += 1
                else:
                    for k, v in meta.items():
                        setattr(existing, k, v)
                    existing.is_offline = False
                    scan_state.updated += 1

                scan_state.processed = idx
                if idx % 25 == 0:
                    await session.commit()
                    event_bus.publish(
                        "library_scan",
                        {"running": True, "discovered": scan_state.discovered, "processed": scan_state.processed},
                    )

            # Mark unseen paths offline instead of deleting them (#P0-01).
            # This preserves favorites, origin source/song id and other user data across
            # incomplete mounts; a later scan reuses the same row when the file returns.
            stale_paths = [p for p in existing_map.keys() if p not in seen_paths]
            for rel_path in stale_paths:
                row = existing_map[rel_path]
                if not row.is_offline:
                    row.is_offline = True

            await session.commit()
    except Exception as exc:
        scan_state.error = str(exc)
    finally:
        scan_state.running = False
        event_bus.publish(
            "library_scan",
            {
                "running": False,
                "discovered": scan_state.discovered,
                "processed": scan_state.processed,
                "added": scan_state.added,
                "updated": scan_state.updated,
                "unreadable": scan_state.unreadable,
                "error": scan_state.error,
            },
        )

    return {
        "status": "completed" if not scan_state.error else "error",
        "discovered": scan_state.discovered,
        "added": scan_state.added,
        "updated": scan_state.updated,
        "unreadable": scan_state.unreadable,
        "error": scan_state.error,
    }


async def register_downloaded_file(
    file_path: Path,
    origin_source: str = "",
    origin_song_id: str = "",
) -> Optional[LibraryTrack]:
    """Immediately index a newly downloaded audio file into library_tracks."""
    music_root = Path(settings.music_dir)
    try:
        rel_path = file_path.relative_to(music_root).as_posix()
    except ValueError:
        rel_path = file_path.name
    meta = await asyncio.to_thread(_read_track_metadata, file_path, rel_path)
    meta["origin_source"] = origin_source
    meta["origin_song_id"] = origin_song_id

    async with AsyncSessionLocal() as session:
        res = await session.execute(select(LibraryTrack).where(LibraryTrack.rel_path == rel_path))
        row = res.scalar_one_or_none()
        if row is None:
            row = LibraryTrack(**meta)
            session.add(row)
        else:
            for k, v in meta.items():
                setattr(row, k, v)
            row.is_offline = False
        await session.commit()
        await session.refresh(row)
        return row


async def get_library_stats() -> dict[str, Any]:
    async with AsyncSessionLocal() as session:
        total = (await session.execute(select(func.count(LibraryTrack.id)))).scalar() or 0
        artists = (
            await session.execute(
                select(func.count(func.distinct(LibraryTrack.artist))).where(LibraryTrack.artist != "")
            )
        ).scalar() or 0
        missing_lyrics = (
            await session.execute(
                select(func.count(LibraryTrack.id)).where(
                    LibraryTrack.has_lyric == False,  # noqa: E712
                    LibraryTrack.is_offline == False,  # noqa: E712
                )
            )
        ).scalar() or 0
        offline = (
            await session.execute(select(func.count(LibraryTrack.id)).where(LibraryTrack.is_offline == True))  # noqa: E712
        ).scalar() or 0
        unreadable = (
            await session.execute(select(func.count(LibraryTrack.id)).where(LibraryTrack.scan_status == "unreadable"))
        ).scalar() or 0
        untagged = (
            await session.execute(select(func.count(LibraryTrack.id)).where(LibraryTrack.scan_status == "untagged"))
        ).scalar() or 0

    dirs = check_directories()
    return {
        "total_tracks": total,
        "total_artists": artists,
        "missing_lyrics": missing_lyrics,
        "offline": offline,
        "unreadable": unreadable,
        "untagged": untagged,
        "scan": {
            "running": scan_state.running,
            "discovered": scan_state.discovered,
            "processed": scan_state.processed,
            "error": scan_state.error,
        },
        "directories": dirs,
    }


def preview_sqmusic_import(payload: Any) -> dict[str, Any]:
    """Preview SQMusic 2.x/3.x exported JSON before transactional import (§6.1)."""
    downloads: list[dict] = []
    monitors: list[dict] = []
    sync_items: list[dict] = []

    if isinstance(payload, list):
        sync_items = payload
    elif isinstance(payload, dict):
        downloads = payload.get("download_info") or payload.get("downloads") or []
        monitors = payload.get("sq_monitor") or payload.get("monitors") or []
        sync_items = payload.get("sq_sync") or payload.get("sync") or []

    return {
        "download_records": len(downloads),
        "monitors": len(monitors),
        "sync_clues": len(sync_items),
        "sample_monitors": [
            {
                "name": m.get("name") or m.get("title") or m.get("url", ""),
                "url": m.get("url") or m.get("targetUrl") or "",
                "source": m.get("plugName") or m.get("source") or "auto",
            }
            for m in monitors[:10]
        ],
    }


async def commit_sqmusic_import(payload: Any) -> dict[str, Any]:
    """Idempotent import of SQMusic 2.x/3.x exported data. Unverified monitors stay paused."""
    downloads = payload.get("download_info") or payload.get("downloads") or [] if isinstance(payload, dict) else []
    monitors = payload.get("sq_monitor") or payload.get("monitors") or [] if isinstance(payload, dict) else []

    imported_monitors = 0
    linked_tracks = 0
    async with AsyncSessionLocal() as session:
        # 1. Link origin_source & origin_song_id onto existing LibraryTracks by norm_key
        if downloads:
            lib_rows = (await session.execute(select(LibraryTrack))).scalars().all()
            lib_by_key = {r.norm_key: r for r in lib_rows if r.norm_key}
            for d in downloads:
                title = str(d.get("downloadMusicname") or d.get("title") or "").strip()
                artist = str(d.get("downloadArtistname") or d.get("artist") or "").strip()
                src = str(d.get("downloadPlugName") or d.get("source") or "").strip()
                sid = str(d.get("downloadMusicId") or d.get("song_id") or "").strip()
                if not title or not src or not sid:
                    continue
                nk = build_norm_key(title, artist)
                tr = lib_by_key.get(nk)
                if tr and not tr.origin_song_id:
                    tr.origin_source = src
                    tr.origin_song_id = sid
                    linked_tracks += 1

        # 2. Import monitors idempotently (paused by default until user verifies)
        existing_urls = set((await session.execute(select(PlaylistMonitor.url))).scalars().all())
        for m in monitors:
            url = str(m.get("url") or m.get("targetUrl") or "").strip()
            if not url or url in existing_urls:
                continue
            existing_urls.add(url)
            session.add(
                PlaylistMonitor(
                    name=str(m.get("name") or m.get("title") or "导入的歌单订阅"),
                    url=url,
                    source=str(m.get("plugName") or m.get("source") or "auto"),
                    enabled=False,
                    last_message="从旧版 SQMusic 导入，请确认后启用",
                )
            )
            imported_monitors += 1

        await session.commit()

    return {"linked_tracks": linked_tracks, "imported_monitors": imported_monitors}
