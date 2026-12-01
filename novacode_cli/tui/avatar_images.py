"""Sixel lifecycle fixes for the Python 3.11-compatible textual-image release.

The animated avatar was the largest single source of UI freezes in the field
(freeze.log: 168 s over 68 freezes). Three causes, each fixed here:

* textual-image recomposes its child on every ``image`` change, so the
  per-widget cache died at every frame flip and each flip re-encoded the frame
  (PIL scale + quantize + sixel encode per row) on the UI thread. Frames are now
  swapped in place (:meth:`SixelAvatarImage.show`) and encoded rows are cached
  per frame and geometry at module level.
* The cache key included the compositor's crop, which varies between repaints;
  rows are now encoded for the full height and any crop is cut from them.
* Encoding happens in a worker thread. Until a frame is ready the previous one
  stays on screen, and once the geometry is known every frame is pre-encoded
  in the background.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from rich.control import Control
from rich.segment import Segment
from rich.style import Style
from textual.dom import NoScreen
from textual.strip import Strip
from textual_image._geometry import ImageSize
from textual_image._pixeldata import PixelData, PixelMeta
from textual_image._sixel import image_to_sixels
from textual_image._terminal import get_cell_size
from textual_image.widget import SixelImage
from textual_image.widget._base import Image as BaseImage
from textual_image.widget.sixel import _ImageSixelImpl

logger = logging.getLogger("nova.tui.avatar_images")

#: Encoded frames kept: 24 avatar frames at a couple of geometries (a resize
#: changes the geometry), bounded so repeated resizes cannot grow it forever.
_CACHED_FRAMES = 64
_rows: OrderedDict[tuple, list[str]] = OrderedDict()
_pending: set[tuple] = set()
_lock = threading.Lock()
#: All frames, for pre-encoding once the geometry is known (set by avatar.py).
frames_source: Callable[[], list[Any]] | None = None


def _encode_rows(image: Any, pixel_size: tuple[int, int], geometry: tuple) -> list[str]:  # noqa: ANN401
    """Sixel data for every cell row of *image* at *geometry* (any thread)."""
    content_size, sizes, background, options, x, width = geometry
    scaled = PixelData(image).scaled(*pixel_size)
    rows = []
    for row in range(content_size.height):
        band = scaled.cropped(
            x * sizes.width,
            row * sizes.height,
            (x + width) * sizes.width,
            (row + 1) * sizes.height,
        )
        rows.append(image_to_sixels(band.pil_image, options, background))
    return rows


def _store(key: tuple, rows: list[str]) -> None:
    with _lock:
        _rows[key] = rows
        _rows.move_to_end(key)
        while len(_rows) > _CACHED_FRAMES:
            _rows.popitem(last=False)


def cached_rows(image: Any, geometry: tuple) -> list[str] | None:  # noqa: ANN401
    with _lock:
        rows = _rows.get((id(image), geometry))
        if rows is not None:
            _rows.move_to_end((id(image), geometry))
        return rows


class _SixelStrip(Strip):
    """Keep graphics attached when Textual divides or crops a terminal row."""

    def __init__(self, strip, sixel, origin, start):
        super().__init__(strip, strip.cell_length)
        self._sixel = sixel
        self._origin = origin
        self._start = start

    def render(self, console):
        if not self.cell_length:
            return ""
        # Trailing zero-width Segments are discarded by Rich's Segment.divide.
        return (
            super().render(console)
            + Control.move_to(*self._origin).segment.text
            + self._sixel
            + Control.move_to(self._start + self.cell_length, self._origin[1]).segment.text
        )

    def divide(self, cuts):
        parts = []
        start = self._start
        for strip in super().divide(cuts):
            parts.append(_SixelStrip(strip, self._sixel, self._origin, start))
            start += strip.cell_length
        return parts

    def crop(self, start, end=None):
        strip = super().crop(start, end)
        return _SixelStrip(strip, self._sixel, self._origin, self._start + max(0, start))


class _AvatarSixelData(_ImageSixelImpl):
    """Render independently repaintable pixel bands rather than one trailing image."""

    _shown: tuple | None = None  # (geometry, rows) last painted: shown until the next is ready

    def _pixel_size(self, sizes: Any) -> tuple[int, int]:  # noqa: ANN401
        styled_width, styled_height = self.parent._get_styled_size()
        meta = PixelMeta(self.image)
        size = ImageSize(meta.width, meta.height, width=styled_width, height=styled_height)
        return size.get_pixel_size(self.content_size.width, self.content_size.height, sizes)

    def render_lines(self, crop):
        try:
            if self.image is None or not self.screen.is_active:
                return []
        except NoScreen:
            return []
        sizes = get_cell_size()
        geometry = (
            self.content_size,
            sizes,
            self._get_background_rgba(),
            self._sixel_options,
            crop.x,
            crop.width,
        )
        rows = cached_rows(self.image, geometry)
        if rows is None:
            self._encode_later(self.image, geometry, self._pixel_size(sizes))
            if self._shown is not None and self._shown[0] == geometry:
                rows = self._shown[1]  # the previous frame, until this one is ready
        if rows is None:
            return []
        self._shown = (geometry, rows)
        _, color = self.background_colors
        clear = Strip([Segment(" " * crop.width, Style(bgcolor=color.rich_color))], crop.width)
        strips = []
        for row in range(crop.y, min(crop.bottom, len(rows))):
            origin = (self.region.x + crop.x, self.region.y + row)
            strips.append(_SixelStrip(clear, rows[row], origin, origin[0]))
        return strips

    def _encode_later(self, image: Any, geometry: tuple, pixel_size: tuple[int, int]) -> None:  # noqa: ANN401
        """Encode in a worker thread, then repaint; also pre-encode every frame."""
        key = (id(image), geometry)
        if key in _pending:
            return
        _pending.add(key)
        others = [frame for frame in (frames_source() if frames_source else []) if frame is not image]

        def work() -> None:
            _store(key, _encode_rows(image, pixel_size, geometry))
            for frame in others:  # the rest of the animation, at the same geometry
                other = (id(frame), geometry)
                if cached_rows(frame, geometry) is None and other not in _pending:
                    _store(other, _encode_rows(frame, pixel_size, geometry))

        def done(future: asyncio.Future) -> None:
            _pending.discard(key)
            if future.exception() is not None:
                logger.debug("avatar frame encode failed", exc_info=future.exception())
                return
            if self.is_attached:
                self.refresh()

        try:
            future = asyncio.get_running_loop().run_in_executor(None, work)
        except RuntimeError:  # no loop (tests rendering directly): encode now
            _store(key, _encode_rows(image, pixel_size, geometry))
            _pending.discard(key)
            return
        future.add_done_callback(done)


class SixelAvatarImage(SixelImage, Renderable=SixelImage._Renderable):
    """Use the upstream encoder, crop and cache with corrected repaint behavior."""

    def compose(self):
        yield _AvatarSixelData(self.image, self._sixel_options)

    def show(self, image: Any) -> None:  # noqa: ANN401
        """Switch to another frame without recomposing (which discards the cache)."""
        BaseImage.image.fset(self, image)
        for child in self.children:
            if isinstance(child, _AvatarSixelData):
                child.image = image
                child.refresh()
