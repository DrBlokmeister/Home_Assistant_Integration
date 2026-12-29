"""AP writes must verify the live hardware identity and current session."""

import asyncio

import pytest
from homeassistant.exceptions import HomeAssistantError
from oepl import OEPLConnectionError

from .conftest import PEER_MAC


@pytest.fixture
async def ap(hass, ap_config_entry, mock_client):
    """Start an entry with a synthetic connected client."""
    mock_client.connected = True
    ap_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(ap_config_entry.entry_id)
    await hass.async_block_till_done()
    return ap_config_entry.runtime_data


@pytest.mark.parametrize("operation", ["setting", "reboot"])
async def test_ap_write_checks_identity(ap, mock_client, operation):
    """An address reassigned to another AP must never receive a write."""
    mock_client.get_ap_mac.return_value = PEER_MAC
    with pytest.raises(HomeAssistantError):
        if operation == "setting":
            await ap.async_set_ap_config_item("alias", "Example")
        else:
            await ap.async_reboot_ap()
    mock_client.set_ap_config_item.assert_not_awaited()
    mock_client.reboot_ap.assert_not_awaited()


@pytest.mark.parametrize(
    "failure", ["offline", "replaced", "timeout", "error", "session"]
)
async def test_ap_write_rejects_unverified_session(
    ap, mock_client, failure, monkeypatch
):
    """A missing or changing session cannot authorize a command."""
    if failure == "offline":
        ap.online = False
    elif failure == "replaced":
        ap.mesh.members.pop(ap.config_entry.entry_id)
    elif failure == "timeout":
        monkeypatch.setattr(
            "custom_components.open_epaper_link.coordinator.AP_WRITE_PROBE_TIMEOUT",
            0.01,
        )

        async def slow():
            await asyncio.sleep(10)

        mock_client.get_ap_mac.side_effect = slow
    elif failure == "error":
        mock_client.get_ap_mac.side_effect = OEPLConnectionError("offline")
    else:
        identity = ap.ap_mac

        async def disconnected():
            ap._session += 1
            return identity

        mock_client.get_ap_mac.side_effect = disconnected
    with pytest.raises(HomeAssistantError):
        await ap.async_reboot_ap()
    mock_client.reboot_ap.assert_not_awaited()


async def test_verified_ap_accepts_commands(ap, mock_client):
    """A verified current AP accepts one command without a retry."""
    await ap.async_set_ap_config_item("alias", "Example")
    await ap.async_reboot_ap()
    mock_client.set_ap_config_item.assert_awaited_once_with("alias", "Example")
    mock_client.reboot_ap.assert_awaited_once()


@pytest.mark.parametrize("entity", ["firmware", "radio_firmware"])
async def test_firmware_rejects_reassigned_ap(
    hass, ap_config_entry, mock_client, entity
):
    """Both firmware paths reject a different AP before starting an install."""
    from oepl import APInfo

    from .test_update import _release

    mock_client.connected = True
    mock_client.get_sysinfo.return_value = APInfo.from_dict(
        {"alias": "Kitchen AP", "env": "ESP32_S3", "hasC6": 1, "ap_version": 0x24}
    )
    mock_client.updates.latest_release.return_value = _release()
    ap_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(ap_config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.get_ap_mac.return_value = PEER_MAC
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "update",
            "install",
            {"entity_id": f"update.kitchen_ap_{entity}"},
            blocking=True,
        )
    mock_client.updates.install.assert_not_awaited()
    mock_client.updates.update_radio.assert_not_awaited()


async def test_each_ap_firmware_post_rechecks_hardware(ap, mock_client):
    """The AP address may change between file uploads."""
    from unittest.mock import AsyncMock, MagicMock

    from yarl import URL

    from custom_components.open_epaper_link.mesh import ap_write, guard_request

    handler = AsyncMock()
    handler.return_value.status = 200
    request = MagicMock(method="POST", url=URL(f"http://{ap.host}/edit"))
    async with ap_write(ap, firmware=True):
        await guard_request(request, handler)
        mock_client.get_ap_mac.return_value = PEER_MAC
        with pytest.raises(HomeAssistantError):
            await guard_request(request, handler)
    handler.assert_awaited_once()
