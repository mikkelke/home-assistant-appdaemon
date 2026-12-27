"""Retrains the BleLocator room model weekly and puts it live only if it is no worse than the live one.
Runs on Acer as a user timer; everything on the rooftop box goes over ssh and `sudo -n`. `--dry-run` changes and
sends nothing.

Windows: the robot windows the position log closed after the last of the live model's trained_windows are new; the
candidate is scripts/ble_locator_train.py's fit on the old and new windows. With none, the live model stays and
Mikkel hears it only when the model expires within 8 days.
Replay: both models answer the last LOOKBACK_DAYS days of the readings log through the app's BleLocator._answer.
Ground truth, as `kind`: night (own room, 01-06 by radar share, or Mikkel on the wireless charger 23-07), bed,
bathdisp (Mikkel at the bathroom display), solo (alone in the flat, one radar zone on); the robot's settled room
for the beacon.
Landing: the phones' rows next to each front door opening DoorEntry named people at (its door_entry_log) are the
Landing room's samples, before the opening for those who entered and after it for those who left; with fewer than
LANDING_MIN_OPENINGS such openings the live model's Landing, if any, is kept.
Gate: a person subject, the robot rounds and the held-out robot rounds (each day with new windows left out of the fit
in turn) may each drop at most MAX_DROP percentage points vs the live model. Held out, a room is not scored on a day
that is the only one with a scanner's samples there: without that day the fit takes the scanner as unseen in the
room. A candidate with Landing must also answer Landing within landing_s of the opening for at least LANDING_LEFT_MIN
% of those who left, at most LANDING_STRAY_MAX % of the phones DoorEntry named neither way, and lose at most
LANDING_MAX_DROP points on those who left vs live. A pass writes the candidate and
waits for AppDaemon to log 'model of <date> loaded'; a fail or a run that cannot finish leaves the live file and
sends Mikkel a line.
"""

import argparse
import bisect
import collections
import datetime as dt
import json
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

import ble_locator_train as trainer

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "Compression=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4", "rooftop"]
APPS = "/data/appdaemon/apps"
PRESENCE = f"{APPS}/presence"
MODEL = f"{PRESENCE}/ble_locator_model.json"
READINGS = f"{PRESENCE}/ble_locator_readings.jsonl"
POSITIONS = f"{PRESENCE}/beacon_position_log.jsonl"
DOOR_LOG = f"{PRESENCE}/door_entry_log.jsonl"
AD_LOG = "/data/appdaemon/logs/appdaemon.log"
REGISTRIES = ("core.area_registry", "core.entity_registry", "core.device_registry")
CPH = ZoneInfo("Europe/Copenhagen")
NOTIFY_PY = "/home/mke/offload/jobs/agent-watch/venv/bin/python"
NOTIFY_BIN = "/home/mke/offload/jobs/agent-watch/bin"
KIND = "ble-locator-retrain"

LOOKBACK_DAYS = 14
MAX_DROP = 1.0
LEAD_S = 600
CONFIRM_S = 120
DAY_S = 86400
LANDING = "Landing"
LANDING_MIN_OPENINGS = 10
LANDING_LEFT_MIN = 85.0
LANDING_STRAY_MAX = 5.0
LANDING_MAX_DROP = 5.0
LANDING_LEAD_S = 720
ENTERED_S = (-20, 0)
LEFT_S = (10, 40)

PEOPLE = ("mikkel", "claudia", "kristine")
ROBOT = "rober2_beacon"
ZONES = {"bedroom": "Bedroom", "kitchen": "Kitchen", "living_room": "Living room", "dining_room": "Dining room",
         "claudias_room": "Claudias Room", "kristines_room": "Kristines room", "bathroom": "Bathroom",
         "guest_bathroom": "Guest bathroom", "hallway": "Hallway"}
