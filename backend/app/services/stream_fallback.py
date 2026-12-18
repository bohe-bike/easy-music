from __future__ import annotations

import time
from typing import Optional

from app.models.schemas import StreamResult, TrackItem
from app.providers.registry import registry
from app.services.matcher import (
    MatchCandidate,
    evaluate_candidates,
    extract_version_tag,
    split_artists,
)

_CACHE_TTL_SEC = 600.0
_CACHE_MAX_SIZE = 256
# Store both StreamResult and optional fallback TrackItem so cache hits preserve alt track metadata (P1-07)
_stream_cache: dict[tuple, tuple[float, StreamResult, Optional[TrackItem]]] = {}


def _is_cached_stream_still_valid(stream: StreamResult, orig_source: str) -> bool:
    resolved_src = (stream.resolved_source or orig_source or "").strip()
    if not resolved_src:
        return False
    if not registry.is_enabled(resolved_src):
        return False
    if resolved_src == "qqvip" and not registry.qqvip.has_valid_cookie():
        return False
    return True


def _cache_get(key: tuple, orig_source: str) -> Optional[tuple[StreamResult, Optional[TrackItem]]]:
    entry = _stream_cache.get(key)
    if not entry:
        return None
    ts, val, alt_track = entry
    if time.monotonic() - ts > _CACHE_TTL_SEC:
        _stream_cache.pop(key, None)
        return None
    if not _is_cached_stream_still_valid(val, orig_source):
        _stream_cache.pop(key, None)
        return None
    return val, alt_track


def _cache_set(key: tuple, val: StreamResult, alt_track: Optional[TrackItem] = None) -> None:
    if len(_stream_cache) >= _CACHE_MAX_SIZE:
        # Evict oldest entry
        oldest = min(_stream_cache.items(), key=lambda kv: kv[1][0])[0]
        _stream_cache.pop(oldest, None)
    _stream_cache[key] = (time.monotonic(), val, alt_track)


def clear_stream_cache() -> None:
    _stream_cache.clear()


def _is_candidate_strict_match(
    cand: MatchCandidate,
    orig_version_tag: str,
    duration_tolerance_ms: int = 3000,
) -> bool:
    if cand.track.is_trial_only:
        return False
    if not (cand.title_exact and cand.artist_exact):
        return False
    if cand.version_tag.lower() != orig_version_tag.lower():
        return False
    if not (cand.both_durations_known and cand.duration_diff_ms <= duration_tolerance_ms):
        return False
    return True


async def resolve_cross_source_stream(
    *,
    source: str,
    song_id: str,
    title: str = "",
    artist: str = "",
    album: str = "",
    duration_ms: int = 0,
    version_tag: str = "",
    quality: str = "320k",
    skip_primary: bool = False,
    use_cache: bool = True,
) -> tuple[Optional[StreamResult], Optional[TrackItem]]:
    """
    Resolve a full (non-trial) audio stream.
    1. Try the original source unless skip_primary=True.
    2. If original fails or returns a VIP trial clip (is_trial=True), search all other enabled
       providers in priority order using strict title/artist/version/duration matching and pick
       the first verified full non-trial stream.
    3. If no alternative provider yields a full stream, fall back to the original stream (if any).
    """
    cache_key = (
        source,
        song_id,
        quality,
        title.strip().lower(),
        artist.strip().lower(),
        album.strip().lower(),
        int(duration_ms or 0),
        version_tag.strip().lower(),
        skip_primary,
    )
    if use_cache:
        cached = _cache_get(cache_key, source)
        if cached is not None:
            return cached

    primary_stream: Optional[StreamResult] = None
    if not skip_primary:
        p = registry.get(source)
        if p and registry.is_enabled(source):
            try:
                primary_stream = await p.get_stream_url(song_id, quality=quality)
            except Exception:
                primary_stream = None

        if primary_stream and primary_stream.url and not primary_stream.is_trial:
            if use_cache:
                _cache_set(cache_key, primary_stream, None)
            return primary_stream, None

    if not title.strip():
        return primary_stream, None

    clean_ver = "" if version_tag in ("录音室版", "原版") else version_tag
    orig_ver = extract_version_tag(title, clean_ver)
    artists = split_artists(artist)
    primary_artist = artists[0] if artists else artist.strip()

    queries = [f"{title} {primary_artist}".strip()]
    full_q = f"{title} {artist}".strip()
    if full_q and full_q != queries[0]:
        queries.append(full_q)

    for pname in registry.priority_order:
        if pname == source or not registry.is_enabled(pname):
            continue
        if pname == "qqvip" and not registry.qqvip.has_valid_cookie():
            continue
        alt_p = registry.get(pname)
        if not alt_p:
            continue

        for q in queries:
            try:
                found, _ = await alt_p.search_songs(q, page=1, page_size=6)
            except Exception:
                continue
            if not found:
                continue

            dec = evaluate_candidates(
                orig_title=title,
                orig_artist=artist,
                orig_album=album,
                orig_duration_ms=duration_ms,
                orig_version_tag=clean_ver,
                raw_candidates=[s for s in found if not s.is_trial_only],
                requested_quality="auto",
            )
            if dec.status != "auto_ready" or not dec.candidates:
                continue

            eligible = [c for c in dec.candidates if _is_candidate_strict_match(c, orig_ver)]
            for cand in eligible:
                try:
                    alt_stream = await alt_p.get_stream_url(cand.track.song_id, quality=quality)
                except Exception:
                    continue
                if alt_stream and alt_stream.url and not alt_stream.is_trial:
                    if use_cache:
                        _cache_set(cache_key, alt_stream, cand.track)
                    return alt_stream, cand.track

    if primary_stream and primary_stream.url and use_cache:
        _cache_set(cache_key, primary_stream, None)
    return primary_stream, None
