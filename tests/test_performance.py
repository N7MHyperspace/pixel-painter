import unittest

from whiteboard.domain.board import Brush, Stroke
from whiteboard.performance.benchmark import _percentile
from whiteboard.ui.renderer import SDLRenderer


class PerformanceTests(unittest.TestCase):
    def test_stroke_pieces_share_a_joined_mesh(self):
        renderer = object.__new__(SDLRenderer)
        stroke = Stroke(
            Brush((10, 20, 30, 255), 8, "round"),
            [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)],
        )

        self.assertEqual(
            list(stroke.pieces),
            [((0.0, 0.0), (10.0, 0.0)), ((10.0, 0.0), (10.0, 10.0))],
        )
        vertices = renderer._stroke_vertices([stroke])
        self.assertEqual(len(vertices) // 8, 2 * 6 + 2 * 12 * 3)

        previous_end = {
            tuple(vertices[index * 8 : index * 8 + 2]) for index in (2, 5)
        }
        next_start = {
            tuple(vertices[index * 8 : index * 8 + 2]) for index in (6, 7)
        }
        self.assertEqual(previous_end, next_start)

    def test_square_stroke_mesh_keeps_square_end_caps(self):
        renderer = object.__new__(SDLRenderer)
        stroke = Stroke(
            Brush((10, 20, 30, 255), 4, "square"),
            [(0.0, 0.0), (10.0, 0.0)],
        )

        vertices = renderer._stroke_vertices([stroke])
        coordinates = [
            (vertices[index], vertices[index + 1])
            for index in range(0, len(vertices), 8)
        ]

        self.assertEqual(
            (min(x for x, _ in coordinates), max(x for x, _ in coordinates)),
            (-2.0, 12.0),
        )
        self.assertEqual(
            (min(y for _, y in coordinates), max(y for _, y in coordinates)),
            (-2.0, 2.0),
        )

    def test_round_stroke_geometry_is_linear_in_point_count(self):
        renderer = object.__new__(SDLRenderer)
        stroke = Stroke(
            Brush((10, 20, 30, 255), 8, "round"),
            [(float(index), 0.0) for index in range(1000)],
        )

        vertices = renderer._stroke_vertices([stroke])

        self.assertEqual(len(vertices) // 8, 2 * 36 + 999 * 6)

    def test_percentile_uses_nearest_rank(self):
        self.assertEqual(_percentile([9.0, 1.0, 4.0, 2.0], 0.95), 9.0)


if __name__ == "__main__":
    unittest.main()
