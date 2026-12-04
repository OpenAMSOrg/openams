"""F-02: a node's state survives a short roster flap on bridge firmware 76+.

From 76 a mux protocol fault keeps the virtual MCU sessions, and the bridge
still flaps each online roster entry (offline, about 200 ms, online). Until
now the relay dropped the node's queued Klipper frames, the replies not yet
written to its PTY, the partial frame and Klipper's unread input at the
offline entry, which could cost a reply Klipper waits for. With the bridge's
firmware known to be 76 or later the relay keeps all of it for up to
FLAP_HOLD_S and goes on at the online entry; older firmware would run the
duplicate blocks Klipper's retransmits produce, so it keeps today's drop.
"""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cortex_bridge import cortexd  # noqa: E402
from cortex_bridge.cortexd import (  # noqa: E402
    CortexCore, Direction, FLAP_HOLD_S, MAX_CREDITS, NodeEndpoint, NodeStatus,
    make_roster)
from cortex_bridge import relay  # noqa: E402
from cortex_bridge.support_log import GatewaySupportLog  # noqa: E402

UID = bytes.fromhex("0a1b2c3d4e5f")
OTHER = bytes.fromhex("0a1b2c3d4e60")


def frame(sequence, size=16):
    """A Klipper message block: length first, 0x7E last."""
    body = bytes((size, 0x10 | (sequence & 0x0F))) + \
        bytes((sequence & 0xFF,)) * (size - 5) + b"\x00\x00"
    return body + b"\x7e"


class EndpointFlapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.endpoint = NodeEndpoint(UID, Path(self.tmp.name))
        self.addCleanup(self.endpoint.close)
        self.endpoint.apply(NodeStatus(UID, True), now=100.0)
        # Klipper has the PTY open.
        self.klipper = os.open(str(self.endpoint.path),
                               os.O_RDWR | os.O_NONBLOCK | os.O_NOCTTY)
        self.addCleanup(os.close, self.klipper)

    def queue_state(self):
        """A frame waiting for a credit, a reply not yet written, half a
        frame in the decoder."""
        ep = self.endpoint
        ep.credits = 0
        ep.frames.append(frame(1))
        ep.to_host.extend(b"reply")
        ep.decoder.buffer.extend(frame(2)[:5])

    def kept(self):
        ep = self.endpoint
        return (list(ep.frames), bytes(ep.to_host), bytes(ep.decoder.buffer))

    def test_a_short_flap_keeps_everything_and_refills_the_credits(self):
        self.queue_state()
        before = self.kept()
        self.assertEqual(self.endpoint.apply(
            NodeStatus(UID, False), hold_flap=True, now=200.0), "held")
        self.assertFalse(self.endpoint.online)
        self.assertEqual(self.endpoint.credits, 0)
        self.assertEqual(self.kept(), before)
        self.assertEqual(self.endpoint.apply(
            NodeStatus(UID, True), hold_flap=True, now=200.2), "kept")
        self.assertTrue(self.endpoint.online)
        self.assertEqual(self.endpoint.credits, MAX_CREDITS)
        self.assertEqual(self.kept(), before)
        self.assertEqual(self.endpoint.held_ms, 200)
        # The held frame goes out first once credits are back.
        self.assertEqual(self.endpoint.take_frames(), [frame(1)])

    def test_klipper_input_during_the_flap_is_read_afterwards(self):
        self.endpoint.apply(NodeStatus(UID, False), hold_flap=True, now=200.0)
        os.write(self.klipper, frame(3))     # Klipper writes meanwhile
        self.endpoint.apply(NodeStatus(UID, True), hold_flap=True, now=200.3)
        self.endpoint.host_read_retry_at = 0.0
        self.endpoint.read_host()
        self.assertEqual(self.endpoint.take_frames(), [frame(3)])

    def test_an_online_after_the_hold_starts_clean(self):
        self.queue_state()
        self.endpoint.apply(NodeStatus(UID, False), hold_flap=True, now=200.0)
        self.assertIsNone(self.endpoint.apply(
            NodeStatus(UID, True), hold_flap=True,
            now=200.0 + FLAP_HOLD_S + 0.01))
        self.assertEqual(self.kept(), ([], b"", b""))
        self.assertEqual(self.endpoint.credits, MAX_CREDITS)

    def test_an_expired_hold_drops_what_it_kept(self):
        self.queue_state()
        self.endpoint.apply(NodeStatus(UID, False), hold_flap=True, now=200.0)
        self.assertFalse(self.endpoint.expire_hold(200.0 + FLAP_HOLD_S))
        self.assertTrue(self.endpoint.expire_hold(200.0 + FLAP_HOLD_S + 0.01))
        self.assertEqual(self.kept(), ([], b"", b""))
        self.assertIsNone(self.endpoint.hold_until)
        self.assertFalse(self.endpoint.expire_hold(300.0))   # once

    def test_without_the_gate_an_offline_drops_at_once(self):
        self.queue_state()
        self.assertIsNone(self.endpoint.apply(
            NodeStatus(UID, False), hold_flap=False, now=200.0))
        self.assertEqual(self.kept(), ([], b"", b""))
        self.assertIsNone(self.endpoint.hold_until)

    def test_a_repeated_offline_entry_does_not_restart_or_end_the_hold(self):
        self.queue_state()
        before = self.kept()
        self.endpoint.apply(NodeStatus(UID, False), hold_flap=True, now=200.0)
        self.endpoint.apply(NodeStatus(UID, False), hold_flap=True, now=200.5)
        self.assertEqual(self.kept(), before)
        self.assertEqual(self.endpoint.hold_until, 200.0 + FLAP_HOLD_S)

    def test_a_node_offline_before_is_not_held(self):
        self.endpoint.apply(NodeStatus(UID, False), now=150.0)
        self.queue_state()
        self.assertIsNone(self.endpoint.apply(
            NodeStatus(UID, False), hold_flap=True, now=200.0))
        self.assertIsNone(self.endpoint.hold_until)

    def test_a_new_usb_session_ends_a_hold(self):
        self.queue_state()
        self.endpoint.apply(NodeStatus(UID, False), hold_flap=True, now=200.0)
        self.endpoint.revoke()
        self.assertIsNone(self.endpoint.hold_until)
        self.assertEqual(self.kept(), ([], b"", b""))


class CoreFlapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.events = []
        self.log = GatewaySupportLog(Path(self.tmp.name) / "support.jsonl")
        self.addCleanup(self.log.close)

        def report(event, **fields):
            self.log.record(event, **fields)   # every event in the schema
            self.events.append((event, fields))
        self.core = CortexCore(Path(self.tmp.name) / "pty",
                               report_event=report)
        self.addCleanup(self.core.close)
        self.core.attach(1)
        self.clock = [500.0]
        patcher = mock.patch.object(cortexd.time, "monotonic",
                                    lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.roster(1, (UID, True), (OTHER, True))

    def roster(self, generation, *entries):
        self.core.accept(make_roster(generation, [
            NodeStatus(uid, online) for uid, online in entries]).encode(
                Direction.BRIDGE_TO_HOST))

    def test_the_bridge_flap_keeps_the_nodes_on_76(self):
        self.core.hold_flaps = True
        ep = self.core.nodes[UID]
        ep.frames.append(frame(1))
        ep.credits = 0
        self.roster(2, (UID, False), (OTHER, False))
        self.assertEqual(list(ep.frames), [frame(1)])
        self.clock[0] += 0.2
        self.roster(3, (UID, True), (OTHER, True))
        self.assertEqual(list(ep.frames), [frame(1)])
        self.assertEqual(ep.credits, MAX_CREDITS)
        kept = [f for e, f in self.events if e == "node_flap_kept"]
        self.assertEqual(sorted(f["node"] for f in kept),
                         sorted((UID.hex(), OTHER.hex())))
        self.assertEqual({f["held_ms"] for f in kept}, {200})

    def test_no_online_within_the_hold_drops_and_reports_it(self):
        self.core.hold_flaps = True
        ep = self.core.nodes[UID]
        ep.frames.append(frame(1))
        self.roster(2, (UID, False), (OTHER, True))
        self.clock[0] += FLAP_HOLD_S + 0.1
        self.core.collect_outbound()
        self.assertEqual(list(ep.frames), [])
        expired = [f for e, f in self.events if e == "node_flap_expired"]
        self.assertEqual(expired, [{"node": UID.hex()}])

    def test_a_unit_that_left_the_roster_is_not_held(self):
        self.core.hold_flaps = True
        ep = self.core.nodes[OTHER]
        ep.frames.append(frame(1))
        self.roster(2, (UID, True))           # OTHER gone from the roster
        self.assertEqual(list(ep.frames), [])
        self.assertIsNone(ep.hold_until)

    def test_a_unit_that_leaves_the_roster_during_its_hold_is_dropped(self):
        # The bridge's flap never removes an entry. A unit gone from the
        # roster has had its session reset: what was held must not reach
        # the next one, even if it is back within the hold.
        self.core.hold_flaps = True
        ep = self.core.nodes[OTHER]
        ep.frames.append(frame(1))
        self.roster(2, (UID, True), (OTHER, False))
        self.assertIsNotNone(ep.hold_until)
        self.roster(3, (UID, True))           # OTHER gone from the roster
        self.assertEqual(list(ep.frames), [])
        self.assertIsNone(ep.hold_until)
        self.clock[0] += 0.2
        self.roster(4, (UID, True), (OTHER, True))
        self.assertFalse([e for e, f in self.events
                          if e == "node_flap_kept"])

    def test_before_76_the_flap_drops_as_before(self):
        self.assertFalse(self.core.hold_flaps)   # the default
        ep = self.core.nodes[UID]
        ep.frames.append(frame(1))
        self.roster(2, (UID, False), (OTHER, False))
        self.assertEqual(list(ep.frames), [])
        self.clock[0] += 0.2
        self.roster(3, (UID, True), (OTHER, True))
        self.assertFalse([e for e, f in self.events
                          if e.startswith("node_flap")])


class GateTests(unittest.TestCase):
    def test_only_known_firmware_76_or_later_holds_flaps(self):
        known = lambda v: {"state": "known", "version": v}  # noqa: E731
        self.assertFalse(relay.flap_hold_supported(None))
        self.assertFalse(relay.flap_hold_supported(
            {"state": "querying", "version": None}))
        self.assertFalse(relay.flap_hold_supported(known(48)))
        self.assertFalse(relay.flap_hold_supported(known(74)))
        self.assertTrue(relay.flap_hold_supported(known(76)))
        self.assertTrue(relay.flap_hold_supported(known(78)))
        # 75 and 77 are 73's code with a new number: no strict sequencing.
        self.assertFalse(relay.flap_hold_supported(known(75)))
        self.assertFalse(relay.flap_hold_supported(known(77)))
        # A fallback not listed yet: every fallback has had an odd number.
        self.assertFalse(relay.flap_hold_supported(known(79)))
        self.assertTrue(relay.flap_hold_supported(known(80)))

    def test_the_relay_sets_the_gate_from_the_reported_firmware(self):
        source = (ROOT / "cortex_bridge" / "relay.py").read_text()
        self.assertIn("self.core.hold_flaps = False", source)
        self.assertIn("self.core.hold_flaps = flap_hold_supported(reported)",
                      source)


if __name__ == "__main__":
    unittest.main()
