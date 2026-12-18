from __future__ import annotations

import json
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import desc, select

from app.core.auth import require_auth
from app.core.database import AsyncSessionLocal
from app.core.network import create_http_client
from app.models.db_models import LibraryTrack, ParseBatch, ParseBatchItem, PlaylistMonitor
from app.models.schemas import (
    MonitorCreateRequest,
    ParseResearchItemRequest,
    ParseSelectVersionRequest,
    ParseSubmitRequest,
    ParseTextRequest,
    ParseUrlRequest,
)
from app.providers.registry import registry
from app.services.lrclib import fetch_lrclib_lyric
from app.services.matcher import build_norm_key, evaluate_candidates
from app.services.stream_fallback import resolve_cross_source_stream
from app.services.parser import (
    get_parse_batch,
    parse_any_url,
    preview_text,
    preview_url,
    research_batch_item,
    resolve_effective_prefs,
    select_item_version,
    submit_batch_items,
    sync_monitor,
)
from app.services.recommend import (
    dismiss_recommendation,
    get_daily_recommendations,
    refresh_daily_recommendations,
    undo_dismiss_recommendation,
)

router = APIRouter(prefix="/api", tags=["music"])


# ---------------- Search & Metadata ----------------
@router.get("/search", dependencies=[Depends(require_auth)])
async def search_music(
    q: str = Query(..., min_length=1),
    source: str = Query(default="kw"),
    kind: str = Query(default="song"),  # song | artist | album
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
):
    provider = registry.get(source)
    if not provider or not registry.is_enabled(source):
        # Fallback to first enabled provider
        enabled = registry.enabled_providers()
        if not enabled:
            raise HTTPException(status_code=503, detail="当前无已启用的音源")
        provider = enabled[0]

    try:
        if kind == "artist":
            items, total = await provider.search_artists(q, page=page, page_size=page_size)
            has_more = (page * page_size) < total
            return {"source": provider.name, "kind": kind, "total": total, "has_more": has_more, "items": [i.model_dump() for i in items]}
        if kind == "album":
            items, total = await provider.search_albums(q, page=page, page_size=page_size)
            has_more = (page * page_size) < total
            return {"source": provider.name, "kind": kind, "total": total, "has_more": has_more, "items": [i.model_dump() for i in items]}

        songs, total = await provider.search_songs(q, page=page, page_size=page_size)
        has_more = (page * page_size) < total
        # Mark tracks already in local library (exclude offline/unmounted tracks)
        async with AsyncSessionLocal() as session:
            lib_rows = (
                await session.execute(
                    select(LibraryTrack.norm_key, LibraryTrack.id).where(LibraryTrack.is_offline == False)  # noqa: E712
                )
            ).all()
            lib_map = {nk: lid for nk, lid in lib_rows if nk}

        out = []
        for s in songs:
            nk = build_norm_key(s.title, s.artist, s.version_tag, s.artists)
            if nk in lib_map:
                s.in_library = True
                s.library_track_id = lib_map[nk]
            out.append(s.model_dump())
        return {"source": provider.name, "kind": "song", "total": total, "has_more": has_more, "items": out}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"{provider.display_name}搜索失败: {exc}")


@router.get("/search/tips", dependencies=[Depends(require_auth)])
async def search_tips(q: str = Query(..., min_length=1), source: str = Query(default="kw")):
    provider = registry.get(source) or registry.kw
    return {"tips": await provider.search_tips(q)}


@router.get("/artist/{source}/{artist_id}", dependencies=[Depends(require_auth)])
async def artist_detail(
    source: str,
    artist_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
):
    p = registry.get(source)
    if not p:
        raise HTTPException(status_code=404, detail="未知音源")
    songs = await p.get_artist_songs(artist_id, page=page, page_size=page_size)
    albums = await p.get_artist_albums(artist_id) if page == 1 else []
    return {
        "source": source,
        "artist_id": artist_id,
        "page": page,
        "page_size": page_size,
        "has_more": len(songs) >= page_size,
        "songs": [s.model_dump() for s in songs],
        "albums": [a.model_dump() for a in albums],
    }


@router.get("/album/{source}/{album_id}", dependencies=[Depends(require_auth)])
async def album_detail(source: str, album_id: str):
    p = registry.get(source)
    if not p:
        raise HTTPException(status_code=404, detail="未知音源")
    album, tracks = await p.get_album_detail(album_id)
    if not album:
        raise HTTPException(status_code=404, detail="未找到专辑")
    return {"album": album.model_dump(), "tracks": [t.model_dump() for t in tracks]}


