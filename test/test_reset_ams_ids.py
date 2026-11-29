"""OAMSM_RESET_AMS_IDS: reset the AMS numbering through the Cortex Bridge
relay. Without CONFIRM=1 it only says what happens; it is refused during a
print, with filament on a lane, during the update hold and while a dryer
runs; the relay's answers come back through RESPOND."""

import json
import os
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from test_follower_after_restart import restarted_manager
from test_oams_manager import FakeError, FakeGcmd, S, manager_mod

ams_reset = manager_mod.ams_reset_protocol


class Gcmd(FakeGcmd):
    def get_int(self, key, default=None, minval=None, maxval=None):
        return int(self._p.get(key, default))


class Gcode(object):
    def __init__(self):
        self.info, self.raw = [], []

    def respond_info(self, message):
        self.info.append(message)

    def respond_raw(self, message):
        self.raw.append(message)


_RUN_DIRS = []


def tearDownModule():
    while _RUN_DIRS:
        _RUN_DIRS.pop().cleanup()


def reset_manager(print_state="standby", loaded=False):
    mgr, unit = restarted_manager(following=False)
    if not loaded:
        mgr.runtime._sys = S.SystemState(lanes={"fps1": S.LaneState()})
    now = [100.0]
    mgr.reactor = types.SimpleNamespace(
        monotonic=lambda: now[0],
        pause=lambda waketime: now.__setitem__(0, waketime))
    state = [print_state]
    stats = types.SimpleNamespace(
        get_status=lambda eventtime: {"state": state[0]})
    gcode = Gcode()
    lookup = mgr.printer.lookup_object

    def lookup_object(name, *default):
        if name == "print_stats":
            return stats
        if name == "gcode":
            return gcode
        return lookup(name)
    mgr.printer.lookup_object = lookup_object
    mgr.started = 0
    mgr.relay_lines = [{"status": "started", "ok": True}]
    mgr.relay_end = True
    # The relay's run directory: no status file unless a test writes one.
    run_dir = tempfile.TemporaryDirectory()
    _RUN_DIRS.append(run_dir)
    mgr.ams_reset_run_dir = run_dir.name

    def start_worker():
        # The relay's lines, delivered on the reactor as the thread would.
        mgr.started += 1
        lines = list(mgr.relay_lines)
        if mgr.relay_end:
            lines.append({"status": "end", "ok": True})
        for line in lines:
            mgr._ams_reset_deliver(line)
    mgr._start_ams_reset_worker = start_worker
    # The new numbers once every AMS is back: what the relay answers, here.
    mgr.numbers_after = {}
    mgr._start_ams_reset_numbers = lambda: mgr._ams_reset_numbers(
        "after", mgr.numbers_after)
    return mgr, unit, state, gcode


def relay_status(mgr, online=(), offline=(), version=42):
    """The relay's status file: a production bridge on `version` with
    these AMS online and offline."""
    units = [{"uid": uid, "online": True} for uid in online] + \
        [{"uid": uid, "online": False} for uid in offline]
    with open(os.path.join(mgr.ams_reset_run_dir, "status.json"), "w") as f:
        json.dump({"state": "running", "bridge": {"image": "production"},
                   "firmware": {"state": "known", "version": version},
                   "units": units}, f)


A, B = "aaaaaaaaaaaa", "bbbbbbbbbbbb"


def run(mgr, **params):
    gcmd = Gcmd({key: str(value) for key, value in params.items()})
    mgr.cmd_RESET_AMS_IDS(gcmd)
    return gcmd.responses


