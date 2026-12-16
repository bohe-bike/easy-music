from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select

from app.core.auth import get_setting_value
from app.core.database import AsyncSessionLocal
from app.models.db_models import DownloadTask, LibraryTrack, ParseBatch, ParseBatchItem, PlaylistMonitor
from app.models.schemas import DownloadCreateRequest, TrackItem
from app.providers.base import PlaylistParseResult
from app.providers.registry import registry
from app.services.downloader import download_manager
from app.services.matcher import build_norm_key, evaluate_candidates, extract_version_tag
from app.services.spotify_parser import is_spotify_url, parse_spotify_url

# Per-monitor sync lock to prevent concurrent manual + scheduled runs (#04)
_monitor_locks: dict[int, asyncio.Lock] = {}


def _get_monitor_lock(monitor_id: int) -> asyncio.Lock:
    lock = _monitor_locks.get(monitor_id)
    if lock is None:
        lock = asyncio.Lock()
        _monitor_locks[monitor_id] = lock
    return lock


async def resolve_effective_prefs(
    quality: Optional[str] = None,
    allow_fallback: Optional[bool] = None,
) -> tuple[str, bool]:
    """Merge explicit request params with persisted user defaults (#06)."""
    async with AsyncSessionLocal() as session:
        eff_q = quality if quality is not None else await get_setting_value(session, "download.default_quality", "auto")
        if allow_fallback is not None:
            eff_fb = allow_fallback
        else:
            eff_fb = (await get_setting_value(session, "download.allow_fallback", "true")) == "true"
    return eff_q or "auto", eff_fb


async def parse_any_url(url: str) -> PlaylistParseResult:
    """Unified URL parser shared by preview, monitor creation, first-enable, and sync (#03)."""
    if is_spotify_url(url):
        parsed = await parse_spotify_url(url)
        if not parsed:
            raise ValueError("未能从 Spotify 链接解析出曲目，请检查链接是否公开及海外代理配置")
        return parsed

    provider = registry.detect_url_provider(url)
    if not provider:
        raise ValueError("暂不支持该链接格式或对应音源未启用（支持酷我、网易云、QQ音乐、Spotify、YouTube Music）")
    parsed = await provider.parse_url(url)
    if not parsed:
        raise ValueError(f"未能从 {provider.display_name} 链接解析出曲目，请检查链接是否有效或公开")
    return parsed


def _batch_item_to_dict(item: ParseBatchItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "batch_id": item.batch_id,
        "position": item.position,
        "orig_source": item.orig_source,
        "orig_song_id": item.orig_song_id,
        "orig_title": item.orig_title,
        "orig_artist": item.orig_artist,
        "orig_album": item.orig_album,
        "orig_duration_ms": item.orig_duration_ms,
        "orig_cover_url": item.orig_cover_url,
        "orig_version_tag": item.orig_version_tag or "录音室版",
        "state": item.state,  # ready | in_library | needs_review | unmatched
        "checked": item.checked,
        "note": item.note,
        "selected_candidate": json.loads(item.selected_candidate_json or "{}"),
        "candidates": json.loads(item.candidates_json or "[]"),
        "library_track_id": item.library_track_id,
    }


