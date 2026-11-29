"""Follower standby: on a unit that publishes AMS_CAP_FOLLOWER_STANDBY the
follower rests whenever no print is printing or paused, is armed at every
print start and resume, and is sent again every 10 minutes during a print. A
unit without the capability keeps the follower behaviour it always had."""

import importlib
import logging
import types
import unittest

from test_oams_manager import S, manager_mod
from test_follower_after_restart import restarted_manager, lane_of

oams = importlib.import_module("oamspkg.oams")
runtime_mod = importlib.import_module("oamspkg.oams_runtime")
F = importlib.import_module("oamspkg.ams_family")

REST = manager_mod.FOLLOWER_REST_SETTLE_S
RETRY = manager_mod.FOLLOWER_REST_RETRY_S
REFRESH = manager_mod.FOLLOWER_REFRESH_S
STANDBY = (S.FOLLOWER_STANDBY, S.FOLLOWER_FORWARD)
FORWARD = (1, S.FOLLOWER_FORWARD)


class Runtime(object):
    """The real reducer; SetFollower effects reach the unit and come back as
    the real runtime reports them."""

    def __init__(self, lanes, manager):
        self._sys = S.SystemState(lanes=lanes)
        self.manager = manager

    def get_state(self):
        return self._sys

    def dispatch(self, action):
        self._sys, effects = S.reduce(self._sys, action, S.World(), 0.0)
        for e in effects:
            if isinstance(e, S.SetFollower):
                oam = self.manager.oam_by_idx[e.unit[0]]
                response = oam.set_oams_follower(e.enable, e.direction)
                if getattr(response, "follower_confirmed", True) is False:
                    self.dispatch(S.FollowerFailed(e.fps, e.unit))
                elif (getattr(response, "follower_refused", False)
                      and e.enable == S.FOLLOWER_STANDBY):
                    self.dispatch(S.FollowerFailed(e.fps, e.unit))
                elif getattr(response, "follower_refused", False):
                    self.dispatch(S.FollowerApplied(e.fps, e.unit, False))
                else:
                    self.dispatch(S.FollowerApplied(e.fps, e.unit,
                                                    e.enable == 1))


def standby_manager(following=None, capable=True, print_state="standby",
                    enabled=True, **lane_kw):
    mgr, unit = restarted_manager(following=following, **lane_kw)
    mgr.runtime = Runtime(dict(mgr.runtime.get_state().lanes), mgr)
    mgr.follower_standby_enabled = enabled
    unit.has_follower_standby = capable
    unit.follower_refusal = None
    stats = {"state": print_state}
    mgr.printer = types.SimpleNamespace(
        lookup_object=lambda n, d=None:
        types.SimpleNamespace(get_status=lambda now: stats)
        if n == "print_stats" else d)
    now = [100.0]
    mgr.reactor = types.SimpleNamespace(monotonic=lambda: now[0])
    return mgr, unit, stats, now


def tick(mgr, now, seconds=0.0):
    """One monitor tick's follower steps, `seconds` later."""
    now[0] += seconds
    mgr._arm_followers_for_print(now[0])
    mgr._reestablish_followers_after_restart()
    mgr._refresh_followers(now[0])
    mgr._rest_followers(now[0])


def settle(mgr, now):
    """Ticks long enough for a lane that wants to rest to rest."""
    tick(mgr, now, 1.0)
    tick(mgr, now, REST)


class CapabilityTests(unittest.TestCase):
    def test_the_capability_is_read_from_the_unit(self):
        caps, _ = F.resolve_capabilities("ams_ht", {
            "AMS_FAMILY": "ams_ht", "AMS_BAYS": 1,
            "AMS_CAP_FOLLOWER_STANDBY": 1})
        self.assertIs(caps["follower_standby"], True)
        caps, _ = F.resolve_capabilities("ams_ht", {
            "AMS_FAMILY": "ams_ht", "AMS_BAYS": 1})
        self.assertFalse(caps.get("follower_standby", False))


