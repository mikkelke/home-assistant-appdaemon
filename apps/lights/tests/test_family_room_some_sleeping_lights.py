"""The Christmas tree joins the island when someone is awake in the family room while others sleep."""

from __future__ import annotations

import unittest
from datetime import timedelta

import test_family_room_sleep_latch_race as base

TREE = "switch.christmas_tree_light"


def make_app(island="off", tree="off", counter="off"):
    states = base.base_states(base.SESSION_START - timedelta(hours=1))
    states[base.ISLAND] = {"state": island}
    states[TREE] = {"state": tree}
    states[base.COUNTER] = {"state": counter}
    app = base.make_app(states, presence_session_started_at=base.SESSION_START.timestamp())
    app.light_map["all"] = [base.ISLAND, base.COUNTER, TREE]
    app.light_map["some_sleeping"] = [TREE]
    app.sent = []
    app._ad_turn_on = lambda light: app.sent.append(("on", light))
    app._ad_turn_off = lambda light: app.sent.append(("off", light))
    app._turn_off_exempt_dishwasher_signal_lights = lambda: set()
    app._skip_island_power_on_unemptied_bright = lambda: False
    return app


class SomeSleepingLights(unittest.TestCase):
    def run_once(self, app):
        context, action = base.decide(app)
        app._action_log_count = 0
        app._execute_lighting_action(action, context)
        base.assert_no_errors(self, app)
        return action

    def test_island_and_tree_turn_on(self):
        app = make_app()
        self.assertEqual(self.run_once(app)["reason"], "family_presence_dark_some_sleeping")
        self.assertEqual(app.sent, [("on", base.ISLAND), ("on", TREE)])

    def test_lit_tree_is_kept(self):
        app = make_app(island="on", tree="on")
        self.run_once(app)
        self.assertEqual(app.sent, [])

    def test_lit_tree_alone_is_not_a_user_override(self):
        app = make_app(tree="on")
        self.assertEqual(self.run_once(app)["action"], "turn_on_island_only")
        self.assertFalse(app._sleep_activated_during_presence)
        self.assertEqual(app.sent, [("on", base.ISLAND)])

    def test_other_lit_light_is_still_a_user_override(self):
        app = make_app(tree="on", counter="on")
        self.assertEqual(self.run_once(app)["action"], "preserve_current_state")

    def test_other_standby_still_turns_the_tree_off(self):
        app = make_app(island="on", tree="on")
        app._turn_on_island_only()
        self.assertEqual(app.sent, [("off", TREE)])


if __name__ == "__main__":
    unittest.main()