class ResetAmsIdsTests(unittest.TestCase):
    def test_without_confirm_it_only_says_what_happens(self):
        mgr, _, _, _ = reset_manager()
        responses = run(mgr)
        self.assertEqual(mgr.started, 0)
        self.assertIn(ams_reset.USER_TEXT, responses[0])
        self.assertIn("CONFIRM=1", responses[0])

    def test_it_starts_and_reports_the_power_cycle_later(self):
        mgr, _, _, gcode = reset_manager()
        mgr.relay_end = False
        responses = run(mgr, CONFIRM=1)
        self.assertEqual(mgr.started, 1)
        self.assertEqual(responses, ["OpenAMS: %s" % ams_reset.USER_TEXT])
        self.assertTrue(mgr._ams_reset_running)
        # The bridge's end comes later, after the command returned.
        mgr._ams_reset_deliver({"status": "power-cycle", "ok": True,
                                "message": ams_reset.POWER_CYCLE_TEXT})
        mgr._ams_reset_deliver({"status": "end", "ok": True})
        self.assertFalse(mgr._ams_reset_running)
        self.assertEqual(gcode.info,
                         ["OpenAMS: %s" % ams_reset.POWER_CYCLE_TEXT])
        self.assertEqual(mgr._ams_reset_status()["state"], "power_cycle")

    def test_a_relay_refusal_is_a_command_error(self):
        mgr, _, _, _ = reset_manager()
        mgr.relay_lines = [{"status": "refused", "ok": False,
                            "error": "unsupported-firmware",
                            "message": "bridge firmware 41 cannot reset "
                            "the AMS numbering"}]
        with self.assertRaises(FakeError) as caught:
            run(mgr, CONFIRM=1)
        self.assertIn("firmware 41", str(caught.exception))
        self.assertIn("not reset", str(caught.exception))

    def test_no_relay_answer(self):
        mgr, _, _, _ = reset_manager()
        mgr.relay_lines = []
        mgr._start_ams_reset_worker = lambda: setattr(mgr, "started", 1)
        with self.assertRaises(FakeError) as caught:
            run(mgr, CONFIRM=1)
        self.assertIn("did not answer", str(caught.exception))
        # The thread still runs: a second reset waits for it to end.
        with self.assertRaises(FakeError) as caught:
            run(mgr, CONFIRM=1)
        self.assertIn("already running", str(caught.exception))

    def test_a_late_failure_is_reported_as_an_error(self):
        mgr, _, _, gcode = reset_manager()
        mgr.relay_end = False
        run(mgr, CONFIRM=1)
        with self.assertLogs(level="WARNING"):
            mgr._ams_reset_deliver({"status": "no-confirmation",
                                    "ok": False,
                                    "message": "the bridge did not say"})
        self.assertEqual(gcode.raw,
                         ["!! OpenAMS: AMS numbering reset: the bridge did "
                          "not say"])

    def threaded_manager(self, ask_relay):
        """The real worker thread; the reactor runs the callbacks it hands
        over while the command waits, as Klipper's does."""
        mgr, _, _, gcode = reset_manager()
        del mgr._start_ams_reset_worker
        queue = []
        lock = threading.Lock()

        def register_async_callback(callback):
            with lock:
                queue.append(callback)

        def pause(waketime):
            time.sleep(0.01)
            with lock:
                pending, queue[:] = list(queue), []
            for callback in pending:
                callback(waketime)
            now[0] = waketime
        now = [100.0]
        mgr.reactor = types.SimpleNamespace(
            monotonic=lambda: now[0], pause=pause,
            register_async_callback=register_async_callback)
        mgr.ams_reset_run_dir = "/nonexistent"
        patcher = mock.patch.object(ams_reset, "ask_relay", ask_relay)
        patcher.start()
        self.addCleanup(patcher.stop)
        return mgr, gcode, pause

    def test_the_worker_thread_hands_the_lines_to_the_reactor(self):
        def ask_relay(run_dir, on_line=None, timeout=0):
            on_line({"status": "started", "ok": True})
            on_line({"status": "power-cycle", "ok": True,
                     "message": ams_reset.POWER_CYCLE_TEXT})
            return {}
        mgr, gcode, pause = self.threaded_manager(ask_relay)
        responses = run(mgr, CONFIRM=1)
        self.assertEqual(responses[0], "OpenAMS: %s" % ams_reset.USER_TEXT)
        for _ in range(100):
            if not mgr._ams_reset_running:
                break
            pause(0.0)
        self.assertFalse(mgr._ams_reset_running)
        self.assertIn("OpenAMS: %s" % ams_reset.POWER_CYCLE_TEXT,
                      responses[1:] + gcode.info)

    def test_no_relay_is_a_refusal(self):
        def ask_relay(run_dir, on_line=None, timeout=0):
            raise FileNotFoundError("no control socket")
        mgr, _, _ = self.threaded_manager(ask_relay)
        with self.assertRaises(FakeError) as caught:
            run(mgr, CONFIRM=1)
        self.assertIn("no Cortex Bridge relay answers", str(caught.exception))

    def assertRefused(self, mgr, words):
        with self.assertRaises(FakeError) as caught:
            run(mgr, CONFIRM=1)
        self.assertIn(words, str(caught.exception))
        self.assertEqual(mgr.started, 0)

    def test_refused_during_a_print(self):
        for state in ("printing", "paused"):
            mgr, _, _, _ = reset_manager(print_state=state)
            self.assertRefused(mgr, "a print is %s" % state)

    def test_refused_with_a_lane_loaded_or_busy(self):
        mgr, _, _, _ = reset_manager(loaded=True)
        self.assertRefused(mgr, "lane fps1 is loaded")
        mgr.runtime._sys = S.SystemState(lanes={"fps1": S.LaneState(
            op=S.OP_LOADING, unit=(1, 0), group="T0")})
        self.assertRefused(mgr, "lane fps1 is loading")

    def test_refused_during_the_update_hold(self):
        mgr, _, _, _ = reset_manager()
        mgr._update_hold_until = 1000.0
        self.assertRefused(mgr, "OAMSM_UPDATE_HOLD")

    def test_refused_while_a_dryer_runs(self):
        mgr, unit, _, _ = reset_manager()
        unit._dryer_cycle_running = lambda: True
        self.assertRefused(mgr, "oams1 is drying")

    def test_the_text_says_every_unit_is_reset_together(self):
        self.assertIn(ams_reset.ALL_UNITS_TEXT, ams_reset.USER_TEXT)
        self.assertIn("daisy-chained", ams_reset.ALL_UNITS_TEXT)
        mgr, _, _, _ = reset_manager()
        self.assertIn("every AMS", mgr.cmd_RESET_AMS_IDS_help)
        self.assertIn(ams_reset.ALL_UNITS_TEXT, run(mgr)[0])

    def test_the_command_is_registered(self):
        names = []
        mgr, _, _, _ = reset_manager()
        gcode = types.SimpleNamespace(
            register_command=lambda name, handler, desc=None:
            names.append(name),
            register_mux_command=lambda *a, **k: None)
        mgr.printer.lookup_object = lambda name, *d: gcode
        with mock.patch.object(manager_mod, "report_gcode_errors_once",
                               lambda g: None):
            try:
                mgr.register_commands()
            except Exception:       # a later registration needs more fakes
                pass
        self.assertIn("OAMSM_RESET_AMS_IDS", names)