OWN_ZONE = {"claudia": "claudias_room", "kristine": "kristines_room"}
CHARGER = "sensor.mikkels_ofx9p_charger_type"
BED = "binary_sensor.bed_presence_6b9c94_bed_occupied_either"
DOOR = "binary_sensor.apartment_door_open"
ENTITIES = ([f"binary_sensor.{zone}_active" for zone in ZONES] + [f"person.{p}" for p in PEOPLE]
            + [CHARGER, BED, DOOR, "sensor.bathroom_display", "binary_sensor.rober2_cleaning", "vacuum.rober2",
               "sensor.rober2_current_room"])

# Scripts that run on the box as root. Each is preceded by `ARGUMENT = <the JSON value Box.python was given>`.

# Prints [entity, time, state] for each recorder row inside the entity's spans, after the entity's state at the
# start of each span (its last row before it, given the span's start as its time).
EXPORT = """
import json, sqlite3
db = sqlite3.connect("file:%s?mode=ro" % ARGUMENT["database"], uri=True)
rows = "select s.state, s.last_updated_ts from states s join states_meta m on s.metadata_id = m.metadata_id "
before = rows + "where m.entity_id = ? and s.last_updated_ts < ? order by s.last_updated_ts desc limit 1"
inside = rows + "where m.entity_id = ? and s.last_updated_ts between ? and ? order by s.last_updated_ts"
for entity, spans in ARGUMENT["spans"].items():
    for lo, hi in spans:
        for state, _ in db.execute(before, (entity, lo)):
            print(json.dumps([entity, lo, state], separators=(",", ":")))
        for state, t in db.execute(inside, (entity, lo, hi)):
            print(json.dumps([entity, t, state], separators=(",", ":")))
"""

# Prints the lines of the readings log from `start` on, compared as text: a line starts {"t":<10-digit epoch>.
TAIL = """
import sys
start = str(int(ARGUMENT["start"])).encode()
for line in open(ARGUMENT["path"], "rb"):
    if line[5:15] >= start:
        sys.stdout.buffer.write(line)
"""

# Runs on the box as root with the model's path and the path of its backup as arguments and the new file on stdin.
SWAP = ('cp -p "$1" "$2" && cat > "$1.tmp" && python3 -m json.tool "$1.tmp" > /dev/null && chmod 0644 "$1.tmp" '
        '&& sync "$1.tmp" && mv -f "$1.tmp" "$1" || { rm -f "$1.tmp"; exit 1; }')


# ---------- the box ----------

class Box:
    """The rooftop box over ssh. A command runs there as the ssh user; `sudo -n` in it makes it root."""

    def run(self, command, stdin=b"", stdout=subprocess.PIPE):
        """What the command printed, as bytes (nothing when `stdout` is a file); an error with ssh's last words
        when it fails."""
        done = subprocess.run(SSH + [command], input=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=900)
        if done.returncode:
            raise RuntimeError(f"ssh {command[:60]!r} failed with {done.returncode}: "
                               f"{(done.stderr.decode(errors='replace').strip().splitlines() or [''])[-1][-200:]}")
        return done.stdout

    def read(self, path):
        return self.run(f"sudo -n cat {shlex.quote(path)}")

    def grep(self, needle, path):
        """The lines of a file that contain `needle`; no match is no lines, an unreadable file an error."""
        out = self.run(f"sudo -n grep -a -F {shlex.quote(needle)} {shlex.quote(path)}; [ $? -le 1 ]")
        return out.decode(errors="replace").splitlines()

    def python(self, source, argument, stdout=subprocess.PIPE):
        """What a script printed that runs on the box as root at the lowest priority and finds `argument` (a JSON
        value) as ARGUMENT."""
        program = f"import json\nARGUMENT = json.loads({json.dumps(json.dumps(argument))})\n{source}"
        return self.run("sudo -n nice -n 19 python3 -", stdin=program.encode(), stdout=stdout)

    def recorder(self, spans):
        """An in-memory recorder holding the rows of {entity: [(lo, hi), ...]} as HA's tables do."""
        db = sqlite3.connect(":memory:")
        db.execute("create table states_meta (metadata_id integer primary key, entity_id text)")
        db.execute("create table states (metadata_id integer, state text, last_updated_ts real)")
        ids = {}
        for line in self.python(EXPORT, {"database": trainer.DATABASE, "spans": spans}).decode().splitlines():
            entity, t, state = json.loads(line)
            if entity not in ids:
                ids[entity] = len(ids)
                db.execute("insert into states_meta values (?, ?)", (ids[entity], entity))
            db.execute("insert into states values (?, ?, ?)", (ids[entity], state, t))
        return db

    def readings(self, start, local):
        """Writes the lines of the readings log from `start` on to the file `local`."""
        with open(local, "wb") as f:
            self.python(TAIL, {"path": READINGS, "start": start}, stdout=f)


