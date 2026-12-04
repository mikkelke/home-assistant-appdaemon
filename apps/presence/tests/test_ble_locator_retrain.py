# tests/test_ble_locator_retrain.py - scripts/ble_locator_retrain.py: the robot windows it finds, what HA's
# recorder says about where a phone or the robot was (from a recorder in memory), the replay through the deployed
# app's own BleLocator._answer, the deploy gate, the swap of the model file and the one line it sends when it
# keeps the live model. The recorder, the logs and the phone are stand-ins; nothing here touches the box.
# Run from repo root: python3 -m unittest discover -s apps/presence/tests -q

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))

import ble_locator_retrain as R  # noqa: E402

trainer = R.trainer


def at(hour, minute=0, day=3):
    """Epoch seconds of a Copenhagen wall-clock time in December 2026."""
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=R.CPH).timestamp()


def recorder(states):
    """An in-memory recorder holding {entity_id: [(epoch, state), ...]} as HA's tables do."""
    db = sqlite3.connect(":memory:")
    db.execute("create table states_meta (metadata_id integer primary key, entity_id text)")
    db.execute("create table states (metadata_id integer, state text, last_updated_ts real)")
    for i, (entity, rows) in enumerate(states.items()):
        db.execute("insert into states_meta values (?, ?)", (i, entity))
        db.executemany("insert into states values (?, ?, ?)", [(i, state, t) for t, state in rows])
    return db


def truth(states, start=at(0, day=2), end=at(23)):
    db = recorder(states)
    try:
        return R.Truth(db, start, end)
    finally:
        db.close()


def write(path, text):
    Path(path).write_text(text, encoding="utf-8")
    return Path(path)


class Logs(unittest.TestCase):
    def test_a_window_is_a_start_followed_by_an_end_and_one_still_open_is_left_out(self):
        with tempfile.TemporaryDirectory() as d:
            log = write(Path(d) / "log.jsonl", "\n".join([
                json.dumps({"t": 5.0, "device": "x", "event_not": 1}),
                json.dumps({"t": 10.0, "event": "start", "scanners": {"aa": "A"}}),
                json.dumps({"t": 20.5, "event": "end"}),
                json.dumps({"t": 25.0, "event": "end"}),
                json.dumps({"t": 30.0, "event": "start", "scanners": {}}),
                json.dumps({"t": 40.0, "event": "end"}),
                json.dumps({"t": 50.0, "event": "start", "scanners": {}}),
            ]) + "\n")
            self.assertEqual(R.closed_windows(log), [(10.0, 20.5), (30.0, 40.0)])

    def test_the_live_models_windows_come_back_oldest_first(self):
        later = {"start": "2026-11-20T10:00:00Z", "end": "2026-11-20T11:00:00Z"}
        earlier = {"start": "2026-11-18T10:00:00Z", "end": "2026-11-18T11:00:00Z"}
        epoch = lambda window: (trainer.ts(window["start"]), trainer.ts(window["end"]))
        self.assertEqual(R.trained_windows({"trained_windows": [later, earlier]}), [epoch(earlier), epoch(later)])

    def test_readings_come_from_the_log_between_start_and_end_only(self):
        with tempfile.TemporaryDirectory() as d:
            times = (99.9, 100.0, 150.5, 200.0, 300.0)
            rows = (json.dumps({"t": t, "device": "anna"}, separators=(",", ":")) + "\n" for t in times)
            log = write(Path(d) / "readings.jsonl", "".join(rows))
            self.assertEqual([r["t"] for r in R.readings(log, 100.0, 200.0)], [100.0, 150.5])


