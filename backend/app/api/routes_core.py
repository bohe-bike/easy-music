from __future__ import annotations

import asyncio
import json
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from sqlalchemy import delete, desc, select
from sse_starlette.sse import EventSourceResponse

from app.core.auth import (
    get_setting_value,
    is_auth_enabled,
    issue_token,
    require_auth,
    revoke_token,
    set_auth_config,
    set_setting_value,
    verify_password,
)
from app.core.config import check_directories, settings
from app.core.database import AsyncSessionLocal
from app.core.events import event_bus
from app.core.network import get_overseas_proxy_info
from app.models.db_models import DownloadTask
from app.models.schemas import (
    BatchDownloadRequest,
    DownloadCreateRequest,
    FulfillUrlRequest,
    LoginRequest,
    SettingsUpdateRequest,
    SourceUpdateRequest,
)
from app.providers.registry import registry
from app.services.downloader import DurationMismatchError, download_manager, task_to_dict

router = APIRouter(prefix="/api", tags=["core"])


# ---------------- Auth & System ----------------
@router.get("/auth/status")
async def auth_status(request: Request):
    enabled = await is_auth_enabled()
    authenticated = True
    if enabled:
        from app.core.auth import validate_token

        auth_header = request.headers.get("Authorization", "")
        bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
        cookie_tok = request.cookies.get("easy_music_token", "")
        authenticated = validate_token(bearer or cookie_tok)
    return {
        "auth_enabled": enabled,
        "authenticated": authenticated,
        "version": settings.app_version,
        "directories": check_directories(),
    }


@router.post("/auth/login")
async def auth_login(payload: LoginRequest, response: Response):
    if not await is_auth_enabled():
        return {"ok": True, "token": ""}
    if not await verify_password(payload.password):
        raise HTTPException(status_code=401, detail="密码错误")
    token = issue_token()
    response.set_cookie("easy_music_token", token, httponly=True, samesite="lax", max_age=86400 * 30)
    return {"ok": True, "token": token}


@router.post("/auth/logout")
async def auth_logout(request: Request, response: Response):
    auth_header = request.headers.get("Authorization", "")
    bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
    cookie_tok = request.cookies.get("easy_music_token", "")
    revoke_token(bearer or cookie_tok)
    response.delete_cookie("easy_music_token")
    return {"ok": True}


# ---------------- Settings ----------------
@router.get("/settings", dependencies=[Depends(require_auth)])
async def get_settings():
    proxy_info = await get_overseas_proxy_info()
    async with AsyncSessionLocal() as session:
        sub_enabled = (await get_setting_value(session, "subsonic.enabled", "false")).lower() == "true"
        sub_user = (await get_setting_value(session, "subsonic.username", "")).strip()
        sub_pw = await get_setting_value(session, "subsonic.password", "")
        return {
            "default_quality": await get_setting_value(session, "download.default_quality", "auto"),
            "concurrency": int(await get_setting_value(session, "download.concurrency", "3") or "3"),
            "file_template": await get_setting_value(session, "download.file_template", "${artist}/${album}/${title}"),
            "download_lyric": (await get_setting_value(session, "download.lyric", "true")) == "true",
            "embed_lyric": (await get_setting_value(session, "download.embed_lyric", "true")) == "true",
            "save_cover_file": (await get_setting_value(session, "download.save_cover", "false")) == "true",
            "sanitize_filenames": (await get_setting_value(session, "download.sanitize", "true")) == "true",
            "allow_fallback": (await get_setting_value(session, "download.allow_fallback", "true")) == "true",
            "recommend_mode": await get_setting_value(session, "recommend.mode", "balanced"),
            "theme": await get_setting_value(session, "ui.theme", "dark"),
            "overseas_proxy_mode": proxy_info["mode"],
            "overseas_proxy": proxy_info["masked_url"],
            "auth_enabled": await is_auth_enabled(),
            "subsonic_enabled": sub_enabled,
            "subsonic_username": sub_user,
            "subsonic_has_password": bool(sub_pw),
            "subsonic_using_default_password": sub_pw == "easymusic",
            "version": settings.app_version,
            "directories": check_directories(),
        }


