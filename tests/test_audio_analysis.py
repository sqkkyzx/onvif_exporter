import re
import shutil
import struct
import subprocess
import threading
import unittest
from unittest.mock import call, patch

import audio_analysis as audio

URI = "rtsp://sample-user:fake-pass@camera.invalid/input?token=private-key"
SILENCE = bytes(6400)  # 200 ms of 16 kHz, 16-bit mono PCM


def candidate(name):
    return {"uri": URI, "profile_token": name, "profile_name": f"Profile {name}"}


def output(pcm, status=0, stderr=b""):
    return subprocess.CompletedProcess(["ffmpeg", "-i", URI], status, pcm, stderr)


class AudioAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(
            audio, FFMPEG_AUDIO_SAMPLE_SECONDS=0.2, FFMPEG_AUDIO_TIMEOUT_SECONDS=5, AUDIO_TASK_TIMEOUT_SECONDS=12,
            ENABLE_VAD=True, VAD_AGGRESSIVENESS=2, VAD_MIN_VOICED_RATIO=0.2,
        ))

    def test_one_capture_feeds_volume_and_vad_with_complete_frames(self):
        frames = [struct.pack("<h", 16384 * (-1)**n) * 320 for n in range(10)]
        pcm = b"".join(frames) + b"\0\0"
        with (
            patch.object(subprocess, "run", return_value=output(pcm)) as run,
            patch.object(audio.webrtcvad, "Vad") as vad,
        ):
            vad.return_value.is_speech.side_effect = [True, True] + [False] * 8
            result, attempts = audio.sync_detect_audio_candidates([candidate("A"), candidate("B")])
        run.assert_called_once()
        command = run.call_args.args[0]
        for option, expected in (
            ("-allowed_media_types", "audio"), ("-rtsp_transport", "tcp"), ("-map", "0:a:0"),
            ("-f", "s16le"), ("-ac", "1"), ("-ar", "16000"), ("-t", "0.2"),
        ):
            self.assertEqual(command[command.index(option) + 1], expected)
        self.assertEqual(run.call_args.kwargs["timeout"], 5)
        vad.assert_called_once_with(2)
        self.assertEqual(vad.return_value.is_speech.call_args_list, [call(frame, 16000) for frame in frames])
        self.assertEqual(result, {
            "audio_volume_db": -6.0, "audio_probe_success": True,
            "vad_active": True, "vad_probe_success": True,
            "audio_profile_token": "A", "audio_profile_name": "Profile A",
        })
        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0]["success"])

    def test_silence_is_valid_even_when_vad_is_disabled(self):
        for enabled in (True, False):
            with (
                self.subTest(enabled=enabled),
                patch.object(audio, "ENABLE_VAD", enabled),
                patch.object(subprocess, "run", return_value=output(SILENCE)),
            ):
                result, _ = audio.sync_detect_audio_candidates([candidate("silent")])
                self.assertEqual(result["audio_volume_db"], -91.0)
                self.assertTrue(result["audio_probe_success"])
                self.assertFalse(result["vad_active"])
                self.assertEqual(result["vad_probe_success"], enabled)

    def test_incomplete_or_failed_decode_falls_back_until_first_success(self):
        for bad in (
            output(SILENCE, 1, b"mean_volume: -26.8 dB\nConversion failed!"),
            output(b""), output(SILENCE[:640]), output(SILENCE[:-1]), output(None),
            subprocess.TimeoutExpired(["ffmpeg", "-i", URI], 5, output=SILENCE),
        ):
            with (
                self.subTest(case=type(bad).__name__),
                patch.object(subprocess, "run", side_effect=[bad, output(SILENCE)]) as run,
                self.assertLogs(audio.logger, "WARNING"),
            ):
                result, attempts = audio.sync_detect_audio_candidates([candidate(c) for c in "ABC"])
                self.assertEqual(result["audio_profile_token"], "B")
                self.assertEqual([(a["profile_token"], a["success"]) for a in attempts],
                                 [("A", False), ("B", True)])
                self.assertEqual(run.call_count, 2)

    def test_timeouts_exhaust_one_shared_budget(self):
        clock = self.enterContext(patch.object(audio, "time"))
        clock.monotonic.return_value = 100.0

        def timeout(command, *, timeout, **kwargs):
            clock.monotonic.return_value += timeout
            raise subprocess.TimeoutExpired(command, timeout)

        with (
            patch.object(audio, "FFMPEG_AUDIO_TIMEOUT_SECONDS", 8),
            patch.object(subprocess, "run", side_effect=timeout) as run,
            self.assertLogs(audio.logger, "WARNING") as logs,
        ):
            result, attempts = audio.sync_detect_audio_candidates([candidate(c) for c in "ABCD"])
        self.assertIsNone(result)
        self.assertEqual([c.kwargs["timeout"] for c in run.call_args_list], [8, 4])
        self.assertEqual([(a["profile_token"], a["elapsed"]) for a in attempts], [("A", 8), ("B", 4)])
        self.assertEqual([a["deadline_exceeded"] for a in attempts], [False, True])
        self.assertTrue(all(not a["success"] for a in attempts))
        self.assertNotIn("fake-pass", " ".join(logs.output))

    def test_short_budget_charges_command_preparation_before_starting_ffmpeg(self):
        clock = self.enterContext(patch.object(audio, "time"))
        clock.monotonic.return_value = 100.0
        real_input = audio.ffmpeg.input

        def prepare(*args, **kwargs):
            clock.monotonic.return_value += 0.125
            return real_input(*args, **kwargs)

        with (
            patch.object(audio, "AUDIO_TASK_TIMEOUT_SECONDS", 0.5),
            patch.object(audio.ffmpeg, "input", side_effect=prepare),
            patch.object(subprocess, "run", side_effect=[output(b"", 1), output(SILENCE)]) as run,
            self.assertLogs(audio.logger, "WARNING"),
        ):
            result, _ = audio.sync_detect_audio_candidates([candidate("first"), candidate("next")])
        self.assertEqual([c.kwargs["timeout"] for c in run.call_args_list], [0.375, 0.25])
        self.assertEqual(result["audio_profile_token"], "next")
        self.assertTrue(result["vad_probe_success"])

    def test_stop_during_command_preparation_skips_launch(self):
        stop = threading.Event()
        real_input = audio.ffmpeg.input

        def prepare(*args, **kwargs):
            stop.set()
            return real_input(*args, **kwargs)

        with (
            patch.object(audio.ffmpeg, "input", side_effect=prepare) as inputs,
            patch.object(subprocess, "run") as run,
        ):
            result, _ = audio.sync_detect_audio_candidates([candidate("A"), candidate("B")], stop_event=stop)
        self.assertIsNone(result)
        inputs.assert_called_once()
        run.assert_not_called()

    def test_late_sample_does_not_publish_or_trigger_more_attempts(self):
        clock = self.enterContext(patch.object(audio, "time"))
        clock.monotonic.return_value = 100.0

        def late(*args, **kwargs):
            clock.monotonic.return_value = 112.1
            return output(SILENCE)

        with patch.object(subprocess, "run", side_effect=late) as run:
            result, attempts = audio.sync_detect_audio_candidates([candidate("A"), candidate("B")])
        run.assert_called_once()
        self.assertIsNone(result)
        self.assertEqual(len(attempts), 1)
        self.assertFalse(attempts[0]["success"])

    def test_vad_error_preserves_volume_without_retry_or_exception_details(self):
        with (
            patch.object(audio.webrtcvad, "Vad", side_effect=ValueError(URI)),
            patch.object(subprocess, "run", return_value=output(SILENCE)) as run,
            self.assertLogs(audio.logger, "WARNING") as logs,
        ):
            result, _ = audio.sync_detect_audio_candidates([candidate("A"), candidate("B")])
        run.assert_called_once()
        self.assertTrue(result["audio_probe_success"])
        self.assertEqual(result["audio_volume_db"], -91.0)
        self.assertFalse(result["vad_probe_success"])
        self.assertFalse(result["vad_active"])
        self.assertNotIn("fake-pass", " ".join(logs.output))

    def test_failed_candidates_never_disclose_credentials_or_query_parameters(self):
        errors = [
            output(b"", 1, f"401 Unauthorized\n{URI}\nAuthorization: Bearer abc123".encode()),
            subprocess.TimeoutExpired(["ffmpeg", "-i", URI], 5),
            OSError(URI),
        ]
        for verbose in (True, False):
            with (
                self.subTest(verbose=verbose),
                patch.object(audio, "FFMPEG_VERBOSE_ERROR", verbose),
                patch.object(subprocess, "run", side_effect=errors),
                self.assertLogs(audio.logger, "WARNING") as logs,
            ):
                result, attempts = audio.sync_detect_audio_candidates([candidate(c) for c in "ABC"])
                self.assertIsNone(result)
                self.assertEqual(len(attempts), 3)
                self.assertFalse(any(a["success"] for a in attempts))
                diagnostics = " ".join(logs.output) + repr(attempts)
                self.assertEqual("认证失败" in diagnostics, verbose)
                for secret in ("sample-user", "fake-pass", "private-key", "abc123"):
                    self.assertNotIn(secret, diagnostics)

    @unittest.skipUnless(shutil.which("ffmpeg"), "Requires FFmpeg for local lavfi fixtures")
    def test_local_ffmpeg_pcm_matches_volumedetect(self):
        real_input = audio.ffmpeg.input
        for source in (
            "anullsrc=r=16000:cl=mono:d=0.2",
            "sine=frequency=440:sample_rate=16000:duration=0.2",
        ):
            with self.subTest(source=source):
                reference = subprocess.run(
                    ["ffmpeg", "-nostdin", "-f", "lavfi", "-i", source,
                     "-af", "volumedetect", "-f", "null", "-"],
                    capture_output=True, check=True, timeout=5,
                )
                expected = float(re.search(rb"mean_volume:\s+([-\d.]+) dB", reference.stderr).group(1))
                # Replace only the RTSP input. Run the production decoder and VAD locally.
                with patch.object(audio.ffmpeg, "input", return_value=real_input(source, format="lavfi")):
                    result, _ = audio.sync_detect_audio_candidates([candidate("synthetic")])
                self.assertAlmostEqual(result["audio_volume_db"], expected, delta=0.1)
                self.assertTrue(result["vad_probe_success"])


if __name__ == "__main__":
    unittest.main()
