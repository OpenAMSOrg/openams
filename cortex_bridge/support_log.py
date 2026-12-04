# SPDX-License-Identifier: MIT
"""Bounded support logging for the Cortex Bridge relay.

Every record is a single JSON line whose fields come from a fixed allowlist,
so the log can be attached to a support request as it is: there is no field
through which Klipper frames, firmware bytes or anything else from the serial
streams can be written.
"""

from __future__ import annotations

import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re


LOG_SCHEMA = 1
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 4

_EVENT_FIELDS = {
    "service_start": frozenset((
        "daemon_version", "runtime_protocol", "port_selection",
        "pty_directory",
    )),
    "service_stop": frozenset(),
    "usb_connect": frozenset(("device",)),
    "usb_connected": frozenset(("device",)),
    "runtime_started": frozenset(("runtime_protocol",)),
    "runtime_attach": frozenset(),
    "runtime_detach": frozenset(),
    "runtime_roster": frozenset((
        "generation", "nodes", "online",
    )),
    "stale_device_removed": frozenset(("node", "device_link")),
    "node_created": frozenset(("node", "device_link")),
    "traffic_summary": frozenset((
        "generation", "nodes", "online", "bridge_to_host_messages",
        "bridge_to_host_bytes", "host_to_bridge_messages",
        "host_to_bridge_bytes", "invalid_host_frames",
        "klipper_resync_markers", "klipper_startup_preambles",
    )),
    "session_retry": frozenset(("phase", "reason")),
    "bridge_waiting": frozenset(("reason",)),
    # Output for an AMS's Klipper port was dropped because nothing read it
    # (no-reader: Klipper had the port closed; not-read: open but not read
    # until the PTY filled). Once per episode, with the bytes dropped so far.
    "pty_output_dropped": frozenset(("node", "reason", "dropped_bytes")),
    # A node's roster entry flapped offline and back (bridge firmware 76 and
    # later, after a mux protocol fault): kept with what it had queued, or
    # dropped because it did not come back within the hold (F-02).
    "node_flap_kept": frozenset(("node", "held_ms")),
    "node_flap_expired": frozenset(("node",)),
    "bridge_identity": frozenset((
        "result", "firmware_version", "boot_abi", "genuine_status",
        "reset_flags", "uptime_ms",
    )),
    "update_start": frozenset(("firmware_version", "source")),
    "update_phase": frozenset(("phase",)),
    "update_retry": frozenset(("attempt", "attempts", "reason")),
    "update_result": frozenset(("firmware_version", "result", "reason")),
    # A support snapshot was asked for: "ok" or the failure's code.
    "bridge_snapshot": frozenset(("result",)),
    # An AMS firmware update (bridge 22): which unit and image, and how it
    # ended, with the versions before and after ("none" when unknown).
    "ams_update_start": frozenset(("index", "family", "model", "size")),
    "ams_update_end": frozenset(("result", "reason", "before", "after")),
    # The CyberBrick kit (bridge 40) came or went.
    "kit_presence": frozenset(("present",)),
    # The AMS numbering reset (bridge 42): asked, then the bridge's answer
    # (started, power-cycle or a refusal).
    "ams_reset": frozenset(("result",)),
    # Bridge 60 rescue: the bundled firmware on an update receiver nobody
    # asked for (started, installed, rejected, failed, or skipped because
    # the boot refused it before).
    "rescue_install": frozenset(("firmware_version", "result", "reason")),
    # The relay keeps off a bridge whose lock an update holds: once when it
    # starts (with the holder's process ID, 0 when unknown), once when it
    # ends.
    "update_yield": frozenset(("result", "reason", "unit", "holder_pid")),
}

_CODE_FIELDS = frozenset((
    "port_selection", "phase", "reason", "result", "source",
    "family", "model", "before", "after",
))
_PATH_FIELDS = frozenset(("device", "device_link", "pty_directory"))
_CODE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]{0,63}$")
_PATH_PATTERN = re.compile(r"^/[A-Za-z0-9._/+:-]{1,191}$")
_NODE_PATTERN = re.compile(r"^[0-9a-f]{12}$")
# The bridge's own serial (kept in reports: the owner's decision of
# 2026-11-08), or its update receiver's ten digits.
_UNIT_PATTERN = re.compile(r"^(CB[0-9A-F]{12}|[0-9A-F]{10}|unknown)$")


class SupportLogError(ValueError):
    """The caller attempted to write something outside the schema."""


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """Create every log generation with mode 0640."""

    def _open(self):
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(self.baseFilename, flags, 0o640)
        os.fchmod(descriptor, 0o640)
        # FileHandler has `errors` only from Python 3.9; None is open()'s
        # own default, which is what 3.8 used.
        return open(
            descriptor, self.mode, encoding=self.encoding,
            errors=getattr(self, "errors", None), closefd=True,
        )


def _validated_value(field: str, value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value < 0 or value > 0xFFFFFFFFFFFFFFFF:
            raise SupportLogError(f"support-log integer is invalid: {field}")
        return value
    if not isinstance(value, str):
        raise SupportLogError(f"support-log value type is invalid: {field}")
    if field == "node":
        valid = _NODE_PATTERN.fullmatch(value)
    elif field == "unit":
        valid = _UNIT_PATTERN.fullmatch(value)
    elif field in _CODE_FIELDS:
        valid = _CODE_PATTERN.fullmatch(value)
    elif field in _PATH_FIELDS:
        valid = _PATH_PATTERN.fullmatch(value)
    else:
        valid = None
    if valid is None:
        raise SupportLogError(f"support-log string is invalid: {field}")
    return value


class GatewaySupportLog:
    """Write only approved diagnostic facts to a small rotating JSONL file."""

    def __init__(self, path: Path, *, max_bytes: int = DEFAULT_MAX_BYTES,
                 backup_count: int = DEFAULT_BACKUP_COUNT):
        self.path = Path(path)
        if max_bytes < 256 or not 1 <= backup_count <= 16:
            raise SupportLogError("support-log rotation bounds are invalid")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        self._logger = logging.getLogger(
            f"openams.cortex_bridge.support.{id(self):x}"
        )
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        self._handler = _PrivateRotatingFileHandler(
            self.path, maxBytes=max_bytes, backupCount=backup_count,
            encoding="utf-8",
        )
        self._handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger.addHandler(self._handler)

    def record(self, event_name: str, **fields) -> None:
        allowed = _EVENT_FIELDS.get(event_name)
        if allowed is None or set(fields) != allowed:
            raise SupportLogError("support-log event does not match schema")
        record = {
            "timestamp": datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "schema": LOG_SCHEMA,
            "record": event_name,
        }
        for field in sorted(fields):
            record[field] = _validated_value(field, fields[field])
        self._logger.info(json.dumps(
            record, sort_keys=True, separators=(",", ":"),
        ))

    def close(self) -> None:
        if self._handler is None:
            return
        self._logger.removeHandler(self._handler)
        self._handler.close()
        self._handler = None


__all__ = [
    "DEFAULT_BACKUP_COUNT", "DEFAULT_MAX_BYTES", "GatewaySupportLog",
    "LOG_SCHEMA", "SupportLogError",
]
