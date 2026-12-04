"""Install new Kiosk Satellite releases while the kitchen tablet is idle."""

import json
import re
from datetime import timedelta
from pathlib import Path

import appdaemon.plugins.hass.hassapi as hass

from upcoming_maint import parse_iso

RELEASE = re.compile(r"[0-9]{4}\.(?:[1-9]|1[0-2])\.(?:0|[1-9][0-9]*)")
VACANCY = timedelta(minutes=5)
KIOSK_SETTLE = timedelta(minutes=2)
RETRY_DELAY = timedelta(hours=6)
MAX_ATTEMPTS = 2


def release_version(value):
    if isinstance(value, str) and RELEASE.fullmatch(value):
        return tuple(map(int, value.split(".")))
    return None


class KitchenTabletUpdate(hass.Hass):
    def initialize(self):
        self.update_entity = self.args["update_entity"]
        self.room_presence = self.args["room_presence"]
        self.foreground_app = self.args["foreground_app"]
        self.screen = self.args["screen"]
        self.package = self.args["package"]
        self.hold_mode = self.args["hold_mode"]
        self.assist_satellite = self.args["assist_satellite"]
        self.state_file = Path(
            self.args.get("state_file") or Path(__file__).with_name("kitchen_tablet_update_state.json")
        )

        try:
            recorded = json.loads(self.state_file.read_text())
        except FileNotFoundError:
            recorded = {}
        if not isinstance(recorded, dict) or not all(
            release_version(version)
            and isinstance(times, list)
            and times
            and all(parse_iso(time) for time in times)
            for version, times in recorded.items()
        ):
            raise ValueError(f"Invalid attempt history in {self.state_file}")
        self.attempted = recorded
        self.run_every(self._check, "now+30", 60)

    def _check(self, kwargs):
        update = self.get_state(self.update_entity, attribute="all") or {}
        if update.get("state") != "on":
            return

        attrs = update.get("attributes", {})
        latest = attrs.get("latest_version")
        candidate = release_version(latest)
        installed = release_version(attrs.get("installed_version"))
        if (
            candidate is None
            or installed is None
            or candidate <= installed
            or latest == attrs.get("skipped_version")
            or attrs.get("in_progress") is not False
        ):
            return

        now = self.get_now()
        attempts = self.attempted.get(latest, [])
        if attempts and (
            len(attempts) >= MAX_ATTEMPTS or now - parse_iso(attempts[-1]) < RETRY_DELAY
        ):
            return

        # Leave time for Acer to start the update helper after tablet reconnect.
        available_since = parse_iso(update.get("last_changed"))
        if available_since is None or now - available_since < KIOSK_SETTLE:
            return

        foreground = self.get_state(self.foreground_app)
        # Android reports an unknown foreground app when the panel powers off.
        if foreground != self.package and not (
            foreground == "unknown" and self.get_state(self.screen) == "off"
        ):
            return

        if (
            self.get_state(self.hold_mode) != "off"
            or self.get_state(self.assist_satellite) != "idle"
        ):
            return

        room = self.get_state(self.room_presence, attribute="all") or {}
        vacant_since = parse_iso(room.get("last_changed"))
        if (
            room.get("state") != "off"
            or vacant_since is None
            or now - vacant_since < VACANCY
        ):
            return

        # Store the attempt before asking Android so reconnects cannot bypass the retry limit.
        attempted = {**self.attempted, latest: [*attempts, now.isoformat()]}
        tmp = self.state_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(attempted, sort_keys=True) + "\n")
            tmp.replace(self.state_file)
        except OSError as err:
            self.log(f"Cannot record Kiosk Satellite update attempt: {err}", level="ERROR")
            return

        self.attempted = attempted
        self.call_service("update/install", entity_id=self.update_entity)
        self.log(
            f"Requested Kiosk Satellite {latest} on {self.update_entity} "
            f"(attempt {len(attempts) + 1}/{MAX_ATTEMPTS})"
        )
        self.run_in(self._verify, 900, version=candidate)

    def _verify(self, kwargs):
        version = kwargs["version"]
        installed = release_version(self.get_state(self.update_entity, attribute="installed_version"))
        if installed is not None and installed >= version:
            self.log(f"Kiosk Satellite reports {'.'.join(map(str, installed))} installed")
        else:
            self.log(
                f"Kiosk Satellite {'.'.join(map(str, version))} is still unverified on {self.update_entity}",
                level="WARNING",
            )