@router.get("/lyric/{source}/{song_id}", dependencies=[Depends(require_auth)])
async def get_song_lyric(
    source: str,
    song_id: str,
    title: str = "",
    artist: str = "",
    album: str = "",
    duration_ms: int = Query(default=0),
    version_tag: str = Query(default=""),
):
    p = registry.get(source)
    lrc = ""
    if p and registry.is_enabled(source):
        try:
            lrc = await p.get_lyric(song_id)
        except Exception:
            lrc = ""
    if not lrc and title:
        for pname in registry.priority_order:
            if pname == source or not registry.is_enabled(pname):
                continue
            alt_p = registry.get(pname)
            if not alt_p:
                continue
            try:
                found, _ = await alt_p.search_songs(f"{title} {artist}".strip(), page=1, page_size=5)
                dec = evaluate_candidates(title, artist, album, duration_ms, version_tag, found, requested_quality="auto")
                if dec.status == "auto_ready" and dec.selected:
                    lrc = await alt_p.get_lyric(dec.selected.track.song_id)
                    if lrc:
                        break
            except Exception:
                continue
    if not lrc and title:
        lrc = await fetch_lrclib_lyric(title, artist, album=album, duration_ms=duration_ms, version_tag=version_tag)
    return {"lyric": lrc}


@router.post("/stream/{source}/{song_id}/warm", dependencies=[Depends(require_auth)])
async def warm_online_stream(
    source: str,
    song_id: str,
    quality: str = Query(default="320k"),
    title: str = Query(default=""),
    artist: str = Query(default=""),
    album: str = Query(default=""),
    duration_ms: int = Query(default=0),
    version_tag: str = Query(default=""),
):
    """Pre-resolve and cache the next track's playable stream URL to minimize track-switch gap on mobile."""
    stream_res, _ = await resolve_cross_source_stream(
        source=source,
        song_id=song_id,
        title=title,
        artist=artist,
        album=album,
        duration_ms=duration_ms,
        version_tag=version_tag,
        quality=quality,
        use_cache=True,
    )
    if not stream_res or not stream_res.url:
        return {"ok": False, "resolved_source": "", "is_trial": False}
    return {
        "ok": True,
        "resolved_source": stream_res.resolved_source or source,
        "is_trial": bool(stream_res.is_trial),
    }


@router.get("/stream/{source}/{song_id}", dependencies=[Depends(require_auth)])
async def proxy_online_stream(
    source: str,
    song_id: str,
    request: Request,
    quality: str = Query(default="320k"),
    title: str = Query(default=""),
    artist: str = Query(default=""),
    album: str = Query(default=""),
    duration_ms: int = Query(default=0),
    version_tag: str = Query(default=""),
):
    """Stream online preview audio through backend using unified proxy client & multi-source verified fallback (#07, #10)."""
    async def _open_upstream(use_cache_flag: bool):
        st, _ = await resolve_cross_source_stream(
            source=source,
            song_id=song_id,
            title=title,
            artist=artist,
            album=album,
            duration_ms=duration_ms,
            version_tag=version_tag,
            quality=quality,
            use_cache=use_cache_flag,
        )
        if not st or not st.url:
            return None, None, None
        rh = dict(st.headers or {})
        if "range" in request.headers:
            rh["Range"] = request.headers["range"]
        ov = (st.resolved_source or source) == "ytmusic"
        cli = await create_http_client(
            overseas=ov,
            url_hint=st.url,
            timeout=httpx.Timeout(15.0, read=60.0),
            headers=rh,
        )
        try:
            up = await cli.send(cli.build_request("GET", st.url, headers=rh), stream=True)
            return st, cli, up
        except Exception:
            await cli.aclose()
            return st, None, None

    stream_res, client, upstream = await _open_upstream(use_cache_flag=True)
    # If cached direct URL expired or failed (>=400 or transport error), re-resolve once bypassing cache (P1-07)
    if upstream is None or upstream.status_code >= 400:
        if upstream is not None:
            await upstream.aclose()
        if client is not None:
            await client.aclose()
        stream_res, client, upstream = await _open_upstream(use_cache_flag=False)

    if not stream_res or not stream_res.url or upstream is None or client is None:
        raise HTTPException(status_code=404, detail="当前曲目暂无法获取试听直链")

    resp_headers = {
        "Accept-Ranges": "bytes",
        "X-Resolved-Source": stream_res.resolved_source or source,
        "X-Is-Trial": "true" if stream_res.is_trial else "false",
    }
    for h in ("content-length", "content-range", "content-type"):
        if h in upstream.headers:
            resp_headers[h] = upstream.headers[h]
    resp_headers.setdefault("content-type", "audio/flac" if stream_res.audio_format == "flac" else "audio/mpeg")

    async def body_iter():
        try:
            async for chunk in upstream.aiter_bytes(32768):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(body_iter(), status_code=upstream.status_code, headers=resp_headers)


