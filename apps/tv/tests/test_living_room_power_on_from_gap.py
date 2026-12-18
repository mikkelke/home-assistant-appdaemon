import unittest

from test_living_room_apple_tv_disconnect import TV, make_app, states


def power_on_runs(app, old, new="on"):
    calls = []
    app._execute_tv_power_on_actions = lambda: calls.append(True)
    app._tv_power_on_confirmed_for_speaker_reset = lambda: True
    app._read_tv_power_w = lambda: 120.0
    app.handle_tv_power_on(TV, "state", old, new, {})
    return calls == [True]


def change(app, old, new):
    app.handle_tv_state_change(TV, "state", old, new, {})


class PowerOnFromDeepStandby(unittest.TestCase):
    def test_listener_accepts_any_old_state(self):
        app = make_app(states())
        self.assertIn((app.handle_tv_power_on, TV, {}), app.listeners)

    def test_off_to_on_runs_actions(self):
        app = make_app(states())
        self.assertTrue(power_on_runs(app, "off"))

    def test_off_then_unavailable_then_on_runs_actions(self):
        app = make_app(states())
        change(app, "off", "unavailable")
        change(app, "unavailable", "on")
        self.assertTrue(power_on_runs(app, "unavailable"))

    def test_unknown_gap_from_off_runs_actions(self):
        app = make_app(states())
        change(app, "off", "unknown")
        self.assertTrue(power_on_runs(app, "unknown"))

    def test_gap_from_off_returning_as_playing_runs_actions(self):
        app = make_app(states())
        change(app, "off", "unavailable")
        self.assertTrue(power_on_runs(app, "unavailable", "playing"))

    def test_gap_from_off_returning_as_off_does_nothing(self):
        app = make_app(states())
        change(app, "off", "unavailable")
        self.assertFalse(power_on_runs(app, "unavailable", "off"))

    def test_off_to_playing_keeps_old_behaviour(self):
        app = make_app(states())
        self.assertFalse(power_on_runs(app, "off", "playing"))

    def test_reconnect_blip_while_on_is_not_a_power_on(self):
        app = make_app(states(**{TV: "on"}))
        change(app, "on", "unavailable")
        self.assertFalse(power_on_runs(app, "unavailable"))

    def test_gap_with_unknown_history_is_not_a_power_on(self):
        app = make_app(states(**{TV: "unavailable"}))
        self.assertFalse(power_on_runs(app, "unavailable"))

    def test_playing_to_on_is_not_a_power_on(self):
        app = make_app(states(**{TV: "on"}))
        self.assertFalse(power_on_runs(app, "playing"))

    def test_gap_is_consumed_by_one_power_on(self):
        app = make_app(states())
        change(app, "off", "unavailable")
        self.assertTrue(power_on_runs(app, "unavailable"))
        change(app, "unavailable", "on")
        self.assertFalse(power_on_runs(app, "unavailable"))


class StartupInsideGap(unittest.TestCase):
    def _init_check(self, relay_standby):
        app = make_app(states(**{TV: "unavailable"}))
        app._relay_suggests_tv_standby = lambda: relay_standby
        app._check_tv_state_on_init({})
        return app

    def test_standby_relay_marks_gap_as_from_off(self):
        app = self._init_check(relay_standby=True)
        self.assertTrue(power_on_runs(app, "unavailable"))

    def test_drawing_relay_leaves_gap_unknown(self):
        app = self._init_check(relay_standby=False)
        self.assertFalse(power_on_runs(app, "unavailable"))


if __name__ == "__main__":
    unittest.main()
