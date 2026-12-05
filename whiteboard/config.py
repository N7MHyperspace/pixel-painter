"""Application configuration and validation."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


WCAG_TEXT_CONTRAST_MINIMUM = 4.5
WCAG_UI_CONTRAST_MINIMUM = 3.0


DEFAULT_UI_CONFIG = {
    "panel": [242, 242, 242, 255],
    "text": [30, 30, 30, 255],
    "button": [230, 230, 230, 255],
    "border": [115, 115, 115, 255],
    "accent": [55, 115, 210, 255],
}


DEFAULT_PERFORMANCE_CONFIG = {
    "benchmark_strokes": 20,
    "benchmark_points_per_stroke": 256,
    "benchmark_frames": 120,
    "benchmark_eraser_trials": 50,
    "target_fps": 60,
    "maximum_configuration_load_ms": 100.0,
    "maximum_document_create_ms": 250.0,
    "maximum_opengl_context_creation_ms": 1000.0,
    "maximum_renderer_initialization_ms": 500.0,
    "maximum_input_assembly_ms": 100.0,
    "maximum_frame_p95_ms": 16.7,
    "maximum_gpu_frame_p95_ms": 12.0,
    "maximum_geometry_ms": 250.0,
    "maximum_gpu_upload_ms": 100.0,
    "maximum_view_navigation_ms": 5.0,
    "maximum_document_save_ms": 500.0,
    "maximum_document_load_ms": 500.0,
    "maximum_erase_at_p95_ms": 10.0,
    "maximum_erase_sweep_p95_ms": 25.0,
}

DEFAULT_STROKE_DELETER_CONFIG = {
    "radius": 16.0,
}

DEFAULT_UNIVERSE_CONFIG = {
    "initial_file": "universe.db",
}


@dataclass(frozen=True)
class AppConfig:
    window: dict[str, Any]
    board: dict[str, Any]
    view: dict[str, Any]
    brush: dict[str, Any]
    ui: dict[str, Any]
    universe: dict[str, Any] = field(
        default_factory=lambda: dict(DEFAULT_UNIVERSE_CONFIG)
    )
    performance: dict[str, Any] = field(
        default_factory=lambda: dict(DEFAULT_PERFORMANCE_CONFIG)
    )
    stroke_deleter: dict[str, Any] = field(
        default_factory=lambda: dict(DEFAULT_STROKE_DELETER_CONFIG)
    )

    @classmethod
    def load(cls, path: Path) -> "AppConfig":
        try:
            with path.open("r", encoding="utf-8") as config_file:
                data = json.load(config_file)
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"Unable to load configuration '{path}': {error}") from error

        required = ("window", "board", "view", "brush", "ui")
        if not isinstance(data, dict) or any(
            not isinstance(data.get(section), dict) for section in required
        ):
            raise ValueError(
                f"Configuration '{path}' must contain window, board, view, brush, and ui objects."
            )

        validated_data = {
            **data,
            "ui": {**DEFAULT_UI_CONFIG, **data["ui"]},
        }
        cls._validate(validated_data)
        sections = {section: validated_data[section] for section in required}
        sections["stroke_deleter"] = {
            **DEFAULT_STROKE_DELETER_CONFIG,
            **data.get("stroke_deleter", {}),
        }
        sections["performance"] = data.get(
            "performance", dict(DEFAULT_PERFORMANCE_CONFIG)
        )
        universe = data.get("universe", DEFAULT_UNIVERSE_CONFIG)
        initial_universe = (
            universe.get("initial_file", DEFAULT_UNIVERSE_CONFIG["initial_file"])
            if isinstance(universe, dict)
            else None
        )
        if not isinstance(initial_universe, str) or not initial_universe.strip():
            raise ValueError("Configuration section 'universe' must define a text initial_file.")
        sections["universe"] = {
            **DEFAULT_UNIVERSE_CONFIG,
            **universe,
        }
        return cls(**sections)

    @staticmethod
    def _validate(data: dict[str, Any]) -> None:
        for section, keys in {
            "window": ("width", "height", "minimum_width", "minimum_height"),
            "board": ("width", "height"),
            "brush": ("size", "minimum_size", "maximum_size"),
            "view": ("minimum_zoom", "maximum_zoom", "initial_zoom", "zoom_step"),
        }.items():
            if any(not isinstance(data[section].get(key), (int, float)) for key in keys):
                raise ValueError(f"Configuration section '{section}' has missing numeric values.")

        if data["board"]["width"] <= 0 or data["board"]["height"] <= 0:
            raise ValueError("Board dimensions must be positive.")
        if data["brush"]["minimum_size"] < 1:
            raise ValueError("brush.minimum_size must be at least 1.")
        if data["brush"]["minimum_size"] > data["brush"]["size"] or (
            data["brush"]["size"] > data["brush"]["maximum_size"]
        ):
            raise ValueError("Brush size must be within its configured limits.")
        if data["brush"].get("shape") not in ("round", "square"):
            raise ValueError("brush.shape must be 'round' or 'square'.")
        if not (
            0 < data["view"]["minimum_zoom"]
            <= data["view"]["initial_zoom"]
            <= data["view"]["maximum_zoom"]
        ):
            raise ValueError("View zoom limits and initial_zoom are inconsistent.")
        if data["view"]["zoom_step"] <= 1:
            raise ValueError("view.zoom_step must be greater than 1.")
        stroke_deleter = data.get("stroke_deleter", DEFAULT_STROKE_DELETER_CONFIG)
        if not isinstance(stroke_deleter, dict):
            raise ValueError("Configuration section 'stroke_deleter' must be an object.")
        radius = stroke_deleter.get(
            "radius", DEFAULT_STROKE_DELETER_CONFIG["radius"]
        )
        if (
            not isinstance(radius, (int, float))
            or not math.isfinite(radius)
            or radius <= 0
        ):
            raise ValueError("stroke_deleter.radius must be a positive finite number.")
        performance = data.get("performance", DEFAULT_PERFORMANCE_CONFIG)
        if not isinstance(performance, dict):
            raise ValueError("Configuration section 'performance' must be an object.")
        for key in DEFAULT_PERFORMANCE_CONFIG:
            if not isinstance(performance.get(key), (int, float)):
                raise ValueError(f"performance.{key} must be a numeric value.")
        for key in (
            "benchmark_strokes",
            "benchmark_points_per_stroke",
            "benchmark_frames",
            "benchmark_eraser_trials",
            "target_fps",
        ):
            if type(performance[key]) is not int or performance[key] < 1:
                raise ValueError(f"performance.{key} must be at least 1.")
        for key in (
            "maximum_frame_p95_ms",
            "maximum_gpu_frame_p95_ms",
            "maximum_configuration_load_ms",
            "maximum_document_create_ms",
            "maximum_opengl_context_creation_ms",
            "maximum_renderer_initialization_ms",
            "maximum_input_assembly_ms",
            "maximum_geometry_ms",
            "maximum_gpu_upload_ms",
            "maximum_view_navigation_ms",
            "maximum_document_save_ms",
            "maximum_document_load_ms",
            "maximum_erase_at_p95_ms",
            "maximum_erase_sweep_p95_ms",
        ):
            if performance[key] <= 0:
                raise ValueError(f"performance.{key} must be positive.")

        for section, names in {
            "board": ("background",),
            "brush": ("color",),
            "ui": tuple(DEFAULT_UI_CONFIG),
        }.items():
            for name in names:
                color = data[section].get(name)
                if (
                    not isinstance(color, list)
                    or len(color) != 4
                    or any(not isinstance(channel, int) or not 0 <= channel <= 255 for channel in color)
                ):
                    raise ValueError(f"{section}.{name} must be an RGBA array of four byte values.")
        ui = data["ui"]
        for foreground, background, minimum, label in (
            (
                ui["text"],
                ui["panel"],
                WCAG_TEXT_CONTRAST_MINIMUM,
                "ui.text on ui.panel",
            ),
            (
                ui["text"],
                ui["button"],
                WCAG_TEXT_CONTRAST_MINIMUM,
                "ui.text on ui.button",
            ),
            (
                ui["border"],
                ui["panel"],
                WCAG_UI_CONTRAST_MINIMUM,
                "ui.border against ui.panel",
            ),
            (
                ui["border"],
                ui["button"],
                WCAG_UI_CONTRAST_MINIMUM,
                "ui.border against ui.button",
            ),
            (
                (*ui["accent"][:3], 220),
                (250, 250, 250, 255),
                WCAG_UI_CONTRAST_MINIMUM,
                "translucent ui.accent marker against the canvas workspace",
            ),
            (
                (*ui["accent"][:3], 230),
                (255, 255, 255, 255),
                WCAG_UI_CONTRAST_MINIMUM,
                "translucent ui.accent outline against white canvas surfaces",
            ),
        ):
            actual = contrast_ratio(foreground, background)
            if actual < minimum:
                raise ValueError(
                    f"{label} contrast is {actual:.2f}:1; "
                    f"WCAG 2.2 AA requires at least {minimum:.1f}:1."
                )
        presets = data["brush"].get("pen_presets")
        if not isinstance(presets, list) or not presets:
            raise ValueError("brush.pen_presets must be a non-empty array of RGBA colors.")
        for color in presets:
            if (
                not isinstance(color, list)
                or len(color) != 4
                or any(not isinstance(channel, int) or not 0 <= channel <= 255 for channel in color)
            ):
                raise ValueError("Each brush.pen_presets entry must contain four byte values.")


def contrast_ratio(
    foreground: tuple[int, ...] | list[int],
    background: tuple[int, ...] | list[int],
) -> float:
    """Calculate WCAG contrast after alpha-compositing over the supplied background."""
    opaque_background = _composite(foreground=background, background=(255, 255, 255))
    opaque_foreground = _composite(
        foreground=foreground, background=opaque_background
    )
    foreground_luminance = _relative_luminance(opaque_foreground)
    background_luminance = _relative_luminance(opaque_background)
    lighter = max(foreground_luminance, background_luminance)
    darker = min(foreground_luminance, background_luminance)
    return (lighter + 0.05) / (darker + 0.05)


def _composite(
    foreground: tuple[int, ...] | list[int],
    background: tuple[float, float, float],
) -> tuple[float, float, float]:
    alpha = foreground[3] / 255 if len(foreground) > 3 else 1.0
    return tuple(
        foreground[index] * alpha + background[index] * (1 - alpha)
        for index in range(3)
    )


def _relative_luminance(color: tuple[float, float, float]) -> float:
    channels = []
    for channel in color:
        normalized = channel / 255
        channels.append(
            normalized / 12.92
            if normalized <= 0.04045
            else ((normalized + 0.055) / 1.055) ** 2.4
        )
    return (
        0.2126 * channels[0]
        + 0.7152 * channels[1]
        + 0.0722 * channels[2]
    )
