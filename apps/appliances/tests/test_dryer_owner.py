"""Dryer ownership uses the same durable state and feedback as the dryer cycle."""

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from test_dryer_attribution import Clock, T0, feedback_cycles, finish, load_and_start, make_actor, make_app, published


class DryerOwnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = temp.name
        self.clock = Clock(T0)
        self.actor = make_actor(self.clock, [(T0 - timedelta(hours=2), {"mikkel"})])

    def make_dryer(self, **kwargs):
        app = make_app(self.temp, self.clock, self.actor, **kwargs)
        app.initialize()
        return app

    @staticmethod
    def save(app, token, owner="kristine", revision=0, request_id="save-1"):
        app._on_set_cycle_owner("dryer_set_owner", {
            "cycle_id": token, "owner": owner, "revision": revision, "request_id": request_id,
        }, {})

    def test_owner_survives_reload_and_finish_while_feedback_keeps_the_starter(self):
        app = self.make_dryer()
        load_and_start(app, self.clock, close_at=T0)
        token = published(app)["cycle_owner_cycle_id"]
        stale = dict(published(app))

        self.save(app, token)
        self.save(app, token, owner="claudia", request_id="stale-browser")
        self.save(app, token)
        self.assertEqual(published(app)["cycle_owner"], "kristine")
        self.assertEqual(published(app)["cycle_owner_revision"], 1)

        self.clock.now += timedelta(minutes=5)
        reloaded = self.make_dryer(sensor_state="Running", sensor_attrs=stale, power_w="900")
        self.assertEqual(published(reloaded)["cycle_owner_cycle_id"], token)
        self.assertEqual(published(reloaded)["cycle_owner_request_id"], "save-1")

        restarted = self.make_dryer(sensor_state=None, power_w="900")
        self.assertEqual(published(restarted)["cycle_owner"], "kristine")
        finish(restarted, self.clock)
        self.assertEqual(restarted.state, "Unemptied")
        self.assertEqual(published(restarted)["cycle_owner_cycle_id"], token)
        record = feedback_cycles(restarted)[-1]
        self.assertEqual(record["cycle_owner"], "kristine")
        self.assertEqual(record["started_by"], "mikkel")

        self.save(restarted, token, owner="claudia", revision=1, request_id="after-finish")
        record = feedback_cycles(restarted)[-1]
        self.assertEqual(record["cycle_owner"], "claudia")
        self.assertEqual(record["started_by"], "mikkel")
        self.assertEqual(published(restarted)["cycle_owner_request_id"], "after-finish")

        done = self.make_dryer(sensor_state=None, power_w="0")
        self.assertEqual(published(done)["cycle_owner"], "claudia")
        self.assertEqual(published(done)["cycle_owner_cycle_id"], token)
        done._transition_to_off("Test next load", force=True)
        self.clock.now += timedelta(minutes=5)
        load_and_start(done, self.clock)
        self.assertNotEqual(published(done)["cycle_owner_cycle_id"], token)
        self.save(done, token, revision=2, request_id="delayed-through-new-load")
        self.assertEqual(published(done)["cycle_owner"], "")
        self.assertEqual(published(done)["cycle_owner_revision"], 0)

    def test_older_unemptied_feedback_is_bound_by_its_finish_time(self):
        app = self.make_dryer()
        matched = self.clock.now - timedelta(minutes=15)
        unrelated = {"ts": self.clock.now.isoformat(), "started_by": "claudia"}
        history = {"cycles": [{"ts": matched.isoformat(), "started_by": "mikkel"}, unrelated]}
        Path(app.feedback_file).write_text(json.dumps(history), encoding="utf-8")
        app = self.make_dryer(sensor_state="Unemptied", sensor_attrs={"state_since": matched.isoformat()})
        token = published(app)["cycle_owner_cycle_id"]
        self.save(app, token)

        previous, latest = feedback_cycles(app)
        self.assertEqual(previous["cycle_owner"], "kristine")
        self.assertEqual(previous["started_by"], "mikkel")
        self.assertEqual(latest, unrelated)

    def test_durable_write_failure_does_not_publish_a_dryer_owner(self):
        app = self.make_dryer()
        load_and_start(app, self.clock, close_at=T0)
        app._cycle_store.save = lambda payload: False
        self.save(app, published(app)["cycle_owner_cycle_id"])
        self.assertEqual(published(app)["cycle_owner"], "")
        self.assertEqual(published(app)["cycle_owner_request_id"], "")

    def test_cycle_and_technical_push_targets_are_independent(self):
        app = self.make_dryer()
        load_and_start(app, self.clock, close_at=T0)
        self.save(app, published(app)["cycle_owner_cycle_id"])
        notifications = []

        class FakeNotifier:
            def notify(self, **kwargs):
                notifications.append(kwargs)

        app.get_app = lambda name: FakeNotifier()
        app.create_task = lambda task: None
        app.notify_target = "user"
        app._push_mobile("Late finish", target=app._cycle_owner_notification_target(app.notify_target))
        app._push_mobile("Plug unavailable")
        self.assertEqual([push["target"] for push in notifications], [["kristine"], "user"])
