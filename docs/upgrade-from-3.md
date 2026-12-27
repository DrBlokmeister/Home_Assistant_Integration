# Install the multi-AP fork over an existing integration

Release 4.0.4.2 includes official OpenEPaperLink 4.0.4 and requires Home Assistant
Core 2026.11.0 or later. Its validation covers Core 2026.11.0 and 2026.12.2 with
synthetic APs and the packaged component ZIP.

## Before replacing the files

1. Make a fresh Home Assistant backup and verify that it can be restored,
   including its encryption key. Include configuration, config entries, device
   and entity registries, automations, the Recorder database and
   custom_components/open_epaper_link. Back up an external Recorder separately.
   Keep the exact old component directory as an additional recovery copy.
2. Pause automations that send images or commands to tags. Record the APs you use,
   the existing entry and entity IDs, custom names and disabled entities locally.
   Check which AP owns each tag's content and which provides its radio.
3. Keep the existing OpenEPaperLink entries in Devices & services. Deleting an
   entry also removes registry associations. The first 4.x load migrates those
   identifiers while retaining supported entity IDs and device links.

## Install

Use the fork's versioned release as the sole update source for the domain when
your HACS or Marketplace client supports switching the source while retaining
the configured entries. Choose the DrBlokmeister repository and release 4.0.4.2.
If the source switch requires deleting configured entries, use the manual
component replacement below and keep automatic downloads from the old source
paused until an entry-preserving source switch is available.

For manual replacement, stop Home Assistant, back up and move its old
custom_components/open_epaper_link directory out of custom_components, and
extract open_epaper_link.zip into a fresh directory at that same path. The ZIP
has manifest.json at its root. Verify the archive SHA-256 against the release
notes and the installed manifest version, then start Home Assistant. A fresh
component directory prevents leftover 3.x modules from being imported.

## Verify before resuming writes

- Confirm the existing AP entry loads and supported entity IDs, custom names,
  disabled states, devices, dashboards and history still resolve.
- Add each secondary AP as its own entry if it has not already been discovered.
  Experimental 3.x secondary lists and discovery hints remain saved in the old
  store but are not converted into entries automatically.
- Check the Connected AP sensor and content owner for each test tag. Use
  drawcustom with dry-run enabled before authorizing a real test upload.
- Retired counters and the ATC light keep their registry rows and settings for
  recovery but have no active 4.x entity. Existing hidden or ignored tag devices
  are retained. The old open_epaper_link_tags store remains untouched.
- Upstream 4.x replaces old button/NFC triggers with event entities and removes
  derived counters. Review automations that use these features before resuming.

Physical AP verification and your HACS/Marketplace source switch are separate
from the automated compatibility tests. A backup is still required.

## Roll back

An upgrade within this fork can use the previous compatible fork release.
Returning to 3.x requires the matching pre-upgrade backup because 4.x changes
config entry and registry identifiers. Restore through Home Assistant's backup
tools, including the matching old component and Recorder coverage. Retain the
backup and the previous release until the installation has been verified.
