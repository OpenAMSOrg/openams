# C4 — Spool linking (Moonraker component ↔ host ↔ Spoolman)

**Version: v1 (2026-09-28).** The host bay↔spool link (H3) and the
Moonraker `openams_spoolman` component (H4/S1–S3) are implemented and
tested end to end. **Two tags, one spool (2026-11-09):** the resolution
order of §4.2, the spool key of §4.3, location and the active spool on a
move or flip (§4.4), the migration of existing spools (§4.5) and the
duplicates report and merge routes (§9.2), additive.

Status: v1, review resolutions applied.
The evidence is the design (`ARCHITECTURE.md` §4, §5 C4, §6.3-6.4, §7.4; the
linking policy; decisions D2, D3, D5, D6) and the prior art the component is
ported from:

- `afc:` is an AFC_RFID checkout (`AFC_RFID.py`, `AFC_U1_rfid.py`,
  from jimmyjon711/AFC-Klipper-Add-On@bring_in_openams, GPLv3);
- `moonraker:` is `~/moonraker/moonraker/components/spoolman.py`.

Companions: `C2_status.md` (the host fields this reads and the component's inputs),
`C3_commands.md` (the host commands this sends),
`schemas/openams_spoolman_status_v1.schema.json`, `examples/c4/*.json`,
`docs/contracts/tools/gen_examples.py` (generates the examples; owned here).

## 1. Roles

| Party | Owns | Never |
|---|---|---|
| **Host** (`oams_manager`) | the bay ↔ spool link and its source, persisted in the OpenAMS config (D2); tag reads and their decode; lane state | HTTP to Spoolman (ARCHITECTURE §3) |
| **`openams_spoolman`** (Moonraker component, `openams/moonraker/openams_spoolman/`) | the tag → Spoolman policy (resolve, create, link, unlink), active-spool switching, PA application, spool hints, the offline cache, **the spool fact summary** (RESOLVED below) | storing the link itself (it asks the host); motion |
| **Spoolman** | spools, filaments, vendors, weights, extra fields | knowing bays except through the `location` mirror |
| **Moonraker `[spoolman]`** | the HTTP path to Spoolman (`server.spoolman.proxy`), the one active spool, usage reports (`moonraker:282-333`) | — |
| **UIs** | "Assign spool" (manual links), the "New spool, full?" answer, editing a bay's spool facts (§9), the Assign-spool search and per-spool detail (via Moonraker's Spoolman proxy directly) | the tag policy |

The component runs inside Moonraker. It reads the host through a Klipper
subscription to `oams_manager` and talks to Spoolman only through Moonraker's
`[spoolman]` component, never directly (the AFC_RFID precedent:
`afc:AFC_RFID.py:23-30`, `:53-82`).

## 2. Inputs

From the host (`oams_manager` v2, C2):

| Field | Used for |
|---|---|
| `devices.<u>.bays[i].ready` | insertion (rises) and removal (falls) |
| `devices.<u>.bays[i].tag` (`uid` (null for `unit_summary`), `format`, `spoolman_id`, `bambu{…}`, `summary{…}`) | resolution (§4, §4.1, §4.2) |
| `devices.<u>.bays[i].tag.spool_key`, `.uids`, `.shared_identity` (C2, additive, two-tag hosts) | the spool key and the spool's other UIDs (§4.3); computed from the tag when absent |
| `devices.<u>.bays[i].tag_state.state` (C2, additive, two-tag hosts) | `candidate` or `conflict` with no `tag`: the bay still holds its spool, so its link stays (§3) |
| `devices.<u>.bays[i].spool_id`, `.link_source` | the current link; manual links made by a UI |
| `lanes_by_fps.<l>.op`, `.unit`, `.runout`, `.reload_target`, `.extruder` | active-spool switching and PA (§7) |
| `settings.auto_create_spoolman_spools`, `settings.apply_pa_on_load` | policy (D3) |
| `settings.sync_unit_tray_info`, `devices.<u>.capabilities.tray_write` / `.tray_info`, `devices.<u>.bays[i].positioning` | a unit's stored filament setting (§7.5) |
| `ready` | take no action while the manager is not ready |

From Spoolman, through the proxy (§5). From UIs: the pending-confirmation answer
(§3, resolved: a component endpoint, see §5.8).

## 3. Per-bay linker states

States (ARCHITECTURE §7.4): `unlinked` → `resolving` → `linked` (with a source) →
`pending_confirmation`. The component keeps one machine per bay, keyed
`"<unit>-<bay>"` (the `filament_group` convention). Its status publishes each
bay's state (§8). Which bays wait in `pending_confirmation`, and for which
spool, is kept with the cache (§6), so a Moonraker restart asks again: adopting
the host's tag link to that same spool after the restart restores
`pending_confirmation` instead of `linked` (2026-11-09). A confirmation, a
confirming edit, a manual link, a relink to another spool or an unlink clears it.
So does the component's first pass after it starts for a bay whose host link is
no longer that spool by tag (the bay changed while Moonraker was down), and for
a bay the host no longer reports.

