"""Unit tests for the bedroom_lights bed-light session state machine."""

from __future__ import annotations

import datetime
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock

_LIGHTS_DIR = Path(__file__).resolve().parents[1]
if str(_LIGHTS_DIR) not in sys.path:
    sys.path.insert(0, str(_LIGHTS_DIR))

# bedroom_lights imports cover_util, which lives in apps/blinds
_BLINDS_DIR = Path(__file__).resolve().parents[2] / "blinds"
if str(_BLINDS_DIR) not in sys.path:
    sys.path.insert(0, str(_BLINDS_DIR))

# bedroom_lights imports room_active_read, which lives in apps/presence
_PRESENCE_DIR = Path(__file__).resolve().parents[2] / "presence"
if str(_PRESENCE_DIR) not in sys.path:
    sys.path.insert(0, str(_PRESENCE_DIR))

if "appdaemon.plugins.hass.hassapi" not in sys.modules:
    ad = types.ModuleType("appdaemon")
    plugins = types.ModuleType("appdaemon.plugins")
    hassmod = types.ModuleType("appdaemon.plugins.hass")
    hassapi = types.ModuleType("appdaemon.plugins.hass.hassapi")
    hassapi.Hass = object
    sys.modules["appdaemon"] = ad
    sys.modules["appdaemon.plugins"] = plugins
    sys.modules["appdaemon.plugins.hass"] = hassmod
    sys.modules["appdaemon.plugins.hass.hassapi"] = hassapi

import bedroom_lights  # noqa: E402

LEFT = "binary_sensor.left_bedside"
RIGHT = "binary_sensor.right_bedside"
# Published by room_active.py (apps/presence) - unions FP300 + PIR channel + bed witnesses
# with a 15s settle-off. See room_active_read.active()'s own test suite for the union/settle
# behavior itself; here it's read through room_active_read exactly as bedroom_lights.py does.
ROOM_ACTIVE = "binary_sensor.bedroom_active"
SLEEP = "input_boolean.mikkel_sleep_mode"
SESSION = "input_boolean.bedroom_bed_session"
BED = "light.bedroom_bed_lights"
CEILING = "light.bedroom_ceiling_lights"
BLIND = "cover.bedroom_blind"
DARK_SENSOR = "sensor.darkness_bedroom_bathroom"
ROOM_STATE = "sensor.room_state_bedroom_bathroom"
BATH_PIR = "binary_sensor.bathroom_pir_presence"
BATH_DOOR = "binary_sensor.bathroom_door_contact"


def _fresh_computed_at() -> str:
    """room_active_read._age_seconds compares against real wall-clock time (not the
    bedroom_lights module's own pinned `time.time()`), so the fixture's computed_at must be a
    genuinely current timestamp for the primary (non-fallback) read path to be taken."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def make_session_app(session=False, dark=True, session_exit_timer=None):
    """BedroomLights with just the state the session-machinery / decision / occupancy /
    blind methods need, without running AppDaemon's initialize()."""
    app = bedroom_lights.BedroomLights.__new__(bedroom_lights.BedroomLights)
    app.bed_lights = BED
    app.ceiling_lights = CEILING
    app.withings_in_bed_entities = [LEFT, RIGHT]
    app.bedroom_active_entity = ROOM_ACTIVE
    app.bedroom_presence_extra = []
    app.bed_session_entity = SESSION
    app.session_exit_debounce_sec = 90
    app.bathroom_door_close_grace_sec = 5
    app._vacancy_grace_timer = None
    app._door_entry_timer = None
    app._door_entry_sequence = 0
    app._off_verify_timer = None
    app.blind_closed_threshold = 95
    app.bedroom_blind_entity = BLIND
    app.mikkel_sleep_entity = SLEEP
    app.raw_bathroom_pir_sensor = BATH_PIR
    app.bathroom_door_sensor = BATH_DOOR
    app.room_state_text_entity = ROOM_STATE
    app.darkness_confirmed_sensor = DARK_SENSOR
    app.manual_override_entity = None
    app.log_level = "normal"
    app._session = session
    app._transfer_from = None
    app._ceiling_requested_until = 0.0
    app._session_exit_timer = session_exit_timer
    app._last_off_is_dark = None

    app.states = {
        (CEILING, "last_changed"): _fresh_computed_at(),
        (ROOM_ACTIVE, None): "off",
        (ROOM_ACTIVE, "computed_at"): _fresh_computed_at(),
        (LEFT, None): "off",
        (RIGHT, None): "off",
        (SLEEP, None): "off",
        (SESSION, None): "on" if session else "off",
        (BATH_PIR, None): "off",
        (BATH_DOOR, None): "off",
        (BLIND, "current_position"): 0,
        (DARK_SENSOR, None): "dark" if dark else "bright",
    }

    def get_state(entity, **kw):
        return app.states.get((entity, kw.get("attribute")))

    app.get_state = get_state
    app.log = lambda *a, **kw: None
    app.run_in = MagicMock(return_value="exit-timer-handle")
    app.cancel_timer = MagicMock()
    app.call_service = MagicMock()
    app.turn_on = MagicMock()
    app.turn_off = MagicMock()
    return app


