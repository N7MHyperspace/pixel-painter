"""SQLite document repository for WhiteBoard files."""

from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

from whiteboard.domain.board import Board, BoardMutation, Brush, Color, Stroke


class Document:
    def __init__(self, path: Path):
        self.path = path
        self.connection = sqlite3.connect(path)
        self.connection.execute("PRAGMA foreign_keys = ON")
        self._events: list[dict[str, Any]] = []
        self._next_event_id = 1
        self._next_sequence = 1
        self._session_event_id: int | None = None
        self._create_schema()
        self._load_events()

    def _create_schema(self) -> None:
        with self.connection:
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS board (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    width INTEGER NOT NULL CHECK (width > 0),
                    height INTEGER NOT NULL CHECK (height > 0),
                    background_r INTEGER NOT NULL,
                    background_g INTEGER NOT NULL,
                    background_b INTEGER NOT NULL,
                    background_a INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS strokes (
                    id INTEGER PRIMARY KEY,
                    ordinal INTEGER NOT NULL UNIQUE,
                    color_r INTEGER NOT NULL,
                    color_g INTEGER NOT NULL,
                    color_b INTEGER NOT NULL,
                    color_a INTEGER NOT NULL,
                    size INTEGER NOT NULL CHECK (size > 0),
                    shape TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS points (
                    stroke_id INTEGER NOT NULL REFERENCES strokes(id) ON DELETE CASCADE,
                    ordinal INTEGER NOT NULL,
                    x REAL NOT NULL,
                    y REAL NOT NULL,
                    PRIMARY KEY (stroke_id, ordinal)
                );
                CREATE TABLE IF NOT EXISTS application_events (
                    id INTEGER PRIMARY KEY,
                    parent_id INTEGER REFERENCES application_events(id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL UNIQUE,
                    depth INTEGER NOT NULL CHECK (depth >= 0),
                    kind TEXT NOT NULL,
                    inverse_json TEXT
                );
                CREATE TABLE IF NOT EXISTS application_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    state_json TEXT NOT NULL
                );
                """
            )

    def _load_events(self) -> None:
        rows = self.connection.execute(
            "SELECT id, parent_id, sequence, depth, kind, inverse_json "
            "FROM application_events ORDER BY sequence"
        ).fetchall()
        self._events = [
            {
                "id": int(row[0]),
                "parent_id": int(row[1]) if row[1] is not None else None,
                "sequence": int(row[2]),
                "depth": int(row[3]),
                "kind": str(row[4]),
                "inverse": json.loads(row[5]) if row[5] is not None else None,
            }
            for row in rows
        ]
        if self._events:
            self._next_event_id = max(event["id"] for event in self._events) + 1
            self._next_sequence = max(event["sequence"] for event in self._events) + 1

    def load_or_create(self, default_board: Board) -> Board:
        row = self.connection.execute(
            "SELECT width, height, background_r, background_g, background_b, background_a "
            "FROM board WHERE id = 1"
        ).fetchone()
        if row is None:
            with self.connection:
                self.connection.execute(
                    "INSERT INTO board VALUES (1, ?, ?, ?, ?, ?, ?)",
                    (default_board.width, default_board.height, *default_board.background),
                )
            return default_board

        board = Board(
            int(row[0]),
            int(row[1]),
            _deserialize_color(row[2:6]),
        )
        stroke_rows = self.connection.execute(
            "SELECT id, color_r, color_g, color_b, color_a, size, shape "
            "FROM strokes ORDER BY ordinal"
        ).fetchall()
        for stroke_row in stroke_rows:
            stroke = Stroke(
                Brush(
                    _deserialize_color(stroke_row[1:5]),
                    int(stroke_row[5]),
                    str(stroke_row[6]),
                )
            )
            point_rows = self.connection.execute(
                "SELECT x, y FROM points WHERE stroke_id = ? ORDER BY ordinal",
                (stroke_row[0],),
            ).fetchall()
            stroke.points = [(float(point[0]), float(point[1])) for point in point_rows]
            board.strokes.append(stroke)
        return board

    def load_application_state(self) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT state_json FROM application_state WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        state: Any = json.loads(row[0])
        if not isinstance(state, dict):
            raise ValueError("Saved application state must be a JSON object.")
        return cast(dict[str, Any], state)

    def begin_application_session(
        self, board: Board, application_state: dict[str, Any]
    ) -> int:
        root = next(
            (event for event in self._events if event["kind"] == "application_opened"),
            None,
        )
        if root is None:
            root = self._append_event(
                None,
                0,
                "application_opened",
                _snapshot_inverse(board, application_state),
            )
        session = self._append_event(
            root["id"],
            1,
            "application_session_opened",
            _snapshot_inverse(board, application_state),
        )
        self._session_event_id = session["id"]
        return session["id"]

    def begin_event_group(self, kind: str) -> int:
        if self._session_event_id is None:
            raise RuntimeError("An application session must begin before recording events.")
        return self._append_event(
            self._session_event_id, 2, kind, None
        )["id"]

    def record_board_mutation(
        self, parent_id: int, mutation: BoardMutation
    ) -> None:
        self._append_event(
            parent_id,
            3,
            mutation.kind,
            {
                "type": "board_mutation",
                "index": mutation.index,
                "after_count": mutation.after_count,
                "before": [_serialize_stroke(stroke) for stroke in mutation.before],
            },
        )

    def record_application_state_change(
        self, parent_id: int, before_state: dict[str, Any]
    ) -> None:
        self._append_event(
            parent_id,
            3,
            "application_state_changed",
            {"type": "application_state", "state": deepcopy(before_state)},
        )

    def record_stroke_point(self, parent_id: int, before_length: int) -> None:
        self._append_event(
            parent_id,
            3,
            "stroke_point_added",
            {"type": "stroke_point", "before_length": before_length},
        )

    def rewind(
        self,
        board: Board,
        application_state: dict[str, Any],
        decomposition_level: int | None = None,
    ) -> bool:
        """Revert the latest reversible event at a selected event-tree depth."""
        if decomposition_level is not None and (
            type(decomposition_level) is not int or decomposition_level < 0
        ):
            raise ValueError("Rewind decomposition level must be a non-negative integer.")

        if decomposition_level is None:
            eligible = [
                event
                for event in self._events
                if event["inverse"] is not None and event["depth"] >= 2
            ]
            if not eligible:
                return False
            selected_level = max(event["depth"] for event in eligible)
        else:
            selected_level = decomposition_level

        target = self._latest_event_at_level(selected_level)
        if target is None:
            return False

        if selected_level <= 1:
            if target["inverse"] is None:
                return False
            _apply_inverse(target["inverse"], board, application_state)
            self._events = [
                event
                for event in self._events
                if event["sequence"] <= target["sequence"]
            ]
        elif selected_level == 2:
            descendants = [
                event
                for event in self._events
                if event["sequence"] > target["sequence"]
                and event["inverse"] is not None
                and self._is_descendant(event, target["id"])
            ]
            if not descendants:
                return False
            for event in reversed(descendants):
                _apply_inverse(event["inverse"], board, application_state)
            self._events = [
                event
                for event in self._events
                if event["sequence"] < target["sequence"]
            ]
        else:
            if target["inverse"] is None:
                return False
            _apply_inverse(target["inverse"], board, application_state)
            self._events = [
                event
                for event in self._events
                if event["sequence"] < target["sequence"]
            ]

        if self._session_event_id is not None and not any(
            event["id"] == self._session_event_id for event in self._events
        ):
            root = next(
                event for event in self._events if event["kind"] == "application_opened"
            )
            session = self._append_event(
                root["id"],
                1,
                "application_session_opened",
                _snapshot_inverse(board, application_state),
            )
            self._session_event_id = session["id"]

        self.save(board, application_state)
        return True

    def _latest_event_at_level(self, depth: int) -> dict[str, Any] | None:
        candidates = [
            event for event in self._events if event["depth"] == depth
        ]
        if depth == 2:
            parents_with_changes = {
                event["parent_id"]
                for event in self._events
                if event["depth"] > depth and event["inverse"] is not None
            }
            candidates = [
                event for event in candidates if event["id"] in parents_with_changes
            ]
        elif depth >= 3:
            candidates = [event for event in candidates if event["inverse"] is not None]
        return max(candidates, key=lambda event: event["sequence"]) if candidates else None

    def _is_descendant(self, event: dict[str, Any], ancestor_id: int) -> bool:
        parents = {item["id"]: item["parent_id"] for item in self._events}
        parent_id = event["parent_id"]
        while parent_id is not None:
            if parent_id == ancestor_id:
                return True
            parent_id = parents.get(parent_id)
        return False

    def _append_event(
        self,
        parent_id: int | None,
        depth: int,
        kind: str,
        inverse: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if parent_id is not None and not any(
            event["id"] == parent_id for event in self._events
        ):
            raise RuntimeError("Cannot record an event with a missing parent.")
        event: dict[str, Any] = {
            "id": self._next_event_id,
            "parent_id": parent_id,
            "sequence": self._next_sequence,
            "depth": depth,
            "kind": kind,
            "inverse": inverse,
        }
        self._events.append(event)
        self._next_event_id += 1
        self._next_sequence += 1
        return event

    def save(
        self,
        board: Board,
        application_state: dict[str, Any] | None = None,
    ) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO board VALUES (1, ?, ?, ?, ?, ?, ?)",
                (board.width, board.height, *board.background),
            )
            self.connection.execute("DELETE FROM strokes")
            for ordinal, stroke in enumerate(board.strokes):
                cursor = self.connection.execute(
                    "INSERT INTO strokes "
                    "(ordinal, color_r, color_g, color_b, color_a, size, shape) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (ordinal, *stroke.brush.color, stroke.brush.size, stroke.brush.shape),
                )
                self.connection.executemany(
                    "INSERT INTO points (stroke_id, ordinal, x, y) VALUES (?, ?, ?, ?)",
                    [
                        (cursor.lastrowid, point_ordinal, x, y)
                        for point_ordinal, (x, y) in enumerate(stroke.points)
                    ],
                )
            if application_state is not None:
                self.connection.execute(
                    "INSERT OR REPLACE INTO application_state VALUES (1, ?)",
                    (json.dumps(application_state, separators=(",", ":")),),
                )
            self.connection.execute("DELETE FROM application_events")
            self.connection.executemany(
                "INSERT INTO application_events "
                "(id, parent_id, sequence, depth, kind, inverse_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        event["id"],
                        event["parent_id"],
                        event["sequence"],
                        event["depth"],
                        event["kind"],
                        json.dumps(event["inverse"], separators=(",", ":"))
                        if event["inverse"] is not None
                        else None,
                    )
                    for event in self._events
                ],
            )

    def close(self) -> None:
        self.connection.close()


def _serialize_stroke(stroke: Stroke) -> dict[str, Any]:
    return {
        "color": list(stroke.brush.color),
        "size": stroke.brush.size,
        "shape": stroke.brush.shape,
        "points": [list(point) for point in stroke.points],
    }


def _deserialize_stroke(data: dict[str, Any]) -> Stroke:
    return Stroke(
        Brush(_deserialize_color(data["color"]), int(data["size"]), str(data["shape"])),
        [(float(point[0]), float(point[1])) for point in data["points"]],
    )


def _deserialize_color(values: Any) -> Color:
    if len(values) != 4:
        raise ValueError("A saved color must contain four channels.")
    return int(values[0]), int(values[1]), int(values[2]), int(values[3])


def _serialize_board(board: Board) -> dict[str, Any]:
    return {
        "width": board.width,
        "height": board.height,
        "background": list(board.background),
        "strokes": [_serialize_stroke(stroke) for stroke in board.strokes],
    }


def _snapshot_inverse(
    board: Board, application_state: dict[str, Any]
) -> dict[str, Any]:
    return {
        "type": "snapshot",
        "board": _serialize_board(board),
        "application_state": deepcopy(application_state),
    }


def _apply_inverse(
    inverse: dict[str, Any],
    board: Board,
    application_state: dict[str, Any],
) -> None:
    inverse_type = inverse["type"]
    if inverse_type == "board_mutation":
        board.apply_inverse(
            BoardMutation(
                "rewind",
                int(inverse["index"]),
                tuple(_deserialize_stroke(stroke) for stroke in inverse["before"]),
                int(inverse["after_count"]),
            )
        )
    elif inverse_type == "application_state":
        application_state.update(deepcopy(inverse["state"]))
    elif inverse_type == "stroke_point":
        before_length = int(inverse["before_length"])
        current_stroke = application_state.get("current_stroke")
        if current_stroke is not None:
            points = current_stroke["points"]
            if before_length > len(points):
                raise ValueError("Current stroke no longer matches the recorded event.")
            del points[before_length:]
            if not points:
                application_state["current_stroke"] = None
        else:
            if not board.strokes or before_length > len(board.strokes[-1].points):
                raise ValueError("Last stroke no longer matches the recorded event.")
            del board.strokes[-1].points[before_length:]
            if not board.strokes[-1].points:
                board.strokes.pop()
            board.revision += 1
    elif inverse_type == "snapshot":
        snapshot = inverse["board"]
        board.width = int(snapshot["width"])
        board.height = int(snapshot["height"])
        board.background = tuple(snapshot["background"])
        board.strokes = [
            _deserialize_stroke(stroke) for stroke in snapshot["strokes"]
        ]
        board.revision += 1
        application_state.clear()
        application_state.update(deepcopy(inverse["application_state"]))
    else:
        raise ValueError(f"Unknown rewind inverse type '{inverse_type}'.")
