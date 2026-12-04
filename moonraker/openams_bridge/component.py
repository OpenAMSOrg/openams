# SPDX-License-Identifier: MIT
"""The Cortex Bridge in Moonraker: status and firmware update for the UIs.

Endpoints (each is also a JSON-RPC method, e.g. ``server.openams.bridge.status``):

GET  /server/openams/bridge/status
    The relay's status file, the firmware bundled with this OpenAMS checkout,
    whether an update is running, and the firmware version the bridge runs:
    ``installed`` (a number, or null when unknown), ``verdict`` ("up-to-date",
    "update-available", "newer-than-bundled", "nothing-bundled" or
    "unknown"), ``update_available`` (true, false or null) and
    ``installed_unknown_reason`` (plain words when ``installed`` is null).
POST /server/openams/bridge/update   [version=<n>]
    Install a bundled package (the newest when no version is given). Refused
    while Klipper is printing or paused, and when the bridge already runs that
    version or a newer one. Progress is broadcast as the
    ``notify_openams_bridge_update`` notification, one message per step,
    ending with ``{"event": "result", "ok": ...}``; a failed result carries
    ``summary``, ``outcome`` and ``action`` sentences for the UI to show.
    After an install Klipper is restarted at once, and the component waits
    for every AMS that was online before the update; ``last_result`` in the
    status then adds ``units_expected``, ``units_back``, ``units_missing``,
    ``units_text`` (e.g. "2 of 2 AMS back online."), ``klipper_state`` and
    ``klipper_restarts``.

After an OpenAMS update the component keeps the bridge relay on the new
code: a relay whose code no longer matches the checkout is restarted once
nothing would be interrupted (no print printing or paused, no firmware
update, Klipper not starting), then Klipper gets FIRMWARE_RESTART if it used
the AMS. ``restart_relay: False`` turns that off; the status reports it as
``relay_code``. At start it also corrects the ``[update_manager openams]``
entry's managed_services once (cortex_bridge.moonraker_conf), and splits the
relay's name off a service name an earlier installer glued it to in
moonraker.asvc (cortex_bridge.moonraker_asvc).

The bridge stops an AMS whose Klipper went quiet for 4 s, as across a
Klipper restart, and the next Klipper start then stops with "Can not update
MCU '<ams>' config as it is shutdown". A restart of the relay closes the AMS
ports under Klipper, which shuts down with "Lost communication with MCU
'<ams>'". For an MCU on a bridge port the component sends the FIRMWARE_RESTART
that clears either, within seconds (Klipper's state is read every 2 s; for a
lost port, once the relay runs and the unit is back), and says afterwards in
the console why it restarted Klipper. It never acts for another MCU, nor on a
lost port while a print was running. Automatic restarts stop, with a
warning for the user, after three in ten minutes that leave the error in
place, or six in ten minutes whatever came of them.

The relay service does the USB work; this component only reads its status
file and talks to its control socket. It registers endpoints with plain
string request types so it imports nothing from Moonraker itself.
"""

import asyncio
import json
import logging
from pathlib import Path
import re
import sys
import time

_LOGGER = logging.getLogger(__name__)

RUN_DIR = "/run/cortex-bridge"
EVENT_NAME = "openams_bridge:update"
NOTIFY_NAME = "openams_bridge_update"
VERSION_BACK_SECONDS = 30.0
RELAY_SERVICE = "cortex-bridge"
RELAY_FIRST_CHECK_SECONDS = 30.0
RELAY_CHECK_SECONDS = 60.0
RELAY_BACK_SECONDS = 60.0
# Klipper stopped by the bridge (a Klipper or relay restart): how often its
# state is read, how long a lost port waits for the relay and its unit, and
# the loop guard (automatic restarts that left the error in place).
WATCH_SECONDS = 2.0
LOST_PORT_WAIT_SECONDS = 60.0
# Restarts that left the error in place. The normal path after a relay
# restart already costs one (the first FIRMWARE_RESTART meets the start
# error), so this must stay at 3 or more.
LOOP_LIMIT = 3
# All automatic restarts, whatever came of them: a port that drops, comes
# back and drops again reaches ready each time but is still a loop.
LOOP_LIMIT_ALL = 6
LOOP_WINDOW_SECONDS = 600.0
RECOVERY_WARNING_ID = "openams_bridge_recovery"
KLIPPER_SETTLE_SECONDS = 5.0    # the old Klipper exits after FIRMWARE_RESTART
KLIPPER_READY_SECONDS = 60.0
POLL_SECONDS = 1.0


