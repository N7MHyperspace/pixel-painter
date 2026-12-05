"""Board and stroke value objects."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field


Color = tuple[int, int, int, int]
Point = tuple[float, float]


@dataclass(frozen=True)
class Brush:
    color: Color
    size: int
    shape: str = "round"


@dataclass
class Stroke:
    """A brush gesture containing an ordered, connected sequence of points."""

    brush: Brush
    points: list[Point] = field(default_factory=list)

    @property
    def pieces(self) -> Iterator[tuple[Point, Point]]:
        """Yield adjacent point pairs that make up this continuous stroke."""
        return iter(zip(self.points, self.points[1:]))


@dataclass(frozen=True)
class BoardMutation:
    """The inverse data for one contiguous replacement in the board's stroke list."""

    kind: str
    index: int
    before: tuple[Stroke, ...]
    after_count: int


@dataclass
class Board:
    width: int
    height: int
    background: Color
    strokes: list[Stroke] = field(default_factory=list)
    revision: int = 0
    mutation_sink: Callable[[BoardMutation], None] | None = field(
        default=None, repr=False, compare=False
    )

    def add_point(self, stroke: Stroke, point: Point) -> None:
        """Append a unique point when it falls within the board bounds."""
        x, y = point
        if not (0 <= x < self.width and 0 <= y < self.height):
            return
        if not stroke.points or stroke.points[-1] != point:
            stroke.points.append(point)

    def add_stroke(self, stroke: Stroke) -> None:
        if stroke.points:
            index = len(self.strokes)
            self.strokes.append(stroke)
            self.revision += 1
            self._emit_mutation(BoardMutation("stroke_added", index, (), 1))

    def remove_last_stroke(self) -> Stroke | None:
        """Remove and return the most recently added stroke, if any."""
        if not self.strokes:
            return None
        index = len(self.strokes) - 1
        stroke = self.strokes[-1]
        before = (_copy_stroke(stroke),)
        removed = self.strokes.pop()
        self.revision += 1
        self._emit_mutation(BoardMutation("stroke_removed", index, before, 0))
        return removed

    def apply_inverse(self, mutation: BoardMutation) -> None:
        """Restore the stroke-list segment replaced by a recorded mutation."""
        end = mutation.index + mutation.after_count
        if mutation.index < 0 or end > len(self.strokes):
            raise ValueError("Board mutation no longer matches the current stroke list.")
        self.strokes[mutation.index:end] = [
            _copy_stroke(stroke) for stroke in mutation.before
        ]
        self.revision += 1

    def _emit_mutation(self, mutation: BoardMutation) -> None:
        if self.mutation_sink is not None:
            self.mutation_sink(mutation)

    def erase_at(
        self,
        point: Point,
        radius: float,
        working_stroke: Stroke | None = None,
    ) -> Stroke | None:
        """Erase one disk from the selected stroke, or select the topmost hit."""
        if radius <= 0 or not math.isfinite(radius):
            raise ValueError("Stroke deleter radius must be positive and finite.")

        target_index = next(
            (
                index
                for index in range(len(self.strokes) - 1, -1, -1)
                if self.strokes[index] is working_stroke
            ),
            None,
        )
        if target_index is None:
            target_index = next(
                (
                    index
                    for index in range(len(self.strokes) - 1, -1, -1)
                    if _stroke_intersects_disk(self.strokes[index], point, radius)
                ),
                None,
            )
        if target_index is None:
            return None

        target = self.strokes[target_index]
        if target is working_stroke and not _stroke_intersects_disk(
            target, point, radius
        ):
            return target

        fragments = _stroke_fragments_after_disk(target, point, radius)
        if fragments == [target.points]:
            return target
        before = (_copy_stroke(target),)
        if len(fragments) == 1:
            target.points = fragments[0]
            self.revision += 1
            self._emit_mutation(
                BoardMutation("stroke_erased", target_index, before, 1)
            )
            return target

        self.strokes[target_index : target_index + 1] = [
            Stroke(target.brush, points) for points in fragments
        ]
        self.revision += 1
        self._emit_mutation(
            BoardMutation("stroke_erased", target_index, before, len(fragments))
        )
        return None

    def erase_sweep(
        self,
        start: Point,
        end: Point,
        radius: float,
        working_stroke: Stroke | None = None,
    ) -> Stroke | None:
        """Apply overlapping eraser disks along a pointer movement."""
        if radius <= 0 or not math.isfinite(radius):
            raise ValueError("Stroke deleter radius must be positive and finite.")

        distance = math.hypot(end[0] - start[0], end[1] - start[1])
        step_size = max(0.5, radius / 2)
        steps = max(1, math.ceil(distance / step_size))
        for index in range(1, steps + 1):
            fraction = index / steps
            point = (
                start[0] + (end[0] - start[0]) * fraction,
                start[1] + (end[1] - start[1]) * fraction,
            )
            working_stroke = self.erase_at(point, radius, working_stroke)
        return working_stroke


