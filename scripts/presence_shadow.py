"""Read-only door passage replay. Run on the HA host with python3 - --hours 720."""

import argparse
import json
import sqlite3
import time
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime
from statistics import median

RESIDENTS = ("Mikkel", "Kristine", "Claudia")
DOOR = "binary_sensor.apartment_door_open"
VISITOR = "sensor.untracked_visitor"
WINDOW = 900
LEAD = 120
UNKNOWN = (None, "unknown", "unavailable")


def at(rows, t):
    i = bisect_right(rows, t, key=lambda row: row[0])
    return rows[i - 1][1] if i else None


def series(db, entity, start, end):
    rows = db.execute("""
        SELECT last_updated_ts, state FROM states
        WHERE metadata_id = (SELECT metadata_id FROM states_meta WHERE entity_id=?)
          AND last_updated_ts BETWEEN ? AND ? AND last_changed_ts IS NULL
        ORDER BY last_updated_ts, state_id
    """, (entity, start, end))
    return list(rows)


def history(db, entity, start, end):
    prev = db.execute("""
        SELECT last_updated_ts, state FROM states
        WHERE metadata_id = (SELECT metadata_id FROM states_meta WHERE entity_id=?)
          AND last_updated_ts < ? ORDER BY last_updated_ts DESC LIMIT 1
    """, (entity, start)).fetchone()
    return ([prev] if prev else []) + series(db, entity, start, end)


def decisions(db, start, end):
    result = []
    for received, data in db.execute("""
        SELECT last_updated_ts, shared_attrs FROM states JOIN state_attributes USING(attributes_id)
        WHERE metadata_id = (SELECT metadata_id FROM states_meta WHERE entity_id='sensor.door_entry')
          AND last_updated_ts BETWEEN ? AND ? ORDER BY last_updated_ts
    """, (start, end)):
        attrs = json.loads(data)
        if attrs.get("door_opened_at"):
            opened = datetime.fromisoformat(attrs["door_opened_at"]).timestamp()
            if 0 <= received - opened <= 90:
                result.append((opened, received, attrs))
    return result


def candidates(door, labels, start):
    times = [t for t, state in door if state == "on"]
    linked = defaultdict(list)
    for stamp, received, attrs in labels:
        # AppDaemon timestamps its callback to whole seconds. Recorder timestamps the contact.
        nearby = [t for t in times if stamp - 2 <= t < stamp + 1 and t <= received]
        if len(nearby) == 1:
            linked[nearby[0]].append((received, attrs))
    for i, (opened, state) in enumerate(door):
        if opened < start or state != "on":
            continue
        close = door[i + 1] if i + 1 < len(door) else None
        closed = close[0] if close and close[1] == "off" else None
        matches = linked[opened] if i and door[i - 1][1] == "off" else []
        received, attrs = matches[0] if len(matches) == 1 else (None, {})
        people = [(name, direction) for direction in ("entered", "left")
                  for name in attrs.get(direction, []) if name in RESIDENTS]
        yield opened, closed, received, people


def classify(openings, phones, end):
    claims = defaultdict(list)
    matches = {}
    for opened, _, _, people in openings:
        for name, direction in people:
            before, after = ("not_home", "home") if direction == "entered" else ("home", "not_home")
            rows = phones[name]
            lo = opened - LEAD if direction == "entered" else opened
            edges = [t for (_, old), (t, new) in zip(rows, rows[1:])
                     if lo <= t <= opened + WINDOW and old == before and new == after]
            for t in edges:
                claims[name, t].append(opened)
            matches[name, opened, direction] = edges

    events = defaultdict(list)
    for opened, closed, received, people in openings:
        for name, direction in people:
            edges = matches[name, opened, direction]
            wifi = edges[0] if len(edges) == 1 else None
            reason = "confirmed"
            if closed is None or received is None or closed > opened + WINDOW:
                reason = "door"
            elif len(edges) > 1 or (wifi is not None and len(claims[name, wifi]) > 1):
                reason = "ambiguous"
            elif wifi is None:
                reason = "missing"
            elif any(min(opened, wifi) < t <= max(received, closed, wifi) and t != opened for t, *_ in openings):
                reason = "reopened"
            elif any(min(opened, wifi) < t <= max(received, closed, wifi) and t != wifi
                     for t, _ in phones[name]):
                reason = "unstable"
            if sum(person == name for person, _ in people) != 1:
                reason = "ambiguous"
                if any(e["opened"] == opened for e in events[name]):
                    continue
            confirmed = max(received, closed, wifi) if reason == "confirmed" else None
            status = "confirmed" if confirmed else "uncertain"
            if reason == "missing" and end < opened + WINDOW:
                status, confirmed = "pending", None
            events[name].append(dict(opened=opened, closed=closed, wifi=wifi, confirmed=confirmed,
                                     direction=direction, status=status, reason=reason))
    return events