| From | Event | Condition | To | Component does |
|---|---|---|---|---|
| any | component start or manager `ready` | the host holds a link for the bay | `linked` (host's source) | nothing; the host's persisted link is authoritative |
| `unlinked` | tag read, `format: spoolman_link` | the id resolves in Spoolman, or Spoolman is offline | `linked` (tag) | `OAMSM_SET_BAY_SPOOL … SPOOL=<id> SOURCE=tag`; mirror `location` (§5.6) |
| `unlinked` | tag read, `format: bambu`, or another tag with a UID (one with a `decoded` object, C2 §4.6, resolves and creates like a decoded Bambu tag) | — | `resolving` | look up (§4.2) |
| `resolving` | a spool lists the tag's UID, has its tray UUID, or lists a sibling UID (§4.2 steps 1-3) | — | `linked` (tag) | `OAMSM_SET_BAY_SPOOL`; mirror `location`; add the UID if new, backfill the tray UUID (§4.2 step 4). Never `pending_confirmation`: a known spool's weight is Spoolman's |
| `resolving` | no match; an archived spool or a spool made from the other tag matches (§4.2 steps 5, 6) | — | `unlinked` with `suggestions` | nothing is created or linked; the user's manual link to the suggestion completes step 4 |
| `resolving` | no match | `auto_create_spoolman_spools`, online | `pending_confirmation` | create vendor, filament, spool (§5.3-5.5); `OAMSM_SET_BAY_SPOOL … SOURCE=tag` |
| `resolving` | no match | creation off | `unlinked` | `error`: no Spoolman spool for this tag; UIs offer Assign spool |
| `unlinked`, `resolving` | a bare UID (a Bambu tag not decoded yet) that no spool lists (§4.2 step 8) | — | `resolving` | nothing; waits for the decode, which is a new read |
| `linked` (tag) | the bay's tag shows another UID of the same spool key (§4.3) | — | unchanged | the UID is added to the spool; no link command, no `location` write, no active-spool change |
| any | tag read, `format: unit_summary` | — | by §4.1: unchanged (Keep), `linked` (tag), `unlinked` with suggestions, or `pending_confirmation` (Create) | the Keep / Match / Create policy of §4.1; never a guess |
| `resolving` | Spoolman offline | the cache knows the tag | `linked` (tag) | `OAMSM_SET_BAY_SPOOL` from the cache; queue the `location` mirror (§6) |
| `resolving` | Spoolman offline | the cache does not know the tag | `resolving` | queue the creation (§6); `error` says so |
| `pending_confirmation` | the display calls the confirmation endpoint (§5.8) | — | `linked` (tag) | the component PATCHes `remaining_weight` and clears `pending_confirmation` itself (RESOLVED, C4 4: the component stays the only writer of its own state) |
| `linked` (tag) | a UI assigns another spool (host `link_source` becomes `manual`) | — | `linked` (manual) | mirror `location` for the new spool, clear it on the old one |
| `linked` (manual), tagged bay | a re-read is requested | — | `resolving` | re-apply the tag (manual wins until re-read: gap analysis step 5) |
| `linked`, `pending_confirmation` | removal: `ready` falls **and** the tag is gone | — | `unlinked` | `OAMSM_CLEAR_BAY_SPOOL`; clear `location` |
| `linked` (tag), `pending_confirmation` | `ready` true and the bay's tag disappears (a re-read found no tag) | `tag_state.state` is not `candidate` or `conflict`, and the bay is past its startup window (below) | `unlinked` | `OAMSM_CLEAR_BAY_SPOOL`; clear `location` |
| any | `tag` absent while `tag_state.state` is `candidate` (restored after a host restart) or `conflict` | — | unchanged | nothing: a two-tag host publishes only an attributed tag; the spool is still in the bay. The tag coming back with the same key and `read_at` is no new read |
| any | the startup window: after the component starts, or Klipper restarts while it runs, until the bay first shows a tag or `ready` false | — | unchanged | nothing: a bay with no tag yet is no removal, whatever its `tag_state` (none, `unknown`, `candidate`), since the host may still be restoring it. The bay waits for a key: the spool key read on it before Klipper restarted, or, with no read remembered (a power cycle), its one restored candidate (`tag_state.candidates[0].spool_key`, on whichever pass of the window it first shows, with a host link). That key confirmed is no new read, so a link the host kept, a manual one too, is not overridden; another key is a new read. With neither (a power cycle of a host that kept no tag cache), a bay the host already held manually linked on the first pass of the window keeps that link over the first tag it shows, which was there all along; a manual link made later in the window gets no such cover, and an explicit re-read (a new `read_at`) applies the tag as always. A unit-decoded summary has no spool key: a bay whose last read was one keeps it remembered across a Klipper restart, as before |
| any | tag read with `format` `unknown`, or another format whose `decoded` names no material (or is absent) | — | unchanged, unless a spool lists its UID (§4.2 step 8): then `linked` (tag) | nothing else; UIs offer Assign spool |
| any | `OAMSM_SET_BAY_SPOOL` names a spool already linked to another bay | — | `linked` on the new bay | **RESOLVED (C4 13): move.** The component clears the old bay's link (`OAMSM_CLEAR_BAY_SPOOL`) and reports the move in its response, rather than refusing |

Two rules follow from the hardware:
- **Runout is not removal.** When a bay runs out, `ready` falls but the empty spool
  and its tag stay in the bay (`examples/c2/oams_manager_runout_reload.json`). Only
  "`ready` false and tag gone" unlinks. The OpenAMS 1 reader debounces removal over two
  missed polls (`src/mfrc522.py:449-461`).
- **An untagged manual link has no observable removal**, since its `ready` fell at
  the runout already. It is kept while the lane is in a runout or the bay is
  loaded, loading or unloading; cleared on the first empty read afterwards (the
  empty spool's identity is not retained). **RESOLVED (F-4).**

Timing: H4's acceptance is a Bambu spool linked or created within 5 s of insertion.

## 4. Resolution (tag first)

From the linking policy and ARCHITECTURE §6.4:

1. **Spoolman-link tag** (`tag.format == "spoolman_link"`, NDEF `web+spoolman:s-<id>`):
   link `tag.spoolman_id`.
2. **Bambu tag** (`tag.format == "bambu"`), **or any other tag with a UID**:
   the resolution order of §4.2. In short: the spool whose `card_uids` extra
   contains the tag's UID, else the spool whose `tray_uid` extra is the tag's
   valid tray UUID (both tags of one Bambu spool share it, so either side
   finds it). **A UID in Spoolman wins:** a UID somebody put on a spool is a
   deliberate choice, while a tray UID is shared by every clone of one tag dump
   and by an earlier auto-created spool, so the tray UID is only the fallback.
   Both tags of one genuine spool still find the same spool through the tray
   UID, and the second UID is then added (§5.7). Spoolman offers no
   query on extra fields; like AFC_RFID, the component matches over
   `GET /v1/spool` results and its cache (`afc:AFC_RFID.py:122-128`, `:1242-1292`).
   Found: link. Not found: an archived spool or a spool made from the other
   tag is suggested, else create (§5.3-5.5) when `auto_create_spoolman_spools`.
3. **Unit summary** (`tag.format == "unit_summary"`, no UID): the Keep / Match / Create policy of §4.1, which never links ambiguously.
4. **No tag, unreadable, or unknown format:** nothing automatic. UIs offer Assign
   spool, which sends `OAMSM_SET_BAY_SPOOL … SOURCE=manual` to the host.
5. **Removal:** §3.
6. **Manual on a tagged bay:** manual wins; UIs warn "tag says X"; a re-read
   re-applies the tag.

The Bambu decoder reports `manufacturer: "Bambu"` (`src/bambu_lab_tag_processor.py:69`);
the Spoolman vendor of a spool the component creates is **"Bambu Lab"**, or the
`tag_vendor` option (§5.3). It is only the vendor a *new* spool starts with: the
tag never changes a spool Spoolman already holds, so what the user sets there
(vendor, filament, colour) wins and sticks (§6 for how an edit made in Spoolman
itself reaches the status).

**RESOLVED (review, C4 8):** a queued creation that meets a spool
created meanwhile (another tool, the web UI) must de-duplicate by `card_uids`
when the write queue replays (H4), rather than creating a second spool for the
same physical tag. The replay runs the whole order of §4.2 (`card_uids` first,
then the tray UUID, then a sibling UID; then the archived and legacy checks),
and the offline cache (§6) looks up in the same order, so two queued creations
for the two tags of one spool end as one spool (2026-11-09).

### 4.1 Unit-decoded summaries (`format: "unit_summary"`)

A unit that decodes its own tags (C1 §4.7.1) publishes a **summary** — filament
code, material, colour, nozzle range — and **no UID, no tray UID**. Two spools
of the same filament are then indistinguishable, so **a spool cannot be
identified uniquely, and the component never auto-links ambiguously**: it links
only when exactly one spool can be the one, and otherwise leaves the choice to
the user. A read is actionable when the summary has a `material`.

The component keeps §3's state machine; only the resolution differs. On
each new read (a new `read_at`; the UID is null, so `(uid, read_at)` changes
with `read_at` alone):

1. **Keep.** If the bay already has a link, of any source, and the summary
   matches that spool's filament, nothing changes: no command, no write, and
   `pending_confirmation` stays. A filament matches when its **material**
   equals the summary's (case and spaces ignored) and its **colour** equals the
   summary's `color_argb & 0xFFFFFF` when the summary has one (none matches
   any colour). **The vendor is not compared** for a link the bay already
   holds: a code that names Bambu says nothing of the brand of the spool in
   the bay (a clone tag on another brand's spool, a setting written by §7.5),
   and Spoolman's vendor wins. The filament code is not stored in Spoolman and is not compared. With
   Spoolman offline and the linked spool never read, the link is kept. A link
   that does **not** match is stale (the spool in the bay was changed): the
   read goes on to Match, and if that links no spool the stale link is cleared
   (`OAMSM_CLEAR_BAY_SPOOL`, `location` cleared).
2. **Match.** Otherwise the candidates are the non-archived Spoolman spools
   whose filament matches the summary and that **no other bay holds** (neither
   the host's links nor another bay's machine). Here a known manufacturer
   constrains the vendor: "Bambu" means a spool filed under "Bambu Lab" or the
   `tag_vendor` option (§5.3). Spoolman's own data is preferred over that
   guess: a non-archived spool (not held by another bay) whose material and
   colour match and whose `location` equals this bay's key (`"<unit>-<bay>"`),
   **whatever its vendor**, is the only candidate when one exists; failing
   that, the spool this bay and this summary resolved to before (the cache key
   of step 4) is, while it still matches by material and colour. If **exactly
   one** candidate remains, link it
   (`SOURCE=tag`, §5.6 mirror). If **several** remain, the bay goes to
   `unlinked`, `error` says how many spools match, and the bay's
   **`suggestions`** (§8) lists them (at most ten) for a UI to offer; the user's
   choice arrives as an ordinary manual link (`OAMSM_SET_BAY_SPOOL …
   SOURCE=manual`), which ends the suggestions. Nothing is created and nothing
   is guessed.
3. **Create.** With no candidate: when `auto_create_spoolman_spools` is on and
   Spoolman is online, create the vendor (`tag_vendor`, "Bambu Lab" by default,
   for `manufacturer: "Bambu"`, else "Generic"), the filament (found by vendor, material and
   colour, else created, with `settings_extruder_temp` the mean of the nozzle
   range when it has one) and the spool (§5.5, but without `tray_uid` and
   without `card_uids`), link it, and enter **`pending_confirmation`**: the
   summary carries no weight, so the spool starts at its filament's default
   `weight` (1000 g if the filament has none) and the user confirms how full it
   is (§5.8). With creation off: `unlinked`, `error`: no Spoolman spool for
   this tag; UIs offer Assign spool.
4. **Offline.** With Spoolman offline the component links from the cache,
   whose key is **the bay and the summary** (`sum:<unit>-<bay>:<code>|<material>|<colour>`;
   written whenever a summary resolves to a spool online), with the location
   mirror queued (§6). A miss stays `resolving`: with creation on the creation is
   queued (one per bay), and **replayed through the whole policy**, so a spool
   that appeared meanwhile is matched, not duplicated; a replay whose read is no
   longer the bay's current one creates nothing.

Removal (§3) is unchanged: `ready` falling with no runout, or a re-read that
finds no tag (the host publishes no `tag` for "read, no tag" or "read failed"),
unlinks a tag-sourced link.

**A setting the component wrote (§7.5).** A unit that stores a per-bay setting
reports it as this same summary. When a read's summary is the setting the
component last wrote into that bay (same code, material and colour; one record
per bay, persisted with the cache, §6), then: if the bay is linked to the spool
it was written from, the read is the unit's **own echo of the write**, not a new
spool, and nothing happens at all (no Keep check, no command); otherwise Keep
and Match run **without the manufacturer**, since a code the component chose
(Spoolman's or the default table's) says nothing about who made the spool.
Without this, a written generic code such as `GFL99` would name Bambu and
unlink a spool of any other vendor on its own echo.

**Why.** Every other tag identifies one physical spool (a `tray_uid`, a tag UID
or an explicit Spoolman id), so a match can be trusted. A summary identifies a
*kind* of filament. Linking the first of several look-alike spools would
silently attribute usage and remaining weight to the wrong one, which is worse
than asking: so the component links only on a unique answer, prefers the spool
the user already located at the bay, and otherwise offers the candidates.

### 4.2 Tags with a UID: the resolution order

A tag with a spool key (§4.3), that is every tag but a `unit_summary` and a
`spoolman_link`, resolves in this order (2026-11-09). Steps 1 to 3 run over one
`GET /v1/spool` (non-archived spools), or over the cache's keys offline (§6):

1. **UID.** A spool whose `card_uids` lists the UID read on the bay (the
   first of `tag.uids`, else `tag.uid`, upper case). A UID a person put on a
   spool wins: this is what keeps two clones apart when the user wants them
   apart.
2. **Tray UUID.** Else a spool whose `tray_uid` is the tag's
   `bambu.tray_uid`, both trimmed and compared in any case, and **only for a
   valid tray UUID**: 32 hex digits, not all `0`, not all `F` (§4.3). A blank
   block 9 never matches anything, on either side.
3. **Sibling UID.** Else a spool whose `card_uids` lists another UID the host
   publishes for this spool key (`tag.uids`), when that spool holds no other
   tray UUID and the host does not report the key on two bays
   (`shared_identity`). The host lists a UID there only after decoding it to
   the same tray UUID, so such a spool was made from the spool's other tag by a
   tool that keeps no tray UUID.
4. **On a hit:** add the read UID to `card_uids` if it is new (§5.7) and
   **backfill `tray_uid`** if the spool has none and no other spool holds that
   tray UUID; if another spool holds it, nothing is backfilled and the pair is
   reported as a duplicate (§4.5, §9.2). One PATCH, only when something is new;
   it normalises both values (UIDs upper case and sorted, the tray UUID lower
   case). Link `SOURCE=tag`. **No pending confirmation:** it is a known spool,
   its remaining weight is Spoolman's.
5. **Archived spool.** Else, for a decoded tag, one more
   `GET /v1/spool?allow_archived=true`: an archived spool that steps 1-3 match
   is **offered, not linked**: the bay goes `unlinked` with that spool in
   `suggestions` and `error` "Archived spool #7 matches this tag; assign it to
   restore it". A manual link to it (the user's answer) un-archives it and runs
   step 4.
6. **Legacy check before creating.** Else, for a decoded tag, the spools with
   the tag's filament (vendor of §5.3, material, name = `detailed`,
   colour, as §5.4 finds a filament; text trimmed, any case), at least one
   `card_uids` entry, **no** valid `tray_uid`, not archived, not linked to
   another bay, and no `location` or this bay's. If there is one, nothing is
   created: the bay goes `unlinked` with them as `suggestions` (at most ten) and
   `error` "Same spool as #12? This may be its other tag" (or how many may be).
   A manual link to one runs step 4 for it.
7. **Create** (§5.3 to §5.5) when `auto_create_spoolman_spools` is on, with the
   read UID as `card_uids` and the tray UUID only when it is valid; state
   `pending_confirmation`. With creation off: `unlinked`, `error`: no Spoolman
   spool for this tag.
8. **A bare UID** — a tag the host attributed before decoding it
   (`format: "bambu"`, `bambu` null or empty), or a tag the host cannot decode
   (`unknown`, or any format without a `decoded` object that names a
   material) — runs steps 1 to 4 only. **Nothing is ever created
   from a bare UID**, and no archived or legacy spool is suggested for it. A
   Bambu bare UID that no spool lists leaves an unlinked bay `resolving` until
   the decode arrives (a new spool key, so a new read, §4.3), without asking
   Spoolman again meanwhile; on a linked bay the link stays. Any other bare UID
   leaves the bay as it was.

**Tags other than Bambu Lab's** (C2 §4.6 `decoded`: a unit whose tags the
host reads itself). They have no tray UUID, so step 2 never applies, and the
two tags of one spool have two spool keys. Step 6 is what keeps the second
tag from making a second spool: the spool made from the first tag is
**offered**, and the user's link adds the second UID to it, after which step 1
finds the spool from either side. The same offer appears for a second,
identical spool; there the user picks another spool or creates one.
A tag that is re-used on another spool still finds the old spool by its UID
(step 1) until that UID is taken off it.

