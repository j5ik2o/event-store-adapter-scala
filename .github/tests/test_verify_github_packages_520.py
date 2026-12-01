import http.server
import importlib.util
import inspect
import io
import os
import tempfile
import threading
import unittest
import zipfile
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

GITHUB_DIR = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = GITHUB_DIR / 'workflows' / 'verify-github-packages-520.yml'
MANIFEST_PATH = GITHUB_DIR / 'github-packages-520' / 'payload.sha256'
DUMMY_TOKEN = '-'.join(('local', 'test', 'auth', 'value'))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, GITHUB_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = _load('verify_github_packages_520_test', 'verify-github-packages-520.py')


def _jar_bytes(marker):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_STORED) as archive:
        info = zipfile.ZipInfo('META-INF/MANIFEST.MF', date_time=(2026, 1, 1, 0, 0, 0))
        archive.writestr(info, f'Manifest-Version: 1.0\nX-Marker: {marker}\n')
    return buffer.getvalue()


def _pom_bytes(artifact, *, group_id=None):
    group = group_id or verify.payload.GROUP_ID
    version = verify.payload.EXPECTED_VERSION
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<project xmlns="http://maven.apache.org/POM/4.0.0">\n'
        f'  <groupId>{group}</groupId>\n'
        f'  <artifactId>{artifact}</artifactId>\n'
        f'  <version>{version}</version>\n'
        '</project>\n'
    ).encode('utf-8')


def _fixture_files(*, wrong_pom_artifact=None, wrong_group_artifact=None):
    files = {}
    for artifact in verify.payload.ARTIFACTS:
        prefix = (
            f'{verify.payload.GROUP_PATH}/{artifact}/'
            f'{verify.payload.EXPECTED_VERSION}/{artifact}-{verify.payload.EXPECTED_VERSION}'
        )
        for suffix in verify.payload.FILE_SUFFIXES:
            if suffix == '.pom':
                pom_artifact = artifact
                if artifact == wrong_pom_artifact:
                    pom_artifact = f'{artifact}-wrong'
                group_id = verify.payload.GROUP_ID
                if artifact == wrong_group_artifact:
                    group_id = 'io.github.example'
                files[prefix + suffix] = _pom_bytes(pom_artifact, group_id=group_id)
            else:
                files[prefix + suffix] = _jar_bytes(f'{artifact}:{suffix}')
    return files


def _write_manifest(root, files):
    path = Path(root) / 'payload.sha256'
    lines = [
        f'{verify.sha256_bytes(data)}  {rel_path}'
        for rel_path, data in sorted(files.items())
    ]
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path


class _StubServer:
    def __init__(self, router):
        self._router = router
        self.requests = []
        self.headers = []
        server_outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                server_outer.requests.append(self.path)
                server_outer.headers.append(dict(self.headers.items()))
                status, headers, body = server_outer._router(self.path)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _fmt, *_args):
                return

        self._httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        host, port = self._httpd.server_address
        self.base_url = f'http://{host}:{port}'
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _router_for(files, *, status_override=None, body_override=None, fail_path=None):
    def router(path):
        rel_path = path.lstrip('/')
        if fail_path is not None and rel_path == fail_path:
            return status_override, {}, b''
        if rel_path not in files:
            return 404, {}, b''
        body = files[rel_path]
        if body_override and rel_path == body_override[0]:
            body = body_override[1]
        return 200, {'Content-Type': 'application/octet-stream'}, body

    return router


def _first_rel_path(files):
    return sorted(files)[0]


def _fetch_with_stub(testcase, files, *, manifest_digest=None, **router_options):
    manifest_dir = tempfile.TemporaryDirectory()
    testcase.addCleanup(manifest_dir.cleanup)
    manifest = _write_manifest(manifest_dir.name, files)
    digest = manifest_digest or verify.payload.sha256_file(manifest)
    router = _router_for(files, **router_options)
    server_holder = _StubServer(router)
    with server_holder:
        with mock.patch.object(verify.payload, 'EXPECTED_MANIFEST_SHA256', digest):
            return verify.fetch_payload(
                manifest,
                Path(manifest_dir.name) / 'download',
                server_holder.base_url,
                DUMMY_TOKEN,
            )


