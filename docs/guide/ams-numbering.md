# Reset the AMS numbering

Behind a Cortex Bridge, each AMS has a number on the bridge (its index), as
on a Bambu Lab printer: the [support report](support-report.md) shows it, and
`ams-firmware update --unit` takes it. Resetting the numbering does what the
printer's **Reset ID** does: the bridge forgets every AMS, you switch each one
off and on again, and they come back numbered from the lowest free number.

This resets every AMS at once: they share one daisy-chained cable. There is
no resetting a single AMS.

Klipper finds each AMS by its own id (`/dev/oams/<id>` in `oams.cfg`), not by
its number, so `oams.cfg` needs no change. Only the number changes.

It needs Cortex Bridge firmware 42 or later
([update the bridge](cortex-bridge-update.md) first), no print running or
paused, no filament loaded or partly fed on any AMS, and no dryer running.

## From a shell

```
python3 ~/openams/tools/cortex-bridge.py ams-reset-ids
```

It shows what happens and asks before it starts (`--yes` skips the
question):

> Resetting AMS numbering. This resets every AMS at once: they share one
> daisy-chained cable. In a few seconds every AMS goes offline; that is
> expected. Then switch each AMS off and on again, one at a time, in the order
> you want them numbered; wait for each to come back before the next. OpenAMS
> shows the new numbering when they are back.

Then:

1. The bridge resets the numbering, and every AMS goes offline. Klipper loses
   them, as with any AMS power cycle.
2. When it says so, switch each AMS off and on again. An AMS does not come
   back by itself: each one needs its power cycle. The command names each AMS
   as it comes back; wait for that line before you switch the next one. AMS
   switched on together are numbered in whatever order they answer.
3. Once every AMS is back, it prints each one with its family, its new number
   and the number it had, then restarts Klipper (`FIRMWARE_RESTART`).

After 10 minutes it names the AMS still missing and keeps waiting while you
are at the terminal; Ctrl-C stops it. It restarts Klipper only when every AMS
is back, because Klipper started without one stays stopped after it returns.
When it stops early, press **FIRMWARE RESTART** in Mainsail once every AMS is
back.

**Check:** `cortex-bridge.py status` lists every AMS online.

## From Klipper

```
OAMSM_RESET_AMS_IDS
```

says what happens, and

```
OAMSM_RESET_AMS_IDS CONFIRM=1
```

starts it. The console shows the steps: the text above when the bridge
starts, then the moment to switch each AMS off and on again. Klipper loses
every AMS meanwhile. `cortex-bridge.py status` in a shell shows which are
back; once they all are, press **FIRMWARE RESTART**.

`OAMSM_RESET_AMS_IDS` is refused, with the reason, while a print runs or is
paused, while a lane holds filament, during a bridge update
(`OAMSM_UPDATE_HOLD`) and while a dryer runs. The bridge can refuse too: when
an AMS is busy, when filament is still partly fed, or when it is not in
control of the AMS line (another printer or bridge connected to it).

## Afterwards

`cortex-bridge.py ams-firmware update` reads the AMS list from the bridge
each time it runs, so `--unit` takes the new numbers straight away. Naming an
AMS by its id works before and after a reset.