async def _match_track_item(
    orig: TrackItem,
    lib_by_key: dict[str, LibraryTrack],
    quality: str = "auto",
    allow_fallback: bool = True,
    search_cache: Optional[dict[tuple[str, str], list[TrackItem]]] = None,
) -> dict[str, Any]:
    """
    Evaluate a single parsed track against local library and enabled sources (#06, #07, #13):
    - Keeps original kw / netease / ytmusic track as direct candidate.
    - Respects allow_fallback=False strictly (never calls external providers when disabled!).
    """
    ver = extract_version_tag(orig.title, orig.version_tag)
    nk = build_norm_key(orig.title, orig.artist, ver, orig.artists)

    offline_note = ""
    if nk in lib_by_key:
        lib_tr = lib_by_key[nk]
        if not lib_tr.is_offline:
            return {
                "state": "in_library",
                "checked": False,
                "note": f"已在曲库 ({lib_tr.audio_format.upper()})",
                "selected_candidate_json": "{}",
                "candidates_json": "[]",
                "library_track_id": lib_tr.id,
            }
        offline_note = "曲库记录暂时离线，可重新扫描或补档"

    candidates: list[TrackItem] = []
    # Preserve original downloadable source IDs including YouTube Music (#06)
    if orig.song_id and orig.source in ("kw", "ytmusic") and registry.is_enabled(orig.source):
        candidates.append(orig)
    elif orig.song_id and orig.source == "netease" and registry.is_enabled("netease") and not orig.is_trial_only:
        candidates.append(orig)
    elif orig.song_id and orig.source == "kg" and registry.is_enabled("kg") and registry.kg.cookie:
        candidates.append(orig)
    elif orig.song_id and orig.source == "qqvip" and registry.is_enabled("qqvip") and registry.qqvip.has_valid_cookie():
        candidates.append(orig)

    # Only query other providers if allow_fallback is explicitly True (#06)
    if allow_fallback and not (candidates and orig.source == "kw"):
        query = f"{orig.title} {orig.artist.split('&')[0].strip()}".strip()
        for pname in registry.priority_order:
            if not registry.is_enabled(pname):
                continue
            if pname == orig.source and candidates:
                continue
            if pname == "qqvip" and not registry.qqvip.has_valid_cookie():
                continue
            p = registry.get(pname)
            if not p:
                continue
            cache_key = (pname, query.lower())
            if search_cache is not None and cache_key in search_cache:
                found = search_cache[cache_key]
            else:
                try:
                    found, _ = await asyncio.wait_for(p.search_songs(query, page=1, page_size=5), timeout=12.0)
                except Exception:
                    found = []
                if search_cache is not None:
                    search_cache[cache_key] = found
            candidates.extend([s for s in found if not s.is_trial_only])
    elif not candidates and not allow_fallback:
        msg = "Spotify 仅提供元数据；当前已关闭跨源匹配，可开启换源后重搜" if orig.source == "spotify" else "原源不可直连下载且已关闭跨源匹配"
        return {
            "state": "unmatched",
            "checked": False,
            "note": msg,
            "selected_candidate_json": "{}",
            "candidates_json": "[]",
            "library_track_id": None,
        }

    decision = evaluate_candidates(
        orig_title=orig.title,
        orig_artist=orig.artist,
        orig_album=orig.album,
        orig_duration_ms=orig.duration_ms,
        orig_version_tag=ver,
        raw_candidates=candidates,
        requested_quality=quality,
    )

    if decision.status == "auto_ready" and decision.selected:
        note_str = f"{offline_note} · {decision.reason}" if offline_note else decision.reason
        return {
            "state": "ready",
            "checked": True,
            "note": note_str,
            "selected_candidate_json": json.dumps(decision.selected.to_dict(), ensure_ascii=False),
            "candidates_json": json.dumps([c.to_dict() for c in decision.candidates], ensure_ascii=False),
            "library_track_id": None,
        }
    if decision.status == "needs_review":
        note_str = f"{offline_note} · {decision.reason}" if offline_note else decision.reason
        return {
            "state": "needs_review",
            "checked": False,
            "note": note_str,
            "selected_candidate_json": json.dumps(decision.selected.to_dict(), ensure_ascii=False)
            if decision.selected
            else "{}",
            "candidates_json": json.dumps([c.to_dict() for c in decision.candidates], ensure_ascii=False),
            "library_track_id": None,
        }
    base_reason = decision.reason or "未匹配到可下载候选"
    return {
        "state": "unmatched",
        "checked": False,
        "note": f"{offline_note} · {base_reason}" if offline_note else base_reason,
        "selected_candidate_json": "{}",
        "candidates_json": "[]",
        "library_track_id": None,
    }


