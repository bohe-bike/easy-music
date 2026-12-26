import io
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app.models.db_models import DailyRecommendation
from app.models.schemas import StreamResult, TrackItem
from app.services import plex_sync as plex, stream_fallback as streams
from app.services.kuwo_media import is_notice


def wav(seconds):
    data = io.BytesIO()
    with wave.open(data, "wb") as f:
        f.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        f.writeframes(bytes(16000 * seconds))
    return data.getvalue()


class DailyAudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_song_and_unknown_duration_are_not_notices(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500))) as client:
            for duration in (6000, 0):
                response = httpx.Response(200, content=wav(6))
                self.assertFalse(await is_notice(client, response, duration))
                self.assertEqual(await response.aread(), wav(6))

    async def test_health_reads_media_instead_of_accepting_any_url(self):
        provider = streams.registry.kw
        track = TrackItem(source="kw", song_id="1", title="Foo", artist="Bar", duration_ms=190000)
        stream = StreamResult(url="https://test.invalid/audio", resolved_source="kw")
        for data, expected in ((wav(6), False), (b"not audio" * 8, False), (wav(190), True)):
            def client(timeout):
                return httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=data)))
            with (
                patch.object(provider, "_client", client),
                patch.object(provider, "search_songs", AsyncMock(return_value=([track], 1))),
                patch.object(provider, "get_stream_url", AsyncMock(return_value=stream)),
                patch.object(provider, "get_lyric", AsyncMock(return_value="")),
            ):
                results = {c.capability: c.ok for c in await provider.check_health()}
                self.assertEqual(results["stream"], expected)
                self.assertEqual(results["download"], expected)

    async def test_range_is_not_mistaken_for_complete_media(self):
        for seconds in (6, 40, 190):
            data = wav(seconds)
            def serve(request):
                end = 1 if request.headers["Range"] == "bytes=0-1" else len(data) - 1
                return httpx.Response(206, content=data[:end + 1], headers={
                    "Content-Range": f"bytes 0-{end}/{len(data)}",
                })
            async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
                async with client.stream("GET", "https://test.invalid/a", headers={"Range": "bytes=0-1"}) as r:
                    self.assertEqual(await is_notice(client, r, 190000), seconds == 6)
                    self.assertEqual(await r.aread(), data[:2])

    async def test_notice_is_never_served_or_cached(self):
        registry = streams.registry
        streams.clear_stream_cache()
        self.addCleanup(streams.clear_stream_cache)
        song = TrackItem(source="ytmusic", song_id="2", title="Foo", artist="Bar", duration_ms=190000)
        primary = StreamResult(url="https://test.invalid/short", resolved_source="kw")
        alt = StreamResult(url="https://test.invalid/full", resolved_source="ytmusic")
        def serve(req):
            return httpx.Response(200, content=wav(6 if req.url.path == "/short" else 190))
        async def client(**kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(serve))
        async def play():
            return await streams.open_cross_source_upstream(
                source="kw", song_id="1", title="Foo", artist="Bar", duration_ms=190000,
            )
        with (
            patch.object(registry, "is_enabled", side_effect=lambda name: name in {"kw", "ytmusic"}),
            patch.object(registry.kw, "get_stream_url", AsyncMock(return_value=primary)),
            patch.object(registry.ytmusic, "get_stream_url", AsyncMock(return_value=alt)),
            patch.object(registry.ytmusic, "search_songs", AsyncMock(return_value=([], 0))) as search,
            patch.object(streams, "create_http_client", client),
        ):
            self.assertEqual(await play(), (None, None, None))
            search.return_value = ([song], 1)
            for _ in range(2):
                result, cli, response = await play()
                try:
                    self.assertEqual(result.resolved_source, "ytmusic")
                    self.assertEqual(await response.aread(), wav(190))
                finally:
                    await response.aclose()
                    await cli.aclose()
            self.assertEqual(search.await_count, 2)

    async def test_publish_repairs_managed_file_and_preserves_private_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batch = root / "2026-12-26"
            work = root / ".staging" / batch.name
            work.mkdir(parents=True)
            batch.mkdir()
            rec = DailyRecommendation(title="Foo", artist="Bar", duration_ms=190000, source="kw", song_id="1")
            private = batch / "01 - Bar - Foo.wav"
            private.write_bytes(wav(6))
            target = batch / "01 - Bar - Foo (2).wav"
            target.write_bytes(wav(6))
            target.with_suffix(".lrc").write_text("manual")
            entries = {target.name: {"files": [target.name], "verified_duration_ms": 190000}}
            plex._save_batch_manifest(batch, batch.name, entries)
            fresh = work / target.name
            fresh.write_bytes(wav(190))
            fp, status = await plex._materialize_rec_track(
                rec, 1, work, "auto", None, reuse_dir=batch, manifest_entries=entries,
            )
            self.assertEqual((fp, status), (fresh, "reused"))
            paths = plex._publish_work_dir_to_batch_dir(work, batch, batch.name, entries, [fp])
            self.assertEqual(paths, [target])
            self.assertEqual(target.read_bytes(), wav(190))
            self.assertEqual(private.read_bytes(), wav(6))
            self.assertEqual(target.with_suffix(".lrc").read_text(), "manual")
            self.assertEqual((root / ".trash" / batch.name / target.name).read_bytes(), wav(6))