BASE_ARGS = {
    "bed_lights": BED,
    "ceiling_lights": CEILING,
    "withings_in_bed_entities": [LEFT, RIGHT],
    "switch_device_id": "switch-device-id",
    "remote_device_id": "remote-device-id",
    "raw_bathroom_pir_sensor": BATH_PIR,
    "bathroom_door_sensor": BATH_DOOR,
    "mikkel_sleep_entity": SLEEP,
    "bedroom_blind_entity": BLIND,
    "room_state_text_entity": ROOM_STATE,
    "darkness_confirmed_sensor_entity": DARK_SENSOR,
    "bed_session_entity": SESSION,
    "verbosity_level": "normal",
}


def make_full_app(overrides=None, states=None):
    """BedroomLights with initialize() actually run (AppDaemon primitives stubbed only) -
    used solely to verify listener *registration*, since that is the real mechanism that
    keeps e.g. a Withings OFF edge from ever reaching its handler (see
    SessionListenerRegistration below)."""
    app = bedroom_lights.BedroomLights.__new__(bedroom_lights.BedroomLights)
    app.args = dict(BASE_ARGS)
    if overrides:
        app.args.update(overrides)
    app.log = MagicMock()
    app.error = MagicMock()
    app.listen_event = MagicMock()
    app.listen_state = MagicMock(return_value="listener-handle")
    app.run_in = MagicMock(return_value="timer-handle")
    app.states = dict(states or {})
    app.get_state = lambda entity, **kw: app.states.get((entity, kw.get("attribute")))
    app.initialize()
    return app


