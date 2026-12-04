"""A resident chooses the recipient of a single wash with the HA script event."""

import asyncio
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from test_washer_restart_survival import NOW, _iso, make_full_init_app, make_store_payload


class WasherOwnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.feedback = Path(tmp.name) / "washer_feedback.json"

    def app(self, **kwargs):
        return make_full_init_app(extra_args={
            "feedback_file": str(self.feedback),
            "confirm_entity": "input_select.washer_confirmed_programme",
        }, **kwargs)

    def running(self):
        payload = make_store_payload(
            state="Running", cycle_id="current", start_time=NOW - timedelta(minutes=45),
            started_by="mikkel", started_by_method="programme_confirmed",
            programme_confirmed_by="mikkel", programme_confirmed_by_user=True,
        )
        return self.app(power_watts=40, store_payload=payload)

    @staticmethod
    def save(app, owner="kristine", revision=0, request_id="save-1", cycle_id="current"):
        app._on_set_wash_owner("washer_set_owner", {
            "owner": owner, "revision": revision, "request_id": request_id, "cycle_id": cycle_id,
        }, {})

    @staticmethod
    def attrs(app):
        return app.attrs_store["sensor.washer_state"]

    def test_running_selection_survives_ha_restart_and_keeps_programme_setter(self):
        app = self.running()
        self.save(app)
        self.assertEqual(self.attrs(app)["wash_owner_request_id"], "save-1")
        self.assertEqual(self.attrs(app)["programme_confirmed_by"], "mikkel")
        self.assertEqual(self.attrs(app)["started_by"], "mikkel")

        restarted = self.app(power_watts=40, store_payload=app._cycle_store.load())
        self.assertEqual(self.attrs(restarted)["wash_owner_cycle_id"], "current")
        self.assertEqual(self.attrs(restarted)["wash_owner"], "kristine")
        self.assertEqual(self.attrs(restarted)["wash_owner_revision"], 1)
        self.assertEqual(self.attrs(restarted)["programme_confirmed_by"], "mikkel")

    def test_durable_selection_wins_if_an_app_reload_still_sees_the_old_ha_attributes(self):
        app = self.running()
        stale = dict(self.attrs(app))
        self.save(app)
        restarted = self.app(
            sensor_state="Running", sensor_attrs=stale, power_watts=40,
            store_payload=app._cycle_store.load(),
        )
        self.assertEqual(self.attrs(restarted)["wash_owner"], "kristine")
        self.assertEqual(self.attrs(restarted)["wash_owner_request_id"], "save-1")

    def test_competing_edits_and_retransmission_use_revision_and_request_id(self):
        app = self.running()
        self.save(app)
        self.save(app, owner="claudia", request_id="other-browser")
        self.save(app)
        self.assertEqual(self.attrs(app)["wash_owner"], "kristine")
        self.assertEqual(self.attrs(app)["wash_owner_revision"], 1)
        self.save(app, owner="claudia", revision=1, request_id="save-2")
        self.assertEqual(self.attrs(app)["wash_owner"], "claudia")
        self.assertEqual(self.attrs(app)["wash_owner_revision"], 2)

    def test_disk_failure_never_confirms_selection(self):
        app = self.running()
        app._cycle_store.save = lambda payload: False
        self.save(app)
        self.assertEqual(self.attrs(app)["wash_owner"], "")
        self.assertEqual(self.attrs(app)["wash_owner_revision"], 0)

    def test_delayed_request_from_the_previous_wash_cannot_change_a_new_load(self):
        app = self.running()
        self.save(app)
        app._begin_running_cycle()
        new_id = self.attrs(app)["wash_owner_cycle_id"]
        self.assertNotEqual(new_id, "current")
        self.save(app, owner="claudia", revision=1, request_id="late")
        self.assertEqual(self.attrs(app)["wash_owner"], "")
        self.assertEqual(self.attrs(app)["wash_owner_revision"], 0)

    def test_owner_saved_through_finish_binds_feedback_and_does_not_change_actor(self):
        app = self.running()
        self.save(app)
        app._transition_to_unemptied(skip_announce=True, force=True)
        self.assertEqual(app.state, "Unemptied")
        self.assertEqual(self.attrs(app)["wash_owner_cycle_id"], "current")
        self.assertEqual(json.loads(self.feedback.read_text())["cycles"][-1]["wash_owner"], "kristine")

        self.save(app, owner="claudia", revision=1, request_id="after-finish")
        record = json.loads(self.feedback.read_text())["cycles"][-1]
        self.assertEqual(record["wash_owner"], "claudia")
        self.assertEqual(record["started_by"], "mikkel")
        self.assertEqual(record["confirmed_by"], "mikkel")
        self.assertEqual(record["attribution"]["start"]["method"], "programme_confirmed")
        self.assertEqual(self.attrs(app)["wash_owner_request_id"], "after-finish")

        restarted = self.app(store_payload=app._cycle_store.load())
        self.assertEqual(restarted.state, "Unemptied")
        self.assertEqual(self.attrs(restarted)["wash_owner"], "claudia")
        self.assertEqual(self.attrs(restarted)["wash_owner_cycle_id"], "current")

    def test_legacy_record_is_bound_by_detection_time_even_with_later_history_record(self):
        done = NOW - timedelta(minutes=20)
        legacy = {"ts": _iso(done), "detected_at": _iso(done), "started_by": "mikkel"}
        unrelated = {"ts": _iso(NOW), "detected_at": _iso(NOW), "started_by": "claudia"}
        self.feedback.write_text(json.dumps({"cycles": [legacy, unrelated]}))
        app = self.app(store_payload=make_store_payload(
            state="Unemptied", start_time=None, state_since=_iso(done), cycle_id="previous",
        ))
        self.save(app, cycle_id="previous")
        records = json.loads(self.feedback.read_text())["cycles"]
        self.assertEqual(records[0]["wash_owner"], "kristine")
        self.assertEqual(records[0]["started_by"], "mikkel")
        self.assertEqual(records[1], unrelated)

    def test_owner_routes_late_finish_without_changing_outage_target(self):
        app = self.running()
        app.notify_target = "user"
        deliveries = []
        app._notify_mobile = lambda message, target, link: deliveries.append(target)
        app._push_late_finish("Finished", "/now")
        self.save(app)
        app._push_late_finish("Finished", "/now")
        app._push_mobile("Plug unavailable")
        self.assertEqual(deliveries, [["mikkel"], ["kristine"], "user"])
        self.assertEqual(app._confirm_push_target_for({"started_by": "mikkel", "wash_owner": "kristine"}), ["kristine"])

    def test_previous_owner_confirmation_is_cleared_then_transferred_and_dismissed(self):
        app = self.running()
        app.state = "Unemptied"
        app._set_state_entity(state="Unemptied")
        app.confirm_push_enabled = True
        self.feedback.write_text(json.dumps({"cycles": [{
            "ts": _iso(NOW), "wash_owner_cycle_id": "current", "completion_class": "completed",
            "confirm_push_target": ["mikkel"],
        }]}))
        deliveries = []
        tasks = []

        class FakeNotifier:
            async def clear_notification(self, target, **kwargs):
                await asyncio.sleep(0)
                deliveries.append(("clear", target))

            async def notify(self, target, **kwargs):
                await asyncio.sleep(0)
                deliveries.append(("notify", target))

        app.get_app = lambda name: FakeNotifier()
        app.create_task = tasks.append
        self.save(app)
        record = json.loads(self.feedback.read_text())["cycles"][-1]
        app._dismiss_confirm_push(record)

        async def deliver():
            await asyncio.gather(*tasks)

        asyncio.run(deliver())
        self.assertEqual(deliveries, [
            ("clear", ["mikkel"]), ("notify", ["kristine"]), ("clear", ["kristine"]),
        ])
