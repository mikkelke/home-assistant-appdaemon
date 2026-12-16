# tests/test_ble_locator_retrain.py - scripts/ble_locator_retrain.py: the robot windows it finds, what it pulls
# from the box over ssh (checked against the recorder read directly), what HA's recorder says about where a
# phone or the robot was, the replay through the deployed app's own BleLocator._answer, the deploy gate, the
# swap of the model file on the box and the one line it sends when it keeps the live model. `ssh` and `sudo`
# are stand-ins that run what they are given on this machine; nothing here touches the box.
# Run from repo root: python3 -m unittest discover -s apps/presence/tests -q

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import hashlib
import http.server
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import types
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


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def write(path, text):
    Path(path).write_text(text, encoding="utf-8")
    return Path(path)


class Logs(unittest.TestCase):
    def test_a_window_is_a_start_followed_by_an_end_and_one_still_open_is_left_out(self):
        lines = [
            json.dumps({"t": 5.0, "device": "x", "event_not": 1}),
            json.dumps({"t": 10.0, "event": "start", "scanners": {"aa": "A"}}),
            json.dumps({"t": 20.5, "event": "end"}),
            json.dumps({"t": 25.0, "event": "end"}),
            json.dumps({"t": 30.0, "event": "start", "scanners": {}}),
            json.dumps({"t": 40.0, "event": "end"}),
            json.dumps({"t": 50.0, "event": "start", "scanners": {}}),
        ]
        self.assertEqual(R.closed_windows(lines), [(10.0, 20.5), (30.0, 40.0)])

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


DAY = R.DAY_S
NOW = at(12, day=4)
OLD_WINDOW = (NOW - 10 * DAY, NOW - 10 * DAY + 600)
NEW_WINDOW = (NOW - 2 * DAY, NOW - 2 * DAY + 600)
SCANNER_MACS = {"s1": ("AA:00:00:00:00:01", "a_kitchen", "Kitchen"),
                "s2": ("AA:00:00:00:00:02", "a_bedroom", "Bedroom")}

SHIMS = {
    "ssh": 'while [ "$1" = "-o" ]; do shift 2; done\nshift\nexec sh -c "$*"\n',
    "sudo": '[ "$1" = "-n" ] && shift\nexec "$@"\n',
    "docker": '[ "$*" = "exec ha-mcp printenv HOMEASSISTANT_TOKEN" ] && echo tok-123\n',
}


