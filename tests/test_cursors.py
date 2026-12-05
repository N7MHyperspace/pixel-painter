import unittest

from whiteboard.domain.board import Brush, Stroke
from whiteboard.domain.cursors import (
    CURSOR_ART_SIZE,
    CURSOR_HOTSPOT,
    CURSOR_STATES,
    rasterize_cursor,
)


class CursorTests(unittest.TestCase):
    def test_cursor_catalog_has_seven_documented_interaction_states(self):
        state_names = [state for state, _, _ in CURSOR_STATES]

        self.assertEqual(
            state_names,
            [
                "pen",
                "drawing",
                "erasing",
                "panning",
                "navigator",
                "ui",
                "outside_board",
            ],
        )
        self.assertTrue(all(title and description for _, title, description in CURSOR_STATES))

    def test_cursor_raster_is_rgba_and_places_art_on_center_hotspot(self):
        stroke = Stroke(Brush((20, 40, 60, 255), 1), [CURSOR_HOTSPOT])

        image = rasterize_cursor([stroke])

        self.assertEqual(len(image), CURSOR_ART_SIZE * CURSOR_ART_SIZE * 4)
        hotspot_offset = (
            CURSOR_HOTSPOT[1] * CURSOR_ART_SIZE + CURSOR_HOTSPOT[0]
        ) * 4
        self.assertEqual(image[hotspot_offset : hotspot_offset + 4], bytes((20, 40, 60, 255)))
        self.assertEqual(image[:4], bytes(4))


if __name__ == "__main__":
    unittest.main()
