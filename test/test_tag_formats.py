#!/usr/bin/env python3
"""src/tag_formats.py: every tag format other than Bambu Lab's.

Vectors, by origin:
  * test/data/tag_formats.json: dumps of real tags from OpenRFID (GPLv3; its
    "source" gives the revision, and says which part of one is generated).
  * "public vector": FIPS-197 (AES-128) and RFC 6979 A.2.5 (ECDSA P-256).
  * "self-made": built here from the format's published layout, because no
    real tag that may be used is available. A test that uses one says so.
"""
import hashlib
import json
import pathlib
import random
import re
import sys
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import tag_formats

VECTORS = json.loads((ROOT / "test/data/tag_formats.json").read_text())
ZEROS = b"\x00" * 16


def real(name):
    return bytes.fromhex(VECTORS["type2"][name])


def uid_of(image):
    return image[0:3] + image[4:8]


def blocks(name, numbers):
    data = VECTORS["classic"][name]
    return b"".join(bytes.fromhex(data[str(n)]) for n in numbers)


def facts(record):
    """The values a record's ``decoded`` does have."""
    return dict((k, v) for k, v in record["decoded"].items() if v is not None)


def ndef_tag(*records, **options):
    """Self-made: an NTAG215 image with ``records`` ((tnf, type, payload))."""
    message = b""
    for index, (tnf, kind, payload) in enumerate(records):
        flags = tnf | (0x80 if index == 0 else 0) | \
            (0x40 if index == len(records) - 1 else 0)
        if len(payload) < 256:
            message += bytes([flags | 0x10, len(kind), len(payload)])
        else:
            message += bytes([flags, len(kind)]) + \
                len(payload).to_bytes(4, "big")
        message += kind + payload
    size = bytes([len(message)]) if len(message) < 255 else \
        b"\xff" + len(message).to_bytes(2, "big")
    body = options.get("before", b"") + b"\x03" + size + message + b"\xfe"
    head = bytes.fromhex("041122bf33445566440000 00e1103e00")
    return (head + body).ljust(540, b"\x00")


def uri_tag(uri):
    return ndef_tag((1, b"U", b"\x00" + uri.encode()))


def json_tag(**fields):
    return ndef_tag((2, b"application/json", json.dumps(fields).encode()))


