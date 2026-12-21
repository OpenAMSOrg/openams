# OpenAMS unit driver
#
# Copyright (C) 2025-2026 JR Lomas <lomas.jr@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# OAMS is a thin hardware driver for one OpenAMS unit: it sends firmware
# commands, mirrors telemetry, and reports operation completion. All system-level
# orchestration (what is loaded, runout, follower policy) lives in the store
# (oams_state.py) driven by the runtime (oams_runtime.py). When bound to a
# runtime, every firmware action-status reply is turned into an OpCompleted
# action; otherwise the blocking helpers below provide a standalone fallback for
# the low-level OAMS_* commands.

import json
import logging
import os
import struct
import sys
from collections import deque

import mcu

# install.sh links each module into klippy/extras when it runs, and an update
# is only a git pull: a module a later release added has no link of its own, so
# the package also looks for siblings in this file's checkout (install.md).
if __package__:
    _CHECKOUT = os.path.dirname(os.path.realpath(__file__))
    if _CHECKOUT not in sys.modules[__package__].__path__:
        sys.modules[__package__].__path__.append(_CHECKOUT)

from . import oams_state as S
from . import ams_family
from . import oams_ext
from . import oams_tags
from .oams_state import (
    OAMS_OP_CODE_SUCCESS,
    OAMS_OP_CODE_ERROR_UNSPECIFIED,
    OAMS_OP_CODE_ERROR_BUSY,
    OAMS_OP_CODE_SPOOL_ALREADY_IN_BAY,
    OAMS_OP_CODE_NO_SPOOL_IN_BAY,
    OAMS_OP_CODE_ERROR_KLIPPER_CALL,
    OAMS_OP_CODE_CANCEL,
    OAMS_OP_CODE_TIMEOUT,
    FOLLOWER_REVERSE,
    FOLLOWER_FORWARD,
    FOLLOWER_STANDBY,
    FOLLOWER_STANDBY_FIXED,
    POLL_INTERVAL,
    OAMS_ACTION_TIMEOUT,
)

# Mainline Klipper renamed MCU.register_response(callback, name, oid) to
# register_serial_response(callback, msgformat, oid), and added
# check_valid_response(msgformat), on 2026-02-26. Kalico, and mainline before
# that date, have only the old names. These two call whichever the running
# Klipper has. follower.py and external_irq.py carry the same register
# adapter; a shared module would be linked into klippy/extras only by a fresh
# ./install.sh, not by Moonraker's update.
def register_serial_response(mcu_obj, callback, msgformat, oid=None):
    register = getattr(mcu_obj, "register_serial_response", None)
    if register is not None:
        if oid is None:
            return register(callback, msgformat)
        return register(callback, msgformat, oid)
    # The old API keys a handler on the message name alone.
    return mcu_obj.register_response(callback, msgformat.split()[0], oid)


def check_valid_response(mcu_obj, msgformat):
    """True when the MCU's data dictionary has exactly this response."""
    check = getattr(mcu_obj, "check_valid_response", None)
    if callable(check):
        return bool(check(msgformat))
    # Kalico: try_lookup_command looks the format up in the same dictionary
    # (responses included) and answers None when it is missing or differs.
    lookup = getattr(mcu_obj, "try_lookup_command", None)
    if callable(lookup):
        return lookup(msgformat) is not None
    return False


# OAMS ptfe_length / encoder telemetry are in encoder clicks; this factor
# converts clicks to filament millimetres. It is a property of the OAMS
# hardware, so it lives here in the driver — the pure reducer reasons in mm
# only (LaneWorld.path_len).
FILAMENT_PATH_LENGTH_FACTOR = 1.14

# The PTFE length register is a uint32 on the wire (config_oams_ptfe length=%u)
# and 0 means "not calibrated". Those are the only bounds the host can state
# from the wire contract, so a load is refused unless the bay's length is in
# (0, PTFE_LENGTH_MAX_CLICKS] — H10's driver-layer mechanism (the reducer
# refuses first, with a user-facing message).
PTFE_LENGTH_MAX_CLICKS = 4294967295

# Firmware "action" identifiers reported by oams_action_status. These are the
# BUILT-IN FALLBACK values: when the firmware publishes the enum in the data
# dictionary (OAMS_PROTOCOL_VERSION >= 1) the resolved values are read at
# connect (see _resolve_protocol); on older firmware these defaults are used.
OAMS_STATUS_LOADING = 0
OAMS_STATUS_UNLOADING = 1
OAMS_STATUS_FORWARD_FOLLOWING = 2
OAMS_STATUS_REVERSE_FOLLOWING = 3
OAMS_STATUS_COASTING = 4
OAMS_STATUS_STOPPED = 5
OAMS_STATUS_CALIBRATING = 6
OAMS_STATUS_ERROR = 7

# Lowest firmware protocol version this plugin understands. The host also runs
# against firmware that publishes no version at all (legacy mode), so this is
# only a forward-compatibility floor, not a hard requirement.
MIN_PROTOCOL_VERSION = 1

# Highest protocol version this host speaks. A unit publishing a newer version
# may use result codes and statuses this plugin does not know, so H9 refuses it
# (no motion, a named reason) rather than misreading its responses.
MAX_PROTOCOL_VERSION = 3

# Oldest capability schema this host has code for. The schema is additive, so a
# higher number still describes this host's fields; a lower one may describe
# them differently, which H9 refuses.
MIN_CAPABILITY_SCHEMA = 4

# Smallest host-liveness window a unit may ask the host to meet. Klipper's
# ~1 s clock sync must fit at least twice inside the window.
MIN_HOST_WATCHDOG_MS = 2000

# F3: how often the environment (RH, temperature) query is sent. It changes on
# the scale of minutes; the per-cycle telemetry sequence stays untouched.
ENVIRONMENT_POLL_S = 5.0

# The dryer vent loop's tuning (C1 section 4.4, AMS_CAP_DRYER_VENT_LOOP). A
# field sent as 0 keeps the unit's built-in value; `enable` turns the loop on
# (1) or leaves the vents to the unit (0).
DRYER_VENT_TUNING_COMMAND = (
    "ams_dryer_vent_tuning rise_mgm3=%hu flat_mgm3=%hu hold_s=%hu"
    " min_open_s=%hu max_open_s=%hu min_interval_s=%hu max_interval_s=%hu"
    " cooldown_centic=%hu enable=%c")
# Bridge 20 (C1 section 4.4, AMS_CAP_DRYER_SPOOL_ROTATION): the dryer start
# that carries spool rotation. `rotate` 1 has the unit turn its spools while
# it dries; a unit without this command cannot be asked to.
DRYER_START2_COMMAND = (
    "ams_ht_dryer_start2 target_centic=%hu duration_s=%u hold_after=%c"
    " rotate=%c")
# [oams NAME] option -> (wire scale, minimum, maximum), in the wire order. The
# ranges are the unit's own clamps, so a value outside them is a config error
# here instead of a silent change there.
# A dry's vent tuning, kept per unit beside the OpenAMS config so it can be
# sent again after a Cortex Bridge restart (which restarts Klipper too).
DRYER_VENT_FILE = "openams_dryer_vents.json"

DRYER_VENT_OPTIONS = (
    ("dryer_vent_rise", 1000, 0.001, 65.0),        # g/m3 -> mg/m3
    ("dryer_vent_flat", 1000, 0.001, 65.0),        # g/m3 per minute
    ("dryer_vent_hold", 1, 1, 3600),               # s
    ("dryer_vent_min_open", 1, 30, 1800),          # s
    ("dryer_vent_max_open", 1, 30, 1800),          # s
    ("dryer_vent_min_interval", 1, 300, 14400),    # s
    ("dryer_vent_max_interval", 1, 300, 14400),    # s
    ("dryer_cooldown_below", 100, 35.0, 60.0),     # C -> centi-C
)

# From this protocol version the firmware owns per-op liveness: it runs its own
# no-progress watchdog, stops the motors on a stall, and completes the op with
# code OAMS_OP_CODE_TIMEOUT. The host then drops its authoritative op deadline
# and its own stall detection (see Runtime.set_firmware_liveness).
LIVENESS_PROTOCOL_VERSION = 3
# Protocol v4 carries the reducer's complete 32-bit operation generation and
# names both the action and the generation when cancelling a load or unload.
# No released firmware speaks it: the family stays dormant until a firmware
# advertises every v4 shape (and MAX_PROTOCOL_VERSION admits it).
FULL_GEN_PROTOCOL_VERSION = 4

# Only the action enum is resolved dynamically from the dictionary (see
# _resolve_protocol): it is consumed solely here in the driver. The op-code and
# follower-direction enums are shared with the pure reducer (which cannot read
# the dictionary), so those are VALIDATED against the published values rather
# than substituted.

# (published firmware name, host module value) for the enums that flow into the
# pure reducer and must therefore match exactly. The firmware renamed CANCEL ->
# CANCEL_LOAD_SPOOL but kept the value (6).
_VALIDATED_ENUM_NAMES = (
    ("OAMS_OP_CODE_SUCCESS", OAMS_OP_CODE_SUCCESS),
    ("OAMS_OP_CODE_ERROR_UNSPECIFIED", OAMS_OP_CODE_ERROR_UNSPECIFIED),
    ("OAMS_OP_CODE_ERROR_KLIPPER_CALL", OAMS_OP_CODE_ERROR_KLIPPER_CALL),
    ("OAMS_OP_CODE_CANCEL_LOAD_SPOOL", OAMS_OP_CODE_CANCEL),
    ("OAMS_OP_CODE_TIMEOUT", OAMS_OP_CODE_TIMEOUT),
    ("OAMS_FOLLOWER_REVERSE", FOLLOWER_REVERSE),
    ("OAMS_FOLLOWER_FORWARD", FOLLOWER_FORWARD),
)

# PTFE calibration failure messages (below) report this firmware-side bound so
# the user knows the failed calibration ran to firmware's own timeout, not a
# host guess.
OAMS_FIRMWARE_OPERATION_TIMEOUT_SECONDS = 60


class FollowerResult(object):
    """What `set_oams_follower` returns for a request the firmware refused:
    the runtime records the follower as not running (never as confirmed) and
    callers raise `reason`."""

    follower_confirmed = True

    def __init__(self, refused=False, reason=None):
        self.follower_refused = refused
        self.reason = reason


