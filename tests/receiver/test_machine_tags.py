"""Machine-readable tags from recorded broadcasts, their limits, and what they must never carry."""

from collections import Counter
from contextlib import ExitStack
import copy
from datetime import UTC, datetime, timedelta
from functools import reduce
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import azarashi
from azarashi.reports import dcr

from shirasu import service as main
from shirasu.outbox import report_key
from shirasu.reports import tags as machine
from shirasu.reports.tags import report_hashtags
from tests.posting_helpers import display_tags, hashtag_tags, machine_tags
from tests.qzqsm_samples import decode_reports, frames, manifest, reference_time
from tests.receiver import test_main as service_helpers


TYPES = {
    'EarthquakeEarlyWarning': 'eew',
    'Hypocenter': 'hypocenter',
    'SeismicIntensity': 'intensity',
    'NankaiTroughEarthquake': 'nankai',
    'Tsunami': 'tsunami',
    'Volcano': 'volcano',
    'AshFall': 'ashfall',
    'Weather': 'weather',
    'Flood': 'flood',
    'Typhoon': 'typhoon',
    'Marine': 'marine',
    'JAlert': 'j-alert',
    'LAlert': 'l-alert',
    'MTInfo': 'mt-info',
    'OutsideJapan': 'outside-japan',
}


def recorded():
    """Every publishable report of the pinned public recordings, decoded once."""
    if not hasattr(recorded, 'reports'):
        recorded.reports = [
            report
            for name in manifest()['recordings']
            for report in decode_reports(name)
            if main.is_publishable(report)
        ]
    return recorded.reports


def first(name):
    return next(report for report in recorded() if type(report).__name__ == name)


def labels(tags, namespace):
    return [tag[1] for tag in tags if tag[0] == 'l' and tag[2] == namespace]


def named(tags, name):
    return [tag[1:] for tag in tags if tag[0] == name]


def assert_label_groups(test, tags):
    """Each namespace once, as ["L", ns] directly followed by its ["l", value, ns] labels, none elsewhere."""
    current, seen = None, []
    for previous, tag in zip([None, *tags], tags, strict=False):
        if tag[0] == 'L':
            test.assertEqual(len(tag), 2)
            test.assertNotIn(tag[1], seen)
            seen.append(tag[1])
            current = tag[1]
        elif tag[0] == 'l':
            test.assertEqual(len(tag), 3)
            test.assertIsNotNone(previous)
            test.assertIn(previous[0], ('L', 'l'))
            test.assertEqual(tag[2], current)
        else:
            current = None
    for namespace in seen:
        test.assertTrue(labels(tags, namespace), namespace)


