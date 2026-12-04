# SPDX-License-Identifier: MIT
"""Bridge 60 recovery on the host: the unit lock, the rejection memory, the
relay's install on an unrequested update receiver, `update --wait`, and an
older host meeting bridge 60.

The update tests use the simulated bridge of test_cortex_bridge_updater: a
fake serial module, a sysfs tree and a clock that moves only when the code
under test sleeps. Two-process lock tests run a second Python process. The
test with two real users runs only with OPENAMS_TWO_USER_LOCK_TEST=1 and a
sudo that needs no password.
"""

from __future__ import annotations

import ast
import errno
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _path in (str(ROOT), str(ROOT / "test")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

_SCRATCH = tempfile.mkdtemp(prefix="cortex-bridge-rescue-test-")
os.environ["CORTEX_BRIDGE_LOCK_DIR"] = os.path.join(_SCRATCH, "lock")
os.environ["STATE_DIRECTORY"] = os.path.join(_SCRATCH, "state")

from cortex_bridge import relay, rescue, unit_lock  # noqa: E402
from cortex_bridge import updater as real_updater  # noqa: E402
import test_cortex_bridge_updater as sim  # noqa: E402

APP = "CB0123456789AB"
RECEIVER = "0123456789"
KEY = "0123456789"


def comport(device, pid, serial, manufacturer="SiForge",
            product="Cortex Bridge"):
    return types.SimpleNamespace(device=device, vid=0x1A86, pid=pid,
                                 serial_number=serial,
                                 manufacturer=manufacturer, product=product)


def app_port(serial=APP, device="/dev/ttyACM0"):
    return comport(device, 0xFE11, serial)


def receiver_port(serial=RECEIVER, device="/dev/ttyACM1"):
    return comport(device, 0xFE10, serial, product="Cortex Updater")


class Ports(object):
    """A list_ports whose ports a test changes."""

    def __init__(self, *ports):
        self.ports = list(ports)

    def comports(self):
        return list(self.ports)


class TempDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cortex-bridge-rescue-")
        self.addCleanup(shutil.rmtree, self.dir, True)


# ---- the canonical unit ID ---------------------------------------------------

class UnitKeyTests(unittest.TestCase):
    def test_application_and_receiver_give_the_same_key(self):
        self.assertEqual(unit_lock.unit_key(APP), KEY)
        self.assertEqual(unit_lock.unit_key(RECEIVER), KEY)
        self.assertEqual(unit_lock.unit_key("cb0123456789ab"), KEY)
        self.assertEqual(unit_lock.unit_key(" 0123456789 "), KEY)
        self.assertEqual(unit_lock.lock_path(unit_lock.unit_key(APP)),
                         unit_lock.lock_path(unit_lock.unit_key(RECEIVER)))

    def test_anything_else_has_none(self):
        for serial in (None, "", "CB0123", "F-BOARD-01", "XY0123456789AB",
                       "0123456789AB", "012345678"):
            self.assertIsNone(unit_lock.unit_key(serial), serial)
        self.assertTrue(unit_lock.lock_path(None).endswith(
            "unit-unknown.lock"))


# ---- the lock -----------------------------------------------------------------

HOLDER = r"""
import sys
sys.path.insert(0, sys.argv[1])
from cortex_bridge import unit_lock
lock = unit_lock.UnitLock(unit_lock.unit_key(sys.argv[2]),
                          directory=sys.argv[3])
if not lock.acquire(timeout=5):
    print("busy", flush=True)
    sys.exit(1)
print("held", flush=True)
sys.stdin.read()          # until the test closes stdin
"""


def hold_in_child(serial, directory, user=None, root=ROOT):
    command = [sys.executable, "-c", HOLDER, str(root), serial, directory]
    if user is not None:
        command = ["sudo", "-n", "-u", user] + command
    child = subprocess.Popen(command, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    line = child.stdout.readline().strip()
    return child, line


class UnitLockTests(TempDir):
    def lock(self, serial=APP, **kw):
        lock = unit_lock.UnitLock(unit_lock.unit_key(serial),
                                  directory=self.dir, **kw)
        self.addCleanup(lock.release)
        return lock

    def test_a_second_process_holding_it_keeps_this_one_out(self):
        # The child keys it by the application's serial, this process by
        # the receiver's: one lock.
        child, line = hold_in_child(APP, self.dir)
        self.addCleanup(child.kill)
        self.assertEqual(line, "held")
        mine = self.lock(RECEIVER)
        self.assertTrue(mine.held_elsewhere())
        self.assertFalse(mine.acquire(timeout=0.2))
        self.assertFalse(mine.held)
        child.stdin.close()
        self.assertEqual(child.wait(5), 0)
        self.assertFalse(mine.held_elsewhere())
        self.assertTrue(mine.acquire(timeout=2))
        # Now the other way round.
        other, line = hold_in_child(RECEIVER, self.dir)
        self.addCleanup(other.kill)
        self.assertEqual(line, "busy")
        other.wait(10)

    def test_the_holders_process_is_found(self):
        child, line = hold_in_child(APP, self.dir)
        self.addCleanup(child.kill)
        self.assertEqual(line, "held")
        path = unit_lock.lock_path(KEY, self.dir)
        self.assertEqual(unit_lock.holder_pid(path), child.pid)
        child.stdin.close()
        child.wait(5)
        self.assertIsNone(unit_lock.holder_pid(path))
        # A waiter's line ("->") is not the holder.
        info = os.stat(path)
        where = "%02x:%02x:%d" % (os.major(info.st_dev), os.minor(info.st_dev),
                                  info.st_ino)
        locks = os.path.join(self.dir, "locks")
        Path(locks).write_text(
            "1: FLOCK  ADVISORY  WRITE 4242 %s 0 EOF\n"
            "1: -> FLOCK  ADVISORY  WRITE 4343 %s 0 EOF\n" % (where, where))
        self.assertEqual(unit_lock.holder_pid(path, locks_file=locks), 4242)
        self.assertIsNone(unit_lock.holder_pid(path, locks_file=os.path.join(
            self.dir, "absent")))

    def test_held_elsewhere_does_not_keep_it(self):
        probe = self.lock()
        self.assertFalse(probe.held_elsewhere())
        child, line = hold_in_child(APP, self.dir)
        self.addCleanup(child.kill)
        self.assertEqual(line, "held", "the probe let it go again")
        child.stdin.close()
        child.wait(5)

    def test_two_handles_in_one_process_exclude_each_other(self):
        first, second = self.lock(), self.lock(RECEIVER)
        self.assertTrue(first.acquire())
        self.assertTrue(second.held_elsewhere())
        first.release()
        self.assertTrue(second.acquire())

    def test_an_existing_file_is_never_opened_with_o_creat(self):
        # fs.protected_regular: O_CREAT on a file another user created in a
        # sticky directory fails with EACCES. Emulated here for every file.
        path = unit_lock.lock_path(KEY, self.dir)
        Path(path).write_text("")
        real_open = os.open

        def protected(target, flags, *args):
            if flags & os.O_CREAT and os.path.exists(target):
                raise PermissionError(errno.EACCES, "protected_regular",
                                      target)
            return real_open(target, flags, *args)

        with mock.patch.object(unit_lock.os, "open", protected):
            lock = self.lock()
            self.assertTrue(lock.acquire())
            self.assertFalse(lock.degraded)

    def test_a_file_created_meanwhile_is_opened_not_created(self):
        path = unit_lock.lock_path(KEY, self.dir)
        real_open = os.open
        calls = []

        def racing(target, flags, *args):
            calls.append(bool(flags & os.O_CREAT))
            if target == path and flags & os.O_CREAT and len(calls) == 2:
                Path(path).write_text("")       # another user won the race
            return real_open(target, flags, *args)

        with mock.patch.object(unit_lock.os, "open", racing):
            lock = self.lock()
            self.assertTrue(lock.acquire())
        self.assertEqual(calls, [False, True, False])

    def test_the_directory_is_made_for_every_user_and_files_stay(self):
        directory = os.path.join(self.dir, "made")
        lock = unit_lock.UnitLock(KEY, directory=directory)
        self.assertTrue(lock.acquire())
        lock.release()
        self.assertEqual(os.stat(directory).st_mode & 0o7777, 0o1777)
        self.assertTrue(os.path.exists(lock.path), "lock files are never "
                        "removed")
        self.assertEqual(os.stat(lock.path).st_mode & 0o777, 0o644)

    def test_no_usable_directory_degrades_to_no_lock(self):
        blocker = os.path.join(self.dir, "file")
        Path(blocker).write_text("")
        lock = unit_lock.UnitLock(KEY, directory=blocker)
        self.assertTrue(lock.acquire())
        self.assertTrue(lock.degraded)
        self.assertIn(blocker, lock.problem)
        self.assertFalse(lock.held_elsewhere())

    @unittest.skipUnless(os.environ.get("OPENAMS_TWO_USER_LOCK_TEST") == "1",
                         "set OPENAMS_TWO_USER_LOCK_TEST=1 (needs sudo -n)")
    def test_two_real_users_share_it(self):
        # A sticky, world-writable directory as /run/lock is, readable by
        # the other user; fs.protected_regular applies to it.
        # The other user cannot read this checkout: the module goes to a
        # directory everyone can read.
        code = tempfile.mkdtemp(prefix="cortex-bridge-code-", dir="/tmp")
        self.addCleanup(shutil.rmtree, code, True)
        os.makedirs(os.path.join(code, "cortex_bridge"))
        Path(code, "cortex_bridge", "__init__.py").write_text("")
        shutil.copy(ROOT / "cortex_bridge" / "unit_lock.py",
                    os.path.join(code, "cortex_bridge"))
        for folder, _dirs, files in os.walk(code):
            os.chmod(folder, 0o755)
            for name in files:
                os.chmod(os.path.join(folder, name), 0o644)
        # Owned by root, sticky and world-writable, as /run/lock is.
        shared = tempfile.mktemp(prefix="cortex-bridge-two-users-",
                                 dir="/tmp")
        subprocess.check_call(["sudo", "-n", "install", "-d", "-m", "1777",
                               "-o", "root", "-g", "root", shared])
        self.addCleanup(subprocess.call, ["sudo", "-n", "rm", "-rf", shared])
        for first, second in ((None, "nobody"), ("nobody", None),
                              ("root", "nobody")):
            child, line = hold_in_child(APP, shared, user=first, root=code)
            self.assertEqual(line, "held", (first, second))
            other, line = hold_in_child(RECEIVER, shared, user=second,
                                        root=code)
            self.assertEqual(line, "busy", (first, second))
            other.wait(10)
            child.stdin.close()
            child.wait(5)
            other, line = hold_in_child(RECEIVER, shared, user=second,
                                        root=code)
            self.assertEqual(line, "held", (first, second))
            other.stdin.close()
            other.wait(5)
        # The naive way fails here: O_CREAT on a lock file another user
        # made in a sticky directory (fs.protected_regular).
        protected = Path("/proc/sys/fs/protected_regular")
        if protected.exists() and protected.read_text().strip() != "0":
            owned = os.listdir(shared)
            self.assertTrue(owned)
            path = os.path.join(shared, owned[0])
            mine = os.stat(path).st_uid == os.getuid()
            probe = subprocess.run(
                ["sudo", "-n", "-u", "nobody", sys.executable, "-c",
                 "import os, sys; os.open(sys.argv[1], os.O_RDONLY | "
                 "os.O_CREAT)", path] if mine else
                [sys.executable, "-c", "import os, sys; os.open(sys.argv[1], "
                 "os.O_RDONLY | os.O_CREAT)", path],
                capture_output=True, text=True)
            self.assertNotEqual(probe.returncode, 0)
            self.assertIn("PermissionError", probe.stderr)


# ---- the rejection memory ------------------------------------------------------

class WallClock(object):
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class RejectionMemoryTests(TempDir):
    def memory(self, clock=None, monotonic=None):
        clock = clock or WallClock()
        return rescue.RejectionMemory(os.path.join(self.dir, "state",
                                                   rescue.STATE_FILE),
                                      clock=clock,
                                      monotonic=monotonic or clock)

    def refuse(self, memory, stage="after the header", serial=RECEIVER,
               sha="aa"):
        return memory.record(serial, sha, rescue.FINAL, "refused", stage)

    def test_a_refusal_is_final_only_on_the_third_at_one_stage(self):
        clock = WallClock()
        memory = self.memory(clock)
        for count, wait in ((1, 30), (2, 60)):
            entry = self.refuse(memory)
            self.assertEqual((entry["kind"], entry["refusals"]),
                             (rescue.TRANSIENT, count))
            kind, left = memory.verdict(RECEIVER, "aa")
            self.assertEqual((kind, left), (rescue.TRANSIENT, wait))
            clock.now += left
        entry = self.refuse(memory)
        self.assertEqual((entry["kind"], entry["refusals"]), (rescue.FINAL, 3))
        again = self.memory(clock)                  # read back from disk
        kind, entry = again.verdict(RECEIVER.lower(), "AA")
        self.assertEqual(kind, rescue.FINAL)
        self.assertEqual(entry["reason"], "refused")
        self.assertIsNone(again.verdict(RECEIVER, "bb"))
        self.assertIsNone(again.verdict("9876543210", "aa"))

    def test_refusals_at_different_stages_are_glitches(self):
        memory = self.memory()
        for stage in ("after the header", "while authenticating",
                      "after the header", "while authenticating"):
            entry = self.refuse(memory, stage)
            self.assertEqual((entry["kind"], entry["refusals"]),
                             (rescue.TRANSIENT, 1), stage)
        # A failed transfer in between does not reset the count.
        self.refuse(memory, "while authenticating")
        memory.record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
        entry = self.refuse(memory, "while authenticating")
        self.assertEqual(entry["kind"], rescue.FINAL)

    def test_a_final_pair_is_tried_again_once_a_day(self):
        clock = WallClock()
        memory = self.memory(clock)
        for _ in range(3):
            self.refuse(memory)
        clock.now += rescue.FINAL_RETRY_S - 1
        self.assertEqual(memory.verdict(RECEIVER, "aa")[0], rescue.FINAL)
        # The same after a restart (the wall clock).
        self.assertEqual(self.memory(clock).verdict(RECEIVER, "aa")[0],
                         rescue.FINAL)
        clock.now += 1
        self.assertIsNone(memory.verdict(RECEIVER, "aa"))
        self.assertIsNone(self.memory(clock).verdict(RECEIVER, "aa"))
        # Refused again: final for another day.
        entry = self.refuse(memory)
        self.assertEqual((entry["kind"], entry["refusals"]), (rescue.FINAL, 4))
        self.assertEqual(memory.verdict(RECEIVER, "aa")[0], rescue.FINAL)

    def test_transient_failures_back_off_30_s_1_2_5_then_10_min(self):
        clock = WallClock()
        memory = self.memory(clock)
        waits = []
        for _ in range(7):
            entry = memory.record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
            waits.append(entry["next"] - clock.now)
            kind, left = memory.verdict(RECEIVER, "aa")
            self.assertEqual(kind, rescue.TRANSIENT)
            clock.now += left - 1.0
            self.assertIsNotNone(memory.verdict(RECEIVER, "aa"))
            clock.now += 1.0
            self.assertIsNone(memory.verdict(RECEIVER, "aa"), "due again")
        self.assertEqual(waits, [30, 60, 120, 300, 600, 600, 600])

    def test_the_back_off_survives_a_restart(self):
        clock = WallClock()
        self.memory(clock).record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
        clock.now += 10
        kind, left = self.memory(clock).verdict(RECEIVER, "aa")
        self.assertEqual((kind, round(left)), (rescue.TRANSIENT, 20))

    def test_in_process_waits_ignore_the_wall_clock(self):
        wall, steady = WallClock(), WallClock(5000.0)
        memory = self.memory(wall, steady)
        memory.record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
        wall.now -= 365 * 86400.0                   # the clock is set back
        kind, left = memory.verdict(RECEIVER, "aa")
        self.assertEqual((kind, left), (rescue.TRANSIENT, 30))
        steady.now += 30
        self.assertIsNone(memory.verdict(RECEIVER, "aa"))

    def test_a_clock_set_back_does_not_hold_a_retry_for_months(self):
        wall = WallClock()
        self.memory(wall).record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
        for _ in range(3):
            self.refuse(self.memory(wall), sha="bb")
        wall.now -= 365 * 86400.0                   # a boot with an old clock
        restarted = self.memory(wall)
        self.assertIsNone(restarted.verdict(RECEIVER, "aa"),
                          "a wait longer than 10 min is due at once")
        self.assertIsNone(restarted.verdict(RECEIVER, "bb"),
                          "a final pair from the future is tried again")

    def test_an_install_forgets_the_pair(self):
        memory = self.memory()
        memory.record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
        memory.forget(RECEIVER, "aa")
        self.assertIsNone(self.memory().verdict(RECEIVER, "aa"))

    def test_forgetting_one_unit_or_all(self):
        memory = self.memory()
        for _ in range(3):
            self.refuse(memory)
            self.refuse(memory, sha="bb")
            self.refuse(memory, serial="9876543210")
        self.assertEqual(memory.forget_unit(APP), 2)
        self.assertIsNone(memory.verdict(RECEIVER, "aa"))
        self.assertEqual(memory.verdict("9876543210", "aa")[0], rescue.FINAL)
        self.assertEqual(memory.forget_unit(), 1)
        self.assertEqual(self.memory().entries, {})

    def test_a_running_relay_sees_the_memory_forgotten(self):
        relay_memory = self.memory()
        for _ in range(3):
            self.refuse(relay_memory)
        self.assertEqual(relay_memory.verdict(RECEIVER, "aa")[0],
                         rescue.FINAL)
        self.memory().forget_unit(RECEIVER)          # the command
        self.assertIsNone(relay_memory.verdict(RECEIVER, "aa"))

    def test_it_is_written_atomically(self):
        memory = self.memory()
        written = []
        real_replace = os.replace

        def replace(source, target):
            written.append(Path(source).read_text())
            return real_replace(source, target)

        with mock.patch.object(rescue.os, "fsync") as fsync, \
                mock.patch.object(rescue.os, "replace", replace):
            memory.record(RECEIVER, "aa", rescue.FINAL, "refused")
        self.assertGreaterEqual(fsync.call_count, 2, "the file, then its "
                                "directory")
        self.assertEqual(json.loads(written[0])["schema"], 1)
        folder = os.path.dirname(memory.path)
        self.assertEqual(set(os.listdir(folder)) - {rescue.LOCK_FILE},
                         {rescue.STATE_FILE},
                         "no temporary file is left behind")

    def test_a_damaged_file_starts_afresh(self):
        path = os.path.join(self.dir, "state", rescue.STATE_FILE)
        os.makedirs(os.path.dirname(path))
        Path(path).write_text("{not json")
        memory = self.memory()
        self.assertEqual(memory.entries, {})
        self.assertIn("starting afresh", memory.problem)
        memory.record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
        self.assertEqual(self.memory().verdict(RECEIVER, "aa")[0],
                         rescue.TRANSIENT)

    def test_where_it_lives(self):
        self.assertEqual(rescue.state_dir({"STATE_DIRECTORY": "/var/lib/x:/y",
                                           "HOME": "/home/pi"}),
                         "/var/lib/x")
        self.assertEqual(rescue.state_dir({"XDG_STATE_HOME": "/s",
                                           "HOME": "/home/pi"}),
                         "/s/cortex-bridge")
        self.assertEqual(rescue.state_dir({"HOME": "/home/pi"}),
                         "/home/pi/.local/state/cortex-bridge")
        # No $HOME: the user's home from the password database.
        self.assertEqual(rescue.state_dir({}, passwd_home=lambda: "/home/pi"),
                         "/home/pi/.local/state/cortex-bridge")
        self.assertEqual(rescue.state_dir({"HOME": "/"},
                                          passwd_home=lambda: "/srv/klipper"),
                         "/srv/klipper/.local/state/cortex-bridge")
        # No state directory and no home anywhere: memory only.
        none = lambda: None  # noqa: E731
        self.assertIsNone(rescue.state_dir({}, passwd_home=none))
        self.assertIsNone(rescue.state_dir({"HOME": "/"},
                                           passwd_home=lambda: "/"))
        memory = rescue.default_memory({}, passwd_home=none)
        self.assertIsNone(memory.path)
        memory.record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
        self.assertEqual(memory.verdict(RECEIVER, "aa")[0], rescue.TRANSIENT)
        # The command looks where the relay's service keeps it, too.
        self.assertEqual(rescue.state_dirs({"HOME": "/home/pi"}),
                         ["/var/lib/cortex-bridge",
                          "/home/pi/.local/state/cortex-bridge"])


class StateFileTests(TempDir):
    def test_a_served_unit_counts_for_three_weeks_from_its_last_sighting(self):
        now = [1_000_000.0]
        clock = lambda: now[0]  # noqa: E731
        rescue.save_served(self.dir, "CB*", KEY, clock=clock)
        rescue.save_served(self.dir, "CBAB*", "ABCDEF0123", clock=clock)
        now[0] += rescue.SERVED_EXPIRY_S - 60
        self.assertEqual(rescue.load_served(self.dir, "CB*", clock=clock), KEY)
        rescue.save_served(self.dir, "CB*", KEY, clock=clock)   # seen again
        now[0] += 120
        self.assertEqual(rescue.load_served(self.dir, "CB*", clock=clock), KEY)
        self.assertIsNone(rescue.load_served(self.dir, "CBAB*", clock=clock))
        self.assertEqual(rescue.known_units([self.dir], clock=clock), {KEY})
        # A clock set back: an entry from the future still counts.
        now[0] -= 365 * 86400.0
        self.assertEqual(rescue.load_served(self.dir, "CB*", clock=clock), KEY)

    def test_reconnects_do_not_rewrite_the_served_file(self):
        # A bridge reconnecting every few seconds, or a relay reopening its
        # port every 31 s, for a day: the file is written every 6 hours, not
        # on every session start.
        now = [1_000_000.0]
        clock = lambda: now[0]  # noqa: E731
        writes = []
        real_write = rescue._write_served

        def counted(path, units):
            writes.append(now[0])
            return real_write(path, units)
        with mock.patch.object(rescue, "_write_served", counted):
            for _ in range(86400 // 30):
                self.assertTrue(rescue.save_served(self.dir, "CB*", KEY,
                                                   clock=clock))
                now[0] += 30
            self.assertEqual(len(writes), 4, writes)
            self.assertEqual([round(b - a) for a, b in zip(writes, writes[1:])],
                             [rescue.SERVED_REFRESH_S] * 3)
            # Another unit is written at once.
            rescue.save_served(self.dir, "CB*", "ABCDEF0123", clock=clock)
            self.assertEqual(len(writes), 5)
            # So is a stored time far in the future (a clock set back).
            now[0] -= 365 * 86400.0
            rescue.save_served(self.dir, "CB*", "ABCDEF0123", clock=clock)
            self.assertEqual(len(writes), 6)

    def test_a_killed_writes_temporary_files_are_removed(self):
        def make(name, age, content="x"):
            path = os.path.join(self.dir, name)
            Path(path).write_text(content)
            when = time.time() - age
            os.utime(path, (when, when))
            return path
        stale = [make(".rescue-abcd1234", 60), make(".rescue-ZZ_9yy0q", 3600)]
        young = make(".rescue-young123", 1)        # a write in progress
        others = [make(".rescue-notours.txt", 3600),
                  make(".rescue-short", 3600), make("rescue.json.old", 3600),
                  make(".rescue-abcd12345", 3600)]
        os.symlink(others[0], os.path.join(self.dir, ".rescue-link1234"))
        os.mkdir(os.path.join(self.dir, ".rescue-dirdir12"))
        os.utime(os.path.join(self.dir, ".rescue-dirdir12"), (0, 0))
        memory = rescue.RejectionMemory(os.path.join(self.dir,
                                                     rescue.STATE_FILE))
        for path in stale:
            self.assertFalse(os.path.exists(path), path)
        for path in [young] + others:
            self.assertTrue(os.path.exists(path), path)
        self.assertTrue(os.path.islink(os.path.join(self.dir,
                                                    ".rescue-link1234")))
        self.assertTrue(os.path.isdir(os.path.join(self.dir,
                                                   ".rescue-dirdir12")))
        # Before each write too, and the young one once it is stale.
        again = make(".rescue-again123", 60)
        os.utime(young, (0, 0))
        memory.record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
        self.assertFalse(os.path.exists(again))
        self.assertFalse(os.path.exists(young))
        self.assertEqual(sorted(name for name in os.listdir(self.dir)
                                if name.startswith(".rescue-")),
                         [".rescue-abcd12345", ".rescue-dirdir12",
                          ".rescue-link1234", ".rescue-notours.txt",
                          ".rescue-short"])

    def test_a_file_without_times_still_reads(self):
        Path(self.dir, rescue.SERVED_FILE).write_text(json.dumps(
            {"schema": 1, "units": {"CB*": KEY}}))
        self.assertEqual(rescue.load_served(self.dir, "CB*"), KEY)
        self.assertEqual(rescue.known_units([self.dir]), {KEY})

    def test_forgetting_served_units(self):
        rescue.save_served(self.dir, "CB*", KEY)
        rescue.save_served(self.dir, "CBAB*", "ABCDEF0123")
        self.assertEqual(rescue.forget_served(self.dir, APP), 1)
        self.assertEqual(rescue.known_units([self.dir]), {"ABCDEF0123"})
        self.assertEqual(rescue.forget_served(self.dir), 1)
        self.assertEqual(rescue.known_units([self.dir]), set())
        self.assertEqual(rescue.forget_served(self.dir), 0)

    def test_a_replaced_file_keeps_its_owner_and_mode(self):
        path = os.path.join(self.dir, rescue.STATE_FILE)
        memory = rescue.RejectionMemory(path)
        for _ in range(3):
            memory.record(RECEIVER, "aa", rescue.FINAL, "refused", "x")
        os.chmod(path, 0o640)
        before = os.stat(path)
        chowned = []
        real_fchown = os.fchown

        def fchown(fd, uid, gid):
            chowned.append((uid, gid))
            return real_fchown(fd, uid, gid)
        with mock.patch.object(rescue.os, "fchown", fchown):
            rescue.RejectionMemory(path).forget_unit(APP)
        after = os.stat(path)
        self.assertNotEqual(after.st_ino, before.st_ino, "replaced")
        self.assertEqual(after.st_mode & 0o7777, 0o640)
        self.assertEqual(chowned, [(before.st_uid, before.st_gid)])
        # A new file is private.
        fresh = os.path.join(self.dir, "new", rescue.STATE_FILE)
        rescue.RejectionMemory(fresh).record(RECEIVER, "aa", rescue.TRANSIENT,
                                             "cut")
        self.assertEqual(os.stat(fresh).st_mode & 0o777, 0o600)

    def test_two_writers_at_once_lose_nothing(self):
        script = r"""
import sys
sys.path.insert(0, sys.argv[1])
from cortex_bridge import rescue
memory = rescue.RejectionMemory(sys.argv[2])
sys.stdin.readline()              # start together
for n in range(40):
    memory.record("%s%04d" % (sys.argv[3], n), "aa", rescue.TRANSIENT,
                  "cut")
    rescue.save_served(sys.argv[4], "%s%d" % (sys.argv[3], n % 4),
                       "%s%04d" % (sys.argv[3], n))
"""
        path = os.path.join(self.dir, rescue.STATE_FILE)
        children = [subprocess.Popen(
            [sys.executable, "-c", script, str(ROOT), path, prefix, self.dir],
            stdin=subprocess.PIPE, text=True) for prefix in ("012345", "ABCDEF")]
        for child in children:
            child.stdin.write("go\n")
            child.stdin.flush()
        for child in children:
            child.stdin.close()
            self.assertEqual(child.wait(60), 0)
        entries = rescue.RejectionMemory(path).entries
        self.assertEqual(len(entries), 80, "no entry lost")
        units = json.loads(Path(self.dir, rescue.SERVED_FILE).read_text())
        self.assertEqual(len(units["units"]), 8, "no pattern lost")

    @unittest.skipUnless(os.environ.get("OPENAMS_TWO_USER_LOCK_TEST") == "1",
                         "set OPENAMS_TWO_USER_LOCK_TEST=1 (needs sudo -n)")
    def test_sudo_forget_leaves_the_relay_its_file(self):
        code = tempfile.mkdtemp(prefix="cortex-bridge-code-", dir="/tmp")
        self.addCleanup(shutil.rmtree, code, True)
        shutil.copytree(ROOT / "cortex_bridge", os.path.join(code,
                                                            "cortex_bridge"))
        state = tempfile.mkdtemp(prefix="cortex-bridge-state-", dir="/tmp")
        self.addCleanup(shutil.rmtree, state, True)
        path = os.path.join(state, rescue.STATE_FILE)
        memory = rescue.RejectionMemory(path)
        for serial in (RECEIVER, "9876543210"):
            for _ in range(3):
                memory.record(serial, "aa", rescue.FINAL, "refused", "x")
        before = os.stat(path)
        subprocess.check_call(
            ["sudo", "-n", sys.executable, "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); "
             "from cortex_bridge import rescue; "
             "rescue.RejectionMemory(sys.argv[2]).forget_unit(sys.argv[3])",
             code, path, APP])
        after = os.stat(path)
        self.assertEqual((after.st_uid, after.st_gid, after.st_mode & 0o7777),
                         (before.st_uid, before.st_gid,
                          before.st_mode & 0o7777))
        # The relay (this user) still reads and writes it.
        self.assertEqual(memory.verdict("9876543210", "aa")[0], rescue.FINAL)
        self.assertIsNone(memory.verdict(RECEIVER, "aa"))
        memory.record(RECEIVER, "aa", rescue.TRANSIENT, "cut")
        subprocess.call(["sudo", "-n", "rm", "-f",
                         os.path.join(state, rescue.LOCK_FILE)])


# ---- final or transient --------------------------------------------------------

class ClassifyTests(unittest.TestCase):
    U = real_updater

    def kind(self, error):
        return rescue.classify(error, self.U)

    def test_refusals_of_the_package_are_final(self):
        refused = self.U.PackageRefused("x", reason_code="boot-abi")
        self.assertEqual(self.kind(refused), (rescue.FINAL, "boot-abi"))
        header = self.U.ReceiverRejected(
            "x", {"passes": 1, "bytes_served": 576}, "application",
            "after the header")
        self.assertEqual(self.kind(header), (rescue.FINAL, "refused"))
        lab = self.U.ReceiverRejected("x", {}, "receiver",
                                      reason_code="lab-boot")
        self.assertEqual(self.kind(lab), (rescue.FINAL, "lab-boot"))

    def test_failures_of_the_transfer_are_transient(self):
        for error in (
                self.U.TransferInterrupted("x"),
                self.U.UpdateModeRefused("x", reason_code="busy"),
                self.U.BridgeNotFound("x"),
                self.U.UpdateError("x", reason_code="port-in-use"),
                self.U.ReceiverRejected("x", {"passes": 2}, "receiver")):
            self.assertEqual(self.kind(error)[0], rescue.TRANSIENT, error)
        self.assertEqual(self.kind(OSError("x")), (rescue.TRANSIENT, "io"))


# ---- the relay's install on an unrequested receiver ------------------------------

class RelayRescueTests(TempDir):
    def setUp(self):
        super().setUp()
        # Each test's relays keep their state (the served unit) apart.
        patcher = mock.patch.dict(os.environ, {
            "STATE_DIRECTORY": os.path.join(self.dir, "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wall = WallClock()
        self.calls = []
        self.outcomes = []
        package = os.path.join(self.dir, "bridge-60.oac2")
        Path(package).write_bytes(sim.build_package(version=60))
        self.package = {"path": package, "version": 60}

    def make_relay(self, ports, serial="CB*"):
        args = relay.parser().parse_args([
            "--pty-dir", os.path.join(self.dir, "oams"),
            "--run-dir", os.path.join(self.dir, "run"),
            "--log-file", os.path.join(self.dir, "log.jsonl"),
            "--serial", serial])
        bridge = relay.Relay(args, serial_module=object(), list_ports=ports)
        bridge.rescue_memory = rescue.RejectionMemory(
            os.path.join(self.dir, "state", "rescue.json"), clock=self.wall,
            monotonic=self.wall)
        bridge.rescue_package = lambda: self.package
        bridge.install_firmware = self.install
        self.addCleanup(lambda: [lock.release()
                                 for lock in bridge.locks.values()])
        return bridge

    def install(self, data, *, serial_number, serial_module, progress):
        self.calls.append(serial_number)
        progress("writing", 1, 2)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome
        return {"result": "installed"}

    def records(self):
        path = os.path.join(self.dir, "log.jsonl")
        return [json.loads(line) for line in Path(path).read_text()
                .splitlines() if '"rescue_install"' in line]

    def rescue_state(self, bridge):
        return bridge.status.state.get("rescue") or {}

    def test_it_waits_3_s_then_installs_the_bundled_package(self):
        bridge = self.make_relay(Ports(receiver_port()))
        bridge.check_rescue(100.0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rescue_state(bridge)["state"], "waiting")
        bridge.check_rescue(102.9)
        self.assertEqual(self.calls, [])
        bridge.check_rescue(103.0)
        self.assertEqual(self.calls, [RECEIVER])
        state = self.rescue_state(bridge)
        self.assertEqual((state["state"], state["version"]),
                         ("installed", 60))
        self.assertEqual([(r["result"], r["firmware_version"])
                          for r in self.records()],
                         [("started", 60), ("installed", 60)])
        self.assertFalse(bridge.lock_for(KEY).held, "the lock is let go")

    def yields(self):
        path = os.path.join(self.dir, "log.jsonl")
        return [json.loads(line) for line in Path(path).read_text()
                .splitlines() if '"update_yield"' in line]

    def test_a_yield_is_logged_once_when_it_starts_and_once_when_it_ends(self):
        bridge = self.make_relay(Ports(receiver_port()))
        child, line = hold_in_child(APP, os.environ["CORTEX_BRIDGE_LOCK_DIR"])
        self.addCleanup(child.kill)
        self.assertEqual(line, "held")
        for now in (100.0, 104.0, 105.0, 106.0, 107.0):
            bridge.check_yield()
            bridge.check_rescue(now)
        child.stdin.close()
        child.wait(5)
        bridge.check_yield()                     # between sessions
        bridge.check_yield()
        records = self.yields()
        self.assertEqual([(r["result"], r["reason"], r["unit"])
                          for r in records],
                         [("started", "held", RECEIVER),
                          ("ended", "released", RECEIVER)])
        self.assertEqual(records[0]["holder_pid"], child.pid)

    def test_an_update_holding_the_lock_keeps_it_away(self):
        bridge = self.make_relay(Ports(receiver_port()))
        cli = unit_lock.UnitLock(unit_lock.unit_key(APP))
        self.assertTrue(cli.acquire())
        try:
            bridge.check_rescue(100.0)
            bridge.check_rescue(110.0)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.rescue_state(bridge)["state"], "held")
        finally:
            cli.release()
        bridge.check_rescue(111.0)
        self.assertEqual(self.calls, [RECEIVER])

    def test_a_pinned_relay_acts_only_on_its_own_bridge(self):
        ports = Ports(receiver_port("9876543210"))
        bridge = self.make_relay(ports, serial=APP)
        bridge.check_rescue(100.0)
        bridge.check_rescue(110.0)
        self.assertEqual(self.calls, [])
        ports.ports.append(receiver_port(device="/dev/ttyACM3"))
        bridge.check_rescue(111.0)
        bridge.check_rescue(115.0)
        self.assertEqual(self.calls, [RECEIVER])

    def test_an_unpinned_relay_acts_on_the_bridge_it_served(self):
        ports = Ports(receiver_port("9876543210"), receiver_port())
        bridge = self.make_relay(ports)
        bridge.check_rescue(100.0)
        bridge.check_rescue(110.0)
        self.assertEqual(self.calls, [], "two receivers, none known")
        bridge.note_served(KEY)
        bridge.check_rescue(111.0)
        bridge.check_rescue(115.0)
        self.assertEqual(self.calls, [RECEIVER])

    def test_before_serving_one_it_takes_the_only_receiver(self):
        bridge = self.make_relay(Ports(receiver_port()))
        bridge.check_rescue(100.0)
        bridge.check_rescue(104.0)
        self.assertEqual(self.calls, [RECEIVER])
        # Not while another bridge runs.
        self.calls.clear()
        other = self.make_relay(Ports(receiver_port(),
                                      app_port("CB" + "ABCDEF012345")))
        other.check_rescue(100.0)
        other.check_rescue(110.0)
        self.assertEqual(self.calls, [])

    def refusal(self, stage="after the header"):
        return real_updater.ReceiverRejected(
            "refused", {"passes": 1, "bytes_served": 576}, "application",
            stage)

    def visit(self, bridge, now):
        """The receiver seen now and again after the grace."""
        bridge.check_rescue(now)
        bridge.check_rescue(now + relay.RESCUE_GRACE_S)

    def test_a_package_refused_three_times_is_sent_once_a_day(self):
        ports = Ports(receiver_port())
        bridge = self.make_relay(ports)
        self.outcomes.extend(self.refusal() for _ in range(4))
        now = 100.0
        for wait in (0, 30, 60):
            self.wall.now += wait
            self.visit(bridge, now)
            now += 10
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.rescue_state(bridge)["state"], "rejected")
        self.assertIn("once a day", self.rescue_state(bridge)["message"])
        # It comes back (timed visits, a crash loop): not for a day.
        for _ in range(5):
            self.wall.now += 3600
            self.visit(bridge, now)
            now += 10
        self.assertEqual(len(self.calls), 3)
        # Nor after a relay restart.
        again = self.make_relay(ports)
        self.visit(again, 0.0)
        self.assertEqual(len(self.calls), 3)
        # A day on: one more try.
        self.wall.now += rescue.FINAL_RETRY_S
        self.visit(again, 10.0)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual([r["result"] for r in self.records()],
                         ["started", "refused", "started", "refused",
                          "started", "rejected", "skipped", "skipped",
                          "started", "rejected", "skipped"])

    def back_in_update_mode(self):
        return real_updater.TransferInterrupted(
            "accepted, back in update mode", {}, "receiver",
            reason_code="not-finished")

    def refused_back_in_receiver(self):
        return real_updater.ReceiverRejected(
            "refused", {"passes": 1, "bytes_served": 576}, "receiver",
            "after the header")

    def test_installed_but_not_starting_is_named_and_kept_to_its_package(self):
        bridge = self.make_relay(Ports(receiver_port()))
        self.outcomes.append(self.back_in_update_mode())
        self.outcomes.append(self.refused_back_in_receiver())
        self.visit(bridge, 100.0)       # accepted, back in update mode
        self.wall.now += 30
        self.visit(bridge, 110.0)       # refused now: it is installed
        self.assertEqual(len(self.calls), 2)
        state = self.rescue_state(bridge)
        self.assertEqual(state["state"], "not-starting")
        self.assertIn("installed but the bridge does not start it",
                      state["message"])
        self.assertIn("once a day", state["message"])
        self.assertIn("forget-refusals", state["message"])
        # Not sent again: the refusal is right for that package.
        self.wall.now += 3600
        self.visit(bridge, 120.0)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.rescue_state(bridge)["state"], "not-starting")
        # A newer package is not held back by it.
        newer = os.path.join(self.dir, "bridge-61.oac2")
        Path(newer).write_bytes(sim.build_package(version=61))
        self.package = {"path": newer, "version": 61}
        bridge.check_rescue(130.0)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.rescue_state(bridge)["state"], "installed")
        self.assertEqual([r["result"] for r in self.records()],
                         ["started", "failed", "started", "not-starting",
                          "skipped", "started", "installed"])

    def test_an_old_accept_does_not_make_a_later_refusal_not_starting(self):
        # The firmware started after all (C-20's relay side): a receiver
        # visit minutes later is an ordinary one.
        bridge = self.make_relay(Ports(receiver_port()))
        self.outcomes.extend([self.back_in_update_mode(),
                              self.refused_back_in_receiver()])
        self.visit(bridge, 100.0)
        self.wall.now += rescue.ACCEPTED_MARK_S + 1
        self.visit(bridge, 110.0)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.rescue_state(bridge)["state"], "failed")
        self.assertNotIn("not-starting",
                         [r["result"] for r in self.records()])

    def test_the_running_version_clears_the_accept(self):
        bridge = self.make_relay(Ports(receiver_port()))
        self.outcomes.extend([self.back_in_update_mode(),
                              self.refused_back_in_receiver()])
        self.visit(bridge, 100.0)
        # The bridge came up running version 60 (its identity report).
        self.assertEqual(bridge.rescue_memory.clear_accepted(APP, 60), 1)
        self.wall.now += 30
        self.visit(bridge, 110.0)
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(self.rescue_state(bridge)["state"],
                            "not-starting")

    def test_a_refusal_with_the_firmware_running_is_not_not_starting(self):
        bridge = self.make_relay(Ports(receiver_port()))
        self.outcomes.extend([self.back_in_update_mode(), self.refusal()])
        self.visit(bridge, 100.0)
        self.wall.now += 30
        self.visit(bridge, 110.0)
        self.assertNotEqual(self.rescue_state(bridge)["state"],
                            "not-starting")

    def test_a_glitch_before_writing_is_retried(self):
        # A late first exchange, then a refusal elsewhere, then the install.
        bridge = self.make_relay(Ports(receiver_port()))
        self.outcomes.extend([self.refusal("before the file was opened"),
                              self.refusal("after the header")])
        self.visit(bridge, 100.0)
        self.wall.now += 30
        self.visit(bridge, 110.0)
        self.wall.now += 60
        self.visit(bridge, 120.0)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.rescue_state(bridge)["state"], "installed")

    def test_forgetting_the_refusals_lets_it_install_at_once(self):
        bridge = self.make_relay(Ports(receiver_port()))
        self.outcomes.extend(self.refusal() for _ in range(3))
        now = 100.0
        for wait in (0, 30, 60):
            self.wall.now += wait
            self.visit(bridge, now)
            now += 10
        self.assertEqual(self.rescue_state(bridge)["state"], "rejected")
        rescue.RejectionMemory(bridge.rescue_memory.path).forget_unit(APP)
        self.visit(bridge, now)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.rescue_state(bridge)["state"], "installed")

    def test_a_custom_pattern_adopts_a_receiver_it_matches(self):
        bridge = self.make_relay(Ports(receiver_port("9876543210")),
                                 serial="CB01*")
        self.visit(bridge, 100.0)
        self.assertEqual(self.calls, [], "9876543210 cannot match CB01*")
        bridge = self.make_relay(Ports(receiver_port()), serial="CB01*")
        self.visit(bridge, 100.0)
        self.assertEqual(self.calls, [RECEIVER])
        self.assertTrue(rescue.receiver_matches("CB*", RECEIVER))
        self.assertTrue(rescue.receiver_matches("CB0123456789?B", RECEIVER))
        self.assertFalse(rescue.receiver_matches("CBD9*", RECEIVER))

    def state(self):
        return os.path.join(self.dir, "state")

    def test_a_bridge_served_weeks_ago_stops_counting(self):
        # The swap case: the relay last served another unit, three weeks
        # ago; the new one can only offer its update mode.
        long_ago = lambda: self.wall_time() - rescue.SERVED_EXPIRY_S - 60  # noqa
        rescue.save_served(self.state(), "CB*", "9876543210", clock=long_ago)
        bridge = self.make_relay(Ports(receiver_port()))
        self.assertIsNone(bridge.served_key)
        self.visit(bridge, 100.0)
        self.assertEqual(self.calls, [RECEIVER])

    def test_a_recent_other_bridge_keeps_the_relay_to_it(self):
        # Recorded behaviour of the swap case within the three weeks: the
        # relay keeps to the unit it served; `update --wait --serial` or
        # `forget-refusals --served` bring the new one in.
        rescue.save_served(self.state(), "CB*", "9876543210")
        bridge = self.make_relay(Ports(receiver_port()))
        self.visit(bridge, 100.0)
        self.assertEqual(self.calls, [])
        self.assertEqual(rescue.forget_served(self.state()), 1)
        self.visit(bridge, 110.0)
        self.assertEqual(self.calls, [RECEIVER], "seen without a restart")

    def test_a_relay_notes_the_bridge_it_serves_again(self):
        bridge = self.make_relay(Ports(receiver_port()))
        bridge.note_served(KEY)
        first = json.loads(Path(self.state(), rescue.SERVED_FILE)
                           .read_text())["units"]["CB*"]
        self.assertEqual(first["unit"], KEY)
        bridge.served_noted -= rescue.SERVED_REFRESH_S
        later = []

        def remember(directory, pattern, key):
            later.append((pattern, key))
        with mock.patch.object(relay.rescue, "save_served", remember):
            # What the session loop does once SERVED_REFRESH_S has passed.
            if time.monotonic() - bridge.served_noted >= \
                    rescue.SERVED_REFRESH_S:
                bridge.note_served(bridge.served_key)
        self.assertEqual(later, [("CB*", KEY)])

    def test_a_relay_reconnecting_does_not_write_each_time(self):
        bridge = self.make_relay(Ports(receiver_port()))
        writes = []
        real_write = rescue._write_served

        def counted(path, units):
            writes.append(path)
            return real_write(path, units)
        with mock.patch.object(rescue, "_write_served", counted):
            for _ in range(500):          # 500 session starts
                bridge.note_served(KEY)
        self.assertEqual(len(writes), 1)
        self.assertEqual(rescue.load_served(self.state(), "CB*"), KEY)

    def wall_time(self):
        return time.time()

    def test_a_restarted_relay_remembers_the_bridge_it_served(self):
        # A relay with its own pattern serves the bridge once ...
        def refuse_open(*args, **kwargs):
            raise OSError("no port in this test")
        first = self.make_relay(Ports(app_port()), serial="CB0*")
        first.serial = types.SimpleNamespace(Serial=refuse_open)
        with self.assertRaises(OSError):
            first.session()
        self.assertEqual(first.served_key, KEY)
        # ... is restarted while the bridge never reaches USB, and a second
        # receiver its pattern also matches is attached: it takes its own.
        ports = Ports(receiver_port(), receiver_port("0987654321",
                                                     "/dev/ttyACM5"))
        again = self.make_relay(ports, serial="CB0*")
        self.assertEqual(again.served_key, KEY)
        self.visit(again, 100.0)
        self.assertEqual(self.calls, [RECEIVER])

    def test_a_transient_failure_is_retried_after_its_back_off(self):
        bridge = self.make_relay(Ports(receiver_port()))
        for _ in range(3):
            self.outcomes.append(real_updater.TransferInterrupted(
                "cut", {}, "receiver"))
        bridge.check_rescue(100.0)
        bridge.check_rescue(103.0)
        self.assertEqual(len(self.calls), 1)
        now = 104.0
        for wait in (30, 60, 120):
            self.wall.now += wait - 1
            bridge.check_rescue(now)
            now += 5
            self.assertEqual(self.rescue_state(bridge)["state"], "backoff")
            calls = len(self.calls)
            self.wall.now += 1
            bridge.check_rescue(now)      # seen at once: the grace is over
            now += 5
            bridge.check_rescue(now)
            now += 5
            self.assertEqual(len(self.calls), calls + 1, wait)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual([r["result"] for r in self.records()],
                         ["started", "failed"] * 3 + ["started", "installed"])

    def test_its_own_install_is_not_a_rescue(self):
        bridge = self.make_relay(Ports(receiver_port()))
        bridge.own_update_until = 160.0
        bridge.check_rescue(100.0)
        bridge.check_rescue(150.0)
        self.assertEqual(self.calls, [])
        bridge.check_rescue(161.0)
        self.assertEqual(self.calls, [RECEIVER])

    def test_a_receiver_that_leaves_starts_the_grace_again(self):
        ports = Ports(receiver_port())
        bridge = self.make_relay(ports)
        bridge.check_rescue(100.0)
        ports.ports.clear()
        bridge.check_rescue(101.0)
        self.assertIsNone(bridge.status.state.get("rescue"))
        ports.ports.append(receiver_port())
        bridge.check_rescue(102.0)
        bridge.check_rescue(104.0)
        self.assertEqual(self.calls, [])
        bridge.check_rescue(105.0)
        self.assertEqual(self.calls, [RECEIVER])

    def test_without_a_bundled_package_it_says_so(self):
        bridge = self.make_relay(Ports(receiver_port()))
        bridge.rescue_package = lambda: None
        bridge.check_rescue(100.0)
        bridge.check_rescue(104.0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rescue_state(bridge)["state"], "no-package")

    def test_a_fault_or_lab_boot_is_never_a_rescue(self):
        bridge = self.make_relay(Ports(
            comport("/dev/ttyACM1", 0xFE10, RECEIVER, product="Cortex Fault"),
            comport("/dev/ttyACM2", 0xFE10, RECEIVER, manufacturer="OpenAMS",
                    product="Cortex Updater")))
        bridge.check_rescue(100.0)
        bridge.check_rescue(110.0)
        self.assertEqual(self.calls, [])


