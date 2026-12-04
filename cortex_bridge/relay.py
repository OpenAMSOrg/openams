# SPDX-License-Identifier: MIT
"""The Cortex Bridge relay: one Klipper serial port per AMS unit.

The bridge carries one Klipper serial session per AMS unit over its single USB
serial port. This service owns that port and publishes each unit as a PTY,
linked as /dev/oams/<uid>, so Klipper sees an ordinary `[mcu]` serial device
per AMS. The bridge itself never appears in printer.cfg.

It also:
- asks a bridge running production firmware which firmware version it runs,
  once per USB connection (``cortex_bridge.bridge_info``);
- writes a small status file (state, bridge serial, firmware version, units)
  that the `cortex_bridge` command and the Moonraker component read;
- accepts firmware-update requests on a local socket and runs them itself,
  because it is the only process allowed to hold the bridge's port. It
  refuses up front a package that is not newer than the running version, and
  every result carries plain-language text (``cortex_bridge.update_messages``);
- shares one lock per bridge with `cortex-bridge.py update`
  (``cortex_bridge.unit_lock``): it holds it while it installs, and keeps off
  the bridge's port while the command holds it;
- installs the bundled firmware when the bridge's update receiver appears
  without being asked for (bridge 60 offers it by itself when it cannot run
  or no host answers it), after 3 s and only with the lock free, remembering
  what the boot refused (``cortex_bridge.rescue``);
- says something on every new connection (one support request), so bridge 60
  never takes a quiet relay for a dead host;
- ends a session the bridge has left while its port stays open and connects
  again. What catches it is the DTR check (another program lowered DTR on
  the port) and the repeated roster (it lowered and raised DTR, so the
  bridge started a new session by itself). A third rule acts only when
  something asks the bridge (support snapshots and busy questions come on
  demand): none of three such requests over 10 s answered, nothing else
  received, and no print running;
- logs to a bounded JSONL support log that never contains serial data.

Run it from the OpenAMS checkout:  python3 -m cortex_bridge.relay --help
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import sys
import termios
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cortex_bridge.cortexd import (  # noqa: E402
    Message,
    CleartextMuxTransport,
    CortexCore,
    CortexDaemon,
    MessageType,
    ProtocolError,
    ROSTER_PAYLOAD_SIZE,
    VERSION as RUNTIME_MUX_VERSION,
)
from cortex_bridge import ams_update  # noqa: E402
from cortex_bridge import updater as bridge_updater  # noqa: E402
from cortex_bridge import bridge_info, bridge_snapshot  # noqa: E402
from cortex_bridge import code_version  # noqa: E402
from cortex_bridge import kit as kit_protocol  # noqa: E402
from cortex_bridge import ams_reset  # noqa: E402
from cortex_bridge import firmware as bridge_firmware  # noqa: E402
from cortex_bridge import rescue  # noqa: E402
from cortex_bridge import unit_lock  # noqa: E402
from cortex_bridge import update_messages  # noqa: E402
from cortex_bridge.support_log import (  # noqa: E402
    GatewaySupportLog, SupportLogError)

DAEMON_VERSION = 2
BRIDGE_VID = 0x1A86
BRIDGE_PID = 0xFE11
BRIDGE_SERIAL_PATTERN = "CB*"
UPDATE_RECEIVER_PID = 0xFE10
RECEIVER_IDENTITY = ("SiForge", "Cortex Updater")
# An update receiver of this relay's bridge that it did not ask for is left
# alone this long (an interactive update may be about to claim it), and one
# that appears within OWN_UPDATE_GRACE_S of the relay's own install is that
# install's (the customer is told to run it again).
RESCUE_GRACE_S = 3.0
OWN_UPDATE_GRACE_S = 60.0
LOCK_CHECK_INTERVAL = 0.5
LOCK_WAIT_S = 5.0
# A roster the bridge repeats unchanged, at least one unit online, this long
# after the relay first spoke on the connection: the bridge started a new USB
# session by itself (see Relay.accept_roster).
RESTART_MARGIN_S = 3.0
# A bridge that answers none of SILENT_REQUESTS support or busy requests in a
# row, spread over SILENT_SPAN_S, and sends nothing else meanwhile has left
# the session, unless a print is printing or paused (asked of Moonraker off
# the session loop, at most once every PRINT_RECHECK_S, each answer within
# PRINT_QUERY_TIMEOUT_S). A healthy bridge freezes for up to about 0.36 s
# (twice in a row at worst) while its boot answers an identity request.
SILENT_REQUESTS = 3
SILENT_SPAN_S = 10.0
MOONRAKER_URL = "http://127.0.0.1:7125"
PRINT_QUERY_TIMEOUT_S = 1.0
PRINT_RECHECK_S = 1.0

DEFAULT_PTY_DIR = "/dev/oams"
DEFAULT_RUN_DIR = "/run/cortex-bridge"
STATUS_FILE = "status.json"
CONTROL_SOCKET = "control.sock"
AMS_UPDATE_METHOD = "ams_update"
AMS_LISTEN_METHOD = "ams_listen"
# The control methods this relay answers, listed in its status file. A command
# from a newer checkout tells by it that the relay still runs older code (it
# was not restarted after an OpenAMS update) before asking it for something
# it lacks; a relay from before this list writes none.
CONTROL_METHODS = ("status", "update", bridge_snapshot.SNAPSHOT_METHOD,
                   AMS_UPDATE_METHOD, AMS_LISTEN_METHOD,
                   bridge_info.BUSY_METHOD)
AMS_IMAGE_MAX = 512 * 1024
AMS_UNITS_WAIT_S = 5.0

ROSTER_TIMEOUT = 30.0
READY_WAIT = 60.0
SUMMARY_INTERVAL = 60.0
# How long the relay waits for the bridge to answer a kit request.
KIT_ANSWER_WAIT = 2.0
# How long the relay waits for the bridge to take or refuse an AMS numbering
# reset, and then for it to say every AMS was forgotten.
AMS_RESET_ANSWER_WAIT = 3.0
AMS_RESET_DONE_WAIT = 60.0
STATUS_INTERVAL = 1.0
RETRY_INTERVAL = 1.0
MAX_PACKAGE_SIZE = 1024 * 1024

# What the manufacturer string says about the bridge's firmware image.
IMAGE_BY_MANUFACTURER = {"SiForge": "production", "OpenAMS": "lab"}



class SafeSupportLog:
    """The relay's support log, which can never stop the relay. A line the
    log refuses (outside its schema) or cannot write (disk) is dropped, and
    the first refusal of each event is printed to stderr, so it still shows
    in the journal. The core's reports go through it too. On 2026-12-03 an
    event missing from the schema made every Klipper restart end the relay;
    the schema scan in test_cortex_bridge_pty_output catches the static
    cases before a release, this catches the rest."""

    def __init__(self, log):
        self._log = log
        self._refused = set()

    def record(self, event_name: str, **fields) -> None:
        try:
            self._log.record(event_name, **fields)
        except (SupportLogError, OSError) as exc:
            if event_name not in self._refused:
                self._refused.add(event_name)
                print("cortex-bridge relay: support-log line %r dropped: %s"
                      % (event_name, exc), file=sys.stderr, flush=True)

    def close(self) -> None:
        self._log.close()

    def __getattr__(self, name):
        return getattr(self._log, name)

class RelayError(RuntimeError):
    """A recoverable condition: log it, wait and try again."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class SessionLost(RelayError):
    """The bridge left the session while its port is still open: the relay
    ends the session and connects again."""


class RelayStop(BaseException):
    """The service manager asked the relay to stop.

    Raised by the SIGTERM handler wherever the relay happens to be. A
    BaseException, so that no ``except Exception`` on the way (the runtime
    transport turns every Exception into a ProtocolError, which the relay
    takes for a broken session and retries) can swallow the stop; cleanup
    lives in ``finally`` blocks, which still run."""


def _request_stop(_signum, _frame) -> None:
    raise RelayStop()


def systemd_notify(message: str) -> bool:
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
            notifier.connect(address)
            notifier.sendall(message.encode("utf-8"))
    except OSError:
        return False
    return True


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Finding the bridge
# ---------------------------------------------------------------------------

def describe_ports(list_ports, vid: int = BRIDGE_VID) -> list:
    """Every USB serial port with the bridge's vendor ID, as plain dicts."""
    found = []
    for item in list_ports.comports():
        if item.vid != vid:
            continue
        found.append({
            "device": item.device,
            "pid": item.pid,
            "serial": item.serial_number or "",
            "manufacturer": item.manufacturer or "",
            "product": item.product or "",
        })
    return found


def find_bridge(list_ports, *, vid: int = BRIDGE_VID, pid: int = BRIDGE_PID,
                serial_pattern: str | None = BRIDGE_SERIAL_PATTERN) -> dict:
    """Return the one running bridge, or raise RelayError saying why not."""
    ports = describe_ports(list_ports, vid)
    running = [
        port for port in ports
        if port["pid"] == pid and (
            serial_pattern is None or
            fnmatch.fnmatchcase(port["serial"], serial_pattern))
    ]
    if len(running) == 1:
        return running[0]
    if len(running) > 1:
        raise RelayError(
            "several-bridges",
            "%d Cortex Bridges are connected; give each relay one with "
            "--serial" % len(running))
    # A relay given its own serial pattern speaks only of its own bridge: an
    # update receiver counts when its ten digits can match the pattern, and
    # a fault device, whose serial is its fault code, cannot be told apart.
    pinned = serial_pattern not in (None, "", BRIDGE_SERIAL_PATTERN)
    fault = None
    for port in ports:
        if port["pid"] != UPDATE_RECEIVER_PID:
            continue
        if port["product"].endswith("Updater"):
            if not pinned or rescue.receiver_matches(serial_pattern,
                                                     port["serial"]):
                raise RelayError(
                    "bridge-in-update-mode",
                    "the bridge is waiting for firmware; run "
                    "`cortex-bridge.py update` to finish the update")
        elif port["product"].endswith("Fault") and fault is None:
            fault = port
    if fault is not None and not pinned:
        raise RelayError(
            "bridge-fault",
            "the bridge reports a fault (%s); see the troubleshooting "
            "guide" % (fault["serial"] or "no code"))
    if fault is not None:
        raise RelayError(
            "no-bridge",
            "no Cortex Bridge matching %s is connected; a bridge reporting "
            "fault %s is attached, which may be this one"
            % (serial_pattern, fault["serial"] or "(no code)"))
    raise RelayError("no-bridge", "no Cortex Bridge is connected over USB")


