"""Measure the representative WhiteBoard workflow on the active GPU and disk."""

from __future__ import annotations

import argparse
import json
import math
import platform
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from time import perf_counter_ns

import sdl2
from OpenGL import GL

from whiteboard.config import AppConfig
from whiteboard.domain.board import Board, Brush, Point, Stroke
from whiteboard.persistence.document import Document
from whiteboard.ui.renderer import SDLRenderer


ROOT = Path(__file__).resolve().parents[2]


def _measure(operation):
    wall_start = perf_counter_ns()
    result = operation()
    return result, {
        "wall_ms": (perf_counter_ns() - wall_start) / 1_000_000,
    }


def _percentile(samples: list[float], percentile: float) -> float:
    if not samples:
        raise ValueError("Cannot calculate a percentile from an empty sample.")
    ordered = sorted(samples)
    index = max(0, math.ceil(percentile * len(ordered)) - 1)
    return ordered[index]


def _summarize(samples: list[float]) -> dict[str, float]:
    return {
        "p50_ms": _percentile(samples, 0.50),
        "p95_ms": _percentile(samples, 0.95),
        "p99_ms": _percentile(samples, 0.99),
        "maximum_ms": max(samples),
    }


def _make_board(config, stroke_count: int, points_per_stroke: int) -> Board:
    board = Board(
        int(config.board["width"]),
        int(config.board["height"]),
        tuple(config.board["background"]),
    )
    brush_color = tuple(config.brush["color"])
    brush_size = int(config.brush["size"])
    for stroke_index in range(stroke_count):
        stroke = Stroke(
            Brush(brush_color, brush_size, "round" if stroke_index % 2 == 0 else "square")
        )
        phase = stroke_index * math.tau / max(1, stroke_count)
        for point_index in range(points_per_stroke):
            fraction = point_index / max(1, points_per_stroke - 1)
            x = fraction * (board.width - 1)
            y = board.height / 2 + math.sin(fraction * math.tau * 3 + phase) * board.height * 0.2
            board.add_point(stroke, (x, y))
        board.add_stroke(stroke)
    return board


def _make_eraser_board(
    config, stroke_count: int, points_per_stroke: int
) -> tuple[Board, Point]:
    board = Board(
        int(config.board["width"]),
        int(config.board["height"]),
        tuple(config.board["background"]),
    )
    x_start, x_end = board.width * 0.1, board.width * 0.9
    target_index = stroke_count // 2
    target_y = board.height * (target_index + 1) / (stroke_count + 1)
    for stroke_index in range(stroke_count):
        y = board.height * (stroke_index + 1) / (stroke_count + 1)
        stroke = Stroke(
            Brush(tuple(config.brush["color"]), int(config.brush["size"]), "round")
        )
        for point_index in range(points_per_stroke):
            fraction = point_index / max(1, points_per_stroke - 1)
            x = x_start + (x_end - x_start) * fraction
            board.add_point(stroke, (x, y))
        board.add_stroke(stroke)
    center_x = x_start if points_per_stroke == 1 else (x_start + x_end) / 2
    return board, (center_x, target_y)


def _measure_stroke_deleter(
    config, stroke_count: int, points_per_stroke: int, trials: int
) -> tuple[dict[str, dict[str, float]], dict[str, float | int]]:
    radius = float(config.stroke_deleter["radius"])
    erase_at_samples = []
    erase_sweep_samples = []
    target_index = stroke_count // 2
    target_y = (
        float(config.board["height"]) * (target_index + 1) / (stroke_count + 1)
    )
    sweep_half_length = max(
        0.0,
        min(
            radius * 2,
            target_y,
            float(config.board["height"]) - 1 - target_y,
        ),
    )
    sweep_distance = sweep_half_length * 2
    sweep_steps = max(1, math.ceil(sweep_distance / max(0.5, radius / 2)))

    for _ in range(trials):
        board, center = _make_eraser_board(config, stroke_count, points_per_stroke)
        _, timing = _measure(lambda: board.erase_at(center, radius))
        erase_at_samples.append(timing["wall_ms"])

        board, center = _make_eraser_board(config, stroke_count, points_per_stroke)
        sweep_start = (center[0], center[1] - sweep_half_length)
        sweep_end = (center[0], center[1] + sweep_half_length)
        _, timing = _measure(
            lambda: board.erase_sweep(sweep_start, sweep_end, radius)
        )
        erase_sweep_samples.append(timing["wall_ms"])

    return (
        {
            "erase_at": _summarize(erase_at_samples),
            "erase_sweep": _summarize(erase_sweep_samples),
        },
        {
            "trials": trials,
            "strokes_per_trial": stroke_count,
            "points_per_stroke": points_per_stroke,
            "eraser_radius_board_pixels": radius,
            "sweep_distance_board_pixels": sweep_distance,
            "disks_per_sweep": sweep_steps,
        },
    )


