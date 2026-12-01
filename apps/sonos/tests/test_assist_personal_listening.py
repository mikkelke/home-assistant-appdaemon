"""Regression checks for caller privacy, catalogue selection and room-only playback."""

from datetime import datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import test_assist_my_music  # noqa: F401 - provides the AppDaemon test stub and app path
import assist_personal_listening as pl


class PersonalListeningTests(unittest.TestCase):
    def setUp(self):
        self.app = pl.AssistPersonalListening()
        self.app.kitchen_run = (None, 0)
        self.app.voice = SimpleNamespace(
            radio_contexts={"satellite": ("current", monotonic())},
            satellites={"satellite": "bathroom"},
            speakers={"bathroom": "bath", "kitchen": "kitchen"},
            sonos=["bath", "kitchen"],
        )

    def test_only_current_satellite_context_routes(self):
        self.assertEqual(self.app._origin({"id": "current"}), "bathroom")
        self.assertIsNone(self.app._origin({"id": "current", "user_id": "someone"}))
        self.assertIsNone(self.app._origin({"id": "unrelated"}))
        self.app.voice.radio_contexts["satellite"] = ("old", monotonic() - 121)
        self.assertIsNone(self.app._origin({"id": "old"}))

    def test_kitchen_captures_only_the_listening_context(self):
        self.app._on_kitchen_satellite("state_changed", {
            "new_state": {"state": "listening", "context": {"id": "kitchen-run"}},
        }, {})
        self.app._on_kitchen_satellite("state_changed", {
            "new_state": {"state": "processing", "context": {"id": "new-unrelated"}},
        }, {})
        self.assertEqual(self.app._origin({"id": "kitchen-run"}), "kitchen")
        self.assertEqual(self.app._origin({"id": "current"}), "bathroom")
        self.assertIsNone(self.app._origin({"id": "new-unrelated"}))
        self.assertIsNone(self.app._origin({"id": "kitchen-run", "user_id": "someone"}))
        self.app.kitchen_run = ("kitchen-run", monotonic() - 121)
        self.assertIsNone(self.app._origin({"id": "kitchen-run"}))

    def kitchen_fixture(self):
        self.app.args = {"kitchen_phone_address": "beacon"}
        self.app.voice.ble_areas = {"Mikkel": "sensor.owner_area", "Claudia": "sensor.other_area"}
        current = datetime.now(timezone.utc).isoformat()
        self.states = {
            "sensor.owner_area": "Kitchen",
            "sensor.other_area": "Living room",
            "binary_sensor.kitchen_active": {"state": "on", "attributes": {"stale": "false"}},
            "sensor.mikkel_ble_room": {
                "state": "Kitchen", "last_updated": current,
                "attributes": {"source": "model", "confidence": 0.95, "fresh_scanners": 8},
            },
        }
        self.app.get_state = Mock(side_effect=lambda entity, **kw: self.states.get(entity))
        self.advert = {"area_id": "kitchen", "stamp": monotonic() - 1}
        self.app.call_service = Mock(return_value={"result": {"response": {"beacon": {
            "area_id": "kitchen", "adverts": {"kitchen-receiver": self.advert},
        }}}})

    def test_kitchen_requires_fresh_model_and_kitchen_advert(self):
        self.kitchen_fixture()
        self.assertTrue(self.app._mikkel("kitchen"))
        self.app.call_service.assert_called_once_with(
            "bermuda/dump_devices", addresses="beacon", redact=False, return_response=True,
            hass_timeout=2, suppress_log_messages=True,
        )
        self.advert["stamp"] = monotonic() - 46
        self.assertFalse(self.app._mikkel("kitchen"))
        self.advert.update(stamp=monotonic() - 1, area_id="dining_room")
        self.assertFalse(self.app._mikkel("kitchen"))
        self.advert["area_id"] = "kitchen"
        self.states["sensor.mikkel_ble_room"]["last_updated"] = (
            datetime.now(timezone.utc) - timedelta(seconds=31)
        ).isoformat()
        self.assertFalse(self.app._mikkel("kitchen"))
        self.states["sensor.mikkel_ble_room"]["attributes"]["last_reported"] = datetime.now(timezone.utc).isoformat()
        self.assertTrue(self.app._mikkel("kitchen"))

    def test_kitchen_conflict_or_stale_occupancy_prevents_device_lookup(self):
        self.kitchen_fixture()
        self.states["sensor.other_area"] = "Kitchen"
        self.assertFalse(self.app._mikkel("kitchen"))
        self.states["sensor.other_area"] = "Living room"
        self.states["sensor.claudia_ble_room"] = self.states["sensor.mikkel_ble_room"]
        self.assertFalse(self.app._mikkel("kitchen"))
        del self.states["sensor.claudia_ble_room"]
        self.states["binary_sensor.kitchen_active"]["attributes"]["stale"] = "true"
        self.assertFalse(self.app._mikkel("kitchen"))
        self.app.call_service.assert_not_called()

    def test_kitchen_followup_does_not_play_bathroom_suggestion(self):
        self.app.kitchen_run = ("kitchen-run", monotonic())
        choice = {"show": "Title", "title": "Episode", "uri": "dr_podcasts://podcast_episode/1"}
        self.app.pending = {"bathroom": (choice, monotonic())}
        self.app._mikkel = Mock(return_value=True)
        self.app._play = Mock(return_value=True)
        self.app.fire_event = Mock()
        event = {"request": "t", "action": "play_suggested", "language": "da",
                 "metadata": {"context": {"id": "kitchen-run"},
                              "time_fired": datetime.now(timezone.utc).isoformat()}}
        self.app._request(pl.REQUEST, event, {})
        self.assertEqual(self.app.fire_event.call_args.kwargs["result"]["status"], "no_suggestion")
        self.app._play.assert_not_called()
        self.app.pending["kitchen"] = (choice, monotonic())
        self.app._request(pl.REQUEST, event, {})
        self.assertEqual(self.app._play.call_args.args[0], "kitchen")
        self.assertIn("bathroom", self.app.pending)

    def test_unknown_origin_never_reads_listening_profile_or_controls_playback(self):
        self.app.fire_event = Mock()
        self.app._series = Mock(side_effect=AssertionError)
        self.app.call_service = Mock(side_effect=AssertionError)
        self.app._request(pl.REQUEST, {"request": "t", "query": "I am Mikkel", "action": "play"}, {})
        reply = self.app.fire_event.call_args.kwargs
        self.assertEqual(reply["request"], "t")
        self.assertEqual(reply["result"]["status"], "unknown_listener")
        self.app._series.assert_not_called()
        self.app.call_service.assert_not_called()

    def test_fresh_rssi_and_active_identity_required(self):
        now = datetime.now(timezone.utc)
        reading = {"state": "-69", "last_updated": (now - timedelta(seconds=8)).isoformat()}
        self.assertTrue(pl.recent_reading(reading, now))
        self.assertFalse(pl.recent_reading(reading, now + timedelta(seconds=20)))
        display = {"state": "mikkel", "attributes": {"reason": "active:binary_sensor.bathroom_active phone:near"}}
        self.assertTrue(pl.listener_is_mikkel("bathroom", display, True, True, {"Mikkel": "Bathroom"}))
        self.assertFalse(pl.listener_is_mikkel("bathroom", display, False, True, {"Mikkel": "Bathroom"}))
        self.assertFalse(pl.listener_is_mikkel("bathroom", display, True, False, {"Mikkel": "Bathroom"}))
        self.assertFalse(pl.listener_is_mikkel("bathroom", display, True, True, {"Claudia": "Bathroom"}))

    def test_coordinator_can_expose_group_missing_from_follower_state(self):
        self.app.get_state = Mock(side_effect=lambda speaker, **kw: {
            "bath": [], "kitchen": ["kitchen", "bath"],
        }[speaker])
        self.assertFalse(self.app._solo("bath"))

    def test_excludes_listened_and_unavailable_and_interleaves_shows(self):
        def episode(name, item_id, **values):
            return {"name": name, "uri": f"dr_podcasts://podcast_episode/{item_id}", "duration": 1200, **values}

        candidates = pl.available_episodes([
            ("First", [episode("Played", "1"), episode("Unavailable", "2", available=False),
                       episode("One", "3"), episode("Three", "4")]),
            ("Second", [episode("Two", "5"), episode("One", "6")]),
        ], [{"name": "Played"}])
        self.assertEqual([x["title"] for x in candidates], ["One", "Two", "Three"])

    def test_late_event_cannot_start_playback(self):
        self.app._play = Mock(side_effect=AssertionError)
        self.app.fire_event = Mock()
        fired = datetime.now(timezone.utc) - timedelta(seconds=28)
        self.app._request(pl.REQUEST, {"request": "t", "action": "play", "language": "da",
                                      "metadata": {"context": {"id": "current"}, "time_fired": fired.isoformat()}}, {})
        self.app._play.assert_not_called()
        self.assertEqual(self.app.fire_event.call_args.kwargs["result"]["status"], "unknown_listener")

    def test_followup_plays_the_suggested_episode_without_reranking(self):
        choice = {"show": "Title", "title": "Episode", "uri": "dr_podcasts://podcast_episode/1"}
        self.app.pending = {"bathroom": (choice, monotonic())}
        self.app._mikkel = Mock(return_value=True)
        self.app._play = Mock(return_value=True)
        self.app.fire_event = Mock()
        self.app._choose = Mock(side_effect=AssertionError)
        self.app._request(pl.REQUEST, {"request": "t", "action": "play_suggested", "language": "da",
                                      "metadata": {"context": {"id": "current"},
                                                   "time_fired": datetime.now(timezone.utc).isoformat()}}, {})
        self.app._play.assert_called_once()
        self.assertIs(self.app._play.call_args.args[1], choice)
        self.assertEqual(self.app.fire_event.call_args.kwargs["result"]["status"], "playing")
        self.app._choose.assert_not_called()
