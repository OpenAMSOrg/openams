"""The AMS numbering reset through a Cortex Bridge (firmware 42 and later):
the request and its reports, their framing in the relay core, the relay's
"ams_reset_ids" control method, and `cortex-bridge.py ams-reset-ids`."""

import contextlib
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cortex_bridge import ams_firmware, ams_reset, cli, relay  # noqa: E402
from cortex_bridge.cortexd import (  # noqa: E402
    AMS_RESET_REQUEST_PAYLOAD_SIZE, VERSION, CortexCore, Direction, Message,
    MessageType, ProtocolError,
)


def report(status, fmt=1):
    return bytes((fmt, status))


def wire(kind, payload):
    return bytes((VERSION, kind, 0, len(payload))) + payload


class Codec(unittest.TestCase):
    def test_the_request_resets_every_ams(self):
        message = ams_reset.request()
        self.assertEqual(message.kind, MessageType.AMS_RESET_REQUEST)
        self.assertEqual(message.encode(Direction.HOST_TO_BRIDGE),
                         wire(14, b"\x01"))
        self.assertEqual(len(message.payload), AMS_RESET_REQUEST_PAYLOAD_SIZE)

    def test_each_report_status(self):
        expected = {0: ("started", True), 1: ("busy", False),
                    2: ("no-master", False), 3: ("lane-loaded", False),
                    4: ("power-cycle", True)}
        for code, (state, ok) in expected.items():
            decoded = ams_reset.decode(report(code))
            self.assertEqual((decoded["status"], decoded["ok"]), (state, ok))
            self.assertTrue(decoded["message"])
        self.assertEqual(ams_reset.decode(report(4))["message"],
                         ams_reset.POWER_CYCLE_TEXT)
        unknown = ams_reset.decode(report(9))
        self.assertEqual((unknown["status"], unknown["ok"]),
                         ("unknown", False))

    def test_bad_reports(self):
        for bad in (b"\x01", report(0) + b"\0", report(0, fmt=2)):
            with self.assertRaises(ValueError):
                ams_reset.decode(bad)

    def test_supported_only_on_a_running_production_bridge_42(self):
        def status(version, image="production", state="running",
                   known="known"):
            return {"state": state, "bridge": {"image": image},
                    "firmware": {"state": known, "version": version}}
        self.assertTrue(ams_reset.supported(status(42)))
        self.assertTrue(ams_reset.supported(status(50)))
        for bad in (status(41), status(42, image="lab"),
                    status(42, state="connecting"),
                    status(42, known="unknown"), None, {}):
            self.assertFalse(ams_reset.supported(bad), bad)


class Framing(unittest.TestCase):
    def test_sizes_and_directions(self):
        Message.decode(wire(14, b"\x01"), Direction.HOST_TO_BRIDGE)
        Message.decode(wire(15, report(4)), Direction.BRIDGE_TO_HOST)
        for raw, direction in (
                (wire(14, b"\x01\x00"), Direction.HOST_TO_BRIDGE),
                (wire(15, b"\x01"), Direction.BRIDGE_TO_HOST),
                (wire(15, report(0)), Direction.HOST_TO_BRIDGE),
                (wire(14, b"\x01"), Direction.BRIDGE_TO_HOST)):
            with self.assertRaises(ProtocolError):
                Message.decode(raw, direction)

    def test_the_core_hands_reports_over_and_never_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            core = CortexCore(Path(directory) / "dev")
            core.attach(1)
            seen = []
            core.accept(wire(15, report(0)))           # nobody asked
            core.ams_reset_handler = seen.append
            core.accept(wire(15, report(4)))
            self.assertEqual(seen, [report(4)])
            core.ams_reset_handler = lambda payload: 1 / 0
            core.accept(wire(15, report(0)))
            self.assertEqual(core.ams_reset_handler_errors, 1)


class Connection:
    def __init__(self):
        self.lines = []
        self.closed = False

    def sendall(self, data):
        self.lines += [json.loads(x) for x in data.decode().splitlines() if x]

    def close(self):
        self.closed = True


