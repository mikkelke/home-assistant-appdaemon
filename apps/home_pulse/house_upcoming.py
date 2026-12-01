"""HouseUpcoming - what is coming up in the house that only the server can know, for the dashboard's
Now timeline: maintenance (the Rober2 parts, the appliances' run-based tasks, the drum clean and the
hygiene run at their cheapest start, batteries by their replace-by day and
offline devices, houseplants that need water, one-off tasks and the bedroom humidifier's refill and cleaning
(upcoming_humidifier); admin only),
rain, forecast or falling, while a terrace door is open (exploratory), and ice in the terrace ice bath.

Publishes sensor.house_upcoming (shape in upcoming_core.py) plus one maintenance push a day, built
from the same conditions the rows show. With push_person set the push goes at push_time only while
that person is home; otherwise their next arrival before push_until sends what has not been pushed.
Stick vacuum faults push once per episode as soon as their source allows it, using the daily
digest's bookkeeping. The lease in `expires` is renewed every TICK_S
even when nothing changed, so the dashboard drops the rows within upcoming_core.LEASE once this app stops.

State acquisition: one snapshot of every source at initialize, then listen_state(attribute="all"),
so attribute-only changes (departures, last_drum_clean) count. A value from a callback is never
replaced by a later read, because AppDaemon 4.5.13's state store can lag behind HA; the daily
history job refreshes battery readings from the recorder when it holds a newer one. HA restarts
re-run initialize, and plugin_started republishes.

The appliance tasks (upcoming_runs) count finished runs in the monitors' feedback files
(<appliance>_feedback.json next to the appliances' modules, and the coffee app's coffee_feedback.json
next to its own, read again whenever one changes, so a tick picks up a run that has finished). The
tapped ones are closed by the house_upcoming_done event the dashboard fires for an admin, with
{"row": <row id>}, and reopened by house_upcoming_undo; both reach the rows at once, and each is
appended to house_upcoming_done_log.jsonl, which keeps every Done
for working out the real interval of a task (the dryer's plinth filter is a log until it is known).
The houseplants without a moisture sensor, the humidifier cleaning and one-off tasks are tapped
calendar tasks, with their anchors in the same state. The humidifier's daily tank rinse appears while
humidification has been observed in the last 24 hours. On startup the existing run log also supplies
recent finished runs. Neither humidifier cleaning task sends a push.
The toothbrush task keeps replacement dates in toothbrush_head_state.json. Only its linked HA
account sees it on the dashboard and can mark it done or undo; its history stays on its own row.

The daily history job also turns each device's recorder history into battery facts and a
replace-by day, with the median lifetime of every device of the same model as the last resort, and
Rober2's recent cleaning rate from its cumulative cleaning time, which dates each part's row before
it is due.

Each houseplant that needs water has a row of its own, maint:plant:<slug> (upcoming_plants), which carries
the key of the plant's picture as `photo`; a plant watered by the calendar has it, dated, from the day
before it is due. A Done on a plant without a sensor, and a rise of its soil moisture for one with a
sensor, are told to the house events feed as `house_events_report` events.

Yale keypad unlocks by residents still registered away 15 minutes later add quiet admin notes
(upcoming_yale), closed with Done. Notes and Done survive reload; pending checks are dropped. These
notes have no push key and never enter the maintenance digest.

The ice bath's thermometer, the outdoor air and the person who uses the bath (the ice_* keys of
house_upcoming.yaml) are sources like the rest. Water that has sat at about 0 C long enough for an ice skin to
be likely gives a row in the rooftop area (upcoming_ice), thin ice until the air's freezing degree-hours since
the cold began make it thick. Thick ice also gives one push per freeze-up through MobileNotifier's ice_bath
category, whose audience says who gets it, while that person is home between ice_push_from and ice_push_until.

Latches, push keys, battery facts, the cleaning rate, the tapped tasks' anchors and the ice bath's cold spell,
its freezing degree-hours and whether it has been told persist in house_upcoming_state.json next to this module;
rain forecast fixtures go to house_upcoming_rain_fixtures.jsonl.
"""

import asyncio
import hashlib
import json
import os
import time as monotonic_time
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import appdaemon.plugins.hass.hassapi as hass  # type: ignore

import climate_model as cm  # apps/climate - AppDaemon puts every app dir on sys.path
import run_ledger  # apps/appliances
import upcoming_battery_age as age
import upcoming_core as core
import upcoming_drum as drum
import upcoming_humidifier as humid
import upcoming_ice as ice
import upcoming_maint as maint
import upcoming_once as once
import upcoming_plants as plants
import upcoming_rain as rain
import upcoming_runs as runs
import upcoming_toothbrush as toothbrush
import upcoming_yale as yale

TICK_S = 300
HISTORY_DELAY_S = 45
STATE_WRITE_MIN_S = 60
FORECAST_TIMEOUT_S = 12
FETCH_STUCK = timedelta(minutes=5)
ICE_RETRY = timedelta(minutes=10)
STATE_VERSION = 1


def _clock(value, default):
    return time.fromisoformat(str(value or default))


