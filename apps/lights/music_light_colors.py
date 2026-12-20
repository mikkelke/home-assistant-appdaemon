"""Colour the living-room and island lights from the album art of the music playing.

Adaptive Lighting (AL) keeps owning brightness and on/off. While a zone shows album colours, only the
``adapt_color`` switch of each coloured light is off, so AL stops recolouring but keeps adapting brightness.
This app never switches a light on or off. With ``brightness_pct`` set, a light it takes also gets that brightness
once (its ``adapt_brightness`` switch is off until release) unless a person had set its brightness. Lamps step
through the palette at a pace from the track tempo (``beats_per_step`` beats per step).

A light is eligible when it is on, its main AL switch is on, its AL sleep mode is off, fire safety is not
active and nobody chose its colour (it is not in AL's ``manual_control_color``). Release (zone not active for
``release_after_s``, helper off, app terminate) turns ``adapt_color`` back on, clears manual control and runs
``adaptive_lighting/apply`` with ``turn_on_lights=False`` so lit lights return to AL colour. A light another
owner took meanwhile (main AL off, sleep mode, fire safety) only gets ``adapt_color`` back on.

AL only checks the axes whose adapt switch is on, so our colour call does not mark manual control while
``adapt_color`` is off; a brightness mark that Hue reporting may still cause is cleared afterwards.
"""

import colorsys
import io
import re
import threading

import appdaemon.plugins.hass.hassapi as hass  # type: ignore

_APPDAEMON_CONFIG = "/conf/appdaemon.yaml"
# spotify:track:<id> (Spotify) or spotify--<instance>://track/<id> (Music Assistant)
_SPOTIFY_TRACK = re.compile(r"^spotify[^:]*:(?://)?track[:/]([A-Za-z0-9]{22})$")


def extract_palette(image_bytes, max_colors=4, min_hue_gap_deg=30, min_saturation_pct=100):
    """Up to ``max_colors`` [hue 0-360, saturation 0-100] colours seeded by the cover; [] for greyscale art.

    Album covers are often muted and warm, which on a lamp reads as Adaptive Lighting's evening orange. The
    cover gives at most two hues; the rest are spread from the dominant hue so the lamps differ visibly.
    """
    from PIL import Image

    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    img.thumbnail((64, 64))
    quant = img.quantize(colors=8)
    pal = quant.getpalette() or []
    ranked = []
    for count, idx in quant.getcolors() or []:
        r, g, b = pal[idx * 3 : idx * 3 + 3]
        h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        if v < 0.12 or s < 0.2:
            continue
        ranked.append((count * s, h * 360.0))
    if not ranked:
        return []
    ranked.sort(reverse=True)

    def far(hue, chosen):
        return all(min(abs(hue - o), 360 - abs(hue - o)) >= min_hue_gap_deg for o in chosen)

    hues = []
    for _score, hue in ranked:
        if far(hue, hues):
            hues.append(hue)
        if len(hues) >= min(2, max_colors):
            break
    seed = hues[0]
    for offset in (180, 45, -45, 120, -120):
        if len(hues) >= max_colors:
            break
        hue = (seed + offset) % 360
        if far(hue, hues):
            hues.append(hue)
    return [[int(round(h)) % 360, int(min_saturation_pct)] for h in hues[:max_colors]]


