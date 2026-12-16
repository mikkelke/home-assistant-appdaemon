"""AssistSpotifyDJ - start Spotify's DJ on a house Sonos by voice.

The intent fires `assist_spotify_dj` with the satellite's area id and the rooms asked for (a
music_rooms value, "living_room,kitchen,dining_room" for the family room). The app picks one room,
asks the bridge on the Acer to start the DJ there, and answers at once with `assist_spotify_dj_result`
{speech}, in Danish when the event carries language da. The bridge needs a few seconds, so the result is checked afterwards on the room's Sonos and only
logged. Spotify's Web API lists no Sonos and cannot start the DJ, hence the phone bridge.
"""

import json
import urllib.error
import urllib.request

import appdaemon.plugins.hass.hassapi as hass  # type: ignore

RESULT_EVENT = "assist_spotify_dj_result"
CHECK_EVERY_S = 5
CHECK_FOR_S = 45


FAMILY_AREAS = ("kitchen", "dining_room", "living_room")


def pick_room(asked, area, rooms, default):
    """One room for the DJ: a family-room area among those asked (the family room and "everywhere"
    land there), else the first asked room with a Connect name; nothing asked means the satellite's
    area, else default. None when only unknown rooms were asked."""
    wanted = [r.strip() for r in str(asked or "").split(",") if r.strip()]
    if wanted:
        family = [r for r in wanted if r in FAMILY_AREAS and r in rooms]
        known = [r for r in wanted if r in rooms]
        return (family or known or [None])[0]
    return area if area in rooms else default


def post_dj(url, device, timeout=4):
    """(status, body) from the bridge; status 0 when it cannot be reached."""
    req = urllib.request.Request(
        url.rstrip("/") + "/dj",
        data=json.dumps({"device": device}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode(errors="replace")
    except (urllib.error.URLError, OSError) as err:
        return 0, str(err)


def get_status(url, timeout=4):
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/status", timeout=timeout) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except (urllib.error.URLError, OSError) as err:
        return 0, str(err)


REPLIES = {
    "en": {202: "Starting Spotify DJ in {label}.", 409: "Spotify DJ is already starting.",
           0: "The Spotify phone cannot be reached.", None: "Spotify DJ could not start.",
           "unknown": "Spotify DJ can play in the family room, bathroom, bedroom or guest bathroom.",
           "away": "Spotify DJ only works when Mikkel is home."},
    "da": {202: "Jeg starter Spotify DJ i {label}.", 409: "Spotify DJ er allerede ved at starte.",
           0: "Spotify-telefonen kan ikke nås.", None: "Spotify DJ kunne ikke starte.",
           "unknown": "Spotify DJ kan spille i familierummet, badeværelset, soveværelset eller gæstebadeværelset.",
           "away": "Spotify DJ virker kun, når Mikkel er hjemme."},
}


def reply_text(status, label, lang="en"):
    texts = REPLIES.get(lang, REPLIES["en"])
    return texts.get(status, texts[None]).format(label=label)


def dj_playing(state):
    attrs = (state or {}).get("attributes") or {}
    return (state or {}).get("state") == "playing" and attrs.get("source") == "Spotify Connect" \
        and attrs.get("media_playlist") == "DJ"


class AssistSpotifyDJ(hass.Hass):
    def initialize(self):
        self.url = self.args["bridge_url"]
        self.satellites = self.args.get("satellites", {})
        self.rooms = self.args["rooms"]
        self.default_room = self.args.get("default_room", "kitchen")
        self.owner = self.args["owner_entity"]
        self.listen_event(self._on_dj, "assist_spotify_dj")

    def _on_dj(self, event, data, kwargs):
        lang = "da" if data.get("language") == "da" else "en"
        if self.get_state(self.owner) != "home":
            self.log(f"DJ refused: {self.owner} is not home")
            self.fire_event(RESULT_EVENT, speech=REPLIES[lang]["away"])
            return
        room = pick_room(data.get("rooms"), data.get("area_id"), self.rooms, self.default_room)
        if room is None:
            self.fire_event(RESULT_EVENT, speech=REPLIES[lang]["unknown"])
            return
        spec = self.rooms[room]
        status, body = post_dj(self.url, spec["connect"])
        self.log(f"DJ in {room} via {spec['connect']}: bridge {status} {body[:200]}")
        label = spec["label_da"] if lang == "da" else spec["label"]
        self.fire_event(RESULT_EVENT, speech=reply_text(status, label, lang))
        if status == 202:
            self.run_in(self._check, CHECK_EVERY_S, room=room, left=CHECK_FOR_S)

    def _check(self, kwargs):
        room, left = kwargs["room"], kwargs["left"]
        speaker = self.rooms[room]["speaker"]
        if dj_playing(self.get_state(speaker, attribute="all")):
            self.log(f"DJ playing on {speaker}")
            return
        if left <= CHECK_EVERY_S:
            status, body = get_status(self.url)
            self.log(f"DJ not playing on {speaker} after {CHECK_FOR_S} s; bridge {status} {body[:300]}", level="WARNING")
            return
        self.run_in(self._check, CHECK_EVERY_S, room=room, left=left - CHECK_EVERY_S)

