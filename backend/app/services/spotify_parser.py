from __future__ import annotations

import json
import re
from typing import Optional

from app.core.network import create_http_client
from app.models.schemas import TrackItem
from app.providers.base import PlaylistParseResult
from app.services.matcher import extract_version_tag

SPOTIFY_URL_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z-]+/)?(playlist|album|track)/([A-Za-z0-9]+)")
NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.DOTALL)


def is_spotify_url(url: str) -> bool:
    return bool(SPOTIFY_URL_RE.search(url or ""))


async def parse_spotify_url(url: str) -> Optional[PlaylistParseResult]:
    """Parse public Spotify playlist / album / track URL via Embed __NEXT_DATA__ using unified overseas client."""
    m = SPOTIFY_URL_RE.search(url or "")
    if not m:
        return None
    kind, entity_id = m.group(1), m.group(2)
    embed_url = f"https://open.spotify.com/embed/{kind}/{entity_id}"
    headers = {"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}

    async with await create_http_client(overseas=True, timeout=15.0, headers=headers) as client:
        r = await client.get(embed_url)
        r.raise_for_status()
        html = r.text

    nm = NEXT_DATA_RE.search(html)
    if not nm:
        raise ValueError("未能从 Spotify 页面提取曲目数据（请确认链接公开且网络/代理可访问 Spotify）")

    data = json.loads(nm.group(1))
    entity = (
        data.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity", {})
    )
    if not entity:
        raise ValueError("Spotify 页面未返回有效曲目信息")

    name = str(entity.get("name") or entity.get("title") or f"Spotify {kind}").strip()
    cover_url = ""
    visual = entity.get("coverArt") or entity.get("visualIdentity") or {}
    sources = visual.get("sources") or visual.get("image") or []
    if isinstance(sources, list) and sources:
        cover_url = str(sources[0].get("url") or "")

    tracks: list[TrackItem] = []
    if kind == "track":
        artists = [str(a.get("name") or "").strip() for a in (entity.get("artists") or []) if a.get("name")]
        tracks.append(
            TrackItem(
                source="spotify",
                song_id=entity_id,
                title=name,
                artist=" & ".join(artists),
                artists=artists,
                album=str((entity.get("album") or {}).get("name") or ""),
                cover_url=cover_url,
                duration_ms=int(entity.get("duration") or 0),
                qualities=[],
                version_tag=extract_version_tag(name),
            )
        )
    else:
        for row in entity.get("trackList") or []:
            title = str(row.get("title") or "").strip()
            if not title:
                continue
            subtitle = str(row.get("subtitle") or "").strip()
            artists = [a.strip() for a in re.split(r",\s*", subtitle) if a.strip()]
            uri = str(row.get("uri") or "")
            sid = uri.split(":")[-1] if ":" in uri else str(row.get("uid") or "")
            dur_ms = int(row.get("duration") or 0)
            tracks.append(
                TrackItem(
                    source="spotify",
                    song_id=sid,
                    title=title,
                    artist=" & ".join(artists) if artists else subtitle,
                    artists=artists,
                    album=name if kind == "album" else "",
                    cover_url=cover_url,
                    duration_ms=dur_ms,
                    qualities=[],
                    version_tag=extract_version_tag(title),
                )
            )

    expected_total = 0
    if kind != "track":
        raw_total = entity.get("trackCount") or (entity.get("tracks") or {}).get("totalCount") or 0
        try:
            expected_total = int(raw_total)
        except Exception:
            expected_total = 0

    missing_id_count = sum(1 for t in tracks if not (t.song_id or "").strip())
    is_complete = True
    incomplete_reason = ""
    if kind != "track":
        if missing_id_count > 0:
            is_complete = False
            incomplete_reason = f"Spotify 清单有 {missing_id_count}/{len(tracks)} 首曲目缺少可识别 ID，无法可靠建立基准"
        elif expected_total > 0:
            if len(tracks) < expected_total:
                is_complete = False
                incomplete_reason = f"Spotify 清单仅获取到 {len(tracks)}/{expected_total} 首（可能被截断）"
        elif kind == "playlist" and len(tracks) >= 100:
            is_complete = False
            incomplete_reason = "Spotify 公开 Embed 最多返回前 100 首，且未提供总数，无法确认长歌单完整性"

    return PlaylistParseResult(
        name=name,
        source="spotify",
        cover_url=cover_url,
        tracks=tracks,
        is_complete=is_complete,
        expected_total=expected_total or len(tracks),
        incomplete_reason=incomplete_reason,
    )