# ---- update --wait ---------------------------------------------------------------

class TimedWorld(sim.World):
    """The simulated USB of test_cortex_bridge_updater, with the time of
    every port opened and of every receiver appearing."""

    def __init__(self, test):
        super().__init__(test)
        self.opens = []
        self.receivers_at = []

    def open_port(self, device, baudrate=9600, **options):
        self.opens.append((self.now, device, baudrate))
        return super().open_port(device, baudrate, **options)


class SilentPortUnit(sim.Unit):
    """A bridge 60 whose touch is refused (busy): five minutes after a host
    opened its port without talking, it offers its receiver."""

    def __init__(self, *args, offer_delay=300.0, **kwargs):
        self.offer_delay = offer_delay
        self.silent = []
        self.armed = False
        super().__init__(*args, **kwargs)

    def show(self, state):
        super().show(state)
        if state == "receiver":
            self.world.receivers_at.append(self.world.now)

    def open(self, device, baudrate, options):
        port = super().open(device, baudrate, options)
        if port is not None and baudrate == 115200 and \
                self.state == "application":
            self.silent.append(port)
            if not self.armed:
                self.armed = True
                self.world.later(self.offer_delay, self.offer)
        return port

    def offer(self):
        if self.state == "application":
            self.busy = False
            self.show("receiver")


