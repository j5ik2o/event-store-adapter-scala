#!/usr/bin/env python3
"""Payload verification, archive handling, and Maven deploy argument builder for v5.2.0."""

import gzip
import hashlib
import re
import sys
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

EXPECTED_REPO = "j5ik2o/event-store-adapter-scala"
EXPECTED_OWNER = "j5ik2o"
EXPECTED_TAG = "v5.2.0"
EXPECTED_VERSION = "5.2.0"
EXPECTED_COMMIT = "a68723eb91dfc2929a5948115379d5f72515a004"
EXPECTED_MANIFEST_SHA256 = (
    "e90e8f5fa1b00d39882bc4da92034e8b3358815dd9017ab8175e3ebc9f5a74f1"
)
GROUP_ID = "io.github.j5ik2o"
GROUP_PATH = "io/github/j5ik2o"
REGISTRY_URL = "https://maven.pkg.github.com/j5ik2o/event-store-adapter-scala"
MAVEN_DEPLOY_PLUGIN = "org.apache.maven.plugins:maven-deploy-plugin:3.1.4:deploy-file"
ARCHIVE_NAME = "scala-5.2.0-payload.tar.gz"
ARCHIVE_DIGEST_NAME = "scala-5.2.0-payload.tar.gz.sha256"
PARTS = ("core", "dynamodb", "spanner", "bigtable", "sqlite", "")
SCALA_SUFFIXES = ("_2.13", "_3")
FILE_SUFFIXES = (".jar", ".pom", "-sources.jar", "-javadoc.jar")
ARTIFACTS = tuple(
    f"event-store-adapter-scala{'-' + part if part else ''}{suffix}"
    for part in PARTS
    for suffix in SCALA_SUFFIXES
)
SHA256_LINE_RE = re.compile(r"^([0-9a-f]{64})  (.+)$")


class Stop(Exception):
    """Raised when a safety gate or verification check must halt execution."""


def emit(message, stream=sys.stdout):
    stream.write(f"{message}\n")


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_rel_paths():
    paths = []
    for artifact in ARTIFACTS:
        prefix = (
            f"{GROUP_PATH}/{artifact}/{EXPECTED_VERSION}/{artifact}-{EXPECTED_VERSION}"
        )
        for suffix in FILE_SUFFIXES:
            paths.append(prefix + suffix)
    return tuple(sorted(paths))


def load_scala_manifest(manifest_path):
    path = Path(manifest_path)
    if not path.is_file():
        raise Stop(f"manifest not found: {path}")
    actual_digest = sha256_file(path)
    if actual_digest != EXPECTED_MANIFEST_SHA256:
        raise Stop(
            f"payload.sha256 digest mismatch: actual={actual_digest} expected={EXPECTED_MANIFEST_SHA256}"
        )
    scala_entries = {}
    prefix = f"{GROUP_PATH}/event-store-adapter-scala"
    for lineno, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not raw_line:
            continue
        match = SHA256_LINE_RE.match(raw_line)
        if not match:
            raise Stop(f"malformed manifest line {lineno}")
        digest, rel_path = match.groups()
        if "maven-metadata.xml" in rel_path:
            raise Stop(f"forbidden maven-metadata.xml in manifest: {rel_path}")
        if rel_path.startswith(prefix):
            if rel_path in scala_entries:
                raise Stop(f"duplicate manifest entry: {rel_path}")
            scala_entries[rel_path] = digest
    expected = set(expected_rel_paths())
    if set(scala_entries) != expected:
        missing = sorted(expected - set(scala_entries))
        extra = sorted(set(scala_entries) - expected)
        raise Stop(
            f"manifest scala entry set mismatch: missing={missing} extra={extra}"
        )
    return scala_entries


def verify_pom_coordinates(pom_path, artifact):
    try:
        root = ET.parse(pom_path).getroot()
    except ET.ParseError as error:
        raise Stop(f"invalid POM XML {pom_path}: {error}") from error
    actual = [
        root.findtext("{*}" + key) for key in ("groupId", "artifactId", "version")
    ]
    expected = [GROUP_ID, artifact, EXPECTED_VERSION]
    if actual != expected:
        raise Stop(
            f"POM coordinate mismatch in {pom_path}: actual={actual} expected={expected}"
        )


def verify_repo_files(repo_dir, manifest_map):
    base = Path(repo_dir) / GROUP_PATH
    if not base.is_dir():
        raise Stop(f"missing Maven group directory: {base}")
    found_artifacts = {entry.name for entry in base.iterdir() if entry.is_dir()}
    expected_artifacts = set(ARTIFACTS)
    if found_artifacts != expected_artifacts:
        missing = sorted(expected_artifacts - found_artifacts)
        extra = sorted(found_artifacts - expected_artifacts)
        raise Stop(
            f"built artifact directories mismatch: missing={missing} extra={extra}"
        )
    for artifact in ARTIFACTS:
        version_dir = base / artifact / EXPECTED_VERSION
        for suffix in FILE_SUFFIXES:
            file_path = version_dir / f"{artifact}-{EXPECTED_VERSION}{suffix}"
            if not file_path.is_file():
                raise Stop(f"missing built file: {file_path}")
            if suffix.endswith(".jar"):
                with zipfile.ZipFile(file_path) as archive:
                    bad = archive.testzip()
                    if bad is not None:
                        raise Stop(f"corrupt JAR entry {bad} in {file_path}")
            elif suffix == ".pom":
                verify_pom_coordinates(file_path, artifact)
    mismatches = []
    for rel_path, expected_digest in sorted(manifest_map.items()):
        actual_digest = sha256_file(Path(repo_dir) / rel_path)
        if actual_digest != expected_digest:
            mismatches.append(
                f"{rel_path}: actual={actual_digest} expected={expected_digest}"
            )
    if mismatches:
        raise Stop("payload SHA-256 verification failed: " + "; ".join(mismatches))