class RelayReset(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        base = Path(self.directory.name)
        self.args = relay.parser().parse_args([
            "--pty-dir", str(base / "pty"), "--run-dir", str(base / "run"),
            "--log-file", str(base / "log.jsonl")])
        self.relay = relay.Relay(self.args, serial_module=None,
                                 list_ports=lambda: [])
        self.relay.core = object()      # a running session
        self.sent = []
        self.daemon = types.SimpleNamespace(send_request=self.sent.append)

    def tearDown(self):
        self.relay.log.close()
        self.relay.control.close()
        self.directory.cleanup()

    def on_firmware(self, version, image="production"):
        self.relay.bridge = {"image": image}
        self.relay.status.set(firmware={"state": "known", "version": version})

    def ask(self, running=True):
        connection = Connection()
        self.relay.request_ams_reset(connection, running=running)
        return connection

    def test_an_older_or_lab_bridge_is_never_sent_the_request(self):
        for version, image in ((41, "production"), (42, "lab")):
            self.on_firmware(version, image)
            connection = self.ask()
            self.assertEqual(connection.lines[0]["error"],
                             "unsupported-firmware")
            self.assertFalse(connection.lines[0]["ok"])
            self.assertTrue(connection.closed)
            self.relay.drive_ams_reset(self.daemon, 0.0)
        self.assertEqual(self.sent, [])
        self.assertIn("42", self.ask().lines[0]["message"])

    def test_no_session(self):
        self.on_firmware(42)
        connection = self.ask(running=False)
        self.assertEqual(connection.lines[0]["error"], "not-connected")
        self.relay.drive_ams_reset(self.daemon, 0.0)
        self.assertEqual(self.sent, [])

    def test_started_then_power_cycle(self):
        self.on_firmware(42)
        connection = self.ask()
        self.relay.drive_ams_reset(self.daemon, 0.0)
        self.assertEqual([m.payload for m in self.sent], [b"\x01"])
        self.assertEqual(self.sent[0].kind, MessageType.AMS_RESET_REQUEST)
        self.relay.accept_ams_reset(report(0))
        self.assertEqual(connection.lines[0]["status"], "started")
        self.assertTrue(connection.lines[0]["ok"])
        self.assertFalse(connection.closed)      # the end is still to come
        self.assertEqual(self.relay.status.state["ams_reset"]["state"],
                         "started")
        # A second request meanwhile is turned down, and nothing is sent.
        second = self.ask()
        self.assertEqual(second.lines[0]["error"], "busy")
        self.relay.accept_ams_reset(report(4))
        last = connection.lines[-1]
        self.assertEqual((last["status"], last["ok"]), ("power-cycle", True))
        self.assertEqual(last["message"], ams_reset.POWER_CYCLE_TEXT)
        self.assertTrue(connection.closed)
        self.assertEqual(self.relay.status.state["ams_reset"]["state"],
                         "power-cycle")
        self.relay.drive_ams_reset(self.daemon, time.monotonic() + 1000.0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(connection.lines), 2)

    def test_each_refusal_says_why(self):
        self.on_firmware(42)
        for code, state in ((1, "busy"), (2, "no-master"),
                            (3, "lane-loaded")):
            connection = self.ask()
            self.relay.drive_ams_reset(self.daemon, 0.0)
            self.relay.accept_ams_reset(report(code))
            line = connection.lines[0]
            self.assertEqual((line["ok"], line["status"], line["error"]),
                             (False, state, state))
            self.assertTrue(connection.closed)
        self.assertEqual(len(self.sent), 3)

    def test_an_unanswered_request_and_an_unfinished_reset_time_out(self):
        self.on_firmware(42)
        silent = self.ask()
        self.relay.drive_ams_reset(self.daemon, 0.0)
        self.relay.drive_ams_reset(
            self.daemon, time.monotonic() + relay.AMS_RESET_ANSWER_WAIT + 1.0)
        self.assertEqual(silent.lines[0]["error"], "no-answer")
        self.assertTrue(silent.closed)
        started = self.ask()
        self.relay.drive_ams_reset(self.daemon, 0.0)
        self.relay.accept_ams_reset(report(0))
        self.relay.drive_ams_reset(
            self.daemon, time.monotonic() + relay.AMS_RESET_ANSWER_WAIT + 1.0)
        self.assertFalse(started.closed)         # waits for the end now
        self.relay.drive_ams_reset(
            self.daemon, time.monotonic() + relay.AMS_RESET_DONE_WAIT + 1.0)
        self.assertEqual(started.lines[-1]["status"], "no-confirmation")
        self.assertTrue(started.closed)

    def test_not_during_an_ams_firmware_update(self):
        self.on_firmware(42)
        self.relay.ams = object()
        self.assertEqual(self.ask().lines[0]["error"], "busy")
        self.relay.drive_ams_reset(self.daemon, 0.0)
        self.assertEqual(self.sent, [])

    def test_the_session_ending_answers_the_waiting(self):
        self.on_firmware(42)
        connection = self.ask()
        self.relay.drive_ams_reset(self.daemon, 0.0)
        self.relay.accept_ams_reset(report(0))
        self.relay.end_ams_reset()
        self.assertEqual(connection.lines[-1]["error"], "not-connected")
        self.assertTrue(connection.closed)
        # A new request is taken again afterwards.
        self.ask()
        self.assertTrue(self.relay.reset_pending)

    def test_the_method_is_dispatched(self):
        self.on_firmware(42)
        connection = Connection()
        self.relay.control.close()
        self.relay.control = types.SimpleNamespace(
            poll=lambda: (connection, {"method": "ams_reset_ids"}),
            close=lambda: None)
        self.relay.serve_control(running=True)
        self.assertTrue(self.relay.reset_pending)


class AskRelay(unittest.TestCase):
    def test_lines_and_the_last_reply(self):
        import socket
        import threading
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "control.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(path))
            server.listen(1)
            received = []

            def serve():
                connection, _ = server.accept()
                received.append(connection.recv(4096))
                for status in ("started", "power-cycle"):
                    connection.sendall((json.dumps(
                        {"event": "ams_reset", "status": status}) + "\n")
                        .encode())
                connection.close()

            thread = threading.Thread(target=serve)
            thread.start()
            seen = []
            last = ams_reset.ask_relay(directory, on_line=seen.append,
                                       timeout=5.0)
            thread.join()
            server.close()
        self.assertEqual(json.loads(received[0]), {"method": "ams_reset_ids"})
        self.assertEqual([line["status"] for line in seen],
                         ["started", "power-cycle"])
        self.assertEqual(last["status"], "power-cycle")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(OSError):
                ams_reset.ask_relay(directory)


class AskNumbers(unittest.TestCase):
    """The AMS numbers on the bridge, from its support snapshot through the
    relay: what the reset shows as "number 0 (was 1)"."""

    def serve(self, reply):
        import socket
        import threading
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(Path(directory.name) / "control.sock"))
        server.listen(1)
        asked = []

        def run():
            connection, _ = server.accept()
            asked.append(json.loads(connection.recv(4096)))
            connection.sendall((json.dumps(reply) + "\n").encode())
            connection.close()
            server.close()

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join)
        return directory.name, asked

    def test_each_unit_with_its_number_and_family(self):
        run_dir, asked = self.serve({"event": "support_snapshot", "ok": True, "snapshot": {"units": [
            {"uid": "aaaaaaaaaaaa", "index": 0, "family": "ams2pro"},
            {"uid": "bbbbbbbbbbbb", "index": 128, "family": "ams_ht"},
            {"uid": "cccccccccccc", "index": 1, "family": "unknown"},
            {"uid": "short", "index": 2}, {"uid": "dddddddddddd", "index": True},
            "not a unit"]}})
        self.assertEqual(ams_reset.ask_numbers(run_dir), {
            "aaaaaaaaaaaa": {"index": 0, "family": "AMS 2 Pro"},
            "bbbbbbbbbbbb": {"index": 128, "family": "AMS HT"},
            "cccccccccccc": {"index": 1, "family": None}})
        self.assertEqual(asked, [{"method": "support_snapshot"}])

    def test_nothing_when_the_bridge_or_the_relay_cannot_say(self):
        run_dir, _ = self.serve({"event": "support_snapshot", "ok": False,
                                 "error": "unsupported-firmware"})
        self.assertEqual(ams_reset.ask_numbers(run_dir), {})
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(ams_reset.ask_numbers(empty), {})


