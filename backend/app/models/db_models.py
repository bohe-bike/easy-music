from __future__ import annotations

from datetime import datetime
from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class DownloadTask(Base):
    __tablename__ = "download_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(256), default="", index=True)

    # Original requested track identity
    source: Mapped[str] = mapped_column(String(32), index=True)  # kw, netease, qqvip, kg
    song_id: Mapped[str] = mapped_column(String(128), index=True)
    title: Mapped[str] = mapped_column(String(256))
    artist: Mapped[str] = mapped_column(String(256), default="")
    album: Mapped[str] = mapped_column(String(256), default="")
    album_id: Mapped[str] = mapped_column(String(128), default="")
    version_tag: Mapped[str] = mapped_column(String(64), default="")  # e.g. Live, 伴奏, Remix
    cover_url: Mapped[str] = mapped_column(Text, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)

    # Actual resolved source (if cross-source fallback was used)
    resolved_source: Mapped[str] = mapped_column(String(32), default="")
    resolved_song_id: Mapped[str] = mapped_column(String(128), default="")
    allow_fallback: Mapped[bool] = mapped_column(Boolean, default=True)

    # Quality & output
    quality: Mapped[str] = mapped_column(String(32), default="auto")  # auto, flac, 320k, 128k
    actual_format: Mapped[str] = mapped_column(String(16), default="")
    actual_bitrate: Mapped[str] = mapped_column(String(32), default="")

    # Lifecycle: waiting | downloading | tagging | completed | completed_no_lyric | failed | paused | needs_review
    status: Mapped[str] = mapped_column(String(32), default="waiting", index=True)
    stage: Mapped[str] = mapped_column(String(64), default="等待调度")
    progress: Mapped[int] = mapped_column(Integer, default=0)  # 0..100 for byte transfer
    speed_bps: Mapped[int] = mapped_column(Integer, default=0)
    downloaded_bytes: Mapped[int] = mapped_column(Integer, default=0)
    total_bytes: Mapped[int] = mapped_column(Integer, default=0)

    file_path: Mapped[str] = mapped_column(Text, default="")
    file_size: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(Text, default="")
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    candidates_json: Mapped[str] = mapped_column(Text, default="[]")
    extra_json: Mapped[str] = mapped_column(Text, default="{}")

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class LibraryTrack(Base):
    __tablename__ = "library_tracks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rel_path: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    file_size: Mapped[int] = mapped_column(Integer, default=0)
    mtime: Mapped[float] = mapped_column(Float, default=0.0)

    title: Mapped[str] = mapped_column(String(256), index=True)
    artist: Mapped[str] = mapped_column(String(256), default="", index=True)
    album: Mapped[str] = mapped_column(String(256), default="")
    year: Mapped[str] = mapped_column(String(16), default="")
    track_number: Mapped[str] = mapped_column(String(16), default="")
    disc_number: Mapped[str] = mapped_column(String(16), default="")
    version_tag: Mapped[str] = mapped_column(String(64), default="")

    norm_key: Mapped[str] = mapped_column(String(512), default="", index=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    audio_format: Mapped[str] = mapped_column(String(16), default="")
    bitrate_kbps: Mapped[int] = mapped_column(Integer, default=0)

    has_lyric: Mapped[bool] = mapped_column(Boolean, default=False)
    lyric_path: Mapped[str] = mapped_column(String(512), default="")
    has_cover: Mapped[bool] = mapped_column(Boolean, default=False)

    origin_source: Mapped[str] = mapped_column(String(32), default="")
    origin_song_id: Mapped[str] = mapped_column(String(128), default="")
    scan_status: Mapped[str] = mapped_column(String(32), default="ok")  # ok | untagged | unreadable
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    # Paths that disappeared in a partial/incomplete mount are kept and marked offline (#P0-01)
    is_offline: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class DailyRecommendation(Base):
    __tablename__ = "daily_recommendations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_date: Mapped[str] = mapped_column(String(16), index=True)  # YYYY-MM-DD (06:00 boundary)
    batch_no: Mapped[int] = mapped_column(Integer, default=1, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)

    source: Mapped[str] = mapped_column(String(32))
    song_id: Mapped[str] = mapped_column(String(128))
    title: Mapped[str] = mapped_column(String(256))
    artist: Mapped[str] = mapped_column(String(256), default="")
    album: Mapped[str] = mapped_column(String(256), default="")
    album_id: Mapped[str] = mapped_column(String(128), default="")
    cover_url: Mapped[str] = mapped_column(Text, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    qualities_json: Mapped[str] = mapped_column(Text, default="[]")

    route: Mapped[str] = mapped_column(String(16), default="A")  # A | B | C
    reason: Mapped[str] = mapped_column(String(256), default="")
    seed_artist: Mapped[str] = mapped_column(String(128), default="")
    seed_title: Mapped[str] = mapped_column(String(256), default="")
    norm_key: Mapped[str] = mapped_column(String(512), default="", index=True)

    dismissed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class DislikedTrack(Base):
    __tablename__ = "disliked_tracks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    norm_key: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    source: Mapped[str] = mapped_column(String(32), default="")
    song_id: Mapped[str] = mapped_column(String(128), default="")
    title: Mapped[str] = mapped_column(String(256), default="")
    artist: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ParseBatch(Base):
    __tablename__ = "parse_batches"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), default="url")  # url | text
    source: Mapped[str] = mapped_column(String(32), default="auto")
    name: Mapped[str] = mapped_column(String(256), default="")
    origin_url: Mapped[str] = mapped_column(Text, default="")
    cover_url: Mapped[str] = mapped_column(Text, default="")
    quality: Mapped[str] = mapped_column(String(32), default="auto")
    allow_fallback: Mapped[bool] = mapped_column(Boolean, default=True)
    is_complete: Mapped[bool] = mapped_column(Boolean, default=True)
    expected_total: Mapped[int] = mapped_column(Integer, default=0)
    incomplete_reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="ready")  # parsing | ready | failed
    message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ParseBatchItem(Base):
    __tablename__ = "parse_batch_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(64), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)

    # Original parsed track info
    orig_source: Mapped[str] = mapped_column(String(32), default="")
    orig_song_id: Mapped[str] = mapped_column(String(128), default="")
    orig_title: Mapped[str] = mapped_column(String(256))
    orig_artist: Mapped[str] = mapped_column(String(256), default="")
    orig_album: Mapped[str] = mapped_column(String(256), default="")
    orig_duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    orig_cover_url: Mapped[str] = mapped_column(Text, default="")
    orig_version_tag: Mapped[str] = mapped_column(String(64), default="")

    # Mutually exclusive state: ready | in_library | needs_review | unmatched
    state: Mapped[str] = mapped_column(String(32), default="unmatched", index=True)
    checked: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(String(256), default="")

    selected_candidate_json: Mapped[str] = mapped_column(Text, default="{}")
    candidates_json: Mapped[str] = mapped_column(Text, default="[]")
    library_track_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class PlaylistMonitor(Base):
    __tablename__ = "playlist_monitors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    url: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(32), default="auto")
    quality: Mapped[str] = mapped_column(String(32), default="auto")
    cross_source_fallback: Mapped[bool] = mapped_column(Boolean, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    interval_minutes: Mapped[int] = mapped_column(Integer, default=120)

    known_track_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    pending_tracks_json: Mapped[str] = mapped_column(Text, default="[]")
    baseline_initialized: Mapped[bool] = mapped_column(Boolean, default=False)
    track_count: Mapped[int] = mapped_column(Integer, default=0)
    last_new_count: Mapped[int] = mapped_column(Integer, default=0)
    last_review_count: Mapped[int] = mapped_column(Integer, default=0)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class SourceHealthRecord(Base):
    __tablename__ = "source_health"
    __table_args__ = (UniqueConstraint("source", "capability", name="uq_source_cap"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    capability: Mapped[str] = mapped_column(String(32))  # search, playlist, stream, download, lyric
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(32), default="pending")  # pending | ok | degraded | failed
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    reason: Mapped[str] = mapped_column(Text, default="")
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class PendingFavorite(Base):
    """Per-track pending Subsonic favorite intent (unique norm_key PK prevents concurrent lost updates)."""
    __tablename__ = "pending_favorites"

    norm_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
