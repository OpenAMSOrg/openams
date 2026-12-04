# SPDX-License-Identifier: MIT
"""Bringing a Cortex Bridge back through its update receiver (bridge 60).

From firmware 60 a bridge that cannot run, or that a host cannot reach,
offers its boot's update receiver (1a86:fe10 "Cortex Updater") by itself:
after three failed starts, five minutes after a port was opened and nothing
was said on it, or ten minutes after a start no host ever talked to. This
module is the host's side of that:

- ``RejectionMemory``: what the boot refused, per (receiver serial, package
  SHA-256), kept on disk so that a relay restart cannot storm a receiver
  with a package it refuses. The boot does not say why it refuses, and a
  refusal before writing can also be a glitch (a late first exchange on a
  busy computer, a passing error in the bridge), so a refusal counts as
  final only after REFUSALS_FINAL of them at the same stage, and a final
  pair is tried again once a day. Until then, and after a transfer that
  failed (cut, timeout, I/O), it is tried again whenever the receiver is
  there, after 30 s, 1, 2, 5, then 10 min. ``cortex-bridge.py
  forget-refusals`` clears it (after a repair, for example).
- ``classify``: whether an update error is a refusal of the package or a
  failed transfer.
- the relay's last served unit per serial pattern (``load_served``,
  ``save_served``), so a restarted relay knows its bridge's receiver.
- ``wait_and_update``: ``cortex-bridge.py update --wait``. It holds the
  unit's lock, polls every 0.5 s for the unit's receiver and installs at
  once. If the application is there it asks it to enter update mode (the
  touch); if that is refused, or no receiver follows, it keeps one handle on
  the application's port open with DTR high and sends nothing, which makes
  firmware 60 offer its receiver within 5 minutes.

The relay's own use (installing the bundled package when an unrequested
receiver of its unit appears) is in ``cortex_bridge.relay``.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import fnmatch
import json
import os
import re
import stat
import tempfile
import time

from cortex_bridge import unit_lock

STATE_FILE = "rescue.json"
SERVED_FILE = "served.json"
STATE_SCHEMA = 1
# Where systemd's StateDirectory=cortex-bridge puts the relay's state; the
# command looks there too, since it runs without that environment.
SERVICE_STATE_DIR = "/var/lib/cortex-bridge"
BACKOFF_S = (30.0, 60.0, 120.0, 300.0, 600.0)
REFUSALS_FINAL = 3             # refusals at one stage before a pair is final
FINAL_RETRY_S = 24 * 3600.0    # a final pair is tried again once a day
CLOCK_SLACK_S = 60.0           # a wall clock this far behind has jumped
# An install the boot accepted before the bridge came back in update mode
# counts for this long: a refusal of the same package within it, with the
# bridge back in update mode, means installed but not starting.
ACCEPTED_MARK_S = 300.0
# A unit a relay served counts as its bridge for this long after it was
# last seen (a bridge replaced by one that only offers its update mode is
# not kept out for ever); a relay that serves it notes it again this often.
SERVED_EXPIRY_S = 21 * 86400.0
SERVED_REFRESH_S = 6 * 3600.0
LOCK_FILE = ".state.lock"      # read-modify-write of the state files
STATE_LOCK_WAIT_S = 2.0
# The temporary files of `_atomic_write` (tempfile.mkstemp: the prefix and
# eight random characters). One a killed write left behind is removed once
# it is this old; no other file is ever touched.
TEMP_PREFIX = ".rescue-"
_TEMP_NAME = re.compile(r"^\.rescue-[A-Za-z0-9_]{8}$")
STALE_TEMP_S = 10.0

FINAL = "final"
TRANSIENT = "transient"

WAIT_DEFAULT_S = 1800.0
WAIT_POLL_S = 0.5
LOCK_PROBE_S = 0.25
# After an accepted install, a running application's version is read this
# many times, this far apart, before it is left alone unread.
VERSION_READ_TRIES = 5
VERSION_READ_INTERVAL_S = 2.0

REPLUG_TEXT = (
    "If the bridge does not offer its update receiver within a few minutes, "
    "unplug its USB cable and plug it back in: firmware 60 or later then "
    "offers it within 10 minutes of being plugged in (up to an hour while an "
    "AMS dryer runs: stop the dryer to have it offer sooner).")


# ---- where the memory lives ---------------------------------------------------

def _passwd_home() -> str | None:
    """The home directory of this process's user from the password
    database (a service started without $HOME still has one there)."""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, OSError):
        return None


def state_dir(environ=None, *, passwd_home=_passwd_home) -> str | None:
    """The directory for the rejection memory, the first of: systemd's
    StateDirectory (``$STATE_DIRECTORY``, the relay's service), then
    ``$XDG_STATE_HOME/cortex-bridge``, ``$HOME/.local/state/cortex-bridge``,
    and the same under the user's home from the password database when
    ``$HOME`` is not set. None when there is none (the memory then lasts
    as long as the process)."""
    environ = os.environ if environ is None else environ
    given = (environ.get("STATE_DIRECTORY") or "").split(":")[0]
    if given:
        return given
    xdg = environ.get("XDG_STATE_HOME") or ""
    if os.path.isabs(xdg):
        return os.path.join(xdg, "cortex-bridge")
    for home in (environ.get("HOME") or "",
                 passwd_home() if passwd_home else ""):
        if home and os.path.isabs(home) and home != "/":
            return os.path.join(home, ".local", "state", "cortex-bridge")
    return None


def remove_stale_temporaries(directory: str | None, *,
                             clock=time.time) -> int:
    """Remove the temporary files a killed write left in ``directory``:
    regular files named as `_atomic_write` names them, untouched for
    STALE_TEMP_S. A write in progress, and every other file, is left alone.
    Returns how many were removed."""
    if not directory:
        return 0
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    now = clock()
    removed = 0
    for name in names:
        if not _TEMP_NAME.match(name):
            continue
        path = os.path.join(directory, name)
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or \
                    now - info.st_mtime < STALE_TEMP_S:
                continue
            os.unlink(path)
            removed += 1
        except OSError:
            continue
    return removed


def _atomic_write(path: str, data: bytes) -> None:
    """Replace ``path`` with ``data``: a temporary file in the same
    directory, fsynced, renamed over it, then the directory fsynced. The
    replacement keeps the owner, group and mode of the file it replaces, so
    `sudo cortex-bridge.py forget-refusals` leaves the relay a file it can
    read and write; a new file is private to its owner."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    remove_stale_temporaries(directory)
    try:
        original = os.stat(path)
    except OSError:
        original = None
    descriptor, temporary = tempfile.mkstemp(prefix=TEMP_PREFIX,
                                             dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            if original is not None:
                try:
                    os.fchown(handle.fileno(), original.st_uid,
                              original.st_gid)
                except OSError:
                    pass         # not root, and not ours to give away
                os.fchmod(handle.fileno(), original.st_mode & 0o7777)
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    try:
        directory_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(directory_fd)
    except OSError:
        pass
    finally:
        os.close(directory_fd)


@contextlib.contextmanager
def state_lock(directory: str | None, *, wait_s: float = STATE_LOCK_WAIT_S,
               clock=time.monotonic, sleep=time.sleep):
    """Hold a short lock on the state directory around a read-modify-write
    of one of its files: two relays sharing the directory (or a relay and
    the command) then never lose each other's entry. Without a usable lock
    file, or after ``wait_s``, it goes on unlocked."""
    descriptor = None
    if directory:
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            descriptor = unit_lock._open_lock_file(
                os.path.join(directory, LOCK_FILE))
        except OSError:
            descriptor = None
    held = False
    if descriptor is not None:
        deadline = clock() + wait_s
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                break
            except OSError as error:
                if error.errno not in (errno.EWOULDBLOCK, errno.EAGAIN) or \
                        clock() >= deadline:
                    break
            sleep(0.01)
    try:
        yield held
    finally:
        if descriptor is not None:
            if held:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


class RejectionMemory(object):
    """What the boot refused, by (receiver serial, package SHA-256).

    ``verdict(serial, sha256)`` is None when a package may be sent now, else
    ``(FINAL, entry)`` or ``(TRANSIENT, seconds_left)``. ``record`` notes a
    failure: a refusal of the package (``FINAL`` from ``classify``) makes the
    pair final only at its REFUSALS_FINAL-th refusal at the same stage; any
    other failure backs off. ``path`` None keeps it in memory only.

    In this process the waits run on the monotonic clock. Read back from
    disk (after a restart) they run on the wall clock, bounded: a back-off
    that would still be longer than the longest one (10 min), or a final
    pair recorded in the future, is due at once, so a computer whose clock
    jumped back does not wait for months. The file is read again whenever it
    changed on disk (``cortex-bridge.py forget-refusals``)."""

    def __init__(self, path: str | None, *, clock=time.time,
                 monotonic=time.monotonic):
        self.path = path
        self.clock = clock
        self.monotonic = monotonic
        self.entries = {}
        self.deadlines = {}         # key -> monotonic time it is due again
        self.accepted_marks = {}    # key -> monotonic time of the accept
        self.problem = ""
        self._stamp = None
        if path:
            remove_stale_temporaries(os.path.dirname(path) or ".")
        self._load()

    @staticmethod
    def _key(serial: str, sha256: str) -> str:
        return "%s:%s" % ((serial or "").strip().upper(),
                          (sha256 or "").strip().lower())

    def _file_stamp(self):
        try:
            info = os.stat(self.path)
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size, info.st_ino)

    def _load(self) -> None:
        if not self.path:
            return
        self._stamp = self._file_stamp()
        entries = {}
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError) as error:
            self.problem = "unreadable %s (%s); starting afresh" % (
                self.path, error)
            data = {}
        found = data.get("entries") if isinstance(data, dict) else None
        if isinstance(found, dict):
            entries = {str(key): dict(value) for key, value in found.items()
                       if isinstance(value, dict)}
        self.entries = entries
        for marks in (self.deadlines, self.accepted_marks):
            for key in list(marks):
                if key not in entries:
                    del marks[key]          # forgotten on disk

    def _refresh(self) -> None:
        if self.path and self._file_stamp() != self._stamp:
            self._load()

    def _save(self) -> None:
        if not self.path:
            return
        data = json.dumps({"schema": STATE_SCHEMA, "entries": self.entries},
                          indent=1, sort_keys=True).encode("utf-8") + b"\n"
        try:
            _atomic_write(self.path, data)
            self._stamp = self._file_stamp()
            self.problem = ""
        except OSError as error:
            self.problem = "could not write %s (%s)" % (self.path, error)

    def _left(self, key: str, entry: dict) -> float:
        deadline = self.deadlines.get(key)
        if deadline is not None:
            return deadline - self.monotonic()
        now = self.clock()
        if entry.get("kind") == FINAL:
            age = now - float(entry.get("at", 0.0))
            return 0.0 if age < -CLOCK_SLACK_S else FINAL_RETRY_S - age
        left = float(entry.get("next", 0.0)) - now
        return 0.0 if left > max(BACKOFF_S) else left

    def verdict(self, serial: str, sha256: str):
        self._refresh()
        key = self._key(serial, sha256)
        entry = self.entries.get(key)
        if entry is None:
            return None
        left = self._left(key, entry)
        if left <= 0:
            return None
        if entry.get("kind") == FINAL:
            return (FINAL, entry)
        return (TRANSIENT, left)

    def record(self, serial: str, sha256: str, kind: str, reason: str,
               stage: str = "", *, accepted: bool = False,
               certain: bool = False, version=None) -> dict:
        """Note a failure; ``kind`` is ``classify``'s. Returns the entry,
        whose ``kind`` is FINAL only once the pair is final. ``accepted``
        notes that the boot accepted the package before the bridge came back
        in update mode (for ACCEPTED_MARK_S); ``certain`` makes a refusal
        final at once (the package is known to be installed, so the refusal
        is right); ``version`` is the package's."""
        with self._locked():
            return self._record(serial, sha256, kind, reason, stage,
                                accepted, certain, version)

    def accepted_recently(self, serial: str, sha256: str) -> bool:
        """Whether the boot accepted this package within ACCEPTED_MARK_S
        (in this process on the monotonic clock; read back, on the wall
        clock, never from the future)."""
        self._refresh()
        key = self._key(serial, sha256)
        entry = self.entries.get(key) or {}
        if not entry.get("accepted"):
            return False
        mark = self.accepted_marks.get(key)
        if mark is not None:
            return self.monotonic() - mark < ACCEPTED_MARK_S
        age = self.clock() - float(entry.get("accepted_at", 0.0))
        return 0.0 <= age < ACCEPTED_MARK_S

    def clear_accepted(self, serial: str, version) -> int:
        """The application of ``serial`` runs ``version``: an accepted mark
        of a package of that version is moot (it installed and starts).
        Returns how many were cleared."""
        want = unit_lock.unit_key(serial)
        if want is None or version is None:
            return 0
        with self._locked():
            cleared = 0
            for key, entry in self.entries.items():
                if key.split(":", 1)[0] == want and entry.get("accepted") \
                        and entry.get("version") == version:
                    entry.pop("accepted", None)
                    entry.pop("accepted_at", None)
                    self.accepted_marks.pop(key, None)
                    cleared += 1
            if cleared:
                self._save()
            return cleared

    def entry(self, serial: str, sha256: str):
        """The stored entry of a pair, or None."""
        self._refresh()
        entry = self.entries.get(self._key(serial, sha256))
        return dict(entry) if entry is not None else None

    def _locked(self):
        """The state lock, with the file read afresh under it."""
        lock = state_lock(os.path.dirname(self.path) if self.path else None)

        @contextlib.contextmanager
        def held():
            with lock:
                if self.path:
                    self._load()
                yield
        return held()

    def _record(self, serial, sha256, kind, reason, stage, accepted=False,
                certain=False, version=None):
        key = self._key(serial, sha256)
        entry = dict(self.entries.get(key) or {})
        failures = int(entry.get("failures", 0)) + 1
        stored = TRANSIENT
        delay = BACKOFF_S[min(failures, len(BACKOFF_S)) - 1]
        if version is not None:
            entry["version"] = version
        if accepted:
            entry["accepted"] = True
            entry["accepted_at"] = self.clock()
            self.accepted_marks[key] = self.monotonic()
        if kind == FINAL:
            refusals = int(entry.get("refusals", 0)) + 1 \
                if entry.get("stage") == stage else 1
            entry.update(refusals=refusals, stage=stage)
            if refusals >= REFUSALS_FINAL or certain:
                stored, delay = FINAL, FINAL_RETRY_S
        now = self.clock()
        entry.update(kind=stored, reason=reason, failures=failures, at=now,
                     next=now + delay)
        self.entries[key] = entry
        self.deadlines[key] = self.monotonic() + delay
        self._save()
        return entry

    def forget(self, serial: str, sha256: str) -> None:
        with self._locked():
            key = self._key(serial, sha256)
            self.deadlines.pop(key, None)
            if self.entries.pop(key, None) is not None:
                self._save()

    def forget_unit(self, serial: str | None = None) -> int:
        """Forget every pair of one unit (application or receiver serial),
        or of all units. Returns how many were forgotten."""
        with self._locked():
            want = unit_lock.unit_key(serial) if serial else None
            gone = [key for key in self.entries
                    if want is None or key.split(":", 1)[0] == want]
            for key in gone:
                del self.entries[key]
                self.deadlines.pop(key, None)
            if gone:
                self._save()
            return len(gone)