class NoNewWindow(unittest.TestCase):
    """With no window closed after the live model's last, the live model stays; Mikkel hears of it only when
    the model has had a week."""

    TRAINED = "2026-12-04T12:51:00Z"

    def run_retrain(self, now, windows):
        live = {"trained_at": self.TRAINED,
                "trained_windows": [{"start": "2026-12-04T11:06:45Z", "end": "2026-12-04T11:17:31Z"}]}
        with tempfile.TemporaryDirectory() as d:
            presence = Path(d)
            write(presence / "ble_locator.yaml", yaml.safe_dump({"BleLocator": {"max_model_age_days": 14}}))
            log = write(presence / "beacon_position_log.jsonl", "".join(
                json.dumps({"t": t, "event": e}) + "\n" for a, b in windows for t, e in ((a, "start"), (b, "end"))))
            with patch.object(R, "PRESENCE", presence), patch.object(R, "POSITIONS", log):
                return R.retrain(live, now)

    def test_a_young_model_is_kept_without_a_word(self):
        old_window = (trainer.ts("2026-12-04T11:06:45Z"), trainer.ts("2026-12-04T11:17:31Z"))
        candidate, message, tell = self.run_retrain(trainer.ts("2026-12-07T03:30:00Z"), [old_window])
        self.assertIsNone(candidate)
        self.assertEqual(message, "no robot window since the model of 04.12, valid to 18.12")
        self.assertFalse(tell)

    def test_a_model_a_week_old_is_kept_with_one_line_of_facts(self):
        _, message, tell = self.run_retrain(trainer.ts("2026-12-14T03:30:00Z"), [])
        self.assertEqual(message, "no robot window since the model of 04.12, valid to 18.12")
        self.assertTrue(tell)


