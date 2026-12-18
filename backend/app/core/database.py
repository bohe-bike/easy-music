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
    connect_args={"check_same_thread": False, "timeout": 30},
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
            # Legacy batches lack completeness evidence -> mark as needing re-verification (#01)
            await conn.execute(text("ALTER TABLE parse_batches ADD COLUMN is_complete BOOLEAN DEFAULT 0"))
        if "expected_total" not in pb_col_names:
            await conn.execute(text("ALTER TABLE parse_batches ADD COLUMN expected_total INTEGER DEFAULT 0"))
        if "incomplete_reason" not in pb_col_names:
            await conn.execute(text("ALTER TABLE parse_batches ADD COLUMN incomplete_reason TEXT DEFAULT '历史批次缺少完整性证据，需重新解析'"))

        # Two-phase canonical idempotency_key migration safe even when uq_active_download_idem already exists (#02, P1-03)
        from app.services.matcher import build_norm_key, extract_version_tag

        active_rows = (
            await conn.execute(
                text(
                    "SELECT id, title, artist, version_tag, quality, allow_fallback, source, song_id, idempotency_key "
                    "FROM download_tasks "
                    "WHERE status IN ('waiting', 'downloading', 'tagging', 'paused') "
                    "ORDER BY id ASC"
                )
            )
        ).fetchall()

        seen_active_keys: dict[str, int] = {}
        to_supersede: list[tuple[int, int, str]] = []
        to_update_keeper: list[tuple[int, str, str]] = []

        for row in active_rows:
            tid, title, artist, vtag, qual, allow_fb, src, sid, old_key = row
            ver = extract_version_tag(title or "", vtag or "")
            nk = build_norm_key(title or "", artist or "", ver)
            eff_q = qual or "auto"
            canon_key = f"{nk}|{eff_q}|fb" if bool(allow_fb) else f"{nk}|{eff_q}|strict|{src}:{sid}"
            if canon_key in seen_active_keys:
                to_supersede.append((tid, seen_active_keys[canon_key], canon_key))
            else:
                seen_active_keys[canon_key] = tid
                if (old_key or "") != canon_key:
                    to_update_keeper.append((tid, old_key or "", canon_key))

        # Phase 1: Move superseded duplicates OUT of the active partial unique index FIRST
        for tid, keeper_id, canon_key in to_supersede:
            await conn.execute(
                text(
                    "UPDATE download_tasks SET status = 'superseded', stage = '已被同任务合并', "
                    "message = :msg, idempotency_key = :sup_key WHERE id = :tid"
                ),
                {"msg": f"升级去重：已合并至活动任务 #{keeper_id}", "sup_key": f"{canon_key}#sup{tid}", "tid": tid},
            )

        # Phase 2: Use temporary unique keys if multiple keepers need updates, then apply final canonical keys
        if to_update_keeper:
            for tid, _, canon_key in to_update_keeper:
                await conn.execute(
                    text("UPDATE download_tasks SET idempotency_key = :tmp_k WHERE id = :tid"),
                    {"tmp_k": f"__mig__{tid}__{canon_key[:180]}", "tid": tid},
                )
            for tid, _, canon_key in to_update_keeper:
                await conn.execute(
                    text("UPDATE download_tasks SET idempotency_key = :k WHERE id = :tid"),
                    {"k": canon_key, "tid": tid},
                )

        await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.execute(text("PRAGMA busy_timeout=30000"))

        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_active_download_idem "
                "ON download_tasks (idempotency_key) "
                "WHERE status IN ('waiting', 'downloading', 'tagging', 'paused') AND idempotency_key != ''"
            )
        )

        # Migrate legacy JSON app_settings("subsonic.pending_favorite_keys") into per-track pending_favorites rows
        legacy_row = (
            await conn.execute(
                text("SELECT value FROM app_settings WHERE key = 'subsonic.pending_favorite_keys'")
            )
        ).fetchone()
        if legacy_row and legacy_row[0]:
            import json
            from datetime import datetime

            try:
                vals = json.loads(legacy_row[0])
            except Exception:
                vals = []
            if isinstance(vals, list):
                now_str = datetime.utcnow().isoformat(sep=" ")
                for v in vals:
                    nk = str(v or "").strip()
                    if nk:
                        await conn.execute(
                            text(
                                "INSERT OR IGNORE INTO pending_favorites (norm_key, created_at) "
                                "VALUES (:nk, :ts)"
                            ),
                            {"nk": nk, "ts": now_str},
                        )
            await conn.execute(
                text("DELETE FROM app_settings WHERE key = 'subsonic.pending_favorite_keys'")
            )


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
