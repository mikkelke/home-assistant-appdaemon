"""AssistRooms: the Sonos duck while a satellite is busy, and room music intents."""

from __future__ import annotations

import copy
import json
import ssl
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call, patch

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

import assist_rooms as ar  # noqa: E402

BATHROOM = "media_player.bathroom"
BEDROOM = "media_player.bedroom"
KITCHEN = "media_player.kitchen"
GUEST_BATHROOM = "media_player.guest_bathroom"
CLAUDIAS_ROOM = "media_player.claudias_room"
SATELLITE = "assist_satellite.bathroom_bathroom_display_assist_satellite"
HALLWAY = "assist_satellite.hallway"
ANSWER = "binary_sensor.bathroom_bathroom_display_answer_playing"
MASTER = "input_select.sonos_master_speaker"
SESSIONS = "sensor.music_sessions"
RADIO = "dr_podcasts://radio/p3"
HOST = "192.0.2.10"
BEDROOM_HOST = "10.21.0.160"


def state(value="playing", grouped=False):
    return {"state": value, "attributes": {
        "group_members": [BATHROOM, BEDROOM] if grouped else [BATHROOM],
    }}


def service(name, **data):
    return {"service": f"media_player/{name}", "data": {"entity_id": BATHROOM, **data}}


class IntentDecisions(unittest.TestCase):
    def decide(self, event, full=None, playing_group=None):
        return ar.intent_actions(event, BATHROOM, full or state(),
                                 playing_group=playing_group)

    def test_decisions_do_not_mutate_state(self):
        full = state(grouped=True)
        before = copy.deepcopy(full)
        ar.intent_actions("assist_music_leave", BATHROOM, full)
        self.assertEqual(full, before)

    def test_music_here_joins_elected_group_before_local_playback(self):
        for playback in ("idle", "paused", "playing"):
            with self.subTest(playback=playback):
                self.assertEqual(self.decide("assist_music_here", state(playback),
                                             playing_group=(BEDROOM, [BEDROOM])), [{
                    "event": "request_sonos_group_join",
                    "data": {"master_entity_id": BEDROOM, "slave_entity_id": BATHROOM},
                }])

    def test_music_here_stays_in_elected_group_it_already_belongs_to(self):
        self.assertEqual(self.decide("assist_music_here", state("idle"),
                                     playing_group=(BEDROOM, [BEDROOM, BATHROOM])), [])

    def test_music_here_does_not_start_or_resume_without_a_playing_group(self):
        for value in ("idle", "paused", "off", "unavailable"):
            with self.subTest(value=value):
                self.assertEqual(self.decide("assist_music_here", state(value, grouped=True)), [])

    def test_music_leave_unjoins_group_before_pausing(self):
        self.assertEqual(self.decide("assist_music_leave", state(grouped=True)), [{
            "event": "request_sonos_group_unjoin", "data": {"entity_id": BATHROOM},
        }])

    def test_music_leave_pauses_solo_playback(self):
        self.assertEqual(self.decide("assist_music_leave"), [service("media_pause")])

    def test_music_leave_silent_room_does_nothing(self):
        for value in ("paused", "idle", "off", "unavailable"):
            self.assertEqual(self.decide("assist_music_leave", state(value)), [])

    def test_no_speaker_has_no_intent_actions(self):
        for event in ("assist_music_here", "assist_music_leave"):
            self.assertEqual(ar.intent_actions(event, None, state()), [])


def make_app(duck_hosts=None, states=None, **app_args):
    app = ar.AssistRooms.__new__(ar.AssistRooms)
    app.args = {
        "satellites": {SATELLITE: "bathroom", HALLWAY: "hallway"},
        "speakers": {"bathroom": BATHROOM, "bedroom": BEDROOM},
        "master_select": MASTER, "radio": RADIO,
        "answer_sensors": [ANSWER],
        "duck_hosts": {"bathroom": HOST} if duck_hosts is None else duck_hosts,
        **app_args,
    }
    app.states = {BATHROOM: state(), BEDROOM: state(),
                  SATELLITE: {"state": "idle"}, ANSWER: {"state": "off"},
                  MASTER: {"state": "Bedroom", "attributes": {"master_entity_id": BEDROOM}}}
    app.states.update(states or {})

    def get_state(entity, attribute=None):
        if entity == "media_player":
            return {key: value for key, value in app.states.items()
                    if key.startswith("media_player.")}
        full = app.states.get(entity, {})
        if attribute == "all":
            return full
        if attribute:
            return full.get("attributes", {}).get(attribute)
        return full.get("state")

    app.get_state = get_state
    app.log = MagicMock()
    app.call_service = MagicMock()
    app.fire_event = MagicMock()
    app.listen_state = MagicMock()
    app.listen_event = MagicMock()
    app.run_in = MagicMock()
    app.initialize()
    return app


def feed(app, entity, new):
    old = app.states.get(entity, {}).get("state")
    app.states[entity] = {"state": new}
    app._on_state(entity, "state", old, new, {})


