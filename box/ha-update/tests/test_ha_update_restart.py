"""Gate logic of ha-update-restart; no SSH, containers or Home Assistant."""

import argparse
import datetime as dt
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

LOADER = importlib.machinery.SourceFileLoader("ha_update_restart", str(Path(__file__).parents[1] / "ha-update-restart"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
hur = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(hur)

AT = dt.datetime(2026, 11, 25, 10, 0, tzinfo=hur.CPH)
HOME = {"state": "0", "last_changed": "2026-11-25T08:30:00+00:00",
        "attributes": {"latitude": 55.6681, "longitude": 12.53468}}
FITNESS = {"state": "0", "attributes": {"latitude": 55.66865, "longitude": 12.53468,
                                         "radius": 25, "passive": False}}


def fix(lat, lon, accuracy=10):
    return {"attributes": {"latitude": lat, "longitude": lon, "gps_accuracy": accuracy}}


def fitness_fix(accuracy=10, age=dt.timedelta(minutes=1), offset=0):
    attrs = FITNESS["attributes"]
    return {**fix(attrs["latitude"] + offset, attrs["longitude"], accuracy),
            "last_updated": (AT - age).isoformat()}


def parcel(status, start=None, end=None):
    return {"carrier": "GLS", "barcode": "1", "status": status, "planned_from": start, "planned_to": end}


def incoming(*parcels):
    return {"attributes": {"parcels": list(parcels)}}


class MaintenanceInventory(unittest.TestCase):
    def test_running_image_and_compose_image_are_reported_separately(self):
        image_id = "sha256:local"
        running = json.dumps([
            "/homeassistant", image_id, "ha:2026.11", "home", "ha",
            "/data/compose home", "/data/compose home/compose.yaml",
        ])
        compose = json.dumps({"services": {"ha": {"image": "ha:2026.12", "environment": {"TOKEN": "secret"}}}})
        result = lambda stdout: subprocess.CompletedProcess([], 0, stdout, "")
        errors = {}
        with mock.patch.object(hur, "sh", side_effect=list(map(result, [
            "container-id", running, json.dumps(["ha@sha256:registry"]), compose,
        ]))) as shell:
            rows = hur.inventory_containers(errors)

        self.assertEqual(errors, {})
        self.assertEqual(rows, [{
            "name": "homeassistant", "project": "home", "service": "ha", "running_ref": "ha:2026.11",
            "configured_ref": "ha:2026.12", "image_id": image_id, "repo_digests": ["ha@sha256:registry"],
        }])
        self.assertIn("/data/compose home/compose.yaml", shell.call_args.args)

    def test_unavailable_registry_does_not_hide_reported_update(self):
        snapshot = {
            "core": {"version": "2026.11.3"},
            "updates": {"update.integration": {"state": "on", "attributes": {"latest_version": "1.1.0"}}},
            "marketplace": None,
        }
        errors = {}
        with mock.patch.object(hur, "probe", return_value=snapshot):
            report = hur.inventory_home_assistant(errors)

        self.assertIn("home_assistant.marketplace", errors)
        self.assertIsNone(report["marketplace_plan"])
        self.assertEqual(report["updates"][0]["target"], "1.1.0")

    def test_assist_compatibility_returns_only_the_version_guard(self):
        source = Path("custom_components/assist_auto_language/__init__.py")
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            (config / source).parent.mkdir(parents=True)
            (config / source).write_text('SUPPORTED_VERSION = "2026.11.3"\nPRIVATE_LINE = "secret"\n')
            errors = {}
            with mock.patch.object(hur, "HA_CONFIG", config):
                compatibility = hur.inventory_core_compatibility(errors)

        self.assertEqual(errors, {})
        self.assertEqual(compatibility, [
            {"domain": "assist_auto_language", "source": str(source), "supported_core": "2026.11.3"},
        ])


class EmptyGate(unittest.TestCase):
    def test_empty_long_enough(self):
        self.assertTrue(hur.empty_gate(HOME, AT)[0])

    def test_someone_home(self):
        self.assertFalse(hur.empty_gate({**HOME, "state": "1"}, AT)[0])

    def test_empty_too_briefly(self):
        self.assertFalse(hur.empty_gate({**HOME, "last_changed": "2026-11-25T08:55:00+00:00"}, AT)[0])


class GpsGate(unittest.TestCase):
    def test_far_fix_passes(self):
        ok, text = hur.gps_gate(HOME, {"Kristine": fix(55.3653, 10.4268)})
        self.assertTrue(ok)
        self.assertIn("Kristine", text)

    def test_near_fix_blocks(self):
        ok, text = hur.gps_gate(HOME, {"Mikkel": fix(55.6700, 12.5400)})
        self.assertFalse(ok)
        self.assertIn("BLOCK", text)

    def test_accuracy_eats_the_margin(self):
        # About 1.8 km away, but a 1400 m accuracy circle reaches inside 500 m.
        self.assertFalse(hur.gps_gate(HOME, {"Mikkel": fix(55.6843, 12.5347, accuracy=1400)})[0])
        self.assertTrue(hur.gps_gate(HOME, {"Mikkel": fix(55.6843, 12.5347, accuracy=50)})[0])

    def test_tracker_without_fix_is_skipped(self):
        ok, text = hur.gps_gate(HOME, {"Claudia": {"state": "unknown", "attributes": {}}, "Kristine": None})
        self.assertTrue(ok)
        self.assertIn("Claudia no fix", text)

    def test_any_near_tracker_blocks(self):
        self.assertFalse(hur.gps_gate(HOME, {"Kristine": fix(55.3653, 10.4268), "Mikkel": fix(55.669, 12.535)})[0])

    def test_fitness_passes_for_recent_precise_fix(self):
        trackers = {"Kristine": fitness_fix(accuracy=9, age=dt.timedelta(minutes=15)),
                    "Mikkel": fitness_fix(accuracy=42, offset=0.00035)}
        ok, text = hur.gps_gate(HOME, trackers, FITNESS, AT)
        self.assertTrue(ok)
        self.assertIn("Kristine Fitness", text)
        self.assertIn("Mikkel Fitness", text)

    def test_fitness_blocks_if_accuracy_circle_reaches_home(self):
        # The circle intersects Fitness but also reaches within 25 m of home.
        tracker = fitness_fix(accuracy=30, offset=-0.0001)
        self.assertFalse(hur.gps_gate(HOME, {"Mikkel": tracker}, FITNESS, AT)[0])

    def test_fitness_requires_each_near_tracker_to_pass(self):
        trackers = {"Kristine": fitness_fix(), "Mikkel": fix(55.6681, 12.53468)}
        ok, text = hur.gps_gate(HOME, trackers, FITNESS, AT)
        self.assertFalse(ok)
        self.assertIn("Kristine Fitness", text)
        self.assertIn("Mikkel 0.0 km (+-10 m) BLOCK", text)

    def test_fitness_blocks_old_future_or_nonmatching_fix(self):
        cases = (
            fitness_fix(age=dt.timedelta(minutes=15, seconds=1)),
            fitness_fix(age=dt.timedelta(seconds=-1)),
            fitness_fix(accuracy=51),
            fitness_fix(offset=0.00035),
            fitness_fix(accuracy=None),
            fitness_fix(accuracy=0),
            fitness_fix(accuracy="invalid"),
            fitness_fix(accuracy=float("nan")),
            fitness_fix(accuracy=float("inf")),
        )
        for tracker in cases:
            with self.subTest(tracker=tracker):
                self.assertFalse(hur.gps_gate(HOME, {"Mikkel": tracker}, FITNESS, AT)[0])

    def test_fitness_requires_an_active_zone_with_valid_attributes(self):
        invalid_zones = (
            None,
            {"state": "unavailable", "attributes": FITNESS["attributes"]},
            {**FITNESS, "attributes": {**FITNESS["attributes"], "passive": True}},
            {**FITNESS, "attributes": {**FITNESS["attributes"], "radius": None}},
            {**FITNESS, "attributes": {**FITNESS["attributes"], "latitude": float("nan")}},
        )
        for zone in invalid_zones:
            with self.subTest(zone=zone):
                self.assertFalse(hur.gps_gate(HOME, {"Mikkel": fitness_fix()}, zone, AT)[0])


class DeliveryGate(unittest.TestCase):
    amazon_airmee = {
        **parcel("in_transit", "2026-11-25T00:00:00+01:00", "2026-11-25T23:59:59+01:00"),
        "carrier": "Airmee", "barcode": "AM1", "url": "https://www.amazon.de/progress-tracker/package",
    }
    timed_airmee = {
        **parcel("in_transit", "2026-11-25T16:00:00+00:00", "2026-11-25T21:00:00+00:00"),
        "carrier": "Airmee", "barcode": "account1", "sender": "Amazon",
    }

    def test_nothing_incoming(self):
        self.assertTrue(hur.delivery_gate(incoming(), AT)[0])

    def test_out_for_delivery_blocks(self):
        self.assertFalse(hur.delivery_gate(incoming(parcel("out_for_delivery")), AT)[0])

    def test_window_within_an_hour_blocks(self):
        self.assertFalse(hur.delivery_gate(
            incoming(parcel("in_transit", "2026-11-25T09:45:00+00:00", "2026-11-25T11:00:00+00:00")), AT)[0])

    def test_open_window_blocks(self):
        self.assertFalse(hur.delivery_gate(
            incoming(parcel("in_transit", "2026-11-25T07:00:00+00:00", "2026-11-25T12:00:00+00:00")), AT)[0])

    def test_later_today_passes(self):
        self.assertTrue(hur.delivery_gate(
            incoming(parcel("in_transit", "2026-11-25T16:00:00+00:00", "2026-11-25T21:00:00+00:00")), AT)[0])

    def test_amazon_day_estimate_defers_to_carrier_window(self):
        state = incoming(self.amazon_airmee, self.timed_airmee)
        self.assertTrue(hur.delivery_gate(state, AT)[0])
        for hour in (16, 17):
            with self.subTest(hour=hour):
                self.assertEqual(hur.delivery_gate(state, AT.replace(hour=hour)),
                                 (False, "deliveries: Airmee account1 due 17:00 BLOCK"))

    def test_amazon_day_estimate_still_blocks_without_timed_carrier_copy(self):
        for unmatched in ({"carrier": "GLS"}, {"sender": "Other sender"}, {"status": "delivered"},
                          {"pickup": True}, {"planned_from": "2026-11-26T17:00:00+01:00"}):
            with self.subTest(unmatched=unmatched):
                state = incoming(self.amazon_airmee, {**self.timed_airmee, **unmatched})
                self.assertEqual(hur.delivery_gate(state, AT),
                                 (False, "deliveries: Airmee AM1 due 00:00 BLOCK"))

    def test_amazon_copy_out_for_delivery_still_blocks(self):
        state = incoming({**self.amazon_airmee, "status": "out_for_delivery"}, self.timed_airmee)
        self.assertEqual(hur.delivery_gate(state, AT), (False, "deliveries: Airmee AM1 out for delivery BLOCK"))

    def test_failed_amazon_attempt_defers_to_the_carriers_new_window(self):
        attempted = {**self.amazon_airmee, "status": "out_for_delivery", "planned_from": None, "planned_to": None,
                     "raw_status": "Delivery attempted - Front door / Driveway was not accessible"}
        postponed = {**self.timed_airmee, "status": "unknown", "raw_status": "Postponed",
                     "planned_from": "2026-11-26T16:00:00+00:00", "planned_to": "2026-11-26T21:00:00+00:00"}
        for state in (incoming(attempted, postponed), incoming(postponed, attempted)):
            self.assertTrue(hur.delivery_gate(state, AT)[0])
        soon = {**postponed, "planned_from": "2026-11-25T09:30:00+00:00", "planned_to": "2026-11-25T12:00:00+00:00"}
        self.assertEqual(hur.delivery_gate(incoming(attempted, soon), AT),
                         (False, "deliveries: Airmee account1 due 10:30 BLOCK"))
        for unmatched in ({"carrier": "GLS"}, {"sender": "Other sender"}, {"status": "delivered"},
                          {"pickup": True}, {"planned_from": None}):
            with self.subTest(unmatched=unmatched):
                self.assertEqual(hur.delivery_gate(incoming(attempted, {**postponed, **unmatched}), AT),
                                 (False, "deliveries: Airmee AM1 out for delivery BLOCK"))

    def test_carrier_out_for_delivery_still_blocks_before_the_window(self):
        state = incoming(self.amazon_airmee, {**self.timed_airmee, "status": "out_for_delivery"})
        allowed, verdict = hur.delivery_gate(state, AT)
        self.assertFalse(allowed)
        self.assertIn("Airmee account1 out for delivery", verdict)

    def test_timed_amazon_estimate_still_blocks(self):
        state = incoming({**self.amazon_airmee, "planned_from": "2026-11-25T10:30:00+01:00"},
                         self.timed_airmee)
        self.assertEqual(hur.delivery_gate(state, AT), (False, "deliveries: Airmee AM1 due 10:30 BLOCK"))

    def test_window_already_over_passes(self):
        self.assertTrue(hur.delivery_gate(
            incoming(parcel("in_transit", "2026-11-25T06:00:00+00:00", "2026-11-25T08:00:00+00:00")), AT)[0])

    def test_tomorrow_passes(self):
        self.assertTrue(hur.delivery_gate(incoming(parcel("in_transit", "2026-11-26T08:30:00+00:00")), AT)[0])

    def test_delivered_is_ignored(self):
        self.assertTrue(hur.delivery_gate(incoming(parcel("delivered", "2026-11-25T09:10:00+00:00")), AT)[0])

    def test_unreadable_list_blocks(self):
        self.assertFalse(hur.delivery_gate(None, AT)[0])


class HostRound(unittest.TestCase):
    def test_newest_kernel_sorts_numerically(self):
        names = ["/boot/vmlinuz-7.0.0-38-generic", "/boot/vmlinuz-7.0.0-44-generic", "/boot/vmlinuz-7.0.0-9-generic"]
        self.assertEqual(hur.newest_kernel(names), "7.0.0-44-generic")

    def test_newest_kernel_none(self):
        self.assertIsNone(hur.newest_kernel([]))

    def test_apt_pending_counts_upgrades_and_new(self):
        self.assertEqual(hur.apt_pending("x\n34 upgraded, 1 newly installed, 0 to remove and 1 not upgraded.\n"), 35)

    def test_apt_pending_ignores_phased(self):
        text = "The following upgrades have been deferred due to phasing:\n  libsqlite3-0\n" \
               "0 upgraded, 0 newly installed, 0 to remove and 1 not upgraded.\n"
        self.assertEqual(hur.apt_pending(text), 0)

    def test_apt_pending_unparsable(self):
        self.assertIsNone(hur.apt_pending("E: could not get lock"))

    def test_container_problems(self):
        rows = [{"Names": "a", "State": "running", "HealthStatus": "healthy"},
                {"Names": "b", "State": "running", "HealthStatus": "none"},
                {"Names": "c", "State": "exited", "HealthStatus": "none"},
                {"Names": "d", "State": "running", "HealthStatus": "unhealthy"},
                {"Names": "e", "State": "exited", "HealthStatus": "none"}]
        self.assertEqual(hur.container_problems(["a", "b", "c", "d", "f"], rows),
                         ["c exited", "d unhealthy", "f missing"])


class ArmBatch(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.multiple(
            hur, STATE=state, ARMED=state / "armed.json", LOCK=state / "lock",
            PENDING=state / "pending-boot.json",
        ))
        self.enterContext(mock.patch.object(hur.os, "geteuid", return_value=0))
        self.enterContext(mock.patch("builtins.print"))

    def arm(self, *flags):
        with mock.patch.object(hur.sys, "argv", ["ha-update-restart", "arm", "--note", "new", *flags]):
            hur.main()

    def test_idle_arms_new_batch(self):
        self.arm("--if-idle")
        self.assertEqual(json.loads(hur.ARMED.read_text())["note"], "new")

    def test_idle_guard_preserves_existing_batch(self):
        original = '{"note": "existing"}\n'
        hur.ARMED.write_text(original)
        with self.assertRaisesRegex(SystemExit, "already armed"):
            self.arm("--if-idle")
        self.assertEqual(hur.ARMED.read_text(), original)

    def test_idle_guard_refuses_pending_host_reboot_check(self):
        hur.PENDING.write_text('{"stamp": "previous"}\n')
        with self.assertRaisesRegex(SystemExit, "reboot check is pending"):
            self.arm("--if-idle")
        self.assertFalse(hur.ARMED.exists())

    def test_idle_guard_refuses_while_post_boot_checks_are_running(self):
        hur.PENDING.write_text('{"stamp": "previous", "boot_id": "old", "result": {}}\n')

        def wait_up(_timeout):
            with self.assertRaisesRegex(SystemExit, "reboot check is pending"):
                self.arm("--if-idle")
            return False

        with mock.patch.object(hur, "boot_id", return_value="new"), \
                mock.patch.object(hur, "wait_up", side_effect=wait_up), \
                mock.patch.object(hur, "write_result") as write_result:
            self.assertEqual(hur.cmd_post_boot(None), 1)
        write_result.assert_called_once()
        self.assertIn("HA not RUNNING", write_result.call_args.args[1]["failures"][0])
        self.assertFalse(hur.PENDING.exists())
        self.arm("--if-idle")
        self.assertTrue(hur.ARMED.exists())

    def test_manual_arm_can_still_replace_batch(self):
        hur.ARMED.write_text('{"note": "existing"}\n')
        self.arm()
        self.assertEqual(json.loads(hur.ARMED.read_text())["note"], "new")

    def test_manual_arm_still_refuses_staged_marketplace_batch(self):
        original = '{"marketplace": []}\n'
        hur.ARMED.write_text(original)
        with self.assertRaisesRegex(SystemExit, "staged Marketplace batch"):
            self.arm()
        self.assertEqual(hur.ARMED.read_text(), original)


class CoreRollout(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = root / "state"
        state.mkdir()
        config = root / "config"
        assist = config / "custom_components/assist_auto_language/__init__.py"
        assist.parent.mkdir(parents=True)
        assist.write_text('SUPPORTED_VERSIONS = ("2026.11.3", "2026.12.0")\n')
        self.amazon = config / "custom_components/amazon_orders/manifest.json"
        self.amazon.parent.mkdir()
        self.amazon.write_text('{"version":"1.3.1"}')
        self.plan = json.loads((Path(__file__).parents[1] / "rooftop-core-rollout.json").read_text())
        self.original = f"services:\n  homeassistant:\n    image: {self.plan['from']['ref']}\n".encode()
        self.candidate = self.original.replace(self.plan["from"]["ref"].encode(), self.plan["to"]["ref"].encode())
        self.enterContext(mock.patch.multiple(
            hur, STATE=state, ARMED=state / "armed.json", CORE_ROLLOUT=state / "core-plan.json",
            CORE_PREFLIGHT=state / "core-preflight.json", CORE_RECOVERY=state / "core-recovery.json",
            HA_CONFIG=config, COMPOSE=root / "compose.yaml", COMPOSE_DIR=root,
        ))
        hur.CORE_ROLLOUT.write_text(json.dumps(self.plan))
        hur.COMPOSE.write_bytes(self.original)
        archive = state / "backup"
        archive.mkdir()
        recorder = archive / "home-assistant_v2.db"
        with hur.closing(hur.sqlite3.connect(recorder)) as db:
            db.execute("CREATE TABLE schema_changes (schema_version INTEGER)")
            db.execute("INSERT INTO schema_changes VALUES (53)")
            db.commit()
        shutil.copyfile(recorder, config / recorder.name)
        verified = archive / "verified.json"
        verified.write_text(json.dumps({"file": str(recorder), "bytes": recorder.stat().st_size,
                                         "schema": 53, "quick_check": "ok"}))
        hur.CORE_PREFLIGHT.write_text(json.dumps({
            "result": "valid", "candidate_image_id": self.plan["to"]["id"],
            "compose_sha256": hur.hashlib.sha256(self.original).hexdigest(),
            "assist_sha256": hur.hashlib.sha256(assist.read_bytes()).hexdigest(),
            "integrations_sha256": hur.core_integrations_sha256(config / "custom_components"),
            "recorder_receipt": str(verified),
        }))

    def preflight_runtime(self):
        source = self.plan["from"]
        refs = {image["ref"]: image["id"] for image in self.plan.values() if isinstance(image, dict)}
        return mock.patch.multiple(
            hur, container_image=lambda: [source["ref"], source["id"]],
            probe=lambda _: {"core": {"version": source["version"]}},
            sh=lambda *cmd: mock.Mock(stdout=refs[cmd[-1]]),
        )

    def test_preflight_binds_receipt_to_current_compose_and_immutable_image(self):
        with self.preflight_runtime():
            self.assertEqual(hur.core_rollout_preflight(self.plan), self.original)
            hur.COMPOSE.write_bytes(self.original + b"# changed\n")
            with self.assertRaisesRegex(ValueError, "receipt does not match"):
                hur.core_rollout_preflight(self.plan)

    def test_preflight_rejects_non_assist_integration_source_drift(self):
        self.amazon.write_text('{"version":"1.4.0"}')
        with self.preflight_runtime():
            with self.assertRaisesRegex(ValueError, "custom integration source changed"):
                hur.core_rollout_preflight(self.plan)

    def test_core_compose_candidate_refuses_other_service_image_changes(self):
        with mock.patch.object(hur, "compose_images", side_effect=[
            {"homeassistant": self.plan["from"]["ref"], "mqtt": "before"},
            {"homeassistant": self.plan["to"]["ref"], "mqtt": "after"},
        ]):
            with self.assertRaisesRegex(ValueError, "another Compose service"):
                hur.core_compose_candidate(self.plan, self.original)

    def test_closed_window_after_preflight_does_not_consume_or_switch_core_batch(self):
        hur.ARMED.write_text(json.dumps({"core_rollout": self.plan}))
        backup = hur.STATE / "old-compose.yaml"
        backup.write_bytes(self.original)
        result = {"steps": []}
        with mock.patch.object(hur, "core_rollout_preflight", return_value=self.original), \
                mock.patch.object(hur, "core_compose_candidate", return_value=self.candidate), \
                mock.patch.object(hur, "backup", return_value=(str(backup), "storage")), \
                mock.patch.object(hur, "gates", return_value=(False, ["occupancy changed"])):
            hur.restart_core_rollout(argparse.Namespace(dry=False), {"core_rollout": self.plan}, result, "closed", set())
        self.assertIn("window changed", result["deferred"])
        self.assertTrue(hur.ARMED.exists())
        self.assertFalse(hur.CORE_RECOVERY.exists())
        self.assertEqual(hur.COMPOSE.read_bytes(), self.original)

    def test_rollout_starts_exact_image_and_records_success_after_checks(self):
        hur.ARMED.write_text(json.dumps({"core_rollout": self.plan}))
        backup = hur.STATE / "old-compose.yaml"
        backup.write_bytes(self.original)
        result = {"steps": []}
        target = self.plan["to"]
        with mock.patch.object(hur, "core_rollout_preflight", return_value=self.original), \
                mock.patch.object(hur, "core_compose_candidate", return_value=self.candidate), \
                mock.patch.object(hur, "backup", return_value=(str(backup), "storage")), \
                mock.patch.object(hur, "gates", return_value=(True, ["open"])), \
                mock.patch.object(hur, "sh") as run, mock.patch.object(hur, "settle"), \
                mock.patch.object(hur, "wait_up", return_value=True), \
                mock.patch.object(hur, "container_image", return_value=[target["ref"], target["id"]]), \
                mock.patch.object(hur, "verify", return_value={"ok": True, "failures": []}), \
                mock.patch.object(hur, "probe", return_value={"components": ["assist_auto_language"]}), \
                mock.patch.object(hur, "ha_errors", return_value=[]):
            hur.restart_core_rollout(argparse.Namespace(dry=False), {"core_rollout": self.plan}, result, "open", set())
        run.assert_any_call("docker", "compose", "-f", str(hur.COMPOSE), "up", "-d", "--no-deps", "--pull", "never",
                            "homeassistant")
        self.assertTrue(result["ok"])
        self.assertEqual(result["image_after"], target["id"])
        self.assertEqual(hur.COMPOSE.read_bytes(), self.candidate)
        self.assertFalse(hur.CORE_RECOVERY.exists())
        self.assertFalse(hur.ARMED.exists())

    def test_recovery_restores_old_compose_and_storage_before_booting_old_image(self):
        storage = hur.HA_CONFIG / ".storage"
        storage.mkdir()
        (storage / "marker").write_text("before")
        previous, tarball = hur.backup("rollout")
        (storage / "marker").write_text("after")
        hur.COMPOSE.write_bytes(self.candidate)
        recovery = {"stamp": "rollout", "plan": self.plan, "compose": previous, "storage": tarball}
        hur.write_json_atomic(hur.CORE_RECOVERY, recovery)
        source = self.plan["from"]

        def docker(*cmd):
            if "up" in cmd:
                self.assertEqual(hur.COMPOSE.read_bytes(), self.original)
                self.assertEqual((storage / "marker").read_text(), "before")

        with mock.patch.object(hur, "sh", side_effect=docker) as run, \
                mock.patch.object(hur, "wait_up", return_value=True), \
                mock.patch.object(hur, "container_image", return_value=[source["ref"], source["id"]]), \
                mock.patch.object(hur, "probe", return_value={"core": {"version": source["version"], "state": "RUNNING"}}):
            self.assertIn("restored previous Compose", hur.recover_core_rollout(recovery))
        run.assert_any_call("docker", "tag", source["id"], source["ref"])
        self.assertFalse(hur.CORE_RECOVERY.exists())


class AppDaemonReconnect(unittest.TestCase):
    START = dt.datetime(2026, 11, 25, 12, 29, tzinfo=hur.CPH)

    def test_namespace_restart(self):
        lines = ["2026-11-25 12:28:00.000000 ERROR HASS: Websocket connection lost",
                 "2026-11-25 12:30:05.000000 INFO HASS: Connected to Home Assistant 2026.11.3 with aiohttp websocket",
                 "2026-11-25 12:31:00.000000 INFO AppDaemon: Processing restart for plugin namespace 'default'",
                 "2026-11-25 12:31:01.000000 INFO AppDaemon: Calling initialize() for x"]
        got = hur.ad_summary(lines, self.START)
        self.assertTrue(got["namespace_restart"])
        self.assertEqual((got["initialized"], got["errors"]), (1, []))

    def test_cold_start_after_reboot(self):
        lines = ["2026-11-25 12:30:00.000000 INFO AppDaemon: AppDaemon Version 4.5.16 starting",
                 "2026-11-25 12:30:05.000000 INFO HASS: Connected to Home Assistant 2026.11.3 with aiohttp websocket",
                 "2026-11-25 12:30:40.000000 INFO AppDaemon: Calling initialize() for x",
                 "2026-11-25 12:30:41.000000 ERROR x: boom"]
        got = hur.ad_summary(lines, self.START)
        self.assertTrue(got["namespace_restart"])
        self.assertEqual(got["initialized"], 1)
        self.assertEqual(len(got["errors"]), 1)

    def test_counts_errors_without_log_frames(self):
        block = ["2026-11-25 12:32:00.000000 ERROR AppDaemon: " + "-" * 60,
                 "2026-11-25 12:32:00.000000 ERROR AppDaemon: Unexpected error during utility()",
                 "2026-11-25 12:32:00.000000 ERROR AppDaemon: " + "-" * 60,
                 "2026-11-25 12:32:00.000000 ERROR AppDaemon: Traceback (most recent call last):",
                 "TypeError: boom",
                 "2026-11-25 12:32:00.000000 ERROR AppDaemon: " + "-" * 60]
        lines = ["2026-11-25 12:31:00.000000 INFO AppDaemon: Processing restart for plugin namespace 'default'"]
        got = hur.ad_summary(lines + block * 39, self.START)
        self.assertEqual((got["error_count"], len(got["errors"])), (39, 20))
        self.assertTrue(all("Unexpected error" in l for l in got["errors"]))

    def test_nothing_yet(self):
        self.assertFalse(hur.ad_summary(["2026-11-25 12:00:00.000000 INFO old"], self.START)["namespace_restart"])


class Marketplace(unittest.TestCase):
    ENTITY = "update.amazon"
    DOMAIN = "amazon_orders"
    FROM = "1.3.0"
    TARGET = "1.3.1"

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.component = self.root / "custom_components" / self.DOMAIN
        self.component.mkdir(parents=True)
        self.file = self.component / "manifest.json"
        self.file.write_text("original")
        self.original = hur.component_hashes(self.component)
        self.file.write_text("replacement")
        self.target = hur.component_hashes(self.component)
        self.file.write_text("original")
        self.enterContext(mock.patch.multiple(
            hur, STATE=self.root, LOCK=self.root / "lock", ARMED=self.root / "armed.json",
            LAST=self.root / "last.json", RUNS=self.root / "runs", HA_CONFIG=self.root,
            MARKETPLACE_STATUS=self.root / "marketplace.json",
            MARKETPLACE_BACKUPS=self.root / "marketplace-backups",
        ))
        self.enterContext(mock.patch.object(hur, "now", return_value=AT))
        self.gates = self.enterContext(mock.patch.object(hur, "gates", return_value=(True, ["open"])))

    def state(self, installed=FROM, **attrs):
        return {"entity_id": self.ENTITY, "state": "on", "attributes": {
            "installed_version": installed, "latest_version": self.TARGET, "supported_features": 23, **attrs,
        }}

    def snapshot(self):
        return {
            "repositories": [{"id": "123", "domain": self.DOMAIN, "full_name": "org/integration",
                              "installed": True, "can_install": True, "pending_upgrade": True,
                              "available_version": self.TARGET, "installed_version": self.FROM,
                              "local_path": f"/config/custom_components/{self.DOMAIN}"}],
            "marketplace": {"warning_accepted": True},
            "registry": [{"entity_id": self.ENTITY, "platform": "marketplace", "unique_id": "123"}],
            "entries": [{"domain": self.DOMAIN, "state": "loaded", "disabled_by": None}],
            "updates": {self.ENTITY: self.state()},
        }

    def probe(self, request):
        if request.get("marketplace"):
            return self.snapshot()
        if request.get("marketplace_repository"):
            return {"repository": {
                "update_entity_id": self.ENTITY, "selected_tag": None, "beta": False,
                "custom": False, "version_or_commit": "version",
                "installed_version": self.FROM, "available_version": self.TARGET,
            }}
        if request.get("check_config"):
            return {"check_config": {"result": "valid"}, "repairs": []}
        if request.get("states"):
            return {"states": {self.ENTITY: self.state()}}
        raise AssertionError(request)

    def test_policy_honors_skip_hold_scope_and_failed_attempt(self):
        snapshot = self.snapshot()
        self.assertIn("eligible", hur.marketplace_plan(snapshot, {})[0]["decision"])
        self.assertIn("previously attempted", hur.marketplace_plan(snapshot, {self.ENTITY: self.TARGET})[0]["decision"])
        snapshot["updates"][self.ENTITY] = self.state(skipped_version=self.TARGET)
        self.assertIn("skipped", hur.marketplace_plan(snapshot, {})[0]["decision"])
        snapshot["updates"][self.ENTITY] = self.state()
        snapshot["repositories"][0]["domain"] = "huawei_ah100"
        self.assertIn("timing patch", hur.marketplace_plan(snapshot, {})[0]["decision"])
        snapshot["registry"] = []
        self.assertEqual(hur.marketplace_plan(snapshot, {})[0]["decision"], "separate update type")

    def test_policy_defers_minor_change(self):
        snapshot = self.snapshot()
        snapshot["repositories"][0]["available_version"] = "1.4.0"
        snapshot["updates"][self.ENTITY]["attributes"]["latest_version"] = "1.4.0"
        self.assertIn("requires review", hur.marketplace_plan(snapshot, {})[0]["decision"])

    def test_reviewed_transition_is_exact_and_preserves_skip(self):
        snapshot = self.snapshot()
        snapshot["repositories"][0].update(
            full_name="ha-parcel-integrations/ha-amazon",
            installed_version="1.3.1",
            available_version="1.4.0",
        )
        attrs = snapshot["updates"][self.ENTITY]["attributes"]
        attrs.update(installed_version="1.3.1", latest_version="1.4.0")
        self.assertIn("eligible", hur.marketplace_plan(snapshot, {})[0]["decision"])
        attrs["skipped_version"] = "1.4.0"
        self.assertIn("skipped", hur.marketplace_plan(snapshot, {})[0]["decision"])
        del attrs["skipped_version"]
        snapshot["repositories"][0]["available_version"] = "1.5.0"
        attrs["latest_version"] = "1.5.0"
        self.assertIn("requires review", hur.marketplace_plan(snapshot, {})[0]["decision"])

    def test_pending_boot_defers_marketplace_installation(self):
        with mock.patch.object(hur, "PENDING", self.root / "pending-boot.json"):
            hur.PENDING.touch()
            with mock.patch.object(hur, "prepare_marketplace") as prepare:
                self.assertEqual(hur.cmd_run(argparse.Namespace(dry=False, marketplace=True)), 0)
                prepare.assert_not_called()

    def test_closed_window_never_discovers_or_installs_updates(self):
        self.gates.return_value = (False, ["someone home"])
        with mock.patch.object(hur, "prepare_marketplace") as prepare:
            self.assertEqual(hur.cmd_run(argparse.Namespace(dry=False, marketplace=True)), 0)
        prepare.assert_not_called()
        self.assertFalse(hur.ARMED.exists())

    def test_manually_armed_batch_takes_priority(self):
        batch = {"mode": "ha", "touched": ["huawei_ah100"], "core": None}
        hur.write_json_atomic(hur.ARMED, batch)
        with mock.patch.object(hur, "prepare_marketplace") as prepare, \
                mock.patch.object(hur, "restart", side_effect=lambda a, b, result, s: result.update(ok=True)) as restart:
            self.assertEqual(hur.cmd_run(argparse.Namespace(dry=False, marketplace=True)), 0)
        prepare.assert_not_called()
        self.assertEqual(restart.call_args.args[1], batch)

    def test_interrupted_install_resumes_without_reinstall_before_one_restart(self):
        def interrupted(request):
            if request.get("marketplace_install"):
                raise subprocess.TimeoutExpired("install", 120)
            return self.probe(request)

        versions = {self.FROM: self.original, self.TARGET: self.target}
        with mock.patch.object(hur, "probe", side_effect=interrupted), \
                mock.patch.object(hur, "release_hashes", side_effect=lambda upstream, tag, domain: versions[tag]):
            batch = hur.prepare_marketplace("initial")
        self.assertEqual(batch["marketplace"][0]["decision"], "installing")
        self.assertEqual(batch["touched"], [])
        self.file.write_text("replacement")
        with mock.patch.object(hur, "probe", return_value={"states": {self.ENTITY: self.state(self.TARGET)}}), \
                mock.patch.object(hur, "prepare_marketplace") as prepare, \
                mock.patch.object(hur, "restart", side_effect=lambda a, b, result, s: result.update(ok=True)) as restart:
            self.assertEqual(hur.cmd_run(argparse.Namespace(dry=False, marketplace=True)), 0)
        prepare.assert_not_called()
        restart.assert_called_once()
        self.assertEqual(restart.call_args.args[1]["touched"], [self.DOMAIN])
        report = json.loads(hur.MARKETPLACE_STATUS.read_text())
        self.assertEqual(report["updates"][0]["decision"], "installed")
        self.assertEqual(report["attempts"][self.ENTITY], self.TARGET)

    def test_unknown_installed_tree_defers_without_calling_install(self):
        with mock.patch.object(hur, "probe", side_effect=self.probe) as probe, \
                mock.patch.object(hur, "release_hashes", return_value=self.target) as release:
            self.assertIsNone(hur.prepare_marketplace("mismatch"))
            self.assertIsNone(hur.prepare_marketplace("cooldown"))
        self.assertFalse(any("marketplace_install" in call.args[0] for call in probe.call_args_list))
        release.assert_called_once()
        self.assertIn("installed files differ", hur.MARKETPLACE_STATUS.read_text())

    def test_incomplete_install_restores_files_and_records_catalog_disagreement(self):
        backup = self.root / "saved"
        shutil.copytree(self.component, backup)
        self.file.write_text("unexpected content")
        row = {"entity_id": self.ENTITY, "domain": self.DOMAIN, "installed": self.FROM,
               "target": self.TARGET, "backup": str(backup), "original_hashes": self.original,
               "target_hashes": self.target, "decision": "installing"}
        batch = {"touched": [], "marketplace": [row]}
        self.assertTrue(hur.finish_marketplace_attempt(batch, row, self.state(self.TARGET)))
        self.assertEqual(self.file.read_text(), "original")
        self.assertEqual(batch["touched"], [])
        self.assertIn("reconcile manually", row["decision"])
        self.assertIn("reconcile manually", hur.MARKETPLACE_STATUS.read_text())

    def test_window_rechecked_after_preflight_and_backup_before_restart(self):
        args = argparse.Namespace(dry=False)
        batch = {"mode": "ha", "touched": [self.DOMAIN], "marketplace": []}
        result = {}
        self.gates.return_value = (False, ["someone home"])
        hur.write_json_atomic(hur.ARMED, batch)
        with mock.patch.object(hur, "probe", side_effect=self.probe), \
                mock.patch.object(hur, "backup", return_value=("copy", "tar")), \
                mock.patch.object(hur, "recreate") as recreate:
            hur.restart(args, batch, result, "closed")
        recreate.assert_not_called()
        self.assertTrue(hur.ARMED.exists())
        self.assertIn("window changed", result["deferred"])


if __name__ == "__main__":
    unittest.main()
