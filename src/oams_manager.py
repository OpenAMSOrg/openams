# OpenAMS Manager — the system adapter
#
# Copyright (C) 2025-2026 JR Lomas <lomas.jr@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# The manager is the thin Klipper-facing layer of the system. It builds the FPS
# lane topology from config, owns the runtime (the store + effect executor),
# exposes the OAMSM_* gcode commands and webhooks, and drives the monitor tick.
# All decision logic lives in the pure reducer (oams_state.py); all side effects
# run in the runtime (oams_runtime.py).

import contextlib
import inspect
import json
import logging
import os
import sys
import threading

# install.sh links each module into klippy/extras when it runs, and an update
# is only a git pull: a module a later release added has no link of its own, so
# the package also looks for siblings in this file's checkout (install.md).
if __package__:
    _CHECKOUT = os.path.dirname(os.path.realpath(__file__))
    if _CHECKOUT not in sys.modules[__package__].__path__:
        sys.modules[__package__].__path__.append(_CHECKOUT)

from . import oams_state as S
from . import oams_topology as T
from . import ams_family
from . import oams_config_io
from . import oams_ext
from .oams_runtime import Runtime
from .openams_ui import OpenAMSUIProjection
from .openams_screen import OpenAMSScreen
try:
    from . import cyberbrick        # the CyberBrick kit, where it ships
except ImportError:                 # pragma: no cover
    cyberbrick = None
# The AMS numbering reset asks the Cortex Bridge relay; its definitions
# (cortex_bridge/ams_reset.py) live at the root of this checkout and need
# nothing but the standard library.
_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _ROOT not in sys.path:
    sys.path.append(_ROOT)
try:
    from cortex_bridge import ams_reset as ams_reset_protocol
except Exception:                   # pragma: no cover
    ams_reset_protocol = None

# A managed follower may acknowledge command admission before its service has
# physically applied the direction. Keep toolhead motion behind a finite gate.
FOLLOW_CONFIRM_TIMEOUT = 2.0
FOLLOW_CONFIRM_POLL = 0.05
# OAMSM_HEAT_WAIT polls the heater this often (seconds of reactor time).
HEAT_WAIT_POLL = 0.5
# Delays before each further forward-follower retry (a try follows each);
# the first try is immediate. Bounded: len + 1 tries in all.
FOLLOWER_RETRY_BACKOFF = (5.0, 15.0, 45.0)
# A forward follower the unit turned down during a print (Busy while it
# still stops its previous follow, about 500 ms) is tried again this soon,
# then on the backoff.
FOLLOWER_BUSY_RETRY_S = 1.0
# A Cortex Bridge refuses its firmware update while an AMS is busy, and an
# armed follower on a loaded lane counts; the manager re-arms a stopped one
# within seconds. OAMSM_UPDATE_HOLD keeps every follower off for the update;
# a hold nobody released ends by itself after this long.
UPDATE_HOLD_MAX_S = 600.0
# With `follower_standby: True`, a unit whose bridge reports the reworked
# standby (Cortex Bridge firmware 43) rests its follower
# while Klipper's idle_timeout reads Idle (the motors off) and no print is
# printing or paused. The manager arms it again as soon as the printer leaves
# Idle, and at every print start and resume, and sends it again this often
# while it is wanted armed, so the unit never rests it on its own then (its
# own rest comes after 30 minutes without one). A refused standby is tried
# again after FOLLOWER_REST_RETRY_S.
FOLLOWER_REFRESH_S = 600.0
# The fast arming that follows idle_timeout leaving Idle waits this long for
# a monitor tick that is busy with a unit to finish.
FOLLOWER_ARM_BUSY_RETRY_S = 0.02
# OAMSM_RESET_AMS_IDS waits this long for the relay to say whether the bridge
# took the reset; what follows is reported as it comes.
AMS_RESET_ANSWER_WAIT_S = 15.0
# How often the relay's status file is read for printer.oams_manager.ams_reset:
# whether the bridge can reset, and, during a reset, which AMS are back.
AMS_RESET_POLL_S = 10.0
AMS_RESET_FAST_POLL_S = 1.0
FOLLOWER_REST_RETRY_S = (30.0, 120.0)
STOPPED_TEXT = S.STOPPED_TEXT

# FPS change (as a fraction of full compression) that republishes a
# lane's pressure reading in the UI API v1 status, so ADC noise around one
# value does not resend the lanes on every poll.
PRESSURE_DEADBAND = 0.02

# A lane's host FPS reading and the loaded unit's own reading of the same
# buffer are sampled once a monitor tick while the lane sits loaded and idle.
# Consecutive samples where the two sum to about 1 while disagreeing well
# beyond noise mean the [fps] `reversed:` option is set the wrong way round for
# the sensor wired to that pin: the firmware loads correctly (it uses its own
# value) but every UI draws the pressure backwards.
FPS_ORIENTATION_SAMPLES = 10
FPS_ORIENTATION_SUM_TOLERANCE = 0.15
FPS_ORIENTATION_MIN_DELTA = 0.3

# Bambu's generic filament code by material, for a filament setting written
# without CODE= (OAMSM_SET_TRAY_INFO). It mirrors the code column of
# MATERIAL_DEFAULTS in moonraker/openams_spoolman/tray.py (Moonraker's process
# cannot share the module); keep the two equal.
GENERIC_FILAMENT_CODES = {
    "PLA": "GFL99", "PLA-CF": "GFL98", "PETG": "GFG99", "ABS": "GFB99",
    "ASA": "GFB98", "TPU": "GFU99", "PA": "GFN99", "PC": "GFC99",
    "PVA": "GFS99"}


def report_gcode_errors_once(gcode):
    """Klipper reports a gcode error at every nested script it passes
    through: each run_script_from_command reports it, then raises it on. An
    unload failure raised under OPENAMS_UNLOAD, OAMSM_TOOLCHANGE,
    SAFE_UNLOAD_FILAMENT and _OAMS_FINISH_UNLOAD showed five times. Each
    error is reported once, where it is first caught; the levels it is
    raised through stay quiet. A new error, even with the same text, is
    reported, and so is anything reported outside an except block."""
    original = getattr(gcode, "_respond_error", None)
    if not callable(original) or getattr(original, "_oams_once", False):
        return False
    last = [None]

    def respond_error(msg):
        exc = sys.exc_info()[1]
        # The last error itself is kept, not its id: a freed error's id can
        # come back on the next one, which would then go unreported.
        if exc is not None and exc is last[0]:
            return
        last[0] = exc
        return original(msg)

    respond_error._oams_once = True
    gcode._respond_error = respond_error
    return True


def generic_filament_code(material):
    """The table's code for a material: the exact name, then the part before
    the first "-", "+" or space; else the generic PLA code."""
    name = str(material or "").strip().upper()
    if name in GENERIC_FILAMENT_CODES:
        return GENERIC_FILAMENT_CODES[name]
    for index, char in enumerate(name):
        if char in "-+ ":
            return GENERIC_FILAMENT_CODES.get(name[:index], "GFL99")
    return "GFL99"


# Latched firmware fault names the C2 §5.7 table classifies `pause`; every
# other latched fault (the table's `stop` row plus the unclassified ones,
# which withhold motion) is `stop`.
PAUSE_FIRMWARE_FAULTS = frozenset((
    "motion_timeout", "motion_stalled", "follower_buffer_invalid",
    "follower_filament_lost", "follower_starved", "follower_stalled",
    "follower_timeout", "lane_obstructed", "rfid_tag_error"))

# `lane_obstructed`: an idle lane whose hub sensor reads filament while its
# feeder inlet sensor does not. A continuous filament cannot read that way;
# the usual cause is a broken piece left in the lane, which the unit would
# otherwise try to retract without end.
LANE_OBSTRUCTED_TEXT = (
    "Bay %s: the hub sensor sees filament but the feeder inlet does not. "
    "Most likely a broken piece of filament is stuck in this lane; remove "
    "it, then press Clear errors.")

# `rfid_tag_error`: the unit raised an error for a spool tag it rejected (a
# tag written by hand, without the maker's signature). The unit keeps
# reporting it after a clear; removing the tag and power-cycling the unit
# ended it.
RFID_TAG_ERROR_TEXT = (
    "RFID Tag Error: the unit rejected a spool's RFID tag. Remove the tag, "
    "power-cycle the unit, then press Clear errors.")

# Latched firmware fault names the C2 §5.7 table classifies `info`: reported,
# cleared with clear_fault, and never a reason to withhold motion.
INFO_FIRMWARE_FAULTS = frozenset(("dryer_start_refused",))

# [oams_manager] pause_idle_timeout: 48 hours.
PAUSE_IDLE_TIMEOUT_DEFAULT = 172800.

# `dryer_start_refused`: the unit acknowledged a dryer start and kept
# reporting "off", or (bridge firmware 12) the bridge saw filament in the hub
# and did not send it. Its heater never ran. An AMS 2 Pro refuses while
# filament is past its feeder (in the hub) or loaded; filament resting at the
# feeders is fine.
DRYER_START_REFUSED_TEXT = (
    "The dryer did not start. This unit does not dry while filament is "
    "loaded or past its feeder, in the hub: unload it back to the feeder, "
    "press Clear errors, then start the dryer again.")

# Appended to a firmware fault's text when the last Reset could not clear it:
# the cases left (an AMS that keeps its own error, a unit stuck reporting
# motion on an older bridge) end only with the unit's power.
CLEAR_STUCK_TEXT = (
    "Clear errors did not clear it: power the AMS off and on, then press "
    "Clear errors again.")

# Lane messages that leave a lane fault entry (C2 §5.7, the lane `pause` row).
LANE_FAILURE_MESSAGES = frozenset((
    "load failed", "unload failed", "reload failed", "calibration failed",
    "no spare spool", "ptfe_length uncalibrated",
    "spare spool is not calibrated", "auto reload off"))

# C2 §4.9's D3 defaults, the policy switches every v2 status carries. H7
# reads each from the manager's own config section at startup and persists
# changes made by OAMSM_SET_OPTION (C3).
SETTING_DEFAULTS = {
    "read_tag_on_insertion": True, "read_tags_at_startup": True,
    "auto_reload_on_runout": True, "auto_create_spoolman_spools": True,
    "apply_pa_on_load": False, "sync_unit_tray_info": True}

# The openams_spoolman remote method OAMSM_SET_TRAY_INFO calls to write a
# Spoolman spool's filament into a unit (C3 §4, C4 §7.5): the host never
# talks to Spoolman itself.
TRAY_WRITE_REMOTE_METHOD = "openams_spoolman_tray_write"
# The nozzle range a written filament setting may name (C3 §4), the same
# range OAMSM_SET_BAY_FILAMENT accepts.
TRAY_TEMP_MIN_C = 150
TRAY_TEMP_MAX_C = 400

# The Stop entries of the printer's LCD menu (oams_menu.cfg): OpenAMS › Stop,
# and the "Stop OpenAMS" row at the top of the main menu while a sequence
# runs. Klipper's menu sends this event when an entry is opened, from the
# reactor like a webhook, so it can stop a running sequence that a G-code
# command would wait behind.
MENU_STOP_EVENT = "menu:__main __openams __stop:populate"
MENU_STOP_EVENTS = (MENU_STOP_EVENT, "menu:__main __oams_stop:populate")
# Stock LCD menu entries that move the extruder by a raw distance, outside
# OpenAMS: the Filament list ("Load Fil." is G1 E50, "Unload Fil." G1 E-50)
# and Move E. Where OpenAMS runs they are taken out of the menu at ready,
# unless the owner's config defines the entry or adds entries under it.
STOCK_RAW_EXTRUDE_MENU = (
    "__main __filament",
    "__main __control __move_10mm __axis_e",
    "__main __control __move_1mm __axis_e",
    "__main __control __move_01mm __axis_e")

# HelixScreen UI API v1 (docs/UI_API.md): a small, versioned status/command
# contract for native UIs, independent of AFC and of any particular OAMS
# family. api_version is bumped on any meaning change of an existing field.
UI_API_VERSION = 1
UI_API_SCHEMA = "openams.manager"

# The four klipper-mmu ops an AMS unit has no counterpart for (C5 §7.1),
# each published as a per-unit OAMS_* command the UIs already address a unit
# by, and as the action token a UI offers it under (C2 §5.6). Only a
# klipper-mmu family has them, and `home` only where the family has a
# selector to move.
MMU_UNIT_OPS = ("preload", "unpreload", "eject", "home")

# The AMS families, whose bay motion actions follow what the unit reports it
# offers (a capability-limited unit offers fewer).
AMS_FAMILIES = ("ams1", "ams2", "ams_ht")
MMU_UNIT_COMMANDS = (("OAMS_PRELOAD", "preload"),
                     ("OAMS_UNPRELOAD", "unpreload"),
                     ("OAMS_EJECT", "eject"),
                     ("OAMS_HOME", "home"))
MMU_UNIT_COMMANDS_HELP = {
    "OAMS_PRELOAD": "Stage a bay's filament to the hub (klipper-mmu)",
    "OAMS_UNPRELOAD": "Release a bay's staged filament (klipper-mmu)",
    "OAMS_EJECT": "Eject a bay's filament out of the unit (klipper-mmu)",
    "OAMS_HOME": "Home the selector (klipper-mmu, selector builds only)"}


