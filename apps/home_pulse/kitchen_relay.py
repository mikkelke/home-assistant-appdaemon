"""Keep power available to the Zigbee driver. FamilyRoomLights owns the light."""

from time import monotonic

import appdaemon.plugins.hass.hassapi as hass

RELAY = "switch.kitchen_switch"
DRIVER = "light.kitchen_counter_lights"


class KitchenRelay(hass.Hass):
    def initialize(self):
        self.previous = None
        self.attempts = 0
        self.retry_at = 0
        self.run_every(self.check, "now+15", 15)

    def check(self, kwargs):
        relay = self.get_state(RELAY)
        if relay not in ("on", "off"):
            self.previous = None
            return

        now = monotonic()
        if now < self.retry_at:
            return

        # The relay can report off with a powered driver. Never chase a steady off.
        restore = self.previous is None or (self.previous == "on" and relay == "off")
        reachable = self.get_state(DRIVER) in ("on", "off")
        if reachable:
            self.attempts = 0
            if not restore:
                self.previous = relay
                return

        if self.attempts >= 3:
            return

        self.retry_at = now + 120
        self.attempts += 1
        self.log(f"Requesting kitchen relay ON (relay={relay}, driver reachable={reachable}, "
                 f"attempt={self.attempts})")
        self.call_service("switch/turn_on", entity_id=RELAY)
        self.previous = relay
        if not reachable and self.attempts == 1:
            self.call_service(
                "persistent_notification/create",
                notification_id="kitchen_relay_recovery",
                title="Kitchen lighting",
                message="The counter light driver was unavailable. KitchenRelay requested power.",
            )