class FakeCmd(object):
    def __init__(self, unit, reply=None):
        self.unit = unit
        self.reply = reply
        self.sent = []

    def send(self, args):
        self.sent.append(list(args))
        if self.reply is not None:
            self.unit._follower_reply = self.reply


def bare_unit(caps, reply=None):
    o = oams.OAMS.__new__(oams.OAMS)
    o.oams_idx = 1
    o.capabilities = caps
    o.link_reachable = True
    o.reactor = types.SimpleNamespace(monotonic=lambda: 0.0,
                                      pause=lambda t: None)

    def no_motion():
        raise AssertionError("standby needs no motion permission")
    o._require_motion = no_motion
    o.oams_follower_cmd = FakeCmd(o, reply)
    return o


class DriverTests(unittest.TestCase):
    def test_standby_is_sent_and_answered_stopped(self):
        o = bare_unit({"follower_standby": True},
                      {"action": oams.OAMS_STATUS_STOPPED, "code": 0,
                       "value": None})
        self.assertTrue(o.has_follower_standby)
        self.assertIsNone(o.set_oams_follower(*STANDBY))
        self.assertEqual(o.oams_follower_cmd.sent, [list(STANDBY)])
        self.assertIsNone(o.follower_refusal)

    def test_a_refused_standby_is_reported(self):
        o = bare_unit({"follower_standby": True},
                      {"action": oams.OAMS_STATUS_STOPPED,
                       "code": oams.OAMS_OP_CODE_ERROR_BUSY, "value": None})
        o._failure_reason = lambda code, value, calibrating: None
        with self.assertLogs(level=logging.WARNING):
            result = o.set_oams_follower(*STANDBY)
        self.assertTrue(result.follower_refused)
        self.assertIn("standby", o.follower_refusal)

    def test_never_sent_without_the_capability(self):
        for caps in ({}, {"follower_standby": False}):
            o = bare_unit(caps)
            self.assertFalse(o.has_follower_standby)
            result = o.set_oams_follower(*STANDBY)
            self.assertTrue(result.follower_refused)
            self.assertEqual(o.oams_follower_cmd.sent, [])


class RuntimeTests(unittest.TestCase):
    def _runtime(self, response):
        rt = runtime_mod.Runtime.__new__(runtime_mod.Runtime)
        unit = types.SimpleNamespace(
            set_oams_follower=lambda enable, direction: response)
        rt.resolve_oam = lambda idx: unit
        rt.actions = []
        rt.dispatch = rt.actions.append
        return rt

    def test_a_confirmed_standby_is_not_following(self):
        rt = self._runtime(None)
        rt._apply(S.SetFollower((1, 0), S.FOLLOWER_STANDBY,
                                S.FOLLOWER_FORWARD, "fps1"))
        self.assertEqual(rt.actions, [S.FollowerApplied("fps1", (1, 0),
                                                        False)])

    def test_a_refused_standby_leaves_the_follower_unknown(self):
        rt = self._runtime(oams.FollowerResult(refused=True, reason="no"))
        rt._apply(S.SetFollower((1, 0), S.FOLLOWER_STANDBY,
                                S.FOLLOWER_FORWARD, "fps1"))
        self.assertEqual(rt.actions, [S.FollowerFailed("fps1", (1, 0))])

    def test_forward_is_still_following(self):
        rt = self._runtime(None)
        rt._apply(S.SetFollower((1, 0), 1, S.FOLLOWER_FORWARD, "fps1"))
        self.assertEqual(rt.actions, [S.FollowerApplied("fps1", (1, 0),
                                                        True)])


