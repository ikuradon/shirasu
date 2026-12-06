"""The Japanese post text of DCX reports, pinned per kind from public recordings."""

import unittest

import azarashi
from azarashi.definitions.camf.a2_country_region_name import a2_country_region_name
from azarashi.definitions.camf.a4_hazard_category_and_type import a4_hazard_category, a4_hazard_type
from azarashi.definitions.camf.a5_severity import a5_severity
from azarashi.definitions.camf.a8_hazard_duration import a8_hazard_duration
from azarashi.definitions.camf.a11_international_library import (
    a11_international_library,
    a11_international_library_b,
)
from azarashi.definitions.camf.c10_instruction_library_for_second_ellipse import (
    c10_instruction_library_for_second_ellipse,
)
from azarashi.reports import dcx

from shirasu.reports import dcx_ja as ja
from shirasu.reports.format import report_message
from shirasu.reports.publication import message_hashtags
from tests.qzqsm_samples import decode_reports, frames, reference_time
from tools.preview.gallery_catalog import _field_variant


def first(recording, kind):
    return next(report for report in decode_reports(recording) if type(report) is kind)


def variant(recording, kind, *fields):
    sentence = first(recording, kind).nmea
    return azarashi.decode(_field_variant(sentence, fields), timestamp=reference_time(recording))


class DcxTextTests(unittest.TestCase):
    def test_lalert_all_clear(self):
        report = first('dcr_receiver_20260924', dcx.LAlert)
        self.assertEqual(
            report_message(report),
            '【Lアラート】解除\n'
            '災害種別：気象／熱帯低気圧（台風）\n'
            '発生見込み時刻：9月24日 12:05 JST\n'
            '提供元：マルチメディア振興センター\n'
            '対象地域：千葉県栄町\n'
            '\n■ 指示\n'
            '・指示なし\n'
            f'\n#QZSS #Lアラート #千葉県\n---\nNMEA: {report.nmea}',
        )

    def test_lalert_training_with_a_duration(self):
        report = first('dcx_archive_20260917', dcx.LAlert)
        self.assertEqual(
            report_message(report),
            '【訓練・試験】Lアラート\n'
            '災害種別：化学・生物・放射性物質・核・爆発物／空襲\n'
            '発生見込み時刻：9月17日 10:00 JST\n'
            '通報の有効期間：12時間以上24時間未満\n'
            '提供元：マルチメディア振興センター\n'
            '対象地域：札幌市中央区\n'
            '\n■ 指示\n'
            '・指示なし\n'
            f'\n#QZSS #Lアラート #北海道 #訓練\n---\nNMEA: {report.nmea}',
        )

    def test_jalert_lists_every_prefecture_on_one_line_like_other_area_lists(self):
        report = first('dcx_archive_20260917', dcx.JAlert)
        text = report_message(report)
        self.assertEqual(
            text.split('\n')[:4],
            [
                '【訓練・試験】Jアラート',
                '災害種別：安全／安全に関する警告',
                '重大度：極めて重大（生命・財産への異常な脅威）',
                '発生見込み時刻：9月17日 11:00 JST',
            ],
        )
        (areas,) = [line for line in text.split('\n') if line.startswith('対象地域：')]
        names = areas.removeprefix('対象地域：').split('、')
        self.assertEqual(len(names), 47)
        self.assertEqual((names[0], names[-1]), ('北海道', '沖縄県'))
        self.assertEqual(names, list(report.ex9_target_area_list_ja))
        self.assertIn('提供元：消防庁', text)
        self.assertTrue(text.endswith(f'\n\n#QZSS #Jアラート #全国 #訓練\n---\nNMEA: {report.nmea}'))

    def test_mtinfo_shows_the_ranges_and_the_unconfirmed_additional_ellipse(self):
        report = first('dcx_archive_20260917', dcx.MTInfo)
        self.assertEqual(
            report_message(report),
            '【訓練・試験】自治体情報\n'
            '災害種別：気象／洪水\n'
            '発生見込み時刻：9月17日 11:30 JST\n'
            '通報の有効期間：12時間以上24時間未満\n'
            '提供元：地方公共団体\n'
            '対象地域：北海道函館市\n'
            '\n■ 指示\n'
            '・指示なし\n'
            '\n■ 範囲（受信値）\n'
            '・主範囲（楕円）：中心 北緯41.763790°・東経140.715337°、半長軸4.421km・半短軸3.269km、方位39.375°\n'
            '・精密化した主範囲：中心 北緯41.765507°・東経140.717397°、半長軸3.413km・半短軸2.524km\n'
            '・追加楕円（復号値・指示としては未確認）：追加楕円の範囲から離れる、'
            '中心 北緯41.757292°・東経140.701261°、半長軸0.535km・半短軸0.535km、方位-37.96875°\n'
            f'\n#QZSS #自治体情報 #北海道 #訓練\n---\nNMEA: {report.nmea}',
        )

    def test_outside_japan_names_the_country_and_translates_the_instruction(self):
        report = first('dcr_receiver_20260924', dcx.OutsideJapan)
        self.assertEqual(
            report_message(report),
            '【訓練・試験】海外災害情報\n'
            '災害種別：地象／津波\n'
            '発生見込み時刻：9月24日 13:15 JST\n'
            '対象国・地域：インドネシア\n'
            '\n■ 指示\n'
            '・これは試験です。何らかの行動や特別な避難行動をとる必要はありません。\n'
            '\n■ 範囲（受信値）\n'
            '・主範囲（楕円）：中心 北緯5.112840°・東経95.769926°、半長軸165.324km・半短軸90.407km、方位-45°\n'
            '・精密化した主範囲：中心 北緯5.112840°・東経95.769926°、半長軸165.324km・半短軸90.407km\n'
            f'\n#QZSS #海外災害情報 #訓練\n---\nNMEA: {report.nmea}',
        )

    def test_message_states_are_shown_in_the_header(self):
        # A1 is the first field of the CAMF bits: 0 test, 1 alert, 2 update, 3 all clear.
        headers = {}
        for state in range(4):
            report = variant('dcx_archive_20260917', dcx.LAlert, (24, 2, state))
            headers[state] = report_message(report).split('\n')[0]
        self.assertEqual(
            headers,
            {0: '【訓練・試験】Lアラート', 1: '【Lアラート】発表', 2: '【Lアラート】更新', 3: '【Lアラート】解除'},
        )

    def test_a_message_has_no_issue_time_so_none_is_claimed(self):
        for recording in ('dcr_receiver_20260924', 'dcx_archive_20260917'):
            for report in decode_reports(recording):
                if isinstance(report, dcx.AlertBase):
                    self.assertNotIn('発表時刻', report_message(report))

    def test_hashtag_footer_and_nmea_are_what_the_other_reports_have(self):
        for recording in ('dcr_receiver_20260924', 'dcx_archive_20260917'):
            for report in decode_reports(recording):
                if isinstance(report, dcx.AlertBase):
                    message = report_message(report)
                    self.assertTrue(message.endswith(f'\n---\nNMEA: {report.nmea}'))
                    self.assertEqual(message_hashtags(message)[0], 'qzss')
                    self.assertEqual(len(message.split('\n---\n')), 2)

    def test_no_decoder_english_or_raw_code_reaches_a_post(self):
        banned = ('### DCX', 'A1 -', 'EX1', 'EX9', 'Hazard', 'Instruction', 'Undefined', 'Code:', '(ja)', 'IC-B-')
        for recording in ('dcr_receiver_20260924', 'dcx_archive_20260917'):
            for report in decode_reports(recording):
                if isinstance(report, dcx.AlertBase):
                    body = report_message(report).split('\n---\n')[0]
                    for word in banned:
                        self.assertNotIn(word, body)
        self.assertEqual(len(frames('dcx_archive_20260917')), 211)


