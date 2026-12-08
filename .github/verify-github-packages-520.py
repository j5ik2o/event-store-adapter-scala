#!/usr/bin/env python3
"""Read-only verification of the 12 published v5.2.0 Scala coordinates on GitHub Packages."""

import argparse
import hashlib
import http.client as http_client
import importlib.util
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REGISTRY_URL = "https://maven.pkg.github.com/j5ik2o/event-store-adapter-scala"
SCALA_213_VERSION = "2.13.18"
SCALA_3_VERSION = "3.6.4"
SBT_VERSION = "1.13.1"
HTTP_TIMEOUT_SECONDS = 120
SBT_TIMEOUT_SECONDS = 2400
MAIN_JAR_URL_MARKER = "maven.pkg.github.com"
MODULES = tuple(
    artifact[: -len("_2.13")]
    for artifact in (
        "event-store-adapter-scala-core_2.13",
        "event-store-adapter-scala-dynamodb_2.13",
        "event-store-adapter-scala-spanner_2.13",
        "event-store-adapter-scala-bigtable_2.13",
        "event-store-adapter-scala-sqlite_2.13",
        "event-store-adapter-scala_2.13",
    )
)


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


def require_env(name):
    value = os.environ.get(name, "")
    if not value:
        raise Stop(f"missing required environment variable: {name}")
    return value


def reset_dir(path):
    target = Path(path).expanduser()
    if not target.is_absolute():
        raise Stop(f"refusing to reset a relative path: {path}")
    target = Path(os.path.normpath(target)).resolve()
    if target in (Path("/"), Path.home().resolve()):
        raise Stop(f"refusing to reset protected path: {target}")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    return target


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def http_get(url, token, timeout=HTTP_TIMEOUT_SECONDS):
    request = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/octet-stream",
            "User-Agent": "event-store-adapter-scala-gh-packages-520-verify",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        code = error.code
        error.close()
        return code, b""
    except (
        urllib.error.URLError,
        http_client.HTTPException,
        OSError,
        TimeoutError,
    ) as error:
        raise Stop(
            f"HTTP request failed for {url}: {error.__class__.__name__}"
        ) from error


def fetch_one(rel_path, expected_digest, base_url, dest_root, token):
    url = f"{base_url.rstrip('/')}/{rel_path}"
    status, body = http_get(url, token)
    if status != 200:
        raise Stop(f"unexpected HTTP {status} for {rel_path}")
    actual_digest = sha256_bytes(body)
    if actual_digest != expected_digest:
        raise Stop(
            f"SHA-256 mismatch for {rel_path}: actual={actual_digest} expected={expected_digest}"
        )
    dest = Path(dest_root) / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    if rel_path.endswith(".pom"):
        payload.verify_pom_coordinates(dest, Path(rel_path).parents[1].name)


def fetch_payload(manifest_path, download_dir, base_url, token):
    manifest_map = payload.load_scala_manifest(manifest_path)
    dest_root = reset_dir(download_dir)
    for rel_path in sorted(manifest_map):
        fetch_one(rel_path, manifest_map[rel_path], base_url, dest_root, token)
    print(
        f"fetched and verified {len(manifest_map)}/{len(manifest_map)} Scala files from {base_url}"
    )
    return manifest_map


def consumer_build_sbt(base_url):
    host = urllib.parse.urlsplit(base_url).hostname or MAIN_JAR_URL_MARKER
    dependencies = "\n".join(
        f'      "io.github.j5ik2o" %% "{module}" % "{payload.EXPECTED_VERSION}",'
        for module in MODULES
    )
    return (
        f'ThisBuild / scalaVersion := "{SCALA_213_VERSION}"\n'
        f'ThisBuild / crossScalaVersions := Seq("{SCALA_213_VERSION}", "{SCALA_3_VERSION}")\n'
        "ThisBuild / resolvers := Seq(\n"
        f'  "github-packages-520" at "{base_url}",\n'
        "  Resolver.mavenCentral,\n"
        ")\n"
        "ThisBuild / credentials += Credentials(\n"
        '  "GitHub Package Registry",\n'
        f'  "{host}",\n'
        '  sys.env.getOrElse("GITHUB_ACTOR", ""),\n'
        '  sys.env.getOrElse("GITHUB_TOKEN", ""),\n'
        ")\n"
        'lazy val root = (project in file("."))\n'
        "  .settings(\n"
        '    name := "verify-github-packages-520-consumer",\n'
        "    libraryDependencies ++= Seq(\n"
        f"{dependencies}\n"
        "    ),\n"
        "  )\n"
        'lazy val dumpClasspath = taskKey[Unit]("Append resolved compile classpath entries")\n'
        "dumpClasspath := {\n"
        '  val out = file(sys.props("verify.classpath.output"))\n'
        "  val lines = (Compile / fullClasspath).value.map(_.data.getAbsolutePath)\n"
        '  IO.append(out, lines.mkString("\\n") + "\\n")\n'
        "}\n"
    )


