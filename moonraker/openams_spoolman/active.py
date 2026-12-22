# The active spool and the load-time pressure advance (C4 §7.2).
#
# Moonraker attributes usage to exactly one active spool; this class watches the
# host's lane status (C2) and keeps Moonraker's active spool on the bay the
# followed lane is loaded from, by calling ``set_active_spool`` in process. With
# ``settings.apply_pa_on_load`` it also runs ``SET_PRESSURE_ADVANCE`` from the
# linked spool's ``flow_k``, ``pa_offset`` and ``pa_velocity`` extras when a
# lane loads, runout-reloads onto another bay, or is found loaded after
# Klipper restarted. OFFSET and VELOCITY go only to an extruder whose config
# names a nonlinear model (Kalico); any other gets ADVANCE alone, with a
# warning when the spool names a nonzero offset or velocity. A nonlinear one
# gets its config values for what the spool leaves out. It never stores
# the link (the host owns it, C4 §1) and never raises out of ``on_status``.

import logging

from . import ops
from .api import SpoolmanError, SpoolmanUnavailable

_LOGGER = logging.getLogger(__name__)

# A sentinel that marks ``_active`` as "never set by this component".  Any
# comparison with a real spool id (or ``None``) is always unequal, so the
# first status call always runs — the same guarantee the old ``_sent`` flag
# provided — without needing a separate boolean.
_UNSET = object()

LOADED = "LOADED"


class ActiveSpool(object):
    def __init__(self, api, run_gcode, set_active_spool, seed=None):
        self._api = api
        self._run_gcode = run_gcode
        self._set_active_spool = set_active_spool
        # Without a seed, ``_UNSET`` guarantees the first status always calls
        # (``None != _UNSET`` is True).  With a seed, we start at the value
        # Moonraker already holds, so no redundant call is needed, and
        # ``_seeded`` prevents clearing it to None before we have a lane.
        self._active = _UNSET if seed is None else seed
        self._seeded = seed is not None
        self._lanes = {}        # lane name -> {"op", "unit"} of the last status
        # Extruders whose config names a nonlinear PA model, with their
        # configured values; until Klipper reports its config, none (ADVANCE
        # alone is safe on every model).
        self._nonlinear = {}

    @property
    def active(self):
        """The spool id last set on Moonraker; ``None`` means cleared."""
        return None if self._active is _UNSET else self._active

    def set_nonlinear_extruders(self, extruders):
        """The extruders whose config names a nonlinear PA model (C4 §7.2)
        and their configured values, as ``ops.nonlinear_pa_extruders`` reads
        them from Klipper's config."""
        self._nonlinear = dict(extruders or {})

    def host_restarted(self):
        """Klipper restarted and set its pressure advance back from its
        config, so a lane the next status finds loaded counts as a load
        again and gets its spool's PA (C4 §7.2)."""
        self._lanes = {}

    async def on_status(self, status, extruder=None):
        """One pass over an ``oams_manager`` v2 status dict (C2, C4 §7.2)."""
        try:
            await self._on_status(status, extruder)
        except Exception as error:  # a status pass must never take the host down
            _LOGGER.info("active spool: ignored error %s", error)

    async def _on_status(self, status, extruder):
        if not status or not status.get("ready"):
            return
        lanes = status.get("lanes_by_fps") or {}
        previous = self._lanes
        self._lanes = dict(
            (lane, {"op": entry.get("op"), "unit": entry.get("unit")})
            for lane, entry in lanes.items())
        name, entry = self._follow(lanes, extruder)
        spool_id = self._spool_id(status, entry)
        if self._seeded and entry is None:
            # While seeded and no lane is loaded, do not interfere with
            # Moonraker's active spool (it may have been set elsewhere). A
            # loaded lane, even on an unlinked bay, takes over (C4 §7.2).
            pass
        elif spool_id != self._active:
            # Record it only once Moonraker took it, so a failed call retries
            # on the next status instead of being forgotten.
            await self._set_active_spool(spool_id)
            self._active = spool_id
            self._seeded = False
        else:
            # Value matches the seeded state; we now own this position.
            self._seeded = False
        settings = status.get("settings") or {}
        if bool(settings.get("apply_pa_on_load")) and \
                self._is_event(name, entry, previous):
            await self._apply_pa(entry, spool_id)

    @staticmethod
    def _follow(lanes, extruder):
        """The lane to follow (C4 §7.2): the loaded one on ``extruder``.

        With no ``extruder``, a single loaded lane; several and no match is no
        lane.
        """
        loaded = [(lane, entry) for lane, entry in lanes.items()
                  if entry.get("op") == LOADED]
        if extruder is not None:
            for lane, entry in loaded:
                if entry.get("extruder") == extruder:
                    return lane, entry
            return None, None
        if len(loaded) == 1:
            return loaded[0]
        return None, None

    @staticmethod
    def _spool_id(status, entry):
        """The followed lane's bay's host link (C4 §7.2): ``[oams_idx, bay]``."""
        unit = entry.get("unit") if entry else None
        if not isinstance(unit, (list, tuple)) or len(unit) < 2:
            return None
        oams_idx, bay = unit[0], unit[1]
        oams = (status.get("topology") or {}).get("oams") or {}
        for name, topology in oams.items():
            if topology.get("idx") != oams_idx:
                continue
            for candidate in (status.get("devices") or {}).get(name, {}).get(
                    "bays") or []:
                if candidate.get("index") == bay:
                    return candidate.get("spool_id")
        return None

    @staticmethod
    def _is_event(name, entry, previous):
        """Whether this status is a load or a runout reload (C4 §7.2, first two)."""
        if entry is None or entry.get("op") != LOADED:
            return False
        before = previous.get(name)
        if before is None or before.get("op") != LOADED:
            return True
        return before.get("unit") != entry.get("unit")

    async def _apply_pa(self, entry, spool_id):
        lane_extruder = entry.get("extruder")
        if spool_id is None or lane_extruder is None:
            return
        try:
            spool = await self._api.request("GET", "/v1/spool/%s" % spool_id)
        except SpoolmanUnavailable as error:
            _LOGGER.info("active spool: PA skipped, Spoolman offline: %s", error)
            return
        except SpoolmanError as error:
            _LOGGER.info("active spool: PA skipped, Spoolman error: %s", error)
            return
        params = ops.pa_params(spool)
        config = self._nonlinear.get(lane_extruder)
        if config is None:
            dropped = [(name, value) for name, value in params
                       if name != "ADVANCE"]
            if any(value != 0 for _, value in dropped):
                _LOGGER.warning(
                    "openams_spoolman: spool %s sets %s, but %s has no "
                    "nonlinear pressure_advance_model in its config; only "
                    "ADVANCE is applied", spool_id,
                    " ".join("%s=%.4f" % item for item in dropped),
                    lane_extruder)
            params = [(name, value) for name, value in params
                      if name == "ADVANCE"]
        if not params:
            return
        if config is not None:
            wanted = dict(params)
            params = ops.nonlinear_pa_params(params, config)
            sent = dict(params)
            changed = [name for name in ("OFFSET", "VELOCITY")
                       if name in wanted and wanted[name] != sent[name]]
            if changed:
                _LOGGER.warning(
                    "openams_spoolman: spool %s sets a pa_offset without a "
                    "positive pa_velocity; %s is applied instead", spool_id,
                    " ".join("%s=%.4f" % (name, sent[name])
                             for name in changed))
        await self._run_gcode(
            "SET_PRESSURE_ADVANCE EXTRUDER=%s %s" % (
                lane_extruder,
                " ".join("%s=%.4f" % (name, value) for name, value in params)))