Such a tag's content may arrive after its UID, under the same spool key, with
a new `read_at` (C2 §4.6). That is a new read, except on a bay with a
**manual** link whose tag was `unknown` until then: the tag is the one the bay
held all along, so the user's link stands until an explicit re-read. A host
updated to one that knows the format therefore replaces no manual link.

Suggestions belong to the tag they were made for: a new tag on the bay, or the
bay emptying, drops them. Spoolman offline, steps 1-3 run on the cache; a miss
of a decoded tag queues the creation (one per bay, §6), whose replay runs this
whole order, so a spool made meanwhile is linked or suggested instead of
duplicated. A bare UID queues nothing.

### 4.3 Two tags, one spool: the spool key

A Bambu spool carries two tags. Their UIDs differ; block 9, the tray UUID, is
the same on both. The component, the host (`src/tag_codec.py`) and the display
derive the same **spool key** from a tag, so no registry is needed:

```
valid_tray(t): a string of exactly 32 hex digits after strip(); not all '0'; not all 'f'/'F'
spool_key(tag):
    tag is None                                                     -> None
    tag.format == "bambu" and valid_tray(tag.bambu.tray_uid)        -> "bambu:" + tray_uid.strip().lower()
    tag.uid not empty                                               -> "uid:" + uid.strip().upper()
    otherwise (unit_summary)                                        -> None
```

The component uses the host's `tag.spool_key` and `tag.uids` when the host
publishes them (C2, additive) and computes them from the tag otherwise.

- **A new tag is a new spool key.** The linker remembers each bay's read as
  `(spool_key, read_at)` and the key its tag link came from. A read is new
  when either changes; a tag-sourced link is re-resolved only for a different
  key. The host adds a sibling UID it reads on a bay that holds the spool to
  `uids` without a new `read_at` (C2), so the spool's other tag is **not** a new
  tag: it never overrides a manual link, never relinks, and never re-sets the
  active spool. Its UID is added to the tag-linked spool once (no link
  command, no `location` write). An explicit re-read (a new `read_at`) still
  re-applies the tag over a manual link (§4 step 6).
- **Only the UID read on the bay is written** to a spool. `tag.uids` lists
  every UID the host knows for the key, which may include a clone's; it is used
  to find a spool (§4.2 step 3), never written.
- **Clones** (`shared_identity`, two bays with one key): both resolve to one
  spool, and the host's move rule (§3, last row) keeps one link per spool: the
  bay that resolved last holds it, the other ends unlinked until the user
  assigns a spool by hand. Sibling matching (§4.2 step 3) is off for such a tag.

### 4.4 Location and the active spool on a move or flip

- **Move to another bay:** the new bay's tag (either one) resolves to the same
  spool; the link moves (§3, last row) and `location` becomes the new
  `<unit>-<bay>`, without a "new spool" prompt and without touching the weight.
  A bay that lets go of a spool clears its `location` only when no other bay
  links it, so the new bay keeps its location whichever bay reports first.
- **Flip in the same bay:** `ready` falls (unlinked, `location` cleared), rises,
  the sibling UID resolves to the same spool by its tray UUID (§4.2 step 2), the
  link and `location` come back and the UID is added. No prompt.
- **Active spool** (§7.2) follows the loaded bay's link only. A confirmation
  (§5.8) or a sibling read changes no link, so `set_active_spool` is not called
  again (which would rebase Moonraker's usage position for nothing).

### 4.5 Existing spools: migration, and what the owner configures

Nothing needs a migration run; spools converge as their tags are read:

- **A spool with `tray_uid`** (made by this component): nothing to do; its
  other UID is added the first time it is read.
- **A spool with `card_uids` only** (made by AFC, another tool, or by hand):
  its tray UUID is backfilled (§4.2 step 4) the next time its known tag is
  read. If its *other* tag is read first, §4.2 step 3 links it when the host
  already knows the two UIDs as siblings, else step 6 suggests it instead of
  creating a twin.
- **Already duplicated** (one spool per tag): found when a spool is matched by
  its UID while another holds the tag's tray UUID. Never merged automatically,
  since the two have separate usage histories and remaining weights: the bay
  links by step 1 as before, the pair is reported (§9.2, and a warning in
  Moonraker's log) and merged only by the owner's confirmed command.
- **Archived spools** are found and offered (§4.2 step 5), never linked
  silently. A merge clears the archived spool's `card_uids` and `tray_uid`, so
  it never claims a tag again.
- **Blank or mixed-case values:** a blank or malformed `tray_uid` counts as
  none and is replaced by a backfill; mixed case is normalised by the next
  write. A spool created from a tag with a blank block 9 gets no `tray_uid`.

**What the owner configures in Spoolman:**

- Nothing by hand for the extras: the component creates `card_uids` and
  `tray_uid` (spool, text) and the filament extras at start (§5.2). Do not
  rename them or change their type; a number-typed `card_uids` breaks every
  write.
- Keep the Bambu vendor as one record whose name equals the `tag_vendor`
  option (default `Bambu Lab`); a second spelling files new filaments under the
  wrong vendor and hides spools from the legacy check (§4.2 step 6).
- Filament matching is vendor + material + name (`PLA Basic`) + colour. Edit a
  filament's colour or name freely *after* its spools exist (a tag never
  rewrites a known spool), but expect a new filament record the next time a new
  spool of that colour is created, unless the original name and colour are
  kept.
- Never copy a `tray_uid` from one spool to another, and do not type UIDs with
  separators; use the merge route (§9.2) for duplicates.
- Do not archive a spool that is still in a bay.
- A refill (new filament on a reused Bambu core with its old tags) is still the
  old Spoolman spool; reset its weight or assign another spool by hand.

## 5. What the component writes to Spoolman

All requests go through Moonraker's proxy (`POST /server/spoolman/proxy`, JSON-RPC
`server.spoolman.proxy`) with `{"request_method", "path", "query"?, "body"?}`;
`path` starts with `/v1/`; a GET carries no body (`moonraker:342-394`). `body` must
be a JSON **object**, not a pre-serialized string, or Spoolman answers 422
(`afc:AFC_RFID.py:64-72`). Extra-field values are JSON-encoded strings
(`"55"`, `"\"text\""`, `afc:AFC_RFID.py:230-231`), and a PATCH of `extra` must send
the whole merged `extra` object, as AFC_RFID does (`afc:AFC_RFID.py:286-305`).

### 5.1 Conventions

