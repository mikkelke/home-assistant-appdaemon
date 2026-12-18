# tests/test_housemate_sleep_mode.py - HousemateSleepMode: server-side sleep booleans
# for Kristine and Claudia from household presence, phone and room sensors.
# Encodes the 2026-08-07 failure that motivated it (Kristine's phone-side helper
# pipeline dropped one edge and her sleep mode read OFF all night while the phone
# charged) as behaviour: the battery SENSOR is the source, dropouts hold state, and
# a short away blip gets a leave grace. Same __new__ + monkeypatched-callables
# harness as test_actor_attribution.py.
# Run from repo root: python3 -m unittest discover -s apps/presence/tests -q

from __future__ import annotations

import collections
import sys
import types
import unittest
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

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

import housemate_sleep_mode as hsm  # noqa: E402


NIGHT = datetime(2026, 8, 12, 22, 30)  # inside the 21:00-10:00 window
DAY = datetime(2026, 8, 12, 15, 0)
DOOR = "binary_sensor.kristines_room_door_contact"
ROOM = "sensor.kristine_ble_room"
SETTLED = {DOOR: "off", ROOM: "kristines room"}


def settle(app, p, entity, state):
    app._on_settled(entity, "state", None, state, {"person": p["key"]})


def make_person(key="kristine", **overrides):
    p = {
        "key": key,
        "person_entity": f"person.{key}",
        "battery_entity": f"sensor.{key}_battery_state",
        "settled": dict(SETTLED),
        "sleep_entity": f"input_boolean.{key}_sleep_mode",
        "helper_name": f"{key} sleep mode",
        "leave_grace_seconds": 10 * 60,
        "verdict": False,
        "person_state": "home",
        "battery_state": "charging",
        "settled_states": dict(SETTLED),
        "settled_since": NIGHT - timedelta(minutes=30),
        "battery_off_since": None,
        "away_since": None,
        "rearm_block": False,
        "expected_writes": collections.deque(),
    }
    p.update(overrides)
    return p


def make_app(*people, now=NIGHT):
    app = hsm.HousemateSleepMode.__new__(hsm.HousemateSleepMode)
    app.night_window = (dtime(21, 0), dtime(10, 0))
    app.quiet_seconds = 10 * 60
    app.unplug_seconds = 5 * 60
    app.on_battery_states = frozenset({"charging", "full"})
    app._people = {p["key"]: p for p in people}

    clock = {"now": now}
    app._clock = clock
    app._now_local = lambda: clock["now"]

    app.log_calls = []
    app.log = lambda *a, **kw: app.log_calls.append((a, kw))
    app.call_service = MagicMock()
    return app


def turn_ons(app):
    return [c for c in app.call_service.call_args_list if c[0][0] == "input_boolean/turn_on"]


def turn_offs(app):
    return [c for c in app.call_service.call_args_list if c[0][0] == "input_boolean/turn_off"]


