"""One-time follow-up on two real bathroom voice requests, using AssistTurnLog and HA evidence."""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import appdaemon.plugins.hass.hassapi as hass  # type: ignore


LIGHT = "script__bathroom_brightness"
RADIO = "script__spotify_song_radio"
LIGHT_WORDS = re.compile(r"\b(light(?:s|ing)?|brightness|lys\w*|lampe\w*|spots?)\b")
LEVEL_WORDS = re.compile(r"\b(maks\w*|max\w*|full|fuld\w*|hundred\w*|percent|procent|dim|dæmp\w*|brighter|lysere)\b|\d\s*%")
SET_WORDS = re.compile(r"\b(sæt|sætte|skru\w*|kan|giv|ønsker|vil|dæmp\w*|set|put|turn|dim|make|can|want)\b")
SONG_RADIO = re.compile(r"\b(sangradio\w*|song radio|track radio|spotify[ -]?radio\w*|"
                        r"(?:radio\w*|station) (?:ud fra|baseret på|based on|from|for|med)|"
                        r"(?:musik|music|sange|songs|tracks|more) (?:som ligner|like|similar to))\b")
SAVED = re.compile(r"\b(liked|saved|hearted|recently added|gemt\w*|liket\w*|likede|"
                   r"tilføje\w*|favorit\w*|markeret med hjerte)\b")


def instant(stamp):
    return datetime.fromisoformat(stamp) if isinstance(stamp, str) else stamp


def explicit_level(text):
    if re.search(r"\b(max\w*|maks\w*|full|fuld\w*)\b", text):
        return 100
    match = re.search(r"\b(\d{1,3}(?:[.,]\d+)?)\s*(?:%|percent|per cent|procent)", text)
    return float(match[1].replace(",", ".")) if match else None


def last_tool(turn, name):
    return next((call for call in reversed(turn.get("tool_calls") or []) if call.get("name") == name), {})