class SessionEnter(unittest.TestCase):
    def test_enter_on_withings_on_edge(self):
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "on"  # you're in the room when the mat reports weight
        app._on_withings_in_bed_on(LEFT, "state", "off", "on", {})
        self.assertTrue(app._session)
        app.call_service.assert_called_once_with("input_boolean/turn_on", entity_id=SESSION)
        app.turn_on.assert_called_once_with(BED)

    def test_enter_on_withings_unknown_to_on_edge(self):
        # Withings is cloud: the real getting-in-bed edge is often unknown->on (or
        # unavailable->on), which an old="off" listener filter silently missed
        # (user-reported 2026-07-20: in bed, ceiling stayed on, session never started).
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "on"
        app._on_withings_in_bed_on(LEFT, "state", "unknown", "on", {})
        self.assertTrue(app._session)

    def test_no_enter_on_withings_when_room_empty(self):
        # A stale cloud reconnect reporting "on" after you've left must not relight an
        # empty bed - the room-active presence guard blocks it.
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "off"
        app._on_withings_in_bed_on(LEFT, "state", "unavailable", "on", {})
        self.assertFalse(app._session)
        app.call_service.assert_not_called()

    def test_enter_on_sleep_mode_on_edge(self):
        app = make_session_app(session=False, dark=True)
        app._on_sleep_mode_on(SLEEP, "state", "off", "on", {})
        self.assertTrue(app._session)
        app.call_service.assert_called_once_with("input_boolean/turn_on", entity_id=SESSION)

    def test_enter_on_manual_bed_on_while_dark(self):
        app = make_session_app(session=False, dark=True)
        app._on_bed_lights_on_manual(BED, "state", "off", "on", {})
        self.assertTrue(app._session)
        app.call_service.assert_called_once_with("input_boolean/turn_on", entity_id=SESSION)

    def test_no_enter_on_manual_bed_on_while_bright(self):
        app = make_session_app(session=False, dark=False)
        app._on_bed_lights_on_manual(BED, "state", "off", "on", {})
        self.assertFalse(app._session)
        app.call_service.assert_not_called()

    def test_no_enter_on_manual_bed_on_while_already_in_session(self):
        app = make_session_app(session=True, dark=True)
        app.call_service.reset_mock()
        app._on_bed_lights_on_manual(BED, "state", "off", "on", {})
        self.assertTrue(app._session)
        app.call_service.assert_not_called()  # already on -> _set_session's no-op guard

    def test_withings_off_alone_does_not_end_active_session(self):
        """Withings' OFF edge is ignored forever - nothing in the running state machine
        reacts to it. Room-active presence "on" holds occupancy independent of the session
        too."""
        app = make_session_app(session=True, dark=True)
        app.states[(LEFT, None)] = "off"
        app.states[(RIGHT, None)] = "off"
        app.states[(ROOM_ACTIVE, None)] = "on"
        app.call_service.reset_mock()
        app._evaluate_lights("NEUTRAL")
        self.assertTrue(app._session)
        app.call_service.assert_not_called()


class SessionListenerRegistration(unittest.TestCase):
    """The session-START listeners register on new="on" ONLY (no old="off" filter): Withings
    is a cloud sensor that constantly passes through unknown/unavailable, so the real
    getting-in-bed edge is usually unknown->on or unavailable->on. An old="off" filter would
    silently drop it (user-reported 2026-07-20). This verifies the registration."""

    def setUp(self):
        self.app = make_full_app()

    def _reg(self, callback):
        return [
            c for c in self.app.listen_state.call_args_list
            if c.args and c.args[0] == callback
        ]

    def test_withings_registered_to_on_no_old_filter(self):
        for ent in (LEFT, RIGHT):
            calls = [c for c in self._reg(self.app._on_withings_in_bed_on) if c.args[1] == ent]
            self.assertEqual(len(calls), 1)
            self.assertNotIn("old", calls[0].kwargs)  # any -> on, not just off -> on
            self.assertEqual(calls[0].kwargs.get("new"), "on")

    def test_sleep_mode_registered_to_on_no_old_filter(self):
        calls = self._reg(self.app._on_sleep_mode_on)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[1], SLEEP)
        self.assertNotIn("old", calls[0].kwargs)
        self.assertEqual(calls[0].kwargs.get("new"), "on")

    def test_bed_lights_manual_registered_to_on_no_old_filter(self):
        calls = self._reg(self.app._on_bed_lights_on_manual)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[1], BED)
        self.assertNotIn("old", calls[0].kwargs)
        self.assertEqual(calls[0].kwargs.get("new"), "on")

    def test_presence_registered_both_edges(self):
        calls = self._reg(self.app._on_presence_change_session)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[1], ROOM_ACTIVE)
        self.assertNotIn("old", calls[0].kwargs)
        self.assertNotIn("new", calls[0].kwargs)


