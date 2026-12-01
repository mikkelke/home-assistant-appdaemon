"""AssistMyMusic: who is speaking, "play my music" plans and "what is playing" answers."""

from __future__ import annotations

import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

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

import assist_my_music as mm  # noqa: E402

NOW = datetime(2026, 11, 21, 15, 0, tzinfo=timezone.utc)
BATH = "media_player.bathroom"
KITCHEN = "media_player.kitchen"
ACCOUNTS = {"Mikkel": "media_player.spotify_mikkel", "Kristine": "media_player.spotify_kristine",
            "Claudia": "media_player.spotify_claudia"}
SONOS_KEYS = {"bathroom": BATH, "kitchen": KITCHEN}
NAMES = {BATH: "Bathroom", KITCHEN: "Kitchen"}


def account(state="playing", source="OPPO Find X9 Pro", title="Op med ho'det", artist="Natasja",
            uri="spotify:track:2hj4INbCeEhiYsuBgAoNc8"):
    if state == "idle":
        return {"state": "idle", "attributes": {}}
    return {"state": state, "attributes": {"media_content_id": uri, "media_title": title,
                                           "media_artist": artist, "source": source}}


def speaker(state="idle", members=None, title=None, artist=None):
    attrs = {"group_members": members or []}
    if title:
        attrs.update(media_title=title, media_artist=artist)
    return {"state": state, "attributes": attrs}


class ResolveSpeaker(unittest.TestCase):

    def test_identity_wins(self):
        self.assertEqual(mm.resolve_speaker("bathroom", "Mikkel", {"Kristine": "Bathroom"}, None), "Mikkel")

    def test_only_resident_bluetooth_places_there(self):
        ble = {"Mikkel": "Kitchen", "Kristine": "Guest bathroom", "Claudia": "unknown"}
        self.assertEqual(mm.resolve_speaker("guest_bathroom", None, ble, None), "Kristine")

    def test_two_there_falls_back_to_owner(self):
        ble = {"Mikkel": "Bathroom", "Kristine": "Bathroom"}
        self.assertEqual(mm.resolve_speaker("bathroom", None, ble, "Mikkel"), "Mikkel")

    def test_nobody_known(self):
        self.assertIsNone(mm.resolve_speaker("kitchen", None, {"Mikkel": "Bedroom"}, None))


class MyMusicPlan(unittest.TestCase):

    def plan(self, acc, last=None, spk=None):
        return mm.my_music_plan("Kristine", BATH, spk or speaker(), ACCOUNTS["Kristine"], acc, last,
                                SONOS_KEYS, NOW, 7)

    def test_phone_playing_moves_here_and_pauses_phone(self):
        speech, actions = self.plan(account())
        self.assertEqual(speech, "Kristine, your Spotify moves here: Op med ho'det by Natasja.")
        self.assertEqual(actions, [
            {"service": "music_assistant/play_media",
             "data": {"entity_id": BATH, "media_id": "spotify:track:2hj4INbCeEhiYsuBgAoNc8", "enqueue": "replace"}},
            {"service": "music_assistant/play_media", "delay": 2,
             "data": {"entity_id": BATH, "media_id": "spotify:track:2hj4INbCeEhiYsuBgAoNc8", "enqueue": "add",
                      "radio_mode": True}},
            {"service": "media_player/media_pause", "data": {"entity_id": ACCOUNTS["Kristine"]}}])

    def test_paused_phone_plays_without_pause_call(self):
        speech, actions = self.plan(account(state="paused"))
        self.assertEqual(speech, "Kristine, your last song, Op med ho'det by Natasja, then more like it.")
        self.assertEqual([a["service"] for a in actions], ["music_assistant/play_media"] * 2)

    def test_spotify_on_another_sonos_joins_it(self):
        speech, actions = self.plan(account(source="Kitchen + 2"))
        self.assertEqual(speech, "Kristine, your Spotify joins from the kitchen.")
        self.assertEqual(actions, [{"event": "request_sonos_group_join",
                                    "data": {"master_entity_id": KITCHEN, "slave_entity_id": BATH}}])

    def test_already_here(self):
        speech, actions = self.plan(account(source="Bathroom"))
        self.assertEqual((speech, actions), ("Kristine, your Spotify is already playing here.", []))

    def test_idle_uses_remembered_song(self):
        last = {"uri": "spotify:track:x", "title": "Fugle", "artist": "Djämes Braun",
                "at": (NOW - timedelta(days=2)).isoformat()}
        speech, actions = self.plan(account(state="idle"), last)
        self.assertEqual(speech, "Kristine, your last song, Fugle by Djämes Braun, then more like it.")
        self.assertEqual(actions[0]["data"]["media_id"], "spotify:track:x")

    def test_old_song_is_not_lately(self):
        last = {"uri": "spotify:track:x", "title": "Fugle", "artist": "", "at": (NOW - timedelta(days=9)).isoformat()}
        speech, actions = self.plan(account(state="idle"), last)
        self.assertEqual((speech, actions), ("Kristine, you haven't played anything on Spotify lately.", []))

    def test_grouped_speaker_leaves_first(self):
        _, actions = self.plan(account(state="paused"), spk=speaker("playing", [KITCHEN, BATH]))
        self.assertEqual(actions[0], {"event": "request_sonos_group_unjoin", "data": {"entity_id": BATH}})
        self.assertEqual([a.get("delay") for a in actions[1:]], [1, 3])

    def test_music_assistant_stream_is_not_own_listening(self):
        last = {"uri": "spotify:track:x", "title": "Fugle", "artist": "Djämes Braun", "at": NOW.isoformat()}
        speech, actions = self.plan(account(source="Music Assistant Playback"), last)
        self.assertEqual(speech, "Kristine, your last song, Fugle by Djämes Braun, then more like it.")
        self.assertEqual([a["service"] for a in actions], ["music_assistant/play_media"] * 2)

    def test_unknown_person(self):
        self.assertEqual(mm.my_music_plan(None, BATH, {}, None, {}, None, SONOS_KEYS, NOW, 7),
                         ("I can't tell whose music to play.", []))