class LaneStateTests(unittest.TestCase):
    def _lane(self, **kw):
        return S.LaneState(op=S.OP_LOADED, unit=(1, 0), group="T0", **kw)

    def _reduce(self, lane, *actions):
        system = S.SystemState(lanes={"fps1": lane})
        for action in actions:
            system, _ = S.reduce(system, action, S.World(), 0.0)
        return system.lanes["fps1"]

    def test_standby_is_a_known_stopped_state(self):
        lane = self._reduce(self._lane(following=True),
                            S.Follow("fps1", S.FOLLOWER_STANDBY,
                                     S.FOLLOWER_FORWARD),
                            S.FollowerApplied("fps1", (1, 0), False))
        self.assertIs(lane.following, False)
        self.assertTrue(lane.standby)
        self.assertEqual(lane.op, S.OP_LOADED)
        self.assertEqual(lane.unit, (1, 0))

    def test_follower_on_ends_standby(self):
        lane = self._reduce(self._lane(following=False, standby=True),
                            S.Follow("fps1", 1, S.FOLLOWER_FORWARD))
        self.assertIs(lane.following, True)
        self.assertFalse(lane.standby)

    def test_a_stop_or_a_failure_ends_standby(self):
        lane = self._reduce(self._lane(following=False, standby=True),
                            S.Follow("fps1", 0, S.FOLLOWER_REVERSE))
        self.assertFalse(lane.standby)
        lane = self._reduce(self._lane(following=False, standby=True),
                            S.FollowerFailed("fps1", (1, 0)))
        self.assertIsNone(lane.following)
        self.assertFalse(lane.standby)

    def test_an_unload_ends_standby(self):
        lane = self._reduce(self._lane(following=False, standby=True),
                            S.Unload("fps1"))
        self.assertFalse(lane.standby)


class StatusTests(unittest.TestCase):
    def test_the_lane_shows_its_follower_state(self):
        mgr, _, _, _ = standby_manager()
        for kw, word in (({"following": True}, "following"),
                         ({"following": False}, "off"),
                         ({"following": None}, "unknown"),
                         ({"following": False, "standby": True}, "standby")):
            lane = S.LaneState(op=S.OP_LOADED, unit=(1, 0), group="T0", **kw)
            self.assertEqual(mgr._lane_status_base("fps1", lane)["follower"],
                             word, kw)


