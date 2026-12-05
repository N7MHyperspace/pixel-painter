import tempfile
import unittest
from pathlib import Path

from whiteboard.domain.board import Board, Brush, Stroke
from whiteboard.persistence.document import Document


class StrokeDeleterTests(unittest.TestCase):
    def test_remove_last_stroke_removes_latest_and_updates_revision(self):
        board = Board(100, 100, (255, 255, 255, 255))
        first = Stroke(Brush((0, 0, 0, 255), 2), [(10.0, 10.0)])
        latest = Stroke(Brush((255, 0, 0, 255), 2), [(20.0, 20.0)])
        board.add_stroke(first)
        board.add_stroke(latest)
        revision = board.revision

        removed = board.remove_last_stroke()

        self.assertIs(removed, latest)
        self.assertEqual(board.strokes, [first])
        self.assertEqual(board.revision, revision + 1)

    def test_remove_last_stroke_on_empty_board_does_not_change_revision(self):
        board = Board(100, 100, (255, 255, 255, 255))

        self.assertIsNone(board.remove_last_stroke())
        self.assertEqual(board.revision, 0)

    def test_erasing_mid_stroke_splits_it_without_touching_other_strokes(self):
        board = Board(100, 100, (255, 255, 255, 255))
        target = Stroke(Brush((0, 0, 0, 255), 2), [(10.0, 30.0), (90.0, 30.0)])
        other = Stroke(Brush((255, 0, 0, 255), 2), [(10.0, 60.0), (90.0, 60.0)])
        board.strokes.extend((target, other))

        working = board.erase_at((50.0, 30.0), 5.0)

        self.assertIsNone(working)
        self.assertEqual(len(board.strokes), 3)
        left, right, untouched = board.strokes
        self.assertIsNot(left, target)
        self.assertIsNot(right, target)
        self.assertEqual(left.points, [(10.0, 30.0), (44.0, 30.0)])
        self.assertEqual(right.points, [(56.0, 30.0), (90.0, 30.0)])
        self.assertIs(untouched, other)

    def test_overlapping_strokes_selects_the_topmost_hit(self):
        board = Board(100, 100, (255, 255, 255, 255))
        lower = Stroke(Brush((0, 0, 0, 255), 2), [(10.0, 30.0), (90.0, 30.0)])
        upper = Stroke(Brush((255, 0, 0, 255), 2), [(10.0, 30.0), (90.0, 30.0)])
        board.strokes.extend((lower, upper))

        board.erase_at((50.0, 30.0), 5.0)

        self.assertIs(board.strokes[0], lower)
        self.assertEqual(lower.points, [(10.0, 30.0), (90.0, 30.0)])
        self.assertEqual(len(board.strokes), 3)

    def test_split_strokes_round_trip_through_document(self):
        board = Board(100, 100, (255, 255, 255, 255))
        board.strokes.append(
            Stroke(Brush((0, 0, 0, 255), 2), [(10.0, 30.0), (90.0, 30.0)])
        )
        board.erase_at((50.0, 30.0), 5.0)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "erased.wb"
            document = Document(path)
            document.load_or_create(Board(1, 1, (255, 255, 255, 255)))
            document.save(board)
            document.close()

            reopened = Document(path)
            loaded = reopened.load_or_create(Board(1, 1, (0, 0, 0, 255)))
            reopened.close()

        self.assertEqual(loaded.strokes, board.strokes)

    def test_working_stroke_stays_locked_when_eraser_touches_another(self):
        board = Board(100, 100, (255, 255, 255, 255))
        target = Stroke(Brush((0, 0, 0, 255), 2), [(0.0, 30.0), (100.0, 30.0)])
        other = Stroke(Brush((255, 0, 0, 255), 2), [(0.0, 40.0), (100.0, 40.0)])
        board.strokes.extend((target, other))

        working = board.erase_at((5.0, 30.0), 5.0)
        self.assertIs(working, target)
        working = board.erase_at((50.0, 40.0), 5.0, working)

        self.assertIs(working, target)
        self.assertEqual(other.points, [(0.0, 40.0), (100.0, 40.0)])

    def test_locked_stroke_miss_does_not_change_board(self):
        board = Board(100, 100, (255, 255, 255, 255))
        target = Stroke(Brush((0, 0, 0, 255), 2), [(0.0, 30.0), (100.0, 30.0)])
        board.strokes.append(target)
        working = target
        revision = board.revision

        working = board.erase_at((50.0, 80.0), 5.0, working)

        self.assertIs(working, target)
        self.assertEqual(target.points, [(0.0, 30.0), (100.0, 30.0)])
        self.assertEqual(board.revision, revision)

    def test_single_point_stroke_is_removed_and_clears_working_selection(self):
        board = Board(100, 100, (255, 255, 255, 255))
        board.strokes.append(
            Stroke(Brush((0, 0, 0, 255), 2), [(50.0, 50.0)])
        )

        working = board.erase_at((50.0, 50.0), 5.0)

        self.assertIsNone(working)
        self.assertEqual(board.strokes, [])

    def test_swept_disk_does_not_skip_strokes_between_motion_events(self):
        board = Board(100, 100, (255, 255, 255, 255))
        board.strokes.append(
            Stroke(Brush((0, 0, 0, 255), 2), [(50.0, 50.0)])
        )

        board.erase_sweep((0.0, 50.0), (100.0, 50.0), 5.0)

        self.assertEqual(board.strokes, [])


if __name__ == "__main__":
    unittest.main()
