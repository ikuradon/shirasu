"""v6 is the v5 image with the logo in the bottom-right corner, on every image.

What would reach the corner moves instead (a cancellation map's locator).
"""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from image_service import preview_wide_layout as layout
from image_service import render_preview as v5
from image_service import render_v6 as v6
from tests.images.test_image_bytes import cases
from tools.release.check_release_images import logo_only, v6_image


ROOT = Path(__file__).resolve().parents[2]


def rgba(data):
    with Image.open(BytesIO(data)) as image, image.convert('RGBA') as pixels:
        return np.asarray(pixels).copy()


class LogoAssetTests(unittest.TestCase):
    def tearDown(self):
        v6.verify_assets.cache_clear()

    def test_the_logo_is_the_brand_watermark_and_pinned(self):
        self.assertEqual(v6.LOGO, ROOT / 'assets/brand/watermark-80.png')
        self.assertEqual(sha256(v6.LOGO.read_bytes()).hexdigest(), v6.LOGO_SHA256)
        self.assertTrue(v6.verify_assets())
        v6.verify_assets.cache_clear()
        with patch.object(v6, 'LOGO_SHA256', '0' * 64), self.assertRaisesRegex(RuntimeError, 'reviewed asset'):
            v6.verify_assets()

    def test_the_logo_is_read_once_and_cannot_change(self):
        logo = v6._logo()
        self.assertIs(v6._logo(), logo)
        self.assertEqual(logo.shape, (80, 80, 4))
        self.assertFalse(logo.flags.writeable)
        # 50 % opacity is part of the asset.
        self.assertEqual(int(logo[..., 3].max()), 128)

    def test_the_corner_is_below_the_header_and_on_the_source_line(self):
        self.assertEqual((v6.LOGO_LEFT, v6.LOGO_TOP, v6.LOGO_RIGHT, v6.LOGO_BOTTOM), (1798, 978, 1878, 1058))
        self.assertEqual(round(layout.PANEL_RIGHT * layout.WIDTH), v6.LOGO_RIGHT)


def png(image):
    output = BytesIO()
    image.save(output, format='PNG')
    return output.getvalue()


class LogoOnlyTests(unittest.TestCase):
    """The release check that compares a v6 image with v5."""

    def setUp(self):
        self.before = Image.new('RGBA', (1920, 1080), (10, 13, 17, 255))
        self.after = self.before.copy()
        with Image.open(v6.LOGO) as logo:
            self.after.alpha_composite(logo.convert('RGBA'), (v6.LOGO_LEFT, v6.LOGO_TOP))

    def test_the_logo_over_v5_passes(self):
        self.assertTrue(logo_only(png(self.before), png(self.after), 'PNG'))

    def test_any_other_change_fails(self):
        self.after.putpixel((v6.LOGO_LEFT - 1, v6.LOGO_TOP), (11, 13, 17, 255))
        with self.assertRaisesRegex(ValueError, 'outside the logo'):
            logo_only(png(self.before), png(self.after), 'PNG')

    def test_a_missing_or_different_logo_fails(self):
        with self.assertRaisesRegex(ValueError, 'differs from the logo'):
            logo_only(png(self.before), png(self.before), 'PNG')
        self.after.putpixel((v6.LOGO_LEFT + 40, v6.LOGO_TOP + 40), (255, 0, 0, 255))
        with self.assertRaisesRegex(ValueError, 'differs from the logo'):
            logo_only(png(self.before), png(self.after), 'PNG')

    def test_the_format_and_size_are_checked(self):
        with self.assertRaisesRegex(ValueError, 'wrong format'):
            logo_only(png(self.before), png(self.after), 'WEBP')
        with self.assertRaisesRegex(ValueError, 'size'):
            logo_only(png(self.before), png(self.after.crop((0, 0, 1920, 1000))), 'PNG')


