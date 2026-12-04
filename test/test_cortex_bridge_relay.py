"""The Cortex Bridge relay: roster wait, bridge discovery, and a whole session.

The session tests stand a socket pair in for the bridge's USB serial port, so
they exercise the real cortexd routing, the PTY links, the status file and
the control socket without hardware.
"""

import json
import os
from pathlib import Path
import queue
import signal
import socket
import struct
import sys
import tempfile
import termios
import threading
import time
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The unit locks and the rescue memory of the relays built here live in a
# temporary directory, never in /run/lock or the home directory.
_SCRATCH = tempfile.mkdtemp(prefix="cortex-bridge-relay-test-")
os.environ["CORTEX_BRIDGE_LOCK_DIR"] = os.path.join(_SCRATCH, "lock")
os.environ["STATE_DIRECTORY"] = os.path.join(_SCRATCH, "state")

import cortex_bridge  # noqa: E402
from cortex_bridge import relay  # noqa: E402
from cortex_bridge.cortexd import (  # noqa: E402
    CleartextMuxTransport,
    Direction,
    Message,
    MessageType,
    NodeStatus,
    ROSTER_PAYLOAD_SIZE,
    VERSION,
    make_node_data,
    make_roster,
)

UID = bytes.fromhex("0a1b2c3d4e5f")


def klipper_frame(sequence=0x10, payload=b"\x01\x00\x28"):
    """A well-formed Klipper message block (CRC is not checked by cortexd)."""
    length = 2 + len(payload) + 3
    return bytes((length, sequence)) + payload + b"\x00\x00\x7e"


def identity_report(token, version=7, status=0, boot_abi=6, genuine=0,
                    reset_flags=0x08, uptime_ms=1234):
    """An identity report payload as production bridge firmware sends it."""
    if status:
        return bytes(token) + bytes((status,))
    body = bytes((1, 1)) + version.to_bytes(4, "big") + \
        boot_abi.to_bytes(2, "big") + bytes((genuine, reset_flags)) + \
        uptime_ms.to_bytes(4, "big") + bytes(9 + 12 + 156)
    return bytes(token) + b"\x00" + body


class BytesPort:
    """Reads a fixed byte string, then behaves like an idle serial port."""

    timeout = 0.25

    def __init__(self, data):
        self.incoming = bytearray(data)
        self.output = bytearray()

    def read(self, length):
        chunk = bytes(self.incoming[:length])
        del self.incoming[:length]
        return chunk

    def write(self, data):
        self.output.extend(data)
        return len(data)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 1.0
        return self.now


def comport(device, pid, serial, manufacturer="SiForge",
            product="Cortex Bridge", vid=0x1A86):
    return types.SimpleNamespace(device=device, vid=vid, pid=pid,
                                 serial_number=serial,
                                 manufacturer=manufacturer, product=product)


def list_ports_of(*ports):
    return types.SimpleNamespace(comports=lambda: list(ports))


class RosterWaitTests(unittest.TestCase):
    def test_roster_header_is_returned_and_nothing_is_written(self):
        prefix = bytes((VERSION, MessageType.ROSTER, 0, 5))
        port = BytesPort(prefix + b"rest")
        self.assertEqual(relay.wait_for_roster(port, clock=Clock()), prefix)
        self.assertEqual(port.output, b"")

    def test_header_may_arrive_in_pieces(self):
        prefix = bytes((VERSION, MessageType.ROSTER, 0, 5))

        class Trickle(BytesPort):
            def read(self, length):
                return super().read(1)

        self.assertEqual(relay.wait_for_roster(Trickle(prefix),
                                               clock=Clock()), prefix)

    def test_anything_else_is_rejected_without_a_reply(self):
        for data in (b"IPGW", bytes((3, 1, 0, 5)),
                     bytes((VERSION, MessageType.NODE_DATA, 0, 9)),
                     bytes((VERSION, MessageType.ROSTER, 0,
                            ROSTER_PAYLOAD_SIZE + 1))):
            port = BytesPort(data)
            with self.assertRaises(relay.RelayError) as caught:
                relay.wait_for_roster(port, clock=Clock())
            self.assertEqual(caught.exception.reason, "unsupported-firmware")
            self.assertEqual(port.output, b"")

    def test_silent_bridge_times_out(self):
        with self.assertRaises(relay.RelayError) as caught:
            relay.wait_for_roster(BytesPort(b""), clock=Clock(), timeout=5.0)
        self.assertEqual(caught.exception.reason, "no-roster")


class FindBridgeTests(unittest.TestCase):
    def test_the_one_running_bridge_is_found(self):
        ports = list_ports_of(
            comport("/dev/ttyACM0", 0x55D3, "x"),
            comport("/dev/ttyACM1", 0xFE11, "CB0123456789AB"))
        bridge = relay.find_bridge(ports)
        self.assertEqual(bridge["device"], "/dev/ttyACM1")
        self.assertEqual(bridge["serial"], "CB0123456789AB")

    def test_serial_pattern_selects_one_of_several(self):
        ports = list_ports_of(
            comport("/dev/ttyACM1", 0xFE11, "CB0000000000AA"),
            comport("/dev/ttyACM2", 0xFE11, "CB0000000000BB"))
        with self.assertRaises(relay.RelayError) as caught:
            relay.find_bridge(ports)
        self.assertEqual(caught.exception.reason, "several-bridges")
        bridge = relay.find_bridge(ports, serial_pattern="CB*BB")
        self.assertEqual(bridge["device"], "/dev/ttyACM2")

    def test_the_reason_names_what_is_wrong(self):
        cases = (
            ((), "no-bridge"),
            ((comport("/dev/ttyACM0", 0xFE10, "", product="Cortex Updater"),),
             "bridge-in-update-mode"),
            ((comport("/dev/ttyACM0", 0xFE10, "F-BOARD-01",
                      product="Cortex Fault"),), "bridge-fault"),
            ((comport("/dev/ttyACM0", 0xFE11, "XX0000"),), "no-bridge"),
        )
        for ports, reason in cases:
            with self.assertRaises(relay.RelayError) as caught:
                relay.find_bridge(list_ports_of(*ports))
            self.assertEqual(caught.exception.reason, reason, ports)


