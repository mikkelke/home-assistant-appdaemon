from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_group_manager_family_detach import (  # noqa: E402
    CLAUDIA_ROOM, CLAUDIA_UID, KITCHEN, LIVING, call, group, make_detach_app,
)


def make_app(twins=(KITCHEN + "_2", LIVING + "_2")):
    app = make_detach_app()
    for twin in twins:
        app.states[twin] = {"state": "playing", "attributes": {}}
    app.calls = []
    app.call_service = lambda service, **data: app.calls.append((service, data["entity_id"]))
    return app


def unjoined(app, member):
    app.calls.clear()
    app._execute_group_operation("unjoin", None, [member])
    return app.calls


class UnjoinTargetTest(unittest.TestCase):
    def test_leader_without_a_queue_leaves_through_its_native_twin(self):
        app = make_app()
        group(app, [KITCHEN, LIVING, CLAUDIA_ROOM])
        self.assertEqual(unjoined(app, KITCHEN), [("media_player/unjoin", KITCHEN + "_2")])

    def test_leader_with_a_queue_follower_and_solo_use_the_base_entity(self):
        app = make_app()
        group(app, [KITCHEN, LIVING])
        app.states[KITCHEN]["attributes"]["active_queue"] = "queue-1"
        self.assertEqual(unjoined(app, KITCHEN), [("media_player/unjoin", KITCHEN)])
        self.assertEqual(unjoined(app, LIVING), [("media_player/unjoin", LIVING)])
        self.assertEqual(unjoined(app, CLAUDIA_ROOM), [("media_player/unjoin", CLAUDIA_ROOM)])

    def test_leader_without_a_twin_uses_the_base_entity(self):
        app = make_app(twins=())
        group(app, [KITCHEN, LIVING])
        self.assertEqual(unjoined(app, KITCHEN), [("media_player/unjoin", KITCHEN)])

    def test_leader_with_an_unavailable_twin_uses_the_base_entity(self):
        app = make_app()
        app.states[KITCHEN + "_2"]["state"] = "unavailable"
        group(app, [KITCHEN, LIVING])
        self.assertEqual(unjoined(app, KITCHEN), [("media_player/unjoin", KITCHEN)])

    def test_person_detach_still_sees_a_native_twin_call(self):
        app = make_app()
        group(app, [KITCHEN, CLAUDIA_ROOM, LIVING])
        app._on_family_unjoin_call(call("unjoin", CLAUDIA_UID, entity_id=[KITCHEN + "_2"]))
        self.assertEqual(app._family_detached_now(), {CLAUDIA_ROOM})
