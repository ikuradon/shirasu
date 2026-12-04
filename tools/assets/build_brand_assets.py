"""Build the shirasu logo files in assets/brand/ from geometry written here.

The logo (round 2, design F) is a speech bubble with a shirasu inside, reached by
radio waves from a small satellite: the fish, the satellite and 'shirasu' (to let
people know) in one mark. Everything is plain polygons, so the SVG files are written
as text and the PNG/ICO files are drawn with Pillow only (no SVG renderer), which
keeps the output reproducible: tests/assets/test_brand_assets.py builds them again
and compares.

    python -B -m tools.assets.build_brand_assets [--output assets/brand]
"""

import argparse
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
import math
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'assets' / 'brand'

NAVY = '#0E1A2E'
IVORY = '#F3EEE4'
AMBER = '#F2B544'
AMBER_ON_LIGHT = '#C98212'
BLACK = '#111111'
WHITE = '#FFFFFF'

# Opacity and size of the corner mark on post images (1920x1080), as proposed.
WATERMARK_OPACITY = 0.5
WATERMARK_SIZE = 80

Point = tuple[float, float]
Contour = list[Point]


@dataclass(frozen=True)
class Shape:
    role: str  # 'main' or 'accent'
    contours: tuple[Contour, ...]  # filled with the even-odd rule


# ------------------------------------------------------------------ geometry


def circle(cx: float, cy: float, r: float, n: int = 48) -> Contour:
    return [(cx + r * math.cos(2 * math.pi * i / n), cy + r * math.sin(2 * math.pi * i / n)) for i in range(n)]


def polar(cx: float, cy: float, r: float, degrees: float) -> Point:
    return cx + r * math.cos(math.radians(degrees)), cy + r * math.sin(math.radians(degrees))


def arc_points(cx: float, cy: float, r: float, a0: float, a1: float, n: int) -> Contour:
    return [polar(cx, cy, r, a0 + (a1 - a0) * i / n) for i in range(n + 1)]


def rounded_rect(x0: float, y0: float, x1: float, y1: float, r: float, pointer: Contour = ()) -> Contour:
    """Clockwise rounded rectangle; `pointer` points are inserted along the bottom edge (right to left)."""
    n = 12
    points = arc_points(x1 - r, y0 + r, r, -90, 0, n)
    points += arc_points(x1 - r, y1 - r, r, 0, 90, n)
    points += list(pointer)
    points += arc_points(x0 + r, y1 - r, r, 90, 180, n)
    points += arc_points(x0 + r, y0 + r, r, 180, 270, n)
    return points


def thick_arc(cx: float, cy: float, r: float, width: float, a0: float, a1: float) -> Contour:
    """A stroked arc with round caps."""
    h = width / 2
    outer = arc_points(cx, cy, r + h, a0, a1, 24)
    inner = arc_points(cx, cy, r - h, a1, a0, 24)
    end_cap = arc_points(*polar(cx, cy, r, a1), h, a1, a1 + 180, 8)
    start_cap = arc_points(*polar(cx, cy, r, a0), h, a0 + 180, a0 + 360, 8)
    return outer + end_cap[1:-1] + inner + start_cap[1:-1]


def transform(points: Iterable[Point], dx: float, dy: float, angle: float = 0.0, scale: float = 1.0) -> Contour:
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return [(dx + scale * (x * c - y * s), dy + scale * (x * s + y * c)) for x, y in points]


def fish_width(t: float, hw: float) -> float:
    knee = 0.80
    if t <= knee:
        return hw * (0.30 + 0.70 * (t / knee) ** 0.8)
    u = (t - knee) / (1 - knee)
    return hw * math.sqrt(max(0.0, 1 - u * u))


