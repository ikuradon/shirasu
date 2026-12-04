"""The logo files in assets/brand/ are what tools/assets/build_brand_assets.py builds."""

from pathlib import Path
import tempfile
import unittest

from PIL import Image, ImageChops

from tools.assets import build_brand_assets as brand


# Pillow's resampling may round differently on another CPU; the drawing itself is fixed.
PIXEL_TOLERANCE = 2


def frames(path: Path) -> list[Image.Image]:
    with Image.open(path) as image:
        if path.suffix == '.ico':
            if set(image.ico.sizes()) != {(s, s) for s in brand.ICO_SIZES}:
                raise AssertionError(f'{path.name}: frame sizes {sorted(image.ico.sizes())}')
            return [image.ico.getimage((s, s)).convert('RGBA') for s in brand.ICO_SIZES]
        return [image.convert('RGBA')]


class BrandAssetsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.built = Path(cls.directory.name)
        brand.build(cls.built)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_committed_files_are_exactly_the_built_set(self):
        self.assertEqual(
            sorted(p.name for p in brand.OUTPUT.iterdir() if p.name != 'README.md'),
            sorted(p.name for p in self.built.iterdir()),
        )

    def test_svg_files_match_byte_for_byte(self):
        for path in sorted(self.built.glob('*.svg')):
            with self.subTest(path.name):
                self.assertEqual((brand.OUTPUT / path.name).read_bytes(), path.read_bytes())

    def test_raster_files_match_pixel_for_pixel(self):
        for path in sorted([*self.built.glob('*.png'), *self.built.glob('*.ico')]):
            with self.subTest(path.name):
                committed, rebuilt = frames(brand.OUTPUT / path.name), frames(path)
                self.assertEqual([f.size for f in committed], [f.size for f in rebuilt])
                for a, b in zip(committed, rebuilt, strict=True):
                    extrema = ImageChops.difference(a, b).getextrema()
                    self.assertLessEqual(max(high for _, high in extrema), PIXEL_TOLERANCE)

    def test_icon_fits_a_round_crop(self):
        for name in ('icon', 'watermark'):
            with self.subTest(name):
                for _, contours in brand.placed(brand.VARIANTS[name])[1:]:
                    for x, y in (p for c in contours for p in c):
                        self.assertLessEqual(((x - 256) ** 2 + (y - 256) ** 2) ** 0.5, 256 * 0.87)


if __name__ == '__main__':
    unittest.main()
