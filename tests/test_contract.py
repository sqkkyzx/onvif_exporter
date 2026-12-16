"""Check the public 1.0 contract without HTTP listeners, workers or devices."""

import base64
import json
import os
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from prometheus_client.parser import text_string_to_metric_families

import main
from access_policy import AccessPolicy
from media_runtime import MediaSnapshot, Sample

ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = (ROOT / "docs/CONTRACT-1.0.md").read_text(encoding="utf-8")
CONTRACT = tomllib.loads(DOCUMENT.split("```toml\n", 1)[1].split("```", 1)[0])
TARGET = {"target": "Camera.invalid", "password": "camera-secret"}
CONTROL = {"ENABLE_CONTROL": "true", "CONTROL_AUTH_USERNAME": "operator", "CONTROL_AUTH_PASSWORD": "admin-secret"}
CAMERA_FIELDS = {"target", "port", "user", "password", "credential", "profile_token", "video_source_token"}


async def request(path, *, method="GET", query=None, body=None, operator=False):
    headers = [(b"content-type", b"application/json")]
    if operator:
        headers.append((b"authorization", b"Basic " + base64.b64encode(b"operator:admin-secret")))
    scope = {
        "type": "http", "http_version": "1.1", "scheme": "http", "method": method,
        "path": path, "query_string": urlencode(query or {}).encode(), "headers": headers,
    }
    events = []

    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode() if body is not None else b""}

    async def send(event):
        events.append(event)

    await main.app(scope, receive, send)
    content = b"".join(event.get("body", b"") for event in events).decode()
    return events[0]["status"], dict(events[0]["headers"])[b"content-type"].decode(), content


async def _startup_snapshot():
    # Do not run the ASGI lifespan. Use real empty runtime statistics, without
    # submitting work to either executor or starting the background queues.
    main.thread_pool = main.OnvifPool(main.ONVIF_MAX_CONCURRENCY, main.ONVIF_QUEUE_MAXSIZE)
    main.media = main.make_media_runtime()
    try:
        response = await request("/metrics")
        print(json.dumps({
            "response": response, "schema": main.app.openapi(),
            "query_credentials": main.policy.allow_query_credentials, "log_level": main.LOG_LEVEL,
            "access_log": main.ACCESS_LOG_ENABLED,
        }))
    finally:
        await main.media.close()
        main.thread_pool.shutdown()


def startup(**settings):
    # Configuration is read on import. Isolate both imports and caller settings.
    process = subprocess.run(
        [sys.executable, "-B", "-c", (
            "import asyncio\nfrom tests.test_contract import _startup_snapshot\n"
            "asyncio.run(_startup_snapshot())"
        )],
        cwd=ROOT, env={"PATH": os.defpath, **settings},
        check=True, capture_output=True, text=True, timeout=30,
    )
    return json.loads(process.stdout)


def read_samples(test, response):
    status, content_type, body = response
    test.assertEqual(status, 200)
    test.assertEqual(content_type.split(";")[0], "text/plain")
    test.assertIn("charset=utf-8", content_type.lower())
    test.assertRegex(content_type, r"\bversion=\d+\.\d+\.\d+")
    result = {}
    for family in text_string_to_metric_families(body):
        for sample in family.samples:
            if sample.name in CONTRACT["metrics"] or sample.name in CONTRACT["probe"]:
                test.assertNotIn(sample.name, result, f"duplicate sample {sample.name}")
            result[sample.name] = (family.type, sample.labels, sample.value)
    return result


class ExporterContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fresh = startup()
        cls.configured = startup(
            **CONTROL, CV_WORKER_COUNT="2", CV_WORKER_TASK_LIMIT="3", ONVIF_MAX_CONCURRENCY="5",
            ONVIF_TIMEOUT_SECONDS="1.25", ENABLE_AUDIO="false", ENABLE_VAD="true",
            ALLOW_QUERY_CREDENTIALS="false", CV_CACHE_MAX_ENTRIES="29",
        )

    def test_advertised_parameters_authentication_and_media_types(self):
        paths = self.fresh["schema"]["paths"]
        self.assertNotIn("/control", paths)
        for path in ("/probe", "/metrics"):
            operation = paths[path]["get"]
            self.assertIn("text/plain", operation["responses"]["200"]["content"])
            self.assertTrue(not operation.get("security") or {} in operation["security"])
        params = {p["name"]: p for p in paths["/probe"]["get"]["parameters"] if p["in"] == "query"}
        self.assertLessEqual(CAMERA_FIELDS | {"expected_pan", "expected_tilt", "expected_zoom"}, params.keys())
        self.assertEqual({k for k, v in params.items() if v["required"]}, {"target"})
        self.assertEqual(params["port"]["schema"]["default"], 80)

        schema = self.configured["schema"]
        operation = schema["paths"]["/control"]["post"]
        self.assertTrue(operation["security"])
        self.assertNotIn({}, operation["security"])
        self.assertIn("application/json", operation["responses"]["200"]["content"])
        body = operation["requestBody"]["content"]["application/json"]["schema"]
        if "$ref" in body:
            body = schema["components"]["schemas"][body["$ref"].split("/")[-1]]
        self.assertCountEqual(body["required"], ["target", "mode"])
        self.assertFalse(body["additionalProperties"])
        self.assertLessEqual(CAMERA_FIELDS | {"mode", "pan", "tilt", "zoom", "preset"}, body["properties"].keys())
        self.assertLessEqual({"move", "ptz", "preset"}, set(body["properties"]["mode"]["enum"]))

    def test_default_metrics_and_settings(self):
        self.assertTrue(self.fresh["query_credentials"])
        self.assertEqual(self.fresh["log_level"], "info")
        self.assertFalse(self.fresh["access_log"])
        samples = read_samples(self, self.fresh["response"])
        for name, default in CONTRACT["metrics"].items():
            with self.subTest(metric=name):
                expected_type = "counter" if name.endswith("_total") else "gauge"
                self.assertEqual(samples.get(name), (expected_type, {}, default))

    def test_effective_configuration_and_derived_capacities(self):
        self.assertFalse(self.configured["query_credentials"])
        samples = read_samples(self, self.configured["response"])
        for field, value in {
            "cv_worker_slots": 6, "cv_queue_capacity": 12, "onvif_queue_capacity": 20,
            "onvif_timeout_seconds": 1.25, "cv_cache_capacity": 29,
            "enable_audio": 0, "enable_vad": 0, "audio_worker_count": 0, "audio_queue_capacity": 0,
        }.items():
            self.assertEqual(samples[f"onvif_exporter_{field}"], ("gauge", {}, value))


class CameraContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with patch.dict(os.environ, {**CONTROL, "ALLOWED_TARGETS": "camera.invalid"}, clear=True):
            policy = AccessPolicy.from_env()
        device = SimpleNamespace(Manufacturer="Test", Model="Cam", FirmwareVersion="2")
        profile = {
            "profile_token": "low", "profile_name": 'Hall "A"', "video_source_token": "source",
            "width": 640, "height": 360, "fps": 10, "encoding": "H264",
        }
        self.probe = AsyncMock(return_value=(
            device, "rtsp://camera.invalid/live", {"pan": 0, "tilt": -0.5, "zoom": 1},
            "unknown", 0, profile, 0,
        ))
        self.control = AsyncMock(return_value="ok")
        self.enterContext(patch.multiple(
            main, policy=policy, thread_pool=SimpleNamespace(run=self.probe),
            control_pool=SimpleNamespace(run=self.control), ENABLE_AUDIO=True, ENABLE_VAD=True,
        ))
        snapshot = MediaSnapshot(
            Sample(True, 2),
            Sample({"is_black": False, "brightness": 120, "contrast": 30, "saturation": 35,
                    "rb_ratio": 1, "sharpness": 60}, 2),
            Sample({"audio_probe_success": True, "audio_profile_token": "mic", "audio_profile_name": "Sound",
                    "audio_volume_db": -91, "vad_probe_success": True, "vad_active": False}, 4),
            "cached", "cached",
        )
        self.collect = self.enterContext(patch.object(main, "collect_media", return_value=snapshot))

    async def test_complete_probe_schema_and_channel_selection(self):
        query = {
            **TARGET, "port": 65535, "profile_token": "low", "video_source_token": "source",
            "expected_pan": "0", "expected_tilt": "-0.5", "expected_zoom": "1",
        }
        response = await request("/probe", query=query)
        self.assertNotIn(TARGET["password"], response[2])
        self.assertEqual(
            self.probe.await_args.args[1:], ("camera.invalid", "admin", "camera-secret", 65535, "low", "source"),
        )
        samples = read_samples(self, response)
        for name, labels in CONTRACT["probe"].items():
            with self.subTest(metric=name):
                kind, actual, _ = samples[name]
                self.assertEqual(kind, "gauge")
                self.assertCountEqual(actual, labels)
        self.assertEqual(samples["onvif_video_stream_profile_info"][1], {"name": 'Hall "A"', "token": "low"})
        self.assertEqual(samples["onvif_audio_stream_profile_info"][1], {"name": "Sound", "token": "mic"})
        self.assertEqual(samples["onvif_video_source_info"][1], {"token": "source"})
        for metric, value in {
            "probe_success": 1, "onvif_ptz_expected_pan": 0, "onvif_ptz_expected_tilt": -0.5,
            "onvif_ptz_expected_zoom": 1, "onvif_ptz_pan": 0, "onvif_imaging_autofocus_enabled": 0,
            "onvif_system_time_drift_seconds": 0, "onvif_audio_mean_volume_db": -91,
            "onvif_audio_probe_success": 1, "onvif_audio_vad_active": 0,
        }.items():
            self.assertEqual(samples[metric][2], value, metric)

    async def test_valid_negative_cache_entries_have_distinct_failure_semantics(self):
        self.collect.return_value = MediaSnapshot(Sample(False, 2), Sample(), Sample({}, 1), "cached", "cached")
        samples = read_samples(self, await request("/probe", query=TARGET))
        for metric, value in {
            "video_stream_cache_valid": 1, "video_stream_exists": 0, "video_analysis_cache_valid": 0,
            "video_analysis_cache_age_seconds": -1, "audio_cache_valid": 1, "audio_probe_success": 0,
            "audio_vad_probe_success": 0,
        }.items():
            self.assertEqual(samples[f"onvif_{metric}"][2], value, metric)
        for metric in ("audio_mean_volume_db", "audio_stream_profile_info", "audio_vad_active",
                       "video_is_black_screen", "ptz_expected_pan"):
            self.assertNotIn(f"onvif_{metric}", samples)

    async def test_probe_rejection_and_device_failure_are_distinct(self):
        for query, status in (
            ({}, 422), ({"target": "camera.invalid"}, 400), ({**TARGET, "port": 0}, 422),
            ({**TARGET, "port": 65536}, 422), ({**TARGET, "expected_zoom": "NaN"}, 422),
            ({**TARGET, "target": "elsewhere.invalid"}, 403), ({**TARGET, "credential": "named"}, 400),
        ):
            await self.assert_http_error(status, "/probe", query=query)
        self.probe.assert_not_awaited()
        self.probe.side_effect = main.OnvifBusy("busy")
        await self.assert_http_error(503, "/probe", query=TARGET)
        for error in (TimeoutError(), main.ChannelSelectionError("unknown channel")):
            self.probe.side_effect = error
            with self.assertLogs(main.logger, "WARNING"):
                response = await request("/probe", query={**TARGET, "expected_pan": 0})
            self.assertEqual(read_samples(self, response), {"probe_success": ("gauge", {}, 0)})
        self.collect.assert_not_called()

    async def assert_http_error(self, expected, path, **kwargs):
        status, content_type, body = await request(path, **kwargs)
        self.assertEqual(status, expected)
        self.assertTrue(content_type.startswith("application/json"))
        self.assertIsInstance(json.loads(body)["detail"], str)
        self.assertNotIn("camera-secret", body)
        self.assertNotIn("admin-secret", body)

    async def test_control_validation_and_dispatch_boundaries(self):
        command = {**TARGET, "mode": "move", "zoom": 0, "profile_token": "low", "video_source_token": "source"}
        await self.assert_http_error(405, "/control", query=command)
        await self.assert_http_error(401, "/control", method="POST", body=command)
        for override, status in (
            ({"extra": 1}, 422), ({"zoom": False}, 422), ({"zoom": "0"}, 422), ({"port": "80"}, 422),
            ({"mode": "other"}, 422), ({"pan": 0}, 400), ({"mode": "preset", "preset": " "}, 400),
        ):
            await self.assert_http_error(status, "/control", method="POST", body={**command, **override}, operator=True)
        self.control.assert_not_awaited()
        status, content_type, body = await request("/control", method="POST", body=command, operator=True)
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("application/json"))
        result = json.loads(body)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["target"], "camera.invalid")
        self.assertIsInstance(result["message"], str)
        self.assertEqual(self.control.await_args.args[4:], (80, "move", None, None, 0, None, "low", "source"))

    async def test_control_errors_distinguish_not_submitted_from_unknown_outcome(self):
        command = {**TARGET, "mode": "preset", "preset": "2"}
        logs = self.enterContext(self.assertLogs(main.logger, "ERROR"))
        for error, status in (
            (main.ChannelSelectionError("unknown channel"), 400), (main.OnvifBusy("busy"), 503),
            (TimeoutError("camera-secret"), 504), (RuntimeError("camera-secret"), 500),
        ):
            with self.subTest(error=type(error).__name__):
                self.control.reset_mock()
                self.control.side_effect = error
                await self.assert_http_error(status, "/control", method="POST", operator=True, body=command)
                self.control.assert_awaited_once()
        self.assertNotIn("camera-secret", "\n".join(logs.output))