def satellite(app, *states):
    for new in states:
        feed(app, SATELLITE, new)


def answer(app, new):
    feed(app, ANSWER, new)


def fire(timer):
    timer.args[0](timer.kwargs)


def logged(app, prefix, level="INFO"):
    return [call.args[0] for call in app.log.call_args_list
            if call.kwargs.get("level") == level and call.args[0].startswith(prefix)]


class AppTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(ar, "sonos_duck")
        self.duck = patcher.start()
        self.addCleanup(patcher.stop)

    def ducks(self):
        return [call.args for call in self.duck.call_args_list]


class AssistRoomsGlue(AppTest):
    def test_registers_all_satellites_answer_sensors_and_intents(self):
        app = make_app()
        for entity in [*app.args["satellites"], *app.args["answer_sensors"]]:
            self.assertTrue(any(call.args[0] == app._on_state and call.args[1] == entity
                                for call in app.listen_state.call_args_list))
        self.assertEqual(len(app.listen_state.call_args_list), 3)
        self.assertEqual({call.args[1] for call in app.listen_event.call_args_list},
                         {"assist_music_here", "assist_music_leave", "assist_radio",
                          "assist_music_group", "assist_music_everywhere"})

    def test_unknown_or_missing_area_warns_without_actions(self):
        for data in ({}, {"area_id": "unknown"}, {"area_id": "hallway"}):
            for event in ("assist_music_here", "assist_music_leave", "assist_radio"):
                with self.subTest(data=data, event=event):
                    app = make_app()
                    app.log.reset_mock()
                    app._on_intent(event, data, {})
                    app.call_service.assert_not_called()
                    app.fire_event.assert_not_called()
                    app.run_in.assert_not_called()
                    self.assertTrue(any(call.kwargs.get("level") == "WARNING"
                                        for call in app.log.call_args_list))

    def test_music_here_uses_active_room(self):
        app = make_app(states={BATHROOM: state("idle")})
        app._on_intent("assist_music_here", {"area_id": "bathroom"}, {})
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=BEDROOM, slave_entity_id=BATHROOM)
        app.call_service.assert_not_called()

    def test_music_here_keeps_origin_group_when_follower_state_is_stale(self):
        for playback, follower in (("playing", "idle"), ("paused", "playing")):
            with self.subTest(playback=playback):
                app = make_app(speakers={"bathroom": BATHROOM, "guest_bathroom": GUEST_BATHROOM,
                                         "bedroom": BEDROOM}, states={
                    BATHROOM: state(follower),
                    BEDROOM: state("idle"),
                    GUEST_BATHROOM: {"state": playback, "attributes": {
                        "group_members": [GUEST_BATHROOM, BATHROOM],
                    }},
                })
                app._on_intent("assist_music_here", {"area_id": "bathroom"}, {})
                app.call_service.assert_not_called()
                app.fire_event.assert_not_called()

    def test_music_here_prefers_earliest_session_over_selected_master_and_playing_origin(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM, "kitchen": KITCHEN},
                       states={
                           KITCHEN: state(),
                           SESSIONS: {"attributes": {"rooms": {
                               KITCHEN: {"started_at": "2026-10-01T10:00:00+02:00"},
                               BEDROOM: {"started_at": "2026-10-01T08:10:00Z"},
                               BATHROOM: {"started_at": "2026-10-01T08:20:00Z"},
                           }}},
                       })
        app._on_intent("assist_music_here", {"area_id": "bathroom"}, {})
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=KITCHEN, slave_entity_id=BATHROOM)
        app.call_service.assert_not_called()

    def test_music_here_uses_follower_record_for_missing_leader_then_falls_back_to_last_changed(self):
        for follower_record, expected in (
            ({"started_at": "2026-10-01T08:00:00Z"}, KITCHEN),
            ({}, BEDROOM),
            ({"started_at": "2026-10-01T09:00:00Z"}, BEDROOM),
            ({"started_at": "2026-10-01T07:00:00Z"}, BEDROOM),
            ({"started_at": "2026-10-01T08:00:00Z", "stopped_at": "2026-10-01T08:05:00Z"}, BEDROOM),
            ({"started_at": "invalid"}, BEDROOM),
        ):
            with self.subTest(follower_record=follower_record):
                app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM,
                                         "kitchen": KITCHEN, "guest_bathroom": GUEST_BATHROOM},
                               states={
                                   BATHROOM: state("paused"),
                                   KITCHEN: {"state": "playing", "attributes": {
                                       "group_members": [KITCHEN, GUEST_BATHROOM],
                                   }, "last_changed": "2026-10-01T08:20:00Z"},
                                   GUEST_BATHROOM: state(),
                                   BEDROOM: dict(state(), last_changed="2026-10-01T08:10:00Z"),
                                   SESSIONS: {"attributes": {"rooms": {
                                       KITCHEN: {"started_at": "2026-10-01T07:00:00Z",
                                                 "stopped_at": "2026-10-01T07:05:00Z"},
                                       BEDROOM: {"started_at": "2099-10-01T08:10:00Z"},
                                       GUEST_BATHROOM: follower_record,
                                   }}},
                               })
                app._on_intent("assist_music_here", {"area_id": "bathroom"}, {})
                app.fire_event.assert_called_once_with(
                    "request_sonos_group_join", master_entity_id=expected, slave_entity_id=BATHROOM)
                app.call_service.assert_not_called()

    def test_music_here_ignores_private_coordinator_when_public_room_follows_it(self):
        app = make_app(sonos=[BATHROOM, BEDROOM, CLAUDIAS_ROOM], states={
            BATHROOM: state("idle"),
            CLAUDIAS_ROOM: {"state": "playing", "attributes": {
                "group_members": [CLAUDIAS_ROOM, BEDROOM],
            }},
        })
        app._on_intent("assist_music_here", {"area_id": "bathroom"}, {})
        app.call_service.assert_not_called()
        app.fire_event.assert_not_called()

    def test_music_here_reports_only_this_correlated_request(self):
        for local_state, remote_state, status in (
            ("idle", "playing", "requested"),
            ("playing", "idle", "already"),
            ("paused", "idle", "nothing_playing"),
        ):
            with self.subTest(status=status):
                app = make_app(states={BATHROOM: state(local_state), BEDROOM: state(remote_state)})
                app._on_intent("assist_music_here", {"area_id": "bathroom", "request": "fixture"}, {})
                app.call_service.assert_not_called()
                expected = [call("assist_music_here_result", request="fixture", status=status)]
                if status == "requested":
                    expected.insert(0, call("request_sonos_group_join",
                                            master_entity_id=BEDROOM, slave_entity_id=BATHROOM))
                self.assertEqual(app.fire_event.call_args_list, expected)

    def test_music_here_prefers_origin_when_start_times_are_unknown(self):
        app = make_app()
        app._on_intent("assist_music_here", {"area_id": "bathroom"}, {})
        app.fire_event.assert_not_called()
        app.call_service.assert_not_called()

    def test_music_here_skips_tv_even_when_it_started_first(self):
        for tv in ({"source": "TV"}, {"app_id": "tv"},
                   {"media_content_id": "x-sonos-htastream:example"}):
            with self.subTest(tv=tv):
                app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM, "kitchen": KITCHEN},
                               states={
                                   BATHROOM: state("idle"),
                                   KITCHEN: {"state": "playing", "attributes": tv,
                                             "last_changed": "2026-10-01T08:00:00Z"},
                                   BEDROOM: dict(state(), last_changed="2026-10-01T08:10:00Z"),
                               })
                app._on_intent("assist_music_here", {"area_id": "bathroom"}, {})
                app.fire_event.assert_called_once_with(
                    "request_sonos_group_join", master_entity_id=BEDROOM, slave_entity_id=BATHROOM)
                app.call_service.assert_not_called()

    def test_kitchen_radio_uses_coordinator_even_with_empty_or_stale_follower_list(self):
        for follower_members in ([], [GUEST_BATHROOM, KITCHEN, BEDROOM]):
            with self.subTest(follower_members=follower_members):
                app = make_app(speakers={"kitchen": KITCHEN},
                               sonos=[KITCHEN, GUEST_BATHROOM, CLAUDIAS_ROOM])
                app.states[KITCHEN] = {"state": "playing", "attributes": {
                    "group_members": follower_members, "source": "Spotify",
                }}
                app.states[CLAUDIAS_ROOM] = {"state": "playing", "attributes": {
                    "group_members": [CLAUDIAS_ROOM, KITCHEN, BATHROOM],
                }}
                app._on_intent("assist_radio", {"area_id": "kitchen"}, {})
                app.call_service.assert_called_once_with(
                    "media_player/play_media", entity_id=CLAUDIAS_ROOM,
                    media_content_id=RADIO, media_content_type="music")
                app.fire_event.assert_not_called()
                app.run_in.assert_not_called()

    def test_kitchen_radio_plays_solo_if_claimed_coordinator_does_not_list_it(self):
        app = make_app(speakers={"kitchen": KITCHEN}, sonos=[KITCHEN, GUEST_BATHROOM])
        app.states[KITCHEN] = {"state": "playing", "attributes": {
            "group_members": [GUEST_BATHROOM, KITCHEN],
        }}
        app.states[GUEST_BATHROOM] = {"state": "playing", "attributes": {
            "group_members": [GUEST_BATHROOM, BEDROOM],
        }}
        app._on_intent("assist_radio", {"area_id": "kitchen"}, {})
        app.call_service.assert_called_once_with(
            "media_player/play_media", entity_id=KITCHEN,
            media_content_id=RADIO, media_content_type="music")
        app.fire_event.assert_not_called()
        app.run_in.assert_not_called()