def _without_blocking(serial_class, error_class=OSError):
    """``serial_class`` (pyserial's POSIX Serial, 3.4 or 3.5) whose write()
    and close() never wait for a bridge that takes no data. A bridge stops
    taking data while DTR is low.

    write(): one attempt while write_timeout is 0, as the session sets it,
    returning 0 when the port takes nothing now. pyserial itself repeats
    such a write for as long as the tty answers "try again later" (EAGAIN),
    without waiting and without end: once the USB driver's write buffers
    were full, the relay would spin inside that one call. (Defensive: the
    live capture of 2026-12-03 showed the relay idle in select, not
    spinning.) What was not written stays in the transport, whose output
    limit ends the session if the bridge never takes it.

    close(): unsent output is discarded first (TCOFLUSH, which makes
    cdc-acm cancel its pending writes). The kernel's close of a tty waits
    until the driver has sent what is queued, up to 30 s on cdc-acm, and a
    bridge that refuses data never takes it: the live capture showed the
    relay's stop blocked right there, in os.close of the bridge's port.

    Any other ``serial_class`` (a test double) is returned as it is."""
    if not hasattr(serial_class, "_reconfigure_port"):
        return serial_class

    class WithoutBlocking(serial_class):
        def write(self, data):
            if getattr(self, "_write_timeout", None) != 0:
                return super().write(data)
            if not self.is_open or self.fd is None:
                raise error_class("the port is not open")
            try:
                return os.write(self.fd, bytes(data))
            except (BlockingIOError, InterruptedError):
                return 0
            except OSError as error:
                raise error_class("write failed: %s" % error) from error

        def close(self):
            if self.is_open and self.fd is not None:
                try:
                    self.reset_output_buffer()
                except Exception:  # noqa: BLE001 - close it regardless
                    pass
            super().close()

    return WithoutBlocking


def open_bridge_port(serial_module, device: str):
    """The bridge's port, raw from the moment it is open
    (``updater.raw_first``): a cooked tty would echo the roster the bridge
    sends as DTR rises back to it and turn its 0x04 into a line end. What
    came in before raw mode is discarded; the bridge announces its roster
    again every second until the host speaks. Its writes and its close
    never wait for the bridge (``_without_blocking``)."""
    error_class = getattr(serial_module, "SerialException", OSError)
    return _without_blocking(bridge_updater.raw_first(
        serial_module.Serial, error_class, flush=True), error_class)(
        device, 115200, timeout=0.25, write_timeout=5, exclusive=True)


def port_dtr(port):
    """DTR on the bridge's port as the kernel keeps it: True, False, or None
    when the port cannot say (a pty, a socket or another test double, a
    port that is gone).

    DTR belongs to the tty, not to one open handle: another program that
    opens the port and lowers DTR lowers it under the relay too. So it is
    read back from the tty (TIOCMGET), never from pyserial's own record of
    what it last set."""
    try:
        raw = fcntl.ioctl(port.fileno(), termios.TIOCMGET,
                          struct.pack("i", 0))
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    return bool(struct.unpack("i", raw)[0] & termios.TIOCM_DTR)


ROSTER_RESYNC_S = 5.0


# F-02: from this bridge firmware a mux protocol fault keeps the virtual MCU
# sessions and a repeated Klipper block is answered without being run, so the
# relay may keep a node's queued frames across the roster flap that follows.
FLAP_HOLD_MIN_FIRMWARE = 76
# Fallback images carry older code (77 is 75's, which is 73's: no kept
# sessions, no strict sequencing) and are never held. Every fallback so far
# has had the odd number after its release (61, 71, 73, 75, 77), so an odd
# version is taken for one: a fallback not listed here yet must not be held
# by mistake, since a held frame would then reach a session the bridge has
# reset. An odd release that does keep sessions only loses the hold.
FLAP_HOLD_FALLBACK_FIRMWARE = frozenset((77,))


def flap_hold_supported(firmware) -> bool:
    """True when the bridge reported firmware that keeps sessions across a
    roster flap (FLAP_HOLD_MIN_FIRMWARE or later, not a fallback image)."""
    firmware = firmware or {}
    version = firmware.get("version")
    return firmware.get("state") == "known" and isinstance(version, int) \
        and version >= FLAP_HOLD_MIN_FIRMWARE and version % 2 == 0 \
        and version not in FLAP_HOLD_FALLBACK_FIRMWARE


def wait_for_roster(port, *, clock=time.monotonic,
                    timeout: float = ROSTER_TIMEOUT) -> bytes:
    """Read the four-byte header of the bridge's first roster message.

    Nothing is written: the bridge announces its roster as soon as the port
    is claimed, and again every second until the host speaks. Bytes that are
    not a roster header (a header mangled before the port was raw) are
    noise: they are dropped one at a time until a roster header comes, for
    up to ROSTER_RESYNC_S after the first of them. A well-formed roster
    header of a newer protocol version is a newer firmware.
    """
    deadline = clock() + timeout
    noise_until = None
    window = bytearray()
    while True:
        while len(window) < 4:
            now = clock()
            if noise_until is not None and now >= noise_until:
                raise RelayError(
                    "unsupported-firmware",
                    "the bridge did not start with a unit roster; its "
                    "firmware may be newer than this OpenAMS (update "
                    "OpenAMS)")
            if now >= deadline:
                raise RelayError("no-roster",
                                 "the bridge did not announce its AMS units")
            chunk = port.read(4 - len(window))
            if chunk:
                window.extend(chunk)
            elif getattr(port, "timeout", None) is None:
                raise RelayError("disconnected", "the bridge disconnected")
        version, kind = window[0], window[1]
        length = int.from_bytes(window[2:4], "big")
        if kind == MessageType.ROSTER and length <= ROSTER_PAYLOAD_SIZE:
            if version == RUNTIME_MUX_VERSION:
                return bytes(window)
            if version > RUNTIME_MUX_VERSION:
                raise RelayError(
                    "unsupported-firmware",
                    "the bridge speaks runtime protocol %d, newer than this "
                    "OpenAMS (%d): update OpenAMS"
                    % (version, RUNTIME_MUX_VERSION))
        if noise_until is None:
            noise_until = clock() + ROSTER_RESYNC_S
        del window[0]


# ---------------------------------------------------------------------------
# Status file and control socket
# ---------------------------------------------------------------------------

class StatusFile:
    """The relay's state as one JSON file, replaced atomically."""

    def __init__(self, path: Path | None):
        self.path = path
        self.state = {
            "schema": 1,
            "daemon_version": DAEMON_VERSION,
            "pid": os.getpid(),
            "started": _now_iso(),
            "state": "starting",
            "detail": "",
            "reason": "",
            "bridge": None,
            # bridge_info.firmware_status(): what the connected bridge said
            # about its firmware; None while no bridge is connected.
            "firmware": None,
            "units": [],
            "update": None,
            "methods": list(CONTROL_METHODS),
            # The code this relay runs (code_version.snapshot()): an OpenAMS
            # update that changes it needs a relay restart.
            "code": None,
            # An AMS firmware update or listen session is running.
            "ams_update": False,
            # The bundled firmware installed on an update receiver nobody
            # asked for (bridge 60 rescue): state, receiver, version, message.
            "rescue": None,
        }

    def set(self, **fields) -> None:
        self.state.update(fields)
        self.write()

    def write(self) -> None:
        if self.path is None:
            return
        self.state["updated"] = _now_iso()
        temporary = self.path.with_name(self.path.name + ".tmp")
        try:
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(self.state, handle, indent=1, sort_keys=True)
                handle.write("\n")
            os.chmod(temporary, 0o644)
            os.replace(temporary, self.path)
        except OSError as exc:
            print("cortex-bridge: cannot write status file: %s" % exc,
                  file=sys.stderr, flush=True)


class ControlServer:
    """A Unix socket taking one JSON request per connection.

    Requests: {"method": "status"}, {"method": "update", "file": PATH} and
    {"method": "support_snapshot"}. Replies are JSON lines; an update streams
    progress lines and ends with a line whose "event" is "result"; a support
    snapshot is one line whose "event" is "support_snapshot".
    """

    def __init__(self, path: Path | None):
        self.path = path
        self.sock = None
        if path is None:
            return
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(path))
            os.chmod(path, 0o660)
            sock.listen(4)
        except OSError as exc:
            # The AMS ports matter more than the control socket: keep
            # serving them, without status requests or updates.
            sock.close()
            print("cortex-bridge: no control socket at %s (%s); firmware "
                  "updates are unavailable" % (path, exc), file=sys.stderr,
                  flush=True)
            return
        sock.setblocking(False)
        self.sock = sock

    def poll(self):
        """Return (connection, request) for a waiting client, else None."""
        if self.sock is None:
            return None
        try:
            connection, _ = self.sock.accept()
        except (BlockingIOError, InterruptedError):
            return None
        connection.settimeout(2.0)
        try:
            data = b""
            while not data.endswith(b"\n") and len(data) < 4096:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                data += chunk
            request = json.loads(data.decode("utf-8") or "{}")
            if not isinstance(request, dict):
                raise ValueError("request is not an object")
        except (OSError, ValueError) as exc:
            send_line(connection, {"event": "result", "ok": False,
                                   "error": "bad-request",
                                   "message": str(exc)})
            connection.close()
            return None
        return connection, request

    def close(self) -> None:
        if self.sock is None:
            return
        self.sock.close()
        self.sock = None
        try:
            self.path.unlink()
        except (FileNotFoundError, AttributeError):
            pass


def _peer_closed(connection) -> bool:
    """True once the client of a control connection has gone away. Never
    waits: the connection keeps the 2 s timeout ControlServer gave it."""
    try:
        readable, _, _ = select.select([connection], [], [], 0)
        if not readable:
            return False
        return connection.recv(1, socket.MSG_PEEK) == b""
    except (BlockingIOError, InterruptedError, socket.timeout):
        return False
    except (OSError, ValueError):
        return True


def send_line(connection, payload: dict) -> None:
    try:
        connection.sendall((json.dumps(payload, sort_keys=True) + "\n")
                           .encode("utf-8"))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# The relay
# ---------------------------------------------------------------------------

class PrintCheck:
    """One question to Moonraker beside the session loop, so a slow or
    hanging answer never delays the loop's lock and DTR checks. ``answer``
    is "printing", "idle" or "unknown" once ``done`` is set.

    Moonraker is asked at the fixed address MOONRAKER_URL (127.0.0.1:7125,
    the CLI's default; the relay reads no configuration that names it). On
    an install where Moonraker listens elsewhere the answer is always
    "unknown", so the silent rule never ends a session there: the safe
    direction. DTR and the repeated roster still do."""

    def __init__(self, ask):
        self.answer = "unknown"
        self.done = threading.Event()
        threading.Thread(target=self._run, args=(ask,), daemon=True,
                         name="cortex-bridge-print-check").start()

    def _run(self, ask) -> None:
        try:
            self.answer = ask()
        except Exception:  # noqa: BLE001 - not known, then
            self.answer = "unknown"
        finally:
            self.done.set()