def _create_gl_window(config):
    if sdl2.SDL_Init(sdl2.SDL_INIT_VIDEO) != 0:
        raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
    attributes = (
        (sdl2.SDL_GL_CONTEXT_MAJOR_VERSION, 3),
        (sdl2.SDL_GL_CONTEXT_MINOR_VERSION, 3),
        (sdl2.SDL_GL_CONTEXT_PROFILE_MASK, sdl2.SDL_GL_CONTEXT_PROFILE_CORE),
        (sdl2.SDL_GL_DOUBLEBUFFER, 1),
    )
    for attribute, value in attributes:
        if sdl2.SDL_GL_SetAttribute(attribute, value) != 0:
            raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
    window = sdl2.SDL_CreateWindow(
        b"WhiteBoard performance benchmark",
        sdl2.SDL_WINDOWPOS_CENTERED,
        sdl2.SDL_WINDOWPOS_CENTERED,
        int(config.window["width"]),
        int(config.window["height"]),
        sdl2.SDL_WINDOW_OPENGL | sdl2.SDL_WINDOW_HIDDEN,
    )
    if not window:
        raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
    context = sdl2.SDL_GL_CreateContext(window)
    if not context:
        sdl2.SDL_DestroyWindow(window)
        raise RuntimeError(
            "Unable to create the OpenGL benchmark context: "
            + sdl2.SDL_GetError().decode("utf-8", errors="replace")
        )
    if sdl2.SDL_GL_MakeCurrent(window, context) != 0:
        sdl2.SDL_GL_DeleteContext(context)
        sdl2.SDL_DestroyWindow(window)
        raise RuntimeError(sdl2.SDL_GetError().decode("utf-8", errors="replace"))
    sdl2.SDL_GL_SetSwapInterval(0)
    return window, context


