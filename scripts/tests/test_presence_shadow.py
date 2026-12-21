from unittest.mock import patch
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import presence_shadow as shadow


class ShadowTests(unittest.TestCase):
    def setUp(self):
        self.name = shadow.RESIDENTS[0]
        self.enter = (1000, 1005, 1045, [(self.name, "entered")])
        self.leave = (2000, 2005, 2045, [(self.name, "left")])
        self.phone = [(0, "not_home"), (970, "home"), (2300, "not_home")]

    def classify(self, openings, phone=None, end=5000):
        phones = {self.name: self.phone if phone is None else phone}
        return shadow.classify(openings, phones, end)[self.name]

    def test_event_time_and_confirmation_are_separate(self):
        arrival, exit_event = self.classify([self.enter, self.leave])
        self.assertEqual((arrival["opened"], arrival["confirmed"]), (1000, 1045))
        self.assertEqual((exit_event["opened"], exit_event["confirmed"]), (2000, 2300))

    def test_unrelated_opening_before_early_wifi_and_entry_is_ambiguous(self):
        events = self.classify([(980, 985, 1025, []), self.enter])
        self.assertEqual(events[0]["reason"], "reopened")

    def test_shared_disconnect_confirms_neither_departure(self):
        second = (2100, 2105, 2145, self.leave[3])
        events = self.classify([self.leave, second])
        self.assertEqual([e["reason"] for e in events], ["ambiguous", "ambiguous"])

    def test_quick_return_without_wifi_change(self):
        self.assertEqual(self.classify([self.leave], self.phone[:-1], 2100)[0]["status"], "pending")
        self.assertEqual(self.classify([self.leave], self.phone[:-1])[0]["status"], "uncertain")

    def test_restart_or_flap_cannot_confirm(self):
        for phone in [[(0, "unknown"), (990, "home")], self.phone[:2] + [(1020, "unavailable")]]:
            self.assertIsNone(self.classify([self.enter], phone)[0]["confirmed"])

    def test_unclosed_and_reopened_doors(self):
        for openings in [[(1000, None, 1045, self.enter[3])], [self.leave, (2010, 2015, 2055, [])]]:
            self.assertIsNone(self.classify(openings)[0]["confirmed"])

    def test_contact_timestamp_rounding_and_nearby_openings(self):
        door = [(0, "off"), (999.8, "on"), (1000.1, "off")]
        labels = [(1000, 1045, {"entered": [self.name]})]
        self.assertEqual(list(shadow.candidates(door, labels, 1))[0][3], self.enter[3])
        door.append((1000.3, "on"))
        self.assertFalse(any(row[3] for row in shadow.candidates(door, labels, 1)))

    def test_independent_people_can_cross_in_opposite_directions(self):
        other = shadow.RESIDENTS[1]
        opening = (1000, 1005, 1045, [(self.name, "entered"), (other, "left")])
        events = shadow.classify([opening], {self.name: self.phone, other: [(0, "home"), (1300, "not_home")]}, 5000)
        self.assertEqual([events[p][0]["confirmed"] for p in (self.name, other)], [1045, 1300])

    def test_read_only_replay_with_guest_and_gap(self):
        sources = {
            shadow.DOOR: [(0, "off"), (1000, "on"), (1005, "off"), (2000, "on"), (2005, "off")],
            shadow.VISITOR: [(1, "guest")],
            "person.mikkel": [(0, "not_home"), (970, "home")],
        }
        labels = [(1000, 1045, {"entered": [self.name]})]
        with (patch.object(shadow, "history", side_effect=lambda db, entity, lo, hi: sources.get(entity, [])),
              patch.object(shadow, "decisions", return_value=labels),
              patch.object(shadow, "series", return_value=[(990, "Hallway")])):
            for t, expected in [(990, "unknown"), (1001, "unknown"), (1006, "inside"), (2010, "unknown")]:
                result = shadow.replay(None, 100, 5000, t)
                self.assertEqual(result["unknownTimelinePercent"], round(100 * (1 - 1000 / (3 * 4900)), 2))
                self.assertEqual(result["occupants"][self.name], expected)
                self.assertTrue(result["visitorPossible"])
                self.assertEqual(result["counts"]["indoor_room_change_45s_before_entry"], 1)
                self.assertEqual(result["timeline"][self.name][-1]["direction"], "unknown")
                self.assertEqual(next(e["confirmedAt"] for e in result["timeline"][self.name] if e["direction"] == "entered"), 1045000)
