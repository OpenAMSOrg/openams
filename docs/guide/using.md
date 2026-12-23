# Using OpenAMS

## What it is, and why it exists

OpenAMS turns a spool change into one G-code command. The unit does the
filament motion; the macros do the cutter, the extruder and the nozzle. You do
not need to understand the pressure control loop. It does not need to understand
you either.

Every command below moves filament. Have a person at the printer for the first
run of each.

## Requirements

`oams.cfg` complete, Klipper started clean, the bring-up ladder passing, and
filament in at least one bay.

## Loading and unloading

A screen's load and unload buttons (HelixScreen, the OpenAMS Mainsail panel
and display) run the complete toolchange, `OPENAMS_LOAD` and `OPENAMS_UNLOAD`
([below](#the-complete-toolchange)): they cut, clean the nozzle and run your
hooks, as `T<n>` does. Set the cutter before you use them.

For a load or unload without the cutter, for example while you bring a printer
up, two commands coordinate the AMS with your printer's extruder macros:

```gcode
OAMSM_LOAD_TO_TOOLHEAD GROUP=T0
OAMSM_UNLOAD_FROM_TOOLHEAD
```

`OAMSM_LOAD_TO_TOOLHEAD` loads the group (its lane follows from the group), then
runs your `toolhead_load_macro`. The default, `_OAMS_TOOLHEAD_LOAD` from
`oams_macros.cfg`, heats to the loaded lane's temperature when the nozzle is
colder and pushes the filament into the melt zone with the toolchange's own
reload, from your lengths in `_oams_macro_variables`.

`OAMSM_UNLOAD_FROM_TOOLHEAD` arms the MCU-owned reverse follower, runs your
`toolhead_unload_macro`, waits for its motion queue, then starts the autonomous
rewind. The macro must heat and eject the filament past the extruder gears
(about 100 mm); a stock 30 to 40 mm `UNLOAD_FILAMENT` leaves the tip in the
gears and the unload ends in a unit fault. The default, `_OAMS_TOOLHEAD_EJECT`
from `oams_macros.cfg`, does that. On a multi-lane printer, add `FPS=<lane>`. A
retract-macro failure disarms the reverse follower rather than rewinding against
an unknown toolhead state.

`OAMSM_LOAD_FILAMENT` and `OAMSM_UNLOAD_FILAMENT` are the lower-level blocks for
custom macros. They move the AMS only and leave the extruder to you.

If a load reaches the toolhead but the extruder macro fails, OpenAMS says so
(`AMS load reached the toolhead, but _OAMS_TOOLHEAD_LOAD failed: <reason>. ...`) and does
not unwind. Leaving the filament loaded with its follower armed is safer
than a blind rewind.

Follower standby is off by default: the follower stays armed while a lane
is loaded, as it did before bridge firmware 41. To turn it on, set
`follower_standby: True` in `[oams_manager]` and restart Klipper. It needs
Cortex Bridge firmware 43 or later. A unit on bridge firmware 41 or 42 is
never sent standby, because its standby made an AMS 2 Pro stop reacting to
newly inserted filament: with `follower_standby: True`, Klipper's log and the
printer's warnings say `<unit>: follower standby needs Cortex Bridge firmware
43; the follower stays armed` once per start, and its follower stays armed.

With standby on, the follower of a loaded lane rests when Klipper's idle
timeout turns the motors off (`timeout:` in `[idle_timeout]`, 10 minutes by
default). The loaded bay stays known. Anything that uses the printer again
arms it before its first move runs: a print start or resume, a manual move
or extrusion, a macro. A paused print keeps it armed, even when the idle
timeout runs out during the pause. Loads and unloads arm it as always. While
it is armed, OpenAMS sends it again every 10 minutes, so the unit never rests
it on its own. When Klipper starts with a lane loaded, the follower rests if
the printer is idle and is armed otherwise.

The `oams_manager` status shows each lane's `follower` as `following`, `off`,
`standby` or `unknown`.

## The complete toolchange

`T0` through `T3` are defined by `oams_macros.cfg`; `T4` through `T19` are
commented out, waiting for your groups.

```gcode
T0
T1
```

Each `T<n>` calls `OAMSM_TOOLCHANGE GROUP=T<n>`, which runs `_TX`, the whole
sequence: home if needed, heat, cut the old filament, retract, rewind it to its
bay, feed the new spool to the extruder gears, check the inlet, reload it into
the melt zone, check the outlet, then `CLEAN_NOZZLE`.
[How the macros run](macro-sequence.md) draws every macro of it as a state
machine and lists each command in order.

**When a toolchange fails during a print, the print pauses.** Whatever failed
(a check, the AMS, a hook, `CLEAN_NOZZLE`, the Stop button), `OAMSM_TOOLCHANGE`
puts the toolhead back where the toolchange started (unless it had to home
first), records the failure on the
lane, and runs `PAUSE`; the print does not end. Fix the cause and press
**RESUME**: it clears the AMS's faults, works out where the lane is, and runs
only what is left (the toolhead reload alone when the AMS had already fed the
filament, the feed when it had not, the whole swap when the old filament is
still loaded). If that fails too, the print stays paused with the reason, and
RESUME can be pressed again. OpenAMS never retries on its own: the AMS retries
before it reports a failure.

While the print waits, OpenAMS raises Klipper's idle timeout to
`pause_idle_timeout` (48 hours by default, in `[oams_manager]`), so the motors
and heaters stay on and the printer keeps its position. If the motors do go
off, RESUME refuses, and so do a `T<n>`, a Load or an Unload while the print
is paused: none of them homes with a part on the bed. RESUME also
refuses while the toolhead does not hold the group the print was using, so a
print cannot go on with an empty nozzle. An Unload or another Load you run
while the print is paused does not cancel the failed toolchange; RESUME still
finishes it, from where your action left the lane. A Load of the very group
the print wanted that finishes is the toolchange done: RESUME then moves
nothing. If your `RESUME` macro stops early (Mainsail's does with a
`runout_sensor` that sees no filament), run `OAMSM_RETRY`, then RESUME.

The pause needs Klipper's `[pause_resume]` (Mainsail's `mainsail.cfg` has
it). Without it OpenAMS warns at startup, and a failed toolchange ends the
print rather than letting it go on without the filament it asked for.

Call `T<n>` as a line of the print file or as the last command of a macro:
Klipper runs the rest of a macro after the pause.

Point the slicer at these names: set its toolchange G-code to `T` and the tool
index. Its own multi-material moves (ramming, cooling moves, parking, loading,
toolchange retracts) have to be off: [slicer/](../../slicer/README.md) has
OrcaSlicer profiles and the settings for OrcaSlicer and PrusaSlicer. Test with a
two-color print before trusting a long one.

For more than four tools, add a group for each and uncomment the matching
`T<n>` macro at the bottom of `oams_macros.cfg`:

```ini
[gcode_macro T4]
gcode:
  OAMSM_TOOLCHANGE GROUP=T4 {rawparams}
```

Call `OAMSM_TOOLCHANGE`, not `_TX` directly: a `_TX` called directly has no
failure guard, so a failure in a print ends the print.

Call `T<n>` and `OPENAMS_LOAD` from ordinary G-code, **never** inside another
`START` block. They own their background routine, and nested routines are not
supported.

### From a UI

The versioned UI surface is the same sequence under different names, which is
what a front end should call:

```gcode
OPENAMS_LOAD GROUP=T0 SLOT=0
OPENAMS_UNLOAD
OAMSM_LOAD_FILAMENT_CANCEL
OAMSM_CLEAR_ERRORS
OAMSM_RETRY
```

`SLOT=` is the slot id from the UI API status, not a bay number. `OPENAMS_LOAD`
rejects a malformed, unknown, unavailable or wrongly grouped slot before any
homing, cutting or unloading; check one without moving anything with
`OAMSM_VALIDATE_LOAD GROUP=T0 SLOT=0`.

A failed `OPENAMS_LOAD` or `OPENAMS_UNLOAD` raises its error instead of
pausing, because a UI request has no print to protect. The lane then carries a
`toolchange_fault` in the status. `OAMSM_RETRY` (the `retry` command) continues
it from where it stopped, `OPENAMS_UNLOAD` backs it out, and
`OAMSM_CLEAR_ERRORS` (the `reset` command) clears the AMS's latched faults and
re-reads the lanes without loading or unloading anything. A follower you
switched off stays off, and a lane whose load stopped short of the toolhead
stays unloaded; the next toolchange or an unload rewinds that bay first.

A client must read command names from the status, not hard-code them; see the
[UI API](../UI_API.md).

### From the printer's display

On a printer with a Klipper display, the **OpenAMS** entry of the display's
menu runs these commands, and the other ones on this page a person runs by
hand, from the knob: [the printer's LCD menu](lcd-menu.md).

#### Stop

A display's Stop button stops the **whole** running sequence (homing, heating,
cut, retract, feed and your hooks), not only the firmware load or unload. It
cannot be a G-code command, which would wait behind the running macro, so it is
the Klipper webhook `openams/stop` (`POST /server/openams/stop` through
Moonraker, optional `lane`), or the Stop entry of the printer's
[LCD menu](lcd-menu.md). The firmware load or unload is canceled at once,
the heat wait ends within half a second, and any other step ends at the next
boundary; a move already queued (a `G1`, the cutter, homing) finishes first.
The step that was running shows as failed with "Stopped by the user", and a
heater the sequence turned on goes back to where it was, unless a print is
running (a print's temperatures are never touched). A stop during a print's
toolchange pauses the print, like any other failure, and RESUME finishes the
toolchange.

## Groups and runout

A filament group is the set of bays that can serve one `T<n>`. Put two spools of
the same color in one group and the toolchange never has to change material.

Runout is automatic. The host watches the extruder position against the
calibrated path length, and when the filament ends it:

1. stops the follower and coasts the remaining filament out of the buffer;
2. picks a ready spare from the same group that is not the bay that just ran out;
3. reloads it, prints normally.

Anything that stops it pauses the print with a reason: no spare bay in the
group, a spare bay with no PTFE length, `ptfe_length` still 0, or
`auto_reload_on_runout` off. The exact messages are in
[troubleshooting](troubleshooting.md#runout-and-calibration).

To turn auto-reload off, run `OAMSM_SET_OPTION NAME=auto_reload_on_runout
VALUE=False`; it writes the value back to `[oams_manager]` in `oams.cfg`.

### Editing groups at runtime

Group edits take effect immediately and are written straight to `oams.cfg` — no
`SAVE_CONFIG`, which cannot edit an included subfile. They survive a restart.

```gcode
OAMSM_CREATE_GROUP GROUP=T4
OAMSM_ASSIGN_BAY GROUP=T4 OAMS=oams1 BAY=0
OAMSM_UNASSIGN_BAY GROUP=T4 OAMS=oams1 BAY=0
OAMSM_DELETE_GROUP GROUP=T4
```

`OAMS=` here is the unit's name, not its index. A bay moves rather than copies:
assigning a bay that another group holds removes it from that group. A group
name may use letters, digits, `_`, `-` and `.`.

## Status and spool commands

The complete list, with arguments, is in
[reference](reference.md#g-code-command-reference).

`OAMSM_SELFTEST` is read-only and is the first thing to run when something is
wrong. It lists every FPS lane and unit, the negotiated protocol, the sensor
snapshot, the validated groups and the live lane state, then a last line reading
`RESULT: PASS` or `RESULT: WARN -> <reasons>`.

`OAMSM_STAGE` publishes a macro's plan and step (`PLAN=`, `NAME=`, `FAILED=1`,
`DONE=1`) so a UI can show where a toolchange is. It never raises.

- A spool may be linked to only one bay. `OAMSM_SET_BAY_SPOOL OAMS=oams1 BAY=0
  SPOOL=12` clears whichever other bay claims spool 12.
- The dryer and fault commands exist only where the firmware advertises them,
  and refuse otherwise.

### Spoolman has the last word

Spoolman is the authority on your spools. A Bambu tag (a genuine one, or a
clone written onto another brand's spool) only says what the spool was when the
tag was made; OpenAMS uses it to find the spool in Spoolman or, if there is
none, to create one. It never changes a spool Spoolman already has.

- **A UID you put on a spool wins.** To pin a tag to your own spool, add the
  tag's UID to that spool's `Card UIDs` extra field in Spoolman. That spool is
  used even when another spool has the same Bambu tray UID (clones of one tag
  dump all share it, and so does a spool OpenAMS created from an earlier read).
  The tray UID is only the fallback, and it is what lets both tags of one
  genuine spool find the same spool.
- **Both tags of a Bambu spool are one spool.** Whichever tag the reader sees,
  the same Spoolman spool is linked, its other UID is added, and moving or
  flipping the spool keeps its weight without asking. A spool another tool made
  from one tag is offered as a suggestion ("Same spool as #12?") instead of a
  second spool, and an archived spool is offered for restoring. Two spools
  already made for one spool's two tags are listed by
  `GET /server/openams_spoolman/duplicates` and merged only when you confirm
  (`POST /server/openams_spoolman/merge` with `keep`, `merge` and
  `confirm: true`; see [C4 §9.2](../contracts/C4_spool_linking.md)).
- **Your edits show.** Change a spool, its filament, or the filament's vendor,
  color or material in Spoolman's own web page, or in the spool editor. The
  editor shows at once; Spoolman's page is re-read about once a minute while
  any bay is linked, and the display, the bay's temperature and the slicer's
  filament list follow without the tag being read again.
- **Your own slicer preset.** OrcaSlicer's filament sync picks a system
  preset by material unless it is told which preset to use. Put the preset's
  `filament_id` (in a user preset's JSON file) in the filament's
  **`Orca filament ID`** extra field in Spoolman (`orca_filament_id`, created
  by OpenAMS), and the sync picks that preset for every spool of the
  filament.
- **A material that is not on the list.** The spool editor's **Material**
  list holds the common types and every material your Spoolman already has, so
  a type you added once is one choice from then on, on every display. On the
  Mainsail or Fluidd panel, choose **Other…** and type the new one under
  **New material**: letters, digits and `- + . _ /`, up to 16 characters,
  kept in capitals (`PET-CF17`). An AMS unit stores only the first 8
  characters of a type. When the printer has no default temperature for the
  type, the editor also shows **Nozzle temperature** and **Bed temperature**
  (both optional), which are saved with the new filament in Spoolman. The
  printer's defaults are built in (PLA, PETG, ABS, ASA, PA, PC, PET and their
  CF variants, and more; a variant such as `PET-CF17` or `PLA+` takes its
  base type's), and you can add or change one in `moonraker.conf`:

  ```
  [openams_spoolman]
  material_temps: PCTG=250, PET-CF17=265
  ```

  Temperatures are whole °C from 150 to 400; restart Moonraker after a change.
  The touch screen offers the list (Spoolman's materials included), without
  typing a new type.
- **New spools get a vendor you choose.** A spool OpenAMS creates from a Bambu
  tag is filed under the vendor `Bambu Lab`. To file them under another vendor,
  set it in `moonraker.conf`:

  ```
  [openams_spoolman]
  tag_vendor: My Filaments
  refresh_interval: 60
  ```

  `tag_vendor` (default `Bambu Lab`) is used for the vendor, the filament lookup
  and the new spool, and for a Bambu code a unit decoded itself. `refresh_interval`
  (default 60 seconds; 0 turns the re-read off; at least 10 otherwise) is how
  often the linked spools are re-read, one request to Spoolman each time. A
  value that does not parse is logged and the default is used. Restart Moonraker
  after changing either.

### Which tags a unit can read

- **An AMS with the OpenAMS mainboard:** OpenAMS reads the tags itself, through
  the unit's MFRC522 readers. A tag it cannot decode still has a UID, and a
  spool in Spoolman that lists the UID in `Card UIDs` is linked by it.
- **A stock Bambu Lab AMS** (AMS 1, AMS 2 Pro, AMS HT) behind a Cortex Bridge:
  the AMS runs Bambu Lab's firmware, which reads and decodes **only Bambu Lab
  tags**. A spool with any other tag shows as having no readable tag, and
  OpenAMS never learns that there was one. Set its filament by hand or through
  Spoolman ([below](#units-that-store-a-bays-filament)).

The reader chip on the OpenAMS mainboard speaks ISO 14443 type A, so
OpenPrintTag and other ISO 15693 tags cannot be read on any unit.

What OpenAMS makes of the other makers' tags, format by format, is in
[Spool tags of other makers](other-tags.md).

### Units that read their own tags

Some units read and decode their spools' tags themselves, instead of exposing a
raw reader to OpenAMS. Such a unit reports, per bay, a decoded summary: the
filament code (for example a Bambu code like `GFB60`), the material, the color
and the nozzle range. OpenAMS shows it as the bay's tag with the format
`unit_summary`. It has **no UID**, so every spool of the same filament looks the
same.

- **When it is read.** If the unit can be told to read, the usual triggers apply:
  a spool inserted (once positioning ends), and at startup for a spool the unit
  has not read yet, according to `read_tag_on_insertion` and
  `read_tags_at_startup`. **A read may turn the spool**, so reads go one at a
  time, and a spool the unit has already read is not read again at startup.
  `OAMS_RFID_SCAN OAMS=<unit> BAY=<n>` reads one bay on demand (`BAY` is
  required). A spool with no tag, or a tag the unit could not read, simply shows
  no tag.
- **How it links to Spoolman.** Without a UID, OpenAMS never guesses between
  look-alike spools:
  1. If the bay is already linked to a spool whose material and color match the
     summary, the link stays, whatever the spool's vendor: a Bambu code does
     not turn a spool you filed under another brand into a different spool.
  2. Otherwise it looks for Spoolman spools with the same material and color
     that are not archived and not linked to another bay (for a Bambu code,
     filed under Bambu Lab or your `tag_vendor`). If there is exactly one, it
     links it. A spool whose location is already this bay wins over others,
     whatever its vendor, and so does the spool this bay was linked to for the
     same summary before.
  3. If several match, the bay stays unlinked and the spools are offered as
     suggestions: pick one with Assign spool (or `OAMSM_SET_BAY_SPOOL`).
  4. If none match and `auto_create_spoolman_spools` is on, it creates the vendor
     (Bambu Lab for a Bambu code, or your `tag_vendor`; Generic otherwise),
     filament and spool, links it, and asks you to confirm how full the new spool
     is (it starts at the filament's default weight, 1000 g if none). With
     creation off, assign a spool by hand.
- **Spoolman offline.** A bay whose summary was linked before is linked again
  from the cache; a new one waits and is created once Spoolman is back.

### Units that store a bay's filament

Some of those units also **store a filament setting per bay**: what they report
for a spool whose tag they cannot read, such as a cardboard spool. On a printer
you would pick the filament for the tray; with OpenAMS, **Spoolman is the source
of truth**, and OpenAMS writes the linked spool's filament into the unit.

- **What is written.** The filament's material (upper-cased, at most 8
  characters), its color, and a nozzle range of its extruder temperature ±10 °C.
  The filament code comes from the filament's **`Filament code`** extra field in
  Spoolman (`filament_code`, created by OpenAMS; for example a Bambu filament
  code such as `GFA00`). Whatever the filament does not say keeps what the unit
  already has while the material is the same; otherwise a best-effort default
  by material is used: PLA `GFL99` 190-230 °C, PLA-CF `GFL98`, PETG `GFG99`
  220-260, ABS `GFB99` 240-280, ASA `GFB98` 240-280, TPU `GFU99` 200-240, PA
  `GFN99` 260-300, PC `GFC99` 260-300, PVA `GFS99` 190-230, anything else
  `GFL99`.
- **When.** When you link a spool to the bay (or link another one), and when
  you change the spool's material, color or temperature, whether in the spool
  editor (at once) or in Spoolman itself (within a minute). OpenAMS writes only
  when the unit reports something else, waits two seconds first, and tries at
  most three times per change. A spool that OpenAMS linked **from** the unit's
  own report is left as the unit has it until you change the spool.
- **Never** for a bay without a spool, or for a spool the unit identifies by
  its tag (a spool Spoolman knows by a tray UID or card UID).
- **Turn it off** with `OAMSM_SET_OPTION NAME=sync_unit_tray_info VALUE=0`
  (on by default).
- **By hand:** `OAMSM_SET_TRAY_INFO OAMS=<unit> BAY=<n>` writes the bay's
  linked spool now, `SPOOL=<id>` another spool, or give the values yourself:
  `OAMSM_SET_TRAY_INFO OAMS=oams1 BAY=0 CODE=GFL99 MATERIAL=PLA COLOR=FF0000
  MIN=190 MAX=230` (`CODE` and `COLOR` optional). The console reports when the
  unit has stored it. A unit that refuses the code or the material (too long,
  not plain ASCII) answers `invalid_field`; change the filament and it is tried
  again.
- **Status.** The Spoolman status of each bay shows `tray_sync`: `in_sync`,
  `pending`, `kept` (the unit's own setting is left alone) or `failed`, with
  the reason.

## Calibration

Two calibrations need a human. Each moves filament, and together they teach the
machine your PTFE tube and sensor placement. Run them one at a time, with the
printer idle, and **watch the machine**. The unit's firmware owns the motion
loop, but a mis-fed path still jams.

### 1. Filament path length (do this first)

```gcode
OAMS_CALIBRATE_PTFE_LENGTH OAMS=1 SPOOL=0
```

Put filament in the bay you name. The unit feeds and measures when the filament
reaches the expected sensor state, then writes the unit's `ptfe_length` back into `oams.cfg` for you: every bay of
an AMS shares the path, so one calibration covers them all:

```
Calibrated PTFE length to <n> (saved to <path>).
```

Until this is done, a runout pauses instead of auto-reloading. If the bay is
loaded, run `OAMS_UNLOAD_SPOOL OAMS=1` first. A failure names its likely cause;
the messages are in [troubleshooting](troubleshooting.md#runout-and-calibration).

### 2. Hub sensors

```gcode
OAMS_CALIBRATE_HUB_HES OAMS=1 SPOOL=0
```

One bay at a time, with filament in that bay. This calibrates the range of a
single hub hall-effect sensor and writes `hub_hes_on` back. Unsupported units say
so: `Hub HES calibration is unsupported by this unit`.

Repeat for each bay.

### 3. Sensors, by hand

Not a calibration command. With no filament loaded the FPS should read near 0;
if the host and the unit disagree, flip `reversed:` as described in
[configure](configure.md#fps-orientation). The shipped `f1s_hes_on` and
`hub_hes_on` values work on most machines. If a bay reads as permanently empty
or full, adjust those lists in `oams.cfg` rather than recalibrating.

### 4. The first toolchange, watched

```gcode
OAMSM_LOAD_TO_TOOLHEAD GROUP=T0
OAMSM_UNLOAD_FROM_TOOLHEAD
```

Then one `T1` and back to `T0`, watching the cutter, the retract and the purge.
Set the cutter coordinates in `_oams_macro_variables` first; they are the values
most likely to be wrong. Once that is reliable,
`OAMS_TORTURE_TEST LOOPS=5` (every bay of unit 1, load and unload) and
`OAMS_TOOLCHANGE_TORTURE_TEST LOOPS=5` (`T0` to `T3`, with purging) repeat the
cycle. Stay in the room anyway.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `OpenAMS cannot heat <extruder>: minimum_extrude_temperature ...` | The floor is above the ceiling, so the flow has nowhere legal to heat | See [runtime errors](troubleshooting.md#runtime-errors) |
| `Unknown OpenAMS filament group <name>` | `T<n>` has no `[filament_group]` | Add the group |
| `Multiple FPS present; specify FPS=<name>` | Several lanes, no `FPS=` | Add `FPS=` |
| Runout pauses with `ptfe_length is not calibrated (0)` | Path length never set | `OAMS_CALIBRATE_PTFE_LENGTH OAMS=<n> SPOOL=<bay>`; on a Cortex Bridge with firmware older than 8, [measure and set it](cortex-bridge-setup.md#filament-path-length) |
| A UI load stops at `Filament not detected at toolhead extruder inlet` | The inlet switch never triggered | Clear the jam, retry |

The full list is in [troubleshooting](troubleshooting.md).

## Gotchas

- `oams_macros.cfg` is a link to the checkout, so an update refreshes it
  ([install](install.md#update)). Keep your changes in your own file.
- A toolchange or unload heats the nozzle itself, to the filament's printing
  temperature, and shows it as the `heat` step. Homing shows up as `home` and
  runs first, because a homing override can change the temperature.
- On a cold idle printer the nozzle goes cold again once the flow succeeds; a
  failed flow leaves it hot so the retry is quick.
- `CLEAN_NOZZLE` runs after the OpenAMS load and before the toolhead reload.
  The macros give it no `Z` clearance. Give it one.
- On a multi-toolhead printer, `T<n>` assumes the toolchanger has activated that
  tool first, so the toolhead sensors and cutter belong to it.

## Where to go next

- [Configuration reference](reference.md) — every option and command.
- [Troubleshooting](troubleshooting.md) — error text matched to causes.
- [FAQ](faq.md) — the questions that do not belong anywhere else.
- [The printer's LCD menu](lcd-menu.md) — the same commands from a Klipper display.
- [UI API](../UI_API.md) — building a front end.
- [docs/contracts/C3_commands.md](../contracts/C3_commands.md) — the command contract.