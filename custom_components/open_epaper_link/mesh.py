"""Join independent AP reports without treating replicated rows as local links."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from ipaddress import IPv4Address, IPv4Network
from typing import TYPE_CHECKING

from aiohttp import ClientHandlerType, ClientRequest, ClientResponse
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey
from oepl import ContentMode, OEPLError, Tag
from yarl import URL

from .const import CONF_HOST, DOMAIN

if TYPE_CHECKING:
    from .coordinator import APCoordinator

MESH: HassKey[Mesh] = HassKey(f"{DOMAIN}_mesh")
# The AP stores its DB across restarts. Age it by the RF timestamp, never by
# the time a WebSocket notification or a REST response happened to arrive.
GRACE = 600
MAX_AGE = 3600
PROBE_TIMEOUT = 5
WRITE_TIMEOUT = 30

# Middleware is scoped to the current tag operation, including any requests
# that py-oepl issues internally after fetching a definition or staging OTA.
_WRITE_GUARD: ContextVar[Callable[[ClientRequest], None] | None] = ContextVar(
    "oepl_write_guard", default=None
)


# AP firmware installs can stage several files, interleaved with slow external
# downloads. Check the original session and identity before each local write.
_AP_GUARD: ContextVar[Callable[[ClientRequest], Awaitable[None]] | None] = ContextVar(
    "oepl_ap_write_guard", default=None
)


async def guard_request(
    request: ClientRequest, handler: ClientHandlerType
) -> ClientResponse:
    """Check at the transport boundary, including the library's multipart retries."""
    guard = _WRITE_GUARD.get()
    if guard is not None and (
        request.method not in {"GET", "HEAD"} or request.url.path == "/led_flash"
    ):
        guard(request)
    ap_guard = _AP_GUARD.get()
    mutation = request.method not in {"GET", "HEAD"}
    if ap_guard and mutation:
        await ap_guard(request)
    response = await handler(request)
    if 300 <= response.status < 400 and (
        guard or (ap_guard and mutation) or request.url.path == "/get_wifi_config"
    ):
        response.release()
        raise OEPLError("Refusing a redirected AP or tag operation")
    return response


@asynccontextmanager
async def ap_write(
    ap: APCoordinator, *, firmware: bool = False, tags: tuple[str, ...] = ()
) -> AsyncIterator[None]:
    """Bind the entire operation to a single verified AP session."""
    session = ap.session_id
    origin = URL(f"http://{ap.host}").origin()

    def check() -> None:
        if not ap.ap_write_current(session) or any(
            ap.mesh.route(mac).radio is not ap for mac in tags
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="ap_identity_changed"
            )

    async def guard(request: ClientRequest) -> None:
        if request.url.origin() != origin:
            raise HomeAssistantError("Refusing a write to another AP")
        check()
        if firmware:
            await ap.async_verify_ap_write()
            check()

    await ap.async_verify_ap_write()
    check()
    token = _AP_GUARD.set(guard)
    try:
        yield
    finally:
        _AP_GUARD.reset(token)


def valid_ap_mac(value: object) -> str | None:
    """Return a canonical hardware address, excluding placeholder addresses."""
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[0-9a-fA-F]{12}|(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}|"
        r"(?:[0-9a-fA-F]{2}-){5}[0-9a-fA-F]{2}|"
        r"[0-9a-fA-F]{4}\.[0-9a-fA-F]{4}\.[0-9a-fA-F]{4})",
        value,
    ):
        return None
    compact = re.sub(r"[:.\-]", "", value).lower()
    if compact in ("000000000000", "ffffffffffff"):
        return None
    return dr.format_mac(compact)


def peer_address(host: str, candidate: str) -> bool:
    """Restrict automatic peer probes to unicast neighbours on a private LAN."""
    try:
        network = IPv4Network(f"{host}/24", strict=False)
        address = IPv4Address(candidate)
    except ValueError:
        return False
    return (
        address in network
        and address not in (network.network_address, network.broadcast_address)
        and any(
            address in IPv4Network(net)
            for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        )
    )


def normalized(tag: Tag) -> Tag | None:
    """Use one identifier for every casing of a valid EUI-64."""
    if not isinstance(tag.mac, str) or not re.fullmatch("[0-9a-fA-F]{16}", tag.mac):
        return None
    return tag if tag.mac == tag.mac.upper() else replace(tag, mac=tag.mac.upper())


@dataclass(frozen=True)
class Report:
    """A check-in as seen by one specific AP session."""

    ap: APCoordinator
    tag: Tag
    source: str
    session: int

    @property
    def expires(self) -> int:
        """Allow the firmware's check-in grace period, with an absolute cap."""
        seen = self.tag.last_seen
        return min(seen + MAX_AGE, max(seen, self.tag.next_checkin) + GRACE)

    @property
    def radio(self) -> str | None:
        """Only explicit local or mirrored wire records provide evidence."""
        tag = self.tag
        external = tag.raw.get("isexternal")
        if type(external) not in (bool, int) or external not in (0, 1):
            return None
        if type(tag.raw.get("lastseen")) is not int:
            return None
        if not isinstance(tag.ap_ip, str) or "apip" not in tag.raw:
            return None
        if not tag.is_external:
            return self.ap.host if tag.ap_ip in ("0.0.0.0", self.ap.host) else None
        if tag.ap_ip and tag.ap_ip not in ("0.0.0.0", self.ap.host):
            return tag.ap_ip
        return None


