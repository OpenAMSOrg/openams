# Spool tag formats other than Bambu Lab's: recognise and decode them.
#
# Copyright (C) 2026 JR Lomas <lomas.jr@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Layouts: OpenTag3D 2.x, TigerTag and OpenSpool from their public
# specifications. Anycubic, Creality, Elegoo, QIDI, SpoolEase and Snapmaker are
# based on OpenRFID, https://github.com/suchmememanyskill/OpenRFID, revision
# 302f63e, GPLv3. Copyright (C) the OpenRFID authors (that revision carries no
# copyright line of its own). OpenRFID's Anycubic part is adapted from
# ACE-RFID, https://github.com/DnG-Crafts/ACE-RFID.
#
# Pure standard library, no Klipper imports. [mfrc522] (src/mfrc522.py) hands
# in the reads; everything here works on bytes. This applies to a unit whose
# tags the host reads itself. A unit that decodes its own tags (a stock AMS)
# never shows the host a tag's memory, so nothing here can run for it.
#
# A tag is untrusted data. Whatever it holds, the result is a record (at
# worst "unknown"), never an exception; only a failed *read* raises, since
# that is worth another try. A value the tag does not carry is None: a number
# from a vendor's product table (a temperature for "PETG") is not on the tag,
# so it is not reported.
#
# The chip is ISO/IEC 14443-3 type A only: OpenPrintTag and every other
# ISO 15693 tag cannot be read on this hardware.

import base64
import binascii
import datetime
import hashlib
import hmac
import json
import os
import re
import sys
import urllib.parse

# install.sh links each module into klippy/extras when it runs, and an update
# is only a git pull: a module a later release added has no link of its own, so
# the package also looks for siblings in this file's checkout (install.md).
if __package__:
    _CHECKOUT = os.path.dirname(os.path.realpath(__file__))
    if _CHECKOUT not in sys.modules[__package__].__path__:
        sys.modules[__package__].__path__.append(_CHECKOUT)

try:                                  # deployed as a Klipper extras package
    from . import tag_format_data as tables
except ImportError:                   # imported standalone (src/ on sys.path)
    import tag_format_data as tables

#: The C2 §4.6 ``format`` values this module can return, with the tag each is
#: found on.
TYPE2_FORMATS = ("spoolman_link", "openspool", "opentag3d", "tigertag",
                 "spoolease", "anycubic", "elegoo")
CLASSIC_FORMATS = ("creality", "qidi", "snapmaker")

#: Every key of the ``decoded`` object, in order (C2 §4.6).
DECODED_KEYS = (
    "manufacturer", "material", "name", "color_name", "color_argb",
    "colors_argb", "nozzle_temp_c", "nozzle_min_c", "nozzle_max_c",
    "bed_temp_c", "bed_min_c", "bed_max_c", "weight_g", "diameter_mm",
    "drying_temp_c", "drying_time_h", "length_m", "sku", "serial",
    "production", "signature")

_MAX_TEXT = 64
_MAX_COLORS = 5
#: The largest Type 2 user memory read (NTAG216), and what is assumed of a tag
#: with no usable capability container (an NTAG213, pages 4 to 39).
_MAX_USER = 888
_DEFAULT_USER = 144
#: Record payloads longer than this are not one of ours and are not read.
_MAX_PAYLOAD = 700


# ------------------------------------------------------------------- values

def _text(value, limit=_MAX_TEXT):
    """A tag's text as one clean line, or None. Control characters go: this
    text reaches Spoolman, and from there a G-code argument."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).split(b"\x00")[0].decode("utf-8", "replace")
    if not isinstance(value, str):
        return None
    value = "".join(ch if ch.isprintable() and ch != "\ufffd" else " "
                    for ch in value)
    return " ".join(value.split())[:limit].strip() or None


def _material(value):
    """A material's name as slicers and Spoolman write it: "pla" is PLA."""
    text = _text(value)
    return text.upper() if text else None


