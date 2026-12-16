"""Retrains the BleLocator room model every week and puts it live only if it is no worse than the live one.
It runs on Acer as a user timer. Everything on the rooftop box goes over ssh, as root through `sudo -n`: the reads
of the live model, the app, the position log and HA's registries; the recorder rows and the readings log the run
needs (small scripts that run there pick them out); the write of the model file; the check of the AppDaemon log;
and the push to Mikkel's phone. The fit and the replays run on Acer. `--dry-run` prints the comparison and
changes nothing on the box and sends nothing.

WINDOWS. The live model file lists the robot windows it was fitted on (trained_windows). New windows are those
the position log (beacon_position_log.jsonl) opened and closed after the last of them. The candidate is
scripts/ble_locator_train.py's fit on the live model's windows and the new ones. With no new window there is
nothing to learn and the live model stays.

REPLAY. Both models answer every row of the readings log from the last LOOKBACK_DAYS days (ble_locator.py's
module docstring has the rows) through the deployed app's own BleLocator._answer, once for each tick of
interval_s a row stands for, so the filter, the switch margin and the fall back to Bermuda's area are the app's.

GROUND TRUTH. What HA recorded gives a room for a phone's rows, as `kind`: night (a housemate's own room
between 01 and 06 when her radar was on in it for 30 % of the minutes she was home, Mikkel's bedroom on the
wireless charger from 23 to 07), bed (the bed sensor), bathdisp (Mikkel at the bathroom display, not charging)
and solo (alone in the flat, one radar zone on for a minute). The robot's own room, settled for a minute on
each side while it cleans, is the truth for the beacon's rows.

GATE. The candidate passes when all three hold: it beats the nearest scanner by the trainer's MIN_GAIN points
in the trainer's own leave-one-block-out test; no (person, kind) with at least MIN_ROWS rows scores more than
MAX_DROP points below the live model; and it is right at least as often as the live model on held-out robot
rounds: each day with new windows is left out of the candidate's fit in turn and its windows replayed (live
never saw them). A pass writes the candidate (the live file is kept as ble_locator_model.<its date>.json) and
waits for the AppDaemon log to say 'model of <date> loaded'. A candidate that only loses to the live model,
while it beats the nearest scanner and both had rows to be scored on, shows the live model is as good as a fit
on fresh data: the live model is written again with checked_at, from which the app counts its age, and no push
goes out. Any other fail, or a run that cannot finish, leaves the live file and sends Mikkel one line of facts
through the notifier's own phone.

Run on Acer:
  python3 ble_locator_retrain.py [--dry-run] [--model PATH_ON_THE_BOX]
"""

import argparse
import bisect
import collections
import datetime as dt
import hashlib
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

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "Compression=yes", "rooftop"]
APPS = "/data/appdaemon/apps"
PRESENCE = f"{APPS}/presence"
MODEL = f"{PRESENCE}/ble_locator_model.json"
READINGS = f"{PRESENCE}/ble_locator_readings.jsonl"
POSITIONS = f"{PRESENCE}/beacon_position_log.jsonl"
NOTIFIER = f"{APPS}/notify/mobile_notifier.yaml"
AD_LOG = "/data/appdaemon/logs/appdaemon.log"
HA_URL = "http://127.0.0.1:8123"
TOKEN_CONTAINER = "ha-mcp"
REGISTRIES = ("core.area_registry", "core.entity_registry", "core.device_registry")
CPH = ZoneInfo("Europe/Copenhagen")

LOOKBACK_DAYS = 14
MAX_DROP = 1.0
MIN_ROWS = 100
LEAD_S = 600
TICKS = 2
TELL_AFTER_DAYS = 7
CONFIRM_S = 120
DAY_S = 86400

PEOPLE = ("mikkel", "claudia", "kristine")
ROBOT = "rober2_beacon"
ZONES = {"bedroom": "Bedroom", "kitchen": "Kitchen", "living_room": "Living room", "dining_room": "Dining room",
         "claudias_room": "Claudias Room", "kristines_room": "Kristines room", "bathroom": "Bathroom",
         "guest_bathroom": "Guest bathroom", "hallway": "Hallway"}
