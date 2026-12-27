# tests/test_ble_locator_retrain.py - scripts/ble_locator_retrain.py. `ssh` and `sudo` are stand-ins that run
# what they are given on this machine; nothing here touches the box.
# Run from repo root: python3 -m unittest discover -s apps/presence/tests -q

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import ANY, patch

import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))

import ble_locator_retrain as R  # noqa: E402
from test_ble_locator import SCANNERS, blend, landing_doc, model_doc, on_landing, reading  # noqa: E402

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


def ha_database(path, states):
    """A recorder file with HA's tables, which hold more columns than a run reads, holding {entity: [(t, state)]}."""
    db = sqlite3.connect(path)
    db.execute("create table states_meta (metadata_id integer primary key, entity_id text)")
    db.execute("create table states (state_id integer primary key, metadata_id integer, state text, "
               "last_updated_ts real, attributes_id integer)")
    for i, (entity, rows) in enumerate(states.items()):
        db.execute("insert into states_meta values (?, ?)", (i, entity))
        db.executemany("insert into states (metadata_id, state, last_updated_ts) values (?, ?, ?)",
                       [(i, state, t) for t, state in rows])
    db.commit()
    db.close()


def truth(states, start=at(0, day=2), end=at(23)):
    db = recorder(states)
    try:
        return R.Truth(db, start, end)
    finally:
        db.close()


def without_seeds(pulled, direct, lo):
    """`pulled` ({entity: [(t, state)]}) less the row the export adds at `lo` where `lo` starts a span, the state
    the span starts in; every other row must be the recorder's own."""
    out = {}
    for entity, rows in pulled.items():
        extra = len(rows) - len(direct[entity])
        assert extra in (0, 1), (entity, extra)
        seed = [i for i, row in enumerate(rows) if row[0] == lo][:extra]
        out[entity] = [row for i, row in enumerate(rows) if i not in seed]
    return out


def write(path, text):
    Path(path).write_text(text, encoding="utf-8")
    return Path(path)


class Logs(unittest.TestCase):
    def test_a_window_is_a_start_followed_by_an_end_and_one_still_open_or_torn_is_left_out(self):
        lines = [
            json.dumps({"t": 10.0, "event": "start", "scanners": {"aa": "A"}}),
            json.dumps({"t": 20.5, "event": "end"}),
            json.dumps({"t": 25.0, "event": "end"}),
            json.dumps({"t": 30.0, "event": "start", "scanners": {}}),
            json.dumps({"t": 40.0, "event": "end"}),
            json.dumps({"t": 50.0, "event": "start", "scanners": {}}),
            '{"t":60.0,"eve',
        ]
        self.assertEqual(R.closed_windows(lines), [(10.0, 20.5), (30.0, 40.0)])

    def test_readings_come_from_the_log_between_start_and_end_only_and_a_torn_line_is_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            lines = [json.dumps({"t": t, "device": "anna"}) for t in (99.9, 100.0, 150.5, 200.0, 300.0)]
            log = write(Path(d) / "readings.jsonl", "\n".join(lines[:3] + ['{"t":160.0,"dev'] + lines[3:]) + '\n{"t":1')
            self.assertEqual([r["t"] for r in R.readings(log, 100.0, 200.0)], [100.0, 150.5])


DAY = R.DAY_S
NOW = at(12, day=4)
OLD_WINDOW = (NOW - 10 * DAY, NOW - 10 * DAY + 600)
NEW_WINDOW = (NOW - 2 * DAY, NOW - 2 * DAY + 600)
SCANNER_MACS = {"s1": ("AA:00:00:00:00:01", "a_kitchen", "Kitchen"),
                "s2": ("AA:00:00:00:00:02", "a_bedroom", "Bedroom")}

SHIMS = {
    "ssh": 'while [ "$1" = "-o" ]; do shift 2; done\nshift\nexec sh -c "$*"\n',
    "sudo": '[ "$1" = "-n" ] && shift\nexec "$@"\n',
}