class MusicEverywhere(AppTest):
    def request(self, app, targets=("bathroom", "bedroom", "kitchen"), origin="bathroom", **options):
        app._on_music_everywhere("assist_music_everywhere", {
            "area_id": origin, "target_areas": list(targets), **options,
        }, {})

    def test_expands_existing_playback_on_its_authoritative_coordinator(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM, "kitchen": KITCHEN},
                       sonos=[BATHROOM, BEDROOM, KITCHEN, GUEST_BATHROOM])
        app.states[BATHROOM] = state("idle")
        app.states[BEDROOM] = state("idle")
        app.states[KITCHEN] = state("idle")
        app.states[GUEST_BATHROOM] = {"state": "playing", "attributes": {
            "group_members": [GUEST_BATHROOM, BATHROOM],
        }}
        self.request(app)
        self.assertEqual([call.kwargs for call in app.fire_event.call_args_list], [
            {"master_entity_id": GUEST_BATHROOM, "slave_entity_id": BEDROOM},
            {"master_entity_id": GUEST_BATHROOM, "slave_entity_id": KITCHEN},
        ])
        self.assertTrue(all(call.args == ("request_sonos_group_join",)
                            for call in app.fire_event.call_args_list))
        app.call_service.assert_not_called()
        app.run_in.assert_not_called()

    def test_idle_targets_join_oldest_eligible_music_elsewhere(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM,
                                 "kitchen": KITCHEN, "guest_bathroom": GUEST_BATHROOM},
                       states={
                           BATHROOM: state("idle"),
                           BEDROOM: state("idle"),
                           KITCHEN: dict(state(), last_changed="2026-10-01T08:20:00Z"),
                           GUEST_BATHROOM: dict(state(), last_changed="2026-10-01T08:10:00Z"),
                       })
        self.request(app, targets=("bathroom", "bedroom"))
        self.assertEqual(app.fire_event.call_args_list, [
            call("request_sonos_group_join", master_entity_id=GUEST_BATHROOM, slave_entity_id=BATHROOM),
            call("request_sonos_group_join", master_entity_id=GUEST_BATHROOM, slave_entity_id=BEDROOM),
        ])
        app.call_service.assert_not_called()
        app.run_in.assert_not_called()

    def test_in_scope_playback_wins_over_older_music_elsewhere(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM, "kitchen": KITCHEN},
                       states={
                           BATHROOM: state("idle"),
                           BEDROOM: dict(state(), last_changed="2026-10-01T08:20:00Z"),
                           KITCHEN: dict(state(), last_changed="2026-10-01T08:00:00Z"),
                       })
        self.request(app, targets=("bathroom", "bedroom"))
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=BEDROOM, slave_entity_id=BATHROOM)
        app.call_service.assert_not_called()
        app.run_in.assert_not_called()

    def test_shared_request_prefers_earliest_music_in_scope_and_ignores_tv(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM,
                                 "kitchen": KITCHEN, "guest_bathroom": GUEST_BATHROOM},
                       states={
                           BATHROOM: dict(state(), last_changed="2026-10-01T08:20:00Z"),
                           BEDROOM: dict({"state": "playing", "attributes": {"source": "TV"}}, last_changed="2026-10-01T07:00:00Z"),
                           KITCHEN: dict(state(), last_changed="2026-10-01T08:00:00Z"),
                           GUEST_BATHROOM: state("idle"),
                       })
        self.request(app, targets=("bathroom", "bedroom", "kitchen", "guest_bathroom"))
        self.assertEqual(app.fire_event.call_args_list, [
            call("request_sonos_group_join", master_entity_id=KITCHEN, slave_entity_id=BATHROOM),
            call("request_sonos_group_join", master_entity_id=KITCHEN, slave_entity_id=BEDROOM),
            call("request_sonos_group_join", master_entity_id=KITCHEN, slave_entity_id=GUEST_BATHROOM),
        ])
        app.call_service.assert_not_called()

    def test_explicit_join_only_never_resumes_or_starts_radio(self):
        app = make_app(states={BATHROOM: state("paused"), BEDROOM: state("idle")})
        self.request(app, targets=("bathroom", "bedroom"), join_only=True)
        app.call_service.assert_not_called()
        app.fire_event.assert_not_called()
        app.run_in.assert_not_called()

    def test_dispatches_p3_once_and_waits_until_playback_becomes_visible(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM, "kitchen": KITCHEN})
        app.states.update({player: state("idle") for player in (BATHROOM, BEDROOM, KITCHEN)})
        self.request(app)
        app.call_service.assert_called_once_with(
            "media_player/play_media", entity_id=BATHROOM,
            media_content_id=RADIO, media_content_type="music")
        for _ in range(9):
            fire(app.run_in.call_args)
            app.fire_event.assert_not_called()
        app.states[BATHROOM] = state("playing", grouped=True)
        fire(app.run_in.call_args)
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=BATHROOM, slave_entity_id=KITCHEN)
        self.assertEqual(app.call_service.call_count, 1)

    def test_resumes_paused_origin_coordinator_and_keeps_already_grouped_bathrooms(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM,
                                 "guest_bathroom": GUEST_BATHROOM})
        app.states[BATHROOM] = state("idle")
        app.states[BEDROOM] = state("idle")
        app.states[GUEST_BATHROOM] = {"state": "paused", "attributes": {
            "group_members": [GUEST_BATHROOM, BATHROOM],
        }}
        self.request(app, targets=("bathroom", "guest_bathroom", "bedroom"))
        app.call_service.assert_called_once_with("media_player/media_play", entity_id=GUEST_BATHROOM)
        fire(app.run_in.call_args)
        app.fire_event.assert_not_called()
        app.states[GUEST_BATHROOM]["state"] = "playing"
        fire(app.run_in.call_args)
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=GUEST_BATHROOM, slave_entity_id=BEDROOM)

    def test_origin_playing_coordinator_wins_over_the_selected_playing_master(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM,
                                 "guest_bathroom": GUEST_BATHROOM})
        app.states[BATHROOM] = state("idle")
        app.states[GUEST_BATHROOM] = {"state": "playing", "attributes": {
            "group_members": [GUEST_BATHROOM, BATHROOM],
        }}
        self.request(app, targets=("bathroom", "guest_bathroom", "bedroom"))
        app.call_service.assert_not_called()
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=GUEST_BATHROOM, slave_entity_id=BEDROOM)

    def test_extends_active_in_scope_playback_before_resuming_paused_origin(self):
        app = make_app()
        app.states[BATHROOM] = state("paused")
        self.request(app, targets=("bathroom", "bedroom"))
        app.call_service.assert_not_called()
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=BEDROOM, slave_entity_id=BATHROOM)

    def test_does_not_start_or_resume_an_idle_or_paused_group_with_out_of_scope_members(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM},
                       sonos=[BATHROOM, BEDROOM, GUEST_BATHROOM])
        app.states[BEDROOM] = state("idle")
        for playback in ("idle", "paused"):
            with self.subTest(playback=playback):
                app.call_service.reset_mock()
                app.states[BATHROOM] = state(playback)
                app.states[GUEST_BATHROOM] = {"state": playback, "attributes": {
                    "group_members": [GUEST_BATHROOM, BATHROOM],
                }}
                self.request(app, targets=("bathroom", "bedroom"))
                app.call_service.assert_called_once_with(
                    "media_player/play_media", entity_id=BEDROOM,
                    media_content_id=RADIO, media_content_type="music")
                app.fire_event.assert_not_called()

    def test_unavailable_origin_starts_p3_on_an_available_target_without_pairing_bathrooms(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM,
                                 "guest_bathroom": GUEST_BATHROOM})
        app.states.update({
            BATHROOM: state("unavailable"), BEDROOM: state("idle"), GUEST_BATHROOM: state("idle"),
        })
        self.request(app, targets=("bathroom", "bedroom"))
        app.call_service.assert_called_once_with(
            "media_player/play_media", entity_id=BEDROOM,
            media_content_id=RADIO, media_content_type="music")
        app.fire_event.assert_not_called()
        app.states[BEDROOM] = state("playing")
        fire(app.run_in.call_args)
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=BEDROOM, slave_entity_id=BATHROOM)

    def test_dispatched_radio_without_visible_playback_does_not_join_rooms(self):
        app = make_app()
        app.states.update({player: state("idle") for player in (BATHROOM, BEDROOM)})
        self.request(app, targets=("bathroom", "bedroom"))
        for _ in range(ar.MUSIC_START_GIVE_UP_S):
            fire(app.run_in.call_args)
        self.assertEqual(app.run_in.call_count, ar.MUSIC_START_GIVE_UP_S)
        app.fire_event.assert_not_called()
        self.assertEqual(app.call_service.call_count, 1)
        self.assertEqual(logged(app, "assist_music_everywhere", level="WARNING"),
                         ["assist_music_everywhere: playback did not become visible"])

    def test_new_request_without_origin_uses_master_and_invalidates_old_join_poll(self):
        app = make_app(speakers={"bathroom": BATHROOM, "bedroom": BEDROOM, "kitchen": KITCHEN})
        app.states.update({player: state("idle") for player in (BATHROOM, BEDROOM, KITCHEN)})
        self.request(app)
        old = app.run_in.call_args

        app.states[BEDROOM] = state("playing")
        self.request(app, targets=("bathroom", "bedroom"), origin=None)
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=BEDROOM, slave_entity_id=BATHROOM)
        app.states[BATHROOM] = state("playing")
        fire(old)
        self.assertEqual(app.fire_event.call_count, 1)

    def test_no_targets_cannot_start_music(self):
        app = make_app()
        self.request(app, targets=())
        app.call_service.assert_not_called()
        app.fire_event.assert_not_called()
        app.run_in.assert_not_called()


