"""Check the CLI logging options and in-memory probe diagnostics without a listener."""

import copy
import logging
import os
import runpy
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import uvicorn

import main
from access_policy import AccessPolicy


class LoggingConfigTests(unittest.TestCase):
    def cli_options(self, **env):
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(sys, "argv", ["main.py"]),
            patch("multiprocessing.freeze_support"),
            patch.object(uvicorn.config, "LOGGING_CONFIG", copy.deepcopy(uvicorn.config.LOGGING_CONFIG)),
            patch.object(uvicorn, "run") as run,
        ):
            runpy.run_path(main.__file__, run_name="__main__")
        run.assert_called_once()
        return run.call_args.kwargs

    def test_default_info_without_access_log(self):
        options = self.cli_options()
        self.assertEqual(options["log_level"], "info")
        self.assertFalse(options["access_log"])

    def test_allowed_levels_and_access_log_are_independent(self):
        for level in ("debug", "info", "warning", "error", "critical"):
            with self.subTest(level=level):
                options = self.cli_options(EXPORTER_LOG_LEVEL=f" {level.upper()} ", EXPORTER_ACCESS_LOG="true")
                self.assertEqual(options["log_level"], level)
                self.assertTrue(options["access_log"])
        self.assertFalse(self.cli_options(EXPORTER_LOG_LEVEL="debug")["access_log"])

    def test_invalid_level_never_echoes_the_value(self):
        for invalid in ("", "trace", "private-value"):
            with self.subTest(level=invalid), self.assertRaisesRegex(ValueError, "EXPORTER_LOG_LEVEL") as error:
                self.cli_options(EXPORTER_LOG_LEVEL=invalid)
            if invalid:
                self.assertNotIn(invalid, str(error.exception))


class ProbeLoggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_per_probe_diagnostics_are_debug_only_and_exclude_credentials(self):
        with patch.dict(os.environ, clear=True):
            policy = AccessPolicy.from_env()
        pool = SimpleNamespace(run=AsyncMock(return_value=object()))
        snapshot = SimpleNamespace(video_state="queued", audio_state="cached")
        with (
            patch.multiple(main, policy=policy, thread_pool=pool),
            patch.object(main, "collect_media", return_value=snapshot),
            patch.object(main, "render_probe", return_value=b"probe_success 1\n"),
        ):
            with self.assertNoLogs(main.logger, logging.INFO):
                await main.probe("camera.invalid", "viewer", "private-value")
            with self.assertLogs(main.logger, logging.DEBUG) as records:
                await main.probe("camera.invalid", "viewer", "private-value")

        text = "\n".join(records.output)
        self.assertIn("probe target=camera.invalid", text)
        self.assertIn("video=queued audio=cached", text)
        for hidden in ("viewer", "private-value", "BETA-DIAG", "\x1b["):
            self.assertNotIn(hidden, text)
