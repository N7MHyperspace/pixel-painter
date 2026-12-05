"""Application orchestration and SDL2 event loop."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from ctypes import byref, c_int
from pathlib import Path

import sdl2

from whiteboard.config import AppConfig
from whiteboard.domain.board import Board, Brush, Point, Stroke
from whiteboard.persistence.document import Document
from whiteboard.ui.renderer import SDLRenderer


ROOT = Path(__file__).resolve().parent.parent


def _arguments():
    parser = argparse.ArgumentParser(description="WhiteBoard SDL2 drawing application")
    parser.add_argument("document", nargs="?", help="SQLite .wb document to open or create")
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    return parser.parse_args()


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
    saved_application_state = None
    try:
        config = AppConfig.load(args.config)
        configured_file = Path(config.board["initial_file"])
        document_path = Path(args.document) if args.document else configured_file
        if not document_path.is_absolute():
            document_path = ROOT / document_path
        document_path.parent.mkdir(parents=True, exist_ok=True)
        default_board = Board(
            int(config.board["width"]),
            int(config.board["height"]),
            tuple(config.board["background"]),
        )
        document = Document(document_path)
        board = document.load_or_create(default_board)
        saved_application_state = document.load_application_state() or {}
    except (ValueError, OSError, sqlite3.Error) as error:
        print(f"WhiteBoard startup failed: {error}", file=sys.stderr)
        if document:
            document.close()
        return 1

    window = None
    gl_context = None
    presenter = None
    current_stroke = None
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
        brush_size = int(saved_application_state.get("brush_size", config.brush["size"]))
        brush_color = tuple(saved_application_state.get("brush_color", config.brush["color"]))
        brush_shape = str(saved_application_state.get("brush_shape", config.brush["shape"]))
        current_stroke = _stroke_from_state(
            saved_application_state.get("current_stroke")
        )
        if "view" in saved_application_state:
            presenter.restore_view_state(saved_application_state["view"])

        def capture_application_state() -> dict:
            return {
                "brush_size": brush_size,
                "brush_color": list(brush_color),
                "brush_shape": brush_shape,
                "view": {
                    "scale": presenter.scale,
                    "offset_x": presenter.offset_x,
                    "offset_y": presenter.offset_y,
                },
                "window": _window_state(window),
                "current_stroke": _stroke_to_state(current_stroke),
            }

        def restore_application_state(state: dict) -> None:
            nonlocal brush_size, brush_color, brush_shape, current_stroke
            brush_size = int(state["brush_size"])
            brush_color = tuple(state["brush_color"])
            brush_shape = str(state["brush_shape"])
            current_stroke = _stroke_from_state(state.get("current_stroke"))
            presenter.restore_view_state(state["view"])
            _restore_window_state(window, state["window"])

        presenter.render(
            board,
            document_path.name,
            brush_size,
            brush_shape,
            current_stroke,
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

        application_state_provider = capture_application_state
        running = True
        event = sdl2.SDL_Event()

        while running:
            while sdl2.SDL_PollEvent(byref(event)):
                if event.type == sdl2.SDL_QUIT:
                    running = False
                elif event.type == sdl2.SDL_WINDOWEVENT:
                    if event.window.event == sdl2.SDL_WINDOWEVENT_FOCUS_LOST:
                        panning = False
                        eraser_active = False
                        eraser_position = None
                        last_eraser_position = None
                        eraser_working_stroke = None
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
                        running = False
                    elif key == sdl2.SDLK_s and modifiers & sdl2.KMOD_CTRL:
                        document.save(board, capture_application_state())
                    elif key == sdl2.SDLK_z and not event.key.repeat:
                        begin_board_event_group("stroke_deleted")
                        board.remove_last_stroke()
                        end_board_event_group()
                    elif key == sdl2.SDLK_r and not event.key.repeat:
                        end_board_event_group()
                        panning = False
                        pan_event_group_id = None
                        draw_event_group_id = None
                        application_state = capture_application_state()
                        if document.rewind(board, application_state):
                            restore_application_state(application_state)
                            eraser_working_stroke = None
                            last_eraser_position = eraser_position
                            latest_window_state = _window_state(window)
                    elif key in (sdl2.SDLK_EQUALS, sdl2.SDLK_PLUS, sdl2.SDLK_KP_PLUS):
                        before_size = brush_size
                        brush_size = min(int(config.brush["maximum_size"]), brush_size + 1)
                        record_ui_state_change(
                            "brush_size_changed", {"brush_size": before_size}
                        )
                    elif key in (sdl2.SDLK_MINUS, sdl2.SDLK_KP_MINUS):
                        before_size = brush_size
                        brush_size = max(int(config.brush["minimum_size"]), brush_size - 1)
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
                    if event.button.button == sdl2.SDL_BUTTON_RIGHT:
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
                        if eraser_active:
                            continue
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
                        elif y >= presenter.canvas_rect.y and presenter.inside_board(x, y, board):
                            current_stroke = Stroke(Brush(brush_color, brush_size, brush_shape))
                            draw_event_group_id = document.begin_event_group("draw_gesture")
                            add_drawing_point(presenter.screen_to_board(x, y))
                elif event.type == sdl2.SDL_MOUSEBUTTONUP:
                    if event.button.button == sdl2.SDL_BUTTON_MIDDLE:
                        panning = False
                        pan_event_group_id = None
                    elif event.button.button == sdl2.SDL_BUTTON_RIGHT:
                        eraser_active = False
                        eraser_position = None
                        last_eraser_position = None
                        eraser_working_stroke = None
                        end_board_event_group()
                    elif event.button.button == sdl2.SDL_BUTTON_LEFT and current_stroke:
                        commit_current_stroke()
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

            presenter.render(
                board,
                document_path.name,
                brush_size,
                brush_shape,
                current_stroke,
                eraser_position if eraser_active else None,
                eraser_radius,
            )

    except (RuntimeError, OSError, sqlite3.Error) as error:
        print(f"WhiteBoard failed: {error}", file=sys.stderr)
        return 1
    finally:
        try:
            if current_stroke:
                if "commit_current_stroke" in locals():
                    commit_current_stroke()
                else:
                    board.add_stroke(current_stroke)
            if "end_board_event_group" in locals():
                end_board_event_group()
            application_state = (
                application_state_provider()
                if application_state_provider is not None
                else saved_application_state
            )
            document.save(board, application_state)
        except Exception as error:
            print(f"Unable to save '{document_path}': {error}", file=sys.stderr)
        document.close()
        if presenter:
            presenter.close()
        if gl_context:
            sdl2.SDL_GL_DeleteContext(gl_context)
        if window:
            sdl2.SDL_DestroyWindow(window)
        sdl2.SDL_Quit()
    return 0
