from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from app.models.schemas import AlbumItem, ArtistItem, StreamResult, TrackItem


@dataclass
class CapabilityCheck:
    capability: str  # search, playlist, stream, download, lyric
    ok: bool
    status: str  # ok | degraded | failed
    latency_ms: int = 0
    reason: str = ""


@dataclass
class PlaylistParseResult:
    name: str
    source: str
    cover_url: str = ""
    tracks: list[TrackItem] = field(default_factory=list)
    is_complete: bool = True
    expected_total: int = 0
    incomplete_reason: str = ""


class MusicProvider(ABC):
    name: str = ""
    display_name: str = ""
    default_enabled: bool = False
    requires_login_for_download: bool = False

    @abstractmethod
    async def search_songs(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[TrackItem], int]:
        ...

    async def search_tips(self, keyword: str) -> list[str]:
        return []

    async def search_artists(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[ArtistItem], int]:
        return [], 0

    async def search_albums(self, keyword: str, page: int = 1, page_size: int = 20) -> tuple[list[AlbumItem], int]:
        return [], 0

    async def get_song_detail(self, song_id: str) -> Optional[TrackItem]:
        return None

    async def get_artist_albums(self, artist_id: str) -> list[AlbumItem]:
        return []

    async def get_artist_songs(self, artist_id: str, page: int = 1, page_size: int = 50) -> list[TrackItem]:
        return []

    async def get_album_detail(self, album_id: str) -> tuple[Optional[AlbumItem], list[TrackItem]]:
        return None, []

    async def get_lyric(self, song_id: str) -> str:
        return ""

    @abstractmethod
    async def get_stream_url(self, song_id: str, quality: str = "flac") -> Optional[StreamResult]:
        ...

    async def parse_url(self, url: str) -> Optional[PlaylistParseResult]:
        return None

    def can_handle_url(self, url: str) -> bool:
        return False

    async def check_health(self) -> list[CapabilityCheck]:
        return []

    async def get_similar_songs(self, song_id: str) -> list[TrackItem]:
        return []

    async def get_similar_artists(self, artist_id: str) -> list[ArtistItem]:
        return []

    async def get_native_daily_recommend(self) -> list[TrackItem]:
        return []

    async def get_qr_login(self, mode: str = "default") -> dict[str, Any]:
        return {"supported": False, "message": "该音源无需扫码登录"}

    async def check_qr_login(self, key: str = "") -> dict[str, Any]:
        return {"status": "unsupported"}
