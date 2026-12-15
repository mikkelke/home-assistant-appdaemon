# tests/test_upcoming_humidifier.py - the bedroom humidifier's refill row on the shipped settings.
# Run from repo root: python3 -m unittest discover -s apps/home_pulse/tests

import sys
import unittest
from pathlib import Path

import yaml

HOME_PULSE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HOME_PULSE))
import upcoming_core as core  # noqa: E402
import upcoming_humidifier as humid  # noqa: E402

APP = yaml.safe_load((HOME_PULSE / "house_upcoming.yaml").read_text())["HouseUpcoming"]
CFG = humid.parse(APP)


class RefillRow(unittest.TestCase):
    def test_shipped_settings(self):
        self.assertEqual(CFG, {"entity": "sensor.evaporative_humidifier_271a_water_level", "area": "bedroom",
                               "state": "sensor.bedroom_humidifier"})

    def test_empty_gives_one_valid_bedroom_row(self):
        [row] = humid.rows(CFG, "empty")
        self.assertTrue(core.is_valid_row(row), row)
        self.assertEqual((row["id"], row["kind"], row["area"], row["title"], row["detail"]),
                         ("maint:humidifier:water", "maint", "bedroom", "Refill the humidifier",
                          "Tank empty. Rinse before refilling."))
        self.assertEqual(row["icon"], "mdi:water")
        self.assertEqual(row["audience"], "admin")
        self.assertNotIn("at", row)
        self.assertNotIn("done", row)
        self.assertEqual(row["steps"][1], "Empty it and rinse it with clean water.")
        self.assertIn("Refill", row["steps"][2])

    def test_other_levels_give_none(self):
        for level in ("low", "medium", "high", "unavailable", "unknown", None):
            self.assertEqual(humid.rows(CFG, level), [])

    def test_a_tank_marked_low_gives_the_same_row_with_the_hours_left(self):
        [row] = humid.rows(CFG, "medium", {"water_low": True, "water_hours_left": 7.6})
        self.assertTrue(core.is_valid_row(row), row)
        self.assertEqual((row["id"], row["title"], row["detail"]),
                         ("maint:humidifier:water", "Refill the humidifier",
                          "About 8 h of humidifying left."))
        [row] = humid.rows(CFG, "low", {"water_low": True})
        self.assertEqual(row["detail"], "Less than a night of humidifying left.")

    def test_empty_wins_over_low_and_a_tank_not_low_gives_none(self):
        [row] = humid.rows(CFG, "empty", {"water_low": True, "water_hours_left": 3})
        self.assertEqual(row["detail"], "Tank empty. Rinse before refilling.")
        for attrs in ({"water_low": False}, {}, None, {"water_low": "true"}):
            self.assertEqual(humid.rows(CFG, "medium", attrs), [])

    def test_unset_turns_it_off_and_a_bad_value_fails(self):
        self.assertIsNone(humid.parse({}))
        self.assertEqual(humid.rows(None, "empty"), [])
        with self.assertRaises(ValueError):
            humid.parse({"humidifier_water": "humidifier.x", "humidifier_area": "bedroom"})
        with self.assertRaises(ValueError):
            humid.parse({"humidifier_water": "sensor.x"})
        with self.assertRaises(ValueError):
            humid.parse({"humidifier_water": "sensor.x", "humidifier_area": "bedroom", "humidifier_state": "humidifier.x"})
        self.assertIsNone(humid.parse({"humidifier_water": "sensor.x", "humidifier_area": "bedroom"})["state"])


if __name__ == "__main__":
    unittest.main()
