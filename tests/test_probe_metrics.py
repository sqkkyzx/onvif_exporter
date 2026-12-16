import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from prometheus_client.parser import text_string_to_metric_families

import main
import video_analysis
from access_policy import AccessPolicy


def samples(body):
    return {sample.name: sample.value
            for family in text_string_to_metric_families(body.decode()) for sample in family.samples}


class ProbeSamplesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, clear=True):
            policy = AccessPolicy.from_env()
        self.enterContext(patch.multiple(
            main, policy=policy, ENABLE_AUDIO=True, AUDIO_WORKER_COUNT=1, ENABLE_VAD=True,
            CV_QUEUE_MAXSIZE=8, AUDIO_QUEUE_MAXSIZE=8, STREAM_CACHE_TTL=60,
            ANALYSIS_CACHE_TTL=30, REFRESH_THRESHOLD=45, CV_CACHE_CLEAN_INTERVAL=180,
        ))
        self.runtime = main.make_media_runtime()
        self.addAsyncCleanup(self.runtime.close)
        self.clock = self.enterContext(patch("media_runtime.time"))
        self.clock.monotonic.return_value = 100.0
        self.enterContext(patch.object(main, "media", self.runtime))
        self.run = AsyncMock()
        self.enterContext(patch.object(main, "thread_pool", SimpleNamespace(run=self.run)))
        self.device = SimpleNamespace(Manufacturer="Cam", Model="A", FirmwareVersion="1")
        self.video = {
            "width": None, "height": None, "fps": None, "encoding": "H264", "profile_token": "low",
            "video_source_token": "A", "profile_name": "Sub",
            "audio_candidates": [{"uri": "rtsp://cam/audio", "profile_token": "mic", "profile_name": "Mic"}],
        }
        self.run.return_value = (self.device, "rtsp://cam/live", None, "unknown", None, self.video, -1)

    async def collect(self, password="private", **kwargs):
        response = await main.probe("cam", "admin", password, **kwargs)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(password.encode(), response.body)
        return samples(response.body)

    async def test_failure_has_no_default_measurements_or_expected_coordinates(self):
        self.run.side_effect = RuntimeError("rtsp://admin:private@cam")
        with self.assertLogs(main.logger, "WARNING") as logged:
            result = await self.collect(expected_pan=0)
        self.assertNotIn("private", str(logged.output))
        self.assertEqual(result, {"probe_success": 0})

    async def test_cold_start_and_unknown_capabilities(self):
        values = await self.collect()
        self.assertEqual(values["onvif_ptz_supported"], 0)
        self.assertEqual(values["onvif_video_stream_cache_valid"], 0)
        self.assertEqual(values["onvif_audio_probe_success"], 0)
        for name in (
            "video_stream_exists", "ptz_pan", "ptz_expected_pan", "imaging_autofocus_enabled",
            "system_time_drift_seconds", "video_resolution_width", "video_framerate_limit",
            "video_cv_sharpness", "video_is_black_screen", "audio_mean_volume_db", "audio_vad_active",
        ):
            self.assertNotIn(f"onvif_{name}", values)

    async def test_partial_ptz_retains_available_axes_and_missing_axis_target(self):
        self.run.return_value = (
            self.device, "rtsp://cam/live", {"pan": 0, "tilt": 0.2}, "unknown", None, self.video, None,
        )
        values = await self.collect(expected_zoom=0)
        self.assertEqual(values["onvif_ptz_supported"], 1)
        self.assertEqual(values["onvif_ptz_pan"], 0)
        self.assertEqual(values["onvif_ptz_tilt"], 0.2)
        self.assertNotIn("onvif_ptz_zoom", values)
        self.assertEqual(values["onvif_ptz_expected_zoom"], 0)

    async def test_real_zero_retained_and_only_explicit_ptz_targets_returned(self):
        self.run.return_value = (
            self.device, "rtsp://cam/live", {"pan": 0.55, "tilt": 0, "zoom": 0}, "unknown", 0, self.video, 0,
        )
        values = await self.collect(expected_tilt=0)
        self.assertEqual(values["onvif_ptz_pan"], 0.55)
        self.assertNotIn("onvif_ptz_expected_pan", values)
        self.assertNotIn("onvif_ptz_expected_zoom", values)
        for key in ("ptz_expected_tilt", "ptz_tilt", "imaging_autofocus_enabled", "system_time_drift_seconds"):
            self.assertEqual(values[f"onvif_{key}"], 0)

    async def test_cache_expiry_independent_of_cleanup_and_audio_completion(self):
        await self.collect()
        video_key, = self.runtime.video_jobs.active
        audio_key, = self.runtime.audio_jobs.active
        self.runtime.streams.put(video_key, True)
        self.runtime.images.put(video_key, {"is_black": True, "brightness": 0})
        self.clock.monotonic.return_value = 110
        self.runtime.audio.put(audio_key, {
            "audio_probe_success": True, "audio_volume_db": -91, "vad_probe_success": True, "vad_active": False,
            "audio_profile_name": "Mic", "audio_profile_token": "mic",
        })
        fresh = await self.collect()
        self.assertEqual(fresh["onvif_video_cv_brightness"], 0)
        self.assertEqual(fresh["onvif_video_is_black_screen"], 1)
        self.assertEqual(fresh["onvif_audio_vad_active"], 0)
        self.assertEqual(fresh["onvif_video_analysis_cache_age_seconds"], 10)
        self.clock.monotonic.return_value = 130
        older = await self.collect()
        self.assertEqual(older["onvif_video_analysis_cache_valid"], 0)
        self.assertNotIn("onvif_video_is_black_screen", older)
        self.assertEqual(older["onvif_audio_mean_volume_db"], -91)
        self.clock.monotonic.return_value = 140
        expired = await self.collect()
        self.assertEqual(expired["onvif_video_stream_exists"], 1)
        self.assertEqual(expired["onvif_audio_probe_success"], 0)
        self.assertNotIn("onvif_audio_mean_volume_db", expired)
        self.assertNotIn("onvif_audio_vad_active", expired)
        self.clock.monotonic.return_value = 160
        self.assertNotIn("onvif_video_stream_exists", await self.collect())

    async def test_same_target_separates_credentials_source_and_profile(self):
        await self.collect()
        key, = self.runtime.video_jobs.active
        self.assertNotIn("private", key)
        self.runtime.streams.put(key, False)
        self.assertEqual((await self.collect())["onvif_video_stream_exists"], 0)
        self.assertNotIn("onvif_video_stream_exists", await self.collect("another-password"))
        self.video["profile_token"] = "new"
        self.assertNotIn("onvif_video_stream_exists", await self.collect())
        self.video.update(profile_token="low", video_source_token="B")
        self.assertNotIn("onvif_video_stream_exists", await self.collect())
        self.assertEqual(len(self.runtime.video_jobs.active), 4)

    async def test_invalid_audio_uri_cannot_poison_video_and_later_audio_can_queue(self):
        candidate = self.video["audio_candidates"][0]
        for invalid in ("rtsp://cam:bad/audio", "rtsp://other-device/audio"):
            candidate["uri"] = invalid
            with self.assertLogs(main.logger, "WARNING"):
                self.assertEqual((await self.collect())["probe_success"], 1)
            self.assertFalse(self.runtime.audio_jobs.active)
        self.assertEqual(self.runtime.video_jobs.queue.qsize(), 1)
        candidate["uri"] = "rtsp://cam/audio"
        await self.collect()
        self.assertEqual(self.runtime.audio_jobs.queue.qsize(), 1)

    async def test_cross_host_stream_never_receives_credentials(self):
        self.run.return_value = (self.device, "rtsp://elsewhere/live", None, "unknown", None, self.video, -1)
        with self.assertLogs(main.logger, "WARNING"):
            values = await self.collect()
        self.assertEqual(values["probe_success"], 1)
        self.assertEqual(values["onvif_video_stream_cache_valid"], 0)
        self.assertFalse(self.runtime.video_jobs.active)
        self.assertFalse(self.runtime.audio_jobs.active)

    async def test_disabled_audio_omits_measurements(self):
        with patch.object(main, "ENABLE_AUDIO", False):
            values = await self.collect()
        self.assertFalse(any(name.startswith("onvif_audio_") for name in values))
        self.assertFalse(self.runtime.audio_jobs.active)


class FrameMeasurementsTests(unittest.TestCase):
    def test_black_and_disabled_analysis_are_distinguishable(self):
        capture = Mock()
        capture.read.return_value = True, np.zeros((8, 8, 3), dtype=np.uint8)
        with (
            patch.dict(os.environ),
            patch.object(video_analysis.cv2, "VideoCapture", return_value=capture),
            patch.multiple(video_analysis, ENABLE_CONTRAST=False, ENABLE_SHARPNESS=False,
                           ENABLE_SATURATION=False, ENABLE_COLOR_TEMPERATURE=False, BLACK_THRESHOLD=15),
        ):
            with patch.object(video_analysis, "ENABLE_BRIGHTNESS", True):
                black = video_analysis.sync_detect_stream_frame("rtsp://cam/live")
            with patch.object(video_analysis, "ENABLE_BRIGHTNESS", False):
                disabled = video_analysis.sync_detect_stream_frame("rtsp://cam/live")
        self.assertEqual(black["analysis"], {"brightness": 0, "is_black": True})
        self.assertTrue(disabled["stream_exists"])
        self.assertEqual(disabled["analysis"], {})
