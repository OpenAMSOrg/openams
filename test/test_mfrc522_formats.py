#!/usr/bin/env python3
"""[mfrc522] with tags other than Bambu Lab's, from the SPI bus up: a
simulated chip answers register and FIFO transfers and carries simulated
NTAG21x and MIFARE Classic tags; the tag records go into a real TagReader.

The simulation follows the MFRC522, NTAG21x and MF1S50 datasheets. It is not
evidence for the clone chips (docs/contracts/C2_status.md §4.6.1 lists what
is still to be confirmed on hardware)."""
import contextlib
import json
import pathlib
import sys
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.modules.setdefault("bus", types.SimpleNamespace())
sys.path.insert(0, str(ROOT / "src"))
import bambu_lab_tag_processor
import mfrc522
import oams_tags
import tag_formats

VECTORS = json.loads((ROOT / "test/data/tag_formats.json").read_text())


def crc(data):
    return bytes(mfrc522.Mfrc522(None)._calculate_crc(data))


class Tag:
    """One ISO 14443-3 type A tag: its selection states."""

    sak = 0x00

    def __init__(self, uid):
        self.uid = bytes(uid)
        self.state = "IDLE"
        parts = [self.uid] if len(self.uid) == 4 else \
            [b"\x88" + self.uid[:3], self.uid[3:]]
        self.parts = [p + bytes([p[0] ^ p[1] ^ p[2] ^ p[3]]) for p in parts]
        self.level = 0

    def answer(self, frame):
        """(bytes, bits) for a frame in the ACTIVE state, or None."""
        return None


class Ntag(Tag):
    """A Type 2 tag with ``memory``; NAK 0 past its last page."""

    def __init__(self, uid, memory, pages=135):
        Tag.__init__(self, uid)
        self.memory = bytes(memory).ljust(pages * 4, b"\x00")[:pages * 4]
        self.reads = []
        self.naks = []                 # codes to answer the next READs with

    def answer(self, frame):
        if frame[0] != 0x30 or frame[2:] != crc(frame[:2]):
            return None
        page = frame[1]
        self.reads.append(page)
        code = self.naks.pop(0) if self.naks else None
        if code is None and page * 4 >= len(self.memory):
            code = 0
        if code is not None:
            self.state = "IDLE"
            return bytes([code]), 4
        data = (self.memory + self.memory)[page * 4:page * 4 + 16]
        return data + crc(data), 144


class Classic(Tag):
    """A MIFARE Classic 1K; ``keys`` per sector (others refuse every key)."""

    sak = 0x08

    def __init__(self, uid, blocks, keys):
        Tag.__init__(self, uid)
        self.blocks = blocks
        self.keys = keys
        self.sector = None
        self.auths = []

    def authenticate(self, frame):
        sector = frame[1] // 4
        self.auths.append((frame[1], bytes(frame[2:8])))
        if (frame[0] == 0x60 and self.state == "ACTIVE"
                and self.keys.get(sector) == bytes(frame[2:8])
                and bytes(frame[8:12]) == self.uid[-4:]):
            self.state, self.sector = "AUTH", sector
            return True
        self.state = "IDLE"
        return False

    def answer(self, frame):
        if self.state != "AUTH" or frame[0] != 0x30 \
                or frame[1] // 4 != self.sector:
            self.state = "IDLE"
            return None
        data = self.blocks.get(frame[1], b"\x00" * 16)
        return data + crc(data), 144


