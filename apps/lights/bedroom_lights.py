import appdaemon.plugins.hass.hassapi as hass  # type: ignore

import datetime
import time

import cover_util
import lighting_actions
import room_active_read  # apps/presence - AppDaemon puts every app dir on sys.path
import room_state_darkness

OFF_VERIFY_SEC = 3
CEILING_REPORT_SEC = 5


class BedroomLights(hass.Hass):
    """
    Bedroom lighting with occupancy-based auto control.

    Effective occupancy (gate only - does not bypass bright shutoff, sleep mode, or blind-closed):
      the unified ``binary_sensor.bedroom_active`` primitive (room_active_read.active, FP300 +
      PIR channel + Withings mats + ESPHome strip unioned with a 15s settle-off - see
      room_active.py/room_active.yaml) OR any ``bedroom_presence_extra`` OR bathroom PIR (when
      bathroom door open) OR an active bed-light session (see below). A missing/stale read from
      the primitive biases toward True (occupied), never toward False - see _get_bedroom_presence.

      A bathroom-door CLOSE that would drop occupancy to zero (the door-open bathroom-PIR
      path was the only thing propping it up) gets ``bathroom_door_close_grace_sec`` before
      the lights actually go out - the room-active primitive gets a moment to confirm you're
      still in the bedroom (you may have just shut the door for privacy without leaving). A
      real exit still ends up dark, just a few seconds later. See _on_bathroom_door_change /
      _arm_vacancy_grace. (user-reported 2026-08-20: 4 same-second false-negatives observed
      08-19, each closing the door instantly killed both lights.)

    Brightness: ``room_state_darkness`` (see LIGHTING_STANDARD.md) - refreshed every evaluation.

    Opening the bedroom door can light the ceiling while the room is vacant. The door
    grants a short grace period for motion to take over and does not count as occupancy.

    Bed-light session (bed vs ceiling): a debounced latch, ``self._session``, mirrored to the
    HA helper ``bed_session_entity`` (single source of truth across app restarts/reloads, also
    read by ``wakeup_bedroom`` for the wake-ramp hand-off). Withings bedside sensors and the
    ESPHome strip (``withings_in_bed_entities``) are read directly here (not through the zone
    primitive - this decision wants the bed specifically, not the room, same as
    smart_cooling.yaml/bed_presence_compare.yaml) and used ONLY for their reliable ON edge to
    START a session - their OFF edge is ignored forever (the mats miss getting-up far too often
    to trust for ending one). A session also starts on sleep-mode ON, or on a manual bed-light-on
    while the room is dark.

    It ends once ``_get_bedroom_presence()`` (the room-active primitive) has read "not present"
    continuously for ``session_exit_debounce_sec`` (300s) while sleep mode is not active - the
    exit timer is armed on presence-off (or immediately at session-start if presence is already
    off, see ``_enter_session``/``_reconcile_session``) and cancelled the instant presence
    returns, so someone moving around the bed (a witness briefly clearing) never flips the room
    to ceiling lights. Because the primitive already unions the bed witnesses in with FP300/PIR,
    presence itself cannot read "off" while a bed witness is asserting - a live-witness hold on
    top of the exit timer (as bedroom_lights carried standalone through 2026-08-31, before the
    room-active primitive existed) would now be checking a condition the union has already ruled
    out, so there is no separate hold/cap mechanism here any more. No other witness is needed on
    top of the primitive - any real movement re-triggers it reliably.

    Restart-safe: ``_reconcile_session`` rebuilds ``self._session`` on init from
    Withings/sleep-mode/the persisted helper + the room-active primitive's ``last_changed`` epoch
    (same pattern as ``manual_override_timeout``), before the first light evaluation runs, and
    arms the exit timer immediately if the rebuilt session starts with the primitive already not
    asserting (same reasoning as ``_enter_session``).

    Truth table (after the vacant/occupied gate):
      - No effective occupancy -> all lights OFF
      - Occupied + bright -> bed + ceiling OFF
      - Occupied + dark + Close-again wake snooze -> no auto-on or light transfer
      - Occupied + dark + bed session + original ceiling still on -> ceiling OFF, bed ON
        (applies even under sleep mode / blind closed below - an ALREADY-LIT room
        follows you to bed; this re-points existing light, it never conjures new
        light in a dark/private room - see _evaluate_lights)
      - Occupied + dark + sleep mode -> no auto-on
      - Occupied + dark + blind at/above ``blind_closed_threshold`` -> no auto-on
      - Occupied + dark + ongoing bed session + newly lit ceiling -> preserve both lights
      - Occupied + dark + bed session active + ceiling off -> bed ON
      - Occupied + dark + bed session ended -> ceiling ON, bed OFF

    Manual wall switch and remote are unchanged.
    """

    def initialize(self):
        # --- Configuration ---
        self.bed_lights = self.args.get("bed_lights")
        self.ceiling_lights = self.args.get("ceiling_lights")
        self.withings_in_bed_entities = list(
            self.args.get("withings_in_bed_entities") or self.args.get("in_bed_entities") or []
        )

        self.switch_device_id = self.args.get("switch_device_id")
        self.remote_device_id = self.args.get("remote_device_id")

        self.raw_bathroom_pir_sensor = self.args.get("raw_bathroom_pir_sensor")
        self.bathroom_door_sensor = self.args.get("bathroom_door_sensor")
        self.bedroom_door_sensor = self.args.get("bedroom_door_sensor")
        self.door_entry_grace_sec = int(self.args.get("door_entry_grace_sec", 15))

        self.mikkel_sleep_entity = self.args.get("mikkel_sleep_entity")
        self.bedroom_blind_entity = self.args.get("bedroom_blind_entity")
        # "Closed" for a low-battery blind that parks at 99%; interpreted via cover_util.
        self.blind_closed_threshold = int(self.args.get("blind_closed_threshold", 95))
        self.room_state_text_entity = self.args.get(
            "room_state_text_entity", "sensor.room_state_bedroom_bathroom"
        )
        self.darkness_confirmed_sensor = self.args.get("darkness_confirmed_sensor_entity")

        # Bed-light session latch (see class docstring).
        self.bed_session_entity = self.args.get(
            "bed_session_entity", "input_boolean.bedroom_bed_session"
        )
        # Published by room_active.py (apps/presence) - see class docstring.
        self.bedroom_active_entity = "binary_sensor.bedroom_active"
        self.bedroom_presence_extra = list(self.args.get("bedroom_presence_extra") or [])
        self.session_exit_debounce_sec = int(self.args.get("session_exit_debounce_sec", 90))
        # Grace before a bathroom-door close (that would drop occupancy to zero) actually
        # kills the lights - see class docstring / _arm_vacancy_grace.
        self.bathroom_door_close_grace_sec = int(self.args.get("bathroom_door_close_grace_sec", 5))

        self.log_level = self.args.get("verbosity_level", "normal")

        self._last_off_is_dark: bool | None = None
        self._session = False
        self._transfer_from = None
        self._ceiling_requested_until = 0.0
        self._session_exit_timer = None
        self._vacancy_grace_timer = None
        self._door_entry_timer = None
        self._door_entry_sequence = 0
        self._off_verify_timer = None

        if not all(
            [
                self.bed_lights,
                self.ceiling_lights,
                self.switch_device_id,
                self.remote_device_id,
                self.raw_bathroom_pir_sensor,
                self.mikkel_sleep_entity,
            ]
        ):
            self.error("One or more critical entities are missing. App may not function correctly.")

        self.listen_event(
            self._on_bed_lights_switch,
            "zwave_js_value_notification",
            device_id=self.switch_device_id,
            command_class=91,
            property_key="001",
            value="KeyPressed",
        )
        self.listen_event(
            self._on_ceiling_lights_switch,
            "zwave_js_value_notification",
            device_id=self.switch_device_id,
            command_class=91,
            property_key="002",
            value="KeyPressed",
        )
        self.listen_event(
            self._on_remote_control,
            "zwave_js_value_notification",
            device_id=self.remote_device_id,
            command_class=91,
            property_key="003",
            value="KeyPressed",
        )

        if self.raw_bathroom_pir_sensor:
            try:
                self.listen_state(self._on_raw_bathroom_pir_change, self.raw_bathroom_pir_sensor)
            except Exception as e:
                self.log(f"Error registering bathroom PIR/presence handler: {e}", level="ERROR")

        if self.bathroom_door_sensor:
            try:
                self.listen_state(self._on_bathroom_door_change, self.bathroom_door_sensor)
            except Exception as e:
                self.log(f"Error registering bathroom door handler: {e}", level="ERROR")

        if self.bedroom_door_sensor:
            self.listen_state(
                self._on_bedroom_door_open, self.bedroom_door_sensor, old="off", new="on"
            )

        lighting_actions.register_room_state_push_listeners(
            self,
            self._on_room_state_push,
            room_state_entity=self.room_state_text_entity,
            darkness_sensor=self.darkness_confirmed_sensor,
        )

        # Bed-light session latch: the room-active primitive's both edges start/arm-exit the
        # session; a transition TO "on" of any Withings bedside / sleep-mode / the bed light
        # starts one. The start listeners filter on new="on" ONLY (not old="off"): Withings is
        # a cloud sensor that constantly passes through unknown/unavailable, so the real
        # getting-in-bed edge is usually unknown->on or unavailable->on, and an old="off"
        # filter silently misses it (user-reported 2026-07-20: in bed, ceiling stayed on,
        # session never started). See class docstring and _set_session/_reconcile_session.
        try:
            self.listen_state(self._on_presence_change_session, self.bedroom_active_entity)
        except Exception as e:
            self.log(f"Error registering bedroom presence handler: {e}", level="ERROR")

        for ent in self.withings_in_bed_entities:
            try:
                self.listen_state(self._on_withings_in_bed_on, ent, new="on")
            except Exception as e:
                self.log(f"Failed to listen to Withings in-bed sensor {ent}: {e}", level="ERROR")

        if self.mikkel_sleep_entity:
            try:
                self.listen_state(self._on_sleep_mode_on, self.mikkel_sleep_entity, new="on")
            except Exception as e:
                self.log(f"Error registering sleep-mode session handler: {e}", level="ERROR")

        if self.bed_lights:
            try:
                self.listen_state(self._on_bed_lights_on_manual, self.bed_lights, new="on")
            except Exception as e:
                self.log(f"Error registering manual bed-light session handler: {e}", level="ERROR")

        # Global mechanism: per-room manual override pauses ALL automatic light actions
        self.manual_override_entity = self.args.get("manual_override_boolean")
        if self.manual_override_entity:
            self.listen_state(self._on_manual_override_change, self.manual_override_entity)

        self._reconcile_session()
        self.run_in(self._initial_check, 5)
        self.log("Bedroom: App initialized", level="INFO")

    def _initial_check(self, kwargs=None):
        self._reconcile_session()
        self._evaluate_lights("INITIAL_CHECK")

    def _lighting_decisions(self, trigger: str = "", *, default_dark: bool = True):
        """Brightness from darkness_calculator committed state (+ pending)."""
        sensor = getattr(self, "darkness_confirmed_sensor", None)
        on_d = room_state_darkness.evaluate_auto_on(
            self,
            self.room_state_text_entity,
            default_dark=default_dark,
            darkness_sensor=sensor,
        )
        off_d = room_state_darkness.evaluate_auto_off(
            self,
            self.room_state_text_entity,
            default_dark=default_dark,
            darkness_sensor=sensor,
        )
        if trigger == "PIR_PRESENCE_ON" and not on_d.is_dark:
            self.log(
                f"Bedroom: {room_state_darkness.format_decision_log(on_d)} - skip auto-on",
                level="INFO",
            )
        return on_d, off_d

    def _on_bed_lights_switch(self, event_name, data, kwargs):
        self._cancel_door_entry()
        self.log("Bedroom: Bed lights switch pressed - toggling", level="INFO")
        self.toggle(self.bed_lights)

    def _on_ceiling_lights_switch(self, event_name, data, kwargs):
        self._cancel_door_entry()
        self.log("Bedroom: Ceiling lights switch pressed - toggling", level="INFO")
        self.toggle(self.ceiling_lights)

    def _on_remote_control(self, event_name, data, kwargs):
        self._cancel_door_entry()
        self.log("Bedroom: Remote pressed", level="INFO")
        bed_on = self.get_state(self.bed_lights) == "on"
        ceiling_on = self.get_state(self.ceiling_lights) == "on"
        if bed_on or ceiling_on:
            self.log("Bedroom: Turning off both lights", level="INFO")
            self.turn_off(self.bed_lights)
            self.turn_off(self.ceiling_lights)
        else:
            self.log("Bedroom: Turning on bed lights", level="INFO")
            self.turn_on(self.bed_lights)

    def _get_bedroom_presence(self) -> bool:
        """The room-active primitive, biased toward True (occupied) when it has no opinion -
        a bug here must never strand someone in the dark or flip them to ceiling light."""
        active = room_active_read.active(self, "bedroom")
        return True if active is None else active

    def _is_bathroom_door_open(self) -> bool:
        if not self.bathroom_door_sensor:
            return True
        return self.get_state(self.bathroom_door_sensor) == "on"

    def _get_bathroom_presence(self) -> bool:
        if not self._is_bathroom_door_open():
            return False
        return self.get_state(self.raw_bathroom_pir_sensor) == "on"

    def _get_effective_occupancy(self) -> bool:
        return self._read_effective_occupancy() is not False

    def _read_effective_occupancy(self) -> bool | None:
        room_active = room_active_read.active(self, "bedroom")
        if (
            room_active is True
            or any(self.get_state(e) == "on" for e in self.bedroom_presence_extra)
            or self._get_bathroom_presence()
            or self._session
        ):
            return True
        return room_active

    def _set_session(self, on: bool, reason: str) -> None:
        if on == self._session:
            return
        self._session = on
        if on:
            self._capture_ceiling()
        try:
            self.call_service(
                "input_boolean/turn_on" if on else "input_boolean/turn_off",
                entity_id=self.bed_session_entity,
            )
        except Exception as e:
            self.log(f"Bedroom: bed session helper mirror failed: {e}", level="WARNING")
        self.log(f"Bedroom: bed session {'START' if on else 'END'} ({reason})", level="INFO")
        self._evaluate_lights("SESSION_ON" if on else "SESSION_OFF")

    def _enter_session(self, reason: str) -> None:
        self._cancel_session_exit()
        self._set_session(True, reason)
        # If presence is already not present at entry (e.g. sleep-mode armed while the
        # primitive had already lost a dead-still occupant), no future off-edge will ever
        # arrive to arm the exit timer - arm it right now instead of leaving the session
        # stuck forever.
        if not self._get_bedroom_presence() and not self._is_sleep_mode_active():
            self._arm_session_exit()

    def _on_withings_in_bed_on(self, entity, attribute, old, new, kwargs):
        try:
            # Fires on ANY -> "on" (see listener note). Withings "on" = weight on the mat, but
            # only start a session if the room-active primitive also sees someone present right
            # now, so a stale cloud reconnect reporting "on" after you've left can't relight an
            # empty bed.
            if self._get_bedroom_presence():
                self._enter_session("withings in-bed")
        except Exception as e:
            self.log(f"Error in withings in-bed handler: {e}", level="ERROR")

    def _on_sleep_mode_on(self, entity, attribute, old, new, kwargs):
        try:
            self._enter_session("sleep mode on")
        except Exception as e:
            self.log(f"Error in sleep-mode session handler: {e}", level="ERROR")

    def _on_bed_lights_on_manual(self, entity, attribute, old, new, kwargs):
        try:
            if self._session:
                return
            try:
                _, off_d = self._lighting_decisions("BED_MANUAL")
            except Exception:
                return
            if off_d.is_dark:
                self._enter_session("manual bed light while dark")
        except Exception as e:
            self.log(f"Error in manual bed-light session handler: {e}", level="ERROR")

    def _on_presence_change_session(self, entity, attribute, old, new, kwargs):
        try:
            if new == "on":
                self._cancel_session_exit()
                self._evaluate_lights("PRESENCE_ON")
            elif new == "off":
                if self._session:
                    if not self._is_sleep_mode_active():
                        self._arm_session_exit()
                else:
                    # No bed session to exit (e.g. ceiling-only, sessionless occupancy) -
                    # the vacancy check only runs on specific triggers, so without this the
                    # room can go fully empty and the ceiling just stays lit forever
                    # (user-reported 2026-09-03: light stayed on ~1h after leaving).
                    self._evaluate_lights("PRESENCE_OFF")
            # any other value (unavailable/unknown): no-op (hold)
        except Exception as e:
            self.log(f"Error in bedroom presence session handler: {e}", level="ERROR")

    def _arm_session_exit(self) -> None:
        if self._session_exit_timer is None:
            self._session_exit_timer = self.run_in(
                self._session_exit_fire, self.session_exit_debounce_sec
            )

    def _cancel_session_exit(self) -> None:
        if self._session_exit_timer is not None:
            try:
                self.cancel_timer(self._session_exit_timer)
            except Exception:
                pass
            self._session_exit_timer = None

    def _session_exit_fire(self, kwargs):
        self._session_exit_timer = None
        if not (
            self._session
            and not self._get_bedroom_presence()
            and not self._is_sleep_mode_active()
        ):
            return
        self._set_session(False, f"presence clear {self.session_exit_debounce_sec}s")

    def _reconcile_session(self) -> None:
        """Restart-safe rebuild of ``self._session`` (see class docstring). Modeled on
        ``manual_override_timeout._resync``'s epoch math (``last_changed`` -> elapsed)."""
        room_on = self._get_bedroom_presence()
        withings = self._withings_in_bed()
        sleep_on = self._is_sleep_mode_active()
        persisted = self.get_state(self.bed_session_entity) == "on"
        if withings or sleep_on:
            want = True
        elif persisted and room_on:
            want = True
        elif persisted and not room_on:
            clear_for = None
            lc = self.get_state(self.bedroom_active_entity, attribute="last_changed")
            if lc:
                try:
                    clear_for = time.time() - datetime.datetime.fromisoformat(str(lc)).timestamp()
                except (ValueError, TypeError):
                    clear_for = None
            want = clear_for is not None and clear_for < self.session_exit_debounce_sec
        else:
            want = False
        if want and not self._session and not persisted:
            self._capture_ceiling()
        self._session = want
        # Same reasoning as _enter_session: if the rebuilt session starts with presence
        # already not present, no future off-edge will ever arrive to arm the exit timer on
        # its own.
        if want and not room_on and not sleep_on:
            self._arm_session_exit()
        if (self.get_state(self.bed_session_entity) == "on") != want:
            self.call_service(
                "input_boolean/turn_on" if want else "input_boolean/turn_off",
                entity_id=self.bed_session_entity,
            )

    def _withings_in_bed(self) -> bool:
        return any(self.get_state(b) == "on" for b in self.withings_in_bed_entities)

    def _on_raw_bathroom_pir_change(self, entity, attribute, old, new, kwargs):
        try:
            self.log(
                f"Bedroom: Bathroom presence {'detected' if new == 'on' else 'lost'}",
                level="INFO",
            )
            self._evaluate_lights("BATHROOM_PIR_CHANGE")
        except Exception as e:
            self.log(f"Error in bathroom PIR handler: {e}", level="ERROR")

    def _on_bathroom_door_change(self, entity, attribute, old, new, kwargs):
        try:
            state = "opened" if new == "on" else "closed"
            self.log(f"Bedroom: Bathroom door {state}", level="INFO")
            if new == "off":  # closed
                self._cancel_vacancy_grace()
                if self._get_effective_occupancy():
                    # Something besides the door-open bathroom-PIR path already
                    # confirms occupancy (room-active primitive, session, extra sensor) -
                    # normal.
                    self._evaluate_lights("BATHROOM_DOOR")
                else:
                    # The bathroom-PIR path (now gone) was the only thing propping
                    # occupancy up. Closing the door is often just shutting it for
                    # privacy while still standing in the bedroom - the primitive may
                    # simply not have caught up yet. See class docstring.
                    self._arm_vacancy_grace()
            else:  # opened
                self._cancel_vacancy_grace()
                self._evaluate_lights("BATHROOM_DOOR")
        except Exception as e:
            self.log(f"Error in bathroom door handler: {e}", level="ERROR")

    def _arm_vacancy_grace(self) -> None:
        if self._vacancy_grace_timer is None:
            self._vacancy_grace_timer = self.run_in(
                self._vacancy_grace_fire, self.bathroom_door_close_grace_sec
            )

    def _cancel_vacancy_grace(self) -> None:
        if self._vacancy_grace_timer is not None:
            try:
                self.cancel_timer(self._vacancy_grace_timer)
            except Exception:
                pass
            self._vacancy_grace_timer = None

    def _vacancy_grace_fire(self, kwargs):
        self._vacancy_grace_timer = None
        self._evaluate_lights("BATHROOM_DOOR_GRACE_EXPIRED")

    def _on_bedroom_door_open(self, entity, attribute, old, new, kwargs):
        try:
            if self._door_entry_timer is not None or self._get_effective_occupancy():
                return
            if self.get_state(self.bathroom_door_sensor) != "off" and (
                self.get_state(self.raw_bathroom_pir_sensor) != "off"
            ):
                return
            if any(self.get_state(light) != "off" for light in (self.bed_lights, self.ceiling_lights)):
                return
            if self.manual_override_entity and self.get_state(self.manual_override_entity) != "off":
                return
            if self.get_state(self.mikkel_sleep_entity) != "off" or self._close_again_snooze_active():
                return
            if not cover_util.is_open(
                self, self.bedroom_blind_entity, threshold=self.blind_closed_threshold
            ):
                return
            on_d, off_d = self._lighting_decisions("BEDROOM_DOOR", default_dark=False)
            if not on_d.is_dark or not off_d.is_dark:
                return

            self._door_entry_sequence += 1
            self._door_entry_timer = self.run_in(
                self._door_entry_expire, self.door_entry_grace_sec, sequence=self._door_entry_sequence
            )
            self.log("Bedroom: Ceiling ON (bedroom door opened)", level="INFO")
            self._auto_ceiling_on()
        except Exception as e:
            self.log(f"Error in bedroom door handler: {e}", level="ERROR")

    def _cancel_door_entry(self) -> None:
        handle = self._door_entry_timer
        self._door_entry_timer = None
        if handle is not None:
            self.cancel_timer(handle, silent=True)

    def _door_entry_expire(self, kwargs):
        if self._door_entry_timer is None or kwargs["sequence"] != self._door_entry_sequence:
            return
        self._door_entry_timer = None
        if not lighting_actions.manual_override_active(self, self.manual_override_entity):
            if not self._get_effective_occupancy():
                self._turn_off_door_entry_ceiling()

    def _turn_off_door_entry_ceiling(self) -> None:
        if self.get_state(self.ceiling_lights) == "on":
            self.log("Bedroom: Ceiling OFF (bedroom door entry ended)", level="INFO")
            self.turn_off(self.ceiling_lights)
            self._arm_off_verify()

    def _on_room_state_push(self, entity, attribute, old, new, kwargs):
        try:
            _, off_d = self._lighting_decisions(attribute or "state")
            if self._last_off_is_dark is not None and off_d.is_dark != self._last_off_is_dark:
                self.log(
                    f"Bedroom: Room is {'dark' if off_d.is_dark else 'bright'} [{off_d.rule}]",
                    level="INFO",
                )
            self._last_off_is_dark = off_d.is_dark
            self._evaluate_lights(attribute or "state")
        except Exception as e:
            self.log(f"Bedroom: room_state push: {e}", level="ERROR")

    def _auto_ceiling_on(self):
        self._ceiling_requested_until = time.time() + CEILING_REPORT_SEC
        self.turn_on(self.ceiling_lights)

    def _capture_ceiling(self):
        self._transfer_from = None
        if self.get_state(self.ceiling_lights) == "on":
            self._transfer_from = self.get_state(self.ceiling_lights, attribute="last_changed")
            self._ceiling_requested_until = 0.0

    def _ceiling_due_for_transfer(self):
        # last_changed identifies one continuous on period, even across dimming updates.
        changed = self.get_state(self.ceiling_lights, attribute="last_changed")
        if self._ceiling_requested_until:
            # An automatic turn-on can reach HA after the bed sensor.
            deadline = self._ceiling_requested_until
            self._ceiling_requested_until = 0.0
            try:
                if datetime.datetime.fromisoformat(str(changed)).timestamp() <= deadline:
                    self._transfer_from = changed
            except ValueError:
                pass
        return changed is not None and changed == self._transfer_from

    def _evaluate_lights(self, trigger="UNKNOWN"):
        try:
            if lighting_actions.manual_override_active(self, self.manual_override_entity):
                return
            on_d, off_d = self._lighting_decisions(trigger)
            occupied = self._read_effective_occupancy()
            sleep_mode = self._is_sleep_mode_active()
            blind_closed = self._is_blind_closed()
            lights_on = self._are_any_lights_on()

            snoozing = self._close_again_snooze_active()
            if self._door_entry_timer is not None:
                if occupied is True:
                    self._cancel_door_entry()
                elif sleep_mode or blind_closed or snoozing or not off_d.is_dark:
                    self._cancel_door_entry()
                    self._turn_off_door_entry_ceiling()
                    return
                else:
                    return

            if occupied is False:
                self._turn_off_all()
                return

            if not off_d.is_dark:
                if lights_on:
                    self.log(
                        "Bedroom: Turning OFF (bright + occupied - sun is sufficient)",
                        level="INFO",
                    )
                    self.turn_off(self.bed_lights)
                    self.turn_off(self.ceiling_lights)
                return

            if snoozing:
                return

            if self._session and self.get_state(self.ceiling_lights) == "on":
                if not self._ceiling_due_for_transfer():
                    return
                self.log("Bedroom: Ceiling -> Bed (in bed, ceiling was already on)", level="INFO")
                self.turn_off(self.ceiling_lights)
                if self.get_state(self.bed_lights) != "on":
                    self.turn_on(self.bed_lights)
                return

            if sleep_mode or blind_closed or not on_d.is_dark:
                if sleep_mode and self.log_level == "debug":
                    self.log("Dark + occupied but sleep mode - no auto-on", level="DEBUG")
                if blind_closed and self.log_level == "debug":
                    self.log("Dark + occupied but blind closed - no auto-on", level="DEBUG")
                return

            if self._session:
                if self.get_state(self.bed_lights) != "on":
                    self.log("Bedroom: Bed lights ON (dark + occupied, bed session)", level="INFO")
                    self.turn_on(self.bed_lights)
            else:
                if self.get_state(self.bed_lights) == "on":
                    self.log("Bedroom: Bed lights OFF (session ended, using ceiling)", level="INFO")
                    self.turn_off(self.bed_lights)
                if self.get_state(self.ceiling_lights) != "on":
                    self.log("Bedroom: Ceiling ON (dark + occupied, session ended)", level="INFO")
                    self._auto_ceiling_on()

        except Exception as e:
            self.log(f"Error in light evaluation: {e}", level="ERROR")

    def _turn_off_all(self):
        try:
            bed_on = self.get_state(self.bed_lights) == "on"
            ceiling_on = self.get_state(self.ceiling_lights) == "on"
            if bed_on or ceiling_on:
                self.log(
                    "Bedroom: Turning OFF all lights (no effective occupancy)",
                    level="INFO",
                )
                self.turn_off(self.bed_lights)
                self.turn_off(self.ceiling_lights)
                self._arm_off_verify()
        except Exception as e:
            self.log(f"Error turning off lights: {e}", level="ERROR")

    # An Adaptive Lighting adapt (turn_on with a long transition) sent just before our
    # turn_off can land at the bulb after it and switch it back on. Re-check once.
    def _arm_off_verify(self) -> None:
        if self._off_verify_timer is not None:
            try:
                self.cancel_timer(self._off_verify_timer)
            except Exception:
                pass
        self._off_verify_timer = self.run_in(self._off_verify_fire, OFF_VERIFY_SEC)

    def _off_verify_fire(self, kwargs):
        self._off_verify_timer = None
        try:
            if lighting_actions.manual_override_active(self, self.manual_override_entity):
                return
            if self._door_entry_timer is not None:
                return
            if self._get_effective_occupancy() or not self._are_any_lights_on():
                return
            self.log("Bedroom: lights back on after OFF - turning OFF again", level="INFO")
            self.turn_off(self.bed_lights)
            self.turn_off(self.ceiling_lights)
        except Exception as e:
            self.log(f"Error in off verify: {e}", level="ERROR")

    def _are_any_lights_on(self) -> bool:
        try:
            if self.get_state(self.bed_lights) == "on":
                return True
            if self.get_state(self.ceiling_lights) == "on":
                return True
        except Exception:
            pass
        return False

    def _close_again_snooze_active(self) -> bool:
        try:
            session = self.get_state("sensor.wake_alarm_session", attribute="all")
            if not isinstance(session, dict) or session.get("state") != "snoozing":
                return False
            attrs = session.get("attributes") or {}
            if not isinstance(attrs, dict) or attrs.get("snooze_curtain") != "closed":
                return False
            deadline = datetime.datetime.fromisoformat(attrs.get("snooze_until"))
            return deadline.tzinfo is not None and deadline > datetime.datetime.now(datetime.timezone.utc)
        except Exception:
            return False

    def _is_sleep_mode_active(self) -> bool:
        try:
            if self.get_state(self.mikkel_sleep_entity) == "on":
                return True
        except Exception:
            pass
        return False

    def _is_blind_closed(self) -> bool:
        return cover_util.is_closed(
            self, self.bedroom_blind_entity, threshold=self.blind_closed_threshold
        )

    def _on_manual_override_change(self, entity, attribute, old, new, kwargs):
        """Global mechanism: manual override toggle - pause/resume automatic lighting.

        On clearing, only re-evaluate an EMPTY room (cleanup: lights left burning). While
        someone is in the room, resuming instantly would apply the state machine to a scene
        the human just hand-arranged - e.g. the 12 h timeout expiring at night would flip
        the bed lights back ON with someone in bed (user-reported 2026-07-16). An occupied
        room resumes automatic control on the next natural trigger (PIR/in-bed/room-state)."""
        if new == "on":
            self._cancel_door_entry()
            self.log("Bedroom: manual override ON - automatic lighting paused", level="INFO")
        elif new == "off":
            try:
                occupied = self._get_effective_occupancy()
            except Exception:
                occupied = True  # fail toward not touching the lights
            if occupied:
                self.log(
                    "Bedroom: manual override OFF - room occupied, resuming on next trigger",
                    level="INFO",
                )
            else:
                self.log("Bedroom: manual override OFF - resuming automatic lighting", level="INFO")
                self._evaluate_lights("OVERRIDE_CLEARED")
