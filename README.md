# OpenEPaperLink for Home Assistant · multi-AP fork

[Latest fork release](https://github.com/DrBlokmeister/Home_Assistant_Integration/releases/latest) · [Compatibility runs](https://github.com/DrBlokmeister/Home_Assistant_Integration/actions/workflows/upstream-release.yml) · [Official integration](https://github.com/OpenEPaperLink/Home_Assistant_Integration)

This independent fork builds on the official OpenEPaperLink integration under its [Apache 2.0 license](LICENSE). It keeps one set of tag entities when a label moves between access points (APs). A **Connected AP** sensor reports the last confirmed radio and explains why a command is blocked. The existing `open_epaper_link` domain and action names are retained.

The [upstream pin](scripts/upstream_state.json) records the exact official release. Fork versions append a numeric revision to that version. For example, `4.0.4.1` is revision 1 of official `4.0.4`. The current test matrix covers HA Core 2026.11.0 and 2026.12.2 with synthetic APs. Physical radio behavior and migration between Marketplace sources need separate validation.

## Draw charts from your own data

[Beta 4.0.4.3b2](https://github.com/DrBlokmeister/Home_Assistant_Integration/releases/tag/4.0.4.3b2) adds a single `chart` element to `open_epaper_link.drawcustom`. Use a list of Y values for equally spaced bars.

```yaml
- type: chart
  data: [8, 13, 6, 16, 11, 4, 9]
  labels: [Mon, Tue, Wed, Thu, Fri, Sat, Sun]
  highlight: 3
```

For a line, supply the measurement positions as X values. Unequal distances are preserved.

```yaml
- type: chart
  kind: line
  data:
    x: [0, 1, 3, 7, 12, 20, 30]
    y: [83, 74, 63, 51, 43, 36, 32]
```

![Weekday bars](docs/drawcustom/chart-orders.png) ![Irregular measurements](docs/drawcustom/chart-cooling.png)

The [chart guide](docs/drawcustom/bar_chart.md) covers X/Y pairs, numeric bar placement and Jinja lists. Existing `bar_chart`, `barchart`, `diagram` and recorder-backed `plot` calls still work.

### Before and after · electricity prices

The [worked example](docs/drawcustom/large_price_example.md) replaces 96 individually positioned bars with one chart. The [103-line preview package](docs/drawcustom/large_price_example.yaml) includes daily and noon-to-noon views, automatic scaling and five text labels.

| Before · 1,037 lines and 124 elements | After · 103 lines and 6 elements |
| --- | --- |
| ![Reconstructed noon-to-noon layout](docs/drawcustom/price-transition-before.png) | ![Home Assistant dry-run preview](docs/drawcustom/price-transition.png) |

Both previews use the same synthetic prices on a 384 × 168 canvas. The [full comparison](docs/drawcustom/large_price_example.md) includes YAML excerpts, the negative-price view and migration instructions.

## Requirements

- Home Assistant 2026.11 or newer.
- At least one of:
  - **An OpenEPaperLink Access Point** (ESP32-based) with tags connected to it.
  - **ATC tags**: Bluetooth tags running the ATC_BLE_OEPL firmware ([web flasher](https://atc1441.github.io/ATC_BLE_OEPL_Image_Upload.html)), reachable from a Bluetooth adapter or proxy (for example ESPHome). No Access Point is needed.

Both can be used side by side.

> **OpenDisplay users:** OpenDisplay (OEPL BLE) devices are not supported by this integration. They have their own:
> - [**Core integration**](https://www.home-assistant.io/integrations/opendisplay): send images with the `upload_image` action
> - [**Custom integration**](https://github.com/OpenDisplay/Home_Assistant_Integration): full support, including the `drawcustom` action

## Installation and migration

Follow the [existing-installation upgrade guide](docs/upgrade-from-3.md) before
replacing a 3.x integration. It covers backups, file replacement, verification
and rollback for release 4.0.4.2.

For a fresh installation, add `https://github.com/DrBlokmeister/Home_Assistant_Integration` as a [custom integration repository](https://www.home-assistant.io/integrations/marketplace/#custom-repositories) in Marketplace. Check the owner and release before installing. The default listing points to the official project. Where a compatible HACS client is in use, select the same custom repository under **Integration**. For a manual installation, extract the release asset `open_epaper_link.zip` directly into `custom_components/open_epaper_link/` and restart HA. The manifest belongs directly inside that folder.

**Existing installations** share the same domain and directory. Keep a restorable backup of the installation, registries, configuration and exact previous component files. Pause write automations first. Keep all existing **Devices & services** entries. Never install two copies side by side or delete entries to switch sources. If Marketplace requires uninstalling an existing entry, stop and rehearse an entry-preserving switch in an isolated copy. A repository update never installs code on your HA instance by itself.

The upstream 4.x migration rekeys an AP from host to hardware MAC and scopes tag identifiers to their original entry. This fork normalizes tag MAC casing in place, preserving entity IDs and device links, including the earlier `connected_ap` sensor. Previously duplicated registry rows are retained for review. Only one entry presents the tag. Retired counter/light registry rows and existing tag devices are retained with their settings. The old tag store remains on disk for recovery; 4.x reads current tag data from the APs. Manual AP lists from experimental 3.x branches are not imported. Add each secondary AP separately. Check existing device triggers, as 4.x uses event entities and removes several derived counters and the ATC light. Review the [upstream changelog](CHANGELOG.md). Restoring 3.x can require restoring the matching backup because the registry and entry format have changed.

Before resuming writes, compare the entry, tag devices, entity IDs and disabled entities to the backup. Confirm both APs' sensor states and the image preview using `dry-run: true`. After separate approval, use a single test tag to validate an upload, a radio command, roaming and loss of either AP. Verify split ownership against both AP web interfaces.

## Multi-AP routing

Configure one entry per AP. Each has its own WebSocket, settings, retry lifecycle and MAC identity. Manual setup also works across VLANs. Peer announcements trigger automatic probes only on the reporting AP's private IPv4 /24. No address learned solely from a tag becomes a destination. The tag's original entry and its device link stay stable as it roams.

The [firmware mesh](https://github.com/OpenEPaperLink/OpenEPaperLink/wiki/Multiple-Access-Points) replicates tag rows. **Connected AP** shows the host of the AP with direct radio evidence. Its attributes include AP name and MAC, content AP, reporting host, source (`get_db` for a snapshot or `client` for a library callback), last check-in, expiry and status. An external row alone cannot authorize a command. An unknown state can indicate a missing, conflicting, stale, disconnected or unconfirmed radio. Check AP clocks, allow another tag check-in and verify both entries before retrying.

- Freshness ends ten minutes after the expected check-in, at most one hour after the last radio report. The sensor checks expiry every 30 seconds. Writes check immediately. Stale or future records, ambiguous local claims, a changed identity and disconnected routes fail closed. A lost session or uncertain write requires a newer check-in.
- Radio commands and LEDs use the confirmed local AP. Images, aliases, refresh and clear-pending use the unique current content owner, which may be a peer reporting the same radio. Unknown or competing owners block those writes. Tag firmware additionally requires the radio and owner to coincide and the firmware source to agree. Built-in displays use the verified AP identified by their hardware address.
- Writes are serialized by tag and rechecked immediately before transport. Read preflight has two attempts of up to five seconds per AP. A repeated upload is blocked, including retries made inside the protocol library. No fallback broadcast occurs. Bluetooth-only entries retain their own paths.
- AP settings, reboots and firmware operations check the hardware MAC and the active session. Use an AP device for an explicit reboot. If an older `reboot_ap` call targets a tag, it now follows the confirmed radio. A changed route cancels the command. Image dimensions come from the content AP.
- A cancelled upload can already have reached the AP. Wait for a new check-in before retrying. Built-in displays have no radio check-in, so after an uncertain write they require a verified reconnect or entry reload. After a reconnect, reports missing from the new session cannot authorize a write.
- Existing `drawcustom` payloads can use `dry-run`, `preload_type`, `preload_lut` and numeric refresh settings. The old LED spellings `flashSpeed1` and `flashCount1` through segment 3 remain supported.

## Releases and checks

The [release workflow](.github/workflows/upstream-release.yml) checks the latest official stable GitHub release daily at 06:23 UTC and on manual dispatch. Compatible changes are merged into a candidate, tested on both Core versions and proposed as a draft pull request. After review and merge, a manual release run tests the installed ZIP on both versions before publication. Protected changes or failures stop publication. Separate jobs verify the bundle and component ZIP before proposing an update or publishing an approved release. No HA credentials or deployment steps are involved. [Workflow controls and recovery](scripts/README.md) include dry runs and interrupted releases. [GitHub can disable schedules after inactivity](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).

Run on Linux with Python 3.14 and uv from the repository root.

```sh
uv sync --locked
uv run --locked ruff check custom_components tests scripts
uv run --locked ruff format --check custom_components tests scripts
uv run --locked mypy custom_components
uv run --locked python scripts/upstream_release.py metadata
uv run --locked python -m unittest discover -s scripts/tests
uv run --locked pytest -q tests
```

## Setup

### Access Points

Access Points are discovered automatically on your network and show up under **Settings → Devices & services**. If yours is not found, for example because it is on another VLAN, add it by its address:

[![Add Integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start?domain=open_epaper_link)

Add each Access Point once. The original entry owns the registry record even when a different AP serves the tag.

If an Access Point changes its address, use **Reconfigure** on its entry.

### ATC tags

ATC tags are discovered automatically over Bluetooth once they run the right firmware and have their type set:

1. **Flash the `ATC_BLE_OEPL` firmware.**
   - Tags that were used with an OpenEPaperLink BLE Access Point can usually be flashed with the [web-based OTA flasher](https://atc1441.github.io/BLE_EPaper_OTA.html).
   - Other tags usually need a wired flash. This video walks through it: [Universal E-Paper Firmware Flashing](https://youtu.be/9oKWkHGI-Yk).
2. **Set the device type.** Connect to the tag with the [ATC_BLE_OEPL Image Upload tool](https://atc1441.github.io/ATC_BLE_OEPL_Image_Upload.html), choose the tag's model under **Set Type** (for example `12: 290 Gici BWR SSD`) and select **Set Type**.

Each ATC tag gets its own entry. Tags with their stock firmware are not discovered.

### Options

An Access Point's options have:

- **Hidden tags**: tags to ignore. No entities are created for them.
- **Hide tags with Access Point content**: only show tags whose content is Home Assistant, Static image or Not configured. Tags showing content the Access Point makes itself, such as weather or a calendar, are left out, and come and go as their content mode changes. The Access Point's own display is always shown.
- **Button debounce**: ignore repeated button events within this many seconds. The Access Point repeats a wake-up reason on every check-in.
- **NFC debounce**: the same for NFC scans.

When a tag is hidden, its saved device and registry records remain available for recovery. A tag the Access Point no longer reports can be deleted from its device page.

An ATC tag's options have:

- **Redraw after restart**: when the tag reports that it lost its image, for example after a restart, send it again. Only images drawn since Home Assistant started can be resent.

## Devices and entities

- **Access Point**: its status (state, Wi-Fi, memory, tag counts), its settings (channel, brightness, quiet hours, language and more) and a reboot button.
- **Display**: Access Points with a built-in screen have it as a part of the Access Point device, with the image it shows.
- **Tags**: each tag is a device connected through its Access Point, with its image, battery, signal, temperature, check-in times, an alias that renames it on the Access Point, and buttons to refresh, reboot or scan for channels. The manufacturer, hardware type and firmware version are on the device page.
- **ATC tags**: each is a device with its image, battery, temperature, events and firmware update. An ATC tag that is also connected to an Access Point appears in both places, and Home Assistant links the two devices.

### Events

Tags with buttons, NFC or GPIO get event entities (**Button**, **NFC**, **GPIO**) that fire when the tag wakes up for that reason. Use them as triggers in automations. Whether a tag has its buttons or GPIO wired cannot be read from the tag, so **Button** and **GPIO** start disabled and enable themselves on their first event.

ATC tags also have a **Restart** event, fired when the tag boots or its watchdog resets it. ATC tags only report events with recent firmware; with older firmware they get no event entities.

### Firmware updates

Firmware updates show up under **Settings → Updates**, like any other device's. Home Assistant checks for new releases once a day.

- **Access Point firmware**, from the repository set in the Access Point's **Update repository**.
- **Radio firmware**, for Access Points with a separate radio chip.
- **Tag firmware**, for tags with a published firmware image. Only one tag is updated at a time.
- **ATC tag firmware**, sent over Bluetooth to ATC tags set up on their own. ATC tags that are only connected through an Access Point are not updated, and neither are tags running the Realtek firmware (ATC_RTL_BLE_OEPL): the published image is for Telink tags only.

## Actions

| Action | What it does |
| --- | --- |
| `open_epaper_link.drawcustom` | Draw an image from a list of elements on one or more tags. |
| `open_epaper_link.setled` | Flash the LED on tags that have one, in up to three colour groups. |

To clear a pending update, force a refresh, reboot a tag or the Access Point, scan for channels or put a tag into deep sleep, press its button. In an automation, use the `button.press` action on that button:

```yaml
action: button.press
target:
  entity_id: button.kitchen_tag_force_refresh_content
```

The older `open_epaper_link.force_refresh`, `clear_pending`, `reboot_tag`, `scan_channels` and `reboot_ap` actions still work, but are deprecated and will be removed: calling one raises a repair issue in **Settings → Repairs** naming the action to replace. `open_epaper_link.refresh_tag_types` is no longer needed and does nothing, because tag hardware definitions are fetched from the Access Point whenever one is missing.

### drawcustom

`drawcustom` builds the image from elements:

- Text with multiple fonts and styles
- Shapes (rectangles, circles, lines)
- Icons from Material Design Icons
- QR codes
- Images from URLs
- Plots of Home Assistant sensor data
- Progress bars

[Full drawcustom documentation](docs/drawcustom/supported_types.md)

#### Text

```yaml
- type: "text"
  value: "Hello World!"
  x: 10
  y: 10
  size: 40
  color: "red"
```

#### Progress bar with an icon

```yaml
- type: "progress_bar"
  x_start: 10
  y_start: 10
  x_end: 180
  y_end: 30
  progress: 75
  fill: "red"
  show_percentage: true
- type: "icon"
  value: "mdi:battery-70"
  x: 190
  y: 20
  size: 24
```

#### Sensor values

```yaml
- type: "text"
  value: "Temperature: {{ states('sensor.temperature') }}°C"
  x: 10
  y: 10
  size: 24
  color: "black"
- type: "text"
  value: "Humidity: {{ states('sensor.humidity') }}%"
  x: 10
  y: 40
  size: 24
  color: "black"
```

## Battery life

Set the Access Point's [**Shorten latency during config**](https://github.com/OpenEPaperLink/OpenEPaperLink/wiki/Tag-protocol-timing#shorten-latency-during-config) setting to `no` in its web interface. Home Assistant keeps a connection to the Access Point open, which the Access Point treats as being configured. With the setting on `yes`, tags then check in every 40 seconds instead of sleeping for their configured time, and drain their batteries.

## Attribution and support

The upstream project maintains the [official integration](https://github.com/OpenEPaperLink/Home_Assistant_Integration) and [py-oepl](https://github.com/OpenEPaperLink/py-oepl). This fork modifies routing, identity handling, service compatibility and release automation. Check issues against the unmodified upstream version before reporting them upstream. Remove network identifiers and credentials from diagnostics before sharing.
