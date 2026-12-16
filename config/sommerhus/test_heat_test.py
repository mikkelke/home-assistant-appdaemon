from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import re
import unittest

import jinja2
import yaml


def load(name):
    return yaml.safe_load(Path(__file__).with_name(name).read_text())


class States(dict):
    def __call__(self, key):
        return self[key].state


def timestamp(value, default=0):
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return default


class HeatTest(unittest.TestCase):
    def setUp(self):
        self.config = load("heat_test.yaml")
        self.integration = load("heat_test_integration.yaml")
        self.variables = self.config["actions"][0]["variables"]
        self.rules = self.config["actions"][1]["choose"]
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.states = States()
        self.mode = "input_select.sommerhus_varme"
        self.test = "automation.sommerhus_varme_test_af_set_point"
        self.pump = self.variables["pump"]
        self.keys = self.variables["rooms"] + [self.variables[k] for k in ("sink", "outside", "meter")]
        for key in self.keys:
            self.set_state(key, "15.2")
        self.outside = self.variables["outside"]
        self.set_state(self.outside, "cloudy", temperature=15.2)
        for suffix in ("styring", "alarm", "fjernbetjening", "test_af_set_point"):
            self.set_state("automation.sommerhus_varme_" + suffix, "on")
        self.set_state(self.mode, "Tom")
        self.set_state(self.pump, "heat", temperature=25, fan_mode="5", swing_mode="5_down")
        self.env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        self.env.tests["match"] = lambda value, pattern: re.fullmatch(pattern, value) is not None
        self.env.filters["states"] = self.states
        self.env.globals.update(
            now=lambda: self.now, as_timestamp=timestamp, states=self.states,
            has_value=lambda k: self.states(k) not in ("unknown", "unavailable"),
            is_number=lambda v: v.replace(".", "", 1).isdigit(),
            state_attr=lambda k, name: self.states[k].attributes.get(name),
            is_state=lambda k, v: self.states(k) == v,
            trigger={"from_state": SimpleNamespace(state="heat"), "to_state": self.states[self.pump]},
        )

    def set_state(self, key, state, **attrs):
        self.states[key] = SimpleNamespace(
            state=state, last_reported=self.now, attributes=attrs)

    def evaluate(self, template):
        return self.env.from_string(template).render(self.variables).strip() == "True"

    def arm(self):
        self.variables.update(start=self.now.isoformat(), end=(self.now + timedelta(days=2)).isoformat())

    def test_window(self):
        valid = self.variables["valid"]
        self.assertFalse(self.evaluate(valid))
        self.arm()
        self.assertTrue(self.evaluate(valid))
        for end in (self.now.isoformat(), "bad", (self.now + timedelta(hours=49)).isoformat()):
            self.variables["end"] = end
            self.assertFalse(self.evaluate(valid))
        self.arm()
        self.variables["start"] = self.now.replace(tzinfo=None).isoformat()
        self.assertFalse(self.evaluate(valid))
        self.variables["start"] = self.now.date().isoformat()
        self.assertFalse(self.evaluate(valid))
        self.assertIs(self.config["initial_state"], False)

    def test_guards(self):
        self.arm()
        valid = self.variables["valid"]
        for key in self.states:
            original = self.states[key]
            for value in ("unknown", "unavailable", "invalid"):
                self.set_state(key, value)
                self.assertFalse(self.evaluate(valid), key)
            self.states[key] = original
        for key, limit in zip(self.keys + [self.pump], [5400]*5 + [600, 1200]):
            self.states[key].last_reported = self.now - timedelta(seconds=limit)
            self.assertFalse(self.evaluate(valid), key)
            self.states[key].last_reported = self.now
        for key, low in zip(self.keys, [14.5]*3 + [9]):
            for value, expected in ((low - 0.1, False), (low, True)):
                self.set_state(key, str(value))
                self.assertEqual(self.evaluate(valid), expected, key)
        for attrs, expected in (({}, False), ({"temperature": "invalid"}, False),
                                ({"temperature": 1.9}, False), ({"temperature": 2}, True)):
            self.set_state(self.outside, "cloudy", **attrs)
            self.assertEqual(self.evaluate(valid), expected, attrs)
        self.set_state(self.outside, "unavailable", temperature=15.2)
        self.assertFalse(self.evaluate(valid))
        self.set_state(self.outside, "cloudy", temperature=15.2)
        self.states[self.outside].last_reported = self.now - timedelta(seconds=3780)
        self.assertTrue(self.evaluate(valid))
        self.states[self.outside].last_reported = self.now
        self.states[self.variables["meter"]].last_reported = self.now - timedelta(seconds=390)
        self.assertTrue(self.evaluate(valid))
        self.set_state(self.mode, "Beboet")
        self.assertFalse(self.evaluate(valid))
        stop = self.rules[0]["sequence"]
        self.assertFalse(self.evaluate(stop[1]["if"]))
        self.assertFalse(stop[0]["data"]["stop_actions"])
        self.assertNotIn("rune", str(self.config).lower())

    def test_control(self):
        for state, temp, expected in (("heat", 15.5, 1), ("heat", 15.2, 2),
                                      ("off", 15.2, None), ("off", 14.9, 2)):
            self.states[self.pump].state = state
            self.variables.update(valid=True, coldest=temp)
            matches = [i for i, rule in enumerate(self.rules) if self.evaluate(rule["conditions"])]
            self.assertEqual(matches, [] if expected is None else [expected])

    def test_remote_and_recovery(self):
        remote = self.integration["remote_condition"]["value_template"]
        recover = self.integration["recover"]["conditions"]
        self.assertTrue(self.evaluate(remote))
        self.states[self.pump].attributes["temperature"] = 24
        self.assertTrue(self.evaluate(remote))
        self.set_state(self.test, "on", current=1)
        self.assertFalse(self.evaluate(remote))
        self.assertFalse(self.evaluate(recover))
        self.set_state(self.test, "off", current=0)
        self.assertTrue(self.evaluate(remote))
        self.assertTrue(self.evaluate(recover))
        self.set_state(self.test, "unavailable")
        self.assertTrue(self.evaluate(recover))
        self.env.globals["trigger"]["from_state"] = SimpleNamespace(state="unavailable")
        self.assertFalse(self.evaluate(remote))
        self.set_state(self.mode, "Beboet")
        self.assertFalse(self.evaluate(recover))
        self.assertTrue(self.evaluate(remote))