def default_memory(environ=None, *, clock=time.time,
                   passwd_home=_passwd_home) -> RejectionMemory:
    directory = state_dir(environ, passwd_home=passwd_home)
    return RejectionMemory(os.path.join(directory, STATE_FILE)
                           if directory else None, clock=clock)


RELAY_RUN_DIR = "/run/cortex-bridge"


def _relay_home(run_dir: str = RELAY_RUN_DIR) -> str | None:
    """The home directory of the user the relay runs as: the owner of its
    run directory (systemd makes it for the service's User=). None when no
    relay has one."""
    try:
        import pwd
        return pwd.getpwuid(os.stat(run_dir).st_uid).pw_dir
    except (ImportError, KeyError, OSError):
        return None


def state_dirs(environ=None, *, passwd_home=_passwd_home,
               service_dir: str = SERVICE_STATE_DIR,
               relay_home=_relay_home) -> list:
    """Every directory a relay may keep its state in, the service's first:
    the command runs without the relay's environment, so it looks in all.
    That includes the relay's user's own state directory: a host upgraded
    in place keeps the relay's state there (no /var/lib/cortex-bridge), and
    under sudo or as another user this process's home is not the relay's
    (H-18, voron350 C-19)."""
    found = []
    home = relay_home() if relay_home else None
    relay_dir = os.path.join(home, ".local", "state", "cortex-bridge") \
        if home and os.path.isabs(home) and home != "/" else None
    for directory in (service_dir, relay_dir,
                      state_dir(environ, passwd_home=passwd_home)):
        if directory and directory not in found:
            found.append(directory)
    return found