class HouseUpcoming(hass.Hass):
    def initialize(self):
        a = self.args
        here = Path(__file__).resolve().parent
        self.entity = a.get("entity", "sensor.house_upcoming")
        self.state_file = Path(a.get("state_file") or here / "house_upcoming_state.json")
        self.fixture_file = Path(a.get("fixture_file") or here / "house_upcoming_rain_fixtures.jsonl")
        self.push_target = a.get("push_target", "mikkel")
        self.push_link = a.get("push_link", "/dashboard-rooftop/home#now")
        self.push_person = a.get("push_person")
        self.push_time = _clock(a.get("push_time"), "09:00:00")
        self.push_until = _clock(a.get("push_until"), "21:00:00")
        start = datetime.fromisoformat(str(a.get("history_start", "2025-01-26")))
        self.history_start = start if start.tzinfo else start.replace(tzinfo=timezone.utc)

        rober2 = a.get("rober2") or {}
        self.rober2_entities = {
            part: f"{rober2.get('prefix', 'sensor.rober2_')}{part}{rober2.get('suffix', '_time_left')}"
            for part, _, _ in maint.ROBER2_PARTS
        }
        self.rober2_area = rober2.get("area", "kitchen")
        self.rober2_cleaning = rober2.get("cleaning_time", "sensor.rober2_total_cleaning_time")
        washer = a.get("washer") or {}
        self.washer_entity = washer.get("entity", "sensor.washer_state")
        self.washer_area = washer.get("area", "guest_bathroom")
        self.price_entity = washer.get("price_entity", "sensor.energi_data_service")
        self.profiles_entity = washer.get("profiles_entity", "sensor.appliance_run_profiles")
        self.drum_programmes = tuple(washer.get("drum_programmes") or ["drum_clean", "bomuld_90", "bomuld_60"])
        dishwasher = a.get("dishwasher") or {}
        dryer = a.get("dryer") or {}
        coffee = a.get("coffee") or {}
        stick = a.get("stick") or {}
        self.stick_entity = stick.get("entity", "sensor.stick_vacuum")
        self.run_areas = {"washer": self.washer_area, "dishwasher": dishwasher.get("area", "kitchen"),
                          "dryer": dryer.get("area", self.washer_area), "coffee": coffee.get("area", "kitchen"),
                          "stick": stick.get("area", "kitchen")}
        self.feedback_files = {
            name: Path(cfg.get("feedback_file") or here.parent / "appliances" / f"{name}_feedback.json")
            for name, cfg in (("washer", washer), ("dishwasher", dishwasher), ("dryer", dryer))
        }
        self.feedback_files["coffee"] = Path(coffee.get("feedback_file")
                                             or here.parent / "coffee" / "coffee_feedback.json")
        self.feedback_files["stick"] = Path(stick.get("feedback_file")
                                            or here.parent / "appliances" / "stick_vacuum_feedback.json")
        self.run_tasks = runs.configured(runs.interval_from(dryer.get("interval_runs")))
        self.done_log_file = Path(a.get("done_log_file") or here / "house_upcoming_done_log.jsonl")
        rn = a.get("rain") or {}
        self.weather_entity = rn.get("weather", "weather.forecast_home")
        self.rain_alert = rn.get("alert", "binary_sensor.weather_opening_alert_rooftop_rain")
        self.rain_doors = dict(rn.get("doors") or {})
        self.rain_home = rn.get("home", "zone.home")
        self.rain_ahead_home = timedelta(hours=float(rn.get("horizon_home_hours", 1)))
        self.rain_ahead_away = timedelta(hours=float(rn.get("horizon_away_hours", 3)))
        self.toothbrush_cfg = a.get("toothbrush")
        if self.toothbrush_cfg:
            self.toothbrush_file = self.state_file.with_name("toothbrush_head_state.json")
            try:
                self._head_changes, self._head_undo = toothbrush.load(self.toothbrush_file)
            except (OSError, ValueError, TypeError, KeyError) as error:
                self.log(f"Toothbrush history unavailable: {error}", level="WARNING")
                self.toothbrush_cfg = None
        self.ice_cfg = ice.parse(a)
        self.humid_cfg = humid.parse(a)
        self.humid_maintenance = humid.parse_maintenance(a, self.humid_cfg)
        self.inventory = maint.parse_inventory(a.get("batteries"))
        self.plants = plants.parse_plants(a.get("plants"))
        self.timed_plants = plants.parse_timed(a.get("plants"))
        self.once_tasks = once.parse_once(a.get("once"))
        yl = a.get("yale") or {}
        self.yale_lock = yl.get("lock", "lock.yale")
        self.yale_operator = yl.get("operator", "sensor.yale_operator")
        self.yale_operators = yale.operators(yl.get("operators"))

        self._notifier = self.get_app("MobileNotifier")

        saved = self._load_state()
        self._yale_notes = yale.restore(saved.get("yale"), self.yale_operators)
        self._yale_pending = {}
        self._yale_unlock = None
        self._yale_last_unlock = None
        self._yale_actor = None
        self._yale_seen = set()
        self._yale_started = self.get_now()
        self._rober2 = dict(saved.get("rober2") or {})
        rate = saved.get("rober2_rate")
        self._rober2_rate = rate if isinstance(rate, (int, float)) and rate > 0 else maint.ROBER2_RATE_DEFAULT
        self._batteries = dict(saved.get("batteries") or {})
        self._plant_latches = plants.valid_latches(saved.get("plants"), self.plants)
        self._rise = {}
        self._pushed = dict(saved.get("pushed") or {})
        self._facts = dict(saved.get("facts") or {})
        self._content = dict(saved.get("content") or {})
        self._anchors = runs.valid_anchors(
            saved.get("done"), self.run_tasks,
            [plants.anchor_key(plant) for plant in self.timed_plants.values()]
            + [once.anchor_key(task) for task in self.once_tasks.values()]
            + (list(humid.TASKS) if self.humid_maintenance else []))
        self._humid_last_used = maint.parse_iso(saved.get("humid_last_used"))
        if self.humid_maintenance:
            logged = humid.recent_logged_use(self.humid_maintenance["log"], self.get_now())
            if logged and (self._humid_last_used is None or logged > self._humid_last_used):
                self._humid_last_used = logged
        self._ice = ice.restore(saved.get("ice"))
        self._ice_retry_at = None
        self._ledger_files = {}
        self._state_text = None
        self._state_written_at = None
        self._cache = {}
        self._offline_at = {}
        self._conditions = []
        self._forecast = None
        self._last_fetch = None
        self._fetching = False
        self._handoff = {}

        for entity in self._sources():
            self._cache[entity] = self._read(entity)
            self.listen_state(self._on_source, entity, attribute="all")
        self._observe_ice(self._cache.get(self.ice_cfg["entity"]))
        self.listen_event(self._on_plugin_started, "plugin_started")
        self.listen_event(self._on_done, "house_upcoming_done")
        self.listen_event(self._on_undo, "house_upcoming_undo")
        self.run_every(self._on_tick, f"now+{TICK_S}", TICK_S)
        self.run_daily(self._on_push_time, self.push_time)
        self.run_daily(self._on_ice_hours, self.ice_cfg["push_from"])
        if self.push_person:
            self.listen_state(self._on_push_person_home, self.push_person, new="home")
        self.run_daily(self._history_job, _clock(a.get("history_time"), "03:40:00"))
        self.run_in(self._history_job, HISTORY_DELAY_S)

        self._check_inventory()
        self._evaluate(publish=True)
        self.log(f"HouseUpcoming initialized - {len(self.inventory['devices'])} battery devices, "
                 f"{len(self.plants)} plants, {len(self.timed_plants)} timed plants, "
                 f"{len(self.once_tasks)} one-off tasks, {len(self._sources())} sources, {self._row_count} rows")

    def terminate(self):
        self._save_state(force=True)

    # -- sources --------------------------------------------------------------

    def _sources(self):
        sources = list(self.rober2_entities.values())
        sources += [self.washer_entity, self.price_entity, self.profiles_entity, self.rain_alert, self.rain_home,
                    self.stick_entity, self.ice_cfg["entity"], self.ice_cfg["air"], self.ice_cfg["person"]]
        sources += list(self.rain_doors) + list(self.inventory["devices"]) + list(self.plants)
        if self.toothbrush_cfg:
            sources.append(self.toothbrush_cfg["person"])
        if self.humid_cfg:
            sources.append(self.humid_cfg["entity"])
        if self.humid_maintenance:
            sources.append(self.humid_maintenance["activity"])
        if self.yale_operators:
            sources += [self.yale_lock, self.yale_operator]
            sources += [item["person"] for item in self.yale_operators.values()]
        sources += [plant["conductivity"] for plant in self.plants.values() if plant["conductivity"]]
        return list(dict.fromkeys(sources))

    def _read(self, entity):
        try:
            full = self.get_state(entity, attribute="all")
        except Exception as e:
            self.log(f"Read of {entity} failed: {e!r}", level="WARNING")
            return None
        return full if isinstance(full, dict) else None

    def _state_of(self, entity):
        return (self._cache.get(entity) or {}).get("state")

    def _attributes(self, entity):
        return (self._cache.get(entity) or {}).get("attributes")

    def _check_inventory(self):
        try:
            sensors = self.get_state("sensor") or {}
        except Exception as e:
            self.log(f"Battery inventory check failed: {e!r}", level="WARNING")
            return
        batteries = [entity for entity, full in sensors.items()
                     if ((full or {}).get("attributes") or {}).get("device_class") == "battery"]
        unlisted = maint.unlisted_batteries(batteries, self.inventory)
        missing = sorted(entity for entity in self.inventory["devices"] if entity not in sensors)
        missing_plants = sorted(entity for entity in self.plants if entity not in sensors)
        missing_feed = sorted(plant["conductivity"] for plant in self.plants.values()
                              if plant["conductivity"] and plant["conductivity"] not in sensors)
        if unlisted:
            self.log(f"Battery sensors neither listed nor excluded: {', '.join(unlisted)}", level="WARNING")
        if missing:
            self.log(f"Listed battery sensors HA does not have: {', '.join(missing)}", level="WARNING")
        if missing_plants:
            self.log(f"Plant moisture sensors HA does not have: {', '.join(missing_plants)}", level="WARNING")
        if missing_feed:
            self.log(f"Plant conductivity sensors HA does not have: {', '.join(missing_feed)}", level="WARNING")
        if not unlisted and not missing:
            self.log(f"Battery inventory complete: {len(self.inventory['devices'])} listed, "
                     f"{len(self.inventory['excluded'])} excluded")

    # -- callbacks ------------------------------------------------------------

    def _on_source(self, entity, attribute, old, new, kwargs):
        self._cache[entity] = new if isinstance(new, dict) else None
        self._on_yale_source(entity, old, new)
        if entity == self.ice_cfg["entity"]:
            self._observe_ice(self._cache[entity])
        if entity in self.inventory["devices"] and isinstance(new, dict):
            was = maint.reading(old.get("state")) if isinstance(old, dict) else None
            if was is not None and maint.reading(new.get("state")) is None:
                self._offline_at[entity] = maint.parse_iso(new.get("last_changed")) or self.get_now()
        self._evaluate()

    # -- Yale keypad notes ----------------------------------------------------

    def _on_yale_source(self, entity, old, new):
        if not self.yale_operators:
            return
        now = self.get_now()
        people = {item["person"] for item in self.yale_operators.values()}
        if entity in people and not yale.known_away(self._state_of(entity)):
            if self._yale_unlock:
                self._yale_unlock["away"].discard(entity)
            for key, pending in list(self._yale_pending.items()):
                if pending["person"] == entity:
                    self.cancel_timer(pending["handle"])
                    del self._yale_pending[key]
        if entity == self.yale_lock:
            was = (old or {}).get("state") if isinstance(old, dict) else None
            state = (new or {}).get("state") if isinstance(new, dict) else None
            at = maint.parse_iso((new or {}).get("last_changed")) if isinstance(new, dict) else None
            if state != "unlocked":
                self._yale_unlock = None
            if was == "locked" and state == "unlocked" and at is not None:
                locked_at = maint.parse_iso(old.get("last_changed"))
                # A rapid lock/unlock can still be waiting for the LOCK's operator update.
                settled = locked_at is not None and at - locked_at > yale.ATTRIBUTION_WINDOW
                fresh = self._yale_started <= at <= now and now - at <= yale.ATTRIBUTION_WINDOW
                if settled and fresh and (self._yale_last_unlock is None or at > self._yale_last_unlock):
                    self._yale_last_unlock = at
                    self._yale_unlock = {"at": at, "away": {person for person in people
                                                          if yale.known_away(self._state_of(person))}}
        if entity == self.yale_operator:
            # A fresh picture/metadata update does not describe another keypad operation.
            before = ((old or {}).get("state"), ((old or {}).get("attributes") or {}).get("method"))
            after = ((new or {}).get("state"), ((new or {}).get("attributes") or {}).get("method"))
            if before == after:
                return
            self._yale_actor = None
            actor = yale.operator(new, self.yale_operators)
            at = maint.parse_iso((new or {}).get("last_updated")) if isinstance(new, dict) else None
            if actor and at is not None and self._yale_started <= at <= now:
                if now - at <= yale.ATTRIBUTION_WINDOW:
                    self._yale_actor = {"at": at, "person": actor["person"]}
        unlock, actor = self._yale_unlock, self._yale_actor
        if not unlock or not actor:
            return
        if not timedelta(0) <= actor["at"] - unlock["at"] <= yale.ATTRIBUTION_WINDOW:
            return
        self._yale_unlock = None
        person, at = actor["person"], unlock["at"]
        key = yale.row_id(person, at)
        if key in self._yale_seen or key in self._yale_notes:
            return
        self._yale_seen.add(key)
        if person not in unlock["away"] or not yale.known_away(self._state_of(person)):
            return
        delay = max(0, (at + yale.WAIT - now).total_seconds())
        handle = self.run_in(self._on_yale_check, delay, row=key)
        self._yale_pending[key] = {"person": person, "at": at.isoformat(), "handle": handle}

    def _on_yale_check(self, kwargs):
        key = kwargs["row"]
        pending = self._yale_pending.pop(key, None)
        if not pending or key in self._yale_notes or not yale.known_away(self._state_of(pending["person"])):
            return
        self._yale_notes[key] = {"person": pending["person"], "at": pending["at"]}
        self._save_state(force=True)
        self._evaluate(publish=True)

    def _on_plugin_started(self, event_name, data, kwargs):
        self._evaluate(publish=True)

    def _calendar_item(self, row):
        """(anchor key, log label, whether already closed for good) for a tapped calendar task."""
        plant = plants.timed_by_row(row, self.timed_plants)
        if plant:
            return plants.anchor_key(plant), f"water the {plant['name']}", False
        job = once.by_row(row, self.once_tasks)
        if job:
            return once.anchor_key(job), job["title"], once.is_done(self._anchors.get(once.anchor_key(job)))
        if self.humid_maintenance:
            for key, title in humid.TASKS.items():
                if row == f"maint:{key}" and key in self._anchors:
                    return key, title, False
        return None

    def _head_action(self, data, undo):
        if not self.toothbrush_cfg:
            return
        owner = toothbrush.user_id(self._attributes(self.toothbrush_cfg["person"]))
        context = (data.get("metadata") or {}).get("context") or {}
        if not owner or context.get("user_id") != owner:
            return
        today = maint.house_date(self.get_now())
        if undo:
            if not self._head_undo:
                return
            changes = self._head_changes[:-1]
        else:
            if self._head_changes and self._head_changes[-1] >= today:
                return
            changes = [*self._head_changes, today]
        toothbrush.save(self.toothbrush_file, changes, not undo)
        self._head_changes, self._head_undo = changes, not undo
        self._evaluate(publish=True)

    def _on_done(self, event_name, data, kwargs):
        row = (data or {}).get("row")
        if row == toothbrush.ROW_ID:
            self._head_action(data, undo=False)
            return
        if row in self._yale_notes:
            if not self._yale_notes[row].get("done"):
                self._yale_notes[row]["done"] = core.utc_iso(self.get_now())
                self._after_anchor_change("done", row, self.get_now())
            return
        item = self._calendar_item(row)
        if item:
            key, label, closed = item
            if closed:
                self.log(f"Done ignored: {row!r} is done already", level="WARNING")
                return
            now = self.get_now()
            plant = plants.timed_by_row(row, self.timed_plants)
            fields = plants.done_fields(plant, self._anchors.get(key), now) if plant else {}
            fed = plant is not None and fields.get("fed_at") == core.utc_iso(now)
            self._anchors = runs.mark_done(self._anchors, key, now, extra=fields)
            self.log(f"Done: {label}" + (", with feed" if fed else ""))
            self._after_anchor_change("done", row, now, {"fed": True} if fed else None)
            if plant:
                self._report(f"Watered {plant['name']}" + (" + fertiliser" if fed else ""))
            return
        task = runs.tapped_task(row, self.run_tasks)
        ledger = self._ledgers().get(task.appliance) if task else None
        if ledger is None:
            self.log(f"Done ignored: {row!r} is no tapped task or has no runs on record", level="WARNING")
            return
        now = self.get_now()
        self._anchors = runs.mark_done(self._anchors, task.key, now, len(ledger.runs))
        self.log(f"Done: {task.title}, at run {len(ledger.runs)}")
        self._after_anchor_change("done", runs.row_id(task), now, {"runs": len(ledger.runs)})

    def _on_undo(self, event_name, data, kwargs):
        row = (data or {}).get("row")
        if row == toothbrush.ROW_ID:
            self._head_action(data, undo=True)
            return
        if row in self._yale_notes:
            if self._yale_notes[row].pop("done", None):
                self._after_anchor_change("undo", row, self.get_now())
            return
        item = self._calendar_item(row)
        task = None if item else runs.tapped_task(row, self.run_tasks)
        key = item[0] if item else task.key if task else None
        if key is None or not isinstance((self._anchors.get(key) or {}).get("prev"), dict):
            self.log(f"Undo ignored: {row!r} has nothing to undo", level="WARNING")
            return
        self._anchors = runs.undo_done(self._anchors, key)
        self.log("Done undone: " + (item[1] if item else task.title))
        self._after_anchor_change("undo", row, self.get_now(), None if item else {"runs": None})
        plant = plants.timed_by_row(row, self.timed_plants)
        if plant:
            self._report(f"Watering of {plant['name']} taken back")

    def _after_anchor_change(self, event, row, now, extra=None):
        self._append_done_log({"event": event, "row": row, "at": core.utc_iso(now), **(extra or {})})
        self._evaluate(publish=True)
        self._save_state(force=True)

    def _append_done_log(self, record):
        try:
            with open(self.done_log_file, "a") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")
        except Exception as e:
            self.log(f"Done log write failed: {e!r}", level="WARNING")

    def _on_tick(self, kwargs):
        for entity, cached in list(self._cache.items()):
            if cached is None:
                self._cache[entity] = self._read(entity)
        self._evaluate(publish=True)
        self._save_state(force=True)

    # -- evaluation -----------------------------------------------------------

    def _evaluate(self, publish=False):
        now = self.get_now()
        self._ice = ice.accrue(self._ice, maint.reading(self._state_of(self.ice_cfg["air"])), now)
        rows, conditions = [], []

        left = {part: maint.reading(self._state_of(entity)) for part, entity in self.rober2_entities.items()}
        for part, seconds in left.items():
            self._rober2[part] = maint.step_rober2(self._rober2.get(part), seconds, now)
        found = maint.rober2_rows(self._rober2, self.rober2_area, left, self._rober2_rate, now)
        found += self._run_rows(now)
        stick = maint.stick_rows(self._cache.get(self.stick_entity), self.run_areas["stick"])
        found += stick
        found += self._timed_plant_rows(now)
        found += self._once_rows(now)
        for entity, device in self.inventory["devices"].items():
            cached = self._cache.get(entity)
            if cached is None:
                continue
            model = self.inventory["models"][device["model"]]
            value = maint.reading(cached.get("state"))
            self._batteries[entity] = maint.step_battery(self._batteries.get(entity), model, value, now,
                                                         self._offline_at.pop(entity, None))
            found.append(maint.battery_row(entity, device, model, self._batteries[entity], value,
                                           self._facts.get(entity), now))
        for entity, plant in self.plants.items():
            cached = self._cache.get(entity)
            if cached is None:
                continue
            value = maint.reading(cached.get("state"))
            self._plant_latches[entity] = plants.step_plant(self._plant_latches.get(entity), plant, value, now)
            conductivity = maint.reading((self._cache.get(plant["conductivity"]) or {}).get("state"))
            found.append(plants.plant_row(entity, plant, self._plant_latches[entity], value, conductivity))
            self._track_watering(plant, value, now)
        for item in found:
            if item:
                rows.append(item[0])
                conditions.append((item[0]["title"], item[1]))

        if self.toothbrush_cfg:
            owner = toothbrush.user_id(self._attributes(self.toothbrush_cfg["person"]))
            rows.append(toothbrush.row(self._head_changes, owner, self.toothbrush_cfg["area"], now))
        rows.extend(self._rain_rows(now))
        rows.extend(ice.rows(self._ice, self.ice_cfg, now))
        if self.humid_cfg:
            rows.extend(humid.rows(self.humid_cfg, self._state_of(self.humid_cfg["entity"])))
        if self.humid_maintenance:
            self._anchors = humid.seed(self._anchors, self.humid_maintenance, now)
            self._humid_last_used = humid.observe(
                self._humid_last_used, self._state_of(self.humid_maintenance["activity"]), now)
            rows.extend(humid.cleaning_rows(self.humid_maintenance, self._anchors, self._humid_last_used, now))
        # Informative notes never enter maintenance push conditions.
        rows.extend(yale.rows(self._yale_notes, self.yale_operators))

        rows = core.finalize_rows([row for row in rows if row])
        self._conditions = conditions
        self._row_count = len(rows)
        digest = hashlib.sha1(core.canonical(rows).encode()).hexdigest()
        changed = digest != self._content.get("rows")
        if changed:
            self._content = {"rows": digest, "changed": core.utc_iso(now)}
        if changed or publish:
            self._publish(rows, now)
        self._save_state()
        self._push_stick(stick)
        self._push_ice(now)

    def _run_rows(self, now):
        ledgers = self._ledgers()
        due = (runs.STICK_KEY,) if "filter" in maint.stick_problems(self._cache.get(self.stick_entity)) else ()
        anchors = runs.seed(self._anchors, ledgers, now, self.run_tasks)
        if anchors != self._anchors:
            self._anchors = anchors
            self._save_state(force=True)
        counted = runs.statuses(ledgers, self._anchors, now, self.run_tasks, due=due)
        return runs.rows(counted, now, self.run_areas, self._starts(now))

    def _starts(self, now):
        """{task key: start} for the drum clean and the hygiene run, which a row uses once due."""
        prices, profiles = self._attributes(self.price_entity), self._attributes(self.profiles_entity)
        return {runs.DRUM_KEY: drum.drum_start(prices, profiles, self.drum_programmes, now),
                runs.HYGIENE_KEY: drum.timer_start(prices, profiles, runs.HYGIENE_PROGRAMME, now)}

    def _track_watering(self, plant, value, now):
        slug = plant["slug"]
        self._rise[slug], event = plants.step_rise(self._rise.get(slug), value, now)
        if event:
            self._report(f"Watered {plant['name']}, soil {event['low']:g}% to {event['peak']:g}%", at=event["at"])

    def _report(self, text, at=None):
        """One line for the house events feed, admin only like the plant rows; HouseEvents listens, and
        if it is not there the event evaporates."""
        try:
            extra = {"at": at} if at else {}
            self.fire_event("house_events_report", text=text, icon=plants.ICON, audience="admin", **extra)
        except Exception as e:
            self.log(f"House event not sent: {e!r}", level="WARNING")

    def _timed_plant_rows(self, now):
        anchors = plants.seed_timed(self._anchors, self.timed_plants, now)
        if anchors != self._anchors:
            self._anchors = anchors
            self._save_state(force=True)
        return [plants.timed_row(plant, self._anchors.get(plants.anchor_key(plant)), now)
                for plant in self.timed_plants.values()]

    def _once_rows(self, now):
        anchors = once.seed(self._anchors, self.once_tasks, now)
        if anchors != self._anchors:
            self._anchors = anchors
            self._save_state(force=True)
        return [once.once_row(task, self._anchors.get(once.anchor_key(task)), now) for task in self.once_tasks.values()]

    def _ledgers(self):
        """{appliance: run_ledger.Ledger} of the feedback files. A file is read again only once it has
        changed, and a file that cannot be read keeps the ledger it last gave."""
        for name, path in self.feedback_files.items():
            try:
                stat = path.stat()
                stamp = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                continue
            known = self._ledger_files.get(name)
            if known and known[0] == stamp:
                continue
            ledger = known[1] if known else None
            try:
                data = json.loads(path.read_text())
                ledger = runs.visit_ledger(data.get("visits")) if name == "stick" else run_ledger.ledger(data.get("cycles"))
            except Exception as e:
                self.log(f"Could not read {path.name}: {e!r}", level="WARNING")
            self._ledger_files[name] = (stamp, ledger)
        out = {name: ledger for name, (_, ledger) in self._ledger_files.items() if ledger is not None}
        if runs.STICK_KEY in self._anchors or "filter" in maint.stick_problems(self._cache.get(self.stick_entity)):
            out.setdefault("stick", runs.visit_ledger([]))
        return out

    def _rain_rows(self, now):
        doors = {}
        for entity in self.rain_doors:
            cached = self._cache.get(entity) or {}
            doors[entity] = (cached.get("state") == "on", maint.parse_iso(cached.get("last_changed")))
        open_long = rain.doors_open_long(doors, now)
        in_flight = self._fetching and now - self._last_fetch < FETCH_STUCK
        if not in_flight and rain.fetch_due(open_long, doors, self._last_fetch, now):
            self._fetching = True
            self._last_fetch = now
            self.log(f"RAIN fetch: {', '.join(open_long)} open")
            self.create_task(self._fetch_forecast(open_long))
        hours, fetched = self._forecast or ([], None)
        return rain.rain_rows(hours, fetched, doors, self.rain_doors, self._state_of(self.rain_alert) == "on", now,
                              self._rain_ahead())

    def _rain_ahead(self):
        return rain.horizon(self._state_of(self.rain_home), self.rain_ahead_home, self.rain_ahead_away)

    def _publish(self, rows, now):
        try:
            self.set_state(
                self.entity,
                state=self._content["changed"],
                attributes={
                    "friendly_name": "House upcoming",
                    "icon": "mdi:timeline-clock-outline",
                    "expires": core.lease_until(now),
                    "rows": rows,
                },
                replace=True,
            )
        except Exception as e:
            self.log(f"Publish failed: {e!r}", level="WARNING")

    # -- rain forecast --------------------------------------------------------

    async def _fetch_forecast(self, open_long):
        entries = None
        try:
            resp = await asyncio.wait_for(
                self.call_service("weather/get_forecasts", entity_id=self.weather_entity, type="hourly",
                                  return_response=True),
                timeout=FORECAST_TIMEOUT_S,
            )
            entries = cm.parse_forecast_envelope(resp, self.weather_entity)
        except Exception as e:
            self.log(f"RAIN fetch failed: {e!r}", level="WARNING")
        finally:
            self._handoff["forecast"] = (self._last_fetch, entries, open_long)
            await self.run_in(self._apply_forecast, 0)

    def _apply_forecast(self, kwargs):
        fetched, entries, open_long = self._handoff.pop("forecast", (None, None, []))
        self._fetching = False
        if fetched is not None and entries is not None:
            hours = rain.forecast_hours(entries)
            self._forecast = (hours, fetched)
            ahead = self._rain_ahead()
            found = rain.forecast_rows(hours, fetched, open_long, self.rain_doors, fetched, ahead)
            self._append_fixture(rain.fixture(fetched, hours, open_long, found, ahead))
            self.log(f"RAIN forecast: {len(hours)} hours, rows at {found[0].get('at') if found else 'none'}")
        self._evaluate()

    def _append_fixture(self, record):
        try:
            with open(self.fixture_file, "a") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")
        except Exception as e:
            self.log(f"Rain fixture write failed: {e!r}", level="WARNING")

    # -- ice bath -------------------------------------------------------------

    def _observe_ice(self, full):
        """A reading of the ice bath thermometer, taken when its state last changed."""
        full = full if isinstance(full, dict) else {}
        at = maint.parse_iso(full.get("last_changed")) or self.get_now()
        self._ice = ice.step(self._ice, self.ice_cfg, maint.reading(full.get("state")), at)

    def _on_ice_hours(self, kwargs):
        self._evaluate()

    def _push_ice(self, now):
        if "ice" in self._handoff or (self._ice_retry_at and now < self._ice_retry_at):
            return
        home = self._state_of(self.ice_cfg["person"]) == "home"
        if ice.push_due(self._ice, self.ice_cfg, home, now):
            self._handoff["ice"] = None
            self.create_task(self._send_ice(ice.push(self._ice, now)))

    async def _send_ice(self, found):
        delivered = 0
        try:
            delivered = await self._notifier.notify(title=found["title"], message=found["message"], target="home",
                                                    category=found["category"])
        except Exception as e:
            self.log(f"Ice bath push failed: {e!r}", level="WARNING")
        self._handoff["ice"] = (found, delivered or 0)
        await self.run_in(self._apply_ice_push, 0)

    def _apply_ice_push(self, kwargs):
        found, delivered = self._handoff.pop("ice", None) or (None, 0)
        if not found:
            return
        now = self.get_now()
        if not delivered:
            self._ice_retry_at = now + ICE_RETRY
            self.log(f"Ice bath push not delivered; trying again in {ICE_RETRY.total_seconds() / 60:.0f} minutes",
                     level="WARNING")
            return
        self._ice_retry_at = None
        self._ice = ice.pushed(self._ice)
        self._save_state(force=True)
        self.log(f"Ice bath push sent: {found['title']}, {found['message']}")

    # -- recorder history -----------------------------------------------------

    async def _history_rows(self, entity, start, now):
        """The recorder's rows for `entity` from `start` to `now`, or None when the read failed."""
        try:
            rows = await self.get_history(entity_id=entity, start_time=start, end_time=now, minimal_response=True,
                                          no_attributes=True)
        except Exception as e:
            self.log(f"History of {entity} failed: {e!r}", level="WARNING")
            return None
        return [row for group in rows or [] for row in (group if isinstance(group, list) else [group])]

    async def _history_job(self, kwargs):
        now = await self.get_now()
        series, latest = {}, {}
        for entity in self.inventory["devices"]:
            flat = await self._history_rows(entity, self.history_start, now)
            if flat is None:
                continue
            series[entity] = age.series_from_history(flat)
            if flat and isinstance(flat[-1], dict):
                latest[entity] = flat[-1]
        cleaning = await self._history_rows(self.rober2_cleaning, now - maint.ROBER2_RATE_WINDOW, now)
        rate = None if cleaning is None else maint.rober2_rate(age.series_from_history(cleaning), now)
        self._handoff["history"] = (now, series, latest, rate)
        await self.run_in(self._apply_history, 0)

    def _apply_history(self, kwargs):
        fetched, series_by_entity, latest, rate = self._handoff.pop("history", (None, {}, {}, None))
        if fetched is None:
            return
        if rate is not None:
            self._rober2_rate = rate
            self.log(f"Rober2 cleaning rate {rate:.0f} s a day")
        for entity, series in series_by_entity.items():
            device = self.inventory["devices"][entity]
            model = self.inventory["models"][device["model"]]
            days = age.daily_stats(series, fetched)
            facts = age.battery_facts(days, fetched, trend=model["trend"], history_from=device["history_from"],
                                      empty=model["empty"])
            self._facts[entity] = facts
            onset, had_reading = age.outage_onset(series)
            in_since = age.as_date(facts.get("in_since"))
            self._batteries[entity] = maint.bootstrap_battery(
                self._batteries.get(entity),
                model,
                onset=onset,
                outage_from=None if had_reading or not series else self.history_start,
                low_dates=age.low_dates(days, model["low"], fetched) if model["low"] is not None else (),
                peak=age.peak_since(days, in_since) if model["drop"] is not None else None,
            )
            self._refresh_from_recorder(entity, latest.get(entity))
        self._estimate_replace_by(maint.house_date(fetched))
        self.log(f"Battery history read for {len(series_by_entity)} devices")
        self._evaluate()

    def _estimate_replace_by(self, today):
        lifetimes = {}
        for entity, device in self.inventory["devices"].items():
            lifetimes.setdefault(device["model"], []).extend((self._facts.get(entity) or {}).get("lifetimes") or [])
        for entity, device in self.inventory["devices"].items():
            facts = {k: v for k, v in (self._facts.get(entity) or {}).items() if k not in ("replace_by", "basis")}
            due = age.replace_by(facts, lifetimes[device["model"]], today, device["history_from"])
            if due:
                facts.update(replace_by=due[0].isoformat(), basis=due[1])
            if facts:
                self._facts[entity] = facts

    def _refresh_from_recorder(self, entity, row):
        """The recorder's newest state wins over a cached one that is older, which is how a reading
        AppDaemon's store missed still arrives."""
        if not isinstance(row, dict) or "state" not in row:
            return
        when = row.get("last_changed")
        when = when if isinstance(when, datetime) else maint.parse_iso(when)
        cached = self._cache.get(entity)
        cached_at = maint.parse_iso((cached or {}).get("last_changed"))
        if when is None or cached is None or (cached_at is not None and cached_at >= when):
            return
        if cached.get("state") != row["state"]:
            self.log(f"{entity}: recorder has {row['state']!r} since {core.utc_iso(when)}, "
                     f"the store had {cached.get('state')!r}")
        self._cache[entity] = {**cached, "state": row["state"], "last_changed": core.utc_iso(when)}

    # -- daily push -----------------------------------------------------------

    def _push_stick(self, found):
        fresh = maint.digest([(maint.stick_push_text(row), key) for row, key in found], self._pushed)
        if fresh and "push" not in self._handoff:
            self._handoff["push"] = None
            self.create_task(self._send_digest(fresh))

    def _on_push_time(self, kwargs):
        if self.push_person and self.get_state(self.push_person) != "home":
            self.log(f"Maintenance push waits until {self.push_person} is home")
            return
        self._push_digest()

    def _on_push_person_home(self, entity, attribute, old, new, kwargs):
        if old != "home" and self.push_time <= self.get_now().time() < self.push_until:
            self._push_digest()

    def _push_digest(self):
        now = self.get_now()
        self._pushed = maint.prune_pushed(self._pushed, now)
        found = maint.digest(self._conditions, self._pushed)
        if found and "push" not in self._handoff:
            self._handoff["push"] = None
            self.create_task(self._send_digest(found))

    async def _send_digest(self, found):
        delivered = 0
        try:
            delivered = await self._notifier.notify(title=found["title"], message=found["message"],
                                                    target=[self.push_target], link=self.push_link)
        except Exception as e:
            self.log(f"Maintenance push failed: {e!r}", level="WARNING")
        self._handoff["push"] = (found, delivered or 0)
        await self.run_in(self._apply_push, 0)

    def _apply_push(self, kwargs):
        found, delivered = self._handoff.pop("push", None) or (None, 0)
        if not found:
            return
        if not delivered:
            self.log("Maintenance push not delivered; tomorrow's digest retries it", level="WARNING")
            return
        stamp = core.utc_iso(self.get_now())
        for key in found["keys"]:
            self._pushed[key] = stamp
        self._save_state(force=True)
        self.log(f"Maintenance push sent: {found['message']}")

    # -- persistence ----------------------------------------------------------

    def _load_state(self):
        try:
            data = json.loads(self.state_file.read_text())
        except FileNotFoundError:
            return {}
        except Exception as e:
            self.log(f"Could not read {self.state_file.name}: {e!r}", level="WARNING")
            return {}
        return data if isinstance(data, dict) and data.get("version") == STATE_VERSION else {}

    def _save_state(self, force=False):
        data = {"version": STATE_VERSION, "rober2": self._rober2, "rober2_rate": self._rober2_rate,
                "batteries": self._batteries, "plants": self._plant_latches, "pushed": self._pushed,
                "facts": self._facts, "content": self._content, "done": self._anchors, "yale": self._yale_notes,
                "ice": self._ice, "humid_last_used": core.utc_iso(self._humid_last_used) if self._humid_last_used else None}
        text = json.dumps(data, sort_keys=True)
        if text == self._state_text:
            return
        now = monotonic_time.monotonic()
        if not force and self._state_written_at is not None and now - self._state_written_at < STATE_WRITE_MIN_S:
            return
        try:
            tmp = self.state_file.with_name(self.state_file.name + ".tmp")
            tmp.write_text(text)
            os.replace(tmp, self.state_file)
        except Exception as e:
            self.log(f"State file write failed: {e!r}", level="WARNING")
            return
        self._state_text = text
        self._state_written_at = now
