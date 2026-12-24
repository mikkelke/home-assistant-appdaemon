"""
RainNow - the one "is it raining now" of the house: ``binary_sensor.raining``.

Lights (darkness_calculator), the opening alert, the room displays and the dashboard sky read
this entity instead of deciding for themselves, so no two of them can disagree. The rule is
apply_rain, on the roof station's piezo RATE alone.

Publish contract:
  - ``binary_sensor.raining``  on/off, device_class moisture
      ``reason``    why, in words ("measured 1.2 mm/h", "rain measured within the last 10 min",
                    "a single 0.1 mm, ignored", "rain rate unreadable", "dry")
      ``rate_mmh``  the piezo rate as read (None when unreadable)

Restart survival: an HA restart erases every set_state entity. AppDaemon terminates and
re-creates its apps around such a restart, so initialize() republishes at once; for an entity
that vanishes without an app restart, every periodic tick writes it again when HA no longer
has it. A restart during rain starts over: the rate must reach the start bar again.
"""

import time

import appdaemon.plugins.hass.hassapi as hass  # type: ignore

ENTITY = "binary_sensor.raining"
RATE = "sensor.gw2000a_rain_rate_piezo"
RATE_START_MMH = 1.0
RATE_MIN_MMH = 0.5
HOLD_MINUTES = 10


def apply_rain(rate, raining, dry_s, rate_start=RATE_START_MMH, rate_min=RATE_MIN_MMH, hold_s=HOLD_MINUTES * 60):
    """Return (raining, reason) from the rate, the previous answer and the seconds since the
    rate last read rate_min or more.

    The WS90 counts water in 0.1 mm steps and reports the last ~10 minutes as mm/h, so 0.6 is
    one step and 1.2 is two. A lone step is not rain anyone notices, so rain starts at two and
    then lasts while any step is in the window, plus hold_s to bridge the lulls of a shower.

    The station's own rain contact (binary_sensor.gw2000a_rain_state_piezo) is not used: it
    fires on any impact and stays on for an hour after the last one.
    """
    if rate is not None and rate >= rate_start:
        return True, f"measured {rate:g} mm/h"
    if rate is not None and rate >= rate_min:
        return raining, f"measured {rate:g} mm/h" if raining else "a single 0.1 mm, ignored"
    if raining and dry_s < hold_s:
        return True, f"rain measured within the last {hold_s / 60:g} min"
    return False, "rain rate unreadable" if rate is None else "dry"


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class RainNow(hass.Hass):
    def initialize(self):
        a = self.args
        self.entity = a.get("entity", ENTITY)
        self.rate_entity = a.get("rate_entity", RATE)
        self.rate_start = float(a.get("rate_start_mmh", RATE_START_MMH))
        self.rate_min = float(a.get("rate_min_mmh", RATE_MIN_MMH))
        self.hold_s = float(a.get("hold_minutes", HOLD_MINUTES)) * 60
        self.periodic_s = int(a.get("periodic_seconds", 60))

        self._raining = False
        self._wet_at = 0.0       # monotonic time the rate last read rate_min or more
        self._published = None   # (raining, reason, rate) as last handed to HA

        self.listen_state(self._on_source, self.rate_entity)
        self._evaluate()
        self.run_every(self._tick, f"now+{self.periodic_s}", self.periodic_s)
        self.log(
            f"RainNow: {self.entity} from {self.rate_entity}, starts at {self.rate_start:g} mm/h, "
            f"ends {self.hold_s / 60:g} min after it falls below {self.rate_min:g}",
            level="INFO",
        )

    def _read(self, entity):
        try:
            return self.get_state(entity)
        except Exception:
            return None

    def _on_source(self, entity, attribute, old, new, kwargs):
        self._evaluate()

    def _tick(self, kwargs):
        self._evaluate()

    def _evaluate(self):
        rate = _number(self._read(self.rate_entity))
        now = time.monotonic()
        if rate is not None and rate >= self.rate_min:
            self._wet_at = now
        self._raining, reason = apply_rain(
            rate, self._raining, now - self._wet_at, self.rate_start, self.rate_min, self.hold_s
        )
        self._publish(self._raining, reason, rate)

    def _publish(self, raining, reason, rate):
        snapshot = (raining, reason, rate)
        if snapshot == self._published and self._read(self.entity) is not None:
            return
        try:
            self.set_state(
                self.entity,
                state="on" if raining else "off",
                attributes={
                    "friendly_name": "Raining",
                    "device_class": "moisture",
                    "icon": "mdi:weather-rainy",
                    "reason": reason,
                    "rate_mmh": rate,
                },
                replace=True,
                check_existence=False,
            )
        except Exception as e:
            self.log(f"Publish failed: {e!r}", level="WARNING")
            return
        if self._published is None or self._published[0] != raining:
            self.log(f"{'Raining' if raining else 'Not raining'}: {reason}", level="INFO")
        self._published = snapshot