BEFORE = {"state": "running", "bridge": {"image": "production"},
          "firmware": {"state": "known", "version": 42},
          "units": [{"uid": "aaaaaaaaaaaa", "online": True},
                    {"uid": "bbbbbbbbbbbb", "online": True}]}


def snapshot(*rows):
    return {"available": True, "snapshot": {"units": [
        {"uid": uid, "index": index, "family": family, "link": "online"}
        for uid, index, family in rows]}}


class Cli(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.args = cli.parser().parse_args([
            "--run-dir", self.directory.name, "--config-dir",
            self.directory.name, "ams-reset-ids", "--yes"])
        self.statuses = [BEFORE]
        self.snapshots = [snapshot(("aaaaaaaaaaaa", 3, "ams2pro"),
                                   ("bbbbbbbbbbbb", 1, "ams_ht")),
                          snapshot(("bbbbbbbbbbbb", 0, "ams_ht"),
                                   ("aaaaaaaaaaaa", 1, "ams2pro"))]
        self.replies = [{"status": "started", "ok": True},
                        {"status": "power-cycle", "ok": True,
                         "message": ams_reset.POWER_CYCLE_TEXT}]
        self.restarts = []

    def tearDown(self):
        self.directory.cleanup()

    def run_cli(self, *, activity=("standby", "Ready"), back_missing=(),
                interactive=False):
        def ask_relay(run_dir, on_line=None, timeout=0):
            for line in self.replies:
                on_line(line)
            return self.replies[-1]

        def read_status(run_dir):
            return self.statuses[0] if len(self.statuses) == 1 \
                else self.statuses.pop(0)

        seen = {"back": [], "missing": list(back_missing), "extra": [],
                "waited": 42.0}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "printer_activity",
                               return_value=activity), \
                mock.patch.object(cli, "read_status", read_status), \
                mock.patch.object(cli, "status_snapshot",
                                  side_effect=self.snapshots), \
                mock.patch.object(ams_reset, "ask_relay", ask_relay), \
                mock.patch.object(cli, "wait_units_back",
                                  return_value=seen) as back, \
                mock.patch.object(cli, "send_firmware_restart",
                                  side_effect=lambda url: (
                                      self.restarts.append(url) or True)), \
                mock.patch.object(cli, "klipper_after_restart",
                                  return_value=True) as after, \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli.cmd_ams_reset_ids(self.args, sleep=lambda s: None,
                                         clock=lambda: 0.0,
                                         interactive=interactive)
        return code, out.getvalue(), err.getvalue(), back, after

    def test_the_whole_reset(self):
        self.statuses = [BEFORE, dict(BEFORE, units=[])]
        code, out, err, back, after = self.run_cli()
        self.assertEqual(code, 0, err)
        self.assertIn(ams_reset.USER_TEXT, out)
        self.assertIn(ams_reset.POWER_CYCLE_TEXT, out)
        self.assertEqual(back.call_args.kwargs["seconds"],
                         cli.AMS_RESET_BACK_WAIT)
        self.assertEqual(sorted(back.call_args.args[1]),
                         ["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        table = out[out.index("AMS numbering:"):]
        self.assertRegex(table, r"bbbbbbbbbbbb\s+AMS HT\s+index 0 \(was "
                         r"index 1\)")
        self.assertRegex(table, r"aaaaaaaaaaaa\s+AMS 2 Pro\s+index 1 \(was "
                         r"index 3\)")
        self.assertLess(table.index("bbbbbbbbbbbb"),
                        table.index("aaaaaaaaaaaa"))
        self.assertEqual(len(self.restarts), 1)
        self.assertTrue(after.called)
        self.assertIn("2 of 2 AMS back online.", out)

    def test_no_restart_when_a_unit_is_not_back_in_time(self):
        """voron350, bridge 42: the wait ended with the AMS still off, the
        restart left Klipper in "Unable to connect", and it stayed there
        after they came back. Klipper is restarted only once every AMS is
        back."""
        self.statuses = [BEFORE, dict(BEFORE, units=[])]
        self.snapshots[1] = snapshot(("bbbbbbbbbbbb", 0, "ams_ht"))
        code, out, _err, _back, after = self.run_cli(
            back_missing=["aaaaaaaaaaaa"])
        self.assertEqual(code, 1)
        self.assertEqual(self.restarts, [])
        after.assert_not_called()
        self.assertRegex(out, r"aaaaaaaaaaaa\s+AMS 2 Pro\s+not back yet "
                         r"\(was index 3\)")
        self.assertIn("not back yet: aaaaaaaaaaaa", out)
        self.assertIn("switched off and on again", out)
        self.assertIn("Klipper was not restarted", out)
        self.assertIn("When aaaaaaaaaaaa is back, press FIRMWARE RESTART",
                      out)

    def test_at_the_terminal_it_waits_on_for_the_last_unit(self):
        only_b = dict(BEFORE, units=[BEFORE["units"][1]])
        # Gone, then the extended wait reads B only twice, then both.
        self.statuses = [BEFORE, dict(BEFORE, units=[]), only_b, only_b,
                         BEFORE]
        code, out, _err, _back, after = self.run_cli(
            back_missing=["aaaaaaaaaaaa"], interactive=True)
        self.assertEqual(code, 0)
        self.assertIn("Still waiting for aaaaaaaaaaaa", out)
        self.assertIn("  aaaaaaaaaaaa is back", out)
        self.assertIn("2 of 2 AMS back online.", out)
        self.assertEqual(len(self.restarts), 1)
        self.assertTrue(after.called)

    def test_ctrl_c_stops_the_wait_without_a_restart(self):
        self.statuses = [BEFORE, dict(BEFORE, units=[])]
        self.snapshots[1] = snapshot(("bbbbbbbbbbbb", 0, "ams_ht"))
        with mock.patch.object(cli, "wait_rest_back",
                               side_effect=KeyboardInterrupt):
            code, out, _err, _back, after = self.run_cli(
                back_missing=["aaaaaaaaaaaa"], interactive=True)
        self.assertEqual(code, 1)
        self.assertEqual(self.restarts, [])
        after.assert_not_called()
        self.assertIn("Klipper was not restarted", out)

    def test_refused_by_the_bridge(self):
        self.replies = [{"status": "lane-loaded", "ok": False,
                         "message": "filament is loaded"}]
        code, _out, err, back, _after = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("filament is loaded", err)
        back.assert_not_called()
        self.assertEqual(self.restarts, [])

    def test_not_during_a_print_or_on_an_older_bridge(self):
        for activity in (("printing", "Printing"), ("paused", "Ready"),
                         ("standby", "Printing")):
            code, _out, err, _back, _after = self.run_cli(activity=activity)
            self.assertEqual(code, 1)
            self.assertTrue(err)
        self.statuses = [dict(BEFORE, firmware={"state": "known",
                                                "version": 41})]
        code, _out, err, _back, _after = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("42", err)
        self.assertEqual(self.restarts, [])

    def test_the_parser_knows_the_command(self):
        self.assertIs(self.args.func, cli.cmd_ams_reset_ids)
        self.assertTrue(self.args.yes)


class Numbering(unittest.TestCase):
    def test_lines(self):
        before = {"a": {"uid": "a", "index": 2, "family": "ams1"}}
        after = {"a": {"uid": "a", "index": 0, "family": "ams1"},
                 "b": {"uid": "b", "index": 1, "family": None}}
        lines = cli.numbering_lines(before, after, ["a", "c"])
        self.assertEqual(lines[0], "AMS numbering:")
        self.assertIn("index 0 (was index 2)", lines[1])
        self.assertIn("index 1 (was unknown)", lines[2])
        self.assertIn("not back yet (was unknown)", lines[3])
        self.assertIn("status", cli.numbering_lines({}, {})[0])

    def test_wait_units_gone(self):
        statuses = [BEFORE, dict(BEFORE, units=[BEFORE["units"][0]]),
                    dict(BEFORE, units=[])]
        clock = [0.0]
        with mock.patch.object(cli, "read_status",
                               side_effect=lambda run_dir: statuses.pop(0)):
            still = cli.wait_units_gone(
                Path("."), ["aaaaaaaaaaaa", "bbbbbbbbbbbb"], seconds=30,
                sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                clock=lambda: clock[0])
        self.assertEqual(still, [])
        self.assertEqual(clock[0], 2.0)


class UpdaterAfterReset(unittest.TestCase):
    """`ams-firmware update` reads the units from the bridge each time; no
    index is kept from an earlier run."""

    def test_the_units_come_from_a_fresh_snapshot_each_time(self):
        args = types.SimpleNamespace(run_dir=".")
        snapshots = [snapshot(("aaaaaaaaaaaa", 3, "ams2pro")),
                     snapshot(("aaaaaaaaaaaa", 0, "ams2pro"))]
        with mock.patch.object(cli, "status_snapshot",
                               side_effect=snapshots):
            first = cli.ams_units(args)
            second = cli.ams_units(args)
        self.assertEqual((first[0]["index"], second[0]["index"]), (3, 0))
        unit, _why = cli.pick_unit(second, "0")
        self.assertEqual(unit["uid"], "aaaaaaaaaaaa")
        self.assertEqual(
            ams_firmware.units_from_snapshot(snapshots[1]["snapshot"])[0]
            ["index"], 0)


class Docs(unittest.TestCase):
    def test_the_guide_quotes_the_user_text(self):
        """The text lives in cortex_bridge/ams_reset.py; the guide quotes it
        and must follow when it changes."""
        guide = (ROOT / "docs" / "guide" / "ams-numbering.md").read_text()
        quoted = " ".join(line[1:].strip() for line in guide.splitlines()
                          if line.startswith(">"))
        self.assertIn(ams_reset.USER_TEXT, quoted)
        self.assertIsNone(re.search(r"\b(frame|broadcast|0x[0-9a-f]+)\b",
                                    guide, re.I))


if __name__ == "__main__":
    unittest.main()
