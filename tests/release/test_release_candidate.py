"""Candidate artifacts are explicit snapshots, isolated from normal releases."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.release import prepare_image_service as images
from tools.release import prepare_release_candidate as candidate


ROOT = Path(__file__).resolve().parents[2]
SOURCE = {'commit': 'a' * 40, 'working_tree': True}
# SHA-256 of the sorted, newline-joined file paths in published candidate
# manifests: flat schema 1 from images-v5-r1/r2, schema 3 from images-v5-r3 to r6,
# schema 4 from images-v5-r7, schema 5 from images-v5-r8, schema 6 from images-v5-r9,
# schema 7 from images-v5-r10, schema 8 from images-v5-r11.
PUBLISHED_PATHS_SHA256 = {
    'flat': 'c14966a72d52e8008c2d425a55f4df011fca796184d2cdcb389a2d1da800dad2',
    3: '875c45e146ab1d2602ec2c0baa9e4136623dd548114fa1414b745ec35d7cc7a8',
    4: '8ae4987a31bf31b9a9828885d5bf8967f85f58c27705da2e8af0b78c63dc3948',
    5: 'e0f57b4c42009feaa3eee1b4b54221c95a2bcf59331d7c07f8fef9214b8b66e2',
    6: 'f3b0e54d5bf9723364f7aa1f1b0c1ce2fa9898a150c88763244ed6319ccac04d',
    7: '415cb07dd75fd848bf3eb0b42ae6a974e312e7db7115f22b44117f81d71acd07',
    8: '62ff4c312dc3315832d4b4f853942e24c3339d82559be6bf69a79be9b93a9a82',
}
# The generation profile of images-v5-r9 (schema 6), carried unchanged by r10 and r11 (schemas 7 and 8).
SCHEMA6_PROFILE_SHA256 = '7dc495fbd9a9bbc9ab1ccbcd290ecb144666e5bf840eab370c2a744cc749af5a'
# The generation profile of every published release (schemas 1 to 5).
PUBLISHED_PROFILE_SHA256 = '318bf4f070ca5e4eeb016592e1d7e5a7bde592c47b4e4e468d731474f448c305'


def paths_sha256(names):
    return hashlib.sha256('\n'.join(sorted(names)).encode()).hexdigest()


ENTRY = ('$QZQSM,55,C6AF89A820000324000050400548C5E2C000000003DFF8001C00001185443FC*05', 1794092400123)


class ReleaseCandidateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='shirasu-candidate-test-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source'
        self.output = self.root / 'candidate'
        names = {
            *images.FILES,
            *images.PREVIEW_FILES,
            *candidate.RECEIVER_FILES,
            'image_service/requirements.txt',
            'image_service/Dockerfile',
        }
        # Exercise the real protocol/profile/import boundary without repeatedly
        # copying large fonts or requiring any image dependencies. Asset bytes
        # are deliberate placeholders; actual rendering is checked separately.
        for name in names:
            destination = self.source / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(
                (ROOT / name).read_bytes() if name.endswith('.py') else ('fixture: ' + name + '\n').encode()
            )
        for name in ('config.py', '.env', 'state/signing-key.json', 'backups/database.sqlite3'):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('must never be packaged\n')
        self.enterContext(patch.object(candidate, 'ROOT', self.source))
        self.enterContext(patch.object(images, 'ROOT', self.source))
        self.enterContext(patch.object(candidate, '_source_info', return_value=SOURCE))

    def make(self):
        return candidate.prepare(self.output)

    def manifest(self):
        return json.loads((self.output / candidate.MANIFEST_NAME).read_text())

    def write_manifest(self, manifest):
        (self.output / candidate.MANIFEST_NAME).write_text(json.dumps(manifest))

    def isolated(self, package, code):
        result = subprocess.run(
            [sys.executable, '-I', '-B', '-c', 'import os, sys; sys.path.insert(0, os.getcwd());\n' + code],
            cwd=package,
            env={'PATH': os.environ.get('PATH', '')},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_exact_allowlist_and_manifest_cover_independent_packages_without_live_files(self):
        self.assertEqual(self.make(), self.output)
        result = candidate.verify_bundle(self.output)
        self.assertEqual(result['source'], SOURCE)
        self.assertEqual(
            (result['schema_version'], result['candidate_version'], result['rollback_version']), (9, 'v5', 'v4')
        )
        actual = {str(path.relative_to(self.output)) for path in self.output.rglob('*') if path.is_file()}
        self.assertEqual(actual, set(result['files']) | {candidate.MANIFEST_NAME})
        self.assertEqual(
            result['manifest_sha256'], hashlib.sha256((self.output / candidate.MANIFEST_NAME).read_bytes()).hexdigest()
        )
        for name, digest in result['files'].items():
            self.assertEqual(digest, hashlib.sha256((self.output / name).read_bytes()).hexdigest())
        for package in ('images', 'receiver'):
            self.assertEqual(
                (self.output / package / 'shirasu/images/versions.py').read_text(), candidate.CANDIDATE_PROFILE
            )
            for name in ('config.py', '.env', 'state', 'backups', '.git'):
                self.assertFalse((self.output / package / name).exists())
        self.assertFalse((self.output / 'receiver/image_service').exists())
        self.assertFalse((self.output / 'images/shirasu/service.py').exists())
        self.assertEqual(
            (self.output / 'receiver/requirements/receiver.txt').read_bytes(),
            (self.source / 'requirements/receiver.txt').read_bytes(),
        )
        self.assertEqual(
            (self.output / 'images/requirements.txt').read_bytes(),
            (self.source / 'image_service/requirements.txt').read_bytes(),
        )
        # The receiver package is the production image's /app: no test-only
        # files, but the build inputs a restored candidate must reproduce.
        self.assertFalse((self.output / 'receiver/requirements/test.txt').exists())
        self.assertFalse((self.output / 'receiver/tests').exists())
        for name in ('Dockerfile', '.dockerignore'):
            self.assertTrue((self.output / 'receiver' / name).is_file())

    def test_retained_schema_bundles_verify_without_rewriting_or_extending_them(self):
        for legacy, schema, count in (
            (True, 1, 121),
            (False, 1, 130),
            (False, 2, 136),
            (False, 3, 138),
            (False, 4, 135),
            (False, 5, 135),
        ):
            with self.subTest(flat=legacy, schema=schema):
                output = self.root / (('flat' if legacy else 'packaged') + str(schema))
                files = {}
                for name in sorted(candidate._names(legacy=legacy, schema_version=schema)):
                    target = output / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    content = (
                        candidate.SCHEMA5_PROFILE.encode()
                        if name.endswith(('/image_versions.py', '/shirasu/images/versions.py'))
                        else ('retained: ' + name).encode()
                    )
                    target.write_bytes(content)
                    files[name] = hashlib.sha256(content).hexdigest()
                self.assertEqual(len(files), count)
                published = PUBLISHED_PATHS_SHA256.get('flat' if legacy else schema)
                if published is not None:
                    self.assertEqual(paths_sha256(files), published)
                manifest = {
                    'schema_version': schema,
                    'candidate_version': 'v5',
                    'rollback_version': 'v4',
                    'source': SOURCE,
                    'files': files,
                }
                (output / candidate.MANIFEST_NAME).write_text(json.dumps(manifest))
                checked = candidate.verify_bundle(output)
                self.assertEqual(checked['files'], files)
                # New package inputs cannot change a historical allowlist.
                with (
                    patch.object(images, 'FILES', (*images.FILES, 'image_service/new.py')),
                    patch.object(candidate, 'RECEIVER_FILES', (*candidate.RECEIVER_FILES, 'shirasu/new.py')),
                ):
                    self.assertEqual(candidate.verify_bundle(output), checked)
                (output / 'receiver/unexpected.py').write_text('unexpected historical addition')
                with self.assertRaises(ValueError):
                    candidate.verify_bundle(output)

    def test_new_candidate_requires_license_and_notices_in_both_packages(self):
        names = ('LICENSE', 'licenses/README.md', 'licenses/ACKNOWLEDGEMENTS.txt')
        for name in names:
            (self.source / name).write_bytes((ROOT / name).read_bytes())
        self.make()
        manifest = self.manifest()
        for package in ('receiver', 'images'):
            for name in names:
                entry = package + '/' + name
                path = self.output / entry
                original = path.read_bytes()
                self.assertEqual(original, (ROOT / name).read_bytes())
                # Dropping both bytes and their manifest entry still fails:
                # Current candidates must never fall back to an unlicensed layout.
                path.unlink()
                altered = {**manifest, 'files': {k: v for k, v in manifest['files'].items() if k != entry}}
                self.write_manifest(altered)
                with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, 'allowlist'):
                    candidate.verify_bundle(self.output)
                path.write_bytes(original)
                self.write_manifest(manifest)
        missing = {package + '/' + name for package in ('receiver', 'images') for name in names}
        for entry in missing:
            (self.output / entry).unlink()
        self.write_manifest({**manifest, 'files': {k: v for k, v in manifest['files'].items() if k not in missing}})
        with self.assertRaisesRegex(ValueError, 'allowlist'):
            candidate.verify_bundle(self.output)
        for entry in missing:
            (self.output / entry).write_bytes((ROOT / entry.split('/', 1)[1]).read_bytes())
        self.write_manifest({**manifest, 'schema_version': 1})
        with self.assertRaisesRegex(ValueError, 'allowlist'):
            candidate.verify_bundle(self.output)

    def test_new_candidate_requires_shared_footer_module_in_both_packages(self):
        self.make()
        manifest = self.manifest()
        for package in ('images', 'receiver'):
            folder = self.output / package
            result = self.isolated(
                folder,
                """import builtins, json