class AssistBathroomCheck(hass.Hass):
    def initialize(self):
        self.log_file = Path(self.args["turn_log"])
        self.state_file = Path(self.args["receipts"])
        try:
            self.data = json.loads(self.state_file.read_text())
        except FileNotFoundError:
            self.data = {"armed": self._now().isoformat(),
                         "offset": self.log_file.stat().st_size if self.log_file.exists() else 0,
                         "checks": {"light": {}, "radio": {}}}
            self._save()
        self.timer = self.run_every(self._poll, "now+4", 10)
        self.log("Bathroom voice follow-up loaded: " + ", ".join(
            f"{name}={'verified' if check.get('verified') else 'waiting'}"
            for name, check in self.data["checks"].items()))

    def _now(self):
        return datetime.now(timezone.utc)

    def _save(self):
        tmp = self.state_file.with_suffix(".tmp")
        with tmp.open("w") as out:
            json.dump(self.data, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(self.state_file)

    def _poll(self, _kwargs):
        try:
            self._read_turns()
            checks = self.data["checks"]
            if pending := checks["light"].get("pending"):
                self._verify_light(pending)
            if pending := checks["radio"].get("pending"):
                if self._now() - instant(pending["at"]) > timedelta(minutes=5):
                    self._report("radio", pending, False,
                                 "Samtalen sluttede uden bekræftet start af sangradio.")
            for name, check in checks.items():
                if receipt := check.get("notify"):
                    result = self.call_service(
                        "persistent_notification/create",
                        title="Stemmestyring på badeværelset",
                        message=receipt["message"],
                        notification_id=f"bathroom_voice_check_{name}",
                    )
                    if isinstance(result, dict) and result.get("success") is True:
                        del check["notify"]
                        self._save()
            if all(check.get("verified") and not check.get("notify") for check in checks.values()):
                self.cancel_timer(self.timer)
        except Exception as err:
            self.log(f"Bathroom voice check will retry: {err!r}", level="WARNING")

    def _read_turns(self):
        if not self.log_file.exists():
            return
        old_offset = self.data["offset"]
        with self.log_file.open("rb") as turns:
            end = turns.seek(0, os.SEEK_END)
            turns.seek(old_offset if old_offset <= end else 0)
            for line in turns:
                if not line.endswith(b"\n"):
                    break
                try:
                    turn = json.loads(line)
                except ValueError:
                    continue
                self._turn(turn)
                self.data["offset"] = turns.tell()
        if self.data["offset"] != old_offset:
            self._save()

    def _physical(self, started):
        # A supplied satellite_id alone is insufficient: text/audio replay clients can set it.
        satellite = self.args["satellite"]
        history = self.get_history(entity_id=satellite, start_time=started - timedelta(seconds=2),
                                   end_time=started + timedelta(seconds=2), no_attributes=True)
        if history is None:
            raise RuntimeError("Satellite history unavailable")
        return any(row.get("state") == "listening" and row.get("last_changed")
                   and abs((instant(row["last_changed"]) - started).total_seconds()) < 1.5
                   for rows in history for row in rows if row.get("entity_id") == satellite)

    def _turn(self, turn):
        if (turn.get("satellite") != self.args["satellite"] or turn.get("stt_s") is None
                or not turn.get("heard") or not turn.get("timestamp")):
            return
        started = instant(turn["timestamp"])
        if started < instant(self.data["armed"]):
            return
        text = turn["heard"].casefold()
        light, radio = last_tool(turn, LIGHT), last_tool(turn, RADIO)
        checks = self.data["checks"]
        wants_light = LIGHT_WORDS.search(text) and (light or (LEVEL_WORDS.search(text) and SET_WORDS.search(text)))
        pending = checks["radio"].get("pending") or {}
        continuation = (pending.get("conversation") and pending["conversation"] == turn.get("conversation_id")
                        and 0 <= (started - instant(pending["at"])).total_seconds() <= 300)
        args = radio.get("args") or {}
        wants_radio = continuation or (SONG_RADIO.search(text) and (SAVED.search(text) or args.get("use_liked") is True))
        liked_search = args.get("action") == "search" and args.get("use_liked") is True
        prior = checks["radio"].get("search") or {}
        from_search = (prior.get("conversation") and prior["conversation"] == turn.get("conversation_id")
                       and 0 <= (started - instant(prior["at"])).total_seconds() <= 300)
        if args.get("action") == "play":
            wants_radio = wants_radio or args.get("use_liked") is True or (from_search and args.get("query") in prior["uris"])
        if light and (light.get("args") or {}).get("brightness_pct") in (0, "0") and explicit_level(text) in (None, 0):
            wants_light = False  # Turning off is not a manual brightness hold.
        if not ((wants_light and not checks["light"].get("verified"))
                or ((wants_radio or liked_search) and not checks["radio"].get("verified"))):
            return
        if not self._physical(started):
            return
        record = {"turn": turn["run_id"], "at": turn["timestamp"], "conversation": turn.get("conversation_id")}
        if liked_search and not checks["radio"].get("verified"):
            checks["radio"]["search"] = {**record, "uris": (radio.get("result") or {}).get("liked_uris", [])}
        if wants_light and not checks["light"].get("verified"):
            request = (light.get("args") or {}).get("brightness_pct")
            result = light.get("result") or {}
            expected = explicit_level(text)
            try:
                level = float(request)
            except (TypeError, ValueError):
                level = -1
            if (not 0 < level <= 100 or result.get("error") is not False
                    or (expected is not None and abs(expected - level) > 0.01)):
                self._report("light", record, False,
                             "Kommandoen om lysstyrke gav ingen bekræftet handling med det ønskede niveau.")
            else:
                checks["light"]["pending"] = {**record, "level": level, "action_at": result["at"]}
        if wants_radio and not checks["radio"].get("verified"):
            result = radio.get("result") or {}
            status, reason = result.get("status"), result.get("reason")
            track = result.get("track") or {}
            used_saved = args.get("use_liked") is True or (from_search and track.get("uri") in prior["uris"])
            if (used_saved and result.get("error") is False and status == "playing" and track.get("title")
                    and result.get("room") and isinstance(result.get("queue_items"), int)
                    and result["queue_items"] > 1):
                title = " – ".join(str(track[k]) for k in ("title", "artist") if track.get(k))
                room = result["room"].removeprefix("media_player.").replace("_", " ")
                self._report("radio", record, True, f"Music Assistant bekræftede {title} på "
                             f"{room} med {result['queue_items']} numre i radiokøen.")
            elif (status in ("matches", "ambiguous", "no_match") or
                  (not radio and turn.get("continue_conversation"))) and not turn.get("error"):
                checks["radio"]["pending"] = record
            else:
                self._report("radio", record, False, "Sangradio fik ingen bekræftet afspilning. "
                             + str(reason or status or "Der kom ingen bekræftelse fra sangradio-værktøjet."))

    def _verify_light(self, pending):
        elapsed = (self._now() - instant(pending["action_at"])).total_seconds()
        if elapsed < 35:
            return
        level = pending["level"]
        targets = self.args["lights"]
        states = [self.get_state(entity, attribute="all") or {} for entity in targets]
        wanted = round(255 * level / 100)
        matches = all(state.get("state") == "on" and
                      isinstance(state.get("attributes", {}).get("brightness"), (int, float))
                      and abs(state["attributes"]["brightness"] - wanted) <= 1 for state in states)
        adaptive = self.get_state(self.args["adaptive"], attribute="all") or {}
        adapting = self.get_state(self.args["adaptive_brightness"])
        held = set(adaptive.get("attributes", {}).get("manual_control") or [])
        if elapsed > 120:
            self._report("light", pending, False, "Målingen efter stemmekommandoen kom for sent til at bekræfte lysstyrken.")
        elif not matches:
            self._report("light", pending, False, f"Begge lysgrupper meldte ikke {level:g} % "
                         f"{int(elapsed)} sekunder efter stemmekommandoen.")
        elif adaptive.get("state") == "on" and adapting == "on" and held.issuperset(targets):
            self._report("light", pending, True, f"De fem spots og brusespottet meldte {level:g} % "
                         f"{int(elapsed)} sekunder efter stemmekommandoen. Adaptive Lighting viste manuelt valg på begge.")
        else:
            self._report("light", pending, False, f"Begge lysgrupper meldte {level:g} %, men Adaptive Lighting "
                         "bekræftede ikke, at automatisk lysstyrke var aktiv med manuelt valg på begge grupper.")

    def _report(self, name, record, verified, message):
        check = self.data["checks"][name]
        check.pop("pending", None)
        key = "verified" if verified else "first_unconfirmed"
        if key not in check:
            when = instant(record["at"]).astimezone().strftime("%d.%m kl. %H.%M")
            receipt = {"turn": record["turn"], "at": record["at"], "message": f"{when}. {message}"}
            check[key] = check["notify"] = receipt
        self._save()
