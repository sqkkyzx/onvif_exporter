import asyncio
import os
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import audio_analysis as audio
import camera_probe
import main


def make_profile(token, width, height, *, audio=False, encoding="H264", source=None):
    return SimpleNamespace(
        token=token,
        Name=token,
        VideoEncoderConfiguration=SimpleNamespace(
            Encoding=encoding,
            Resolution=SimpleNamespace(Width=width, Height=height),
        ),
        AudioEncoderConfiguration=SimpleNamespace(Encoding="AAC") if audio else None,
        VideoSourceConfiguration=SimpleNamespace(SourceToken=source) if source is not None else None,
    )


def candidate(token, uri=None):
    return {"profile_token": token, "profile_name": token, "uri": uri or f"rtsp://camera/{token}"}


def pcm(level):
    return struct.pack("<h", round(32768 * 10 ** (level / 20))) * 32000


class AudioProfileTests(unittest.TestCase):
    def test_webrtc_vad_rejects_silence(self):
        self.assertFalse(audio._voice_active(bytes(32000)))

    def test_main_stream_audio_does_not_change_video_substream_selection(self):
        main_stream = make_profile("main", 1920, 1080, audio=True)
        substream = make_profile("sub", 640, 360)
        profiles = [main_stream, substream]

        video = camera_probe.select_lowest_resolution_profile(profiles)

        self.assertIs(video, substream)
        self.assertEqual(camera_probe.select_audio_profiles(profiles, video), [main_stream, substream])

    def test_prefer_existing_video_audio_then_smallest_alternative(self):
        selected = make_profile("selected", 640, 480, audio=True)
        large = make_profile("large", 1920, 1080, audio=True)
        small = make_profile("small", 320, 240, audio=True)

        self.assertEqual(camera_probe.select_audio_profiles([large, small, selected], selected), [selected, small, large])

    def test_audio_fallback_excludes_other_camera_sources(self):
        selected = make_profile("sub", 640, 360, source="camera-1")
        same_source = make_profile("main", 1920, 1080, audio=True, source="camera-1")
        other_source = make_profile("other", 320, 240, audio=True, source="camera-2")

        self.assertEqual(camera_probe.select_audio_profiles([other_source, selected, same_source], selected), [same_source, selected])

    def test_missing_candidate_source_is_kept_for_compatibility(self):
        selected = make_profile("sub", 640, 360, source="camera-1")
        unknown_source = make_profile("audio", 1920, 1080, audio=True)

        self.assertEqual(camera_probe.select_audio_profiles([selected, unknown_source], selected), [unknown_source, selected])

    def test_unknown_selected_source_keeps_advertised_audio_candidates(self):
        for source in (None, ""):
            with self.subTest(source=source):
                selected = make_profile("sub", 640, 360, source=source)
                audio = make_profile("audio", 1920, 1080, audio=True, source="camera-1")

                self.assertEqual(camera_probe.select_audio_profiles([selected, audio], selected), [audio, selected])

    def test_absent_audio_metadata_still_tries_video_uri(self):
        selected = make_profile("sub", 640, 360)
        media = Mock()
        result = camera_probe.get_audio_stream_candidates(media, [selected], selected, "rtsp://camera/sub", "camera")

        self.assertEqual(result, [candidate("sub")])
        media.GetStreamUri.assert_not_called()

    def test_failed_audio_uri_resolution_falls_back_to_video(self):
        selected = make_profile("sub", 640, 360)
        audio = make_profile("main", 1920, 1080, audio=True)
        media = Mock()
        media.GetStreamUri.side_effect = RuntimeError("unsupported profile")

        result = camera_probe.get_audio_stream_candidates(media, [audio, selected], selected, "rtsp://camera/sub", "camera")

        self.assertEqual(result, [candidate("sub")])

    def test_invalid_audio_uri_does_not_hide_later_candidates_or_video(self):
        selected = make_profile("sub", 640, 360)
        first = make_profile("bad", 1280, 720, audio=True)
        second = make_profile("main", 1920, 1080, audio=True)
        media = Mock()
        for bad_uri in (None, "", b"rtsp://camera/bad", []):
            with self.subTest(uri=bad_uri):
                media.GetStreamUri.side_effect = [
                    SimpleNamespace(Uri=bad_uri), SimpleNamespace(Uri="rtsp://camera/main"),
                ]
                result = camera_probe.get_audio_stream_candidates(
                    media, [selected, first, second], selected, "rtsp://camera/sub", "camera",
                )
                self.assertEqual(result, [candidate("main"), candidate("sub")])

    def test_audio_uri_timeout_restores_transport_and_preserves_video_fallback(self):
        selected = make_profile("sub", 640, 360)
        audio = make_profile("main", 1920, 1080, audio=True)
        media = Mock()
        transport = media.zeep_client.transport
        transport.operation_timeout = 30.0

        def fail_with_timeout(_):
            self.assertEqual(transport.operation_timeout, (1.0, 1.0))
            raise TimeoutError("audio URI lookup timed out")

        media.GetStreamUri.side_effect = fail_with_timeout
        with patch.object(camera_probe.time, "monotonic", side_effect=[100.0, 100.0]):
            result = camera_probe.get_audio_stream_candidates(media, [audio, selected], selected, "rtsp://camera/sub", "camera")

        self.assertEqual(result, [candidate("sub")])
        self.assertEqual(transport.operation_timeout, 30.0)
        media.GetStreamUri.assert_called_once()

    def test_exhausted_lookup_budget_skips_alternatives_but_keeps_video_uri(self):
        selected = make_profile("sub", 640, 360)
        first = make_profile("first", 1280, 720, audio=True)
        second = make_profile("second", 1920, 1080, audio=True)
        media = Mock()
        media.create_type.side_effect = lambda _: SimpleNamespace()
        media.GetStreamUri.return_value = SimpleNamespace(Uri="rtsp://camera/first")
        media.zeep_client.transport.operation_timeout = None

        with patch.object(camera_probe.time, "monotonic", side_effect=[100.0, 100.0, 102.1]):
            result = camera_probe.get_audio_stream_candidates(media, [selected, first, second], selected, "rtsp://camera/sub", "camera")

        self.assertEqual(result, [candidate("first"), candidate("sub")])
        media.GetStreamUri.assert_called_once()
        self.assertEqual(media.GetStreamUri.call_args.args[0].ProfileToken, "first")
        self.assertIsNone(media.zeep_client.transport.operation_timeout)

    def test_duplicate_audio_uris_are_probed_once_and_loopback_is_fixed(self):
        selected = make_profile("sub", 640, 360)
        first = make_profile("first", 1280, 720, audio=True)
        second = make_profile("second", 1920, 1080, audio=True)
        media = Mock()
        media.create_type.side_effect = lambda _: SimpleNamespace()
        media.GetStreamUri.return_value = SimpleNamespace(Uri="rtsp://0.0.0.0:8554/audio?transport=1")

        result = camera_probe.get_audio_stream_candidates(media, [selected, first, second], selected, "rtsp://camera/sub", "camera")

        self.assertEqual(result, [candidate("first", "rtsp://camera:8554/audio?transport=1"), candidate("sub")])

    def test_inaccurate_audio_metadata_can_fall_back_to_original_video_stream(self):
        selected = make_profile("sub", 640, 360)
        advertised = make_profile("main", 1920, 1080, audio=True)
        media = Mock()
        media.GetStreamUri.return_value = SimpleNamespace(Uri="rtsp://camera/main")
        candidates = camera_probe.get_audio_stream_candidates(media, [selected, advertised], selected, "rtsp://camera/sub", "camera")

        with patch.object(audio, "_sample_pcm", side_effect=[None, pcm(-32.5)]) as detect:
            result, _ = audio.sync_detect_audio_candidates(candidates)

        self.assertEqual([c.args[0] for c in detect.call_args_list], ["rtsp://camera/main", "rtsp://camera/sub"])
        self.assertEqual(result["audio_profile_token"], "sub")
        self.assertEqual(result["audio_volume_db"], -32.5)

    def test_failed_first_audio_candidate_uses_next_and_stops_after_success(self):
        candidates = [candidate("first"), candidate("second"), candidate("third")]
        with patch.object(audio, "_sample_pcm", side_effect=[None, pcm(-23.5)]) as detect:
            result, attempts = audio.sync_detect_audio_candidates(candidates)

        self.assertEqual([c.args[0] for c in detect.call_args_list], [candidates[0]["uri"], candidates[1]["uri"]])
        self.assertEqual(result["audio_volume_db"], -23.5)
        self.assertEqual(result["audio_profile_token"], "second")
        self.assertTrue(result["audio_probe_success"])
        self.assertEqual([(item["profile_token"], item["success"]) for item in attempts], [("first", False), ("second", True)])

    def test_all_audio_candidates_fail(self):
        with patch.object(audio, "_sample_pcm", return_value=None) as detect:
            result, attempts = audio.sync_detect_audio_candidates([candidate("first"), candidate("second")])

        self.assertIsNone(result)
        self.assertEqual(detect.call_count, 2)
        self.assertEqual(len(attempts), 2)

    def test_valid_silent_volume_is_still_a_success(self):
        with patch.object(audio, "_sample_pcm", return_value=bytes(64000)):
            result, _ = audio.sync_detect_audio_candidates([candidate("audio")])

        self.assertTrue(result["audio_probe_success"])
        self.assertEqual(result["audio_volume_db"], -91.0)

    def test_vad_success_is_separate_from_voice_activity(self):
        with (
            patch.object(audio, "ENABLE_VAD", True),
            patch.object(audio, "_sample_pcm", return_value=pcm(-35.0)),
            patch.object(audio, "_voice_active", return_value=False),
        ):
            result, _ = audio.sync_detect_audio_candidates([candidate("audio")])

        self.assertTrue(result["vad_probe_success"])
        self.assertFalse(result["vad_active"])


class AudioWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_authenticates_each_stream_and_exports_actual_audio_profile(self):
        with patch.dict(os.environ, clear=True):
            policy = main.AccessPolicy.from_env()
        self.enterContext(patch.multiple(
            main, policy=policy, ENABLE_AUDIO=True, AUDIO_WORKER_COUNT=1, AUDIO_QUEUE_MAXSIZE=2,
            REFRESH_THRESHOLD=120,
        ))
        pool = main.OnvifPool(1, 0)
        self.addCleanup(pool.shutdown)
        runtime = main.make_media_runtime()
        self.addAsyncCleanup(runtime.close)
        runtime.video_pool.run = AsyncMock(return_value={
            "stream_exists": True, "analysis": {"brightness": 90.0},
        })
        runtime.audio_fn = Mock(return_value=({
            "audio_probe_success": True, "audio_volume_db": -45.0,
            "audio_profile_token": "main", "audio_profile_name": "Audio main",
        }, []))
        video = {
            "width": 640, "height": 360, "fps": 10, "encoding": "H264",
            "profile_token": "sub", "profile_name": "Video sub",
            "audio_candidates": [candidate("main"), candidate("sub")],
        }
        result = (
            SimpleNamespace(Manufacturer="test", Model="test", FirmwareVersion="1"),
            "rtsp://camera/sub", None, "00:00:00:00:00:00", 0, video, -1,
        )
        with (
            patch.object(main, "media", runtime),
            patch.object(main, "thread_pool", pool),
            patch.object(main, "sync_onvif_probe", return_value=result),
            patch("media_runtime.random.uniform", return_value=0),
        ):
            runtime.start()
            first = await main.probe("camera", "user@x", "p:a/ss")
            self.assertNotIn("onvif_audio_mean_volume_db", first.body.decode())
            await asyncio.wait_for(runtime.video_jobs.queue.join(), 2)
            await asyncio.wait_for(runtime.audio_jobs.queue.join(), 2)
            response = await main.probe("camera", "user@x", "p:a/ss")

        runtime.video_pool.run.assert_awaited_once_with(
            main.sync_detect_stream_frame, "rtsp://user%40x:p%3Aa%2Fss@camera/sub",
        )
        runtime.audio_fn.assert_called_once()
        candidates = runtime.audio_fn.call_args.args[0]
        self.assertEqual([item["uri"] for item in candidates], [
            "rtsp://user%40x:p%3Aa%2Fss@camera/main",
            "rtsp://user%40x:p%3Aa%2Fss@camera/sub",
        ])
        metrics = response.body.decode()
        self.assertIn("onvif_audio_probe_success 1.0", metrics)
        self.assertIn('onvif_audio_stream_profile_info{name="Audio main",token="main"} 1.0', metrics)
        self.assertIn('onvif_video_stream_profile_info{name="Video sub",token="sub"} 1.0', metrics)
        self.assertIn("onvif_audio_mean_volume_db -45.0", metrics)
        self.assertIn("onvif_video_stream_exists 1.0", metrics)
        self.assertIn("onvif_video_cv_brightness 90.0", metrics)


if __name__ == "__main__":
    unittest.main()
