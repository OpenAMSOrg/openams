# SPDX-License-Identifier: MIT
"""`cortex-bridge.py`: set up, check and update a Cortex Bridge.

    python3 ~/openams/tools/cortex-bridge.py status
    python3 ~/openams/tools/cortex-bridge.py version
    python3 ~/openams/tools/cortex-bridge.py config --write
    python3 ~/openams/tools/cortex-bridge.py ptfe 2050
    python3 ~/openams/tools/cortex-bridge.py update
    python3 ~/openams/tools/cortex-bridge.py support [--submit]

Runs with any python3; it needs no extra packages. The relay service does all
USB work, so this command only reads its status and sends it requests. When
the relay is not running, `version` and `update` open the bridge's port
themselves (that needs pyserial, which the relay's install provides).
"""

from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cortex_bridge import ams_firmware  # noqa: E402
from cortex_bridge import ams_reset  # noqa: E402
from cortex_bridge import ams_update  # noqa: E402
from cortex_bridge import bridge_info  # noqa: E402
from cortex_bridge import code_version  # noqa: E402
from cortex_bridge import config as bridge_config  # noqa: E402
from cortex_bridge import firmware as bridge_firmware  # noqa: E402
from cortex_bridge import moonraker_asvc  # noqa: E402
from cortex_bridge import moonraker_conf  # noqa: E402
from cortex_bridge import reconnect  # noqa: E402
from cortex_bridge import rescue  # noqa: E402
from cortex_bridge import unit_lock  # noqa: E402
from cortex_bridge import update_messages  # noqa: E402

OPENAMS_DIR = Path(__file__).resolve().parents[1]
SAMPLE = OPENAMS_DIR / "oams_cortex_bridge_sample.cfg"
SERVICE = "cortex-bridge"
RUN_DIR = Path("/run/cortex-bridge")
PTY_DIR = Path("/dev/oams")
SYSFS_USB = Path("/sys/bus/usb/devices")
BRIDGE_VID = "1a86"
PRODUCT_IDS = {"fe11": "application", "fe10": "receiver"}
DEFAULT_MOONRAKER = "http://127.0.0.1:7125"


def default_config_dir() -> Path:
    for candidate in ("~/printer_data/config", "~/klipper_config"):
        path = Path(candidate).expanduser()
        if path.is_dir():
            return path
    return Path("~/printer_data/config").expanduser()


def default_logs_dir() -> Path:
    path = Path("~/printer_data/logs").expanduser()
    return path if path.is_dir() else Path.home()


# ---------------------------------------------------------------------------
# What the computer can see
# ---------------------------------------------------------------------------

def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def usb_devices(root: Path = SYSFS_USB) -> list:
    """Cortex Bridge USB devices from sysfs, in any state."""
    found = []
    for device in sorted(root.glob("*")):
        if _read(device / "idVendor") != BRIDGE_VID:
            continue
        pid = _read(device / "idProduct")
        if pid not in PRODUCT_IDS:
            continue
        product = _read(device / "product")
        state = PRODUCT_IDS[pid]
        if pid == "fe10" and product.endswith("Fault"):
            state = "fault"
        elif pid == "fe10" and not product.endswith("Updater"):
            continue  # another product on the same IDs, not a bridge
        ttys = sorted(glob.glob(str(device / "*" / "tty" / "tty*")))
        found.append({
            "state": state,
            "pid": pid,
            "manufacturer": _read(device / "manufacturer"),
            "product": product,
            "serial": _read(device / "serial"),
            "device": "/dev/" + os.path.basename(ttys[0]) if ttys else "",
        })
    return found