class SessionExit(unittest.TestCase):
    def test_room_active_off_arms_exit_timer_when_session_active(self):
        app = make_session_app(session=True)
        app._on_presence_change_session(ROOM_ACTIVE, "state", "on", "off", {})
        app.run_in.assert_called_once_with(app._session_exit_fire, 90)
        self.assertEqual(app._session_exit_timer, "exit-timer-handle")

    def test_room_active_off_no_timer_when_session_inactive(self):
        app = make_session_app(session=False)
        app._on_presence_change_session(ROOM_ACTIVE, "state", "on", "off", {})
        app.run_in.assert_not_called()
        self.assertIsNone(app._session_exit_timer)

    def test_room_active_off_while_sleep_on_no_timer(self):
        app = make_session_app(session=True)
        app.states[(SLEEP, None)] = "on"
        app._on_presence_change_session(ROOM_ACTIVE, "state", "on", "off", {})
        app.run_in.assert_not_called()
        self.assertIsNone(app._session_exit_timer)

    def test_room_active_unavailable_no_timer(self):
        app = make_session_app(session=True)
        app._on_presence_change_session(ROOM_ACTIVE, "state", "on", "unavailable", {})
        app.run_in.assert_not_called()
        self.assertIsNone(app._session_exit_timer)

    def test_timer_fire_ends_session_when_still_clear(self):
        app = make_session_app(session=True, session_exit_timer="handle")
        app.states[(ROOM_ACTIVE, None)] = "off"
        app._session_exit_fire({})
        self.assertIsNone(app._session_exit_timer)
        self.assertFalse(app._session)
        app.call_service.assert_called_once_with("input_boolean/turn_off", entity_id=SESSION)

    def test_presence_returns_before_fire_cancels_and_holds(self):
        app = make_session_app(session=True, session_exit_timer="handle")
        app._on_presence_change_session(ROOM_ACTIVE, "state", "off", "on", {})
        app.cancel_timer.assert_called_once_with("handle")
        self.assertIsNone(app._session_exit_timer)
        self.assertTrue(app._session)

    def test_fire_is_noop_if_presence_already_returned(self):
        # Also covers what the old capped live-witness hold used to protect against: a bed
        # witness reads "on" here would mean binary_sensor.bedroom_active reads "on" too (it
        # unions the bed witnesses in - see room_active.py), so presence is already back and
        # the fire is a no-op regardless of how it got here.
        app = make_session_app(session=True, session_exit_timer="handle")
        app.states[(ROOM_ACTIVE, None)] = "on"  # presence came back, timer just never got cancelled
        app._session_exit_fire({})
        self.assertTrue(app._session)
        app.call_service.assert_not_called()

    def test_fire_is_noop_if_sleep_mode_started(self):
        app = make_session_app(session=True, session_exit_timer="handle")
        app.states[(ROOM_ACTIVE, None)] = "off"
        app.states[(SLEEP, None)] = "on"
        app._session_exit_fire({})
        self.assertTrue(app._session)
        app.call_service.assert_not_called()


class SessionEntryArmsExitIfPresenceAlreadyClear(unittest.TestCase):
    """Latent-bug fix: a session started while presence is already not present
    (sleep-mode-on, or a reconciled session at restart) must arm its own exit timer
    immediately - otherwise no future off-edge will ever arrive to arm one, and the session
    could never end."""

    def test_sleep_mode_on_with_presence_already_off_arms_exit(self):
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "off"
        app._on_sleep_mode_on(SLEEP, "state", "off", "on", {})
        self.assertTrue(app._session)
        app.run_in.assert_called_once_with(app._session_exit_fire, app.session_exit_debounce_sec)
        self.assertIsNotNone(app._session_exit_timer)

    def test_sleep_mode_on_with_presence_on_does_not_arm_exit(self):
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "on"
        app._on_sleep_mode_on(SLEEP, "state", "off", "on", {})
        self.assertTrue(app._session)
        app.run_in.assert_not_called()
        self.assertIsNone(app._session_exit_timer)

    def test_reconcile_with_withings_and_presence_off_arms_exit(self):
        app = make_session_app(session=False)
        app.states[(SESSION, None)] = "off"
        app.states[(ROOM_ACTIVE, None)] = "off"
        app.states[(LEFT, None)] = "on"
        app._reconcile_session()
        self.assertTrue(app._session)
        app.run_in.assert_called_once_with(app._session_exit_fire, app.session_exit_debounce_sec)

    def test_reconcile_with_presence_on_does_not_arm_exit(self):
        app = make_session_app(session=False)
        app.states[(SESSION, None)] = "off"
        app.states[(ROOM_ACTIVE, None)] = "on"
        app.states[(LEFT, None)] = "on"
        app._reconcile_session()
        self.assertTrue(app._session)
        app.run_in.assert_not_called()

    def test_reconcile_with_sleep_on_does_not_arm_exit(self):
        # sleep_on already blocks the exit path entirely (_is_sleep_mode_active), no timer needed.
        app = make_session_app(session=False)
        app.states[(SESSION, None)] = "off"
        app.states[(ROOM_ACTIVE, None)] = "off"
        app.states[(SLEEP, None)] = "on"
        app._reconcile_session()
        self.assertTrue(app._session)
        app.run_in.assert_not_called()


