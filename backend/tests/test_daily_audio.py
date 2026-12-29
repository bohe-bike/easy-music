import asyncio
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
    async def test_reserve_pool_is_private_and_filters_new_library_entries(self):
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from app.core.database import Base

        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        items = [dict(source="kw", song_id=str(i), title=str(i), norm_key=str(i)) for i in range(40)]
        with (
            patch.object(rec_mod, "AsyncSessionLocal", sessions),
            patch.object(rec_mod, "_batch_lock", asyncio.Lock()),
            patch.object(rec_mod, "current_recommend_date", return_value="2026-12-29"),
            patch.object(rec_mod, "_load_library_profile", AsyncMock(return_value=([], [LibraryTrack()], set(), set()))),
            patch.object(rec_mod, "_generate_candidates", AsyncMock(return_value=items)) as generate,
        ):
            first, second = await asyncio.gather(
                rec_mod.get_daily_recommendations(), rec_mod.get_daily_recommendations()
            )
            generate.assert_awaited_once_with(target_count=40, mode="balanced")
            self.assertEqual(first["items"], second["items"])
            self.assertEqual(len(first["items"]), 25)
        async with sessions() as session:
            self.assertEqual(len((await session.scalars(select(DailyRecommendation))).all()), 25)
            session.add(LibraryTrack(rel_path="test.wav", title="25", norm_key="25"))
            await session.commit()
        with patch.object(rec_mod, "AsyncSessionLocal", sessions), patch.object(rec_mod.registry, "is_enabled", return_value=True):
            pool = await rec_mod.load_reserves("2026-12-29", 1)
            self.assertEqual([r.song_id for r in pool], [str(i) for i in range(26, 40)])
            self.assertFalse(await rec_mod.load_reserves("2026-12-29", 2))
            self.assertFalse(await rec_mod.load_reserves("2026-12-30", 1))

    async def test_retry_never_publishes_stale_reserve(self):
        with tempfile.TemporaryDirectory() as tmp:
            work, batch = Path(tmp) / "work", Path(tmp) / "batch"
            work.mkdir()
            selected, stale = work / "selected.wav", work / "reserve.wav"
            for path in (selected, stale):
                path.write_bytes(wav(10))
            manifest = {p.name: {"files": [p.name]} for p in (selected, stale)}
            plex._publish_work_dir_to_batch_dir(work, batch, "2026-12-29", manifest, [selected])
            self.assertTrue(stale.exists())
            self.assertFalse((batch / stale.name).exists())
            self.assertEqual(set(plex._load_batch_manifest(batch)["entries"]), {selected.name})

    async def test_notice_streak_deprioritizes_kw_only_in_this_batch(self):
        health = plex._BatchHealth()
        rec = DailyRecommendation(source="kw", song_id="1", title="Test", artist="A", duration_ms=190000)
        notice = StreamResult(url="https://test.invalid/notice", resolved_source="kw")

        async def client(**kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=wav(6))))

        with tempfile.TemporaryDirectory() as tmp, patch.object(plex, "create_http_client", client):
            for i in range(3):
                with patch.object(plex, "resolve_cross_source_stream", AsyncMock(side_effect=[(notice, None), (None, None)])):
                    fp, _ = await plex._materialize_rec_track(rec, i+1, Path(tmp), "320k", None, health=health)
                    self.assertIsNone(fp)
            self.assertEqual(health.reasons["酷我疑似提示音"], 3)
            self.assertTrue(health.kw_last)
            with patch.object(plex, "resolve_cross_source_stream", AsyncMock(return_value=(None, None))) as resolve:
                await plex._materialize_rec_track(rec, 4, Path(tmp), "320k", None, health=health)
                self.assertEqual(resolve.await_args_list[0].kwargs["excluded_sources"], {"kw"})
                self.assertFalse(resolve.await_args_list[1].kwargs["excluded_sources"])
            self.assertFalse(plex._BatchHealth().kw_last)
            self.assertFalse(list(Path(tmp).iterdir()))

    async def test_retry_budget_and_superseded_runs(self):
        from app import main
        cfg = plex.PlexSyncConfig(enabled=True, auto_sync_daily=True, url="http://plex.invalid", token="tok", section_id="1")
        result = dict(failed_stage="downloading", run_id="run", batch_date="today")
        with (
            patch.object(main, "load_plex_config", AsyncMock(return_value=cfg)),
            patch.object(main, "current_recommend_date", return_value="today"),
            patch.object(main, "get_plex_sync_status", return_value=dict(running=False, run_id="run")),
            patch.object(main, "sync_daily_to_plex", AsyncMock(return_value=result)) as sync,
            patch.object(main.scheduler, "add_job") as schedule,
        ):
            await main._scheduled_plex_daily_sync()
            self.assertEqual(schedule.call_args.kwargs["args"], [1, "run", "today"])
            await main._scheduled_plex_daily_sync(1, "old", "today")
            await main._scheduled_plex_daily_sync(1, "run", "yesterday")
            self.assertEqual(sync.await_count, 1)
            await main._scheduled_plex_daily_sync(3, "run", "today")
            result["verified_in_playlist"] = 25
            await main._scheduled_plex_daily_sync(1, "run", "today")
            self.assertEqual(sync.await_count, 3)
            self.assertEqual(schedule.call_count, 1)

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

        async def run_case(trigger: str, ready_count: int, refill=False):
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

                reserves = [
                    DailyRecommendation(title=title, artist="Tester", source="kw", norm_key=title)
                    for title in ("Unavailable", "Reserve")
                ] if refill else []
                published_count = ready_count + int(refill and trigger == "scheduled")

                async def fake_materialize(rec, idx, work_dir, *args, **kwargs):
                    if idx <= ready_count or rec.title == "Reserve":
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
                                            "file": f"/music/{c.staging_subdir}/2026-12-29/{i:02d} - Tester - "
                                                    + (f"Track {i}" if i <= ready_count else "Reserve") + ".mp3"
                                        }
                                    ]
                                }
                            ],
                        }
                        for i in range(1, published_count + 1)
                    ]

                with (
                    patch.object(plex.settings, "music_dir", tmp),
                    patch.object(plex, "load_plex_config", AsyncMock(return_value=cfg)),
                    patch.object(plex, "get_daily_recommendations", AsyncMock()),
                    patch.object(plex, "load_reserves", AsyncMock(return_value=reserves)),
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
                                "verified_in_playlist": published_count,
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
        res_manual = await run_case("manual", 4, refill=True)
        self.assertFalse(res_manual["ok"])
        self.assertTrue(res_manual["partial_prepare_blocked"])
        self.assertFalse(res_manual["auto_partial_used"])

        restored = await run_case("scheduled", 4, refill=True)
        self.assertTrue(restored["ok"], restored)
        self.assertEqual(restored["replacements"], 1)
        self.assertEqual(restored["failed"], 0)
        self.assertEqual(restored["verified_in_playlist"], 5)
        self.assertFalse(restored["auto_partial_used"])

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

    async def test_per_track_subdir_publish_promote_and_cleanup(self):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from app.core.database import Base

        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        with tempfile.TemporaryDirectory() as tmp:
            music_root = Path(tmp)
            staging_root = music_root / "_DailyRecommend"
            plex._ensure_managed_staging_root(staging_root)
            work = staging_root / ".staging" / "2026-12-28"
            batch = staging_root / "2026-12-28"
            work.mkdir(parents=True)

            rec = DailyRecommendation(
                source="kw",
                song_id="101",
                title="Hero Song",
                artist="Artist One",
                album="Hero Album",
                cover_url="https://test.invalid/cover.jpg",
                duration_ms=190000,
                norm_key="herosong|artistone|",
            )
            stream = StreamResult(url="https://test.invalid/audio.wav", audio_format="wav", resolved_source="kw")
            fake_cover = b"\xff\xd8\xff\xe0FAKEJPEG"

            async def fake_client(**kwargs):
                return httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=wav(190))))

            with (
                patch.object(plex, "resolve_cross_source_stream", AsyncMock(return_value=(stream, None))),
                patch.object(plex, "create_http_client", fake_client),
                patch.object(plex, "_fetch_cover_bytes", AsyncMock(return_value=fake_cover)),
                patch.object(plex, "_fetch_lyric_for_rec", AsyncMock(return_value="[00:01.00]hello")),
                patch.object(plex, "write_audio_tags"),
            ):
                fp, st = await plex._materialize_rec_track(rec, 1, work, "320k", None)

            self.assertEqual(st, "downloaded")
            self.assertIsNotNone(fp)
            self.assertEqual(fp.parent.parent, work)
            self.assertTrue((fp.parent / "cover.jpg").read_bytes() == fake_cover)
            self.assertTrue(fp.with_suffix(".lrc").exists())

            # Add a stray nested reserve file inside work_dir and verify it is NOT published
            stale_dir = work / "02 - Stray - Reserve"
            stale_dir.mkdir()
            stale_fp = stale_dir / "02 - Stray - Reserve.wav"
            stale_fp.write_bytes(wav(10))

            rel_key = fp.relative_to(work).as_posix()
            rel_lrc = fp.with_suffix(".lrc").relative_to(work).as_posix()
            rel_cov = (fp.parent / "cover.jpg").relative_to(work).as_posix()
            manifest = {
                rel_key: {
                    "files": [rel_key, rel_lrc, rel_cov],
                    "origin": "downloaded",
                    "source": "kw",
                    "song_id": "101",
                    "norm_key": rec.norm_key,
                    "title": rec.title,
                    "artist": rec.artist,
                    "album": rec.album,
                    "verified_duration_ms": 190000,
                    "promoted": False,
                },
                stale_fp.relative_to(work).as_posix(): {"files": [stale_fp.relative_to(work).as_posix()]},
            }
            published = plex._publish_work_dir_to_batch_dir(work, batch, "2026-12-28", manifest, [fp])
            pub_fp = published[0]
            self.assertEqual(pub_fp, batch / rel_key)
            self.assertTrue(pub_fp.is_file())
            self.assertTrue((pub_fp.parent / "cover.jpg").is_file())
            self.assertTrue(pub_fp.with_suffix(".lrc").is_file())
            self.assertTrue(stale_fp.exists())
            self.assertFalse((batch / "02 - Stray - Reserve").exists())

            # Promote rated track via nested path
            cfg = plex.PlexSyncConfig(enabled=True, url="http://plex.invalid", token="tok", section_id="16", staging_subdir="_DailyRecommend")
            plex_meta = [{
                "userRating": 10.0,
                "title": "Hero Song",
                "grandparentTitle": "Various Artists",
                "parentTitle": "Wrong Album",
                "Media": [{"Part": [{"file": f"/music/_DailyRecommend/2026-12-28/{rel_key}"}]}],
            }]
            with (
                patch.object(plex.settings, "music_dir", tmp),
                patch.object(plex, "AsyncSessionLocal", sessions),
                patch.object(plex, "_fetch_section_tracks", AsyncMock(return_value=plex_meta)),
                patch.object(plex, "register_downloaded_file", AsyncMock(return_value=None)),
            ):
                promoted, ok, err = await plex._promote_rated_staging_tracks(None, cfg, staging_root)
            self.assertEqual((promoted, ok, err), (1, True, ""))
            self.assertFalse(pub_fp.exists())
            self.assertTrue((music_root / "Artist One" / "Hero Album" / "Hero Song.wav").is_file())
            self.assertTrue(plex._load_batch_manifest(batch)["entries"][rel_key]["promoted"])

            # Cleanup old batch should recycle leftover cover.jpg AND stale nested reserve in .staging/
            removed, suffixes = plex._cleanup_old_staging_dirs_with_paths(staging_root, keep_date="2026-12-29")
            self.assertEqual((removed, suffixes), (1, set()))
            self.assertFalse(batch.exists())
            self.assertFalse(stale_fp.exists())
            self.assertTrue((staging_root / ".trash" / "2026-12-28" / "cover.jpg").is_file())
            self.assertTrue((staging_root / ".trash" / "staging-2026-12-28" / "02 - Stray - Reserve.wav").is_file())

    async def test_scheduled_sync_matches_nested_plex_paths(self):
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

        with tempfile.TemporaryDirectory() as tmp:
            recs = [
                DailyRecommendation(
                    batch_date="2026-12-29", batch_no=1, position=i, source="kw",
                    song_id=str(i + 1), title=f"Track {i + 1}", artist="Tester",
                    duration_ms=190000, norm_key=f"track{i + 1}|tester|", dismissed=False,
                )
                for i in range(5)
            ]
            cfg = plex.PlexSyncConfig(
                enabled=True, url="http://plex.invalid", token="tok", section_id="16",
                playlist_name="今日每日推荐", staging_subdir="_DailyRecommend",
                promote_rated=False, auto_cleanup=False, auto_empty_trash=False,
                auto_sync_daily=True, auto_allow_partial=False,
            )

            async def fake_materialize(rec, idx, work_dir, *args, **kwargs):
                stem = f"{idx:02d} - Tester - {rec.title}"
                td = work_dir / stem
                td.mkdir(parents=True, exist_ok=True)
                fp = td / f"{stem}.mp3"
                fp.write_bytes(b"audio")
                (td / "cover.jpg").write_bytes(b"img")
                return fp, "downloaded"

            async def fake_fetch_tracks(client, c):
                return [
                    {
                        "ratingKey": str(200 + i),
                        "Media": [{"Part": [{"file": f"/music/{c.staging_subdir}/2026-12-29/0{i} - Tester - Track {i}/0{i} - Tester - Track {i}.mp3"}]}],
                    }
                    for i in range(1, 6)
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
                patch.object(plex, "_fetch_section_tracks", side_effect=fake_fetch_tracks),
                patch.object(plex, "_is_plex_section_scanning", AsyncMock(return_value=False)),
                patch.object(
                    plex, "_update_plex_playlist",
                    AsyncMock(return_value={
                        "playlist_updated": True, "playlist_id": "1", "playlist_name": "今日每日推荐",
                        "verified_in_playlist": 5, "old_playlist_deleted": True,
                        "pending_delete_ids": [], "delete_error": "", "reused_playlist": False,
                    }),
                ),
                patch.object(plex, "_persist_last_sync_state", AsyncMock()),
            ):
                res = await plex.sync_daily_to_plex(trigger="scheduled", scan_wait_seconds=1, allow_partial=False)

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["matched_in_plex"], 5)
            self.assertEqual(res["verified_in_playlist"], 5)
            batch = Path(tmp) / "_DailyRecommend" / "2026-12-29"
            entries = plex._load_batch_manifest(batch)["entries"]
            self.assertIn("01 - Tester - Track 1/01 - Tester - Track 1.mp3", entries)
            self.assertIn("01 - Tester - Track 1/cover.jpg", entries["01 - Tester - Track 1/01 - Tester - Track 1.mp3"]["files"])

    async def test_p0_01_local_retry_never_overwrites_library_cover_or_lyrics(self):
        import os

        with tempfile.TemporaryDirectory() as tmp:
            music_root = Path(tmp)
            lib_dir = music_root / "Artist" / "Album"
            lib_dir.mkdir(parents=True)
            lib_audio = lib_dir / "Song.wav"
            lib_cover = lib_dir / "cover.jpg"
            lib_lrc = lib_dir / "Song.lrc"
            lib_audio.write_bytes(wav(190))
            lib_cover.write_bytes(b"private-cover")
            lib_lrc.write_text("private-lyrics", encoding="utf-8")

            local_track = LibraryTrack(
                id=1,
                rel_path="Artist/Album/Song.wav",
                title="Song",
                artist="Artist",
                album="Album",
                norm_key="song|artist|",
                duration_ms=190000,
                is_offline=False,
            )
            rec = DailyRecommendation(
                source="kw",
                song_id="1",
                title="Song",
                artist="Artist",
                album="Album",
                cover_url="https://test.invalid/new.jpg",
                duration_ms=190000,
                norm_key="song|artist|",
            )
            work = music_root / "_DailyRecommend" / ".staging" / "2026-12-29"
            work.mkdir(parents=True)

            # 1) linked_local must copy cover.jpg and .lrc (never hardlink!)
            with patch.object(plex.settings, "music_dir", tmp):
                fp, st = await plex._materialize_rec_track(rec, 1, work, "320k", local_track)
            self.assertEqual(st, "linked_local")
            staged_cover = fp.parent / "cover.jpg"
            staged_lrc = fp.with_suffix(".lrc")
            self.assertNotEqual(os.stat(staged_cover).st_ino, os.stat(lib_cover).st_ino)
            self.assertNotEqual(os.stat(staged_lrc).st_ino, os.stat(lib_lrc).st_ino)

            # 2) Even if a legacy hardlink exists at cover.jpg / .lrc before network download,
            #    atomic temp+replace must leave main library originals completely untouched!
            fp.unlink()
            staged_cover.unlink()
            staged_lrc.unlink()
            os.link(lib_cover, staged_cover)
            os.link(lib_lrc, staged_lrc)

            stream = StreamResult(url="https://test.invalid/audio.wav", audio_format="wav", resolved_source="kw")

            async def fake_client(**kwargs):
                return httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=wav(190))))

            with (
                patch.object(plex.settings, "music_dir", tmp),
                patch.object(plex, "resolve_cross_source_stream", AsyncMock(return_value=(stream, None))),
                patch.object(plex, "create_http_client", fake_client),
                patch.object(plex, "_fetch_cover_bytes", AsyncMock(return_value=b"network-cover")),
                patch.object(plex, "_fetch_lyric_for_rec", AsyncMock(return_value="network-lyrics")),
                patch.object(plex, "write_audio_tags"),
            ):
                fp2, st2 = await plex._materialize_rec_track(rec, 1, work, "320k", None)

            self.assertEqual(st2, "downloaded")
            self.assertEqual(staged_cover.read_bytes(), b"network-cover")
            self.assertEqual(staged_lrc.read_text(encoding="utf-8"), "network-lyrics")
            self.assertEqual(lib_cover.read_bytes(), b"private-cover")
            self.assertEqual(lib_lrc.read_text(encoding="utf-8"), "private-lyrics")
            self.assertTrue(fp2.is_file())

    async def test_p0_02_private_cover_and_lyrics_never_tracked_or_trashed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging_root = root / "_DailyRecommend"
            plex._ensure_managed_staging_root(staging_root)
            work = staging_root / ".staging" / "2026-12-28"
            batch = staging_root / "2026-12-28"
            stem = "01 - Artist - Song"
            work_td = work / stem
            batch_td = batch / stem
            work_td.mkdir(parents=True)
            batch_td.mkdir(parents=True)

            # User puts private cover.jpg and .lrc inside published batch subdir
            priv_cov = batch_td / "cover.jpg"
            priv_lrc = batch_td / f"{stem}.lrc"
            priv_cov.write_bytes(b"my-private-cover")
            priv_lrc.write_text("my-private-lrc", encoding="utf-8")
            plex._save_batch_manifest(batch, "2026-12-28", {})

            # Easy Music stages audio + cover.jpg + .lrc in .staging/
            staged_audio = work_td / f"{stem}.wav"
            staged_audio.write_bytes(wav(190))
            (work_td / "cover.jpg").write_bytes(b"staged-cover")
            (work_td / f"{stem}.lrc").write_text("staged-lrc", encoding="utf-8")
            rel_key = f"{stem}/{stem}.wav"
            manifest = {
                rel_key: {
                    "files": [rel_key, f"{stem}/{stem}.lrc", f"{stem}/cover.jpg"],
                    "origin": "downloaded",
                    "verified_duration_ms": 190000,
                    "promoted": False,
                }
            }
            plex._publish_work_dir_to_batch_dir(work, batch, "2026-12-28", manifest, [staged_audio])

            # Private sidecars must stay intact AND must NOT be registered as managed files!
            self.assertEqual(priv_cov.read_bytes(), b"my-private-cover")
            self.assertEqual(priv_lrc.read_text(encoding="utf-8"), "my-private-lrc")
            pub_entry = plex._load_batch_manifest(batch)["entries"][rel_key]
            self.assertEqual(pub_entry["files"], [rel_key])

            # Next-day cleanup must recycle ONLY audio, keeping user's private cover.jpg & .lrc!
            removed, suffixes = plex._cleanup_old_staging_dirs_with_paths(staging_root, keep_date="2026-12-29")
            self.assertEqual(removed, 1)
            self.assertEqual(suffixes, {f"/_dailyrecommend/2026-12-28/{rel_key}".lower()})
            self.assertFalse((batch_td / f"{stem}.wav").exists())
            self.assertEqual(priv_cov.read_bytes(), b"my-private-cover")
            self.assertEqual(priv_lrc.read_text(encoding="utf-8"), "my-private-lrc")
            self.assertFalse((staging_root / ".trash" / "2026-12-28" / "cover.jpg").exists())
            self.assertFalse((staging_root / ".trash" / "2026-12-28" / f"{stem}.lrc").exists())

    async def test_p1_01_kuwo_unknown_duration_short_notice_blocked_and_fallback(self):
        from app.services.tagger import verify_audio_file

        rec = DailyRecommendation(
            source="kw", song_id="99", title="Mystery", artist="A", duration_ms=0, norm_key="mystery|a|"
        )
        kw_stream = StreamResult(url="https://test.invalid/kw6", audio_format="wav", resolved_source="kw")
        alt_stream = StreamResult(url="https://test.invalid/alt190", audio_format="wav", resolved_source="ytmusic")

        async def fake_client(**kwargs):
            def serve(req):
                return httpx.Response(200, content=wav(6 if req.url.path == "/kw6" else 190))
            return httpx.AsyncClient(transport=httpx.MockTransport(serve))

        with tempfile.TemporaryDirectory() as tmp:
            # Case D: default verify_audio_file keeps real short tracks allowed when caller doesn't opt in
            short_p = Path(tmp) / "real_short.wav"
            short_p.write_bytes(wav(6))
            ok_def, _ = verify_audio_file(short_p, expected_duration_ms=0)
            self.assertTrue(ok_def)

            # Case A: unknown duration + kw 6s notice + no detail -> rejected & fallback succeeds
            health_a = plex._BatchHealth()
            with (
                patch.object(plex, "create_http_client", fake_client),
                patch.object(plex, "resolve_cross_source_stream", AsyncMock(side_effect=[(kw_stream, None), (alt_stream, None)])),
                patch.object(plex.registry.kw, "get_song_detail", AsyncMock(return_value=None)),
                patch.object(plex, "_fetch_cover_bytes", AsyncMock(return_value=None)),
                patch.object(plex, "_fetch_lyric_for_rec", AsyncMock(return_value="")),
                patch.object(plex, "write_audio_tags"),
            ):
                fp_a, st_a = await plex._materialize_rec_track(rec, 1, Path(tmp) / "a", "320k", None, health=health_a)
            self.assertEqual(st_a, "downloaded")
            self.assertIsNotNone(fp_a)
            self.assertEqual(health_a.reasons.get("酷我疑似提示音"), 1)

            # Case B: unknown duration + kw 6s notice + no fallback -> failed
            health_b = plex._BatchHealth()
            with (
                patch.object(plex, "create_http_client", fake_client),
                patch.object(plex, "resolve_cross_source_stream", AsyncMock(side_effect=[(kw_stream, None), (None, None)])),
                patch.object(plex.registry.kw, "get_song_detail", AsyncMock(return_value=None)),
            ):
                fp_b, st_b = await plex._materialize_rec_track(rec, 1, Path(tmp) / "b", "320k", None, health=health_b)
            self.assertEqual((fp_b, st_b), (None, "failed"))
            self.assertEqual(health_b.reasons.get("酷我疑似提示音"), 1)

            # Case C: unknown batch duration, but kw get_song_detail confirms real 6s track -> accepted!
            real_short_detail = TrackItem(source="kw", song_id="99", title="Mystery", artist="A", duration_ms=6000)
            health_c = plex._BatchHealth()
            with (
                patch.object(plex, "create_http_client", fake_client),
                patch.object(plex, "resolve_cross_source_stream", AsyncMock(return_value=(kw_stream, None))),
                patch.object(plex.registry.kw, "get_song_detail", AsyncMock(return_value=real_short_detail)),
                patch.object(plex, "_fetch_cover_bytes", AsyncMock(return_value=None)),
                patch.object(plex, "_fetch_lyric_for_rec", AsyncMock(return_value="")),
                patch.object(plex, "write_audio_tags"),
            ):
                fp_c, st_c = await plex._materialize_rec_track(rec, 1, Path(tmp) / "c", "320k", None, health=health_c)
            self.assertEqual(st_c, "downloaded")
            self.assertIsNotNone(fp_c)
            self.assertEqual(health_c.reasons, {})
