#!/usr/bin/env python3
"""Unit tests for the openams_spoolman active spool and PA (C4 §7.2).

Everything runs against the in-memory ``FakeSpoolman`` and recording
``run_gcode`` / ``set_active_spool`` callables; the end-to-end gate is
the S2c1 gate.
"""

import asyncio
import os
import sys
import logging
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "moonraker"))

from openams_spoolman import api as A  # noqa: E402
from openams_spoolman import ops  # noqa: E402
from openams_spoolman.active import ActiveSpool  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def lane(op="UNLOADED", unit=None, extruder="extruder"):
    return {"op": op, "unit": unit, "runout": "idle", "extruder": extruder}


def bay(index, spool_id=None):
    return {"index": index, "ready": True, "spool_id": spool_id,
            "link_source": "tag" if spool_id is not None else "none"}


def status(lanes, bays=None, pa=True, ready=True):
    return {"ready": ready,
            "settings": {"apply_pa_on_load": pa, "auto_create_spoolman_spools": True},
            "topology": {"oams": {"oams1": {"idx": 3, "lane": "fps1"},
                                  "oams2": {"idx": 4, "lane": "fps2"}}},
            "lanes_by_fps": lanes,
            "devices": bays or {"oams1": {"bays": [bay(i) for i in range(4)]}}}


NO_PA = {"ADVANCE": 0.0, "OFFSET": 0.0, "VELOCITY": 0.0}
CONFIG_PA = {"ADVANCE": 0.01, "OFFSET": 0.05, "VELOCITY": 2.0}


class Recorder(object):
    def __init__(self):
        self.active = []
        self.gcode = []

    async def set_active(self, spool_id):
        self.active.append(spool_id)

    async def run_gcode(self, gcode):
        self.gcode.append(gcode)


