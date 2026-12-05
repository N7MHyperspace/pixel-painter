import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from whiteboard.domain.board import Board, Brush, Stroke
from whiteboard.persistence.document import Document


class BoardTests(unittest.TestCase):
    def test_rewind_at_session_and_application_levels_restores_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rewind-levels.wb"
            original_stroke = Stroke(Brush((0, 0, 0, 255), 3), [(2.0, 3.0)])
            board = Board(32, 24, (255, 255, 255, 255), [original_stroke])
            state: dict[str, Any] = {
                "brush_size": 8,
                "view": {"scale": 1.0, "offset_x": 0.0, "offset_y": 0.0},
            }
            document = Document(path)
            document.load_or_create(board)
            document.begin_application_session(board, state)

            first_group = document.begin_event_group("first_change")
            document.record_application_state_change(
                first_group,
                {
                    "brush_size": state["brush_size"],
                    "view": dict(state["view"]),
                },
            )
            state["brush_size"] = 16
            state["view"]["offset_x"] = 12.0
            board.mutation_sink = lambda mutation: document.record_board_mutation(
                first_group, mutation
            )
            board.add_stroke(Stroke(Brush((20, 30, 40, 255), 4), [(5.0, 6.0)]))
            board.mutation_sink = None
            document.save(board, state)

            self.assertTrue(document.rewind(board, state, decomposition_level=1))
            self.assertEqual(board.strokes, [original_stroke])
            self.assertEqual(state["brush_size"], 8)
            self.assertEqual(state["view"]["offset_x"], 0.0)

            second_group = document.begin_event_group("second_change")
            document.record_application_state_change(
                second_group,
                {
                    "brush_size": state["brush_size"],
                    "view": dict(state["view"]),
                },
            )
            state["brush_size"] = 20
            state["view"]["offset_x"] = 30.0
            document.save(board, state)
            self.assertTrue(document.rewind(board, state, decomposition_level=0))
            self.assertEqual(board.strokes, [original_stroke])
            self.assertEqual(state["brush_size"], 8)
            self.assertEqual(state["view"]["offset_x"], 0.0)
            document.close()

    def test_rewind_returns_false_without_history(self):
        with tempfile.TemporaryDirectory() as directory:
            document = Document(Path(directory) / "empty.wb")
            board = Board(20, 10, (255, 255, 255, 255))
            document.load_or_create(board)

            self.assertFalse(document.rewind(board, {}))
            document.close()

    def test_cursor_artwork_is_persisted_with_application_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cursor-artwork.wb"
            board = Board(20, 10, (255, 255, 255, 255))
            state: dict[str, Any] = {
                "cursor_artwork": {
                    "pen": [
                        {
                            "color": [20, 40, 60, 255],
                            "size": 1,
                            "shape": "round",
                            "points": [[16.0, 16.0]],
                        }
                    ]
                }
            }
            document = Document(path)
            document.load_or_create(board)
            document.save(board, state)
            document.close()

            reopened = Document(path)

            self.assertEqual(reopened.load_application_state(), state)
            reopened.close()

    def test_legacy_document_gains_event_tables_without_losing_strokes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.wb"
            connection = sqlite3.connect(path)
            with connection:
                connection.execute(
                    "CREATE TABLE board (id INTEGER PRIMARY KEY, width INTEGER, "
                    "height INTEGER, background_r INTEGER, background_g INTEGER, "
                    "background_b INTEGER, background_a INTEGER)"
                )
                connection.execute(
                    "CREATE TABLE strokes (id INTEGER PRIMARY KEY, ordinal INTEGER, "
                    "color_r INTEGER, color_g INTEGER, color_b INTEGER, color_a INTEGER, "
                    "size INTEGER, shape TEXT)"
                )
                connection.execute(
                    "CREATE TABLE points (stroke_id INTEGER, ordinal INTEGER, "
                    "x REAL, y REAL, PRIMARY KEY (stroke_id, ordinal))"
                )
                connection.execute("INSERT INTO board VALUES (1, 20, 10, 255, 255, 255, 255)")
                connection.execute(
                    "INSERT INTO strokes VALUES (1, 0, 0, 0, 0, 255, 3, 'round')"
                )
                connection.execute("INSERT INTO points VALUES (1, 0, 2, 4)")
            connection.close()

            document = Document(path)
            loaded = document.load_or_create(Board(1, 1, (0, 0, 0, 255)))

            self.assertEqual(loaded.width, 20)
            self.assertEqual(loaded.height, 10)
            self.assertEqual(loaded.strokes[0].points, [(2.0, 4.0)])
            self.assertIsNone(document.load_application_state())
            document.close()

    def test_rewind_restores_persisted_board_after_reopening_document(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rewind.wb"
            original = Board(32, 24, (255, 255, 255, 255))
            state: dict[str, Any] = {
                "brush_size": 8,
                "brush_color": [25, 25, 25, 255],
                "brush_shape": "round",
                "view": {"scale": 1.0, "offset_x": 0.0, "offset_y": 0.0},
                "window": {
                    "width": 1280,
                    "height": 800,
                    "maximized": False,
                    "fullscreen": False,
                },
                "current_stroke": None,
            }
            document = Document(path)
            document.load_or_create(original)
            document.begin_application_session(original, state)
            group_id = document.begin_event_group("draw_gesture")
            original.mutation_sink = lambda mutation: document.record_board_mutation(
                group_id, mutation
            )
            stroke = Stroke(Brush((0, 0, 0, 255), 3), [(2.0, 3.0), (10.0, 12.0)])
            original.add_stroke(stroke)
            original.mutation_sink = None
            document.save(original, state)
            document.close()

            reopened = Document(path)
            loaded = reopened.load_or_create(Board(1, 1, (0, 0, 0, 255)))
            restored_state = reopened.load_application_state()

            self.assertIsNotNone(restored_state)
            assert restored_state is not None
            self.assertTrue(reopened.rewind(loaded, restored_state))
            self.assertEqual(loaded.strokes, [])
            self.assertEqual(restored_state, state)
            self.assertFalse(reopened.rewind(loaded, restored_state))
            reopened.close()

    def test_rewind_at_group_level_reverts_all_board_and_ui_children(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rewind-group.wb"
            board = Board(32, 24, (255, 255, 255, 255))
            stroke = Stroke(Brush((0, 0, 0, 255), 3), [(2.0, 3.0)])
            board.add_stroke(stroke)
            state: dict[str, Any] = {
                "brush_size": 8,
                "view": {"scale": 1.0, "offset_x": 0.0, "offset_y": 0.0},
                "window": {
                    "width": 1280,
                    "height": 800,
                    "maximized": False,
                    "fullscreen": False,
                },
                "current_stroke": None,
            }
            document = Document(path)
            document.load_or_create(board)
            document.begin_application_session(board, state)
            group_id = document.begin_event_group("erase_gesture")
            board.mutation_sink = lambda mutation: document.record_board_mutation(
                group_id, mutation
            )
            board.remove_last_stroke()
            board.mutation_sink = None
            document.record_application_state_change(
                group_id, {"brush_size": state["brush_size"]}
            )
            state["brush_size"] = 16
            document.save(board, state)

            self.assertTrue(document.rewind(board, state, decomposition_level=2))
            self.assertEqual(board.strokes, [stroke])
            self.assertEqual(state["brush_size"], 8)
            document.close()

    def test_rewind_of_committed_stroke_then_point_restores_active_stroke(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rewind-drawing.wb"
            board = Board(32, 24, (255, 255, 255, 255))
            state: dict[str, Any] = {
                "brush_size": 3,
                "view": {"scale": 1.0, "offset_x": 0.0, "offset_y": 0.0},
                "window": {
                    "width": 1280,
                    "height": 800,
                    "maximized": False,
                    "fullscreen": False,
                },
                "current_stroke": None,
            }
            active_stroke: dict[str, Any] = {
                "color": [0, 0, 0, 255],
                "size": 3,
                "shape": "round",
                "points": [[2.0, 3.0], [10.0, 12.0]],
            }
            document = Document(path)
            document.load_or_create(board)
            document.begin_application_session(board, state)
            group_id = document.begin_event_group("draw_gesture")
            document.record_stroke_point(group_id, before_length=1)
            document.record_application_state_change(
                group_id, {"current_stroke": active_stroke}
            )
            board.mutation_sink = lambda mutation: document.record_board_mutation(
                group_id, mutation
            )
            board.add_stroke(
                Stroke(
                    Brush((0, 0, 0, 255), 3),
                    [(2.0, 3.0), (10.0, 12.0)],
                )
            )
            board.mutation_sink = None
            document.save(board, state)

            self.assertTrue(document.rewind(board, state))
            self.assertEqual(board.strokes, [])
            self.assertIsNone(state["current_stroke"])
            self.assertTrue(document.rewind(board, state))
            self.assertEqual(state["current_stroke"], active_stroke)
            self.assertTrue(document.rewind(board, state))
            self.assertEqual(
                state["current_stroke"]["points"], [[2.0, 3.0]]
            )
            document.close()

    def test_points_are_bounded_by_board(self):
        board = Board(20, 10, (255, 255, 255, 255))
        stroke = Stroke(Brush((0, 0, 0, 255), 3))

        board.add_point(stroke, (0, 0))
        board.add_point(stroke, (19.9, 9.9))
        board.add_point(stroke, (20, 5))
        board.add_point(stroke, (-1, 5))

        self.assertEqual(stroke.points, [(0, 0), (19.9, 9.9)])

    def test_document_round_trip_preserves_board_and_strokes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "drawing.wb"
            original = Board(32, 24, (255, 255, 255, 255))
            original.strokes.append(
                Stroke(Brush((15, 30, 45, 255), 5, "square"), [(2.5, 3.5), (10, 12)])
            )
            document = Document(path)
            document.load_or_create(original)
            document.save(original)
            document.close()

            reopened = Document(path)
            loaded = reopened.load_or_create(Board(1, 1, (0, 0, 0, 255)))
            reopened.close()

        self.assertEqual(loaded.width, 32)
        self.assertEqual(loaded.height, 24)
        self.assertEqual(loaded.background, (255, 255, 255, 255))
        self.assertEqual(loaded.strokes, original.strokes)


if __name__ == "__main__":
    unittest.main()
