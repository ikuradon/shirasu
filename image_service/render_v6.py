"""Version 6: the v5 image with the shirasu logo in the bottom-right corner.

The map, legend and text are drawn by v5's code (render_preview); the
finished figure gets the logo, on every image at the same place: below the
legend in the right panel, its right edge on the right edge of the 'SHIRASU'
header and its bottom edge on the source line. While v6 draws, that corner is
reserved (preview_wide_layout.RESERVED_CORNER): what would reach it moves
instead of the logo. A long legend ends above it (smaller text, as v5 fits
any sidebar), and a cancellation card's locator over a map moves up. Anything
else there makes the layout fall back as in v5 (layout.validate). Other
images are v5's pixels with the logo; tests/images/test_render_v6.py checks
both.
"""

from contextlib import contextmanager
from functools import lru_cache
import hashlib
from pathlib import Path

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


def _logo_bytes():
    data = LOGO.read_bytes()
    if hashlib.sha256(data).hexdigest() != LOGO_SHA256:
        raise RuntimeError('The logo does not match the reviewed asset')
    return data


@lru_cache(maxsize=1)
def verify_assets():
    v5.verify_assets()
    _logo_bytes()
    return True


@lru_cache(maxsize=1)
def _logo():
    """The logo as an 80x80 RGBA array; read once (the server preloads it), checked and decoded from the same bytes."""
    from io import BytesIO

    import numpy as np
    from PIL import Image

    with Image.open(BytesIO(_logo_bytes())) as source:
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


def corner():
    """The logo and its margin as figure fractions (left, bottom, right, top)."""
    square = _square()
    return (
        square.x0 / layout.WIDTH,
        square.y0 / layout.HEIGHT,
        square.x1 / layout.WIDTH,
        square.y1 / layout.HEIGHT,
    )


def has_room(fig):
    """Whether the logo's corner shows nothing but background.

    The figure, the right panel, a cancellation card's veil and the main map's
    land and sea are background. Text, the locator, legends and anything else
    must keep clear of the logo and its margin.
    """
    return not layout.corner_artists(fig, fig.canvas.get_renderer(), _square())


def _add_logo(fig):
    if fig.dpi != layout.DPI or tuple(fig.get_size_inches() * fig.dpi) != (layout.WIDTH, layout.HEIGHT):
        raise RuntimeError('The logo is placed on the 1920x1080 v5 figure only')
    if not has_room(fig):
        # The layout keeps the corner clear (layout.RESERVED_CORNER); a v6 image never lacks the logo.
        raise RuntimeError('Something visible reaches the logo corner')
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


@contextmanager
def _reserved():
    token = layout.RESERVED_CORNER.set(corner())
    try:
        yield
    finally:
        layout.RESERVED_CORNER.reset(token)


def render(records, *, cancel_reference=None):
    verify_assets()
    with _reserved():
        return v5._render(records, cancel_reference=cancel_reference, finish=_finish)


def render_webp(records, *, cancel_reference=None):
    """The same image in the frozen w1 profile, as v5 encodes it."""
    verify_webp_encoder()
    verify_assets()
    with _reserved():
        return v5._render(records, cancel_reference=cancel_reference, finish=_finish_webp)


def render_scene(records, *, cancel_reference=None):
    """The v6 layout without the logo, as PNG; for the release checks only.

    It is v5's image unless v6 moved something out of the logo corner.
    """
    verify_assets()
    with _reserved():
        return v5._render(records, cancel_reference=cancel_reference, finish=v5._finish)