OWN_ZONE = {"claudia": "claudias_room", "kristine": "kristines_room"}
CHARGER = "sensor.mikkels_ofx9p_charger_type"
BED = "binary_sensor.bed_presence_6b9c94_bed_occupied_either"
ENTITIES = ([f"binary_sensor.{zone}_active" for zone in ZONES] + [f"person.{p}" for p in PEOPLE]
            + [CHARGER, BED, "sensor.bathroom_display", "binary_sensor.rober2_cleaning", "vacuum.rober2",
               "sensor.rober2_current_room"])

# Scripts that run on the box as root. Each is preceded by `ARGUMENT = <the JSON value Box.python was given>`.

# Prints [entity, time, state] for each recorder row inside the entity's spans.
EXPORT = """
import json, sqlite3
db = sqlite3.connect("file:%s?mode=ro" % ARGUMENT["database"], uri=True)
q = ("select s.state, s.last_updated_ts from states s join states_meta m on s.metadata_id = m.metadata_id "
     "where m.entity_id = ? and s.last_updated_ts between ? and ? order by s.last_updated_ts")
for entity, spans in ARGUMENT["spans"].items():
    for lo, hi in spans:
        for state, t in db.execute(q, (entity, lo, hi)):
            print(json.dumps([entity, t, state], separators=(",", ":")))
"""

# Prints the lines of the readings log from `start` on. A line starts {"t":<epoch>,
TAIL = """
import sys
for line in open(ARGUMENT["path"], "rb"):
    if float(line[5:line.index(b",")]) >= ARGUMENT["start"]:
        sys.stdout.buffer.write(line)
"""

# One push to the phone the notifier sends its own messages to.
PUSH = """
import json, subprocess, urllib.request, yaml
service = yaml.safe_load(open(ARGUMENT["notifier"]))["MobileNotifier"]["user_notification_service"]
token = subprocess.run(["docker", "exec", ARGUMENT["container"], "printenv", "HOMEASSISTANT_TOKEN"],
                       capture_output=True, text=True, check=True).stdout.strip()
request = urllib.request.Request(
    ARGUMENT["url"] + "/api/services/" + service.replace(".", "/", 1), method="POST",
    data=json.dumps({"title": "BleLocator", "message": ARGUMENT["message"]}).encode(),
    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
urllib.request.urlopen(request, timeout=30).close()
"""

# Runs on the box as root with the model's path, the path of its backup and the sha256 of the new file as
# arguments and the new file on stdin. A backup that exists stays. The new file replaces the live one only when
# what arrived is what was sent.
SWAP = ('{ [ -e "$2" ] || cp -p "$1" "$2"; } && cat > "$1.tmp" && echo "$3  $1.tmp" | sha256sum -c --quiet - && '
        'chmod 0644 "$1.tmp" && sync "$1.tmp" && mv -f "$1.tmp" "$1" || { rm -f "$1.tmp"; exit 1; }')


# ---------- the box ----------

class Box:
    """The rooftop box over ssh. A command runs there as the ssh user; `sudo -n` in it makes it root."""

    def run(self, command, stdin=b"", timeout=900, stdout=subprocess.PIPE):
        """What the command printed, as bytes (nothing when `stdout` is a file); an error with ssh's last words
        when it fails."""
        done = subprocess.run(SSH + [command], input=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=timeout)
        if done.returncode:
            raise RuntimeError(f"ssh {command[:60]!r} failed with {done.returncode}: "
                               f"{done.stderr.decode(errors='replace').strip()[-300:]}")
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
        return self.run("sudo -n nice -n 19 python3 -", stdin=program.encode(), timeout=1800, stdout=stdout)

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

def closed_windows(lines):
    """(start, end) of each window the lines of the position log opened and closed, oldest first."""
    windows, start = [], None
    for line in lines:
        if '"event"' in line:
            row = json.loads(line)
            if row["event"] == "start":
                start = row["t"]
            elif row["event"] == "end" and start is not None:
                windows.append((start, row["t"]))
                start = None
    return windows


