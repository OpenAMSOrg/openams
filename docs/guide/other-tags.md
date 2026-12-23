# Spool tags of other makers

OpenAMS reads the tags of several makers besides Bambu Lab, and the open tag
formats you can write yourself with a phone. What a tag says about its filament
is used like a Bambu tag's: OpenAMS finds the spool in Spoolman or creates it.

## Which units

| Unit | Tags it can use |
|---|---|
| An AMS with the **OpenAMS mainboard** and its `[mfrc522]` readers | Bambu Lab's and all the formats below |
| A **stock Bambu Lab AMS** (AMS 1, AMS 2 Pro, AMS HT) behind a Cortex Bridge | Bambu Lab's only |

On a stock AMS the readers belong to Bambu Lab's firmware. It decodes Bambu Lab
tags and nothing else, and it does not hand other tags on, so no OpenAMS update
can change this. A spool with another tag **shows as having no readable tag**
there. Set its filament by hand or link the spool in Spoolman.

## Formats

| Tag | Where it comes from | Needs |
|---|---|---|
| Spoolman link (`web+spoolman:s-12`) | Spool stations and phone apps; names the Spoolman spool directly | — |
| OpenTag3D | An open format, on some makers' spools | — |
| OpenSpool | An open format, written with a phone | — |
| TigerTag, TigerTag+ | TigerTag chips and makers that use them | — |
| SpoolEase | The SpoolEase scale | — |
| Anycubic, Elegoo | The makers' own spools | — |
| QIDI | QIDI's own spools | — |
| Creality | Creality's own spools (CFS) | Creality's two secrets |
| Snapmaker | Snapmaker's own spools | Snapmaker's secret |

A tag in none of these formats is a tag with only a number: put its UID in the
spool's `Card UIDs` field in Spoolman, and OpenAMS links that spool.

**OpenPrintTag cannot be read.** It is an ISO 15693 tag (NFC-V), and so are a
few others. The reader chip (MFRC522) speaks ISO 14443 type A only. Such a tag
shows as no tag at all.

## Settings

Nothing has to be set. These options go in the `[mfrc522 ...]` section:

| Option | Default | What it is |
|---|---|---|
| `other_tag_formats:` | `True` | `False` reads Bambu Lab tags only, as before |
| `creality_secret:` | — | The AES key Creality's sector key is made with, 32 hex characters |
| `creality_data_secret:` | — | The AES key Creality's data is scrambled with, 32 hex characters |
| `snapmaker_secret:` | — | The secret Snapmaker's sector keys are derived from, in hex |
| `tigertag_public_key:` | TigerTag's published key | The key TigerTag+ signatures are checked with. Another P-256 key (the base64 text of its PEM file, or hex) replaces it; `none` turns the check off |

OpenAMS ships none of the vendor secrets. Without one, that maker's tags stay
unknown and everything else works. A wrong value stops Klipper with
`<option> is not the vendor's value`; a typo is never silently ignored.
`[bambu_lab_tag_processor]` is not needed for any format on this page.

Klipper keeps the config it started with in `klippy.log`, these values
included. The Cortex Bridge support report removes them; if you send the log
itself to someone, take them out.

## What OpenAMS does with the tag

- **Only what the tag says.** Some makers write the material and colour and
  nothing else (QIDI, for one). OpenAMS then leaves the temperatures empty in
  Spoolman, and the printer's defaults for the material apply. A new spool
  starts at 1000 g when its tag gives no weight.
- **Vendor.** A new spool is filed under the maker the tag names, or `Generic`.
  A vendor Spoolman already has in another spelling ("eSun", "eSUN") is used.
  `tag_vendor` is for Bambu tags only.
- **No material, no new spool.** A tag that names no material only links a
  spool that already has its UID.
- **Two tags on one spool.** These makers' tags carry no number that both tags
  of a spool certainly share, so each tag counts by itself. When you turn the
  spool round, OpenAMS offers the spool it knows ("Same spool as #12?"). Accept
  it once, and both tags find that spool from then on.
- **A tag you use again.** Its UID still belongs to the old spool. Remove the
  UID from the old spool's `Card UIDs` first.
- **A tag you rewrote.** It is read again when you put the spool in, press
  **Re-read**, or restart Klipper.

## Credits

The layouts of the Anycubic, Creality, Elegoo, QIDI, SpoolEase and Snapmaker
tags come from [OpenRFID](https://github.com/suchmememanyskill/OpenRFID), so the
files that hold them (`src/tag_formats.py`, `src/tag_format_data.py` and the test dumps in
`test/data/tag_formats.json`) are under the GNU GPLv3.

## When a tag stays unknown

1. Check that the unit has an OpenAMS mainboard: see [Which units](#which-units).
2. Turn the spool by hand until its tag faces the reader, and run
   `OAMSM_RFID_READ OAMS=1 RFID_CARD=0` (the first two bays) or `RFID_CARD=1`
   (the last two). It prints the tag's UID and, for a tag it can read, `FORMAT=`
   and what was decoded. No UID means that the reader does not see the tag, or
   that it is an ISO 15693 tag.
3. For Creality and Snapmaker, check that the secrets are set.
4. A tag with a damaged checksum is unknown on purpose.

## Signed tags

A TigerTag+ tag carries TigerTag's signature over the tag's own UID and product
number. OpenAMS checks it and shows the result as `signature` in the output of
`OAMSM_RFID_READ` and in the bay's status: `valid`, or `invalid` for a copy on
another tag or for changed data. `unverified` is a signature OpenAMS does not
check: a Snapmaker tag's, or TigerTag's with `tigertag_public_key: none`. This
only informs you. A tag with an invalid signature is used like any other.
