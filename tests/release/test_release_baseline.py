"""Legacy reference export stays allowlisted and rejects changed rendering code."""

import ast
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from tools.release import prepare_release_baseline as baseline


class ReleaseBaselineTests(unittest.TestCase):
    def test_module_relocation_preserves_import_bindings_and_behavior(self):
        old = b'import image_protocol\nfrom image_versions import SUPPORTED_VERSIONS\ndef parse():\n    return image_protocol.parse_path(SUPPORTED_VERSIONS)\n'
        new = b'from shirasu.images import protocol as image_protocol\nfrom shirasu.images.versions import SUPPORTED_VERSIONS\ndef parse():\n    return image_protocol.parse_path(SUPPORTED_VERSIONS)\n'
        self.assertEqual(baseline._logic(old), baseline._logic(new))
        for changed in (
            new.replace(b'as image_protocol', b'as protocol'),
            new.replace(b'parse_path(SUPPORTED_VERSIONS)', b'parse_path(())'),
            new.replace(b'shirasu.images.versions', b'shirasu.images.protocol'),
        ):
            with self.subTest(changed=changed):
                self.assertNotEqual(baseline._logic(old), baseline._logic(changed))

    def test_export_reads_only_committed_allowlist_without_executing_old_builder(self):
        blobs = {
            'tools/release/prepare_image_service.py': b"FILES = ('image_protocol.py', 'image_service/render.py', 'licenses/pyserial-3.5-LICENSE.txt')\nraise RuntimeError('never execute')\n",
            'image_protocol.py': b'SUPPORTED_VERSIONS = ("v1",)\n',
            'image_service/render.py': b'# renderer\n',
            'image_service/requirements.txt': b'# locked requirements\n',
            'licenses/pyserial-3.5-LICENSE.txt': b'upstream license fixture\n',
        }
        reads = []

        def git(*args):
            if args[0] == 'rev-parse':
                return b'a' * 40 + b'\n'
            if args[0] == 'ls-tree':
                return b'100644 blob abc\tfile\n'
            name = args[1].split(':', 1)[1]
            reads.append(name)
            return blobs[name]

        with tempfile.TemporaryDirectory() as directory, patch.object(baseline, '_git', side_effect=git):
            output = Path(directory) / 'legacy'
            baseline.prepare(output)
            self.assertEqual(set(reads), set(blobs))
            self.assertEqual((output / 'image_service/render.py').read_bytes(), blobs['image_service/render.py'])
            self.assertEqual(
                (output / 'licenses/pyserial-3.5-LICENSE.txt').read_bytes(), blobs['licenses/pyserial-3.5-LICENSE.txt']
            )
            self.assertFalse((output / 'config.py').exists())
            with self.assertRaises(FileExistsError):
                baseline.prepare(output)

    def test_source_comparison_allows_only_registry_extraction(self):
        old = b'SUPPORTED_VERSIONS = ("v1", "v2", "v3", "v4")\ndef parse():\n    return 1\n'
        new = b'from shirasu.images.versions import SUPPORTED_VERSIONS\ndef parse():\n    return 1\n'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy, candidate = root / 'legacy', root / 'candidate'
            legacy.mkdir()
            candidate.mkdir()
            (legacy / 'image_protocol.py').write_bytes(old)
            (candidate / 'image_protocol.py').write_bytes(new)
            (legacy / baseline.MANIFEST).write_text(
                json.dumps(
                    {
                        'schema_version': 1,
                        'commit': 'a' * 40,
                        'files': {'image_protocol.py': hashlib.sha256(old).hexdigest()},
                    }
                )
            )
            result = baseline.compare_sources(legacy, candidate)
            self.assertEqual(result['profile_changes_verified'], ['image_protocol.py'])
            (candidate / 'image_protocol.py').write_bytes(new.replace(b'return 1', b'return 2'))
            with self.assertRaisesRegex(ValueError, 'changed'):
                baseline.compare_sources(legacy, candidate)
            result = baseline.compare_sources(legacy, candidate, allow_routing_changes=True)
            self.assertEqual(result['routing_changes_require_runtime_checks'], ['image_protocol.py'])
            self.assertEqual(result['profile_changes_verified'], [])
            # The opt-in never relaxes renderer or asset byte checks.
            renderer = 'image_service/render.py'
            for folder, content in ((legacy, b'original'), (candidate, b'changed')):
                (folder / 'image_service').mkdir()
                (folder / renderer).write_bytes(content)
            manifest = json.loads((legacy / baseline.MANIFEST).read_text())
            manifest['files'][renderer] = hashlib.sha256(b'original').hexdigest()
            (legacy / baseline.MANIFEST).write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, 'Frozen renderer'):
                baseline.compare_sources(legacy, candidate, allow_routing_changes=True)
            (candidate / renderer).write_bytes(b'original')
            (candidate / 'image_protocol.py').write_bytes(new)
            (legacy / 'image_protocol.py').write_bytes(b'changed reference')
            with self.assertRaisesRegex(ValueError, 'modified'):
                baseline.compare_sources(legacy, candidate)

    def test_revised_renderers_are_pinned_to_the_checkout(self):
        root = Path(__file__).resolve().parents[2]
        for name, digest in baseline.REVISED_RENDERERS.items():
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((root / name).read_bytes()).hexdigest(), digest)

    def test_only_the_listed_renderer_revision_is_accepted(self):
        renderer = 'image_service/render.py'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy, candidate = root / 'legacy', root / 'candidate'
            for folder in (legacy / 'image_service', candidate / 'image_service'):
                folder.mkdir(parents=True)
            (legacy / renderer).write_bytes(b'REVISION = 0\n')
            (legacy / baseline.MANIFEST).write_text(
                json.dumps(
                    {
                        'schema_version': 1,
                        'commit': 'a' * 40,
                        'files': {renderer: hashlib.sha256(b'REVISION = 0\n').hexdigest()},
                    }
                )
            )
            (candidate / renderer).write_bytes(b'REVISION = 1\n')
            pinned = {renderer: hashlib.sha256(b'REVISION = 1\n').hexdigest()}
            with patch.dict(baseline.REVISED_RENDERERS, pinned, clear=True):
                for routing in (False, True):
                    result = baseline.compare_sources(legacy, candidate, allow_routing_changes=routing)
                    self.assertEqual(result['revised_renderers_require_byte_checks'], [renderer])
                    self.assertEqual(result['unchanged_files'], [])
                # Any other revision of a frozen renderer still fails, with or without opt-ins.
                (candidate / renderer).write_bytes(b'REVISION = 2\n')
                for routing in (False, True):
                    with self.assertRaisesRegex(ValueError, 'Frozen renderer'):
                        baseline.compare_sources(legacy, candidate, allow_routing_changes=routing)
            # Without the list entry, the same revision is an ordinary frozen change.
            (candidate / renderer).write_bytes(b'REVISION = 1\n')
            with self.assertRaisesRegex(ValueError, 'Frozen renderer'):
                baseline.compare_sources(legacy, candidate, allow_routing_changes=True)

    def test_unsafe_allowlist_and_symlinks_are_rejected(self):
        for value in (
            '../config.py',
            'config.py',
            '/image_protocol.py',
            'image_service/../config.py',
            'licenses/other.txt',
            'licenses/../config.py',
        ):
            self.assertFalse(baseline._allowed(value))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                if args[0] == 'rev-parse':
                    return b'a' * 40
                if args[0] == 'show':
                    return b"FILES = ('image_protocol.py',)"
                return b'120000 blob abc\timage_protocol.py'

            with patch.object(baseline, '_git', side_effect=git), self.assertRaises(ValueError):
                baseline.prepare(root / 'legacy')
            self.assertFalse((root / 'legacy').exists())