class UpdateRequested(Exception):
    """A checked package is ready to install: leave the session first."""

    def __init__(self, connection, request, prepared=None):
        super().__init__("update requested")
        self.connection = connection
        self.request = request
        self.prepared = prepared


class Relay:
    def __init__(self, args, *, serial_module=None, list_ports=None):
        self.args = args
        self.serial = serial_module
        self.list_ports = list_ports
        self.pty_dir = Path(args.pty_dir)
        run_dir = Path(args.run_dir) if args.run_dir else None
        if run_dir is not None:
            run_dir.mkdir(parents=True, exist_ok=True)
        self.status = StatusFile(run_dir / STATUS_FILE if run_dir else None)
        self.control = ControlServer(run_dir / CONTROL_SOCKET
                                     if run_dir else None)
        self.log = SafeSupportLog(
            GatewaySupportLog(Path(args.log_file).expanduser()))
        self.core = None
        self.started = time.monotonic()
        self.ready_sent = False
        self.last_reason = None
        self.bridge = None
        # The support snapshot being asked for, the control connections
        # waiting for it, and when a request last went to the bridge.
        self.snapshot_query = None
        self.snapshot_waiters = []
        self.snapshot_sent_at = None
        # When the last snapshot request and the last busy-probe request went
        # out, with how many bridge messages the session had received then;
        # the unanswered requests in a row while nothing at all came from
        # the bridge (``note_unanswered``), and the question to Moonraker
        # whether a print runs (PrintCheck) with when it was last asked.
        self.snapshot_request = None
        self.busy_request = None
        self.silence = None
        self.print_check = None
        self.print_asked_at = None
        # When the relay first spoke on this connection, and whether the
        # bridge has since started a new USB session by itself.
        self.spoke_at = None
        self.bridge_restarted = False
        self.ams = None              # the running AMS firmware update
        # A fresh "is the bridge busy?" question (bridge_info.BusyProbe), the
        # control connections waiting for it, and when an identity request
        # last went to the bridge (it answers RateLimited under 250 ms).
        self.busy_probe = None
        self.busy_waiters = []
        self.identity_sent_at = None
        self.attest_sent_at = None
        self.identity_query = None   # the session's own version query
        # An update request waiting for that answer: (connection, request,
        # prepared). A busy bridge would refuse update mode, and leaving the
        # session for it costs Klipper its AMS, so it is asked first.
        self.pending_update = None
        # The CyberBrick kit (cortex_bridge.kit, bridge 40 and later):
        # whether its service was asked for (it is then turned on at each
        # session), whether this session has it, the requests to send, the
        # control connections waiting for their answer, and the latest
        # report.
        self.kit_service = False
        self.kit_given = False
        self.kit_outbox = []
        self.kit_waiters = []
        self.kit_state = None
        # The AMS numbering reset (cortex_bridge.ams_reset, bridge 42 and
        # later): whether its request is still to be sent, and the control
        # connections waiting, each [connection, phase, deadline] with phase
        # "answer" (taken or refused) or "done" (every AMS forgotten).
        self.reset_pending = False
        self.reset_waiters = []
        # One lock per bridge, shared with `cortex-bridge.py update`
        # (cortex_bridge.unit_lock), by canonical unit ID; the unit this
        # relay last served; the bridge 60 rescue: when each receiver was
        # first seen, the refusals already logged, until when a receiver is
        # this relay's own install's, what installs and which package.
        self.locks = {}
        # (unit ID, serial) while the relay keeps off a bridge an update
        # holds: logged once when it starts and once when it ends.
        self.yielding = None
        self.state_directory = rescue.state_dir()
        self.served_key = rescue.load_served(self.state_directory,
                                             args.serial or "")
        # When this process last served (or noted) that unit, monotonic.
        self.served_noted = time.monotonic() if self.served_key else None
        self.rescue_memory = rescue.default_memory()
        self.rescue_seen = {}
        self.rescue_skipped = set()
        self.own_update_until = 0.0
        self.install_firmware = None
        self.rescue_package = bridge_firmware.latest_bundled
        # The bridge's port while a session holds it (``release_port``).
        self.open_port = None

    # -- the unit lock ------------------------------------------------------

    def lock_for(self, key):
        lock = self.locks.get(key)
        if lock is None:
            lock = self.locks[key] = unit_lock.UnitLock(key)
        return lock

    def held_elsewhere(self, bridge) -> bool:
        """Whether another process (`cortex-bridge.py update`) holds the
        lock of ``bridge`` (a find_bridge dict)."""
        serial = (bridge or {}).get("serial")
        key = unit_lock.unit_key(serial)
        held = self.lock_for(key).held_elsewhere()
        self.track_yield(key, serial, held)
        return held

    def track_yield(self, key, serial, held: bool) -> None:
        """Log when the relay starts keeping off a bridge an update holds
        (with the holder's process ID when /proc/locks tells it) and when
        that ends: once each, not at every look."""
        unit = _log_unit(serial or key)
        if held and self.yielding is None:
            pid = unit_lock.holder_pid(self.lock_for(key).path)
            self.yielding = (key, unit)
            self.log.record("update_yield", result="started", reason="held",
                            unit=unit, holder_pid=int(pid or 0))
            print("cortex-bridge: an update%s holds bridge %s; the relay "
                  "keeps off it until it has finished"
                  % (" (process %d)" % pid if pid else "", unit),
                  file=sys.stderr, flush=True)
        elif not held and self.yielding is not None and \
                self.yielding[0] == key:
            unit = self.yielding[1]
            self.yielding = None
            self.log.record("update_yield", result="ended", reason="released",
                            unit=unit, holder_pid=0)
            print("cortex-bridge: the update let go of bridge %s" % unit,
                  file=sys.stderr, flush=True)

    def check_yield(self) -> None:
        """Between sessions: the end of a yield whose bridge is not on USB
        (or not looked at otherwise) is noticed too."""
        if self.yielding is not None:
            key, unit = self.yielding
            self.track_yield(key, unit,
                             self.lock_for(key).held_elsewhere())

    def note_served(self, key) -> None:
        """This relay serves unit ``key`` now: kept on disk with the time,
        so a relay restarted while its bridge cannot reach USB still knows
        whose receiver it may install on, and a bridge replaced long ago
        stops counting (rescue.SERVED_EXPIRY_S)."""
        if key is None:
            return
        self.served_key = key
        self.served_noted = time.monotonic()
        rescue.save_served(self.state_directory, self.args.serial or "", key)

    def current_served(self):
        """The unit this relay acts for: the file's entry (so an expired
        one, or one `cortex-bridge.py forget-refusals --served` removed,
        stops counting while the relay runs), else what this process served
        within rescue.SERVED_EXPIRY_S."""
        if rescue.served_exists(self.state_directory):
            self.served_key = rescue.load_served(self.state_directory,
                                                 self.args.serial or "")
        elif self.served_noted is None or time.monotonic() - \
                self.served_noted >= rescue.SERVED_EXPIRY_S:
            self.served_key = None
        return self.served_key

    @staticmethod
    def standing_off() -> RelayError:
        return RelayError(
            "update-holds-bridge",
            "a firmware update (cortex-bridge.py update) holds the bridge; "
            "the relay keeps off its port until it has finished")

    # -- lifecycle --------------------------------------------------------

    def notify_ready(self, status: str) -> None:
        if not self.ready_sent:
            systemd_notify("READY=1\nSTATUS=%s" % status)
            self.ready_sent = True
        else:
            systemd_notify("STATUS=%s" % status)

    def waiting(self, error: RelayError) -> None:
        """Record a wait reason once per change, not once per retry."""
        if error.reason != self.last_reason:
            self.log.record("bridge_waiting", reason=error.reason)
            print("cortex-bridge: %s" % error, file=sys.stderr, flush=True)
            self.last_reason = error.reason
        self.status.set(state="waiting", reason=error.reason,
                        detail=str(error), bridge=None, firmware=None)
        # A printer without a reachable bridge must not hold Klipper back.
        if error.reason != "no-roster" or \
                time.monotonic() - self.started >= READY_WAIT:
            self.notify_ready("waiting: %s" % error)

    def units(self) -> list:
        if self.core is None:
            return []
        return [
            {"uid": uid.hex(), "online": endpoint.online,
             "path": str(endpoint.path)}
            for uid, endpoint in sorted(self.core.nodes.items())
        ]

    def run(self) -> None:
        self.log.record(
            "service_start", daemon_version=DAEMON_VERSION,
            runtime_protocol=RUNTIME_MUX_VERSION,
            port_selection="auto" if self.args.port == "auto" else
            "configured", pty_directory=str(self.pty_dir.resolve()))
        self.core = CortexCore(self.pty_dir.resolve(),
                               report_event=self.log.record)
        self.status.set(code=code_version.snapshot())
        try:
            while True:
                try:
                    self.session()
                    continue
                except UpdateRequested as request:
                    self.update(request.connection, request.prepared)
                    continue
                except RelayError as exc:
                    self.waiting(exc)
                except (ProtocolError, OSError) as exc:
                    reason = "runtime-protocol" if \
                        isinstance(exc, ProtocolError) else "disconnected"
                    self.log.record("session_retry", phase="runtime",
                                    reason=reason)
                    self.waiting(RelayError(reason, str(exc)))
                except Exception as exc:
                    if exc.__class__.__name__ != "SerialException":
                        raise
                    self.log.record("session_retry", phase="connect",
                                    reason="serial-error")
                    self.waiting(RelayError("serial-error", str(exc)))
                # Outside the handlers: a control request that arrives while
                # waiting must reach the update path, not escape the loop.
                try:
                    self.check_yield()
                    self.check_rescue()
                except (OSError, ValueError) as exc:
                    print("cortex-bridge: rescue check failed: %s" % exc,
                          file=sys.stderr, flush=True)
                try:
                    self.idle(RETRY_INTERVAL)
                except UpdateRequested as request:
                    self.update(request.connection, request.prepared)
        finally:
            self.release_port()
            self.status.set(state="stopped", detail="relay stopped",
                            units=[])
            self.core.close()
            self.control.close()
            self.log.record("service_stop")
            self.log.close()

    def release_port(self) -> None:
        """Close the bridge's port if a session left it open: a stop that
        landed during the session's own teardown, before its close. The
        close discards unsent output first (``_without_blocking``), so it
        never waits for the bridge either."""
        port, self.open_port = self.open_port, None
        if port is not None:
            try:
                port.close()
            except Exception:  # noqa: BLE001 - stopping regardless
                pass

    def idle(self, seconds: float) -> None:
        """Sleep, answering control requests meanwhile."""
        deadline = time.monotonic() + seconds
        while True:
            self.serve_control(running=False)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.1, remaining))

    def serve_control(self, *, running: bool) -> None:
        polled = self.control.poll()
        if polled is None:
            return
        connection, request = polled
        method = request.get("method")
        if method == "status":
            send_line(connection, dict(self.status.state, event="status",
                                       units=self.units()))
            connection.close()
        elif method == "update":
            # Check the request while the session still serves the AMS: a
            # request that needs nothing from the bridge must not cost
            # Klipper its connection to the units.
            prepared = self.prepare_update(connection, request)
            if prepared is None:
                return
            if self.pending_update is not None:
                send_line(connection, {
                    "event": "result", "ok": False, "error": "busy",
                    "message": "another update request is being checked"})
                connection.close()
                return
            if running and self.core is not None and \
                    (self.bridge or {}).get("image") == "production":
                self.pending_update = (connection, request, prepared)
                self.start_busy_probe()
                return
            raise UpdateRequested(connection, request, prepared)
        elif method == bridge_snapshot.SNAPSHOT_METHOD:
            self.request_snapshot(connection, running=running)
        elif method == AMS_UPDATE_METHOD:
            self.start_ams_update(connection, request, running=running)
        elif method == bridge_info.BUSY_METHOD:
            self.request_busy(connection, running=running)
        elif method == AMS_LISTEN_METHOD:
            self.start_ams_listen(connection, request, running=running)
        elif method == kit_protocol.METHOD:
            self.request_kit(connection, request, running=running)
        elif method == ams_reset.METHOD:
            self.request_ams_reset(connection, running=running)
        else:
            send_line(connection, {"event": "result", "ok": False,
                                   "error": "unknown-method",
                                   "message": "unknown method %r" % method})
            connection.close()

    # -- the CyberBrick kit (bridge 40 and later) -----------------------------

    def kit_supported(self) -> bool:
        firmware = self.status.state.get("firmware") or {}
        version = firmware.get("version") \
            if firmware.get("state") == "known" else None
        return (self.bridge or {}).get("image") == "production" and \
            isinstance(version, int) and version >= kit_protocol.MIN_FIRMWARE

    def request_kit(self, connection, request, *, running: bool) -> None:
        """Answer {"method": "kit"} with the latest report, {"method":
        "kit", "service": true|false} once the bridge turned the kit service
        on or off, and {"method": "kit", "shot": p} with the shot's status.
        A bridge before 40 is never sent a kit request."""
        def refuse(error, message):
            self._answer(connection, {"event": "kit", "ok": False,
                                      "error": error, "message": message})
        if not running or self.core is None:
            return refuse("not-connected", "no bridge session is running")
        if not self.kit_supported():
            firmware = self.status.state.get("firmware") or {}
            return refuse("unsupported-firmware",
                          "bridge firmware %s has no CyberBrick support; "
                          "version %d or later has"
                          % (firmware.get("version", "unknown"),
                             kit_protocol.MIN_FIRMWARE))
        try:
            if "service" in request:
                on = bool(request["service"])
                self.kit_service = on
                self.kit_given = True
                message, event = kit_protocol.service(on), "service"
            elif "shot" in request:
                message, event = kit_protocol.shot(
                    int(request.get("shot", 1))), "shot"
            else:
                state = self.kit_state
                if state is None:
                    return refuse("no-report", "the bridge has not reported "
                                  "the kit yet (its service is not on)")
                return self._answer(connection,
                                    dict(state, event="kit", ok=True))
        except (TypeError, ValueError) as exc:
            return refuse("bad-request", str(exc))
        self.kit_outbox.append(message)
        self.kit_waiters.append((connection, event,
                                 time.monotonic() + KIT_ANSWER_WAIT))

    def drive_kit(self, daemon, now: float) -> None:
        if not self.kit_supported():
            return
        if not self.kit_given and self.kit_service:
            # A new session: the kit's service again, as it was asked for.
            self.kit_outbox.insert(0, kit_protocol.service())
            self.kit_given = True
        while self.kit_outbox:
            daemon.send_request(self.kit_outbox.pop(0))
        late = [w for w in self.kit_waiters if w[2] <= now]
        if late:
            self.kit_waiters = [w for w in self.kit_waiters if w[2] > now]
            for connection, _event, _deadline in late:
                self._answer(connection, {
                    "event": "kit", "ok": False, "error": "no-answer",
                    "message": "the bridge did not answer the kit request"})

    def accept_kit(self, payload: bytes) -> None:
        """A KitReport: the status file's "kit" entry (presence, shots, the
        time of the last shot), the answer to whoever waits for it, and one
        log line when the kit comes or goes."""
        state = kit_protocol.decode(payload)
        previous = self.kit_state or {}
        if state["shots"] != previous.get("shots", state["shots"]) or \
                (state["shots"] and "last_shot" not in previous):
            state["last_shot"] = _now_iso()
        elif "last_shot" in previous:
            state["last_shot"] = previous["last_shot"]
        self.kit_state = {k: v for k, v in state.items() if k != "event"}
        self.status.set(kit=self.kit_state)
        if state["present"] != previous.get("present", False):
            self.log.record("kit_presence", present=state["present"])
        event = state["event"]
        for i, (connection, wanted, _deadline) in enumerate(self.kit_waiters):
            if wanted == event:
                del self.kit_waiters[i]
                reply = dict(self.kit_state, event="kit")
                reply["ok"] = event != "shot" or state.get("shot") == "queued"
                if event == "shot":
                    reply["shot"] = state.get("shot")
                self._answer(connection, reply)
                break

    def end_kit(self) -> None:
        self.kit_given = False
        self.kit_outbox = []
        self.kit_state = None
        self.status.set(kit=None)
        waiters, self.kit_waiters = self.kit_waiters, []
        for connection, _event, _deadline in waiters:
            self._answer(connection, {
                "event": "kit", "ok": False, "error": "not-connected",
                "message": "the bridge session ended before it answered"})

    # -- the AMS numbering reset (bridge 42 and later) -----------------------

    def ams_reset_supported(self) -> bool:
        firmware = self.status.state.get("firmware") or {}
        version = firmware.get("version") \
            if firmware.get("state") == "known" else None
        return (self.bridge or {}).get("image") == "production" and \
            isinstance(version, int) and version >= ams_reset.MIN_FIRMWARE

    def request_ams_reset(self, connection, *, running: bool) -> None:
        """Answer {"method": "ams_reset_ids"}: one line when the bridge
        takes the reset ("started") or refuses it, and, once it has forgotten
        every AMS, a last line ("power-cycle"). A bridge before 42 is never
        sent the request."""
        def refuse(error, message):
            self._answer(connection, {"event": ams_reset.EVENT, "ok": False,
                                      "status": "refused", "error": error,
                                      "message": message})
        if not running or self.core is None:
            return refuse("not-connected", "no bridge session is running")
        if not self.ams_reset_supported():
            firmware = self.status.state.get("firmware") or {}
            return refuse("unsupported-firmware",
                          "bridge firmware %s cannot reset the AMS "
                          "numbering; version %d or later can (run "
                          "`cortex-bridge.py update`)"
                          % (firmware.get("version", "unknown"),
                             ams_reset.MIN_FIRMWARE))
        if self.ams is not None:
            return refuse("busy", "an AMS is being updated")
        if self.reset_pending or self.reset_waiters:
            return refuse("busy", "an AMS numbering reset is already running")
        self.reset_pending = True
        self.reset_waiters.append(
            [connection, "answer", time.monotonic() + AMS_RESET_ANSWER_WAIT])

    def drive_ams_reset(self, daemon, now: float) -> None:
        if self.reset_pending:
            self.reset_pending = False
            if self.ams_reset_supported():
                daemon.send_request(ams_reset.request())
                self.log.record("ams_reset", result="asked")
        late = [w for w in self.reset_waiters if w[2] <= now]
        if not late:
            return
        self.reset_waiters = [w for w in self.reset_waiters if w[2] > now]
        for connection, phase, _deadline in late:
            if phase == "answer":
                self._answer(connection, {
                    "event": ams_reset.EVENT, "ok": False,
                    "status": "refused", "error": "no-answer",
                    "message": "the bridge did not answer the reset request"})
            else:
                self._answer(connection, {
                    "event": ams_reset.EVENT, "ok": False,
                    "status": "no-confirmation", "error": "no-confirmation",
                    "message": "the bridge started the reset but did not say "
                    "it finished; run `cortex-bridge.py status`"})

    def accept_ams_reset(self, payload: bytes) -> None:
        """An AmsResetReport: the status file's "ams_reset" entry, a log
        line, and the line for whoever waits for it."""
        report = ams_reset.decode(payload)
        state = report["status"]
        self.status.set(ams_reset={"state": state, "at": _now_iso()})
        self.log.record("ams_reset", result=state)
        line = {"event": ams_reset.EVENT, "ok": report["ok"],
                "status": state, "message": report["message"]}
        if not report["ok"]:
            line["error"] = state
        waiting, self.reset_waiters = self.reset_waiters, []
        for waiter in waiting:
            connection, phase, _deadline = waiter
            if state == "started":
                if phase == "answer":
                    send_line(connection, line)
                    waiter[1] = "done"
                    waiter[2] = time.monotonic() + AMS_RESET_DONE_WAIT
                self.reset_waiters.append(waiter)
            else:
                self._answer(connection, line)

    def end_ams_reset(self) -> None:
        self.reset_pending = False
        waiters, self.reset_waiters = self.reset_waiters, []
        for connection, _phase, _deadline in waiters:
            self._answer(connection, {
                "event": ams_reset.EVENT, "ok": False, "status": "refused",
                "error": "not-connected",
                "message": "the bridge session ended before it answered"})

    # -- the support snapshot ----------------------------------------------

    def request_snapshot(self, connection, *, running: bool) -> None:
        """Answer {"method": "support_snapshot"}: ask the bridge, or say why
        not. Only a bridge the gate allows is ever sent the request; any
        other would drop its AMS units on it."""
        if not running or self.core is None:
            self._answer(connection, bridge_snapshot.failure(
                "not-connected", "no bridge session is running"))
            return
        allowed, error, message = bridge_snapshot.gate(
            self.bridge, self.status.state.get("firmware"))
        if not allowed:
            extra = {"minimum_firmware": bridge_snapshot.MINIMUM_FIRMWARE} \
                if error == "unsupported-firmware" else {}
            self._answer(connection, bridge_snapshot.failure(
                error, message, **extra))
            return
        self.snapshot_waiters.append(connection)
        if self.snapshot_query is None:
            not_before = 0.0 if self.snapshot_sent_at is None else \
                self.snapshot_sent_at + bridge_snapshot.MIN_INTERVAL_S
            self.snapshot_query = bridge_snapshot.SnapshotQuery(
                time.monotonic(), not_before=not_before)

    def drive_snapshot(self, daemon, now: float) -> None:
        query = self.snapshot_query
        if query is None:
            return
        request = query.due(now)
        if request is not None:
            daemon.send_request(request)
            self.snapshot_sent_at = now
            self.snapshot_request = (now, self.core.bridge_to_host_messages)
        if query.finished:
            reply = query.reply
            self.finish_snapshot(reply)
            if reply.get("error") == "timeout" and \
                    self.snapshot_request is not None:
                self.note_unanswered(*self.snapshot_request)

    def accept_snapshot(self, payload: bytes) -> None:
        if self.snapshot_query is not None:
            self.snapshot_query.accept(payload, time.monotonic())

    def finish_snapshot(self, reply: dict) -> None:
        self.log.record("bridge_snapshot", result="ok" if reply.get("ok")
                        else reply.get("error") or "failed")
        waiters, self.snapshot_waiters = self.snapshot_waiters, []
        self.snapshot_query = None
        for connection in waiters:
            self._answer(connection, reply)

    # -- is the bridge busy now? -------------------------------------------

    def request_busy(self, connection, *, running: bool) -> None:
        """Answer {"method": "bridge_busy"}: whether an AMS operation is
        active on the bridge now, which would make it refuse update mode.
        Asked before an update, so a busy bridge never costs Klipper its
        AMS. Only production firmware knows the identity request; any other
        would treat it as a stream error."""
        def refuse(error, message):
            self._answer(connection, {"event": "bridge_busy", "ok": False,
                                      "error": error, "message": message})
        if not running or self.core is None:
            return refuse("not-connected", "no bridge session is running")
        if (self.bridge or {}).get("image") != "production":
            return refuse("not-production", "only a bridge running "
                          "production firmware can be asked")
        self.busy_waiters.append(connection)
        self.start_busy_probe()

    def start_busy_probe(self) -> None:
        """Identity for bridges 36 and 37 (or an unknown version), an
        attestation from bridge 38 (bridge_info.BusyProbe)."""
        if self.busy_probe is not None:
            return
        firmware = self.status.state.get("firmware") or {}
        version = firmware.get("version") \
            if firmware.get("state") == "known" else None
        attest = isinstance(version, int) and \
            version >= bridge_info.ATTEST_MIN_VERSION
        last = self.attest_sent_at if attest else self.identity_sent_at
        gap = bridge_info.ATTEST_GAP_S if attest else \
            bridge_info.IDENTITY_MIN_GAP_S
        self.busy_probe = bridge_info.BusyProbe(
            time.monotonic(), version=version,
            not_before=0.0 if last is None else last + gap)

    def drive_busy(self, daemon, now: float) -> None:
        probe = self.busy_probe
        if probe is None:
            return
        query = self.identity_query
        # The bridge takes one request at a time and drops another.
        outstanding = probe.token
        request = None if query is not None and query.token is not None \
            else probe.due(now)
        if outstanding is not None and probe.token != outstanding and \
                self.busy_request is not None:
            # Only a timeout clears the token in due(); an answer clears it
            # in accept, before this.
            self.note_unanswered(*self.busy_request)
        if request is not None:
            daemon.send_request(request)
            self.busy_request = (now, self.core.bridge_to_host_messages)
            if probe.attest:
                self.attest_sent_at = now
            else:
                self.identity_sent_at = now
        if not probe.finished:
            return
        reply = probe.reply
        self.finish_busy(reply)
        pending, self.pending_update = self.pending_update, None
        if pending is None:
            return
        connection, request, prepared = pending
        # Busy: turned down with nothing touched. Idle, or the bridge could
        # not say: the update runs (the bridge's own refusal is the
        # backstop).
        if reply.get("ok") and reply.get("busy"):
            self.refuse_busy(connection, prepared)
        else:
            raise UpdateRequested(connection, request, prepared)

    def finish_busy(self, reply: dict) -> None:
        """Answer everyone waiting for the probe."""
        waiters, self.busy_waiters = self.busy_waiters, []
        self.busy_probe = None
        for connection in waiters:
            self._answer(connection, reply)

    def refuse_busy(self, connection, prepared) -> None:
        """Turn an update down because the bridge is busy, before anything
        is touched: Klipper keeps its AMS."""
        version, running = prepared["version"], prepared["running"]
        explanation = update_messages.explain(
            "BridgeBusy", running=running, package=version)
        update = dict(self.status.state.get("update") or {})
        update.update(result="failed", finished=_now_iso(),
                      message="the bridge is busy", version=version,
                      **explanation)
        self.status.set(update=update)
        self.log.record("update_result", firmware_version=version,
                        result="refused", reason="bridge-busy")
        line = {"event": "result", "ok": False, "error": "BridgeBusy",
                "message": "the bridge is busy: an AMS operation is active",
                "reason_code": "busy", "post_state": "application",
                "running_version": running, "package_version": version}
        line.update(explanation)
        send_line(connection, line)
        connection.close()

    def accept_attest(self, payload: bytes) -> None:
        if self.busy_probe is not None:
            self.busy_probe.accept_attest(payload, time.monotonic())

    def accept_identity(self, query, payload: bytes) -> None:
        """An identity report: the session's version query or a busy probe,
        whichever asked (each knows its own token)."""
        now = time.monotonic()
        if query is not None:
            query.accept(payload, now)
        probe = self.busy_probe
        if probe is not None and probe.accept(payload, now) and \
                probe.report is not None and query is not None and \
                not query.finished:
            # An idle answer is a whole report: the version the session's
            # own query (still waiting while the bridge was busy) asks for.
            query.firmware = bridge_info.firmware_status("known", "",
                                                         probe.report)

    @staticmethod
    def _answer(connection, reply: dict) -> None:
        send_line(connection, reply)
        connection.close()

    # -- a session the bridge has left ----------------------------------------

    def lose_session(self, reason: str, message: str) -> None:
        """End the session the bridge has left: a support-log record says
        why, the status leaves "running" at once with every unit offline,
        and the relay connects again (``run`` takes SessionLost as a wait
        reason)."""
        self.log.record("session_retry", phase="runtime", reason=reason)
        self.status.set(state="waiting", reason=reason, detail=message,
                        units=[dict(unit, online=False)
                               for unit in self.units()])
        raise SessionLost(reason, message)

    def check_dtr(self, port, seen: bool) -> bool:
        """End the session when DTR on the bridge's port reads low after it
        read high (``port_dtr``).

        A program that opens the port while the relay holds it and lowers
        DTR (a 1200-baud touch the bridge refused, say) lowers it for the
        relay too, and the bridge takes that as the host leaving: it stops
        talking to the relay, and raising DTR again does not bring that
        session back, so the relay connects again. A port that cannot say
        is not checked, nor one whose DTR never read high (a driver that
        does not report it). Returns whether DTR has read high."""
        state = port_dtr(port)
        if state is False and seen:
            self.lose_session(
                "dtr-lowered", "another program used the bridge's port and "
                "lowered its DTR line, which ends the bridge's session; "
                "connecting again")
        return seen or state is True

    def updating_through_bridge(self) -> bool:
        """An AMS firmware update (or listen) runs through the bridge, or the
        relay waits to start its own update: replies may be slow then, and
        silence is never taken for a lost session."""
        return self.ams is not None or \
            bool(self.status.state.get("ams_update")) or \
            self.pending_update is not None

    def note_unanswered(self, sent_at: float, heard: int) -> None:
        """A support or busy request sent at ``sent_at``, when the session
        had received ``heard`` bridge messages, went unanswered. Requests in
        a row that met a bridge sending nothing at all (the count unchanged
        from the first one's sending on) are the evidence
        ``check_silence`` weighs; any bridge message starts it over."""
        count = self.core.bridge_to_host_messages if self.core else None
        if count != heard or self.updating_through_bridge():
            self.forget_silence()
            return
        track = self.silence
        if track is None or track["heard"] != count:
            track = self.silence = {"first": sent_at, "heard": heard,
                                    "requests": 0}
        track["requests"] += 1
        track["last"] = sent_at

    def forget_silence(self) -> None:
        self.silence = None
        self.print_check = None      # a question still out is ignored
        self.print_asked_at = None

    def check_silence(self, now: float) -> None:
        """End the session as "bridge-silent" only when SILENT_REQUESTS
        requests in a row, spread over SILENT_SPAN_S, went unanswered with
        not one bridge message since the first, no update runs through the
        bridge, and Moonraker says no print is printing or paused. A print
        that runs, or a Moonraker that does not answer, defers it: asked
        again at a later check while the silence lasts. Never waits for
        Moonraker (PrintCheck runs beside the loop)."""
        track = self.silence
        if track is None:
            return
        if self.core is None or \
                self.core.bridge_to_host_messages != track["heard"] or \
                self.updating_through_bridge():
            self.forget_silence()
            return
        if track["requests"] < SILENT_REQUESTS or \
                track["last"] - track["first"] < SILENT_SPAN_S:
            return
        check = self.print_check
        if check is not None:
            if not check.done.is_set():
                return                   # still asking; never waited for
            self.print_check = None
            if check.answer == "idle":
                self.lose_session(
                    "bridge-silent", "the bridge stopped answering: %d "
                    "requests in %d s got no reply and nothing else came "
                    "from it; connecting again"
                    % (track["requests"], int(track["last"] - track["first"])))
            return                       # printing or unknown: later
        if self.print_asked_at is None or \
                now - self.print_asked_at >= PRINT_RECHECK_S:
            self.print_asked_at = now
            self.print_check = PrintCheck(self.print_activity)

    @staticmethod
    def print_activity() -> str:
        """"printing" while a print is printing or paused or G-code moves
        the printer, "idle" otherwise, "unknown" when Moonraker does not
        answer within PRINT_QUERY_TIMEOUT_S."""
        from cortex_bridge import cli
        state, idle = cli.printer_activity(MOONRAKER_URL,
                                           timeout=PRINT_QUERY_TIMEOUT_S)
        if state is None and idle is None:
            return "unknown"
        if state in ("printing", "paused") or idle == "Printing":
            return "printing"
        return "idle"

    def note_spoken(self, now: float) -> None:
        if self.spoke_at is None and self.core is not None and \
                self.core.host_to_bridge_messages:
            self.spoke_at = now

    def accept_roster(self, previous, statuses) -> None:
        """A roster that repeats the previous one exactly, at least one unit
        online, RESTART_MARGIN_S or more after the relay first spoke on
        this connection: the bridge started a new USB session by itself
        (another program dropped and raised DTR between two checks, say).

        Its firmware (every release, 9 through 74) sends a roster only at a
        new USB session, for a real change (a unit that restarts while
        online is shown offline first), after a protocol fault (every unit
        shown offline first), after a hold (the units held offline shown
        online again), or again while the host has not spoken yet in the
        session. It lists every unit it serves as online and drops one that
        leaves, so a unit shows offline only during a hold, and the roster
        after a hold differs. Only an all-offline roster could repeat for
        another reason; it is never taken for a restart.

        After a new USB session the bridge has forgotten the credits of the
        Klipper frames it had taken, so a unit could stay stuck: the
        session is ended and connected again."""
        if previous is None or \
                not any(status.online for status in statuses) or \
                set(previous) != set(statuses):
            return
        if self.spoke_at is not None and \
                time.monotonic() - self.spoke_at >= RESTART_MARGIN_S:
            self.bridge_restarted = True

    # -- an AMS firmware update ------------------------------------------

    def _ams_gate(self, connection, running: bool) -> bool:
        """Refuse (and answer) unless this bridge can take AMS update
        messages; True when it can."""
        def refuse(error, message):
            self._answer(connection, {"event": "result", "ok": False,
                                      "code": error, "message": message})
            return False
        if not running or self.core is None:
            return refuse("not-connected", "no bridge session is running")
        if self.ams is not None:
            return refuse("busy", "another AMS firmware update is running")
        firmware = self.status.state.get("firmware") or {}
        bridge = self.bridge or {}
        version = firmware.get("version")
        if bridge.get("manufacturer") != "SiForge" or \
                firmware.get("state") != "known" or \
                not isinstance(version, int):
            return refuse("firmware-unknown", "the bridge has not reported "
                          "its firmware version, so it is not asked")
        if version < ams_update.MINIMUM_FIRMWARE:
            return refuse("unsupported-firmware",
                          "bridge firmware %d cannot update an AMS; version "
                          "%d or later can (cortex-bridge.py update)"
                          % (version, ams_update.MINIMUM_FIRMWARE))
        return True

    def start_ams_listen(self, connection, request, *, running: bool) -> None:
        """Answer {"method": "ams_listen", "seconds": n}: stream every AMS
        loader line on the bus for n seconds (1-120), no session opened."""
        if not self._ams_gate(connection, running):
            return
        try:
            seconds = min(120.0, max(1.0, float(request.get("seconds", 10))))
        except (TypeError, ValueError):
            seconds = 10.0
        listener = ams_update.AmsListener(now=time.monotonic(),
                                          seconds=seconds)
        self.status.set(ams_update=True)
        self.ams = {"driver": listener, "connection": connection,
                    "finished_at": None, "listen": True}
        self.core.ams_update_handler = \
            lambda payload: listener.accept(payload, time.monotonic())

    def start_ams_update(self, connection, request, *, running: bool) -> None:
        """Answer {"method": "ams_update", "image": path, "index": n,
        "family": "ams2", "model": "N3F05"}: run one AMS firmware update
        through the bridge, streaming its progress as JSON lines. The image
        was checked by the caller (cortex_bridge.ams_firmware); it is read
        here and only its BIMH magic and size are checked again."""
        def refuse(error, message):
            self._answer(connection, {"event": "result", "ok": False,
                                      "code": error, "message": message})
        if not running or self.core is None:
            return refuse("not-connected", "no bridge session is running")
        if self.ams is not None:
            return refuse("busy", "another AMS firmware update is running")
        firmware = self.status.state.get("firmware") or {}
        bridge = self.bridge or {}
        version = firmware.get("version")
        if bridge.get("manufacturer") != "SiForge" or \
                firmware.get("state") != "known" or \
                not isinstance(version, int):
            return refuse("firmware-unknown", "the bridge has not reported "
                          "its firmware version, so it is not asked")
        if version < ams_update.MINIMUM_FIRMWARE:
            return refuse("unsupported-firmware",
                          "bridge firmware %d cannot update an AMS; version "
                          "%d or later can (cortex-bridge.py update)"
                          % (version, ams_update.MINIMUM_FIRMWARE))
        try:
            index = int(request["index"])
            family = str(request["family"])
            model = str(request["model"])
            with open(str(request["image"]), "rb") as handle:
                image = handle.read(AMS_IMAGE_MAX + 1)
        except (KeyError, TypeError, ValueError) as exc:
            return refuse("bad-request", "bad AMS update request: %s" % exc)
        except OSError as exc:
            return refuse("bad-image", "cannot read the image: %s"
                          % (exc.strerror or exc))
        if len(image) > AMS_IMAGE_MAX or len(image) < 512 or \
                image[:4] != b"BIMH" or \
                int.from_bytes(image[8:12], "little") != len(image):
            return refuse("bad-image", "the file is not a complete AMS image")
        resume = bool(request.get("resume"))
        if resume and version < ams_update.RESUME_MINIMUM_FIRMWARE:
            return refuse("unsupported-firmware",
                          "bridge firmware %d cannot resume an AMS waiting in "
                          "its loader; version %d or later can"
                          % (version, ams_update.RESUME_MINIMUM_FIRMWARE))
        try:
            driver = ams_update.AmsUpdateDriver(
                image, index=index, family=family, model=model,
                now=time.monotonic(), probe=bool(request.get("probe")),
                resume=resume)
            ams_update.make_begin(driver.token, index, family, len(image),
                                  model)
        except ams_update.AmsUpdateError as exc:
            return refuse("bad-request", str(exc))
        self.status.set(ams_update=True)
        self.ams = {"driver": driver, "connection": connection,
                    "finished_at": None}
        self.core.ams_update_handler = \
            lambda payload: driver.accept(payload, time.monotonic())
        self.log_ams("ams_update_start", index=index,
                     family=family.replace("_", "-"), model=model.lower(),
                     size=len(image))

    def log_ams(self, event: str, **fields) -> None:
        """A support-log line that can never stop an update."""
        try:
            self.log.record(event, **fields)
        except (ValueError, OSError):
            pass

    def drive_ams_update(self, daemon, now: float) -> None:
        state = self.ams
        if state is None:
            return
        driver = state["driver"]
        if not driver.finished and _peer_closed(state["connection"]):
            driver.abort()        # the command was interrupted
        for payload in driver.due(now):
            daemon.send_request(Message(MessageType.AMS_UPDATE_REQUEST,
                                        payload))
        events, driver.events = driver.events, []
        for event in events:
            try:
                send_line(state["connection"], event)
            except OSError:
                pass
        if driver.finished:
            if state["finished_at"] is None and state.get("listen"):
                state["finished_at"] = now
            if state["finished_at"] is None:
                state["finished_at"] = now
                outcome = driver.outcome
                self.log_ams("ams_update_end",
                             result="ok" if outcome.ok else "failed",
                             reason=outcome.code or "none",
                             before=outcome.before or "none",
                             after=outcome.after or "none")
            # Wait for the bridge's after-session units report, then close.
            if driver.final_units is not None or \
                    now - state["finished_at"] > AMS_UNITS_WAIT_S:
                self.end_ams_update()

    def end_ams_update(self, *, reason: str = "") -> None:
        state, self.ams = self.ams, None
        if state is None:
            return
        self.status.set(ams_update=False)
        if self.core is not None:
            self.core.ams_update_handler = None
        driver = state["driver"]
        if not driver.finished:
            driver._finish(False, "host-lost", reason or
                           "the bridge session ended during the update")
        for event in driver.events:
            try:
                send_line(state["connection"], event)
            except OSError:
                pass
        driver.events = []
        try:
            state["connection"].close()
        except OSError:
            pass

    # -- one USB session --------------------------------------------------

    def _configured_port(self) -> dict:
        """The --port device, with its USB strings when they can be read."""
        bridge = {"device": self.args.port, "serial": "", "pid": None,
                  "manufacturer": "", "product": ""}
        try:
            wanted = os.path.realpath(self.args.port)
            for port in describe_ports(self.list_ports):
                if os.path.realpath(port["device"]) == wanted:
                    bridge.update(port, device=self.args.port)
                    break
        except Exception:  # noqa: BLE001 - the strings are optional here
            pass
        return bridge

    def session(self) -> None:
        if self.args.port == "auto":
            bridge = find_bridge(self.list_ports, serial_pattern=self.args.serial)
        else:
            bridge = self._configured_port()
        bridge["image"] = IMAGE_BY_MANUFACTURER.get(bridge["manufacturer"],
                                                    "unknown")
        if self.held_elsewhere(bridge):
            raise self.standing_off()
        self.bridge = bridge
        self.note_served(unit_lock.unit_key(bridge.get("serial")))
        # Only production firmware knows the identity request; lab firmware
        # treats it as a stream error, so it is never sent one.
        if bridge["image"] == "production":
            firmware = bridge_info.firmware_status("querying", "querying")
        else:
            firmware = bridge_info.firmware_status(
                "unavailable", "lab-firmware" if bridge["image"] == "lab"
                else "unknown-image")
        self.status.set(state="connecting", reason="", bridge=bridge,
                        firmware=firmware, detail="connecting to the bridge")
        self.log.record("usb_connect", device=bridge["device"])
        port = open_bridge_port(self.serial, bridge["device"])
        self.open_port = port
        try:
            self.log.record("usb_connected", device=bridge["device"])
            initial = wait_for_roster(port)
            port.timeout = 0
            port.write_timeout = 0
            transport = CleartextMuxTransport.connect(port, initial)
            port = None
        finally:
            if port is not None:
                port.close()
                self.open_port = None
        self.log.record("runtime_started",
                        runtime_protocol=RUNTIME_MUX_VERSION)
        self.last_reason = None
        daemon = CortexDaemon(transport, self.pty_dir.resolve(),
                              core=self.core)
        query = None
        if bridge["image"] == "production":
            query = bridge_info.IdentityQuery(time.monotonic())
            self.identity_query = query
            self.core.identity_handler = \
                lambda payload: self.accept_identity(query, payload)
            self.core.attest_handler = self.accept_attest
            self.core.support_handler = self.accept_snapshot
            self.core.kit_handler = self.accept_kit
            self.core.ams_reset_handler = self.accept_ams_reset
        self.spoke_at = None
        self.bridge_restarted = False
        self.forget_silence()
        self.core.roster_handler = self.accept_roster
        # Until this bridge reports firmware that answers a repeated block
        # without running it, a roster flap drops the node's state (F-02).
        self.core.hold_flaps = False
        reported = query.firmware if query is not None else None
        summary_at = time.monotonic() + SUMMARY_INTERVAL
        status_at = 0.0
        lock_at = time.monotonic() + LOCK_CHECK_INTERVAL
        greeted = False
        bridge_port = getattr(transport, "port", None)
        try:
            # Opening the port raised DTR; from here on it must stay high.
            dtr_seen = port_dtr(bridge_port) is True
            while True:
                daemon.step(0.1)
                now = time.monotonic()
                self.note_spoken(now)
                if self.bridge_restarted:
                    self.lose_session(
                        "bridge-restarted", "the bridge started a new session "
                        "by itself (another program used its port); "
                        "connecting again")
                if now >= lock_at:
                    lock_at = now + LOCK_CHECK_INTERVAL
                    if self.held_elsewhere(bridge):
                        raise self.standing_off()
                    dtr_seen = self.check_dtr(bridge_port, dtr_seen)
                    self.check_silence(now)
                    if self.served_noted is not None and \
                            now - self.served_noted >= rescue.SERVED_REFRESH_S:
                        self.note_served(self.served_key)
                if not greeted:
                    greeted = self.greet(daemon, bridge, now)
                if query is not None:
                    probe = self.busy_probe
                    # One request at a time: not while a probe's is out.
                    request = query.due(now) if probe is None or \
                        probe.token is None else None
                    if request is not None:
                        daemon.send_request(request)
                        self.identity_sent_at = now
                    if query.firmware is not reported:
                        reported = query.firmware
                        self.status.set(firmware=reported)
                        self.core.hold_flaps = flap_hold_supported(reported)
                        if query.finished:
                            self.log_identity(reported)
                        if (reported or {}).get("state") == "known":
                            # It runs this version: an install of it that
                            # came back in update mode did start after all.
                            self.rescue_memory.clear_accepted(
                                bridge.get("serial"), reported.get("version"))
                units = self.units()
                online = sum(1 for unit in units if unit["online"])
                if online or now - self.started >= READY_WAIT:
                    self.notify_ready("%d AMS online" % online)
                if now >= status_at:
                    # Never "running" over a port whose DTR another program
                    # lowered since the last check.
                    dtr_seen = self.check_dtr(bridge_port, dtr_seen)
                    detail = "%d AMS online" % online if online else \
                        "bridge connected; no AMS answering"
                    self.status.set(state="running", reason="", units=units,
                                    detail=detail)
                    status_at = now + STATUS_INTERVAL
                if now >= summary_at:
                    self.log.record("traffic_summary",
                                    **self.core.support_snapshot())
                    summary_at = now + SUMMARY_INTERVAL
                self.drive_snapshot(daemon, now)
                self.drive_busy(daemon, now)
                self.drive_ams_update(daemon, now)
                self.drive_kit(daemon, now)
                self.drive_ams_reset(daemon, now)
                self.serve_control(running=True)
        finally:
            self.end_ams_update(reason="the bridge session ended during the "
                                "update; the AMS may wait in its loader: run "
                                "the update again")
            self.core.identity_handler = None
            self.core.attest_handler = None
            self.identity_query = None
            self.core.support_handler = None
            self.core.kit_handler = None
            self.end_kit()
            self.core.ams_reset_handler = None
            self.end_ams_reset()
            self.core.roster_handler = None
            self.forget_silence()
            self.bridge_restarted = False
            if self.snapshot_query is not None:
                self.finish_snapshot(bridge_snapshot.failure(
                    "not-connected", "the bridge session ended before it "
                    "answered"))
            if self.busy_probe is not None:
                self.finish_busy({"event": "bridge_busy", "ok": False,
                                  "error": "not-connected",
                                  "message": "the bridge session ended before "
                                  "it answered"})
            if self.pending_update is not None:
                connection = self.pending_update[0]
                self.pending_update = None
                send_line(connection, {
                    "event": "result", "ok": False, "error": "not-connected",
                    "message": "the bridge session ended before the update "
                               "started; nothing was changed: run it again"})
                connection.close()
            self.identity_sent_at = None
            self.log.record("traffic_summary", **self.core.support_snapshot())
            daemon.detach()
            self.open_port = None
            self.status.set(units=self.units())

    def greet(self, daemon, bridge, now: float) -> bool:
        """One support request at the start of each connection, ignoring
        the report: bridge 60 counts it as the host talking, so it never
        offers its update receiver to a relay that is merely quiet (no AMS,
        Klipper stopped). Sent as soon as the identity report allows it
        (bridge_snapshot.gate): firmware 7 and 8 would take the request for
        a stream fault. True once done (or never to be done)."""
        if (bridge or {}).get("image") != "production":
            return True
        allowed, _error, _message = bridge_snapshot.gate(
            bridge, self.status.state.get("firmware"))
        if not allowed:
            firmware = self.status.state.get("firmware") or {}
            return firmware.get("state") not in (None, "querying")
        if self.snapshot_query is None:
            daemon.send_request(bridge_snapshot.make_request(
                os.urandom(bridge_snapshot.SUPPORT_TOKEN_SIZE)))
            self.snapshot_sent_at = now
        return True

    # -- bridge 60 rescue: an update receiver nobody asked for ---------------

    def rescue_receivers(self) -> list:
        """The update receivers of this relay's bridge that are attached.

        A relay pinned to one bridge (--serial with a whole serial number)
        acts only on that bridge's receiver; any other relay on the receiver
        of the bridge it last served (kept across restarts), or, before it
        served one, on the only receiver its serial pattern can match while
        no bridge it would serve is running."""
        ports = describe_ports(self.list_ports)
        receivers = [port for port in ports
                     if port["pid"] == UPDATE_RECEIVER_PID and
                     (port["manufacturer"], port["product"]) ==
                     RECEIVER_IDENTITY and unit_lock.unit_key(port["serial"])]
        pinned = self.args.serial or ""
        served = None
        if not (pinned and not any(char in pinned for char in "*?[")):
            served = self.current_served()
        if pinned and not any(char in pinned for char in "*?["):
            key = unit_lock.unit_key(pinned)
        elif served is not None:
            key = served
        else:
            mine = [port for port in receivers
                    if rescue.receiver_matches(pinned, port["serial"])]
            running = [port for port in ports if port["pid"] == BRIDGE_PID
                       and (not pinned or
                            fnmatch.fnmatchcase(port["serial"], pinned))]
            return mine if len(mine) == 1 and not running else []
        return [port for port in receivers
                if unit_lock.unit_key(port["serial"]) == key]

    def set_rescue(self, state: str, receiver: str, version, message: str,
                   **extra) -> None:
        rescue_state = {"state": state, "receiver": receiver,
                        "version": version, "message": message,
                        "at": _now_iso()}
        rescue_state.update(extra)
        self.status.set(rescue=rescue_state)

    def check_rescue(self, now: float | None = None) -> None:
        """Install the bundled firmware on an update receiver of this
        relay's bridge that nobody asked for: after RESCUE_GRACE_S, with the
        unit's lock free, never a package the boot refused for good, and a
        failed transfer again only after its back-off."""
        now = time.monotonic() if now is None else now
        receivers = self.rescue_receivers()
        present = {unit_lock.unit_key(port["serial"]): port
                   for port in receivers}
        for key in list(self.rescue_seen):
            if key not in present:
                del self.rescue_seen[key]
        current = self.status.state.get("rescue") or {}
        if not present:
            if current.get("state") in ("waiting", "held", "backoff"):
                self.status.set(rescue=None)
            return
        key, receiver = sorted(present.items())[0]
        serial = receiver["serial"]
        first = self.rescue_seen.setdefault(key, now)
        if now < self.own_update_until:
            return                 # this relay's own install left it there
        package = self.rescue_package()
        if package is None:
            if current.get("state") != "no-package":
                self.set_rescue("no-package", serial, None, "the bridge "
                                "waits for firmware and none is bundled; "
                                "update OpenAMS")
            return
        version = int(package.get("version") or 0)
        try:
            data = Path(package["path"]).read_bytes()
        except OSError as exc:
            self.set_rescue("failed", serial, version, "the bundled firmware "
                            "cannot be read (%s)" % exc.strerror)
            return
        digest = hashlib.sha256(data).hexdigest()
        verdict = self.rescue_memory.verdict(serial, digest)
        if verdict is not None and verdict[0] == rescue.FINAL:
            if (serial, digest) not in self.rescue_skipped:
                self.rescue_skipped.add((serial, digest))
                self.log.record("rescue_install", firmware_version=version,
                                result="skipped", reason="refused-before")
                if verdict[1].get("reason") == "not-starting":
                    self.set_rescue("not-starting", serial, version,
                                    "firmware version %d is installed but "
                                    "the bridge does not start it; it needs "
                                    "newer firmware. It is sent again once a "
                                    "day (cortex-bridge.py forget-refusals "
                                    "sends it at once)" % version)
                else:
                    self.set_rescue("rejected", serial, version, "the bridge "
                                    "refused firmware version %d repeatedly; "
                                    "it is sent again once a day "
                                    "(cortex-bridge.py forget-refusals sends "
                                    "it at once)" % version)
            return
        if verdict is not None:
            if current.get("state") != "backoff":
                self.set_rescue("backoff", serial, version, "the last install "
                                "did not finish; trying again in %d s"
                                % int(verdict[1] + 0.5))
            return
        if now - first < RESCUE_GRACE_S:
            if current.get("state") != "waiting":
                self.set_rescue("waiting", serial, version, "the bridge "
                                "offers its update receiver; installing in a "
                                "moment unless an update claims it")
            return
        lock = self.lock_for(key)
        if not lock.acquire(timeout=0.0):
            self.track_yield(key, serial, True)
            self.set_rescue("held", serial, version, "an update "
                            "(cortex-bridge.py update) holds the bridge")
            return
        self.track_yield(key, serial, False)
        try:
            self.rescue_install(serial, data, digest, version)
        finally:
            lock.release()
            self.rescue_seen.pop(key, None)

    def rescue_install(self, serial: str, data: bytes, digest: str,
                       version: int) -> None:
        from cortex_bridge import updater
        install = self.install_firmware or updater.update_bridge_with_retry
        self.rescue_skipped.discard((serial, digest))
        self.log.record("rescue_install", firmware_version=version,
                        result="started", reason="unrequested-receiver")
        print("cortex-bridge: the bridge offers its update receiver; "
              "installing the bundled firmware version %d" % version,
              file=sys.stderr, flush=True)
        self.set_rescue("installing", serial, version, "installing firmware "
                        "version %d" % version, phase="starting")
        self.status.set(state="updating", detail="installing firmware on "
                        "the bridge's update receiver")

        def progress(phase, done, total):
            current = dict(self.status.state.get("rescue") or {})
            current.update(phase=phase)
            self.status.set(rescue=current)

        try:
            install(data, serial_number=serial, serial_module=self.serial,
                    progress=progress)
        except Exception as exc:  # every failure is remembered and shown
            kind, reason = rescue.classify(exc, updater)
            if self.rescue_memory.accepted_recently(serial, digest) and \
                    updater.installed_not_starting(exc, version) is not None:
                # This receiver accepted this package and came back in
                # update mode; now it refuses it: it is installed, and the
                # firmware does not start. Right for this package only (the
                # memory is per package), so final at once.
                self.rescue_memory.record(serial, digest, rescue.FINAL,
                                          "not-starting",
                                          rescue.refusal_stage(exc),
                                          certain=True)
                self.log.record("rescue_install", firmware_version=version,
                                result="not-starting", reason="installed")
                message = ("firmware version %d is installed but the bridge "
                           "does not start it (it returned to update mode); "
                           "it needs newer firmware. It is sent again once a "
                           "day (cortex-bridge.py forget-refusals sends it at "
                           "once)" % version)
                print("cortex-bridge: %s" % message, file=sys.stderr,
                      flush=True)
                self.set_rescue("not-starting", serial, version, message)
                self.status.set(state="waiting", detail="the bridge does not "
                                "start its firmware")
                return
            accepted = isinstance(exc, updater.TransferInterrupted) and \
                exc.reason_code == "not-finished"
            entry = self.rescue_memory.record(
                serial, digest, kind, reason,
                rescue.refusal_stage(exc) if kind == rescue.FINAL else "",
                accepted=accepted, version=version)
            final = entry["kind"] == rescue.FINAL
            refused = kind == rescue.FINAL
            wait = int(entry["next"] - entry["at"] + 0.5)
            self.log.record("rescue_install", firmware_version=version,
                            result="rejected" if final else "refused"
                            if refused else "failed",
                            reason=_log_code(reason))
            if final:
                message = ("the bridge refused firmware version %d %d times "
                           "(%s); it is sent again only once a day"
                           % (version, entry.get("refusals", 0), exc))
            elif refused:
                message = ("the bridge refused firmware version %d (%s); "
                           "trying again in %d s while the receiver is there"
                           % (version, exc, wait))
            else:
                message = ("the install did not finish (%s); trying again "
                           "in %d s while the receiver is there"
                           % (exc, wait))
            print("cortex-bridge: %s" % message, file=sys.stderr, flush=True)
            self.set_rescue("rejected" if final else "failed", serial,
                            version, message)
            self.status.set(state="waiting", detail="firmware rescue failed")
            return
        self.rescue_memory.forget(serial, digest)
        self.log.record("rescue_install", firmware_version=version,
                        result="installed", reason="none")
        print("cortex-bridge: installed firmware version %d on the bridge's "
              "update receiver" % version, file=sys.stderr, flush=True)
        self.set_rescue("installed", serial, version, "installed firmware "
                        "version %d" % version)
        self.status.set(state="waiting", detail="firmware installed",
                        firmware=None)

    def log_identity(self, firmware: dict) -> None:
        known = firmware["state"] == "known"
        self.log.record(
            "bridge_identity",
            result="known" if known else (firmware["reason"] or "unavailable"),
            firmware_version=int(firmware["version"] or 0) if known else 0,
            boot_abi=int(firmware["boot_abi"] or 0) if known else 0,
            genuine_status=int(firmware["genuine_code"] or 0) if known else 0,
            reset_flags=int(firmware["reset_flags"] or 0) if known else 0,
            uptime_ms=int(firmware["uptime_ms"] or 0) if known else 0)

    # -- firmware update --------------------------------------------------

    def running_version(self):
        """The version the connected bridge said it runs, or None."""
        firmware = self.status.state.get("firmware") or {}
        if firmware.get("state") != "known":
            return None
        return firmware.get("version")

    def prepare_update(self, connection, request):
        """Check an update request while the session still runs.

        Returns what ``update`` needs, or None after answering the client
        itself: a file that is not bridge firmware, or a version that is not
        newer than the running one, never takes the AMS offline."""
        try:
            from cortex_bridge import updater
        except ImportError as exc:  # pragma: no cover - packaging error
            send_line(connection, {"event": "result", "ok": False,
                                   "error": "no-updater",
                                   "message": str(exc)})
            connection.close()
            return None
        running = self.running_version()
        version = 0
        try:
            path = Path(str(request.get("file", ""))).expanduser()
            if not path.is_file():
                raise _refused(updater, "there is no file %s" % path)
            if path.stat().st_size > MAX_PACKAGE_SIZE:
                raise _refused(updater, "%s is too large to be bridge "
                               "firmware" % path)
            data = path.read_bytes()
            info = updater.inspect_package(data)
            version = int(info.get("version") or 0)
        except Exception as exc:  # report every failure to the client
            self.update_failed(connection, exc, running, version,
                               touched=False)
            connection.close()
            return None
        if running is not None and version <= running:
            self.not_newer(connection, version, running)
            connection.close()
            return None
        source = request.get("source", "file")
        return {"updater": updater, "data": data, "version": version,
                "running": running,
                "source": source if source in ("bundled", "file") else "file"}

    def update(self, connection, prepared) -> None:
        """Install one checked package while no session holds the port,
        holding the bridge's lock meanwhile."""
        updater = prepared["updater"]
        version = prepared["version"]
        running = prepared["running"]
        lock = self.lock_for(unit_lock.unit_key(
            (self.bridge or {}).get("serial")))
        if not lock.acquire(timeout=LOCK_WAIT_S):
            self.update_failed(connection, updater.UpdateError(
                "another update (cortex-bridge.py update) holds the bridge; "
                "nothing was changed", reason_code="locked"),
                running, version, touched=False)
            connection.close()
            return
        try:
            self.log.record("update_start", firmware_version=version,
                            source=prepared["source"])
            self.status.set(state="updating", detail="installing firmware",
                            update={"version": version, "phase": "starting",
                                    "done": 0, "total": 0, "result": None,
                                    "message": "", "started": _now_iso(),
                                    "previous_version": running})
            send_line(connection, {"event": "accepted", "version": version,
                                   "running_version": running})

            last_phase = [None]

            def progress(phase, done, total):
                update = dict(self.status.state.get("update") or {})
                update.update(phase=phase, done=done, total=total)
                self.status.set(update=update,
                                detail="installing firmware: %s" % phase)
                if phase != last_phase[0]:
                    self.log.record("update_phase", phase=phase)
                    last_phase[0] = phase
                send_line(connection, {"event": "progress", "phase": phase,
                                       "done": done, "total": total})

            serial_number = (self.bridge or {}).get("serial") or None

            def repeating(attempt, attempts, error):
                # A reason code, as the schema allows: the error's text may
                # name devices or paths the support log never carries.
                self.log.record("update_retry", attempt=attempt,
                                attempts=attempts,
                                reason=_reason_code(error.__class__.__name__))
                self.status.set(detail="the bridge did not accept the update "
                                "this time; repeating it (attempt %d of %d)"
                                % (attempt + 1, attempts))
                send_line(connection, {"event": "retry", "attempt": attempt + 1,
                                       "attempts": attempts})

            report = updater.update_bridge_with_retry(
                prepared["data"], serial_number=serial_number,
                serial_module=self.serial, progress=progress,
                on_retry=repeating)
            update = dict(self.status.state.get("update") or {})
            update.update(result="installed", finished=_now_iso(),
                          message="installed version %d" % version)
            # The new firmware is asked for its version when it reconnects.
            self.status.set(state="waiting", detail="firmware installed",
                            update=update, firmware=None)
            self.log.record("update_result", firmware_version=version,
                            result="installed", reason="none")
            send_line(connection, {"event": "result", "ok": True,
                                   "changed": True, "version": version,
                                   "previous_version": running,
                                   "report": report})
        except Exception as exc:  # report every failure to the client
            self.update_failed(connection, exc, running, version, touched=True)
        finally:
            lock.release()
            self.own_update_until = time.monotonic() + OWN_UPDATE_GRACE_S
            connection.close()

    def update_failed(self, connection, exc, running, version: int, *,
                      touched: bool) -> None:
        reason = getattr(exc, "reason", None) or \
            _reason_code(exc.__class__.__name__)
        explanation = update_messages.explain_exception(
            exc, running=running, package=version or None)
        update = dict(self.status.state.get("update") or {})
        update.update(result="failed", finished=_now_iso(),
                      message=str(exc), version=version, **explanation)
        if touched:
            self.status.set(state="waiting", detail="firmware update failed",
                            update=update)
        else:
            self.status.set(update=update)
        self.log.record("update_result", firmware_version=version,
                        result="failed", reason=reason)
        line = {"event": "result", "ok": False,
                "error": exc.__class__.__name__, "message": str(exc),
                "reason_code": getattr(exc, "reason_code", "") or "",
                "post_state": getattr(exc, "post_state", "") or "",
                "running_version": running,
                "package_version": version or None}
        line.update(explanation)
        send_line(connection, line)

    def not_newer(self, connection, version: int, running: int) -> None:
        """Answer an update to a version that is not newer than the running
        one without touching the bridge: its boot would refuse it."""
        same = version == running
        error = "AlreadyInstalled" if same else "OlderThanInstalled"
        explanation = update_messages.explain(error, running=running,
                                              package=version)
        self.log.record("update_result", firmware_version=version,
                        result="not-needed" if same else "refused",
                        reason="already-installed" if same
                        else "older-than-installed")
        line = {"event": "result", "ok": same, "changed": False,
                "version": version, "running_version": running,
                "package_version": version}
        if not same:
            line.update(error=error, message="the bridge runs version %d, "
                        "newer than version %d" % (running, version))
        line.update(explanation)
        send_line(connection, line)