async def _create_batch_from_tracks(
    kind: str,
    source: str,
    name: str,
    origin_url: str,
    cover_url: str,
    tracks: list[TrackItem],
    quality: str = "auto",
    allow_fallback: bool = True,
    is_complete: bool = True,
    expected_total: int = 0,
    incomplete_reason: str = "",
) -> dict[str, Any]:
    """Run all network matching OUTSIDE the SQLite transaction with bounded concurrency (#13)."""
    batch_id = uuid.uuid4().hex[:12]

    # 1. Read local library index quickly, then release DB session before network calls (#13)
    async with AsyncSessionLocal() as session:
        lib_rows = (await session.execute(select(LibraryTrack))).scalars().all()
        lib_by_key = {r.norm_key: r for r in lib_rows if r.norm_key}

    # 2. Match tracks concurrently with semaphore(5) + in-batch search cache (#13)
    sem = asyncio.Semaphore(5)
    search_cache: dict[tuple[str, str], list[TrackItem]] = {}

    async def _match_one(idx: int, tr: TrackItem):
        async with sem:
            ver = extract_version_tag(tr.title, tr.version_tag)
            matched = await _match_track_item(
                tr, lib_by_key, quality=quality, allow_fallback=allow_fallback, search_cache=search_cache
            )
            return idx, tr, ver, matched

    matched_results = await asyncio.gather(*(_match_one(i, t) for i, t in enumerate(tracks)))

    # 3. Single short write transaction to persist batch & items
    async with AsyncSessionLocal() as session:
        batch = ParseBatch(
            id=batch_id,
            kind=kind,
            source=source,
            name=name,
            origin_url=origin_url,
            cover_url=cover_url,
            quality=quality,
            allow_fallback=allow_fallback,
            is_complete=is_complete,
            expected_total=expected_total or len(tracks),
            incomplete_reason=incomplete_reason,
            status="ready",
        )
        session.add(batch)
        for idx, tr, ver, matched in matched_results:
            session.add(
                ParseBatchItem(
                    id=f"{batch_id}_{idx:04d}_{uuid.uuid4().hex[:6]}",
                    batch_id=batch_id,
                    position=idx,
                    orig_source=tr.source,
                    orig_song_id=tr.song_id,
                    orig_title=tr.title,
                    orig_artist=tr.artist,
                    orig_album=tr.album,
                    orig_duration_ms=tr.duration_ms,
                    orig_cover_url=tr.cover_url,
                    orig_version_tag=ver,
                    **matched,
                )
            )
        await session.commit()

    return await get_parse_batch(batch_id)


async def preview_url(
    url: str,
    quality: Optional[str] = None,
    allow_fallback: Optional[bool] = None,
) -> dict[str, Any]:
    eff_q, eff_fb = await resolve_effective_prefs(quality, allow_fallback)
    parsed = await parse_any_url(url)
    if not parsed.tracks:
        raise ValueError("链接解析成功但歌单曲目为空")
    return await _create_batch_from_tracks(
        kind="url",
        source=parsed.source,
        name=parsed.name,
        origin_url=url,
        cover_url=parsed.cover_url,
        tracks=parsed.tracks,
        quality=eff_q,
        allow_fallback=eff_fb,
        is_complete=bool(parsed.is_complete),
        expected_total=int(parsed.expected_total or len(parsed.tracks)),
        incomplete_reason=parsed.incomplete_reason or "",
    )


def _parse_text_lines(text: str) -> list[TrackItem]:
    tracks: list[TrackItem] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = re.sub(r"^\d+[\.\)、]\s*", "", line)
        parts = re.split(r"\s*[-–—]\s*", line, maxsplit=1)
        title = parts[0].strip()
        artist = parts[1].strip() if len(parts) > 1 else ""
        if not title:
            continue
        tracks.append(
            TrackItem(
                source="text",
                song_id="",
                title=title,
                artist=artist,
                artists=[artist] if artist else [],
                version_tag=extract_version_tag(title),
            )
        )
    return tracks


async def preview_text(
    text: str,
    name: str = "文本批量导入",
    quality: Optional[str] = None,
    allow_fallback: Optional[bool] = None,
) -> dict[str, Any]:
    eff_q, eff_fb = await resolve_effective_prefs(quality, allow_fallback)
    tracks = _parse_text_lines(text)
    if not tracks:
        raise ValueError("未解析出有效曲目，请按每行「歌名 - 歌手」格式输入")
    return await _create_batch_from_tracks(
        kind="text",
        source="text",
        name=name,
        origin_url="",
        cover_url="",
        tracks=tracks,
        quality=eff_q,
        allow_fallback=eff_fb,
    )


