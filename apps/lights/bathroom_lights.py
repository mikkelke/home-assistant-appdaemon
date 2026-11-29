from datetime import datetime

import appdaemon.plugins.hass.hassapi as hass # type: ignore

import cover_util
import lighting_actions
import room_state_darkness

class BathroomLights(hass.Hass):
    """
    Simple bathroom lighting with presence-based control.
    
    Main Logic:
      - No presence -> all lights OFF
      - Presence + dark + sleep mode -> no auto-on (use manual switch)
      - Presence + dark -> all lights ON
      - Presence + bright -> turn off main lights (sun is sufficient; bath spot still handles dark corner)
    
    Key principle: Dark = auto-on, Bright = auto-off (matches family room / claudias room).
    Bath spot remains active in bright mode for the darker shower corner.
    
    Bath Sub-Logic (for the darker shower corner):
      - Bath presence + room is bright -> bath spot ON (corner is darker than rest)
      - Bath presence lost + room is bright -> bath spot OFF
      - Room is dark -> bath spot follows main lights (part of all_spots_group)
    
    Switch is independent toggle.
    Uses centralized darkness calculator for consistency.

    Why the lights are as they are is published as reason_sensor (state: one plain sentence,
    attribute at), so the voice assistant can answer "why is the light off?". It changes only
    when the app acts or holds back; it is republished every 10 min because a set_state
    sensor does not survive a Home Assistant restart.
    """

    def initialize(self):
        # --- Configuration ---
        self.all_spots_group = self.args.get("all_spots_group")
        self.main_5_spots_group = self.args.get("main_5_spots_group")
        self.bath_spot_light = self.args.get("bath_spot_light")
        self.adaptive_lighting_switch = self.args.get("adaptive_lighting_switch")
        self.adaptive_brightness_switch = self.args.get("adaptive_brightness_switch")
        self.adaptive_color_switch = self.args.get("adaptive_color_switch")
        self.appdaemon_user_id = self.args.get("appdaemon_user_id")
        self._adaptive_handoff = None

        self.raw_pir_sensor = self.args.get("raw_pir_sensor")
        self.bathroom_door_sensor = self.args.get("bathroom_door_sensor")
        self.specific_bath_presence_entity = self.args.get("specific_bath_presence_entity")

        self.switch_device_id = self.args.get("switch_device_id") 
        # Centralized, human-readable room state published by darkness_calculator
        self.room_state_text_entity = self.args.get("room_state_text_entity", "sensor.room_state_bathroom")
        self.darkness_confirmed_sensor = self.args.get("darkness_confirmed_sensor_entity")
        self.mikkel_sleep_entity = self.args.get("mikkel_sleep_entity")
        self.bedroom_blind_entity = self.args.get("bedroom_blind_entity")
        # A closed bedroom blind is a sleep proxy; threshold handles 99% low-battery park.
        self.blind_closed_threshold = int(self.args.get("blind_closed_threshold", 95))
        # Global mechanism: per-room manual override pauses ALL automatic light actions
        self.manual_override_entity = self.args.get("manual_override_boolean")

        if not all([self.all_spots_group, self.main_5_spots_group, self.bath_spot_light,
                    self.raw_pir_sensor, self.specific_bath_presence_entity,
                    self.switch_device_id,
                    self.mikkel_sleep_entity]):
            self.error("One or more critical entities are missing. App may not function correctly.")

        # Logging configuration
        self.log_level = self.args.get("verbosity_level", "normal")

        self._last_off_is_dark = None

        self.reason_sensor = self.args.get("reason_sensor", "sensor.bathroom_lights_reason")
        self._reason = None
        self._reason_at = None
        try:
            if self.get_state(self.reason_sensor) not in (None, "unknown", "unavailable"):
                self._reason = self.get_state(self.reason_sensor)
                self._reason_at = self.get_state(self.reason_sensor, attribute="at")
        except Exception:
            pass
        self.run_every(self._republish_reason, "now+10", 600)

        # --- Listeners ---
        if self.switch_device_id:
            self.listen_event(self._on_switch_event,
                              "zwave_js_value_notification",
                              device_id=self.switch_device_id,
                              command_class=91,
                              property_key="001",
                              value="KeyPressed")

        if self.specific_bath_presence_entity:
            self.listen_state(self._on_bath_presence_change, self.specific_bath_presence_entity)

        if self.raw_pir_sensor:
            self.listen_state(
                self._on_raw_pir_on,
                self.raw_pir_sensor,
                new="on",
            )
            self.listen_state(self._on_raw_pir_off, self.raw_pir_sensor, new="off")

        if self.bathroom_door_sensor:
            self.listen_state(
                self._on_bathroom_door_open,
                self.bathroom_door_sensor,
                old="off",
                new="on",
            )

        lighting_actions.register_room_state_push_listeners(
            self,
            self._on_room_state_push,
            room_state_entity=self.room_state_text_entity,
            darkness_sensor=self.darkness_confirmed_sensor,
        )

        if self.manual_override_entity:
            self.listen_state(self._on_manual_override_change, self.manual_override_entity)

        if self.adaptive_lighting_switch and self.appdaemon_user_id:
            self.listen_event(self._on_group_brightness, "call_service", domain="light", service="turn_on")

        self.run_in(lambda _: self._on_room_state_push(None, None, None, None, {}), 5)
        self.log("Bathroom: App initialized", level="INFO")

    def _initial_check(self, kwargs=None):
        """Initial state check on startup."""
        self._evaluate_main_lights("INITIAL_CHECK")
        self._evaluate_bath_spot("INITIAL_CHECK")

    def _lighting_decisions(self, trigger: str = ""):
        sensor = self.darkness_confirmed_sensor
        on_d = room_state_darkness.evaluate_auto_on(
            self,
            self.room_state_text_entity,
            default_dark=True,
            darkness_sensor=sensor,
        )
        off_d = room_state_darkness.evaluate_auto_off(
            self,
            self.room_state_text_entity,
            default_dark=True,
            darkness_sensor=sensor,
        )
        if trigger == "PIR_PRESENCE_ON" and not on_d.is_dark:
            self.log(
                f"Bathroom: {room_state_darkness.format_decision_log(on_d)} - skip auto-on",
                level="INFO",
            )
        return on_d, off_d

    def _is_local_occupied(self) -> bool | None:
        """Bathroom occupancy based only on bathroom sensors (no shared-zone occupancy)."""
        states = []
        for entity in (self.raw_pir_sensor, self.specific_bath_presence_entity):
            try:
                state = self.get_state(entity) if entity else None
            except Exception:
                state = None
            if state == "on":
                return True
            states.append(state)
        return False if all(state == "off" for state in states) else None

    def _is_bright_fast(self, trigger: str, off_decision) -> bool:
        """
        Fast bright decision for bath-spot-only logic.

        We keep strict confirmed-bright for global main-light auto-off, but allow
        pending_target=bright as a quick hint for motion/door triggers so bath
        corner light can react without waiting for full confirmation.
        """
        if not off_decision.is_dark:
            return True
        if trigger not in ("PIR_ON", "DOOR_OPEN", "BATH_PRESENCE_CHANGE"):
            return False
        try:
            pending = self.get_state(self.room_state_text_entity, attribute="pending_target")
            if isinstance(pending, str) and pending.lower() == "bright":
                if self.log_level == "debug":
                    self.log(
                        "Bathroom: Using pending_target=bright for fast bath-spot decision",
                        level="DEBUG",
                    )
                return True
        except Exception:
            pass
        return False

    def _on_switch_event(self, event_name, data, kwargs):
        """Handle manual switch press - independent toggle."""
        self.log("Bathroom: Switch pressed - toggling all lights", level="INFO")
        if self.get_state(self.all_spots_group) == "on":
            self._turn_off_all()
        else:
            self._turn_on_all()
        self._set_reason("Someone pressed the bathroom wall switch.")

    def _on_bath_presence_change(self, entity, attribute, old, new, kwargs):
        """Handle bath area presence - SUB-LOGIC only for bath spot."""
        self._evaluate_bath_spot("BATH_PRESENCE_CHANGE")

    def _on_raw_pir_on(self, entity, attribute, old, new, kwargs):
        """Fast path: PIR on before ``room_state`` push (calculator may lag). Dark/bright still from push."""
        self._evaluate_main_lights("PIR_ON")
        self._evaluate_bath_spot("PIR_ON")

    def _on_raw_pir_off(self, entity, attribute, old, new, kwargs):
        """Includes recovery to known absence, even if the room-state label is unchanged."""
        self._evaluate_main_lights("PIR_OFF")
        self._evaluate_bath_spot("PIR_OFF")

    def _on_bathroom_door_open(self, entity, attribute, old, new, kwargs):
        """Entering from bedroom - lights should not wait on ``room_state`` alone."""
        self._evaluate_main_lights("DOOR_OPEN")
        self._evaluate_bath_spot("DOOR_OPEN")

    def _on_room_state_push(self, entity, attribute, old, new, kwargs):
        try:
            _, off_d = self._lighting_decisions(attribute or "state")
            if self._last_off_is_dark is not None and off_d.is_dark != self._last_off_is_dark:
                self.log(
                    f"Bathroom: Room is {'dark' if off_d.is_dark else 'bright'} [{off_d.rule}]",
                    level="INFO",
                )
            self._last_off_is_dark = off_d.is_dark
            self._evaluate_main_lights(attribute or "state")
            self._evaluate_bath_spot(attribute or "state")
        except Exception as e:
            self.log(f"Bathroom: room_state push: {e}", level="ERROR")

    # ─────────────────────────────────────────────────────────────
    # MAIN LOGIC - Simple decision tree (like family room)
    # ─────────────────────────────────────────────────────────────
    
    def _evaluate_main_lights(self, trigger="UNKNOWN"):
        """
        Main lighting decision tree - simple and stable.

        Decision:
          - No presence -> lights OFF
          - Presence + dark + sleep mode -> no auto-on of mains (manual switch if needed)
          - Presence + dark -> all lights ON
          - Presence + bright -> mains OFF when on (natural light sufficient); bath spot
            may still turn on separately for the shower corner via _evaluate_bath_spot

        Bright/dark from darkness_calculator (``sensor.room_state_*`` / ``sensor.darkness_*``).

        We do not auto-on mains when already bright. When the room becomes bright while
        someone is present and mains were on, mains go off; corner lighting is handled
        by bath-spot logic, not by keeping all spots on.
        """
        try:
            if lighting_actions.manual_override_active(self, self.manual_override_entity):
                self._set_reason("Automatic bathroom lighting is paused by its manual override.")
                return
            sleep_why = self._sleep_reason()
            lights_on = self._are_any_lights_on()
            occupied = self._is_local_occupied()
            if trigger in ("PIR_ON", "DOOR_OPEN"):
                occupied = True
            if occupied is None:
                return
            action = lighting_actions.apply_global_lighting(
                self,
                room_state_entity=self.room_state_text_entity,
                darkness_sensor=self.darkness_confirmed_sensor,
                default_dark=True,
                lights_on=lights_on,
                turn_on=self._turn_on_all,
                turn_off=self._turn_off_all,
                occupied=occupied,
                block_auto_on=sleep_why is not None,
                log_fn=lambda m: self.log(f"Bathroom: {m}", level="INFO"),
                # Bright shutoff targets mains only: the bath spot is the bath
                # sub-logic's to manage, and killing it here strands the shower
                # corner dark (all-group off + stale-state read skips the re-on).
                bright_lights_on=self.get_state(self.main_5_spots_group) == "on",
                turn_off_bright=self._turn_off_mains,
            )
            reason = action_reason(action, lights_on, sleep_why)
            if reason:
                self._set_reason(reason)
        except Exception as e:
            self.log(f"Error in main light evaluation: {e}", level="ERROR")

    # ─────────────────────────────────────────────────────────────
    # BATH SUB-LOGIC - For the darker shower corner when room is bright
    # ─────────────────────────────────────────────────────────────
    
    def _evaluate_bath_spot(self, trigger="UNKNOWN"):
        # Global mechanism: manual override pauses the bath-spot sub-logic too
        if lighting_actions.manual_override_active(self, self.manual_override_entity):
            return
        """
        Bath spot sub-logic - for the darker shower corner.
        
        Purpose: The shower corner is darker than the rest of the bathroom.
        When the room is bright (sunny) and main lights are off, someone in
        the shower still needs the bath spot for adequate light.
        
        When room is dark: bath spot is part of all_spots_group, follows main lights.
        When room is bright: bath spot provides light for the darker corner.
        """
        try:
            # Check if someone is in the bath/shower area
            bath_state = self.get_state(self.specific_bath_presence_entity)
            if bath_state not in ("on", "off"):
                return
            bath_presence = bath_state == "on"
            
            _, off_d = self._lighting_decisions(trigger)
            is_bright = self._is_bright_fast(trigger, off_d)
            
            # Check if main lights are on
            main_lights_on = self.get_state(self.main_5_spots_group) == "on"
            
            # Check current bath spot state
            bath_spot_on = self.get_state(self.bath_spot_light) == "on"
            
            # Only manage bath spot independently when room is bright
            # When dark, bath spot follows main lights (part of all_spots_group)
            if is_bright and not main_lights_on:
                # Room is bright, main lights are off
                if bath_presence:
                    # Someone in shower corner -> need bath spot (corner is darker)
                    if not bath_spot_on:
                        self.log("Bathroom: Bath spot ON (bright room, dark corner)", level="INFO")
                        self.turn_on(self.bath_spot_light)
                else:
                    # No one in shower corner -> turn off bath spot
                    if bath_spot_on:
                        self.log("Bathroom: Bath spot OFF (no bath presence)", level="INFO")
                        self.turn_off(self.bath_spot_light)
            # When dark or main lights on: bath spot follows main lights (group handles it)
            
        except Exception as e:
            self.log(f"Error in bath spot evaluation: {e}", level="ERROR")

    # ─────────────────────────────────────────────────────────────
    # HELPER METHODS
    # ─────────────────────────────────────────────────────────────
    
    def _turn_on_all(self):
        """Turn on all six spots with one Zigbee group command."""
        self._cancel_adaptive_handoff()
        try:
            targets, settings = self._group_turn_on_settings()
        except Exception as e:
            self.log(f"Could not read adaptive lighting settings: {e}", level="WARNING")
            targets, settings = [], {}

        try:
            self.turn_on(self.all_spots_group, **settings)
            if targets and settings:
                self._adaptive_handoff = self.run_in(
                    self._resume_adaptive_lighting, 1.5, lights=targets, settings=settings,
                )
        except Exception as e:
            self.log(f"Error turning on lights: {e}", level="ERROR")

    def _on_group_brightness(self, event_name, data, kwargs):
        """A six-spot group adjustment must pause AL on the two targets it actually adapts."""
        command = data.get("service_data", {})
        targets = command.get("entity_id") or []
        if isinstance(targets, str):
            targets = [targets]
        if self.all_spots_group not in targets:
            return
        context = (data.get("metadata") or {}).get("context") or {}
        if context.get("user_id") == self.appdaemon_user_id:
            return  # Our own presence/wall-switch turn-on seeds AL's current settings.
        brightness = command.get("brightness", command.get("brightness_pct"))
        if not isinstance(brightness, (float, int)) or brightness <= 0:
            return
        if self.get_state(self.adaptive_lighting_switch) != "on":
            return
        self._cancel_adaptive_handoff()
        self.call_service(
            "adaptive_lighting/set_manual_control", entity_id=self.adaptive_lighting_switch,
            lights=[self.main_5_spots_group, self.bath_spot_light], manual_control=True,
        )
        self.log("Bathroom: holding the requested group brightness until the spots turn off")

    def _group_turn_on_settings(self):
        if not self.adaptive_lighting_switch:
            return [], {}
        adaptive = self.get_state(self.adaptive_lighting_switch, attribute="all") or {}
        if adaptive.get("state") != "on":
            return [], {}
        attrs = adaptive.get("attributes", {})
        settings = {}
        brightness_pct = attrs.get("brightness_pct")
        if (
            isinstance(brightness_pct, (int, float)) and 0 < brightness_pct <= 100
            and self.adaptive_brightness_switch
            and self.get_state(self.adaptive_brightness_switch) == "on"
        ):
            settings["brightness"] = max(1, round(brightness_pct * 255 / 100))
        kelvin = attrs.get("color_temp_kelvin")
        if (
            isinstance(kelvin, (int, float)) and 1000 <= kelvin <= 10000
            and self.adaptive_color_switch
            and self.get_state(self.adaptive_color_switch) == "on"
        ):
            group = self.get_state(self.all_spots_group, attribute="all") or {}
            limits = group.get("attributes", {})
            warmest = limits.get("min_color_temp_kelvin") or kelvin
            coolest = limits.get("max_color_temp_kelvin") or max(warmest, kelvin)
            settings["color_temp_kelvin"] = round(min(coolest, max(warmest, kelvin)))
        manual = attrs.get("manual_control") or []
        targets = [
            light for light in (self.main_5_spots_group, self.bath_spot_light)
            if light not in manual and self.get_state(light) == "off"
        ]
        return targets, settings

    def _resume_adaptive_lighting(self, kwargs):
        self._adaptive_handoff = None
        adaptive = self.get_state(self.adaptive_lighting_switch, attribute="all") or {}
        if adaptive.get("state") != "on":
            return
        manual = adaptive.get("attributes", {}).get("manual_control") or []
        lights = []
        for light in kwargs["lights"]:
            state = self.get_state(light, attribute="all") or {}
            if light not in manual or state.get("state") != "on":
                continue
            attrs = state.get("attributes", {})
            # Release only the flags caused by the group command. Zigbee can round
            # brightness and reports color temperature in whole mireds.
            if all(
                isinstance(attrs.get(key), (int, float))
                and abs(attrs[key] - value) <= (2 if key == "brightness" else 12)
                for key, value in kwargs["settings"].items()
            ):
                lights.append(light)
        if lights:
            self.call_service(
                "adaptive_lighting/set_manual_control",
                entity_id=self.adaptive_lighting_switch, lights=lights, manual_control=False,
            )

    def _cancel_adaptive_handoff(self):
        if self._adaptive_handoff is not None:
            self.cancel_timer(self._adaptive_handoff)
            self._adaptive_handoff = None

    def _turn_off_all(self):
        """Turn off all bathroom lights."""
        self._cancel_adaptive_handoff()
        try:
            self.turn_off(self.all_spots_group)
        except Exception as e:
            self.log(f"Error turning off lights: {e}", level="ERROR")

    def _turn_off_mains(self):
        """Bright auto-off: the 5 main spots go off; the shower spot stays only while
        someone is in the shower cabin, otherwise all 6 go off together."""
        try:
            if self.get_state(self.specific_bath_presence_entity) == "on":
                self.turn_off(self.main_5_spots_group)
            else:
                self._turn_off_all()
        except Exception as e:
            self.log(f"Error turning off main lights: {e}", level="ERROR")

    def _are_any_lights_on(self) -> bool:
        """Check if any bathroom lights are on."""
        try:
            if self.get_state(self.main_5_spots_group) == "on":
                return True
            if self.get_state(self.bath_spot_light) == "on":
                return True
        except Exception:
            pass
        return False

    def _sleep_reason(self) -> str | None:
        """Why auto-on is held back for a sleeper in the bedroom, or None."""
        try:
            if self.get_state(self.mikkel_sleep_entity) == "on":
                return "Mikkel's sleep mode is on"
            # Bedroom blind closed = sleep proxy (threshold-based; 99% low-battery park counts)
            if cover_util.is_closed(
                self, self.bedroom_blind_entity, threshold=self.blind_closed_threshold
            ):
                return "the bedroom blind is down, which the house takes as someone sleeping"
        except Exception:
            pass
        return None

    def _set_reason(self, text):
        if text == self._reason:
            return
        self._reason = text
        self._reason_at = datetime.now().astimezone().isoformat(timespec="seconds")
        self._republish_reason({})

    def _republish_reason(self, kwargs):
        if not self._reason:
            return
        try:
            self.set_state(self.reason_sensor, state=self._reason[:255],
                           attributes={"friendly_name": "Bathroom lights reason", "at": self._reason_at},
                           replace=True)
        except Exception as e:
            self.log(f"Bathroom: reason publish failed: {e}", level="WARNING")


    def _on_manual_override_change(self, entity, attribute, old, new, kwargs):
        """Global mechanism: manual override toggle - pause/resume automatic lighting.

        On clearing, only re-evaluate an EMPTY room (cleanup: lights left burning) - while
        someone is in it, an instant re-evaluate would rearrange a scene the human just
        hand-set (the 12 h timeout can expire mid-shower). Occupied rooms resume automatic
        control on the next natural trigger instead. Same rule as bedroom_lights."""
        if new == "on":
            self.log("Bathroom: manual override ON - automatic lighting paused", level="INFO")
        elif new == "off":
            try:
                occupied = self._is_local_occupied()
            except Exception:
                occupied = True  # fail toward not touching the lights
            if occupied is not False:
                self.log("Bathroom: manual override OFF - room occupied, resuming on next trigger", level="INFO")
            else:
                self.log("Bathroom: manual override OFF - resuming automatic lighting", level="INFO")
                self._evaluate_main_lights("OVERRIDE_CLEARED")
                self._evaluate_bath_spot("OVERRIDE_CLEARED")


def action_reason(action, lights_were_on, sleep_why):
    """The sentence for an apply_global_lighting action, or None when nothing changed."""
    if action == "on_dark":
        return "Turned on because someone came in and it is dark."
    if action == "off_vacant":
        return "Turned off because nobody is in the bathroom." if lights_were_on else None
    if action == "off_bright":
        return "Main lights turned off because there is enough daylight."
    if action == "noop_bright":
        return "Left off because there is enough daylight."
    if action == "blocked":
        if lights_were_on:
            return None
        return (f"Not turned on by itself because {sleep_why}, so it does not wake the sleeper. "
                "The wall switch turns it on.")
    return None