class FakeLock(object):
    def __init__(self, world, free=True):
        self.world = world
        self.free = free
        self.held = False
        self.degraded = False
        self.problem = ""
        self.acquired_at = None
        self.released_at = None

    def acquire(self, timeout=0.0):
        if not self.free:
            self.world.sleep(timeout)
            return False
        self.held = True
        self.acquired_at = self.world.now
        return True

    def release(self):
        self.held = False
        self.released_at = self.world.now


class WaitUpdateTests(unittest.TestCase):
    def setUp(self):
        self.world = TimedWorld(self)
        self.package = sim.build_package(version=60)
        self.said = []
        self.locks = []

    def lock_factory(self, key):
        lock = FakeLock(self.world)
        lock.key = key
        self.locks.append(lock)
        return lock

    def wait(self, **options):
        options.setdefault("updater", sim.updater)
        options.setdefault("serial_module", self.world.serial)
        options.setdefault("sysfs_root", self.world.sysfs)
        options.setdefault("clock", self.world.clock)
        options.setdefault("sleep", self.world.sleep)
        options.setdefault("say", self.said.append)
        options.setdefault("lock_factory", self.lock_factory)
        return rescue.wait_and_update(self.package, **options)

    def receiver_opens(self, unit):
        return [when for when, device, _ in self.world.opens
                if device == unit.receiver_device]

    def test_a_waiting_receiver_is_claimed_at_once(self):
        unit = self.world.add_unit(self.package, state="receiver")
        started = self.world.now
        result = self.wait()
        self.assertEqual(result.report["result"], "installed")
        self.assertFalse(result.touched)
        self.assertLessEqual(self.receiver_opens(unit)[0] - started, 0.5)
        self.assertEqual(self.locks[0].key, KEY)
        self.assertIsNotNone(self.locks[0].released_at)

    def test_a_running_bridge_is_touched(self):
        unit = self.world.add_unit(self.package)
        result = self.wait()
        self.assertEqual(result.report["result"], "installed")
        self.assertTrue(result.touched)
        self.assertEqual(unit.touches, 1)

    def test_a_touch_refused_as_port_in_use_is_tried_again(self):
        # The touch opens the port exclusively: while the relay still holds
        # it (it lets go within half a second of seeing the lock taken) the
        # touch is refused as "port-in-use", and the wait touches again.
        unit = self.world.add_unit(self.package)
        attempts = []

        def install(data, **options):
            attempts.append(self.world.now)
            if len(attempts) == 1:
                raise sim.updater.UpdateError(
                    "could not open %s to ask the bridge to enter update "
                    "mode" % unit.app_device, reason_code="port-in-use")
            return sim.updater.update_bridge_with_retry(data, **options)
        result = self.wait(install=install)
        self.assertEqual(result.report["result"], "installed")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(unit.touches, 1, "the refused attempt touched "
                         "nothing")
        self.assertEqual(result.held_open, 0, "never held the port instead")

    def silent_port_unit(self):
        unit = SilentPortUnit(self.world, self.package, index=len(self.world.units),
                      busy=True)
        self.world.units.append(unit)
        return unit

    def test_a_refused_touch_holds_the_port_silently_until_it_offers(self):
        unit = self.silent_port_unit()
        result = self.wait()
        self.assertEqual(result.report["result"], "installed")
        self.assertEqual(unit.touches, 1)
        self.assertEqual(result.held_open, 1)
        silent = unit.silent[0]
        self.assertTrue(silent.dtr, "DTR stays high")
        self.assertTrue(silent.closed, "the handle is let go")
        self.assertFalse(hasattr(silent, "written"), "nothing was sent")
        appeared = self.world.receivers_at[0]
        claimed = self.receiver_opens(unit)[0]
        # Polled every 0.5 s, plus the updater's 0.2 s settle before it
        # opens the receiver's port.
        self.assertLessEqual(claimed - appeared,
                             rescue.WAIT_POLL_S + sim.updater.SETTLE_S + 1e-6)
        self.assertTrue(any("within 5 minutes" in line for line in self.said))
        self.assertTrue(any(line == rescue.REPLUG_TEXT for line in self.said))

    def test_a_port_that_comes_back_is_opened_again(self):
        unit = self.silent_port_unit()
        self.world.later(60.0, unit.hide)                # unplugged ...
        self.world.later(65.0, lambda: unit.show("application"))
        result = self.wait()
        self.assertEqual(result.report["result"], "installed")
        self.assertEqual(result.held_open, 2)
        self.assertEqual(unit.touches, 1, "the touch is not repeated")

    def test_nothing_on_usb_says_to_replug_and_takes_what_comes(self):
        unit = self.world.add_unit(self.package)
        unit.hide()
        self.world.later(600.0, lambda: unit.show("receiver"))  # no host
        result = self.wait()
        self.assertEqual(result.report["result"], "installed")
        self.assertIn(rescue.REPLUG_TEXT, self.said)
        # The unit is known, and its lock taken, only once it appears.
        self.assertGreaterEqual(self.locks[0].acquired_at, 1600.0)

    def test_it_gives_up_after_the_wait(self):
        unit = self.world.add_unit(self.package, busy=True)
        started = self.world.now
        result = self.wait(wait_s=60.0)
        self.assertTrue(result.timed_out)
        self.assertIsNone(result.report)
        self.assertAlmostEqual(self.world.now - started, 60.0, delta=1.0)
        self.assertIsNotNone(self.locks[0].released_at)
        self.assertEqual(unit.touches, 1)

    def test_the_default_wait_is_30_minutes(self):
        self.world.add_unit(self.package, busy=True)
        started = self.world.now
        result = self.wait()
        self.assertTrue(result.timed_out)
        self.assertAlmostEqual(self.world.now - started, 1800.0, delta=1.0)

    def test_a_refusal_by_the_boot_ends_it(self):
        self.world.add_unit(self.package, state="receiver", accept=False)
        result = self.wait()
        self.assertIsInstance(result.error, sim.updater.ReceiverRejected)

    def test_a_cut_transfer_waits_for_the_receiver_again(self):
        unit = self.world.add_unit(self.package, state="receiver",
                                   cut_after_reads=3)
        real_cut = unit.cut

        def cut_once():
            unit.cut_after_reads = None
            real_cut()
        unit.cut = cut_once
        result = self.wait()
        self.assertEqual(result.report["result"], "installed")
        self.assertEqual(len(unit.boots), 2)

    def test_another_update_holding_the_lock_is_waited_for(self):
        self.world.add_unit(self.package, state="receiver")

        def busy(key):
            lock = FakeLock(self.world, free=False)
            self.locks.append(lock)
            return lock
        result = self.wait(lock_factory=busy, wait_s=120.0)
        self.assertEqual(result.error.reason_code, "locked")
        self.assertTrue(any("Another update" in line for line in self.said))

    def test_two_bridges_need_a_serial(self):
        self.world.add_unit(self.package, uid="0123456789AB")
        self.world.add_unit(self.package, uid="ABCDEF012345")
        result = self.wait()
        self.assertIsInstance(result.error, sim.updater.BridgeAmbiguous)
        unit = self.world.units[1]
        result = self.wait(serial_number=unit.app_serial)
        self.assertEqual(result.report["result"], "installed")
        self.assertEqual(self.locks[-1].key, "ABCDEF0123")

    def test_a_bridge_known_here_but_out_of_sight_needs_a_serial(self):
        # A relay here served 9876543210; only the healthy 0123456789 is in
        # sight: it may not be the one to update.
        self.world.add_unit(self.package)
        result = self.wait(known={"9876543210"})
        self.assertIsInstance(result.error, sim.updater.BridgeAmbiguous)
        self.assertIn("--serial", str(result.error))
        self.assertEqual(self.world.units[0].touches, 0)

    def test_the_one_known_bridge_is_waited_for_by_name(self):
        unit = self.world.add_unit(self.package)
        unit.hide()
        self.world.later(30.0, lambda: unit.show("receiver"))
        result = self.wait(known={KEY})
        self.assertEqual(result.report["result"], "installed")
        self.assertIn("Waiting for bridge %s." % KEY, self.said)
        self.assertLess(self.locks[0].acquired_at, 1030.0, "locked at once")

    def test_the_relays_glance_at_the_lock_is_not_another_update(self):
        self.world.add_unit(self.package, state="receiver")

        class Glanced(FakeLock):
            def acquire(lock, timeout=0.0):
                # The relay holds it for an instant, then lets it go.
                if timeout < 0.1:
                    return False
                self.world.sleep(0.05)
                return FakeLock.acquire(lock, timeout)

        def factory(key):
            lock = Glanced(self.world)
            self.locks.append(lock)
            return lock
        result = self.wait(lock_factory=factory)
        self.assertEqual(result.report["result"], "installed")
        self.assertFalse(any("Another update" in line for line in self.said))

    def test_the_command_line_takes_wait_and_serial(self):
        from cortex_bridge import cli
        args = cli.parser().parse_args(["update", "--wait"])
        self.assertEqual(args.wait, 1800.0)
        args = cli.parser().parse_args(["update", "--wait", "5400",
                                        "--serial", APP])
        self.assertEqual((args.wait, args.serial), (5400.0, APP))
        self.assertIsNone(cli.parser().parse_args(["update"]).wait)