async def get_parse_batch(batch_id: str) -> dict[str, Any]:
    async with AsyncSessionLocal() as session:
        batch = await session.get(ParseBatch, batch_id)
        if not batch:
            raise KeyError("预览批次不存在或已过期，请重新解析")
        items = (
            await session.execute(
                select(ParseBatchItem)
                .where(ParseBatchItem.batch_id == batch_id)
                .order_by(ParseBatchItem.position.asc())
            )
        ).scalars().all()

    counts = {"all": len(items), "ready": 0, "in_library": 0, "needs_review": 0, "unmatched": 0, "checked": 0}
    for it in items:
        if it.state in counts:
            counts[it.state] += 1
        if it.checked:
            counts["checked"] += 1

    return {
        "id": batch.id,
        "kind": batch.kind,
        "source": batch.source,
        "name": batch.name,
        "origin_url": batch.origin_url,
        "cover_url": batch.cover_url,
        "quality": batch.quality,
        "allow_fallback": bool(batch.allow_fallback),
        "is_complete": bool(batch.is_complete),
        "expected_total": int(batch.expected_total or len(items)),
        "incomplete_reason": batch.incomplete_reason or "",
        "status": batch.status,
        "counts": counts,
        "items": [_batch_item_to_dict(it) for it in items],
        "created_at": batch.created_at.isoformat() if batch.created_at else None,
    }


async def select_item_version(batch_id: str, item_id: str, candidate_index: Optional[int], checked: bool = True) -> dict[str, Any]:
    async with AsyncSessionLocal() as session:
        item = await session.get(ParseBatchItem, item_id)
        if not item or item.batch_id != batch_id:
            raise KeyError("未找到对应曲目")
        if candidate_index is None:
            item.checked = False
            await session.commit()
            return _batch_item_to_dict(item)
        candidates = json.loads(item.candidates_json or "[]")
        if candidate_index < 0 or candidate_index >= len(candidates):
            raise ValueError("候选索引无效")
        chosen = candidates[candidate_index]
        # Mark explicitly confirmed by user so submit preserves chosen_quality (#08)
        chosen["user_confirmed"] = True
        item.selected_candidate_json = json.dumps(chosen, ensure_ascii=False)
        item.state = "ready"
        item.checked = checked
        item.note = f"已人工确认：{chosen.get('version_tag', '录音室版')} ({chosen.get('chosen_quality', 'auto').upper()})"
        await session.commit()
        return _batch_item_to_dict(item)


async def research_batch_item(
    batch_id: str,
    item_id: str,
    title: str,
    artist: str = "",
    allow_fallback_once: Optional[bool] = None,
) -> dict[str, Any]:
    """Edit title/artist of an unmatched/review item and re-search respecting batch fallback pref (or one-time override) (#06)."""
    async with AsyncSessionLocal() as session:
        batch = await session.get(ParseBatch, batch_id)
        item = await session.get(ParseBatchItem, item_id)
        if not batch or not item or item.batch_id != batch_id:
            raise KeyError("未找到对应曲目")
        lib_rows = (await session.execute(select(LibraryTrack))).scalars().all()
        lib_by_key = {r.norm_key: r for r in lib_rows if r.norm_key}
        batch_quality = batch.quality
        batch_allow_fb = bool(batch.allow_fallback)

    eff_allow_fb = batch_allow_fb if allow_fallback_once is None else bool(allow_fallback_once)
    clean_title = title.strip()
    clean_artist = artist.strip()
    ver = extract_version_tag(clean_title)
    tr = TrackItem(
        source=item.orig_source or "text",
        song_id=item.orig_song_id or "",
        title=clean_title,
        artist=clean_artist,
        album=item.orig_album,
        duration_ms=item.orig_duration_ms,
        version_tag=ver,
    )
    matched = await _match_track_item(tr, lib_by_key, quality=batch_quality, allow_fallback=eff_allow_fb)

    async with AsyncSessionLocal() as session:
        db_item = await session.get(ParseBatchItem, item_id)
        if not db_item:
            raise KeyError("未找到对应曲目")
        db_item.orig_title = clean_title
        db_item.orig_artist = clean_artist
        db_item.orig_version_tag = ver
        for k, v in matched.items():
            setattr(db_item, k, v)
        await session.commit()
        return _batch_item_to_dict(db_item)