class OAMSManager(oams_ext.ManagerHooks):
    def __init__(self, config):
        self.config = config
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        # C2 §4.9's policy switches, read once from this section and changed
        # at runtime by OAMSM_SET_OPTION (C3), which persists them back here.
        self.settings = {
            name: config.getboolean(name, default)
            for name, default in SETTING_DEFAULTS.items()}
        self.reload_before = config.getfloat("reload_before_toolhead_distance", 0.0)
        # How often the runout/health monitor runs. Defaulted so it need not
        # appear in the config; lower = snappier runout reaction, more CPU.
        self.monitor_interval = config.getfloat(
            "monitor_interval", S.MONITOR_INTERVAL, above=0.0)
        # Follower standby is off unless asked for, and then used only on a
        # unit whose bridge reports the reworked standby (Cortex Bridge
        # firmware 43). The first one (firmware 41 and 42) made an AMS 2 Pro
        # stop reacting to newly inserted filament between prints; it is
        # never used.
        self.follower_standby_enabled = config.getboolean(
            "follower_standby", False)
        self._ext_init(config)
        # H16: how long a load/unload waits for a unit to finish positioning a
        # freshly inserted spool before the reducer refuses it. Zero disables
        # the wait and leaves only the refusal.
        self.positioning_wait = config.getfloat("positioning_wait", 10.0,
                                                minval=0.)

        # UI-facing load/unload commands coordinate these printer-specific
        # extruder-only macros with the MCU-owned AMS motion. Keep them as bare
        # command names so arguments cannot accidentally inject another phase.
        # Both default to the macros oams_macros.cfg ships: _OAMS_TOOLHEAD_LOAD
        # (the toolchange's own reload) and _OAMS_TOOLHEAD_EJECT (heat, then
        # eject past the gears; a stock 30-40 mm UNLOAD_FILAMENT leaves the tip
        # in them), so a printer needs neither LOAD_FILAMENT nor UNLOAD_FILAMENT.
        self.toolhead_load_macro = self._macro_name(
            config, "toolhead_load_macro", "_OAMS_TOOLHEAD_LOAD")
        self.toolhead_unload_macro = self._macro_name(
            config, "toolhead_unload_macro", "_OAMS_TOOLHEAD_EJECT")
        # While a failed toolchange has the print paused, the idle timeout is
        # raised to this many seconds, so the heaters and motors stay on (and
        # the printer keeps its position) until someone comes. 0 leaves the
        # idle timeout alone.
        self.pause_idle_timeout = config.getfloat(
            "pause_idle_timeout", PAUSE_IDLE_TIMEOUT_DEFAULT, minval=0.)
        # File that runtime writeback (group edits, calibration results) is
        # written to — the OpenAMS config holding the [oams ...] and
        # [filament_group ...] sections. Defaults to oams.cfg next to the main
        # printer config; SAVE_CONFIG can't reach an included subfile, so the
        # plugin edits this file in place.
        self.openams_config_path = os.path.expanduser(config.get(
            "openams_config_path", self._default_config_path()))

        self._build_topology()
        # openams_ui projections (H5), one printer object per unit. Built here
        # and re-checked at ready, once family discovery has settled bays.
        self._ui_projections = {}
        self._register_ui_projections()
        # The LCD "AMS status" screen's object (C2 §6a): one for the printer.
        self.screen = OpenAMSScreen(self)
        self._register_screen()

        self.idle_timeout = None
        self.monitor_timer = None
        self._monitor_busy = False
        self._snapshot_refresh_due = {}
        self._snapshot_refresh_ok = {}
        self.ready = False
        self._startup_resync_pending = False
        # Lanes whose unknown follower the manager already tried to resolve
        # since this Klipper start (once per restart per lane).
        self._follower_rearm = {}
        self._follower_gave_up = set()
        self._failed_flows = set()
        self._print_was_active = False
        # UI API v1 (docs/UI_API.md): last published FPS pressure per lane,
        # so a reading is republished only once it moves by PRESSURE_DEADBAND.
        self._published_pressure = {}
        # Lanes whose running sequence the user asked to stop (openams/stop),
        # and the lanes that are inside an OAMSM_HEAT_WAIT right now.
        self._stop_requested = set()
        self._heat_waiting = set()
        # Toolchange recovery (docs/guide/macro-sequence.md): the failed
        # toolchange or unload on each lane, until a retry finishes it, an
        # unload backs it out, or the print it belongs to ends.
        self._toolchange_faults = {}
        # What a retry needs beyond the published fault (whether the failed
        # run had started its plan, whether its reload was confirmed), the
        # group each lane's last finished toolchange of the running print
        # loaded, and the idle timeout to put back after a pause.
        self._toolchange_notes = {}
        self._print_group = {}
        self._idle_timeout_saved = None
        # Consecutive inverse readings per lane, and the lanes already warned
        # about this Klipper session (_check_fps_orientation).
        self._fps_orientation_samples = {}
        self._fps_orientation_warned = set()

        # The store + effect executor. Each OAMS is bound so its firmware replies
        # become OpCompleted actions on its lane.
        self.runtime = Runtime(self.printer, list(self.fpss.keys()),
                               self.build_world, self.oam_by_idx.get)
        self.runtime.before_motion = self._wait_for_fault_clears
        for oam in self.oams.values():
            oam.bind_runtime(self.runtime, oam.fps_name)

        webhooks = self.printer.lookup_object("webhooks")
        webhooks.register_endpoint("openams/status", self._webhook_status)
        webhooks.register_endpoint("openams/cancel_load", self._webhook_cancel_load)
        webhooks.register_endpoint("openams/stop", self._webhook_stop)
        webhooks.register_endpoint("openams/topology", self._webhook_topology)

        self.register_commands()
        # The CyberBrick Time-lapse Kit behind a Cortex Bridge (optional;
        # inert without a relay, src/cyberbrick.py).
        config_error = getattr(config, "error", None)
        try:
            self.cyberbrick = None if cyberbrick is None else cyberbrick.load(
                config, self.printer, self.printer.lookup_object("gcode"))
        except Exception as exc:
            if isinstance(config_error, type) and isinstance(exc,
                                                             config_error):
                raise               # a bad cyberbrick_* option
            logging.exception("OpenAMS: the CyberBrick kit support did not"
                              " load")
            self.cyberbrick = None
        self.printer.register_event_handler("klippy:ready", self.handle_ready)
        self.printer.register_event_handler("klippy:shutdown",
                                            self._handle_shutdown)
        self.printer.register_event_handler("klippy:disconnect",
                                            self._handle_disconnect)
        self.printer.register_event_handler("gcode:command_error",
                                            self._handle_command_error)
        # The printer leaving Idle arms the followers that rest, before the
        # first move runs (_handle_idle_timeout_printing).
        self.printer.register_event_handler("idle_timeout:printing",
                                            self._handle_idle_timeout_printing)
        for event in MENU_STOP_EVENTS:
            self.printer.register_event_handler(event, self._menu_stop)
        # A newly loaded print file starts with no remembered group.
        self.printer.register_event_handler(
            "virtual_sdcard:reset_file",
            lambda *args: self._print_groups().clear())

    def _handle_command_error(self):
        """C2 §5.3 rule 6: a G-code command raised, so the macro running a plan
        died without sending FAILED=1 and the progress bar would otherwise sit
        on the step until the stale-plan rule drops it. The error is
        attributed to the current step of the running macro plan, but only when
        exactly one lane has such a plan: with none or several, guessing would
        fail the wrong one. A lane whose user asked to stop takes the stop
        effect first (_apply_stop), which fails its own step whatever the other
        lanes are doing. Never raises -- an event handler must not."""
        try:
            for fps in sorted(self._stop_requested):
                self._apply_stop(fps)
            lanes = self.runtime.get_state().lanes
            running = [fps for fps, lane in lanes.items()
                       if lane.stage_index is not None
                       and S._stage_macro_active(lane)]
            if len(running) != 1:
                return
            self.runtime.dispatch(S.StageFail(running[0]))
            self._note_flow_failure(running[0])
        except Exception:
            pass

    # ------------------------------------------------- failed-flow follower

    def _note_flow_failure(self, fps):
        """An OpenAMS flow on `fps` ended without DONE (a G-code error inside
        the plan, a stage reported failed, or the user's Stop). Klipper macros
        have no try/finally, so nothing else stops the follower the flow armed
        (a failed unload leaves the reverse follower running). Record it and
        stop it as soon as that is safe. Never raises."""
        try:
            self.__dict__.setdefault("_failed_flows", set()).add(fps)
            self._resolve_failed_flows()
        except Exception:
            logging.exception("OAMS: could not stop the follower of the"
                              " failed flow on %s", fps)

    def _resolve_failed_flows(self):
        """Stop the follower of every lane whose flow failed, once the lane is
        quiet. Deferred (kept pending) while a print job runs, so a follower is
        never stopped under a print that is still going, and while a firmware
        operation is still in flight (the unit manages its own follower then).
        A new plan on the lane makes the record stale and drops it."""
        pending = self.__dict__.get("_failed_flows")
        if not pending:
            return
        get_state = getattr(self.runtime, "get_state", None)
        if get_state is None:
            return
        printing = self._print_job_active(self.reactor.monotonic())
        for fps in sorted(pending):
            lane = get_state().lanes.get(fps)
            if lane is None or lane.following is False:
                pending.discard(fps)
                continue
            if S._stage_macro_active(lane) and lane.stage_index is not None:
                pending.discard(fps)         # a newer flow owns the follower
                continue
            if printing or lane.op in (S.OP_LOADING, S.OP_UNLOADING):
                continue
            pending.discard(fps)
            logging.warning("OAMS: lane %s: a flow failed; stopping its"
                            " follower", fps)
            self._stop_followers([fps])

    # --------------------------------------------------------------- topology

    @staticmethod
    def _macro_name(config, option, default):
        name = config.get(option, default).strip().upper()
        if (not name or name[0] not in "_ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                or not name.replace("_", "").isalnum()
                or not name.isascii() or name.startswith("OAMSM_")):
            raise config.error(
                "%s must name one non-OAMSM G-code macro (letters, digits,"
                " underscores only)" % option)
        return name

    def _default_config_path(self):
        """oams.cfg next to the main printer config, derived from Klipper's
        start args so it works regardless of the user's config directory."""
        try:
            main = self.printer.get_start_args().get("config_file")
        except Exception:
            main = None
        if main:
            return os.path.join(os.path.dirname(main), "oams.cfg")
        return "~/printer_data/config/oams.cfg"

    def _force_load_sections(self):
        """Instantiate every fps / oams / filament_group section up front so
        topology validation does not depend on Klipper's config load order.
        load_object is idempotent (returns the already-loaded object), and
        filament_group no longer cross-references OAMS at load time, so the
        order we load these in does not matter."""
        for section in self.config.get_prefix_sections(''):
            name = section.get_name()
            if (name == "fps" or name.startswith("fps ")
                    or name.startswith("oams ")
                    or name.startswith("klipper_mmu ")
                    or name.startswith("follower ")
                    or name == "filament_group"
                    or name.startswith("filament_group ")):
                self.printer.load_object(self.config, name)

    def _build_topology(self):
        self._force_load_sections()

        # Klipper object maps (objects can't live in the pure model). self.oams
        # is really "units by short name": OAMS units AND inline followers
        # present the same driver interface, so everything downstream (idx
        # maps, world builder, effects) treats them uniformly.
        self.fpss = {fps.fps_name: fps
                     for _name, fps in self.printer.lookup_objects(module="fps")}
        self.oams = {full.split()[-1]: oam
                     for full, oam in self.printer.lookup_objects(module="oams")}
        for full, observer in self.printer.lookup_objects(module="klipper_mmu"):
            unit = observer.get_openams_unit()
            if unit is not None:
                # The observer owns transport; only its explicitly configured
                # OpenAMS unit belongs in the shared topology/runtime.
                short = full.split()[-1]
                if short in self.oams:
                    raise self.config.error(
                        "OpenAMS configuration error: Duplicate unit name '%s'"
                        % short)
                self.oams[short] = unit
        followers = {full.split()[-1]: f
                     for full, f in self.printer.lookup_objects(
                         module="follower")}
        self._groups = {full.split()[-1]: g
                        for full, g in self.printer.lookup_objects(
                            module="filament_group")}

        # Validate all relationships in the pure model (raises with a clear,
        # user-facing message that we surface as a Klipper config error).
        oams_specs = [
            T.OamsSpec(name=short, idx=oam.oams_idx, fps=oam.fps_name,
                       family=getattr(oam, "device_family", "ams1"),
                       bays=getattr(oam, "bay_count", 4))
            for short, oam in self.oams.items()]
        oams_specs += [T.OamsSpec(name=short, idx=f.oams_idx, fps=f.fps_name,
                                  kind="follower")
                       for short, f in followers.items()]
        self.oams.update(followers)
        group_specs = [(short, list(g.bay_specs))
                       for short, g in self._groups.items()]
        try:
            self.topo = T.build_topology(list(self.fpss.keys()),
                                         oams_specs, group_specs)
        except T.TopologyError as e:
            raise self.config.error("OpenAMS configuration error: %s" % (e,))

        # Tell each OAMS its resolved lane (used by bind_runtime and requests).
        for short, oam in self.oams.items():
            oam.fps_name = self.topo.lane_of_oams(short)
        self._rebuild_derived()

    def _rebuild_derived(self):
        """(Re)compute the object-keyed maps the runtime/world/handlers use from
        the current topology. Called at build and after every runtime edit."""
        self.unit_name_by_idx = {
            oam.oams_idx: name for name, oam in self.oams.items()}
        by_idx = {oam.oams_idx: oam for oam in self.oams.values()}
        if hasattr(self, "oam_by_idx"):
            # Runtime holds the bound `dict.get` created during initial
            # construction. Keep that dictionary alive when firmware family
            # discovery rebuilds topology at ready.
            self.oam_by_idx.clear()
            self.oam_by_idx.update(by_idx)
        else:
            self.oam_by_idx = by_idx
        self.lane_oams = {lane: [self.oams[n] for n in self.topo.oams_on_lane(lane)]
                          for lane in self.topo.fps_names}
        self.group_lane = {}
        self.groups_by_lane = {lane: {} for lane in self.topo.fps_names}
        for gname in self.topo.groups:
            lane = self.topo.lane_of_group(gname)
            if lane is None:
                continue  # empty group (created at runtime, not yet populated)
            self.group_lane[gname] = lane
            self.groups_by_lane[lane][gname] = self.topo.group_bays_idx(gname)

    def _register_ui_projections(self):
        """Publish one "openams_ui <unit>" object per unit (H5). Idempotent:
        called at build and again at ready, when auto-detected bays may have
        added units. A printer without add_object (unit tests) simply gets no
        projections."""
        add = getattr(self.printer, "add_object", None)
        if add is None:
            return
        for name in self._ordered_unit_names():
            if name in self._ui_projections:
                continue
            try:
                add("openams_ui %s" % name, OpenAMSUIProjection(self, name))
            except Exception as e:
                # A duplicate object name means another instance already
                # published it; anything else is worth a line in the log.
                logging.debug("OAMS: openams_ui %s not registered: %s",
                              name, e)
                continue
            self._ui_projections[name] = True

    def _screen_object(self):
        """The openams_screen object, made on first use by a manager built
        without __init__ (status fixtures, tests)."""
        screen = getattr(self, "screen", None)
        if screen is None:
            screen = self.screen = OpenAMSScreen(self)
        return screen

    def _register_screen(self):
        """Publish the "openams_screen" object (C2 §6a). A printer without
        add_object (unit tests) gets none."""
        add = getattr(self.printer, "add_object", None)
        if add is None:
            return
        try:
            add("openams_screen", self.screen)
        except Exception as e:
            logging.debug("OAMS: openams_screen not registered: %s", e)

    # ------------------------------------------------------------- world build

    def _is_printing(self, now):
        if self.idle_timeout is None:
            return False
        return self.idle_timeout.get_status(now)["state"] == "Printing"

    def _print_job_active(self, now):
        """True only while a print job runs (``print_stats.state`` is
        "printing"). Unlike `_is_printing`, which follows idle_timeout and is
        also "Printing" for the duration of any G-code (an unload's homing),
        this is false for a flow the user or a UI started outside a print.
        Runout detection and the print-time follower arming use it."""
        try:
            stats = self.printer.lookup_object("print_stats", None)
            if stats is None:
                return False
            return stats.get_status(now).get("state") == "printing"
        except Exception:
            return False

    def _settings(self):
        """The C2 §4.9 settings dict. A manager built without __init__ (status
        fixtures) reports the D3 defaults."""
        return getattr(self, "settings", SETTING_DEFAULTS)

    def build_world(self, now):
        unavailable = [name for name, oam in self.oams.items()
                       if not getattr(oam, "hardware_snapshot_ready", True)]
        if unavailable:
            raise RuntimeError("OpenAMS hardware snapshot unavailable for %s"
                               % ", ".join(sorted(unavailable)))
        # LaneWorld.printing drives runout detection only, so it is a real
        # print job, not "any G-code is running" (idle_timeout "Printing").
        printing = self._print_job_active(now)
        lanes = {}
        for fps_name, fps in self.fpss.items():
            loaded, ready, path_len, reserved, calibrated = {}, {}, {}, {}, {}
            ptfe_how = {}
            host_arrival = set()
            motion_blocked = {}
            positioning = {}
            for oam in self.lane_oams[fps_name]:
                short = self.unit_name_by_idx[oam.oams_idx]
                bay_count = self.topo.bays_of(short)
                local_lane = getattr(oam, "local_reserved_lane", None)
                if (local_lane is not None
                        and (type(local_lane) is not int
                             or not 0 <= local_lane < bay_count)):
                    raise RuntimeError("OpenAMS invalid local reservation for %s"
                                       % short)
                # H10: the reducer must refuse a load on a bay whose PTFE
                # length is unusable before any command reaches the unit, so
                # the world snapshot marks those bays uncalibrated. The
                # effective length is what the driver would send (a per-bay
                # override, else the shared ptfe_length); a unit that has no
                # such notion (e.g. a follower) is left out of the map, which
                # the reducer treats as usable.
                ptfe_for_bay = getattr(oam, "_ptfe_length_for_bay", None)
                for bay in range(bay_count):
                    key = (oam.oams_idx, bay)
                    loaded[key] = bool(oam.hub_hes_value[bay])
                    ready[key] = oam.bay_loadable(bay)
                    if ptfe_for_bay is not None:
                        value = ptfe_for_bay(bay)
                        calibrated[key] = value is not None and value > 0
                path_len[oam.oams_idx] = oam.path_length_mm
                how = getattr(oam, "ptfe_how", None)
                if how is not None:
                    ptfe_how[oam.oams_idx] = how
                if getattr(oam, "needs_host_arrival", False) is True:
                    host_arrival.add(oam.oams_idx)
                # H15: a unit that may not move filament is recorded so the
                # reducer refuses loads on its bays.
                reason = ams_family.motion_block_reason(
                    getattr(oam, "capabilities", None) or {})
                if reason is None:
                    reason = self._arrival_block_reason(oam, fps_name)
                if reason is not None:
                    motion_blocked[oam.oams_idx] = reason
                # H16: while a unit positions a newly inserted spool it
                # answers BUSY to every motion command, so record it here.
                bays_fn = getattr(oam, "positioning_bays", None)
                if callable(bays_fn):
                    positioning_bays = bays_fn()
                    if positioning_bays:
                        positioning[oam.oams_idx] = frozenset(positioning_bays)
                if local_lane is not None:
                    reserved[oam.oams_idx] = local_lane
            epos = fps.extruder.last_position if fps.extruder is not None else 0.0
            lanes[fps_name] = S.LaneWorld(
                extruder_pos=epos, printing=printing, loaded=loaded, ready=ready,
                calibrated=calibrated, reserved=reserved,
                motion_blocked=motion_blocked, positioning=positioning,
                group_bays=self.groups_by_lane.get(fps_name, {}),
                path_len=path_len, reload_before=self.reload_before,
                auto_reload=self._settings()["auto_reload_on_runout"],
                unit_names=dict(self.unit_name_by_idx), ptfe_how=ptfe_how,
                host_arrival=frozenset(host_arrival))
        return S.World(lanes=lanes)

    def unit_runout_active(self, oams_idx):
        """C2 §4.6: is a lane holding this unit mid-runout right now?

        The RFID reader service (``src/oams_tags.py``) keeps a bay's tag on a
        ``ready`` fall while its lane is reloading (a runout is not a
        removal, C4 §3); it clears the tag once the fall happens with no
        runout in progress.
        """
        for lane in self.runtime.get_state().lanes.values():
            if lane.unit is not None and lane.unit[0] == oams_idx:
                if lane.runout != S.RUNOUT_IDLE:
                    return True
        return False

    def turning_bays(self, oams_idx):
        """The bays of this unit whose spool the unit is turning for a lane
        right now: the bay of a load, unload or calibration in flight, and a
        runout's reload target while it loads. The tag reader service takes
        a tag change seen while exactly one covered bay turns as that bay's
        (``src/oams_tags.py``, C2 §4.6). A loaded bay that only follows the
        extruder is not counted."""
        bays = set()
        for lane in self.runtime.get_state().lanes.values():
            if (lane.unit is not None and lane.unit[0] == oams_idx
                    and lane.op in (S.OP_LOADING, S.OP_UNLOADING,
                                    S.OP_CALIBRATING)):
                bays.add(lane.unit[1])
            target = lane.reload_target
            if (target is not None and target[0] == oams_idx
                    and lane.runout == S.RUNOUT_LOADING):
                bays.add(target[1])
        return bays

    def bay_in_use(self, oams_idx, bay):
        """Is this exact bay the one a lane has loaded, loading or unloading?

        At the instant an F1S fall is a runout, the
        reducer has not yet recorded ``runout`` on the same frame the driver
        sees the fall on (``unit_runout_active`` is briefly, wrongly, False).
        The filament being threaded through this bay's hub *right now* is
        the deterministic fact that does not race: while it holds, the spool
        cannot have been pulled, whatever the runout sub-state says.
        """
        target = (oams_idx, bay)
        for lane in self.runtime.get_state().lanes.values():
            if lane.unit == target and lane.op in (
                    S.OP_LOADED, S.OP_LOADING, S.OP_UNLOADING):
                return True
        return False

    def unit_session_lost(self, oams_idx, reason):
        # Called on the reactor thread when a unit's host-communication
        # watchdog fires. Settle every lane that was waiting on that unit, with
        # the reason; the reducer ignores the lanes that don't involve it.
        printing = self._is_printing(self.reactor.monotonic())
        for fps in self.runtime.get_state().lanes:
            self.runtime.dispatch(
                S.UnitSessionLost(fps, oams_idx, reason, printing))

    def _check_unit_silence(self, now, defer=False):
        """C1 §6.2: a unit that stops sending its stats frames is unreachable.

        Silence longer than that unit's host watchdog plus a slack second
        settles its in-flight work and stops the host operating it, until its
        frames return. A relaying firmware that reports its device's link
        (C1 §7.2 AMS_CAP_LINK_STATUS) as down is unreachable the same way,
        at once and without waiting for any silence. With ``defer`` the
        settling (and the PAUSE it may issue) runs in a reactor callback of
        its own instead of in the caller.
        """
        for name, oam in self.oams.items():
            watchdog = getattr(oam, "host_watchdog_ms", None)
            last = getattr(oam, "last_stats_time", None)
            silent = (watchdog is not None and last is not None
                      and now - last > (watchdog + 1000) / 1000.0)
            link_down = getattr(oam, "link_reachable", None) is False
            if (silent or link_down) and getattr(
                    oam, "unreachable", None) is None:
                if silent:
                    oam.unreachable = (
                        "no data from %s for %.1f s; check its connection"
                        % (name, now - last))
                else:
                    oam.unreachable = (
                        "the device behind %s is not reachable; check its"
                        " connection" % name)
                oam.capabilities["unreachable"] = oam.unreachable
                (logging.error if silent else logging.warning)(
                    "OAMS %s: %s", name, oam.unreachable)
                if defer:
                    self.reactor.register_callback(
                        lambda eventtime, idx=oam.oams_idx,
                        reason=oam.unreachable:
                        self.unit_session_lost(idx, reason))
                else:
                    self.unit_session_lost(oam.oams_idx, oam.unreachable)
            elif (not silent and not link_down
                    and getattr(oam, "unreachable", None) is not None):
                oam.unreachable = None
                oam.capabilities.pop("unreachable", None)
                logging.info("OAMS %s: reachable again", name)
                self._rearm_followers_of_unit(oam.oams_idx)
                self._queue_light_clears([name])
                self._note_untracked_filament(name, oam)

    def _note_untracked_filament(self, name, oam):
        """A unit back after a silence (a power cycle, a restart of its own, a
        session re-established) with filament past its hub while its lane
        holds nothing: logged, and nothing else. The lane is not changed (a
        load that stopped short leaves exactly this, and is rewound from it),
        and nothing moves; the user's OAMS_UNLOAD_SPOOL rewinds that bay, and
        Reset reads the lane again from the sensors."""
        fps = getattr(oam, "fps_name", None)
        get_state = getattr(getattr(self, "runtime", None), "get_state", None)
        if fps is None or get_state is None:
            return
        lane = get_state().lanes.get(fps)
        hub = list(getattr(oam, "hub_hes_value", None) or ())
        bays = [b for b, on in enumerate(hub[:getattr(oam, "bay_count",
                                                      len(hub))]) if on]
        if lane is None or lane.op != S.OP_UNLOADED or not bays:
            return
        logging.warning("OAMS %s: back with filament past the hub of %s while"
                        " lane %s holds nothing; OAMS_UNLOAD_SPOOL OAMS=%d"
                        " rewinds it", name,
                        ", ".join(oam.spool_label(b) for b in bays), fps,
                        oam.oams_idx)

    # While a relaying firmware reports a unit's link down, the link state is
    # asked for again: first this long after it went down, then twice as long
    # each time, up to the cap. One lost "reachable" push must never leave a
    # unit offline until a restart.
    LINK_REQUERY_FIRST_S = 2.0
    LINK_REQUERY_MAX_S = 30.0

    def _requery_down_links(self, now):
        """Monitor tick: re-send ams_get_link_status to each unit whose link
        reads down, with a backoff; stop once it is reachable. The query is a
        plain command, so nothing here waits."""
        queue = self.__dict__.setdefault("_link_requery", {})
        for name, oam in self.oams.items():
            requery = getattr(oam, "requery_link_status", None)
            if (getattr(oam, "link_reachable", None) is not False
                    or not callable(requery)
                    or getattr(oam, "ams_get_link_status_cmd", None) is None):
                queue.pop(name, None)
                continue
            entry = queue.get(name)
            if entry is None:
                queue[name] = {"next": now + self.LINK_REQUERY_FIRST_S,
                               "wait": self.LINK_REQUERY_FIRST_S}
                continue
            if now < entry["next"]:
                continue
            try:
                requery()
            except Exception:
                logging.exception("OAMS %s: link status re-query failed",
                                  name)
            entry["wait"] = min(entry["wait"] * 2, self.LINK_REQUERY_MAX_S)
            entry["next"] = now + entry["wait"]

    #: H9e: the first try to re-establish a lost session comes this long
    #: after the loss; each failed try doubles the wait, up to the cap.
    REATTACH_FIRST_S = 1.0
    REATTACH_MAX_S = 30.0

    def _reattach_lost_sessions(self, now):
        """H9e: re-establish the session of a unit whose host watchdog fired
        (C1 §6.2), so a host stall needs no FIRMWARE_RESTART.

        Only a unit that can (``session_reattach_supported``: a Cortex
        Bridge's virtual MCU, or a firmware that says so) is tried. Each try
        runs in a reactor callback of its own, because it queries the unit
        and waits for the replies; the monitor tick never waits for it."""
        tries = self.__dict__.setdefault("_reattach", {})
        for name, oam in self.oams.items():
            # A unit whose watchdog latched (its telemetry or a terminal said
            # so), or one silent past its watchdog whose relay still reports
            # the device reachable: a bridge slot that lost its session sends
            # no stats, and a probe tells which it is.
            silent = (getattr(oam, "unreachable", None) is not None
                      and getattr(oam, "link_reachable", None) is not False)
            # A unit configured again whose follower stop is unconfirmed.
            unstopped = getattr(oam, "reattach_stop_pending", False) is True
            # A unit whose session went without a word (the session probe).
            dropped = getattr(oam, "session_dropped", None) is not None
            if (getattr(oam, "session_lost", None) is None and not silent
                    and not unstopped and not dropped):
                tries.pop(name, None)
                continue
            supported = getattr(oam, "session_reattach_supported", None)
            if not callable(supported) or not supported():
                continue
            entry = tries.get(name)
            if entry is None:
                # What took the session, for the message once it is back: a
                # unit whose host watchdog fired says so (session_lost); any
                # other unit lost it without one (a bridge dropping it).
                cause = ("stall" if getattr(oam, "session_lost", None)
                         is not None else "dropped")
                entry = tries[name] = {"next": now + self.REATTACH_FIRST_S,
                                       "wait": self.REATTACH_FIRST_S,
                                       "running": False, "tries": 0,
                                       "cause": cause}
            if entry["running"] or now < entry["next"]:
                continue
            entry["running"] = True
            self.reactor.register_callback(
                lambda eventtime, name=name: self._reattach_unit(name))

    def _probe_sessions(self, now):
        """Ask each unit that can re-attach, every SESSION_PROBE_S, whether
        its session is still configured. A Cortex Bridge can drop a slot's
        session without a word to Klipper (bridge 48 at each USB-session
        change and after an error on its link with the host); its stats then
        stop, but anything else that keeps answering for the slot must not
        hide it. A unit found unconfigured is settled as a silent one
        and re-attached. Each probe runs in a reactor callback of its own,
        because it waits for the reply."""
        probes = self.__dict__.setdefault("_session_probe", {})
        reattaching = self.__dict__.get("_reattach", {})
        for name, oam in self.oams.items():
            supported = getattr(oam, "session_reattach_supported", None)
            interval = getattr(oam, "SESSION_PROBE_S", None)
            if not callable(supported) or not interval:
                probes.pop(name, None)
                continue
            entry = probes.get(name)
            if entry is None:
                probes[name] = {"next": now + interval, "running": False}
                continue
            if entry["running"] or now < entry["next"]:
                continue
            entry["next"] = now + interval
            # A unit already lost, silent, unreachable or being brought back
            # is the re-attach's; it is asked again after the next interval.
            if self._probe_skips(name, oam) or not supported():
                continue
            entry["running"] = True
            self.reactor.register_callback(
                lambda eventtime, name=name: self._probe_unit_session(name))

    def _probe_skips(self, name, oam):
        """Whether a unit is the re-attach's business already (lost, silent,
        unreachable, link down, dropped, or being brought back), so the
        session probe leaves it alone."""
        return (getattr(oam, "session_lost", None) is not None
                or getattr(oam, "unreachable", None) is not None
                or getattr(oam, "session_dropped", None) is not None
                or getattr(oam, "reattach_stop_pending", False) is True
                or getattr(oam, "link_reachable", None) is False
                or name in self.__dict__.get("_reattach", {}))

    def _probe_unit_session(self, name):
        oam = self.oams.get(name)
        entry = self.__dict__.setdefault("_session_probe", {}).get(name)
        result = None
        try:
            result = oam.probe_session() if oam is not None else None
        except Exception as exc:
            logging.warning("OAMS %s: session probe failed: %s", name, exc)
        if entry is not None:
            entry["running"] = False
        # The answer took a while: what happened meanwhile wins (a re-attach
        # begun, the unit found silent or its link down), so the same unit is
        # never settled twice.
        if result is not False or oam is None or self._probe_skips(name, oam):
            return
        oam.session_dropped = ("%s reports its session not configured, with"
                               " no message from it; configuring it again"
                               % name)
        logging.warning("OAMS %s: %s", name, oam.session_dropped)
        # Its work in flight is settled as for a unit gone silent (its
        # session is gone: nothing it was doing goes on).
        self.unit_session_lost(oam.oams_idx, oam.session_dropped)

    def _reattach_unit(self, name):
        oam = self.oams.get(name)
        entry = self.__dict__.setdefault("_reattach", {}).get(name)
        result = None
        try:
            result = oam.reattach_session() if oam is not None else None
        except Exception:
            logging.exception("OAMS %s: re-establishing the session failed",
                              name)
        ok = result == getattr(oam, "REATTACHED", object())
        if entry is not None:
            entry["running"] = False
            entry["tries"] += 1
            if not ok:
                # Failed, or the session was intact (the unit is silent for
                # another reason): look again later, less and less often.
                entry["wait"] = min(entry["wait"] * 2, self.REATTACH_MAX_S)
                entry["next"] = self.reactor.monotonic() + entry["wait"]
        if not ok:
            return
        cause = (entry or {}).get("cause", "stall")
        self._reattach.pop(name, None)
        # The loaded lane's follower comes back through the bounded re-arm
        # loop, as after a silence or a restart; nothing else moves.
        self._rearm_followers_of_unit(oam.oams_idx)
        self._queue_light_clears([name])
        gcode = self.printer.lookup_object("gcode", None)
        respond = getattr(gcode, "respond_info", None)
        if callable(respond):
            paused = getattr(self.printer.lookup_object("pause_resume", None),
                             "is_paused", False)
            respond("OpenAMS: %s is connected again after %s%s"
                    % (name, "the host stalled" if cause == "stall"
                       else "its session was lost",
                       "; RESUME continues the print" if paused else ""))

    def _rearm_followers_of_unit(self, oams_idx):
        """A unit back after a silence (a power cycle, a firmware update)
        lost its follower with the session; re-arm the forward follower on
        every LOADED lane it feeds, through the bounded re-arm loop, as after a
        restart. A Cortex Bridge from firmware 28 picks the loaded bay up
        again from the unit's own sensors when asked; an older one refuses,
        and the loop gives up after its tries as it does today. A unit that
        uses standby is re-armed only while the followers are wanted armed
        (the printer not Idle, or a print printing or paused); while the
        printer is Idle it rests."""
        get_state = getattr(getattr(self, "runtime", None), "get_state", None)
        if get_state is None:
            return
        reactor = getattr(self, "reactor", None)
        if self._update_held(reactor.monotonic() if reactor is not None
                             else 0.0):
            return      # the release re-arms the loaded lanes
        pending = self.__dict__.setdefault("_follower_rearm", {})
        gave_up = self.__dict__.setdefault("_follower_gave_up", set())
        now = reactor.monotonic() if reactor is not None else 0.0
        # G-code running (a print, a manual extrusion) leaves the lane
        # unsettled, so the re-arm is sent the way a print's arming is.
        printing = self._print_job_active(now) or (
            getattr(self, "idle_timeout", None) is not None
            and self._is_printing(now))
        active = self._followers_active(now)
        for fps, lane in get_state().lanes.items():
            if (lane.op != S.OP_LOADED or lane.unit is None
                    or lane.unit[0] != oams_idx):
                continue
            capable = self._standby_capable(lane)
            if capable and not active:
                # While the printer is Idle the follower of a unit that uses
                # standby rests: standby, not a re-arm.
                pending.pop(fps, None)
                self._queue_standby([fps])
                continue
            if lane.following is True and not capable:
                continue
            gave_up.discard(fps)
            # A lane is never "settled" while a print job runs, so the re-arm
            # keeps the print's arming: a print resumed before the unit came
            # back already queued it, and one running now needs it. A unit
            # that can rest its follower is armed whatever the lane reads.
            print_arm = printing or bool(
                (pending.get(fps) or {}).get("print"))
            pending[fps] = {"tries": 0, "next": 0.0, "print": print_arm,
                            "force": capable}

    def check_unit_reachability(self, now):
        """Run the reachability rule now, e.g. when a unit reports its link
        state changed, instead of at the next monitor tick."""
        self._check_unit_silence(now)

    def _check_fps_orientation(self, now):
        """Warn when a lane's host FPS reading looks like the inverse of the
        loaded unit's own reading of the same buffer.

        Read-only: it changes no reading, no lane state and no behavior. It
        only counts samples and warns once per Klipper session per lane, so a
        user who wired a sensor the wrong way round is told instead of getting
        a backwards pressure bar in every UI. `now` keeps the call uniform with
        the other monitor checks; nothing here is time dependent.
        """
        samples = getattr(self, "_fps_orientation_samples", None)
        if samples is None:
            samples = self._fps_orientation_samples = {}
        warned = getattr(self, "_fps_orientation_warned", None)
        if warned is None:
            warned = self._fps_orientation_warned = set()
        get_state = getattr(self.runtime, "get_state", None)
        if get_state is None:
            return  # a manager built without a runtime (status fixtures)
        lanes = get_state().lanes
        for fps_name, fps in self.fpss.items():
            # A lane reading its own pin is the only one that can disagree
            # with a unit; a lane with source_oams already reports the unit's
            # value, so there is nothing to compare.
            if getattr(fps, "source_oams_name", None) is not None:
                continue
            lane = lanes.get(fps_name)
            if lane is None or lane.op != S.OP_LOADED or lane.unit is None:
                samples.pop(fps_name, None)
                continue
            oam = self.oam_by_idx.get(lane.unit[0])
            b = getattr(oam, "fps_value", None) if oam is not None else None
            a = self._fps_status_value(fps)
            if not isinstance(a, (int, float)) or not isinstance(
                    b, (int, float)):
                samples.pop(fps_name, None)
                continue
            inverted = (abs(a + b - 1) <= FPS_ORIENTATION_SUM_TOLERANCE
                        and abs(a - b) >= FPS_ORIENTATION_MIN_DELTA)
            if not inverted:
                samples.pop(fps_name, None)
                continue
            count = samples.get(fps_name, 0) + 1
            samples[fps_name] = count
            if count >= FPS_ORIENTATION_SAMPLES and fps_name not in warned:
                warned.add(fps_name)
                self._warn_fps_orientation(fps_name, oam, a, b)

    def _warn_fps_orientation(self, fps_name, oam, host_value, unit_value):
        """One log line and one console message for a lane whose host FPS
        reading looks reversed, naming the lane and unit and what to change."""
        unit_name = self.unit_name_by_idx.get(oam.oams_idx, oam.oams_idx)
        message = ("[fps] '%s' reads %.2f while %s reads its own pressure as"
                   " %.2f: the host reading looks reversed. Set 'reversed:"
                   " true' in [fps] (or remove it if it is set)."
                   % (fps_name, host_value, unit_name, unit_value))
        logging.warning("OAMS: %s", message)
        self.printer.lookup_object("gcode").respond_info(message)

    # ----------------------------------------------------------------- ready

    def _handle_shutdown(self):
        runtime = getattr(self, "runtime", None)
        if runtime is not None:
            runtime.end_session("Klipper shut down")

    def _handle_disconnect(self):
        runtime = getattr(self, "runtime", None)
        if runtime is not None:
            runtime.end_session("Klipper disconnected")

    def handle_ready(self):
        # Auto family detection happens at MCU connect; revalidate groups and
        # rebuild the derived maps now that each firmware bay count is known.
        self._build_topology()
        self.idle_timeout = self.printer.lookup_object("idle_timeout")
        # The firmware owns per-op liveness only if EVERY bound unit guarantees
        # it (protocol >= 3); otherwise the host keeps its own op deadline as
        # the conservative choice. Versions are resolved at connect, so this is
        # known by ready.
        owns = bool(self.oams) and all(
            oam.firmware_owns_liveness for oam in self.oams.values())
        self.runtime.set_firmware_liveness(owns)
        logging.info("OAMS: firmware owns per-op liveness: %s", owns)
        # Do not infer an empty lane from zero-initialized sensor mirrors. The
        # monitor performs one resync after each unit publishes a real hardware
        # snapshot; until then the manager reports not-ready and takes no lane
        # decisions.
        self._startup_resync_pending = True
        self.ready = False
        self._follower_rearm = {}
        self._follower_gave_up = set()
        # A hold for a bridge update never outlives the Klipper session: the
        # FIRMWARE_RESTART after the update re-arms through the restore.
        self._update_hold_until = None
        # Family detection may have added units; publish a projection for any
        # unit that appeared since construction.
        self._register_ui_projections()
        # RESUME finishes a failed toolchange before the print goes on. A
        # surprise here must never keep Klipper from becoming ready.
        try:
            self._wrap_resume()
        except Exception:
            logging.exception("OpenAMS: could not wrap Klipper's resume;"
                              " RESUME will not retry a failed toolchange")
        if self.printer.lookup_object("pause_resume", None) is None:
            self._warn_no_pause_resume()
        elif not self.__dict__.get("_resume_wrapped"):
            self._warn_resume_not_wrapped()
        try:
            self._retire_stock_menu_entries()
        except Exception:
            logging.exception("OpenAMS: could not adjust the LCD menu")
        self.start_monitor()
        self._start_ams_reset_watch()

    def _retire_stock_menu_entries(self):
        """Take the stock LCD menu entries that move the extruder by a raw
        distance (STOCK_RAW_EXTRUDE_MENU) out of the menu: on an OpenAMS
        printer loading and unloading are OpenAMS's, and a raw unload leaves
        the tip in the gears with the lane still loaded. Only stock entries:
        one the owner's config defines, or a list the owner added entries to,
        stays as the owner made it. Done on the menu object, not with a
        [menu] section in oams_menu.cfg, because Klipper merges two sections
        of one name, and a merge with an owner's own entry of another type
        would keep Klipper from starting."""
        menu = self.printer.lookup_object("menu", None)
        if menu is None:
            return
        owned = [section.get_name()
                 for section in self.config.get_prefix_sections("menu ")]
        for name in STOCK_RAW_EXTRUDE_MENU:
            section = "menu " + name
            if any(own == section or own.startswith(section + " ")
                   for own in owned):
                logging.info("OpenAMS: the LCD menu keeps %s: the printer's"
                             " config defines it or adds to it", name)
                continue
            if menu.lookup_menuitem(name, None) is None:
                continue
            menu.add_menuitem(name, menu.menuitem_from("disabled"))

    # A load that stopped short of the toolhead leaves the hub sensor reading
    # exactly as a loaded bay does. Which of the two it is must outlive a
    # Klipper restart, so it is kept in this file, beside the OpenAMS config.
    LANE_STATE_FILE = "openams_lane_state.json"
    LANE_STATE_VERSION = 1

    def _lane_state_path(self):
        """Where the lane state is kept, or None: only beside a config file
        that exists (a test or a bare install writes nothing)."""
        configs = [getattr(self, "openams_config_path", None)]
        try:
            configs.append(self.printer.get_start_args().get("config_file"))
        except Exception:
            pass
        for config in configs:
            if config and os.path.isfile(config):
                return os.path.join(os.path.dirname(config),
                                    self.LANE_STATE_FILE)
        return None

    def _short_bays(self, system):
        """[unit name, bay] of every bay that is short of the toolhead now, or
        would be if Klipper stopped now (a load in flight)."""
        units = set()
        for lane in system.lanes.values():
            if lane.op == S.OP_LOADING:
                units.add(lane.unit)
            else:
                units.add(lane.stopped_short)
        units.discard(None)
        return [[self.unit_name_by_idx[idx], bay]
                for idx, bay in sorted(units) if idx in self.unit_name_by_idx]

    def _restore_stopped_short(self):
        """The units the previous Klipper session left short of the toolhead,
        for the first resync after a start; from then on every change is
        saved. Empty on a later resync, when the lanes know it themselves."""
        if self.__dict__.get("_short_restored"):
            return frozenset()
        self._short_restored = True
        self._short_saved = []
        path = self._lane_state_path()
        if path is None:
            return frozenset()
        self.runtime.on_change = self._save_stopped_short
        try:
            with open(path) as handle:
                data = json.load(handle)
            if data.get("version") != self.LANE_STATE_VERSION:
                return frozenset()
            saved = [[str(name), int(bay)]
                     for name, bay in data["stopped_short"]]
        except FileNotFoundError:
            return frozenset()
        except Exception:
            logging.warning("OpenAMS: %s is not readable; ignored", path)
            self._short_saved = None        # rewrite it at the next change
            return frozenset()
        self._short_saved = saved
        by_name = {name: idx for idx, name in self.unit_name_by_idx.items()}
        return frozenset((by_name[name], bay) for name, bay in saved
                         if name in by_name)

    def _save_stopped_short(self, system):
        bays = self._short_bays(system)
        if bays == self._short_saved:
            return
        path = self._lane_state_path()
        if path is None:
            return
        tmp = path + ".tmp"
        try:
            with open(tmp, "w") as handle:
                json.dump({"version": self.LANE_STATE_VERSION,
                           "stopped_short": bays}, handle)
            os.replace(tmp, path)
        except OSError:
            logging.warning("OpenAMS: could not save %s", path)
            # An old record must not outlive what it says: a bay that has
            # loaded since would read unloaded after a restart.
            try:
                os.remove(path)
            except OSError:
                pass
        self._short_saved = bays

    def _short_bay(self, lane):
        """The bay a load left short of the toolhead on a lane that holds
        nothing, while its hub still sees the filament, or None. `lane` is a
        LaneState or a lane's name."""
        if isinstance(lane, str):
            lane = self.runtime.get_state().lanes.get(lane)
        short = getattr(lane, "stopped_short", None)
        if short is None or lane.op != S.OP_UNLOADED:
            return None
        oam = self.oam_by_idx.get(short[0])
        hub = list(getattr(oam, "hub_hes_value", None) or ())
        return short if short[1] < len(hub) and hub[short[1]] else None

    def _finish_startup_resync_if_ready(self):
        if not self._startup_resync_pending:
            return True
        # A read-only unit publishes a real physical snapshot but never takes
        # motion, so only the units whose motion can still return hold the
        # world back.
        if self._motion_pending_units():
            return False
        if not all(getattr(oam, "hardware_snapshot_ready", True)
                   for oam in self.oams.values()):
            return False
        self.runtime.dispatch(S.ClearErrors(
            keep_in_flight=True, stopped_short=self._restore_stopped_short()))
        self._startup_resync_pending = False
        self.ready = True
        logging.info("OAMS: initial hardware snapshot resync complete")
        # After a start the followers are unknown. A unit that uses standby
        # rests its loaded lane's follower if the printer is Idle
        # (_rest_followers), and has it armed otherwise
        # (_reestablish_followers_after_restart), as every other unit does.
        self._warn_first_follower_standby()
        get_state = getattr(self.runtime, "get_state", None)
        if get_state is not None:
            self._queue_standby(list(get_state().lanes))
        self._queue_light_clears(list(self.oams))
        return True

    # A stock AMS keeps its slot lights flashing red ("not connected") after
    # its Cortex Bridge restarted, with its error back at 0, until the
    # printer's retry arm runs, which bridge firmware 31 sends with a fault
    # clear of an idle unit. So once the units are back (Klipper ready after
    # a start, a re-attached session, a unit reachable again), the clear
    # Reset sends goes to each idle one by itself: this long after, to let
    # them settle, and not after this long.
    LIGHT_CLEAR_SETTLE_S = 5.0
    LIGHT_CLEAR_GIVE_UP_S = 60.0

    def _queue_light_clears(self, names):
        # The same moments turn the CyberBrick kit service on again.
        kit = getattr(self, "cyberbrick", None)
        if kit is not None:
            kit.bridge_reattached()
        reactor = getattr(self, "reactor", None)
        if reactor is None:
            return
        now = reactor.monotonic()
        queue = self.__dict__.setdefault("_light_clears", {})
        for name in names:
            caps = getattr(self.oams.get(name), "capabilities", None) or {}
            if caps.get("link_status"):
                queue[name] = {"due": now + self.LIGHT_CLEAR_SETTLE_S,
                               "until": now + self.LIGHT_CLEAR_GIVE_UP_S}

    def _auto_light_clears(self, now):
        """Monitor tick: start the clears that are due, in a reactor
        callback of their own (each one waits for its unit's answer)."""
        queue = self.__dict__.get("_light_clears")
        if not queue or self.__dict__.get("_light_clear_running"):
            return
        due = [name for name, entry in queue.items() if now >= entry["due"]]
        if not due:
            return
        self._light_clear_running = True
        self.reactor.register_callback(
            lambda eventtime, names=due: self._run_light_clears(names))

    # Reasons a unit is never cleared by itself (Reset still can): it dries,
    # or it cannot take the clear at all.
    _LIGHT_CLEAR_NEVER = ("drying", "not behind a Cortex Bridge",
                          "no fault clear")

    def _run_light_clears(self, names):
        try:
            queue = self.__dict__.setdefault("_light_clears", {})
            now = self.reactor.monotonic()
            printing = self._print_state() in ("printing", "paused")
            cleared = []
            for name in names:
                oam = self.oams.get(name)
                entry = queue.get(name)
                if oam is None or entry is None:
                    continue
                skip = oam.reset_clear_skip_reason()
                # A print running, a unit drying, or a real fault latched
                # (it stays shown until the user's Reset): never by itself.
                if (printing or skip in self._LIGHT_CLEAR_NEVER
                        or self._latched_faults(name)):
                    queue.pop(name, None)
                    continue
                # Moving, not connected or not settled yet: look again.
                if (skip is not None
                        or not getattr(oam, "hardware_snapshot_ready", True)
                        or oam.fault_clear_in_flight(now)):
                    if now >= entry["until"]:
                        queue.pop(name, None)
                    continue
                queue.pop(name, None)
                try:
                    answer = oam.send_fault_clear()
                except Exception:
                    logging.exception("OpenAMS: the slot-light clear to %s"
                                      " failed", name)
                    continue
                if answer == "accepted":
                    cleared.append(name)
                else:
                    logging.info("OpenAMS: %s did not take the slot-light"
                                 " clear: %s", name, answer)
            if cleared:
                message = ("OpenAMS: cleared slot lights after the bridge"
                           " reconnected: %s" % ", ".join(cleared))
                logging.info(message)
                gcode = self.printer.lookup_object("gcode", None)
                respond = getattr(gcode, "respond_info", None)
                if callable(respond):
                    respond(message)
        except Exception:
            logging.exception("OpenAMS: the slot-light clears failed")
        finally:
            self._light_clear_running = False

    def start_monitor(self):
        self.stop_monitor()
        self._monitor_due = None
        self.monitor_timer = self.reactor.register_timer(
            self._monitor, self.reactor.NOW)
        for name, oam in self.oams.items():
            reason = self._arrival_block_reason(
                oam, self.topo.lane_of_oams(name))
            if reason is not None:
                logging.warning("OAMS %s: %s; it cannot load or auto-reload",
                                name, reason)
        # Host-confirmed arrival needs a faster look than the monitor's tick,
        # but only when some unit asks for it.
        if any(getattr(oam, "needs_host_arrival", False)
               for oam in self.oams.values()):
            self._arrival_timer = self.reactor.register_timer(
                self._arrival_tick, self.reactor.NOW)
        logging.info("OAMS: monitor started")

    # ------------------------------------------- host-confirmed arrival (C1)

    ARRIVAL_POLL = 0.1
    ARRIVAL_NEAR_MARGIN = 0.05

    def _arrival_signal(self, fps_name):
        """Whether the lane has a toolhead-side arrival signal: its own
        `pin`, or a `source_oams` unit that advertises AMS_CAP_FPS_TOOLHEAD
        (its relayed `fps_value` is a toolhead-side FPS/buffer). A
        `source_oams` value is otherwise the unit's own buffer telemetry and
        is no arrival signal."""
        fps = self.fpss.get(fps_name)
        if fps is None:
            return False
        source_name = getattr(fps, "source_oams_name", None)
        if source_name is None:
            return getattr(fps, "_pin", None) is not None
        source = getattr(fps, "source_oams", None)
        if source is None:
            short = source_name.split()[-1]
            source = self.oams.get(short)
        capabilities = getattr(source, "capabilities", None) or {}
        return bool(capabilities.get("fps_toolhead"))

    def _arrival_block_reason(self, oam, fps_name):
        """Why a unit that needs host arrival confirmation cannot be loaded
        on this lane, or None. Asked before a load, so it is refused at once
        rather than timing out."""
        if not getattr(oam, "needs_host_arrival", False):
            return None
        if getattr(oam, "oams_load_arrived_cmd", True) is None:
            return ("The unit needs host arrival confirmation but its firmware"
                    " has no oams_cmd_load_arrived")
        if not self._arrival_signal(fps_name):
            return ("This unit needs the host to confirm toolhead arrival,"
                    " but lane %s has no arrival signal; give [fps %s] a"
                    " 'pin' that reads the toolhead side" % (fps_name,
                                                             fps_name))
        return None

    def _arrival_tick(self, eventtime):
        try:
            self._check_host_arrival(eventtime)
        except Exception:
            logging.exception("OpenAMS: host arrival check failed")
        return eventtime + self.ARRIVAL_POLL

    def _check_host_arrival(self, now):
        """For a lane that is loading a unit needing host confirmation (a load,
        or a runout reload onto it): on the
        lane's arrival signal (its own pin, or a `source_oams` value from a
        unit reporting AMS_CAP_FPS_TOOLHEAD) rising through `arrival_threshold` and holding
        for `arrival_debounce`, send the arrival acknowledgement once for the
        load's generation. A generation change, any other lane state, or a
        reading already above the threshold when the load began (never seen
        below it) sends nothing."""
        track = getattr(self, "_arrival_track", None)
        if track is None:
            track = self._arrival_track = {}
        lanes = self.runtime.get_state().lanes
        for fps_name, fps in self.fpss.items():
            lane = lanes.get(fps_name)
            # The unit being loaded: the lane's own for a load, the reload
            # target for an automatic runout reload (the lane stays LOADED
            # while its next spool loads). Anything else, an unload included,
            # sends nothing.
            if lane is not None and lane.op == S.OP_LOADING:
                target = lane.unit
            elif (lane is not None and lane.op == S.OP_LOADED
                    and lane.runout == S.RUNOUT_LOADING):
                target = lane.reload_target
            elif lane is not None and lane.op == S.OP_CALIBRATING:
                # A PTFE calibration on a host-arrival unit feeds to the
                # arrival the host confirms (C1 4.4.1); the lane's op_gen is
                # the calibration's generation.
                target = next(((oam.oams_idx, None)
                               for oam in self.lane_oams.get(fps_name, ())
                               if getattr(oam, "ptfe_calibrating", False)),
                              None)
            else:
                target = None
            if target is None:
                self._arrival_drop(track, fps_name, now)
                continue
            oam = self.oam_by_idx.get(target[0])
            if (not getattr(oam, "needs_host_arrival", False)
                    or not self._arrival_signal(fps_name)):
                self._arrival_drop(track, fps_name, now)
                continue
            value = self._fps_status_value(fps)
            if not isinstance(value, (int, float)):
                continue
            entry = track.get(fps_name)
            if entry is None or entry["gen"] != lane.op_gen:
                self._arrival_drop(track, fps_name, now)
                entry = track[fps_name] = {
                    "gen": lane.op_gen, "armed": False, "since": None,
                    "sent": False, "start": now, "last": now, "near": 0.0,
                    "peak": value}
            if entry["sent"]:
                continue
            threshold = getattr(fps, "arrival_threshold", 0.65)
            if threshold - self.ARRIVAL_NEAR_MARGIN <= value < threshold:
                entry["near"] += now - entry["last"]
            entry["last"] = now
            entry["peak"] = max(entry["peak"], value)
            if value < threshold:
                entry["armed"] = True
                entry["since"] = None
                continue
            if not entry["armed"]:
                continue
            if entry["since"] is None:
                entry["since"] = now
            if now - entry["since"] >= getattr(fps, "arrival_debounce", 0.3):
                # Done only once the driver sent it; a refusal (its load not
                # in flight yet) is tried again on the next tick.
                entry["sent"] = bool(oam.confirm_load_arrived(lane.op_gen))

    def _arrival_drop(self, track, fps_name, now):
        """Forget a lane's arrival tracking. A load that ended unconfirmed
        while the reading sat just under the threshold for most of the wait
        names the setting to lower."""
        entry = track.pop(fps_name, None)
        if entry is None or entry["sent"]:
            return
        elapsed = now - entry["start"]
        if elapsed < 2.0 or entry["near"] < 0.5 * elapsed:
            return
        fps = self.fpss.get(fps_name)
        logging.warning(
            "OpenAMS: load on %s was not confirmed as arrived: the FPS "
            "reading stayed within %.2f below arrival_threshold %.2f for "
            "%.0f of %.0f s (peak %.2f). The sensor likely tops out below "
            "the threshold; lower [fps %s] arrival_threshold under %.2f.",
            fps_name, self.ARRIVAL_NEAR_MARGIN,
            getattr(fps, "arrival_threshold", 0.65), entry["near"], elapsed,
            entry["peak"], fps_name, entry["peak"])

    def stop_monitor(self):
        timer = getattr(self, "_arrival_timer", None)
        if timer is not None:
            self.reactor.unregister_timer(timer)
            self._arrival_timer = None
        if self.monitor_timer is not None:
            self.reactor.unregister_timer(self.monitor_timer)
            self.monitor_timer = None

    def _monitor(self, eventtime):
        # H9d: a monitor tick that starts late by more than half a unit's
        # host watchdog means Klipper's reactor itself stalled (C1 §6.2), so
        # that unit's watchdog may have fired while nothing was watching.
        # Lateness is measured against the time this timer asked for, not
        # against the previous tick: a tick that ran long (a query waiting
        # on its reply) delays the next one without any stall, and on
        # 2026-11-13 that read as a 24.8 s "host stall".
        due = getattr(self, "_monitor_due", None)
        if due is not None:
            late = eventtime - due
            watchdogs = [getattr(oam, "host_watchdog_ms", None)
                         for oam in self.oams.values()]
            watchdogs = [ms for ms in watchdogs if ms is not None]
            if watchdogs and late > min(watchdogs) / 2000.0:
                logging.warning(
                    "OpenAMS: the host stalled for %.1f s; a unit's host"
                    " watchdog may have fired", late)
        waketime = self._monitor_tick(eventtime)
        # A tick that returns past its own wake time fires again at once;
        # that is the tick's length, not a stall.
        reactor = getattr(self, "reactor", None)
        self._monitor_due = (max(waketime, reactor.monotonic())
                             if reactor is not None else waketime)
        return waketime

    def _monitor_tick(self, eventtime):
        # An opt-in capture may wait on Klipper's reactor. Nested timer
        # dispatch must not start another capture or run a stale world tick.
        if getattr(self, "_monitor_busy", False):
            return eventtime + self.monitor_interval
        self._monitor_busy = True
        try:
            self._last_monitor_time = eventtime
            # The effects of a unit found silent (a PAUSE that waits for the
            # G-code mutex while the print runs a long command) run in their
            # own reactor callback, so this tick never waits for them.
            self._check_unit_silence(eventtime, defer=True)
            self._probe_sessions(eventtime)
            self._reattach_lost_sessions(eventtime)
            self._requery_down_links(eventtime)
            self._auto_light_clears(eventtime)
            refresh_ok = True
            has_refresh = False
            due = self._snapshot_refresh_due = getattr(
                self, "_snapshot_refresh_due", {})
            results = self._snapshot_refresh_ok = getattr(
                self, "_snapshot_refresh_ok", {})
            for name, oam in self.oams.items():
                refresh = getattr(oam, "refresh", None)
                if not callable(refresh):
                    continue
                has_refresh = True
                if eventtime >= due.get(name, float("-inf")):
                    try:
                        results[name] = bool(refresh())
                    except Exception:
                        results[name] = False
                        logging.exception("OAMS: physical refresh failed for %s",
                                          name)
                    # Time from completion, so a slow/failed query cannot
                    # immediately launch another transport transaction.
                    due[name] = self.reactor.monotonic() + max(
                        1.0, self.monitor_interval)
                refresh_ok = refresh_ok and results.get(name, False)
            # A capture may have waited on the reactor. Schedule from its
            # completion and pass current time to later decisions; legacy
            # units retain the callback's original event time.
            now = self.reactor.monotonic() if has_refresh else eventtime
            if self._motion_pending_units():
                self._startup_resync_pending = True
                self.ready = False
                return now + self.monitor_interval
            # A connected MMU can lose its snapshot after startup (for example
            # on MCU disconnect). Do not build a world from invalid mirrors.
            # Reuse the startup resync when every unit has a fresh snapshot.
            if not refresh_ok or not all(
                    getattr(oam, "hardware_snapshot_ready", True)
                    for oam in self.oams.values()):
                self._startup_resync_pending = True
                self.ready = False
                return now + self.monitor_interval
            if not self._finish_startup_resync_if_ready():
                return now + self.monitor_interval
            self.runtime.tick()
            self._resolve_failed_flows()
            self._arm_followers_for_print(now)
            self._forget_faults_of_ended_print(now)
            self._print_tick(now)
            self._check_printing_unit_faults(now)
            self._arm_followers_for_activity(now)
            self._reestablish_followers_after_restart()
            self._refresh_followers(now)
            self._rest_followers(now)
            self._check_fps_orientation(now)
            self._ext_monitor(now)
        except Exception:
            logging.exception("OAMS: monitor tick failed")
        finally:
            self._monitor_busy = False
        return ((self.reactor.monotonic() if has_refresh else eventtime)
                + self.monitor_interval)

    # --------------------------------------------------------------- status

    def _ordered_unit_names(self):
        return sorted(self.oams, key=lambda n: (self.oams[n].oams_idx, n))

    def _slot_entries(self):
        """[(slot id, unit short name, bay)] in stable global order: units
        ordered by (oams_idx, name), bays 0..bay_count-1. UI API v1
        (docs/UI_API.md) commands address a bay by this manager-assigned,
        snapshot-stable integer id."""
        entries = []
        slot_id = 0
        for name in self._ordered_unit_names():
            for bay in range(self.topo.bays_of(name)):
                entries.append((slot_id, name, bay))
                slot_id += 1
        return entries

    def _slot_id_map(self):
        return {(name, bay): slot_id for slot_id, name, bay in self._slot_entries()}

    def _slot_id_by_unit(self):
        """Like _slot_id_map, but keyed by (oams_idx, bay) -- the shape
        LaneState.unit uses -- rather than (unit short name, bay)."""
        return {(self.oams[name].oams_idx, bay): slot_id
                for slot_id, name, bay in self._slot_entries()}

    def _slot_lookup(self, slot_id):
        """(unit short name, bay) for a UI API v1 slot id, or None."""
        for sid, name, bay in self._slot_entries():
            if sid == slot_id:
                return name, bay
        return None

    def _ui_topology_kind(self, short_name):
        """The hardware-neutral rendering/operation shape UI API v1 calls
        'topology' (hub/linear/parallel/mixed; docs/UI_API.md 'Model'). An OAMS
        unit feeds several bays into one shared buffer: a hub. An inline
        [follower] is a single bay in series with the toolhead, not a hub of
        bays, so it is reported as linear. A client that meets a topology
        value it does not know may still draw the unit as a hub (slots are
        addressed by id), so this is a safe, additive choice either way."""
        return "linear" if self.topo.kind_of(short_name) == "follower" else "hub"

    def _ui_commands(self):
        """{action: command name} for only the UI API v1 actions whose G-code
        command is actually registered (docs/UI_API.md 'commands'). Load and
        unload are oams_macros.cfg's OPENAMS_LOAD and OPENAMS_UNLOAD, so a
        screen's buttons run the toolchange T<n> runs (cut, retract, feed,
        CLEAN_NOZZLE, the printer's hooks and OAMS_CUT). Without that file
        they fall back to the manager's toolhead-coordinating commands, which
        run only toolhead_load_macro/toolhead_unload_macro around the AMS."""
        available = self.printer.lookup_object("gcode").get_status(
            self.reactor.monotonic())["commands"]
        commands = {}
        for key, candidates in (
                ("load", ("OPENAMS_LOAD", "OAMSM_LOAD_TO_TOOLHEAD")),
                ("unload", ("OPENAMS_UNLOAD", "OAMSM_UNLOAD_FROM_TOOLHEAD")),
                ("cancel", ("OAMSM_LOAD_FILAMENT_CANCEL",)),
                ("reset", ("OAMSM_CLEAR_ERRORS",)),
                ("retry", ("OAMSM_RETRY",)),
                ("abandon", ("OAMSM_ABANDON",))):
            for command in candidates:
                if command in available:
                    commands[key] = command
                    break
        return commands

    def _ui_units(self):
        slot_ids = self._slot_id_map()
        units = []
        lanes_now = self.runtime.get_state().lanes
        for name in self._ordered_unit_names():
            lane_state = lanes_now.get(self.topo.lane_of_oams(name))
            oam = self.oams[name]
            slots = [{"id": slot_ids[(name, bay)], "bay": bay,
                     "ready": bool(oam.bay_loadable(bay)),
                     "loaded": bool(oam.hub_hes_value[bay])
                     or self._flow_holds_bay(
                         lane_state, oam.oams_idx, bay)}
                    for bay in range(self.topo.bays_of(name))]
            units.append({
                "id": str(oam.oams_idx), "name": name,
                "kind": self.topo.kind_of(name),
                "topology": self._ui_topology_kind(name),
                "lane": self.topo.lane_of_oams(name),
                "connected": bool(getattr(oam, "connected", True)),
                "slots": slots})
        return units

    def _ui_groups(self):
        slot_ids = self._slot_id_map()
        world = self._status_world()
        groups = []
        for gname in sorted(self.topo.groups):
            slots = [slot_ids[entry] for entry in self.topo.groups[gname]
                     if entry in slot_ids]
            lane = self.group_lane.get(gname)
            next_bay = self._group_next_bay(world, gname, lane)
            groups.append({"name": gname, "lane": lane, "slots": slots,
                           # The bay a load of this group would take now, and
                           # the temperature it holds, so a load can heat to
                           # it before the filament moves (C2 §5.6).
                           "next_bay": (list(next_bay)
                                        if next_bay is not None else None),
                           "next_filament_temp_c":
                               self._bay_filament_temp_c(next_bay)})
        return groups

    def _status_world(self):
        """The lane world a load is reduced against, or None when it cannot
        be built (a snapshot not ready, a status fixture). Never raises: the
        status is published on every poll."""
        try:
            return self.build_world(self.reactor.monotonic())
        except Exception:
            return None

    def _group_next_bay(self, world, group, lane):
        """The bay a load of `group` would take now, or None.

        The reducer's own selection (`oams_state._group_candidates` over the
        same world a load gets), so a UI and the command it mirrors can never
        disagree about which bay is next.
        """
        if world is None:
            return None
        lw = world.lanes.get(lane)
        if lw is None:
            return None
        for unit in S._group_candidates(lw, group):
            if lw.ready.get(unit):
                return unit
        return None

    def _lane_pressure(self, fps_name):
        """FPS compression for lane `fps_name`, 0.0 (no pressure) to 1.0
        (fully compressed). Republished only once it moves by
        PRESSURE_DEADBAND, so ADC noise around one value does not resend the
        lanes on every status poll (docs/UI_API.md 'Model')."""
        fps = self.fpss.get(fps_name)
        value = self._fps_status_value(fps) if fps is not None else None
        if value is None:
            return None
        published = self._published_pressure.get(fps_name)
        if published is None or abs(value - published) >= PRESSURE_DEADBAND:
            published = value
            self._published_pressure[fps_name] = published
        return round(min(max(published, 0.0), 1.0), 2)

    def _lane_regulators(self, fps_name, lane):
        """The units whose hub motor regulates the lane's pressure: the loaded
        unit if one is loaded, else every unit on the lane, in order."""
        if lane.unit is not None and lane.unit[0] in self.oam_by_idx:
            return [self.oam_by_idx[lane.unit[0]]]
        return self.lane_oams.get(fps_name, ())

    def _lane_set_point(self, fps_name, lane):
        """The compression the feeding unit's hub motor regulates to: the
        loaded unit's if one is loaded, else the first unit on the lane."""
        for oam in self._lane_regulators(fps_name, lane):
            target = getattr(oam, "fps_target", None)
            if target is not None:
                return round(float(target), 2)
        return None

    def _lane_pressure_band(self, fps_name, lane):
        """[low, high]: the band the same unit's regulator keeps the pressure
        in (its fps_lower_threshold and fps_upper_threshold), or None when
        no unit reports a valid one. Informational: a reading outside it is
        not a fault by itself."""
        for oam in self._lane_regulators(fps_name, lane):
            low = getattr(oam, "fps_lower_threshold", None)
            high = getattr(oam, "fps_upper_threshold", None)
            if low is None or high is None:
                continue
            low, high = round(float(low), 2), round(float(high), 2)
            if 0.0 <= low < high <= 1.0:
                return [low, high]
        return None

    def _lane_status(self, fps_name, lane):
        status = self._lane_status_base(fps_name, lane)
        # Additive and present only while `following` is null, so every other
        # lane's published shape is unchanged.
        reason = self._follower_unknown_reason(lane)
        if reason is not None:
            status["motion_blocked_reason"] = reason
        # Additive, and present only while a toolchange or unload on the lane
        # failed and is not finished (docs/guide/macro-sequence.md).
        fault = self.__dict__.get("_toolchange_faults", {}).get(fps_name)
        if fault is not None:
            status["toolchange_fault"] = dict(fault)
        # Additive, and present only while a load that stopped short of the
        # toolhead has left this bay's filament past its hub.
        short = self._short_bay(lane)
        if short is not None:
            status["stopped_short"] = list(short)
        return status

    def _lane_status_base(self, fps_name, lane):
        current_slot = (self._slot_id_by_unit().get(lane.unit)
                        if lane.unit is not None else None)
        return {"op": lane.op, "group": lane.group, "unit": lane.unit,
                "runout": lane.runout, "following": lane.following,
                "follower": ("following" if lane.following
                             else "unknown" if lane.following is None
                             else "standby" if getattr(lane, "standby", False)
                             else "off"),
                "since": lane.since, "message": lane.message,
                # UI API v1 additive fields (docs/UI_API.md); every field
                # above is unchanged.
                "state": lane.op.lower(), "current_slot": current_slot,
                "direction": lane.direction,
                "pressure": self._lane_pressure(fps_name),
                "set_point": self._lane_set_point(fps_name, lane),
                "pressure_band": self._lane_pressure_band(fps_name, lane),
                # C2 v2 fields (H1).
                "reload_target": (list(lane.reload_target)
                                  if lane.reload_target is not None else None),
                "runout_from": (list(lane.runout_from)
                                if lane.runout_from is not None else None),
                "stage": (None if not lane.stage_plan else
                          {"plan": list(lane.stage_plan),
                           "index": lane.stage_index,
                           "failed": lane.stage_failed,
                           "labels": dict(lane.stage_labels),
                           "detail": lane.stage_detail}),
                "motion_stage": self._lane_motion_stage(lane),
                "extruder": self.fpss[fps_name].extruder_name,
                "motion_settled": self._motion_settled(fps_name, lane),
                # The loaded bay's working temperature, so an unload can heat
                # to it (C2 §4.2). null when the lane holds nothing, or when
                # the component has not pushed one for that bay.
                "filament_temp_c": self._bay_filament_temp_c(lane.unit)}

    def _heat_for_unload(self, fps, unit):
        """Bring the lane's extruder to the loaded bay's working temperature
        (within 5 C, the threshold _OAMS_TOOLHEAD_EJECT uses) when it is
        colder. Nothing to do without a pushed temperature or a heater."""
        if not hasattr(self, "oam_by_idx"):
            return
        temp = self._bay_filament_temp_c(unit)
        if not temp or temp <= 0:
            return
        lane_fps = getattr(self, "fpss", {}).get(fps)
        name = getattr(lane_fps, "extruder_name", None)
        if not name:
            return
        heater = self.printer.lookup_object(name, None)
        if heater is None or not hasattr(heater, "get_status"):
            return
        current = heater.get_status(self.reactor.monotonic()).get(
            "temperature")
        if current is not None and current >= temp - 5:
            return
        gcode = self.printer.lookup_object("gcode")
        gcode.respond_info("Heating %s to %d before the reverse follower"
                           % (name, temp))
        gcode.run_script_from_command(
            "SET_HEATER_TEMPERATURE HEATER=%s TARGET=%d\n"
            "TEMPERATURE_WAIT SENSOR=%s MINIMUM=%d" % (name, temp, name,
                                                       temp - 5))

    def _bay_filament_temp_c(self, unit):
        """The temp_c pushed for one [unit_idx, bay] pair, or None (C2 §4.5)."""
        if unit is None:
            return None
        oam = self.oam_by_idx.get(unit[0])
        getter = getattr(oam, "bay_filament", None)
        if not callable(getter):
            return None      # a follower has one bay and no spool link
        return (getter(unit[1]) or {}).get("temp_c")

    def _lane_motion_stage(self, lane):
        """The firmware motion-stage name of the lane's loaded or busy unit
        (C2 §5.3, diagnostic only), or None when there is no such unit or it
        has published no domain sample yet. While a runout reloads, the unit
        being loaded is the busy one."""
        unit = (lane.reload_target if lane.runout == S.RUNOUT_LOADING
                else lane.unit)
        if unit is None:
            return None
        oam = self.oam_by_idx.get(unit[0])
        if oam is None:
            return None
        domain = (getattr(oam, "_telemetry", None) or {}).get("domain") or {}
        return domain.get("motion_stage_name")

    def _follower_unit_ok(self, fps, lane):
        """The lane's units can take a follower command right now. A unit
        still running a fault clear answers Busy: wait for it."""
        unit = self.oam_by_idx.get(lane.unit[0]) if lane.unit else None
        if unit is None or ams_family.motion_block_reason(
                getattr(unit, "capabilities", None) or {}) is not None:
            return False
        return not any(not getattr(oam, "hardware_snapshot_ready", True)
                       or getattr(oam, "motion_available", True) is False
                       or not oam.connected
                       or self._clearing(oam)
                       for oam in self.lane_oams.get(fps, []))

    @staticmethod
    def _clearing(oam):
        in_flight = getattr(oam, "fault_clear_in_flight", None)
        return bool(callable(in_flight) and in_flight())

    # A load, unload or calibration waits at most this long for a fault clear
    # of its lane's units to end (OAMS.FAULT_CLEAR_BUSY_S, about 2.5 s on an
    # idle unit behind Cortex Bridge 31).
    FAULT_CLEAR_MOTION_WAIT_S = 4.0

    def _wait_for_fault_clears(self, fps):
        """Runtime.request's hook before a load, unload or calibration
        starts: while a unit of the lane runs a fault clear this host sent,
        wait for it to end (bounded), yielding to the reactor. Returns the
        reason to give up instead (a Stop meanwhile), or None."""
        units = [oam for oam in self.lane_oams.get(fps, [])
                 if callable(getattr(oam, "fault_clear_remaining", None))]
        reactor = self.reactor
        deadline = reactor.monotonic() + self.FAULT_CLEAR_MOTION_WAIT_S
        waited = False
        while True:
            now = reactor.monotonic()
            left = max([oam.fault_clear_remaining(now) for oam in units]
                       or [0.0])
            if left <= 0.0 or now >= deadline:
                break
            if not waited:
                logging.info("OpenAMS: lane %s waits %.1f s for a fault clear"
                             " to end before it moves", fps, left)
                waited = True
            try:
                reactor.pause(min(deadline, now + min(left, 0.1)))
            except Exception:
                break       # where pausing is not allowed: send it now
        if waited and fps in getattr(self, "_stop_requested", ()):
            return STOPPED_TEXT
        return None

    def _reestablish_followers_after_restart(self):
        """Resolve an unknown follower on a LOADED lane, and finish a pending
        forward-follower re-arm. Bounded, never a permanent block.

        `_resync_lane` (startup, ClearErrors, fault clear) is effect-free and
        publishes `following=None`, which keeps `motion_settled` false. A
        completed load leaves a LOADED lane at rest with the forward follower
        armed, so once the lane is provably idle and healthy the manager
        commands exactly that, through the same path as `OAMSM_FOLLOWER
        ENABLE=1 DIRECTION=1`. When the unit refuses it, or the command is not
        confirmed (the unit may still be finishing a reverse unload), the
        lane is first put into a known stopped state (`following=False`, which
        makes it `motion_settled` so a UI can act), then the forward follower
        is retried with a backoff (FOLLOWER_RETRY_BACKOFF) while the lane
        stays idle. After the last try the lane stays stopped (or unknown if
        even the stop was not confirmed) until ClearErrors or a restart
        starts a new resolution. A lane that has nothing pending and a known
        follower is never touched. Any unmet precondition does nothing; the
        lane is looked at again on the next tick."""
        if not self.ready or self._startup_resync_pending:
            return
        get_state = getattr(self.runtime, "get_state", None)
        if get_state is None:
            return  # a manager built without a runtime (status fixtures)
        pending = self.__dict__.setdefault("_follower_rearm", {})
        gave_up = self.__dict__.setdefault("_follower_gave_up", set())
        now = self.reactor.monotonic()
        if self._update_held(now):
            return
        active = self._followers_active(now)
        for fps, lane in list(get_state().lanes.items()):
            rec = pending.get(fps)
            # A print's arming of a unit that can rest its follower is sent
            # even when the lane reads following: the unit may have rested
            # it by itself.
            forced = bool((rec or {}).get("force"))
            if lane.op != S.OP_LOADED or lane.unit is None or (
                    lane.following is True and not forced):
                pending.pop(fps, None)
                gave_up.discard(fps)
                continue
            if not active and self._standby_capable(lane):
                # While the printer is Idle it rests instead
                # (_rest_followers); an arming left over from before is moot.
                pending.pop(fps, None)
                continue
            if rec is None:
                if lane.following is not None:
                    gave_up.discard(fps)
                    continue
                if fps in gave_up:
                    continue
                rec = pending[fps] = {"tries": 0, "next": 0.0}
            printing = rec.get("print", False)
            if printing:
                eligible = self._print_arm_eligible(fps, lane)
            else:
                eligible = self._motion_settled(
                    fps, lane, allow_unknown_follower=True)
            if (not eligible or not self._follower_unit_ok(fps, lane)
                    or now < rec["next"]):
                continue
            rec["tries"] += 1
            try:
                self.runtime.dispatch(S.Follow(fps, 1, S.FOLLOWER_FORWARD))
            except Exception:
                logging.exception("OAMS: could not re-establish the follower"
                                  " on lane %s", fps)
            refusal = self._follower_refusal(lane.unit)
            after = get_state().lanes.get(fps)
            if (not refusal and after is not None and after.following is True):
                logging.info("OAMS: lane %s: re-established the forward"
                             " follower", fps)
                pending.pop(fps, None)
                gave_up.discard(fps)
                self.__dict__.setdefault("_follower_refreshed", {})[fps] = now
                continue
            logging.warning(
                "OAMS: lane %s: the forward follower could not be"
                " re-established (%s), try %d of %d", fps,
                refusal or "not confirmed", rec["tries"],
                len(FOLLOWER_RETRY_BACKOFF) + 1)
            if not printing and (after is None or after.following is not False):
                # Establish a known stopped state so the lane is not blocked.
                self._stop_followers([fps])
                after = get_state().lanes.get(fps)
            if rec["tries"] > len(FOLLOWER_RETRY_BACKOFF):
                if printing and self._print_job_active(now):
                    # A failure pauses the print, never prints on without
                    # the follower (owner's rule). It is tried again while
                    # paused, where the lane is settled, and RESUME queues
                    # the print's arming again.
                    self._pause_for_follower(fps, lane)
                    pending[fps] = {"tries": 0,
                                    "next": now + FOLLOWER_RETRY_BACKOFF[0]}
                    continue
                pending.pop(fps, None)
                if after is not None and after.following is None:
                    gave_up.add(fps)
                logging.warning("OAMS: lane %s: giving up re-arming the"
                                " forward follower; the lane stays stopped"
                                " (OAMSM_FOLLOWER ENABLE=1 DIRECTION=1 arms it)",
                                fps)
                continue
            pending[fps] = rec
            rec["next"] = now + FOLLOWER_RETRY_BACKOFF[rec["tries"] - 1]

    # ------------------------------------------------- follower standby

    def _standby_capable(self, lane):
        """Whether the lane's loaded unit rests its follower in standby:
        only with `follower_standby: True`, and only on a unit whose bridge
        reports the reworked standby (AMS_CAP_FOLLOWER_STANDBY 2, Cortex
        Bridge firmware 43). A unit with the first standby (firmware 41 and
        42) is never sent it. Every other unit keeps the follower armed while
        a lane is loaded."""
        if not getattr(self, "follower_standby_enabled", False):
            return False
        units = getattr(self, "oam_by_idx", None) or {}
        unit = units.get(lane.unit[0]) if lane.unit is not None else None
        level = getattr(unit, "follower_standby_level", 0)
        return type(level) is int and level >= S.FOLLOWER_STANDBY_FIXED

    def _warn_first_follower_standby(self):
        """With `follower_standby: True`, one line per unit (once per
        Klipper start) for a unit whose bridge has only the first follower
        standby (Cortex Bridge firmware 41 or 42): it is never used, and the
        follower stays armed."""
        if not getattr(self, "follower_standby_enabled", False):
            return
        told = self.__dict__.setdefault("_follower_standby_warned", set())
        for name, oam in sorted(self.oams.items()):
            level = getattr(oam, "follower_standby_level", 0)
            if (type(level) is int and 0 < level < S.FOLLOWER_STANDBY_FIXED
                    and name not in told):
                told.add(name)
                self._runtime_warning(
                    "OpenAMS: %s: follower standby needs Cortex Bridge"
                    " firmware 43; the follower stays armed" % name)

    def _printer_idle(self, now):
        """Klipper's idle_timeout reads Idle: nothing ran for its timeout and
        its idle G-code (the motors off) has run. A manager without an
        idle_timeout object (status fixtures) is never idle."""
        idle = getattr(self, "idle_timeout", None)
        if idle is None:
            return False
        try:
            return idle.get_status(now).get("state") == "Idle"
        except Exception:
            return False

    def _followers_active(self, now):
        """Whether the followers that can rest are wanted armed: whenever
        idle_timeout is not Idle (Printing or Ready: a print, a manual move
        or extrusion, a macro, or less than its timeout since one), and while
        a print is printing or paused. Klipper's idle_timeout ignores a
        pause, so a pause longer than its timeout goes Idle (its idle G-code
        turns the motors and heaters off); the paused print keeps its
        followers armed all the same."""
        return (not self._printer_idle(now)
                or self._print_stats_state(now) in ("printing", "paused"))

    def _queue_standby(self, fps_names):
        """Rest these lanes' followers once they are settled while the
        printer is Idle (Klipper started, a unit came back, the update hold
        ended); while it is not, nothing rests."""
        self.__dict__.setdefault("_standby_wanted", set()).update(fps_names)
        gave_up = self.__dict__.setdefault("_standby_gave_up", set())
        gave_up.difference_update(fps_names)

    def _arm_followers_for_activity(self, now):
        """When the printer stops being Idle (idle_timeout goes Printing: a
        print start, a resume, a manual move or extrusion, a macro), queue
        the forward follower for every idle LOADED lane of a unit that uses
        standby, whatever the lane reads. The re-arm loop sends it with the
        bounded retry of a print's arming: G-code runs, so the lane is not
        settled. Klipper starting while the printer is not Idle counts as
        leaving Idle. True when something was queued."""
        active = self._followers_active(now)
        was = self.__dict__.get("_followers_were_active")
        self._followers_were_active = active
        if not active or was is True:
            # Nothing at a first look after a start (None) while Idle; a
            # first look at a printer that is not Idle arms at once, even
            # while a macro still runs.
            return False
        get_state = getattr(getattr(self, "runtime", None), "get_state", None)
        if get_state is None or self._update_held(now):
            return False    # the hold's release arms them
        pending = self.__dict__.setdefault("_follower_rearm", {})
        gave_up = self.__dict__.setdefault("_follower_gave_up", set())
        queued = False
        for fps, lane in get_state().lanes.items():
            if (lane.unit is None or not self._standby_capable(lane)
                    or not self._print_arm_eligible(fps, lane)):
                continue
            gave_up.discard(fps)
            pending[fps] = {"tries": 0, "next": 0.0, "print": True,
                            "force": True}
            queued = True
        return queued

    def _handle_idle_timeout_printing(self, print_time):
        """Klipper's idle_timeout went Printing: a move or a timed command
        was just queued. Its first move starts at least 250 ms from now
        (Klipper's start buffer), so a printer leaving Idle has its resting
        followers armed in the next reactor turn, not at the next monitor
        tick. Nothing waits here: this runs inside Klipper's toolhead."""
        if (not getattr(self, "ready", False)
                or self.__dict__.get("_followers_were_active") is not False):
            return
        reactor = getattr(self, "reactor", None)
        if reactor is not None:
            reactor.register_callback(self._arm_followers_now)

    def _arm_followers_now(self, eventtime):
        """The fast arming after idle_timeout left Idle (see
        _handle_idle_timeout_printing). It shares the monitor tick's guard:
        a tick busy with a unit is let finish first."""
        if getattr(self, "_monitor_busy", False):
            self.reactor.register_callback(
                self._arm_followers_now,
                self.reactor.monotonic() + FOLLOWER_ARM_BUSY_RETRY_S)
            return
        self._monitor_busy = True
        try:
            if self._arm_followers_for_activity(self.reactor.monotonic()):
                self._reestablish_followers_after_restart()
        except Exception:
            logging.exception("OAMS: could not arm the followers")
        finally:
            self._monitor_busy = False

    def _refresh_followers(self, now):
        """While the followers are wanted armed (the printer not Idle, or a
        print printing or paused), send each following lane of a unit that
        uses standby its forward follower again every FOLLOWER_REFRESH_S, so
        the unit never rests it on its own then (a long print, a long manual
        session or a long pause included). The update hold wins; a lane with
        a flow or a re-arm of its own is left to them."""
        stamps = self.__dict__.setdefault("_follower_refreshed", {})
        get_state = getattr(getattr(self, "runtime", None), "get_state", None)
        if (get_state is None or not self._followers_active(now)
                or self._update_held(now)):
            stamps.clear()
            return
        pending = self.__dict__.setdefault("_follower_rearm", {})
        for fps, lane in list(get_state().lanes.items()):
            if (lane.op != S.OP_LOADED or lane.unit is None
                    or lane.following is not True
                    or lane.direction != S.FOLLOWER_FORWARD
                    or fps in pending or not self._standby_capable(lane)):
                stamps.pop(fps, None)
                continue
            last = stamps.get(fps)
            if last is None:
                stamps[fps] = now
                continue
            if (now - last < FOLLOWER_REFRESH_S
                    or not self._print_arm_eligible(fps, lane)
                    or not self._follower_unit_ok(fps, lane)):
                continue
            stamps[fps] = now
            try:
                self.runtime.dispatch(S.Follow(fps, 1, S.FOLLOWER_FORWARD))
            except Exception:
                logging.exception("OAMS: could not refresh the follower on"
                                  " lane %s", fps)
            after = get_state().lanes.get(fps)
            if (self._follower_refusal(lane.unit) or after is None
                    or after.following is not True):
                # The print's bounded re-arm takes it from here.
                pending[fps] = {"tries": 0, "next": 0.0, "print": True,
                                "force": True}

    def _rest_followers(self, now):
        """While the printer is Idle (idle_timeout: nothing ran for its
        timeout, the motors are off) and no print is printing or paused,
        rest the follower of a loaded lane of a unit that uses standby: when
        the printer goes Idle, when a load or unload flow ends with the lane
        loaded while it is Idle, when Klipper starts or the unit comes back
        or the update hold ends while it is Idle, and whenever the follower
        state is unknown. It rests as soon as the lane is settled (no fault,
        the units reachable). Standby is a known stopped state, so the lane
        stays settled. A follower started from the console while Idle is
        left as it is. Never while the printer is not Idle or a print is
        printing or paused, and the update hold (which stopped every
        follower) wins."""
        rest = self.__dict__.setdefault("_follower_rest", {})
        wanted = self.__dict__.setdefault("_standby_wanted", set())
        gave_up = self.__dict__.setdefault("_standby_gave_up", set())
        seen = self.__dict__.setdefault("_follower_rest_seen", {})
        get_state = getattr(getattr(self, "runtime", None), "get_state", None)
        if get_state is None:
            return
        lanes = get_state().lanes
        for fps, lane in lanes.items():
            # A load or unload flow that ended with the lane loaded.
            mark = (lane.op, lane.op_gen)
            if seen.get(fps, mark) != mark and lane.op == S.OP_LOADED:
                wanted.add(fps)
            seen[fps] = mark
        active = self._followers_active(now)
        was_active = self.__dict__.get("_follower_rest_active", False)
        self._follower_rest_active = active
        if active:
            rest.clear()
            wanted.clear()
            gave_up.clear()
            return
        if was_active:
            # The printer went Idle with no print printing or paused.
            wanted.update(lanes)
            gave_up.clear()
        if self._update_held(now):
            rest.clear()
            return
        pending = self.__dict__.get("_follower_rearm", {})
        for fps, lane in list(lanes.items()):
            if (lane.op != S.OP_LOADED or lane.unit is None
                    or not self._standby_capable(lane)):
                rest.pop(fps, None)
                wanted.discard(fps)
                continue
            needed = fps in wanted or (lane.following is None
                                       and fps not in gave_up)
            settled = (fps not in pending
                       and self._motion_settled(fps, lane,
                                                allow_unknown_follower=True)
                       and not S._stage_macro_active(lane)
                       and fps not in self.__dict__.get("_heat_waiting", ())
                       and self._follower_unit_ok(fps, lane))
            entry = rest.get(fps)
            if not needed:
                rest.pop(fps, None)
                continue
            if not settled:
                if entry is not None:
                    entry["due"] = None     # settles again first; tries kept
                continue
            if entry is None:
                entry = rest[fps] = {"due": None, "tries": 0}
            if entry["due"] is None:
                entry["due"] = now
            if now < entry["due"]:
                continue
            if self._followers_active(self.reactor.monotonic()):
                break       # the printer left Idle meanwhile: it arms
            entry["tries"] += 1
            try:
                self.runtime.dispatch(S.Follow(fps, S.FOLLOWER_STANDBY,
                                               S.FOLLOWER_FORWARD))
            except Exception:
                logging.exception("OAMS: could not rest the follower on lane"
                                  " %s", fps)
            after = get_state().lanes.get(fps)
            if (not self._follower_refusal(lane.unit) and after is not None
                    and after.standby):
                logging.info("OAMS: lane %s: the follower rests in standby",
                             fps)
                rest.pop(fps, None)
                wanted.discard(fps)
                gave_up.discard(fps)
                continue
            why = self._follower_refusal(lane.unit) or "no confirmation"
            # Not resting: stop it, so the lane is in a known stopped state
            # and stays usable, as after a refused re-arm.
            self._stop_followers([fps])
            if entry["tries"] > len(FOLLOWER_REST_RETRY_S):
                logging.warning("OAMS: lane %s: the follower standby was not"
                                " confirmed (%s); the follower is stopped"
                                " instead until the printer is used again,"
                                " or a restart or reconnect", fps, why)
                rest.pop(fps, None)
                wanted.discard(fps)
                gave_up.add(fps)
                continue
            logging.info("OAMS: lane %s: the follower standby was not"
                         " confirmed (%s); stopped, trying again in %d s",
                         fps, why, FOLLOWER_REST_RETRY_S[entry["tries"] - 1])
            entry["due"] = now + FOLLOWER_REST_RETRY_S[entry["tries"] - 1]

    # A unit that stops feeding a print says so only in its own telemetry
    # (a latched motion fault: a stalled follow, a jam) or, with a firmware
    # that reports it, as a forward follower failure. Bridge 74 raises no
    # fault event for a following lane and keeps commanding the follow, so on
    # voron350 (2026-12-03) the print went on with the extruder dragging the
    # filament through the PTFE. These pause the print, once per fault.
    UNIT_FAULT_REPAUSE_S = 10.0
    # A unit that stops feeding without any fault (voron350 2026-12-03: after
    # a clear, an AMS HT accepted the follower and never moved): the extruder
    # advanced PROGRESS_EXTRUDED_MM since the unit's encoder last moved by
    # PROGRESS_MIN_CLICKS (about 1.1 counts a millimetre on every family)
    # pauses the print. The distance is several buffer travels (the HT's is
    # about 15 mm): a healthy unit draws on its buffer first and feeds in
    # bursts, so a short distance trips on healthy prints (a guard at 20 mm
    # paused one, 2026-12-03); a dead unit shows no counts at any distance.
    PROGRESS_EXTRUDED_MM = 100.0
    PROGRESS_MIN_CLICKS = 5

    def _check_printing_unit_faults(self, now):
        """Pause a print whose feeding unit raised a motion fault (a latch in
        its domain telemetry that was not there when the print started; never
        a dryer or system fault), whose forward follower failed after it was
        acknowledged, or that is not feeding at all (_unit_not_feeding). One
        pause per latch or failure. A latch that is still there after RESUME
        pauses again (RESUME waits for the clear)."""
        seen = self.__dict__.setdefault("_unit_motion_fault_seen", {})
        baseline = self.__dict__.setdefault("_unit_fault_baseline", {})
        paused = self.__dict__.setdefault("_unit_fault_paused", {})
        handled = self.__dict__.setdefault("_unit_follower_failures_seen", {})
        get_state = getattr(getattr(self, "runtime", None), "get_state", None)
        if get_state is None:
            return
        state = self._print_stats_state(now)
        last = self.__dict__.get("_unit_fault_print_state")
        self._unit_fault_print_state = state
        for name, oam in self.oams.items():
            domain = (getattr(oam, "_telemetry", None) or {}).get("domain") \
                or {}
            seen[name] = domain.get("motion_fault") or 0
            if not seen[name]:
                baseline.pop(name, None)
                if paused.pop(name, None) is not None:
                    oam.print_fault_hold = False
        if state == "printing" and last not in ("printing", "paused"):
            # A print starts: what is latched now is not the print's.
            baseline.clear()
            baseline.update({n: c for n, c in seen.items() if c})
        printing = state == "printing"
        progress = self.__dict__.setdefault("_unit_progress", {})
        armed = self.__dict__.setdefault("_unit_progress_armed", {})
        if state is not None and state not in ("printing", "paused"):
            # The print ended (or none runs): a fault it paused for is no
            # longer the print's, so the stale-fault clear may act again.
            for name in list(paused):
                paused.pop(name)
                self.oams[name].print_fault_hold = False
        for fps, lane in get_state().lanes.items():
            if not printing or lane.op != S.OP_LOADED or lane.unit is None:
                progress.pop(fps, None)
            if lane.op != S.OP_LOADED or lane.unit is None:
                armed.pop(fps, None)
                continue
            found = next(((n, o) for n, o in self.oams.items()
                          if o.oams_idx == lane.unit[0]), None)
            if found is None:
                continue
            name, oam = found
            failures = getattr(oam, "forward_follower_failures", 0)
            new_failure = failures != handled.get(name, failures)
            handled[name] = failures
            if not printing:
                continue
            code = seen.get(name, 0)
            domain = (getattr(oam, "_telemetry", None) or {}).get("domain") \
                or {}
            fault = domain.get("motion_fault_name")
            reason = None
            if code and fault and fault != "none" and \
                    baseline.get(name) != code:
                held = paused.get(name)
                if held is None or held[0] != code:
                    reason = "reports %s" % fault
                elif now - held[1] >= self.UNIT_FAULT_REPAUSE_S:
                    reason = ("still reports %s: clear it (Clear errors,"
                              " OAMSM_CLEAR_ERRORS) before RESUME" % fault)
                if reason is not None:
                    paused[name] = (code, now)
                    oam.print_fault_hold = True
            if reason is None and new_failure:
                reason = getattr(oam, "forward_follower_failed", None) or \
                    "the unit's forward follower stopped"
            if reason is None and self._runout_stills_unit(lane):
                # The window starts afresh once the runout is over.
                progress.pop(fps, None)
            elif reason is None:
                reason = self._unit_not_feeding(fps, name, oam, now)
            recent = self.__dict__.setdefault("_unit_fault_pause_at", {})
            if reason is not None and \
                    now - recent.get(fps, -1e9) >= self.UNIT_FAULT_REPAUSE_S:
                # One PAUSE for one event: a follower failure followed by the
                # latch it leads to, before the first PAUSE has run, is one.
                recent[fps] = now
                self._pause_for_unit_fault(fps, lane, name, oam, reason)

    @staticmethod
    def _runout_stills_unit(lane):
        """Whether a runout keeps the lane's unit encoder still on purpose,
        so the extruder advancing is the runout working, not a unit that is
        not feeding (reported 2026-12-14: every coast paused as not feeding
        about every 100 mm). PAUSING feeds the last PAUSE_DISTANCE from an
        emptied hub; COASTING has stopped the follower so the print uses the
        tail in the tube; LOADING loads the spare (the lane's unit stays the
        empty one until it is loaded; the load has its own deadline). Each
        ends by distance or deadline. A coast whose follower stop went
        unconfirmed (following None) never reloads or pauses at the end of
        the tube, so there the check stays on: it is what stops that print
        running dry."""
        if lane.runout in (S.RUNOUT_PAUSING, S.RUNOUT_LOADING):
            return True
        return lane.runout == S.RUNOUT_COASTING and lane.following is False

    def _unit_not_feeding(self, fps, name, oam, now):
        """The reason to pause when the extruder has advanced
        PROGRESS_EXTRUDED_MM since the encoder of the unit feeding `fps` last
        changed (a dead unit shows no counts at any distance); else None.
        Measured from the last movement, not from a window's oldest sample, so
        a unit that fed and then died is caught after the same distance."""
        progress = self.__dict__.setdefault("_unit_progress", {})
        extruder = getattr(self.fpss.get(fps), "extruder", None)
        position = getattr(extruder, "last_position", None)
        clicks = getattr(oam, "encoder_clicks", None)
        if not isinstance(position, (int, float)) or \
                not isinstance(clicks, (int, float)):
            progress.pop(fps, None)
            return None
        # Armed only once this unit's count has been seen to report: non-zero
        # or changing since the lane was loaded from it (the load moves it).
        # A count a family never reports stays 0 and never pauses a print.
        armed = self.__dict__.setdefault("_unit_progress_armed", {})
        entry = armed.get(fps)
        if entry is None or entry[0] != name:
            entry = armed[fps] = [name, clicks, False]
        if clicks or clicks != entry[1]:
            entry[2] = True
        if not entry[2]:
            progress.pop(fps, None)
            return None
        mark = progress.get(fps)
        if mark is None or mark[0] != name or \
                abs(clicks - mark[1]) >= self.PROGRESS_MIN_CLICKS:
            progress[fps] = (name, clicks, position)
            return None
        advanced = position - mark[2]
        if advanced < self.PROGRESS_EXTRUDED_MM:
            return None
        progress[fps] = (name, clicks, position)
        return ("is not feeding: its encoder moved %d counts while the"
                " extruder advanced %.0f mm" % (abs(clicks - mark[1]),
                                                advanced))

    def _pause_for_unit_fault(self, fps, lane, name, oam, reason):
        """Pause the print for a fault of the unit feeding `fps`: the lane
        reads as not following (the print's re-arm brings the follower back
        after the clear and RESUME), and the PAUSE runs in a reactor callback
        of its own, as in _pause_for_follower."""
        label = (oam._unit_label() if callable(getattr(oam, "_unit_label",
                                                        None)) else name)
        group = getattr(lane, "group", None)
        text = ("%s %s while feeding %s; the print is paused. Clear the fault"
                " (Clear errors), check the filament path, then RESUME."
                % (label, reason, group or "lane %s" % fps))
        logging.warning("OpenAMS: %s", text)
        try:
            self.runtime.dispatch(S.FollowerApplied(fps, lane.unit, False))
        except Exception:
            logging.exception("OAMS: could not mark the follower of lane %s"
                              " stopped", fps)
        runtime = self.runtime
        self.reactor.register_callback(
            lambda eventtime: runtime._pause(text))

    def _pause_for_follower(self, fps, lane):
        """Pause the print because the lane's forward follower could not be
        armed. The PAUSE runs in a reactor callback of its own: from the
        monitor tick it would wait for the G-code mutex behind the print."""
        idx = lane.unit[0] if lane.unit is not None else None
        name = next((n for n, oam in self.oams.items()
                     if oam.oams_idx == idx), "lane %s" % fps)
        reason = ("%s: the follower could not be re-armed; RESUME retries"
                  % name)
        logging.warning("OpenAMS: %s (lane %s)", reason, fps)
        runtime = self.runtime
        self.reactor.register_callback(
            lambda eventtime: runtime._pause(reason))

    def _print_arm_eligible(self, fps, lane):
        """A LOADED lane with nothing running on it, so a print may arm the
        forward follower that feeds the extruder."""
        return (lane.op == S.OP_LOADED and lane.unit is not None
                and lane.runout == S.RUNOUT_IDLE
                and not S._stage_macro_active(lane)
                and not lane.uncertain_follower_units
                and fps not in self._heat_waiting)

    def _arm_followers_for_print(self, now):
        """Printing needs the forward follower, and nothing else arms it when
        a lane was left stopped (a failed flow, a refused re-arm) or unknown.
        On each start or resume of a print job, queue the forward follower for
        every idle LOADED lane that does not have it; the re-arm loop sends it
        with the same bounded retry. Never stops anything."""
        active = self._print_job_active(now)
        was = self.__dict__.get("_print_was_active", False)
        self._print_was_active = active
        if not active or was:
            return
        if self._update_held(now):
            # A print needs its follower more than a bridge update needs the
            # hold (cortex-bridge.py refuses to update during a print).
            self._release_update_hold("a print started")
        get_state = getattr(self.runtime, "get_state", None)
        if get_state is None:
            return
        pending = self.__dict__.setdefault("_follower_rearm", {})
        self.__dict__.setdefault("_follower_gave_up", set()).clear()
        for fps, lane in get_state().lanes.items():
            capable = (lane.unit is not None
                       and self._standby_capable(lane))
            if ((lane.following is not True or capable)
                    and self._print_arm_eligible(fps, lane)):
                # A unit that can rest its follower is armed at every start
                # and resume, whatever the lane reads.
                pending[fps] = {"tries": 0, "next": 0.0, "print": True,
                                "force": capable}

    def _follower_unknown_reason(self, lane):
        """Why a lane with `following` null withholds motion, or None."""
        if lane.following is not None:
            return None
        if lane.uncertain_follower_units:
            return ("follower state unconfirmed: a follower command was not"
                    " acknowledged by the unit")
        return ("follower state unknown (restart or failed follower command);"
                " the manager re-establishes the forward follower once the"
                " lane is idle and its units are ready, or send OAMSM_FOLLOWER"
                " ENABLE=1 DIRECTION=1 FPS=<lane>")

    def _motion_settled(self, fps_name, lane, allow_unknown_follower=False):
        """Whether nothing is moving on the lane and no motion action is in
        progress: the published form of the motion-safety predicate a UI
        offers load/unload against (C2 §5.6). `following` may be True: an
        armed follower on an idle LOADED lane is the normal state."""
        if lane.op not in (S.OP_UNLOADED, S.OP_LOADED):
            return False
        if lane.runout != S.RUNOUT_IDLE:
            return False
        # A manager built without __init__ (status fixtures) has no
        # idle_timeout object; _is_printing treats that as not printing.
        now = self.reactor.monotonic()
        printing = (self._is_printing(now)
                    if getattr(self, "idle_timeout", None) is not None
                    else False)
        if printing:
            return False
        if lane.following is None and not allow_unknown_follower:
            return False
        if lane.uncertain_follower_units:
            return False
        # A lane failure is a `pause` fault: it withholds motion (C2 §5.6/§5.7).
        if lane.message in LANE_FAILURE_MESSAGES:
            return False
        state = self.runtime.get_state()
        for physical_lane, record in state.firmware_faults.items():
            if physical_lane == 255 or record[0] == fps_name:
                return False
        for oam in self.lane_oams.get(fps_name, []):
            if not oam.connected or getattr(oam, "unreachable", None):
                return False
        # A stop or pause fault on any unit of the lane withholds motion
        # (C2 §5.6/§5.7); an `info` fault does not.
        for oam in self.lane_oams.get(fps_name, []):
            for fault in self._unit_faults(oam, state, fps_name):
                if fault["severity"] in ("stop", "pause"):
                    return False
        if self._positioning_units(fps_name):
            return False
        return True

    def _positioning_units(self, fps_name):
        """The units on the lane the driver reports as positioning a freshly
        inserted spool (H16). A unit without the notion — a follower, or a
        driver that never learned the method — is never positioning."""
        units = []
        for oam in self.lane_oams.get(fps_name, []):
            bays_fn = getattr(oam, "positioning_bays", None)
            if callable(bays_fn) and bays_fn():
                units.append(oam)
        return units

    def _flow_holds_bay(self, lane, oams_idx, bay):
        """True when the lane is LOADED from this bay and an OpenAMS flow is
        running on it (a recent active macro plan, or a heat wait). The unit's
        own tip pull-back flickers the hub sensor then; the lane, not the
        sensor, says the bay still holds the filament. A real removal ends the
        flow and the lane resyncs, so it is never hidden for longer."""
        if (lane is None or lane.op != S.OP_LOADED
                or lane.unit != (oams_idx, bay)):
            return False
        if S._stage_macro_active(lane):
            return (self.reactor.monotonic() - lane.stage_since
                    <= S.STAGE_FLOW_FRESH_S)
        return False

    def _debounce_bays(self, unit, device, lane):
        """Publish a flow-held bay as loaded even while the hub flickers."""
        for entry in device.get("bays") or ():
            if (not entry.get("loaded") and self._flow_holds_bay(
                    lane, unit.oams_idx, entry.get("index"))):
                entry["loaded"] = True

    def _enrich_device(self, name, unit, device, state, lanes_by_fps):
        """The C2 §4.4/§4.8/§5.6 v2 additions for one `devices[name]`:
        `faults`, `follower_uncertain` and each bay's `supported_actions`.
        `device` is the unit driver's own status, enriched in place."""
        fps = self.topo.lane_of_oams(name)
        lane = lanes_by_fps.get(fps)
        faults = self._unit_faults(unit, state, fps)
        self._debounce_bays(unit, device, state.lanes.get(fps))
        device["faults"] = faults
        device["follower_uncertain"] = any(
            unit.oams_idx == entry[0]
            for ln in state.lanes.values()
            for entry in (ln.uncertain_follower_units or ()))
        mmu_ops = self._enrich_mmu_ops(name, device)
        # A `stop` fault on the unit withholds every motion action (C2 §5.6).
        # H15: a unit that may not move filament withholds them too.
        stop = any(fault["severity"] == "stop" for fault in faults)
        if ams_family.motion_block_reason(
                getattr(unit, "capabilities", None) or {}) is not None:
            stop = True
        if self._arrival_block_reason(unit, fps) is not None:
            stop = True
        # H16: while the unit positions a freshly inserted spool every motion
        # command answers BUSY, so no bay of it offers a motion action.
        if self._positioning_units(fps):
            stop = True
        # A unit that stopped sending frames is offline: `connected` is the
        # reachability of C2 §4.4, so a UI shows it offline instead of
        # inferring that from a fault.
        if getattr(unit, "unreachable", None):
            device["connected"] = False
        # An AMS unit offers a motion or calibration action on a bay only
        # when it reports it (a capability-limited unit reports some of them
        # unavailable). A klipper-mmu unit's bay actions
        # are its own (C5 §7.1) and are left as they are.
        unit_actions = (
            tuple(device["supported_actions"])
            if (self.topo.family_of(name) in AMS_FAMILIES
                and device.get("supported_actions") is not None) else None)
        for bay in device.get("bays") or ():
            bay["supported_actions"] = self._bay_actions(
                lane, unit.oams_idx, bay, stop, mmu_ops, unit_actions)

    def _mmu_op_actions(self, name):
        """The klipper-mmu op tokens this unit really offers (C5 §7.1).

        Only a klipper-mmu family has them, and `home` needs a selector to
        move, so a feeder-per-lane unit offers preload, unpreload and eject
        only. The family profile is the single source (src/ams_family.py)."""
        family = self.topo.family_of(name)
        if family not in ams_family.KLIPPER_MMU_FAMILIES:
            return ()
        profile = ams_family.profile(family)
        return tuple(op for op in MMU_UNIT_OPS if profile.get(op))

    def _enrich_mmu_ops(self, name, device):
        """Publish a klipper-mmu unit's own ops as capability flags and
        action tokens (C2 §4.4.1/§5.6), and return them for the bay table.
        An AMS unit's profile carries none of them, so it publishes none
        either."""
        ops = self._mmu_op_actions(name)
        if not ops:
            return ()
        device["supported_actions"] = [
            action for action in (device.get("supported_actions") or ())
            if action not in MMU_UNIT_OPS] + list(ops)
        capabilities = device.setdefault("capabilities", {})
        for op in MMU_UNIT_OPS:
            capabilities[op] = op in ops
        return ops

    @staticmethod
    def _unit_has_work(unit, state, fps):
        """Whether the lane is using this unit: loading, unloading,
        calibrating or holding a spool of it, a reload aimed at it, or a
        failed operation of it still on display. A silent unit with none of
        that is merely offline; it only becomes a fault when it stops work."""
        lane = state.lanes.get(fps)
        if lane is None:
            return False
        idx = unit.oams_idx
        for ref in (lane.unit, lane.reload_target, lane.fault_unit):
            if ref is not None and ref[0] == idx:
                return True
        return False

    def _unit_faults(self, unit, state, fps):
        """The §4.8 fault entries for one unit: each latched firmware fault on
        the unit's lane or system-wide (key 255), plus a failed lane."""
        faults = []
        # H9: a unit the connect guard refused reports that first, as a stop
        # fault, so the UI withholds its motion actions and names the reason.
        refusal = getattr(unit, "connect_refusal", None)
        if refusal:
            faults.append({
                "severity": "stop", "code": "connect_refused",
                "text": (getattr(unit, "capabilities", None) or {}).get(
                    "connect_refusal", refusal),
                "bay": None, "actions": [], "source": "firmware"})
        # H9d: a unit that went silent past its host watchdog is unreachable;
        # nothing clears it but its frames coming back.
        unreachable = getattr(unit, "unreachable", None)
        if unreachable and self._unit_has_work(unit, state, fps):
            faults.append({
                "severity": "stop", "code": "unit_unreachable",
                "text": unreachable, "bay": None, "actions": [],
                "source": "firmware"})
        # A unit that needs host arrival confirmation on a lane with no
        # toolhead-side arrival signal can neither load nor auto-reload; say
        # so on the unit for as long as the configuration stays that way.
        arrival = self._arrival_block_reason(unit, fps)
        if arrival is not None:
            faults.append({
                "severity": "info", "code": "arrival_signal_missing",
                "text": arrival, "bay": None, "actions": [],
                "source": "config"})
        resolve = getattr(unit, "_controller_fault_name", None)
        # A klipper-mmu unit latches a raw km_fault value and names it itself:
        # the C5 §7.6 severities, codes and action tokens are its own, and a
        # UI must never see the wire number. An AMS unit has no such hook.
        describe = getattr(unit, "firmware_fault_info", None)
        for physical_lane, record in state.firmware_faults.items():
            if physical_lane != 255 and record[0] != fps:
                continue
            entry = (describe(record[1], physical_lane)
                     if callable(describe) else None)
            if entry is None:
                code = resolve(record[1]) if resolve is not None else None
                if not code:
                    code = str(record[1])
                entry = {
                    "severity": ("pause" if code in PAUSE_FIRMWARE_FAULTS
                                 else "info" if code in INFO_FIRMWARE_FAULTS
                                 else "stop"),
                    "code": code, "text": code, "bay": None,
                    "actions": ["clear_errors"], "source": "firmware"}
            faults.append(entry)
        # The unit's own decoded fault names, straight from its domain
        # telemetry (C2 §5.7). A name the runtime latch already carries is
        # not repeated.
        domain = (getattr(unit, "_telemetry", None) or {}).get("domain") or {}
        for key in ("motion_fault_name", "system_fault_name",
                    "dryer_fault_name"):
            name = domain.get(key)
            if not name or name == "none":
                continue
            if any(fault["code"] == name for fault in faults):
                continue
            if name in PAUSE_FIRMWARE_FAULTS:
                severity = "pause"
            elif name in INFO_FIRMWARE_FAULTS:
                severity = "info"
            else:
                # C2 §5.7: every latched firmware fault not in the pause or
                # info list is `stop`, the dryer's sensor faults included: a
                # unit raises them as dryer faults that stop the dryer, not
                # as informational monitoring.
                severity = "stop"
            # Clear errors (the host's Reset) is the one way a UI offers: it
            # clears the unit's latch and resyncs the lane in one go.
            # OAMS_CLEAR_FAULT stays a console command (2026-11-12).
            entry = {
                "severity": severity, "code": name, "text": name,
                "bay": None, "actions": ["clear_errors"],
                "source": "firmware"}
            if name == "lane_obstructed":
                bay = self._obstructed_bay(unit)
                entry["bay"] = bay
                entry["text"] = LANE_OBSTRUCTED_TEXT % (
                    bay if bay is not None else "?")
            if name == "dryer_start_refused":
                entry["text"] = DRYER_START_REFUSED_TEXT
            if name == "rfid_tag_error":
                entry["text"] = RFID_TAG_ERROR_TEXT
            if name == "host_communication_lost":
                # The unit deconfigured itself; only FIRMWARE_RESTART brings
                # it back, so nothing here clears it.
                entry["severity"] = "stop"
                entry["actions"] = []
                if getattr(unit, "session_lost", None):
                    entry["text"] = unit.session_lost
            faults.append(entry)
        stuck = self._clear_stuck().get(next(
            (name for name, oam in self.oams.items() if oam is unit), None))
        if stuck:
            # A code that went away takes its "did not clear" note with it;
            # one still latched says the last Reset could not clear it.
            stuck &= {fault["code"] for fault in faults}
            for fault in faults:
                if (fault["code"] in stuck and fault.get("actions")
                        and fault.get("source") == "firmware"):
                    fault["text"] = "%s %s" % (fault["text"],
                                               CLEAR_STUCK_TEXT)
        lane_state = state.lanes.get(fps)
        if (lane_state is not None
                and lane_state.message in LANE_FAILURE_MESSAGES):
            # The bay is named only on the unit that owns it: every unit of
            # a shared lane carries the fault, but only one holds that bay.
            ref = lane_state.fault_unit
            owns = ref is not None and ref[0] == unit.oams_idx
            faults.append({
                "severity": "pause", "code": lane_state.message,
                "text": lane_state.fault_text or lane_state.message,
                "bay": ref[1] if owns else None,
                "actions": (["retry_load", "clear_errors"]
                            if lane_state.message in ("load failed",
                                                      "reload failed")
                            else ["clear_errors"]),
                "source": "lane"})
        # Tag attribution (C2 §4.6): two bays holding one tag identity, the
        # clone case, as `info` faults; a tag never blocks a print.
        tag_reader = getattr(unit, "tag_reader", None)
        tag_faults = getattr(tag_reader, "faults", None)
        if callable(tag_faults):
            faults.extend(tag_faults())
        return faults

    @staticmethod
    def _obstructed_bay(unit):
        """The first bay whose hub sensor reads filament without its feeder
        inlet sensor, or None."""
        hub = getattr(unit, "hub_hes_value", None) or []
        f1s = getattr(unit, "f1s_hes_value", None) or []
        for bay in range(min(len(hub), len(f1s))):
            if hub[bay] and not f1s[bay]:
                return bay
        return None

    def _bay_actions(self, lane, oams_idx, bay, stop_fault, mmu_ops=(),
                     unit_actions=None):
        """The §5.6 per-bay action table for one bay: what this bay allows
        now, so a UI can gray out correctly.

        `unit_actions` is the unit's own `supported_actions` for an AMS unit
        (None for any other device): load, unload and calibrate_ptfe
        are offered only where the unit offers them. set_spool and clear_spool
        are host-side spool links, so no capability withholds them."""
        def offered(action):
            return unit_actions is None or action in unit_actions

        actions = []
        settled = bool(lane and lane.get("motion_settled"))
        if settled and not stop_fault:
            if (lane["op"] == S.OP_UNLOADED and lane["following"] is False
                    and bay.get("ready") and not bay.get("loaded")
                    and bay.get("calibration_state") == "configured"
                    and not bay.get("positioning") and offered("load")):
                actions.append("load")
            if (lane["op"] == S.OP_LOADED and lane.get("unit") is not None
                    and tuple(lane["unit"]) == (oams_idx, bay["index"])
                    and offered("unload")):
                actions.append("unload")
            if (lane["op"] == S.OP_UNLOADED and bay.get("ready")
                    and offered("calibrate_ptfe")):
                actions.append("calibrate_ptfe")
        if bay.get("ready"):
            actions.append("set_spool")
        if bay.get("spool_id") is not None:
            actions.append("clear_spool")
        # A klipper-mmu unit's own bay ops are offered per bay like its
        # load/unload, and the unit's admission answers whether this bay can
        # do it right now (C5 §7.1); `home` is the unit's, not a bay's.
        actions.extend(op for op in mmu_ops if op != "home")
        return actions

    def _ui_lanes(self):
        """The UI API v1 "lanes" array (docs/UI_API.md): one entry per FPS
        lane, in topology order. Shared by get_status()'s "lanes" and
        _build_ui_api_status()'s "lanes", so the array is built in one place."""
        state = self.runtime.get_state()
        lanes = []
        for fps_name in self.topo.fps_names:
            lane = state.lanes.get(fps_name)
            if lane is None:
                continue
            ls = self._lane_status(fps_name, lane)
            lanes.append({
                "id": fps_name, "state": ls["state"],
                "current_group": lane.group, "current_slot": ls["current_slot"],
                "following": bool(lane.following), "direction": int(lane.direction),
                "message": lane.message, "pressure": ls["pressure"],
                "set_point": ls["set_point"]})
        return lanes

    def _build_ui_api_status(self):
        """The complete HelixScreen UI API v1 payload (docs/UI_API.md):
        api_version, schema, ready, commands, lanes (the versioned array),
        units, groups. Embedded under the openams/status webhook's "api" key,
        and folded into get_status() (the oams_manager status object read
        through printer.objects.subscribe/query, which is what HelixScreen
        actually reads) via the same _ui_lanes() builder."""
        return {"api_version": UI_API_VERSION, "schema": UI_API_SCHEMA,
                "ready": self.ready, "commands": self._ui_commands(),
                "lanes": self._ui_lanes(), "units": self._ui_units(),
                "groups": self._ui_groups()}

    def _topology_status(self):
        t = self.topo
        return {
            "schema_version": 1,
            "fps": list(t.fps_names),
            "oams": {n: {"idx": t.idx_of(n), "lane": t.lane_of_oams(n),
                         "kind": t.kind_of(n), "family": t.family_of(n),
                         "bays": t.bays_of(n),
                         "capabilities": getattr(self.oams[n],
                                                 "capabilities", {})}
                     for n in t.oams},
            "groups": {g: {"lane": t.lane_of_group(g),
                           "bays": ["%s-%d" % e for e in t.groups[g]]}
                       for g in t.groups}}

    def get_status(self, eventtime):
        state = self.runtime.get_state()
        lanes_by_fps = {fps: self._lane_status(fps, lane)
                        for fps, lane in state.lanes.items()}
        # Back-compat: current_group is the group on the first loaded lane.
        current_group = None
        for lane in state.lanes.values():
            if lane.op == S.OP_LOADED and lane.group:
                current_group = lane.group
                break
        devices = {name: unit.get_webhook_status()
                   for name, unit in self.oams.items()}
        for name, unit in self.oams.items():
            self._enrich_device(name, unit, devices[name], state, lanes_by_fps)
        status = {"schema_version": 2, "ready": self.ready,
                  "current_group": current_group,
                  "topology": self._topology_status(),
                  "devices": devices,
                  "settings": dict(self._settings())}
        # HelixScreen UI API v1 (docs/UI_API.md): "lanes" is the versioned
        # array, addressed by released HelixScreen builds through
        # printer.objects.subscribe/query. "lanes_by_fps" is additive,
        # outside the v1 contract: the same per-FPS dict this field has
        # always published (each entry already carries the v1
        # current_slot/pressure/set_point/state/direction fields added in
        # _lane_status), kept under this new name so it does not collide
        # with the v1 array.
        status["lanes"] = self._ui_lanes()
        status["lanes_by_fps"] = lanes_by_fps
        status["api_version"] = UI_API_VERSION
        status["schema"] = UI_API_SCHEMA
        status["commands"] = self._ui_commands()
        status["units"] = self._ui_units()
        status["groups"] = self._ui_groups()
        status["ams_reset"] = self._ams_reset_status()
        return status

    def _fps_status_value(self, fps):
        """Return the status-safe FPS value for read-only reporting."""
        return fps.get_status(self.reactor.monotonic()).get("fps_value")

    def make_helix_backend(self, machine_backend):
        """Bind this live reducer/runtime to HELIX semantic operations.

        The import is lazy so stock Klipper, where HELIX is not installed,
        never loads it.
        """
        from .helix_backend import HelixOpenAMSBackend

        return HelixOpenAMSBackend(self, machine_backend)

    def _webhook_status(self, request):
        state = self.runtime.get_state()
        status = {"ready": self.ready, "units": len(self.oams),
                  "fps": {}, "lanes": {}, "filament_groups": {},
                  "devices": {}}
        for fps_name, fps in self.fpss.items():
            status["fps"][fps_name] = {"value": self._fps_status_value(fps),
                                       "extruder": fps.extruder_name}
        for fps_name, lane in state.lanes.items():
            status["lanes"][fps_name] = self._lane_status(fps_name, lane)
        for gname in self.topo.groups:
            status["filament_groups"][gname] = {
                "lane": self.group_lane.get(gname),
                "bays": ["%s-%d" % (oams_name, bay)
                         for (oams_name, bay) in self.topo.groups[gname]]}
        for name, unit in self.oams.items():
            status["devices"][name] = unit.get_webhook_status()
        # Preserve the original webhook fields (above) while additionally
        # publishing the full UI API v1 snapshot (docs/UI_API.md) below its
        # "api" key, which is a separate namespace from this webhook's own
        # top-level "lanes" dict, so its versioned "lanes" array can be
        # complete here with no collision.
        status["api"] = self._build_ui_api_status()
        request.send({"status": {"openams": status}})

    def _webhook_topology(self, request):
        # Read-only model for a UI to render lanes/OAMS/groups and build edits.
        request.send({"topology": self._topology_status()})

    def _webhook_cancel_load(self, request):
        state = self.runtime.get_state()
        loading = [fps for fps, lane in state.lanes.items()
                   if lane.op == S.OP_LOADING]
        if loading:
            for fps in loading:
                self.runtime.dispatch(S.Cancel(fps))
            request.send({"result": "cancel requested"})
        else:
            request.send({"result": "no load in progress"})

    # ------------------------------------------------------------------- stop

    def _lane_running_sequence(self, fps):
        """A lane is running a sequence when it has an active macro plan, a
        firmware load or unload in flight, or a heat wait in progress."""
        lane = self.runtime.get_state().lanes.get(fps)
        if lane is None:
            return False
        return (S._stage_macro_active(lane)
                or lane.op in (S.OP_LOADING, S.OP_UNLOADING)
                or fps in self._heat_waiting)

    def _webhook_stop(self, request):
        """openams/stop [lane]: stop the whole running sequence (C3). Sets the
        lane's stop flag, which OAMSM_HEAT_WAIT and OAMSM_CHECK_STOP turn into
        a raise at the next boundary, and cancels the firmware load or unload
        in flight right now, the way openams/cancel_load does."""
        stopped = self.stop_sequences(request.get("lane", None))
        request.send({"result": "stopping" if stopped else "nothing running"})

    def stop_sequences(self, lane=None):
        """Stop the running sequence on `lane`, or on every lane running one
        when `lane` is None. True when there was one to stop; an unknown lane
        has none."""
        if lane is not None and lane not in self.fpss:
            return False
        targets = [lane] if lane is not None else list(self.fpss)
        stopped = False
        for fps in targets:
            if not self._lane_running_sequence(fps):
                continue
            stopped = True
            self._stop_requested.add(fps)
            self.runtime.dispatch(S.Cancel(fps))
        return stopped

    def _menu_stop(self, *_args):
        """The LCD menu's Stop entry was opened (oams_menu.cfg): stop every
        running sequence, as openams/stop does without a lane. Never raises:
        it runs inside Klipper's menu key handling."""
        try:
            stopped = self.stop_sequences()
            self.printer.lookup_object("gcode").respond_info(
                "OpenAMS: Stop from the printer's menu: %s"
                % ("stopping" if stopped else "nothing running"))
        except Exception:
            logging.exception("OpenAMS: the menu's Stop failed")

    def _stop_lane(self, gcmd, heater=None):
        """The lane a stop check applies to: FPS=, else the lane that owns
        `heater`, else the sole lane, else the one lane with a plan or an
        operation in flight. None when it cannot be told (a check then does
        nothing rather than guess)."""
        name = gcmd.get("FPS", None)
        if name is not None:
            return name if name in self.fpss else None
        if heater is not None:
            owned = [fps for fps, unit in self.fpss.items()
                     if getattr(unit, "extruder_name", None) == heater]
            if len(owned) == 1:
                return owned[0]
        fps, problem = self._stage_lane(gcmd)
        return fps if problem is None else None

    def _apply_stop(self, fps):
        """A stop has taken effect on a lane (a check raised, or a cancelled
        operation ended the macro): fail the current step, say so in the lane's
        message, put back any heat the sequence raised, and clear the flag."""
        if fps not in self._stop_requested:
            return
        self._stop_requested.discard(fps)
        self.runtime.dispatch(S.Stopped(fps))
        self._note_flow_failure(fps)
        self._restore_raised_heat(fps)

    def _restore_raised_heat(self, fps):
        """Set the lane's extruder back to the target _OAMS_PLAN recorded when
        the sequence raised it, never during a print."""
        plan = self.printer.lookup_object("gcode_macro _OAMS_PLAN", None)
        variables = getattr(plan, "variables", None) or {}
        if int(variables.get("raised", 0) or 0) != 1:
            return
        stats = self.printer.lookup_object("print_stats", None)
        if stats is not None:
            state = stats.get_status(self.reactor.monotonic()).get("state")
            if state == "printing":
                return
        heater = getattr(self.fpss[fps], "extruder_name", None)
        if not heater:
            return
        target = float(variables.get("pre_target", 0.0) or 0.0)
        self.printer.lookup_object("gcode").run_script_from_command(
            "SET_HEATER_TEMPERATURE HEATER=%s TARGET=%s\n"
            "SET_GCODE_VARIABLE MACRO=_OAMS_PLAN VARIABLE=raised VALUE=0"
            % (heater, target))

    cmd_CHECK_STOP_help = ("Raise 'Stopped by the user' when the user asked to"
                           " stop the running sequence")

    def cmd_CHECK_STOP(self, gcmd):
        """C3: a macro calls this right before each step and hook. Does
        nothing unless openams/stop flagged the lane, or a reverse follower
        that was acknowledged has since stopped (the unload must not go on
        retracting against a unit that no longer pulls back)."""
        fps = self._stop_lane(gcmd)
        if fps is not None and fps in self._stop_requested:
            self._apply_stop(fps)
            raise gcmd.error(STOPPED_TEXT)
        self._raise_follower_failure(fps, gcmd)

    def _raise_follower_failure(self, fps, gcmd):
        """Raise (once) the failure of a lane's running reverse follower,
        after stopping the lane's followers. Nothing when none failed."""
        for oam in self._lane_oams_for(fps):
            reason = getattr(oam, "follower_failed", None)
            if reason:
                oam.follower_failed = None
                self._stop_followers([fps] if fps is not None else self.fpss)
                raise gcmd.error("OpenAMS stopped the unload: %s. Inspect"
                                 " the filament path before retrying"
                                 % reason)

    def _lane_oams_for(self, fps):
        """The units of `fps`, or every unit when the lane is unknown."""
        lane_oams = getattr(self, "lane_oams", {})
        if fps is not None and fps in lane_oams:
            return list(lane_oams[fps])
        return list(getattr(self, "oams", {}).values())

    cmd_HEAT_WAIT_help = ("Wait for a heater to reach a minimum, like"
                          " TEMPERATURE_WAIT, but stoppable by the user")

    def cmd_HEAT_WAIT(self, gcmd):
        """C3: TEMPERATURE_WAIT that polls with the reactor and raises
        'Stopped by the user' as soon as the lane's stop flag is set."""
        heater = gcmd.get("HEATER")
        minimum = gcmd.get_float("MINIMUM")
        fps = self._stop_lane(gcmd, heater)
        obj = self.printer.lookup_object(heater, None)
        if obj is None or not hasattr(obj, "get_status"):
            raise gcmd.error("OAMSM_HEAT_WAIT: unknown heater '%s'" % heater)
        if fps is not None:
            self._heat_waiting.add(fps)
        try:
            while True:
                # An emergency stop turns the heater off, so the wait would
                # never end and would keep the G-code queue (FIRMWARE_RESTART
                # included) blocked; stock TEMPERATURE_WAIT stops here too.
                if self.printer.is_shutdown():
                    raise gcmd.error("OAMSM_HEAT_WAIT: the printer is shut down")
                if fps is not None and fps in self._stop_requested:
                    self._apply_stop(fps)
                    raise gcmd.error(STOPPED_TEXT)
                now = self.reactor.monotonic()
                temperature = obj.get_status(now).get("temperature")
                if temperature is not None and temperature >= minimum:
                    return
                self.reactor.pause(now + HEAT_WAIT_POLL)
        finally:
            if fps is not None:
                self._heat_waiting.discard(fps)

    # --------------------------------------------------------------- commands

    def register_commands(self):
        gcode = self.printer.lookup_object("gcode")
        report_gcode_errors_once(gcode)
        for name, handler, desc in (
            ("OAMSM_UNLOAD_FROM_TOOLHEAD", self.cmd_UNLOAD_FROM_TOOLHEAD,
             self.cmd_UNLOAD_FROM_TOOLHEAD_help),
            ("OAMSM_LOAD_TO_TOOLHEAD", self.cmd_LOAD_TO_TOOLHEAD,
             self.cmd_LOAD_TO_TOOLHEAD_help),
            ("OAMSM_UNLOAD_FILAMENT", self.cmd_UNLOAD_FILAMENT,
             self.cmd_UNLOAD_FILAMENT_help),
            ("OAMSM_LOAD_FILAMENT", self.cmd_LOAD_FILAMENT,
             self.cmd_LOAD_FILAMENT_help),
            ("OAMSM_VALIDATE_LOAD", self.cmd_VALIDATE_LOAD,
             self.cmd_VALIDATE_LOAD_help),
            ("OAMSM_FOLLOWER", self.cmd_FOLLOWER, self.cmd_FOLLOWER_help),
            ("OAMSM_UPDATE_HOLD", self.cmd_UPDATE_HOLD,
             self.cmd_UPDATE_HOLD_help),
            ("OAMSM_RESET_AMS_IDS", self.cmd_RESET_AMS_IDS,
             self.cmd_RESET_AMS_IDS_help),
            ("OAMSM_CURRENT_LOADED_GROUP", self.cmd_CURRENT_LOADED_GROUP,
             self.cmd_CURRENT_LOADED_GROUP_help),
            ("OAMSM_CLEAR_ERRORS", self.cmd_CLEAR_ERRORS,
             self.cmd_CLEAR_ERRORS_help),
            ("OAMSM_ABANDON", self.cmd_ABANDON, self.cmd_ABANDON_help),
            ("OAMSM_TOOLCHANGE", self.cmd_TOOLCHANGE,
             self.cmd_TOOLCHANGE_help),
            ("OAMSM_RETRY", self.cmd_RETRY, self.cmd_RETRY_help),
            ("OAMSM_STAGE", self.cmd_STAGE, self.cmd_STAGE_help),
            ("OAMSM_CHECK_STOP", self.cmd_CHECK_STOP,
             self.cmd_CHECK_STOP_help),
            ("OAMSM_HEAT_WAIT", self.cmd_HEAT_WAIT, self.cmd_HEAT_WAIT_help),
            ("OAMSM_LOAD_FILAMENT_CANCEL", self.cmd_LOAD_FILAMENT_CANCEL,
             self.cmd_LOAD_FILAMENT_CANCEL_help),
            ("OAMSM_CREATE_GROUP", self.cmd_CREATE_GROUP,
             self.cmd_CREATE_GROUP_help),
            ("OAMSM_DELETE_GROUP", self.cmd_DELETE_GROUP,
             self.cmd_DELETE_GROUP_help),
            ("OAMSM_ASSIGN_BAY", self.cmd_ASSIGN_BAY, self.cmd_ASSIGN_BAY_help),
            ("OAMSM_SET_BAY_SPOOL", self.cmd_SET_BAY_SPOOL,
             self.cmd_SET_BAY_SPOOL_help),
            ("OAMSM_CLEAR_BAY_SPOOL", self.cmd_CLEAR_BAY_SPOOL,
             self.cmd_CLEAR_BAY_SPOOL_help),
            ("OAMSM_SET_BAY_FILAMENT", self.cmd_SET_BAY_FILAMENT,
             self.cmd_SET_BAY_FILAMENT_help),
            ("OAMSM_SCREEN", self.cmd_SCREEN, self.cmd_SCREEN_help),
            ("OAMSM_SET_TRAY_INFO", self.cmd_SET_TRAY_INFO,
             self.cmd_SET_TRAY_INFO_help),
            ("OAMSM_UNASSIGN_BAY", self.cmd_UNASSIGN_BAY,
             self.cmd_UNASSIGN_BAY_help),
            ("OAMSM_SET_OPTION", self.cmd_SET_OPTION,
             self.cmd_SET_OPTION_help),
            ("OAMSM_SELFTEST", self.cmd_SELFTEST, self.cmd_SELFTEST_help),
        ):
            gcode.register_command(name, handler, desc=desc)
        self._register_fault_clear_routes(gcode)
        self._register_mmu_op_routes(gcode)

    def _register_mmu_op_routes(self, gcode):
        """Route OAMS_PRELOAD/UNPRELOAD/EJECT/HOME OAMS=<idx> to the unit.

        klipper-mmu reaches these four operations only through its own
        KLIPPER_MMU_* commands, so OpenAMS publishes them under the OAMS_*
        names and the OAMS= key the UIs already address a unit by (C3 §2).
        Every unit gets a route, including one that cannot do the operation:
        a refusal that names the reason is what a UI needs, where an
        unregistered command would only say the name is unknown."""
        for name in self._ordered_unit_names():
            index = str(self.oams[name].oams_idx)
            for command, op in MMU_UNIT_COMMANDS:
                def route(gcmd, command=command, op=op):
                    return self._cmd_unit_mmu_op(command, op, gcmd)
                gcode.register_mux_command(
                    command, "OAMS", index, route,
                    desc=MMU_UNIT_COMMANDS_HELP[command])

    def _cmd_unit_mmu_op(self, command, op, gcmd):
        """One klipper-mmu op on the unit OAMS= names, through the unit object.

        The unit owns the wire, so it also owns the refusal: whatever it
        raises (a busy path, a latched fault, a read-only unit) is what the
        caller is told, under this command's name (C3 §2)."""
        try:
            index = int(gcmd.get("OAMS", None))
        except (TypeError, ValueError):
            raise gcmd.error("%s: OAMS=<idx> is required" % command)
        name = self.unit_name_by_idx.get(index)
        if name is None:
            raise gcmd.error("%s: no OpenAMS unit with index %s"
                             % (command, index))
        family = self.topo.family_of(name)
        if family not in ams_family.KLIPPER_MMU_FAMILIES:
            raise gcmd.error("%s: unit %s is not a klipper-mmu unit"
                             % (command, name))
        if not ams_family.profile(family).get(op):
            raise gcmd.error("%s: unit %s feeds each lane independently, so "
                             "it has no selector to home" % (command, name))
        unit = self.oams[name]
        method = getattr(unit, op, None)
        if not callable(method):
            raise gcmd.error("%s: unit %s does not support %s"
                             % (command, name, op))
        bay = None if op == "home" else self._mmu_op_bay(gcmd, command, name)
        try:
            if bay is None:
                method()
            else:
                method(bay)
        except Exception as exc:
            raise gcmd.error("%s: %s" % (command, exc))
        gcmd.respond_info("%s: %s" % (
            command, "unit %s" % name if bay is None
            else "unit %s bay %d" % (name, bay)))

    def _mmu_op_bay(self, gcmd, command, name):
        """The bay one klipper-mmu op addresses, from `SPOOL=<bay>`."""
        raw = gcmd.get("SPOOL", None)
        if raw is None:
            raise gcmd.error("%s: SPOOL=<bay> is required" % command)
        try:
            bay = int(raw)
        except (TypeError, ValueError):
            raise gcmd.error("%s: SPOOL must be a bay number" % command)
        if not 0 <= bay < self.topo.bays_of(name):
            raise gcmd.error("%s: bay %s is outside unit %s" % (command, raw,
                                                              name))
        return bay

    def _register_fault_clear_routes(self, gcode):
        """Route OAMS_CLEAR_FAULT OAMS=<idx> to the unit that owns the index.

        C2 §5.7's `clear_fault` is that one command for every family, and the
        UIs send it verbatim. An AMS unit registers the mux command itself
        (src/oams.py); a unit that recovers differently — a klipper-mmu unit
        acknowledges the fault instead — registers it here, under its own
        index, so the name and the token stay what the UIs already speak."""
        for name in self._ordered_unit_names():
            unit = self.oams.get(name)
            route = getattr(unit, "register_fault_clear_command", None)
            if callable(route):
                route(gcode)

    cmd_SELFTEST_help = "Report OpenAMS wiring/health (read-only diagnostics)"

    def cmd_SELFTEST(self, gcmd):
        """Non-destructive bring-up check: confirms every OAMS connected, the
        negotiated protocol per unit, sensor readings, the validated topology
        and live lane state, and flags anything suspicious. Moves no filament."""
        lines = ["OpenAMS self-test:"]
        warns = []
        for name, fps in self.fpss.items():
            value = self._fps_status_value(fps)
            value_text = "unavailable" if value is None else "%.3f" % value
            lines.append("  FPS %s: value=%s extruder=%s"
                         % (name, value_text,
                            getattr(fps, "extruder_name", "?")))
            if value is None:
                warns.append("FPS %s feedback unavailable" % name)
            if getattr(fps, "extruder", None) is None:
                warns.append("FPS %s extruder unresolved" % name)
        oams_versions = set()
        for short, oam in sorted(self.oams.items()):
            kind = self.topo.kind_of(short)
            bays = self.topo.bays_of(short)
            connected = oam.connected
            sensors_available = (getattr(oam, "hardware_snapshot_ready", True)
                                 and oam.f1s_hes_value is not None
                                 and oam.hub_hes_value is not None)
            if sensors_available:
                ready = [b for b in range(bays) if oam.f1s_hes_value[b]]
                loaded = [b for b in range(bays) if oam.hub_hes_value[b]]
            else:
                warns.append("%s %s sensor snapshot unavailable" % (kind, short))
            lines.append(
                "  %s %s (idx %s) lane %s: %s, %s"
                % (kind.upper(), short, oam.oams_idx, oam.fps_name,
                   "connected" if connected else "NOT CONNECTED",
                   oam.protocol_summary()))
            if kind == "follower":
                lines.append("    pre(ready)=%s post(loaded)=%s"
                             " path_length=%.1fmm fps_stale=%s ff_underrun=%s"
                             % (oam.f1s_hes_value[0] if sensors_available
                                else "unavailable",
                                oam.hub_hes_value[0] if sensors_available
                                else "unavailable",
                                oam.path_length_mm, oam.fps_stale,
                                oam.ff_underrun))
                if oam.path_length_mm <= 0:
                    warns.append("follower %s path_length is 0 (runout will"
                                 " pause instead of auto-reloading)" % short)
            else:
                oams_versions.add(oam.protocol_version)
                lines.append("    bays ready=%s loaded=%s"
                             % ((ready or "-") if sensors_available
                                else "unavailable",
                                (loaded or "-") if sensors_available
                                else "unavailable"))
            if not connected:
                warns.append("%s %s firmware commands not resolved"
                             % (kind, short))
            # H9: a refused unit is named here, with the guard's reason, so
            # bring-up says why the unit will not be operated.
            refusal = getattr(oam, "connect_refusal", None)
            if refusal:
                lines.append("    REFUSED: %s" % refusal)
                warns.append("%s %s refused: %s" % (kind, short, refusal))
        if len(oams_versions) > 1:
            warns.append("mixed OAMS firmware protocol versions %s"
                         % sorted(str(v) for v in oams_versions))
        for g in self.topo.groups:
            bays = ",".join("%s-%d" % e for e in self.topo.groups[g])
            lines.append("  group %s: lane=%s bays=%s"
                         % (g, self.topo.lane_of_group(g), bays or "(empty)"))
        for fps, ls in self.runtime.get_state().lanes.items():
            lines.append("  lane %s: op=%s group=%s unit=%s following=%s"
                         % (fps, ls.op, ls.group, ls.unit, ls.following))
        lines.append("  RESULT: %s"
                     % ("PASS" if not warns else "WARN -> " + "; ".join(warns)))
        gcmd.respond_info("\n".join(lines))

    def _resolve_fps(self, gcmd, prefer_op=None, required=True):
        """Resolve which FPS lane a command targets. Optional FPS= parameter;
        defaults to the sole lane, or (when ambiguous) the single lane currently
        in prefer_op. Raises a gcode error when ambiguous (so macros do not sail
        past it), unless required=False, in which case None is returned."""
        name = gcmd.get("FPS", None)
        if name is not None:
            if name not in self.fpss:
                raise gcmd.error("Unknown FPS '%s'" % name)
            return name
        if len(self.fpss) == 1:
            return next(iter(self.fpss))
        if prefer_op is not None:
            state = self.runtime.get_state()
            match = [fps for fps, lane in state.lanes.items()
                     if lane.op == prefer_op]
            if len(match) == 1:
                return match[0]
        if required:
            raise gcmd.error("Multiple FPS present; specify FPS=<name>")
        return None

    def _motion_pending_units(self):
        """Unit short names whose motion is unavailable but can still return.

        A Klipper-MMU physical observation unit declares `motion_available` as
        a constant: it is read-only by design and never takes motion, so it
        must not hold the other units not-ready forever. A managed unit
        computes the flag, so its False is temporary and its sensor mirrors
        stay untrustworthy until its session comes back.
        """
        pending = []
        for name, oam in self.oams.items():
            if getattr(oam, "motion_available", True) is not False:
                continue
            if isinstance(inspect.getattr_static(type(oam),
                                                 "motion_available", None),
                          bool):
                continue
            pending.append(name)
        return pending

    def _lane_unit_names(self, fps):
        """Short names of the units feeding `fps` (a lane-addressed command
        moves every one of them, so every one of them gates it)."""
        lane_oams = getattr(self, "lane_oams", {})
        if fps not in lane_oams:
            return list(getattr(self, "oams", {}))
        names = getattr(self, "unit_name_by_idx", {})
        return [names.get(oam.oams_idx, str(oam.oams_idx))
                for oam in lane_oams[fps]]

    def _group_unit_names(self, group):
        """Short names of the units a group draws its bays from; none for a
        group that does not exist, so its own error is what the user sees."""
        names = getattr(self, "unit_name_by_idx", {})
        if group not in getattr(getattr(self, "topo", None), "groups", {}):
            return []
        return [names.get(index, str(index))
                for index in sorted({bay[0] for bay
                                     in self.topo.group_bays_idx(group)})]

    def _command_unit_names(self, gcmd):
        """The units a lane-addressed command targets: FPS=<lane>, else the
        sole lane, else every unit (it cannot be narrowed to one)."""
        lanes = getattr(self, "fpss", {})
        name = gcmd.get("FPS", None)
        if name is not None and name in lanes:
            return self._lane_unit_names(name)
        if len(lanes) == 1:
            return self._lane_unit_names(next(iter(lanes)))
        return list(getattr(self, "oams", {}))

    def _require_motion_available(self, gcmd, unit_names=None,
                                  stop_followers=False):
        """Refuse a motion command that targets a unit which cannot move.

        Only the units the command addresses are gated, so a read-only unit
        (a Klipper-MMU physical observation) refuses its own commands and
        names itself, while every other unit keeps working.
        """
        oams = getattr(self, "oams", {})
        if unit_names is None:
            unit_names = list(oams)
        unavailable = [name for name in unit_names
                       if getattr(oams.get(name), "motion_available",
                                  True) is False]
        if unavailable:
            if stop_followers:
                self._stop_followers(self.fpss)
            raise gcmd.error("OpenAMS motion unavailable for %s"
                             % ", ".join(sorted(unavailable)))

    def _require_hardware_snapshot(self, gcmd, unit_names=None):
        self._require_motion_available(gcmd, unit_names)
        unavailable = [name for name, oam in getattr(self, "oams", {}).items()
                       if not getattr(oam, "hardware_snapshot_ready", True)]
        if unavailable:
            raise gcmd.error("OpenAMS hardware snapshot unavailable for %s"
                             % ", ".join(sorted(unavailable)))

    def _stop_followers(self, fps_names, by_user=False):
        """Stop followers on the given lanes, both in the store (so
        LaneState.following stays truthful) and on every unit of the lane (to
        cover followers enabled directly on idle units). ``by_user``: the
        user asked for it, so a Reset leaves them off."""
        for fps in fps_names:
            # An explicit stop ends any pending forward re-arm of that lane.
            self.__dict__.get("_follower_rearm", {}).pop(fps, None)
            try:
                self.runtime.dispatch(S.Follow(fps, 0, S.FOLLOWER_REVERSE,
                                               by_user=by_user))
            except Exception:
                logging.exception("OpenAMS: failed to clear follower state on %s",
                                  fps)
            for oam in self.lane_oams[fps]:
                try:
                    response = oam.set_oams_follower(0, S.FOLLOWER_REVERSE)
                    # The direct stop covers orphan units absent from the
                    # lane's current selection. An MMU command admission is
                    # not proof that the follower stopped; only a confirmed
                    # response may clear its uncertain unit record.
                    if getattr(response, "follower_confirmed", True) is False:
                        continue
                    lane = self.runtime.get_state().lanes.get(fps)
                    if lane is not None:
                        for unit in lane.uncertain_follower_units:
                            if unit[0] == oam.oams_idx:
                                self.runtime.dispatch(
                                    S.FollowerApplied(fps, unit, False))
                except Exception:
                    logging.exception(
                        "OpenAMS: failed to stop follower unit %s on %s",
                        getattr(oam, "oams_idx", "?"), fps)

    cmd_CLEAR_ERRORS_help = ("Reset: clear the units' latched faults and the"
                             " error state of the OAMS; a follower you"
                             " switched off stays off")

    def cmd_CLEAR_ERRORS(self, gcmd):
        """Reset (docs/guide/macro-sequence.md): clear every unit's latched
        faults, then the error state of every unit that has any, and re-read
        the lanes. It loads and unloads nothing and resumes nothing. The
        monitor arms the forward follower of a loaded lane again afterwards,
        except one the user stopped (OAMSM_FOLLOWER ENABLE=0), which stays
        off. A toolchange that failed stays recorded, so RESUME or the panel's Retry still finishes
        it; Unload backs it out."""
        still_latched = self._reset_errors(gcmd)
        for fps, lane in sorted(self.runtime.get_state().lanes.items()):
            if getattr(lane, "stopped_by_user", False):
                gcmd.respond_info(
                    "OAMSM_CLEAR_ERRORS: the follower on lane %s stays off, as"
                    " you switched it off; OAMSM_FOLLOWER ENABLE=1 DIRECTION=1"
                    " FPS=%s or the next print turns it on" % (fps, fps))
            short = self._short_bay(fps)
            if short is not None:
                gcmd.respond_info(
                    "OAMSM_CLEAR_ERRORS: lane %s stays unloaded: a load of %s"
                    " stopped short of the toolhead; the next load or toolchange"
                    " from the panel, or OAMSM_UNLOAD_FILAMENT FPS=%s, rewinds"
                    " it first" % (fps, S.spool_name(
                        self.unit_name_by_idx.get(short[0], "OAMS %d"
                                                  % short[0]), short[1]), fps))
        faults, notes = self._tc_faults(), self._tc_notes()
        for fps, fault in sorted(faults.items()):
            note = notes.get(fps) or {}
            if (fault["panel"] and not fault["fed"]
                    and note.get("started", True) is False):
                # A load or unload from the panel that failed before its
                # plan started (a bay outside the group, say) moved
                # nothing: there is nothing to finish, and a retry would
                # only repeat the same refusal.
                faults.pop(fps, None)
                notes.pop(fps, None)
                gcmd.respond_info(
                    "OAMSM_CLEAR_ERRORS: %s on lane %s had not started;"
                    " cleared" % (self._fault_subject(fault), fps))
                continue
            gcmd.respond_info(
                "OAMSM_CLEAR_ERRORS: %s on lane %s is not finished: %s"
                % (self._fault_subject(fault), fps,
                   "RESUME finishes it" if not fault["panel"]
                   else "Retry finishes it, Abandon (OAMSM_ABANDON) forgets"
                        " it"))
        if still_latched:
            raise gcmd.error(
                "OAMSM_CLEAR_ERRORS: %s still latched after the clear; power"
                " the AMS off and on, then press Clear errors again"
                % "; ".join("%s on %s" % (", ".join(sorted(
                    self._clear_stuck().get(name) or ("a fault",))), name)
                            for name in still_latched))

    cmd_ABANDON_help = ("Forget a failed load or unload from the panel (the"
                        " filament stays where it stopped), then Reset")

    def cmd_ABANDON(self, gcmd):
        """The failed-toolchange alert's Abandon (2026-11-12). Reset keeps a
        failed toolchange so RESUME or Retry can finish it; Abandon forgets
        one the panel started, so the lane stops showing it as not finished,
        then runs the same Reset. A paused print's own fault is refused:
        RESUME, Unload or cancelling the print ends it."""
        faults = self._tc_faults()
        fps = gcmd.get("FPS", None)
        if fps is None:
            if not faults:
                raise gcmd.error("OAMSM_ABANDON: nothing is waiting to be"
                                 " finished")
            if len(faults) > 1:
                raise gcmd.error("OAMSM_ABANDON: name the lane with FPS= (%s)"
                                 % ", ".join(sorted(faults)))
            fps = next(iter(faults))
        fault = faults.get(fps)
        if fault is None:
            raise gcmd.error("OAMSM_ABANDON: nothing on lane %s is waiting"
                             " to be finished" % fps)
        if (not fault["panel"]
                and self._print_state() in ("printing", "paused")):
            raise gcmd.error(
                "OAMSM_ABANDON: %s on lane %s is the print's: RESUME retries"
                " it, Unload backs it out, or cancel the print"
                % (self._fault_subject(fault), fps))
        faults.pop(fps, None)
        self._tc_notes().pop(fps, None)
        gcmd.respond_info(
            "OAMSM_ABANDON: %s on lane %s abandoned; the filament stays where"
            " it stopped" % (self._fault_subject(fault), fps))
        still_latched = self._reset_errors(gcmd)
        if still_latched:
            raise gcmd.error(
                "OAMSM_ABANDON: %s still latched after the clear; power the"
                " AMS off and on, then press Clear errors"
                % "; ".join("%s on %s" % (", ".join(sorted(
                    self._clear_stuck().get(name) or ("a fault",))), name)
                            for name in still_latched))

    # A unit answers a fault clear when it accepts it, not when its recovery
    # ends, and a fault can look gone for a moment and latch again (seen on an
    # AMS 2 Pro's motor_drive_fault, 2026-11-08). So Reset judges the result
    # only after the unit's own recovery window (oams.CLEAR_FAULT_CHECK_S),
    # and waits a little longer for a slow unit before naming what stayed.
    FAULT_CLEAR_SETTLE_S = 15.0
    FAULT_CLEAR_WAIT_S = 20.0
    # Done sooner once every unit has shown no latch for this long: longer
    # than a fault took to come back (the motor_drive_fault above, about 5 s).
    FAULT_CLEAR_QUIET_S = 10.0

    def _reset_errors(self, gcmd):
        """Clear latched unit faults, then resync every unit and lane. Returns
        the units whose fault stayed latched. A read-only unit (a Klipper-MMU
        physical observation) never takes motion, so it holds no error state
        and its `clear_errors()` raises: it is skipped, not obeyed, so one such
        unit cannot block error recovery on the rest of the system."""
        skipped = [name for name in self._ordered_unit_names()
                   if getattr(self.oams[name], "motion_available",
                              True) is False]
        active = [name for name in self._ordered_unit_names()
                  if name not in skipped]
        self._require_hardware_snapshot(gcmd, active)
        # A unit with no fault latched gets only the no-fault (slot light)
        # clear, which leaves its running follower alone on Cortex Bridge 78
        # and later: such a lane keeps reading following through the resync.
        faulted = {name for name in active if self._latched_faults(name)}
        still_latched = self._clear_unit_faults(gcmd, active)
        stuck = self._clear_stuck()
        for name in active:
            stuck.pop(name, None)
        for name in still_latched:
            stuck[name] = set(self._latched_faults(name))
        self.stop_monitor()
        for name, oam in self.oams.items():
            if name not in skipped:
                oam.clear_errors()
        # A new resolution of any unknown follower starts from a clean slate.
        self.__dict__.setdefault("_follower_gave_up", set()).clear()
        # Taken now, not before the clears: a fault clear can wait up to
        # 20 s, and the lanes may have changed meanwhile.
        keep_following = self._lanes_keeping_follower(
            faulted | set(still_latched))
        self.runtime.dispatch(S.ClearErrors(keep_following=keep_following))
        self.start_monitor()
        if skipped:
            gcmd.respond_info("OAMSM_CLEAR_ERRORS: skipped read-only %s; "
                              "it holds no error state to clear"
                              % ", ".join(skipped))
        return still_latched

    def _lanes_keeping_follower(self, faulted):
        """The LOADED lanes reading following that a Reset leaves following:
        the unit had no fault latched (not in `faulted`), so it gets only
        the no-fault clear; its clear keeps a running follower (not an
        inline Follower, whose clear stops it); it sits behind a Cortex
        Bridge (link_status); and it reports the follow itself right now
        (domain motion_state 2, Cortex Bridge 78 and later, which keeps the
        follow through a no-fault clear). Older bridges report a standing
        follower as idle and keep the resync's unknown and re-arm."""
        get_state = getattr(getattr(self, "runtime", None), "get_state", None)
        if get_state is None:
            return frozenset()
        units = {getattr(oam, "oams_idx", None): (name, oam)
                 for name, oam in self.oams.items()}
        keep = set()
        for fps, lane in get_state().lanes.items():
            if (lane.op != S.OP_LOADED or lane.following is not True
                    or lane.unit is None or lane.unit[0] not in units):
                continue
            name, oam = units[lane.unit[0]]
            if name in faulted or self._latched_faults(name):
                continue
            caps = getattr(oam, "capabilities", None) or {}
            domain = ((getattr(oam, "_telemetry", None) or {})
                      .get("domain") or {})
            if (getattr(oam, "clear_keeps_follower", False)
                    and caps.get("link_status")
                    and domain.get("motion_state") == 2):
                keep.add(fps)
        return frozenset(keep)

    def _latched_faults(self, name):
        """The codes of the faults latched on one unit that a fault clear can
        clear: its firmware faults that offer an action (C2 §5.7)."""
        oam = self.oams[name]
        fps = self.topo.lane_of_oams(name)
        state = self.runtime.get_state()
        return [fault["code"] for fault in self._unit_faults(oam, state, fps)
                if fault.get("source") == "firmware" and fault.get("actions")]

    def _clear_stuck(self):
        """Per unit, the fault codes the last Reset could not clear; their
        text says so until they go."""
        return self.__dict__.setdefault("_clear_stuck_faults", {})

    def _clear_unit_faults(self, gcmd, names):
        """Send each unit with a latched fault its own OAMS_CLEAR_FAULT, then
        wait for the latches to go. Returns the units still latched.

        A connected unit behind a Cortex Bridge that is neither drying nor
        moving gets a clear too, latched fault or not: a past fault can leave
        a stock AMS's slot lights in their error pattern with its error back
        at 0, and from bridge firmware 31 the clear resets them. Those clears
        are not waited for (one takes about 2.5 s on an idle unit; a load
        meanwhile waits for it, see _wait_for_fault_clears)."""
        pending = []
        lights = []
        for name in names:
            codes = self._latched_faults(name)
            if not codes:
                oam = self.oams[name]
                skip = getattr(oam, "reset_clear_skip_reason", None)
                if callable(skip) and skip() is None:
                    try:
                        answer = oam.send_fault_clear()
                    except Exception:
                        logging.exception("OpenAMS: the fault clear to %s"
                                          " failed", name)
                        continue
                    logging.info("OpenAMS: Reset sent %s a fault clear (no"
                                 " fault latched): %s", name, answer)
                    if answer == "accepted":
                        lights.append(name)
                continue
            gcode = self.printer.lookup_object("gcode")
            idx = self.topo.idx_of(name)
            gcmd.respond_info("OAMSM_CLEAR_ERRORS: clearing %s on %s"
                              % (", ".join(codes), name))
            try:
                gcode.run_script_from_command("OAMS_CLEAR_FAULT OAMS=%s" % idx)
            except self.printer.command_error as exc:
                gcmd.respond_info("OAMSM_CLEAR_ERRORS: %s refused the clear: %s"
                                  % (name, self._error_reason(exc)))
            pending.append(name)
        if lights:
            gcmd.respond_info("OAMSM_CLEAR_ERRORS: reset %s (no fault latched;"
                              " clears the slot lights)" % ", ".join(lights))
        if not pending:
            return []
        start = self.reactor.monotonic()
        quiet_since = None
        while True:
            now = self.reactor.monotonic()
            latched = [name for name in pending if self._latched_faults(name)]
            if latched:
                quiet_since = None
            elif quiet_since is None:
                quiet_since = now
            if (quiet_since is not None
                    and now - quiet_since >= self.FAULT_CLEAR_QUIET_S):
                return []
            if now - start >= self.FAULT_CLEAR_SETTLE_S:
                if not latched or now - start >= self.FAULT_CLEAR_WAIT_S:
                    return latched
            self.reactor.pause(now + 0.25)

    # ------------------------------------------------- toolchange recovery
    # docs/guide/macro-sequence.md; decided on
    # 2026-11-08: a failed toolchange in a print pauses the print instead of
    # ending it; RESUME resets, works out where the lane is and continues from
    # there, and pauses again if that fails; OpenAMS never retries on its own
    # (the AMS retries before it reports a failure); Reset clears latched unit
    # faults.
    #
    # Klipper macros cannot catch an error, and an error that reaches an SD
    # print makes Klipper run on_error_gcode and stop reading the file. So
    # every toolchange and unload runs its macro chain inside OAMSM_TOOLCHANGE,
    # which catches the error here. What failed is recorded on the lane, so
    # RESUME and the panel's Retry know what is left to do.

    TOOLCHANGE_GUARD_STATE = "oams_guard"

    def _tc_faults(self):
        return self.__dict__.setdefault("_toolchange_faults", {})

    def _tc_notes(self):
        """Per lane, what a retry needs beyond the published fault: whether
        the failed run had started its plan (`started`), and whether its
        reload was confirmed (`reloaded`)."""
        return self.__dict__.setdefault("_toolchange_notes", {})

    def _print_groups(self):
        """Per lane, the group the running print's last finished toolchange
        loaded: what must be loaded before the print may resume."""
        return self.__dict__.setdefault("_print_group", {})

    def _print_state(self):
        stats = self.printer.lookup_object("print_stats", None)
        try:
            return (stats.get_status(self.reactor.monotonic()).get("state")
                    if stats is not None else None)
        except Exception:
            return None

    def _print_is_paused(self):
        pause_resume = self.printer.lookup_object("pause_resume", None)
        return bool(getattr(pause_resume, "is_paused", False))

    def _print_fault_lanes(self):
        return sorted(fps for fps, fault in self._tc_faults().items()
                      if not fault["panel"])

    def _from_print_file(self):
        """Whether the command now running came from the print file, directly
        or through a macro the file ran."""
        vsd = self.printer.lookup_object("virtual_sdcard", None)
        try:
            return bool(vsd.is_cmd_from_sd())
        except Exception:
            return False

    cmd_TOOLCHANGE_help = ("Run a toolchange (GROUP=, optional SLOT= and"
                           " TEMP=) or an unload (UNLOAD=1). A failure in a"
                           " print pauses it, and RESUME retries")

    def cmd_TOOLCHANGE(self, gcmd):
        temp = gcmd.get("TEMP", None)
        temp_arg = "" if temp is None else " TEMP=%s" % temp
        printing = self._print_job_active(self.reactor.monotonic())
        if gcmd.get_int("UNLOAD", 0, minval=0, maxval=1):
            fps = self._resolve_fps(gcmd, prefer_op=S.OP_LOADED, required=True)
            intent = {"kind": "unload", "group": None, "slot": None,
                      "temp": temp}
            if self._short_bay(fps) is not None:
                # Nothing at the toolhead to cut, so no toolhead motion.
                script = "OAMSM_UNLOAD_FILAMENT FPS=%s" % fps
            else:
                self._require_position(gcmd, intent)
                script = ("SAFE_UNLOAD_FILAMENT STRICT=1 FPS=%s%s"
                          % (fps, temp_arg))
            # An unload is never the print's own toolchange.
            self._run_toolchange(gcmd, fps, script, intent, owned=False,
                                 pause=False, resuming=False)
            return
        group = gcmd.get("GROUP")
        slot = gcmd.get("SLOT", None)
        fps = self.__dict__.get("group_lane", {}).get(group)
        script = "_TX GROUP=%s%s%s" % (
            group, "" if slot is None else " SLOT=%s" % slot, temp_arg)
        if fps is None:
            # An unknown group is a configuration error, not a failure to
            # recover from: _TX names it, and nothing is recorded.
            self.printer.lookup_object("gcode").run_script_from_command(
                script)
            return
        intent = {"kind": "load", "group": group, "slot": slot, "temp": temp}
        # The print's own toolchange: a T<n> (no SLOT=) while a print prints.
        # Only that one pauses the print when it fails. A targeted load
        # (SLOT=) comes from the panel, and anything run while the print is
        # paused or with no print is a manual action.
        own = printing and slot is None
        # Before the position check: a toolchange left for RESUME moves
        # nothing, and an error here would reach the print.
        if slot is None and self._defer_toolchange(gcmd, fps, intent):
            return
        self._require_position(gcmd, intent)
        fault = self._tc_faults().get(fps)
        if (fault is not None and fault["kind"] == "load"
                and fault["group"] == group
                and (slot is None or slot == fault["slot"])):
            # The lane has an unfinished toolchange to this very group: this
            # is a retry of it, with the same diagnosis as OAMSM_RETRY. A
            # plain _TX would find the group "loaded" after a feed that never
            # reached the nozzle and do nothing.
            if own and fault["panel"]:
                # The print's own T<n> takes a panel load of its group over
                # as its toolchange: any bay of the group, not the bay the
                # panel asked for (which may be empty by now). The diagnosis
                # still runs, since a fresh _TX would take a fed but not
                # reloaded bay for loaded.
                fault["slot"] = None
            owned = own or not fault["panel"]
            self._retry_toolchange(gcmd, fps, resuming=False, owned=owned,
                                   pause=own)
            return
        if self._short_bay(fps) is not None:
            # A load refuses to start while a hub is occupied.
            script = "OAMSM_UNLOAD_FILAMENT FPS=%s\n%s" % (fps, script)
        self._run_toolchange(gcmd, fps, script, intent, owned=own, pause=own,
                             resuming=False)

    def _defer_toolchange(self, gcmd, fps, intent):
        """A further toolchange of the print file while OpenAMS has the print
        paused for a failed one (the rest of a macro runs after PAUSE): move
        nothing and raise nothing; its group becomes what the print wants, so
        RESUME runs the toolchange to it. True when it was left for RESUME."""
        if not (self._print_is_paused() and self._print_fault_lanes()
                and self._from_print_file()):
            return False
        faults = self._tc_faults()
        old = faults.get(fps)
        if not (old is not None and not old["panel"] and old["kind"] == "load"
                and old["group"] == intent["group"]):
            # Nothing of this toolchange ran, but the lane is where the
            # failed one left it: the step it stopped in and whether its plan
            # had started stay, so RESUME's diagnosis sees, say, a filament
            # cut and still loaded rather than a lane nobody touched. What
            # was fed counts only for the same group.
            note = self._tc_notes().get(fps) or {}
            same = (old is not None and old["kind"] == "load"
                    and old["group"] == intent["group"])
            faults[fps] = dict(
                intent, step=old["step"] if old is not None else None,
                panel=False, fed=bool(same and old["fed"]),
                reason=("not run: the print was paused for a failed toolchange"
                        if old is None or old["panel"] else old["reason"]),
                since=round(self.reactor.monotonic(), 3))
            self._tc_notes()[fps] = {
                "started": bool(old is not None and note.get("started", True)),
                "reloaded": bool(same and old["fed"] and note.get("reloaded"))}
        gcmd.respond_info(
            "OpenAMS: the print is paused for a failed toolchange; the"
            " toolchange to %s on lane %s is left for RESUME"
            % (intent["group"], fps))
        return True

    def _run_toolchange(self, gcmd, fps, script, intent, owned, pause,
                        resuming, retry=False):
        """Run one toolchange or unload script and turn any error into a fault
        on the lane. `owned`: the run is the print's own toolchange or a retry
        of one, so its fault is the print's. `pause`: the print itself called
        it, so on a failure the print pauses and nothing is raised (the file
        stays open after the T<n> line); otherwise the error stands, and it
        stands too when the print could not be paused. `retry`: a load counts
        as finished only with the lane holding its target.
        A manual action (not `owned`) on a lane that holds the print's fault
        raises its own error and keeps that fault, updated with where the
        manual run left the lane (_note_manual_run)."""
        gcode = self.printer.lookup_object("gcode")
        guard = self.TOOLCHANGE_GUARD_STATE
        # A toolchange that homes first saves the guard before homing: that
        # position (0, 0, 0 after a restart) is no place to move back to.
        homed = self._axes_homed()
        serials = self.__dict__.setdefault("_plan_serial", {})
        before = serials.get(fps, 0)
        gcode.run_script_from_command("SAVE_GCODE_STATE NAME=%s" % guard)
        try:
            # Under gco-routines the chain runs in a handled region, so the
            # error reaches us instead of faulting the print's run; leaving
            # the region with it cancels the region's unfinished routines (the
            # background load).
            # Retried from RESUME, _TX runs inside a recovery handler, which
            # refuses ordered macros: there it renders as a legacy macro and
            # takes its serial path (the printer is paused).
            with self._gco_handled_region(), self._gco_legacy_in_recovery():
                gcode.run_script_from_command(script)
            if retry:
                self._require_target_loaded(gcmd, fps, intent)
        except self.printer.command_error as exc:
            reason = self._error_reason(exc)
            paused = False
            # The recovery's own commands get a region too: a restore that
            # cannot move (axes not homed) raises, and is caught below.
            with self._gco_handled_region():
                # Did this run start its plan? A refusal before it (an
                # invalid slot, a unit not ready) moved nothing and keeps the
                # follower.
                started = serials.get(fps, 0) != before
                step = self._failed_step(fps, started)
                kept = self._tc_faults().get(fps)
                if owned or kept is None or kept["panel"]:
                    self._record_toolchange_fault(fps, intent, reason, owned,
                                                  started, step)
                elif started:
                    self._note_manual_run(fps, intent, started, step=step,
                                          reason=reason)
                if started:
                    # Stops the follower the run armed, once that is safe:
                    # never under a print still printing, so after PAUSE.
                    self._note_flow_failure(fps)
                # Back where the toolchange started: in a print that is the
                # print position, so PAUSE parks from there and RESUME
                # returns there. Not when a PAUSE inside the chain already
                # parked the toolhead.
                self._restore_guard(
                    gcode, guard,
                    move=pause and homed and not self._print_is_paused())
                if pause:
                    paused = self._pause_print(gcode, fps)
            if resuming:
                raise gcmd.error(self._fault_message(fps, resuming=True))
            if not paused:
                # From the panel the error stands; and a print that could not
                # be paused is better ended by it than printing on without
                # the filament it asked for.
                raise
            return
        self._toolchange_done(fps, intent, owned,
                              started=serials.get(fps, 0) != before)

    def _lane_holds(self, fps, group, slot):
        """Whether the lane is loaded with `group`, and for a targeted load
        (`slot`) with that very bay."""
        lane = self.runtime.get_state().lanes.get(fps)
        return (lane is not None and lane.op == S.OP_LOADED
                and lane.group == group and self._on_target_bay(lane, slot))

    def _require_target_loaded(self, gcmd, fps, intent):
        """A retry finished only when the lane holds what the failed load
        was for: a _TX that moved nothing (a printer's own _TX, say) leaves
        the fault in place, and the print paused."""
        if intent["kind"] != "load" or self._lane_holds(
                fps, intent["group"], intent["slot"]):
            return
        lane = self.runtime.get_state().lanes.get(fps)
        holds = (lane.group if lane is not None and lane.op == S.OP_LOADED
                 else None)
        raise gcmd.error(
            "the retry ended with %s on lane %s, not %s"
            % ("%s loaded" % holds if holds else "nothing is loaded", fps,
               intent["group"]))

    def _note_manual_run(self, fps, intent, started, step=None, reason=None,
                         finished=False):
        """A manual action (an Unload, a Load, a T<n> run while the print is
        paused) that started its plan on a lane holding the print's fault:
        the lane is no longer where that fault says it stopped, so RESUME's
        diagnosis must not act on the old picture (a bare rewind of a group
        now loaded to the nozzle, a reload of a filament since cut).
        - It finished, and the lane holds the print's group: the print's
          toolchange is done; its group is what the print now holds.
        - Otherwise the fault takes this run's progress: the step it stopped
          in (none when it finished), and what was fed only when this run
          was a load of the print's group and fed it. The fault stays the
          print's, with its own group and slot."""
        faults = self._tc_faults()
        fault = faults.get(fps)
        if fault is None or fault["panel"] or not started:
            return
        same = (intent["kind"] == "load" and fault["kind"] == "load"
                and intent["group"] == fault["group"])
        if finished and same and self._lane_holds(fps, fault["group"],
                                                  fault["slot"]):
            del faults[fps]
            self._tc_notes().pop(fps, None)
            if self._print_state() in ("printing", "paused"):
                self._print_groups()[fps] = fault["group"]
            return
        # Against this run's own target: a swap that stopped at the cut
        # left the old bay loaded, which is not fed.
        fed = bool(same and not finished
                   and self._lane_holds(fps, intent["group"], intent["slot"])
                   and self._lane_holds(fps, fault["group"], fault["slot"]))
        fault.update(step=None if finished else step, fed=fed)
        if reason is not None:
            fault["reason"] = reason
        self._tc_notes()[fps] = {"started": True,
                                 "reloaded": fed and self._reload_confirmed()}

    def _toolchange_done(self, fps, intent, owned, started=True):
        """A toolchange or unload finished. It clears the lane's fault, unless
        that is the print's and this was a manual action: the print's fault
        goes only when its own toolchange (or a retry of it) finishes, or a
        manual load of its group does (_note_manual_run)."""
        faults = self._tc_faults()
        old = faults.get(fps)
        if old is None or old["panel"] or owned:
            faults.pop(fps, None)
            self._tc_notes().pop(fps, None)
        else:
            self._note_manual_run(fps, intent, started, finished=True)
        if not owned or intent["kind"] != "load":
            return
        # What the print now holds, and must still hold when it resumes. A
        # toolchange that moved nothing for an excluded object loads nothing.
        lane = self.runtime.get_state().lanes.get(fps)
        if (lane is not None and lane.op == S.OP_LOADED
                and lane.group == intent["group"]
                and self._print_state() in ("printing", "paused")):
            self._print_groups()[fps] = intent["group"]

    def _pause_print(self, gcode, fps):
        """Pause the print for the fault just recorded on `fps`; True when
        the print is paused. An error of PAUSE itself (a PAUSE macro's park
        move, say) never reaches the print: Klipper's own pause is then taken
        directly. When nothing could pause it (no [pause_resume]), the caller
        raises the toolchange's error, which ends the print."""
        try:
            gcode.run_script_from_command("PAUSE")
        except self.printer.command_error:
            logging.exception("OpenAMS: PAUSE failed after a failed"
                              " toolchange; pausing the print directly")
            self._pause_directly(gcode)
        if not self._print_is_paused():
            message = ("OpenAMS could not pause the print for %s, so its error"
                       " ends the print: printing on without the filament it"
                       " asked for would ruin it. Check that [pause_resume]"
                       " and PAUSE are configured."
                       % self._fault_subject(self._tc_faults()[fps]))
            logging.warning(message)
            gcode.respond_info(message)
            return False
        self._raise_idle_timeout(gcode)
        gcode.respond_raw("!! " + self._fault_message(fps, resuming=False))
        self._show_fault_on_display(gcode, fps)
        return True

    def _show_fault_on_display(self, gcode, fps):
        """The printer's display never shows the console, so a print paused
        for a failed toolchange also gets a short status-line notice
        ("T4 failed: feed"). The RESUME that finishes it clears it."""
        if self.printer.lookup_object("display_status", None) is None:
            return
        fault = self._tc_faults().get(fps)
        if fault is None:
            return
        name = ("Unload" if fault["kind"] == "unload"
                else str(fault["group"]))
        text = "%s failed" % name
        if fault["step"]:
            text += ": %s" % fault["step"]
        text = text.replace('"', "")
        try:
            gcode.run_script_from_command('SET_DISPLAY_TEXT MSG="%s"' % text)
        except self.printer.command_error:
            logging.exception("OpenAMS: could not show the failed toolchange"
                              " on the display")
            return
        self._display_notice = text

    def _clear_display_notice(self, run_script):
        """Clear the status-line notice of a failed toolchange, unless
        something else has put its own message there since."""
        notice = self.__dict__.get("_display_notice")
        if notice is None:
            return
        self._display_notice = None
        status = self.printer.lookup_object("display_status", None)
        if status is None:
            return
        try:
            shown = status.get_status(self.reactor.monotonic()).get("message")
            if shown == notice:
                run_script("SET_DISPLAY_TEXT")
        except Exception:
            logging.exception("OpenAMS: could not clear the display notice")

    def _pause_directly(self, gcode):
        pause_resume = self.printer.lookup_object("pause_resume", None)
        if pause_resume is None or getattr(pause_resume, "is_paused", False):
            return
        try:
            # What Klipper's PAUSE does: stop the file, save the state RESUME
            # restores, and mark the print paused so RESUME accepts it.
            pause_resume.send_pause_command()
            gcode.run_script_from_command("SAVE_GCODE_STATE NAME=PAUSE_STATE")
            pause_resume.is_paused = True
        except Exception:
            logging.exception("OpenAMS: pausing the print directly")

    @staticmethod
    def _seconds(value):
        return "%d" % value if float(value).is_integer() else repr(float(value))

    def _raise_idle_timeout(self, gcode):
        """After PAUSE (so it overrides a PAUSE macro's own value): keep the
        heaters and motors on for pause_idle_timeout, so the printer still
        knows its position when someone comes to press RESUME."""
        wanted = float(self.__dict__.get("pause_idle_timeout",
                                         PAUSE_IDLE_TIMEOUT_DEFAULT) or 0.)
        idle = self.printer.lookup_object("idle_timeout", None)
        current = getattr(idle, "idle_timeout", None)
        if (wanted <= 0. or isinstance(current, bool)
                or not isinstance(current, (int, float)) or current >= wanted):
            return
        try:
            gcode.run_script_from_command(
                "SET_IDLE_TIMEOUT TIMEOUT=%s" % self._seconds(wanted))
        except self.printer.command_error:
            logging.exception("OpenAMS: raising the idle timeout for the pause")
            return
        if self.__dict__.get("_idle_timeout_saved") is None:
            self._idle_timeout_saved = (current, wanted)

    def _restore_idle_timeout(self, run_script):
        """Put the idle timeout back as it was before the pause, unless
        something else has set its own value since (a RESUME macro that
        restores it itself)."""
        saved = self.__dict__.get("_idle_timeout_saved")
        if saved is None:
            return
        self._idle_timeout_saved = None
        old, ours = saved
        idle = self.printer.lookup_object("idle_timeout", None)
        current = getattr(idle, "idle_timeout", None)
        if current is not None and current not in (old, ours):
            return
        try:
            run_script("SET_IDLE_TIMEOUT TIMEOUT=%s" % self._seconds(old))
        except self.printer.command_error:
            logging.exception("OpenAMS: restoring the idle timeout")

    def _print_tick(self, now):
        """Once per monitor tick: forget the print's group when no print is
        printing or paused, and put the idle timeout back when the print left
        its pause without a RESUME of ours (a cancel, the end)."""
        groups = self.__dict__.get("_print_group")
        saved = self.__dict__.get("_idle_timeout_saved")
        if not groups and saved is None:
            return
        state = self._print_state()
        if groups and state not in ("printing", "paused"):
            groups.clear()
        # Still paused: the state says so, or PAUSE has run and the file's
        # command has not returned yet (the state is still "printing").
        if saved is None or state == "paused" or (
                state == "printing" and self._print_is_paused()):
            return
        gcode = self.printer.lookup_object("gcode")
        mutex = getattr(gcode, "get_mutex", lambda: None)()
        locked = getattr(mutex, "test", None)
        # Never wait for a running command here; the next tick tries again.
        if callable(locked) and locked():
            return
        self._restore_idle_timeout(gcode.run_script)

    def _warn_resume_not_wrapped(self):
        self._runtime_warning(
            "OpenAMS could not find Klipper's resume command, so RESUME"
            " will not retry a failed toolchange on this Klipper: after"
            " a failed toolchange pauses a print, run OAMSM_RETRY, then"
            " RESUME")

    def _warn_no_pause_resume(self):
        """Klipper starts without [pause_resume], and so does OpenAMS; but a
        failed toolchange then cannot pause the print, and its error ends
        the print (the shipped macros also read printer.pause_resume)."""
        self._runtime_warning(
            "OpenAMS: this printer has no [pause_resume] section, so a failed"
            " toolchange cannot pause a print and its error ends the print"
            " instead. Add [pause_resume] (Mainsail's mainsail.cfg and"
            " Fluidd's client macros include it)")

    def _runtime_warning(self, message):
        """Klipper's log, and a configfile runtime warning where Klipper has
        them (shown by Mainsail and Fluidd)."""
        logging.warning(message)
        warn = getattr(self.printer.lookup_object("configfile", None),
                       "runtime_warning", None)
        if callable(warn):
            try:
                warn(message)
            except Exception:
                logging.exception("OpenAMS: runtime warning")

    def _print_paused(self):
        return self._print_is_paused() or self._print_state() == "paused"

    def _require_position(self, gcmd, intent=None):
        """Nothing OpenAMS runs homes a paused print: with the motors off the
        printer has lost its position, and homing with a part on the bed, or
        resuming without it, is not safe. `intent`: a toolchange or unload
        about to run, refused only while a print is paused; None for the
        retry of a failed toolchange, which RESUME checks itself."""
        if self._axes_homed():
            return
        if intent is None:
            raise gcmd.error(
                "OpenAMS cannot retry the failed toolchange: the printer lost"
                " its position (the motors were turned off, for example by the"
                " idle timeout), so the print cannot resume safely. Nothing"
                " was moved and the print stays paused; cancel the print.")
        if not self._print_paused():
            return
        what = ("the unload" if intent["kind"] == "unload"
                else "the toolchange to %s" % intent["group"])
        raise gcmd.error(
            "OpenAMS will not run %s while the print is paused: the printer"
            " lost its position (the motors were turned off, for example by"
            " the idle timeout), and it would home with the print on the bed."
            " Nothing was moved; cancel the print first." % what)

    def _require_print_group(self, gcmd):
        """Before Klipper's resume: every lane the print loaded must still
        hold the group of the print's last finished toolchange."""
        lanes = self.runtime.get_state().lanes
        for fps, group in sorted(self._print_groups().items()):
            lane = lanes.get(fps)
            if lane is not None and lane.op == S.OP_LOADED \
                    and lane.group == group:
                continue
            holds = (lane.group if lane is not None
                     and lane.op == S.OP_LOADED else None)
            raise gcmd.error(
                "OpenAMS: the print needs %s loaded on lane %s, and %s. The"
                " print stays paused: load %s, then press RESUME."
                % (group, fps, "%s is loaded" % holds if holds
                   else "nothing is loaded", group))

    def _gco_handled_region(self):
        """gco-routines' handled region (its docs/guide/openams.md):
        an error of the commands run inside it reaches the caller instead of
        faulting the current gco-routines run, which in a print would end the
        print. Nothing without gco-routines. An older gco-routines has no
        region; a failed toolchange then ends the print as it always did, and
        Klipper's log says so once."""
        gco = self.printer.lookup_object("gco_routines", None)
        region = getattr(gco, "handled_errors", None)
        if callable(region):
            return region()
        if gco is not None and not self.__dict__.get("_gco_region_warned"):
            self._gco_region_warned = True
            logging.warning("OpenAMS: this gco-routines has no handled_errors();"
                            " update it, or a failed toolchange in a print"
                            " ends the print instead of pausing it")
        return contextlib.nullcontext()

    def _gco_legacy_in_recovery(self):
        """gco-routines' legacy rendering inside a recovery handler: RESUME
        retries a failed toolchange by running _TX, an ordered macro, which a
        recovery handler otherwise refuses. Nothing without gco-routines; an
        older gco-routines refuses it, the retry fails with that message and
        the print stays paused, and Klipper's log says so once."""
        gco = self.printer.lookup_object("gco_routines", None)
        region = getattr(gco, "legacy_in_recovery", None)
        if callable(region):
            return region()
        if gco is not None and not self.__dict__.get("_gco_legacy_warned"):
            self._gco_legacy_warned = True
            logging.warning("OpenAMS: this gco-routines has no"
                            " legacy_in_recovery(); update it, or RESUME"
                            " cannot retry a whole failed toolchange")
        return contextlib.nullcontext()

    def _axes_homed(self):
        toolhead = self.printer.lookup_object("toolhead", None)
        try:
            axes = toolhead.get_status(self.reactor.monotonic())["homed_axes"]
        except Exception:
            return False
        return all(axis in axes for axis in "xyz")

    def _restore_guard(self, gcode, guard, move):
        """Put the G-code state back as it was before the toolchange, moving
        back too when asked; without homed axes it restores without moving."""
        tries = (" MOVE=1 MOVE_SPEED=100", "") if move else ("",)
        for extra in tries:
            try:
                gcode.run_script_from_command(
                    "RESTORE_GCODE_STATE NAME=%s%s" % (guard, extra))
                return
            except self.printer.command_error:
                logging.exception("OpenAMS: restoring the G-code state after"
                                  " a failed toolchange")

    @staticmethod
    def _error_reason(exc):
        """The message of a G-code error, without the macro wrappers Klipper
        puts around an error raised inside a macro."""
        text = str(exc)
        marker = "CommandError: "
        if marker in text:
            text = text.rsplit(marker, 1)[1]
        return text.strip() or "unknown error"

    def _failed_step(self, fps, started):
        """The plan step a failed run stopped in, marked failed; None when
        the run never started its plan."""
        if not started:
            return None
        lane = self.runtime.get_state().lanes.get(fps)
        step = lane.stage_failed
        if step is None and lane.stage_index is not None and \
                lane.stage_index < len(lane.stage_plan):
            step = lane.stage_plan[lane.stage_index]
            # A failed OpenAMS command raises without _OAMS_ABORT, so mark
            # the running step failed here (OAMSM_STAGE never raises).
            self.printer.lookup_object("gcode").run_script_from_command(
                "OAMSM_STAGE FAILED=1 FPS=%s" % fps)
        return step

    def _on_target_bay(self, lane, slot):
        """Whether the lane's loaded bay is the one a targeted load (SLOT=)
        asked for; any bay of the group for a load without SLOT=."""
        if slot is None:
            return True
        try:
            selected = self._slot_lookup(int(slot))
        except (TypeError, ValueError):
            return False
        if selected is None or selected[0] not in self.oams:
            return False
        return lane.unit == (self.oams[selected[0]].oams_idx, selected[1])

    def _reload_confirmed(self):
        """Whether the running flow's toolhead reload finished and passed the
        outlet check (_OAMS_FINISH_TOOLCHANGE sets it; _OAMS_PLAN clears it)."""
        plan = self.printer.lookup_object("gcode_macro _OAMS_PLAN", None)
        variables = getattr(plan, "variables", None) or {}
        try:
            return int(variables.get("reloaded", 0) or 0) == 1
        except (TypeError, ValueError):
            return False

    def _record_toolchange_fault(self, fps, intent, reason, owned, started,
                                 step):
        lane = self.runtime.get_state().lanes.get(fps)
        old = self._tc_faults().get(fps)
        note = self._tc_notes().get(fps)
        if (not started and old is not None and note is not None
                and all(old[key] == intent[key]
                        for key in ("kind", "group", "slot"))):
            # A retry that failed before its plan moved nothing: where the
            # lane stopped is still what the first failure recorded.
            fed, step = old["fed"], old["step"]
        else:
            # Whether the AMS had finished feeding the target group when it
            # failed: then a retry only finishes the toolhead part. Never
            # for a run that did not start its plan (a same-group toolchange
            # that failed while homing fed nothing), and for a targeted load
            # only when the target bay itself is the one loaded.
            fed = bool(started and lane is not None
                       and intent["kind"] == "load"
                       and lane.op == S.OP_LOADED
                       and lane.group == intent["group"]
                       and self._on_target_bay(lane, intent["slot"]))
            note = {"started": bool(started),
                    "reloaded": fed and self._reload_confirmed()}
        # The print's fault: recorded by the print's own toolchange or by a
        # retry of one. RESUME retries it and the end of the print drops it.
        self._tc_faults()[fps] = dict(
            intent, step=step, reason=reason, panel=not owned, fed=fed,
            since=round(self.reactor.monotonic(), 3))
        self._tc_notes()[fps] = note

    @staticmethod
    def _fault_subject(fault):
        if fault["kind"] == "unload":
            return "the unload"
        return "the toolchange to %s" % fault["group"]

    def _fault_message(self, fps, resuming):
        fault = self._tc_faults()[fps]
        where = " at the %s step" % fault["step"] if fault["step"] else ""
        if resuming:
            return ("OpenAMS could not finish %s%s: %s. The print stays"
                    " paused: fix it and press RESUME again."
                    % (self._fault_subject(fault), where, fault["reason"]))
        if not self.__dict__.get("_resume_wrapped"):
            return ("OpenAMS: %s failed%s: %s. The print is paused. RESUME"
                    " cannot retry it on this Klipper: fix it, run"
                    " OAMSM_RETRY, then press RESUME."
                    % (self._fault_subject(fault), where, fault["reason"]))
        return ("OpenAMS: %s failed%s: %s. The print is paused: fix it and"
                " press RESUME, which retries it. If RESUME stops before it"
                " retries (a RESUME macro that waits for a filament sensor,"
                " say), run OAMSM_RETRY, then RESUME."
                % (self._fault_subject(fault), where, fault["reason"]))

    def _forget_faults_of_ended_print(self, now):
        """A print's fault belongs to that print: once no print is printing or
        paused, it is dropped. A fault from the panel stays for its Retry."""
        faults = self._tc_faults()
        if not any(not fault["panel"] for fault in faults.values()):
            # No print fault is left (OAMSM_RETRY finished it, whatever
            # came after): its notice goes too.
            self._schedule_notice_clear()
            return
        stats = self.printer.lookup_object("print_stats", None)
        try:
            state = stats.get_status(now).get("state") if stats else None
        except Exception:
            return
        if state in ("printing", "paused"):
            return
        for fps in [fps for fps, fault in faults.items()
                    if not fault["panel"]]:
            del faults[fps]
            self._tc_notes().pop(fps, None)
        self._schedule_notice_clear()

    def _schedule_notice_clear(self):
        """Clear the status-line notice of a failed toolchange once no print
        fault is left, still only when it is the message shown. From the
        monitor timer, so the G-code runs in a callback of its own, once."""
        if (self.__dict__.get("_display_notice") is None
                or self.__dict__.get("_notice_clear_pending")):
            return
        self._notice_clear_pending = True
        gcode = self.printer.lookup_object("gcode")

        def clear(eventtime):
            self._notice_clear_pending = False
            self._clear_display_notice(gcode.run_script)
        self.reactor.register_callback(clear)

    cmd_RETRY_help = ("Retry the failed toolchange or unload on a lane from"
                      " where it stopped (RESUME does this in a print)")

    def cmd_RETRY(self, gcmd):
        state = self._print_state()
        if state == "printing":
            raise gcmd.error("OAMSM_RETRY: a print is printing; a retry runs"
                             " only while the print is paused or with no"
                             " print")
        faults = self._tc_faults()
        fps = gcmd.get("FPS", None)
        if fps is None:
            if len(faults) > 1:
                raise gcmd.error("OAMSM_RETRY: several lanes have a failed"
                                 " toolchange; specify FPS=<name>")
            fps = next(iter(faults), None)
        elif fps not in self.fpss:
            raise gcmd.error("Unknown FPS '%s'" % fps)
        if fps is None or fps not in faults:
            gcmd.respond_info("OAMSM_RETRY: no failed toolchange to retry")
            return
        # A retry homes when it must, never in a paused print: the print's
        # fault or a panel one alike.
        if state == "paused" or self._print_is_paused():
            self._require_position(gcmd)
        self._retry_toolchange(gcmd, fps, resuming=False)

    def _retry_toolchange(self, gcmd, fps, resuming, owned=None, pause=False):
        """Diagnose and continue: Reset, then work out from the lane where the
        failed toolchange or unload stopped, and run only what is left. The
        retry keeps the fault's ownership unless the print itself calls it
        (`owned`, `pause`: a T<n> of the print file to the fault's group)."""
        fault = self._tc_faults()[fps]
        note = self._tc_notes().get(fps) or {"started": True,
                                             "reloaded": False}
        if owned is None:
            owned = not fault["panel"]
        intent = {key: fault[key] for key in ("kind", "group", "slot", "temp")}
        try:
            still_latched = self._reset_errors(gcmd)
        except self.printer.command_error as exc:
            if not pause:
                raise
            self._pause_before_retry(gcmd, fps, intent, owned, note, exc,
                                     self._error_reason(exc))
            return
        if still_latched:
            message = ("OpenAMS could not retry %s: a fault stayed latched on"
                       " %s" % (self._fault_subject(fault),
                                ", ".join(still_latched)))
            if pause:
                # The print's own T<n>: an error here would end the print.
                self._pause_before_retry(
                    gcmd, fps, intent, owned, note, gcmd.error(message),
                    "a fault stayed latched on %s" % ", ".join(still_latched))
                return
            raise gcmd.error(message + (". The print stays paused."
                                        if resuming else ""))
        lane = self.runtime.get_state().lanes[fps]
        temp_arg = ("" if fault["temp"] is None
                    else " TEMP=%s" % fault["temp"])
        short = self._short_bay(fps) is not None
        rewind = "OAMSM_UNLOAD_FILAMENT FPS=%s" % fps
        if fault["kind"] == "unload" and short:
            plan, script = "the rewind of the bay that stopped short", rewind
        elif fault["kind"] == "unload":
            if lane.op != S.OP_LOADED:
                del self._tc_faults()[fps]
                self._tc_notes().pop(fps, None)
                gcmd.respond_info("OAMSM_RETRY: lane %s is unloaded already"
                                  % fps)
                return
            plan, script = ("the unload again",
                            "SAFE_UNLOAD_FILAMENT STRICT=1 FPS=%s%s"
                            % (fps, temp_arg))
        else:
            group = fault["group"]
            args = "GROUP=%s%s%s" % (
                group, "" if fault["slot"] is None
                else " SLOT=%s" % fault["slot"], temp_arg)
            # RETRY=1: _TX finishes the toolchange even when the object the
            # print is in was excluded during the pause. It skips a T<n> of
            # an excluded object; the T<n> it retries was not one.
            tx = "_TX %s RETRY=1" % args
            # The target itself is what the lane holds: the group, and for a
            # targeted load the very bay. Another bay of the group is another
            # filament in the toolhead, which only the whole swap removes.
            on_target = (lane.op == S.OP_LOADED and lane.group == group
                         and self._on_target_bay(lane, fault["slot"]))
            if short:
                # A load stopped short: out past its hub, but never at the
                # gears. Only then is a bare rewind safe.
                plan, script = ("a rewind of that bay, then the toolchange",
                                "%s\n%s" % (rewind, tx))
            elif not note["started"]:
                # It failed before its plan: nothing moved, so the whole
                # toolchange is still to run, and _TX decides from the lane.
                plan, script = ("the toolchange, which had not started", tx)
            elif on_target and fault["fed"] and note["reloaded"]:
                # The reload finished and was confirmed: never push it again.
                plan, script = ("what follows the reload",
                                "_OAMS_RESUME_TOOLHEAD %s FPS=%s RELOADED=1"
                                % (args, fps))
            elif on_target and fault["fed"]:
                plan, script = ("the toolhead part only",
                                "_OAMS_RESUME_TOOLHEAD %s FPS=%s"
                                % (args, fps))
            elif on_target and fault["step"] == "feed":
                # The feed started and stopped short: out past its hub, but
                # never at the gears. Only then is a bare rewind safe.
                plan, script = ("a rewind of that bay, then the toolchange",
                                "OAMSM_UNLOAD_FILAMENT FPS=%s\n%s" % (fps, tx))
            elif on_target:
                # The target is loaded but this toolchange never fed it: it
                # stopped before its feed (it was cut there, say), or the lane
                # changed during the pause. _TX would take it for loaded and
                # do nothing, and where its filament ends is not known: take
                # it out through the cutter, then load it again.
                plan, script = ("an unload, then the toolchange",
                                "SAFE_UNLOAD_FILAMENT STRICT=1 FPS=%s%s\n%s"
                                % (fps, temp_arg, tx))
            elif lane.op == S.OP_LOADED:
                plan, script = ("the whole swap, from the cut", tx)
            else:
                plan, script = ("the feed, then the toolhead part", tx)
        gcmd.respond_info("OpenAMS: retrying %s on lane %s: %s"
                          % (self._fault_subject(fault), fps, plan))
        self._run_toolchange(gcmd, fps, script, intent, owned=owned,
                             pause=pause, resuming=resuming, retry=True)

    def _pause_before_retry(self, gcmd, fps, intent, owned, note, exc, reason):
        """The print's own T<n>, run as a retry, could not get as far as its
        script (the reset refused): record that and pause, as a failure of
        the toolchange itself would, so the error never reaches the print.
        Nothing moved, so where the lane stopped stays as it was recorded."""
        self._tc_notes().setdefault(fps, dict(note))
        self._record_toolchange_fault(fps, intent, reason, owned,
                                      started=False, step=None)
        if not self._pause_print(self.printer.lookup_object("gcode"), fps):
            raise exc

    def _wrap_resume(self):
        """Put the retry in front of Klipper's own resume: the command that
        Mainsail's and Fluidd's RESUME macros call as RESUME_BASE, or RESUME
        itself when no client macro renamed it. Klipper keeps each command as
        a lambda around the real method (and a rename wraps it once more), so
        the command is found by unwrapping those closures until one is
        pause_resume's cmd_RESUME."""
        if self.__dict__.get("_resume_wrapped"):
            return
        pause_resume = self.printer.lookup_object("pause_resume", None)
        target = getattr(pause_resume, "cmd_RESUME", None)
        gcode = self.printer.lookup_object("gcode")
        handlers = getattr(gcode, "ready_gcode_handlers", None)
        if target is None or not isinstance(handlers, dict):
            return
        for name, handler in list(handlers.items()):
            if self._handler_wraps(handler, target):
                break
        else:
            logging.warning("OpenAMS: Klipper's resume command was not found;"
                            " RESUME will not retry a failed toolchange")
            return
        desc = getattr(gcode, "gcode_help", {}).get(name)
        gcode.register_command(name, None)
        gcode.register_command(
            name, lambda gcmd: self._guarded_resume(gcmd, handler), desc=desc)
        self._resume_wrapped = name

    @staticmethod
    def _handler_wraps(handler, target, depth=6):
        for _ in range(depth):
            if handler == target:
                return True
            inner = None
            for cell in getattr(handler, "__closure__", None) or ():
                try:
                    value = cell.cell_contents
                except ValueError:
                    continue
                if inspect.isfunction(value) or inspect.ismethod(value):
                    inner = value
                    break
            if inner is None:
                return False
            handler = inner
        return False

    def _guarded_resume(self, gcmd, original):
        """RESUME: finish each failed toolchange of the paused print first; a
        retry that fails raises, so the print stays paused. Klipper's resume
        runs only with the print's group loaded."""
        if self._print_is_paused():
            lanes = self._print_fault_lanes()
            if lanes:
                self._require_position(gcmd)
            try:
                for fps in lanes:
                    fault = self._tc_faults().get(fps)
                    if fault is not None and not fault["panel"]:
                        self._retry_toolchange(gcmd, fps, resuming=True)
                self._require_print_group(gcmd)
            except self.printer.command_error:
                # The print stays paused for someone to fix it and press
                # RESUME again. A RESUME macro that put its own idle timeout
                # back before Klipper's resume (Mainsail's does) must not
                # turn the motors off under it meanwhile. A printer that lost
                # its position cannot resume, so it gets nothing longer.
                self._keep_pause_timeout()
                raise
        try:
            original(gcmd)
        except self.printer.command_error:
            # Klipper's own resume refused (a move back out of range, say):
            # the print stays paused just the same. Only for a pause OpenAMS
            # raised the idle timeout for; any other pause is left as it is.
            if self.__dict__.get("_idle_timeout_saved") is not None:
                self._keep_pause_timeout()
            raise
        if not self._print_is_paused():
            run_script = self.printer.lookup_object(
                "gcode").run_script_from_command
            self._restore_idle_timeout(run_script)
            self._clear_display_notice(run_script)

    def _keep_pause_timeout(self):
        """A RESUME that leaves the print paused: the idle timeout back at
        pause_idle_timeout, unless the printer lost its position already."""
        if self._print_is_paused() and self._axes_homed():
            self._raise_idle_timeout(self.printer.lookup_object("gcode"))

    cmd_STAGE_help = "Report a toolchange/unload plan and its progress (never fails)"

    def cmd_STAGE(self, gcmd):
        """C3 §4: a macro publishes its plan (PLAN=), the step it entered
        (NAME=, with an optional DETAIL=), a failed step (FAILED=1) or the end
        of the plan (DONE=1). A PLAN= also carries LABEL_<STEP>="text" display
        labels. Never raises: every mistake is a warning and a no-op, so a
        stage report can never abort a toolchange."""
        fps, problem = self._stage_lane(gcmd)
        lane = self.runtime.get_state().lanes[fps] if fps is not None else None
        plan = gcmd.get("PLAN", None)
        name = gcmd.get("NAME", None)
        failed = gcmd.get("FAILED", None)
        done = gcmd.get("DONE", None)
        labels = self._stage_labels(gcmd)
        detail = gcmd.get("DETAIL", None)
        given = [v for v in (plan, name, failed, done) if v is not None]
        if problem is None and len(given) != 1:
            problem = ("specify exactly one of PLAN=, NAME=, FAILED=1 or"
                       " DONE=1")
        # C3 §4: the flags are FAILED=1 and DONE=1; any other value is a
        # mistake to report, not a request.
        for key, value in (("FAILED", failed), ("DONE", done)):
            if problem is None and value is not None and value.strip() != "1":
                problem = "%s must be 1" % key
        if problem is None and labels and plan is None:
            problem = "LABEL_<STEP> goes with PLAN="
        if problem is None and detail is not None and name is None:
            problem = "DETAIL goes with NAME="
        action = None
        stray = ()
        if problem is None:
            action, problem, stray = self._stage_action(
                fps, lane, plan, name, failed, done, labels, detail,
                group=gcmd.get("GROUP", None))
        if problem is not None:
            gcmd.respond_info("OAMSM_STAGE: %s; ignored" % problem)
            return
        self.runtime.dispatch(action)
        if failed is not None:
            self._note_flow_failure(fps)
        if plan is not None:
            # Counts the plans each lane announced, so OAMSM_TOOLCHANGE can
            # tell whether a failed run had started its plan.
            serials = self.__dict__.setdefault("_plan_serial", {})
            serials[fps] = serials.get(fps, 0) + 1
        # A new plan starts clean, and a plan that ended normally has nothing
        # left to stop (openams/stop's flag).
        if plan is not None or done is not None:
            self._stop_requested.discard(fps)
        # A label for a step the plan does not carry is dropped, but the plan
        # itself is still accepted.
        for step in stray:
            gcmd.respond_info("OAMSM_STAGE: no step '%s' in the plan;"
                             " its label was dropped" % step)

    def _plan_group(self, fps, group):
        """The group a PLAN= brings in (its GROUP=), kept only when it is a
        group on that lane: the LCD names the tool and shows its unit from
        the plan's first step. Display only, so a wrong one is dropped."""
        topo = getattr(self, "topo", None)
        if not group or topo is None or group not in topo.groups:
            return None
        return group if topo.lane_of_group(group) in (None, fps) else None

    def _stage_labels(self, gcmd):
        """The ``LABEL_<STEP>="text"`` display labels of one OAMSM_STAGE
        command, as ``{step: label}`` keyed case-insensitively (Klipper
        upper-cases every parameter name, so ``LABEL_BRUSH`` is the label of
        ``brush``). A blank label is no label. The parameters come from
        Klipper's ``GCodeCommand.get_command_parameters()``."""
        params = gcmd.get_command_parameters()
        labels = {}
        for key in sorted(params or ()):
            if not key.upper().startswith("LABEL_"):
                continue
            label = S.stage_text(params[key], S.STAGE_LABEL_MAX_BYTES)
            if label is not None:
                labels[key[len("LABEL_"):].lower()] = label
        return labels

    def _stage_lane(self, gcmd):
        """The lane an OAMSM_STAGE report targets (C3 §4), or ``(None, why)``
        when it cannot be resolved: FPS=, else GROUP=, else the sole lane,
        else the single lane with a plan or an operation in flight."""
        name = gcmd.get("FPS", None)
        if name is not None:
            if name not in self.fpss:
                return None, "unknown FPS '%s'" % name
            return name, None
        group = gcmd.get("GROUP", None)
        if group is not None:
            lane = self.group_lane.get(group)
            if lane is None:
                return None, "unknown GROUP '%s'" % group
            return lane, None
        if len(self.fpss) == 1:
            return next(iter(self.fpss)), None
        state = self.runtime.get_state()
        candidates = [fps for fps, lane in state.lanes.items()
                      if lane.stage_plan
                      or lane.op not in (S.OP_UNLOADED, S.OP_LOADED)]
        if len(candidates) == 1:
            return candidates[0], None
        return None, "no single lane with a stage or operation; specify FPS="

    def _stage_action(self, fps, lane, plan, name, failed, done, labels,
                      detail, group=None):
        """The reducer action for one valid-looking request, or ``(None, why)``
        when the lane's current state forbids it (the reducer would ignore it
        silently, so the manager warns instead). `stray` names the labels the
        plan does not carry, which are dropped rather than refused."""
        stray = ()
        if plan is not None:
            names = tuple(part.strip() for part in plan.split(",")
                          if part.strip())
            if not names:
                return None, "PLAN= needs at least one step", stray
            for step in names:
                if not S.stage_name_ok(step):
                    return None, "invalid step name '%s'" % step, stray
            if len(names) > S.STAGE_MAX_STEPS:
                return (None, "PLAN= takes at most %d steps"
                        % S.STAGE_MAX_STEPS, stray)
            if len(set(names)) != len(names):
                return None, "PLAN= repeats a step", stray
            stray = tuple(step for step in sorted(labels) if step not in names)
            return (S.StagePlan(fps, names,
                                tuple((step, labels[step])
                                      for step in names if step in labels),
                                group=self._plan_group(fps, group)),
                    None, stray)
        if name is not None:
            if not S.stage_name_ok(name):
                return None, "invalid step name '%s'" % name, stray
            if not lane.stage_plan:
                return None, "no active plan", stray
            if name not in lane.stage_plan:
                return None, "step '%s' is not in the plan" % name, stray
            if (lane.stage_index is not None
                    and lane.stage_plan.index(name) < lane.stage_index):
                return (None, "step '%s' is before the current step" % name,
                        stray)
            return S.StageEnter(
                fps, name, S.stage_text(detail, S.STAGE_DETAIL_MAX_BYTES)
            ), None, stray
        if failed is not None:
            if not lane.stage_plan:
                return None, "no active plan", stray
            if lane.stage_index is None:
                return None, "no step has started", stray
            return S.StageFail(fps), None, stray
        if done is not None:
            if not lane.stage_plan:
                return None, "no active plan", stray
            return S.StageDone(fps), None, stray
        return (None, "specify exactly one of PLAN=, NAME=, FAILED=1 or"
                " DONE=1", stray)

    cmd_CURRENT_LOADED_GROUP_help = "Report the currently loaded group(s)"

    def cmd_CURRENT_LOADED_GROUP(self, gcmd):
        state = self.runtime.get_state()
        loaded = {fps: lane.group for fps, lane in state.lanes.items()
                  if lane.op == S.OP_LOADED and lane.group}
        if not loaded:
            gcmd.respond_info("No group is currently loaded")
        elif len(loaded) == 1:
            gcmd.respond_info(next(iter(loaded.values())))
        else:
            gcmd.respond_info(", ".join("%s=%s" % (f, g)
                                        for f, g in loaded.items()))

    cmd_FOLLOWER_help = "Enable the follower on whichever OAMS is loaded on a lane"

    def cmd_FOLLOWER(self, gcmd):
        enable = gcmd.get_int("ENABLE", minval=0, maxval=1)
        direction = gcmd.get_int("DIRECTION", minval=0, maxval=1)
        # Starting a follower needs an unambiguous lane (raise rather than
        # guess); stopping is always safe to broadcast, and stop commands run
        # in cleanup/error macros that must not abort.
        fps = self._resolve_fps(gcmd, prefer_op=S.OP_LOADED,
                                required=bool(enable))
        if fps is None:
            self._stop_followers(self.fpss, by_user=True)
            gcmd.respond_info("Followers stopped on all lanes")
            return
        if enable:
            # A follower drives one lane, so a unit of that lane which cannot
            # move refuses it; the other lanes keep theirs.
            self._require_hardware_snapshot(gcmd, self._lane_unit_names(fps))
        lane = self.runtime.get_state().lanes[fps]
        if lane.unit is None:
            if not enable:
                self._stop_followers([fps], by_user=True)
            gcmd.respond_info("No spool is currently loaded on lane %s" % fps)
            return
        if enable and direction == S.FOLLOWER_REVERSE:
            unit = getattr(self, "oam_by_idx", {}).get(lane.unit[0])
            if not getattr(unit, "has_reverse_follower", True):
                # Refused at once, without sending (AMS_CAP_REVERSE_FOLLOWER=0).
                raise gcmd.error(unit.REVERSE_FOLLOWER_REFUSAL)
        # An explicit follower command supersedes a queued re-arm: an
        # ENABLE=0 (_OAMS_ABORT's included) must never be undone by it. A
        # refused forward enable queues a fresh one below.
        self.__dict__.get("_follower_rearm", {}).pop(fps, None)
        # Through the store so LaneState.following/direction stay truthful.
        self.runtime.dispatch(S.Follow(fps, enable, direction,
                                       by_user=not enable))
        refusal = self._follower_refusal(lane.unit)
        if enable and refusal:
            if direction == S.FOLLOWER_FORWARD:
                retry = self._queue_print_follower_retry(fps, refusal)
                if retry:
                    refusal = "%s; %s" % (refusal, retry)
            raise gcmd.error(refusal)

    def _queue_print_follower_retry(self, fps, refusal):
        """A forward follower refused while a print runs (Busy while the unit
        still stops its previous follow) must not leave the
        printing lane silently off: hand it to the print re-arm loop, which
        retries it with FOLLOWER_RETRY_BACKOFF and pauses the print with a
        message if it never arms. Returns what the caller is told, or None
        when no print runs."""
        now = self.reactor.monotonic()
        if not self._print_job_active(now):
            return None
        pending = self.__dict__.setdefault("_follower_rearm", {})
        pending[fps] = {"tries": 0, "next": now + FOLLOWER_BUSY_RETRY_S,
                        "print": True}
        self.__dict__.setdefault("_follower_gave_up", set()).discard(fps)
        logging.warning("OpenAMS: lane %s: forward follower refused during a"
                        " print (%s); retrying in %.0f s", fps, refusal,
                        FOLLOWER_BUSY_RETRY_S)
        return ("OpenAMS retries it in %.0f s and pauses the print if it"
                " cannot arm it" % FOLLOWER_BUSY_RETRY_S)

    cmd_UPDATE_HOLD_help = ("Hold every follower off for a Cortex Bridge "
                            "firmware update (ENABLE=1), or let them re-arm "
                            "(ENABLE=0)")

    def cmd_UPDATE_HOLD(self, gcmd):
        """`cortex-bridge.py update` asks for this before the bridge leaves
        its session: a bridge refuses update mode while an AMS is busy, and
        the forward follower of a loaded lane counts, re-armed within seconds
        if only stopped. The hold stops every follower through the store (so
        LaneState stays truthful) and keeps the manager from re-arming one
        until it is released, Klipper restarts, a print starts or 10 minutes
        pass. It never moves filament and is never saved."""
        enable = gcmd.get_int("ENABLE", 1, minval=0, maxval=1)
        if not enable:
            released = self._release_update_hold("released")
            gcmd.respond_info("OpenAMS: followers %s" % (
                "re-arm (the update hold is released)" if released
                else "were not held"))
            return
        now = self.reactor.monotonic()
        state = self._print_stats_state(now)
        if state in ("printing", "paused"):
            raise gcmd.error("OpenAMS: no update hold while a print is %s"
                             % state)
        self._update_hold_until = now + UPDATE_HOLD_MAX_S
        lanes = sorted(fps for fps, lane in
                       self.runtime.get_state().lanes.items()
                       if lane.op == S.OP_LOADED and lane.unit is not None)
        # Every lane, so a follower started directly on an idle unit stops
        # too; an explicit stop also ends a pending re-arm.
        self._stop_followers(list(self.fpss))
        logging.info("OpenAMS: followers held off for a bridge update "
                     "(loaded lanes: %s)", ", ".join(lanes) or "none")
        gcmd.respond_info("OpenAMS: followers held off for a bridge update%s"
                          % (" (loaded: %s)" % ", ".join(lanes)
                             if lanes else ""))

    cmd_RESET_AMS_IDS_help = ("Reset the numbering of every AMS behind the "
                              "Cortex Bridge at once (they share one cable; "
                              "firmware 42 and later): CONFIRM=1")

    def cmd_RESET_AMS_IDS(self, gcmd):
        """Reset the AMS numbering, as the stock printer's Reset ID does:
        every AMS goes offline at once (they share one daisy-chained cable),
        the user switches each one off and on again, and they come back
        numbered anew (docs/guide/ams-numbering.md). Without CONFIRM=1 it
        only says what happens. Refused during a print, with filament on any
        lane, during the update hold or while a dryer runs; the bridge has
        the last word. Klipper loses every AMS until they are back, and
        needs FIRMWARE_RESTART then. printer.oams_manager.ams_reset follows
        it for a UI."""
        if ams_reset_protocol is None:
            raise gcmd.error("OpenAMS: this OpenAMS has no Cortex Bridge "
                             "support")
        if not gcmd.get_int("CONFIRM", 0, minval=0, maxval=1):
            gcmd.respond_info("%s\nRun OAMSM_RESET_AMS_IDS CONFIRM=1 to "
                              "reset it." % ams_reset_protocol.USER_TEXT)
            return
        now = self.reactor.monotonic()
        refusal = self._ams_reset_refusal(now)
        if refusal:
            if not self.__dict__.get("_ams_reset_running"):
                self._ams_reset_set("refused", reason=refusal)
            raise gcmd.error("OpenAMS: AMS numbering not reset: %s" % refusal)
        # The AMS to wait for after the power cycle: those online now.
        self._ams_reset_poll()
        online = list((self.__dict__.get("_ams_reset_relay") or {})
                      .get("online", ()))
        self._ams_reset_set("running", message=ams_reset_protocol.USER_TEXT,
                            expected=online,
                            units=self._ams_reset_units(online))
        waiter = self._ams_reset_waiter = []
        self._ams_reset_running = True
        self._start_ams_reset_worker()
        reactor = self.reactor
        deadline = reactor.monotonic() + AMS_RESET_ANSWER_WAIT_S
        try:
            while not waiter and reactor.monotonic() < deadline:
                reactor.pause(reactor.monotonic() + 0.1)
        finally:
            self._ams_reset_waiter = None
        lines = [line for line in waiter if line.get("status") != "end"]
        ended = len(lines) != len(waiter)
        if not lines:
            reason = "the Cortex Bridge relay did not answer"
            self._ams_reset_set("refused", reason=reason)
            raise gcmd.error("OpenAMS: AMS numbering not reset: %s" % reason)
        first = lines[0]
        if first.get("status") != "started" and not first.get("ok"):
            self._ams_reset_apply(first)
            raise gcmd.error("OpenAMS: AMS numbering not reset: %s"
                             % first.get("message", "no answer"))
        later = lines
        if first.get("status") == "started":
            self._ams_reset_apply(first)
            gcmd.respond_info("OpenAMS: %s" % ams_reset_protocol.USER_TEXT)
            later = lines[1:]
        for line in later:
            self._ams_reset_apply(line)
            self._ams_reset_report(line)
        if ended:
            self._ams_reset_ended()

    def _ams_reset_refusal(self, now):
        """Why OAMSM_RESET_AMS_IDS must not start now, or None."""
        if self.__dict__.get("_ams_reset_running"):
            return "a reset is already running"
        state = self._print_stats_state(now)
        if state in ("printing", "paused"):
            return "a print is %s" % state
        if self._update_held(now):
            return ("the followers are held for a Cortex Bridge update "
                    "(OAMSM_UPDATE_HOLD)")
        for fps, lane in sorted(self.runtime.get_state().lanes.items()):
            if lane.op != S.OP_UNLOADED:
                return ("lane %s is %s; unload it first"
                        % (fps, lane.op.lower()))
        for name, unit in sorted(getattr(self, "oams", {}).items()):
            running = getattr(unit, "_dryer_cycle_running", None)
            if callable(running) and running():
                return "%s is drying; stop the dryer first" % name
        return None

    def _start_ams_reset_worker(self):
        """Ask the relay on a thread of its own (the control socket blocks);
        each reply line comes back on the reactor."""
        reactor = self.reactor
        run_dir = self._ams_reset_run_dir()

        def deliver(line):
            reactor.register_async_callback(
                lambda eventtime, line=line: self._ams_reset_deliver(line))

        def run():
            try:
                # The numbers they had, for "number 0 (was 1)" at the end.
                deliver({"status": "numbers", "phase": "before",
                         "units": ams_reset_protocol.ask_numbers(run_dir)})
                ams_reset_protocol.ask_relay(
                    run_dir, on_line=deliver,
                    timeout=AMS_RESET_ANSWER_WAIT_S + 80.0)
            except (OSError, ValueError) as exc:
                deliver({"ok": False, "status": "refused",
                         "error": "relay-unreachable",
                         "message": "no Cortex Bridge relay answers (%s)"
                         % exc})
            except Exception:
                logging.exception("OpenAMS: the AMS numbering reset failed")
            finally:
                deliver({"ok": True, "status": "end"})

        threading.Thread(target=run, name="openams-ams-reset",
                         daemon=True).start()

    def _ams_reset_deliver(self, line):
        """On the reactor: one line from the relay about the reset, or its
        end (the worker is done)."""
        if line.get("status") == "numbers":
            self._ams_reset_numbers(line.get("phase"), line.get("units"))
            return
        end = line.get("status") == "end"
        if end:
            self._ams_reset_running = False
        waiter = self.__dict__.get("_ams_reset_waiter")
        if waiter is not None:
            waiter.append(line)      # the command takes them in order
            return
        if end:
            self._ams_reset_ended()
            return
        self._ams_reset_apply(line)
        self._ams_reset_report(line)

    def _ams_reset_ended(self):
        rec = self.__dict__.get("_ams_reset") or {}
        if rec.get("state") == "running":
            # The relay went away after the bridge took the reset.
            self._ams_reset_set("failed", reason="the Cortex Bridge relay "
                                "stopped answering")

    def _ams_reset_report(self, line):
        """A reply that came after the command returned, through RESPOND."""
        message = line.get("message") or line.get("status") or "no answer"
        self._ams_reset_respond(message, ok=bool(line.get("ok")))

    def _ams_reset_respond(self, message, ok=True):
        gcode = self.printer.lookup_object("gcode")
        if ok:
            logging.info("OpenAMS: AMS numbering reset: %s", message)
            gcode.respond_info("OpenAMS: %s" % message)
            return
        logging.warning("OpenAMS: AMS numbering reset: %s", message)
        respond = getattr(gcode, "respond_raw", None)
        if callable(respond):
            respond("!! OpenAMS: AMS numbering reset: %s" % message)
        else:
            gcode.respond_info("OpenAMS: AMS numbering reset: %s" % message)

    # The reset's state, for printer.oams_manager.ams_reset (a UI follows the
    # reset there): idle, running (the bridge was asked or took it),
    # power_cycle (every AMS is forgotten: switch each off and on), done
    # (every AMS that was online is back: FIRMWARE_RESTART next), refused (it
    # never started; reason says why) or failed (it started, then the bridge
    # or the relay stopped answering).
    AMS_RESET_STATES = ("idle", "running", "power_cycle", "done", "refused",
                        "failed")

    def _ams_reset_set(self, state, reason=None, message=None,
                       expected=None, units=None):
        rec = self.__dict__.setdefault("_ams_reset", {
            "state": "idle", "reason": None, "message": None, "expected": [],
            "gone": set(), "back": [], "missing": [], "units": {}})
        rec.update(state=state, reason=reason, message=message)
        if expected is not None:
            rec.update(expected=sorted(expected), gone=set(), back=[],
                       missing=[], units=dict(units or {}))
        if state == "power_cycle":
            rec.update(gone=set(), back=[], missing=list(rec["expected"]))
        return rec

    def _ams_reset_apply(self, line):
        """A relay line's effect on the reset's state."""
        status = line.get("status")
        rec = self.__dict__.get("_ams_reset") or {}
        if status == "started":
            self._ams_reset_set("running",
                                message=ams_reset_protocol.USER_TEXT)
        elif status == "power-cycle":
            self._ams_reset_set("power_cycle",
                                message=ams_reset_protocol.POWER_CYCLE_TEXT)
        elif not line.get("ok"):
            started = rec.get("state") in ("running", "power_cycle") and \
                line.get("status") not in ("refused", "busy", "no-master",
                                           "lane-loaded", "unknown")
            self._ams_reset_set("failed" if started else "refused",
                                reason=line.get("message") or status)

    def _ams_reset_units(self, uids):
        """What a person knows of each AMS, by its bridge port id, taken when
        the reset starts (the AMS leave Klipper meanwhile): its name in
        oams.cfg, its family as a person says it, and its number on the
        bridge before and after (filled in as they are learned)."""
        known = {}
        try:
            settings = self.printer.lookup_object("configfile").get_status(
                self.reactor.monotonic()).get("settings") or {}
        except Exception:
            settings = {}
        for name, oam in sorted((getattr(self, "oams", None) or {}).items()):
            mcu = getattr(oam, "mcu", None)
            try:
                mcu_name = mcu.get_name() if mcu is not None else None
            except Exception:
                mcu_name = None
            if not mcu_name:
                continue
            section = settings.get("mcu" if mcu_name == "mcu"
                                   else "mcu " + mcu_name) or {}
            serial = str(section.get("serial") or "")
            uid = serial.rsplit("/", 1)[-1]
            if not serial.startswith("/dev/oams/") or len(uid) != 12:
                continue
            try:
                family = ams_family.profile(
                    self.topo.family_of(name)).get("display_name")
            except Exception:
                family = None
            known[uid] = {"name": name, "family": family}
        return {uid: {"name": known.get(uid, {}).get("name"),
                      "family": known.get(uid, {}).get("family"),
                      "index_before": None, "index_after": None}
                for uid in uids}

    def _ams_reset_numbers(self, phase, numbers):
        """The bridge's numbers of the AMS, from its support snapshot: the
        ones they had (phase "before") or got (phase "after")."""
        rec = self.__dict__.get("_ams_reset")
        if rec is None or not isinstance(numbers, dict):
            return
        key = "index_before" if phase == "before" else "index_after"
        for uid, entry in rec.get("units", {}).items():
            got = numbers.get(uid)
            if not isinstance(got, dict):
                continue
            entry[key] = got.get("index")
            if not entry.get("family"):
                entry["family"] = got.get("family")

    def _start_ams_reset_numbers(self):
        """Once every AMS is back: their new numbers, on a thread of its own
        (the control socket blocks)."""
        reactor = self.reactor
        run_dir = self._ams_reset_run_dir()

        def run():
            numbers = ams_reset_protocol.ask_numbers(run_dir)
            reactor.register_async_callback(
                lambda eventtime: self._ams_reset_numbers("after", numbers))

        threading.Thread(target=run, name="openams-ams-reset-numbers",
                         daemon=True).start()

    def _ams_reset_label(self, uid):
        """An AMS as a person knows it: "AMS 2 Pro (ams2)", else its id."""
        entry = ((self.__dict__.get("_ams_reset") or {}).get("units")
                 or {}).get(uid) or {}
        name, family = entry.get("name"), entry.get("family")
        if name and family:
            return "%s (%s)" % (family, name)
        return name or family or uid

    def _ams_reset_run_dir(self):
        return getattr(self, "ams_reset_run_dir", ams_reset_protocol.RUN_DIR)

    def _start_ams_reset_watch(self):
        """Read the relay's status file now and then: whether its bridge can
        reset the numbering, and, after a reset, which AMS are back."""
        if ams_reset_protocol is None or \
                self.__dict__.get("_ams_reset_timer") is not None:
            return
        self._ams_reset_timer = self.reactor.register_timer(
            self._ams_reset_tick, self.reactor.NOW)

    def _ams_reset_tick(self, eventtime):
        try:
            self._ams_reset_poll()
        except Exception:
            logging.exception("OpenAMS: reading the bridge relay's status "
                              "failed")
        state = (self.__dict__.get("_ams_reset") or {}).get("state")
        return eventtime + (AMS_RESET_FAST_POLL_S
                            if state in ("running", "power_cycle")
                            else AMS_RESET_POLL_S)

    def _ams_reset_poll(self):
        """The relay's status file (tmpfs, a few hundred bytes): its
        bridge's support and the AMS online now; during a power cycle, which
        are back."""
        status = None
        try:
            with open(os.path.join(self._ams_reset_run_dir(),
                                   "status.json")) as handle:
                status = json.load(handle)
        except (OSError, ValueError):
            pass
        if not isinstance(status, dict):
            status = None
        online = sorted(str(unit.get("uid")) for unit in
                        (status or {}).get("units") or []
                        if isinstance(unit, dict) and unit.get("online"))
        self._ams_reset_relay = {
            "available": bool(ams_reset_protocol is not None
                              and ams_reset_protocol.supported(status)),
            "online": online}
        rec = self.__dict__.get("_ams_reset")
        if rec is not None and rec["state"] == "power_cycle":
            self._ams_reset_track(online)

    def _ams_reset_track(self, online):
        """After the power-cycle report: an AMS counts as back once it was
        seen offline and is online again."""
        rec = self._ams_reset
        online = set(online)
        expected = rec["expected"]
        rec["gone"].update(uid for uid in expected if uid not in online)
        back = sorted(uid for uid in expected
                      if uid in online and uid in rec["gone"])
        for uid in back:
            if uid not in rec["back"]:
                self._ams_reset_respond("%s is back (%d of %d)"
                                        % (self._ams_reset_label(uid),
                                           len(back), len(expected)))
        rec["back"] = back
        rec["missing"] = sorted(set(expected) - set(back))
        if expected and not rec["missing"]:
            message = ("Every AMS is back: run FIRMWARE_RESTART to connect "
                       "Klipper to them.")
            self._ams_reset_set("done", message=message)
            self._ams_reset_respond(message)
            self._start_ams_reset_numbers()

    def _ams_reset_status(self):
        """printer.oams_manager.ams_reset."""
        rec = self.__dict__.get("_ams_reset") or {}
        relay = self.__dict__.get("_ams_reset_relay") or {}
        return {"state": rec.get("state", "idle"),
                "reason": rec.get("reason"),
                "message": rec.get("message"),
                "units_back": list(rec.get("back", ())),
                "units_missing": list(rec.get("missing", ())),
                "units": {uid: dict(entry) for uid, entry
                          in (rec.get("units") or {}).items()},
                "available": bool(relay.get("available"))}

    def _print_stats_state(self, now):
        try:
            stats = self.printer.lookup_object("print_stats", None)
            return stats.get_status(now).get("state") if stats else None
        except Exception:
            return None

    def _update_held(self, now):
        """Whether OAMSM_UPDATE_HOLD holds the followers off; a hold left
        for UPDATE_HOLD_MAX_S is released here."""
        until = self.__dict__.get("_update_hold_until")
        if until is None:
            return False
        if now >= until:
            self._release_update_hold("it was not released within %d min"
                                      % (UPDATE_HOLD_MAX_S // 60))
            return False
        return True

    def _release_update_hold(self, why):
        """End the hold and queue the forward follower of every loaded lane
        through the bounded re-arm loop. False when nothing was held."""
        if self.__dict__.get("_update_hold_until") is None:
            return False
        self._update_hold_until = None
        logging.info("OpenAMS: the bridge update hold ended (%s)", why)
        get_state = getattr(getattr(self, "runtime", None), "get_state", None)
        if get_state is None:
            return True
        pending = self.__dict__.setdefault("_follower_rearm", {})
        gave_up = self.__dict__.setdefault("_follower_gave_up", set())
        reactor = getattr(self, "reactor", None)
        active = self._followers_active(
            reactor.monotonic() if reactor is not None else 0.0)
        for fps, lane in get_state().lanes.items():
            if (lane.op == S.OP_LOADED and lane.unit is not None
                    and not active and self._standby_capable(lane)):
                self._queue_standby([fps])      # it rests instead
                continue
            if (lane.op == S.OP_LOADED and lane.unit is not None
                    and lane.following is not True):
                gave_up.discard(fps)
                pending[fps] = {"tries": 0, "next": 0.0}
        return True

    cmd_LOAD_FILAMENT_CANCEL_help = "Cancel the in-flight load on a lane"

    def cmd_LOAD_FILAMENT_CANCEL(self, gcmd):
        # Cancel runs from cleanup/error macros; never abort them. With no
        # FPS= and no unambiguous loading lane there is nothing to cancel.
        fps = self._resolve_fps(gcmd, prefer_op=S.OP_LOADING, required=False)
        if fps is not None and self.runtime.get_state().lanes[fps].op == S.OP_LOADING:
            self.runtime.dispatch(S.Cancel(fps))
            gcmd.respond_info("Load cancel requested on lane %s" % fps)
        else:
            gcmd.respond_info("No load filament operation is in progress")

    def _spools_in_hub(self, fps):
        """The lane's spools whose hub sensor sees filament, by name."""
        lw = self.build_world(self.reactor.monotonic()).lane(fps)
        return [S.spool_name(S._unit_label(lw, unit[0]), unit[1])
                for unit, on in sorted(lw.loaded.items()) if on]

    cmd_UNLOAD_FILAMENT_help = "Unload the spool loaded on a lane"

    def _send_unload_clear(self, fps):
        """The filament of the unload just started on `fps` is clear of the
        toolhead (the macro cut it above the extruder, or ejected it past the
        gears): tell the unit, so it rewinds with its first stage instead of
        pulling with the hub alone (C1 §4.1). Nothing for a unit without
        the capability."""
        lane = self.runtime.get_state().lanes.get(fps)
        if lane is None or lane.op != S.OP_UNLOADING:
            return
        unit = lane.unit
        if unit is None:
            return
        oam = getattr(self, "oam_by_idx", {}).get(unit[0])
        confirm = getattr(oam, "confirm_unload_clear", None)
        if not callable(confirm):
            return
        name = self.unit_name_by_idx.get(unit[0], unit[0])
        if confirm(lane.op_gen):
            logging.info("OpenAMS: lane %s: told %s the filament is clear of"
                         " the toolhead", fps, name)
        elif getattr(oam, "oams_unload_clear_cmd", None) is not None:
            # The unit wants it but it did not go out (its unload not in
            # flight on the driver yet): the unit falls back to its own
            # timing. Never silent, so a bench log shows it.
            logging.warning("OpenAMS: lane %s: could not tell %s the filament"
                            " is clear of the toolhead; it uses its own"
                            " timing", fps, name)

    def cmd_UNLOAD_FILAMENT(self, gcmd):
        # The toolhead unload's eject left the filament clear of the gears
        # (set just before it calls us; taken here whatever happens next).
        toolhead_clear = self.__dict__.pop("_toolhead_clear_once", False)
        # SAFE_UNLOAD_FILAMENT enables the follower (rewind) before calling us,
        # so every path below that does not unload MUST stop followers — this
        # is the runaway-rewind case this command exists to prevent.
        self._require_motion_available(gcmd, self._command_unit_names(gcmd),
                                       stop_followers=True)
        self._raise_follower_failure(
            self._resolve_fps(gcmd, prefer_op=S.OP_LOADED, required=False),
            gcmd)
        if any(not getattr(oam, "hardware_snapshot_ready", True)
               for oam in getattr(self, "oams", {}).values()):
            self._stop_followers(self.fpss)
            self._require_hardware_snapshot(gcmd)
        fps = self._resolve_fps(gcmd, prefer_op=S.OP_LOADED, required=False)
        if fps is None:
            state = self.runtime.get_state()
            if any(lane.op == S.OP_LOADED for lane in state.lanes.values()):
                # Can't guess which loaded lane to unload — but before
                # aborting, stop any lane known to be rewinding or whose
                # follower command failed. Unknown may still be moving in
                # either direction; a known forward follower is left alone.
                rewinding = [f for f, lane in state.lanes.items()
                             if lane.following is None
                             or (lane.following
                                 and lane.direction == S.FOLLOWER_REVERSE)]
                self._stop_followers(rewinding)
                raise gcmd.error(
                    "Multiple FPS have a spool loaded; specify FPS=<name>")
            # Multiple FPS, no FPS= given and nothing loaded anywhere: there is
            # no lane to unload, but a follower may still be rewinding. Stop
            # them all rather than leaving one running.
            self._stop_followers(self.fpss)
            gcmd.respond_info("No spool is loaded on any lane (followers"
                              " stopped); specify FPS=<name> to target a lane")
            return
        lane = self.runtime.get_state().lanes[fps]
        fed = None
        if lane.op == S.OP_UNLOADED:
            # A load or calibration that stopped short left a bay's filament
            # out past its hub; a unit that rewinds such a bay takes the
            # unload (the reducer's Unload picks the bay).
            fed = S._fed_unit(self.build_world(self.reactor.monotonic())
                              .lane(fps), lane)
        if lane.op != S.OP_LOADED and fed is None:
            self._stop_followers([fps])
            message = "No spool is loaded on lane %s (follower stopped)" % fps
            left = self._spools_in_hub(fps) if lane.op == S.OP_UNLOADED else []
            if left:
                message += (". A load that was stopped left filament in the hub"
                            " (%s): run OAMSM_CLEAR_ERRORS, then"
                            " OAMSM_UNLOAD_FILAMENT" % ", ".join(left))
            gcmd.respond_info(message)
            return
        if fed is not None:
            self._wait_for_positioning(fps, gcmd)
            # The filament stopped short of the toolhead: nothing holds it.
            completion = self.runtime.request(fps, S.Unload(fps))
            self._send_unload_clear(fps)
            result = completion.wait()
            if not result.ok:
                raise gcmd.error(result.message)
            gcmd.respond_info("Rewound %s: %s" % (
                S.spool_name(self.unit_name_by_idx.get(fed[0], "OAMS %d"
                                                       % fed[0]), fed[1]),
                result.message))
            return
        # H15b: the loaded unit must not move either, so refuse the unload up
        # front with its own reason instead of dispatching it and failing
        # inside the driver with a generic "unload failed".
        unit = self.oam_by_idx.get(lane.unit[0]) if lane.unit is not None else None
        reason = ams_family.motion_block_reason(
            getattr(unit, "capabilities", None) or {})
        if reason is not None:
            raise gcmd.error(reason)
        self._wait_for_positioning(fps, gcmd)
        # CLEAR=1: the caller (SAFE_UNLOAD_FILAMENT after its cut, or the
        # toolhead unload after its eject) knows the filament is out of the
        # extruder, so the unit may rewind with its first stage at once.
        if not toolhead_clear:
            toolhead_clear = bool(gcmd.get_int("CLEAR", 0, minval=0, maxval=1))
        completion = self.runtime.request(fps, S.Unload(fps))
        if toolhead_clear:
            self._send_unload_clear(fps)
        result = completion.wait()
        if not result.ok:
            # Raise so SAFE_UNLOAD-style macros stop instead of carrying on
            # with a spool still (partially) loaded.
            raise gcmd.error(result.message)
        gcmd.respond_info(result.message)

    def _validate_load_target(self, gcmd, group_name, requested_slot):
        """OAMSM_VALIDATE_LOAD: reject a malformed, unknown, unavailable, or
        incorrectly grouped slot before any homing, cutting, or unloading
        (docs/UI_API.md 'Load a selected slot'). Returns the resolved
        (unit short name, bay)."""
        if not self.ready:
            raise gcmd.error("OpenAMS is not ready")
        if group_name not in self.topo.groups:
            raise gcmd.error("Group %s does not exist" % group_name)
        selected = self._slot_lookup(requested_slot)
        if selected is None:
            raise gcmd.error("OpenAMS slot %d does not exist" % requested_slot)
        if selected not in self.topo.groups[group_name]:
            raise gcmd.error("%s is not assigned to group %s"
                             % (S.spool_name(*selected), group_name))
        short_name, bay = selected
        oam = self.oams[short_name]
        # Before any heating, homing or cutting: a unit that cannot move
        # filament refuses with its own reason (H15b, C3).
        reason = ams_family.motion_block_reason(
            getattr(oam, "capabilities", None) or {})
        if reason is None:
            reason = self._arrival_block_reason(
                oam, self.topo.lane_of_oams(short_name))
        if reason is not None:
            raise gcmd.error(reason)
        lane = self.runtime.get_state().lanes.get(self.topo.lane_of_oams(short_name))
        is_current = lane is not None and lane.unit == (oam.oams_idx, bay)
        if not oam.bay_loadable(bay) and not is_current:
            raise gcmd.error("%s is not ready" % S.spool_name(short_name, bay))
        return selected

    cmd_VALIDATE_LOAD_help = "Validate a UI load target without moving filament"

    def cmd_VALIDATE_LOAD(self, gcmd):
        self._validate_load_target(gcmd, gcmd.get("GROUP"),
                                   gcmd.get_int("SLOT", minval=0))

    cmd_LOAD_FILAMENT_help = (
        "Load a spool from a group (lane inferred from group), optionally a"
        " specific UI API v1 SLOT within it")

    def cmd_LOAD_FILAMENT(self, gcmd):
        group = gcmd.get("GROUP")
        # A group load may pick any of its bays, so every unit it draws from
        # gates it (a SLOT load is a load from that same group). An unknown
        # group gates nothing and is reported by the resolution below.
        units = self._group_unit_names(group)
        self._require_hardware_snapshot(gcmd, units)
        # A drying unit does not feed (a stock AMS HT on 03.x ignored a load
        # during its timed cycle until the firmware's motion check failed),
        # unless it publishes that it feeds while drying (an AMS HT on 04.x
        # or later); a dry with its spools turning never feeds, because the
        # filament is back out of the first stage. Refuse when every unit the
        # group could load from is kept from feeding.
        blocked = {}
        for name in units:
            unit = self.oams.get(name)
            why_fn = getattr(unit, "_dryer_blocks_feeding", None)
            if why_fn is not None:
                why = why_fn()
            else:
                why = "drying" if getattr(unit, "_dryer_cycle_running",
                                          lambda: False)() else None
            if why:
                blocked[name] = why
        if units and len(blocked) == len(units):
            turning = [n for n, w in blocked.items() if w == "rotating"]
            if turning:
                raise gcmd.error(
                    "%s is drying with its spools turning, so it cannot feed;"
                    " stop the dryer (OAMS_DRYER_STOP), or start it again"
                    " without Rotate, before loading %s"
                    % (", ".join(turning), group))
            raise gcmd.error(
                "%s is drying and does not feed; stop the dryer"
                " (OAMS_DRYER_STOP) before loading %s"
                % (", ".join(sorted(blocked)), group))
        fps = self.group_lane.get(group)
        if fps is None:
            if group in self.topo.groups:
                raise gcmd.error("Group %s has no bays assigned" % group)
            raise gcmd.error("Group %s does not exist" % group)
        requested_slot = gcmd.get_int("SLOT", None, minval=0)
        if requested_slot is not None:
            # Bypasses group-wide bay selection for this exact bay; the group
            # is still resolved above so runout protection applies unchanged.
            short_name, bay = self._validate_load_target(
                gcmd, group, requested_slot)
            action = S.LoadBay(fps, unit=(self.oams[short_name].oams_idx, bay))
        else:
            action = S.Load(fps, group)
        self._wait_for_positioning(fps, gcmd)
        result = self.runtime.request(fps, action).wait()
        if result.ok or result.code == S.OAMS_OP_CODE_CANCEL:
            gcmd.respond_info(result.message)
        else:
            # Raise so toolchange macros stop instead of printing without
            # filament loaded.
            raise gcmd.error(result.message)

    def _run_toolhead_macro(self, name):
        self.printer.lookup_object("gcode").run_script_from_command(name)
        # A macro may only queue its extrusion moves. Do not begin autonomous
        # rewind (or report a completed load) until the toolhead queue is empty.
        self.printer.lookup_object("gcode").run_script_from_command("M400")

    def _wait_for_positioning(self, fps, gcmd):
        """Give a unit a few seconds to finish positioning a freshly inserted
        spool before a motion command reaches it (H16). The firmware answers
        BUSY meanwhile, so a toolchange running right after an insertion waits
        here instead of failing; when the wait is used up the reducer refuses
        with its own message."""
        units = self._positioning_units(fps)
        if not units:
            return
        deadline = self.reactor.monotonic() + getattr(
            self, "positioning_wait", 0.0)
        gcmd.respond_info("Waiting for OAMS %d to finish positioning a new"
                          " spool" % units[0].oams_idx)
        while self._positioning_units(fps):
            if self.reactor.monotonic() >= deadline:
                return
            self.reactor.pause(self.reactor.monotonic() + 0.2)

    def _follower_refusal(self, unit):
        """The firmware's readable refusal of the last follower request on a
        unit ((idx, bay) pair), or None."""
        oam = getattr(self, "oam_by_idx", {}).get(unit[0])
        return getattr(oam, "follower_refusal", None)

    def _wait_for_follower(self, fps, unit, direction, previous_lane, gcmd):
        """Wait for a fresh reducer confirmation of this exact follower."""
        reactor = self.reactor
        deadline = reactor.monotonic() + FOLLOW_CONFIRM_TIMEOUT
        while True:
            lane = self.runtime.get_state().lanes.get(fps)
            if lane is None or lane.unit != unit:
                raise gcmd.error("Lane %s changed while waiting for follower" % fps)
            refusal = self._follower_refusal(unit)
            if refusal:
                raise gcmd.error("Reverse follower on lane %s was refused:"
                                 " %s; toolhead unload was stopped"
                                 % (fps, refusal))
            if (lane is not previous_lane and lane.following is True
                    and lane.direction == direction
                    and unit not in lane.uncertain_follower_units):
                return
            if reactor.monotonic() >= deadline:
                raise gcmd.error("Reverse follower on lane %s was not confirmed;"
                                 " toolhead unload was stopped" % fps)
            reactor.pause(min(deadline, reactor.monotonic()
                              + FOLLOW_CONFIRM_POLL))

    cmd_LOAD_TO_TOOLHEAD_help = (
        "Load an AMS group, then run the configured extruder load macro")

    def cmd_LOAD_TO_TOOLHEAD(self, gcmd):
        # The firmware load owns every real-time edge and enters forward
        # following on success. Only after it has settled at the toolhead do we
        # ask the printer-specific macro to capture/prime it in the extruder.
        self.cmd_LOAD_FILAMENT(gcmd)
        try:
            self._run_toolhead_macro(self.toolhead_load_macro)
        except Exception as exc:
            # Do not unwind the successful AMS load: leaving the filament
            # loaded with its forward follower armed is safer than a blind
            # rewind against an unknown toolhead state.
            raise gcmd.error(
                "AMS load reached the toolhead, but %s failed: %s. Filament"
                " remains loaded and forward following remains armed."
                % (self.toolhead_load_macro, exc))

    cmd_UNLOAD_FROM_TOOLHEAD_help = (
        "Reverse-follow the toolhead retract, then autonomously rewind the AMS")

    def cmd_UNLOAD_FROM_TOOLHEAD(self, gcmd):
        self._require_motion_available(gcmd, self._command_unit_names(gcmd),
                                       stop_followers=True)
        if any(not getattr(oam, "hardware_snapshot_ready", True)
               for oam in getattr(self, "oams", {}).values()):
            self._stop_followers(self.fpss)
            self._require_hardware_snapshot(gcmd)
        fps = self._resolve_fps(gcmd, prefer_op=S.OP_LOADED, required=False)
        if fps is None:
            # Let the existing low-level handler produce the precise
            # no-loaded/ambiguous-lane response without moving the extruder.
            self.cmd_UNLOAD_FILAMENT(gcmd)
            return
        lane = self.runtime.get_state().lanes[fps]
        if lane.op != S.OP_LOADED or lane.unit is None:
            self.cmd_UNLOAD_FILAMENT(gcmd)
            return

        # Firmware owns the pressure edge response. The host only sequences the
        # coarse phases: reverse-follow while the extruder retracts, then issue
        # the autonomous rewind operation. Any callback failure must disarm the
        # reverse follower immediately so it cannot run away.
        unit = self.oam_by_idx.get(lane.unit[0]) if hasattr(
            self, "oam_by_idx") else None
        if not getattr(unit, "has_reverse_follower", True):
            # AMS_CAP_REVERSE_FOLLOWER=0: nothing pushes back while the
            # extruder retracts; the unit's own unload retracts after the
            # host's cut. No follower request and no confirmation wait.
            self._run_toolhead_macro(self.toolhead_unload_macro)
            self._toolhead_clear_once = True
            self.cmd_UNLOAD_FILAMENT(gcmd)
            return
        # Heat first: the unload macro heats too, but inside the reverse
        # window, and a heat-up from cold can outlast what the unit keeps
        # the follower for, leaving the extruder to retract against a
        # stopped follower. With the nozzle hot the macro skips its own.
        self._heat_for_unload(fps, lane.unit)
        previous_lane = self.runtime.get_state().lanes.get(fps)
        self.runtime.dispatch(S.Follow(fps, 1, S.FOLLOWER_REVERSE))
        try:
            self._wait_for_follower(fps, lane.unit, S.FOLLOWER_REVERSE,
                                    previous_lane, gcmd)
            self._run_toolhead_macro(self.toolhead_unload_macro)
            self._toolhead_clear_once = True
            self.cmd_UNLOAD_FILAMENT(gcmd)
        except Exception:
            self._stop_followers([fps])
            raise

    # ------------------------------------------------ runtime group editing
    # Create groups and reassign bays at runtime (for the UI). Each change
    # validates through the pure model, writes the [filament_group] sections of
    # the OpenAMS config file in place, and then swaps the live model — so the
    # change takes effect immediately AND survives a restart, with no
    # SAVE_CONFIG (which can only rewrite printer.cfg, not an included subfile).
    # Edits are refused on a lane that is mid-op or printing from the affected
    # group, so the model cannot change underneath an in-flight operation.

    def _assert_editable(self, lanes, groups=()):
        """Refuse edits on a busy/runout lane, and refuse changing the
        membership of any group in `groups` that is currently loaded — the
        runout auto-reload picks its spare from the loaded group's bays, so
        mutating it mid-print would silently change what gets loaded next."""
        state = self.runtime.get_state()
        for lane in lanes:
            ls = state.lanes.get(lane)
            if ls is None:
                continue
            if ls.op in (S.OP_LOADING, S.OP_UNLOADING, S.OP_CALIBRATING):
                raise self.printer.command_error(
                    "Cannot edit filament groups while lane %s is busy (%s)."
                    % (lane, ls.op))
            if ls.op == S.OP_LOADED and ls.runout != S.RUNOUT_IDLE:
                raise self.printer.command_error(
                    "Cannot edit filament groups while lane %s is handling a"
                    " runout." % lane)
            if ls.op == S.OP_LOADED and ls.group and ls.group in groups:
                raise self.printer.command_error(
                    "Cannot edit group '%s' while it is loaded on lane %s;"
                    " unload it first." % (ls.group, lane))

    def _persist_and_apply(self, new_topo):
        """Persist the difference between the current and new topology to the
        config file, then swap in the new model. File first: if the write
        fails the running model is left untouched, so saved and live state can
        never diverge."""
        old = self.topo
        edits = []
        must_exist = []
        for g in new_topo.groups:
            if old.groups.get(g) != new_topo.groups[g]:
                edits.append((g, new_topo.group_config_value(g)))
                if g in old.groups:
                    must_exist.append(g)   # pre-existing group: update in place
        for g in old.groups:
            if g not in new_topo.groups:
                edits.append((g, None))           # delete the section
                must_exist.append(g)

        def transform(text):
            # A pre-existing group whose section is NOT in this file lives in
            # another config file (e.g. printer.cfg). Appending a copy here
            # would create a duplicate section; Klipper merges duplicates with
            # later-wins semantics, so the edit would silently apply-or-not
            # depending on include order — refuse with a pointer at the knob.
            for g in must_exist:
                if not oams_config_io.has_group(text, g):
                    raise self.printer.command_error(
                        "[filament_group %s] is not defined in '%s'; move the"
                        " section into that file or point [oams_manager]"
                        " openams_config_path at the file that holds it."
                        % (g, self.openams_config_path))
            return oams_config_io.apply_group_edits(text, edits)

        self._rewrite_config(transform)
        self.topo = new_topo
        self._rebuild_derived()

    def persist_config_option(self, section, option, value):
        """Set one option in one section of the OpenAMS config file in place
        (used by calibration writeback). Like group edits, this targets the
        included subfile SAVE_CONFIG cannot reach. Refuses (rather than
        appending a duplicate section) when the section lives in a different
        file. Raises command_error on any failure."""
        def transform(text):
            if not oams_config_io.has_section(text, section):
                raise self.printer.command_error(
                    "[%s] is not defined in '%s'; move the section into that"
                    " file or point [oams_manager] openams_config_path at the"
                    " file that holds it." % (section, self.openams_config_path))
            return oams_config_io.set_option(text, section, option, value)

        self._rewrite_config(transform)

    def remove_config_option(self, section, option):
        """Remove one option from one section of the OpenAMS config file in
        place (the inverse of persist_config_option, used when a bay's spool
        link is cleared). Refuses, exactly like persist_config_option, when the
        section lives in a different file rather than appending a duplicate."""
        def transform(text):
            if not oams_config_io.has_section(text, section):
                raise self.printer.command_error(
                    "[%s] is not defined in '%s'; move the section into that"
                    " file or point [oams_manager] openams_config_path at the"
                    " file that holds it." % (section, self.openams_config_path))
            return oams_config_io.remove_option(text, section, option)

        self._rewrite_config(transform)

    def _rewrite_config(self, transform):
        """Atomically read -> transform -> write the OpenAMS config file."""
        path = self.openams_config_path
        try:
            with open(path) as f:
                text = f.read()
        except OSError as e:
            raise self.printer.command_error(
                "Cannot read OpenAMS config '%s' to persist the change"
                " (set [oams_manager] openams_config_path): %s" % (path, e))
        new_text = transform(text)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w") as f:
                f.write(new_text)
            os.replace(tmp, path)                 # atomic
        except OSError as e:
            raise self.printer.command_error(
                "Cannot write OpenAMS config '%s': %s" % (path, e))

    cmd_CREATE_GROUP_help = "Create a new (empty) filament group at runtime"

    def cmd_CREATE_GROUP(self, gcmd):
        name = gcmd.get("GROUP")
        try:
            topo = T.with_group(self.topo, name)
        except T.TopologyError as e:
            raise gcmd.error(str(e))
        self._persist_and_apply(topo)
        gcmd.respond_info("Created group '%s' (saved to %s)."
                          % (name, self.openams_config_path))

    cmd_DELETE_GROUP_help = "Delete a filament group at runtime"

    def cmd_DELETE_GROUP(self, gcmd):
        name = gcmd.get("GROUP")
        if name not in self.topo.groups:
            raise gcmd.error("filament_group '%s' does not exist." % name)
        self._assert_editable([self.topo.lane_of_group(name)], groups=(name,))
        self._persist_and_apply(T.without_group(self.topo, name))
        gcmd.respond_info("Deleted group '%s' (saved to %s)."
                          % (name, self.openams_config_path))

    cmd_ASSIGN_BAY_help = "Assign an OAMS bay to a filament group at runtime"

    def cmd_ASSIGN_BAY(self, gcmd):
        group = gcmd.get("GROUP")
        oams_name = gcmd.get("OAMS")
        if oams_name not in self.oams:
            raise gcmd.error("Unknown OAMS '%s'." % oams_name)
        bay = gcmd.get_int(
            "BAY", minval=0, maxval=self.topo.bays_of(oams_name) - 1)
        affected = {self.topo.lane_of_oams(oams_name)}
        # Both groups whose membership changes are protected while loaded: the
        # destination AND the donor (the group the bay is being moved out of).
        touched = {group}
        donor = next((g for g, bays in self.topo.groups.items()
                      if (oams_name, bay) in bays), None)
        if donor is not None:
            touched.add(donor)
        for g in touched:
            if g in self.topo.groups:
                gl = self.topo.lane_of_group(g)
                if gl is not None:
                    affected.add(gl)
        self._assert_editable(affected, groups=touched)
        try:
            topo = T.with_bay(self.topo, group, oams_name, bay)
        except T.TopologyError as e:
            raise gcmd.error(str(e))
        self._persist_and_apply(topo)
        gcmd.respond_info("Assigned %s-%d to '%s' (saved to %s)."
                          % (oams_name, bay, group, self.openams_config_path))

    cmd_UNASSIGN_BAY_help = "Remove an OAMS bay from a filament group at runtime"

    def cmd_UNASSIGN_BAY(self, gcmd):
        group = gcmd.get("GROUP")
        oams_name = gcmd.get("OAMS")
        if oams_name not in self.oams:
            raise gcmd.error("Unknown OAMS '%s'." % oams_name)
        bay = gcmd.get_int(
            "BAY", minval=0, maxval=self.topo.bays_of(oams_name) - 1)
        if group not in self.topo.groups:
            raise gcmd.error("filament_group '%s' does not exist." % group)
        self._assert_editable([self.topo.lane_of_group(group)], groups=(group,))
        try:
            topo = T.without_bay(self.topo, group, oams_name, bay)
        except T.TopologyError as e:
            raise gcmd.error(str(e))
        self._persist_and_apply(topo)
        gcmd.respond_info("Removed %s-%d from '%s' (saved to %s)."
                          % (oams_name, bay, group, self.openams_config_path))

    cmd_SET_BAY_SPOOL_help = "Link a Spoolman spool to an OAMS bay"

    def cmd_SET_BAY_SPOOL(self, gcmd):
        # A spool link is metadata, not motion, so it is allowed at any time
        # (including on a lane's loaded bay). A spool may be linked to only one
        # bay: any other bay already claiming SPOOL is cleared first.
        name = gcmd.get("OAMS")
        if name not in self.oams:
            raise gcmd.error("Unknown OAMS '%s'." % name)
        bay = gcmd.get_int(
            "BAY", minval=0, maxval=self.topo.bays_of(name) - 1)
        spool = gcmd.get_int("SPOOL", minval=1)
        source = gcmd.get("SOURCE", "manual").lower()
        if source not in ("tag", "manual"):
            raise gcmd.error("SOURCE must be 'tag' or 'manual'.")
        moved = [(other_name, b)
                 for other_name, other in self.oams.items()
                 for b in range(self.topo.bays_of(other_name))
                 if (other_name, b) != (name, bay)
                 and other.bay_link(b)[0] == spool]
        previous = self.oams[name].bay_link(bay)[0]
        # Persist first, then apply (like group edits): a refused write
        # leaves the in-memory links matching the file.
        self.persist_config_option(
            "oams %s" % name, "spool_id_%d" % bay, "%d" % spool)
        self.persist_config_option(
            "oams %s" % name, "link_source_%d" % bay, source)
        for other_name, b in moved:
            self.remove_config_option(
                "oams %s" % other_name, "spool_id_%d" % b)
            self.remove_config_option(
                "oams %s" % other_name, "link_source_%d" % b)
        for other_name, b in moved:
            self.oams[other_name].set_bay_link(b, None, None)
            # The pushed filament described the spool that left, so it goes
            # with it; the component pushes the new bay's values (C3 §4).
            self.oams[other_name].set_bay_filament(b, None, None, None)
        self.oams[name].set_bay_link(bay, spool, source)
        if previous != spool:
            self.oams[name].set_bay_filament(bay, None, None, None)
        message = "Linked spool %d to %s (%s)." % (
            spool, S.spool_name(name, bay), source)
        for other_name, b in moved:
            message += " Moved from %s." % S.spool_name(other_name, b)
        gcmd.respond_info(message)

    cmd_CLEAR_BAY_SPOOL_help = "Clear the spool link of an OAMS bay"

    def cmd_CLEAR_BAY_SPOOL(self, gcmd):
        name = gcmd.get("OAMS")
        if name not in self.oams:
            raise gcmd.error("Unknown OAMS '%s'." % name)
        bay = gcmd.get_int(
            "BAY", minval=0, maxval=self.topo.bays_of(name) - 1)
        self.remove_config_option("oams %s" % name, "spool_id_%d" % bay)
        self.remove_config_option("oams %s" % name, "link_source_%d" % bay)
        self.oams[name].set_bay_link(bay, None, None)
        self.oams[name].set_bay_filament(bay, None, None, None)
        gcmd.respond_info("Cleared the spool link of %s."
                          % S.spool_name(name, bay))

    cmd_SET_BAY_FILAMENT_help = (
        "Set what an OAMS bay holds of filament, in memory only "
        "(MATERIAL=<text> TEMP=<150-400> SOURCE=spool|table "
        "REMAINING=<0-100>)")

    def cmd_SET_BAY_FILAMENT(self, gcmd):
        # The working copy openams_spoolman pushes (C3 §4). Metadata, not
        # motion, so it is allowed at any time; nothing is persisted, so a
        # restart leaves the bay unknown until the component pushes again.
        name = gcmd.get("OAMS")
        if name not in self.oams:
            raise gcmd.error("Unknown OAMS '%s'." % name)
        bay = gcmd.get_int(
            "BAY", minval=0, maxval=self.topo.bays_of(name) - 1)
        temp = self._bay_filament_temp(gcmd)
        remaining = self._bay_filament_remaining(gcmd)
        material = gcmd.get("MATERIAL", None)
        if material is not None:
            material = material.strip() or None
        source = gcmd.get("SOURCE", "spool").lower()
        if source not in ("spool", "table"):
            raise gcmd.error("SOURCE must be 'spool' or 'table'.")
        if temp is None and material is None and remaining is None:
            self.oams[name].set_bay_filament(bay, None, None, None)
            gcmd.respond_info("Cleared the filament of %s."
                              % S.spool_name(name, bay))
            return
        # A component that predates REMAINING sends none: unknown (None).
        self.oams[name].set_bay_filament(bay, material, temp, source,
                                         remaining_pct=remaining)
        if temp is None and material is None:
            gcmd.respond_info("Set %s to %d%% left." % (
                S.spool_name(name, bay), remaining))
            return
        gcmd.respond_info("Set %s to %s at %s C (%s)%s." % (
            S.spool_name(name, bay), material or "unknown material",
            "?" if temp is None else temp, source,
            "" if remaining is None else ", %d%% left" % remaining))

    @staticmethod
    def _bay_filament_remaining(gcmd):
        """REMAINING= as an int 0-100, None when absent or empty (unknown).

        The spool's remaining weight over its initial weight, as the
        component works it out (C4 §7.4); only the LCD screen shows it
        (C2 §6a)."""
        raw = gcmd.get("REMAINING", None)
        if raw is None or not str(raw).strip():
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise gcmd.error("REMAINING must be an integer, got '%s'." % raw)
        if not 0 <= value <= 100:
            raise gcmd.error("REMAINING must be between 0 and 100, got %d."
                             % value)
        return value

    cmd_SCREEN_help = (
        "Choose the unit the LCD AMS status screen shows "
        "(UNIT=<unit>, or UNIT=AUTO to follow the active unit)")

    def cmd_SCREEN(self, gcmd):
        # Memory only: a restart follows the active unit again (C3 §4).
        screen = self._screen_object()
        units = screen.units()
        unit = gcmd.get("UNIT", None)
        if unit is not None:
            unit = unit.strip()
            if unit.lower() in ("", "auto"):
                screen.set_pin(None)
            elif unit in units:
                screen.set_pin(unit)
            else:
                raise gcmd.error("Unknown unit '%s' for the AMS status "
                                 "screen; units: %s." % (
                                     unit, ", ".join(units) or "none"))
        active = screen.get_status(self.reactor.monotonic())["active"]
        if screen.pin is not None:
            gcmd.respond_info("AMS status screen: shows %s (pinned)."
                              % screen.pin)
        else:
            gcmd.respond_info("AMS status screen: follows the active unit "
                              "(now %s)." % (active or "none"))

    @staticmethod
    def _bay_filament_temp(gcmd):
        """TEMP= as an int, None when absent or 0 (which means "none").

        gcmd.get_int has no way to say "absent", and 0 is outside the range
        the host publishes, so it is read and checked here (C3 §4).
        """
        raw = gcmd.get("TEMP", None)
        if raw is None:
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise gcmd.error("TEMP must be an integer, got '%s'." % raw)
        if value == 0:
            return None
        if not 150 <= value <= 400:
            raise gcmd.error("TEMP must be between 150 and 400, got %d."
                             % value)
        return value

    cmd_SET_TRAY_INFO_help = (
        "Write a bay's filament setting into a unit that stores one"
        " (OAMS=<unit> BAY=<n> [SPOOL=<id>] or CODE= MATERIAL= COLOR= MIN="
        " MAX=)")

    _TRAY_FIELDS = ("CODE", "MATERIAL", "COLOR", "MIN", "MAX")

    def cmd_SET_TRAY_INFO(self, gcmd):
        # C3 §4: metadata, not motion, so allowed at any time. The unit keeps
        # what is written (it is the setting it reports for a spool whose tag
        # it cannot read); nothing is persisted on the host.
        name = gcmd.get("OAMS")
        if name not in self.oams:
            raise gcmd.error("Unknown OAMS '%s'." % name)
        bay = gcmd.get_int(
            "BAY", minval=0, maxval=self.topo.bays_of(name) - 1)
        unit = self.oams[name]
        label = S.spool_name(name, bay)
        if getattr(unit, "ams_set_tray_info_cmd", None) is None:
            raise gcmd.error("%s cannot store a filament setting." % name)
        explicit = [key for key in self._TRAY_FIELDS
                    if gcmd.get(key, None) is not None]
        spool = gcmd.get("SPOOL", None)
        if explicit and spool is not None:
            raise gcmd.error("Give SPOOL= or %s, not both."
                             % ", ".join(k + "=" for k in self._TRAY_FIELDS))
        if not explicit:
            self._tray_info_from_spool(gcmd, name, bay, label, spool)
            return
        code, material, rgba, low, high = self._tray_info_fields(gcmd, unit)
        gcode = self.printer.lookup_object("gcode")

        def done(write, label=label):
            # Only the completion of an admitted write is news here; a
            # refusal was already the command's own error.
            if write["admission"] != "accepted":
                return
            respond = getattr(gcode, "respond_info", None)
            if respond is None:
                return
            if write["result"] == "written":
                respond("Stored the filament setting of %s." % label)
            else:
                respond("%s did not store the filament setting (%s)."
                        % (label, write["result"]))

        try:
            result = unit.tray_write_now(bay, code, material, rgba, low, high,
                                         on_done=done)
        except self.printer.command_error as error:
            raise gcmd.error(str(error))
        if result == "invalid_field":
            # Permanent (C1 §4.7.2): the unit cannot store this code or
            # material, so sending it again would be refused again.
            raise gcmd.error("%s refused the filament setting: invalid_field"
                             " (it cannot store this code or material; nothing"
                             " was written)." % label)
        if result == "timeout":
            raise gcmd.error("%s did not answer the filament setting write."
                             % label)
        if result != "accepted":
            raise gcmd.error("%s refused the filament setting: %s."
                             % (label, result))
        gcmd.respond_info(
            "Writing %s %s #%08X %d-%d C to %s." % (
                code or "(no code)", material, rgba, low, high, label))

    def _tray_info_fields(self, gcmd, unit):
        """The explicit form's fields, checked (C3 §4)."""
        missing = [key for key in ("MATERIAL", "MIN", "MAX")
                   if gcmd.get(key, None) is None]
        if missing:
            raise gcmd.error("Missing %s: the explicit form needs MATERIAL=,"
                             " MIN= and MAX= (CODE= and COLOR= optional)."
                             % ", ".join(k + "=" for k in missing))
        code = gcmd.get("CODE", "").strip()
        material = gcmd.get("MATERIAL").strip()
        for value, field, limit in ((code, "CODE", 6),
                                    (material, "MATERIAL", 8)):
            try:
                unit.tray_write_text(value, limit, field,
                                     required=field == "MATERIAL")
            except ValueError as error:
                raise gcmd.error("%s." % error)
        if " " in code:
            raise gcmd.error("CODE must not contain spaces.")
        if not code:
            # A unit's preset needs a code: without CODE= take the generic
            # one for the material, as the Spoolman sync does.
            code = generic_filament_code(material)
        rgba = self._tray_color(gcmd.get("COLOR", None), gcmd)
        low = gcmd.get_int("MIN", minval=TRAY_TEMP_MIN_C,
                           maxval=TRAY_TEMP_MAX_C)
        high = gcmd.get_int("MAX", minval=TRAY_TEMP_MIN_C,
                            maxval=TRAY_TEMP_MAX_C)
        if low > high:
            raise gcmd.error("MIN (%d) must not be above MAX (%d)."
                             % (low, high))
        return code, material, rgba, low, high

    @staticmethod
    def _tray_color(raw, gcmd):
        """COLOR=RRGGBB (opaque) or RRGGBBAA as 0xRRGGBBAA; absent is 0, no
        colour."""
        if raw is None:
            return 0
        text = raw.strip().lstrip("#")
        if len(text) not in (6, 8) or any(
                c not in "0123456789abcdefABCDEF" for c in text):
            raise gcmd.error("COLOR must be RRGGBB or RRGGBBAA in hex, got"
                             " '%s'." % raw)
        if len(text) == 6:
            text += "FF"
        return int(text, 16)

    def _tray_info_from_spool(self, gcmd, name, bay, label, spool):
        """SPOOL=<id>, or no field at all for the bay's linked spool: the
        filament comes from Spoolman, which only openams_spoolman reads, so
        the write is handed to it (C4 §7.5) and reported there."""
        if spool is None:
            spool_id = self.oams[name].bay_link(bay)[0]
            if spool_id is None:
                raise gcmd.error(
                    "%s has no linked spool: give SPOOL=<id>, or CODE=,"
                    " MATERIAL=, COLOR=, MIN= and MAX=." % label)
        else:
            try:
                spool_id = int(spool)
            except ValueError:
                raise gcmd.error("SPOOL must be a Spoolman spool id, got '%s'."
                                 % spool)
            if spool_id < 1:
                raise gcmd.error("SPOOL must be a Spoolman spool id, got '%s'."
                                 % spool)
        webhooks = self.printer.lookup_object("webhooks")
        try:
            webhooks.call_remote_method(TRAY_WRITE_REMOTE_METHOD, unit=name,
                                        bay=bay, spool_id=spool_id)
        except Exception as error:
            raise gcmd.error(
                "openams_spoolman is not available to read spool %d (%s);"
                " give CODE=, MATERIAL=, COLOR=, MIN= and MAX= instead."
                % (spool_id, error))
        gcmd.respond_info("Asked openams_spoolman to write spool %d's"
                          " filament to %s." % (spool_id, label))

    cmd_SET_OPTION_help = ("Set an OpenAMS policy option and persist it"
                           " (NAME=<setting> VALUE=<bool>)")

    def cmd_SET_OPTION(self, gcmd):
        # C3 §4: one of C2 §4.9's six switches, persisted to the
        # [oams_manager] section. Allowed at any time (it moves no filament).
        name = gcmd.get("NAME")
        if name not in SETTING_DEFAULTS:
            raise gcmd.error("Unknown OpenAMS setting '%s'" % name)
        raw = gcmd.get("VALUE").strip().lower()
        if raw in ("1", "true", "on"):
            value = True
        elif raw in ("0", "false", "off"):
            value = False
        else:
            raise gcmd.error(
                "VALUE must be one of 1/0/true/false/on/off, got '%s'"
                % gcmd.get("VALUE"))
        text = "True" if value else "False"
        self.persist_config_option("oams_manager", name, text)
        self.settings[name] = value
        gcmd.respond_info("Set %s to %s (saved to %s)."
                          % (name, text, self.openams_config_path))


def load_config(config):
    return OAMSManager(config)