**RESOLVED (review, global and C4 1/2/6/7): Spoolman field names
follow AFC_RFID exactly**, not the earlier draft's invented names. The reason
OpenAMS follows AFC_RFID rather than writing a new schema is so a spool is
recognized across the Snapmaker U1, AFC, and OpenAMS — which only AFC_RFID's
actual keys achieve.

| Key | On | Spoolman type | Value | Written | Prior art |
|---|---|---|---|---|---|
| `card_uids` (extra) | spool | text | comma-separated uppercase-hex tag UIDs, sorted; a spool can carry several (a Bambu spool two, once both tags were read) | on create (the read UID only), and when a known spool shows a new UID (§4.2 step 4, §4.3) | AFC_RFID's own key and encoding, unchanged (`afc:AFC_RFID.py:233-236`, `:339-345`, `:727-734`). **Was `tag_uids` in the earlier draft; corrected.** |
| `tray_uid` (extra) | spool | text | `tag.bambu.tray_uid`, trimmed, 32 lowercase hex digits (`src/bambu_lab_tag_processor.py:85`); only a valid one (§4.3); matched in any case | on create, and backfilled on a known spool that has none (§4.2 step 4) | none (new; AFC_RFID has no Bambu-specific tray concept) |
| `location` (built-in) | spool | string | `"<unit>-<bay>"`, e.g. `"oams1-0"` (D2) | on link; **cleared to `""` on unlink (RESOLVED, C4 3)** | none: AFC_RFID never writes `location` |
| `lot_nr` (built-in) | spool | string | the tag's manufacturing date, normalized by **AFC_RFID's normalizer** (RESOLVED, C4 6): handles `YYYYMMDD` and ISO dates, passes anything else through (`afc:AFC_U1_rfid.py:976-992`). The Bambu `production` string (`src/bambu_lab_tag_processor.py:86`, e.g. `"230115"`) is 6-digit `YYMMDD`; the normalizer's `YYYYMMDD` path does not match it as-is, so the component front-pads the century (`20` + the 6 digits) before normalizing | on create | `afc:AFC_RFID.py:316-348`, `afc:AFC_U1_rfid.py:976-992` |
| `initial_weight`, `remaining_weight` (built-in) | spool | number, g | `tag.bambu.weight_g`; a new spool starts full | on create | AFC_RFID ignores the tag weight and writes 1000 g (`afc:AFC_RFID.py:1346`, `:1525-1526`); this design uses the tag's actual weight since OpenAMS decodes it |
| `flow_k` (extra) | **spool** | float | AFC_RFID's per-spool calibrated flow/PA constant | never written by the component; read to apply PA (§7.2) | AFC_RFID's actual key and level (`afc:AFC_RFID.py:232`, `:359-390`). **Was filament extra `pressure_advance` in the earlier draft; corrected — PA is a per-spool value here, following AFC_RFID exactly, not a per-filament one** |
| `pa_offset` (extra) | spool | float | Kalico's nonlinear PA offset, sent as `OFFSET=` with `flow_k` as `ADVANCE=` | never written by the component; set by the user; read to apply PA (§7.2) | none (new; Kalico `nonlinear_offset`) |
| `pa_velocity` (extra) | spool | float | Kalico's PA linearization velocity, sent as `VELOCITY=` | never written by the component; set by the user; read to apply PA (§7.2) | none (new; Kalico `linearization_velocity`) |
| `drying_temp` (extra) | filament | integer | °C, `tag.bambu.drying_temp_c` | on create | none (new; AFC_RFID has no drying-preset extra) |
| `drying_time` (extra) | filament | integer | hours, `tag.bambu.drying_time_h` | on create | none (new) |
| `filament_code` (extra) | filament | text | the manufacturer's filament code, for example a Bambu filament code such as `GFB60`: what a unit that stores a per-bay setting is given as `code` (§7.5). Up to 6 printable ASCII characters are used; anything else is ignored | never written by the component; set by the user | none (new) |
| `orca_filament_id` (extra) | filament | text | the `filament_id` of the OrcaSlicer filament preset for this filament, for example a user preset's id: published as the lane's `filament_id` in `lane_data` (§7.4.1), so the slicer's sync picks that preset. Trimmed; empty is no value | never written by the component; set by the user | none (new) |
| `variant` (extra) | filament | text | **AFC_RFID's behavior (RESOLVED, C4 7):** the tag's sub-type text, unmodified. Bambu tags carry `type` (e.g. "PLA") and `detailed` (e.g. "PLA Basic") but no separate sub-type field; the component writes `detailed` verbatim, the same source AFC_RFID uses when it has one | on create | `afc:AFC_RFID.py:238-239`, `:286-305` |
| vendor `name` | vendor | — | the `tag_vendor` option, `"Bambu Lab"` by default, for Bambu tags (§5.3) | get-or-create | AFC_RFID takes the vendor from the tag (`afc:AFC_U1_rfid.py:949-951`); OpenAMS's Bambu decoder does not carry a vendor field, so the component names it for `tag.format == "bambu"` |

The integer field type is not exercised by AFC_RFID, which uses only `text` and
`float`.

### 5.2 Extra-field bootstrap (once per component start)

```
GET  /v1/field/spool            then, for each missing key:
POST /v1/field/spool/card_uids         {"name": "Card UIDs", "field_type": "text"}
POST /v1/field/spool/tray_uid          {"name": "Tray UID", "field_type": "text"}
POST /v1/field/spool/flow_k            {"name": "Flow K", "field_type": "float"}
POST /v1/field/spool/pa_offset         {"name": "PA nonlinear offset", "field_type": "float"}
POST /v1/field/spool/pa_velocity       {"name": "PA linearization velocity", "field_type": "float"}
GET  /v1/field/filament         then, for each missing key:
POST /v1/field/filament/drying_temp    {"name": "Drying temperature", "field_type": "integer"}
POST /v1/field/filament/drying_time    {"name": "Drying time", "field_type": "integer"}
POST /v1/field/filament/variant        {"name": "Variant", "field_type": "text"}
POST /v1/field/filament/filament_code  {"name": "Filament code", "field_type": "text"}
POST /v1/field/filament/orca_filament_id {"name": "Orca filament ID", "field_type": "text"}
```
Pattern and idempotency as `afc:AFC_RFID.py:241-284` (a POST is create-or-update,
so a race is harmless). The display `name` strings are proposals.

### 5.3 Vendor

```
GET  /v1/vendor?name=Bambu%20Lab      -> [] ?
POST /v1/vendor {"name": "Bambu Lab"}
```
(`afc:AFC_RFID.py:139-147`)