def add_gaps(events, openings, phones, door, start):
    """Stop carrying an inference through an unexplained opening or a lost source."""
    gaps = {t for t, _, _, people in openings if not people}
    gaps.update(t for t, state in door if state in UNKNOWN)
    gaps.update(t for (_, prev), (t, state) in zip(door, door[1:]) if prev == state == "off")
    for name in RESIDENTS:
        rows = events[name]
        used = {e["wifi"] for e in rows if e["status"] == "confirmed"}
        barriers = gaps | {t for t, _ in phones[name] if t >= start and t not in used}
        for t in barriers:
            rows.append(dict(opened=t, closed=None, wifi=None, confirmed=None,
                             direction="unknown", status="uncertain"))
        rows.sort(key=lambda e: (e["opened"], e["direction"] == "unknown"))


def occupants(t, events, visitor, door):
    """Retrospective candidates only. An unknown person remains a possible actor."""
    result = dict.fromkeys(RESIDENTS, "unknown")
    if at(door, t) == "off":
        for name in RESIDENTS:
            past = [e for e in events[name] if e["opened"] <= t]
            if past and past[-1]["status"] == "confirmed" and t >= past[-1]["closed"]:
                result[name] = "inside" if past[-1]["direction"] == "entered" else "outside"
    return result, at(visitor, t) != "none"


def replay(db, start, end, as_of=None):
    begin = start - 86400
    door = history(db, DOOR, begin, end)
    visitor = history(db, VISITOR, begin, end)
    phones = {p: history(db, "person." + p.lower(), begin - LEAD, end) for p in RESIDENTS}
    openings = list(candidates(door, decisions(db, begin, end), begin))
    events = classify(openings, phones, end)
    add_gaps(events, openings, phones, door, begin)
    counts, lags = Counter(), []
    timeline = {}
    unknown_seconds = 0
    for name in RESIDENTS:
        timeline[name] = []
        seed = next((e for e in reversed(events[name]) if e["opened"] < start), None)
        last, known = start, False
        for e in events[name]:
            if e["opened"] < start and e is not seed:
                continue
            if not known:
                unknown_seconds += max(0, e["opened"] - last)
            last, known = max(start, e["opened"]), e["status"] == "confirmed"
            row = {k + "At": round(e[k] * 1000) if e[k] is not None else None
                   for k in ("opened", "closed", "wifi", "confirmed")}
            timeline[name].append(dict(row, status=e["status"], direction=e["direction"]))
            if e is seed or e["direction"] == "unknown":
                continue
            label = e["direction"] + "_" + (e["status"] if e["status"] != "uncertain" else e["reason"])
            counts[label] += 1
            if e["direction"] == "entered":
                rooms = series(db, "sensor." + name.lower() + "_ble_room", e["opened"] - 45, e["opened"])
                if any(s not in (*UNKNOWN, "Landing", "not_home") for _, s in rooms):
                    counts["indoor_room_change_45s_before_entry"] += 1
            if e["status"] == "confirmed":
                lag = e["wifi"] - e["opened"]
                if e["direction"] == "left":
                    lags.append(lag)
                elif lag < 0:
                    counts["early_wifi"] += 1
        if not known:
            unknown_seconds += end - last
    for t, _, _, people in openings:
        if t >= start:
            counts["openings"] += 1
            if not people:
                counts["unnamed"] += 1
    query = end if as_of is None else as_of
    if not start <= query <= end:
        raise ValueError("Lookup outside replay interval")
    state, visitor_possible = occupants(query, events, visitor, door)
    counts["unknown_at_lookup"] = sum(s == "unknown" for s in state.values())
    return dict(start=start, end=end, counts=counts, doorHistoryFrom=door[0][0] if door else None,
                unknownTimelinePercent=round(100 * unknown_seconds / ((end - start) * len(RESIDENTS)), 2),
                medianWifiDisconnectLagSeconds=median(lags) if lags else None,
                lookupAt=round(query * 1000), occupants=state, visitorPossible=visitor_possible, timeline=timeline)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, choices=range(1, 745), metavar="N", default=24)
    parser.add_argument("--details", action="store_true")
    parser.add_argument("--at", type=datetime.fromisoformat, help="Event time with UTC offset, requires --details")
    args = parser.parse_args()
    if args.at and (args.at.tzinfo is None or not args.details):
        parser.error("--at requires a timezone and --details")
    now = time.time()
    with sqlite3.connect("file:/data/homeassistant/home-assistant_v2.db?mode=ro", uri=True) as conn:
        conn.execute("BEGIN")
        result = replay(conn, now - args.hours * 3600, now, args.at.timestamp() if args.at else None)
    if not result["counts"]["openings"] and args.hours >= 24:
        raise SystemExit("No door openings found. Check Recorder coverage.")
    if not args.details:
        for key in ("timeline", "occupants", "visitorPossible"):
            del result[key]
    print(json.dumps(result, sort_keys=True))