class CornerTests(unittest.TestCase):
    """Only background may show in the logo's corner."""

    def setUp(self):
        self.fig = layout.figure()
        self.addCleanup(self.fig.clear)

    def corner_text(self, **kwargs):
        x, y = (v6.LOGO_LEFT + 10) / layout.WIDTH, (layout.HEIGHT - v6.LOGO_BOTTOM + 10) / layout.HEIGHT
        return layout.text(self.fig, x, y, 'あ', 12, **kwargs)

    def test_an_empty_corner_has_room(self):
        self.assertTrue(v6.has_room(self.fig))

    def test_text_in_the_corner_leaves_no_room(self):
        self.corner_text()
        self.assertFalse(v6.has_room(self.fig))

    def test_text_beside_the_corner_needs_the_margin(self):
        x = (v6.LOGO_RIGHT + v6.LOGO_MARGIN - 2) / layout.WIDTH
        layout.text(self.fig, x, 0.05, 'あ', 12)
        self.assertFalse(v6.has_room(self.fig))

    def test_a_map_below_the_panel_is_background_but_text_above_it_is_not(self):
        self.fig.add_axes((0, 0, 1, 1))
        self.assertFalse(v6.has_room(self.fig))
        layout.panel(self.fig)
        self.assertTrue(v6.has_room(self.fig))
        self.corner_text()
        self.assertFalse(v6.has_room(self.fig))

    def test_the_main_map_under_a_veil_is_background_but_a_locator_and_place_names_are_not(self):
        ax = self.fig.add_axes((0, 0, 1, 1))
        ax._wide_map_view = object()  # as map_axes marks the main map
        layout._rect(self.fig, 0, 0, 1, 1, layout.SEA, alpha=0.46)
        self.assertTrue(v6.has_room(self.fig))
        x, y = ax.transData.inverted().transform((v6.LOGO_LEFT + 40, layout.HEIGHT - v6.LOGO_BOTTOM + 40))
        name = ax.text(x, y, 'x')
        self.assertFalse(v6.has_room(self.fig))
        name.remove()
        locator = self.fig.add_axes((0.79, 0.07, 0.17, 0.23))
        locator.set_axis_off()
        self.assertFalse(v6.has_room(self.fig))
        locator.set_position((0.79, v6.corner()[3] + 0.012, 0.17, 0.23))
        self.assertTrue(v6.has_room(self.fig))

    def test_a_layout_that_reaches_the_corner_is_refused(self):
        self.corner_text()
        layout.check_corner(self.fig)  # v5: nothing is reserved
        with v6._reserved(), self.assertRaisesRegex(ValueError, 'logo corner'):
            layout.check_corner(self.fig)
        self.assertIsNone(layout.RESERVED_CORNER.get())
        with self.assertRaisesRegex(RuntimeError, 'reaches the logo corner'):
            v6._add_logo(self.fig)

    def sidebar(self, count, *, reserved):
        fig = layout.figure()
        self.addCleanup(fig.clear)
        rows = [layout.Row(f'区域{index}', ('大雨警報',)) for index in range(count)]
        if reserved:
            with v6._reserved():
                layout.sidebar(fig, '発表対象区域', rows)
        else:
            layout.sidebar(fig, '発表対象区域', rows)
        return fig, min(label.get_fontsize() for label in fig.texts)

    def test_a_long_legend_ends_above_the_logo_in_smaller_text(self):
        # 11 rows reach the corner in v5; v6 draws them one size smaller.
        fig, size = self.sidebar(11, reserved=False)
        self.assertFalse(v6.has_room(fig))
        moved, smaller = self.sidebar(11, reserved=True)
        self.assertTrue(v6.has_room(moved))
        self.assertLess(smaller, size)
        # Where v5's text already ends above the corner, v6 keeps its size.
        for count in (10, 12):
            with self.subTest(count):
                (fig, size), (moved, same) = self.sidebar(count, reserved=False), self.sidebar(count, reserved=True)
                self.assertTrue(v6.has_room(fig) and v6.has_room(moved))
                self.assertEqual(same, size)

    def test_only_the_v5_figure_takes_the_logo(self):
        fig = layout.figure()
        self.addCleanup(fig.clear)
        fig.set_dpi(100)
        with self.assertRaisesRegex(RuntimeError, '1920x1080'):
            v6._add_logo(fig)


def corner_is_plain(png_data):
    """The logo's square in an image without it shows only background."""
    pixels = rgba(png_data)[970:1066, 1790:1886].reshape(-1, 4).astype(int)
    values, counts = np.unique(pixels, axis=0, return_counts=True)
    # Only a faint view of the map (under the panel or the veil) may differ.
    return np.abs(pixels - values[counts.argmax()]).max() <= 12


