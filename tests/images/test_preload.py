"""The server preloads every cached map loader, and /healthz reflects it."""

import ast
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from image_service import preload


ROOT = Path(__file__).resolve().parents[2]
ALL = (
    'image_service.render',
    'image_service.render_v2',
    'image_service.render_v3',
    'image_service.render_v4',
    'image_service.render_preview',
    'image_service.render_v6',
    'image_service.render_v7',
)
# Cached functions that are not whole-asset loaders: checksum checks (cheap,
# and /healthz calls them) and per-region polygons derived from a catalogue.
NOT_LOADERS = {('image_service.preview_scale', '_polygon')}


def cached_functions():
    for path in sorted((ROOT / 'image_service').glob('*.py')):
        for node in ast.parse(path.read_text()).body:
            if (
                isinstance(node, ast.FunctionDef)
                and node.name != 'verify_assets'
                and any('lru_cache' in ast.unparse(decorator) for decorator in node.decorator_list)
            ):
                yield 'image_service.' + path.stem, node.name


class PreloadTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(preload._ready.set)
        self.addCleanup(setattr, preload, '_failed', False)
        # Other tests may call the app on this thread and leave its mark.
        preload.note_render(False)
        self.addCleanup(preload.note_render, False)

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
        with (
            patch.object(preload, 'import_module', return_value=fake),
            patch.object(preload, 'loaders', return_value=(('m', 'load', ()), ('m', 'load', ('x',)))),
            patch.object(preload.gc, 'collect', side_effect=lambda: calls.append('collect')),
            patch.object(preload.gc, 'freeze', side_effect=lambda: calls.append('freeze')),
            patch.object(preload, '_malloc_trim', side_effect=lambda pad: calls.append(('trim', pad))),
        ):
            preload.preload(['m'])
        self.assertEqual(
            calls,
            [
                'acquire',
                ('load', ()),
                'release',
                'acquire',
                ('load', ('x',)),
                'release',
                # The loaded data leaves the collector's work between renders.
                'acquire',
                'collect',
                'freeze',
                'release',
                ('trim', 0),
            ],
        )

    def test_release_memory_collects_cycles_and_trims_the_heap(self):
        calls = []
        with (
            patch.object(preload.gc, 'collect', side_effect=lambda: calls.append('collect')),
            patch.object(preload, '_malloc_trim', side_effect=lambda pad: calls.append(('trim', pad))),
        ):
            preload.release_memory()
        self.assertEqual(calls, ['collect', ('trim', 0)])
        with (
            patch.object(preload.gc, 'collect', side_effect=lambda: calls.append('collect')),
            patch.object(preload, '_malloc_trim', None),
        ):
            preload.release_memory()
        self.assertEqual(calls, ['collect', ('trim', 0), 'collect'])
        # While the server preloads, a collection would walk all loaded data.
        preload._ready.clear()
        with patch.object(preload.gc, 'collect', side_effect=lambda: calls.append('collect')):
            preload.release_memory()
        self.assertEqual(calls, ['collect', ('trim', 0), 'collect'])

    def test_memory_is_released_only_after_a_request_that_drew(self):
        with patch.object(preload, 'release_memory') as release:
            preload.release_after_request()  # e.g. /healthz or a refused URL
            release.assert_not_called()
            preload.note_render()
            preload.release_after_request()
            release.assert_called_once_with()
            preload.release_after_request()  # the mark belongs to one request
            release.assert_called_once_with()
            preload.note_render()
            preload.note_render(False)  # a refused bundle
            preload.release_after_request()
            release.assert_called_once_with()
            # Each request thread has its own mark.
            preload.note_render()
            other = threading.Thread(target=preload.release_after_request)
            other.start()
            other.join()
            release.assert_called_once_with()
            preload.release_after_request()
            self.assertEqual(release.call_count, 2)

    def test_a_render_during_the_preload_waits_for_one_loader_not_all(self):
        lock = threading.RLock()
        order, entered, release_first = [], threading.Event(), threading.Event()

        def first():
            entered.set()
            release_first.wait(10)
            order.append('loader 1')

        fake = type(
            'Module',
            (),
            {'_LOCK': lock, 'first': staticmethod(first), 'second': staticmethod(lambda: order.append('loader 2'))},
        )
        with (
            patch.object(preload, 'import_module', return_value=fake),
            patch.object(preload, 'loaders', return_value=(('m', 'first', ()), ('m', 'second', ()))),
            patch.object(preload.gc, 'freeze'),
            patch.object(preload, '_malloc_trim', None),
        ):
            loading = threading.Thread(target=preload.preload, args=(['m'],))
            loading.start()
            self.assertTrue(entered.wait(10))

            def render():
                with lock:
                    order.append('render')

            request = threading.Thread(target=render)
            request.start()
            release_first.set()
            request.join(10)
            loading.join(10)
        # The request may run between loaders; it never runs inside one.
        self.assertEqual(order[0], 'loader 1')
        self.assertCountEqual(order, ['loader 1', 'loader 2', 'render'])

    def test_server_memory_settings(self):
        calls, cache = [], type('Cache', (), {'max_bytes': 32 * 1024 * 1024})()
        module = type('Module', (), {'_CACHE': cache})
        with (
            patch.object(preload, '_mallopt', side_effect=lambda *args: calls.append(args)),
            patch.object(preload, 'import_module', return_value=module) as imported,
        ):
            preload.limit_memory()
        self.assertEqual(calls, [(-8, 1)])  # M_ARENA_MAX: one arena
        imported.assert_called_once_with('image_service.preview_geometry_cache')
        self.assertEqual(cache.max_bytes, 8 * 1024 * 1024)
        # Not glibc, or a package without v5: nothing else to set.
        with (
            patch.object(preload, '_mallopt', None),
            patch.object(preload, 'import_module', side_effect=ModuleNotFoundError('v5')),
        ):
            preload.limit_memory()

    def test_a_failed_preload_is_reported_without_request_data(self):
        with (
            patch.object(preload, 'preload', side_effect=RuntimeError('Renderer assets do not match')),
            patch('sys.stderr') as stderr,
        ):
            preload.start(['image_service.render']).join(10)
        written = ''.join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn('Image map data failed to load: RuntimeError: Renderer assets do not match', written)


if __name__ == '__main__':
    unittest.main()