class SpiChip:
    """An MFRC522 on an SPI bus. ``burst`` False is a clone that moves one
    FIFO byte per transfer only; "short" one whose driver answers short."""

    def __init__(self, tags=(), burst=True, version=0x92):
        self.tags = list(tags)
        self.burst = burst
        self.regs = {0x37: version}
        self.fifo = bytearray()
        self.transfers = 0
        self.longest = 0
        self.crypto = False
        self.on_command = lambda: None

    # -------------------------------------------------------- the SPI side

    def spi_send(self, data):
        self._transfer(data)

    def spi_transfer(self, data):
        return {"response": self._transfer(data)}

    def _transfer(self, data):
        self.transfers += 1
        self.longest = max(self.longest, len(data))
        reg = (data[0] >> 1) & 0x3F
        if not data[0] & 0x80:
            values = data[1:] if self.burst else data[1:2]
            for value in values:
                self._write(reg, value)
            return bytes(len(data))
        out = [0]
        for index, address in enumerate(data[:-1]):
            if index and not self.burst:
                out.append(0xFF)
            else:
                out.append(self._read((address >> 1) & 0x3F))
        return bytes(out[:2] if self.burst == "short" else out)

    def _read(self, reg):
        if reg == 0x09:
            return self.fifo.pop(0) if self.fifo else 0
        if reg == 0x0A:
            return len(self.fifo)
        if reg == 0x08:
            return 0x08 if self.crypto else 0
        return self.regs.get(reg, 0)

    def _write(self, reg, value):
        if reg == 0x09:
            self.fifo.append(value)
        elif reg == 0x0A:
            if value & 0x80:
                self.fifo.clear()
        elif reg == 0x08:
            self.crypto = bool(value & 0x08)
        elif reg == 0x01:
            self.regs[reg] = 0 if value == 0x0F else value
            if value == 0x0E:
                self._authent()
        elif reg == 0x04:
            self.regs[reg] = 0
        else:
            self.regs[reg] = value
            if reg == 0x0D and value & 0x80:
                self._transceive()

    # --------------------------------------------------------- the RF side

    def _authent(self):
        self.on_command()
        frame, self.fifo = bytes(self.fifo), bytearray()
        ok = [t.authenticate(frame) for t in self.tags
              if t.state == "ACTIVE" and isinstance(t, Classic)]
        self.crypto = any(ok)
        self.regs[0x04] = 0x10 if any(ok) else 0x01

    def _transceive(self):
        self.on_command()
        frame, self.fifo = bytes(self.fifo), bytearray()
        answer = self._field(frame)
        self.regs[0x06] = 0
        if answer is None:
            self.regs[0x04] = 0x01
            return
        data, bits = answer
        self.fifo += data
        self.regs[0x04] = 0x30
        self.regs[0x0C] = bits % 8

    def _field(self, frame):
        authed = [t for t in self.tags if t.state == "AUTH"]
        if authed and not self.crypto:
            for tag in authed:
                tag.state = "IDLE"
            return None
        if frame in (b"\x26", b"\x52"):
            woken = ("IDLE",) if frame == b"\x26" else ("IDLE", "HALT")
            ready = [t for t in self.tags if t.state in woken]
            for tag in ready:
                tag.state, tag.level = "READY", 0
            return (b"\x04\x00", 16) if ready else None
        if frame[0] == 0x50:
            for tag in self.tags:
                if tag.state in ("ACTIVE", "AUTH"):
                    tag.state = "HALT"
            return None
        if frame[0] in (0x93, 0x95):
            level = (0x93, 0x95).index(frame[0])
            ready = [t for t in self.tags
                     if t.state == "READY" and t.level == level]
            if not ready:
                return None
            if frame[1] != 0x70:
                # Only ever one unhalted tag here: collisions are
                # test_mfrc522.py's subject. The first answers.
                return ready[0].parts[level], 40
            for tag in ready:
                if tag.parts[level] != frame[2:7]:
                    tag.state = "IDLE"
                elif level + 1 < len(tag.parts):
                    tag.level += 1
                else:
                    tag.state = "ACTIVE"
            chosen = [t for t in ready if t.state != "IDLE"]
            if not chosen:
                return None
            sak = bytes([0x04 if chosen[0].state == "READY"
                         else chosen[0].sak])
            return sak + crc(sak), 24
        for tag in self.tags:
            if tag.state in ("ACTIVE", "AUTH"):
                return tag.answer(frame)
        return None


def ntag(name, pages=135):
    memory = bytes.fromhex(VECTORS["type2"][name])
    return Ntag(memory[0:3] + memory[4:8], memory, pages)


def classic(name, uid, keys):
    blocks = VECTORS["classic"][name]
    return Classic(uid, dict((int(k), bytes.fromhex(v))
                             for k, v in blocks.items()), keys)


BAMBU_KEY = "000102030405060708090a0b0c0d0e0f"        # a test key


