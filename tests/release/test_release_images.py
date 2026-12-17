"""Release verification rejects stale artifacts, changed inputs and false PNG evidence."""

import base64
import builtins
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

from shirasu.images.protocol import make_path
from tools.release import check_release_images as check


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
NMEA = '$QZQSM,55,C6AF89A820000324000050400548C5E2C000000003DFF8001C00001185443FC*05'
ENTRIES = ((NMEA, 1794092400123),)
TEXT = '公開受信ログの検証用本文。\n---\nNMEA: ' + NMEA


def signed_id(event):
    content = [0, event['pubkey'], event['created_at'], event['kind'], event['tags'], event['content']]
    event['id'] = hashlib.sha256(json.dumps(content, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return event


def post():
    url = check.ORIGIN + make_path(ENTRIES, check.KEY_ID, check.KEY, version='v4')
    alt = '検証用の代替テキスト。'
    content = url + '\n\n' + TEXT
    event = signed_id(
        {
            'pubkey': 'a' * 64,
            'sig': 'b' * 128,
            'created_at': 1,
            'kind': 1,
            'tags': [['imeta', 'url ' + url, 'm image/png', 'alt ' + alt]],
            'content': content,
        }
    )
    return {
        'case': 'weather',
        'number': 1,
        'kind': 'single',
        'text': TEXT,
        'records': [list(row) for row in ENTRIES],
        'record_indexes': [0],
        'image_record_indexes': [0],
        'event': event,
        'url': url,
        'alt': alt,
    }


def export():
    return {
        'schema_version': 1,
        'candidate_version': 'v5',
        'rollback_version': 'v4',
        'bundle_manifest_sha256': 'a' * 64,
        'case_count': 1,
        'post_count': 1,
        'posts': [post()],
        'transition_posts': [],
    }


def png_response(data=PNG):
    return {
        'status': '200 OK',
        'body': data,
        'headers': {
            'content-type': 'image/png',
            'content-length': str(len(data)),
            'x-content-type-options': 'nosniff',
            'etag': '"' + hashlib.sha256(data).hexdigest() + '"',
            'cache-control': 'public, max-age=31536000, immutable',
        },
    }


MACHINE = [
    ['shirasu', '1'],
    ['L', 'shirasu.type'],
    ['l', 'marine', 'shirasu.type'],
    ['L', 'shirasu.flag'],
    ['l', 'issued', 'shirasu.flag'],
    ['L', 'shirasu.area'],
    ['l', 'marine:1030', 'shirasu.area'],
    ['area', 'marine', '20', '1030'],
    ['qzqsm', 'dcr', '14', '3', '0', 'a' * 64],
    ['issued', '1790195700'],
]


class ShownTagTests(unittest.TestCase):
    shown = [['t', 'qzss'], ['imeta', 'url u', 'm image/png', 'alt a']]

    def test_a_new_receiver_must_sign_v1_machine_tags_after_the_shown_ones(self):
        shown = self.shown
        self.assertEqual(check.shown_tags(shown + MACHINE, machine=True), shown)
        # Missing machine tags (a known report) or anything else after them fails the comparison.
        self.assertIsNone(check.shown_tags(shown, machine=True))
        self.assertFalse(check.machine_tags_v1([]))
        for tags in (
            [*shown, ['x', '1']],
            [*shown, *MACHINE, ['t', 'extra']],
            [*shown, *MACHINE[1:]],
            MACHINE + shown,
        ):
            with self.subTest(tags=tags):
                self.assertIsNone(check.shown_tags(tags, machine=True))

    def test_an_older_receiver_signs_no_extra_tag(self):
        shown = self.shown
        self.assertEqual(check.shown_tags(shown, machine=False), shown)
        self.assertEqual(check.shown_tags(None, machine=False), [])
        self.assertEqual(check.shown_tags(shown + MACHINE, machine=False), shown + MACHINE)

    def test_v1_machine_tags(self):
        self.assertTrue(check.machine_tags_v1(MACHINE))
        bad = {
            'version': [['shirasu', '2'], *MACHINE[1:]],
            'no type': [MACHINE[0], *MACHINE[3:]],
            'two types': [*MACHINE[:3], ['l', 'eew', 'shirasu.type'], *MACHINE[3:]],
            'no state': [*MACHINE[:3], *MACHINE[5:]],
            'no key': MACHINE[:-2] + MACHINE[-1:],
            'bad key': [*MACHINE[:-2], ['qzqsm', 'dcr', '14', '3', '0', 'K' * 64], MACHINE[-1]],
            'label outside its group': [*MACHINE, ['l', 'marine:1050', 'shirasu.area']],
            'namespace twice': [*MACHINE, ['L', 'shirasu.area'], ['l', 'marine:1050', 'shirasu.area']],
            'empty namespace': [*MACHINE, ['L', 'ISO-3166-2']],
            'unknown namespace': [*MACHINE, ['L', 'other'], ['l', 'x', 'other']],
            'hashtag': [*MACHINE, ['t', 'qzss']],
            'number': [*MACHINE, ['issued', 1]],
            'long label': [*MACHINE[:6], ['l', 'x' * 256, 'shirasu.area'], *MACHINE[7:]],
            'too many': MACHINE + [['g', 'xn']] * 191,
            'too large': [*MACHINE, ['area', 'x', 'y', 'z' * 16384]],
            'empty tag': [*MACHINE, []],
        }
        for name, tags in bad.items():
            with self.subTest(name=name):
                self.assertFalse(check.machine_tags_v1(tags))

    def test_the_export_and_candidate_must_agree_about_machine_tags(self):
        with_tags = {'files': {check.MACHINE_TAGS_FILE: 'x'}}
        self.assertTrue(check.export_machine_tags({'machine_tags_format': '1'}, with_tags))
        self.assertFalse(check.export_machine_tags({}, {'files': {}}))
        self.assertTrue(check.export_machine_tags({'machine_tags_format': '1'}))
        for exported, manifest in (({}, with_tags), ({'machine_tags_format': '1'}, {'files': {}})):
            with self.subTest(exported=exported), self.assertRaises(ValueError):
                check.export_machine_tags(exported, manifest)
        with self.assertRaises(ValueError):
            check.export_machine_tags({'machine_tags_format': '2'})


class V7CheckTests(unittest.TestCase):
    """v7 may differ from v6 on marine images only, and must differ there."""

    def run_check(self, digests):
        """Run _check_v7 over one v6 post per case; ``digests`` maps each case to its (v6, v7) image."""
        v6 = {
            'posts': [
                {
                    'case': case,
                    'number': 1,
                    'url': check.ORIGIN + '/v6/' + case,
                    'image': {'sha256': before, 'path': f'images/v6-{case}-01.png'},
                }
                for case, (before, _) in digests.items()
            ]
        }
        protocol = ModuleType('protocol')
        protocol.parse_path = lambda path, keys: path.rsplit('/', 1)[1]
        protocol.make_path = lambda case, key_id, key, version: f'/{version}/{case}'
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(check, '_request', lambda app, path: {'body': digests[path.rsplit('/', 1)[1]][1].encode()}),
            patch.object(check, '_png_response', lambda response, size: {'sha256': response['body'].decode()}),
            patch('builtins.print'),
        ):
            return check._check_v7(None, protocol, v6, Path(folder) / 'images')

    def test_only_the_changed_marine_image_is_written(self):
        with patch.object(Path, 'write_bytes', autospec=True) as write:
            result = self.run_check({'marine': ('a', 'b'), 'weather': ('c', 'c')})
        self.assertEqual([call.args[0].name for call in write.call_args_list], ['v7-marine-01.png'])
        self.assertEqual(
            [(row['case'], row['image']['changed'], row['image']['path']) for row in result['posts']],
            [('marine', True, 'images/v7-marine-01.png'), ('weather', False, 'images/v6-weather-01.png')],
        )
        self.assertEqual(result['distinct_images'], 2)

    def test_a_changed_non_marine_image_or_an_unchanged_marine_one_fails(self):
        for digests in ({'marine': ('a', 'b'), 'weather': ('c', 'd')}, {'marine': ('a', 'a'), 'weather': ('c', 'c')}):
            with (
                self.subTest(digests=digests),
                patch.object(Path, 'write_bytes'),
                self.assertRaisesRegex(ValueError, 'marine images only'),
            ):
                self.run_check(digests)
        check.marine_only(['marine'])
        for cases in ([], ['marine', 'weather']):
            with self.subTest(cases=cases), self.assertRaises(ValueError):
                check.marine_only(cases)


class ReleaseImageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='shirasu-http-release-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def save(self, value):
        path = self.root / 'input.json'
        path.write_text(json.dumps(value, ensure_ascii=False))
        return path

    def test_same_event_url_body_alt_and_original_input_are_required_together(self):
        from shirasu.images import protocol as image_protocol

        row = post()
        path = check._attachment(row, image_protocol, machine=False, entries=ENTRIES, text=TEXT, version='v4')
        self.assertEqual(check.ORIGIN + path, row['url'])
        mutations = []
        wrong = deepcopy(row)
        wrong['alt'] += ' changed'
        mutations.append((wrong, ENTRIES, TEXT, 'v4'))
        wrong = deepcopy(row)
        wrong['event']['content'] += ' changed'
        mutations.append((wrong, ENTRIES, TEXT, 'v4'))
        wrong = deepcopy(row)
        wrong['event']['tags'][0][1] = 'url ' + row['url'] + '?x=1'
        signed_id(wrong['event'])
        mutations.append((wrong, ENTRIES, TEXT, 'v4'))
        wrong = deepcopy(row)
        wrong['url'] = wrong['url'].replace('images.example.test', 'example.org')
        mutations.append((wrong, ENTRIES, TEXT, 'v4'))
        mutations.append((row, ((NMEA, ENTRIES[0][1] + 1),), TEXT, 'v4'))
        mutations.append((row, ENTRIES, TEXT + ' changed', 'v4'))
        mutations.append((row, ENTRIES, TEXT, 'v3'))
        for value, entries, text, version in mutations:
            with self.subTest(version=version, alt=value['alt']), self.assertRaises(ValueError):
                check._attachment(value, image_protocol, machine=False, entries=entries, text=text, version=version)

    def test_text_only_events_cannot_sneak_in_an_image_or_old_alt(self):
        from shirasu.images import protocol as image_protocol

        row = post()
        row.update(url=None, alt=None)
        row['event'].update(content=TEXT, tags=[])
        signed_id(row['event'])
        self.assertIsNone(check._attachment(row, image_protocol, machine=False, entries=(), text=TEXT))
        for changes, entries in (({'alt': 'stale ALT'}, ()), ({}, ENTRIES)):
            with self.subTest(changes=changes, entries=entries), self.assertRaises(ValueError):
                check._attachment({**row, **changes}, image_protocol, machine=False, entries=entries, text=TEXT)
        wrong = deepcopy(row)
        wrong['event']['tags'] = post()['event']['tags']
        signed_id(wrong['event'])
        with self.assertRaises(ValueError):
            check._attachment(wrong, image_protocol, machine=False, entries=(), text=TEXT)

    def test_footer_hashtags_match_signed_tags_exactly_for_image_and_text_only_exports(self):
        from shirasu.images import protocol as image_protocol

        text = TEXT.replace('\n---\n', '\n\n#QZSS #気象情報\n---\n')
        for image in (True, False):
            row = post()
            t_tags = [['t', 'qzss'], ['t', '気象情報']]
            metadata = row['event']['tags'] if image else []
            entries = ENTRIES if image else ()
            row['text'] = text
            row['event'].update(content=row['url'] + '\n\n' + text if image else text, tags=t_tags + metadata)
            if not image:
                row.update(url=None, alt=None)
            signed_id(row['event'])
            check._attachment(row, image_protocol, machine=False, entries=entries, text=text)
            for tags in (
                metadata,
                t_tags[:1] + metadata,
                t_tags + [['t', '津波']] + metadata,
                list(reversed(t_tags)) + metadata,
                t_tags + t_tags + metadata,
            ):
                wrong = deepcopy(row)
                wrong['event']['tags'] = tags
                signed_id(wrong['event'])
                with self.subTest(image=image, tags=tags), self.assertRaises(ValueError):
                    check._attachment(wrong, image_protocol, machine=False, entries=entries, text=text)

    def test_old_untagged_exports_do_not_import_new_footer_module_or_accept_added_tags(self):
        from shirasu.images import protocol as image_protocol

        original_import = builtins.__import__

        def guarded(name, *args, **kwargs):
            if name == 'shirasu.reports.publication':
                raise AssertionError('An old untagged export must not load the new parser')
            return original_import(name, *args, **kwargs)

        row = post()
        with patch('builtins.__import__', side_effect=guarded):
            check._attachment(row, image_protocol, machine=False, entries=ENTRIES, text=TEXT)
            row['event']['tags'].insert(0, ['t', 'qzss'])
            signed_id(row['event'])
            with self.assertRaises(ValueError):
                check._attachment(row, image_protocol, machine=False, entries=ENTRIES, text=TEXT)

    def test_archived_attachment_position_remains_valid_without_rewriting_signed_content(self):
        from shirasu.images import protocol as image_protocol

        row = post()
        row['event']['content'] = TEXT.replace('\n---\n', '\n\n' + row['url'] + '\n---\n')
        signed_id(row['event'])
        original = deepcopy(row)
        for text in (TEXT, None):
            with self.subTest(text=text):
                check._attachment(row, image_protocol, machine=False, entries=ENTRIES, text=text, version='v4')
        self.assertEqual(row, original)

    def test_current_transition_requires_a_single_url_at_a_known_position(self):
        from shirasu.images import protocol as image_protocol

        row = post()
        check._attachment(row, image_protocol, machine=False, entries=ENTRIES)
        for content in (
            TEXT + '\n\n' + row['url'],
            row['url'] + '\n' + TEXT,
            row['event']['content'] + '\n\n' + row['url'],
        ):
            changed = deepcopy(row)
            changed['event']['content'] = content
            signed_id(changed['event'])
            with self.subTest(content=content), self.assertRaises(ValueError):
                check._attachment(changed, image_protocol, machine=False, entries=ENTRIES)

    def test_export_rejects_different_bundle_provenance_or_dropped_nmea(self):
        value = export()
        path = self.save(value)
        result, digest = check._export(path, manifest={'manifest_sha256': 'a' * 64})
        self.assertEqual(result, value)
        self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())
        with self.assertRaisesRegex(ValueError, 'another candidate'):
            check._export(path, manifest={'manifest_sha256': 'b' * 64})
        for field, replacement in (
            ('record_indexes', [False]),
            ('record_indexes', [1]),
            ('record_indexes', [0, 0]),
            ('image_record_indexes', [1]),
            ('number', 2),
            ('text', '本文だけ'),
        ):
            wrong = deepcopy(value)
            wrong['posts'][0][field] = replacement
            with self.subTest(field=field, value=replacement), self.assertRaises(ValueError):
                check._export(self.save(wrong))
        for field in ('case_count', 'post_count'):
            wrong = deepcopy(value)
            wrong[field] += 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                check._export(self.save(wrong))

    def test_json_duplicate_keys_and_linked_inputs_are_rejected(self):
        path = self.root / 'input.json'
        path.write_text('{"schema_version":1,"schema_version":2}')
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            check._read_json(path)
        path.write_text('{"number":NaN}')
        with self.assertRaisesRegex(ValueError, 'Nonfinite'):
            check._read_json(path)
        path.write_text('{}')
        link = self.root / 'link.json'
        link.symlink_to(path)
        with self.assertRaises(ValueError):
            check._read_json(link)

    def test_runtime_origin_rejects_a_checkout_module_even_if_the_file_name_matches(self):
        artifact, checkout = self.root / 'artifact', self.root / 'checkout'
        artifact.mkdir()
        checkout.mkdir()
        module = ModuleType('image_service.app')
        module.__file__ = str(checkout / 'app.py')
        with self.assertRaisesRegex(ValueError, 'outside the isolated artifact'):
            check._origin(module, artifact)
        module.__file__ = str(artifact / 'app.py')
        check._origin(module, artifact)
        link = artifact / 'leak.py'
        link.symlink_to(checkout / 'app.py')
        module.__file__ = str(link)
        with self.assertRaises(ValueError):
            check._origin(module, artifact)

    def test_png_content_and_all_cache_headers_are_validated(self):
        result = check._png_response(png_response(), (1, 1))
        self.assertEqual(result['bytes'], len(PNG))
        for data in (PNG[:-1], PNG + b'extra', b'not PNG', PNG[:40] + b'bad' + PNG[43:]):
            with self.subTest(data_length=len(data)), self.assertRaises(ValueError):
                check._png_response(png_response(data), (1, 1))
        with self.assertRaisesRegex(ValueError, 'dimensions'):
            check._png_response(png_response(), (1920, 1080))
        for name in png_response()['headers']:
            response = png_response()
            response['headers'][name] = 'wrong'
            with self.subTest(header=name), self.assertRaises(ValueError):
                check._png_response(response, (1, 1))

    def test_output_refuses_existing_file_and_existing_png_directory_before_rendering(self):
        output = self.root / 'result.json'
        self.assertEqual(check._fresh_output(output), (output, self.root / 'result-images'))
        output.write_text('preserve')
        with self.assertRaises(ValueError):
            check._fresh_output(output)
        self.assertEqual(output.read_text(), 'preserve')
        output.unlink()
        (self.root / 'result-images').mkdir()
        with self.assertRaises(ValueError):
            check._fresh_output(output)
        link = self.root / 'linked.json'
        link.symlink_to(self.root / 'absent')
        with self.assertRaises(ValueError):
            check._fresh_output(link)

    def test_legacy_comparison_cannot_pass_when_png_or_old_signed_url_changes(self):
        from shirasu.images import protocol as image_protocol

        records = []
        image = check._png_response(png_response(), (1, 1))
        for version, case in check.LEGACY_CASES:
            records.append(
                {
                    'version': version,
                    'case': case,
                    'entries': [list(row) for row in ENTRIES],
                    'url': check.ORIGIN + make_path(ENTRIES, check.KEY_ID, check.KEY, version=version),
                    **image,
                }
            )
        baseline = {'schema_version': 1, 'mode': 'legacy', 'receiver_export_sha256': 'e' * 64, 'records': records}
        # The response is independently checked; replace only the fixed pixel
        # dimensions here so no actual map renderer is needed by this unit test.
        with (
            patch.object(check, '_request', return_value=png_response()),
            patch.object(check, '_png_response', return_value=image),
            patch('builtins.print'),
        ):
            result = check._compare_legacy(self.save(baseline), 'e' * 64, image_protocol, object())
            self.assertEqual(len(result['records']), 5)
            wrong = deepcopy(baseline)
            wrong['records'][0]['sha256'] = 'f' * 64
            with self.assertRaisesRegex(ValueError, 'Old PNG'):
                check._compare_legacy(self.save(wrong), 'e' * 64, image_protocol, object())
            wrong = deepcopy(baseline)
            wrong['records'][0]['url'] += '?changed=1'
            with self.assertRaisesRegex(ValueError, 'Old signed URL'):
                check._compare_legacy(self.save(wrong), 'e' * 64, image_protocol, object())
            with self.assertRaisesRegex(ValueError, 'mismatched receiver export'):
                check._compare_legacy(self.save(baseline), 'f' * 64, image_protocol, object())


if __name__ == '__main__':
    unittest.main()
