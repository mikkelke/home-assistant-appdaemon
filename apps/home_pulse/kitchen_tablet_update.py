"""Install new Kiosk Satellite releases while the kitchen tablet is idle."""

import json
import re
from datetime import timedelta
from pathlib import Path

import appdaemon.plugins.hass.hassapi as hass

from upcoming_maint import parse_iso

RELEASE = re.compile(r"[0-9]{4}\.(?:[1-9]|1[0-2])\.(?:0|[1-9][0-9]*)")
VACANCY = timedelta(minutes=5)


def release_version(value):
    if isinstance(value, str) and RELEASE.fullmatch(value):
        return tuple(map(int, value.split(".")))
    return None


class KitchenTabletUpdate(hass.Hass):
    def initialize(self):
        self.update_entity = self.args["update_entity"]
        self.room_presence = self.args["room_presence"]
        self.foreground_app = self.args["foreground_app"]
        self.package = self.args["package"]
        self.state_file = Path(
            self.args.get("state_file") or Path(__file__).with_name("kitchen_tablet_update_state.json")
        )

        try:
            recorded = json.loads(self.state_file.read_text())
        except FileNotFoundError:
            recorded = []
        if not isinstance(recorded, list) or not all(release_version(v) for v in recorded):
            raise ValueError(f"Invalid attempt history in {self.state_file}")
        self.attempted = set(recorded)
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
            or latest in self.attempted
            or attrs.get("in_progress") is not False
        ):
            return

        if self.get_state(self.foreground_app) != self.package:
            return

        room = self.get_state(self.room_presence, attribute="all") or {}
        vacant_since = parse_iso(room.get("last_changed"))
        if (
            room.get("state") != "off"
            or vacant_since is None
            or self.get_now() - vacant_since < VACANCY
        ):
            return

        # Remember the attempt before asking Android. A failure or UI prompt must
        # not cause repeated requests, even across a Home Assistant reconnect.
        attempts = self.attempted | {latest}
        tmp = self.state_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(sorted(attempts)) + "\n")
            tmp.replace(self.state_file)
        except OSError as err:
            self.log(f"Cannot record Kiosk Satellite update attempt: {err}", level="ERROR")
            return

        self.attempted = attempts
        self.call_service("update/install", entity_id=self.update_entity)
        self.log(f"Requested Kiosk Satellite {latest} on {self.update_entity}")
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
