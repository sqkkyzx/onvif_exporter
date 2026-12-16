import asyncio
import io
import multiprocessing
import os
import shutil
import unittest
from contextlib import redirect_stdout
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import media_check


class MediaCheckTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "Requires system FFmpeg for local synthetic media")
    def test_real_fixture_decoder_recycling_audio_and_cleanup(self):
        existing = set(multiprocessing.active_children())
        with TemporaryDirectory() as root:
            with (
                patch.object(media_check, "TemporaryDirectory", partial(TemporaryDirectory, dir=root)),
                redirect_stdout(io.StringIO()) as output,
            ):
                media_check.check_media()
            self.assertEqual(list(Path(root).iterdir()), [])
        self.assertFalse(set(multiprocessing.active_children()) - existing)
        self.assertIn("ONVIF media OK", output.getvalue())
        self.assertIn("dBFS", output.getvalue())

    def test_missing_ffmpeg_fails_before_starting_workers(self):
        with (
            patch.object(media_check.subprocess, "run", side_effect=FileNotFoundError),
            patch.object(media_check, "VideoPool") as pool,
            self.assertRaisesRegex(RuntimeError, "ffmpeg"),
        ):
            media_check.check_media()
        pool.assert_not_called()

    def test_reused_worker_parent_process_or_crash_is_not_a_clean_recycle(self):
        for pids, failures in (([1, 1], 0), ([os.getpid(), 2], 0), ([1, 2], 1)):
            pool = Mock(run=AsyncMock(side_effect=pids), failures=failures, restarts=failures)
            with (
                self.subTest(pids=pids, failures=failures),
                patch.object(media_check, "VideoPool", return_value=pool),
                self.assertRaisesRegex(RuntimeError, "轮换"),
            ):
                asyncio.run(media_check._check_video("test.avi"))
            pool.close.assert_called_once()

    def test_missing_or_silent_tone_fails(self):
        for pcm in (None, bytes(8000)):
            with (
                self.subTest(missing=pcm is None),
                patch.object(media_check, "decode_pcm", return_value=pcm),
                self.assertRaises(RuntimeError),
            ):
                media_check._check_audio("test.avi")
