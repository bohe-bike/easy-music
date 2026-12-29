from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from app.api.routes_core import router as core_router
from app.api.routes_library import router as library_router
from app.api.routes_music import router as music_router
from app.api.routes_plex import router as plex_router
from app.api.routes_subsonic import router as subsonic_router
from app.core.auth import get_configured_password_hash, is_auth_enabled
from app.core.config import check_directories, settings
from app.core.database import AsyncSessionLocal, init_db
from app.models.db_models import PlaylistMonitor
from app.providers.registry import registry
from app.services.downloader import download_manager
from app.services.library import scan_music_library
from app.services.parser import sync_monitor
from app.services.plex_style_playlists import load_style_config, sync_style_playlists
from app.services.plex_sync import get_plex_sync_status, load_plex_config, sync_daily_to_plex
from app.services.recommend import current_recommend_date, get_daily_recommendations

scheduler = AsyncIOScheduler()


async def _scheduled_monitor_sync() -> None:
    """Respect each monitor's individual interval_minutes (#04)."""
    from datetime import datetime, timedelta

    now = datetime.utcnow()
    async with AsyncSessionLocal() as session:
        mons = (
            await session.execute(select(PlaylistMonitor).where(PlaylistMonitor.enabled == True))  # noqa: E712
        ).scalars().all()
    for m in mons:
        interval = max(15, int(m.interval_minutes or 120))
        if m.last_synced_at and (now - m.last_synced_at) < timedelta(minutes=interval):
            continue
        try:
            await sync_monitor(m.id)
        except Exception as exc:
            async with AsyncSessionLocal() as session:
                db_m = await session.get(PlaylistMonitor, m.id)
                if db_m:
                    db_m.last_message = f"定时同步失败：{exc}"
                    await session.commit()


async def _scheduled_qq_refresh() -> None:
    if registry.is_enabled("qqvip") and registry.qqvip.has_valid_cookie():
        new_cookie = await registry.qqvip.refresh_cookie()
        if new_cookie:
            await registry.update_source("qqvip", cookie=new_cookie)


async def _scheduled_plex_daily_sync(attempt: int = 0, previous_run: str = "", day: str = "") -> None:
    cfg = await load_plex_config()
    if not (cfg.enabled and cfg.auto_sync_daily and cfg.url and cfg.token and cfg.section_id):
        return
    status = get_plex_sync_status()
    if status["running"] or (attempt and (
        day != current_recommend_date() or previous_run != status["run_id"]
    )):
        return
    result = await sync_daily_to_plex(trigger="scheduled")
    # Never replay a verified publication because of a later cleanup error.
    if (attempt < 3 and result.get("failed_stage") and not result.get("verified_in_playlist")
            and result.get("batch_date") == current_recommend_date()):
        scheduler.add_job(
            _scheduled_plex_daily_sync, "date",
            run_date=datetime.now(timezone.utc) + timedelta(minutes=30),
            args=[attempt + 1, result["run_id"], result["batch_date"]],
            id="plex_daily_retry", replace_existing=True, misfire_grace_time=600,
        )


async def _scheduled_plex_style_sync() -> None:
    cfg = await load_plex_config()
    scfg = await load_style_config()
    if cfg.url and cfg.token and scfg.get("auto_sync"):
        try:
            await sync_style_playlists(trigger="scheduled")
        except Exception as exc:
            print(f"[Easy Music] Plex style playlist sync failed: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await registry.load_from_db()

    # Safety check: if AUTH_ENABLED=true without a configured password, refuse to start unprotected (§7.2)
    if await is_auth_enabled() and not await get_configured_password_hash():
        raise RuntimeError("AUTH_ENABLED=true 但未配置 AUTH_PASSWORD，已拒绝启动以防未保护暴露。")

    # Report directory permissions in logs
    dirs = check_directories()
    print(f"[Easy Music] Data dir: {dirs['data']}")
    print(f"[Easy Music] Music dir: {dirs['music']}")

    await download_manager.start()

    # Background startup incremental scan (non-blocking)
    asyncio.create_task(scan_music_library())

    # Background scheduled jobs
    scheduler.add_job(get_daily_recommendations, "cron", hour=6, minute=0, id="daily_recommend_0600", replace_existing=True)
    scheduler.add_job(_scheduled_plex_daily_sync, "cron", hour=6, minute=5, id="plex_daily_sync_0605", replace_existing=True)
    scheduler.add_job(_scheduled_plex_style_sync, "cron", hour=6, minute=15, id="plex_style_sync_0615", replace_existing=True)
    scheduler.add_job(_scheduled_monitor_sync, "interval", minutes=10, id="monitor_sync", replace_existing=True)
    scheduler.add_job(_scheduled_qq_refresh, "interval", hours=12, id="qq_cookie_refresh", replace_existing=True)
    scheduler.start()

    yield

    scheduler.shutdown(wait=False)
    await download_manager.stop()


app = FastAPI(title=settings.app_name, version=settings.app_version, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(core_router)
app.include_router(music_router)
app.include_router(library_router)
app.include_router(plex_router)
app.include_router(subsonic_router)

# Serve built Vue 3 SPA static files when present (All-in-One Docker mode)
static_path = Path(settings.static_dir)
if static_path.exists() and (static_path / "index.html").exists():
    assets_dir = static_path / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        if full_path.startswith("api/") or full_path.startswith("rest/"):
            raise HTTPException(status_code=404, detail="Not Found")
        candidate = static_path / full_path
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(static_path / "index.html")