class RecordedReportTagTests(unittest.TestCase):
    def test_every_recorded_report_has_well_formed_bounded_tags(self):
        seen = Counter()
        for report in recorded():
            name = type(report).__name__
            with self.subTest(report=name, nmea=report.nmea):
                tags = machine.report_tags((report,))
                seen[name] += 1
                self.assertEqual(tags[0], ['shirasu', machine.SCHEMA])
                self.assertEqual(tags, machine.report_tags((report,)))
                self.assertLessEqual(len(tags), machine.MAX_TAGS)
                self.assertLessEqual(len(json.dumps(tags, ensure_ascii=False).encode()), machine.MAX_BYTES)
                assert_label_groups(self, tags)
                for tag in tags:
                    self.assertTrue(all(isinstance(value, str) for value in tag))
                    self.assertLessEqual(len(tag), 16)
                    if tag[0] in ('l', 'L', 'g'):
                        # yabu.me indexes these values up to 255 bytes.
                        self.assertLessEqual(len(tag[1].encode()), 255)
                self.assertEqual(labels(tags, machine.TYPE), [TYPES[name]])
                self.assertEqual(named(tags, 'qzqsm')[0][-1], report_key(report))
                self.assertEqual('training' in labels(tags, machine.FLAG), '訓練' in report_hashtags(report))
                self.assertNotIn('truncated', [tag[0] for tag in tags])
        # Every report type in the recordings was tagged.
        self.assertEqual(set(seen), set(TYPES))

    def test_earthquake_early_warning_names_its_regions_without_expanding_them(self):
        tags = machine.report_tags((first('EarthquakeEarlyWarning'),))
        self.assertEqual(labels(tags, machine.FLAG), ['issued', 'training'])
        regions = labels(tags, machine.AREA)
        self.assertEqual(regions[0], 'eew:37')
        # 66-68 are the wide regions as received; their members are not added.
        self.assertEqual(regions[-3:], ['eew:66', 'eew:67', 'eew:68'])
        self.assertEqual(len(regions), 17)
        self.assertEqual(named(tags, 'quake'), [['791', '72', '10', '8', '11']])
        self.assertEqual(named(tags, 'issued'), [['1790211600']])
        self.assertEqual(named(tags, 'onset'), [['1790211600']])
        self.assertEqual(named(tags, 'area'), [])

    def test_hypocenter_point_has_a_geohash_at_every_precision(self):
        tags = machine.report_tags((first('Hypocenter'),))
        self.assertEqual(named(tags, 'g'), [['wv'], ['wvv'], ['wvvf'], ['wvvfn']])
        self.assertEqual(named(tags, 'point'), [['hypocenter', '32.7000', '132.1000', '40', '64']])
        self.assertEqual(machine.geohash(32.7, 132.1, 5), 'wvvfn')

    def test_seismic_intensity_groups_prefectures_by_intensity(self):
        tags = machine.report_tags((first('SeismicIntensity'),))
        self.assertEqual(
            named(tags, 'area'),
            [['pref', '4', '44', '45'], ['pref', '3', '39', '43'], ['pref', '2', '35', '38', '40', '41', '46']],
        )
        self.assertEqual(labels(tags, machine.PREFECTURE)[:2], ['JP-44', 'JP-45'])
        self.assertEqual(labels(tags, machine.AREA), [])

    def test_tsunami_flood_marine_and_weather_levels(self):
        cases = {
            'Tsunami': [['tsunami', '3/3', '600', '610', '760']],
            'Flood': [['flood', '2', '830303020300']],
            'Marine': [['marine', '20', '1030', '1050', '1110', '1120', '2020']],
            'Weather': [['weather', '1/22', '012000', '016000']],
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(named(machine.report_tags((first(name),)), 'area'), expected)
        weather = machine.report_tags((first('Weather'),))
        self.assertEqual(labels(weather, machine.AREA), ['weather:012000', 'weather:016000'])
        self.assertEqual(labels(weather, machine.PREFECTURE), ['JP-01'])
        flood = machine.report_tags((first('Flood'),))
        # A river may cross prefectures: none is derived.
        self.assertEqual(labels(flood, machine.PREFECTURE), [])

    def test_volcano_and_ash_fall_name_the_volcano_and_municipalities(self):
        volcano = machine.report_tags((first('Volcano'),))
        self.assertEqual(labels(volcano, machine.AREA), ['volcano:503', 'city:4321400', 'city:4342800', 'city:4343300'])
        self.assertEqual(labels(volcano, machine.PREFECTURE), ['JP-43'])
        self.assertEqual(named(volcano, 'volcano'), [['503', '52']])
        self.assertEqual(named(volcano, 'area'), [['city', '52', '4321400', '4342800', '4343300']])
        # The volcano's position comes from the site's table, not from a tag.
        self.assertEqual(named(volcano, 'g'), [])
        ash = machine.report_tags((first('AshFall'),))
        self.assertEqual(named(ash, 'area'), [['city', '1/1', '4321400', '4342800', '4343300']])
        self.assertEqual(named(ash, 'volcano'), [['503', '1']])

    def test_nankai_page_has_its_serial_code(self):
        tags = machine.report_tags((first('NankaiTroughEarthquake'),))
        self.assertEqual(named(tags, 'nankai'), [['5']])
        self.assertEqual(named(tags, 'qzqsm')[0][:4], ['dcr', '4', '7', '0'])

    def test_typhoon_summary_has_one_point_and_key_per_report(self):
        points = [report for report in recorded() if type(report) is dcr.Typhoon][:14]
        tags = machine.report_tags(points)
        self.assertEqual(len(named(tags, 'qzqsm')), len({report_key(report) for report in points}))
        self.assertEqual(len(named(tags, 'point')), len({tuple(tag[1:]) for tag in tags if tag[0] == 'point'}))
        self.assertGreater(len(named(tags, 'point')), 1)
        self.assertEqual(labels(tags, machine.TYPE), ['typhoon'])
        # Shared geohash prefixes appear once.
        self.assertEqual(len(named(tags, 'g')), len({value[0] for value in named(tags, 'g')}))
        self.assertEqual(
            named(machine.report_tags(points[:1]), 'point'),
            [['typhoon', '18.5000', '134.0833', '26', '1', '1790208000', '1002', '20']],
        )

    def test_dcx_alerts(self):
        lalert = machine.report_tags((first('LAlert'),))
        self.assertEqual(labels(lalert, machine.FLAG), ['all-clear'])
        self.assertEqual(labels(lalert, machine.AREA), ['city:1232900'])
        self.assertEqual(labels(lalert, machine.PREFECTURE), ['JP-12'])
        jalert = machine.report_tags((first('JAlert'),))
        self.assertEqual(labels(jalert, machine.PREFECTURE), [f'JP-{code:02d}' for code in range(1, 48)])
        self.assertEqual(labels(jalert, machine.FLAG), ['test', 'training'])
        mtinfo = machine.report_tags((first('MTInfo'),))
        # Hakodate, JIS 01202: seven digits with its leading zero.
        self.assertEqual(labels(mtinfo, machine.AREA), ['city:0120200'])
        self.assertEqual(named(mtinfo, 'point'), [['ellipse', '41.7638', '140.7153', '4.421', '3.269', '39.3750']])
        # The geohash is of the rounded coordinates written in the point.
        self.assertEqual(named(mtinfo, 'g')[-1], [machine.geohash(41.7638, 140.7153, 5)])
        outside = machine.report_tags((first('OutsideJapan'),))
        self.assertEqual(named(outside, 'point'), [['ellipse', '5.1128', '95.7699', '165.324', '90.407', '-45.0000']])
        # The fixed vocabulary of DCX types, not the decoder's class names.
        for name, kind in (('LAlert', 'l-alert'), ('JAlert', 'j-alert'), ('MTInfo', 'mt-info')):
            with self.subTest(name=name):
                self.assertEqual(named(machine.report_tags((first(name),)), 'qzqsm')[0][:2], ['dcx', kind])
        self.assertEqual(named(outside, 'qzqsm')[0][:2], ['dcx', 'outside-japan'])
        self.assertEqual(labels(outside, machine.PREFECTURE), [])


def camf(report, **values):
    copied = copy.copy(report.camf)
    for name, value in values.items():
        setattr(copied, name, value)
    return copied


def clone(report, **values):
    copied = copy.copy(report)
    for name, value in values.items():
        setattr(copied, name, value)
    return copied


def decode_at(lines, received):
    """Decode NMEA again at another receipt time, without sharing Nankai's decoder state."""
    with ExitStack() as stack:
        for attribute, value in (('completed', False), ('reports', {}), ('announcement', None)):
            stack.enter_context(patch.object(dcr.NankaiTroughEarthquake, attribute, value))
        return [azarashi.decode(line, timestamp=received) for line in lines]


def other_satellite(frame):
    """The same message as another QZS satellite would send it."""
    body = frame[1:].split('*')[0]
    talker, prn, data = body.split(',')
    body = f'{talker},{56 if prn != "56" else 57},{data}'
    checksum = reduce(lambda value, char: value ^ ord(char), body, 0)
    return f'${body}*{checksum:02X}'


class FormatV1Tests(unittest.TestCase):
    def test_codes_keep_their_standard_width(self):
        cases = (
            ('city', 120200, '0120200'),
            ('city', 4321400, '4321400'),
            ('weather', 12000, '012000'),
            ('weather', 130010, '130010'),
            ('flood', 10175000100, '010175000100'),
            ('eew', 7, '7'),
            ('tsunami', 100, '100'),
            ('marine', 1030, '1030'),
            ('volcano', 503, '503'),
            ('pref', 1, '1'),
        )
        for system, code, text in cases:
            with self.subTest(system=system, code=code):
                self.assertEqual(machine.code_text(system, code), text)
        for system, code in (
            ('city', 12345678),
            ('weather', 1234567),
            ('eew', -1),
            ('city', True),
            ('city', '0120200'),
        ):
            with self.subTest(system=system, code=code), self.assertRaises(ValueError):
                machine.code_text(system, code)

    def test_a_hokkaido_municipality_is_the_same_code_from_dcr_and_dcx(self):
        volcano = machine.report_tags((clone(first('Volcano'), local_governments_raw=[120200]),))
        self.assertEqual(labels(volcano, machine.AREA), ['volcano:503', 'city:0120200'])
        self.assertEqual(named(volcano, 'area'), [['city', '52', '0120200']])
        self.assertEqual(labels(volcano, machine.PREFECTURE), ['JP-01'])
        ash = first('AshFall')
        ash = clone(
            ash, local_governments_raw=[120200], ash_fall_warning_codes_raw=[1], expected_ash_fall_times_raw=[1]
        )
        self.assertEqual(named(machine.report_tags((ash,)), 'area'), [['city', '1/1', '0120200']])
        lalert = first('LAlert')
        dcx = machine.report_tags((clone(lalert, camf=camf(lalert, ex1=1202)),))
        self.assertEqual(labels(dcx, machine.AREA), ['city:0120200'])
        self.assertEqual(labels(dcx, machine.PREFECTURE), ['JP-01'])
        weather = machine.report_tags((first('Weather'),))
        self.assertEqual(labels(weather, machine.AREA)[0], 'weather:012000')

    def test_decimals_are_rounded_from_the_binary_value_and_never_negative_zero(self):
        cases = (
            (-0.00004, 4, '0.0000'),
            (-0.0, 3, '0.000'),
            (0.00004, 4, '0.0000'),
            (-0.00006, 4, '-0.0001'),
            # Exact binary halves round to even; others to the nearer side of their binary value.
            (0.125, 2, '0.12'),
            (0.375, 2, '0.38'),
            (2.675, 2, '2.67'),  # 2.67499999...
            (41.76379, 4, '41.7638'),
            (-45.0, 4, '-45.0000'),
        )
        for value, places, text in cases:
            with self.subTest(value=value, places=places):
                self.assertEqual(machine.decimal_text(value, places), text)

    def test_seconds_of_arc_round_to_four_decimals(self):
        # 9" is 0.0025 degrees; 1" is 0.000277... and rounds to 0.0003.
        for seconds, text in ((9, '32.0025'), (1, '32.0003'), (59, '32.0164')):
            raw = dict(first('Hypocenter').coordinates_of_hypocenter_raw, lat_d=32, lat_m=0, lat_s=seconds)
            tags = machine.report_tags((clone(first('Hypocenter'), coordinates_of_hypocenter_raw=raw),))
            with self.subTest(seconds=seconds):
                self.assertEqual(named(tags, 'point')[0][1], text)

    def test_a_point_and_its_geohash_name_the_same_cell(self):
        reports = [report for report in recorded() if named(machine.report_tags((report,)), 'point')]
        self.assertTrue(reports)
        for report in reports:
            tags = machine.report_tags((report,))
            with self.subTest(report=type(report).__name__, nmea=report.nmea):
                (_, lat, lon, *_), *_ = named(tags, 'point')
                longest = max((value[0] for value in named(tags, 'g')), key=len)
                self.assertEqual(machine.geohash(float(lat), float(lon), len(longest)), longest)
        # Just south of the equator: the written 0.0000 is the cell north of it, as is its geohash.
        builder = machine._Tags()
        builder.point('ellipse', -0.00001, 135.0, 5)
        self.assertEqual(builder.tags, [['point', 'ellipse', '0.0000', '135.0000']])
        self.assertEqual(builder.geohashes[-1], machine.geohash(0.0, 135.0, 5))

    def test_label_groups_are_checked_in_order(self):
        assert_label_groups(self, [['L', 'a'], ['l', '1', 'a'], ['l', '2', 'a'], ['L', 'b'], ['l', '3', 'b']])
        for tags in (
            [['L', 'a'], ['x', '1'], ['l', '1', 'a']],
            [['L', 'a'], ['l', '1', 'a'], ['L', 'b'], ['l', '2', 'a']],
            [['l', '1', 'a'], ['L', 'a']],
            [['L', 'a'], ['l', '1', 'a'], ['L', 'a'], ['l', '2', 'a']],
            [['L', 'a']],
        ):
            with self.subTest(tags=tags), self.assertRaises(AssertionError):
                assert_label_groups(self, tags)


class ConstructedReportTagTests(unittest.TestCase):
    def test_northwest_pacific_tsunami(self):
        base = first('Tsunami')
        report = object.__new__(dcr.NorthwestPacificTsunami)
        report.__dict__.update(base.__dict__)
        report.disaster_category_no = 6
        report.coastal_regions_raw, report.tsunami_heights_raw = [1, 2], [3, 3]
        tags = machine.report_tags((report,))
        self.assertEqual(labels(tags, machine.TYPE), ['nwpt'])
        self.assertEqual(named(tags, 'area'), [['nwpt', '3', '1', '2']])

    def test_cancellation_and_correction_states(self):
        marine = first('Marine')
        self.assertEqual(labels(machine.report_tags((clone(marine, information_type_no=2),)), machine.FLAG), ['cancel'])
        self.assertEqual(
            labels(machine.report_tags((clone(marine, information_type_no=1),)), machine.FLAG), ['correction']
        )
        typhoon = clone(first('Typhoon'), information_type_no=2, reference_time=None)
        tags = machine.report_tags((typhoon,))
        self.assertEqual(named(tags, 'point'), [])
        self.assertEqual(named(tags, 'g'), [])

    def test_unknown_values_are_labelled_not_guessed(self):
        tags = machine.report_tags((clone(first('Marine'), disaster_category_no=99, information_type_no=9),))
        self.assertEqual(labels(tags, machine.TYPE), ['other'])
        self.assertEqual(labels(tags, machine.FLAG), ['unknown'])

    def test_malformed_fields_raise_instead_of_tagging_a_guess(self):
        marine = first('Marine')
        for values in (
            {'marine_forecast_regions_raw': [1030, '1050']},
            {'marine_forecast_regions_raw': (1030,)},
            {'marine_forecast_regions_raw': None},
            {'disaster_category_no': None},
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                machine.report_tags((clone(marine, **values),))
        with self.assertRaises(ValueError):
            machine.report_tags((clone(first('Hypocenter'), coordinates_of_hypocenter_raw=None),))
        with self.assertRaises(ValueError):
            machine.report_tags((clone(first('Typhoon'), reference_time=None),))
        with self.assertRaises(ValueError):
            machine.report_tags(())
        with self.assertRaises(ValueError):
            machine.report_tags((object(),))

    def test_jalert_municipalities_are_not_widened_to_prefectures(self):
        report = first('JAlert')
        # EX8=1: four JIS codes; a prefecture code (13000) there is not widened, 0 is empty.
        bits = (12329 << 48) | (13000 << 32) | (1202 << 16)
        tags = machine.report_tags((clone(report, camf=camf(report, ex8=1, ex9=bits)),))
        self.assertEqual(labels(tags, machine.AREA), ['city:1232900', 'city:0120200'])
        self.assertEqual(labels(tags, machine.PREFECTURE), ['JP-12', 'JP-01'])
        reserved = camf(report, ex9=report.camf.ex9 | 1)
        self.assertEqual(labels(machine.report_tags((clone(report, camf=reserved),)), machine.PREFECTURE), [])

    def test_unknown_dcx_area_code_and_bad_ellipse_are_left_out(self):
        report = first('LAlert')
        tags = machine.report_tags((clone(report, camf=camf(report, ex1=65535)),))
        self.assertEqual(labels(tags, machine.AREA), [])
        mtinfo = first('MTInfo')
        tags = machine.report_tags((clone(mtinfo, a12_ellipse_centre_latitude=float('nan')),))
        self.assertEqual(named(tags, 'point'), [])
        with self.assertRaises(ValueError):
            machine.report_tags((clone(mtinfo, a12_ellipse_centre_latitude=91.0),))

    def test_geohash_reference_value_and_range(self):
        self.assertEqual(machine.geohash(57.64911, 10.40744, 11), 'u4pruydqqvj')
        self.assertEqual(machine.geohash(-33.8688, -151.2093, 4), machine.geohash(-33.8688, -151.2093, 6)[:4])
        for lat, lon in ((91, 0), (0, 181), (float('nan'), 0)):
            with self.subTest(lat=lat, lon=lon), self.assertRaises(ValueError):
                machine.geohash(lat, lon, 5)


class ReceiverPrivacyTests(unittest.TestCase):
    def test_tags_do_not_depend_on_receipt_seconds_or_satellite(self):
        # The same broadcasts decoded again, received later in the same UTC week and from another satellite.
        for name in manifest()['recordings']:
            received = reference_time(name)
            pairs = zip(
                decode_at(frames(name), received),
                decode_at([other_satellite(frame) for frame in frames(name)], received + timedelta(seconds=37)),
                strict=True,
            )
            for report, again in pairs:
                if not main.is_publishable(report):
                    continue
                with self.subTest(recording=name, nmea=report.nmea):
                    self.assertNotEqual(report.nmea, again.nmea)
                    self.assertEqual(machine.report_tags((report,)), machine.report_tags((again,)))

    def test_the_decoder_completes_dcr_years_and_dcx_weeks_from_the_receipt_date(self):
        # The documented exception: a DCR report time has no year and a DCX onset no week.
        # A September report is of the year whose month is within six of the receipt month.
        frame = first('Marine').nmea
        issued = machine.report_tags((decode_at([frame], datetime(2026, 9, 24, tzinfo=UTC))[0],))
        self.assertEqual(named(issued, 'issued'), [['1790195700']])
        for received, year in (
            (datetime(2027, 2, 28, 23, 59, tzinfo=UTC), 2026),
            (datetime(2027, 3, 1, tzinfo=UTC), 2027),
        ):
            with self.subTest(received=received):
                (report,) = decode_at([frame], received)
                self.assertEqual(report.report_time.year, year)
                self.assertEqual(
                    named(machine.report_tags((report,)), 'issued'),
                    [[str(int(report.report_time.timestamp()))]],
                )
        frame = first('LAlert').nmea
        monday = datetime(2026, 9, 21, tzinfo=UTC)
        onsets = [
            named(machine.report_tags(decode_at([frame], received)), 'onset')[0][0]
            for received in (monday, monday + timedelta(days=7) - timedelta(seconds=1), monday + timedelta(days=7))
        ]
        self.assertEqual(onsets[0], onsets[1])
        self.assertEqual(int(onsets[2]) - int(onsets[0]), 7 * 86400)

    def test_no_receiver_identity_or_position_appears(self):
        text = json.dumps([machine.report_tags((report,)) for report in recorded()], ensure_ascii=False)
        for forbidden in ('gpsd', 'TPV', 'hostname', 'receiver', 'version', 'satellite', 'prn'):
            self.assertNotIn(forbidden, text.lower())


class LimitTests(unittest.TestCase):
    def builder(self, cities):
        tags = machine._Tags()
        tags.label(machine.TYPE, 'volcano')
        tags.label(machine.FLAG, 'issued')
        tags.add('qzqsm', 'dcr', 8, 3, 0, 'k' * 64)
        tags.label(machine.AREA, 'volcano:503')
        for code in range(cities):
            tags.area('city', 1000000 + code, '52', 13)
        tags.point('hypocenter', 35.0, 139.0, 5, 10, 50)
        return tags

    def test_a_large_post_drops_municipality_labels_first(self):
        tags = machine.bounded(self.builder(200))
        self.assertEqual(tags[-1], ['truncated', '1'])
        self.assertEqual(labels(tags, machine.AREA), ['volcano:503'])
        self.assertEqual(labels(tags, machine.PREFECTURE), ['JP-13'])
        self.assertEqual(sum(len(tag) - 3 for tag in tags if tag[0] == 'area'), 200)
        self.assertLessEqual(len(tags), machine.MAX_TAGS)

    def test_then_other_area_labels_then_the_values_to_draw(self):
        builder = self.builder(10)
        for code in range(250):
            builder.label(machine.AREA, f'eew:{code}')
        tags = machine.bounded(builder)
        self.assertEqual(labels(tags, machine.AREA), [])
        self.assertTrue(named(tags, 'area'))
        builder = self.builder(10)
        for code in range(2000):
            builder.area('city', 2000000 + code, str(code))
        tags = machine.bounded(builder)
        self.assertEqual((named(tags, 'area'), named(tags, 'point'), named(tags, 'g')), ([], [], []))
        self.assertEqual(labels(tags, machine.TYPE), ['volcano'])
        self.assertEqual(len(named(tags, 'qzqsm')), 1)
        self.assertLessEqual(len(json.dumps(tags).encode()), machine.MAX_BYTES)

    def test_bytes_are_limited_as_well_as_the_count(self):
        builder = self.builder(0)
        for code in range(100):
            builder.label(machine.AREA, f'flood:{code:0200d}')
        tags = machine.bounded(builder)
        self.assertLessEqual(len(json.dumps(tags, ensure_ascii=False).encode()), machine.MAX_BYTES)
        self.assertEqual(tags[-1], ['truncated', '1'])

    def test_identifiers_that_cannot_fit_are_an_error(self):
        builder = self.builder(0)
        for number in range(300):
            builder.add('qzqsm', 'dcr', 12, 3, 0, f'{number:064d}')
        with self.assertRaises(ValueError):
            machine.bounded(builder)

    def test_largest_possible_reports_fit_without_truncation(self):
        eew = clone(first('EarthquakeEarlyWarning'), eew_forecast_regions_raw=list(range(1, 81)))
        tags = machine.report_tags((eew,))
        self.assertNotIn(['truncated', '1'], tags)
        self.assertEqual(len(labels(tags, machine.AREA)), 80)
        points = [report for report in recorded() if type(report) is dcr.Typhoon]
        many = [
            clone(
                points[0],
                reference_time=points[0].reference_time + timedelta(hours=hour),
                raw=bytes([hour]) * 27,
                coordinates_of_typhoon_raw=dict(points[0].coordinates_of_typhoon_raw, lat_d=10 + hour),
            )
            for hour in range(32)
        ]
        tags = machine.report_tags(many)
        self.assertNotIn(['truncated', '1'], tags)
        self.assertEqual(len(named(tags, 'point')), 32)


class NankaiIssuanceTagTests(unittest.TestCase):
    def test_summary_and_page_tags_come_from_the_saved_issuance(self):
        issuance = SimpleNamespace(issued_at=1790213700.0, classification=7, information=0, serial=5)
        tags = machine.nankai_tags(issuance, ('a' * 64, 'b' * 64))
        self.assertEqual(labels(tags, machine.TYPE), ['nankai'])
        self.assertEqual(labels(tags, machine.FLAG), ['issued', 'training'])
        self.assertEqual(named(tags, 'qzqsm'), [['dcr', '4', '7', '0', 'a' * 64], ['dcr', '4', '7', '0', 'b' * 64]])
        self.assertEqual(named(tags, 'issued'), [['1790213700']])
        self.assertEqual(named(tags, 'nankai'), [['5']])
        cancelled = machine.nankai_tags(SimpleNamespace(issued_at=1.0, classification=3, information=2, serial=5), ())
        self.assertEqual(labels(cancelled, machine.FLAG), ['cancel'])


class PostTagTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = service_helpers.Clock()
        self.nostr = service_helpers.fake_nostr()
        self.outbox = main.Outbox(':memory:', self.nostr.identity)
        self.addCleanup(self.outbox.close)
        import asyncio

        self.service = main.Service(self.nostr, self.outbox, asyncio.Event(), clock=self.clock)
        self.enterContext(patch.object(main, 'logger'))

    async def test_post_keeps_its_text_hashtags_and_dedup_and_adds_the_tags(self):
        report = first('Hypocenter')
        self.assertEqual(self.service.accept(report), 'queued')
        self.assertEqual(self.service.accept(report), 'duplicate')
        self.assertTrue(await self.service.publish_one())
        event = self.nostr.send.await_args.args[0]
        self.assertTrue(event.verify())
        self.assertEqual(display_tags(event), hashtag_tags(event))
        self.assertEqual(machine_tags(event), machine.report_tags((report,)))
        self.assertEqual(event.content(), main.report_message(report))

    async def test_a_tag_failure_still_posts_the_report_without_them(self):
        report = first('Hypocenter')
        with patch.object(main, 'report_tags', side_effect=RuntimeError('broken')):
            self.assertEqual(self.service.accept(report), 'queued')
        self.assertTrue(await self.service.publish_one())
        event = self.nostr.send.await_args.args[0]
        self.assertEqual(machine_tags(event), [])
        self.assertEqual(display_tags(event), hashtag_tags(event))
        self.assertEqual(self.service.state['tag_failures'], 1)

    async def test_tags_the_sdk_cannot_convert_are_left_out_and_counted(self):
        report = first('Hypocenter')
        unconvertible = [['shirasu', '1'], []]  # Tag.parse rejects an empty tag.
        with patch.object(main, 'report_tags', return_value=unconvertible):
            self.assertEqual(self.service.accept(report), 'queued')
            self.assertEqual(self.service.accept(first('Weather')), 'queued')
            # The text-only fallback path signs without them too.
            with patch.object(main, 'report_message', side_effect=ValueError('no text')):
                self.assertEqual(self.service.accept(first('Flood')), 'queued')
        self.assertEqual(self.service.state['tag_failures'], 3)
        sent = []
        while await self.service.publish_one():
            sent.append(self.nostr.send.await_args.args[0])
        self.assertEqual(len(sent), 3)
        for event in sent:
            self.assertTrue(event.verify())
            self.assertEqual(machine_tags(event), [])
            self.assertEqual(display_tags(event), hashtag_tags(event))
        self.assertEqual(sent[0].content(), main.report_message(report))

    def test_a_summary_whose_tags_the_sdk_cannot_convert_is_signed_without_them(self):
        signed = []
        collector = SimpleNamespace(
            complete=lambda batch, events, now: signed.extend(row[1] for row in events) or 'queued'
        )
        message = main.report_message(first('Typhoon'))
        batch = SimpleNamespace(key='typhoon-a')
        self.service._summarize(collector, batch, lambda: message, (), None, 'typhoon', 1.0, lambda: [[]], None)
        (event_json,) = signed
        event = main.Event.from_json(event_json)
        self.assertTrue(event.verify())
        self.assertEqual(event.content(), message)
        self.assertEqual([tag.to_vec() for tag in event.tags()], hashtag_tags(event))
        self.assertTrue(hashtag_tags(event))
        self.assertEqual(self.service.state['tag_failures'], 1)

    async def test_a_text_fallback_keeps_the_tags(self):
        report = first('Hypocenter')
        with patch.object(main, 'report_message', side_effect=ValueError('no text')):
            self.assertEqual(self.service.accept(report), 'queued')
        self.assertTrue(await self.service.publish_one())
        event = self.nostr.send.await_args.args[0]
        self.assertEqual(machine_tags(event), machine.report_tags((report,)))


if __name__ == '__main__':
    unittest.main()