class OnThisMachine(unittest.TestCase):
    """The rooftop box is this machine: `ssh` and `sudo` on PATH run what they are given here."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        shims = self.dir / "bin"
        shims.mkdir()
        for name, body in SHIMS.items():
            write(shims / name, "#!/bin/sh\n" + body).chmod(0o755)
        path = patch.dict(os.environ, {"PATH": f"{shims}:{os.environ['PATH']}"})
        path.start()
        self.addCleanup(path.stop)
        self.box = R.Box()


class TheBox(OnThisMachine):
    def test_a_command_that_fails_raises_with_the_last_of_what_it_said(self):
        with self.assertRaisesRegex(RuntimeError, "failed with 3: oops"):
            self.box.run("echo oops >&2; exit 3")

    def test_a_file_is_read_whole_whatever_its_name(self):
        path = write(self.dir / "it's a name.json", "x\0y\n")
        self.assertEqual(self.box.read(str(path)), b"x\0y\n")

    def test_grep_gives_the_matching_lines_no_match_is_none_and_an_unreadable_file_is_an_error(self):
        log = write(self.dir / "log", 'one\n{"event":1}\ntwo\n{"event":2}\n')
        self.assertEqual(self.box.grep('"event"', str(log)), ['{"event":1}', '{"event":2}'])
        self.assertEqual(self.box.grep("absent", str(log)), [])
        with self.assertRaisesRegex(RuntimeError, "No such file"):
            self.box.grep("x", str(self.dir / "nope"))

    def test_a_script_finds_its_argument_as_data_whatever_is_in_it_and_however_big(self):
        argument = {"text": "\u00e5 'q' \"d\" $(touch hit) `touch hit`\n" + "x" * 300_000}
        out = self.box.python("import sys\nsys.stdout.write(json.dumps(ARGUMENT))", argument)
        self.assertEqual(json.loads(out), argument)
        self.assertFalse(Path("hit").exists())

    def test_the_export_holds_the_rows_inside_the_spans_of_the_entities_asked_for(self):
        path = self.dir / "ha.db"
        ha_database(path, {"a": [(5, "x"), (10, "y"), (20, "z"), (30, "w"), (40, "v")],
                           "b": [(15, "q")], "c": [(15, "n")]})
        with patch.object(trainer, "DATABASE", str(path)):
            db = self.box.recorder({"a": [[10, 20], [40, 50]], "b": [[0, 100]]})
        self.addCleanup(db.close)
        self.assertEqual(db.execute("select m.entity_id, s.state, s.last_updated_ts from states s "
                                    "join states_meta m using (metadata_id) order by 1, 3, s.rowid").fetchall(),
                         [("a", "x", 10), ("a", "y", 10), ("a", "z", 20), ("a", "w", 40), ("a", "v", 40),
                          ("b", "q", 15)])

    def test_the_readings_tail_is_the_lines_from_start_on_as_they_are(self):
        times = (1795000099.9, 1795000100.0, 1795000150.5, 1795000200.0)
        rows = [json.dumps({"t": t, "device": "anna"}, separators=(",", ":")) for t in times]
        log = write(self.dir / "readings.jsonl", "\n".join(rows) + "\n")
        out = self.dir / "tail.jsonl"
        with patch.object(R, "READINGS", str(log)):
            self.box.readings(1795000100.0, out)
        self.assertEqual(out.read_text().splitlines(), rows[1:])


class SpansOfTheRecorder(unittest.TestCase):
    def test_spans_that_overlap_or_touch_are_joined(self):
        self.assertEqual(R.merged([(5, 9), (1, 3), (2, 4), (9, 12), (20, 21)]), [[1, 4], [5, 12], [20, 21]])

    def test_a_beacon_distance_is_read_around_each_window_and_what_the_ground_truth_reads_for_the_lookback(self):
        table = {"s1": {}, "s2": {}}
        start = NOW - 14 * DAY
        spans = R.recorder_spans(table, [OLD_WINDOW, NEW_WINDOW], start, NOW)
        lookback = [start - DAY - 3600, NOW]
        self.assertEqual(spans[f"{trainer.BEACON}_distance_to_s1"],
                         [[OLD_WINDOW[0] - 3600, OLD_WINDOW[1]], [NEW_WINDOW[0] - 3600, NEW_WINDOW[1]]])
        self.assertEqual(spans["person.mikkel"], [lookback])
        self.assertEqual(spans["vacuum.rober2"], [lookback])
        self.assertNotIn(f"{trainer.BEACON}_distance_to_s3", spans)


class TheWorld(OnThisMachine):
    """A box's files and recorder on this machine: two scanners, an old window the live model was fitted on and a
    new one."""

    LIVE = {"trained_at": "2026-11-24T10:00:00Z",
            "trained_windows": [{"start": trainer.iso(OLD_WINDOW[0]), "end": trainer.iso(OLD_WINDOW[1])}]}

    def setUp(self):
        super().setUp()
        self.presence, self.storage = self.dir / "presence", self.dir / "storage"
        self.presence.mkdir()
        self.storage.mkdir()
        self.db_path = self.dir / "ha.db"
        ha_database(self.db_path, self.recorder_rows())
        self.registries()
        for target, value in ((R, {"PRESENCE": str(self.presence), "POSITIONS": str(self.presence / "positions.jsonl"),
                                   "READINGS": str(self.presence / "readings.jsonl"),
                                   "DOOR_LOG": str(self.presence / "door_entry_log.jsonl")}),
                              (trainer, {"DATABASE": str(self.db_path), "STORAGE": f"{self.storage}/"})):
            patcher = patch.multiple(target, **value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def recorder_rows(self):
        rows = collections.defaultdict(list)
        for entity in R.ENTITIES:
            for k in range(12 * 8):
                t = NOW - 12 * DAY + k * 3 * 3600 + 1800
                rows[entity].append((t, "docked" if entity == "vacuum.rober2" else "home" if k % 2 else "not_home"))
        for suffix in SCANNER_MACS:
            entity = f"{trainer.BEACON}_distance_to_{suffix}"
            rows[entity] += [(NOW - 12 * DAY + k * 600, "3.0") for k in range(12 * 144)]
            for a, b in (OLD_WINDOW, NEW_WINDOW):
                rows[entity] += [(t, f"{2 + (t % 5) / 2}") for t in range(int(a) - 3000, int(b) + 100, 7)]
        for a, b in (OLD_WINDOW, NEW_WINDOW):
            rows["vacuum.rober2"] += [(a - 10, "cleaning"), (b + 10, "docked")]
            rows["sensor.rober2_current_room"] += [(a - 5, "Kitchen1"), (a + 300, "Hallway")]
        return rows

    def registries(self):
        document = lambda **data: json.dumps({"data": data})
        write(self.storage / "core.area_registry", document(areas=[{"id": i, "name": n}
                                                                    for _, i, n in SCANNER_MACS.values()]))
        write(self.storage / "core.device_registry", document(devices=[
            {"id": f"d_{s}", "name": f"BLE proxy {s}", "name_by_user": None, "area_id": area,
             "connections": [["bluetooth", mac]]} for s, (mac, area, _) in SCANNER_MACS.items()]))
        write(self.storage / "core.entity_registry", document(entities=[
            {"entity_id": f"{trainer.BEACON}_distance_to_{s}", "unique_id": f"mp1_{mac}_range"}
            for s, (mac, _, _) in SCANNER_MACS.items()] + [{"entity_id": "sensor.other", "unique_id": "x"}]))


class WhatARunPulls(TheWorld):
    def test_the_recorder_pulled_holds_every_row_the_trainer_and_the_ground_truth_ask_for(self):
        table = trainer.read_scanners(f"{self.storage}/")[1]
        windows, start = [OLD_WINDOW, NEW_WINDOW], NOW - 14 * DAY
        pulled = self.box.recorder(R.recorder_spans(table, windows, start, NOW))
        direct = sqlite3.connect(self.db_path)
        self.addCleanup(pulled.close)
        self.addCleanup(direct.close)
        beacon = [f"{trainer.BEACON}_distance_to_{s}" for s in table] + ["sensor.rober2_current_room", "vacuum.rober2"]
        for a, b in windows:
            rows = trainer.history(direct, beacon, a, b)
            self.assertTrue(all(rows[entity] for entity in beacon))
            self.assertEqual(without_seeds(trainer.history(pulled, beacon, a, b), rows, a - 3600), rows)
        rows = trainer.history(direct, R.ENTITIES, start - DAY, NOW)
        self.assertTrue(all(rows[entity] for entity in R.ENTITIES))
        self.assertEqual(without_seeds(trainer.history(pulled, R.ENTITIES, start - DAY, NOW), rows, start - DAY - 3600),
                         rows)
        points = trainer.read_points(direct, table, windows)
        self.assertTrue(points)
        self.assertEqual(trainer.read_points(pulled, table, windows), points)
        count = lambda db: db.execute("select count(*) from states").fetchone()[0]
        self.assertLess(count(pulled), count(direct))

    def test_a_run_with_a_new_window_hands_what_it_pulled_to_the_fit_and_the_replay(self):
        app = (ROOT / "apps/presence/ble_locator.py").read_bytes()
        write(self.presence / "ble_locator.yaml", yaml.safe_dump({"BleLocator": {"devices": []}}))
        write(self.presence / "ble_locator.py", app.decode())
        write(self.presence / "positions.jsonl", "\n".join(json.dumps(row) for row in (
            {"t": OLD_WINDOW[0] - 5, "device": "x"},
            {"t": OLD_WINDOW[0], "event": "start"}, {"t": OLD_WINDOW[1], "event": "end"},
            {"t": NEW_WINDOW[0], "event": "start"}, {"t": NEW_WINDOW[1], "event": "end"})) + "\n")
        start = NOW - 14 * DAY
        rows = [json.dumps({"t": t, "device": "anna"}, separators=(",", ":")) for t in (start - 100, start, NOW - DAY)]
        write(self.presence / "readings.jsonl", "\n".join(rows) + "\n")
        write(self.presence / "door_entry_log.jsonl", json.dumps({"door_opened_at": "2026-11-20T10:00:00+00:00"}) + "\n")
        seen = {}

        def fit(points, windows, table, landing=None):
            seen["fit"] = (points, windows, table)
            seen["landing"] = landing
            return {"trained_at": "2026-12-04T11:00:00Z"}

        def load_app(directory):
            seen["app"] = (Path(directory) / "ble_locator.py").read_bytes()
            return "app"

        def replay_people(app, config, models, truth, start_, end, robot_windows, log):
            seen["replay"] = (app, config, start_, end, robot_windows, Path(log).read_text().splitlines())
            return {}, []

        with patch.object(R, "fit", fit), patch.object(R, "load_app", load_app), \
                patch.object(R, "replay_people", replay_people), \
                patch.object(R, "held_out_robot", lambda *a: [1, 1, 1]), \
                patch.object(R, "replay_robot", lambda *a: [1, 1, 1]), \
                contextlib.redirect_stdout(io.StringIO()):
            candidate, message = R.retrain(self.box, self.LIVE, NOW)
        points, windows, table = seen["fit"]
        self.assertTrue(points)
        self.assertEqual(windows, [OLD_WINDOW, NEW_WINDOW])
        self.assertEqual(sorted(table), ["s1", "s2"])
        self.assertEqual(seen["app"], app)
        self.assertEqual(seen["landing"], {})
        self.assertEqual(seen["replay"], ("app", {"devices": []}, start, NOW, [NEW_WINDOW], rows[1:]))
        self.assertEqual((candidate, message), (None, "kept the model of 24.11: no labelled phone rows"))

    def test_with_no_new_window_nothing_is_pulled_but_the_config_and_the_position_log(self):
        write(self.presence / "ble_locator.yaml", yaml.safe_dump({"BleLocator": {"max_model_age_days": 14}}))
        write(self.presence / "positions.jsonl", "".join(
            json.dumps({"t": t, "event": e}) + "\n" for t, e in ((OLD_WINDOW[0], "start"), (OLD_WINDOW[1], "end"))))
        commands = []
        run = self.box.run
        self.box.run = lambda command, *a, **k: commands.append(command) or run(command, *a, **k)
        young = R.retrain(self.box, self.LIVE, trainer.ts("2026-11-26T03:30:00Z"))
        old = R.retrain(self.box, self.LIVE, trainer.ts("2026-12-02T03:30:00Z"))
        self.assertEqual(young, (None, ""))
        self.assertEqual(old, (None, "no robot window since the model of 24.11, valid to 08.12"))
        self.assertEqual(len(commands), 4)
        self.assertTrue(all("ble_locator.yaml" in c or "positions.jsonl" in c for c in commands), commands)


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


CONFIG = {"interval_s": 5, "fresh_s": 120, "min_scanners": 3, "switch_margin": 0.6, "unreachable_areas": [],
          "devices": [{"name": "anna", "address": "89f35c9874aed44c554015fe6eaa3545",
                       "bermuda_area": "sensor.anna_area"}]}


class ReplayThroughTheApp(unittest.TestCase):
    """The replay is the deployed app's own _answer, not a copy of it."""

    @classmethod
    def setUpClass(cls):
        cls.app = R.load_app(ROOT / "apps" / "presence")

    def row(self, room, area="Kitchen", t=1_000_000.0, heard=SCANNERS):
        return {"t": t, "device": "anna", "bermuda_area": area, "db": reading(room, scanners=heard)}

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
                   "db": blend("Kitchen", "Bedroom", 0.5)}
        self.assertEqual(replay.room(between), "Bedroom")
        self.assertEqual(R.Replay(self.app, model_doc(), CONFIG).room(between), "Kitchen")

    def test_a_row_stands_for_as_many_ticks_as_the_readings_interval_holds(self):
        self.assertEqual(R.Replay(self.app, model_doc(), CONFIG).ticks, 2)
        self.assertEqual(R.Replay(self.app, model_doc(), {**CONFIG, "readings_interval_s": 15}).ticks, 3)
        self.assertEqual(R.Replay(self.app, model_doc(), {**CONFIG, "readings_interval_s": 3}).ticks, 1)
        self.assertEqual(R.Replay(self.app, model_doc(), {k: v for k, v in CONFIG.items() if k != "interval_s"}).ticks, 2)


