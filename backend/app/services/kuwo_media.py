"""Check suspiciously small Kuwo responses without consuming a player's byte range."""
from __future__ import annotations

import asyncio
import io
import re

import httpx
from mutagen import File as MutagenFile


_LIMIT = 1024 * 1024


def _size(response: httpx.Response) -> tuple[int | None, bool]:
    """Return total object length and whether the response contains the whole file."""
    if response.status_code == 206 or "content-range" in response.headers:
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", ""), re.I)
        if not match:
            return None, False
        start, end, total = map(int, match.groups())
        return total, start == 0 and end + 1 == total
    length = response.headers.get("content-length", "")
    return (int(length) if length.isdigit() else None), True


def _short_audio(data: bytes, expected_ms: int) -> bool:
    try:
        audio = MutagenFile(io.BytesIO(data))
        seconds = audio.info.length
    except Exception:
        # Unsupported containers alone are insufficient evidence of a short clip.
        return False
    return 0 < seconds <= 35 and seconds * 2000 < expected_ms


async def is_notice(client: httpx.AsyncClient, response: httpx.Response, expected_ms: int) -> bool:
    """Only compare duration on complete media. Never use a fragment's size as the file size."""
    if response.status_code not in (200, 206):
        return False
    mime = response.headers.get("content-type", "").lower()
    if mime.startswith(("text/", "application/json")):
        return True
    total, complete = _size(response)
    if not expected_ms or expected_ms < 30_000 or (total is not None and total > _LIMIT):
        return False
    if complete and total is not None and not response.headers.get("content-encoding"):
        # httpx retains aread() content for the downstream StreamingResponse.
        data = await response.aread()
        if len(data) != total:
            return False
    else:
        # Player may request e.g. bytes=0-1. Keep that stream intact for playback.
        headers = {"Range": f"bytes=0-{_LIMIT - 1}", "Accept-Encoding": "identity"}
        async with client.stream("GET", response.request.url, headers=headers) as probe:
            size, whole = _size(probe)
            if probe.status_code not in (200, 206) or not whole or (size and size > _LIMIT):
                return False
            buf = bytearray()
            async for chunk in probe.aiter_bytes(32768):
                if len(buf) + len(chunk) > _LIMIT:
                    return False
                buf.extend(chunk)
            if size is not None and len(buf) != size:
                return False
            data = bytes(buf)
    return await asyncio.to_thread(_short_audio, data, expected_ms)