@router.put("/settings", dependencies=[Depends(require_auth)])
async def update_settings(payload: SettingsUpdateRequest):
    async with AsyncSessionLocal() as session:
        # Validate dedicated credentials before enabling Subsonic API (P1-04)
        cur_sub_user = (await get_setting_value(session, "subsonic.username", "")).strip()
        cur_sub_pw = await get_setting_value(session, "subsonic.password", "")
        eff_sub_user = (payload.subsonic_username.strip() if payload.subsonic_username is not None else cur_sub_user)
        eff_sub_pw = (payload.subsonic_password if (payload.subsonic_password is not None and payload.subsonic_password != "") else cur_sub_pw)
        if payload.subsonic_enabled is True and (not eff_sub_user or not eff_sub_pw):
            raise HTTPException(status_code=400, detail="启用 Subsonic 接口前请先设置专用用户名和密码")

        mapping = {
            "download.default_quality": payload.default_quality,
            "download.concurrency": str(payload.concurrency) if payload.concurrency is not None else None,
            "download.file_template": payload.file_template,
            "download.lyric": ("true" if payload.download_lyric else "false") if payload.download_lyric is not None else None,
            "download.embed_lyric": ("true" if payload.embed_lyric else "false") if payload.embed_lyric is not None else None,
            "download.save_cover": ("true" if payload.save_cover_file else "false") if payload.save_cover_file is not None else None,
            "download.sanitize": ("true" if payload.sanitize_filenames else "false") if payload.sanitize_filenames is not None else None,
            "download.allow_fallback": ("true" if payload.allow_fallback else "false") if payload.allow_fallback is not None else None,
            "recommend.mode": payload.recommend_mode,
            "ui.theme": payload.theme,
            "overseas.proxy_mode": payload.overseas_proxy_mode,
            "subsonic.enabled": ("true" if payload.subsonic_enabled else "false") if payload.subsonic_enabled is not None else None,
            "subsonic.username": payload.subsonic_username.strip() if payload.subsonic_username is not None and payload.subsonic_username.strip() else None,
            "subsonic.password": payload.subsonic_password if payload.subsonic_password is not None and payload.subsonic_password != "" else None,
        }
        if payload.overseas_proxy is not None:
            raw_proxy = payload.overseas_proxy.strip()
            # Ignore masked echo if user didn't edit password (#10)
            if "***@" not in raw_proxy:
                mapping["overseas.proxy_url"] = raw_proxy
            if payload.overseas_proxy_mode is None:
                mapping["overseas.proxy_mode"] = "custom" if raw_proxy else "direct"
        for k, v in mapping.items():
            if v is not None:
                await set_setting_value(session, k, v)

    if payload.overseas_proxy_mode is not None or payload.overseas_proxy is not None:
        from app.services.stream_fallback import clear_stream_cache

        clear_stream_cache()

    if payload.auth_enabled is not None or payload.auth_password is not None:
        try:
            en = payload.auth_enabled if payload.auth_enabled is not None else await is_auth_enabled()
            await set_auth_config(en, payload.auth_password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    return await get_settings()


# ---------------- Sources & Health ----------------
@router.get("/sources", dependencies=[Depends(require_auth)])
async def list_sources():
    return {"sources": await registry.get_sources_summary()}


@router.put("/sources/{name}", dependencies=[Depends(require_auth)])
async def update_source(name: str, payload: SourceUpdateRequest):
    try:
        await registry.update_source(
            name=name,
            enabled=payload.enabled,
            api_base_url=payload.api_base_url,
            cookie=payload.cookie,
            auto_refresh=payload.auto_refresh,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    from app.services.stream_fallback import clear_stream_cache

    clear_stream_cache()
    return {"sources": await registry.get_sources_summary()}


@router.post("/sources/{name}/health", dependencies=[Depends(require_auth)])
async def check_source_health(name: str):
    try:
        checks = await registry.run_health_check(name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {
        "source": name,
        "capabilities": [c.__dict__ for c in checks],
        "sources": await registry.get_sources_summary(),
    }


@router.get("/sources/{name}/qr", dependencies=[Depends(require_auth)])
async def get_source_qr(name: str, mode: str = "default"):
    p = registry.get(name)
    if not p:
        raise HTTPException(status_code=404, detail="未知音源")
    try:
        return await p.get_qr_login(mode=mode)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/sources/{name}/qr/check", dependencies=[Depends(require_auth)])
async def check_source_qr(name: str, key: str = ""):
    p = registry.get(name)
    if not p:
        raise HTTPException(status_code=404, detail="未知音源")
    try:
        res = await p.check_qr_login(key=key)
        if res.get("status") == "confirmed" and res.get("cookie"):
            await registry.update_source(name, cookie=res["cookie"])
            from app.services.stream_fallback import clear_stream_cache

            clear_stream_cache()
            asyncio.create_task(registry.run_health_check(name))
        return res
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


# ---------------- Downloads & SSE ----------------
@router.get("/downloads", dependencies=[Depends(require_auth)])
async def list_downloads(
    status: Optional[str] = None,
    source: Optional[str] = None,
    keyword: Optional[str] = None,
    limit: int = Query(default=200, le=500),
):
    async with AsyncSessionLocal() as session:
        q = select(DownloadTask).order_by(desc(DownloadTask.id)).limit(limit)
        if status and status != "all":
            if status == "active":
                q = q.where(DownloadTask.status.in_(["waiting", "downloading", "tagging", "paused"]))
            elif status == "attention":
                q = q.where(DownloadTask.status.in_(["failed", "needs_review", "completed_no_lyric"]))
            elif status == "done":
                q = q.where(DownloadTask.status.in_(["completed", "completed_no_lyric"]))
            else:
                q = q.where(DownloadTask.status == status)
        if source and source != "all":
            q = q.where(DownloadTask.source == source)
        rows = (await session.execute(q)).scalars().all()

    if keyword:
        kw = keyword.lower().strip()
        rows = [r for r in rows if kw in r.title.lower() or kw in r.artist.lower() or kw in r.album.lower()]

    return {
        "seq": event_bus.current_seq,
        "total_speed_bps": download_manager.total_speed_bps,
        "items": [task_to_dict(r) for r in rows],
    }


@router.post("/downloads", dependencies=[Depends(require_auth)])
async def create_download(payload: DownloadCreateRequest):
    task, created = await download_manager.enqueue(payload)
    return {"created": created, "task": task_to_dict(task)}


@router.post("/downloads/batch", dependencies=[Depends(require_auth)])
async def create_batch_downloads(payload: BatchDownloadRequest):
    if not payload.tracks:
        raise HTTPException(status_code=400, detail="下载列表不能为空")
    created = 0
    reused = 0
    tasks = []
    for tr in payload.tracks:
        t, is_new = await download_manager.enqueue(tr)
        tasks.append(task_to_dict(t))
        if is_new:
            created += 1
        else:
            reused += 1
    return {"created": created, "reused": reused, "tasks": tasks}


@router.post("/downloads/{task_id}/pause", dependencies=[Depends(require_auth)])
async def pause_download(task_id: int):
    res = await download_manager.pause_task(task_id)
    if not res:
        raise HTTPException(status_code=404, detail="任务不存在")
    return res


@router.post("/downloads/{task_id}/retry", dependencies=[Depends(require_auth)])
async def retry_download(task_id: int, source: Optional[str] = None):
    res = await download_manager.resume_task(task_id, force_source=source)
    if not res:
        raise HTTPException(status_code=404, detail="任务不存在")
    return res


@router.post("/downloads/{task_id}/retry-lyric", dependencies=[Depends(require_auth)])
async def retry_download_lyric(task_id: int):
    res = await download_manager.retry_lyric_only(task_id)
    if not res:
        raise HTTPException(status_code=404, detail="任务或音频文件不存在")
    return res


@router.post("/downloads/{task_id}/accept-no-lyric", dependencies=[Depends(require_auth)])
async def accept_no_lyric(task_id: int):
    """Mark a completed_no_lyric task as completed (ignore missing lyric for instrumentals/remixes)."""
    async with AsyncSessionLocal() as session:
        task = await session.get(DownloadTask, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task.status == "completed_no_lyric":
            task.status = "completed"
            task.stage = "已完成（无歌词）"
            task.message = ""
            await session.commit()
            d = task_to_dict(task)
            event_bus.publish("task_update", d)
            return d
        return task_to_dict(task)


@router.post("/downloads/accept-all-no-lyric", dependencies=[Depends(require_auth)])
async def accept_all_no_lyric():
    async with AsyncSessionLocal() as session:
        rows = (
            await session.execute(select(DownloadTask).where(DownloadTask.status == "completed_no_lyric"))
        ).scalars().all()
        for r in rows:
            r.status = "completed"
            r.stage = "已完成（无歌词）"
            r.message = ""
        await session.commit()
    return {"updated": len(rows)}


@router.post("/downloads/{task_id}/fulfill-url", dependencies=[Depends(require_auth)])
async def fulfill_task_from_url(
    task_id: int,
    payload: FulfillUrlRequest,
    confirm_duration: Optional[bool] = None,
):
    url = (payload.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="请提供有效的 B站 / YouTube / SoundCloud 链接")
    if confirm_duration is not None and payload.confirm_duration is not None and confirm_duration != payload.confirm_duration:
        raise HTTPException(status_code=400, detail="confirm_duration 参数冲突")
    eff_confirm = bool(confirm_duration is True or payload.confirm_duration is True)
    try:
        return await download_manager.fulfill_from_url(task_id, url, confirm_duration=eff_confirm)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except DurationMismatchError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "duration_mismatch",
                "message": str(exc),
                "expected_duration_ms": exc.expected_duration_ms,
                "actual_duration_ms": exc.actual_duration_ms,
                "tolerance_ms": exc.tolerance_ms,
            },
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"从链接补充失败：{exc}")


@router.post("/downloads/{task_id}/fulfill-upload", dependencies=[Depends(require_auth)])
async def fulfill_task_from_upload(task_id: int, file: UploadFile = File(...), confirm_duration: bool = False):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")
    try:
        return await download_manager.fulfill_from_upload(
            task_id,
            file.filename or "audio.mp3",
            content,
            confirm_duration=confirm_duration,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except DurationMismatchError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "duration_mismatch",
                "message": str(exc),
                "expected_duration_ms": exc.expected_duration_ms,
                "actual_duration_ms": exc.actual_duration_ms,
                "tolerance_ms": exc.tolerance_ms,
            },
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"手动上传入库失败：{exc}")


@router.post("/downloads/{task_id}/confirm-candidate", dependencies=[Depends(require_auth)])
async def confirm_task_candidate(task_id: int, candidate_index: int = Query(default=0)):
    async with AsyncSessionLocal() as session:
        task = await session.get(DownloadTask, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        cands = json.loads(task.candidates_json or "[]")
        if candidate_index < 0 or candidate_index >= len(cands):
            raise HTTPException(status_code=400, detail="候选版本无效")
        chosen = cands[candidate_index]
        tr = chosen.get("track") or {}
        # Preserve original playlist/track provenance before overwriting source & song_id (#07)
        extra = json.loads(task.extra_json or "{}")
        if not extra.get("origin_source"):
            extra["origin_source"] = task.source
        if not extra.get("origin_song_id"):
            extra["origin_song_id"] = task.song_id
        task.extra_json = json.dumps(extra, ensure_ascii=False)

        task.source = tr["source"]
        task.song_id = tr["song_id"]
        # Sync confirmed candidate metadata while keeping task id (#08)
        if tr.get("title"):
            task.title = tr["title"]
        if tr.get("artist"):
            task.artist = tr["artist"]
        if tr.get("album"):
            task.album = tr["album"]
        if tr.get("cover_url"):
            task.cover_url = tr["cover_url"]
        if tr.get("duration_ms"):
            task.duration_ms = tr["duration_ms"]
        raw_q = str(chosen.get("chosen_quality") or "").lower().strip()
        if raw_q in ("flac", "320k", "128k", "auto"):
            task.quality = raw_q
        elif raw_q in ("wav", "ape", "alac"):
            task.quality = "flac"
        elif raw_q:
            task.quality = "auto"
        ver = chosen.get("version_tag") or ""
        task.version_tag = "" if ver in ("录音室版", "原版") else ver
        # Refresh idempotency_key after confirmation and handle active-task conflict without HTTP 500 (#02)
        from sqlalchemy.exc import IntegrityError
        from app.services.downloader import compute_task_idem_key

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
            await session.rollback()
            return d

        task.idempotency_key = new_key
        task.status = "waiting"
        task.stage = "已确认版本，重新排队"
        task.message = ""
        task.candidates_json = "[]"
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


@router.delete("/downloads/{task_id}", dependencies=[Depends(require_auth)])
async def delete_download_record(task_id: int):
    await download_manager.pause_task(task_id)
    async with AsyncSessionLocal() as session:
        task = await session.get(DownloadTask, task_id)
        if task:
            await session.delete(task)
            await session.commit()
    return {"ok": True}


@router.post("/downloads/clear", dependencies=[Depends(require_auth)])
async def clear_download_records(scope: str = Query(default="completed")):
    """Clear task history records ONLY (never deletes audio files, §5.6)."""
    async with AsyncSessionLocal() as session:
        if scope == "completed":
            await session.execute(delete(DownloadTask).where(DownloadTask.status == "completed"))
        elif scope == "failed":
            await session.execute(delete(DownloadTask).where(DownloadTask.status == "failed"))
        await session.commit()
    return {"ok": True}


@router.post("/downloads/retry-all-failed", dependencies=[Depends(require_auth)])
async def retry_all_failed():
    """Retry ONLY failed tasks (never wipe needs_review candidates, #04) and handle active-key conflicts per item (#02)."""
    from app.services.downloader import compute_task_idem_key

    retried = 0
    skipped_conflicts = 0
    async with AsyncSessionLocal() as session:
        active_keys = set(
            (
                await session.execute(
                    select(DownloadTask.idempotency_key).where(
                        DownloadTask.status.in_(["waiting", "downloading", "tagging", "paused"]),
                        DownloadTask.idempotency_key != "",
                    )
                )
            )
            .scalars()
            .all()
        )
        rows = (
            await session.execute(
                select(DownloadTask).where(DownloadTask.status == "failed").order_by(DownloadTask.id.asc())
            )
        ).scalars().all()
        for r in rows:
            if r.version_tag in ("录音室版", "原版"):
                r.version_tag = ""
            new_key = compute_task_idem_key(
                r.title, r.artist, r.version_tag, r.quality, bool(r.allow_fallback), r.source, r.song_id
            )
            if new_key in active_keys:
                skipped_conflicts += 1
                continue
            active_keys.add(new_key)
            r.idempotency_key = new_key
            r.status = "waiting"
            r.stage = "批量重试排队"
            r.retry_count = 0
            r.message = ""
            retried += 1
        await session.commit()
    return {"retried": retried, "skipped_conflicts": skipped_conflicts}


@router.get("/events", dependencies=[Depends(require_auth)])
async def sse_events(request: Request, last_seq: int = Query(default=0)):
    """Monotonic SSE stream with reconnect catch-up (§5.6)."""

    async def generator():
        missed, need_snapshot = event_bus.get_since(last_seq)
        if need_snapshot:
            yield {
                "event": "snapshot_required",
                "id": str(event_bus.current_seq),
                "data": json.dumps({"seq": event_bus.current_seq, "total_speed_bps": download_manager.total_speed_bps}),
            }
        else:
            for ev in missed:
                yield {"event": ev.event, "id": str(ev.seq), "data": json.dumps(ev.data, ensure_ascii=False)}

        q = event_bus.subscribe()
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield {"event": ev.event, "id": str(ev.seq), "data": json.dumps(ev.data, ensure_ascii=False)}
                except asyncio.TimeoutError:
                    yield {
                        "event": "heartbeat",
                        "id": str(event_bus.current_seq),
                        "data": json.dumps({"total_speed_bps": download_manager.total_speed_bps}),
                    }
        finally:
            event_bus.unsubscribe(q)

    return EventSourceResponse(generator())