def _openams_root() -> Path:
    # This package lives at <openams>/moonraker/openams_bridge and is linked
    # into Moonraker's components folder; resolve the link to find OpenAMS.
    return Path(__file__).resolve().parents[2]


def _on_path():
    root = str(_openams_root())
    if root not in sys.path:
        sys.path.insert(0, root)


def _firmware():
    _on_path()
    from cortex_bridge import firmware
    return firmware


def _bridge_info():
    _on_path()
    from cortex_bridge import bridge_info
    return bridge_info


def _reconnect():
    _on_path()
    from cortex_bridge import reconnect
    return reconnect


def _code_version():
    _on_path()
    from cortex_bridge import code_version
    return code_version


def _moonraker_conf():
    _on_path()
    from cortex_bridge import moonraker_conf
    return moonraker_conf


def _moonraker_asvc():
    _on_path()
    from cortex_bridge import moonraker_asvc
    return moonraker_asvc


def _running_firmware(relay):
    """The relay's firmware object while a bridge session is up."""
    relay = relay or {}
    if relay.get("state") not in ("running", "connecting"):
        return None
    return relay.get("firmware")


class OpenAmsBridge:
    def __init__(self, config):
        self.server = config.get_server()
        self.run_dir = Path(config.get("run_dir", RUN_DIR))
        self.restart_klipper = config.getboolean("restart_klipper", True)
        self.restart_relay = config.getboolean("restart_relay", True)
        self.relay_task = None
        self.relay_code = {"state": "unchecked", "detail": "",
                           "restarted": None}
        self.watch_task = None
        # The recovery of a Klipper the bridge stopped (check_klipper).
        self.print_state = None        # print_stats while Klipper was ready
        self.recovery_failures = []    # times of restarts that did not clear
        self.recovery_restarts = []    # times of every automatic restart
        self.recovery_given_up = False
        self.recovery_note = None      # said in the console once ready
        self.last_recovery = None
        self.own_restart = False       # check_relay or an update restarts
        # Where `cortex-bridge.py support --submit` may send a support report
        # (cortex_bridge/support_submit.py), after asking. Unset by default;
        # read here so Moonraker accepts the option. This component sends
        # nothing.
        self.support_url = config.get("support_url", None)
        self.update_task = None
        self.last_result = None
        self.server.register_notification(EVENT_NAME, NOTIFY_NAME)
        self.server.register_endpoint(
            "/server/openams/bridge/status", ["GET"], self._handle_status)
        self.server.register_endpoint(
            "/server/openams/bridge/update", ["POST"], self._handle_update)

    # -- status -----------------------------------------------------------

    def read_relay_status(self):
        try:
            return json.loads((self.run_dir / "status.json").read_text())
        except (OSError, ValueError):
            return None

    def bundled(self):
        try:
            packages = _firmware().bundled_packages()
        except Exception as error:  # a broken manifest must not break status
            _LOGGER.warning("openams_bridge: firmware manifest: %s", error)
            return []
        return [
            {key: package.get(key) for key in
             ("version", "file", "released", "notes", "ok", "problem")}
            for package in packages
        ]

    async def _handle_status(self, web_request):
        bundled = self.bundled()
        latest = next((p for p in bundled if p["ok"]), None)
        relay = self.read_relay_status()
        firmware = _running_firmware(relay)
        info = _bridge_info()
        comparison = info.compare(firmware, bundled)
        return {
            "relay": relay,
            "bundled": bundled,
            "latest": latest,
            "installed": comparison["installed"],
            "verdict": comparison["verdict"],
            "update_available": None if comparison["installed"] is None or
            latest is None else comparison["verdict"] == "update-available",
            "installed_unknown_reason": "" if comparison["installed"]
            is not None else info.unknown_reason(firmware),
            "update_running": self.update_task is not None and
            not self.update_task.done(),
            "last_result": self.last_result,
            "relay_code": self.relay_code,
            "recovery": self.last_recovery,
        }

    # -- the relay after an OpenAMS update ----------------------------------

    async def component_init(self):
        self.fix_update_entry()
        self.fix_allowed_services()
        if self.restart_relay:
            self.relay_task = self.server.get_event_loop().create_task(
                self._watch_relay())
        if self.restart_klipper:
            self.watch_task = self.server.get_event_loop().create_task(
                self._watch_klipper())

    def fix_update_entry(self):
        """Correct the OpenAMS update entry's managed_services once; Moonraker
        reads it at its next start."""
        try:
            path = self.server.get_app_args().get("config_file")
        except Exception:
            return None
        if not path:
            return None
        try:
            result = _moonraker_conf().fix_file(path)
        except Exception as error:
            _LOGGER.warning("openams_bridge: could not check the OpenAMS "
                            "update entry: %s", error)
            return None
        if result["changed"]:
            _LOGGER.info("openams_bridge: the OpenAMS update entry now has "
                         "'%s' (the old file is kept as %s); it applies "
                         "from Moonraker's next start", result["line"],
                         result["backup"])
        return result

    def fix_allowed_services(self):
        """Repair moonraker.asvc once (an earlier installer glued the relay's
        name to the last service); Moonraker reads it at its next start."""
        try:
            data_path = self.server.get_app_args().get("data_path")
        except Exception:
            return None
        if not data_path:
            return None
        path = Path(data_path) / "moonraker.asvc"
        try:
            result = _moonraker_asvc().repair(path)
        except Exception as error:
            _LOGGER.warning("openams_bridge: could not check %s: %s", path,
                            error)
            return None
        if result["changed"]:
            _LOGGER.info("openams_bridge: %s has one service name per line "
                         "again (the old file is kept as %s); it applies "
                         "from Moonraker's next start", path,
                         result["backup"])
        return result

    async def _watch_relay(self):
        await asyncio.sleep(RELAY_FIRST_CHECK_SECONDS)
        while True:
            try:
                await self.check_relay()
            except Exception as error:
                _LOGGER.warning("openams_bridge: relay check failed: %s",
                                error)
            await asyncio.sleep(RELAY_CHECK_SECONDS)

    async def _watch_klipper(self):
        while True:
            try:
                await self.check_klipper()
            except Exception as error:
                _LOGGER.warning("openams_bridge: Klipper check failed: %s",
                                error)
            await asyncio.sleep(WATCH_SECONDS)

    async def check_klipper(self):
        """One look at Klipper. Stopped by the bridge (an MCU on a bridge
        port: its stop held over a Klipper restart, or its port lost with a
        relay restart), it gets the FIRMWARE_RESTART that clears it. Returns
        what was found or done; None when there is nothing for it."""
        if self.own_restart or (self.update_task is not None and
                                not self.update_task.done()):
            return "busy"
        klippy_apis = self.server.lookup_component("klippy_apis", None)
        if klippy_apis is None:
            return None
        try:
            info = await klippy_apis.get_klippy_info()
        except Exception:
            return None
        state = info.get("state")
        message = info.get("state_message", "") or ""
        if state == "ready":
            await self._klipper_ready()
            return "ready"
        if state not in ("error", "shutdown"):
            return state
        found = self._stopped_by_bridge(state, message,
                                        info.get("config_file"))
        if found is None:
            return None
        kind, mcu, uid = found
        if self.recovery_given_up:
            return "given-up"
        if kind == "lost":
            if await self._print_at_stop():
                if self.recovery_note != "printing":
                    self.recovery_note = "printing"
                    _LOGGER.info("openams_bridge: Klipper lost %s during a "
                                 "print; no automatic restart (%s)", mcu,
                                 _reconnect().first_line(message))
                return "printing"
            if not await self._unit_back(uid):
                return "waiting"
            # That took up to a minute: look again. The user may have run
            # FIRMWARE_RESTART, or a bridge update may have started.
            if self.own_restart or (self.update_task is not None and
                                    not self.update_task.done()):
                return "busy"
            try:
                info = await klippy_apis.get_klippy_info()
            except Exception:
                return None
            again = self._stopped_by_bridge(
                info.get("state"), info.get("state_message", "") or "",
                info.get("config_file"))
            if again is None or again[:2] != (kind, mcu):
                return "changed"
            message = info.get("state_message", "") or ""
        now = time.monotonic()
        self.recovery_failures = [
            t for t in self.recovery_failures
            if now - t < LOOP_WINDOW_SECONDS]
        self.recovery_restarts = [
            t for t in self.recovery_restarts
            if now - t < LOOP_WINDOW_SECONDS]
        if len(self.recovery_failures) >= LOOP_LIMIT or \
                len(self.recovery_restarts) >= LOOP_LIMIT_ALL:
            return self._give_up(mcu, message)
        reason = _reconnect().first_line(message)
        _LOGGER.info("openams_bridge: Klipper %s (%s); FIRMWARE_RESTART",
                     "started with %s still stopped by the bridge" % mcu
                     if kind == "at-start" else
                     "lost %s when the bridge relay restarted" % mcu, reason)
        if self.recovery_note in (None, "printing") or \
                self.last_recovery is None:
            # The first stop of this episode is the reason the console gets
            # once Klipper is ready, whatever the restarts meet on the way.
            self.recovery_note = reason
            self.last_recovery = {
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "mcu": mcu, "kind": kind, "reason": reason, "restarts": 0,
                "result": None}
        self.last_recovery["restarts"] += 1
        self.recovery_restarts.append(now)
        if not await self._firmware_restart():
            self.recovery_failures.append(now)
            self.last_recovery["result"] = "not sent"
            return "not sent"
        state, _ = await self._klipper_settled()
        self.last_recovery["result"] = state
        if state != "ready":
            self.recovery_failures.append(time.monotonic())
        else:
            await self._klipper_ready()
        return state

    def _stopped_by_bridge(self, state, message, printer_cfg):
        """("at-start" | "lost", mcu, uid) when Klipper stopped because of an
        MCU on a bridge port; None otherwise."""
        reconnect = _reconnect()
        if state == "error" and reconnect.SHUTDOWN_AT_START in message:
            kind = "at-start"
        elif reconnect.LOST_COMMUNICATION in message:
            kind = "lost"
        else:
            return None
        match = re.search(r"MCU '([^']+)'", message)
        if match is None:
            return None
        uid = self._bridge_mcus(printer_cfg).get(match.group(1))
        if uid is None:
            return None
        return kind, match.group(1), uid

    async def _print_at_stop(self):
        """Whether a print ran when the port was lost: print_stats read while
        Klipper was ready (every 2 s), or read now. A shutdown ends an SD
        print as "paused", or "error" when its last command failed; an
        "error" counts unless the last read while ready was already "error"
        (an old print's)."""
        now = await self._printer_state()
        if self.print_state in ("printing", "paused") or \
                now in ("printing", "paused"):
            return True
        return now == "error" and self.print_state != "error"

    async def _unit_back(self, uid):
        """The relay runs and lists the unit online again, within
        LOST_PORT_WAIT_SECONDS."""
        deadline = time.monotonic() + LOST_PORT_WAIT_SECONDS
        while True:
            status = self.read_relay_status() or {}
            if status.get("state") == "running" and \
                    uid in _reconnect().online_uids(status):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(POLL_SECONDS)

    async def _klipper_settled(self):
        """Klipper after a FIRMWARE_RESTART: (its state, message) once ready,
        in error or shut down, or at KLIPPER_READY_SECONDS."""
        await asyncio.sleep(KLIPPER_SETTLE_SECONDS)
        deadline = time.monotonic() + KLIPPER_READY_SECONDS
        while True:
            state, message = await self._klippy_state()
            if state in ("ready", "error", "shutdown") or \
                    time.monotonic() >= deadline:
                return state, message
            await asyncio.sleep(POLL_SECONDS)

    async def _klipper_ready(self):
        """Klipper is ready: the loop guard starts over, a warning the guard
        left is withdrawn, the print state is kept for the next shutdown, and
        an automatic restart is explained in the console once."""
        self.recovery_failures = []
        if self.recovery_given_up:
            # The user brought Klipper back: the guard starts over.
            self.recovery_given_up = False
            self.recovery_restarts = []
            remove = getattr(self.server, "remove_warning", None)
            if remove is not None:
                remove(RECOVERY_WARNING_ID)
        state = await self._printer_state()
        if state is not None:       # a failed read keeps what was known
            self.print_state = state
        note, self.recovery_note = self.recovery_note, None
        if note and note != "printing":
            self._console(
                "OpenAMS restarted Klipper (FIRMWARE_RESTART) after: %s"
                % note)

    def _give_up(self, mcu, message):
        self.recovery_given_up = True
        reason = _reconnect().first_line(message)
        text = ("OpenAMS: Klipper keeps stopping after automatic restarts "
                "(%s); no more automatic restarts. Check the AMS behind the "
                "Cortex Bridge, then run FIRMWARE_RESTART." % reason)
        _LOGGER.warning("openams_bridge: %s", text)
        add = getattr(self.server, "add_warning", None)
        if add is not None:
            add(text, warn_id=RECOVERY_WARNING_ID, log=False)
        if self.last_recovery is not None:
            self.last_recovery = dict(self.last_recovery, result="given-up")
        return "given-up"

    def _console(self, text):
        """A console line from Moonraker itself, as its announcements are
        sent: kept in the G-code store, so Mainsail shows it after a reload
        too, and needing no Klipper section."""
        _LOGGER.info("openams_bridge: %s", text)
        try:
            self.server.send_event("server:gcode_response", "// " + text)
        except Exception as error:
            _LOGGER.info("openams_bridge: not in the console: %s", error)

    @staticmethod
    def _bridge_mcus(printer_cfg):
        """{[mcu] name: unit uid} for the MCUs on a bridge port in Klipper's
        config folder."""
        if not printer_cfg:
            return {}
        _on_path()
        from cortex_bridge import config as bridge_config
        names = {}
        for path in Path(printer_cfg).expanduser().parent.glob("*.cfg"):
            try:
                names.update(bridge_config.bridge_ports(
                    path.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
        return names

    def _relay_state(self, state, detail="", **extra):
        self.relay_code = dict(self.relay_code, state=state, detail=detail,
                               **extra)
        return state

    async def check_relay(self):
        """One look. A relay running older code than the checkout (an
        OpenAMS update changed it) is restarted, but only when nothing would
        be interrupted; then Klipper gets FIRMWARE_RESTART if it used the AMS
        ports (it lost them). Returns what was found or done."""
        status = self.read_relay_status() or {}
        outdated = _code_version().outdated(status)
        if not outdated:
            return self._relay_state(
                "current" if outdated is False else "not-running")
        if (self.update_task is not None and not self.update_task.done()) \
                or status.get("state") == "updating" \
                or status.get("ams_update"):
            return self._relay_state("waiting", "a firmware update is running")
        state, _ = await self._klippy_state()
        if state not in ("ready", "error", "shutdown"):
            return self._relay_state("waiting", "Klipper is not ready")
        if state == "ready" and \
                await self._printer_state() not in ("standby", "complete",
                                                    "cancelled", "error"):
            return self._relay_state("waiting", "a print is running")
        machine = self.server.lookup_component("machine", None)
        if machine is None:
            return self._relay_state("waiting", "no machine component")
        reconnect = _reconnect()
        in_use = reconnect.online_uids(status)
        _LOGGER.info("openams_bridge: the bridge relay runs OpenAMS code from "
                     "before an update; restarting it")
        self.own_restart = True
        try:
            return await self._restart_relay(machine, status, in_use)
        finally:
            self.own_restart = False

    async def _restart_relay(self, machine, status, in_use):
        reconnect = _reconnect()
        try:
            await machine.do_service_action("restart", RELAY_SERVICE)
        except Exception as error:
            return self._relay_state("failed", str(error))
        if not await self._wait_relay_current():
            return self._relay_state(
                "failed", "the relay did not come back on the new code")
        restarted = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if not in_use or not self.restart_klipper:
            return self._relay_state("restarted", restarted=restarted)
        # Klipper lost every AMS port with the old relay.
        seen = await self._wait_for_units(in_use)
        klipper = None
        if await self._firmware_restart():
            klipper, _ = await self._klipper_after_restart(seen["missing"])
        _LOGGER.info("openams_bridge: relay restarted; %s Klipper is %s",
                     " ".join(reconnect.summary(in_use, seen, seen["waited"])),
                     klipper)
        return self._relay_state("restarted", restarted=restarted,
                                 klipper_state=klipper)

    async def _wait_relay_current(self):
        deadline = time.monotonic() + RELAY_BACK_SECONDS
        while time.monotonic() < deadline:
            if _code_version().outdated(self.read_relay_status()) is False:
                return True
            await asyncio.sleep(POLL_SECONDS)
        return False

    # -- update -----------------------------------------------------------

    async def _printer_state(self):
        klippy_apis = self.server.lookup_component("klippy_apis", None)
        if klippy_apis is None:
            return None
        try:
            result = await klippy_apis.query_objects({"print_stats": None})
        except Exception:
            return None
        return result.get("print_stats", {}).get("state")

    async def _handle_update(self, web_request):
        if self.update_task is not None and not self.update_task.done():
            raise self.server.error("A bridge update is already running", 409)
        state = await self._printer_state()
        if state in ("printing", "paused"):
            raise self.server.error(
                "The printer is %s; update the bridge when it is idle" % state,
                409)
        version = web_request.get_int("version", None)
        packages = [p for p in _firmware().bundled_packages() if p["ok"]]
        if version is not None:
            packages = [p for p in packages
                        if int(p.get("version") or 0) == version]
        if not packages:
            raise self.server.error(
                "No matching bridge firmware is bundled with this OpenAMS",
                404)
        package = packages[0]
        firmware = _running_firmware(self.read_relay_status()) or {}
        if firmware.get("state") == "known" and \
                int(package.get("version") or 0) <= int(firmware["version"]):
            raise self.server.error(
                "The bridge already runs version %s; there is nothing to "
                "install" % firmware["version"]
                if int(package.get("version") or 0) == firmware["version"]
                else "The bridge runs version %s, newer than version %s; "
                "there is nothing to install"
                % (firmware["version"], package.get("version")), 409)
        if not (self.run_dir / "control.sock").exists():
            raise self.server.error("The Cortex Bridge relay is not running",
                                    503)
        # The units to wait for once the bridge is back: all that run now.
        expected = _reconnect().expected_uids(self.read_relay_status())
        self.update_task = self.server.get_event_loop().create_task(
            self._run_update(package, expected))
        return {"started": True, "version": package.get("version")}

    def _broadcast(self, message):
        self.server.send_event(EVENT_NAME, message)

    async def _run_update(self, package, expected=()):
        final = {"event": "result", "ok": False, "error": "no-reply",
                 "message": "the relay closed the connection"}
        try:
            reader, writer = await asyncio.open_unix_connection(
                str(self.run_dir / "control.sock"))
            request = {"method": "update", "file": package["path"],
                       "source": "bundled"}
            writer.write((json.dumps(request) + "\n").encode("utf-8"))
            await writer.drain()
            accepted = False
            while True:
                line = await reader.readline()
                if not line:
                    break
                message = json.loads(line.decode("utf-8"))
                self._broadcast(message)
                if message.get("event") == "accepted":
                    # The relay left the bridge session: Klipper loses the
                    # AMS from here on, whatever the result.
                    accepted = True
                if message.get("event") == "result":
                    final = message
            writer.close()
            if not final.get("ok") and accepted and \
                    final.get("post_state") not in ("receiver", "fault"):
                # Nothing installed, but Klipper lost the AMS: bring it back
                # as after an install. A bridge left waiting for firmware
                # keeps its AMS offline until an update succeeds.
                restarted = self.restart_klipper and \
                    await self._firmware_restart()
                seen = await self._wait_for_units(list(expected))
                final = dict(final, units_expected=list(expected),
                             units_back=seen["back"],
                             units_missing=seen["missing"],
                             units_text=" ".join(_reconnect().summary(
                                 list(expected), seen, seen["waited"])))
                if restarted:
                    state, restarts = await self._klipper_after_restart(
                        seen["missing"])
                    final = dict(final, klipper_state=state,
                                 klipper_restarts=restarts)
            if final.get("ok") and final.get("changed", True):
                # Klipper is restarted now, before the AMS are back: the
                # Klipper that ran through the install keeps sending to their
                # ports, and once they were back it left one stopped ("Can not
                # update MCU '...' config as it is shutdown"). Started now,
                # Klipper waits for each AMS port to answer.
                restarted = self.restart_klipper and \
                    await self._firmware_restart()
                seen = await self._wait_for_units(list(expected))
                reconnect = _reconnect()
                final = dict(
                    final, units_expected=list(expected),
                    units_back=seen["back"], units_missing=seen["missing"],
                    units_text=" ".join(reconnect.summary(
                        list(expected), seen, seen["waited"])))
                firmware = await self._wait_for_version()
                if firmware and firmware.get("state") == "known":
                    final = dict(final, installed_version=firmware["version"])
                if restarted:
                    state, restarts = await self._klipper_after_restart(
                        seen["missing"])
                    final = dict(final, klipper_state=state,
                                 klipper_restarts=restarts)
        except Exception as error:
            final = {"event": "result", "ok": False,
                     "error": error.__class__.__name__,
                     "message": str(error)}
            self._broadcast(final)
        self.last_result = final

    async def _wait_for_units(self, expected):
        """Every unit in ``expected`` online at once, or the wait's end (with
        none expected, a while for any): ``reconnect.progress()`` plus
        ``waited``. The units come back one by one; the first is not all."""
        reconnect = _reconnect()
        seconds = reconnect.UNITS_BACK_WAIT if expected \
            else reconnect.ANY_UNIT_WAIT
        start = time.monotonic()
        while True:
            seen = reconnect.progress(self.read_relay_status(), expected)
            waited = time.monotonic() - start
            if (expected and not seen["missing"]) or waited >= seconds:
                seen["waited"] = waited
                return seen
            await asyncio.sleep(POLL_SECONDS)

    async def _wait_for_version(self):
        """The version the restarted bridge reports, as the relay's
        firmware object; None if it did not answer in time."""
        deadline = time.monotonic() + VERSION_BACK_SECONDS
        while True:
            firmware = _running_firmware(self.read_relay_status())
            if firmware and firmware.get("state") != "querying":
                return firmware
            if time.monotonic() >= deadline:
                return firmware
            await asyncio.sleep(1.0)

    async def _firmware_restart(self):
        """True when Klipper took the FIRMWARE_RESTART."""
        klippy_apis = self.server.lookup_component("klippy_apis", None)
        if klippy_apis is None:
            return False
        try:
            await klippy_apis.do_restart("FIRMWARE_RESTART")
        except Exception as error:
            _LOGGER.warning("openams_bridge: FIRMWARE_RESTART failed: %s",
                            error)
            return False
        return True

    async def _klippy_state(self):
        """(state, state_message), or (None, "") while Klipper is away."""
        klippy_apis = self.server.lookup_component("klippy_apis", None)
        try:
            info = await klippy_apis.get_klippy_info()
        except Exception:
            return None, ""
        return info.get("state"), info.get("state_message", "")

    async def _klipper_after_restart(self, missing):
        """Wait for Klipper after the FIRMWARE_RESTART; one more when it
        stopped in a way that one fixes (an AMS port still reporting the
        earlier Klipper's stop) and no AMS is missing. Returns its last state
        and how many restarts were sent."""
        reconnect = _reconnect()
        restarts = 1
        while True:
            await asyncio.sleep(KLIPPER_SETTLE_SECONDS)
            deadline = time.monotonic() + KLIPPER_READY_SECONDS
            while True:
                state, message = await self._klippy_state()
                if state in ("ready", "error", "shutdown") or \
                        time.monotonic() >= deadline:
                    break
                await asyncio.sleep(POLL_SECONDS)
            if state == "ready" or restarts > 1 or missing or \
                    not reconnect.restart_clears(state, message):
                return state, restarts
            _LOGGER.info("openams_bridge: Klipper stopped with %r after the "
                         "update; FIRMWARE_RESTART once more",
                         reconnect.first_line(message))
            if not await self._firmware_restart():
                return state, restarts
            restarts += 1