class SocketPort:
    """The relay's end of a socket pair, with the pyserial surface it uses."""

    def __init__(self, sock):
        self.sock = sock
        self.timeout = 0.25
        self.write_timeout = 5

    def fileno(self):
        return self.sock.fileno()

    def read(self, length):
        if self.timeout == 0:
            self.sock.setblocking(False)
        else:
            self.sock.settimeout(self.timeout)
        try:
            data = self.sock.recv(length)
        except (BlockingIOError, socket.timeout):
            return b""
        if not data:
            raise OSError("the bridge disconnected")
        return data

    def write(self, data):
        self.sock.setblocking(False)
        try:
            return self.sock.send(data)
        except BlockingIOError:
            return 0

    def flush(self):
        pass

    def close(self):
        self.sock.close()


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.pty_dir = base / "oams"
        self.run_dir = base / "run"
        self.log_file = base / "logs" / "cortex-bridge.jsonl"
        self.bridge_side, relay_side = socket.socketpair()
        self.relay_port = SocketPort(relay_side)
        serial_module = types.SimpleNamespace(
            Serial=lambda *args, **kwargs: self.relay_port)
        ports = list_ports_of(comport("/dev/ttyACM9", 0xFE11,
                                      "CB0123456789AB"))
        args = relay.parser().parse_args([
            "--pty-dir", str(self.pty_dir), "--run-dir", str(self.run_dir),
            "--log-file", str(self.log_file)])
        self.relay = relay.Relay(args, serial_module=serial_module,
                                 list_ports=ports)
        self.stopped = threading.Event()

        def idle(_seconds):
            # The test ends the relay once its session is over.
            raise relay.RelayStop()

        self.relay.idle = idle
        self.thread = threading.Thread(target=self.run_relay, daemon=True)

    def run_relay(self):
        try:
            self.relay.run()
        except relay.RelayStop:
            pass
        finally:
            self.stopped.set()

    def tearDown(self):
        try:
            self.bridge_side.close()
        except OSError:
            pass
        self.stopped.wait(5)
        self.tmp.cleanup()

    def send_from_bridge(self, message):
        self.bridge_side.sendall(message.encode(Direction.BRIDGE_TO_HOST))

    def wait_for(self, condition, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.02)
        self.fail("condition not met in %.1f s" % timeout)

    def status(self):
        try:
            return json.loads((self.run_dir / "status.json").read_text())
        except (OSError, ValueError):
            return {}

    def read_one_message(self, timeout=5.0):
        self.bridge_side.settimeout(timeout)
        header = b""
        while len(header) < 4:
            header += self.bridge_side.recv(4 - len(header))
        length = int.from_bytes(header[2:4], "big")
        body = b""
        while len(body) < length:
            body += self.bridge_side.recv(length - len(body))
        return Message.decode(header + body, Direction.HOST_TO_BRIDGE)

    def read_bridge_message(self, timeout=5.0,
                            kind=MessageType.HOST_DATA):
        """The next message of ``kind``; identity requests from the relay
        are skipped unless they are what the test waits for."""
        deadline = time.monotonic() + timeout
        while True:
            message = self.read_one_message(
                max(0.1, deadline - time.monotonic()))
            if message.kind == kind:
                return message
            if message.kind != MessageType.IDENTITY_REQUEST:
                self.fail("unexpected %s message" % message.kind.name)

    def answer_identity(self, version=7, status=0):
        request = self.read_bridge_message(
            kind=MessageType.IDENTITY_REQUEST)
        self.send_from_bridge(Message(MessageType.IDENTITY_REPORT,
                                      identity_report(request.payload,
                                                      version, status)))
        return request

    def answer_identities(self, statuses=(0,), version=7, attest=(0,)):
        """Answer every identity request from a thread until the session
        ends, as the bridge does: the relay asks whether it is busy before
        it leaves the session for an update. ``statuses`` are the answers
        in turn, the last one repeated (0 is a report, 4 Busy); ``attest``
        the same for attestation requests (bridge 38 on). Returns the list
        the answered statuses go to, attestations as ("attest", status)."""
        answered = []
        statuses = list(statuses)
        attest = list(attest)
        attested = []

        def read_exact(count):
            data = b""
            while len(data) < count:
                chunk = self.bridge_side.recv(count - len(data))
                if not chunk:
                    raise EOFError
                data += chunk
            return data

        def serve():
            self.bridge_side.settimeout(15)
            try:
                while True:
                    header = read_exact(4)
                    body = read_exact(int.from_bytes(header[2:4], "big"))
                    message = Message.decode(header + body,
                                             Direction.HOST_TO_BRIDGE)
                    if message.kind == MessageType.ATTEST_REQUEST:
                        status = attest[min(len(attested), len(attest) - 1)]
                        attested.append(status)
                        answered.append(("attest", status))
                        self.send_from_bridge(Message(
                            MessageType.ATTEST_RESPONSE,
                            message.payload[:4] + bytes((status,)) +
                            (bytes(64) if status == 0 else b"")))
                        continue
                    if message.kind != MessageType.IDENTITY_REQUEST:
                        continue
                    status = statuses[min(
                        len(answered) - len(attested), len(statuses) - 1)]
                    answered.append(status)
                    self.send_from_bridge(Message(
                        MessageType.IDENTITY_REPORT,
                        identity_report(message.payload, version, status)))
            except (OSError, EOFError, ValueError):
                return
        threading.Thread(target=serve, daemon=True).start()
        return answered

    def update_request(self, path):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(10)
            client.connect(str(self.run_dir / "control.sock"))
            client.sendall(json.dumps(
                {"method": "update", "file": str(path)}).encode() + b"\n")
            return [json.loads(line) for line in client.makefile()]

    def start_session(self):
        self.thread.start()
        self.send_from_bridge(make_roster(1, [NodeStatus(UID, True)]))
        link = self.pty_dir / UID.hex()
        self.wait_for(link.is_symlink)
        self.wait_for(lambda: self.status().get("state") == "running" and
                      self.status().get("units", [{}])[0].get("online"))
        return link

    def test_klipper_traffic_crosses_the_relay_both_ways(self):
        link = self.start_session()
        pty = os.open(str(link), os.O_RDWR | os.O_NOCTTY)
        try:
            frame = klipper_frame()
            os.write(pty, frame)
            message = self.read_bridge_message()
            self.assertEqual(message.kind, MessageType.HOST_DATA)
            self.assertEqual(message.payload, UID + frame)

            reply = klipper_frame(0x11, b"\x00\x00\x00")
            self.send_from_bridge(make_node_data(UID, 1, reply))
            received = b""
            deadline = time.monotonic() + 5
            while len(received) < len(reply) and time.monotonic() < deadline:
                received += os.read(pty, 64)
            self.assertEqual(received, reply)
        finally:
            os.close(pty)
        status = self.status()
        self.assertEqual(status["bridge"]["serial"], "CB0123456789AB")
        self.assertEqual(status["bridge"]["image"], "production")
        self.bridge_side.close()
        self.assertTrue(self.stopped.wait(5))
        self.assertFalse(link.exists(), "PTY links are removed on stop")
        records = [json.loads(line) for line in
                   self.log_file.read_text().splitlines()]
        names = [record["record"] for record in records]
        for expected in ("service_start", "runtime_started", "node_created",
                         "runtime_roster", "service_stop"):
            self.assertIn(expected, names)
        self.assertNotIn(frame.hex(), self.log_file.read_text())

    def test_control_socket_reports_status(self):
        self.start_session()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(str(self.run_dir / "control.sock"))
            client.sendall(b'{"method": "status"}\n')
            reply = json.loads(client.makefile().readline())
        self.assertEqual(reply["event"], "status")
        self.assertEqual(reply["units"][0]["uid"], UID.hex())
        self.assertTrue(reply["units"][0]["online"])
        # The code it runs, so an OpenAMS update that changes it is noticed.
        from cortex_bridge import code_version
        self.assertIn("cortex_bridge/relay.py", reply["code"]["files"])
        self.assertIs(code_version.outdated(reply), False)
        self.assertFalse(reply["ams_update"])

    def test_update_request_releases_the_port_and_runs_the_updater(self):
        calls = []

        class PackageRefused(Exception):
            pass

        def update_bridge(data, **kwargs):
            # The session must be gone: the relay no longer holds the port.
            calls.append((data, kwargs, self.relay_port.sock.fileno()))
            kwargs["progress"]("writing", 10, 20)
            return {"result": "installed"}

        fake = types.SimpleNamespace(
            PackageRefused=PackageRefused,
            inspect_package=lambda data: {"version": 7},
            update_bridge=update_bridge,
            update_bridge_with_retry=lambda data, on_retry=None, **kw:
                update_bridge(data, **kw))
        package = Path(self.tmp.name) / "bridge-7.oac2"
        package.write_bytes(b"OAC2-test")
        self.start_session()
        self.answer_identities()
        with mock.patch.dict(sys.modules, {"cortex_bridge.updater": fake}), \
                mock.patch.object(cortex_bridge, "updater", fake,
                                  create=True):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(10)
                client.connect(str(self.run_dir / "control.sock"))
                client.sendall(json.dumps(
                    {"method": "update", "file": str(package)}).encode() +
                    b"\n")
                lines = [json.loads(line) for line in client.makefile()]
        events = [line["event"] for line in lines]
        self.assertEqual(events, ["accepted", "progress", "result"])
        self.assertTrue(lines[-1]["ok"])
        self.assertEqual(len(calls), 1)
        data, kwargs, fileno = calls[0]
        self.assertEqual(data, b"OAC2-test")
        self.assertEqual(kwargs["serial_number"], "CB0123456789AB")
        self.assertEqual(fileno, -1, "the bridge port was closed first")
        self.assertEqual(self.status()["update"]["result"], "installed")

    # -- the firmware version ----------------------------------------------

    def use_manufacturer(self, manufacturer):
        """Rebuild the relay (before it starts) for another USB string."""
        self.relay.log.close()
        self.relay.control.close()
        serial_module = types.SimpleNamespace(
            Serial=lambda *args, **kwargs: self.relay_port)
        args = relay.parser().parse_args([
            "--pty-dir", str(self.pty_dir), "--run-dir", str(self.run_dir),
            "--log-file", str(self.log_file)])
        self.relay = relay.Relay(args, serial_module=serial_module,
                                 list_ports=list_ports_of(comport(
                                     "/dev/ttyACM9", 0xFE11, "CB0123456789AB",
                                     manufacturer=manufacturer)))
        self.relay.idle = lambda _seconds: (_ for _ in ()).throw(
            relay.RelayStop())

    def firmware(self):
        return self.status().get("firmware") or {}

    def fake_updater(self, version, calls, error=None):
        class PackageRefused(Exception):
            pass

        def update_bridge(data, **kwargs):
            calls.append(data)
            if error is not None:
                raise error
            return {"result": "installed"}

        return types.SimpleNamespace(
            PackageRefused=PackageRefused,
            inspect_package=lambda data: {"version": version},
            update_bridge=update_bridge,
            update_bridge_with_retry=lambda data, on_retry=None, **kw:
                update_bridge(data, **kw))

    def run_update(self, fake, path, statuses=(0,)):
        self.answered = self.answer_identities(statuses, version=4)
        with mock.patch.dict(sys.modules, {"cortex_bridge.updater": fake}), \
                mock.patch.object(cortex_bridge, "updater", fake,
                                  create=True):
            return self.update_request(path)

    def test_a_busy_bridge_turns_the_update_down_with_nothing_touched(self):
        # An AMS operation is active (a loaded lane's follower, say): the
        # bridge would refuse update mode, and leaving the session for it
        # would cost Klipper its AMS. The relay asks first.
        self.start_session()
        self.answer_identity(version=4)
        self.wait_for(lambda: self.firmware().get("version") == 4)
        calls = []
        package = Path(self.tmp.name) / "bridge-7.oac2"
        package.write_bytes(b"OAC2-test")
        lines = self.run_update(self.fake_updater(7, calls), package,
                                statuses=(4,))
        self.assertEqual([line["event"] for line in lines], ["result"],
                         "never accepted: the session was not left")
        result = lines[-1]
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "BridgeBusy")
        self.assertIn("Klipper keeps its AMS", result["outcome"])
        self.assertEqual(calls, [])
        self.assertEqual(self.answered, [4, 4], "Busy twice means busy")
        self.session_still_up()
        records = [json.loads(line) for line in
                   self.log_file.read_text().splitlines()]
        self.assertNotIn("runtime_detach", [r["record"] for r in records])
        self.assertIn(("refused", "bridge-busy"),
                      [(r.get("result"), r.get("reason")) for r in records
                       if r["record"] == "update_result"])

    def test_one_busy_answer_then_idle_lets_the_update_run(self):
        self.start_session()
        self.answer_identity(version=4)
        self.wait_for(lambda: self.firmware().get("version") == 4)
        calls = []
        package = Path(self.tmp.name) / "bridge-7.oac2"
        package.write_bytes(b"OAC2-test")
        lines = self.run_update(self.fake_updater(7, calls), package,
                                statuses=(4, 0))
        self.assertTrue(lines[-1]["ok"], lines[-1])
        self.assertEqual(len(calls), 1)

    def ask_busy(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(15)
            client.connect(str(self.run_dir / "control.sock"))
            client.sendall(b'{"method": "bridge_busy"}\n')
            return json.loads(client.makefile().readline())

    def test_the_busy_question_answers_busy_or_idle(self):
        self.start_session()
        self.answer_identity(version=4, status=4)     # busy at the start
        self.wait_for(lambda: self.firmware().get("reason") == "busy")
        answered = self.answer_identities((4, 4, 0), version=4)
        reply = self.ask_busy()
        self.assertEqual((reply["ok"], reply["busy"]), (True, True))
        reply = self.ask_busy()
        self.assertEqual((reply["ok"], reply["busy"]), (True, False))
        self.assertEqual(reply["version"], 4)
        # The idle answer is a whole report: the session's version too.
        self.wait_for(lambda: self.firmware().get("version") == 4)
        self.assertGreaterEqual(len(answered), 3)

    def test_a_38_bridge_is_asked_by_attestation(self):
        # From bridge 38 the identity is answered during an AMS operation;
        # the attestation still says Busy then.
        self.start_session()
        self.answer_identity(version=38)
        self.wait_for(lambda: self.firmware().get("version") == 38)
        answered = self.answer_identities((0,), version=38, attest=(4,))
        reply = self.ask_busy()
        self.assertEqual((reply["ok"], reply["busy"], reply["probe"]),
                         (True, True, "attest"))
        self.assertEqual(answered, [("attest", 4)] * 3,
                         "three Busy answers, no identity asked")

    def test_an_idle_38_bridge_reads_idle_after_a_rate_limit(self):
        self.start_session()
        self.answer_identity(version=38)
        self.wait_for(lambda: self.firmware().get("version") == 38)
        answered = self.answer_identities((0,), version=38, attest=(1, 0))
        reply = self.ask_busy()
        self.assertEqual((reply["ok"], reply["busy"]), (True, False))
        self.assertEqual(answered, [("attest", 1), ("attest", 0)])

    def test_a_lab_bridge_is_never_asked_whether_it_is_busy(self):
        self.use_manufacturer("OpenAMS")
        self.start_session()
        reply = self.ask_busy()
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"], "not-production")
        self.assert_nothing_sent()

    def test_a_production_bridge_reports_its_version(self):
        self.start_session()
        request = self.answer_identity(version=7)
        self.assertEqual(len(request.payload), 4)
        self.wait_for(lambda: self.firmware().get("state") == "known")
        firmware = self.firmware()
        self.assertEqual(firmware["version"], 7)
        self.assertEqual(firmware["boot_abi"], 6)
        self.assertEqual(firmware["genuine"], "passed")
        self.assertEqual(firmware["reset_cause"], "power-on")
        self.wait_for(lambda: "bridge_identity" in self.log_file.read_text())
        records = [json.loads(line) for line in
                   self.log_file.read_text().splitlines()]
        identity = [r for r in records if r["record"] == "bridge_identity"]
        self.assertEqual(identity[0]["firmware_version"], 7)
        self.assertEqual(identity[0]["result"], "known")

    def test_a_busy_bridge_is_asked_again(self):
        self.start_session()
        self.answer_identity(status=4)
        self.wait_for(lambda: self.firmware().get("reason") == "busy")
        self.assertEqual(self.firmware()["state"], "querying")
        self.answer_identity(version=7)
        self.wait_for(lambda: self.firmware().get("version") == 7)

    def test_a_lab_bridge_is_never_asked(self):
        self.use_manufacturer("OpenAMS")
        self.start_session()
        self.assertEqual(self.firmware()["state"], "unavailable")
        self.assertEqual(self.firmware()["reason"], "lab-firmware")
        with self.assertRaises(socket.timeout):
            self.read_one_message(timeout=1.5)

    def session_still_up(self):
        self.assertNotEqual(self.relay_port.sock.fileno(), -1,
                            "the session kept the bridge's port")
        self.assertEqual(self.status()["state"], "running")

    def test_updating_to_the_running_version_keeps_the_session(self):
        self.start_session()
        self.answer_identity(version=7)
        self.wait_for(lambda: self.firmware().get("version") == 7)
        calls = []
        package = Path(self.tmp.name) / "bridge-7.oac2"
        package.write_bytes(b"OAC2-test")
        lines = self.run_update(self.fake_updater(7, calls), package)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0]["ok"])
        self.assertFalse(lines[0]["changed"])
        self.assertIn("already runs version 7", lines[0]["summary"])
        self.assertEqual(calls, [], "the bridge was not asked to update")
        self.session_still_up()

    def test_an_older_version_is_refused_without_touching_the_bridge(self):
        self.start_session()
        self.answer_identity(version=7)
        self.wait_for(lambda: self.firmware().get("version") == 7)
        calls = []
        package = Path(self.tmp.name) / "bridge-4.oac2"
        package.write_bytes(b"OAC2-test")
        lines = self.run_update(self.fake_updater(4, calls), package)
        self.assertFalse(lines[-1]["ok"])
        self.assertEqual(lines[-1]["error"], "OlderThanInstalled")
        self.assertIn("runs version 7", lines[-1]["summary"])
        self.assertEqual(calls, [])
        self.session_still_up()

    def test_a_file_that_is_not_firmware_is_refused_during_the_session(self):
        self.start_session()
        package = Path(self.tmp.name) / "notes.txt"
        package.write_bytes(b"not firmware at all")
        lines = self.update_request(package)
        self.assertFalse(lines[-1]["ok"])
        self.assertEqual(lines[-1]["error"], "PackageRefused")
        self.assertIn("This file cannot be installed", lines[-1]["summary"])
        self.assertEqual(lines[-1]["outcome"], "Nothing was sent to the "
                                               "bridge.")
        self.session_still_up()

    def test_a_refusal_names_the_running_version(self):
        self.start_session()
        self.answer_identity(version=4)
        self.wait_for(lambda: self.firmware().get("version") == 4)

        class ReceiverRejected(Exception):
            reason_code = "refused"
            post_state = "application"

        calls = []
        package = Path(self.tmp.name) / "bridge-7.oac2"
        package.write_bytes(b"OAC2-test")
        lines = self.run_update(self.fake_updater(
            7, calls, ReceiverRejected("the boot refused it")), package)
        result = lines[-1]
        self.assertFalse(result["ok"])
        self.assertEqual(result["running_version"], 4)
        self.assertIn("checked version 7 and refused it. It runs version 4",
                      result["summary"])
        self.assertIn("still runs version 4", result["outcome"])
        self.assertTrue(result["action"])
        self.assertEqual(self.status()["update"]["summary"], result["summary"])

    def test_a_repeated_update_is_logged_and_still_installs(self):
        """The updater repeats an update the bridge turned down while
        writing it; the relay logs each repeat to the support log (a schema
        record with a reason code, never free text) and carries on."""
        self.start_session()
        self.answer_identity(version=4)
        self.wait_for(lambda: self.firmware().get("version") == 4)

        class ReceiverRejected(Exception):
            pass

        calls = []
        fake = self.fake_updater(7, calls)

        def with_retry(data, on_retry=None, **kwargs):
            on_retry(1, 3, ReceiverRejected("turned down at 40 %: see "
                                            "/dev/ttyACM9"))
            return fake.update_bridge(data, **kwargs)
        fake.update_bridge_with_retry = with_retry
        package = Path(self.tmp.name) / "bridge-7.oac2"
        package.write_bytes(b"OAC2-test")
        lines = self.run_update(fake, package)
        self.assertTrue(lines[-1]["ok"], lines[-1])
        self.assertEqual([line["event"] for line in lines
                          if line["event"] == "retry"], ["retry"])
        self.assertEqual(len(calls), 1)
        records = [json.loads(line) for line in
                   self.log_file.read_text().splitlines()]
        retries = [r for r in records if r["record"] == "update_retry"]
        self.assertEqual(len(retries), 1)
        self.assertEqual((retries[0]["attempt"], retries[0]["attempts"],
                          retries[0]["reason"]),
                         (1, 3, "receiver-rejected"))

    # -- the support snapshot ------------------------------------------------

    def ask_snapshot(self):
        """Ask the relay for the snapshot from another thread, as
        `cortex-bridge.py support` does; returns (thread, holder)."""
        holder = {}

        def ask():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(15)
                client.connect(str(self.run_dir / "control.sock"))
                client.sendall(b'{"method": "support_snapshot"}\n')
                holder["reply"] = json.loads(client.makefile().readline())
        thread = threading.Thread(target=ask, daemon=True)
        thread.start()
        return thread, holder

    def snapshot_reply(self):
        thread, holder = self.ask_snapshot()
        thread.join(10)
        return holder["reply"]

    def assert_nothing_sent(self, seconds=1.5):
        """No message reaches the bridge but identity requests: above all,
        never a SUPPORT_REQUEST."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                message = self.read_one_message(
                    timeout=max(0.1, deadline - time.monotonic()))
            except socket.timeout:
                return
            self.assertEqual(message.kind, MessageType.IDENTITY_REQUEST)

    def read_greeting(self):
        """The support request every connection starts with once the
        bridge has said it runs firmware 9 or later (bridge 60 counts it as
        the host talking); its report is ignored."""
        greeting = self.read_bridge_message(kind=MessageType.SUPPORT_REQUEST)
        self.assertEqual(len(greeting.payload), 4)
        return greeting

    def test_every_connection_greets_a_bridge_once(self):
        self.start_session()
        self.answer_identity(version=60)
        self.wait_for(lambda: self.firmware().get("version") == 60)
        greeting = self.read_greeting()
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from test_cortex_bridge_snapshot import SILENT_LINE_BODY
        self.send_from_bridge(Message(MessageType.SUPPORT_REPORT,
                                      greeting.payload + b"\x00" +
                                      SILENT_LINE_BODY))
        self.assert_nothing_sent()            # once per connection
        self.session_still_up()
        self.assertEqual(self.snapshot_records(), [], "the report is ignored")

    def test_the_running_version_clears_an_accepted_install(self):
        # An install of version 60 the boot accepted before the bridge came
        # back in update mode: the bridge now runs 60, so it did start.
        from cortex_bridge import rescue
        memory = rescue.RejectionMemory(None)
        memory.record("0123456789", "aa", rescue.TRANSIENT, "not-finished",
                      accepted=True, version=60)
        memory.record("0123456789", "bb", rescue.TRANSIENT, "not-finished",
                      accepted=True, version=61)
        self.relay.rescue_memory = memory
        self.start_session()
        self.answer_identity(version=60)
        self.wait_for(lambda: not memory.accepted_recently("0123456789",
                                                           "aa"))
        self.assertTrue(memory.accepted_recently("0123456789", "bb"))

    def test_firmware_8_is_never_greeted(self):
        """Firmware 7 and 8 would take the greeting for a stream fault."""
        self.start_session()
        self.answer_identity(version=8)
        self.wait_for(lambda: self.firmware().get("version") == 8)
        self.assert_nothing_sent()
        self.session_still_up()

    def test_the_relay_keeps_off_the_port_while_an_update_holds_it(self):
        from cortex_bridge import unit_lock
        self.start_session()
        lock = unit_lock.UnitLock(unit_lock.unit_key("CB0123456789AB"))
        self.assertTrue(lock.acquire())
        try:
            self.assertTrue(self.stopped.wait(5), "the session ends")
            waits = [json.loads(line) for line in
                     self.log_file.read_text().splitlines()
                     if '"bridge_waiting"' in line]
            self.assertEqual([record["reason"] for record in waits],
                             ["update-holds-bridge"])
            yields = [json.loads(line) for line in
                      self.log_file.read_text().splitlines()
                      if '"update_yield"' in line]
            self.assertEqual([(r["result"], r["unit"], r["holder_pid"])
                              for r in yields],
                             [("started", "CB0123456789AB", os.getpid())])
            self.bridge_side.settimeout(2)
            self.assertEqual(self.bridge_side.recv(64), b"",
                             "the relay closed the bridge's port")
            # It does not open the port again while the lock is held.
            opened = []
            args = relay.parser().parse_args([
                "--pty-dir", str(self.pty_dir), "--run-dir", "",
                "--log-file", str(self.log_file)])
            again = relay.Relay(args, serial_module=types.SimpleNamespace(
                Serial=lambda *a, **k: opened.append(a)),
                list_ports=list_ports_of(comport("/dev/ttyACM9", 0xFE11,
                                                 "CB0123456789AB")))
            with self.assertRaises(relay.RelayError) as caught:
                again.session()
            self.assertEqual(caught.exception.reason, "update-holds-bridge")
            self.assertEqual(opened, [])
        finally:
            lock.release()

    def snapshot_records(self):
        return [json.loads(line) for line in
                self.log_file.read_text().splitlines()
                if '"bridge_snapshot"' in line]

    def test_firmware_8_is_never_sent_a_snapshot_request(self):
        """Firmware 7 and 8 drop every AMS on a type-8 message."""
        self.start_session()
        self.answer_identity(version=8)
        self.wait_for(lambda: self.firmware().get("version") == 8)
        reply = self.snapshot_reply()
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"], "unsupported-firmware")
        self.assertEqual(reply["minimum_firmware"], 9)
        self.assertIn("firmware 8", reply["message"])
        self.assert_nothing_sent()
        self.session_still_up()
        self.assertEqual(self.snapshot_records(), [])

    def test_an_unidentified_bridge_is_never_asked(self):
        self.start_session()
        reply = self.snapshot_reply()        # before the identity answers
        self.assertEqual(reply["error"], "firmware-unknown")
        self.assert_nothing_sent()

    def test_a_lab_bridge_is_never_asked(self):
        self.use_manufacturer("OpenAMS")
        self.start_session()
        reply = self.snapshot_reply()
        self.assertEqual(reply["error"], "unsupported-firmware")
        self.assert_nothing_sent()

    def test_firmware_9_answers_with_the_snapshot_after_a_retry(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from test_cortex_bridge_snapshot import SILENT_LINE, SILENT_LINE_BODY
        self.start_session()
        self.answer_identity(version=9)
        self.wait_for(lambda: self.firmware().get("version") == 9)
        self.read_greeting()
        thread, holder = self.ask_snapshot()
        first = self.read_bridge_message(kind=MessageType.SUPPORT_REQUEST)
        first_at = time.monotonic()
        self.assertEqual(len(first.payload), 4)
        self.send_from_bridge(Message(MessageType.SUPPORT_REPORT,
                                      first.payload + b"\x01"))
        second = self.read_bridge_message(kind=MessageType.SUPPORT_REQUEST)
        self.assertGreaterEqual(time.monotonic() - first_at, 1.0,
                                "a rate-limited request waits")
        self.assertNotEqual(second.payload, first.payload)
        # An answer to another token is not the answer.
        self.send_from_bridge(Message(MessageType.SUPPORT_REPORT,
                                      b"\xff\xff\xff\xff\x00" +
                                      SILENT_LINE_BODY))
        self.send_from_bridge(Message(MessageType.SUPPORT_REPORT,
                                      second.payload + b"\x00" +
                                      SILENT_LINE_BODY))
        thread.join(10)
        reply = holder["reply"]
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["event"], "support_snapshot")
        self.assertEqual(reply["snapshot"], SILENT_LINE)
        import base64
        self.assertEqual(base64.b64decode(reply["raw"]), SILENT_LINE_BODY)
        self.session_still_up()
        self.wait_for(self.snapshot_records)
        self.assertEqual(self.snapshot_records()[0]["result"], "ok")

    def test_a_session_that_ends_answers_the_waiting_request(self):
        self.start_session()
        self.answer_identity(version=9)
        self.wait_for(lambda: self.firmware().get("version") == 9)
        self.read_greeting()
        thread, holder = self.ask_snapshot()
        self.read_bridge_message(kind=MessageType.SUPPORT_REQUEST)
        self.bridge_side.close()
        thread.join(10)
        self.assertEqual(holder["reply"]["error"], "not-connected")

    def test_waiting_is_logged_once_per_reason(self):
        args = relay.parser().parse_args([
            "--pty-dir", str(self.pty_dir), "--run-dir", "",
            "--log-file", str(self.log_file)])
        quiet = relay.Relay(args, serial_module=None,
                            list_ports=list_ports_of())
        error = relay.RelayError("no-bridge", "no bridge")
        for _ in range(5):
            quiet.waiting(error)
        quiet.log.close()
        records = [json.loads(line)["record"] for line in
                   self.log_file.read_text().splitlines()]
        self.assertEqual(records.count("bridge_waiting"), 1)

    # -- a stop request inside the runtime transport -----------------------

    def records(self):
        return [json.loads(line) for line in
                self.log_file.read_text().splitlines()]

    def stop_inside(self, method):
        """Run the SIGTERM handler inside the next call of the bridge
        port's ``method``, as a signal that lands while the runtime
        transport reads or writes."""
        original = getattr(self.relay_port, method)

        def landing(*args):
            setattr(self.relay_port, method, original)
            relay._request_stop(signal.SIGTERM, None)
        setattr(self.relay_port, method, landing)

    def assert_stopped_without_a_retry(self, idles):
        self.assertTrue(self.stopped.wait(5), "the relay stopped")
        self.assertEqual(idles, [], "no wait before another session")
        names = [record["record"] for record in self.records()]
        self.assertNotIn("session_retry", names)
        self.assertEqual(names[-1], "service_stop")
        self.assertEqual(self.status()["state"], "stopped")

    def test_a_stop_inside_a_transport_write_stops_the_relay(self):
        # The transport turns every Exception into a ProtocolError, which
        # the relay retries: a stop that is an Exception would be lost
        # there. (The stops systemd ended with SIGKILL were held up in the
        # close of the port instead; see DeadSessionTests.)
        idles = []
        self.relay.idle = lambda seconds: (idles.append(seconds),
                                           time.sleep(0.05))
        link = self.start_session()
        pty = os.open(str(link), os.O_RDWR | os.O_NOCTTY)
        try:
            self.stop_inside("write")
            os.write(pty, klipper_frame())        # the relay writes it on
            self.assert_stopped_without_a_retry(idles)
        finally:
            os.close(pty)

    def test_a_stop_inside_a_transport_read_stops_the_relay(self):
        idles = []
        self.relay.idle = lambda seconds: (idles.append(seconds),
                                           time.sleep(0.05))
        self.start_session()
        self.stop_inside("read")
        self.send_from_bridge(make_roster(2, [NodeStatus(UID, True)]))
        self.assert_stopped_without_a_retry(idles)

    # -- a request the bridge leaves unanswered ----------------------------
    #
    # Only SILENT_REQUESTS support or busy requests in a row, spread over
    # SILENT_SPAN_S, that met a bridge sending nothing at all, while no
    # update runs through it and no print is printing or paused, end the
    # session: a reconnect resets every AMS session on bridge 72 and holds
    # the follower. A healthy bridge freezes for about 0.36 s (twice in a
    # row at worst) while its boot answers an identity request.

    def status_when_the_session_ends(self):
        """Make the relay stop at its first wait, keeping the status it
        wrote when the session ended; returns where it goes."""
        seen = []

        def idle(_seconds):
            seen.append(self.status())
            raise relay.RelayStop()
        self.relay.idle = idle
        return seen

    def retries(self):
        return [(record["phase"], record["reason"])
                for record in self.records()
                if record["record"] == "session_retry"]

    def span(self, seconds):
        """SILENT_SPAN_S for this test (the real 10 s where it matters)."""
        patcher = mock.patch.object(relay, "SILENT_SPAN_S", seconds)
        patcher.start()
        self.addCleanup(patcher.stop)

    def moonraker_says(self, answer):
        """What Moonraker says about the print, until changed; returns the
        times it was asked."""
        self.moonraker = answer
        asked = []

        def ask():
            asked.append(time.monotonic())
            return self.moonraker
        self.relay.print_activity = ask
        return asked

    def session_at_60(self):
        self.start_session()
        self.answer_identity(version=60)
        self.wait_for(lambda: self.firmware().get("version") == 60)
        self.read_greeting()

    def next_support_request(self, timeout=5.0):
        """The next SUPPORT_REQUEST to the bridge, skipping any other."""
        deadline = time.monotonic() + timeout
        while True:
            message = self.read_one_message(
                max(0.1, deadline - time.monotonic()))
            if message.kind == MessageType.SUPPORT_REQUEST:
                return message

    def unanswered_snapshot(self):
        """Ask for a snapshot the bridge never answers; returns when the
        request reached the bridge."""
        thread, holder = self.ask_snapshot()
        self.next_support_request()
        sent = time.monotonic()
        thread.join(10)
        self.assertEqual(holder["reply"]["error"], "timeout")
        return sent

    def snapshot_answered_after(self, frozen):
        """The bridge answers the snapshot request ``frozen`` seconds late,
        as after its boot held it."""
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from test_cortex_bridge_snapshot import SILENT_LINE_BODY
        thread, holder = self.ask_snapshot()
        request = self.next_support_request()
        time.sleep(frozen)
        self.send_from_bridge(Message(MessageType.SUPPORT_REPORT,
                                      request.payload + b"\x00" +
                                      SILENT_LINE_BODY))
        thread.join(10)
        return holder["reply"]

    def assert_session_kept(self, settle=1.2):
        time.sleep(settle)                 # a few checks
        self.session_still_up()
        self.assertEqual(self.retries(), [])

    def test_one_boot_freeze_per_request_keeps_the_session(self):
        # Everything else would allow it: no span needed, no print.
        self.span(0.0)
        asked = self.moonraker_says("idle")
        self.session_at_60()
        for _ in range(3):
            self.assertTrue(self.snapshot_answered_after(0.36)["ok"])
        self.assert_session_kept()
        self.assertEqual(asked, [])

    def test_two_boot_freezes_back_to_back_keep_the_session(self):
        self.span(0.0)
        asked = self.moonraker_says("idle")
        self.session_at_60()
        for _ in range(3):
            self.assertTrue(self.snapshot_answered_after(0.72)["ok"])
        self.assert_session_kept()
        self.assertEqual(asked, [])

    def test_two_unanswered_requests_are_not_enough_three_are(self):
        self.span(0.0)
        self.moonraker_says("idle")
        seen = self.status_when_the_session_ends()
        self.session_at_60()
        self.unanswered_snapshot()
        self.unanswered_snapshot()
        self.assert_session_kept()
        self.unanswered_snapshot()
        self.assertTrue(self.stopped.wait(5), "the session ended")
        self.assertEqual(self.retries(), [("runtime", "bridge-silent")])
        self.assertEqual((seen[0]["state"], seen[0]["reason"]),
                         ("waiting", "bridge-silent"))
        self.assertEqual([unit["online"] for unit in seen[0]["units"]],
                         [False])

    def test_three_unanswered_requests_within_seconds_keep_the_session(
            self):
        asked = self.moonraker_says("idle")
        self.session_at_60()
        for _ in range(3):                 # about 1 s apart: under 10 s
            self.unanswered_snapshot()
        self.assert_session_kept()
        self.assertEqual(asked, [])

    def test_three_unanswered_requests_over_ten_seconds_end_the_session(
            self):
        # The real thresholds: three requests in a row, 10 s from the first
        # to the last, nothing at all from the bridge, no print.
        self.assertEqual((relay.SILENT_REQUESTS, relay.SILENT_SPAN_S),
                         (3, 10.0))
        asked = self.moonraker_says("idle")
        seen = self.status_when_the_session_ends()
        self.session_at_60()
        first = self.unanswered_snapshot()
        time.sleep(max(0.0, first + 5.0 - time.monotonic()))
        self.unanswered_snapshot()
        time.sleep(1.0)
        self.assertFalse(self.stopped.is_set(), "5 s are not enough")
        time.sleep(max(0.0, first + 10.2 - time.monotonic()))
        self.unanswered_snapshot()
        self.assertTrue(self.stopped.wait(5), "the session ended")
        self.assertGreaterEqual(asked[0] - first, 10.0)
        self.assertEqual(self.retries(), [("runtime", "bridge-silent")])
        self.assertEqual(seen[0]["state"], "waiting")

    def test_a_slow_bridge_during_an_ams_update_keeps_the_session(self):
        self.span(0.5)
        asked = self.moonraker_says("idle")
        self.session_at_60()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.connect(str(self.run_dir / "control.sock"))
        listener.sendall(b'{"method": "ams_listen", "seconds": 60}\n')
        self.wait_for(lambda: self.status().get("ams_update"))
        for _ in range(3):
            self.unanswered_snapshot()
        self.assert_session_kept()
        self.assertEqual(asked, [], "never weighed while it runs")

    def test_silence_while_printing_waits_for_the_print_to_end(self):
        self.span(0.5)
        asked = self.moonraker_says("printing")
        self.session_at_60()
        for _ in range(3):
            self.unanswered_snapshot()
        self.assert_session_kept(settle=2.5)
        self.assertGreaterEqual(len(asked), 2, "asked again, not disarmed")
        # The print ends while the bridge is still silent.
        self.moonraker = "idle"
        self.assertTrue(self.stopped.wait(5), "the reconnect follows")
        self.assertEqual(self.retries(), [("runtime", "bridge-silent")])

    def test_a_moonraker_that_does_not_answer_defers_it(self):
        self.span(0.5)
        with socket.socket() as probe:     # a local port nobody listens on
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        patcher = mock.patch.object(relay, "MOONRAKER_URL",
                                    "http://127.0.0.1:%d" % port)
        patcher.start()
        self.addCleanup(patcher.stop)
        answers = []

        def ask():
            answers.append(relay.Relay.print_activity())
            return answers[-1]
        self.relay.print_activity = ask
        self.session_at_60()
        for _ in range(3):
            self.unanswered_snapshot()
        self.assert_session_kept(settle=2.5)
        self.assertGreaterEqual(len(answers), 2)
        self.assertEqual(set(answers), {"unknown"})

    def test_requests_unanswered_while_the_bridge_talks_keep_the_session(
            self):
        self.span(0.0)
        asked = self.moonraker_says("idle")
        self.session_at_60()
        # The bridge keeps sending (identity reports for nobody) and never
        # answers the snapshot requests.
        quiet = threading.Event()

        def talk():
            while not quiet.wait(0.2):
                self.send_from_bridge(Message(
                    MessageType.IDENTITY_REPORT,
                    identity_report(b"\xff\xff\xff\xff", version=60)))
        talker = threading.Thread(target=talk, daemon=True)
        talker.start()
        try:
            for _ in range(3):
                self.unanswered_snapshot()
            self.assert_session_kept()
        finally:
            quiet.set()
            talker.join(2)
        self.assertEqual(asked, [])

    def test_busy_questions_nobody_answers_count_too(self):
        from cortex_bridge import bridge_info
        self.span(2.0)
        self.moonraker_says("idle")
        self.session_at_60()
        with mock.patch.object(bridge_info, "REPLY_TIMEOUT_S", 0.3):
            reply = self.ask_busy()        # three attestations, no answer
        self.assertEqual((reply["ok"], reply["error"]), (False, "no-answer"))
        self.assertTrue(self.stopped.wait(5), "the session ended")
        self.assertEqual(self.retries(), [("runtime", "bridge-silent")])


class FakeTty:
    """The bridge's tty as the kernel keeps it: one DTR line, shared by
    every handle open on the port. TIOCMGET reads it under ``lock``."""

    def __init__(self):
        self.lock = threading.Lock()
        self._dtr = False
        self.rises = 0             # how often DTR went from low to high
        self.events = []           # ("discard" | "close", connection, unsent)
        # Set to let a close that waits for unsent output go on (teardown).
        self.drained = threading.Event()

    @property
    def dtr(self):
        return self._dtr

    @dtr.setter
    def dtr(self, high):
        if high and not self._dtr:
            self.rises += 1
        self._dtr = bool(high)


class TtyPort(SocketPort):
    """The relay's handle on the fake tty; opening it raises DTR.

    pyserial-like enough for the relay's port wrapper (_reconfigure_port,
    is_open, fd, reset_output_buffer). What it writes while DTR is low is
    never taken by the bridge: it stays unsent, and close() then waits for
    it as the kernel does (cdc-acm: up to 30 s), unless reset_output_buffer
    (TCOFLUSH) discarded it first."""

    connection = 0

    def __init__(self, sock, tty):
        super().__init__(sock)
        self.tty = tty
        self.is_open = True
        self.unsent = 0
        tty.dtr = True

    def _reconfigure_port(self, *args, **kwargs):
        pass

    @property
    def fd(self):
        return self.sock.fileno() if self.is_open else None

    def write(self, data):
        if not self.tty.dtr:
            self.unsent += len(data)
        return super().write(data)

    def reset_output_buffer(self):
        self.tty.events.append(("discard", self.connection, self.unsent))
        self.unsent = 0

    def close(self):
        if not self.is_open:
            return
        self.tty.events.append(("close", self.connection, self.unsent))
        if self.unsent and not self.tty.dtr:
            self.tty.drained.wait(30)      # the kernel's drain wait
        self.is_open = False
        super().close()


class FakeBridge:
    """Bridge firmware 60 and later behind the fake tty, as its USB session
    works (runtime_mux_session.cpp): its roster at the start of every USB
    session, again every second until the host speaks; identity answers; a
    credit back for every Klipper frame (unless ``hold``). While DTR is low
    it takes the host for gone and sends nothing. Every DTR change starts a
    new USB session: it forgets the credits it owed and announces its
    roster, every unit online, as to a host that knows nothing."""

    def __init__(self, tty, uids):
        self.tty = tty
        self.uids = uids
        self.sockets = []          # the bridge's end of each connection
        self.opened_at = []
        self.host_data = queue.Queue()     # (connection, payload)
        self.refuse = False
        self.hold = False          # take frames without giving credits back
        self.offline = set()       # units its rosters list offline
        self.generation = 0

    def connect(self):
        """A new connection: (the relay's end, its number)."""
        if self.refuse:
            raise relay.RelayStop()        # the test is over
        bridge_side, relay_side = socket.socketpair()
        self.sockets.append(bridge_side)
        self.opened_at.append(time.monotonic())
        connection = len(self.sockets)
        threading.Thread(target=self.serve, args=(bridge_side, connection),
                         daemon=True).start()
        return relay_side, connection

    def serial_class(self):
        """serial.Serial for the relay: a new connection at each open."""
        bridge = self

        class Serial(TtyPort):
            def __init__(self, *args, **kwargs):
                sock, self.connection = bridge.connect()
                super().__init__(sock, bridge.tty)
        return Serial

    def send(self, sock, message):
        sock.sendall(message.encode(Direction.BRIDGE_TO_HOST))

    def serve(self, sock, connection):
        state = {"seen": self.tty.rises, "heard": False, "at": 0.0}
        received = b""

        def roster():
            self.generation += 1
            self.send(sock, make_roster(self.generation, [
                NodeStatus(uid, uid not in self.offline)
                for uid in self.uids]))
            state["at"] = time.monotonic()

        sock.settimeout(0.05)
        try:
            roster()
            while True:
                if self.tty.dtr and self.tty.rises != state["seen"]:
                    # A new USB session on the same port.
                    state.update(seen=self.tty.rises, heard=False)
                    self.hold = False
                    received = b""
                    roster()
                elif self.tty.dtr and not state["heard"] and \
                        time.monotonic() - state["at"] >= 1.0:
                    roster()               # the host has not spoken yet
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    return
                if not self.tty.dtr:
                    continue               # silent toward the host
                received += chunk
                while len(received) >= 4 and len(received) >= \
                        4 + int.from_bytes(received[2:4], "big"):
                    length = 4 + int.from_bytes(received[2:4], "big")
                    message = Message.decode(received[:length],
                                             Direction.HOST_TO_BRIDGE)
                    received = received[length:]
                    state["heard"] = True
                    self.answer(sock, connection, message)
        except (OSError, ValueError):
            return

    def answer(self, sock, connection, message):
        if message.kind == MessageType.IDENTITY_REQUEST:
            self.send(sock, Message(
                MessageType.IDENTITY_REPORT,
                identity_report(message.payload, version=60)))
        elif message.kind == MessageType.HOST_DATA:
            self.host_data.put((connection, message.payload))
            if not self.hold:
                self.send(sock, make_node_data(message.payload[:6], 1))


class SafeSupportLogTests(unittest.TestCase):
    """A support-log line the schema refuses must not stop the relay."""

    def test_a_refused_line_is_dropped_and_reported_once_on_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = relay.parser().parse_args([
                "--pty-dir", str(Path(tmp) / "oams"),
                "--run-dir", str(Path(tmp) / "run"),
                "--log-file", str(Path(tmp) / "cortex-bridge.jsonl")])
            r = relay.Relay(args, serial_module=types.SimpleNamespace(),
                            list_ports=list_ports_of())
            try:
                with mock.patch("sys.stderr") as err:
                    r.log.record("not_in_the_schema", reason="x")
                    r.log.record("not_in_the_schema", reason="x")
                    r.log.record("session_retry", phase="runtime",
                                 reason="has spaces")
                printed = "".join(c.args[0] for c in err.write.call_args_list)
                self.assertEqual(printed.count("not_in_the_schema"), 1)
                self.assertIn("session_retry", printed)
                r.log.record("session_retry", phase="runtime",
                             reason="dtr-lowered")
            finally:
                r.log.close()
                r.control.close()
            text = (Path(tmp) / "cortex-bridge.jsonl").read_text()
            self.assertIn('"reason":"dtr-lowered"', text)
            self.assertNotIn("not_in_the_schema", text)


class DeadSessionTests(unittest.TestCase):
    """Another program opens the bridge's port next to the relay and lowers
    DTR (a 1200-baud touch the bridge refused). DTR belongs to the tty, so
    it is low for the relay too, and the bridge stops talking to it. The
    relay must notice, say why, connect again and bring the units back,
    never reporting a dead session as running."""

    UIDS = [bytes.fromhex("0a1b2c3d4e5%d" % n) for n in range(1, 5)]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.pty_dir = base / "oams"
        self.run_dir = base / "run"
        self.log_file = base / "logs" / "cortex-bridge.jsonl"
        self.tty = FakeTty()
        self.bridge = FakeBridge(self.tty, self.UIDS)
        args = relay.parser().parse_args([
            "--pty-dir", str(self.pty_dir), "--run-dir", str(self.run_dir),
            "--log-file", str(self.log_file)])
        self.relay = relay.Relay(
            args, serial_module=types.SimpleNamespace(
                Serial=self.bridge.serial_class()),
            list_ports=list_ports_of(comport("/dev/ttyACM9", 0xFE11,
                                             "CB0123456789AB")))
        # TIOCMGET, as the fake tty answers it.
        def port_dtr(port):
            if not isinstance(port, TtyPort):
                return None
            with port.tty.lock:
                return port.tty.dtr
        patcher = mock.patch.object(relay, "port_dtr", port_dtr)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run_relay, daemon=True)

    def run_relay(self):
        try:
            self.relay.run()
        except relay.RelayStop:
            pass
        finally:
            self.stopped.set()

    def tearDown(self):
        self.bridge.refuse = True
        self.tty.drained.set()
        for sock in self.bridge.sockets:
            try:
                sock.close()
            except OSError:
                pass
        if self.thread.ident is not None:
            self.stopped.wait(5)
        self.tmp.cleanup()

    def wait_for(self, condition, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.01)
        self.fail("condition not met in %.1f s" % timeout)

    def status(self):
        try:
            return json.loads((self.run_dir / "status.json").read_text())
        except (OSError, ValueError):
            return {}

    def all_online(self):
        """Running, every unit online that the bridge lists online."""
        status = self.status()
        units = status.get("units") or []
        listed = {uid.hex(): uid not in self.bridge.offline
                  for uid in self.UIDS}
        return status.get("state") == "running" and \
            len(units) == len(self.UIDS) and \
            all(unit["online"] == listed[unit["uid"]] for unit in units)

    def test_dtr_lowered_by_another_program_ends_the_session_and_reconnects(
            self):
        self.thread.start()
        links = [self.pty_dir / uid.hex() for uid in self.UIDS]
        self.wait_for(self.all_online)
        targets = [os.readlink(link) for link in links]
        klipper = os.open(str(links[0]), os.O_RDWR | os.O_NOCTTY)
        samples = []
        sampling = threading.Event()

        def sample():
            while not sampling.is_set():
                samples.append((time.monotonic(), self.status()))
                time.sleep(0.005)
        try:
            frame = klipper_frame()
            os.write(klipper, frame)
            self.assertEqual(self.bridge.host_data.get(timeout=5),
                             (1, self.UIDS[0] + frame))

            sampler = threading.Thread(target=sample, daemon=True)
            sampler.start()
            lowered = time.monotonic()
            self.tty.dtr = False          # another handle lowers DTR
            self.wait_for(lambda: self.status().get("state") != "running",
                          timeout=3)
            noticed = time.monotonic()
            self.assertLess(noticed - lowered, 1.2, "noticed within a second")
            status = self.status()
            self.assertEqual((status["state"], status["reason"]),
                             ("waiting", "dtr-lowered"))
            self.assertEqual([unit["online"] for unit in status["units"]],
                             [False] * len(self.UIDS))
            records = [json.loads(line) for line in
                       self.log_file.read_text().splitlines()]
            self.assertIn(("runtime", "dtr-lowered"),
                          [(r["phase"], r["reason"]) for r in records
                           if r["record"] == "session_retry"])

            # It connects again (DTR rises with the new handle), and the
            # bridge answers it.
            self.wait_for(lambda: len(self.bridge.opened_at) == 2)
            reopened = self.bridge.opened_at[1]
            self.wait_for(self.all_online)
            sampling.set()
            sampler.join(2)
            self.assertEqual([os.readlink(link) for link in links], targets,
                             "Klipper's ports stayed the same PTYs")
            # The port Klipper kept open carries traffic again.
            frame = klipper_frame(0x11)
            os.write(klipper, frame)
            self.assertEqual(self.bridge.host_data.get(timeout=5),
                             (2, self.UIDS[0] + frame))
        finally:
            sampling.set()
            os.close(klipper)
        dead = [status for when, status in samples
                if noticed <= when < reopened]
        self.assertTrue(dead, "the dead window was sampled")
        for status in dead:
            self.assertNotEqual(status.get("state"), "running")
            self.assertFalse(any(unit["online"]
                                 for unit in status.get("units") or []))
        retries = [(r["phase"], r["reason"]) for r in
                   (json.loads(line) for line in
                    self.log_file.read_text().splitlines())
                   if r["record"] == "session_retry"]
        self.assertEqual(retries, [("runtime", "dtr-lowered")])

    def retries(self):
        return [(r["phase"], r["reason"]) for r in
                (json.loads(line) for line in
                 self.log_file.read_text().splitlines())
                if r["record"] == "session_retry"]

    def klipper_gets_through(self, klipper, timeout):
        """Write a fresh Klipper frame every half second while the units
        read online; the connection a frame reached the bridge on, or None
        when none did within ``timeout``."""
        sequence = 0x20
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.all_online():
                frame = klipper_frame(sequence)
                sequence += 1
                os.write(klipper, frame)
            try:
                connection, payload = self.bridge.host_data.get(timeout=0.5)
            except queue.Empty:
                continue
            if payload[6 + 1] >= 0x20:      # the frame's sequence byte
                return connection
        return None

    def test_dtr_dropped_and_raised_between_two_checks(self):
        """Another program lowers DTR and raises it again inside one check
        interval: the relay never reads DTR low, but the bridge started a
        new USB session. It forgot the credits of the Klipper frames it had
        taken and announced its roster again, unchanged, as to a host that
        knows nothing. The relay must end with a live session."""
        self.blip_between_two_checks()

    def test_a_blip_with_one_unit_offline_is_caught_too(self):
        # One of the four units listed offline in every roster: the repeat
        # still has units online, so it still reads as a restart.
        self.bridge.offline = {self.UIDS[3]}
        self.blip_between_two_checks()

    def blip_between_two_checks(self):
        self.thread.start()
        link = self.pty_dir / self.UIDS[0].hex()
        self.wait_for(self.all_online)
        started = time.monotonic()
        klipper = os.open(str(link), os.O_RDWR | os.O_NOCTTY)
        try:
            frame = klipper_frame(0x10)
            os.write(klipper, frame)
            self.assertEqual(self.bridge.host_data.get(timeout=5),
                             (1, self.UIDS[0] + frame))
            # Klipper's next four frames are taken, their credits not yet
            # given back, when the blip comes.
            self.bridge.hold = True
            for sequence in range(0x11, 0x15):
                os.write(klipper, klipper_frame(sequence))
                self.bridge.host_data.get(timeout=5)
            time.sleep(max(0.0, started + relay.RESTART_MARGIN_S + 0.3 -
                           time.monotonic()))
            with self.tty.lock:           # no DTR check falls in between
                self.tty.dtr = False
                self.tty.dtr = True
            connection = self.klipper_gets_through(klipper, timeout=8)
        finally:
            os.close(klipper)
        self.assertIsNotNone(connection, "Klipper's frames reach the bridge "
                             "again")
        self.assertTrue(self.all_online())
        self.assertNotIn(("runtime", "dtr-lowered"), self.retries(),
                         "the relay never read DTR low")
        self.assertEqual(self.retries(), [("runtime", "bridge-restarted")])
        self.assertEqual(connection, 2)

    def snapshot_reply(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(15)
            client.connect(str(self.run_dir / "control.sock"))
            client.sendall(b'{"method": "support_snapshot"}\n')
            return json.loads(client.makefile().readline())

    def test_a_hanging_moonraker_question_never_delays_the_dtr_check(self):
        # The bridge stays silent to three snapshot requests (this fake never
        # answers them), so the relay asks Moonraker whether a print runs;
        # that question hangs. The loop's checks must go on regardless.
        patcher = mock.patch.object(relay, "SILENT_SPAN_S", 0.5)
        patcher.start()
        self.addCleanup(patcher.stop)
        hanging = threading.Event()
        self.addCleanup(hanging.set)
        asked = threading.Event()

        def ask():
            asked.set()
            hanging.wait(30)
            return "idle"
        self.relay.print_activity = ask
        self.thread.start()
        self.wait_for(self.all_online)
        self.wait_for(lambda: (self.status().get("firmware") or {})
                      .get("version") == 60)
        for _ in range(3):
            self.assertEqual(self.snapshot_reply()["error"], "timeout")
        self.assertTrue(asked.wait(3), "Moonraker is being asked")
        time.sleep(0.6)
        self.assertEqual(self.status().get("state"), "running",
                         "a question without an answer ends nothing")
        lowered = time.monotonic()
        with self.tty.lock:
            self.tty.dtr = False
        self.wait_for(lambda: self.status().get("state") != "running",
                      timeout=3)
        self.assertLess(time.monotonic() - lowered, 1.2)
        self.assertEqual(self.retries(), [("runtime", "dtr-lowered")])

    def lower_dtr_with_output_pending(self):
        """Another program lowers DTR; the relay then writes a Klipper frame
        the bridge never takes. TIOCMGET reads low only once that output is
        queued, so the session always ends with it unsent."""
        def port_dtr(port):
            if not isinstance(port, TtyPort):
                return None
            with port.tty.lock:
                return port.tty.dtr or not port.unsent
        patcher = mock.patch.object(relay, "port_dtr", port_dtr)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.thread.start()
        self.wait_for(self.all_online)
        klipper = os.open(str(self.pty_dir / self.UIDS[0].hex()),
                          os.O_RDWR | os.O_NOCTTY)
        self.addCleanup(os.close, klipper)
        self.tty.dtr = False
        lowered = time.monotonic()
        os.write(klipper, klipper_frame())
        return lowered

    def first_connection_events(self):
        return [(kind, unsent) for kind, connection, unsent in
                self.tty.events if connection == 1]

    def test_the_teardown_never_waits_for_output_the_bridge_refuses(self):
        # Seen live: the relay's stop blocked in os.close of the bridge's
        # port, the kernel waiting for output a bridge with DTR low never
        # takes. The close discards it first.
        lowered = self.lower_dtr_with_output_pending()
        self.wait_for(lambda: len(self.bridge.opened_at) == 2, timeout=5)
        self.assertLess(self.bridge.opened_at[1] - lowered, 3.0,
                        "the session ended and connected again at once")
        events = self.first_connection_events()
        self.assertEqual([kind for kind, _ in events], ["discard", "close"])
        self.assertGreater(events[0][1], 0, "output was pending")
        self.assertEqual(events[1][1], 0, "nothing left to wait for")
        self.assertEqual(self.retries(), [("runtime", "dtr-lowered")])

    def test_a_stop_during_the_teardown_still_exits_at_once(self):
        # The stop lands while the session is being taken down, before its
        # port was closed: the relay still closes it (unsent output
        # discarded first) and exits.
        landed = []
        real_end_kit = self.relay.end_kit

        def end_kit():
            if not landed:
                landed.append(time.monotonic())
                relay._request_stop(signal.SIGTERM, None)
            real_end_kit()
        self.relay.end_kit = end_kit
        self.lower_dtr_with_output_pending()
        self.assertTrue(self.stopped.wait(5), "the relay stopped")
        self.assertTrue(landed, "the stop landed in the teardown")
        names = [json.loads(line)["record"] for line in
                 self.log_file.read_text().splitlines()]
        self.assertNotIn("runtime_detach", names,
                         "the stop cut the teardown short")
        events = self.first_connection_events()
        self.assertEqual([kind for kind, _ in events], ["discard", "close"])
        self.assertEqual(events[1][1], 0)
        self.assertEqual(names[-1], "service_stop")
        self.assertEqual(len(self.bridge.opened_at), 1, "no new session")

    def test_which_repeated_rosters_read_as_a_restart(self):
        a, b, c, d = (NodeStatus(uid, True) for uid in self.UIDS)
        d_off = NodeStatus(self.UIDS[3], False)
        a_off, b_off = (NodeStatus(uid, False) for uid in self.UIDS[:2])
        cases = (
            # (previous, this, spoke seconds ago, a restart?)
            ((a, b, c, d), (a, b, c, d), 10.0, True),
            ((a, b, c, d_off), (a, b, c, d_off), 10.0, True),
            ((a_off, b_off), (a_off, b_off), 10.0, False),   # all offline
            ((), (), 10.0, False),                           # no unit
            ((a, b, c, d), (a, b, c, d_off), 10.0, False),   # a change
            ((a, b, c), (a, b, c, d), 10.0, False),          # a new unit
            ((a, b, c, d), (a, b, c, d), 1.0, False),        # too soon
            (None, (a, b, c, d), 10.0, False),               # the first
        )
        try:
            for previous, statuses, ago, restart in cases:
                self.relay.bridge_restarted = False
                self.relay.spoke_at = time.monotonic() - ago
                self.relay.accept_roster(previous, statuses)
                self.assertIs(self.relay.bridge_restarted, restart,
                              (previous, statuses, ago))
            self.relay.bridge_restarted = False
            self.relay.spoke_at = None               # never spoke
            self.relay.accept_roster((a, b), (a, b))
            self.assertFalse(self.relay.bridge_restarted)
        finally:
            self.relay.control.close()
            self.relay.log.close()

    def test_dtr_that_never_read_high_is_not_checked(self):
        pair = socket.socketpair()
        port = TtyPort(pair[0], self.tty)
        try:
            self.tty.dtr = False
            # A driver that does not report DTR: never seen high.
            self.assertFalse(self.relay.check_dtr(port, False))
            self.tty.dtr = True
            self.assertTrue(self.relay.check_dtr(port, False))
            self.tty.dtr = False
            with self.assertRaises(relay.SessionLost) as caught:
                self.relay.check_dtr(port, True)
            self.assertEqual(caught.exception.reason, "dtr-lowered")
        finally:
            port.close()
            pair[1].close()
            self.relay.control.close()
            self.relay.log.close()


class BridgePortTests(unittest.TestCase):
    """The relay's handle on the bridge's port, on a pty."""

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
        os.set_blocking(self.master, False)

    def drain(self):
        data = b""
        while True:
            try:
                chunk = os.read(self.master, 65536)
            except BlockingIOError:
                return data
            if not chunk:
                return data
            data += chunk

    @staticmethod
    def fill(fd):
        """Write until the tty takes nothing more (EAGAIN), as the USB
        driver answers once a bridge that stopped reading has left every
        write buffer full. The pty moves queued bytes on a moment later,
        so it is filled until three rounds in a row take nothing."""
        idle_rounds = 0
        while idle_rounds < 3:
            took = False
            for size in (1024, 64, 1):
                while True:
                    try:
                        os.write(fd, b"\x00" * size)
                    except BlockingIOError:
                        break
                    took = True
            idle_rounds = 0 if took else idle_rounds + 1
            time.sleep(0.02)

    def test_a_write_the_port_cannot_take_returns_at_once(self):
        # pyserial (3.4 and 3.5) itself retries such a write without end at
        # full CPU (write_timeout 0 and EAGAIN): the loop would never come
        # back. Defensive: not what the live capture showed.
        port = relay.open_bridge_port(self.serial, self.name)
        try:
            port.timeout = 0
            port.write_timeout = 0
            self.fill(port.fd)
            result = {}
            writer = threading.Thread(
                target=lambda: result.setdefault("n", port.write(b"\x01" * 16)),
                daemon=True)
            started = time.process_time()
            writer.start()
            writer.join(1.0)
            spinning = writer.is_alive()
            used = time.process_time() - started
            while writer.is_alive():          # let a spinning write end
                self.drain()
                time.sleep(0.01)
            self.assertFalse(spinning, "the write came back at once (%.2f s "
                             "of CPU)" % used)
            self.assertEqual(result["n"], 0)

            # The transport keeps the bytes and sends them once it can.
            transport = CleartextMuxTransport(port)
            self.fill(port.fd)
            request = Message(MessageType.IDENTITY_REQUEST,
                              b"\x01\x02\x03\x04").encode(
                                  Direction.HOST_TO_BRIDGE)
            transport.send_message(request)
            self.assertEqual(bytes(transport.output), request)
            self.drain()
            transport.service()
            self.assertEqual(bytes(transport.output), b"")
            self.assertTrue(self.drain().endswith(request))
        finally:
            port.close()

    def test_the_close_discards_unsent_output_before_closing(self):
        # The kernel's close of a tty waits for queued output to be sent
        # (cdc-acm: up to 30 s), which a bridge with DTR low never takes.
        port = relay.open_bridge_port(self.serial, self.name)
        fd = port.fd
        calls = []
        real_flush, real_close = termios.tcflush, os.close

        def flush(descriptor, queue_selector):
            calls.append(("tcflush", descriptor, queue_selector))
            return real_flush(descriptor, queue_selector)

        def close(descriptor):
            calls.append(("close", descriptor))
            return real_close(descriptor)
        with mock.patch.object(termios, "tcflush", flush), \
                mock.patch.object(os, "close", close):
            port.close()
        self.assertIn(("tcflush", fd, termios.TCOFLUSH), calls)
        self.assertIn(("close", fd), calls)
        self.assertLess(calls.index(("tcflush", fd, termios.TCOFLUSH)),
                        calls.index(("close", fd)))
        self.assertFalse(port.is_open)

    def test_the_close_discards_first_on_any_pyserial_like_port(self):
        class Recorded:
            """The pyserial calls the relay's wrapper relies on."""
            _write_timeout = 0
            fail = False

            def __init__(self):
                self.calls = []
                self.is_open = True
                self.fd = 7

            def _reconfigure_port(self, force_update=False):
                pass

            def reset_output_buffer(self):
                self.calls.append("discard unsent output")
                if self.fail:
                    raise termios.error(5, "Input/output error")

            def close(self):              # a no-op once closed, as pyserial's
                if self.is_open:
                    self.calls.append("close")
                self.is_open, self.fd = False, None

        port = relay._without_blocking(Recorded)()
        port.close()
        port.close()                       # closed: nothing more
        self.assertEqual(port.calls, ["discard unsent output", "close"])
        failing = relay._without_blocking(Recorded)()
        failing.fail = True                # a port already gone
        failing.close()
        self.assertEqual(failing.calls, ["discard unsent output", "close"])

    def test_dtr_is_read_back_from_the_tty(self):
        port = types.SimpleNamespace(fileno=lambda: 7)
        lines = struct.pack("i", termios.TIOCM_DTR | termios.TIOCM_RTS)
        with mock.patch.object(relay.fcntl, "ioctl",
                               return_value=lines) as ioctl:
            self.assertIs(relay.port_dtr(port), True)
        self.assertEqual(ioctl.call_args[0][:2], (7, termios.TIOCMGET))
        with mock.patch.object(relay.fcntl, "ioctl", return_value=struct.pack(
                "i", termios.TIOCM_RTS)):
            self.assertIs(relay.port_dtr(port), False)

    def test_a_port_that_cannot_say_is_not_checked(self):
        port = relay.open_bridge_port(self.serial, self.name)
        pair = socket.socketpair()
        try:
            self.assertIsNone(relay.port_dtr(port), "a pty has no modem lines")
            self.assertIsNone(relay.port_dtr(SocketPort(pair[0])))
            self.assertIsNone(relay.port_dtr(object()))
        finally:
            port.close()
            for sock in pair:
                sock.close()


class ControlServerTests(unittest.TestCase):
    def test_an_unusable_socket_path_does_not_stop_the_relay(self):
        # A Unix socket path is limited to about 108 bytes; the relay must
        # keep serving the AMS ports without its control socket.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ("x" * 120) / "control.sock"
            server = relay.ControlServer(path)
            self.assertIsNone(server.sock)
            self.assertIsNone(server.poll())
            server.close()


class CommandLineTests(unittest.TestCase):
    def test_help_runs_without_pyserial_installed(self):
        import subprocess
        result = subprocess.run(
            [sys.executable, "-m", "cortex_bridge.relay", "--help"],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, check=True)
        self.assertIn("--pty-dir", result.stdout)


if __name__ == "__main__":
    unittest.main()