class TestActiveSpool(unittest.TestCase):
    def setUp(self):
        self.api = A.FakeSpoolman()

    def spools(self, *flows):
        """Create one spool per flow value (``None`` leaves ``flow_k`` unset)."""
        async def make():
            created = []
            for flow in flows:
                vendor = await self.api.request("POST", "/v1/vendor",
                                                body={"name": "V"})
                filament = await self.api.request(
                    "POST", "/v1/filament",
                    body={"name": "F", "vendor_id": vendor["id"],
                          "material": "PLA"})
                spool = await self.api.request(
                    "POST", "/v1/spool", body={"filament_id": filament["id"]})
                if flow is not None:
                    await self.api.request(
                        "PATCH", "/v1/spool/%d" % spool["id"],
                        body={"extra": {"flow_k": ops.encode_extra(float(flow))}})
                created.append(spool["id"])
            return created
        return run(make())

    def test_load_sets_active_and_applies_pa(self):
        ids = self.spools(0.021, None)
        bays = {"oams1": {"bays": [bay(0, ids[0]), bay(1, ids[1]), bay(2)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        run(active.on_status(status({"fps1": lane()}, bays=bays)))
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])}, bays=bays)))
        self.assertEqual(rec.active, [None, ids[0]])
        self.assertEqual(active.active, ids[0])
        self.assertEqual(
            rec.gcode,
            ["SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0.0210"])

    def pa_spool(self, **extras):
        """One spool carrying the PA ``extras`` (flow_k, pa_offset, ...)."""
        async def make():
            vendor = await self.api.request("POST", "/v1/vendor",
                                            body={"name": "V"})
            filament = await self.api.request(
                "POST", "/v1/filament",
                body={"name": "F", "vendor_id": vendor["id"],
                      "material": "PET"})
            spool = await self.api.request(
                "POST", "/v1/spool",
                body={"filament_id": filament["id"],
                      "extra": dict((key, ops.encode_extra(value))
                                    for key, value in extras.items())})
            return spool["id"]
        return run(make())

    def test_load_applies_the_spool_nonlinear_pa(self):
        sid = self.pa_spool(flow_k=0.0055, pa_offset=0.081, pa_velocity=1.0)
        bays = {"oams1": {"bays": [bay(0, sid)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        active.set_nonlinear_extruders({"extruder": NO_PA})
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])}, bays=bays)))
        self.assertEqual(
            rec.gcode,
            ["SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0.0055 "
             "OFFSET=0.0810 VELOCITY=1.0000"])

    def nonlinear_loads(self, config, *spools):
        """The G-code of loading ``spools`` (extras) one after the other."""
        ids = [self.pa_spool(**extras) for extras in spools]
        bays = {"oams1": {"bays": [bay(i, sid) for i, sid in enumerate(ids)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        active.set_nonlinear_extruders({"extruder": config})
        for i in range(len(ids)):
            run(active.on_status(status({"fps1": lane("LOADED", [3, i])},
                                        bays=bays)))
        return [line.replace("SET_PRESSURE_ADVANCE EXTRUDER=extruder ", "")
                for line in rec.gcode]

    def test_a_spool_never_keeps_the_previous_spools_offset(self):
        full = dict(flow_k=0.0055, pa_offset=0.081, pa_velocity=1.0)
        for config, second in (
                (NO_PA, "ADVANCE=0.0300 OFFSET=0.0000 VELOCITY=0.0000"),
                (CONFIG_PA, "ADVANCE=0.0300 OFFSET=0.0500 VELOCITY=2.0000")):
            self.assertEqual(
                self.nonlinear_loads(config, full, dict(flow_k=0.03)),
                ["ADVANCE=0.0055 OFFSET=0.0810 VELOCITY=1.0000", second])

    def test_an_offset_without_a_velocity_takes_the_configs(self):
        self.assertEqual(
            self.nonlinear_loads(CONFIG_PA, dict(pa_offset=0.081)),
            ["ADVANCE=0.0100 OFFSET=0.0810 VELOCITY=2.0000"])
        with self.assertLogs("openams_spoolman.active", "WARNING") as logs:
            self.assertEqual(
                self.nonlinear_loads(
                    CONFIG_PA, dict(pa_offset=0.081, pa_velocity=0)),
                ["ADVANCE=0.0100 OFFSET=0.0810 VELOCITY=2.0000"])
        self.assertIn("VELOCITY=2.0000", logs.output[0])

    def test_an_offset_with_no_velocity_anywhere_still_applies_advance(self):
        for extras in (dict(), dict(pa_velocity=0)):
            with self.assertLogs("openams_spoolman.active", "WARNING") as logs:
                self.assertEqual(
                    self.nonlinear_loads(
                        NO_PA, dict(flow_k=0.0055, pa_offset=0.081, **extras)),
                    ["ADVANCE=0.0055 OFFSET=0.0000 VELOCITY=0.0000"])
            self.assertIn("OFFSET=0.0000", logs.output[0])

    def test_a_spool_without_pa_sends_nothing(self):
        self.assertEqual(self.nonlinear_loads(CONFIG_PA, dict()), [])

    def test_a_zero_velocity_without_an_offset_is_sent(self):
        sid = self.pa_spool(flow_k=0.0055, pa_offset=0, pa_velocity=0)
        bays = {"oams1": {"bays": [bay(0, sid)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        active.set_nonlinear_extruders({"extruder": NO_PA})
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])},
                                    bays=bays)))
        self.assertEqual(
            rec.gcode,
            ["SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0.0055 "
             "OFFSET=0.0000 VELOCITY=0.0000"])

    def test_a_linear_extruder_gets_advance_alone_and_a_warning(self):
        sid = self.pa_spool(flow_k=0.0055, pa_offset=0.081, pa_velocity=1.0)
        bays = {"oams1": {"bays": [bay(0, sid)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        with self.assertLogs("openams_spoolman.active", "WARNING") as logs:
            run(active.on_status(status({"fps1": lane("LOADED", [3, 0])},
                                        bays=bays)))
        self.assertEqual(
            rec.gcode, ["SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0.0055"])
        self.assertIn("OFFSET=0.0810 VELOCITY=1.0000", logs.output[0])
        self.assertIn("extruder", logs.output[0])

    def test_zero_offset_and_velocity_on_a_linear_extruder_do_not_warn(self):
        sid = self.pa_spool(flow_k=0.011, pa_offset=0, pa_velocity=0)
        bays = {"oams1": {"bays": [bay(0, sid)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        with self.assertLogs("openams_spoolman.active", "DEBUG") as logs:
            logging.getLogger("openams_spoolman.active").debug("marker")
            run(active.on_status(status({"fps1": lane("LOADED", [3, 0])},
                                        bays=bays)))
        self.assertEqual([line for line in logs.output
                          if line.startswith("WARNING")], [])
        self.assertEqual(
            rec.gcode, ["SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0.0110"])

    def test_nonlinear_on_another_extruder_does_not_count(self):
        sid = self.pa_spool(flow_k=0.0055, pa_offset=0.081, pa_velocity=1.0)
        bays = {"oams1": {"bays": [bay(0, sid)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        active.set_nonlinear_extruders({"extruder1": NO_PA})
        with self.assertLogs("openams_spoolman.active", "WARNING"):
            run(active.on_status(status({"fps1": lane("LOADED", [3, 0])},
                                        bays=bays)))
        self.assertEqual(
            rec.gcode, ["SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0.0055"])

    def test_a_klipper_restart_applies_pa_again(self):
        sid = self.pa_spool(flow_k=0.0055, pa_offset=0.081, pa_velocity=1.0)
        bays = {"oams1": {"bays": [bay(0, sid)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        active.set_nonlinear_extruders({"extruder": NO_PA})
        loaded = status({"fps1": lane("LOADED", [3, 0])}, bays=bays)
        run(active.on_status(loaded))
        run(active.on_status(loaded))
        self.assertEqual(len(rec.gcode), 1)
        active.host_restarted()
        run(active.on_status(loaded))
        self.assertEqual(len(rec.gcode), 2)
        self.assertEqual(rec.gcode[0], rec.gcode[1])
        self.assertEqual(rec.active, [sid])

    def test_a_failed_set_is_retried_on_the_next_status(self):
        ids = self.spools(None)
        bays = {"oams1": {"bays": [bay(0, ids[0])]}}
        calls = []

        async def flaky(spool_id):
            calls.append(spool_id)
            if len(calls) == 1:
                raise RuntimeError("moonraker busy")

        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, flaky)
        loaded = status({"fps1": lane("LOADED", [3, 0])}, bays=bays)
        run(active.on_status(loaded))
        self.assertIsNone(active.active)
        run(active.on_status(loaded))
        self.assertEqual(calls, [ids[0], ids[0]])
        self.assertEqual(active.active, ids[0])

    def test_seeded_then_an_unlinked_loaded_bay_clears_it(self):
        bays = {"oams1": {"bays": [bay(0), bay(1)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active, seed=42)
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])}, bays=bays)))
        self.assertEqual(rec.active, [None])

    def test_unload_clears_active(self):
        ids = self.spools(0.021, None)
        bays = {"oams1": {"bays": [bay(0, ids[0]), bay(1, ids[1]), bay(2)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])}, bays=bays)))
        run(active.on_status(status({"fps1": lane("UNLOADED", None)}, bays=bays)))
        self.assertIsNone(active.active)
        self.assertEqual(rec.active, [ids[0], None])

    def test_runout_reload_applies_pa_from_new_bay(self):
        ids = self.spools(0.021, 0.030)
        bays = {"oams1": {"bays": [bay(0, ids[0]), bay(1, ids[1])]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])}, bays=bays)))
        # The same lane reloads onto bay 1 while still LOADED: a runout reload.
        run(active.on_status(status({"fps1": lane("LOADED", [3, 1])}, bays=bays)))
        self.assertEqual(active.active, ids[1])
        self.assertEqual(rec.active, [ids[0], ids[1]])
        self.assertEqual(rec.gcode, [
            "SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0.0210",
            "SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0.0300"])

    def test_unlinked_loaded_bay_clears_active(self):
        ids = self.spools(0.021)
        bays = {"oams1": {"bays": [bay(0, ids[0]), bay(2, None)]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])}, bays=bays)))
        run(active.on_status(status({"fps1": lane("LOADED", [3, 2])}, bays=bays)))
        self.assertIsNone(active.active)
        self.assertEqual(rec.active, [ids[0], None])

    def test_two_loaded_lanes_follow_extruder(self):
        first, second = self.spools(None, None)
        bays = {"oams1": {"bays": [bay(0, first)]},
                "oams2": {"bays": [bay(0, second)]}}
        lanes = {"fps1": lane("LOADED", [3, 0], extruder="extruder"),
                 "fps2": lane("LOADED", [4, 0], extruder="extruder1")}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        run(active.on_status(status(lanes, bays=bays), extruder="extruder1"))
        self.assertEqual(active.active, second)
        run(active.on_status(status(lanes, bays=bays), extruder="extruder"))
        self.assertEqual(active.active, first)
        # No PA: neither spool carries flow_k.
        self.assertEqual(rec.gcode, [])

    def test_pa_off_applies_nothing(self):
        ids = self.spools(0.021)
        bays = {"oams1": {"bays": [bay(0, ids[0])]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        run(active.on_status(status({"fps1": lane()}, bays=bays, pa=False)))
        run(active.on_status(
            status({"fps1": lane("LOADED", [3, 0])}, bays=bays, pa=False)))
        self.assertEqual(active.active, ids[0])
        self.assertEqual(rec.gcode, [])

    def test_no_flow_k_applies_no_pa(self):
        ids = self.spools(None)
        bays = {"oams1": {"bays": [bay(0, ids[0])]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])}, bays=bays)))
        self.assertEqual(active.active, ids[0])
        self.assertEqual(rec.gcode, [])

    def test_spoolman_down_still_sets_active(self):
        ids = self.spools(0.021)
        self.api.online = False
        bays = {"oams1": {"bays": [bay(0, ids[0])]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        run(active.on_status(status({"fps1": lane()}, bays=bays)))
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])}, bays=bays)))
        self.assertEqual(active.active, ids[0])
        self.assertEqual(rec.active, [None, ids[0]])
        self.assertEqual(rec.gcode, [])

    def test_seeded_first_status_sends_nothing(self):
        # Finding F-4 #6: seeded with 42 (Moonraker already has spool 42 active)
        # and no OAMS lane loaded, the first status must not clear it.
        # A load then switches to the bay's spool.
        ids = self.spools(None)
        bays = {"oams1": {"bays": [bay(0, ids[0])]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active, seed=42)
        # No lane loaded: must not call set_active_spool (would clear spool 42).
        run(active.on_status(status({"fps1": lane()}, bays=bays)))
        self.assertEqual(rec.active, [])
        # A lane loads: switch to the bay's spool.
        run(active.on_status(status({"fps1": lane("LOADED", [3, 0])}, bays=bays)))
        self.assertEqual(rec.active, [ids[0]])
        self.assertEqual(active.active, ids[0])

    def test_repeated_status_sets_active_once(self):
        ids = self.spools(0.021)
        bays = {"oams1": {"bays": [bay(0, ids[0])]}}
        rec = Recorder()
        active = ActiveSpool(self.api, rec.run_gcode, rec.set_active)
        loaded = status({"fps1": lane("LOADED", [3, 0])}, bays=bays)
        run(active.on_status(loaded))
        run(active.on_status(loaded))
        run(active.on_status(loaded))
        self.assertEqual(rec.active, [ids[0]])
        self.assertEqual(len(rec.gcode), 1)


if __name__ == "__main__":
    unittest.main()