class FetchPayloadTest(unittest.TestCase):
    def test_fetches_all_48_files_and_sends_bearer_token(self):
        files = _fixture_files()
        manifest_dir = tempfile.TemporaryDirectory()
        self.addCleanup(manifest_dir.cleanup)
        manifest = _write_manifest(manifest_dir.name, files)
        digest = verify.payload.sha256_file(manifest)
        server = _StubServer(_router_for(files))
        with server:
            with mock.patch.object(verify.payload, 'EXPECTED_MANIFEST_SHA256', digest):
                result = verify.fetch_payload(
                    manifest, Path(manifest_dir.name) / 'download', server.base_url, DUMMY_TOKEN
                )
        self.assertEqual(len(result), 48)
        self.assertEqual(len(server.requests), 48)
        self.assertTrue(all(req.startswith('/io/github/j5ik2o/') for req in server.requests))
        self.assertTrue(all(h.get('Authorization') == f'Bearer {DUMMY_TOKEN}' for h in server.headers))
        for rel_path in files:
            self.assertTrue((Path(manifest_dir.name) / 'download' / rel_path).is_file())

    def test_manifest_digest_mismatch_fails_before_download(self):
        files = _fixture_files()
        with self.assertRaisesRegex(verify.Stop, 'digest mismatch'):
            _fetch_with_stub(self, files, manifest_digest='0' * 64)

    def test_hash_mismatch_fails(self):
        files = _fixture_files()
        target = _first_rel_path(files)
        with self.assertRaisesRegex(verify.Stop, 'SHA-256 mismatch'):
            _fetch_with_stub(self, files, body_override=(target, b'tampered'))

    def test_http_error_status_fails(self):
        files = _fixture_files()
        target = _first_rel_path(files)
        for status in (404, 401, 403):
            with self.subTest(status=status):
                with self.assertRaisesRegex(verify.Stop, f'unexpected HTTP {status}'):
                    _fetch_with_stub(self, files, fail_path=target, status_override=status)

    def test_pom_artifact_mismatch_fails(self):
        artifact = verify.payload.ARTIFACTS[0]
        files = _fixture_files(wrong_pom_artifact=artifact)
        with self.assertRaisesRegex(verify.Stop, 'POM coordinate mismatch'):
            _fetch_with_stub(self, files)

    def test_pom_group_mismatch_fails(self):
        artifact = verify.payload.ARTIFACTS[-1]
        files = _fixture_files(wrong_group_artifact=artifact)
        with self.assertRaisesRegex(verify.Stop, 'POM coordinate mismatch'):
            _fetch_with_stub(self, files)

    def test_cli_failure_does_not_print_token(self):
        files = _fixture_files()
        manifest_dir = tempfile.TemporaryDirectory()
        self.addCleanup(manifest_dir.cleanup)
        manifest = _write_manifest(manifest_dir.name, files)
        digest = verify.payload.sha256_file(manifest)
        server = _StubServer(_router_for(files, fail_path=_first_rel_path(files), status_override=401))
        stderr = io.StringIO()
        with server:
            with mock.patch.object(verify.payload, 'EXPECTED_MANIFEST_SHA256', digest):
                with mock.patch.dict(os.environ, {'GITHUB_TOKEN': DUMMY_TOKEN}):
                    with redirect_stderr(stderr):
                        rc = verify.main([
                            'fetch',
                            '--manifest', str(manifest),
                            '--download-dir', str(Path(manifest_dir.name) / 'download'),
                            '--base-url', server.base_url,
                        ])
        self.assertEqual(rc, 1)
        self.assertNotIn(DUMMY_TOKEN, stderr.getvalue())


class ResolveVerificationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.files = _fixture_files()
        self.manifest_map = {
            rel_path: verify.sha256_bytes(data) for rel_path, data in self.files.items()
        }
        self.cache = self.root / 'cache'
        self.jar_paths = {}
        for rel_path, data in self.files.items():
            name = Path(rel_path).name
            if name != f'{Path(rel_path).parents[1].name}-{verify.payload.EXPECTED_VERSION}.jar':
                continue
            destination = self.cache / 'https' / 'maven.pkg.github.com' / 'j5ik2o' / rel_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            self.jar_paths[name] = destination

    def _classpath(self, paths):
        path = self.root / 'classpath.txt'
        path.write_text('\n'.join(str(item) for item in paths) + '\n', encoding='utf-8')
        return path

    def test_accepts_12_matching_github_packages_jars(self):
        extra = self.cache / 'https' / 'repo1.maven.org' / 'maven2' / 'scala-library-2.13.18.jar'
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_bytes(_jar_bytes('scala-library'))
        found = verify.verify_resolved(
            self._classpath([*self.jar_paths.values(), extra]), self.manifest_map, self.cache
        )
        self.assertEqual(len(found), 12)

    def test_rejects_missing_coordinate(self):
        names = sorted(self.jar_paths)
        with self.assertRaisesRegex(verify.Stop, 'missing resolved GitHub Packages main JARs'):
            verify.verify_resolved(
                self._classpath([self.jar_paths[name] for name in names[:-1]]),
                self.manifest_map,
                self.cache,
            )

    def test_rejects_hash_mismatch(self):
        name = sorted(self.jar_paths)[0]
        self.jar_paths[name].write_bytes(b'tampered')
        with self.assertRaisesRegex(verify.Stop, 'SHA-256 mismatch for resolved'):
            verify.verify_resolved(
                self._classpath(self.jar_paths.values()), self.manifest_map, self.cache
            )

    def test_rejects_central_origin(self):
        name = sorted(self.jar_paths)[0]
        central = self.cache / 'https' / 'repo1.maven.org' / 'maven2' / name
        central.parent.mkdir(parents=True, exist_ok=True)
        central.write_bytes(self.jar_paths[name].read_bytes())
        paths = [path for key, path in self.jar_paths.items() if key != name]
        with self.assertRaisesRegex(verify.Stop, 'was not resolved from GitHub Packages'):
            verify.verify_resolved(self._classpath([*paths, central]), self.manifest_map, self.cache)

    def test_rejects_jar_outside_fresh_cache(self):
        name = sorted(self.jar_paths)[0]
        outside = self.root / 'outside' / name
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_bytes(self.jar_paths[name].read_bytes())
        paths = [path for key, path in self.jar_paths.items() if key != name]
        with self.assertRaisesRegex(verify.Stop, 'outside the fresh cache'):
            verify.verify_resolved(self._classpath([*paths, outside]), self.manifest_map, self.cache)

    def test_requires_twelve_manifest_main_jars(self):
        with self.assertRaisesRegex(verify.Stop, 'does not contain 12 main JARs'):
            verify.expected_main_jars({})


