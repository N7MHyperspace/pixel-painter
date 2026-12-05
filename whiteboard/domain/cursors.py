"""Cursor state names, descriptions, and pixel-art rasterization."""

from __future__ import annotations

import math

from whiteboard.domain.board import Stroke


CURSOR_ART_SIZE = 32
CURSOR_HOTSPOT = (CURSOR_ART_SIZE // 2, CURSOR_ART_SIZE // 2)

CURSOR_STATES = (
    ("pen", "Pen ready", "Pointer is over the drawable board and no button is held."),
    ("drawing", "Drawing", "Left mouse button is drawing a stroke."),
    ("erasing", "Erasing", "Right mouse button is erasing a stroke."),
    ("panning", "Panning", "Middle mouse button is moving the board view."),
    ("navigator", "Navigator", "Pointer is over the board overview."),
    ("ui", "Interface", "Pointer is over the toolbar or another interface control."),
    ("outside_board", "Outside board", "Pointer is not over the drawable board."),
)


def rasterize_cursor(strokes: list[Stroke]) -> bytes:
    """Rasterize cursor strokes into a transparent RGBA32 image."""
    pixels = bytearray(CURSOR_ART_SIZE * CURSOR_ART_SIZE * 4)
    for stroke in strokes:
        if not stroke.points:
            continue
        segments = list(zip(stroke.points, stroke.points[1:]))
        if not segments:
            segments = [(stroke.points[0], stroke.points[0])]
        radius = max(0.5, stroke.brush.size / 2)
        for start, end in segments:
            _rasterize_segment(
                pixels, start, end, radius, stroke.brush.color, stroke.brush.shape
            )
    return bytes(pixels)


def _rasterize_segment(
    pixels: bytearray,
    start: tuple[float, float],
    end: tuple[float, float],
    radius: float,
    color: tuple[int, int, int, int],
    shape: str,
) -> None:
    x1, y1 = start
    x2, y2 = end
    left = max(0, int(math.floor(min(x1, x2) - radius)))
    right = min(CURSOR_ART_SIZE - 1, int(math.ceil(max(x1, x2) + radius)))
    top = max(0, int(math.floor(min(y1, y2) - radius)))
    bottom = min(CURSOR_ART_SIZE - 1, int(math.ceil(max(y1, y2) + radius)))
    dx, dy = x2 - x1, y2 - y1
    length_squared = dx * dx + dy * dy
    length = math.sqrt(length_squared)
    radius_squared = radius * radius

    for y in range(top, bottom + 1):
        for x in range(left, right + 1):
            px, py = float(x), float(y)
            if shape == "square":
                if length_squared == 0:
                    hit = abs(px - x1) <= radius and abs(py - y1) <= radius
                else:
                    along = ((px - x1) * dx + (py - y1) * dy) / length_squared
                    across = abs((px - x1) * dy - (py - y1) * dx) / length
                    extension = radius / length
                    hit = -extension <= along <= 1 + extension and across <= radius
            else:
                if length_squared == 0:
                    nearest_x, nearest_y = x1, y1
                else:
                    fraction = max(
                        0.0,
                        min(1.0, ((px - x1) * dx + (py - y1) * dy) / length_squared),
                    )
                    nearest_x = x1 + fraction * dx
                    nearest_y = y1 + fraction * dy
                hit = (px - nearest_x) ** 2 + (py - nearest_y) ** 2 <= radius_squared
            if hit:
                _blend_pixel(pixels, x, y, color)


def _blend_pixel(
    pixels: bytearray,
    x: int,
    y: int,
    color: tuple[int, int, int, int],
) -> None:
    offset = (y * CURSOR_ART_SIZE + x) * 4
    source_alpha = color[3]
    if source_alpha == 0:
        return
    destination_alpha = pixels[offset + 3]
    out_alpha = source_alpha + (destination_alpha * (255 - source_alpha) + 127) // 255
    if out_alpha == 0:
        return
    for channel in range(3):
        numerator = (
            color[channel] * source_alpha
            + (pixels[offset + channel] * destination_alpha * (255 - source_alpha) + 127)
            // 255
        )
        pixels[offset + channel] = min(255, numerator // out_alpha)
    pixels[offset + 3] = out_alpha