class WhatIsPlaying(unittest.TestCase):

    def answer(self, states, accounts=None, sessions=None, here=True, spk=BATH):
        acc = {ACCOUNTS[p]: a for p, a in (accounts or {}).items()}
        return mm.what_playing_text(here, spk, states, NAMES, ACCOUNTS, acc, sessions or {})

    def test_jam_names_host_first(self):
        states = {BATH: speaker("playing", title="Sim Sima", artist="Troo.L.S")}
        accounts = {"Mikkel": account(source="Bathroom"), "Kristine": account(source="Bathroom")}
        sessions = {BATH: {"started_at": "2026-11-21T15:00:00+01:00", "started_by": "Kristine and Mikkel"}}
        self.assertEqual(self.answer(states, accounts, sessions), "Kristine's Jam with Mikkel: Sim Sima by Troo.L.S.")

    def test_one_account(self):
        states = {BATH: speaker("playing", members=[BATH, KITCHEN], title="Fugle", artist="Djämes Braun")}
        self.assertEqual(self.answer(states, {"Claudia": account(source="Kitchen")}),
                         "Claudia's Spotify: Fugle by Djämes Braun.")

    def test_started_by_person(self):
        states = {BATH: speaker("playing", title="DR P3")}
        sessions = {BATH: {"started_at": "2026-11-21T15:00:00+01:00", "started_by": "Mikkel",
                           "stopped_at": "2026-11-21T09:00:00+01:00", "stopped_by": "Mikkel"}}
        self.assertEqual(self.answer(states, sessions=sessions), "DR P3, put on by Mikkel.")

    def test_ended_session_and_someone_name_nobody(self):
        states = {BATH: speaker("playing", title="DR P3")}
        ended = {BATH: {"started_at": "2026-11-21T09:00:00+01:00", "started_by": "Mikkel",
                        "stopped_at": "2026-11-21T10:00:00+01:00"}}
        self.assertEqual(self.answer(states, sessions=ended), "DR P3.")
        someone = {BATH: {"started_at": "2026-11-21T09:00:00+01:00", "started_by": "Someone"}}
        self.assertEqual(self.answer(states, sessions=someone), "DR P3.")

    def test_nothing_here_names_the_playing_leader(self):
        states = {BATH: speaker(), KITCHEN: speaker("playing", title="Whine Dat", artist="Kongsted")}
        self.assertEqual(self.answer(states), "Nothing here. The kitchen plays Whine Dat by Kongsted.")

    def test_named_room(self):
        states = {BATH: speaker(), KITCHEN: speaker("playing", title="Whine Dat", artist="Kongsted")}
        self.assertEqual(self.answer(states, here=False, spk=KITCHEN), "In the kitchen: Whine Dat by Kongsted.")

    def test_music_this_app_started(self):
        states = {BATH: speaker("playing", title="Sim Sima", artist="Troo.L.S")}
        mine = {BATH: {"person": "Kristine", "at": "2026-11-21T15:00:00+01:00"}}
        before = {BATH: {"started_at": "2026-11-21T09:00:00+01:00", "started_by": "Mikkel",
                         "stopped_at": "2026-11-21T10:00:00+01:00"}}
        answer = mm.what_playing_text(True, BATH, states, NAMES, ACCOUNTS, {}, before, mine=mine)
        self.assertEqual(answer, "Kristine's music: Sim Sima by Troo.L.S.")
        stopped = {BATH: {"stopped_at": "2026-11-21T15:10:00+01:00"}}
        self.assertEqual(mm.what_playing_text(True, BATH, states, NAMES, ACCOUNTS, {}, stopped, mine=mine),
                         "Sim Sima by Troo.L.S.")
        newer = {BATH: {"started_at": "2026-11-21T15:20:00+01:00", "started_by": "Mikkel"}}
        self.assertEqual(mm.what_playing_text(True, BATH, states, NAMES, ACCOUNTS, {}, newer, mine=mine),
                         "Sim Sima by Troo.L.S, put on by Mikkel.")

    def test_room_name_given(self):
        states = {BATH: speaker(), KITCHEN: speaker()}
        self.assertEqual(mm.what_playing_text(False, KITCHEN, states, NAMES, ACCOUNTS, {}, {}, "family room"),
                         "Nothing is playing in the family room.")

    def test_title_from_account_when_speaker_has_none(self):
        states = {BATH: speaker("playing")}
        self.assertEqual(self.answer(states, {"Mikkel": account(source="Bathroom")}),
                         "Mikkel's Spotify: Op med ho'det by Natasja.")

    def test_silent_house(self):
        self.assertEqual(self.answer({BATH: speaker(), KITCHEN: speaker()}), "Nothing is playing here.")