class TurnsOnWhenSettled(unittest.TestCase):
    """The girls' ON: home + battery Charging/Full + night window + room settled
    for >= 10 min."""

    def test_home_charging_night_and_settled_turns_on(self):
        p = make_person()
        app = make_app(p)
        app._evaluate(p)
        self.assertEqual(len(turn_ons(app)), 1)
        self.assertTrue(p["verdict"])

    def test_full_battery_counts_as_plugged_in(self):
        # Real night 2026-08-11: Claudia's phone hit "Full" at 06:37 local while
        # still on the charger - Full must never read as unplugged.
        p = make_person(battery_state="full")
        app = make_app(p)
        app._evaluate(p)
        self.assertEqual(len(turn_ons(app)), 1)

    def test_recent_change_delays_on_until_the_room_settles(self):
        p = make_person(settled_since=NIGHT - timedelta(minutes=3))
        app = make_app(p)
        app._evaluate(p)
        self.assertEqual(turn_ons(app), [])
        # ...the same conditions 8 minutes later satisfy the settled gate.
        app._clock["now"] = NIGHT + timedelta(minutes=8)
        app._evaluate(p)
        self.assertEqual(len(turn_ons(app)), 1)

    def test_open_door_blocks_on(self):
        p = make_person()
        app = make_app(p)
        settle(app, p, DOOR, "on")
        app._clock["now"] = NIGHT + timedelta(hours=1)
        app._tick({})
        self.assertEqual(turn_ons(app), [])

    def test_phone_in_another_room_blocks_on(self):
        p = make_person()
        app = make_app(p)
        settle(app, p, ROOM, "Living room")
        app._clock["now"] = NIGHT + timedelta(hours=1)
        app._tick({})
        self.assertEqual(turn_ons(app), [])

    def test_required_state_matches_case_insensitively(self):
        p = make_person(settled_states={**SETTLED, ROOM: "living room"}, settled_since=None)
        app = make_app(p)
        settle(app, p, ROOM, "Kristines room")
        app._clock["now"] = NIGHT + timedelta(seconds=app.quiet_seconds)
        app._tick({})
        self.assertEqual(len(turn_ons(app)), 1)

    def test_unknown_room_cannot_establish_settled_or_sleep(self):
        for state in ("unknown", "unavailable", None):
            with self.subTest(state=state):
                p = make_person()
                app = make_app(p)
                settle(app, p, DOOR, state)
                app._clock["now"] = NIGHT + timedelta(hours=3)
                app._tick({})
                self.assertEqual(turn_ons(app), [])

    def test_unknown_breaks_the_settled_clock_and_recovery_starts_fresh(self):
        p = make_person()
        app = make_app(p)
        settle(app, p, DOOR, "unknown")
        app._clock["now"] = NIGHT + timedelta(minutes=20)
        settle(app, p, DOOR, "off")
        self.assertEqual(turn_ons(app), [])
        app._clock["now"] += timedelta(seconds=app.quiet_seconds - 1)
        app._tick({})
        self.assertEqual(turn_ons(app), [])
        app._clock["now"] += timedelta(seconds=1)
        app._tick({})
        self.assertEqual(len(turn_ons(app)), 1)

    def test_unknown_room_does_not_clear_existing_sleep(self):
        p = make_person(verdict=True)
        app = make_app(p)
        settle(app, p, DOOR, "unknown")
        app._clock["now"] += timedelta(hours=2)
        app._tick({})
        self.assertTrue(p["verdict"])
        self.assertEqual(turn_offs(app), [])

    def test_not_charging_blocks_on(self):
        p = make_person(battery_state="not charging")
        app = make_app(p)
        app._evaluate(p)
        self.assertEqual(turn_ons(app), [])

    def test_away_blocks_on(self):
        p = make_person(person_state="not_home")
        app = make_app(p)
        app._evaluate(p)
        self.assertEqual(turn_ons(app), [])

    def test_daytime_blocks_on(self):
        p = make_person(settled_since=DAY - timedelta(minutes=30))
        app = make_app(p, now=DAY)
        app._evaluate(p)
        self.assertEqual(turn_ons(app), [])


