#!/usr/bin/env python3
"""The Spoolman component and tags other than Bambu Lab's (C2 §4.6's
``decoded``, C4 §4): created, matched and suggested by the same rules as a
Bambu tag; never from a tag whose content the host does not have."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "moonraker"))
sys.path.insert(0, HERE)

from openams_spoolman import ops  # noqa: E402
from test_spoolman_linker import (  # noqa: E402
    Harness, bambu_tag, bay, run)

DECODED = {
    "manufacturer": "eSUN", "material": "PLA", "name": "PLA Plus",
    "color_name": "Rainbow", "color_argb": 0xFFB87333,
    "colors_argb": [0xFFB87333, 0xFF50C878], "nozzle_temp_c": None,
    "nozzle_min_c": 190, "nozzle_max_c": 240, "bed_temp_c": None,
    "bed_min_c": 55, "bed_max_c": 65, "weight_g": 750, "diameter_mm": 1.75,
    "drying_temp_c": None, "drying_time_h": None, "length_m": None,
    "sku": None, "serial": None, "production": "2026-04-03",
    "signature": None}


def tag(fmt="spoolease", uid="047b1f31c92a81", read_at=1.0, **decoded):
    return {"uid": uid, "format": fmt, "read_at": read_at,
            "spoolman_id": None, "bambu": None,
            "decoded": dict(DECODED, **decoded)}


def bare(uid="047b1f31c92a81", read_at=1.0):
    return {"uid": uid, "format": "unknown", "read_at": read_at,
            "spoolman_id": None, "bambu": None}


class DecodedTagTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness().start()

    def test_a_spool_is_created_from_what_the_tag_says(self):
        self.h.send([bay(tag=tag())])
        self.assertEqual(self.h.bay()["state"], "pending_confirmation")
        spool = self.h.spools()[0]
        filament = spool["filament"]
        self.assertEqual(filament["vendor"]["name"], "eSUN")
        self.assertEqual((filament["material"], filament["name"]),
                         ("PLA", "PLA Plus"))
        self.assertEqual(filament["color_hex"], "B87333")
        self.assertEqual(filament["settings_extruder_temp"], 215)
        self.assertEqual(filament["settings_bed_temp"], 60)
        self.assertEqual(spool["initial_weight"], 750)
        self.assertEqual(spool["lot_nr"], "2026-04-03")
        self.assertEqual(ops.spool_uids(spool), ["047B1F31C92A81"])
        self.assertIsNone(ops.spool_tray(spool))
        self.assertEqual(self.h.sets(), [
            "OAMSM_SET_BAY_SPOOL OAMS=oams1 BAY=0 SPOOL=%d SOURCE=tag"
            % spool["id"]])

    def test_what_the_tag_does_not_say(self):
        nothing = dict.fromkeys(DECODED)
        self.h.send([bay(tag=tag("qidi", **dict(
            nothing, material="PETG", colors_argb=[])))])
        spool = self.h.spools()[0]
        filament = spool["filament"]
        self.assertEqual(filament["vendor"]["name"], "Generic")
        self.assertEqual(filament["name"], "PETG")
        self.assertIsNone(filament.get("color_hex"))
        self.assertIsNone(filament.get("settings_extruder_temp"))
        self.assertEqual(filament["diameter"], 1.75)
        self.assertEqual(spool["initial_weight"], 1000)
        self.assertEqual(self.h.bay()["state"], "pending_confirmation")

    def test_the_recommended_temperature_wins_over_the_range(self):
        filament = ops.tag_filament(tag(nozzle_temp_c=205, bed_temp_c=50))
        self.assertEqual((filament["hotend_min_c"], filament["hotend_max_c"],
                          filament["bed_temp_c"]), (205, 205, 50))

    def test_a_tag_that_names_no_material_creates_nothing(self):
        self.h.send([bay(tag=tag(material=None))])
        self.assertEqual(self.h.spools(), [])
        self.assertEqual(self.h.bay()["state"], "unlinked")

    def test_a_vendor_in_another_spelling_is_the_same_vendor(self):
        run(self.h.api.request("POST", "/v1/vendor", body={"name": "eSun"}))
        self.h.send([bay(tag=tag())])
        self.assertEqual(self.h.spools()[0]["filament"]["vendor"]["name"],
                         "eSun")
        self.assertEqual(
            len(run(self.h.api.request("GET", "/v1/vendor"))), 1)

    def test_the_tag_vendor_option_is_for_bambu_tags(self):
        self.assertEqual(ops.tag_vendor_name(bambu_tag(), "My brand"),
                         "My brand")
        self.assertEqual(ops.tag_vendor_name(tag(), "My brand"), "eSUN")

    def test_a_uid_in_spoolman_is_enough(self):
        spool = self.h.make_spool(
            extra={"card_uids": ops.encode_extra("047B1F31C92A81")})
        self.h.send([bay(tag=tag())])
        self.assertEqual(self.h.linker.bay_summary("oams1-0")["spool_id"], spool["id"])
        self.assertEqual(self.h.bay()["state"], "linked")
        self.assertEqual(len(self.h.spools()), 1)

    def test_the_other_tag_of_the_spool_is_offered_not_created(self):
        # Two tags of one spool have two spool keys: nothing on them says
        # for certain that they belong together.
        self.h.send([bay(tag=tag())])
        first = self.h.spools()[0]["id"]
        self.h.send([bay(ready=False)])
        self.h.send([bay(tag=tag(uid="047b1f31c92a99", read_at=2.0))])
        self.assertEqual(len(self.h.spools()), 1)
        self.assertEqual(self.h.bay()["state"], "unlinked")
        self.assertEqual([s["spool_id"] for s in self.h.bay()["suggestions"]],
                         [first])

    def test_the_content_arriving_later_creates_the_spool(self):
        self.h.send([bay(tag=bare())])
        self.assertEqual(self.h.spools(), [])
        self.h.send([bay(tag=tag(read_at=2.0))])
        self.assertEqual(len(self.h.spools()), 1)

    def test_the_content_arriving_later_leaves_a_manual_link(self):
        # A host that learns a tag's format in an update must not replace
        # the spool the user assigned to that bay.
        spool = self.h.make_spool()
        manual = dict(spool_id=spool["id"], link_source="manual")
        self.h.send([bay(tag=bare(), **manual)])
        self.h.send([bay(tag=tag(read_at=2.0), **manual)])
        self.assertEqual(self.h.sets(), [])
        self.assertEqual(len(self.h.spools()), 1)
        # An explicit read of the known content applies the tag, as always.
        self.h.send([bay(tag=tag(read_at=3.0), **manual)])
        self.assertEqual(len(self.h.sets()), 1)

    def test_a_host_that_only_names_a_new_format_creates_nothing(self):
        # What a component without this release sees in every new format.
        plain = tag()
        del plain["decoded"]
        self.h.send([bay(tag=plain)])
        self.assertEqual(self.h.spools(), [])
        self.assertEqual(self.h.bay()["state"], "unlinked")

    def test_creation_off(self):
        self.h.send([bay(tag=tag())], auto_create=False)
        self.assertEqual(self.h.spools(), [])
        self.assertEqual(self.h.bay()["state"], "unlinked")

    def test_offline_the_creation_waits(self):
        self.h.api.online = False
        self.h.send([bay(tag=tag())])
        self.assertEqual(self.h.bay()["state"], "resolving")
        self.h.api.online = True
        self.h.send([bay(tag=tag())])
        self.assertEqual(self.h.spools()[0]["filament"]["vendor"]["name"],
                         "eSUN")


if __name__ == "__main__":
    unittest.main()