class LandingFromTheDoor(unittest.TestCase):
    """Landing is learnt from the rows DoorEntry's labelled openings hold and scored on the same openings."""

    T = 1_000_000.0
    MIKKEL = {**CONFIG, "landing_s": 45, "devices": [{**CONFIG["devices"][0], "name": "mikkel"}]}

    @classmethod
    def setUpClass(cls):
        cls.app = R.load_app(ROOT / "apps" / "presence")

    def line(self, t, entered=(), left=()):
        return json.dumps({"door_opened_at": dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(),
                           "entered": list(entered), "left": list(left)})

    def row(self, t, db, device="mikkel", area="Kitchen"):
        return {"t": t, "device": device, "bermuda_area": area, "db": db}

    def test_door_labels_name_only_people_in_lower_case_inside_the_range(self):
        lines = [self.line(self.T + 100, entered=["Mikkel", "Guest"]), self.line(self.T, left=["Claudia"]),
                 self.line(self.T + 999), "not json", json.dumps({"door_opened_at": "never"})]
        self.assertEqual(R.door_labels(lines, self.T, self.T + 999),
                         [(self.T, set(), {"claudia"}), (self.T + 100, {"mikkel"}, set())])

    def test_door_labels_leave_out_a_resident_only_the_door_code_named(self):
        line = json.dumps({"door_opened_at": json.loads(self.line(self.T))["door_opened_at"], "entered": ["Mikkel", "Claudia"],
                           "left": [], "by_code": "Claudia"})
        self.assertEqual(R.door_labels([line], self.T, self.T + 1), [(self.T, {"mikkel"}, set())])

    def test_door_rows_keep_only_people_s_rows_near_an_opening(self):
        labels = [(self.T, set(), {"mikkel"})]
        rows = [self.row(t, {}) for t in (self.T - R.LANDING_LEAD_S - 1, self.T - R.LANDING_LEAD_S, self.T + 45,
                                          self.T + 46)] + [self.row(self.T, {}, device="anna")]
        with tempfile.TemporaryDirectory() as d:
            log = write(Path(d) / "readings.jsonl", "".join(json.dumps(r) + "\n" for r in rows))
            near = R.door_rows(log, 0, 2 * self.T, labels, 45)
        self.assertEqual([r["t"] for r in near["mikkel"]], [self.T - R.LANDING_LEAD_S, self.T + 45])
        self.assertNotIn("anna", near)

    def test_samples_come_from_the_spans_after_leaving_and_before_entering(self):
        db = on_landing()
        labels = [(self.T, set(), {"mikkel"}), (self.T + 1000, {"claudia"}, set())]
        rows = {"mikkel": [self.row(self.T + t, db) for t in (5, 10, 39, 40)],
                "claudia": [self.row(self.T + 1000 + t, db, "claudia") for t in (-21, -20, -1, 0)]}
        samples, used = R.landing_samples(labels, rows, set(SCANNERS), 3)
        self.assertEqual((len(samples), used), (4, 2))
        self.assertTrue(all(s["room"] == R.LANDING and s["db"] == db for s in samples))

    def test_a_span_with_another_opening_in_it_or_too_few_known_scanners_gives_nothing(self):
        labels = [(self.T, set(), {"mikkel"}), (self.T + 20, set(), set())]
        rows = {"mikkel": [self.row(self.T + 15, on_landing())]}
        self.assertEqual(R.landing_samples(labels, rows, set(SCANNERS), 3), ([], 0))
        rows = {"mikkel": [self.row(self.T + 15, {**on_landing(SCANNERS[:2]), "aa:bb": -50, "cc:dd": -50})]}
        self.assertEqual(R.landing_samples(labels[:1], rows, set(SCANNERS), 3), ([], 0))

    def test_the_fit_adds_landing_only_on_scanners_another_room_knows(self):
        table = {"s1": {"address": "a1"}, "s2": {"address": "a2"}}
        with patch.object(R.trainer, "mark_samples", lambda points, by: None), \
                patch.object(R.trainer, "fit", lambda points: {"Kitchen": {"a1": (-50, 6, 9)}}), \
                patch.object(R.trainer, "model_document", lambda rooms, by, stats, *a, **k: (rooms, stats)):
            points = [{"room": "Kitchen", "scored": True}]
            rooms, stats = R.fit(points, [(0, 1)], table, {"a1": (-45, 6, 9), "a2": (-44, 6, 9), "zz": (-40, 6, 9)})
            self.assertEqual(rooms, ["Kitchen", R.LANDING])
            self.assertEqual(stats[R.LANDING], {"a1": (-45, 6, 9)})
            self.assertEqual(R.fit(points, [(0, 1)], table, {"a2": (-44, 6, 9)})[0], ["Kitchen"])

    def test_the_replay_answers_landing_only_within_landing_s_of_an_opening(self):
        replay = R.Replay(self.app, landing_doc(), self.MIKKEL, doors=[self.T])
        self.assertEqual(replay.room(self.row(self.T + 10, on_landing())), "Landing")
        self.assertNotEqual(replay.room(self.row(self.T + 60, on_landing())), "Landing")
        self.assertNotEqual(R.Replay(self.app, landing_doc(), self.MIKKEL).room(self.row(self.T + 10, on_landing())),
                            "Landing")

    def test_replay_landing_scores_who_left_and_the_strays(self):
        labels = [(self.T, set(), {"mikkel"}), (self.T + 3000, set(), set())]
        rows = {"mikkel": [self.row(self.T + 10, on_landing()), self.row(self.T + 3010, reading("Kitchen"))]}
        tally = R.replay_landing(self.app, self.MIKKEL, (model_doc(), landing_doc()), labels, [self.T, self.T + 3000],
                                 rows)
        self.assertEqual(tally, {"left": [0, 1, 1], "entered": [0, 0, 0], "stray": [1, 1, 1]})


