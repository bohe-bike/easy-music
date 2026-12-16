from __future__ import annotations

from pathlib import Path
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings

Path(settings.data_dir).mkdir(parents=True, exist_ok=True)
DB_PATH = Path(settings.data_dir) / "easy_music.db"
DATABASE_URL = f"sqlite+aiosqlite:///{DB_PATH.as_posix()}"

engine = create_async_engine(
    DATABASE_URL,
    echo=False,
    connect_args={"check_same_thread": False},
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


async def init_db() -> None:
    from sqlalchemy import text
    from app.models import db_models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Safe additive schema migrations for existing SQLite databases (#03/#04)
        cols = (await conn.execute(text("PRAGMA table_info(playlist_monitors)"))).fetchall()
        col_names = {c[1] for c in cols}
        if "baseline_initialized" not in col_names:
            await conn.execute(text("ALTER TABLE playlist_monitors ADD COLUMN baseline_initialized BOOLEAN DEFAULT 0"))
            # Mark existing monitors with non-empty known_track_ids_json as initialized
            await conn.execute(
                text(
                    "UPDATE playlist_monitors SET baseline_initialized = 1 "
                    "WHERE known_track_ids_json IS NOT NULL AND known_track_ids_json != '[]' AND known_track_ids_json != ''"
                )
            )
        if "pending_tracks_json" not in col_names:
            await conn.execute(text("ALTER TABLE playlist_monitors ADD COLUMN pending_tracks_json TEXT DEFAULT '[]'"))

        # Safe additive migration for partial-mount offline preservation (#P0-01)
        lib_cols = (await conn.execute(text("PRAGMA table_info(library_tracks)"))).fetchall()
        lib_col_names = {c[1] for c in lib_cols}
        if "is_offline" not in lib_col_names:
            await conn.execute(text("ALTER TABLE library_tracks ADD COLUMN is_offline BOOLEAN DEFAULT 0"))

        # Safe additive migration for persisting batch allow_fallback & completeness metadata
        pb_cols = (await conn.execute(text("PRAGMA table_info(parse_batches)"))).fetchall()
        pb_col_names = {c[1] for c in pb_cols}
        if "allow_fallback" not in pb_col_names:
            await conn.execute(text("ALTER TABLE parse_batches ADD COLUMN allow_fallback BOOLEAN DEFAULT 1"))
        if "is_complete" not in pb_col_names:
            await conn.execute(text("ALTER TABLE parse_batches ADD COLUMN is_complete BOOLEAN DEFAULT 1"))
        if "expected_total" not in pb_col_names:
            await conn.execute(text("ALTER TABLE parse_batches ADD COLUMN expected_total INTEGER DEFAULT 0"))
        if "incomplete_reason" not in pb_col_names:
            await conn.execute(text("ALTER TABLE parse_batches ADD COLUMN incomplete_reason TEXT DEFAULT ''"))

        # Deduplicate any pre-existing duplicate active download_tasks before creating partial unique index (#02)
        await conn.execute(
            text(
                "UPDATE download_tasks SET idempotency_key = idempotency_key || '#dup' || id "
                "WHERE id NOT IN ("
                "  SELECT MIN(id) FROM download_tasks "
                "  WHERE status IN ('waiting', 'downloading', 'tagging', 'paused') AND idempotency_key != '' "
                "  GROUP BY idempotency_key"
                ") AND status IN ('waiting', 'downloading', 'tagging', 'paused') AND idempotency_key != ''"
            )
        )
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_active_download_idem "
                "ON download_tasks (idempotency_key) "
                "WHERE status IN ('waiting', 'downloading', 'tagging', 'paused') AND idempotency_key != ''"
            )
        )


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
