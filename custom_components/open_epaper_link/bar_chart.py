"""Expand bar and line charts into ordinary drawcustom primitives."""

from __future__ import annotations

import contextlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from typing import Any

from odl_renderer import FontManager, should_show_element

type Element = dict[str, Any]
CHART_TYPES = ("chart", "bar_chart", "barchart")


@dataclass(frozen=True)
class Point:
    """One sample with an optional numeric X coordinate and display label."""

    label: str
    value: float | None
    start: datetime | None = None
    end: datetime | None = None
    x: float | None = None


def _number(value: object, key: str) -> float:
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        try:
            number = float(value)
        except ValueError, OverflowError:
            pass
        else:
            if math.isfinite(number) and abs(number) <= 1e12:
                return number
    raise ValueError(f"{key} must be a finite number between -1e12 and 1e12")


def _int(value: object, key: str, low: int, high: int) -> int:
    number = _number(value, key)
    if not number.is_integer() or not low <= number <= high:
        raise ValueError(f"{key} must be an integer from {low} to {high}")
    return int(number)


def _instant(value: object) -> datetime:
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("start and end must be ISO dates with time zone offsets")
    return value


def _clock(minutes: int) -> str:
    return f"{minutes // 60 % 24:02}:{minutes % 60:02}"


def _points(
    chart: Element, width: int, now: datetime, line: bool
) -> tuple[list[Point], str | None]:
    data = chart.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, RecursionError) as err:
            raise ValueError("data must be a list or JSON array") from err
    if isinstance(data, Mapping):
        xs, ys = data.get("x"), data.get("y")
        if not isinstance(ys, (list, tuple)):
            raise ValueError("data.y must be a list")
        if "x" in data:
            if not isinstance(xs, (list, tuple)) or len(xs) != len(ys):
                raise ValueError("data.x and data.y must be lists of the same length")
            data = list(zip(xs, ys, strict=True))
        else:
            data = ys
    limit = 4096 if line else width
    if not isinstance(data, (list, tuple)) or not 1 <= len(data) <= limit:
        raise ValueError(f"data must contain 1 to {limit} samples")
    n = len(data)
    labels = chart.get("labels")
    if labels is not None and (
        not isinstance(labels, (list, tuple)) or len(labels) != n
    ):
        raise ValueError("labels must match the number of samples")
    interval = _int(chart.get("interval_minutes", 0), "interval_minutes", 0, 1440)
    offset = _int(chart.get("start_hour", 0), "start_hour", 0, 23) * 60
    bounds = "x_min" in chart or "x_max" in chart
    scale = chart.get(
        "x_scale", "linear" if line or bounds or "bar_width" in chart else "category"
    )
    if scale not in ("category", "linear"):
        raise ValueError("x_scale must be category or linear")
    if bounds and (scale == "category" or interval):
        raise ValueError("X bounds require a numeric axis")
    if line and ("gap" in chart or "bar_width" in chart):
        raise ValueError("gap and bar_width are bar options")
    # For implicit X, samples span both line endpoints or N equal bar bins.
    implicit = not isinstance(data[0], (Mapping, list, tuple))
    divisions = max(1, n - 1) if line else n
    low, high = 0.0, float(divisions)
    if implicit and bounds:
        low = _number(chart.get("x_min", 0), "x_min")
        high = _number(chart.get("x_max", low + divisions), "x_max")
        if high <= low:
            raise ValueError("x_max must exceed x_min")
    points = []
    boundary: str | None = None
    for i, item in enumerate(data):
        start = end = None
        boundary = None
        coordinate = None
        if isinstance(item, Mapping) and {"start", "end", "value"} <= item.keys():
            if bounds:
                raise ValueError("timed slots do not use numeric X bounds")
            start, end = _instant(item["start"]), _instant(item["end"])
            if end.timestamp() <= start.timestamp():
                raise ValueError(f"data[{i}] must end after it starts")
            label = start.astimezone(now.tzinfo).strftime("%H:%M")
            boundary = end.astimezone(now.tzinfo).strftime("%H:%M")
            value = item["value"]
        elif isinstance(item, (Mapping, list, tuple)):
            if isinstance(item, Mapping) and {"x", "y"} <= item.keys():
                label, value = item["x"], item["y"]
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                label, value = item
            else:
                raise ValueError(
                    f"data[{i}] must be a number, X/Y pair or timed record"
                )
            if scale == "linear":
                coordinate = _number(label, f"data[{i}].x")
        else:
            value = item
            label = str(i)
            if interval:
                minutes = offset + i * interval
                label = _clock(minutes)
                boundary = _clock(minutes + interval)
            elif bounds:
                label = f"{low + (high - low) * i / divisions:g}"
                if not line:
                    boundary = f"{high:g}"
        if labels is not None:
            label = labels[i]
            boundary = None
        if not isinstance(label, (str, int, float)):
            raise ValueError(f"data[{i}] must have a text or numeric X label")
        points.append(
            Point(
                " ".join(str(label).split())[:64],
                None if value is None else _number(value, f"data[{i}]"),
                start,
                end,
                coordinate,
            )
        )
    if any(pt.x is not None for pt in points) and any(pt.x is None for pt in points):
        raise ValueError("supply X coordinates for every point")
    return points, "24:00" if boundary == "00:00" else boundary


