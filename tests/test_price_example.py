"""Exercise the documented preview script against a synthetic quarter-hour sensor."""

from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util.yaml import load_yaml_dict
from PIL import Image

from custom_components.open_epaper_link.bar_chart import expand_charts

from .conftest import TAG_MAC, make_tag_type
from .test_services import _setup_tag


@pytest.mark.parametrize(
    ("date", "shift", "scale", "slot", "count"),
    [
        ("2026-02-10 18:37", True, False, 26, 96),
        ("2026-02-10 11:37", True, True, None, 96),
        ("2026-02-10 13:06", False, True, 52, 96),
        ("2026-02-10 18:37", False, False, 74, 96),
        ("2026-03-29 03:17", False, True, 9, 92),
        ("2026-10-24 13:17", True, True, 5, 100),
        ("2026-02-10 18:37", True, False, None, 0),
    ],
)
async def test_preview_package(
    hass, ap_config_entry, mock_client, date, shift, scale, slot, count
):
    """Call the actual HA script and inspect its chart, preview and write boundary."""
    zone = ZoneInfo("Europe/Amsterdam")
    await hass.config.async_set_time_zone(zone.key)
    clock = datetime.fromisoformat(date).replace(tzinfo=zone)
    midnight = clock.replace(hour=0, minute=0)

    def rows(day):
        def price(h):
            return round(
                0.19
                + 0.12 * max(0, 1 - abs(h - 8) / 3)
                - 0.29 * max(0, 1 - abs(h - 13) / 3)
                + 0.26 * max(0, 1 - abs(h - 18.5) / 3)
                + 0.01 * ((int(h * 4) % 5) - 2),
                3,
            )

        result = []
        for t in range(
            int(day.timestamp()), int((day + timedelta(days=1)).timestamp()), 900
        ):
            start = datetime.fromtimestamp(t, zone)
            result.append(
                {
                    "start": start,
                    "end": datetime.fromtimestamp(t + 900, zone),
                    "value": price(start.hour + start.minute / 60)
                    + (0.03 if day != midnight else 0),
                }
            )
        return result

    today = rows(midnight)
    tomorrow = rows(midnight + timedelta(days=1)) if count else []
    current = today[int((clock.timestamp() - midnight.timestamp()) // 900)]["value"]
    source = "sensor.example_quarters"
    hass.states.async_set(
        source, str(current), {"raw_today": today, "raw_tomorrow": tomorrow}
    )
    mock_client.get_tag_type.return_value = make_tag_type(
        384,
        168,
        colortable={"black": [0, 0, 0], "white": [255, 255, 255], "red": [255, 0, 0]},
    )
    device = await _setup_tag(hass, ap_config_entry)
    path = Path(__file__).parents[1] / "docs/drawcustom/large_price_example.yaml"
    config = await hass.async_add_executor_job(load_yaml_dict, path)
    assert await async_setup_component(hass, "script", config)
    await hass.async_block_till_done()
    with (
        patch("homeassistant.util.dt.now", return_value=clock),
        patch(
            "custom_components.open_epaper_link.services.expand_charts",
            wraps=expand_charts,
        ) as draw,
    ):
        await hass.services.async_call(
            "script",
            "preview_large_price_chart",
            {
                "display_device_id": device,
                "price_sensor": source,
                **(
                    {"noon_to_noon": shift, "auto_scale": scale}
                    if shift or scale
                    else {}
                ),
            },
            blocking=True,
        )
    mock_client.upload_image.assert_not_awaited()
    png = ap_config_entry.runtime_data.preview(TAG_MAC)
    if not count:
        assert png is None
        draw.assert_not_called()
        return
    assert png
    chart, time, stamp, maximum, minimum, price = draw.call_args.args[0]
    assert chart["highlight"] == slot
    expected = [r["value"] for r in today if not shift or r["start"].hour >= 12]
    if shift:
        expected.extend(r["value"] for r in tomorrow if r["start"].hour < 12)
    assert len(chart["data"]) == count
    assert chart["data"] == expected
    assert chart["start_hour"] == (12 if shift else 0)
    assert chart["interval_minutes"] == 15
    if count != 96:
        assert len(chart["labels"]) == count
        assert chart["labels"][slot] == time["value"]
    assert chart["highlight_color"] == "red"
    assert chart["y_min"] <= min(expected) if scale else chart["y_min"] == 0
    assert chart["y_max"] >= max(expected) if scale else chart["y_max"] == 0.5
    assert maximum["value"] == f"Max: €{max(expected):.2f}"
    assert minimum["value"] == f"Min: €{min(expected):.2f}"
    assert price["value"] == f"Current: €{current:.2f}"
    assert time["value"] == clock.replace(minute=clock.minute // 15 * 15).strftime(
        "%H:%M"
    )
    assert stamp["value"] == clock.strftime("%b %d")
    image = Image.open(BytesIO(png)).convert("RGB")
    assert image.size == (384, 168)
    assert any(color == (255, 0, 0) for _, color in image.getcolors())