# ---- the relay's last served unit ---------------------------------------------

def _served_path(directory: str | None) -> str | None:
    return os.path.join(directory, SERVED_FILE) if directory else None


def _read_served(path: str | None) -> dict:
    """{pattern: {"unit": key, "seen": wall seconds}} from the file."""
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    units = data.get("units") if isinstance(data, dict) else None
    out = {}
    for pattern, value in (units.items() if isinstance(units, dict)
                           else ()):
        if isinstance(value, str):          # a file before "seen" was kept
            value = {"unit": value, "seen": None}
        if not isinstance(value, dict) or \
                not unit_lock.unit_key(str(value.get("unit"))):
            continue
        seen = value.get("seen")
        out[str(pattern)] = {"unit": str(value["unit"]),
                             "seen": float(seen) if isinstance(
                                 seen, (int, float)) else None}
    return out


def _fresh(entry: dict, now: float) -> bool:
    """Seen within SERVED_EXPIRY_S. An entry with no time, or one dated in
    the future (the clock went back), counts as seen now."""
    seen = entry.get("seen")
    return seen is None or seen > now or now - seen < SERVED_EXPIRY_S


def _write_served(path: str, units: dict) -> None:
    _atomic_write(path, json.dumps({"schema": STATE_SCHEMA, "units": units},
                                   indent=1, sort_keys=True)
                  .encode("utf-8") + b"\n")


