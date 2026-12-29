from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.auth import require_auth
from app.services.plex_style_playlists import (
    get_style_sync_status,
    load_style_config,
    preview_style_playlists,
    save_style_config,
    sync_style_playlists,
)
from app.services.plex_sync import (
    get_plex_sync_status,
    load_plex_config,
    mask_token,
    save_plex_config,
    sync_daily_to_plex,
    test_plex_connection,
)

router = APIRouter(prefix="/api/plex", tags=["plex"])


class PlexConfigUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    url: Optional[str] = None
    token: Optional[str] = None
    section_id: Optional[str] = None
    playlist_name: Optional[str] = None
    staging_subdir: Optional[str] = None
    quality: Optional[str] = None
    promote_rated: Optional[bool] = None
    auto_cleanup: Optional[bool] = None
    auto_empty_trash: Optional[bool] = None
    auto_sync_daily: Optional[bool] = None
    auto_allow_partial: Optional[bool] = None


class PlexTestRequest(BaseModel):
    url: str = ""
    token: str = ""


def _serialize_config(cfg) -> dict:
    return {
        "enabled": cfg.enabled,
        "url": cfg.url,
        "token_masked": mask_token(cfg.token),
        "has_token": bool(cfg.token),
        "section_id": cfg.section_id,
        "playlist_name": cfg.playlist_name,
        "staging_subdir": cfg.staging_subdir,
        "quality": cfg.quality,
        "promote_rated": cfg.promote_rated,
        "auto_cleanup": cfg.auto_cleanup,
        "auto_empty_trash": cfg.auto_empty_trash,
        "auto_sync_daily": cfg.auto_sync_daily,
        "auto_allow_partial": cfg.auto_allow_partial,
    }


@router.get("/config", dependencies=[Depends(require_auth)])
async def get_plex_config():
    cfg = await load_plex_config()
    return {
        "config": _serialize_config(cfg),
        "status": get_plex_sync_status(),
    }


@router.put("/config", dependencies=[Depends(require_auth)])
async def update_plex_config(payload: PlexConfigUpdateRequest):
    try:
        cfg = await save_plex_config(payload.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "config": _serialize_config(cfg),
        "status": get_plex_sync_status(),
    }


@router.post("/test", dependencies=[Depends(require_auth)])
async def plex_test(payload: PlexTestRequest):
    return await test_plex_connection(url=payload.url, token=payload.token)


@router.post("/sync", dependencies=[Depends(require_auth)])
async def trigger_plex_sync(allow_partial: bool = False):
    st = get_plex_sync_status()
    if st.get("running"):
        raise HTTPException(status_code=409, detail="Plex 每日推荐同步正在进行中，请稍候")
    cfg = await load_plex_config()
    if not cfg.url or not cfg.token or not cfg.section_id:
        raise HTTPException(status_code=400, detail="请先填写并保存 Plex 地址、Token 及目标音乐库")
    asyncio.create_task(sync_daily_to_plex(trigger="manual", allow_partial=allow_partial))
    return {"started": True, "status": get_plex_sync_status()}


@router.get("/status", dependencies=[Depends(require_auth)])
async def plex_status():
    return get_plex_sync_status()


class PlexStyleConfigUpdateRequest(BaseModel):
    auto_sync: Optional[bool] = None
    section_id: Optional[str] = None


@router.get("/styles/config", dependencies=[Depends(require_auth)])
async def get_plex_style_config():
    return {
        "config": await load_style_config(),
        "status": get_style_sync_status(),
    }


@router.put("/styles/config", dependencies=[Depends(require_auth)])
async def update_plex_style_config(payload: PlexStyleConfigUpdateRequest):
    cfg = await save_style_config(payload.model_dump(exclude_none=True))
    return {
        "config": cfg,
        "status": get_style_sync_status(),
    }


@router.get("/styles/preview", dependencies=[Depends(require_auth)])
async def plex_style_preview(section_id: str = ""):
    try:
        return await preview_style_playlists(section_id=section_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/styles/sync", dependencies=[Depends(require_auth)])
async def trigger_plex_style_sync(section_id: str = ""):
    st = get_style_sync_status()
    if st.get("running"):
        raise HTTPException(status_code=409, detail="Plex 风格歌单正在重建中，请稍候")
    cfg = await load_plex_config()
    if not cfg.url or not cfg.token:
        raise HTTPException(status_code=400, detail="请先填写并保存 Plex 地址和 Token")
    asyncio.create_task(sync_style_playlists(trigger="manual", section_id=section_id))
    return {"started": True, "status": get_style_sync_status()}


@router.get("/styles/status", dependencies=[Depends(require_auth)])
async def plex_style_status():
    return get_style_sync_status()
