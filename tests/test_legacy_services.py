"""Regression tests for pre-4.0 service payloads and target expansion."""

from __future__ import annotations

import pytest
from epaper_dithering import DitherMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from oepl import LUT

from custom_components.open_epaper_link.const import DOMAIN
from custom_components.open_epaper_link.services import (
    SCHEMA_DRAWCUSTOM,
    SCHEMA_SETLED,
    _led_pattern,
)

from .conftest import TAG_MAC


@pytest.mark.parametrize("index", [1, 2, 3])
def test_legacy_led_fields(index: int) -> None:
    """The old camel-case fields retain their values before defaults apply."""
    data = SCHEMA_SETLED({f"flashSpeed{index}": 0.7, f"flashCount{index}": 5})
    assert data[f"flash_speed{index}"] == 0.7
    assert data[f"flash_count{index}"] == 5
    pattern = _led_pattern(data)
    assert pattern.segments[index - 1].flash_count == 5
    assert pattern.segments[index - 1].flash_speed == 0.7


def test_current_led_field_wins_over_legacy() -> None:
    """Mixed spellings have deterministic precedence."""
    data = SCHEMA_SETLED({"flashCount1": 5, "flash_count1": 0})
    assert data["flash_count1"] == 0
    assert "flashCount1" not in data


def test_legacy_drawcustom_payload() -> None:
    """An existing YAML action remains valid with its original options."""
    payload = [{"type": "text", "value": "Hello", "x": 0, "y": 0}]
    data = SCHEMA_DRAWCUSTOM(
        {
            "payload": payload,
            "dither": 2,
            "refresh_type": "0",
            "dry-run": True,
            "preload_type": 1,
            "preload_lut": 2,
        }
    )
    assert data["payload"] == payload
    assert data["dither"] is DitherMode.ORDERED
    assert data["refresh_type"] is LUT.NO_REPEAT
    assert data["dry-run"] is True


async def test_legacy_setled_deduplicates_device_and_entity(
    hass: HomeAssistant, ap_config_entry, mock_client
) -> None:
    """Selecting the same tag by device and entity sends one command."""
    ap_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(ap_config_entry.entry_id)
    await hass.async_block_till_done()
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{ap_config_entry.entry_id}_{TAG_MAC}"), ap_config_entry.entry_id
    )
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{ap_config_entry.entry_id}_{TAG_MAC}_temperature"
    )
    assert device is not None
    assert entity_id is not None
    await hass.services.async_call(
        DOMAIN,
        "setled",
        {"device_id": [device.id], "entity_id": [entity_id], "flashCount1": 5},
        blocking=True,
    )
    mock_client.set_led.assert_awaited_once()
    mac, pattern = mock_client.set_led.await_args.args
    assert mac == TAG_MAC
    assert pattern.segments[0].flash_count == 5