ROOT = Path(__file__).resolve().parents[2]
# The .py files of the 43e0fa4 public allowlist (prepare_release_baseline --ref 43e0fa4).
PUBLISHED_SOURCES = frozenset(
    {
        'image_protocol.py',
        'image_service/__init__.py',
        'image_service/__main__.py',
        'image_service/app.py',
        'image_service/eew_map.py',
        'image_service/map_base_v3.py',
        'image_service/map_v3.py',
        'image_service/map_v4.py',
        'image_service/marine_regions.py',
        'image_service/region_map.py',
        'image_service/regional_reports.py',
        'image_service/render.py',
        'image_service/render_v2.py',
        'image_service/render_v3.py',
        'image_service/render_v4.py',
        'image_service/volcano_map.py',
        'image_service/weather_map.py',
        'image_service/weather_map_v4.py',
    }
)


class FormatExclusionTests(unittest.TestCase):
    """ruff format must never touch a source the release check compares with 43e0fa4."""

    def setUp(self):
        with (ROOT / 'pyproject.toml').open('rb') as file:
            self.ruff = tomllib.load(file)['tool']['ruff']

    def test_format_excludes_exactly_the_frozen_published_sources(self):
        excluded = set(self.ruff['format']['exclude'])
        routing = baseline.PROFILE_FILES | baseline.SERVER_FILES
        self.assertEqual(excluded, set(PUBLISHED_SOURCES - routing))
        self.assertLessEqual(set(baseline.REVISED_RENDERERS), excluded)
        self.assertTrue(self.ruff['force-exclude'])
        # The lint exemption covers the same renderers (the package docstring is not linted away).
        frozen_lint = {name for name, codes in self.ruff['lint']['per-file-ignores'].items() if codes == ['ALL']}
        self.assertEqual(frozen_lint, excluded - {'image_service/__init__.py'})

    def test_published_sources_match_the_43e0fa4_allowlist(self):
        try:
            source = subprocess.run(
                ['git', '-C', str(ROOT), 'show', '43e0fa4:scripts/prepare_image_service.py'],
                check=True,
                capture_output=True,
                timeout=30,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            self.skipTest('43e0fa4 is not in this checkout')
        tree = ast.parse(source)
        [files] = [
            node.value
            for node in tree.body
            if isinstance(node, ast.Assign) and any(getattr(target, 'id', None) == 'FILES' for target in node.targets)
        ]
        self.assertEqual({name for name in ast.literal_eval(files) if name.endswith('.py')}, PUBLISHED_SOURCES)


if __name__ == '__main__':
    unittest.main()
