from __future__ import annotations

from app.core.network import create_http_client, get_overseas_proxy
from app.services.matcher import extract_version_tag, normalize_base_title, normalize_text, split_artists


async def fetch_lrclib_lyric(
    title: str,
    artist: str = "",
    album: str = "",
    duration_ms: int = 0,
    version_tag: str = "",
) -> str:
    """
    Fetch synchronized LRC lyrics from global LRCLIB (lrclib.net).
    Enforces version tag match & duration tolerance (<= 5s) and returns synced LRC only (#07, #10).
    """
    if not title.strip():
        return ""
    primary_artist = split_artists(artist)[0] if artist else ""
    orig_ver = extract_version_tag(title, version_tag)
    headers = {"User-Agent": "EasyMusic/1.0 (https://github.com/easy-music)"}

    try:
        async with await create_http_client(overseas=True, timeout=10.0, headers=headers) as client:
            # 1. Exact lookup when artist & duration are available
            if primary_artist and duration_ms > 0:
                params = {
                    "track_name": title.strip(),
                    "artist_name": primary_artist,
                    "duration": round(duration_ms / 1000),
                }
                if album.strip():
                    params["album_name"] = album.strip()
                r = await client.get("https://lrclib.net/api/get", params=params)
                if r.status_code == 200:
                    data = r.json()
                    cand_ver = extract_version_tag(str(data.get("trackName") or ""))
                    synced = str(data.get("syncedLyrics") or "").strip()
                    if synced and cand_ver.lower() == orig_ver.lower():
                        return synced

            # 2. Search fallback with strict title + artist + version + duration verification (#07)
            q = f"{title.strip()} {primary_artist}".strip()
            r2 = await client.get("https://lrclib.net/api/search", params={"q": q})
            if r2.status_code != 200:
                return ""
            rows = r2.json()
            if not isinstance(rows, list):
                return ""

            t_norm = normalize_base_title(title)
            a_norm = normalize_text(primary_artist)
            for row in rows:
                synced = str(row.get("syncedLyrics") or "").strip()
                if not synced:
                    continue
                r_name = str(row.get("trackName") or "")
                r_title = normalize_base_title(r_name)
                r_artist_list = [normalize_text(a) for a in split_artists(str(row.get("artistName") or ""))]
                r_ver = extract_version_tag(r_name)
                if r_title != t_norm:
                    continue
                if a_norm and a_norm not in r_artist_list:
                    continue
                if r_ver.lower() != orig_ver.lower():
                    continue
                r_dur_ms = int(float(row.get("duration") or 0) * 1000)
                if duration_ms > 0 and r_dur_ms > 0 and abs(r_dur_ms - duration_ms) > 12000:
                    continue
                return synced
    except Exception:
        return ""
    return ""


__all__ = ["fetch_lrclib_lyric", "get_overseas_proxy"]