class ConservativeOff(unittest.TestCase):
    """OFF is only: unplugged >= 5 min, away >= leave-grace, away AND unplugged at
    once, or the hard morning end. Dropouts and PIR activity hold state."""

    def test_unplug_sustained_5_minutes_turns_off(self):
        p = make_person(verdict=True, battery_state="not charging",
                        battery_off_since=NIGHT - timedelta(minutes=5))
        app = make_app(p)
        app._evaluate(p)
        self.assertEqual(len(turn_offs(app)), 1)
        self.assertFalse(p["verdict"])

    def test_unplug_shorter_than_5_minutes_holds(self):
        p = make_person(verdict=True, battery_state="not charging",
                        battery_off_since=NIGHT - timedelta(minutes=3))
        app = make_app(p)
        app._evaluate(p)
        self.assertEqual(turn_offs(app), [])

    def test_replug_cancels_the_unplug_clock(self):
        p = make_person(verdict=True, battery_state="not charging",
                        battery_off_since=NIGHT - timedelta(minutes=3))
        app = make_app(p)
        app._on_battery(p["battery_entity"], "state", "Not Charging", "Charging",
                        {"person": p["key"]})
        self.assertIsNone(p["battery_off_since"])
        app._clock["now"] = NIGHT + timedelta(minutes=30)
        app._evaluate(p)
        self.assertEqual(turn_offs(app), [])

    def test_battery_dropout_is_not_an_unplug(self):
        # unknown/unavailable is what the companion sensor reads when the phone
        # sleeps hard - holding is the whole point.
        p = make_person(verdict=True)
        app = make_app(p)
        app._on_battery(p["battery_entity"], "state", "Charging", "unavailable",
                        {"person": p["key"]})
        self.assertIsNone(p["battery_off_since"])
        app._clock["now"] = NIGHT + timedelta(hours=2)
        app._evaluate(p)
        self.assertEqual(turn_offs(app), [])

    def test_tracker_blip_within_grace_does_not_clear(self):
        # Regression guard: UniFi WiFi presence can briefly report away. A
        # home -> not_home -> home blip inside the grace must not end the night.
        p = make_person(verdict=True)
        app = make_app(p)
        app._on_person(p["person_entity"], "state", "home", "not_home", {"person": p["key"]})
        self.assertIsNotNone(p["away_since"])
        app._clock["now"] = NIGHT + timedelta(minutes=3)
        app._on_person(p["person_entity"], "state", "not_home", "home", {"person": p["key"]})
        self.assertIsNone(p["away_since"])
        app._clock["now"] = NIGHT + timedelta(minutes=30)
        app._evaluate(p)
        self.assertEqual(turn_offs(app), [])

    def test_leaving_home_sustained_clears_after_grace(self):
        p = make_person(verdict=True, person_state="not_home",
                        away_since=NIGHT - timedelta(minutes=10))
        app = make_app(p)
        app._evaluate(p)
        self.assertEqual(len(turn_offs(app)), 1)

    def test_tracker_dropout_mid_grace_does_not_reset_the_clock(self):
        p = make_person(verdict=True, person_state="not_home",
                        away_since=NIGHT - timedelta(minutes=8))
        app = make_app(p)
        app._on_person(p["person_entity"], "state", "not_home", "unavailable",
                       {"person": p["key"]})
        self.assertIsNotNone(p["away_since"])
        app._clock["now"] = NIGHT + timedelta(minutes=2)
        app._evaluate(p)
        self.assertEqual(len(turn_offs(app)), 1)

    def test_hard_morning_end_at_window_close(self):
        p = make_person(verdict=True)
        app = make_app(p, now=datetime(2026, 8, 13, 10, 0))
        app._evaluate(p)
        self.assertEqual(len(turn_offs(app)), 1)

    def test_door_opening_never_clears(self):
        p = make_person(verdict=True)
        app = make_app(p)
        settle(app, p, DOOR, "on")
        settle(app, p, ROOM, "Bathroom")
        app._clock["now"] = NIGHT + timedelta(minutes=20)
        app._evaluate(p)
        self.assertEqual(turn_offs(app), [])


class AwayAndUnpluggedClearsAtOnce(unittest.TestCase):
    """Away AND observably not charging clears at once, on whichever event completes
    the pair. Each signal alone keeps its own timer, and unknown/unavailable on
    either entity is never evidence."""

    def test_away_then_unplugged_clears_on_the_battery_event(self):
        p = make_person(verdict=True)
        app = make_app(p)
        app._on_person(p["person_entity"], "state", "home", "not_home", {"person": p["key"]})
        self.assertEqual(turn_offs(app), [])  # away alone: grace timer only
        app._clock["now"] = NIGHT + timedelta(minutes=1)
        app._on_battery(p["battery_entity"], "state", "Charging", "Not Charging",
                        {"person": p["key"]})
        self.assertEqual(len(turn_offs(app)), 1)  # on the event itself, no tick
        self.assertFalse(p["verdict"])
        self.assertTrue(any(
            "left home and unplugged" in str(a) and kw.get("level") == "INFO"
            for a, kw in app.log_calls
        ))

    def test_unplugged_then_away_clears_on_the_person_event(self):
        p = make_person(verdict=True)
        app = make_app(p)
        app._on_battery(p["battery_entity"], "state", "Charging", "Not Charging",
                        {"person": p["key"]})
        self.assertEqual(turn_offs(app), [])  # unplugged alone: 5 min timer only
        app._clock["now"] = NIGHT + timedelta(minutes=1)
        app._on_person(p["person_entity"], "state", "home", "not_home", {"person": p["key"]})
        self.assertEqual(len(turn_offs(app)), 1)
        self.assertFalse(p["verdict"])

    def test_away_while_charging_holds_until_the_grace(self):
        p = make_person(verdict=True)
        app = make_app(p)
        app._on_person(p["person_entity"], "state", "home", "not_home", {"person": p["key"]})
        app._clock["now"] = NIGHT + timedelta(minutes=9)
        app._evaluate(p)
        self.assertEqual(turn_offs(app), [])
        app._clock["now"] = NIGHT + timedelta(minutes=10)
        app._evaluate(p)
        self.assertEqual(len(turn_offs(app)), 1)

    def test_away_with_battery_unavailable_holds_until_the_grace(self):
        p = make_person(verdict=True)
        app = make_app(p)
        app._on_battery(p["battery_entity"], "state", "Charging", "unavailable",
                        {"person": p["key"]})
        app._on_person(p["person_entity"], "state", "home", "not_home", {"person": p["key"]})
        self.assertEqual(turn_offs(app), [])
        app._clock["now"] = NIGHT + timedelta(minutes=9)
        app._evaluate(p)
        self.assertEqual(turn_offs(app), [])
        app._clock["now"] = NIGHT + timedelta(minutes=10)
        app._evaluate(p)
        self.assertEqual(len(turn_offs(app)), 1)

    def test_person_unavailable_with_unplugged_battery_is_not_away(self):
        p = make_person(verdict=True)
        app = make_app(p)
        app._on_person(p["person_entity"], "state", "home", "unavailable", {"person": p["key"]})
        app._on_battery(p["battery_entity"], "state", "Charging", "Not Charging",
                        {"person": p["key"]})
        self.assertEqual(turn_offs(app), [])
        app._clock["now"] = NIGHT + timedelta(minutes=4)
        app._evaluate(p)
        self.assertEqual(turn_offs(app), [])  # only the 5 min unplug timer applies
        app._clock["now"] = NIGHT + timedelta(minutes=5)
        app._evaluate(p)
        self.assertEqual(len(turn_offs(app)), 1)


