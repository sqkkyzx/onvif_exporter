"""Offline registry / GitHub state machine. No credentials or network required."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import publish_release as publisher


class PublishTests(unittest.TestCase):
    commit = "a" * 40
    version = "1.0.0"
    repos = ("ghcr.io/test/exporter", "docker.io/test/exporter")

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.folder / "image").mkdir()
        self.manifest = b'{"schemaVersion":2}'
        (self.folder / "image" / "manifest.json").write_bytes(self.manifest)
        self.binary = self.folder / f"onvif-exporter-linux-x86_64-v{self.version}.tar.gz"
        self.binary.write_bytes(b"tested build")
        self.tagged = None
        self.release = None
        self.images = {}
        self.writes = []
        self.interrupt = None
        self.unreachable = None
        self.revision = self.commit
        self.enterContext(patch.dict(os.environ, GITHUB_REPOSITORY="test/exporter"))
        self.enterContext(patch.object(publisher, "run", side_effect=self.command))

    def publish(self, prerelease=False):
        publisher.publish(self.folder, self.version, self.commit, prerelease, self.repos)

    def record(self, operation):
        self.writes.append(operation)
        if self.interrupt == operation:
            self.interrupt = None
            raise ConnectionError(operation)  # Remote write succeeded but the runner never saw the response.

    def command(self, *args):
        if args[:3] == ("git", "tag", "--list"):
            return args[3].encode() if self.tagged else b""
        if args[:2] == ("git", "rev-parse"):
            return self.tagged.encode()
        if args[:3] == ("skopeo", "inspect", "--config"):
            labels = {"org.opencontainers.image.revision": self.revision, "org.opencontainers.image.version": self.version}
            return json.dumps({"config": {"Labels": labels}}).encode()
        dest = args[-1].removeprefix("docker://")
        if args[:2] == ("skopeo", "list-tags"):
            if self.unreachable == dest:
                raise subprocess.CalledProcessError(1, "skopeo")
            tags = [k.split(":")[-1] for k in self.images if k.startswith(dest + ":")]
            return json.dumps({"Tags": tags}).encode()
        if args[:3] == ("skopeo", "inspect", "--raw"):
            return self.images[dest]
        if args[:3] == ("skopeo", "copy", "--preserve-digests"):
            self.images[dest] = self.manifest
            self.record(dest)
            return b""
        if args[:3] == ("gh", "release", "upload"):
            self.assertEqual(args[3:], ("v" + self.version, str(self.binary)))
            self.assertFalse(self.release["assets"])
            self.release["assets"].append({
                "id": 10, "name": self.binary.name, "digest": publisher.sha256(self.binary), "state": "uploaded",
            })
            self.record("upload")
            return b""
        self.assertEqual(args[:2], ("gh", "api"))
        endpoint = args[2].removeprefix("repos/test/exporter/")
        fields = dict(arg.split("=", 1) for arg in args[3:] if "=" in arg)
        if endpoint == "releases?per_page=100":
            self.assertEqual(args[3:], ("--paginate", "--slurp"))
            return json.dumps([[], [self.release] if self.release else []]).encode()
        if endpoint == "git/refs":
            self.assertIsNone(self.tagged)
            self.tagged = fields["sha"]
            self.record("tag")
            return b"{}"
        if endpoint == "releases":
            self.assertIsNone(self.release)
            self.release = {
                **fields, "id": 7, "draft": fields["draft"] == "true", "prerelease": fields["prerelease"] == "true",
                "target_commitish": "master", "assets": [],
            }
            self.record("draft")
        elif endpoint == "releases/assets/10":
            self.assertEqual(args[3:], ("--method", "DELETE"))
            self.release["assets"].clear()
            self.record("discard-placeholder")
            return b""
        elif endpoint == "releases/7":
            if "PATCH" in args:
                self.assertEqual(fields, {"draft": "false"})
                self.release["draft"] = False
                self.record("publish")
        else:
            self.fail(args)
        return json.dumps(self.release).encode()

    def test_resume_every_stage_without_repeating_a_successful_write(self):
        steps = ["tag", *(repo + ":" + self.version for repo in self.repos), "draft", "upload", "publish",
                 *(repo + ":latest" for repo in self.repos)]
        for step in steps:
            with self.subTest(interrupt=step):
                self.interrupt = step
                with self.assertRaisesRegex(ConnectionError, step):
                    self.publish()
        self.publish()
        self.publish()
        self.assertEqual(self.writes, steps)
        self.assertFalse(self.release["draft"])

    def test_prerelease_never_changes_latest(self):
        self.version = "1.0.0b3"
        self.binary = self.binary.rename(self.folder / "onvif-exporter-linux-x86_64-v1.0.0b3.tar.gz")
        self.publish(prerelease=True)
        self.assertTrue(self.release["prerelease"])
        self.assertFalse(any(name.endswith(":latest") for name in self.images))

    def test_recover_only_a_zero_byte_starter_on_the_same_draft(self):
        self.interrupt = "draft"
        with self.assertRaises(ConnectionError):
            self.publish()
        placeholder = {"state": "starter", "name": self.binary.name, "size": 3, "id": 10}
        self.release["assets"].append(placeholder)
        self.writes.clear()
        with self.assertRaises(ValueError):
            self.publish()
        placeholder["size"] = 0
        self.release["draft"] = False
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.writes, [])
        self.release["draft"] = True
        self.publish()
        self.assertEqual(self.writes[:3], ["discard-placeholder", "upload", "publish"])

    def test_preflight_blocks_conflicts_before_any_writes(self):
        self.publish()
        self.writes.clear()
        del self.images[self.repos[0] + ":" + self.version]
        asset = self.release["assets"][0]
        for obj, replace in (
            (self.__dict__, {"tagged": "c" * 40}),
            (self.__dict__, {"revision": "d" * 40}),
            (self.__dict__, {"tagged": None}),
            (self.release, {"body": "unrelated draft"}),
            (self.release, {"prerelease": True}),
            (asset, {"digest": None}),
            (asset, {"digest": "sha256:changed"}),
            (self.images, {self.repos[1] + ":" + self.version: b"another image"}),
        ):
            with self.subTest(replace=replace), patch.dict(obj, replace), self.assertRaises(ValueError):
                self.publish()
            self.assertEqual(self.writes, [])

    def test_registry_error_is_not_a_missing_image(self):
        self.unreachable = self.repos[-1]
        with self.assertRaises(subprocess.CalledProcessError):
            self.publish()
        self.assertEqual(self.writes, [])