class LandingGate(unittest.TestCase):
    PEOPLE = {("mikkel", "night"): [950, 950, 1000]}
    ROBOT = [980, 980, 1000]

    def problems(self, landing):
        return R.compare(self.PEOPLE, self.ROBOT, self.ROBOT, landing)

    def test_without_landing_in_the_candidate_nothing_is_scored(self):
        self.assertEqual(self.problems(None), (self.problems(None)[0], []))
        self.assertEqual(len(self.problems(None)[0]), 3)

    def test_no_door_openings_is_no_evidence_and_fails(self):
        self.assertEqual(self.problems({"left": [0, 0, 0], "stray": [0, 0, 0]})[1],
                         ["no door openings to score Landing"])

    def test_a_good_landing_passes_and_shows_its_lines(self):
        lines, problems = self.problems({"left": [0, 18, 20], "entered": [0, 5, 10], "stray": [40, 39, 40]})
        self.assertEqual(problems, [])
        self.assertEqual([line.split()[1] for line in lines[3:]], ["left", "entered", "stray"])

    def test_too_few_who_left_on_landing_fails(self):
        self.assertEqual(self.problems({"left": [0, 16, 20]})[1], ["landing left 80.0 % under 85 %"])

    def test_losing_more_than_five_points_on_who_left_fails(self):
        self.assertEqual(self.problems({"left": [100, 94, 100]})[1], ["landing left 6.0 points worse than live"])
        self.assertEqual(self.problems({"left": [100, 95, 100]})[1], [])

    def test_too_many_strays_on_landing_fails(self):
        self.assertEqual(self.problems({"left": [0, 20, 20], "stray": [100, 90, 100]})[1],
                         ["landing stray 10.0 % over 5 %"])