original_import = builtins.__import__
def guarded(name, *args, **kwargs):
    if name.split('.')[0] in ('azarashi', 'nostr_sdk'):
        raise AssertionError('Footer inspection must not load receiver dependencies')
    return original_import(name, *args, **kwargs)
builtins.__import__ = guarded
from shirasu.reports.publication import message_hashtags, post_message
text = post_message('test', ['sample'], hashtags=('QZSS', '台風'))
print(json.dumps(message_hashtags(text)))
""",
            )
            self.assertEqual(result, ['qzss', '台風'])
            entry = package + '/shirasu/reports/publication.py'
            path = self.output / entry
            original = path.read_bytes()
            path.unlink()
            self.write_manifest({**manifest, 'files': {k: v for k, v in manifest['files'].items() if k != entry}})
            with self.subTest(package=package), self.assertRaisesRegex(ValueError, 'allowlist'):
                candidate.verify_bundle(self.output)
            path.write_bytes(original)
            self.write_manifest(manifest)

    def test_normal_package_stays_v1_to_v4_and_candidate_registers_v5_to_v7_in_both_artifacts(self):
        self.make()
        production = images.prepare(self.root / 'production')
        code = """import json
from shirasu.images import versions as image_versions, protocol as image_protocol
from image_service.app import RENDERERS
print(json.dumps({'versions': image_protocol.SUPPORTED_VERSIONS, 'routes': RENDERERS,
                  'candidate': image_versions.CANDIDATE_VERSION, 'default': image_protocol.VERSION,
                  'webp': image_versions.WEBP_VERSIONS,
                  'origin': image_versions.__file__}))
