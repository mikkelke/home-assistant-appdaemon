"""Retrains the BleLocator room model every week and puts it live only if it is no worse than the live one.
Run it as root on the rooftop box: it reads the recorder, the readings log and the position log there and
writes the model file the app reads. `--dry-run` prints the comparison and changes and sends nothing.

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
waits for the AppDaemon log to say 'model of <date> loaded'. A fail, or a run that cannot finish, leaves the
live file and sends Mikkel one line of facts through the notifier's own phone.

Run on the box:
  sudo python3 ble_locator_retrain.py [--dry-run] [--model PATH]
"""

import argparse
import bisect
import collections
import datetime as dt
import json
import shutil
import sqlite3
import subprocess
import sys
import time
import types
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

import ble_locator_train as trainer

APPS = Path("/data/appdaemon/apps")
PRESENCE = APPS / "presence"
MODEL = PRESENCE / "ble_locator_model.json"
READINGS = PRESENCE / "ble_locator_readings.jsonl"
POSITIONS = PRESENCE / "beacon_position_log.jsonl"
NOTIFIER = APPS / "notify/mobile_notifier.yaml"
AD_LOG = Path("/data/appdaemon/logs/appdaemon.log")
HA_URL = "http://127.0.0.1:8123"
TOKEN_CONTAINER = "ha-mcp"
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


# ---------- windows and the candidate ----------

def closed_windows(path):
    """(start, end) of each window the position log opened and closed, oldest first."""
    windows, start = [], None
    with open(path, "rb") as f:
        for line in f:
            if b'"event"' in line:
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


def replay_people(app, config, docs, truth, start, end, robot_windows):
    """({model: {(person, kind): [right, rows]}}, the beacon's rows inside robot_windows) of the models over
    the readings log from start to end."""
    replays = {name: Replay(app, doc, config) for name, doc in docs.items()}
    tally = {name: collections.defaultdict(lambda: [0, 0]) for name in docs}
    robot_rows = []
    for row in readings(READINGS, start, end):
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

def deploy(path, live, candidate):
    """Keeps the live file as <name>.<its date>.json (an existing one stays) and writes the candidate over it."""
    kept = path.with_name(f"{path.stem}.{live['trained_at'][:10]}{path.suffix}")
    if not kept.exists():
        shutil.copy2(path, kept)
    trainer.write_model(str(path), candidate)


def loaded(date, since):
    """Whether AppDaemon logs 'model of <date> loaded' within CONFIRM_S seconds, a log line at or after `since`."""
    stamp = since.astimezone(CPH).replace(tzinfo=None).isoformat(sep=" ")[:26]
    deadline = time.monotonic() + CONFIRM_S
    while True:
        for line in AD_LOG.read_text(errors="replace").splitlines():
            if f"BleLocator: model of {date} loaded" in line and line[:26] >= stamp:
                return True
        if time.monotonic() > deadline:
            return False
        time.sleep(5)


def notify(message):
    """One push to the phone the notifier sends its own messages to."""
    service = yaml.safe_load(NOTIFIER.read_text())["MobileNotifier"]["user_notification_service"]
    token = subprocess.run(["docker", "exec", TOKEN_CONTAINER, "printenv", "HOMEASSISTANT_TOKEN"],
                           capture_output=True, text=True, check=True).stdout.strip()
    request = urllib.request.Request(
        f"{HA_URL}/api/services/{service.replace('.', '/', 1)}", method="POST",
        data=json.dumps({"title": "BleLocator", "message": message}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    urllib.request.urlopen(request, timeout=30).close()


# ---------- one run ----------

def short(iso):
    """'04.12' for an ISO date or time."""
    return f"{iso[8:10]}.{iso[5:7]}"


def retrain(live, now):
    """(candidate or None, message, whether the message is for Mikkel). Prints the comparison."""
    config = yaml.safe_load((PRESENCE / "ble_locator.yaml").read_text())["BleLocator"]
    windows = trained_windows(live)
    new = [w for w in closed_windows(POSITIONS) if w[0] >= windows[-1][1]]
    if not new:
        trained = trainer.ts(live["trained_at"])
        valid_to = dt.datetime.fromtimestamp(trained + config.get("max_model_age_days", 14) * DAY_S, dt.timezone.utc)
        return (None, f"no robot window since the model of {short(live['trained_at'])}, valid to {valid_to:%d.%m}",
                now - trained >= TELL_AFTER_DAYS * DAY_S)
    windows += new
    db = sqlite3.connect(f"file:{trainer.DATABASE}?mode=ro", uri=True)
    table = trainer.read_scanners()[1]
    points = trainer.read_points(db, table, windows)
    candidate = fit(points, windows, table)
    if not candidate:
        raise ValueError("no room has enough settled samples")
    start = min(now - LOOKBACK_DAYS * DAY_S, new[0][0] - LEAD_S)
    truth, app = Truth(db, start, now), load_app(PRESENCE)
    people, rows = replay_people(app, config, {"live": live, "candidate": candidate}, truth, start, now, new)
    robot = held_out_robot(app, config, truth, live, points, windows, new, rows, table)
    lines, problems = compare(people, robot)
    over_nearest = gain(points, table)
    lines.append(f"{'beats nearest':17}{over_nearest:+28.1f}")
    if over_nearest < trainer.MIN_GAIN:
        problems.append(f"beats the nearest scanner by {over_nearest:.1f} points, needs {trainer.MIN_GAIN:.0f}")
    print(f"{'subject':17}{'rows':>7}{'live':>7}{'new':>7}{'change':>7}")
    print("\n".join(lines))
    if problems:
        return None, f"kept the model of {short(live['trained_at'])}: " + "; ".join(problems[:2]), True
    return candidate, "", False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Retrain the BleLocator model and put it live if it is no worse.")
    parser.add_argument("--dry-run", action="store_true", help="print the comparison; change and send nothing")
    parser.add_argument("--model", default=str(MODEL), help="the model file to retrain; with --dry-run an older copy")
    args = parser.parse_args(argv)
    if args.model != str(MODEL) and not args.dry_run:
        parser.error("--model goes with --dry-run")
    path, now, status = Path(args.model), time.time(), 0
    try:
        live = json.loads(path.read_text())
        candidate, message, tell = retrain(live, now)
        if candidate:
            old, new = short(live["trained_at"]), short(candidate["trained_at"])
            message = f"the model of {new} would replace the one of {old}"
            if not args.dry_run:
                since = dt.datetime.now(dt.timezone.utc)
                deploy(path, live, candidate)
                loaded_ok = loaded(candidate["trained_at"][:10], since)
                message = (f"the model of {new} replaces the one of {old}" if loaded_ok
                           else f"the model of {new} is written but AppDaemon has not logged it loaded")
                tell, status = not loaded_ok, int(not loaded_ok)
    except Exception as error:
        message, tell, status = f"could not run: {error!r}", True, 1
    print(message)
    if tell:
        if args.dry_run:
            print("a real run pushes that line to Mikkel")
        else:
            notify(f"Weekly retrain: {message}")
    return status


if __name__ == "__main__":
    sys.exit(main())