class Gate(unittest.TestCase):
    """The candidate goes live only when no subject is more than MAX_DROP points worse, the held-out
    robot rounds included."""

    def people(self, live_right, candidate_right, rows=1000):
        return {("mikkel", "night"): [live_right, candidate_right, rows], ("claudia", "solo"): [900, 905, rows]}

    ROBOT_SAME = [980, 985, 1000]

    def test_a_candidate_that_loses_no_more_than_a_point_anywhere_passes(self):
        lines, problems = R.compare(self.people(950, 940), self.ROBOT_SAME, self.ROBOT_SAME)
        self.assertEqual(problems, [])
        self.assertEqual(len(lines), 4)

    def test_a_subject_more_than_a_point_worse_fails_and_is_named(self):
        _, problems = R.compare(self.people(950, 939), self.ROBOT_SAME, self.ROBOT_SAME)
        self.assertEqual(problems, ["mikkel night 1.1 points worse than live"])

    def test_a_better_candidate_cannot_buy_back_a_subject_it_made_worse(self):
        people = self.people(950, 930)
        people["claudia", "solo"] = [900, 1000, 1000]
        self.assertEqual(len(R.compare(people, self.ROBOT_SAME, self.ROBOT_SAME)[1]), 1)

    def test_no_labelled_phone_rows_is_no_evidence_and_fails(self):
        _, problems = R.compare({}, self.ROBOT_SAME, self.ROBOT_SAME)
        self.assertEqual(problems, ["no labelled phone rows"])

    def test_the_robot_rounds_and_the_held_out_ones_may_each_lose_a_point_and_no_more(self):
        for name, robot, held_out, expected in (
                ("a point on both", [980, 970, 1000], [980, 970, 1000], []),
                ("candidate worse", [980, 969, 1000], [980, 980, 1000], ["robot rounds 1.1 points worse than live"]),
                ("fold worse", [980, 980, 1000], [980, 969, 1000], ["held-out robot 1.1 points worse than live"])):
            with self.subTest(name):
                self.assertEqual(R.compare(self.people(950, 950), robot, held_out)[1], expected)

    def test_no_robot_rows_is_no_evidence_and_fails(self):
        for name, robot, held_out, expected in (
                ("no rounds", [0, 0, 0], [0, 0, 0], ["no robot rounds rows", "no held-out robot rows"]),
                ("no room could be held out", self.ROBOT_SAME, [0, 0, 0], ["no held-out robot rows"])):
            with self.subTest(name):
                self.assertEqual(R.compare(self.people(950, 950), robot, held_out)[1], expected)

    def test_each_day_with_new_windows_is_left_out_of_the_candidate_that_is_scored_on_it(self):
        day = R.DAY_S
        windows = [(100, 200), (300, 400), (10 * day, 10 * day + 100), (11 * day, 11 * day + 100)]
        points = [{"win": i} for i in range(4)]
        fits, replays = [], []

        def fit(pts, wins, table):
            fits.append(([p["win"] for p in pts], wins))
            return {"fold": len(fits), "stats": {"Kitchen": {"a": 0, "b": 0},
                                                 "Bedroom": {"a": 0, "b": 0} if len(fits) == 1 else {"a": 0}}}

        def replay_robot(app, config, truth, models, windows_of_the_day, rows, unscored):
            replays.append((models[1]["fold"], windows_of_the_day, unscored))
            return [8, 9, 10]

        candidate = {"stats": {"Kitchen": {"a": 0, "b": 0}, "Bedroom": {"a": 0, "b": 0}, "Landing": {"a": 0}}}

        with patch.object(R, "fit", fit), patch.object(R, "replay_robot", replay_robot):
            total = R.held_out_robot(None, None, None, 1, candidate, points, windows, windows[2:], [], {})
        self.assertEqual(fits, [([0, 1, 3], [windows[0], windows[1], windows[3]]),
                                ([0, 1, 2], [windows[0], windows[1], windows[2]])])
        self.assertEqual(replays, [(1, [windows[2]], {"Landing"}), (2, [windows[3]], {"Bedroom", "Landing"})])
        self.assertEqual(total, [16, 18, 20])

    def test_robot_rows_in_an_unscored_room_are_replayed_but_not_counted(self):
        replayed = []

        class Replay:
            def __init__(self, app, doc, config):
                self.doc = doc

            def room(self, row):
                replayed.append((self.doc, row["t"]))
                return "Kitchen"

        rooms = {110: "Kitchen", 120: "Bedroom"}
        with patch.object(R, "Replay", Replay):
            tally = R.replay_robot(None, None, types.SimpleNamespace(robot_room=rooms.get), ("live", "new"),
                                   [(100, 200)], [{"t": 110}, {"t": 120}], {"Bedroom"})
        self.assertEqual(tally, [1, 1, 1])
        self.assertEqual(replayed, [("live", 110), ("new", 110), ("live", 120), ("new", 120)])