"""
        regular = self.isolated(production, code)
        future = self.isolated(self.output / 'images', code)
        self.assertEqual(regular['versions'], ['v1', 'v2', 'v3', 'v4'])
        self.assertIsNone(regular['candidate'])
        self.assertEqual(regular['webp'], [])
        self.assertEqual(future['webp'], ['v5', 'v6', 'v7'])
        self.assertEqual(future['versions'], ['v1', 'v2', 'v3', 'v4', 'v5', 'v6', 'v7'])
        self.assertEqual(future['routes']['v5'], 'image_service.render_preview')
        self.assertEqual(future['routes']['v6'], 'image_service.render_v6')
        self.assertEqual(future['routes']['v7'], 'image_service.render_v7')
        self.assertEqual(future['candidate'], 'v5')
        for version in regular['versions']:
            self.assertEqual(regular['routes'][version], future['routes'][version])
        self.assertEqual((regular['default'], future['default']), ('v1', 'v1'))
        self.assertEqual(Path(future['origin']), self.output / 'images/shirasu/images/versions.py')
        receiver = self.isolated(
            self.output / 'receiver',
            """import json
from shirasu.images.publication import ImagePublisher
from shirasu.images.protocol import parse_path
from urllib.parse import urlsplit
entries = """
            + repr((ENTRY,))
            + """
key = bytes(range(32))
publishers = [ImagePublisher('https://images.example.test', 'test', key, version=v)
              for v in ('v1', 'v2', 'v3', 'v4', 'v5', 'v6', 'v7')]
