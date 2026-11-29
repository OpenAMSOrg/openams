"""Follower standby, opt-in with `follower_standby: True`, and only on a unit
whose bridge reports the reworked standby (AMS_CAP_FOLLOWER_STANDBY 2, Cortex
Bridge firmware 43). There the follower rests while Klipper's idle_timeout
reads Idle and no print is printing or paused, is armed again as soon as the
printer leaves Idle (a print, a resume, a manual move or extrusion, a macro)
and at every print start and resume, and is sent again every 10 minutes while
it is wanted armed. A unit with the first standby (firmware 41 and 42) is
never sent it, and every other unit keeps the follower armed while a lane is
loaded."""

import importlib
import logging
import types
import unittest

from test_oams_manager import S, manager_mod
from test_follower_after_restart import restarted_manager, lane_of

oams = importlib.import_module("oamspkg.oams")
runtime_mod = importlib.import_module("oamspkg.oams_runtime")
F = importlib.import_module("oamspkg.ams_family")

RETRY = manager_mod.FOLLOWER_REST_RETRY_S
REFRESH = manager_mod.FOLLOWER_REFRESH_S
BUSY_RETRY = manager_mod.FOLLOWER_ARM_BUSY_RETRY_S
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


class Reactor(object):
    """monotonic() and register_callback(), whose callbacks run only when a
    test says so (`run`), as Klipper runs them on its next turn."""

    def __init__(self, now):
        self.now = now
        self.callbacks = []

    def monotonic(self):
        return self.now[0]

    def register_callback(self, callback, waketime=0.0):
        self.callbacks.append((waketime, callback))

    def run(self):
        """Run the callbacks that are due; one may register another."""
        due = [cb for cb in self.callbacks if cb[0] <= self.now[0]]
        self.callbacks = [cb for cb in self.callbacks
                          if cb[0] > self.now[0]]
        for _waketime, callback in due:
            callback(self.now[0])
        return len(due)


class Printer(object):
    """idle_timeout's state and print_stats', set by each test."""

    def __init__(self, idle, print_state):
        self.idle = {"state": idle}
        self.stats = {"state": print_state}

    def set(self, idle=None, print_state=None):
        if idle is not None:
            self.idle["state"] = idle
        if print_state is not None:
            self.stats["state"] = print_state


def standby_manager(following=None, level=S.FOLLOWER_STANDBY_FIXED,
                    enabled=True, idle="Idle", print_state="standby",
                    **lane_kw):
    mgr, unit = restarted_manager(following=following, **lane_kw)
    mgr.runtime = Runtime(dict(mgr.runtime.get_state().lanes), mgr)
    mgr.follower_standby_enabled = enabled
    unit.follower_standby_level = level
    unit.follower_refusal = None
    printer = Printer(idle, print_state)
    mgr.printer = types.SimpleNamespace(
        lookup_object=lambda n, d=None:
        types.SimpleNamespace(get_status=lambda now: printer.stats)
        if n == "print_stats" else d)
    mgr.idle_timeout = types.SimpleNamespace(
        get_status=lambda now: printer.idle)
    now = [100.0]
    mgr.reactor = Reactor(now)
    return mgr, unit, printer, now


def tick(mgr, now, seconds=0.0):
    """One monitor tick's follower steps, `seconds` later."""
    now[0] += seconds
    mgr._arm_followers_for_print(now[0])
    mgr._arm_followers_for_activity(now[0])
    mgr._reestablish_followers_after_restart()
    mgr._refresh_followers(now[0])
    mgr._rest_followers(now[0])


def wait(mgr, now, seconds, step=60.0):
    """Monitor ticks every `step` seconds for `seconds`."""
    end = now[0] + seconds
    while now[0] + step <= end:
        tick(mgr, now, step)
    tick(mgr, now, end - now[0])


