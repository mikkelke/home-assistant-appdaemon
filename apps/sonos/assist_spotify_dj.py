"""AssistSpotifyDJ - start Spotify's DJ on a house Sonos by voice.

The intent fires `assist_spotify_dj` with the satellite's area id and the rooms asked for (a
music_rooms value, "living_room,kitchen,dining_room" for the family room). The app picks one room,
asks the bridge on the Acer to start the DJ there, and answers at once with `assist_spotify_dj_result`
{speech}. The bridge needs ~15-25 s, so the result is checked afterwards on the room's Sonos and only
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


def reply_text(status, label):
    if status == 202:
        return f"Starting Spotify DJ in {label}."
    if status == 409:
        return "Spotify DJ is already starting."
    if status == 0:
        return "The Spotify phone cannot be reached."
    return "Spotify DJ could not start."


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
        self.listen_event(self._on_dj, "assist_spotify_dj")

    def _on_dj(self, event, data, kwargs):
        room = pick_room(data.get("rooms"), data.get("area_id"), self.rooms, self.default_room)
        if room is None:
            self.fire_event(RESULT_EVENT, speech="Spotify DJ can play in the family room, bathroom, bedroom or guest bathroom.")
            return
        spec = self.rooms[room]
        status, body = post_dj(self.url, spec["connect"])
        self.log(f"DJ in {room} via {spec['connect']}: bridge {status} {body[:200]}")
        self.fire_event(RESULT_EVENT, speech=reply_text(status, spec["label"]))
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