def merged(spans):
    """The (lo, hi) spans with overlapping ones joined, oldest first."""
    out = []
    for lo, hi in sorted(spans):
        if out and lo <= out[-1][1]:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return out


def recorder_spans(table, windows, start, now):
    """{entity: spans} of the recorder rows a run reads: around each window (as trainer.read_points asks, from an
    hour before it) the beacon's distances, the robot's room and the vacuum's state, and from an hour before the day
    before `start` to `now` everything the ground truth reads."""
    around = [(a - 3600, b) for a, b in windows]
    spans = {f"{trainer.BEACON}_distance_to_{suffix}": around for suffix in table}
    spans.update({"sensor.rober2_current_room": around, "vacuum.rober2": around})
    for entity in ENTITIES:
        spans[entity] = spans.get(entity, []) + [(start - DAY_S - 3600, now)]
    return {entity: merged(s) for entity, s in spans.items()}


# ---------- windows and the candidate ----------

def parsed(lines):
    """The JSON rows of `lines`; a line that is not a whole row is skipped."""
    for line in lines:
        try:
            yield json.loads(line)
        except ValueError:
            continue


def closed_windows(lines):
    """(start, end) of each window the lines of the position log opened and closed, oldest first."""
    windows, start = [], None
    for row in parsed(lines):
        if row.get("event") == "start":
            start = row["t"]
        elif row.get("event") == "end" and start is not None:
            windows.append((start, row["t"]))
            start = None
    return windows


def trained_windows(doc):
    return [(trainer.ts(w["start"]), trainer.ts(w["end"])) for w in doc["trained_windows"]]


def fit(points, windows, table, landing=None):
    """The model document fitted on `points`, with `landing` ({address: (mean, sd, n)}) as the Landing room when
    given, or None when no room has enough settled samples. Landing keeps only scanners another room has stats for:
    a scanner only Landing knows would score as unseen in every other room and reorder them."""
    by_address = {s["address"]: s for s in table.values()}
    trainer.mark_samples(points, by_address)
    rooms = sorted({p["room"] for p in points if p["scored"]})
    if not rooms:
        return None
    stats = trainer.fit([p for p in points if p["scored"]])
    known = {a for per in stats.values() for a in per}
    landing = {a: v for a, v in (landing or {}).items() if a in known}
    if landing and LANDING not in rooms:
        stats[LANDING] = landing
        rooms = sorted(rooms + [LANDING])
    return trainer.model_document(rooms, by_address, stats, (windows[0][0], windows[-1][1]), table, windows=windows)


# ---------- ground truth ----------

def changes(rows):
    """`rows` ((time, state), oldest first) with the repeats of a state left out."""
    out = []
    for t, state in rows:
        if not out or out[-1][1] != state:
            out.append((t, state))
    return out


def local(t):
    return dt.datetime.fromtimestamp(t, CPH)