async def submit_batch_items(batch_id: str, item_ids: list[str], quality: Optional[str] = None) -> dict[str, Any]:
    """
    Submit ONLY ready items explicitly selected by ID (#08):
    - Rejects empty selection.
    - Rejects/skips unconfirmed needs_review / unmatched / in_library items.
    - Preserves per-item user-confirmed quality (does not overwrite downgraded 320k back to flac!).
    """
    if not item_ids:
        raise ValueError("请至少勾选 1 首歌曲后再提交下载")

    async with AsyncSessionLocal() as session:
        batch = await session.get(ParseBatch, batch_id)
        if not batch:
            raise ValueError("预览批次不存在或已过期")
        items = (
            await session.execute(
                select(ParseBatchItem).where(
                    ParseBatchItem.batch_id == batch_id,
                    ParseBatchItem.id.in_(item_ids),
                    ParseBatchItem.state == "ready",  # Strictly only ready items (#08)
                )
            )
        ).scalars().all()
        batch_q = batch.quality
        batch_allow_fb = bool(batch.allow_fallback)

    if not items:
        raise ValueError("所选曲目中没有处于「可入队」状态的项，请先完成版本核对")

    eff_q, eff_fb = await resolve_effective_prefs(quality or batch_q, batch_allow_fb)

    created = 0
    reused = 0
    task_ids: list[int] = []
    for item in items:
        sel = json.loads(item.selected_candidate_json or "{}")
        track_dict = sel.get("track") or {}
        if not track_dict.get("song_id"):
            continue

        # If user explicitly confirmed a candidate (e.g. accepted 320k downgrade), honor chosen_quality (#08)
        chosen_q = sel.get("chosen_quality") or ""
        if sel.get("user_confirmed") and chosen_q:
            task_quality = chosen_q
        elif eff_q == "auto" and chosen_q:
            task_quality = chosen_q
        else:
            task_quality = eff_q

        ver_tag = sel.get("version_tag") or item.orig_version_tag
        if ver_tag in ("录音室版", "原版"):
            ver_tag = ""

        req = DownloadCreateRequest(
            source=track_dict["source"],
            song_id=track_dict["song_id"],
            title=track_dict.get("title") or item.orig_title,
            artist=track_dict.get("artist") or item.orig_artist,
            album=track_dict.get("album") or item.orig_album,
            album_id=track_dict.get("album_id") or "",
            cover_url=track_dict.get("cover_url") or item.orig_cover_url,
            duration_ms=track_dict.get("duration_ms") or item.orig_duration_ms,
            quality=task_quality,
            version_tag=ver_tag,
            allow_fallback=eff_fb,
            extra={
                "origin_source": item.orig_source or track_dict["source"],
                "origin_song_id": item.orig_song_id or track_dict["song_id"],
            },
        )
        task, is_new = await download_manager.enqueue(req)
        task_ids.append(task.id)
        if is_new:
            created += 1
        else:
            reused += 1

    return {"created": created, "reused": reused, "task_ids": task_ids}