def fish(tail: Point, head: Point, hw: float, eye: bool = True) -> tuple[Contour, ...]:
    """A slender shirasu from tail to head with a forked tail fin and, optionally, an eye hole."""
    length = math.dist(tail, head)
    tx, ty = (head[0] - tail[0]) / length, (head[1] - tail[1]) / length
    nx, ny = -ty, tx
    samples = 48
    left, right = [], []
    for i in range(samples + 1):
        t = i / samples
        x, y = tail[0] + (head[0] - tail[0]) * t, tail[1] + (head[1] - tail[1]) * t
        w = fish_width(t, hw)
        left.append((x + nx * w, y + ny * w))
        right.append((x - nx * w, y - ny * w))
    fl, fw = hw * 2.1, hw * 1.25
    x0, y0 = tail
    fin = [
        (x0 - tx * fl - nx * fw, y0 - ty * fl - ny * fw),
        (x0 - tx * fl * 0.45, y0 - ty * fl * 0.45),
        (x0 - tx * fl + nx * fw, y0 - ty * fl + ny * fw),
    ]
    body = left + right[::-1] + fin
    if not eye:
        return (body,)
    ex, ey = tail[0] + (head[0] - tail[0]) * 0.86, tail[1] + (head[1] - tail[1]) * 0.86
    return (body, circle(ex, ey, hw * 0.46, 32))


def satellite(cx: float, cy: float, scale: float, angle: float) -> list[Shape]:
    """A small satellite: two solar panels (accent) on a strut, and a square body (main)."""

    def rect(x0: float, y0: float, x1: float, y1: float, r: float) -> Contour:
        return transform(rounded_rect(x0, y0, x1, y1, r), cx, cy, angle, scale)

    panels = (rect(-58, -13, -20, 13, 3), rect(20, -13, 58, 13, 3), rect(-22, -3, 22, 3, 0.01))
    return [Shape('accent', (p,)) for p in panels] + [Shape('main', (rect(-15, -15, 15, 15, 5),))]


def mark_full() -> list[Shape]:
    """The logo: bubble outline, shirasu inside, radio waves from a satellite at the top right."""
    pointer = [(178, 396), (96, 454), (118, 396)]
    outer = rounded_rect(64, 196, 372, 396, 64, pointer)
    inner = rounded_rect(90, 222, 346, 370, 38)
    shapes = [Shape('main', (outer, inner)), Shape('main', fish((146, 304), (326, 290), 19))]
    shapes += [Shape('accent', (thick_arc(424, 118, r, 15, 102, 168),)) for r in (54, 92)]
    shapes += satellite(424, 118, 0.95, 45)
    return shapes


def mark_small() -> list[Shape]:
    """For 16-48 px: a solid bubble with the shirasu cut out; no satellite, no eye."""
    pointer = [(214, 392), (84, 480), (124, 392)]
    outer = rounded_rect(40, 88, 472, 392, 96, pointer)
    return [Shape('main', (outer, *fish((150, 244), (420, 232), 50, eye=False)))]


# ------------------------------------------------------------------ layout


@dataclass(frozen=True)
class Placement:
    scale: float
    dx: float
    dy: float

    def apply(self, contour: Contour) -> Contour:
        return [(self.dx + x * self.scale, self.dy + y * self.scale) for x, y in contour]


def bounds(shapes: list[Shape]) -> tuple[float, float, float, float]:
    xs = [x for s in shapes for c in s.contours for x, _ in c]
    ys = [y for s in shapes for c in s.contours for _, y in c]
    return min(xs), min(ys), max(xs), max(ys)


def fit_box(shapes: list[Shape], size: float, margin: float) -> Placement:
    """Fit the bounding box inside the square with a margin (fraction of the side)."""
    x0, y0, x1, y1 = bounds(shapes)
    scale = size * (1 - 2 * margin) / max(x1 - x0, y1 - y0)
    return Placement(scale, size / 2 - scale * (x0 + x1) / 2, size / 2 - scale * (y0 + y1) / 2)


