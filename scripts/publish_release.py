"""Resume one tested GitHub Actions release without overwriting versioned assets."""

import hashlib
import json
import os
import subprocess
from pathlib import Path


def run(*args: str) -> bytes:
    return subprocess.check_output(args)


def api(endpoint: str, *args: str):
    data = run("gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{endpoint}", *args)
    return json.loads(data) if data else None


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return "sha256:" + hashlib.file_digest(f, "sha256").hexdigest()


def remote_digest(image: str) -> str:
    manifest = run("skopeo", "inspect", "--raw", f"docker://{image}")
    return "sha256:" + hashlib.sha256(manifest).hexdigest()


def image_exists(repo: str, version: str) -> bool:
    """A registry failure must not be mistaken for an absent version."""
    tags = json.loads(run("skopeo", "list-tags", f"docker://{repo}"))["Tags"]
    if not isinstance(tags, list):
        raise TypeError(f"{repo} 标签列表无效")
    return version in tags


def check_image(repo: str, version: str, digest: str) -> bool:
    if not image_exists(repo, version):
        return False
    if remote_digest(f"{repo}:{version}") != digest:
        raise ValueError(f"{repo}:{version} 已存在且摘要不同，停止发布")
    return True


def copy_image(source: Path, target: str, digest: str) -> None:
    run("skopeo", "copy", "--preserve-digests", f"dir:{source}", f"docker://{target}")
    if remote_digest(target) != digest:
        raise ValueError(f"{target} 推送后摘要不一致")


def find_release(tag: str):
    # The by-tag endpoint may omit drafts left by an interrupted asset upload.
    pages = api("releases?per_page=100", "--paginate", "--slurp")
    matches = [item for page in pages for item in page if item["tag_name"] == tag]
    if len(matches) > 1:
        raise ValueError(f"{tag} 有多个 Release，停止发布")
    return matches[0] if matches else None


def check_asset(release, binary: Path, digest: str):
    if release is None:
        return None
    assets = [a for a in release["assets"] if a["name"] == binary.name]
    if not assets:
        return None
    if len(assets) != 1 or assets[0]["state"] != "uploaded" or assets[0].get("digest") != digest:
        raise ValueError("同名附件不完整或摘要不同，禁止覆盖")
    return assets[0]


def empty_upload(release, binary):
    # An interrupted upload can leave a zero-byte GitHub "starter" in a draft.
    if release and release["draft"]:
        assets = [a for a in release["assets"] if a["name"] == binary.name]
        if len(assets) == 1 and assets[0]["state"] == "starter" and assets[0]["size"] == 0:
            return assets[0]["id"]
    return None


def publish(directory: Path, version: str, commit: str, prerelease: bool, repos: list[str]):
    tag = f"v{version}"
    binary = directory / f"onvif-exporter-linux-x86_64-{tag}.tar.gz"
    image = directory / "image"
    binary_digest = sha256(binary)
    image_digest = sha256(image / "manifest.json")
    marker = f"<!-- onvif-exporter {commit} {binary_digest} {image_digest} -->"
    labels = json.loads(run("skopeo", "inspect", "--config", f"dir:{image}"))["config"]["Labels"]
    if (labels.get("org.opencontainers.image.revision") != commit
            or labels.get("org.opencontainers.image.version") != version):
        raise ValueError("镜像提交或版本与发布目标不符")

    # Check both destinations and the existing Release before the first write.
    existing_tag = bool(run("git", "tag", "--list", tag).strip())
    if existing_tag and run("git", "rev-parse", f"refs/tags/{tag}^{{commit}}").decode().strip() != commit:
        raise ValueError("已有标签指向不同提交")
    release = find_release(tag)
    # GitHub may ignore target_commitish for an existing tag. Verify both the
    # peeled tag above and our own immutable inputs recorded at draft creation.
    if release and (release["prerelease"] != prerelease or marker not in (release["body"] or "")):
        raise ValueError("Release 的提交、制品或预发布属性不一致")
    placeholder = empty_upload(release, binary)
    uploaded = check_asset(release, binary, binary_digest) if placeholder is None else None
    pushed = {repo: check_image(repo, version, image_digest) for repo in repos}
    if not existing_tag:
        if release or any(pushed.values()):
            raise ValueError("缺少版本标签但已有同版本制品，停止发布")
        api("git/refs", "--method", "POST", "-f", f"ref=refs/tags/{tag}", "-f", f"sha={commit}")

    for repo in repos:
        if not pushed[repo]:
            copy_image(image, f"{repo}:{version}", image_digest)

    if release is None:
        notes_path = Path(__file__).resolve().parents[1] / "docs" / "releases" / f"{tag}.md"
        notes = notes_path.read_text(encoding="utf-8").strip() + "\n\n" if notes_path.is_file() else ""
        release = api(
            "releases", "--method", "POST", "-f", f"tag_name={tag}", "-f", f"name={tag}",
            "-f", f"target_commitish={commit}", "-F", "draft=true", "-F", f"prerelease={str(prerelease).lower()}",
            "-f", f"body={marker}\n\n{notes}Linux x86_64: {binary_digest}\n\nImage: {image_digest}\n\n"
                  + "\n\n".join(f"`{repo}:{version}`" for repo in repos),
        )
    endpoint = f"releases/{release['id']}"
    if not uploaded:
        if placeholder is not None:
            api(f"releases/assets/{placeholder}", "--method", "DELETE")
        run("gh", "release", "upload", tag, str(binary))
        if not check_asset(api(endpoint), binary, binary_digest):
            raise ValueError("附件上传后未找到同名文件")
    if release["draft"]:
        published = api(endpoint, "--method", "PATCH", "-F", "draft=false")
        if published["draft"] or published["tag_name"] != tag:
            raise ValueError("未能确认 Release 已发布")

    # Re-check the published version before moving either floating tag.
    if not prerelease:
        for repo in repos:
            if remote_digest(f"{repo}:{version}") != image_digest:
                raise ValueError("版本镜像已发生变化")
        for repo in repos:
            if image_exists(repo, "latest") and remote_digest(f"{repo}:latest") == image_digest:
                continue
            copy_image(image, f"{repo}:latest", image_digest)


def main():
    env = os.environ
    if env["GITHUB_EVENT_NAME"] != "push" or env["GITHUB_REF"] != "refs/heads/master":
        raise ValueError("只允许 master 推送发布")
    if env["PRERELEASE"] not in ("true", "false"):
        raise ValueError("预发布属性无效")
    if run("git", "rev-parse", "HEAD").decode().strip() != env["GITHUB_SHA"]:
        raise ValueError("工作区提交与触发提交不一致")
    name = env["GITHUB_REPOSITORY"].lower()
    publish(Path("publication"), env["VERSION"], env["GITHUB_SHA"], env["PRERELEASE"] == "true",
            [f"ghcr.io/{name}", f"docker.io/{name}"])


if __name__ == "__main__":
    main()