def pack_archive(repo_dir, manifest_map, output_dir):
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    archive_path = out_path / ARCHIVE_NAME
    with archive_path.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz_out:
            with tarfile.open(fileobj=gz_out, mode="w") as tar:
                for rel_path in sorted(manifest_map):
                    if "maven-metadata.xml" in rel_path:
                        raise Stop(f"refusing to pack maven-metadata.xml: {rel_path}")
                    file_path = Path(repo_dir) / rel_path
                    info = tarfile.TarInfo(name=rel_path)
                    info.size = file_path.stat().st_size
                    info.mode = 0o644
                    info.mtime = 0
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    with file_path.open("rb") as handle:
                        tar.addfile(info, handle)
    archive_sha256 = sha256_file(archive_path)
    (out_path / ARCHIVE_DIGEST_NAME).write_text(
        f"{archive_sha256}  {ARCHIVE_NAME}\n", encoding="utf-8"
    )
    return archive_sha256


def unpack_and_verify_bundle(
    bundle_dir, expected_archive_sha256, manifest_path, extract_dir
):
    bundle_path = Path(bundle_dir)
    archive_path = bundle_path / ARCHIVE_NAME
    digest_path = bundle_path / ARCHIVE_DIGEST_NAME
    if not archive_path.is_file() or not digest_path.is_file():
        raise Stop(f"missing bundle archive or digest in {bundle_path}")
    digest_match = SHA256_LINE_RE.match(digest_path.read_text(encoding="utf-8").strip())
    if not digest_match or digest_match.group(2) != ARCHIVE_NAME:
        raise Stop(f"malformed archive digest file: {digest_path}")
    actual_sha256 = sha256_file(archive_path)
    if (
        actual_sha256 != digest_match.group(1)
        or actual_sha256 != expected_archive_sha256
    ):
        raise Stop(
            f"archive digest mismatch: actual={actual_sha256} "
            f"file={digest_match.group(1)} expected={expected_archive_sha256}"
        )
    manifest_map = load_scala_manifest(manifest_path)
    seen_members = set()
    with tarfile.open(archive_path, mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                raise Stop(f"refusing non-regular tar member: {member.name}")
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise Stop(f"refusing unsafe tar path: {member.name}")
            if "maven-metadata.xml" in member.name:
                raise Stop(f"refusing maven-metadata.xml in archive: {member.name}")
            if member.name in seen_members or member.name not in manifest_map:
                raise Stop(f"unexpected or duplicate tar member: {member.name}")
            seen_members.add(member.name)
            dest = Path(extract_dir) / member.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            extracted = tar.extractfile(member)
            if extracted is None:
                raise Stop(f"failed to read tar member: {member.name}")
            dest.write_bytes(extracted.read())
    if seen_members != set(manifest_map):
        raise Stop(
            f"archive missing expected files: {sorted(set(manifest_map) - seen_members)}"
        )
    verify_repo_files(extract_dir, manifest_map)
    return manifest_map


def build_deploy_command(
    repo_dir,
    artifact,
    *,
    registry_url,
    settings_path,
    global_settings_path,
    local_repo_dir,
    mvn_bin="mvn",
):
    if artifact not in ARTIFACTS:
        raise Stop(f"unknown artifact coordinate: {artifact}")
    base = (
        Path(repo_dir)
        / GROUP_PATH
        / artifact
        / EXPECTED_VERSION
        / f"{artifact}-{EXPECTED_VERSION}"
    )
    for suffix in FILE_SUFFIXES:
        if not Path(f"{base}{suffix}").is_file():
            raise Stop(f"missing file for deploy: {base}{suffix}")
    return [
        mvn_bin,
        "-B",
        "-s",
        str(settings_path),
        "-gs",
        str(global_settings_path),
        f"-Dmaven.repo.local={local_repo_dir}",
        MAVEN_DEPLOY_PLUGIN,
        f"-Durl={registry_url}",
        "-DrepositoryId=github",
        f"-Dfile={base}.jar",
        f"-DpomFile={base}.pom",
        f"-Dfiles={base}-sources.jar,{base}-javadoc.jar",
        "-Dtypes=jar,jar",
        "-Dclassifiers=sources,javadoc",
        "-DgeneratePom=false",
        "-DretryFailedDeploymentCount=1",
    ]


def write_maven_settings(work_dir):
    settings_path = Path(work_dir) / "settings.xml"
    global_settings_path = Path(work_dir) / "global-settings.xml"
    settings_xml = (
        '<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0">\n'
        "  <servers>\n"
        "    <server>\n"
        "      <id>github</id>\n"
        "      <username>${env.GITHUB_ACTOR}</username>\n"
        "      <password>${env.GITHUB_TOKEN}</password>\n"
        "    </server>\n"
        "  </servers>\n"
        "</settings>\n"
    )
    settings_path.write_text(settings_xml, encoding="utf-8")
    settings_path.chmod(0o600)
    global_settings_path.write_text("<settings/>\n", encoding="utf-8")
    return settings_path, global_settings_path