class Type2RealTags(unittest.TestCase):
    """Expected values: what OpenRFID lists for each dump, less the numbers
    it takes from its own tables."""

    def check(self, vector, fmt, **expected):
        image = real(vector)
        record = tag_formats.decode_type2(image, uid_of(image))
        self.assertEqual(record["format"], fmt)
        self.assertEqual(facts(record), expected)
        self.assertEqual(tuple(record["decoded"]), tag_formats.DECODED_KEYS)
        self.assertIsNone(record["bambu"])
        self.assertIsNone(record["spoolman_id"])
        return record

    def test_anycubic(self):
        self.check("anycubic_pla_red", "anycubic", manufacturer="Anycubic",
                   material="PLA", color_argb=0xFFC8102E,
                   colors_argb=[0xFFC8102E], nozzle_min_c=190,
                   nozzle_max_c=230, bed_min_c=55, bed_max_c=65,
                   weight_g=1000, diameter_mm=1.75, length_m=330,
                   sku="AHPLRR-107")

    def test_elegoo(self):
        # The tag also carries an NDEF link to elegoo.com.
        for name, color in (("elegoo_pla_dark_blue", 0xFF106DD7),
                            ("elegoo_pla_red", 0xFFFF0000)):
            self.check(name, "elegoo", manufacturer="Elegoo", material="PLA",
                       color_argb=color, colors_argb=[color],
                       nozzle_min_c=190, nozzle_max_c=230, weight_g=1000,
                       diameter_mm=1.75)

    def test_openspool(self):
        record = self.check(
            "openspool_generic_magenta", "openspool", manufacturer="Generic",
            material="PLA", color_argb=0xFFF330F9, colors_argb=[0xFFF330F9],
            nozzle_min_c=180, nozzle_max_c=210)
        self.assertEqual(record["openspool"]["protocol"], "openspool")
        self.assertEqual(record["openspool"]["brand"], "Generic")
        self.check("openspool_elegoo_grey", "openspool",
                   manufacturer="Elegoo", material="PLA",
                   color_argb=0xFFA5A5A5, colors_argb=[0xFFA5A5A5],
                   nozzle_min_c=200, nozzle_max_c=230, bed_min_c=60,
                   bed_max_c=60)

    def test_opentag3d(self):
        self.check("opentag3d_polar", "opentag3d",
                   manufacturer="Polar Filament", material="PLA",
                   name="PLA Pure", color_name="Light Blue",
                   color_argb=0xFF14ADDB, colors_argb=[0xFF14ADDB],
                   nozzle_temp_c=215, nozzle_min_c=205, nozzle_max_c=245,
                   bed_temp_c=60, bed_min_c=50, bed_max_c=65, weight_g=1000,
                   diameter_mm=1.75, drying_temp_c=65, length_m=36,
                   sku="P023", serial="50017-FYG5", production="2026-04-03")

    def test_spoolease(self):
        self.check("spoolease_esun", "spoolease", manufacturer="eSUN",
                   material="PLA", name="PLA Plus", color_name="Rainbow",
                   color_argb=0xFFB87333,
                   colors_argb=[0xFFB87333, 0xFF50C878, 0xFFD4AF37],
                   nozzle_min_c=190, nozzle_max_c=240, weight_g=1000)

    def test_tigertag(self):
        self.check("tigertag_elegoo_grey", "tigertag", manufacturer="ELEGOO",
                   material="PLA", name="PLA Basic", color_argb=0xFFBCBCBC,
                   colors_argb=[0xFFBCBCBC], nozzle_min_c=190,
                   nozzle_max_c=240, bed_min_c=45, bed_max_c=55,
                   weight_g=1000, diameter_mm=1.75, drying_temp_c=50,
                   drying_time_h=8, production="2026-04-03")

    def test_tigertag_plus(self):
        self.check("tigertag_plus_r3d_petg_cf", "tigertag",
                   manufacturer="R3D", material="PETG-CF",
                   name="PETG-CF Carbon", color_argb=0xFF141618,
                   colors_argb=[0xFF141618], nozzle_min_c=230,
                   nozzle_max_c=260, bed_min_c=70, bed_max_c=90,
                   weight_g=1000, diameter_mm=1.75, drying_temp_c=60,
                   drying_time_h=8, production="2025-07-14",
                   signature="valid")


class ClassicRealTags(unittest.TestCase):
    def test_qidi(self):
        for name, color in (("qidi_petg_blue", 0xFF1714B0),
                            ("qidi_petg_red", 0xFFFF362D)):
            record = tag_formats.decode_qidi(blocks(name, (4, 5, 6)))
            self.assertEqual(record["format"], "qidi")
            # No temperature, weight or diameter: the tag has three codes.
            self.assertEqual(facts(record), {
                "manufacturer": "QIDI", "material": "PETG",
                "name": "PETG Rapido", "color_argb": color,
                "colors_argb": [color]})

    def test_snapmaker(self):
        image = (ZEROS + blocks("snapmaker_pla_black", (1, 2)) + ZEROS
                 + blocks("snapmaker_pla_black", (4, 5, 6)) + ZEROS
                 + blocks("snapmaker_pla_black", (8, 9, 10)) + ZEROS)
        record = tag_formats.decode_snapmaker(image)
        self.assertEqual(record["format"], "snapmaker")
        self.assertEqual(facts(record), {
            "manufacturer": "Snapmaker", "material": "PLA",
            "name": "PLA SnapSpeed", "color_argb": 0xFF080A0D,
            "colors_argb": [0xFF080A0D], "nozzle_min_c": 190,
            "nozzle_max_c": 230, "bed_temp_c": 60, "weight_g": 500,
            "diameter_mm": 1.75, "drying_temp_c": 55, "drying_time_h": 6,
            "length_m": 150, "sku": "900001", "production": "2025-11-09",
            "signature": "unverified"})

    def test_an_encrypted_creality_tag_needs_its_data_secret(self):
        data = blocks("creality_hyper_pla_encrypted", (4, 5, 6))
        self.assertIsNone(
            tag_formats.decode_creality(data, tag_formats.Options()))
        self.assertIsNone(tag_formats.decode_creality(
            data, tag_formats.Options(creality_data_secret=b"not the key 1234"
                                      )))


#: Self-made, with the values OpenRFID lists for its real Hyper PLA dump
#: (month 0 included).
CREALITY_TEXT = b"AB1" b"25" b"0" b"27" b"0276" b"01001" b"0" b"6667AB" \
    b"0330" b"000001" b"00000000000000"