class CommandLineWaitTests(TempDir):
    def run_cli(self, outcome, *extra, activity=("standby", "Idle"),
                state_dirs=None):
        from cortex_bridge import cli
        import contextlib
        import io
        package = os.path.join(self.dir, "bridge-60.oac2")
        Path(package).write_bytes(sim.build_package(version=60))
        args = cli.parser().parse_args([
            "--run-dir", os.path.join(self.dir, "run"), "update", "--file",
            package, "--wait", "90", "--yes"] + list(extra))
        seen = {}

        def waiting(data, **options):
            seen.update(options)
            return outcome
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "printer_activity",
                               return_value=activity), \
                mock.patch.object(cli, "relay_running", return_value=False), \
                mock.patch.object(cli.rescue, "wait_and_update", waiting), \
                mock.patch.object(cli.rescue, "state_dirs",
                                  return_value=state_dirs or []), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = args.func(args)
        return code, out.getvalue(), err.getvalue(), seen

    def test_a_print_is_never_left_without_its_ams(self):
        # --yes skips only the question, never this check.
        for activity in (("printing", "Printing"), ("paused", "Ready"),
                         ("standby", "Printing")):
            code, _out, err, seen = self.run_cli(
                rescue.WaitResult(timed_out=True), activity=activity)
            self.assertEqual(code, 1, activity)
            self.assertEqual(seen, {}, "it did not wait")
            self.assertIn("add --force", err)

    def test_force_waits_during_a_print_and_says_so(self):
        code, out, _err, seen = self.run_cli(
            rescue.WaitResult(timed_out=True), "--force",
            activity=("printing", "Printing"))
        self.assertEqual(code, 1)                    # it timed out
        self.assertEqual(seen["wait_s"], 90.0)
        self.assertIn("The printer is printing (--force): that print loses "
                      "its AMS now.", out)

    def test_an_unverified_install_says_to_check_the_version(self):
        code, out, _err, _seen = self.run_cli(rescue.WaitResult(
            unverified=True))
        self.assertEqual(code, 0)
        self.assertIn("its version could not be read (it was not interrupted "
                      "to find out). Check it with `cortex-bridge.py "
                      "version`.", out)

    def test_installed_but_never_back_exits_3_with_the_replug_advice(self):
        code, _out, err, _seen = self.run_cli(rescue.WaitResult(
            error=real_updater.InstalledNotStarting(
                "installed, never back", reason_code="not-back")))
        self.assertEqual(code, 3)
        self.assertIn("did not come back on USB running it.", err)
        self.assertNotIn("does not start", err)
        self.assertIn("plug it back in: it then offers its update mode within "
                      "10 minutes", err)

    def test_installed_but_not_starting_has_its_own_exit_code(self):
        code, _out, err, _seen = self.run_cli(rescue.WaitResult(
            error=real_updater.InstalledNotStarting("installed, not starting")))
        self.assertEqual(code, 3)
        self.assertIn("does not start it", err)

    def interrupted_cli(self, phase):
        from cortex_bridge import cli
        import contextlib
        import io
        package = os.path.join(self.dir, "bridge-60.oac2")
        Path(package).write_bytes(sim.build_package(version=60))
        args = cli.parser().parse_args([
            "--run-dir", os.path.join(self.dir, "run"), "update", "--file",
            package, "--wait", "--yes"])

        def waiting(data, **options):
            if phase:
                options["progress"](phase, 1, 2)
            raise KeyboardInterrupt
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "printer_activity",
                               return_value=("standby", "Idle")), \
                mock.patch.object(cli, "relay_running", return_value=False), \
                mock.patch.object(cli.rescue, "wait_and_update", waiting), \
                mock.patch.object(cli.rescue, "state_dirs", return_value=[]), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = args.func(args)
        return code, err.getvalue()

    def test_ctrl_c_says_where_it_stopped_and_that_again_is_safe(self):
        for phase, where in ((None, "before anything was sent"),
                             ("authenticating", "before the bridge wrote "
                              "anything"),
                             ("writing", "while the bridge was writing"),
                             ("restarting", "after the bridge had written")):
            code, err = self.interrupted_cli(phase)
            self.assertEqual(code, 130, phase)
            self.assertIn(where, err, phase)
            self.assertIn("Running the update again is safe.", err)
            self.assertNotIn("Traceback", err)

    def test_ctrl_c_in_a_direct_update(self):
        from cortex_bridge import cli
        import contextlib
        import io
        package = Path(self.dir, "bridge-60.oac2")
        package.write_bytes(sim.build_package(version=60))

        def installing(data, *, progress, **options):
            progress("writing", 3, 10)
            raise KeyboardInterrupt
        err = io.StringIO()
        with mock.patch.object(real_updater, "update_bridge_with_retry",
                               installing), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            code = cli.update_direct(package, 60, None)
        self.assertEqual(code, 130)
        self.assertIn("while the bridge was writing the firmware: it stays in "
                      "update mode until an update completes", err.getvalue())

    def test_the_bridges_a_relay_served_are_known(self):
        state = os.path.join(self.dir, "state")
        rescue.save_served(state, "CB*", KEY)
        rescue.save_served(state, "CBAB*", "ABCDEF0123")
        # One served weeks ago (a bridge since replaced) does not count.
        rescue.save_served(state, "CB98*", "9876543210", clock=lambda:
                           time.time() - rescue.SERVED_EXPIRY_S - 60)
        _code, _out, _err, seen = self.run_cli(
            rescue.WaitResult(timed_out=True), state_dirs=[state])
        self.assertEqual(seen["known"], {KEY, "ABCDEF0123"})

    def test_a_wait_that_runs_out_says_to_replug(self):
        code, out, err, seen = self.run_cli(rescue.WaitResult(timed_out=True))
        self.assertEqual(code, 1)
        self.assertEqual(seen["wait_s"], 90.0)
        self.assertIsNone(seen["serial_number"])
        self.assertIn("No update receiver appeared within 2 min", err)
        self.assertIn("plug it back in", err)

    def test_an_install_is_reported(self):
        code, out, err, _seen = self.run_cli(rescue.WaitResult(
            report={"result": "installed", "version": 60,
                    "serial_number": APP}))
        self.assertEqual(code, 0, err)
        self.assertIn("Installed firmware version 60", out)