def _highlight(value: object, points: list[Point], now: datetime) -> int | None:
    if value is None:
        return None
    if value != "now":
        return _int(value, "highlight", 0, len(points) - 1)
    # Compare absolute instants, including during a repeated autumn hour.
    selected = None
    for i, point in enumerate(points):
        if not point.start or not point.end:
            raise ValueError("highlight: now requires start, end and value records")
        if point.start.timestamp() <= now.timestamp() < point.end.timestamp():
            if selected is not None:
                raise ValueError("multiple slots match the current time")
            selected = i
    return selected


def _scale(
    chart: Element, values: list[float], count: int, line: bool
) -> tuple[float, float, float]:
    minimum, maximum = min(values), max(values)
    low = _number(chart.get("y_min", minimum if line else min(0.0, minimum)), "y_min")
    high = _number(chart.get("y_max", maximum if line else max(0.0, maximum)), "y_max")
    if high == low and (line or low == 0):
        if "y_max" not in chart:
            high += 1
        if "y_min" not in chart and (line or "y_max" in chart):
            low -= 1
    if high - low < 1e-9:
        raise ValueError("y_max must exceed y_min by at least 1e-9")
    raw = (high - low) / count
    unit = 10 ** math.floor(math.log10(raw))
    step = next(s * unit for s in (1, 2, 5, 10) if s * unit >= raw * (1 - 1e-10))
    if "y_min" not in chart:
        low = math.floor(low / step + 1e-10) * step
    if "y_max" not in chart:
        high = math.ceil(high / step - 1e-10) * step
    return low, high, step


