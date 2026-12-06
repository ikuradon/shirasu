"""Prefecture hashtags: the same prefectures as the machine tags, in JIS order, #全国 when many."""

import copy
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from azarashi.reports import dcx

from shirasu.reports import publication
from shirasu.reports.format import report_message
from shirasu.reports.publication import (
    MAX_PREFECTURE_HASHTAGS,
    NATIONWIDE,
    PREFECTURES,
    area_hashtags,
    message_hashtags,
    report_hashtags,
)
from shirasu.reports.tags import PREFECTURE, report_prefectures, report_tags
from tests.qzqsm_samples import decode_reports


SHIFT = 17  # EX9 carries the prefecture bits above the low 17 bits.


def jalert(count):
    """A decoded J-Alert whose EX9 names the first ``count`` prefectures."""
    report = copy.deepcopy(next(r for r in decode_reports('dcx_archive_20260917') if type(r) is dcx.JAlert))
    report.camf.ex9 = ((1 << count) - 1) << SHIFT
    return report


def labels(report):
    return [tag[1] for tag in report_tags((report,)) if tag[0] == 'l' and tag[2] == PREFECTURE]


class AreaHashtagTests(unittest.TestCase):
    def test_threshold_boundary_is_ten_names_then_nationwide(self):
        self.assertEqual(MAX_PREFECTURE_HASHTAGS, 10)
        for count, expected in (
            (0, ()),
            (1, PREFECTURES[:1]),
            (10, PREFECTURES[:10]),
            (11, (NATIONWIDE,)),
            (47, (NATIONWIDE,)),
        ):
            with self.subTest(count=count):
                self.assertEqual(area_hashtags(range(1, count + 1)), expected)
                text = report_message(jalert(count))
                footer = text.split('\n---\n')[0].split('\n')[-1]
                shown = tuple(tag.removeprefix('#') for tag in footer.split(' '))[2:-1] if count else ()
                self.assertEqual(shown, expected)

    def test_the_threshold_is_one_setting(self):
        with patch.object(publication, 'MAX_PREFECTURE_HASHTAGS', 2):
            self.assertEqual(area_hashtags([3, 1]), PREFECTURES[:1] + PREFECTURES[2:3])
            self.assertEqual(area_hashtags([1, 2, 3]), (NATIONWIDE,))

    def test_names_follow_the_jis_code_and_are_unique(self):
        self.assertEqual(len(PREFECTURES), 47)
        self.assertEqual((PREFECTURES[0], PREFECTURES[12], PREFECTURES[46]), ('北海道', '東京都', '沖縄県'))
        self.assertEqual(area_hashtags([47, 13, 13, 1, 0, 48, -1, True]), ('北海道', '東京都', '沖縄県'))

    def test_hashtags_name_the_prefectures_the_machine_tags_label(self):
        for name in ('dcr_receiver_20260924', 'dcx_archive_20260917', 'dcr_archive_20260821'):
            for report in decode_reports(name):
                if type(report).__name__ in ('NankaiTroughEarthquake', 'NullMsg'):
                    continue
                with self.subTest(name=name, nmea=report.nmea):
                    numbers = [int(value.removeprefix('JP-')) for value in labels(report)]
                    self.assertEqual(report_prefectures(report), sorted(numbers))
                    areas = [tag for tag in report_hashtags(report) if tag in PREFECTURES or tag == NATIONWIDE]
                    self.assertEqual(tuple(areas), area_hashtags(numbers))

    def test_order_is_qzss_type_areas_then_training(self):
        report = jalert(3)
        self.assertEqual(report_hashtags(report), ('QZSS', 'Jアラート', '北海道', '青森県', '岩手県', '訓練'))
        message = report_message(report)
        self.assertIn('\n\n#QZSS #Jアラート #北海道 #青森県 #岩手県 #訓練\n---\n', message)
        self.assertEqual(message_hashtags(message), ('qzss', 'jアラート', '北海道', '青森県', '岩手県', '訓練'))

    def test_nationwide_message_round_trips(self):
        message = report_message(jalert(47))
        self.assertEqual(message_hashtags(message), ('qzss', 'jアラート', '全国', '訓練'))

    def test_a_footer_with_more_names_than_the_current_threshold_is_still_read(self):
        names = ' '.join('#' + name for name in PREFECTURES[:20])
        message = f'本文\n\n#QZSS #地震 {names}\n---\nNMEA: $QZQSM,x'
        self.assertEqual(len(message_hashtags(message)), 22)

    def test_malformed_area_footers_are_not_read(self):
        for line in (
            '#QZSS #地震 #東京都 #北海道',  # not in JIS order
            '#QZSS #地震 #全国 #東京都',  # nationwide with names
            '#QZSS #東京都 #地震',  # areas before the type
            '#QZSS #地震 #訓練 #東京都',  # training not last
            '#QZSS #地震 #津波',  # two types
        ):
            with self.subTest(line=line):
                self.assertEqual(message_hashtags(f'本文\n\n{line}\n---\nNMEA: $QZQSM,x'), ())

    def test_a_repeated_name_is_one_tag(self):
        message = '本文\n\n#QZSS #地震 #東京都 #東京都\n---\nNMEA: $QZQSM,x'
        self.assertEqual(message_hashtags(message), ('qzss', '地震', '東京都'))

    def test_a_report_without_prefectures_keeps_its_old_hashtags(self):
        reports = {type(r).__name__: r for r in decode_reports('dcr_receiver_20260924')}
        self.assertEqual(report_hashtags(reports['Typhoon']), ('QZSS', '台風'))
        self.assertEqual(report_hashtags(reports['Tsunami']), ('QZSS', '津波', '訓練'))
        self.assertEqual(report_hashtags(reports['OutsideJapan']), ('QZSS', '海外災害情報', '訓練'))

    def test_a_report_whose_areas_cannot_be_read_still_posts_without_them(self):
        report = copy.deepcopy(next(r for r in decode_reports('dcr_receiver_20260924') if type(r) is dcx.LAlert))
        report.camf.ex1 = 'not a code'
        self.assertEqual(report_hashtags(report), ('QZSS', 'Lアラート'))

    def test_machine_tags_do_not_depend_on_the_hashtags(self):
        report = jalert(47)
        before = report_tags((report,))
        self.assertEqual(len(labels(report)), 47)
        with patch.object(publication, 'MAX_PREFECTURE_HASHTAGS', 100):
            self.assertEqual(report_tags((report,)), before)
        self.assertFalse(any(tag[0] == 't' for tag in before))

    def test_the_site_ignores_the_same_names_when_it_finds_the_type(self):
        path = Path(__file__).resolve().parents[2] / 'site' / 'js' / 'model.js'
        if not path.exists():
            self.skipTest('The receiver image does not carry the site')
        source = path.read_text(encoding='utf-8')
        block = re.search(r'const AREA_TAGS = new Set\(\[(.*?)\]\);', source, re.S).group(1)
        self.assertEqual(re.findall(r"'([^']+)'", block), [NATIONWIDE, *PREFECTURES])