class KristineNightOf20260807(unittest.TestCase):
    """The regression that motivated the app, end to end on her real timeline:
    home all evening, phone Charging from 23:30 local, room settles - her sleep
    boolean must come on and stay on until the 06:50 unplug + 5 min."""

    def test_full_night(self):
        plug_in = datetime(2026, 8, 6, 23, 30)
        # The door closes as she plugs the phone in - the settled clock starts there.
        p = make_person(battery_state="not charging", settled_since=plug_in)
        app = make_app(p, now=plug_in)

        app._on_battery(p["battery_entity"], "state", "Not Charging", "Charging",
                        {"person": p["key"]})
        self.assertEqual(turn_ons(app), [])  # room not yet settled for 10 min

        app._clock["now"] = plug_in + timedelta(minutes=9)
        app._evaluate(p)
        self.assertEqual(turn_ons(app), [])

        app._clock["now"] = plug_in + timedelta(minutes=11)
        app._evaluate(p)
        self.assertEqual(len(turn_ons(app)), 1)  # 23:41 - on for the night

        # Ticks through the night hold it on.
        for hour_offset in range(1, 7):
            app._clock["now"] = plug_in + timedelta(hours=hour_offset)
            app._evaluate(p)
        self.assertEqual(turn_offs(app), [])

        # 06:50: unplug. Clear follows 5 min later, not instantly.
        unplug = datetime(2026, 8, 7, 6, 50)
        app._clock["now"] = unplug
        app._on_battery(p["battery_entity"], "state", "Charging", "Not Charging",
                        {"person": p["key"]})
        self.assertEqual(turn_offs(app), [])
        app._clock["now"] = unplug + timedelta(minutes=5)
        app._evaluate(p)
        self.assertEqual(len(turn_offs(app)), 1)