class CrealityTests(unittest.TestCase):
    """Self-made plain text and secrets: Creality's own are not published."""

    def test_plain_and_scrambled(self):
        self.assertEqual(len(CREALITY_TEXT), 48)
        secret = b"self-made secret"
        options = tag_formats.Options(creality_data_secret=secret)
        for data in (CREALITY_TEXT,
                     tag_formats.aes128_encrypt(secret, CREALITY_TEXT)):
            record = tag_formats.decode_creality(data, options)
            self.assertEqual(record["format"], "creality")
            self.assertEqual(facts(record), {
                "manufacturer": "Creality", "material": "PLA",
                "name": "Hyper PLA", "color_argb": 0xFF6667AB,
                "colors_argb": [0xFF6667AB], "length_m": 330,
                "sku": "01001", "serial": "000001"})

    def test_a_real_date_and_an_unknown_material(self):
        text = CREALITY_TEXT.replace(b"250270276", b"25B270276").replace(
            b"01001", b"99999")
        got = facts(tag_formats.decode_creality(text, tag_formats.Options()))
        self.assertEqual(got["production"], "2025-11-27")
        self.assertNotIn("material", got)


class NdefTests(unittest.TestCase):
    """Self-made tags."""

    def test_spoolman_links(self):
        for uri, number in (("web+spoolman:s-42", 42),
                            ("http://spoolman.local:7912/spool/show/7", 7),
                            ("https://a.example/x/spool/show/8/", 8)):
            record = tag_formats.decode_type2(uri_tag(uri))
            self.assertEqual((record["format"], record["spoolman_id"]),
                             ("spoolman_link", number))
            self.assertNotIn("decoded", record)
        for uri in ("web+spoolman:s-0", "web+spoolman:s-x",
                    "web+spoolman:f-3", "https://a/filament/show/3",
                    "web+spoolman:s-" + "9" * 40, "https://elegoo.com",
                    "javascript:/spool/show/3"):
            self.assertEqual(
                tag_formats.decode_type2(uri_tag(uri))["format"], "unknown",
                uri)

    def test_a_link_wins_over_a_description(self):
        openspool = (2, b"application/json",
                     b'{"protocol":"openspool","type":"PLA"}')
        link = (1, b"U", b"\x00web+spoolman:s-5")
        for order in ((openspool, link), (link, openspool)):
            self.assertEqual(
                tag_formats.decode_type2(ndef_tag(*order))["format"],
                "spoolman_link")

    def test_openspool_extensions(self):
        got = facts(tag_formats.decode_type2(json_tag(
            protocol="openspool", version="1.0", type="PETG", subtype="Silk",
            color_hex="#11223380", additional_color_hexes=["445566", "zz"],
            brand="ACME", min_temp="220", max_temp=240, bed_min_temp="70",
            bed_max_temp="80", weight="750", diameter="1.75")))
        self.assertEqual(got, {
            "manufacturer": "ACME", "material": "PETG", "name": "PETG Silk",
            "color_argb": 0x80112233, "colors_argb": [0x80112233, 0xFF445566],
            "nozzle_min_c": 220, "nozzle_max_c": 240, "bed_min_c": 70,
            "bed_max_c": 80, "weight_g": 750, "diameter_mm": 1.75})

    def test_openspool_values_that_are_not_what_they_should_be(self):
        payload = (b'{"protocol":"openspool","type":["PLA"],"brand":{"a":1},'
                   b'"color_hex":17,"min_temp":NaN,"max_temp":1e999,'
                   b'"weight":"lots","diameter":true,'
                   b'"version":"1\\n.0\\u0000M112"}')
        record = tag_formats.decode_type2(
            ndef_tag((2, b"application/json", payload)))
        self.assertEqual(record["format"], "openspool")
        self.assertEqual(facts(record), {"colors_argb": []})
        self.assertEqual(record["openspool"]["version"], "1 .0 M112")
        json.dumps(record, allow_nan=False)

    def test_no_control_character_leaves_a_text(self):
        got = facts(tag_formats.decode_type2(json_tag(
            protocol="openspool", type="PLA\nM112", brand="A\x00\u2028B" * 25)))
        self.assertEqual(got["material"], "PLA M112")
        self.assertTrue(got["manufacturer"].isprintable())
        self.assertLessEqual(len(got["manufacturer"]), 64)

    def test_opentag3d_of_another_major_version_is_unknown(self):
        image = bytearray(real("opentag3d_polar"))
        at = bytes(image).index(b"application/opentag3d") + 21
        self.assertEqual(image[at:at + 2], b"\x07\xd0")
        image[at:at + 2] = (3000).to_bytes(2, "big")
        self.assertEqual(
            tag_formats.decode_type2(bytes(image))["format"], "unknown")

    def test_a_tlv_before_the_message_and_a_long_message(self):
        openspool = json.dumps(dict(protocol="openspool", type="PLA",
                                    brand="B" * 300)).encode()
        image = ndef_tag((2, b"application/json", openspool),
                         before=b"\x01\x03\xa0\x0c\x34\x00\x00")
        self.assertEqual(tag_formats.decode_type2(image)["format"],
                         "openspool")


