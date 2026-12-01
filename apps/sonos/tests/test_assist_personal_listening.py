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
        self.app.voice = SimpleNamespace(
            radio_contexts={"satellite": ("current", monotonic())},
            satellites={"satellite": "bathroom"},
            speakers={"bathroom": "bath"},
            sonos=["bath", "kitchen"],
        )

    def test_only_current_satellite_context_routes(self):
        self.assertEqual(self.app._origin({"id": "current"}), "bathroom")
        self.assertIsNone(self.app._origin({"id": "current", "user_id": "someone"}))
        self.assertIsNone(self.app._origin({"id": "unrelated"}))
        self.app.voice.radio_contexts["satellite"] = ("old", monotonic() - 121)
        self.assertIsNone(self.app._origin({"id": "old"}))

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