class SessionAfterReinit(unittest.TestCase):
    def test_persisted_session_holds_before_the_initial_check(self):
        app = make_full_app(states={
            (SESSION, None): "on",
            (ROOM_ACTIVE, None): "on",
            (ROOM_ACTIVE, "computed_at"): _fresh_computed_at(),
            (LEFT, None): "on",
            (BED, None): "on",
            (DARK_SENSOR, None): "dark",
            (BLIND, "current_position"): 0,
        })
        self.assertTrue(app._session)
        app.turn_on = MagicMock()
        app.turn_off = MagicMock()
        app.call_service = MagicMock()
        app._evaluate_lights("ROOM_STATE_PUSH")
        app.turn_on.assert_not_called()


class LightDecision(unittest.TestCase):
    def test_manual_ceiling_during_session_survives_sensor_updates_and_reload(self):
        for bed in ("on", "off"):
            with self.subTest(bed=bed):
                app = make_session_app(session=True, dark=True)
                app.states[(CEILING, None)] = "on"
                app.states[(BED, None)] = bed
                app.states[(ROOM_ACTIVE, None)] = "on"
                app._session = False
                app._initial_check()
                app._on_bathroom_door_change(BATH_DOOR, "state", "off", "on", {})
                for trigger in ("BATHROOM_PIR_CHANGE", "PRESENCE_ON"):
                    app._evaluate_lights(trigger)
                app.turn_off.assert_not_called()
                app.turn_on.assert_not_called()

                app.states[(ROOM_ACTIVE, None)] = "off"
                app._on_presence_change_session(ROOM_ACTIVE, "state", "on", "off", {})
                app._session_exit_fire({})
                self.assertFalse(app._session)
                app.turn_off.assert_any_call(CEILING)
                app.turn_off.assert_any_call(BED)
                self.assertIsNotNone(app._off_verify_timer)

    def test_new_session_discovered_on_reload_transfers_existing_ceiling(self):
        app = make_session_app()
        app.states[(CEILING, None)] = "on"
        app.states[(LEFT, None)] = "on"
        app._reconcile_session()
        app.states[(SESSION, None)] = "on"
        app._initial_check()
        app.turn_off.assert_called_once_with(CEILING)

    def test_retry_only_while_original_ceiling_still_on(self):
        app = make_session_app()
        app.states[(CEILING, None)] = "on"
        app.turn_off.return_value = {"success": False}
        app._enter_session("withings in-bed")
        app._evaluate_lights("PRESENCE_ON")
        self.assertEqual(app.turn_off.call_count, 2)
        app.states[(CEILING, "last_changed")] = _fresh_computed_at()
        app._evaluate_lights("BATHROOM_DOOR")
        self.assertEqual(app.turn_off.call_count, 2)

    def test_delayed_automatic_ceiling_report_transfers(self):
        app = make_session_app()
        app.states[(ROOM_ACTIVE, None)] = "on"
        app.states[(CEILING, None)] = "off"
        app._evaluate_lights("PRESENCE_ON")
        app.turn_on.assert_called_once_with(CEILING)
        app._enter_session("withings in-bed")
        app.states[(CEILING, None)] = "on"
        app.states[(CEILING, "last_changed")] = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=4)
        ).isoformat()
        app._evaluate_lights("BATHROOM_DOOR")
        app.turn_off.assert_called_once_with(CEILING)

    def test_session_start_turns_bed_on_ceiling_off(self):
        app = make_session_app(session=False, dark=True)
        app.states[(CEILING, None)] = "on"
        app.states[(ROOM_ACTIVE, None)] = "on"
        app._on_withings_in_bed_on(LEFT, "state", "off", "on", {})
        app.turn_off.assert_called_once_with(CEILING)
        app.turn_on.assert_called_once_with(BED)

    def test_session_ended_turns_ceiling_on_bed_off(self):
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "on"  # occupied without relying on the session itself
        app.states[(BED, None)] = "on"
        app._evaluate_lights("TEST")
        app.turn_off.assert_called_once_with(BED)
        app.turn_on.assert_called_once_with(CEILING)

    def test_blind_closed_at_99_blocks_auto_on(self):
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "on"
        app.states[(BLIND, "current_position")] = 99
        app._evaluate_lights("TEST")
        app.turn_on.assert_not_called()
        app.turn_off.assert_not_called()

    def test_blind_at_94_does_not_block_auto_on(self):
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "on"
        app.states[(BLIND, "current_position")] = 94
        app._evaluate_lights("TEST")
        app.turn_on.assert_called_once_with(CEILING)

    def test_ceiling_already_on_follows_to_bed_despite_sleep_mode(self):
        # 2026-08-20: sleep mode can auto-arm in the SAME instant a body sensor
        # starts the session (phone already charging at bedtime) - the ceiling was
        # already lit from getting ready, and the sleep-mode no-auto-on gate below
        # must not strand it there. Re-pointing existing light is not the same as
        # conjuring new light in a dark/private room.
        app = make_session_app(session=False, dark=True)
        app.states[(CEILING, None)] = "on"
        app.states[(SLEEP, None)] = "on"
        app.states[(ROOM_ACTIVE, None)] = "on"
        app._on_withings_in_bed_on(LEFT, "state", "off", "on", {})
        app.turn_off.assert_called_once_with(CEILING)
        app.turn_on.assert_called_once_with(BED)

    def test_ceiling_already_on_follows_to_bed_despite_blind_closed(self):
        app = make_session_app(session=False, dark=True)
        app.states[(CEILING, None)] = "on"
        app.states[(BLIND, "current_position")] = 100
        app.states[(ROOM_ACTIVE, None)] = "on"
        app._on_withings_in_bed_on(LEFT, "state", "off", "on", {})
        app.turn_off.assert_called_once_with(CEILING)
        app.turn_on.assert_called_once_with(BED)

    def test_no_swap_when_ceiling_already_off_and_sleep_mode_on(self):
        # The fix only re-points an ALREADY-LIT room. With the ceiling already off,
        # sleep mode's no-auto-on gate must still hold - no new light from darkness.
        app = make_session_app(session=True, dark=True)
        app.states[(SLEEP, None)] = "on"
        app._evaluate_lights("TEST")
        app.turn_on.assert_not_called()
        app.turn_off.assert_not_called()

    def test_no_swap_when_session_not_active_even_if_ceiling_on_and_sleep_mode(self):
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "on"
        app.states[(CEILING, None)] = "on"
        app.states[(SLEEP, None)] = "on"
        app._evaluate_lights("TEST")
        app.turn_on.assert_not_called()
        app.turn_off.assert_not_called()

    def test_ceiling_swap_does_not_redundantly_call_turn_on_if_bed_already_on(self):
        app = make_session_app(session=False, dark=True)
        app.states[(CEILING, None)] = "on"
        app.states[(BED, None)] = "on"
        app.states[(SLEEP, None)] = "on"
        app.states[(ROOM_ACTIVE, None)] = "on"
        app._on_withings_in_bed_on(LEFT, "state", "off", "on", {})
        app.turn_off.assert_called_once_with(CEILING)
        app.turn_on.assert_not_called()


