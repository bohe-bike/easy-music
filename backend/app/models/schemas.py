from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from pydantic import BaseModel, Field


class TrackItem(BaseModel):
    source: str
    song_id: str
    title: str
    artist: str = ""
    artists: list[str] = Field(default_factory=list)
    album: str = ""
    album_id: str = ""
    cover_url: str = ""
    duration_ms: int = 0
    qualities: list[str] = Field(default_factory=list)  # e.g. ["flac", "320k", "128k"]
    version_tag: str = ""
    is_trial_only: bool = False
    trial_duration_ms: int = 0
    in_library: bool = False
    library_track_id: Optional[int] = None
    extra: dict[str, Any] = Field(default_factory=dict)


class ArtistItem(BaseModel):
    source: str
    artist_id: str
    name: str
    cover_url: str = ""
    album_count: int = 0
    description: str = ""


class AlbumItem(BaseModel):
    source: str
    album_id: str
    name: str
    artist: str = ""
    artist_id: str = ""
    cover_url: str = ""
    publish_time: str = ""
    song_count: int = 0
    description: str = ""


class StreamResult(BaseModel):
    url: str
    audio_format: str = "mp3"
    bitrate: str = "320k"
    is_trial: bool = False
    trial_duration_ms: int = 0
    resolved_source: str = ""
    resolved_song_id: str = ""
    headers: dict[str, str] = Field(default_factory=dict)


class DownloadCreateRequest(BaseModel):
    source: str
    song_id: str
    title: str
    artist: str = ""
    album: str = ""
    album_id: str = ""
    cover_url: str = ""
    duration_ms: int = 0
    quality: Optional[str] = None  # None -> inherit user's download.default_quality (#06)
    version_tag: str = ""
    allow_fallback: Optional[bool] = None  # None -> inherit user's download.allow_fallback (#06)
    extra: dict[str, Any] = Field(default_factory=dict)


class BatchDownloadRequest(BaseModel):
    tracks: list[DownloadCreateRequest]


class FulfillUrlRequest(BaseModel):
    url: str
    confirm_duration: Optional[bool] = None


class ParseUrlRequest(BaseModel):
    url: str
    quality: Optional[str] = None
    allow_fallback: Optional[bool] = None


class ParseTextRequest(BaseModel):
    text: str
    name: str = "文本批量导入"
    quality: Optional[str] = None
    allow_fallback: Optional[bool] = None


class ParseSelectVersionRequest(BaseModel):
    item_id: str
    candidate_index: Optional[int] = None  # None means keep needs_review ("稍后处理")
    checked: bool = True


class ParseResearchItemRequest(BaseModel):
    item_id: str
    title: str
    artist: str = ""
    allow_fallback_once: Optional[bool] = None


class ParseSubmitRequest(BaseModel):
    item_ids: list[str]
    quality: Optional[str] = None


class MonitorCreateRequest(BaseModel):
    url: str
    name: str = ""
    quality: Optional[str] = None
    cross_source_fallback: Optional[bool] = None
    interval_minutes: int = 120
    sync_mode: str = "future_only"  # future_only | import_selected
    selected_item_ids: list[str] = Field(default_factory=list)
    batch_id: Optional[str] = None


class LyricRepairRequest(BaseModel):
    overwrite_existing: bool = False
    cross_source_search: bool = True
    track_ids: list[int] = Field(default_factory=list)


class QualityUpgradeRequest(BaseModel):
    scope: str = "non_lossless"  # non_lossless | low_bitrate
    delete_old_file: bool = False  # Default: preserve original file (#01)
    track_ids: list[int] = Field(default_factory=list)
    apply_all: bool = False  # Must be explicitly true to upgrade entire scope (#01)
    page: int = 1
    page_size: int = 100


class SourceUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    api_base_url: Optional[str] = None
    cookie: Optional[str] = None
    auto_refresh: Optional[bool] = None


class SettingsUpdateRequest(BaseModel):
    default_quality: Optional[str] = None
    concurrency: Optional[int] = None
    file_template: Optional[str] = None
    download_lyric: Optional[bool] = None
    embed_lyric: Optional[bool] = None
    save_cover_file: Optional[bool] = None
    sanitize_filenames: Optional[bool] = None
    allow_fallback: Optional[bool] = None
    recommend_mode: Optional[str] = None  # balanced | familiar | discover
    theme: Optional[str] = None  # dark | light
    overseas_proxy_mode: Optional[str] = None  # inherit | direct | custom (#10)
    overseas_proxy: Optional[str] = None
    auth_enabled: Optional[bool] = None
    auth_password: Optional[str] = None
    subsonic_enabled: Optional[bool] = None
    subsonic_username: Optional[str] = None
    subsonic_password: Optional[str] = None


class LoginRequest(BaseModel):
    password: str
