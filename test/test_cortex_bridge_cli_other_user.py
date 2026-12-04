# SPDX-License-Identifier: MIT
"""`update` run by a user who cannot reach the relay (H-17).

The relay runs as its service user and its control socket is 0660 to that
user's group. A login user outside that group could not ask the relay to
install and then failed on the port the relay holds, with the advice to
start the relay that was already running. Now it is told whom to run as,
before anything touches the bridge."""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import pwd
import socket
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "test"))

from cortex_bridge import cli  # noqa: E402
import test_cortex_bridge_updater as sim  # noqa: E402

AS_ROOT = os.geteuid() == 0


class RelaySocket:
    """A listening control socket in a temporary run directory."""

    def __init__(self, run_dir: Path, mode: int):
        run_dir.mkdir(parents=True, exist_ok=True)
        self.path = run_dir / "control.sock"
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(self.path))
        self.sock.listen(1)
        os.chmod(self.path, mode)

    def close(self):
        self.sock.close()


class RelayUnreachableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "run"

    def test_no_socket_is_no_relay(self):
        self.assertIsNone(cli.relay_unreachable(self.run_dir))

    def test_a_socket_this_user_reaches_is_not_unreachable(self):
        relay = RelaySocket(self.run_dir, 0o660)
        self.addCleanup(relay.close)
        self.assertIsNone(cli.relay_unreachable(self.run_dir))

    @unittest.skipIf(AS_ROOT, "root reaches every socket")
    def test_a_socket_this_user_may_not_open_names_its_owner(self):
        relay = RelaySocket(self.run_dir, 0o000)
        self.addCleanup(relay.close)
        self.assertEqual(cli.relay_unreachable(self.run_dir),
                         pwd.getpwuid(os.geteuid()).pw_name)

    def test_a_dead_socket_is_no_relay(self):
        relay = RelaySocket(self.run_dir, 0o660)
        relay.close()                      # the file stays, nobody listens
        self.assertIsNone(cli.relay_unreachable(self.run_dir))


@unittest.skipIf(AS_ROOT, "root reaches every socket")
class UpdateAsAnotherUserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "run"
        self.relay = RelaySocket(self.run_dir, 0o000)
        self.addCleanup(self.relay.close)
        self.package = Path(self.tmp.name) / "bridge-75.oac2"
        self.package.write_bytes(sim.build_package(version=75))

    def run_update(self, *extra):
        args = cli.parser().parse_args([
            "--run-dir", str(self.run_dir), "update", "--file",
            str(self.package), "--yes"] + list(extra))
        touched = mock.Mock(side_effect=AssertionError("the bridge was asked"))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "printer_activity",
                               return_value=("standby", "Ready")), \
                mock.patch.object(cli, "installed_firmware", touched), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = args.func(args)
        return code, out.getvalue() + err.getvalue(), touched

    def test_it_says_whom_to_run_as_and_touches_nothing(self):
        code, text, touched = self.run_update()
        self.assertEqual(code, 1)
        user = pwd.getpwuid(os.geteuid()).pw_name
        self.assertIn("relay belongs to user %s" % user, text)
        self.assertIn("or with sudo", text)
        self.assertIn("Nothing was changed", text)
        self.assertNotIn("Start the relay", text)
        touched.assert_not_called()

    def test_wait_is_refused_the_same_way(self):
        # After an install the relay takes the port back, so --wait's direct
        # follow-up would fail for this user (Fable on dc6a0da2).
        waited = mock.Mock(side_effect=AssertionError("it waited"))
        with mock.patch.object(cli, "update_wait", waited):
            code, text, touched = self.run_update("--wait", "90")
        self.assertEqual(code, 1)
        self.assertIn("or with sudo", text)
        waited.assert_not_called()
        touched.assert_not_called()


if __name__ == "__main__":
    unittest.main()
