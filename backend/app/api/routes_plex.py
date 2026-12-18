from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.auth import require_auth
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
    auto_sync_daily: Optional[bool] = None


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
        "auto_sync_daily": cfg.auto_sync_daily,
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
