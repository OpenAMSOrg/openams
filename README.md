# OpenAMS

Run Bambu Lab AMS units, and other multi-material units, from a Klipper
printer: automatic filament changes from your slicer's `T0`, `T1`, ... tools,
runout reload from a spare spool, spool tracking with Spoolman, and a panel in
Mainsail.

![The Cortex Bridge, Rev A4](docs/images/cortex-bridge-a4-photo.jpg)

## Pick your hardware

| You have | It connects through | Start here |
|---|---|---|
| A stock **AMS 1, AMS 2 Pro or AMS HT** | A **Cortex Bridge** board on USB, with Bambu Lab's standard filament buffer instead of an OpenAMS FPS. The AMS keeps its Bambu Lab firmware; nothing is opened or flashed. | [Set up a Cortex Bridge printer](docs/guide/cortex-bridge-setup.md) |
| An AMS fitted with **OpenAMS boards** (OpenAMS mainboard and FPS) | CAN, usually | [Install](docs/guide/install.md), then [Configure](docs/guide/configure.md) |
| A **BoxTurtle, ERCF, NightOwl** or similar MMU | klipper-mmu on the MMU's own microcontroller | [klipper-mmu](klipper_mmu/README.md) |

## Install

On the Klipper computer, as the user that runs Klipper:

```bash
git clone https://github.com/OpenAMSOrg/openams.git ~/openams
cd ~/openams
./install.sh
```

Do not use `sudo`; the installer asks for your password when it needs it. It
links OpenAMS into Klipper and Moonraker, sets up Spoolman, adds OpenAMS to
Mainsail's Update Manager and adds `[include oams.cfg]` to `printer.cfg`. With
a Cortex Bridge connected it also installs the bridge relay and writes your
AMS units into `oams.cfg`. It never overwrites a config file you have, and it
is safe to run again.

Flags, what each step changes, and how to uninstall:
[install guide](docs/guide/install.md).

## Check that it works

With a Cortex Bridge:

```bash
python3 ~/openams/tools/cortex-bridge.py status
```

It checks USB, the relay and each AMS, and its last line names the next
thing to do. For any printer, the read-only bring-up check tests everything
from the config to the units:

```bash
python3 ~/openams/tools/agent/bringup_check.py --selftest
```

## Use it

Slice with one tool per filament group: `T0` loads the bay assigned to group
`T0`, and so on. A screen's load and unload buttons run the same toolchange,
cut included. Loads and unloads from Mainsail's console, without the cutter:

```gcode
OAMSM_LOAD_TO_TOOLHEAD GROUP=T0
OAMSM_UNLOAD_FROM_TOOLHEAD
```

[Using OpenAMS](docs/guide/using.md) covers toolchanges, runout, groups and
calibration.

## Update

Mainsail: **Machine → Update Manager**, entry `openams`, then run
`./install.sh` again to link any new files. On a Cortex Bridge printer the
update restarts the bridge relay and may bring new bridge firmware, which you
install separately: [update the Cortex Bridge firmware](docs/guide/cortex-bridge-update.md).

## The RFID tag library

