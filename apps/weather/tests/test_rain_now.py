"""RainNow: binary_sensor.raining, the one "is it raining now" of the house.

The station counts water in 0.1 mm steps and reports ~10 minutes of it as mm/h: 0.6 is one step,
1.2 is two. These tests pin that a lone step is not rain (2026-12-24 21:49 set off the terrace-door
alert on a dry evening), that a shower survives its lulls, and that rain ends 10 min after the
rate does. The station's rain contact plays no part: it fires on any impact and stays on an hour.
"""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import yaml

_WEATHER_DIR = Path(__file__).resolve().parents[1]
APPS = _WEATHER_DIR.parent
if str(_WEATHER_DIR) not in sys.path:
    sys.path.insert(0, str(_WEATHER_DIR))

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

import rain_now as rn  # noqa: E402

CONFIG = yaml.safe_load((_WEATHER_DIR / "rain_now.yaml").read_text())["RainNow"]
ENTITY = CONFIG["entity"]
CONTACT = "binary_sensor.gw2000a_rain_state_piezo"
RATE = CONFIG["rate_entity"]


class Rule(unittest.TestCase):
    def test_a_lone_step_is_not_rain(self):
        self.assertEqual(rn.apply_rain(0.6, False, 0), (False, "a single 0.1 mm, ignored"))

    def test_two_steps_are_rain(self):
        self.assertEqual(rn.apply_rain(1.2, False, 0), (True, "measured 1.2 mm/h"))

    def test_a_lone_step_keeps_rain_going(self):
        self.assertEqual(rn.apply_rain(0.6, True, 0), (True, "measured 0.6 mm/h"))

    def test_rain_bridges_a_lull_and_then_ends(self):
        self.assertEqual(rn.apply_rain(0.0, True, 599), (True, "rain measured within the last 10 min"))
        self.assertEqual(rn.apply_rain(0.0, True, 600), (False, "dry"))

    def test_an_unreadable_rate_never_starts_rain_and_ends_it_after_the_hold(self):
        self.assertEqual(rn.apply_rain(None, False, 0), (False, "rain rate unreadable"))
        self.assertTrue(rn.apply_rain(None, True, 599)[0])
        self.assertEqual(rn.apply_rain(None, True, 600), (False, "rain rate unreadable"))

    def test_the_yaml_sits_between_the_sensor_steps(self):
        self.assertTrue(0.6 < CONFIG["rate_start_mmh"] <= 1.2)
        self.assertTrue(0 < CONFIG["rate_min_mmh"] <= 0.6)


def make_app(states=None, **overrides):
    """RainNow through its REAL initialize() with the real yaml, against a faked AD surface in
    which set_state writes into the same state dict get_state reads, as HA does."""
    app = rn.RainNow.__new__(rn.RainNow)
    app.args = {**CONFIG, **overrides}
    app._states = dict(states or {})
    app.get_state = lambda entity, attribute=None, **kw: (
        None if attribute is not None else app._states.get(entity)
    )
    app.listened = []
    app.listen_state = lambda cb, entity, **kw: app.listened.append((cb.__name__, entity))
    app.events = []
    app.listen_event = lambda cb, event_name, **kw: app.events.append(event_name)
    app.scheduled = []
    app.run_every = lambda cb, start, interval, **kw: app.scheduled.append((cb.__name__, start, interval))
    app.published = []
    app.publish_options = []
    app.fail_publish = False

    def set_state(entity, state=None, attributes=None, replace=False, **kw):
        if app.fail_publish:
            raise RuntimeError("HA unreachable")
        app.published.append((entity, state, dict(attributes), replace))
        app.publish_options.append(kw)
        app._states[entity] = state

    app.set_state = set_state
    app.logged = []
    app.log = lambda msg, *a, **kw: app.logged.append((msg, kw.get("level")))
    app.clock = 1_000_000.0
    patcher = mock.patch.object(rn.time, "monotonic", lambda: app.clock)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    app.initialize()
    return app


def dry():
    return {RATE: "0.0"}


