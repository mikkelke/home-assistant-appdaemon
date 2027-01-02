"""
ArrivalUnlock - unlocks the apartment door when the resident's phone reaches the landing, and records
every arrival so the rule can be judged against what really happened. A Bluetooth proxy on the
landing outside the flat, powered only while the stairwell lights are on, makes Bermuda place the
resident's phone in the landing's area. One resident per instance. Without `unlock_switch`, or while
it is not on, the app only measures: it calls no service and creates no entity.

ARMED. `tracker` (the router's wifi tracker) is not home and has been so for away_min, `lock` reads
locked and `door` reads off. Any state but home counts as away. The absence starts at the last change
from home the app saw, so a blip through unavailable or an HA restart, which both move last_changed,
does not restart it; when the app has seen no such change since it started, last_changed is used.

SHORT TRIP. The tracker still reads home for minutes after the phone left, so a sighting also counts,
with the same lock and door, when the phone went from an area to unknown (no scanner hears it) at most
TRIP_DOOR_S after the door opened, stayed unknown for SILENT_MIN_S to SILENT_MAX_S with no door opening,
and the landing is the first area after that. Unknown after unavailable or missing, as in a restart, is
not silence. The silence lives in memory only.

STATE. At start and on every tracker state change, save the absence and the tracker's last_changed
to state_file (log_file's stem + _state.json), or remove the file when home. terminate() adds the
time the app stopped when the tracker then read not_home; AppDaemon can skip terminate(). At start
reuse the saved absence only for the same away tracker, and only when its last_changed is unchanged,
or when it reads not_home and last_changed moved within RESTART_GAP_S after the stop, as an HA
restart moves it. Otherwise use last_changed.

WINDOW. Opens on a sighting while armed, or after a short trip, when no window is open. A sighting is
`landing_area_sensor`, Bermuda's area sensor for the phone beacon, changing to landing_area. That
moment is the would-be unlock. The area sensor is the trigger because it changes at once, where
Bermuda throttles the per-scanner distance sensors; `landing_distance` (optional) is only logged, as
its state at that moment turned into a number, null when it is unknown, unavailable, missing or not
configured. The window keeps its time,
that distance, the lock and door states then, the tracker's away_since, proxy_online, the first door
open, the tracker flipping to home and every change of the `keypad` lock's changed_by (the lock sets
it a few seconds after its state, so it arrives as a change of its own). The area changing to
landing_area again inside an open window changes nothing. An entity or area that does not exist yet
is simply waited for.

PROXY. proxy_online is when `landing_online` last left unavailable or missing: the proxy has no
power between stairwell lights, so that is it powering up. An ESPHome entity becomes available,
often as unknown, as soon as its device connects and its first value can come later, so that first
value does not move it. A window or a missed line carries it only when it lies at most 5 minutes
before the window opened or the tracker flipped, otherwise null.

CLOSE. 30 s after the door opens, or window_s after the window opened, whichever is first, or when
the app stops, one JSON line is appended to log_file:
{kind: arrival, start, end, proxy_online, tracker_away_since, would_unlock {t, distance, lock, door},
door_open, wifi_home, keypad [{t, changed_by}], outcome}. A short trip adds silent_since. outcome is
entered when the door opened inside the window, and lead_s then holds the seconds from would_unlock to
the door opening. It is no_door when the door did not open: an unlock that would have been false.
Nothing prunes log_file; the window lives in memory only.

MISSED. When the tracker flips to home after being away for away_min and no window opened in the 5
minutes before, one line is appended: {kind: missed, t, away_since, door_open, proxy_online,
landing_seen, last_landing_distance_state}. door_open is the latest door opening within 3 minutes
before the flip, landing_seen the latest change of the area sensor to landing_area within 5 minutes
before the flip whether armed or not (an arrival to an already unlocked door still shows how early
the phone was seen), and last_landing_distance_state the landing distance entity's state at the
flip, null when it does not exist or is not configured.

UNLOCK. When `unlock_switch` reads on as a window opens, the app calls lock.unlock on `unlock_lock`
(the lock's Bluetooth entity), or on `unlock_fallback` when that entity is unknown, unavailable or
missing, and fires lock_unlocked_on_arrival {lock, by: `name`} for HouseEvents' timeline row. An
unlock gives no push. relock_s later, unless the door has opened since, it locks the same entity
again when `lock` does not read locked and pushes `notify` when one is set. When the window
closes after an unlock that failed, was relocked or saw no door opening, it pushes `alarm_notify`
"Suspicious arrival" (a relock only when that is not the resident's own `notify`). A second sighting
inside the window does not unlock again. The arrival line then also carries
unlock {t, entity, error} and relocked (ISO, null when no relock was needed or made). A failed
unlock call is logged as a warning and still gets its relock check. The lock's own auto-lock covers
an AppDaemon restart between the unlock and the relock.

Times are ISO strings in AppDaemon's time zone. All arithmetic runs on epoch seconds, so a daylight
saving change inside a window cannot skew a duration.
"""