class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = cases()

    def test_each_layout_is_v5_with_the_logo(self):
        # A map with the panel, the Nankai topic card and an unlocated cancellation
        # card. The byte baseline pins every category's v6 image.
        for slug in ('tsunami-warning', 'nankai-advisory', 'weather-cancel'):
            with self.subTest(slug):
                before, after = v5.render(self.cases[slug]), v6.render(self.cases[slug])
                self.assertEqual((after.category, after.decision), (before.category, before.decision))
                self.assertTrue(logo_only(before.png, after.png, 'PNG'))
                self.assertTrue(corner_is_plain(before.png))
                self.assertFalse(v6_image(self.cases[slug], before.png, after.png, 'PNG'))

    def test_w1_has_the_same_pixels_as_the_png(self):
        records = self.cases['nankai-advisory']
        png, webp = v6.render(records), v6.render_webp(records)
        self.assertEqual(webp.mime, 'image/webp')
        self.assertEqual((webp.category, webp.decision), (png.category, png.decision))
        self.assertTrue(np.array_equal(rgba(webp.data), rgba(png.png)))
        self.assertTrue(logo_only(v5.render(records).png, webp.data, 'WEBP'))

    def test_a_cancellation_over_a_map_moves_its_locator_above_the_logo(self):
        for slug in ('gallery-weather-cancel-area', 'gallery-weather-cancel-reference'):
            with self.subTest(slug):
                records = self.cases[slug]
                before, after = v5.render(records), v6.render(records)
                self.assertEqual((after.category, after.decision), (before.category, before.decision))
                self.assertEqual(after.decision.mode, 'map')
                scene = v6.render_scene(records).png
                self.assertNotEqual(scene, before.png)
                self.assertTrue(corner_is_plain(scene))
                self.assertTrue(logo_only(scene, after.png, 'PNG'))
                self.assertTrue(v6_image(records, before.png, after.png, 'PNG'))
                webp = v6.render_webp(records).data
                self.assertTrue(v6_image(records, before.png, webp, 'WEBP'))

    def drawn(self, renderer, slug):
        """The figure of a case just before it is finished (it is cleared after)."""
        found, original = [], renderer._finish

        def finish(fig, category, decision):
            found.append(fig)
            self.inspect(fig)
            return original(fig, category, decision)

        with patch.object(renderer, '_finish', finish):
            renderer.render(self.cases[slug])
        self.assertEqual(len(found), 1)

    def test_the_moved_locator_clears_the_logo_the_map_names_and_the_text(self):
        def inspect(fig):
            renderer = fig.canvas.get_renderer()
            (locator,) = [ax for ax in fig.axes if ax.get_gid() == 'preview-locator']
            labels = [label for label in fig.texts if label.get_gid() == 'wide-locator']
            self.assertEqual(len(labels), 2)
            boxes = [locator.get_window_extent(renderer), *(label.get_window_extent(renderer) for label in labels)]
            # Above the logo and its margin, still at the right edge.
            self.assertGreater(min(box.y0 for box in boxes), v6._square().y1)
            self.assertAlmostEqual(locator.get_position().x1, 0.96)
            (main,) = [ax for ax in fig.axes if getattr(ax, '_wide_map_view', None) is not None]
            others = [
                label.get_window_extent(renderer)
                for label in (*fig.texts, *main.texts)
                if label not in labels and label.get_visible() and label.get_text()
            ]
            self.assertGreater(len(others), 5)
            for box in boxes:
                self.assertFalse([other for other in others if box.overlaps(other)])
            self.assertTrue(v6.has_room(fig))

        self.inspect = inspect
        for slug in ('gallery-weather-cancel-area', 'gallery-weather-cancel-reference'):
            with self.subTest(slug):
                self.drawn(v6, slug)

    def test_v5_keeps_the_locator_in_the_corner(self):
        def inspect(fig):
            (locator,) = [ax for ax in fig.axes if ax.get_gid() == 'preview-locator']
            self.assertAlmostEqual(locator.get_position().y0, 0.07)
            self.assertFalse(v6.has_room(fig))

        self.inspect = inspect
        self.drawn(v5, 'gallery-weather-cancel-area')

    def test_a_refused_bundle_is_refused_as_in_v5(self):
        with self.assertRaises(ValueError):
            v5.render(())
        with self.assertRaises(ValueError):
            v6.render(())


if __name__ == '__main__':
    unittest.main()