def _number(value, low, high):
    """``value`` as an int in [low, high], else None. Text is accepted (the
    JSON and URL formats write numbers as text)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = int(round(float(value)))
    except (ValueError, OverflowError):
        return None
    return number if low <= number <= high else None


def _temp(value):
    return _number(value, 1, 600)


def _weight(value):
    return _number(value, 1, 100000)


def _hours(value):
    return _number(value, 1, 1000)


def _length(value):
    return _number(value, 1, 100000)


def _diameter(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = round(float(value), 3)
    except (ValueError, OverflowError):
        return None
    return number if 1.0 <= number <= 5.0 else None


def _hex_color(value):
    """"RRGGBB" or "RRGGBBAA" (a leading # allowed) as 0xAARRGGBB, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip().lstrip("#")
    if not re.match(r"^(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$", text):
        return None
    alpha = int(text[6:8], 16) if len(text) == 8 else 0xFF
    return (alpha << 24) | int(text[:6], 16)


def _rgba(raw):
    """Four bytes R, G, B, A as 0xAARRGGBB; None when all are zero (unset)."""
    if len(raw) < 4 or not any(raw[:4]):
        return None
    return (raw[3] << 24) | (raw[0] << 16) | (raw[1] << 8) | raw[2]


def _date(year, month, day):
    try:
        return datetime.date(year, month, day).isoformat()
    except (ValueError, OverflowError):
        return None


def _be(data, offset, size=2):
    return int.from_bytes(data[offset:offset + size], "big")


def _le(data, offset, size=2):
    return int.from_bytes(data[offset:offset + size], "little")


def _decoded(colors=(), **values):
    """The normalised object: every key, None where the tag says nothing."""
    colors = [c for c in colors if c is not None][:_MAX_COLORS]
    result = dict.fromkeys(DECODED_KEYS)
    result.update(values)
    result["colors_argb"] = colors
    result["color_argb"] = colors[0] if colors else None
    for low, high in (("nozzle_min_c", "nozzle_max_c"),
                      ("bed_min_c", "bed_max_c")):
        if (result[low] is not None and result[high] is not None
                and result[low] > result[high]):
            result[low] = result[high] = None    # a range the tag got wrong
    return result


def _record(fmt, decoded=None, spoolman_id=None, openspool=None):
    """One tag's content, as src/oams_tags.py's cache keeps it."""
    record = {"format": fmt, "bambu": None, "spoolman_id": spoolman_id,
              "openspool": openspool}
    if decoded is not None:
        record["decoded"] = decoded
    return record


def unknown():
    return _record("unknown")


# ------------------------------------------------------------------ options

# SHA-256 of each vendor secret, as openams-ui publishes them. The secrets
# themselves are the user's to supply; without one its format is not tried.
_SECRET_HASHES = {
    "creality_secret":
        "e544d94feb16159bbd7bc227df1e283eca1f38f2bb2015dfcc6161b74473b5c2",
    "creality_data_secret":
        "acec2106007458579ba522b25610b2cf509ae59d7879cb975f65c45228e5c9a1",
    "snapmaker_secret":
        "19aee31a8bcadb0becc08bbaa9197ab403f9c7a2097197d127a2ab7010a7867a",
}


_DEFAULT = object()

#: TigerTag's public key, which its TigerTag+ signatures are checked with
#: (ECDSA P-256, the base64 text of the PEM file). Published for this use in
#: https://github.com/TigerTag-Project/TigerTag-RFID-Guide, database/
#: id_version.json, "public_key", the same for every version listed there on
#: 2026-12-22.
TIGERTAG_PUBLIC_KEY = (
    "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEwtX8JRYMoAXTbkU7EXJYKX7g4Mf0"
    "Z3WUuuGzlfyiEiS5UseXT6l1t1ZbMgzsg5IVA0TB7+/w6eyTlgnz/HXONw==")


class Options(object):
    """What the user configured. Never logged: it holds vendor secrets.
    ``tigertag_public_key`` is a point (parse_public_key), None: TigerTag's
    signatures are not checked."""

    __slots__ = ("creality_secret", "creality_data_secret",
                 "snapmaker_secret", "tigertag_public_key")

    def __init__(self, creality_secret=None, creality_data_secret=None,
                 snapmaker_secret=None, tigertag_public_key=_DEFAULT):
        self.creality_secret = creality_secret
        self.creality_data_secret = creality_data_secret
        self.snapmaker_secret = snapmaker_secret
        if tigertag_public_key is _DEFAULT:
            tigertag_public_key = parse_public_key(TIGERTAG_PUBLIC_KEY)
        self.tigertag_public_key = tigertag_public_key


def options_from_config(config):
    """The options of one ``[mfrc522]`` section, or None when
    ``other_tag_formats`` is off. A secret that is not the vendor's (its
    SHA-256 differs) is a config error that does not repeat it."""
    if not config.getboolean("other_tag_formats", True):
        return None
    options = Options()
    for name, digest in _SECRET_HASHES.items():
        text = config.get(name, None)
        if not text:
            continue
        try:
            secret = bytes.fromhex(re.sub(r"[\s:,]", "", text))
        except ValueError:
            raise config.error("%s must be hexadecimal bytes" % name)
        if hashlib.sha256(secret).hexdigest() != digest:
            raise config.error("%s is not the vendor's value" % name)
        setattr(options, name, secret)
    text = (config.get("tigertag_public_key", None) or "").strip()
    if text.lower() == "none":
        options.tigertag_public_key = None
    elif text:
        try:
            options.tigertag_public_key = parse_public_key(text)
        except ValueError as exc:
            raise config.error("tigertag_public_key: %s" % exc)
    return options


# ------------------------------------------------------------------ AES-128

# Creality derives its sector key and scrambles its data with AES-128-ECB, and
# Python's standard library has no AES. A few blocks per tag: speed is no
# concern.

def _aes_tables():
    sbox = [0] * 256
    p = q = 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        for shift in (1, 2, 4):
            q ^= (q << shift) & 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q
        for shift in (1, 2, 3, 4):
            x ^= ((q << shift) | (q >> (8 - shift))) & 0xFF
        sbox[p] = x ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    inverse = [0] * 256
    for index, value in enumerate(sbox):
        inverse[value] = index
    return sbox, inverse


_SBOX, _INV_SBOX = _aes_tables()


def _gmul(a, b):
    result = 0
    while b:
        if b & 1:
            result ^= a
        a = ((a << 1) ^ (0x11B if a & 0x80 else 0)) & 0xFF
        b >>= 1
    return result


def _aes_round_keys(key):
    if len(key) != 16:
        raise ValueError("an AES-128 key has 16 bytes")
    words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        word = list(words[-1])
        if i % 4 == 0:
            word = [_SBOX[b] for b in word[1:] + word[:1]]
            word[0] ^= rcon
            rcon = _gmul(rcon, 2)
        words.append([a ^ b for a, b in zip(words[i - 4], word)])
    return [sum(words[i:i + 4], []) for i in range(0, 44, 4)]


def _mix(state, factors):
    out = []
    for col in range(0, 16, 4):
        column = state[col:col + 4]
        for row in range(4):
            value = 0
            for k in range(4):
                value ^= _gmul(column[k], factors[(k - row) % 4])
            out.append(value)
    return out


def aes128_encrypt(key, data):
    """AES-128-ECB, no padding."""
    keys = _aes_round_keys(key)
    out = bytearray()
    for start in range(0, len(data), 16):
        state = [a ^ b for a, b in zip(data[start:start + 16], keys[0])]
        for number in range(1, 11):
            state = [_SBOX[state[(i + 4 * (i % 4)) % 16]] for i in range(16)]
            if number < 10:
                state = _mix(state, (2, 3, 1, 1))
            state = [a ^ b for a, b in zip(state, keys[number])]
        out += bytes(state)
    return bytes(out)


def aes128_decrypt(key, data):
    keys = _aes_round_keys(key)
    out = bytearray()
    for start in range(0, len(data), 16):
        state = [a ^ b for a, b in zip(data[start:start + 16], keys[10])]
        for number in range(9, -1, -1):
            state = [_INV_SBOX[state[(i - 4 * (i % 4)) % 16]]
                     for i in range(16)]
            state = [a ^ b for a, b in zip(state, keys[number])]
            if number:
                state = _mix(state, (14, 11, 13, 9))
        out += bytes(state)
    return bytes(out)


# ------------------------------------------------------- ECDSA P-256 verify

_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
      0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _double(point):
    x, y, z = point
    if not y or not z:
        return (0, 1, 0)
    delta, gamma = z * z % _P, y * y % _P
    beta = x * gamma % _P
    alpha = 3 * (x - delta) * (x + delta) % _P
    x3 = (alpha * alpha - 8 * beta) % _P
    return (x3, (alpha * (4 * beta - x3) - 8 * gamma * gamma) % _P,
            ((y + z) * (y + z) - gamma - delta) % _P)


def _add(first, second):
    if not first[2]:
        return second
    if not second[2]:
        return first
    x1, y1, z1 = first
    x2, y2, z2 = second
    zz1, zz2 = z1 * z1 % _P, z2 * z2 % _P
    u1, u2 = x1 * zz2 % _P, x2 * zz1 % _P
    s1, s2 = y1 * z2 * zz2 % _P, y2 * z1 * zz1 % _P
    if u1 == u2:
        return _double(first) if s1 == s2 else (0, 1, 0)
    h, r = (u2 - u1) % _P, (s2 - s1) % _P
    hh = h * h % _P
    hhh, v = h * hh % _P, u1 * hh % _P
    x3 = (r * r - hhh - 2 * v) % _P
    return (x3, (r * (v - x3) - s1 * hhh) % _P, h * z1 * z2 % _P)


def _on_curve(point):
    x, y = point
    return (0 <= x < _P and 0 <= y < _P
            and (y * y - (x * x * x - 3 * x + _B)) % _P == 0)


def parse_public_key(text):
    """A P-256 public key: 04 + X + Y in hexadecimal, or the base64 body of
    its PEM file. Raises ValueError."""
    text = re.sub(r"-----[^-]*-----|\s", "", text)
    if re.match(r"^(?:[0-9a-fA-F]{2})+$", text):
        raw = bytes.fromhex(text)
    else:
        try:
            raw = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("neither hexadecimal nor base64")
    raw = raw[-65:]
    if len(raw) != 65 or raw[0] != 4:
        raise ValueError("not an uncompressed P-256 public key")
    point = (int.from_bytes(raw[1:33], "big"), int.from_bytes(raw[33:], "big"))
    if not _on_curve(point):
        raise ValueError("not a point of the P-256 curve")
    return point


def ecdsa_p256_verify(public_key, message, r, s):
    """Whether (r, s) signs SHA-256(message) under ``public_key``."""
    if not (0 < r < _N and 0 < s < _N) or not _on_curve(public_key):
        return False
    digest = int.from_bytes(hashlib.sha256(message).digest(), "big")
    inverse = pow(s, _N - 2, _N)
    u1, u2 = digest * inverse % _N, r * inverse % _N
    base, key = _G + (1,), tuple(public_key) + (1,)
    both, point = _add(base, key), (0, 1, 0)
    for bit in range(255, -1, -1):
        point = _double(point)
        pick = ((u1 >> bit) & 1) | (((u2 >> bit) & 1) << 1)
        if pick:
            point = _add(point, (base, key, both)[pick - 1])
    if not point[2]:
        return False
    zinv = pow(point[2], _P - 2, _P)
    return point[0] * zinv * zinv % _P % _N == r


# ------------------------------------------------------------ Type 2 memory

class Type2Memory(object):
    """The memory of a Type 2 tag from page 0, fetched when it is needed.

    ``fetch(page)`` returns the 16 bytes from ``page`` on, or None when the
    tag has no such page. It raises when the read failed; that failure is
    kept in ``failure``, so a decoder's own mistakes on bad data are told
    apart from it."""

    def __init__(self, fetch):
        self._fetch = fetch
        self._chunks = {}
        self.failure = None
        self.end = 16 + _DEFAULT_USER
        header = self.read(0, 16)
        # NFC Forum Type 2: magic E1, mapping version 1.x, size byte x 8.
        self.ndef = (len(header) == 16 and header[12] == 0xE1
                     and header[13] & 0xF0 == 0x10 and header[14] != 0)
        if self.ndef:
            self.end = 16 + min(header[14] * 8, _MAX_USER)

    def read(self, offset, length):
        """``length`` bytes from ``offset``; fewer at the memory's end. A
        READ past the last page wraps to page 0, so none starts beyond the
        size the tag declares."""
        stop = min(offset + length, self.end)
        out = bytearray()
        for chunk in range(offset // 16, (stop + 15) // 16):
            if chunk not in self._chunks:
                try:
                    data = self._fetch(chunk * 4)
                except Exception as exc:
                    self.failure = exc
                    raise
                self._chunks[chunk] = None if data is None else bytes(data)
            data = self._chunks[chunk]
            if data is None:
                break
            out += data
        start = offset % 16
        return bytes(out[start:start + max(0, stop - offset)])


# NFC Forum Type 2 Tag: the TLV blocks of the user memory.
_NULL_TLV, _NDEF_TLV, _TERMINATOR_TLV = 0x00, 0x03, 0xFE


def _ndef_payloads(memory):
    """``[(tnf, type, payload)]`` of the tag's first NDEF message, reading a
    record's payload only when its type is one of ours. None when the message
    is malformed, [] when there is none."""
    if not memory.ndef:
        return []
    pos = 16
    while True:
        head = memory.read(pos, 4)
        if not head or head[0] == _TERMINATOR_TLV:
            return []
        if head[0] == _NULL_TLV:
            pos += 1
            continue
        if len(head) < 2:
            return None
        if head[1] == 0xFF:
            if len(head) < 4:
                return None
            length, start = _be(head, 2), pos + 4
        else:
            length, start = head[1], pos + 2
        if start + length > memory.end:
            return None
        if head[0] == _NDEF_TLV:
            break
        pos = start + length
    pos, stop, records = start, start + length, []
    while pos < stop:
        head = memory.read(pos, min(7, stop - pos))
        if len(head) < 3:
            return None
        flags, type_len, size = head[0], head[1], 3
        if flags & 0x10:                              # short record
            payload_len = head[2]
        else:
            if len(head) < 6:
                return None
            payload_len, size = _be(head, 2, 4), 6
        id_len = 0
        if flags & 0x08:
            if len(head) <= size:
                return None
            id_len, size = head[size], size + 1
        body = pos + size + type_len + id_len
        if body + payload_len > stop:
            return None
        kind = memory.read(pos + size, type_len)
        if ((flags & 0x07, kind) in _RECORD_TYPES
                and payload_len <= _MAX_PAYLOAD):
            payload = memory.read(body, payload_len)
            if len(payload) != payload_len:
                return None
            records.append((flags & 0x07, kind, payload))
        pos = body + payload_len
        if flags & 0x40:
            break
    return records


_URI = (0x01, b"U")
_TEXT = (0x01, b"T")
_JSON = (0x02, b"application/json")
_OPENTAG3D = (0x02, b"application/opentag3d")
_RECORD_TYPES = (_URI, _TEXT, _JSON, _OPENTAG3D)


#: The first byte of a URI record (NFC Forum URI Record Type Definition).
_URI_PREFIXES = {0x01: "http://www.", 0x02: "https://www.",
                 0x03: "http://", 0x04: "https://"}
#: The OpenSpool fields the ``openspool`` object has (C2 §4.6).
_OPENSPOOL_FIELDS = ("protocol", "version", "type", "color_hex", "brand",
                     "min_temp", "max_temp")


def _uri_record(payload):
    """The address of an NDEF URI record, or None if it is not text."""
    if not payload:
        return None
    try:
        text = payload[1:].decode("utf-8")
    except UnicodeDecodeError:
        return None
    return _URI_PREFIXES.get(payload[0], "") + text


def _text_record(payload):
    """The text of an NDEF text record (UTF-8 only), or None."""
    if not payload or payload[0] & 0x80:
        return None
    try:
        return payload[1 + (payload[0] & 0x3F):].decode("utf-8")
    except UnicodeDecodeError:
        return None


def _decode_ndef(memory):
    records = _ndef_payloads(memory)
    found = {}
    for tnf, kind, payload in records or ():
        record = None
        if (tnf, kind) == _URI:
            uri = _uri_record(payload)
            record = _spoolman_link(uri) or _spoolease(uri)
        elif (tnf, kind) == _TEXT:
            text = _text_record(payload)
            record = (_spoolman_link(text) or _spoolease(text)
                      or _openspool((text or "").encode("utf-8")))
        elif (tnf, kind) == _JSON:
            record = _openspool(payload)
        elif (tnf, kind) == _OPENTAG3D:
            record = _opentag3d(payload)
        if record is not None:
            found.setdefault(record["format"], record)
    # An explicit Spoolman id is the user's own statement: it wins.
    for fmt in ("spoolman_link", "opentag3d", "openspool", "spoolease"):
        if fmt in found:
            return found[fmt]
    return None


def _spoolman_link(uri):
    """``web+spoolman:s-<id>``, or a Spoolman page's address
    ``http(s)://<host>/…spool/show/<id>``."""
    match = re.match(r"^(?:web\+spoolman:s-|https?://[^\s?#]*/spool/show/)"
                     r"([0-9]{1,9})/?$", (uri or "").strip(), re.I | re.A)
    if match is None or int(match.group(1)) == 0:
        return None
    return _record("spoolman_link", spoolman_id=int(match.group(1)))


def _openspool(payload):
    try:
        fields = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(fields, dict) or fields.get("protocol") != "openspool":
        return None
    colors = [_hex_color(fields.get("color_hex"))]
    more = fields.get("additional_color_hexes")
    if isinstance(more, str):
        more = more.split(",")
    if isinstance(more, list) and colors[0] is not None:
        colors += [_hex_color(item) for item in more[:_MAX_COLORS]]
    material = _material(fields.get("type"))
    variant = _text(fields.get("subtype"))
    return _record("openspool", _decoded(
        colors, manufacturer=_text(fields.get("brand")), material=material,
        name=_name(material, variant),
        nozzle_min_c=_temp(fields.get("min_temp")),
        nozzle_max_c=_temp(fields.get("max_temp")),
        bed_min_c=_temp(fields.get("bed_min_temp")),
        bed_max_c=_temp(fields.get("bed_max_temp")),
        weight_g=_weight(fields.get("weight")),
        diameter_mm=_diameter(fields.get("diameter")),
    ), openspool=dict((key, _plain(fields[key]))
                      for key in _OPENSPOOL_FIELDS if key in fields))


def _plain(value):
    """An OpenSpool value as the tag has it, if it is a clean text or an
    ordinary number, else None: it goes out in the status as it is, where a
    NaN or a nested object would trip a client."""
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, (int, float)) and abs(value) < 1e9:
        return value
    return None


def _name(material, *variants):
    """"PLA" and "Silk" as "PLA Silk"; None when there is no variant (the
    material alone says it all)."""
    words = [v for v in variants if v]
    if not words:
        return None
    return _text(" ".join(([material] if material else []) + words))


def _spoolease(uri):
    """https://tag.spoolease.io/S1?…, the tag as a URL."""
    try:
        parts = urllib.parse.urlsplit((uri or "").strip())
        if (parts.scheme.lower() not in ("http", "https")
                or (parts.hostname or "").lower() != "tag.spoolease.io"
                or parts.path.strip("/").upper() != "S1"):
            return None
        query = dict(urllib.parse.parse_qsl(parts.query, max_num_fields=40))
    except ValueError:
        return None
    material = _material(query.get("M"))
    return _record("spoolease", _decoded(
        [_hex_color(c) for c in query.get("CC", "").split(";")[:_MAX_COLORS]],
        manufacturer=_text(query.get("B")), material=material,
        name=_name(material, _text(query.get("MS"))),
        color_name=_text(query.get("CN")),
        nozzle_min_c=_temp(query.get("NN")),
        nozzle_max_c=_temp(query.get("NX")),
        weight_g=_weight(query.get("WL"))))


def _opentag3d(payload):
    """OpenTag3D 2.x, big-endian; bytes missing at the end read as zero."""
    if len(payload) < 2 or _be(payload, 0) // 1000 != 2:
        return None
    data = payload[:0xE0].ljust(0xE0, b"\x00")
    material = _material(data[0x02:0x07])
    barcode = _be(data, 0x7C, 6)
    return _record("opentag3d", _decoded(
        [_rgba(data[at:at + 4]) for at in (0x3C, 0x40, 0x44, 0x48)],
        manufacturer=_text(data[0x0C:0x1C]), material=material,
        name=_name(material, _text(data[0x07:0x0C])),
        color_name=_text(data[0x1C:0x3C]),
        nozzle_temp_c=_temp(data[0x90] * 5),
        nozzle_min_c=_temp(data[0x91] * 5),
        nozzle_max_c=_temp(data[0x92] * 5),
        bed_temp_c=_temp(data[0x94] * 5), bed_min_c=_temp(data[0x95] * 5),
        bed_max_c=_temp(data[0x96] * 5),
        weight_g=_weight(_be(data, 0x9E)),
        diameter_mm=_diameter(_be(data, 0x8C) / 1000.0),
        drying_temp_c=_temp(data[0x9A] * 5), drying_time_h=_hours(data[0x9B]),
        length_m=_length(_be(data, 0xA2)),
        sku=_text(data[0x6C:0x7C]) or (str(barcode) if barcode else None),
        serial=_text(data[0x4C:0x6C]),
        production=_date(_be(data, 0x84), data[0x86], data[0x87])))


# ------------------------------------------------- Type 2, raw page layouts

_TIGERTAG_IDS = (0x5BF59264, 0xBC0FCB97)     # TigerTag, TigerTag+
_TIGERTAG_FILAMENT = 0x8E
_TIGERTAG_EPOCH = datetime.datetime(2000, 1, 1)
_TIGERTAG_GRAMS = {10: 0.001, 21: 1, 35: 1000}
_TIGERTAG_DIAMETERS = {56: 1.75, 221: 2.85}


def _tigertag(memory, uid, options):
    """TigerTag, big-endian, pages 4 to 23, and its signature in 24 to 39."""
    head = memory.read(16, 4)
    if len(head) < 4 or _be(head, 0, 4) not in _TIGERTAG_IDS:
        return None
    data = memory.read(16, 144)
    if len(data) < 80 or data[12] != _TIGERTAG_FILAMENT:
        return unknown()                      # resin, or cut short
    material, name = tables.TIGERTAG_MATERIALS.get(_be(data, 8), (None, None))
    aspects = [tables.TIGERTAG_ASPECTS[i] for i in (data[10], data[11])
               if i in tables.TIGERTAG_ASPECTS]
    words = [label for label, _ in aspects
             if name is None or label.lower() not in name.lower()]
    name = _name(name, *words) or (name if name != material else None)
    count = max([n for _, n in aspects] or [1])
    colors = [_rgba(data[16:20])]
    for at in (36, 40)[:max(0, count - 1)]:
        colors.append(0xFF000000 | _be(data, at, 3))
    grams = _TIGERTAG_GRAMS.get(data[23])
    stamp = _be(data, 32, 4)
    production = None
    if stamp:
        production = (_TIGERTAG_EPOCH + datetime.timedelta(
            seconds=stamp)).date().isoformat()
    return _record("tigertag", _decoded(
        colors, manufacturer=tables.TIGERTAG_BRANDS.get(_be(data, 14)),
        material=material, name=name,
        nozzle_min_c=_temp(_be(data, 24)), nozzle_max_c=_temp(_be(data, 26)),
        bed_min_c=_temp(data[30]), bed_max_c=_temp(data[31]),
        weight_g=_weight(_be(data, 20, 3) * grams) if grams else None,
        diameter_mm=_TIGERTAG_DIAMETERS.get(data[13]),
        drying_temp_c=_temp(data[28]), drying_time_h=_hours(data[29]),
        production=production,
        signature=_tigertag_signature(data, uid, options)))


def _tigertag_signature(data, uid, options):
    """None (the tag has no signature), "valid", "invalid" (not TigerTag's,
    or not for this tag: a copy), or "unverified": signed, but not checked.
    Shown, nothing more: the tag is used all the same."""
    raw = data[80:144]
    if not any(raw):
        return None
    key = options.tigertag_public_key
    if key is None:
        return "unverified"
    if len(raw) != 64 or uid is None or len(uid) != 7:
        return "invalid"
    ok = ecdsa_p256_verify(key, bytes(uid) + data[0:8], _be(raw, 0, 32),
                           _be(raw, 32, 32))
    return "valid" if ok else "invalid"


def _anycubic(memory):
    """Anycubic, little-endian, pages 4 to 31; not NDEF."""
    if memory.read(16, 4) != b"\x7b\x00\x65\x00":
        return None
    data = memory.read(0, 128)
    if len(data) < 128:
        return unknown()
    brand = _text(data[40:60])
    name = _text(data[60:76])
    material = name.rstrip("+ ").upper() or None if name else None
    alpha, blue, green, red = data[80:84]
    return _record("anycubic", _decoded(
        [_rgba((red, green, blue, alpha))],
        manufacturer="Anycubic" if brand == "AC" else brand,
        material=material, name=name if name != material else None,
        nozzle_min_c=_temp(_le(data, 96)), nozzle_max_c=_temp(_le(data, 98)),
        bed_min_c=_temp(_le(data, 116)), bed_max_c=_temp(_le(data, 118)),
        diameter_mm=_diameter(_le(data, 120) / 100.0),
        length_m=_length(_le(data, 122)), weight_g=_weight(_le(data, 124)),
        sku=_text(data[20:40])))


def _elegoo(memory):
    """Elegoo, big-endian, pages 16 to 23, next to an NDEF web address."""
    if memory.read(64, 5) != b"\x36\xee\xee\xee\xee":
        return None
    data = memory.read(64, 32)
    if len(data) < 32:
        return unknown()
    # The material as text: each byte's *hex digits* are a decimal character
    # code (80 76 65 is "PLA").
    try:
        text = "".join(chr(int("%02x" % b)) for b in data[8:12] if b)
    except ValueError:
        text = ""
    text = _text(text) or ""
    family, variants = tables.ELEGOO_MATERIALS.get(data[12], (None, {}))
    material = name = None
    if family is not None and (not text or text == family):
        material, name = variants.get(data[13], (family, None))
    elif text:
        material = text           # a family this table does not know yet
    return _record("elegoo", _decoded(
        [_rgba(data[16:20])], manufacturer="Elegoo", material=material,
        name=name if name != material else None,
        nozzle_min_c=_temp(_be(data, 20)), nozzle_max_c=_temp(_be(data, 22)),
        diameter_mm=_diameter(_be(data, 28) / 100.0),
        weight_g=_weight(_be(data, 30))))


def decode_type2(fetch, uid=None, options=None):
    """The record of a Type 2 tag (SAK 0x00). ``fetch`` is a page reader (see
    Type2Memory) or the whole memory as bytes. Raises only what ``fetch``
    raised."""
    options = options or Options()
    if isinstance(fetch, (bytes, bytearray)):
        image = bytes(fetch)

        def fetch(page):
            return image[page * 4:page * 4 + 16] or None
    memory = None
    try:
        memory = Type2Memory(fetch)
        return (_tigertag(memory, uid, options) or _anycubic(memory)
                or _decode_ndef(memory) or _elegoo(memory) or unknown())
    except Exception:
        if memory is None or memory.failure is not None:
            raise                              # the read, not the data
        return unknown()


# ----------------------------------------------------------- MIFARE Classic

#: The keys QIDI's tags use, which openams-ui publishes.
QIDI_KEYS = (b"\xff" * 6, bytes.fromhex("d3f7d3f7d3f7"))


def _creality_key(secret, uid):
    return aes128_encrypt(secret, bytes(uid[:4]) * 4)[:6]


def _snapmaker_keys(secret, uid):
    salt = secret[:25]
    if salt.endswith(b"\x00"):
        salt = salt[:-1]
    prk = hmac.new(salt, bytes(uid[:4]), hashlib.sha256).digest()
    return [hmac.new(prk, b"key_a_%d\x01" % sector, hashlib.sha256)
            .digest()[:6] for sector in range(3)]


def decode_creality(data, options):
    """Sector 1's 48 data bytes: ASCII, plain or AES-128-ECB. None when they
    are not Creality's, or the data secret they need is not configured."""
    if len(data) != 48:
        return None
    if not (data[3] == 0x32 and data[17] in b"0#"):
        if options.creality_data_secret is None:
            return None
        data = aes128_decrypt(options.creality_data_secret, data)
    match = re.match(
        rb"^[ -~]{3}([0-9]{2})([0-9A-Fa-f])([0-9]{2})[ -~]{4}([0-9]{5})[0#]"
        rb"([0-9A-Fa-f]{6})([0-9]{4})([ -~]{6})[ -~]{14}$", data)
    if match is None:
        return None
    year, month, day, code, color, length, serial = [
        part.decode("ascii") for part in match.groups()]
    material, name = tables.CREALITY_MATERIALS.get(code, (None, None))
    return _record("creality", _decoded(
        [_hex_color(color)], manufacturer="Creality", material=material,
        name=name if name != material else None, length_m=_length(length),
        sku=code, serial=_text(serial),
        # A genuine tag has been seen with month 0: no date then.
        production=_date(2000 + int(year), int(month, 16), int(day))))


def decode_qidi(data):
    """Block 4 (and 5, 6): three codes, then zeros. None when it is not
    QIDI's; the layout has no magic, so every code must be a known one."""
    if (len(data) != 48 or data[2] not in (0, 1) or any(data[3:])
            or data[0] not in tables.QIDI_MATERIALS
            or data[1] not in tables.QIDI_COLORS):
        return None
    material, name = tables.QIDI_MATERIALS[data[0]]
    return _record("qidi", _decoded(
        [0xFF000000 | tables.QIDI_COLORS[data[1]]],
        manufacturer="QIDI" if data[2] == 1 else None, material=material,
        name=name if name != material else None))


def decode_snapmaker(data):
    """Sectors 0 to 2 (192 bytes), little-endian. None when they are not
    Snapmaker's. The tag also carries an RSA-2048 signature over sectors 0 to
    9; no key for it is published by openams-ui, so it stays unverified."""
    if len(data) != 192:
        return None
    vendor = _text(data[16:32])
    code, count = _le(data, 66), data[72]
    if vendor is None or code == 0 or not 1 <= count <= 5:
        return None
    material = tables.SNAPMAKER_MATERIALS.get(code)
    alpha = 0xFF - data[73]
    date = re.match(rb"^([0-9]{4})([0-9]{2})([0-9]{2})", data[160:168])
    sku = _le(data, 96, 4)
    return _record("snapmaker", _decoded(
        [(alpha << 24) | _be(data, 80 + 3 * i, 3) for i in range(count)],
        manufacturer=vendor, material=material,
        name=_name(material, tables.SNAPMAKER_VARIANTS.get(_le(data, 68))),
        nozzle_min_c=_temp(_le(data, 150)), nozzle_max_c=_temp(_le(data, 148)),
        bed_temp_c=_temp(_le(data, 154)),
        weight_g=_weight(_le(data, 130)),
        diameter_mm=_diameter(_le(data, 128) / 100.0),
        length_m=_length(_le(data, 132)),
        drying_temp_c=_temp(_le(data, 144)),
        drying_time_h=_hours(_le(data, 146)), sku=str(sku) if sku else None,
        production=_date(*map(int, date.groups())) if date else None,
        signature="unverified"))


def decode_classic(read_sector, uid, options=None):
    """The record of a MIFARE Classic tag that is not Bambu's.

    ``read_sector(blocks, key)`` returns the blocks' bytes, or None when the
    tag refused the key; it raises when the read failed, and only that is
    raised here. A format whose secret is not configured is not tried."""
    options = options or Options()
    attempts = []
    if options.creality_secret is not None:
        attempts.append(_read_creality)
    if options.snapmaker_secret is not None:
        attempts.append(_read_snapmaker)
    attempts.append(_read_qidi)
    for attempt in attempts:
        data, decode = attempt(read_sector, uid, options)
        if data is None:
            continue
        try:
            record = decode(data)
        except Exception:
            record = None                      # bad data, not a bad read
        if record is not None:
            return record
    return unknown()


def _read_creality(read_sector, uid, options):
    return (read_sector((4, 5, 6),
                        _creality_key(options.creality_secret, uid)),
            lambda data: decode_creality(data, options))


def _read_snapmaker(read_sector, uid, options):
    keys, data = _snapmaker_keys(options.snapmaker_secret, uid), b""
    for sector, key in enumerate(keys):
        first = sector * 4
        # Block 0 is the maker's; every sector's last block holds its keys.
        blocks = (1, 2) if sector == 0 else (first, first + 1, first + 2)
        part = read_sector(blocks, key)
        if part is None:
            return None, None
        data += (b"\x00" * 16 if sector == 0 else b"") + part + b"\x00" * 16
    return data, decode_snapmaker


def _read_qidi(read_sector, uid, options):
    for key in QIDI_KEYS:
        data = read_sector((4, 5, 6), key)
        if data is not None:
            return data, decode_qidi
    return None, None
