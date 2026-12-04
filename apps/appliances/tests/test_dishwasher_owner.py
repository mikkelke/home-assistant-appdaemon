"""Owner controls through the dishwasher's real lifecycle and store."""

import tempfile
import unittest
from datetime import timedelta

import test_dishwasher_attribution as dish


def select_owner(app, cycle_id, owner, revision, request_id):
    app._on_set_cycle_owner("dishwasher_set_owner", {
        "cycle_id": cycle_id, "owner": owner, "revision": revision, "request_id": request_id,
    }, {})


class DishwasherOwnerTests(unittest.TestCase):
    def test_owner_and_starter_survive_restart_and_finished_owner_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = dish.Clock(dish.T0)
            actor = dish.make_actor(clock, [(dish.T0 - timedelta(hours=2), {"mikkel"})])
            first = dish.make_app(tmp, clock, actor)
            first.initialize()
            dish.load_and_start(first, clock, close_at=dish.T0)
            cycle_id = dish.published(first)["cycle_owner_cycle_id"]
            select_owner(first, cycle_id, "kristine", 0, "owner-1")

            clock.now += timedelta(minutes=5)
            running = dish.make_app(tmp, clock, actor, power_w="900")
            running.initialize()
            self.assertEqual(dish.published(running)["cycle_owner"], "kristine")
            self.assertEqual(dish.published(running)["cycle_owner_cycle_id"], cycle_id)
            self.assertEqual(dish.published(running)["started_by"], "mikkel")

            dish.finish(running, clock)
            [record] = dish.feedback_cycles(running)
            self.assertEqual(record["cycle_owner"], "kristine")
            self.assertEqual(record["cycle_owner_cycle_id"], cycle_id)
            self.assertEqual(record["started_by"], "mikkel")
            select_owner(running, cycle_id, "claudia", 1, "owner-2")

            clock.now += timedelta(minutes=1)
            finished = dish.make_app(tmp, clock, actor)
            finished.initialize()
            self.assertEqual(finished.state, "Unemptied")
            self.assertEqual(dish.published(finished)["cycle_owner_cycle_id"], cycle_id)
            self.assertEqual(dish.published(finished)["cycle_owner"], "claudia")
            [record] = dish.feedback_cycles(finished)
            self.assertEqual((record["cycle_owner"], record["started_by"]), ("claudia", "mikkel"))

    def test_recovery_keeps_owner_only_without_evidence_of_a_new_load(self):
        for missed_door in (False, True):
            with self.subTest(missed_door=missed_door), tempfile.TemporaryDirectory() as tmp:
                clock = dish.Clock(dish.T0)
                app = dish.make_app(tmp, clock)
                app.initialize()
                dish.load_and_start(app, clock, close_at=dish.T0)
                cycle_id = dish.published(app)["cycle_owner_cycle_id"]
                select_owner(app, cycle_id, "kristine", 0, "owner-1")
                dish.finish(app, clock)
                clock.now += timedelta(minutes=2)
                if missed_door:
                    app._history[dish.DOOR_SENSOR] = dish.loading_close(clock.now - timedelta(seconds=5))

                app.entities[dish.POWER_SENSOR]["state"] = "900"
                app._power_changed(dish.POWER_SENSOR, None, None, "900", {})

                self.assertEqual(app.state, "Running")
                attrs = dish.published(app)
                if missed_door:
                    self.assertNotEqual(attrs["cycle_owner_cycle_id"], cycle_id)
                    self.assertEqual(attrs["cycle_owner"], "")
                    select_owner(app, cycle_id, "claudia", 1, "stale-owner-edit")
                    self.assertEqual(dish.published(app)["cycle_owner"], "")
                    [previous] = dish.feedback_cycles(app)
                    self.assertEqual(previous["cycle_owner"], "kristine")
                else:
                    self.assertEqual(attrs["cycle_owner_cycle_id"], cycle_id)
                    self.assertEqual(attrs["cycle_owner"], "kristine")
                    self.assertEqual(dish.feedback_cycles(app), [])