def bambu_tag(uid=bytes.fromhex("11223344")):
    """A self-made Bambu tag under the test key."""
    processor = bambu_processor()
    image = bytearray(1024)
    image[32:35], image[64:73] = b"PLA", b"PLA Basic"
    image[80:84] = b"\x0a\x29\x89\xff"
    image[84:86] = (1000).to_bytes(2, "little")
    image[144:160] = bytes.fromhex("5c2e8d0a9f1b4e7c8a2d6f0e3b9c1a47")
    keys = processor.derive_sector_keys(uid)
    blocks = dict((n, bytes(image[n * 16:n * 16 + 16])) for n in range(16))
    return Classic(uid, blocks, dict(enumerate(keys))), \
        processor.decode(bytes(image))


def bambu_processor():
    return bambu_lab_tag_processor.BambuLabTagProcessor(
        types.SimpleNamespace(get=lambda name: BAMBU_KEY, error=ValueError))


class BurstTests(unittest.TestCase):
    def start(self, **options):
        chip = SpiChip(**options)
        reader = mfrc522.Mfrc522(chip)
        reader.initialize()
        return chip, reader

    def test_a_chip_with_bursts_uses_them(self):
        chip, reader = self.start(tags=[ntag("tigertag_elegoo_grey")])
        self.assertTrue(reader.burst)
        # Klipper: MESSAGE_PAYLOAD_MAX 59, less the message id (2), the oid
        # and the length byte.
        self.assertLessEqual(chip.longest, 55)
        uid = reader.read_uids()[0]
        reader.select_uid(uid)
        chip.transfers = 0
        fast = reader.read_pages(4, uid)
        burst = chip.transfers
        reader.burst = False
        chip.transfers = 0
        self.assertEqual(reader.read_pages(4, uid), fast)
        self.assertEqual(chip.transfers - burst, (4 - 1) + (18 - 1))

    def test_a_clone_without_bursts_is_read_byte_by_byte(self):
        for burst in (False, "short"):
            tag = ntag("tigertag_elegoo_grey")
            chip, reader = self.start(tags=[tag], burst=burst)
            self.assertFalse(reader.burst)
            chip.longest = 0
            uid = reader.read_uids()[0]
            reader.select_uid(uid)
            self.assertEqual(reader.read_pages(4, uid), tag.memory[16:32])
            self.assertEqual(chip.longest, 2)

    def test_the_probe_leaves_an_empty_fifo(self):
        for burst in (True, False):
            chip, _ = self.start(burst=burst)
            self.assertEqual(chip.fifo, b"")


class PageReadTests(unittest.TestCase):
    def setUp(self):
        self.tag = ntag("elegoo_pla_red", pages=45)       # an NTAG213
        self.chip = SpiChip([self.tag])
        self.reader = mfrc522.Mfrc522(self.chip)
        self.reader.initialize()
        self.uid = self.reader.read_uids()[0]
        self.reader.select_uid(self.uid)

    def test_a_nak_raises_and_the_tag_reads_on(self):
        with self.assertRaises(mfrc522.Mfrc522Nak) as caught:
            self.reader.read_pages(48, self.uid)
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(self.reader.read_pages(16, self.uid),
                         self.tag.memory[64:80])

    def test_a_partial_answer_and_a_bad_crc_are_errors(self):
        good = self.tag.memory[0:16]
        for answer in ((good[:7], 56), (good + b"\x00\x00", 144),
                       ((good + crc(good))[:17] + b"\x01", 137)):
            self.reader._reselect(self.uid)
            with mock.patch.object(self.tag, "answer", lambda frame: answer):
                with self.assertRaises(mfrc522.Mfrc522Error) as caught:
                    self.reader.read_pages(0, self.uid)
            self.assertNotIsInstance(caught.exception, mfrc522.Mfrc522Nak)

    def test_a_tag_that_left_is_an_error(self):
        self.chip.tags = []
        with self.assertRaises(mfrc522.Mfrc522Error):
            self.reader.read_pages(0, self.uid)


class SectorReadTests(unittest.TestCase):
    def test_a_refused_key_is_told_from_a_tag_that_left(self):
        key = b"\xff" * 6
        tag = classic("qidi_petg_blue", b"\x01\x02\x03\x04", {1: key})
        chip = SpiChip([tag])
        reader = mfrc522.Mfrc522(chip)
        reader.initialize()
        self.assertIsNone(reader.read_sector((4,), b"\x00" * 6, tag.uid))
        self.assertEqual(reader.read_sector((4, 5), key, tag.uid),
                         tag.blocks[4] + tag.blocks[5])
        self.assertEqual(len(tag.auths), 2)       # one for both blocks

        def leave():
            if tag.state == "ACTIVE" and chip.regs.get(1) == 0x0E:
                chip.tags = []

        chip.on_command = leave
        with self.assertRaises(mfrc522.Mfrc522Error):
            reader.read_sector((4,), b"\x00" * 6, tag.uid)


