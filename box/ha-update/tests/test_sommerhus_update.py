import datetime as dt
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

path = Path(__file__).resolve().parents[1] / "acer" / "sommerhus_update.py"
spec = importlib.util.spec_from_file_location("sommerhus_update", path)
su = importlib.util.module_from_spec(spec)
spec.loader.exec_module(su)

NIGHT = dt.datetime(2026, 12, 14, 1, 30, tzinfo=su.CPH).astimezone(dt.timezone.utc)


def update(entity, old, new, features=29):
    return {"entity_id": entity, "state": "on" if old != new else "off",
            "attributes": {"installed_version": old, "latest_version": new, "in_progress": False,
                           "skipped_version": None, "supported_features": features}}


class FakeHa:
    def __init__(self):
        self.s = {}
        self.registry_map = {}
        self.history_map = {su.SELECT: ["Tom"], su.FRIDGE: ["off"], su.COMFORT: ["21"]}
        self.calls = []
        self.backup_list = []
        self.fail_install = set()
        self.config_ok = True
        self.down = 0
        self.after_restart = None
        for sensor in su.SENSORS:
            self.add(sensor, "20.5", "sensor")
        self.add(su.Z2M, "on", "binary_sensor")
        for a in su.AUTOMATIONS:
            self.add(a, "on", "automation")
        self.add(su.CLIMATE, "heat", "climate")
        self.add(su.SELECT, "Tom", "input_select")
        self.add(su.FRIDGE, "off", "binary_sensor")

    def add(self, entity, state, platform):
        self.s[entity] = {"entity_id": entity, "state": state, "attributes": {}}
        self.registry_map[entity] = platform

    def add_update(self, entity, old, new, platform="hassio", features=29):
        self.s[entity] = update(entity, old, new, features)
        self.registry_map[entity] = platform

    def states(self):
        return self.s

    def state(self, entity):
        return self.s[entity]

    def registry(self):
        return self.registry_map

    def history(self, entities, start, end):
        return self.history_map

    def running(self):
        if self.down:
            self.down -= 1
            return False
        return True

    def backup(self, name):
        self.calls.append(("backup", name))
        self.backup_list.append({"backup_id": f"id{len(self.backup_list)}", "name": name,
                                 "date": f"2026-12-{len(self.backup_list) + 1:02d}",
                                 "agents": {"hassio.local": {"size": 1000}}})

    def backups(self):
        return self.backup_list

    def backup_delete(self, backup_id):
        self.calls.append(("delete", backup_id))
        self.backup_list = [b for b in self.backup_list if b["backup_id"] != backup_id]

    def install(self, entity, backup_flag):
        self.calls.append(("install", entity, backup_flag))
        if entity in self.fail_install:
            return
        a = self.s[entity]["attributes"]
        a["installed_version"] = a["latest_version"]
        self.s[entity]["state"] = "off"
        if entity == su.CORE:
            self.down = 2

    def check_config(self):
        self.calls.append(("check_config",))
        return self.config_ok

    def restart(self):
        self.calls.append(("restart",))
        self.down = 2
        if self.after_restart:
            self.after_restart(self)


class SommerhusUpdateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_path = str(Path(directory.name) / "state.json")
        self.sent = []
        self.ha = FakeHa()

    def go(self, **opts):
        return su.run(self.ha, opts, NIGHT, sleep=lambda s: None, notify=self.sent.append,
                      state_path=self.state_path)

    def state(self):
        return json.loads(Path(self.state_path).read_text())

    def kinds(self):
        return [c[0] for c in self.ha.calls]

    def test_gate_outside_window(self):
        self.ha.add_update("update.x", "1.0", "1.1")
        result = su.run(self.ha, {}, NIGHT.replace(hour=12), sleep=lambda s: None,
                        notify=self.sent.append, state_path=self.state_path)
        self.assertEqual(result, "gated: outside window 01-05")
        self.assertEqual(self.ha.calls, [])
        self.assertIn("checked_at", self.state())

    def test_ignore_window(self):
        result = su.run(self.ha, {"ignore_window": True}, NIGHT.replace(hour=12), sleep=lambda s: None,
                        notify=self.sent.append, state_path=self.state_path)
        self.assertEqual(result, "nothing to update")

    def test_gate_not_tom_whole_period(self):
        self.ha.history_map[su.SELECT] = ["Tom", "Beboet", "Tom"]
        self.assertTrue(self.go().startswith("gated: house not Tom"))
        self.ha.history_map[su.SELECT] = []
        self.assertTrue(self.go().startswith("gated: house not Tom"))

    def test_gate_fridge_and_comfort(self):
        self.ha.history_map[su.FRIDGE] = ["off", "on", "off"]
        self.assertTrue(self.go().startswith("gated: fridge"))
        self.ha.history_map[su.FRIDGE] = ["off"]
        self.ha.history_map[su.COMFORT] = ["21", "22"]
        self.assertTrue(self.go().startswith("gated: comfort"))

    def test_power_bumps_do_not_gate(self):
        self.ha.s[su.SELECT]["state"] = "Tom"
        self.assertEqual(self.go(), "nothing to update")

    def test_one_run_per_day(self):
        self.ha.add_update("update.zigbee2mqtt_update", "2.14.3-1", "2.14.4-1")
        self.assertEqual(self.go(), "ok")
        self.ha.add_update("update.other_update", "1.0", "1.1")
        self.assertEqual(self.go(), "gated: already ran today")

    def test_now_requires_tom(self):
        self.ha.s[su.SELECT]["state"] = "Beboet"
        self.assertEqual(self.go(now=True), "gated: house not Tom")
        self.ha.s[su.SELECT]["state"] = "Tom"
        self.ha.history_map[su.SELECT] = ["Beboet"]
        self.assertEqual(self.go(now=True), "nothing to update")

    def test_pre_check_blocks(self):
        self.ha.add_update("update.x", "1.0", "1.1")
        self.ha.s[su.AUTOMATIONS[0]]["state"] = "off"
        self.assertTrue(self.go().startswith("gated: pre-check"))
        self.assertEqual(self.ha.calls, [])

    def test_selection(self):
        h = self.ha
        h.add_update("update.home_assistant_core_update", "2026.11.0", "2026.12.2", features=15)
        h.add_update("update.home_assistant_operating_system_update", "18.4", "18.5")
        h.add_update("update.home_assistant_supervisor_update", "2026.12.1", "2026.12.2")
        h.add_update("update.zigbee2mqtt_update", "2.14.3-1", "3.0.0-1")
        h.add_update("update.beszel_update", "0.21.1", "0.21.2")
        h.add_update("update.beta_update", "1.0", "1.1b2")
        h.add_update("update.stue_firmware", "8704", "8705", platform="mqtt")
        h.add_update("update.hacs_thing", "v1.0.0", "v1.0.1", platform="marketplace", features=23)
        h.add_update("update.skipme", "1.0", "1.1")
        h.s["update.skipme"]["attributes"]["skipped_version"] = "1.1"
        h.add_update("update.openziti_update", "1.7.0", "1.7.1")
        h.add_update("update.cloudflared_update", "7.0.22", "7.0.23")
        h.add_update("update.mosquitto_update", "7.1.2", "7.1.3")
        plan, skipped = su.select_updates(h.s, h.registry_map)
        self.assertEqual([p["entity"] for p in plan], [
            "update.mosquitto_update", "update.beszel_update", "hacs_placeholder"][:0] + [
            "update.mosquitto_update", "update.beszel_update", "update.hacs_thing",
            "update.cloudflared_update", "update.home_assistant_core_update"])
        why = {s["entity"]: s["why"] for s in skipped}
        self.assertIn("never automatic", why["update.home_assistant_operating_system_update"])
        self.assertIn("never automatic", why["update.home_assistant_supervisor_update"])
        self.assertEqual(why["update.zigbee2mqtt_update"], "major version jump")
        self.assertEqual(why["update.beta_update"], "prerelease")
        self.assertIn("mqtt", why["update.stue_firmware"])
        self.assertEqual(why["update.skipme"], "version skipped by user")
        self.assertEqual(why["update.openziti_update"], "one tunnel add-on per night")
        flags = {p["entity"]: p["backup_flag"] for p in plan}
        self.assertTrue(flags["update.beszel_update"])
        self.assertFalse(flags["update.hacs_thing"])

    def test_core_patch_zero_skipped(self):
        self.ha.add_update(su.CORE, "2026.11.3", "2026.12.0", features=15)
        plan, skipped = su.select_updates(self.ha.s, self.ha.registry_map)
        self.assertEqual(plan, [])
        self.assertEqual(skipped[0]["why"], "core patch 0")

    def test_full_run_order_backup_and_notify(self):
        h = self.ha
        h.add_update("update.zigbee2mqtt_update", "2.14.3-1", "2.14.4-1")
        h.add_update("update.mosquitto_update", "7.1.2", "7.1.3")
        h.add_update("update.hacs_thing", "v1.0.0", "v1.0.1", platform="marketplace", features=23)
        h.add_update(su.CORE, "2026.11.0", "2026.12.2", features=15)
        for i in range(6):
            h.backup_list.append({"backup_id": f"old{i}", "name": f"{su.BACKUP_PREFIX}old{i}",
                                  "date": f"2026-11-{i + 1:02d}", "agents": {"x": {"size": 5}}})
        h.backup_list.append({"backup_id": "manual", "name": "manual", "date": "2026-01-01",
                              "agents": {"x": {"size": 5}}})
        self.assertEqual(self.go(), "ok")
        installs = [c[1] for c in h.calls if c[0] == "install"]
        self.assertEqual(installs, ["update.mosquitto_update", "update.zigbee2mqtt_update",
                                    "update.hacs_thing", su.CORE])
        self.assertEqual(h.calls[0][0], "backup")
        self.assertNotIn(("restart",), h.calls)
        self.assertLess(h.calls.index(("check_config",)), h.calls.index(("install", su.CORE, True)))
        remaining = [b["name"] for b in h.backup_list if b["name"].startswith(su.BACKUP_PREFIX)]
        self.assertEqual(len(remaining), su.KEEP_BACKUPS)
        self.assertIn("manual", [b["name"] for b in h.backup_list])
        st = self.state()
        self.assertEqual(st["result"], "ok")
        self.assertEqual(len(st["updated"]), 4)
        self.assertTrue(st["backup"]["id"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Sommerhus opdateret", self.sent[0])

    def test_hacs_only_restarts_once(self):
        h = self.ha
        h.add_update("update.a", "v1", "v1.1", platform="marketplace", features=23)
        h.add_update("update.b", "v1", "v1.1", platform="marketplace", features=23)
        self.assertEqual(self.go(), "ok")
        self.assertEqual(h.calls.count(("restart",)), 1)
        self.assertEqual(h.calls.count(("check_config",)), 1)

    def test_bad_config_blocks_restart(self):
        h = self.ha
        h.add_update("update.a", "v1", "v1.1", platform="marketplace", features=23)
        h.config_ok = False
        self.assertEqual(self.go(), "failed")
        self.assertNotIn(("restart",), h.calls)
        self.assertIn("check_config", self.sent[0])

    def test_empty_backup_aborts(self):
        h = self.ha
        h.add_update("update.zigbee2mqtt_update", "2.14.3-1", "2.14.4-1")
        h.backup = lambda name: h.backup_list.append(
            {"backup_id": "z", "name": name, "date": "2026-12-01", "agents": {"x": {"size": 0}}})
        self.assertEqual(self.go(), "failed")
        self.assertFalse([c for c in h.calls if c[0] == "install"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("backup", self.sent[0])

    def test_gate_current_beboet_and_empty_history(self):
        self.ha.s[su.SELECT]["state"] = "Beboet"
        self.assertEqual(self.go(), "gated: house not Tom")
        self.ha.s[su.SELECT]["state"] = "Tom"
        self.ha.history_map[su.FRIDGE] = []
        self.assertTrue(self.go().startswith("gated: fridge"))
        self.ha.history_map[su.FRIDGE] = ["off"]
        self.ha.history_map[su.COMFORT] = []
        self.assertTrue(self.go().startswith("gated: comfort"))

    def test_beboet_during_run_stops_before_install(self):
        h = self.ha
        h.add_update("update.zigbee2mqtt_update", "2.14.3-1", "2.14.4-1")
        original = h.backup

        def backup(name):
            original(name)
            h.s[su.SELECT]["state"] = "Beboet"

        h.backup = backup
        self.assertEqual(self.go(), "failed")
        self.assertEqual([c for c in h.calls if c[0] == "install"], [])
        self.assertEqual(len(self.sent), 1)

    def test_version_change_during_backup_is_not_installed(self):
        h = self.ha
        h.add_update("update.zigbee2mqtt_update", "2.14.3-1", "2.14.4-1")
        original = h.backup

        def backup(name):
            original(name)
            h.s["update.zigbee2mqtt_update"]["attributes"]["latest_version"] = "3.0.0"

        h.backup = backup
        self.assertEqual(self.go(), "failed")
        self.assertEqual([c for c in h.calls if c[0] == "install"], [])

    def test_hacs_marketplace_warning_is_skipped_not_failed(self):
        h = self.ha
        h.add_update("update.hacs_thing", "v1.0.0", "v1.0.1", platform="marketplace", features=23)
        h.add_update(su.CORE, "2026.11.0", "2026.12.2", features=15)
        original = h.install

        def install(entity, flag):
            if entity == "update.hacs_thing":
                raise su.Failure("ws call_service: home_assistant_error Open the Marketplace and read the warning first")
            original(entity, flag)

        h.install = install
        self.assertEqual(self.go(), "ok")
        self.assertIn(("install", su.CORE, True), h.calls)
        self.assertIn("Marketplace", self.state()["skipped"][0]["why"])
        self.assertIn("Sprunget over", self.sent[0])

    def test_hacs_block_is_remembered_for_a_week(self):
        h = self.ha
        h.add_update("update.hacs_thing", "v1.0.0", "v1.0.1", platform="marketplace", features=23)
        original = h.install

        def install(entity, flag):
            if entity == "update.hacs_thing":
                raise su.Failure("Open the Marketplace and read the warning first")
            original(entity, flag)

        h.install = install
        self.assertEqual(self.go(), "ok")
        self.assertEqual(self.sent, [])
        h.calls.clear()
        self.assertTrue(self.state()["hacs_blocked_date"])
        res = self.go(now=True)
        self.assertEqual(res, "nothing to update")
        self.assertEqual([c for c in h.calls if c[0] == "backup"], [])

    def test_helpers_extra(self):
        self.assertTrue(su.is_pre("1.1.0-nightly.1"))
        h = self.ha
        h.add_update(su.CORE, "2026.12.3", "2027.1.1", features=15)
        plan, skipped = su.select_updates(h.s, h.registry_map)
        self.assertEqual(plan, [])
        self.assertEqual(skipped[0]["why"], "major version jump")

    def test_install_failure_stops_and_notifies_once(self):
        h = self.ha
        h.add_update("update.mosquitto_update", "7.1.2", "7.1.3")
        h.add_update("update.zigbee2mqtt_update", "2.14.3-1", "2.14.4-1")
        h.fail_install.add("update.mosquitto_update")
        self.assertEqual(self.go(), "failed")
        self.assertEqual([c[1] for c in h.calls if c[0] == "install"], ["update.mosquitto_update"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("7.1.2", self.sent[0])
        self.assertEqual(self.state()["result"][:6], "failed")

    def test_post_check_failure_notifies(self):
        h = self.ha
        h.add_update("update.zigbee2mqtt_update", "2.14.3-1", "2.14.4-1")
        h.s[su.Z2M]["state"] = "off"
        original = h.install

        def install(entity, flag):
            original(entity, flag)
            h.s[su.Z2M]["state"] = "off"

        h.s[su.Z2M]["state"] = "on"
        h.install = install
        self.assertEqual(self.go(), "failed")
        self.assertIn("zigbee2mqtt bridge", self.sent[0])

    def test_unknown_sensors_tolerated_only_after_restart(self):
        h = self.ha
        h.s[su.SENSORS[0]]["state"] = "unknown"
        self.assertEqual(su.check_health(h.s, False)[0], [f"{su.SENSORS[0]} unknown"])
        problems, pending = su.check_health(h.s, True)
        self.assertEqual((problems, pending), ([], [su.SENSORS[0]]))
        h.s[su.SENSORS[0]]["state"] = "unavailable"
        self.assertTrue(su.check_health(h.s, True)[0])

    def test_dry_writes_nothing(self):
        self.ha.add_update("update.zigbee2mqtt_update", "2.14.3-1", "2.14.4-1")
        self.assertEqual(self.go(dry=True), "dry")
        self.assertFalse(Path(self.state_path).exists())
        self.assertEqual(self.ha.calls, [])

    def test_version_helpers(self):
        self.assertTrue(su.is_pre("2026.12.0b1"))
        self.assertTrue(su.is_pre("1.2.3-rc1"))
        self.assertFalse(su.is_pre("2.14.4-1"))
        self.assertEqual(su.major("v3.6.4"), 3)
        self.assertEqual(su.core_patch("2026.12.2"), 2)


if __name__ == "__main__":
    unittest.main()
