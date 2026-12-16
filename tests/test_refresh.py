"""Drive the production refresh scheduler with deterministic scrape and sample times."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from media_runtime import MediaRuntime

VIDEO = "rtsp://user:private-password@camera.invalid/video?ticket=private-ticket"
AUDIO = [{"profile_token": "main", "uri": VIDEO}]


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("media_runtime.time"))
        self.enterContext(patch("media_runtime.random")).uniform.return_value = 0

    def runtime(self, **overrides):
        settings = {
            "video_fn": Mock(), "video_workers": 1, "max_tasks": 10, "video_queue_size": 4,
            "audio_fn": Mock(return_value=({"audio_volume_db": -32.0}, [])),
            "audio_workers": 1, "audio_queue_size": 4, "stream_ttl": 90, "analysis_ttl": 90,
            "refresh_after": 70, "cache_limit": 4, "clean_interval": 300,
        }
        runtime = MediaRuntime(**(settings | overrides))
        runtime.video_pool.run = AsyncMock(return_value={
            "stream_exists": True, "analysis": {"brightness": 44} if runtime.image_enabled else {},
        })
        self.addAsyncCleanup(runtime.close)
        runtime.start()
        return runtime

    def scrape(self, runtime, now, channel="A", candidates=AUDIO):
        self.clock.monotonic.return_value = now
        return runtime.snapshot(runtime.key(channel, VIDEO), VIDEO, candidates)

    async def finish_at(self, runtime, now):
        self.clock.monotonic.return_value = now
        for jobs in (runtime.video_jobs, runtime.audio_jobs):
            await asyncio.wait_for(jobs.queue.join(), 2)
            self.assertFalse(jobs.active)
            self.assertEqual(jobs.failures, 0)

    async def test_every_scrape_after_cold_start_gets_fresh_measurements(self):
        runtime = self.runtime()
        first = self.scrape(runtime, 0)
        self.assertFalse(first.stream.valid)
        await self.finish_at(runtime, 2)
        for now in (60, 120, 180, 240):
            snapshot = self.scrape(runtime, now)
            for sample in (snapshot.stream, snapshot.image, snapshot.audio):
                self.assertTrue(sample.valid)
                self.assertEqual(sample.age, 58)
            self.assertEqual((snapshot.video_state, snapshot.audio_state), ("queued", "queued"))
            duplicate = self.scrape(runtime, now)
            self.assertEqual((duplicate.video_state, duplicate.audio_state), ("pending", "pending"))
            await self.finish_at(runtime, now + 2)
        self.assertEqual(runtime.video_pool.run.await_count, 5)
        self.assertEqual(runtime.audio_fn.call_count, 5)

    async def test_threshold_remains_effective_without_excess_refreshes(self):
        runtime = self.runtime(stream_ttl=180, analysis_ttl=180)
        self.scrape(runtime, 0)
        await self.finish_at(runtime, 2)
        for now in (30, 60, 71):
            sample = self.scrape(runtime, now)
            self.assertEqual((sample.video_state, sample.audio_state), ("cached", "cached"))
        at_threshold = self.scrape(runtime, 72)
        self.assertEqual((at_threshold.video_state, at_threshold.audio_state), ("queued", "queued"))

    async def test_shorter_ttl_affects_only_the_relevant_workers(self):
        for stream_ttl, analysis_ttl, images, expected in (
            (118, 180, True, ("queued", "cached")),  # age + interval exactly reaches TTL
            (180, 90, True, ("queued", "queued")),
            (180, 90, False, ("cached", "queued")),
        ):
            with self.subTest(stream_ttl=stream_ttl, images=images):
                runtime = self.runtime(stream_ttl=stream_ttl, analysis_ttl=analysis_ttl, image_enabled=images)
                self.scrape(runtime, 0)
                await self.finish_at(runtime, 2)
                snapshot = self.scrape(runtime, 60)
                self.assertEqual((snapshot.video_state, snapshot.audio_state), expected)
                await self.finish_at(runtime, 62)

    async def test_audio_predicts_from_its_own_profile_history(self):
        runtime = self.runtime()
        self.scrape(runtime, 0)
        await self.finish_at(runtime, 2)
        self.scrape(runtime, 30, candidates=[{"profile_token": "other", "uri": VIDEO}])
        await self.finish_at(runtime, 32)
        snapshot = self.scrape(runtime, 60)
        # Video was requested 30s ago. This exact audio source was last requested 60s ago.
        self.assertEqual((snapshot.video_state, snapshot.audio_state), ("cached", "queued"))

    async def test_pending_work_never_extends_the_hard_expiry(self):
        runtime = self.runtime()
        self.scrape(runtime, 0)
        await self.finish_at(runtime, 2)
        self.scrape(runtime, 60)
        # No yield to the workers until the next scrape arrives at exact expiry.
        expired = self.scrape(runtime, 92)
        self.assertEqual((expired.video_state, expired.audio_state), ("pending", "pending"))
        for sample in (expired.stream, expired.image, expired.audio):
            self.assertFalse(sample.valid)
            self.assertEqual(sample.age, 90)
        self.assertEqual(runtime.video_jobs.queue.qsize(), 1)
        self.assertEqual(runtime.audio_jobs.queue.qsize(), 1)

    async def test_interleaved_channels_keep_separate_bounded_and_opaque_histories(self):
        runtime = self.runtime(cache_limit=2)
        self.scrape(runtime, 0, "A")
        await self.finish_at(runtime, 2)
        self.scrape(runtime, 55, "B")
        await self.finish_at(runtime, 57)
        sample = self.scrape(runtime, 60, "A")
        self.assertEqual((sample.video_state, sample.audio_state), ("queued", "queued"))
        self.scrape(runtime, 61, "C")
        self.assertEqual(list(runtime._video_scrapes), [runtime.key("A", VIDEO), runtime.key("C", VIDEO)])
        for history in (runtime._video_scrapes, runtime._audio_scrapes):
            self.assertEqual(len(history), 2)
            self.assertNotIn("private-password", repr(history))
            self.assertNotIn("private-ticket", repr(history))
