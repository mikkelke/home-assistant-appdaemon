import random
import sys
import types
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if "appdaemon.plugins.hass.hassapi" not in sys.modules:
    for name in ("appdaemon", "appdaemon.plugins", "appdaemon.plugins.hass", "appdaemon.plugins.hass.hassapi"):
        sys.modules[name] = types.ModuleType(name)
    sys.modules["appdaemon.plugins.hass.hassapi"].Hass = object

from toast_blink import plan_times  # noqa: E402

D = date(2026, 12, 11)


class PlanTimes(unittest.TestCase):
    def test_two_per_hour_in_window_with_gap(self):
        now = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
        for seed in range(200):
            times = plan_times(now, D, 13, 22, 2, 10, random.Random(seed))
            self.assertEqual(len(times), 18)
            for hour in range(13, 22):
                in_hour = [t for t in times if t.hour == hour]
                self.assertEqual(len(in_hour), 2)
                self.assertGreaterEqual(abs(in_hour[0].minute - in_hour[1].minute), 10)
            self.assertEqual(times, sorted(times))

    def test_past_times_dropped(self):
        now = datetime(2026, 12, 11, 15, 30, tzinfo=timezone.utc)
        times = plan_times(now, D, 13, 22, 2, 10, random.Random(1))
        self.assertTrue(all(t > now for t in times))
        self.assertTrue(all(t.hour < 22 for t in times))

    def test_after_window_empty(self):
        now = datetime(2026, 12, 11, 22, 0, tzinfo=timezone.utc)
        self.assertEqual(plan_times(now, D, 13, 22, 2, 10), [])


if __name__ == "__main__":
    unittest.main()

    def test_boost_hours_get_more_times(self):
        now = datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc)
        times = plan_times(now, D, 13, 22, 2, 10, random.Random(3), boost={13: 4, 14: 4})
        counts = {h: sum(1 for t in times if t.hour == h) for h in range(13, 22)}
        self.assertEqual((counts[13], counts[14], counts[15]), (4, 4, 2))