import itertools
import json
import math
import threading
import time
from datetime import datetime
from pathlib import Path

import feedback_io  # apps/appliances - AppDaemon puts every app dir on sys.path

import appdaemon.plugins.hass.hassapi as hass  # type: ignore

DOOR_GRACE_S = 30
PROXY_RECENT_S = 300
WINDOW_RECENT_S = 300
DOOR_RECENT_S = 180
OFFLINE = (None, "unavailable")
# Must stay well below the UniFi integration's detection_time (240 s): the tracker reads not_home only
# that long after the phone was last on the wifi, so a visit home cannot hide in a shorter gap.
RESTART_GAP_S = 120
# A short trip is silent for some minutes, a phone in the flat can be silent for hours.
SILENT_MIN_S, SILENT_MAX_S = 120, 900
TRIP_DOOR_S = 1200


def distance_of(state):
    """Metres as a float out of an entity state, None when it is not a finite number."""
    try:
        metres = float(state)
    except (TypeError, ValueError):
        return None
    return metres if math.isfinite(metres) else None


def epoch_of(raw):
    """Epoch seconds of a Home Assistant ISO timestamp, None when raw is not a timestamp with a
    time zone."""
    try:
        stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp.timestamp() if stamp.tzinfo is not None else None


def within(stamp, now, seconds):
    """`stamp` when it lies 0 to `seconds` before `now`, else None."""
    return stamp if stamp is not None and 0 <= now - stamp <= seconds else None


def armed(tracker, changed, now, away_s):
    """The tracker not home since `changed` (epoch, None when unknown) for at least away_s."""
    return tracker != "home" and changed is not None and now - changed >= away_s


