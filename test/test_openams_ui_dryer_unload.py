# SPDX-License-Identifier: MIT
"""A unit that does not dry while filament is loaded (an AMS 2 Pro) says so:
the C2 dryer's ``unload_first`` reaches the UI projection as ``dryer.unload``,
so a UI can tell "unload the filament first" apart from "not supported"."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import openams_ui  # noqa: E402


def device(**dryer):
    base = {"state": "off", "target_c": None, "remaining_s": 0,
            "heater_pct": None, "fan_pct": None, "fault": "none",
            "adapter": True}
    base.update(dryer)
    return {"connected": True, "capabilities": {"dryer": True},
            "dryer": base, "supported_actions": ["dryer_stop"]}


class DryerUnloadFirst(unittest.TestCase):
    def test_a_load_that_blocks_the_dry_is_passed_through(self):
        self.assertIs(openams_ui._dryer(device(unload_first=True))
                      ["unload_first"], True)

    def test_no_block_reads_false(self):
        self.assertIs(openams_ui._dryer(device(unload_first=False))
                      ["unload_first"], False)

    def test_an_older_driver_without_the_key_reads_false(self):
        self.assertIs(openams_ui._dryer(device())["unload_first"], False)

    def test_no_dryer_stays_none(self):
        dev = device()
        dev["capabilities"]["dryer"] = False
        self.assertIsNone(openams_ui._dryer(dev))


if __name__ == "__main__":
    unittest.main()
