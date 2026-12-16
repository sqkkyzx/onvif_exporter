"""Exercise public FastAPI routes in memory. No listener or camera is started."""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import main
from access_policy import AccessPolicy
from onvif_runtime import OnvifStats

MONITOR = ("observer", "monitor-secret")
CONTROL = ("operator", "control-secret")
AUTH = {
    "EXPORTER_AUTH_USERNAME": MONITOR[0], "EXPORTER_AUTH_PASSWORD": MONITOR[1],
    "ENABLE_CONTROL": "true", "CONTROL_AUTH_USERNAME": CONTROL[0], "CONTROL_AUTH_PASSWORD": CONTROL[1],
}
TARGET = "camera.invalid"
CAMERA = {"target": TARGET, "credential": "lobby"}
COMMAND = {**CAMERA, "mode": "preset", "preset": "7"}


class HttpAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "credentials.json"
        path.write_text(json.dumps({
            "lobby": {"user": "viewer", "password": "device-secret", "targets": [f"{TARGET}:80"]},
        }))
        self.settings = {**AUTH, "CAMERA_CREDENTIALS_FILE": str(path)}
        self.configure(**self.settings)
        self.video = {
            "profile_token": "sub", "profile_name": "Sub", "encoding": "H264",
            "width": 640, "height": 360, "fps": 10, "audio_candidates": [],
        }
        self.device = SimpleNamespace(Manufacturer="test", Model="camera", FirmwareVersion="1")
        self.probe = AsyncMock(return_value=(
            self.device, f"rtsp://{TARGET}/sub", None, "unknown", None, self.video, None,
        ))
        self.control = AsyncMock(return_value="ok")
        self.enterContext(patch.multiple(
            main, thread_pool=SimpleNamespace(run=self.probe, stats=OnvifStats()), control_pool=SimpleNamespace(run=self.control),
            ENABLE_AUDIO=True, AUDIO_WORKER_COUNT=1,
        ))
        # Inspect submissions without starting the media workers.
        self.media = main.make_media_runtime()
        self.enterContext(patch.object(main, "media", self.media))
        self.addAsyncCleanup(self.media.close)

    def configure(self, **settings):
        with patch.dict(os.environ, settings, clear=True):
            self.enterContext(patch.object(main, "policy", AccessPolicy.from_env()))

    async def request(self, path, *, method="GET", auth=None, query=None, body=None):
        headers = [(b"content-type", b"application/json")]
        if auth:
            token = base64.b64encode(":".join(auth).encode())
            headers.append((b"authorization", b"Basic " + token))
        scope = {
            "type": "http", "http_version": "1.1", "scheme": "http", "method": method,
            "path": path, "query_string": urlencode(query or {}).encode(), "headers": headers,
        }
        response = []

        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode() if body is not None else b""}

        async def send(event):
            response.append(event)

        await main.app(scope, receive, send)
        content = b"".join(event.get("body", b"") for event in response).decode()
        for secret in ("device-secret", "monitor-secret", "control-secret", "raw-secret"):
            self.assertNotIn(secret, content)
        return response[0]["status"], content

    async def test_control_disabled_by_default_and_get_never_dispatches(self):
        self.assertEqual((await self.request("/control", query=COMMAND, auth=CONTROL))[0], 405)
        self.configure()
        self.assertEqual((await self.request("/control", method="POST", body=COMMAND, auth=CONTROL))[0], 404)
        self.control.assert_not_awaited()

    async def test_monitor_and_control_basic_auth_are_not_interchangeable(self):
        for caller in (None, MONITOR, ("operator", "wrong")):
            status, _ = await self.request("/control", method="POST", auth=caller, body=COMMAND)
            self.assertEqual(status, 401)
        for path in ("/metrics", "/probe"):
            self.assertEqual((await self.request(path, auth=CONTROL, query=CAMERA))[0], 401)
        self.assertEqual((await self.request("/metrics", auth=MONITOR))[0], 200)
        self.control.assert_not_awaited()
        self.probe.assert_not_awaited()

    async def test_metrics_include_task_budgets_and_actual_cv_timeouts(self):
        self.media.video_pool.timeouts = 3
        status, body = await self.request("/metrics", auth=MONITOR)
        self.assertEqual(status, 200)
        self.assertIn(f"onvif_exporter_cv_task_timeout_seconds {main.CV_TASK_TIMEOUT_SECONDS}\n", body)
        self.assertIn(f"onvif_exporter_audio_task_timeout_seconds {main.AUDIO_TASK_TIMEOUT_SECONDS}\n", body)
        self.assertIn("onvif_exporter_cv_task_timeouts_total 3\n", body)

    async def test_named_credentials_reach_only_the_selected_camera(self):
        status, text = await self.request("/probe", auth=MONITOR, query=CAMERA)
        self.assertEqual(status, 200)
        self.assertIn("probe_success 1.0", text)
        status, text = await self.request("/control", method="POST", auth=CONTROL, body=COMMAND)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(text)["status"], "success")
        for operation in (self.probe, self.control):
            operation.assert_awaited_once()
            self.assertEqual(operation.await_args.args[1:5], (TARGET, "viewer", "device-secret", 80))
        self.assertEqual(self.control.await_args.args[5:10], ("preset", None, None, None, "7"))

    async def test_control_accepts_independent_move_groups_without_default_coordinates(self):
        for mode in ("ptz", "move"):
            for coords in ({"pan": 0, "tilt": 0.5}, {"zoom": 0}, {"pan": 0.1, "tilt": -1, "zoom": 1}):
                body = {**CAMERA, "mode": mode, **coords}
                status, _ = await self.request("/control", method="POST", auth=CONTROL, body=body)
                self.assertEqual(status, 200)
                self.assertEqual(self.control.await_args.args[6:9], tuple(coords.get(k) for k in ("pan", "tilt", "zoom")))

    async def test_control_rejects_empty_or_half_pan_tilt_before_dispatch(self):
        for mode in ("ptz", "move"):
            for coords in ({}, {"pan": 0}, {"tilt": 1}, {"pan": 0, "zoom": 0}):
                body = {**CAMERA, "mode": mode, **coords}
                status, _ = await self.request("/control", method="POST", auth=CONTROL, body=body)
                self.assertEqual(status, 400)
        self.control.assert_not_awaited()

    async def test_rejected_targets_never_reach_a_pool(self):
        for overrides in ({"target": "elsewhere.invalid"}, {"port": 8080}, {"credential": "unknown"}):
            status, _ = await self.request("/probe", auth=MONITOR, query={**CAMERA, **overrides})
            self.assertEqual(status, 403)
            status, _ = await self.request("/control", method="POST", auth=CONTROL, body={**COMMAND, **overrides})
            self.assertEqual(status, 403)
        self.configure(**self.settings, ALLOWED_TARGETS="another.invalid")
        self.assertEqual((await self.request("/probe", auth=MONITOR, query=CAMERA))[0], 403)
        self.control.assert_not_awaited()
        self.probe.assert_not_awaited()

    async def test_legacy_probe_query_and_control_json_have_separate_policies(self):
        direct = {"target": TARGET, "password": "raw-secret"}
        self.assertEqual((await self.request("/probe", auth=MONITOR, query=direct))[0], 400)
        self.probe.assert_not_awaited()
        body = {**direct, "mode": "preset", "preset": "7"}
        self.assertEqual((await self.request("/control", method="POST", auth=CONTROL, body=body))[0], 200)
        self.assertEqual(self.control.await_args.args[2:4], ("admin", "raw-secret"))
        self.configure()
        self.assertEqual((await self.request("/probe", query=direct))[0], 200)
        self.assertEqual(self.probe.await_args.args[2:4], ("admin", "raw-secret"))

    async def test_invalid_input_and_failed_commands_never_echo_credentials(self):
        for item in ({"port": True}, {"mode": "move", "pan": True, "tilt": False, "zoom": 1}):
            status, _ = await self.request("/control", method="POST", auth=CONTROL, body={**COMMAND, **item})
            self.assertEqual(status, 422)
        status, _ = await self.request("/control", method="POST", auth=CONTROL, body={**COMMAND, "mode": "raw-secret"})
        self.assertEqual(status, 422)
        status, _ = await self.request("/probe", auth=MONITOR, query={**CAMERA, "port": "raw-secret"})
        self.assertEqual(status, 422)
        self.control.assert_not_awaited()
        self.probe.assert_not_awaited()
        self.control.side_effect = RuntimeError("rtsp://viewer:device-secret@camera.invalid/live")
        self.probe.side_effect = RuntimeError("password=device-secret")
        with self.assertLogs(main.logger, level="WARNING") as captured:
            status, _ = await self.request("/control", method="POST", auth=CONTROL, body=COMMAND)
            self.assertEqual(status, 500)
            status, text = await self.request("/probe", auth=MONITOR, query=CAMERA)
            self.assertEqual(status, 200)
            self.assertIn("probe_success 0.0", text)
        self.assertNotIn("device-secret", "\n".join(captured.output))

    async def test_foreign_rtsp_endpoints_never_receive_credentials(self):
        foreign = "rtsp://other.invalid/live"
        self.video["audio_candidates"] = [{"profile_token": "main", "uri": foreign}]
        real = self.probe.return_value
        self.probe.return_value = (self.device, foreign, *real[2:])
        with self.assertLogs(main.logger, level="WARNING"):
            _, text = await self.request("/probe", auth=MONITOR, query=CAMERA)
            self.assertIn("probe_success 1.0", text)
            self.assertTrue(self.media.video_jobs.queue.empty())
            self.probe.return_value = real
            await self.request("/probe", auth=MONITOR, query=CAMERA)
        self.assertTrue(self.media.audio_jobs.queue.empty())
        self.assertEqual(self.media.video_jobs.queue.qsize(), 1)