class CapabilityTests(unittest.TestCase):
    def test_the_capability_is_read_from_the_unit(self):
        caps, _ = F.resolve_capabilities("ams_ht", {
            "AMS_FAMILY": "ams_ht", "AMS_BAYS": 1,
            "AMS_CAP_FOLLOWER_STANDBY": 1})
        self.assertIs(caps["follower_standby"], True)
        self.assertEqual(caps["follower_standby_level"], 1)
        caps, _ = F.resolve_capabilities("ams_ht", {
            "AMS_FAMILY": "ams_ht", "AMS_BAYS": 1})
        self.assertFalse(caps.get("follower_standby", False))
        self.assertNotIn("follower_standby_level", caps)

    def test_the_reworked_standby_is_level_two(self):
        caps, _ = F.resolve_capabilities("ams2", {
            "AMS_FAMILY": "ams2", "AMS_BAYS": 4,
            "AMS_CAP_FOLLOWER_STANDBY": 2})
        self.assertIs(caps["follower_standby"], True)
        self.assertEqual(caps["follower_standby_level"], 2)
        caps, _ = F.resolve_capabilities("ams2", {
            "AMS_FAMILY": "ams2", "AMS_BAYS": 4,
            "AMS_CAP_FOLLOWER_STANDBY": 0})
        self.assertIs(caps["follower_standby"], False)
        self.assertEqual(caps["follower_standby_level"], 0)

    def test_the_driver_reports_the_level(self):
        for caps, level in (({}, 0),
                            ({"follower_standby": False}, 0),
                            ({"follower_standby": True}, 1),
                            ({"follower_standby": True,
                              "follower_standby_level": 1}, 1),
                            ({"follower_standby": True,
                              "follower_standby_level": 2}, 2)):
            o = oams.OAMS.__new__(oams.OAMS)
            o.capabilities = caps
            self.assertEqual(o.follower_standby_level, level, caps)


