import io
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app.models.db_models import DailyRecommendation, LibraryTrack
from app.models.schemas import StreamResult, TrackItem
from app.services import plex_sync as plex, recommend as rec_mod, stream_fallback as streams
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

    async def test_scheduled_auto_allow_partial_threshold(self):
        class FakeScalarResult:
            def __init__(self, rows):
                self._rows = rows

            def scalars(self):
                return self

            def all(self):
                return self._rows

        class FakeSession:
            def __init__(self, results):
                self._results = list(results)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, *args, **kwargs):
                return FakeScalarResult(self._results.pop(0) if self._results else [])

        class FakeHttpClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, *args, **kwargs):
                return httpx.Response(200)

        async def run_case(trigger: str, ready_count: int):
            with tempfile.TemporaryDirectory() as tmp:
                recs = [
                    DailyRecommendation(
                        batch_date="2026-12-29",
                        batch_no=1,
                        position=i,
                        source="kw",
                        song_id=str(i + 1),
                        title=f"Track {i + 1}",
                        artist="Tester",
                        duration_ms=190000,
                        norm_key=f"track{i + 1}|tester|",
                        dismissed=False,
                    )
                    for i in range(5)
                ]
                cfg = plex.PlexSyncConfig(
                    enabled=True,
                    url="http://plex.invalid",
                    token="tok",
                    section_id="16",
                    playlist_name="今日每日推荐",
                    staging_subdir="_DailyRecommend",
                    promote_rated=False,
                    auto_cleanup=False,
                    auto_empty_trash=False,
                    auto_sync_daily=True,
                    auto_allow_partial=True,
                )

                async def fake_materialize(rec, idx, work_dir, *args, **kwargs):
                    if idx <= ready_count:
                        fp = work_dir / f"{idx:02d} - Tester - {rec.title}.mp3"
                        fp.write_bytes(b"audio")
                        return fp, "downloaded"
                    return None, "failed"

                def fake_publish(work_dir, batch_dir, batch_date, manifest_entries, ordered_files):
                    batch_dir.mkdir(parents=True, exist_ok=True)
                    out = []
                    for fp in ordered_files:
                        if fp is None:
                            out.append(None)
                        else:
                            dst = batch_dir / fp.name
                            dst.write_bytes(fp.read_bytes())
                            out.append(dst)
                    return out

                async def fake_fetch_tracks(client, c):
                    return [
                        {
                            "ratingKey": str(100 + i),
                            "Media": [
                                {
                                    "Part": [
                                        {
                                            "file": f"/music/{c.staging_subdir}/2026-12-29/{i:02d} - Tester - Track {i}.mp3"
                                        }
                                    ]
                                }
                            ],
                        }
                        for i in range(1, ready_count + 1)
                    ]

                with (
                    patch.object(plex.settings, "music_dir", tmp),
                    patch.object(plex, "load_plex_config", AsyncMock(return_value=cfg)),
                    patch.object(plex, "get_daily_recommendations", AsyncMock()),
                    patch.object(plex, "current_recommend_date", return_value="2026-12-29"),
                    patch.object(plex, "AsyncSessionLocal", return_value=FakeSession([recs, []])),
                    patch.object(plex.httpx, "AsyncClient", FakeHttpClient),
                    patch.object(plex, "_plex_get_json", AsyncMock(return_value={"MediaContainer": {"machineIdentifier": "m1"}})),
                    patch.object(plex, "_materialize_rec_track", side_effect=fake_materialize),
                    patch.object(plex, "_publish_work_dir_to_batch_dir", side_effect=fake_publish),
                    patch.object(plex, "_fetch_section_tracks", side_effect=fake_fetch_tracks),
                    patch.object(plex, "_is_plex_section_scanning", AsyncMock(return_value=False)),
                    patch.object(
                        plex,
                        "_update_plex_playlist",
                        AsyncMock(
                            return_value={
                                "playlist_updated": True,
                                "playlist_id": "1",
                                "playlist_name": "今日每日推荐",
                                "verified_in_playlist": ready_count,
                                "old_playlist_deleted": True,
                                "pending_delete_ids": [],
                                "delete_error": "",
                                "reused_playlist": False,
                            }
                        ),
                    ),
                    patch.object(plex, "_persist_last_sync_state", AsyncMock()),
                ):
                    return await plex.sync_daily_to_plex(trigger=trigger, scan_wait_seconds=1, allow_partial=False)

        # 1) scheduled + auto_allow_partial=True + 4/5 (80%) -> allowed
        res_ok = await run_case("scheduled", 4)
        self.assertTrue(res_ok["ok"])
        self.assertFalse(res_ok["partial_prepare_blocked"])
        self.assertTrue(res_ok["auto_partial_used"])
        self.assertEqual(res_ok["verified_in_playlist"], 4)

        # 2) scheduled + auto_allow_partial=True + 3/5 (60%) -> still blocked
        res_low = await run_case("scheduled", 3)
        self.assertFalse(res_low["ok"])
        self.assertTrue(res_low["partial_prepare_blocked"])
        self.assertFalse(res_low["auto_partial_used"])
        self.assertIn("低于 80% 自动部分发布安全阈值", res_low["error"])

        # 3) manual + allow_partial=False + 4/5 -> still blocked even when auto_allow_partial=True
        res_manual = await run_case("manual", 4)
        self.assertFalse(res_manual["ok"])
        self.assertTrue(res_manual["partial_prepare_blocked"])
        self.assertFalse(res_manual["auto_partial_used"])

    async def test_recommend_excludes_various_artists_seed(self):
        class FakeScalarResult:
            def __init__(self, rows):
                self._rows = rows

            def scalars(self):
                return self

            def all(self):
                return self._rows

        class FakeSession:
            def __init__(self, results):
                self._results = list(results)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, *args, **kwargs):
                return FakeScalarResult(self._results.pop(0) if self._results else [])

        tracks = [
            LibraryTrack(title="A", artist="Various Artists", norm_key="a|va|", is_offline=False),
            LibraryTrack(title="B", artist="V.A.", norm_key="b|va|", is_offline=False),
            LibraryTrack(title="C", artist="VA", norm_key="c|va|", is_offline=False),
            LibraryTrack(title="D", artist="群星", norm_key="d|qx|", is_offline=False),
            LibraryTrack(title="E", artist="Imagine Dragons", norm_key="e|id|", is_offline=False),
        ]
        with patch.object(rec_mod, "AsyncSessionLocal", return_value=FakeSession([tracks, []])):
            top_artists, _, _, _ = await rec_mod._load_library_profile()
        self.assertEqual(top_artists, [("Imagine Dragons", 1)])