class ResetStatusTests(unittest.TestCase):
    """printer.oams_manager.ams_reset, for a UI that follows the reset."""

    def status(self, mgr):
        return mgr._ams_reset_status()

    def test_idle_until_asked(self):
        mgr, _, _, _ = reset_manager()
        self.assertEqual(self.status(mgr), {
            "state": "idle", "reason": None, "message": None,
            "units_back": [], "units_missing": [], "units": {},
            "available": False})

    def named(self):
        """A reset of two AMS, one of them oams.cfg's unit oams1 (its MCU
        `ams2` on the bridge port of B), the other not in the config."""
        mgr, unit, _, gcode = reset_manager()
        unit.mcu = types.SimpleNamespace(get_name=lambda: "ams2")
        configfile = types.SimpleNamespace(get_status=lambda eventtime: {
            "settings": {"mcu ams2": {"serial": "/dev/oams/" + B},
                         "mcu": {"serial": "/dev/serial/by-id/usb-x"}}})
        lookup = mgr.printer.lookup_object

        def lookup_object(name, *default):
            if name == "configfile":
                return configfile
            return lookup(name, *default)
        mgr.printer.lookup_object = lookup_object
        relay_status(mgr, online=[A, B])
        mgr.relay_end = False
        return mgr, gcode

    def test_each_unit_is_named_as_oams_cfg_names_it(self):
        mgr, gcode = self.named()
        run(mgr, CONFIRM=1)
        family = manager_mod.ams_family.profile(
            mgr.topo.family_of("oams1"))["display_name"]
        self.assertEqual(self.status(mgr)["units"], {
            A: {"name": None, "family": None, "index_before": None,
                "index_after": None},
            B: {"name": "oams1", "family": family, "index_before": None,
                "index_after": None}})
        # The numbers they had, from the bridge's snapshot, and a family for
        # the AMS oams.cfg does not name.
        mgr._ams_reset_deliver({"status": "numbers", "phase": "before",
                                "units": {A: {"index": 1, "family": "AMS HT"},
                                          B: {"index": 0, "family": "x"},
                                          "cccccccccccc": {"index": 2}}})
        units = self.status(mgr)["units"]
        self.assertEqual((units[A]["index_before"], units[A]["family"]),
                         (1, "AMS HT"))
        self.assertEqual((units[B]["index_before"], units[B]["family"]),
                         (0, family))
        self.assertNotIn("cccccccccccc", units)
        mgr._ams_reset_deliver({"status": "power-cycle", "ok": True,
                                "message": ams_reset.POWER_CYCLE_TEXT})
        relay_status(mgr, offline=[A, B])
        mgr._ams_reset_poll()
        relay_status(mgr, online=[B], offline=[A])
        mgr._ams_reset_poll()
        self.assertIn("OpenAMS: %s (oams1) is back (1 of 2)" % family,
                      gcode.info)
        # Once every AMS is back: the numbers they got.
        mgr.numbers_after = {A: {"index": 0, "family": "AMS HT"},
                             B: {"index": 1, "family": None}}
        relay_status(mgr, online=[A, B])
        mgr._ams_reset_poll()
        self.assertIn("OpenAMS: AMS HT is back (2 of 2)", gcode.info)
        units = self.status(mgr)["units"]
        self.assertEqual(self.status(mgr)["state"], "done")
        self.assertEqual((units[A]["index_before"], units[A]["index_after"]),
                         (1, 0))
        self.assertEqual((units[B]["index_before"], units[B]["index_after"]),
                         (0, 1))

    def test_the_names_stay_while_the_units_are_gone(self):
        mgr, _ = self.named()
        run(mgr, CONFIRM=1)
        before = self.status(mgr)["units"]
        # Klipper loses the AMS: what it knows of them may change, the
        # reset's own record does not.
        mgr.oams = {}
        mgr._ams_reset_deliver({"status": "power-cycle", "ok": True,
                                "message": ams_reset.POWER_CYCLE_TEXT})
        self.assertEqual(self.status(mgr)["units"], before)

    def test_available_follows_the_relays_bridge(self):
        mgr, _, _, _ = reset_manager()
        mgr._ams_reset_poll()
        self.assertFalse(self.status(mgr)["available"])     # no relay
        relay_status(mgr, online=[A], version=41)
        mgr._ams_reset_poll()
        self.assertFalse(self.status(mgr)["available"])
        relay_status(mgr, online=[A], version=42)
        mgr._ams_reset_poll()
        self.assertTrue(self.status(mgr)["available"])

    def test_a_refusal_shows_with_its_reason(self):
        mgr, _, state, _ = reset_manager()
        state[0] = "printing"
        with self.assertRaises(FakeError):
            run(mgr, CONFIRM=1)
        status = self.status(mgr)
        self.assertEqual((status["state"], status["reason"]),
                         ("refused", "a print is printing"))
        state[0] = "standby"
        mgr.relay_lines = [{"status": "busy", "ok": False,
                            "message": "the bridge is busy"}]
        with self.assertRaises(FakeError):
            run(mgr, CONFIRM=1)
        status = self.status(mgr)
        self.assertEqual((status["state"], status["reason"]),
                         ("refused", "the bridge is busy"))

    def test_running_power_cycle_each_unit_back_then_done(self):
        mgr, _, _, gcode = reset_manager()
        relay_status(mgr, online=[A, B])
        mgr.relay_end = False
        run(mgr, CONFIRM=1)
        status = self.status(mgr)
        self.assertEqual((status["state"], status["message"]),
                         ("running", ams_reset.USER_TEXT))
        mgr._ams_reset_deliver({"status": "power-cycle", "ok": True,
                                "message": ams_reset.POWER_CYCLE_TEXT})
        status = self.status(mgr)
        self.assertEqual(status["state"], "power_cycle")
        self.assertEqual(status["message"], ams_reset.POWER_CYCLE_TEXT)
        self.assertEqual((status["units_back"], status["units_missing"]),
                         ([], [A, B]))
        # A status file not yet refreshed still lists both online: neither
        # counts as back before it was seen offline.
        mgr._ams_reset_poll()
        self.assertEqual(self.status(mgr)["units_missing"], [A, B])
        relay_status(mgr, offline=[A, B])
        mgr._ams_reset_poll()
        relay_status(mgr, online=[B], offline=[A])
        mgr._ams_reset_poll()
        status = self.status(mgr)
        self.assertEqual((status["state"], status["units_back"],
                          status["units_missing"]),
                         ("power_cycle", [B], [A]))
        self.assertIn("OpenAMS: %s is back (1 of 2)" % B, gcode.info)
        relay_status(mgr, online=[A, B])
        mgr._ams_reset_poll()
        status = self.status(mgr)
        self.assertEqual((status["state"], status["units_back"],
                          status["units_missing"]), ("done", [A, B], []))
        self.assertIn("FIRMWARE_RESTART", status["message"])
        self.assertIn("OpenAMS: %s is back (2 of 2)" % A, gcode.info)
        self.assertTrue(any("Every AMS is back" in line
                            for line in gcode.info))

    def test_a_started_reset_that_is_not_confirmed_failed(self):
        mgr, _, _, _ = reset_manager()
        mgr.relay_end = False
        run(mgr, CONFIRM=1)
        with self.assertLogs(level="WARNING"):
            mgr._ams_reset_deliver({"status": "no-confirmation",
                                    "ok": False,
                                    "message": "the bridge did not say"})
        status = self.status(mgr)
        self.assertEqual((status["state"], status["reason"]),
                         ("failed", "the bridge did not say"))

    def test_the_relay_closing_after_the_start_failed(self):
        mgr, _, _, _ = reset_manager()
        run(mgr, CONFIRM=1)          # started, then the relay closed
        self.assertEqual(self.status(mgr)["state"], "failed")
        self.assertIn("stopped answering", self.status(mgr)["reason"])

    def test_the_watch_reads_faster_during_a_reset(self):
        mgr, _, _, _ = reset_manager()
        self.assertEqual(mgr._ams_reset_tick(0.0),
                         manager_mod.AMS_RESET_POLL_S)
        mgr._ams_reset_set("power_cycle")
        self.assertEqual(mgr._ams_reset_tick(0.0),
                         manager_mod.AMS_RESET_FAST_POLL_S)

    def test_a_relay_that_stops_before_any_answer_is_a_refusal(self):
        mgr, _, _, _ = reset_manager()
        mgr.relay_lines = []           # the worker ends with nothing said
        with self.assertRaises(FakeError) as caught:
            run(mgr, CONFIRM=1)
        self.assertIn("did not answer", str(caught.exception))
        self.assertEqual(self.status(mgr)["state"], "refused")
        self.assertFalse(mgr._ams_reset_running)


if __name__ == "__main__":
    unittest.main()