assert all(parse_path(urlsplit(p.url(entries)).path, {'test': key}) == entries for p in publishers)
webp = ImagePublisher('https://images.example.test', 'test', key, version='v5', encoding='w1')
assert parse_path(urlsplit(webp.url(entries)).path, {'test': key}) == entries
assert webp.url(entries).endswith('.w1.webp')
print(json.dumps({'topics': [p.supports_nankai_topic for p in publishers],
                  'webp_mime': webp.mime,
                  'latest': urlsplit(publishers[-1].url(entries)).path.split('/')[1]}))
""",
        )
        self.assertEqual(
            receiver,
            {'topics': [False, False, False, False, True, True, True], 'latest': 'v7', 'webp_mime': 'image/webp'},
        )
        self.assertEqual(
            (self.source / 'shirasu/images/versions.py').read_bytes(),
            (ROOT / 'shirasu/images/versions.py').read_bytes(),
        )
        candidate.verify_bundle(self.output)  # Isolated imports created no bytecode or mutable state.

    def test_v6_and_its_logo_are_packaged_and_published_releases_keep_their_profile(self):
        self.make()
        for name in ('image_service/render_v6.py', 'assets/brand/watermark-80.png'):
            self.assertIn('images/' + name, self.manifest()['files'])
            self.assertNotIn('receiver/' + name, self.manifest()['files'])
        self.assertEqual(hashlib.sha256(candidate.SCHEMA5_PROFILE.encode()).hexdigest(), PUBLISHED_PROFILE_SHA256)
        self.assertEqual(candidate.candidate_profile(5), candidate.SCHEMA5_PROFILE)
        self.assertEqual(candidate.candidate_profile(6), candidate.SCHEMA6_PROFILE)
        self.assertEqual(hashlib.sha256(candidate.candidate_profile(6).encode()).hexdigest(), SCHEMA6_PROFILE_SHA256)
        # A new bundle cannot pass with the old profile, which has no v6.
        for package in ('images', 'receiver'):
            (self.output / package / 'shirasu/images/versions.py').write_text(candidate.SCHEMA5_PROFILE)
        manifest = self.manifest()
        for package in ('images', 'receiver'):
            name = package + '/shirasu/images/versions.py'
            manifest['files'][name] = hashlib.sha256(candidate.SCHEMA5_PROFILE.encode()).hexdigest()
        self.write_manifest(manifest)
        with self.assertRaisesRegex(ValueError, 'profile'):
            candidate.verify_bundle(self.output)

    def test_both_images_include_the_complete_upstream_pyserial_license(self):
        # Exact v3.5 LICENSE.txt, upstream Git blob:
        # https://github.com/pyserial/pyserial/blob/v3.5/LICENSE.txt
        name = 'licenses/pyserial-3.5-LICENSE.txt'
        raw = (ROOT / name).read_bytes()
        self.assertEqual(
            hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest(),
            '8920d4ee89b8e7ad5ea54eb91d48e33473c3a9a1',
        )
        (self.source / name).write_bytes(raw)
        self.make()
        manifest = candidate.verify_bundle(self.output)
        for package in ('receiver', 'images'):
            path = package + '/' + name
            self.assertEqual((self.output / path).read_bytes(), raw)
            self.assertEqual(
                manifest['files'][path], 'f91cb9813de6a5b142b8f7f2dede630b5134160aedaeaf55f4d6a7e2593ca3f3'
            )

    def test_later_working_tree_edits_cannot_change_the_saved_artifact(self):
        self.make()
        before = candidate.verify_bundle(self.output)
        for name in ('image_service/render_preview.py', 'shirasu/images/publication.py', 'shirasu/images/versions.py'):
            with (self.source / name).open('a') as target:
                target.write('\n# Later working change\n')
        self.assertEqual(candidate.verify_bundle(self.output), before)

    def test_existing_destination_and_missing_sources_fail_before_partial_output(self):
        self.output.mkdir()
        with self.assertRaises(FileExistsError):
            self.make()
        self.assertEqual(list(self.output.iterdir()), [])
        self.output.rmdir()
        (self.source / 'image_service/assets/preview/flood.geojson.zlib').unlink()
        with self.assertRaisesRegex(ValueError, 'prepare_vendor_assets.py'):
            self.make()
        self.assertFalse(self.output.exists())

    def test_missing_published_asset_explains_offline_preparation(self):
        (self.source / 'image_service/assets/v1/land.geojson').unlink()
        with self.assertRaisesRegex(ValueError, 'prepare_vendor_assets.py'):
            self.make()
        self.assertFalse(self.output.exists())

    def test_source_symlinks_and_symlink_destination_are_rejected(self):
        source = self.source / 'shirasu/images/nankai.py'
        source.unlink()
        source.symlink_to(ROOT / 'shirasu/images/nankai.py')
        with self.assertRaisesRegex(ValueError, 'Linked source'):
            self.make()
        self.assertFalse(self.output.exists())
        self.output.symlink_to(self.root / 'nonexistent')
        with self.assertRaises(FileExistsError):
            self.make()

    def test_changed_missing_extra_and_linked_files_are_all_rejected(self):
        self.make()
        target = self.output / 'receiver/shirasu/service.py'
        original = target.read_bytes()
        target.write_bytes(original + b'\n# modified\n')
        with self.assertRaisesRegex(ValueError, 'hash differs'):
            candidate.verify_bundle(self.output)
        target.unlink()
        with self.assertRaisesRegex(ValueError, 'missing declared'):
            candidate.verify_bundle(self.output)
        target.symlink_to(self.source / 'shirasu/service.py')
        with self.assertRaisesRegex(ValueError, 'symbolic link'):
            candidate.verify_bundle(self.output)
        target.unlink()
        target.write_bytes(original)
        unexpected = self.output / 'receiver/.env'
        unexpected.write_text('unexpected')
        with self.assertRaisesRegex(ValueError, 'unexpected file'):
            candidate.verify_bundle(self.output)
        unexpected.unlink()
        unexpected.mkdir()
        with self.assertRaisesRegex(ValueError, 'unexpected directory'):
            candidate.verify_bundle(self.output)

    def test_manifest_cannot_add_paths_drop_required_files_or_forge_profile(self):
        self.make()
        original = self.manifest()
        for unsafe in ('../outside', '/absolute', 'images//bad', 'images/../bad', 'images/.'):
            with self.subTest(path=unsafe):
                altered = {**original, 'files': {**original['files'], unsafe: '0' * 64}}
                self.write_manifest(altered)
                with self.assertRaisesRegex(ValueError, 'unsafe file path'):
                    candidate.verify_bundle(self.output)
        files = dict(original['files'])
        del files['receiver/shirasu/service.py']
        self.write_manifest({**original, 'files': files})
        with self.assertRaisesRegex(ValueError, 'allowlist'):
            candidate.verify_bundle(self.output)
        target = self.output / 'receiver/shirasu/images/versions.py'
        target.write_text('NANKAI_TOPIC_VERSIONS = ()\n')
        original['files']['receiver/shirasu/images/versions.py'] = hashlib.sha256(target.read_bytes()).hexdigest()
        self.write_manifest(original)
        with self.assertRaisesRegex(ValueError, 'generation profile'):
            candidate.verify_bundle(self.output)

    def test_manifest_types_duplicate_keys_and_excess_size_fail_closed(self):
        self.make()
        original = self.manifest()
        for changed in (
            {'schema_version': True},
            {'schema_version': 10},
            {'schema_version': 8},
            {'schema_version': 7},
            {'schema_version': 6},
            {'schema_version': 5},
            {'schema_version': 4},
            {'candidate_version': 'v6'},
            {'rollback_version': 'v5'},
            {'files': []},
            {'source': {'commit': 'a' * 40, 'working_tree': 1}},
            {'source': {'commit': None, 'working_tree': False}},
            {'files': dict(original['files'], **{'receiver/shirasu/service.py': 'wrong'})},
        ):
            with self.subTest(changed=changed):
                self.write_manifest({**original, **changed})
                with self.assertRaises(ValueError):
                    candidate.verify_bundle(self.output)
        path = self.output / candidate.MANIFEST_NAME
        path.write_text('{"schema_version":1,"schema_version":1}')
        with self.assertRaisesRegex(ValueError, 'duplicate JSON'):
            candidate.verify_bundle(self.output)
        path.write_bytes(b' ' * (candidate.MAX_MANIFEST_BYTES + 1))
        with self.assertRaisesRegex(ValueError, 'size limit'):
            candidate.verify_bundle(self.output)

    def test_cli_can_prepare_then_verify_without_changing_files(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(candidate.main([str(self.output)]), 0)
        result = json.loads(output.getvalue())
        before = candidate.verify_bundle(self.output)
        self.assertEqual(result['manifest_sha256'], before['manifest_sha256'])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(candidate.main(['--verify', str(self.output)]), 0)
        self.assertEqual(candidate.verify_bundle(self.output), before)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(candidate.main([str(self.output)]), 1)


class ReceiverFilesTests(unittest.TestCase):
    def test_every_receiver_module_is_packaged(self):
        # A module left out imports in tests but not in the released image.
        modules = {path.relative_to(ROOT).as_posix() for path in (ROOT / 'shirasu').rglob('*.py')}
        self.assertEqual(modules - set(candidate.RECEIVER_FILES), set())

    def test_published_schema_6_keeps_its_files(self):
        # images-v5-r9, as published: the channel module came after it.
        self.assertEqual(paths_sha256(candidate._names(schema_version=6)), PUBLISHED_PATHS_SHA256[6])
        self.assertIn('receiver/shirasu/channel.py', candidate._names())
        self.assertNotIn('receiver/shirasu/channel.py', candidate._names(schema_version=6))
        # Frozen on their own: a later change to the current lists or profile leaves schema 6 as published.
        with (
            patch.object(candidate, 'RECEIVER_FILES', ('shirasu/later.py',)),
            patch.object(candidate.images, 'FILES', ('image_service/later.py',)),
            patch.object(candidate, 'CANDIDATE_PROFILE', 'changed'),
        ):
            self.assertEqual(paths_sha256(candidate._names(schema_version=6)), PUBLISHED_PATHS_SHA256[6])
            self.assertEqual(
                hashlib.sha256(candidate.candidate_profile(6).encode()).hexdigest(), SCHEMA6_PROFILE_SHA256
            )

    def test_published_schema_7_keeps_its_files(self):
        # images-v5-r10, as published: the marine collection module came after it.
        self.assertEqual(paths_sha256(candidate._names(schema_version=7)), PUBLISHED_PATHS_SHA256[7])
        self.assertIn('receiver/shirasu/reports/marine.py', candidate._names())
        self.assertNotIn('receiver/shirasu/reports/marine.py', candidate._names(schema_version=7))
        self.assertIn('receiver/shirasu/channel.py', candidate._names(schema_version=7))
        # Frozen on their own: a later change to the current lists or profile leaves schema 7 as published.
        with (
            patch.object(candidate, 'RECEIVER_FILES', ('shirasu/later.py',)),
            patch.object(candidate.images, 'FILES', ('image_service/later.py',)),
            patch.object(candidate, 'CANDIDATE_PROFILE', 'changed'),
        ):
            self.assertEqual(paths_sha256(candidate._names(schema_version=7)), PUBLISHED_PATHS_SHA256[7])
            self.assertEqual(
                hashlib.sha256(candidate.candidate_profile(7).encode()).hexdigest(), SCHEMA6_PROFILE_SHA256
            )

    def test_published_schema_8_keeps_its_files_and_v7_starts_schema_9(self):
        # images-v5-r11, as published: the image v7 modules came after it.
        self.assertEqual(paths_sha256(candidate._names(schema_version=8)), PUBLISHED_PATHS_SHA256[8])
        for name in ('render_v7.py', 'preview_marine_v7.py', 'marine_regions_v7.py'):
            self.assertIn('images/image_service/' + name, candidate._names())
            self.assertNotIn('images/image_service/' + name, candidate._names(schema_version=8))
        # Frozen on their own: a later change to the current lists or profile leaves schema 8 as published.
        with (
            patch.object(candidate, 'RECEIVER_FILES', ('shirasu/later.py',)),
            patch.object(candidate.images, 'FILES', ('image_service/later.py',)),
            patch.object(candidate, 'CANDIDATE_PROFILE', 'changed'),
        ):
            self.assertEqual(paths_sha256(candidate._names(schema_version=8)), PUBLISHED_PATHS_SHA256[8])
            self.assertEqual(
                hashlib.sha256(candidate.candidate_profile(8).encode()).hexdigest(), SCHEMA6_PROFILE_SHA256
            )


if __name__ == '__main__':
    unittest.main()
