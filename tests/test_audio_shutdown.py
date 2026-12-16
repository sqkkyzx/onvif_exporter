"""Stop candidate fallback even when the asyncio worker has already been cancelled."""

import asyncio
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

from audio_analysis import sync_detect_audio_candidates
from media_runtime import MediaRuntime


def candidates():
    return [{"uri": f"rtsp://camera.invalid/{name}", "profile_name": name, "profile_token": name}
            for name in ("first", "next")]


class AudioShutdownTests(unittest.IsolatedAsyncioTestCase):
    def runtime(self, audio_fn):
        runtime = MediaRuntime(
            video_fn=Mock(), video_workers=0, max_tasks=10, video_queue_size=1,
            audio_fn=audio_fn, audio_workers=1, audio_queue_size=2,
            stream_ttl=20, analysis_ttl=10, refresh_after=5, cache_limit=4, clean_interval=60,
        )
        self.addAsyncCleanup(runtime.close)
        return runtime

    async def test_close_does_not_wait_for_current_sample_or_start_another(self):
        runtime = self.runtime(sync_detect_audio_candidates)
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def blocked(command, **kwargs):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise AssertionError("test did not release audio thread")
            return subprocess.CompletedProcess(command, 1, b"", b"")

        with patch.object(subprocess, "run", side_effect=blocked) as run:
            runtime.start()
            try:
                runtime.audio_jobs.submit("active", candidates())
                runtime.audio_jobs.submit("waiting", candidates())
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.wait_for(runtime.close(), 1)
                await asyncio.wait_for(runtime.audio_jobs.queue.join(), 1)
            finally:
                release.set()
                # Join only in this test to observe the worker's final actions.
                await asyncio.to_thread(runtime.audio_pool.shutdown, wait=True)
            run.assert_called_once()
        self.assertFalse(runtime.audio_jobs.active)
        self.assertFalse(runtime.audio.entries)

    async def test_audio_timeout_is_counted_per_refresh_and_cache_hits_do_not_count(self):
        backend = Mock(side_effect=[
            (None, [{"deadline_exceeded": False}, {"deadline_exceeded": True}]),
            ({"audio_probe_success": True}, [{"deadline_exceeded": False}]),
        ])
        runtime = self.runtime(backend)
        jobs = runtime.audio_jobs
        runtime.start()
        for key in ("A", "A", "B", "B"):
            runtime.snapshot(key, "rtsp://camera.invalid/video", candidates())
            await asyncio.wait_for(jobs.queue.join(), 2)
        self.assertEqual((jobs.tasks, jobs.successes, jobs.timeouts, jobs.failures), (2, 1, 1, 0))

    async def test_one_argument_audio_backend_still_receives_original_candidates(self):
        seen = []

        def backend(items):
            seen.append(items)
            return None, []

        runtime = self.runtime(backend)
        items = candidates()
        await runtime._audio("active", items)
        await runtime.close()
        await runtime._audio("late", items)
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0], items)
        self.assertEqual(runtime.audio.entries["active"][1], {})
        self.assertNotIn("late", runtime.audio.entries)
