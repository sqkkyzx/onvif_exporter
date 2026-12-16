import asyncio
import os
import threading
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

import main
from onvif_runtime import OnvifBusy, OnvifPool


class OnvifPoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, clear=True):
            self.enterContext(patch.object(main, "policy", main.AccessPolicy.from_env()))
        self.loop = asyncio.get_running_loop()
        self.started = asyncio.Event()
        self.release = threading.Event()
        self.probes = OnvifPool(1, 1)
        self.controls = OnvifPool(1, 0)
        self.addCleanup(self.probes.shutdown)
        self.addCleanup(self.controls.shutdown)
        self.addCleanup(self.release.set)
        self.enterContext(patch.object(main, "thread_pool", self.probes))
        self.enterContext(patch.object(main, "control_pool", self.controls))

    def slow(self, *args, deadline):
        self.loop.call_soon_threadsafe(self.started.set)
        if not self.release.wait(3):
            raise AssertionError("test did not release worker")
        return deadline

    async def start_blocked(self, pool):
        task = asyncio.create_task(pool.run(self.slow, timeout=2))
        await asyncio.wait_for(self.started.wait(), 1)
        return task

    @staticmethod
    async def probe():
        return await main.probe("camera", "user", "test", 80, None, None, None)

    @staticmethod
    async def control():
        return await main.control_ptz(main.ControlRequest(
            target="camera", user="user", password="test", mode="preset", preset="7",
        ))

    async def test_full_probe_queue_rejects_scrape_but_ptz_can_run(self):
        active = await self.start_blocked(self.probes)
        waiting_call = Mock()
        waiting = asyncio.create_task(self.probes.run(waiting_call, timeout=1))
        await asyncio.sleep(0)
        with self.assertRaises(HTTPException) as busy:
            await self.probe()
        self.assertEqual(busy.exception.status_code, 503)
        stats = self.probes.stats
        self.assertEqual((stats.queue_full, stats.waiting, stats.in_flight), (1, 1, 1))
        with patch.object(main, "sync_onvif_control", return_value="ok") as command:
            self.assertEqual((await self.control())["status"], "success")
            command.assert_called_once()
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.release.set()
        await active
        waiting_call.assert_not_called()
        self.assertEqual((stats.tasks, stats.in_flight, stats.waiting), (1, 0, 0))
        self.assertEqual(self.controls.stats.tasks, 1)

    async def test_probe_timeout_keeps_slot_until_thread_returns(self):
        with (
            patch.object(main, "ONVIF_TIMEOUT_SECONDS", 0.1),
            patch.object(main, "sync_onvif_probe", self.slow),
        ):
            response = await asyncio.wait_for(self.probe(), 1)
        self.assertTrue(self.started.is_set())
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"probe_success 0.0", response.body)
        stats = self.probes.stats
        self.assertEqual((stats.timeouts, stats.in_flight, stats.tasks), (1, 1, 0))

        # Timing out while waiting must never submit this operation later.
        expired = Mock()
        with self.assertRaises(OnvifBusy):
            await self.probes.run(expired, timeout=0.05)
        self.release.set()
        self.assertEqual(await self.probes.run(Mock(return_value="ok"), timeout=1), "ok")
        expired.assert_not_called()
        self.assertEqual((stats.timeouts, stats.queue_timeouts, stats.in_flight, stats.tasks), (1, 1, 0, 2))
        self.assertGreaterEqual(stats.duration, 0.1)

    async def test_timeout_from_soap_is_counted_once(self):
        with self.assertRaises(TimeoutError):
            await self.probes.run(Mock(side_effect=TimeoutError), timeout=2)
        stats = self.probes.stats
        self.assertEqual((stats.timeouts, stats.queue_timeouts, stats.in_flight, stats.tasks), (1, 0, 0, 1))

    async def test_cancelled_caller_cannot_free_a_running_control_slot(self):
        active = await self.start_blocked(self.controls)
        active.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await active
        with self.assertRaises(OnvifBusy):
            await self.controls.run(Mock(), timeout=1)
        self.release.set()

    async def test_control_timeout_reports_unknown_result_and_never_replays(self):
        with (
            patch.object(main, "ONVIF_TIMEOUT_SECONDS", 0.1),
            patch.object(main, "sync_onvif_control", side_effect=self.slow) as command,
        ):
            with self.assertRaises(HTTPException) as timeout:
                await asyncio.wait_for(self.control(), 1)
            self.assertEqual(timeout.exception.status_code, 504)
            with self.assertRaises(HTTPException) as busy:
                await self.control()
            self.assertEqual(busy.exception.status_code, 503)
            self.release.set()
            command.assert_called_once()

    async def test_queue_time_is_charged_to_original_deadline(self):
        with patch("onvif_runtime.time") as clock:
            clock.monotonic.return_value = 100.0
            active = await self.start_blocked(self.probes)
            waiting = asyncio.create_task(self.probes.run(lambda *, deadline: deadline, timeout=2))
            await asyncio.sleep(0)
            clock.monotonic.return_value = 101.5
            self.release.set()
            await active
            self.assertEqual(await waiting, 102.0)
            self.assertEqual(self.probes.stats.queue_wait, 1.5)
            self.assertEqual(self.probes.stats.duration, 1.5)