REWORKED = {"follower_standby": True, "follower_standby_level": 2}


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
        o = bare_unit(REWORKED,
                      {"action": oams.OAMS_STATUS_STOPPED, "code": 0,
                       "value": None})
        self.assertTrue(o.has_follower_standby)
        self.assertIsNone(o.set_oams_follower(*STANDBY))
        self.assertEqual(o.oams_follower_cmd.sent, [list(STANDBY)])
        self.assertIsNone(o.follower_refusal)

    def test_a_refused_standby_is_reported(self):
        o = bare_unit(REWORKED,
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

    def test_never_sent_to_a_unit_with_the_first_standby(self):
        # Cortex Bridge firmware 41 and 42 (AMS_CAP_FOLLOWER_STANDBY 1): its
        # standby made an AMS 2 Pro stop reacting to newly inserted filament.
        for caps in ({"follower_standby": True},
                     {"follower_standby": True, "follower_standby_level": 1}):
            o = bare_unit(caps)
            self.assertTrue(o.has_follower_standby)
            result = o.set_oams_follower(*STANDBY)
            self.assertTrue(result.follower_refused)
            self.assertIn("firmware 43", o.follower_refusal)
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
    """The idle_timeout rule. A manager that has been running sees the
    printer's state before the test changes it (`fresh=False`); a fresh one
    is a Klipper start."""

    def manager(self, fresh=False, **kw):
        mgr, unit, printer, now = standby_manager(**kw)
        if not fresh:
            active = mgr._followers_active(now[0])
            mgr._followers_were_active = active
            mgr._follower_rest_active = active
            mgr._print_was_active = mgr._print_job_active(now[0])
        return mgr, unit, printer, now

    def assertRests(self, mgr):
        lane = lane_of(mgr)
        self.assertIs(lane.following, False)
        self.assertTrue(lane.standby)
        self.assertTrue(mgr._motion_settled("fps1", lane))
        self.assertEqual(mgr._lane_status("fps1", lane)["follower"],
                         "standby")

    def assertArmed(self, mgr):
        lane = lane_of(mgr)
        self.assertIs(lane.following, True)
        self.assertFalse(lane.standby)
        self.assertEqual(lane.direction, S.FOLLOWER_FORWARD)

    def resting(self, **kw):
        """A manager whose lane rests in standby while the printer is
        Idle."""
        return self.manager(following=False, standby=True, **kw)

    # ------------------------------------------------------- Klipper start

    def test_a_start_while_idle_rests_at_once(self):
        mgr, unit, _, now = self.manager(fresh=True, following=None)
        mgr._queue_standby(["fps1"])
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now)
        self.assertEqual(unit.sent, [STANDBY])
        self.assertRests(mgr)
        wait(mgr, now, 3600.0)
        self.assertEqual(unit.sent, [STANDBY])    # sent once

    def test_a_start_while_not_idle_arms(self):
        # Printing: a macro or a manual move runs as Klipper comes up; the
        # follower is armed at once, not once the G-code is done.
        for state in ("Ready", "Printing"):
            mgr, unit, _, now = self.manager(fresh=True, following=None,
                                             idle=state)
            mgr._queue_standby(["fps1"])
            with self.assertLogs(level=logging.INFO):
                tick(mgr, now)
            self.assertEqual(unit.sent, [FORWARD], state)
            self.assertArmed(mgr)
            wait(mgr, now, REFRESH - 60.0)
            self.assertEqual(unit.sent, [FORWARD], state)

    # --------------------------------------------------- going Idle and back

    def test_going_idle_rests_at_once(self):
        mgr, unit, printer, now = self.manager(following=True, idle="Ready")
        wait(mgr, now, 500.0)
        self.assertEqual(unit.sent, [])
        printer.set(idle="Idle")
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [STANDBY])
        self.assertRests(mgr)

    def test_ready_keeps_it_armed_and_refreshed(self):
        # A long manual session, or an idle_timeout longer than 30 minutes:
        # the refresh keeps the unit from resting it on its own.
        mgr, unit, _, now = self.manager(following=True, idle="Ready")
        wait(mgr, now, 3 * REFRESH + 60.0)
        self.assertEqual(unit.sent, [FORWARD] * 3)
        self.assertArmed(mgr)

    def test_leaving_idle_arms_on_the_next_tick(self):
        mgr, unit, printer, now = self.resting()
        tick(mgr, now)
        self.assertEqual(unit.sent, [])
        printer.set(idle="Printing")
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [FORWARD])
        self.assertArmed(mgr)

    def test_leaving_idle_arms_in_the_next_reactor_turn(self):
        # A manual extrusion right after Idle: Klipper's idle_timeout goes
        # Printing as the move is queued, at least 250 ms before it starts.
        # The event only schedules the arming (nothing waits inside the
        # toolhead); the reactor's next turn sends it, no monitor tick.
        mgr, unit, printer, now = self.resting()
        printer.set(idle="Printing")
        mgr._handle_idle_timeout_printing(now[0] + 0.25)
        self.assertEqual(unit.sent, [])
        self.assertEqual(len(mgr.reactor.callbacks), 1)
        with self.assertLogs(level=logging.INFO):
            mgr.reactor.run()
        self.assertEqual(unit.sent, [FORWARD])
        self.assertArmed(mgr)
        tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [FORWARD])    # the tick adds nothing

    def test_a_busy_tick_delays_the_fast_arming_briefly(self):
        mgr, unit, printer, now = self.resting()
        printer.set(idle="Printing")
        mgr._handle_idle_timeout_printing(now[0] + 0.25)
        mgr._monitor_busy = True                  # a tick waits on a unit
        self.assertEqual(mgr.reactor.run(), 1)
        self.assertEqual(unit.sent, [])
        self.assertEqual([w for w, _ in mgr.reactor.callbacks],
                         [now[0] + BUSY_RETRY])
        mgr._monitor_busy = False
        now[0] += BUSY_RETRY
        with self.assertLogs(level=logging.INFO):
            mgr.reactor.run()
        self.assertEqual(unit.sent, [FORWARD])
        self.assertFalse(mgr._monitor_busy)

    def test_activity_while_not_idle_adds_nothing(self):
        mgr, unit, printer, now = self.manager(following=True, idle="Ready")
        printer.set(idle="Printing")
        mgr._handle_idle_timeout_printing(now[0] + 0.25)
        self.assertEqual(mgr.reactor.callbacks, [])
        tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [])

    # ---------------------------------------------------------------- prints

    def test_a_print_start_from_idle_arms(self):
        mgr, unit, printer, now = self.resting()
        printer.set(idle="Printing", print_state="printing")
        mgr._handle_idle_timeout_printing(now[0] + 0.25)
        with self.assertLogs(level=logging.INFO):
            mgr.reactor.run()
            tick(mgr, now, 1.0)
        # The print's own arming may send it once more; never standby.
        self.assertEqual(set(unit.sent), {FORWARD})
        self.assertArmed(mgr)

    def test_resume_arms_again(self):
        mgr, unit, printer, now = self.manager(
            following=True, idle="Printing", print_state="printing")
        printer.set(idle="Ready", print_state="paused")
        wait(mgr, now, 300.0)
        self.assertEqual(unit.sent, [])           # paused: stays armed
        printer.set(idle="Printing", print_state="printing")
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [FORWARD])

    def test_a_paused_print_stays_armed_when_idle_timeout_goes_idle(self):
        # Klipper's idle_timeout ignores a pause: after its timeout it runs
        # its idle G-code and reads Idle. The paused print keeps its
        # follower armed, refreshed, until it is resumed or ends.
        mgr, unit, printer, now = self.manager(
            following=True, idle="Printing", print_state="printing")
        printer.set(idle="Ready", print_state="paused")
        wait(mgr, now, 300.0)
        printer.set(idle="Idle")
        wait(mgr, now, 3 * REFRESH)
        self.assertNotIn(STANDBY, unit.sent)
        self.assertGreaterEqual(unit.sent.count(FORWARD), 2)
        self.assertArmed(mgr)
        printer.set(print_state="cancelled")      # still Idle
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent[-1], STANDBY)
        self.assertRests(mgr)

    def test_a_print_end_rests_once_the_printer_is_idle(self):
        for end in ("complete", "cancelled", "error", "standby"):
            mgr, unit, printer, now = self.manager(
                following=True, idle="Printing", print_state="printing")
            printer.set(idle="Ready", print_state=end)
            wait(mgr, now, 500.0)
            self.assertEqual(unit.sent, [], end)
            printer.set(idle="Idle")
            with self.assertLogs(level=logging.INFO):
                tick(mgr, now, 1.0)
            self.assertEqual(unit.sent, [STANDBY], end)
            self.assertRests(mgr)

    def test_refresh_every_ten_minutes_while_printing_or_paused(self):
        mgr, unit, printer, now = self.manager(
            following=True, idle="Printing", print_state="printing")
        tick(mgr, now)
        tick(mgr, now, REFRESH - 1.0)
        self.assertEqual(unit.sent, [])
        tick(mgr, now, 2.0)
        self.assertEqual(unit.sent, [FORWARD])
        printer.set(idle="Ready", print_state="paused")
        tick(mgr, now, REFRESH)
        self.assertEqual(unit.sent, [FORWARD] * 2)

    def test_the_update_hold_wins_over_the_refresh(self):
        mgr, unit, _, now = self.manager(following=True, idle="Ready")
        tick(mgr, now)
        mgr._update_hold_until = now[0] + 10 * REFRESH
        tick(mgr, now, REFRESH + 1.0)
        self.assertEqual(unit.sent, [])

    def test_never_while_not_idle_or_paused(self):
        for idle, print_state in (("Printing", "printing"),
                                  ("Printing", "standby"),
                                  ("Ready", "standby"),
                                  ("Ready", "paused"),
                                  ("Idle", "paused"),
                                  ("Idle", "printing")):
            mgr, unit, _, now = self.manager(following=True, idle=idle,
                                             print_state=print_state)
            mgr._queue_standby(["fps1"])
            wait(mgr, now, 3600.0)
            self.assertNotIn(STANDBY, unit.sent, (idle, print_state))

    # -------------------------------------------------------------- flows

    def test_a_flow_while_idle_ends_in_standby(self):
        mgr, unit, _, now = self.resting()
        tick(mgr, now)
        # A load ran without moving the toolhead (a new op generation) and
        # left the follower armed; the printer is still Idle.
        mgr.runtime._sys = S.SystemState(lanes={"fps1": S.replace(
            lane_of(mgr), following=True, standby=False,
            op_gen=lane_of(mgr).op_gen + 1)})
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [STANDBY])
        self.assertRests(mgr)

    def test_a_flow_that_moved_the_toolhead_keeps_it_until_idle(self):
        mgr, unit, printer, now = self.resting()
        printer.set(idle="Printing")              # the load's macro runs
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        mgr.runtime._sys = S.SystemState(lanes={"fps1": S.replace(
            lane_of(mgr), op_gen=lane_of(mgr).op_gen + 1)})
        printer.set(idle="Ready")
        wait(mgr, now, 500.0)
        self.assertEqual(unit.sent, [FORWARD])
        printer.set(idle="Idle")
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [FORWARD, STANDBY])

    def test_a_console_follower_while_idle_is_left_alone(self):
        mgr, unit, _, now = self.resting()
        tick(mgr, now)
        mgr.runtime.dispatch(S.Follow("fps1", 1, S.FOLLOWER_FORWARD))
        wait(mgr, now, 3600.0)
        self.assertEqual(unit.sent, [FORWARD])

    # -------------------------------------- a unit back, the update hold

    def test_a_unit_back_while_idle_rests(self):
        mgr, unit, _, now = self.resting()
        tick(mgr, now)
        mgr._rearm_followers_of_unit(1)
        self.assertEqual(mgr._follower_rearm, {})
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [STANDBY])
        self.assertRests(mgr)

    def test_a_unit_back_while_not_idle_is_armed(self):
        # Ready: settled, armed at once; Printing without a print (a manual
        # extrusion): armed while the G-code runs, as a print's arming is.
        for idle in ("Ready", "Printing"):
            mgr, unit, _, now = self.manager(following=True, idle=idle)
            tick(mgr, now)
            mgr._rearm_followers_of_unit(1)
            with self.assertLogs(level=logging.INFO):
                tick(mgr, now, 1.0)
            self.assertEqual(unit.sent, [FORWARD], idle)

    def test_the_update_hold_release_rests_while_idle(self):
        mgr, unit, _, now = self.manager(following=False)
        tick(mgr, now)
        mgr._update_hold_until = now[0] + 600.0
        mgr._queue_standby(["fps1"])
        wait(mgr, now, 300.0)
        self.assertEqual(unit.sent, [])           # held: nothing at all
        with self.assertLogs(level=logging.INFO):
            mgr._release_update_hold("released")
        self.assertEqual(mgr._follower_rearm, {})
        with self.assertLogs(level=logging.INFO):
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [STANDBY])

    def test_the_update_hold_release_arms_while_not_idle(self):
        mgr, unit, _, now = self.manager(following=False, idle="Ready")
        mgr._update_hold_until = now[0] + 600.0
        wait(mgr, now, 300.0)
        self.assertEqual(unit.sent, [])
        with self.assertLogs(level=logging.INFO):
            mgr._release_update_hold("released")
            tick(mgr, now, 1.0)
        self.assertEqual(unit.sent, [FORWARD])
        self.assertArmed(mgr)

    def test_a_refused_standby_stops_retries_and_gives_up(self):
        mgr, unit, _, now = self.manager(following=True)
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
                tick(mgr, now, max(RETRY) + 1.0)
        standby = [c for c in unit.sent if c == STANDBY]
        self.assertEqual(len(standby), len(RETRY) + 1)
        self.assertIn((0, S.FOLLOWER_REVERSE), unit.sent)
        lane = lane_of(mgr)
        self.assertIs(lane.following, False)      # stopped, known
        self.assertFalse(lane.standby)
        self.assertTrue(mgr._motion_settled("fps1", lane))
        self.assertTrue(any("stopped instead" in m for m in logs.output))


