"""The relay's PTY output when Klipper does not read it.

voron350, bridge 72, 2026-12-02: with Klipper stopped and the relay up, the
node output filled the closed PTY, the relay raised "PTY output backpressure
exceeded" every 52 s and ended the bridge session each time. On bridge 72
every such reconnect is a USB session change that resets every AMS session.
Output nobody reads is dropped instead; the bridge session stays.
"""

import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cortex_bridge.cortexd import (  # noqa: E402
    CortexCore, Direction, NodeEndpoint, NodeStatus, PTY_WRITE_MAX,
    make_node_data, make_roster)
from cortex_bridge import support_log  # noqa: E402
from cortex_bridge.support_log import GatewaySupportLog  # noqa: E402

UID = bytes.fromhex("0a1b2c3d4e5f")


def frame(sequence, size=64):
    """A Klipper message block the relay accepts: length first, 0x7E last."""
    body = bytes((size, 0x10 | (sequence & 0x0F))) + \
        bytes((sequence & 0xFF,)) * (size - 5) + b"\x00\x00"
    return body + b"\x7e"


class EndpointCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.endpoint = NodeEndpoint(UID, Path(self.tmp.name))
        self.addCleanup(self.endpoint.close)
        self.endpoint.online = True
        self.endpoint.credits = 4

    def open_reader(self):
        fd = os.open(str(self.endpoint.path), os.O_RDWR | os.O_NONBLOCK |
                     os.O_NOCTTY)
        self.addCleanup(os.close, fd)
        return fd

    def drain(self, fd):
        data = b""
        while True:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                return data
            if not chunk:
                return data
            data += chunk


class NoReaderTests(EndpointCase):
    def test_klipper_stopped_drops_the_output_and_keeps_the_session(self):
        self.endpoint.read_host()            # EIO: nobody has the PTY open
        self.assertTrue(self.endpoint.host_absent)
        dropped = sum(self.endpoint.write_host(frame(n)) for n in range(400))
        self.assertEqual(dropped, 400 * 64)
        self.assertEqual(self.endpoint.dropped_host_bytes, 400 * 64)
        self.assertEqual(len(self.endpoint.to_host), 0)

    def test_the_voron_case_klipper_had_the_pty_open_then_stopped(self):
        # After Klipper closed the PTY, writes no longer fail with EIO: the
        # kernel buffers them until full, then the queue grew past its limit
        # and the session ended. Now the read's EIO marks the reader gone.
        fd = os.open(str(self.endpoint.path), os.O_RDWR | os.O_NONBLOCK |
                     os.O_NOCTTY)
        self.endpoint.read_host()
        os.close(fd)                          # Klipper stopped
        self.endpoint.host_read_retry_at = 0.0
        self.endpoint.read_host()
        self.assertTrue(self.endpoint.host_absent)
        for n in range(2000):
            self.endpoint.write_host(frame(n))   # never raises
        self.assertEqual(len(self.endpoint.to_host), 0)
        self.assertEqual(self.endpoint.dropped_host_bytes, 2000 * 64)

    def test_output_written_before_the_close_is_seen_never_reaches_the_next_opener(
            self):
        # Klipper closes; frames still go to the kernel until a read sees
        # EIO (a read is skipped while frames wait for credits). The flush at
        # that EIO keeps them from the next opener.
        fd = os.open(str(self.endpoint.path), os.O_RDWR | os.O_NONBLOCK |
                     os.O_NOCTTY)
        self.endpoint.read_host()
        os.close(fd)
        for n in range(40):
            self.endpoint.write_host(frame(n))   # into the kernel buffer
        self.endpoint.host_read_retry_at = 0.0
        self.endpoint.read_host()                # EIO now
        self.assertTrue(self.endpoint.host_absent)
        reader = self.open_reader()
        self.endpoint.host_read_retry_at = 0.0
        self.endpoint.read_host()
        self.assertEqual(self.drain(reader), b"")
        self.assertEqual(self.endpoint.write_host(frame(77)), 0)
        self.assertEqual(self.drain(reader), frame(77))

    def test_the_next_opener_gets_none_of_it(self):
        self.endpoint.read_host()
        for n in range(20):
            self.endpoint.write_host(frame(n))
        fd = self.open_reader()
        self.endpoint.host_read_retry_at = 0.0
        self.endpoint.read_host()            # EAGAIN: a reader is there
        self.assertFalse(self.endpoint.host_absent)
        self.assertEqual(self.drain(fd), b"")
        self.assertEqual(self.endpoint.write_host(frame(99)), 0)
        self.assertEqual(self.drain(fd), frame(99))