def _stroke_intersects_disk(stroke: Stroke, point: Point, radius: float) -> bool:
    brush_radius = stroke.brush.size / 2
    if stroke.brush.shape == "square":
        brush_radius *= math.sqrt(2)
    combined_radius = radius + brush_radius
    combined_radius_squared = combined_radius * combined_radius
    points = stroke.points
    point_x, point_y = point
    if len(points) == 1:
        return _distance_squared(points[0], point) <= combined_radius_squared

    left, top = point_x - combined_radius, point_y - combined_radius
    right, bottom = point_x + combined_radius, point_y + combined_radius
    for index in range(len(points) - 1):
        start, end = points[index], points[index + 1]
        if (
            max(start[0], end[0]) < left
            or min(start[0], end[0]) > right
            or max(start[1], end[1]) < top
            or min(start[1], end[1]) > bottom
        ):
            continue
        if _distance_to_segment_squared(point, start, end) <= combined_radius_squared:
            return True
    return False


def _stroke_fragments_after_disk(
    stroke: Stroke, center: Point, radius: float
) -> list[list[Point]]:
    brush_radius = stroke.brush.size / 2
    if stroke.brush.shape == "square":
        brush_radius *= math.sqrt(2)
    combined_radius = radius + brush_radius
    radius_squared = combined_radius * combined_radius
    if len(stroke.points) == 1:
        if _distance_squared(stroke.points[0], center) <= radius_squared:
            return []
        return [stroke.points.copy()]

    fragments: list[list[Point]] = []
    current: list[Point] | None = None
    points = stroke.points
    for index in range(len(points) - 1):
        start, end = points[index], points[index + 1]
        intervals = _outside_disk_intervals(start, end, center, combined_radius)
        if not intervals:
            if current:
                fragments.append(current)
                current = None
            continue
        for first, last in intervals:
            clipped_start = _interpolate(start, end, first)
            clipped_end = _interpolate(start, end, last)
            if current is None or _distance_squared(current[-1], clipped_start) > 1e-12:
                if current:
                    fragments.append(current)
                current = [clipped_start]
            if _distance_squared(current[-1], clipped_end) > 1e-12:
                current.append(clipped_end)
            if last < 1.0 - 1e-12:
                fragments.append(current)
                current = None
    if current:
        fragments.append(current)
    return fragments


def _outside_disk_intervals(
    start: Point, end: Point, center: Point, radius: float
) -> list[tuple[float, float]]:
    left, top = center[0] - radius, center[1] - radius
    right, bottom = center[0] + radius, center[1] + radius
    if (
        max(start[0], end[0]) < left
        or min(start[0], end[0]) > right
        or max(start[1], end[1]) < top
        or min(start[1], end[1]) > bottom
    ):
        return [(0.0, 1.0)]

    dx, dy = end[0] - start[0], end[1] - start[1]
    offset_x, offset_y = start[0] - center[0], start[1] - center[1]
    quadratic = dx * dx + dy * dy
    if quadratic == 0:
        return (
            [(0.0, 1.0)]
            if offset_x * offset_x + offset_y * offset_y > radius * radius
            else []
        )
    linear = 2 * (offset_x * dx + offset_y * dy)
    constant = offset_x * offset_x + offset_y * offset_y - radius * radius
    discriminant = linear * linear - 4 * quadratic * constant
    if discriminant <= 0:
        return [(0.0, 1.0)]
    root = math.sqrt(discriminant)
    entry = (-linear - root) / (2 * quadratic)
    exit = (-linear + root) / (2 * quadratic)
    if exit <= 0 or entry >= 1:
        return [(0.0, 1.0)]
    entry = max(0.0, entry)
    exit = min(1.0, exit)
    intervals = []
    if entry > 0:
        intervals.append((0.0, entry))
    if exit < 1:
        intervals.append((exit, 1.0))
    return intervals


def _distance_squared(first: Point, second: Point) -> float:
    dx, dy = first[0] - second[0], first[1] - second[1]
    return dx * dx + dy * dy


def _distance_to_segment_squared(point: Point, start: Point, end: Point) -> float:
    dx, dy = end[0] - start[0], end[1] - start[1]
    length_squared = dx * dx + dy * dy
    if length_squared == 0:
        return _distance_squared(point, start)
    fraction = (
        (point[0] - start[0]) * dx + (point[1] - start[1]) * dy
    ) / length_squared
    fraction = min(1.0, max(0.0, fraction))
    closest_x = start[0] + dx * fraction
    closest_y = start[1] + dy * fraction
    offset_x, offset_y = point[0] - closest_x, point[1] - closest_y
    return offset_x * offset_x + offset_y * offset_y


def _interpolate(start: Point, end: Point, fraction: float) -> Point:
    return (
        start[0] + (end[0] - start[0]) * fraction,
        start[1] + (end[1] - start[1]) * fraction,
    )


def _copy_stroke(stroke: Stroke) -> Stroke:
    return Stroke(stroke.brush, stroke.points.copy())