if __name__ == "__main__":
    unittest.main()


class SongRadioIdentity(unittest.TestCase):
    def setUp(self):
        from unittest.mock import Mock
        import time
        self.app = object.__new__(mm.AssistMyMusic)
        self.app.accounts = ACCOUNTS
        self.app.get_state = Mock(side_effect=lambda entity, attribute: {
            "person.mikkel": "owner", "person.kristine": "resident"
        }.get(entity))
        self.app.satellites = {"sat": "bathroom"}
        self.app.radio_contexts = {"sat": ("run", time.monotonic())}
        self.app._speaker_in = Mock(return_value="Mikkel")

    def test_authenticated_resident_uses_own_library(self):
        self.assertEqual(self.app._radio_listener({"id": "run", "user_id": "resident"}), "Kristine")
        self.assertIsNone(self.app._radio_listener({"id": "run", "user_id": "guest"}))

    def test_anonymous_requires_matching_live_satellite_run(self):
        self.assertIsNone(self.app._radio_listener({}))
        self.assertIsNone(self.app._radio_listener({"id": "other"}))
        self.assertEqual(self.app._radio_listener({"id": "run"}), "Mikkel")
        self.app._speaker_in.assert_called_once_with("bathroom", allow_room_owner=False)
        self.app.radio_contexts = {"sat": ("run", 0)}
        self.assertIsNone(self.app._radio_listener({"id": "run"}))