class ForgetRefusalsTests(TempDir):
    def run_cli(self, *extra):
        from cortex_bridge import cli
        import contextlib
        import io
        args = cli.parser().parse_args(["forget-refusals"] + list(extra))
        out = io.StringIO()
        with mock.patch.object(cli.rescue, "state_dirs",
                               return_value=[self.dir]), \
                contextlib.redirect_stdout(out):
            code = args.func(args)
        return code, out.getvalue()

    def test_it_forgets_one_bridge_or_all(self):
        memory = rescue.RejectionMemory(os.path.join(self.dir,
                                                     rescue.STATE_FILE))
        for serial in (RECEIVER, "9876543210"):
            for _ in range(3):
                memory.record(serial, "aa", rescue.FINAL, "refused", "x")
        code, out = self.run_cli("--serial", APP)
        self.assertEqual(code, 0)
        self.assertIn("Forgot 1 refused firmware package for bridge %s" % APP,
                      out)
        self.assertIsNone(memory.verdict(RECEIVER, "aa"))
        self.assertEqual(memory.verdict("9876543210", "aa")[0], rescue.FINAL)
        code, out = self.run_cli()
        self.assertIn("Forgot 1 refused firmware package:", out)
        code, out = self.run_cli()
        self.assertIn("No refused bridge firmware is remembered.", out)
        self.assertIn("Looked in: %s." % self.dir, out)

    def test_served_bridges_are_forgotten_with_served(self):
        rescue.save_served(self.dir, "CB*", KEY)
        code, out = self.run_cli()
        self.assertEqual(rescue.known_units([self.dir]), {KEY}, "kept")
        code, out = self.run_cli("--served")
        self.assertEqual(code, 0)
        self.assertIn("Forgot 1 served bridge:", out)
        self.assertEqual(rescue.known_units([self.dir]), set())

    @unittest.skipIf(os.geteuid() == 0, "root reads every directory")
    def test_another_users_directory_is_named(self):
        locked = os.path.join(self.dir, "relay")
        os.makedirs(locked)
        os.chmod(locked, 0o000)
        self.addCleanup(os.chmod, locked, 0o700)
        from cortex_bridge import cli
        import contextlib
        import io
        args = cli.parser().parse_args(["forget-refusals"])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli.rescue, "state_dirs",
                               return_value=[locked, self.dir]), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = args.func(args)
        self.assertEqual(code, 1)
        self.assertIn("Looked in: %s (not this user's), %s." % (locked,
                                                               self.dir),
                      out.getvalue())
        self.assertIn("run it as the relay's user or with sudo",
                      err.getvalue())