class TigerTagTests(unittest.TestCase):
    # Self-made key pair and nonce; the arithmetic is checked by RFC 6979's
    # vector below, which this module did not make.
    PRIVATE = 0x1234567890ABCDEF1234567890ABCDEF
    NONCE = 0xFEDCBA9876543210

    @staticmethod
    def multiply(scalar, point):
        result, power = (0, 1, 0), tuple(point) + (1,)
        while scalar:
            if scalar & 1:
                result = tag_formats._add(result, power)
            power = tag_formats._double(power)
            scalar >>= 1
        z = pow(result[2], tag_formats._P - 2, tag_formats._P)
        return (result[0] * z * z % tag_formats._P,
                result[1] * z * z * z % tag_formats._P)

    def signed(self, image):
        """``image`` with a signature by the self-made key."""
        n = tag_formats._N
        digest = int.from_bytes(hashlib.sha256(
            uid_of(image) + image[16:24]).digest(), "big")
        r = self.multiply(self.NONCE, tag_formats._G)[0] % n
        s = pow(self.NONCE, n - 2, n) * (digest + r * self.PRIVATE) % n
        return (image[:96] + r.to_bytes(32, "big") + s.to_bytes(32, "big")
                + image[160:])

    def test_rfc6979_public_vector(self):
        key = tag_formats.parse_public_key(
            "04 60FED4BA255A9D31C961EB74C6356D68C049B8923B61FA6CE669622E60F29"
            "FB6 7903FE1008B8BC99A41AE9E95628BC64F2F1B20C2D7E9F5177A3C294D446"
            "2299")
        r = int("EFD48B2AACB6A8FD1140DD9CD45E81D69D2C877B56AAF991C34D0EA84EAF"
                "3716", 16)
        s = int("F7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843A"
                "CDA8", 16)
        self.assertTrue(tag_formats.ecdsa_p256_verify(key, b"sample", r, s))
        self.assertFalse(tag_formats.ecdsa_p256_verify(key, b"Sample", r, s))
        for bad in ((0, s), (r, 0), (tag_formats._N, s), (r, s + 1)):
            self.assertFalse(
                tag_formats.ecdsa_p256_verify(key, b"sample", *bad))

    def test_a_signature_decides_with_a_key(self):
        options = tag_formats.Options(tigertag_public_key=self.multiply(
            self.PRIVATE, tag_formats._G))
        good = self.signed(real("tigertag_plus_sunlu"))
        uid = uid_of(good)
        record = tag_formats.decode_type2(good, uid, options)
        self.assertEqual(record["decoded"]["signature"], "valid")
        self.assertEqual(record["decoded"]["manufacturer"], "Sunlu")
        # A copy on another tag, a changed product id, a cut signature: the
        # tag is used all the same.
        other = bytes([uid[0] ^ 1]) + uid[1:]
        changed = bytearray(good)
        changed[20] ^= 1
        for image, tag in ((good, other), (bytes(changed), uid),
                           (good[:150], uid), (good, None)):
            record = tag_formats.decode_type2(image, tag, options)
            self.assertEqual(
                (record["format"], record["decoded"]["signature"],
                 record["decoded"]["manufacturer"]),
                ("tigertag", "invalid", "Sunlu"))
        # An unsigned tag is not a forged one.
        plain = real("tigertag_elegoo_grey")
        record = tag_formats.decode_type2(plain, uid_of(plain), options)
        self.assertEqual(record["format"], "tigertag")
        self.assertIsNone(record["decoded"]["signature"])

    SIGNED = [n for n in sorted(VECTORS["type2"])
              if n.startswith("tigertag_plus_")]

    def signature_of(self, image, uid=None, options=None):
        record = tag_formats.decode_type2(
            bytes(image), uid or uid_of(image), options)
        self.assertEqual(record["format"], "tigertag")
        self.assertTrue(record["decoded"]["material"])
        return record["decoded"]["signature"]

    def test_real_tags_verify_with_the_published_key(self):
        self.assertEqual(len(self.SIGNED), 7)
        for name in self.SIGNED:
            with self.subTest(name):
                self.assertEqual(self.signature_of(real(name)), "valid")

    def test_one_changed_byte_of_what_is_signed_is_invalid(self):
        for name in self.SIGNED:
            image = real(name)
            uid = uid_of(image)
            for at in range(7):                       # the UID: a copy
                other = bytearray(uid)
                other[at] ^= 1
                self.assertEqual(self.signature_of(image, bytes(other)),
                                 "invalid", (name, at))
            # Page 5 (page 4 is the version, below), and both halves of the
            # signature.
            for at in (20, 21, 22, 23, 96, 127, 128, 159):
                changed = bytearray(image)
                changed[at] ^= 1
                self.assertEqual(self.signature_of(changed, uid), "invalid",
                                 (name, at))

    def test_the_version_is_signed_too(self):
        # Page 4 says TigerTag+; as a plain TigerTag it still decodes.
        for name in self.SIGNED:
            image = bytearray(real(name))
            image[16:20] = real("tigertag_elegoo_grey")[16:20]
            self.assertNotEqual(bytes(image), real(name))
            self.assertEqual(self.signature_of(image), "invalid", name)

    def test_what_is_not_signed_may_change(self):
        # The signature covers the UID and the product, not the colour.
        image = bytearray(real(self.SIGNED[0]))
        image[32] ^= 1
        self.assertEqual(self.signature_of(image), "valid")

    def test_the_check_turned_off(self):
        off = tag_formats.options_from_config(
            make_config(tigertag_public_key="none"))
        self.assertIsNone(off.tigertag_public_key)
        for name in self.SIGNED:
            self.assertEqual(self.signature_of(real(name), options=off),
                             "unverified")

    def test_a_tag_without_a_signature(self):
        plain = real("tigertag_elegoo_grey")
        for options in (None, tag_formats.Options(tigertag_public_key=None)):
            self.assertIsNone(self.signature_of(plain, options=options))

    def test_resin_empty_and_unknown_ids(self):
        image = bytearray(real("tigertag_elegoo_grey"))
        resin = image[:28] + b"\xad" + image[29:]
        fresh = image[:16] + b"\x6c\x41\xa2\xe1" + image[20:]
        for bad in (resin, fresh):
            self.assertEqual(
                tag_formats.decode_type2(bytes(bad))["format"], "unknown")
        image[24:26] = image[30:32] = b"\xff\xfe"     # material, brand
        image[39] = 99                                # unit
        got = facts(tag_formats.decode_type2(bytes(image)))
        for key in ("material", "manufacturer", "weight_g"):
            self.assertNotIn(key, got)
        self.assertEqual(got["name"], "Basic")

    def test_two_colors(self):
        image = bytearray(real("tigertag_elegoo_grey"))
        image[26] = 252                               # aspect Bicolor
        image[52:55] = b"\x01\x02\x03"
        got = tag_formats.decode_type2(bytes(image))["decoded"]
        self.assertEqual(got["colors_argb"], [0xFFBCBCBC, 0xFF010203])