def trained_windows(doc):
    return sorted((trainer.ts(w["start"]), trainer.ts(w["end"])) for w in doc["trained_windows"])


def marked(points, table):
    """(copies of `points` with `scored` set, the rooms they model, the scanner table by address)."""
    by_address = {s["address"]: s for s in table.values()}
    copies = [dict(p) for p in points]
    trainer.mark_samples(copies, by_address)
    return copies, sorted({p["room"] for p in copies if p["scored"]}), by_address


def fit(points, windows, table):
    """The model document fitted on `points`, or None when no room has enough settled samples."""
    copies, rooms, by_address = marked(points, table)
    if not rooms:
        return None
    stats = trainer.fit([p for p in copies if p["scored"]])
    return trainer.model_document(rooms, by_address, stats, (windows[0][0], windows[-1][1]), table, windows=windows)


def gain(points, table):
    """The points a model fitted on `points` beats the nearest scanner by in the trainer's own test."""
    copies, rooms, by_address = marked(points, table)
    result = trainer.held_out(copies, rooms, by_address)
    return (trainer.balanced(result["model"]) - trainer.balanced(result["nearest"])) * 100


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
    """The deployed ble_locator module, imported without AppDaemon and without writing bytecode beside it."""
    for name in ("appdaemon", "appdaemon.plugins", "appdaemon.plugins.hass", "appdaemon.plugins.hass.hassapi"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["appdaemon.plugins.hass.hassapi"].Hass = object
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(directory))
    import ble_locator
    return ble_locator


class Replay:
    """One model answering the readings log's rows as the app does: its own BleLocator._answer, once for each
    tick a row stands for."""

    def __init__(self, app, doc, config):
        self.app, self.tick = app, float(config.get("interval_s", 5))
        self.settings = types.SimpleNamespace(
            _active=app.Model(doc), fresh_s=float(config.get("fresh_s", 120)),
            min_scanners=int(config.get("min_scanners", 3)), switch_margin=float(config.get("switch_margin", 0.6)),
            unreachable_areas=set(config.get("unreachable_areas") or ()))
        self.tracks = {d["name"]: app.Track(d["name"], str(d["address"]).lower(), d["bermuda_area"])
                       for d in config["devices"]}

    def room(self, row):
        app = self.app
        first = row["t"] - self.tick * (TICKS - 1)
        adverts = {a: {"scanner_address": a, "stamp": first,
                       "rssi_distance": 10 ** ((app.RAW_REF_POWER_DB - db) / app.RAW_DB_PER_DECADE)}
                   for a, db in row["db"].items()}
        for k in range(TICKS):
            answer = app.BleLocator._answer(self.settings, self.tracks[row["device"]], {"adverts": adverts},
                                            row["bermuda_area"], first + k * self.tick)
        return answer["room"]