class SlowCrashUnit(sim.Unit):
    """A bridge that accepts a package whose firmware does not start: three
    failed starts, then its update receiver again, ``return_s`` after the
    install (fault image 53: 25.4 s), and the same after it refuses the same
    package as already installed."""

    def __init__(self, *args, return_s=25.4, **kwargs):
        self.return_s = return_s
        super().__init__(*args, **kwargs)

    def finished(self, accepted):
        self.world.later(0.1, self.hide)
        if accepted:
            self.accept = False           # the version floor moved up
        self.world.later(self.return_s, lambda: self.show("receiver"))


class LateStarterUnit(sim.Unit):
    """A bridge whose new firmware starts after one visit to update mode
    (C-20). ``brief``: the visit is over before the host looks again (a
    failed USB start); else the receiver waits, refuses the same package
    as installed, and the firmware then starts."""

    def __init__(self, *args, brief=False, **kwargs):
        self.brief = brief
        super().__init__(*args, **kwargs)

    def finished(self, accepted):
        self.world.later(0.1, self.hide)
        if accepted:
            self.accept = False
            self.world.later(3.0, lambda: self.show("receiver"))
            if self.brief:
                self.world.later(3.3, self.hide)
                self.world.later(3.5, lambda: self.show("application"))
        else:
            self.world.later(2.5, lambda: self.show("application"))


class GoneAfterInstallUnit(sim.Unit):
    """A bridge whose new firmware has no serial port (or does not start):
    after the install nothing shows on USB, until ``back_s`` later its
    update receiver does (a replug), which then takes the package again and
    starts it; or, with ``refuse_again``, refuses it as installed and shows
    nothing on USB after that either."""

    def __init__(self, *args, back_s=None, refuse_again=False, **kwargs):
        self.back_s = back_s
        self.refuse_again = refuse_again
        self.installs = 0
        super().__init__(*args, **kwargs)

    def finished(self, accepted):
        self.world.later(0.1, self.hide)
        if accepted:
            self.installs += 1
            if self.refuse_again:
                self.accept = False       # the version floor moved up
            if self.installs == 1 and self.back_s is not None:
                self.world.later(self.back_s, lambda: self.show("receiver"))
            elif self.installs > 1:
                self.world.later(1.5, lambda: self.show("application"))


class BackThenCutUnit(sim.Unit):
    """Accepts the first install and comes back in update mode; every later
    attempt is cut after ``cut_at`` reads (in the check pass, or in the
    write pass), and the receiver comes back each time."""

    def __init__(self, *args, cut_at=2, **kwargs):
        self.cut_at = cut_at
        super().__init__(*args, **kwargs)

    def finished(self, accepted):
        self.world.later(0.1, self.hide)
        if accepted:
            self.cut_after_reads = self.cut_at
            self.world.later(3.0, lambda: self.show("receiver"))


class CutOnFirstWriteReplyUnit(sim.Unit):
    """Accepts the first install and comes back in update mode; on every
    later attempt the reply to the boot's first request of the write pass
    does not get through (the port goes as it is written), before the
    updater has reported "writing"."""

    accepted_once = False

    def finished(self, accepted):
        self.world.later(0.1, self.hide)
        if accepted:
            self.accepted_once = True
            self.world.later(3.0, lambda: self.show("receiver"))

    def open(self, device, baudrate, options):
        port = super().open(device, baudrate, options)
        if port is not None and self.state == "receiver" and \
                self.accepted_once:
            replies = [0]
            real_write = port.write

            def write(data):
                replies[0] += 1
                if replies[0] == 8:   # open, six check reads, first write
                    self.cut()
                    raise sim.FakeSerialException("device disconnected")
                return real_write(data)
            port.write = write
        return port