def service_state(name: str) -> str:
    try:
        result = subprocess.run(
            ["systemctl", "is-active", name + ".service"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            universal_newlines=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    state = result.stdout.strip() or "unknown"
    if state in ("inactive", "unknown"):
        try:
            listed = subprocess.run(
                ["systemctl", "list-unit-files", name + ".service",
                 "--no-legend"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                universal_newlines=True, timeout=10)
            if not listed.stdout.strip():
                return "not-installed"
        except (OSError, subprocess.SubprocessError):
            pass
    return state


def read_status(run_dir: Path = RUN_DIR):
    try:
        return json.loads((run_dir / "status.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None


def control_request(request: dict, *, run_dir: Path = RUN_DIR,
                    on_line=None, timeout: float = 600.0) -> dict:
    """Send one request to the relay; return its final reply line."""
    path = run_dir / "control.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall((json.dumps(request) + "\n").encode("utf-8"))
        buffer = b""
        last = {}
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if not line.strip():
                    continue
                last = json.loads(line.decode("utf-8"))
                if on_line is not None:
                    on_line(last)
        return last


def moonraker(url: str, path: str, *, post: bool = False, timeout=5.0):
    request = urllib.request.Request(
        url.rstrip("/") + path, data=b"" if post else None,
        method="POST" if post else "GET")
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return json.loads(reply.read().decode("utf-8"))


def printer_state(url: str):
    """Klipper's print state through Moonraker, or None if unreachable."""
    try:
        data = moonraker(url, "/printer/objects/query?print_stats")
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return data.get("result", {}).get("status", {}) \
        .get("print_stats", {}).get("state")


def printer_activity(url: str, timeout: float = 5.0):
    """(print_stats state, idle_timeout state) through Moonraker; (None,
    None) while it does not answer within ``timeout`` seconds. idle_timeout
    reads "Printing" while any G-code moves the printer, a print or not."""
    try:
        data = moonraker(url, "/printer/objects/query?print_stats&idle_timeout",
                         timeout=timeout)
    except (OSError, ValueError, urllib.error.URLError):
        return None, None
    status = data.get("result", {}).get("status", {})
    return (status.get("print_stats", {}).get("state"),
            status.get("idle_timeout", {}).get("state"))


def printer_state_unknown(url: str, timeout: float = 5.0):
    """Called when the print state could not be read: None when that is
    because Klipper does not run (Moonraker answers and says so; Klipper
    cannot print then), else why the state is unknown. An unknown state
    could be a print, so a command that takes the AMS away refuses it unless
    told otherwise (--force)."""
    try:
        data = moonraker(url, "/server/info", timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return ("Moonraker at %s refuses this computer (HTTP %s): add "
                    "it to trusted_clients in moonraker.conf" % (
                        url, exc.code))
        return "Moonraker at %s answers with an error (HTTP %s)" % (
            url, exc.code)
    except (OSError, ValueError, urllib.error.URLError):
        return "Moonraker does not answer at %s" % url
    klippy = (data.get("result") or {}).get("klippy_state")
    if klippy is not None and klippy != "ready":
        return None
    # Ready, or a Moonraker that does not say (an unknown version): the
    # state could still be a print.
    return "Klipper runs, but its print state could not be read"


def refuse_unknown_printer(url: str, force: bool,
                           flag: str = "--assume-idle"):
    """True (and says why) when the print state is unknown and `force` is
    not given; False when the command may go on."""
    why = printer_state_unknown(url)
    if why is None:
        return False
    if force:
        print("cortex-bridge: %s; going on because of %s." % (why, flag),
              file=sys.stderr)
        return False
    print_failure(update_messages.explain("PrinterUnknown", detail=why,
                                          reason_code=flag))
    return True


def run_gcode(url: str, script: str):
    """Run one G-code line through Moonraker: (True, "") or (False, why)."""
    try:
        moonraker(url, "/printer/gcode/script?script=" +
                  urllib.parse.quote(script), post=True, timeout=30.0)
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8"))["error"]["message"]
        except Exception:  # noqa: BLE001 - any unreadable body
            message = str(exc)
        return False, message
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return False, str(exc)
    return True, ""


def online_units(status) -> list:
    if not status:
        return []
    return [unit for unit in status.get("units", []) if unit.get("online")]


def configured_uids(config_dir: Path) -> set:
    uids = set()
    for path in config_dir.glob("*.cfg"):
        uids |= bridge_config.configured_uids(_read(path))
    return uids


def unit_labels(config_dir: Path) -> dict:
    """{uid: "AMS HT"} for the bridge units the printer config describes."""
    from cortex_bridge.identify import FAMILY_NAMES
    labels = {}
    for path in Path(config_dir).glob("*.cfg"):
        for uid, kind in bridge_config.configured_kinds(_read(path)).items():
            labels[uid] = FAMILY_NAMES.get(kind, kind)
    return labels


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def bundled_list() -> list:
    return [
        {key: package.get(key) for key in
         ("version", "file", "released", "notes", "ok", "problem")}
        for package in bridge_firmware.bundled_packages()
    ]


def gather(args) -> dict:
    status = read_status(Path(args.run_dir))
    bundled = bundled_list()
    firmware = (status or {}).get("firmware") \
        if (status or {}).get("state") in ("running", "connecting") else None
    return {
        "usb": usb_devices(),
        "relay_service": service_state(SERVICE),
        "klipper_service": service_state(args.klipper_service),
        "relay": status,
        "configured": sorted(configured_uids(Path(args.config_dir))),
        "unfilled_config": bridge_config.unfilled_sections(
            _read(Path(args.config_dir) / "oams.cfg")),
        "bundled_firmware": bundled,
        "installed_firmware": bridge_info.compare(firmware, bundled),
    }


def has_can_sample(facts: dict) -> bool:
    """oams.cfg is still the OpenAMS 1 sample, its board IDs not filled in."""
    return any(name.startswith("mcu ")
               for name in facts.get("unfilled_config") or [])


def next_step(facts: dict) -> str:
    usb = facts["usb"]
    relay = facts["relay"] or {}
    if facts["relay_service"] == "not-installed":
        return ("The bridge relay is not installed. Run ~/openams/install.sh "
                "with the bridge connected (or with --cortex-bridge).")
    if not usb:
        return ("The bridge is not on USB. Check the USB-C cable (a data "
                "cable, not charge-only) and that the white LED is on.")
    states = {device["state"] for device in usb}
    if "fault" in states:
        return ("The bridge reports a fault. Unplug USB for 10 seconds and "
                "plug it back in; if the fault stays, contact support with "
                "`cortex-bridge.py support`.")
    if "receiver" in states and "application" not in states:
        return ("The bridge is waiting for firmware, usually after an "
                "interrupted update. Run `cortex-bridge.py update`.")
    if facts["relay_service"] != "active":
        return "Start the relay: sudo systemctl start cortex-bridge"
    units = online_units(relay)
    if not units:
        # Bridge firmware 9 and later say what they saw on the AMS line.
        reading = (facts.get("snapshot") or {}).get("reading") or {}
        if reading.get("class") not in (None, "none"):
            return ("No AMS answers. The bridge reports: %s %s" % (
                reading["summary"], reading.get("action") or "")).strip()
        return ("No AMS answers. Check 24 V at PWR IN (red LED on), the "
                "4-pin BUFFER cable, and the 6-pin cable from the AMS to the "
                "buffer.")
    # Bridge firmware 9 and later: the relay's roster can still list an AMS
    # the bridge no longer hears (unplugged, switched off, its own mains out,
    # moved to another printer). Only a configured one needs the user.
    silent = silent_units(facts)
    missing = [unit for unit in units
               if unit["uid"] not in facts["configured"]
               and unit["uid"] not in silent]
    if missing:
        return ("%d AMS online but not in your config. Run "
                "`cortex-bridge.py config --write%s`." % (
                    len(missing), " --replace-openams1"
                    if has_can_sample(facts) else ""))
    silent = {uid: quiet for uid, quiet in silent.items()
              if uid in set(facts["configured"])}
    if silent:
        uid, quiet_s = sorted(silent.items())[0]
        return ("AMS %s has not answered the bridge for %s. Check its power "
                "(an AMS HT has its own) and its cables; it comes back by "
                "itself once it answers, then run FIRMWARE_RESTART." % (
                    uid, _duration(quiet_s)))
    # Bridge firmware 9 and later: another AMS may be connected but have no
    # index yet, while the others run.
    reading = (facts.get("snapshot") or {}).get("reading") or {}
    if reading.get("class") in ("no-index-offered", "index-not-taken"):
        return ("%s %s" % (reading["summary"], reading["action"])).strip()
    unfilled = facts.get("unfilled_config")
    if unfilled:
        return ("Klipper cannot start: %s in oams.cfg still has the sample's "
                "placeholder. Fill it in, or comment the section out if you "
                "do not use it, then run FIRMWARE_RESTART." % ", ".join(
                    "[%s]" % name for name in unfilled))
    return ALL_CONNECTED


def firmware_line(comparison: dict, firmware) -> str:
    """One line: the installed version against the newest bundled one."""
    latest = comparison["latest"]
    newest = "version %s" % latest["version"] if latest else "none"
    verdict = comparison["verdict"]
    installed = comparison["installed"]
    if verdict == "up-to-date":
        return "version %d, up to date" % installed
    if verdict == "update-available":
        return ("version %d; version %s is available "
                "(`cortex-bridge.py update`)" % (installed, latest["version"]))
    if verdict == "newer-than-bundled":
        return ("version %d, newer than this OpenAMS bundles (%s): update "
                "OpenAMS" % (installed, newest))
    if verdict == "nothing-bundled":
        return "version %d (no firmware bundled with this OpenAMS)" % installed
    if firmware is None:
        return ("installed version unknown (`cortex-bridge.py version` asks "
                "the bridge); newest bundled: %s" % newest)
    return "installed version unknown: %s; newest bundled: %s" % (
        bridge_info.unknown_reason(firmware), newest)


def status_lines(facts: dict) -> list:
    """What `status` prints above the next step (the support report starts
    with the same lines)."""
    lines = ["Cortex Bridge"]
    relay = facts["relay"] or {}
    if not facts["usb"]:
        lines.append("  USB:         not connected")
    for device in facts["usb"]:
        label = {"application": "running", "receiver": "waiting for "
                 "firmware", "fault": "FAULT %s" % device["serial"]}[
                     device["state"]]
        image = {"SiForge": ", production firmware",
                 "OpenAMS": ", lab firmware"}.get(device["manufacturer"], "")
        lines.append("  USB:         %s, serial %s%s%s" % (
            label, device["serial"] or "?", image,
            (" on " + device["device"]) if device["device"] else ""))
    lines.append("  Relay:       %s%s" % (
        facts["relay_service"],
        (" (%s)" % relay.get("detail")) if relay.get("detail") else ""))
    units = relay.get("units", [])
    configured = set(facts["configured"])
    silent = silent_units(facts)
    if units:
        lines.append("  AMS units:")
        for unit in units:
            state = "online" if unit.get("online") else "offline"
            if unit["uid"] in silent:
                state = "silent"
            lines.append("    %s  %-7s  %s  %s" % (
                unit["uid"], state,
                unit["path"], "configured" if unit["uid"] in configured
                else "NOT in config"))
    else:
        lines.append("  AMS units:   none")
    firmware = relay.get("firmware") if facts["relay_service"] == "active" \
        else None
    lines.append("  Firmware:    %s" % firmware_line(
        facts["installed_firmware"], firmware))
    update = relay.get("update")
    if update:
        state = update.get("result") or update.get("phase") or ""
        message = update.get("message") or ""
        # The message usually repeats the state ("installed version 9").
        if not message.startswith(state):
            message = ("%s %s" % (state, message)).strip()
        lines.append("  Last update: %s" % message)
    # Bridge 60 rescue: firmware installed on an update receiver nobody asked
    # for (cortex_bridge.relay check_rescue).
    rescue_state = relay.get("rescue")
    if rescue_state and rescue_state.get("message"):
        lines.append("  Rescue:      %s" % rescue_state["message"])
    lines.append("  Klipper:     %s" % facts["klipper_service"])
    if has_can_sample(facts):
        lines.append("  Config:      oams.cfg is still the sample for "
                     "OpenAMS 1 hardware, so Klipper cannot start. With the "
                     "bridge and the AMS connected, run ~/openams/install.sh")
    elif facts.get("unfilled_config"):
        lines.append("  Config:      oams.cfg still has a placeholder in %s, "
                     "so Klipper cannot start" % ", ".join(
                         "[%s]" % name for name in facts["unfilled_config"]))
    return lines


ALL_CONNECTED = "Everything is connected."
SUPPORT_HINT = ("If that does not fix it, `cortex-bridge.py support` writes a "
                "report for support. It stays on this printer until you send "
                "it.")


def silent_units(facts) -> dict:
    """{uid: seconds since its last answer} for each admitted AMS the
    bridge's snapshot (firmware 9 or later) shows not answering, while the
    relay may still list it online."""
    snapshot = (facts.get("snapshot") or {}).get("snapshot") or {}
    uptime = (snapshot.get("system") or {}).get("uptime_ms")
    out = {}
    for unit in snapshot.get("units") or []:
        if not isinstance(unit, dict) or unit.get("link") != "silent":
            continue
        last = unit.get("last_answer_ms")
        quiet = (uptime - last) / 1000.0 if isinstance(uptime, int) and \
            isinstance(last, int) and uptime >= last else None
        out[str(unit.get("uid"))] = quiet
    return out


def _duration(seconds) -> str:
    if seconds is None:
        return "a while"
    if seconds < 90:
        return "%d s" % seconds
    return "%d min" % round(seconds / 60.0)


def status_snapshot(args):
    """The bridge's snapshot, asked whenever the relay runs: it names an AMS
    that answers nothing, and one that is connected but has no index while
    others run. The relay answers at once for a bridge that has none (older
    than firmware 9)."""
    from cortex_bridge import support_report
    return support_report.bridge_support_snapshot(
        Path(getattr(args, "run_dir", RUN_DIR)))


def cmd_status(args) -> int:
    facts = gather(args)
    if facts["relay_service"] == "active":
        facts["snapshot"] = status_snapshot(args)
    if args.json:
        print(json.dumps(facts, indent=1, sort_keys=True))
        return 0
    for line in status_lines(facts):
        print(line)
    print()
    step = next_step(facts)
    print(step)
    if step != ALL_CONNECTED:
        print(SUPPORT_HINT)
    return 0


# ---------------------------------------------------------------------------
# kit (the CyberBrick Time-lapse Kit, bridge 40 and later)
# ---------------------------------------------------------------------------

def kit_lines(reply: dict) -> list:
    """What the relay's kit reply says, for a person."""
    lines = []
    present = reply.get("present")
    lines.append("CyberBrick kit: %s" % ("present" if present else "not answering"))
    if "service" in reply:
        lines.append("  service: %s" % ("on" if reply["service"] else "off"))
    lines.append("  shots: %d%s" % (
        reply.get("shots", 0),
        ", last %s" % reply["last_shot"] if reply.get("last_shot") else ""))
    return lines


def cmd_kit(args) -> int:
    from cortex_bridge import kit as kit_protocol
    request = {"method": kit_protocol.METHOD}
    if args.action == "shot":
        request["shot"] = args.p
    elif args.action in ("on", "off"):
        request["service"] = args.action == "on"
    try:
        reply = control_request(request, run_dir=Path(args.run_dir),
                                timeout=10.0)
    except OSError as exc:
        print("cortex-bridge: the relay is not running (%s)" % exc,
              file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(reply, indent=1, sort_keys=True))
        return 0 if reply.get("ok") else 1
    if not reply.get("ok"):
        if reply.get("shot"):
            print("cortex-bridge: the shot was %s" % reply["shot"],
                  file=sys.stderr)
        else:
            print("cortex-bridge: %s" % reply.get("message", "no answer"),
                  file=sys.stderr)
        return 1
    if args.action == "shot":
        print("shot queued (P%d)" % args.p)
    for line in kit_lines(reply):
        print(line)
    return 0


# ---------------------------------------------------------------------------
# ams-reset-ids (the AMS numbering, bridge 42 and later)
# ---------------------------------------------------------------------------

# How long the CLI waits for the relay's last reply, then for every AMS to go
# offline once the bridge has forgotten them, and then for the user to switch
# each one off and on again.
AMS_RESET_REPLY_WAIT = 90.0
AMS_RESET_GONE_WAIT = 30.0
AMS_RESET_BACK_WAIT = 600.0


def snapshot_units(args) -> dict:
    """{uid: unit} from the bridge's snapshot (family and index), or {}
    when the relay or the bridge cannot say."""
    return {unit["uid"]: unit for unit in ams_units(args) if unit["uid"]}


def numbering_lines(before: dict, after: dict, expected=()) -> list:
    """Each AMS's family, its new index and the index it had."""
    def index(unit):
        value = (unit or {}).get("index")
        return value if isinstance(value, int) else None

    uids = sorted(set(after) | set(expected), key=lambda uid: (
        index(after.get(uid)) is None, index(after.get(uid)) or 0, uid))
    if not uids:
        return ["The bridge did not report its AMS units; run "
                "`cortex-bridge.py status`."]
    lines = ["AMS numbering:"]
    for uid in uids:
        new, old = after.get(uid), before.get(uid)
        family = (new or {}).get("family") or (old or {}).get("family")
        lines.append("  %-12s %-10s %s (was %s)" % (
            uid, ams_firmware.FAMILIES.get(family, "AMS"),
            "index %d" % index(new) if index(new) is not None
            else "not back yet",
            "index %d" % index(old) if index(old) is not None
            else "unknown"))
    return lines


def wait_units_gone(run_dir: Path, expected, *, seconds: float,
                    sleep=time.sleep, clock=time.monotonic) -> list:
    """Wait until none of ``expected`` is online (the bridge forgot them),
    or ``seconds`` pass; returns those still online."""
    deadline = clock() + seconds
    while True:
        still = reconnect.progress(read_status(run_dir), expected)["back"]
        if not still or clock() >= deadline:
            return still
        sleep(1.0)


def wait_rest_back(run_dir: Path, expected, missing, *, labels=None,
                   sleep=time.sleep) -> list:
    """Keep waiting, with no limit, until none of ``missing`` is offline,
    naming each as it comes back; returns those still missing (none). The
    caller stops it with Ctrl-C."""
    missing = list(missing)
    while missing:
        sleep(2.0)
        now = reconnect.progress(read_status(run_dir), expected)["missing"]
        for uid in sorted(set(missing) - set(now)):
            print("  %s is back" % reconnect.label(uid, labels), flush=True)
        missing = now
    return missing


def reset_back_lines(expected, missing, labels=None) -> list:
    """How many AMS came back after the reset, and which did not."""
    if not missing:
        return ["%d of %d AMS back online." % (len(expected), len(expected))]
    return ["%d of %d AMS back; not back yet: %s. An AMS comes back only "
            "when it is switched off and on again." % (
                len(expected) - len(missing), len(expected),
                ", ".join(reconnect.label(uid, labels) for uid in missing))]


def cmd_ams_reset_ids(args, *, sleep=time.sleep, clock=time.monotonic,
                      interactive=None) -> int:
    run_dir = Path(args.run_dir)
    state, idle = printer_activity(args.moonraker)
    if state is None and idle is None and refuse_unknown_printer(
            args.moonraker, getattr(args, "assume_idle", False),
            "--assume-idle"):
        return 1
    if state in ("printing", "paused"):
        print("cortex-bridge: not while a print is %s." % state,
              file=sys.stderr)
        return 1
    if idle == "Printing":
        print("cortex-bridge: not while G-code is running; try again when "
              "the printer is idle.", file=sys.stderr)
        return 1
    status = read_status(run_dir)
    if not status or status.get("state") != "running":
        print("cortex-bridge: the bridge relay is not running with a bridge "
              "connected (`cortex-bridge.py status` says why).",
              file=sys.stderr)
        return 1
    if not ams_reset.supported(status):
        firmware = status.get("firmware") or {}
        print("cortex-bridge: Cortex Bridge firmware %s cannot reset the AMS "
              "numbering; version %d or later can. Run `cortex-bridge.py "
              "update` first." % (firmware.get("version", "unknown"),
                                  ams_reset.MIN_FIRMWARE), file=sys.stderr)
        return 1
    expected = reconnect.expected_uids(status,
                                       configured_uids(Path(args.config_dir)))
    labels = unit_labels(Path(args.config_dir))
    before = snapshot_units(args)
    print(ams_reset.USER_TEXT)
    print("Klipper loses every AMS meanwhile and is restarted once they are "
          "back.")
    if not confirm("Reset the AMS numbering?", args.yes):
        print("Cancelled.")
        return 1

    def show(line):
        if line.get("status") == "started":
            print("The bridge is resetting the AMS numbering.", flush=True)

    try:
        reply = ams_reset.ask_relay(run_dir, on_line=show,
                                    timeout=AMS_RESET_REPLY_WAIT)
    except (OSError, ValueError) as exc:
        print("cortex-bridge: the relay did not answer (%s)." % exc,
              file=sys.stderr)
        return 1
    if reply.get("status") != "power-cycle":
        print("AMS numbering not reset: %s." % (
            reply.get("message") or "the relay sent no answer"),
            file=sys.stderr)
        return 1
    print(ams_reset.POWER_CYCLE_TEXT, flush=True)
    wait_units_gone(run_dir, expected, seconds=AMS_RESET_GONE_WAIT,
                    sleep=sleep, clock=clock)
    print("Waiting up to %d min for every AMS to come back." % (
        AMS_RESET_BACK_WAIT // 60), flush=True)
    seen = wait_units_back(run_dir, expected, labels=labels,
                           seconds=AMS_RESET_BACK_WAIT, sleep=sleep,
                           clock=clock)
    missing = seen["missing"]
    if interactive is None:
        interactive = sys.stdin.isatty()
    if missing and interactive:
        # Someone is at the terminal: keep waiting for the last AMS rather
        # than give up while it is still off.
        print("Still waiting for %s. Switch each one off and on again; "
              "Ctrl-C stops waiting." % ", ".join(
                  reconnect.label(uid, labels) for uid in missing),
              flush=True)
        try:
            missing = wait_rest_back(run_dir, expected, missing,
                                     labels=labels, sleep=sleep)
        except KeyboardInterrupt:
            print()
            missing = reconnect.progress(read_status(run_dir),
                                         expected)["missing"]
    for line in reset_back_lines(expected, missing, labels):
        print(line)
    for line in numbering_lines(before, snapshot_units(args), expected):
        print(line)
    if missing:
        # Klipper restarted now would stop on the missing AMS and stay
        # stopped after it comes back.
        print("Klipper was not restarted: it starts only once every AMS in "
              "its config answers. When %s %s back, press FIRMWARE RESTART "
              "in Mainsail." % (
                  ", ".join(reconnect.label(uid, labels) for uid in missing),
                  "is" if len(missing) == 1 else "are"))
        return 1
    if send_firmware_restart(args.moonraker):
        print("Klipper restarted (FIRMWARE_RESTART).")
        klipper_after_restart(args.moonraker, sent_at=clock(),
                              labels=labels, sleep=sleep, clock=clock)
    else:
        print("Restart Klipper from Mainsail (FIRMWARE RESTART).")
    return 0


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

def sudo_systemctl(action: str, service: str) -> None:
    print("  sudo systemctl %s %s" % (action, service))
    subprocess.run(["sudo", "systemctl", action, service], check=True)


def confirm(question: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    try:
        answer = input(question + " [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


# `config` could not change oams.cfg without a decision from the user (an
# OpenAMS 1 setup is still configured); the installer says so instead of
# blaming the AMS connection.
CONFIG_NEEDS_DECISION = 3

# How often `config` asks an AMS what it is, and the wait before asking again.
IDENTIFY_ROUNDS = 3
IDENTIFY_RETRY_SECONDS = 2.0


def cmd_config(args) -> int:
    from cortex_bridge import identify

    run_dir = Path(args.run_dir)
    # Every configured unit and every one online, and any still coming back
    # (after a bridge restart they return one by one): the first one online
    # is not all of them.
    expected = sorted(set(reconnect.online_uids(read_status(run_dir))) |
                      configured_uids(Path(args.config_dir)))
    seen = wait_units_back(run_dir, expected, seconds=args.wait,
                           settle=reconnect.SETTLE_SECONDS, show=False,
                           sleep=time.sleep, clock=time.monotonic)
    for uid in seen["missing"]:
        print("  %s: not online after %d s; left out"
              % (uid, round(seen["waited"])))
    units = online_units(read_status(run_dir))
    # An AMS the bridge no longer hears is left out (bridge firmware 9 and
    # later say so in their snapshot); the relay's roster may still list it.
    silent = silent_units({"snapshot": status_snapshot(args)}) if units \
        else {}
    for unit in [u for u in units if u["uid"] in silent]:
        print("  %s: left out, the bridge has not heard it for %s"
              % (unit["uid"], _duration(silent[unit["uid"]])))
    units = [u for u in units if u["uid"] not in silent]
    if not units:
        print("No AMS is online behind the bridge. Run `cortex-bridge.py "
              "status` to see why.", file=sys.stderr)
        return 1
    target = Path(args.file) if args.file else \
        Path(args.config_dir) / "oams.cfg"
    klipper_was_active = service_state(args.klipper_service) == "active"
    if klipper_was_active:
        if not confirm("Klipper is running. Stop it while the AMS units are "
                       "identified (about 10 s), then start it again?",
                       args.yes):
            print("Stopped. Nothing was changed.")
            return 1
        sudo_systemctl("stop", args.klipper_service)
    try:
        return _write_config(args, units, target, identify)
    finally:
        if klipper_was_active:
            sudo_systemctl("start", args.klipper_service)


def _identify_units(units, identify) -> list:
    """What each AMS says it is. One that does not reply is asked again after
    the others: a single miss right after Klipper stopped is not an answer.
    One that never replies is left out, because a wrong guess at its bays
    stops Klipper."""
    described = {}
    problems = {}
    for attempt in range(IDENTIFY_ROUNDS):
        waiting = [unit for unit in units if unit["uid"] not in described]
        if not waiting:
            break
        if attempt:
            time.sleep(IDENTIFY_RETRY_SECONDS)
        for unit in waiting:
            try:
                facts = identify.describe_unit(unit["path"])
            except (OSError, identify.IdentifyError) as exc:
                problems[unit["uid"]] = exc
                continue
            facts["uid"] = unit["uid"]
            described[unit["uid"]] = facts
    for unit in units:
        facts = described.get(unit["uid"])
        if facts is None:
            print("  %s: left out, could not identify it (%s). Run "
                  "`cortex-bridge.py config --write` again to add it."
                  % (unit["uid"], problems[unit["uid"]]))
        else:
            print("  %s  %s, %d bay%s" % (unit["uid"], facts["name"],
                                         facts["bays"],
                                         "" if facts["bays"] == 1 else "s"))
    return [described[unit["uid"]] for unit in units
            if unit["uid"] in described]


def _write_config(args, units, target, identify) -> int:
    described = _identify_units(units, identify)
    if not described:
        print("No AMS could be identified. Nothing was changed.",
              file=sys.stderr)
        return 1

    fresh = args.fresh or not target.exists()
    base = SAMPLE.read_text("utf-8") if fresh else target.read_text("utf-8")
    replaced = []
    try:
        start = base
        if getattr(args, "replace_openams1", False):
            wired = bridge_config.openams1_hardware(base)["wired_fps"]
            start, replaced = bridge_config.replace_openams1(base)
        text, names = bridge_config.add_units(start, described)
    except bridge_config.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return CONFIG_NEEDS_DECISION
    if replaced:
        print("OpenAMS 1 sections %s:" % ("commented out" if args.write
                                          else "to comment out"))
        for name, why in replaced:
            print("  [%s]: %s" % (name, why))
        for _section, pin in wired:
            board = pin.lstrip("^~!").split(":", 1)[0]
            if "mcu " + board in dict(replaced):
                continue
            if ":" in pin and re.search(r"^\[mcu %s\]" % re.escape(board),
                                        base, re.MULTILINE):
                print("  [mcu %s] is left as it is: keep it while that board "
                      "is connected (for example as the USB-to-CAN bridge "
                      "for a toolhead board), comment it out if it is gone."
                      % board)
    if not names and not replaced:
        print("Every online AMS is already in %s." % target)
    elif not args.write:
        print()
        print(text[len(start.rstrip("\n")):].strip("\n"))
        print()
        print("Nothing written. Run again with --write to change %s."
              % target)
    else:
        backup = bridge_config.write_with_backup(target, text)
        print("%s %s%s." % (
            "Added %s to" % ", ".join(names) if names else "Updated",
            target, " (old file kept as %s)" % backup.name if backup else ""))
        print(next_step_after_config(described))
    return 0


def next_step_after_config(described: list) -> str:
    """What to do about ptfe_length once the units are in oams.cfg. An AMS on
    bridge firmware 8 or later measures its own path; older firmware needs the
    path measured by hand and converted."""
    # One bridge runs one firmware, so one AMS that measures means they all
    # can (an AMS that could not be identified has no answer).
    if any(unit.get("ptfe_calibration") for unit in described):
        return ("Next: once Klipper is ready, let each AMS measure its "
                "filament path, with someone watching: "
                "`OAMS_CALIBRATE_PTFE_LENGTH OAMS=<n> SPOOL=<bay>` once per "
                "AMS, on any bay with filament: every bay shares the AMS's "
                "path (oams_idx is in oams.cfg, bays count from 0).")
    return ("Next: measure each AMS's filament path and set ptfe_length "
            "(`cortex-bridge.py ptfe <millimetres>`), or update the bridge "
            "firmware (`cortex-bridge.py update`) and let the AMS measure it.")


# ---------------------------------------------------------------------------
# ptfe
# ---------------------------------------------------------------------------

def cmd_ptfe(args) -> int:
    try:
        clicks = bridge_config.mm_to_clicks(args.millimetres)
    except bridge_config.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("%.0f mm of filament path is ptfe_length: %d" %
          (args.millimetres, clicks))
    print("Put that line in the AMS's [oams] section in oams.cfg, then "
          "restart Klipper.")
    return 0


# ---------------------------------------------------------------------------
# installed firmware, version, firmware and update
# ---------------------------------------------------------------------------

RELAY_ANSWER_WAIT = 20.0        # how long `version` waits for the relay's query


RELAY_SERVICE = "cortex-bridge"
RELAY_RESTART_WAIT = 60.0       # how long the relay gets to come back running


def relay_lacks(status, method: str) -> bool:
    """True when the running relay is older than this checkout. Tools run from
    the checkout each time, but the relay keeps the code it started with until
    its service restarts (an OpenAMS update through Moonraker restarts it; a
    plain `git pull`, or an update entry without `managed_services`, does not).
    The relay lists the control methods it answers in its status file, and a
    relay from before that list writes none. A stopped relay is not older."""
    if not status or status.get("state") in (None, "stopped"):
        return False
    return method not in (status.get("methods") or ())


def restart_relay(args, method=None, *, by_hand=None, sleep=time.sleep,
                  clock=time.monotonic) -> bool:
    """Restart the relay through Moonraker (moonraker.asvc allows it) and
    wait until it runs the new code (it answers `method`, or with none, its
    code matches the checkout); False, with what to do, otherwise."""
    if by_hand is None:
        by_hand = ("Run: sudo systemctl restart %s, then FIRMWARE RESTART in "
                   "Mainsail, then this command again." % RELAY_SERVICE)
    try:
        moonraker(args.moonraker,
                  "/machine/services/restart?service=" + RELAY_SERVICE,
                  post=True, timeout=RELAY_RESTART_WAIT)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        print("Moonraker could not restart it (%s). %s" % (exc, by_hand),
              file=sys.stderr)
        return False
    deadline = clock() + RELAY_RESTART_WAIT
    while clock() < deadline:
        status = read_status(Path(args.run_dir))
        if status and status.get("state") == "running" and (
                method in (status.get("methods") or ()) if method
                else code_version.outdated(status) is False):
            print("The relay restarted with the new code.")
            return True
        sleep(1.0)
    print("The relay has not come back running the new code. %s" % by_hand,
          file=sys.stderr)
    return False


def ensure_relay_current(args, method: str, *, sleep=time.sleep,
                         clock=time.monotonic) -> bool:
    """True when the relay answers `method`. A relay that still runs older
    code is restarted, after a yes and never during a print, then Klipper is
    restarted to reconnect to the AMS units."""
    status = read_status(Path(args.run_dir))
    if not relay_lacks(status, method):
        return True
    started = (status.get("started") or "")[:16].replace("T", " ")
    print("The bridge relay (the %s service) still runs the OpenAMS code it "
          "started with%s, from before OpenAMS was updated, so it cannot do "
          "this yet. A restart loads the new code."
          % (RELAY_SERVICE, " at %s UTC" % started if started else ""))
    state = printer_state(args.moonraker)
    # The restart costs Klipper its AMS: an unreadable print state could be
    # a print (ams-firmware update and listen both come through here).
    if state is None and refuse_unknown_printer(
            args.moonraker, getattr(args, "assume_idle", False),
            "--assume-idle"):
        return False
    if state in ("printing", "paused"):
        print("Klipper is %s: when no print runs, run: sudo systemctl restart "
              "%s, then FIRMWARE RESTART in Mainsail, then this command again."
              % (state, RELAY_SERVICE), file=sys.stderr)
        return False
    if not confirm("Restart the relay now? Klipper reconnects to the AMS "
                   "units afterwards.", args.yes):
        print("Nothing was changed. To do it yourself: sudo systemctl restart "
              "%s, then FIRMWARE RESTART in Mainsail." % RELAY_SERVICE)
        return False
    if not restart_relay(args, method, sleep=sleep, clock=clock):
        return False
    restart_klipper(args.moonraker, why=" to reconnect to the AMS units",
                    sleep=sleep, clock=clock)
    return True


def relay_running(run_dir: Path) -> bool:
    try:
        control_request({"method": "status"}, run_dir=run_dir, timeout=10)
    except (OSError, ValueError):
        return False
    return True


def relay_unreachable(run_dir: Path):
    """The relay's user when its control socket is there but this user may
    not connect to it (the relay runs as another user, and this user is not
    in its group); None otherwise. Such a user cannot ask the relay to
    install, and the relay holds the bridge's port, so it is told whom to
    run as instead of failing on the busy port (H-17). A socket left by a
    relay that has died also refuses this user before it would refuse the
    connection, hence "belongs to" in the message; the advice (that user,
    or sudo) is right either way."""
    path = run_dir / "control.sock"
    try:
        owner = path.stat().st_uid
    except OSError:
        return None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        try:
            sock.connect(str(path))
        except PermissionError:
            pass
        except OSError:
            return None
        else:
            return None
    try:
        import pwd
        return pwd.getpwuid(owner).pw_name
    except (ImportError, KeyError):
        return "uid %d" % owner


def installed_firmware(run_dir: Path, *, wait: float = RELAY_ANSWER_WAIT,
                       direct: bool = True, sleep=time.sleep,
                       clock=time.monotonic) -> dict:
    """What the bridge says it runs.

    Returns ``usb`` (the bridge's USB state: application, receiver, fault or
    None), ``serial``, ``image``, ``fault`` (a code or ""), ``source``
    ("relay", "direct" or "") and ``firmware`` (a ``bridge_info`` firmware
    status object, or None when no running bridge was asked). With the relay
    running its answer is used, waiting up to ``wait`` seconds while it is
    still asking; without it the bridge is asked directly when ``direct``."""
    devices = usb_devices()
    result = {"usb": None, "serial": "", "image": "", "fault": "",
              "source": "", "firmware": None}
    for state in ("fault", "receiver", "application"):
        found = [d for d in devices if d["state"] == state]
        if found:
            device = found[0]
            result.update(usb=state, serial=device["serial"],
                          image={"SiForge": "production",
                                 "OpenAMS": "lab"}.get(
                                     device["manufacturer"], "unknown"),
                          fault=device["serial"] if state == "fault" else "")
            break
    if result["usb"] != "application":
        return result
    if relay_running(run_dir):
        result["source"] = "relay"
        deadline = clock() + wait
        while True:
            status = read_status(run_dir) or {}
            firmware = status.get("firmware")
            if firmware and firmware.get("state") != "querying":
                result["firmware"] = firmware
                return result
            if clock() >= deadline:
                result["firmware"] = firmware
                return result
            sleep(0.5)
    if not direct:
        return result
    if result["image"] != "production":
        result["firmware"] = bridge_info.firmware_status(
            "unavailable", "lab-firmware" if result["image"] == "lab"
            else "unknown-image")
        return result
    device = next(d for d in devices if d["state"] == "application")
    result["source"] = "direct"
    try:
        result["firmware"] = bridge_info.query_direct(device["device"])
    except ImportError:
        result["firmware"] = bridge_info.firmware_status(
            "unavailable", "no-pyserial")
    except Exception as exc:  # noqa: BLE001 - any failure is "unknown"
        result["firmware"] = bridge_info.firmware_status(
            "unavailable", "no-answer")
        result["error"] = str(exc)
    return result


def version_report(found: dict, bundled: list) -> dict:
    comparison = bridge_info.compare(found["firmware"], bundled)
    firmware = found["firmware"] or {}
    latest = comparison["latest"]
    return {
        "serial": found["serial"],
        "usb_state": found["usb"],
        "fault": found["fault"],
        "image": found["image"],
        "source": found["source"],
        "installed": comparison["installed"],
        "installed_state": firmware.get("state"),
        "reason": firmware.get("reason") or "",
        "reason_text": "" if comparison["installed"] is not None else
        bridge_info.unknown_reason(found["firmware"]),
        "boot_abi": firmware.get("boot_abi"),
        "genuine": firmware.get("genuine"),
        "latest": latest["version"] if latest else None,
        "latest_released": latest.get("released") if latest else None,
        "latest_notes": latest.get("notes") if latest else None,
        "verdict": comparison["verdict"],
        "update_available": None if comparison["installed"] is None or
        latest is None else comparison["verdict"] == "update-available",
    }


def cmd_version(args) -> int:
    found = installed_firmware(Path(args.run_dir), wait=args.wait)
    report = version_report(found, bundled_list())
    if args.json:
        print(json.dumps(report, indent=1, sort_keys=True))
        return 0 if report["installed"] is not None else 1
    if found["usb"] is None:
        print("No Cortex Bridge is connected over USB.")
        print("Check the USB-C cable (a data cable, not charge-only) and that "
              "the bridge's white LED is on.")
        return 1
    if found["usb"] == "fault":
        print("Cortex Bridge: the bridge reports fault %s." % found["fault"])
        print("It does not run firmware in this state. Unplug USB and 24 V for "
              "10 seconds and reconnect them; if the fault comes back, run "
              "`cortex-bridge.py support` and send support the report.")
        return 1
    print("Cortex Bridge %s" % (found["serial"] or ""))
    newest = "none bundled with this OpenAMS"
    if report["latest"] is not None:
        newest = "version %s%s, bundled with this OpenAMS" % (
            report["latest"], " (released %s)" % report["latest_released"]
            if report["latest_released"] else "")
    if found["usb"] == "receiver":
        print("  Installed:  unknown: the bridge is waiting for firmware (an "
              "update did not finish, or its firmware does not start)")
        print("  Newest:     %s" % newest)
        print("Run `cortex-bridge.py update` to install it.")
        return 1
    if report["installed"] is None:
        print("  Installed:  unknown: %s" % report["reason_text"])
        print("  Newest:     %s" % newest)
        return 1
    print("  Installed:  version %d" % report["installed"])
    print("  Newest:     %s" % newest)
    if report["genuine"] == "failed":
        print("  The bridge failed its authenticity check. Run "
              "`cortex-bridge.py support` and send support the report.")
    verdict = report["verdict"]
    if verdict == "up-to-date":
        print("Up to date.")
    elif verdict == "update-available":
        print("Version %s is available: %s" % (report["latest"],
                                                report["latest_notes"] or ""))
        print("Install it with `cortex-bridge.py update` while the printer and "
              "the AMS are idle.")
    elif verdict == "newer-than-bundled":
        print("The bridge runs newer firmware than this OpenAMS bundles. Update "
              "OpenAMS (Mainsail: Machine > Update Manager).")
    return 0


def cmd_firmware(args) -> int:
    packages = bridge_firmware.bundled_packages()
    if not packages:
        print("No bridge firmware is bundled with this OpenAMS version yet.")
        print("New firmware arrives with OpenAMS updates (Mainsail: Machine "
              "> Update Manager).")
        return 0
    found = installed_firmware(Path(args.run_dir), wait=5.0, direct=False)
    comparison = bridge_info.compare(found["firmware"], bundled_list())
    installed = comparison["installed"]
    if installed is not None:
        print("The bridge runs version %d." % installed)
    for package in packages:
        version = package.get("version")
        mark = ""
        if installed is not None and isinstance(version, int):
            mark = "  (installed)" if version == installed else \
                "  (newer than installed)" if version > installed else ""
        print("version %-4s %-10s %s%s%s" % (
            version, package.get("released", ""), package.get("notes", ""),
            "" if package["ok"] else "  [%s]" % package["problem"], mark))
    return 0


# ---------------------------------------------------------------------------
# AMS firmware (the AMS units' own firmware, not the bridge's)

def ams_units(args) -> list:
    """The AMS units the bridge reports, with their firmware versions, or []
    when the relay or the bridge cannot say."""
    facts = status_snapshot(args)
    if not facts.get("available"):
        return []
    return ams_firmware.units_from_snapshot(facts.get("snapshot") or {})


def cmd_ams_firmware(args) -> int:
    try:
        images = ams_firmware.load_catalog()
    except ams_firmware.AmsFirmwareError as exc:
        print("AMS firmware list: %s" % exc, file=sys.stderr)
        return 1
    if args.action == "fetch":
        return ams_firmware_fetch(args, images)
    if args.action == "import":
        return ams_firmware_import(args, images)
    if args.action == "update":
        return ams_firmware_update(args, images)
    if args.action == "listen":
        return ams_firmware_listen(args)
    units = ams_units(args)
    # Bridge 24 and later read a unit's version again after an update, so
    # their reading stands; older ones keep the version from admission.
    firmware = (read_status(Path(args.run_dir)) or {}).get("firmware") or {}
    bridge_version = firmware.get("version")
    installed = ams_firmware.installed_versions() \
        if not isinstance(bridge_version, int) or bridge_version < 24 else {}
    if units:
        print("Connected AMS units:")
        for unit in units:
            family = unit["family"]
            name = ams_firmware.FAMILIES.get(family, "unknown AMS")
            listed = ams_firmware.versions(images, family) if family else []
            note = ""
            done = (installed.get(unit["uid"]) or {}).get("version")
            if done and unit["version"] and done != unit["version"]:
                # The bridge still holds the version it read at admission.
                print("  %-12s %-10s %-12s installed %s; the bridge reads "
                      "the new version after its next restart" % (
                          unit["uid"], name, done, done))
                continue
            if ams_firmware.version_unsupported(unit):
                print("  %-12s %-10s %-12s no update available for this "
                      "version" % (unit["uid"], name, unit["version"]))
                continue
            if unit["version"] and listed:
                step = ams_firmware.compare(unit["version"], listed[0])
                note = {"same": "the newest listed",
                        "upgrade": "%s is listed" % listed[0],
                        "downgrade": "newer than any listed"}[step]
            print("  %-12s %-10s %-12s %s%s" % (
                unit["uid"], name, unit["version"] or "version unknown",
                note, "" if unit["online"] else "  (offline)"))
    else:
        print("No AMS versions to show: the relay or the bridge did not "
              "answer (cortex-bridge.py status).")
    print()
    print("Listed AMS firmware (from Bambu Lab; * = on this computer):")
    for family, name in ams_firmware.FAMILIES.items():
        listed = ams_firmware.versions(images, family)
        if not listed:
            print("  %-10s none listed yet" % name)
            continue
        for version in listed:
            chosen = [i for i in images
                      if i.family == family and i.version == version]
            boards = ", ".join(
                i.hardware + ("*" if ams_firmware.cached_path(i).exists()
                              else "") for i in chosen)
            where = chosen[0].source or ""
            if not chosen[0].url:
                where += " offline package" if where else "offline package"
            print("  %-10s %s  %-12s %s" % (name, version, boards, where))
    return 0


def pick_unit(units: list, wanted: str):
    """The unit named by uid or bus index, or (None, why)."""
    if not wanted:
        return None, ("name the AMS with --unit (its id or index): %s"
                      % ", ".join("%s (index %s, %s)" % (
                          u["uid"], u["index"],
                          ams_firmware.FAMILIES.get(u["family"], "unknown"))
                          for u in units))
    for unit in units:
        if unit["uid"] == wanted or str(unit["index"]) == wanted:
            return unit, ""
    return None, "no AMS %s is connected to the bridge" % wanted


def wait_unit_version(args, unit: dict, version: str, seconds: float,
                      *, sleep=time.sleep, clock=time.monotonic) -> str:
    """The version the bridge reads for `unit` once it is online and reports
    `version`, or "" after `seconds`."""
    deadline = clock() + seconds
    while clock() < deadline:
        for other in ams_units(args):
            if other["uid"] == unit["uid"] and other["online"] and \
                    other["version"] == version:
                return version
        sleep(3.0)
    return ""


def probe_board(args, unit: dict, chosen: list):
    """([the image for this AMS's board], "") or ([], why). The bridge opens
    a session, reports the unit's model code in its first answer, and the
    session is aborted before any loader command (nothing is written)."""
    try:
        path = ams_firmware.fetch(chosen[0])
    except ams_firmware.AmsFirmwareError as exc:
        return [], str(exc)
    seen = {}

    def on_line(event):
        if event.get("event") == "probe":
            seen.update(event)
        elif event.get("event") == "result":
            seen["result"] = event
    try:
        control_request(
            {"method": "ams_update", "image": str(path),
             "index": unit["index"], "family": unit["family"],
             "model": ams_update.model_for(unit["family"],
                                           chosen[0].hardware),
             "probe": True},
            run_dir=Path(args.run_dir), on_line=on_line, timeout=60.0)
    except OSError as exc:
        return [], "the relay did not answer (%s)" % (exc.strerror or exc)
    code = seen.get("model_code", "")
    if not code:
        result = seen.get("result") or {}
        return [], ("the bridge did not report which board this AMS has (%s)"
                    % (result.get("message") or "no model code"))
    for image in chosen:
        if ams_update.model_for(unit["family"], image.hardware) == code:
            print("The AMS reports board %s." % code)
            return [image], ""
    return [], ("the AMS reports board %r, which no listed image is for "
                "(%s); nothing was changed"
                % (code, ", ".join(i.hardware for i in chosen)))


def ams_firmware_update(args, images: list) -> int:
    if not ensure_relay_current(args, "ams_update"):
        return 1
    units = ams_units(args)
    if not units and not args.resume:
        print("The bridge did not report its AMS units (cortex-bridge.py "
              "status).", file=sys.stderr)
        return 1
    unit, why = pick_unit(units, args.unit)
    if unit is None and args.resume:
        # An AMS waiting in its loader is not in the bridge's list: it is
        # named by its bus index and model instead.
        if not args.unit.isdigit() or not args.family:
            print("--resume needs --unit <bus index> and --family",
                  file=sys.stderr)
            return 2
        unit = {"uid": "index %s" % args.unit, "index": int(args.unit),
                "family": args.family, "online": False, "version": ""}
    if unit is None:
        print(why, file=sys.stderr)
        return 2
    if ams_firmware.version_unsupported(unit):
        # An unknown or garbled version reading: refused whatever the
        # options (the bridge may refuse too, unsupported-version).
        print("%s reports firmware version %s; no update is available for "
              "it. Nothing was changed." % (unit["uid"], unit["version"]),
              file=sys.stderr)
        return 1
    family = unit["family"]
    name = ams_firmware.FAMILIES.get(family, "unknown AMS")
    if family is None:
        print("The bridge does not know which AMS model %s is."
              % unit["uid"], file=sys.stderr)
        return 1
    try:
        chosen = ams_firmware.choose(images, family, args.version)
    except ams_firmware.AmsFirmwareError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.board:
        chosen = [i for i in chosen if i.hardware == args.board]
    if len(chosen) > 1 and not args.resume:
        # Several board revisions (the AMS 1's rev7 and rev8): ask the bridge
        # which board this AMS is, without sending it to its loader.
        chosen, why = probe_board(args, unit, chosen)
        if not chosen:
            print(why, file=sys.stderr)
            return 1
    if len(chosen) != 1:
        print("%s %s comes for boards %s: name one with --board"
              % (name, chosen[0].version if chosen else args.version,
                 ", ".join(i.hardware for i in chosen) or "(none)"),
              file=sys.stderr)
        return 2
    image = chosen[0]
    try:
        path = ams_firmware.fetch(image)
    except ams_firmware.AmsFirmwareError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    installed = unit["version"]
    step = ams_firmware.compare(installed, image.version) if installed \
        else "update"
    if step == "same" and not args.force:
        print("%s %s already runs %s (--force to install it again)."
              % (name, unit["uid"], installed))
        return 0
    state = printer_state(args.moonraker)
    if state is None and refuse_unknown_printer(
            args.moonraker, getattr(args, "assume_idle", False),
            "--assume-idle"):
        return 1
    if state in ("printing", "paused"):
        print("Klipper is %s: update the AMS when no print runs." % state,
              file=sys.stderr)
        return 1
    print("%s %s (index %s): %s -> %s (%s)" % (
        name, unit["uid"], unit["index"], installed or "unknown",
        image.version, step))
    print("The AMS stops answering for a minute or two while it updates; "
          "Klipper stays connected. Do not power the AMS or the bridge off "
          "until this says Done.")
    if not confirm("Update it now?", args.yes):
        print("Nothing was changed.")
        return 1
    model = ams_update.model_for(family, image.hardware)
    shown = {"block": -10, "result": None}
    started = time.monotonic()

    def stamp():
        return "%6.2fs " % (time.monotonic() - started) if args.verbose \
            else ""

    def on_line(event):
        kind = event.get("event")
        if kind == "result":
            shown["result"] = event
        elif kind == "phase":
            text = event.get("text") or event.get("phase")
            if event.get("banner") and event.get("phase") == "isolate":
                text += " (loader: %s)" % event["banner"]
            print("  " + stamp() + text, flush=True)
        elif kind == "progress":
            block, total = event["block"], event["blocks"]
            if block - shown["block"] >= max(1, total // 10) or \
                    block + 1 == total:
                shown["block"] = block
                print("    block %d of %d%s" % (
                    block + 1, total, ", %d repeats" % event["retries"]
                    if event.get("retries") else ""), flush=True)
        elif kind == "loader" and args.verbose:
            print("    %sloader 0x%04x: %s" % (stamp(), event["source"],
                                            event["line"]), flush=True)
        elif kind == "units":
            states = ", ".join("index %s %s" % (u["index"], u["state"])
                               for u in event["units"])
            print("  After the update: " + states, flush=True)
            if event.get("after"):
                shown["after"] = event["after"]

    # --wait-loader: an AMS left in its loader names its board only when it
    # powers up, so it is switched on while the bridge keeps asking; each
    # attempt that finds no loader (15 s) is safe and is repeated.
    give_up = time.monotonic() + max(0, args.wait_loader)
    while True:
        shown["result"] = None
        try:
            last = control_request(
                {"method": "ams_update", "image": str(path),
                 "index": unit["index"], "family": family, "model": model,
                 "resume": bool(args.resume)},
                run_dir=Path(args.run_dir), on_line=on_line, timeout=900.0)
        except OSError as exc:
            print("The relay did not answer (%s): is cortex-bridge running?"
                  % (exc.strerror or exc), file=sys.stderr)
            return 1
        # The result comes before the after-update unit states.
        result = shown["result"] or last or {}
        if result.get("code") != "no-loader" or time.monotonic() > give_up:
            break
        print("  No loader yet; asking again (switch the AMS on now if it "
              "is off).", flush=True)
    if result.get("ok"):
        if not unit["uid"].startswith("index "):
            try:
                ams_firmware.record_installed(unit["uid"], image.version)
            except OSError:
                pass
        after = shown.get("after") or result.get("after")
        if result.get("code") == "no-rejoin" and not after:
            # The loader accepted the image; the unit took longer than the
            # bridge's wait to answer. The bridge reads its version as soon
            # as it does.
            print("  The AMS is restarting; waiting for it to answer...",
                  flush=True)
            after = wait_unit_version(args, unit, image.version, 60.0)
        if result.get("code") == "no-rejoin" and not after:
            print("Done: %s %s accepted %s but has not answered yet; if it "
                  "stays offline for two minutes, power it off and on."
                  % (name, unit["uid"], image.version))
        else:
            print("Done: %s %s now runs %s." % (name, unit["uid"],
                                                after or image.version))
        # Some of what Klipper knows about an AMS follows its firmware
        # version (an AMS HT on 04.x feeds while it dries); Klipper reads it
        # again at FIRMWARE_RESTART.
        state = printer_state(args.moonraker)
        if args.no_restart or state in ("printing", "paused"):
            print("Run FIRMWARE_RESTART (Mainsail: FIRMWARE RESTART) when no "
                  "print runs, so Klipper sees what the new firmware can do.")
        else:
            restart_klipper(args.moonraker,
                            why=" to read what the new firmware can do")
        return 0
    print("Update failed: %s" % (result.get("message") or
                                 result.get("code") or "no answer"),
          file=sys.stderr)
    if result.get("error") == "unknown-method":
        print("The bridge relay runs older OpenAMS code: run sudo systemctl "
              "restart %s, then FIRMWARE RESTART in Mainsail, then this "
              "command again." % RELAY_SERVICE, file=sys.stderr)
    return 1


def ams_firmware_listen(args) -> int:
    """Show every AMS loader line on the bus for a while: an AMS that waits
    in its loader (after an interrupted update) prints one every second."""
    if not ensure_relay_current(args, "ams_listen"):
        return 1
    started = time.monotonic()
    heard = {"lines": 0, "result": None}

    def on_line(event):
        kind = event.get("event")
        if kind == "loader":
            heard["lines"] += 1
            print("  %6.2fs  0x%04x: %s" % (time.monotonic() - started,
                                           event["source"], event["line"]),
                  flush=True)
        elif kind == "result":
            heard["result"] = event

    print("Listening for AMS loaders for %d s..." % args.seconds)
    try:
        last = control_request({"method": "ams_listen",
                                "seconds": args.seconds},
                               run_dir=Path(args.run_dir), on_line=on_line,
                               timeout=args.seconds + 30)
    except OSError as exc:
        print("The relay did not answer (%s)." % (exc.strerror or exc),
              file=sys.stderr)
        return 1
    result = heard["result"] or last or {}
    if not result.get("ok"):
        print("Could not listen: %s" % (result.get("message") or "no answer"),
              file=sys.stderr)
        return 1
    print("No AMS loader is talking." if not heard["lines"] else
          "%d loader line(s): an AMS waits in its loader; run the update "
          "for it again." % heard["lines"])
    return 0


def ams_firmware_import(args, images: list) -> int:
    if not args.package:
        print("import needs a Bambu offline package: ams-firmware import "
              "<file.zip>", file=sys.stderr)
        return 2
    try:
        results = ams_firmware.import_package(Path(args.package).expanduser(),
                                              images)
    except ams_firmware.AmsFirmwareError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not results:
        print("%s holds no AMS firmware this OpenAMS lists." % args.package)
        return 1
    status = 0
    for image, path, error in results:
        if path:
            print("%s: checked, %d bytes, %s" % (image.label, image.size,
                                                 path))
        else:
            print("%s: not imported: %s" % (image.label, error),
                  file=sys.stderr)
            status = 1
    return status


def ams_firmware_fetch(args, images: list) -> int:
    try:
        chosen = ams_firmware.choose(images, args.family or "ams_ht",
                                     args.version)
    except ams_firmware.AmsFirmwareError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    status = 0
    for image in chosen:
        if args.board and image.hardware != args.board:
            continue
        try:
            path = ams_firmware.fetch(image)
        except ams_firmware.AmsFirmwareError as exc:
            print("%s: %s" % (image.label, exc), file=sys.stderr)
            status = 1
            continue
        print("%s: checked, %d bytes, %s" % (image.label, image.size, path))
    return status


PHASE_TEXT = {
    "entering": "Asking the bridge to enter update mode",
    "waiting-receiver": "Waiting for the bridge's update receiver",
    "authenticating": "The bridge is checking the package",
    "writing": "Writing the firmware",
    "restarting": "The bridge is restarting",
    "done": "Done",
}


def print_failure(explanation: dict, detail: str = "") -> None:
    lines = update_messages.lines(explanation, detail)
    print("Update failed: %s" % lines[0], file=sys.stderr)
    for line in lines[1:]:
        print(line, file=sys.stderr)


def print_explanation(explanation: dict) -> None:
    for line in update_messages.lines(explanation):
        print(line)


def confirm_installed(version: int, firmware) -> int:
    """Report what the bridge says after an install; 1 on a mismatch."""
    if firmware and firmware.get("state") == "known":
        if firmware.get("version") == version:
            print("The bridge now runs version %d." % version)
            return 0
        print("The bridge restarted but reports version %s, not %d. Run "
              "`cortex-bridge.py support` and send support the report."
              % (firmware.get("version"), version), file=sys.stderr)
        return 1
    print("The bridge restarted; its version could not be read yet (%s). "
          "Check it with `cortex-bridge.py version`."
          % bridge_info.unknown_reason(firmware))
    return 0


# `update` exits with this when the bridge installed the firmware but does
# not start it (updater.InstalledNotStarting); 130 after Ctrl-C (SIGINT),
# 143 after SIGTERM.
EXIT_NOT_STARTING = 3
EXIT_INTERRUPTED = 130
EXIT_TERMINATED = 143


class UpdateTerminated(BaseException):
    """SIGTERM during `update`: unwinds like Ctrl-C (finally blocks release
    the lock and the ports), never caught by an ``except Exception``."""


def _terminate(signum, frame):
    # A second SIGTERM ends the command at once.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    raise UpdateTerminated()


STOPS = (KeyboardInterrupt, UpdateTerminated)


def interrupted(phase, stop=None) -> int:
    """What stopping an update (Ctrl-C, or SIGTERM: ``stop``) left, from
    the last phase the updater reported, and that running it again is safe.
    Returns the exit code: 130 for Ctrl-C, 143 for SIGTERM."""
    if phase in ("writing",):
        where = ("while the bridge was writing the firmware: it stays in "
                 "update mode until an update completes")
    elif phase in ("restarting", "done"):
        where = ("after the bridge had written the firmware: it is "
                 "restarting; check it with `cortex-bridge.py version`")
    elif phase is None:
        where = "before anything was sent to the bridge"
    else:
        where = ("before the bridge wrote anything: it keeps the firmware it "
                 "had (if it is in update mode, it waits there for up to 30 "
                 "seconds)")
    print("\nUpdate stopped %s. Running the update again is safe." % where,
          file=sys.stderr)
    return EXIT_TERMINATED if isinstance(stop, UpdateTerminated) \
        else EXIT_INTERRUPTED


def update_direct(package_path: Path, version: int, running) -> int:
    """Install a package with no relay running: this process opens the
    bridge's port itself (python3 and pyserial are all it needs)."""
    from . import updater
    shown = [None]
    phase_seen = [None]

    def progress(phase, done, total):
        phase_seen[0] = phase
        # One line per phase, then every 10 %.
        step = (phase, 10 * done // total if total else 0)
        if step == shown[0]:
            return
        shown[0] = step
        text = PHASE_TEXT.get(phase, phase)
        if total:
            text += " (%d%%)" % (100 * done // total)
        print("  " + text, flush=True)

    def repeating(attempt, attempts, error):
        print("  The bridge did not accept the update this time; repeating it "
              "(attempt %d of %d)." % (attempt + 1, attempts), flush=True)

    def running_version():
        # Asked only when a repeated update ends in a refusal: the version the
        # one attached bridge reports now, or None.
        try:
            running = [b for b in updater.find_bridges()
                       if b.state == updater.STATE_APPLICATION]
            if len(running) != 1:
                return None
            firmware = bridge_info.query_direct(running[0].device)
        except Exception:  # noqa: BLE001 - then the refusal stands
            return None
        if firmware and firmware.get("state") == "known":
            return firmware.get("version")
        return None

    try:
        report = updater.update_bridge_with_retry(package_path.read_bytes(),
                                                  progress=progress,
                                                  on_retry=repeating,
                                                  confirm_version=running_version)
    except STOPS as stop:
        return interrupted(phase_seen[0], stop)
    except OSError as exc:
        print_failure(update_messages.explain("OSError", detail=str(exc),
                                              running=running,
                                              package=version))
        return 1
    except updater.UpdateError as exc:
        print_failure(update_messages.explain_exception(
            exc, running=running, package=version),
            update_messages.technical_detail(type(exc).__name__, str(exc)))
        return 1
    print("Installed firmware version %s on bridge %s."
          % (report["version"], report.get("serial_number", "")))
    device = report.get("device")
    if not device:
        return 0
    try:
        firmware = bridge_info.query_direct(device)
    except Exception:  # noqa: BLE001 - the install itself succeeded
        firmware = None
    return confirm_installed(int(report["version"]), firmware)


def wait_for_firmware(run_dir: Path, seconds: float):
    """The relay's firmware answer after a restart, or None."""
    deadline = time.monotonic() + seconds
    while True:
        firmware = (read_status(run_dir) or {}).get("firmware")
        if firmware and firmware.get("state") != "querying":
            return firmware
        if time.monotonic() >= deadline:
            return firmware
        time.sleep(1.0)


def update_wait(args, package_path: Path, version: int,
                printing=None) -> int:
    """`update --wait`: hold the bridge's lock, wait for its update receiver
    and install the moment it appears (cortex_bridge.rescue)."""
    from . import updater
    run_dir = Path(args.run_dir)
    wait_s = max(1.0, float(args.wait))
    print("This waits up to %s for the bridge's update receiver and installs "
          "Cortex Bridge firmware version %d the moment it appears. While it "
          "waits the relay lets go of the bridge, so Klipper loses its AMS "
          "until it has finished." % (_duration(wait_s), version))
    if printing:
        print("The printer is %s (--force): that print loses its AMS now."
              % printing)
    # Units a relay here served: a second bridge may be the broken one,
    # out of sight between its update windows.
    known = rescue.known_units(rescue.state_dirs())
    served = unit_lock.unit_key(((read_status(run_dir) or {}).get("bridge")
                                 or {}).get("serial"))
    if served:
        known.add(served)
    if not confirm("Continue?", args.yes):
        print("Cancelled.")
        return 1
    shown = [None]
    phase_seen = [None]

    def progress(phase, done, total):
        phase_seen[0] = phase
        step = (phase, 10 * done // total if total else 0)
        if step == shown[0]:
            return
        shown[0] = step
        text = PHASE_TEXT.get(phase, phase)
        if total:
            text += " (%d%%)" % (100 * done // total)
        print("  " + text, flush=True)

    def say(text):
        print(text, flush=True)

    try:
        outcome = rescue.wait_and_update(
            package_path.read_bytes(), updater=updater,
            serial_number=args.serial, wait_s=wait_s, say=say,
            progress=progress, known=known)
    except STOPS as stop:
        return interrupted(phase_seen[0], stop)
    except OSError as exc:
        print_failure(update_messages.explain("OSError", detail=str(exc),
                                              package=version))
        return 1
    except updater.UpdateError as exc:
        print_failure(update_messages.explain_exception(exc, package=version),
                      update_messages.technical_detail(type(exc).__name__,
                                                       str(exc)))
        return 1
    if outcome.report is not None:
        report = outcome.report
        print("Installed firmware version %s on bridge %s."
              % (report["version"], report.get("serial_number", "")))
        if relay_running(run_dir):
            # The relay is back on the bridge: let the AMS come back, then
            # restart Klipper, which lost them while this waited.
            code = confirm_installed(int(report["version"]),
                                     wait_for_firmware(run_dir, 60.0))
            config_dir = Path(args.config_dir)
            expected = reconnect.expected_uids(read_status(run_dir),
                                               configured_uids(config_dir))
            wait_units_back(run_dir, expected,
                            labels=unit_labels(config_dir),
                            settle=0.0 if expected else 5.0)
            if not args.no_restart:
                restart_klipper(args.moonraker,
                                why=" to reconnect to the AMS units")
            return code
        device = report.get("device")
        if not device:
            return 0
        try:
            firmware = bridge_info.query_direct(device)
        except Exception:  # noqa: BLE001 - the install itself succeeded
            firmware = None
        return confirm_installed(int(report["version"]), firmware)
    if outcome.error is not None:
        exc = outcome.error
        print_failure(update_messages.explain_exception(exc, package=version),
                      update_messages.technical_detail(type(exc).__name__,
                                                       str(exc)))
        if isinstance(exc, updater.InstalledNotStarting):
            return EXIT_NOT_STARTING
        return 1
    if outcome.unverified:
        print("The bridge accepted firmware version %d and runs again, but "
              "its version could not be read (it was not interrupted to find "
              "out). Check it with `cortex-bridge.py version`." % version)
        return 0
    print("No update receiver appeared within %s. Unplug the bridge's USB "
          "cable, plug it back in and run this again; if it still does not "
          "appear, run `cortex-bridge.py support` and send support the "
          "report." % _duration(wait_s), file=sys.stderr)
    return 1


def cmd_forget_refusals(args) -> int:
    """Forget the firmware the bridges' boots refused (all bridges, or one),
    so the relay may install it again at once: after a repair, for example.
    With --served, also which bridge the relay last served (after a bridge
    was replaced). Says where it looked."""
    looked, failed = [], []
    cleared = served = 0
    for directory in rescue.state_dirs():
        try:
            os.stat(directory)
        except PermissionError:
            # A directory this user may not even look into (a parent of it
            # is private) is someone else's, not absent.
            looked.append("%s (not this user's)" % directory)
            failed.append(directory)
            continue
        except OSError:
            pass
        if not os.path.isdir(directory):
            looked.append("%s (nothing there)" % directory)
            continue
        if not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
            looked.append("%s (not this user's)" % directory)
            failed.append(directory)
            continue
        path = os.path.join(directory, rescue.STATE_FILE)
        if os.path.exists(path):
            memory = rescue.RejectionMemory(path)
            count = memory.forget_unit(args.serial)
            if memory.problem:
                looked.append("%s (%s)" % (directory, memory.problem))
                failed.append(directory)
                continue
            cleared += count
        if args.served:
            served += rescue.forget_served(directory, args.serial)
        looked.append(directory)
    print("Looked in: %s." % ", ".join(looked))
    if failed:
        print("Could not forget anything in %s: run it as the relay's user or "
              "with sudo." % ", ".join(failed), file=sys.stderr)
        return 1
    which = " for bridge %s" % args.serial if args.serial else ""
    if cleared:
        print("Forgot %d refused firmware package%s%s: the relay may install "
              "the bundled firmware again the next time the bridge offers its "
              "update mode." % (cleared, "" if cleared == 1 else "s", which))
    else:
        print("No refused bridge firmware is remembered%s." % which)
    if args.served:
        print("Forgot %d served bridge%s%s: the relay takes the next bridge "
              "it finds." % (served, "" if served == 1 else "s", which)
              if served else "No served bridge is remembered%s." % which)
    return 0


def cmd_update(args) -> int:
    """`update`, stoppable at every wait: Ctrl-C (SIGINT) and SIGTERM both
    say where the update stopped, release the lock and the ports, and exit
    with 130 or 143. SIGINT keeps whatever this process was given: a shell
    without job control starts background commands with it ignored on
    purpose, so a Ctrl-C meant for the foreground does not stop them; stop
    such a command with SIGTERM."""
    try:
        previous = signal.signal(signal.SIGTERM, _terminate)
    except ValueError:              # not the main thread: leave it alone
        previous = None
    try:
        return update_command(args)
    except STOPS as stop:
        # Stopped outside the install itself (the lock wait, the checks
        # before it): nothing was sent to the bridge.
        return interrupted(None, stop)
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def update_command(args) -> int:
    from . import updater
    run_dir = Path(args.run_dir)
    if args.file:
        package_path = Path(args.file).expanduser().resolve()
        source = "file"
    else:
        package = bridge_firmware.latest_bundled()
        if package is None:
            print("No bridge firmware is bundled with this OpenAMS version "
                  "yet. Update OpenAMS to receive new firmware when it is "
                  "released.")
            return 0
        package_path = Path(package["path"])
        source = "bundled"
    try:
        info = updater.inspect_package(package_path.read_bytes())
    except OSError as exc:
        print_failure(update_messages.explain(
            "PackageRefused", detail="it cannot be read (%s)" % exc.strerror))
        return 1
    except updater.UpdateError as exc:
        print_failure(update_messages.explain_exception(exc),
                      update_messages.technical_detail(type(exc).__name__,
                                                       str(exc)))
        return 1
    version = int(info["version"])

    state, idle = printer_activity(args.moonraker)
    waiting = getattr(args, "wait", None) is not None
    # An unknown print state could be a print: refused unless --assume-idle
    # (with or without --wait). Klipper not running at all is not a print.
    if state is None and idle is None and refuse_unknown_printer(
            args.moonraker, getattr(args, "assume_idle", False),
            "--assume-idle"):
        return 1
    # `--wait --force` is for a bridge that does not work while a print is
    # still on; --yes never skips this.
    forced = waiting and getattr(args, "force", False)
    busy = state if state in ("printing", "paused") else \
        "running G-code (idle_timeout: Printing)" if idle == "Printing" \
        else None
    if busy is not None and not forced:
        print_failure(update_messages.explain("PrinterBusy", detail=busy))
        if waiting:
            print("While `update --wait` waits, the relay lets go of the "
                  "bridge and the print loses its AMS. If the bridge is not "
                  "working anyway, add --force.", file=sys.stderr)
        return 1
    # A relay this user may not reach holds the bridge's port and would take
    # it back after an install, before this command's direct follow-up; so
    # with or without --wait such a user is told whom to run as (H-17).
    other = None if relay_running(run_dir) else relay_unreachable(run_dir)
    if other is not None:
        print_failure(update_messages.explain("RelayOtherUser", detail=other))
        return 1
    if waiting:
        return update_wait(args, package_path, version, printing=busy)

    # With the relay running it owns the bridge's port and installs the
    # package; without it this command talks to the bridge itself.
    relayed = relay_running(run_dir)
    found = installed_firmware(run_dir)
    if found["usb"] is None:
        print_failure(update_messages.explain("BridgeNotFound"))
        return 1
    if found["usb"] == "fault":
        print_failure(update_messages.explain(
            "BridgeFault", fault_code=found["fault"]))
        return 1
    firmware = found["firmware"] or {}
    running = firmware.get("version") if firmware.get("state") == "known" \
        else None
    if running is not None and version <= running:
        if version == running:
            print_explanation(update_messages.explain(
                "AlreadyInstalled", running=running, package=version))
            return 0
        print_explanation(update_messages.explain(
            "OlderThanInstalled", running=running, package=version))
        return 0 if source == "bundled" else 1

    if found["usb"] == "receiver":
        print("The bridge is waiting for firmware. This installs Cortex Bridge "
              "firmware version %d." % version)
    elif running is not None:
        print("This installs Cortex Bridge firmware version %d (the bridge "
              "runs version %d)." % (version, running))
    else:
        print("This installs Cortex Bridge firmware version %d (the version "
              "the bridge runs is unknown: %s)."
              % (version, bridge_info.unknown_reason(found["firmware"])))
    if relayed:
        print("Klipper loses the AMS for about a minute and is restarted "
              "afterwards. Keep the bridge powered until it finishes.")
    else:
        print("The bridge restarts and is back within a minute. Keep it "
              "powered until it finishes.")
    if not confirm("Continue?", args.yes):
        print("Cancelled.")
        return 1
    if not relayed:
        # No relay: this process reaches the bridge itself, holding its lock
        # so that no other update (or a relay started meanwhile) competes.
        lock = unit_lock.UnitLock(unit_lock.unit_key(found.get("serial")))
        # The relay holds the lock for an instant twice a second to see
        # whether someone else does: only a lock still held is an update.
        if not lock.acquire(timeout=rescue.LOCK_PROBE_S):
            print("Another update is running on this bridge; waiting for it "
                  "to finish.", flush=True)
            if not lock.acquire(timeout=rescue.WAIT_DEFAULT_S):
                print_failure(update_messages.explain(
                    "UpdateError", reason_code="locked"))
                return 1
        try:
            return update_direct(package_path, version, running)
        finally:
            lock.release()
    # The units to wait for once the bridge is back: all that run now.
    expected = reconnect.expected_uids(read_status(run_dir),
                                       configured_uids(Path(args.config_dir)))
    labels = unit_labels(Path(args.config_dir))
    # Moonraker's update entry from an earlier install restarted Klipper only
    # (Moonraker refused the relay in it): correct it once.
    conf = moonraker_conf.fix_file(Path(args.config_dir) / "moonraker.conf")
    if conf["changed"]:
        print("moonraker.conf: the OpenAMS update entry now has '%s' (the old "
              "file is kept as %s)." % (conf["line"], conf["backup"]))
    # An earlier installer could glue the relay's name to the last service
    # in moonraker.asvc: split it back.
    asvc = moonraker_asvc.repair(Path(args.config_dir).parent /
                                 "moonraker.asvc")
    if asvc["changed"]:
        print("moonraker.asvc: one service name per line again (the old file "
              "is kept as %s)." % asvc["backup"])
    job = UpdateJob(args, run_dir, expected, labels)
    try:
        code = job.run(package_path, source, version, running)
    except STOPS as stop:
        print("\nStopped waiting. The relay goes on with the update by "
              "itself; check it with `cortex-bridge.py status`. Running the "
              "update again is safe once it has finished.", file=sys.stderr)
        code = EXIT_TERMINATED if isinstance(stop, UpdateTerminated) \
            else EXIT_INTERRUPTED
    finally:
        job.release_hold()
    if conf["changed"] or asvc["changed"]:
        # Moonraker reads both files only when it starts.
        try:
            moonraker(args.moonraker, "/server/restart", post=True)
            print("Moonraker restarted to read the corrected files.")
        except (OSError, ValueError, urllib.error.URLError):
            print("Restart Moonraker (or the printer) so it reads the "
                  "corrected files.")
    return code


UPDATE_HOLD = "OAMSM_UPDATE_HOLD"
HOLD_SETTLE = 1.0     # the followers' stop counts as an operation ~0.7 s
BUSY_WAIT = 10.0      # how long the bridge gets to say it is idle after the hold
BUSY_POLL = 0.5
# What a busy AMS is doing (bridge_snapshot.OP_KIND), in words.
OPERATION_WORDS = {
    "load": "loading", "unload": "unloading", "cancel": "cancelling",
    "follower_on": "following the extruder", "follower_off":
    "stopping its follower", "dryer_start": "starting its dryer",
    "dryer_stop": "stopping its dryer", "clear_fault": "clearing a fault",
    "tag_read": "reading a tag", "calibrate": "calibrating"}


def bridge_busy(run_dir: Path):
    """Whether an AMS operation is active on the bridge now (it would refuse
    update mode): the relay asks the bridge afresh (bridge_info.BusyProbe).
    True or False; None when the relay cannot ask (it is older, not
    connected, or the bridge does not say)."""
    status = read_status(run_dir)
    if not status or status.get("state") != "running" or \
            relay_lacks(status, bridge_info.BUSY_METHOD):
        return None
    try:
        reply = control_request({"method": bridge_info.BUSY_METHOD},
                                run_dir=run_dir, timeout=30.0)
    except (OSError, ValueError):
        return None
    if reply.get("event") != "bridge_busy" or not reply.get("ok"):
        return None
    return bool(reply.get("busy"))


def busy_units(args, labels) -> list:
    """The AMS units the bridge's snapshot shows working, as "uid (kind):
    doing what"; empty when it does not say."""
    snapshot = (status_snapshot(args) or {}).get("snapshot") or {}
    out = []
    for unit in snapshot.get("units") or []:
        operation = (unit or {}).get("operation") or {}
        if operation.get("active"):
            kind = operation.get("kind")
            out.append("%s: %s" % (
                reconnect.label(str(unit.get("uid")), labels),
                OPERATION_WORDS.get(kind, kind or "working")))
    return out


class UpdateJob:
    """One relayed bridge update, from the follower hold to Klipper back.

    Nothing reaches Klipper's AMS until the bridge says it is idle: OpenAMS
    first holds every follower off (OAMSM_UPDATE_HOLD; the armed follower of
    a loaded lane is what keeps a printer with filament loaded busy), then
    the bridge is asked through the live relay until it answers idle. A
    bridge still busy is turned down there, the hold released, Klipper
    untouched. Once the relay restarts or the bridge leaves its session,
    Klipper has lost the AMS: every way out brings it back as after an
    install (FIRMWARE_RESTART, every AMS back, one more restart when one
    still holds a stop), except a bridge left waiting for firmware, whose
    AMS stay offline until an update succeeds."""

    def __init__(self, args, run_dir, expected, labels):
        self.args = args
        self.run_dir = run_dir
        self.expected = expected
        self.labels = labels
        self.held = False
        self.disrupted = ""        # why Klipper lost the AMS, once it has
        self.klipper_restarted = False

    # -- the follower hold -------------------------------------------------

    def hold(self):
        """Ask OpenAMS to hold the followers; None when held or not needed,
        or a refusal explanation."""
        state, idle = printer_activity(self.args.moonraker)
        if state is None and idle is None:
            return None             # Klipper or Moonraker away: no follower
        ok, message = run_gcode(self.args.moonraker, UPDATE_HOLD + " ENABLE=1")
        if ok:
            self.held = True
            print("OpenAMS holds the AMS followers off for the update.")
            return None
        if "while a print is" in message:
            return update_messages.explain("PrinterBusy", detail=message)
        # An OpenAMS whose Klipper still runs the code from before this
        # command (or a Klipper not ready): the bridge is asked as it is.
        print("OpenAMS could not hold the followers (%s); the bridge is "
              "asked as it is." % (message.strip().splitlines()[0]
                                   if message.strip() else "no answer"))
        return None

    def release_hold(self):
        """Let the followers re-arm. After Klipper lost the AMS there is
        nothing to release: the FIRMWARE_RESTART that brings it back starts
        without the hold (it is never saved)."""
        if not self.held:
            return
        self.held = False
        if self.disrupted:
            return
        ok, message = run_gcode(self.args.moonraker,
                                UPDATE_HOLD + " ENABLE=0")
        if ok:
            print("OpenAMS re-arms the AMS followers.")
        else:
            print("The followers stay held until FIRMWARE RESTART (%s)."
                  % (message.strip().splitlines()[0] if message.strip()
                     else "no answer"))

    def wait_idle(self):
        """Ask the bridge until it is idle, every BUSY_POLL for up to
        BUSY_WAIT; True, False (still busy) or None (it cannot be asked). An
        idle answer is the bridge's own update gate, open at that moment."""
        if self.held:
            # The followers' stop is itself an operation for about 0.7 s.
            time.sleep(HOLD_SETTLE)
        deadline = time.monotonic() + BUSY_WAIT
        while True:
            busy = bridge_busy(self.run_dir)
            if busy is None:
                return None
            if not busy:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(BUSY_POLL)

    def refuse_busy(self):
        print_failure(update_messages.explain(
            "BridgeBusy", detail=", ".join(busy_units(self.args, self.labels)),
            reason_code=" ".join(word for word, on in (
                ("held", self.held), ("restarted", self.disrupted)) if on)))
        if self.disrupted:
            self.restore()
        return 1

    # -- Klipper back --------------------------------------------------------

    def reconnect(self):
        """FIRMWARE_RESTART now, while the AMS are away, then wait for every
        expected AMS. Returns (time sent or None, reconnect.progress())."""
        restarted_at = None
        if not self.args.no_restart:
            # Restarted only once the AMS were back, the Klipper that ran
            # through the outage reached them first and left one stopped
            # (a customer's update to bridge 29). Started now, Klipper finds
            # each AMS as it comes back, waiting for its port to answer.
            if send_firmware_restart(self.args.moonraker):
                restarted_at = time.monotonic()
                self.klipper_restarted = True
                print("Klipper restarted (FIRMWARE_RESTART); it connects to "
                      "each AMS as it comes back.")
            else:
                print("Moonraker did not take FIRMWARE_RESTART: once the AMS "
                      "are back, press FIRMWARE RESTART in Mainsail.")
        seen = wait_units_back(self.run_dir, self.expected, labels=self.labels,
                               sleep=time.sleep, clock=time.monotonic)
        for line in reconnect.summary(self.expected, seen, seen["waited"],
                                      self.labels):
            print(line)
        return restarted_at, seen

    def finish(self, restarted_at, seen):
        if restarted_at is not None:
            klipper_after_restart(self.args.moonraker, sent_at=restarted_at,
                                  missing=seen["missing"], labels=self.labels,
                                  sleep=time.sleep, clock=time.monotonic)
        elif self.args.no_restart:
            print("Klipper was not restarted (--no-restart): press FIRMWARE "
                  "RESTART in Mainsail to reconnect it to the AMS.")

    def restore(self):
        print("Klipper lost the AMS %s; bringing it back." % self.disrupted)
        self.finish(*self.reconnect())

    # -- the update ------------------------------------------------------

    def run(self, package_path, source, version, running) -> int:
        refusal = self.hold()
        if refusal is not None:
            print_failure(refusal)
            return 1
        # Asked before anything is touched, by a relay that can.
        if self.wait_idle() is False:
            return self.refuse_busy()
        # A relay still running the code from before an OpenAMS update is
        # restarted first. Klipper loses its AMS with the old relay's ports,
        # and the old relay installs the firmware just as well, so a restart
        # Moonraker refuses does not stop the update.
        if code_version.outdated(read_status(self.run_dir)):
            print("The bridge relay still runs OpenAMS code from before an "
                  "update; restarting it first.")
            if restart_relay(self.args, by_hand="The update goes on with the "
                             "running relay; restart it later with: sudo "
                             "systemctl restart %s" % RELAY_SERVICE,
                             sleep=time.sleep, clock=time.monotonic):
                self.disrupted = "when the bridge relay restarted"
                if self.wait_idle() is False:
                    return self.refuse_busy()
        accepted = []

        def show(line):
            event = line.get("event")
            if event == "accepted":
                # The relay has left the bridge session: Klipper loses the
                # AMS from here on.
                accepted.append(line)
                self.disrupted = ("while the bridge was asked to update")
            elif event == "progress":
                phase = line.get("phase", "")
                total = line.get("total") or 0
                text = PHASE_TEXT.get(phase, phase)
                if total:
                    text += " (%d%%)" % (100 * line.get("done", 0) // total)
                print("  " + text, flush=True)

        try:
            result = control_request(
                {"method": "update", "file": str(package_path),
                 "source": source}, run_dir=self.run_dir, on_line=show)
        except (OSError, ValueError) as exc:
            result = {"ok": False, "error": "OSError",
                      "message": "the relay connection ended: %s" % exc}
        if result.get("error") == "BridgeBusy" and not accepted:
            # The relay asked the bridge itself and turned the update down
            # with nothing touched: said here with what this command knows.
            return self.refuse_busy()
        explanation = {key: result[key] for key in
                       ("summary", "outcome", "action") if key in result}
        if not result.get("ok"):
            if len(explanation) != 3:
                explanation = update_messages.explain(
                    result.get("error", "error"),
                    detail=result.get("message", ""), running=running,
                    package=version)
            print_failure(explanation, update_messages.technical_detail(
                result.get("error", ""), result.get("message", "")))
            if result.get("post_state") in ("receiver", "fault"):
                print("Klipper lost the AMS %s; they stay offline until the "
                      "bridge runs its firmware again (see above), and "
                      "Klipper reconnects to them after the update that "
                      "brings it back." % self.disrupted)
            elif self.disrupted:
                self.restore()
            return 1
        if not result.get("changed", True):
            print_explanation(explanation)
            if self.disrupted:
                self.restore()
            return 0
        print("Installed. Waiting for the AMS to come back...")
        restarted_at, seen = self.reconnect()
        code = confirm_installed(version, wait_for_firmware(self.run_dir, 30))
        self.finish(restarted_at, seen)
        return code


def wait_units_back(run_dir: Path, expected: list, *, labels=None,
                    seconds=None, settle=0.0, show=True, sleep=time.sleep,
                    clock=time.monotonic) -> dict:
    """Wait until every unit in ``expected`` is online at once, or
    ``seconds`` pass, printing each as it first comes back (``show``). The
    units return one by one after a bridge restart, so the first is not the
    end. With ``settle``, a set that changed during the wait must then stay
    the same that long (units nobody expected may still be arriving); with
    none expected, the first unit online starts that settle. With neither,
    look for units the whole time. Returns ``reconnect.progress()`` at the
    end, with ``waited`` in seconds."""
    if seconds is None:
        seconds = reconnect.UNITS_BACK_WAIT if expected \
            else reconnect.ANY_UNIT_WAIT
    start = clock()
    shown = set()
    online = None
    changed = None          # when the online set last changed in the wait
    while True:
        seen = reconnect.progress(read_status(run_dir), expected)
        now = clock()
        waited = now - start
        current = set(seen["back"] + seen["extra"])
        if online is not None and current != online:
            changed = now
        online = current
        for uid in sorted(current - shown):
            shown.add(uid)
            if show:
                print("  %s is back (%d s)" % (reconnect.label(uid, labels),
                                                round(waited)), flush=True)
        settled = changed is None or now - changed >= settle
        if expected:
            done = not seen["missing"] and settled
        else:
            done = settle > 0 and bool(current) and (
                now - (changed or start) >= settle)
        if done or waited >= seconds:
            seen["waited"] = waited
            return seen
        sleep(1.0)


# ---------------------------------------------------------------------------
# klipper-started
# ---------------------------------------------------------------------------

SHUTDOWN_AT_START = reconnect.SHUTDOWN_AT_START
RESTART_SETTLE = 5.0        # the old Klipper exits, Moonraker reconnects
KLIPPER_READY_WAIT = 60.0
KLIPPER_STATES = {"error": "in error", "shutdown": "shut down",
                  "startup": "still starting", None: "not answering"}


def klipper_info(url: str):
    """(state, state_message) from Moonraker, or (None, "") while Klipper or
    Moonraker does not answer yet."""
    try:
        result = moonraker(url, "/printer/info").get("result", {})
    except (OSError, ValueError, urllib.error.URLError):
        return None, ""
    return result.get("state"), result.get("state_message", "")


def wait_klipper_settled(url: str, seconds: float, *, sleep=time.sleep,
                         clock=time.monotonic):
    """Wait until Klipper is ready, in error or shut down (or `seconds` pass);
    returns its last (state, state_message)."""
    deadline = clock() + seconds
    while True:
        state, message = klipper_info(url)
        if state in ("ready", "error", "shutdown") or clock() >= deadline:
            return state, message
        sleep(2.0)


def send_firmware_restart(url: str) -> bool:
    try:
        moonraker(url, "/printer/firmware_restart", post=True)
    except (OSError, ValueError, urllib.error.URLError):
        return False
    return True


def klipper_after_restart(url: str, *, sent_at: float, missing=(),
                          labels=None, sleep=time.sleep,
                          clock=time.monotonic) -> bool:
    """Wait for Klipper after a FIRMWARE_RESTART sent at ``sent_at``. When it
    stops in a way one more FIRMWARE_RESTART fixes (an AMS port that still
    reports an earlier Klipper's stop: the bridge keeps it until a connected
    Klipper resets it) and no AMS is ``missing``, send that one, once. True
    when Klipper is ready."""
    for attempt in (1, 2):
        settle = sent_at + RESTART_SETTLE - clock()
        if settle > 0:
            sleep(settle)
        state, message = wait_klipper_settled(url, KLIPPER_READY_WAIT,
                                              sleep=sleep, clock=clock)
        if state == "ready":
            print("Klipper is ready.")
            return True
        if attempt == 2 or missing or \
                not reconnect.restart_clears(state, message) or \
                not send_firmware_restart(url):
            break
        sent_at = clock()
        print("Klipper stopped with \"%s\": %s. Sent FIRMWARE_RESTART once "
              "more." % (reconnect.first_line(message),
                         reconnect.restart_reason(message)))
    said = KLIPPER_STATES.get(state, state)
    text = reconnect.first_line(message)
    if text:
        said += ": " + text
    if missing:
        print("Klipper is %s. It starts once every AMS in its config answers: "
              "when %s is back, press FIRMWARE RESTART in Mainsail."
              % (said, ", ".join(reconnect.label(uid, labels)
                                 for uid in missing)))
    elif state in (None, "startup"):
        print("Klipper is %s. Look at Mainsail in a minute; if it asks for "
              "FIRMWARE_RESTART, press FIRMWARE RESTART there." % said)
    else:
        print("Klipper is %s. Press FIRMWARE RESTART in Mainsail; if it stops "
              "the same way again, run `cortex-bridge.py support`." % said)
    return False


def restart_klipper(url: str, *, why: str = "", sleep=time.sleep,
                    clock=time.monotonic) -> bool:
    """FIRMWARE_RESTART, then wait for Klipper, with one more when it stops
    in a way that one fixes (see klipper_after_restart). True when Klipper is
    ready."""
    if not send_firmware_restart(url):
        print("Restart Klipper from Mainsail (FIRMWARE RESTART).")
        return False
    print("Klipper restarted (FIRMWARE_RESTART)%s." % why)
    return klipper_after_restart(url, sent_at=clock(), sleep=sleep,
                                 clock=clock)


def cmd_klipper_started(args, *, sleep=time.sleep, clock=time.monotonic) -> int:
    """After a Klipper start (the installer's): the bridge stops an AMS while
    Klipper is stopped, so Klipper can come up in error with "Can not update
    MCU '...' config as it is shutdown". That needs FIRMWARE_RESTART and
    nothing else; send it once, and say what happened."""
    state, message = wait_klipper_settled(args.moonraker, args.wait,
                                          sleep=sleep, clock=clock)
    if state == "ready":
        print("Klipper is ready.")
        return 0
    if state == "error" and SHUTDOWN_AT_START in message:
        print("Klipper started with an AMS still stopped by the bridge; "
              "sending FIRMWARE_RESTART.")
        try:
            moonraker(args.moonraker, "/printer/firmware_restart", post=True)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            print("Could not send it (%s). Run FIRMWARE RESTART in Mainsail."
                  % exc)
            return 1
        sleep(5.0)
        state, message = wait_klipper_settled(args.moonraker, args.wait,
                                              sleep=sleep, clock=clock)
        if state == "ready":
            print("Klipper is ready.")
            return 0
    print("Klipper is %s: %s" % (state or "not answering",
                                 (message or "").strip().splitlines()[0]
                                 if (message or "").strip() else "no message"))
    return 1


# ---------------------------------------------------------------------------
# support
# ---------------------------------------------------------------------------

def cmd_support(args, *, sources=None, ask=input, interactive=None,
                opener=None) -> int:
    """Write a redacted support report; with --submit, offer to send it.

    Nothing is ever sent without a configured destination and a yes typed
    in a terminal (``cortex_bridge.support_submit``)."""
    from cortex_bridge import support_report, support_submit
    sources = sources or support_report.Sources(args)
    if args.file:
        if not args.submit:
            print("--file names a report to send; add --submit.",
                  file=sys.stderr)
            return 2
        path = Path(args.file).expanduser()
        try:
            text = path.read_text("utf-8", errors="replace")
        except OSError as exc:
            print("Cannot read %s: %s" % (path, exc.strerror),
                  file=sys.stderr)
            return 1
        findings = support_report.check_text(text, sources)
        if findings:
            print("Nothing was sent: %s still has something that looks "
                  "private:" % path)
            for check, number, shown in findings[:10]:
                print("  line %d: %s (%s)" % (number, check, shown))
            print("Edit those lines out, or write a new report with "
                  "`cortex-bridge.py support`.")
            return 1
    else:
        report = support_report.build(sources)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = Path(args.output).expanduser() if args.output else \
            sources.logs_dir / ("cortex-bridge-support-%s.txt" % stamp)
        path.write_text(report.text, encoding="utf-8")
        print("Wrote %s" % path)
        print("  It holds: %s." % ", ".join(report.sections))
        print("  Removed before writing: %s." % report.removed_summary())
        print("  Next step `status` names: %s" % report.next_step)
        if args.print:
            print()
            print(report.text)
    destination = support_submit.configured(Path(args.config_dir), args.to)
    if not args.submit:
        print("Nothing was sent. Mainsail lists the report under Machine > "
              "Log files; attach it to your support request.")
        if destination is not None:
            print("To send it to %s instead, run `cortex-bridge.py support "
                  "--submit`." % destination.url)
        return 0
    print()
    return support_submit.submit(path, destination, ask=ask,
                                 interactive=interactive, opener=opener)


# ---------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="cortex-bridge.py",
        description="Set up, check and update a Cortex Bridge.")
    top.add_argument("--run-dir", default=str(RUN_DIR),
                     help=argparse.SUPPRESS)
    top.add_argument("--config-dir", default=str(default_config_dir()),
                     help="Klipper config folder (default %(default)s)")
    top.add_argument("--klipper-service", default="klipper",
                     help="Klipper's systemd service (default %(default)s)")
    top.add_argument("--moonraker", default=DEFAULT_MOONRAKER,
                     help="Moonraker URL (default %(default)s)")
    commands = top.add_subparsers(dest="command")

    status = commands.add_parser("status", help="what is connected, and the "
                                 "next step")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    configure = commands.add_parser(
        "config", help="add the connected AMS units to oams.cfg")
    configure.add_argument("--write", action="store_true",
                           help="write the file (default: only show)")
    configure.add_argument("--fresh", action="store_true",
                           help="start from the Cortex Bridge sample config")
    configure.add_argument("--replace-openams1", action="store_true",
                           help="comment out the OpenAMS 1 units, their "
                           "boards, groups and wired FPS, and add the "
                           "bridge's AMS in their place")
    configure.add_argument("--file", help="config file (default oams.cfg in "
                           "the config folder)")
    configure.add_argument("--wait", type=float, default=30.0,
                           help="seconds to wait for the AMS (default 30)")
    configure.add_argument("--yes", action="store_true",
                           help="do not ask before stopping Klipper")
    configure.set_defaults(func=cmd_config)

    started = commands.add_parser(
        "klipper-started", help="after a Klipper start, wait for it and "
        "FIRMWARE_RESTART once if an AMS was left stopped by the bridge")
    started.add_argument("--wait", type=float, default=60.0,
                         help="seconds to wait for Klipper (default 60)")
    started.set_defaults(func=cmd_klipper_started)

    ptfe = commands.add_parser("ptfe", help="convert a measured path length "
                               "to ptfe_length")
    ptfe.add_argument("millimetres", type=float)
    ptfe.set_defaults(func=cmd_ptfe)

    version = commands.add_parser(
        "version", help="the firmware version the bridge runs, and whether "
        "it is the newest")
    version.add_argument("--json", action="store_true",
                         help="machine-readable output; exit status 0 when "
                         "the installed version is known, else 1")
    version.add_argument("--wait", type=float, default=RELAY_ANSWER_WAIT,
                         help="seconds to wait for the bridge's answer "
                         "(default %(default)s)")
    version.set_defaults(func=cmd_version)

    firmware = commands.add_parser("firmware", help="list the bundled bridge "
                                   "firmware")
    firmware.set_defaults(func=cmd_firmware)

    update = commands.add_parser("update", help="install bridge firmware")
    update.add_argument("--file", help="an .oac2 package (default: the "
                        "newest bundled one)")
    update.add_argument("--yes", action="store_true",
                        help="do not ask for confirmation")
    update.add_argument("--no-restart", action="store_true",
                        help="do not restart Klipper afterwards")
    update.add_argument("--wait", nargs="?", type=float, default=None,
                        const=rescue.WAIT_DEFAULT_S, metavar="SECONDS",
                        help="wait for the bridge's update receiver and "
                        "install the moment it appears (default %d s): for a "
                        "bridge that does not start or that the relay cannot "
                        "reach (firmware 60 or later offers its receiver by "
                        "itself). Exits with %d when the bridge installed the "
                        "firmware but does not start it"
                        % (rescue.WAIT_DEFAULT_S, EXIT_NOT_STARTING))
    update.add_argument("--serial", help="the bridge's serial number, when "
                        "more than one is attached or known")
    update.add_argument("--force", action="store_true",
                        help="with --wait: wait even while Klipper prints "
                        "(the print loses its AMS)")
    update.add_argument("--assume-idle", action="store_true",
                        help="go on when the printer's state cannot be read "
                        "(Moonraker not answering)")
    update.set_defaults(func=cmd_update)

    forget = commands.add_parser(
        "forget-refusals", help="forget which bridge firmware the bridges "
        "refused, so the relay may install it again (after a repair)")
    forget.add_argument("--serial", help="only this bridge's (application "
                        "or update-mode serial number)")
    forget.add_argument("--served", action="store_true",
                        help="also forget which bridge the relay last "
                        "served (after replacing a bridge)")
    forget.set_defaults(func=cmd_forget_refusals)

    amsfw = commands.add_parser(
        "ams-firmware", help="the AMS units' own firmware: what they run and "
        "what Bambu Lab publishes")
    amsfw.add_argument("action", nargs="?", default="list",
                       choices=("list", "fetch", "import", "update",
                                "listen"),
                       help="list (default): versions installed and listed; "
                       "fetch: download and check an image; import: take "
                       "the listed images out of a Bambu offline package; "
                       "update: install a version on one AMS (upgrade or "
                       "downgrade); listen: show AMS loader lines on the "
                       "bus")
    amsfw.add_argument("package", nargs="?", default="",
                       help="with import: the offline package (.zip) from "
                       "bambulab.com > Support > Firmware download")
    amsfw.add_argument("--family", choices=sorted(ams_firmware.FAMILIES),
                       default="", help="with fetch or update --resume: "
                       "ams1, ams2 (AMS 2 Pro) or ams_ht (fetch default "
                       "ams_ht)")
    amsfw.add_argument("--version", default="latest",
                       help="with fetch: a version like 03.00.21.29, or "
                       "latest (default)")
    amsfw.add_argument("--board", default="",
                       help="with fetch or update: only this board revision "
                       "(rev7, rev8, ...)")
    amsfw.add_argument("--unit", default="",
                       help="with update: the AMS, by its id or bus index "
                       "(see list)")
    amsfw.add_argument("--yes", action="store_true",
                       help="with update: do not ask for confirmation")
    amsfw.add_argument("--force", action="store_true",
                       help="with update: install even the version it runs")
    amsfw.add_argument("--assume-idle", action="store_true",
                       help="with update or listen: go on when the printer's "
                       "state cannot be read (Moonraker not answering)")
    amsfw.add_argument("--resume", action="store_true",
                       help="with update: the AMS waits in its loader and is "
                       "not listed; name it with --unit <bus index> and "
                       "--family")
    amsfw.add_argument("--wait-loader", type=int, default=0, metavar="S",
                       help="with update: keep asking for the AMS's loader "
                       "for up to S seconds (switch the AMS on meanwhile)")
    amsfw.add_argument("--no-restart", action="store_true",
                       help="with update: do not FIRMWARE_RESTART Klipper "
                       "afterwards")
    amsfw.add_argument("--seconds", type=int, default=15,
                       help="with listen: how long (default %(default)s)")
    amsfw.add_argument("--verbose", action="store_true",
                       help="with update: also print the AMS loader's lines")
    amsfw.set_defaults(func=cmd_ams_firmware)

    kit = commands.add_parser(
        "kit", help="the CyberBrick Time-lapse Kit (bridge firmware 40 and "
        "later): its status, a shot, or its service on or off")
    kit.add_argument("action", nargs="?",
                     choices=("status", "shot", "on", "off"),
                     default="status")
    kit.add_argument("--p", type=int, default=1, choices=range(256),
                     metavar="P", help="the M1004 S5 P value (default 1)")
    kit.add_argument("--run-dir", default=str(RUN_DIR))
    kit.add_argument("--json", action="store_true")
    kit.set_defaults(func=cmd_kit)

    reset = commands.add_parser(
        "ams-reset-ids", help="reset the AMS numbering (bridge firmware 42 "
        "and later): every AMS goes offline, then you switch each one off "
        "and on again")
    reset.add_argument("--yes", action="store_true",
                       help="do not ask for confirmation")
    reset.add_argument("--assume-idle", action="store_true",
                       help="go on when the printer's state cannot be read "
                       "(Moonraker not answering)")
    reset.set_defaults(func=cmd_ams_reset_ids)

    support = commands.add_parser(
        "support", help="write a support report with private details "
        "removed; --submit offers to send it")
    support.add_argument("--output", help="report file (default "
                         "cortex-bridge-support-<date>.txt in the log "
                         "folder)")
    support.add_argument("--logs-dir", default=None,
                         help="Klipper's log folder (default %s)" %
                         default_logs_dir())
    support.add_argument(
        "--log-file", default="~/printer_data/logs/cortex-bridge.jsonl",
        help="the relay's support log")
    support.add_argument("--print", action="store_true",
                         help="also print the report")
    support.add_argument("--submit", action="store_true",
                         help="after writing it, show what would be sent "
                         "and send it if you answer yes (needs a "
                         "destination: support_url in [openams_bridge], "
                         "moonraker.conf, or --to)")
    support.add_argument("--to", metavar="URL",
                         help="with --submit: send to this https URL")
    support.add_argument("--file", help="with --submit: send this existing "
                         "report instead of writing a new one")
    support.set_defaults(func=cmd_support)
    return top


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    if not getattr(args, "func", None):
        parser().print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
