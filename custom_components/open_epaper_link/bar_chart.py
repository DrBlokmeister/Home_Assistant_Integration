"""Expand list-based bar charts into ordinary drawcustom primitives."""

from __future__ import annotations

import contextlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from odl_renderer import FontManager, should_show_element

type Element = dict[str, Any]
CHART_TYPES = ("bar_chart", "barchart")


@dataclass(frozen=True)
class Point:
    """One equally spaced slot. Missing prices keep their place."""

    label: str
    value: float | None
    start: datetime | None = None
    end: datetime | None = None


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
    chart: Element, width: int, now: datetime
) -> tuple[list[Point], str | None]:
    data = chart.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, RecursionError) as err:
            raise ValueError("data must be a list or JSON array") from err
    if not isinstance(data, (list, tuple)) or not 1 <= len(data) <= width:
        raise ValueError(f"data must contain 1 to {width} slots")
    interval = _int(chart.get("interval_minutes", 0), "interval_minutes", 0, 1440)
    offset = _int(chart.get("start_hour", 0), "start_hour", 0, 23) * 60
    points = []
    boundary: str | None = None
    for i, item in enumerate(data):
        start = end = None
        boundary = None
        if isinstance(item, Mapping) and {"start", "end", "value"} <= item.keys():
            start, end = _instant(item["start"]), _instant(item["end"])
            if end.timestamp() <= start.timestamp():
                raise ValueError(f"data[{i}] must end after it starts")
            label = start.astimezone(now.tzinfo).strftime("%H:%M")
            boundary = end.astimezone(now.tzinfo).strftime("%H:%M")
            value = item["value"]
        elif isinstance(item, Mapping) and {"x", "y"} <= item.keys():
            label, value = item["x"], item["y"]
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            label, value = item
        else:
            minutes = offset + i * interval
            label = _clock(minutes) if interval else str(i)
            if interval:
                boundary = _clock(minutes + interval)
            value = item
        if not isinstance(label, (str, int, float)):
            raise ValueError(f"data[{i}] must have a text or numeric X label")
        points.append(
            Point(
                " ".join(str(label).split())[:64],
                None if value is None else _number(value, f"data[{i}]"),
                start,
                end,
            )
        )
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
    chart: Element, values: list[float], count: int
) -> tuple[float, float, float]:
    low = _number(chart.get("y_min", min(0.0, min(values))), "y_min")
    high = _number(chart.get("y_max", max(0.0, max(values))), "y_max")
    if high == low == 0:
        if "y_max" not in chart:
            high = 1
        elif "y_min" not in chart:
            low = -1
    if low > 0 or high < 0 or high - low < 1e-9:
        raise ValueError("y_min and y_max must span zero and differ by at least 1e-9")
    raw = (high - low) / count
    unit = 10 ** math.floor(math.log10(raw))
    step = next(s * unit for s in (1, 2, 5, 10) if s * unit >= raw * (1 - 1e-10))
    if "y_min" not in chart:
        low = math.floor(low / step + 1e-10) * step
    if "y_max" not in chart:
        high = math.ceil(high / step - 1e-10) * step
    return low, high, step


def _chart(chart: Element, width: int, height: int, now: datetime) -> list[Element]:
    x = _int(chart.get("x", 0), "x", 0, width - 1)
    y = _int(chart.get("y", 0), "y", 0, height - 1)
    w = _int(chart.get("width", width - x), "width", 1, width - x)
    h = _int(chart.get("height", height - y), "height", 1, height - y)
    points, boundary = _points(chart, w, now)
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
        chart, values, min(5, max(2, (bottom - top) // (size + 6)))
    )
    digits = _int(
        chart.get("decimals", max(2 if prefix else 0, -math.floor(math.log10(step)))),
        "decimals",
        0,
        10,
    )
    result: list[Element] = []

    def price(v: float) -> str:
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
        text(x + 1, y + 1, f"Min {price(min(values))}", "lt", limit)
        text(right - 1, y + 1, f"Max {price(max(values))}", "rt", limit)
        if current:
            amount = price(current.value) if current.value is not None else "-"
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
        gutter = math.ceil(max(font.getlength(price(v)) for v in ticks)) + 6
        left += gutter
        if left > right:
            raise ValueError("chart too narrow for Y labels")
        for tick in ticks:
            py = level(tick)
            text(left - 5, py, price(tick), "rm", gutter - 4)
            if tick:
                shape("line", left, py, right, py, "half_black")
        shape("line", left, zero, right, zero, "black")

    span = right - left + 1
    n = len(points)
    if n > span:
        raise ValueError(f"only {span} bars fit after reserving the Y labels")
    gap = _int(chart.get("gap", int(span >= 3 * n)), "gap", 0, span // n - 1)
    # Compute edges from the full span, avoiding cumulative rounding over 96 slots.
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
        start = left + span * i // n
        end = left + span * (i + 1) // n - 1 - gap
        middle = (start + end) // 2
        if pt.value is not None and (bar := level(pt.value)) != zero:
            color = accent if i == selected else fill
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
        if axes and i % stride == 0:
            limit = max(1, span * stride // n - 2)
            half = min(limit, math.ceil(font.getlength(pt.label))) // 2
            px = min(right - half, max(left + half, middle))
            if px - half > last_label_end + 2:
                text(px, bottom + 7, pt.label, "mt", limit)
                last_label_end = px + half

    # A final boundary makes the end of a price period explicit. Leave it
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