class KristineConfirmedWake(unittest.TestCase):
    """Replay HA state edges and the periodic tick using the shipped configuration."""

    door = "binary_sensor.kristines_room_door_contact"
    window = "binary_sensor.kristines_room_window_contact"
    area = "sensor.kristines_iphone_ble_area"
    battery = "sensor.kristine_iphone_2_battery_state"
    sleep = "input_boolean.kristine_sleep_mode"

    def setUp(self):
        self.now = datetime(2026, 11, 30, 0, 15, 51)
        clock = patch.object(hsm, "monotonic", side_effect=lambda: self.now.timestamp())
        clock.start()
        self.addCleanup(clock.stop)
        self.states = {
            self.door: "off",
            self.window: "off",
            self.area: "Kristines room",
            self.battery: "Charging",
            self.sleep: "on",
            "person.kristine": "home",
            "sensor.kristine_ble_room": "Kristines room",
        }
        self.start()

    def start(self):
        config = Path(hsm.__file__).with_suffix(".yaml").read_text()
        self.app = make_app()
        self.app.args = yaml.safe_load(config)["HousemateSleepMode"]
        self.app._now_local = lambda: self.now
        self.app.get_state = lambda entity, **kw: (
            None if kw.get("attribute") else self.states.get(entity)
        )
        self.callbacks = {}
        self.app.listen_state = lambda fn, entity, **kw: self.callbacks.setdefault(entity, []).append(
            (fn, kw)
        )
        self.app.run_in = MagicMock()
        self.app.run_every = MagicMock()
        self.app.initialize()

    def change(self, entity, new):
        old = self.states.get(entity)
        self.states[entity] = new
        for fn, kwargs in self.callbacks[entity]:
            fn(entity, "state", old, new, kwargs)

    def tick_after(self, minutes):
        self.now += timedelta(minutes=minutes)
        self.app._tick({})

    def assert_asleep(self):
        self.assertTrue(self.app._people["kristine"]["verdict"])
        self.assertEqual(turn_offs(self.app), [])

    def assert_awake(self):
        self.assertFalse(self.app._people["kristine"]["verdict"])
        self.assertEqual(len(turn_offs(self.app)), 1)

    def test_dishwasher_morning_phone_stays_in_room(self):
        self.now = self.now.replace(hour=0, minute=25, second=59)
        self.change(self.battery, "Not Charging")
        # Even an eligible area cannot confirm wake behind the still-closed door.
        self.change(self.area, "Kitchen")
        self.tick_after(6)
        self.assert_asleep()
        self.change(self.area, "Kristines room")
        self.now = self.now.replace(hour=7, minute=5, second=23)
        self.app._tick({})
        self.assert_asleep()
        self.now = self.now.replace(hour=7, minute=25, second=25)
        self.change(self.battery, "Charging")
        self.now = self.now.replace(hour=7, minute=41)
        self.change(self.battery, "Not Charging")
        self.now = self.now.replace(hour=8, minute=20, second=20)
        self.change(self.door, "on")
        self.tick_after(9)
        self.assert_asleep()
        self.tick_after(1)
        self.assert_awake()

    def test_unplugging_just_after_opening_starts_full_confirmation_interval(self):
        self.change(self.door, "on")
        self.tick_after(3)
        self.change(self.battery, "Not Charging")
        self.tick_after(9)
        self.assert_asleep()
        self.tick_after(1)
        self.assert_awake()

    def test_short_bathroom_trip_cancels_pending_wake(self):
        self.change(self.battery, "Not Charging")
        self.change(self.door, "on")
        self.change(self.area, "Guest bathroom")
        self.tick_after(4)
        self.change(self.door, "off")
        self.tick_after(15)
        self.assert_asleep()

    def test_phone_moving_after_door_closes_can_confirm_wake(self):
        self.change(self.battery, "Not Charging")
        self.change(self.door, "on")
        self.change(self.door, "off")
        self.change(self.area, "Kitchen")
        self.tick_after(5)
        self.assert_awake()

    def test_summer_ventilation_and_brief_ble_hop_then_phone_in_shared_rooms(self):
        self.states.update({self.sleep: "off", self.battery: "Not Charging"})
        self.start()
        self.change(self.window, "on")
        self.change(self.door, "on")
        self.change(self.battery, "Charging")
        self.tick_after(10)
        self.assertEqual(len(turn_ons(self.app)), 1)
        self.change(self.battery, "Not Charging")
        self.tick_after(30)
        self.assert_asleep()
        self.change(self.area, "Living room")
        self.tick_after(87)
        self.assert_asleep()
        self.change(self.area, "Kitchen")
        self.now += timedelta(seconds=4)
        self.change(self.area, "Living room")
        self.tick_after(87)
        self.assert_asleep()
        self.change(self.area, "Kitchen")
        self.tick_after(3)
        self.change(self.area, "Dining room")
        self.tick_after(1)
        self.assert_asleep()
        self.tick_after(1)
        self.assert_awake()

    def test_door_and_ble_states_at_restart_are_not_fresh_wake_evidence(self):
        self.states.update({self.door: "on", self.area: "Kitchen", self.battery: "Not Charging"})
        self.start()
        self.tick_after(20)
        self.assert_asleep()

    def test_outages_break_confirmation(self):
        self.change(self.battery, "Not Charging")
        self.change(self.door, "on")
        self.change(self.area, "Kitchen")
        self.tick_after(4)
        self.change(self.area, "unknown")
        self.change(self.window, "unavailable")
        self.tick_after(12)
        self.assert_asleep()

    def test_bermuda_reappearing_in_a_shared_room_is_not_movement(self):
        self.change(self.window, "on")
        self.change(self.door, "on")
        self.change(self.battery, "Not Charging")
        self.change(self.area, "unavailable")
        self.change(self.area, "Kitchen")
        self.tick_after(10)
        self.assert_asleep()

    def test_recharging_cancels_confirmation(self):
        self.change(self.battery, "Not Charging")
        self.change(self.door, "on")
        self.change(self.area, "Dining room")
        self.tick_after(4)
        self.change(self.battery, "Charging")
        self.tick_after(30)
        self.assert_asleep()

    def test_claudia_still_wakes_on_five_minutes_unplugged(self):
        self.states.update({
            "person.claudia": "home",
            "input_boolean.claudia_sleep_mode": "on",
            "sensor.claudias_iphone_battery_state": "Charging",
        })
        self.start()
        self.change("sensor.claudias_iphone_battery_state", "Not Charging")
        self.tick_after(5)
        self.app.call_service.assert_called_once_with(
            "input_boolean/turn_off", entity_id="input_boolean.claudia_sleep_mode"
        )


    def _claudia_settled_evening(self):
        self.states.update({
            "person.claudia": "home",
            "input_boolean.claudia_sleep_mode": "off",
            "sensor.claudias_iphone_battery_state": "Charging",
            "binary_sensor.claudias_room_door_contact": "off",
            "sensor.claudia_ble_room": "Claudias Room",
            "light.claudias_room_ceiling_lights": "off",
            "light.claudias_room_string_lights": "off",
        })
        self.start()

    def claudia_ons(self):
        return [c for c in turn_ons(self.app)
                if c[1].get("entity_id") == "input_boolean.claudia_sleep_mode"]

    def test_claudia_turns_on_after_ten_settled_minutes(self):
        self._claudia_settled_evening()
        self.tick_after(9)
        self.assertEqual(self.claudia_ons(), [])
        self.tick_after(1)
        self.assertEqual(len(self.claudia_ons()), 1)

    def test_claudia_light_on_blocks_and_restarts_the_clock(self):
        self._claudia_settled_evening()
        self.tick_after(5)
        self.change("light.claudias_room_ceiling_lights", "on")
        self.tick_after(30)
        self.assertEqual(self.claudia_ons(), [])
        self.change("light.claudias_room_ceiling_lights", "off")
        self.tick_after(9)
        self.assertEqual(self.claudia_ons(), [])
        self.tick_after(1)
        self.assertEqual(len(self.claudia_ons()), 1)

    def test_entity_both_wake_signal_and_settled_uses_the_fresh_state(self):
        self.states[self.sleep] = "off"
        config = yaml.safe_load(Path(hsm.__file__).with_suffix(".yaml").read_text())
        kristine = next(c for c in config["HousemateSleepMode"]["people"]
                        if c["name"] == "kristine")
        kristine["settled"][self.door] = "off"
        self.app.args = config["HousemateSleepMode"]
        self.callbacks.clear()
        self.app.initialize()
        self.now += timedelta(minutes=11)
        self.change(self.door, "on")
        self.assertEqual(turn_ons(self.app), [])

    def test_state_is_seeded_after_every_listener_is_registered(self):
        seen = []
        original = hsm.HousemateSleepMode._seed_person

        def seed(app, p):
            seen.append(all(e in self.callbacks for e in p["settled"]))
            original(app, p)

        with patch.object(hsm.HousemateSleepMode, "_seed_person", seed):
            self.start()
        self.assertTrue(seen and all(seen))