class Truth:
    """What HA recorded, read at any time, and the room a phone or the robot is known to be in from it."""

    def __init__(self, db, start, end):
        rows = trainer.history(db, ENTITIES, start - DAY_S, end)
        self.series = {e: trainer.Series(changes(rows[e])) for e in ENTITIES}
        self.shares = {}

    def state(self, entity, t):
        return self.series[entity].at(t)[1]

    def door_openings(self):
        """The times the front door opened, oldest first."""
        door = self.series[DOOR]
        return [t for t, state in zip(door.times, door.values) if state == "on"]

    def own_room_share(self, person, day):
        """The share of the minutes from 01 to 06 on `day` the person was home with her own room's radar on."""
        if (person, day) not in self.shares:
            first, home, on = dt.datetime.combine(day, dt.time(1), CPH), 0, 0
            for minute in range(300):
                t = (first + dt.timedelta(minutes=minute)).timestamp()
                if self.state(f"person.{person}", t) == "home":
                    home += 1
                    on += self.state(f"binary_sensor.{OWN_ZONE[person]}_active", t) == "on"
            self.shares[person, day] = on / home if home else 0.0
        return self.shares[person, day]

    def alone_in(self, person, t):
        """The one room the radar has had on for a minute while everyone else is out and the robot is not
        cleaning, else None."""
        cleaned, state = self.series["binary_sensor.rober2_cleaning"].at(t)
        busy = state == "on" or (state in ("off", "unavailable") and cleaned and t - cleaned < 300)
        if busy or any(self.state(f"person.{p}", t) != "not_home" for p in PEOPLE if p != person):
            return None
        on = [zone for zone in ZONES if self.state(f"binary_sensor.{zone}_active", t) == "on"]
        since = max(self.series[f"binary_sensor.{zone}_active"].at(t)[0] or 0 for zone in ZONES)
        return ZONES[on[0]] if len(on) == 1 and t - since >= 60 else None

    def phone_kinds(self, person, t):
        """[(kind, room)] the person is known to be in at t."""
        if self.state(f"person.{person}", t) != "home":
            return []
        hour, kinds = local(t).hour, []
        if person == "mikkel":
            if (hour >= 23 or hour < 7) and self.state(CHARGER, t) == "wireless":
                kinds.append(("night", "Bedroom"))
        elif 1 <= hour < 6 and self.own_room_share(person, local(t).date()) >= 0.3:
            kinds.append(("night", ZONES[OWN_ZONE[person]]))
        if room := self.alone_in(person, t):
            kinds.append(("solo", room))
        if person == "mikkel":
            if (self.state("sensor.bathroom_display", t) == "mikkel" and self.state(CHARGER, t) == "none"
                    and self.state("binary_sensor.bathroom_active", t) == "on"):
                kinds.append(("bathdisp", "Bathroom"))
            if self.state(BED, t) == "on" and not any(kind == "night" for kind, _ in kinds):
                kinds.append(("bed", "Bedroom"))
        return kinds

    def robot_room(self, t):
        """The room the robot has been in for a minute on each side of t while it cleans, else None."""
        if self.state("vacuum.rober2", t) != "cleaning":
            return None
        rooms = self.series["sensor.rober2_current_room"]
        since, room = rooms.at(t)
        later = bisect.bisect_right(rooms.times, t)
        settled = since is not None and t - since >= 60 and (later == len(rooms.times) or rooms.times[later] - t >= 60)
        return trainer.ROBOT_ROOM.get(room, room) if settled and room not in ("unknown", "unavailable") else None


# ---------- replay ----------