def served_exists(directory: str | None) -> bool:
    path = _served_path(directory)
    return bool(path) and os.path.exists(path)


def load_served(directory: str | None, pattern: str, *,
                clock=None) -> str | None:
    """The unit a relay serving ``pattern`` last served, unless it was last
    seen more than SERVED_EXPIRY_S ago; else None."""
    entry = _read_served(_served_path(directory)).get(pattern or "")
    return entry["unit"] if entry and _fresh(entry, (clock or time.time)()) \
        else None


def save_served(directory: str | None, pattern: str, key: str, *,
                clock=None) -> bool:
    """Note ``key`` as the unit the relay serving ``pattern`` serves, seen
    now (one entry per pattern: several relays may share the directory).
    The file is left alone while it already names that unit, seen less than
    SERVED_REFRESH_S ago: a bridge that reconnects every few seconds must
    not write the card thousands of times a day. True when it is on disk."""
    clock = clock or time.time
    path = _served_path(directory)
    if not path or not unit_lock.unit_key(key):
        return False
    stored = _read_served(path).get(pattern or "")
    if stored and stored["unit"] == key and stored["seen"] is not None:
        age = clock() - stored["seen"]
        if -CLOCK_SLACK_S <= age < SERVED_REFRESH_S:
            return True
    try:
        with state_lock(directory):
            units = _read_served(path)
            units[pattern or ""] = {"unit": key, "seen": clock()}
            _write_served(path, units)
    except OSError:
        return False
    return True


