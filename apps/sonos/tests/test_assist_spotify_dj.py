"""AssistSpotifyDJ: room choice, bridge replies and the DJ-playing check."""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if "appdaemon.plugins.hass.hassapi" not in sys.modules:
    for name in ("appdaemon", "appdaemon.plugins", "appdaemon.plugins.hass", "appdaemon.plugins.hass.hassapi"):
        sys.modules[name] = types.ModuleType(name)
    sys.modules["appdaemon.plugins.hass.hassapi"].Hass = object

import assist_spotify_dj as dj  # noqa: E402

ROOMS = {
    "kitchen": {"connect": "Kitchen", "speaker": "media_player.kitchen_2", "label": "the family room"},
    "living_room": {"connect": "Kitchen", "speaker": "media_player.kitchen_2", "label": "the family room"},
    "bathroom": {"connect": "Bathroom", "speaker": "media_player.bathroom_2", "label": "the bathroom", "label_da": "badeværelset"},
}


class PickRoom(unittest.TestCase):
    def test_family_room_list_goes_to_kitchen(self):
        self.assertEqual(dj.pick_room("living_room,kitchen,dining_room", "bathroom", ROOMS, "kitchen"), "living_room")

    def test_everywhere_prefers_family(self):
        self.assertEqual(dj.pick_room("bathroom,bedroom,kitchen,rooftop", None, ROOMS, "kitchen"), "kitchen")

    def test_named_room(self):
        self.assertEqual(dj.pick_room("bathroom", "kitchen", ROOMS, "kitchen"), "bathroom")

    def test_no_room_uses_satellite_area_then_default(self):
        self.assertEqual(dj.pick_room("", "bathroom", ROOMS, "kitchen"), "bathroom")
        self.assertEqual(dj.pick_room("", "", ROOMS, "kitchen"), "kitchen")
        self.assertEqual(dj.pick_room(None, "attic", ROOMS, "kitchen"), "kitchen")

    def test_unknown_room_asked(self):
        self.assertIsNone(dj.pick_room("rooftop", "kitchen", ROOMS, "kitchen"))


class Replies(unittest.TestCase):
    def test_texts(self):
        self.assertEqual(dj.reply_text(202, "the family room"), "Starting Spotify DJ in the family room.")
        self.assertIn("already", dj.reply_text(409, "x"))
        self.assertIn("cannot be reached", dj.reply_text(0, "x"))
        self.assertIn("could not", dj.reply_text(500, "x"))
        self.assertEqual(dj.reply_text(202, "familierummet", "da"), "Jeg starter Spotify DJ i familierummet.")
        self.assertIn("kunne ikke", dj.reply_text(500, "x", "da"))

    def test_unreachable_bridge_is_status_0(self):
        status, _ = dj.post_dj("http://127.0.0.1:9", "Kitchen", timeout=1)
        self.assertEqual(status, 0)


class Playing(unittest.TestCase):
    def test_dj_on_connect(self):
        st = {"state": "playing", "attributes": {"source": "Spotify Connect", "media_playlist": "DJ"}}
        self.assertTrue(dj.dj_playing(st))
        self.assertFalse(dj.dj_playing({**st, "state": "paused"}))
        self.assertFalse(dj.dj_playing({"state": "playing", "attributes": {"source": "Spotify Connect", "media_playlist": "Daily Mix"}}))
        self.assertFalse(dj.dj_playing(None))


class OnDJ(unittest.TestCase):
    def make(self):
        app = dj.AssistSpotifyDJ.__new__(dj.AssistSpotifyDJ)
        app.url, app.rooms, app.default_room = "http://bridge", ROOMS, "kitchen"
        app.owner, app.owner_state = "person.mikkel", "home"
        app.get_state = lambda entity: app.owner_state if entity == "person.mikkel" else None
        app.events, app.runs = [], []
        app.log = lambda *a, **k: None
        app.fire_event = lambda ev, **kw: app.events.append((ev, kw))
        app.run_in = lambda cb, delay, **kw: app.runs.append(kw)
        return app

    def test_family_request_posts_kitchen_and_answers(self):
        app = self.make()
        with patch.object(dj, "post_dj", return_value=(202, "{}")) as post:
            app._on_dj("assist_spotify_dj", {"rooms": "living_room,kitchen,dining_room", "area_id": "bathroom"}, {})
        post.assert_called_once_with("http://bridge", "Kitchen")
        self.assertEqual(app.events, [(dj.RESULT_EVENT, {"speech": "Starting Spotify DJ in the family room."})])
        self.assertEqual(app.runs[0]["room"], "living_room")

    def test_busy_does_not_schedule_check(self):
        app = self.make()
        with patch.object(dj, "post_dj", return_value=(409, "busy")):
            app._on_dj("assist_spotify_dj", {"area_id": "bathroom"}, {})
        self.assertEqual(app.runs, [])
        self.assertIn("already", app.events[0][1]["speech"])

    def test_unknown_room_never_posts(self):
        app = self.make()
        with patch.object(dj, "post_dj") as post:
            app._on_dj("assist_spotify_dj", {"rooms": "rooftop"}, {})
        post.assert_not_called()
        self.assertEqual(len(app.events), 1)

    def test_owner_away_refuses_in_asked_language(self):
        for lang, state, text in (("da", "not_home", "Spotify DJ virker kun, når Mikkel er hjemme."),
                                  ("en", "unknown", "Spotify DJ only works when Mikkel is home.")):
            app = self.make()
            app.owner_state = state
            with patch.object(dj, "post_dj") as post:
                app._on_dj("assist_spotify_dj", {"rooms": "bathroom", "language": lang}, {})
            post.assert_not_called()
            self.assertEqual(app.events, [(dj.RESULT_EVENT, {"speech": text})])

    def test_danish_request_answers_in_danish(self):
        app = self.make()
        with patch.object(dj, "post_dj", return_value=(202, "{}")):
            app._on_dj("assist_spotify_dj", {"rooms": "bathroom", "language": "da"}, {})
        self.assertEqual(app.events[0][1]["speech"], "Jeg starter Spotify DJ i badeværelset.")


if __name__ == "__main__":
    unittest.main()