def readings(path, start, end):
    """The rows of the readings log with start <= t < end. A line starts {"t":<epoch>, so old ones skip unparsed."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            t = float(line[5:line.index(",")])
            if t >= end:
                break
            if t >= start:
                yield json.loads(line)


def replay_people(app, config, docs, truth, start, end, robot_windows, log):
    """({model: {(person, kind): [right, rows]}}, the beacon's rows inside robot_windows) of the models over
    the readings log at `log` from start to end."""
    replays = {name: Replay(app, doc, config) for name, doc in docs.items()}
    tally = {name: collections.defaultdict(lambda: [0, 0]) for name in docs}
    robot_rows = []
    for row in readings(log, start, end):
        if row["device"] in PEOPLE:
            kinds = truth.phone_kinds(row["device"], row["t"])
            for name, replay in replays.items():
                room = replay.room(row)
                for kind, true_room in kinds:
                    cell = tally[name][row["device"], kind]
                    cell[0] += room == true_room
                    cell[1] += 1
        elif row["device"] == ROBOT and any(a - LEAD_S <= row["t"] < b for a, b in robot_windows):
            robot_rows.append(row)
    return tally, robot_rows


def replay_robot(app, config, truth, docs, windows, rows):
    """{model: [right, rows]} of each model on the beacon's rows inside each window, started anew for each."""
    tally = {name: [0, 0] for name in docs}
    for a, b in windows:
        inside = [r for r in rows if a - LEAD_S <= r["t"] < b]
        for name, doc in docs.items():
            replay = Replay(app, doc, config)
            for row in inside:
                room = replay.room(row)
                if row["t"] >= a and (true_room := truth.robot_room(row["t"])):
                    tally[name][0] += room == true_room
                    tally[name][1] += 1
    return tally


def held_out_robot(app, config, truth, live, points, windows, new, rows, table):
    """{model: [right, rows]} on the robot's own rounds: for each day with new windows a candidate is fitted
    without that day's windows and both models are replayed over them."""
    total = {"live": [0, 0], "candidate": [0, 0]}
    days = collections.defaultdict(list)
    for window in new:
        days[local(window[0]).date()].append(window)
    for day in days.values():
        kept = [i for i, w in enumerate(windows) if w not in day]
        fold = fit([p for p in points if p["win"] in kept], [windows[i] for i in kept], table)
        if fold:
            scored = replay_robot(app, config, truth, {"live": live, "candidate": fold}, day, rows)
            for name, (right, n) in scored.items():
                total[name][0] += right
                total[name][1] += n
    return total


# ---------- the gate ----------

def table_line(label, rows, live, candidate):
    return f"{label:17}{rows:7d}{live:7.1f}{candidate:7.1f}{candidate - live:+7.1f}"


def compare(people, robot):
    """(table lines, problems): the live model against the candidate on every subject and on the robot rounds."""
    lines, problems = [], []
    for (person, kind), (right, rows) in sorted(people["live"].items()):
        if rows < MIN_ROWS:
            continue
        live, candidate = 100 * right / rows, 100 * people["candidate"][person, kind][0] / rows
        lines.append(table_line(f"{person} {kind}", rows, live, candidate))
        if live - candidate > MAX_DROP:
            problems.append(f"{person} {kind} {live - candidate:.1f} points worse than live")
    if not lines:
        problems.append(f"no subject has {MIN_ROWS} labelled rows")
    (live, rows), (candidate, _) = robot["live"], robot["candidate"]
    if not rows:
        problems.append("no held-out robot rows")
    else:
        lines.append(table_line("held-out robot", rows, 100 * live / rows, 100 * candidate / rows))
        if candidate < live:
            problems.append(f"held-out robot rounds {100 * (live - candidate) / rows:.1f} points worse than live")
    return lines, problems


# ---------- going live and telling ----------

def deploy(box, live, candidate):
    """Keeps the live file as <name>.<its date>.json (an earlier one stays) and puts the candidate in its place, as
    the trainer writes a model file. Returns the sha256 of what was written."""
    document = (json.dumps(candidate, indent=1, sort_keys=True) + "\n").encode()
    kept = f"{MODEL.removesuffix('.json')}.{live['trained_at'][:10]}.json"
    digest = hashlib.sha256(document).hexdigest()
    box.run("sudo -n sh -c " + shlex.quote(SWAP) + " sh " + " ".join(shlex.quote(x) for x in (MODEL, kept, digest)),
            stdin=document)
    return digest


def box_time(box):
    """The box's clock as its AppDaemon log writes a time: Copenhagen, to the microsecond."""
    return box.run("TZ=Europe/Copenhagen date '+%Y-%m-%d %H:%M:%S.%6N'").decode().strip()


def loaded(box, date, since):
    """Whether AppDaemon logs 'model of <date> loaded' at or after `since` (a box_time) within CONFIRM_S seconds."""
    deadline = time.monotonic() + CONFIRM_S
    while True:
        if any(line[:26] >= since for line in box.grep(f"BleLocator: model of {date} loaded", AD_LOG)):
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(5)


def notify(box, message):
    """One push to the phone the notifier sends its own messages to; the token never leaves the box."""
    box.python(PUSH, {"notifier": NOTIFIER, "container": TOKEN_CONTAINER, "url": HA_URL, "message": message})


# ---------- one run ----------

def short(iso):
    """'04.12' for an ISO date or time."""
    return f"{iso[8:10]}.{iso[5:7]}"


def retrain(box, live, now):
    """(candidate or None, message, whether the message is for Mikkel). Prints the comparison."""
    config = yaml.safe_load(box.read(f"{PRESENCE}/ble_locator.yaml"))["BleLocator"]
    windows = trained_windows(live)
    new = [w for w in closed_windows(box.grep('"event"', POSITIONS)) if w[0] >= windows[-1][1]]
    if not new:
        fresh = max(trainer.ts(live["trained_at"]), trainer.ts(live.get("checked_at") or live["trained_at"]))
        valid_to = dt.datetime.fromtimestamp(fresh + config.get("max_model_age_days", 14) * DAY_S, dt.timezone.utc)
        return (None, f"no robot window since the model of {short(live['trained_at'])}, valid to {valid_to:%d.%m}",
                now - fresh >= TELL_AFTER_DAYS * DAY_S)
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
        candidate = fit(points, windows, table)
        if not candidate:
            raise ValueError("no room has enough settled samples")
        log = work / "readings.jsonl"
        box.readings(start, log)
        truth, app = Truth(db, start, now), load_app(work / "app")
        people, rows = replay_people(app, config, {"live": live, "candidate": candidate}, truth, start, now, new, log)
        robot = held_out_robot(app, config, truth, live, points, windows, new, rows, table)
        db.close()
    lines, problems = compare(people, robot)
    over_nearest = gain(points, table)
    lines.append(f"{'beats nearest':17}{over_nearest:+28.1f}")
    if over_nearest < trainer.MIN_GAIN:
        problems.append(f"beats the nearest scanner by {over_nearest:.1f} points, needs {trainer.MIN_GAIN:.0f}")
    print(f"{'subject':17}{'rows':>7}{'live':>7}{'new':>7}{'change':>7}")
    print("\n".join(lines))
    if not problems:
        return candidate, "", False
    kept = f"kept the model of {short(live['trained_at'])}: " + "; ".join(problems[:2])
    if (over_nearest >= trainer.MIN_GAIN and robot["live"][1]
            and any(rows >= MIN_ROWS for _, rows in people["live"].values())):
        checked = trainer.iso(now)
        return dict(live, checked_at=checked), f"{kept}; it beats a fresh fit, so it counts as checked on {short(checked)}", False
    return None, kept, True


def main(argv=None):
    parser = argparse.ArgumentParser(description="Retrain the BleLocator model and put it live if it is no worse.")
    parser.add_argument("--dry-run", action="store_true", help="print the comparison; change and send nothing")
    parser.add_argument("--model", default=MODEL,
                        help="the model file on the box to retrain; with --dry-run an older copy")
    args = parser.parse_args(argv)
    if args.model != MODEL and not args.dry_run:
        parser.error("--model goes with --dry-run")
    box, now, status = Box(), time.time(), 0
    try:
        live = json.loads(box.read(args.model))
        candidate, message, tell = retrain(box, live, now)
        if candidate:
            old, new = short(live["trained_at"]), short(candidate["trained_at"])
            renewed = candidate["trained_at"] == live["trained_at"]
            if not renewed:
                message = f"the model of {new} would replace the one of {old}"
            if not args.dry_run:
                since = box_time(box)
                digest = deploy(box, live, candidate)
                print(f"wrote {MODEL}, sha256 {digest}")
                loaded_ok = loaded(box, candidate["trained_at"][:10], since)
                if not loaded_ok:
                    message = f"the model of {new} is written but AppDaemon has not logged it loaded"
                elif not renewed:
                    message = f"the model of {new} replaces the one of {old}"
                tell, status = not loaded_ok, int(not loaded_ok)
    except Exception as error:
        message, tell, status = f"could not run: {error!r}", True, 1
    print(message)
    if tell:
        if args.dry_run:
            print("a real run pushes that line to Mikkel")
        else:
            try:
                notify(box, f"Weekly retrain: {message}")
            except Exception as error:
                print(f"could not push it: {error!r}")
                status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
