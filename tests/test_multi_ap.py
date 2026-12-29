"""Exercise multi-AP lifecycle, registry continuity and the actual write boundary."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from oepl import ContentMode, LEDPattern, OEPLConnectionError, TagCommand
from PIL import Image
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.open_epaper_link.const import DOMAIN
from custom_components.open_epaper_link.mesh import MESH, peer_address

from .conftest import (
    AP_HOST,
    AP_MAC,
    PEER_HOST,
    PEER_MAC,
    TAG_MAC,
    make_tag,
    make_tag_type,
)

OTHER = "0000000000000002"


def _now():
    return int(dt_util.utcnow().timestamp())


def _sensor(hass, entry, key="connected_ap"):
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{TAG_MAC}_{key}"
    )
    assert entity_id is not None
    return entity_id


def _push(client, tag):
    """Emit the library callback, including its cache mutation."""
    client.tags[tag.mac] = tag
    client.on_tag_update.call_args.args[0](tag)


async def _start(hass, entry):
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


@pytest.fixture
async def pair(hass, ap_config_entry, peer_config_entry, mock_client):
    """Two genuinely independent sessions and one tag per AP."""
    first = await _start(hass, ap_config_entry)
    peer = mock_client.for_host(PEER_HOST)
    mock_client.set_tags(make_tag(OTHER), host=PEER_HOST)
    second = await _start(hass, peer_config_entry)
    return first, second, mock_client, peer


async def test_roaming_stable_registry_and_independent_writes(hass, pair):
    first, second, a, b = pair
    sensor = _sensor(hass, first.config_entry)
    temperature = _sensor(hass, first.config_entry, "temperature")
    device = er.async_get(hass).async_get(sensor).device_id
    assert hass.states.get(sensor).state == AP_HOST
    at = _now() - 3
    _push(b, make_tag(TAG_MAC.lower(), lastseen=at, temperature=19))
    await hass.async_block_till_done()
    state = hass.states.get(sensor)
    assert state.state == PEER_HOST
    assert state.attributes["binding_source"] == "client"
    assert state.attributes["ap_mac"] == PEER_MAC
    assert state.attributes["status"] == "fresh"
    assert state.attributes["expires_at"]
    assert hass.states.get(temperature).state == "19"
    assert TAG_MAC not in second.data
    assert _sensor(hass, first.config_entry) == sensor
    assert not dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{second.config_entry.entry_id}_{TAG_MAC}"),
        second.config_entry.entry_id,
    )
    # A delayed old packet cannot steal a tag back or replace its new data.
    _push(a, make_tag(TAG_MAC, lastseen=at - 5, temperature=7))
    assert hass.states.get(temperature).state == "19"
    assert hass.states.get(sensor).state == PEER_HOST
    b.tags[TAG_MAC] = b.tags.pop(TAG_MAC.lower())
    await hass.services.async_call(
        DOMAIN, "reboot_tag", {"device_id": [device]}, blocking=True
    )
    b.send_tag_cmd.assert_awaited_once_with(TAG_MAC, TagCommand.REBOOT)
    await hass.services.async_call(
        DOMAIN,
        "drawcustom",
        {
            "device_id": [device],
            "payload": [{"type": "text", "value": "hello", "x": 0, "y": 0}],
            "preload_type": 1,
            "preload_lut": 2,
        },
        blocking=True,
    )
    b.upload_image.assert_awaited_once()
    assert b.upload_image.await_args.kwargs["preload_type"] == 1
    assert b.upload_image.await_args.kwargs["preload_lut"] == 2
    a.upload_image.assert_not_awaited()
    a.send_tag_cmd.assert_not_awaited()
    await first.async_set_ap_config_item("channel", 13)
    a.set_ap_config_item.assert_awaited_once_with("channel", 13)
    b.set_ap_config_item.assert_not_awaited()


async def test_split_radio_and_content_owner(hass, pair):
    first, _, a, b = pair
    at = _now() - 4
    _push(b, make_tag(TAG_MAC, lastseen=at, contentMode=int(ContentMode.REMOTE_AP)))
    with pytest.raises(HomeAssistantError):
        await first.async_upload_image(TAG_MAC, Image.new("RGB", (296, 128)))
    _push(a, make_tag(TAG_MAC, lastseen=at + 1, is_external=True, ap_ip=PEER_HOST))
    sensor = hass.states.get(_sensor(hass, first.config_entry))
    assert sensor.state == PEER_HOST
    assert sensor.attributes["content_ap"] == AP_HOST
    await first.async_set_led(TAG_MAC, LEDPattern.off())
    await first.async_send_tag_command(TAG_MAC, TagCommand.REFRESH)
    await first.async_upload_image(TAG_MAC, Image.new("RGB", (296, 128)))
    b.set_led.assert_awaited_once()
    a.set_led.assert_not_awaited()
    a.send_tag_cmd.assert_awaited_once()
    b.send_tag_cmd.assert_not_awaited()
    a.upload_image.assert_awaited_once()
    b.upload_image.assert_not_awaited()


async def test_duplicate_local_claims_and_recovery(hass, pair):
    first, _, a, b = pair
    at = _now() - 4
    _push(a, make_tag(TAG_MAC, lastseen=at))
    _push(b, make_tag(TAG_MAC, lastseen=at))
    sensor = _sensor(hass, first.config_entry)
    assert hass.states.get(sensor).state == STATE_UNKNOWN
    assert hass.states.get(sensor).attributes["status"] == "conflict"
    with pytest.raises(HomeAssistantError):
        await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    _push(b, make_tag(TAG_MAC, lastseen=at + 1))
    assert hass.states.get(sensor).state == PEER_HOST
    await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    a.send_tag_cmd.assert_not_awaited()
    b.send_tag_cmd.assert_awaited_once()


@pytest.mark.parametrize(
    "record",
    [
        {"is_external": True, "ap_ip": PEER_HOST},
        {"is_external": True, "ap_ip": "0.0.0.0"},
        {"is_external": False, "ap_ip": PEER_HOST},
        {"is_external": "false"},
        {"lastseen": 0},
        {"lastseen": 4102444800},
        {"lastseen": 100},
        {"apip": None},
        {"apip": ""},
    ],
)
async def test_no_guess_from_invalid_or_replicated_record(
    hass, ap_config_entry, mock_client, record
):
    mock_client.set_tags(make_tag(TAG_MAC, **record))
    home = await _start(hass, ap_config_entry)
    assert hass.states.get(_sensor(hass, ap_config_entry)).state == STATE_UNKNOWN
    with pytest.raises(HomeAssistantError):
        await home.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    with pytest.raises(HomeAssistantError):
        await home.async_upload_image(TAG_MAC, Image.new("RGB", (296, 128)))
    mock_client.send_tag_cmd.assert_not_awaited()
    mock_client.upload_image.assert_not_awaited()


async def test_silent_expiry_and_no_replay(hass, ap_config_entry, mock_client):
    at = _now() - 590
    mock_client.set_tags(make_tag(TAG_MAC, lastseen=at, nextcheckin=at))
    first = await _start(hass, ap_config_entry)
    sensor = _sensor(hass, ap_config_entry)
    assert hass.states.get(sensor).state == AP_HOST
    future = dt_util.utcnow() + timedelta(seconds=45)
    with patch("homeassistant.util.dt.utcnow", return_value=future):
        async_fire_time_changed(hass, future)
        await hass.async_block_till_done()
        assert hass.states.get(sensor).state == STATE_UNKNOWN
        assert hass.states.get(sensor).attributes["status"] == "stale"
        _push(
            mock_client, make_tag(TAG_MAC, lastseen=at, nextcheckin=at, alias="replay")
        )
        with pytest.raises(HomeAssistantError):
            await first.async_send_tag_command(TAG_MAC, TagCommand.REFRESH)
        mock_client.send_tag_cmd.assert_not_awaited()


async def test_drop_does_not_fall_back_and_other_tags_stay_online(hass, pair):
    first, second, a, b = pair
    at = _now() - 4
    _push(b, make_tag(TAG_MAC, lastseen=at))
    b.on_connection_change.call_args.args[0](False)
    sensor = _sensor(hass, first.config_entry)
    assert hass.states.get(sensor).state == STATE_UNKNOWN
    assert first.online and not second.online
    with pytest.raises(HomeAssistantError):
        await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    a.send_tag_cmd.assert_not_awaited()
    await hass.config_entries.async_unload(second.config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(sensor).state == STATE_UNKNOWN
    _push(a, make_tag(TAG_MAC, lastseen=at + 1))
    await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    a.send_tag_cmd.assert_awaited_once()
    b.send_tag_cmd.assert_not_awaited()


async def test_restart_reverse_order_and_original_ap_offline(hass, pair):
    first, second, a, b = pair
    original = first.config_entry
    peer = second.config_entry
    entity_id = _sensor(hass, original)
    device_id = er.async_get(hass).async_get(entity_id).device_id
    for entry in (original, peer):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert MESH not in hass.data
    a.get_sysinfo.side_effect = OEPLConnectionError("offline")
    a.set_tags(make_tag(TAG_MAC, lastseen=_now() - 1), host=PEER_HOST)
    for entry in (peer, original):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert _sensor(hass, original) == entity_id
    assert er.async_get(hass).async_get(entity_id).device_id == device_id
    assert not original.runtime_data.online
    assert hass.states.get(entity_id).state == PEER_HOST
    await original.runtime_data.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    b.send_tag_cmd.assert_awaited_once()
    a.send_tag_cmd.assert_not_awaited()
    a.get_sysinfo.side_effect = None
    a.on_connection_change.call_args.args[0](True)
    await hass.async_block_till_done()
    assert original.runtime_data.online
    assert _sensor(hass, original) == entity_id


async def test_recheck_identity_and_ambiguous_post_never_retried(hass, pair):
    first, _, a, b = pair
    a.get_ap_mac.return_value = PEER_MAC
    with pytest.raises(HomeAssistantError):
        await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    a.send_tag_cmd.assert_not_awaited()
    a.get_ap_mac.return_value = AP_MAC
    _push(a, make_tag(TAG_MAC, lastseen=_now() - 1))
    a.send_tag_cmd.side_effect = TimeoutError
    with pytest.raises(HomeAssistantError):
        await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    with pytest.raises(HomeAssistantError):
        await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    a.send_tag_cmd.assert_awaited_once()
    b.send_tag_cmd.assert_not_awaited()


async def test_read_retry_and_inflight_roam(hass, pair):
    first, _, a, b = pair
    a.get_tag.side_effect = [TimeoutError, a.tags[TAG_MAC]]
    await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    assert a.get_tag.await_count == 2
    a.send_tag_cmd.assert_awaited_once()

    async def roam(_mac):
        _push(b, make_tag(TAG_MAC, lastseen=_now() - 1))
        await asyncio.sleep(0)
        return a.tags[TAG_MAC]

    a.get_tag.side_effect = roam
    with pytest.raises(HomeAssistantError):
        await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    a.send_tag_cmd.assert_awaited_once()
    b.send_tag_cmd.assert_not_awaited()
    # The failed read on the old AP cannot invalidate a fresh new route.
    await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    b.send_tag_cmd.assert_awaited_once()


async def test_v3_connected_ap_migrates_in_place(hass, mock_client):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Legacy",
        unique_id=AP_HOST,
        data={"host": AP_HOST},
        version=4,
    )
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, TAG_MAC)}
    )
    row = reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{TAG_MAC}_connected_ap",
        config_entry=entry,
        device_id=device.id,
        suggested_object_id="keep_this_name",
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.unique_id == AP_MAC
    assert _sensor(hass, entry) == row.entity_id
    assert reg.async_get(row.entity_id).device_id == device.id
    assert hass.states.get(row.entity_id).state == AP_HOST


async def test_wrong_device_at_setup_fails_closed(hass, ap_config_entry, mock_client):
    mock_client.get_ap_mac.return_value = PEER_MAC
    ap_config_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(ap_config_entry.entry_id)
    assert ap_config_entry.state is ConfigEntryState.SETUP_ERROR
    mock_client.connect.assert_not_awaited()
    mock_client.disconnect.assert_awaited()


def test_peer_discovery_scope():
    assert peer_address("192.168.10.5", "192.168.10.8")
    for address in ("127.0.0.1", "169.254.169.254", "8.8.8.8", "192.168.11.3", "bad"):
        assert not peer_address("192.168.10.5", address)


async def test_display_is_identified_without_a_radio_checkin(
    hass, ap_config_entry, mock_client
):
    mac = "0000FFEEDDCCBBAA"
    mock_client.set_tags(make_tag(mac, lastseen=0, hw_type=0xE0))
    home = await _start(hass, ap_config_entry)
    await home.async_upload_image(mac, Image.new("RGB", (296, 128)))
    mock_client.upload_image.assert_awaited_once()
    mock_client.get_ap_mac.return_value = PEER_MAC
    with pytest.raises(HomeAssistantError):
        await home.async_upload_image(mac, Image.new("RGB", (296, 128)))
    mock_client.upload_image.assert_awaited_once()


async def test_mixed_case_v5_id_survives_reload(hass, ap_config_entry, mock_client):
    entry = ap_config_entry
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    prefix = f"{entry.entry_id}_{TAG_MAC.lower()}"
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, prefix)}
    )
    old = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{prefix}_temperature",
        config_entry=entry,
        device_id=device.id,
        suggested_object_id="keep_mixed",
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _sensor(hass, entry, "temperature") == old.entity_id
    assert registry.async_get(old.entity_id).device_id == device.id


async def test_mesh_content_visibility_uses_owner(
    hass, ap_config_entry, peer_config_entry, mock_client
):
    ap_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        ap_config_entry,
        options={
            "hide_oepl_content_tags": True,
        },
    )
    at = _now() - 3
    mock_client.set_tags(
        make_tag(TAG_MAC, lastseen=at, is_external=True, ap_ip=PEER_HOST)
    )
    assert await hass.config_entries.async_setup(ap_config_entry.entry_id)
    mock_client.for_host(PEER_HOST)
    mock_client.set_tags(make_tag(TAG_MAC, lastseen=at, contentMode=12), host=PEER_HOST)
    await _start(hass, peer_config_entry)
    assert (
        ap_config_entry.runtime_data.data[TAG_MAC].content_mode
        == ContentMode.HOME_ASSISTANT
    )
    assert hass.states.get(_sensor(hass, ap_config_entry)).state == PEER_HOST


async def test_guard_rechecks_at_each_multipart_attempt(pair):
    from unittest.mock import AsyncMock, MagicMock

    from yarl import URL

    from custom_components.open_epaper_link.mesh import guard_request

    first, _, _, b = pair
    request = MagicMock(method="POST", url=URL(f"http://{AP_HOST}/imgupload"))
    handler = AsyncMock()
    handler.return_value.status = 200
    with pytest.raises(HomeAssistantError):
        async with first.mesh.target(first, TAG_MAC, content=True):
            await guard_request(request, handler)
            # The protocol library would retry an ambiguous multipart upload.
            await guard_request(request, handler)
    handler.assert_awaited_once()
    _push(b, make_tag(TAG_MAC, lastseen=_now() - 3))
    request.url = URL(f"http://{PEER_HOST}/imgupload")
    with pytest.raises(HomeAssistantError):
        async with first.mesh.target(first, TAG_MAC, content=True):
            b.on_connection_change.call_args.args[0](False)
            await guard_request(request, handler)
    handler.assert_awaited_once()


async def test_real_client_against_mocked_http(hass, ap_config_entry, aioclient_mock):
    """Use the pinned py-oepl models and requests, with no network or radio."""
    from oepl import OEPLClient, format_hw_type

    from custom_components.open_epaper_link.coordinator import (
        AvailableFirmware,
        ReleaseCoordinator,
    )

    base = f"http://{AP_HOST}"
    tag = make_tag(TAG_MAC)
    for endpoint, body in {
        "sysinfo": {"env": "ESP32_S3"},
        "get_wifi_config": {"mac": AP_MAC},
        "get_ap_config": {"alias": "Test AP"},
        "get_db": {"tags": [tag.raw]},
        f"tagtypes/{format_hw_type(1)}.json": {
            "width": 296,
            "height": 128,
            "name": "Fixture",
        },
    }.items():
        aioclient_mock.get(f"{base}/{endpoint}", json=body)
    aioclient_mock.post(f"{base}/tag_cmd", text="OK")
    aioclient_mock.post(f"{base}/imgupload", text="")
    with (
        patch.object(OEPLClient, "connect"),
        patch.object(
            ReleaseCoordinator,
            "_async_update_data",
            return_value=AvailableFirmware(None, None, {}),
        ),
    ):
        home = await _start(hass, ap_config_entry)
        await home.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
        await home.async_upload_image(TAG_MAC, Image.new("RGB", (296, 128)))
    posts = [
        (url.path, body)
        for method, url, body, _ in aioclient_mock.mock_calls
        if method == "POST"
    ]
    assert posts[0] == ("/tag_cmd", {"mac": TAG_MAC, "cmd": "reboot"})
    assert len(posts) == 2 and posts[1][0] == "/imgupload"
    assert TAG_MAC.encode() in posts[1][1]


async def test_reconnect_requires_new_checkin_and_same_hardware(hass, pair):
    first, _, a, _ = pair
    sensor = _sensor(hass, first.config_entry)
    connection = a.on_connection_change.call_args.args[0]
    connection(False)
    a.get_ap_mac.return_value = PEER_MAC
    connection(True)
    await hass.async_block_till_done()
    assert not first.online
    assert hass.states.get(sensor).state == STATE_UNKNOWN
    a.get_ap_mac.return_value = AP_MAC
    connection(True)
    await hass.async_block_till_done()
    assert first.online
    assert hass.states.get(sensor).state == STATE_UNKNOWN
    _push(a, make_tag(TAG_MAC, lastseen=_now() - 1))
    assert hass.states.get(sensor).state == AP_HOST
    await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    a.send_tag_cmd.assert_awaited_once()


async def test_three_aps_no_broadcast_or_fallback(hass, pair):
    first, _, a, b = pair
    address = "192.0.2.30"
    identity = "aa:bb:cc:dd:ee:cc"
    c = a.for_host(address)
    c.get_ap_mac.return_value = identity
    a.set_tags(make_tag(TAG_MAC, lastseen=_now() - 2), host=address)
    third = MockConfigEntry(
        domain=DOMAIN,
        title="Third",
        version=5,
        unique_id=identity,
        data={"host": address, "ap_mac": identity},
    )
    await _start(hass, third)
    assert hass.states.get(_sensor(hass, first.config_entry)).state == address
    await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    c.send_tag_cmd.assert_awaited_once()
    c.on_connection_change.call_args.args[0](False)
    with pytest.raises(HomeAssistantError):
        await first.async_send_tag_command(TAG_MAC, TagCommand.REBOOT)
    a.send_tag_cmd.assert_not_awaited()
    b.send_tag_cmd.assert_not_awaited()


async def test_cancelled_upload_demands_newer_checkin(pair):
    first, _, a, b = pair
    started = asyncio.Event()

    async def sending(*_args, **_kwargs):
        started.set()
        await asyncio.Future()

    a.upload_image.side_effect = sending
    image = Image.new("RGB", (296, 128))
    task = asyncio.create_task(first.async_upload_image(TAG_MAC, image))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(HomeAssistantError):
        await first.async_upload_image(TAG_MAC, image)
    a.upload_image.assert_awaited_once()
    b.upload_image.assert_not_awaited()
    _push(b, make_tag(TAG_MAC, lastseen=_now() - 1))
    await first.async_upload_image(TAG_MAC, image)
    b.upload_image.assert_awaited_once()


async def test_display_timeout_waits_for_verified_reconnect(
    hass, ap_config_entry, mock_client
):
    mac = "0000FFEEDDCCBBAA"
    mock_client.set_tags(make_tag(mac, lastseen=0, hw_type=0xE0))
    home = await _start(hass, ap_config_entry)
    image = Image.new("RGB", (296, 128))
    mock_client.upload_image.side_effect = [TimeoutError, None]
    for _ in range(2):
        with pytest.raises(HomeAssistantError):
            await home.async_upload_image(mac, image)
        _push(mock_client, make_tag(mac, lastseen=0, hw_type=0xE0))
    mock_client.upload_image.assert_awaited_once()
    connection = mock_client.on_connection_change.call_args.args[0]
    connection(False)
    connection(True)
    await hass.async_block_till_done()
    await home.async_upload_image(mac, image)
    assert mock_client.upload_image.await_count == 2


async def test_reboot_ap_tag_target_follows_confirmed_radio_only(hass, pair):
    first, _, a, b = pair
    device = er.async_get(hass).async_get(_sensor(hass, first.config_entry)).device_id
    _push(b, make_tag(TAG_MAC, lastseen=_now() - 3))
    await hass.services.async_call(
        DOMAIN, "reboot_ap", {"device_id": [device]}, blocking=True
    )
    b.reboot_ap.assert_awaited_once()
    b.on_connection_change.call_args.args[0](False)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "reboot_ap", {"device_id": [device]}, blocking=True
        )
    b.reboot_ap.assert_awaited_once()
    a.reboot_ap.assert_not_awaited()


async def test_roam_during_last_reboot_probe_rejects_both(hass, pair):
    first, _, a, b = pair
    device = er.async_get(hass).async_get(_sensor(hass, first.config_entry)).device_id

    async def roam():
        if a.get_ap_mac.await_count > 1:
            _push(b, make_tag(TAG_MAC, lastseen=_now() - 3))
        return AP_MAC

    a.get_ap_mac.reset_mock()
    a.get_ap_mac.side_effect = roam
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "reboot_ap", {"device_id": [device]}, blocking=True
        )
    a.reboot_ap.assert_not_awaited()
    b.reboot_ap.assert_not_awaited()


async def test_content_expires_while_radio_remains_fresh(
    hass, ap_config_entry, peer_config_entry, mock_client
):
    at = _now() - 590
    mock_client.set_tags(
        make_tag(
            TAG_MAC, lastseen=at, nextcheckin=at, is_external=True, ap_ip=PEER_HOST
        )
    )
    mock_client.for_host(PEER_HOST)
    mock_client.set_tags(
        make_tag(TAG_MAC, lastseen=at, contentMode=int(ContentMode.REMOTE_AP)),
        host=PEER_HOST,
    )
    await _start(hass, ap_config_entry)
    await _start(hass, peer_config_entry)
    sensor = _sensor(hass, ap_config_entry)
    assert hass.states.get(sensor).attributes["content_ap"] == AP_HOST
    future = dt_util.utcnow() + timedelta(seconds=45)
    with patch("homeassistant.util.dt.utcnow", return_value=future):
        async_fire_time_changed(hass, future)
        await hass.async_block_till_done()
        assert hass.states.get(sensor).state == PEER_HOST
        assert hass.states.get(sensor).attributes["content_ap"] is None


async def test_missing_after_reconnect_is_not_a_content_owner(hass, pair):
    first, _, a, b = pair
    at = _now() - 3
    _push(b, make_tag(TAG_MAC, lastseen=at, contentMode=int(ContentMode.REMOTE_AP)))
    owner = make_tag(TAG_MAC, lastseen=at, is_external=True, ap_ip=PEER_HOST)
    _push(a, owner)
    sensor = _sensor(hass, first.config_entry)
    assert hass.states.get(sensor).attributes["content_ap"] == AP_HOST
    connection = a.on_connection_change.call_args.args[0]
    connection(False)
    a.get_tags.return_value = []
    connection(True)
    await hass.async_block_till_done()
    assert first.online
    assert hass.states.get(sensor).state == PEER_HOST
    assert hass.states.get(sensor).attributes["content_ap"] is None
    with pytest.raises(HomeAssistantError):
        await first.async_upload_image(TAG_MAC, Image.new("RGB", (296, 128)))
    a.upload_image.assert_not_awaited()
    b.upload_image.assert_not_awaited()
    _push(a, owner)
    assert hass.states.get(sensor).attributes["content_ap"] == AP_HOST


async def test_chart_uses_current_content_ap_geometry(hass, pair):
    first, second, a, b = pair
    # Another AP has a different local definition for the same hardware ID.
    second._tag_types.clear()
    b.get_tag_type.return_value = make_tag_type(384, 168)
    _push(b, make_tag(TAG_MAC, lastseen=_now() - 2))
    device = er.async_get(hass).async_get(_sensor(hass, first.config_entry)).device_id
    await hass.services.async_call(
        DOMAIN,
        "drawcustom",
        {"device_id": [device], "payload": [{"type": "bar_chart", "data": [1, 2, -1]}]},
        blocking=True,
    )
    b.upload_image.assert_awaited_once()
    assert b.upload_image.await_args.args[0].size == (384, 168)
    a.upload_image.assert_not_awaited()