class FirmwareThatDoesNotStartTests(TempDir):
    def world_with(self, return_s=25.4, state="application"):
        world = sim.World(self)
        package = sim.build_package(version=53)
        unit = SlowCrashUnit(world, package, index=0, return_s=return_s,
                             state=state)
        world.units.append(unit)
        return world, package, unit

    def options(self, world):
        return dict(serial_module=world.serial, clock=world.clock,
                    sleep=world.sleep, sysfs_root=world.sysfs)

    def test_a_receiver_back_after_25_s_is_waited_for(self):
        world, package, unit = self.world_with()
        with self.assertRaises(sim.updater.TransferInterrupted) as caught:
            sim.updater.update_bridge(package, **self.options(world))
        self.assertEqual(caught.exception.reason_code, "not-finished")
        self.assertEqual(len(unit.boots), 1)
        # Not back within 40 s: not back.
        world, package, unit = self.world_with(return_s=45.0)
        with self.assertRaises(sim.updater.BridgeNotFound) as caught:
            sim.updater.update_bridge(package, **self.options(world))
        self.assertEqual(caught.exception.reason_code, "did-not-return")
        self.assertIn("within 40 s", str(caught.exception))

    def test_wait_reports_installed_but_not_starting(self):
        world, package, unit = self.world_with()
        said = []
        result = rescue.wait_and_update(
            package, updater=sim.updater, say=said.append,
            lock_factory=lambda key: FakeLock(world), **self.options(world))
        self.assertIsInstance(result.error, sim.updater.InstalledNotStarting)
        self.assertIn("installed version 53, but does not start it",
                      str(result.error))
        self.assertEqual(len(unit.boots), 2, "sent once more, then stopped")
        from cortex_bridge import update_messages
        words = update_messages.explain_exception(result.error, package=53)
        self.assertEqual(words["summary"],
                         "The bridge installed version 53 but does not start "
                         "it: it returned to update mode, and refuses the "
                         "same firmware as installed.")

    def late_starter(self, brief, answers=None):
        """``answers``: what each version read returns in turn (the last one
        repeated); by default 53 while the application runs."""
        world = sim.World(self)
        package = sim.build_package(version=53)
        unit = LateStarterUnit(world, package, index=0, brief=brief)
        world.units.append(unit)
        asked = []

        def version_of(device):
            asked.append(device)
            if answers is not None:
                return answers[min(len(asked), len(answers)) - 1]
            return 53 if unit.state == "application" else None
        result = rescue.wait_and_update(
            package, updater=sim.updater, say=lambda text: None,
            lock_factory=lambda key: FakeLock(world), version_of=version_of,
            **self.options(world))
        return result, unit, asked

    def gone_after_install(self, back_s=None, wait_s=300.0,
                           refuse_again=False, updater=sim.updater):
        world = sim.World(self)
        package = sim.build_package(version=58)
        unit = GoneAfterInstallUnit(world, package, index=0, back_s=back_s,
                                    refuse_again=refuse_again,
                                    state="receiver")
        world.units.append(unit)
        said = []
        result = rescue.wait_and_update(
            package, updater=updater, say=said.append, wait_s=wait_s,
            lock_factory=lambda key: FakeLock(world),
            version_of=lambda device: 58 if unit.state == "application"
            else None, **self.options(world))
        return result, unit, said

    def test_an_install_that_never_comes_back_is_not_called_unfinished(self):
        result, unit, said = self.gone_after_install()
        text = " ".join(said)
        self.assertIn("Firmware version 58 was installed, but the bridge has "
                      "not come back on USB. Still waiting", text)
        self.assertNotIn("did not finish", text)
        # (b) At the end of the wait: installed, not "nothing happened".
        self.assertIsInstance(result.error, sim.updater.InstalledNotStarting)
        self.assertEqual(result.error.reason_code, "not-back")
        self.assertFalse(result.timed_out)
        self.assertIn("installed version 58 during the wait, but did not come "
                      "back on USB running it", str(result.error))
        self.assertNotIn("does not start", str(result.error))
        self.assertIn("plug it back in: it then offers its update receiver "
                      "within 10 minutes", str(result.error))
        self.assertEqual(len(unit.boots), 1)

    def back_then_cut(self, cut_at):
        world = sim.World(self)
        package = sim.build_package(version=58)     # 6 reads a pass
        unit = BackThenCutUnit(world, package, index=0, cut_at=cut_at,
                               state="receiver")
        world.units.append(unit)
        result = rescue.wait_and_update(
            package, updater=sim.updater, say=lambda text: None, wait_s=120.0,
            lock_factory=lambda key: FakeLock(world),
            version_of=lambda device: None, **self.options(world))
        return result, unit

    def test_back_in_update_mode_then_failed_checks_keeps_the_either_or(self):
        # Later attempts are cut in the check pass, before writing: the end
        # of the wait says what the bridge did after the accepted install.
        result, unit = self.back_then_cut(cut_at=2)
        self.assertGreater(len(unit.boots), 2)
        self.assertNotIsInstance(result.error,
                                 sim.updater.InstalledNotStarting)
        self.assertIsInstance(result.error, sim.updater.TransferInterrupted)
        self.assertEqual(result.error.reason_code, "not-finished")
        self.assertIn("either the install did not finish, or the new "
                      "firmware does not start", str(result.error))

    def test_a_later_cut_write_is_not_called_installed(self):
        # A later attempt is cut while writing: the bridge holds a half-
        # written image, so the end of the wait reports the cut.
        result, unit = self.back_then_cut(cut_at=8)
        self.assertGreater(len(unit.boots), 2)
        self.assertNotIsInstance(result.error,
                                 sim.updater.InstalledNotStarting)
        self.assertIsInstance(result.error, sim.updater.TransferInterrupted)
        self.assertEqual(result.error.reason_code, "cut")

    def test_a_cut_on_the_first_write_reply_is_not_called_installed(self):
        world = sim.World(self)
        package = sim.build_package(version=58)
        unit = CutOnFirstWriteReplyUnit(world, package, index=0,
                                        state="receiver")
        world.units.append(unit)
        result = rescue.wait_and_update(
            package, updater=sim.updater, say=lambda text: None, wait_s=120.0,
            lock_factory=lambda key: FakeLock(world),
            version_of=lambda device: None, **self.options(world))
        self.assertGreater(len(unit.boots), 2)
        self.assertNotIsInstance(result.error,
                                 sim.updater.InstalledNotStarting)
        self.assertIsInstance(result.error, sim.updater.TransferInterrupted)
        self.assertEqual(result.error.reason_code, "cut")
        self.assertEqual(result.error.report["passes"], 2)

    def test_a_replug_after_an_install_that_never_came_back(self):
        # Firmware without a serial port: the replug brings the receiver,
        # which refuses the same package as installed, and nothing shows on
        # USB after that either. (The real updater module, so the command
        # line sees its own error classes.)
        result, unit, said = self.gone_after_install(back_s=120.0,
                                                     refuse_again=True,
                                                     wait_s=1800.0,
                                                     updater=real_updater)
        self.assertEqual(len(unit.boots), 2)
        self.assertIsInstance(result.error, real_updater.InstalledNotStarting)
        self.assertEqual(result.error.reason_code, "not-back")
        self.assertIn("already holds version 58", str(result.error))
        self.assertIn("Newer firmware is needed", str(result.error))
        from cortex_bridge import update_messages
        words = update_messages.explain_exception(result.error, package=58)
        self.assertIn("already holds version 58", words["summary"])
        self.assertIn("newer bridge firmware", words["action"])
        code, _out, err, _seen = CommandLineWaitTests.run_cli(self, result)
        self.assertEqual(code, 3)
        self.assertIn("already holds", err)
        self.assertIn("plug it back in", err)

    def test_without_an_earlier_install_that_refusal_stays_a_refusal(self):
        world = sim.World(self)
        package = sim.build_package(version=58)
        unit = GoneAfterInstallUnit(world, package, index=0,
                                    state="receiver")
        unit.accept = False                     # nothing on USB after it
        world.units.append(unit)
        result = rescue.wait_and_update(
            package, updater=real_updater, say=lambda text: None,
            lock_factory=lambda key: FakeLock(world),
            version_of=lambda device: None, **self.options(world))
        self.assertIsInstance(result.error, real_updater.ReceiverRejected)
        self.assertNotIsInstance(result.error,
                                 real_updater.InstalledNotStarting)
        self.assertEqual(result.error.post_state, "unknown")
        code, _out, _err, _seen = CommandLineWaitTests.run_cli(self, result)
        self.assertEqual(code, 1)

    def test_the_wait_goes_on_into_the_next_update_window(self):
        # (c) A replug two minutes later offers the receiver again: it is
        # used within the same wait.
        result, unit, said = self.gone_after_install(back_s=120.0)
        self.assertIsNone(result.error)
        self.assertEqual(result.report["result"], "installed")
        self.assertEqual(len(unit.boots), 2)

    def test_c20_a_brief_visit_then_the_firmware_starts(self):
        result, unit, asked = self.late_starter(brief=True)
        self.assertIsNone(result.error)
        self.assertEqual(result.report["result"], "installed")
        self.assertEqual(result.report["version"], 53)
        self.assertEqual(unit.touches, 1, "the running bridge is not touched "
                         "again")
        self.assertEqual(asked, [unit.app_device])

    def test_c20_a_waiting_receiver_refuses_then_the_firmware_starts(self):
        result, unit, asked = self.late_starter(brief=False)
        self.assertIsNone(result.error)
        self.assertEqual(result.report["result"], "installed")
        self.assertEqual(len(unit.boots), 2)
        self.assertEqual(asked, [unit.app_device])

    def test_a_failed_version_read_is_tried_again_not_touched(self):
        result, unit, asked = self.late_starter(True, [None, None, 53])
        self.assertEqual(result.report["result"], "installed")
        self.assertEqual(unit.touches, 1, "the running bridge is left alone")
        self.assertEqual(len(asked), 3)

    def test_a_version_that_cannot_be_read_ends_unverified(self):
        result, unit, asked = self.late_starter(True, [None])
        self.assertTrue(result.unverified)
        self.assertIsNone(result.error)
        self.assertIsNone(result.report)
        self.assertEqual(unit.touches, 1, "never touched on a guess")
        self.assertEqual(result.held_open, 0, "nor held open")
        self.assertEqual(len(asked), rescue.VERSION_READ_TRIES)

    def test_another_running_version_is_touched(self):
        # It reads as version 48: touched again, then its refusal is read
        # once more (still 48) and stands as a refusal.
        result, unit, asked = self.late_starter(True, [48])
        self.assertEqual(unit.touches, 2)
        self.assertEqual(len(asked), 2)
        self.assertIsInstance(result.error, sim.updater.ReceiverRejected)
        self.assertNotIsInstance(result.error,
                                 sim.updater.InstalledNotStarting)

    def test_installed_not_starting_needs_the_version_check_and_update_mode(
            self):
        U = real_updater

        def refusal(passes, post_state):
            return U.ReceiverRejected("refused", {"passes": passes},
                                      post_state)
        self.assertIsInstance(U.installed_not_starting(
            refusal(1, U.STATE_RECEIVER), 53), U.InstalledNotStarting)
        for passes, post_state in ((0, U.STATE_RECEIVER),
                                   (1, U.STATE_APPLICATION),
                                   (1, "unknown"), (2, U.STATE_RECEIVER)):
            self.assertIsNone(U.installed_not_starting(
                refusal(passes, post_state), 53), (passes, post_state))
        self.assertIsNone(U.installed_not_starting(
            U.TransferInterrupted("cut", {}, U.STATE_RECEIVER), 53))

    def test_a_refusal_without_an_accepted_install_stays_a_refusal(self):
        world = sim.World(self)
        package = sim.build_package(version=53)
        world.add_unit(package, state="receiver", accept=False)
        result = rescue.wait_and_update(
            package, updater=sim.updater, say=lambda text: None,
            lock_factory=lambda key: FakeLock(world), **self.options(world))
        self.assertIsInstance(result.error, sim.updater.ReceiverRejected)
        self.assertNotIsInstance(result.error,
                                 sim.updater.InstalledNotStarting)

    def test_back_in_update_mode_after_an_accepted_install_says_both(self):
        # Fault image 52: accepted and written, then it does not start and
        # the bridge offers its update mode again.
        world = sim.World(self)
        package = sim.build_package(version=52)
        unit = world.add_unit(package, after="receiver")
        options = dict(serial_module=world.serial, clock=world.clock,
                       sleep=world.sleep, sysfs_root=world.sysfs)
        with self.assertRaises(sim.updater.TransferInterrupted) as caught:
            sim.updater.update_bridge_with_retry(package, **options)
        error = caught.exception
        self.assertEqual(error.reason_code, "not-finished")
        self.assertIn("either the install did not finish, or the new "
                      "firmware does not start", str(error))
        self.assertIn("Running the update again is safe", str(error))
        self.assertEqual(len(unit.boots), 1, "not repeated by itself")
        from cortex_bridge import update_messages
        words = update_messages.explain_exception(error, package=52)
        self.assertEqual(words["summary"],
                         "The bridge accepted the firmware but came back in "
                         "update mode: either the install did not finish, or "
                         "the new firmware does not start.")
        self.assertIn("(that is safe)", words["action"])
        self.assertIn("cortex-bridge.py support", words["action"])
        # A cut transfer keeps its own words.
        cut = update_messages.explain("TransferInterrupted",
                                      reason_code="cut")
        self.assertEqual(cut["summary"],
                         "The transfer to the bridge stopped part-way.")


class FindBridgeTests(unittest.TestCase):
    def reason(self, ports, pattern=relay.BRIDGE_SERIAL_PATTERN):
        with self.assertRaises(relay.RelayError) as caught:
            relay.find_bridge(Ports(*ports), serial_pattern=pattern)
        return caught.exception

    def test_a_pinned_relay_speaks_only_of_its_own_receiver(self):
        other = receiver_port("ABCDEF0123")
        self.assertEqual(self.reason([other], APP).reason, "no-bridge")
        self.assertEqual(self.reason([other], "CB01*").reason, "no-bridge")
        self.assertEqual(self.reason([other, receiver_port()], APP).reason,
                         "bridge-in-update-mode")
        self.assertEqual(self.reason([receiver_port()], "CB01*").reason,
                         "bridge-in-update-mode")
        # Not pinned: any receiver, as before.
        self.assertEqual(self.reason([other]).reason, "bridge-in-update-mode")
        self.assertEqual(self.reason([other], None).reason,
                         "bridge-in-update-mode")

    def test_a_fault_is_named_but_not_claimed_by_a_pinned_relay(self):
        fault = comport("/dev/ttyACM7", 0xFE10, "F-BOARD-01",
                        product="Cortex Fault")
        self.assertEqual(self.reason([fault]).reason, "bridge-fault")
        error = self.reason([fault], APP)
        self.assertEqual(error.reason, "no-bridge")
        self.assertIn("F-BOARD-01", str(error))
        self.assertIn("may be this one", str(error))
        # Its own receiver wins over a fault it cannot place.
        self.assertEqual(self.reason([fault, receiver_port()], APP).reason,
                         "bridge-in-update-mode")


