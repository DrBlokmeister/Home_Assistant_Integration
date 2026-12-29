"""Coordinator for an OpenEPaperLink Access Point."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from epaper_dithering import DitherMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from oepl import (
    DEFAULT_REPO,
    LUT,
    APConfig,
    APInfo,
    APStatus,
    ContentMode,
    LEDPattern,
    OEPLClient,
    OEPLError,
    Release,
    Tag,
    TagCommand,
    TagFirmware,
    TagType,
    WakeupReason,
    ap_display_mac,
    bluetooth_address,
    build_hostname,
    format_tag_firmware_version,
)

from .const import (
    CONF_AP_MAC,
    CONF_HOST,
    CONF_MAC_ADDRESS,
    DEFAULT_BUTTON_DEBOUNCE,
    DEFAULT_NFC_DEBOUNCE,
    DOMAIN,
    OPT_BLACKLISTED_TAGS,
    OPT_BUTTON_DEBOUNCE,
    OPT_HIDE_OEPL_CONTENT_TAGS,
    OPT_NFC_DEBOUNCE,
    SIGNAL_ENTRIES_CHANGED,
    SIGNAL_TAG_INTERACTION,
)
from .mesh import (
    MESH,
    Mesh,
    ap_write,
    guard_request,
    normalized,
    peer_address,
    valid_ap_mac,
)

if TYPE_CHECKING:
    from PIL.Image import Image

_LOGGER = logging.getLogger(__name__)

# How long to wait for the radio to report its version after a boot. It took
# a few seconds on a real Access Point.
RADIO_REPORT_ATTEMPTS = 6
RADIO_REPORT_INTERVAL = 5
AP_WRITE_PROBE_TIMEOUT = 5

type APConfigEntry = ConfigEntry[APCoordinator]

# Content modes still shown with OPT_HIDE_OEPL_CONTENT_TAGS on: the ones where
# the picture comes from Home Assistant, or from nothing yet.
_HA_CONTENT_MODES: frozenset[int] = frozenset(
    {ContentMode.NOT_CONFIGURED, ContentMode.STATIC_IMAGE, ContentMode.HOME_ASSISTANT}
)
# Displays built into an Access Point are always shown: they are part of it
# rather than tags someone set up. This Access Point's own is found by its MAC
# (see is_ap_display); a mesh peer's by the hardware types these displays use.
_AP_DISPLAY_HW_TYPES = range(0xE0, 0xF0)

# Wake-up reasons surfaced as event entity events. The firmware defines exactly
# two button reasons, so this is the complete set; the pre-4.0 integration
# advertised BUTTON1-10, which had no basis in the protocol.
_INTERACTION_WAKEUP_REASONS: dict[int, str] = {
    WakeupReason.GPIO: "gpio",
    WakeupReason.NFC: "nfc",
    WakeupReason.BUTTON1: "button1",
    WakeupReason.BUTTON2: "button2",
}


class APCoordinator(DataUpdateCoordinator[dict[str, Tag]]):
    """Push-driven coordinator for one Access Point.

    The AP pushes over a WebSocket, so there is no polling interval. py-oepl
    owns the connection, its reconnect loop and the tag cache; this class
    translates those callbacks into Home Assistant state.

    One coordinator per config entry, one config entry per AP. Mesh setups add
    an entry per AP. Registry ownership is independent of the current radio.
    """

    config_entry: APConfigEntry

    def __init__(self, hass: HomeAssistant, entry: APConfigEntry) -> None:
        """Set up the coordinator without contacting the AP."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {entry.data[CONF_HOST]}",
            config_entry=entry,
            update_interval=None,  # push-driven
        )
        # Set first, so a setup that fails part way can still be shut down.
        self._unsubs: list[Any] = []
        self.host: str = entry.data[CONF_HOST]
        # An entry made before 4.0 has no MAC yet; async_setup asks the AP.
        self.ap_mac: str = entry.data.get(CONF_AP_MAC, "")
        self.client = OEPLClient(
            self.host,
            session=async_create_clientsession(hass, middlewares=(guard_request,)),
        )

        self.ap_info: APInfo | None = None
        self.ap_config: APConfig | None = None
        self.ap_status: APStatus | None = None
        self.online = False
        self.mesh = hass.data.setdefault(MESH, Mesh(hass))
        self.mesh.pending.add(entry.entry_id)
        self._standby = False
        self._reloading = False
        self._session = 0

        # Only definitions the AP actually served. A miss is not remembered,
        # so the next lookup asks again rather than failing until a reload.
        self._tag_types: dict[int, TagType] = {}
        # Newly seen tags whose hardware type is still being fetched, by type.
        self._awaiting_type: dict[int, dict[str, Tag]] = {}
        # Last image we rendered for a tag, kept until the tag reports having
        # rendered something itself.
        self._previews: dict[str, bytes] = {}
        self._last_trigger: dict[tuple[str, str], datetime] = {}

    # ------------------------------------------------------------------
    # Options
    # ------------------------------------------------------------------

    @property
    def blacklisted_tags(self) -> set[str]:
        """MACs the user has chosen to hide, uppercased."""
        raw = self.config_entry.options.get(OPT_BLACKLISTED_TAGS, [])
        return {str(mac).upper() for mac in raw}

    def _hidden_by_content(self, tag: Tag) -> bool:
        """Whether the content filter leaves *tag* out.

        Follows the tag's content mode as the Access Point reports it, so a
        tag switched to Home Assistant on the Access Point appears, and one
        switched to Access Point content disappears.
        """
        return (
            bool(self.config_entry.options.get(OPT_HIDE_OEPL_CONTENT_TAGS, False))
            # A remote row alone cannot tell us what the managing AP displays.
            and tag.content_mode != ContentMode.REMOTE_AP
            and int(tag.content_mode) not in _HA_CONTENT_MODES
            and tag.hw_type not in _AP_DISPLAY_HW_TYPES
            and not self.is_ap_display(tag.mac)
        )

    def _debounce_for(self, trigger_type: str) -> timedelta:
        """Return the debounce window for a trigger type."""
        options = self.config_entry.options
        if trigger_type == "nfc":
            seconds = options.get(OPT_NFC_DEBOUNCE, DEFAULT_NFC_DEBOUNCE)
        else:
            seconds = options.get(OPT_BUTTON_DEBOUNCE, DEFAULT_BUTTON_DEBOUNCE)
        return timedelta(seconds=float(seconds))

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_setup(self) -> None:
        """Fetch initial state and open the WebSocket.

        Raises ConfigEntryNotReady if the AP cannot be reached, so Home
        Assistant retries with backoff rather than leaving a broken entry.
        """
        try:
            async with asyncio.timeout(30):
                self.ap_info = await self.client.get_sysinfo()
                identity = valid_ap_mac(await self.client.get_ap_mac())
                if not identity or (self.ap_mac and self.ap_mac != identity):
                    raise ConfigEntryError(
                        translation_domain=DOMAIN, translation_key="ap_identity_changed"
                    )
                if any(
                    sibling.entry_id != self.config_entry.entry_id
                    and sibling.data.get(CONF_AP_MAC) == identity
                    for sibling in self.hass.config_entries.async_entries(DOMAIN)
                ) or any(ap.ap_mac == identity for ap in self.mesh.members.values()):
                    raise ConfigEntryError(
                        translation_domain=DOMAIN, translation_key="ap_identity_changed"
                    )
                self.ap_mac = identity
                self.ap_config = await self.client.get_ap_config()
                tags = await self.client.get_tags()
                self.online = True
        except (OEPLError, TimeoutError) as err:
            # Keep registered entities available for a peer's reports even
            # when their original AP is offline during a cold start.
            if not self.ap_mac or not any(
                other.entry_id != self.config_entry.entry_id and CONF_HOST in other.data
                for other in self.hass.config_entries.async_entries(DOMAIN)
            ):
                raise ConfigEntryNotReady(
                    translation_domain=DOMAIN,
                    translation_key="ap_cannot_connect",
                    translation_placeholders={"host": self.host, "error": str(err)},
                ) from err
            tags = []
            self._standby = True

        if any(ap.ap_mac == self.ap_mac for ap in self.mesh.members.values()):
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="ap_identity_changed"
            )
        self.mesh.pending.discard(self.config_entry.entry_id)
        self.mesh.members[self.config_entry.entry_id] = self
        # A verified new session is the recovery boundary for the built-in
        # display, which never sends an RF check-in of its own.
        if self.online:
            self.mesh.blocked.pop(ap_display_mac(self.ap_mac), None)
        for raw in tags:
            if (tag := normalized(raw)) is not None:
                self.mesh.home(tag.mac, self)
                self.mesh.observe(self, tag, "get_db")
        # Before any platform builds an entity: tag devices link to the Access
        # Point through via_device_id, and resolving that raises if the parent
        # is not registered yet.
        self._async_register_ap_device()

        visible = self._visible_tags()
        # Entities read tag geometry and hardware names synchronously when
        # building device info, so the definitions have to be in hand first.
        self.data = visible
        await self._async_prefetch_tag_types(visible.values())
        self.async_set_updated_data(self._visible_tags())

        self._unsubs = [
            async_track_time_interval(
                self.hass,
                self._retry_offline,
                timedelta(seconds=60),
                cancel_on_shutdown=True,
            ),
            self.client.on_tag_update(self._handle_tag_update),
            self.client.on_ap_status(self._handle_ap_status),
            self.client.on_connection_change(self._handle_connection_change),
            self.client.on_ap_item(self._handle_ap_item),
            # A sibling entry loading or unloading changes which of us owns a
            # mesh tag, and that is not something the AP tells us about.
            async_dispatcher_connect(
                self.hass, SIGNAL_ENTRIES_CHANGED, self.async_reevaluate_ownership
            ),
            async_dispatcher_connect(
                self.hass, SIGNAL_ENTRIES_CHANGED, self.async_link_bluetooth_tags
            ),
        ]
        await self.client.connect()

    async def async_shutdown(self) -> None:
        """Close the WebSocket and drop callbacks."""
        self.online = False
        self.mesh.disconnect(self)
        self.mesh.members.pop(self.config_entry.entry_id, None)
        self.mesh.pending.discard(self.config_entry.entry_id)
        if not self.mesh.members and not self.mesh.pending:
            self.hass.data.pop(MESH, None)
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        await self.client.disconnect()
        await super().async_shutdown()

    # ------------------------------------------------------------------
    # Tag ownership (mesh)
    # ------------------------------------------------------------------

    def owns_tag(self, tag: Tag) -> bool:
        """The registry anchor never follows a roaming radio."""
        return self.mesh.home(tag.mac, self) == self.config_entry.entry_id

    def _shows(self, tag: Tag) -> bool:
        """Whether this entry exposes *tag*."""
        return (
            tag.mac not in self.blacklisted_tags
            and self.owns_tag(tag)
            and not self._hidden_by_content(tag)
        )

    def _visible_tags(self) -> dict[str, Tag]:
        """Retain a single entity set, even when peer databases overlap."""
        visible = {}
        for mac, rows in self.mesh.rows.items():
            if not rows or self.mesh.homes.get(mac) != self.config_entry.entry_id:
                continue
            tag = self._current_tag(mac)
            if self._shows(tag):
                visible[mac] = tag
        return visible

    def _current_tag(self, mac: str) -> Tag:
        rows = self.mesh.rows[mac]
        route = self.mesh.route(mac)
        if route.radio and route.report:
            tag = route.report.tag
            if route.content and route.content is not route.radio:
                owner = rows[route.content.config_entry.entry_id].tag
                return replace(
                    tag,
                    alias=owner.alias,
                    content_mode=owner.content_mode,
                    pending=owner.pending,
                    hash=owner.hash,
                    next_update=owner.next_update,
                    modecfgjson=owner.modecfgjson,
                )
            return tag
        # A snapshot can still describe a device without authorizing writes.
        return max(rows.values(), key=lambda row: row.tag.last_seen).tag

    @callback
    def async_reevaluate_ownership(self) -> None:
        """Refresh this entry's view after a sibling loaded or unloaded."""
        self.async_set_updated_data(self._visible_tags())

    @callback
    def async_link_bluetooth_tags(self) -> None:
        """Link the devices of tags that are also set up directly over Bluetooth.

        A tag running ATC firmware can be listed by this Access Point and also
        be an entry of its own. Home Assistant links devices of different
        config entries that share a connection, so the tag's device here gets
        the Bluetooth address its own entry has, for as long as that entry
        exists. Only matching an entry counts: the MAC the Access Point gives
        a tag does not say reliably whether it is a Bluetooth tag.
        """
        addresses = {
            entry.data[CONF_MAC_ADDRESS].upper()
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            if CONF_HOST not in entry.data and CONF_MAC_ADDRESS in entry.data
        }
        registry = dr.async_get(self.hass)
        entry_id = self.config_entry.entry_id
        for mac in self.data:
            device = registry.async_get_device_by_identifier(
                (DOMAIN, f"{entry_id}_{mac}"), entry_id
            )
            if device is None:
                continue
            linked = {c for c in device.connections if c[0] == dr.CONNECTION_BLUETOOTH}
            address = bluetooth_address(mac)
            wanted = (
                {(dr.CONNECTION_BLUETOOTH, address)} if address in addresses else set()
            )
            if linked != wanted:
                registry.async_update_device(
                    device.id, new_connections=(device.connections - linked) | wanted
                )

    # ------------------------------------------------------------------
    # WebSocket callbacks
    # ------------------------------------------------------------------

    @callback
    def _handle_tag_update(self, tag: Tag) -> None:
        """Handle a pushed tag update."""
        if not self.online or (clean := normalized(tag)) is None:
            return
        mac = clean.mac
        home_id = self.mesh.home(mac, self)
        home = self.mesh.members.get(home_id)
        changed = self.mesh.observe(self, clean, "client")
        if home is None or home.data is None:
            return
        if not changed:
            home.async_update_listeners()
            return
        home._apply_report(home._current_tag(mac))

    @callback
    def _apply_report(self, tag: Tag) -> None:
        """Apply one consolidated update to the original registry entry."""
        if not self._shows(tag):
            self.data.pop(tag.mac, None)
            self.async_update_listeners()
            return

        previous = self.data.get(tag.mac)
        if previous is None and tag.hw_type not in self._tag_types:
            # Entities read the definition when they are built, so a tag of a
            # type not seen before waits for it rather than appearing without.
            waiting = self._awaiting_type.setdefault(tag.hw_type, {})
            fetching = bool(waiting)
            # Queued before the fetch starts: tasks start eagerly, and one
            # answered from cache would otherwise finish without this tag.
            waiting[tag.mac] = tag
            if not fetching:
                self.config_entry.async_create_background_task(
                    self.hass,
                    self._async_admit_new_type(tag.hw_type),
                    f"{DOMAIN} tag type 0x{tag.hw_type:02X}",
                )
            return

        self._async_apply_tag_update(tag, previous)

    async def _async_admit_new_type(self, hw_type: int) -> None:
        """Fetch a new hardware type, then let in the tags waiting on it.

        They are let in whether or not the fetch succeeded: a tag without a
        definition still reports, and drawing to it asks the AP again.
        """
        mac = next(iter(self._awaiting_type[hw_type]))
        await self._type_source(mac).async_get_tag_type(hw_type)
        for mac in self._awaiting_type.pop(hw_type, {}):
            tag = self._current_tag(mac)
            if tag.hw_type == hw_type and self._shows(tag):
                self._async_apply_tag_update(tag, self.data.get(tag.mac))

    @callback
    def _async_apply_tag_update(self, tag: Tag, previous: Tag | None) -> None:
        """Store a tag update and act on what changed."""
        self.data[tag.mac] = tag

        if previous is None:
            _LOGGER.debug("Discovered tag %s", tag.mac)

        if previous is not None and previous.hash != tag.hash:
            self._async_clear_preview(tag.mac)

        # The display is named after the part it is, and a child device has
        # no firmware version of its own.
        if (
            previous is not None
            and (
                previous.alias != tag.alias
                or previous.firmware_version != tag.firmware_version
            )
            and not self.is_ap_display(tag.mac)
        ):
            self._async_sync_device(tag)

        if (
            previous is None
            or previous.last_seen < tag.last_seen
            or previous.wakeup_reason != tag.wakeup_reason
        ) and self.mesh.route(tag.mac).radio:
            self._async_fire_trigger_event(tag)
        self.async_update_listeners()

    @callback
    def _handle_ap_status(self, status: APStatus) -> None:
        """Handle a pushed AP status message."""
        self.ap_status = status
        self.async_update_listeners()

    @callback
    def _handle_connection_change(self, connected: bool) -> None:
        """Handle the WebSocket connecting or dropping."""
        if not connected:
            self._session += 1
        if connected == self.online:
            return
        if connected:
            # A socket may now point at another AP after DHCP reassignment.
            if not self._reloading:
                self._reloading = True
                self.hass.async_create_task(self._async_verify_reconnect())
            return
        self.online = False
        self.mesh.disconnect(self)
        _LOGGER.warning("Lost connection to AP at %s", self.host)
        for member in self.mesh.members.values():
            if member.data is not None:
                member.async_update_listeners()

    @callback
    def _retry_offline(self, _now: datetime) -> None:
        """Retry a failed HTTP verification even if the socket stayed open."""
        if not self.online and self.client.connected:
            self._handle_connection_change(True)

    async def _async_verify_reconnect(self) -> None:
        """Verify identity and refresh the snapshot before resuming the session."""
        session = self._session
        try:
            async with asyncio.timeout(30):
                identity = valid_ap_mac(await self.client.get_ap_mac())
                if identity != self.ap_mac:
                    _LOGGER.warning("Unexpected AP identity after reconnect")
                    return
                tags = await self.client.get_tags()
                if (
                    session != self._session
                    or self.mesh.members.get(self.config_entry.entry_id) is not self
                ):
                    return
                if self._standby:
                    # Check all required endpoints before requesting a reload.
                    # A socket-only recovery must not trigger a reload loop.
                    await self.client.get_sysinfo()
                    await self.client.get_ap_config()
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(
                            self.config_entry.entry_id
                        )
                    )
                    return
                self.online = True
                self.mesh.blocked.pop(ap_display_mac(self.ap_mac), None)
                for tag in tags:
                    self._handle_tag_update(tag)
                self.config_entry.async_create_background_task(
                    self.hass, self._async_refresh_ap_info_after_boot(), "oepl_ap_info"
                )
                for member in self.mesh.members.values():
                    if member.data is not None:
                        member.async_update_listeners()
        except OEPLError, TimeoutError:
            _LOGGER.warning("Could not verify reconnected AP at %s", self.host)
        finally:
            self._reloading = False

    @callback
    def _handle_ap_item(self, item: Any) -> None:
        """Handle a peer AP announcement by raising a discovery flow."""
        ip = getattr(item, "ip", "")
        if (
            not self.online
            or not ip
            or ip == self.host
            or not peer_address(self.host, ip)
        ):
            return
        if any(
            entry.data.get(CONF_HOST) == ip
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        ):
            return
        self.hass.async_create_task(
            self.hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "integration_discovery"},
                data={CONF_HOST: ip, "alias": getattr(item, "alias", "")},
            )
        )

    # ------------------------------------------------------------------
    # Access Point configuration
    # ------------------------------------------------------------------

    @property
    def session_id(self) -> int:
        """Generation of the current socket connection."""
        return self._session

    async def async_verify_ap_write(self) -> None:
        """Verify the current endpoint before any AP-specific write."""
        session = self._session
        if not self.ap_write_current(session):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="ap_identity_changed"
            )
        try:
            async with asyncio.timeout(AP_WRITE_PROBE_TIMEOUT):
                identity = valid_ap_mac(await self.client.get_ap_mac())
        except (OEPLError, TimeoutError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ap_command_failed",
                translation_placeholders={
                    "error": str(err) or "identity check timed out"
                },
            ) from err
        if identity != self.ap_mac or not self.ap_write_current(session):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="ap_identity_changed"
            )

    def ap_write_current(self, session: int) -> bool:
        """Reject unloaded, offline or replaced coordinators and lost sessions."""
        return bool(
            self.ap_mac
            and self.online
            and self.client.connected
            and self._session == session
            and self.mesh.members.get(self.config_entry.entry_id) is self
        )

    async def async_set_ap_config_item(self, key: str, value: str | int | bool) -> None:
        """Change one Access Point setting and refresh the cached config."""
        try:
            async with ap_write(self):
                await self.client.set_ap_config_item(key, value)
            self.ap_config = await self.client.get_ap_config()
        except OEPLError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ap_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.async_update_listeners()

    async def async_send_tag_command(self, mac: str, command: TagCommand) -> None:
        """Send a command to a tag, surfacing failures to the user."""
        try:
            if command is TagCommand.PURGE:
                raise HomeAssistantError("Bulk purge is not a tag command")
            content = command in {TagCommand.REFRESH, TagCommand.CLEAR, TagCommand.DEL}
            async with self.mesh.target(self, mac, content=content) as target:
                await target.client.send_tag_cmd(mac, command)
        except OEPLError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="tag_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    @callback
    def async_set_preview(self, mac: str, image: bytes) -> None:
        """Remember an image we rendered, and show it straight away.

        A tag takes a while to check in and render, and a dry run never sends
        anything at all, so without this the image entity would show a stale
        picture or nothing.
        """
        self._previews[mac] = image
        self.async_update_listeners()

    @callback
    def preview(self, mac: str) -> bytes | None:
        """Return the last image we rendered for *mac*, if it still applies."""
        return self._previews.get(mac)

    @callback
    def _async_clear_preview(self, mac: str) -> None:
        """Drop a preview once the tag has rendered something itself."""
        self._previews.pop(mac, None)

    async def async_upload_image(
        self,
        mac: str,
        image: Image,
        *,
        ttl: int = 0,
        preload_type: int = 0,
        preload_lut: int = 0,
        lut: LUT | None = None,
    ) -> None:
        """Render *image*, already dithered, on a tag.

        The Access Point is told not to dither again, so it gives each pixel
        the ink of its colour exactly.

        This goes through the tag handle rather than the client's own
        ``upload_image``, because the handle checks the image against the tag
        type's native resolution first. The Access Point does no scaling, so a
        mismatched image renders as noise rather than failing -- an exception
        here is much easier to diagnose than a garbled tag.

        Rotation is deliberately absent. The Access Point persists whatever
        ``rotate`` it is sent onto the tag's record (``web.cpp`` assigns it to
        ``taginfo->rotate``), so sending it per upload would rewrite the tag's
        configuration. Callers rotate the image themselves instead.
        """
        try:
            async with self.mesh.target(self, mac, content=True) as target:
                await target.client.tag(mac).upload_image(
                    image,
                    fit="strict",
                    ttl=ttl,
                    preload_type=preload_type,
                    preload_lut=preload_lut,
                    lut=lut,
                    dither_mode=DitherMode.NONE,
                    dither=0,
                    content_mode=ContentMode.HOME_ASSISTANT,
                )
        except ValueError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="image_size_mismatch",
                translation_placeholders={"mac": mac, "error": str(err)},
            ) from err
        except OEPLError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="tag_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def async_set_led(self, mac: str, pattern: LEDPattern) -> None:
        """Flash a tag's LED."""
        try:
            async with self.mesh.target(self, mac) as target:
                await target.client.set_led(mac, pattern)
        except (OEPLError, ValueError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="tag_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def async_reboot_ap(self, *, tags: tuple[str, ...] = ()) -> None:
        """Reboot the Access Point."""
        try:
            async with ap_write(self, tags=tags):
                await self.client.reboot_ap()
        except OEPLError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ap_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def async_refresh_ap_info(self) -> None:
        """Re-read what the Access Point reports about its hardware and firmware.

        Its firmware version changes with an update, and its radio's with a
        radio update, which does not reboot it.
        """
        try:
            self.ap_info = await self.client.get_sysinfo()
        except OEPLError as err:
            _LOGGER.warning("Could not refresh AP info: %s", err)
            return
        # Carries the firmware version onto the device.
        self._async_register_ap_device()
        self.async_update_listeners()

    async def _async_refresh_ap_info_after_boot(self) -> None:
        """Re-read the Access Point's info once its radio has reported in.

        Straight after a boot the Access Point is reachable before its radio
        has told it its version, and reports 0 until then.
        """
        for _ in range(RADIO_REPORT_ATTEMPTS):
            await self.async_refresh_ap_info()
            info = self.ap_info
            if info is None or info.radio_chip is None or info.radio_version:
                return
            await asyncio.sleep(RADIO_REPORT_INTERVAL)

    async def async_refresh_ap_config(self) -> None:
        """Re-read the Access Point configuration."""
        try:
            self.ap_config = await self.client.get_ap_config()
        except OEPLError as err:
            _LOGGER.warning("Could not refresh AP config: %s", err)
            return
        self.async_update_listeners()

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    @callback
    def _async_fire_trigger_event(self, tag: Tag) -> None:
        """Fire a bus event for button/NFC/GPIO wake-ups, debounced.

        The AP resends the same wake-up reason on repeated check-ins, so
        without debouncing a single button press can fire several times.
        """
        trigger_type = _INTERACTION_WAKEUP_REASONS.get(tag.wakeup_reason)
        if trigger_type is None:
            return

        key = (tag.mac, trigger_type)
        now = dt_util.utcnow()
        last = self._last_trigger.get(key)
        if last is not None and now - last < self._debounce_for(trigger_type):
            return
        self._last_trigger[key] = now

        # A speculative entity only exists disabled until something proves the
        # hardware is really there, so enable it before dispatching.
        self._async_enable_speculative_entity(tag.mac, trigger_type)
        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_TAG_INTERACTION}_{self.config_entry.entry_id}_{tag.mac}",
            trigger_type,
        )

    @callback
    def _async_enable_speculative_entity(self, mac: str, event_type: str) -> None:
        """Enable a disabled event entity once it fires for real.

        Button and GPIO entities are created disabled, because a tag type
        declaring button support describes the model rather than the unit in
        hand. A real event proves the hardware is there.

        Only entities this integration disabled are touched, so a user who
        deliberately turned one off is never overridden. This mirrors the
        precedent in Home Assistant's own device_tracker component.
        """
        entry = self.config_entry
        if entry.pref_disable_new_entities:
            return

        key = "button" if event_type.startswith("button") else event_type
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "event", DOMAIN, f"{entry.entry_id}_{mac}_{key}"
        )
        if entity_id is None:
            return

        record = registry.async_get(entity_id)
        if (
            record is None
            or record.disabled_by is not er.RegistryEntryDisabler.INTEGRATION
        ):
            return

        _LOGGER.debug("Enabling %s after a real %s event", entity_id, event_type)
        registry.async_update_entity(entity_id, disabled_by=None)

    @property
    def ap_name(self) -> str:
        """What to call the Access Point.

        Its alias when it has one, otherwise the name it gives itself on the
        network -- py-oepl derives that from the MAC the way the firmware
        does. Deliberately not the address: that changes under DHCP, and a
        device named after one would be wrong the moment it moved.
        """
        alias = self.ap_config.alias if self.ap_config else ""
        return alias or build_hostname(self.ap_mac) or "OpenEPaperLink"

    @callback
    def _async_register_ap_device(self) -> None:
        """Register the Access Point's own device.

        Done here rather than left to whichever entity is built first, because
        tag devices resolve it as their via_device parent and that lookup
        raises when the parent is missing.
        """
        entry = self.config_entry
        dr.async_get(self.hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{entry.entry_id}_ap")},
            connections={(dr.CONNECTION_NETWORK_MAC, self.ap_mac)},
            name=self.ap_name,
            manufacturer="OpenEPaperLink",
            model=self.ap_info.env if self.ap_info else None,
            sw_version=self.ap_info.build_version if self.ap_info else None,
            configuration_url=f"http://{self.host}",
        )

    @callback
    def _async_sync_device(self, tag: Tag) -> None:
        """Mirror a tag's alias and firmware version into the device registry.

        Its firmware changes when it updates, and its alias whenever the
        Access Point's web interface renames it.
        """
        registry = dr.async_get(self.hass)
        # Identifiers are only unique within a config entry, so the lookup is
        # scoped to this one; the unscoped form resolves ambiguously.
        device = registry.async_get_device_by_identifier(
            (DOMAIN, f"{self.config_entry.entry_id}_{tag.mac}"),
            self.config_entry.entry_id,
        )
        if device is not None:
            registry.async_update_device(
                device.id,
                name=tag.alias or tag.mac,
                sw_version=format_tag_firmware_version(tag.firmware_version),
            )

    # ------------------------------------------------------------------
    # Tag types
    # ------------------------------------------------------------------

    async def async_get_tag_type(self, hw_type: int) -> TagType | None:
        """Return the tag type definition for *hw_type*.

        Served by the AP itself. The AP reads the same file to render to a tag
        at all, so a miss means a genuine fault rather than a coverage gap.
        """
        if (tag_type := self._tag_types.get(hw_type)) is not None:
            return tag_type
        if not self.online:
            return None
        try:
            tag_type = await self.client.get_tag_type(hw_type)
        except OEPLError as err:
            _LOGGER.warning("Could not load tag type 0x%02X: %s", hw_type, err)
            return None
        if tag_type is None:
            _LOGGER.warning("AP has no tag type definition for 0x%02X", hw_type)
            return None
        self._tag_types[hw_type] = tag_type
        return tag_type

    def _type_source(self, mac: str) -> APCoordinator:
        """Use the definitions on the AP that will receive the image."""
        route = self.mesh.route(mac)
        return route.content or route.radio or self

    async def async_tag_type(self, mac: str) -> TagType | None:
        """Return the tag type for *mac*, asking the AP if it is not cached."""
        tag = self.data.get(mac)
        return (
            await self._type_source(mac).async_get_tag_type(tag.hw_type)
            if tag
            else None
        )

    async def _async_prefetch_tag_types(self, tags: Iterable[Tag]) -> None:
        """Load the tag type for every distinct hardware type in *tags*."""
        sources = {(self._type_source(tag.mac), tag.hw_type) for tag in tags}
        for source, hw_type in sources:
            await source.async_get_tag_type(hw_type)

    @callback
    def tag_type(self, mac: str) -> TagType | None:
        """Return the cached tag type for *mac*, without fetching."""
        tag = self.data.get(mac)
        return self._type_source(mac)._tag_types.get(tag.hw_type) if tag else None

    @callback
    def is_ap_display(self, mac: str) -> bool:
        """Whether *mac* is this Access Point's own built-in display.

        The display is listed as a tag, but has no battery, radio link or
        sensors to report.
        """
        return mac.upper() == ap_display_mac(self.ap_mac)

    def tag_manufacturer(self, mac: str) -> str:
        """Who made *mac*'s hardware, guessed from its type, else OpenEPaperLink.

        Tag type definitions do not say; py-oepl recognises the names that give
        it away.
        """
        tag_type = self.tag_type(mac)
        return (tag_type.manufacturer if tag_type else None) or "OpenEPaperLink"

    def tag_type_name(self, mac: str) -> str | None:
        """Return the hardware name for *mac*, for the device registry."""
        tag_type = self.tag_type(mac)
        return tag_type.name if tag_type else None