class MusicLightColors(hass.Hass):
    def initialize(self):
        a = self.args
        self._enabled_entity = a.get("enabled_entity")
        self._fire_entity = a.get("fire_safety_entity")
        self._fire_states = set(a.get("fire_safety_active_states") or [])
        self._release_after_s = float(a.get("release_after_s", 60))
        self._recheck_delay_s = float(a.get("recheck_delay_s", 2))
        self._manual_check_delay_s = float(a.get("manual_check_delay_s", 3))
        self._transition_s = a.get("transition_s", 2)
        self._download_timeout_s = float(a.get("download_timeout_s", 5))
        self._max_image_bytes = int(a.get("max_image_bytes", 5_000_000))
        self._min_sat = int(a.get("saturation_pct", 100))
        self._rotate_every_s = float(a.get("rotate_every_s", 0))
        self._rotate_transition_s = a.get("rotate_transition_s", 5)
        self._brightness_pct = a.get("brightness_pct")
        self._beats_per_step = float(a.get("beats_per_step", 0))
        self._energy_beats = sorted(
            ([float(e), float(b)] for e, b in (a.get("energy_beats_per_step") or [])), reverse=True
        )
        self._step_min_s = float(a.get("step_min_s", 5))
        self._step_max_s = float(a.get("step_max_s", 16))
        self._default_bpm = float(a.get("default_bpm", 110))
        self._tempo_url = a.get("tempo_url")
        self._hard_cut_energy = float(a.get("hard_cut_energy", 2))
        self._auto_off = bool(a.get("auto_off_after_session", False))
        self._max_colors = int(a.get("palette_max_colors", 4))
        self._min_gap = float(a.get("palette_min_hue_gap_deg", 30))

        self._lock = threading.RLock()
        self._zones = {}
        self._light_zone = {}
        self._cfg = {}
        for name, z in (a.get("zones") or {}).items():
            lights = []
            for item in z["lights"]:
                lights.append(item["light"])
                self._cfg[item["light"]] = item
                self._light_zone[item["light"]] = name
            self._zones[name] = {
                "speaker": z["speaker"],
                "lights": lights,
                "picture": None,
                "palette": None,
                "release_timer": None,
                "rotate_timer": None,
                "offset": 0,
                "track": None,
                "step_s": None,
                "energy": None,
            }
        self._taken = set()
        self._palette_cache = {}
        self._tempo_cache = {}

        for name, z in self._zones.items():
            for attr in (None, "entity_picture", "media_content_type", "media_title"):
                kw = {"attribute": attr} if attr else {}
                self.listen_state(self._on_speaker, z["speaker"], zone=name, **kw)
        if self._enabled_entity:
            self.listen_state(self._on_enabled, self._enabled_entity)
        if self._fire_entity:
            self.listen_state(self._on_fire, self._fire_entity)
        for light, cfg in self._cfg.items():
            self.listen_state(self._on_light_on, light, new="on", light=light)
            self.listen_state(self._on_al_main, cfg["al_main"], light=light)
            self.listen_state(self._on_al_sleep, cfg["al_sleep_mode"], light=light)

        with self._lock:
            for name in self._zones:
                self._recover_zone(name)
            for name in self._zones:
                self._evaluate_zone(name)

    def terminate(self):
        with self._lock:
            for name in self._zones:
                self._release_zone(name, "terminate")

    # ---------------------------------------------------------------- state reads

    def _helper_on(self):
        if not self._enabled_entity:
            return True
        return self.get_state(self._enabled_entity) != "off"

    def _fire_active(self):
        if not self._fire_entity:
            return False
        return self.get_state(self._fire_entity) in self._fire_states

    def _speaker_attrs(self, zone):
        sp = self._zones[zone]["speaker"]
        return (
            self.get_state(sp),
            self.get_state(sp, attribute="media_content_type"),
            self.get_state(sp, attribute="entity_picture"),
        )

    def _zone_active(self, zone):
        state, ctype, pic = self._speaker_attrs(zone)
        return bool(state == "playing" and ctype == "music" and pic and self._helper_on())

    def _al_list(self, light, attr):
        val = self.get_state(self._cfg[light]["al_main"], attribute=attr)
        return list(val) if isinstance(val, (list, tuple)) else []

    def _blocked_by_other_owner(self, light):
        cfg = self._cfg[light]
        return (
            self.get_state(cfg["al_main"]) != "on"
            or self.get_state(cfg["al_sleep_mode"]) == "on"
            or self._fire_active()
        )

    def _eligible(self, light):
        cfg = self._cfg[light]
        if self.get_state(light) != "on" or self._blocked_by_other_owner(light):
            return False
        if light in self._taken:
            return True
        if self.get_state(cfg["al_adapt_color"]) != "on":
            return False
        return light not in self._al_list(light, "manual_control_color")

    # ---------------------------------------------------------------- listeners

    def _on_speaker(self, entity, attribute, old, new, kwargs):
        try:
            with self._lock:
                self._evaluate_zone(kwargs["zone"])
        except Exception as e:
            self.log(f"speaker handler failed: {e}", level="ERROR")

    def _on_enabled(self, entity, attribute, old, new, kwargs):
        try:
            with self._lock:
                for name in self._zones:
                    if new == "off":
                        self._release_zone(name, "helper off")
                    else:
                        self._evaluate_zone(name)
        except Exception as e:
            self.log(f"helper handler failed: {e}", level="ERROR")

    def _on_fire(self, entity, attribute, old, new, kwargs):
        try:
            with self._lock:
                if self._fire_active():
                    for light in sorted(self._taken):
                        self._hand_off(light, "fire safety")
                else:
                    for name, z in self._zones.items():
                        for light in z["lights"]:
                            self._schedule_recheck(light)
        except Exception as e:
            self.log(f"fire handler failed: {e}", level="ERROR")

    def _on_light_on(self, entity, attribute, old, new, kwargs):
        self._schedule_recheck(kwargs["light"])

    def _on_al_main(self, entity, attribute, old, new, kwargs):
        light = kwargs["light"]
        try:
            with self._lock:
                if new == "on":
                    self._schedule_recheck(light)
                elif light in self._taken:
                    self._hand_off(light, "main AL off")
        except Exception as e:
            self.log(f"AL main handler failed: {e}", level="ERROR")

    def _on_al_sleep(self, entity, attribute, old, new, kwargs):
        light = kwargs["light"]
        try:
            with self._lock:
                if new == "off":
                    self._schedule_recheck(light)
                elif new == "on" and light in self._taken:
                    self._hand_off(light, "sleep mode on")
        except Exception as e:
            self.log(f"AL sleep handler failed: {e}", level="ERROR")

    def _schedule_recheck(self, light):
        zone = self._light_zone[light]
        if self._zones[zone]["palette"]:
            self.run_in(self._recheck_light, self._recheck_delay_s, light=light)

    def _recheck_light(self, kwargs):
        light = kwargs["light"]
        try:
            with self._lock:
                zone = self._light_zone[light]
                if not self._zone_active(zone) or self._fire_active():
                    return
                palette = self._zones[zone]["palette"]
                if palette:
                    self._colour_light(zone, light, palette)
        except Exception as e:
            self.log(f"recheck failed for {light}: {e}", level="ERROR")

    # ---------------------------------------------------------------- zone lifecycle

    def _evaluate_zone(self, zone):
        z = self._zones[zone]
        if self._zone_active(zone):
            self._cancel_release_timer(zone)
            track = self.get_state(z["speaker"], attribute="media_content_id")
            if track != z["track"]:
                z["track"] = track
                z["step_s"] = None
                z["energy"] = None
                self.run_in(self._tempo_job, 0, zone=zone, track=track)
            pic = self.get_state(z["speaker"], attribute="entity_picture")
            if pic != z["picture"]:
                z["picture"] = pic
                z["palette"] = None
                self.run_in(self._palette_job, 0, zone=zone, picture=pic)
        elif z["picture"] is not None or any(light in self._taken for light in z["lights"]):
            if z["release_timer"] is None:
                z["release_timer"] = self.run_in(self._release_cb, self._release_after_s, zone=zone)

    def _cancel_release_timer(self, zone):
        z = self._zones[zone]
        if z["release_timer"] is not None:
            try:
                self.cancel_timer(z["release_timer"])
            except Exception:
                pass
            z["release_timer"] = None

    def _release_cb(self, kwargs):
        zone = kwargs["zone"]
        try:
            with self._lock:
                self._zones[zone]["release_timer"] = None
                if not self._zone_active(zone):
                    self._release_zone(zone, "music stopped")
                    self._auto_off_if_idle()
        except Exception as e:
            self.log(f"release failed for {zone}: {e}", level="ERROR")

    def _auto_off_if_idle(self):
        """Music lighting is opt-in per session: once no zone plays music and no light is ours, the helper goes off."""
        if not self._auto_off or not self._enabled_entity or self._taken:
            return
        for name in self._zones:
            state, ctype, _pic = self._speaker_attrs(name)
            if state == "playing" and ctype == "music":
                return
        if self.get_state(self._enabled_entity) == "on":
            self.turn_off(self._enabled_entity)
            self.log("music stopped everywhere, music lighting switched off until next time")

    def _palette_job(self, kwargs):
        zone, pic = kwargs["zone"], kwargs["picture"]
        try:
            if pic in self._palette_cache:
                palette = self._palette_cache[pic]
            else:
                palette = extract_palette(
                    self._fetch_image(pic), self._max_colors, self._min_gap, self._min_sat
                )
                self._palette_cache[pic] = palette
        except Exception as e:
            self.log(f"album art unusable for {zone}: {e}", level="WARNING")
            with self._lock:
                if self._zones[zone]["picture"] == pic:
                    self._zones[zone]["picture"] = None
            return
        try:
            with self._lock:
                z = self._zones[zone]
                if z["picture"] != pic or not self._zone_active(zone):
                    return
                z["palette"] = palette
                if not palette:
                    self.log(f"zone={zone} no usable colour in album art, AL colour kept")
                    self._release_zone(zone, "no usable colour", keep_picture=True)
                    return
                if self._fire_active():
                    return
                z["offset"] = 0
                for light in z["lights"]:
                    self._colour_light(zone, light, palette)
                self._schedule_rotate(zone)
        except Exception as e:
            self.log(f"apply failed for {zone}: {e}", level="ERROR")

    def _schedule_rotate(self, zone):
        z = self._zones[zone]
        self._cancel_rotate_timer(zone)
        step = self._step_s(zone)
        if step > 0 and z["palette"] and len(z["palette"]) > 1:
            z["rotate_timer"] = self.run_in(self._rotate_cb, step, zone=zone)

    def _step_s(self, zone):
        if self._beats_per_step <= 0:
            return self._rotate_every_s
        step = self._zones[zone]["step_s"]
        if step is None:
            step = self._step_for_bpm(self._default_bpm)
        return step

    def _step_for_bpm(self, bpm, energy=None):
        beats = self._beats_per_step
        if energy is not None:
            for min_energy, b in self._energy_beats:
                if energy >= min_energy:
                    beats = b
                    break
        return max(self._step_min_s, min(self._step_max_s, beats * 60.0 / bpm))

    def _tempo_job(self, kwargs):
        zone, track = kwargs["zone"], kwargs["track"]
        bpm, energy, source = None, None, "default"
        try:
            bpm, energy = self._lookup_features(track)
            if bpm:
                source = "reccobeats"
        except Exception as e:
            self.log(f"tempo lookup failed for {track}: {e}", level="WARNING")
        with self._lock:
            z = self._zones[zone]
            if z["track"] != track:
                return
            z["energy"] = energy
            z["step_s"] = self._step_for_bpm(bpm or self._default_bpm, energy)
            self.log(
                f"tempo zone={zone} track={track} bpm={bpm} energy={energy} step={z['step_s']:.1f}s source={source}"
            )

    def _lookup_features(self, track):
        """(bpm, energy 0-1) for a Spotify track, either None when unknown."""
        m = _SPOTIFY_TRACK.search(str(track or ""))
        if not self._tempo_url or not m:
            return None, None
        sid = m.group(1)
        if sid in self._tempo_cache:
            return self._tempo_cache[sid]
        import requests

        resp = requests.get(
            self._tempo_url,
            params={"ids": sid},
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            timeout=self._download_timeout_s,
        )
        resp.raise_for_status()
        content = resp.json().get("content") or []
        row = content[0] if content else {}
        bpm = float(row["tempo"]) if row.get("tempo") else None
        if bpm is not None and not 40 <= bpm <= 250:
            bpm = None
        energy = float(row["energy"]) if row.get("energy") is not None else None
        self._tempo_cache[sid] = (bpm, energy)
        return bpm, energy

    def _rotate_transition(self, zone):
        if self._beats_per_step <= 0:
            return self._rotate_transition_s
        energy = self._zones[zone]["energy"]
        if energy is not None and energy >= self._hard_cut_energy:
            return 0
        return round(self._step_s(zone) * 0.8, 1)

    def _cancel_rotate_timer(self, zone):
        z = self._zones[zone]
        if z["rotate_timer"] is not None:
            try:
                self.cancel_timer(z["rotate_timer"])
            except Exception:
                pass
            z["rotate_timer"] = None

    def _rotate_cb(self, kwargs):
        zone = kwargs["zone"]
        try:
            with self._lock:
                z = self._zones[zone]
                z["rotate_timer"] = None
                palette = z["palette"]
                if not palette or not self._zone_active(zone) or self._fire_active():
                    return
                z["offset"] = (z["offset"] + 1) % len(palette)
                for light in z["lights"]:
                    if light in self._taken:
                        self._colour_light(zone, light, palette, self._rotate_transition(zone), quiet=True)
                self._schedule_rotate(zone)
        except Exception as e:
            self.log(f"rotate failed for {zone}: {e}", level="ERROR")

    def _fetch_image(self, url):
        import requests

        headers = {}
        if url.startswith("/"):
            base, token = self._ha_credentials()
            if not token:
                raise RuntimeError(f"no HA token found in {_APPDAEMON_CONFIG}")
            url = base.rstrip("/") + url
            headers["Authorization"] = f"Bearer {token}"
        with requests.get(url, headers=headers, timeout=self._download_timeout_s, stream=True) as resp:
            resp.raise_for_status()
            data = resp.raw.read(self._max_image_bytes + 1, decode_content=True)
        if len(data) > self._max_image_bytes:
            raise RuntimeError("image too large")
        return data

    def _ha_credentials(self):
        """ha_url and token from AppDaemon's own HASS plugin section; the token is never logged."""
        ha_url = self.args.get("ha_url")
        token = None
        try:
            with open(_APPDAEMON_CONFIG) as f:
                for line in f:
                    s = line.strip()
                    if token is None and s.startswith("token:"):
                        token = s.split("token:", 1)[1].strip()
                    elif ha_url is None and s.startswith("ha_url:"):
                        ha_url = s.split("ha_url:", 1)[1].strip()
        except Exception as e:
            self.log(f"could not read {_APPDAEMON_CONFIG}: {e}", level="WARNING")
        return (ha_url or "http://localhost:8123"), token

    # ---------------------------------------------------------------- colouring

    def _colour_light(self, zone, light, palette, transition=None, quiet=False):
        z = self._zones[zone]
        if light in self._taken and self._blocked_by_other_owner(light):
            self._hand_off(light, "other owner")
            return
        if not self._eligible(light):
            return
        cfg = self._cfg[light]
        idx = (z["lights"].index(light) + z["offset"]) % len(palette)
        hs = list(palette[idx])
        was_manual_brightness = light in self._al_list(light, "manual_control_brightness")
        extra = {}
        if light not in self._taken:
            self.turn_off(cfg["al_adapt_color"])
            if self._brightness_pct and not was_manual_brightness:
                self.turn_off(cfg["al_adapt_brightness"])
                extra["brightness_pct"] = self._brightness_pct
            self._taken.add(light)
        self.turn_on(
            light, hs_color=hs, transition=self._transition_s if transition is None else transition, **extra
        )
        if not quiet:
            title = self.get_state(z["speaker"], attribute="media_title")
            self.log(f"apply zone={zone} track={title!r} {light} -> hs={hs}")
        self.run_in(
            self._clear_brightness_mark,
            self._manual_check_delay_s,
            light=light,
            was_manual=was_manual_brightness,
        )

    def _clear_brightness_mark(self, kwargs):
        light = kwargs["light"]
        try:
            with self._lock:
                if kwargs["was_manual"] or light not in self._taken:
                    return
                if light in self._al_list(light, "manual_control_brightness"):
                    self.call_service(
                        "adaptive_lighting/set_manual_control",
                        entity_id=self._cfg[light]["al_main"],
                        lights=[light],
                        manual_control=False,
                    )
        except Exception as e:
            self.log(f"clearing AL brightness mark failed for {light}: {e}", level="ERROR")

    def _hand_off(self, light, why):
        """Another owner has the light: give AL colour adaptation back and stop touching it."""
        self._taken.discard(light)
        self._adapt_back_on(light)
        self.log(f"release {light}: {why}, AL adaptation back on")

    def _adapt_back_on(self, light):
        cfg = self._cfg[light]
        self.turn_on(cfg["al_adapt_color"])
        if cfg.get("al_adapt_brightness") and self.get_state(cfg["al_adapt_brightness"]) == "off":
            self.turn_on(cfg["al_adapt_brightness"])

    def _release_light(self, light, why):
        cfg = self._cfg[light]
        self._taken.discard(light)
        self._adapt_back_on(light)
        if self._blocked_by_other_owner(light):
            self.log(f"release {light}: {why}, other owner has it, adapt_color back on")
            return
        self.call_service(
            "adaptive_lighting/set_manual_control",
            entity_id=cfg["al_main"],
            lights=[light],
            manual_control=False,
        )
        self.call_service(
            "adaptive_lighting/apply",
            entity_id=cfg["al_main"],
            lights=[light],
            turn_on_lights=False,
        )
        self.log(f"release {light}: {why}, AL colour and brightness restored")

    def _release_zone(self, zone, why, keep_picture=False):
        z = self._zones[zone]
        self._cancel_release_timer(zone)
        self._cancel_rotate_timer(zone)
        for light in z["lights"]:
            if light in self._taken:
                try:
                    self._release_light(light, why)
                except Exception as e:
                    self.log(f"release failed for {light}: {e}", level="ERROR")
        if not keep_picture:
            z["picture"] = None
            z["palette"] = None

    def _recover_zone(self, zone):
        """Crash recovery: adapt_color left off by an earlier run is ours; release it unless the zone plays."""
        active = self._zone_active(zone)
        for light in self._zones[zone]["lights"]:
            cfg = self._cfg[light]
            adapt_brightness = cfg.get("al_adapt_brightness")
            if self.get_state(cfg["al_adapt_color"]) == "off" or (
                adapt_brightness and self.get_state(adapt_brightness) == "off"
            ):
                self._taken.add(light)
                if not active:
                    self._release_light(light, "recovery")
