"""Toast signal: the Christmas tree blinks ten times, twice per hour at random times in a window, on one date."""

import random
from datetime import datetime, timedelta

import appdaemon.plugins.hass.hassapi as hass  # type: ignore


def plan_times(now, date, start_hour, end_hour, per_hour, min_gap_min, rng=random, boost=None):
    """Random toast times for the hours of `date` between start_hour and end_hour that are still ahead of `now`."""
    times = []
    for hour in range(start_hour, end_hour):
        base = datetime(date.year, date.month, date.day, hour, tzinfo=now.tzinfo)
        picked = []
        target = (boost or {}).get(hour, per_hour)
        for _ in range(500):
            if len(picked) == target:
                break
            minute = rng.randint(0, 59)
            if all(abs(minute - m) >= min_gap_min for m in picked):
                picked.append(minute)
        for minute in sorted(picked):
            when = base + timedelta(minutes=minute, seconds=rng.randint(0, 59))
            if when > now:
                times.append(when)
    return times


class ToastBlink(hass.Hass):
    def initialize(self):
        self.switch = self.args["switch"]
        self.date = datetime.strptime(str(self.args["date"]), "%Y-%m-%d").date()
        self.start_hour = int(self.args.get("start_hour", 13))
        self.end_hour = int(self.args.get("end_hour", 22))
        self.per_hour = int(self.args.get("per_hour", 2))
        self.min_gap_min = int(self.args.get("min_gap_min", 10))
        self.boost = {int(h): int(n) for h, n in (self.args.get("boost") or {}).items()}
        self.blinks = int(self.args.get("blinks", 10))
        self.step_s = float(self.args.get("step_s", 0.5))
        self.message = self.args.get("message", "Cheers!")
        self.notifier = self.get_app("SonosNotifier")
        self._running = False

        now = self.get_now()
        for when in plan_times(now, self.date, self.start_hour, self.end_hour, self.per_hour, self.min_gap_min, boost=self.boost):
            self.run_at(self._start, when)
            self.log("Toast planned %s" % when.strftime("%H:%M:%S"))
        self.listen_event(self._start, "toast_blink_test")

    def _start(self, *_args, **_kwargs):
        if self._running:
            return
        if self.get_state(self.switch) != "on":
            self.log("Toast skipped: %s is not on" % self.switch)
            return
        self._running = True
        self.log("Toast blink start")
        self._speak()
        self._step(0)

    def _speak(self):
        if not self.message or self.notifier is None:
            return
        try:
            self.notifier.notify(self.message)
        except Exception as exc:
            self.log("Toast speech failed: %s" % exc, level="WARNING")

    def _step(self, i):
        total = self.blinks * 2
        if i >= total:
            self.turn_on(self.switch)
            self._running = False
            self.log("Toast blink done")
            return
        if i % 2 == 0:
            self.turn_off(self.switch)
        else:
            self.turn_on(self.switch)
        self.run_in(lambda _kwargs: self._step(i + 1), self.step_s)