class ElapsedAcrossDst(unittest.TestCase):
    def test_spring_forward_counts_real_seconds(self):
        import os
        import time
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Copenhagen"
        time.tzset()
        try:
            self.assertEqual(
                hsm._elapsed(datetime(2027, 3, 28, 1, 59), datetime(2027, 3, 28, 3, 0)), 60
            )
        finally:
            if old is None:
                del os.environ["TZ"]
            else:
                os.environ["TZ"] = old
            time.tzset()


class ForeignWritesAdoptedNotFought(unittest.TestCase):
    """Until automation.kristine_sleep_mode_control is disabled at deploy time it
    keeps writing her boolean; humans can too. Last-writer-wins: adopt, never
    revert - and a foreign OFF must not be flipped back on a minute later."""

    def test_own_write_is_not_treated_as_foreign(self):
        p = make_person()
        app = make_app(p)
        app._evaluate(p)  # our ON
        app._on_sleep_boolean(p["sleep_entity"], "state", "off", "on", {"person": p["key"]})
        self.assertTrue(p["verdict"])
        self.assertFalse(p["rearm_block"])

    def test_foreign_off_blocks_rearm_while_conditions_still_hold(self):
        p = make_person(verdict=True)
        app = make_app(p)
        app._on_sleep_boolean(p["sleep_entity"], "state", "on", "off", {"person": p["key"]})
        self.assertFalse(p["verdict"])
        self.assertTrue(p["rearm_block"])
        app._clock["now"] = NIGHT + timedelta(minutes=30)
        app._evaluate(p)  # home + charging + settled + night: would turn on, must not
        self.assertEqual(turn_ons(app), [])

    def test_rearm_block_releases_when_an_on_condition_breaks(self):
        p = make_person(verdict=True)
        app = make_app(p)
        app._on_sleep_boolean(p["sleep_entity"], "state", "on", "off", {"person": p["key"]})
        # Next morning she unplugs - the block releases at that natural boundary...
        app._clock["now"] = NIGHT + timedelta(hours=8)
        app._on_battery(p["battery_entity"], "state", "Charging", "Not Charging",
                        {"person": p["key"]})
        self.assertFalse(p["rearm_block"])
        # ...and the following evening arms normally.
        p["battery_state"] = "charging"
        p["settled_since"] = NIGHT + timedelta(days=1) - timedelta(minutes=30)
        app._clock["now"] = NIGHT + timedelta(days=1)
        app._evaluate(p)
        self.assertEqual(len(turn_ons(app)), 1)

    def test_foreign_on_is_adopted_and_our_off_rules_take_over(self):
        p = make_person(battery_state="not charging")
        app = make_app(p)
        app._on_sleep_boolean(p["sleep_entity"], "state", "off", "on", {"person": p["key"]})
        self.assertTrue(p["verdict"])
        self.assertIsNotNone(p["battery_off_since"])  # already-broken condition clocked
        app._clock["now"] = NIGHT + timedelta(minutes=5)
        app._evaluate(p)
        self.assertEqual(len(turn_offs(app)), 1)


