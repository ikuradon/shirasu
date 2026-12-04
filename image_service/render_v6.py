"""Version 6: the v5 image with the shirasu logo in the bottom-right corner.

The map, legend and text are drawn by v5 (render_preview) unchanged; only the
finished figure gets the logo. It sits below the legend in the right panel:
its right edge meets the right edge of the 'SHIRASU' header and its bottom edge
the source line. Where something visible reaches that corner (a long legend,
or the map and locator of a cancellation card, which has no panel), the logo
is left out and the image is v5's. tests/images/test_render_v6.py checks
that no other pixel changes.
"""

from functools import lru_cache
import hashlib
from pathlib import Path

from matplotlib.axes import Axes
from matplotlib.patches import Rectangle
from matplotlib.transforms import Bbox

from image_service import preview_wide_layout as layout
from image_service import render_preview as v5


# assets/brand/watermark-80.png, built by tools/assets/build_brand_assets.py
# (80 px, 50 % opacity included). Changing it changes every v6 image.
LOGO = Path(__file__).resolve().parents[1] / 'assets' / 'brand' / 'watermark-80.png'
LOGO_SHA256 = 'b86128f15396309a9e8852149d5e0fc9f752e5b14ccaba4d0f6cd3aec7a32ce4'
LOGO_SIZE = 80
# Edges in image pixels from the top left (right and bottom exclusive): the right
# edge of the 'SHIRASU' header and the baseline row of the source line.
LOGO_RIGHT, LOGO_BOTTOM = 1878, 1058
LOGO_LEFT, LOGO_TOP = LOGO_RIGHT - LOGO_SIZE, LOGO_BOTTOM - LOGO_SIZE
# Nothing visible may come closer to the logo than this, in pixels.
LOGO_MARGIN = 8
# The right panel: 90 % opaque at this zorder, so what lies below it shows
# only faintly (map, grid). Labels, legend and bars are drawn above it.
PANEL_ZORDER, PANEL_ALPHA = 20, 0.9


@lru_cache(maxsize=1)
def verify_assets():
    v5.verify_assets()
    if hashlib.sha256(LOGO.read_bytes()).hexdigest() != LOGO_SHA256:
        raise RuntimeError('The logo does not match the reviewed asset')
    return True


@lru_cache(maxsize=1)
def _logo():
    """The logo as an 80x80 RGBA array; loaded once (the server preloads it)."""
    import numpy as np
    from PIL import Image

    verify_assets()
    with Image.open(LOGO) as source:
        if source.format != 'PNG' or source.mode != 'RGBA' or source.size != (LOGO_SIZE, LOGO_SIZE):
            raise RuntimeError('The logo is not an 80 px RGBA PNG')
        pixels = np.asarray(source).copy()
    pixels.setflags(write=False)
    return pixels


def _square():
    """The logo and its margin in display pixels (origin bottom left)."""
    return Bbox.from_extents(
        LOGO_LEFT - LOGO_MARGIN,
        layout.HEIGHT - LOGO_BOTTOM - LOGO_MARGIN,
        LOGO_RIGHT + LOGO_MARGIN,
        layout.HEIGHT - LOGO_TOP + LOGO_MARGIN,
    )


def _is_panel(artist, renderer, square):
    return (
        isinstance(artist, Rectangle)
        and artist.get_zorder() == PANEL_ZORDER
        and (artist.get_alpha() or 1) >= PANEL_ALPHA
        and artist.get_window_extent(renderer).contains(square.x0, square.y0)
        and artist.get_window_extent(renderer).contains(square.x1, square.y1)
    )


def has_room(fig):
    """Whether the logo's corner shows nothing but background.

    The figure background and the right panel are background, and so is
    whatever the panel covers there. Every other visible artist must keep
    clear of the logo and its margin.
    """
    renderer = fig.canvas.get_renderer()
    square = _square()
    artists = [*fig.axes, *fig.artists, *fig.lines, *fig.patches, *fig.texts, *fig.images, *fig.legends]
    panels = [artist for artist in artists if artist.get_visible() and _is_panel(artist, renderer, square)]
    for artist in artists:
        if not artist.get_visible() or artist in panels:
            continue
        if panels and artist.get_zorder() < PANEL_ZORDER:
            continue
        extent = artist.get_window_extent(renderer)
        if isinstance(artist, Axes) and not extent.overlaps(square):
            # Axes can draw labels outside their frame.
            extent = artist.get_tightbbox(renderer) or extent
        if extent.overlaps(square):
            return False
    return True


def _add_logo(fig):
    if fig.dpi != layout.DPI or tuple(fig.get_size_inches() * fig.dpi) != (layout.WIDTH, layout.HEIGHT):
        raise RuntimeError('The logo is placed on the 1920x1080 v5 figure only')
    if not has_room(fig):
        return
    # figimage offsets are pixels from the bottom left; the array's first row is its top.
    fig.figimage(_logo(), xo=LOGO_LEFT, yo=layout.HEIGHT - LOGO_BOTTOM, origin='upper', zorder=1000, resize=False)


def _finish(fig, category, decision):
    _add_logo(fig)
    return v5._finish(fig, category, decision)


def _finish_webp(fig, category, decision):
    _add_logo(fig)
    return v5._finish_webp(fig, category, decision)


def verify_webp_encoder():
    return v5.verify_webp_encoder()


def render(records, *, cancel_reference=None):
    verify_assets()
    return v5._render(records, cancel_reference=cancel_reference, finish=_finish)


def render_webp(records, *, cancel_reference=None):
    """The same image in the frozen w1 profile, as v5 encodes it."""
    verify_webp_encoder()
    verify_assets()
    return v5._render(records, cancel_reference=cancel_reference, finish=_finish_webp)