def _refused(updater, detail: str):
    error = updater.PackageRefused("refused: %s. Nothing was sent to the "
                                   "bridge" % detail)
    error.detail = detail
    return error


def _log_unit(unit) -> str:
    """A unit as the support log takes it: the bridge's serial, the
    receiver's ten digits, or "unknown"."""
    text = (unit or "").strip().upper()
    if text.startswith("CB") and unit_lock.unit_key(text):
        return text
    return unit_lock.unit_key(text) or "unknown"


def _log_code(text: str) -> str:
    """``text`` as a support-log code: lower-case letters, digits, dots and
    dashes, at most 64 characters."""
    code = "".join(char if char.isalnum() or char in ".-" else "-"
                   for char in str(text).lower()).strip(".-")
    return code[:64] or "error"


def _reason_code(name: str) -> str:
    out = []
    for char in name:
        if char.isupper() and out:
            out.append("-")
        out.append(char.lower())
    return "".join(out)[:63] or "error"


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description="Publish each AMS behind a Cortex Bridge as a Klipper "
                    "serial port.")
    result.add_argument("--port", default="auto",
                        help="the bridge's serial device, or auto (default)")
    result.add_argument("--serial", default=BRIDGE_SERIAL_PATTERN,
                        help="USB serial number pattern of the bridge to "
                             "serve (default %(default)s)")
    result.add_argument("--pty-dir", default=DEFAULT_PTY_DIR,
                        help="directory for the per-AMS links "
                             "(default %(default)s)")
    result.add_argument("--run-dir", default=DEFAULT_RUN_DIR,
                        help="directory for the status file and control "
                             "socket (default %(default)s); empty to disable")
    result.add_argument("--log-file", required=True,
                        help="support log (JSON lines, rotated at 2 MiB)")
    return result


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    import serial
    from serial.tools import list_ports

    previous = signal.signal(signal.SIGTERM, _request_stop)
    try:
        Relay(args, serial_module=serial, list_ports=list_ports).run()
    except RelayStop:
        pass
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