class DcxTableCoverageTests(unittest.TestCase):
    def test_every_decoder_entry_has_a_japanese_one(self):
        self.assertEqual({code for code in a4_hazard_type if code != 0}, set(ja.HAZARD))
        self.assertEqual({v for k, v in a4_hazard_category.items() if k != 0 and v != 'Not used'}, set(ja.CATEGORY))
        self.assertEqual({code for code in a2_country_region_name}, set(ja.COUNTRY))
        self.assertEqual({code for code in a5_severity if code}, set(ja.SEVERITY))
        self.assertEqual({code for code in a8_hazard_duration if code}, set(ja.DURATION))

    def test_every_defined_international_instruction_has_a_japanese_one(self):
        for library, table in (('A', a11_international_library), ('B', a11_international_library_b)):
            for index, text in table.items():
                with self.subTest(library=library, index=index):
                    self.assertEqual(bool(text), index + 1 in ja.INSTRUCTION[library])
        for index in c10_instruction_library_for_second_ellipse:
            with self.subTest(library='C', index=index):
                self.assertIn(index + 1, ja.INSTRUCTION['C'])

    def test_every_translation_is_japanese_text(self):
        for table in (ja.HAZARD, ja.COUNTRY, ja.SEVERITY, ja.DURATION, *ja.INSTRUCTION.values()):
            for text in table.values():
                self.assertTrue(any('぀' <= char <= 'ヿ' or '一' <= char <= '鿿' for char in text), text)


def real(recording, index, *fields):
    """A report from the real decoder with some message bits changed."""
    nmea = _field_variant(frames(recording)[index], fields)
    return azarashi.decode(nmea, timestamp=reference_time(recording))


OUTSIDE = ('dcr_receiver_20260924', 70)  # an OutsideJapan test message, bit offsets as in the tests above
SECOND_ELLIPSE = ((129, 2, 2), (131, 2, 2), (133, 3, 3), (136, 5, 8))  # A17=B3, C7-C9
LEAKS = ('Undefined', 'undefined', 'Code', 'コード', 'IC-', '(ja)')