async def sync_monitor(monitor_id: int) -> dict[str, Any]:
    """
    Incremental playlist subscription sync with baseline protection & retryable pending items (#03, #04):
    - Per-monitor lock prevents concurrent manual & scheduled runs.
    - If baseline_initialized is False, establishes baseline ONLY (0 old tracks enqueued!).
    - Temporary unmatched tracks are kept in pending_tracks_json and retried next sync.
    - Version conflicts create persistent needs_review DownloadTasks so user can confirm them.
    """
    async with _get_monitor_lock(monitor_id):
        async with AsyncSessionLocal() as session:
            mon = await session.get(PlaylistMonitor, monitor_id)
            if not mon:
                raise KeyError("订阅不存在")
            url = mon.url
            known_ids = set(json.loads(mon.known_track_ids_json or "[]"))
            pending_ids = set(json.loads(mon.pending_tracks_json or "[]"))
            baseline_ok = bool(mon.baseline_initialized)
            quality = mon.quality
            allow_fb = mon.cross_source_fallback

        parsed = await parse_any_url(url)
        missing_ids = sum(1 for t in parsed.tracks if not (t.song_id or "").strip())
        current_ids = list(dict.fromkeys(f"{t.source}:{t.song_id}" for t in parsed.tracks if t.song_id))

        # Guard BOTH initial baseline AND ongoing incremental sync against empty/incomplete/missing-ID snapshots (#01)
        if not current_ids or not parsed.is_complete or missing_ids > 0:
            if missing_ids > 0:
                msg = f"歌单中有 {missing_ids} 首曲目缺少可识别 ID，本次跳过同步以保护基准"
            elif current_ids and not parsed.is_complete:
                msg = parsed.incomplete_reason or "清单不完整，本次跳过同步以保护基准"
            else:
                msg = "拉取到空歌单，本次跳过同步以保护基准"
            prev_track_count = 0
            async with AsyncSessionLocal() as session:
                mon = await session.get(PlaylistMonitor, monitor_id)
                if mon:
                    prev_track_count = mon.track_count
                    mon.last_synced_at = datetime.utcnow()
                    mon.last_message = f"清单不完整（已获取 {len(current_ids)}/{parsed.expected_total or '?'} 首），已保留上次完整快照：{msg}"
                    await session.commit()
            return {
                "track_count": prev_track_count if baseline_ok else len(current_ids),
                "new_enqueued": 0,
                "reused": 0,
                "needs_review": 0,
                "pending_retry": len(pending_ids),
                "baseline_established": False,
                "skipped_incomplete": True,
                "message": msg,
            }

        # If baseline was never established (e.g. migrated monitor or prior parse error), build baseline ONLY (#03)
        if not baseline_ok:
            mon_enabled = False
            async with AsyncSessionLocal() as session:
                mon = await session.get(PlaylistMonitor, monitor_id)
                if mon:
                    mon.name = mon.name or parsed.name
                    mon.source = parsed.source
                    mon.known_track_ids_json = json.dumps(current_ids, ensure_ascii=False)
                    mon.pending_tracks_json = "[]"
                    mon.baseline_initialized = True
                    mon.track_count = len(current_ids)
                    mon.last_new_count = 0
                    mon.last_review_count = 0
                    mon.last_synced_at = datetime.utcnow()
                    mon_enabled = bool(mon.enabled)
                    mon.last_message = (
                        f"已建立基准（共 {len(current_ids)} 首），今后仅同步新增"
                        if mon_enabled
                        else f"已建立基准（共 {len(current_ids)} 首），当前仍为暂停状态，可手动启用定时同步"
                    )
                    await session.commit()
            return {
                "track_count": len(current_ids),
                "new_enqueued": 0,
                "needs_review": 0,
                "baseline_established": True,
                "enabled": mon_enabled,
            }

        # Process newly added tracks PLUS previously unmatched pending tracks, deduplicated by (source, song_id) (#04)
        to_process: list[TrackItem] = []
        seen_tids: set[str] = set()
        for t in parsed.tracks:
            if not t.song_id:
                continue
            tid = f"{t.source}:{t.song_id}"
            if tid in seen_tids:
                continue
            if tid not in known_ids or tid in pending_ids:
                seen_tids.add(tid)
                to_process.append(t)

        async with AsyncSessionLocal() as session:
            lib_rows = (await session.execute(select(LibraryTrack))).scalars().all()
            lib_by_key = {r.norm_key: r for r in lib_rows if r.norm_key}

        enqueued = 0
        reused = 0
        review_cnt = 0
        still_pending: set[str] = set()
        handled_now: set[str] = set()
        search_cache: dict[tuple[str, str], list[TrackItem]] = {}

        for tr in to_process:
            tid = f"{tr.source}:{tr.song_id}"
            ver = extract_version_tag(tr.title, tr.version_tag)
            nk = build_norm_key(tr.title, tr.artist, ver, tr.artists)
            lib_tr = lib_by_key.get(nk)
            if lib_tr and lib_tr.is_offline:
                # Track exists in DB but storage is currently offline: keep pending, do not mark handled or re-download
                still_pending.add(tid)
                continue

            matched = await _match_track_item(
                tr, lib_by_key, quality=quality, allow_fallback=allow_fb, search_cache=search_cache
            )
            if matched["state"] == "in_library":
                handled_now.add(tid)
            elif matched["state"] == "ready":
                sel = json.loads(matched["selected_candidate_json"])
                td = sel.get("track") or {}
                if td.get("song_id"):
                    ver_tag = sel.get("version_tag") or tr.version_tag
                    if ver_tag in ("录音室版", "原版"):
                        ver_tag = ""
                    _, is_new = await download_manager.enqueue(
                        DownloadCreateRequest(
                            source=td["source"],
                            song_id=td["song_id"],
                            title=td.get("title") or tr.title,
                            artist=td.get("artist") or tr.artist,
                            album=td.get("album") or tr.album,
                            cover_url=td.get("cover_url") or tr.cover_url,
                            duration_ms=td.get("duration_ms") or tr.duration_ms,
                            quality=quality,
                            version_tag=ver_tag,
                            allow_fallback=allow_fb,
                            extra={
                                "origin_source": tr.source,
                                "origin_song_id": tr.song_id,
                            },
                        )
                    )
                    if is_new:
                        enqueued += 1
                    else:
                        reused += 1
                    handled_now.add(tid)
            elif matched["state"] == "needs_review":
                # Persist review item as a needs_review DownloadTask (deduplicated by active source+song_id) (#04)
                cands = json.loads(matched["candidates_json"] or "[]")
                async with AsyncSessionLocal() as session:
                    existing_review = (
                        await session.execute(
                            select(DownloadTask).where(
                                DownloadTask.source == tr.source,
                                DownloadTask.song_id == tr.song_id,
                                DownloadTask.status == "needs_review",
                            )
                        )
                    ).scalars().first()
                    if existing_review:
                        existing_review.candidates_json = json.dumps(cands, ensure_ascii=False)
                        existing_review.message = matched["note"]
                        await session.commit()
                    else:
                        session.add(
                            DownloadTask(
                                source=tr.source,
                                song_id=tr.song_id,
                                title=tr.title,
                                artist=tr.artist,
                                album=tr.album,
                                cover_url=tr.cover_url,
                                duration_ms=tr.duration_ms,
                                quality=quality,
                                allow_fallback=allow_fb,
                                status="needs_review",
                                stage="订阅新增 · 待核对版本",
                                message=matched["note"],
                                candidates_json=json.dumps(cands, ensure_ascii=False),
                                extra_json=json.dumps(
                                    {"origin_source": tr.source, "origin_song_id": tr.song_id},
                                    ensure_ascii=False,
                                ),
                            )
                        )
                        await session.commit()
                        review_cnt += 1
                handled_now.add(tid)
            else:
                # Temporary match failure -> keep in pending so next sync retries (#04)
                still_pending.add(tid)

        # Merge handled items into known_ids; keep current snapshot IDs for already-known tracks
        updated_known = (known_ids | handled_now | (set(current_ids) - still_pending))
        async with AsyncSessionLocal() as session:
            mon = await session.get(PlaylistMonitor, monitor_id)
            if mon:
                mon.name = mon.name or parsed.name
                mon.source = parsed.source
                mon.known_track_ids_json = json.dumps(sorted(updated_known), ensure_ascii=False)
                mon.pending_tracks_json = json.dumps(sorted(still_pending), ensure_ascii=False)
                mon.track_count = len(parsed.tracks)
                mon.last_new_count = enqueued
                mon.last_review_count = review_cnt
                mon.last_synced_at = datetime.utcnow()
                parts = [f"新增入队 {enqueued} 首"]
                if reused:
                    parts.append(f"复用活动任务 {reused} 首")
                if review_cnt:
                    parts.append(f"待核对 {review_cnt} 首")
                if still_pending:
                    parts.append(f"暂未匹配待重试 {len(still_pending)} 首")
                mon.last_message = "同步完成：" + "，".join(parts)
                await session.commit()

        return {
            "track_count": len(parsed.tracks),
            "new_enqueued": enqueued,
            "reused": reused,
            "needs_review": review_cnt,
            "pending_retry": len(still_pending),
        }
