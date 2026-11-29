"""Reset the AMS numbering through a Cortex Bridge (firmware 42 and later),
as the stock printer's "Reset ID" does: the bridge forgets every AMS, the
user switches each one off and on again, and they come back numbered from
the lowest free index. Each AMS keeps its own /dev/oams/<uid> port, so
oams.cfg needs no change; only the index the bridge shows changes.

The relay sends the request and relays the bridge's reports; the CLI
(`cortex-bridge.py ams-reset-ids`) and Klipper (`OAMSM_RESET_AMS_IDS`) ask
the relay. This module needs nothing but the standard library, so the
Klipper side can import it from the checkout.
"""

from __future__ import annotations

import json
import os
import socket

from .cortexd import AMS_RESET_REPORT_PAYLOAD_SIZE, Message, MessageType

MIN_FIRMWARE = 42
METHOD = "ams_reset_ids"
# The relay's run directory (cortex_bridge/cli.py RUN_DIR), where its control
# socket is.
RUN_DIR = "/run/cortex-bridge"
EVENT = "ams_reset"

# What the user is told before and while the numbering is reset. The order
# sentence lives here and nowhere else.
ALL_UNITS_TEXT = ("This resets every AMS at once: they share one "
                  "daisy-chained cable.")
USER_TEXT = (
    "Resetting AMS numbering. " + ALL_UNITS_TEXT + " "
    "In a few seconds every AMS goes offline; that "
    "is expected. Then switch each AMS off and on again, one at a time, in "
    "the order you want them numbered; wait for each to come back before the "
    "next. OpenAMS shows the new numbering when they are back.")
POWER_CYCLE_TEXT = ("Every AMS is offline now: switch each one off and on "
                    "again.")

REPORT_FORMAT = 1
_OP_RESET_ALL = 1

# The bridge's report: (state, ok, message). "started" and "power-cycle" are
# progress; the others are refusals.
STATUS = {
    0: ("started", True, "the bridge is resetting the AMS numbering"),
    1: ("busy", False, "the bridge is busy: an AMS is moving or following "
        "filament, updating its firmware or drying; try again when it is "
        "idle"),
    2: ("no-master", False, "the bridge is not in control of the AMS line "
        "(another printer or bridge may be connected to it); run "
        "`cortex-bridge.py status`"),
    3: ("lane-loaded", False, "filament is loaded or partly fed on an AMS; "
        "unload it first"),
    4: ("power-cycle", True, POWER_CYCLE_TEXT),
}


def request():
    """The request that resets the numbering of every AMS."""
    return Message(MessageType.AMS_RESET_REQUEST, bytes((_OP_RESET_ALL,)))


def decode(payload: bytes) -> dict:
    """A report as {"status", "ok", "message"}. Raises ValueError when it is
    not one this host understands."""
    if len(payload) != AMS_RESET_REPORT_PAYLOAD_SIZE or \
            payload[0] != REPORT_FORMAT:
        raise ValueError("not an AMS reset report this relay reads")
    state, ok, message = STATUS.get(
        payload[1], ("unknown", False, "the bridge answered with a status "
                     "this OpenAMS does not know (%d)" % payload[1]))
    return {"status": state, "ok": ok, "message": message}


def supported(status) -> bool:
    """Whether the relay's bridge can reset the numbering: a running
    production bridge on firmware 42 or later (the relay's status file)."""
    if not isinstance(status, dict) or status.get("state") != "running":
        return False
    bridge = status.get("bridge") or {}
    firmware = status.get("firmware") or {}
    version = firmware.get("version") if firmware.get("state") == "known" \
        else None
    return (bridge.get("image") == "production" and isinstance(version, int)
            and version >= MIN_FIRMWARE)


# The family a support snapshot names, as a person knows it.
FAMILY_NAMES = {"ams1": "AMS 1", "ams2pro": "AMS 2 Pro", "ams_ht": "AMS HT"}


def _request(run_dir, request, *, on_line=None, timeout: float) -> dict:
    """One request to the relay's control socket: its last reply line, with
    ``on_line`` called for each. Raises OSError when the relay does not
    answer and ValueError for a reply that is not JSON."""
    path = os.path.join(str(run_dir), "control.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall((json.dumps(request) + "\n").encode("utf-8"))
        buffer, last = b"", {}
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


def ask_relay(run_dir, *, on_line=None, timeout: float = 120.0) -> dict:
    """Send {"method": "ams_reset_ids"} to the relay's control socket and
    return its last reply line, calling ``on_line`` with each. Raises OSError
    when the relay does not answer and ValueError for a reply that is not
    JSON."""
    return _request(run_dir, {"method": METHOD}, on_line=on_line,
                    timeout=timeout)


def ask_numbers(run_dir, *, timeout: float = 4.0) -> dict:
    """{id: {"index": n, "family": "AMS HT" or None}} for each AMS the
    bridge's support snapshot lists, its number on the bridge included; {}
    when the relay or the bridge cannot say."""
    try:
        reply = _request(run_dir, {"method": "support_snapshot"},
                         timeout=timeout)
    except (OSError, ValueError):
        return {}
    snapshot = reply.get("snapshot") if reply.get("ok") else None
    out = {}
    for unit in (snapshot or {}).get("units") or []:
        if not isinstance(unit, dict):
            continue
        uid, index = str(unit.get("uid") or ""), unit.get("index")
        if len(uid) != 12 or not isinstance(index, int) or \
                isinstance(index, bool):
            continue
        out[uid] = {"index": index,
                    "family": FAMILY_NAMES.get(str(unit.get("family")))}
    return out
