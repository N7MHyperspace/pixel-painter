"""Application orchestration and SDL2 event loop."""

from __future__ import annotations

import argparse
import ctypes
import sqlite3
import sys
import tempfile
from ctypes import byref, c_int
from copy import deepcopy
from pathlib import Path

import sdl2

from whiteboard.config import AppConfig
from whiteboard.domain.board import Board, Brush, Point, Stroke
from whiteboard.domain.cursors import (
    CURSOR_ART_SIZE,
    CURSOR_HOTSPOT,
    CURSOR_STATES,
    rasterize_cursor,
)
from whiteboard.persistence.document import Document
from whiteboard.persistence.universe import Universe
from whiteboard.ui.renderer import SDLRenderer


ROOT = Path(__file__).resolve().parent.parent


def _arguments():
    parser = argparse.ArgumentParser(description="WhiteBoard SDL2 drawing application")
    parser.add_argument(
        "document",
        nargs="?",
        help="SQLite universe database to open (or a legacy .wb canvas to import)",
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    return parser.parse_args()


def _dialog_root():
    try:
        import tkinter as tk
    except ImportError as error:
        raise RuntimeError("The file and naming dialogs require Tk support.") from error
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise RuntimeError("Unable to initialize the native file and naming dialogs.") from error
    root.withdraw()
    return root


def _ask_name(title: str, prompt: str, initial_value: str = "") -> str | None:
    root = _dialog_root()
    try:
        import tkinter as tk
        from tkinter import simpledialog

        try:
            value = simpledialog.askstring(
                title, prompt, initialvalue=initial_value, parent=root
            )
        except tk.TclError as error:
            raise RuntimeError("Unable to display the naming dialog.") from error
        return value.strip() if value and value.strip() else None
    finally:
        root.destroy()


def _choose_file(
    title: str, save: bool, filetypes: tuple[tuple[str, str], ...], suffix: str
) -> Path | None:
    root = _dialog_root()
    try:
        import tkinter as tk
        from tkinter import filedialog

        chooser = filedialog.asksaveasfilename if save else filedialog.askopenfilename
        options = {
            "parent": root,
            "title": title,
            "filetypes": filetypes,
        }
        if save:
            options["defaultextension"] = suffix
        try:
            chosen = chooser(**options)
        except tk.TclError as error:
            raise RuntimeError("Unable to display the file selection dialog.") from error
        return Path(chosen) if chosen else None
    finally:
        root.destroy()


def _choose_imported_canvas(source: Universe) -> tuple[str, str] | None:
    canvases = source.canvases()
    choices: list[tuple[str, str]] = []
    lines = []
    for canvas in canvases:
        for branch in source.branches(canvas.id):
            choices.append((canvas.id, branch.id))
            lines.append(f"{len(choices)}. {canvas.name} — {branch.name}")
    if not choices:
        return None
    root = _dialog_root()
    try:
        from tkinter import simpledialog

        selection = simpledialog.askinteger(
            "Import canvas",
            "Choose a canvas branch to append:\n\n" + "\n".join(lines),
            minvalue=1,
            maxvalue=len(choices),
            parent=root,
        )
    finally:
        root.destroy()
    return choices[selection - 1] if selection is not None else None


def _eraser_area_contains(presenter: SDLRenderer, x: int, y: int) -> bool:
    canvas = presenter.canvas_rect
    return (
        canvas.x <= x < canvas.x + canvas.w
        and canvas.y <= y < canvas.y + canvas.h
        and not presenter.navigator_contains(x, y)
    )


def _stroke_to_state(stroke: Stroke | None) -> dict | None:
    if stroke is None:
        return None
    return {
        "color": list(stroke.brush.color),
        "size": stroke.brush.size,
        "shape": stroke.brush.shape,
        "points": [list(point) for point in stroke.points],
    }


def _stroke_from_state(state: dict | None) -> Stroke | None:
    if state is None:
        return None
    return Stroke(
        Brush(tuple(state["color"]), int(state["size"]), str(state["shape"])),
        [(float(point[0]), float(point[1])) for point in state["points"]],
    )


def _cursor_board(
    artwork: dict[str, list[dict]], cursor_state: str
) -> Board:
    board = Board(CURSOR_ART_SIZE, CURSOR_ART_SIZE, (0, 0, 0, 0))
    for data in artwork.get(cursor_state, []):
        stroke = _stroke_from_state(data)
        if stroke is not None:
            board.strokes.append(stroke)
    return board


def _create_cursor_handle(
    artwork: list[dict], fallback_shape: int
):
    if not artwork:
        cursor = sdl2.SDL_CreateSystemCursor(fallback_shape)
    else:
        surface = sdl2.SDL_CreateRGBSurfaceWithFormat(
            0,
            CURSOR_ART_SIZE,
            CURSOR_ART_SIZE,
            32,
            sdl2.SDL_PIXELFORMAT_RGBA32,
        )
        if not surface:
            raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
        try:
            image = rasterize_cursor(
                [
                    stroke
                    for data in artwork
                    if (stroke := _stroke_from_state(data)) is not None
                ]
            )
            pixels_address = ctypes.cast(
                surface.contents.pixels, ctypes.c_void_p
            ).value
            if pixels_address is None:
                raise RuntimeError("SDL created a cursor surface without pixel storage.")
            row_bytes = CURSOR_ART_SIZE * 4
            for row in range(CURSOR_ART_SIZE):
                start = row * row_bytes
                ctypes.memmove(
                    pixels_address + row * surface.contents.pitch,
                    image[start : start + row_bytes],
                    row_bytes,
                )
            cursor = sdl2.SDL_CreateColorCursor(
                surface, CURSOR_HOTSPOT[0], CURSOR_HOTSPOT[1]
            )
        finally:
            sdl2.SDL_FreeSurface(surface)
    if not cursor:
        raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
    return cursor


def _create_cursor_handles(artwork: dict[str, list[dict]]) -> dict[str, object]:
    fallback_shapes = {
        "pen": sdl2.SDL_SYSTEM_CURSOR_CROSSHAIR,
        "drawing": sdl2.SDL_SYSTEM_CURSOR_CROSSHAIR,
        "erasing": sdl2.SDL_SYSTEM_CURSOR_NO,
        "panning": sdl2.SDL_SYSTEM_CURSOR_SIZEALL,
        "navigator": sdl2.SDL_SYSTEM_CURSOR_HAND,
        "ui": sdl2.SDL_SYSTEM_CURSOR_ARROW,
        "outside_board": sdl2.SDL_SYSTEM_CURSOR_NO,
    }
    handles = {}
    try:
        for state, _, _ in CURSOR_STATES:
            handles[state] = _create_cursor_handle(
                artwork.get(state, []), fallback_shapes[state]
            )
    except Exception:
        for handle in handles.values():
            sdl2.SDL_FreeCursor(handle)
        raise
    return handles


def _window_state(window) -> dict[str, int | bool]:
    width, height = c_int(), c_int()
    sdl2.SDL_GetWindowSize(window, byref(width), byref(height))
    flags = sdl2.SDL_GetWindowFlags(window)
    return {
        "width": width.value,
        "height": height.value,
        "maximized": bool(flags & sdl2.SDL_WINDOW_MAXIMIZED),
        "fullscreen": bool(flags & sdl2.SDL_WINDOW_FULLSCREEN),
    }


def _restore_window_state(window, state: dict) -> None:
    width, height = int(state["width"]), int(state["height"])
    if width <= 0 or height <= 0:
        raise ValueError("Saved window dimensions must be positive.")
    current_flags = sdl2.SDL_GetWindowFlags(window)
    if state["fullscreen"]:
        if not current_flags & sdl2.SDL_WINDOW_FULLSCREEN and sdl2.SDL_SetWindowFullscreen(
            window, sdl2.SDL_WINDOW_FULLSCREEN_DESKTOP
        ) != 0:
            raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
    else:
        if current_flags & sdl2.SDL_WINDOW_FULLSCREEN:
            if sdl2.SDL_SetWindowFullscreen(window, 0) != 0:
                raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
        if state["maximized"] and not current_flags & sdl2.SDL_WINDOW_MAXIMIZED:
            sdl2.SDL_MaximizeWindow(window)
        elif not state["maximized"]:
            if current_flags & sdl2.SDL_WINDOW_MAXIMIZED:
                sdl2.SDL_RestoreWindow(window)
            sdl2.SDL_SetWindowSize(window, width, height)


def main() -> int:
    args = _arguments()
    document = None
    universe = None
    temporary_documents = None
    saved_application_state = None
    active_canvas_id = None
    active_branch_id = None
    try:
        config = AppConfig.load(args.config)
        configured_universe = Path(config.universe["initial_file"])
        if not configured_universe.is_absolute():
            configured_universe = ROOT / configured_universe
        requested_path = Path(args.document) if args.document else configured_universe
        if not requested_path.is_absolute():
            requested_path = ROOT / requested_path
        legacy_canvas_path = (
            requested_path if requested_path.suffix.lower() == ".wb" else None
        )
        universe_path = configured_universe if legacy_canvas_path else requested_path
        universe_path.parent.mkdir(parents=True, exist_ok=True)
        default_board = Board(
            int(config.board["width"]),
            int(config.board["height"]),
            tuple(config.board["background"]),
        )
        universe = Universe(universe_path)
        if legacy_canvas_path is not None:
            universe.import_canvas_file(legacy_canvas_path)
        temporary_documents = tempfile.TemporaryDirectory(prefix="whiteboard-")
        document_path = Path(temporary_documents.name) / "active.wb"
        selection = universe.active_selection()
        if selection is not None:
            active_canvas_id, active_branch_id = selection
            document_path.write_bytes(
                universe.load_document(active_canvas_id, active_branch_id)
            )
        document = Document(document_path)
        board = document.load_or_create(default_board)
        saved_application_state = document.load_application_state() or {}
    except (ValueError, OSError, sqlite3.Error) as error:
        print(f"WhiteBoard startup failed: {error}", file=sys.stderr)
        if document:
            document.close()
        if universe:
            universe.close()
        if temporary_documents:
            temporary_documents.cleanup()
        return 1

    window = None
    gl_context = None
    presenter = None
    current_stroke = None
    cursor_handles = {}
    cursor_editor_board = None
    cursor_artwork = {}
    cursor_current_stroke = None
    cursor_event_group_id = None
    cursor_event_before = None
    application_state_provider = None
    try:
        if sdl2.SDL_Init(sdl2.SDL_INIT_VIDEO) != 0:
            raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
        for attribute, value in (
            (sdl2.SDL_GL_CONTEXT_MAJOR_VERSION, 3),
            (sdl2.SDL_GL_CONTEXT_MINOR_VERSION, 3),
            (sdl2.SDL_GL_CONTEXT_PROFILE_MASK, sdl2.SDL_GL_CONTEXT_PROFILE_CORE),
            (sdl2.SDL_GL_DOUBLEBUFFER, 1),
        ):
            if sdl2.SDL_GL_SetAttribute(attribute, value) != 0:
                raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
        window_flags = sdl2.SDL_WINDOW_OPENGL
        if config.window["resizable"]:
            window_flags |= sdl2.SDL_WINDOW_RESIZABLE
        saved_window_state = saved_application_state.get("window")
        window_width = (
            int(saved_window_state["width"])
            if saved_window_state
            else int(config.window["width"])
        )
        window_height = (
            int(saved_window_state["height"])
            if saved_window_state
            else int(config.window["height"])
        )
        window = sdl2.SDL_CreateWindow(
            str(config.window["title"]).encode("utf-8"),
            sdl2.SDL_WINDOWPOS_CENTERED,
            sdl2.SDL_WINDOWPOS_CENTERED,
            window_width,
            window_height,
            window_flags,
        )
        if not window:
            raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
        sdl2.SDL_SetWindowMinimumSize(
            window, int(config.window["minimum_width"]), int(config.window["minimum_height"])
        )
        gl_context = sdl2.SDL_GL_CreateContext(window)
        if not gl_context:
            raise RuntimeError(
                "Unable to create an OpenGL 3.3 core context: "
                + sdl2.SDL_GetError().decode("utf-8", errors="replace")
            )
        if sdl2.SDL_GL_MakeCurrent(window, gl_context) != 0:
            raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
        sdl2.SDL_GL_SetSwapInterval(1)
        if saved_window_state is not None:
            _restore_window_state(window, saved_window_state)
        elif config.window["start_fullscreen"]:
            if sdl2.SDL_SetWindowFullscreen(window, sdl2.SDL_WINDOW_FULLSCREEN_DESKTOP) != 0:
                raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
        elif config.window["start_maximized"]:
            sdl2.SDL_MaximizeWindow(window)
        presenter = SDLRenderer(window, config)
        cursor_artwork = saved_application_state.get("cursor_artwork", {})
        if not isinstance(cursor_artwork, dict):
            raise ValueError("Saved cursor artwork must be a JSON object.")
        cursor_artwork = {
            state: entries if isinstance(entries, list) else []
            for state, _, _ in CURSOR_STATES
            for entries in [cursor_artwork.get(state, [])]
        }
        cursor_editor_open = bool(saved_application_state.get("cursor_editor_open", False))
        selected_cursor_state = str(
            saved_application_state.get("selected_cursor_state", "pen")
        )
        if selected_cursor_state not in {state for state, _, _ in CURSOR_STATES}:
            selected_cursor_state = "pen"
        cursor_editor_board = _cursor_board(cursor_artwork, selected_cursor_state)
        cursor_current_stroke = _stroke_from_state(
            saved_application_state.get("cursor_current_stroke")
        )
        cursor_eraser_active = False
        cursor_eraser_position: Point | None = None
        cursor_eraser_previous: Point | None = None
        cursor_eraser_working_stroke: Stroke | None = None
        cursor_editor_view = saved_application_state.get(
            "cursor_editor_view",
            {"scale": 8.0, "offset_x": 0.0, "offset_y": 0.0},
        )
        brush_size = int(saved_application_state.get("brush_size", config.brush["size"]))
        cursor_brush_size = int(saved_application_state.get("cursor_brush_size", 1))
        brush_color = tuple(saved_application_state.get("brush_color", config.brush["color"]))
        brush_shape = str(saved_application_state.get("brush_shape", config.brush["shape"]))
        current_stroke = _stroke_from_state(
            saved_application_state.get("current_stroke")
        )
        if "view" in saved_application_state:
            presenter.restore_view_state(saved_application_state["view"])
        main_view_state = {
            "scale": presenter.scale,
            "offset_x": presenter.offset_x,
            "offset_y": presenter.offset_y,
        }
        if cursor_editor_open:
            presenter.restore_view_state(cursor_editor_view)
        cursor_handles = _create_cursor_handles(cursor_artwork)
        cursor_handles["__editor__"] = sdl2.SDL_CreateSystemCursor(
            sdl2.SDL_SYSTEM_CURSOR_CROSSHAIR
        )
        if not cursor_handles["__editor__"]:
            raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
        sdl2.SDL_ShowCursor(sdl2.SDL_ENABLE)
        sdl2.SDL_SetCursor(cursor_handles["pen"])
        current_cursor_state = "pen"
        canvas_picker_open = False
        canvas_list_offset = 0

        def capture_application_state() -> dict:
            view_state = {
                "scale": presenter.scale,
                "offset_x": presenter.offset_x,
                "offset_y": presenter.offset_y,
            }
            return {
                "brush_size": brush_size,
                "cursor_brush_size": cursor_brush_size,
                "brush_color": list(brush_color),
                "brush_shape": brush_shape,
                "view": view_state,
                "main_view": main_view_state if cursor_editor_open else view_state,
                "cursor_editor_view": view_state if cursor_editor_open else cursor_editor_view,
                "cursor_editor_open": cursor_editor_open,
                "selected_cursor_state": selected_cursor_state,
                "cursor_artwork": deepcopy(cursor_artwork),
                "cursor_current_stroke": _stroke_to_state(cursor_current_stroke),
                "window": _window_state(window),
                "current_stroke": _stroke_to_state(current_stroke),
            }

        def persist_active_document() -> None:
            application_state = capture_application_state()
            document.save(board, application_state)
            if active_canvas_id is not None and active_branch_id is not None:
                universe.save_document(
                    active_canvas_id,
                    active_branch_id,
                    document_path.read_bytes(),
                )

        def restore_application_state(state: dict) -> None:
            nonlocal brush_size, cursor_brush_size, brush_color, brush_shape, current_stroke
            nonlocal cursor_editor_open, cursor_artwork, cursor_current_stroke
            nonlocal selected_cursor_state, cursor_editor_board, cursor_editor_view
            nonlocal main_view_state
            brush_size = int(state["brush_size"])
            cursor_brush_size = int(state.get("cursor_brush_size", cursor_brush_size))
            brush_color = tuple(state["brush_color"])
            brush_shape = str(state["brush_shape"])
            current_stroke = _stroke_from_state(state.get("current_stroke"))
            cursor_editor_open = bool(state.get("cursor_editor_open", False))
            cursor_artwork = deepcopy(state.get("cursor_artwork", cursor_artwork))
            selected_cursor_state = str(state.get("selected_cursor_state", "pen"))
            if selected_cursor_state not in {item[0] for item in CURSOR_STATES}:
                selected_cursor_state = "pen"
            cursor_current_stroke = _stroke_from_state(
                state.get("cursor_current_stroke")
            )
            cursor_editor_board = _cursor_board(cursor_artwork, selected_cursor_state)
            cursor_editor_view = deepcopy(
                state.get("cursor_editor_view", cursor_editor_view)
            )
            main_view_state = deepcopy(state.get("main_view", state["view"]))
            presenter.restore_view_state(
                cursor_editor_view if cursor_editor_open else state["view"]
            )
            _restore_window_state(window, state["window"])
            _refresh_cursor_handles()

        def _refresh_cursor_handles() -> None:
            nonlocal cursor_handles
            new_handles = _create_cursor_handles(cursor_artwork)
            new_handles["__editor__"] = sdl2.SDL_CreateSystemCursor(
                sdl2.SDL_SYSTEM_CURSOR_CROSSHAIR
            )
            if not new_handles["__editor__"]:
                for handle in new_handles.values():
                    sdl2.SDL_FreeCursor(handle)
                raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
            active_handle = (
                new_handles["__editor__"]
                if cursor_editor_open
                else new_handles.get(current_cursor_state, new_handles["pen"])
            )
            sdl2.SDL_SetCursor(active_handle)
            for handle in cursor_handles.values():
                sdl2.SDL_FreeCursor(handle)
            cursor_handles = new_handles

        def _replace_active_document(canvas_id: str, branch_id: str) -> None:
            nonlocal document, board, active_canvas_id, active_branch_id
            nonlocal saved_application_state, panning, eraser_active
            nonlocal cursor_eraser_active, eraser_position, last_eraser_position
            nonlocal eraser_working_stroke, cursor_eraser_position
            nonlocal cursor_eraser_previous, cursor_eraser_working_stroke
            nonlocal pan_event_group_id, draw_event_group_id
            nonlocal board_event_group_id, eraser_event_group_id
            nonlocal current_stroke, cursor_current_stroke, cursor_editor_open
            nonlocal cursor_artwork, cursor_editor_board, selected_cursor_state
            nonlocal cursor_editor_view, brush_size, cursor_brush_size
            nonlocal brush_color, brush_shape, main_view_state
            document.close()
            document_path.write_bytes(universe.load_document(canvas_id, branch_id))
            document = Document(document_path)
            board = document.load_or_create(default_board)
            active_canvas_id, active_branch_id = canvas_id, branch_id
            saved_application_state = document.load_application_state() or {}
            if saved_application_state:
                restore_application_state(saved_application_state)
            else:
                current_stroke = None
                cursor_current_stroke = None
                cursor_editor_open = False
                cursor_artwork = {}
                selected_cursor_state = "pen"
                cursor_editor_board = _cursor_board(cursor_artwork, selected_cursor_state)
                cursor_editor_view = {
                    "scale": 8.0,
                    "offset_x": 0.0,
                    "offset_y": 0.0,
                }
                brush_size = int(config.brush["size"])
                cursor_brush_size = 1
                brush_color = tuple(config.brush["color"])
                brush_shape = str(config.brush["shape"])
                presenter.scale = float(config.view["initial_zoom"])
                presenter.center_on(board, board.width / 2, board.height / 2)
                main_view_state = {
                    "scale": presenter.scale,
                    "offset_x": presenter.offset_x,
                    "offset_y": presenter.offset_y,
                }
                _refresh_cursor_handles()
            panning = False
            eraser_active = False
            cursor_eraser_active = False
            eraser_position = None
            last_eraser_position = None
            eraser_working_stroke = None
            cursor_eraser_position = None
            cursor_eraser_previous = None
            cursor_eraser_working_stroke = None
            pan_event_group_id = None
            draw_event_group_id = None
            board_event_group_id = None
            eraser_event_group_id = None
            document.begin_application_session(board, capture_application_state())

        def switch_branch(canvas_id: str, branch_id: str) -> None:
            if active_canvas_id == canvas_id and active_branch_id == branch_id:
                return
            if current_stroke:
                commit_current_stroke()
            if cursor_editor_open:
                commit_cursor_stroke()
            if cursor_eraser_active:
                finish_cursor_art_event()
            end_board_event_group()
            persist_active_document()
            universe.select(canvas_id, branch_id)
            _replace_active_document(canvas_id, branch_id)

        def create_canvas(name: str) -> None:
            nonlocal document, board, active_canvas_id, active_branch_id
            nonlocal saved_application_state, current_stroke
            nonlocal cursor_artwork, cursor_current_stroke
            nonlocal selected_cursor_state, cursor_editor_board
            nonlocal brush_size, cursor_brush_size, brush_color, brush_shape
            nonlocal panning, eraser_active, cursor_eraser_active
            nonlocal pan_event_group_id, eraser_position, last_eraser_position
            nonlocal eraser_working_stroke, cursor_eraser_position
            nonlocal cursor_eraser_previous, cursor_eraser_working_stroke
            if cursor_editor_open:
                toggle_cursor_editor()
            if current_stroke:
                commit_current_stroke()
            if cursor_eraser_active:
                finish_cursor_art_event()
            panning = False
            eraser_active = False
            cursor_eraser_active = False
            pan_event_group_id = None
            eraser_position = None
            last_eraser_position = None
            eraser_working_stroke = None
            cursor_eraser_position = None
            cursor_eraser_previous = None
            cursor_eraser_working_stroke = None
            end_board_event_group()
            persist_active_document()
            document.close()
            document_path.unlink(missing_ok=True)
            document = Document(document_path)
            board = document.load_or_create(default_board)
            current_stroke = None
            saved_application_state = {}
            cursor_artwork = {}
            cursor_current_stroke = None
            selected_cursor_state = "pen"
            cursor_editor_board = _cursor_board(cursor_artwork, selected_cursor_state)
            brush_size = int(config.brush["size"])
            cursor_brush_size = 1
            brush_color = tuple(config.brush["color"])
            brush_shape = str(config.brush["shape"])
            _refresh_cursor_handles()
            presenter.center_on(board, board.width / 2, board.height / 2)
            application_state = capture_application_state()
            document.begin_application_session(board, application_state)
            document.save(board, application_state)
            active_canvas_id, active_branch_id = universe.create_canvas(
                name, document_path.read_bytes()
            )

        def create_canvas_branch(name: str) -> None:
            nonlocal active_branch_id, panning, pan_event_group_id
            if active_canvas_id is None or active_branch_id is None:
                return
            if current_stroke:
                commit_current_stroke()
            panning = False
            pan_event_group_id = None
            end_board_event_group()
            persist_active_document()
            active_branch_id = universe.create_branch(
                active_canvas_id,
                active_branch_id,
                name,
                document_path.read_bytes(),
            )
            document.begin_application_session(board, capture_application_state())
            persist_active_document()

        def import_canvas(source_path: Path) -> None:
            if source_path.suffix.lower() == ".wb":
                canvas_id, branch_id = universe.import_canvas_file(source_path)
            elif source_path.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
                source_universe = Universe(source_path)
                try:
                    selected = _choose_imported_canvas(source_universe)
                    if selected is None:
                        return
                    canvas_id, branch_id = universe.import_canvas_branch(
                        source_universe, selected[0], selected[1]
                    )
                finally:
                    source_universe.close()
            else:
                raise ValueError("Choose a .wb canvas or a WhiteBoard universe database.")
            if active_canvas_id is not None:
                if current_stroke:
                    commit_current_stroke()
                persist_active_document()
            _replace_active_document(canvas_id, branch_id)

        def switch_universe(path: Path) -> None:
            nonlocal universe, universe_path, active_canvas_id, active_branch_id
            nonlocal document, board, saved_application_state
            nonlocal current_stroke, cursor_current_stroke, cursor_editor_open
            nonlocal cursor_artwork, cursor_editor_board, selected_cursor_state
            nonlocal brush_size, cursor_brush_size, brush_color, brush_shape
            nonlocal cursor_editor_view, main_view_state
            nonlocal panning, eraser_active, cursor_eraser_active
            nonlocal eraser_position, last_eraser_position
            nonlocal cursor_eraser_position, cursor_eraser_previous
            nonlocal eraser_working_stroke, cursor_eraser_working_stroke
            if path.resolve() == universe_path.resolve():
                return
            if current_stroke:
                commit_current_stroke()
            if cursor_editor_open:
                commit_cursor_stroke()
            if cursor_eraser_active:
                finish_cursor_art_event()
            end_board_event_group()
            persist_active_document()
            next_universe = Universe(path)
            old_universe = universe
            selection = next_universe.active_selection()
            universe = next_universe
            universe_path = path
            if selection is None:
                document.close()
                document_path.unlink(missing_ok=True)
                document = Document(document_path)
                board = document.load_or_create(default_board)
                active_canvas_id = None
                active_branch_id = None
                saved_application_state = {}
                current_stroke = None
                cursor_current_stroke = None
                cursor_editor_open = False
                cursor_artwork = {}
                selected_cursor_state = "pen"
                cursor_editor_board = _cursor_board(cursor_artwork, selected_cursor_state)
                panning = False
                eraser_active = False
                cursor_eraser_active = False
                eraser_position = None
                last_eraser_position = None
                cursor_eraser_position = None
                cursor_eraser_previous = None
                eraser_working_stroke = None
                cursor_eraser_working_stroke = None
                brush_size = int(config.brush["size"])
                cursor_brush_size = 1
                brush_color = tuple(config.brush["color"])
                brush_shape = str(config.brush["shape"])
                cursor_editor_view = {
                    "scale": 8.0,
                    "offset_x": 0.0,
                    "offset_y": 0.0,
                }
                presenter.scale = float(config.view["initial_zoom"])
                presenter.center_on(board, board.width / 2, board.height / 2)
                main_view_state = {
                    "scale": presenter.scale,
                    "offset_x": presenter.offset_x,
                    "offset_y": presenter.offset_y,
                }
                _refresh_cursor_handles()
            else:
                _replace_active_document(*selection)
            old_universe.close()

        def universe_canvas_entries() -> list[tuple[str, str, str]]:
            entries = []
            for canvas in universe.canvases():
                for branch in universe.branches(canvas.id):
                    entries.append(
                        (canvas.id, branch.id, f"{canvas.name}  —  {branch.name}")
                    )
            return entries

        presenter.render(
            cursor_editor_board if cursor_editor_open else board,
            f"{selected_cursor_state} cursor" if cursor_editor_open else universe_path.name,
            cursor_brush_size if cursor_editor_open else brush_size,
            brush_shape,
            cursor_current_stroke if cursor_editor_open else current_stroke,
            cursor_editor=cursor_editor_open,
            cursor_description=next(
                description
                for state, _, description in CURSOR_STATES
                if state == selected_cursor_state
            ),
            universe_name=universe_path.name,
            canvas_name=(
                universe.canvas_name(active_canvas_id)
                if active_canvas_id is not None
                else ""
            ),
            branch_name=(
                universe.branch_name(active_branch_id)
                if active_branch_id is not None
                else ""
            ),
            canvas_list_open=canvas_picker_open,
            canvas_entries=[
                entry[2] for entry in universe_canvas_entries()
            ],
            canvas_list_offset=canvas_list_offset,
        )
        document.begin_application_session(board, capture_application_state())
        panning = False
        last_mouse = (0, 0)
        eraser_active = False
        eraser_radius = float(config.stroke_deleter["radius"])
        eraser_position: Point | None = None
        last_eraser_position: Point | None = None
        eraser_working_stroke: Stroke | None = None
        board_event_group_id: int | None = None
        eraser_event_group_id: int | None = None
        pan_event_group_id: int | None = None
        draw_event_group_id: int | None = None
        latest_application_state = capture_application_state()
        latest_window_state = latest_application_state["window"]

        def begin_board_event_group(kind: str) -> int:
            nonlocal board_event_group_id
            if board_event_group_id is not None:
                end_board_event_group()
            board_event_group_id = document.begin_event_group(kind)
            group_id = board_event_group_id
            board.mutation_sink = lambda mutation: document.record_board_mutation(
                group_id, mutation
            )
            return group_id

        def end_board_event_group() -> None:
            nonlocal board_event_group_id, eraser_event_group_id
            board.mutation_sink = None
            board_event_group_id = None
            eraser_event_group_id = None

        def commit_current_stroke() -> None:
            nonlocal current_stroke, draw_event_group_id
            if current_stroke:
                if draw_event_group_id is None:
                    draw_event_group_id = document.begin_event_group("draw_gesture")
                group_id = draw_event_group_id
                document.record_application_state_change(
                    group_id,
                    {"current_stroke": _stroke_to_state(current_stroke)},
                )
                previous_sink = board.mutation_sink
                board.mutation_sink = lambda mutation: document.record_board_mutation(
                    group_id, mutation
                )
                try:
                    board.add_stroke(current_stroke)
                finally:
                    board.mutation_sink = previous_sink
                current_stroke = None
                draw_event_group_id = None

        def record_state_change(group_id: int, before_state: dict) -> None:
            current_state = capture_application_state()
            if any(current_state.get(key) != value for key, value in before_state.items()):
                document.record_application_state_change(group_id, before_state)

        def record_ui_state_change(kind: str, before_state: dict) -> None:
            current_state = capture_application_state()
            if any(current_state.get(key) != value for key, value in before_state.items()):
                group_id = document.begin_event_group(kind)
                document.record_application_state_change(group_id, before_state)

        def add_drawing_point(point: Point) -> None:
            nonlocal draw_event_group_id
            if current_stroke is None:
                return
            if draw_event_group_id is None:
                draw_event_group_id = document.begin_event_group("draw_gesture")
            before_length = len(current_stroke.points)
            board.add_point(current_stroke, point)
            if len(current_stroke.points) > before_length:
                document.record_stroke_point(draw_event_group_id, before_length)

        def record_eraser_sweep(
            start: Point,
            end: Point,
            working_stroke: Stroke | None,
        ) -> Stroke | None:
            nonlocal eraser_event_group_id
            if eraser_event_group_id is None:
                eraser_event_group_id = begin_board_event_group("eraser_gesture")
            return board.erase_sweep(start, end, eraser_radius, working_stroke)

        def cursor_state_description(state_name: str) -> str:
            return next(
                description
                for state, _, description in CURSOR_STATES
                if state == state_name
            )

        def cursor_state_title(state_name: str) -> str:
            return next(
                title for state, title, _ in CURSOR_STATES if state == state_name
            )

        def begin_cursor_art_event(kind: str) -> None:
            nonlocal cursor_event_group_id, cursor_event_before
            cursor_event_group_id = document.begin_event_group(kind)
            cursor_event_before = deepcopy(cursor_artwork)

        def finish_cursor_art_event() -> None:
            nonlocal cursor_event_group_id, cursor_event_before
            cursor_artwork[selected_cursor_state] = [
                _stroke_to_state(stroke)
                for stroke in cursor_editor_board.strokes
            ]
            if cursor_event_before != cursor_artwork:
                document.record_application_state_change(
                    cursor_event_group_id,
                    {"cursor_artwork": cursor_event_before},
                )
                _refresh_cursor_handles()
            cursor_event_group_id = None
            cursor_event_before = None

        def commit_cursor_stroke() -> None:
            nonlocal cursor_current_stroke
            if cursor_current_stroke is None:
                return
            if cursor_event_group_id is None:
                begin_cursor_art_event("cursor_art_drawn")
            if cursor_current_stroke.points:
                cursor_editor_board.add_stroke(cursor_current_stroke)
            cursor_current_stroke = None
            finish_cursor_art_event()

        def add_cursor_point(point: Point) -> None:
            if cursor_current_stroke is not None:
                cursor_editor_board.add_point(cursor_current_stroke, point)

        def toggle_cursor_editor() -> None:
            nonlocal cursor_editor_open, cursor_editor_board, cursor_editor_view
            nonlocal main_view_state, cursor_current_stroke
            nonlocal panning, pan_event_group_id, eraser_active
            nonlocal eraser_position, last_eraser_position, eraser_working_stroke
            nonlocal cursor_eraser_active, cursor_eraser_position
            nonlocal cursor_eraser_previous, cursor_eraser_working_stroke
            before_state = {
                "cursor_editor_open": cursor_editor_open,
                "view": capture_application_state()["view"],
                "main_view": capture_application_state()["main_view"],
                "cursor_editor_view": capture_application_state()["cursor_editor_view"],
            }
            if cursor_editor_open:
                commit_cursor_stroke()
                if cursor_eraser_active:
                    finish_cursor_art_event()
                cursor_eraser_active = False
                cursor_eraser_position = None
                cursor_eraser_previous = None
                cursor_eraser_working_stroke = None
                cursor_editor_view = {
                    "scale": presenter.scale,
                    "offset_x": presenter.offset_x,
                    "offset_y": presenter.offset_y,
                }
                cursor_editor_open = False
                presenter.restore_view_state(main_view_state)
            else:
                commit_current_stroke()
                end_board_event_group()
                panning = False
                pan_event_group_id = None
                eraser_active = False
                eraser_position = None
                last_eraser_position = None
                eraser_working_stroke = None
                main_view_state = {
                    "scale": presenter.scale,
                    "offset_x": presenter.offset_x,
                    "offset_y": presenter.offset_y,
                }
                cursor_editor_open = True
                cursor_editor_board = _cursor_board(
                    cursor_artwork, selected_cursor_state
                )
                presenter.scale = 8.0
                presenter.center_on(
                    cursor_editor_board, CURSOR_HOTSPOT[0], CURSOR_HOTSPOT[1]
                )
                cursor_editor_view = {
                    "scale": presenter.scale,
                    "offset_x": presenter.offset_x,
                    "offset_y": presenter.offset_y,
                }
            record_ui_state_change("cursor_studio_toggled", before_state)
            _refresh_cursor_handles()

        def update_active_cursor() -> None:
            nonlocal current_cursor_state
            mouse_x, mouse_y = c_int(), c_int()
            sdl2.SDL_GetMouseState(byref(mouse_x), byref(mouse_y))
            if cursor_editor_open:
                next_state = "__editor__"
            elif panning:
                next_state = "panning"
            elif eraser_active:
                next_state = "erasing"
            elif presenter.navigator_contains(mouse_x.value, mouse_y.value):
                next_state = "navigator"
            elif mouse_y.value < presenter.canvas_rect.y:
                next_state = "ui"
            elif current_stroke is not None:
                next_state = "drawing"
            elif presenter.inside_board(mouse_x.value, mouse_y.value, board):
                next_state = "pen"
            else:
                next_state = "outside_board"
            if next_state != current_cursor_state:
                sdl2.SDL_SetCursor(cursor_handles[next_state])
                current_cursor_state = next_state

        application_state_provider = capture_application_state
        running = True
        event = sdl2.SDL_Event()

        while running:
            while sdl2.SDL_PollEvent(byref(event)):
                if event.type == sdl2.SDL_QUIT:
                    running = False
                elif event.type == sdl2.SDL_WINDOWEVENT:
                    if event.window.event == sdl2.SDL_WINDOWEVENT_FOCUS_LOST:
                        if cursor_eraser_active:
                            finish_cursor_art_event()
                        panning = False
                        eraser_active = False
                        cursor_eraser_active = False
                        eraser_position = None
                        last_eraser_position = None
                        eraser_working_stroke = None
                        cursor_eraser_position = None
                        cursor_eraser_previous = None
                        cursor_eraser_working_stroke = None
                        pan_event_group_id = None
                        end_board_event_group()
                    elif event.window.event in (
                        sdl2.SDL_WINDOWEVENT_RESIZED,
                        sdl2.SDL_WINDOWEVENT_SIZE_CHANGED,
                    ):
                        before_window = dict(latest_window_state)
                        latest_window_state = _window_state(window)
                        if (
                            before_window["width"] != latest_window_state["width"]
                            or before_window["height"] != latest_window_state["height"]
                            or before_window["maximized"] != latest_window_state["maximized"]
                            or before_window["fullscreen"] != latest_window_state["fullscreen"]
                        ):
                            group_id = document.begin_event_group("window_resized")
                            document.record_application_state_change(
                                group_id, {"window": before_window}
                            )
                elif event.type == sdl2.SDL_KEYDOWN:
                    key = event.key.keysym.sym
                    modifiers = event.key.keysym.mod
                    if key == sdl2.SDLK_ESCAPE:
                        if canvas_picker_open and not cursor_editor_open:
                            canvas_picker_open = False
                        elif cursor_editor_open:
                            toggle_cursor_editor()
                        else:
                            running = False
                    elif key == sdl2.SDLK_s and modifiers & sdl2.KMOD_CTRL:
                        if modifiers & sdl2.KMOD_SHIFT:
                            if active_canvas_id is None or active_branch_id is None:
                                continue
                            destination = _choose_file(
                                "Save canvas as a universe",
                                True,
                                (("WhiteBoard universe", "*.db"),),
                                ".db",
                            )
                            if destination is not None:
                                persist_active_document()
                                universe.export_canvas_universe(
                                    destination, active_canvas_id, active_branch_id
                                )
                        else:
                            persist_active_document()
                    elif (
                        modifiers & sdl2.KMOD_CTRL
                        and key == sdl2.SDLK_n
                        and not event.key.repeat
                    ):
                        name = _ask_name("Create canvas", "Canvas name:")
                        if name:
                            create_canvas(name)
                    elif (
                        modifiers & sdl2.KMOD_CTRL
                        and key == sdl2.SDLK_b
                        and not event.key.repeat
                        and active_canvas_id is not None
                    ):
                        name = _ask_name("Create branch", "Branch name:")
                        if name:
                            create_canvas_branch(name)
                    elif (
                        modifiers & sdl2.KMOD_CTRL
                        and key == sdl2.SDLK_i
                        and not event.key.repeat
                    ):
                        source = _choose_file(
                            "Append canvas or universe",
                            False,
                            (
                                ("WhiteBoard canvases and universes", "*.wb *.db"),
                                ("WhiteBoard canvas", "*.wb"),
                                ("Universe database", "*.db"),
                            ),
                            ".wb",
                        )
                        if source is not None:
                            import_canvas(source)
                    elif (
                        modifiers & sdl2.KMOD_CTRL
                        and key == sdl2.SDLK_o
                        and not event.key.repeat
                    ):
                        selected_universe = _choose_file(
                            "Open universe",
                            False,
                            (("WhiteBoard universe", "*.db"),),
                            ".db",
                        )
                        if selected_universe is not None:
                            switch_universe(selected_universe)
                    elif (
                        modifiers & sdl2.KMOD_CTRL
                        and key == sdl2.SDLK_e
                        and not event.key.repeat
                        and active_canvas_id is not None
                        and active_branch_id is not None
                    ):
                        destination = _choose_file(
                            "Save canvas as a standalone .wb file",
                            True,
                            (("WhiteBoard canvas", "*.wb"),),
                            ".wb",
                        )
                        if destination is not None:
                            persist_active_document()
                            universe.export_canvas_file(
                                destination, active_canvas_id, active_branch_id
                            )
                    elif key == sdl2.SDLK_z and not event.key.repeat:
                        if cursor_editor_open:
                            if cursor_eraser_active:
                                finish_cursor_art_event()
                                cursor_eraser_active = False
                                cursor_eraser_position = None
                                cursor_eraser_previous = None
                                cursor_eraser_working_stroke = None
                            if cursor_current_stroke:
                                commit_cursor_stroke()
                            if cursor_editor_board.strokes:
                                begin_cursor_art_event("cursor_mark_removed")
                                cursor_editor_board.remove_last_stroke()
                                finish_cursor_art_event()
                        else:
                            begin_board_event_group("stroke_deleted")
                            board.remove_last_stroke()
                            end_board_event_group()
                    elif key == sdl2.SDLK_r and not event.key.repeat:
                        if cursor_eraser_active:
                            finish_cursor_art_event()
                            cursor_eraser_active = False
                            cursor_eraser_position = None
                            cursor_eraser_previous = None
                            cursor_eraser_working_stroke = None
                        if cursor_editor_open and cursor_current_stroke:
                            commit_cursor_stroke()
                        end_board_event_group()
                        panning = False
                        pan_event_group_id = None
                        draw_event_group_id = None
                        application_state = capture_application_state()
                        if document.rewind(board, application_state):
                            restore_application_state(application_state)
                            persist_active_document()
                            eraser_working_stroke = None
                            last_eraser_position = eraser_position
                            latest_window_state = _window_state(window)
                    elif key == sdl2.SDLK_c and not event.key.repeat:
                        toggle_cursor_editor()
                    elif cursor_editor_open and key in (
                        sdl2.SDLK_1,
                        sdl2.SDLK_2,
                        sdl2.SDLK_3,
                        sdl2.SDLK_4,
                        sdl2.SDLK_5,
                        sdl2.SDLK_6,
                        sdl2.SDLK_7,
                    ):
                        if cursor_eraser_active:
                            finish_cursor_art_event()
                            cursor_eraser_active = False
                            cursor_eraser_position = None
                            cursor_eraser_previous = None
                            cursor_eraser_working_stroke = None
                        if cursor_current_stroke:
                            commit_cursor_stroke()
                        index = key - sdl2.SDLK_1
                        previous_state = selected_cursor_state
                        selected_cursor_state = CURSOR_STATES[index][0]
                        cursor_editor_board = _cursor_board(
                            cursor_artwork, selected_cursor_state
                        )
                        record_ui_state_change(
                            "cursor_state_selected",
                            {"selected_cursor_state": previous_state},
                        )
                    elif cursor_editor_open and key in (
                        sdl2.SDLK_8,
                        sdl2.SDLK_9,
                        sdl2.SDLK_0,
                    ):
                        preset_index = {
                            sdl2.SDLK_8: 0,
                            sdl2.SDLK_9: 1,
                            sdl2.SDLK_0: 2,
                        }[key]
                        if preset_index < len(config.brush["pen_presets"]):
                            before_color = list(brush_color)
                            brush_color = tuple(
                                config.brush["pen_presets"][preset_index]
                            )
                            record_ui_state_change(
                                "brush_color_changed",
                                {"brush_color": before_color},
                            )
                    elif key in (sdl2.SDLK_EQUALS, sdl2.SDLK_PLUS, sdl2.SDLK_KP_PLUS):
                        if cursor_editor_open:
                            before_size = cursor_brush_size
                            cursor_brush_size = min(
                                CURSOR_ART_SIZE,
                                cursor_brush_size + 1,
                            )
                            record_ui_state_change(
                                "cursor_brush_size_changed",
                                {"cursor_brush_size": before_size},
                            )
                        else:
                            before_size = brush_size
                            brush_size = min(
                                int(config.brush["maximum_size"]), brush_size + 1
                            )
                            record_ui_state_change(
                                "brush_size_changed", {"brush_size": before_size}
                            )
                    elif key in (sdl2.SDLK_MINUS, sdl2.SDLK_KP_MINUS):
                        if cursor_editor_open:
                            before_size = cursor_brush_size
                            cursor_brush_size = max(1, cursor_brush_size - 1)
                            record_ui_state_change(
                                "cursor_brush_size_changed",
                                {"cursor_brush_size": before_size},
                            )
                        else:
                            before_size = brush_size
                            brush_size = max(
                                int(config.brush["minimum_size"]), brush_size - 1
                            )
                            record_ui_state_change(
                                "brush_size_changed", {"brush_size": before_size}
                            )
                    elif key == sdl2.SDLK_1:
                        before_color = list(brush_color)
                        brush_color = tuple(config.brush["pen_presets"][0])
                        record_ui_state_change(
                            "brush_color_changed", {"brush_color": before_color}
                        )
                    elif key == sdl2.SDLK_2:
                        if len(config.brush["pen_presets"]) > 1:
                            before_color = list(brush_color)
                            brush_color = tuple(config.brush["pen_presets"][1])
                            record_ui_state_change(
                                "brush_color_changed", {"brush_color": before_color}
                            )
                    elif key == sdl2.SDLK_3:
                        if len(config.brush["pen_presets"]) > 2:
                            before_color = list(brush_color)
                            brush_color = tuple(config.brush["pen_presets"][2])
                            record_ui_state_change(
                                "brush_color_changed", {"brush_color": before_color}
                            )
                    elif key == sdl2.SDLK_b:
                        before_shape = brush_shape
                        brush_shape = "square" if brush_shape == "round" else "round"
                        record_ui_state_change(
                            "brush_shape_changed", {"brush_shape": before_shape}
                        )
                elif event.type == sdl2.SDL_MOUSEWHEEL:
                    if event.wheel.y:
                        if canvas_picker_open and not cursor_editor_open:
                            visible_count = max(
                                1,
                                (
                                    presenter.window_height
                                    - presenter.toolbar_height
                                    - 12
                                )
                                // 24,
                            )
                            maximum_offset = max(
                                0, len(universe_canvas_entries()) - visible_count
                            )
                            canvas_list_offset = min(
                                maximum_offset,
                                max(0, canvas_list_offset - event.wheel.y),
                            )
                            continue
                        mouse_x, mouse_y = c_int(), c_int()
                        sdl2.SDL_GetMouseState(byref(mouse_x), byref(mouse_y))
                        x, y = mouse_x.value, mouse_y.value
                        factor = float(config.view["zoom_step"])
                        before_view = {
                            "view": {
                                "scale": presenter.scale,
                                "offset_x": presenter.offset_x,
                                "offset_y": presenter.offset_y,
                            }
                        }
                        group_id = document.begin_event_group("view_zoomed")
                        presenter.zoom_at(x, y, factor if event.wheel.y > 0 else 1 / factor)
                        record_state_change(group_id, before_view)
                elif event.type == sdl2.SDL_MOUSEBUTTONDOWN:
                    x, y = event.button.x, event.button.y
                    if (
                        event.button.button == sdl2.SDL_BUTTON_LEFT
                        and not cursor_editor_open
                    ):
                        if canvas_picker_open:
                            entries = universe_canvas_entries()
                            selected_index = presenter.canvas_list_item_at(
                                x, y, len(entries), canvas_list_offset
                            )
                            if selected_index is not None:
                                canvas_id, branch_id, _ = entries[selected_index]
                                switch_branch(canvas_id, branch_id)
                            canvas_picker_open = False
                            continue
                        if y < presenter.toolbar_height:
                            action = presenter.toolbar_action_at(x, y)
                            if action == "canvas_list":
                                canvas_picker_open = True
                                canvas_list_offset = 0
                            elif action == "new_canvas":
                                name = _ask_name("Create canvas", "Canvas name:")
                                if name:
                                    create_canvas(name)
                            elif action == "branch" and active_canvas_id is not None:
                                name = _ask_name("Create branch", "Branch name:")
                                if name:
                                    create_canvas_branch(name)
                            elif action == "import":
                                source = _choose_file(
                                    "Append canvas or universe",
                                    False,
                                    (
                                        ("WhiteBoard canvases and universes", "*.wb *.db"),
                                        ("WhiteBoard canvas", "*.wb"),
                                        ("Universe database", "*.db"),
                                    ),
                                    ".wb",
                                )
                                if source is not None:
                                    import_canvas(source)
                            elif action == "export_universe" and active_canvas_id is not None:
                                destination = _choose_file(
                                    "Save canvas as a universe",
                                    True,
                                    (("WhiteBoard universe", "*.db"),),
                                    ".db",
                                )
                                if destination is not None:
                                    persist_active_document()
                                    universe.export_canvas_universe(
                                        destination, active_canvas_id, active_branch_id
                                    )
                            elif action == "export_canvas" and active_canvas_id is not None:
                                destination = _choose_file(
                                    "Save canvas as a standalone .wb file",
                                    True,
                                    (("WhiteBoard canvas", "*.wb"),),
                                    ".wb",
                                )
                                if destination is not None:
                                    persist_active_document()
                                    universe.export_canvas_file(
                                        destination, active_canvas_id, active_branch_id
                                    )
                            elif action == "open_universe":
                                selected_universe = _choose_file(
                                    "Open universe",
                                    False,
                                    (("WhiteBoard universe", "*.db"),),
                                    ".db",
                                )
                                if selected_universe is not None:
                                    switch_universe(selected_universe)
                            elif action == "save":
                                persist_active_document()
                            continue
                    if event.button.button == sdl2.SDL_BUTTON_RIGHT:
                        if cursor_editor_open:
                            if cursor_current_stroke:
                                commit_cursor_stroke()
                            begin_cursor_art_event("cursor_art_erase")
                            cursor_eraser_active = True
                            cursor_eraser_position = None
                            cursor_eraser_previous = None
                            cursor_eraser_working_stroke = None
                            if cursor_editor_board and presenter.inside_board(
                                x, y, cursor_editor_board
                            ):
                                cursor_eraser_position = presenter.screen_to_board(x, y)
                                cursor_eraser_working_stroke = (
                                    cursor_editor_board.erase_sweep(
                                        cursor_eraser_position,
                                        cursor_eraser_position,
                                        max(1.0, cursor_brush_size / 2),
                                    )
                                )
                                cursor_eraser_previous = cursor_eraser_position
                        else:
                            if current_stroke:
                                commit_current_stroke()
                            eraser_active = True
                            eraser_position = None
                            last_eraser_position = None
                            eraser_working_stroke = None
                            eraser_event_group_id = begin_board_event_group("eraser_gesture")
                            if _eraser_area_contains(presenter, x, y):
                                eraser_position = presenter.screen_to_board(x, y)
                                eraser_working_stroke = record_eraser_sweep(
                                    eraser_position,
                                    eraser_position,
                                    None,
                                )
                                last_eraser_position = eraser_position
                    elif event.button.button == sdl2.SDL_BUTTON_MIDDLE:
                        panning = True
                        last_mouse = (x, y)
                        pan_event_group_id = document.begin_event_group("pan_gesture")
                    elif event.button.button == sdl2.SDL_BUTTON_LEFT:
                        if eraser_active or cursor_eraser_active:
                            continue
                        if cursor_editor_open:
                            if cursor_editor_board and presenter.inside_board(
                                x, y, cursor_editor_board
                            ):
                                if cursor_current_stroke:
                                    commit_cursor_stroke()
                                begin_cursor_art_event("cursor_art_drawn")
                                cursor_current_stroke = Stroke(
                                    Brush(brush_color, cursor_brush_size, brush_shape)
                                )
                                add_cursor_point(presenter.screen_to_board(x, y))
                        else:
                            navigator_point = presenter.navigator_to_board(x, y, board)
                            if navigator_point is not None:
                                before_view = {
                                    "view": {
                                        "scale": presenter.scale,
                                        "offset_x": presenter.offset_x,
                                        "offset_y": presenter.offset_y,
                                    }
                                }
                                presenter.center_on(board, *navigator_point)
                                record_ui_state_change("navigator_recentered", before_view)
                            elif presenter.navigator_contains(x, y):
                                continue
                            elif (
                                active_canvas_id is not None
                                and y >= presenter.canvas_rect.y
                                and presenter.inside_board(x, y, board)
                            ):
                                current_stroke = Stroke(Brush(brush_color, brush_size, brush_shape))
                                draw_event_group_id = document.begin_event_group("draw_gesture")
                                add_drawing_point(presenter.screen_to_board(x, y))
                elif event.type == sdl2.SDL_MOUSEBUTTONUP:
                    if event.button.button == sdl2.SDL_BUTTON_MIDDLE:
                        panning = False
                        pan_event_group_id = None
                    elif event.button.button == sdl2.SDL_BUTTON_RIGHT:
                        if cursor_editor_open and cursor_eraser_active:
                            cursor_eraser_active = False
                            finish_cursor_art_event()
                            cursor_eraser_position = None
                            cursor_eraser_previous = None
                            cursor_eraser_working_stroke = None
                        else:
                            eraser_active = False
                            eraser_position = None
                            last_eraser_position = None
                            eraser_working_stroke = None
                            end_board_event_group()
                    elif event.button.button == sdl2.SDL_BUTTON_LEFT and current_stroke:
                        commit_current_stroke()
                    elif (
                        event.button.button == sdl2.SDL_BUTTON_LEFT
                        and cursor_editor_open
                        and cursor_current_stroke
                    ):
                        commit_cursor_stroke()
                elif event.type == sdl2.SDL_MOUSEMOTION:
                    x, y = event.motion.x, event.motion.y
                    if panning:
                        if pan_event_group_id is None:
                            pan_event_group_id = document.begin_event_group("pan_gesture")
                        before_view = {
                            "view": {
                                "scale": presenter.scale,
                                "offset_x": presenter.offset_x,
                                "offset_y": presenter.offset_y,
                            }
                        }
                        presenter.offset_x += x - last_mouse[0]
                        presenter.offset_y += y - last_mouse[1]
                        last_mouse = (x, y)
                        record_state_change(pan_event_group_id, before_view)
                        if eraser_active:
                            eraser_position = None
                            last_eraser_position = None
                    elif cursor_eraser_active:
                        if cursor_editor_board and presenter.inside_board(
                            x, y, cursor_editor_board
                        ):
                            next_position = presenter.screen_to_board(x, y)
                            start_position = cursor_eraser_previous or next_position
                            cursor_eraser_working_stroke = (
                                cursor_editor_board.erase_sweep(
                                    start_position,
                                    next_position,
                                    max(1.0, cursor_brush_size / 2),
                                    cursor_eraser_working_stroke,
                                )
                            )
                            cursor_eraser_position = next_position
                            cursor_eraser_previous = next_position
                        else:
                            cursor_eraser_position = None
                            cursor_eraser_previous = None
                    elif cursor_editor_open and cursor_current_stroke:
                        if presenter.inside_board(x, y, cursor_editor_board):
                            add_cursor_point(presenter.screen_to_board(x, y))
                    elif eraser_active:
                        if _eraser_area_contains(presenter, x, y):
                            next_position = presenter.screen_to_board(x, y)
                            start_position = last_eraser_position or next_position
                            eraser_working_stroke = record_eraser_sweep(
                                start_position,
                                next_position,
                                eraser_working_stroke,
                            )
                            eraser_position = next_position
                            last_eraser_position = next_position
                        else:
                            eraser_position = None
                            last_eraser_position = None
                    elif current_stroke and presenter.inside_board(x, y, board):
                        add_drawing_point(presenter.screen_to_board(x, y))

                latest_application_state = capture_application_state()
                latest_window_state = latest_application_state["window"]

            update_active_cursor()
            display_board = cursor_editor_board if cursor_editor_open else board
            display_filename = (
                f"{cursor_state_title(selected_cursor_state)} cursor "
                f"({CURSOR_ART_SIZE}x{CURSOR_ART_SIZE}, origin at center)"
                if cursor_editor_open
                else universe_path.name
            )
            display_eraser_radius = (
                max(1.0, cursor_brush_size / 2)
                if cursor_editor_open and cursor_eraser_active
                else eraser_radius
            )
            presenter.render(
                display_board,
                display_filename,
                cursor_brush_size if cursor_editor_open else brush_size,
                brush_shape,
                (
                    cursor_current_stroke
                    if cursor_editor_open
                    else current_stroke
                ),
                (
                    cursor_eraser_position
                    if cursor_editor_open and cursor_eraser_active
                    else eraser_position if eraser_active else None
                ),
                display_eraser_radius
                if eraser_active or cursor_eraser_active
                else None,
                cursor_editor=cursor_editor_open,
                cursor_description=cursor_state_description(selected_cursor_state),
                universe_name=universe_path.name,
                canvas_name=(
                    universe.canvas_name(active_canvas_id)
                    if active_canvas_id is not None
                    else ""
                ),
                branch_name=(
                    universe.branch_name(active_branch_id)
                    if active_branch_id is not None
                    else ""
                ),
                canvas_list_open=canvas_picker_open,
                canvas_entries=[
                    entry[2] for entry in universe_canvas_entries()
                ],
                canvas_list_offset=canvas_list_offset,
            )

    except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
        print(f"WhiteBoard failed: {error}", file=sys.stderr)
        return 1
    finally:
        try:
            if current_stroke:
                if "commit_current_stroke" in locals():
                    commit_current_stroke()
                else:
                    board.add_stroke(current_stroke)
            if cursor_current_stroke and "commit_cursor_stroke" in locals():
                commit_cursor_stroke()
            if "end_board_event_group" in locals():
                end_board_event_group()
            application_state = (
                application_state_provider()
                if application_state_provider is not None
                else saved_application_state
            )
            document.save(board, application_state)
            if active_canvas_id is not None and active_branch_id is not None:
                universe.save_document(
                    active_canvas_id,
                    active_branch_id,
                    document_path.read_bytes(),
                )
        except Exception as error:
            print(f"Unable to save the active canvas: {error}", file=sys.stderr)
        document.close()
        if universe:
            universe.close()
        if temporary_documents:
            temporary_documents.cleanup()
        if cursor_handles:
            sdl2.SDL_SetCursor(sdl2.SDL_GetDefaultCursor())
            for handle in cursor_handles.values():
                sdl2.SDL_FreeCursor(handle)
        if presenter:
            presenter.close()
        if gl_context:
            sdl2.SDL_GL_DeleteContext(gl_context)
        if window:
            sdl2.SDL_DestroyWindow(window)
        sdl2.SDL_Quit()
    return 0
