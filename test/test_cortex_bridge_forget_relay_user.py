# SPDX-License-Identifier: MIT
"""forget-refusals finds the relay's state under sudo and as another user (H-18).

On a host upgraded in place there is no /var/lib/cortex-bridge, so the relay
keeps its state under its own user's ~/.local/state. `sudo forget-refusals`
looked only in root's home and said nothing was remembered, and another user
was told the same instead of being sent to the relay's user or sudo
(voron350, C-19). The relay's user is the owner of its run directory."""

from __future__ import annotations

import contextlib
import functools
import io
import os
from pathlib import Path
import pwd
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cortex_bridge import cli, rescue  # noqa: E402

AS_ROOT = os.geteuid() == 0
SHA = "53d8f48f" + "0" * 56


class StateDirsTests(unittest.TestCase):
    def test_the_relay_users_directory_comes_after_the_service_one(self):
        dirs = rescue.state_dirs({"HOME": "/home/amstest"}, passwd_home=None,
                                 service_dir="/var/lib/cortex-bridge",
                                 relay_home=lambda: "/home/pi")
        self.assertEqual(dirs, ["/var/lib/cortex-bridge",
                                "/home/pi/.local/state/cortex-bridge",
                                "/home/amstest/.local/state/cortex-bridge"])

    def test_run_as_the_relays_user_it_is_listed_once(self):
        dirs = rescue.state_dirs({"HOME": "/home/pi"}, passwd_home=None,
                                 service_dir="/var/lib/cortex-bridge",
                                 relay_home=lambda: "/home/pi")
        self.assertEqual(dirs, ["/var/lib/cortex-bridge",
                                "/home/pi/.local/state/cortex-bridge"])

    def test_no_relay_is_the_old_list(self):
        dirs = rescue.state_dirs({"HOME": "/home/pi"}, passwd_home=None,
                                 service_dir="/var/lib/cortex-bridge",
                                 relay_home=lambda: None)
        self.assertEqual(dirs, ["/var/lib/cortex-bridge",
                                "/home/pi/.local/state/cortex-bridge"])

    def test_the_relays_user_is_the_owner_of_its_run_directory(self):
        with tempfile.TemporaryDirectory() as run_dir:
            self.assertEqual(rescue._relay_home(run_dir),
                             pwd.getpwuid(os.getuid()).pw_dir)
        self.assertIsNone(rescue._relay_home("/nonexistent/cortex-bridge"))


class ForgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.relay_home = base / "pi"
        self.relay_state = self.relay_home / ".local" / "state" / "cortex-bridge"
        self.relay_state.mkdir(parents=True)
        memory = rescue.RejectionMemory(str(self.relay_state / rescue.STATE_FILE))
        for _ in range(rescue.REFUSALS_FINAL):
            memory.record("622275506C", SHA, rescue.FINAL, "refused",
                          "while checking the header")
        self.other_home = base / "root"
        self.other_home.mkdir()

    def forget(self, *extra):
        dirs = functools.partial(
            rescue.state_dirs, {"HOME": str(self.other_home)},
            passwd_home=None, service_dir=str(Path(self.tmp.name) / "varlib"),
            relay_home=lambda: str(self.relay_home))
        args = cli.parser().parse_args(["forget-refusals"] + list(extra))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli.rescue, "state_dirs", dirs), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = args.func(args)
        return code, out.getvalue() + err.getvalue()

    def test_another_home_still_finds_the_relays_refusal(self):
        code, text = self.forget()
        self.assertEqual(code, 0, text)
        self.assertIn("Forgot 1 refused firmware package", text)
        self.assertIn(str(self.relay_state), text)
        left = rescue.RejectionMemory(str(self.relay_state / rescue.STATE_FILE))
        self.assertEqual(left.entries, {})

    @unittest.skipIf(AS_ROOT, "root may look into every directory")
    def test_a_private_parent_is_someone_elses_not_nothing(self):
        os.chmod(self.relay_home, 0o000)
        self.addCleanup(os.chmod, self.relay_home, 0o755)
        code, text = self.forget()
        self.assertEqual(code, 1)
        self.assertIn("(not this user's)", text)
        self.assertIn("run it as the relay's user or with sudo", text)


if __name__ == "__main__":
    unittest.main()