The name is the **`tag_vendor`** option of `[openams_spoolman]`, default
`Bambu Lab`, so nothing changes for a user who does not set it. It is the vendor
of every vendor, filament and spool the component creates from a Bambu tag
(§5.4 and §5.5 use it too), of a queued creation when it replays (§6), and of a
unit-decoded summary whose manufacturer is `"Bambu"` (§4.1 Create, which would
otherwise file the same Bambu filament under another vendor than a tag of it);
a summary of another manufacturer stays "Generic". A spool Spoolman already
holds is never moved to it. The option is trimmed; empty or unset is the default,
and a name over 64 characters (the edit endpoint's limit, §9) is **logged and
replaced by the default**: one typo never stops the component. It is read once,
in the component's constructor.

A tag of another format (C2 §4.6 `decoded`) is filed under the `manufacturer`
it names, whatever `tag_vendor` says; a Spoolman vendor whose name differs in
case only is that vendor ("eSun", "eSUN"). A tag that names none is
"Generic".

### 5.4 Filament

Find: `GET /v1/filament?vendor.name=<tag_vendor>&material=<type>` (the vendor of
§5.3), then match
`name == tag.bambu.detailed` and `color_hex == RRGGBB` client-side
(`afc:AFC_RFID.py:104-114`). Create when none matches (`afc:AFC_RFID.py:176-196`):

```json
POST /v1/filament
{"name": "PLA Basic", "vendor_id": 3, "material": "PLA", "density": 1.24,
 "diameter": 1.75, "color_hex": "0A2989", "weight": 1000,
 "settings_extruder_temp": 210, "settings_bed_temp": 35}
PATCH /v1/filament/<id>
{"extra": {"drying_temp": "55", "drying_time": "8", "variant": "\"PLA Basic\""}}
```

- `color_hex` = `tag.bambu.color_argb & 0xFFFFFF` as six uppercase hex digits;
- `density` from AFC_RFID's material table (`afc:AFC_RFID.py:598-634`, `:834-852`);
- `settings_extruder_temp` = the mean of `hotend_min_c` and `hotend_max_c`, as
  AFC_RFID computes it (`afc:AFC_U1_rfid.py:944-957`);
- `settings_bed_temp` = `tag.bambu.bed_temp_c` when non-zero, else AFC_RFID's
  per-material fallback (`afc:AFC_RFID.py:938-962`).

From a `decoded` object (C2 §4.6): `material`; the name is `name`, else
`material`; the recommended `nozzle_temp_c` and `bed_temp_c`, else the mean of
the range; `color_hex` is left out when the tag has no colour, `diameter`
is 1.75 and the weight 1000 g when the tag does not say. Only the first colour
is written.

### 5.5 Spool

```json
POST /v1/spool
{"filament_id": 17, "initial_weight": 1000, "remaining_weight": 1000}
PATCH /v1/spool/<id>
{"lot_nr": "2024-05-12", "location": "oams1-2",
 "extra": {"card_uids": "\"55EE66FF\"", "tray_uid": "\"00ff11ee22dd33cc44bb55aa66997788\""}}
```
(the create-then-PATCH pattern of `afc:AFC_RFID.py:211-225`, `:326`). The bay's
state becomes `pending_confirmation` (no tag's remaining amount is used: a
Bambu tag stores none, and the other formats' `weight_g` is the full spool's).

### 5.6 Link and unlink mirror

```json
PATCH /v1/spool/<id> {"location": "oams1-2"}      on link
PATCH /v1/spool/<id> {"location": ""}             on unlink (RESOLVED, C4 3)
```

### 5.7 A known spool shows a new tag UID

```json
PATCH /v1/spool/<id> {"extra": {<existing extra…>, "card_uids": "\"11AA22BB,33CC44DD\""}}
```

### 5.8 Confirmation

**RESOLVED (review, C4 4):** the display calls a component endpoint
(`POST /server/openams_spoolman/confirm` — see §8 naming), not Spoolman directly.
The component then does the write itself:

```json
PATCH /v1/spool/<id> {"remaining_weight": 750}
```
Full, ¾, ½, ¼, or grams (gap analysis, display WP D4), and the component clears
`pending_confirmation` in its own status in the same step — so the component
stays the only writer of its own state, and a display that never answers does
not leave the flag in a state the component itself did not set.

**Not written by the component:** usage. Moonraker reports the active spool's
consumption itself (`PUT /v1/spool/<id>/use`, `moonraker:296-333`).

## 6. Offline behavior and cache

ARCHITECTURE §7.4: when Spoolman is offline, links still reach the host from the
cache, creations are queued, the status says `spoolman_online: false`, and nothing
blocks printing.

| Part | Behavior | Prior art |
|---|---|---|
| **Read cache** | tag key → `{spool_id, filament summary}`, keys `uid:<UID>` and `tray:<tray_uid>` (lower case, valid tray UUIDs only); pre-warmed by one full `GET /v1/spool` scan on the first contact with Spoolman; refreshed on every successful resolution. A lookup tries the read UID first, then the tray UUID, then a sibling UID, the order of §4.2. A hit by the tray UUID or a sibling queues the read UID for the spool (§4.2 step 4). A `tray:` key is cached only for a spool that carries that tray UID, and each scan (the pre-warm and the refresh below) rebuilds the tag keys from what Spoolman holds now: a UID or tray UID belongs to the first spool that lists it, and a key whose spool no longer carries the tag is dropped (a UID write still waiting in the queue keeps its key) | `afc:AFC_RFID.py:1083-1292` (keys `uid:`/`sku:`, one-shot pre-warm, write-back on every hit) |
| **Write queue** | creations, `location` mirrors, and UID additions are queued in order and replayed when Spoolman returns; the depth is `queued_writes`; a replayed creation runs the whole order of §4.2 against what Spoolman now holds (RESOLVED, C4 8), so it links a spool made meanwhile (also by the replay of the spool's other tag), or suggests an archived or legacy spool, instead of creating one. A bare UID is never queued | **new**: AFC_RFID has no replay queue and skips writes while offline (`afc:AFC_RFID.py:1358-1364`) |
| **Refresh of the linked spools** | Spoolman tells nobody about an edit made in its web UI (a spool's filament, the filament's vendor, colour or material, a UID moved to another spool), so the cached summaries of the linked spools would stay as the component last read them. While any bay is linked the component re-reads them every **`refresh_interval`** seconds (an `[openams_spoolman]` option, default **60**; **0** turns it off; a smaller positive value is raised to **10**; a value that is not a number is logged and replaced by 60). One refresh is **one `GET /v1/spool`** whatever the number of bays, and none while nothing is linked. It rewrites a cached summary only when it differs and then asks for a status pass, the same pass that follows any host status: that pushes the bay's material and temperature (§7.4), the `lane_data` lanes (§7.4.1) and a unit's stored setting (§7.5) when they changed, and sends `notify_openams_spoolman_status` when the status object differs, so a web edit reaches the display and the slicer within one interval, without reading the tag again. Spoolman failing to answer sets `spoolman_online: false` (notified), and answering again clears it and lets the queue replay. Nothing is queued by a refresh | Moonraker's own `[spoolman]` component offers no such hook for a component to use |
| **Reachability** | Moonraker's `spoolman_connected`, with `notify_spoolman_status_changed` (`moonraker:89-91`, `:396-411`), or a `GET /v1/info` probe | `afc:AFC_RFID.py:84-94` |
| **Active spool** | works offline: Moonraker's active spool is local and its usage reports queue in Moonraker | `moonraker:282-294` |
| **Storage** | persisted by the component (a Moonraker database namespace or a file; not a contract surface), with the duplicate pairs reads found (§9.2) | `afc:AFC_RFID.py:1106-1192` (a JSON file, atomic replace) |

## 7. What the component sends to the host and to Moonraker

### 7.1 Host commands (C3)

| Command | When | C3 status |
|---|---|---|
| `OAMSM_SET_BAY_SPOOL OAMS=<unit> BAY=<n> SPOOL=<id> SOURCE=tag` | a tag resolved or a spool was created | **EXISTS (H3, 2026-09-28):** `src/oams_manager.py:1785`; persisted as `spool_id_<bay>`/`link_source_<bay>` |
| `OAMSM_CLEAR_BAY_SPOOL OAMS=<unit> BAY=<n>` | removal (§3), or the "move" case (§3 last row) clearing the old bay | **EXISTS (H3, 2026-09-28):** `src/oams_manager.py:1824` |
| a spool-summary and hint command | **RESOLVED (C2 4/7): removed.** The host no longer carries the Spoolman summary at all (it lives only in the component's own status, §8), so no command needs to push it into `oams_manager`. `spool_hint` (D6, §7.3) is the one Spoolman-derived value the host still needs, and it travels on its own (below) |
| a `spool_hint` command (name TBD) | after a link, and whenever the spool's remaining weight changes | **FUTURE (not in v1):** D6 geometry reserved; C3 §6 |
| `OAMSM_SET_BAY_FILAMENT OAMS=<unit> BAY=<n> [MATERIAL=<text>] [TEMP=<int>] SOURCE=spool\|table [REMAINING=<0-100>]` | when a bay's material, working temperature or remaining percent changes (§7.4) | **EXISTS (H2; `REMAINING` 2026-11-11):** `src/oams_manager.py` `cmd_SET_BAY_FILAMENT`; memory only, never persisted |
| `OAMSM_SET_TRAY_INFO OAMS=<unit> BAY=<n> [CODE=<code>] MATERIAL=<text> COLOR=<RRGGBBAA> MIN=<C> MAX=<C>` | when a bay's unit should store the linked spool's filament (§7.5), or on request through the remote method below | **EXISTS:** `src/oams_manager.py` `cmd_SET_TRAY_INFO`; the unit keeps it |

Manual links reach the host from UIs directly (`OAMSM_SET_BAY_SPOOL … SOURCE=manual`);
the component only observes them. **Preconditions (RESOLVED, C3 3):**
`OAMSM_SET_BAY_SPOOL`/`OAMSM_CLEAR_BAY_SPOOL` are allowed at any time, including
on a loaded bay; a change on the loaded bay triggers the active-spool update
through this component (§7.2), same as a load/unload would.

### 7.2 Active spool and PA

Moonraker attributes usage to exactly one active spool (`moonraker:282-294`). The
component calls `set_active_spool(<id>)` or `set_active_spool(None)` in process
(the same function Moonraker's `spoolman_set_active_spool` remote method reaches,
`moonraker:72-74`, and that the `SET_ACTIVE_SPOOL` / `CLEAR_ACTIVE_SPOOL` macros
call; Moonraker has no separate clear, `None` clears). Moonraker then emits
`notify_active_spool_set {"spool_id": …}` (`moonraker:89-91`, `:291-293`).

| Host event (C2) | Active spool |
|---|---|
| a lane's `op` becomes `LOADED` | the loaded bay's `spool_id` (`None` if unlinked, so usage never lands on a stale spool) |
| a lane's `unit` changes while `LOADED` (runout reload success, `src/oams_state.py:632-639`) | the new bay's `spool_id` (ARCHITECTURE §6.3 step 6) |
| a lane's `op` leaves `LOADED` for `UNLOADED` | `None` |
| the loaded bay's link changes | the new `spool_id` |

With `settings.apply_pa_on_load`, on the first two events, and when the
first status after Klipper restarted finds the lane loaded (Klipper set its
pressure advance back from its config): run `SET_PRESSURE_ADVANCE
EXTRUDER=<lanes_by_fps.<l>.extruder>` with `ADVANCE=` the linked spool's
`flow_k` extra, and `OFFSET=` and `VELOCITY=` its `pa_offset` and
`pa_velocity` extras. An extra counts only if it holds a number ≥ 0 (Kalico
refuses a negative ADVANCE or OFFSET); an empty, non-numeric or negative
value is unset. With none of them set, nothing runs.

OFFSET and VELOCITY are Kalico's nonlinear models (`pressure_advance_model:
tanh` or `recipr`). They are sent only to an extruder whose config
(`configfile.settings`, read when Klipper is ready) names a model other than
`linear`; any other extruder, and every extruder on stock Klipper, gets
`ADVANCE=` alone, and a spool that sets a nonzero `pa_offset` or
`pa_velocity` for it logs a warning. A nonlinear extruder always gets all
three: Kalico keeps what a command leaves out, which would be the previous
spool's value, so what the spool does not set is sent from the extruder's
config (`linear_advance`, `nonlinear_offset`, `linearization_velocity`; 0
when unset). Kalico refuses the whole command for a nonzero OFFSET with a
VELOCITY that is not positive: the config's velocity is then sent, or, when
that is not positive either, `OFFSET=0`, so ADVANCE still applies; a value
of the spool's replaced this way logs a warning
(ARCHITECTURE §6.3 step 4;
**RESOLVED, C4 1/2: `flow_k` is a spool extra, read per the currently-linked
spool, not a filament-level `pressure_advance`**).

Filament still in the path from the old spool at the moment of a runout switch is
attributed to the new spool. The maximum error per runout is bounded by the
toolhead inlet-to-nozzle length (order 50–150 mm, or 0.15–0.45 g of 1.75 mm PLA)
plus at most one status period of extrusion, in one direction only. There is no
double counting: Moonraker's own status handler runs before `set_active_spool`,
which rebases `_highest_epos`. **RESOLVED (F-4): this error is within H4's
"usage splits correctly" acceptance.**

**RESOLVED (review, C4 10):** with several lanes loaded, follow
the lane whose `extruder` matches `toolhead.extruder` (the printer's
currently-selected extruder), not an arbitrary or first-loaded lane.

### 7.3 `spool_hint` (D6, reserved)

For each linked bay the component computes the spool's fill (mass g, outer radius
mm, valid flag) from Spoolman's remaining weight, the filament density and
diameter, and the spool's empty weight, and forwards it to the host (§7.1), which
publishes it (`bays[i].spool_hint`, C2) and sends it to the firmware on load and
when it changes (C1). v1 carries the hook; the firmware may ignore it. **RESOLVED
(review, C4 11): the spool geometry (outer radius) is reserved,
future work** — Spoolman does not store it (Bambu tags carry `spool_width_mm`
only, not a core/outer radius), so `valid` stays `false` in v1 unless a future
geometry source is added.

### 7.4 Each bay's material and working temperature (H2)

The macros heat the nozzle before an unload, a load or a toolchange, so they
need each bay's working temperature. **Spoolman stays the store; the host
holds only an operating copy, in memory only** (`bays[i].filament`,
C2 §4.5.1), pushed here with `OAMSM_SET_BAY_FILAMENT` (C3).

**How the temperature is chosen.** For a linked bay, first match wins:

1. **The spool's own value** — its filament's `settings_extruder_temp` in
   Spoolman, `source: "spool"`. Tag-created filaments already carry the tag's
   average (§5.4), so this is usually present.
2. **The material table**, `source: "table"` — beside `MATERIAL_BED_TEMP`
   (`ops.py` `MATERIAL_EXTRUDER_TEMP`), in °C:

   | | | | |
   |---|---|---|---|
   | PLA 210 | PLA-CF 220 | PETG 240 | PETG-CF 250 |
   | ABS 250 | ASA 255 | HIPS 240 | PC 270 |
   | PA 270 | PA-CF 280 | PA6 275 | TPU 225 |
   | TPE 225 | PVA 200 | PP 235 | PPS 320 |
   | PET 230 | PET-CF 270 | | |

   PET and PET-CF (added 2026-11-25) are conservative values inside the
   ranges their makers publish (the sources are named in `ops.py`).

   **Lookup** (`ops.material_table_value`, the bed table the same way): the
   material, upper-cased and trimmed, matched exactly first; then the longest
   table name the material starts with, where what follows that name is a
   `-`, `+`, space or digit. So `PLA+` and `ABS-GF` fall back to `PLA` and
   `ABS`, `PET-CF17` to `PET-CF`, `PA6-CF` to `PA6` and `TPU95A` to `TPU`;
   `PCTG` is not `PC`. (Changed 2026-11-25: before, the fallback was only the
   part before the first `-`, `+` or space, so `PET-CF17` would have taken
   `PET`.)

   **User overrides:** the optional `material_temps` option of the component's
   `[openams_spoolman]` section, `NAME=TEMP` entries separated by commas or
   new lines (`material_temps: PLA=215, PETG=235`). It **replaces or adds**
   individual entries; everything it does not name keeps the built-in value.
   An entry that does not parse (not an integer, or outside 150-400) is
   **logged and skipped** — one typo never stops the component. The option is
   read once, in the component's constructor.
3. **Unknown otherwise** — a spool with no material, or a material not in
   the table. The command then carries no `TEMP` (`SOURCE=spool`), the host
   keeps `temp_c` `null`, and the macros use their own default; the material
   and the remaining percent still go, for the LCD screen (changed
   2026-11-11: before, such a bay was cleared). A spool's own value that the
   host could not hold (outside 150-400, not a number) is treated the same way
   and falls through to the table. An unlinked bay, a spool Spoolman has not
   told us about, and a spool with no material, no temperature and no weights
   send the bare command, which clears the bay.

The material pushed is the filament's `material` as Spoolman has it (trimmed,
at most 16 characters), or none.

**The remaining percent** (`REMAINING=`, added 2026-11-11) is the spool's
`remaining_weight` over its `initial_weight`, rounded to a whole percent and
kept within 0-100 (the §8 `remaining_pct`); it goes only when both weights
are known. It changes the command, so it is pushed like a new material: once
per whole percent, as the refresh of the linked spools (§6) brings Spoolman's
new weight. Only the printer LCD's "AMS status" screen shows it (C2 §6a); a
host that predates it ignores the argument.

**When it is pushed.** On every status pass the component works out each bay's
`(material, temp_c, source)` from the bay's link and the cached spool summary
(§6) and compares it with what it last sent for that bay; it sends only when
they differ. A bay that becomes unlinked is cleared once, and only when
something was sent before. **After a Klipper restart the host has forgotten
everything**, so `_handle_klippy_ready` tells the linker to forget what it sent
and the next pass pushes every bay again.

**Spoolman offline** the cached summary is used (§6); with no cached summary
nothing new is sent and the bay stays unknown. A G-code Klipper refuses is
logged and not recorded, so it neither breaks the pass nor silences the
retry. The refresh of the linked spools (§6) feeds the same comparison: an edit
made in Spoolman's web UI changes the cached summary, and the pass it asks for
pushes the new `(material, temp_c, source)`.

### 7.4.1 Slicer filament list (`lane_data`)

OrcaSlicer's "sync filaments from printer" reads Moonraker's database
namespace `lane_data` (`GET /server/database/item?namespace=lane_data`), the
layout AFC publishes. The component keeps it in step with each tool. Option
`publish_lane_data` in `[openams_spoolman]` (default `True`; `False` writes
nothing and registers no namespace).

- One lane per host group, in tool order, under the key `lane<N>` with
  N = tool number + 1. The tool number is the digits ending the group name
  (`T3` is 3), else the group's position.
- Each lane is `{"lane": "<tool number, a string>", "color": "#RRGGBB",
  "material", "bed_temp", "nozzle_temp", "name", "vendor", "spool_id"}`,
  plus `"filament_id"` when the spool's filament has an `orca_filament_id`
  extra (§5.1). OrcaSlicer picks the filament preset with that id; without
  one it picks a system preset by material.
- The bay that represents a group is the bay it has loaded on its lane, else
  its `next_bay`. Its linked spool supplies material, colour, name, vendor and
  id. `nozzle_temp` follows §7.4 (spool value, then the material table, then
  the group's `next_filament_temp_c`); `bed_temp` is the spool's
  `settings_bed_temp`, else `MATERIAL_BED_TEMP`, else 0.
- No bay or no linked spool: the lane is published with `material: ""`.
- A lane is written only when its content differs from what the namespace
  holds (read once after the component starts), so a spool changed in
  Spoolman's web UI reaches the slicer through the refresh of §6 and the pass
  it asks for; lanes of groups that no longer exist are deleted. A database error is logged once and never fails
  the status pass.

### 7.5 A unit's stored filament setting

Some units store, per bay, the filament they report for a spool whose tag they
do not read, such as a cardboard spool (`capabilities.tray_write`, C1 §4.7.2),
the way a printer lets the user pick a filament for a tray. **Spoolman is the
source of truth**: with `settings.sync_unit_tray_info` on (the default), the
component writes the linked spool's filament into the unit with
`OAMSM_SET_TRAY_INFO` (C3 §4) when the two differ. `tray.py` holds the mapping
and the policy.

**The setting** (`tray.setting_for`), from the cached spool summary (§6):

| Field | From the spool | Otherwise |
|---|---|---|
| `code` | the filament's `filament_code` extra (§5.1), upper-cased, when it is 1-6 printable ASCII characters without spaces | the unit's own code while the material is unchanged, else the table below |
| `material` | the filament's `material`, printable ASCII only, upper-cased, the first 8 characters | none: a filament without a material is never written |
| `color_rgba` | the filament's `color_hex` as `0xRRGGBBFF` (an 8-digit `RRGGBBAA` keeps its alpha) | the unit's own colour while the material is unchanged, else `0` (no colour) |
| `nozzle_min_c`, `nozzle_max_c` | the filament's `settings_extruder_temp` ±10 °C, kept within 150-400, when it is a temperature the host accepts (§7.4) | the unit's own range while the material is unchanged, else the table below |

**The default table** (`tray.MATERIAL_DEFAULTS`, the one place it is kept) is a
**best-effort default**: Bambu's generic filament codes and a common nozzle
range. Looked up like §7.4's table: the exact material, then the part before
the first `-`, `+` or space.

| Material | Code | Nozzle °C |
|---|---|---|
| PLA | GFL99 | 190-230 |
| PLA-CF | GFL98 | 190-230 |
| PETG | GFG99 | 220-260 |
| ABS | GFB99 | 240-280 |
| ASA | GFB98 | 240-280 |
| TPU | GFU99 | 200-240 |
| PA | GFN99 | 260-300 |
| PC | GFC99 | 260-300 |
| PVA | GFS99 | 190-230 |

A material the table does not know takes `GFL99`, and a range from §7.4's
extruder table ±10 °C (with the `material_temps` overrides), else PLA's.
Keeping the unit's own code and range for an unchanged material means a write
never replaces a more specific code (for example a vendor's own) with a generic
one, and a default never causes a write by itself.

**When it is written** (`tray.TraySync`, on every status pass, per bay):

- **Eligible bays only:** the unit has `capabilities.tray_write` and
  `tray_info`, the setting is on, the bay is `ready` and linked, the bay's tag
  is the unit's own `unit_summary` or none, and the spool is not one Spoolman
  knows by a tag (`tray_uid` or `card_uids`, which the unit reads itself). A
  tag is authoritative: nothing is ever written for it. An empty bay is never
  written.
- **On a Spoolman-side change only:** a new link, a re-link, or a change of
  the spool's material, colour, `filament_code` or `settings_extruder_temp`
  (an edit through §9 at once; an edit made in Spoolman itself when the
  component re-reads the linked spool: the refresh of §6 for every linked
  spool, within `refresh_interval`, and for a bay of this kind also on its own
  every 60 s). A link that the unit's own
  report made (`link_source: tag`, §4.1) is taken as already in step: the unit
  holds the filament that decided it, so it is written only after the spool
  changes.
- **Only when different:** the setting is compared with the bay's current
  summary (code, material, colour and range); equal means nothing to do. No
  summary at all (no tag read) is different.
- **Debounced and bounded:** a change waits 2 s (and while the bay is
  `positioning`), then is written; while the unit still reports something
  else the write is repeated 30 s later, at most **3 times per change**, then
  the bay shows `failed` until the spool changes again. A refusal the host
  reports as `invalid_field` (C1 §4.7.2) is never repeated. A setting the unit
  holds after it was in step is left alone (`kept`) until the spool changes,
  so a deliberate manual write is not undone.
- **No loop:** before each write the component records it per bay (§4.1, "A
  setting the component wrote"), so the unit's re-delivered `ams_tray_info` is
  neither a new spool for the linking flow nor a new change for this policy.

The component asks Moonraker for a pass when a debounce or a retry is due,
since the host's status may not change meanwhile.

**On request:** `OAMSM_SET_TRAY_INFO OAMS=<unit> BAY=<n> [SPOOL=<id>]` (C3 §4)
calls the component's remote method `openams_spoolman_tray_write` (`unit`,
`bay`, `spool_id`), which reads the spool, maps it against the bay's current
summary, records the write and sends the explicit form, whatever the sync
policy says. A failure on the component's side goes to the console.

## 8. The component's status object

`schemas/openams_spoolman_status_v1.schema.json`. **RESOLVED (design
review, C2 4/7): this object now also carries the spool summary** that used to
be proposed for `oams_manager`/`openams_ui` (material, color, vendor,
remaining), per bay, since Spoolman — not the host — owns those facts:

```json
{"schema_version": 1, "spoolman_online": true, "edit": true,
 "edit_temps": true, "materials": true, "stop": true, "queued_writes": 0,
 "bays": {"oams1-2": {"state": "pending_confirmation", "spool_id": 21,
                      "source": "tag", "pending_confirmation": true, "error": null,
                      "spool": {"material": "PETG", "color_hex": "000000",
                                "vendor": "Bambu Lab", "remaining_g": 1000,
                                "remaining_pct": 100, "initial_g": 1000,
                                "flow_k": null}}}}
```

| Key | Note |
|---|---|
| `spoolman_online` | ARCHITECTURE §5 C4 |
| `edit` | `true` when the component serves the edit endpoint (§9); additive, so a UI that finds it absent or false hides its edit controls |
| `edit_temps` | `true` when the edit endpoint takes `extruder_temp` and `bed_temp` (§9); additive (2026-11-25), so a UI that finds it absent or false does not ask for them. An older component ignores them anyway, as it ignores every parameter it does not know |
| `materials` | `true` when the component serves the materials list (§9.3); additive (2026-11-25). Without it a UI may read Spoolman's list itself (`server.spoolman.proxy` `GET /v1/material`), without the temperatures |
| `stop` | `true` when the component serves the stop route (§9.1); additive, so a UI that finds it absent or false hides its Stop button's sequence stop |
| `queued_writes` | the write queue's depth (§6) |
| `bays.<unit>-<bay>.state` | §3 |
| `.spool_id`, `.source` | the link as the component last applied it; the host's `bays[i].spool_id`/`link_source` is authoritative |
| `.pending_confirmation` | true exactly in `pending_confirmation` (the schema enforces it) |
| `.error` | human text for the last failure, else null |
| `.tray_sync` | **additive, optional (§7.5).** Present only on a bay §7.5 keeps in step: `{state, error}`, `state` one of `in_sync` (the unit holds the spool's filament), `pending` (a write waits, or was sent and its report is awaited), `kept` (the unit holds another setting that is left alone: it decided the link, or it changed after the bay was in step, and the spool has not changed since), `failed` (the writes for the spool's latest change did not take); `error` the last write's failure, else null |
| `.suggestions` | **additive, optional (§4.1, §4.2).** Present only on an `unlinked` bay: whose unit-decoded tag matches several spools (§4.1), or whose tag no spool claims while an archived spool or a spool made from the spool's other tag may be it (§4.2 steps 5, 6; `error` then says which: "Archived spool #7 …", "Same spool as #12? …"). Up to ten `{spool_id, material, color_hex, vendor, remaining_g, location}` entries a UI may offer; the user's answer is an ordinary manual link (`OAMSM_SET_BAY_SPOOL … SOURCE=manual`). Absent otherwise |
| `.spool` | the linked spool's summary (material, color_hex, vendor, remaining_g, remaining_pct), or null when unlinked/resolving/not yet known — the display merges this with `openams_ui <unit>` (C2 §6). It is Spoolman's data as last read (a tag read, an edit through §9, or the refresh of §6), never the tag's |
| `.spool.initial_g` | the spool's `initial_weight`, else the filament's nominal `weight`, else null; a UI prefills the edit form's initial weight from it (§9). Additive |
| `.spool.flow_k` | the spool's `extra.flow_k` pressure advance, decoded exactly as §7.2 applies it, so a value that is not a number is null; a UI prefills the edit form's pressure advance from it (§9). Additive |

The summary the component caches also carries the spool's own
`settings_extruder_temp` as `extruder_temp`, which §7.4 works from. It is a
working value, not a §8 field: it appears in this object only when the spool
carries a temperature, so the schema's named keys stay exact. Two more working
values serve §7.5 the same way, each present only when there is one to say:
`filament_code` (the filament's extra) and `tagged: true` (the spool has a
`tray_uid` or `card_uids`).

The cache (§6) also keeps, per bay, the filament setting the component last
wrote into the unit and the spool it came from (§4.1, §7.5).

Served as a Moonraker endpoint and pushed as a notification on every change.
**RESOLVED (review, C4 12): the draft's proposed names are
accepted:** `GET /server/openams_spoolman/status`
(`server.openams_spoolman.status`), `POST /server/openams_spoolman/confirm`
(the §5.8 endpoint), `POST /server/openams_spoolman/edit` (§9),
`GET /server/openams_spoolman/duplicates` and
`POST /server/openams_spoolman/merge` (§9.2),
`GET /server/openams_spoolman/materials` (§9.3), and
`notify_openams_spoolman_status`, registered with an
explicit notification name (Moonraker's default-from-event-suffix pattern,
e.g. `spoolman:active_spool_set` → `notify_active_spool_set`,
`moonraker:89-91`, would be too generic here).

Examples: `examples/c4/openams_spoolman_linked.json`, `_resolving.json`,
`_pending_confirmation.json`, `_offline.json` (and `_materials.json`, the
§9.3 list, `schemas/openams_spoolman_materials_v1.schema.json`); regenerate with
`docs/contracts/tools/gen_examples.py` after any schema change.

## 9. Editing a spool from a UI

A UI sets a bay's material, color, vendor, weights, pressure advance and the
filament's temperatures through one component endpoint, so nobody has to edit
Spoolman by hand. The status object advertises it with `"edit": true`, and the
temperatures with `"edit_temps": true` (§8).

**JSON-RPC** `server.openams_spoolman.edit` (HTTP
`POST /server/openams_spoolman/edit`).

| Param | Type | Rule |
|---|---|---|
| `unit` | string, required | the openams unit name, e.g. `"oams1"` |
| `bay` | integer, required | 0-based bay index in that unit |
| `material` | string | 1 to 32 characters |
| `color_hex` | string | exactly 6 hex digits, no `#`, any case; stored lowercase |
| `vendor` | string | 1 to 64 characters |
| `remaining_weight` | number | grams, 0 or more |
| `initial_weight` | number | grams, more than 0 |
| `flow_k` | number | pressure advance, 0 to 2; stored in the spool's `extra.flow_k`, encoded as §5.1 and §7.2 read it |
| `extruder_temp` | integer | °C, 150 to 400 (the range the host holds, §7.4); the filament's `settings_extruder_temp`. Additive, `edit_temps` (2026-11-25) |
| `bed_temp` | integer | °C, 0 to 150; the filament's `settings_bed_temp`. Additive, `edit_temps` (2026-11-25) |

At least one of the eight optional fields is required. Other keys are ignored,
so a UI may send `extruder_temp` and `bed_temp` to an older component, which
drops them; a UI that honors `edit_temps` does not offer them there.

**Temperatures** are a filament's, and a filament is never modified, so they
choose the filament exactly as `material`, `color_hex` and `vendor` do: a
filament matches only when it holds the temperatures given (any not given do
not count), and a new one carries them, over the material's defaults. A UI
asks for them when the material has no temperature of its own: one the
host's table does not give (§7.4, with `material_temps`; §9.3 lists it per
material), typically a type the person typed. A material the table knows
needs none: `PET-CF17` takes `PET-CF`'s.

**Result:** `{"spool_id": <int>, "created": <bool>, "bay": <this bay's entry>}`,
where `bay` is exactly the entry `bays.<unit>-<bay>` of the status object (§8)
after the change.

**Bay is linked** (the host's `oams_manager` status has a `spool_id` for it):
- `remaining_weight`, `initial_weight` and `flow_k` PATCH the spool (§5.1).
- `material`, `color_hex`, `vendor`, `extruder_temp` and `bed_temp` **never
  modify a filament**, since other spools may share it. The component finds or creates the filament with the
  resulting vendor, material and color (vendor by §5.3, filament as §5.4 but by
  those three fields), then PATCHes the spool's `filament_id`. A new filament
  carries the current filament's diameter and weight; with the material
  unchanged it also carries the name, density and temperatures, and with a new
  material those come from the material defaults.
- `created` is `false`.

**Bay is not linked but holds a spool** (`ready`): the component creates the
vendor (default `"Generic"`), the filament (`material` is required; `color_hex`
defaults to none), and the spool (`initial_weight` default 1000 g,
`remaining_weight` default the initial weight; the temperatures given, else
none for the extruder and the material's bed default), with `location` set to
`"<unit>-<bay>"` (§5.1), then links it:

```
OAMSM_SET_BAY_SPOOL OAMS=<unit> BAY=<bay> SPOOL=<id> SOURCE=manual
```

`created` is `true`. The link is shown in the result and the notification
at once; the host's own status then repeats it.

**Errors** are JSON-RPC errors whose message a person can read and that names the
field or bay:

| Case | Message (HTTP status) |
|---|---|
| a bad value or missing param | names the field, e.g. `flow_k must be between 0 and 2` (400) |
| unknown unit or bay | `unknown unit 'oamsX'`, `oams1 has no Spool 9` (404) |
| empty bay | `no spool in oams1 Spool 1` (409) |
| create without a material | `material is required to add a spool to oams1 Spool 1` (400) |
| Spoolman unreachable | `Spoolman is offline` (503); nothing is queued |
| Spoolman refuses | `Spoolman refused the change: <its message>` (502) |

**No half edit.** Validation and every read come first. A linked bay changes in
one spool PATCH, so it applies whole or not at all; the only earlier writes are a
vendor or filament that nothing uses yet, which a retry reuses. Weights go out
as `initial_weight` plus `used_weight`, so Spoolman cannot apply them in a
different order; `remaining_weight` may not exceed the initial weight, and an
`initial_weight` alone keeps the remaining weight. An unlinked bay creates the
spool in one request, then links it; if the host refuses the link the new spool is
deleted again. A connection lost between those two steps is the one case where
a spool with a `location` and no link can remain.

**After success** the component refreshes that bay's summary, ends
`pending_confirmation` when `remaining_weight` was given (the weight is now
known), and sends `notify_openams_spoolman_status`, so every UI updates at once.

### 9.1 Stopping the running sequence from a UI

A display's one Stop button stops the **whole** running sequence (home, heat,
cut, retract, feed and the user's hooks), not only the firmware load or
unload. G-code cannot do that, because a command queues behind the macro it
is meant to interrupt, so the component forwards to Klipper's `openams/stop`
webhook (C3 §4), which runs in the reactor while a macro waits. The status
object advertises the route with `"stop": true` (§8).

**JSON-RPC** `server.openams.stop` (HTTP `POST /server/openams/stop`).

| Param | Type | Rule |
|---|---|---|
| `lane` | string, optional | the FPS lane to stop; without it every lane that is running a sequence is stopped |

**Result** (Klipper's answer, unchanged): `{"result": "stopping"}` when at
least one lane was running a sequence, else `{"result": "nothing running"}`
(also for an unknown lane). It never errors for "nothing to stop", so a UI may
send it unconditionally. The step that was running ends failed and the lane's
`message` is `Stopped by the user` (C2 §5.3).

### 9.2 Duplicate spools: report and merge

Two Spoolman spools for the two tags of one spool (made before this component
kept the tray UUID, by another tool, or by hand) are **reported, and merged
only by the owner's explicit, confirmed command** (§4.5). Nothing merges on its
own: the two may have separate usage histories and remaining weights.

**Report.** JSON-RPC `server.openams_spoolman.duplicates` (HTTP
`GET /server/openams_spoolman/duplicates`), no params, read only, one
`GET /v1/spool`:

```json
{"duplicates": [
  {"spools": [12, 15], "reason": "other_tag",
   "tray_uid": "00ff11ee22dd33cc44bb55aa66997788", "uid": "11AA22BB"},
  {"spools": [3, 9], "reason": "shared_tray",
   "tray_uid": "0123456789abcdef0123456789abcdef", "uid": null},
  {"spools": [4, 7], "reason": "shared_uid", "tray_uid": null,
   "uid": "55EE66FF"}],
 "without_tray": [12, 21], "invalid_tray": [30]}
```

`without_tray` and `invalid_tray` are the migration report: the non-archived
spools that list a tag UID but hold no tray UUID (the next read of that tag
completes them, §4.2 step 4; until then their other tag is only suggested,
step 6), and those whose `tray_uid` is not a tray UUID (blank or malformed: it
never matches a tag, and is replaced when a read backfills it).

| `reason` | Meaning |
|---|---|
| `other_tag` | found by a read: spool `spools[0]` was matched by the tag's UID (`uid`) and has no tray UUID, while `spools[1]` holds the tag's `tray_uid` (§4.2 step 4). Kept with the cache (§6) while it stays true |
| `shared_tray` | two non-archived spools hold one valid tray UUID |
| `shared_uid` | two non-archived spools list one tag UID |

Each unordered pair appears once. Errors: `Spoolman is offline` (503),
`Spoolman refused the request: …` (502).

**Merge.** JSON-RPC `server.openams_spoolman.merge` (HTTP
`POST /server/openams_spoolman/merge`):

| Param | Type | Rule |
|---|---|---|
| `keep` | integer, required | the spool that stays (normally the one with the usage history) |
| `merge` | integer, required | the spool that is archived; not `keep` |
| `confirm` | boolean, default `false` | only `true` writes; anything else answers what would be written and changes nothing |

**Result:** `{"keep", "merge", "card_uids": [<the union, sorted>], "tray_uid":
<the one tray UUID or null>, "relink": [<bay keys linked to merge>],
"confirmed": <bool>}`.

With `confirm: true`, in this order: the kept spool gets the union of both
`card_uids` and the tray UUID (its own, else the other's); the other spool is
archived with `card_uids`, `tray_uid` and `location` cleared (an archived spool
that still listed a UID would win §4.2 step 1 if archived spools were ever
included); each bay the host links to the archived spool is relinked to the
kept one with the same source (`OAMSM_SET_BAY_SPOOL … SOURCE=<tag|manual>`) and
its `location` mirrored; the report forgets pairs with the archived spool, and
`notify_openams_spoolman_status` goes out. Weights and usage are not touched.
A failure after the first write leaves both spools listing the UIDs, which the
report still shows and a second merge finishes.

Errors: a bad or missing id, or `keep` equal to `merge` (400); `Spoolman has no
spool …` (404); the two hold different tray UUIDs (they are two spools), or
`keep` is archived (409); `Spoolman is offline` (503, nothing queued);
`Spoolman refused the merge: …` (502).

### 9.3 The materials a UI offers (added 2026-11-25)

A UI's edit form offers the common types it carries, and beside them every
material Spoolman already holds, so a type someone added once (`PET-CF17`) is
one choice from then on, on every display. The status object advertises the
list with `"materials": true` (§8).

**JSON-RPC** `server.openams_spoolman.materials` (HTTP
`GET /server/openams_spoolman/materials`), no params, read only.

**Result:** `{"materials": [{"name": "PET-CF17", "extruder_temp": 270},
{"name": "PLA", "extruder_temp": 210}, {"name": "Unobtanium",
"extruder_temp": null}]}` (`schemas/openams_spoolman_materials_v1.schema.json`,
`examples/c4/openams_spoolman_materials.json`):

- the names are Spoolman's `GET /v1/material` (every filament's material), or,
  from a Spoolman too old to serve it (404), the materials of its filaments
  (`GET /v1/filament`);
- each name once, ignoring case and spaces (the first spelling is kept),
  sorted without case; a blank name, or one longer than the 32 characters the
  edit takes (§9), is left out;
- `extruder_temp` is the temperature §7.4 would give a spool of that material
  from the table (the built-in one with `material_temps` over it, matched by
  the lookup rule there), or `null` when it gives none. A UI asks for a
  temperature when it saves a spool of a material whose entry is `null`, and
  for a type it has no entry for.

Nothing is cached: the list is read from Spoolman on every call. A UI reads
it when the status says `materials` (on start, and again after an edit,
which may have added one). Errors: `Spoolman is offline` (503); `Spoolman
refused the material list: …` (502).

## 10. Open questions

Every item the design review resolved is marked **RESOLVED** inline
above, next to the field or behavior it settles, rather than repeated here.
What remains open:

1. **Removal of an untagged manual link** (§3): kept while the lane is in a
   runout or the bay is loaded, loading or unloading; cleared on the first empty
   read afterwards (the empty spool's identity is not retained). **RESOLVED
   (F-4); see §3.**
2. **Usage split at a runout reload** (§7.2): the error is within H4's "usage
   splits correctly" acceptance; the bound is recorded in §7.2. **RESOLVED
   (F-4).**
3. **Links made in the Spoolman web UI** (a spool's `location` set to a bay,
   gap analysis step 3): **not in v1** (C2 17); it needs a Spoolman watcher,
   since Moonraker's `[spoolman]` relays only deletions of the active spool
   (`moonraker:201-209`), not arbitrary spool edits. Listed as future work.
