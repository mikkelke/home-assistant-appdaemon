"""Personal toothbrush head changes. The private state file carries the completed dates, oldest first."""

import calendar
import json
import re
from datetime import date, datetime

from upcoming_core import ITEMS_MAX, make_row
from upcoming_maint import DUE_TIME, HOUSE_TZ, house_date

ROW_ID = "maint:toothbrush:head"
TITLE = "Replace toothbrush head"


def load(path):
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return [], False
    changes = [date.fromisoformat(value) for value in data["changes"]]
    if changes != sorted(set(changes)):
        raise ValueError("replacement dates must be unique and chronological")
    return changes, data.get("can_undo") is True


def save(path, changes, can_undo):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"changes": [day.isoformat() for day in changes], "can_undo": can_undo}))
    temp.replace(path)


def user_id(attributes):
    owner = (attributes or {}).get("user_id")
    return owner if isinstance(owner, str) and re.fullmatch(r"[a-f0-9]{32}", owner) else None


def due_day(last):
    year, index = divmod(last.year * 12 + last.month - 1 + 3, 12)
    month = index + 1
    return date(year, month, min(last.day, calendar.monthrange(year, month)[1]))


def row(changes, owner, area, now):
    if not owner:
        return None
    today = house_date(now)
    at, detail, info, items = None, "Record the first replacement", [], []
    if changes:
        last = changes[-1]
        due = due_day(last)
        if due > today:
            at = datetime.combine(due, DUE_TIME, HOUSE_TZ)
        detail = f"Last changed {last:%d.%m.%Y}, next {due:%d.%m.%Y}"
        info = [f"Day {(today - last).days + 1} with this head", "Replace every three months."]
        items = [f"Changed {day:%d.%m.%Y}" for day in reversed(changes[-ITEMS_MAX:])]
    return make_row(ROW_ID, "maint", TITLE, detail, at=at, area=area, icon="mdi:toothbrush-electric",
                    audience="user", audience_user_id=owner, tap_done=True, info=info, items=items)
