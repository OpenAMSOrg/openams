"""Commands that take the AMS away refuse an unknown print state.

`cortex-bridge.py update` went ahead when Moonraker did not answer (2026-12-04
host review): it read "no print state" as "not printing", but a printer whose
state cannot be read could be printing. Now an unreadable state is refused
with a clear message unless --assume-idle (update, ams-reset-ids, ams-firmware update and listen;
--force keeps its old meanings). Klipper not running at all, which Moonraker reports, is
not a print and is not refused: that is the usual state for a bridge rescue.
"""

import argparse
import contextlib
import io
from pathlib import Path
import sys
import unittest
import urllib.error
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cortex_bridge import cli  # noqa: E402

UNREACHABLE = "Moonraker does not answer at http://127.0.0.1:7125"


class Reached(Exception):
    """Raised by a patched step after the check: the command went on."""


class ProbeTests(unittest.TestCase):
    def probe(self, answer=None, error=None):
        def moonraker(url, path, **kwargs):
            self.assertEqual(path, "/server/info")
            if error is not None:
                raise error
            return answer
        with mock.patch.object(cli, "moonraker", moonraker):
            return cli.printer_state_unknown("http://127.0.0.1:7125")

    def test_moonraker_not_answering_is_unknown(self):
        self.assertEqual(self.probe(error=urllib.error.URLError("refused")),
                         UNREACHABLE)
        self.assertEqual(self.probe(error=OSError("timed out")), UNREACHABLE)

    def test_a_moonraker_error_is_unknown(self):
        error = urllib.error.HTTPError("http://x/server/info", 500, "boom",
                                       None, None)
        self.assertIn("HTTP 500", self.probe(error=error))
        error = urllib.error.HTTPError("http://x/server/info", 401, "auth",
                                       None, None)
        self.assertIn("add it to trusted_clients in moonraker.conf",
                      self.probe(error=error))

    def test_klipper_not_running_is_not_a_print(self):
        for state in ("disconnected", "startup", "error", "shutdown"):
            self.assertIsNone(self.probe(
                {"result": {"klippy_state": state}}), state)

    def test_klipper_ready_but_unreadable_is_unknown(self):
        self.assertIn("could not be read", self.probe(
            {"result": {"klippy_state": "ready"}}))
        self.assertIn("could not be read", self.probe({"result": {}}))


class UpdateTests(unittest.TestCase):
    def run_update(self, *extra, unknown=UNREACHABLE):
        args = cli.parser().parse_args(
            ["update", "--file", "/dev/null", "--yes"] + list(extra))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("cortex_bridge.updater.inspect_package",
                        return_value={"version": 76}), \
                mock.patch.object(Path, "read_bytes", return_value=b"x"), \
                mock.patch.object(cli, "printer_activity",
                                  return_value=(None, None)), \
                mock.patch.object(cli, "printer_state_unknown",
                                  return_value=unknown), \
                mock.patch.object(cli, "relay_running", return_value=False), \
                mock.patch.object(cli, "relay_unreachable",
                                  return_value=None), \
                mock.patch.object(cli, "installed_firmware",
                                  side_effect=Reached), \
                mock.patch.object(cli, "update_wait", side_effect=Reached), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                code = args.func(args)
            except Reached:
                code = "reached"
        return code, out.getvalue() + err.getvalue()

    def test_an_unknown_state_is_refused(self):
        code, text = self.run_update()
        self.assertEqual(code, 1)
        self.assertIn("OpenAMS cannot tell whether the printer is printing: "
                      "Moonraker does not answer", text)
        self.assertIn("Nothing was changed.", text)
        self.assertIn("--assume-idle", text)

    def test_also_with_wait(self):
        code, text = self.run_update("--wait")
        self.assertEqual(code, 1)
        self.assertIn("cannot tell whether the printer is printing", text)

    def test_assume_idle_goes_on_and_says_so(self):
        code, text = self.run_update("--assume-idle")
        self.assertEqual(code, "reached")
        self.assertIn("going on because of --assume-idle", text)
        code, text = self.run_update("--wait", "--assume-idle")
        self.assertEqual(code, "reached")

    def test_force_alone_does_not_override_an_unknown_state(self):
        # --force keeps its one meaning (with --wait: wait during a print).
        self.assertEqual(self.run_update("--force")[0], 1)
        self.assertEqual(self.run_update("--wait", "--force")[0], 1)

    def test_klipper_not_running_goes_on(self):
        code, text = self.run_update(unknown=None)
        self.assertEqual(code, "reached")
        self.assertNotIn("cannot tell", text)