class GroundTruth(unittest.TestCase):
    """The room a phone is known to be in from what HA recorded."""

    ALL_AWAY = {f"person.{p}": [(at(0, day=2), "not_home")] for p in R.PEOPLE}

    def test_mikkel_on_the_wireless_charger_at_night_is_in_the_bedroom(self):
        t = truth({"person.mikkel": [(at(20, day=2), "home")], R.CHARGER: [(at(22, day=2), "wireless")]})
        self.assertEqual(t.phone_kinds("mikkel", at(2)), [("night", "Bedroom")])
        self.assertEqual(t.phone_kinds("mikkel", at(12)), [])

    def test_a_phone_that_is_not_home_is_nowhere(self):
        t = truth({"person.mikkel": [(at(1), "not_home")], R.CHARGER: [(at(1), "wireless")]})
        self.assertEqual(t.phone_kinds("mikkel", at(2)), [])

    def test_a_housemate_sleeps_in_her_own_room_when_its_radar_was_on_for_30_percent_of_her_night(self):
        away = {"person.claudia": [(at(0), "home")]}
        on = truth({**away, "binary_sensor.claudias_room_active": [(at(0), "off"), (at(1, 30), "on")]})
        off = truth({**away, "binary_sensor.claudias_room_active": [(at(0), "off")]})
        self.assertEqual(on.phone_kinds("claudia", at(3)), [("night", "Claudias Room")])
        self.assertEqual(off.phone_kinds("claudia", at(3)), [])
        self.assertEqual(on.phone_kinds("claudia", at(8)), [])

    def test_alone_in_the_flat_the_one_room_with_a_radar_on_for_a_minute_is_the_room(self):
        states = {**self.ALL_AWAY, "person.mikkel": [(at(8), "home")],
                  "binary_sensor.kitchen_active": [(at(8), "off"), (at(12), "on")]}
        t = truth(states)
        self.assertEqual(t.phone_kinds("mikkel", at(12, 5)), [("solo", "Kitchen")])
        self.assertEqual(t.phone_kinds("mikkel", at(12) + 30), [])

    def test_with_someone_else_home_or_two_rooms_on_nobody_is_alone(self):
        base = {**self.ALL_AWAY, "person.mikkel": [(at(8), "home")], "binary_sensor.kitchen_active": [(at(8), "on")]}
        other = truth({**base, "person.kristine": [(at(8), "home")]})
        both = truth({**base, "binary_sensor.hallway_active": [(at(9), "on")]})
        self.assertEqual(other.phone_kinds("mikkel", at(12)), [])
        self.assertEqual(both.phone_kinds("mikkel", at(12)), [])

    def test_the_robot_cleaning_means_nobody_is_alone(self):
        states = {**self.ALL_AWAY, "person.mikkel": [(at(8), "home")], "binary_sensor.kitchen_active": [(at(8), "on")],
                  "binary_sensor.rober2_cleaning": [(at(11), "on"), (at(13), "off")]}
        t = truth(states)
        self.assertEqual(t.phone_kinds("mikkel", at(12)), [])
        self.assertEqual(t.phone_kinds("mikkel", at(13) + 120), [])
        self.assertEqual(t.phone_kinds("mikkel", at(13, 10)), [("solo", "Kitchen")])

    def test_mikkel_at_the_bathroom_display_off_the_charger_is_in_the_bathroom(self):
        states = {"person.mikkel": [(at(8), "home")], "sensor.bathroom_display": [(at(8), "mikkel")],
                  R.CHARGER: [(at(8), "none")], "binary_sensor.bathroom_active": [(at(8), "on")]}
        t = truth({**states, "person.kristine": [(at(8), "home")]})
        self.assertEqual(t.phone_kinds("mikkel", at(12)), [("bathdisp", "Bathroom")])

    def test_the_bed_sensor_is_the_bedroom_by_day_and_the_charger_by_night_not_both(self):
        states = {"person.mikkel": [(at(20, day=2), "home")], "person.kristine": [(at(20, day=2), "home")],
                  R.BED: [(at(20, day=2), "on")], R.CHARGER: [(at(20, day=2), "none")]}
        self.assertEqual(truth(states).phone_kinds("mikkel", at(12)), [("bed", "Bedroom")])
        night = truth({**states, R.CHARGER: [(at(22, day=2), "wireless")]})
        self.assertEqual(night.phone_kinds("mikkel", at(2)), [("night", "Bedroom")])

    def test_the_robot_is_known_to_be_in_a_room_once_it_has_been_there_a_minute_on_each_side(self):
        t = truth({"vacuum.rober2": [(at(10), "cleaning")],
                   "sensor.rober2_current_room": [(at(10), "Kitchen1"), (at(10, 10), "Hallway")]})
        self.assertEqual(t.robot_room(at(10, 5)), "Kitchen")
        self.assertIsNone(t.robot_room(at(10, 9) + 30))
        self.assertIsNone(t.robot_room(at(10) + 30))
        self.assertEqual(t.robot_room(at(10, 12)), "Hallway")

    def test_the_robot_is_nowhere_when_it_is_not_cleaning_or_its_room_is_unknown(self):
        docked = truth({"vacuum.rober2": [(at(10), "docked")], "sensor.rober2_current_room": [(at(10), "Kitchen1")]})
        lost = truth({"vacuum.rober2": [(at(10), "cleaning")], "sensor.rober2_current_room": [(at(10), "unknown")]})
        self.assertIsNone(docked.robot_room(at(10, 30)))
        self.assertIsNone(lost.robot_room(at(10, 30)))


SCANNERS = [f"aa:00:00:00:00:0{i}" for i in range(1, 6)]
MEANS = {"Kitchen": [-50, -70, -85, -90, -60], "Living room": [-70, -50, -75, -85, -90],
         "Bedroom": [-90, -80, -50, -70, -75]}
CONFIG = {"interval_s": 5, "fresh_s": 120, "min_scanners": 3, "switch_margin": 0.6, "unreachable_areas": [],
          "devices": [{"name": "anna", "address": "89f35c9874aed44c554015fe6eaa3545",
                       "bermuda_area": "sensor.anna_area"}]}


def model_doc():
    by_address = {s: {"address": s, "name": f"scanner {s[-1]}", "area": "Kitchen"} for s in SCANNERS}
    stats = {room: {s: (m, 6.0, 30) for s, m in zip(SCANNERS, means)} for room, means in MEANS.items()}
    return json.loads(json.dumps(trainer.model_document(list(MEANS), by_address, stats, (0.0, 1.0), {})))