def set_rate(app, rate):
    """Change the rate in the fake HA and deliver the event the way AppDaemon would."""
    app._states[RATE] = rate
    app._on_source(RATE, None, None, rate, {})


def pass_minutes(app, minutes):
    for _ in range(minutes):
        app.clock += 60
        app._tick({})


def now_state(app):
    return app._states[ENTITY]


def last_attributes(app):
    return app.published[-1][2]


class PublishedEntity(unittest.TestCase):
    def test_a_dry_start_publishes_off_with_its_evidence(self):
        app = make_app(dry())
        self.assertEqual(len(app.published), 1)
        entity, state, attributes, replace = app.published[0]
        self.assertEqual((entity, state, replace), ("binary_sensor.raining", "off", True))
        self.assertEqual(
            attributes,
            {
                "friendly_name": "Raining",
                "device_class": "moisture",
                "icon": "mdi:weather-rainy",
                "reason": "dry",
                "rate_mmh": 0.0,
            },
        )

    def test_the_entity_is_new_after_every_ha_restart_so_no_existence_check(self):
        app = make_app(dry())
        self.assertEqual(app.publish_options, [{"check_existence": False}])

    def test_a_measured_start_publishes_on(self):
        app = make_app({RATE: "1.2"})
        self.assertEqual(now_state(app), "on")
        self.assertEqual(last_attributes(app)["reason"], "measured 1.2 mm/h")
        self.assertEqual(last_attributes(app)["rate_mmh"], 1.2)

    def test_missing_or_unavailable_sources_are_not_rain(self):
        for states in ({}, {RATE: "unavailable"}, {RATE: "unknown"}):
            with self.subTest(states=states):
                app = make_app(states)
                self.assertEqual(now_state(app), "off")
                self.assertEqual(last_attributes(app)["reason"], "rain rate unreadable")
                self.assertIsNone(last_attributes(app)["rate_mmh"])

    def test_the_rate_is_listened_to_and_a_tick_is_scheduled(self):
        app = make_app(dry())
        self.assertEqual(app.listened, [("_on_source", RATE)])
        self.assertEqual(app.scheduled, [("_tick", "now+60", 60)])

    def test_the_entity_and_sources_come_from_the_yaml(self):
        app = make_app(
            {"sensor.den_rate": "3.0"},
            entity="binary_sensor.den_raining",
            rate_entity="sensor.den_rate",
            rate_start_mmh=3.0,
        )
        self.assertEqual(app.published[0][0], "binary_sensor.den_raining")
        self.assertEqual(app.published[0][1], "on")
        self.assertEqual(app.listened, [("_on_source", "sensor.den_rate")])


class EpisodesThroughEvents(unittest.TestCase):
    """The same rule on every entry point: init seed, rate events and the periodic re-pull."""

    def test_the_christmas_eve_false_alarm(self):
        """2026-12-24: single steps at 17:14 and 21:49, hours apart, with the contact on."""
        app = make_app({**dry(), CONTACT: "on"})
        for _ in range(2):
            set_rate(app, "0.6")
            pass_minutes(app, 9)
            set_rate(app, "0.0")
            pass_minutes(app, 240)
        self.assertEqual({state for _, state, _, _ in app.published}, {"off"})

    def test_a_whole_shower(self):
        app = make_app(dry())
        set_rate(app, "0.6")
        self.assertEqual(now_state(app), "off")
        set_rate(app, "3.6")
        self.assertEqual(now_state(app), "on")
        set_rate(app, "0.0")
        pass_minutes(app, 9)
        self.assertEqual(now_state(app), "on")
        set_rate(app, "0.6")
        pass_minutes(app, 5)
        set_rate(app, "0.0")
        pass_minutes(app, 9)
        self.assertEqual(now_state(app), "on")
        pass_minutes(app, 1)
        self.assertEqual(now_state(app), "off")
        set_rate(app, "0.6")
        self.assertEqual(now_state(app), "off")

    def test_steady_rain_does_not_age(self):
        app = make_app({RATE: "1.2"})
        pass_minutes(app, 120)
        set_rate(app, "0.0")
        self.assertEqual(now_state(app), "on")

    def test_a_changing_rate_inside_rain_updates_the_attributes_only(self):
        app = make_app({RATE: "1.2"})
        set_rate(app, "2.4")
        self.assertEqual(now_state(app), "on")
        self.assertEqual(last_attributes(app)["rate_mmh"], 2.4)
        self.assertEqual(last_attributes(app)["reason"], "measured 2.4 mm/h")

    def test_only_a_change_of_the_answer_is_logged(self):
        app = make_app(dry())
        before = len(app.logged)
        for rate in ("0.6", "1.2", "2.4", "0.0"):
            set_rate(app, rate)
        pass_minutes(app, 10)
        lines = [m for m, _ in app.logged[before:]]
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("Raining"))
        self.assertTrue(lines[1].startswith("Not raining"))