# ---------------- Daily Recommendations ----------------
@router.get("/recommend/daily", dependencies=[Depends(require_auth)])
async def daily_recommend(batch_no: Optional[int] = Query(default=None)):
    return await get_daily_recommendations(batch_no=batch_no)


@router.post("/recommend/refresh", dependencies=[Depends(require_auth)])
async def daily_recommend_refresh(mode: Optional[str] = Query(default=None)):
    return await refresh_daily_recommendations(mode=mode)


@router.post("/recommend/{rec_id}/dismiss", dependencies=[Depends(require_auth)])
async def daily_recommend_dismiss(rec_id: int):
    return await dismiss_recommendation(rec_id)


@router.post("/recommend/{rec_id}/undo-dismiss", dependencies=[Depends(require_auth)])
async def daily_recommend_undo_dismiss(rec_id: int):
    return await undo_dismiss_recommendation(rec_id)


# ---------------- Import Preview & Version Picker (§5.4) ----------------
@router.post("/parse/url", dependencies=[Depends(require_auth)])
async def parse_playlist_url(payload: ParseUrlRequest):
    try:
        return await preview_url(payload.url.strip(), quality=payload.quality, allow_fallback=payload.allow_fallback)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"解析失败: {exc}")


@router.post("/parse/text", dependencies=[Depends(require_auth)])
async def parse_playlist_text(payload: ParseTextRequest):
    try:
        return await preview_text(
            payload.text, name=payload.name, quality=payload.quality, allow_fallback=payload.allow_fallback
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/parse/{batch_id}", dependencies=[Depends(require_auth)])
async def get_batch(batch_id: str):
    try:
        return await get_parse_batch(batch_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/parse/{batch_id}/select-version", dependencies=[Depends(require_auth)])
async def select_version(batch_id: str, payload: ParseSelectVersionRequest):
    try:
        item = await select_item_version(batch_id, payload.item_id, payload.candidate_index, payload.checked)
        batch = await get_parse_batch(batch_id)
        return {"item": item, "counts": batch["counts"]}
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/parse/{batch_id}/research", dependencies=[Depends(require_auth)])
async def research_item(batch_id: str, payload: ParseResearchItemRequest):
    try:
        item = await research_batch_item(
            batch_id,
            payload.item_id,
            payload.title,
            payload.artist,
            allow_fallback_once=payload.allow_fallback_once,
        )
        batch = await get_parse_batch(batch_id)
        return {"item": item, "counts": batch["counts"]}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/parse/{batch_id}/submit", dependencies=[Depends(require_auth)])
async def submit_batch(batch_id: str, payload: ParseSubmitRequest):
    try:
        return await submit_batch_items(batch_id, payload.item_ids, quality=payload.quality)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------------- Playlist Monitors ----------------
@router.get("/monitors", dependencies=[Depends(require_auth)])
async def list_monitors():
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(select(PlaylistMonitor).order_by(desc(PlaylistMonitor.id)))).scalars().all()
    return {
        "items": [
            {
                "id": m.id,
                "name": m.name,
                "url": m.url,
                "source": m.source,
                "quality": m.quality,
                "cross_source_fallback": m.cross_source_fallback,
                "enabled": m.enabled,
                "interval_minutes": m.interval_minutes,
                "track_count": m.track_count,
                "last_new_count": m.last_new_count,
                "last_review_count": m.last_review_count,
                "last_synced_at": m.last_synced_at.isoformat() if m.last_synced_at else None,
                "last_message": m.last_message,
            }
            for m in rows
        ]
    }


@router.post("/monitors", dependencies=[Depends(require_auth)])
async def create_monitor(payload: MonitorCreateRequest):
    """Create playlist subscription using unified parse_any_url & baseline_initialized (#03)."""
    url_clean = payload.url.strip()
    source = "auto"
    known_ids: list[str] = []
    name = payload.name.strip()
    baseline_ok = False
    init_err = ""
    batch_quality: Optional[str] = None
    batch_allow_fb: Optional[bool] = None

    # 1. If preview batch matches URL, reuse ALL original track IDs ONLY if the batch snapshot is complete & has all IDs (#01, #03)
    batch_incomplete = False
    if payload.batch_id:
        async with AsyncSessionLocal() as session:
            batch = await session.get(ParseBatch, payload.batch_id)
            if batch and batch.origin_url.strip() == url_clean:
                b_items = (
                    await session.execute(select(ParseBatchItem).where(ParseBatchItem.batch_id == payload.batch_id))
                ).scalars().all()
                source = batch.source
                name = name or batch.name
                batch_quality = batch.quality
                batch_allow_fb = bool(batch.allow_fallback)
                missing_item_ids = sum(1 for it in b_items if not (it.orig_song_id or "").strip())
                known_ids = list(dict.fromkeys(f"{it.orig_source}:{it.orig_song_id}" for it in b_items if it.orig_song_id))
                is_legacy_batch = (not batch.is_complete) and ("历史批次" in (batch.incomplete_reason or ""))
                if is_legacy_batch:
                    # Legacy batch lacks completeness proof -> re-parse live in step 2 (#01)
                    baseline_ok = False
                    known_ids = []
                elif not batch.is_complete:
                    batch_incomplete = True
                    baseline_ok = False
                    known_ids = []
                    init_err = (
                        batch.incomplete_reason
                        or f"已获取 {len(b_items)}/{batch.expected_total or '?'} 首，清单不完整，订阅已暂停等待完整同步"
                    )
                elif missing_item_ids > 0:
                    batch_incomplete = True
                    baseline_ok = False
                    known_ids = []
                    init_err = f"预览批次中有 {missing_item_ids} 首曲目缺少可识别 ID，暂未建立基准"
                elif known_ids:
                    baseline_ok = True
                else:
                    init_err = "预览批次中无有效曲目，暂未建立基准"

    # 2. Otherwise parse via unified parse_any_url (handles Spotify + all enabled providers!)
    if not baseline_ok and not batch_incomplete:
        try:
            parsed = await parse_any_url(url_clean)
            source = parsed.source
            name = name or parsed.name
            missing_ids = sum(1 for t in parsed.tracks if not (t.song_id or "").strip())
            known_ids = list(dict.fromkeys(f"{t.source}:{t.song_id}" for t in parsed.tracks if t.song_id))
            if missing_ids > 0:
                baseline_ok = False
                known_ids = []
                init_err = f"歌单中有 {missing_ids} 首曲目缺少可识别 ID，暂未建立基准"
            elif known_ids and parsed.is_complete:
                baseline_ok = True
                init_err = ""
            elif known_ids and not parsed.is_complete:
                baseline_ok = False
                known_ids = []
                init_err = parsed.incomplete_reason or "歌单清单可能未完整拉取，暂未建立基准"
            else:
                baseline_ok = False
                init_err = "歌单解析结果为空，暂未建立基准（请确认歌单非空后手动同步）"
        except Exception as exc:
            init_err = str(exc)
            baseline_ok = False

    eff_quality, eff_fallback = await resolve_effective_prefs(
        payload.quality if payload.quality is not None else batch_quality,
        payload.cross_source_fallback if payload.cross_source_fallback is not None else batch_allow_fb,
    )

    if payload.sync_mode == "import_selected" and payload.batch_id and payload.selected_item_ids:
        await submit_batch_items(payload.batch_id, payload.selected_item_ids, quality=eff_quality)

    async with AsyncSessionLocal() as session:
        mon = PlaylistMonitor(
            name=name or "歌单订阅",
            url=url_clean,
            source=source,
            quality=eff_quality,
            cross_source_fallback=eff_fallback,
            enabled=baseline_ok,  # Keep paused if initial baseline parse failed (#03)
            interval_minutes=max(15, payload.interval_minutes),
            known_track_ids_json=json.dumps(known_ids, ensure_ascii=False),
            pending_tracks_json="[]",
            baseline_initialized=baseline_ok,
            track_count=len(known_ids),
            last_message=(
                f"初始化基准失败（已暂停）：{init_err}"
                if not baseline_ok
                else ("已保存订阅并建立基准，仅同步今后新增" if payload.sync_mode == "future_only" else "已保存订阅并导入所选曲目")
            ),
        )
        session.add(mon)
        await session.commit()
        await session.refresh(mon)
        return {"id": mon.id, "name": mon.name, "baseline_initialized": baseline_ok, "track_count": len(known_ids)}


@router.post("/monitors/{monitor_id}/toggle", dependencies=[Depends(require_auth)])
async def toggle_monitor(monitor_id: int):
    async with AsyncSessionLocal() as session:
        mon = await session.get(PlaylistMonitor, monitor_id)
        if not mon:
            raise HTTPException(status_code=404, detail="订阅不存在")
        mon.enabled = not mon.enabled
        await session.commit()
        return {"id": mon.id, "enabled": mon.enabled}


@router.post("/monitors/{monitor_id}/sync", dependencies=[Depends(require_auth)])
async def trigger_monitor_sync(monitor_id: int):
    try:
        return await sync_monitor(monitor_id)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/monitors/{monitor_id}", dependencies=[Depends(require_auth)])
async def delete_monitor(monitor_id: int):
    async with AsyncSessionLocal() as session:
        mon = await session.get(PlaylistMonitor, monitor_id)
        if mon:
            await session.delete(mon)
            await session.commit()
    return {"ok": True}
