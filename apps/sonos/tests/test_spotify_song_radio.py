import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from spotify_song_radio import SongRadio, select_tracks, spotify_uri

A, B = "spotify:track:" + "a" * 22, "spotify:track:" + "b" * 22


class SongRadioTests(unittest.TestCase):
    def setUp(self):
        self.rows = [(A, "Same name", ["First Artist", "Guest"]), (B, "Same name", ["Second"])]
        self.calls = []
        self.resolver = SongRadio(self.call, "entry")

    def call(self, service, **data):
        self.calls.append((service, data))
        if service == "media_player/browse_media":
            return {"account": {"children": [
                {"title": title, "media_content_id": uri} for uri, title, _ in self.rows
            ]}}
        if data["name"].startswith("https://open.spotify.com/track/"):
            track_id = data["name"].split("/")[-1]
            return {"tracks": [{"name": title, "uri": "library://track/1",
                                "artists": [{"name": a} for a in artists]}
                               for uri, title, artists in self.rows if uri.endswith(track_id)]}
        return {"tracks": []}

    def liked(self, q, action="search"):
        return self.resolver.resolve(action, q, True, "Resident", "account")

    def test_recent_preserves_order_and_exact_spotify_ids(self):
        result = self.liked("")
        self.assertEqual(result["status"], "matches")
        self.assertEqual([x["uri"] for x in result["tracks"]], [A, B])
        self.assertEqual(result["tracks"][0]["artist"], "First Artist, Guest")
        self.assertEqual(self.calls[0][1]["entity_id"], "account")

    def test_same_title_needs_artist_then_exact_uri(self):
        self.assertEqual(self.liked("Same name", "play")["status"], "ambiguous")
        result = self.liked("Same name by First Artist", "play")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["tracks"][0]["uri"], A)
        self.assertEqual(self.liked(B, "play")["tracks"][0]["artist"], "Second")

    def test_missing_title_returns_recent_without_starting_or_claiming_match(self):
        result = self.liked("Sampled another song", "play")
        self.assertEqual(result["status"], "no_match")
        self.assertEqual(result["tracks"][0]["uri"], A)
        self.assertEqual(result["window"], 48)

    def test_other_recording_cannot_be_selected_as_a_saved_track(self):
        uri = "spotify:track:" + "c" * 22
        self.assertEqual(self.liked(uri, "play")["status"], "no_match")

    def test_exact_title_deduped_only_with_same_artist_and_version(self):
        rows = [{"name": "The Song", "uri": u, "version": "", "artists": [{"name": a}]}
                for u, a in [(A, "First"), (B, "Second")]]
        engine = SongRadio(lambda _, **data: {"tracks": rows + rows}, "entry")
        result = engine.resolve("play", "The Song", False, "Resident", "account")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(len(result["tracks"]), 2)

    def test_unknown_link_not_a_spotify_track(self):
        self.assertEqual(spotify_uri("https://example.test/track/" + "a"*22), "")

    def test_blank_play_needs_explicit_selection(self):
        self.assertEqual(self.liked("", "play")["status"], "ambiguous")

    def test_status_when_spotify_unavailable_is_not_an_empty_library(self):
        def broken(*args, **kwargs):
            raise RuntimeError("unavailable")
        with self.assertRaises(RuntimeError):
            SongRadio(broken, "entry").resolve("search", "", True, "Resident", "account")