class UntrustedData(unittest.TestCase):
    def test_every_cut_of_every_tag(self):
        for name in VECTORS["type2"]:
            image = real(name)
            for size in range(0, len(image), 3):
                record = tag_formats.decode_type2(image[:size], uid_of(image))
                self.assertIn(record["format"],
                              tag_formats.TYPE2_FORMATS + ("unknown",))

    def test_random_changes_never_raise(self):
        rng = random.Random(20261222)
        options = tag_formats.Options(
            tigertag_public_key=tag_formats._G,
            creality_data_secret=b"0123456789abcdef")
        names = sorted(VECTORS["type2"])
        for number in range(4000):
            image = bytearray(real(names[number % len(names)]))
            for _ in range(rng.choice((1, 3, 20))):
                image[rng.randrange(12, len(image))] = rng.randrange(256)
            record = tag_formats.decode_type2(bytes(image), uid_of(image),
                                              options)
            json.dumps(record, allow_nan=False)
        for _ in range(2000):
            data = bytes(rng.randrange(256) for _ in range(48))
            tag_formats.decode_creality(data, options)
            tag_formats.decode_qidi(data)
            tag_formats.decode_snapmaker(data * 4)

    def test_blank_and_foreign_tags_are_unknown(self):
        for image in (b"", b"\x00" * 540, b"\xff" * 540,
                      real("elegoo_pla_red")[:16] + b"\x03\x00\xfe".ljust(
                          164, b"\x00")):
            self.assertEqual(tag_formats.decode_type2(image),
                             tag_formats.unknown())
        for data in (ZEROS * 3, b"\xff" * 48, b"\x29\x0b\x01" + b"\x00" * 44
                     + b"\x01", b"\x29\xff\x01" + b"\x00" * 45, b""):
            self.assertIsNone(tag_formats.decode_qidi(data))

    def test_an_elegoo_family_the_table_lacks_is_not_pla(self):
        image = bytearray(real("elegoo_pla_red"))
        image[0x4C] = 0x7F
        self.assertEqual(
            tag_formats.decode_type2(bytes(image))["decoded"]["material"],
            "PLA")                                    # from the tag's text
        image[0x48:0x4C] = b"\x00\x00\x00\x00"
        self.assertIsNone(
            tag_formats.decode_type2(bytes(image))["decoded"]["material"])

    def test_only_a_failed_read_raises(self):
        image = real("openspool_elegoo_grey")

        def fetch(page):
            if page >= 12:
                raise RuntimeError("the tag left")
            return image[page * 4:page * 4 + 16]

        with self.assertRaisesRegex(RuntimeError, "the tag left"):
            tag_formats.decode_type2(fetch)


