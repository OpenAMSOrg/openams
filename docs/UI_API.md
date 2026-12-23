# OpenAMS UI API v1

OpenAMS exposes a small, versioned status and command contract for native user
interfaces. It is intentionally independent of AFC, a particular OpenAMS
controller family, and the manager's internal state-machine implementation.

## Upgrading existing installations

An ordinary repository update followed by a Klipper restart while the printer
is idle keeps existing installations working. The API is implemented entirely
inside the already-installed `oams_manager.py`: it adds no Python dependencies,
extra-module symlinks, mandatory configuration, or MCU firmware requirements.
Rerunning the installer is **not required for this change**.

Existing `T0`/`T1` macros (through `OAMSM_TOOLCHANGE`), automatic runout handling, and
untargeted `OAMSM_LOAD_FILAMENT` / `OAMSM_UNLOAD_FILAMENT` keep their existing
behavior, including informational replies on hardware failure. Strict error
handling is opt-in: a load with `SLOT=...`, or an unload with `STRICT=1`, raises
a G-code error on failure so the new UI sequence cannot continue after it.

**HelixScreen** load and unload controls need no macro merging. They run the
commands the manager advertises (below): `OPENAMS_LOAD` and `OPENAMS_UNLOAD`
from `oams_macros.cfg`, the same toolchange `T<n>` runs. A screen's unload
cuts and its load cleans the nozzle, with the printer's own `OAMS_CUT`, hooks
and `CLEAN_NOZZLE`, so set the cutter before using them. Without
`oams_macros.cfg` the manager advertises its own `OAMSM_LOAD_TO_TOOLHEAD` and
`OAMSM_UNLOAD_FROM_TOOLHEAD` instead, which do not cut: they move the AMS and
call `toolhead_load_macro` and `toolhead_unload_macro` for the extruder
([`[oams_manager]`](guide/configure.md#oams_manager)).

`commands` lists only operations whose command is registered. A client must
disable an operation whose command is missing, and only that operation:
HelixScreen keeps showing status and offering the advertised operations, and
refuses load (and tool changes) or unload until the matching command appears.

HelixScreen implements this API natively. The OpenAMS backend
([prestonbrown/helixscreen#1691](https://github.com/prestonbrown/helixscreen/pull/1691))
was merged into upstream HelixScreen on 2026-09-26. It ships in the v1.1.0
pre-releases from v1.1.0-beta.1, and in stable releases from v1.1.0; the v1.0.x
stable releases do not have it. HelixScreen's `HELIX_MOCK_AMS=openams` test
mode, from
[prestonbrown/helixscreen#1753](https://github.com/prestonbrown/helixscreen/pull/1753)
and on HelixScreen's main since 2026-10-08, runs its real OpenAMS backend
against a mock `oams_manager`. The API does not add a KlipperScreen plugin or
an AFC dependency.

## Discovery and subscription

`oams_manager` in `printer.objects.list` is not enough to identify this API:
a manager from before it registers the same object and publishes only
`current_group`. A client therefore queries `oams_manager` for `api_version`
and `schema` and treats OpenAMS as absent unless both are supported. It then
subscribes to the `oams_manager` object.

AFC drives OpenAMS hardware through its own objects and does not use
`oams_manager`, so a leftover `[oams_manager]` section can coexist with a
working AFC setup. A client that supports both must leave the printer to AFC
whenever the `AFC` object is present. HelixScreen does.

The status object has this shape:

```json
{
  "api_version": 1,
  "schema": "openams.manager",
  "ready": true,
  "commands": {
    "load": "OPENAMS_LOAD",
    "unload": "OPENAMS_UNLOAD",
    "cancel": "OAMSM_LOAD_FILAMENT_CANCEL",
    "reset": "OAMSM_CLEAR_ERRORS",
    "retry": "OAMSM_RETRY"
  },
  "lanes": [
    {
      "id": "fps",
      "state": "loaded",
      "current_group": "T0",
      "current_slot": 0,
      "following": false,
      "direction": 0,
      "message": null,
      "pressure": 0.48,
      "set_point": 0.5
    }
  ],
  "units": [
    {
      "id": "1",
      "name": "unit1",
      "kind": "oams",
      "topology": "hub",
      "lane": "fps",
      "connected": true,
      "slots": [
        {"id": 0, "bay": 0, "ready": true, "loaded": true}
      ]
    }
  ],
  "groups": [
    {"name": "T0", "lane": "fps", "slots": [0]}
  ],
  "current_group": "T0"
}
```

`current_group` remains at the top level for compatibility with existing
macros. New clients should otherwise consume only the versioned fields above.

The legacy `openams/status` webhook remains available. Its original fields are
unchanged and the v1 snapshot is available below its `api` key, complete and
with `lanes` as the array shown above.

On the unified host, `oams_manager` additionally publishes `lanes_by_fps`: the
same status keyed by FPS name instead of indexed by array position (e.g.
`lanes_by_fps.fps.current_slot`), with every field `lanes` has plus the
pre-existing, non-versioned fields the manager already reported per lane
(`op`, `group`, `unit`, `runout`, `since`, `message`). This is additive and
outside the UI API v1 contract: a client should use `lanes` (this document's
contract); `lanes_by_fps` exists for internal/host-side consumers (the ported
`oams_macros.cfg` toolchange macros use `lanes_by_fps.fps.current_slot`, since
Klipper G-code macros address a known lane by name more naturally than by
array position).

## Model

- A **lane** is one independently operated filament path/FPS. Current master
  publishes one lane named `fps`. `pressure` is the lane's FPS reading, from
  0.0 (no pressure) to 1.0 (fully compressed); the FPS measures compression
  only, never tension. It is rounded to two decimals and republished only
  once it moves by 0.02, so sensor noise does not resend the lanes on every
  poll. `set_point` is the compression the feeding unit's hub motor regulates
  to (its `fps_target`), or `null` when no unit reports one.
  `lanes_by_fps.<l>.pressure_band` is `[low, high]`, the band that same
  unit's regulator keeps the pressure in (its `fps_lower_threshold` and
  `fps_upper_threshold`), or `null` when no unit reports a valid one. It is
  informational: a reading outside the band is not a fault by itself.
  A lane whose follower state is unknown (`following` null, e.g. right after
  a Klipper restart) is not `motion_settled`; the `oams_manager` status lane
  carries the additive `motion_blocked_reason` string explaining why (C2
  §4.2). The manager re-establishes the forward follower itself once the lane
  is idle and healthy; a refusal first leaves the lane stopped (`following`
  false, `motion_settled` true) and is retried a bounded number of times. A
  failed unload/load flow leaves its follower stopped, the lane as it is. With
  `follower_standby: True`, on a unit with the reworked follower standby
  (`AMS_CAP_FOLLOWER_STANDBY` 2, Cortex Bridge firmware 43) the follower rests
  while Klipper's idle_timeout reads Idle and no print is printing or paused:
  such a lane reads `following` false and, on the `oams_manager` status lane,
  `follower` `"standby"` (C2 §4.2); it is still loaded and `motion_settled`. A
  loaded bay is not shown unloaded for a hub-sensor flicker while a flow runs
  on its lane.
- A **unit** is a physical feeder attached to one lane. `kind` is a stable
  machine identifier; `topology` is the hardware-neutral rendering/operation
  shape (`hub`, `linear`, `parallel`, or `mixed`). Clients must branch on
  `topology`, not on a family name. A client that meets a `topology` value it
  does not know may draw that unit as a hub: slots are addressed by id, so
  operations are unaffected. A unit contains one or more slots.
- A **slot** has a manager-assigned integer `id` that is unique within the
  snapshot. Commands address this id; clients must not derive command
  addresses from unit names or array positions.
- A **group** names the slots eligible to satisfy a tool/material request and
  belongs to one lane.

This nesting is the forward-compatibility boundary for multi-FPS and
multi-family support. A future manager may publish several lanes and mix unit
kinds without changing the v1 meanings. Existing fields are additive within
v1; a meaning change requires a new `api_version`.

### Showing the FPS

`pressure` is a one-sided reading. Draw it as a gauge from 0.0 (no pressure)
to 1.0 (fully compressed), with `set_point` marked when it is not `null`. Do
not present it as a two-sided tension/compression meter, and do not convert it
into Happy Hare's `sync_feedback_bias`: the FPS has a single spring, so a
reading below `set_point` is less compression, not tension.

The hub motor keeps the pressure near `set_point` while the extruder pulls, so
movement around the target is normal regulation, not a fault. Describe it
relative to the target ("at", "above" or "below target") rather than as tight
or loose. The readings worth flagging sit at the rails: pressure held near full
compression means filament is not moving into the toolhead (a jam or a clog
downstream), and pressure near zero while the lane is loaded means the feed is
not engaging. Where those warnings start is the client's choice.

`lanes_by_fps.<l>.pressure_band` may be drawn as the regulator's band, but it
is outside v1 and is not a fault boundary.

Everything the gauge needs is already in v1: `pressure`, `set_point` and the
lane's `state`.

## Commands

Clients must use the command names advertised in `commands` rather than
hard-coding lower-level device commands.

### Unified UI command contract

Every OpenAMS plugin accepts the same arguments for the same actions, so a UI
runs the same calls against any of them:

- Load: run `commands.load` with `GROUP=<group> SLOT=<slot id>`, where the slot
  id is a global `units[].slots[].id` (the same ids `groups[].slots` lists).
- Unload: run `commands.unload` with `FPS=<lane id>`, where the lane id is a
  `lanes[].id`.

The advertised command names differ by plugin:

| Plugin | `commands.load` | `commands.unload` |
|--------|-----------------|-------------------|
| `openams` with `oams_macros.cfg` (every install) | `OPENAMS_LOAD` | `OPENAMS_UNLOAD` |
| `openams` without it | `OAMSM_LOAD_TO_TOOLHEAD` | `OAMSM_UNLOAD_FROM_TOOLHEAD` |
| `klipper_openams` | `OPENAMS_LOAD` | `OPENAMS_UNLOAD` |

A UI must follow the map and never hard-code these names. `cancel`, `reset`
and `retry` are advertised as `OAMSM_LOAD_FILAMENT_CANCEL`,
`OAMSM_CLEAR_ERRORS` and `OAMSM_RETRY` by every row.

### Load a selected slot

```gcode
OPENAMS_LOAD GROUP=T0 SLOT=0
```

To serve a tool or material, a client picks the slot from the group: the
member already loaded if there is one, otherwise a member whose slot reports
`ready`. HelixScreen does not send a load for a group with no ready member.

`OPENAMS_LOAD` is the toolchange `T<n>` runs (`_TX`), aimed at one slot. Both
`GROUP` and `SLOT` are required. `OAMSM_VALIDATE_LOAD` rejects a malformed,
unknown, unavailable, or incorrectly grouped slot before any motion. When the
lane holds another slot, it cuts and unloads that one first. It homes when
the axes are not homed, heats to the filament's temperature, loads the slot,
reloads the extruder and runs `CLEAN_NOZZLE`, announcing each step as the
lane's `stage`. A failure raises a G-code error without pausing the printer.
The slot already loaded is not loaded again. Cutter positions, temperatures
and distances come from `_oams_macro_variables`, `OAMS_CUT` and the hooks.

The fallback `OAMSM_LOAD_TO_TOOLHEAD` runs `OAMSM_LOAD_FILAMENT` for the group
(and the exact slot when `SLOT` is given), then the configured toolhead load
macro once the filament has settled at the toolhead. If that macro fails, the
AMS load is not unwound: the filament stays loaded with its forward follower
armed.

### Unload

```gcode
OPENAMS_UNLOAD FPS=fps
```

`OPENAMS_UNLOAD` is the toolchange's unload (`SAFE_UNLOAD_FILAMENT`): home and
heat when needed, cut, retract with the reverse follower, then rewind the AMS.
`FPS` selects the lane and is optional with a single lane or when the active
extruder names one. When the lane holds nothing, it does not move the
printer. A failure raises a G-code error without pausing.

The fallback `OAMSM_UNLOAD_FROM_TOOLHEAD` does not cut: it reverse-follows
while the configured toolhead unload macro retracts the filament, then rewinds
the AMS with `OAMSM_UNLOAD_FILAMENT`.

### Cancel or reset

```gcode
OAMSM_LOAD_FILAMENT_CANCEL
OAMSM_CLEAR_ERRORS
```

Cancel requests cancellation of an active hardware load. It does not promise
that already queued physical toolhead moves have stopped. Reset clears the
units' latched faults (`OAMS_CLEAR_FAULT` for each, then waiting out the unit's
15 s recovery window before judging the result) and OpenAMS errors, and re-determines state. It loads and unloads nothing.
A follower you switched off (`OAMSM_FOLLOWER ENABLE=0`) stays off; any other loaded lane gets its forward follower back afterwards.
A fault that stays latched makes it fail with the unit named.

### Retry a failed load or unload

```gcode
OAMSM_RETRY
```

A load or unload that fails leaves a `toolchange_fault` object on its lane in
`lanes_by_fps` (additive; absent otherwise): `kind` (`load` or `unload`),
`group`, `slot`, `temp`, `step` (the plan step that was running, or null),
`reason`, `panel` (false for the print's own failed toolchange and for a
retry of it, which `RESUME` retries; true for every manual action: a UI load
or unload, a `T<n>` typed with no print),
`fed` (true when the AMS had fed
the target group to the extruder gears) and `since`. Offer Retry (the `retry`
command), Unload and Reset while it is present.

Retry resets as above, then continues from where the lane is: the toolhead part
alone when the target group was fed, the feed when nothing is loaded, the whole
swap when another group is still loaded, a rewind then the toolchange when the
target bay stopped short of the gears in its feed, an unload through the cutter
then the toolchange when the target is loaded but was never fed. It counts
only with the lane then holding the target, and raises when that fails, and
the fault stays. In a print the same happens on `RESUME`: a failed toolchange pauses the
print instead of ending it, and `RESUME` finishes it before the print goes on.

While a lane holds the print's fault (`panel` false), a manual action never
replaces it: an Unload or a Load of another spool runs, and if it fails it
raises its own error and the lane keeps the print's `toolchange_fault`. Its
`step` and `fed` follow what the action did to the lane, and a Load of the
fault's own group that finishes clears it (the print's toolchange is done).
Send Retry once per fault (`since` tells two faults on a lane apart). The host
refuses `OAMSM_RETRY` while a print is printing; in a paused print whose
motors were turned off it refuses Retry, Load and Unload alike, with `the
printer lost its position`, and moves nothing.

`OAMSM_LOAD_FILAMENT_CANCEL` is ordinary G-code, so it runs only once Klipper's
G-code queue is free. It can reach a load the manager runs on its own, such as
a runout reload. It cannot interrupt a load started with the advertised load
command, because the load command holds the queue until the load completes or
fails; by then there is nothing left to cancel. Clients must not offer cancel
for a load they started. HelixScreen refuses it as busy and leaves its own
record of the load in place until the command returns. The Klippy-side
`openams/cancel_load` webhook can interrupt a load, but Moonraker does not
proxy it to clients.

### Reset the AMS numbering

```gcode
OAMSM_RESET_AMS_IDS CONFIRM=1
```

On a printer with a Cortex Bridge (firmware 42 or later), this resets the
numbering of every AMS at once, as a Bambu printer's Reset ID: they share one
daisy-chained cable, so no AMS is reset alone. Offer it where
`oams_manager.ams_reset.available` is true and no print is printing or
paused, and ask first. Without `CONFIRM=1` the command only answers with the
text to show. A refusal is a command error with the reason. Then follow
`oams_manager.ams_reset` (C2 §4.11): `state` goes `running`, `power_cycle`
(every AMS is offline: the user switches each one off and on again, one at a
time), then `done` once every AMS that was online is back; `units_back` and
`units_missing` list the AMS by id meanwhile, `units` says what each id is
(its oams.cfg name, its family, its number on the bridge before and after),
and `message` carries the text for each step. `refused` and `failed` carry a `reason`. Klipper loses every
AMS during the reset; at `done`, run `FIRMWARE_RESTART`.

## Cortex Bridge firmware

On a printer with a Cortex Bridge, the `openams_bridge` Moonraker component
(installed with the bridge relay) lets a UI show the bridge and install its
firmware. It is separate from `oams_manager`: a client discovers it by calling
the status method and treating a "method not found" error as "no bridge".

`server.openams.bridge.status` (HTTP `GET /server/openams/bridge/status`):

```json
{
  "relay": {
    "state": "running",
    "detail": "1 AMS online",
    "bridge": {"serial": "CB0123456789AB", "image": "production"},
    "units": [{"uid": "0a1b2c3d4e5f", "online": true,
               "path": "/dev/oams/0a1b2c3d4e5f"}],
    "update": null
  },
  "bundled": [{"version": 3, "released": "2026-11-01",
               "notes": "...", "ok": true, "problem": ""}],
  "latest": {"version": 3, "released": "2026-11-01", "notes": "...",
             "ok": true, "problem": ""},
  "update_running": false,
  "last_result": null
}
```

`relay` is `null` when the relay is not running. `relay.state` is one of
`starting`, `waiting`, `connecting`, `running`, `updating` or `stopped`, and
`relay.reason` names why it is waiting (`no-bridge`, `bridge-in-update-mode`,
`bridge-fault`, `no-roster`, ...). `latest` is `null` when no package is
bundled. The installed firmware version is not reported yet. `relay_code`
says whether the relay runs the checkout's code: `state` is `current`,
`not-running`, `waiting` (with `detail`: a print or firmware update is running,
or Klipper is not ready), `restarted` (after an OpenAMS update changed it) or
`failed`.

`server.openams.bridge.update` (HTTP `POST /server/openams/bridge/update`,
optional `version`) installs a bundled package, the newest when `version` is
absent, and returns `{"started": true, "version": 3}` at once. It answers 409
while printing, paused or already updating, 404 when no such package is
bundled, and 503 when the relay is not running. Progress arrives as the
`notify_openams_bridge_update` notification, one object per step:

```json
{"event": "accepted", "version": 3}
{"event": "progress", "phase": "writing", "done": 41, "total": 100}
{"event": "result", "ok": true, "version": 3}
```

`phase` is `entering`, `waiting-receiver`, `authenticating`, `writing`,
`restarting` or `done`. A failed result has `ok: false` with `error` (for
example `UpdateModeRefused` when the AMS is busy) and a `message` to show as it
is. After a successful update the component sends `FIRMWARE_RESTART` at once
(Klipper then waits for each AMS), waits up to a minute for every AMS that was
online before the update, and sends `FIRMWARE_RESTART` once more if Klipper
stopped with an AMS still holding the old stop; a client needs to do nothing
more. The status's `last_result` then adds `units_expected`, `units_back`,
`units_missing` (UIDs), `units_text` (for example `2 of 2 AMS back online.`),
`klipper_state` and `klipper_restarts`. Confirm with the user before calling
update: Klipper loses the AMS for about a minute.

## Compatibility rules

Clients must fail closed when `api_version` is absent or unsupported: they
treat OpenAMS as absent rather than reporting an error. They must ignore
unknown fields and check each command's availability separately. While `ready`
is false, clients show status but send no command. A client may display all
lanes, but it must not silently combine independent lanes into a single
current-slot/action value. With several lanes loaded, an unload sent without
`FPS` cannot say which lane it empties, so clients always send `FPS`.

Current master has a single FPS and therefore one active lane. The same API is
designed for the future manager as follows:

- publish one lane entry per FPS;
- attach every unit to its owning lane;
- keep slot ids unique for the snapshot;
- attach each group to exactly one lane;
- route a targeted load by slot id through that lane's runtime;
- use the same advertised high-level commands so a UI never depends on a
  reducer class or hardware-family-specific G-code.

## Regression verification

The regular suite checks the status contract, legacy webhook fields, slot
selection, legacy failure behavior, and importing through an old installation's
individual extras symlinks without installing any new module.

The optional integration suite uses the G-code dispatcher and macro engine from
Klipper commit `57a018ad7bbacde28c35305fd79cb9488bd201db`, with fake hardware.
It compares command/motion traces and final state against klipper_openams master commit
`01de61b6ccf406b8bd17e4ff8a5e1250ec942ac1`, using both unchanged old macros and
the new macros. It also checks validation before motion, within-group slot
changes, error propagation, and sensor failures:

```bash
OPENAMS_KLIPPER_DIR=/path/to/klipper python3 -m pytest -q
```

The checkout must contain the pinned commit. Tests read its committed source
without changing that checkout or accessing a printer. These checks exercise
the real parser/template engine with fake devices; they are not a physical
printer or MCU validation.