SWAP_CUT_OFF = R.SWAP.replace('cat > "$1.tmp"', 'head -c 20 > "$1.tmp"')


class GoingLive(OnThisMachine):
    LIVE = {"trained_at": "2026-11-27T09:03:00Z", "rooms": ["Kitchen"]}
    CANDIDATE = {"trained_at": "2026-12-07T02:30:00Z", "rooms": ["Kitchen", "Bedroom"]}

    def setUp(self):
        super().setUp()
        self.path = write(self.dir / "ble_locator_model.json", json.dumps(self.LIVE))
        model = patch.object(R, "MODEL", str(self.path))
        model.start()
        self.addCleanup(model.stop)
        self.addCleanup(os.umask, os.umask(0o077))

    def names(self):
        return sorted(p.name for p in self.dir.iterdir() if p.name.startswith("ble_locator_model"))

    def test_the_live_file_is_kept_under_its_date_and_the_candidate_takes_its_place(self):
        self.assertIsNone(R.deploy(self.box, self.LIVE, self.CANDIDATE))
        kept = self.dir / "ble_locator_model.2026-11-27.json"
        document = (json.dumps(self.CANDIDATE, indent=1, sort_keys=True) + "\n").encode()
        self.assertEqual(json.loads(kept.read_text()), self.LIVE)
        self.assertEqual(self.path.read_bytes(), document)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)
        self.assertEqual(self.names(), ["ble_locator_model.2026-11-27.json", "ble_locator_model.json"])

    def test_a_cut_off_write_leaves_the_live_file_and_no_tmp_behind(self):
        with patch.object(R, "SWAP", SWAP_CUT_OFF), self.assertRaises(RuntimeError):
            R.deploy(self.box, self.LIVE, self.CANDIDATE)
        self.assertEqual(json.loads(self.path.read_text()), self.LIVE)
        self.assertNotIn("ble_locator_model.json.tmp", self.names())