def load_app(directory):
    """The deployed ble_locator module, imported without AppDaemon."""
    for name in ("appdaemon", "appdaemon.plugins", "appdaemon.plugins.hass", "appdaemon.plugins.hass.hassapi"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["appdaemon.plugins.hass.hassapi"].Hass = object
    sys.path.insert(0, str(directory))
    import ble_locator
    return ble_locator


class Replay:
    """One model answering the readings log's rows as the app does, with the app's defaults: its own
    BleLocator._answer, once for each tick a row stands for."""

    def __init__(self, app, doc, config, doors=()):
        self.app, self.tick, self.doors = app, float(config.get("interval_s", 5)), list(doors)
        self.ticks = max(1, round(float(config.get("readings_interval_s", 10)) / self.tick))
        self.settings = types.SimpleNamespace(
            _active=app.Model(doc), fresh_s=float(config.get("fresh_s", 120)),
            min_scanners=int(config.get("min_scanners", 3)), switch_margin=float(config.get("switch_margin", 0.6)),
            unreachable_areas=set(config.get("unreachable_areas") or ()),
            landing_area=str(config.get("landing_area") or LANDING), landing_s=float(config.get("landing_s", 45)),
            _door_opened=None)
        self.tracks = {d["name"]: app.Track(d["name"], str(d["address"]).lower(), d["bermuda_area"])
                       for d in config["devices"]}

    def room(self, row):
        app = self.app
        first = row["t"] - self.tick * (self.ticks - 1)
        adverts = {a: {"scanner_address": a, "stamp": first,
                       "rssi_distance": 10 ** ((app.RAW_REF_POWER_DB - db) / app.RAW_DB_PER_DECADE)}
                   for a, db in row["db"].items()}
        for k in range(self.ticks):
            now = first + k * self.tick
            i = bisect.bisect_right(self.doors, now)
            self.settings._door_opened = self.doors[i - 1] if i else None
            answer = app.BleLocator._answer(self.settings, self.tracks[row["device"]], {"adverts": adverts},
                                            row["bermuda_area"], now)
        return answer["room"]


def readings(path, start, end):
    """The rows of the readings log with start <= t < end."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for row in parsed(f):
            if row["t"] >= end:
                break
            if row["t"] >= start:
                yield row


def replay_people(app, config, models, truth, start, end, robot_windows, log):
    """({(person, kind): [live right, candidate right, rows]}, the beacon's rows inside robot_windows) of the
    `models` (live, candidate) over the readings log at `log` from start to end."""
    replays = [Replay(app, doc, config, truth.door_openings()) for doc in models]
    tally = collections.defaultdict(lambda: [0, 0, 0])
    robot_rows = []
    for row in readings(log, start, end):
        if row["device"] in PEOPLE:
            kinds = truth.phone_kinds(row["device"], row["t"])
            rooms = [replay.room(row) for replay in replays]
            for kind, true_room in kinds:
                cell = tally[row["device"], kind]
                cell[0] += rooms[0] == true_room
                cell[1] += rooms[1] == true_room
                cell[2] += 1
        elif row["device"] == ROBOT and any(a - LEAD_S <= row["t"] < b for a, b in robot_windows):
            robot_rows.append(row)
    return tally, robot_rows


def door_labels(lines, start, end):
    """[(opening time, entered, left)] of the door log's `lines` with start <= time < end, oldest first; entered and
    left are the sets of PEOPLE DoorEntry named from their phone, not from a door code."""
    out = []
    for row in parsed(lines):
        try:
            t = dt.datetime.fromisoformat(row["door_opened_at"]).timestamp()
        except (KeyError, TypeError, ValueError):
            continue
        if start <= t < end:
            names = lambda key: {str(n).lower() for n in row.get(key) or () if n != row.get("by_code")} & set(PEOPLE)
            out.append((t, names("entered"), names("left")))
    return sorted(out, key=lambda label: label[0])


def door_rows(log, start, end, labels, landing_s):
    """{phone: [row]} of the phones' rows from LANDING_LEAD_S before each opening to landing_s after it."""
    times, out = [t for t, _, _ in labels], collections.defaultdict(list)
    for row in readings(log, start, end):
        if row["device"] in PEOPLE:
            i = bisect.bisect_left(times, row["t"] - landing_s)
            if i < len(times) and times[i] - LANDING_LEAD_S <= row["t"]:
                out[row["device"]].append(row)
    return out


def landing_samples(labels, rows, by_address, min_scanners):
    """(samples of the Landing room, openings they came from): rows heard by min_scanners known scanners in ENTERED_S
    around an opening for those who entered, LEFT_S for those who left, where no other opening falls in that span."""
    times, samples, used = [t for t, _, _ in labels], [], set()
    for t, entered, left in labels:
        for names, (lo, hi) in ((entered, ENTERED_S), (left, LEFT_S)):
            a, b = t + lo, t + hi
            if any(a <= other <= b for other in times if other != t):
                continue
            for name in names:
                for row in rows.get(name, ()):
                    db = {k: v for k, v in row["db"].items() if k in by_address}
                    if a <= row["t"] < b and len(db) >= min_scanners:
                        samples.append({"room": LANDING, "db": db})
                        used.add(t)
    return samples, len(used)


def replay_landing(app, config, models, labels, doors, rows):
    """{"left"|"entered"|"stray": [live right, candidate right, pairs]}: for each opening and each phone heard within
    landing_s after it, whether each model answered Landing then; right is Landing for those DoorEntry named and
    no Landing for the others (stray)."""
    landing_s = float(config.get("landing_s", 45))
    tally = {kind: [0, 0, 0] for kind in ("left", "entered", "stray")}
    for t, entered, left in labels:
        for person in PEOPLE:
            mine = [r for r in rows.get(person, ()) if t - LANDING_LEAD_S <= r["t"] <= t + landing_s]
            if not any(r["t"] >= t for r in mine):
                continue
            kind = "left" if person in left else "entered" if person in entered else "stray"
            replays = [Replay(app, doc, config, doors) for doc in models]
            said = [False] * len(models)
            for row in mine:
                rooms = [replay.room(row) for replay in replays]
                if row["t"] >= t:
                    said = [s or room == LANDING for s, room in zip(said, rooms)]
            cell = tally[kind]
            cell[0] += said[0] != (kind == "stray")
            cell[1] += said[1] != (kind == "stray")
            cell[2] += 1
    return tally


def replay_robot(app, config, truth, models, windows, rows, unscored=()):
    """[live right, candidate right, rows] of the `models` on the beacon's rows inside each window, started anew
    for each; rows in the `unscored` rooms are replayed but not counted."""
    tally = [0, 0, 0]
    for a, b in windows:
        replays = [Replay(app, doc, config) for doc in models]
        for row in rows:
            if a - LEAD_S <= row["t"] < b:
                rooms = [replay.room(row) for replay in replays]
                if row["t"] >= a and (true_room := truth.robot_room(row["t"])) and true_room not in unscored:
                    tally[0] += rooms[0] == true_room
                    tally[1] += rooms[1] == true_room
                    tally[2] += 1
    return tally


def held_out_robot(app, config, truth, live, candidate, points, windows, new, rows, table):
    """[live right, candidate right, rows] on the robot's own rounds: for each day with new windows a candidate is
    fitted without that day's windows and both models are replayed over them. Rooms where that fit lacks a scanner
    `candidate` has are not scored."""
    total = [0, 0, 0]
    days = collections.defaultdict(list)
    for window in new:
        days[local(window[0]).date()].append(window)
    for day in days.values():
        kept = [i for i, w in enumerate(windows) if w not in day]
        fold = fit([p for p in points if p["win"] in kept], [windows[i] for i in kept], table)
        if fold:
            unscored = {room for room, stats in candidate["stats"].items()
                        if stats.keys() - fold["stats"].get(room, {}).keys()}
            total = [x + y for x, y in zip(total, replay_robot(app, config, truth, (live, fold), day, rows, unscored))]
    return total


# ---------- the gate ----------

def table_line(label, rows, live, candidate):
    return f"{label:17}{rows:7d}{live:7.1f}{candidate:7.1f}{candidate - live:+7.1f}"


def compare(people, robot, held_out, landing=None):
    """(table lines, problems): the live model against the candidate on every subject, on the robot rounds, on
    the held-out ones and, when `landing` is given (the candidate has Landing), on the door openings; there "landing
    stray" is the share of phones DoorEntry named neither way that got Landing."""
    lines, problems = [], []
    for (person, kind), (live_right, candidate_right, rows) in sorted(people.items()):
        live, candidate = 100 * live_right / rows, 100 * candidate_right / rows
        lines.append(table_line(f"{person} {kind}", rows, live, candidate))
        if live - candidate > MAX_DROP:
            problems.append(f"{person} {kind} {live - candidate:.1f} points worse than live")
    if not lines:
        problems.append("no labelled phone rows")
    for label, (live_right, candidate_right, rows) in (("robot rounds", robot), ("held-out robot", held_out)):
        if not rows:
            problems.append(f"no {label} rows")
            continue
        live, candidate = 100 * live_right / rows, 100 * candidate_right / rows
        lines.append(table_line(label, rows, live, candidate))
        if live - candidate > MAX_DROP:
            problems.append(f"{label} {live - candidate:.1f} points worse than live")
    if landing is not None:
        problems += compare_landing(landing, lines)
    return lines, problems


def compare_landing(landing, lines):
    if not any(rows for _, _, rows in landing.values()):
        return ["no door openings to score Landing"]
    problems = []
    for kind in ("left", "entered", "stray"):
        live_right, candidate_right, rows = landing.get(kind, (0, 0, 0))
        if not rows:
            continue
        live, candidate = 100 * live_right / rows, 100 * candidate_right / rows
        if kind == "stray":
            live, candidate = 100 - live, 100 - candidate
        lines.append(table_line(f"landing {kind}", rows, live, candidate))
        if kind == "left" and candidate < LANDING_LEFT_MIN:
            problems.append(f"landing left {candidate:.1f} % under {LANDING_LEFT_MIN:.0f} %")
        if kind == "left" and live - candidate > LANDING_MAX_DROP:
            problems.append(f"landing left {live - candidate:.1f} points worse than live")
        if kind == "stray" and candidate > LANDING_STRAY_MAX:
            problems.append(f"landing stray {candidate:.1f} % over {LANDING_STRAY_MAX:.0f} %")
    return problems


# ---------- going live and telling ----------

def deploy(box, live, candidate):
    """Keeps the live file as <name>.<its date>.json and puts the candidate in its place, as the trainer writes a
    model file."""
    document = (json.dumps(candidate, indent=1, sort_keys=True) + "\n").encode()
    kept = f"{MODEL.removesuffix('.json')}.{live['trained_at'][:10]}.json"
    box.run("sudo -n sh -c " + shlex.quote(SWAP) + " sh " + " ".join(shlex.quote(x) for x in (MODEL, kept)),
            stdin=document)


def loaded(box, date):
    """Whether AppDaemon logs 'model of <date> loaded' within CONFIRM_S seconds."""
    deadline = time.monotonic() + CONFIRM_S
    while not box.grep(f"BleLocator: model of {date} loaded", AD_LOG):
        if time.monotonic() > deadline:
            return False
        time.sleep(5)
    return True


def send_signal(text):
    """One message to Mikkel through Acer's notifier; an error unless Signal took it."""
    code = ("import sys; sys.path.insert(0, sys.argv[3]); import notify; "
            "sent, errors = notify.send(sys.argv[1], kind=sys.argv[2]); sys.exit(0 if 'signal' in sent else 1)")
    subprocess.run([NOTIFY_PY, "-c", code, text, KIND, NOTIFY_BIN], check=True, timeout=120)


# ---------- one run ----------

def short(iso):
    """'04.12' for an ISO date or time."""
    return f"{iso[8:10]}.{iso[5:7]}"


def retrain(box, live, now):
    """(candidate or None, the line for Mikkel or ""). Prints the comparison."""
    config = yaml.safe_load(box.read(f"{PRESENCE}/ble_locator.yaml"))["BleLocator"]
    windows = trained_windows(live)
    new = [w for w in closed_windows(box.grep('"event"', POSITIONS)) if w[0] >= windows[-1][1]]
    if not new:
        valid_to = trainer.ts(live["trained_at"]) + float(config.get("max_model_age_days", 14)) * DAY_S
        if valid_to - now > 8 * DAY_S:
            return None, ""
        return None, f"no robot window since the model of {short(live['trained_at'])}, valid to {local(valid_to):%d.%m}"
    windows += new
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        (work / "app").mkdir()
        (work / "app/ble_locator.py").write_bytes(box.read(f"{PRESENCE}/ble_locator.py"))
        (work / "storage").mkdir()
        for name in REGISTRIES:
            (work / "storage" / name).write_bytes(box.read(trainer.STORAGE + name))
        table = trainer.read_scanners(f"{work}/storage/")[1]
        start = min(now - LOOKBACK_DAYS * DAY_S, new[0][0] - LEAD_S)
        db = box.recorder(recorder_spans(table, windows, start, now))
        points = trainer.read_points(db, table, windows)
        log = work / "readings.jsonl"
        box.readings(start, log)
        landing_s = float(config.get("landing_s", 45))
        labels = door_labels(box.grep('"door_opened_at"', DOOR_LOG), start + LANDING_LEAD_S, now - landing_s)
        near = door_rows(log, start, now, labels, landing_s)
        samples, openings = landing_samples(labels, near, {s["address"] for s in table.values()},
                                            int(config.get("min_scanners", 3)))
        print(f"landing: {len(samples)} samples from {openings} of {len(labels)} door openings")
        if openings >= LANDING_MIN_OPENINGS:
            landing = trainer.fit(samples)[LANDING]
        else:
            landing = {a: tuple(v) for a, v in live.get("stats", {}).get(LANDING, {}).items()}
        candidate = fit(points, windows, table, landing)
        if not candidate:
            raise ValueError("no room has enough settled samples")
        truth, app = Truth(db, start, now), load_app(work / "app")
        people, rows = replay_people(app, config, (live, candidate), truth, start, now, new, log)
        robot = replay_robot(app, config, truth, (live, candidate), new, rows)
        held_out = held_out_robot(app, config, truth, live, candidate, points, windows, new, rows, table)
        door = (replay_landing(app, config, (live, candidate), labels, truth.door_openings(), near)
                if LANDING in candidate.get("rooms", ()) else None)
        db.close()
    lines, problems = compare(people, robot, held_out, door)
    print(f"{'subject':17}{'rows':>7}{'live':>7}{'new':>7}{'change':>7}")
    print("\n".join(lines))
    if not problems:
        return candidate, ""
    return None, f"kept the model of {short(live['trained_at'])}: " + "; ".join(problems[:2])


def main(argv=None):
    parser = argparse.ArgumentParser(description="Retrain the BleLocator model and put it live if it is no worse.")
    parser.add_argument("--dry-run", action="store_true", help="print the comparison; change and send nothing")
    args = parser.parse_args(argv)
    box, status = Box(), 0
    try:
        live = json.loads(box.read(MODEL))
        candidate, message = retrain(box, live, time.time())
        if candidate:
            old, new = short(live["trained_at"]), short(candidate["trained_at"])
            if args.dry_run:
                print(f"the model of {new} would replace the one of {old}")
            else:
                deploy(box, live, candidate)
                if loaded(box, candidate["trained_at"][:10]):
                    print(f"the model of {new} replaces the one of {old}")
                else:
                    message, status = f"the model of {new} is written but AppDaemon has not logged it loaded", 1
    except Exception as error:
        message, status = f"could not run: {error}", 1
    if message:
        print(message)
        if not args.dry_run:
            try:
                send_signal(f"BleLocator weekly retrain: {message}")
            except Exception as error:
                print(f"could not send it: {error!r}")
                status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
