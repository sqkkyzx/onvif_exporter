import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.security import HTTPBasicCredentials
from uvicorn.logging import AccessFormatter

from access_policy import AccessPolicy, RedactingFilter, redact


def policy(**settings):
    with patch.dict(os.environ, settings, clear=True):
        return AccessPolicy.from_env()


class AccessPolicyTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "cameras.json"
        self.entry = {"user": "device-user", "password": "device-secret",
                      "targets": ["Lobby.example:8000", "192.0.2.5", "[2001:db8::5]:80"]}
        self.path.write_text(json.dumps({"lobby": self.entry}))
        self.file = {"CAMERA_CREDENTIALS_FILE": str(self.path)}

    def test_default_probe_compatibility_and_disabled_control(self):
        config = policy()
        self.assertTrue(config.verify_auth(None))
        self.assertFalse(config.control_enabled)
        with self.assertRaises(HTTPException) as error:
            config.verify_control_auth(None)
        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(config.resolve("camera", 80, password="pass"), ("admin", "pass"))
        with self.assertRaises(HTTPException):
            config.resolve("camera", 80)
        with self.assertRaises(HTTPException):
            policy(ALLOW_QUERY_CREDENTIALS="off").resolve("camera", 80, password="pass")

    def test_invalid_security_settings_are_startup_errors(self):
        for settings in (
            {"EXPORTER_AUTH_USERNAME": "monitor"},
            {"EXPORTER_AUTH_PASSWORD": "hidden"},
            {"EXPORTER_AUTH_USERNAME": "monitor", "EXPORTER_AUTH_PASSWORD": " "},
            {"EXPORTER_AUTH_USERNAME": "invalid:name", "EXPORTER_AUTH_PASSWORD": "hidden"},
            {"ENABLE_CONTROL": "true"},
            {"ENABLE_CONTROL": "1", "CONTROL_AUTH_USERNAME": "control"},
            {"ENABLE_CONTROL": "true", "EXPORTER_AUTH_USERNAME": "monitor", "EXPORTER_AUTH_PASSWORD": "hidden",
             "CONTROL_AUTH_USERNAME": "control", "CONTROL_AUTH_PASSWORD": "hidden"},
            {"ENABLE_CONTROL": "typo"}, {"ALLOW_QUERY_CREDENTIALS": "typo"},
            {"CAMERA_CREDENTIALS_FILE": ""}, {"ALLOWED_TARGETS": ""},
            {"ALLOWED_TARGETS": "camera,"}, {"ALLOWED_TARGETS": "192.0.2.4/24"},
            {"ALLOWED_TARGETS": "fe80::%en0/64"},
        ):
            with self.subTest(keys=settings.keys()), self.assertRaises(ValueError) as error:
                policy(**settings)
            self.assertNotIn("hidden", str(error.exception))

    def test_monitor_and_control_have_separate_auth(self):
        config = policy(EXPORTER_AUTH_USERNAME="monitor", EXPORTER_AUTH_PASSWORD="read",
                        CONTROL_AUTH_USERNAME="operator", CONTROL_AUTH_PASSWORD="move", ENABLE_CONTROL="yes")
        monitor = HTTPBasicCredentials(username="monitor", password="read")
        operator = HTTPBasicCredentials(username="operator", password="move")
        self.assertTrue(config.verify_auth(monitor))
        self.assertTrue(config.verify_control_auth(operator))
        for verify, caller in ((config.verify_control_auth, monitor), (config.verify_auth, operator),
                               (config.verify_control_auth, None), (config.verify_auth, None)):
            with self.assertRaises(HTTPException) as error:
                verify(caller)
            self.assertEqual(error.exception.status_code, 401)
            self.assertEqual(error.exception.headers["WWW-Authenticate"], "Basic")

    def test_named_credential_scopes_and_query_mode(self):
        config = policy(**self.file)
        self.assertFalse(config.allow_query_credentials)
        for target, port in (("lobby.EXAMPLE", 8000), ("192.0.2.5", 2020), ("2001:db8::5", 80)):
            self.assertEqual(config.resolve(target, port, credential="lobby"), ("device-user", "device-secret"))
        for target, port, alias in (("lobby.example", 80, "lobby"), ("elsewhere", 8000, "lobby"),
                                    ("192.0.2.5", 80, "unknown")):
            with self.assertRaises(HTTPException) as error:
                config.resolve(target, port, credential=alias)
            self.assertEqual(error.exception.status_code, 403)
        with self.assertRaises(HTTPException):
            config.resolve("192.0.2.5", 80, "raw", "pass")
        self.assertEqual(config.resolve("192.0.2.5", 80, "raw", "pass", from_query=False), ("raw", "pass"))
        mixed = policy(**self.file, ALLOW_QUERY_CREDENTIALS="true")
        self.assertEqual(mixed.resolve("camera", 80, "raw", "pass"), ("raw", "pass"))
        with self.assertRaises(HTTPException):
            mixed.resolve("192.0.2.5", 80, "raw", "pass", "lobby")
        self.assertNotIn("device-secret", repr(config))

    def test_invalid_files_never_enable_fallback_or_echo_values(self):
        invalid = [None, {}, [], {"k": {}}, {"k": {**self.entry, "password": ""}}]
        for targets in (None, "host", [], ["*"], ["192.0.2.0/24"], ["host:0"], ["http://host"], [5]):
            invalid.append({"k": {**self.entry, "targets": targets}})
        duplicate = '{"k":' + json.dumps(self.entry) + ',"k":' + json.dumps(self.entry) + '}'
        for content in [json.dumps(entry) for entry in invalid] + [duplicate, '{"password":"device-secret"']:
            self.path.write_text(content)
            with self.assertRaises(ValueError) as error:
                policy(**self.file)
            self.assertNotIn("device-secret", str(error.exception))

    def test_literal_networks_do_not_authorize_unlisted_names_or_override_credential_scope(self):
        config = policy(**self.file, ALLOWED_TARGETS="camera, 192.0.2.0/24, 2001:db8::/64")
        for target in ("CAMERA", "192.0.2.2", "[2001:db8::8]"):
            config.validate_target(target, 80)
        for target in ("camera.example", "example", "192.0.3.2", "2001:db8:1::1"):
            with self.assertRaises(HTTPException):
                config.validate_target(target, 80)
        for target in ("lobby.example", "192.0.2.2"):
            with self.assertRaises(HTTPException):
                config.resolve(target, 8000, credential="lobby")

    def test_invalid_host_and_port(self):
        config = policy()
        for target in ("", " camera", "camera\n", "user@camera", "camera:80", "camera/path", "camera?x",
                       "https://camera", "192.0.2.999", "127.1", "0127.0.0.1", "0x7f000001",
                       "[camera]", "fe80::1%en0", "a..b", "x" * 64):
            with self.subTest(target=target), self.assertRaises(HTTPException):
                config.validate_target(target, 80)
        for port in (-1, 0, 65536, True, "80"):
            with self.assertRaises(HTTPException):
                config.validate_target("camera", port)

    def test_streams_require_same_host_and_strip_returned_userinfo(self):
        check = policy(ALLOWED_TARGETS="camera,other").validate_stream_uri
        self.assertEqual(check("camera", "rtsp://u:p@CAMERA:8554/sub?channel=2"), "rtsp://camera:8554/sub?channel=2")
        self.assertEqual(check("2001:db8::1", "rtsps://[2001:db8::1]/stream"), "rtsps://[2001:db8::1]/stream")
        for uri in ("rtsp://other/sub", "rtsp://camera@other/sub", "https://camera/sub", "rtsp://camera:65536",
                    "rtsp://camera:0", "rtsp://camera:bad", "rtsp://camera\n/sub", "rtsp://device-secret@[bad"):
            with self.assertRaises(HTTPException) as error:
                check("camera", uri)
            self.assertNotIn("device-secret", str(error.exception))


class RedactionTests(unittest.TestCase):
    def test_uvicorn_access_format_keeps_status_and_drops_entire_query(self):
        record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                   ("client", "GET", "/probe?pass%77ord=hidden&user=monitor", "1.1", 200), None)
        self.assertTrue(RedactingFilter().filter(record))
        text = AccessFormatter("%(request_line)s %(status_code)s", use_colors=False).format(record)
        self.assertEqual(text, "GET /probe HTTP/1.1 200 OK")

    def test_urls_and_credentials_are_removed_from_messages_and_tracebacks(self):
        message = "rtsp://viewer:hidden@camera/stream?token=signed"
        try:
            raise ValueError(message)
        except ValueError:
            record = logging.LogRecord("uvicorn.error", logging.ERROR, "", 0,
                                       "failed %s user=viewer password=hidden", (message,), sys.exc_info())
        RedactingFilter().filter(record)
        text = logging.Formatter().format(record)
        self.assertIn("failed", text)
        for secret in ("viewer", "hidden", "signed"):
            self.assertNotIn(secret, text)
        self.assertNotIn("private", redact("private/word private%2Fword", "private/word"))
        self.assertNotIn("hidden", redact("Authorization: Basic hidden"))