class Loaded(OnThisMachine):
    LINE = "{} INFO BleLocator: BleLocator: model of {} loaded from /conf/x.json: 9 rooms, 23 scanners"

    def test_the_log_must_show_the_new_models_date_loaded(self):
        for name, lines, expected in (
                ("loaded", [self.LINE.format("2026-12-07 02:30:05.000100", "2026-12-07")], True),
                ("another model loaded", [self.LINE.format("2026-12-07 02:30:05.000100", "2026-11-27")], False),
                ("not at all", ["2026-12-07 02:31:00.000000 INFO something else"], False)):
            with self.subTest(name):
                log = write(self.dir / "appdaemon.log", "\n".join(lines) + "\n")
                with patch.object(R, "AD_LOG", str(log)), patch.object(R, "CONFIRM_S", 0), \
                        patch.object(R.time, "sleep"):
                    self.assertEqual(R.loaded(self.box, "2026-12-07"), expected)

    def test_it_waits_for_the_line_and_gives_up_after_confirm_s(self):
        log = write(self.dir / "appdaemon.log", "")
        naps = []

        def sleep(seconds):
            naps.append(seconds)
            if len(naps) == 2:
                log.write_text(self.LINE.format("2026-12-07 02:30:05.000100", "2026-12-07") + "\n")

        clock = types.SimpleNamespace(sleep=sleep, monotonic=R.time.monotonic)
        with patch.object(R, "AD_LOG", str(log)), patch.object(R, "time", clock):
            self.assertTrue(R.loaded(self.box, "2026-12-07"))
        self.assertEqual(naps, [5, 5])

        with patch.object(R, "AD_LOG", str(log)), patch.object(R, "CONFIRM_S", 0), patch.object(R.time, "sleep"):
            self.assertFalse(R.loaded(self.box, "2026-12-08"))


