"""Edges of the image service's WSGI app that the renderer tests do not reach.

Renderers are replaced with small modules, so this needs no drawing libraries.
"""

import hashlib
import importlib
import json
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from shirasu.images import protocol


app_module = importlib.import_module('image_service.app')
NMEA = '$QZQSM,55,C6AF89A820000324000050400548C5E2C000000003DFF8001C00001185443FC*05'
RECORDS = ((NMEA, 1794092400123),)
KEY = bytes(range(32))
PNG = b'\x89PNG\r\n\x1a\nsynthetic output'


class ImageAppTests(unittest.TestCase):
    def setUp(self):
        self.renderer = ModuleType('image_service.app_test_renderer')
        self.renderer.render = Mock(return_value=SimpleNamespace(png=PNG))
        self.renderer.verify_assets = Mock(return_value=True)
        self.enterContext(patch.dict(sys.modules, {self.renderer.__name__: self.renderer}))
        self.enterContext(patch.object(app_module, 'RENDERERS', {'v1': self.renderer.__name__}))
        self.enterContext(patch.object(app_module, 'WEBP_VERSIONS', ()))
        self.enterContext(patch.dict('os.environ', {'SHIRASU_IMAGE_KEYS': json.dumps({'k1': KEY.hex()})}))
        self.path = protocol.make_path(RECORDS, 'k1', KEY, version='v1')
        self.etag = '"' + hashlib.sha256(PNG).hexdigest() + '"'
        self.addCleanup(app_module.preload.note_render, False)

    def request(self, path, **environ):
        response = {}

        def start_response(status, headers):
            response.update(status=status, headers=dict(headers), calls=response.get('calls', 0) + 1)

        environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': path, 'QUERY_STRING': '', **environ}
        response['body'] = b''.join(app_module.app(environ, start_response))
        self.assertEqual(response['calls'], 1)
        return response

    def assert_error(self, response, status):
        self.assertEqual(response['status'], status)
        self.assertEqual(response['headers']['Cache-Control'], 'no-store')
        self.assertEqual(response['headers']['Content-Type'], 'text/plain; charset=utf-8')
        self.assertNotIn('ETag', response['headers'])

    def test_missing_method_and_path_default_to_a_get_of_nothing(self):
        response = {}
        body = app_module.app({}, lambda status, headers: response.update(status=status))
        self.assertEqual(response['status'], '404 Not Found')
        self.assertEqual(b''.join(body), b'not found\n')

    def test_path_length_limit_is_checked_before_routing(self):
        too_long = '/v1/' + 'a' * (protocol.MAX_PATH_LENGTH - 3)
        self.assertEqual(len(too_long), protocol.MAX_PATH_LENGTH + 1)
        self.assert_error(self.request(too_long), '414 URI Too Long')
        at_limit = too_long[:-1]
        # At the limit the path is routed, then refused only for its signature.
        self.assert_error(self.request(at_limit), '403 Forbidden')
        self.renderer.render.assert_not_called()

    def test_missing_or_invalid_keys_make_the_service_unavailable(self):
        for value in (None, '', '{', '{}', json.dumps({'k1': 'short'})):
            with self.subTest(value=value):
                environ = {} if value is None else {'SHIRASU_IMAGE_KEYS': value}
                with patch.dict('os.environ', environ, clear=True):
                    for path in (self.path, '/healthz'):
                        response = self.request(path)
                        self.assert_error(response, '503 Service Unavailable')
                        self.assertEqual(response['body'], b'image service is not configured\n')
        self.renderer.render.assert_not_called()
        self.renderer.verify_assets.assert_not_called()

    def test_unknown_routes_are_not_found_before_keys_are_read(self):
        with patch.object(app_module, 'load_keys', side_effect=AssertionError('keys read')):
            for path in ('/', '/healthz/', '/v1', '/v9/k1/x.png', '/metrics'):
                with self.subTest(path=path):
                    self.assert_error(self.request(path), '404 Not Found')

    def test_signed_url_for_another_key_is_forbidden(self):
        other = protocol.make_path(RECORDS, 'k1', bytes(32), version='v1')
        response = self.request(other)
        self.assert_error(response, '403 Forbidden')
        self.assertEqual(response['body'], b'invalid image URL\n')
        missing_key = protocol.make_path(RECORDS, 'k2', KEY, version='v1')
        self.assert_error(self.request(missing_key), '403 Forbidden')
        self.renderer.render.assert_not_called()

    def test_only_the_exact_current_etag_is_not_modified(self):
        self.assertEqual(self.request(self.path, HTTP_IF_NONE_MATCH=self.etag)['status'], '304 Not Modified')
        for value in ('"' + '0' * 64 + '"', 'W/' + self.etag, self.etag + ', "other"', '*',
                      self.etag.strip('"')):
            with self.subTest(value=value):
                response = self.request(self.path, HTTP_IF_NONE_MATCH=value)
                self.assertEqual(response['status'], '200 OK')
                self.assertEqual(response['body'], PNG)
                self.assertEqual(response['headers']['ETag'], self.etag)

    def test_not_modified_carries_no_length_or_body_and_still_renders(self):
        response = self.request(self.path, HTTP_IF_NONE_MATCH=self.etag)
        self.assertEqual(response['body'], b'')
        self.assertNotIn('Content-Length', response['headers'])
        self.assertEqual(response['headers']['Content-Type'], 'image/png')
        self.assertIn('immutable', response['headers']['Cache-Control'])
        # The tag is the hash of the rendered bytes, so a conditional request renders too.
        self.renderer.render.assert_called_once_with(RECORDS)

    def test_errors_to_head_have_a_length_but_no_body(self):
        response = self.request('/missing', REQUEST_METHOD='HEAD')
        self.assertEqual(response['status'], '404 Not Found')
        self.assertEqual(response['body'], b'')
        self.assertEqual(response['headers']['Content-Length'], str(len(b'not found\n')))
        response = self.request(self.path, REQUEST_METHOD='PUT')
        self.assertEqual(response['headers']['Allow'], 'GET, HEAD')

    def test_bad_report_values_are_client_errors_and_other_failures_are_hidden(self):
        for error, status in ((ValueError('private nmea'), '400 Bad Request'),
                              (OverflowError('private date'), '400 Bad Request'),
                              (MemoryError('private'), '503 Service Unavailable'),
                              (KeyError('private'), '503 Service Unavailable')):
            with self.subTest(error=type(error).__name__):
                self.renderer.render.side_effect = error
                response = self.request(self.path)
                self.assert_error(response, status)
                self.assertNotIn(b'private', response['body'])

    def test_unimportable_renderer_is_unavailable_for_images_and_health(self):
        with patch.object(app_module, 'RENDERERS', {'v1': 'image_service.does_not_exist'}):
            self.assert_error(self.request(self.path), '503 Service Unavailable')
            response = self.request('/healthz')
            self.assert_error(response, '503 Service Unavailable')
            self.assertEqual(response['body'], b'renderer is unavailable\n')

    def test_health_is_plain_uncached_text(self):
        response = self.request('/healthz')
        self.assertEqual((response['status'], response['body']), ('200 OK', b'ok\n'))
        self.assertEqual(response['headers'], {'Content-Length': '3', 'Content-Type': 'text/plain',
                                               'Cache-Control': 'no-store'})
        head = self.request('/healthz', REQUEST_METHOD='HEAD')
        self.assertEqual((head['status'], head['body'], head['headers']), ('200 OK', b'', response['headers']))

    def test_only_image_requests_that_drew_mark_memory_for_release(self):
        def marks(path, **environ):
            with patch.object(app_module.preload, 'note_render') as note:
                self.request(path, **environ)
            return [call.args for call in note.call_args_list]
        self.assertEqual(marks('/healthz'), [])
        self.assertEqual(marks(self.path[:-3] + 'AAA'), [])  # 403 before any renderer
        self.assertEqual(marks(self.path), [()])
        self.renderer.render.side_effect = ValueError('bad bundle')
        self.assertEqual(marks(self.path), [(), (False,)])
        self.renderer.render.side_effect = RuntimeError('broken')
        self.assertEqual(marks(self.path), [()])

    def test_health_waits_for_the_preload_while_images_are_still_served(self):
        with patch.object(app_module.preload, 'status', return_value='loading'):
            response = self.request('/healthz')
            self.assert_error(response, '503 Service Unavailable')
            self.assertEqual(response['body'], b'renderer is loading map data\n')
            self.assertEqual(response['headers']['Retry-After'], '10')
            self.renderer.verify_assets.assert_not_called()
            self.assertEqual(self.request(self.path)['status'], '200 OK')
        with patch.object(app_module.preload, 'status', return_value='failed'):
            response = self.request('/healthz')
            self.assert_error(response, '503 Service Unavailable')
            self.assertEqual(response['body'], b'renderer is unavailable\n')


if __name__ == '__main__':
    unittest.main()
