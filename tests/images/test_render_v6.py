"""v6 is the v5 image with the logo in the bottom-right corner, and nothing else."""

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
from tests.images.test_image_bytes import CASES, cases
from tools.release.check_release_images import logo_only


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

    def test_a_left_out_logo_passes_but_a_different_one_fails(self):
        self.assertIs(logo_only(png(self.before), png(self.before), 'PNG'), False)
        self.after.putpixel((v6.LOGO_LEFT + 40, v6.LOGO_TOP + 40), (255, 0, 0, 255))
        with self.assertRaisesRegex(ValueError, 'differs from the logo'):
            logo_only(png(self.before), png(self.after), 'PNG')

    def test_the_format_and_size_are_checked(self):
        with self.assertRaisesRegex(ValueError, 'wrong format'):
            logo_only(png(self.before), png(self.after), 'WEBP')
        with self.assertRaisesRegex(ValueError, 'size'):
            logo_only(png(self.before), png(self.after.crop((0, 0, 1920, 1000))), 'PNG')


class RoomTests(unittest.TestCase):
    """The logo is left out when anything visible reaches its corner."""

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

    def test_a_translucent_veil_does_not_hide_the_map(self):
        self.fig.add_axes((0, 0, 1, 1))
        layout._rect(self.fig, 0, 0, 1, 1, layout.SEA, alpha=0.46)
        self.assertFalse(v6.has_room(self.fig))

    def test_only_the_v5_figure_takes_the_logo(self):
        fig = layout.figure()
        self.addCleanup(fig.clear)
        fig.set_dpi(100)
        with self.assertRaisesRegex(RuntimeError, '1920x1080'):
            v6._add_logo(fig)


class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = cases()

    def test_every_category_is_v5_with_the_logo(self):
        # Maps, the Nankai topic card and an unlocated cancellation card.
        for slug in CASES:
            with self.subTest(slug):
                before, after = v5.render(self.cases[slug]), v6.render(self.cases[slug])
                self.assertEqual((after.category, after.decision), (before.category, before.decision))
                self.assertTrue(logo_only(before.png, after.png, 'PNG'))
                pixels = rgba(before.png)[970:1066, 1790:1886].reshape(-1, 4).astype(int)
                values, counts = np.unique(pixels, axis=0, return_counts=True)
                # Only the panel's faint view of the map below it (grid, land) may differ.
                self.assertLessEqual(np.abs(pixels - values[counts.argmax()]).max(), 12)

    def test_w1_has_the_same_pixels_as_the_png(self):
        records = self.cases['nankai-advisory']
        png, webp = v6.render(records), v6.render_webp(records)
        self.assertEqual(webp.mime, 'image/webp')
        self.assertEqual((webp.category, webp.decision), (png.category, png.decision))
        self.assertTrue(np.array_equal(rgba(webp.data), rgba(png.png)))
        self.assertTrue(logo_only(v5.render(records).png, webp.data, 'WEBP'))

    def test_a_cancellation_over_a_map_keeps_the_v5_image(self):
        # It has no right panel: its map and locator reach the corner.
        records = self.cases['gallery-weather-cancel-area']
        before, after = v5.render(records).png, v6.render(records).png
        self.assertEqual(after, before)
        self.assertIs(logo_only(before, after, 'PNG'), False)

    def test_a_refused_bundle_is_refused_as_in_v5(self):
        with self.assertRaises(ValueError):
            v5.render(())
        with self.assertRaises(ValueError):
            v6.render(())


if __name__ == '__main__':
    unittest.main()