class ArrivalUnlock(hass.Hass):
    def initialize(self):
        # Guards the state below: callbacks, timers and terminate() can run on different threads.
        # Never wait for the AppDaemon event loop under this lock. Logging is synchronous.
        self._lock = threading.RLock()
        self._win = None
        self._ids = itertools.count(1)
        self._proxy_online = None
        self._away_since = None
        self._not_home_changed = None
        self._door_opened = None
        self._last_start = None
        self._landing_seen = None
        self._silent_since = None
        self._stopped = False
        a = self.args
        self.tracker_entity = a["tracker"]
        self.area_entity = a["landing_area_sensor"]
        self.landing_area = a["landing_area"]
        self.distance_entity = a.get("landing_distance") or None
        self.online_entity = a["landing_online"]
        self.lock_entity = a["lock"]
        self.door_entity = a["door"]
        self.keypad_entity = a["keypad"]
        self.away_s = float(a.get("away_min", 10)) * 60
        self.window_s = float(a.get("window_s", 180))
        self.log_file = Path(a.get("log_file") or Path(__file__).resolve().parent / "arrival_unlock_log.jsonl")
        self.state_file = self.log_file.with_name(f"{self.log_file.stem}_state.json")
        self.switch_entity = a.get("unlock_switch") or None
        if self.switch_entity is not None:
            self.unlock_entity = a["unlock_lock"]
            self.unlock_fallback = a.get("unlock_fallback") or None
            self.person_name = a["name"]
        self.relock_s = float(a.get("relock_s", 60))
        self.notify_service = (a.get("notify") or "").replace(".", "/", 1) or None
        self.alarm_service = (a.get("alarm_notify") or "").replace(".", "/", 1) or None
        if self.window_s <= 0:
            raise ValueError("ArrivalUnlock: window_s must be positive")
        if self.switch_entity is not None and not 0 < self.relock_s < self.window_s:
            raise ValueError("ArrivalUnlock: relock_s must be positive and shorter than window_s")
        self._tz = self.get_now().tzinfo
        saved = self._load_state()
        tracker = self.get_state(self.tracker_entity, attribute="all") or {}
        state, changed = tracker.get("state"), epoch_of(tracker.get("last_changed"))
        self._not_home_changed = changed if state == "not_home" else None
        if state != "home":
            self._away_since = self._restored(saved, state, changed)
        self._save_state(changed)

        self.listen_state(self._on_area, self.area_entity, new=self.landing_area)
        self.listen_state(self._on_silent, self.area_entity, new="unknown")
        self.listen_state(self._on_online, self.online_entity)
        self.listen_state(self._on_tracker, self.tracker_entity, attribute="all")
        self.listen_state(self._on_door, self.door_entity, new="on")
        self.listen_state(self._on_keypad, self.keypad_entity, attribute="changed_by")
        mode = ("measurement only, nothing is unlocked" if self.switch_entity is None
                else f"unlocks {self.unlock_entity} while {self.switch_entity} is on")
        self.log(f"ArrivalUnlock initialized ({mode}): a window of up to "
                 f"{self.window_s:g} s opens when {self.area_entity} changes to {self.landing_area!a} while "
                 f"{self.tracker_entity} has been away {self.away_s / 60:g} min, or after a short trip, and "
                 f"{self.lock_entity} is locked -> {self.log_file}", level="INFO")

    def terminate(self):
        with self._lock:
            if self._not_home_changed is not None and not self._stopped:
                self._save_state(self._not_home_changed, stopped_at=self._now())
            self._stopped = True
        self._close()

    def _load_state(self):
        """The saved state as a dict, None when there is none or it cannot be read."""
        try:
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            self.log(f"ArrivalUnlock: state {self.state_file} unreadable, ignored: {e!a}", level="WARNING")
            return None
        return saved if isinstance(saved, dict) else None

    def _restored(self, saved, state, changed):
        """The saved absence start when the tracker cannot have been home since it was saved, else
        `changed`."""
        if saved is None or saved.get("tracker") != self.tracker_entity or changed is None:
            return changed
        away_since, saved_changed = saved.get("away_since"), saved.get("tracker_changed")
        numbers = all(type(v) in (int, float) for v in (away_since, saved_changed))
        if not numbers or not 0 < away_since <= self._now():
            return changed
        stopped_at = saved.get("stopped_at")
        restarted = (state == "not_home" and type(stopped_at) in (int, float)
                     and 0 < saved_changed <= stopped_at and away_since <= stopped_at
                     and stopped_at <= changed <= stopped_at + RESTART_GAP_S)
        if saved_changed != changed and not restarted:
            return changed
        self.log(f"ArrivalUnlock: {self.tracker_entity} away since {self._iso(away_since)}, kept across the "
                 f"restart", level="INFO")
        return away_since

    def _save_state(self, changed, stopped_at=None):
        """Serialize writes with tracker changes so an older snapshot cannot replace a newer one."""
        away_since = self._away_since
        try:
            if away_since is None or changed is None:
                self.state_file.unlink(missing_ok=True)
                return
            state = {"tracker": self.tracker_entity, "away_since": away_since, "tracker_changed": changed}
            if stopped_at is not None:
                state["stopped_at"] = stopped_at
            feedback_io.write_json(self.state_file, state)
        except OSError as e:
            self.log(f"ArrivalUnlock: state not saved to {self.state_file}: {e!a}", level="WARNING")

    def _on_silent(self, entity, attribute, old, new, kwargs):
        now = self._now()
        with self._lock:
            left = old not in OFFLINE and within(self._door_opened, now, TRIP_DOOR_S) is not None
            self._silent_since = now if left else None

    def _on_area(self, entity, attribute, old, new, kwargs):
        tracker = self.get_state(self.tracker_entity)
        changed = epoch_of(self.get_state(self.tracker_entity, attribute="last_changed"))
        lock = self.get_state(self.lock_entity)
        door = self.get_state(self.door_entity)
        distance = distance_of(self._landing_distance_state())
        unlock = self.switch_entity is not None and self.get_state(self.switch_entity) == "on"
        now = self._now()
        with self._lock:
            self._landing_seen = now
            since = self._away_since if self._away_since is not None else changed
            if self._stopped or self._win is not None or lock != "locked" or door != "off":
                return
            silent_since = None
            if not armed(tracker, since, now, self.away_s):
                # Not `changed`: on a tracker that reads home it is no absence.
                since, silent_since = self._away_since, self._silent_since
                if (old != "unknown" or silent_since is None
                        or not SILENT_MIN_S <= now - silent_since <= SILENT_MAX_S):
                    return
            wid = next(self._ids)
            self._win = {"id": wid, "start": now, "distance": distance, "lock": lock, "door": door,
                         "proxy_online": within(self._proxy_online, now, PROXY_RECENT_S),
                         "away_since": since, "silent_since": silent_since,
                         "door_open": None, "wifi_home": None, "keypad": [],
                         "unlock": None, "relocked": None}
            self._last_start = now
        self.run_in(self._on_expired, self.window_s, wid=wid)
        if not unlock:
            self.log(f"ArrivalUnlock: window {wid} opened, phone in {self.landing_area!a}, an unlock would "
                     f"happen now", level="INFO")
            return
        self._unlock(wid, now)

    def _unlock(self, wid, now):
        entity = self.unlock_entity
        if self.unlock_fallback is not None and self.get_state(entity) in (None, "unknown", "unavailable"):
            entity = self.unlock_fallback
        error = None
        try:
            self.call_service("lock/unlock", entity_id=entity)
        except Exception as e:  # the relock check below still runs: the lock may have moved anyway
            error = f"{type(e).__name__}: {e}"
        with self._lock:
            if self._win is not None and self._win["id"] == wid:
                self._win["unlock"] = {"t": now, "entity": entity, "error": error}
        self.run_in(self._on_relock, self.relock_s, wid=wid, t=now, entity=entity)
        if error is not None:
            self.log(f"ArrivalUnlock: window {wid}: unlocking {entity} failed: {error!a}", level="WARNING")
            return
        self.log(f"ArrivalUnlock: window {wid} opened, phone in {self.landing_area!a}, unlocked {entity}",
                 level="INFO")
        self.fire_event("lock_unlocked_on_arrival", lock=entity, by=self.person_name)

    def _on_relock(self, kwargs):
        t, entity = kwargs["t"], kwargs["entity"]
        with self._lock:
            opened = self._door_opened is not None and self._door_opened >= t
        if opened or self.get_state(self.door_entity) != "off" or self.get_state(self.lock_entity) == "locked":
            return
        try:
            self.call_service("lock/lock", entity_id=entity)
        except Exception as e:
            self.log(f"ArrivalUnlock: relocking {entity} failed: {type(e).__name__}: {e}", level="WARNING")
            return
        now = self._now()
        with self._lock:
            if self._win is not None and self._win["id"] == kwargs["wid"]:
                self._win["relocked"] = now
        self.log(f"ArrivalUnlock: window {kwargs['wid']}: door not opened {self.relock_s:g} s after the "
                 f"unlock, locked {entity} again", level="INFO")
        self._push("Apartment door locked again", f"It was not opened within {self.relock_s:g} s of the unlock.")

    def _alarm(self, line):
        unlock = line.get("unlock")
        if self.alarm_service is None or unlock is None:
            return
        if unlock["error"] is not None:
            what = f"the unlock failed: {unlock['error']}"
        elif line["relocked"] is not None:
            if self.alarm_service == self.notify_service:
                return
            what = f"the door was not opened and was locked again after {self.relock_s:g} s"
        elif line["door_open"] is None:
            what = "the door contact saw no opening"
        else:
            return
        self._push("Suspicious arrival", f"{self.person_name} at {line['start'][11:16]}: {what}.", self.alarm_service)

    def _push(self, title, message, service=None):
        service = service or self.notify_service
        if service is None:
            return
        try:
            self.call_service(service, title=title, message=message)
        except Exception as e:
            self.log(f"ArrivalUnlock: push {title!a} not sent: {type(e).__name__}: {e}", level="WARNING")

    def _on_online(self, entity, attribute, old, new, kwargs):
        if old in OFFLINE and new not in OFFLINE:
            with self._lock:
                self._proxy_online = self._now()

    def _on_tracker(self, entity, attribute, old, new, kwargs):
        old_state = (old or {}).get("state")
        changed = epoch_of((new or {}).get("last_changed"))
        new_state = (new or {}).get("state")
        if new_state == old_state:  # attribute-only update
            return
        now = self._now()
        with self._lock:
            self._not_home_changed = changed if new_state == "not_home" else None
            if new_state != "home":
                if old_state == "home" or self._away_since is None:
                    self._away_since = now
                self._save_state(changed)
                return
            away_since, self._away_since = self._away_since, None
            self._save_state(changed)
            win = self._win
            if win is not None and win["wifi_home"] is None:
                win["wifi_home"] = now
            caught = within(self._last_start, now, WINDOW_RECENT_S) is not None
            door_open = within(self._door_opened, now, DOOR_RECENT_S)
            proxy_online = within(self._proxy_online, now, PROXY_RECENT_S)
            landing_seen = within(self._landing_seen, now, WINDOW_RECENT_S)
        if away_since is None or now - away_since < self.away_s or caught:
            return
        if self._append({"kind": "missed", "t": self._iso(now), "away_since": self._iso(away_since),
                         "door_open": self._iso(door_open), "proxy_online": self._iso(proxy_online),
                         "landing_seen": self._iso(landing_seen), "last_landing_distance_state": self._landing_distance_state()}, "missed record"):
            self.log(f"ArrivalUnlock: tracker home after {(now - away_since) / 60:.0f} min away and no window "
                     f"opened, missed -> {self.log_file.name}", level="INFO")

    def _on_door(self, entity, attribute, old, new, kwargs):
        now = self._now()
        with self._lock:
            self._door_opened = now
            self._silent_since = None
            win = self._win
            first = win is not None and win["door_open"] is None
            if first:
                win["door_open"] = now
                wid = win["id"]
        if first:
            self.run_in(self._on_expired, DOOR_GRACE_S, wid=wid)

    def _on_keypad(self, entity, attribute, old, new, kwargs):
        now = self._now()
        with self._lock:
            if self._win is not None:
                self._win["keypad"].append({"t": now, "changed_by": new})

    def _on_expired(self, kwargs):
        self._close(kwargs["wid"])

    def _close(self, wid=None):
        with self._lock:
            win = self._win
            if win is None or (wid is not None and win["id"] != wid):
                return
            self._win = None
        end = self._now()
        entered = win["door_open"] is not None
        line = {"kind": "arrival", "start": self._iso(win["start"]), "end": self._iso(end),
                "proxy_online": self._iso(win["proxy_online"]), "tracker_away_since": self._iso(win["away_since"]),
                "would_unlock": {"t": self._iso(win["start"]), "distance": win["distance"],
                                 "lock": win["lock"], "door": win["door"]},
                "door_open": self._iso(win["door_open"]), "wifi_home": self._iso(win["wifi_home"]),
                "keypad": [{"t": self._iso(k["t"]), "changed_by": k["changed_by"]} for k in win["keypad"]],
                "outcome": "entered" if entered else "no_door"}
        if win["silent_since"] is not None:
            line["silent_since"] = self._iso(win["silent_since"])
        if entered:
            line["lead_s"] = round(win["door_open"] - win["start"], 1)
        if win["unlock"] is not None:
            line["unlock"] = {**win["unlock"], "t": self._iso(win["unlock"]["t"])}
            line["relocked"] = self._iso(win["relocked"])
        self._alarm(line)
        if self._append(line, f"window {win['id']}"):
            lead = f", lead {line['lead_s']:g} s" if entered else ""
            self.log(f"ArrivalUnlock: window {win['id']} closed, {line['outcome']}{lead} -> {self.log_file.name}",
                     level="INFO")

    def _landing_distance_state(self):
        return None if self.distance_entity is None else self.get_state(self.distance_entity)

    def _append(self, line, what):
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, default=str) + "\n")
        except OSError as e:
            self.log(f"ArrivalUnlock: {what} lost, could not write {self.log_file}: {e!a}", level="WARNING")
            return False
        return True

    def _now(self):
        return time.time()

    def _iso(self, epoch):
        return None if epoch is None else datetime.fromtimestamp(epoch, self._tz).isoformat(timespec="seconds")