class ReplayThroughTheApp(unittest.TestCase):
    """The replay is the deployed app's own _answer, not a copy of it."""

    @classmethod
    def setUpClass(cls):
        cls.app = R.load_app(ROOT / "apps" / "presence")

    def row(self, room, area="Kitchen", t=1_000_000.0, heard=SCANNERS):
        return {"t": t, "device": "anna", "bermuda_area": area,
                "db": {s: m for s, m in zip(SCANNERS, MEANS[room]) if s in heard}}

    def test_the_model_overrides_a_wrong_area_when_enough_scanners_hear_the_phone(self):
        replay = R.Replay(self.app, model_doc(), CONFIG)
        self.assertEqual(replay.room(self.row("Living room", area="Kitchen")), "Living room")

    def test_with_too_few_scanners_the_answer_is_the_area_bermuda_gave(self):
        replay = R.Replay(self.app, model_doc(), CONFIG)
        self.assertEqual(replay.room(self.row("Living room", area="Kitchen", heard=SCANNERS[:2])), "Kitchen")

    def test_the_filter_carries_over_from_one_row_to_the_next(self):
        replay = R.Replay(self.app, model_doc(), CONFIG)
        for i in range(10):
            replay.room(self.row("Bedroom", area="Bedroom", t=1_000_000.0 + 9 * i))
        between = {"t": 1_000_090.0, "device": "anna", "bermuda_area": "Bedroom",
                   "db": {s: (k + b) / 2 for s, k, b in zip(SCANNERS, MEANS["Kitchen"], MEANS["Bedroom"])}}
        self.assertEqual(replay.room(between), "Bedroom")
        self.assertEqual(R.Replay(self.app, model_doc(), CONFIG).room(between), "Kitchen")

    def test_two_replays_do_not_share_a_filter(self):
        one, two = (R.Replay(self.app, model_doc(), CONFIG) for _ in range(2))
        one.room(self.row("Bedroom", area="Bedroom", t=1_000_000.0))
        self.assertEqual(two.room(self.row("Kitchen", area="Bedroom", t=1_000_009.0)), "Kitchen")


class Gate(unittest.TestCase):
    """The candidate goes live only when no subject is more than MAX_DROP points worse and the held-out
    robot rounds are matched or beaten."""

    def people(self, live_right, candidate_right, rows=1000):
        return {"live": {("mikkel", "night"): [live_right, rows], ("claudia", "solo"): [900, rows]},
                "candidate": {("mikkel", "night"): [candidate_right, rows], ("claudia", "solo"): [905, rows]}}

    ROBOT_SAME = {"live": [980, 1000], "candidate": [985, 1000]}

    def test_a_candidate_that_loses_no_more_than_a_point_anywhere_and_wins_the_robot_rounds_passes(self):
        lines, problems = R.compare(self.people(950, 940), self.ROBOT_SAME)
        self.assertEqual(problems, [])
        self.assertEqual(len(lines), 3)

    def test_a_subject_more_than_a_point_worse_fails_and_is_named(self):
        _, problems = R.compare(self.people(950, 939), self.ROBOT_SAME)
        self.assertEqual(problems, ["mikkel night 1.1 points worse than live"])

    def test_a_better_candidate_cannot_buy_back_a_subject_it_made_worse(self):
        people = self.people(950, 930)
        people["candidate"][("claudia", "solo")] = [1000, 1000]
        self.assertEqual(len(R.compare(people, self.ROBOT_SAME)[1]), 1)

    def test_subjects_with_fewer_than_min_rows_do_not_count(self):
        people = self.people(95, 50, rows=R.MIN_ROWS - 1)
        _, problems = R.compare(people, self.ROBOT_SAME)
        self.assertEqual(problems, ["no subject has 100 labelled rows"])

    def test_worse_than_live_on_the_held_out_robot_rounds_fails(self):
        _, problems = R.compare(self.people(950, 950), {"live": [980, 1000], "candidate": [979, 1000]})
        self.assertEqual(problems, ["held-out robot rounds 0.1 points worse than live"])

    def test_matching_live_on_the_robot_rounds_is_enough(self):
        self.assertEqual(R.compare(self.people(950, 950), {"live": [980, 1000], "candidate": [980, 1000]})[1], [])

    def test_no_held_out_robot_rows_is_no_evidence_and_fails(self):
        _, problems = R.compare(self.people(950, 950), {"live": [0, 0], "candidate": [0, 0]})
        self.assertEqual(problems, ["no held-out robot rows"])

    def test_each_day_with_new_windows_is_left_out_of_the_candidate_that_is_scored_on_it(self):
        day = R.DAY_S
        windows = [(100, 200), (300, 400), (10 * day, 10 * day + 100), (11 * day, 11 * day + 100)]
        points = [{"win": i} for i in range(4)]
        fits, replays = [], []

        def fit(pts, wins, table):
            fits.append(([p["win"] for p in pts], wins))
            return {"fold": len(fits)}

        def replay_robot(app, config, truth, docs, windows_of_the_day, rows):
            replays.append((docs["candidate"], windows_of_the_day))
            return {"live": [8, 10], "candidate": [9, 10]}

        with patch.object(R, "fit", fit), patch.object(R, "replay_robot", replay_robot):
            total = R.held_out_robot(None, None, None, {"live": 1}, points, windows, windows[2:], [], {})
        self.assertEqual(fits, [([0, 1, 3], [windows[0], windows[1], windows[3]]),
                                ([0, 1, 2], [windows[0], windows[1], windows[2]])])
        self.assertEqual(replays, [({"fold": 1}, [windows[2]]), ({"fold": 2}, [windows[3]])])
        self.assertEqual(total, {"live": [16, 20], "candidate": [18, 20]})


