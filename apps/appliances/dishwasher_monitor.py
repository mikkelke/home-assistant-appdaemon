"""
DishwasherMonitor - Tracks dishwasher state with power monitoring and program detection.

Appliance: Miele G5050 VI Active
Programs (per manual): QuickPowerWash, Gentle, ECO, Auto, Intensive. Rinse = QuickPowerWash with short=Yes. ECO has "short" (Express) toggle.
- Programme classification from energy + runtime (not power range)
- Full-duration guard before declaring Unemptied (ECO has long 0–3 W drying phase; real end ~4 h with small power blip)
- Feedback file stores all cycles; programme_confirmed_by_human for learning
- Fill window: 74 min (ECO with short=Yes) - door open before = adding dishes
- Start: Off -> Running on power (readings >= start_w), but a start-candidate phase keeps HA in Off
  until samples/peak/idle pattern (or high-W heater signature, or strict sustain) confirms a real run;
  door-close only accelerates the reading counter — it cannot publish Running on a single weak blip.
  After Unemptied / long plug outage -> Error, require door open, door-close arm, or sustained high
  power for start_sustain_seconds_without_door before the candidate can commit — so short plug blips
  cannot start a "new cycle".
- Plug unavailable: brief gaps are ignored; if power stays unavailable/unknown for
  power_unavailable_error_after_seconds -> Error (not Off). Recovery: power returns -> Off; or force_off / force_unemptied.

Normal full wash (every time): Off -> Running -> Unemptied -> Emptied -> Off
    (Power detects finish while door closed -> Unemptied; user opens -> Emptied; closes -> Off.)

States:
    - Off: Idle, ready for next load, or after emptying (door closed)
    - Running: Wash cycle in progress
    - Unemptied: Cycle completed (power dropped), door still closed — waiting to empty
    - Emptied: Door open after cycle complete — user emptying
    - Error: Power plug unavailable too long — confirm plug/HA; use force_off / force_unemptied to clear
    - Paused: Exception only — door opened during Running with high power (adding dishes), or mid-cycle pause
"""

import appdaemon.plugins.hass.hassapi as hass  # type: ignore
import os
import time
import yaml
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Sibling modules import at top level so AppDaemon's dependency scan sees them and reloads this app
# when they change.
from cycle_store import format_utc, parse_utc

# Shared save/restore-snapshot/staleness-check plumbing for the on-disk store above - see
# cycle_persistence.py's module docstring for the split between what it owns and what stays
# here (boot resolution policy, detection/guard/classification logic).
from cycle_persistence import CyclePersistenceMixin
from appliance_owner import ApplianceOwnerMixin

# A start or emptying that ActorAttribution can only settle minutes after the event.
from actor_followup import ActorFollowupMixin

# Pure history/power-signal helpers shared with the washer (sibling-import modules; AppDaemon
# puts app dirs on sys.path — same precedent washer_monitor.py already relies on).
import door_history
import feedback_io
from completed_measurements import completed_measurements
import washer_history as whist
import washer_power as wpow


def _parse_utc(s: str):
    """Parse ISO timestamp to timezone-aware UTC datetime."""
    if not s:
        return None
    s = str(s).strip().replace("Z", "+00:00")
    if "+" not in s[-7:] and "-" not in s[-7:]:
        s = s + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