The touchscreen display ([openams-ui](https://github.com/OpenAMSOrg/openams-ui))
has a spool tag writer that clones genuine Bambu Lab RFID tags onto magic tags,
for a stock AMS. Its library, every tag of the
[Bambu-Lab-RFID-Library](https://github.com/queengooborg/Bambu-Lab-RFID-Library)
(7,026 tags in 272 colours), lives on the printer host: OpenAMS serves it to
the display through Moonraker, and remembers which tags were cloned, so each
clone takes a tag nobody cloned before.

The installer sets it up. On a printer that already has OpenAMS:

1. Update OpenAMS (Mainsail: **Machine → Update Manager**, entry `openams`),
   then run the installer again:

   ```bash
   cd ~/openams && ./install.sh
   ```

   The update alone only brings the code. The installer links the library
   service into Moonraker, adds `[openams_taglib]` to `moonraker.conf`,
   downloads the library into `~/Bambu-Lab-RFID-Library` (about 200 MB, so the
   printer needs internet access) and adds it to the update manager as
   `Bambu-Lab-RFID-Library`, then restarts Moonraker.
2. Flash the display with current firmware, which takes the library from
   OpenAMS. The 4 inch board needs one USB flash, since its layout changed; its
   Wi-Fi and printer settings stay.
3. On the display: **Menu → Tag writer → gear → Clone from library**.

New tags arrive as an update of `Bambu-Lab-RFID-Library` in the update manager,
like any other; OpenAMS picks them up by itself. On a printer with no internet
during the install, `./install.sh --no-taglib-download` skips the download: the
library is then downloaded the first time the display asks for it, and running
the installer again once the printer is online adds it to the update manager.
Details: [the install guide](docs/guide/install.md#tag-library).

## Screens and front ends

- **Mainsail:** the OpenAMS panel shows each unit, its bays and spools, and
  drives loads, groups and drying. `./install.sh --mainsail-panel` installs
  the OpenAMS build of Mainsail that carries it
  ([OpenAMSOrg/mainsail](https://github.com/OpenAMSOrg/mainsail), built from
  [openams-ui](https://github.com/OpenAMSOrg/openams-ui)).
- **The printer's LCD:** on a printer with a Klipper display, the installer
  adds an OpenAMS entry to its menu: load, unload, retry, tags, calibration
  and the dryer from the knob ([the LCD menu](docs/guide/lcd-menu.md)).
- **HelixScreen** supports OpenAMS natively: the OpenAMS backend is part of
  upstream HelixScreen. It ships in the v1.1.0 pre-releases now and in stable
  releases from v1.1.0; v1.0.x does not have it.
- **Your own UI:** the versioned [OpenAMS UI API](docs/UI_API.md), including
  the Cortex Bridge status and firmware update calls.

## Documentation

| Read | When |
|---|---|
| [The guide](docs/guide/README.md) | Setting up, configuring and running a printer. Start here. |
| [Set up a Cortex Bridge printer](docs/guide/cortex-bridge-setup.md) | You have a Cortex Bridge: wiring to first load, step by step. |
| [The Cortex Bridge board](docs/guide/cortex-bridge-hardware.md) | Connectors, pinouts and LEDs of the bridge. |
| [Troubleshooting](docs/guide/troubleshooting.md) | An error message, matched to its cause. |
| [Configuration reference](docs/guide/reference.md) | Every option and command. |
| [install.agents.md](install.agents.md) | You are installing with an AI agent. |
| [report.agents.md](report.agents.md) | You found a bug and want an AI agent to write the report. |
| [AGENTS.md](AGENTS.md) | You are an AI agent working on this code, or helping someone whose printer doesn't load, unload or change tools. |
| [docs/README.md](docs/README.md) | Contracts, testing, the UI API and klipper-mmu internals. |

## Getting help

Run the checks above first; they name most problems. On a Cortex Bridge
printer, `python3 ~/openams/tools/cortex-bridge.py support` writes a report
you can attach to a request. Ask for help on
[Discord](https://discord.gg/Ab8TrGarpu).

## For developers

| Folder | What it is |
|---|---|
| [`src/`](src/) | The Klipper extras: the units, the manager, the FPS lanes and the UI status |
| [`moonraker/`](moonraker/) | Moonraker components: `openams_spoolman` and `openams_bridge` |
| [`cortex_bridge/`](cortex_bridge/) | The Cortex Bridge relay, its setup tools and the bundled bridge firmware |
| [`klipper_mmu/`](klipper_mmu/) | The klipper-mmu MCU add-on (GPL) |
| [`klipper_patches/`](klipper_patches/) | Optional Klipper CAN patches (GPL) |
| [`tools/`](tools/) | Customer and agent tools: `cortex-bridge.py`, `agent/` checks |
| [`test/`](test/) | The test suite: `python3 -m unittest discover -s test` (or `make test`) |

[ARCHITECTURE.md](ARCHITECTURE.md) explains how the parts fit together.

## Credits

This project was made by knight.rad_iant on Discord.

The decoders of other makers' spool tags (`src/tag_formats.py`,
`src/tag_format_data.py`) and their test dumps (`test/data/tag_formats.json`)
are based on [OpenRFID](https://github.com/suchmememanyskill/OpenRFID) and are
under the GNU GPLv3. TigerTag's names come from its public domain (CC0)
database.

## License

This repository ships its parts under two licenses:

| What | License | Where |
|---|---|---|
| Everything not named in the rows below: the Klipper host plugin (`src/`), the Moonraker components (`moonraker/`), the Cortex Bridge relay and tools (`cortex_bridge/`), the tests and the documents under `docs/` | **MIT** | [`LICENSE`](LICENSE) |
| `src/tag_formats.py`, `src/tag_format_data.py` and `test/data/tag_formats.json` — the decoders of other makers' spool tags, based on OpenRFID | **GPL-3.0** | the note at the top of each file; the license text is in [`klipper_mmu/COPYING`](klipper_mmu/COPYING) |
| `klipper_mmu/` — the Klipper MCU add-on package and everything under it | **GPL-3.0-or-later** | [`klipper_mmu/COPYING`](klipper_mmu/COPYING), [`klipper_mmu/NOTICE.md`](klipper_mmu/NOTICE.md) |
| `klipper_patches/` — the optional patch series to Klipper and everything under it | **GPL-3.0** (patches to Klipper, which is GPL-3.0) | [`klipper_patches/COPYING`](klipper_patches/COPYING), [`klipper_patches/NOTICE.md`](klipper_patches/NOTICE.md) |

The tag decoders are GPL because OpenRFID is. OpenAMS runs without them: delete
`src/tag_formats.py` and it reads Bambu Lab tags only.

`klipper_mmu/` and `klipper_patches/` are separate works that are distributed
together with the plugin. `klipper_mmu/` is
GPL-3.0-or-later because it is a Klipper MCU add-on and links against GPL
Klipper code; that obligation does not extend to the MIT-licensed host plugin
outside it. `klipper_patches/` is GPL for the same reason: its patches are
changes to Klipper. The installer helper that applies them,
`tools/klipper_patches.py`, contains no Klipper code and stays MIT.
`klipper_mmu/NOTICE.md` records the source and licensing boundary for the
package, including the upstream code it adapts.

The signed, encrypted packages in `cortex_bridge/firmware/` are the Cortex
Bridge's own firmware, distributed in that form only; they are not covered by
the MIT license.