class PersonalRoomMusic(unittest.TestCase):
    def setUp(self):
        self.app = object.__new__(mm.AssistMyMusic)
        self.app.accounts = ACCOUNTS
        self.app.speakers = {"bathroom": BATH, "kitchen": KITCHEN, "bedroom": "media_player.bedroom"}
        self.app.sonos = list(self.app.speakers.values())
        self.app.satellites = {"bath-sat": "bathroom"}
        self.app.personal_satellites = {"bath-sat": "bathroom", "kitchen-sat": "kitchen"}
        self.app.radio_contexts = {"bath-sat": ("bath-run", 90), "kitchen-sat": ("kitchen-run", 99)}
        self.app.ble_areas = {"Kristine": "ble.kristine", "Mikkel": "ble.mikkel"}
        self.app.identity = {"bathroom": {"entity": "display", "state": "mikkel", "person": "Mikkel"}}
        self.app.owners = {"bathroom": "Mikkel"}
        self.app.last = {}
        self.app.recent_days = 7
        self.app.personal_room_generation = {}
        self.app.started_here = {}
        self.app.fire_event = Mock()
        self.app.call_service = Mock(return_value={"success": True})
        self.app.run_in = Mock()
        self.app.log = Mock()
        self.states = {KITCHEN: speaker(), BATH: speaker(), ACCOUNTS["Kristine"]: account(),
                       "ble.kristine": {"state": "Kitchen"}, "ble.mikkel": {"state": "Bedroom"},
                       "person.mikkel": {"attributes": {"user_id": "mikkel-id"}},
                       "person.kristine": {"attributes": {"user_id": "kristine-id"}}}
        self.app.get_state = self.get_state
        clock = patch.object(mm, "monotonic", return_value=100)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def get_state(self, entity, attribute=None):
        if entity == "media_player":
            return {key: value for key, value in self.states.items() if key.startswith("media_player.")}
        state = self.states.get(entity, {})
        if attribute == "all":
            return state
        if attribute:
            return state.get("attributes", {}).get(attribute)
        return state.get("state")

    def request(self, area="kitchen", context=None, request="test"):
        data = {"request": request, "area_id": area,
                "metadata": {"context": {"id": "kitchen-run", "user_id": "mikkel-id"} if context is None else context}}
        self.app._on_personal_room_music(mm.PERSONAL_ROOM_EVENT, data, {})

    def run_scheduled(self):
        callback, _delay = self.app.run_in.call_args.args
        callback(self.app.run_in.call_args.kwargs)

    def assert_status(self, status, request="test"):
        self.app.fire_event.assert_called_with(mm.PERSONAL_ROOM_RESULT, request=request, status=status)

    def test_device_account_does_not_override_present_listener_or_pause_phone(self):
        self.request()
        self.assert_status("requested")
        self.assertEqual(self.app.started_here[KITCHEN]["person"], "Kristine")
        uri = self.states[ACCOUNTS["Kristine"]]["attributes"]["media_content_id"]
        self.app.call_service.assert_called_once_with(
            "music_assistant/play_media", entity_id=KITCHEN, media_id=uri, enqueue="replace", hass_timeout=3)
        self.run_scheduled()
        self.app.call_service.assert_called_with(
            "music_assistant/play_media", entity_id=KITCHEN, media_id=uri, enqueue="add", radio_mode=True,
            hass_timeout=3)

    def test_missing_origin_does_not_default_to_bathroom(self):
        self.request(area=None)
        self.assert_status("unknown_room")
        self.app.call_service.assert_not_called()

    def test_unmatched_context_at_shared_satellite_never_uses_device_account(self):
        self.request(context={"id": "different", "user_id": "mikkel-id"})
        self.assert_status("ambiguous")
        self.app.call_service.assert_not_called()

    def test_conflicting_bathroom_presence_does_not_use_room_owner(self):
        self.states["ble.kristine"] = {"state": "Bathroom"}
        self.states["display"] = {"state": "mikkel"}
        self.request(area="bathroom", context={"id": "bath-run"})
        self.assert_status("ambiguous")
        self.app.call_service.assert_not_called()

    def test_own_local_solo_spotify_can_keep_playing(self):
        self.states[KITCHEN] = speaker("playing")
        self.states[ACCOUNTS["Kristine"]] = account(source="Kitchen")
        self.request()
        self.assert_status("already_playing")
        self.app.call_service.assert_not_called()

    def test_other_room_spotify_neither_joins_nor_pauses(self):
        self.states[ACCOUNTS["Kristine"]] = account(source="Bathroom")
        self.request()
        self.assert_status("requested")
        self.app.fire_event.assert_called_once_with(mm.PERSONAL_ROOM_RESULT, request="test", status="requested")
        self.assertEqual(self.app.call_service.call_args.kwargs["entity_id"], KITCHEN)

    def test_group_leader_is_not_detached_or_replaced(self):
        self.states[KITCHEN] = speaker("playing", [KITCHEN, BATH])
        self.request()
        self.app.fire_event.assert_called_once_with(mm.PERSONAL_ROOM_RESULT, request="test", status="group_busy")
        self.app.call_service.assert_not_called()

    def test_follower_waits_for_coordinator_to_lose_it_and_rechecks_before_add(self):
        self.states[BATH] = speaker("playing", [BATH, KITCHEN])
        self.request()
        self.app.fire_event.assert_called_once_with("request_sonos_group_unjoin", entity_id=KITCHEN)
        self.app.call_service.assert_not_called()
        self.states[BATH] = speaker("playing")
        self.run_scheduled()
        self.assert_status("requested")
        self.states[BATH] = speaker("playing", [BATH, KITCHEN])
        self.run_scheduled()
        self.assertEqual(self.app.call_service.call_count, 1)

    def test_failed_unjoin_never_replaces_any_queue(self):
        self.states[BATH] = speaker("playing", [BATH, KITCHEN])
        self.request()
        self.clock.return_value = 110
        self.run_scheduled()
        self.assert_status("group_busy")
        self.app.call_service.assert_not_called()

    def test_recent_personal_spotify_used_and_failed_play_does_not_account_or_add(self):
        self.states[ACCOUNTS["Kristine"]] = account(state="idle")
        self.app.last["Kristine"] = {"uri": "spotify:track:recent", "at": datetime.now(timezone.utc).isoformat()}
        self.app.call_service.return_value = {"success": False}
        self.request()
        self.assert_status("unavailable")
        self.assertEqual(self.app.call_service.call_args.kwargs["media_id"], "spotify:track:recent")
        self.assertEqual(self.app.started_here, {})
        self.app.run_in.assert_not_called()
