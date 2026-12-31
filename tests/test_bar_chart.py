"""Exercise charts through the renderer and Home Assistant actions."""

import itertools
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers.service import async_call_from_config
from odl_renderer import generate_image
from PIL import Image

from custom_components.open_epaper_link.bar_chart import expand_charts
from custom_components.open_epaper_link.const import DOMAIN

from .conftest import TAG_MAC
from .test_services import _setup_tag

NOW = datetime(2026, 10, 25, 1, 0, tzinfo=UTC)


def _expand(data, **options):
    return expand_charts(
        [{"type": "bar_chart", "data": data, **options}], 296, 128, NOW
    )


async def test_pixels_for_signed_prices_gaps_clipping_and_paint_order():
    """Both signs extend from the same zero line. Keep empty slots."""
    elements = _expand(
        [-3, None, 0, "2"],
        axes=False,
        x=10,
        y=9,
        width=80,
        height=61,
        y_min=-1,
        y_max=1,
        gap=2,
        highlight=3,
    )
    image = (await generate_image(296, 128, elements)).convert("RGB")
    white, black, red = (255,) * 3, (0,) * 3, (255, 0, 0)
    assert image.getpixel((10, 69)) == black
    assert image.getpixel((10, 38)) == white
    assert image.getpixel((29, 50)) == white
    assert image.getpixel((33, 39)) == white
    assert image.getpixel((55, 39)) == white
    assert image.getpixel((87, 9)) == red
    assert image.getpixel((87, 40)) == white
    assert image.getpixel((90, 9)) == white


def test_categorical_pairs_and_alias_retain_order():
    chart = {"type": "barchart", "data": [["B", 3], {"x": "A", "y": 1}, [42, 2]]}
    other = {"type": "text", "value": "sample"}
    result = expand_charts(
        [other, chart, {"type": "bar_chart", "visible": "false"}, other], 296, 128, NOW
    )
    assert result[0] == result[-1] == other
    assert [e["value"] for e in result if e.get("anchor") == "mt"] == ["B", "A", "42"]
    assert sum(e["type"] == "rectangle" for e in result) == 3


@pytest.mark.parametrize(
    ("w", "h", "n"), [(296, 128, 24), (384, 168, 96), (384, 168, 92), (384, 168, 100)]
)
async def test_price_plot_fits_panel(w, h, n):
    data = [0.1 if i % 2 else -0.07 for i in range(n)]
    elements = expand_charts(
        [
            {
                "type": "bar_chart",
                "data": data,
                "summary": True,
                "prefix": "€",
                "decimals": 2,
                "interval_minutes": 1440 // n if n == 24 else 15,
                "highlight": n - 1,
            }
        ],
        w,
        h,
        NOW,
    )
    bars = [e for e in elements if e["type"] == "rectangle"]
    assert len(bars) == n
    assert bars[-1]["fill"] == "accent"
    assert bars[-1]["x_end"] == w - 2
    assert all(
        0 <= e["x_start"] <= e["x_end"] < w and 0 <= e["y_start"] <= e["y_end"] < h
        for e in bars
    )
    assert all(a["x_end"] < b["x_start"] for a, b in itertools.pairwise(bars))
    image = await generate_image(w, h, elements)
    assert image.size == (w, h)


def test_dst_repeated_hour_timestamps_and_exclusive_end():
    data = [
        {
            "start": "2026-10-25T02:00:00+02:00",
            "end": "2026-10-25T02:00:00+01:00",
            "value": -0.1,
        },
        {
            "start": "2026-10-25T02:00:00+01:00",
            "end": "2026-10-25T03:00:00+01:00",
            "value": 0.2,
        },
    ]
    chart = {
        "type": "bar_chart",
        "data": data,
        "highlight": "now",
        "summary": True,
        "decimals": 2,
    }
    local = NOW.astimezone(ZoneInfo("Europe/Amsterdam"))
    result = expand_charts([chart], 296, 128, local)
    assert [e["fill"] for e in result if e["type"] == "rectangle"] == [
        "black",
        "accent",
    ]
    assert any(e.get("value") == "02:00  0.20" for e in result)
    future = expand_charts([chart], 296, 128, NOW + timedelta(days=1))
    assert not any(e.get("fill") == "accent" for e in future)
    with pytest.raises(ValueError, match="multiple slots"):
        _expand([*data, data[-1]], highlight="now")


