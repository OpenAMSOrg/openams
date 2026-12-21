# A legacy-protocol unit (the STM32F072 board: no OAMS_PROTOCOL_VERSION) sends
# no reply to an accepted follower request, but can refuse one BUSY. That
# refusal must not make every later unanswered reverse follower read as
# unconfirmed, and its follower_failed must not outlive a Reset (voron350,
# 2026-12-19/20: one BUSY after a stalled unload failed PRINT_END's unload six
# hours later with "the unit did not confirm the reverse follower within 4.5 s").
#
#   cd openams && python3 -m unittest test.test_legacy_reverse_follower

import importlib
import os
import sys
import types
import unittest
from collections import deque

_SRC = os.path.join(os.path.dirname(__file__), "..", "src")
if "oamspkg" not in sys.modules:
    _pkg = types.ModuleType("oamspkg")
    _pkg.__path__ = [_SRC]
    sys.modules["oamspkg"] = _pkg
sys.modules.setdefault("mcu", types.ModuleType("mcu"))

oams = importlib.import_module("oamspkg.oams")
OAMS = oams.OAMS


class FakeReactor:
    NEVER = 9e99

    def __init__(self):
        self.t = 100.0
        self.on_pause = None

    def monotonic(self):
        return self.t

    def pause(self, until):
        if self.on_pause is not None:
            hook, self.on_pause = self.on_pause, None
            hook()
        self.t = max(self.t, until)
        return self.t


class FakeCmd:
    def __init__(self):
        self.sent = []

    def send(self, args=None):
        self.sent.append(args)


def make_legacy_unit():
    o = OAMS.__new__(OAMS)
    o.oams_idx = 1
    o.reactor = FakeReactor()
    o.oams_follower_cmd = FakeCmd()
    o.capabilities = {}          # the STM32F072 board publishes no AMS_* caps
    o.protocol_version = None    # legacy mode
    o.link_reachable = None
    o.runtime = None
    o._use_gen_protocol = False
    o._use_wide_gen_protocol = False
    o._retry_busy_load = lambda params, wire_gen: False
    o.status_loading = oams.OAMS_STATUS_LOADING
    o.status_unloading = oams.OAMS_STATUS_UNLOADING
    o.status_calibrating = oams.OAMS_STATUS_CALIBRATING
    o.status_error = oams.OAMS_STATUS_ERROR
    return o


def busy(o):
    o._apply_action_status({"action": oams.OAMS_STATUS_REVERSE_FOLLOWING,
                            "code": oams.OAMS_OP_CODE_ERROR_BUSY,
                            "value": 0})


def reverse(o):
    return o.set_oams_follower(1, oams.FOLLOWER_REVERSE)


class LegacyReverseFollowerTests(unittest.TestCase):

    def test_unanswered_reverse_follower_is_accepted(self):
        o = make_legacy_unit()
        self.assertIsNone(reverse(o))

    def test_busy_refusal_does_not_latch_replies_expected(self):
        o = make_legacy_unit()
        busy(o)          # the running follower failed BUSY (no one waiting)
        self.assertFalse(o._follower_replies_seen)
        self.assertIsNone(reverse(o))   # later silent request: still accepted

    def test_busy_reply_to_the_request_is_still_a_refusal(self):
        o = make_legacy_unit()
        o.reactor.on_pause = lambda: busy(o)
        result = reverse(o)
        self.assertIsNotNone(result)
        self.assertTrue(result.follower_refused)
        self.assertIn("refused the reverse follower", result.reason)

    def test_a_unit_that_confirms_must_keep_confirming(self):
        o = make_legacy_unit()
        o.reactor.on_pause = lambda: o._apply_action_status(
            {"action": oams.OAMS_STATUS_REVERSE_FOLLOWING,
             "code": oams.OAMS_OP_CODE_SUCCESS, "value": 0})
        self.assertIsNone(reverse(o))
        self.assertTrue(o._follower_replies_seen)
        result = reverse(o)             # now silent: not confirmed
        self.assertIsNotNone(result)
        self.assertIn("did not confirm the reverse follower", result.reason)


def no_spool(o):
    o._apply_action_status({"action": oams.OAMS_STATUS_STOPPED,
                            "code": oams.OAMS_OP_CODE_NO_SPOOL_IN_BAY,
                            "value": 0})


class NoSpoolRefusalTests(unittest.TestCase):
    """The firmware refuses a follower enable with no spool detected as a
    STOPPED status with NO_SPOOL_IN_BAY, not the requested direction."""

    def test_a_legacy_unit_refusing_a_reverse_enable_is_a_refusal(self):
        o = make_legacy_unit()
        o.reactor.on_pause = lambda: no_spool(o)
        result = reverse(o)
        self.assertIsNotNone(result)
        self.assertTrue(result.follower_refused)
        self.assertIn("refused the reverse follower (no spool present",
                      result.reason)
        self.assertFalse(o._follower_replies_seen)

    def test_a_legacy_unit_refusing_a_forward_enable_is_a_refusal(self):
        o = make_legacy_unit()
        o.reactor.on_pause = lambda: no_spool(o)
        result = o.set_oams_follower(1, oams.FOLLOWER_FORWARD)
        self.assertIsNotNone(result)
        self.assertIn("refused the forward follower (no spool present",
                      result.reason)

    def test_a_c1_unit_refusing_is_told_at_once_not_as_unconfirmed(self):
        o = make_legacy_unit()
        o.protocol_version = 3
        pauses = []

        def answer():
            pauses.append(1)
            no_spool(o)
        o.reactor.on_pause = answer
        result = reverse(o)
        self.assertIn("no spool present", result.reason)
        self.assertNotIn("did not confirm", result.reason)
        self.assertEqual(len(pauses), 1)

    def test_a_stopped_success_is_still_not_an_enable_answer(self):
        o = make_legacy_unit()
        o.reactor.on_pause = lambda: o._apply_action_status(
            {"action": oams.OAMS_STATUS_STOPPED,
             "code": oams.OAMS_OP_CODE_SUCCESS, "value": 0})
        self.assertIsNone(reverse(o))   # legacy silence: accepted as before


class ResetClearsFollowerFailureTests(unittest.TestCase):

    def test_clear_errors_forgets_the_stopped_reverse_follower(self):
        o = make_legacy_unit()
        busy(o)
        self.assertIn("reverse follower stopped", o.follower_failed)
        o.bay_count = 4
        o.oams_set_led_error_cmd = None
        o.oams_spool_query_spool_cmd = None
        o._gen_queue = deque()
        o._drop_held_load = lambda: None
        o._drop_hub_hold = lambda: None
        o.clear_errors()
        self.assertIsNone(o.follower_failed)


if __name__ == "__main__":
    unittest.main()
