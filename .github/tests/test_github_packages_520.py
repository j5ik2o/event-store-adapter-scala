import http.server
import importlib.util
import json
import os
import stat
import tarfile
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

GITHUB_DIR = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = GITHUB_DIR / 'workflows' / 'publish-github-packages-520.yml'
MANIFEST_PATH = GITHUB_DIR / 'github-packages-520' / 'payload.sha256'


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, GITHUB_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


payload = _load('gh_pkg_520_payload_test', 'github-packages-520-payload.py')
cli = _load('gh_pkg_520_cli_test', 'github-packages-520.py')


def _dummy_token():
    return '-'.join(('local', 'test', 'auth', 'value'))


def _write_minimal_jar(path, marker):
    with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_STORED) as archive:
        info = zipfile.ZipInfo('META-INF/MANIFEST.MF', date_time=(2026, 1, 1, 0, 0, 0))
        archive.writestr(info, f'Manifest-Version: 1.0\nX-Marker: {marker}\n')


def _write_minimal_pom(path, artifact):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<project xmlns="http://maven.apache.org/POM/4.0.0">\n'
        f'  <groupId>{payload.GROUP_ID}</groupId>\n'
        f'  <artifactId>{artifact}</artifactId>\n'
        f'  <version>{payload.EXPECTED_VERSION}</version>\n'
        '</project>\n'
    )
    path.write_text(xml, encoding='utf-8')


def _create_synthetic_repo(root):
    repo_dir = Path(root) / 'repo'
    lines = []
    for artifact in payload.ARTIFACTS:
        artifact_dir = repo_dir / payload.GROUP_PATH / artifact
        version_dir = artifact_dir / payload.EXPECTED_VERSION
        version_dir.mkdir(parents=True, exist_ok=True)
        (artifact_dir / 'maven-metadata.xml').write_text('<metadata/>\n', encoding='utf-8')
        prefix = version_dir / f'{artifact}-{payload.EXPECTED_VERSION}'
        _write_minimal_jar(Path(f'{prefix}.jar'), f'{artifact}:main')
        _write_minimal_jar(Path(f'{prefix}-sources.jar'), f'{artifact}:sources')
        _write_minimal_jar(Path(f'{prefix}-javadoc.jar'), f'{artifact}:javadoc')
        _write_minimal_pom(Path(f'{prefix}.pom'), artifact)
        for suffix in payload.FILE_SUFFIXES:
            rel = f'{payload.GROUP_PATH}/{artifact}/{payload.EXPECTED_VERSION}/{artifact}-{payload.EXPECTED_VERSION}{suffix}'
            digest = payload.sha256_file(repo_dir / rel)
            lines.append(f'{digest}  {rel}')
    manifest = Path(root) / 'payload.sha256'
    manifest.write_text('\n'.join(sorted(lines)) + '\n', encoding='utf-8')
    return repo_dir, manifest, payload.sha256_file(manifest)


class _StubServer:
    def __init__(self, router):
        self._router = router
        self.requests = []
        server_outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                server_outer.requests.append(self.path)
                status, headers, body = server_outer._router(self.path, server_outer.base_url)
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


def _json_response(status, obj, headers=None):
    merged = {'Content-Type': 'application/json'}
    if headers:
        merged.update(headers)
    return status, merged, json.dumps(obj).encode('utf-8')


class WorkflowAndManifestTest(unittest.TestCase):
    def test_workflow_structure_and_guards(self):
        text = WORKFLOW_PATH.read_text(encoding='utf-8')
        self.assertIn('workflow_dispatch:', text)
        for forbidden in ('pull_request:', 'schedule:', 'release:', 'tags:', 'github-tag-action'):
            self.assertNotIn(forbidden, text)
        self.assertIn("default: 'preflight-only'", text)
        self.assertIn('cancel-in-progress: false', text)
        self.assertIn(payload.EXPECTED_COMMIT, text)
        self.assertIn('needs: build', text)
        self.assertIn('needs: [build, preflight]', text)
        self.assertIn("if: inputs.mode == 'publish'", text)
        self.assertIn('packages: read', text)
        self.assertIn('packages: write', text)
        self.assertNotIn('publishSigned', text)
        in_run = False
        run_indent = 0
        for line in text.splitlines():
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if in_run and stripped and indent <= run_indent:
                in_run = False
            if in_run:
                self.assertNotIn('${{', line)
            if stripped.startswith('run:'):
                in_run = True
                run_indent = indent

    def test_approved_manifest_digest_and_48_scala_entries(self):
        self.assertEqual(payload.sha256_file(MANIFEST_PATH), payload.EXPECTED_MANIFEST_SHA256)
        entries = payload.load_scala_manifest(MANIFEST_PATH)
        self.assertEqual(len(entries), 48)
        self.assertEqual(set(entries), set(payload.expected_rel_paths()))

    def test_tampered_manifest_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / 'payload.sha256'
            bad.write_text(MANIFEST_PATH.read_text(encoding='utf-8') + '\n', encoding='utf-8')
            with self.assertRaisesRegex(payload.Stop, 'digest mismatch'):
                payload.load_scala_manifest(bad)


