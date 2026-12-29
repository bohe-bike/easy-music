from __future__ import annotations

import asyncio
import json
import random
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import desc, func, select

from app.core.auth import get_setting_value, set_setting_value
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.db_models import DailyRecommendation, DislikedTrack, LibraryTrack
from app.models.schemas import TrackItem
from app.providers.registry import registry
from app.services.matcher import build_norm_key, split_artists
from app.services.stream_fallback import resolve_cross_source_stream


def current_recommend_date() -> str:
    """Return YYYY-MM-DD based on the most recent 06:00 local TZ rollover (§4.1)."""
    try:
        tz = ZoneInfo(settings.tz)
    except Exception:
        tz = ZoneInfo("Asia/Shanghai")
    now = datetime.now(tz)
    if now.hour < 6:
        now = now - timedelta(days=1)
    return now.strftime("%Y-%m-%d")


def rec_to_dict(r: DailyRecommendation, in_library_keys: set[str]) -> dict[str, Any]:
    return {
        "id": r.id,
        "batch_date": r.batch_date,
        "batch_no": r.batch_no,
        "source": r.source,
        "song_id": r.song_id,
        "title": r.title,
        "artist": r.artist,
        "album": r.album,
        "album_id": r.album_id,
        "cover_url": r.cover_url,
        "duration_ms": r.duration_ms,
        "qualities": json.loads(r.qualities_json or "[]"),
        "route": r.route,
        "reason": r.reason,
        "seed_artist": r.seed_artist,
        "seed_title": r.seed_title,
        "in_library": r.norm_key in in_library_keys,
        "dismissed": r.dismissed,
    }


async def _load_library_profile() -> tuple[list[tuple[str, int]], list[LibraryTrack], set[str], set[str]]:
    async with AsyncSessionLocal() as session:
        tracks = (
            await session.execute(select(LibraryTrack).where(LibraryTrack.is_offline == False))  # noqa: E712
        ).scalars().all()
        disliked = set((await session.execute(select(DislikedTrack.norm_key))).scalars().all())

    _ignored_seed_artists = {"群星", "unknown", "未知歌手", "various artists", "v.a.", "va"}
    artist_counter: Counter[str] = Counter()
    in_lib_keys: set[str] = set()
    for t in tracks:
        if t.norm_key:
            in_lib_keys.add(t.norm_key)
        for a in split_artists(t.artist):
            if a and a.strip().lower() not in _ignored_seed_artists:
                artist_counter[a] += 1
    return artist_counter.most_common(40), tracks, in_lib_keys, disliked