class PagesRead(unittest.TestCase):
    """Only what a format needs is read from the tag."""

    def pages(self, image):
        seen = []

        def fetch(page):
            seen.append(page)
            return image[page * 4:page * 4 + 16]

        tag_formats.decode_type2(fetch, uid_of(image))
        self.assertEqual(len(seen), len(set(seen)))
        return seen

    def test_counts(self):
        self.assertEqual(self.pages(real("tigertag_elegoo_grey")),
                         list(range(0, 40, 4)))
        self.assertEqual(self.pages(real("anycubic_pla_red")),
                         list(range(0, 32, 4)))
        self.assertEqual(self.pages(uri_tag("web+spoolman:s-42")),
                         [0, 4, 8])
        self.assertEqual(self.pages(real("elegoo_pla_red")),
                         [0, 4, 8, 16, 20])
        # A large record of a type that is not ours: its header only (up to
        # byte 34), then the pages Elegoo's mark would be on.
        self.assertEqual(self.pages(ndef_tag((2, b"image/png", b"x" * 400))),
                         [0, 4, 8, 16])

    def test_no_read_starts_past_the_declared_size(self):
        # A READ past the end wraps to page 0 on an NTAG.
        image = bytearray(b"\x00" * 64)
        image[12:16] = b"\xe1\x10\x06\x00"            # Ultralight, 48 bytes
        self.assertTrue(max(self.pages(bytes(image))) <= 12)


class ClassicOrder(unittest.TestCase):
    def test_a_format_without_its_secret_is_not_tried(self):
        asked = []
        record = tag_formats.decode_classic(
            lambda blocks, key: asked.append((blocks, key)),
            b"\x01\x02\x03\x04")
        self.assertEqual(record, tag_formats.unknown())
        self.assertEqual(asked, [((4, 5, 6), key)
                                 for key in tag_formats.QIDI_KEYS])

    def test_the_vendor_keys_are_tried_first_and_open_their_tags(self):
        # Self-made secrets.
        options = tag_formats.Options(
            creality_secret=b"c" * 16, creality_data_secret=b"d" * 16,
            snapmaker_secret=b"s" * 26)
        uid = b"\x01\x02\x03\x04"
        creality_key = tag_formats.aes128_encrypt(b"c" * 16, uid * 4)[:6]
        self.assertEqual(
            tag_formats.decode_classic(
                lambda b, key: CREALITY_TEXT if key == creality_key else None,
                uid, options)["format"], "creality")
        keys = tag_formats._snapmaker_keys(b"s" * 26, uid)
        self.assertEqual(len(set(keys)), 3)

        def snapmaker(numbers, key):
            if key not in keys or keys.index(key) != numbers[0] // 4:
                return None
            return blocks("snapmaker_pla_yellow", numbers)

        self.assertEqual(
            tag_formats.decode_classic(snapmaker, uid, options)["decoded"]
            ["color_argb"], 0xFFF4C032)

    def test_a_failed_read_raises(self):
        def gone(numbers, key):
            raise RuntimeError("gone")
        with self.assertRaises(RuntimeError):
            tag_formats.decode_classic(gone, b"\x01\x02\x03\x04")