class OptInTests(unittest.TestCase):
    """Standby is off unless `follower_standby: True`, and then used only on
    a unit with the reworked standby (Cortex Bridge firmware 43)."""

    def run_day(self, mgr, printer, now):
        """A start while Idle, a manual session, a print, then Idle."""
        mgr._queue_standby(["fps1"])
        tick(mgr, now)
        wait(mgr, now, 3600.0)
        printer.set(idle="Printing")
        mgr._handle_idle_timeout_printing(now[0])
        mgr.reactor.run()
        tick(mgr, now, 1.0)
        printer.set(print_state="printing")
        wait(mgr, now, 2 * REFRESH)
        printer.set(idle="Ready", print_state="complete")
        wait(mgr, now, 600.0)
        printer.set(idle="Idle")
        wait(mgr, now, 3600.0)

    def assertNeverRests(self, **kw):
        mgr, unit, printer, now = standby_manager(following=None, **kw)
        self.run_day(mgr, printer, now)
        self.assertEqual(unit.sent, [FORWARD], kw)    # re-armed as before
        self.assertIs(lane_of(mgr).following, True)
        return mgr

    def test_off_by_default_even_on_a_bridge_43_unit(self):
        self.assertNeverRests(enabled=False,
                              level=S.FOLLOWER_STANDBY_FIXED)

    def test_a_bridge_41_or_42_unit_is_never_sent_standby(self):
        self.assertNeverRests(enabled=True, level=1)

    def test_a_unit_without_standby_keeps_todays_behaviour(self):
        self.assertNeverRests(enabled=True, level=0)

    def test_opted_in_a_bridge_43_unit_rests_and_arms(self):
        mgr, unit, printer, now = standby_manager(following=None)
        with self.assertLogs(level=logging.INFO):
            self.run_day(mgr, printer, now)
        self.assertEqual(unit.sent[0], STANDBY)
        self.assertEqual(unit.sent[1], FORWARD)
        self.assertEqual(unit.sent[-1], STANDBY)
        self.assertTrue(lane_of(mgr).standby)

    def warnings(self, enabled, level):
        mgr, unit, _, _ = standby_manager(enabled=enabled, level=level)
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.debug("start")
            mgr._warn_first_follower_standby()
            mgr._warn_first_follower_standby()   # once per Klipper start
        return [m for m in logs.output if "follower standby" in m]

    def test_one_line_for_a_bridge_41_or_42_unit_when_opted_in(self):
        lines = self.warnings(True, 1)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("WARNING", lines[0])
        self.assertIn("oams1: follower standby needs Cortex Bridge"
                      " firmware 43; the follower stays armed", lines[0])

    def test_no_line_otherwise(self):
        for enabled, level in ((False, 1), (True, 0),
                               (True, S.FOLLOWER_STANDBY_FIXED)):
            self.assertEqual(self.warnings(enabled, level), [],
                             (enabled, level))


if __name__ == "__main__":
    unittest.main()