# Releases come every few weeks, so once a day is plenty, and GitHub allows 60
# unauthenticated API requests an hour per address, shared with the network.
RELEASE_CHECK_INTERVAL = timedelta(days=1)


@dataclass(frozen=True)
class AvailableFirmware:
    """The newest firmware release for an Access Point."""

    release: Release | None
    # The radio firmware version that release carries for this board.
    radio_version: int | None
    # The newest firmware for each tag, by MAC; None where there is none.
    tags: dict[str, TagFirmware | None] = field(default_factory=dict)


class ReleaseCoordinator(DataUpdateCoordinator[AvailableFirmware]):
    """Checks GitHub for firmware releases for one Access Point.

    The Access Point decides nothing about updates itself: its own update
    page asks GitHub, for the repository and build it is configured with,
    and py-oepl does the same.
    """

    config_entry: APConfigEntry

    def __init__(self, hass: HomeAssistant, ap: APCoordinator) -> None:
        """Set up the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {ap.host} releases",
            config_entry=ap.config_entry,
            update_interval=RELEASE_CHECK_INTERVAL,
        )
        self.ap = ap

    @property
    def repo(self) -> str:
        """The repository the Access Point takes its updates from."""
        config = self.ap.ap_config
        return (config.repo if config else "") or DEFAULT_REPO

    @property
    def env(self) -> str:
        """The build the Access Point is configured to update to."""
        config, info = self.ap.ap_config, self.ap.ap_info
        return (config.env if config else "") or (info.env if info else "")

    async def _async_update_data(self) -> AvailableFirmware:
        """Find the newest release for this Access Point's build."""
        updates = self.ap.client.updates
        try:
            release = await updates.latest_release(self.env, self.repo)
            chip = self.ap.ap_info.radio_chip if self.ap.ap_info else None
            radio_version = (
                await updates.radio_version(release, chip)
                if release is not None and chip is not None
                else None
            )
            tags = {
                mac: await updates.tag_firmware(tag, self.repo)
                for mac, tag in self.ap.data.items()
                if not self.ap.is_ap_display(mac)
            }
        except OEPLError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="release_check_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        return AvailableFirmware(release, radio_version, tags)