class BathroomDoorGrace(unittest.TestCase):
    # 2026-08-20: closing the bathroom door dropped bathroom-PIR's contribution to
    # occupancy instantly; if room-active presence hadn't yet confirmed bedroom presence,
    # occupancy fell to zero and both lights died in the same second - observed 4x on 08-19.

    def test_close_with_no_other_occupancy_arms_grace_not_immediate_off(self):
        app = make_session_app(session=False, dark=True)
        app.states[(CEILING, None)] = "on"  # would be killed immediately pre-fix
        app._on_bathroom_door_change(BATH_DOOR, "state", "on", "off", {})
        app.run_in.assert_called_once()
        app.turn_off.assert_not_called()

    def test_close_with_presence_still_on_evaluates_normally_no_grace(self):
        app = make_session_app(session=False, dark=True)
        app.states[(ROOM_ACTIVE, None)] = "on"
        app._on_bathroom_door_change(BATH_DOOR, "state", "on", "off", {})
        app.run_in.assert_not_called()

    def test_grace_fire_confirms_vacancy_turns_off(self):
        app = make_session_app(session=False, dark=True)
        app.states[(CEILING, None)] = "on"
        app._arm_vacancy_grace()
        app._vacancy_grace_fire({})
        app.turn_off.assert_any_call(CEILING)

    def test_grace_fire_noop_if_presence_recovered_before_it_fires(self):
        app = make_session_app(session=False, dark=True)
        app.states[(CEILING, None)] = "on"
        app._arm_vacancy_grace()
        app.states[(ROOM_ACTIVE, None)] = "on"  # confirmed before the timer fires
        app._vacancy_grace_fire({})
        app.turn_off.assert_not_called()

    def test_door_reopen_cancels_pending_grace(self):
        app = make_session_app(session=False, dark=True)
        app._vacancy_grace_timer = "pending-handle"
        app._on_bathroom_door_change(BATH_DOOR, "state", "off", "on", {})
        app.cancel_timer.assert_called_once_with("pending-handle")
        self.assertIsNone(app._vacancy_grace_timer)


