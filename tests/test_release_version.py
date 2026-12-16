import sys
import tempfile
import unittest
from contextlib import chdir
from itertools import pairwise
from pathlib import Path
from unittest.mock import patch

import main
from scripts.release_version import is_prerelease, plan_push, should_publish


class ReleaseVersionTests(unittest.TestCase):
    def test_canonical_stable_and_prerelease_versions(self):
        for version in ("0.0.0", "1.0.0", "12.34.567"):
            with self.subTest(version=version):
                self.assertIs(is_prerelease(version), False)
        for suffix in (".dev0", ".dev12", "a0", "a12", "b0", "b2", "rc0", "rc10"):
            with self.subTest(suffix=suffix):
                self.assertIs(is_prerelease("1.0.0" + suffix), True)

    def test_reject_noncanonical_versions(self):
        for version in (
            "", "v1.2.3", "1", "1.2", "1.2.3.4", "1x2x3", "-1.2.3",
            "01.2.3", "1.02.3", "1.2.03", "1.2.3.dev00", "1.2.3a01", "1.2.3b02", "1.2.3rc03",
            "1.2.3dev1", "1.2.3.dev", "1.2.3a", "1.2.3b", "1.2.3rc", "1.2.3RC1",
            "1.2.3-beta.1", "1.2.3b1.dev2", "1.2.3.post1", "1.2.3+local",
            " 1.2.3", "1.2.3 ", "1.2.3\n", "1.2.3rc1\r\n", "１.2.3", "1.2.3b٢",
        ):
            with self.subTest(version=version), self.assertRaises(ValueError):
                is_prerelease(version)

    def test_unchanged_version_never_republishes(self):
        for tags in ([], ["v1.0.0b2"], ["v1.0.0b2", "v1.0.0"]):
            with self.subTest(tags=tags):
                self.assertIs(should_publish("1.0.0b2", "1.0.0b2", tags), False)

    def test_numeric_order_and_prerelease_precedence(self):
        ordered = (
            "1.0.0.dev0", "1.0.0.dev9", "1.0.0.dev10", "1.0.0a0", "1.0.0a12",
            "1.0.0b0", "1.0.0b9", "1.0.0b10", "1.0.0rc0", "1.0.0rc12", "1.0.0",
            "1.0.1.dev0", "1.0.9", "1.0.10", "1.9.0", "1.10.0", "9.0.0", "10.0.0",
        )
        for previous, version in pairwise(ordered):
            with self.subTest(previous=previous, version=version):
                self.assertIs(should_publish(version, previous, ["v" + previous]), True)
                with self.assertRaises(ValueError):
                    should_publish(previous, version, [])

    def test_existing_or_newer_tag_blocks_a_version_bump(self):
        for tag in ("v1.0.0b3", "v1.0.0b10", "v1.0.0rc0", "v1.0.0", "v1.0.1.dev0"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                should_publish("1.0.0b3", "1.0.0b2", ["v0.9.0", tag, "v1.0.0b1"])

    def test_rerun_requires_a_tag_on_this_exact_commit(self):
        for tagged in ("b" * 40, "c" * 40):
            with self.subTest(tagged=tagged), patch("scripts.release_version.subprocess.check_output", side_effect=[
                '[project]\nversion = "1.0.0b2"', "v1.0.0b3\n", tagged + "\n", "b" * 40 + "\n",
            ]) as git:
                if tagged == "b" * 40:
                    self.assertTrue(plan_push("1.0.0b3", "a" * 40))
                else:
                    with self.assertRaises(ValueError):
                        plan_push("1.0.0b3", "a" * 40)
                self.assertEqual(git.call_args_list[2].args[0], ["git", "rev-parse", "refs/tags/v1.0.0b3^{commit}"])

    def test_rerun_never_bypasses_a_newer_tag_or_unchanged_version(self):
        with self.assertRaises(ValueError):
            should_publish("1.0.0b3", "1.0.0b2", ["v1.0.0b3", "v1.0.0rc1"], matching_tag=True)
        self.assertFalse(should_publish("1.0.0b3", "1.0.0b3", ["v1.0.0b3"], matching_tag=True))

    def test_docker_tag_length_limit(self):
        self.assertTrue(is_prerelease("1.2.3b" + "1" * 122))
        with self.assertRaises(ValueError):
            is_prerelease("1.2.3b" + "1" * 123)

    def test_unrelated_tags_do_not_block_a_new_release(self):
        tags = ["latest", "v1.0.0b2", "release-9.0.0", "9.0.0", "v9.0", "v9.0.0+local", "v9.0.0b01"]
        self.assertIs(should_publish("1.0.0b3", "1.0.0b2", tags), True)
        self.assertIs(should_publish("1.0.0", "1.0.0rc1", []), True)

    def test_invalid_current_or_previous_version_is_an_error(self):
        for version, previous in (("1.0.0\n", "0.9.0"), ("1.0.0", "0.09.0")):
            with self.subTest(version=version, previous=previous), self.assertRaises(ValueError):
                should_publish(version, previous, [])

    def test_missing_push_base_cannot_trigger_a_release(self):
        with patch("scripts.release_version.subprocess.check_output") as git:
            for before in ("", "0" * 40, "master", "a" * 39, "--help"):
                with self.subTest(before=before), self.assertRaises(ValueError):
                    plan_push("1.0.0", before)
        git.assert_not_called()

    def test_plan_reads_version_at_push_base_instead_of_parent(self):
        previous = "a" * 40
        with patch("scripts.release_version.subprocess.check_output", side_effect=[
            '[project]\nversion = "1.0.0b2"', "v0.1.0\nv1.0.0b2\n",
        ]) as git:
            self.assertTrue(plan_push("1.0.0b3", previous))
        self.assertEqual(git.call_args_list[0].args[0], ["git", "show", f"{previous}:pyproject.toml"])

    def test_caller_project_never_overrides_packaged_metadata(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            Path("pyproject.toml").write_text('[project]\nname = "other"\nversion = "9.9.9"')
            self.assertEqual(main.get_project_metadata()[:2], ("onvif-exporter", main.APP_VERSION))
            bundle = Path(tmp) / "bundle"
            bundle.mkdir()
            (bundle / "pyproject.toml").write_text('[project]\nname = "onvif-exporter"\nversion = "1.0.0rc1"')
            with patch.object(sys, "_MEIPASS", str(bundle), create=True):
                self.assertEqual(main.get_project_metadata()[:2], ("onvif-exporter", "1.0.0rc1"))
