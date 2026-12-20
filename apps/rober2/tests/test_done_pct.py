import sys
import types
import unittest
from pathlib import Path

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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import control  # noqa: E402


class DonePctTests(unittest.TestCase):
    def test_kitchen_counts_as_done_at_the_peak_it_reaches(self):
        r = control.Rober2Control.__new__(control.Rober2Control)
        self.assertEqual(r._done_pct("kitchen"), 80)
        self.assertEqual(r._done_pct("kitchen_2"), 65)
        self.assertEqual(r._done_pct("living_room"), 90)
