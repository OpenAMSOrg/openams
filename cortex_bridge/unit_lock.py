# SPDX-License-Identifier: MIT
"""One lock per Cortex Bridge, shared by the relay and the command line.

Only one program may talk to a bridge's update receiver at a time: a second
sender cuts the receiver's 30 s window short or makes the boot reject and
reset. The command's ``update`` and
``update --wait`` hold this lock for their whole run when they reach the
bridge themselves; the relay holds it only while it installs, and while
anyone else holds it the relay keeps off the bridge's port.

The lock is ``flock`` on ``/run/lock/cortex-bridge/unit-<id>.lock``, where
``<id>`` is the canonical unit ID: the receiver's serial number (the first ten
hex digits of the chip's ID). The application shows the same ten digits in
its serial ("CB" + 12 hex digits), so the lock is the same whichever of the
two is visible.

Several users take it: the relay's service user, the normal user, and root
through sudo. ``/run/lock`` is a sticky, world-writable directory, and with
``fs.protected_regular`` an ``open(O_CREAT)`` of a file that another user
created there fails with EACCES even though the file is readable. So a lock
file is never opened with O_CREAT once it exists: an existing file is opened
read-only (``flock`` needs nothing more), and a missing one is created with
O_CREAT|O_EXCL, which only ever creates. The installer makes the directory
(``d /run/lock/cortex-bridge 2775 root dialout``, tmpfiles); without it the
first user to need it makes it world-writable and sticky. Lock files are
never removed, so two holders can never lock two different files.

A lock that cannot be opened at all (no /run/lock, a read-only system) is
reported as ``degraded``: the caller then goes on without it, as every
OpenAMS before this one did.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import stat
import time

LOCK_DIR = "/run/lock/cortex-bridge"
LOCK_DIR_ENV = "CORTEX_BRIDGE_LOCK_DIR"
UNKNOWN_UNIT = "unknown"

_APP_SERIAL = re.compile(r"^CB([0-9A-F]{12})$")
_RECEIVER_SERIAL = re.compile(r"^[0-9A-F]{10}$")


def unit_key(serial_number: str | None) -> str | None:
    """The canonical unit ID for an application serial ("CB" + 12 hex
    digits) or a receiver serial (10 hex digits): those ten digits,
    upper-case. None for anything else."""
    text = (serial_number or "").strip().upper()
    match = _APP_SERIAL.match(text)
    if match:
        return match.group(1)[:10]
    if _RECEIVER_SERIAL.match(text):
        return text
    return None


def lock_dir() -> str:
    return os.environ.get(LOCK_DIR_ENV) or LOCK_DIR


def lock_path(key: str | None, directory: str | None = None) -> str:
    return os.path.join(directory or lock_dir(),
                        "unit-%s.lock" % (key or UNKNOWN_UNIT))


def _ensure_dir(directory: str) -> None:
    try:
        os.mkdir(directory, 0o1777)
    except FileExistsError:
        return
    # mkdir honours the umask: make it usable by every user explicitly.
    os.chmod(directory, 0o1777)


def _open_lock_file(path: str) -> int:
    """A read-only descriptor on ``path``, created if missing, never with
    O_CREAT on a file that exists (see the module docstring)."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | \
        getattr(os, "O_NOFOLLOW", 0)
    while True:
        try:
            descriptor = os.open(path, flags)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                os.close(descriptor)
                raise OSError(errno.EINVAL, "not a regular file", path)
            return descriptor
        try:
            descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue            # another user made it meanwhile: open it
        try:
            os.fchmod(descriptor, 0o644)     # readable by every user
        except OSError:
            pass
        return descriptor


class UnitLock(object):
    """The lock of one unit. ``acquire`` takes it; ``held_elsewhere`` asks
    whether another process holds it without keeping it. Not reentrant."""

    def __init__(self, key: str | None, *, directory: str | None = None,
                 clock=time.monotonic, sleep=time.sleep):
        self.key = key or UNKNOWN_UNIT
        self.directory = directory or lock_dir()
        self.path = lock_path(self.key, self.directory)
        self.clock = clock
        self.sleep = sleep
        self.held = False
        self.degraded = False
        self.problem = ""
        self._descriptor = None

    def _descriptor_or_none(self):
        if self._descriptor is not None:
            return self._descriptor
        try:
            _ensure_dir(self.directory)
            self._descriptor = _open_lock_file(self.path)
        except OSError as error:
            self.degraded = True
            self.problem = "%s: %s" % (self.path, error.strerror or error)
            return None
        self.degraded = False
        self.problem = ""
        return self._descriptor

    def _try(self) -> bool:
        descriptor = self._descriptor_or_none()
        if descriptor is None:
            return True                      # degraded: go on without it
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                return False
            raise
        return True

    def acquire(self, timeout: float = 0.0, poll: float = 0.05) -> bool:
        """Take the lock, waiting up to ``timeout`` seconds. True when it is
        held (or ``degraded``: no lock could be opened)."""
        if self.held:
            return True
        deadline = self.clock() + max(0.0, timeout)
        while True:
            if self._try():
                self.held = True
                return True
            if self.clock() >= deadline:
                return False
            self.sleep(poll)

    def release(self) -> None:
        if self._descriptor is not None:
            try:
                fcntl.flock(self._descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._descriptor)
            except OSError:
                pass
            self._descriptor = None
        self.held = False

    def held_elsewhere(self) -> bool:
        """Whether another process holds the lock now. This process takes it
        for an instant to find out and lets it go again (the other side
        waits for it with ``acquire(timeout)``)."""
        if self.held:
            return False
        if not self._try():
            return True
        if self._descriptor is not None:
            fcntl.flock(self._descriptor, fcntl.LOCK_UN)
        return False

    def close(self) -> None:
        self.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def holder_pid(path: str, *, locks_file: str = "/proc/locks"):
    """The process holding a flock on ``path``, from /proc/locks (Linux),
    or None when it cannot be told."""
    try:
        info = os.stat(path)
        with open(locks_file, "r") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    wanted = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
    for line in lines:
        fields = line.split()
        # "1: FLOCK  ADVISORY  WRITE 12345 08:02:131074 0 EOF"; a waiter's
        # line has "->" after the number.
        if len(fields) < 6 or "->" in fields[1] or fields[1] != "FLOCK":
            continue
        try:
            major, minor, inode = fields[5].split(":")
            where = (int(major, 16), int(minor, 16), int(inode))
            pid = int(fields[4])
        except ValueError:
            continue
        if where == wanted:
            return pid
    return None


__all__ = ["LOCK_DIR", "LOCK_DIR_ENV", "UnitLock", "holder_pid", "lock_dir",
           "lock_path", "unit_key"]