class HelperCreation(unittest.TestCase):
    """Create-if-missing for the sleep booleans: checks existence first, never
    creates the same name twice (a repeat create would mint claudia_sleep_mode_2),
    verifies via re-check, retries with backoff while HA is still coming up."""

    def _app_with(self, states, people):
        app = make_app(*people)
        app.helper_retry_delays = [30, 60]
        app._created_helper_names = set()
        app.get_state = lambda entity, **kw: states.get(entity)
        app.run_in = MagicMock()
        app._create_helper_ws = MagicMock(
            side_effect=lambda name, icon: {"id": name.lower().replace(" ", "_")}
        )
        return app

    def test_missing_helper_is_created_and_verification_scheduled(self):
        claudia = make_person("claudia", helper_name="Claudia sleep mode")
        states = {}  # claudia's boolean does not exist
        app = self._app_with(states, [claudia])
        app._ensure_helpers({})
        app._create_helper_ws.assert_called_once_with("Claudia sleep mode", "mdi:sleep")
        app.run_in.assert_called_once()  # re-verify pass scheduled

    def test_existing_helper_is_left_alone(self):
        kristine = make_person("kristine", helper_name="Kristine sleep mode")
        states = {kristine["sleep_entity"]: "off"}
        app = self._app_with(states, [kristine])
        app._ensure_helpers({})
        app._create_helper_ws.assert_not_called()
        app.run_in.assert_not_called()

    def test_a_name_is_never_created_twice(self):
        claudia = make_person("claudia", helper_name="Claudia sleep mode")
        app = self._app_with({}, [claudia])
        app._ensure_helpers({})
        # AD's view still lags (entity not visible yet) - the retry must only
        # verify, not create a duplicate.
        app._ensure_helpers({"attempt": 1})
        app._create_helper_ws.assert_called_once()

    def test_retries_stop_at_the_backoff_ceiling(self):
        claudia = make_person("claudia", helper_name="Claudia sleep mode")
        app = self._app_with({}, [claudia])
        app._ensure_helpers({"attempt": 2})  # past the 2 configured delays
        app.run_in.assert_not_called()
        self.assertTrue(any("gave up" in str(a) for a, kw in app.log_calls))

    def test_unexpected_created_id_is_reported_not_deleted(self):
        claudia = make_person("claudia", helper_name="Claudias sleep mode")  # wrong name
        app = self._app_with({}, [claudia])
        app._ensure_helpers({})
        self.assertTrue(any("expected" in str(a) for a, kw in app.log_calls))


