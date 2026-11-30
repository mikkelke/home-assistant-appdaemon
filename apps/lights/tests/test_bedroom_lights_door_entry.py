"""Regression tests for the bedroom door's temporary ceiling light."""

import unittest
from unittest.mock import MagicMock

from test_bedroom_lights_session import (
    BATH_DOOR,
    BATH_PIR,
    BED,
    BLIND,
    CEILING,
    DARK_SENSOR,
    ROOM_ACTIVE,
    SLEEP,
    make_full_app,
    make_session_app,
)
from test_bedroom_lights_wake_snooze import WAKE_SESSION, wake_state

DOOR = "binary_sensor.bedroom_door_contact"
MANUAL = "input_boolean.bedroom_lights_manual"


def make_app():
    app = make_session_app()
    app.door_entry_grace_sec = 15
    app.manual_override_entity = MANUAL
    app.toggle = MagicMock()
    for entity in (BED, CEILING, MANUAL):
        app.states[(entity, None)] = "off"
    return app


def open_door(app):
    app._on_bedroom_door_open(DOOR, "state", "off", "on", {})


class DoorEntry(unittest.TestCase):
    def test_listener_requires_a_closed_to_open_edge(self):
        app = make_full_app({"bedroom_door_sensor": DOOR})
        app.listen_state.assert_any_call(app._on_bedroom_door_open, DOOR, old="off", new="on")

    def test_open_starts_one_timer_and_vacancy_checks_wait_for_it(self):
        app = make_app()
        open_door(app)
        open_door(app)
        app.turn_on.assert_called_once_with(CEILING)
        app.run_in.assert_called_once_with(app._door_entry_expire, 15, sequence=1)

        app.states[(CEILING, None)] = "on"
        app._evaluate_lights("ROOM_STATE_PUSH")
        app._off_verify_fire({})
        self.assertFalse(app._get_effective_occupancy())
        app.turn_off.assert_not_called()

        app._door_entry_expire({"sequence": 1})
        app.turn_off.assert_called_once_with(CEILING)

    def test_real_occupancy_takes_over_and_next_vacancy_turns_the_light_off(self):
        app = make_app()
        open_door(app)
        app.states[(CEILING, None)] = "on"
        app.states[(ROOM_ACTIVE, None)] = "on"
        app._on_presence_change_session(ROOM_ACTIVE, "state", "off", "on", {})
        app.cancel_timer.assert_called_once_with("exit-timer-handle", silent=True)

        app._door_entry_expire({"sequence": 1})
        app.turn_off.assert_not_called()
        app.states[(ROOM_ACTIVE, None)] = "off"
        app._on_presence_change_session(ROOM_ACTIVE, "state", "on", "off", {})
        app.turn_off.assert_any_call(CEILING)
        app.states[(CEILING, None)] = "off"
        app._evaluate_lights("ROOM_STATE_PUSH")
        app.turn_on.assert_called_once_with(CEILING)

    def test_wall_switch_takes_ownership_and_stale_expiry_cannot_end_next_entry(self):
        app = make_app()
        open_door(app)
        app.states[(CEILING, None)] = "on"
        app._on_ceiling_lights_switch(None, {}, {})
        app.toggle.assert_called_once_with(CEILING)
        app.states[(CEILING, None)] = "off"
        app._evaluate_lights("ROOM_STATE_PUSH")
        app.turn_on.assert_called_once_with(CEILING)

        open_door(app)
        app.states[(CEILING, None)] = "on"
        app._door_entry_expire({"sequence": 1})
        app.turn_off.assert_not_called()
        app._door_entry_expire({"sequence": 2})
        app.turn_off.assert_called_once_with(CEILING)

    def test_door_open_respects_inactive_lighting_and_occupancy_guards(self):
        blocked_by = [
            {(ROOM_ACTIVE, None): "on"},
            {(ROOM_ACTIVE, None): "unknown"},
            {(BED, None): "on"},
            {(CEILING, None): "unavailable"},
            {(SLEEP, None): "on"},
            {(MANUAL, None): "on"},
            {(BLIND, "current_position"): 95},
            {(BLIND, "current_position"): None},
            {(DARK_SENSOR, None): "bright"},
            {(DARK_SENSOR, None): "unavailable"},
            {(WAKE_SESSION, "all"): wake_state()},
            {(BATH_DOOR, None): "on", (BATH_PIR, None): "on"},
            {(BATH_DOOR, None): "on", (BATH_PIR, None): "unknown"},
        ]
        for states in blocked_by:
            with self.subTest(states=states):
                app = make_app()
                app.states.update(states)
                open_door(app)
                app.turn_on.assert_not_called()
                app.run_in.assert_not_called()

    def test_new_bed_session_takes_over_the_already_lit_ceiling(self):
        app = make_app()
        open_door(app)
        app.states[(CEILING, None)] = "on"
        app.states[(ROOM_ACTIVE, None)] = "on"
        app.states[(SLEEP, None)] = "on"
        app._on_sleep_mode_on(SLEEP, "state", "off", "on", {})
        app.turn_off.assert_called_once_with(CEILING)
        self.assertEqual([call.args for call in app.turn_on.call_args_list], [(CEILING,), (BED,)])


if __name__ == "__main__":
    unittest.main()
