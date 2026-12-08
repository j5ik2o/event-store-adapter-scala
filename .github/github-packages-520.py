#!/usr/bin/env python3
"""Workflow CLI for verifying, preflighting, and publishing v5.2.0 to GitHub Packages."""

import argparse
import http.client as http_client
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _load_payload():
    name = "github_packages_520_payload"
    if name in sys.modules:
        return sys.modules[name]
    module_path = Path(__file__).resolve().parent / "github-packages-520-payload.py"
    spec = importlib.util.spec_from_file_location(name, module_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


payload = _load_payload()
Stop = payload.Stop
emit = payload.emit
LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')
HTTP_STATUS_HINT_RE = re.compile(r"\b(401|403|404|409|422|5\d\d)\b")
MAX_PAGES = 1000


def require_target_repository():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if repo != payload.EXPECTED_REPO:
        raise Stop(
            f"unexpected repository {repo!r}; expected {payload.EXPECTED_REPO!r}"
        )


def require_token(*env_names):
    for name in env_names:
        value = os.environ.get(name, "")
        if value:
            return value
    raise Stop(f"missing required authentication token in {', '.join(env_names)}")


def http_get(url, token, timeout=60):
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "event-store-adapter-scala-gh-packages-520",
    }
    request = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        try:
            body = error.read()
        except OSError:
            body = b""
        finally:
            error.close()
        return error.code, dict(error.headers.items()), body
    except (
        urllib.error.URLError,
        http_client.HTTPException,
        OSError,
        TimeoutError,
    ) as error:
        raise Stop(f"HTTP request failed for {url}: {error}") from error


def parse_json_body(body, context):
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise Stop(f"invalid JSON response for {context}: {error}") from error


def next_link_url(headers, base_url):
    link_header = ""
    for key, value in headers.items():
        if key.lower() == "link":
            link_header = value
            break
    match = LINK_NEXT_RE.search(link_header)
    if not match:
        return None
    candidate = match.group(1)
    base_parts = urllib.parse.urlsplit(base_url)
    next_parts = urllib.parse.urlsplit(candidate)
    if (next_parts.scheme, next_parts.netloc) != (base_parts.scheme, base_parts.netloc):
        raise Stop(f"refusing cross-origin pagination Link header: {candidate}")
    return candidate


def fetch_paginated_list(initial_url, token, context):
    items = []
    seen_urls = set()
    url = initial_url
    pages = 0
    while url:
        if url in seen_urls:
            raise Stop(f"pagination loop detected for {context}: {url}")
        pages += 1
        if pages > MAX_PAGES:
            raise Stop(f"pagination exceeded {MAX_PAGES} pages for {context}")
        seen_urls.add(url)
        status, headers, body = http_get(url, token)
        if status != 200:
            raise Stop(f"unexpected HTTP {status} for {context} (page {pages})")
        data = parse_json_body(body, f"{context} page {pages}")
        if not isinstance(data, list):
            raise Stop(f"expected JSON array for {context} page {pages}")
        items.extend(data)
        url = next_link_url(headers, initial_url)
    return items