class StartupSeeding(unittest.TestCase):
    """The boolean's current state IS the verdict at init, and clocks re-seed from
    HA's last_changed - a restart mid-night must not clear or re-arm anything."""

    def _init_app(self, states):
        app = hsm.HousemateSleepMode.__new__(hsm.HousemateSleepMode)
        app.args = {
            "people": [{
                "name": "kristine",
                "person_entity": "person.kristine",
                "battery_entity": "sensor.kristine_battery_state",
                "settled": {DOOR: "off", ROOM: "Kristines room"},
                "sleep_entity": "input_boolean.kristine_sleep_mode",
                "helper_name": "Kristine sleep mode",
            }],
        }
        app.get_state = lambda entity, **kw: states.get(
            (entity, kw.get("attribute")) if kw.get("attribute") else entity
        )
        app.listen_state = MagicMock()
        app.run_in = MagicMock()
        app.run_every = MagicMock()
        app.log = MagicMock()
        app.call_service = MagicMock()
        app.initialize()
        return app

    def test_boolean_on_at_startup_is_adopted_as_verdict(self):
        app = self._init_app({
            "input_boolean.kristine_sleep_mode": "on",
            "person.kristine": "home",
            "sensor.kristine_battery_state": "Charging",
            DOOR: "off",
            ROOM: "Kristines room",
        })
        self.assertTrue(app._people["kristine"]["verdict"])
        self.assertIsNone(app._people["kristine"]["battery_off_since"])

    def test_running_unplug_clock_reseeds_from_last_changed(self):
        app = self._init_app({
            "input_boolean.kristine_sleep_mode": "on",
            "person.kristine": "home",
            "sensor.kristine_battery_state": "Not Charging",
            ("sensor.kristine_battery_state", "last_changed"): "2026-08-12T04:38:29+00:00",
            DOOR: "off",
            ROOM: "Kristines room",
        })
        self.assertIsNotNone(app._people["kristine"]["battery_off_since"])

    def test_missing_boolean_seeds_verdict_off(self):
        app = self._init_app({
            "person.kristine": "home",
            "sensor.kristine_battery_state": "Charging",
            DOOR: "off",
            ROOM: "Kristines room",
        })
        self.assertFalse(app._people["kristine"]["verdict"])

    def test_unknown_room_at_startup_does_not_seed_a_settled_interval(self):
        app = self._init_app({
            "person.kristine": "home",
            "sensor.kristine_battery_state": "Charging",
            DOOR: "unknown",
            (DOOR, "last_changed"): "2020-01-01T00:00:00+00:00",
            ROOM: "Kristines room",
        })
        p = app._people["kristine"]
        self.assertIsNone(p["settled_since"])
        self.assertFalse(app._room_settled(p, NIGHT))

    def test_settled_clock_seeds_from_the_newest_change(self):
        app = self._init_app({
            "person.kristine": "home",
            "sensor.kristine_battery_state": "Charging",
            DOOR: "off",
            (DOOR, "last_changed"): "2026-08-12T20:00:00+00:00",
            ROOM: "Kristines room",
            (ROOM, "last_changed"): "2026-08-12T20:25:00+00:00",
        })
        p = app._people["kristine"]
        self.assertEqual(p["settled_since"], hsm._parse_iso_local("2026-08-12T20:25:00+00:00"))


if __name__ == "__main__":
    unittest.main()
