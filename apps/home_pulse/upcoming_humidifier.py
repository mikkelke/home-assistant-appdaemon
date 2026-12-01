"""The bedroom humidifier's refill and cleaning rows for sensor.house_upcoming. Pure.

BedroomHumidifier handles the empty tank push. Cleaning stays in the timeline.
"""

import json
from calendar import monthrange
from datetime import date, datetime, timedelta
from pathlib import Path

from upcoming_core import make_row, utc_iso
from upcoming_guides import GUIDES
from upcoming_maint import DUE_TIME, HOUSE_TZ, ddmm, house_date, parse_iso

ROW_ID = "maint:humidifier:water"
TANK = "humidifier:tank"
MONTHLY = "humidifier:monthly"
TASKS = {TANK: "Rinse the humidifier tank", MONTHLY: "Clean the humidifier"}
RECENT_USE = timedelta(hours=24)
LOG_TAIL_BYTES = 16 * 1024
DEFAULT_LOG = Path(__file__).resolve().parent.parent / "climate" / "bedroom_humidifier_log.jsonl"


def parse(args):
    """The humidifier_* keys of the app's arguments: {"entity", "area"}, or None when humidifier_water is unset."""
    cfg = args if isinstance(args, dict) else {}
    entity = cfg.get("humidifier_water")
    if not entity:
        return None
    area = cfg.get("humidifier_area")
    if not str(entity).startswith("sensor.") or not isinstance(area, str) or not area:
        raise ValueError("humidifier: humidifier_water must be a sensor and humidifier_area an area id")
    return {"entity": str(entity), "area": area}


def rows(cfg, level):
    """The SwitchBot app can still report normal water at the BLE low level."""
    if cfg is None or level != "empty":
        return []
    return [make_row(ROW_ID, "maint", "Refill the humidifier", "Tank empty, it cannot run",
                     icon="mdi:water", area=cfg["area"], audience="admin")]


def parse_maintenance(args, refill):
    start = args.get("humidifier_maintenance_from")
    activity = args.get("humidifier_activity")
    if start is None:
        return None
    if refill is None or not isinstance(activity, str) or not activity.startswith("sensor."):
        raise ValueError("humidifier maintenance requires a refill configuration and an activity sensor")
    return {"start": date.fromisoformat(str(start)), "activity": activity, "area": refill["area"],
            "log": Path(args.get("humidifier_log_file") or DEFAULT_LOG)}


def seed(anchors, cfg, now):
    """Keep the original in-service date so enabling the cards does not postpone the first clean."""
    start = cfg["start"]
    if house_date(now) < start or TASKS.keys() <= anchors.keys():
        return anchors
    first = {"at": utc_iso(datetime.combine(start, DUE_TIME, HOUSE_TZ)), "seed": True}
    return {**dict.fromkeys(TASKS, first), **anchors}


def observe(last, state, now):
    """Record actual humidification (including manual use) while the device is active."""
    if state in ("humidifying", "manual"):
        return now.replace(second=0, microsecond=0)
    return last


def recent_logged_use(path, now):
    """Find a recent humidification stop in the existing run log on startup."""
    try:
        with path.open("rb") as stream:
            offset = max(0, stream.seek(0, 2) - LOG_TAIL_BYTES)
            stream.seek(offset)
            lines = stream.read(LOG_TAIL_BYTES).splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("kind") != "humidify":
            continue
        stop = parse_iso(record.get("stop"))
        if stop is not None and timedelta(0) <= now - stop <= RECENT_USE:
            return stop
    return None


def _next_month(day):
    year, month = divmod(day.year * 12 + day.month, 12)
    month += 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def cleaning_rows(cfg, anchors, last_used, now):
    today = house_date(now)
    recent = last_used is not None and timedelta(0) <= now - last_used <= RECENT_USE
    found = []
    for key, title in TASKS.items():
        anchor = anchors.get(key) or {}
        when = parse_iso(anchor.get("at"))
        if when is None:
            continue
        last = house_date(when)
        if key == TANK:
            if not recent or today <= last or (not anchor.get("seed") and last_used <= when):
                continue
            at, detail, interval, icon = None, "Due today", "Daily while in use", "mdi:water"
        else:
            due = _next_month(last)
            detail = "Due today" if today == due else f"{'Due since' if today > due else 'Due'} {ddmm(due, now)}"
            at = datetime.combine(due, DUE_TIME, HOUSE_TZ) if today < due else None
            interval, icon = "Monthly", "mdi:air-humidifier"
        last_line = f"{'Counting from' if anchor.get('seed') else 'Last cleaned'} {ddmm(when, now)}"
        guide = GUIDES[key]
        found.append(make_row(f"maint:{key}", "maint", title, detail, at=at, icon=icon, area=cfg["area"],
                              audience="admin", tap_done=True, info=[interval, last_line],
                              steps=guide.steps, warn=guide.warn))
    return found