class AmsResetIdsTests(unittest.TestCase):
    def run_reset(self, *extra):
        args = cli.parser().parse_args(["ams-reset-ids", "--yes"] +
                                       list(extra))
        err = io.StringIO()
        with mock.patch.object(cli, "printer_activity",
                               return_value=(None, None)), \
                mock.patch.object(cli, "printer_state_unknown",
                                  return_value=UNREACHABLE), \
                mock.patch.object(cli, "read_status", side_effect=Reached), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            try:
                return args.func(args), err.getvalue()
            except Reached:
                return "reached", err.getvalue()

    def test_refused_unless_forced(self):
        code, text = self.run_reset()
        self.assertEqual(code, 1)
        self.assertIn("cannot tell whether the printer is printing", text)
        self.assertEqual(self.run_reset("--assume-idle")[0], "reached")


class AmsFirmwareUpdateTests(unittest.TestCase):
    def run_amsfw(self, assume_idle):
        args = argparse.Namespace(
            unit="128", resume=False, family=None, version="latest",
            board=None, force=False, yes=True, verbose=False, wait_loader=0,
            run_dir="/nonexistent", moonraker="http://127.0.0.1:7125",
            assume_idle=assume_idle)
        unit = {"uid": "e5", "index": 128, "family": "ams_ht",
                "online": True, "version": "05.00.22.13"}
        image = mock.Mock(version="05.00.22.19", hardware="ht")
        err = io.StringIO()
        with mock.patch.object(cli, "ensure_relay_current",
                               return_value=True), \
                mock.patch.object(cli, "ams_units", return_value=[unit]), \
                mock.patch.object(cli.ams_firmware, "choose",
                                  return_value=[image]), \
                mock.patch.object(cli.ams_firmware, "fetch",
                                  return_value="/x"), \
                mock.patch.object(cli.ams_firmware, "compare",
                                  return_value="update"), \
                mock.patch.object(cli, "printer_state", return_value=None), \
                mock.patch.object(cli, "printer_state_unknown",
                                  return_value=UNREACHABLE), \
                mock.patch.object(cli, "control_request",
                                  side_effect=Reached), \
                mock.patch.object(cli, "confirm", side_effect=Reached), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            try:
                return cli.ams_firmware_update(args, []), err.getvalue()
            except Reached:
                return "reached", err.getvalue()

    def test_refused_unless_assumed_idle(self):
        code, text = self.run_amsfw(False)
        self.assertEqual(code, 1)
        self.assertIn("cannot tell whether the printer is printing", text)
        self.assertIn("--assume-idle", text)
        self.assertEqual(self.run_amsfw(True)[0], "reached")

    def test_the_relay_restart_it_may_need_is_refused_too(self):
        args = argparse.Namespace(run_dir="/nonexistent", yes=True,
                                  moonraker="http://127.0.0.1:7125",
                                  assume_idle=False)
        err = io.StringIO()
        with mock.patch.object(cli, "read_status",
                               return_value={"started": "2026-12-04T10:00"}), \
                mock.patch.object(cli, "relay_lacks", return_value=True), \
                mock.patch.object(cli, "printer_state", return_value=None), \
                mock.patch.object(cli, "printer_state_unknown",
                                  return_value=UNREACHABLE), \
                mock.patch.object(cli, "confirm", side_effect=Reached), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            self.assertFalse(cli.ensure_relay_current(args, "ams_update"))
            args.assume_idle = True
            with self.assertRaises(Reached):
                cli.ensure_relay_current(args, "ams_update")
        self.assertIn("cannot tell whether the printer is printing",
                      err.getvalue())

    def test_the_option_exists(self):
        args = cli.parser().parse_args(["ams-firmware", "update",
                                        "--assume-idle"])
        self.assertTrue(args.assume_idle)


if __name__ == "__main__":
    unittest.main()