class BlindClosedThreshold(unittest.TestCase):
    def test_pos_99_with_threshold_95_is_closed(self):
        app = make_session_app()
        app.states[(BLIND, "current_position")] = 99
        self.assertTrue(app._is_blind_closed())

    def test_pos_94_with_threshold_95_is_not_closed(self):
        app = make_session_app()
        app.states[(BLIND, "current_position")] = 94
        self.assertFalse(app._is_blind_closed())


class EffectiveOccupancy(unittest.TestCase):
    def test_true_via_room_active(self):
        app = make_session_app(session=False)
        app.states[(ROOM_ACTIVE, None)] = "on"
        self.assertTrue(app._get_effective_occupancy())

    def test_true_via_bathroom(self):
        app = make_session_app(session=False)
        app.states[(BATH_DOOR, None)] = "on"
        app.states[(BATH_PIR, None)] = "on"
        self.assertTrue(app._get_effective_occupancy())

    def test_true_via_session(self):
        app = make_session_app(session=True)
        self.assertTrue(app._get_effective_occupancy())

    def test_false_when_all_clear(self):
        app = make_session_app(session=False)
        self.assertFalse(app._get_effective_occupancy())

    def test_true_when_room_active_read_has_no_opinion(self):
        # room_active_read.active() returns None when the published entity is missing/stale
        # AND the fallback recompute can't determine anything either - bedroom_lights biases
        # that toward "occupied" (never toward "empty"), same philosophy as the reader itself.
        app = make_session_app(session=False)
        del app.states[(ROOM_ACTIVE, None)]
        del app.states[(ROOM_ACTIVE, "computed_at")]

        def get_app(name):
            return None  # RoomActive not loaded -> _fallback also returns None

        app.get_app = get_app
        self.assertTrue(app._get_effective_occupancy())


FIXED_NOW = 1_800_000_000.0


def _iso(seconds_ago: float) -> str:
    return datetime.datetime.fromtimestamp(
        FIXED_NOW - seconds_ago, tz=datetime.timezone.utc
    ).isoformat()


