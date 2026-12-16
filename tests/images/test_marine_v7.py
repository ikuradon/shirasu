"""Image v7: marine warnings coloured by kind, compared with the previous issuance.

shirasu/images/versions.py lists only v1-v4 (release profiles add v5-v7), so
these tests call render_v7 directly.
"""

from datetime import UTC, datetime
import importlib.util
from itertools import pairwise
import json
from pathlib import Path
import random
import unittest
from unittest.mock import patch


HAS_RENDERER = all(importlib.util.find_spec(name) for name in ('azarashi', 'matplotlib', 'numpy'))
if HAS_RENDERER:
    import azarashi
    from matplotlib.colors import to_rgb
    from matplotlib.text import Text

    from image_service import marine_regions_v7 as kinds
    from image_service import preview_marine_v7 as drawing
    from image_service import preview_wide_layout as layout
    from image_service import render_preview as v5
    from image_service import render_v6 as v6
    from image_service import render_v7 as v7
    from image_service.preview_diagnostics import Decision
    from tools.preview.gallery_catalog import load_cases


ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = json.loads((ROOT / 'image_service/examples/marine.json').read_text())[0]
# The public receiver recording: two scheduled issuances, 05:35 and 11:35 JST on 2026-09-24.
RECORDING = ROOT / 'tests/fixtures/qzqsm/qzqsm_260924.log'
PREVIOUS_FRAMES, CURRENT_FRAMES = (9, 10), (57, 58, 59)
LEAVES = (
    1010, 1020, 1030, 1040, 1050, 1110, 1120, 1130, 1140, 1150, 2010, 2020, 3010, 3020, 3110, 3120, 3130, 3140,
    3210, 3220, 3230, 4010, 4020, 4030, 4110, 4120, 4130, 5110, 5120, 5130, 5210, 5220, 5230, 6010, 6020, 6030,
)  # fmt: skip
WIDE = (1000, 1100, 2000, 3000, 3100, 3200, 4000, 4100, 5100, 5200, 6000)
KINDS = (20, 21, 22, 23, 12, 10, 11, 31, 0)


