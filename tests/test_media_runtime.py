"""Exercise refresh scheduling without network access or native decoders."""

import asyncio
import multiprocessing
import os
import threading
import time
import unittest
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from unittest.mock import AsyncMock, Mock, patch

import media_runtime as media

VIDEO = "rtsp://cam.invalid/sub"
AUDIO = [{"uri": "rtsp://cam.invalid:554/main?ticket=first", "profile_token": "main"}]
SOUND = {"audio_volume_db": -35.0, "audio_probe_success": True}


def decode(uri):
    return {"stream_exists": True, "analysis": {"brightness": 80.0}}


def crash_child(parent_pid):
    if os.getpid() == parent_pid:
        raise AssertionError("fault injection requires a child process")
    os._exit(23)


def stall_child(sender):
    # Keep this end open until the child is killed. The parent can verify EOF
    # independently of the executor's Future or its cancellation status.
    sender.send(os.getpid())
    time.sleep(30)
    sender.send("decoder unexpectedly returned")


async def read_pipe(receiver, timeout=5):
    async with asyncio.timeout(timeout):
        while not receiver.poll():
            await asyncio.sleep(0.01)
        return receiver.recv()


class VideoPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_child_death_retries_once_and_next_target_recovers(self):
        pool = media.VideoPool(workers=1, max_tasks=10)
        self.addCleanup(pool.close)
        with self.assertLogs(media.logger, "WARNING"), self.assertRaises(BrokenProcessPool):
            await asyncio.wait_for(pool.run(crash_child, os.getpid()), 15)
        self.assertEqual((pool.failures, pool.restarts), (2, 1))
        result = await asyncio.wait_for(pool.run(decode, VIDEO), 10)
        self.assertEqual(result, decode(VIDEO))
        self.assertEqual((pool.failures, pool.restarts), (2, 2))

    async def test_concurrent_failures_replace_one_generation_once(self):
        pool = media.VideoPool(workers=2, max_tasks=10)
        self.addCleanup(pool.close)
        # Let both jobs observe the same dead executor before either retries.
        failed = [Future(), Future()]
        old = pool.executor = Mock()
        old.submit.side_effect = failed
        with (
            patch.object(pool, "_create", wraps=pool._create) as create,
            self.assertLogs(media.logger, "WARNING"),
        ):
            tasks = [asyncio.create_task(pool.run(abs, n)) for n in (-1, -2)]
            await asyncio.sleep(0)
            self.assertEqual(old.submit.call_count, 2)
            for job in failed:
                job.set_exception(BrokenProcessPool())
            self.assertEqual(await asyncio.wait_for(asyncio.gather(*tasks), 10), [1, 2])
            create.assert_called_once()
            old.shutdown.assert_called_once()
            self.assertEqual((pool.failures, pool.restarts), (1, 1))

    async def test_timeout_retries_a_cancelled_peer_but_never_the_timed_out_job(self):
        pool = media.VideoPool(workers=2, max_tasks=10, timeout=0.1)
        self.addCleanup(pool.close)
        stalled, queued = Future(), Future()
        old = pool.executor = Mock()
        old.submit.side_effect = [stalled, queued]
        old.kill_workers.side_effect = queued.cancel
        replacement = Mock()
        replacement.submit.return_value = Future()
        replacement.submit.return_value.set_result(2)
        with patch.object(pool, "_create", return_value=replacement) as create, self.assertLogs(media.logger, "WARNING"):
            first = asyncio.create_task(pool.run(abs, -1))
            await asyncio.sleep(0)
            pool.timeout = 5  # The second caller still has time to retry.
            second = asyncio.create_task(pool.run(abs, -2))
            with self.assertRaises(TimeoutError):
                await first
            self.assertEqual(await asyncio.wait_for(second, 2), 2)
        old.kill_workers.assert_called_once()
        create.assert_called_once()
        replacement.submit.assert_called_once_with(abs, -2)
        self.assertEqual((pool.timeouts, pool.failures, pool.restarts), (1, 0, 1))

    async def test_coincident_timeouts_kill_only_the_expired_generation(self):
        pool = media.VideoPool(workers=2, max_tasks=10, timeout=0.05)
        self.addCleanup(pool.close)
        old = pool.executor = Mock()
        old.submit.side_effect = [Future(), Future()]
        with self.assertLogs(media.logger, "WARNING"):
            errors = await asyncio.gather(pool.run(abs, -1), pool.run(abs, -2), return_exceptions=True)
        self.assertTrue(all(isinstance(error, TimeoutError) for error in errors))
        old.kill_workers.assert_called_once()
        self.assertEqual((pool.timeouts, pool.failures, pool.restarts), (2, 0, 0))


class JobTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_work_counts_queue_and_execution_time_only_once(self):
        jobs = media.Jobs(capacity=2)
        with patch.object(media, "time") as clock:
            clock.monotonic.return_value = 10
            jobs.submit("ok", VIDEO)
            jobs.submit("ok", VIDEO)
            jobs.submit("no-frame", VIDEO)
            clock.monotonic.return_value = 14

            async def finish(key, payload):
                clock.monotonic.return_value += 2
                return key == "ok"

            worker = asyncio.create_task(jobs.worker(finish))
            try:
                await asyncio.wait_for(jobs.queue.join(), 2)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual((jobs.tasks, jobs.successes, jobs.failures), (2, 1, 0))
        self.assertEqual((jobs.queue_wait, jobs.duration), (10, 4))

    async def test_queue_full_cancel_and_exception_release_markers(self):
        jobs = media.Jobs(capacity=1)
        self.assertEqual(jobs.submit("A", VIDEO), "queued")
        self.assertEqual(jobs.submit("A", VIDEO), "pending")
        self.assertEqual(jobs.submit("B", VIDEO), "queue_full")
        self.assertEqual(jobs.active, {"A"})
        self.assertEqual(jobs.dropped, 1)
        started = asyncio.Event()

        async def block(key, payload):
            started.set()
            await asyncio.Event().wait()

        worker = asyncio.create_task(jobs.worker(block))
        await asyncio.wait_for(started.wait(), 2)
        worker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await worker
        await asyncio.wait_for(jobs.queue.join(), 2)
        self.assertFalse(jobs.active)
        self.assertEqual((jobs.tasks, jobs.successes), (0, 0))

        async def fail(key, payload):
            raise ValueError("private-ticket")

        worker = asyncio.create_task(jobs.worker(fail))
        try:
            with self.assertLogs(media.logger, "WARNING") as logs:
                self.assertEqual(jobs.submit("B", VIDEO), "queued")
                await asyncio.wait_for(jobs.queue.join(), 2)
            self.assertNotIn("private-ticket", str(logs.output))
            self.assertFalse(worker.done())
            self.assertFalse(jobs.active)
            self.assertEqual(jobs.failures, 1)
            self.assertEqual((jobs.tasks, jobs.successes), (1, 0))
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


class MediaRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Patch only the media clock. asyncio retains its real timeout clock.
        self.clock = self.enterContext(patch.object(media, "time"))
        self.clock.monotonic.return_value = 100.0
        self.enterContext(patch.object(media, "random")).uniform.return_value = 0

    def runtime(self, **overrides):
        options = {
            "video_fn": decode, "video_workers": 1, "max_tasks": 10, "video_queue_size": 4,
            "audio_fn": Mock(return_value=(SOUND, [])), "audio_workers": 1, "audio_queue_size": 4,
            "stream_ttl": 20, "analysis_ttl": 10, "refresh_after": 5, "cache_limit": 4, "clean_interval": 60,
        }
        runtime = media.MediaRuntime(**(options | overrides))
        self.addAsyncCleanup(runtime.close)
        return runtime

    async def wait_for_refresh(self, runtime):
        for jobs in (runtime.video_jobs, runtime.audio_jobs):
            await asyncio.wait_for(jobs.queue.join(), 2)
            self.assertEqual(jobs.failures, 0)

    async def start_stalled_video(self, runtime):
        receiver, sender = multiprocessing.Pipe(duplex=False)
        self.addCleanup(receiver.close)
        self.addCleanup(sender.close)
        runtime.start()
        runtime.video_jobs.submit("A", sender)
        self.assertNotEqual(await read_pipe(receiver), os.getpid())
        sender.close()
        return receiver

    async def test_video_timeout_kills_real_decoder_invalidates_cache_and_recovers(self):
        runtime = self.runtime(video_fn=stall_child, video_timeout=1.0, audio_workers=0)
        runtime.streams.put("A", True)
        runtime.images.put("A", {"brightness": 60})
        with self.assertLogs(media.logger, "WARNING"):
            receiver = await self.start_stalled_video(runtime)
            await asyncio.wait_for(runtime.video_jobs.queue.join(), 5)
            with self.assertRaises(EOFError):
                await read_pipe(receiver)
        self.assertFalse(runtime.video_jobs.active)
        self.assertNotIn("A", runtime.streams.entries)
        self.assertNotIn("A", runtime.images.entries)
        self.assertEqual(runtime.video_jobs.failures, 1)
        self.assertEqual((runtime.video_pool.timeouts, runtime.video_pool.restarts), (1, 0))
        runtime.video_fn = decode
        runtime.snapshot("B", VIDEO, [])
        await asyncio.wait_for(runtime.video_jobs.queue.join(), 5)
        self.assertTrue(runtime.snapshot("B", VIDEO, []).stream.value)
        self.assertEqual(runtime.video_pool.restarts, 1)

    async def test_close_kills_real_stalled_decoder_without_restarting(self):
        runtime = self.runtime(video_fn=stall_child, video_timeout=60, audio_workers=0)
        receiver = await self.start_stalled_video(runtime)
        await asyncio.wait_for(runtime.close(), 5)
        with self.assertRaises(EOFError):
            await read_pipe(receiver)
        await asyncio.wait_for(runtime.video_jobs.queue.join(), 2)
        self.assertFalse(runtime.video_jobs.active)
        with self.assertRaises(RuntimeError):
            await runtime.video_pool.run(decode, VIDEO)
        self.assertEqual((runtime.video_pool.timeouts, runtime.video_pool.restarts), (0, 0))

    async def test_blocked_audio_leaves_the_only_video_slot_available(self):
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def slow_audio(candidates):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(20):
                raise AssertionError("audio worker was not released")
            return SOUND, []

        runtime = self.runtime(audio_fn=slow_audio)
        runtime.start()
        try:
            runtime.snapshot("A", VIDEO, AUDIO)
            await asyncio.wait_for(started.wait(), 2)
            runtime.snapshot("B", VIDEO, [])
            await asyncio.wait_for(runtime.video_jobs.queue.join(), 10)
            a = runtime.snapshot("A", VIDEO, AUDIO)
            self.assertTrue(a.stream.value)
            self.assertEqual(a.audio_state, "pending")
            self.assertTrue(runtime.snapshot("B", VIDEO, []).stream.value)
        finally:
            release.set()
        await asyncio.wait_for(runtime.audio_jobs.queue.join(), 2)
        self.assertEqual(runtime.snapshot("A", VIDEO, AUDIO).audio.value, SOUND)

    async def test_disabled_analysis_never_schedules_audio_or_loops_on_missing_image(self):
        runtime = self.runtime(audio_workers=0, image_enabled=False)
        runtime.video_pool.run = AsyncMock(return_value={"stream_exists": True, "analysis": {}})
        runtime.start()
        self.assertEqual(runtime.snapshot("A", VIDEO, AUDIO).video_state, "queued")
        await asyncio.wait_for(runtime.video_jobs.queue.join(), 2)
        snapshot = runtime.snapshot("A", VIDEO, AUDIO)
        self.assertTrue(snapshot.stream.value)
        self.assertEqual(snapshot.video_state, "cached")
        self.assertEqual(snapshot.audio_state, "disabled")
        self.assertIsNone(runtime.audio_pool)
        self.assertFalse(runtime.audio_jobs.active)
        runtime.audio_fn.assert_not_called()

    async def test_shutdown_discards_waiting_jobs_and_their_markers(self):
        runtime = self.runtime()
        runtime.start()
        runtime.snapshot("A", VIDEO, AUDIO)
        runtime.snapshot("B", VIDEO, AUDIO)
        await runtime.close()
        for jobs in (runtime.video_jobs, runtime.audio_jobs):
            self.assertFalse(jobs.active)
            self.assertTrue(jobs.queue.empty())
            await asyncio.wait_for(jobs.queue.join(), 2)

    async def test_failed_refresh_removes_previous_image_and_audio(self):
        runtime = self.runtime(audio_fn=Mock(side_effect=[(SOUND, []), (None, [])]))
        runtime.video_pool.run = AsyncMock(side_effect=[
            decode(VIDEO), {"stream_exists": False, "analysis": {"brightness": 0}},
        ])
        runtime.start()
        runtime.snapshot("A", VIDEO, AUDIO)
        await self.wait_for_refresh(runtime)
        self.clock.monotonic.return_value = 105
        previous = runtime.snapshot("A", VIDEO, AUDIO)
        self.assertTrue(previous.image.valid)
        self.assertEqual(previous.audio.value, SOUND)
        self.assertEqual((previous.video_state, previous.audio_state), ("queued", "queued"))
        await self.wait_for_refresh(runtime)
        snapshot = runtime.snapshot("A", VIDEO, AUDIO)
        self.assertIs(snapshot.stream.value, False)
        self.assertFalse(snapshot.image.valid)
        self.assertEqual(snapshot.audio.value, {})
        self.assertEqual((snapshot.video_state, snapshot.audio_state), ("cached", "cached"))

    async def test_ttl_applies_before_cleanup_and_expired_image_triggers_refresh(self):
        runtime = self.runtime(refresh_after=30)
        runtime.video_pool.run = AsyncMock(return_value=decode(VIDEO))
        runtime.start()
        runtime.snapshot("A", VIDEO, AUDIO)
        await self.wait_for_refresh(runtime)
        self.clock.monotonic.return_value = 110
        snapshot = runtime.snapshot("A", VIDEO, AUDIO)
        self.assertTrue(snapshot.stream.value)
        self.assertFalse(snapshot.image.valid)
        self.assertFalse(snapshot.audio.valid)
        self.assertEqual(snapshot.image.age, 10)
        self.assertEqual((snapshot.video_state, snapshot.audio_state), ("queued", "queued"))

    async def test_worker_exceptions_invalidate_previous_results(self):
        runtime = self.runtime(audio_fn=Mock(side_effect=[(SOUND, []), RuntimeError(), (SOUND, [])]))
        runtime.video_pool.run = AsyncMock(side_effect=[decode(VIDEO), BrokenProcessPool(), decode(VIDEO)])
        runtime.start()
        runtime.snapshot("A", VIDEO, AUDIO)
        await self.wait_for_refresh(runtime)
        self.clock.monotonic.return_value = 105
        with self.assertLogs(media.logger, "WARNING"):
            runtime.snapshot("A", VIDEO, AUDIO)
            for jobs in (runtime.video_jobs, runtime.audio_jobs):
                await asyncio.wait_for(jobs.queue.join(), 2)
                self.assertEqual(jobs.failures, 1)
        failed = runtime.snapshot("A", VIDEO, AUDIO)
        self.assertFalse(any(s.valid for s in (failed.image, failed.stream, failed.audio)))
        self.assertEqual((failed.video_state, failed.audio_state), ("queued", "queued"))
        for jobs in (runtime.video_jobs, runtime.audio_jobs):
            await asyncio.wait_for(jobs.queue.join(), 2)
        recovered = runtime.snapshot("A", VIDEO, AUDIO)
        self.assertTrue(all(s.valid for s in (recovered.image, recovered.stream, recovered.audio)))

    async def test_new_audio_source_or_camera_cannot_inherit_old_measurement(self):
        runtime = self.runtime()
        runtime.video_pool.run = AsyncMock(return_value=decode(VIDEO))
        runtime.start()
        key = runtime.key("cam.invalid", "account", "private-password", "channel-1")
        self.assertNotIn("private-password", key)
        runtime.snapshot(key, VIDEO, AUDIO)
        await asyncio.wait_for(runtime.audio_jobs.queue.join(), 2)
        rotated = [{**AUDIO[0], "uri": "rtsp://cam.invalid:554/main?ticket=second"}]
        self.assertEqual(runtime.snapshot(key, VIDEO, rotated).audio.value, SOUND)
        self.assertEqual(runtime.snapshot(key, VIDEO, []).audio_state, "unavailable")
        for change in ({"profile_token": "other"}, {"uri": "rtsp://cam.invalid:554/other"},
                       {"uri": "rtsp://cam.invalid:8554/main"},
                       {"uri": "rtsp://cam.invalid:554/main?channel=2&subtype=0"}):
            self.assertFalse(runtime.snapshot(key, VIDEO, [AUDIO[0] | change]).audio.valid)
        other = runtime.key("cam.invalid", "account", "private-password", "channel-2")
        self.assertFalse(runtime.snapshot(other, VIDEO, AUDIO).audio.valid)

    def test_cache_evicts_oldest_write_and_cleans_expired_values(self):
        cache = media.Cache(ttl=10, limit=2)
        cache.put("A", True)
        cache.put("B", False)
        self.clock.monotonic.return_value = 102
        cache.put("A", False)
        self.clock.monotonic.return_value = 104
        cache.put("C", True)
        self.assertFalse(cache.read("B", 104).valid)
        self.assertIs(cache.read("A", 104).value, False)
        cache.clean(112)
        self.assertEqual(list(cache.entries), ["C"])