def forget_served(directory: str | None, serial: str | None = None) -> int:
    """Forget which unit each relay served (only ``serial``'s entries when
    given). Returns how many were forgotten."""
    path = _served_path(directory)
    if not path or not os.path.exists(path):
        return 0
    want = unit_lock.unit_key(serial) if serial else None
    with state_lock(directory):
        units = _read_served(path)
        kept = {pattern: entry for pattern, entry in units.items()
                if want is not None and entry["unit"] != want}
        if len(kept) != len(units):
            _write_served(path, kept)
    return len(units) - len(kept)


def known_units(directories, *, clock=None) -> set:
    """Every unit a relay on this computer served and saw within
    SERVED_EXPIRY_S (any pattern)."""
    keys = set()
    now = (clock or time.time)()
    for directory in directories:
        keys.update(entry["unit"] for entry in
                    _read_served(_served_path(directory)).values()
                    if _fresh(entry, now))
    return keys


def receiver_matches(pattern: str, receiver_serial: str) -> bool:
    """Whether a receiver's serial (the first ten of the application's twelve
    hex digits) can belong to an application serial matching ``pattern``
    (the relay's --serial, for example "CB*" or "CBD9*")."""
    key = unit_lock.unit_key(receiver_serial)
    if key is None:
        return False
    if not pattern:
        return True
    return any(fnmatch.fnmatchcase("CB%s%02X" % (key, last), pattern)
               for last in range(256))


# ---- final or transient -------------------------------------------------------

def classify(error, updater) -> tuple:
    """(FINAL or TRANSIENT, reason code) for an exception from
    ``updater.update_bridge``. The boot does not say why it refused over
    USB: a refusal of the package (what ``ReceiverRejected`` reports when it
    did not stop part-way through writing, and the host's own refusals) is
    FINAL, which ``RejectionMemory.record`` turns final only once it
    repeats; everything else (a cut transfer, a timeout, a port error, a
    receiver that left) is TRANSIENT."""
    if isinstance(error, updater.PackageRefused):
        return FINAL, error.reason_code or "package"
    if isinstance(error, updater.ReceiverRejected):
        if updater._turned_down_while_writing(error):
            return TRANSIENT, "turned-down-while-writing"
        return FINAL, error.reason_code or "refused"
    if isinstance(error, updater.UpdateError):
        return TRANSIENT, error.reason_code or \
            error.__class__.__name__.lower()
    return TRANSIENT, "io"


def refusal_stage(error) -> str:
    """Where a refusal stopped, to tell repeated refusals from glitches at
    different points: the updater's ``stopped_at`` or reason code."""
    return str(getattr(error, "stopped_at", "") or
               getattr(error, "reason_code", "") or "")


# ---- update --wait ------------------------------------------------------------

class WaitResult(object):
    """How ``wait_and_update`` ended: ``report`` on an install, else
    ``error`` (an UpdateError) or ``timed_out``; ``unverified`` when the
    boot accepted the package and the application runs again but its
    version could not be read (it was not interrupted to find out)."""

    def __init__(self, report=None, error=None, timed_out=False,
                 touched=False, held_open=0, unverified=False):
        self.report = report
        self.error = error
        self.timed_out = timed_out
        self.touched = touched
        self.held_open = held_open
        self.unverified = unverified