def write_consumer(project_dir, base_url):
    root = reset_dir(project_dir)
    (root / "build.sbt").write_text(consumer_build_sbt(base_url), encoding="utf-8")
    (root / "project").mkdir()
    (root / "project" / "build.properties").write_text(
        f"sbt.version={SBT_VERSION}\n", encoding="utf-8"
    )
    return root


def scrub_secret(text, secret):
    if not secret:
        return text
    return text.replace(secret, "***")


def run_sbt(project_dir, cache_root, classpath_file, sbt_bin, token):
    cache = reset_dir(cache_root)
    classpath = Path(classpath_file)
    if classpath.exists():
        classpath.unlink()
    env = dict(os.environ)
    env["COURSIER_CACHE"] = str(cache / "coursier")
    env["SBT_OPTS"] = f"-Dsbt.ivy.home={cache / 'ivy'}"
    command = [
        sbt_bin,
        "-batch",
        "-no-colors",
        "-Dsbt.supershell=false",
        "-Dsbt.color=false",
        f"-Dsbt.ivy.home={cache / 'ivy'}",
        f"-Dverify.classpath.output={classpath}",
        "+update",
        "+dumpClasspath",
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=project_dir,
            env=env,
            text=True,
            capture_output=True,
            timeout=SBT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise Stop(f"sbt resolution exceeded {SBT_TIMEOUT_SECONDS} seconds") from error
    if completed.returncode != 0:
        output = scrub_secret(completed.stdout + completed.stderr, token)
        tail = "\n".join(output.splitlines()[-40:])
        raise Stop(f"sbt resolution failed with exit {completed.returncode}:\n{tail}")
    return completed


def parse_classpath(classpath_file):
    path = Path(classpath_file)
    if not path.is_file():
        raise Stop(f"sbt did not write a classpath file: {path}")
    entries = []
    seen = set()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or not line.endswith(".jar") or line in seen:
            continue
        seen.add(line)
        entries.append(Path(line))
    if not entries:
        raise Stop(f"no JAR entries found in sbt classpath file: {path}")
    return entries


def expected_main_jars(manifest_map):
    expected = {}
    for rel_path, digest in manifest_map.items():
        name = Path(rel_path).name
        artifact = Path(rel_path).parents[1].name
        if name == f"{artifact}-{payload.EXPECTED_VERSION}.jar":
            expected[name] = digest
    if len(expected) != 12:
        raise Stop(f"manifest does not contain 12 main JARs: found {len(expected)}")
    return expected


def verify_resolved(classpath_file, manifest_map, cache_root):
    cache = Path(cache_root).resolve()
    expected = expected_main_jars(manifest_map)
    found = {}
    for jar_path in parse_classpath(classpath_file):
        name = jar_path.name
        if name not in expected:
            continue
        resolved = jar_path.resolve()
        try:
            resolved.relative_to(cache)
        except ValueError as error:
            raise Stop(
                f"{name} resolved outside the fresh cache: {resolved}"
            ) from error
        if MAIN_JAR_URL_MARKER not in resolved.parts:
            raise Stop(f"{name} was not resolved from GitHub Packages: {resolved}")
        if name in found:
            raise Stop(f"{name} resolved more than once from GitHub Packages")
        actual_digest = payload.sha256_file(resolved)
        if actual_digest != expected[name]:
            raise Stop(
                f"SHA-256 mismatch for resolved {name}: "
                f"actual={actual_digest} expected={expected[name]}"
            )
        found[name] = resolved
    missing = sorted(set(expected) - set(found))
    if missing:
        raise Stop(f"missing resolved GitHub Packages main JARs: {missing}")
    print(
        f"resolved {len(found)}/{len(expected)} main JARs from GitHub Packages with matching SHA-256"
    )
    return found


def resolve_coordinates(manifest_path, base_url, work_dir, sbt_bin, token):
    manifest_map = payload.load_scala_manifest(manifest_path)
    root = reset_dir(work_dir)
    project_dir = write_consumer(root / "consumer", base_url)
    cache_root = root / "cache"
    classpath_file = root / "classpath.txt"
    run_sbt(project_dir, cache_root, classpath_file, sbt_bin, token)
    return verify_resolved(classpath_file, manifest_map, cache_root)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    fetch = subparsers.add_parser(
        "fetch", help="download and verify all 48 Scala files"
    )
    fetch.add_argument("--manifest", required=True)
    fetch.add_argument("--download-dir", required=True)
    fetch.add_argument("--base-url", default=REGISTRY_URL)
    resolve = subparsers.add_parser(
        "resolve", help="resolve all 12 coordinates with fresh caches"
    )
    resolve.add_argument("--manifest", required=True)
    resolve.add_argument("--work-dir", required=True)
    resolve.add_argument("--base-url", default=REGISTRY_URL)
    resolve.add_argument("--sbt-bin", default="sbt")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        token = require_env("GITHUB_TOKEN")
        if args.command == "fetch":
            fetch_payload(args.manifest, args.download_dir, args.base_url, token)
        else:
            require_env("GITHUB_ACTOR")
            resolve_coordinates(
                args.manifest, args.base_url, args.work_dir, args.sbt_bin, token
            )
    except Stop as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
