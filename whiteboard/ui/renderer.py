"""OpenGL 3.3 core renderer for the board and its interface."""

from __future__ import annotations

import math
import sys
from array import array
from collections.abc import MutableSequence
from ctypes import byref, c_float, c_int, c_uint64, c_void_p, sizeof, string_at
from pathlib import Path
from time import perf_counter_ns

import sdl2
from OpenGL import GL

from whiteboard.domain.board import Board, Brush, Color, Point, Stroke


_VERTEX_SHADER = """#version 330 core
layout (location = 0) in vec2 a_position;
layout (location = 1) in vec4 a_color;
layout (location = 2) in vec2 a_uv;

uniform vec2 u_resolution;
uniform vec2 u_origin;
uniform float u_scale;

out vec4 v_color;
out vec2 v_uv;

void main() {
    vec2 screen = u_origin + a_position * u_scale;
    vec2 clip = (screen / u_resolution) * 2.0 - 1.0;
    gl_Position = vec4(clip.x, -clip.y, 0.0, 1.0);
    v_color = a_color;
    v_uv = a_uv;
}
"""

_FRAGMENT_SHADER = """#version 330 core
in vec4 v_color;
in vec2 v_uv;

uniform sampler2D u_texture;
uniform bool u_textured;

out vec4 fragment_color;

void main() {
    fragment_color = u_textured ? texture(u_texture, v_uv) * v_color : v_color;
}
"""

_FLOATS_PER_VERTEX = 8
_BYTES_PER_VERTEX = _FLOATS_PER_VERTEX * 4
_UNIVERSE_TOOLBAR_BUTTONS = (
    ("canvas_list", 12, 88, "Canvases"),
    ("new_canvas", 94, 146, "New"),
    ("branch", 152, 220, "Branch"),
    ("import", 226, 280, "Import"),
    ("export_universe", 286, 400, "Save universe"),
    ("export_canvas", 406, 492, "Save canvas"),
    ("open_universe", 498, 600, "Open universe"),
    ("save", 606, 656, "Save"),
)


