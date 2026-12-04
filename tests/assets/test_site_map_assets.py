"""The site's map data uses the receiver's v1 area codes; site/tests/map.test.mjs checks the files."""

import json
from pathlib import Path
import tempfile
import unittest

from shirasu.reports import tags
from tools.assets import prepare_site_map as builder


ROOT = Path(__file__).resolve().parents[2]


def feature(code, name='x'):
    return {'type': 'Feature', 'properties': {'code': code, 'name': name, 'anchor': [0, 0]}, 'geometry': None}


class SiteMapCodeTests(unittest.TestCase):
    def test_codes_are_written_as_the_receiver_writes_them(self):
        self.assertEqual(builder.CODE_WIDTHS, tags.CODE_WIDTHS)
        cases = (
            ('city', '120200', '0120200'),
            ('city', '4321400', '4321400'),
            ('weather', '11000', '011000'),
            ('flood', '010175000100', '010175000100'),
            ('pref', '1', '1'),
            ('eew', '57', '57'),
            ('marine', '1010', '1010'),
        )
        for system, raw, expected in cases:
            with self.subTest(system=system, raw=raw):
                self.assertEqual(builder.code_text(system, raw), expected)
                self.assertEqual(builder.code_text(system, raw), tags.code_text(system, int(raw)))
        for system, raw in (('city', '12345678'), ('weather', '1100000'), ('eew', '5a'), ('eew', ''), ('city', '-1')):
            with self.subTest(system=system, raw=raw), self.assertRaises(ValueError):
                builder.code_text(system, raw)

    def test_normalizing_counts_padded_codes_and_keeps_only_code_and_name(self):
        features, padded = builder.normalize([feature('11000', '宗谷地方'), feature('130010')], 'weather')
        self.assertEqual(padded, 1)
        self.assertEqual(
            [f['properties'] for f in features],
            [{'code': '011000', 'name': '宗谷地方'}, {'code': '130010', 'name': 'x'}],
        )

    def test_codes_that_collide_after_normalizing_are_an_error(self):
        with self.assertRaises(ValueError):
            builder.normalize([feature('11000'), feature('011000')], 'weather')
        # Municipalities and wards share the city system: one code for both is an error too.
        seen = {}
        builder.normalize([feature('110000')], 'city', seen=seen)
        with self.assertRaises(ValueError):
            builder.normalize([feature('0110000')], 'city', seen=seen)

    def test_wide_areas_need_members_of_the_layer(self):
        codes = {'012010', '012020'}
        self.assertEqual(
            builder.normalize_groups({'12000': [12010, 12020]}, 'weather', codes), {'012000': ['012010', '012020']}
        )
        for groups in ({'12000': [12030]}, {'12000': []}):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                builder.normalize_groups(groups, 'weather', codes)

    def test_installing_replaces_only_the_previous_generated_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staged, output = root / 'staged', root / 'out'
            (staged / 'city').mkdir(parents=True)
            for name in ('base.json', 'city/01.json', 'manifest.json'):
                (staged / name).write_text('new ' + name, encoding='utf-8')
            # A directory that is not map data is never touched.
            output.mkdir()
            (output / 'keep.txt').write_text('mine', encoding='utf-8')
            with self.assertRaises(SystemExit):
                builder._install(staged, output)
            self.assertEqual(sorted(p.name for p in output.iterdir()), ['keep.txt'])
            # Previous map data: the files its manifest lists go, anything else stays.
            (output / 'city').mkdir()
            for name in ('flood.json', 'city/02.json'):
                (output / name).write_text('old', encoding='utf-8')
            (output / 'manifest.json').write_text(
                json.dumps({'files': {'flood.json': {}, 'city/02.json': {}}}), encoding='utf-8'
            )
            builder._install(staged, output)
            files = sorted(p.relative_to(output).as_posix() for p in output.rglob('*') if p.is_file())
            self.assertEqual(files, ['base.json', 'city/01.json', 'keep.txt', 'manifest.json'])
            self.assertEqual((output / 'base.json').read_text(encoding='utf-8'), 'new base.json')
            # A manifest naming a file outside the output is refused.
            (output / 'manifest.json').write_text(json.dumps({'files': {'../x.json': {}}}), encoding='utf-8')
            with self.assertRaises(SystemExit):
                builder._install(staged, output)
            self.assertTrue((output / 'keep.txt').exists())

    def test_new_files_never_overwrite_unlisted_files_or_leave_the_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staged, output, elsewhere = root / 'staged', root / 'out', root / 'elsewhere'
            (staged / 'city').mkdir(parents=True)
            for name in ('base.json', 'city/01.json', 'manifest.json'):
                (staged / name).write_text('new ' + name, encoding='utf-8')
            output.mkdir()
            (output / 'manifest.json').write_text(json.dumps({'files': {'old.json': {}}}), encoding='utf-8')
            (output / 'old.json').write_text('old', encoding='utf-8')
            # base.json is not in the previous manifest: someone else's file of the same name stays.
            (output / 'base.json').write_text('mine', encoding='utf-8')
            with self.assertRaises(SystemExit):
                builder._install(staged, output)
            self.assertEqual((output / 'base.json').read_text(encoding='utf-8'), 'mine')
            self.assertTrue((output / 'old.json').exists(), 'nothing is removed before every path is checked')
            (output / 'base.json').unlink()
            # A linked parent folder would write outside the output.
            elsewhere.mkdir()
            (output / 'city').symlink_to(elsewhere, target_is_directory=True)
            with self.assertRaises(SystemExit):
                builder._install(staged, output)
            self.assertEqual(list(elsewhere.iterdir()), [])
            self.assertTrue((output / 'old.json').exists())
            (output / 'city').unlink()
            # A linked output is refused too.
            link = root / 'link'
            link.symlink_to(output, target_is_directory=True)
            with self.assertRaises(SystemExit):
                builder._install(staged, link)
            builder._install(staged, output)
            files = sorted(p.relative_to(output).as_posix() for p in output.rglob('*') if p.is_file())
            self.assertEqual(files, ['base.json', 'city/01.json', 'manifest.json'])

    def test_the_committed_data_distributes_the_flood_rivers(self):
        manifest = json.loads((ROOT / 'site/map/manifest.json').read_text(encoding='utf-8'))
        self.assertIs(manifest['settings']['flood'], True)
        self.assertIn('flood.json', manifest['files'])
        self.assertIn('vendor/jma/preview/flood.geojson.zlib', manifest['sources'])
        self.assertTrue((ROOT / 'site/map/flood.json').is_file())

    def test_the_committed_data_was_made_from_the_vendored_sources(self):
        manifest = json.loads((ROOT / 'site/map/manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['mapshaper'], builder.MAPSHAPER)
        for path, digest in manifest['sources'].items():
            with self.subTest(path=path):
                self.assertEqual(builder._sha256(ROOT / path), digest)
        self.assertEqual(
            manifest['padded_codes'],
            {
                'prefectures': 0,
                'eew': 0,
                'weather': 22,
                'marine': 0,
                'tsunami': 0,
                'flood': 0,
                'municipalities': 478,
                'wards': 15,
            },
        )


if __name__ == '__main__':
    unittest.main()
