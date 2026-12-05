"""SQLite container for canvases and their independent timeline branches."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


@dataclass(frozen=True)
class CanvasRecord:
    id: str
    name: str
    active_branch_id: str | None
    active_branch_name: str | None
    updated_at: str


@dataclass(frozen=True)
class BranchRecord:
    id: str
    canvas_id: str
    name: str
    parent_id: str | None
    created_at: str


class Universe:
    """Stores independent SQLite canvas documents inside one shareable database."""

    def __init__(self, path: Path):
        self.path = path
        self.connection = sqlite3.connect(path)
        self.connection.execute("PRAGMA foreign_keys = ON")
        self._create_schema()

    def _create_schema(self) -> None:
        with self.connection:
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS canvases (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS branches (
                    id TEXT PRIMARY KEY,
                    canvas_id TEXT NOT NULL REFERENCES canvases(id) ON DELETE CASCADE,
                    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
                    parent_id TEXT REFERENCES branches(id),
                    document BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (canvas_id, name)
                );
                CREATE TABLE IF NOT EXISTS universe_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active_canvas_id TEXT REFERENCES canvases(id),
                    active_branch_id TEXT REFERENCES branches(id)
                );
                CREATE TABLE IF NOT EXISTS imported_files (
                    content_hash TEXT PRIMARY KEY,
                    canvas_id TEXT NOT NULL REFERENCES canvases(id) ON DELETE CASCADE,
                    branch_id TEXT NOT NULL REFERENCES branches(id) ON DELETE CASCADE
                );
                INSERT OR IGNORE INTO universe_state (id) VALUES (1);
                """
            )

    def canvases(self) -> list[CanvasRecord]:
        rows = self.connection.execute(
            """
            SELECT c.id, c.name, b.id, b.name, c.updated_at
            FROM canvases AS c
            LEFT JOIN universe_state AS s ON s.active_canvas_id = c.id
            LEFT JOIN branches AS b ON b.id = s.active_branch_id
            ORDER BY c.created_at, c.name COLLATE NOCASE
            """
        ).fetchall()
        return [
            CanvasRecord(
                str(row[0]),
                str(row[1]),
                str(row[2]) if row[2] is not None else None,
                str(row[3]) if row[3] is not None else None,
                str(row[4]),
            )
            for row in rows
        ]

    def branches(self, canvas_id: str) -> list[BranchRecord]:
        rows = self.connection.execute(
            "SELECT id, canvas_id, name, parent_id, created_at "
            "FROM branches WHERE canvas_id = ? ORDER BY created_at, name COLLATE NOCASE",
            (canvas_id,),
        ).fetchall()
        return [
            BranchRecord(
                str(row[0]),
                str(row[1]),
                str(row[2]),
                str(row[3]) if row[3] is not None else None,
                str(row[4]),
            )
            for row in rows
        ]

    def active_selection(self) -> tuple[str, str] | None:
        row = self.connection.execute(
            "SELECT active_canvas_id, active_branch_id "
            "FROM universe_state WHERE id = 1"
        ).fetchone()
        if row is None or row[0] is None or row[1] is None:
            return None
        return str(row[0]), str(row[1])

    def create_canvas(
        self, name: str, document: bytes, branch_name: str = "main"
    ) -> tuple[str, str]:
        _validate_name(name, "Canvas")
        _validate_name(branch_name, "Branch")
        canvas_id, branch_id = str(uuid4()), str(uuid4())
        now = _now()
        with self.connection:
            self.connection.execute(
                "INSERT INTO canvases (id, name, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (canvas_id, name.strip(), now, now),
            )
            self.connection.execute(
                "INSERT INTO branches "
                "(id, canvas_id, name, parent_id, document, created_at) "
                "VALUES (?, ?, ?, NULL, ?, ?)",
                (branch_id, canvas_id, branch_name.strip(), document, now),
            )
            self._set_active(canvas_id, branch_id)
        return canvas_id, branch_id

    def create_branch(
        self,
        canvas_id: str,
        parent_branch_id: str,
        name: str,
        document: bytes,
    ) -> str:
        _validate_name(name, "Branch")
        parent = self.connection.execute(
            "SELECT 1 FROM branches WHERE id = ? AND canvas_id = ?",
            (parent_branch_id, canvas_id),
        ).fetchone()
        if parent is None:
            raise ValueError("The branch to fork does not belong to this canvas.")
        branch_id = str(uuid4())
        now = _now()
        with self.connection:
            self.connection.execute(
                "INSERT INTO branches "
                "(id, canvas_id, name, parent_id, document, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (branch_id, canvas_id, name.strip(), parent_branch_id, document, now),
            )
            self._set_active(canvas_id, branch_id)
            self.connection.execute(
                "UPDATE canvases SET updated_at = ? WHERE id = ?",
                (now, canvas_id),
            )
        return branch_id

    def select(self, canvas_id: str, branch_id: str) -> None:
        branch = self.connection.execute(
            "SELECT 1 FROM branches WHERE id = ? AND canvas_id = ?",
            (branch_id, canvas_id),
        ).fetchone()
        if branch is None:
            raise ValueError("The selected branch does not belong to this canvas.")
        with self.connection:
            self._set_active(canvas_id, branch_id)

    def load_document(self, canvas_id: str, branch_id: str) -> bytes:
        row = self.connection.execute(
            "SELECT document FROM branches WHERE id = ? AND canvas_id = ?",
            (branch_id, canvas_id),
        ).fetchone()
        if row is None:
            raise ValueError("The selected canvas branch does not exist.")
        return bytes(row[0])

    def save_document(
        self, canvas_id: str, branch_id: str, document: bytes
    ) -> None:
        now = _now()
        with self.connection:
            cursor = self.connection.execute(
                "UPDATE branches SET document = ? WHERE id = ? AND canvas_id = ?",
                (document, branch_id, canvas_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("The selected canvas branch does not exist.")
            self.connection.execute(
                "UPDATE canvases SET updated_at = ? WHERE id = ?",
                (now, canvas_id),
            )

    def canvas_name(self, canvas_id: str) -> str:
        row = self.connection.execute(
            "SELECT name FROM canvases WHERE id = ?", (canvas_id,)
        ).fetchone()
        if row is None:
            raise ValueError("The selected canvas does not exist.")
        return str(row[0])

    def branch_name(self, branch_id: str) -> str:
        row = self.connection.execute(
            "SELECT name FROM branches WHERE id = ?", (branch_id,)
        ).fetchone()
        if row is None:
            raise ValueError("The selected branch does not exist.")
        return str(row[0])

    def rename_canvas(self, canvas_id: str, name: str) -> None:
        _validate_name(name, "Canvas")
        with self.connection:
            cursor = self.connection.execute(
                "UPDATE canvases SET name = ?, updated_at = ? WHERE id = ?",
                (name.strip(), _now(), canvas_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("The selected canvas does not exist.")

    def import_canvas_file(self, source: Path, name: str | None = None) -> tuple[str, str]:
        _validate_standalone_document(source)
        document = source.read_bytes()
        content_hash = hashlib.sha256(document).hexdigest()
        imported = self.connection.execute(
            "SELECT canvas_id, branch_id FROM imported_files WHERE content_hash = ?",
            (content_hash,),
        ).fetchone()
        if imported is not None:
            self.select(str(imported[0]), str(imported[1]))
            return str(imported[0]), str(imported[1])
        canvas_name = name.strip() if name and name.strip() else source.stem
        canvas_id, branch_id = self.create_canvas(canvas_name, document)
        with self.connection:
            self.connection.execute(
                "INSERT INTO imported_files (content_hash, canvas_id, branch_id) "
                "VALUES (?, ?, ?)",
                (content_hash, canvas_id, branch_id),
            )
        return canvas_id, branch_id

    def import_canvas_branch(
        self,
        source: "Universe",
        canvas_id: str,
        branch_id: str,
        name: str | None = None,
    ) -> tuple[str, str]:
        document = source.load_document(canvas_id, branch_id)
        canvas_name = name.strip() if name and name.strip() else source.canvas_name(canvas_id)
        return self.create_canvas(canvas_name, document)

    def export_canvas_file(
        self, path: Path, canvas_id: str, branch_id: str
    ) -> None:
        document = self.load_document(canvas_id, branch_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(document)

    def export_canvas_universe(
        self, path: Path, canvas_id: str, branch_id: str
    ) -> None:
        if path.resolve() == self.path.resolve():
            raise ValueError("A canvas cannot be exported over its open universe.")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            exported = Universe(temporary_path)
            try:
                exported.create_canvas(
                    self.canvas_name(canvas_id),
                    self.load_document(canvas_id, branch_id),
                    self.branch_name(branch_id),
                )
            finally:
                exported.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)

    def _set_active(self, canvas_id: str, branch_id: str) -> None:
        self.connection.execute(
            "UPDATE universe_state SET active_canvas_id = ?, active_branch_id = ? "
            "WHERE id = 1",
            (canvas_id, branch_id),
        )

    def close(self) -> None:
        self.connection.close()


def _validate_name(name: str, label: str) -> None:
    if not name or not name.strip():
        raise ValueError(f"{label} name cannot be empty.")


def _validate_standalone_document(path: Path) -> None:
    if not path.is_file():
        raise ValueError(f"Canvas file '{path}' does not exist.")
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            board = connection.execute(
                "SELECT width, height FROM board WHERE id = 1"
            ).fetchone()
            if integrity is None or integrity[0] != "ok" or board is None:
                raise ValueError(f"'{path}' is not a valid WhiteBoard canvas file.")
        finally:
            connection.close()
    except sqlite3.Error as error:
        raise ValueError(f"Unable to read canvas file '{path}': {error}") from error


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