def verify_ref(args):
    require_target_repository()
    token = require_token("GH_TOKEN", "GITHUB_TOKEN")
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    ref_url = (
        f"{api_url}/repos/{payload.EXPECTED_REPO}/git/ref/tags/{payload.EXPECTED_TAG}"
    )
    status, _, body = http_get(ref_url, token)
    if status != 200:
        raise Stop(f"failed to query {ref_url}: HTTP {status}")
    data = parse_json_body(body, "git ref v5.2.0")
    obj = data.get("object") if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or data.get("ref") != f"refs/tags/{payload.EXPECTED_TAG}"
        or not isinstance(obj, dict)
        or obj.get("type") != "commit"
        or obj.get("sha") != payload.EXPECTED_COMMIT
    ):
        raise Stop(
            f"remote tag {payload.EXPECTED_TAG} does not match pinned commit {payload.EXPECTED_COMMIT}: {data}"
        )
    for git_args, expected in (
        (["cat-file", "-t", f"refs/tags/{payload.EXPECTED_TAG}"], "commit"),
        (["rev-parse", f"refs/tags/{payload.EXPECTED_TAG}"], payload.EXPECTED_COMMIT),
        (
            ["rev-parse", f"refs/tags/{payload.EXPECTED_TAG}^{{commit}}"],
            payload.EXPECTED_COMMIT,
        ),
    ):
        result = subprocess.run(
            ["git", "-C", args.repo_dir, *git_args],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0 or result.stdout.strip() != expected:
            raise Stop(
                f"local git check {' '.join(git_args)} failed: rc={result.returncode} out={result.stdout.strip()!r}"
            )
    emit(
        f"verified {payload.EXPECTED_REPO} {payload.EXPECTED_TAG} -> commit {payload.EXPECTED_COMMIT}"
    )
    return 0


def verify_and_pack(args):
    manifest_map = payload.load_scala_manifest(args.manifest)
    payload.verify_repo_files(args.repo_dir, manifest_map)
    archive_sha256 = payload.pack_archive(args.repo_dir, manifest_map, args.output_dir)
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with Path(github_output).open("a", encoding="utf-8") as handle:
            handle.write(f"archive_sha256={archive_sha256}\n")
    emit(
        f"verified {len(manifest_map)} files and packed {payload.ARCHIVE_NAME} ({archive_sha256})"
    )
    return 0


def query_package_version_state(api_url, token, artifact, listed_packages):
    package_name = f"{payload.GROUP_ID}.{artifact}"
    encoded = urllib.parse.quote(package_name, safe="")
    versions_url = f"{api_url}/users/{payload.EXPECTED_OWNER}/packages/maven/{encoded}/versions?per_page=100"
    status, headers, body = http_get(versions_url, token)
    if status in (401, 403):
        raise Stop(f"preflight unauthorized ({status}) querying {package_name}")
    if status == 404:
        if package_name in listed_packages:
            raise Stop(
                f"preflight inconsistency: {package_name} is listed but /versions returned 404"
            )
        error_payload = parse_json_body(body, f"404 response for {package_name}")
        if not isinstance(error_payload, dict) or not isinstance(
            error_payload.get("message"), str
        ):
            raise Stop(f"preflight unexpected 404 body for {package_name}")
        return "confirmed-absent"
    if status != 200:
        raise Stop(f"preflight unexpected HTTP {status} for {package_name}")
    first_page = parse_json_body(body, f"{package_name} versions page 1")
    if not isinstance(first_page, list):
        raise Stop(f"preflight expected JSON array for {package_name} versions page 1")
    versions = list(first_page)
    next_url = next_link_url(headers, versions_url)
    if next_url:
        versions.extend(
            fetch_paginated_list(next_url, token, f"{package_name} versions")
        )
    for entry in versions:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise Stop(f"preflight malformed version item for {package_name}")
        if entry["name"] == payload.EXPECTED_VERSION:
            return "present"
    return "confirmed-absent"


def decide_preflight(states):
    if set(states) != set(payload.ARTIFACTS):
        raise Stop("preflight incomplete coordinate state set")
    present = [
        artifact for artifact in payload.ARTIFACTS if states[artifact] == "present"
    ]
    absent = [
        artifact
        for artifact in payload.ARTIFACTS
        if states[artifact] == "confirmed-absent"
    ]
    if len(present) == len(payload.ARTIFACTS):
        raise Stop(
            f"preflight conflict: {payload.EXPECTED_VERSION} already exists for all {len(payload.ARTIFACTS)} coordinates"
        )
    if present:
        raise Stop(
            f"preflight partial presence ({len(present)}/{len(payload.ARTIFACTS)}): {', '.join(present)}"
        )
    if len(absent) != len(payload.ARTIFACTS):
        raise Stop("preflight halted: unconfirmed coordinate states")


def preflight(_args):
    require_target_repository()
    token = require_token("GH_TOKEN", "GITHUB_TOKEN")
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    repo_status, _, repo_body = http_get(
        f"{api_url}/repos/{payload.EXPECTED_REPO}", token
    )
    if repo_status != 200:
        raise Stop(f"preflight failed to verify repository: HTTP {repo_status}")
    repo_data = parse_json_body(repo_body, payload.EXPECTED_REPO)
    owner = repo_data.get("owner") if isinstance(repo_data, dict) else None
    if (
        not isinstance(repo_data, dict)
        or repo_data.get("full_name") != payload.EXPECTED_REPO
        or not isinstance(owner, dict)
        or owner.get("login") != payload.EXPECTED_OWNER
    ):
        raise Stop(f"preflight repository identity mismatch: {repo_data}")
    packages_url = f"{api_url}/users/{payload.EXPECTED_OWNER}/packages?package_type=maven&per_page=100"
    listed = fetch_paginated_list(
        packages_url, token, f"user {payload.EXPECTED_OWNER} maven packages"
    )
    listed_packages = set()
    for item in listed:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise Stop("preflight malformed package entry in user packages list")
        listed_packages.add(item["name"])
    states = {
        artifact: query_package_version_state(api_url, token, artifact, listed_packages)
        for artifact in payload.ARTIFACTS
    }
    decide_preflight(states)
    emit(
        f"preflight passed: all {len(payload.ARTIFACTS)} coordinates confirmed absent for {payload.EXPECTED_VERSION}"
    )
    return 0


def sanitize_output(text, secret):
    return text.replace(secret, "[REDACTED]") if secret else text


def publish(args):
    require_target_repository()
    mode = os.environ.get("PUBLISH_MODE", "")
    if mode != "publish":
        raise Stop(f"refusing to publish when PUBLISH_MODE={mode!r}")
    registry_url = args.registry_url
    token = ""
    if not registry_url.startswith("file://"):
        if registry_url != payload.REGISTRY_URL:
            raise Stop(
                f"unexpected registry URL {registry_url!r}; expected {payload.REGISTRY_URL!r}"
            )
        token = require_token("GITHUB_TOKEN")
        if not os.environ.get("GITHUB_ACTOR"):
            raise Stop("missing required GITHUB_ACTOR environment variable")
    with tempfile.TemporaryDirectory(prefix="gh-packages-520-") as work_dir:
        repo_dir = Path(work_dir) / "repo"
        local_repo_dir = Path(work_dir) / "m2"
        payload.unpack_and_verify_bundle(
            args.bundle_dir,
            args.expected_archive_sha256,
            args.manifest,
            repo_dir,
        )
        settings_path, global_settings_path = payload.write_maven_settings(work_dir)
        for index, artifact in enumerate(payload.ARTIFACTS, start=1):
            cmd = payload.build_deploy_command(
                repo_dir,
                artifact,
                registry_url=registry_url,
                settings_path=settings_path,
                global_settings_path=global_settings_path,
                local_repo_dir=local_repo_dir,
                mvn_bin=args.mvn_bin,
            )
            emit(
                f"[{index}/{len(payload.ARTIFACTS)}] deploying {payload.GROUP_ID}:{artifact}:{payload.EXPECTED_VERSION}"
            )
            result = subprocess.run(cmd, check=False, capture_output=True, text=True)
            out_text = sanitize_output(result.stdout, token)
            err_text = sanitize_output(result.stderr, token)
            if out_text:
                sys.stdout.write(out_text)
            if err_text:
                sys.stderr.write(err_text)
            if result.returncode != 0:
                match = HTTP_STATUS_HINT_RE.search(f"{out_text}\n{err_text}")
                hint = f", http={match.group(1)}" if match else ""
                raise Stop(
                    f"deploy failed at {index}/{len(payload.ARTIFACTS)} ({artifact}, exit={result.returncode}{hint}); "
                    "halted immediately without overwrite, deletion, or retry"
                )
    emit(
        f"published all {len(payload.ARTIFACTS)} coordinates of {payload.EXPECTED_VERSION} to {registry_url}"
    )
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="github-packages-520.py")
    sub = parser.add_subparsers(dest="command", required=True)
    ref_cmd = sub.add_parser("verify-ref")
    ref_cmd.add_argument("--repo-dir", default=".")
    ref_cmd.set_defaults(run=verify_ref)
    pack_cmd = sub.add_parser("verify-and-pack")
    pack_cmd.add_argument("--repo-dir", required=True)
    pack_cmd.add_argument("--manifest", required=True)
    pack_cmd.add_argument("--output-dir", required=True)
    pack_cmd.set_defaults(run=verify_and_pack)
    pre_cmd = sub.add_parser("preflight")
    pre_cmd.set_defaults(run=preflight)
    pub_cmd = sub.add_parser("publish")
    pub_cmd.add_argument("--bundle-dir", required=True)
    pub_cmd.add_argument("--expected-archive-sha256", required=True)
    pub_cmd.add_argument("--manifest", required=True)
    pub_cmd.add_argument("--registry-url", default=payload.REGISTRY_URL)
    pub_cmd.add_argument("--mvn-bin", default="mvn")
    pub_cmd.set_defaults(run=publish)
    return parser


def main(argv):
    args = build_parser().parse_args(argv[1:])
    try:
        return args.run(args)
    except Stop as error:
        emit(f"::error::{error}", stream=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
