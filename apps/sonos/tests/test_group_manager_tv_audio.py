from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_group_manager_wedge import gm, make_app  # noqa: E402

LIVING, KITCHEN, DINING = "media_player.living_room", "media_player.kitchen", "media_player.dining_room"
GUEST_BATHROOM = "media_player.guest_bathroom"
P3 = "library://radio/13"


def make_zone_app(living_attrs):
    app = make_app()
    app.family_zone_speakers = [LIVING, KITCHEN, DINING]
    app.speakers = [LIVING, KITCHEN, DINING, GUEST_BATHROOM]
    app.rooftop_entity = None
    app.family_zone_auto_group_entity = "input_boolean.auto"
    app._family_zone_sync_timeout_s = 15
    states = {
        LIVING: {"state": "playing", "attributes": {"group_members": [LIVING], **living_attrs}},
        KITCHEN: {"state": "idle", "attributes": {"group_members": []}},
        DINING: {"state": "idle", "attributes": {"group_members": []}},
        "input_boolean.auto": {"state": "on", "attributes": {}},
        "media_player.living_room_tv": {"state": "unavailable", "attributes": {}},
    }

    def get_state(entity, attribute=None):
        s = states.get(entity)
        if s is None:
            return None
        if attribute == "all":
            return s
        if attribute:
            return s["attributes"].get(attribute)
        return s["state"]

    app.get_state = get_state
    app.states = states
    app.queued = []
    app._queue_group_operation = lambda op, master, members: app.queued.append((op, master, members))
    return app


class FamilyZoneTvAudioTest(unittest.TestCase):
    def test_tv_audio_on_living_room_does_not_pull_the_zone_in(self):
        app = make_zone_app({"app_id": "tv", "source": "TV", "media_content_id": "homeTheater-input"})
        app._check_family_zone_synchronization()
        self.assertEqual(app.queued, [])

    def test_native_sonos_tv_stream_is_tv_audio(self):
        app = make_zone_app({"media_content_id": "x-sonos-htastream:RINCON_X:spdif"})
        self.assertTrue(app._plays_tv_audio(LIVING))

    def test_solo_radio_still_pulls_the_zone_in(self):
        app = make_zone_app({"app_id": "music_assistant", "media_content_id": P3})
        app._check_family_zone_synchronization()
        self.assertEqual(app.queued, [("join", LIVING, [KITCHEN, DINING])])


class FamilyZoneRadioTest(unittest.TestCase):
    def setUp(self):
        self.app = make_zone_app({
            "group_members": [GUEST_BATHROOM, LIVING], "source": "Spotify",
        })

    def set_kitchen_radio(self, state="playing"):
        self.app.states[KITCHEN] = {"state": state, "attributes": {
            "group_members": [], "media_content_id": P3, "source": "Music Assistant Queue",
        }}

    def test_voice_radio_survives_group_updates_after_the_startup_grace(self):
        now = datetime(2026, 12, 1, 13, 58, 2)
        self.app.datetime = lambda: now
        self.app._queue_group_operation = (
            lambda op, target, members, priority="normal":
            self.app.queued.append((op, target, members))
        )
        self.app._handle_group_unjoin_request(
            "request_sonos_group_unjoin", {"entity_id": KITCHEN, "starting_radio": True}, {})
        self.app._check_family_zone_synchronization()
        self.assertEqual(self.app.queued, [
            ("unjoin", None, [KITCHEN]), ("join", GUEST_BATHROOM, [DINING]),
        ])

        self.app._reset_family_zone_sync_flag()
        now += timedelta(seconds=36)
        self.set_kitchen_radio()
        self.app._check_family_zone_synchronization()
        self.assertEqual(self.app.queued[-1], ("join", GUEST_BATHROOM, [DINING]))
        self.assertEqual(len(self.app.queued), 3)

    def test_stopped_radio_can_rejoin_the_family_zone(self):
        self.set_kitchen_radio("idle")
        self.app._check_family_zone_synchronization()
        self.assertEqual(self.app.queued, [("join", GUEST_BATHROOM, [KITCHEN, DINING])])

    def test_queued_grouping_rechecks_radio_but_explicit_join_still_works(self):
        for priority, joined in (("normal", [DINING]), ("high", [KITCHEN, DINING])):
            with self.subTest(priority=priority):
                executed = []
                self.app._group_operation_queue = [{
                    "type": "join", "target": GUEST_BATHROOM,
                    "members": [KITCHEN, DINING], "priority": priority,
                }]
                self.app._group_operation_in_progress = False
                self.app._execute_group_operation = (
                    lambda op, target, members: executed.append((op, target, members))
                )
                self.set_kitchen_radio()
                self.app._process_group_operation_queue()
                self.assertEqual(executed, [("join", GUEST_BATHROOM, joined)])


if __name__ == "__main__":
    unittest.main()