class ConfigError(Exception):
    pass


def make_config(**values):
    return types.SimpleNamespace(
        get=lambda name, default=None: values.get(name, default),
        getboolean=lambda name, default=None: values.get(name, default),
        error=ConfigError)


class OptionTests(unittest.TestCase):
    def test_defaults_and_off(self):
        options = tag_formats.options_from_config(make_config())
        self.assertEqual([getattr(options, n) for n in options.__slots__],
                         [None] * 3 + [tag_formats.parse_public_key(
                             tag_formats.TIGERTAG_PUBLIC_KEY)])
        self.assertIsNone(tag_formats.options_from_config(
            make_config(other_tag_formats=False)))

    def test_a_wrong_secret_is_refused_without_repeating_it(self):
        for name in ("creality_secret", "creality_data_secret",
                     "snapmaker_secret"):
            for text in ("00112233445566778899aabbccddeeff", "not hex"):
                with self.assertRaises(ConfigError) as caught:
                    tag_formats.options_from_config(
                        make_config(**{name: text}))
                self.assertIn(name, str(caught.exception))
                self.assertNotIn(text, str(caught.exception))

    def test_a_right_secret_is_taken(self):
        secret = b"self-made secret"
        real_hashes = dict(tag_formats._SECRET_HASHES)
        tag_formats._SECRET_HASHES["creality_secret"] = hashlib.sha256(
            secret).hexdigest()
        try:
            options = tag_formats.options_from_config(make_config(
                creality_secret=secret.hex(" ")))
        finally:
            tag_formats._SECRET_HASHES.update(real_hashes)
        self.assertEqual(options.creality_secret, secret)
        self.assertNotIn("self-made", repr(options))

    def test_public_keys(self):
        x, y = tag_formats._G
        raw = b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")
        self.assertEqual(tag_formats.parse_public_key(raw.hex()), (x, y))
        self.assertEqual(tag_formats.options_from_config(make_config(
            tigertag_public_key=raw.hex())).tigertag_public_key, (x, y))
        with self.assertRaises(ConfigError):
            tag_formats.options_from_config(make_config(
                tigertag_public_key=(raw[:-1] + b"\x00").hex()))
        with self.assertRaises(ConfigError):
            tag_formats.options_from_config(make_config(
                tigertag_public_key="???"))

    def test_the_support_report_hides_the_secrets(self):
        sys.path.insert(0, str(ROOT))
        from cortex_bridge import redact
        for name in tag_formats._SECRET_HASHES:
            self.assertTrue(redact._SECRET_NAME_RE.match(name), name)

    def test_no_secret_is_in_the_source(self):
        # Hexadecimal of a secret's length in the module: only the hashes,
        # the curve's constants and QIDI's published key.
        text = (ROOT / "src/tag_formats.py").read_text()
        for word in re.findall(r"\b[0-9a-fA-F]{32}\b", text):
            self.fail("a 16-byte value in the source: %s..." % word[:4])


class AesTests(unittest.TestCase):
    def test_fips197_public_vectors(self):
        for key, plain, cipher in (
                ("000102030405060708090a0b0c0d0e0f",
                 "00112233445566778899aabbccddeeff",
                 "69c4e0d86a7b0430d8cdb78070b4c55a"),
                ("2b7e151628aed2a6abf7158809cf4f3c",
                 "3243f6a8885a308d313198a2e0370734",
                 "3925841d02dc09fbdc118597196a0b32")):
            key, plain, cipher = map(bytes.fromhex, (key, plain, cipher))
            self.assertEqual(tag_formats.aes128_encrypt(key, plain), cipher)
            self.assertEqual(tag_formats.aes128_decrypt(key, cipher), plain)


if __name__ == "__main__":
    unittest.main()