class RestartSurvival(unittest.TestCase):
    """An HA restart erases the set_state entity. AppDaemon re-creates the app around it, so a
    fresh initialize() must write the entity even when HA still has it; a vanished entity with
    no app restart is healed by the next tick."""

    def test_a_fresh_init_publishes_even_when_ha_still_has_the_entity(self):
        app = make_app({**dry(), ENTITY: "off"})
        self.assertEqual(len(app.published), 1)

    def test_a_tick_changes_nothing_while_ha_has_the_entity_and_nothing_moved(self):
        app = make_app(dry())
        app._tick({})
        app._tick({})
        self.assertEqual(len(app.published), 1)

    def test_a_tick_rewrites_an_entity_ha_lost(self):
        app = make_app({RATE: "1.2"})
        del app._states[ENTITY]
        app._tick({})
        self.assertEqual(len(app.published), 2)
        self.assertEqual(now_state(app), "on")
        self.assertEqual(app.published[1][2], app.published[0][2])

    def test_a_failed_publish_is_retried_by_the_next_tick(self):
        app = make_app(dry())
        app.fail_publish = True
        set_rate(app, "1.2")
        self.assertEqual(now_state(app), "off")
        self.assertIn("WARNING", [level for _, level in app.logged])
        app.fail_publish = False
        app._tick({})
        self.assertEqual(now_state(app), "on")

    def test_no_reconnect_event_listener_is_registered(self):
        """AD terminates every app while the plugin is down, so a listener for the reconnect
        event could never receive it."""
        self.assertEqual(make_app(dry()).events, [])


class EveryConsumerReadsTheSharedFlag(unittest.TestCase):
    """So that no two places can disagree about the rain, the other apps carry no rain sensor
    of their own: they name this entity and nothing else."""

    @staticmethod
    def load(relative):
        return yaml.safe_load((APPS / relative).read_text())

    def test_consumers_name_the_published_entity(self):
        self.assertEqual(self.load("lights/darkness_calculator.yaml")["darkness_calculator"]["rain_sensor"], ENTITY)
        self.assertEqual(self.load("weather/weather_opening_alert.yaml")["WeatherOpeningAlert"]["rain_entity"], ENTITY)
        displays = self.load("home_pulse/bathroom_display.yaml")
        self.assertEqual(displays["BathroomDisplay"]["rain_entity"], ENTITY)
        self.assertEqual(displays["BedroomDisplay"]["rain_entity"], ENTITY)

    def test_consumers_carry_no_rate_sensor_or_threshold(self):
        for relative, app in (("lights/darkness_calculator.yaml", "darkness_calculator"),
                              ("weather/weather_opening_alert.yaml", "WeatherOpeningAlert")):
            with self.subTest(app=app):
                keys = set(self.load(relative)[app])
                self.assertEqual({key for key in keys if "rain_rate" in key or "rate_min" in key}, set())

    def test_nothing_reads_the_piezo_contact(self):
        readers = sorted(
            str(path.relative_to(APPS))
            for path in APPS.rglob("*")
            if path.suffix in (".py", ".yaml")
            and "tests" not in path.parts
            and CONTACT in path.read_text()
        )
        self.assertEqual(readers, ["weather/rain_now.py"], "only the docstring that says why it is unused")


if __name__ == "__main__":
    unittest.main()