class ReaderTests(unittest.TestCase):
    """OpenAmsMfrc522 and a real TagReader."""

    def make(self, tags, processor=None, options=True, bays=4):
        self.now = 100.0
        reactor = types.SimpleNamespace(
            monotonic=lambda: self.now, pause=lambda when: None,
            register_async_callback=lambda cb: cb(self.now))
        self.oams = types.SimpleNamespace(
            oams_idx=1, reactor=reactor, bay_count=bays, printer=None,
            spool_label=str)
        self.tag_reader = oams_tags.TagReader.__new__(oams_tags.TagReader)
        self.tag_reader.__init__(self.oams)
        owner = types.SimpleNamespace(
            reactor=reactor, oams_index=1, poll_interval=.5,
            read_block_number=None, key=b"", key_b=False,
            tag_processor=processor, _mutex=contextlib.nullcontext(),
            tag_options=tag_formats.Options() if options is True else options,
            tag_reader=lambda: self.tag_reader)
        events = []
        owner.printer = types.SimpleNamespace(
            lookup_object=lambda name, default=None: types.SimpleNamespace(
                register_mux_command=lambda *a, **k: None),
            send_event=lambda name, reader, uids, records: events.append(
                (uids, records)))
        self.events = events
        self.chip = SpiChip(tags)
        self.reader = mfrc522.OpenAmsMfrc522(owner, "rfid_a", 0, self.chip,
                                             None)
        self.reader.tag_processor = processor
        self.reader.reader.initialize()
        owner.activate_reader = lambda reader, force=False: 0x92
        self.tag_reader.attach_readers(owner, [[0, 1], [2, 3]])

    def sample(self, seconds=0.5):
        """One sample, fed to the TagReader as the pair does."""
        self.now += seconds
        self.reader.read_now()
        uids, records = self.events[-1]
        self.tag_reader.note_field(0, uids, self.now, records=records)
        return records

    def test_a_type_2_tag(self):
        tag = ntag("opentag3d_polar")
        tag.uid = b"\x04\x01\x02\x03\x04\x05\x06"
        tag = Ntag(tag.uid, tag.memory)
        self.make([tag])
        record = self.sample()[tag.uid.hex()]
        self.assertEqual(record["format"], "opentag3d")
        self.assertEqual(record["decoded"]["manufacturer"], "Polar Filament")
        # Bambu's keys keep their meaning: nothing for another format.
        self.assertIsNone(self.reader.get_status(0)["filament"])
        self.assertIn("FORMAT=opentag3d", self.reader.format_last_read())
        # Read once: the next samples only enumerate.
        count = len(tag.reads)
        for _ in range(5):
            self.assertEqual(self.sample(), {})
        self.assertEqual(len(tag.reads), count)

    def test_a_classic_tag_without_the_bambu_processor(self):
        tag = classic("qidi_petg_blue", b"\x3b\xbb\x4e\xf4",
                      {1: tag_formats.QIDI_KEYS[1]})
        self.make([tag])
        self.assertEqual(self.sample()[tag.uid.hex()]["format"], "qidi")

    def test_a_classic_tag_with_the_bambu_processor(self):
        tag = classic("qidi_petg_blue", b"\x3b\xbb\x4e\xf4",
                      {1: b"\xff" * 6})
        self.make([tag], processor=bambu_processor())
        self.assertEqual(self.sample()[tag.uid.hex()]["format"], "qidi")
        self.assertEqual(tag.auths[0][0], 9)      # Bambu's block 9 first
        self.assertEqual(self.sample(), {})
        # Turning, then due again: the known content is not set back to a
        # Bambu tag to be decoded.
        self.tag_reader.retry_decodes()
        with mock.patch.object(self.tag_reader, "reader_at_rest",
                               lambda reader: False):
            self.assertEqual(self.sample(), {})
        self.assertEqual(
            self.tag_reader.cache.record(tag.uid)["format"], "qidi")

    def test_both_kinds_in_the_field(self):
        spool = ntag("tigertag_elegoo_grey")
        other = classic("qidi_petg_red", b"\x1b\xa2\x51\xf4",
                        {1: b"\xff" * 6})
        self.make([spool, other])
        records = self.sample()
        self.assertEqual(
            dict((uid, r["format"]) for uid, r in records.items()),
            {spool.uid.hex(): "tigertag", other.uid.hex(): "qidi"})

    def test_bambu_reads_are_unchanged(self):
        expected = {"format": "bambu", "spoolman_id": None,
                    "openspool": None}
        frames = []
        for options in (None, True):
            tag, content = bambu_tag()
            self.make([tag], processor=bambu_processor(), options=options)
            self.assertEqual(self.sample(),
                             {tag.uid.hex(): dict(expected, bambu=content)})
            self.assertEqual(self.reader.get_status(0)["filament"], content)
            self.assertNotIn("FORMAT=", self.reader.format_last_read())
            self.assertEqual(self.sample(), {})
            frames.append(tag.auths)
        self.assertEqual(frames[0], frames[1])
        self.assertEqual([block for block, _ in frames[1]],
                         [9, 2, 4, 5, 6, 8, 9, 10, 12, 14])

    def test_a_tag_under_another_key_stays_pending_then_unknown(self):
        for options in (None, True):
            tag, _ = bambu_tag()
            tag.keys = {}
            self.make([tag], processor=bambu_processor(), options=options)
            seen = [self.sample(11).get(tag.uid.hex(), {}).get("format")
                    for _ in range(4)]
            # It refused Bambu Lab's key twice while it stayed in the field.
            # It is still decoded until DECODE_ATTEMPTS failures.
            self.assertEqual(seen, ["bambu"] + ["unknown"] * 3)
            count = len(tag.auths)
            self.assertEqual(self.sample(11)[tag.uid.hex()]["format"],
                             "unknown")
            self.assertEqual(len(tag.auths), count)

    def test_an_unknown_tag_is_read_once_not_at_every_sample(self):
        tag = Ntag(b"\x04\x01\x02\x03\x04\x05\x06", b"\xff" * 540)
        self.make([tag])
        self.assertEqual(self.sample()[tag.uid.hex()]["format"], "unknown")
        count = len(tag.reads)
        for _ in range(30):
            self.assertEqual(self.sample(1), {})
        self.assertEqual(len(tag.reads), count)

    def test_a_rewritten_tag_is_read_again_when_asked(self):
        tag = ntag("openspool_elegoo_grey")
        self.make([tag])
        self.sample()
        tag.memory = tag.memory[:16] + ntag(
            "spoolease_esun").memory[16:]
        self.assertEqual(self.sample(), {})
        self.tag_reader.retry_decodes()       # OAMS_RFID_SCAN, a new spool
        self.assertEqual(self.sample()[tag.uid.hex()]["format"], "spoolease")

    def test_a_failed_read_is_retried_after_10_seconds(self):
        tag = ntag("openspool_elegoo_grey")
        tag.naks = [None, 1]                  # NAK 1: a CRC error
        self.make([tag])
        self.assertEqual(self.sample(), {})
        self.assertEqual(self.sample(5), {})
        self.assertEqual(self.sample(6)[tag.uid.hex()]["format"], "openspool")

    def test_a_turning_bay_is_not_decoded(self):
        tag = ntag("openspool_elegoo_grey")
        self.make([tag])
        self.tag_reader.attr.bays[1].turning = True
        with mock.patch.object(self.tag_reader, "update_turning",
                               lambda now: None):
            self.assertEqual(self.sample(), {})
        self.assertEqual(tag.reads, [])

    def test_a_snapmaker_spool_that_turns_and_then_rests(self):
        # A tester's Snapmaker spool, 2026-12-23, with and without the secret
        # (a made-up one here: the vendor's is not ours to ship).
        secret, uid = b"s" * 26, bytes.fromhex("e0ea24e4")
        for known in (True, False):
            tag = classic("snapmaker_pla_yellow", uid, dict(enumerate(
                tag_formats._snapmaker_keys(secret, uid))))
            options = tag_formats.Options(
                snapmaker_secret=secret if known else None)
            self.make([tag], processor=bambu_processor(), options=options)
            published = lambda: self.tag_reader.cache.record(uid)

            # The spool turns: no decode, but no Bambu tag either.
            self.tag_reader.reader_at_rest = lambda reader: False
            seen = [self.sample().get(uid.hex(), {}).get("format")
                    for _ in range(3)]
            self.assertEqual(seen, ["bambu", "unknown", "unknown"])
            self.assertEqual(published()["format"], "unknown")

            # It stops with the tag at the reader.
            del self.tag_reader.reader_at_rest
            for _ in range(4):
                self.sample(11)
            if known:
                self.assertEqual(published()["format"], "snapmaker")
                decoded = published()["decoded"]
                self.assertEqual((decoded["manufacturer"],
                                  decoded["material"], decoded["color_argb"]),
                                 ("Snapmaker", "PLA", 0xFFF4C032))
            else:
                self.assertEqual(published()["format"], "unknown")

            # It turns on: the tag leaves and comes back; nothing changes.
            before = published()
            self.tag_reader.reader_at_rest = lambda reader: False
            for tags in ([], [tag], [], [tag]):
                self.chip.tags = tags
                tag.state = "IDLE"
                for _ in range(3):
                    self.sample(5)
                self.assertEqual(published(), before)

    def test_switched_off_or_absent_nothing_else_is_read(self):
        # An OpenAMS without src/tag_formats.py works as before it existed.
        for options, module in ((None, tag_formats), (True, None)):
            tags = [ntag("openspool_elegoo_grey"),
                    classic("qidi_petg_blue", b"\x3b\xbb\x4e\xf4",
                            {1: b"\xff" * 6})]
            with mock.patch.object(mfrc522, "tag_formats", module):
                self.make(tags, options=options)
                self.assertEqual(self.sample(), {})
                self.assertEqual((tags[0].reads, tags[1].auths), ([], []))
                self.make(tags, processor=bambu_processor(), options=options)
                self.assertEqual(self.sample(), {"3bbb4ef4": {
                    "format": "bambu", "bambu": None, "spoolman_id": None,
                    "openspool": None}})
                self.assertEqual(tags[0].reads, [])

    def test_the_bay_tag_carries_the_content_and_a_new_read_at(self):
        tag = ntag("tigertag_elegoo_grey")
        self.make([tag])
        self.tag_reader.reader_at_rest = lambda reader: False
        self.sample()
        self.sample()
        self.tag_reader.attr.bays[0].ready = True
        self.tag_reader.attr.assert_bay(0, [tag.uid.hex()], self.now)
        bare = self.tag_reader.attr.tag(0)
        self.assertEqual(bare["format"], "unknown")
        self.assertNotIn("decoded", bare)
        del self.tag_reader.reader_at_rest
        self.sample()
        full = self.tag_reader.attr.tag(0)
        self.assertEqual(full["format"], "tigertag")
        self.assertEqual(full["decoded"]["material"], "PLA")
        self.assertEqual(full["spool_key"], bare["spool_key"])
        self.assertGreater(full["read_at"], bare["read_at"])
        # Read again with the same content: no new read.
        self.tag_reader.retry_decodes()
        self.sample()
        self.assertEqual(self.tag_reader.attr.tag(0)["read_at"],
                         full["read_at"])