@dataclass(frozen=True)
class Route:
    """A missing destination is intentional. Never fall back to another AP."""

    status: str
    report: Report | None = None
    content: APCoordinator | None = None

    @property
    def radio(self) -> APCoordinator | None:
        """The AP that actually saw the tag."""
        return self.report.ap if self.status == "fresh" and self.report else None


class Mesh:
    """One HA-instance-local view, independent of which AP started first."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.members: dict[str, APCoordinator] = {}
        self.pending: set[str] = set()
        self.homes: dict[str, str] = {}
        self.rows: dict[str, dict[str, Report]] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.blocked: dict[str, int] = {}

    def home(self, mac: str, first: APCoordinator) -> str:
        """Keep the original registry entry through roaming, reload and restart."""
        if mac in self.homes and self.homes[mac] in self.members:
            return self.homes[mac]
        entries = [
            entry
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            if CONF_HOST in entry.data
        ]
        if self.homes.get(mac) not in {entry.entry_id for entry in entries}:
            registry = dr.async_get(self.hass)
            # A sibling may still be waiting for migration or a network retry.
            # Read its identifiers as they are, without changing its registry.
            owners = [
                entry.entry_id
                for entry in entries
                if any(
                    domain == DOMAIN
                    and value.removeprefix(f"{entry.entry_id}_").upper() == mac
                    for device in dr.async_entries_for_config_entry(
                        registry, entry.entry_id
                    )
                    for domain, value in device.identifiers
                )
            ]
            self.homes[mac] = owners[0] if owners else first.config_entry.entry_id
        return self.homes[mac]

    def observe(self, ap: APCoordinator, tag: Tag, source: str) -> bool:
        """Record one source. Old packets cannot move a tag or replay events."""
        rows = self.rows.setdefault(tag.mac, {})
        key = ap.config_entry.entry_id
        previous = rows.get(key)
        now = int(dt_util.utcnow().timestamp())
        if ap.is_ap_display(tag.mac) and not tag.is_external:
            rows[key] = Report(ap, tag, source, ap.session_id)
            return True
        if tag.last_seen <= 0 or tag.last_seen > now:
            # Keep the device visible for diagnosis, never use a bogus
            # timestamp as the high-water mark for a valid check-in.
            if not previous:
                rows[key] = Report(ap, replace(tag, last_seen=0), source, ap.session_id)
            self.invalidate(tag.mac)
            return previous is None
        if previous and tag.last_seen < previous.tag.last_seen:
            return False
        new = Report(ap, tag, source, ap.session_id)
        if (
            previous
            and previous.tag.last_seen > 0
            and tag.last_seen == previous.tag.last_seen
        ):
            if (
                previous.radio != new.radio
                or previous.tag.is_external != new.tag.is_external
            ):
                self.invalidate(tag.mac)
            if (
                previous.tag == tag
                and previous.ap is ap
                and previous.session == ap.session_id
            ):
                return False
        rows[key] = new
        return True

    def invalidate(self, mac: str) -> None:
        """An uncertain write or lost session requires a newer RF check-in."""
        self.blocked[mac] = max(
            (row.tag.last_seen for row in self.rows.get(mac, {}).values()), default=0
        )

    def route(self, mac: str) -> Route:
        """Require one fresh local claim corroborated by any newer replicas."""
        rows = list(self.rows.get(mac, {}).values())
        if not rows:
            return Route("unknown")
        # Built-in displays have no radio check-in. Require the device whose
        # own verified hardware MAC deterministically identifies this panel.
        for row in rows:
            if row.ap.is_ap_display(mac) and not row.tag.is_external:
                if self._active(row) and mac not in row.ap.blacklisted_tags:
                    if mac in self.blocked:
                        return Route("unconfirmed", row)
                    return Route("fresh", row, row.ap)
                return Route("offline", row)
        latest = max(row.tag.last_seen for row in rows)
        # A replicated row can be timestamped slightly *after* the RF packet.
        # It can veto an old destination but cannot grant or extend a route.
        local = [row for row in rows if not row.tag.is_external]
        if not local:
            return Route("unconfirmed", max(rows, key=lambda row: row.tag.last_seen))
        chosen = max(local, key=lambda row: row.tag.last_seen)
        seen = chosen.tag.last_seen
        claims = [row for row in rows if row.tag.last_seen >= seen]
        if seen <= 0:
            return Route("unknown", chosen)
        if not chosen.radio or any(row.radio != chosen.radio for row in claims):
            return Route("conflict", chosen)
        if sum(not row.tag.is_external for row in claims) != 1:
            return Route("conflict", chosen)
        now = int(dt_util.utcnow().timestamp())
        if now < latest or now >= chosen.expires:
            return Route("stale", chosen)
        if not self._active(chosen):
            return Route("offline", chosen)
        if seen <= self.blocked.get(mac, -1):
            return Route("unconfirmed", chosen)
        if mac in chosen.ap.blacklisted_tags:
            return Route("ignored", chosen)
        owners = [
            row
            for row in claims
            if row.tag.content_mode != ContentMode.REMOTE_AP
            and not row.tag.content_mode.name.startswith("UNKNOWN_")
            and type(row.tag.raw.get("contentMode")) is int
        ]
        content = None
        if len(owners) == 1:
            owner = owners[0]
            if (
                self._active(owner)
                and now < owner.expires
                and mac not in owner.ap.blacklisted_tags
            ):
                content = owner.ap
        return Route("fresh", chosen, content)

    def _active(self, report: Report) -> bool:
        """A reconnected AP must have reported this tag in the new session."""
        ap = report.ap
        return (
            self.members.get(ap.config_entry.entry_id) is ap
            and ap.online
            and report.session == ap.session_id
        )

    def disconnect(self, ap: APCoordinator) -> None:
        """Retain the high-water mark to prevent fallback to an older hub."""
        for mac, rows in self.rows.items():
            row = rows.get(ap.config_entry.entry_id)
            if (
                row
                and row.ap is ap
                and not row.tag.is_external
                and all(
                    other.tag.is_external or other.tag.last_seen <= row.tag.last_seen
                    for other in rows.values()
                )
            ):
                self.invalidate(mac)

    def _error(self, mac: str, reason: str) -> HomeAssistantError:
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="unsafe_tag_route",
            translation_placeholders={"mac": mac, "reason": reason},
        )

    async def _verify(self, ap: APCoordinator, mac: str) -> None:
        """Bound reads, retry once, and never retry an ambiguous POST."""
        for attempt in range(2):
            try:
                async with asyncio.timeout(PROBE_TIMEOUT):
                    identity = valid_ap_mac(await ap.client.get_ap_mac())
                    if identity != ap.ap_mac:
                        raise self._error(mac, "identity")
                    tag = await ap.client.get_tag(mac)
                break
            except (TimeoutError, OEPLError) as exc:
                if attempt:
                    raise self._error(mac, "unreachable") from exc
        current = normalized(tag) if tag else None
        if current is None or current.mac != mac:
            raise self._error(mac, "missing")
        # get_tag also fires the client's callback. Compare the returned record
        # itself so a stale read cannot authorize a write via a newer cache.
        self.observe(ap, current, "get_db")
        stored = self.rows[mac].get(ap.config_entry.entry_id)
        if not stored or stored.tag != current:
            raise self._error(mac, "inconsistent")

    @asynccontextmanager
    async def target(
        self,
        home: APCoordinator,
        mac: str,
        *,
        content: bool = False,
        firmware: bool = False,
    ) -> AsyncIterator[APCoordinator]:
        """Serialize per tag and revalidate after queueing and before sending."""
        async with self.locks.setdefault(mac, asyncio.Lock()):
            if (
                self.members.get(home.config_entry.entry_id) is not home
                or self.homes.get(mac) != home.config_entry.entry_id
                or mac not in home.data
            ):
                raise self._error(mac, "inactive")
            route = self.route(mac)
            radio = route.radio
            target = route.content if content else radio
            if firmware and (not route.content or route.content is not radio):
                raise self._error(mac, "firmware_owner")
            if not radio or not target:
                raise self._error(mac, route.status if not radio else "content")
            writing = False
            try:
                if target is not radio:
                    await self._verify(target, mac)
                await self._verify(radio, mac)
                after = self.route(mac)
                if (
                    after.radio is not radio
                    or ((content or firmware) and after.content is not target)
                    or self.members.get(home.config_entry.entry_id) is not home
                    or mac not in home.data
                ):
                    raise self._error(mac, "changed")
                sent: set[str] = set()

                def check_request(request: ClientRequest) -> None:
                    current = self.route(mac)
                    if (
                        request.url.origin() != URL(f"http://{target.host}").origin()
                        or request.url.path in sent
                        or current.radio is not radio
                        or ((content or firmware) and current.content is not target)
                        or self.members.get(home.config_entry.entry_id) is not home
                        or mac not in home.data
                    ):
                        raise self._error(mac, "changed_or_repeated")
                    sent.add(request.url.path)

                token = _WRITE_GUARD.set(check_request)
                try:
                    async with asyncio.timeout(900 if firmware else WRITE_TIMEOUT):
                        writing = True
                        yield target
                finally:
                    _WRITE_GUARD.reset(token)
            except (asyncio.CancelledError, Exception) as err:
                # A cancelled POST may already be on the wire. A failed
                # read of the previous radio must not poison a newer route.
                if writing or (
                    not isinstance(err, asyncio.CancelledError)
                    and self.route(mac).radio is radio
                ):
                    self.invalidate(mac)
                    home.async_update_listeners()
                if isinstance(err, TimeoutError):
                    raise self._error(mac, "timeout") from err
                raise