@pytest.mark.parametrize("data", [[0, 0], [-1, -1], [2, 2]])
def test_flat_ranges(data):
    assert _expand(data)


@pytest.mark.parametrize(
    "options",
    [
        {"data": []},
        {"data": [None]},
        {"data": [True]},
        {"data": [float("nan")]},
        {"data": ["-inf"]},
        {"data": [[1, 2, 3]]},
        {"data": "oops"},
        {"data": [{}]},
        {"highlight": "now"},
        {"highlight": 4},
        {"width": 297},
        {"y_min": 2},
        {"height": 15},
        {"gap": -1},
        {"decimals": 100},
        {"data": [1] * 296},
        {"data": [{"start": "2026-01-01", "end": "2026-01-02", "value": 1}]},
    ],
)
def test_bad_input_rejected(options):
    with pytest.raises(ValueError):
        _expand(**({"data": [1, 2]} | options))


@pytest.mark.parametrize(
    "source",
    [
        {
            "entity_id": "sensor.example_prices",
            "attribute": "raw_today",
            "highlight": "now",
        },
        {
            "data": "{{ state_attr('sensor.example_prices', 'raw_today') "
            "| map(attribute='value') | list }}",
            "interval_minutes": 15,
            "highlight": 16,
        },
    ],
)
async def test_raw_price_template_through_ha_dry_run(
    hass, ap_config_entry, mock_client, source
):
    """Use real HA template evaluation and image preview, with made-up prices."""
    device = await _setup_tag(hass, ap_config_entry)
    start = NOW - timedelta(hours=4)
    data = [
        {
            "start": start + timedelta(minutes=i * 15),
            "end": start + timedelta(minutes=(i + 1) * 15),
            "value": 0.3 if i == 16 else -0.08,
        }
        for i in range(96)
    ]
    hass.states.async_set("sensor.example_prices", "0.3", {"raw_today": data})
    payload = [
        {
            "type": "chart" if "data" in source else "bar_chart",
            **source,
            "prefix": "€",
            "decimals": 2,
            "summary": True,
        }
    ]
    with patch(
        "custom_components.open_epaper_link.services.dt_util.now", return_value=NOW
    ):
        await async_call_from_config(
            hass,
            {
                "action": f"{DOMAIN}.drawcustom",
                "target": {"device_id": device},
                "data": {"dry-run": True, "payload": payload},
            },
            blocking=True,
        )
    png = ap_config_entry.runtime_data.preview(TAG_MAC)
    image = Image.open(BytesIO(png)).convert("RGB")
    assert image.size == (296, 128)
    assert image.getcolors() and len(image.getcolors()) >= 2
    mock_client.upload_image.assert_not_awaited()


async def test_invalid_chart_service_never_uploads(hass, ap_config_entry, mock_client):
    device = await _setup_tag(hass, ap_config_entry)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "drawcustom",
            {
                "device_id": [device],
                "payload": [{"type": "bar_chart", "data": [0.05, "unavailable"]}],
            },
            blocking=True,
        )
    assert err.value.translation_key == "invalid_bar_chart"
    mock_client.upload_image.assert_not_awaited()
    assert ap_config_entry.runtime_data.preview(TAG_MAC) is None


async def test_chart_cannot_read_unknown_users_sensor(
    hass, ap_config_entry, mock_client
):
    device = await _setup_tag(hass, ap_config_entry)
    hass.states.async_set("sensor.example_prices", "0.1", {"today": [1, 2, 3]})
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "drawcustom",
            {
                "device_id": [device],
                "payload": [
                    {
                        "type": "bar_chart",
                        "entity_id": "sensor.example_prices",
                        "attribute": "today",
                    }
                ],
            },
            context=Context(user_id="missing"),
            blocking=True,
        )
    mock_client.upload_image.assert_not_awaited()