def telegram(pairs, *, hour=None, minute=None, classification=None, information=None):
    """A marine telegram with up to eight (area, warning) pairs, built from the public example."""
    if not 1 <= len(pairs) <= 8:
        raise ValueError('A marine telegram carries one to eight pairs')
    fields = []
    for index in range(8):
        area, warning = pairs[index] if index < len(pairs) else (0, 0)
        fields += [(53 + index * 19, 5, warning), (58 + index * 19, 14, area)]
    for offset, length, value in ((30, 5, hour), (35, 6, minute), (14, 3, classification), (41, 2, information)):
        if value is not None:
            fields.append((offset, length, value))
    value = int(EXAMPLE['nmea'].split(',')[2].split('*')[0] + '0', 16)
    for offset, length, replacement in fields:
        shift = 256 - offset - length
        value = (value & ~(((1 << length) - 1) << shift)) | (replacement << shift)
    data, crc = value.to_bytes(32, 'big'), 0
    for bit in range(226):
        carry = ((crc >> 23) & 1) ^ ((data[bit // 8] >> (7 - bit % 8)) & 1)
        crc = (crc << 1) & 0xFFFFFF
        if carry:
            crc ^= 0x864CFB
    value = (value & ~(((1 << 24) - 1) << 6)) | (crc << 6)
    body = '$QZQSM,55,' + f'{value:064X}'[:-1]
    checksum = 0
    for char in body[1:]:
        checksum ^= ord(char)
    return body + f'*{checksum:02X}', EXAMPLE['received_ms']


def national(seed, count):
    """A national-size issuance and a changed previous one: ``count`` distinct (area, warning) pairs each.

    Areas mix wide codes and members, and an area may have several warnings,
    as scheduled issuances do (20-37 pairs each).
    """
    rng = random.Random(seed)

    def sample():
        pairs = set()
        while len(pairs) < count:
            pairs.add((rng.choice(LEAVES + WIDE), rng.choice(KINDS)))
        return sorted(pairs)

    return sample(), sample()


def issuance(pairs, **kwargs):
    pairs = list(pairs)
    return [telegram(pairs[start : start + 8], **kwargs) for start in range(0, len(pairs), 8)]


def recorded(frames):
    manifest = json.loads((RECORDING.parent / 'manifest.json').read_text())
    metadata = next(item for item in manifest['recordings'].values() if item['file'] == RECORDING.name)
    ms = round(datetime.fromisoformat(metadata['reference_time']).timestamp() * 1000)
    lines = [line for line in RECORDING.read_text().splitlines() if line.startswith('$QZQSM,')]
    return [(lines[index], ms) for index in frames]


def decode(records):
    return [azarashi.decode(nmea, timestamp=datetime.fromtimestamp(ms / 1000, UTC)) for nmea, ms in records]


def luminance(color):
    channels = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in to_rgb(color)]
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast(first, second):
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@unittest.skipUnless(HAS_RENDERER, 'image dependencies are not installed')
class ColourTests(unittest.TestCase):
    # Backgrounds the colours appear on: the sea, the land and the right panel.
    BACKGROUNDS = {'sea': layout.SEA, 'land': layout.LAND, 'panel': '#090c10'} if HAS_RENDERER else {}

    def test_every_kind_has_a_name_and_a_colour(self):
        self.assertEqual(set(kinds.COLORS), {0, 10, 11, 12, 20, 21, 22, 23, 31})
        self.assertEqual(set(kinds.LABELS), set(kinds.COLORS))
        self.assertEqual(len(set(kinds.COLORS.values())), len(kinds.COLORS))
        self.assertEqual(kinds.LABELS[31], 'その他の警報')
        self.assertEqual(kinds.LABELS[22], '暴風警報')
        self.assertEqual(kinds.LABELS[0], '警報解除')

    def test_every_colour_stands_out_from_its_backgrounds(self):
        # Contrast ratios (WCAG), at least 3:1 for every colour on every background.
        table = {
            (code, name): round(contrast(colour, background), 2)
            for code, colour in kinds.COLORS.items()
            for name, background in self.BACKGROUNDS.items()
        }
        for (code, name), ratio in sorted(table.items()):
            with self.subTest(kind=kinds.LABELS[code], background=name, ratio=ratio):
                self.assertGreaterEqual(ratio, 3.0)

    def test_the_wind_steps_darken_with_strength(self):
        steps = [kinds.COLORS[code] for code in (20, 21, 22, 23)]
        for weaker, stronger in pairwise(steps):
            with self.subTest(weaker=weaker, stronger=stronger):
                self.assertGreater(luminance(weaker), luminance(stronger))
                self.assertGreaterEqual(contrast(weaker, stronger), 1.2)

    def test_strength_order(self):
        self.assertEqual(kinds.ORDER, (23, 22, 21, 20, 12, 10, 11, 31))
        self.assertEqual(kinds._strongest({11, 20, 0}), 20)
        self.assertEqual(kinds._strongest({11, 10}), 10)
        self.assertEqual(kinds._strongest({31, 11}), 11)
        self.assertEqual(kinds._strongest({0}), 0)


@unittest.skipUnless(HAS_RENDERER, 'image dependencies are not installed')
class PlanTests(unittest.TestCase):
    def plan(self, current, previous=()):
        return kinds.marine_plan(decode(issuance(current)), decode(previous))

    def test_the_strongest_warning_fills_and_every_warning_is_listed(self):
        plan = self.plan([(1050, 10), (1050, 22), (1050, 11), (2010, 12)])
        self.assertEqual(plan.fills, {1050: 22, 2010: 12})
        self.assertEqual(plan.warnings[1050], (22, 10, 11))
        self.assertEqual(
            [(entry.code, entry.warning) for entry in plan.entries], [(1050, 22), (2010, 12), (1050, 10), (1050, 11)]
        )
        self.assertEqual(plan.drawn_warnings(), (22, 12))
        self.assertFalse(plan.compared)
        self.assertFalse(plan.new_areas or plan.dropped or any(entry.new for entry in plan.entries))

    def test_a_wide_code_is_expanded_and_each_member_takes_its_strongest(self):
        # v6 cannot draw a wide area and one of its members in different colours.
        plan = self.plan([(1000, 21), (1010, 22), (3100, 0), (3110, 11)])
        self.assertEqual(plan.fills[1010], 22)
        self.assertEqual({plan.fills[code] for code in (1020, 1030, 1040, 1050)}, {21})
        self.assertEqual(plan.fills[3110], 11)
        self.assertEqual({plan.fills[code] for code in (3120, 3130, 3140)}, {0})
        self.assertEqual(plan.codes, (1000, 1010, 3100, 3110))

    def test_code_31_is_the_other_warning(self):
        plan = self.plan([(2010, 31)])
        self.assertEqual(plan.fills, {2010: 31})
        self.assertEqual(plan.entries[0].warning, 31)

    def test_unknown_areas_are_refused_as_in_v6(self):
        # Area 10000 and codes outside azarashi's tables (area 16383, warning 5), alone or beside valid pairs.
        for pairs in ([(10000, 20)], [(16383, 20)], [(2010, 5)], [(2010, 20), (10000, 20)], [(2010, 20), (2020, 5)]):
            with self.subTest(pairs=pairs), self.assertRaisesRegex(ValueError, 'Unknown marine area or warning'):
                self.plan(pairs)

    def test_the_previous_issuance_marks_new_warnings_and_dropped_areas(self):
        previous = issuance([(1000, 21), (2010, 20), (5110, 11)], hour=2, minute=35)
        plan = self.plan([(1010, 22), (1020, 21), (2010, 20), (6030, 20)], previous)
        self.assertTrue(plan.compared)
        new = {(entry.code, entry.warning) for entry in plan.entries if entry.new}
        # 1010 storm is new (gale before); 1020 gale and 2010 wind are not; 6030 is new.
        self.assertEqual(new, {(1010, 22), (6030, 20)})
        self.assertEqual(plan.new_areas, {1010, 6030})
        # 1030-1050 (members of 1000) and 5110 are no longer listed.
        self.assertEqual(plan.dropped_areas, {1030, 1040, 1050, 5110})
        self.assertEqual([item.code for item in plan.dropped], [1030, 1040, 1050, 5110])

    def test_a_wholly_dropped_wide_code_keeps_its_name(self):
        previous = issuance([(1000, 21), (2010, 20)], hour=2, minute=35)
        plan = self.plan([(2010, 20)], previous)
        self.assertEqual([(item.code, item.name) for item in plan.dropped], [(1000, '日本海北部及びオホーツク海南部')])
        self.assertEqual(plan.dropped_areas, {1010, 1020, 1030, 1040, 1050})

    def test_a_release_is_listed_not_dropped_nor_new(self):
        previous = issuance([(3110, 11)], hour=2, minute=35)
        plan = self.plan([(3100, 0)], previous)
        self.assertFalse(plan.dropped or plan.new_areas)
        self.assertEqual([(entry.code, entry.warning, entry.new) for entry in plan.entries], [(3100, 0, False)])

    def test_an_invalid_previous_issuance_is_not_compared(self):
        current = decode(issuance([(2010, 20), (3110, 11)]))
        alone = kinds.marine_plan(current)
        for name, previous in (
            ('unknown warning', issuance([(2010, 20), (2020, 5)], hour=2, minute=35)),
            ('area 10000', issuance([(10000, 20), (1010, 21)], hour=2, minute=35)),
            ('unknown area', issuance([(16383, 20)], hour=2, minute=35)),
            ('training', issuance([(1010, 20)], hour=2, minute=35, classification=7)),
            ('not older', issuance([(1010, 20)], hour=23, minute=59)),
        ):
            with self.subTest(previous=name):
                plan = kinds.marine_plan(current, decode(previous))
                self.assertFalse(plan.compared)
                self.assertEqual(plan, alone)


@unittest.skipUnless(HAS_RENDERER, 'image dependencies are not installed')
class DrawingTests(unittest.TestCase):
    def draw(self, current, previous=()):
        figure = layout.figure()
        self.addCleanup(figure.clear)
        plan = drawing.draw_marine(figure, decode(current), decode(previous))
        layout.validate(figure)
        texts = [item for item in figure.findobj(Text) if item.get_visible()]
        return figure, plan, texts

    def gids(self, figure, prefix):
        return sorted(item.get_gid() for item in figure.axes[0].patches if (item.get_gid() or '').startswith(prefix))

    def test_the_legend_shows_only_the_drawn_kinds(self):
        # Fog in 1110 is listed but wind fills it.
        figure, plan, texts = self.draw(issuance([(1110, 11), (1110, 20), (2010, 12)]))
        legend = [item.get_text() for item in texts if item.get_gid() == 'marine-legend']
        # Below the map, left of the locator and above the source line.
        renderer = figure.canvas.get_renderer()
        for item in texts:
            if item.get_gid() == 'marine-legend':
                box = item.get_window_extent(renderer)
                self.assertLess(box.x1, layout.LOCATOR_OBSTACLE[0] * layout.WIDTH)
                self.assertLess(box.y1, layout.BODY[1] * layout.HEIGHT)
                self.assertGreater(box.y0, 0.045 * layout.HEIGHT)
        self.assertEqual(legend, ['塗りの色', '風警報', 'うねり警報'])
        listed = [item.get_text() for item in texts if (item.get_gid() or '').startswith('marine-warning-')]
        self.assertIn('濃霧警報', listed)
        self.assertEqual(self.gids(figure, 'marine-new-'), [])
        self.assertEqual(self.gids(figure, 'marine-dropped-'), [])
        self.assertFalse(any('前回' in item.get_text() for item in texts))

    def test_the_fill_is_the_strongest_kinds_colour(self):
        figure, _, _ = self.draw(issuance([(1000, 21), (1010, 22)]))
        areas = {
            item.get_gid(): item for item in figure.axes[0].patches if (item.get_gid() or '').startswith('region-area-')
        }
        self.assertEqual(to_rgb(areas['region-area-1010'].get_facecolor()), to_rgb(kinds.COLORS[22]))
        self.assertAlmostEqual(areas['region-area-1010'].get_facecolor()[3], drawing.FILL_ALPHA)
        self.assertEqual(to_rgb(areas['region-area-1020'].get_facecolor()), to_rgb(kinds.COLORS[21]))

    def test_the_difference_is_drawn_with_a_previous_issuance(self):
        previous = issuance([(1000, 21), (5110, 11)], hour=2, minute=35)
        figure, plan, texts = self.draw(issuance([(1010, 22), (1020, 21), (6030, 20)]), previous)
        self.assertEqual(self.gids(figure, 'marine-new-edge-'), ['marine-new-edge-1010', 'marine-new-edge-6030'])
        # White on a dark band, so the edge also shows on the pale wind fill (6030).
        self.assertEqual(self.gids(figure, 'marine-new-shadow-'), ['marine-new-shadow-1010', 'marine-new-shadow-6030'])
        self.assertGreaterEqual(contrast(drawing.NEW_EDGE, kinds.COLORS[20]), 1.1)
        self.assertGreaterEqual(contrast(drawing.NEW_SHADOW, kinds.COLORS[20]), 7)
        self.assertGreaterEqual(contrast(drawing.NEW_EDGE, drawing.NEW_SHADOW), 7)
        dropped = self.gids(figure, 'marine-dropped-')
        self.assertEqual(dropped, [f'marine-dropped-{code}' for code in (1030, 1040, 1050, 5110)])
        for item in figure.axes[0].patches:
            if item.get_gid() in dropped:
                self.assertEqual(item.get_facecolor()[3], 0)
                self.assertNotEqual(item.get_linestyle(), '-')
        text = ''.join(item.get_text() for item in texts)
        self.assertIn('前回 11/08 11:35 発表との差', text)
        self.assertIn('今回は警報なし', text)
        self.assertEqual(text.count(drawing.NEW_MARK), 1 + 2)  # the key and two new warnings
        dropped_text = ''.join(item.get_text() for item in texts if item.get_gid() == 'marine-dropped')
        self.assertIn(kinds.marine_forecast_region[5110], dropped_text)

    def test_every_area_of_a_national_issuance_is_listed(self):
        pairs = [(code, (20, 21, 22, 12, 11, 10, 31, 23)[index % 8]) for index, code in enumerate(LEAVES)]
        figure, plan, texts = self.draw(issuance(pairs))
        text = ''.join(item.get_text() for item in texts)
        for code in LEAVES:
            self.assertIn(kinds.marine_forecast_region[code], text)
        self.assertEqual(len(plan.codes), len(LEAVES))

    def test_a_national_issuance_with_a_changed_previous_one_keeps_every_name_and_the_difference(self):
        # Seed 36: 37 pairs, 20 new areas and 11 dropped names (the most dropped of seeds 30-59).
        current, previous = national(36, 37)
        figure, plan, texts = self.draw(issuance(current), issuance(previous, hour=2, minute=35))
        self.assertTrue(plan.compared and plan.new_areas and plan.dropped)
        text = ''.join(item.get_text() for item in texts)
        for code, _ in current:
            self.assertIn(kinds.marine_forecast_region[code], text)
        for item in plan.dropped:
            self.assertIn(item.name, text)
        self.assertEqual(text.count(drawing.NEW_MARK), 1 + sum(entry.new for entry in plan.entries))
        self.assertEqual(len(self.gids(figure, 'marine-new-edge-')), len(plan.new_areas))
        self.assertEqual(len(self.gids(figure, 'marine-dropped-')), len(plan.dropped_areas))

    def test_the_compact_panel_breaks_lines_between_names(self):
        figure = layout.figure()
        self.addCleanup(figure.clear)
        names = [kinds.marine_forecast_region[code] for code in LEAVES]
        lines = drawing._wrap_names(figure, [drawing.NEW_MARK + name for name in names], 11, 360)
        self.assertEqual(''.join(lines), '・'.join(drawing.NEW_MARK + name for name in names))
        for line in lines:
            self.assertFalse(line.startswith('・'))
            self.assertLessEqual(layout._width(figure, line, 11), 360)


@unittest.skipUnless(HAS_RENDERER, 'image dependencies are not installed')
class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {case.slug: case for case in load_cases()}

    def test_the_recorded_issuances_render_with_and_without_the_previous_one(self):
        for frames in (CURRENT_FRAMES, CURRENT_FRAMES + PREVIOUS_FRAMES, PREVIOUS_FRAMES + CURRENT_FRAMES):
            with self.subTest(frames=frames), patch.object(v6, '_add_logo', wraps=v6._add_logo) as logo:
                result = v7.render(recorded(frames))
                self.assertEqual((result.category, result.decision.mode), ('Marine', 'map'))
                self.assertTrue(result.png.startswith(b'\x89PNG'))
                # The logo is drawn only when its corner shows background.
                logo.assert_called_once()

    def test_the_difference_needs_the_previous_issuance_in_the_url(self):
        with patch.object(v7, 'draw_marine', wraps=v7.draw_marine) as draw:
            v7.render(recorded(CURRENT_FRAMES))
            v7.render(recorded(CURRENT_FRAMES + PREVIOUS_FRAMES))
        (first, first_previous), (second, second_previous) = (call.args[1:] for call in draw.call_args_list)
        self.assertEqual(len(first), 3)
        self.assertEqual(first_previous, ())
        self.assertEqual([len(first), len(second_previous)], [3, 2])
        self.assertEqual({report.report_time for report in second}, {first[0].report_time})

    def test_only_the_latest_older_issuance_is_the_previous_one(self):
        records = [
            *issuance([(1010, 20)], hour=2, minute=35),
            *issuance([(2010, 20)]),  # 08:35 UTC, the example's time
            *issuance([(2020, 20)], hour=5, minute=35),
        ]
        with patch.object(v7, 'draw_marine', wraps=v7.draw_marine) as draw:
            v7.render(records)
        current, previous = draw.call_args.args[1:]
        self.assertEqual([report.marine_forecast_regions_raw for report in current], [[2010]])
        self.assertEqual([report.marine_forecast_regions_raw for report in previous], [[2020]])

    def test_national_sizes_with_a_changed_previous_issuance_stay_maps(self):
        for count in range(20, 38):
            current, previous = national(count, count)
            with self.subTest(count=count):
                result = v7.render(issuance(current) + issuance(previous, hour=2, minute=35))
                if result.decision.mode != 'map':
                    # Only a current issuance that is no map alone may be a summary.
                    self.assertEqual(v7.render(issuance(current)).decision.mode, 'summary')

    def test_a_difference_without_room_leaves_the_current_map(self):
        real = v7.draw_marine

        def no_room_for_the_difference(fig, current, previous):
            if previous:
                raise ValueError('Complete sidebar does not fit')
            return real(fig, current, previous)

        with patch.object(v7, 'draw_marine', side_effect=no_room_for_the_difference) as draw:
            result = v7.render(recorded(CURRENT_FRAMES + PREVIOUS_FRAMES))
        self.assertEqual(result.decision.mode, 'map')
        self.assertEqual([reason.code for reason in result.decision.reasons], ['layout_unavailable'])
        self.assertEqual([len(call.args[2]) for call in draw.call_args_list], [2, 0])

    def test_an_invalid_previous_issuance_leaves_the_current_map_without_a_difference(self):
        for previous in ([(2010, 20), (2020, 5)], [(10000, 20)]):
            with self.subTest(previous=previous):
                current = issuance([(2010, 20), (3110, 11)])
                result = v7.render(current + issuance(previous, hour=2, minute=35))
                self.assertEqual(result.decision, Decision('map'))
                # The same image as without the previous telegrams.
                self.assertEqual(result.png, v7.render(current).png)

    def test_a_wide_code_with_a_differently_coloured_member_is_a_map_in_v7_only(self):
        records = issuance([(3100, 0), (3110, 11)])
        self.assertEqual(v6.render(records).decision.mode, 'summary')
        self.assertEqual(v7.render(records).decision.mode, 'map')

    def test_code_31_is_drawn_in_v7_and_summarised_in_v6(self):
        records = issuance([(2010, 31)])
        self.assertEqual(v6.render(records).decision.mode, 'summary')
        self.assertEqual(v7.render(records).decision.mode, 'map')

    def test_other_records_are_v6_images(self):
        for slug in (
            'weather',
            'seismic-intensity',
            'tsunami-warning',
            'dcx-lalert',
            'nankai-advisory',
            'typhoon-track',
            'weather-cancel',
        ):
            case = self.cases[slug]
            # A Nankai image is drawn from one representative page.
            records = case.records[:1] if slug.startswith('nankai') else case.records
            with self.subTest(slug=slug):
                expected, actual = v6.render(records), v7.render(records)
                self.assertEqual(actual.png, expected.png)
                self.assertEqual((actual.category, actual.decision), (expected.category, expected.decision))

    def test_marine_cancellations_and_references_are_v6_images(self):
        cancelled = issuance([(2010, 20)], information=2)
        self.assertEqual(v7.render(cancelled).png, v6.render(cancelled).png)
        reference = issuance([(2010, 20)], hour=1)
        self.assertEqual(
            v7.render(cancelled, cancel_reference=reference).png, v6.render(cancelled, cancel_reference=reference).png
        )

    def test_unknown_areas_and_warnings_fall_back_to_v6s_summary(self):
        # Code 31 is in azarashi's table and v7 draws it; 5 is not, nor is area 10000.
        for pairs in ([(10000, 20)], [(2010, 5)], [(2010, 20), (2020, 5)]):
            with self.subTest(pairs=pairs):
                records = issuance(pairs)
                expected, actual = v6.render(records), v7.render(records)
                self.assertEqual(actual.decision, expected.decision)
                self.assertEqual(actual.decision.mode, 'summary')
                self.assertEqual(actual.png, expected.png)

    def test_mixed_classifications_are_refused_as_in_v6(self):
        records = [*issuance([(2010, 20)]), *issuance([(2010, 20)], hour=20, classification=7)]
        with self.assertRaisesRegex(ValueError, 'Mixed report announcements'):
            v6.render(records)
        with self.assertRaisesRegex(ValueError, 'Mixed report announcements'):
            v7.render(records)

    def test_w1_is_v6s_encoding(self):
        result = v7.render_webp(recorded(CURRENT_FRAMES + PREVIOUS_FRAMES))
        self.assertEqual((result.mime, result.decision.mode), ('image/webp', 'map'))
        case = self.cases['weather']
        self.assertEqual(v7.render_webp(case.records).data, v6.render_webp(case.records).data)

    def test_v5_and_v6_state_is_left_as_it_was(self):
        drawers = dict(v5.DRAWERS)
        v7.render(recorded(CURRENT_FRAMES + PREVIOUS_FRAMES))
        self.assertEqual(v5.DRAWERS, drawers)
        self.assertIsNone(layout.RESERVED_CORNER.get())


if __name__ == '__main__':
    unittest.main()