class DishwasherMonitor(ActorFollowupMixin, ApplianceOwnerMixin, CyclePersistenceMixin, hass.Hass):
    PROGRAMME_PROFILES = {}

    # Attribution state (see _attribute), class-level so it also exists before initialize().
    _cycle_actor = None  # ActorAttribution result for whoever started the current cycle
    last_door_closed_at = None  # UTC of the last door close with the machine Off or Emptied
    door_handled_until = None  # UTC up to which door events in Unemptied were already handled
    announce_entity = None  # input_boolean; off silences the Sonos finish announcement
    # The start is anchored on the door close that loaded the machine, which can precede the power
    # edge by hours on a delayed start; a close older than this is not trusted.
    LOAD_ANCHOR_MAX_AGE_S = 12 * 3600
    # A reading at or above this is main wash activity (the 50 W that stamps _last_high_power_time),
    # never a programme-end blip.
    END_BLIP_MAX_W = 50.0
    # Closed-door standby: below this the machine idles; a running delay countdown draws more.
    TIMER_IDLE_BELOW_W = 0.04
    # A countdown draws 0.06-0.09 W; above this the display is awake (0.6-1.5 W), which says nothing.
    TIMER_AWAKE_ABOVE_W = 0.3
    TIMER_WINDOW_S = 600
    TIMER_ENTITY = "binary_sensor.dishwasher_timer"
    _timer_since = None  # UTC the delay timer was set, None while no timer is seen
    _standby_points = ()  # recent (UTC, watts) plug readings, see _remember_standby
    confirmed_programme_entity = None
    short_entity = None
    reset_programme_selector_on_start = True

    def _safe_cancel_timer(self, handle):
        """Cancel a timer only if still running (avoids invalid-handle warnings)."""
        try:
            if handle and self.timer_running(handle):
                self.cancel_timer(handle)
                return True
        except Exception:
            pass
        return False

    _APPLIANCE_UI_STATES = frozenset({"Off", "Running", "Paused", "Unemptied", "Emptied", "Error"})

    def _sync_ui_select(self, state_str):
        """Mirror state string to input_select helper (Lovelace survives HA restart)."""
        sel = getattr(self, "ui_state_select", None)
        if not sel or state_str not in self._APPLIANCE_UI_STATES:
            return
        try:
            self.call_service("input_select/select_option", entity_id=sel, option=state_str)
            # Defer verify so HA can apply; catches failed sync or manual helper edits (no ha-dashboard change needed)
            self.run_in(self._verify_ui_select_mismatch, 2, expected=state_str)
        except Exception as e:
            self.log(f"ui_state_select sync failed ({sel!r} -> {state_str}): {e}", level="DEBUG")

    def _verify_ui_select_mismatch(self, kwargs):
        """Log WARNING if input_select still disagrees with sensor after sync (upstream fix: sync or stop editing helper)."""
        expected = kwargs.get("expected")
        sel = getattr(self, "ui_state_select", None)
        if not expected or not sel:
            return
        try:
            actual = self.get_state(sel)
            sensor_st = self.get_state(self.state_entity)
            if actual and actual != expected:
                self.log(
                    f"State mirror mismatch: {self.state_entity}={sensor_st!r} (authoritative) but {sel}={actual!r} "
                    f"(expected {expected!r}) - fix AppDaemon sync or manual helper edit",
                    level="WARNING",
                )
        except Exception as e:
            self.log(f"ui_state_select verify failed: {e}", level="DEBUG")

    # _set_state_entity / _save_cycle_state / _build_cycle_store_payload are inherited from
    # CyclePersistenceMixin - only this appliance's own field map and write-trigger fields are
    # supplied here. See cycle_persistence.py for the shared mechanism (throttle, Off-clears,
    # CycleStore.save() gating) and for why last_state_change is deliberately never in the map
    # below: persisting it would let the cooling period swallow the very first post-restart
    # transition, exactly the class of wedge this file has hit before; state_since is its
    # store-safe twin (see its own init comment further down).

    def _cycle_store_trigger_fields(self):
        """Beyond the state string (always checked), a change to any of these forces an
        immediate write rather than waiting out store_min_write_interval_s."""
        return (
            lambda: self.start_time,
            lambda: self.notification_sent,
            lambda: self.detected_programme,
            lambda: self.expected_dur_at_start,
            lambda: (self._cycle_actor or {}).get("person"),
            lambda: self.door_handled_until,
        )

    def _cycle_store_field_map(self):
        """Non-envelope fields for the on-disk payload - the common envelope (state,
        state_since, cycle_id, entity_recreated_at) is handled once, in the mixin. Deliberately
        excludes timer/start-candidate handles and the power-reading ring buffer (both refill
        within a minute or two of boot)."""
        return {
            "cycle_start_time": lambda: format_utc(self.start_time) if self.start_time else None,
            "energy_at_start": lambda: self.energy_start,
            "pause_from_low_power": lambda: self.pause_from_low_power,
            "detected_programme": lambda: self.detected_programme,
            "detected_short": lambda: self.detected_short,
            "detected_quick_short": lambda: self.detected_quick_short,
            "quick_shape_seen": lambda: self.quick_shape_seen,
            "expected_dur_at_start": lambda: self.expected_dur_at_start,
            "max_power_w": lambda: self.max_power_w,
            "door_opened_during_cycle": lambda: self.door_opened_during_cycle,
            "last_door_closed_at": lambda: format_utc(self.last_door_closed_at) if self.last_door_closed_at else None,
            "door_handled_until": lambda: format_utc(self.door_handled_until) if self.door_handled_until else None,
            "strict_start_until_door_or_sustain": lambda: self._strict_start_until_door_or_sustain,
            "last_high_power_time": (
                lambda: format_utc(self._last_high_power_time) if self._last_high_power_time else None
            ),
            "notification_sent": lambda: self.notification_sent,
            "started_by": lambda: (self._cycle_actor or {}).get("person"),
            "started_by_method": lambda: (self._cycle_actor or {}).get("method"),
            "started_by_anchor": lambda: (self._cycle_actor or {}).get("anchor"),
        }

    def initialize(self):
        # ----- Configuration -----
        self.power_sensor = self.args["power_sensor"]
        self.energy_sensor = self.args["energy_sensor"]
        self.door_sensor = self.args["door_sensor"]
        self.state_entity = self.args["state_entity"]
        self.ui_state_select = self.args.get("ui_state_entity")
        if self.ui_state_select == "":
            self.ui_state_select = None
        if not self.ui_state_select and self.state_entity and str(self.state_entity).startswith("sensor."):
            self.ui_state_select = "input_select." + str(self.state_entity).split(".", 1)[1]
        self.confirmed_programme_entity = self.args.get("confirmed_programme_entity")
        self.short_entity = self.args.get("short_entity")
        self.emptied_button_entity = self.args.get("emptied_button_entity", "input_button.dishwasher_emptied")
        # When True, reset programme selector to "—" at cycle start so user must confirm each run
        self.reset_programme_selector_on_start = self.args.get("reset_programme_selector_on_start", True)
        self.start_w = float(self.args["start_w"])
        self.stop_w = float(self.args["stop_w"])
        self.run_for = int(self.args["run_for"])
        self.stop_for = int(self.args["stop_for"])

        # Programmes from YAML (replaces programs/power_range)
        self._load_programme_profiles()

        # Feedback and learning
        self.feedback_file = self.args.get("feedback_file") or os.path.join(
            os.path.dirname(__file__), "dishwasher_feedback.json"
        )
        self._learned_durations = {}
        self._load_and_apply_feedback()

        # Cycle validation and fill window
        self.min_cycle_minutes = int(self.args.get("min_cycle_minutes", 74))
        self.min_energy_kwh = float(self.args.get("min_energy_kwh", 0.3))
        self.fill_window_minutes = int(self.args.get("fill_window_minutes", 74))
        self.pause_timeout_minutes = int(self.args.get("pause_timeout_minutes", 5))

        # Finish guard: fraction of the guard duration that must elapse before accepting 0W as
        # done (see _get_guard_duration / _confirm_finished). Once a programme has enough
        # confirmed cycles, anchor the guard duration to what the machine actually does instead
        # of always trusting the profile's nominal figure (e.g. ECO nominal 234 vs learned
        # avg ~218-224 meant genuinely-finished cycles sat blocked for minutes).
        self.finish_guard_fraction = float(self.args.get("finish_guard_fraction", 0.95))
        self.finish_guard_use_learned = bool(self.args.get("finish_guard_use_learned", True))
        self.finish_guard_min_learned_n = int(self.args.get("finish_guard_min_learned_n", 5))

        # History correction: threshold for "high power" in energy series (W)
        self.energy_active_watts = float(self.args.get("energy_active_watts", 100.0))

        # Restart-safe cycle reconstruction (2026-08-12): when the state entity is missing/Off
        # at init, ask the recorder for the last N hours of plug history before believing the
        # instantaneous power read - ECO's passive AutoOpen dry draws 0.0 W for >1 h while the
        # machine is still running. Window must cover the longest programme incl. its dry tail.
        self.restore_history_window_hours = float(self.args.get("restore_history_window_hours", 5.0))
        # Genuine cycle signature: at least this many >1 kW heater bursts in the window
        # (or energy >= min_energy_kwh; either alone qualifies).
        self.restore_min_heater_bursts = int(self.args.get("restore_min_heater_bursts", 3))
        # Resume only while the finish decision could still be pending: past
        # guards + dry tail + this grace, the cycle is treated as concluded (someone may
        # already have emptied it unseen; re-announcing a stale cycle beats nothing, but a
        # false Unemptied card does not).
        self.restore_conclude_grace_minutes = int(self.args.get("restore_conclude_grace_minutes", 15))
        # Boot self-heal announce staleness (2026-08-20): a restored-Running cycle that the
        # boot self-heal concludes as finished is a boot-time HYPOTHESIS, not a live edge. When
        # the machine's estimated end (last high-power + dry tail - never raw 0W idleness) is
        # older than this, a full Sonos blast about a load done long ago is downgraded to a
        # quiet mobile push; a door-open edge since that end (emptied during the outage)
        # suppresses it entirely. See _finish_with_dry_tail's boot_self_heal branch.
        self.announce_freshness_minutes = float(self.args.get("announce_freshness_minutes", 20))
        self.announce_entity = self.args.get("announce_entity")

        # Start candidate: HA stays Off/Unemptied until power evidence proves a real start (blocks plug blips / door-arm single-sample false starts).
        self.start_candidate_window_s = int(
            self.args.get("start_validation_window_s", self.args.get("start_candidate_window_s", 180))
        )
        self.start_candidate_min_active_samples = int(
            self.args.get("start_validation_min_active_samples", self.args.get("start_candidate_min_active_samples", 3))
        )
        self.start_candidate_min_peak_w = float(
            self.args.get("start_validation_fast_confirm_w", self.args.get("start_candidate_min_peak_w", 17.0))
        )
        self.start_candidate_extended_active_samples = int(
            self.args.get(
                "start_validation_fast_confirm_samples",
                self.args.get("start_candidate_extended_active_samples", 3),
            )
        )
        self.start_candidate_high_confidence_w = float(
            self.args.get(
                "start_validation_high_confidence_w",
                self.args.get("start_candidate_high_confidence_w", self.energy_active_watts),
            )
        )
        self.start_candidate_idle_w = float(
            self.args.get("start_validation_idle_w", self.args.get("start_candidate_idle_w", self.stop_w))
        )
        self.start_candidate_idle_grace_s = int(self.args.get("start_candidate_idle_grace_s", 25))
        apply_to_recovery = bool(
            self.args.get(
                "start_validation_apply_to_recovery",
                self.args.get("start_candidate_apply_to_unemptied_recovery", True),
            )
        )
        if not apply_to_recovery:
            self.log(
                "start_validation_apply_to_recovery=false is ignored; recovery path is always gated by start validation",
                level="WARNING",
            )
        self.start_candidate_apply_to_unemptied_recovery = True
        # Optional tie-breaker: if >0, allow commit when energy (kWh) rose this much since candidate began,
        # with at least min_active_samples (coarse meter — keep 0 unless you tune from history).
        self.start_candidate_min_energy_delta_kwh = float(
            self.args.get(
                "start_validation_min_energy_kwh",
                self.args.get("start_candidate_min_energy_delta_kwh", 0.0),
            )
        )
        self._start_candidate_active = False
        self._start_candidate_source = None  # "off" | "unemptied_recovery"
        self._start_candidate_active_samples = 0
        self._start_candidate_max_w = 0.0
        self._start_candidate_began_at = None
        self._start_candidate_energy_at_start = None  # kWh snapshot when candidate began
        self._start_candidate_window_timer = None
        self._start_candidate_idle_timer = None

        # Safety watchdogs - prevent stuck states
        self.max_running_hours = float(self.args.get("max_running_hours", 5))
        self.unemptied_timeout_hours = float(self.args.get("unemptied_timeout_hours", 0))  # 0 = disabled
        self.emptied_timeout_minutes = int(self.args.get("emptied_timeout_minutes", 5))
        self.min_emptying_seconds = int(self.args.get("min_emptying_seconds", 45))

        # Power readings buffer and state stability
        self.power_readings = []
        self.pattern_window = 10
        self.high_power_counter = 0
        self.low_power_counter = 0
        self.high_power_threshold = int(self.args.get("high_power_threshold", 2))  # 2 = enter Running sooner so programme selector appears quickly
        self.low_power_threshold = 5
        self.cooling_period = 300

        # Door-close fast start (power still gates Running): factual close vs temporary arm
        self.door_close_fast_start_window_s = int(self.args.get("door_close_fast_start_window_s", 900))
        self.last_door_closed_at = None  # timezone-aware UTC
        self.door_handled_until = None
        self.door_fast_start_armed_until = None
        self.pending_start_used_fast_path = False

        # After a wash ends, require door interaction OR sustained high power before Off->Running (blocks plug blips)
        self.start_sustain_seconds_without_door = int(self.args.get("start_sustain_seconds_without_door", 120))
        self._strict_start_until_door_or_sustain = False  # True after Unemptied or abnormal Off while wash had run
        self._sustain_start_begin = None  # timezone-aware UTC: first moment power >= start_w while gated Off
        # Plug unavailable: tolerate short gaps; after this many seconds -> Error (not Off)
        self.power_unavailable_error_after_seconds = int(self.args.get("power_unavailable_error_after_seconds", 180))
        self.power_unavailable_error_timer = None
        # A dead plug is maintenance Mikkel must act on -> page the phone, one push per
        # outage + all-clear on recovery (gw2000a_watchdog policy; the house feed stays
        # out of it - dead sensors are not house behavior).
        self.notify_target = self.args.get("notify_target", ["mikkel"])
        self._plug_error_pushed = False

        # State tracking
        self.program_timer = None
        self.low_power_timer = None
        self.start_time = None
        self.energy_start = None
        self.last_state_change = None
        # state_since mirrors last_state_change (both stamped together in _should_change_state)
        # but is a SEPARATE attribute so it can be persisted to the on-disk store: restoring
        # last_state_change itself is deliberately never done (see initialize()'s
        # boot-resolution comment - it would let the cooling period swallow the very first
        # post-restart transition), but state_since is exactly the field the store exists to
        # carry for the clock-free states (Unemptied watchdog) - see _build_cycle_store_payload.
        self.state_since = None
        self.notification_sent = False
        self.poll_timer = None
        self.classify_timer = None
        self.expected_dur_at_start = None
        self.detected_programme = "unknown"
        self.detected_short = False  # ECO with short=Yes inferred from energy+runtime
        self.detected_quick_short = False  # QuickPowerWash with short=Yes (rinse/salt cycle)
        self.quick_shape_seen = False
        self.max_power_w = 0.0
        self._last_high_power_time = None  # Last time power was high (e.g. >50 W); used to detect drying phase

        # Dry tail (2026-08-12): when the finish guards + energy idle are met, the Unemptied
        # transition (and its announcement) is deferred until the machine's own programme end
        # (guard-open + per-programme dry_tail_minutes). The stash holds the feedback values
        # computed at guard time so the learned-duration series never absorbs the tail.
        self.dry_tail_timer = None
        self._dry_tail_pending = None

        # Pause state tracking
        self.pause_timer = None
        self.pause_finish_timer = None
        self.pause_from_low_power = False
        self.door_opened_time = None
        self.door_opened_during_cycle = False

        # Watchdog timers
        self.running_watchdog_timer = None
        self.unemptied_watchdog_timer = None
        self.emptied_timeout_timer = None
        self.emptied_at = None  # When we entered Emptied (for min_emptying_seconds check)

        # Get Sonos Notifier App instance
        self.sonos_notifier = None
        try:
            self.sonos_notifier = self.get_app("SonosNotifier")
            if self.sonos_notifier:
                self.log("Successfully got instance of SonosNotifier.", level="INFO")
            else:
                self.log("WARN: SonosNotifier app not found.", level="WARNING")
        except Exception as e:
            self.log(f"WARN: Error getting SonosNotifier app: {e}", level="WARNING")

        # Carry the cycle identity through finish and restore so owner edits address one load.
        self.cycle_id = None
        self._entity_recreated_at = None

        # Durable on-disk shadow of this cycle's state - survives what sensor.dishwasher_state
        # cannot: HA erases AppDaemon set_state entities, and the cycle clock living in their
        # attributes, on every restart (see cycle_store.py's module docstring). Filename MUST
        # end in _state.json: .gitignore excludes that pattern and deploy.sh only rsyncs
        # git-tracked files, so this runtime file can never accidentally ship or get committed.
        # See cycle_persistence.py's _init_cycle_store for why the default path is built here,
        # not there.
        self._init_cycle_store(
            appliance="dishwasher",
            default_path=Path(__file__).with_name("dishwasher_cycle_state.json"),
        )
        # Boot-restore staleness: a stored Running/Paused whose clock is this old, or whose
        # payload was saved this long ago, is more likely an abandoned/wedged write than a
        # cycle worth resuming - reject it and fall through to Off. Clock-free restored states
        # (Unemptied/Emptied/Error) get no equivalent extra check: _restore_remaining_seconds
        # already floors an expired watchdog at 60s, so an over-age one just self-clears within
        # a minute while still leaving a logbook entry.
        self.store_max_downtime_hours = float(self.args.get("store_max_downtime_hours", 12))
        # A stored start_time in the future (box clock behind real time at boot, before NTP
        # syncs) must be rejected outright, not just left to fail the "too old" check above -
        # every duration guard downstream would compare against a negative run length and
        # could never pass, wedging a restored Running/Paused permanently. The small allowance
        # only tolerates second-level rounding in the stored timestamp, not genuine clock skew.
        self._boot_future_start_skew_s = float(self.args.get("boot_future_start_skew_s", 60))

        # ----- Boot state resolution: entity -> store -> helper -> Off -----
        # A HA restart erases sensor.dishwasher_state (and the cycle clock in its attributes)
        # outright; an AppDaemon-only restart leaves the entity untouched. Read the entity's
        # full state ONCE, here, before any write - _set_state_entity below is the first write
        # this boot, and on 2026-07-27 a restore function read the entity back AFTER that write
        # had already recreated it with no attributes, so its own cycle_start_time read back as
        # None forever while state stayed Running with no armed exit. Every restore function
        # now consumes this same captured snapshot (self._boot_full_state) instead of a live
        # read, so that bug class cannot recur.
        existing, _, store_data = self._capture_cycle_store_boot_snapshot()

        valid_states = ("Running", "Unemptied", "Paused", "Emptied", "Error")
        # Precedence for the resolved state at boot, in order: (1) the live entity, trusted
        # outright when an AppDaemon-only reload left it untouched; (2) the durable on-disk
        # store, when the entity was erased and the store passes the staleness/future/gate
        # checks below - a store-restored clock is more precise than an inferred one; (3)
        # history resume (_maybe_resume_cycle_from_history, invoked later once self.state is
        # known to be "Off") as the fallback when the store has nothing usable - it infers a
        # cycle from the plug's recorder history instead of any persisted state at all; (4) the
        # input_select helper, clock-free states only (Running/Paused there alone never carry a
        # clock - see the gate below); (5) Off.
        entity_sourced = existing in valid_states
        if not entity_sourced:
            # Entity missing/unknown/unavailable - HA likely erased it. Record when, purely
            # for observability in the store payload; carry the original stamp forward across
            # an AD-only restart within the same erased-entity episode when the store has one
            # (e.g. AppDaemon itself crash-looping before ever completing its first
            # post-erasure republish a few lines below) - only stamp a fresh "now" the first
            # time this episode is observed, matching this comment (previously this stamped
            # "now" unconditionally here, contradicting it - see FIX 6, 2026-08-12 review).
            prior = parse_utc(store_data.get("entity_recreated_at")) if store_data else None
            self._entity_recreated_at = prior or self._now_utc()
        elif store_data:
            self._entity_recreated_at = parse_utc(store_data.get("entity_recreated_at"))

        # state_since (see its init comment): prefer what the live entity says - its published
        # state_since, else its last_changed (an entity republished after a HA restart has a
        # last_changed of that republish, so the attribute must win) - else carry forward
        # whatever the store's own state_since already was, rather than treating "now" as a
        # fresh one.
        boot_full = self._boot_full_state if entity_sourced and isinstance(self._boot_full_state, dict) else {}
        boot_last_changed = (
            (boot_full.get("attributes") or {}).get("state_since")
            or boot_full.get("last_changed")
            or boot_full.get("last_updated")
        )
        if boot_last_changed:
            self.state_since = parse_utc(boot_last_changed)
        elif store_data:
            self.state_since = parse_utc(store_data.get("state_since"))
        if store_data and store_data.get("door_handled_until"):
            self.door_handled_until = parse_utc(store_data.get("door_handled_until"))

        # Capture the mirror BEFORE any publish below syncs our own state into it - the
        # history-resume fallback (_maybe_resume_cycle_from_history, step 3 in the precedence
        # comment above) needs the pre-restart value ("was a cycle live at the wipe?"), and
        # _sync_ui_select would overwrite it with "Off" first.
        helper_state = self.get_state(self.ui_state_select) if self.ui_state_select else None
        self._ui_helper_at_init = helper_state

        # FLAW 1 (2026-09 audit): a Running/Paused store candidate rejected below (stale
        # start_time, future clock, ...) must not come back from the dead a few lines further
        # down in initialize() - _restore_cycle_tracking_from_entity used to read the SAME raw,
        # unvalidated store payload unconditionally, so a store rejected here for e.g. a 20h-old
        # start_time was still applied verbatim once _maybe_resume_cycle_from_history (invoked
        # later, once self.state is "Off") separately re-established Running from the plug's
        # actual recorder history. Recorded here so that later restore call can treat the store
        # as absent instead.
        boot_store_rejected = False

        try:
            if entity_sourced:
                # AD-only reload: the live entity is the most-trusted signal there is - trust
                # it outright, exactly as before this change. Store/helper are not consulted.
                resolved_state = existing
                gate_start_time = None  # not checked below - see the gate's own comment
            else:
                store_state = store_data.get("state") if store_data else None
                store_ok = store_state in valid_states
                store_start = None
                if store_ok and store_state in ("Running", "Paused"):
                    now = self._now_utc()
                    store_start = parse_utc(store_data.get("cycle_start_time"))
                    saved_at = parse_utc(store_data.get("saved_at"))
                    # Staleness / future-clock rejection is shared mechanism - see
                    # cycle_persistence.py's _cycle_store_validate_running_candidate for why a
                    # future start_time, one older than max_running_hours, or a saved_at older
                    # than store_max_downtime_hours must all be rejected here.
                    store_ok = self._cycle_store_validate_running_candidate(
                        state=store_state,
                        start_time=store_start,
                        saved_at=saved_at,
                        now=now,
                        future_skew_s=self._boot_future_start_skew_s,
                        max_running_hours=self.max_running_hours,
                        max_downtime_hours=self.store_max_downtime_hours,
                    )
                    if not store_ok:
                        boot_store_rejected = True
                if store_ok:
                    resolved_state = store_state
                    gate_start_time = store_start
                    if helper_state in valid_states and helper_state != store_state:
                        # Write order is store -> entity -> helper, so the store can never be
                        # behind the mirror - it always wins, but a disagreement is still worth
                        # a WARNING (e.g. a stuck/manually-edited helper).
                        self.log(
                            f"CycleStore says {store_state!r} but {self.ui_state_select} says "
                            f"{helper_state!r} - trusting the store (write order is store -> "
                            f"entity -> helper, so the store can never be behind)",
                            level="WARNING",
                        )
                elif helper_state in ("Running", "Paused"):
                    # The mirror never carries a clock - it is a bare state string, always was.
                    # The store above already proved unable to supply one either (missing,
                    # wrong appliance, corrupt, or its own start_time/age was just rejected),
                    # so seeding the name from the helper here would only be caught by the gate
                    # below anyway; log the more specific, informative reason instead.
                    self.log(
                        f"{self.ui_state_select} says {helper_state} but no trustworthy cycle "
                        f"clock is available from the entity or the on-disk store - not "
                        f"seeding; power detection re-establishes a cycle that is still running",
                        level="INFO",
                    )
                    resolved_state = "Off"
                    gate_start_time = None
                elif helper_state in valid_states:
                    resolved_state = helper_state
                    gate_start_time = None
                    self.log(
                        f"State seeded from {self.ui_state_select} - sensor was missing (HA restart?)",
                        level="INFO",
                    )
                else:
                    resolved_state = "Off"
                    gate_start_time = None

            # Gate: self.state is only ever assigned Running/Paused in a branch that already
            # holds a non-None start_time. Checked here for store/helper-sourced resolutions;
            # entity-sourced ones are trusted outright (see above) and in practice always do
            # carry one, since the same code path always writes both together. If no
            # trustworthy start_time is recoverable from any source, fall through to Off - a
            # dishwasher that never ran looks the same. (Historical note: before the on-disk
            # store existed, Running/Paused could never be seeded at all after an erase,
            # because the ONLY carrier of a cycle clock was the entity itself - precisely what
            # HA erases. The store now fixes that for the store-sourced path; the helper alone
            # still never carries a clock, so a helper-only resolution can never populate a
            # start_time and is pre-empted above before it would even reach this gate.)
            if not entity_sourced and resolved_state in ("Running", "Paused") and gate_start_time is None:
                self.log(
                    f"Boot resolve: {resolved_state} has no trustworthy start_time from entity "
                    f"or store - falling through to Off",
                    level="WARNING",
                )
                resolved_state = "Off"
        except Exception as e:
            # A corrupt store, or any other unexpected failure in the resolution above,
            # degrades to the pre-store behaviour rather than taking the app down with it.
            self.log(f"Boot state resolution failed: {e} - falling back to legacy resolution", level="WARNING")
            resolved_state = existing if existing in valid_states else "Off"
            if resolved_state == "Off" and helper_state in ("Unemptied", "Emptied", "Error"):
                resolved_state = helper_state
                self.log(
                    f"State seeded from {self.ui_state_select} - sensor was missing (HA restart?)",
                    level="INFO",
                )

        self.state = resolved_state
        # A helper-seeded Unemptied/Emptied (see the helper_state branches above) carries no
        # clock at all: entity_sourced is False (nothing to read last_changed from) and the
        # store had nothing usable either (else this boot would have store-sourced instead), so
        # state_since - set above only from boot_last_changed or store_data - is still None
        # here. Left unfixed, that None persists to the store (_build_cycle_store_payload) and
        # every subsequent HA erasure re-arms any watchdog keyed off it from its full period
        # instead of any remaining time (FIX 4, 2026-08-12 review). Stamp "now" so the clock at
        # least starts somewhere, same as a state genuinely entered for the first time right now
        # would get via _should_change_state.
        if self.state != "Off" and self.state_since is None:
            self.state_since = self._now_utc()
        self._restore_cycle_owner(boot_full, None if boot_store_rejected else store_data, store_start_key="cycle_start_time")
        if self.state != "Off" and not boot_store_rejected:
            self._cycle_actor = self._restored_cycle_actor()
        self._set_state_entity( state=self.state)
        if self.state == "Unemptied":
            self._strict_start_until_door_or_sustain = True

        if self.state == "Error":
            ps = self.get_state(self.power_sensor)
            if ps not in ("unknown", "unavailable", None):
                self._transition_to_off("Persisted Error cleared on startup (power sensor OK)", force=True)
            else:
                self.log(
                    "Startup: Error persists while power sensor still unavailable — fix plug/HA or dishwasher_force_off",
                    level="WARNING",
                )

        # Restart-safe cycle reconstruction (2026-08-12): an HA restart wipes set_state
        # entities, and the old restore looked only at instantaneous power - 0.0 W during
        # ECO's passive AutoOpen dry - and concluded "nothing running", so the 11:38 cycle
        # ended silently in Off. Ask the recorder instead of the plug's current reading.
        if self.state == "Off":
            try:
                self._maybe_resume_cycle_from_history()
            except Exception as e:
                self.log(f"History resume check failed: {e}", level="WARNING")

        # Restore cycle tracking for Running/Paused so duration, energy, and pause-exit logic work after AD restart
        # Snapshot of what the restore actually anchored, for the boot self-heal below (see its
        # own comment): _update_running_attributes() a few lines down reclassifies and
        # overwrites self.detected_programme from live elapsed+energy, so the value
        # _restore_cycle_tracking_from_entity just restored from the store/entity would
        # otherwise be lost by the time self-heal runs (FIX 1, 2026-08-12 review).
        restored_detected_programme = None
        if self.state in ("Running", "Paused"):
            # FLAW 1 (2026-09 audit): when the store's Running/Paused candidate was rejected
            # above (and this Running/Paused came from _maybe_resume_cycle_from_history instead),
            # the store must be treated as absent here - its raw, unvalidated payload must not
            # overwrite what history resume just correctly established.
            self._restore_cycle_tracking_from_entity(use_store=not boot_store_rejected)
            if self.state == "Running":
                restored_detected_programme = self.detected_programme
                if self.start_time and not self.poll_timer:
                    self.poll_timer = self.run_in(self._poll_power, 60)
                if self.start_time and not self.classify_timer:
                    self.classify_timer = self.run_in(self._tick_classify, 10)
                if self.start_time:
                    # Republish progress/ETA attributes (cycle_start_time included) right away
                    # rather than leaving the UI blank until the next _tick_classify - mirrors
                    # dryer_monitor.py's _restore_running_state, which does the same.
                    # _update_running_attributes is a Running-only no-op for Paused (checks
                    # get_state(state_entity) == "Running"), so it is not called there.
                    self._update_running_attributes()
            elif self.state == "Paused" and self.start_time and not self.poll_timer:
                self.poll_timer = self.run_in(self._poll_power, 60)
        elif self.state == "Unemptied" and not self.poll_timer:
            # FLAW 6 (2026-09 audit, closed out): boot resolving directly into Unemptied (live
            # entity or store) used to arm no timer at all, so _poll_power's missed-door-edge
            # reconciler (see its own Unemptied branch) could only ever run after a LIVE
            # _transition_to_unemptied - never for a machine that was ALREADY Unemptied before
            # this restart. Every deploy here is an AppDaemon restart, so that left the
            # reconciler unreachable across most restarts, not just an edge case. Arm the same
            # poll loop Running/Paused already get above.
            self.poll_timer = self.run_in(self._poll_power, 60)

        # The FIRST write above (_set_state_entity a few lines up) necessarily persisted a
        # store payload from BEFORE the restore dispatch populated start_time/energy_start/etc,
        # since those only exist inside _restore_cycle_tracking_from_entity, called just above.
        # For Running that gets silently corrected as a side effect of the _update_running_
        # attributes call just added above (a second, self-triggered write) - but Paused, Error,
        # and a self-healed Off/Unemptied (see the Error branch above) have no such second write
        # at all. _store_only=True (FIX 5, 2026-08-12 review) so this forces the store write
        # without a second, redundant HA publish of the exact same state _set_state_entity a
        # few lines up already sent: that used to republish to HA a second time with no
        # attributes right after _update_running_attributes() (Running) or the Error/self-heal
        # branches' own attributes just wrote the real ones - a second identical-state publish
        # this repo has already seen strip attributes on some HA/AppDaemon setups (see
        # _set_state_entity's own docstring), and AD 4.5.13's merge semantics for that specific
        # case are unconfirmed locally. Still forces the store write unconditionally so this
        # always lands rather than being skipped by the throttle when nothing in the
        # fingerprint happens to have changed.
        self._set_state_entity(state=self.state, _store_only=True)

        # Boot-only snapshot: drop it now so a LATER call to _restore_cycle_tracking_from_entity
        # (e.g. from _handle_force_emptied, potentially hours after boot) falls back to a live
        # read instead of replaying this boot's stale snapshot - see _boot_full_state_snapshot.
        self._drop_cycle_store_boot_snapshot()

        self._seed_standby_points()

        # Listen for power changes
        self.listen_state(self._power_changed, self.power_sensor)

        # Listen for door opening AND closing
        self.listen_state(self._door_state_changed, self.door_sensor)

        # A programme or Short pick after the run has finished corrects that run's record
        if self.confirmed_programme_entity:
            for entity in (self.confirmed_programme_entity, self.short_entity):
                if entity:
                    self.listen_state(self._on_selector_changed, entity)
        self._listen_confirmer(self.confirmed_programme_entity, "dishwasher_start")

        # Listen for unavailable states
        self.listen_state(self._handle_unavailable, self.state_entity, new="unavailable")
        self.listen_state(self._handle_unavailable, self.power_sensor, new="unavailable")
        self.listen_state(self._handle_unavailable, self.power_sensor, new="unknown")

        # Listen for force-off / force-unemptied (e.g. from script or Developer Tools -> Events)
        self.listen_event(self._handle_force_off, "dishwasher_force_off")
        self.listen_event(self._handle_force_unemptied, "dishwasher_force_unemptied")
        self.listen_event(self._handle_force_emptied, "dishwasher_force_emptied")
        self.listen_event(self._on_set_cycle_owner, "dishwasher_set_owner")
        # The dashboard presses this helper: input_button.press works for every housemate, while
        # firing the event above needs an HA admin.
        self.listen_event(self._on_emptied_button, "state_changed", entity_id=self.emptied_button_entity)

        # Bootstrap evaluation
        current_power_state = self.get_state(self.power_sensor)
        if current_power_state not in ["unknown", "unavailable"]:
            try:
                current_watts = float(current_power_state or 0)
                self._power_changed(self.power_sensor, None, None, current_watts, {})
            except (ValueError, TypeError):
                self._handle_unavailable(self.power_sensor, None, None, current_power_state, {})
        elif self.state not in ("Error",):
            self._begin_power_unavailable_grace(current_power_state or "unavailable")

        # Self-heal: if we're still Running but power is 0 and we're way past expected duration,
        # confirm the finish now - through the dry-tail scheduler, so an app restart landing
        # mid-dry still announces at the machine's own end, not at init (already-elapsed tail
        # transitions immediately, matching the old behaviour for anything truly stale).
        #
        # FIX 1 (2026-08-12 review): anchor to what the restore above actually established -
        # self.expected_dur_at_start (set by _restore_cycle_tracking_from_entity and never
        # touched between there and here) and restored_detected_programme (captured right after
        # that restore, before _update_running_attributes() reclassified and overwrote
        # self.detected_programme) - rather than re-classifying from elapsed+energy here.
        # _classify_programme() is a pure function of those two numbers and can misclassify a
        # cycle sitting right on an energy-band boundary: a genuine ECO wash whose energy has
        # crept past the classifier's hardcoded 0.9 kWh ECO ceiling while still short of
        # dishwasher_programmes.yaml's real 0.95 kWh ECO rating falls into the "gentle" band
        # (149 min) instead of ECO's 234, collapsing the guard and forcing a false Unemptied up
        # to ~85 min before the wash is actually done. Power alone can never tell the difference
        # (see this file's module docstring on the ECO drying-phase tail) - only the restored
        # clock and programme can. display_prog takes the same restored value as classified when
        # one is available, instead of re-deriving it via _get_programme_for_display (which is
        # exactly the same risky live reclassification under the hood) - so the dry-tail lookup
        # below is anchored the same way as the guard duration.
        if self.state == "Running" and self.start_time and current_power_state not in ["unknown", "unavailable"]:
            try:
                watts = float(current_power_state or 0)
                if watts <= self.stop_w:
                    run_min = (self._now_utc() - self.start_time).total_seconds() / 60
                    if run_min >= self.min_cycle_minutes and run_min >= 60:  # at least 1 hour "running" with 0W
                        energy_used = self._get_energy_used()
                        if energy_used >= self.min_energy_kwh:
                            if restored_detected_programme and restored_detected_programme != "unknown":
                                classified = restored_detected_programme
                                display_prog = restored_detected_programme
                                guard_dur = (
                                    self.expected_dur_at_start
                                    if self.expected_dur_at_start is not None
                                    else self._get_guard_duration(tick_prog=restored_detected_programme)
                                )
                                # FLAW 2 (2026-09 audit): expected_dur_at_start can still be
                                # EXACTLY the 180-min UNKNOWN_FALLBACK stamped once at cycle
                                # start (before the classifier had enough runtime to leave
                                # "unknown") and never refreshed since - trusting that verbatim
                                # sentinel here would announce a real, longer programme's finish
                                # up to tens of minutes early. Detect that specific stuck-sentinel
                                # case and reclassify for the NOW-KNOWN restored programme
                                # instead; a store/entity anchor that is merely a little lower
                                # than a freshly-derived nominal (e.g. an older, still-plausible
                                # figure) is left alone - only the known-bogus placeholder is
                                # ever replaced, never any other stored value.
                                # A programme with finish_guard_learned: false always uses its nominal guard.
                                if (
                                    abs(guard_dur - DishwasherMonitor._UNKNOWN_FALLBACK["duration_min"]) < 0.5
                                    or not self._get_profile(restored_detected_programme).get("finish_guard_learned", True)
                                ):
                                    guard_dur = self._get_guard_duration(tick_prog=restored_detected_programme)
                            else:
                                classified = self._classify_programme()
                                display_prog = self._get_programme_for_display()
                                guard_dur = (
                                    self.expected_dur_at_start
                                    if self.expected_dur_at_start is not None
                                    else self._get_guard_duration(tick_prog=display_prog)
                                )
                            if run_min >= guard_dur * self.finish_guard_fraction:
                                self.log(f"Self-heal: Running with 0W for {run_min:.0f}min - confirming finish", level="INFO")
                                run_minutes, duration_source = self._correct_duration(run_min)
                                # FLAW 4 (2026-09 audit): a restart landing INSIDE the dry tail
                                # (guard already open, machine still passively drying) must not
                                # feed the elapsed tail into the learned duration -
                                # _correct_duration cannot rescue this (the tail draws no power
                                # at all past the last real heating burst, so history has nothing
                                # above the 85%-of-wall-clock floor to latch onto and falls back
                                # to the tail-inflated wall-clock run_min). Cap at guard-open - the
                                # SAME anchor the live dry-tail path already uses as its learning
                                # value (see _finish_with_dry_tail's own docstring) - so a restart
                                # mid-tail records the same duration a normal finish would have.
                                guard_open_min = guard_dur * self.finish_guard_fraction
                                if run_minutes > guard_open_min:
                                    run_minutes = guard_open_min
                                    duration_source = duration_source or "guard_open_capped"
                                idle_min = run_min - run_minutes if duration_source and run_min > run_minutes else None
                                # boot_self_heal=True routes the immediate-finish branch through the
                                # 3-way announce gate (door-edge / late-push / fresh). A restored
                                # Running cycle emptied during the outage must not Sonos-blast an
                                # already-empty machine; the dry-tail DEFERRAL branch (machine still
                                # drying) is unaffected and still announces at the real end.
                                self._finish_with_dry_tail(
                                    classified=classified,
                                    display_prog=display_prog,
                                    guard_dur=guard_dur,
                                    run_minutes=run_minutes,
                                    duration_source=duration_source,
                                    idle_min=idle_min,
                                    energy_used=energy_used,
                                    end_reason="low_power_detected",
                                    boot_self_heal=True,
                                )
            except Exception as e:
                self.log(f"Self-heal check failed: {e}", level="DEBUG")

        # Self-heal: Paused with door closed and low power (common after Miele door-pause during drying)
        if self.state == "Paused" and self.start_time and current_power_state not in ["unknown", "unavailable"]:
            try:
                watts = float(current_power_state or 0)
                door = self.get_state(self.door_sensor)
                if door == "off" and watts <= self.stop_w:
                    self.log("Self-heal: Paused, door closed, low power - scheduling pause-finish check", level="INFO")
                    self._schedule_pause_finish_check()
            except Exception as e:
                self.log(f"Paused self-heal check failed: {e}", level="DEBUG")

        self.log(f"DishwasherMonitor (Miele G5050 VI Active) initialized - state: {self.state}", level="INFO")

    def _now_utc(self):
        return datetime.fromtimestamp(time.time(), timezone.utc)

    def _restore_remaining_seconds(self, total_seconds, since, floor_s=60):
        """Seconds left until total_seconds have elapsed since `since` (UTC), floored at
        floor_s so a restore never arms a timer with ~0 delay (or a negative one, if the
        period already ran out while AppDaemon was down). Mirrors dryer_monitor.py's helper
        of the same name."""
        elapsed = (self._now_utc() - since).total_seconds()
        return max(floor_s, int(total_seconds - elapsed))

    # _boot_full_state_snapshot / _boot_store_snapshot are inherited from
    # CyclePersistenceMixin - see cycle_persistence.py. (_handle_force_emptied below still
    # calls _boot_full_state_snapshot() well after boot, once the snapshot has been dropped -
    # it correctly falls back to a live read, per that method's own docstring.)

    def _restore_cycle_tracking_from_entity(self, use_store=True):
        """Restore start_time / energy_start / etc. from persisted sensor attributes (Running
        or Paused). Entity attributes win when present (AD-only-reload path, unchanged); the
        on-disk store (cycle_store.py) fills anything the entity does not have - which, after
        a HA-restart erasure, is everything, and for several fields (detected_short,
        detected_quick_short, max_power_w, door_opened_during_cycle, last_door_closed_at,
        strict_start_until_door_or_sustain, last_high_power_time, notification_sent) is always
        true, since those are never published to the entity at all. Also called, later, from
        _handle_force_emptied at runtime - see _boot_full_state_snapshot for why that still
        gets a live read rather than a stale boot snapshot.

        use_store=False (FLAW 1, 2026-09 audit) treats the on-disk store as absent: the one
        boot-time caller that needs this is initialize()'s post-history-resume dispatch, when
        the store's own Running/Paused candidate was just rejected as stale/future-dated - its
        raw payload must not be applied anyway just because a DIFFERENT signal (history) landed
        on the same state name. Every other caller (the normal boot path, and the later runtime
        call from _handle_force_emptied) keeps the default and is unaffected."""
        try:
            full = self._boot_full_state_snapshot()
            attrs = (full.get("attributes") or {}) if isinstance(full, dict) else {}
            store = self._boot_store_snapshot() if use_store else {}

            start_str = attrs.get("cycle_start_time") or store.get("cycle_start_time")
            if start_str:
                self.start_time = parse_utc(start_str)
            energy_at_start = attrs.get("energy_at_start")
            if energy_at_start is None:
                energy_at_start = store.get("energy_at_start")
            if self.start_time and energy_at_start is not None:
                self.energy_start = float(energy_at_start)
            elif self.start_time:
                try:
                    cur = self.get_state(self.energy_sensor)
                    used = attrs.get("energy_used")
                    if cur is not None and used is not None:
                        self.energy_start = float(cur) - float(used)
                except (TypeError, ValueError):
                    pass
            self.pause_from_low_power = bool(attrs.get("pause_from_low_power", store.get("pause_from_low_power")))

            prog = attrs.get("detected_programme") or store.get("detected_programme")
            if prog:
                self.detected_programme = prog
            dur = store.get("expected_dur_at_start")
            if dur is None:
                dur = attrs.get("programme_duration_min")  # display duration - proxy fallback
            if dur is not None:
                try:
                    self.expected_dur_at_start = float(dur)
                except (ValueError, TypeError):
                    pass
            if self.expected_dur_at_start is None and self.start_time:
                guard_prog = self.detected_programme if self.detected_programme != "unknown" else None
                self.expected_dur_at_start = self._get_guard_duration(tick_prog=guard_prog)

            # Store-only fields below - never published to the entity, so a HA-restart
            # erasure has no other source for them at all.
            if "detected_short" in store:
                self.detected_short = bool(store.get("detected_short"))
            if "detected_quick_short" in store:
                self.detected_quick_short = bool(store.get("detected_quick_short"))
            self.quick_shape_seen = bool(store.get("quick_shape_seen"))
            max_power_w = store.get("max_power_w")
            if max_power_w is not None:
                try:
                    self.max_power_w = float(max_power_w)
                except (ValueError, TypeError):
                    pass
            if "door_opened_during_cycle" in store:
                self.door_opened_during_cycle = bool(store.get("door_opened_during_cycle"))
            last_door_closed_at = store.get("last_door_closed_at")
            if last_door_closed_at:
                self.last_door_closed_at = parse_utc(last_door_closed_at)
            if "strict_start_until_door_or_sustain" in store:
                self._strict_start_until_door_or_sustain = bool(store.get("strict_start_until_door_or_sustain"))
            last_high_power_time = store.get("last_high_power_time")
            if last_high_power_time:
                self._last_high_power_time = parse_utc(last_high_power_time)
            if "notification_sent" in store:
                self.notification_sent = bool(store.get("notification_sent"))
            # Re-arm the running watchdog from the time remaining rather than a fresh full
            # period - this was silently missing across every restart before this fix (the
            # dispatch in initialize() only ever re-armed poll_timer/classify_timer). Without
            # it, a restored Running/Paused wash had a start_time but no timer-driven exit at
            # all until the next live _power_changed happened to re-arm one itself. Gated on
            # self.state too (FIX 6, 2026-08-12 review), not just self.start_time: this method
            # is also called at runtime from _handle_force_emptied while Unemptied (to backfill
            # duration/energy for the feedback record), and re-arming a Running-only watchdog
            # while genuinely Unemptied would just be a stray timer left ticking for no purpose
            # (harmless in itself - _running_watchdog_timeout checks state == "Running" before
            # doing anything - but pointless).
            if self.start_time and self.state in ("Running", "Paused"):
                self._safe_cancel_timer(self.running_watchdog_timer)
                remaining = self._restore_remaining_seconds(
                    int(self.max_running_hours * 3600), self.start_time, floor_s=60
                )
                self.running_watchdog_timer = self.run_in(self._running_watchdog_timeout, remaining)
        except Exception as e:
            self.log(f"Could not restore cycle tracking: {e}", level="DEBUG")

    # ------------------------------------------------------------------
    # Restart-safe cycle reconstruction (2026-08-12 incident)
    # ------------------------------------------------------------------
    def _energy_history_around(self, window_start, now, at_time):
        """(energy_at, delta) from the energy sensor's recorder history: the cumulative
        reading at/just before at_time (fallback: first reading within 10 min after it),
        and the rise from there to the last reading in the window. (None, None) when the
        history is unusable."""
        try:
            hist = self.get_history(entity_id=self.energy_sensor, start_time=window_start, end_time=now)
        except Exception as e:
            self.log(f"History resume: could not read energy history: {e}", level="DEBUG")
            return (None, None)
        pts = whist.parse_power_points(self._flatten_history(hist, self.energy_sensor))
        if len(pts) < 2:
            return (None, None)
        pts.sort(key=lambda x: x[0])
        before = [e for t, e in pts if t <= at_time]
        if before:
            e_at = before[-1]
        else:
            soon = [e for t, e in pts if t <= at_time + timedelta(minutes=10)]
            e_at = soon[0] if soon else None
        if e_at is None:
            return (None, None)
        return (e_at, pts[-1][1] - e_at)

    def _maybe_resume_cycle_from_history(self) -> bool:
        """Rebuild a wiped-out Running state from the plug's recorded history.

        HA restarts erase set_state entities, and this app used to restore by looking at
        instantaneous power only. The G5050's ECO ends with a PASSIVE AutoOpen drying phase
        that draws 0.0 W for over an hour while the machine's display still counts down -
        so a restart in that window concluded "nothing running" and the cycle ended
        silently in Off (2026-08-12: three HA restarts 13:19-14:37 lost the 11:38 ECO).

        Truth comes from the recorder, never from the entity: query the last
        restore_history_window_hours of power (and energy) history; a genuine cycle
        signature is heater bursts (>1 kW) or >= min_energy_kwh of energy over the
        activity cluster. The cycle start is the FIRST SAMPLE of that cluster - never the
        entity's last_changed, which right after a wipe is merely the restart re-creating
        the entity (the washer's 13:24 mis-anchor from today: a real 11:41 start was
        "corrected" to the 13:24 restart moment).

        The app has no persistent record after a wipe, so "was the cycle already
        concluded?" is decided from the history shape alone: resume only while the finish
        decision (duration guards + dry tail + a grace) could still be pending. Beyond
        that point someone may already have emptied the machine unseen, and a false
        Unemptied card is worse than staying Off.

        Returns True when state was switched to Running (cycle tracking seeded from history).
        """
        if self.get_state(self.state_entity) != "Off":
            return False
        helper = getattr(self, "_ui_helper_at_init", None)
        if helper in ("Off", "Unemptied", "Emptied", "Error"):
            # The input_select mirror survives HA restarts (captured in initialize BEFORE our
            # own Off publish syncs into it). A definitive post-cycle state there means a live
            # app already concluded (or never started) this cycle - the wiped sensor's Off is
            # then information, not artifact, and resuming would risk re-announcing a wash
            # somebody already emptied. Today's incident had the mirror still saying
            # "Running": exactly the case this method exists for.
            return False
        now = self._now_utc()
        window_start = now - timedelta(hours=self.restore_history_window_hours)
        try:
            hist = self.get_history(entity_id=self.power_sensor, start_time=window_start, end_time=now)
        except Exception as e:
            self.log(f"History resume: could not read power history: {e}", level="WARNING")
            return False
        points = whist.parse_power_points(self._flatten_history(hist, self.power_sensor))
        if len(points) < 3:
            return False
        points.sort(key=lambda x: x[0])

        inferred_start = wpow.find_first_sustained_high(points, self.start_w, 300, 2)
        if inferred_start is None:
            return False
        # A cluster already active at the window edge belongs to a cycle older than the
        # window: its true start is unknowable from this query and its guards+tail are long
        # past anyway. Require the recorder to have seen the machine idle before the start.
        if not any(t < inferred_start and w < self.start_w for t, w in points):
            self.log("History resume: activity truncated by window edge - not resuming", level="DEBUG")
            return False

        active_ts = [t for t, w in points if w > self.stop_w]
        last_activity = max(active_ts) if active_ts else inferred_start
        bursts, max_w = wpow.count_heating_bursts(points)
        energy_at_start, energy_delta = self._energy_history_around(window_start, now, inferred_start)
        if bursts < self.restore_min_heater_bursts and (energy_delta is None or energy_delta < self.min_energy_kwh):
            self.log(
                f"History resume: activity since {self._format_local(inferred_start)} lacks a cycle signature "
                f"({bursts} heater bursts < {self.restore_min_heater_bursts}, "
                f"energy {energy_delta if energy_delta is not None else 0:.2f} kWh < {self.min_energy_kwh}) - not resuming",
                level="DEBUG",
            )
            return False

        # Seed cycle tracking from history so the real classifier and guards can run.
        self.start_time = inferred_start
        self.energy_start = energy_at_start
        self.max_power_w = float(max_w or 0.0)
        high_ts = [t for t, w in points if w >= 50]
        self._last_high_power_time = max(high_ts) if high_ts else last_activity

        classified = self._classify_programme()
        display_prog = self._get_programme_for_display()
        guard_dur = self._get_guard_duration(tick_prog=display_prog)
        tail_min = self._get_dry_tail_minutes(display_prog)
        guard_open = inferred_start + timedelta(minutes=float(guard_dur) * self.finish_guard_fraction)
        anchor = max(guard_open, last_activity)
        conclude_deadline = anchor + timedelta(minutes=tail_min + self.restore_conclude_grace_minutes)
        if now > conclude_deadline:
            self.log(
                f"History resume: cycle (start {self._format_local(inferred_start)}, last activity "
                f"{self._format_local(last_activity)}) is past guards+dry+grace "
                f"({self._format_local(conclude_deadline)}) - treating as concluded, staying Off",
                level="INFO",
            )
            self.start_time = None
            self.energy_start = None
            self.max_power_w = 0.0
            self._last_high_power_time = None
            self.detected_short = False
            self.detected_quick_short = False
            self.quick_shape_seen = False
            return False

        self.state = "Running"
        self._start_cycle_owner()
        self.detected_programme = display_prog
        self.expected_dur_at_start = guard_dur
        self.notification_sent = False
        self.door_opened_during_cycle = False
        self._strict_start_until_door_or_sustain = False
        self._sustain_start_begin = None
        attrs = {
            "cycle_start_time": self._format_utc(inferred_start),
            "started_at_display": self._format_local(inferred_start),
            "detected_programme": display_prog,
            "restored_from": "power_history",
        }
        if self.energy_start is not None:
            attrs["energy_at_start"] = self.energy_start
        self._set_state_entity(state="Running", attributes=attrs, replace=True)
        # Watchdog counts from the inferred start, not from init - a resumed 3h-old cycle
        # must not get a fresh full budget. last_state_change stays untouched so the finish
        # transition that may be due within minutes is not refused by the cooling period.
        elapsed_s = (now - inferred_start).total_seconds()
        self._safe_cancel_timer(self.running_watchdog_timer)
        self.running_watchdog_timer = self.run_in(
            self._running_watchdog_timeout,
            max(60, int(self.max_running_hours * 3600 - elapsed_s)),
        )
        self.log(
            f"Restart-safe resume: power history shows a cycle started {self._format_local(inferred_start)} "
            f"({bursts} heater bursts, {energy_delta if energy_delta is not None else 0:.2f} kWh, "
            f"last activity {self._format_local(last_activity)}); instantaneous power is quiet "
            f"(passive dry phase, not idle) - resuming Running from history",
            level="INFO",
        )
        return True

    # ------------------------------------------------------------------
    # Dry tail: "finished" means the MACHINE is finished (2026-08-12)
    # ------------------------------------------------------------------
    def _get_dry_tail_minutes(self, prog) -> float:
        """Per-programme passive-dry tail from dishwasher_programmes.yaml.

        The duration guards open at ~92-95% of the LEARNED duration - for ECO that is
        mid-dry, ~30-40 min before the machine's own countdown reaches zero, every run.
        Explicit short=Yes uses dry_tail_short_minutes (unmeasured, default 0) - the same
        explicit-Yes-only rule _get_guard_duration applies, never the classifier's
        detected_short."""
        profile = self._get_profile(prog)
        if prog in ("eco", "quick") and self.short_entity and self.get_state(self.short_entity) == "Yes":
            return float(profile.get("dry_tail_short_minutes", 0) or 0)
        return float(profile.get("dry_tail_minutes", 0) or 0)

    def _dry_tail_target(self, display_prog, guard_dur):
        """When Unemptied should actually land: the machine's own programme end, modelled as
        max(guard-open moment, last main activity) + dry_tail. The anchor is derived from
        start_time and the power record - never from evaluation time - so a late evaluation
        (app restart after the machine already finished) sees an already-elapsed tail and
        transitions immediately. None when the programme has no measured tail."""
        tail_min = self._get_dry_tail_minutes(display_prog)
        if tail_min <= 0 or not self.start_time:
            return None
        anchor = self.start_time + timedelta(minutes=float(guard_dur) * self.finish_guard_fraction)
        if self._last_high_power_time and self._last_high_power_time > anchor:
            anchor = self._last_high_power_time
        return anchor + timedelta(minutes=tail_min)

    def _boot_finish_end_estimate(self, guard_dur, target):
        """The machine's own programme end for a boot-self-heal finish, feeding the announce
        staleness gate. When the programme has a measured dry tail the deferral logic has
        already handed us its target (max(guard-open, last high-power) + tail); reuse it. For a
        zero-tail programme (target is None) the end is that same anchor with no tail - the last
        high-power activity, or guard-open - NEVER the raw 0W idle stretch after it (0W is not a
        finish for this machine). Falls back to now when no clock is recoverable, so the gate
        fails toward 'fresh' (announcing), never toward silence."""
        if target is not None:
            return target
        anchor = None
        if self.start_time:
            anchor = self.start_time + timedelta(minutes=float(guard_dur) * self.finish_guard_fraction)
        if self._last_high_power_time and (anchor is None or self._last_high_power_time > anchor):
            anchor = self._last_high_power_time
        return anchor or self._now_utc()

    def _door_open_edge_since(self, since_dt) -> bool:
        """True if the recorder shows the door open at any moment strictly after since_dt.

        Boot self-heal support (see _finish_with_dry_tail): the recorder, not get_state, is the
        arbiter - a live read only shows the CURRENT contact position, not whether the door was
        opened and closed again (emptied) somewhere in the downtime window. Standard dishwasher
        door contact (binary_sensor.dishwasher_door_contact, see dishwasher.yaml): 'on'/'open' =
        door open; this contact has only ever been wired one way, so there is no inversion knob.
        Entries with a missing/unknown/unavailable state are skipped; any history failure
        (including since_dt itself missing) returns False, never raises - a broken recorder must
        fail OPEN to the normal announcement, never SUPPRESS it by accident."""
        if not self.door_sensor or since_dt is None:
            return False
        try:
            hist = self.get_history(
                entity_id=self.door_sensor, start_time=since_dt, end_time=self._now_utc(),
            )
            for entry in self._flatten_history(hist, self.door_sensor):
                state = entry.get("state")
                if state in (None, "unknown", "unavailable"):
                    continue
                t = _parse_utc(entry.get("last_changed") or entry.get("last_updated"))
                if t is None or t <= since_dt:
                    continue
                if state in ("on", "open"):
                    return True
            return False
        except Exception as e:
            self.log(f"Door-open history check failed: {e}", level="DEBUG")
            return False

    def _unemptied_door_edge_seen(self):
        since = self.state_since
        if self.door_handled_until and (since is None or self.door_handled_until > since):
            since = self.door_handled_until
        return self._door_open_edge_since(since)

    def _finish_with_dry_tail(
        self,
        *,
        classified,
        display_prog,
        guard_dur,
        run_minutes,
        duration_source,
        idle_min,
        energy_used,
        end_reason,
        boot_self_heal=False,
        end_blip=False,
    ):
        """Finish conditions (guards + energy idle) are met: either transition now (no tail /
        tail already elapsed) or defer Unemptied + announcement to the machine's own end.

        boot_self_heal: when True the caller is the init-time self-heal (a restored Running
        cycle found already finished), so the IMMEDIATE-transition branch runs the 3-way
        announce gate (see below) before announcing. The DEFERRED branch (machine still drying)
        is identical either way - it announces at the real end, never from a boot hypothesis.

        end_blip: the programme-end blip has been seen and followed by stop_for seconds of quiet
        (see _power_changed), so the finish lands now instead of at the tail target. The caller
        evaluated run_minutes / duration_source / energy_used at this moment rather than taking
        them from the guard-time stash: that is the value the learned-duration series records
        for a blip cycle, and the guard-time value would lower every learned average and with
        it the next guard.

        run_minutes / duration_source / energy_used were computed by the caller at guard
        time and are stashed as-is: the feedback record and the learned-duration series must
        record the SAME run_minutes they do today, never silently absorb the tail (a learned
        average that grew by the tail would push next run's guard later, which would push the
        tail later - a ratchet)."""
        target = self._dry_tail_target(display_prog, guard_dur)
        now = self._now_utc()
        if end_blip:
            ahead_min = max(0.0, (target - now).total_seconds() / 60) if target is not None else 0.0
            self.log(
                f"End blip: {self.stop_for}s quiet after the machine's end blip - finishing "
                f"{ahead_min:.0f} min ahead of the dry-tail target",
                level="INFO",
            )
        if target is None or target <= now or end_blip:
            # Zero-tail programme (unchanged behaviour), the tail already elapsed at guard
            # time (late evaluation, e.g. restart after the machine's own end), or the
            # machine's end blip cut the tail short.
            #
            # FIX (2026-08-20): from the boot self-heal this immediate branch used to always
            # fire the full Sonos announcement (skip_announce=False), gated only by
            # notification_sent restored from the store - which is False precisely when the
            # machine finished AND was emptied during an outage that also outlasted the last
            # store write, so an already-empty dishwasher would still blast "ready to empty" at
            # boot, possibly hours late. Estimate the machine's REAL end (last high-power + this
            # programme's dry tail - never raw 0W idleness, per the house rule that 0W is not a
            # finish for this machine), check for a door-open edge since then (emptied during
            # the outage -> converge silently to Emptied), else gate on staleness (past
            # announce_freshness_minutes -> quiet mobile push instead of a Sonos blast; within
            # it -> announce exactly as before). Any history failure fails OPEN (door_edge False)
            # to announcing, never to silence. Live callers (boot_self_heal=False) are unchanged.
            if boot_self_heal:
                end_estimate = self._boot_finish_end_estimate(guard_dur, target)
                door_edge = self._door_open_edge_since(end_estimate)
                latency_min = (now - end_estimate).total_seconds() / 60
                if door_edge:
                    gate, skip_announce = "door-edge", True
                elif latency_min > self.announce_freshness_minutes:
                    gate, skip_announce = "late-push", True
                else:
                    gate, skip_announce = "fresh-announce", False
                self.log(
                    f"Boot self-heal announce gate: {gate} (end_estimate="
                    f"{self._format_utc(end_estimate)}, door_edge={door_edge}, "
                    f"latency={latency_min:.0f}min, freshness_threshold="
                    f"{self.announce_freshness_minutes:.0f}min)",
                    level="INFO",
                )
            else:
                gate, skip_announce = None, False
            self._transition_to_unemptied(skip_announce=skip_announce, run_minutes=run_minutes, energy_used=energy_used)
            if self.get_state(self.state_entity) != "Unemptied":
                # Cooling period (or similar) refused the transition; the 60s poll retries
                # the whole finish evaluation - do not save feedback for a state that never
                # landed, or the retry would duplicate the record.
                self.log("Finish transition refused (cooling?) - poll will retry", level="DEBUG")
                return
            confirmed, is_human = self._get_confirmed_from_selector(classified)
            self._save_cycle_feedback(
                predicted=classified,
                confirmed=confirmed,
                duration_min=run_minutes,
                energy_kwh=energy_used,
                max_power_w=self.max_power_w or 0,
                programme_confirmed_by_human=is_human,
                duration_source=duration_source,
                end_reason=end_reason,
                idle_min=idle_min,
            )
            if gate == "door-edge":
                # Already emptied during the outage - move straight to Emptied (no reminder).
                self._transition_to_emptied("Door opened during the outage - already emptied", observed=False)
            elif gate == "late-push":
                self._push_mobile(
                    f"Dishwasher finished about {latency_min:.0f} min ago (late detection) - "
                    f"ready to empty.",
                    link=f"/dashboard-rooftop/home#now=dish-{int(self._now_utc().timestamp())}",
                    target=self._cycle_owner_notification_target(self.notify_target),
                )
                self.notification_sent = True
            return
        self._dry_tail_pending = {
            "target": target,
            "classified": classified,
            "programme": display_prog,
            "run_minutes": run_minutes,
            "duration_source": duration_source,
            "idle_min": idle_min,
            "energy_used": energy_used,
            "end_reason": end_reason,
            "end_blip": bool(self._get_profile(display_prog).get("end_blip")),
        }
        delay_s = max(1, int(round((target - now).total_seconds())))
        self._safe_cancel_timer(self.dry_tail_timer)
        self.dry_tail_timer = self.run_in(self._dry_tail_elapsed, delay_s)
        self.log(
            f"Finish guards met at {run_minutes:.0f}min, but {display_prog} dries passively past the guard - "
            f"holding Running until {self._format_local(target)} (machine's own end); "
            f"the announcement moves with the transition",
            level="INFO",
        )

    def _dry_tail_elapsed(self, kwargs):
        """The machine's own programme end has been reached: publish Unemptied and announce."""
        self.dry_tail_timer = None
        pending = self._dry_tail_pending
        self._dry_tail_pending = None
        if pending is None:
            return
        if self.get_state(self.state_entity) != "Running":
            # A door event or force path resolved the cycle during the tail; its own
            # transition already superseded this one.
            self.log("Dry tail elapsed but state moved on - skipping", level="DEBUG")
            return
        watts = self._get_current_power()
        if watts > self.stop_w:
            # Power recovery normally cancels the pending tail; this is the belt to that
            # suspender (e.g. a reading raced the timer).
            self.log(
                f"Dry tail elapsed but power is {watts:.1f}W - cycle still active, not finishing",
                level="WARNING",
            )
            return
        self.log("Dry tail elapsed - machine's own programme end reached", level="INFO")
        self._transition_to_unemptied(
            skip_announce=False,
            run_minutes=pending["run_minutes"],
            energy_used=pending["energy_used"],
        )
        if self.get_state(self.state_entity) != "Unemptied":
            self.log("Dry-tail transition refused (cooling?) - poll will retry the finish", level="DEBUG")
            return
        # Selector is read at transition time on purpose: the 30+ min tail is exactly when
        # a human plausibly confirms the programme on the card.
        confirmed, is_human = self._get_confirmed_from_selector(pending["classified"])
        self._save_cycle_feedback(
            predicted=pending["classified"],
            confirmed=confirmed,
            duration_min=pending["run_minutes"],  # guard-time value; the tail is NOT learned
            energy_kwh=pending["energy_used"],
            max_power_w=self.max_power_w or 0,
            programme_confirmed_by_human=is_human,
            duration_source=pending["duration_source"],
            end_reason=pending["end_reason"],
            idle_min=pending["idle_min"],
        )

    def _cancel_dry_tail(self, reason, level="INFO"):
        """Drop a pending dry-tail transition (power returned, door event took over, reset)."""
        had_any = getattr(self, "dry_tail_timer", None) is not None or getattr(self, "_dry_tail_pending", None) is not None
        self._safe_cancel_timer(getattr(self, "dry_tail_timer", None))
        self.dry_tail_timer = None
        self._dry_tail_pending = None
        if had_any:
            self.log(f"Dry tail cancelled: {reason}", level=level)

    def _local_tz(self):
        return getattr(self, "_local_tz_obj", None) or timezone.utc

    def _format_local(self, dt):
        if dt is None:
            return ""
        tz = self._local_tz()
        return dt.astimezone(tz).isoformat(timespec="seconds")

    def _format_utc(self, dt):
        if dt is None:
            return ""
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    # Fallback when classifier returns "unknown" or programme not in config (not a selectable programme)
    _UNKNOWN_FALLBACK = {"label": "—", "duration_min": 180, "max_energy_kwh": 2.0}

    def _get_profile(self, programme: str):
        """Return profile dict for programme. Uses fallback when programme unknown or missing."""
        return DishwasherMonitor.PROGRAMME_PROFILES.get(programme, DishwasherMonitor._UNKNOWN_FALLBACK)

    def _load_programme_profiles(self):
        """Load programme profiles from dishwasher_programmes.yaml."""
        prog_file = self.args.get("programmes_file") or os.path.join(
            os.path.dirname(__file__), "dishwasher_programmes.yaml"
        )
        # FLAW 5 (2026-09 audit): kept drifted from dishwasher_programmes.yaml (eco 227/0.94 vs
        # the real 234/0.95, auto 160 vs the real 108, quick's 1.55 vs the real 1.2, and no
        # dry_tail_minutes at all - silently 0/unmeasured instead of eco's real 35) - mirrored
        # here exactly so a missing/corrupt YAML falls back to the SAME numbers the checked-in
        # file actually has, not a stale guess from whenever these were last hand-copied.
        defaults = {
            "quick": {
                "label": "QuickPowerWash", "duration_min": 80, "duration_short_min": 14,
                "max_energy_kwh": 1.2, "dry_tail_minutes": 18, "end_blip": True,
                "finish_guard_learned": False,
            },
            "gentle": {
                "label": "Gentle", "duration_min": 149, "max_energy_kwh": 1.1,
                "dry_tail_minutes": 20, "end_blip": True, "finish_guard_learned": False,
            },
            "eco": {
                "label": "ECO", "duration_min": 234, "duration_short_min": 74,
                "max_energy_kwh": 0.95, "dry_tail_minutes": 35, "dry_tail_short_minutes": 0,
                "end_blip": True,
            },
            "auto": {"label": "Auto", "duration_min": 108, "max_energy_kwh": 1.45, "dry_tail_minutes": 0},
            "intensive": {
                "label": "Intensive", "duration_min": 180, "max_energy_kwh": 1.2,
                "dry_tail_minutes": 20, "end_blip": True, "finish_guard_learned": False,
            },
        }
        try:
            with open(prog_file, "r") as f:
                data = yaml.safe_load(f) or {}
            profiles = data.get("programmes", {})
            if profiles:
                merged = {**defaults}
                for key, val in profiles.items():
                    if isinstance(val, dict):
                        merged[key] = {**merged.get(key, {}), **val}
                DishwasherMonitor.PROGRAMME_PROFILES = merged
                self.log(f"Loaded {len(profiles)} programme profiles from {prog_file}", level="INFO")
            else:
                DishwasherMonitor.PROGRAMME_PROFILES = defaults
        except FileNotFoundError:
            DishwasherMonitor.PROGRAMME_PROFILES = defaults
            self.log(f"Programme file {prog_file} not found - using defaults", level="WARNING")
        except Exception as exc:
            DishwasherMonitor.PROGRAMME_PROFILES = defaults
            self.log(f"Failed to load {prog_file}: {exc} - using defaults", level="ERROR")

    def _learn_key(self, confirmed: str, short) -> str:
        """Learned-duration series key for a confirmed programme + its short flag.

        FLAW 7 (2026-09 audit): _save_cycle_feedback used to credit
        _learned_durations[confirmed] directly while this method (and only this method) applied
        the eco_short/quick_short split - so the in-memory key right after a save and the key
        the SAME record keyed to after a reload could diverge. One derivation, used by every
        site that reads or writes _learned_durations (here, _save_cycle_feedback, and
        _remove_last_cycle_feedback), so they can never disagree again."""
        if confirmed == "eco" and short:
            return "eco_short"
        if confirmed == "quick" and short:
            return "quick_short"
        return confirmed

    def _load_and_apply_feedback(self):
        """Load dishwasher_feedback.json and apply learned programme data. Only confirmed cycles."""
        self._learned_durations = {}
        if not os.path.exists(self.feedback_file):
            return
        try:
            with open(self.feedback_file, "r") as f:
                data = __import__("json").load(f)
        except Exception as e:
            self.log(f"Could not load feedback {self.feedback_file}: {e}", level="WARNING")
            return
        cycles = data.get("cycles") or []
        for c in cycles:
            if not c.get("programme_confirmed_by_human", c.get("programme_user_confirmed", False)):
                continue
            prog = c.get("confirmed", "")
            if not prog or prog == "unknown":
                continue
            dur = c.get("duration_min")
            if dur is None or dur <= 0:
                continue
            # ECO with short=Yes learns as eco_short; QuickPowerWash with short=Yes learns as quick_short
            key = self._learn_key(prog, c.get("short"))
            prev = self._learned_durations.get(key, {"n": 0, "avg": float(dur)})
            n_new = prev["n"] + 1
            avg_new = (prev["avg"] * prev["n"] + float(dur)) / n_new
            self._learned_durations[key] = {"n": n_new, "avg": avg_new}
        if self._learned_durations:
            self.log(f"Loaded learned durations for {list(self._learned_durations.keys())}", level="INFO")

    def _in_eco_drying_phase(self, run_min: float) -> bool:
        """True if we're likely in ECO's long 0–3 W drying phase (run > 100 min, power low or long time since last high)."""
        if run_min <= 100:
            return False  # ECO short is 74 min; past 100 min we're in a long programme
        current_w = self._get_current_power()
        if current_w > 20:
            return False  # Still in wash/heating
        if self._last_high_power_time:
            mins_since_high = (self._now_utc() - self._last_high_power_time).total_seconds() / 60
            if mins_since_high >= 45:
                return True  # Long low-power stretch after heating = drying phase
        return run_min > 120 and current_w <= 20  # Past 2 h with low power

    QUICK_SHAPE_MINUTES = 45
    QUICK_SHAPE_KWH = 0.5
    quick_shape_seen = False

    def _classify_programme(self):
        """Classify programme from energy + runtime. ECO has short toggle (set in self.detected_short).
        Uses drying-phase pattern (long 0–3 W after heating) to prefer ECO full over ECO short when appropriate."""
        if not self.start_time:
            self.detected_short = False
            self.detected_quick_short = False
            return "unknown"
        run_min = (self._now_utc() - self.start_time).total_seconds() / 60
        energy = self._get_energy_used()
        if run_min < 10:
            self.detected_short = False
            self.detected_quick_short = False
            return "unknown"
        in_drying = self._in_eco_drying_phase(run_min)

        # FLAW 5 (2026-09 audit): these bands used to be hardcoded literals (0.9 / 1.2 / 1.4)
        # that had drifted from dishwasher_programmes.yaml's real max_energy_kwh ratings - eco's
        # real ceiling is 0.95, not 0.9, so a genuine ECO wash whose energy crept past 0.9
        # misclassified as "gentle" (149 min guard vs ECO's 234), and anything above the 1.4
        # catch-all was force-classified "quick" (58 min guard) even when it was really an Auto
        # cycle (real ceiling 1.45, 108 min) - auto/intensive were unreachable by energy alone.
        # Derived from PROGRAMME_PROFILES now, preserving the existing band STRUCTURE (rinse /
        # eco / gentle / runtime-disambiguated-ambiguous / quick-catchall) exactly - only the
        # boundary values move to match whatever is actually loaded (YAML or its defaults
        # fallback, now also mirrored to the YAML - see _load_programme_profiles). Reads
        # PROGRAMME_PROFILES directly (never via _get_profile, whose _UNKNOWN_FALLBACK exists
        # for a genuinely unclassifiable programme and would otherwise hand this derivation an
        # oversized 2.0 kWh ceiling for any profile set that simply omits a name entirely).
        def _rated_max_energy_kwh(name, fallback):
            profile = DishwasherMonitor.PROGRAMME_PROFILES.get(name)
            if not isinstance(profile, dict):
                return fallback
            return float(profile.get("max_energy_kwh") or fallback)

        eco_max = _rated_max_energy_kwh("eco", 0.9)
        gentle_max = _rated_max_energy_kwh("gentle", 1.2)

        # QuickPowerWash heats from its first minutes; ECO, Intensive and Gentle start with a cold
        # pre-rinse, so no other programme has drawn this much this early. Latched for the cycle:
        # later on, Quick's total energy alone overlaps Gentle and Intensive.
        if self.quick_shape_seen or (
            run_min <= self.QUICK_SHAPE_MINUTES and energy >= self.QUICK_SHAPE_KWH
        ):
            self.quick_shape_seen = True
            self.detected_short = False
            self.detected_quick_short = False
            return "quick"
        # Under 20 min and 0.2 kWh every programme looks alike; a rinse/salt cycle ends here.
        if energy < 0.2 and run_min < 20:
            self.detected_short = False
            self.detected_quick_short = False
            return "unknown"
        # ECO: 0.4 kWh up to its own rated ceiling; short = Yes when runtime suggests short run (~74 min)
        # If we're in the long drying phase (past 100 min, low power), treat as ECO full.
        if 0.4 <= energy <= eco_max:
            self.detected_quick_short = False
            if run_min < 120 and not in_drying:
                self.detected_short = True
                return "eco"
            self.detected_short = False
            return "eco"
        # Past ECO's ceiling without Quick's early heating: Gentle up to its own rating, else Intensive.
        if energy > eco_max:
            self.detected_short = False
            self.detected_quick_short = False
            return "gentle" if energy <= gentle_max else "intensive"
        # Ambiguous: use runtime; drying phase => ECO full
        self.detected_quick_short = False
        if run_min < 100 and not in_drying:
            self.detected_short = True
            return "eco"
        if run_min < 200:
            self.detected_short = False
            return "eco"
        self.detected_short = False
        return "gentle"

    def _eco_short_active(self) -> bool:
        """True when ECO should use short duration: user set short=Yes, or classifier set detected_short."""
        if self.short_entity:
            state = self.get_state(self.short_entity)
            if state == "Yes":
                return True
            if state == "No":
                return False
        return bool(self.detected_short)

    def _quick_short_active(self) -> bool:
        """True when QuickPowerWash should use short duration (rinse/salt): user set short=Yes, or classifier set detected_quick_short."""
        if self.short_entity:
            state = self.get_state(self.short_entity)
            if state == "Yes":
                return True
            if state == "No":
                return False
        return bool(self.detected_quick_short)

    def _get_programme_duration(self, prog: str, use_learned: bool = True) -> int:
        """Expected duration in minutes. ECO/quick use duration_short_min only when the user has
        explicitly set short=Yes - never from the classifier's detected_short/detected_quick_short,
        which is just a same-energy-band guess and reads as 'short' for the first ~100-120 min of
        every full cycle too. Trusting it here pinned the live estimate to the short duration (and
        estimated_remaining_min to 0) for over an hour into genuine full ECO washes. See
        _get_guard_duration for the same reasoning, already applied there."""
        profile = self._get_profile(prog)
        if prog == "eco":
            use_short = bool(self.short_entity and self.get_state(self.short_entity) == "Yes")
            manual = profile.get("duration_short_min", 74) if use_short else profile.get("duration_min", 265)
            learn_key = "eco_short" if use_short else "eco"
        elif prog == "quick":
            use_short = bool(self.short_entity and self.get_state(self.short_entity) == "Yes")
            manual = profile.get("duration_short_min", 14) if use_short else profile.get("duration_min", 80)
            learn_key = "quick_short" if use_short else "quick"
        else:
            manual = profile.get("duration_min", 180)
            learn_key = prog
        if not use_learned:
            return int(manual)
        learned = self._learned_durations.get(learn_key)
        if learned is None or learned["n"] < 1:
            return int(manual)
        n, avg = learned["n"], learned["avg"]
        if n == 1:
            return round(0.30 * avg + 0.70 * manual)
        if n == 2:
            return round(0.50 * avg + 0.50 * manual)
        alpha = min(0.9, 0.6 + (n - 3) * (0.30 / 7))
        return round(alpha * avg + (1 - alpha) * manual)

    def _programme_max_duration_minutes(self, classification=None):
        prog = classification or self._classify_programme()
        profile = self._get_profile(prog)
        return profile.get("duration_min", int(self.max_running_hours * 60))

    def _get_guard_duration(self, tick_prog=None):
        """Duration for finish guard: require run >= this before accepting 0 W as cycle finished.
        For ECO: use full duration (e.g. 227 min) unless user explicitly set short=Yes - never use classifier's
        detected_short for the guard, or we'd allow 'finished' when power drops to 0 during drying (~1h40).

        Once finish_guard_use_learned is on and the programme's learned duration has enough
        confirmed cycles (n >= finish_guard_min_learned_n), anchor the guard to that learned
        average instead of the profile's nominal figure - floored at 75% of nominal so a
        polluted/short learning history can never collapse the guard to something unsafe. The
        learn key (eco/eco_short/quick_short) always matches whichever nominal branch (short vs
        full) was just selected above - never the classifier's detected_short, for the same
        reason the nominal branch itself avoids it.
        """
        if tick_prog and tick_prog != "unknown":
            profile = self._get_profile(tick_prog)
            if tick_prog == "eco":
                # Only use short duration for guard if user explicitly chose short=Yes
                if self.short_entity and self.get_state(self.short_entity) == "Yes":
                    d = profile.get("duration_short_min", 74)
                    learn_key = "eco_short"
                else:
                    d = profile.get("duration_min", 227)
                    learn_key = "eco"
            elif tick_prog == "quick":
                if self.short_entity and self.get_state(self.short_entity) == "Yes":
                    d = profile.get("duration_short_min", 14)
                    learn_key = "quick_short"
                else:
                    d = profile.get("duration_min", 80)
                    learn_key = "quick"
            else:
                d = profile.get("duration_min", 180)
                learn_key = tick_prog
            if d:
                nominal = int(d)
                if self.finish_guard_use_learned and profile.get("finish_guard_learned", True):
                    learned = self._learned_durations.get(learn_key)
                    if learned and learned.get("n", 0) >= self.finish_guard_min_learned_n:
                        floor = 0.75 * nominal  # protect against a polluted/short learning history
                        return round(max(learned["avg"], floor))
                return nominal
        if self.expected_dur_at_start is not None:
            return self.expected_dur_at_start
        return self._programme_max_duration_minutes(classification=tick_prog)

    def _flatten_history(self, hist, entity_id=None):
        """AppDaemon get_history returns list[list[dict]]. Normalize to list[dict]."""
        if isinstance(hist, dict):
            hist = hist.get(entity_id or "", []) or hist.get("history", []) if entity_id else next(iter(hist.values()), [])
        if isinstance(hist, list) and hist and isinstance(hist[0], list):
            return hist[0]
        return hist if isinstance(hist, list) else []

    def _get_programme_duration_hint_for_history(self) -> float | None:
        """Duration hint for history correction: detected programme."""
        if self.detected_programme and self.detected_programme != "unknown":
            return float(self._get_programme_duration(self.detected_programme))
        return None

    def _estimate_cycle_end_from_history(self, expected_duration_min: float | None = None):
        """Estimate when cycle ended from HA energy history."""
        if not self.start_time or not self.energy_sensor:
            return None
        try:
            end_time = self._now_utc()
            hist = self.get_history(entity_id=self.energy_sensor, start_time=self.start_time, end_time=end_time)
            hist = self._flatten_history(hist, self.energy_sensor)
            if len(hist) < 2:
                return None
            points = []
            for entry in hist:
                try:
                    ts = entry.get("last_changed") or entry.get("last_updated")
                    if not ts:
                        continue
                    t = _parse_utc(ts)
                    if t is None:
                        continue
                    s = entry.get("state")
                    if s is None or s in ("unknown", "unavailable", ""):
                        continue
                    points.append((t, float(s)))
                except (ValueError, TypeError):
                    continue
            if len(points) < 2:
                return None
            points.sort(key=lambda x: x[0])
            run_minutes_max = (end_time - self.start_time).total_seconds() / 60
            high_end_candidates = []
            for i in range(1, len(points)):
                t1, e1 = points[i - 1]
                t2, e2 = points[i]
                delta_s = (t2 - t1).total_seconds()
                if delta_s < 10:
                    continue
                implied_w = ((e2 - e1) * 1000) / (delta_s / 3600)
                if implied_w > self.energy_active_watts:
                    high_end_candidates.append(t2)
            if not high_end_candidates:
                return None
            if expected_duration_min and expected_duration_min > 0:
                best_end, best_diff = None, float("inf")
                for t in high_end_candidates:
                    dur = (t - self.start_time).total_seconds() / 60
                    if dur < self.min_cycle_minutes or dur > run_minutes_max:
                        continue
                    diff = abs(dur - expected_duration_min)
                    if diff < best_diff:
                        best_diff, best_end = diff, t
                if best_end:
                    return best_end + timedelta(minutes=2)
            last = high_end_candidates[-1]
            return last + timedelta(minutes=2)
        except Exception as e:
            self.log(f"Could not estimate cycle end from history: {e}", level="DEBUG")
            return None

    def _correct_duration(self, run_minutes_wall: float, log_prefix: str = "") -> tuple:
        """Correct wall-clock duration using HA history. Returns (run_minutes, duration_source).
        Only applies correction when history gives a duration close to wall-clock (within 15%),
        to avoid wrongly shortening e.g. ECO ~4h to ~1.5h when energy series has sparse/coarse data."""
        run_minutes = run_minutes_wall
        duration_source = None
        hint = self._get_programme_duration_hint_for_history()
        actual_end = self._estimate_cycle_end_from_history(expected_duration_min=hint)
        if actual_end and self.start_time:
            run_minutes_actual = (actual_end - self.start_time).total_seconds() / 60
            # Require corrected duration to be at least 85% of wall-clock (avoid false shortening)
            min_acceptable = run_minutes_wall * 0.85
            if (
                run_minutes_actual >= self.min_cycle_minutes
                and run_minutes_actual <= run_minutes
                and run_minutes_actual >= min_acceptable
            ):
                delta = run_minutes - run_minutes_actual
                if delta > 1.0:
                    self.log(f"{log_prefix}Using HA history: {run_minutes_actual:.1f} min (detection was {delta:.0f} min late)", level="INFO")
                run_minutes = run_minutes_actual
                duration_source = "history_corrected"
            elif run_minutes_actual < min_acceptable and run_minutes_actual >= self.min_cycle_minutes:
                self.log(
                    f"{log_prefix}History correction ignored: {run_minutes_actual:.0f} min << wall {run_minutes_wall:.0f} min (would wrongly shorten run)",
                    level="DEBUG",
                )
        return (run_minutes, duration_source)

    # UI label -> programme key. ECO is one programme; short is separate (input_select.dishwasher_short Yes/No).
    _SELECTOR_LABEL_TO_KEY = {
        "QuickPowerWash": "quick", "Gentle": "gentle", "ECO": "eco", "Auto": "auto",
        "Intensive": "intensive",
    }

    def _get_confirmed_from_selector(self, predicted: str) -> tuple:
        """Return (confirmed_programme_key, programme_confirmed_by_human) from selector if configured."""
        if not self.confirmed_programme_entity:
            return (predicted, False)
        state = self.get_state(self.confirmed_programme_entity)
        # "—" / "Not set" = unconfirmed; "Auto" = actual Auto programme (not the same)
        if state is None or state in ("", "—", "Not set", "Auto (unconfirmed)", "unknown"):
            return (predicted, False)
        key = self._SELECTOR_LABEL_TO_KEY.get(state)
        if key is None:
            return (predicted, False)
        return (key, True)

    RECENT_RUN_HOURS = 12
    FINISH_MATCH_MINUTES = 5

    def _short_flag(self, key, state):
        """Whether the run was short, for a programme that has the option: the Short selector's word, else
        the classifier's guess, as _eco_short_active and _quick_short_active read them. None for any
        other programme."""
        if key not in ("eco", "quick"):
            return None
        if state == "Yes":
            return True
        if state == "No":
            return False
        return bool(self.detected_short if key == "eco" else self.detected_quick_short)

    def _not_the_run_that_finished(self, record):
        """Why `record` is not the run the dishwasher, now waiting to be emptied, has just finished; None
        when it is: the record was saved as the monitor entered that state (state_since, which a forced
        Unemptied stamps with no record of its own), and the run is at most RECENT_RUN_HOURS old."""
        if record is None:
            return "no run on record"
        saved = self._parse_record_ts(record.get("ts"))
        if saved is None or self.state_since is None:
            return "the last record has no time to match"
        if abs(saved - self.state_since) > timedelta(minutes=self.FINISH_MATCH_MINUTES):
            return "the last record is not of the run that just finished"
        if self._now_utc() - saved > timedelta(hours=self.RECENT_RUN_HOURS):
            return f"the run finished more than {self.RECENT_RUN_HOURS} h ago"
        return None

    def _on_selector_changed(self, entity, attribute, old, new, kwargs):
        """A programme or Short pick while the dishwasher waits to be emptied (self.state, never the entity,
        which AppDaemon's store may serve stale) corrects the feedback record of the run that has just
        finished, the way the washer's picker corrects its last one, with the pick's own value and the
        other selector as it stands. A pick while the run is going is shown at once and read by the finish itself, "—"
        confirms nothing, and a pick that no finished run is waiting for is refused and logged."""
        if self.state == "Running":
            self._update_running_attributes()
            pending = getattr(self, "_dry_tail_pending", None)
            if pending and pending["programme"] != self._get_programme_for_display():
                self._cancel_dry_tail("programme corrected - the next quiet reading sets its own end")
        programme = new if entity == self.confirmed_programme_entity else self.get_state(self.confirmed_programme_entity)
        key = self._SELECTOR_LABEL_TO_KEY.get(programme)
        if key is None or self.state in ("Running", "Paused"):
            return
        if self.state == "Off" and self._timer_since is not None:
            self.log(f"Pick of {programme!r} kept for the timed run", level="INFO")
            return
        if self.state != "Unemptied":
            self.log(f"Pick of {programme!r} ignored: the dishwasher is {self.state}, not waiting to be emptied",
                     level="INFO")
            return
        short_state = new if entity == self.short_entity else (self.get_state(self.short_entity) if self.short_entity else None)
        short = self._short_flag(key, short_state)
        import json
        try:
            with open(self.feedback_file, "r") as f:
                data = json.load(f)
        except Exception as e:
            self.log(f"Could not read feedback to confirm the last run: {e}", level="WARNING")
            return
        cycles = data.get("cycles") or []
        record = cycles[-1] if cycles else None
        reason = self._not_the_run_that_finished(record)
        if reason:
            self.log(f"Pick of {programme!r} ignored: {reason}", level="INFO")
            return
        if (record.get("confirmed"), record.get("short")) == (key, short) and record.get("programme_confirmed_by_human"):
            return
        record["confirmed"] = key
        record["programme_confirmed_by_human"] = True
        record["programme_confirmed_via"] = "picked_after_finish"
        if short is None:
            record.pop("short", None)
        else:
            record["short"] = short
        try:
            feedback_io.write_json(self.feedback_file, data)
        except Exception as e:
            self.log(f"Could not write feedback to confirm the last run: {e}", level="WARNING")
            return
        self._load_and_apply_feedback()
        self.log(f"Last run corrected to {key}{'' if short is None else ' short' if short else ' full'} after it finished",
                 level="INFO")

    @staticmethod
    def _parse_record_ts(value):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    def _save_cycle_feedback(
        self,
        predicted: str,
        confirmed: str,
        duration_min: float,
        energy_kwh: float,
        max_power_w: float,
        programme_confirmed_by_human: bool = False,
        duration_source: str | None = None,
        end_reason: str | None = None,
        idle_min: float | None = None,
    ):
        """Append one cycle record to dishwasher_feedback.json. Every completed cycle is saved;
        programme_confirmed_by_human is True only when user set the programme selector (e.g. ECO), else False (unconfirmed)."""
        import json
        record = {
            "ts": self._format_local(self._now_utc()),
            "duration_min": round(duration_min, 1),
            "energy_kwh": round(energy_kwh, 3),
            "predicted": predicted,
            "confirmed": confirmed,
            "programme_confirmed_by_human": programme_confirmed_by_human,
            "max_power_w": round(max_power_w, 0),
        }
        if confirmed == "eco":
            record["short"] = self._eco_short_active()
        if confirmed == "quick":
            record["short"] = self._quick_short_active()
        if duration_source:
            record["duration_source"] = duration_source
        if end_reason:
            record["end_reason"] = end_reason
        if idle_min is not None and idle_min >= 0:
            record["idle_min"] = round(idle_min, 1)
        record["started_by"] = (self._cycle_actor or {}).get("person")
        record["attribution"] = {"start": self._cycle_actor}
        record.update(self._cycle_owner_feedback())
        data = feedback_io.load_for_append(self.feedback_file, self.log)
        if data is None:
            return
        data["version"] = 2
        data.setdefault("cycles", []).append(record)
        path = os.path.abspath(self.feedback_file)
        try:
            feedback_io.write_json(self.feedback_file, data)
        except Exception as e:
            self.log(f"Could not write feedback to {path}: {e}", level="WARNING")
            return
        if programme_confirmed_by_human:
            # FLAW 7 (2026-09 audit): must use the SAME eco_short/quick_short derivation
            # _load_and_apply_feedback uses on reload - see _learn_key.
            key = self._learn_key(confirmed, record.get("short", False))
            prev = self._learned_durations.get(key, {"n": 0, "avg": duration_min})
            n_new = prev["n"] + 1
            avg_new = (prev["avg"] * prev["n"] + duration_min) / n_new
            self._learned_durations[key] = {"n": n_new, "avg": avg_new}
        status = "confirmed" if programme_confirmed_by_human else "unconfirmed"
        self.log(f"Feedback saved: {confirmed} ({status}) duration {duration_min:.0f}min energy {energy_kwh:.2f}kWh", level="INFO")

    def _remove_last_cycle_feedback(self):
        """Remove last cycle from feedback (recovery from false Unemptied)."""
        import json
        if not os.path.exists(self.feedback_file):
            return
        try:
            with open(self.feedback_file, "r") as f:
                data = json.load(f)
        except Exception:
            return
        cycles = data.get("cycles") or []
        if not cycles:
            return
        removed = cycles.pop()
        confirmed = removed.get("confirmed", "")
        duration_min = removed.get("duration_min", 0)
        # FLAW 7 (2026-09 audit): this used to decrement _learned_durations[confirmed]
        # unconditionally, regardless of whether the popped record had ever been confirmed by a
        # human (and therefore whether _save_cycle_feedback had ever credited it at all) - and
        # keyed on the bare "confirmed" string, never eco_short/quick_short (see _learn_key), so
        # it could decrement the WRONG series too. Gate on the record's own
        # programme_confirmed_by_human, and derive the key the same way every other site does.
        was_confirmed_by_human = removed.get(
            "programme_confirmed_by_human", removed.get("programme_user_confirmed", False)
        )
        if was_confirmed_by_human and confirmed and duration_min:
            key = self._learn_key(confirmed, removed.get("short", False))
            old = self._learned_durations.get(key)
            if old:
                n = old["n"] - 1
                if n <= 0:
                    del self._learned_durations[key]
                else:
                    avg_new = (old["avg"] * old["n"] - duration_min) / n
                    self._learned_durations[key] = {"n": n, "avg": avg_new}
        try:
            feedback_io.write_json(self.feedback_file, data)
        except Exception as e:
            self.log(f"Could not write feedback after recovery: {e}", level="WARNING")
        self.log(f"Removed false cycle from feedback ({duration_min:.0f}min, {confirmed})", level="INFO")

    def _mark_last_cycle_emptied(self, actor=None):
        """Append emptied_ts to the last cycle in feedback so we have a record that the user emptied,
        with emptied_by and attribution.empty when `actor` (ActorAttribution's answer for this
        emptying) is given. A record that is already emptied is left as it is: the newest record is
        not always the run being emptied (a forced emptying from Paused, a save that failed), and
        a second stamp would credit this emptying to an older run."""
        import json
        if not os.path.exists(self.feedback_file):
            return
        try:
            with open(self.feedback_file, "r") as f:
                data = json.load(f)
        except Exception as e:
            self.log(f"Could not read feedback for emptied_ts: {e}", level="DEBUG")
            return
        cycles = data.get("cycles") or []
        if not cycles:
            return
        record = cycles[-1]
        if record.get("emptied_ts"):
            self.log(f"Last cycle record ts={record.get('ts')} is already emptied - not re-stamping", level="DEBUG")
            return
        record["emptied_ts"] = self._format_local(self._now_utc())
        if actor is not None:
            record["emptied_by"] = actor.get("person")
            if not isinstance(record.get("attribution"), dict):
                record["attribution"] = {}
            record["attribution"]["empty"] = actor
        try:
            feedback_io.write_json(self.feedback_file, data)
        except Exception as e:
            self.log(f"Could not write emptied_ts to feedback: {e}", level="DEBUG")

    def _clear_start_candidate_timers(self):
        self._safe_cancel_timer(self._start_candidate_window_timer)
        self._start_candidate_window_timer = None
        self._safe_cancel_timer(self._start_candidate_idle_timer)
        self._start_candidate_idle_timer = None

    def _cancel_start_candidate(self, reason, level="INFO"):
        """Abandon start candidate without publishing Running. Does not touch last_state_change (cooling)."""
        if not self._start_candidate_active:
            self._clear_start_candidate_timers()
            return
        self.log(
            f"Start candidate cancelled ({self._start_candidate_source}): {reason}",
            level=level,
        )
        self._start_candidate_active = False
        self._start_candidate_source = None
        self._start_candidate_active_samples = 0
        self._start_candidate_max_w = 0.0
        self._start_candidate_began_at = None
        self._start_candidate_energy_at_start = None
        self._clear_start_candidate_timers()
        self.high_power_counter = 0

    def _schedule_start_candidate_window(self):
        self._safe_cancel_timer(self._start_candidate_window_timer)
        self._start_candidate_window_timer = self.run_in(
            self._start_candidate_window_expired,
            self.start_candidate_window_s,
        )

    def _start_candidate_window_expired(self, _kwargs):
        self._start_candidate_window_timer = None
        if not self._start_candidate_active:
            return
        self._cancel_start_candidate(
            f"validation window {self.start_candidate_window_s}s expired without commit",
            level="INFO",
        )

    def _start_candidate_idle_expired(self, _kwargs):
        self._start_candidate_idle_timer = None
        if not self._start_candidate_active:
            return
        try:
            ps = self.get_state(self.power_sensor)
            if ps in ("unknown", "unavailable", None):
                return
            w = float(ps or 0)
        except (TypeError, ValueError):
            return
        if w > self.start_candidate_idle_w:
            return
        self._cancel_start_candidate(
            f"idle collapse (power stayed <= {self.start_candidate_idle_w}W for {self.start_candidate_idle_grace_s}s)",
            level="INFO",
        )

    def _maybe_schedule_start_candidate_idle(self, watts: float):
        if not self._start_candidate_active or watts > self.start_candidate_idle_w:
            self._safe_cancel_timer(self._start_candidate_idle_timer)
            self._start_candidate_idle_timer = None
            return
        if self._start_candidate_idle_timer and self.timer_running(self._start_candidate_idle_timer):
            return
        self._start_candidate_idle_timer = self.run_in(
            self._start_candidate_idle_expired,
            self.start_candidate_idle_grace_s,
        )

    def _start_candidate_energy_delta_kwh(self):
        """Energy (kWh) gained since this candidate began; None if not measurable."""
        if self._start_candidate_energy_at_start is None:
            return None
        cur = self._read_energy_kwh_optional()
        if cur is None:
            return None
        return cur - self._start_candidate_energy_at_start

    def _start_candidate_commit_ready(self):
        if self._start_candidate_active_samples >= self.start_candidate_extended_active_samples:
            return True
        if (
            self._start_candidate_active_samples >= self.start_candidate_min_active_samples
            and self._start_candidate_max_w >= self.start_candidate_min_peak_w
        ):
            return True
        ed = self._start_candidate_energy_delta_kwh()
        if (
            self.start_candidate_min_energy_delta_kwh > 0
            and ed is not None
            and ed >= self.start_candidate_min_energy_delta_kwh
            and self._start_candidate_active_samples >= self.start_candidate_min_active_samples
        ):
            return True
        return False

    def _publish_running_after_start_validation(
        self,
        watts_confirm: float,
        *,
        from_unemptied_recovery: bool = False,
        commit_reason: str = "",
    ):
        """Publish Running after start candidate or strict sustain; mirrors former _confirm_running body."""
        # A load can start before the Unemptied poll notices a missed door edge.
        same_cycle = from_unemptied_recovery and not self._unemptied_door_edge_seen()
        force = bool(from_unemptied_recovery)
        if not self._should_change_state("Running", force=force):
            self.pending_start_used_fast_path = False
            self._cancel_start_candidate("Running publish blocked (cooling or duplicate)", level="DEBUG")
            return

        self._clear_start_candidate_timers()
        self._start_candidate_active = False
        self._start_candidate_source = None
        self._start_candidate_active_samples = 0
        self._start_candidate_max_w = 0.0
        self._start_candidate_began_at = None
        self._start_candidate_energy_at_start = None

        if same_cycle:
            self.log(
                f"Recovering from false Unemptied (validated): power {watts_confirm:.1f}W -> Running",
                level="WARNING",
            )
            self._remove_last_cycle_feedback()
        elif from_unemptied_recovery:
            self.last_door_closed_at = None
            self.door_handled_until = None

        self.state = "Running"
        self._strict_start_until_door_or_sustain = False
        self._sustain_start_begin = None
        self.start_time = self._now_utc()
        if (
            self.pending_start_used_fast_path
            and self.last_door_closed_at
            and self.start_time < self.last_door_closed_at
        ):
            self.start_time = self.last_door_closed_at
        if not same_cycle or not getattr(self, "cycle_id", None):
            self._start_cycle_owner()
        if not same_cycle:
            # A recovery is the same run: its starter is already known.
            self._cycle_actor = self._attribute("dishwasher_start", at=self._load_anchor(self._now_utc()))
            self.log(f"Start attribution: {self._cycle_actor}", level="INFO")
        self.notification_sent = False
        self.door_opened_during_cycle = False
        self.detected_programme = "unknown"
        self.detected_short = False
        self.detected_quick_short = False
        self.quick_shape_seen = False
        self.max_power_w = watts_confirm

        try:
            energy = self.get_state(self.energy_sensor)
            if energy is not None:
                self.energy_start = float(energy)
        except (ValueError, TypeError):
            pass

        classified = self._classify_programme()
        display_prog = self._get_programme_for_display()
        self.detected_programme = display_prog
        self.expected_dur_at_start = self._get_guard_duration(tick_prog=display_prog)
        self._set_state_entity(state="Running", attributes=self._started_by_attrs())
        self._update_running_attributes()
        if not same_cycle:
            self._follow_up_actor("start", self._cycle_actor, "dishwasher_start")

        # A run the delay timer started keeps what was picked while the timer ran; the finish reads it.
        if self._timer_since is not None:
            self._timer_since = None
            self._publish_timer("the timed run started")
        else:
            self._reset_selectors()

        if not self.poll_timer:
            self.poll_timer = self.run_in(self._poll_power, 60)
        if not self.classify_timer:
            self.classify_timer = self.run_in(self._tick_classify, 10)

        self._safe_cancel_timer(self.running_watchdog_timer)
        self.running_watchdog_timer = self.run_in(
            self._running_watchdog_timeout,
            int(self.max_running_hours * 3600),
        )

        reason_txt = f" ({commit_reason})" if commit_reason else ""
        self.log(f"State -> Running{reason_txt}", level="INFO")
        self.pending_start_used_fast_path = False
        self.door_fast_start_armed_until = None

        if from_unemptied_recovery:
            self._safe_cancel_timer(self.unemptied_watchdog_timer)
            self.unemptied_watchdog_timer = None

    def _feed_off_to_running_start_candidate(self, watts: float, *, force_commit: bool = False):
        """Accumulate evidence for Off->Running; publish only when confident (or force_commit after strict sustain)."""
        if self.get_state(self.state_entity) != "Off":
            return
        if force_commit:
            if watts >= self.start_w:
                self.log(
                    f"Start candidate force-commit (strict sustain): {watts:.1f}W >= {self.start_w}W",
                    level="INFO",
                )
                self._publish_running_after_start_validation(
                    watts,
                    from_unemptied_recovery=False,
                    commit_reason="strict_sustain",
                )
            else:
                self.log(
                    f"Start candidate force-commit skipped: power {watts:.1f}W < {self.start_w}W after sustain gate",
                    level="DEBUG",
                )
            return

        now = self._now_utc()
        if not self._start_candidate_active or self._start_candidate_source != "off":
            self._start_candidate_active = True
            self._start_candidate_source = "off"
            self._start_candidate_active_samples = 0
            self._start_candidate_max_w = 0.0
            self._start_candidate_began_at = now
            self._schedule_start_candidate_window()
            self._start_candidate_energy_at_start = self._read_energy_kwh_optional()
            self.log(
                f"Start candidate (Off): began validation window={self.start_candidate_window_s}s",
                level="DEBUG",
            )

        if watts >= self.start_candidate_high_confidence_w:
            self.log(
                f"Start candidate (Off): high-confidence {watts:.1f}W >= {self.start_candidate_high_confidence_w}W -> Running",
                level="INFO",
            )
            self._publish_running_after_start_validation(
                watts, from_unemptied_recovery=False, commit_reason="high_power_w"
            )
            return

        self._start_candidate_max_w = max(self._start_candidate_max_w, float(watts))
        if watts >= self.start_w:
            self._start_candidate_active_samples += 1
            self._safe_cancel_timer(self._start_candidate_idle_timer)
            self._start_candidate_idle_timer = None

        if self._start_candidate_commit_ready():
            if self._start_candidate_active_samples >= self.start_candidate_extended_active_samples:
                cr = "active_samples_extended_window"
            elif (
                self._start_candidate_active_samples >= self.start_candidate_min_active_samples
                and self._start_candidate_max_w >= self.start_candidate_min_peak_w
            ):
                cr = "active_samples_and_peak_w"
            else:
                cr = "energy_delta_tiebreak"
            self.log(
                f"Start candidate (Off): commit samples={self._start_candidate_active_samples} "
                f"max_w={self._start_candidate_max_w:.1f}W ({cr})",
                level="INFO",
            )
            self._publish_running_after_start_validation(
                watts, from_unemptied_recovery=False, commit_reason=cr
            )
            return

        self._maybe_schedule_start_candidate_idle(watts)

    def _feed_unemptied_recovery_start_candidate(self, watts: float):
        """Validate Unemptied->Running recovery; avoids single-sample false recovery."""
        if self.get_state(self.state_entity) != "Unemptied":
            return

        if watts >= self.start_candidate_high_confidence_w:
            self.log(
                f"Start candidate (Unemptied recovery): high-confidence {watts:.1f}W -> Running",
                level="INFO",
            )
            self._publish_running_after_start_validation(
                watts, from_unemptied_recovery=True, commit_reason="unemptied_recovery_high_power_w"
            )
            return

        now = self._now_utc()
        if not self._start_candidate_active or self._start_candidate_source != "unemptied_recovery":
            self._start_candidate_active = True
            self._start_candidate_source = "unemptied_recovery"
            self._start_candidate_active_samples = 0
            self._start_candidate_max_w = 0.0
            self._start_candidate_began_at = now
            self._schedule_start_candidate_window()
            self._start_candidate_energy_at_start = self._read_energy_kwh_optional()
            self.log(
                f"Start candidate (Unemptied recovery): began validation window={self.start_candidate_window_s}s",
                level="DEBUG",
            )

        self._start_candidate_max_w = max(self._start_candidate_max_w, float(watts))
        if watts >= self.start_w:
            self._start_candidate_active_samples += 1
            self._safe_cancel_timer(self._start_candidate_idle_timer)
            self._start_candidate_idle_timer = None

        if self._start_candidate_commit_ready():
            if self._start_candidate_active_samples >= self.start_candidate_extended_active_samples:
                cr = "unemptied_recovery_extended_samples"
            elif (
                self._start_candidate_active_samples >= self.start_candidate_min_active_samples
                and self._start_candidate_max_w >= self.start_candidate_min_peak_w
            ):
                cr = "unemptied_recovery_samples_and_peak_w"
            else:
                cr = "unemptied_recovery_energy_delta_tiebreak"
            self.log(
                f"Start candidate (Unemptied recovery): commit samples={self._start_candidate_active_samples} "
                f"max_w={self._start_candidate_max_w:.1f}W -> Running ({cr})",
                level="INFO",
            )
            self._publish_running_after_start_validation(
                watts, from_unemptied_recovery=True, commit_reason=cr
            )
            return

        self._maybe_schedule_start_candidate_idle(watts)

    def _recover_from_false_unemptied_commit(self, watts: float):
        """Immediate Unemptied->Running recovery (legacy path when candidate disabled)."""
        self.log(f"Recovering from false Unemptied: power {watts:.1f}W - reverting to Running", level="WARNING")
        self._remove_last_cycle_feedback()
        self.state = "Running"
        self._set_state_entity(state="Running")
        self._safe_cancel_timer(self.unemptied_watchdog_timer)
        self.unemptied_watchdog_timer = None
        self._safe_cancel_timer(self.running_watchdog_timer)
        self.running_watchdog_timer = self.run_in(
            self._running_watchdog_timeout,
            int(self.max_running_hours * 3600),
        )
        if not self.poll_timer:
            self.poll_timer = self.run_in(self._poll_power, 60)

    def _recover_from_false_unemptied(self, watts: float):
        """Power went high again after Unemptied - machine still running (validated when candidate enabled)."""
        self._feed_unemptied_recovery_start_candidate(watts)

    def _get_programme_for_display(self):
        """Programme to use for display and duration/ETA: user-selected (selector) if set, else classified."""
        prog = self._classify_programme()
        if self.confirmed_programme_entity:
            state = self.get_state(self.confirmed_programme_entity)
            if state and state not in ("", "—", "Not set", "Auto (unconfirmed)", "unknown"):
                key = self._SELECTOR_LABEL_TO_KEY.get(state)
                if key and key != "unknown":
                    return key  # User confirmed programme -> use everywhere, don't show classifier guess
        return prog

    def _update_running_attributes(self):
        """Update state entity with progress/ETA attributes while Running."""
        if self.get_state(self.state_entity) != "Running" or not self.start_time:
            return
        classified = self._classify_programme()
        # When user has confirmed programme (selector set), use it for display AND duration; else use classified
        display_prog = self._get_programme_for_display()
        self.detected_programme = display_prog  # Show confirmed programme when set, not classifier guess
        profile = self._get_profile(display_prog)
        label = profile.get("label", display_prog)
        dur = self._get_programme_duration(display_prog)
        elapsed = (self._now_utc() - self.start_time).total_seconds() / 60
        remaining = max(0, dur - elapsed)
        progress = min(100, round(100 * elapsed / dur)) if dur > 0 else 0
        eta = self.start_time + timedelta(minutes=dur) if dur else None
        attrs = {
            "detected_programme": display_prog,
            "programme_label": label,
            "classified_programme": classified if classified != display_prog else None,  # for debugging when user overrides
            "cycle_start_time": self._format_utc(self.start_time),
            "short_selected": self.get_state(self.short_entity) if self.short_entity else None,
            "short_detected": self.detected_short if display_prog == "eco" else None,
            "started_at_display": self._format_local(self.start_time),
            "programme_duration_min": dur,
            "elapsed_minutes": round(elapsed, 1),
            "progress_pct": progress,
            "estimated_remaining_min": round(remaining),
            "estimated_end_time": self._format_utc(eta) if eta else None,
            "energy_at_start": self.energy_start,
            "energy_used": round(self._get_energy_used(), 3),
            **self._started_by_attrs(),
        }
        pending = getattr(self, "_dry_tail_pending", None)
        if pending and pending.get("target"):
            # Wash phase over, machine still drying (AutoOpen): show the machine's own end
            # instead of a learned-duration ETA that has already run out.
            target = pending["target"]
            tail_remaining = max(0, (target - self._now_utc()).total_seconds() / 60)
            attrs["estimated_remaining_min"] = round(tail_remaining)
            attrs["estimated_end_time"] = self._format_utc(target)
            attrs["progress_pct"] = min(99, progress if progress else 99)
            attrs["drying_tail"] = True
        try:
            full = self.get_state(self.state_entity, attribute="all")
            existing = dict((full or {}).get("attributes") or {})
            existing.update(attrs)
            self._set_state_entity( state="Running", attributes=existing, replace=True)
        except Exception:
            pass

    def _get_current_power(self):
        """Get current power reading in watts."""
        try:
            power_state = self.get_state(self.power_sensor)
            if power_state not in ["unknown", "unavailable", None]:
                return float(power_state)
        except (ValueError, TypeError):
            pass
        return 0

    def _get_run_duration_minutes(self):
        """Get how long the current cycle has been running in minutes."""
        if self.start_time is None:
            return 0
        return (self._now_utc() - self.start_time).total_seconds() / 60

    def _read_energy_kwh_optional(self):
        """Current cumulative energy sensor (kWh), or None if missing/unavailable."""
        try:
            e = self.get_state(self.energy_sensor)
            if e is None or e in ("unknown", "unavailable"):
                return None
            return float(e)
        except (TypeError, ValueError):
            return None

    def _get_energy_used(self):
        """Get energy consumed since cycle start in kWh."""
        if self.energy_start is None:
            return 0
        try:
            current_energy = self.get_state(self.energy_sensor)
            if current_energy is not None:
                return float(current_energy) - self.energy_start
        except (ValueError, TypeError):
            pass
        return 0

    def _is_valid_completed_cycle(self):
        """Check if the cycle ran long enough and used enough energy to be considered complete."""
        run_minutes = self._get_run_duration_minutes()
        energy_used = self._get_energy_used()

        if energy_used < 0:
            self.log(
                f"Cycle validation: energy_used={energy_used:.3f} kWh (negative - counter reset or sensor issue?), "
                f"run_minutes={run_minutes:.1f}; treating as invalid",
                level="WARNING",
            )
            return False

        is_valid = (run_minutes >= self.min_cycle_minutes and
                    energy_used >= self.min_energy_kwh)

        self.log(f"Cycle validation: {run_minutes:.1f} min (need {self.min_cycle_minutes}), "
                 f"{energy_used:.3f} kWh (need {self.min_energy_kwh}) -> {'valid' if is_valid else 'invalid'}",
                 level="INFO")

        return is_valid

    def _should_change_state(self, new_state, force=False):
        """Check if we should allow a state change.

        UTC, never naive local time. At the October DST fall-back the local clock jumps an hour
        BACKWARDS, so a naive `now - last_state_change` goes negative for the whole repeated hour
        - and a negative delta is trivially < cooling_period, which refuses every un-forced
        transition until the hour is out. Same silent-refusal wedge the dryer door paths were
        fixed for, except it hits every un-forced path at once, once a year.

        Every writer of last_state_change must stay on _now_utc() for the same reason the
        comparison does: mixing a naive stamp with an aware `now` raises TypeError on the
        subtraction. See washer_monitor.py's _should_change_state, which has always been UTC."""
        if self.get_state(self.state_entity) == new_state:
            return False
        now = self._now_utc()
        if not force and self.last_state_change and (now - self.last_state_change).total_seconds() < self.cooling_period:
            self.log(f"In cooling period", level="DEBUG")
            return False
        self.last_state_change = now
        self.state_since = now  # store-persistable twin of last_state_change - see its init comment
        return True

    def _record_power_reading(self, watts):
        """Record power readings to detect patterns"""
        self.power_readings.append(watts)
        if len(self.power_readings) > self.pattern_window:
            self.power_readings.pop(0)

    def _door_state_changed(self, entity, attr, old, new, kwargs):
        """Handle door open and close events."""
        current_state = self.get_state(self.state_entity)

        if new == "on":  # Door opened
            self._handle_door_opened(current_state)
        elif new == "off":  # Door closed
            self._handle_door_closed(current_state)

    def _handle_door_opened(self, current_state):
        """Handle door opening. Fill window: before 74 min, door+low power = Off; door+high power = Paused.
        When door opens with low power: machine may have paused (power drops). Only treat as 'cycle done, emptying'
        if we're past the full programme duration; otherwise treat as Paused (door open during run)."""
        current_power = self._get_current_power()
        elapsed = self._get_run_duration_minutes()
        self.log(f"Door opened, state: {current_state}, power: {current_power:.1f}W, elapsed: {elapsed:.1f}min", level="DEBUG")

        if getattr(self, "_start_candidate_active", False):
            self._cancel_start_candidate("door_opened", level="DEBUG")

        if current_state in ("Off", "Unemptied", "Emptied", "Error"):
            self._strict_start_until_door_or_sustain = False
            self._sustain_start_begin = None

        if current_state in ("Off", "Emptied", "Error"):
            self.door_fast_start_armed_until = None
            self.high_power_counter = 0

        if current_state == "Running":
            if current_power <= self.stop_w:
                # Low power - either cycle finished (user emptying) or machine paused because door opened
                if elapsed < self.fill_window_minutes:
                    # Machine rinse (14 min) or interrupted - not a valid cycle
                    self.log(f"Door opened with low power before {self.fill_window_minutes}min - Off (rinse/interrupted)", level="INFO")
                    self._transition_to_off("Door opened before fill window - rinse or interrupted")
                else:
                    # Use same guard as power-based finish: only treat as "cycle done" if past full programme duration
                    display_prog = self._get_programme_for_display()
                    guard_dur = self._get_guard_duration(tick_prog=display_prog)
                    if elapsed < guard_dur:
                        # Still within programme time - machine paused when door opened (e.g. ECO with 2h left)
                        self.log(
                            f"Door opened with low power at {elapsed:.0f}min < {guard_dur:.0f}min (programme still running) -> Paused",
                            level="INFO",
                        )
                        self.door_opened_time = datetime.now()
                        self.door_opened_during_cycle = True
                        self._transition_to_paused(low_power=True)
                    else:
                        # Past full duration - cycle done, user emptying (door opened first)
                        self.log(f"Door opened with low power ({current_power:.1f}W) - user is emptying -> Unemptied then Emptied", level="INFO")
                        run_minutes_wall = elapsed
                        run_minutes, duration_source = self._correct_duration(run_minutes_wall, log_prefix="Door-open")
                        idle_min = run_minutes_wall - run_minutes if duration_source and run_minutes_wall > run_minutes else None
                        energy_kwh = self._get_energy_used()
                        prog = self._classify_programme()
                        self._transition_to_unemptied(skip_announce=True, run_minutes=run_minutes, energy_used=energy_kwh)
                        confirmed, is_human = self._get_confirmed_from_selector(prog)
                        self._save_cycle_feedback(
                            predicted=prog,
                            confirmed=confirmed,
                            duration_min=run_minutes,
                            energy_kwh=energy_kwh,
                            max_power_w=self.max_power_w,
                            programme_confirmed_by_human=is_human,
                            duration_source=duration_source,
                            end_reason="door_opened_first",
                            idle_min=idle_min,
                        )
                        self._transition_to_emptied("Door opened after cycle complete - emptying")
            else:
                # High power - adding dishes (Paused)
                self.door_opened_time = datetime.now()
                self.door_opened_during_cycle = True
                self._transition_to_paused(low_power=False)

        elif current_state == "Paused":
            self.door_opened_time = datetime.now()

        elif current_state == "Unemptied":
            self._transition_to_emptied("Door opened - emptying")

    def _handle_door_closed(self, current_state):
        """Handle door closing event."""
        self.log(f"Door closed, current state: {current_state}", level="DEBUG")

        if current_state == "Paused":
            self._safe_cancel_timer(self.pause_timer)
            self.pause_timer = None

            current_power = self._get_current_power()

            if current_power >= self.start_w:
                self._safe_cancel_timer(self.pause_finish_timer)
                self.pause_finish_timer = None
                self._transition_to_running_from_pause()
            else:
                # Power not yet back (machine may resume in a few seconds).
                elapsed = self._get_run_duration_minutes()
                display_prog = self._get_programme_for_display()
                guard_dur = self._get_guard_duration(tick_prog=display_prog)
                if elapsed >= guard_dur:
                    self._evaluate_pause_exit(force=True)
                elif self.pause_from_low_power:
                    # Miele often drops to 0W when door opens during drying; after door close, do not wait forever.
                    self.log(
                        f"Door closed while Paused (low-power pause) at {elapsed:.0f}min — "
                        f"will check for finish after {self.stop_for}s if power stays low",
                        level="INFO",
                    )
                    self._schedule_pause_finish_check()
                    self.run_in(self._check_pause_resume, 10)
                else:
                    self.log(
                        f"Door closed while Paused (adding dishes), power still low — waiting for cycle to resume",
                        level="INFO",
                    )
                    self.run_in(self._check_pause_resume, 10)

        elif current_state == "Emptied":
            # If door was open only briefly, treat as peek (user didn't know it had run) -> stay Unemptied
            if self.emptied_at is not None and self.min_emptying_seconds > 0:
                elapsed = (self._now_utc() - self.emptied_at).total_seconds()
                if elapsed < self.min_emptying_seconds:
                    self._safe_cancel_timer(self.emptied_timeout_timer)
                    self.emptied_timeout_timer = None
                    self.emptied_at = None
                    self._revert_emptied_to_unemptied()
                    return
            # Door closed after emptying - cycle complete, go to Off
            self._safe_cancel_timer(self.emptied_timeout_timer)
            self.emptied_timeout_timer = None
            self.emptied_at = None
            self.log(f"Door closed after emptying -> Off", level="INFO")
            self._strict_start_until_door_or_sustain = False
            self._sustain_start_begin = None
            # Entering Emptied stamped the cooling clock, so an un-forced Off is refused here.
            self._transition_to_off("Door closed - emptying complete", force=True)
            now = self._now_utc()
            self.last_door_closed_at = now
            self.door_fast_start_armed_until = now + timedelta(seconds=self.door_close_fast_start_window_s)

        elif current_state == "Off":
            now = self._now_utc()
            self.last_door_closed_at = now
            self.door_fast_start_armed_until = now + timedelta(seconds=self.door_close_fast_start_window_s)

    def _check_pause_resume(self, kwargs):
        """Called after door closed while Paused with low power; re-check power and restore Running if machine resumed."""
        if self.get_state(self.state_entity) != "Paused":
            return
        try:
            w = float(self.get_state(self.power_sensor) or 0)
        except (ValueError, TypeError):
            return
        if w >= self.start_w:
            self._transition_to_running_from_pause()

    def _transition_to_paused(self, low_power=False):
        """Transition to Paused when door opens during Running (add dishes or Miele door-pause)."""
        # A paused machine is by definition not finished - drop any pending dry-tail finish.
        # (Door events keep their existing immediate semantics; the tail never delays them.)
        if getattr(self, "dry_tail_timer", None) is not None or getattr(self, "_dry_tail_pending", None) is not None:
            self._cancel_dry_tail("door opened - Paused", level="DEBUG")
        self.pause_from_low_power = bool(low_power)
        if self._should_change_state("Paused", force=True):
            self.state = "Paused"
            reason = (
                "Door opened during cycle (machine paused — low power)"
                if low_power
                else "Door opened during cycle (adding dishes)"
            )
            try:
                full = self.get_state(self.state_entity, attribute="all") or {}
                pause_attrs = dict((full.get("attributes") or {}))
            except Exception:
                pause_attrs = {}
            pause_attrs["reason"] = reason
            pause_attrs["pause_from_low_power"] = self.pause_from_low_power
            pause_attrs["run_time_minutes"] = round(self._get_run_duration_minutes(), 1)
            pause_attrs["energy_used"] = round(self._get_energy_used(), 3)
            if self.start_time:
                pause_attrs["cycle_start_time"] = self._format_utc(self.start_time)
            if self.energy_start is not None:
                pause_attrs["energy_at_start"] = self.energy_start
            self._set_state_entity(state="Paused", attributes=pause_attrs, replace=True)
            label = "machine paused (low power)" if low_power else "adding dishes mid-cycle"
            self.log(f"State -> Paused ({label})", level="INFO")

            # Short timeout - if door stays open too long, assume emptied
            self.pause_timer = self.run_in(
                self._pause_timeout,
                self.pause_timeout_minutes * 60
            )

    def _pause_timeout(self, kwargs):
        """Called when door has been open for too long during a pause."""
        current_state = self.get_state(self.state_entity)

        if current_state == "Paused":
            self.log(f"Pause timeout after {self.pause_timeout_minutes} min - assuming emptied", level="INFO")
            self._transition_to_off("Door open too long during pause")

    def _running_watchdog_timeout(self, kwargs):
        """Safety watchdog - cycle running too long indicates sensor issue."""
        current_state = self.get_state(self.state_entity)
        if current_state == "Running":
            run_hours = self._get_run_duration_minutes() / 60
            self.log(f"WATCHDOG: Running for {run_hours:.1f}h exceeds max {self.max_running_hours}h - forcing Off", level="WARNING")
            self._strict_start_until_door_or_sustain = True
            self._transition_to_off(f"Watchdog: ran {run_hours:.1f}h (max {self.max_running_hours}h)")
        self.running_watchdog_timer = None

    def _unemptied_watchdog_timeout(self, kwargs):
        """Safety watchdog - Unemptied too long, user may have emptied without door sensor detecting."""
        current_state = self.get_state(self.state_entity)
        if current_state == "Unemptied":
            self.log(f"WATCHDOG: Unemptied for {self.unemptied_timeout_hours}h - assuming emptied", level="WARNING")
            self._strict_start_until_door_or_sustain = True
            self._transition_to_off(f"Watchdog: unemptied timeout ({self.unemptied_timeout_hours}h)")
        self.unemptied_watchdog_timer = None

    def _transition_to_running_from_pause(self):
        """Resume Running state after pause. Preserve start_time and confirmed programme; refresh attributes so UI shows correct remaining time."""
        self._safe_cancel_timer(self.pause_finish_timer)
        self.pause_finish_timer = None
        if self._should_change_state("Running", force=True):
            self.state = "Running"
            self.door_opened_time = None
            self.pause_from_low_power = False
            self._set_state_entity( state="Running")
            # Refresh attributes immediately so confirmed programme and ETA (e.g. 2h left) are correct
            self._update_running_attributes()
            self.log("State -> Running (resumed after pause)", level="INFO")

            if not self.poll_timer:
                self.poll_timer = self.run_in(self._poll_power, 60)
            if not self.classify_timer:
                self.classify_timer = self.run_in(self._tick_classify, 10)

    def _schedule_pause_finish_check(self):
        """After low-power door pause with door closed, confirm finish if power stays low."""
        self._safe_cancel_timer(self.pause_finish_timer)
        self.pause_finish_timer = self.run_in(self._confirm_pause_finished, self.stop_for)

    def _confirm_pause_finished(self, kwargs):
        """Door closed while Paused with low power: if power stays low and cycle looks valid, finish."""
        self.pause_finish_timer = None
        if self.get_state(self.state_entity) != "Paused":
            return
        if self.get_state(self.door_sensor) == "on":
            return
        watts = self._get_current_power()
        if watts >= self.start_w:
            self._transition_to_running_from_pause()
            return
        # ECO has long 0 W soak and drying phases mid-programme; below the finish guard a quiet
        # door-close is a peek, not an end. Hand back to Running so the power path decides.
        guard_dur = self._get_guard_duration(tick_prog=self._get_programme_for_display())
        if self._get_run_duration_minutes() < guard_dur:
            self._transition_to_running_from_pause()
            return
        if watts <= self.stop_w and self._is_valid_completed_cycle():
            self.log(
                f"Paused finish check: power still <= {self.stop_w}W after {self.stop_for}s — evaluating pause exit",
                level="INFO",
            )
            self._evaluate_pause_exit(force=True)

    def _evaluate_pause_exit(self, force=False):
        """Determine whether to go to Unemptied or Off when exiting Paused state.

        FLAW 3 (2026-09 audit): force used to be accepted but never threaded into the
        transitions below, so a door-close within ~210s of the pause (cooling_period 300 -
        stop_for 90) was silently refused by the cooling period and the machine sat in Paused
        forever - _poll_power does nothing for Paused at 0W and there is no other reconciler.
        skip_announce was also always False (Sonos-blasting the person who just opened the
        door - the door-first path a few lines up in _handle_door_opened correctly uses
        skip_announce=True for the same reason), and the feedback save ran unconditionally,
        even when the transition above was refused - a phantom/duplicate record for one wash.
        Both transitions now take force, the save is gated on the transition actually landing
        (mirrors _finish_with_dry_tail's own landing check), and the announcement is skipped
        whenever a door opening caused this pause in the first place."""
        self._safe_cancel_timer(self.pause_finish_timer)
        self.pause_finish_timer = None
        if self._is_valid_completed_cycle():
            run_minutes_wall = self._get_run_duration_minutes()
            run_minutes, duration_source = self._correct_duration(run_minutes_wall, log_prefix="Pause-exit")
            idle_min = run_minutes_wall - run_minutes if duration_source and run_minutes_wall > run_minutes else None
            energy_kwh = self._get_energy_used()
            prog = self._classify_programme()
            self._transition_to_unemptied(
                skip_announce=self.door_opened_during_cycle,
                run_minutes=run_minutes,
                energy_used=energy_kwh,
                force=force,
            )
            if self.get_state(self.state_entity) != "Unemptied":
                # Cooling period (or similar) refused the transition; a later door-close /
                # pause-finish retry re-evaluates - do not save feedback for a state that never
                # landed, or the retry would duplicate the record.
                self.log("Pause-exit transition refused (cooling?) - will retry", level="DEBUG")
                return
            confirmed, is_human = self._get_confirmed_from_selector(prog)
            self._save_cycle_feedback(
                predicted=prog,
                confirmed=confirmed,
                duration_min=run_minutes,
                energy_kwh=energy_kwh,
                max_power_w=self.max_power_w,
                programme_confirmed_by_human=is_human,
                duration_source=duration_source,
                end_reason="low_power_detected",
                idle_min=idle_min,
            )
        else:
            self._transition_to_off("Cycle interrupted or incomplete", force=force)

    def _off_merged_attributes(self, reason):
        """Merge Off transition into existing sensor attributes so stale Running fields disappear in HA."""
        cleared = {
            "reason": reason,
            "error": None,
            "detected_programme": "unknown",
            "programme_label": "—",
            "classified_programme": None,
            "cycle_start_time": "",
            "short_selected": None,
            "short_detected": None,
            "started_at_display": "",
            "programme_duration_min": None,
            "elapsed_minutes": None,
            "progress_pct": None,
            "estimated_remaining_min": None,
            "estimated_end_time": "",
            "energy_at_start": None,
            "energy_used": None,
            "run_time_minutes": None,
            "started_by": None,
            "started_by_method": None,
            "started_by_anchor": None,
        }
        try:
            full = self.get_state(self.state_entity, attribute="all") or {}
            existing = dict((full.get("attributes") or {}))
            for k, v in cleared.items():
                if v is None:
                    existing.pop(k, None)
                else:
                    existing[k] = v
            return existing
        except Exception:
            return {k: v for k, v in cleared.items() if v is not None}

    def _unemptied_merged_attributes(self, run_minutes, energy_used):
        """Merge Unemptied transition into existing sensor attributes; strip stale Running fields."""
        cleared = {
            "reason": None,
            "detected_programme": "unknown",
            "programme_label": "—",
            "classified_programme": None,
            "cycle_start_time": "",
            "short_detected": None,
            "started_at_display": "",
            "programme_duration_min": None,
            "elapsed_minutes": None,
            "progress_pct": None,
            "estimated_remaining_min": None,
            "estimated_end_time": "",
            "energy_at_start": None,
            "run_time_minutes": round(float(run_minutes), 1),
            **self._started_by_attrs(),
            "emptied_by": None,
            "emptied_by_method": None,
        }
        if energy_used is not None and float(energy_used) > 0:
            cleared["energy_used"] = round(float(energy_used), 3)
        else:
            cleared["energy_used"] = None
        if self.short_entity:
            cleared["short_selected"] = self.get_state(self.short_entity)
        try:
            full = self.get_state(self.state_entity, attribute="all") or {}
            existing = dict((full.get("attributes") or {}))
            for k, v in cleared.items():
                if v is None:
                    existing.pop(k, None)
                else:
                    existing[k] = v
            return existing
        except Exception:
            return {k: v for k, v in cleared.items() if v is not None}

    def _transition_to_off(self, reason, force=False):
        """Transition to Off state."""
        if self._should_change_state("Off", force=force):
            self.state = "Off"
            self._set_state_entity(state="Off", attributes=self._off_merged_attributes(reason), replace=True)
            self.cycle_id = None
            self.log(f"State -> Off ({reason})", level="INFO")
            self._reset_cycle_tracking()
            # A pick made after the last run must not pass for a pick made for the next timed run.
            self._reset_selectors()

    def _transition_to_unemptied(self, skip_announce=False, run_minutes=None, energy_used=None, force=False):
        """Transition to Unemptied state (cycle done, door still closed, waiting for user).

        skip_announce: If True, do not send the "dishwasher ready to empty" notification.
        run_minutes, energy_used: Optional corrected values (from history correction).
        force: If True, bypass cooling period (e.g. dishwasher_force_unemptied).
        """
        if self._should_change_state("Unemptied", force=force):
            # Whoever is transitioning now (dry-tail callback, door open, force event,
            # watchdog) supersedes a pending dry-tail transition: cancel its timer and drop
            # the stash so the deferred callback can never double-fire or double-save.
            # (_dry_tail_elapsed clears its own handle/stash before calling here, so for the
            # tail's own transition this is a no-op.)
            self._safe_cancel_timer(getattr(self, "dry_tail_timer", None))
            self.dry_tail_timer = None
            self._dry_tail_pending = None

            run_minutes = run_minutes if run_minutes is not None else self._get_run_duration_minutes()
            energy_used = energy_used if energy_used is not None else self._get_energy_used()

            self.state = "Unemptied"
            if not getattr(self, "cycle_id", None):
                self._start_cycle_owner()
            self._set_state_entity(
                state="Unemptied",
                attributes=self._unemptied_merged_attributes(run_minutes, energy_used),
                replace=True,
            )

            # FLAW 6 (2026-09 audit): Unemptied has no clock-driven exit of its own - the
            # watchdog below is disabled by default (unemptied_timeout_hours: 0) and the only
            # other exit is a door-open edge that _door_state_changed can miss (HA restart
            # racing the event, a dropped listener, ...). Keep the poll loop alive (instead of
            # cancelling it) so _poll_power's reconciler can notice a missed edge from the
            # recorder and self-heal to Emptied - see _poll_power's own Unemptied branch. Never
            # infer emptied from power alone: 0W is the NORMAL steady state here, not evidence.
            self._safe_cancel_timer(self.poll_timer)
            self.poll_timer = self.run_in(self._poll_power, 60)

            # Cancel running watchdog; start unemptied watchdog only if timeout > 0 (0 = can stay Unemptied indefinitely)
            self._safe_cancel_timer(self.running_watchdog_timer)
            self.running_watchdog_timer = None
            self._safe_cancel_timer(self.unemptied_watchdog_timer)
            self.unemptied_watchdog_timer = None
            if self.unemptied_timeout_hours > 0:
                self.unemptied_watchdog_timer = self.run_in(
                    self._unemptied_watchdog_timeout,
                    int(self.unemptied_timeout_hours * 3600)
                )

            self.log(f"State -> Unemptied (ran {run_minutes:.1f} min, used {energy_used:.3f} kWh)", level="INFO")
            self._strict_start_until_door_or_sustain = True

            # Send notification - dishwasher done, please empty!
            # Skip when skip_announce=True (user opened door before we detected finish).
            announce_enabled = True
            if self.announce_entity:
                try:
                    announce_enabled = self.get_state(self.announce_entity) == "on"
                except Exception:
                    pass
            if (not skip_announce and self.sonos_notifier and not self.notification_sent
                    and announce_enabled):
                try:
                    self.sonos_notifier.notify(message="Dishwasher is ready to be emptied")
                    self.log("Sent notification.", level="INFO")
                    self.notification_sent = True
                except Exception as e:
                    self.log(f"Error sending notification: {e}", level="ERROR")

    def _handle_force_emptied(self, event_name, data, kwargs):
        """Handle dishwasher_force_emptied: user already opened door / is emptying; skip Unemptied wait."""
        data = data or {}
        reason = data.get("reason") or "User confirmed emptied (door opened earlier)"
        self._force_emptied(reason)

    def _on_emptied_button(self, event_name, data, kwargs):
        """input_button.dishwasher_emptied press: dishwasher_force_emptied for every housemate.

        After an HA restart input_button.* goes unavailable, then restores its last press
        timestamp - that restore is a state_changed event too and must never be read as a
        fresh press."""
        data = data or {}
        old_state_raw = data.get("old_state")
        old_state = old_state_raw or {}
        new_state = data.get("new_state") or {}
        new = new_state.get("state")
        old = old_state.get("state")
        if new == old or new in (None, "unknown", "unavailable"):
            return
        if old_state_raw is None or old in (None, "unknown", "unavailable"):
            return
        user_id = (new_state.get("context") or {}).get("user_id")
        self._force_emptied("Dashboard button", actor_user_id=user_id)

    def _force_emptied(self, reason, actor_user_id=None):
        """Shared body for dishwasher_force_emptied and the input_button press (which carries
        actor_user_id, the HA user who tapped)."""
        st = self.get_state(self.state_entity)
        if st == "Emptied":
            self.log("Force Emptied ignored: already Emptied", level="DEBUG")
            return
        if st == "Off":
            self.log("Force Emptied ignored: already Off", level="WARNING")
            return
        if st not in ("Unemptied", "Paused"):
            self.log(
                f"Force Emptied from {st!r} — use force_unemptied first if the wash may still be running",
                level="WARNING",
            )
            return
        if not self.start_time:
            self._restore_cycle_tracking_from_entity()
        self.log(f"Force Emptied via event ({reason})", level="INFO")
        self._transition_to_emptied(reason, actor_user_id=actor_user_id)

    def _handle_force_off(self, event_name, data, kwargs):
        """Handle dishwasher_force_off event: transition to Off (e.g. user requested from script/UI)."""
        if self.get_state(self.state_entity) != "Off":
            self.log("Force Off requested via event -> Off", level="INFO")
            self._safe_cancel_timer(self.emptied_timeout_timer)
            self.emptied_timeout_timer = None
            self._transition_to_off("User requested (force off)", force=True)

    def _handle_force_unemptied(self, event_name, data, kwargs):
        """Handle dishwasher_force_unemptied: cycle finished, door still closed, but state is wrong (e.g. stuck Off/Running)."""
        data = data or {}
        st = self.get_state(self.state_entity)
        if st == "Unemptied":
            self.log("Force Unemptied ignored: already Unemptied", level="DEBUG")
            return
        if st == "Emptied":
            self.log(
                "Force Unemptied ignored: state is Emptied (door open). Close door to go Off, or fix manually.",
                level="WARNING",
            )
            return
        eco = self._get_profile("eco")
        default_min = float(eco.get("duration_min", 227))
        try:
            run_minutes = float(data.get("run_minutes", default_min))
        except (TypeError, ValueError):
            run_minutes = default_min
        energy_used = data.get("energy_kwh")
        if energy_used is not None:
            try:
                energy_used = float(energy_used)
            except (TypeError, ValueError):
                energy_used = 0.65
        else:
            energy_used = 0.65
        skip_raw = data.get("skip_notify", True)
        if isinstance(skip_raw, str):
            skip_announce = skip_raw.lower() in ("1", "true", "yes", "on")
        else:
            skip_announce = bool(skip_raw)

        self.log(
            f"Force Unemptied via event (run_minutes={run_minutes:.0f}, energy_kwh={energy_used}, skip_announce={skip_announce})",
            level="INFO",
        )
        self._safe_cancel_timer(self.emptied_timeout_timer)
        self.emptied_timeout_timer = None
        self._reset_cycle_tracking()
        self._transition_to_unemptied(
            skip_announce=skip_announce,
            run_minutes=run_minutes,
            energy_used=energy_used,
            force=True,
        )

    def _emptied_timeout(self, kwargs):
        """Called when we've been in Emptied for emptied_timeout_minutes; go to Off so we don't stay stuck."""
        if self.get_state(self.state_entity) == "Emptied":
            self.log("Emptied timeout - assuming emptying complete -> Off", level="INFO")
            self._transition_to_off("Emptied timeout - assuming emptying complete")
        self.emptied_timeout_timer = None

    def _revert_emptied_to_unemptied(self):
        """Revert to Unemptied when door was closed too soon (peek / didn't know it had run)."""
        self.state = "Unemptied"
        full = self.get_state(self.state_entity, attribute="all") or {}
        attrs = dict((full.get("attributes") or {}))
        attrs.pop("reason", None)
        attrs.pop("emptied_by", None)
        attrs.pop("emptied_by_method", None)
        # The completed summary came through Emptied unchanged. If HA erased it,
        # leave it unknown rather than counting the wait/peek as extra wash time.
        if self.short_entity:
            attrs["short_selected"] = self.get_state(self.short_entity)
        self.door_handled_until = self._now_utc()
        self._set_state_entity( state="Unemptied", attributes=attrs, replace=True)
        self._safe_cancel_timer(self.unemptied_watchdog_timer)
        self.unemptied_watchdog_timer = None
        if self.unemptied_timeout_hours > 0:
            self.unemptied_watchdog_timer = self.run_in(
                self._unemptied_watchdog_timeout,
                int(self.unemptied_timeout_hours * 3600),
            )
        self._clear_last_cycle_emptied_ts()
        self._strict_start_until_door_or_sustain = True
        self.log("Door closed too soon after opening (peek) -> back to Unemptied", level="INFO")

    def _clear_last_cycle_emptied_ts(self):
        """Remove the emptying (emptied_ts, emptied_by, attribution.empty) from the last cycle in
        feedback (user didn't actually empty)."""
        import json
        if not os.path.exists(self.feedback_file):
            return
        try:
            with open(self.feedback_file, "r") as f:
                data = json.load(f)
        except Exception:
            return
        cycles = data.get("cycles") or []
        if not cycles or "emptied_ts" not in cycles[-1]:
            return
        record = cycles[-1]
        record.pop("emptied_ts", None)
        record.pop("emptied_by", None)
        if isinstance(record.get("attribution"), dict):
            record["attribution"].pop("empty", None)
        try:
            feedback_io.write_json(self.feedback_file, data)
        except Exception:
            pass

    def _transition_to_emptied(self, reason, actor_user_id=None, observed=True):
        """Transition to Emptied state (door open, user is emptying). Log emptied, then auto-transition to Off after timeout.

        actor_user_id: context.user_id of a dashboard tap, passed through to ActorAttribution.
        observed=False: the opening happened at an unknown earlier time (found in history after an
        outage or a missed edge), so nobody is named."""
        if self._should_change_state("Emptied", force=True):  # Door event bypasses cooling
            if observed:
                actor_empty = self._attribute("dishwasher_emptied", user_id=actor_user_id)
            else:
                actor_empty = self._unknown_actor("not_observed")
            self.log(f"Emptied attribution: {actor_empty}", level="INFO")
            finished = completed_measurements(
                self.state, self.get_state(self.state_entity, attribute="all")
            )

            self.state = "Emptied"
            attributes = {
                "reason": reason,
                **self._started_by_attrs(),
                "emptied_by": actor_empty.get("person") or "",
                "emptied_by_method": actor_empty.get("method") or "unknown",
            }
            if finished is None:
                # A door-first finish has no published completion summary yet.
                # Unemptied already has the corrected duration/energy: preserve
                # those via the merge below, however long the dishes waited.
                run_minutes = self._get_run_duration_minutes()
                energy_used = self._get_energy_used()
                if run_minutes > 0:
                    attributes["run_time_minutes"] = round(run_minutes, 1)
                if energy_used > 0:
                    attributes["energy_used"] = round(energy_used, 3)
            else:
                attributes.update(finished)

            self._set_state_entity( state="Emptied", attributes=attributes)
            
            # Cancel unemptied watchdog since we're now emptying
            self._safe_cancel_timer(self.unemptied_watchdog_timer)
            self.unemptied_watchdog_timer = None

            # When we entered Emptied (for min_emptying_seconds: door closed too soon = peek, revert to Unemptied)
            self.emptied_at = self._now_utc()
            # Log that user emptied (for analytics); then auto-transition to Off after timeout if door close not seen
            self._mark_last_cycle_emptied(actor_empty if observed else None)
            if observed:
                self._follow_up_actor("empty", actor_empty, "dishwasher_emptied")
            self._safe_cancel_timer(self.emptied_timeout_timer)
            self.emptied_timeout_timer = self.run_in(
                self._emptied_timeout,
                self.emptied_timeout_minutes * 60
            )
            
            if self.announce_entity:
                try:
                    self.call_service("input_boolean/turn_on", entity_id=self.announce_entity)
                except Exception as e:
                    self.log(f"Could not reset announce toggle: {e}", level="WARNING")

            self.log(f"State -> Emptied ({reason})", level="INFO")

    def _reset_cycle_tracking(self):
        """Reset all cycle-related tracking variables."""
        if getattr(self, "_start_candidate_active", False):
            self._cancel_start_candidate("cycle_reset", level="DEBUG")
        self.start_time = None
        self._cycle_actor = None
        self.energy_start = None
        self.door_opened_time = None
        self.door_opened_during_cycle = False
        self.pause_from_low_power = False
        self.program_timer = None
        self.expected_dur_at_start = None
        self.detected_programme = "unknown"
        self.detected_short = False
        self.detected_quick_short = False
        self.quick_shape_seen = False
        self.max_power_w = 0.0
        self._last_high_power_time = None
        self.low_power_counter = 0
        self.high_power_counter = 0
        self.pending_start_used_fast_path = False
        self.door_fast_start_armed_until = None
        self.last_door_closed_at = None
        self.door_handled_until = None
        self._sustain_start_begin = None

        if self.poll_timer:
            self._safe_cancel_timer(self.poll_timer)
            self.poll_timer = None
        if self.classify_timer:
            self._safe_cancel_timer(self.classify_timer)
            self.classify_timer = None

        if self.pause_timer:
            self._safe_cancel_timer(self.pause_timer)
            self.pause_timer = None
        if self.pause_finish_timer:
            self._safe_cancel_timer(self.pause_finish_timer)
            self.pause_finish_timer = None

        if self.low_power_timer:
            self._safe_cancel_timer(self.low_power_timer)
            self.low_power_timer = None

        self._safe_cancel_timer(getattr(self, "dry_tail_timer", None))
        self.dry_tail_timer = None
        self._dry_tail_pending = None

        if self.running_watchdog_timer:
            self._safe_cancel_timer(self.running_watchdog_timer)
            self.running_watchdog_timer = None
        if self.unemptied_watchdog_timer:
            self._safe_cancel_timer(self.unemptied_watchdog_timer)
            self.unemptied_watchdog_timer = None
        if self.emptied_timeout_timer:
            self._safe_cancel_timer(self.emptied_timeout_timer)
            self.emptied_timeout_timer = None
        self.emptied_at = None
        self._safe_cancel_timer(self.power_unavailable_error_timer)
        self.power_unavailable_error_timer = None

    def _cancel_power_unavailable_grace(self):
        """Power readings are valid again; cancel pending Error transition."""
        self._safe_cancel_timer(self.power_unavailable_error_timer)
        self.power_unavailable_error_timer = None

    def _begin_power_unavailable_grace(self, new_label):
        """Do not jump to Off on a brief plug dropout; schedule Error only if outage lasts."""
        if self.get_state(self.state_entity) == "Error":
            return
        if self.power_unavailable_error_timer and self.timer_running(self.power_unavailable_error_timer):
            return
        self.power_unavailable_error_timer = self.run_in(
            self._power_unavailable_error_timeout,
            self.power_unavailable_error_after_seconds,
        )
        self.log(
            f"Power sensor {new_label!r}: waiting {self.power_unavailable_error_after_seconds}s; "
            f"still bad -> Error (short dropout ignored)",
            level="WARNING",
        )

    def _power_unavailable_error_timeout(self, kwargs):
        self.power_unavailable_error_timer = None
        ps = self.get_state(self.power_sensor)
        if ps not in ("unknown", "unavailable", None):
            return
        self._transition_to_error(
            f"Power sensor unavailable >= {self.power_unavailable_error_after_seconds}s",
            error_key="power_sensor",
        )

    def _push_mobile(self, message, link=None, *, target=None):
        """Send a technical push or a late cycle reminder to its specified audience."""
        try:
            notifier = self.get_app("MobileNotifier")
            if notifier is None:
                self.log("MobileNotifier app not found - cannot push", level="WARNING")
                return
            self.create_task(notifier.notify(
                title="Dishwasher", message=message, target=self.notify_target if target is None else target, link=link,
            ))
        except Exception as e:
            self.log(f"notify failed: {e}", level="WARNING")

    def _error_merged_attributes(self, reason, error_key):
        try:
            full = self.get_state(self.state_entity, attribute="all") or {}
            existing = dict((full.get("attributes") or {}))
        except Exception:
            existing = {}
        existing["reason"] = reason
        existing["error"] = error_key
        return existing

    def _transition_to_error(self, reason, error_key="power_sensor"):
        """Long power sensor outage or fatal sensor issue — user should fix plug/HA then force_off / force_unemptied."""
        if self.get_state(self.state_entity) == "Error":
            return
        if not self._should_change_state("Error", force=True):
            return
        was_running = self.get_state(self.state_entity) == "Running"
        self.state = "Error"
        self._set_state_entity(state="Error", attributes=self._error_merged_attributes(reason, error_key), replace=True)
        self.cycle_id = None
        self.log(f"State -> Error ({reason})", level="WARNING")
        # One push per outage by construction (already-Error returns above).
        self._plug_error_pushed = True
        self._push_mobile(
            f"{reason} - cycle monitoring is blind (state -> Error). Check the plug/WiFi; "
            f"the state auto-resets to Off once power readings return."
        )
        self._reset_cycle_tracking()
        if was_running:
            self._strict_start_until_door_or_sustain = True

    def _power_changed(self, entity, attr, old, new, kwargs):
        try:
            watts = float(new or 0)
        except (ValueError, TypeError):
            self.log(f"Non-numeric power reading: {new}", level="WARNING")
            return

        self._cancel_power_unavailable_grace()
        self._record_power_reading(watts)
        self._remember_standby(watts)
        self._timer_check()
        current_state = self.get_state(self.state_entity)
        if current_state == "Error":
            self._transition_to_off("Power sensor OK after Error (verify dishwasher)", force=True)
            if self._plug_error_pushed:
                self._plug_error_pushed = False
                self._push_mobile(
                    "Power plug is reporting again - state reset to Off. A cycle may have "
                    "run unseen; verify the dishwasher."
                )
            current_state = self.get_state(self.state_entity)
        if current_state == "Error":
            return

        # Track max power and last high-power time (for drying-phase detection)
        if current_state == "Running":
            if watts > self.max_power_w:
                self.max_power_w = watts
            if watts >= 50:  # Heating/pump; used to detect "we've left the drying phase" vs "still in drying"
                self._last_high_power_time = self._now_utc()

        # Recovery: power high again after Unemptied
        if current_state == "Unemptied" and watts >= self.start_w:
            self._recover_from_false_unemptied(watts)
            return

        # High power branch (start detection)
        if watts >= self.start_w:
            self.low_power_counter = 0
            now = self._now_utc()
            armed = (
                self.door_fast_start_armed_until is not None
                and now <= self.door_fast_start_armed_until
            )
            effective_threshold = 1 if armed else self.high_power_threshold

            if current_state == "Off" and self._strict_start_until_door_or_sustain and not armed:
                # Wash finished but user had not opened the door (or plug went unavailable): ignore short plug blips
                if self._sustain_start_begin is None:
                    self._sustain_start_begin = now
                    self.log(
                        f"strict_start: need {self.start_sustain_seconds_without_door}s sustained power >= {self.start_w}W "
                        f"or door open / door-close arm before next Running",
                        level="DEBUG",
                    )
                elapsed_s = (now - self._sustain_start_begin).total_seconds()
                if elapsed_s >= self.start_sustain_seconds_without_door:
                    self.pending_start_used_fast_path = False
                    try:
                        w_sustain = float(self.get_state(self.power_sensor) or 0)
                    except (TypeError, ValueError):
                        w_sustain = 0.0
                    self._feed_off_to_running_start_candidate(w_sustain, force_commit=True)
            else:
                self.high_power_counter += 1
                if self.high_power_counter >= effective_threshold:
                    if current_state == "Off":
                        self.pending_start_used_fast_path = bool(armed)
                        self._feed_off_to_running_start_candidate(watts, force_commit=False)
                    elif current_state == "Paused":
                        # Machine resumed after door closed - restore Running in UI (confirmed programme + remaining time)
                        self._transition_to_running_from_pause()
        else:
            self.high_power_counter = 0
            if current_state == "Off" and self._sustain_start_begin is not None:
                self.log("strict_start: sustain timer reset (power dropped below start_w)", level="DEBUG")
            self._sustain_start_begin = None
            if self._start_candidate_active:
                self._maybe_schedule_start_candidate_idle(watts)

        # Low power branch (finish detection) - only while door is closed
        if current_state == "Running" and watts <= self.stop_w:
            if not self.low_power_timer:
                self.log(f"Power <= {self.stop_w}W -> may be finished, starting {self.stop_for}s timer", level="INFO")
                self.low_power_timer = self.run_in(self._confirm_finished, self.stop_for)
        elif current_state == "Running" and watts > self.stop_w:
            # Power recovered - cancel finish timer
            if self.low_power_timer:
                self._safe_cancel_timer(self.low_power_timer)
                self.low_power_timer = None
                self.log(f"Power recovered to {watts}W, cancelled finish timer", level="DEBUG")
            # Power during the dry-tail wait means the guards were premature (machine still
            # active) - drop the pending finish; detection restarts from the live signal. On an
            # end_blip programme a small reading is the machine's own end blip instead: the tail
            # stays as the fallback and the quiet that follows finishes the cycle (_confirm_finished).
            pending = getattr(self, "_dry_tail_pending", None)
            if getattr(self, "dry_tail_timer", None) is not None or pending is not None:
                if pending is not None and pending.get("end_blip") and watts < self.END_BLIP_MAX_W:
                    if not pending.get("blip_seen"):
                        pending["blip_seen"] = True
                        self.log(
                            f"End blip: {watts:.1f}W during the dry tail - the finish follows {self.stop_for}s of quiet",
                            level="INFO",
                        )
                else:
                    self._cancel_dry_tail(f"power {watts:.1f}W during dry tail - cycle still active")

    def _poll_power(self, kwargs):
        """Conditional polling"""
        current_state = self.get_state(self.state_entity)

        if current_state == "Unemptied":
            # FLAW 6 (2026-09 audit): reconciler for a missed door-open edge - the unemptied
            # watchdog is disabled by default (dishwasher.yaml: unemptied_timeout_hours: 0), so
            # without this a missed edge left the machine wedged in Unemptied forever. The
            # recorder, not power, is the arbiter: 0W here is the NORMAL steady state (a
            # finished, unemptied dishwasher), never evidence of anything on its own.
            if self._unemptied_door_edge_seen():
                self.log(
                    "Poll: Unemptied door-open edge found in history since the last handled door event - "
                    "a door event was missed",
                    level="INFO",
                )
                self._transition_to_emptied("Door opened (missed edge, found by poll)", observed=False)
                return
            # Each check is a recorder history query; Unemptied can last a day, so poll
            # every 5 min here - a missed edge is not latency-critical.
            self.poll_timer = self.run_in(self._poll_power, 300)
            return

        if current_state not in ("Running", "Paused"):
            if self.poll_timer:
                self._safe_cancel_timer(self.poll_timer)
                self.poll_timer = None
            return

        current_power_state = self.get_state(self.power_sensor)
        if current_power_state in ["unknown", "unavailable"]:
            self._handle_unavailable(self.power_sensor, None, None, current_power_state, {})
            return

        try:
            watts = float(current_power_state or 0)
        except (ValueError, TypeError):
            self._handle_unavailable(self.power_sensor, None, None, current_power_state, {})
            return

        self._power_changed(self.power_sensor, None, None, watts, {})
        self.poll_timer = self.run_in(self._poll_power, 60)

    def _tick_classify(self, kwargs):
        """Periodic classification and attribute update."""
        if self.get_state(self.state_entity) not in ("Running", "Paused"):
            self._safe_cancel_timer(self.classify_timer)
            self.classify_timer = None
            return
        self._update_running_attributes()
        self.classify_timer = self.run_in(self._tick_classify, 30)

    def _confirm_running(self, kwargs):
        """Legacy entry point; Off->Running now uses start-candidate feeds. Kept for compatibility."""
        current_power_state = self.get_state(self.power_sensor)
        if current_power_state in ["unknown", "unavailable"]:
            self.pending_start_used_fast_path = False
            self._handle_unavailable(self.power_sensor, None, None, current_power_state, {})
            return

        try:
            watts_confirm = float(current_power_state or 0)
        except (ValueError, TypeError):
            self.pending_start_used_fast_path = False
            self._handle_unavailable(self.power_sensor, None, None, current_power_state, {})
            return

        if watts_confirm >= self.start_w:
            st = self.get_state(self.state_entity)
            if st == "Off":
                self._feed_off_to_running_start_candidate(watts_confirm, force_commit=False)
            elif st == "Unemptied":
                self._recover_from_false_unemptied(watts_confirm)
            else:
                self.pending_start_used_fast_path = False
        else:
            self.pending_start_used_fast_path = False

    def _confirm_finished(self, kwargs):
        """Confirm the cycle has finished - power dropped, door still closed. Full-duration guard (no finish during drying)."""
        current_state = self.get_state(self.state_entity)

        if current_state != "Running":
            self.log(f"_confirm_finished: state is {current_state!r}, not Running - skipping", level="DEBUG")
            self.low_power_timer = None
            return

        pending = getattr(self, "_dry_tail_pending", None)
        end_blip = bool(pending and pending.get("blip_seen"))
        if getattr(self, "dry_tail_timer", None) is not None and not end_blip:
            # Finish already confirmed; the dry-tail transition is scheduled. The 60s poll
            # keeps re-arming the low-power timer during the passive dry, so this re-entry
            # is routine - never re-confirm or double-schedule. Once the end blip has been
            # seen, this quiet is what finishes the cycle ahead of the tail.
            self.log("_confirm_finished: dry tail already pending - skipping", level="DEBUG")
            self.low_power_timer = None
            return

        current_power_state = self.get_state(self.power_sensor)
        if current_power_state in ["unknown", "unavailable"]:
            self._handle_unavailable(self.power_sensor, None, None, current_power_state, {})
            return

        try:
            watts_confirm = float(current_power_state or 0)
        except (ValueError, TypeError):
            self._handle_unavailable(self.power_sensor, None, None, current_power_state, {})
            return

        if watts_confirm <= self.stop_w:
            run_min = self._get_run_duration_minutes()
            classified = self._classify_programme()
            display_prog = self._get_programme_for_display()
            guard_dur = self._get_guard_duration(tick_prog=display_prog)
            # ECO has a long drying phase (0–3 W) before the real end. Require at least
            # finish_guard_fraction (default 95%) of the guard duration so we don't trigger during
            # drying; allow real finishes that end a few min early (e.g. 230 vs 234).
            min_run_to_accept = guard_dur * self.finish_guard_fraction
            if run_min < min_run_to_accept:
                self.log(
                    f"Power-based: run {run_min:.0f}min < {min_run_to_accept:.0f}min "
                    f"({self.finish_guard_fraction*100:.0f}% of {guard_dur:.0f}min) - blocking (drying phase)",
                    level="INFO",
                )
                self.low_power_timer = None
                return
            if self._is_valid_completed_cycle():
                run_minutes_wall = run_min
                run_minutes, duration_source = self._correct_duration(run_minutes_wall)
                idle_min = run_minutes_wall - run_minutes if duration_source and run_minutes_wall > run_minutes else None
                energy_kwh = self._get_energy_used()
                # Do not transition immediately: programmes with a measured dry tail keep
                # Running until the machine's own end (see _finish_with_dry_tail); zero-tail
                # programmes and already-elapsed tails transition right here as before.
                self._finish_with_dry_tail(
                    classified=classified,
                    display_prog=display_prog,
                    guard_dur=guard_dur,
                    run_minutes=run_minutes,
                    duration_source=duration_source,
                    idle_min=idle_min,
                    energy_used=energy_kwh,
                    end_reason="low_power_detected",
                    end_blip=end_blip,
                )
            else:
                run_min = self._get_run_duration_minutes()
                energy_used = self._get_energy_used()
                self.log(
                    f"Cycle validation failed: run {run_min:.0f}min (min {self.min_cycle_minutes}), "
                    f"energy {energy_used:.2f}kWh (min {self.min_energy_kwh}) - not saving feedback",
                    level="INFO",
                )
        
        self.low_power_timer = None

    def _handle_unavailable(self, entity, attribute, old, new, kwargs):
        """Handle entity becoming unavailable or unknown."""
        if entity == self.power_sensor:
            self._begin_power_unavailable_grace(str(new))
            return
        if entity == self.state_entity:
            self.log(
                f"State entity became {new!r} — UI may be stale until entity is back",
                level="WARNING",
            )

    # ----- Who started / emptied the load, via the ActorAttribution app -----
    # get_app is resolved on every call and ActorAttribution is deliberately not a yaml
    # `dependencies:` entry: that would reload this monitor, dropping live cycle state, whenever
    # ActorAttribution reloads.

    def _attribute(self, event, at=None, user_id=None) -> dict:
        """ActorAttribution.attribute(event, at=, user_id=), or an unknown result of the same
        shape on any failure, so attribution can never break a cycle."""
        try:
            app = self.get_app("ActorAttribution")
        except Exception as e:
            self.log(f"Could not resolve ActorAttribution for event={event!r}: {e}", level="WARNING")
            return self._unknown_actor("attribution_error", at)
        if app is None:
            self.log(f"ActorAttribution app not found - cannot attribute event={event!r}", level="WARNING")
            return self._unknown_actor("attribution_app_missing", at)
        try:
            result = app.attribute(event, at=at, user_id=user_id)
        except Exception as e:
            self.log(f"ActorAttribution.attribute raised for event={event!r}: {e}", level="WARNING")
            return self._unknown_actor("attribution_error", at)
        if not isinstance(result, dict):
            self.log(f"ActorAttribution.attribute returned {type(result).__name__} for event={event!r}", level="WARNING")
            return self._unknown_actor("attribution_error", at)
        return result

    def _unknown_actor(self, reason, at=None) -> dict:
        now = self._now_utc()
        return {
            "person": None,
            "method": "unknown",
            "reason": reason,
            "people_home": [],
            "anchor": self._format_utc(at if at is not None else now),
            "evaluated_at": self._format_utc(now),
            "version": 1,
        }

    def _cycle_actor_from_state_attrs(self, attrs) -> dict:
        """The starter rebuilt from a persisted started_by/started_by_method. "" reads as unknown;
        that is how an unknown starter is published."""
        result = self._unknown_actor("restored_from_entity")
        result["person"] = attrs.get("started_by") or None
        result["method"] = attrs.get("started_by_method") or "unknown"
        if attrs.get("started_by_anchor"):
            result["anchor"] = attrs["started_by_anchor"]
        return result

    def _restored_cycle_actor(self) -> dict:
        """Starter of the cycle restored at boot: from the state entity when it carries one, else
        from the on-disk store (an HA restart erases the entity)."""
        full = self._boot_full_state_snapshot()
        attrs = (full.get("attributes") or {}) if isinstance(full, dict) else {}
        source = attrs if attrs.get("started_by_method") else self._boot_store_snapshot()
        return self._cycle_actor_from_state_attrs(source)

    def _reset_selectors(self):
        """Programme and Short back to "—" (unless the yaml keeps the last selection): normal full ECO is
        most of our cycles, so a pick left over from another run must not leak into this one."""
        if not self.reset_programme_selector_on_start:
            return
        for entity in (self.confirmed_programme_entity, self.short_entity):
            if not entity:
                continue
            try:
                self.call_service("input_select/select_option", entity_id=entity, option="—")
            except Exception as e:
                self.log(f"Could not reset {entity}: {e}", level="DEBUG")

    def _remember_standby(self, watts):
        """Keep the plug readings of the last TIMER_WINDOW_S, plus the one before that sets its level."""
        now = self._now_utc()
        points = list(self._standby_points)
        points.append((now, watts))
        cutoff = now - timedelta(seconds=self.TIMER_WINDOW_S)
        while len(points) > 1 and points[1][0] <= cutoff:
            points.pop(0)
        self._standby_points = points

    def _seed_standby_points(self):
        """The recorder's last TIMER_WINDOW_S of plug power, so a restart mid-countdown still sees the timer."""
        try:
            now = self._now_utc()
            hist = self.get_history(
                entity_id=self.power_sensor, start_time=now - timedelta(seconds=self.TIMER_WINDOW_S + 60), end_time=now
            )
            points = whist.parse_power_points(self._flatten_history(hist, self.power_sensor))
            points.sort(key=lambda x: x[0])
            self._standby_points = points
        except Exception as e:
            self.log(f"Standby power history lookup failed: {e}", level="DEBUG")

    def _timer_check(self):
        """The delay timer, from closed-door standby power while the dishwasher is Off: set once the last
        TIMER_WINDOW_S look like a countdown, gone once they idle again (and what was picked for it with
        it) or the machine leaves Off. An open door or an awake display changes nothing: people add a
        glass while the timer runs. Also republishes what an HA or AppDaemon restart left wrong."""
        published = self.get_state(self.TIMER_ENTITY)
        if published is None and self._timer_since is None:
            self._publish_timer("no timer seen")
        published_on = published == "on"
        if self.state != "Off":
            if self._timer_since is not None or published_on:
                self._timer_since = None
                self._publish_timer(f"the dishwasher is {self.state}")
            return
        if self.get_state(self.door_sensor) != "off":
            return
        now = self._now_utc()
        reading = door_history.standby_reading(
            self._standby_points, now, self.TIMER_IDLE_BELOW_W, self.TIMER_AWAKE_ABOVE_W, window_s=self.TIMER_WINDOW_S
        )
        if reading == "timer":
            if self._timer_since is None:
                self._timer_since = self._timer_close_from_history(now) or now
                self.log(f"Delay timer set at {self._format_local(self._timer_since)}", level="INFO")
            if not published_on:
                self._publish_timer("standby draws a countdown")
        elif reading == "idle" and (self._timer_since is not None or published_on):
            self._timer_since = None
            self.log("Delay timer gone: standby is idle again", level="INFO")
            self._publish_timer("standby is idle again")
            self._reset_selectors()

    def _publish_timer(self, reason):
        attrs = {"friendly_name": "Dishwasher timer", "icon": "mdi:timer-outline", "reason": reason}
        if self._timer_since is not None:
            attrs["since"] = self._format_utc(self._timer_since)
        try:
            self.set_state(
                self.TIMER_ENTITY, state="on" if self._timer_since is not None else "off", attributes=attrs, replace=True
            )
        except Exception as e:
            self.log(f"Could not publish {self.TIMER_ENTITY}: {e}", level="WARNING")

    def _load_anchor(self, now):
        """When this cycle was started: the door close that set the delay timer, read from the
        recorder's door and standby power history. Without that evidence, the last door close when
        it is at most LOAD_ANCHOR_MAX_AGE_S old; with no close in memory (e.g. a restart while the
        machine sat Off) the recorder's last real one stands in; with none, `now`. The close in
        memory is not consumed: start_time is clamped to it and it is stored with the cycle until
        the cycle's end clears it."""
        timer_close = self._timer_close_from_history(now)
        if timer_close is not None:
            self.log(f"Start attributed at the close that set the timer: {self._format_local(timer_close)}", level="INFO")
            return timer_close
        loaded_at = self.last_door_closed_at
        close_from_history = loaded_at is None
        if close_from_history:
            loaded_at = self._door_close_from_history(now)
        if loaded_at is not None and 0 <= (now - loaded_at).total_seconds() <= self.LOAD_ANCHOR_MAX_AGE_S:
            if close_from_history:
                self.log(
                    f"Start attributed at door close from history: {self._format_local(loaded_at)}",
                    level="INFO",
                )
            return loaded_at
        return now

    def _timer_close_from_history(self, now):
        """door_history.timer_set_close over the last LOAD_ANCHOR_MAX_AGE_S; None when it finds
        none or the lookup fails."""
        try:
            start = now - timedelta(seconds=self.LOAD_ANCHOR_MAX_AGE_S)
            doors = self._flatten_history(
                self.get_history(entity_id=self.door_sensor, start_time=start, end_time=now), self.door_sensor
            )
            power = whist.parse_power_points(
                self._flatten_history(
                    self.get_history(entity_id=self.power_sensor, start_time=start, end_time=now), self.power_sensor
                )
            )
            power.sort(key=lambda x: x[0])
            return door_history.timer_set_close(
                doors, power, now, self.LOAD_ANCHOR_MAX_AGE_S, idle_below_w=self.TIMER_IDLE_BELOW_W
            )
        except Exception as e:
            self.log(f"Timer-close history lookup failed: {e}", level="DEBUG")
            return None

    def _door_close_from_history(self, now):
        """The door's last real close within LOAD_ANCHOR_MAX_AGE_S before `now`, from the recorder.
        None when there is none or the lookup fails."""
        try:
            hist = self.get_history(
                entity_id=self.door_sensor,
                start_time=now - timedelta(seconds=self.LOAD_ANCHOR_MAX_AGE_S),
                end_time=now,
            )
            return door_history.last_close(
                self._flatten_history(hist, self.door_sensor), now, self.LOAD_ANCHOR_MAX_AGE_S
            )
        except Exception as e:
            self.log(f"Door-close history lookup failed: {e}", level="DEBUG")
            return None

    def _started_by_attrs(self) -> dict:
        actor = self._cycle_actor or {}
        return {
            "started_by": actor.get("person") or "",
            "started_by_method": actor.get("method") or "unknown",
            "started_by_anchor": actor.get("anchor") or "",
        }