async def test_every_chart_validated_before_first_upload(
    hass, ap_config_entry, mock_client
):
    from unittest.mock import AsyncMock, Mock

    from custom_components.open_epaper_link.services import _Canvas

    device = await _setup_tag(hass, ap_config_entry)
    send, preview = AsyncMock(), Mock()
    canvases = [_Canvas(w, 128, "red", {}, preview, send) for w in (384, 296)]
    with (
        patch(
            "custom_components.open_epaper_link.services._async_canvases",
            return_value=canvases,
        ),
        pytest.raises(ServiceValidationError),
    ):
        await hass.services.async_call(
            DOMAIN,
            "drawcustom",
            {
                "device_id": [device],
                "payload": [{"type": "bar_chart", "data": [1, 2, 3], "width": 350}],
            },
            blocking=True,
        )
    send.assert_not_awaited()
    preview.assert_not_called()
    mock_client.upload_image.assert_not_awaited()


def _chart(data, **options):
    return expand_charts([{"type": "chart", "data": data, **options}], 301, 121, NOW)


@pytest.mark.parametrize(
    "data",
    [
        [[-2, -1], [-1, 1], [8, 0]],
        [{"x": -2, "y": -1}, {"x": -1, "y": 1}, {"x": 8, "y": 0}],
        {"x": [-2, -1, 8], "y": [-1, 1, 0]},
    ],
)
async def test_irregular_x_spacing_in_all_input_forms(data):
    elements = _chart(data, kind="line", axes=False, y_min=-1, y_max=1)
    lines = [
        (e["x_start"], e["y_start"], e["x_end"], e["y_end"])
        for e in elements
        if e["type"] == "line"
    ]
    assert lines == [(0, 120, 30, 0), (30, 0, 300, 60)]
    image = (await generate_image(301, 121, elements)).convert("RGB")
    assert image.getpixel((30, 0)) == (0, 0, 0)
    assert image.getpixel((150, 0)) == (255, 255, 255)


def test_numeric_bar_positions_width_and_categorical_default():
    data = {"x": [1, 2, 9], "y": [-1, 2, 3]}

    def extents(**options):
        return [(e["x_start"], e["x_end"]) for e in _chart(data, axes=False, **options)]

    assert extents(gap=1) == [(0, 98), (100, 198), (200, 299)]
    assert extents(x_scale="linear", bar_width=0.5, x_min=0, x_max=10) == [
        (23, 37),
        (53, 67),
        (263, 277),
    ]


def test_line_clips_at_intersections_and_breaks_at_null():
    elements = _chart(
        [10, 14, None, 12, 10], kind="line", axes=False, y_min=11, y_max=13
    )
    lines = [
        (e["x_start"], e["y_start"], e["x_end"], e["y_end"])
        for e in elements
        if e["type"] == "line"
    ]
    assert lines == [(19, 120, 56, 0), (225, 60, 263, 120)]
    assert len([e for e in elements if e["type"] == "rectangle"]) == 1


def test_axis_labels_and_implicit_domains():
    def labels(data, **options):
        return [
            e["value"]
            for e in _chart(data, **options)
            if e.get("anchor") in ("mt", "rt")
        ]

    assert labels([2, 4, 6], kind="line", x_min=-5, x_max=5) == ["-5", "0", "5"]
    assert labels([2, 4, 6], x_min=0, x_max=12) == ["0", "4", "8", "12"]
    assert labels([2, 4, 6], labels=["A", "B", "C"]) == ["A", "B", "C"]
    assert labels(
        {"x": [1, 3, 7], "y": [1, 2, 3]}, kind="line", labels=["A", "B", "C"]
    ) == ["A", "B", "C"]
    assert _chart([42], kind="line")
    assert _chart([-3, -3], kind="line")