class SDLRenderer:
    """Uploads batched board geometry to GPU buffers and draws it with shaders."""

    def __init__(self, window, config):
        self.window = window
        self.config = config
        self.toolbar_height = int(config.view["toolbar_height"])
        self.navigator_width = int(config.view["navigator_width"])
        self.navigator_height = int(config.view["navigator_height"])
        self.canvas_rect = sdl2.SDL_Rect()
        self.window_width = 0
        self.window_height = 0
        self.drawable_width = 0
        self.drawable_height = 0
        self.navigator_rect = sdl2.SDL_Rect()
        self.navigator_map_rect = sdl2.SDL_Rect()
        self._initial_view_positioned = False
        self.scale = float(config.view["initial_zoom"])
        self.offset_x = 0.0
        self.offset_y = 0.0
        self._board_revision = -1
        self._board_model: Board | None = None
        self._board_vertex_count = 0
        self.last_geometry_build_ms = 0.0
        self.last_board_upload_ms = 0.0
        self._gpu_timing = False
        self._gpu_queries = []
        self._textures = {}
        self._ttf = None
        self._font = None

        self.program = self._create_program()
        self.vao = GL.glGenVertexArrays(1)
        GL.glBindVertexArray(self.vao)
        self.board_vbo = GL.glGenBuffers(1)
        self.dynamic_vbo = GL.glGenBuffers(1)
        self.ui_vbo = GL.glGenBuffers(1)
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, self.board_vbo)
        for location, size, offset in ((0, 2, 0), (1, 4, 2 * 4), (2, 2, 6 * 4)):
            GL.glEnableVertexAttribArray(location)
            GL.glVertexAttribPointer(
                location,
                size,
                GL.GL_FLOAT,
                GL.GL_FALSE,
                _BYTES_PER_VERTEX,
                c_void_p(offset),
            )
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        GL.glDisable(GL.GL_DEPTH_TEST)
        GL.glUseProgram(self.program)
        GL.glUniform1i(GL.glGetUniformLocation(self.program, "u_texture"), 0)
        self._initialize_font()

    def _create_program(self):
        shaders = []
        for shader_type, source in (
            (GL.GL_VERTEX_SHADER, _VERTEX_SHADER),
            (GL.GL_FRAGMENT_SHADER, _FRAGMENT_SHADER),
        ):
            shader = GL.glCreateShader(shader_type)
            GL.glShaderSource(shader, source)
            GL.glCompileShader(shader)
            if not GL.glGetShaderiv(shader, GL.GL_COMPILE_STATUS):
                message = GL.glGetShaderInfoLog(shader).decode("utf-8", errors="replace")
                GL.glDeleteShader(shader)
                raise RuntimeError(f"OpenGL shader compilation failed: {message}")
            shaders.append(shader)

        program = GL.glCreateProgram()
        for shader in shaders:
            GL.glAttachShader(program, shader)
        GL.glLinkProgram(program)
        for shader in shaders:
            GL.glDeleteShader(shader)
        if not GL.glGetProgramiv(program, GL.GL_LINK_STATUS):
            message = GL.glGetProgramInfoLog(program).decode("utf-8", errors="replace")
            GL.glDeleteProgram(program)
            raise RuntimeError(f"OpenGL shader link failed: {message}")
        return program

    def _initialize_font(self):
        try:
            import sdl2.sdlttf as sdlttf
        except ImportError:
            print("SDL_ttf is unavailable; toolbar text is disabled.", file=sys.stderr)
            return

        if sdlttf.TTF_Init() != 0:
            print(
                "SDL_ttf could not initialize; toolbar text is disabled: "
                + sdl2.SDL_GetError().decode("utf-8", errors="replace"),
                file=sys.stderr,
            )
            return
        self._ttf = sdlttf
        font_path = self._find_font()
        if not font_path:
            print("No supported system font found; toolbar text is disabled.", file=sys.stderr)
            return
        self._font = sdlttf.TTF_OpenFont(font_path.encode("utf-8"), 15)
        if not self._font:
            print(
                "Unable to open the system font; toolbar text is disabled: "
                + sdlttf.TTF_GetError().decode("utf-8", errors="replace"),
                file=sys.stderr,
            )

    @staticmethod
    def _find_font():
        candidates = (
            Path("C:/Windows/Fonts/segoeui.ttf"),
            Path("C:/Windows/Fonts/arial.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        )
        return next((str(path) for path in candidates if path.exists()), None)

    def render(
        self,
        board: Board,
        filename: str,
        brush_size: int,
        brush_shape: str,
        current_stroke: Stroke | None = None,
        eraser_position: Point | None = None,
        eraser_radius: float | None = None,
        cursor_editor: bool = False,
        cursor_description: str = "",
        universe_name: str = "",
        canvas_name: str = "",
        branch_name: str = "",
        canvas_list_open: bool = False,
        canvas_entries: list[str] | None = None,
        canvas_list_offset: int = 0,
    ) -> None:
        width, height, drawable_width, drawable_height = self._get_dimensions()
        if width <= 0 or height <= 0 or drawable_width <= 0 or drawable_height <= 0:
            return
        self.window_width, self.window_height = width, height
        self.drawable_width, self.drawable_height = drawable_width, drawable_height
        self.canvas_rect = sdl2.SDL_Rect(
            0, self.toolbar_height, width, max(0, height - self.toolbar_height)
        )
        if not self._initial_view_positioned:
            self.center_on(board, board.width / 2, board.height / 2)
            self._initial_view_positioned = True

        GL.glViewport(0, 0, drawable_width, drawable_height)
        GL.glClearColor(250 / 255, 250 / 255, 250 / 255, 1)
        GL.glClear(GL.GL_COLOR_BUFFER_BIT)
        GL.glUseProgram(self.program)
        GL.glBindVertexArray(self.vao)
        GL.glUniform2f(
            GL.glGetUniformLocation(self.program, "u_resolution"), width, height
        )
        GL.glUniform1i(GL.glGetUniformLocation(self.program, "u_textured"), GL.GL_FALSE)
        if self._gpu_timing:
            query = int(GL.glGenQueries(1)[0])
            GL.glBeginQuery(GL.GL_TIME_ELAPSED, query)
            self._gpu_queries.append(query)

        ui_vertices = []
        self._add_rect(ui_vertices, 0, 0, width, height, (250, 250, 250, 255))
        self._add_rect(ui_vertices, 0, self.toolbar_height, width, height, (220, 220, 220, 255))
        self._add_rect(ui_vertices, 0, 0, width, self.toolbar_height, self.config.ui["panel"])
        self._add_rect(
            ui_vertices, 0, self.toolbar_height - 1, width, self.toolbar_height,
            self.config.ui["border"],
        )
        if not cursor_editor:
            border = self.config.ui["border"]
            for _, left, right, _ in _UNIVERSE_TOOLBAR_BUTTONS:
                self._add_rect(
                    ui_vertices,
                    left,
                    26,
                    right,
                    min(49, self.toolbar_height - 2),
                    self.config.ui["button"],
                )
                self._add_rect(ui_vertices, left, 26, right, 27, border)
                self._add_rect(
                    ui_vertices,
                    left,
                    min(48, self.toolbar_height - 3),
                    right,
                    min(49, self.toolbar_height - 2),
                    border,
                )
                self._add_rect(
                    ui_vertices, left, 26, left + 1, min(49, self.toolbar_height - 2), border
                )
                self._add_rect(
                    ui_vertices,
                    right - 1,
                    26,
                    right,
                    min(49, self.toolbar_height - 2),
                    border,
                )
        self._draw_ui_vertices(ui_vertices)

        if board is not self._board_model or board.revision != self._board_revision:
            started = perf_counter_ns()
            board_vertices = self._stroke_vertices(board.strokes)
            self.last_geometry_build_ms = (perf_counter_ns() - started) / 1_000_000
            started = perf_counter_ns()
            self._upload(self.board_vbo, board_vertices)
            self.last_board_upload_ms = (perf_counter_ns() - started) / 1_000_000
            self._board_vertex_count = len(board_vertices) // _FLOATS_PER_VERTEX
            self._board_revision = board.revision
            self._board_model = board

        self._set_scissor(self.canvas_rect)
        board_background = []
        self._add_rect(
            board_background,
            0,
            0,
            board.width,
            board.height,
            board.background,
        )
        self._draw_dynamic(board_background, self.canvas_rect.x + self.offset_x,
                           self.canvas_rect.y + self.offset_y, self.scale)
        self._set_camera(self.canvas_rect.x + self.offset_x, self.canvas_rect.y + self.offset_y, self.scale)
        if self._board_vertex_count:
            self._draw_buffer(self.board_vbo, self._board_vertex_count)
        if current_stroke:
            self._draw_dynamic(
                self._stroke_vertices([current_stroke]),
                self.canvas_rect.x + self.offset_x,
                self.canvas_rect.y + self.offset_y,
                self.scale,
            )
        if eraser_position is not None and eraser_radius is not None and eraser_radius > 0:
            outline_width = min(eraser_radius, max(1.0, 1.5 / self.scale))
            eraser_vertices = self._circle_outline_vertices(
                eraser_position,
                eraser_radius,
                eraser_radius - outline_width,
                (*self.config.ui["accent"][:3], 230),
            )
            self._draw_dynamic(
                eraser_vertices,
                self.canvas_rect.x + self.offset_x,
                self.canvas_rect.y + self.offset_y,
                self.scale,
            )
        if cursor_editor:
            origin_x, origin_y = board.width / 2, board.height / 2
            marker = []
            marker_color = (*self.config.ui["accent"][:3], 220)
            self._add_rect(
                marker, origin_x - 2.5, origin_y - 0.0625,
                origin_x + 2.5, origin_y + 0.0625, marker_color,
            )
            self._add_rect(
                marker, origin_x - 0.0625, origin_y - 2.5,
                origin_x + 0.0625, origin_y + 2.5, marker_color,
            )
            self._draw_dynamic(
                marker,
                self.canvas_rect.x + self.offset_x,
                self.canvas_rect.y + self.offset_y,
                self.scale,
            )
        GL.glDisable(GL.GL_SCISSOR_TEST)

        if not cursor_editor:
            self._draw_navigator(board, width, height)
            self._draw_text(
                f"WhiteBoard  |  {universe_name or filename}  |  "
                f"{canvas_name or 'No canvas'}  @  {branch_name or '—'}",
                14,
                6,
            )
            self._draw_text(
                "Canvases",
                20,
                30,
            )
            for action, left, _, label in _UNIVERSE_TOOLBAR_BUTTONS[1:]:
                self._draw_text(label, left + 6, 30)
            self._draw_text(
                f"Brush {brush_shape} {brush_size}px  |  1/2/3 pen  |  wheel zoom  |  "
                "middle pan  |  right erase  |  C cursor studio",
                674,
                30,
            )
            if canvas_list_open and canvas_entries:
                visible_count = max(
                    1, (height - self.toolbar_height - 12) // 24
                )
                visible_entries = canvas_entries[
                    canvas_list_offset : canvas_list_offset + visible_count
                ]
                panel = []
                row_height = 24
                panel_width = 360
                panel_height = row_height * len(visible_entries) + 8
                self._add_rect(
                    panel, 10, self.toolbar_height + 2,
                    10 + panel_width, self.toolbar_height + 2 + panel_height,
                    (250, 250, 250, 250),
                )
                border = self.config.ui["border"]
                self._add_rect(
                    panel, 10, self.toolbar_height + 2,
                    10 + panel_width, self.toolbar_height + 3, border,
                )
                self._add_rect(
                    panel, 10, self.toolbar_height + 1 + panel_height,
                    10 + panel_width, self.toolbar_height + 2 + panel_height, border,
                )
                self._add_rect(
                    panel, 10, self.toolbar_height + 2,
                    11, self.toolbar_height + 2 + panel_height,
                    border,
                )
                self._add_rect(
                    panel, 9 + panel_width, self.toolbar_height + 2,
                    10 + panel_width, self.toolbar_height + 2 + panel_height,
                    border,
                )
                self._add_rect(
                    panel, 11, self.toolbar_height + 2,
                    13, self.toolbar_height + 2 + panel_height,
                    self.config.ui["accent"],
                )
                self._draw_ui_vertices(panel)
                for index, entry in enumerate(visible_entries):
                    self._draw_text(
                        entry,
                        20,
                        self.toolbar_height + 6 + index * row_height,
                    )
        else:
            self._draw_text(f"Cursor Studio  |  {filename}", 14, 8)
            self._draw_text(
                f"{cursor_description}   1-7: state  |  8/9/0: color  |  "
                "left: draw  |  right: erase  |  -/+: size  |  Z: undo  |  C: return",
                14,
                29,
            )
        if self._gpu_timing:
            GL.glEndQuery(GL.GL_TIME_ELAPSED)
        sdl2.SDL_GL_SwapWindow(self.window)

    @staticmethod
    def toolbar_action_at(x: int, y: int) -> str | None:
        if not 26 <= y < 50:
            return None
        return next(
            (
                action
                for action, left, right, _ in _UNIVERSE_TOOLBAR_BUTTONS
                if left <= x < right
            ),
            None,
        )

    def canvas_list_item_at(
        self, x: int, y: int, count: int, offset: int = 0
    ) -> int | None:
        first_y = self.toolbar_height + 6
        row_height = 24
        row = (y - first_y) // row_height
        visible_count = max(1, (self.window_height - self.toolbar_height - 12) // 24)
        if (
            20 <= x < 370
            and first_y <= y < first_y + min(count - offset, visible_count) * row_height
        ):
            return int(offset + row)
        return None

    def enable_gpu_timing(self) -> None:
        self._gpu_timing = True

    def read_gpu_timings_ms(self) -> list[float]:
        if not self._gpu_queries:
            return []
        GL.glFinish()
        timings = []
        for query in self._gpu_queries:
            nanoseconds = c_uint64()
            GL.glGetQueryObjectui64v(
                query, GL.GL_QUERY_RESULT, byref(nanoseconds)
            )
            timings.append(nanoseconds.value / 1_000_000)
        GL.glDeleteQueries(len(self._gpu_queries), self._gpu_queries)
        self._gpu_queries.clear()
        self._gpu_timing = False
        return timings

    def _get_dimensions(self):
        width, height = c_int(), c_int()
        drawable_width, drawable_height = c_int(), c_int()
        sdl2.SDL_GetWindowSize(self.window, byref(width), byref(height))
        sdl2.SDL_GL_GetDrawableSize(
            self.window, byref(drawable_width), byref(drawable_height)
        )
        return width.value, height.value, drawable_width.value, drawable_height.value

    def screen_to_board(self, x: int, y: int) -> Point:
        return (
            (x - self.canvas_rect.x - self.offset_x) / self.scale,
            (y - self.canvas_rect.y - self.offset_y) / self.scale,
        )

    def inside_board(self, x: int, y: int, board: Board) -> bool:
        bx, by = self.screen_to_board(x, y)
        return 0 <= bx < board.width and 0 <= by < board.height

    def zoom_at(self, x: int, y: int, factor: float) -> None:
        minimum = float(self.config.view["minimum_zoom"])
        maximum = float(self.config.view["maximum_zoom"])
        next_scale = min(maximum, max(minimum, self.scale * factor))
        if next_scale == self.scale:
            return
        board_x, board_y = self.screen_to_board(x, y)
        self.scale = next_scale
        self.offset_x = x - self.canvas_rect.x - board_x * self.scale
        self.offset_y = y - self.canvas_rect.y - board_y * self.scale

    def center_on(self, board: Board, x: float, y: float) -> None:
        self.offset_x = self.canvas_rect.w / 2 - x * self.scale
        self.offset_y = self.canvas_rect.h / 2 - y * self.scale

    def restore_view_state(self, state: dict[str, float]) -> None:
        self.scale = float(state["scale"])
        self.offset_x = float(state["offset_x"])
        self.offset_y = float(state["offset_y"])
        self._initial_view_positioned = True

    @staticmethod
    def _add_vertex(
        vertices: MutableSequence[float],
        x: float,
        y: float,
        color: Color,
        u: float = 0.0,
        v: float = 0.0,
    ) -> None:
        vertices.extend((float(x), float(y), *(channel / 255 for channel in color), u, v))

    def _add_rect(
        self,
        vertices: MutableSequence[float],
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        color: Color,
    ) -> None:
        if x1 >= x2 or y1 >= y2:
            return
        self._add_vertex(vertices, x1, y1, color)
        self._add_vertex(vertices, x2, y1, color)
        self._add_vertex(vertices, x2, y2, color)
        self._add_vertex(vertices, x1, y1, color)
        self._add_vertex(vertices, x2, y2, color)
        self._add_vertex(vertices, x1, y2, color)

    def _stroke_vertices(self, strokes: list[Stroke]) -> array[float]:
        vertices: array[float] = array("f")
        for stroke in strokes:
            points: list[Point] = []
            for point in stroke.points:
                if not points or point != points[-1]:
                    points.append(point)
            if not points:
                continue
            radius = max(0.5, stroke.brush.size / 2)
            if len(points) == 1:
                self._add_stroke_cap(vertices, points[0], radius, stroke.brush)
                continue

            directions: list[Point] = []
            normals: list[Point] = []
            for start, end in zip(points, points[1:]):
                dx, dy = end[0] - start[0], end[1] - start[1]
                length = math.hypot(dx, dy)
                direction = (dx / length, dy / length)
                directions.append(direction)
                normals.append((-direction[1], direction[0]))

            sections: list[tuple[Point, Point]] = []
            for point_index, point in enumerate(points):
                if point_index == 0:
                    offset_x, offset_y = normals[0][0] * radius, normals[0][1] * radius
                elif point_index == len(points) - 1:
                    offset_x, offset_y = (
                        normals[-1][0] * radius,
                        normals[-1][1] * radius,
                    )
                else:
                    previous_normal = normals[point_index - 1]
                    next_normal = normals[point_index]
                    miter_x = previous_normal[0] + next_normal[0]
                    miter_y = previous_normal[1] + next_normal[1]
                    miter_length = math.hypot(miter_x, miter_y)
                    if miter_length < 1e-6:
                        offset_x, offset_y = next_normal[0] * radius, next_normal[1] * radius
                    else:
                        miter_x /= miter_length
                        miter_y /= miter_length
                        denominator = miter_x * next_normal[0] + miter_y * next_normal[1]
                        length = radius / denominator if denominator > 1e-6 else math.inf
                        if length > radius * 4:
                            offset_x, offset_y = (
                                next_normal[0] * radius,
                                next_normal[1] * radius,
                            )
                        else:
                            offset_x, offset_y = miter_x * length, miter_y * length
                sections.append(
                    (
                        (point[0] + offset_x, point[1] + offset_y),
                        (point[0] - offset_x, point[1] - offset_y),
                    )
                )

            if stroke.brush.shape == "square":
                first_direction = directions[0]
                last_direction = directions[-1]
                start_section = sections[0]
                sections[0] = (
                    (
                        start_section[0][0] - first_direction[0] * radius,
                        start_section[0][1] - first_direction[1] * radius,
                    ),
                    (
                        start_section[1][0] - first_direction[0] * radius,
                        start_section[1][1] - first_direction[1] * radius,
                    ),
                )
                end_section = sections[-1]
                sections[-1] = (
                    (
                        end_section[0][0] + last_direction[0] * radius,
                        end_section[0][1] + last_direction[1] * radius,
                    ),
                    (
                        end_section[1][0] + last_direction[0] * radius,
                        end_section[1][1] + last_direction[1] * radius,
                    ),
                )

            for start_section, end_section in zip(sections, sections[1:]):
                corners: tuple[Point, Point, Point, Point] = (
                    start_section[0],
                    start_section[1],
                    end_section[1],
                    end_section[0],
                )
                for index in (0, 1, 2, 0, 2, 3):
                    x, y = corners[index]
                    self._add_vertex(vertices, x, y, stroke.brush.color)

            if stroke.brush.shape != "square":
                self._add_round_endpoint(
                    vertices, points[0], directions[0], radius, stroke.brush.color, True
                )
                self._add_round_endpoint(
                    vertices, points[-1], directions[-1], radius, stroke.brush.color, False
                )
        return vertices

    def _add_stroke_cap(
        self, vertices: MutableSequence[float], point: Point, radius: float, brush: Brush
    ) -> None:
        x, y = point
        if brush.shape == "square":
            self._add_rect(
                vertices, x - radius, y - radius, x + radius, y + radius, brush.color
            )
        else:
            self._add_circle(vertices, x, y, radius, brush.color)

    def _add_round_endpoint(
        self,
        vertices: MutableSequence[float],
        point: Point,
        direction: Point,
        radius: float,
        color: Color,
        at_start: bool,
    ) -> None:
        tangent_x, tangent_y = direction
        outward_x, outward_y = (
            (-tangent_x, -tangent_y) if at_start else (tangent_x, tangent_y)
        )
        side_x, side_y = -outward_y, outward_x
        segments = 12
        for index in range(segments):
            angle1 = -math.pi / 2 + math.pi * index / segments
            angle2 = -math.pi / 2 + math.pi * (index + 1) / segments
            self._add_vertex(vertices, *point, color)
            for angle in (angle1, angle2):
                self._add_vertex(
                    vertices,
                    point[0] + radius * (outward_x * math.cos(angle) + side_x * math.sin(angle)),
                    point[1] + radius * (outward_y * math.cos(angle) + side_y * math.sin(angle)),
                    color,
                )

    def _circle_outline_vertices(
        self, center: Point, radius: float, inner_radius: float, color: Color
    ) -> array[float]:
        vertices: array[float] = array("f")
        segments = 32
        for index in range(segments):
            angle1 = math.tau * index / segments
            angle2 = math.tau * (index + 1) / segments
            points = (
                (
                    center[0] + math.cos(angle1) * radius,
                    center[1] + math.sin(angle1) * radius,
                ),
                (
                    center[0] + math.cos(angle1) * inner_radius,
                    center[1] + math.sin(angle1) * inner_radius,
                ),
                (
                    center[0] + math.cos(angle2) * inner_radius,
                    center[1] + math.sin(angle2) * inner_radius,
                ),
                (
                    center[0] + math.cos(angle2) * radius,
                    center[1] + math.sin(angle2) * radius,
                ),
            )
            for corner in (0, 1, 2, 0, 2, 3):
                x, y = points[corner]
                self._add_vertex(vertices, x, y, color)
        return vertices

    def _add_circle(
        self,
        vertices: MutableSequence[float],
        x: float,
        y: float,
        radius: float,
        color: Color,
    ) -> None:
        segments = 12
        for index in range(segments):
            angle1 = math.tau * index / segments
            angle2 = math.tau * (index + 1) / segments
            self._add_vertex(vertices, x, y, color)
            self._add_vertex(
                vertices,
                x + math.cos(angle1) * radius,
                y + math.sin(angle1) * radius,
                color,
            )
            self._add_vertex(
                vertices,
                x + math.cos(angle2) * radius,
                y + math.sin(angle2) * radius,
                color,
            )

    def _draw_ui_vertices(self, vertices):
        self._upload(self.ui_vbo, vertices)
        self._set_camera(0, 0, 1)
        self._draw_buffer(self.ui_vbo, len(vertices) // _FLOATS_PER_VERTEX)

    def _draw_dynamic(self, vertices, origin_x, origin_y, scale):
        if not vertices:
            return
        self._upload(self.dynamic_vbo, vertices)
        self._set_camera(origin_x, origin_y, scale)
        self._draw_buffer(self.dynamic_vbo, len(vertices) // _FLOATS_PER_VERTEX)

    @staticmethod
    def _upload(buffer, vertices):
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, buffer)
        if not vertices:
            GL.glBufferData(GL.GL_ARRAY_BUFFER, 0, None, GL.GL_DYNAMIC_DRAW)
            return
        if isinstance(vertices, array):
            data = vertices.tobytes()
            byte_count = len(vertices) * vertices.itemsize
        else:
            data = (c_float * len(vertices))(*vertices)
            byte_count = len(vertices) * sizeof(c_float)
        GL.glBufferData(
            GL.GL_ARRAY_BUFFER,
            byte_count,
            data,
            GL.GL_DYNAMIC_DRAW,
        )

    def _draw_buffer(self, buffer, vertex_count):
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, buffer)
        for location, size, offset in ((0, 2, 0), (1, 4, 2 * 4), (2, 2, 6 * 4)):
            GL.glVertexAttribPointer(
                location,
                size,
                GL.GL_FLOAT,
                GL.GL_FALSE,
                _BYTES_PER_VERTEX,
                c_void_p(offset),
            )
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, vertex_count)

    def _set_camera(self, origin_x, origin_y, scale):
        GL.glUniform2f(
            GL.glGetUniformLocation(self.program, "u_origin"), origin_x, origin_y
        )
        GL.glUniform1f(GL.glGetUniformLocation(self.program, "u_scale"), scale)

    def _set_scissor(self, rect):
        scale_x = self.drawable_width / self.window_width
        scale_y = self.drawable_height / self.window_height
        GL.glEnable(GL.GL_SCISSOR_TEST)
        GL.glScissor(
            round(rect.x * scale_x),
            self.drawable_height - round((rect.y + rect.h) * scale_y),
            round(rect.w * scale_x),
            round(rect.h * scale_y),
        )

    def _draw_navigator(self, board, width, height):
        padding = 12
        nav_width = min(self.navigator_width, max(1, width - padding * 2))
        nav_height = min(self.navigator_height, max(1, height - self.toolbar_height - padding * 2))
        x, y = width - nav_width - padding, height - nav_height - padding
        outer = sdl2.SDL_Rect(x, y, nav_width, nav_height)
        self.navigator_rect = outer
        ratio = min((nav_width - 12) / board.width, (nav_height - 12) / board.height)
        map_rect = sdl2.SDL_Rect(
            x + (nav_width - round(board.width * ratio)) // 2,
            y + (nav_height - round(board.height * ratio)) // 2,
            max(1, round(board.width * ratio)),
            max(1, round(board.height * ratio)),
        )
        self.navigator_map_rect = map_rect

        ui_vertices = []
        self._add_rect(ui_vertices, x, y, x + nav_width, y + nav_height, (255, 255, 255, 245))
        border = self.config.ui["border"]
        self._add_rect(ui_vertices, x, y, x + nav_width, y + 1, border)
        self._add_rect(ui_vertices, x, y + nav_height - 1, x + nav_width, y + nav_height, border)
        self._add_rect(ui_vertices, x, y, x + 1, y + nav_height, border)
        self._add_rect(ui_vertices, x + nav_width - 1, y, x + nav_width, y + nav_height, border)
        self._add_rect(
            ui_vertices, map_rect.x, map_rect.y, map_rect.x + map_rect.w,
            map_rect.y + map_rect.h, board.background,
        )
        self._draw_ui_vertices(ui_vertices)

        map_clip = sdl2.SDL_Rect(
            max(outer.x, map_rect.x),
            max(outer.y, map_rect.y),
            max(0, min(outer.x + outer.w, map_rect.x + map_rect.w) - max(outer.x, map_rect.x)),
            max(0, min(outer.y + outer.h, map_rect.y + map_rect.h) - max(outer.y, map_rect.y)),
        )
        self._set_scissor(map_clip)
        self._set_camera(map_rect.x, map_rect.y, ratio)
        if self._board_vertex_count:
            self._draw_buffer(self.board_vbo, self._board_vertex_count)
        GL.glDisable(GL.GL_SCISSOR_TEST)

        view_x = map_rect.x + round((-self.offset_x / self.scale) * ratio)
        view_y = map_rect.y + round((-self.offset_y / self.scale) * ratio)
        view_width = max(1, round(self.canvas_rect.w / self.scale * ratio))
        view_height = max(1, round(self.canvas_rect.h / self.scale * ratio))
        left, top = max(view_x, map_rect.x), max(view_y, map_rect.y)
        right = min(view_x + view_width, map_rect.x + map_rect.w)
        bottom = min(view_y + view_height, map_rect.y + map_rect.h)
        if left < right and top < bottom:
            outline = []
            accent = self.config.ui["accent"]
            self._add_rect(outline, left, top, right, min(top + 2, bottom), accent)
            self._add_rect(outline, left, max(top, bottom - 2), right, bottom, accent)
            self._add_rect(outline, left, top, min(left + 2, right), bottom, accent)
            self._add_rect(outline, max(left, right - 2), top, right, bottom, accent)
            self._draw_ui_vertices(outline)

    def navigator_to_board(self, x: int, y: int, board: Board):
        rect = self.navigator_map_rect
        if rect.w <= 0 or rect.h <= 0:
            return None
        if not (rect.x <= x < rect.x + rect.w and rect.y <= y < rect.y + rect.h):
            return None
        return (
            (x - rect.x) * board.width / rect.w,
            (y - rect.y) * board.height / rect.h,
        )

    def navigator_contains(self, x: int, y: int) -> bool:
        rect = self.navigator_rect
        return rect.x <= x < rect.x + rect.w and rect.y <= y < rect.y + rect.h

    def _draw_text(self, text, x, y):
        if not self._font:
            return
        key = (text, tuple(self.config.ui["text"]))
        texture_info = self._textures.get(key)
        if texture_info is None:
            color = sdl2.SDL_Color(*key[1])
            surface = self._ttf.TTF_RenderUTF8_Blended(
                self._font, text.encode("utf-8"), color
            )
            if not surface:
                raise RuntimeError(
                    "Unable to render toolbar text: "
                    + self._ttf.TTF_GetError().decode("utf-8", errors="replace")
                )
            converted = sdl2.SDL_ConvertSurfaceFormat(
                surface, sdl2.SDL_PIXELFORMAT_RGBA32, 0
            )
            sdl2.SDL_FreeSurface(surface)
            if not converted:
                raise RuntimeError(
                    "Unable to convert toolbar text: "
                    + sdl2.SDL_GetError().decode("utf-8", errors="replace")
                )
            width, height = converted.contents.w, converted.contents.h
            pixels = string_at(
                converted.contents.pixels,
                converted.contents.pitch * height,
            )
            texture = GL.glGenTextures(1)
            GL.glBindTexture(GL.GL_TEXTURE_2D, texture)
            GL.glPixelStorei(GL.GL_UNPACK_ALIGNMENT, 1)
            GL.glTexImage2D(
                GL.GL_TEXTURE_2D,
                0,
                GL.GL_RGBA8,
                width,
                height,
                0,
                GL.GL_RGBA,
                GL.GL_UNSIGNED_BYTE,
                pixels,
            )
            GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR)
            GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER, GL.GL_LINEAR)
            sdl2.SDL_FreeSurface(converted)
            texture_info = (texture, width, height)
            self._textures[key] = texture_info

        texture, width, height = texture_info
        vertices = []
        color = (255, 255, 255, 255)
        self._add_vertex(vertices, x, y, color, 0, 0)
        self._add_vertex(vertices, x + width, y, color, 1, 0)
        self._add_vertex(vertices, x + width, y + height, color, 1, 1)
        self._add_vertex(vertices, x, y, color, 0, 0)
        self._add_vertex(vertices, x + width, y + height, color, 1, 1)
        self._add_vertex(vertices, x, y + height, color, 0, 1)
        self._upload(self.ui_vbo, vertices)
        GL.glUniform1i(
            GL.glGetUniformLocation(self.program, "u_textured"), GL.GL_TRUE
        )
        GL.glActiveTexture(GL.GL_TEXTURE0)
        GL.glBindTexture(GL.GL_TEXTURE_2D, texture)
        self._set_camera(0, 0, 1)
        self._draw_buffer(self.ui_vbo, 6)
        GL.glUniform1i(
            GL.glGetUniformLocation(self.program, "u_textured"), GL.GL_FALSE
        )

    def close(self):
        for texture, _, _ in self._textures.values():
            GL.glDeleteTextures([texture])
        GL.glDeleteBuffers(3, [self.board_vbo, self.dynamic_vbo, self.ui_vbo])
        GL.glDeleteVertexArrays(1, [self.vao])
        GL.glDeleteProgram(self.program)
        if self._font:
            self._ttf.TTF_CloseFont(self._font)
        if self._ttf:
            self._ttf.TTF_Quit()