class OnThisMachine(unittest.TestCase):
    """The rooftop box is this machine: `ssh` and `sudo` on PATH run what they are given here and `docker` hands out
    a token."""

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
                                    "join states_meta m using (metadata_id) order by 1, 3").fetchall(),
                         [("a", "y", 10), ("a", "z", 20), ("a", "v", 40), ("b", "q", 15)])

    def test_the_readings_tail_is_the_lines_from_start_on_as_they_are(self):
        rows = [json.dumps({"t": t, "device": "anna"}, separators=(",", ":")) for t in (99.9, 100.0, 150.5, 200.0)]
        log = write(self.dir / "readings.jsonl", "\n".join(rows) + "\n")
        out = self.dir / "tail.jsonl"
        with patch.object(R, "READINGS", str(log)):
            self.box.readings(100.0, out)
        self.assertEqual(out.read_text().splitlines(), rows[1:])

    def test_the_boxs_clock_is_written_as_the_appdaemon_log_writes_a_time(self):
        self.assertRegex(R.box_time(self.box), r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{6}$")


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

    def test_a_window_older_than_the_lookback_is_read_for_the_robot_and_the_beacon_only(self):
        window = (NOW - 30 * DAY, NOW - 30 * DAY + 600)
        spans = R.recorder_spans({"s1": {}}, [window], NOW - 14 * DAY, NOW)
        self.assertEqual(spans["vacuum.rober2"][0], [window[0] - 3600, window[1]])
        self.assertEqual(spans["person.mikkel"], [[NOW - 15 * DAY - 3600, NOW]])


class TheWorld(OnThisMachine):
    """A box's files and recorder on this machine: two scanners, an old window the live model was fitted on and a
    new one."""

    LIVE = {"trained_at": "2026-11-24T10:00:00Z",
            "trained_windows": [{"start": iso(OLD_WINDOW[0]), "end": iso(OLD_WINDOW[1])}]}

    def setUp(self):
        super().setUp()
        self.presence, self.storage = self.dir / "presence", self.dir / "storage"
        self.presence.mkdir()
        self.storage.mkdir()
        self.db_path = self.dir / "ha.db"
        ha_database(self.db_path, self.recorder_rows())
        self.registries()
        for target, value in ((R, {"PRESENCE": str(self.presence), "POSITIONS": str(self.presence / "positions.jsonl"),
                                   "READINGS": str(self.presence / "readings.jsonl")}),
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
    def test_the_scanner_table_comes_from_registries_in_a_directory(self):
        self.assertEqual(trainer.read_scanners(f"{self.storage}/")[1], {
            "s1": {"address": "aa:00:00:00:00:01", "name": "BLE proxy s1", "area": "Kitchen"},
            "s2": {"address": "aa:00:00:00:00:02", "name": "BLE proxy s2", "area": "Bedroom"}})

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
            self.assertEqual(trainer.history(pulled, beacon, a, b), rows)
        rows = trainer.history(direct, R.ENTITIES, start - DAY, NOW)
        self.assertTrue(all(rows[entity] for entity in R.ENTITIES))
        self.assertEqual(trainer.history(pulled, R.ENTITIES, start - DAY, NOW), rows)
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
        seen = {}

        def fit(points, windows, table):
            seen["fit"] = (points, windows, table)
            return {"trained_at": "2026-12-04T11:00:00Z"}

        def load_app(directory):
            seen["app"] = (Path(directory) / "ble_locator.py").read_bytes()
            return "app"

        def replay_people(app, config, docs, truth, start_, end, robot_windows, log):
            seen["replay"] = (app, config, list(docs), start_, end, robot_windows, Path(log).read_text().splitlines())
            return {"live": {}, "candidate": {}}, []

        with patch.object(R, "fit", fit), patch.object(R, "load_app", load_app), \
                patch.object(R, "replay_people", replay_people), patch.object(R, "gain", lambda *a: 99.0), \
                patch.object(R, "held_out_robot", lambda *a: {"live": [1, 1], "candidate": [1, 1]}), \
                contextlib.redirect_stdout(io.StringIO()):
            candidate, message, tell = R.retrain(self.box, self.LIVE, NOW)
        points, windows, table = seen["fit"]
        self.assertTrue(points)
        self.assertEqual(windows, [OLD_WINDOW, NEW_WINDOW])
        self.assertEqual(sorted(table), ["s1", "s2"])
        self.assertEqual(seen["app"], app)
        self.assertEqual(seen["replay"], ("app", {"devices": []}, ["live", "candidate"], start, NOW, [NEW_WINDOW],
                                          rows[1:]))
        self.assertEqual((candidate, message, tell),
                         (None, "kept the model of 24.11: no subject has 100 labelled rows", True))

    def test_a_live_model_that_beats_a_fresh_fit_comes_back_checked_and_untold(self):
        write(self.presence / "ble_locator.yaml", yaml.safe_dump({"BleLocator": {"devices": []}}))
        write(self.presence / "ble_locator.py", "")
        write(self.presence / "positions.jsonl", "".join(json.dumps(row) + "\n" for row in (
            {"t": OLD_WINDOW[0], "event": "start"}, {"t": OLD_WINDOW[1], "event": "end"},
            {"t": NEW_WINDOW[0], "event": "start"}, {"t": NEW_WINDOW[1], "event": "end"})))
        write(self.presence / "readings.jsonl", "")
        people = {"live": {("anna", "night"): (95, 100)}, "candidate": {("anna", "night"): (95, 100)}}
        robot = {"live": [97, 100], "candidate": [96, 100]}

        def run(gain):
            with patch.object(R, "fit", lambda *a: {"trained_at": "2026-12-04T11:00:00Z"}), \
                    patch.object(R, "load_app", lambda *a: "app"), \
                    patch.object(R, "replay_people", lambda *a: (people, [])), \
                    patch.object(R, "gain", lambda *a: gain), patch.object(R, "held_out_robot", lambda *a: robot), \
                    contextlib.redirect_stdout(io.StringIO()):
                return R.retrain(self.box, self.LIVE, NOW)

        kept = "kept the model of 24.11: held-out robot rounds 1.0 points worse than live"
        checked = trainer.iso(NOW)
        self.assertEqual(run(99.0), (dict(self.LIVE, checked_at=checked),
                                     f"{kept}; it beats a fresh fit, so it counts as checked on {checked[8:10]}."
                                     f"{checked[5:7]}", False))
        weak = run(trainer.MIN_GAIN - 1)
        self.assertEqual((weak[0], weak[2]), (None, True))

    def test_with_no_new_window_nothing_is_pulled_but_the_config_and_the_position_log(self):
        write(self.presence / "ble_locator.yaml", yaml.safe_dump({"BleLocator": {"max_model_age_days": 14}}))
        write(self.presence / "positions.jsonl", "".join(
            json.dumps({"t": t, "event": e}) + "\n" for t, e in ((OLD_WINDOW[0], "start"), (OLD_WINDOW[1], "end"))))
        commands = []
        run = self.box.run
        self.box.run = lambda command, *a, **k: commands.append(command) or run(command, *a, **k)
        young = R.retrain(self.box, self.LIVE, trainer.ts("2026-11-26T03:30:00Z"))
        old = R.retrain(self.box, self.LIVE, trainer.ts("2026-12-02T03:30:00Z"))
        self.assertEqual(young, (None, "no robot window since the model of 24.11, valid to 08.12", False))
        checked = dict(self.LIVE, checked_at="2026-12-01T03:30:00Z")
        self.assertEqual(R.retrain(self.box, checked, trainer.ts("2026-12-02T03:30:00Z")),
                         (None, "no robot window since the model of 24.11, valid to 15.12", False))
        self.assertTrue(old[2])
        self.assertEqual(len(commands), 6)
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
        digest = R.deploy(self.box, self.LIVE, self.CANDIDATE)
        kept = self.dir / "ble_locator_model.2026-11-27.json"
        document = (json.dumps(self.CANDIDATE, indent=1, sort_keys=True) + "\n").encode()
        self.assertEqual(json.loads(kept.read_text()), self.LIVE)
        self.assertEqual(self.path.read_bytes(), document)
        self.assertEqual(digest, hashlib.sha256(document).hexdigest())
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)
        self.assertEqual(self.names(), ["ble_locator_model.2026-11-27.json", "ble_locator_model.json"])

    def test_a_backup_that_already_exists_is_not_overwritten(self):
        kept = write(self.dir / "ble_locator_model.2026-11-27.json", json.dumps(self.LIVE))
        self.path.write_text(json.dumps(self.CANDIDATE))
        R.deploy(self.box, {"trained_at": "2026-11-27T20:00:00Z"}, {"trained_at": "2026-12-08T02:30:00Z"})
        self.assertEqual(json.loads(kept.read_text()), self.LIVE)

    def test_a_file_that_arrives_other_than_it_was_sent_is_not_put_live_and_leaves_nothing_behind(self):
        wrong = types.SimpleNamespace(hexdigest=lambda: "0" * 64)
        with patch.object(R.hashlib, "sha256", return_value=wrong), self.assertRaises(RuntimeError):
            R.deploy(self.box, self.LIVE, self.CANDIDATE)
        self.assertEqual(json.loads(self.path.read_text()), self.LIVE)
        self.assertNotIn("ble_locator_model.json.tmp", self.names())
        self.assertEqual(self.names(), ["ble_locator_model.2026-11-27.json", "ble_locator_model.json"])


class Loaded(OnThisMachine):
    SINCE = "2026-12-07 02:30:00.000000"
    LINE = "{} INFO BleLocator: BleLocator: model of {} loaded from /conf/x.json: 9 rooms, 23 scanners"

    def test_the_log_must_show_the_new_models_date_loaded_after_the_swap(self):
        for name, lines, expected in (
                ("loaded after", [self.LINE.format("2026-12-07 02:30:05.000100", "2026-12-07")], True),
                ("loaded before the swap", [self.LINE.format("2026-12-07 02:29:59.999999", "2026-12-07")], False),
                ("another model loaded", [self.LINE.format("2026-12-07 02:30:05.000100", "2026-11-27")], False),
                ("not at all", ["2026-12-07 02:31:00.000000 INFO something else"], False)):
            with self.subTest(name):
                log = write(self.dir / "appdaemon.log", "\n".join(lines) + "\n")
                with patch.object(R, "AD_LOG", str(log)), patch.object(R, "CONFIRM_S", 0), \
                        patch.object(R.time, "sleep"):
                    self.assertEqual(R.loaded(self.box, "2026-12-07", self.SINCE), expected)

    def test_it_waits_for_the_line_and_gives_up_after_confirm_s(self):
        log = write(self.dir / "appdaemon.log", "")
        naps = []

        def sleep(seconds):
            naps.append(seconds)
            if len(naps) == 2:
                log.write_text(self.LINE.format("2026-12-07 02:30:05.000100", "2026-12-07") + "\n")

        with patch.object(R, "AD_LOG", str(log)), patch.object(R.time, "sleep", sleep):
            self.assertTrue(R.loaded(self.box, "2026-12-07", self.SINCE))
        self.assertEqual(naps, [5, 5])


class Notify(OnThisMachine):
    """The push: the service the notifier names, a token from the container, HA's own API."""

    def serve(self, status=200):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                self.server.seen.append((self.path, self.headers["Authorization"], json.loads(body)))
                self.send_response(status)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"[]")

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        notifier = write(self.dir / "mobile_notifier.yaml", yaml.safe_dump(
            {"MobileNotifier": {"user_notification_service": "notify.mobile_app_phone"}}))
        for name, value in (("HA_URL", f"http://127.0.0.1:{server.server_address[1]}"), ("NOTIFIER", str(notifier))):
            patcher = patch.object(R, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return server

    def test_the_line_goes_to_the_notifiers_own_phone_with_the_token_of_the_container(self):
        server = self.serve()
        R.notify(self.box, "Weekly retrain: kept the model of 04.12")
        self.assertEqual(server.seen, [("/api/services/notify/mobile_app_phone", "Bearer tok-123",
                                        {"title": "BleLocator", "message": "Weekly retrain: kept the model of 04.12"})])

    def test_a_push_that_ha_refuses_is_an_error(self):
        self.serve(status=500)
        with self.assertRaisesRegex(RuntimeError, "HTTP Error 500"):
            R.notify(self.box, "x")


class OneRun(unittest.TestCase):
    """main(): what a pass, a rejection, a failure and a dry run each do, with the box's model file, the swap and the
    phone recorded instead of done."""

    LIVE = {"trained_at": "2026-11-27T09:03:00Z"}
    CANDIDATE = {"trained_at": "2026-12-07T02:30:00Z"}

    def run_main(self, args, retrain=None, loaded=True, push=None):
        calls = []
        box = types.SimpleNamespace(read=lambda path: calls.append(("read", path)) or json.dumps(self.LIVE).encode())
        if isinstance(retrain, Exception):
            step = patch.object(R, "retrain", side_effect=retrain)
        else:
            step = patch.object(R, "retrain", return_value=retrain)

        def notify(_, text):
            calls.append(("notify", text))
            if push:
                raise push

        with patch.object(R, "Box", lambda: box), step, \
                patch.object(R, "box_time", lambda _: calls.append(("time",)) or "T0"), \
                patch.object(R, "deploy", lambda _, live, new: calls.append(("deploy", new["trained_at"])) or "d1g"), \
                patch.object(R, "loaded", lambda _, date, since: calls.append(("loaded", date, since)) or loaded), \
                patch.object(R, "notify", notify), contextlib.redirect_stdout(io.StringIO()) as out:
            status = R.main(args)
        return status, calls[1:], out.getvalue().strip()

    def test_a_pass_swaps_the_file_waits_for_the_app_and_says_nothing_to_mikkel(self):
        status, calls, out = self.run_main([], (self.CANDIDATE, "", False))
        self.assertEqual((status, calls), (0, [("time",), ("deploy", "2026-12-07T02:30:00Z"),
                                               ("loaded", "2026-12-07", "T0")]))
        self.assertEqual(out.splitlines(),
                         [f"wrote {R.MODEL}, sha256 d1g", "the model of 07.12 replaces the one of 27.11"])

    def test_a_checked_live_model_is_written_again_and_says_nothing_to_mikkel(self):
        checked = dict(self.LIVE, checked_at="2026-12-16T02:30:00Z")
        line = "kept the model of 27.11: x; it beats a fresh fit, so it counts as checked on 16.12"
        status, calls, out = self.run_main([], (checked, line, False))
        self.assertEqual((status, calls), (0, [("time",), ("deploy", "2026-11-27T09:03:00Z"),
                                               ("loaded", "2026-11-27", "T0")]))
        self.assertEqual(out.splitlines()[-1], line)
        status, calls, out = self.run_main(["--dry-run"], (checked, line, False))
        self.assertEqual((status, calls, out), (0, [], line))

    def test_the_live_model_is_read_from_the_box(self):
        box_paths = []
        with patch.object(R, "retrain", return_value=(None, "quiet", False)), \
                contextlib.redirect_stdout(io.StringIO()), \
                patch.object(R, "Box", lambda: types.SimpleNamespace(
                    read=lambda path: box_paths.append(path) or json.dumps(self.LIVE).encode())):
            R.main(["--dry-run", "--model", "/tmp/old.json"])
            R.main([])
        self.assertEqual(box_paths, ["/tmp/old.json", R.MODEL])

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

    def test_a_push_that_fails_is_said_and_fails_the_run(self):
        status, calls, out = self.run_main([], (None, "kept the model of 27.11: x", True), push=RuntimeError("down"))
        self.assertEqual(status, 1)
        self.assertEqual(out.splitlines()[-1], "could not push it: RuntimeError('down')")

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