class StandbyManagerTests(unittest.TestCase):
    def assertRests(self, mgr):
        lane = lane_of(mgr)
        self.assertIs(lane.following, False)
        self.assertTrue(lane.standby)
        self.assertTrue(mgr._motion_settled("fps1", lane))
        self.assertEqual(mgr._lane_status("fps1", lane)["follower"],
                         "standby")

    def test_startup_rests_instead_of_arming(self):
        # After a start the follower is unknown: it rests at once, never
        # armed forward, so the lane is settled again right away.
        mgr, unit, _, now = standby_manager(following=None)
        mgr._queue_standby(["fps1"])
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now)
        self.assertEqual(unit.sent, [STANDBY])
        self.assertRests(mgr)
        tick(mgr, now, 1000.0)
        self.assertEqual(unit.sent, [STANDBY])    # sent once

    def test_an_armed_follower_waits_before_it_rests(self):
        mgr, unit, _, now = standby_manager(following=True)
        mgr._queue_standby(["fps1"])
        tick(mgr, now)
        tick(mgr, now, REST - 1.0)
        self.assertEqual(unit.sent, [])           # still settling
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 2.0)
        self.assertEqual(unit.sent, [STANDBY])
        self.assertRests(mgr)

    def test_an_unknown_follower_waits_for_a_running_macro(self):
        mgr, unit, _, now = standby_manager(following=None)
        mgr.idle_timeout = types.SimpleNamespace(
            get_status=lambda now: {"state": "Printing"})
        for _ in range(5):
            tick(mgr, now, REST)
        self.assertEqual(unit.sent, [])
        mgr.idle_timeout = types.SimpleNamespace(
            get_status=lambda now: {"state": "Ready"})
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [STANDBY])

    def test_an_older_unit_keeps_todays_behaviour(self):
        mgr, unit, stats, now = standby_manager(following=None,
                                                capable=False)
        mgr._queue_standby(["fps1"])
        tick(mgr, now)
        self.assertEqual(unit.sent, [FORWARD])    # re-armed as before
        tick(mgr, now, 1000.0)
        stats["state"] = "printing"
        tick(mgr, now, 1.0)
        tick(mgr, now, REFRESH + 1.0)
        stats["state"] = "complete"
        settle(mgr, now)
        self.assertEqual(unit.sent, [FORWARD])
        self.assertIs(lane_of(mgr).following, True)

    def test_standby_is_off_unless_the_config_asks_for_it(self):
        # A capable unit behaves exactly like an older one by default.
        mgr, unit, stats, now = standby_manager(following=None,
                                                enabled=False)
        mgr._queue_standby(["fps1"])
        tick(mgr, now)
        self.assertEqual(unit.sent, [FORWARD])    # re-armed as before
        tick(mgr, now, 1000.0)
        stats["state"] = "printing"
        tick(mgr, now, 1.0)
        tick(mgr, now, REFRESH + 1.0)
        stats["state"] = "complete"
        settle(mgr, now)
        self.assertEqual(unit.sent, [FORWARD])
        self.assertIs(lane_of(mgr).following, True)

    def test_print_start_arms_even_a_lane_reading_following(self):
        mgr, unit, stats, now = standby_manager(following=True)
        tick(mgr, now)
        stats["state"] = "printing"
        mgr.idle_timeout = types.SimpleNamespace(
            get_status=lambda now: {"state": "Printing"})
        tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [FORWARD])
        self.assertIs(lane_of(mgr).following, True)

    def test_resume_arms_again(self):
        mgr, unit, stats, now = standby_manager(following=True,
                                                print_state="printing")
        tick(mgr, now)
        self.assertEqual(unit.sent, [FORWARD])
        stats["state"] = "paused"
        tick(mgr, now, 1.0)
        settle(mgr, now)
        self.assertEqual(unit.sent, [FORWARD])    # paused: stays armed
        stats["state"] = "printing"
        tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [FORWARD, FORWARD])

    def test_refresh_every_ten_minutes_while_printing_or_paused(self):
        mgr, unit, stats, now = standby_manager(following=True,
                                                print_state="printing")
        tick(mgr, now)
        self.assertEqual(unit.sent, [FORWARD])    # the print's arming
        tick(mgr, now, 1.0)
        tick(mgr, now, REFRESH - 2.0)
        self.assertEqual(unit.sent, [FORWARD])
        tick(mgr, now, 2.0)
        self.assertEqual(unit.sent, [FORWARD] * 2)
        stats["state"] = "paused"
        tick(mgr, now, REFRESH)
        self.assertEqual(unit.sent, [FORWARD] * 3)
        self.assertEqual(STANDBY in unit.sent, False)

    def test_the_update_hold_wins_over_the_refresh(self):
        mgr, unit, _, now = standby_manager(following=True,
                                            print_state="printing")
        tick(mgr, now)
        tick(mgr, now, 1.0)
        mgr._update_hold_until = now[0] + 10 * REFRESH
        tick(mgr, now, REFRESH + 1.0)
        self.assertEqual(unit.sent, [FORWARD])

    def test_print_end_rests_the_follower(self):
        for end in ("complete", "cancelled", "error", "standby"):
            mgr, unit, stats, now = standby_manager(following=True,
                                                    print_state="printing")
            tick(mgr, now)
            stats["state"] = end
            tick(mgr, now, 1.0)
            self.assertEqual(unit.sent, [FORWARD], end)
            with self.assertLogs(level=logging.INFO):
                settle(mgr, now)
            self.assertEqual(unit.sent, [FORWARD, STANDBY], end)
            self.assertRests(mgr)

    def test_a_flow_outside_a_print_ends_in_standby(self):
        mgr, unit, _, now = standby_manager(following=False, standby=True)
        tick(mgr, now)
        # A load ran (a new op generation) and left the follower armed.
        mgr.runtime._sys = S.SystemState(lanes={"fps1": S.replace(
            lane_of(mgr), following=True, standby=False,
            op_gen=lane_of(mgr).op_gen + 1)})
        with self.assertLogs(level=logging.INFO):
            settle(mgr, now)
        self.assertEqual(unit.sent, [STANDBY])
        self.assertRests(mgr)

    def test_a_flow_waits_until_its_gcode_is_done(self):
        mgr, unit, _, now = standby_manager(following=False)
        tick(mgr, now)
        mgr.idle_timeout = types.SimpleNamespace(
            get_status=lambda now: {"state": "Printing"})
        mgr.runtime._sys = S.SystemState(lanes={"fps1": S.replace(
            lane_of(mgr), following=True, op_gen=lane_of(mgr).op_gen + 1)})
        settle(mgr, now)
        tick(mgr, now, 1000.0)
        self.assertEqual(unit.sent, [])           # the macro still runs
        mgr.idle_timeout = types.SimpleNamespace(
            get_status=lambda now: {"state": "Ready"})
        with self.assertLogs(level=logging.INFO):
            settle(mgr, now)
        self.assertEqual(unit.sent, [STANDBY])

    def test_a_console_follower_outside_a_print_is_left_alone(self):
        mgr, unit, _, now = standby_manager(following=False, standby=True)
        tick(mgr, now)
        mgr.runtime.dispatch(S.Follow("fps1", 1, S.FOLLOWER_FORWARD))
        settle(mgr, now)
        tick(mgr, now, 1000.0)
        self.assertEqual(unit.sent, [FORWARD])

    def test_a_unit_back_outside_a_print_rests(self):
        mgr, unit, _, now = standby_manager(following=False, standby=True)
        tick(mgr, now)
        mgr._rearm_followers_of_unit(1)
        self.assertEqual(mgr._follower_rearm, {})
        with self.assertLogs(level=logging.INFO):
            settle(mgr, now)
        self.assertEqual(unit.sent, [STANDBY])
        self.assertRests(mgr)

    def test_a_unit_back_during_a_print_is_armed(self):
        mgr, unit, _, now = standby_manager(following=True,
                                            print_state="printing")
        tick(mgr, now)
        mgr.idle_timeout = types.SimpleNamespace(
            get_status=lambda now: {"state": "Printing"})
        mgr._rearm_followers_of_unit(1)
        tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [FORWARD, FORWARD])

    def test_the_update_hold_release_rests_outside_a_print(self):
        mgr, unit, _, now = standby_manager(following=False)
        tick(mgr, now)
        mgr._update_hold_until = now[0] + 600.0
        mgr._queue_standby(["fps1"])
        settle(mgr, now)
        self.assertEqual(unit.sent, [])           # held: nothing at all
        with self.assertLogs(level=logging.INFO):
            mgr._release_update_hold("released")
        self.assertEqual(mgr._follower_rearm, {})
        with self.assertLogs(level=logging.INFO):
            settle(mgr, now)
        self.assertEqual(unit.sent, [STANDBY])

    def test_a_refused_standby_stops_retries_and_gives_up(self):
        mgr, unit, _, now = standby_manager(following=True)
        mgr._queue_standby(["fps1"])

        def refuse(enable, direction):
            unit.sent.append((enable, direction))
            if enable == S.FOLLOWER_STANDBY:
                unit.follower_refusal = "busy"
                return types.SimpleNamespace(follower_refused=True,
                                             reason="busy")
            unit.follower_refusal = None
            return None
        unit.set_oams_follower = refuse
        with self.assertLogs(level=logging.INFO) as logs:
            tick(mgr, now)
            for _ in range(20):
                tick(mgr, now, max(RETRY) + REST)
        standby = [c for c in unit.sent if c == STANDBY]
        self.assertEqual(len(standby), len(RETRY) + 1)
        self.assertIn((0, S.FOLLOWER_REVERSE), unit.sent)
        lane = lane_of(mgr)
        self.assertIs(lane.following, False)      # stopped, known
        self.assertFalse(lane.standby)
        self.assertTrue(mgr._motion_settled("fps1", lane))
        self.assertTrue(any("stopped instead" in m for m in logs.output))

    def test_never_during_a_print(self):
        mgr, unit, _, now = standby_manager(following=None,
                                            print_state="printing")
        mgr._queue_standby(["fps1"])
        mgr.idle_timeout = types.SimpleNamespace(
            get_status=lambda now: {"state": "Printing"})
        for _ in range(5):
            tick(mgr, now, REST + 1.0)
        self.assertNotIn(STANDBY, unit.sent)


if __name__ == "__main__":
    unittest.main()