class MultiRoomRadio(AppTest):
    def test_two_rooms_play_as_one_group(self):
        for area_id in ("bathroom,bedroom", ["bathroom", "bedroom"]):
            with self.subTest(area_id=area_id):
                app = make_app()
                app._on_intent("assist_radio", {"area_id": area_id}, {})
                app.call_service.assert_called_once_with(
                    "media_player/play_media", entity_id=BATHROOM,
                    media_content_id=RADIO, media_content_type="music")
                app.fire_event.assert_not_called()
                timer = app.run_in.call_args
                self.assertEqual(timer.args[1], ar.RADIO_JOIN_S)
                fire(timer)
                app.fire_event.assert_called_once_with(
                    "request_sonos_group_join", master_entity_id=BATHROOM, slave_entity_id=BEDROOM)

    def test_multi_room_radio_keeps_existing_group_and_adds_only_missing_rooms(self):
        app = make_app(speakers={"kitchen": KITCHEN, "bathroom": BATHROOM, "bedroom": BEDROOM,
                                 "guest_bathroom": GUEST_BATHROOM})
        app.states[GUEST_BATHROOM] = {"state": "playing", "attributes": {
            "group_members": [GUEST_BATHROOM, KITCHEN, BATHROOM],
        }}
        app._on_intent("assist_radio", {"area_id": ["kitchen", "bathroom", "bedroom"]}, {})
        app.call_service.assert_called_once_with(
            "media_player/play_media", entity_id=GUEST_BATHROOM,
            media_content_id=RADIO, media_content_type="music")
        app.fire_event.assert_not_called()
        self.assertEqual(app.run_in.call_count, 1)
        timer = app.run_in.call_args
        self.assertEqual(timer.args[1], ar.RADIO_JOIN_S)
        fire(timer)
        app.fire_event.assert_called_once_with(
            "request_sonos_group_join", master_entity_id=GUEST_BATHROOM, slave_entity_id=BEDROOM)

    def test_one_room_in_a_list_is_the_single_room_path(self):
        app = make_app()
        app._on_intent("assist_radio", {"area_id": ["bedroom"]}, {})
        app.call_service.assert_called_once_with(
            "media_player/play_media", entity_id=BEDROOM,
            media_content_id=RADIO, media_content_type="music")
        app.run_in.assert_not_called()