@pytest.mark.parametrize(
    "options",
    [
        {"data": {"x": [1, 2], "y": [2]}},
        {"data": [[1, 2], [1, 3]], "x_scale": "linear"},
        {"data": [[1, 2], [0, 3]], "kind": "line"},
        {"data": [[0, 2], [3, 4]], "x_max": 2},
        {"data": [[0, 2], [1, 4]], "bar_width": 2},
        {"data": [1, 2], "bar_width": 1},
        {"data": [[1, 2], 3], "kind": "line"},
        {"data": [[float("inf"), 2]], "kind": "line"},
        {"data": [1, 2], "labels": ["A"]},
        {"data": [1, 2], "x_min": 10, "x_max": 10},
        {"data": [1, 2], "kind": "scatter"},
        {"data": [1, 2], "x_scale": "log"},
    ],
)
def test_invalid_generic_options(options):
    with pytest.raises(ValueError):
        _chart(**options)


def test_native_elements_pass_through_unchanged():
    native = [
        {"type": "plot", "duration": 1800, "data": [{"entity": "sensor.example"}]},
        {"type": "diagram", "x": 0, "bars": {"values": "A,3;B,8", "color": "black"}},
    ]
    assert expand_charts(native, 301, 121, NOW) == native


async def test_yaml_separate_templated_arrays_through_drawcustom(
    hass, ap_config_entry, mock_client
):
    import yaml

    device = await _setup_tag(hass, ap_config_entry)
    config = yaml.safe_load("""
action: open_epaper_link.drawcustom
data:
  dry-run: true
  payload:
    - type: chart
      kind: line
      axes: false
      y_min: -1
      y_max: 1
      data:
        x: "{{ minutes }}"
        y: "{{ measurements }}"
""")
    config["target"] = {"device_id": device}
    await async_call_from_config(
        hass,
        config,
        blocking=True,
        variables={"minutes": [0, 1, 5], "measurements": [-1, 1, 0]},
    )
    image = Image.open(BytesIO(ap_config_entry.runtime_data.preview(TAG_MAC))).convert(
        "RGB"
    )
    assert image.getpixel((59, 0)) == (0, 0, 0)
    assert image.getpixel((148, 0)) == (255, 255, 255)
    mock_client.upload_image.assert_not_awaited()


async def test_chart_with_native_plot_and_diagram(hass, ap_config_entry, mock_client):
    """The renderer still resolves native plot history in a mixed payload."""
    from custom_components.open_epaper_link.services import HADataProvider

    device = await _setup_tag(hass, ap_config_entry)
    payload = [
        {
            "type": "diagram",
            "x": 0,
            "height": 40,
            "width": 110,
            "bars": {"values": "A,3;B,8", "color": "black"},
        },
        {
            "type": "plot",
            "duration": 1800,
            "data": [{"entity": "sensor.example"}],
            "x_start": 120,
            "x_end": 295,
            "y_start": 1,
            "y_end": 55,
        },
        {"type": "chart", "kind": "line", "y": 64, "data": [3, 2, 4]},
    ]

    async def history(_self, entities, start, end):
        assert entities == ["sensor.example"]
        return {
            "sensor.example": [
                {"state": "3", "last_changed": start.isoformat()},
                {"state": "5", "last_changed": end.isoformat()},
            ]
        }

    with patch.object(HADataProvider, "get_history", history):
        await hass.services.async_call(
            DOMAIN,
            "drawcustom",
            {"device_id": [device], "dry-run": True, "payload": payload},
            blocking=True,
        )
    image = Image.open(BytesIO(ap_config_entry.runtime_data.preview(TAG_MAC))).convert(
        "RGB"
    )
    for box in [(0, 0, 110, 40), (120, 0, 296, 56), (0, 64, 296, 128)]:
        assert len(image.crop(box).getcolors()) >= 2
    mock_client.upload_image.assert_not_awaited()