class PayloadAndPackTest(unittest.TestCase):
    def test_verify_pack_and_unpack_excludes_maven_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, manifest, manifest_sha = _create_synthetic_repo(tmp)
            bundle_dir = Path(tmp) / 'bundle'
            extract_dir = Path(tmp) / 'extracted'
            with mock.patch.object(payload, 'EXPECTED_MANIFEST_SHA256', manifest_sha):
                manifest_map = payload.load_scala_manifest(manifest)
                payload.verify_repo_files(repo_dir, manifest_map)
                archive_sha = payload.pack_archive(repo_dir, manifest_map, bundle_dir)
                with tarfile.open(bundle_dir / payload.ARCHIVE_NAME, 'r:gz') as tar:
                    names = tar.getnames()
                self.assertEqual(len(names), 48)
                self.assertFalse(any('maven-metadata.xml' in name for name in names))
                unpacked = payload.unpack_and_verify_bundle(bundle_dir, archive_sha, manifest, extract_dir)
                self.assertEqual(len(unpacked), 48)

    def test_hash_mismatch_halts_verify_repo_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, manifest, manifest_sha = _create_synthetic_repo(tmp)
            a = 'event-store-adapter-scala-core_2.13'
            _write_minimal_jar(repo_dir / payload.GROUP_PATH / a / '5.2.0' / f'{a}-5.2.0.jar', 'tampered')
            with mock.patch.object(payload, 'EXPECTED_MANIFEST_SHA256', manifest_sha):
                manifest_map = payload.load_scala_manifest(manifest)
                with self.assertRaisesRegex(payload.Stop, 'payload SHA-256 verification failed'):
                    payload.verify_repo_files(repo_dir, manifest_map)

    def test_archive_digest_mismatch_halts_unpack(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, manifest, manifest_sha = _create_synthetic_repo(tmp)
            bundle_dir = Path(tmp) / 'bundle'
            with mock.patch.object(payload, 'EXPECTED_MANIFEST_SHA256', manifest_sha):
                manifest_map = payload.load_scala_manifest(manifest)
                payload.pack_archive(repo_dir, manifest_map, bundle_dir)
                with self.assertRaisesRegex(payload.Stop, 'archive digest mismatch'):
                    payload.unpack_and_verify_bundle(bundle_dir, '0' * 64, manifest, Path(tmp) / 'out')


class PreflightTest(unittest.TestCase):
    def _run_preflight(self, router):
        with _StubServer(router) as server:
            env = {
                'GITHUB_REPOSITORY': payload.EXPECTED_REPO,
                'GH_TOKEN': _dummy_token(),
                'GITHUB_API_URL': server.base_url,
            }
            with mock.patch.dict(os.environ, env, clear=False):
                return cli.main(['github-packages-520.py', 'preflight']), server.requests

    def test_all_absent_via_404_passes(self):
        def router(path, _base):
            if path == f'/repos/{payload.EXPECTED_REPO}':
                return _json_response(200, {'full_name': payload.EXPECTED_REPO, 'owner': {'login': 'j5ik2o'}})
            if path.startswith('/users/j5ik2o/packages?'):
                return _json_response(200, [])
            if '/versions?' in path:
                return _json_response(404, {'message': 'Package not found.'})
            return _json_response(500, {'message': 'unexpected'})

        rc, _ = self._run_preflight(router)
        self.assertEqual(rc, 0)

    def test_all_absent_with_pagination_passes(self):
        def router(path, base):
            if path == f'/repos/{payload.EXPECTED_REPO}':
                return _json_response(200, {'full_name': payload.EXPECTED_REPO, 'owner': {'login': 'j5ik2o'}})
            if path.startswith('/users/j5ik2o/packages?'):
                return _json_response(200, [{'name': f'{payload.GROUP_ID}.{a}'} for a in payload.ARTIFACTS])
            if 'page=2' in path:
                return _json_response(200, [{'name': '5.1.0'}])
            if '/versions?' in path:
                return _json_response(200, [{'name': '5.0.0'}], {'Link': f'<{base}{path}&page=2>; rel="next"'})
            return _json_response(500, {'message': 'unexpected'})

        rc, requests = self._run_preflight(router)
        self.assertEqual(rc, 0)
        self.assertTrue(any('page=2' in req for req in requests))

    def test_partial_presence_on_second_page_fails(self):
        target = f'{payload.GROUP_ID}.event-store-adapter-scala_3'

        def router(path, base):
            if path == f'/repos/{payload.EXPECTED_REPO}':
                return _json_response(200, {'full_name': payload.EXPECTED_REPO, 'owner': {'login': 'j5ik2o'}})
            if path.startswith('/users/j5ik2o/packages?'):
                return _json_response(200, [{'name': target}])
            if target in path and 'page=2' in path:
                return _json_response(200, [{'name': '5.2.0'}])
            if target in path:
                return _json_response(200, [{'name': '5.1.0'}], {'Link': f'<{base}{path}&page=2>; rel="next"'})
            return _json_response(404, {'message': 'Package not found.'})

        rc, _ = self._run_preflight(router)
        self.assertEqual(rc, 1)

    def test_all_conflict_fails(self):
        def router(path, _base):
            if path == f'/repos/{payload.EXPECTED_REPO}':
                return _json_response(200, {'full_name': payload.EXPECTED_REPO, 'owner': {'login': 'j5ik2o'}})
            if path.startswith('/users/j5ik2o/packages?'):
                return _json_response(200, [{'name': f'{payload.GROUP_ID}.{a}'} for a in payload.ARTIFACTS])
            return _json_response(200, [{'name': '5.2.0'}])

        rc, _ = self._run_preflight(router)
        self.assertEqual(rc, 1)

    def test_401_403_and_unexpected_responses_fail(self):
        for status in (401, 403, 500):
            with self.subTest(status=status):
                def router(path, _base, code=status):
                    if path == f'/repos/{payload.EXPECTED_REPO}':
                        return _json_response(200, {'full_name': payload.EXPECTED_REPO, 'owner': {'login': 'j5ik2o'}})
                    return _json_response(code, {'message': 'denied'})

                rc, _ = self._run_preflight(router)
                self.assertEqual(rc, 1)

    def test_inconsistent_404_and_cross_origin_link_fail(self):
        target = f'{payload.GROUP_ID}.event-store-adapter-scala-core_2.13'

        def router_inconsistent(path, _base):
            if path == f'/repos/{payload.EXPECTED_REPO}':
                return _json_response(200, {'full_name': payload.EXPECTED_REPO, 'owner': {'login': 'j5ik2o'}})
            if path.startswith('/users/j5ik2o/packages?'):
                return _json_response(200, [{'name': target}])
            return _json_response(404, {'message': 'Package not found.'})

        self.assertEqual(self._run_preflight(router_inconsistent)[0], 1)

        def router_cross_origin(path, _base):
            if path == f'/repos/{payload.EXPECTED_REPO}':
                return _json_response(200, {'full_name': payload.EXPECTED_REPO, 'owner': {'login': 'j5ik2o'}})
            if path.startswith('/users/j5ik2o/packages?'):
                return _json_response(200, [], {'Link': '<https://example.invalid/p?page=2>; rel="next"'})
            return _json_response(404, {'message': 'Package not found.'})

        self.assertEqual(self._run_preflight(router_cross_origin)[0], 1)

    def test_verify_ref_pinned_commit_and_mismatch(self):
        repo_root = str(GITHUB_DIR.parent)

        def make_router(sha, obj_type='commit'):
            def router(path, _base):
                if path == f'/repos/{payload.EXPECTED_REPO}/git/ref/tags/v5.2.0':
                    return _json_response(200, {'ref': 'refs/tags/v5.2.0', 'object': {'type': obj_type, 'sha': sha}})
                return _json_response(404, {'message': 'Not Found'})
            return router

        for sha, obj_type, expected_rc in (
            (payload.EXPECTED_COMMIT, 'commit', 0),
            ('0' * 40, 'commit', 1),
            (payload.EXPECTED_COMMIT, 'tag', 1),
        ):
            with _StubServer(make_router(sha, obj_type)) as server:
                env = {'GITHUB_REPOSITORY': payload.EXPECTED_REPO, 'GH_TOKEN': _dummy_token(), 'GITHUB_API_URL': server.base_url}
                with mock.patch.dict(os.environ, env, clear=False):
                    rc = cli.main(['github-packages-520.py', 'verify-ref', '--repo-dir', repo_root])
                self.assertEqual(rc, expected_rc)


class PublishAndMvnArgsTest(unittest.TestCase):
    def test_build_deploy_command_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, _, _ = _create_synthetic_repo(tmp)
            artifact = 'event-store-adapter-scala-core_2.13'
            cmd = payload.build_deploy_command(
                repo_dir,
                artifact,
                registry_url=payload.REGISTRY_URL,
                settings_path=Path(tmp) / 'settings.xml',
                global_settings_path=Path(tmp) / 'global.xml',
                local_repo_dir=Path(tmp) / 'm2',
            )
            self.assertEqual(cmd[0], 'mvn')
            self.assertIn(payload.MAVEN_DEPLOY_PLUGIN, cmd)
            self.assertIn(f'-Durl={payload.REGISTRY_URL}', cmd)
            self.assertIn('-DrepositoryId=github', cmd)
            self.assertIn('-DgeneratePom=false', cmd)
            self.assertIn('-DretryFailedDeploymentCount=1', cmd)
            self.assertIn('-Dtypes=jar,jar', cmd)
            self.assertIn('-Dclassifiers=sources,javadoc', cmd)

    def test_publish_order_and_422_immediate_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, manifest, manifest_sha = _create_synthetic_repo(tmp)
            bundle_dir = Path(tmp) / 'bundle'
            with mock.patch.object(cli.payload, 'EXPECTED_MANIFEST_SHA256', manifest_sha):
                manifest_map = cli.payload.load_scala_manifest(manifest)
                archive_sha = cli.payload.pack_archive(repo_dir, manifest_map, bundle_dir)
                log_file = Path(tmp) / 'mvn-calls.log'
                fake_mvn = Path(tmp) / 'fake-mvn'
                fake_mvn.write_text(
                    '#!/usr/bin/env python3\n'
                    'import os, sys\n'
                    'from pathlib import Path\n'
                    'args = sys.argv[1:]\n'
                    'pom = [a.split("=", 1)[1] for a in args if a.startswith("-DpomFile=")][0]\n'
                    'artifact = Path(pom).parent.parent.name\n'
                    'with open(os.environ["MVN_LOG"], "a", encoding="utf-8") as f:\n'
                    '    f.write(artifact + "\\n")\n'
                    'fail_on = os.environ.get("FAIL_ON", "")\n'
                    'if fail_on and artifact == fail_on:\n'
                    '    sys.stderr.write("status code: 422, reason phrase: Unprocessable Entity\\n")\n'
                    '    sys.exit(1)\n',
                    encoding='utf-8',
                )
                fake_mvn.chmod(stat.S_IRWXU)
                base_env = {
                    'GITHUB_REPOSITORY': payload.EXPECTED_REPO,
                    'PUBLISH_MODE': 'publish',
                    'GITHUB_ACTOR': 'j5ik2o',
                    'GITHUB_TOKEN': _dummy_token(),
                    'MVN_LOG': str(log_file),
                }
                argv = [
                    'github-packages-520.py', 'publish', '--bundle-dir', str(bundle_dir),
                    '--expected-archive-sha256', archive_sha, '--manifest', str(manifest), '--mvn-bin', str(fake_mvn),
                ]
                with mock.patch.dict(os.environ, {**base_env, 'FAIL_ON': 'event-store-adapter-scala-dynamodb_2.13'}):
                    rc = cli.main(argv)
                self.assertEqual(rc, 1)
                self.assertEqual(
                    log_file.read_text(encoding='utf-8').splitlines(),
                    ['event-store-adapter-scala-core_2.13', 'event-store-adapter-scala-core_3', 'event-store-adapter-scala-dynamodb_2.13'],
                )
                log_file.unlink()
                with mock.patch.dict(os.environ, {**base_env, 'FAIL_ON': ''}):
                    self.assertEqual(cli.main(argv), 0)
                self.assertEqual(log_file.read_text(encoding='utf-8').splitlines(), list(payload.ARTIFACTS))

    def test_publish_refuses_preflight_only_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {'GITHUB_REPOSITORY': payload.EXPECTED_REPO, 'PUBLISH_MODE': 'preflight-only'}
            argv = [
                'github-packages-520.py', 'publish', '--bundle-dir', tmp,
                '--expected-archive-sha256', '0' * 64, '--manifest', str(MANIFEST_PATH),
            ]
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(cli.main(argv), 1)


if __name__ == '__main__':
    unittest.main()