def fit_circle(shapes: list[Shape], size: float, radius: float) -> Placement:
    """Fit every point within `radius` (fraction of the half side) of the centre: safe for a round crop."""
    points = [p for s in shapes for c in s.contours for p in c]
    # Approximate smallest enclosing circle (Badoiu-Clarkson): step towards the farthest point.
    x0, y0, x1, y1 = bounds(shapes)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    for i in range(400):
        fx, fy = max(points, key=lambda p: math.hypot(p[0] - cx, p[1] - cy))
        cx, cy = cx + (fx - cx) / (i + 2), cy + (fy - cy) / (i + 2)
    far = max(math.hypot(x - cx, y - cy) for x, y in points)
    scale = radius * size / 2 / far
    return Placement(scale, size / 2 - scale * cx, size / 2 - scale * cy)


@dataclass(frozen=True)
class Variant:
    name: str
    shapes: Callable[[], list[Shape]]
    colors: dict[str, str]
    fit: Callable[[list[Shape]], Placement]  # in a 512 x 512 frame
    background: str = ''  # 'square', 'rounded' or 'disc', filled with colors['bg']
    opacity: float = 1.0


DARK = {'main': IVORY, 'accent': AMBER, 'bg': NAVY}
LIGHT = {'main': NAVY, 'accent': AMBER_ON_LIGHT}
FIT_LOGO = partial(fit_box, size=512, margin=0.04)
FIT_ROUND = partial(fit_circle, size=512, radius=0.86)

VARIANTS = {
    v.name: v
    for v in (
        Variant('logo', mark_full, {'main': IVORY, 'accent': AMBER}, FIT_LOGO),
        Variant('logo-on-light', mark_full, LIGHT, FIT_LOGO),
        Variant('logo-mono', mark_full, {'main': BLACK, 'accent': BLACK}, FIT_LOGO),
        Variant('logo-mono-white', mark_full, {'main': WHITE, 'accent': WHITE}, FIT_LOGO),
        Variant('icon', mark_full, DARK, FIT_ROUND, background='square'),
        Variant('logo-small', mark_small, DARK, partial(fit_box, size=512, margin=0.10), background='rounded'),
        Variant(
            'watermark',
            mark_full,
            DARK,
            FIT_ROUND,
            background='disc',
            opacity=WATERMARK_OPACITY,
        ),
    )
}


def placed(variant: Variant) -> list[tuple[str, tuple[Contour, ...]]]:
    """Background and shapes in the 512 frame as (color, contours)."""
    shapes = variant.shapes()
    place = variant.fit(shapes)
    out = []
    if variant.background == 'square':
        out.append((variant.colors['bg'], (rounded_rect(0, 0, 512, 512, 0.01),)))
    elif variant.background == 'rounded':
        out.append((variant.colors['bg'], (rounded_rect(0, 0, 512, 512, 96),)))
    elif variant.background == 'disc':
        out.append((variant.colors['bg'], (circle(256, 256, 256, 96),)))
    out += [(variant.colors[s.role], tuple(place.apply(c) for c in s.contours)) for s in shapes]
    return out


# ------------------------------------------------------------------ output


def svg(variant: Variant) -> str:
    paths = []
    for color, contours in placed(variant):
        d = ' '.join('M' + ' L'.join(f'{x:.1f} {y:.1f}' for x, y in c) + ' Z' for c in contours)
        paths.append(f'<path fill="{color}" fill-rule="evenodd" d="{d}"/>')
    body = '\n'.join(paths)
    if variant.opacity < 1:
        body = f'<g opacity="{variant.opacity:g}">\n{body}\n</g>'
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512">\n'
        f'<title>shirasu</title>\n{body}\n</svg>\n'
    )


