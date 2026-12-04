"""Kitchen tablet updater gating and restart survival."""

import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if "appdaemon.plugins.hass.hassapi" not in sys.modules:
    for name in ("appdaemon", "appdaemon.plugins", "appdaemon.plugins.hass", "appdaemon.plugins.hass.hassapi"):
        sys.modules[name] = types.ModuleType(name)
    sys.modules["appdaemon.plugins.hass.hassapi"].Hass = object

from kitchen_tablet_update import KitchenTabletUpdate

NOW = datetime(2026, 12, 4, 17, tzinfo=timezone.utc)
UPDATE = "update.kitchen_tablet_update"
PRESENCE = "binary_sensor.family_room_presence"
FOREGROUND = "sensor.kitchen_tablet_foreground_app"
SCREEN = "light.kitchen_tablet_screen"
PACKAGE = "me.jxl.kiosk_satellite"
HOLD = "switch.kitchen_tablet_hold_mode"
ASSIST = "assist_satellite.kitchen_tablet_assist_satellite"


class KitchenTabletUpdateTest(unittest.TestCase):
    def setUp(self):
        workdir = self.enterContext(TemporaryDirectory())
        self.state_file = Path(workdir) / "attempts.json"
        self.update = {
            "state": "on",
            "last_changed": (NOW - timedelta(minutes=3)).isoformat(),
            "attributes": {
                "installed_version": "2026.12.2",
                "latest_version": "2026.12.10",
                "in_progress": False,
            },
        }
        self.states = {
            UPDATE: self.update,
            PRESENCE: {"state": "off", "last_changed": (NOW - timedelta(minutes=6)).isoformat()},
            FOREGROUND: PACKAGE,
            SCREEN: "on",
            HOLD: "off",
            ASSIST: "idle",
        }
        self.app = self.start_app()

    def start_app(self):
        app = KitchenTabletUpdate.__new__(KitchenTabletUpdate)
        app.args = {
            "update_entity": UPDATE,
            "room_presence": PRESENCE,
            "foreground_app": FOREGROUND,
            "screen": SCREEN,
            "package": PACKAGE,
            "hold_mode": HOLD,
            "assist_satellite": ASSIST,
            "state_file": str(self.state_file),
        }
        app.get_state = Mock(side_effect=lambda entity, **kwargs: self.states.get(entity))
        app.get_now = Mock(return_value=NOW)
        app.run_every = Mock()
        app.run_in = Mock()
        app.call_service = Mock()
        app.log = Mock()
        app.initialize()
        return app

    def test_existing_pending_release_resumes_after_restart_and_caps_retries(self):
        poll = self.app.run_every.call_args.args[0]
        poll({})
        poll({})
        self.app.call_service.assert_called_once_with("update/install", entity_id=UPDATE)

        restarted = self.start_app()
        restarted._check({})
        restarted.call_service.assert_not_called()

        restarted.get_now.return_value = NOW + timedelta(hours=6)
        restarted._check({})
        restarted.call_service.assert_called_once_with("update/install", entity_id=UPDATE)

        restarted = self.start_app()
        restarted.get_now.return_value = NOW + timedelta(hours=12)
        restarted._check({})
        restarted.call_service.assert_not_called()

        self.update["attributes"]["latest_version"] = "2027.1.1"
        restarted._check({})
        restarted.call_service.assert_called_once_with("update/install", entity_id=UPDATE)

    def test_waits_until_presence_and_foreground_are_safe(self):
        self.states[PRESENCE]["state"] = "unknown"
        self.app._check({})
        self.states[PRESENCE].update(state="off", last_changed=NOW.isoformat())
        self.app._check({})
        self.states[PRESENCE]["last_changed"] = (NOW - timedelta(minutes=6)).isoformat()
        self.states[FOREGROUND] = "com.plexapp.android"
        self.app._check({})
        self.app.call_service.assert_not_called()

        self.states[FOREGROUND] = PACKAGE
        self.app._check({})
        self.app.call_service.assert_called_once()

    def test_refuses_unavailable_downgrade_prerelease_skip_and_running_install(self):
        baseline = self.update["attributes"].copy()
        for state, changed in (
            ("unavailable", {}),
            ("off", {}),
            ("on", {"latest_version": "2026.12.1"}),
            ("on", {"latest_version": "2026.12.11-beta.1"}),
            ("on", {"skipped_version": "2026.12.10"}),
            ("on", {"in_progress": 30}),
        ):
            with self.subTest(state=state, changed=changed):
                self.update.update(state=state, attributes={**baseline, **changed})
                self.app._check({})
        self.app.call_service.assert_not_called()

    def test_waits_after_kiosk_reconnect_and_while_held_or_assisting(self):
        old_timestamp = self.update["last_changed"]
        self.update["last_changed"] = NOW.isoformat()
        self.app._check({})
        self.update["last_changed"] = old_timestamp
        self.states[HOLD] = "unknown"
        self.app._check({})
        self.states[HOLD] = "on"
        self.app._check({})
        self.states[HOLD] = "off"
        self.states[ASSIST] = "responding"
        self.app._check({})
        self.app.call_service.assert_not_called()

        self.states[ASSIST] = "idle"
        self.app._check({})
        self.app.call_service.assert_called_once()

    def test_allows_unknown_foreground_only_with_screen_off(self):
        for foreground, screen in (
            ("unknown", "on"),
            ("unknown", "unavailable"),
            ("unavailable", "off"),
            ("com.plexapp.android", "off"),
            (None, "off"),
        ):
            with self.subTest(foreground=foreground, screen=screen):
                self.states.update({FOREGROUND: foreground, SCREEN: screen})
                self.app._check({})
        self.app.call_service.assert_not_called()

        self.states.update({FOREGROUND: "unknown", SCREEN: "off"})
        self.app._check({})
        self.app.call_service.assert_called_once_with("update/install", entity_id=UPDATE)

    def test_waits_when_attempt_cannot_be_recorded(self):
        self.app.state_file = self.state_file.parent / "missing-dir" / "attempts.json"
        self.app._check({})
        self.app.call_service.assert_not_called()
        self.app.log.assert_called_once()