async def _generate_candidates(
    target_count: int = 25,
    mode: str = "balanced",  # balanced | familiar | discover
    exclude_keys: Optional[set[str]] = None,
) -> list[dict[str, Any]]:
    top_artists, lib_tracks, in_lib_keys, disliked_keys = await _load_library_profile()
    blocked = set(in_lib_keys) | set(disliked_keys) | (exclude_keys or set())

    if not top_artists and not lib_tracks:
        return []

    # Route weights
    if mode == "familiar":
        w_a, w_b, w_c = 0.70, 0.20, 0.10
    elif mode == "discover":
        w_a, w_b, w_c = 0.25, 0.55, 0.20
    else:
        w_a, w_b, w_c = 0.45, 0.40, 0.15

    kw = registry.get("kw")
    ne = registry.get("netease")
    ne_enabled = registry.is_enabled("netease") and ne is not None
    kw_enabled = registry.is_enabled("kw") and kw is not None

    results: list[dict[str, Any]] = []
    seen_keys: set[str] = set(blocked)

    def _add_candidate(
        track: TrackItem, route: str, reason: str, seed_artist: str = "", seed_title: str = ""
    ) -> bool:
        nk = build_norm_key(track.title, track.artist, track.version_tag)
        if not nk or nk in seen_keys:
            return False
        seen_keys.add(nk)
        results.append(
            {
                "source": track.source,
                "song_id": track.song_id,
                "title": track.title,
                "artist": track.artist,
                "album": track.album,
                "album_id": track.album_id,
                "cover_url": track.cover_url,
                "duration_ms": track.duration_ms,
                "qualities_json": json.dumps(track.qualities, ensure_ascii=False),
                "route": route,
                "reason": reason,
                "seed_artist": seed_artist,
                "seed_title": seed_title,
                "norm_key": nk,
            }
        )
        return True

    has_alt_providers = any(p.name != "netease" for p in registry.enabled_providers())

    async def _resolve_playable_netease(track: TrackItem) -> Optional[tuple[TrackItem, str]]:
        """
        Keep NetEase recommendation metadata, but when a NetEase VIP/paid track only returns a
        trial preview (no VIP), resolve its audio source from another enabled provider.
        Returns (playable_track, alt_provider_label) or None if only a trial clip exists everywhere.
        """
        if track.source != "netease" or not has_alt_providers:
            return track, ""
        fee = int((track.extra or {}).get("fee") or 0)
        if fee not in (1, 4) and not track.is_trial_only:
            return track, ""
        stream_res, alt_track = await resolve_cross_source_stream(
            source=track.source,
            song_id=track.song_id,
            title=track.title,
            artist=track.artist,
            album=track.album,
            duration_ms=track.duration_ms,
            version_tag=track.version_tag,
            quality="320k",
            use_cache=True,
        )
        if not stream_res or not stream_res.url or stream_res.is_trial:
            return None
        if alt_track is None:
            return track, ""
        alt_provider = registry.get(alt_track.source)
        alt_label = alt_provider.display_name if alt_provider else alt_track.source
        merged = TrackItem(
            source=alt_track.source,
            song_id=alt_track.song_id,
            title=track.title,
            artist=track.artist,
            artists=track.artists or alt_track.artists,
            album=track.album or alt_track.album,
            album_id=alt_track.album_id or track.album_id,
            cover_url=track.cover_url or alt_track.cover_url,
            duration_ms=track.duration_ms or alt_track.duration_ms,
            qualities=alt_track.qualities or track.qualities,
            version_tag=track.version_tag or alt_track.version_tag,
            extra={"origin_recommend_source": "netease", "origin_recommend_song_id": track.song_id},
        )
        return merged, alt_label

    # Route C: NetEase native daily recommend (when cookie configured)
    quota_c = max(0, int(target_count * w_c))
    if ne_enabled and quota_c > 0 and ne.cookie:
        try:
            daily_songs = await ne.get_native_daily_recommend()
            random.shuffle(daily_songs)
            added_c = 0
            for s in daily_songs:
                nk = build_norm_key(s.title, s.artist, s.version_tag)
                if not nk or nk in seen_keys:
                    continue
                resolved = await _resolve_playable_netease(s)
                if not resolved:
                    continue
                playable, alt_label = resolved
                reason_c = f"网易云每日推荐 · {alt_label}音源" if alt_label else "网易云每日推荐"
                if _add_candidate(playable, "C", reason_c):
                    added_c += 1
                    if added_c >= quota_c:
                        break
        except Exception:
            pass

    # Route B: Similar songs via built-in NetEase API
    quota_b = max(0, int(target_count * w_b))
    if ne_enabled and quota_b > 0 and lib_tracks:
        sample_tracks = random.sample(lib_tracks, min(6, len(lib_tracks)))
        added_b = 0
        for seed in sample_tracks:
            if added_b >= quota_b:
                break
            try:
                ne_id = seed.origin_song_id if seed.origin_source == "netease" and seed.origin_song_id else ""
                if not ne_id:
                    found, _ = await ne.search_songs(f"{seed.title} {seed.artist}".strip(), page=1, page_size=2)
                    if found:
                        ne_id = found[0].song_id
                if not ne_id:
                    continue
                simi = await ne.get_similar_songs(ne_id)
                for s in simi:
                    nk = build_norm_key(s.title, s.artist, s.version_tag)
                    if not nk or nk in seen_keys:
                        continue
                    resolved = await _resolve_playable_netease(s)
                    if not resolved:
                        continue
                    playable, alt_label = resolved
                    base_reason = f"与曲库《{seed.title}》风格相似"
                    reason_b = f"{base_reason} · {alt_label}音源" if alt_label else base_reason
                    if _add_candidate(playable, "B", reason_b, seed_artist=seed.artist, seed_title=seed.title):
                        added_b += 1
                        if added_b >= quota_b:
                            break
            except Exception:
                continue

    # Route A: Familiar artists deep-cuts (works with Kuwo alone!)
    if kw_enabled and top_artists:
        # Pick diverse artists from top 25
        pool = top_artists[:25]
        random.shuffle(pool)
        selected_artists = pool[:max(10, (target_count + 2) // 3)]
        for artist_name, count in selected_artists:
            if len(results) >= target_count:
                break
            try:
                songs, _ = await kw.search_songs(artist_name, page=random.choice([1, 2]), page_size=15)
                random.shuffle(songs)
                per_artist = 0
                for s in songs:
                    # Prefer tracks actually by this artist
                    if artist_name.lower() not in s.artist.lower():
                        continue
                    reason = f"曲库里有 {artist_name} 的 {count} 首歌"
                    if _add_candidate(s, "A", reason, seed_artist=artist_name):
                        per_artist += 1
                        if per_artist >= 3 or len(results) >= target_count:
                            break
            except Exception:
                continue

    random.shuffle(results)
    return results[:target_count]


DAILY_SIZE = 25
POOL_SIZE = 40
_batch_lock = asyncio.Lock()


async def _save_batch(session, day: str, number: int, candidates: list[dict]) -> None:
    for idx, item in enumerate(candidates[:DAILY_SIZE]):
        session.add(DailyRecommendation(batch_date=day, batch_no=number, position=idx, **item))
    # Only the newest batch needs reserves. Don't expose them as recommendations or
    # change the identity of a song the user may already be playing or dismissing.
    pool = {"date": day, "batch": number, "items": candidates[DAILY_SIZE:POOL_SIZE]}
    await set_setting_value(session, "recommend.reserve", json.dumps(pool, ensure_ascii=False), commit=False)
    await session.commit()


async def load_reserves(day: str, number: int) -> list[DailyRecommendation]:
    async with AsyncSessionLocal() as session:
        pool = json.loads(await get_setting_value(session, "recommend.reserve", "{}"))
        if pool.get("date") != day or pool.get("batch") != number:
            return []
        blocked = set(await session.scalars(select(DailyRecommendation.norm_key).where(
            DailyRecommendation.batch_date == day
        )))
        blocked.update(await session.scalars(select(DislikedTrack.norm_key)))
        blocked.update(await session.scalars(select(LibraryTrack.norm_key).where(LibraryTrack.is_offline.is_(False))))
    reserves = []
    for item in pool["items"]:
        key = item["norm_key"]
        if key and key not in blocked and registry.is_enabled(item["source"]):
            reserves.append(DailyRecommendation(batch_date=day, batch_no=number, **item))
            blocked.add(key)
    return reserves


async def get_daily_recommendations(batch_no: Optional[int] = None) -> dict[str, Any]:
    """Return today's cached batch (auto-generating if missed 06:00); supports viewing previous batch."""
    # Slow upstreams can leave the 06:00 generator running at the 06:05 Plex sync.
    # Serialize the read/create path so both callers share one batch and one pool.
    async with _batch_lock:
        return await _get_daily_recommendations(batch_no)


async def _get_daily_recommendations(batch_no: Optional[int] = None) -> dict[str, Any]:
    today = current_recommend_date()
    top_artists, lib_tracks, in_lib_keys, _ = await _load_library_profile()

    async with AsyncSessionLocal() as session:
        # Find latest batch_no for today
        max_batch_res = await session.execute(
            select(func.max(DailyRecommendation.batch_no)).where(DailyRecommendation.batch_date == today)
        )
        latest_batch_no = max_batch_res.scalar() or 0

        if latest_batch_no == 0 and lib_tracks:
            # Generate first batch for today
            mode = await get_setting_value(session, "recommend.mode", "balanced")
            candidates = await _generate_candidates(target_count=POOL_SIZE, mode=mode)
            if candidates:
                latest_batch_no = 1
                await _save_batch(session, today, 1, candidates)

        target_batch = batch_no if (batch_no and batch_no <= latest_batch_no) else latest_batch_no
        rows: list[DailyRecommendation] = []
        used_date = today

        if target_batch > 0:
            rows = (
                await session.execute(
                    select(DailyRecommendation)
                    .where(
                        DailyRecommendation.batch_date == today,
                        DailyRecommendation.batch_no == target_batch,
                        DailyRecommendation.dismissed == False,  # noqa: E712
                    )
                    .order_by(DailyRecommendation.position.asc())
                )
            ).scalars().all()
        else:
            # Fallback to most recent successful batch from a previous day if online failed
            last_row = (
                await session.execute(
                    select(DailyRecommendation)
                    .order_by(desc(DailyRecommendation.batch_date), desc(DailyRecommendation.batch_no))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if last_row:
                used_date = last_row.batch_date
                target_batch = last_row.batch_no
                rows = (
                    await session.execute(
                        select(DailyRecommendation)
                        .where(
                            DailyRecommendation.batch_date == used_date,
                            DailyRecommendation.batch_no == target_batch,
                            DailyRecommendation.dismissed == False,  # noqa: E712
                        )
                        .order_by(DailyRecommendation.position.asc())
                    )
                ).scalars().all()

        mode = await get_setting_value(session, "recommend.mode", "balanced")

    return {
        "batch_date": used_date,
        "batch_no": target_batch,
        "latest_batch_no": latest_batch_no,
        "has_previous_batch": target_batch > 1,
        "mode": mode,
        "library_tracks": len(lib_tracks),
        "library_artists": len(top_artists),
        "items": [rec_to_dict(r, in_lib_keys) for r in rows],
    }


async def refresh_daily_recommendations(mode: Optional[str] = None) -> dict[str, Any]:
    """Generate a new batch ('换一批'); only replaces current batch if generation succeeds (§4.1)."""
    async with _batch_lock:
        return await _refresh_daily_recommendations(mode)


async def _refresh_daily_recommendations(mode: Optional[str]) -> dict[str, Any]:
    today = current_recommend_date()
    async with AsyncSessionLocal() as session:
        active_mode = mode or await get_setting_value(session, "recommend.mode", "balanced")
        # Exclude items already shown today so refresh feels fresh
        prev_keys = set(
            (
                await session.execute(
                    select(DailyRecommendation.norm_key).where(DailyRecommendation.batch_date == today)
                )
            )
            .scalars()
            .all()
        )
        max_batch_res = await session.execute(
            select(func.max(DailyRecommendation.batch_no)).where(DailyRecommendation.batch_date == today)
        )
        next_batch = (max_batch_res.scalar() or 0) + 1

    candidates = await _generate_candidates(target_count=POOL_SIZE, mode=active_mode, exclude_keys=prev_keys)
    if not candidates:
        # Retry without excluding today's keys if pool was exhausted
        candidates = await _generate_candidates(target_count=POOL_SIZE, mode=active_mode)
    if not candidates:
        data = await _get_daily_recommendations()
        data["refresh_error"] = "换批失败，已保留当前推荐列表"
        return data

    async with AsyncSessionLocal() as session:
        await _save_batch(session, today, next_batch, candidates)

    return await _get_daily_recommendations(batch_no=next_batch)


async def dismiss_recommendation(rec_id: int) -> dict[str, Any]:
    """Mark track as '不感兴趣', persist to DislikedTrack, and return undo info + optional replacement."""
    async with AsyncSessionLocal() as session:
        rec = await session.get(DailyRecommendation, rec_id)
        if not rec:
            return {"ok": False, "message": "未找到该推荐条目"}
        rec.dismissed = True
        existing = (
            await session.execute(select(DislikedTrack).where(DislikedTrack.norm_key == rec.norm_key))
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                DislikedTrack(
                    norm_key=rec.norm_key,
                    source=rec.source,
                    song_id=rec.song_id,
                    title=rec.title,
                    artist=rec.artist,
                )
            )
        await session.commit()
        return {"ok": True, "rec_id": rec_id, "norm_key": rec.norm_key, "title": rec.title}


async def undo_dismiss_recommendation(rec_id: int) -> dict[str, Any]:
    async with AsyncSessionLocal() as session:
        rec = await session.get(DailyRecommendation, rec_id)
        if not rec:
            return {"ok": False}
        rec.dismissed = False
        dl = (
            await session.execute(select(DislikedTrack).where(DislikedTrack.norm_key == rec.norm_key))
        ).scalar_one_or_none()
        if dl:
            await session.delete(dl)
        await session.commit()
        return {"ok": True, "rec_id": rec_id}