class ReaderTests(EndpointCase):
    def test_a_reading_klipper_gets_every_frame_in_order(self):
        fd = self.open_reader()
        self.endpoint.read_host()
        sent = b""
        for n in range(200):
            self.assertEqual(self.endpoint.write_host(frame(n)), 0)
            sent += frame(n)
            if n % 8 == 7:
                self.assertEqual(self.drain(fd), sent)
                sent = b""
        self.assertEqual(self.drain(fd), sent)
        self.assertEqual(self.endpoint.dropped_host_bytes, 0)

    def test_a_reader_that_stops_reading_loses_its_backlog_not_the_session(
            self):
        fd = self.open_reader()
        self.endpoint.read_host()
        dropped = 0
        for n in range(2000):                # far past the kernel buffer
            dropped += self.endpoint.write_host(frame(n))
        self.assertGreater(dropped, 0)
        self.assertLessEqual(len(self.endpoint.to_host), PTY_WRITE_MAX)
        self.drain(fd)                       # it reads again
        self.endpoint.flush_host()
        self.drain(fd)
        self.assertEqual(self.endpoint.write_host(frame(7)), 0)
        self.assertEqual(self.drain(fd), frame(7))


class CoreReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.events = []
        # The relay's own support log, so every report must pass its schema
        # (the relay exits on an event outside it).
        self.log = GatewaySupportLog(Path(self.tmp.name) / "support.jsonl")
        self.addCleanup(self.log.close)

        def report(event, **fields):
            self.log.record(event, **fields)
            self.events.append((event, fields))
        self.core = CortexCore(Path(self.tmp.name), report_event=report)
        self.addCleanup(self.core.close)
        self.core.attach(1)
        self.core.accept(make_roster(1, [NodeStatus(UID, True)]).encode(
            Direction.BRIDGE_TO_HOST))

    def data(self, n):
        self.core.accept(make_node_data(UID, 0, frame(n)).encode(
            Direction.BRIDGE_TO_HOST))

    def test_one_report_per_episode_and_no_protocol_error(self):
        endpoint = self.core.nodes[UID]
        endpoint.host_read_retry_at = 0.0
        endpoint.read_host()                 # nobody reads
        for n in range(300):
            self.data(n)
        drops = [f for e, f in self.events if e == "pty_output_dropped"]
        self.assertEqual(len(drops), 1)
        self.assertEqual(drops[0]["reason"], "no-reader")
        self.assertEqual(drops[0]["node"], UID.hex())
        # Klipper opens the PTY again: a later episode is reported again.
        fd = os.open(str(endpoint.path), os.O_RDWR | os.O_NONBLOCK |
                     os.O_NOCTTY)
        endpoint.host_read_retry_at = 0.0
        endpoint.read_host()
        os.close(fd)
        endpoint.host_read_retry_at = 0.0
        endpoint.read_host()
        self.data(1)
        drops = [f for e, f in self.events if e == "pty_output_dropped"]
        self.assertEqual(len(drops), 2)

    def test_a_reader_that_does_not_read_is_reported_as_not_read(self):
        endpoint = self.core.nodes[UID]
        fd = os.open(str(endpoint.path), os.O_RDWR | os.O_NONBLOCK |
                     os.O_NOCTTY)
        self.addCleanup(os.close, fd)
        endpoint.host_read_retry_at = 0.0
        endpoint.read_host()                 # a reader is there
        for n in range(2000):                # far past the kernel buffer
            self.data(n)
        drops = [f for e, f in self.events if e == "pty_output_dropped"]
        self.assertEqual(len(drops), 1)
        self.assertEqual(drops[0]["reason"], "not-read")
        self.assertGreater(drops[0]["dropped_bytes"], 0)
        # Both lines reached the support log as written.
        lines = (Path(self.tmp.name) / "support.jsonl").read_text()
        self.assertIn('"record":"pty_output_dropped"', lines)


class SupportLogSchemaTests(unittest.TestCase):
    """The relay writes its support log through GatewaySupportLog.record,
    which raises on an event outside the schema, and the relay exits on
    that. Every event name the relay or the core reports must be in it."""

    def test_every_reported_event_is_in_the_schema(self):
        import re
        names = set()
        for name in ("cortexd.py", "relay.py"):
            text = (ROOT / "cortex_bridge" / name).read_text()
            names |= set(re.findall(
                r"(?:\b_report|\.record|\breport_event)\(\s*\"([a-z_]+)\"",
                text))
        self.assertIn("pty_output_dropped", names)
        self.assertIn("session_retry", names)
        missing = sorted(names - set(support_log._EVENT_FIELDS))
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