class OAMS(oams_ext.UnitHooks):
    # Class-level defaults so a bare instance (and every pre-v4 code path)
    # behaves as it did before the full-width family existed.
    _use_wide_gen_protocol = False
    _active_action = None
    _active_gen = None
    # The load in flight, while a Busy refusal of it may be held back and the
    # load sent again (_retry_busy_load), and when and how the unit last
    # rewound (_note_rewound).
    _last_load = None
    _rewound = None
    oams_load_spool4_cmd = None
    oams_unload_spool4_cmd = None
    # Host-confirmed toolhead arrival (C1 AMS_CAP_HOST_ARRIVAL_CONFIRM).
    oams_load_arrived_cmd = None
    # Host "toolhead clear" for an unload (C1 AMS_CAP_HOST_UNLOAD_CLEAR).
    oams_unload_clear_cmd = None
    _unload_clear_sent_gen = None
    _arrival_sent_gen = None
    # The firmware's last follower refusal (C1 §4.2) as a readable reason.
    follower_refusal = None
    # A no-fault clear of this unit leaves a running follower running (a
    # Cortex Bridge's slot-light clear; checked live, see the manager's
    # _lanes_keeping_follower). An inline Follower's clear stops it.
    clear_keeps_follower = True
    _follower_reply = None
    # Whether this firmware has confirmed a follower request (a C1 firmware,
    # protocol_version set, always does, C1 §4.2). Only a success counts: a
    # legacy unit (the STM32F072 board) that sends no reply to an accepted
    # request can still refuse one BUSY, and that refusal must not make every
    # later unanswered reverse follower read as unconfirmed.
    _follower_replies_seen = False
    # True while set_oams_follower waits for its reply; a reverse follower
    # failure that arrives outside that wait is the running follower failing.
    _follower_waiting = False
    # The running reverse follower failed after it was acknowledged (the unit
    # stopped pulling back): the reason, until the next follower request or
    # until the manager has raised it (OAMSM_CHECK_STOP, OAMSM_UNLOAD_FILAMENT).
    follower_failed = None
    # The running forward follower failed after it was acknowledged (the unit
    # stopped feeding while the extruder pulls): the reason and a counter, so
    # the manager pauses a print once per failure (voron350, 2026-12-03).
    forward_follower_failed = None
    forward_follower_failures = 0
    # True while a print is paused for a motion fault of this unit: the
    # stale-fault clear after an unload must not clear that one behind the
    # user's back (it is the reason RESUME waits).
    print_fault_hold = False
    # Link status of a device a relaying firmware serves (C1
    # AMS_CAP_LINK_STATUS). None until the firmware has said; only an explicit
    # False means the device is unreachable.
    link_reachable = None
    ams_get_link_status_cmd = None
    # A unit that reads and decodes its spools' tags itself (C1 section 4.7.1,
    # AMS_CAP_TRAY_INFO / AMS_CAP_TRAY_READ): the per-bay summary it last
    # reported, and the two commands. None/empty without the capability.
    ams_tray_read_cmd = None
    ams_get_tray_info_cmd = None
    # A unit that stores a per-bay filament setting (C1 section 4.7.2,
    # AMS_CAP_TRAY_WRITE): the write command, and bay -> the write in flight.
    ams_set_tray_info_cmd = None
    _tray_writes = None
    _tray_write_token = 0
    oams_calibrate_ptfe_length4_cmd = None
    oams_calibrate_hub_hes4_cmd = None
    oams_cancel4_cmd = None

    def __init__(self, config):
        self.printer = config.get_printer()
        self.name = config.get_name()              # full section, e.g. "oams oams1"
        self.reactor = self.printer.get_reactor()
        self.mcu = mcu.get_printer_mcu(self.printer, config.get("mcu", "mcu"))
        # Family controls topology and UI shape. "auto" preserves old AMS1
        # configs before connect, then resolves from firmware-published facts.
        try:
            self.configured_family = ams_family.normalize_family(
                config.get("device_kind", "auto"))
        except ValueError as e:
            raise config.error(str(e))
        self.capabilities = ams_family.profile(self.configured_family)
        self.device_family = self.capabilities["family"]
        self.bay_count = self.capabilities["bays"]
        self.firmware_constants = {}
        self.capability_warnings = []
        # Host fallbacks for firmware without the identity and environment
        # queries (the STM32F072 mainboard): the unit MCU's CAN UUID is its
        # serial, and an optional [oams] environment_sensor names the host
        # [hdc1080] sensor object that supplies the ambience.
        self.environment_sensor_name = config.get("environment_sensor", None)
        self.canbus_uuid = self._read_canbus_uuid(config)


        # FPS lane this unit belongs to (short name). Optional: the manager
        # defaults it to the sole lane when only one FPS exists.
        self.fps_name = config.get("fps", None)

        self.fps_upper_threshold = config.getfloat("fps_upper_threshold")
        self.fps_lower_threshold = config.getfloat("fps_lower_threshold")
        self.fps_is_reversed = config.getboolean("fps_is_reversed")

        self.f1s_hes_on = self._thresholds(config, "f1s_hes_on")
        self.f1s_hes_is_above = config.getboolean("f1s_hes_is_above")
        self.hub_hes_on = self._thresholds(config, "hub_hes_on")
        self.hub_hes_is_above = config.getboolean("hub_hes_is_above")
        # 0 is allowed so a fresh machine can boot and run
        # OAMS_CALIBRATE_PTFE_LENGTH; the runout logic guards an uncalibrated
        # (<= 0) length rather than rejecting it here.
        self.filament_path_length = config.getfloat("ptfe_length")
        self._configure_ptfe_lengths(config)
        self._configure_spool_links(config)
        self.oams_idx = config.getint("oams_idx")

        self.kd = config.getfloat("kd", 0.0)
        self.ki = config.getfloat("ki", 0.0)
        self.kp = config.getfloat("kp", 6.0)
        self.current_kp = config.getfloat("current_kp", 0.375)
        self.current_ki = config.getfloat("current_ki", 0.0)
        self.current_kd = config.getfloat("current_kd", 0.0)
        self.fps_target = config.getfloat(
            "fps_target", 0.5, minval=0.0, maxval=1.0,
            above=self.fps_lower_threshold, below=self.fps_upper_threshold)
        self.current_target = config.getfloat(
            "current_target", 0.3, minval=0.1, maxval=0.4)
        self.dryer_vent_tuning = self._read_dryer_vent_tuning(config)

        # Index of the spool currently loaded through the hub (0..3), or None.
        # This is the driver's own firmware mirror, kept in step with the
        # commands this unit issues (see _apply_action_status).
        self.current_spool = None
        self._pending_bay = None

        # Protocol contract resolved at connect (see _resolve_protocol).
        self.protocol_version = None
        # H9: non-None when the connect-time guard refused this unit, and the
        # window the firmware asked the host to meet (None when unpublished).
        self.connect_refusal = None
        # H9c: non-None once the unit's host-communication watchdog fired;
        # the unit deconfigured itself and only FIRMWARE_RESTART recovers it.
        self.session_lost = None
        self.host_watchdog_ms = None
        # H9d: reactor time of the last unsolicited stats frame from this unit
        # (C1 §6.2). Silence longer than the unit's host watchdog marks it
        # unreachable; None until the first frame.
        self.last_stats_time = None
        # Action-enum values used to interpret oams_action_status; start at the
        # module fallbacks, overwritten from the dictionary when published.
        self.status_loading = OAMS_STATUS_LOADING
        self.status_unloading = OAMS_STATUS_UNLOADING
        self.status_calibrating = OAMS_STATUS_CALIBRATING
        self.status_error = OAMS_STATUS_ERROR

        # Generation-matched protocol (oams_cmd_*2 / oams_action_status2). When
        # the firmware advertises the *2 commands, the gen rides on the wire and
        # the firmware echoes it, so completions are matched authoritatively.
        self._use_gen_protocol = False
        # Legacy fallback: FIFO of op_gen values for ops whose completion has
        # not arrived yet. The firmware answers ops in order and (pre-*2) does
        # not echo a correlation id, so pairing replies with the OLDEST pending
        # gen keeps a late reply from a timed-out op off its retry. Unused once
        # the *2 protocol is active.
        self._gen_queue = deque()

        # Firmware command handles (resolved at klippy:connect; None until then).
        self.oams_load_spool_cmd = None
        self.oams_unload_spool_cmd = None
        self.oams_load_spool_cancel_cmd = None
        self.oams_follower_cmd = None
        self.oams_calibrate_ptfe_length_cmd = None
        self.oams_calibrate_hub_hes_cmd = None
        self.oams_pid_cmd = None
        self.oams_current_pid_cmd = None
        self.oams_set_led_error_cmd = None
        self.oams_spool_query_spool_cmd = None
        # Generation-matched (*2) command handles; None unless the firmware
        # advertises them (set in handle_connect).
        self.oams_load_spool2_cmd = None
        self.oams_unload_spool2_cmd = None
        self.oams_calibrate_ptfe_length2_cmd = None
        self.oams_calibrate_hub_hes2_cmd = None
        # The PTFE calibration with a limit for the feed (max_clicks), on a
        # unit that measures its path by its own odometer (C1 4.4.1).
        self.oams_calibrate_ptfe_length3_cmd = None
        self._ptfe_calibration_max_clicks = None
        # True while a PTFE calibration of this unit is in flight: the
        # manager confirms its arrival like a load's (host-arrival units).
        self.ptfe_calibrating = False
        # bay -> the path the unit measured on its last load, in millimetres
        # (C1 AMS_CAP_ARRIVAL_DISTANCE).
        self.measured_path_mm = {}
        # F9: the atomic load (programs the PTFE length and requests the load
        # in one command); looked up on its own so a firmware that advertises
        # the *2 set but not this one keeps the separate length write.
        self.oams_load_spool3_cmd = None
        self.ams_ht_dryer_start_cmd = None
        self.ams_ht_dryer_start2_cmd = None
        self.ams_ht_dryer_stop_cmd = None
        self.ams_dryer_vent_tuning_cmd = None
        self.ams_ht_clear_fault_cmd = None
        # The shared AMS HT/AMS2 status commands are fire-and-report, not queries.
        # They are feature-detected after identify and polled round-robin only
        # when available; motion/follower control remains entirely in firmware.
        self._telemetry_commands = {}
        self._telemetry_timer = None
        self._telemetry_index = 0
        self._telemetry = {}
        # The 24-digit unit serial from the identity query, or None when the
        # firmware does not answer it.
        self.unit_serial = None
        # Startup state must not be inferred from zero-initialized HES arrays.
        # The manager waits for this flag before its one-time hardware resync.
        self.hardware_snapshot_ready = False

        # S4b: the RFID tag reader service. Built for every unit (an OpenAMS 1
        # mainboard's [mfrc522] hands its reads and removals into it, C2
        # §4.6; a unit that decodes its own tags reports them, C1 §4.7.1).
        self.tags = {}
        self.tag_reader = (self._ext_tag_reader_class()
                           or oams_tags.TagReader)(self)
        self._tray_writes = {}


        # Live telemetry.
        self.fps_value = 0.0
        self.i_value = 0.0
        self.encoder_clicks = 0
        self.f1s_hes_value = [0, 0, 0, 0]
        self.hub_hes_value = [0, 0, 0, 0]

        # Completion signalling. Only written on the reactor thread: the serial
        # reader thread marshals every action-status message onto the reactor via
        # register_async_callback (see _action_status_received), and the sentinel
        # action_status is published last so a waiter sees a settled code.
        self.action_status = None
        self.action_status_code = None
        self.action_status_value = None

        # Set by the manager via bind_runtime(); turns firmware replies into store
        # actions. None when running the low-level commands standalone.
        self.runtime = None
        self.on_action_complete = None

        self._register_response(
            self._action_status_received,
            "oams_action_status action=%c code=%c value=%u")
        self._register_response(
            self._oams_cmd_stats,
            "oams_cmd_stats fps_value=%u hub_hes_value_0=%c hub_hes_value_1=%c"
            " hub_hes_value_2=%c hub_hes_value_3=%c f1s_hes_value_0=%c"
            " f1s_hes_value_1=%c f1s_hes_value_2=%c f1s_hes_value_3=%c"
            " encoder_clicks=%u")
        self._register_response(
            self._oams_cmd_current_stats,
            "oams_cmd_current_status current_value=%u")
        self.mcu.register_config_callback(self._build_config)

        self.register_commands()
        self.printer.register_event_handler("klippy:connect", self.handle_connect)

        self.printer.register_event_handler("klippy:ready",
                                            self._handle_ready)
        self.printer.register_event_handler("klippy:disconnect",
                                            self._handle_disconnect)
        self._ext_init(config)
    # ------------------------------------------------------- runtime binding

    @staticmethod
    def _thresholds(config, option):
        values = [float(x.strip()) for x in config.get(option).split(",")]
        if len(values) == 1:
            values *= 4
        if len(values) != 4:
            raise config.error("%s requires one value (single-bay AMS HT) or"
                               " four comma-separated values" % option)
        return values

    def bind_runtime(self, runtime, fps_name):
        """Called by the manager so firmware replies feed the store."""
        self.runtime = runtime
        self.fps_name = fps_name
        self.on_action_complete = (
            lambda code, value, gen: runtime.dispatch(
                S.OpCompleted(fps_name, code, value, gen=gen,
                              reason=self._failure_reason(code, value),
                              fault=(None if code == OAMS_OP_CODE_SUCCESS
                                     else self._latched_fault_text()))))

    def _rewind_step(self):
        """The step a calibration needs before it can run again while this
        unit's filament is still past its hub ("" when it is not): the
        calibration is refused until that bay is rewound."""
        bays = self._bays_past_hub()
        if not bays:
            return ""
        return ("rewind the filament still past its hub with OAMS_UNLOAD_SPOOL"
                " OAMS=%d%s, " % (self.oams_idx,
                                  "" if len(bays) == 1
                                  else " SPOOL=<bay>"))

    def _latched_fault_names(self):
        """The names of the faults the unit reports latched, from its domain
        telemetry; empty when none is latched or known."""
        domain = (getattr(self, "_telemetry", None) or {}).get("domain") or {}
        return [domain.get("%s_fault_name" % kind)
                for kind in ("motion", "system", "dryer")
                if domain.get("%s_fault" % kind)
                and domain.get("%s_fault_name" % kind) not in (None, "none")]

    def _latched_fault_text(self):
        """The unit's latched fault with its recovery hint, from the domain
        telemetry (C2 section 5.7); None when nothing is latched or known."""
        domain = (getattr(self, "_telemetry", None) or {}).get("domain") or {}
        names = []
        for kind in ("motion", "system", "dryer"):
            name = domain.get("%s_fault_name" % kind)
            if domain.get("%s_fault" % kind) and name and name != "none":
                names.append(name)
        if not names:
            return None
        return ("the unit reports fault %s; Clear errors (OAMSM_CLEAR_ERRORS)"
                " clears it" % ", ".join(names))

    # ------------------------------------------------------------------ status

    def get_status(self, eventtime):
        return self.get_webhook_status()

    @property
    def supports_native_operations(self):
        """True when exact 32-bit starts and generation-scoped cancellation
        are available (the complete protocol-v4 family was selected)."""
        return (self._use_wide_gen_protocol
                and self.protocol_version is not None
                and self.protocol_version >= FULL_GEN_PROTOCOL_VERSION)

    @property
    def firmware_owns_liveness(self):
        """True when this unit's firmware runs its own per-op no-progress
        watchdog (protocol >= 3), so the host need not impose its own deadline."""
        return (self.protocol_version is not None
                and self.protocol_version >= LIVENESS_PROTOCOL_VERSION)

    @property
    def connected(self):
        """True once the firmware commands resolved at connect."""
        return self.oams_load_spool_cmd is not None

    @property
    def ptfe_how(self):
        """How this unit's PTFE length is set (oams_state.PTFE_*): measured by
        the unit (OAMS_CALIBRATE_PTFE_LENGTH), or by the user; a Cortex Bridge
        unit's millimetres are converted with the bridge tool."""
        caps = getattr(self, "capabilities", None) or {}
        if caps.get("ptfe_calibration"):
            return S.PTFE_CALIBRATE
        if caps.get("build_version") == "cortex-bridge":
            return S.PTFE_CORTEX_BRIDGE
        return S.PTFE_MEASURE

    @property
    def path_length_mm(self):
        """Filament path from the hub HES to the extruder in millimetres (the
        unit LaneWorld.path_len carries). ptfe_length is calibrated in encoder
        clicks; 0 stays 0 so the uncalibrated-runout guard still fires."""
        return getattr(self, "_selected_path_length", self.filament_path_length) / FILAMENT_PATH_LENGTH_FACTOR

    def _configure_ptfe_lengths(self, config):
        # Missing bay overrides retain the existing shared-length behavior.
        self.ptfe_lengths = [config.getfloat(
            "ptfe_length_%d" % bay, None, minval=0., maxval=4294967295.)
            for bay in range(self.bay_count)]
        self._selected_path_length = self.filament_path_length
        self._selected_ptfe_bay = None

    def _configure_spool_links(self, config):
        """H3: the bay↔spool links persisted in this [oams ...] section
        (spool_id_<bay>, link_source_<bay>; C3 OAMSM_SET_BAY_SPOOL)."""
        links = []
        for bay in range(self.bay_count):
            spool_id = config.getint("spool_id_%d" % bay, None, minval=1)
            source = config.get("link_source_%d" % bay, None)
            if spool_id is None:
                # Unlinked bays ignore any stale link_source.
                links.append((None, "none"))
                continue
            if source is None:
                source = "manual"
            elif source not in ("tag", "manual"):
                raise config.error(
                    "link_source_%d must be 'tag' or 'manual'" % bay)
            links.append((spool_id, source))
        self.bay_links = links

    def bay_link(self, bay):
        """(spool_id, link_source) for one bay; (None, "none") when unlinked."""
        links = getattr(self, "bay_links", None)
        if links is None or not 0 <= bay < len(links):
            return (None, "none")
        return links[bay]

    def set_bay_link(self, bay, spool_id, source):
        """Set (spool_id >= 1, source "tag"/"manual") or clear (spool_id None)."""
        if not hasattr(self, "bay_links"):
            self.bay_links = [(None, "none")] * self.bay_count
        if spool_id is None:
            self.bay_links[bay] = (None, "none")
            return
        if spool_id < 1:
            raise ValueError("spool_id must be >= 1 or None")
        if source not in ("tag", "manual"):
            raise ValueError("link source must be 'tag' or 'manual'")
        self.bay_links[bay] = (spool_id, source)

    def bay_filament(self, bay):
        """The working copy of one bay's filament, or None: ``{"material",
        "temp_c", "source"}`` (C2 §4.5). Memory only (C3 §4): a restart
        forgets it and the component pushes it again."""
        values = getattr(self, "bay_filaments", None)
        if values is None or not 0 <= bay < len(values) or values[bay] is None:
            return None
        return dict(values[bay])

    def bay_remaining_pct(self, bay):
        """The spool's remaining percent (0-100) pushed with the bay's
        filament, or None. Memory only, like ``bay_filament``; published
        only in ``openams_screen`` (C2 §6a), never in this unit's status."""
        values = getattr(self, "bay_remaining", None)
        if values is None or not 0 <= bay < len(values):
            return None
        return values[bay]

    def set_bay_filament(self, bay, material, temp_c, source,
                         remaining_pct=None):
        """Set what a bay holds (material, temp_c and/or the spool's
        remaining percent), or clear it.

        Never persisted: this is the operating copy ``openams_spoolman``
        pushes, so the values survive only as long as Klipper does. A clear
        (material and temp_c None) keeps only a remaining percent given with
        it; the clearing call ``(bay, None, None, None)`` forgets it too.
        """
        if not hasattr(self, "bay_filaments"):
            self.bay_filaments = [None] * self.bay_count
        if not hasattr(self, "bay_remaining"):
            self.bay_remaining = [None] * self.bay_count
        if remaining_pct is not None and not 0 <= remaining_pct <= 100:
            raise ValueError("remaining_pct must be 0-100 or None")
        clear = material is None and temp_c is None
        if not clear and source not in ("spool", "table"):
            raise ValueError("filament source must be 'spool' or 'table'")
        self.bay_remaining[bay] = remaining_pct
        if clear:
            self.bay_filaments[bay] = None
            return
        self.bay_filaments[bay] = {"material": material,
                                   "temp_c": temp_c, "source": source}

    # Families whose bays all leave through one outlet, past the unit's own
    # hub: a bay's path to the toolhead is the unit's path, so one
    # calibration and one ptfe_length serve every bay. An OpenAMS 1 is an
    # AMS 1 with another mainboard and counts too; a unit of no known family
    # keeps ptfe_length_<bay>.
    SHARED_PATH_FAMILIES = ("ams1", "ams2")

    def _bays_share_path(self):
        """True when every bay of this unit has the same path to the
        toolhead: a single-bay unit, or an AMS 1 or AMS 2 Pro."""
        caps = getattr(self, "capabilities", None) or {}
        return (getattr(self, "bay_count", 1) == 1
                or caps.get("family") in self.SHARED_PATH_FAMILIES)

    def _ptfe_option(self, bay):
        """The option a measured path for `bay` is saved as."""
        return "ptfe_length" if self._bays_share_path() else "ptfe_length_%d" % bay

    def _ptfe_length_for_bay(self, bay):
        """The effective PTFE length (encoder clicks) for a bay: its own
        ptfe_length_<bay> override when set, else the shared ptfe_length. None
        when the unit declares neither (a bare/legacy driver has no length to
        send)."""
        lengths = getattr(self, "ptfe_lengths", [])
        value = lengths[bay] if 0 <= bay < len(lengths) else None
        if value is not None:
            return value
        return getattr(self, "filament_path_length", None)

    def protocol_summary(self):
        """One-line protocol description for SELFTEST."""
        parts = ["protocol=%s" % (self.protocol_version
                                  if self.protocol_version is not None
                                  else "legacy")]
        if self._use_gen_protocol:
            parts.append("gen-matched")
        if self._use_wide_gen_protocol:
            parts.append("32-bit")
        if self.firmware_owns_liveness:
            parts.append("fw-liveness")
        return ", ".join(parts)

    def is_bay_ready(self, bay_index):
        return bool(self.f1s_hes_value[bay_index])

    def spool_label(self, bay):
        """This unit's spool at `bay` as a sentence names it: "oams2 Spool 3"
        (the unit's config name, the 1-based position)."""
        return S.spool_name(self.name.split()[-1], bay)

    def bay_loadable(self, bay_index):
        """Whether the manager may attempt a LOAD on this bay. An AMS unit
        has its own f1s (BAY) sensor per bay."""
        return bool(self.f1s_hes_value[bay_index])

    def is_bay_loaded(self, bay_index):
        return bool(self.hub_hes_value[bay_index])

    def get_spool_status(self, bay_index):
        return self.f1s_hes_value[bay_index]

    def get_current(self):
        return self.i_value

    def stats(self, eventtime):
        return (False,
                "OAMS[%s]: current_spool=%s fps_value=%s"
                " f1s_hes_value_0=%d f1s_hes_value_1=%d f1s_hes_value_2=%d"
                " f1s_hes_value_3=%d hub_hes_value_0=%d hub_hes_value_1=%d"
                " hub_hes_value_2=%d hub_hes_value_3=%d kp=%d ki=%d kd=%d"
                " encoder_clicks=%d i_value=%.2f"
                % (self.oams_idx, self.current_spool, self.fps_value,
                   self.f1s_hes_value[0], self.f1s_hes_value[1],
                   self.f1s_hes_value[2], self.f1s_hes_value[3],
                   self.hub_hes_value[0], self.hub_hes_value[1],
                   self.hub_hes_value[2], self.hub_hes_value[3],
                   self.kp, self.ki, self.kd, self.encoder_clicks,
                   self.i_value))

    def _supported_actions(self):
        def op_command(legacy_name, matched_name):
            wide = {"oams_load_spool2_cmd": "oams_load_spool4_cmd",
                    "oams_unload_spool2_cmd": "oams_unload_spool4_cmd",
                    "oams_calibrate_ptfe_length2_cmd":
                        "oams_calibrate_ptfe_length4_cmd",
                    "oams_calibrate_hub_hes2_cmd":
                        "oams_calibrate_hub_hes4_cmd"}
            name = (wide[matched_name] if self._use_wide_gen_protocol
                    else matched_name if getattr(self, "_use_gen_protocol", False)
                    else legacy_name)
            return getattr(self, name, None)

        actions = ["clear_errors"]
        motion = self.capabilities.get("normal_motion", True)
        if motion and op_command("oams_load_spool_cmd", "oams_load_spool2_cmd") is not None:
            actions.append("load")
        if motion and op_command("oams_unload_spool_cmd", "oams_unload_spool2_cmd") is not None:
            actions.append("unload")
        if motion and getattr(self, "oams_follower_cmd", None) is not None:
            actions.append("follower")
        if (motion and self.device_family == "ams1"
                and getattr(self, "oams_pid_cmd", None) is not None
                and getattr(self, "oams_current_pid_cmd", None) is not None):
            actions.append("configure_pid")
        if (motion and self.capabilities.get("ptfe_calibration")
                and op_command("oams_calibrate_ptfe_length_cmd",
                               "oams_calibrate_ptfe_length2_cmd") is not None):
            actions.append("calibrate_ptfe")
        if (motion and self.capabilities.get("hub_hes_calibration")
                and op_command("oams_calibrate_hub_hes_cmd",
                               "oams_calibrate_hub_hes2_cmd") is not None):
            actions.append("calibrate_hub_hes")
        # Dryer actions are offered only by a unit whose firmware reports a
        # dryer; a dictionary that still lists the commands does not make a
        # dryer-less unit able to run one.
        dryer = bool(self.capabilities.get("dryer", True))
        if (dryer and self.capabilities.get("heater_control", True)
                and self.ams_ht_dryer_start_cmd is not None
                and self._adapter_status() is not False
                and not self._dryer_heating()
                and self._dryer_blocked_by_load() is None):
            actions.append("dryer_start")
        if (dryer and "dryer_start" in actions
                and self._dryer_can_rotate()
                and self._dryer_rotation_blocked_by_load() is None
                and not self._print_active()):
            # The dryer start may turn the spools (ROTATE=1): a UI offers
            # the choice only where this is listed.
            actions.append("dryer_rotate")
        if dryer and self.ams_ht_dryer_stop_cmd is not None:
            actions.append("dryer_stop")
        if self.ams_ht_clear_fault_cmd is not None:
            actions.append("clear_fault")
        if (getattr(self, "ams_get_tray_info_cmd", None) is not None
                and getattr(self, "ams_tray_read_cmd", None) is not None):
            # A unit that decodes its own tags: a read only if it takes one.
            actions.append("rfid_scan")
        elif (getattr(self, "tag_reader", None) is not None
                and self.tag_reader.has_host_reader()
                and self.capabilities.get("rfid", True)):
            # Host-driven readers ([mfrc522]): OAMS_RFID_SCAN BAY= re-reads.
            actions.append("rfid_scan")
        return self._ext_actions(actions)

    @staticmethod
    def _length_mm(length):
        """A PTFE length in encoder clicks as millimetres; 0 when no positive
        length is configured (the C2 schema's `path_length_mm` is always a
        number, and `calibration.state` says "uncalibrated" in that case)."""
        if length is None or length <= 0:
            return 0.0
        return length / FILAMENT_PATH_LENGTH_FACTOR

    @staticmethod
    def _length_state(length):
        return ("configured" if length is not None and length > 0
                else "uncalibrated")

    def _calibration_status(self):
        """The unit's shared PTFE length state and length in millimetres. A
        unit with no shared ptfe_length whose bays all have their own
        ptfe_length_<bay> (a config left from per-bay calibration; nothing
        migrates it) is calibrated too, with the longest of them."""
        length = getattr(self, "filament_path_length", None)
        if self._length_state(length) == "uncalibrated":
            bays = [self._ptfe_length_for_bay(bay)
                    for bay in range(getattr(self, "bay_count", 0))]
            if bays and all(self._length_state(value) == "configured"
                            for value in bays):
                length = max(bays)
        state = self._length_state(length)
        if (state == "configured"
                and self.action_status == getattr(self, "status_calibrating", None)):
            state = "calibrating"
        return {"state": state, "path_length_mm": self._length_mm(length)}

    @staticmethod
    def _read_canbus_uuid(config):
        """The CAN UUID of this unit's MCU from its [mcu NAME] section, or
        None (a USB or serial MCU has none)."""
        try:
            mcu_name = config.get("mcu", "mcu")
            section = "mcu" if mcu_name == "mcu" else "mcu " + mcu_name
            uuid = config.getsection(section).get("canbus_uuid", None)
        except Exception:
            return None
        uuid = None if uuid is None else str(uuid).strip()
        return uuid or None

    _ENV_SENSOR_PREFIXES = ("", "hdc1080 ", "aht3x ", "temperature_sensor ")

    def _find_environment_sensor(self):
        """The host sensor object for the environment fallback, or None.

        `environment_sensor` names the printer object (a bare name also
        matches its `hdc1080`, `aht3x` or `temperature_sensor` object). With
        no option, the sole HDC1080 object is used; none or several leave the
        unit without a reading (several log once, since the choice is the
        owner's)."""
        printer = getattr(self, "printer", None)
        if printer is None:
            return None
        name = getattr(self, "environment_sensor_name", None)
        try:
            if name:
                for prefix in self._ENV_SENSOR_PREFIXES:
                    obj = printer.lookup_object(prefix + name, None)
                    if obj is not None:
                        return obj
                return None
            found = [obj for key, obj in printer.lookup_objects()
                     if type(obj).__name__ == "HDC1080"
                     or str(key).startswith("hdc1080 ")]
        except Exception:
            return None
        if len(found) > 1 and not getattr(self, "_env_ambiguous_logged", False):
            self._env_ambiguous_logged = True
            logging.warning(
                "OAMS[%s]: %d [hdc1080] sensors and no environment_sensor"
                " option; set environment_sensor to choose one",
                self.oams_idx, len(found))
        return found[0] if len(found) == 1 else None

    def _host_environment_status(self):
        """The environment from a host HDC1080 sensor, for a unit whose
        firmware has no environment query; None when there is no usable
        reading (a sensor that has not sampled, or that reports its dead
        0.0/0.0, is not a reading)."""
        sensor = self._find_environment_sensor()
        if sensor is None:
            return None
        try:
            reading = sensor.get_status(self.reactor.monotonic())
            temp = float(reading["temperature"])
            humidity = float(reading["humidity"])
        except Exception:
            return None
        if temp == 0.0 and humidity == 0.0:
            return None
        return {"temp_c": temp, "rh_pct": max(0.0, min(100.0, humidity)),
                "source": "hdc1080"}

    def _environment_status(self):
        """F3 (C1 §5.4): the unit's ambience, or None when it has no reading.
        Firmware without the environment query falls back to the host
        sensor."""
        if getattr(self, "_environment_cmd", None) is None:
            if "environment" not in self._telemetry:
                return self._host_environment_status()
        data = self._telemetry.get("environment")
        if not data or not data.get("valid"):
            return None
        return {
            "temp_c": data["temperature_centic"] / 100.0,
            "rh_pct": data["rh_centipercent"] / 100.0,
            "source": "firmware",
        }

    def _adapter_status(self):
        """H6 (C2 §4.7): whether the dryer's power adapter is connected;
        ``None`` where the unit does not report it."""
        return self._ext_adapter_status()

    def _dryer_status(self):
        """The v2 dryer projection, or None when the unit has no dryer."""
        if not self.capabilities.get("dryer"):
            return None
        data = self._telemetry.get("dryer", {})
        heater = data.get("heater_permille")
        fan = data.get("fan_permille")
        if not self._heater_duty_reported():
            heater = fan = None          # zeros that measure nothing
        status = {
            "state": data.get("state_name", "unknown"),
            "target_c": data.get("target_c"),
            "remaining_s": data.get("remaining_s"),
            "heater_pct": None if heater is None else heater / 10,
            "fan_pct": None if fan is None else fan / 10,
            "fault": data.get("fault_name", "none"),
            "adapter": self._adapter_status(),
            # True while a loaded lane keeps this unit from drying (a unit
            # reporting AMS_CAP_DRYER_REQUIRES_UNLOADED, an AMS 2 Pro): the
            # reason dryer_start is withheld, so a UI can say "unload first".
            "unload_first": self._dryer_blocked_by_load() is not None,
        }
        if self.capabilities.get("dryer_vent_loop"):
            humidity = data.get("humidity_gm3")
            status["vent"] = {
                "position": data.get("vent_position_name", "unknown"),
                "purging": bool(data.get("purging")),
                "ah_gm3": humidity if humidity else None,
            }
        return status

    def _note_f1s(self, values, now):
        """Store an F1S snapshot and remember a fresh spool presence edge.

        The firmware positions a freshly inserted spool on its own.  This runs
        on the receive path before the snapshot is published, comparing against
        the previous values so a 0 -> non-zero transition is recorded as the
        moment positioning may have started (H16). Every rise or fall also
        tells the RFID reader service (C2 §4.6, S4b) about an insertion or a
        removal; that scheduling defers itself off this thread.
        """
        # Serial thread: never raise here, or the unit's stats stop.
        previous = getattr(self, "f1s_hes_value", None) or []
        self.f1s_hes_value = list(values)
        if not getattr(self, "hardware_snapshot_ready", False):
            return
        edge = None
        tag_reader = getattr(self, "tag_reader", None)
        for bay in range(min(len(values), len(previous))):
            if not previous[bay] and values[bay]:
                edge = bay
                if tag_reader is not None:
                    tag_reader.note_ready_rise(bay, now)
            elif previous[bay] and not values[bay] and tag_reader is not None:
                tag_reader.note_ready_fall(bay)
        if edge is not None:
            self._position_edge = (edge, now)

    def positioning_bays(self, now=None):
        """Bay indices the firmware is currently positioning (H16).

        A presence edge counts as positioning from the moment it is seen until
        a domain sample taken after the edge reports the unit is not
        positioning.  The domain telemetry is polled about once per cycle, so
        the edge time also caps the pending window when no sample arrives.
        """
        if now is None:
            now = self.reactor.monotonic()
        if (getattr(self, "capabilities", None) or {}).get(
                "normal_motion") is False:
            return frozenset()
        edge = getattr(self, "_position_edge", None)
        domain = (getattr(self, "_telemetry", None) or {}).get("domain") or {}
        if domain.get("motion_state_name") == "positioning":
            if edge is not None:
                return frozenset((edge[0],))
            return frozenset(
                bay for bay, present in enumerate(self.f1s_hes_value) if present)
        if edge is not None:
            timestamp = domain.get("timestamp")
            if (timestamp is None or timestamp < edge[1]) and \
                    now - edge[1] < 3.0:
                return frozenset((edge[0],))
        return frozenset()

    def _bay_status_entry(self, bay, ready, loaded):
        """One bay entry of the v2 status, with its own calibration fields."""
        length = self._ptfe_length_for_bay(bay)
        spool_id, link_source = self.bay_link(bay)
        entry = {"index": bay, "ready": ready, "loaded": loaded}
        entry.update({
            "calibrated": length is not None and length > 0,
            "calibration_state": self._length_state(length),
            "path_length_mm": self._length_mm(length),
            "positioning": bay in self.positioning_bays(),  # H16
            "spool_id": spool_id,
            "link_source": link_source,
            "tag": (getattr(self, "tags", None) or {}).get(bay),  # C2 §4.6
            "spool_hint": None,  # D6
            "filament": self.bay_filament(bay),  # C2 §4.5
        })
        if (getattr(self, "capabilities", None) or {}).get("arrival_distance"):
            # C2: the path the unit measured on its last load or calibration
            # of this bay, in millimetres; null until it has measured one.
            measured = (getattr(self, "measured_path_mm", None) or {}).get(bay)
            entry["measured_path_mm"] = (round(measured, 1)
                                         if measured is not None else None)
        tag_reader = getattr(self, "tag_reader", None)
        if tag_reader is not None and tag_reader.attributes():
            # C2 §4.5: on a unit whose reads the host attributes, the bay's
            # attribution state (a candidate is never published in `tag`).
            entry["tag_state"] = tag_reader.tag_state_for(bay)
        return entry

    def _published_capabilities(self):
        """The capabilities as published: the attached readers' real
        coverage (C2 §4.4.1 ``rfid_coverage``) over the profile's default."""
        caps = dict(self.capabilities)
        tag_reader = getattr(self, "tag_reader", None)
        if tag_reader is not None and tag_reader.has_host_reader():
            caps["rfid_coverage"] = tag_reader.coverage()
        return caps

    def get_webhook_status(self):
        tag_reader = getattr(self, "tag_reader", None)
        if tag_reader is not None and hasattr(tag_reader, "settle"):
            # A published tag status reflects the restored attribution.
            tag_reader.settle()
        f1s, hub = self.f1s_hes_value, self.hub_hes_value
        return self._ext_status({
            "schema_version": 1,
            "current_spool": self.current_spool,
            "oams_idx": self.oams_idx,
            "connected": self.connected,
            "fps_value": self.fps_value,
            "fps_upper_threshold": self.fps_upper_threshold,
            "fps_lower_threshold": self.fps_lower_threshold,
            "f1s_hes_value": list(f1s[:self.bay_count]),
            "hub_hes_value": list(hub[:self.bay_count]),
            "fps_target": self.fps_target,
            "current_kp": self.current_kp,
            "current_ki": self.current_ki,
            "current_kd": self.current_kd,
            "current_target": self.current_target,
            "f1s_hes_value_0": f1s[0], "f1s_hes_value_1": f1s[1],
            "f1s_hes_value_2": f1s[2], "f1s_hes_value_3": f1s[3],
            "hub_hes_value_0": hub[0], "hub_hes_value_1": hub[1],
            "hub_hes_value_2": hub[2], "hub_hes_value_3": hub[3],
            "kp": self.kp, "ki": self.ki, "kd": self.kd,
            "encoder_clicks": self.encoder_clicks, "i_value": self.i_value,
            "protocol_version": self.protocol_version,
            "gen_matched_protocol": self._use_gen_protocol,
            "family": self.device_family,
            "bay_count": self.bay_count,
            "capabilities": self._published_capabilities(),
            "capability_warnings": list(self.capability_warnings),
            "identity": {
                "serial": getattr(self, "unit_serial", None),
                "firmware": self.capabilities.get("firmware_version"),
                "board": self.capabilities.get("board_name"),
            },
            "calibration": self._calibration_status(),
            "environment": self._environment_status(),
            "dryer": self._dryer_status(),
            "faults": [],
            "follower_uncertain": False,
            "bays": [
                self._bay_status_entry(i, bool(f1s[i]), bool(hub[i]))
                for i in range(self.bay_count)
            ],
            "telemetry": dict(self._telemetry),
            "supported_actions": self._supported_actions(),
        })

    # -------------------------------------------------------------- connection

    def handle_connect(self):
        try:
            self._resolve_protocol()
            self.oams_ptfe_length_cmd = self.mcu.lookup_command(
                "config_oams_ptfe length=%u")
            self.oams_load_spool_cmd = self.mcu.lookup_command(
                "oams_cmd_load_spool spool=%c")
            self.oams_unload_spool_cmd = self.mcu.lookup_command(
                "oams_cmd_unload_spool")
            try:
                self.oams_load_spool_cancel_cmd = self.mcu.lookup_command(
                    "oams_cmd_load_spool_cancel")
            except Exception as e:
                logging.warning("OAMS: load-spool-cancel command unavailable"
                                " (update firmware): %s", e)
            self.oams_follower_cmd = self.mcu.lookup_command(
                "oams_cmd_follower enable=%c direction=%c")
            self.oams_calibrate_ptfe_length_cmd = self.mcu.lookup_command(
                "oams_cmd_calibrate_ptfe_length spool=%c")
            self.oams_calibrate_hub_hes_cmd = self.mcu.lookup_command(
                "oams_cmd_calibrate_hub_hes spool=%c")
            if self.capabilities.get("runtime_pid_tuning", True):
                self.oams_pid_cmd = self.mcu.lookup_command(
                    "oams_cmd_pid kp=%u ki=%u kd=%u target=%u")
                try:
                    self.oams_current_pid_cmd = self.mcu.lookup_command(
                        "oams_cmd_current_pid kp=%u ki=%u kd=%u target=%u")
                except Exception as e:
                    self.oams_current_pid_cmd = None
                    logging.info(
                        "OAMS: rewind-current PID command unavailable: %s", e)
            else:
                self.oams_pid_cmd = None
                self.oams_current_pid_cmd = None
                logging.info(
                    "OAMS[%s]: firmware owns its runtime control gains",
                    self.oams_idx)
            if self.capabilities.get("error_led_control", True):
                self.oams_set_led_error_cmd = self.mcu.lookup_command(
                    "oams_set_led_error idx=%c value=%c")
            else:
                self.oams_set_led_error_cmd = None
                logging.info(
                    "OAMS[%s]: firmware does not expose host error-LED control",
                    self.oams_idx)
            cmd_queue = self.mcu.alloc_command_queue()
            self.oams_spool_query_spool_cmd = self.mcu.lookup_query_command(
                "oams_cmd_query_spool", "oams_query_response_spool spool=%u",
                cq=cmd_queue)
            self._setup_ams_ht_telemetry()
            self._detect_gen_protocol()
            self._detect_atomic_load()
            self._detect_arrival_confirm()
            self._detect_unload_clear()
            self._detect_link_status()
            self._detect_tray_info()
            self._detect_tray_write()
            self.clear_errors()
        except Exception as e:
            logging.exception("OAMS: failed to initialize commands: %s", e)

    def _resolve_protocol(self):
        """Read the firmware-published protocol contract from the data
        dictionary. Everything is optional: absent keys keep the built-in
        defaults so old firmware (which publishes nothing) still works."""
        consts = {}
        get_constants = getattr(self.mcu, "get_constants", None)
        if get_constants is None:
            # Should not happen on a real Klipper MCU, but never assume.
            logging.warning("OAMS[%s]: MCU has no get_constants(); assuming"
                            " legacy protocol", self.oams_idx)
        else:
            try:
                consts = get_constants() or {}
            except Exception:
                logging.exception("OAMS[%s]: reading firmware constants failed;"
                                  " assuming legacy protocol", self.oams_idx)
        # Distinguish "no OAMS_* published at all" (legacy firmware) from "some
        # published" so a misconfigured/partial dictionary is diagnosable.
        oams_keys = sorted(k for k in consts if k.startswith("OAMS_"))
        logging.info("OAMS[%s]: firmware published %d OAMS_* constant(s)%s",
                     self.oams_idx, len(oams_keys),
                     "" if not oams_keys else ": " + ", ".join(oams_keys))

        # A malformed value (e.g. a string) must degrade to the built-in
        # default, never raise: an exception here would abort handle_connect
        # and leave the whole unit without its firmware commands.
        def int_const(name, default):
            value = consts.get(name, default)
            try:
                return int(value)
            except (TypeError, ValueError):
                logging.warning("OAMS[%s]: ignoring non-integer firmware"
                                " constant %s=%r", self.oams_idx, name, value)
                return default
        self.firmware_constants = dict(consts)
        configured_family = getattr(self, "configured_family", "auto")
        self.capabilities, self.capability_warnings = (
            ams_family.resolve_capabilities(configured_family, consts))
        self.device_family = self.capabilities["family"]
        self.bay_count = self.capabilities["bays"]
        self._ext_capabilities_resolved()
        for warning in self.capability_warnings:
            logging.error("OAMS[%s]: capability mismatch: %s",
                          self.oams_idx, warning)


        self.protocol_version = (
            None if "OAMS_PROTOCOL_VERSION" not in consts
            else int_const("OAMS_PROTOCOL_VERSION", None))
        if self.protocol_version is None:
            logging.info("OAMS[%s]: firmware publishes no OAMS_PROTOCOL_VERSION;"
                         " using built-in protocol defaults (legacy mode)",
                         self.oams_idx)
        else:
            logging.info("OAMS[%s]: firmware protocol version %s",
                         self.oams_idx, self.protocol_version)

        # Action enum: resolved dynamically (driver-local interpretation).
        self.status_loading = int_const("OAMS_STATUS_LOADING",
                                        OAMS_STATUS_LOADING)
        self.status_unloading = int_const("OAMS_STATUS_UNLOADING",
                                          OAMS_STATUS_UNLOADING)
        self.status_calibrating = int_const("OAMS_STATUS_CALIBRATING",
                                            OAMS_STATUS_CALIBRATING)
        self.status_error = int_const("OAMS_STATUS_ERROR", OAMS_STATUS_ERROR)

        # H9: the guard's reasons become the unit's refusal. Refusing does not
        # raise — Klipper keeps running and the rest of the printer stays
        # usable; the unit is simply not operated (no motion, a named reason).
        self.host_watchdog_ms = (int_const("HOST_WATCHDOG_MS", None)
                                 if "HOST_WATCHDOG_MS" in consts else None)
        reasons = self._connect_guard(consts, int_const)
        self.connect_refusal = "; ".join(reasons) if reasons else None
        if self.connect_refusal is not None:
            logging.error("OAMS[%s]: refusing this unit: %s",
                          self.oams_idx, self.connect_refusal)
            self.capabilities["connect_refusal"] = (
                "OpenAMS refused this unit: " + self.connect_refusal)
            self.capabilities["normal_motion"] = False
            self.capabilities["autonomous_follower"] = False
            self.capabilities["ptfe_calibration"] = False
            self.capabilities["hub_hes_calibration"] = False

    def _connect_guard(self, consts, int_const):
        """H9: the connect-time contract checks. Only keys the firmware
        actually publishes are checked, so legacy firmware (which publishes
        none of them) is left exactly as it was. Returns the reasons this unit
        must not be operated; the caller turns them into a refusal."""
        reasons = []
        version = self.protocol_version
        if version is not None and not (
                MIN_PROTOCOL_VERSION <= version <= MAX_PROTOCOL_VERSION):
            reasons.append(
                "unsupported OAMS_PROTOCOL_VERSION %d (this host supports"
                " %d..%d)" % (version, MIN_PROTOCOL_VERSION,
                              MAX_PROTOCOL_VERSION))
        if "AMS_CAPABILITY_SCHEMA_VERSION" in consts:
            schema = int_const("AMS_CAPABILITY_SCHEMA_VERSION", None)
            if schema is not None and schema < MIN_CAPABILITY_SCHEMA:
                reasons.append("capability schema %d is below the supported"
                               " floor %d" % (schema, MIN_CAPABILITY_SCHEMA))
            elif schema is not None and schema > 5:
                # The schema is additive: a newer one still describes the
                # fields this host reads, so this is a warning, not a refusal.
                logging.warning(
                    "OAMS[%s]: capability schema %d is newer than this host"
                    " knows (5); unknown fields are ignored", self.oams_idx,
                    schema)
        # Op codes / follower directions: these flow into the pure reducer,
        # which cannot read the dictionary, so we cannot substitute them — we
        # validate that the firmware agrees with the host's compiled-in values
        # and refuse the unit on any divergence (a real contract break).
        mismatches = ["%s: firmware=%s host=%s" % (name, consts[name], default)
                      for name, default in _VALIDATED_ENUM_NAMES
                      if name in consts and int_const(name, default) != default]
        if mismatches:
            logging.error(
                "OAMS[%s]: firmware protocol enum mismatch (%s); the plugin's"
                " result-code handling may be wrong — update the plugin to a"
                " version matching this firmware", self.oams_idx,
                "; ".join(mismatches))
            reasons.append("firmware protocol enum mismatch (%s)"
                           % "; ".join(mismatches))
        watchdog = self.host_watchdog_ms
        if watchdog is not None and watchdog < MIN_HOST_WATCHDOG_MS:
            reasons.append("HOST_WATCHDOG_MS=%d is below %d"
                           % (watchdog, MIN_HOST_WATCHDOG_MS))
        return reasons

    def _detect_gen_protocol(self):
        """Select one complete generation-correlation family, strongest first.

        Protocol v4 (32-bit gen, exact cancel) is used only when every v4
        command is in the dictionary. A partial v4 set is never mixed with
        anything: the driver falls back to the complete *2 family (gen echoed
        as one byte), and from there to the legacy commands and FIFO matching.
        """
        self._use_gen_protocol = False
        self._use_wide_gen_protocol = False
        if (self.protocol_version is not None
                and self.protocol_version >= FULL_GEN_PROTOCOL_VERSION):
            try:
                load4 = self.mcu.lookup_command(
                    "oams_cmd_load_spool4 spool=%c gen=%u")
                unload4 = self.mcu.lookup_command(
                    "oams_cmd_unload_spool4 gen=%u")
                ptfe4 = self.mcu.lookup_command(
                    "oams_cmd_calibrate_ptfe_length4 spool=%c gen=%u")
                hub4 = self.mcu.lookup_command(
                    "oams_cmd_calibrate_hub_hes4 spool=%c gen=%u")
                cancel4 = self.mcu.lookup_command(
                    "oams_cmd_cancel4 action=%c gen=%u")
            except Exception:
                logging.info("OAMS[%s]: protocol v4 command set is incomplete;"
                             " falling back to the v2 family", self.oams_idx)
            else:
                self.oams_load_spool4_cmd = load4
                self.oams_unload_spool4_cmd = unload4
                self.oams_calibrate_ptfe_length4_cmd = ptfe4
                self.oams_calibrate_hub_hes4_cmd = hub4
                self.oams_cancel4_cmd = cancel4
                self._register_response(
                    self._action_status4_received,
                    "oams_action_status4 action=%c code=%c value=%u gen=%u")
                self._use_gen_protocol = True
                self._use_wide_gen_protocol = True
                logging.info("OAMS[%s]: using 32-bit generation protocol v4",
                             self.oams_idx)
                return
        try:
            self.oams_load_spool2_cmd = self.mcu.lookup_command(
                "oams_cmd_load_spool2 spool=%c gen=%c")
            self.oams_unload_spool2_cmd = self.mcu.lookup_command(
                "oams_cmd_unload_spool2 gen=%c")
            self.oams_calibrate_ptfe_length2_cmd = self.mcu.lookup_command(
                "oams_cmd_calibrate_ptfe_length2 spool=%c gen=%c")
            self.oams_calibrate_hub_hes2_cmd = self.mcu.lookup_command(
                "oams_cmd_calibrate_hub_hes2 spool=%c gen=%c")
            # Only a unit that measures its path by odometer has it (C1
            # 4.4.1); asked only then, so other firmware sees no lookup.
            self.oams_calibrate_ptfe_length3_cmd = None
            if (getattr(self, "capabilities", None) or {}).get(
                    "arrival_distance"):
                try:
                    self.oams_calibrate_ptfe_length3_cmd = (
                        self.mcu.lookup_command(
                            "oams_cmd_calibrate_ptfe_length3 spool=%c gen=%c"
                            " max_clicks=%u"))
                except Exception:
                    self.oams_calibrate_ptfe_length3_cmd = None
        except Exception:
            self._use_gen_protocol = False
            logging.info("OAMS[%s]: generation-matched commands unavailable;"
                         " using legacy FIFO completion matching", self.oams_idx)
            return
        # Only register the status2 handler once we know the firmware speaks it,
        # so old firmware never has a dangling response registration.
        self._register_response(
            self._action_status2_received,
            "oams_action_status2 action=%c code=%c value=%u gen=%c")
        self._use_gen_protocol = True
        logging.info("OAMS[%s]: using generation-matched completion protocol",
                     self.oams_idx)

    def _detect_link_status(self):
        """For a firmware reporting AMS_CAP_LINK_STATUS (it relays a device
        over its own link): register the unsolicited `ams_link_status` and
        resolve the query. Absent or 0: nothing is registered or sent."""
        self.link_reachable = None
        self.ams_get_link_status_cmd = None
        if not self.capabilities.get("link_status"):
            return
        try:
            self._register_link_status_handler()
            # A plain command, not a query helper: Klipper's query helper
            # installs its own handler for the response name, replacing the
            # persistent one, and removes it when the query completes, which
            # would leave unsolicited changes unhandled. The reply arrives at
            # the persistent handler like any other `ams_link_status`.
            self.ams_get_link_status_cmd = self.mcu.lookup_command(
                "ams_get_link_status")
        except Exception:
            logging.exception("OAMS[%s]: link status unavailable",
                              self.oams_idx)

    LINK_STATUS_RESPONSE = "ams_link_status reachable=%c"

    def _response_in_dictionary(self, response):
        return check_valid_response(self.mcu, response)

    def _register_response(self, callback, response, oid=None):
        return register_serial_response(self.mcu, callback, response, oid)

    #: The unsolicited completion messages and their handlers. Klipper logs
    #: a message with no handler ("got {...}") and drops it, so after a
    #: host-only restart a terminal that arrives between config finalize and
    #: klippy:connect would be lost and its operation would time out.
    def _register_status_handlers_early(self):
        """From _build_config, before the config is finalized: register every
        action-status handler the dictionary might use. `oams_action_status`
        is already registered at construction; the generation-matched
        variants are registered here instead of waiting for
        _detect_gen_protocol. A response the firmware lacks never arrives, so
        a response is registered only if the dictionary lists it."""
        for handler, response in (
                (self._action_status2_received,
                 "oams_action_status2 action=%c code=%c value=%u gen=%c"),
                (self._action_status4_received,
                 "oams_action_status4 action=%c code=%c value=%u gen=%u")):
            # Klipper raises "Unknown command" (later, when the config is
            # finalized) for a response the dictionary lacks, so only the
            # variants the firmware advertises are registered.
            if self._response_in_dictionary(response):
                self._register_response(handler, response)

    # ------------------------------------------------- unit-decoded tray info
    # (C1 section 4.7.1: AMS_CAP_TRAY_INFO / AMS_CAP_TRAY_READ.)

    TRAY_INFO_RESPONSE = (
        "ams_tray_info bay=%c state=%c code=%.*s material=%.*s"
        " color_rgba=%u nozzle_min_c=%hu nozzle_max_c=%hu")
    TRAY_READ_COMMAND = "ams_tray_read bay=%c"
    TRAY_READ_RESPONSE = "ams_tray_read_result bay=%c result=%c"
    # ams_tray_read_result result (C1 section 4.7.1).
    _TRAY_READ_RESULTS = {0: "accepted", 1: "busy", 2: "invalid_bay",
                          3: "unavailable", 4: "faulted"}

    def _detect_tray_info(self):
        """For a firmware reporting AMS_CAP_TRAY_INFO: register the
        `ams_tray_info` handler and resolve `ams_get_tray_info`; with
        AMS_CAP_TRAY_READ also resolve `ams_tray_read`. Absent or 0: nothing
        is registered, looked up or sent."""
        self.ams_tray_read_cmd = None
        self.ams_get_tray_info_cmd = None
        if not self.capabilities.get("tray_info"):
            return
        try:
            self._register_tray_info_handler()
            # A plain command, like ams_get_link_status: the reply is the same
            # `ams_tray_info` the unit pushes on every change, so it must go to
            # the persistent handler (a query helper would replace it).
            self.ams_get_tray_info_cmd = self.mcu.lookup_command(
                "ams_get_tray_info bay=%c")
            if self.capabilities.get("tray_read"):
                # The reply names its own response, so a query helper is
                # safe here: it never touches the `ams_tray_info` handler.
                self.ams_tray_read_cmd = self.mcu.lookup_query_command(
                    self.TRAY_READ_COMMAND, self.TRAY_READ_RESPONSE,
                    cq=self.mcu.alloc_command_queue())
        except Exception:
            logging.exception("OAMS[%s]: tray info unavailable", self.oams_idx)
            self.ams_get_tray_info_cmd = None
            self.ams_tray_read_cmd = None

    def _register_tray_info_handler(self):
        self._register_response(
            self._tray_info_received, self.TRAY_INFO_RESPONSE)

    def _register_tray_info_early(self):
        """From _build_config, like the link status: a unit may push its tray
        summaries right after finalize, before klippy:connect handlers run."""
        try:
            constants = self.mcu.get_constants() or {}
            if (int(constants.get("AMS_CAP_TRAY_INFO", 0))
                    and self._response_in_dictionary(
                        self.TRAY_INFO_RESPONSE)):
                self._register_tray_info_handler()
        except Exception:
            logging.info("OAMS[%s]: tray info handler not registered early",
                         self.oams_idx)

    @staticmethod
    def _tray_text(value, limit):
        """A ``%.*s`` field as text: Klipper delivers bytes; NULs and
        surrounding blanks are dropped, anything undecodable is replaced."""
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value).decode("utf-8", "replace")
        return str(value or "").replace("\x00", "").strip()[:limit]

    def _tray_info_received(self, params):
        """Serial thread: decode one `ams_tray_info`, then hand it to the
        reactor thread, which owns the published tags."""
        try:
            bay = int(params["bay"])
            record = {
                "bay": bay,
                "state": int(params["state"]),
                "code": self._tray_text(params.get("code"), 16),
                "material": self._tray_text(params.get("material"), 32),
                "color_rgba": int(params.get("color_rgba", 0)) & 0xFFFFFFFF,
                "nozzle_min_c": int(params.get("nozzle_min_c", 0)),
                "nozzle_max_c": int(params.get("nozzle_max_c", 0)),
            }
        except (KeyError, TypeError, ValueError):
            logging.info("OAMS[%s]: malformed ams_tray_info ignored",
                         self.oams_idx)
            return
        if not 0 <= bay < self.bay_count:
            return
        self.reactor.register_async_callback(
            lambda eventtime, r=record: self.tag_reader.note_tray_info(
                r["bay"], r))

    def _query_tray_info(self, eventtime):
        """Ask for every bay's summary once after ready, from a reactor
        callback; the replies arrive at the persistent handler."""
        command = self.ams_get_tray_info_cmd
        if command is None:
            return
        for bay in range(self.bay_count):
            try:
                command.send([bay])
            except Exception:
                logging.exception("OAMS[%s]: tray info query for bay %d"
                                  " failed", self.oams_idx, bay)

    def tray_read_once(self, bay):
        """One `ams_tray_read`: the immediate result's name. The outcome
        arrives later as `ams_tray_info` (C1 section 4.7.1)."""
        command = self._require_cmd(self.ams_tray_read_cmd, "tray read")
        params = command.send([bay])
        if params is None:
            raise self.printer.command_error("tray read returned no result")
        return self._TRAY_READ_RESULTS.get(params.get("result", -1), "unknown")

    # --------------------------------------- stored tray setting (C1 4.7.2)
    # (AMS_CAP_TRAY_WRITE: the unit stores, per bay, the filament setting it
    # reports in `ams_tray_info` when it reads no tag.)

    TRAY_WRITE_COMMAND = (
        "ams_set_tray_info bay=%c code=%*s material=%*s color_rgba=%u"
        " nozzle_min_c=%hu nozzle_max_c=%hu")
    TRAY_WRITE_RESPONSE = "ams_tray_write_result bay=%c result=%c"
    # ams_tray_write_result result (C1 section 4.7.2): 0-4 and 7 the
    # immediate admission, 5-6 the completion that follows an accepted write.
    # 7 (a code or material the unit cannot store) is permanent: the same
    # write is never taken.
    _TRAY_WRITE_RESULTS = {0: "accepted", 1: "busy", 2: "invalid_bay",
                           3: "unavailable", 4: "faulted", 5: "written",
                           6: "failed", 7: "invalid_field"}
    _TRAY_WRITE_DONE = (5, 6)
    TRAY_CODE_MAX = 6
    TRAY_MATERIAL_MAX = 8
    #: How long a write waits for the unit's admission, then for completion.
    TRAY_WRITE_ADMIT_WAIT = 2.0
    TRAY_WRITE_COMPLETE_WAIT = 30.0

    def _detect_tray_write(self):
        """For a firmware reporting AMS_CAP_TRAY_WRITE: register the
        `ams_tray_write_result` handler and resolve `ams_set_tray_info`.
        Absent or 0: nothing is registered, looked up or sent. A firmware
        whose dictionary lacks either loses the capability, so nothing above
        the driver tries a write it cannot make."""
        self.ams_set_tray_info_cmd = None
        if self._tray_writes is None:
            self._tray_writes = {}
        if not self.capabilities.get("tray_write"):
            return
        try:
            # A plain command and one persistent handler: the response comes
            # twice per write (admission, then completion), which a query
            # helper (one reply, then its handler removed) cannot take.
            self._register_response(
                self._tray_write_received, self.TRAY_WRITE_RESPONSE)
            self.ams_set_tray_info_cmd = self.mcu.lookup_command(
                self.TRAY_WRITE_COMMAND)
        except Exception:
            logging.exception("OAMS[%s]: tray write unavailable",
                              self.oams_idx)
            self.ams_set_tray_info_cmd = None
            self.capabilities["tray_write"] = False

    @classmethod
    def tray_write_text(cls, value, limit, name, required=False):
        """A `%*s` field of `ams_set_tray_info` as bytes: printable ASCII,
        trimmed, at most ``limit`` characters. Raises ValueError with a
        message a person can read."""
        text = str(value if value is not None else "").strip()
        if required and not text:
            raise ValueError("%s is required" % name)
        if len(text) > limit:
            raise ValueError("%s must be at most %d characters, got '%s'"
                             % (name, limit, text))
        if any(not 0x20 <= ord(char) <= 0x7E for char in text):
            raise ValueError("%s must be printable ASCII, got '%s'"
                             % (name, text))
        return text.encode("ascii")

    def _tray_write_args(self, bay, code, material, color_rgba,
                         nozzle_min_c, nozzle_max_c):
        """The command's arguments, checked; raises ValueError."""
        if not 0 <= int(bay) < self.bay_count:
            raise ValueError("BAY must be between 0 and %d"
                             % (self.bay_count - 1))
        code_bytes = self.tray_write_text(code, self.TRAY_CODE_MAX, "CODE")
        if b" " in code_bytes:
            raise ValueError("CODE must not contain spaces")
        material_bytes = self.tray_write_text(
            material, self.TRAY_MATERIAL_MAX, "MATERIAL", required=True)
        low, high = int(nozzle_min_c), int(nozzle_max_c)
        if not 0 <= low <= high <= 0xFFFF:
            raise ValueError("the nozzle range %d-%d is not a range" % (
                low, high))
        return [int(bay), code_bytes, material_bytes,
                int(color_rgba) & 0xFFFFFFFF, low, high]

    def tray_write_start(self, bay, code, material, color_rgba,
                         nozzle_min_c, nozzle_max_c, on_done=None):
        """Send one `ams_set_tray_info` and track it without blocking.

        The unit answers at once with an admission (accepted, busy, invalid
        bay, unavailable, faulted, invalid field) and, after an accepted
        write, with a completion (written, failed); each phase times out on
        its own. Only
        one write per bay is in flight. ``on_done(write)`` runs on the
        reactor once the write ends (its ``result``: a refusal, a
        completion, or ``timeout``). Returns the tracking dict, whose ``admission`` is set as
        soon as the unit admits or refuses. Raises the printer's command
        error for a write that cannot be sent at all.
        """
        command = self._require_cmd(self.ams_set_tray_info_cmd, "tray write")
        try:
            args = self._tray_write_args(bay, code, material, color_rgba,
                                         nozzle_min_c, nozzle_max_c)
        except (TypeError, ValueError) as error:
            raise self.printer.command_error(str(error))
        bay = args[0]
        if self._tray_writes is None:
            self._tray_writes = {}
        if bay in self._tray_writes:
            raise self.printer.command_error(
                "a filament setting is already being written to %s"
                % self.spool_label(bay))
        self._tray_write_token += 1
        write = {"token": self._tray_write_token, "bay": bay,
                 "phase": "admission", "admission": None, "result": None,
                 "on_done": on_done,
                 "setting": {"code": args[1].decode("ascii"),
                             "material": args[2].decode("ascii"),
                             "color_rgba": args[3], "nozzle_min_c": args[4],
                             "nozzle_max_c": args[5]}}
        self._tray_writes[bay] = write
        try:
            command.send(args)
        except Exception:
            self._tray_writes.pop(bay, None)
            raise
        # The admission may already have arrived (a unit that answers inside
        # send); the timer then finds the write past its admission phase.
        self._arm_tray_write_timeout(write, "admission",
                                     self.TRAY_WRITE_ADMIT_WAIT)
        return write

    def tray_write_now(self, bay, code, material, color_rgba, nozzle_min_c,
                       nozzle_max_c, on_done=None):
        """`tray_write_start`, then wait for the admission only, pausing the
        caller (a G-code command), never the reactor. Returns the
        admission's name, or ``timeout``; the completion goes to
        ``on_done``."""
        write = self.tray_write_start(bay, code, material, color_rgba,
                                      nozzle_min_c, nozzle_max_c, on_done)
        deadline = self.reactor.monotonic() + self.TRAY_WRITE_ADMIT_WAIT \
            + 0.1
        while write["admission"] is None:
            now = self.reactor.monotonic()
            if now >= deadline:
                break
            try:
                self.reactor.pause(min(deadline, now + 0.02))
            except Exception:
                break           # where pausing is not allowed: no wait
        return write["admission"] or "timeout"

    def _arm_tray_write_timeout(self, write, phase, seconds):
        reactor = self.reactor
        reactor.register_callback(
            lambda eventtime, w=write, p=phase: self._tray_write_timeout(w, p),
            reactor.monotonic() + seconds)

    def _tray_write_timeout(self, write, phase):
        if (self._tray_writes.get(write["bay"]) is write
                and write["phase"] == phase):
            logging.info("OAMS[%s]: tray write of bay %s: no %s reported",
                         self.oams_idx, write["bay"], phase)
            self._finish_tray_write(write, "timeout")

    def _tray_write_received(self, params):
        """Serial thread: hand one `ams_tray_write_result` to the reactor."""
        try:
            bay, result = int(params["bay"]), int(params["result"])
        except (KeyError, TypeError, ValueError):
            logging.info("OAMS[%s]: malformed ams_tray_write_result ignored",
                         self.oams_idx)
            return
        self.reactor.register_async_callback(
            lambda eventtime, b=bay, r=result: self._tray_write_result(b, r))

    def _tray_write_result(self, bay, result):
        """One admission or completion (reactor thread)."""
        write = (self._tray_writes or {}).get(bay)
        name = self._TRAY_WRITE_RESULTS.get(result, "unknown")
        if write is None:
            logging.info("OAMS[%s]: tray write result %s for bay %s, with no"
                         " write in flight", self.oams_idx, name, bay)
            return
        if write["phase"] == "admission":
            if result == 0:
                write["admission"] = name
                write["phase"] = "completion"
                self._publish_tray_write(bay, name)
                self._arm_tray_write_timeout(write, "completion",
                                             self.TRAY_WRITE_COMPLETE_WAIT)
                return
            # A refusal ends the write. A completion with no admission before
            # it (a lost frame) still ends it, and the write was admitted.
            write["admission"] = "accepted" if result in \
                self._TRAY_WRITE_DONE else name
            self._finish_tray_write(write, name)
            return
        if result in self._TRAY_WRITE_DONE:
            self._finish_tray_write(write, name)
        else:
            logging.info("OAMS[%s]: tray write of bay %s: unexpected %s after"
                         " admission", self.oams_idx, bay, name)

    def _finish_tray_write(self, write, name):
        if self._tray_writes.get(write["bay"]) is write:
            del self._tray_writes[write["bay"]]
        write["phase"] = "done"
        write["result"] = name
        if write["admission"] is None:
            write["admission"] = name
        self._publish_tray_write(write["bay"], name)
        logging.info("OAMS[%s]: tray write of bay %s (%s %s): %s",
                     self.oams_idx, write["bay"], write["setting"]["code"],
                     write["setting"]["material"], name)
        callback = write.get("on_done")
        if callback is not None:
            try:
                callback(write)
            except Exception:
                logging.exception("OAMS[%s]: tray write callback failed",
                                  self.oams_idx)

    def _publish_tray_write(self, bay, name):
        """The ``tray_write`` telemetry channel (C2 §4.4.2)."""
        self._publish_telemetry("tray_write", {
            "bay": bay, "result_name": name,
            "timestamp": self.reactor.monotonic()})

    def tray_write_in_flight(self, bay):
        """Whether a write to ``bay`` waits for its admission or completion."""
        return bay in (self._tray_writes or {})

    def _register_link_status_handler(self):
        self._register_response(
            self._link_status_received, self.LINK_STATUS_RESPONSE)

    def _register_link_status_early(self):
        """From _build_config, which runs while the MCU sends its config and
        before it is finalized: a firmware pushes its link state right after
        finalize, earlier than klippy:connect handlers run, so the persistent
        handler must already exist. Harmless where the firmware has no such
        message."""
        try:
            constants = self.mcu.get_constants() or {}
            if (int(constants.get("AMS_CAP_LINK_STATUS", 0))
                    and self._response_in_dictionary(
                        self.LINK_STATUS_RESPONSE)):
                self._register_link_status_handler()
        except Exception:
            logging.info("OAMS[%s]: link status handler not registered early",
                         self.oams_idx)

    def _link_status_received(self, params):
        """Serial thread: record the link state, then let the reactor thread
        decide what it means (the manager's reachability check)."""
        reachable = bool(params["reachable"])
        changed = self.link_reachable is not reachable
        self.link_reachable = reachable
        if changed:
            self.reactor.register_async_callback(self._link_changed)

    def _link_changed(self, eventtime):
        if self.link_reachable and getattr(self, "_link_requeried", False):
            logging.info("OAMS %s: link reported up on re-query",
                         self.name.split()[-1])
        if self.link_reachable:
            self._link_requeried = False
        manager = self.printer.lookup_object("oams_manager", None)
        check = getattr(manager, "check_unit_reachability", None)
        if callable(check):
            check(self.reactor.monotonic())

    def _query_link_status(self, eventtime):
        """Ask for the link state: once from a reactor callback after ready
        and after a re-attach, and again from the manager while the link is
        down (requery_link_status). A plain command: it never waits, and
        the reply is delivered to the persistent handler."""
        command = self.ams_get_link_status_cmd
        if command is None:
            return
        try:
            command.send([])
        except Exception:
            logging.exception("OAMS[%s]: link status query failed",
                              self.oams_idx)

    def requery_link_status(self):
        """The manager's re-query while the link reads down: the push that
        says it came back can be lost (bridge 35 after its restart, 2026-11-15:
        a unit stayed offline until FIRMWARE_RESTART). True when sent."""
        if self.ams_get_link_status_cmd is None:
            return False
        self._link_requeried = True
        self._query_link_status(self.reactor.monotonic())
        return True

    def _require_link(self, gcmd):
        """A unit whose device is unreachable takes no command that would
        reach it."""
        if self.link_reachable is False:
            raise gcmd.error("The unit's device is not reachable; check its"
                             " connection")

    def _detect_arrival_confirm(self):
        """Resolve `oams_cmd_load_arrived` for a firmware that reports
        AMS_CAP_HOST_ARRIVAL_CONFIRM=1 (it has no toolhead input of its own
        and needs the host to confirm arrival). Absent or 0: nothing is
        looked up and nothing changes."""
        self.oams_load_arrived_cmd = None
        self._arrival_sent_gen = None
        if not self.capabilities.get("host_arrival_confirm"):
            return
        try:
            self.oams_load_arrived_cmd = self.mcu.lookup_command(
                "oams_cmd_load_arrived gen=%c")
        except Exception:
            logging.error("OAMS[%s]: the firmware needs host arrival"
                          " confirmation but has no oams_cmd_load_arrived",
                          self.oams_idx)

    def _detect_unload_clear(self):
        """Resolve `oams_cmd_unload_clear` for a firmware that reports
        AMS_CAP_HOST_UNLOAD_CLEAR=1: its unload pulls with the hub alone
        until the host says the filament is clear of the toolhead, then
        rewinds with the first stage too (C1 §4.1). Absent or 0: nothing is
        looked up, and the firmware ends that phase on its own timing."""
        self.oams_unload_clear_cmd = None
        self._unload_clear_sent_gen = None
        if not self.capabilities.get("host_unload_clear"):
            return
        try:
            self.oams_unload_clear_cmd = self.mcu.lookup_command(
                "oams_cmd_unload_clear gen=%c")
        except Exception:
            logging.error("OAMS[%s]: the firmware reports host unload clear"
                          " but has no oams_cmd_unload_clear", self.oams_idx)

    def confirm_unload_clear(self, gen):
        """Tell the unit the filament of the unload of generation `gen` is
        clear of the toolhead, so it may rewind with its first stage. Only a
        unit reporting the capability, with an unload in flight, and once per
        generation; anything else sends nothing and returns False. The
        firmware ignores a generation that is not its active unload."""
        if self.oams_unload_clear_cmd is None:
            return False
        if self.action_status != self.status_unloading:
            return False
        wire = self._wire_gen(gen)
        if self._unload_clear_sent_gen == wire:
            return False
        self.oams_unload_clear_cmd.send([wire])
        self._unload_clear_sent_gen = wire
        return True

    @property
    def needs_host_arrival(self):
        """True when this unit's firmware needs the host to confirm toolhead
        arrival on a load (C1 AMS_CAP_HOST_ARRIVAL_CONFIRM)."""
        return bool(self.capabilities.get("host_arrival_confirm"))

    def confirm_load_arrived(self, gen):
        """Send the arrival acknowledgement for the load of generation `gen`.

        Only a unit reporting the capability, with a load actually in flight,
        and only once per generation; anything else sends nothing and returns
        False. The firmware ignores a generation that is not its active load,
        and the load's terminal status stays the outcome."""
        if not self.needs_host_arrival or self.oams_load_arrived_cmd is None:
            return False
        # A PTFE calibration on such a unit is a load to the confirmed
        # arrival too (C1 4.4.1).
        if not (self.action_status == self.status_loading
                or (self.action_status == self.status_calibrating
                    and getattr(self, "ptfe_calibrating", False))):
            return False
        wire = self._wire_gen(gen)
        if self._arrival_sent_gen == wire:
            return False
        self.oams_load_arrived_cmd.send([wire])
        self._arrival_sent_gen = wire
        return True

    def _detect_atomic_load(self):
        """Feature-detect the atomic load (F9), the same try/except pattern
        used for the other optional commands. Looked up separately from the
        generation-matched set: the atomic command implies a gen, but a
        firmware that advertises only the *2 set must keep the separate
        PTFE-length write + load_spool2 path."""
        try:
            self.oams_load_spool3_cmd = self.mcu.lookup_command(
                "oams_cmd_load_spool3 spool=%c gen=%c clicks=%u")
        except Exception:
            self.oams_load_spool3_cmd = None
            logging.info("OAMS[%s]: atomic load command unavailable; the PTFE"
                         " length stays a separate write before the load",
                         self.oams_idx)

    # ------------------------------------------------------- AMS HT telemetry

    #: telemetry channel -> the capability whose explicit 0 means the unit
    #: does not send it (C1 §7.2). A channel not listed is always expected.
    _TELEMETRY_CAPABILITY = {"board": "board_telemetry", "dryer": "dryer"}

    def _telemetry_expected(self, name):
        capability = (self._TELEMETRY_CAPABILITY.get(name)
                      or self._EXT_TELEMETRY_CAPABILITY.get(name))
        if capability is None:
            return True
        # One capability or several: every one named must not be an explicit 0.
        names = (capability,) if isinstance(capability, str) else capability
        return all(self.capabilities.get(key) is not False for key in names)

    def _setup_ams_ht_telemetry(self):
        # Universal telemetry setup across all hardware families. Resolve each
        # command/response dynamically from firmware capabilities and dictionary.
        self.capabilities["telemetry"] = False
        self._telemetry_commands = {}
        for attribute in ("ams_ht_dryer_start_cmd", "ams_ht_dryer_start2_cmd",
                          "ams_ht_dryer_stop_cmd",
                          "ams_dryer_vent_tuning_cmd",
                          "ams_ht_clear_fault_cmd"):
            setattr(self, attribute, None)
        self._ext_reset_commands()
        if (self.device_family not in ("ams_ht", "ams2")
                and not self.capabilities.get("telemetry", False)
                and self.capabilities.get("firmware_capability_schema", 0) < 4):
            return
        specs = [
            ("board", "ams_ht_get_board_sensor_status",
             "ams_ht_board_sensor_status f1s_counts=%hu filament_present=%c"
             " hub_counts=%hu hub_filament_present=%c door_counts=%hu"
             " door_closed=%c encoder_clicks=%i buffer_permille=%i"
             " f1s_overcurrent_level=%c f1s_overcurrent_active=%c"
             " f1s_overcurrent_trips=%u buffer_valid=%c",
             self._board_status_received),
            ("domain", "ams_ht_get_domain_status",
             "ams_ht_domain_status motion_state=%c motion_stage=%c"
             " motion_fault=%c dryer_state=%c dryer_fault=%c system_fault=%c",
             self._domain_status_received),
        ]
        if self.device_family in ("ams_ht", "ams2") or self.capabilities.get("dryer", False):
            specs.append(
                ("dryer", "ams_ht_get_dryer_status",
                 "ams_ht_dryer_status state=%c fault=%c target_centic=%hu"
                 " heater_centic=%hi chamber_centic=%hi humidity_mgm3=%u"
                 " remaining_s=%u heater_permille=%hu fan_permille=%hu"
                 " fan_rpm=%u fan_pwm_permille=%hu vent_position=%c"
                 " purging=%c door_closed=%c",
                 self._dryer_status_received)
            )
        specs = self._ext_telemetry_specs(specs)
        # Register a channel only where the firmware does not report it
        # unavailable: an absent constant keeps the family behaviour, an
        # explicit 0 means the unit never sends it, so none is expected (and
        # no error is logged for a lookup that cannot succeed).
        specs = [spec for spec in specs if self._telemetry_expected(spec[0])]
        for name, command, response, callback in specs:
            try:
                handle = self.mcu.lookup_command(command)
                self._register_response(callback, response)
                self._telemetry_commands[name] = handle
            except Exception:
                logging.exception("OAMS[%s]: AMS HT %s telemetry unavailable",
                                  self.oams_idx, name)
        self._ext_after_channels()
        self.capabilities["telemetry"] = bool(self._telemetry_commands)
        self.capabilities["telemetry_channels"] = sorted(self._telemetry_commands)
        try:
            control_queue = self.mcu.alloc_command_queue()
        except Exception:
            logging.exception("OAMS[%s]: AMS HT control queue unavailable",
                              self.oams_idx)
        else:
            dryer_response = "ams_ht_dryer_result result=%c"
            control_cmds = [
                ("ams_ht_clear_fault_cmd", "ams_ht_clear_fault",
                 "fault clear"),
            ]
            if ((self.device_family in ("ams_ht", "ams2")
                    or self.capabilities.get("dryer", False))
                    and self._telemetry_expected("dryer")):
                control_cmds.extend([
                    ("ams_ht_dryer_start_cmd",
                     "ams_ht_dryer_start target_centic=%hu duration_s=%u"
                     " hold_after=%c", "dryer start"),
                    ("ams_ht_dryer_stop_cmd", "ams_ht_dryer_stop",
                     "dryer stop"),
                ])
                if self.capabilities.get("dryer_vent_loop"):
                    control_cmds.append(
                        ("ams_dryer_vent_tuning_cmd",
                         DRYER_VENT_TUNING_COMMAND, "dryer vent tuning"))
            control_cmds = self._ext_control_commands(control_cmds)
            for attribute, command, operation in control_cmds:
                try:
                    value = self.mcu.lookup_query_command(
                        command, dryer_response, cq=control_queue)
                except Exception:
                    logging.exception("OAMS[%s]: AMS HT %s unavailable",
                                      self.oams_idx, operation)
                else:
                    setattr(self, attribute, value)
            if self.ams_ht_dryer_start_cmd is not None:
                # Looked up quietly: firmware before bridge 20 has no such
                # command, and that is not an error.
                try:
                    self.ams_ht_dryer_start2_cmd = \
                        self.mcu.lookup_query_command(
                            DRYER_START2_COMMAND, dryer_response,
                            cq=control_queue)
                except Exception:
                    self.ams_ht_dryer_start2_cmd = None
        # Spool rotation needs the start that carries it, whatever the
        # family's hardware could do.
        if self.ams_ht_dryer_start2_cmd is None:
            self.capabilities["spool_rotation_during_drying"] = False
        self._ext_after_controls()

        # F3 (C1 §5.4): the environment changes slowly, so its query rides its
        # own slow poll instead of a slot of the per-cycle sequence above.
        self._environment_cmd = None
        try:
            self._environment_cmd = self.mcu.lookup_command(
                "ams_get_environment")
            self._register_response(
                self._environment_status_received,
                "ams_environment rh_centipercent=%hu temperature_centic=%hi"
                " valid=%c")
        except Exception:
            self._environment_cmd = None   # older firmware: no F3 query
        logging.info("OAMS[%s]: %s telemetry channels: %s", self.oams_idx,
                     self._family_label(),
                     ", ".join(sorted(self._telemetry_commands)))

    def _handle_ready(self):
        # Klipper runs klippy:ready handlers with pausing forbidden
        # (reactor.assert_no_pause), and the identity query blocks on the
        # MCU's reply, so it runs from a reactor callback instead.
        if getattr(self, "unit_serial", None) is None:
            self.reactor.register_callback(self._identity_callback)
        if self.ams_get_link_status_cmd is not None:
            self.reactor.register_callback(self._query_link_status)
        if self.ams_get_tray_info_cmd is not None:
            self.reactor.register_callback(self._query_tray_info)
        if "dryer" in self._telemetry_commands:
            # A dryer cycle may be running from an earlier session: ask for
            # its state at once, so it is published from the first status
            # instead of after the telemetry round-robin reaches the dryer.
            self.reactor.register_callback(self._query_dryer_status)
        if self._telemetry_commands and self._telemetry_timer is None:
            self._telemetry_timer = self.reactor.register_timer(
                self._poll_ams_ht_telemetry, self.reactor.NOW)

    def _query_dryer_status(self, eventtime):
        command = self._telemetry_commands.get("dryer")
        if command is None:
            return
        try:
            command.send([])
        except Exception:
            logging.exception("OAMS[%s]: initial dryer status failed",
                              self.oams_idx)

    def _family_label(self):
        """The family's display name for log lines (profile `display_name`)."""
        try:
            return ams_family.profile(self.device_family)["display_name"]
        except Exception:
            return "OAMS"

    def _unit_label(self):
        """The unit named for console replies, e.g. ``ams2 (AMS 2 Pro)``."""
        name = getattr(self, "name", None)
        short = name.split()[-1] if name else "OAMS[%s]" % self.oams_idx
        return "%s (%s)" % (short, self._family_label())

    def _identity_callback(self, eventtime):
        if getattr(self, "unit_serial", None) is None:
            self._query_unit_identity()

    def _query_unit_identity(self):
        # C1 §2: the unit's stable identity as three little-endian 32-bit
        # words, rendered as 24 uppercase hex digits. Older firmware does not
        # answer the query, so any failure leaves the serial None.
        try:
            try:
                query = self.mcu.lookup_query_command(
                    "ams_get_identity",
                    "ams_identity uid0=%u uid1=%u uid2=%u")
            except Exception as e:
                # The STM32F072 mainboard firmware has no identity query:
                # its CAN UUID is the serial, else there is none. One info
                # line, not a traceback.
                self.unit_serial = getattr(self, "canbus_uuid", None)
                logging.info(
                    "OAMS[%s]: no unit identity query (%s); serial %s",
                    self.oams_idx, e,
                    "from the CAN UUID" if self.unit_serial else "unknown")
                return
            params = query.send()
            raw = (int(params["uid0"]).to_bytes(4, "little")
                   + int(params["uid1"]).to_bytes(4, "little")
                   + int(params["uid2"]).to_bytes(4, "little"))
            self.unit_serial = raw.hex().upper()
        except Exception:
            logging.exception("OAMS[%s]: unit identity query unavailable",
                              self.oams_idx)
            self.unit_serial = None

    def _handle_disconnect(self):
        self.hardware_snapshot_ready = False
        self._drop_held_load()
        self._drop_hub_hold()
        self._ext_disconnect()
        if self._telemetry_timer is not None:
            self.reactor.unregister_timer(self._telemetry_timer)
            self._telemetry_timer = None

    def _poll_ams_ht_telemetry(self, eventtime):
        sequence = self._POLL_SEQUENCE
        name = sequence[self._telemetry_index % len(sequence)]
        self._telemetry_index += 1
        command = self._telemetry_commands.get(name)
        if command is not None:
            try:
                command.send([])
            except Exception:
                logging.exception("OAMS[%s]: polling AMS HT %s failed",
                                  self.oams_idx, name)
        env_cmd = getattr(self, "_environment_cmd", None)
        last_env = getattr(self, "_last_environment_poll", None)
        if (name == "domain" and env_cmd is not None
                and (last_env is None
                     or eventtime - last_env >= ENVIRONMENT_POLL_S)):
            try:
                env_cmd.send([])
                self._last_environment_poll = eventtime
            except Exception:
                logging.exception("OAMS[%s]: polling the environment failed",
                                  self.oams_idx)
        self._ext_poll(eventtime, name)
        return eventtime + self._POLL_INTERVAL_S


    def _telemetry_data(self, params):
        data = {key: value for key, value in params.items()
                if not str(key).startswith("#")}
        data["timestamp"] = params.get(
            "#receive_time", self.reactor.monotonic())
        return data

    def _publish_telemetry(self, name, data):
        snapshot = dict(self._telemetry)
        snapshot[name] = data
        self._telemetry = snapshot

    #: Wire fault numbers (capability schema 4 and 5) and their names.
    _FAULT_NAMES = {
        0: "none", 1: "invalid_heater_thermistor",
        2: "invalid_motor_thermistor", 3: "heater_overtemperature",
        4: "motor_overtemperature", 5: "chamber_overtemperature",
        6: "environment_sensor_invalid", 7: "fan_stalled",
        8: "ac_sync_lost", 9: "invalid_request",
        10: "motion_timeout", 11: "motion_stalled",
        12: "motor_drive_fault",
        13: "supply_undervoltage", 14: "supply_overvoltage",
        15: "supply_monitor_invalid", 16: "heater_drive_fault",
        17: "host_communication_lost", 18: "first_stage_overcurrent",
        19: "follower_buffer_invalid", 20: "follower_filament_lost",
        21: "follower_starved", 22: "follower_stalled",
        23: "follower_timeout", 24: "vent_actuator_fault",
        # The unit sees filament at the hub but not at the feeder inlet.
        25: "lane_obstructed",
        # The unit acknowledged a dryer start and never ran it.
        26: "dryer_start_refused",
        # The unit raised an error for a spool tag it rejected.
        27: "rfid_tag_error",
    }

    def _controller_fault_name(self, value):
        name = self._ext_fault_name(value)
        if name is not None:
            return name
        schema = self.capabilities.get("firmware_capability_schema", 0)
        if value >= 13 and schema > 5:
            return "unknown"  # A later schema's values are not named here.
        return self._FAULT_NAMES.get(value, "unknown")

    def _environment_status_received(self, params):
        self._publish_telemetry("environment", self._telemetry_data(params))

    #: ams_ht_domain_status motion_stage values and their names.
    _MOTION_STAGE_NAMES = {
        0: "stopped", 1: "load_feed_to_hub", 3: "load_to_buffer",
        4: "follow", 5: "unload_to_hub_clear", 6: "position_feed_to_hub",
        11: "unload_stop_settle", 13: "unload_to_f1s_clear",
    }

    def _domain_status_received(self, params):
        data = self._telemetry_data(params)
        data["motion_state_name"] = {
            0: "idle", 1: "load", 2: "follow", 3: "unload",
            4: "fault", 5: "positioning",
        }.get(data["motion_state"], "unknown")
        stage = data["motion_stage"]
        data["motion_stage_name"] = (
            self._MOTION_STAGE_NAMES.get(stage)
            or self._EXT_MOTION_STAGE_NAMES.get(stage, "unknown"))
        data["dryer_state_name"] = {
            0: "off", 1: "preheat", 2: "hold", 3: "timed_dry",
            4: "cooldown", 5: "fault",
        }.get(data["dryer_state"], "unknown")
        for key in ("motion_fault", "dryer_fault", "system_fault"):
            data[key + "_name"] = self._controller_fault_name(data[key])
        self._publish_telemetry("domain", data)
        # A fresh fault reading, for an unload that must tell a fault it
        # raised from one latched before it started (_motion_fault_now).
        self._domain_readings = getattr(self, "_domain_readings", 0) + 1
        # H9c: the unit's host-communication watchdog fired and it
        # deconfigured itself; hand off to the reactor thread once. A frame
        # the unit sent before OpenAMS re-established its session is stale.
        if (data.get("system_fault_name") == "host_communication_lost"
                and getattr(self, "session_lost", None) is None
                and not self._session_just_restored(data["timestamp"])):
            self.reactor.register_async_callback(
                lambda eventtime: self._on_session_lost())

    def _on_session_lost(self):
        if getattr(self, "session_lost", None) is not None:
            return
        reattach = self.session_reattach_supported()
        self.session_lost = (S.SESSION_LOST_REATTACH_TEXT if reattach
                             else S.SESSION_LOST_TEXT)
        logging.error("OAMS unit %s: %s", self.oams_idx, self.session_lost)
        self.capabilities["session_lost"] = self.session_lost
        # Kept to restore when the session comes back (H9e).
        self._normal_motion_before_loss = self.capabilities.get(
            "normal_motion", True)
        self.capabilities["normal_motion"] = False
        mgr = self.printer.lookup_object("oams_manager", None)
        if mgr is not None and hasattr(mgr, "unit_session_lost"):
            mgr.unit_session_lost(self.oams_idx, self.session_lost)

    # ------------------------------------------------- session re-attach (H9e)

    #: After a re-established session, a session-lost report the unit sent
    #: before it (a queued telemetry frame or a held terminal) is stale.
    REATTACH_GRACE_S = 2.0
    #: Klipper's get_config query, which every firmware answers.
    GET_CONFIG_FORMATS = (
        "get_config",
        "config is_config=%c crc=%u is_shutdown=%c move_count=%hu")

    def _session_just_restored(self, when):
        restored = getattr(self, "_session_restored_at", None)
        return (restored is not None and when is not None
                and when - restored < self.REATTACH_GRACE_S)

    def _mcu_session_config(self):
        """The commands Klipper configured this unit's MCU with at connect
        (allocate_oids, every config command, finalize_config, then the init
        commands) and the call that sends one, or None when this Klipper
        does not keep them where OpenAMS can find them."""
        helper = getattr(self.mcu, "_config_helper", None) or self.mcu
        config = list(getattr(helper, "_config_cmds", None) or ())
        init = list(getattr(helper, "_init_cmds", None) or ())
        serial = (getattr(helper, "_serial", None)
                  or getattr(self.mcu, "_serial", None))
        send = getattr(serial, "send", None)
        if (not callable(send) or not config
                or not config[0].startswith("allocate_oids")
                or not config[-1].startswith("finalize_config")):
            return None
        return config + init, send

    def session_reattach_supported(self):
        """Whether OpenAMS can re-establish this unit's session after its
        host watchdog fired, without FIRMWARE_RESTART (H9e).

        A firmware that says so (AMS_CAP_SESSION_REATTACH) can. So can a
        relaying firmware (AMS_CAP_LINK_STATUS: a Cortex Bridge's virtual
        MCU), whose session after a watchdog trip takes Klipper's
        config_reset and a new configuration while the bridge keeps
        running. A firmware that is a real Klipper MCU would shut down on a
        config_reset outside shutdown, so no other unit is tried."""
        caps = getattr(self, "capabilities", None) or {}
        if not (caps.get("session_reattach") or caps.get("link_status")):
            return False
        if getattr(self, "connect_refusal", None):
            return False
        try:
            self.mcu.lookup_command("config_reset")
            self.mcu.lookup_query_command(*self.GET_CONFIG_FORMATS)
        except Exception:
            return False
        return self._mcu_session_config() is not None

    #: The follower's stop after a re-established session is confirmed by
    #: the unit's reply. A Cortex Bridge refuses it while an operation or a
    #: dryer transaction is still in flight on the unit (bridge firmware 28
    #: also until its next loop had seen the new session), so it is tried a
    #: few times a little apart; the manager tries the whole re-attach again
    #: later if it never is.
    REATTACH_STOP_TRIES = 5
    REATTACH_STOP_WAIT_S = 0.2

    def _stop_follower_after_reattach(self):
        if self.oams_follower_cmd is None:
            return True
        for _attempt in range(self.REATTACH_STOP_TRIES):
            self._follower_reply = None
            self.oams_follower_cmd.send([0, FOLLOWER_REVERSE])
            reply = self._await_follower_reply(self.REATTACH_STOP_WAIT_S,
                                               OAMS_STATUS_STOPPED)
            if reply is self._NO_WAIT:
                return False
            if reply is not None and reply["code"] == OAMS_OP_CODE_SUCCESS:
                return True
            if reply is not None:
                # Refused at once: give the unit a moment before the next.
                self.reactor.pause(self.reactor.monotonic()
                                   + self.REATTACH_STOP_WAIT_S)
        return False

    #: How often the manager asks a unit that can re-attach (a Cortex Bridge
    #: slot) whether its session is still configured: a session can go
    #: without a word to Klipper (bridge 48 at each USB-session change), and
    #: the unit's stats are not the only thing that may keep answering.
    SESSION_PROBE_S = 45.0

    def probe_session(self):
        """Ask the unit whether its session is still configured (Klipper's
        get_config). Returns True (configured), False (not configured and not
        shut down: the session went without a word), or None (cannot tell, or
        a latched shutdown, which the unit reports itself). Runs in a reactor
        callback of its own: it waits for the reply. Moves nothing."""
        if not self.session_reattach_supported():
            return None
        error = None
        try:
            get_config = self.mcu.lookup_query_command(
                *self.GET_CONFIG_FORMATS)
            params = get_config.send() or {}
        except Exception as exc:
            params, error = {}, exc
        answered = "is_config" in params
        # One line when the unit stops answering the probe and one when it
        # answers again; never a line per probe while it stays silent.
        if answered == getattr(self, "_probe_unanswered", False):
            self._probe_unanswered = not answered
            if answered:
                logging.info("OAMS unit %s: the session probe is answered"
                             " again", self.oams_idx)
            else:
                logging.warning("OAMS unit %s: the session probe got no"
                                " answer (%s); asking again every %.0f s",
                                self.oams_idx, error or "no reply",
                                self.SESSION_PROBE_S)
        if not answered or params.get("is_shutdown"):
            return None
        return bool(params.get("is_config"))

    #: reattach_session results.
    REATTACHED = "reattached"      # configured again, and in sync
    SESSION_INTACT = "intact"      # the unit's session never went away
    REATTACH_FAILED = "failed"     # try again later

    def reattach_session(self):
        """Re-establish the unit's session after its host watchdog fired
        (H9e). Runs on the reactor in a callback of its own: it queries the
        unit and waits for the replies. Returns REATTACHED once the unit is
        configured again and in sync, SESSION_INTACT when its session was
        never lost (a unit merely silent), REATTACH_FAILED to try again.

        Only motion-free steps: Klipper's get_config, then config_reset and
        the same configuration as at connect (the unit's session, its PTFE
        length), then the state read back from the unit (CLEAR_ERRORS'
        resync: which bay is loaded). Nothing moves: the follower is sent its
        stop, which must be confirmed (a firmware may hold it again with a
        new session), the manager re-arms a loaded lane's follower through
        its normal re-arm path, and a paused print continues with RESUME."""
        if not self.session_reattach_supported():
            return self.REATTACH_FAILED
        get_config = self.mcu.lookup_query_command(*self.GET_CONFIG_FORMATS)
        params = get_config.send() or {}
        configured = params.get("is_config") and not params.get("is_shutdown")
        if (configured and getattr(self, "session_lost", None) is None
                and not getattr(self, "reattach_stop_pending", False)):
            self.session_dropped = None
            return self.SESSION_INTACT
        if not configured:
            commands, send = self._mcu_session_config()
            self.mcu.lookup_command("config_reset").send()
            for command in commands:
                send(command)
            params = get_config.send() or {}
            if not params.get("is_config") or params.get("is_shutdown"):
                logging.warning("OAMS unit %s: the session did not come back"
                                " (configured=%s, shutdown=%s); trying again",
                                self.oams_idx, params.get("is_config"),
                                params.get("is_shutdown"))
                return self.REATTACH_FAILED
            self._session_restored_at = self.reactor.monotonic()
            self.reattach_stop_pending = True
        # The host recorded the follower stopped when the session was lost;
        # the unit must match before the session counts as back (bridge
        # firmware 28 held its standing follower again by itself once a
        # session was configured). Only the manager's re-arm loop may turn it
        # on.
        if not self._stop_follower_after_reattach():
            logging.warning("OAMS unit %s: the follower's stop was not"
                            " confirmed after the session came back; trying"
                            " again", self.oams_idx)
            return self.REATTACH_FAILED
        self.reattach_stop_pending = False
        self.session_dropped = None
        self._session_restored_at = self.reactor.monotonic()
        if getattr(self, "session_lost", None) is not None:
            self.session_lost = None
            self.capabilities.pop("session_lost", None)
            self.capabilities["normal_motion"] = getattr(
                self, "_normal_motion_before_loss", True)
        self.clear_errors()
        # A running dry's vent tuning goes again with the next dryer status.
        self._dryer_vents_sent = False
        # And the link state is asked for again, as after ready.
        if self.ams_get_link_status_cmd is not None:
            self.reactor.register_callback(self._query_link_status)
        try:
            self._ext_session_reattached()
        except Exception:
            # An extension's hook never fails the re-attach: the session is
            # back, and the manager still re-arms the unit's lanes.
            logging.exception("OAMS unit %s: the extension's re-attach hook"
                              " failed", self.oams_idx)
        logging.info("OAMS unit %s: session re-established after its host"
                     " watchdog fired", self.oams_idx)
        return self.REATTACHED

    def _board_status_received(self, params):
        data = self._telemetry_data(params)
        # This legacy response describes one feed path, not all AMS2 bays.
        # Only the full oams_cmd_stats snapshot may update the four-bay state.
        if self.device_family == "ams_ht":
            now = params.get("#receive_time", self.reactor.monotonic())
            # While oams_cmd_stats arrive they carry the unit's own inlet and
            # outlet sensors, and they alone set the bay state. This answer's
            # hub bit can come from elsewhere: a Cortex Bridge reports in it
            # whether it thinks the bay is loaded, which it forgets when the
            # HT goes silent (a power cycle, a firmware update) with the
            # filament still out. Overwriting the outlet sensor with it every
            # poll read as a runout during the next print. Without recent
            # stats this answer is all there is, so it still counts.
            last_stats = getattr(self, "_cmd_stats_time", None)
            if last_stats is None or now - last_stats > self.BOARD_STATS_FRESH_S:
                self._note_f1s(
                    [int(bool(data["filament_present"])), 0, 0, 0], now)
                self.hub_hes_value = [
                    int(bool(data["hub_filament_present"])), 0, 0, 0]
                self._hub_readings = getattr(self, "_hub_readings", 0) + 1
            was_ready = getattr(self, "hardware_snapshot_ready", False)
            self.hardware_snapshot_ready = True
            tag_reader = getattr(self, "tag_reader", None)
            if not was_ready and tag_reader is not None:
                tag_reader.note_hardware_ready()
            # A sign of life only for a unit that never sent oams_cmd_stats.
            # A Cortex Bridge keeps answering this query for a slot whose
            # session it dropped (bridge 48 resets every slot's session at a
            # USB-session change, telling Klipper nothing); counted as life,
            # it kept an AMS HT from ever looking silent, so it was never
            # re-attached and refused every command until FIRMWARE_RESTART.
            if last_stats is None:
                self.last_stats_time = now
        self._publish_telemetry("board", data)

    #: How recent an oams_cmd_stats must be for an AMS HT's board status not
    #: to set its bay sensors (stats come several times a second).
    BOARD_STATS_FRESH_S = 3.0

    #: Dryer states that mean a cycle is in progress (C1 §4.4).
    _DRYER_RUNNING_STATES = ("preheat", "hold", "timed_dry", "cooldown")

    def _dryer_blocked_by_load(self):
        """For a unit reporting AMS_CAP_DRYER_REQUIRES_UNLOADED: the bay
        whose filament is out to the toolhead (the loaded bay, else a bay
        whose hub sensor still sees filament), which keeps it from drying.
        None when nothing is out, or for any other unit."""
        if not self.capabilities.get("dryer_requires_unloaded"):
            return None
        if getattr(self, "current_spool", None) is not None:
            return self.current_spool
        for bay, hub in enumerate(getattr(self, "hub_hes_value", None) or ()):
            if hub:
                return bay
        return None

    def _dryer_can_rotate(self):
        """Whether OAMS_DRYER_START ROTATE=1 can reach this unit: it
        publishes AMS_CAP_DRYER_SPOOL_ROTATION and has the start that carries
        it (bridge 20)."""
        return bool(self.capabilities.get("spool_rotation_during_drying")
                    and getattr(self, "ams_ht_dryer_start2_cmd", None)
                    is not None)

    def _dryer_rotation_blocked_by_load(self):
        """The bay whose filament is out (loaded, or seen at the hub), which
        keeps the spools from turning while drying; None when nothing is
        out. Any unit: a turning spool would drag loaded filament."""
        if getattr(self, "current_spool", None) is not None:
            return self.current_spool
        for bay, hub in enumerate(getattr(self, "hub_hes_value", None) or ()):
            if hub:
                return bay
        return None

    def _print_active(self):
        """True while a print runs or is paused: no spool may turn then."""
        printer = getattr(self, "printer", None)
        stats = printer.lookup_object("print_stats", None) \
            if printer is not None else None
        if stats is None:
            return False
        try:
            state = stats.get_status(self.reactor.monotonic()).get("state")
        except Exception:  # noqa: BLE001 - no print state means no print
            return False
        return state in ("printing", "paused")

    def _dryer_rotating(self):
        """True while a dry this session started with ROTATE=1 runs. Its
        spools turn freely, so its filament is back out of the first stage
        and the unit cannot feed. It ends with the drying (not the
        cooldown after it)."""
        if not self._dryer_heating():
            self._dryer_rotate_started = False
        return bool(getattr(self, "_dryer_rotate_started", False))

    def _dryer_blocks_feeding(self):
        """Why this unit's dryer keeps it from feeding now: "rotating" (its
        spools turn), "drying" (a unit that does not feed while it dries) or
        None. Only a unit publishing AMS_CAP_DRYER_FEEDS_WHILE_DRYING feeds
        during a dry, and only without rotation."""
        rotating = self._dryer_rotating()     # also forgets an ended cycle
        if not self._dryer_heating():
            return None
        if rotating:
            return "rotating"
        if not self.capabilities.get("dryer_feeds_while_drying"):
            return "drying"
        return None

    def _dryer_cycle_running(self):
        """True while the firmware reports a dryer cycle in progress, whether
        this session started it or adopted it from an earlier one, the
        cooldown after it included. What it blocks is _dryer_heating's."""
        data = (getattr(self, "_telemetry", None) or {}).get("dryer") or {}
        return data.get("state_name") in self._DRYER_RUNNING_STATES

    _DRYER_HEATING_STATES = ("preheat", "hold", "timed_dry")

    def _dryer_heating(self):
        """True while the unit dries, which blocks a new dry start, a load
        from a unit that does not feed while it dries, and Reset's light
        clear. The cooldown a Cortex Bridge reports after a dry blocks none
        of them (2026-11-14): the bridge drives nothing then and the unit is
        off; an AMS 2 Pro cannot feed while drying because its heater PWM
        shares the BLDC pins, and its heater is off. A cooldown in which the
        unit still reports its heater on still counts as drying."""
        data = (getattr(self, "_telemetry", None) or {}).get("dryer") or {}
        state = data.get("state_name")
        if state in self._DRYER_HEATING_STATES:
            return True
        return state == "cooldown" and self._heater_duty_reported() and \
            (data.get("heater_permille") or 0) > 0

    def _heater_duty_reported(self):
        """False when the firmware says its dryer report carries no heater
        duty or fan speed (AMS_CAP_HEATER_DUTY = 0: Cortex Bridge 78 and
        later on the AMS HT and AMS 2 Pro, whose own dryer report has
        neither). heater_permille and fan_permille then read 0 without
        measuring anything, so they are shown as not reported and never
        count as a heater on. Absent (older bridges, OpenAMS boards):
        reported, as before."""
        consts = getattr(self, "firmware_constants", None) or {}
        if "AMS_CAP_HEATER_DUTY" not in consts:
            return True
        try:
            return int(consts["AMS_CAP_HEATER_DUTY"]) != 0
        except (TypeError, ValueError):
            return True

    def _dryer_status_received(self, params):
        data = self._telemetry_data(params)
        for raw, friendly in (("target_centic", "target_c"),
                              ("heater_centic", "heater_c"),
                              ("chamber_centic", "chamber_c")):
            value = data[raw]
            data[friendly] = None if value == -32768 else value / 100.0
        data["state_name"] = {
            0: "off", 1: "preheat", 2: "hold", 3: "timed_dry",
            4: "cooldown", 5: "fault",
        }.get(data["state"], "unknown")
        data["fault_name"] = self._controller_fault_name(data["fault"])
        data["humidity_gm3"] = data["humidity_mgm3"] / 1000.0
        data["vent_position_name"] = {
            0: "unknown", 1: "closed", 2: "open",
        }.get(data["vent_position"], "unknown")
        if (not getattr(self, "_dryer_seen", False)
                and data["state_name"] in self._DRYER_RUNNING_STATES):
            # A firmware may keep a cycle running when the host session ends
            # (C1 §4.4 / §6.2): the first status of this session shows it.
            # It is adopted as it is, never stopped or restarted here.
            logging.info(
                "OAMS[%s]: adopting a dryer cycle already running (%s,"
                " target %s C, %s s left)", self.oams_idx,
                data["state_name"], data.get("target_c"),
                data.get("remaining_s"))
        self._dryer_seen = True
        self._publish_telemetry("dryer", data)
        self._dryer_vents_follow(data["state_name"])

    # The states in which the bridge's vent loop drives a dry. "cooldown" is
    # not one: the unit ends it by itself.
    _DRYER_VENT_STATES = ("preheat", "hold", "timed_dry")

    def _dryer_vents_follow(self, state):
        """A Cortex Bridge drives the vents of a dry it adopted after its own
        restart only once the host sends the vent tuning again (bridge
        ops_dryer vent_step), and a restart of the bridge restarts this
        session too. So the first status of a session (or after a re-attach)
        that shows a dry running sends the dry's own tuning again, once: the
        one its start sent, kept per unit. A dry this host did not start has
        none, and its vents stay the unit's. A dry that ended is forgotten."""
        if state in self._DRYER_VENT_STATES:
            if getattr(self, "_dryer_vents_sent", False):
                return
            self._dryer_vents_sent = True
            self.reactor.register_async_callback(
                lambda eventtime: self._resend_dryer_vents())
        elif state in ("off", "fault"):
            self._dryer_vents_sent = False
            if (getattr(self, "_dryer_vent_args", None) is not None
                    or not getattr(self, "_dryer_vents_checked", False)):
                self._forget_dryer_vents()

    def _resend_dryer_vents(self):
        tuning_cmd = getattr(self, "ams_dryer_vent_tuning_cmd", None)
        args = self._recall_dryer_vents()
        if tuning_cmd is None or args is None:
            return
        try:
            params = tuning_cmd.send(list(args))
        except Exception:
            logging.exception("OAMS[%s]: sending the dryer vent tuning again"
                              " failed", self.oams_idx)
            return
        result = -1 if params is None else params.get("result", -1)
        logging.info("OAMS[%s]: dryer vent tuning sent again for the running"
                     " dry (%s): %s", self.oams_idx,
                     "the bridge drives the vents" if args[-1]
                     else "the unit moves its vents",
                     self._AMS_HT_RESULTS.get(result, "unknown"))

    def _dryer_vent_key(self):
        name = getattr(self, "name", None)
        return name.split()[-1] if isinstance(name, str) else None

    def _dryer_vent_path(self):
        printer = getattr(self, "printer", None)
        if printer is None or self._dryer_vent_key() is None:
            return None
        mgr = printer.lookup_object("oams_manager", None)
        start = getattr(printer, "get_start_args", None)
        main = (start() or {}).get("config_file") if callable(start) else None
        for config in (getattr(mgr, "openams_config_path", None), main):
            if isinstance(config, str) and os.path.isfile(config):
                return os.path.join(os.path.dirname(config), DRYER_VENT_FILE)
        return None

    def _dryer_vent_file(self, update=None):
        """The per-unit records of the file, after `update(records)` when
        given (then written back). {} when there is no file or it cannot be
        read."""
        path = self._dryer_vent_path()
        if path is None:
            return {}
        try:
            with open(path) as handle:
                records = json.load(handle)
            if not isinstance(records, dict):
                records = {}
        except (OSError, ValueError):
            records = {}
        if update is not None:
            update(records)
            tmp = path + ".tmp"
            try:
                with open(tmp, "w") as handle:
                    json.dump(records, handle, sort_keys=True)
                os.replace(tmp, path)
            except OSError:
                logging.info("OAMS[%s]: the dryer vent record was not saved"
                             " to %s", self.oams_idx, path)
        return records

    def _remember_dryer_vents(self, args):
        self._dryer_vent_args = list(args)
        self._dryer_vents_checked = True
        key = self._dryer_vent_key()
        self._dryer_vent_file(
            lambda records: records.__setitem__(key, list(args)))

    def _recall_dryer_vents(self):
        args = getattr(self, "_dryer_vent_args", None)
        if args is None and not getattr(self, "_dryer_vents_checked", False):
            self._dryer_vents_checked = True
            stored = self._dryer_vent_file().get(self._dryer_vent_key())
            if (isinstance(stored, list)
                    and len(stored) == len(DRYER_VENT_OPTIONS) + 1):
                args = self._dryer_vent_args = [int(v) for v in stored]
        return args

    def _forget_dryer_vents(self):
        self._dryer_vent_args = None
        self._dryer_vents_checked = True
        key = self._dryer_vent_key()
        if key is not None and key in self._dryer_vent_file():
            self._dryer_vent_file(lambda records: records.pop(key, None))

    def clear_errors(self):
        for i in range(self.bay_count):
            self.set_led_error(i, 0)
        # CLEAR_ERRORS is the resync point: any replies still owed for
        # abandoned ops are no longer wanted, and a refused load waiting to
        # be sent again is not sent, nor a completion held for its hub check.
        self._drop_held_load()
        self._drop_hub_hold()
        # A reverse follower failure belongs to the unload it stopped: once
        # that unload is reset (or abandoned), it must not stop the next one
        # at its first OAMSM_CHECK_STOP.
        self.follower_failed = None
        self._gen_queue.clear()
        self._active_action = None
        self._active_gen = None
        self.current_spool = self.determine_current_spool()

    def set_led_error(self, idx, value):
        if self.oams_set_led_error_cmd is None:
            return
        logging.info("OAMS: setting LED %d to %d", idx, value)
        self.oams_set_led_error_cmd.send([idx, value])

    def determine_current_spool(self):
        if self.oams_spool_query_spool_cmd is None:
            return None
        params = self.oams_spool_query_spool_cmd.send()
        if params is not None and 0 <= params.get("spool", -1) < self.bay_count:
            return params["spool"]
        return None

    # ---------------------------------------------------------------- commands

    def register_commands(self):
        oams_id = str(self.oams_idx)
        gcode = self.printer.lookup_object("gcode")
        for name, handler, desc in (
            ("OAMS_LOAD_SPOOL", self.cmd_OAMS_LOAD_SPOOL,
             self.cmd_OAMS_LOAD_SPOOL_help),
            ("OAMS_UNLOAD_SPOOL", self.cmd_OAMS_UNLOAD_SPOOL,
             self.cmd_OAMS_UNLOAD_SPOOL_help),
            ("OAMS_DRYER_START", self.cmd_OAMS_DRYER_START,
             self.cmd_OAMS_DRYER_START_help),
            ("OAMS_DRYER_STOP", self.cmd_OAMS_DRYER_STOP,
             self.cmd_OAMS_DRYER_STOP_help),
            ("OAMS_CLEAR_FAULT", self.cmd_OAMS_CLEAR_FAULT,
             self.cmd_OAMS_CLEAR_FAULT_help),
            ("OAMS_RFID_SCAN", self.cmd_OAMS_RFID_SCAN,
             self.cmd_OAMS_RFID_SCAN_help),
            ("OAMS_FOLLOWER", self.cmd_OAMS_FOLLOWER, self.cmd_OAMS_FOLLOWER_help),
            ("OAMS_CALIBRATE_PTFE_LENGTH", self.cmd_OAMS_CALIBRATE_PTFE_LENGTH,
             self.cmd_OAMS_CALIBRATE_PTFE_LENGTH_help),
            ("OAMS_CALIBRATE_HUB_HES", self.cmd_OAMS_CALIBRATE_HUB_HES,
             self.cmd_OAMS_CALIBRATE_HUB_HES_help),
            ("OAMS_PID_AUTOTUNE", self.cmd_OAMS_PID_AUTOTUNE,
             self.cmd_OAMS_PID_AUTOTUNE_help),
            ("OAMS_PID_SET", self.cmd_OAMS_PID_SET, self.cmd_OAMS_PID_SET_help),
            ("OAMS_CURRENT_PID_SET", self.cmd_OAMS_CURRENT_PID_SET,
             self.cmd_OAMS_CURRENT_PID_SET_help),
        ):
            gcode.register_mux_command(name, "OAMS", oams_id, handler, desc=desc)
        self._ext_register_commands(gcode, oams_id)

    # ------------------------------------------------ standalone blocking wait

    def _wait_for_action(self, timeout=OAMS_ACTION_TIMEOUT):
        """Bounded wait used by the low-level OAMS_* commands when no runtime is
        driving completion. Times out instead of hanging on a lost reply.
        Returns True if the wait timed out (the firmware op may still be
        running and should be cancelled where possible)."""
        endtime = self.reactor.monotonic() + timeout
        while self.action_status is not None:
            if self.reactor.monotonic() >= endtime:
                logging.warning("OAMS[%s]: timed out waiting for firmware status",
                                self.oams_idx)
                self.action_status_code = OAMS_OP_CODE_ERROR_UNSPECIFIED
                self.action_status = None
                return True
            self.reactor.pause(self.reactor.monotonic() + POLL_INTERVAL)
        return False

    # --------------------------------------------------------------- PID setup

    cmd_OAMS_CURRENT_PID_SET_help = "Set the PID values for the rewind current sensor"

    def cmd_OAMS_CURRENT_PID_SET(self, gcmd):
        p, i, d = gcmd.get_float("P"), gcmd.get_float("I"), gcmd.get_float("D")
        t = gcmd.get_float("TARGET", self.current_target)
        self._require_cmd(
            self.oams_current_pid_cmd, "rewind current PID command")
        self.oams_current_pid_cmd.send(
            [self.float_to_u32(p), self.float_to_u32(i),
             self.float_to_u32(d), self.float_to_u32(t)])
        self.current_kp, self.current_ki, self.current_kd = p, i, d
        self.current_target = t
        gcmd.respond_info("Current PID values set to P=%f I=%f D=%f TARGET=%f"
                          % (p, i, d, t))

    cmd_OAMS_PID_SET_help = "Set the PID values for the OAMS hub motor"

    def cmd_OAMS_PID_SET(self, gcmd):
        p, i, d = gcmd.get_float("P"), gcmd.get_float("I"), gcmd.get_float("D")
        t = gcmd.get_float("TARGET", self.fps_target)
        self._require_cmd(self.oams_pid_cmd, "PID command")
        self.oams_pid_cmd.send([self.float_to_u32(p), self.float_to_u32(i),
                                self.float_to_u32(d), self.float_to_u32(t)])
        self.kp, self.ki, self.kd, self.fps_target = p, i, d, t
        gcmd.respond_info("PID values set to P=%f I=%f D=%f TARGET=%f"
                          % (p, i, d, t))

    cmd_OAMS_PID_AUTOTUNE_help = "Report that automatic PID tuning is unsupported"

    def cmd_OAMS_PID_AUTOTUNE(self, gcmd):
        raise gcmd.error(
            "OAMS PID autotune is unsupported; use OAMS_PID_SET and "
            "OAMS_CURRENT_PID_SET with qualified values")

    # ----------------------------------------------------- firmware op senders

    def _require_dryer(self, gcmd):
        """Refuse at once, with a reason, a dryer command on a unit whose
        firmware reports no dryer (C3: a refusal is never silently ignored)."""
        if not self.capabilities.get("dryer", True):
            raise gcmd.error("This unit has no dryer")

    def _require_rfid(self, gcmd):
        """Refuse at once a tag command on a unit whose firmware reports no
        RFID reader."""
        if not self.capabilities.get("rfid", True):
            raise gcmd.error("This unit has no RFID reader")

    def _require_cmd(self, cmd, name):
        if cmd is None:
            raise self.printer.command_error(
                "OAMS[%s]: %s unavailable (MCU not connected or firmware"
                " initialization failed; see klippy.log)" % (self.oams_idx, name))
        return cmd

    @staticmethod
    def _wire_gen(gen):
        # The gen rides as a single byte (%c). The reducer already keeps op_gen
        # in 0..255; the standalone fallback path passes gen=None -> 0 (unused).
        return 0 if gen is None else (gen & 0xFF)

    @staticmethod
    def _wire_gen32(gen):
        # Protocol v4: the complete logical generation; gen=None -> 0 (unused).
        return 0 if gen is None else (gen & 0xFFFFFFFF)

    def _note_active(self, action, gen):
        # Protocol v4 only: remember the exact operation in flight so a stale
        # completion cannot move the driver mirrors (see _apply_action_status4).
        if self._use_wide_gen_protocol:
            self._active_action = action
            self._active_gen = self._wire_gen32(gen)

    def _track_gen(self, gen):
        # Legacy protocol only: remember the gen so the next completion can be
        # tagged with it. Under the *2 and v4 protocols the firmware echoes
        # the gen.
        if not self._use_gen_protocol:
            self._gen_queue.append(gen)

    def _require_motion(self):
        reason = ams_family.motion_block_reason(
            getattr(self, "capabilities", {}) or {})
        if reason is not None:
            raise self.printer.command_error(reason)

    def start_load_spool(self, spool_idx, gen=None):
        self._require_motion()
        # H10 (driver mechanism): a bay whose PTFE length is unset (None), 0,
        # or outside the uint32 wire range cannot be loaded — the unit would
        # either reject the 0 or feed against a wrong path. Validate before
        # resolving or sending anything, so a refusal leaves no partial state
        # and no phantom FIFO entry. The reducer refuses this earlier with the
        # same user-facing message; this is the per-unit backstop. A driver
        # that declares no length at all (a bare/legacy unit) has nothing to
        # validate or send and keeps its previous behavior.
        length = None
        if (getattr(self, "ptfe_lengths", None) is not None
                or getattr(self, "filament_path_length", None) is not None):
            length = self._ptfe_length_for_bay(spool_idx)
            if (length is None or length <= 0
                    or length > PTFE_LENGTH_MAX_CLICKS):
                raise self.printer.command_error(
                    "%s has no PTFE length; %s" % (
                        self.spool_label(spool_idx),
                        S.ptfe_length_advice(self.ptfe_how,
                                             self.name.split()[-1],
                                             self.oams_idx, spool_idx)))
        # Resolve the command and SEND before mutating any state: a lookup or
        # send failure must leave no phantom FIFO entry and no stuck sentinel
        # (a stale FIFO entry would desync completion matching for every
        # subsequent op on legacy firmware). The reply cannot race the
        # bookkeeping below — replies are marshalled back onto this same
        # reactor thread and only run after we return.
        #
        # F9: when the firmware advertises oams_cmd_load_spool3, send ONLY it,
        # with the bay's length. Programming the register and requesting the
        # load atomically closes the window in which the separate length write
        # could be lost or land on another bay. The path is taken only when
        # there is a length to program (a driver declaring no PTFE length has
        # nothing to write and keeps its legacy send).
        # The v4 family has no atomic variant: it sends the length write and
        # then load4, like the plain *2 family.
        atomic = (getattr(self, "oams_load_spool3_cmd", None) is not None
                  and length is not None
                  and not self._use_wide_gen_protocol)
        if self._use_wide_gen_protocol:
            cmd = self._require_cmd(
                self.oams_load_spool4_cmd, "protocol-v4 load command")
            args = [spool_idx, self._wire_gen32(gen)]
        elif atomic:
            cmd = self._require_cmd(self.oams_load_spool3_cmd, "load command")
            args = [spool_idx, self._wire_gen(gen), int(length)]
        elif self._use_gen_protocol:
            cmd = self._require_cmd(self.oams_load_spool2_cmd, "load command")
            args = [spool_idx, self._wire_gen(gen)]
        else:
            cmd = self._require_cmd(self.oams_load_spool_cmd, "load command")
            args = [spool_idx]
        # These handles use the same default MCU queue, so the length reaches
        # firmware before its load command. Re-send it on every load (never a
        # stale or 0 value) whenever the unit exposes the length register.
        if length is not None and not atomic:
            length_cmd = getattr(self, "oams_ptfe_length_cmd", None)
            if length_cmd is not None:
                length_cmd.send([int(length)])
        cmd.send(args)
        reactor = getattr(self, "reactor", None)
        self._last_load = {"bay": spool_idx, "gen": gen,
                           "at": (reactor.monotonic() if reactor is not None
                                  else 0.0),
                           "retried": False, "cancelled": False,
                           "held": False}
        if hasattr(self, "filament_path_length"):
            self._selected_path_length = self._ptfe_length_for_bay(spool_idx)
            self._selected_ptfe_bay = spool_idx
        self._pending_bay = spool_idx
        self._track_gen(gen)
        self.action_status_code = None
        # Each started load may be confirmed once, whatever came before it.
        self._arrival_sent_gen = None
        self.action_status = OAMS_STATUS_LOADING
        self._note_active(self.status_loading, gen)

    def start_unload_spool(self, gen=None):
        self._require_motion()
        self._last_load = None
        if self._use_wide_gen_protocol:
            cmd = self._require_cmd(
                self.oams_unload_spool4_cmd, "protocol-v4 unload command")
            cmd.send([self._wire_gen32(gen)])
        elif self._use_gen_protocol:
            cmd = self._require_cmd(self.oams_unload_spool2_cmd, "unload command")
            cmd.send([self._wire_gen(gen)])
        else:
            cmd = self._require_cmd(self.oams_unload_spool_cmd, "unload command")
            cmd.send([])
        # What was latched when the unload started: a motion fault latched
        # after this is the unload's own (_fault_raised_in_unload).
        self._unload_fault_start = self._motion_fault_now()
        self._track_gen(gen)
        self.action_status_code = None
        self.action_status = OAMS_STATUS_UNLOADING
        self._note_active(self.status_unloading, gen)

    def start_calibrate(self, kind, bay, gen=None):
        self._require_motion()
        self._last_load = None
        if self._use_wide_gen_protocol:
            cmd = self._require_cmd(
                self.oams_calibrate_hub_hes4_cmd if kind == "hub_hes"
                else self.oams_calibrate_ptfe_length4_cmd,
                "protocol-v4 calibrate command")
            cmd.send([bay, self._wire_gen32(gen)])
        elif (self._use_gen_protocol and kind == "ptfe"
                and getattr(self, "oams_calibrate_ptfe_length3_cmd", None)
                is not None
                and getattr(self, "_ptfe_calibration_max_clicks", None)):
            self.oams_calibrate_ptfe_length3_cmd.send(
                [bay, self._wire_gen(gen),
                 int(self._ptfe_calibration_max_clicks)])
        elif self._use_gen_protocol:
            cmd = self._require_cmd(
                self.oams_calibrate_hub_hes2_cmd if kind == "hub_hes"
                else self.oams_calibrate_ptfe_length2_cmd,
                "calibrate command")
            cmd.send([bay, self._wire_gen(gen)])
        else:
            cmd = self._require_cmd(
                self.oams_calibrate_hub_hes_cmd if kind == "hub_hes"
                else self.oams_calibrate_ptfe_length_cmd,
                "calibrate command")
            cmd.send([bay])
        self._track_gen(gen)
        self.action_status_code = None
        self.action_status_value = None
        self._arrival_sent_gen = None
        self.action_status = OAMS_STATUS_CALIBRATING
        self.ptfe_calibrating = kind == "ptfe"
        self._note_active(self.status_calibrating, gen)

    def load_spool_cancel(self):
        if self._cancel_held_load():
            return "OAMS load spool operation cancelled"
        if getattr(self, "_last_load", None) is not None:
            self._last_load["cancelled"] = True
        if self._use_wide_gen_protocol:
            return self.cancel_operation(self.status_loading, 0)
        if self.oams_load_spool_cancel_cmd is None:
            return "OAMS load spool cancel command not available on this firmware"
        self.oams_load_spool_cancel_cmd.send()
        return "OAMS load spool operation cancelled"

    def cancel_operation(self, action, gen=None):
        """Cancel one named operation.

        Protocol v4 names both the action and the full generation, so a
        delayed or cross-action cancel cannot affect a newer operation. Older
        firmware can cancel a load only, with its original command.
        """
        if action == self.status_loading and self._cancel_held_load():
            return "OAMS load spool operation cancelled"
        if self._use_wide_gen_protocol:
            cmd = self._require_cmd(
                self.oams_cancel4_cmd, "protocol-v4 cancel command")
            cmd.send([action, self._wire_gen32(gen)])
            return "OAMS operation cancellation requested"
        if action != self.status_loading:
            return "OAMS unload cancel requires protocol v4 firmware"
        return self.load_spool_cancel()

    REVERSE_FOLLOWER_REFUSAL = (
        "this unit has no reverse follower; its unload retracts the filament"
        " on its own")

    @property
    def has_reverse_follower(self):
        """False only for a firmware that reports AMS_CAP_REVERSE_FOLLOWER=0
        (absent or 1: the reverse follower exists, as always)."""
        return self.capabilities.get("reverse_follower") is not False

    @property
    def has_follower_standby(self):
        """True only for a firmware that reports AMS_CAP_FOLLOWER_STANDBY
        (1 or more): its follower can rest between prints with the loaded bay
        kept."""
        caps = getattr(self, "capabilities", None) or {}
        return caps.get("follower_standby") is True

    @property
    def follower_standby_level(self):
        """0 without follower standby, else the AMS_CAP_FOLLOWER_STANDBY
        value: 1 for Cortex Bridge firmware 41 and 42, whose standby is never
        sent, 2 (oams_state.FOLLOWER_STANDBY_FIXED) from firmware 43."""
        caps = getattr(self, "capabilities", None) or {}
        level = caps.get("follower_standby_level")
        if type(level) is int:
            return level
        return 1 if caps.get("follower_standby") is True else 0

    FOLLOWER_STANDBY_REFUSAL = "this unit has no follower standby"
    FIRST_FOLLOWER_STANDBY_REFUSAL = (
        "this unit's follower standby needs Cortex Bridge firmware 43")

    #: How long an enable request waits for the firmware's reply. A forward
    #: follower is answered at once.
    FOLLOWER_REPLY_WAIT = 0.3
    #: A reverse follower is answered only once the unit is pulling back:
    #: Cortex Bridge 15 replies after the unit has answered the command (a
    #: brief stop first on an AMS 1) and its buffer has settled, and refuses
    #: only a unit that has gone silent. The unload macro retracts the
    #: extruder right after this returns, so it never returns on a timeout as
    #: if accepted: a firmware that answers follower requests and leaves this
    #: one unanswered (or whose link drops meanwhile) has not confirmed it,
    #: and the unload stops before it retracts.
    #: Bridge 15's slowest healthy answer is ~4 s (an AMS 1 from a saturated
    #: buffer, stop first, with an AMS error clearing meanwhile).
    REVERSE_FOLLOWER_REPLY_WAIT = 4.5

    def set_oams_follower(self, enable, direction):
        """Send a follower request. The firmware replies at once with an
        `oams_action_status` for the follower action (C1 §4.2); a refusal
        (any code but success, e.g. a reverse follow it cannot do) is
        returned as a :class:`FollowerResult` and recorded in
        `follower_refusal`. An accepted request, a disable (always accepted)
        and a firmware that sends no reply return None, as before.

        `enable` FOLLOWER_STANDBY (2) rests the follower with the loaded bay
        kept, on a unit that publishes AMS_CAP_FOLLOWER_STANDBY 2 or more
        (Cortex Bridge firmware 43; 1 is refused unsent); it moves
        nothing, so it needs no motion permission, and the unit answers it
        as stopped."""
        if enable == FOLLOWER_STANDBY:
            return self._set_follower_standby(direction)
        if enable:
            self._require_motion()
        if self.oams_follower_cmd is None:
            return None
        if enable and direction == FOLLOWER_REVERSE \
                and not self.has_reverse_follower:
            # AMS_CAP_REVERSE_FOLLOWER=0: refused here, never sent. The
            # unit's own unload retracts after the host's cut.
            self.follower_refusal = self.REVERSE_FOLLOWER_REFUSAL
            return FollowerResult(refused=True,
                                  reason=self.REVERSE_FOLLOWER_REFUSAL)
        self.follower_refusal = None
        self.follower_failed = None
        self.forward_follower_failed = None
        self._follower_reply = None
        self.oams_follower_cmd.send([enable, direction])
        if not enable:
            return None
        reverse = direction == FOLLOWER_REVERSE
        # A C1 firmware always answers (§4.2); only one from before C1 may
        # not, and keeps the old "no reply is accepted".
        answers = (self.protocol_version is not None
                   or self._follower_replies_seen)
        reply = self._await_follower_reply(
            self.REVERSE_FOLLOWER_REPLY_WAIT if reverse
            else self.FOLLOWER_REPLY_WAIT,
            OAMS_STATUS_REVERSE_FOLLOWING if reverse
            else OAMS_STATUS_FORWARD_FOLLOWING)
        if reply is self._NO_WAIT and not (reverse and answers):
            return None      # where pausing is not allowed: as before
        if reply is None or reply is self._NO_WAIT:
            if not (reverse and answers):
                return None  # a firmware that never answers: as before
            reason = ("the unit did not confirm the reverse follower within"
                      " %g s%s" % (self.REVERSE_FOLLOWER_REPLY_WAIT,
                                     " (its link is down)"
                                     if self.link_reachable is False else ""))
            self.follower_refusal = reason
            logging.warning("OAMS[%s]: %s", self.oams_idx, reason)
            return FollowerResult(refused=True, reason=reason)
        if reply["code"] == OAMS_OP_CODE_SUCCESS:
            return None
        reason = "the unit refused the %s follower (%s)" % (
            "forward" if direction else "reverse",
            self._follower_failure_detail(reply["code"], reply.get("value")))
        self.follower_refusal = reason
        logging.warning("OAMS[%s]: %s", self.oams_idx, reason)
        return FollowerResult(refused=True, reason=reason)

    def _set_follower_standby(self, direction):
        if not self.has_follower_standby:
            # Never sent to a unit that does not publish the capability.
            self.follower_refusal = self.FOLLOWER_STANDBY_REFUSAL
            return FollowerResult(refused=True,
                                  reason=self.FOLLOWER_STANDBY_REFUSAL)
        if self.follower_standby_level < FOLLOWER_STANDBY_FIXED:
            # Nor to one with only the first standby (Cortex Bridge firmware
            # 41 and 42), which made an AMS 2 Pro stop reacting to newly
            # inserted filament.
            self.follower_refusal = self.FIRST_FOLLOWER_STANDBY_REFUSAL
            return FollowerResult(refused=True,
                                  reason=self.FIRST_FOLLOWER_STANDBY_REFUSAL)
        if self.oams_follower_cmd is None:
            return None
        self.follower_refusal = None
        self.follower_failed = None
        self._follower_reply = None
        self.oams_follower_cmd.send([FOLLOWER_STANDBY, direction])
        reply = self._await_follower_reply(self.FOLLOWER_REPLY_WAIT,
                                           OAMS_STATUS_STOPPED)
        if reply is None or reply is self._NO_WAIT:
            return None
        if reply["code"] == OAMS_OP_CODE_SUCCESS:
            return None
        reason = "the unit refused the follower standby (%s)" % (
            self._follower_failure_detail(reply["code"], reply.get("value")))
        self.follower_refusal = reason
        logging.warning("OAMS[%s]: %s", self.oams_idx, reason)
        return FollowerResult(refused=True, reason=reason)

    _NO_WAIT = object()

    def _await_follower_reply(self, wait=None, action=None):
        """The firmware's reply to the follower request just sent: the first
        one for `action` (a reply for another follower action, e.g. a stop
        or an unload that took over, is not this request's answer). None
        when none came within `wait`, or the device's link dropped meanwhile;
        _NO_WAIT where pausing is not allowed."""
        deadline = self.reactor.monotonic() + (
            self.FOLLOWER_REPLY_WAIT if wait is None else wait)
        self._follower_waiting = True
        try:
            while True:
                reply = self._follower_reply
                if reply is not None:
                    if (action is None or reply["action"] == action
                            or self._no_spool_refusal(reply, action)):
                        return reply
                    self._follower_reply = None  # not this request's answer
                    continue
                now = self.reactor.monotonic()
                if now >= deadline or self.link_reachable is False:
                    return None
                try:
                    self.reactor.pause(min(deadline, now + 0.02))
                except Exception:
                    return self._NO_WAIT
        finally:
            self._follower_waiting = False

    @staticmethod
    def _no_spool_refusal(reply, action):
        """Whether `reply` refuses a follower enable for `action` because
        the unit detects no spool: the mainboard firmware answers that with
        a STOPPED status, not the requested direction (it sends nothing for
        an accepted request). Without this the refusal went unread: a legacy
        unit's enable read as accepted, a C1 unit's reverse enable as
        unconfirmed after the full wait."""
        return (action in (OAMS_STATUS_FORWARD_FOLLOWING,
                           OAMS_STATUS_REVERSE_FOLLOWING)
                and reply["action"] == OAMS_STATUS_STOPPED
                and reply["code"] == OAMS_OP_CODE_NO_SPOOL_IN_BAY)

    def _follower_failure_detail(self, code, value):
        """A follower refusal or failure in words: the unit's reason when it
        reports one (AMS_CAP_OP_REASON), else the code."""
        return (self._failure_reason(code, value, calibrating=False)
                or S.describe_code(code))

    def _reverse_follower_failed(self, code, value=None):
        """The acknowledged reverse follower stopped (the unit's own error,
        or it went silent): the extruder must not go on retracting against
        it. Recorded for the manager, which raises it at the macro's next
        OpenAMS step, and the lane no longer reads as following. Runs on
        the reactor thread (from _apply_action_status)."""
        reason = "the unit's reverse follower stopped (%s)" % (
            self._follower_failure_detail(code, value))
        self.follower_refusal = reason
        self.follower_failed = reason
        logging.warning("OAMS[%s]: %s", self.oams_idx, reason)
        runtime = self.runtime
        if runtime is None:
            return
        lane = runtime.get_state().lanes.get(getattr(self, "fps_name", None))
        unit = getattr(lane, "unit", None)
        if unit is not None and unit[0] == self.oams_idx:
            runtime.dispatch(S.FollowerApplied(self.fps_name, unit, False))

    def _forward_follower_failed(self, code, value=None):
        """The acknowledged forward follower stopped (the unit's own error):
        the extruder pulls against a unit that no longer feeds. The lane no
        longer reads as following, and the manager pauses a print that this
        lane feeds (OAMSManager._check_printing_unit_faults). Runs on the
        reactor thread (from _apply_action_status)."""
        reason = "the unit's forward follower stopped (%s)" % (
            self._follower_failure_detail(code, value))
        self.follower_refusal = reason
        self.forward_follower_failed = reason
        self.forward_follower_failures += 1
        logging.warning("OAMS[%s]: %s", self.oams_idx, reason)
        runtime = getattr(self, "runtime", None)
        if runtime is None:
            return
        lane = runtime.get_state().lanes.get(getattr(self, "fps_name", None))
        unit = getattr(lane, "unit", None)
        if unit is not None and unit[0] == self.oams_idx:
            runtime.dispatch(S.FollowerApplied(self.fps_name, unit, False))

    # --------------------------------------------- low-level OAMS_* commands

    def _result_message(self, code, verb):
        if code == OAMS_OP_CODE_SUCCESS:
            return "Spool %sed successfully" % verb
        if code == OAMS_OP_CODE_CANCEL:
            return "Spool %sing cancelled" % verb
        return "Spool %sing failed (%s)" % (verb, S.describe_code(code))

    cmd_OAMS_LOAD_SPOOL_help = "Load a specific bay on this OAMS"

    def cmd_OAMS_LOAD_SPOOL(self, gcmd):
        bay = gcmd.get_int("SPOOL", minval=0, maxval=self.bay_count - 1)
        if self.runtime is not None:
            # Route through the store so it is the single source of truth (and
            # the bay gets runout protection if it belongs to a group).
            result = self.runtime.request(
                self.fps_name, S.LoadBay(self.fps_name, (self.oams_idx, bay))).wait()
            if result.ok or result.code == OAMS_OP_CODE_CANCEL:
                gcmd.respond_info(result.message)
            else:
                raise gcmd.error(result.message)
            return
        # Standalone fallback (no manager bound): bounded blocking.
        self.start_load_spool(bay)
        if self._wait_for_action():
            # The firmware op is still running; tell it to stop feeding.
            self.load_spool_cancel()
        code = self.action_status_code
        if code in (OAMS_OP_CODE_SUCCESS, OAMS_OP_CODE_CANCEL):
            gcmd.respond_info(self._result_message(code, "load"))
        else:
            raise gcmd.error(self._result_message(code, "load"))

    cmd_OAMS_UNLOAD_SPOOL_help = "Unload the spool loaded on this OAMS"

    def cmd_OAMS_UNLOAD_SPOOL(self, gcmd):
        # H15b: a unit that must not move refuses the unload here, with its
        # own reason, rather than failing inside the driver later.
        reason = ams_family.motion_block_reason(
            getattr(self, "capabilities", None) or {})
        if reason is not None:
            raise gcmd.error(reason)
        requested = gcmd.get_int("SPOOL", None)
        if self.runtime is not None:
            lane = self.runtime.get_state().lanes.get(self.fps_name)
            unit = lane.unit if lane is not None else None
            if (unit is None and lane is not None
                    and lane.op == S.OP_UNLOADED):
                bays = self._bays_past_hub()
                if requested is None and len(bays) > 1:
                    raise gcmd.error(
                        "The hub sensors of %s see filament; name the one to"
                        " unload with SPOOL=<bay>"
                        % ", ".join(self.spool_label(b) for b in bays))
                bay = requested if requested in bays else (
                    bays[0] if requested is None and bays else None)
                if bay is not None:
                    self._rewind_untracked(gcmd, bay)
                    return
            if unit is None or unit[0] != self.oams_idx:
                self.set_oams_follower(0, FOLLOWER_REVERSE)
                gcmd.respond_info("No spool loaded on this OAMS; nothing to"
                                  " unload (follower stopped)")
                return
            if requested is not None and requested != unit[1]:
                raise gcmd.error("Refusing to unload: %s is loaded on this"
                                 " OAMS, not %s" % (self.spool_label(unit[1]),
                                                    self.spool_label(requested)))
            result = self.runtime.request(self.fps_name, S.Unload(self.fps_name)).wait()
            if result.ok:
                gcmd.respond_info(result.message)
            else:
                raise gcmd.error(result.message)  # store already stopped follower
            return
        # Standalone fallback (no manager bound).
        if self.current_spool is None:
            self.set_oams_follower(0, FOLLOWER_REVERSE)
            gcmd.respond_info("No spool is currently loaded on this OAMS; nothing"
                              " to unload (follower stopped)")
            return
        if requested is not None and requested != self.current_spool:
            raise gcmd.error("Refusing to unload: %s is loaded on this"
                             " OAMS, not %s" % (self.spool_label(self.current_spool),
                                                self.spool_label(requested)))
        self.start_unload_spool()
        self._wait_for_action()
        code = self.action_status_code
        if code == OAMS_OP_CODE_SUCCESS:
            gcmd.respond_info(self._result_message(code, "unload"))
        else:
            self.set_oams_follower(0, FOLLOWER_REVERSE)
            raise gcmd.error(self._result_message(code, "unload"))

    def _bays_past_hub(self):
        hub = list(getattr(self, "hub_hes_value", None) or ())
        return [b for b in range(min(getattr(self, "bay_count", len(hub)),
                                     len(hub))) if hub[b]]

    def _rewind_untracked(self, gcmd, bay):
        """The lane holds nothing, but this unit's hub sensor sees filament
        in `bay` (the host lost track of it, after an unload the unit
        reported done too early, say): the user's unload rewinds it, and the
        lane stays unloaded."""
        self.current_spool = bay
        result = self.runtime.request(
            self.fps_name, S.RewindBay(self.fps_name, (self.oams_idx, bay))
        ).wait()
        if result.ok:
            gcmd.respond_info(result.message)
            return
        lane = self.runtime.get_state().lanes.get(self.fps_name)
        if lane is None or lane.unit != (self.oams_idx, bay):
            self.current_spool = None   # refused before anything started
        raise gcmd.error(result.message)

    cmd_OAMS_FOLLOWER_help = "Enable or disable the follower and set its direction"

    def cmd_OAMS_FOLLOWER(self, gcmd):
        enable = gcmd.get_int("ENABLE", minval=0, maxval=1)
        direction = gcmd.get_int("DIRECTION", minval=0, maxval=1)
        # When this unit is the lane's loaded unit, go through the store so
        # LaneState.following/direction stay truthful; otherwise drive the
        # hardware directly (the store does not track idle units).
        lane = None
        if self.runtime is not None:
            lane = self.runtime.get_state().lanes.get(self.fps_name)
        if lane is not None and lane.unit is not None \
                and lane.unit[0] == self.oams_idx:
            self.runtime.dispatch(S.Follow(self.fps_name, enable, direction))
        else:
            self.set_oams_follower(enable, direction)
        if enable and self.follower_refusal:
            raise gcmd.error(self.follower_refusal)
        if enable == 0:
            gcmd.respond_info("Follower disabled")
        elif direction == FOLLOWER_FORWARD:
            gcmd.respond_info("Follower enabled in forward direction")
        else:
            gcmd.respond_info("Follower enabled in reverse direction")

    # -------------------------------------------------- AMS HT safe controls

    _AMS_HT_RESULTS = {
        0: "accepted", 1: "busy", 2: "invalid bay",
        3: "invalid parameter", 4: "faulted", 5: "unavailable",
    }

    def _send_ams_ht_control(self, command, args, operation, gcmd):
        self._require_cmd(command, operation)
        params = command.send(args)
        result = -1 if params is None else params.get("result", -1)
        if result != 0:
            raise gcmd.error("%s rejected: %s (%d)" % (
                operation, self._AMS_HT_RESULTS.get(result, "unknown"), result))

    @staticmethod
    def _read_dryer_vent_tuning(config):
        """The [oams NAME] dryer vent options as wire values, 0 where unset
        (the unit's built-in value)."""
        values = []
        for option, scale, low, high in DRYER_VENT_OPTIONS:
            value = config.getfloat(option, None, minval=low, maxval=high)
            values.append(0 if value is None
                          else max(1, int(round(value * scale))))
        pairs = (("dryer_vent_min_open", "dryer_vent_max_open", 3, 4),
                 ("dryer_vent_min_interval", "dryer_vent_max_interval", 5, 6))
        for low_name, high_name, low_at, high_at in pairs:
            if values[low_at] and values[high_at] and \
                    values[low_at] > values[high_at]:
                raise config.error("%s must not be more than %s"
                                   % (low_name, high_name))
        return values

    def _dryer_vent_tuning_args(self, enable):
        tuning = list(getattr(self, "dryer_vent_tuning", None)
                      or [0] * len(DRYER_VENT_OPTIONS))
        return tuning + [1 if enable else 0]

    cmd_OAMS_DRYER_START_help = "Start the dryer within firmware limits"

    def cmd_OAMS_DRYER_START(self, gcmd):
        self._require_link(gcmd)
        self._require_dryer(gcmd)
        if self.capabilities.get("heater_control") is False:
            raise gcmd.error("This firmware does not support heater control")
        if self._dryer_heating():
            # One cycle at a time: a new temperature, time or Rotate means
            # stopping this one first (a start mid-print to switch the
            # spools turning on is told the same). The cooldown after a dry
            # is not one: a new dry replaces it.
            data = self._telemetry.get("dryer") or {}
            left = data.get("remaining_s")
            raise gcmd.error(
                "%s is already drying (%s%s); to change the temperature, the"
                " time or Rotate, stop it first (OAMS_DRYER_STOP)" % (
                    self._unit_label(), data.get("state_name"),
                    "" if left is None else ", %d min left"
                    % ((int(left) + 59) // 60)))
        blocked = self._dryer_blocked_by_load()
        if blocked is not None:
            raise gcmd.error(
                "%s does not dry while filament is loaded: unload %s first,"
                " then start the dryer"
                % (self.name.split()[-1], self.spool_label(blocked)))
        if self._adapter_status() is False:
            raise gcmd.error(
                "the dryer needs the power adapter; connect it and retry")
        # ROTATE=1 turns the spools while drying (bridge 20's
        # ams_ht_dryer_start2, C1 section 4.4).
        rotate = gcmd.get_int("ROTATE", 0, minval=0, maxval=1)
        if rotate and not self._dryer_can_rotate():
            raise gcmd.error(
                "this unit cannot rotate spools while drying (it needs Cortex"
                " Bridge firmware 20 or later)")
        if rotate and self._print_active():
            raise gcmd.error(
                "%s cannot turn its spools during a print; start the dryer "
                "without Rotate (ROTATE=0)%s" % (
                    self._unit_label(),
                    ", and it dries while you print"
                    if self.capabilities.get("dryer_feeds_while_drying")
                    else ""))
        if rotate:
            out = self._dryer_rotation_blocked_by_load()
            if out is not None:
                raise gcmd.error(
                    "%s cannot turn its spools while filament is out: unload"
                    " %s first, or start the dryer without ROTATE"
                    % (self._unit_label(), self.spool_label(out)))
        low = self.capabilities.get("dryer_target_min_c") or 30.0
        high = self.capabilities.get("dryer_target_max_c") or 80.0
        target = gcmd.get_float("TARGET", minval=low, maxval=high)
        duration = gcmd.get_int(
            "DURATION", 3600, minval=1, maxval=7 * 24 * 60 * 60)
        hold_after = gcmd.get_int("HOLD_AFTER", 0, minval=0, maxval=1)
        vent = str(gcmd.get("VENT", "auto")).strip().lower()
        if vent not in ("auto", "unit"):
            raise gcmd.error("VENT must be auto (the bridge drives the vents) "
                             "or unit (the unit moves them itself)")
        running = self._dryer_heating()
        vents = ""
        tuning_cmd = getattr(self, "ams_dryer_vent_tuning_cmd", None)
        tuning = None
        if tuning_cmd is not None and not running:
            tuning = self._dryer_vent_tuning_args(vent == "auto")
            self._send_ams_ht_control(
                tuning_cmd, tuning,
                "%s dryer vent tuning" % self._unit_label(), gcmd)
            vents = ("; the bridge drives the vents" if vent == "auto"
                     else "; the unit moves its vents")
        try:
            if rotate:
                self._send_ams_ht_control(
                    self.ams_ht_dryer_start2_cmd,
                    [int(round(target * 100.0)), duration, hold_after, 1],
                    "%s dryer start" % self._unit_label(), gcmd)
            else:
                self._send_ams_ht_control(
                    self.ams_ht_dryer_start_cmd,
                    [int(round(target * 100.0)), duration, hold_after],
                    "%s dryer start" % self._unit_label(), gcmd)
        except Exception as exc:
            if running and "busy" in str(exc):
                # The firmware's answer (C1 §4.4: Busy) is authoritative; say
                # what the host knows about the cycle in the way.
                data = self._telemetry.get("dryer") or {}
                left = data.get("remaining_s")
                raise gcmd.error(
                    "a dryer cycle is already running (%s%s); OAMS_DRYER_STOP"
                    " first (%s)" % (
                        data.get("state_name"),
                        "" if left is None else ", %d s left" % left, exc))
            if "busy" in str(exc) and self._dryer_cycle_running():
                # A unit that refuses a new dry in the cooldown after the
                # last one (the host allows it there).
                raise gcmd.error(
                    "%s is still cooling down after its last dry and would"
                    " not start a new one; try again once the cooldown ends"
                    " (%s)" % (self._unit_label(), exc))
            if "busy" in str(exc):
                # No cycle of ours: the unit itself is not idle. A stock AMS
                # drops a start while it feeds, holds a loaded spool, shows a
                # feed error or is still starting up (bridge firmware 12
                # answers Busy instead of sending it).
                raise gcmd.error(
                    "%s is busy (feeding, holding a loaded spool, showing an "
                    "error, or still starting up), so it would not start the "
                    "dryer; try again once it is idle (%s)"
                    % (self._unit_label(), exc))
            if "faulted" in str(exc):
                # C1 §4.4 Faulted: a dryer fault is latched, most often from
                # the last start, which the unit acknowledged and never ran
                # (an AMS HT with filament out to the toolhead, 2026-11-11).
                # A clear ends it; a power cycle is not needed.
                domain = self._telemetry.get("domain") or {}
                name = (domain.get("dryer_fault_name")
                        if domain.get("dryer_fault") else None)
                clear = "Clear errors (OAMSM_CLEAR_ERRORS)"
                if name == "dryer_start_refused":
                    raise gcmd.error(
                        "%s did not run the last dryer start: it does not dry"
                        " while filament is loaded or in its hub. Unload it,"
                        " press %s, then start the dryer again (%s)"
                        % (self._unit_label(), clear, exc))
                raise gcmd.error(
                    "%s has a latched %s fault, so it will not start the"
                    " dryer; press %s, then start again (%s)"
                    % (self._unit_label(),
                       name if name and name != "none" else "dryer",
                       clear, exc))
            raise
        self._dryer_rotate_started = bool(rotate)
        if tuning is not None:
            # Sent with this start; kept to send again after a bridge reset.
            self._dryer_vents_sent = True
            self._remember_dryer_vents(tuning)
        gcmd.respond_info(
            "%s: dryer started at %.1fC for %ds (hold_after=%d)%s%s"
            % (self._unit_label(), target, duration, hold_after, vents,
               "; the spools turn while it dries" if rotate else ""))

    cmd_OAMS_DRYER_STOP_help = "Stop the unit's dryer safely"

    def cmd_OAMS_DRYER_STOP(self, gcmd):
        self._require_link(gcmd)
        self._require_dryer(gcmd)
        label = self._unit_label()
        self._send_ams_ht_control(
            self.ams_ht_dryer_stop_cmd, [], "%s dryer stop" % label, gcmd)
        self._dryer_rotate_started = False
        self._forget_dryer_vents()
        gcmd.respond_info("%s: dryer stopped" % label)

    # A Cortex Bridge from firmware 31 answers a fault clear on an idle unit
    # with the printer's retry arm (0f, then 0e for about 2 s, then a command
    # on the bay), which resets slot lights a past fault left in their error
    # pattern; the clear ends about 2.5 s later and the unit answers other
    # commands Busy until then. A drying or moving unit clears at once. The
    # unit says nothing when the clear ends, so the host keeps this window
    # after each clear it sends to a relaying firmware.
    FAULT_CLEAR_BUSY_S = 3.0
    # A load the unit answers Busy this soon after a clear is sent again,
    # once, when the window has passed.
    FAULT_CLEAR_BUSY_RETRY_S = 4.0
    # A unit that has just rewound (its own unload, or a calibration that
    # ended with its return to park) can answer Busy for a moment while it
    # settles, and a toolchange sends its load the moment the unload ends.
    # Busy is the unit's admission refusal (C1 §4.1): nothing started. So a
    # load refused Busy within this many seconds of the rewind is sent again
    # every REWIND_BUSY_RETRY_INTERVAL_S until this many seconds after the
    # rewind; only a refusal after that goes through (_retry_busy_load).
    REWIND_BUSY_RETRY_S = 10.0
    REWIND_BUSY_RETRY_INTERVAL_S = 1.0

    def _note_fault_clear_sent(self):
        caps = getattr(self, "capabilities", None) or {}
        reactor = getattr(self, "reactor", None)
        if not caps.get("link_status") or reactor is None:
            return
        now = reactor.monotonic()
        self._fault_clear_sent_at = now
        self._fault_clear_busy_until = now + self.FAULT_CLEAR_BUSY_S

    def fault_clear_remaining(self, now=None):
        """Seconds left of a fault clear this host sent (0 when none)."""
        until = getattr(self, "_fault_clear_busy_until", None)
        if until is None:
            return 0.0
        if now is None:
            now = self.reactor.monotonic()
        return max(0.0, until - now)

    def fault_clear_in_flight(self, now=None):
        return self.fault_clear_remaining(now) > 0.0

    def reset_clear_skip_reason(self):
        """None when Reset should send this unit a fault clear although no
        fault of it is latched (a Cortex Bridge resets an idle unit's slot
        lights with it), else why it should not."""
        caps = getattr(self, "capabilities", None) or {}
        if not caps.get("link_status"):
            return "not behind a Cortex Bridge"
        if getattr(self, "ams_ht_clear_fault_cmd", None) is None:
            return "no fault clear"
        if (not getattr(self, "connected", True)
                or getattr(self, "unreachable", None) is not None
                or getattr(self, "session_lost", None) is not None
                or getattr(self, "link_reachable", None) is False):
            return "not connected"
        domain = (getattr(self, "_telemetry", None) or {}).get("domain") or {}
        if self._dryer_heating() or domain.get("dryer_state") in (1, 2, 3):
            return "drying"
        # load, unload or positioning. A standing follower is not moving for
        # this: bridge 76 reports it as idle, bridge 78 honestly as follow
        # (2) while no host action runs, and a no-fault clear leaves it
        # running on 78 (bridge agent, 2026-12-04). A follow inside a load
        # or unload has a host action.
        if getattr(self, "action_status", None) is not None:
            return "moving"
        if domain.get("motion_state") in (1, 3, 5):
            return "moving"
        return None

    def send_fault_clear(self):
        """Send the unit one fault clear now. Returns the name of its
        answer ("accepted" when it took it)."""
        params = self.ams_ht_clear_fault_cmd.send([])
        result = -1 if params is None else params.get("result", -1)
        if result == 0:
            self._note_fault_clear_sent()
        return self._AMS_HT_RESULTS.get(result, "unknown")

    cmd_OAMS_CLEAR_FAULT_help = "Clear a recoverable unit firmware fault"

    # The firmware answers a clear when it accepts it, not when its recovery
    # ends, and reports no result of its own (C1 has no terminal status for
    # clear). Read the unit's latched faults once recovery has had time.
    CLEAR_FAULT_CHECK_S = 15.0

    def cmd_OAMS_CLEAR_FAULT(self, gcmd):
        self._require_link(gcmd)
        label = self._unit_label()
        self._send_ams_ht_control(
            self.ams_ht_clear_fault_cmd, [], "%s fault clear" % label, gcmd)
        self._note_fault_clear_sent()
        self._reset_unit_error_state()
        gcmd.respond_info(
            "%s: fault clear accepted; checking the result in %.0fs"
            % (label, self.CLEAR_FAULT_CHECK_S))
        self.reactor.register_timer(
            self._clear_fault_check,
            self.reactor.monotonic() + self.CLEAR_FAULT_CHECK_S)

    def _reset_unit_error_state(self):
        """After this unit's own fault clear, the rest of what Reset
        (OAMSM_CLEAR_ERRORS) does for this unit, so it is usable again after
        a jam: its own error state, and its lane checked against the sensors
        (a loaded lane whose hub reads clear is unloaded; a lane is never
        marked loaded). Only when nothing runs on it. True when done."""
        runtime = getattr(self, "runtime", None)
        if (runtime is None
                or getattr(self, "action_status", None) is not None
                or getattr(self, "_active_action", None) is not None
                or getattr(self, "_hub_hold", None) is not None):
            return False
        lane = runtime.get_state().lanes.get(getattr(self, "fps_name", None))
        if lane is None or (
                lane.op in (S.OP_LOADING, S.OP_UNLOADING, S.OP_CALIBRATING)
                or lane.runout == S.RUNOUT_LOADING):
            return False
        self.clear_errors()
        if ((lane.unit is None or lane.unit[0] == self.oams_idx)
                and self._readings_fresh()):
            runtime.dispatch(S.ResyncLane(self.fps_name,
                                          unit_idx=self.oams_idx))
        logging.info("OAMS[%s]: fault clear: error state reset and lane %s"
                     " read again", self.oams_idx,
                     getattr(self, "fps_name", None))
        return True

    def _readings_fresh(self):
        """Whether this unit's sensor readings can be trusted now: it is
        reachable, and its stats (or, for a unit that sends none, its board
        status) came within BOARD_STATS_FRESH_S. A stale hub reading (just
        re-attached, or silent) must not unload a lane that is loaded."""
        if (getattr(self, "unreachable", None) is not None
                or getattr(self, "session_lost", None) is not None
                or getattr(self, "link_reachable", None) is False):
            return False
        last = getattr(self, "_cmd_stats_time", None)
        if last is None:
            last = getattr(self, "last_stats_time", None)
        return (last is not None
                and self.reactor.monotonic() - last <= self.BOARD_STATS_FRESH_S)

    def _clear_fault_check(self, eventtime):
        domain = self._telemetry.get("domain")
        label = self._unit_label()
        if domain is None:
            message = "%s: no fault status to confirm the clear" % label
        else:
            latched = [domain.get("%s_fault_name" % kind) or "unknown"
                       for kind in ("motion", "dryer", "system")
                       if domain.get("%s_fault" % kind)]
            message = (
                "%s: fault still latched after the clear: %s"
                % (label, ", ".join(latched)) if latched
                else "%s: fault cleared" % label)
        self.printer.lookup_object("gcode").respond_info(message)
        return self.reactor.NEVER

    # A motion fault latched by an earlier failed operation (motion_timeout,
    # say) stays latched through a later unload that works, and the unit
    # refuses the next load until it is cleared. The unload that just
    # succeeded shows the unit moves again, so the host clears it: a moment
    # later, since a unit still settling refuses a clear while it moves.
    # Only a fault that was already latched when the unload started: one
    # latched since (a stall the unit reported after it called the unload
    # done) is the unload's own, and stays latched for the user.
    STALE_MOTION_CLEAR_DELAY_S = 2.0

    def _schedule_stale_motion_clear(self):
        if getattr(self, "ams_ht_clear_fault_cmd", None) is None:
            return
        reactor = getattr(self, "reactor", None)
        if reactor is None or not hasattr(reactor, "register_timer"):
            return
        reactor.register_timer(
            self._clear_stale_motion_fault,
            reactor.monotonic() + self.STALE_MOTION_CLEAR_DELAY_S)

    def _clear_stale_motion_fault(self, eventtime):
        domain = (getattr(self, "_telemetry", None) or {}).get("domain") or {}
        busy = (getattr(self, "action_status", None) is not None
                or getattr(self, "_active_action", None) is not None)
        # Nothing latched, a new operation started, or a dryer or system
        # fault is latched too: one clear covers every domain, and those
        # are not for the host to clear behind the user's back.
        if (not domain.get("motion_fault") or busy
                or domain.get("dryer_fault") or domain.get("system_fault")):
            return self.reactor.NEVER
        if getattr(self, "print_fault_hold", False):
            # The print is paused for this fault: the user clears it.
            return self.reactor.NEVER
        name = domain.get("motion_fault_name") or "motion"
        label = self._unit_label()
        origin = self._motion_fault_origin(domain)
        if origin != "before":
            if origin is None:
                logging.info("OAMS[%s]: %s left latched: no fault reading"
                             " from before the unload", self.oams_idx, name)
                return self.reactor.NEVER
            message = ("%s: %s was raised during the unload that just"
                       " finished, so it stays latched; check where the"
                       " filament stopped, then press Clear errors"
                       " (OAMSM_CLEAR_ERRORS)" % (label, name))
            logging.warning("OAMS[%s]: %s", self.oams_idx, message)
            try:
                self.printer.lookup_object("gcode").respond_info(message)
            except Exception:
                logging.exception("OAMS[%s]: could not report the fault",
                                  self.oams_idx)
            return self.reactor.NEVER
        try:
            params = self.ams_ht_clear_fault_cmd.send([])
        except Exception:
            logging.exception("OAMS[%s]: could not clear the stale %s fault",
                              self.oams_idx, name)
            return self.reactor.NEVER
        result = -1 if params is None else params.get("result", -1)
        if result == 0:
            self._note_fault_clear_sent()
            message = ("%s: cleared the %s fault left by an earlier failure;"
                       " the unload that just finished worked" % (label, name))
        else:
            message = ("%s: could not clear the %s fault (%s); press Clear"
                       " errors (OAMSM_CLEAR_ERRORS)" % (
                           label, name,
                           self._AMS_HT_RESULTS.get(result, "unknown")))
        logging.info("OAMS[%s]: %s", self.oams_idx, message)
        try:
            self.printer.lookup_object("gcode").respond_info(message)
        except Exception:
            logging.exception("OAMS[%s]: could not report the fault clear",
                              self.oams_idx)
        return self.reactor.NEVER

    cmd_OAMS_RFID_SCAN_help = "Read the spool tag of a bay when idle"

    def cmd_OAMS_RFID_SCAN(self, gcmd):
        self._require_link(gcmd)
        if self.ams_get_tray_info_cmd is not None:
            self._cmd_tray_read(gcmd)       # unit-decoded tags (C1 4.7.1)
            return
        self._require_rfid(gcmd)
        tag_reader = getattr(self, "tag_reader", None)
        if (tag_reader is not None and tag_reader.has_host_reader()
                and gcmd.get("BAY", None) is not None):
            self._cmd_attributed_scan(gcmd)  # [mfrc522] readers (C3)
            return
        self._ext_rfid_scan(gcmd)

    def rfid_scan_args(self, gcmd):
        """``(bay, assert_)`` of ``OAMS_RFID_SCAN BAY= [ASSERT=] [TURN=]``
        on a unit whose reads the host attributes. ``TURN=1`` (the identify
        turn, C3) needs a unit operation no unit offers yet."""
        raw_bay = gcmd.get("BAY", None)
        bay = None if raw_bay is None else self._scan_int(gcmd, "BAY", raw_bay)
        if bay is not None and not 0 <= bay < self.bay_count:
            raise gcmd.error(
                "BAY must be between 0 and %d" % (self.bay_count - 1))
        assert_ = self._scan_int(gcmd, "ASSERT", gcmd.get("ASSERT", 0) or 0)
        turn = self._scan_int(gcmd, "TURN", gcmd.get("TURN", 0) or 0)
        if assert_ not in (0, 1) or turn not in (0, 1):
            raise gcmd.error("ASSERT and TURN take 0 or 1")
        if turn:
            # No unit offers a bounded identify turn (C1 §4.7), and the host
            # never borrows a load or a calibration drive for one.
            raise gcmd.error("This unit cannot turn a spool to read its tag")
        if bay is None and assert_:
            raise gcmd.error("ASSERT=1 needs BAY")
        return bay, bool(assert_)

    @staticmethod
    def _scan_int(gcmd, name, raw):
        """An OAMS_RFID_SCAN number read raw: a typo is a command error,
        never a ValueError (which Klipper turns into a shutdown)."""
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            raise gcmd.error("%s must be a whole number, not %r" % (name, raw))

    def _cmd_attributed_scan(self, gcmd):
        """``OAMS_RFID_SCAN BAY=<i> [ASSERT=1]`` through host-driven readers:
        a fresh sample of the bay's reader, answered with the bay's
        attribution (C3): ``attributed <key>``, ``candidate <key>``,
        ``conflict <reason>`` or ``no tag in the field``."""
        bay, assert_ = self.rfid_scan_args(gcmd)
        outcome = self.tag_reader.scan_bay(bay, assert_=assert_)
        ok, text = self.tag_reader.describe(bay, outcome)
        if not ok:
            raise gcmd.error(text)
        gcmd.respond_info(text)

    def _cmd_tray_read(self, gcmd):
        """``OAMS_RFID_SCAN BAY=`` on a unit that decodes its own tags.

        With AMS_CAP_TRAY_READ it asks the unit to read the bay (the unit
        may turn the spool, so the positioning refusal and busy retries
        apply); the outcome arrives later as ``ams_tray_info``
        and is published as the bay's tag. Without it the unit reads on its
        own, and this reports what it last said."""
        raw_bay = gcmd.get("BAY", None)
        if raw_bay is None:
            raise gcmd.error("BAY is required: this unit reads its spools'"
                             " tags per bay")
        bay = self._scan_int(gcmd, "BAY", raw_bay)
        if not 0 <= bay < self.bay_count:
            raise gcmd.error(
                "BAY must be between 0 and %d" % (self.bay_count - 1))
        if self.ams_tray_read_cmd is None:
            record = self.tag_reader.tray_record(bay)
            gcmd.respond_info(
                "This unit reads its tags itself and cannot be told to read;"
                " %s: %s" % (self.spool_label(bay),
                             "no report yet" if record is None
                             else "state %d" % record["state"]))
            return
        if bay in self.positioning_bays():
            raise gcmd.error(
                "%s is positioning; wait for the firmware to"
                " complete insertion" % self.spool_label(bay))
        result_name = self.tag_reader.tray_read_now(bay)
        if result_name != "accepted":
            gcmd.respond_info("Tray read: %s (%s)"
                              % (result_name, self.spool_label(bay)))
            return
        gcmd.respond_info("Tray read started (%s); the result follows as the"
                          " bay's tag" % self.spool_label(bay))


    # ------------------------------------------------- calibration (async/store)

    def _calibrate(self, kind, bay):
        self._calibration_refusal = None
        if self.runtime is not None:
            result = self.runtime.request(
                self.fps_name, S.Calibrate(self.fps_name, self.oams_idx, bay, kind)
            ).wait()
            if not result.ok and result.code is None:
                # Refused before any command reached the unit (busy lane,
                # filament out): its reason is the answer, not the unit's
                # status, which still holds the previous operation's.
                self._calibration_refusal = result.message
            return result.ok, result.value
        # Standalone fallback (no manager): bounded blocking.
        self.start_calibrate(kind, bay)
        self._wait_for_action()
        ok = self.action_status_code == OAMS_OP_CODE_SUCCESS
        return ok, self.action_status_value

    def _persist_option(self, option, value, gcmd):
        """Persist one option on this [oams ...] section. Routes through the
        manager's in-place file writeback (SAVE_CONFIG can't reach an included
        subfile like oams.cfg); falls back to configfile.set only if no manager
        is present (unsupported, but never silently lose the value)."""
        mgr = self.printer.lookup_object("oams_manager", None)
        if mgr is not None and hasattr(mgr, "persist_config_option"):
            mgr.persist_config_option(self.name, option, value)
            return "saved to %s" % mgr.openams_config_path
        configfile = self.printer.lookup_object("configfile")
        configfile.set(self.name, option, value)
        return "run SAVE_CONFIG to persist"

    def _remove_option(self, option):
        """Remove one option from this [oams ...] section of the OpenAMS
        config file (the inverse of _persist_option). Without a manager there
        is nothing that can edit the included file; the option then stays."""
        mgr = self.printer.lookup_object("oams_manager", None)
        if mgr is not None and hasattr(mgr, "remove_config_option"):
            mgr.remove_config_option(self.name, option)

    cmd_OAMS_CALIBRATE_HUB_HES_help = "Calibrate the range of a single hub HES"

    def cmd_OAMS_CALIBRATE_HUB_HES(self, gcmd):
        bay = gcmd.get_int("SPOOL", minval=0, maxval=self.bay_count - 1)
        if not self.capabilities.get("hub_hes_calibration"):
            raise gcmd.error("Hub HES calibration is unsupported by this unit")

        ok, value = self._calibrate("hub_hes", bay)
        if not ok:
            refusal = getattr(self, "_calibration_refusal", None)
            raise gcmd.error("Calibration of HES %d failed%s"
                             % (bay, ": %s" % refusal if refusal else ""))
        threshold = self.u32_to_float(value)
        self.hub_hes_on[bay] = threshold
        how = self._persist_option(
            "hub_hes_on", ",".join(map(str, self.hub_hes_on)), gcmd)
        gcmd.respond_info("Calibrated HES %d to %f threshold (%s)."
                          % (bay, threshold, how))

    def _ptfe_calibration_error_message(self, spool):
        """A specific, actionable message for a failed PTFE calibration.
        self.action_status_code/self.action_status_value are the firmware's
        reply to this calibration, set by _apply_action_status just before the
        request this method is called from returns."""
        refusal = getattr(self, "_calibration_refusal", None)
        if refusal:
            return ("Cannot calibrate %s: %s." % (self.spool_label(spool),
                                                  refusal))
        code = self.action_status_code
        reason = self._failure_reason(code, self.action_status_value,
                                      calibrating=True)
        if reason is not None:
            return ("PTFE calibration of %s failed: %s."
                    % (self.spool_label(spool), reason))
        if code == OAMS_OP_CODE_ERROR_BUSY:
            return "Cannot calibrate PTFE length: OAMS is busy with another operation."
        if code == OAMS_OP_CODE_SPOOL_ALREADY_IN_BAY:
            return (
                "Cannot calibrate PTFE length: filament is already loaded at "
                "the hub or follower mode is active. Run "
                "OAMS_UNLOAD_SPOOL OAMS=%d before retrying." % self.oams_idx
            )
        if code == OAMS_OP_CODE_NO_SPOOL_IN_BAY:
            return (
                "Cannot calibrate PTFE length: no filament was detected in "
                "%s. Insert filament in that spool position and retry."
                % self.spool_label(spool)
            )
        if code == OAMS_OP_CODE_ERROR_KLIPPER_CALL:
            return "PTFE calibration was stopped by Klipper."
        if code == OAMS_OP_CODE_ERROR_UNSPECIFIED:
            # The unit refused it: after a failed operation, most often
            # because that failure is still latched (a jam, motion_timeout).
            latched = self._latched_fault_names()
            return ("Cannot calibrate %s: the AMS refused it%s. Press Clear"
                    " errors (OAMSM_CLEAR_ERRORS), or run OAMS_CLEAR_FAULT"
                    " OAMS=%d, %sthen calibrate again."
                    % (self.spool_label(spool),
                       " because %s is latched from its last failed"
                       " operation" % ", ".join(latched) if latched else "",
                       self.oams_idx, self._rewind_step()))
        if code == OAMS_OP_CODE_CANCEL:
            return "PTFE calibration was cancelled."
        if code == OAMS_OP_CODE_TIMEOUT:
            clicks = self.action_status_value or 0
            if clicks > 0:
                distance_mm = clicks / FILAMENT_PATH_LENGTH_FACTOR
                travel = " after feeding approximately %.1f mm (%d encoder clicks)" % (
                    distance_mm,
                    clicks,
                )
            else:
                travel = " with no forward travel reported"
            return (
                "PTFE calibration timed out in firmware after %d s%s. The "
                "filament did not reach the expected sensor state. Check the "
                "filament path and PTFE tube, then run OAMS_UNLOAD_SPOOL "
                "OAMS=%d before retrying because the filament position is "
                "unknown."
                % (
                    OAMS_FIRMWARE_OPERATION_TIMEOUT_SECONDS,
                    travel,
                    self.oams_idx,
                )
            )
        return "PTFE calibration failed with firmware error code %s." % code

    # How long a calibration refused as Busy is tried again (seconds): as
    # long as a load after a rewind.
    CALIBRATION_BUSY_RETRY_S = REWIND_BUSY_RETRY_S

    cmd_OAMS_CALIBRATE_PTFE_LENGTH_help = "Calibrate the length of the PTFE tube"

    def cmd_OAMS_CALIBRATE_PTFE_LENGTH(self, gcmd):
        # H15b: checked before the capability test, whose "unsupported" text
        # would be misleading for a unit that is merely not allowed to move.
        reason = ams_family.motion_block_reason(
            getattr(self, "capabilities", None) or {})
        if reason is not None:
            raise gcmd.error(reason)
        bay = gcmd.get_int("SPOOL", minval=0, maxval=self.bay_count - 1)
        if not self.capabilities.get("ptfe_calibration"):
            if self.ptfe_how == S.PTFE_CORTEX_BRIDGE:
                raise gcmd.error(
                    "This AMS's bridge firmware cannot measure the path; update"
                    " it (python3 ~/openams/tools/cortex-bridge.py version), or"
                    " %s" % S.ptfe_length_advice(
                        S.PTFE_CORTEX_BRIDGE, self.name.split()[-1],
                        self.oams_idx, bay))
            raise gcmd.error("PTFE calibration is unsupported by this unit")
        # A unit that waits for the host's arrival confirmation measures to
        # that point: the lane needs the arrival signal, and the full-speed
        # feed is limited (MAX_LENGTH, millimetres).
        self._ptfe_calibration_max_clicks = None
        if getattr(self, "needs_host_arrival", False):
            mgr = self.printer.lookup_object("oams_manager", None)
            block = (mgr._arrival_block_reason(self, self.fps_name)
                     if mgr is not None and getattr(self, "fps_name", None)
                     else None)
            if block is not None:
                raise gcmd.error(block)
            limit_clicks = self.capabilities.get(
                "ptfe_calibration_max_clicks") or 0
            default_clicks = self.capabilities.get(
                "ptfe_calibration_default_max_clicks") or 0
            max_mm = gcmd.get_float(
                "MAX_LENGTH", default_clicks / FILAMENT_PATH_LENGTH_FACTOR
                if default_clicks else 4000.0, minval=200.0,
                maxval=(limit_clicks / FILAMENT_PATH_LENGTH_FACTOR
                        if limit_clicks else 10000.0))
            self._ptfe_calibration_max_clicks = int(
                round(max_mm * FILAMENT_PATH_LENGTH_FACTOR))
            gcmd.respond_info(
                "Calibrating %s: the AMS feeds the filament to the toolhead"
                " (at most %.0f mm), measures the path at the buffer, and"
                " rewinds it. Stay with the printer."
                % (self.spool_label(bay), max_mm))
        # A unit that has just rewound (an unload, or a calibration's own
        # return to park) can answer Busy for a moment while it settles;
        # nothing started then, so try again for a few seconds.
        reactor = getattr(self, "reactor", None)
        deadline = (reactor.monotonic() + self.CALIBRATION_BUSY_RETRY_S
                    if reactor is not None else 0.0)
        try:
            while True:
                ok, value = self._calibrate("ptfe", bay)
                if (ok or reactor is None
                        or getattr(self, "_calibration_refusal", None)
                        or self.action_status_code != OAMS_OP_CODE_ERROR_BUSY
                        or reactor.monotonic() >= deadline):
                    break
                reactor.pause(reactor.monotonic() + 1.0)
        finally:
            self.ptfe_calibrating = False
        if not ok:
            raise gcmd.error(self._ptfe_calibration_error_message(bay))
        shared = self._bays_share_path()
        option = self._ptfe_option(bay)
        how = self._persist_option(option, "%d" % (value,), gcmd)
        if shared:
            self.filament_path_length = value
            # One path for the whole unit: a bay's own length left from an
            # older calibration would override it, so it goes.
            lengths = getattr(self, "ptfe_lengths", None) or []
            for other, old in enumerate(lengths):
                if old is not None:
                    self._remove_option("ptfe_length_%d" % other)
                    lengths[other] = None
            self._selected_path_length = value
        else:
            self.ptfe_lengths[bay] = value
            if getattr(self, "_selected_ptfe_bay", None) in (None, bay):
                self._selected_path_length = value
        if self._ptfe_calibration_max_clicks:
            self.measured_path_mm[bay] = value / FILAMENT_PATH_LENGTH_FACTOR
            gcmd.respond_info(
                "Calibrated %s: %.0f mm of filament path, %s: %d (%s).%s"
                % (self.spool_label(bay), value / FILAMENT_PATH_LENGTH_FACTOR,
                   option, value, how,
                   " Every bay of %s uses it: they share the path."
                   % self.name.split()[-1]
                   if shared and self.bay_count > 1 else ""))
        else:
            gcmd.respond_info("Calibrated PTFE length to %d (%s)." % (value, how))


    # -------------------------------------- measured path and op reasons (C1)

    # A measured path this far from the configured one is worth saying.
    MEASURED_PATH_NOTICE_MM = 100.0
    MEASURED_PATH_NOTICE_FRACTION = 0.05

    @staticmethod
    def _and_list(names):
        """"a", "a and b", "a, b and c"."""
        if len(names) < 2:
            return "".join(names)
        return "%s and %s" % (", ".join(names[:-1]), names[-1])

    def _note_arrival_distance(self, bay, clicks):
        """A unit with AMS_CAP_ARRIVAL_DISTANCE reports, in a successful
        load's value, the filament it fed to the arrival the host confirmed:
        the real path. Kept per bay for the status, logged, and said on the
        console the first time for a bay or when it differs from
        ptfe_length, with the command that saves it."""
        caps = getattr(self, "capabilities", None) or {}
        if (not caps.get("arrival_distance") or bay is None
                or not isinstance(clicks, int) or clicks <= 0):
            return
        mm = clicks / FILAMENT_PATH_LENGTH_FACTOR
        measured = getattr(self, "measured_path_mm", None)
        if measured is None:
            measured = self.measured_path_mm = {}
        first = bay not in measured
        measured[bay] = mm
        configured = self._ptfe_length_for_bay(bay)
        configured_mm = (configured / FILAMENT_PATH_LENGTH_FACTOR
                         if configured else 0.0)
        # The bays' own lengths (ptfe_length_<bay>) override ptfe_length; an
        # AMS config can still carry them from an older calibration.
        lengths = getattr(self, "ptfe_lengths", None) or []
        overrides = ["ptfe_length_%d" % other
                     for other, value in enumerate(lengths) if value is not None]
        in_force = ("ptfe_length_%d" % bay if "ptfe_length_%d" % bay in overrides
                    else "ptfe_length")
        logging.info("OAMS[%s]: %s reached the toolhead after %.0f mm"
                     " (%s %.0f mm)", self.oams_idx,
                     self.spool_label(bay), mm, in_force, configured_mm)
        far = configured_mm > 0 and abs(mm - configured_mm) >= max(
            self.MEASURED_PATH_NOTICE_MM,
            self.MEASURED_PATH_NOTICE_FRACTION * configured_mm)
        if not (first or far):
            return
        message = ("%s reached the toolhead after %.0f mm of filament path"
                   " (%s: %.0f mm)."
                   % (self.spool_label(bay), mm, in_force, configured_mm))
        if far:
            option = self._ptfe_option(bay)
            message += (" To use the measured length, run"
                        " OAMS_CALIBRATE_PTFE_LENGTH OAMS=%d SPOOL=%d, or set"
                        " %s: %d under [%s]"
                        % (self.oams_idx, bay, option, clicks, self.name))
            if option == "ptfe_length" and overrides:
                # One path for every bay: setting ptfe_length changes nothing
                # for a bay that keeps its own length. Calibrating removes
                # them; by hand, the user does (the config is never migrated
                # behind their back).
                message += (" and remove %s: every bay of %s shares one path,"
                            " and a bay's own ptfe_length_<bay> overrides it."
                            % (self._and_list(overrides),
                               self.name.split()[-1]))
            else:
                message += "."
        try:
            self.printer.lookup_object("gcode").respond_info(message)
        except Exception:
            logging.exception("OAMS[%s]: could not report the measured path",
                              self.oams_idx)

    def _failure_reason(self, code, value, calibrating=None):
        """A failed operation's reason in words, from a unit that reports it
        (AMS_CAP_OP_REASON: the terminal value names one of its AMS_REASON_*
        constants); None for a success, an older unit, or no reason. A load
        refused Busy gets what the host knows of why (_busy_load_reason)."""
        caps = getattr(self, "capabilities", None) or {}
        if code == OAMS_OP_CODE_SUCCESS:
            return None
        # A failure the host itself found (an unload whose hub still sees
        # filament) says so in its own words.
        own = self.__dict__.pop("_completion_reason", None)
        if own:
            return own
        loading = getattr(self, "status_loading", None)
        if (code == OAMS_OP_CODE_ERROR_BUSY and loading is not None
                and getattr(self, "_completed_action", None) == loading):
            return self._busy_load_reason()
        if not caps.get("op_reason"):
            # Older bridge firmware reports only "timeout", whether the
            # filament stalled or ran past its length: name both.
            if (code == OAMS_OP_CODE_TIMEOUT
                    and getattr(self, "needs_host_arrival", False)
                    and getattr(self, "_completed_action", None)
                    == getattr(self, "status_loading", None)):
                return ("the AMS stopped feeding before the toolhead buffer"
                        " reached arrival_threshold: either the filament"
                        " stopped moving (a snag in the path), or it fed past"
                        " ptfe_length (%.0f mm) and stopped there; if the tip"
                        " stopped short of the extruder gears, ptfe_length is"
                        " shorter than the filament path" % self.path_length_mm)
            return None
        if not isinstance(value, int) or value <= 0:
            return None
        names = caps.get("op_reasons") or {}
        if calibrating is None:
            calibrating = (getattr(self, "_completed_action", None)
                           == getattr(self, "status_calibrating", None))
        base = next((code_ for code_, name in names.items()
                     if name == "ERROR_BASE"), None)
        if base is not None and base <= value < base + 0x100:
            error = value - base
            # After a failed calibration there is no Retry: Clear errors,
            # then calibrate again.
            rewind = self._rewind_step() if calibrating else ""
            then = ("Retry" if not calibrating
                    else "press Clear errors (OAMSM_CLEAR_ERRORS) and"
                         " calibrate again" if not rewind
                    else "press Clear errors (OAMSM_CLEAR_ERRORS), %sand"
                         " calibrate again" % rewind)
            if error == 0x17:
                # The AMS's own feeder stall: the jam dialog on a Bambu printer.
                return ("the AMS reported a jam (error 0x17): its feeder"
                        " stalled, on a spool that turns hard (a cardboard"
                        " spool, a tangle) or filament caught near the AMS;"
                        " free it, then %s" % then)
            if error == 0x12:
                # The bridge's motor drive fault. On voron350 (2026-11-11) the
                # AMS 2 Pro raised it when its feeder pulled back against
                # filament held at the toolhead: the motor could not turn.
                return ("the AMS reported a feeder motor fault (error 0x12):"
                        " a feeder could not turn, most often because the"
                        " filament is held (caught at the toolhead, or tight"
                        " on the spool); free it, then %s" % then)
            return "the AMS reported error 0x%02x" % error
        name = names.get(value)
        if name == "FEED_OVERRUN":
            if calibrating:
                limit = (getattr(self, "_ptfe_calibration_max_clicks", None)
                         or caps.get("ptfe_calibration_default_max_clicks")
                         or 0) / FILAMENT_PATH_LENGTH_FACTOR
                return ("the filament fed %.0f mm (MAX_LENGTH %.0f mm + 200 mm)"
                        " without reaching the toolhead buffer: the path is"
                        " longer than MAX_LENGTH, or the filament is not"
                        " reaching the toolhead; check where it stopped and run"
                        " it again with a larger MAX_LENGTH"
                        % (limit + 200.0, limit))
            length = self.path_length_mm
            return ("the filament fed %.0f mm (ptfe_length %.0f mm + 200 mm)"
                    " without the toolhead buffer reaching arrival_threshold:"
                    " if it ran freely and stopped short of the extruder gears,"
                    " ptfe_length is shorter than the filament path; run"
                    " OAMS_CALIBRATE_PTFE_LENGTH OAMS=%d SPOOL=<bay> to measure"
                    " it" % (length + 200.0, length, self.oams_idx))
        texts = {
            "FEED_STALLED": "the filament stopped moving for 4 s before the"
                            " toolhead buffer reached arrival_threshold: a snag"
                            " in the path, at a joint, a bend or the hub",
            "ARRIVAL_ACK_TIMEOUT": "the toolhead buffer never reached"
                                   " arrival_threshold",
            "MOVING_NOT_OBSERVED": "the AMS did not start feeding",
            "RETRACT_TIMEOUT": "the AMS did not finish rewinding the filament",
            "RETRACT_STALLED": "the filament did not move back: the AMS's"
                               " odometer stood still while it pulled, so the"
                               " cut most likely did not sever the filament,"
                               " or it is caught in the toolhead; the AMS"
                               " stopped at once. Check the cutter, then"
                               " Retry, which cuts again",
            "FOLLOW_NOT_CONFIRMED": "the AMS did not confirm the follower"
                                    " after the load",
            "STOP_NOT_CONFIRMED": "the AMS did not confirm that it stopped",
            "FEED_DISTANCE_TIMEOUT": "the filament did not cover the path in"
                                     " time",
            "ODOMETER_LOST": "the AMS stopped reporting how far the filament"
                             " went, so nothing was measured",
            "NO_SPOOL": "no filament in the bay",
            "UNIT_SILENT": "the AMS stopped answering",
            "REVERSE_NOT_FOLLOWING": "the AMS could not keep pulling the"
                                     " filament back while the extruder"
                                     " retracted: its pull-backs did not bring"
                                     " the toolhead buffer down",
            # Cortex Bridge 26: a load let through during a dry on a unit
            # that feeds while drying, and the unit never moved.
            "DRYING_NO_FEED": "the AMS did not feed while it dries: stop the"
                              " dryer (OAMS_DRYER_STOP), then Retry",
        }
        return texts.get(name)

    # ----------------------------------------------------- firmware callbacks

    def _oams_cmd_stats(self, params):
        # Serial reader thread. Publish each array as a fresh list (atomic ref
        # swap) so reactor-thread readers always see a consistent snapshot.
        self.fps_value = self.u32_to_float(params["fps_value"])
        self._note_f1s(
            [params["f1s_hes_value_0"], params["f1s_hes_value_1"],
             params["f1s_hes_value_2"], params["f1s_hes_value_3"]],
            params.get("#receive_time", self.reactor.monotonic()))
        self.hub_hes_value = [params["hub_hes_value_0"], params["hub_hes_value_1"],
                              params["hub_hes_value_2"], params["hub_hes_value_3"]]
        # A fresh hub reading, for an unload waiting to see its bay's hub
        # clear (_hub_hold_tick).
        self._hub_readings = getattr(self, "_hub_readings", 0) + 1
        self.encoder_clicks = params["encoder_clicks"]
        was_ready = getattr(self, "hardware_snapshot_ready", False)
        self.hardware_snapshot_ready = True
        tag_reader = getattr(self, "tag_reader", None)
        if not was_ready and tag_reader is not None:
            tag_reader.note_hardware_ready()
        self.last_stats_time = params.get("#receive_time",
                                          self.reactor.monotonic())
        self._cmd_stats_time = self.last_stats_time

    def _oams_cmd_current_stats(self, params):
        self.i_value = self.u32_to_float(params["current_value"])

    def _action_status_received(self, params):
        # Serial reader thread -> marshal onto the reactor thread so the
        # completion bookkeeping (and any waiter) stays single-threaded.
        self.reactor.register_async_callback(
            lambda et, params=params: self._apply_action_status(params))

    def _action_status2_received(self, params):
        # Generation-matched variant: the firmware echoes the op gen, so it is
        # authoritative (no FIFO inference).
        self.reactor.register_async_callback(
            lambda et, params=params: self._apply_action_status(
                params, wire_gen=params["gen"]))

    def _action_status4_received(self, params):
        # Protocol v4 carries the complete logical generation.
        self.reactor.register_async_callback(
            lambda et, params=params: self._apply_action_status(
                params, wire_gen=params["gen"]))

    #: An unload that the unit reports done counts only once the unloaded
    #: bay's hub sensor reads clear. The unit ends an unload when it sees that
    #: hub clear, but the readings reach the host only in its periodic stats,
    #: so a success that arrives while the cached reading still sees filament
    #: waits for a fresh reading, at most this long. A unit that reported
    #: done while its hub still saw filament (one that lost track of the
    #: loaded bay in a restart) had OpenAMS call the spool unloaded with the
    #: filament still at the toolhead.
    UNLOAD_HUB_SETTLE_S = 2.0
    HUB_HOLD_POLL_S = 0.05

    def _unload_bay(self):
        """The bay an unload just took back: the one the driver loaded or,
        when that is unknown (after a restart), the only hub that reads
        filament; None when it cannot tell."""
        hub = list(getattr(self, "hub_hes_value", None) or ())
        bay = self.current_spool
        if bay is None:
            count = getattr(self, "bay_count", len(hub))
            on = [b for b, v in enumerate(hub[:count]) if v]
            bay = on[0] if len(on) == 1 else None
        return bay

    def _hub_sees(self, bay):
        hub = getattr(self, "hub_hes_value", None) or ()
        return bay is not None and 0 <= bay < len(hub) and bool(hub[bay])

    def _start_hub_check(self, bay):
        """At a successful unload: when the bay's hub still reads filament,
        hold the completion until a fresh reading (_complete starts the
        wait). True when it is held."""
        if not self._hub_sees(bay) or getattr(self, "reactor", None) is None:
            if bay is not None and hasattr(self, "name"):
                logging.info("OAMS[%s]: unload done; the hub of %s reads"
                             " clear", self.oams_idx, self.spool_label(bay))
            return False
        self._hub_hold_new = {"bay": bay,
                              "readings": getattr(self, "_hub_readings", 0)}
        return True

    def _unloaded(self):
        self.current_spool = None
        self._note_rewound("unload")
        self._schedule_stale_motion_clear()

    def _motion_fault_now(self):
        """(latched motion fault, fault readings so far) from the unit's
        fault telemetry; the fault is None before the first reading."""
        domain = (getattr(self, "_telemetry", None) or {}).get("domain") or {}
        return (domain.get("motion_fault"),
                getattr(self, "_domain_readings", 0))

    def _motion_fault_origin(self, domain):
        """Of the motion fault `domain` shows: "before" when it was already
        latched as the last unload started, "unload" when it was latched
        since, None when no reading from before that unload tells."""
        start = getattr(self, "_unload_fault_start", None)
        if start is None or start[0] is None:
            return None
        before = start[0]
        return ("before" if before and domain.get("motion_fault") == before
                else "unload")

    def _fault_raised_in_unload(self):
        """The name of a motion fault the unload in flight raised: a reading
        since it started shows a fault the last one before it did not. None
        when nothing new is latched or no reading tells."""
        start = getattr(self, "_unload_fault_start", None)
        if start is None or start[0] is None:
            return None
        if getattr(self, "_domain_readings", 0) <= start[1]:
            return None
        domain = (getattr(self, "_telemetry", None) or {}).get("domain") or {}
        if not domain.get("motion_fault"):
            return None
        if self._motion_fault_origin(domain) != "unload":
            return None
        return domain.get("motion_fault_name") or "motion"

    def _unload_reported_done(self):
        """The unit reported the unload in flight done: the code it completes
        with. A motion fault the unload raised fails it (a unit can call an
        unload done when it stopped on a stall, the filament still out);
        otherwise the hub check decides (_start_hub_check)."""
        bay = self._unload_bay()
        raised = self._fault_raised_in_unload()
        if raised is not None:
            self._fail_unload_on_fault(bay, raised)
            return OAMS_OP_CODE_ERROR_UNSPECIFIED
        if not self._start_hub_check(bay):
            self._unloaded()
        return OAMS_OP_CODE_SUCCESS

    def _fail_unload_on_fault(self, bay, name):
        """An unload the unit reported done that raised `name`: it fails,
        and the spool stays loaded."""
        label = (self.spool_label(bay) if bay is not None
                 else "the spool")
        if self._hub_sees(bay):
            what = ("it raised %s during it and its hub sensor still sees the"
                    " filament of %s, so OpenAMS keeps it loaded"
                    % (name, label))
        else:
            what = ("it raised %s during it, so OpenAMS keeps %s loaded"
                    % (name, label))
        self._completion_reason = (
            "the AMS reported the unload done, but %s. Check where the"
            " filament stopped, press Clear errors (OAMSM_CLEAR_ERRORS), then"
            " unload again if it is still out" % what)
        logging.warning("OAMS[%s]: unload of %s reported done with %s raised"
                        " during it; kept loaded", self.oams_idx, label, name)

    def _complete(self, code, value, gen):
        """Hand the completion to the store, unless a hub check holds it."""
        hold = self.__dict__.pop("_hub_hold_new", None)
        if hold is not None:
            now = self.reactor.monotonic()
            hold.update(code=code, value=value, gen=gen, since=now,
                        deadline=now + self.UNLOAD_HUB_SETTLE_S)
            self._hub_hold = hold
            # Still in progress for whoever waits on the driver's sentinel.
            self.action_status = self.status_unloading
            self._hub_hold_timer = self.reactor.register_timer(
                self._hub_hold_tick, now + self.HUB_HOLD_POLL_S)
            return
        if self.on_action_complete is not None:
            self.on_action_complete(code, value, gen)

    def _hub_hold_tick(self, eventtime):
        hold = getattr(self, "_hub_hold", None)
        if hold is None:
            return self.reactor.NEVER
        fresh = getattr(self, "_hub_readings", 0) > hold["readings"]
        sees = self._hub_sees(hold["bay"])
        if (fresh and not sees) or eventtime >= hold["deadline"]:
            self._end_hub_hold(clear=not sees)
            return self.reactor.NEVER
        return eventtime + self.HUB_HOLD_POLL_S

    def _end_hub_hold(self, clear):
        hold, self._hub_hold = self._hub_hold, None
        self._hub_hold_timer = None
        self.action_status = None
        code, value, gen = hold["code"], hold["value"], hold["gen"]
        logging.info("OAMS[%s]: unload completion held %.2f s for the hub of"
                     " %s: %s", self.oams_idx,
                     self.reactor.monotonic() - hold["since"],
                     self.spool_label(hold["bay"]),
                     "clear" if clear else "still seeing filament")
        raised = self._fault_raised_in_unload()
        if clear and raised is None:
            self._unloaded()
        elif raised is not None:
            code = OAMS_OP_CODE_ERROR_UNSPECIFIED
            self.action_status_code = code
            self._fail_unload_on_fault(hold["bay"], raised)
        else:
            label = self.spool_label(hold["bay"])
            code = OAMS_OP_CODE_ERROR_UNSPECIFIED
            self.action_status_code = code
            self._completion_reason = (
                "the AMS reported the unload done, but its hub sensor still"
                " sees the filament of %s, so it did not come back past the"
                " hub; OpenAMS keeps it loaded. Check where the filament"
                " stopped, then unload again (OPENAMS_UNLOAD cuts and ejects"
                " first)" % label)
            logging.warning("OAMS[%s]: unload of %s reported done with the"
                            " hub still seeing filament after %.1f s; kept"
                            " loaded", self.oams_idx, label,
                            self.UNLOAD_HUB_SETTLE_S)
        if self.on_action_complete is not None:
            self.on_action_complete(code, value, gen)

    def _drop_hub_hold(self):
        """Reset, or a lost session: a held completion is no longer wanted."""
        self.__dict__.pop("_hub_hold_new", None)
        if getattr(self, "_hub_hold", None) is None:
            return
        timer = getattr(self, "_hub_hold_timer", None)
        if timer is not None:
            try:
                self.reactor.unregister_timer(timer)
            except Exception:
                pass
        self._hub_hold = None
        self._hub_hold_timer = None
        self.action_status = None

    def _apply_action_status(self, params, wire_gen=None, released=False):
        """One action status from the unit. ``released`` is a held load
        refusal handed on (_retry_busy_load): ``wire_gen`` is then its
        generation on every protocol, since a legacy unit's place in the
        reply queue was taken when it was held."""
        action = params["action"]
        code = params["code"]
        # The completion's action, for the reason text: action_status is
        # cleared before the completion is dispatched.
        self._completed_action = action
        if self._use_wide_gen_protocol and wire_gen is not None:
            self._apply_action_status4(params, wire_gen, released)
            return
        if not released and self._retry_busy_load(params, wire_gen):
            return
        if action == self.status_calibrating:
            self.action_status_value = params["value"]
            self.action_status_code = code
            self.ptfe_calibrating = False
            if code == OAMS_OP_CODE_SUCCESS:
                self._note_rewound("calibration")
        # Verified against firmware 2.0.25: code 5 (KLIPPER_CALL) only ever
        # co-occurs with action=CALIBRATING, so the `or` clause is redundant
        # there — kept for robustness against other firmware versions. The
        # follower paths (actions 2-5) only use codes BUSY/NO_SPOOL_IN_BAY.
        elif action in (self.status_loading, self.status_unloading,
                        self.status_error) or code == OAMS_OP_CODE_ERROR_KLIPPER_CALL:
            self.action_status_code = code
            # A unit with AMS_CAP_ARRIVAL_DISTANCE or AMS_CAP_OP_REASON says
            # something in the value: the measured path, or the reason. Any
            # other unit's load/unload value carries nothing (None, as before).
            caps = getattr(self, "capabilities", None) or {}
            self.action_status_value = (
                params.get("value")
                if caps.get("arrival_distance") or caps.get("op_reason")
                else None)
            # Keep the firmware mirror of current_spool in step with our commands.
            if action == self.status_loading and code == OAMS_OP_CODE_SUCCESS:
                self.current_spool = self._pending_bay
                self._note_arrival_distance(self._pending_bay,
                                            params.get("value"))
            elif action == self.status_unloading and code == OAMS_OP_CODE_SUCCESS:
                self.action_status_code = self._unload_reported_done()
        else:
            # Follower/coast/stop notifications and anything unrecognized are
            # NOT op completions: dispatching them would falsely complete (or
            # fail) an in-flight load/unload on this lane. Log and drop.
            if action in (OAMS_STATUS_FORWARD_FOLLOWING,
                          OAMS_STATUS_REVERSE_FOLLOWING,
                          OAMS_STATUS_COASTING, OAMS_STATUS_STOPPED):
                # The firmware's immediate reply to a follower request
                # (C1 §4.2): kept for set_oams_follower, which reports a
                # refusal. It is not an op completion.
                self._follower_reply = {"action": action, "code": code,
                                        "value": params.get("value")}
                if code == OAMS_OP_CODE_SUCCESS:
                    self._follower_replies_seen = True
                # A reverse follower failure nobody is waiting for: the
                # follower that was acknowledged has stopped (Cortex Bridge
                # 15 reports a later failure of the same request this way).
                if (action == OAMS_STATUS_REVERSE_FOLLOWING
                        and code != OAMS_OP_CODE_SUCCESS
                        and not self._follower_waiting):
                    self._reverse_follower_failed(code, params.get("value"))
                # The same for the forward follower: before, it was dropped
                # here and the lane kept reading as following.
                if (action == OAMS_STATUS_FORWARD_FOLLOWING
                        and code != OAMS_OP_CODE_SUCCESS
                        and not self._follower_waiting):
                    self._forward_follower_failed(code, params.get("value"))
                return
            logging.info("OAMS[%s]: ignoring non-completion action status"
                         " action=%d code=%d", self.oams_idx, action, code)
            return
        # F8: the unit ended the op because it lost its host session. Take
        # the session-loss path first (it settles the in-flight op with the
        # FIRMWARE_RESTART reason and blocks motion); the completion below
        # then finds nothing in flight.
        if (code == S.OAMS_OP_CODE_SESSION_LOST
                and getattr(self, "session_lost", None) is None
                and not self._session_just_restored(
                    params.get("#receive_time", self.reactor.monotonic()))):
            self._on_session_lost()
        # Publish the completion sentinel last, then notify the store (if
        # bound). The gen is the firmware echo (wire_gen) under the *2 protocol,
        # or the oldest pending FIFO entry on legacy firmware. Either way the
        # reducer rejects a gen that does not match the in-flight op; an
        # unsolicited completion-class status (gen=None / empty queue) is
        # never accepted. A released refusal brings its own generation.
        self.action_status = None
        if released or wire_gen is not None:
            gen = wire_gen
        elif self._gen_queue:
            gen = self._gen_queue.popleft()
        else:
            gen = None
        self._complete(self.action_status_code, self.action_status_value, gen)

    def _note_rewound(self, kind):
        """The unit's own unload, or a calibration that ended with its return
        to park, has just finished: for a moment the unit may refuse a load
        Busy while it settles (REWIND_BUSY_RETRY_S)."""
        reactor = getattr(self, "reactor", None)
        if reactor is not None:
            self._rewound = (reactor.monotonic(), kind)

    def _busy_reply_is_for(self, load, gen):
        """Is this Busy reply the refusal of `load`? A unit on the *2 or v4
        protocol echoes the generation. A legacy unit (the OpenAMS 1
        mainboard) answers in order, so its reply is owed to the oldest
        operation still unanswered, which must be this load."""
        if self._use_wide_gen_protocol:
            return gen is not None and gen == self._wire_gen32(load["gen"])
        if getattr(self, "_use_gen_protocol", False):
            return gen is not None and gen == self._wire_gen(load["gen"])
        queue = getattr(self, "_gen_queue", None)
        return gen is None and bool(queue) and queue[0] == load["gen"]

    def _retry_busy_load(self, params, gen):
        """Hold back a Busy refusal of the load in flight and send the same
        load again, when the host knows why the unit is busy and that it ends
        soon. True when the refusal was held.

        Busy is the unit's admission refusal (C1 §4.1; on the OpenAMS 1
        mainboard, its refusal of a second operation): nothing started, so
        the same load can be sent again on every protocol. It is held when:

        - a fault clear this host sent was still running (FAULT_CLEAR_BUSY_S):
          sent again once, when the clear has ended;
        - the unit had just rewound (_note_rewound): sent again every
          REWIND_BUSY_RETRY_INTERVAL_S until REWIND_BUSY_RETRY_S after the
          rewind.

        The load keeps its generation. A legacy unit's reply leaves its queue
        when it is held, and the next send queues the load again. Meanwhile
        the reducer still sees the load in flight, so the toolchange waits in
        its feed step. A cancel ends a held load at once (_cancel_held_load);
        a Busy refusal after the window goes on to the reducer, worded from
        what the host knows (_busy_load_reason)."""
        load = getattr(self, "_last_load", None)
        if (params["action"] != self.status_loading
                or params["code"] != OAMS_OP_CODE_ERROR_BUSY
                or load is None or load["cancelled"] or load.get("held")
                or not self._busy_reply_is_for(load, gen)):
            return False
        now = self.reactor.monotonic()
        if self.positioning_bays(now):
            # H16: the unit positions a newly inserted spool, which the
            # message names if the refusal goes through.
            load["positioning"] = True
        when = why = None
        sent = getattr(self, "_fault_clear_sent_at", None)
        if (sent is not None and not load["retried"]
                and 0.0 <= load["at"] - sent <= self.FAULT_CLEAR_BUSY_RETRY_S):
            load["retried"] = True
            when = now + max(0.1, self.fault_clear_remaining(now) + 0.1)
            why = "while a fault clear ran"
        rewound = getattr(self, "_rewound", None)
        if (load.get("rewind") is None and rewound is not None
                and load.get("first_at", load["at"]) >= rewound[0]
                and now < rewound[0] + self.REWIND_BUSY_RETRY_S):
            load["rewind"] = rewound
        rewind = load.get("rewind")
        if rewind is not None and now < rewind[0] + self.REWIND_BUSY_RETRY_S:
            when = max(when or 0.0, now + self.REWIND_BUSY_RETRY_INTERVAL_S)
            why = why or "%.1f s after its %s" % (now - rewind[0], rewind[1])
        if when is None:
            return False
        if gen is None:
            # A legacy unit answered in order: this reply was the load's.
            gen = self._gen_queue.popleft()
        load["held"] = True
        load["held_reply"] = (dict(params), gen)
        load["timer"] = self.reactor.register_timer(
            lambda eventtime, load=load: self._resend_held_load(load), when)
        logging.info("OAMS[%s]: the load of %s was refused busy %s; sending"
                     " it again in %.1f s", self.oams_idx,
                     self.spool_label(load["bay"]), why, when - now)
        return True

    def _resend_held_load(self, load):
        """The timer of a held refusal: send the same load again. When it
        cannot be sent, the refusal goes on and ends the load as it would
        have; when another operation started meanwhile, the reducer has moved
        on and the refusal is dropped."""
        load["timer"] = None
        if not load.get("held"):
            return self.reactor.NEVER
        load["held"] = False
        params, gen = load["held_reply"]
        if getattr(self, "_last_load", None) is not load:
            logging.info("OAMS[%s]: the refused load of %s is not sent again:"
                         " another operation started", self.oams_idx,
                         self.spool_label(load["bay"]))
            return self.reactor.NEVER
        if not load["cancelled"]:
            try:
                self.start_load_spool(load["bay"], load["gen"])
            except Exception:
                logging.exception("OAMS[%s]: sending the load again failed",
                                  self.oams_idx)
            else:
                # The same load: what the host learnt about it carries over.
                again = self._last_load
                again["first_at"] = load.get("first_at", load["at"])
                again["resent"] = True
                for key in ("retried", "rewind", "positioning"):
                    if key in load:
                        again[key] = load[key]
                return self.reactor.NEVER
        self._apply_action_status(params, gen, released=True)
        return self.reactor.NEVER

    def _drop_held_load(self):
        """Stop waiting to send a refused load again (a cancel, a resync, a
        disconnect); nothing is sent and nothing is reported."""
        load = getattr(self, "_last_load", None)
        if not load or not load.get("held"):
            return None
        load["held"] = False
        load["cancelled"] = True
        timer = load.get("timer")
        load["timer"] = None
        if timer is not None:
            self.reactor.unregister_timer(timer)
        return load["held_reply"]

    def _cancel_held_load(self):
        """A cancel while a refused load waits to be sent again: nothing runs
        on the unit, so nothing is sent to it, and the load ends cancelled at
        once, as the unit would end a load it was running. True when there
        was one."""
        held = self._drop_held_load()
        if held is None:
            return False
        params, gen = held
        params = dict(params, code=OAMS_OP_CODE_CANCEL)
        self.reactor.register_callback(
            lambda eventtime: self._apply_action_status(
                params, gen, released=True))
        return True

    def load_retry_since(self, now):
        """For the host's stall watch (Runtime._check_stalls): `now` while a
        load the unit refused Busy waits to be sent again (nothing is asked
        to move), the time it was sent again once it was, else None."""
        load = getattr(self, "_last_load", None)
        if not load:
            return None
        if load.get("held"):
            return now
        if load.get("resent"):
            return load["at"]
        return None

    def _busy_load_reason(self):
        """Why the unit refused the load Busy, as far as the host knows: it
        was positioning a newly inserted spool (H16), or it had just rewound
        and did not settle in time (_retry_busy_load sent the load again
        until then). None when the host does not know."""
        load = getattr(self, "_last_load", None) or {}
        reactor = getattr(self, "reactor", None)
        if load.get("positioning") or (
                reactor is not None
                and self.positioning_bays(reactor.monotonic())):
            return ("%s is positioning a newly inserted spool; retry when it"
                    " finishes" % self._unit_label())
        rewind = load.get("rewind")
        if rewind is not None:
            return ("%s was still busy after its %s and did not settle within"
                    " %.0f s; retry" % (self._unit_label(), rewind[1],
                                        self.REWIND_BUSY_RETRY_S))
        return None

    def _apply_action_status4(self, params, gen, released=False):
        """Protocol-v4 completion: the echoed generation is exact. Every
        status still reaches the reducer, which keeps the audit trail and
        rejects a stale one; the driver mirrors (current_spool, the waiter
        sentinel) move only when action and generation match the operation in
        flight, so a stale completion is observable but physically inert. A
        Busy refusal of the load in flight may be held first, as on the other
        protocols (_retry_busy_load)."""
        action = params["action"]
        code = params["code"]
        calibrating = action == self.status_calibrating
        if not (calibrating or code == OAMS_OP_CODE_ERROR_KLIPPER_CALL
                or action in (self.status_loading, self.status_unloading,
                              self.status_error)):
            logging.info("OAMS[%s]: ignoring non-completion action status"
                         " action=%d code=%d", self.oams_idx, action, code)
            return
        if (not released and self._active_action == self.status_loading
                and gen == self._active_gen
                and self._retry_busy_load(params, gen)):
            return
        value = params["value"] if calibrating else None
        if (code == S.OAMS_OP_CODE_SESSION_LOST
                and getattr(self, "session_lost", None) is None
                and not self._session_just_restored(
                    params.get("#receive_time", self.reactor.monotonic()))):
            self._on_session_lost()
        if (self._active_action is not None and gen == self._active_gen
                and action in (self._active_action, self.status_error)):
            if calibrating:
                self.action_status_value = value
                if code == OAMS_OP_CODE_SUCCESS:
                    self._note_rewound("calibration")
            self.action_status_code = code
            if action == self.status_loading and code == OAMS_OP_CODE_SUCCESS:
                self.current_spool = self._pending_bay
            elif (action == self.status_unloading
                  and code == OAMS_OP_CODE_SUCCESS):
                code = self._unload_reported_done()
                self.action_status_code = code
            self._active_action = None
            self._active_gen = None
            # Publish the completion sentinel last.
            self.action_status = None
        elif self._active_action is not None:
            logging.info(
                "OAMS[%s]: stale completion ignored by the driver mirror"
                " action=%s gen=%s (active action=%s gen=%s)",
                self.oams_idx, action, gen,
                self._active_action, self._active_gen)
        self._complete(code, value, gen)

    # -------------------------------------------------------------- utilities

    def float_to_u32(self, f):
        return struct.unpack("I", struct.pack("f", f))[0]

    def u32_to_float(self, i):
        return struct.unpack("f", struct.pack("I", i))[0]

    def _build_config(self):
        self._register_link_status_early()
        self._register_tray_info_early()
        self._register_status_handlers_early()
        self.mcu.add_config_cmd(
            "config_oams_buffer upper=%u lower=%u is_reversed=%u"
            % (self.float_to_u32(self.fps_upper_threshold),
               self.float_to_u32(self.fps_lower_threshold), self.fps_is_reversed))
        self.mcu.add_config_cmd(
            "config_oams_f1s_hes on1=%u on2=%u on3=%u on4=%u is_above=%u"
            % (self.float_to_u32(self.f1s_hes_on[0]),
               self.float_to_u32(self.f1s_hes_on[1]),
               self.float_to_u32(self.f1s_hes_on[2]),
               self.float_to_u32(self.f1s_hes_on[3]), self.f1s_hes_is_above))
        self.mcu.add_config_cmd(
            "config_oams_hub_hes on1=%u on2=%u on3=%u on4=%u is_above=%u"
            % (self.float_to_u32(self.hub_hes_on[0]),
               self.float_to_u32(self.hub_hes_on[1]),
               self.float_to_u32(self.hub_hes_on[2]),
               self.float_to_u32(self.hub_hes_on[3]), self.hub_hes_is_above))
        self.mcu.add_config_cmd(
            "config_oams_pid kp=%u ki=%u kd=%u target=%u"
            % (self.float_to_u32(self.kp), self.float_to_u32(self.ki),
               self.float_to_u32(self.kd), self.float_to_u32(self.fps_target)))
        self.mcu.add_config_cmd(
            "config_oams_ptfe length=%u" % (self.filament_path_length,))
        self.mcu.add_config_cmd(
            "config_oams_current_pid kp=%u ki=%u kd=%u target=%u"
            % (self.float_to_u32(self.current_kp),
               self.float_to_u32(self.current_ki),
               self.float_to_u32(self.current_kd),
               self.float_to_u32(self.current_target)))
        self.mcu.add_config_cmd("config_oams_logger idx=%u" % (self.oams_idx,))


def load_config_prefix(config):
    return OAMS(config)
