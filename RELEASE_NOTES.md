# OpenAMS mainboard firmware 3.0.0-beta (early access)

> **Early access.** This board and its firmware have been in use for a long time, but 3.0.0 changes a lot, and it has not run in an AMS yet: the OpenAMS 1 mainboard is a legacy product, and we no longer keep a complete test setup for it. We ran Klipper and OpenAMS against a bare board (revision 1.4.3, powered over USB) with simulated sensors and filament: loads, unloads, the follower, calibration, a spool running out, jams, stops, crashes, a Klipper that dies in the middle of a load, and bootloader updates, including interrupted ones. Real motors, sensors, filament, tag readers and a real CAN bus have not been tested, so your reports matter.
>
> - Try it without filament first: check that Klipper connects and that the bays show the right state. Then stay with the printer for the first loads, unloads and tool changes, and be ready to switch the AMS off.
> - Install it only if you can reach the board's USB-C connector and buttons, in case it has to be recovered over USB.
> - If you depend on your printer, stay on 2.0.26.3, the current stable version.

For the OpenAMS 1 mainboard (STM32F072), the board that replaces the controller inside an AMS 1. It does not apply to units connected through a Cortex Bridge.

**Before you install:** update OpenAMS on the Klipper computer. If your printer has several OpenAMS mainboards, give them all the same version. Your `oams.cfg` does not need to change.

**Please report problems.** An AI agent on your printer can collect the facts and write the report for you: ask it to follow [report.agents.md](https://github.com/OpenAMSOrg/openams/blob/main/report.agents.md). It shows you everything before anything is posted. You can also open an [issue](https://github.com/OpenAMSOrg/openams/issues) or write in the OpenAMS Discord. Attach the file that `python3 ~/openams/tools/cortex-bridge.py support` writes, not your raw `klippy.log`, which can contain private keys.

## Why 3.0.0

Earlier versions kept track of the board's operation in several places that could disagree, so a motor could start, or keep running, when it should not. In 3.0.0 one part of the firmware decides every motion, and nothing else can change that state.

The host software still owns the motion decisions. The limits on the board are a backstop for when the host does not stop an operation.

## Motion

- Changing the PID values never starts the follower. It used to be able to start it during an unload or after a stop.
- Inserting a spool no longer moves a lane that is already loaded. It could pull at the filament being printed.
- A follower stop always takes effect, also while a new spool is being positioned.
- An unload uses the bay that was loaded. With filament in two bays, it used to take the lowest one.
- The follower stops when an unload or a hub sensor calibration fails.
- A load or calibration is refused at once when filament is already in the hub, and the follower keeps running. A load from an empty bay is still refused at once.
- Nothing starts during a Klipper shutdown, or by itself when the shutdown is cleared.
- A follower running in reverse stops when the host has been silent for 10 seconds.
- A feeder sensor must be steady for 50 ms before an inserted spool counts.
- The limits from 2.0.26.3 remain as a backstop: 3 seconds without movement and 60 seconds for each operation.

## Communication

- A corrupted CAN message is now detected and sent again. Before, a command could be lost without notice, or run twice.
- An unplugged or failing CAN bus no longer delays the motor control.
- CAN messages that arrive quickly while the board has no node ID are no longer lost. That could make a bootloader update fail. OpenAMS now also sends those messages more slowly, so boards with older firmware can update their bootloader too.
- The result of an operation is sent again if the bus was down when it finished.
- OpenAMS can now match each result to the operation it asked for, and gets an answer to every follower request.

## Reliability

- If the firmware crashes or hangs, the motors are switched off and the board restarts.
- Digital outputs follow Klipper's `max_duration` and default value.
- The RFID readers can share pins and follow Klipper's SPI timing.
- The version reads `oams_3.0.0-beta`, in the Machine page of Mainsail and in `klippy.log`.

## KanCan bootloader 1.5.0 (optional)

You do not need it to run 3.0.0-beta. A board that updates normally with the bootloader it has can stay on it. It mainly helps boards on KanCan 1.3.0 or older.

- If the firmware keeps failing to start, the bootloader waits half a second for an update before it tries again.
- It checks its own image with a built-in checksum, so a damaged or wrong file is refused.
- It copes better with lost and corrupted CAN messages during an update.
- It starts the firmware even if the end of an older, larger version is still in flash. KanCan 1.4.0 then stays in the bootloader, so erase the whole chip when you flash over USB.

Install 3.0.0-beta first, because the running firmware does the copying. With 3.0.0-beta, an update that loses power continues at the next start, except in two short moments of about 30 ms and 80 ms. A power loss in one of those needs a recovery over USB. Updating only the firmware does not carry that risk.

The firmware also protects itself, whichever bootloader you have: after 5 failed starts in a row, the board goes to the bootloader and waits for an update, instead of restarting forever.

## Installing

See [Updating the OpenAMS mainboard over CAN](https://openams.si-forge.com/en/upgrading-mainboard-remotely).

To go back to the stable version, flash `oams_2.0.26.3.bin` in the same way. We tested the update and the way back in a simulated board, with KanCan 1.4.0 and 1.5.0.

## Files

| File | For |
|---|---|
| `oams_3.0.0-beta.bin` | Updating over CAN |
| `kancan_1.5.0.bin` | Optional bootloader update |
| `kancan_1.5.0_oams_3.0.0-beta.bin` | New boards, and recovery over USB |
| `SHA256SUMS` | Checksums; `sha256sum -c SHA256SUMS` checks the files |