class ResetDirTest(unittest.TestCase):
    def test_rejects_unnormalized_path_that_resolves_to_root(self):
        for raw in ('/tmp/..', '/tmp/../..', '/usr/..'):
            with self.subTest(path=raw):
                with self.assertRaisesRegex(verify.Stop, 'refusing to reset protected path'):
                    verify.reset_dir(raw)

    def test_rejects_unnormalized_path_that_resolves_to_home(self):
        raw = f'{Path.home()}/unused/..'
        with self.assertRaisesRegex(verify.Stop, 'refusing to reset protected path'):
            verify.reset_dir(raw)

    def test_rejects_relative_path(self):
        with self.assertRaisesRegex(verify.Stop, 'refusing to reset a relative path'):
            verify.reset_dir('build/../build')

    def test_resets_managed_directory_and_removes_stale_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'work'
            target.mkdir()
            (target / 'stale.txt').write_text('stale', encoding='utf-8')
            result = verify.reset_dir(target)
            self.assertEqual(result, target.resolve())
            self.assertTrue(result.is_dir())
            self.assertFalse((result / 'stale.txt').exists())


class ConsumerProjectTest(unittest.TestCase):
    def test_writes_all_12_coordinates_for_both_scala_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = verify.write_consumer(Path(tmp) / 'consumer', verify.REGISTRY_URL)
            build = (root / 'build.sbt').read_text(encoding='utf-8')
            properties = (root / 'project' / 'build.properties').read_text(encoding='utf-8')
        self.assertIn(verify.REGISTRY_URL, build)
        self.assertIn('Resolver.mavenCentral', build)
        self.assertIn('"GitHub Package Registry"', build)
        self.assertNotIn('"GitHub Packages"', build)
        self.assertIn('GITHUB_ACTOR', build)
        self.assertIn('GITHUB_TOKEN', build)
        self.assertIn(f'sbt.version={verify.SBT_VERSION}', properties)
        for module in verify.MODULES:
            self.assertIn(f'"io.github.j5ik2o" %% "{module}"', build)
        self.assertIn(f'crossScalaVersions := Seq("{verify.SCALA_213_VERSION}", "{verify.SCALA_3_VERSION}")', build)

    def test_has_six_modules(self):
        self.assertEqual(len(verify.MODULES), 6)
        self.assertEqual(len(set(verify.MODULES)), 6)


class WorkflowShapeTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW_PATH.read_text(encoding='utf-8')

    def test_trigger_is_workflow_dispatch_only(self):
        self.assertIn('workflow_dispatch:', self.text)
        for forbidden in (
            'push:', 'pull_request:', 'schedule:', 'repository_dispatch:', 'workflow_call:', 'release:',
        ):
            self.assertNotIn(forbidden, self.text)

    def test_permissions_are_read_only(self):
        self.assertIn('permissions: {}', self.text)
        self.assertEqual(self.text.count('permissions:'), 2)
        self.assertNotIn('packages: write', self.text)
        self.assertNotIn('contents: write', self.text)
        self.assertIn('contents: read', self.text)
        self.assertIn('packages: read', self.text)

    def test_uses_repository_action_versions(self):
        for expected in (
            'actions/checkout@v7',
            'actions/setup-python@v7',
            'python-version: "3.15"',
            'actions/setup-java@v6',
            "java-version: '25'",
            'sbt/setup-sbt@v1',
            'persist-credentials: false',
        ):
            self.assertIn(expected, self.text)

    def test_calls_fetch_and_resolve_with_pinned_manifest(self):
        self.assertIn('verify-github-packages-520.py" fetch', self.text)
        self.assertIn('verify-github-packages-520.py" resolve', self.text)
        self.assertIn('.github/github-packages-520/payload.sha256', self.text)
        self.assertIn('GITHUB_TOKEN: ${{ github.token }}', self.text)
        self.assertIn('GITHUB_ACTOR: ${{ github.actor }}', self.text)
        self.assertIn('set -euo pipefail', self.text)


class SignatureTest(unittest.TestCase):
    def test_public_functions_take_at_most_six_parameters(self):
        for name, function in vars(verify).items():
            if not inspect.isfunction(function) or function.__module__ != verify.__name__:
                continue
            with self.subTest(function=name):
                self.assertLessEqual(len(inspect.signature(function).parameters), 6)


if __name__ == '__main__':
    unittest.main()