class DuckGlue(AppTest):
    def test_wake_while_playing_ducks_once_and_never_touches_volume(self):
        app = make_app()
        satellite(app, "listening")
        self.duck.assert_called_once_with(HOST, True)
        app.call_service.assert_not_called()
        self.assertEqual(logged(app, "Ducked"), [f"Ducked {BATHROOM} for assist (bathroom)"])
        self.assertEqual(app._ducked, {"bathroom"})

    def test_replayed_conversation_ducks_each_busy_edge_and_lifts_once_after_the_last(self):
        app = make_app()
        steps = [(SATELLITE, "listening", 1), (SATELLITE, "processing", 2),
                 (SATELLITE, "responding", 2), (ANSWER, "on", 3), (ANSWER, "off", 3),
                 (SATELLITE, "idle", 3), (SATELLITE, "listening", 4),
                 (SATELLITE, "processing", 5), (SATELLITE, "idle", 5)]
        for entity, new, ducks in steps:
            feed(app, entity, new)
            self.assertEqual(self.duck.call_count, ducks, (entity, new))
        self.assertEqual(set(self.ducks()), {(HOST, True)})
        self.assertEqual(logged(app, "Ducked"), [f"Ducked {BATHROOM} for assist (bathroom)"])
        timers = app.run_in.call_args_list
        self.assertEqual([timer.args[1] for timer in timers], [ar.QUIET_S] * 4)

        for timer in timers[:3]:
            fire(timer)
        self.assertEqual(self.duck.call_count, 5)
        self.assertEqual(app._ducked, {"bathroom"})
        self.assertEqual(logged(app, "Unducked"), [])

        fire(timers[3])
        self.assertEqual(self.ducks()[5:], [(HOST, False)])
        self.assertFalse(app._ducked)
        for timer in timers:
            fire(timer)
        self.assertEqual(self.ducks()[5:], [(HOST, False)])
        self.assertEqual(logged(app, "Unducked"), [f"Unducked {BATHROOM} (bathroom)"])
        self.assertEqual(logged(app, "Ducked"), [f"Ducked {BATHROOM} for assist (bathroom)"])

    def test_processing_to_idle_ends_the_conversation(self):
        app = make_app()
        satellite(app, "listening", "processing", "idle")
        self.assertEqual(self.duck.call_count, 2)
        fire(app.run_in.call_args)
        self.assertEqual(self.ducks(), [(HOST, True), (HOST, True), (HOST, False)])
        self.assertFalse(app._ducked)

    def test_responding_without_an_answer_ends_the_conversation(self):
        app = make_app()
        satellite(app, "listening", "processing", "responding")
        self.assertEqual(self.duck.call_count, 2)
        fire(app.run_in.call_args)
        self.assertEqual(self.ducks(), [(HOST, True), (HOST, True), (HOST, False)])
        self.assertFalse(app._ducked)

    def test_satellite_going_away_ends_the_conversation(self):
        for new in ("unavailable", "unknown", None):
            with self.subTest(new=new):
                self.duck.reset_mock()
                app = make_app()
                satellite(app, "listening", new)
                fire(app.run_in.call_args)
                self.assertEqual(self.ducks(), [(HOST, True), (HOST, False)])
                self.assertFalse(app._ducked)

    def test_follow_up_inside_the_quiet_time_keeps_the_duck(self):
        app = make_app()
        satellite(app, "listening", "responding", "idle", "listening")
        for timer in app.run_in.call_args_list:
            fire(timer)
        self.assertEqual(self.ducks(), [(HOST, True), (HOST, True)])
        self.assertEqual(app._ducked, {"bathroom"})

    def test_room_that_is_not_playing_gets_no_duck_timer_or_unduck(self):
        for value in ("paused", "idle", "off", "unavailable", "unknown", None):
            with self.subTest(value=value):
                self.duck.reset_mock()
                app = make_app()
                app.states[BATHROOM] = state(value)
                satellite(app, "listening", "processing", "responding", "idle")
                answer(app, "on")
                answer(app, "off")
                self.duck.assert_not_called()
                app.run_in.assert_not_called()
                app.call_service.assert_not_called()
                app.log.assert_not_called()
                self.assertFalse(app._ducked)

    def test_music_started_mid_conversation_is_ducked_at_the_next_busy_edge(self):
        app = make_app()
        app.states[BATHROOM] = state("idle")
        satellite(app, "listening")
        self.duck.assert_not_called()
        app.states[BATHROOM] = state("playing")
        satellite(app, "processing")
        self.assertEqual(self.ducks(), [(HOST, True)])
        self.assertEqual(logged(app, "Ducked"), [f"Ducked {BATHROOM} for assist (bathroom)"])
        satellite(app, "idle")
        fire(app.run_in.call_args)
        self.assertEqual(self.ducks(), [(HOST, True), (HOST, False)])

    def test_failed_duck_warns_once_and_owns_nothing(self):
        app = make_app()
        self.duck.side_effect = OSError("unreachable")
        satellite(app, "listening")
        self.assertEqual(app.log.call_count, 1)
        warning = logged(app, "Sonos duck", level="WARNING")
        self.assertEqual(len(warning), 1)
        self.assertIn("OSError: unreachable", warning[0])
        self.assertFalse(app._ducked)
        satellite(app, "idle")
        app.run_in.assert_not_called()
        self.duck.assert_called_once_with(HOST, True)

    def test_failed_duck_is_tried_again_at_the_next_busy_edge(self):
        app = make_app()
        self.duck.side_effect = [OSError("unreachable"), None]
        satellite(app, "listening", "processing")
        self.assertEqual(self.ducks(), [(HOST, True), (HOST, True)])
        self.assertEqual(app._ducked, {"bathroom"})
        self.assertEqual(logged(app, "Ducked"), [f"Ducked {BATHROOM} for assist (bathroom)"])

    def test_failed_unduck_warns_and_forgets_the_duck(self):
        app = make_app()
        satellite(app, "listening", "idle")
        timer = app.run_in.call_args
        self.duck.side_effect = OSError("unreachable")
        fire(timer)
        self.assertEqual(len(logged(app, "Sonos unduck", level="WARNING")), 1)
        self.assertEqual(logged(app, "Unducked"), [])
        self.assertFalse(app._ducked)
        fire(timer)
        self.assertEqual(self.ducks(), [(HOST, True), (HOST, False)])

    def test_room_without_a_host_does_nothing(self):
        app = make_app(duck_hosts={})
        satellite(app, "listening", "processing", "idle")
        answer(app, "on")
        answer(app, "off")
        self.duck.assert_not_called()
        app.run_in.assert_not_called()
        app.call_service.assert_not_called()
        app.log.assert_not_called()
        self.assertFalse(app._ducked)

    def test_satellite_without_a_speaker_does_nothing(self):
        app = make_app()
        feed(app, HALLWAY, "listening")
        feed(app, HALLWAY, "idle")
        self.duck.assert_not_called()
        app.run_in.assert_not_called()
        app.call_service.assert_not_called()

    def test_answer_sensor_alone_renews_the_duck(self):
        app = make_app()
        satellite(app, "listening", "responding")
        stale = app.run_in.call_args
        answer(app, "on")
        self.assertEqual(self.ducks(), [(HOST, True), (HOST, True)])
        self.assertEqual(logged(app, "Ducked"), [f"Ducked {BATHROOM} for assist (bathroom)"])
        answer(app, "off")
        fire(stale)
        self.assertEqual(self.duck.call_count, 2)
        fire(app.run_in.call_args)
        self.assertEqual(self.ducks()[-1], (HOST, False))
        self.assertFalse(app._ducked)

    def test_answer_sensor_alone_ducks_a_playing_room(self):
        app = make_app()
        answer(app, "on")
        self.duck.assert_called_once_with(HOST, True)
        answer(app, "off")
        fire(app.run_in.call_args)
        self.assertEqual(self.ducks(), [(HOST, True), (HOST, False)])

    def test_kitchen_tablet_ducks_playing_family_room_and_releases_independently_of_bathroom(self):
        kitchen_voice = "sensor.kitchen_tablet_voice_satellite"
        family_hosts = {
            "kitchen": "192.0.2.3",
            "dining_room": "192.0.2.4",
            "living_room": "192.0.2.5",
        }
        family_speakers = {area: f"media_player.{area}" for area in family_hosts}
        rooftop = "media_player.rooftop"
        p3 = {"state": "playing", "attributes": {"media_title": "P3"}}
        app = make_app(
            duck_hosts={"bathroom": HOST, "rooftop": "192.0.2.6", **family_hosts},
            states={**dict.fromkeys(family_speakers.values(), p3), rooftop: p3,
                    kitchen_voice: {"state": "idle"}},
            speakers={"bathroom": BATHROOM, "rooftop": rooftop, **family_speakers},
            answer_sensors=[],
            activity_sensors=[
                {"entity": ANSWER, "area": "bathroom", "states": ["on"]},
                {"entity": kitchen_voice, "areas": list(family_hosts),
                 "states": ["listening", "processing", "responding"]},
            ],
        )
        listeners = [call.args[1] for call in app.listen_state.call_args_list]
        self.assertEqual(listeners.count(kitchen_voice), 1)

        answer(app, "on")
        self.assertEqual(self.ducks(), [(HOST, True)])
        for value in ("listening", "processing", "responding"):
            feed(app, kitchen_voice, value)
        busy_calls = [(HOST, True)] + [(host, True) for host in family_hosts.values()] * 3
        self.assertEqual(self.ducks(), busy_calls)
        app.run_in.assert_not_called()

        feed(app, kitchen_voice, "idle")
        timers = app.run_in.call_args_list
        self.assertEqual([timer.args[1] for timer in timers], [ar.QUIET_S] * 3)
        for timer in timers:
            fire(timer)
        self.assertEqual(self.ducks()[len(busy_calls):], [(host, False) for host in family_hosts.values()])
        self.assertEqual(app._ducked, {"bathroom"})

        answer(app, "off")
        fire(app.run_in.call_args)
        self.assertEqual(self.ducks()[-1], (HOST, False))
        self.assertFalse(app._ducked)
        app.call_service.assert_not_called()

    def test_satellite_ducks_only_its_own_room(self):
        app = make_app(duck_hosts={"bathroom": HOST, "bedroom": BEDROOM_HOST})
        satellite(app, "listening")
        self.duck.assert_called_once_with(HOST, True)
        self.assertEqual(app._ducked, {"bathroom"})
        answer(app, "on")
        self.assertEqual(self.ducks()[1:], [(HOST, True), (BEDROOM_HOST, True)])
        satellite(app, "processing")
        self.assertEqual(self.ducks()[3:], [(HOST, True)])

    def test_answer_sensor_names_no_room_so_it_holds_every_duck_room(self):
        app = make_app(duck_hosts={"bathroom": HOST, "bedroom": BEDROOM_HOST})
        answer(app, "on")
        self.assertEqual(self.ducks(), [(HOST, True), (BEDROOM_HOST, True)])
        self.assertEqual(app._ducked, {"bathroom", "bedroom"})
        answer(app, "off")
        for timer in app.run_in.call_args_list:
            fire(timer)
        self.assertEqual(self.ducks()[2:], [(HOST, False), (BEDROOM_HOST, False)])
        self.assertFalse(app._ducked)

    def test_unchanged_state_is_ignored(self):
        app = make_app()
        app._on_state(SATELLITE, "state", "listening", "listening", {})
        self.duck.assert_not_called()
        self.assertEqual(app._seen[SATELLITE], "idle")

    def test_callback_values_win_over_a_stale_state_store(self):
        app = make_app()
        app._on_state(ANSWER, "state", "off", "on", {})
        self.duck.assert_called_once_with(HOST, True)
        app.states[ANSWER] = {"state": "on"}
        app._on_state(ANSWER, "state", "on", "off", {})
        self.assertEqual(len(app.run_in.call_args_list), 1)

    def test_answer_playing_at_startup_counts(self):
        app = make_app(states={ANSWER: {"state": "on"}})
        satellite(app, "responding")
        self.duck.assert_called_once_with(HOST, True)


class SonosDuckRequest(unittest.TestCase):
    def send(self, duck):
        with patch.object(ar.urllib.request, "urlopen") as urlopen:
            ar.sonos_duck(HOST, duck)
        urlopen.assert_called_once()
        return urlopen

    def check(self, urlopen, action, body):
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url,
                         f"https://{HOST}:1443/api/v1/players/local/playerVolume/{action}")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), body)
        headers = {name.lower(): value for name, value in request.header_items()}
        self.assertEqual(headers["x-sonos-api-key"], "123e4567-e89b-12d3-a456-426655440000")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 2)
        context = urlopen.call_args.kwargs["context"]
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)
        self.assertFalse(context.check_hostname)
        urlopen.return_value.__exit__.assert_called_once()

    def test_duck_asks_for_a_timed_duck(self):
        self.check(self.send(True), "duck", {"durationMillis": 60000})

    def test_unduck_sends_an_empty_body(self):
        self.check(self.send(False), "unduck", {})


if __name__ == "__main__":
    unittest.main()
