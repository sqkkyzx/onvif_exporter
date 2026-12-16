"""Read the project's version and decide whether a master push can publish."""

import argparse
import re
import subprocess
import tomllib
from pathlib import Path

# Only accept canonical versions that can also be used verbatim as Docker tags.
_NUMBER = r"(0|[1-9][0-9]*)"
_VERSION = re.compile(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:(\.dev|a|b|rc){_NUMBER})?")
_PHASE = {".dev": 0, "a": 1, "b": 2, "rc": 3, None: 4}


def _version_key(version: str) -> tuple[int, int, int, int, int]:
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if not match or len(version) > 128:
        raise ValueError("版本号格式不正确，请使用 X.Y.Z、X.Y.Z.devN、X.Y.ZaN、X.Y.ZbN 或 X.Y.ZrcN")
    major, minor, patch, phase, number = match.groups()
    return int(major), int(minor), int(patch), _PHASE[phase], int(number or 0)


def is_prerelease(version: str) -> bool:
    return _version_key(version)[3] != _PHASE[None]


def should_publish(version: str, previous: str, tags: list[str], *, matching_tag=False) -> bool:
    current, before = _version_key(version), _version_key(previous)
    if current == before:
        return False
    if current < before:
        raise ValueError(f"版本回退 {previous} → {version}，拒绝发布")
    for tag in tags:
        if tag == f"v{version}" and matching_tag:
            continue
        if tag.startswith("v") and len(tag) <= 129 and _VERSION.fullmatch(tag[1:]) and current <= _version_key(tag[1:]):
            raise ValueError(f"已有相同或更高版本标签 {tag}，拒绝发布 v{version}")
    return True


def plan_push(version: str, before: str) -> bool:
    _version_key(version)
    # A missing or unavailable base (including branch creation) is not a version bump.
    if not re.fullmatch(r"[0-9a-f]{40}", before) or before == "0" * 40:
        raise ValueError("无法确认推送前的提交，拒绝发布")
    old_file = subprocess.check_output(["git", "show", f"{before}:pyproject.toml"], text=True)
    previous = tomllib.loads(old_file)["project"]["version"]
    tags = subprocess.check_output(["git", "tag", "--list", "v*"], text=True).splitlines()
    matching_tag = False
    if previous != version and f"v{version}" in tags:
        tagged = subprocess.check_output(["git", "rev-parse", f"refs/tags/v{version}^{{commit}}"], text=True)
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True)
        matching_tag = tagged.strip() == head.strip()
    return should_publish(version, previous, tags, matching_tag=matching_tag)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", help="Base commit of a push to master")
    parser.add_argument("--outputs", action="store_true", help="Print GitHub Actions step outputs")
    parser.add_argument("--require-release", action="store_true", help="Fail unless publishing is allowed")
    args = parser.parse_args()

    with Path("pyproject.toml").open("rb") as file:
        version = tomllib.load(file)["project"]["version"]
    prerelease = is_prerelease(version)
    publish = args.before is not None and plan_push(version, args.before)
    if args.require_release and not publish:
        raise ValueError("未检测到升版，拒绝发布")
    if args.outputs:
        print(f"version={version}")
        print(f"prerelease={str(prerelease).lower()}")
        print(f"publish={str(publish).lower()}")
    else:
        print(version)


if __name__ == "__main__":
    main()
