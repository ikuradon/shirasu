"""A published candidate is restored by identity, without executing image code."""

import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.release.test_release_candidate import PUBLISHED_PATHS_SHA256, paths_sha256
from tools.release import prepare_release_candidate as candidate
from tools.release import restore_release_candidate as release


SOURCE = '1' * 40
IDS = {'receiver': 'sha256:' + '2' * 64, 'renderer': 'sha256:' + '3' * 64}


class RestoreReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ci-restore-test-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = self.root / 'fixture'
        files = {}
        for name in sorted(candidate._names()):
            path = self.fixture / name
            path.parent.mkdir(parents=True, exist_ok=True)
            content = (
                candidate.CANDIDATE_PROFILE.encode()
                if name.endswith('/shirasu/images/versions.py')
                else ('fixture ' + name).encode()
            )
            path.write_bytes(content)
            files[name] = hashlib.sha256(content).hexdigest()
        self.manifest = {
            'schema_version': candidate.MANIFEST_SCHEMA,
            'candidate_version': candidate.CANDIDATE_VERSION,
            'rollback_version': candidate.ROLLBACK_VERSION,
            'source': {'commit': SOURCE, 'working_tree': False},
            'files': files,
        }
        self.raw = (json.dumps(self.manifest, sort_keys=True, indent=2) + '\n').encode()
        self.manifest_path = self.root / candidate.MANIFEST_NAME
        self.manifest_path.write_bytes(self.raw)
        self.receipt = {
            'schema_version': 1,
            'version': candidate.CANDIDATE_VERSION,
            'source_commit': SOURCE,
            'candidate_manifest_sha256': hashlib.sha256(self.raw).hexdigest(),
            'run': {'repository': 'Example/Shirasu', 'id': '123', 'attempt': '1'},
            'images': {
                'receiver': {
                    'reference': 'ghcr.io/example/shirasu-receiver@sha256:' + '4' * 64,
                    'image_id': IDS['receiver'],
                },
                'renderer': {
                    'reference': 'ghcr.io/example/shirasu-images@sha256:' + '5' * 64,
                    'image_id': IDS['renderer'],
                },
            },
        }
        self.release_path = self.root / 'release.json'
        self.release_path.write_text(json.dumps(self.receipt))
        self.output = self.root / 'restored'
        self.commands = []
        self.containers = {'a' * 64: 'receiver', 'b' * 64: 'images'}
        # This receipt has no per-image platforms, like images-v5-r3 and earlier.
        self.platforms = {'receiver': 'linux/arm64', 'renderer': 'linux/arm64'}

    def docker(self, args):
        self.commands.append(args)
        if args[0] == 'pull':
            role = next(role for role, image in self.receipt['images'].items() if image['reference'] == args[-1])
            self.assertEqual(args[1:3], ['--platform', self.platforms[role]])
            return ''
        if args[:2] == ['image', 'inspect']:
            return next(
                image['image_id'] for image in self.receipt['images'].values() if image['reference'] == args[-1]
            )
        if args[0] == 'create':
            role = 'receiver' if args[-1] == IDS['receiver'] else 'renderer'
            self.assertEqual(args[args.index('--platform') + 1], self.platforms[role])
            self.assertEqual(args[args.index('--network') + 1], 'none')
            self.assertIn('--read-only', args)
            return 'a' * 64 if args[-1] == IDS['receiver'] else 'b' * 64
        if args[0] == 'cp':
            container, path = args[1].split(':')
            self.assertEqual(path, '/app/.')
            shutil.copytree(self.fixture / self.containers[container], args[2], dirs_exist_ok=True)
            return ''
        if args[0] == 'rm':
            self.assertIn(args[-1], self.containers)
            return ''
        self.fail('Unexpected Docker operation: ' + repr(args))

    def test_pull_uses_fixed_registry_digests_and_extracts_without_running_containers(self):
        with patch.object(release, 'docker', side_effect=self.docker):
            result = release.restore(self.release_path, self.manifest_path, self.output)
        self.assertEqual(result['candidate_manifest_sha256'], self.receipt['candidate_manifest_sha256'])
        self.assertEqual(result['source_commit'], SOURCE)
        self.assertEqual((self.output / candidate.MANIFEST_NAME).read_bytes(), self.raw)
        self.assertEqual(candidate.verify_bundle(self.output)['files'], self.manifest['files'])
        self.assertEqual([args[-1] for args in self.commands if args[0] == 'rm'], list(self.containers))
        self.assertFalse(list(self.root.glob('.restore-release-*')))
        self.assertFalse(any(args[0] in ('run', 'start', 'exec', 'rmi') for args in self.commands))

    def test_tags_other_registries_packages_and_wrong_identity_fail_before_docker(self):
        changes = [
            ('reference', 'ghcr.io/example/shirasu-receiver:latest'),
            ('reference', 'example.test/example/shirasu-receiver@sha256:' + '4' * 64),
            ('reference', 'ghcr.io/another/shirasu-receiver@sha256:' + '4' * 64),
            ('reference', 'ghcr.io/example/shirasu-images@sha256:' + '4' * 64),
            ('reference', 'ghcr.io/example/shirasu-receiver@sha256:' + '4' * 64 + ':tag'),
            ('image_id', 'sha256:short'),
        ]
        for field, value in changes:
            with self.subTest(field=field, value=value):
                receipt = copy.deepcopy(self.receipt)
                receipt['images']['receiver'][field] = value
                with self.assertRaises(ValueError):
                    release.validate_receipt(receipt, self.raw)
        for key, value in [
            ('schema_version', True),
            ('version', 'v6'),
            ('source_commit', 'f' * 40),
            ('candidate_manifest_sha256', '0' * 64),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                release.validate_receipt(dict(self.receipt, **{key: value}), self.raw)
        for field, value in [('repository', '../other'), ('id', 123), ('attempt', '0')]:
            changed = copy.deepcopy(self.receipt)
            changed['run'][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                release.validate_receipt(changed, self.raw)

    def retain(self, schema):
        """Make the fixture hold exactly the files (and profile) of a retained schema."""
        retained = candidate._names(schema_version=schema)
        for name in set(self.manifest['files']) - retained:
            (self.fixture / name).unlink(missing_ok=True)
        # A current-only folder (such as images/assets) is not in the old release.
        for path in sorted(self.fixture.rglob('*'), reverse=True):
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
        # Earlier runs may have removed files that this schema retains.
        for name in retained:
            path = self.fixture / name
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(('fixture ' + name).encode())
            if name.endswith(('/image_versions.py', '/shirasu/images/versions.py')):
                path.write_text(candidate.candidate_profile(schema))
        return retained

    def test_retained_candidate_schemas_restore_without_adding_current_modules(self):
        # Schemas 8 to 5 first: the older schemas leave files they do not retain.
        for schema in (8, 7, 6, 5, 1, 2, 3):
            with self.subTest(schema=schema):
                retained = self.retain(schema)
                manifest = {
                    **self.manifest,
                    'schema_version': schema,
                    'files': {
                        name: hashlib.sha256((self.fixture / name).read_bytes()).hexdigest()
                        for name in sorted(retained)
                    },
                }
                raw = (json.dumps(manifest, sort_keys=True, indent=2) + '\n').encode()
                self.manifest_path.write_bytes(raw)
                self.receipt['candidate_manifest_sha256'] = hashlib.sha256(raw).hexdigest()
                self.release_path.write_text(json.dumps(self.receipt))
                output = self.root / ('retained-' + str(schema))
                with patch.object(release, 'docker', side_effect=self.docker):
                    release.restore(self.release_path, self.manifest_path, output)
                self.assertEqual((output / candidate.MANIFEST_NAME).read_bytes(), raw)
                self.assertEqual(candidate.verify_bundle(output)['files'], manifest['files'])
                if schema == 8:
                    # images-v5-r11, as published: no module added after it.
                    self.assertEqual(paths_sha256(manifest['files']), PUBLISHED_PATHS_SHA256[8])
                    self.assertFalse((output / 'images/image_service/render_v7.py').exists())
                    self.assertTrue((output / 'receiver/shirasu/reports/marine.py').exists())
                    continue
                if schema == 7:
                    # images-v5-r10, as published: no module added after it.
                    self.assertEqual(paths_sha256(manifest['files']), PUBLISHED_PATHS_SHA256[7])
                    self.assertFalse((output / 'receiver/shirasu/reports/marine.py').exists())
                    self.assertTrue((output / 'receiver/shirasu/channel.py').exists())
                    continue
                if schema == 6:
                    # images-v5-r9, as published: no module added after it.
                    self.assertEqual(paths_sha256(manifest['files']), PUBLISHED_PATHS_SHA256[6])
                    self.assertFalse((output / 'receiver/shirasu/channel.py').exists())
                    self.assertTrue((output / 'receiver/shirasu/status_event.py').exists())
                    continue
                if schema == 5:
                    # images-v5-r8, as published: no module added after it.
                    self.assertEqual(paths_sha256(manifest['files']), PUBLISHED_PATHS_SHA256[5])
                    self.assertFalse((output / 'receiver/shirasu/status_event.py').exists())
                    self.assertTrue((output / 'receiver/shirasu/configuration.py').exists())
                    continue
                if schema == 3:
                    self.assertEqual(paths_sha256(manifest['files']), PUBLISHED_PATHS_SHA256[3])
                    self.assertTrue((output / 'images/vercel.json').exists())
                    continue
                for package in ('images', 'receiver'):
                    self.assertFalse((output / package / 'shirasu/reports/publication.py').exists())

    def test_dirty_source_or_mismatched_manifest_cannot_be_restored(self):
        manifest = copy.deepcopy(self.manifest)
        manifest['source']['working_tree'] = True
        raw = json.dumps(manifest).encode()
        changed = dict(self.receipt, candidate_manifest_sha256=hashlib.sha256(raw).hexdigest())
        with self.assertRaisesRegex(ValueError, 'clean source commit'):
            release.validate_receipt(changed, raw)
        with self.assertRaisesRegex(ValueError, 'digest differs'):
            release.validate_receipt(self.receipt, self.raw + b' ')
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            release.read_json(b'{"schema_version":1,"schema_version":1}')

    def test_revision_receipt_keeps_renderer_version_and_requires_receiver_platform(self):
        receipt = dict(self.receipt, schema_version=2, release_tag='images-v5-r1', platform='linux/arm64')
        self.assertEqual(release.validate_receipt(receipt, self.raw), self.manifest)
        for platform in (None, '', 'linux/amd64'):
            with self.subTest(platform=platform), self.assertRaisesRegex(ValueError, 'platform'):
                release.validate_receipt(dict(receipt, platform=platform), self.raw)

    def test_old_receipts_keep_arm64_renderers_and_new_ones_name_amd64(self):
        with patch.object(release, 'docker', side_effect=self.docker):
            release.restore(self.release_path, self.manifest_path, self.output)
        renderer = self.receipt['images']['renderer']['reference']
        self.assertIn(['pull', '--platform', 'linux/arm64', renderer], self.commands)
        self.platforms = {'receiver': 'linux/arm64', 'renderer': 'linux/amd64'}
        self.release_path.write_text(json.dumps(dict(self.receipt, platforms=self.platforms)))
        with patch.object(release, 'docker', side_effect=self.docker):
            release.restore(self.release_path, self.manifest_path, self.root / 'restored-amd64')
        self.assertIn(['pull', '--platform', 'linux/amd64', renderer], self.commands)
        for platforms in ({'receiver': 'linux/amd64', 'renderer': 'linux/amd64'}, {}, None):
            with self.subTest(platforms=platforms), self.assertRaisesRegex(ValueError, 'image platforms'):
                release.validate_receipt(dict(self.receipt, platforms=platforms), self.raw)

    def test_wrong_pulled_image_id_fails_without_creating_a_container(self):
        with patch.object(release, 'docker', side_effect=['', 'sha256:' + '9' * 64]) as docker:
            with self.assertRaisesRegex(ValueError, 'image ID differs'):
                release.restore(self.release_path, self.manifest_path, self.output)
        self.assertEqual(docker.call_count, 2)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.root.glob('.restore-release-*')))

    def test_copy_failure_removes_only_the_created_container_and_partial_directory(self):
        def fail_copy(args):
            if args[0] == 'cp':
                raise ValueError('copy failed')
            return self.docker(args)

        with patch.object(release, 'docker', side_effect=fail_copy):
            with self.assertRaisesRegex(ValueError, 'copy failed'):
                release.restore(self.release_path, self.manifest_path, self.output)
        self.assertEqual(self.commands[-1], ['rm', '--volumes', 'a' * 64])
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.root.glob('.restore-release-*')))

    def test_changed_extracted_file_is_rejected_by_the_real_candidate_verifier(self):
        (self.fixture / 'receiver/shirasu/service.py').write_text('wrong contents')
        with patch.object(release, 'docker', side_effect=self.docker):
            with self.assertRaisesRegex(ValueError, 'hash differs'):
                release.restore(self.release_path, self.manifest_path, self.output)
        self.assertEqual(len([args for args in self.commands if args[0] == 'rm']), 2)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.root.glob('.restore-release-*')))

    def test_existing_or_linked_destinations_and_metadata_are_rejected(self):
        self.output.mkdir()
        marker = self.output / 'keep'
        marker.write_text('preserve')
        with patch.object(release, 'docker') as docker:
            with self.assertRaisesRegex(ValueError, 'already exists'):
                release.restore(self.release_path, self.manifest_path, self.output)
            self.assertEqual(marker.read_text(), 'preserve')
            link = self.root / 'linked'
            link.symlink_to(self.root / 'missing')
            with self.assertRaises(ValueError):
                release.restore(self.release_path, self.manifest_path, link)
            linked_metadata = self.root / 'linked-manifest'
            linked_metadata.symlink_to(self.manifest_path)
            with self.assertRaises(ValueError):
                release.restore(self.release_path, linked_metadata, self.root / 'unused')
            docker.assert_not_called()

    def test_destination_created_during_restore_is_not_replaced(self):
        original = release.verify_bundle

        def race(directory):
            verified = original(directory)
            self.output.mkdir()
            (self.output / 'keep').write_text('another operation')
            return verified

        with (
            patch.object(release, 'docker', side_effect=self.docker),
            patch.object(release, 'verify_bundle', side_effect=race),
        ):
            with self.assertRaisesRegex(ValueError, 'now exists'):
                release.restore(self.release_path, self.manifest_path, self.output)
        self.assertEqual((self.output / 'keep').read_text(), 'another operation')
        self.assertFalse(list(self.root.glob('.restore-release-*')))

    def test_docker_failures_do_not_dump_credentials_or_arbitrary_output(self):
        process = subprocess.CompletedProcess([], 1, 'private output', 'private output')
        with patch.object(release.subprocess, 'run', return_value=process):
            with self.assertRaises(ValueError) as error:
                release.docker(['pull', 'example'])
        self.assertNotIn('private output', str(error.exception))


if __name__ == '__main__':
    unittest.main()