def raster(variant: Variant, size: int) -> Image.Image:
    """Draw with supersampling and an even-odd fill per shape, then reduce to `size`."""
    factor = max(4, 2048 // size)
    big = size * factor
    k = big / 512
    canvas = Image.new('RGBA', (big, big), (0, 0, 0, 0))
    for color, contours in placed(variant):
        mask = Image.new('L', (big, big), 0)
        for contour in contours:
            layer = Image.new('L', (big, big), 0)
            ImageDraw.Draw(layer).polygon([(x * k, y * k) for x, y in contour], fill=255)
            mask = ImageChops.difference(mask, layer)
        canvas.paste(Image.new('RGBA', (big, big), color), (0, 0), mask)
    small = canvas.convert('RGBa').resize((size, size), Image.Resampling.BOX).convert('RGBA')
    if variant.opacity < 1:
        small.putalpha(small.getchannel('A').point(lambda a: round(a * variant.opacity)))
    return small


PNGS = {
    'icon-512.png': ('icon', 512),
    'icon-1024.png': ('icon', 1024),
    'apple-touch-icon.png': ('icon', 180),
    'logo-512.png': ('logo', 512),
    'logo-on-light-512.png': ('logo-on-light', 512),
    'logo-mono-512.png': ('logo-mono', 512),
    'favicon-16.png': ('logo-small', 16),
    'favicon-32.png': ('logo-small', 32),
    'watermark-80.png': ('watermark', WATERMARK_SIZE),
    'watermark-160.png': ('watermark', WATERMARK_SIZE * 2),
}
ICO_SIZES = (16, 32, 48)


def overview(images: dict[str, Image.Image]) -> Image.Image:
    """One sheet for review: dark row and light row, no text."""
    sheet = Image.new('RGBA', (1200, 640), '#15161A')
    sheet.paste(Image.new('RGBA', (1200, 320), '#F4F4F5'), (0, 320))
    disc = Image.new('L', (1024, 1024), 0)
    ImageDraw.Draw(disc).ellipse((0, 0, 1023, 1023), fill=255)
    icon = images['icon-1024.png'].resize((240, 240), Image.Resampling.LANCZOS)
    for y in (40, 360):
        sheet.paste(icon, (40, y), disc.resize((240, 240), Image.Resampling.LANCZOS))
    sheet.alpha_composite(images['logo-512.png'].resize((240, 240), Image.Resampling.LANCZOS), (320, 40))
    sheet.alpha_composite(images['logo-on-light-512.png'].resize((240, 240), Image.Resampling.LANCZOS), (320, 360))
    sheet.alpha_composite(images['logo-mono-512.png'].resize((240, 240), Image.Resampling.LANCZOS), (600, 360))
    favicon = images['favicon-32.png'].resize((128, 128), Image.Resampling.NEAREST)
    sheet.alpha_composite(favicon, (640, 96))
    sheet.alpha_composite(images['favicon-32.png'], (800, 144))
    sheet.alpha_composite(images['favicon-16.png'], (850, 152))
    for y in (120, 440):
        sheet.alpha_composite(images['watermark-80.png'], (1040, y))
    return sheet.convert('RGB')


def build(output: Path) -> list[Path]:
    output.mkdir(parents=True, exist_ok=True)
    written = []
    for name, variant in VARIANTS.items():
        path = output / f'{name}.svg'
        path.write_text(svg(variant), encoding='utf-8', newline='\n')
        written.append(path)
    images = {}
    for name, (variant, size) in PNGS.items():
        image = raster(VARIANTS[variant], size)
        if name in ('icon-512.png', 'icon-1024.png', 'apple-touch-icon.png'):
            image = image.convert('RGB')
        images[name] = image
        image.save(output / name, optimize=True)
        written.append(output / name)
    frames = [raster(VARIANTS['logo-small'], s) for s in ICO_SIZES]
    frames[-1].save(output / 'favicon.ico', sizes=[(s, s) for s in ICO_SIZES], append_images=frames[:-1])
    (output / 'favicon.svg').write_text(svg(VARIANTS['logo-small']), encoding='utf-8', newline='\n')
    overview(images).save(output / 'overview.png', optimize=True)
    written += [output / 'favicon.ico', output / 'favicon.svg', output / 'overview.png']
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    for path in build(args.output):
        print(path)


if __name__ == '__main__':
    main()
