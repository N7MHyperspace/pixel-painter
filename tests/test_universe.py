import tempfile
import unittest
from pathlib import Path

from whiteboard.domain.board import Board, Brush, Stroke
from whiteboard.persistence.document import Document
from whiteboard.persistence.universe import Universe


class UniverseTests(unittest.TestCase):
    def test_empty_universe_starts_without_canvases(self):
        with tempfile.TemporaryDirectory() as directory:
            universe = Universe(Path(directory) / "universe.db")

            self.assertEqual(universe.canvases(), [])
            self.assertIsNone(universe.active_selection())
            universe.close()

    def test_branch_preserves_parent_document_and_selects_child(self):
        with tempfile.TemporaryDirectory() as directory:
            universe = Universe(Path(directory) / "universe.db")
            canvas_id, parent_id = universe.create_canvas("Sketch", b"parent")

            child_id = universe.create_branch(
                canvas_id, parent_id, "experiment", b"child"
            )

            self.assertEqual(universe.load_document(canvas_id, parent_id), b"parent")
            self.assertEqual(universe.load_document(canvas_id, child_id), b"child")
            self.assertEqual(universe.active_selection(), (canvas_id, child_id))
            self.assertEqual(
                next(
                    branch
                    for branch in universe.branches(canvas_id)
                    if branch.id == child_id
                ).parent_id,
                parent_id,
            )
            universe.close()

            reopened = Universe(Path(directory) / "universe.db")
            self.assertEqual(reopened.active_selection(), (canvas_id, child_id))
            self.assertEqual(
                reopened.load_document(canvas_id, parent_id), b"parent"
            )
            reopened.close()

    def test_import_and_export_preserve_standalone_canvas_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.wb"
            document = Document(source)
            board = Board(24, 18, (255, 255, 255, 255))
            board.add_stroke(Stroke(Brush((20, 30, 40, 255), 3), [(2.0, 4.0)]))
            document.load_or_create(board)
            document.save(board, {"brush_size": 3})
            document.close()
            source_bytes = source.read_bytes()

            universe = Universe(root / "universe.db")
            canvas_id, branch_id = universe.import_canvas_file(source)
            self.assertEqual(
                universe.import_canvas_file(source), (canvas_id, branch_id)
            )
            self.assertEqual(len(universe.canvases()), 1)
            exported = root / "exported.wb"
            universe.export_canvas_file(exported, canvas_id, branch_id)

            self.assertEqual(source.read_bytes(), source_bytes)
            reopened = Document(exported)
            loaded = reopened.load_or_create(Board(1, 1, (0, 0, 0, 255)))
            self.assertEqual(loaded.width, 24)
            self.assertEqual(loaded.strokes, board.strokes)
            self.assertEqual(reopened.load_application_state(), {"brush_size": 3})
            reopened.close()
            universe.close()

    def test_export_as_universe_contains_one_independent_canvas(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            universe = Universe(root / "universe.db")
            canvas_id, branch_id = universe.create_canvas("Sketch", b"canvas")
            destination = root / "shared.db"

            universe.export_canvas_universe(destination, canvas_id, branch_id)

            shared = Universe(destination)
            records = shared.canvases()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].name, "Sketch")
            self.assertEqual(
                shared.load_document(records[0].id, records[0].active_branch_id or ""),
                b"canvas",
            )
            shared.close()
            universe.close()


if __name__ == "__main__":
    unittest.main()