class DcxReservedValueTests(unittest.TestCase):
    """Reserved or undefined values decoded from real bits never print English or a raw code."""

    def body(self, report):
        return report_message(report).split('\n---\n')[0]

    def assert_clean(self, report, expected_line):
        text = self.body(report)
        for word in LEAKS:
            self.assertNotIn(word, text)
        self.assertIn(expected_line, text)

    def test_reserved_country(self):
        report = real(*OUTSIDE, (26, 9, 499))
        self.assertIn('Undefined', str(report))
        self.assert_clean(report, '対象国・地域：未定義\n')

    def test_reserved_instruction_list_b(self):
        report = real(*OUTSIDE, (75, 5, 29))
        self.assertIn('Undefined', str(report))
        self.assert_clean(report, '・未定義の指示\n')

    def test_reserved_second_ellipse_instruction(self):
        report = real(*OUTSIDE, *SECOND_ELLIPSE, (141, 5, 17))
        self.assertIn('Undefined', str(report))
        self.assert_clean(report, '第2楕円内の指示：未定義の指示\n')

    def test_reserved_earthquake_magnitude(self):
        report = real(*OUTSIDE, (40, 7, 36), (129, 2, 3), (131, 4, 9))
        self.assertIn('Undefined magnitude', str(report))
        self.assert_clean(report, 'マグニチュード：未定義\n')

    def test_undefined_earthquake_intensity(self):
        # D2 has 3 bits and all 8 values are defined, so no real message carries an undefined one:
        # the decoder's own undefined text is put in place of a defined one.
        report = real(*OUTSIDE, (40, 7, 36), (129, 2, 3), (135, 3, 3))
        self.assert_clean(report, '震度：5弱\n')
        report.camf.d2 = 9
        report.d2_seismic_coefficient = 'Undefined seismic coefficient (Code: 9)'
        self.assert_clean(report, '震度：未定義\n')

    def test_unknown_municipality_code(self):
        # EX1 of an L-Alert: 65535 is in no table.
        report = real('dcx_archive_20260917', 0, (146, 16, 65535))
        self.assertIn('コード番号', str(report))
        self.assert_clean(report, '対象地域：未定義の市区町村\n')

    def test_unknown_municipality_codes_in_a_j_alert_list(self):
        jalert_index = next(i for i, r in enumerate(decode_reports('dcx_archive_20260917')) if type(r) is dcx.JAlert)
        # EX8=1 lists up to four municipality codes in EX9.
        report = real(
            'dcx_archive_20260917',
            jalert_index,
            (146, 1, 1),
            (147, 16, 65535),
            (163, 16, 0),
            (179, 16, 0),
            (195, 16, 0),
        )
        self.assert_clean(report, '対象地域：未定義の市区町村\n')


class DcxClearTests(unittest.TestCase):
    def test_a_clear_marks_the_received_instruction_as_reference(self):
        # A J-Alert missile instruction (A11=128) under a clear must not read as a live instruction.
        jalert_index = next(i for i, r in enumerate(decode_reports('dcx_archive_20260917')) if type(r) is dcx.JAlert)
        report = real('dcx_archive_20260917', jalert_index, (24, 2, 3), (66, 1, 1), (67, 3, 0), (70, 10, 128))
        text = report_message(report)
        self.assertEqual(text.split('\n')[0], '【Jアラート】解除')
        self.assertIn('■ 通報に含まれる指示（解除のため参考情報で、行動を促すものではありません）', text)
        self.assertNotIn('■ 指示\n', text)
        self.assertIn('建物の中、又は地下に避難して下さい', text)

    def test_a_clear_without_an_instruction_needs_no_caveat(self):
        report = first('dcr_receiver_20260924', dcx.LAlert)
        self.assertIn('■ 指示\n・指示なし\n', report_message(report))

    def test_a_live_alert_keeps_the_plain_heading(self):
        report = real('dcx_archive_20260917', 0, (24, 2, 1))
        self.assertIn('■ 指示\n', report_message(report))

    def test_a_clear_with_a_second_ellipse_instruction_is_marked(self):
        report = real(*OUTSIDE, *SECOND_ELLIPSE, (141, 5, 14), (24, 2, 3))
        text = report_message(report)
        self.assertIn('第2楕円内の指示（参考）：', text)
        self.assertIn('主楕円からの回転角', text)
        self.assertNotIn('方位8', text)


class DcxFallbackTests(unittest.TestCase):
    def test_a_provider_outside_japan_keeps_its_own_name(self):
        report = first('dcr_receiver_20260924', dcx.OutsideJapan)
        report.a3_provider_identifier = 'Example Agency'
        report.camf.a3 = 5
        self.assertIn('提供元：Example Agency\n', report_message(report))

    def test_an_undefined_hazard_is_written_in_japanese(self):
        report = first('dcr_receiver_20260924', dcx.OutsideJapan)
        report.camf.a4 = 120
        text = report_message(report)
        self.assertIn('災害種別：未定義\n', text)
        self.assertNotIn('120', text)
