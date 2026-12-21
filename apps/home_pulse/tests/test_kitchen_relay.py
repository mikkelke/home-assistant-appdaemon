"""Kitchen relay power recovery."""

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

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

import kitchen_relay as kr


class KitchenRelayTest(unittest.TestCase):
    def setUp(self):
        self.app = kr.KitchenRelay.__new__(kr.KitchenRelay)
        self.states = {kr.RELAY: "off", kr.DRIVER: "off"}
        self.app.get_state = self.states.get
        self.app.run_every = MagicMock()
        self.app.call_service = MagicMock()
        self.app.log = MagicMock()
        self.app.initialize()

    def tick(self, *times):
        for t in times:
            with patch.object(kr, "monotonic", return_value=t):
                self.app.check({})

    def test_startup_waits_for_relay_even_with_cached_on(self):
        self.states[kr.RELAY] = "unavailable"
        self.tick(0, 15)
        self.app.call_service.assert_not_called()
        self.states[kr.RELAY] = "on"
        self.tick(30, 45, 600)
        self.app.call_service.assert_called_once_with("switch/turn_on", entity_id="switch.kitchen_switch")

    def test_powered_but_dark_driver_and_false_off_do_not_loop(self):
        self.tick(0)
        self.states[kr.RELAY] = "on"
        self.tick(15)
        self.states[kr.RELAY] = "off"
        self.tick(30, 120, 600)
        self.assertEqual(self.app.call_service.call_count, 1)

    def test_reconnect_and_later_switch_off(self):
        self.tick(0)
        self.states[kr.RELAY] = "unknown"
        self.tick(180)
        self.states[kr.RELAY] = "on"
        self.tick(195, 320)
        self.states[kr.RELAY] = "off"
        self.tick(335, 475)
        self.assertEqual(self.app.call_service.call_count, 3)

    def test_bounded_retries_reset_after_recovery(self):
        self.states[kr.DRIVER] = "unavailable"
        self.tick(0, 15, 120, 240, 360, 480)
        self.assertEqual([c.args[0] for c in self.app.call_service.call_args_list], [
            "switch/turn_on", "persistent_notification/create", "switch/turn_on", "switch/turn_on"
        ])
        self.states[kr.DRIVER] = "on"
        self.tick(495)
        self.states[kr.DRIVER] = "unavailable"
        self.tick(510)
        self.assertEqual(self.app.call_service.call_count, 6)
