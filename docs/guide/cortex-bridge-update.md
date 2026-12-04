# Update the Cortex Bridge firmware

## What it is, and why

The Cortex Bridge runs its own firmware: the part that talks to your AMS units.
New versions are released as **signed, encrypted packages** that ship with
OpenAMS. Updating OpenAMS brings them to your printer; installing one on the
bridge is a separate step that you start, so it never happens in the middle of
a print.

A package is opaque to your computer. Only the bridge can decrypt it, and its
boot code checks the whole package before it changes anything. It refuses a
package that is damaged, that was not made for this board, or that is not
newer than what it runs. A refused package leaves the installed firmware
untouched.

When you set up a new bridge, update it right after installing OpenAMS
([setup step 5](cortex-bridge-setup.md#5-install-openams)): a bridge can reach
you with older firmware, which may not recognise a newer AMS. After that you
do not have to update. Install a new version when its release note fixes
something you need, or when support asks you to.

## Check whether your bridge is up to date

Update OpenAMS first (Mainsail: **Machine → Update Manager**, entry
`openams`), so it knows about the newest firmware. Then ask the bridge which
version it runs:

```bash
python3 ~/openams/tools/cortex-bridge.py version
```

```text
Cortex Bridge CB0123456789AB
  Installed:  version 7
  Newest:     version 7 (released 2026-11-03), bundled with this OpenAMS
Up to date.
```

`Installed` is what the bridge itself reports; `Newest` is the newest firmware
that came with your OpenAMS. When they differ, the last lines say what to do:

```text
Cortex Bridge CB0123456789AB
  Installed:  version 4
  Newest:     version 7 (released 2026-11-03), bundled with this OpenAMS
Version 7 is available: Stock AMS 1: loads at full speed to the toolhead (about 12 s instead of 17 s) and reads Bambu spool tags.
Install it with `cortex-bridge.py update` while the printer and the AMS are idle.
```

`The bridge runs newer firmware than this OpenAMS bundles` means OpenAMS
itself is out of date: update it from the Update Manager.

Checking changes nothing and does not disturb a print. The same answer
appears in two other places:

- `cortex-bridge.py status`, on its `Firmware:` line, for example
  `version 4; version 7 is available`.
- `cortex-bridge.py firmware`, which lists every bundled version and marks
  the one the bridge runs as `(installed)`.

### When the version is unknown

`Installed:  unknown:` is followed by the reason:

| The reason says | What it means | What to do |
|---|---|---|
| `the bridge has not answered the version request yet` | The relay has just connected | Run `version` again in a few seconds. |
| `the bridge is busy (an AMS is working) ...` | It answers when no AMS is loading, unloading or drying, and no spool is loaded to the toolhead | Unload the loaded spool, or wait until the AMS are idle, and run `version` again. |
| `the bridge did not answer the version request` | The bridge stayed silent | Unplug its USB cable for 10 seconds, plug it back in and try again. If it stays, write a support report (below). |
| `this bridge runs lab (development) firmware ...` | Development firmware has no release number | If you did not expect that, contact support. |
| `the bridge could not read its own identity ...` or `the bridge failed its authenticity check` | The bridge's security check did not pass | Write a support report (below) and contact support. |
| `the bridge answered in a format this OpenAMS does not know` | The bridge's firmware is newer than your OpenAMS | Update OpenAMS. |
| `pyserial is missing ...` | The relay is stopped, and this command cannot open the bridge itself | `sudo systemctl start cortex-bridge`, then try again. |

`version` also tells you when the bridge is not on USB, reports a fault, or
is waiting for firmware after an interrupted update; each message names the
next step.

### For scripts and other tools

`version --json` prints one JSON object and exits with status 0 when the
installed version is known, 1 when it is not. Abridged:

```json
{
 "installed": 4,
 "latest": 7,
 "update_available": true,
 "verdict": "update-available",
 "reason_text": "",
 "serial": "CB0123456789AB"
}
```

`verdict` is one of `up-to-date`, `update-available`, `newer-than-bundled`,
`nothing-bundled` or `unknown`; with `unknown`, `reason_text` is the reason
above. Moonraker answers the same at `GET /server/openams/bridge/status`
(fields `installed`, `verdict`, `update_available` and
`installed_unknown_reason`).

## What you need

- OpenAMS installed with the bridge relay, as in
  [Set up a Cortex Bridge printer](cortex-bridge-setup.md).
- The printer idle: not printing and not paused (and no G-code moving it).
- No AMS operation running: not loading or unloading, and no dryer starting
  or stopping (a dryer that simply runs is fine). Filament may stay loaded:
  the command holds the AMS followers off for the update
  (`OAMSM_UPDATE_HOLD`), so the follower of a loaded lane does not keep the
  bridge busy. Nothing moves the filament.
- USB and 24 V connected for the whole update, which takes about a minute.

## Install it

```bash
python3 ~/openams/tools/cortex-bridge.py update
```

```text
This installs Cortex Bridge firmware version 7 (the bridge runs version 4).
Klipper loses the AMS for about a minute and is restarted afterwards. Keep the bridge powered until it finishes.
Continue? [y/N] y
OpenAMS holds the AMS followers off for the update.
  Asking the bridge to enter update mode
  Waiting for the bridge's update receiver
  The bridge is checking the package (100%)
  Writing the firmware (100%)
  The bridge is restarting
  Done
Installed. Waiting for the AMS to come back...
Klipper restarted (FIRMWARE_RESTART); it connects to each AMS as it comes back.
  0a1b2c3d4e5f (AMS 2 Pro) is back (2 s)
  5f4e3d2c1b0a (AMS HT) is back (3 s)
2 of 2 AMS back online.
The bridge now runs version 7.
Klipper is ready.
```

What happens, in order:

1. The command asks the bridge which version it runs. If that is already the
   newest, it stops there and changes nothing:

   ```text
   The bridge already runs version 7.
   Nothing was changed.
   Nothing to do: the bridge is up to date.
   ```

2. The relay releases the bridge's USB port. Klipper loses the AMS and stops
   with an MCU error; that is expected.
3. The bridge restarts into its update receiver and reads the package twice:
   once to check it, once to write it.
4. The bridge restarts into the new firmware. Klipper is restarted
   (`FIRMWARE_RESTART`) right away, before the AMS are back, and waits for
   each of them.
5. The relay reconnects and the AMS come back one by one, each within a few
   seconds. The command waits for every AMS that was online before the
   update (up to a minute) and says how many are back: `2 of 2 AMS back
   online.` The bridge is asked for its version once more:
   `The bridge now runs version 7.` confirms the install.
6. Klipper is **Ready**. If it stopped instead with `Can not update MCU '...'
   config as it is shutdown` (an AMS still held the stop from before the
   restart), the command sends `FIRMWARE_RESTART` once more, and says so.

**If an AMS is not back**, the command names it:

```text
1 of 2 AMS back after 60 s: 5f4e3d2c1b0a (AMS HT) not yet.
It may still be starting: run `cortex-bridge.py status` in a minute. If it stays offline, check its power (an AMS HT has its own) and cables, then power that AMS off and on; it comes back by itself once it answers.
```

Klipper starts once every AMS in its config answers; when the missing one is
back, press **FIRMWARE RESTART** in Mainsail.

**If Mainsail still says to FIRMWARE_RESTART after the update**, press
**FIRMWARE RESTART** in Mainsail. It is harmless: Klipper reconnects to the
AMS and everything works.

**Check:** `python3 ~/openams/tools/cortex-bridge.py version` says
`Up to date.`

To install a package you were sent rather than a bundled one, give its path:
`cortex-bridge.py update --file ~/bridge-7.oac2`. A file that is not newer than
what the bridge runs is turned down before the bridge is touched.

## If it fails

Nothing you can do here damages the bridge. A failed update prints three
sentences: what happened, what changed (usually nothing), and what to do. A
`Details:` line may follow for support. For example:

```text
Update failed: The bridge is still busy: c5bc6f8de4ae (AMS HT): loading.
The bridge was not asked to update, and the followers re-arm.
The bridge updates only while no AMS operation runs. ...
```

Before the bridge leaves its session the command holds the followers off
and asks the bridge, for up to 10 s, whether an AMS is busy; a bridge still
busy is turned down there, with Klipper untouched. If the update fails after
the bridge left its session, Klipper has lost the AMS: the command brings it
back as after an install (`FIRMWARE_RESTART`, every AMS back), unless the
bridge is left waiting for firmware, whose AMS stay offline until an update
succeeds.

| The first line says | What it means |
|---|---|
| `The bridge is busy: ...` or `The bridge is still busy: ...` | An AMS operation ran (a load or unload, an AMS moving on its own, a dryer starting or stopping, an AMS taking a Bambu Lab firmware update). Nothing changed. |
| `The bridge did not switch to update mode.` | An AMS became busy as the bridge was asked. The bridge was not updated; Klipper is brought back. |
| `The bridge left its firmware, but its update mode did not appear on USB.` | USB trouble during the switch. `status` shows whether it is waiting for firmware. |
| `This file cannot be installed: ...` | The file given with `--file` is not Cortex Bridge firmware, or it is damaged. Nothing was sent. |
| `The bridge checked version N and refused it. It runs version M, so the version is not the reason ...` | The file was made for another board revision, or it is not signed for this bridge. |
| `The transfer to the bridge stopped part-way.` | USB or power was interrupted. |
| `The bridge reports fault F-...` | The bridge's own startup check failed. The code says which. |
| `No Cortex Bridge is visible on USB.` | Cable, port or power. |
| `The bridge accepted the firmware but did not come back on USB.` | It may be installed; reconnect USB and run `version`. Firmware that does not start and takes more than 40 seconds to return to update mode is also reported this way. |
| `The bridge accepted the firmware but came back in update mode: ...` | Either the install did not finish, or the new firmware does not start; the bridge cannot tell which. Running `update` again is safe. If it comes back in update mode again, send support the report. |
| `The bridge already holds version N, installed during the wait, but did not come back on USB running it.` | `update --wait` installed the firmware, and nothing came back on USB before the wait ended, or the bridge refused the same firmware again after a replug (firmware that does not start, or one without the USB port OpenAMS uses). Only newer firmware helps. Unplug its USB cable and plug it back in; it then offers its update mode within 10 minutes. Exit code 3. |
| `The bridge installed version N but does not start it: ...` | The firmware is installed, but it does not run on this bridge, which went back to update mode and refuses the same firmware again. Only newer firmware helps. `update --wait` exits with code 3 here. |
| `More than one Cortex Bridge is connected.` | Leave only the one to update. |
| `The printer is printing.` or `The printer is paused.` | Finish or cancel the print first. |
| `Another update is running on this bridge.` | The relay is installing firmware, or another `update` runs. Wait for it to finish. |

The sentences after the first line say what to do in each case.

Stopping an update with Ctrl-C (exit code 130), or with `kill` (SIGTERM,
exit code 143), says where it stopped (before the bridge wrote anything,
while it wrote, or after); running the update again is safe. An update
started in the background by a script ignores Ctrl-C, as background
commands do; stop it with `kill`.

After an interrupted update the bridge waits for firmware, the AMS stay
offline, and `version` says `the bridge is waiting for firmware`. The bridge
keeps waiting for a complete package, so running `update` again finishes the
job.

To send support everything they need, run
`python3 ~/openams/tools/cortex-bridge.py support`; the report includes the
version the bridge reported and the result of the last update
([the support report](support-report.md)).

## A bridge that does not start, or that the relay cannot reach

From firmware 60 a bridge brings itself back: if it fails to start three
times in a row, or no computer talks to it for a while, it offers its update
mode on USB by itself, for 30 seconds at a time. When the relay sees that,
it waits 3 seconds and installs the firmware bundled with OpenAMS, logs it,
and shows it in `status`. After an install that did not finish, or a
refusal, it tries again after 30 seconds, then 1, 2, 5 and 10 minutes. Once
the bridge has refused the same package three times, the relay offers it
only once a day. After a repair, or to have it try again at once:

```bash
python3 ~/openams/tools/cortex-bridge.py forget-refusals
```

The relay installs only on the bridge it last served (for three weeks after
it last saw it). After replacing a bridge with one that can only offer its
update mode, add `--served`, or bring it back with `update --wait --serial`.

To bring a bridge back yourself, for example with firmware from support:

```bash
python3 ~/openams/tools/cortex-bridge.py update --wait
```

It waits up to 30 minutes (`--wait 5400` for 90) and installs the moment
the bridge offers its update mode. If the bridge still runs, it asks it to
switch first; if that is refused, it keeps the bridge's port open without
sending anything, and the bridge offers its update mode within 5 minutes.
If nothing happens, unplug the bridge's USB cable and plug it back in: it
then offers its update mode within 10 minutes. While an AMS dryer runs, the
bridge waits for the dry for up to an hour before it offers its update mode
by itself (it then stops the dryer first); stop the dryer to have it offer
sooner, or give `update` a longer `--wait`. With more than one bridge
attached, or known to this printer, add `--serial <serial number>`. While
`update` runs, the relay keeps off the bridge, so Klipper has no AMS until
it finishes. It refuses to start while the printer prints or is paused; if
the bridge is not working anyway, `--force` waits all the same.

## Where to go next

- [Set up a Cortex Bridge printer](cortex-bridge-setup.md#troubleshooting) —
  everything else that can go wrong, and the support report.
- [The Cortex Bridge board](cortex-bridge-hardware.md) — connectors and LEDs.