class GoingLive(unittest.TestCase):
    LIVE = {"trained_at": "2026-11-27T09:03:00Z", "rooms": ["Kitchen"]}
    CANDIDATE = {"trained_at": "2026-12-07T02:30:00Z", "rooms": ["Kitchen", "Bedroom"]}

    def test_the_live_file_is_kept_under_its_date_and_the_candidate_takes_its_place(self):
        with tempfile.TemporaryDirectory() as d:
            path = write(Path(d) / "ble_locator_model.json", json.dumps(self.LIVE))
            R.deploy(path, self.LIVE, self.CANDIDATE)
            kept = Path(d) / "ble_locator_model.2026-11-27.json"
            self.assertEqual(json.loads(kept.read_text()), self.LIVE)
            self.assertEqual(json.loads(path.read_text()), self.CANDIDATE)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()),
                             ["ble_locator_model.2026-11-27.json", "ble_locator_model.json"])

    def test_a_backup_that_already_exists_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            path = write(Path(d) / "ble_locator_model.json", json.dumps(self.CANDIDATE))
            kept = write(Path(d) / "ble_locator_model.2026-11-27.json", json.dumps(self.LIVE))
            R.deploy(path, {"trained_at": "2026-11-27T20:00:00Z"}, {"trained_at": "2026-12-08T02:30:00Z"})
            self.assertEqual(json.loads(kept.read_text()), self.LIVE)

    def log_with(self, d, *lines):
        return write(Path(d) / "appdaemon.log", "\n".join(lines) + "\n")

    def test_the_log_must_show_the_new_models_date_loaded_after_the_swap(self):
        since = dt.datetime(2026, 12, 7, 1, 30, 0, tzinfo=dt.timezone.utc)
        line = "{} INFO BleLocator: BleLocator: model of {} loaded from /conf/x.json: 9 rooms, 23 scanners"
        for name, lines, expected in (
                ("loaded after", [line.format("2026-12-07 02:30:05.000100", "2026-12-07")], True),
                ("loaded before the swap", [line.format("2026-12-07 02:29:59.999999", "2026-12-07")], False),
                ("another model loaded", [line.format("2026-12-07 02:30:05.000100", "2026-11-27")], False),
                ("not at all", ["2026-12-07 02:31:00.000000 INFO something else"], False)):
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                with patch.object(R, "AD_LOG", self.log_with(d, *lines)), patch.object(R, "CONFIRM_S", 0), \
                        patch.object(R.time, "sleep"):
                    self.assertEqual(R.loaded("2026-12-07", since), expected)


