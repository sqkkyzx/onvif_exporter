"""Rehearse b2 -> checkout -> b2 against in-memory ASGI apps, without a camera."""

import asyncio
import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from prometheus_client.parser import text_string_to_metric_families

ROOT = Path(__file__).resolve().parents[1]
B2 = "57efd35b24e339a6c88d5c5773c8ffb516c21ea7"
MONITOR = {"EXPORTER_AUTH_USERNAME": "observer", "EXPORTER_AUTH_PASSWORD": "demo-monitor"}
DEVICE = {"user": "viewer", "password": "demo-camera"}
PARAMS = {"target": "camera.invalid", "port": 2000, "expected_pan": 0}
LEGACY = {**PARAMS, **DEVICE}
NAMED = {**PARAMS, "credential": "lobby"}


def extract_baseline(directory):
    # Pin the original source before importing it. Never fetch a missing tag or blob.
    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(ROOT), *args],
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        )

    if git("rev-parse", "refs/tags/v1.0.0b2^{commit}").decode().strip() != B2:
        raise RuntimeError("Local v1.0.0b2 does not match the expected release commit")
    for name in ("main.py", "pyproject.toml"):
        (directory / name).write_bytes(git("cat-file", "blob", f"{B2}:{name}"))


def load_app(directory, settings):
    # b2 reads the version from the working directory. Import afresh on rollback.
    spec = importlib.util.spec_from_file_location("migration_app", directory / "main.py")
    module = importlib.util.module_from_spec(spec)
    with chdir(directory), patch.dict(os.environ, settings, clear=True):
        spec.loader.exec_module(module)
    device = SimpleNamespace(Manufacturer="demo", Model="camera", FirmwareVersion="1")
    video = {
        "profile_token": "sub", "profile_name": "Sub", "encoding": "H264",
        "width": 640, "height": 360, "fps": 10, "audio_candidates": [],
    }
    module.sync_onvif_probe = Mock(return_value=(
        device, "rtsp://camera.invalid/sub", None, "unknown", 0, video, -1,
    ))
    module.sync_onvif_control = Mock(side_effect=AssertionError("Control must never run"))
    return module


class Migration(unittest.TestCase):
    async def request(self, module, path, status, params=None, *, method="GET", auth=True):
        headers = []
        if auth:
            pair = f"{MONITOR['EXPORTER_AUTH_USERNAME']}:{MONITOR['EXPORTER_AUTH_PASSWORD']}"
            token = base64.b64encode(pair.encode())
            headers.append((b"authorization", b"Basic " + token))
        scope = {
            "type": "http", "http_version": "1.1", "scheme": "http", "method": method,
            "path": path, "query_string": urlencode(params or {}).encode(), "headers": headers,
        }
        events = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(event):
            events.append(event)

        await module.app(scope, receive, send)
        self.assertEqual(events[0]["status"], status, path)
        body = b"".join(e.get("body", b"") for e in events).decode()
        self.assertNotIn(DEVICE["password"], body)
        if status == 200:
            return {s.name: s.value for group in text_string_to_metric_families(body) for s in group.samples}

    async def baseline(self, directory):
        app = load_app(directory, MONITOR)
        self.assertEqual(app.APP_VERSION, "1.0.0b2")
        app.BETA_DIAGNOSTICS_ENABLED = False
        app.cv_queue = asyncio.Queue()
        # Inspect the old route without sending it a request.
        self.assertTrue(any(r.path == "/control" and "GET" in r.methods for r in app.app.routes))
        await self.request(app, "/probe", 422, NAMED)
        data = await self.request(app, "/probe", 200, LEGACY)
        self.assertEqual(data["probe_success"], 1)
        self.assertEqual(data["onvif_video_stream_exists"], 0)
        self.assertEqual(data["onvif_audio_mean_volume_db"], -99)
        self.assertEqual(data["onvif_ptz_expected_tilt"], 0)
        app.sync_onvif_probe.assert_called_once()
        app.sync_onvif_control.assert_not_called()

    async def candidate(self, settings, *, transition):
        app = load_app(ROOT, settings)
        version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
        self.assertEqual(app.APP_VERSION, version)
        app.thread_pool = app.OnvifPool(1, 0)
        app.media = app.make_media_runtime()  # No lifespan or media workers.
        try:
            await self.request(app, "/metrics", 401, auth=False)
            metrics = await self.request(app, "/metrics", 200)
            self.assertEqual(metrics["onvif_exporter_enable_audio"], 1)
            await self.request(app, "/control", 405)
            await self.request(app, "/control", 404, method="POST")
            await self.request(app, "/probe", 403, {**NAMED, "port": 80})
            await self.request(app, "/probe", 400, {**NAMED, **DEVICE})
            await self.request(app, "/probe", 200 if transition else 400, LEGACY)
            data = await self.request(app, "/probe", 200, NAMED)
            self.assertEqual(data["probe_success"], 1)
            self.assertEqual(data["onvif_ptz_expected_pan"], 0)
            self.assertEqual(data["onvif_audio_cache_valid"], 0)
            self.assertEqual(data["onvif_video_stream_cache_valid"], 0)
            for name in ("onvif_video_stream_exists", "onvif_audio_mean_volume_db", "onvif_ptz_expected_tilt"):
                self.assertNotIn(name, data)
            self.assertEqual(app.sync_onvif_probe.call_count, 2 if transition else 1)
            for call in app.sync_onvif_probe.call_args_list:
                self.assertEqual(call.args[:4], ("camera.invalid", "viewer", "demo-camera", 2000))
            app.sync_onvif_control.assert_not_called()
        finally:
            await app.media.close()
            app.thread_pool.shutdown()

    def test_upgrade_and_rollback(self):
        self.enterContext(patch.object(sys, "path", [str(ROOT), *sys.path]))
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        extract_baseline(directory)
        path = directory / "cameras.json"
        path.write_text(json.dumps({"lobby": {**DEVICE, "targets": ["camera.invalid:2000"]}}))
        settings = {**MONITOR, "CAMERA_CREDENTIALS_FILE": str(path), "ALLOWED_TARGETS": "camera.invalid"}
        dns = self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("DNS disabled")))
        connect = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("Network disabled")))
        asyncio.run(self.baseline(directory))
        asyncio.run(self.candidate({**settings, "ALLOW_QUERY_CREDENTIALS": "true"}, transition=True))
        asyncio.run(self.candidate(settings, transition=False))
        asyncio.run(self.baseline(directory))
        dns.assert_not_called()
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