class Notify(unittest.TestCase):
    def test_the_text_goes_to_the_notifier_with_the_kind_and_its_directory(self):
        with patch.object(R.subprocess, "run") as run:
            R.send_signal("BleLocator weekly retrain: kept")
        run.assert_called_once_with([R.NOTIFY_PY, "-c", ANY, "BleLocator weekly retrain: kept",
                                     R.KIND, R.NOTIFY_BIN], check=True, timeout=120)

class OneRun(unittest.TestCase):
    """main(): what a pass, a rejection, a failure and a dry run each do, with the box's model file, the swap and the
    message recorded instead of done."""

    LIVE = {"trained_at": "2026-11-27T09:03:00Z"}
    CANDIDATE = {"trained_at": "2026-12-07T02:30:00Z"}

    def run_main(self, args, retrain=None, loaded=True, push=None):
        calls = []

        def read(path):
            self.assertEqual(path, R.MODEL)
            return json.dumps(self.LIVE).encode()

        box = types.SimpleNamespace(read=read)
        if isinstance(retrain, Exception):
            step = patch.object(R, "retrain", side_effect=retrain)
        else:
            step = patch.object(R, "retrain", return_value=retrain)

        def send_signal(text):
            calls.append(("signal", text))
            if push:
                raise push

        with patch.object(R, "Box", lambda: box), step, \
                patch.object(R, "deploy", lambda _, live, new: calls.append(("deploy", new["trained_at"]))), \
                patch.object(R, "loaded", lambda _, date: calls.append(("loaded", date)) or loaded), \
                patch.object(R, "send_signal", send_signal), contextlib.redirect_stdout(io.StringIO()) as out:
            status = R.main(args)
        return status, calls, out.getvalue().strip()

    def test_a_pass_swaps_the_file_waits_for_the_app_and_says_nothing_to_mikkel(self):
        status, calls, out = self.run_main([], (self.CANDIDATE, ""))
        self.assertEqual((status, calls), (0, [("deploy", "2026-12-07T02:30:00Z"), ("loaded", "2026-12-07")]))
        self.assertEqual(out, "the model of 07.12 replaces the one of 27.11")

    def test_a_rejection_keeps_the_live_file_and_sends_one_line_of_facts(self):
        kept = "kept the model of 27.11: mikkel night 1.4 points worse than live"
        status, calls, _ = self.run_main([], (None, kept))
        self.assertEqual(status, 0)
        self.assertEqual(calls, [("signal", f"BleLocator weekly retrain: {kept}")])

    def test_a_run_with_nothing_to_tell_sends_nothing(self):
        status, calls, out = self.run_main([], (None, ""))
        self.assertEqual((status, calls, out), (0, [], ""))

    def test_a_run_that_cannot_finish_leaves_the_file_tells_mikkel_and_fails(self):
        status, calls, _ = self.run_main([], ValueError("no room has enough settled samples"))
        self.assertEqual(status, 1)
        self.assertEqual(calls, [("signal", "BleLocator weekly retrain: could not run: no room has enough settled samples")])

    def test_a_model_the_app_never_logs_loaded_is_told_and_fails(self):
        status, calls, _ = self.run_main([], (self.CANDIDATE, ""), loaded=False)
        self.assertEqual(status, 1)
        self.assertEqual(calls[-1], ("signal", "BleLocator weekly retrain: the model of 07.12 is written "
                                               "but AppDaemon has not logged it loaded"))

    def test_a_message_that_cannot_be_sent_is_said_and_fails_the_run(self):
        status, calls, out = self.run_main([], (None, "kept the model of 27.11: x"), push=RuntimeError("down"))
        self.assertEqual(status, 1)
        self.assertEqual(out.splitlines()[-1], "could not send it: RuntimeError('down')")

    def test_a_dry_run_swaps_nothing_and_sends_nothing(self):
        status, calls, out = self.run_main(["--dry-run"], (self.CANDIDATE, ""))
        self.assertEqual((status, calls), (0, []))
        self.assertEqual(out, "the model of 07.12 would replace the one of 27.11")


if __name__ == "__main__":
    unittest.main()