class RawFirstOpenTests(unittest.TestCase):
    """The bridge answers within a fraction of a millisecond of the open
    (DTR): a cooked tty would echo that back and turn 0x04 into a line end.
    A pty stands in for the bridge's tty; it starts cooked, with echo."""

    ROSTER = None

    def setUp(self):
        try:
            import serial
        except ImportError:                   # pragma: no cover
            self.skipTest("pyserial is not installed")
        self.serial = serial
        self.master, slave = os.openpty()
        self.name = os.ttyname(slave)
        os.close(slave)
        self.addCleanup(os.close, self.master)
        from cortex_bridge.cortexd import MessageType, VERSION
        self.header = bytes((VERSION, MessageType.ROSTER, 0, 5))
        self.version = VERSION

    def from_master(self, wait=0.3):
        import select
        data = b""
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.master], [], [], 0.02)
            if ready:
                data += os.read(self.master, 256)
        return data

    def read_port(self, port, count, wait=2.0):
        data = b""
        deadline = time.monotonic() + wait
        while len(data) < count and time.monotonic() < deadline:
            data += port.read(count - len(data))
        return data

    def test_bytes_after_the_open_are_kept_whole_and_never_echoed(self):
        for flush in (True, False):
            port = real_updater.raw_first(self.serial.Serial,
                                          self.serial.SerialException,
                                          flush=flush)(self.name, 115200,
                                                       timeout=0.1)
            try:
                message = self.header + b"\x04\x0d\x0a\x03\x7f"
                os.write(self.master, message)
                self.assertEqual(self.read_port(port, len(message)), message)
                self.assertEqual(self.from_master(), b"", "nothing echoed")
            finally:
                port.close()

    def test_a_cooked_tty_mangles_and_echoes(self):
        # What the raw-first open avoids: bytes arriving while the tty is
        # still cooked (here, on purpose, before anything opens it raw).
        fd = os.open(self.name, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            os.write(self.master, self.header + b"\n")
            echoed = self.from_master()
            self.assertTrue(echoed, "a cooked tty echoes to the bridge")
            time.sleep(0.05)
            got = os.read(fd, 64)
            self.assertNotEqual(got[:4], self.header, "0x04 did not survive")
        finally:
            os.close(fd)

    def test_bytes_mangled_before_raw_mode_are_flushed_and_the_roster_comes(
            self):
        # The race: the roster arrives inside the cooked window. With the
        # flush the mangled bytes go, and the bridge's roster a second later
        # (it announces it every second until the host speaks) is read whole.
        import threading
        real_make_raw = real_updater._make_raw

        def late_raw(descriptor):
            os.write(self.master, self.header + b"\x00\x00\x00\x00\x00")
            time.sleep(0.05)              # the line discipline takes it
            real_make_raw(descriptor)
        with mock.patch.object(real_updater, "_make_raw", late_raw):
            port = relay.open_bridge_port(self.serial, self.name)
        try:
            self.from_master(0.05)        # the echo of the cooked window
            self.assertEqual(port.in_waiting, 0, "the mangled bytes are gone")
            threading.Timer(0.3, os.write, (
                self.master, self.header + bytes(5))).start()
            self.assertEqual(relay.wait_for_roster(port, timeout=3.0),
                             self.header)
        finally:
            port.close()

    def test_the_receiver_keeps_the_boots_first_request(self):
        port = None
        try:
            port = real_updater._open_receiver_port(self.serial, self.name)
            request = b"IPGW" + bytes((0, 1, 0, 3)) + bytes(16)
            os.write(self.master, request)
            self.assertEqual(self.read_port(port, len(request)), request)
            self.assertEqual(self.from_master(), b"", "nothing echoed to the "
                             "boot")
        finally:
            if port is not None:
                port.close()


INTERRUPTED_DRIVER = r"""
import os, select, sys, time
sys.path.insert(0, sys.argv[1])
from cortex_bridge import cli, rescue, unit_lock
phase, package, run_dir = sys.argv[2], sys.argv[3], sys.argv[4]

def blocked():
    # The waits of an update: sleeps between polls, reads with a timeout.
    reader, _writer = os.pipe()
    while True:
        select.select([reader], [], [], 0.25)
        time.sleep(0.1)

def waiting(data, *, progress, **options):
    lock = unit_lock.UnitLock("0123456789")
    lock.acquire()
    try:
        if phase == "version-reads":
            progress("restarting", 1, 1)
        elif phase != "waiting":
            progress(phase, 1, 2)
        print("ready", flush=True)
        blocked()
    finally:
        lock.release()

cli.printer_activity = lambda url: ("standby", "Idle")
cli.relay_running = lambda run_dir: False
rescue.wait_and_update = waiting
rescue.state_dirs = lambda *a, **k: []
sys.exit(cli.main(["--run-dir", run_dir, "update", "--file", package,
                   "--wait", "--yes"]))
"""


class InterruptTests(TempDir):
    """`update --wait` stops at every wait: SIGTERM with exit 143, Ctrl-C
    (SIGINT) with 130, each saying where it stopped and leaving the lock
    free. A SIGINT the command was started with ignored (a background job of
    a shell without job control) stays ignored, as Unix expects."""

    PHASES = (("waiting", "before anything was sent"),
              ("authenticating", "before the bridge wrote anything"),
              ("writing", "while the bridge was writing"),
              ("restarting", "after the bridge had written"),
              ("version-reads", "after the bridge had written"))

    def start(self, phase, ignore_sigint=False):
        import signal
        package = os.path.join(self.dir, "bridge-60.oac2")
        Path(package).write_bytes(sim.build_package(version=60))
        env = dict(os.environ, CORTEX_BRIDGE_LOCK_DIR=os.path.join(
            self.dir, "lock"))

        def child_setup():
            # The child starts with the dispositions an interactive shell
            # gives a foreground command, whatever this test runner
            # inherited: a suite started as a background job of a shell
            # without job control has SIGINT ignored, and the child would
            # inherit that (2026-12-03: the Ctrl-C test then timed out).
            if ignore_sigint:
                signal.signal(signal.SIGINT, signal.SIG_IGN)
            else:
                signal.signal(signal.SIGINT, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        child = subprocess.Popen(
            [sys.executable, "-c", INTERRUPTED_DRIVER, str(ROOT), phase,
             package, os.path.join(self.dir, "run")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=env, preexec_fn=child_setup)
        self.addCleanup(child.kill)
        line = ""
        while "ready" not in line:
            line = child.stdout.readline()
            if not line:
                self.fail("the update ended early: %s" % child.stderr.read())
        time.sleep(0.3)
        return child

    def stop(self, child, signum):
        sent = time.monotonic()
        child.send_signal(signum)
        code = child.wait(5)
        took = time.monotonic() - sent
        err = child.stderr.read()
        lock = unit_lock.UnitLock(KEY, directory=os.path.join(self.dir,
                                                              "lock"))
        self.assertTrue(lock.acquire(timeout=0.0), "the lock was released")
        lock.release()
        return code, took, err

    def check_every_wait(self, signum, exit_code):
        for phase, where in self.PHASES:
            code, took, err = self.stop(self.start(phase), signum)
            self.assertEqual(code, exit_code, (phase, err))
            self.assertLessEqual(took, 1.0, phase)
            self.assertIn(where, err, phase)
            self.assertIn("Running the update again is safe.", err)
            self.assertNotIn("Traceback", err)

    def test_sigterm_stops_every_wait_within_a_second(self):
        import signal
        self.check_every_wait(signal.SIGTERM, 143)

    def test_ctrl_c_stops_every_wait_within_a_second(self):
        import signal
        self.check_every_wait(signal.SIGINT, 130)

    def test_an_inherited_ignored_sigint_stays_ignored(self):
        import signal
        child = self.start("writing", ignore_sigint=True)
        child.send_signal(signal.SIGINT)
        with self.assertRaises(subprocess.TimeoutExpired):
            child.wait(1.5)
        code, took, err = self.stop(child, signal.SIGTERM)
        self.assertEqual(code, 143)
        self.assertIn("while the bridge was writing", err)

    def test_the_handlers_are_left_as_they_were(self):
        import signal
        from cortex_bridge import cli
        before = (signal.getsignal(signal.SIGINT),
                  signal.getsignal(signal.SIGTERM))
        args = cli.parser().parse_args(["update", "--file",
                                        os.path.join(self.dir, "missing"),
                                        "--wait", "--yes"])
        import contextlib
        import io
        with contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()):
            args.func(args)
        self.assertEqual((signal.getsignal(signal.SIGINT),
                          signal.getsignal(signal.SIGTERM)), before)


class RosterResyncTests(unittest.TestCase):
    class Bytes(object):
        timeout = 0.25

        def __init__(self, data):
            self.data = bytearray(data)

        def read(self, size):
            chunk = bytes(self.data[:size])
            del self.data[:size]
            return chunk

    class Clock(object):
        def __init__(self):
            self.now = 0.0

        def __call__(self):
            self.now += 0.01
            return self.now

    def setUp(self):
        from cortex_bridge.cortexd import MessageType, VERSION
        self.roster = bytes((VERSION, MessageType.ROSTER, 0, 5))
        self.version = VERSION
        self.kind = MessageType.ROSTER

    def test_a_mangled_first_header_is_noise(self):
        mangled = bytes((0, self.kind, 0, 5)) + b"\x00" * 5
        port = self.Bytes(mangled + self.roster + b"rest")
        self.assertEqual(relay.wait_for_roster(port, clock=self.Clock()),
                         self.roster)
        self.assertEqual(bytes(port.data), b"rest")

    def test_noise_without_a_roster_is_not_our_firmware(self):
        with self.assertRaises(relay.RelayError) as caught:
            relay.wait_for_roster(self.Bytes(b"IPGW" * 4), clock=self.Clock())
        self.assertEqual(caught.exception.reason, "unsupported-firmware")

    def test_a_well_formed_newer_header_is_a_newer_firmware(self):
        newer = bytes((self.version + 1, self.kind, 0, 5))
        with self.assertRaises(relay.RelayError) as caught:
            relay.wait_for_roster(self.Bytes(newer + self.roster),
                                  clock=self.Clock())
        self.assertEqual(caught.exception.reason, "unsupported-firmware")
        self.assertIn("newer than this OpenAMS", str(caught.exception))

    def test_silence_is_no_roster(self):
        with self.assertRaises(relay.RelayError) as caught:
            relay.wait_for_roster(self.Bytes(b""), clock=self.Clock(),
                                  timeout=1.0)
        self.assertEqual(caught.exception.reason, "no-roster")


# ---- an older host meeting bridge 60 --------------------------------------------

class OlderHostTests(TempDir):
    def test_the_updater_needs_nothing_new(self):
        # An OpenAMS without the lock or the rescue code updates bridge 60
        # with the updater it always had: that module imports neither.
        tree = ast.parse((ROOT / "cortex_bridge" / "updater.py").read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        self.assertFalse({"cortex_bridge.unit_lock", "cortex_bridge.rescue",
                          "unit_lock", "rescue"} & imported, imported)

    def test_bridge_60_installs_through_the_old_update_path(self):
        world = sim.World(self)
        package = sim.build_package(version=60, minimum_version=48)
        unit = world.add_unit(package)
        report = world.update(package)
        self.assertEqual(report["result"], "installed")
        self.assertEqual(report["version"], 60)
        self.assertEqual(unit.touches, 1)

    def test_a_relay_install_goes_on_without_a_usable_lock(self):
        blocker = os.path.join(self.dir, "not-a-directory")
        Path(blocker).write_text("")
        with mock.patch.dict(os.environ, {
                "CORTEX_BRIDGE_LOCK_DIR": blocker,
                "STATE_DIRECTORY": os.path.join(self.dir, "state")}):
            args = relay.parser().parse_args([
                "--pty-dir", os.path.join(self.dir, "oams"),
                "--run-dir", os.path.join(self.dir, "run"),
                "--log-file", os.path.join(self.dir, "log.jsonl")])
            bridge = relay.Relay(args, serial_module=object(),
                                 list_ports=Ports())
            bridge.bridge = {"serial": APP}
            installed = []
            stub = types.SimpleNamespace(
                UpdateError=real_updater.UpdateError,
                update_bridge_with_retry=lambda data, **kw:
                installed.append(kw) or {"result": "installed"})
            ours, theirs = socket.socketpair()
            self.addCleanup(theirs.close)
            bridge.update(ours, {"updater": stub, "data": b"x",
                                 "version": 60, "running": 48,
                                 "source": "bundled"})
            self.assertEqual(len(installed), 1)
            lines = [json.loads(line) for line in
                     theirs.makefile().read().splitlines()]
            self.assertTrue(lines[-1]["ok"], lines)
            self.assertTrue(bridge.lock_for(KEY).degraded)


if __name__ == "__main__":
    unittest.main()