class CacheTests(unittest.TestCase):
    def test_a_cache_file_of_an_older_release_loads(self):
        old = {"04112233445566": {"format": "unknown", "bambu": None,
                                  "spoolman_id": None, "openspool": None},
               "11223344": {"format": "bambu", "bambu": {
                   "tray_uid": "ab" * 16, "type": "PLA"},
                   "spoolman_id": None, "openspool": None}}
        cache = oams_tags.TagCache()
        cache.load(json.loads(json.dumps(old)))
        self.assertEqual(cache.dump(), old)       # and is written as it was

    def test_the_content_survives_a_restart(self):
        record = tag_formats.decode_type2(
            bytes.fromhex(VECTORS["type2"]["anycubic_pla_red"]))
        cache = oams_tags.TagCache()
        self.assertTrue(cache.put("53c1263cb97300", record))
        again = oams_tags.TagCache()
        again.load(json.loads(json.dumps(cache.dump())))
        self.assertEqual(again.record("53c1263cb97300"), record)
        self.assertEqual(
            oams_tags._material_and_color(again.record("53c1263cb97300")),
            ("PLA", 0xFFC8102E))
        # A MIFARE tag "still to be decoded" does not undo it.
        self.assertFalse(again.put("53c1263cb97300",
                                   oams_tags.tag_record("bambu")))


if __name__ == "__main__":
    unittest.main()