class OneRun(unittest.TestCase):
    """main(): what a pass, a rejection, a failure and a dry run each do, with the phone and the file swap
    recorded instead of done."""

    LIVE = {"trained_at": "2026-11-27T09:03:00Z"}
    CANDIDATE = {"trained_at": "2026-12-07T02:30:00Z"}

    def run_main(self, args, retrain=None, loaded=True):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            model = write(Path(d) / "ble_locator_model.json", json.dumps(self.LIVE))
            if isinstance(retrain, Exception):
                step = patch.object(R, "retrain", side_effect=retrain)
            else:
                step = patch.object(R, "retrain", return_value=retrain)
            with patch.object(R, "MODEL", model), step, \
                    patch.object(R, "deploy", lambda *a: calls.append(("deploy", a[2]["trained_at"]))), \
                    patch.object(R, "loaded", lambda *a: calls.append(("loaded", a[0])) or loaded), \
                    patch.object(R, "notify", lambda text: calls.append(("notify", text))), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                status = R.main(args)
        return status, calls, out.getvalue().strip()

    def test_a_pass_swaps_the_file_waits_for_the_app_and_says_nothing_to_mikkel(self):
        status, calls, out = self.run_main([], (self.CANDIDATE, "", False))
        self.assertEqual((status, calls), (0, [("deploy", "2026-12-07T02:30:00Z"), ("loaded", "2026-12-07")]))
        self.assertEqual(out, "the model of 07.12 replaces the one of 27.11")

    def test_a_rejection_keeps_the_live_file_and_sends_one_line_of_facts(self):
        kept = "kept the model of 27.11: mikkel night 1.4 points worse than live"
        status, calls, _ = self.run_main([], (None, kept, True))
        self.assertEqual(status, 0)
        self.assertEqual(calls, [("notify", f"Weekly retrain: {kept}")])

    def test_a_quiet_week_changes_nothing_and_sends_nothing(self):
        quiet = "no robot window since the model of 27.11, valid to 11.12"
        status, calls, out = self.run_main([], (None, quiet, False))
        self.assertEqual((status, calls), (0, []))
        self.assertEqual(out, quiet)

    def test_a_run_that_cannot_finish_leaves_the_file_tells_mikkel_and_fails(self):
        status, calls, _ = self.run_main([], ValueError("no room has enough settled samples"))
        self.assertEqual(status, 1)
        self.assertEqual(calls, [("notify", "Weekly retrain: could not run: "
                                            "ValueError('no room has enough settled samples')")])

    def test_a_model_the_app_never_logs_loaded_is_told_and_fails(self):
        status, calls, _ = self.run_main([], (self.CANDIDATE, "", False), loaded=False)
        self.assertEqual(status, 1)
        self.assertEqual(calls[-1], ("notify", "Weekly retrain: the model of 07.12 is written "
                                               "but AppDaemon has not logged it loaded"))

    def test_a_dry_run_swaps_nothing_and_sends_nothing(self):
        status, calls, out = self.run_main(["--dry-run"], (self.CANDIDATE, "", False))
        self.assertEqual((status, calls), (0, []))
        self.assertEqual(out, "the model of 07.12 would replace the one of 27.11")

    def test_a_dry_run_says_what_a_real_run_would_push(self):
        kept = "kept the model of 27.11: no held-out robot rows"
        status, calls, out = self.run_main(["--dry-run"], (None, kept, True))
        self.assertEqual((status, calls), (0, []))
        self.assertEqual(out.splitlines()[-1], "a real run pushes that line to Mikkel")

    def test_another_model_file_is_for_dry_runs_only(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            R.main(["--model", "/tmp/old.json"])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