class ReconcileSession(unittest.TestCase):
    """Restart-safe rebuild of self._session. time.time() is pinned to FIXED_NOW (the
    bedroom_lights module's own `time` name, not the real global module) so the
    last_changed-vs-debounce math is deterministic regardless of wall clock/timezone."""

    def setUp(self):
        self._real_time = bedroom_lights.time
        bedroom_lights.time = types.SimpleNamespace(time=lambda: FIXED_NOW)
        self.addCleanup(self._restore_time)

    def _restore_time(self):
        bedroom_lights.time = self._real_time

    def _app(self, *, persisted, room_on, withings=False, sleep_on=False, last_changed=None):
        app = make_session_app(session=False)
        app.states[(SESSION, None)] = "on" if persisted else "off"
        app.states[(ROOM_ACTIVE, None)] = "on" if room_on else "off"
        app.states[(LEFT, None)] = "on" if withings else "off"
        app.states[(SLEEP, None)] = "on" if sleep_on else "off"
        if last_changed is not None:
            app.states[(ROOM_ACTIVE, "last_changed")] = last_changed
        return app

    def test_persisted_on_room_active_on_stays_on(self):
        app = self._app(persisted=True, room_on=True)
        app._reconcile_session()
        self.assertTrue(app._session)
        app.call_service.assert_not_called()

    def test_persisted_on_room_active_off_beyond_debounce_goes_off(self):
        app = self._app(persisted=True, room_on=False, last_changed=_iso(200))
        app._reconcile_session()
        self.assertFalse(app._session)
        app.call_service.assert_called_once_with("input_boolean/turn_off", entity_id=SESSION)

    def test_persisted_on_room_active_off_recent_stays_on(self):
        app = self._app(persisted=True, room_on=False, last_changed=_iso(10))
        app._reconcile_session()
        self.assertTrue(app._session)
        app.call_service.assert_not_called()

    def test_persisted_off_sleep_on_turns_on(self):
        app = self._app(persisted=False, room_on=False, sleep_on=True)
        app._reconcile_session()
        self.assertTrue(app._session)
        app.call_service.assert_called_once_with("input_boolean/turn_on", entity_id=SESSION)

    def test_persisted_off_withings_on_turns_on(self):
        app = self._app(persisted=False, room_on=False, withings=True)
        app._reconcile_session()
        self.assertTrue(app._session)
        app.call_service.assert_called_once_with("input_boolean/turn_on", entity_id=SESSION)

    def test_all_clear_stays_off(self):
        app = self._app(persisted=False, room_on=False)
        app._reconcile_session()
        self.assertFalse(app._session)
        app.call_service.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class OffVerify(unittest.TestCase):
    def _app_after_off(self):
        app = make_session_app(session=False, dark=True)
        app.states[(CEILING, None)] = "on"
        app._evaluate_lights("TEST")
        app.turn_off.assert_any_call(CEILING)
        app.run_in.assert_called_once_with(app._off_verify_fire, bedroom_lights.OFF_VERIFY_SEC)
        app.turn_off.reset_mock()
        app._off_verify_timer = "exit-timer-handle"
        return app

    def test_light_back_on_and_room_empty_turns_off_again_once(self):
        app = self._app_after_off()
        app._off_verify_fire({})
        app.turn_off.assert_any_call(CEILING)
        app.turn_off.assert_any_call(BED)
        self.assertIsNone(app._off_verify_timer)
        self.assertEqual(app.run_in.call_count, 1)

    def test_room_occupied_again_leaves_light_alone(self):
        app = self._app_after_off()
        app.states[(ROOM_ACTIVE, None)] = "on"
        app._off_verify_fire({})
        app.turn_off.assert_not_called()

    def test_light_stayed_off_does_nothing(self):
        app = self._app_after_off()
        app.states[(CEILING, None)] = "off"
        app._off_verify_fire({})
        app.turn_off.assert_not_called()

    def test_no_off_sent_arms_nothing(self):
        app = make_session_app(session=False, dark=True)
        app._evaluate_lights("TEST")
        app.turn_off.assert_not_called()
        app.run_in.assert_not_called()