def run_benchmark(config_path: Path) -> dict:
    config, config_timing = _measure(lambda: AppConfig.load(config_path))
    settings = config.performance
    stroke_count = int(settings["benchmark_strokes"])
    points_per_stroke = int(settings["benchmark_points_per_stroke"])
    frame_count = int(settings["benchmark_frames"])
    eraser_trials = int(settings["benchmark_eraser_trials"])
    measurements = {"configuration_load": config_timing}
    eraser_measurements, eraser_workload = _measure_stroke_deleter(
        config,
        stroke_count,
        points_per_stroke,
        eraser_trials,
    )
    measurements["stroke_deleter_erase_at"] = eraser_measurements["erase_at"]
    measurements["stroke_deleter_erase_sweep"] = eraser_measurements["erase_sweep"]
    default_board = Board(
        int(config.board["width"]),
        int(config.board["height"]),
        tuple(config.board["background"]),
    )
    window = None
    context = None
    renderer = None
    document = None
    total_points = stroke_count * points_per_stroke

    with tempfile.TemporaryDirectory(prefix="whiteboard-performance-") as directory:
        document_path = Path(directory) / "benchmark.wb"
        document = Document(document_path)
        board, measurements["document_create_load"] = _measure(
            lambda: document.load_or_create(default_board)
        )
        board, measurements["simulate_drawing"] = _measure(
            lambda: _make_board(config, stroke_count, points_per_stroke)
        )
        _, measurements["sqlite_save"] = _measure(lambda: document.save(board))
        document.close()
        document = None

        def reopen_document():
            nonlocal document
            document = Document(document_path)
            return document.load_or_create(default_board)

        board, measurements["document_reopen_load"] = _measure(reopen_document)
        document.close()
        document = None

        frame_wall_ms = []
        gpu_frame_ms = []
        try:
            (window, context), measurements["opengl_context_creation"] = _measure(
                lambda: _create_gl_window(config)
            )
            renderer, measurements["opengl_renderer_initialization"] = _measure(
                lambda: SDLRenderer(window, config)
            )
            geometry, measurements["stroke_geometry_build"] = _measure(
                lambda: renderer._stroke_vertices(board.strokes)
            )
            vertex_count = len(geometry) // 8
            _, measurements["first_frame"] = _measure(
                lambda: renderer.render(
                    board,
                    document_path.name,
                    int(config.brush["size"]),
                    str(config.brush["shape"]),
                )
            )
            measurements["first_frame_geometry_build_ms"] = renderer.last_geometry_build_ms
            measurements["first_frame_gpu_upload_ms"] = renderer.last_board_upload_ms

            def exercise_view_controls():
                for step in range(100):
                    factor = float(config.view["zoom_step"])
                    renderer.zoom_at(320 + step, 220 + step, factor if step % 2 == 0 else 1 / factor)
                    renderer.center_on(board, (step % 100) / 100 * board.width,
                                       (step % 100) / 100 * board.height)

            _, measurements["view_navigation"] = _measure(exercise_view_controls)
            renderer.enable_gpu_timing()
            _, measurements["gpu_timer_warmup"] = _measure(
                lambda: (
                    renderer.render(
                        board,
                        document_path.name,
                        int(config.brush["size"]),
                        str(config.brush["shape"]),
                    ),
                    renderer.read_gpu_timings_ms(),
                )
            )
            renderer.enable_gpu_timing()
            for _ in range(frame_count):
                _, timing = _measure(
                    lambda: renderer.render(
                        board,
                        document_path.name,
                        int(config.brush["size"]),
                        str(config.brush["shape"]),
                    )
                )
                frame_wall_ms.append(timing["wall_ms"])
            gpu_frame_ms = renderer.read_gpu_timings_ms()
            renderer_name = GL.glGetString(GL.GL_RENDERER)
            version = GL.glGetString(GL.GL_VERSION)
        finally:
            if document:
                document.close()
            if renderer:
                renderer.close()
            if context:
                sdl2.SDL_GL_DeleteContext(context)
            if window:
                sdl2.SDL_DestroyWindow(window)
            sdl2.SDL_Quit()

    frame_summary = _summarize(frame_wall_ms)
    gpu_frame_summary = _summarize(gpu_frame_ms)
    slowest_frame_index = max(
        range(len(frame_wall_ms)), key=frame_wall_ms.__getitem__
    )
    criteria = {
        "configuration_load": {
            "measured_ms": measurements["configuration_load"]["wall_ms"],
            "maximum_ms": float(settings["maximum_configuration_load_ms"]),
            "passed": measurements["configuration_load"]["wall_ms"]
            <= settings["maximum_configuration_load_ms"],
        },
        "document_create": {
            "measured_ms": measurements["document_create_load"]["wall_ms"],
            "maximum_ms": float(settings["maximum_document_create_ms"]),
            "passed": measurements["document_create_load"]["wall_ms"]
            <= settings["maximum_document_create_ms"],
        },
        "opengl_context_creation": {
            "measured_ms": measurements["opengl_context_creation"]["wall_ms"],
            "maximum_ms": float(settings["maximum_opengl_context_creation_ms"]),
            "passed": measurements["opengl_context_creation"]["wall_ms"]
            <= settings["maximum_opengl_context_creation_ms"],
        },
        "frame_p95": {
            "measured_ms": frame_summary["p95_ms"],
            "maximum_ms": float(settings["maximum_frame_p95_ms"]),
            "passed": frame_summary["p95_ms"] <= settings["maximum_frame_p95_ms"],
        },
        "gpu_frame_p95": {
            "measured_ms": gpu_frame_summary["p95_ms"],
            "maximum_ms": float(settings["maximum_gpu_frame_p95_ms"]),
            "passed": gpu_frame_summary["p95_ms"] <= settings["maximum_gpu_frame_p95_ms"],
        },
        "geometry_build": {
            "measured_ms": measurements["stroke_geometry_build"]["wall_ms"],
            "maximum_ms": float(settings["maximum_geometry_ms"]),
            "passed": measurements["stroke_geometry_build"]["wall_ms"] <= settings["maximum_geometry_ms"],
        },
        "renderer_initialization": {
            "measured_ms": measurements["opengl_renderer_initialization"]["wall_ms"],
            "maximum_ms": float(settings["maximum_renderer_initialization_ms"]),
            "passed": measurements["opengl_renderer_initialization"]["wall_ms"]
            <= settings["maximum_renderer_initialization_ms"],
        },
        "input_assembly": {
            "measured_ms": measurements["simulate_drawing"]["wall_ms"],
            "maximum_ms": float(settings["maximum_input_assembly_ms"]),
            "passed": measurements["simulate_drawing"]["wall_ms"]
            <= settings["maximum_input_assembly_ms"],
        },
        "erase_at_p95": {
            "measured_ms": eraser_measurements["erase_at"]["p95_ms"],
            "maximum_ms": float(settings["maximum_erase_at_p95_ms"]),
            "passed": eraser_measurements["erase_at"]["p95_ms"]
            <= settings["maximum_erase_at_p95_ms"],
        },
        "erase_sweep_p95": {
            "measured_ms": eraser_measurements["erase_sweep"]["p95_ms"],
            "maximum_ms": float(settings["maximum_erase_sweep_p95_ms"]),
            "passed": eraser_measurements["erase_sweep"]["p95_ms"]
            <= settings["maximum_erase_sweep_p95_ms"],
        },
        "gpu_upload": {
            "measured_ms": measurements["first_frame_gpu_upload_ms"],
            "maximum_ms": float(settings["maximum_gpu_upload_ms"]),
            "passed": measurements["first_frame_gpu_upload_ms"]
            <= settings["maximum_gpu_upload_ms"],
        },
        "view_navigation": {
            "measured_ms": measurements["view_navigation"]["wall_ms"],
            "maximum_ms": float(settings["maximum_view_navigation_ms"]),
            "passed": measurements["view_navigation"]["wall_ms"]
            <= settings["maximum_view_navigation_ms"],
        },
        "document_save": {
            "measured_ms": measurements["sqlite_save"]["wall_ms"],
            "maximum_ms": float(settings["maximum_document_save_ms"]),
            "passed": measurements["sqlite_save"]["wall_ms"] <= settings["maximum_document_save_ms"],
        },
        "document_load": {
            "measured_ms": measurements["document_reopen_load"]["wall_ms"],
            "maximum_ms": float(settings["maximum_document_load_ms"]),
            "passed": measurements["document_reopen_load"]["wall_ms"] <= settings["maximum_document_load_ms"],
        },
    }
    decode = lambda value: value.decode("utf-8", errors="replace") if value else "unknown"
    return {
        "schema_version": 1,
        "captured_at": datetime.now().astimezone().isoformat(),
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "opengl_renderer": decode(renderer_name),
            "opengl_version": decode(version),
        },
        "workload": {
            "board": [board.width, board.height],
            "workflow": [
                "load configuration and create document",
                "synthesize pointer samples into brush strokes",
                "select, erase, and split strokes with the configured disk tool",
                "save and reopen the SQLite document",
                "tessellate geometry and upload a GPU buffer",
                "pan/zoom and render cached frames",
            ],
            "strokes": stroke_count,
            "points_per_stroke": points_per_stroke,
            "total_points": total_points,
            "vertices": vertex_count,
            "cached_frames": frame_count,
            "fps_target": int(settings["target_fps"]),
            "stroke_deleter": eraser_workload,
        },
        "measurements": {
            **measurements,
            "cached_frame_wall": frame_summary,
            "cached_frame_gpu": gpu_frame_summary,
            "slowest_cached_frame": {
                "index": slowest_frame_index,
                "wall_ms": frame_wall_ms[slowest_frame_index],
                "gpu_ms": gpu_frame_ms[slowest_frame_index],
            },
        },
        "criteria": criteria,
        "overall": "PASS" if all(item["passed"] for item in criteria.values()) else "FAIL",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--output", type=Path, help="Optional path for the JSON measurement report")
    args = parser.parse_args()
    report = run_benchmark(args.config)
    serialized = json.dumps(report, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized + "\n", encoding="utf-8")
    print(serialized)
    return 0 if report["overall"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