def _positions(
    chart: Element, points: list[Point], left: int, right: int, line: bool
) -> list[tuple[int, int]]:
    """Return each inclusive bar extent or a single pixel X for a line sample."""
    n = len(points)
    span = right - left + 1
    if not line and n > span:
        raise ValueError(f"only {span} bars fit after reserving the Y labels")
    if points[0].x is None:
        if "bar_width" in chart:
            raise ValueError("bar_width requires explicit numeric X coordinates")
        if line:
            evenly_spaced = [
                left + round((right - left) * i / (n - 1))
                if n > 1
                else (left + right) // 2
                for i in range(n)
            ]
            return [(x, x) for x in evenly_spaced]
        gap = _int(chart.get("gap", int(span >= 3 * n)), "gap", 0, span // n - 1)
        return [
            (left + span * i // n, left + span * (i + 1) // n - 1 - gap)
            for i in range(n)
        ]

    xs = [pt.x for pt in points if pt.x is not None]
    step = min((b - a for a, b in pairwise(xs)), default=1.0)
    if step <= 0:
        raise ValueError("numeric X coordinates must be strictly increasing")
    if "gap" in chart:
        raise ValueError("gap applies only to equally spaced bars")
    padding = 0 if line and n > 1 else step / 2
    low = _number(chart["x_min"], "x_min") if "x_min" in chart else xs[0] - padding
    high = _number(chart["x_max"], "x_max") if "x_max" in chart else xs[-1] + padding
    if low > xs[0] or high < xs[-1] or high <= low:
        raise ValueError("X bounds must increase and include every X coordinate")

    def pixel_length(length: float) -> int:
        return round(length / (high - low) * (right - left))

    centers = [left + pixel_length(v - low) for v in xs]
    if line:
        return [(x, x) for x in centers]
    width = _number(chart.get("bar_width", step * 0.8), "bar_width")
    if not 0 < width <= step:
        raise ValueError(
            "bar_width must be positive and no larger than the smallest X spacing"
        )
    distance = min((b - a for a, b in pairwise(centers)), default=span)
    if distance == 0:
        raise ValueError("numeric bars overlap at this resolution")
    size = min(distance, max(1, pixel_length(min(width, high - low))))
    return [
        (max(left, x - size // 2), min(right, x + (size - 1) // 2)) for x in centers
    ]


def _segment(
    x1: int, y1: float, x2: int, y2: float, low: float, high: float
) -> tuple[int, float, int, float] | None:
    """Clip the segment at Y bounds without flattening off-screen portions."""
    if max(y1, y2) < low or min(y1, y2) > high:
        return None
    if y1 == y2:
        return x1, y1, x2, y2
    a, b = max(low, min(y1, high)), max(low, min(y2, high))
    return (
        x1 + round((a - y1) / (y2 - y1) * (x2 - x1)),
        a,
        x1 + round((b - y1) / (y2 - y1) * (x2 - x1)),
        b,
    )


def _chart(chart: Element, width: int, height: int, now: datetime) -> list[Element]:
    x = _int(chart.get("x", 0), "x", 0, width - 1)
    y = _int(chart.get("y", 0), "y", 0, height - 1)
    w = _int(chart.get("width", width - x), "width", 1, width - x)
    h = _int(chart.get("height", height - y), "height", 1, height - y)
    kind = chart.get("kind", "bar")
    if kind not in ("line", "bar"):
        raise ValueError("kind must be bar or line")
    line = kind == "line"
    points, boundary = _points(chart, w, now, line)
    selected = _highlight(chart.get("highlight"), points, now)
    values = [point.value for point in points if point.value is not None]
    if not values:
        raise ValueError("data needs at least one numeric Y value")
    axes, summary = chart.get("axes", True), chart.get("summary", False)
    if not isinstance(axes, bool) or not isinstance(summary, bool):
        raise ValueError("axes and summary must be booleans")
    prefix = chart.get("prefix", "")
    if not isinstance(prefix, str) or len(prefix) > 8 or not prefix.isprintable():
        raise ValueError("prefix must be up to eight printable characters")
    fill = chart.get("fill", "black")
    accent = chart.get("highlight_color", "accent")
    if not isinstance(fill, str) or not isinstance(accent, str):
        raise ValueError("fill and highlight_color must be color names")
    size = min(16, max(10, min(h // 11, w // 26)))
    font = FontManager().get_font("ppb.ttf", size)
    left, right = x, x + w - 1
    top = y + (size + 8 if summary else 0) + (size // 2 if axes else 0)
    bottom = y + h - 1 - (size + 8 if axes else 0)
    if bottom <= top or (axes and bottom - top < size * 2):
        raise ValueError("chart too short for labels, increase height or disable axes")
    low, high, step = _scale(
        chart, values, min(5, max(2, (bottom - top) // (size + 6))), line
    )
    digits = _int(
        chart.get("decimals", max(2 if prefix else 0, -math.floor(math.log10(step)))),
        "decimals",
        0,
        10,
    )
    result: list[Element] = []

    def format_value(v: float) -> str:
        return f"{prefix}{v:z.{digits}f}"

    def text(
        px: int, py: int, label: str, anchor: str, limit: int, color: str = "black"
    ) -> None:
        result.append(
            {
                "type": "text",
                "x": px,
                "y": py,
                "value": label,
                "anchor": anchor,
                "max_width": limit,
                "truncate": True,
                "size": size,
                "color": color,
            }
        )

    def shape(kind: str, x1: int, y1: int, x2: int, y2: int, color: str) -> None:
        result.append(
            {
                "type": kind,
                "x_start": x1,
                "x_end": x2,
                "y_start": y1,
                "y_end": y2,
                "fill": color,
                "outline": color,
                "width": 1,
            }
        )

    def level(v: float) -> int:
        return bottom - round(
            (max(low, min(high, v)) - low) / (high - low) * (bottom - top)
        )

    if summary:
        current = points[selected] if selected is not None else None
        limit = w // (3 if current else 2) - 4
        if limit < size * 4:
            raise ValueError("chart too narrow for summary")
        text(x + 1, y + 1, f"Min {format_value(min(values))}", "lt", limit)
        text(right - 1, y + 1, f"Max {format_value(max(values))}", "rt", limit)
        if current:
            amount = format_value(current.value) if current.value is not None else "-"
            text(x + w // 2, y + 1, f"{current.label}  {amount}", "mt", limit, accent)
        shape("line", x, y + size + 3, right, y + size + 3, "black")

    zero = level(0)
    if axes:
        ticks = [
            i * step
            for i in range(
                math.ceil(low / step - 1e-10), math.floor(high / step + 1e-10) + 1
            )
        ]
        gutter = math.ceil(max(font.getlength(format_value(v)) for v in ticks)) + 6
        left += gutter
        if left > right:
            raise ValueError("chart too narrow for Y labels")
        for tick in ticks:
            py = level(tick)
            text(left - 5, py, format_value(tick), "rm", gutter - 4)
            if tick:
                shape("line", left, py, right, py, "half_black")
        if low <= 0 <= high:
            shape("line", left, zero, right, zero, "black")

    span = right - left + 1
    n = len(points)
    positions = _positions(chart, points, left, right, line)
    if line:
        for i, (a, b) in enumerate(pairwise(points)):
            if a.value is None or b.value is None:
                continue
            segment = _segment(
                positions[i][0], a.value, positions[i + 1][0], b.value, low, high
            )
            if segment is not None:
                x1, v1, x2, v2 = segment
                shape("line", x1, level(v1), x2, level(v2), fill)
    stride = 1
    if axes:
        label_width = min(
            span, max(math.ceil(font.getlength(pt.label)) for pt in points) + 6
        )
        slots = max(1, span // label_width)
        stride = math.ceil(n / slots)
        if boundary and n % 4 == 0 and slots >= 4:
            stride = n // 4
    last_label_end = left - 4
    for i, pt in enumerate(points):
        start, end = positions[i]
        middle = (start + end) // 2
        if pt.value is not None:
            color = accent if i == selected else fill
            bar = level(pt.value)
            if line and low <= pt.value <= high:
                radius = 2 if i == selected else 1
                shape(
                    "rectangle",
                    max(left, middle - radius),
                    max(top, bar - radius),
                    min(right, middle + radius),
                    min(bottom, bar + radius),
                    color,
                )
            elif not line and bar != zero:
                shape("rectangle", start, min(zero, bar), end, max(zero, bar), color)
        if axes and i == selected:
            shape("line", middle, bottom + 2, middle, bottom + 5, accent)
            shape(
                "line",
                max(left, middle - 2),
                bottom + 5,
                min(right, middle + 2),
                bottom + 5,
                accent,
            )
        if axes and (i % stride == 0 or (line and i == n - 1)):
            limit = max(1, span * stride // n - 2)
            half = min(limit, math.ceil(font.getlength(pt.label))) // 2
            anchor = start if boundary and not line else middle
            px = min(right - half, max(left + half, anchor))
            if px - half > last_label_end + 2:
                text(px, bottom + 7, pt.label, "mt", limit)
                last_label_end = px + half

    # A final boundary makes the end of a series explicit. Leave it
    # off if it would collide with a category or time label.
    if axes and boundary and right - font.getlength(boundary) > last_label_end + 2:
        text(right, bottom + 7, boundary, "rt", span)
    return result


def expand_charts(
    elements: list[Element], width: int, height: int, now: datetime
) -> list[Element]:
    """Keep paint order and visibility consistent with native elements."""
    result = []
    for element in elements:
        if element.get("type") not in CHART_TYPES:
            result.append(element)
        elif should_show_element(element):
            result.extend(_chart(element, width, height, now))
    return result