def _unit_of(bridges, key):
    """(application, receiver) of the unit ``key`` in a snapshot."""
    application = receiver = None
    for bridge in bridges:
        if unit_lock.unit_key(bridge.serial_number) != key:
            continue
        if bridge.state == "application" and application is None:
            application = bridge
        elif bridge.state == "receiver" and receiver is None:
            receiver = bridge
    return application, receiver


def _pick_unit(bridges, serial_number, known=()):
    """The key of the unit to wait for, or None while it cannot be told.
    Without ``serial_number`` it must be the only one known: attached now,
    or ``known`` (the units a relay here served). A second bridge may be
    the broken one, out of sight between its receiver's windows."""
    if serial_number:
        return unit_lock.unit_key(serial_number)
    keys = {unit_lock.unit_key(bridge.serial_number) for bridge in bridges
            if bridge.state in ("application", "receiver")}
    keys.update(known)
    keys.discard(None)
    if len(keys) == 1:
        return keys.pop()
    if len(keys) > 1:
        raise _Ambiguous(sorted(keys))
    return None


class _Ambiguous(Exception):
    pass


def wait_and_update(data: bytes, *, updater, serial_number: str | None = None,
                    wait_s: float = WAIT_DEFAULT_S, serial_module=None,
                    sysfs_root=None, clock=time.monotonic, sleep=time.sleep,
                    say=print, progress=None, lock_factory=None,
                    install=None, poll_s: float = WAIT_POLL_S,
                    known=(), version_of=None) -> WaitResult:
    """``update --wait``: wait up to ``wait_s`` seconds for the unit's
    update receiver and install ``data`` the moment it appears.

    The unit is ``serial_number`` (application or receiver serial), else the
    only bridge known (attached, or in ``known``: the units a relay here
    served); with none known it is the first one to appear, and with more
    than one ``serial_number`` is needed. Its lock is held from the moment
    the unit is known until this returns, so the relay keeps off the port
    meanwhile.

    With the application there it is touched once (asked to enter update
    mode); when that is refused or no receiver follows, one handle on its
    port is kept open with DTR high and nothing is sent, so firmware 60 offers
    its receiver within 5 minutes. If the port vanishes, the handle is
    opened again once it is back. The touch is repeated only after an install
    that did not finish.

    After an install the boot accepted and the bridge came back in update
    mode, a running application is asked its version before anything else
    (``version_of(device)``, bridge_info by default): the package's version
    means it installed and starts, which ends the wait. Only a refusal of
    the same package in its version check with the bridge back in update
    mode means it is installed but does not start (InstalledNotStarting).
    ``install`` is ``updater.update_bridge_with_retry`` unless given
    (tests)."""
    module = updater._serial_module(serial_module)
    errors = updater._serial_errors(module)
    install = install or updater.update_bridge_with_retry
    lock_factory = lock_factory or (lambda key: unit_lock.UnitLock(key))
    deadline = clock() + max(0.0, wait_s)
    result = WaitResult()
    key = None
    lock = None
    held = None              # the silent handle on the application's port
    held_device = None
    touched = False
    told_replug = False
    # This receiver accepted the package and came back in update mode: a
    # refusal before writing then means the package is installed and the
    # new firmware does not start.
    accepted_back = False
    # How the last accepted install ended: "update-mode" (back in update
    # mode) or "not-back" (nothing on USB since); None before any, and again
    # once a later attempt starts writing (the bridge then holds that one).
    installed_how = None
    accepted_error = None    # that install's own error (its words)
    # The error of the last attempt that reached the update receiver (what
    # a wait that ends without a result reports), None before any.
    last_attempt = None
    # Since then, per appearance of the application: how often its version
    # was read, when it may be read again, and whether it was another one.
    version_reads = 0
    next_read_at = 0.0
    running_differs = False
    try:
        version = updater.inspect_package(data).get("version")
    except updater.UpdateError:
        version = None

    if version_of is None:
        def version_of(device):
            from cortex_bridge import bridge_info
            try:
                firmware = bridge_info.query_direct(device)
            except Exception:  # noqa: BLE001 - unknown then
                return None
            if firmware and firmware.get("state") == "known":
                return firmware.get("version")
            return None

    def read_running(application):
        """After an accepted install, the running application's version:
        "same" (the install is done; fills ``result``), "different", or
        "unknown" (no application, or no answer)."""
        if application is None or version is None:
            return "unknown"
        running = version_of(application.device)
        if running is None:
            return "unknown"
        if running != version:
            return "different"
        result.report = {
            "result": "installed", "version": version,
            "serial_number": application.serial_number,
            "device": application.device,
            "notes": ["the bridge came back in update mode once after the "
                      "install, then started version %s" % version]}
        return "same"

    def application_now():
        found = updater._try_find(module, sysfs_root)
        return _unit_of(found, key)[0] if found is not None else None

    def keep_waiting(outcome):
        """What to say after an install that did not end the wait."""
        what = "firmware version %s" % version if version is not None \
            else "the firmware"
        if isinstance(outcome, updater.BridgeNotFound) and \
                outcome.reason_code == "did-not-return":
            say("%s was installed, but the bridge has not come back on USB. "
                "Still waiting: unplugging its USB cable and plugging it back "
                "in brings back its update mode within 10 minutes."
                % (what[:1].upper() + what[1:]))
        elif isinstance(outcome, updater.TransferInterrupted) and \
                outcome.reason_code == "not-finished":
            say("The bridge accepted %s and came back in update mode: either "
                "the install did not finish, or the new firmware does not "
                "start. Still waiting." % what)
        else:
            say("The install did not finish (%s); waiting for the bridge "
                "again." % outcome)

    def let_go():
        nonlocal held, held_device
        if held is not None:
            try:
                held.close()
            except Exception:  # noqa: BLE001 - the device may be gone
                pass
        held = None
        held_device = None

    def watched(phase, done, total):
        nonlocal installed_how
        if phase == "writing":
            installed_how = None    # an earlier install is being overwritten
        if progress is not None:
            progress(phase, done, total)

    def run_install(serial):
        """The error to keep waiting after; True when ``result`` is final."""
        nonlocal accepted_back, installed_how, last_attempt, accepted_error
        try:
            result.report = install(
                data, serial_number=serial, serial_module=module,
                progress=watched, clock=clock, sleep=sleep,
                sysfs_root=sysfs_root)
            return True
        except updater.UpdateError as error:
            if not isinstance(error, updater.UpdateModeRefused) and \
                    error.reason_code != "port-in-use":
                last_attempt = error
            if (error.report or {}).get("passes", 0) >= 2:
                # It reached the write pass (a cut on its first reply comes
                # before "writing" is reported): the earlier image may be
                # gone. An accepted attempt marks itself again below.
                installed_how = None
            if installed_how == "not-back" and \
                    isinstance(error, updater.ReceiverRejected) and \
                    (error.report or {}).get("passes") == 1 and \
                    error.post_state not in (updater.STATE_APPLICATION,
                                             updater.STATE_RECEIVER):
                # The install that never came back on USB, offered again
                # (a replug): refused in its version check, and nothing on
                # USB after it either. It is installed; only newer firmware
                # helps.
                result.error = updater.InstalledNotStarting(
                    "the bridge already holds %s, installed during this "
                    "wait: it refused the same package again and does not "
                    "come back on USB running it. Newer firmware is needed. "
                    "Unplug its USB cable and plug it back in: it then "
                    "offers its update receiver within 10 minutes"
                    % ("version %s" % version if version is not None
                       else "the package"), error.report,
                    reason_code="not-back")
                return True
            if accepted_back:
                installed = updater.installed_not_starting(error, version)
                if installed is not None:
                    result.error = installed
                    return True
                if isinstance(error, updater.ReceiverRejected) and \
                        error.post_state == updater.STATE_APPLICATION:
                    seen = read_running(application_now())
                    if seen == "same":
                        return True   # refused because it runs it now
                    if seen == "unknown":
                        return error  # read again at the next polls
            if isinstance(error, updater.TransferInterrupted) and \
                    error.reason_code == "not-finished":
                accepted_back = True
                installed_how, accepted_error = "update-mode", error
            elif isinstance(error, updater.BridgeNotFound) and \
                    error.reason_code == "did-not-return":
                # Accepted and written, and nothing came back on USB (new
                # firmware without a port, or one that does not start).
                accepted_back = True
                installed_how, accepted_error = "not-back", error
            kind, _reason = classify(error, updater)
            if kind == FINAL or isinstance(error, updater.BridgeFault):
                result.error = error
                return True
            return error

    try:
        while True:
            bridges = updater._try_find(module, sysfs_root)
            if bridges is not None:
                if key is None:
                    try:
                        key = _pick_unit(bridges, serial_number, known)
                    except _Ambiguous as many:
                        result.error = updater.BridgeAmbiguous(
                            "%d Cortex Bridges are known on this computer "
                            "(%s); pass --serial with the serial number of "
                            "the one to update"
                            % (len(many.args[0]), ", ".join(many.args[0])))
                        return result
                    if key is not None:
                        say("Waiting for bridge %s." % key)
                if key is not None and lock is None:
                    lock = lock_factory(key)
                    # The relay looks at the lock twice a second, holding it
                    # for an instant: only a lock still held after a quarter
                    # of a second is another update.
                    if not lock.acquire(timeout=LOCK_PROBE_S):
                        say("Another update is running on this bridge (the "
                            "relay installing, or another cortex-bridge.py "
                            "update); waiting for it to finish.")
                        if not lock.acquire(timeout=max(
                                0.0, deadline - clock())):
                            result.error = updater.UpdateError(
                                "another update kept this bridge for the "
                                "whole wait; try again when it has finished",
                                reason_code="locked")
                            return result
                    if lock.degraded:
                        say("Note: the bridge's update lock is not available "
                            "(%s); stop the relay if it competes for the "
                            "bridge." % lock.problem)
                application, receiver = _unit_of(bridges, key) \
                    if key is not None else (None, None)
                if receiver is not None:
                    let_go()
                    version_reads, next_read_at = 0, 0.0
                    running_differs = False
                    say("The bridge's update receiver is here; installing.")
                    outcome = run_install(receiver.serial_number)
                    if outcome is True:
                        return result
                    keep_waiting(outcome)
                    touched = False
                elif application is not None:
                    # After an accepted install a running bridge is never
                    # interrupted on a guess: it is touched only when it
                    # reads as another version.
                    hands_off = accepted_back and not running_differs
                    if hands_off and clock() >= next_read_at:
                        seen = read_running(application)
                        version_reads += 1
                        next_read_at = clock() + VERSION_READ_INTERVAL_S
                        if seen == "same":
                            let_go()
                            return result   # installed, and it starts
                        if seen == "different":
                            running_differs = True
                            hands_off = False
                        elif version_reads >= VERSION_READ_TRIES:
                            let_go()
                            result.unverified = True
                            return result
                    if not hands_off:
                        if held is not None and \
                                held_device != application.device:
                            let_go()        # it came back on another port
                        if not touched and held is None:
                            touched = result.touched = True
                            say("Asking the bridge to enter update mode.")
                            outcome = run_install(application.serial_number)
                            if outcome is True:
                                return result
                            if outcome.reason_code == "port-in-use":
                                touched = False  # the relay lets go soon
                            elif accepted_back:
                                touched = False  # read its version first
                                keep_waiting(outcome)
                            else:
                                say("The bridge did not enter update mode "
                                    "(%s). Keeping its port open without "
                                    "sending anything: firmware 60 or later "
                                    "then offers its update receiver within "
                                    "5 minutes (up to an hour while an AMS "
                                    "dryer runs: stop the dryer to have it "
                                    "offer sooner)."
                                    % (outcome.reason_code or outcome))
                                if not told_replug:
                                    told_replug = True
                                    say(REPLUG_TEXT)
                        elif held is None:
                            try:
                                held = updater.raw_first(
                                    module.Serial,
                                    updater._serial_error_class(module),
                                    flush=True)(application.device, 115200,
                                                timeout=0.25)
                                held_device = application.device
                                result.held_open += 1
                            except errors:
                                held = None     # busy for a moment: next poll
                else:
                    let_go()                # the port vanished, if it was open
                    version_reads, next_read_at = 0, 0.0
                    running_differs = False
                    if not told_replug:
                        told_replug = True
                        say("Waiting for the bridge on USB.")
                        say(REPLUG_TEXT)
            if clock() >= deadline:
                if installed_how == "not-back":
                    # Installed, and nothing came back on USB since: not
                    # "nothing happened". (An application that does appear
                    # ends the wait before this, installed or unverified.)
                    result.error = updater.InstalledNotStarting(
                        "the bridge accepted and installed %s during the "
                        "wait, but did not come back on USB running it. "
                        "Unplug its USB cable and plug it back in: it then "
                        "offers its update receiver within 10 minutes"
                        % ("version %s" % version if version is not None
                           else "the package"), reason_code="not-back")
                    return result
                if installed_how == "update-mode":
                    # Back in update mode after an accepted install, and no
                    # attempt wrote since: either the install did not finish
                    # or the firmware does not start, as it said then.
                    result.error = accepted_error
                    return result
                if last_attempt is not None:
                    # The last attempt that reached the receiver ended as it
                    # did (a cut transfer, a half-written image): said so.
                    result.error = last_attempt
                    return result
                result.timed_out = True
                return result
            sleep(poll_s)
    finally:
        let_go()
        if lock is not None:
            lock.release()


__all__ = ["BACKOFF_S", "FINAL", "FINAL_RETRY_S", "REFUSALS_FINAL",
           "REPLUG_TEXT", "RejectionMemory", "TRANSIENT", "WaitResult",
           "classify", "default_memory", "forget_served", "known_units",
           "load_served", "receiver_matches", "remove_stale_temporaries",
           "save_served", "served_exists",
           "state_dir", "state_dirs", "state_lock", "wait_and_update"]
