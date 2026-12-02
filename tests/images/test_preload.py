"""The server preloads every cached map loader, and /healthz reflects it."""

import ast
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from image_service import preload


ROOT = Path(__file__).resolve().parents[2]
ALL = ('image_service.render', 'image_service.render_v2', 'image_service.render_v3',
       'image_service.render_v4', 'image_service.render_preview')
# Cached functions that are not whole-asset loaders: checksum checks (cheap,
# and /healthz calls them) and per-region polygons derived from a catalogue.
NOT_LOADERS = {('image_service.preview_scale', '_polygon')}


def cached_functions():
    for path in sorted((ROOT / 'image_service').glob('*.py')):
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.FunctionDef) and node.name != 'verify_assets' and any(
                    'lru_cache' in ast.unparse(decorator) for decorator in node.decorator_list):
                yield 'image_service.' + path.stem, node.name


class PreloadTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(preload._ready.set)
        self.addCleanup(setattr, preload, '_failed', False)

    def test_every_cached_map_loader_is_preloaded(self):
        loaded = {(module, function) for module, function, _ in preload.loaders(ALL)}
        expected = set(cached_functions()) - NOT_LOADERS
        self.assertTrue(expected)
        self.assertEqual(loaded, expected)

    def test_each_generation_loads_its_fallbacks_once(self):
        v1 = preload.loaders(('image_service.render',))
        self.assertEqual(v1, (('image_service.render', '_land', ()),))
        v4 = preload.loaders(('image_service.render_v4',))
        self.assertEqual(v4[0], v1[0])
        self.assertIn(('image_service.region_map', '_layer', ('marine',)), v4)
        self.assertIn(('image_service.map_v3', '_groups', ('eew',)), v4)
        self.assertNotIn(('image_service.preview_scale', '_catalogue', ()), v4)
        everything = preload.loaders(ALL)
        self.assertEqual(len(everything), len(set(everything)))
        self.assertEqual(preload.loaders(reversed(ALL)), everything)

    def test_status_is_ready_without_a_server_preload(self):
        self.assertEqual(preload.status(), 'ready')

    def test_status_follows_the_background_preload(self):
        release = threading.Event()
        with patch.object(preload, 'preload', side_effect=lambda modules: release.wait(10)) as run:
            thread = preload.start(['image_service.render'])
            self.assertEqual(preload.status(), 'loading')
            release.set()
            thread.join(10)
        run.assert_called_once_with(('image_service.render',))
        self.assertEqual(preload.status(), 'ready')

    def test_a_failed_preload_stays_unavailable(self):
        with patch.object(preload, 'preload', side_effect=RuntimeError('asset')):
            preload.start(['image_service.render']).join(10)
        self.assertEqual(preload.status(), 'failed')

    def test_preload_takes_the_render_lock_for_each_loader(self):
        calls = []
        lock = threading.RLock()

        class Lock:
            def __enter__(self):
                calls.append('acquire')
                return lock.__enter__()

            def __exit__(self, *exc):
                calls.append('release')
                return lock.__exit__(*exc)

        fake = type('Module', (), {'_LOCK': Lock(), 'load': staticmethod(lambda *a: calls.append(('load', a)))})
        with (patch.object(preload, 'import_module', return_value=fake),
              patch.object(preload, 'loaders', return_value=(('m', 'load', ()), ('m', 'load', ('x',)))),
              patch.object(preload.gc, 'collect', side_effect=lambda: calls.append('collect')),
              patch.object(preload.gc, 'freeze', side_effect=lambda: calls.append('freeze')),
              patch.object(preload, '_malloc_trim', side_effect=lambda pad: calls.append(('trim', pad)))):
            preload.preload(['m'])
        self.assertEqual(calls, ['acquire', ('load', ()), 'release', 'acquire', ('load', ('x',)), 'release',
                                 # The loaded data leaves the collector's work between renders.
                                 'acquire', 'collect', 'freeze', 'release', ('trim', 0)])

    def test_release_memory_collects_cycles_and_trims_the_heap(self):
        calls = []
        with (patch.object(preload.gc, 'collect', side_effect=lambda: calls.append('collect')),
              patch.object(preload, '_malloc_trim', side_effect=lambda pad: calls.append(('trim', pad)))):
            preload.release_memory()
        self.assertEqual(calls, ['collect', ('trim', 0)])
        with (patch.object(preload.gc, 'collect', side_effect=lambda: calls.append('collect')),
              patch.object(preload, '_malloc_trim', None)):
            preload.release_memory()
        self.assertEqual(calls, ['collect', ('trim', 0), 'collect'])
        # While the server preloads, a collection would walk all loaded data.
        preload._ready.clear()
        with patch.object(preload.gc, 'collect', side_effect=lambda: calls.append('collect')):
            preload.release_memory()
        self.assertEqual(calls, ['collect', ('trim', 0), 'collect'])


if __name__ == '__main__':
    unittest.main()
