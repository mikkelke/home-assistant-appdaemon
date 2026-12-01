"""The bedroom humidifier's refill and cleaning rows for sensor.house_upcoming. Pure.

BedroomHumidifier handles the empty tank push. Cleaning stays in the timeline.
"""

from calendar import monthrange
from datetime import date, datetime

from upcoming_core import make_row, utc_iso
from upcoming_guides import GUIDES
from upcoming_maint import DUE_TIME, HOUSE_TZ, ddmm, house_date, parse_iso

WATER = "humidifier:water"
ROW_ID = f"maint:{WATER}"
MONTHLY = "humidifier:monthly"
MONTHLY_ROW = f"maint:{MONTHLY}"
MONTHLY_TITLE = "Clean the humidifier"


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
    guide = GUIDES[WATER]
    return [make_row(ROW_ID, "maint", "Refill the humidifier", "Tank empty. Rinse before refilling.",
                     icon="mdi:water", area=cfg["area"], audience="admin", steps=guide.steps, warn=guide.warn)]


def parse_maintenance(args, refill):
    start = args.get("humidifier_maintenance_from")
    if start is None:
        return None
    if refill is None:
        raise ValueError("humidifier maintenance requires a refill configuration")
    return {"start": date.fromisoformat(str(start)), "area": refill["area"]}


def seed(anchors, cfg, now):
    """Keep the original in-service date so enabling the row does not postpone the first clean."""
    start = cfg["start"]
    if house_date(now) < start or MONTHLY in anchors:
        return anchors
    first = {"at": utc_iso(datetime.combine(start, DUE_TIME, HOUSE_TZ)), "seed": True}
    return {**anchors, MONTHLY: first}


def _next_month(day):
    year, month = divmod(day.year * 12 + day.month, 12)
    month += 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def cleaning_row(cfg, anchor, now):
    when = parse_iso((anchor or {}).get("at"))
    if when is None:
        return None
    today = house_date(now)
    due = _next_month(house_date(when))
    detail = "Due today" if today == due else f"{'Due since' if today > due else 'Due'} {ddmm(due, now)}"
    at = datetime.combine(due, DUE_TIME, HOUSE_TZ) if today < due else None
    last_line = f"{'Counting from' if anchor.get('seed') else 'Last cleaned'} {ddmm(when, now)}"
    guide = GUIDES[MONTHLY]
    return make_row(MONTHLY_ROW, "maint", MONTHLY_TITLE, detail, at=at, icon="mdi:air-humidifier",
                    area=cfg["area"], audience="admin", tap_done=True, info=["Monthly", last_line],
                    steps=guide.steps, warn=guide.warn)
