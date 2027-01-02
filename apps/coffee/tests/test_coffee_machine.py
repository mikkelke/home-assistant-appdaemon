# tests/test_coffee_machine.py - CoffeeMachine end to end on a fake AppDaemon (coffee_fake.py): what it
# publishes, a replayed brew (real plug readings, the integration's event order) into the ledger and a
# curve file, the start, the cup check and the wake, the link, who is told, beans, the water tank and who filled it,
# the advisor with a stubbed AI task, restarts, and guards against shadowing AppDaemon.
# Run from repo root: python3 -m unittest discover -s apps/coffee/tests

import ast
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import coffee_fake as fake  # noqa: E402
from coffee_fake import KRISTINE, MIKKEL, T0, TABLET  # noqa: E402

import coffee_machine as cm  # noqa: E402
import coffee_plan as cp  # noqa: E402
import coffee_publish as pub  # noqa: E402
import run_ledger  # noqa: E402

POWER = json.loads((Path(__file__).resolve().parent / "fixtures" / "plug_power.json").read_text())
TAPES = sorted((Path(__file__).resolve().parent / "fixtures").glob("tape_*.json"))
BREW_ID = f"c{int(T0)}"
COFFEE = [f"sensor.{key}" for key in cm.ENTITIES]

# AppDaemon 4.5.13's ADAPI, Hass and ADBase members and attributes (read from the box's install): an app
# attribute with one of these names breaks AppDaemon, as `_log` once did (ActorAttribution, 27.07).
APPDAEMON_NAMES = frozenset("""
AD _check_entity _check_service _config_model _create_helper _domain_service_call _entity_service_call
_get_namespace _log _logging _namespace _notify_mobile_app _plugin _sub_stack _template_command add_entity
add_namespace android_tts anyone_home app_config app_dir area_devices area_entities area_id area_name areas args
backup_full backup_partial call_service callback_counter cancel_listen_event cancel_listen_log
cancel_listen_state cancel_sequence cancel_timer check_for_entity config config_dir config_model
constrain_input_boolean constrain_input_select constrain_person constrain_presence constraints convert_utc
create_task dash_navigate dashboard_dir date datetime depends_on_module deregister_constraint
deregister_endpoint deregister_route deregister_service device_attr device_entities device_id dialogflow_v
entities entity_exists err error everyone_home fire_event format_alexa_response format_dialogflow_response
friendly_name get_ad_api get_ad_version get_alexa_error get_alexa_intent get_alexa_slot_value get_app
get_app_pin get_app_python_dependencies get_calendar_events get_callback_entries get_dialogflow_intent
get_dialogflow_slot_value get_entity get_entity_callbacks get_error_log get_history get_logbook get_main_log
get_namespace get_now get_now_ts get_pin_thread get_plugin_api get_plugin_config get_scheduler_entries
get_service_info get_state get_thread_info get_timezone get_tracker_details get_tracker_state get_trackers
get_tz_offset get_user_log global_vars info_listen_event info_listen_state info_timer integration_entities
is_device_attr label_areas label_devices label_entities label_id label_name labels last_pressed
list_namespaces list_services listen_event listen_log listen_notification_action listen_state lock log logger
media_mute media_pause media_play media_play_pause media_seek media_set_volume name namespace namespace_exists
noone_home notify notify_android notify_ios now_is_between parse_datetime parse_time parse_utc_string
persistent_notification ping plugin_config press_button process_conversation register_constraint
register_endpoint register_route register_service reload_apps reload_conversation remove_entity
remove_namespace render_template reset_timer restart_app restore_full restore_partial run_at run_at_sunrise
run_at_sunset run_daily run_every run_hourly run_in run_in_executor run_in_thread run_minutely run_once
run_script run_sequence save_namespace select_first select_last select_next select_option select_previous
set_app_pin set_error_level set_log_level set_namespace set_options set_pin_thread set_production_mode
set_state set_textvalue set_value sleep split_device_list split_entity start_app stop_app submit_to_executor
sun_down sun_up sunrise sunset time time_since_last_press timer_running toggle turn_off turn_on user_logs
""".split())


def coffee_state(app):
    return fake.last(app, "sensor.coffee_state")


def states_seen(app):
    seen = []
    for _, entity, state, _ in app.history:
        if entity == "sensor.coffee_state" and (not seen or seen[-1] != state):
            seen.append(state)
    return seen


def calls(app, service):
    return [data for name, data in app.calls if name == service]


def brew(app, ours=True, user=TABLET, power=True, brew_id=BREW_ID, start=None, **kw):
    tape = fake.synthetic_brew(brew_id, POWER["brew_2026_10_17"] if power else None, ours=ours, **kw)
    if ours:
        tape = [(0, ("op", "start", start or {"variant": "usual"}, user))] + [s for s in tape if s[1][0] != "op"]
    fake.cup_on(app)
    fake.replay(app, tape)


def seed_ledger(app, records):
    path = app.dir / "coffee_feedback.json"
    data = json.loads(path.read_text())
    data["cycles"] += records
    path.write_text(json.dumps(data))
    app._load_ledger(force=True)


def rated_usual(app, i, taste):
    usual = app._usual()
    at = fake.iso(T0 - (10 - i) * 86400)
    return {"id": f"c{int(T0) - (10 - i) * 86400}", "ts": at, "started_at": at, "duration_min": 4.0,
            "completion_class": "complete", "outcome": "complete", "source": "tablet", "variant": "usual",
            "recipe": {"id": usual["id"], "name": usual["name"], "key": cp.recipe_key(usual), "grind": 46},
            "bean": app._usual_bean(), "coverage": 0.98, "total_s": 205, "cup_g": 215.0, "drawdown_s": 60,
            "rating": taste}


class PublishTests(unittest.TestCase):
    def test_init_publishes_the_seven_entities_v1_string_leaves(self):
        app = fake.make_app()
        self.assertEqual(sorted(e for e in app.published if e.startswith("sensor.coffee_")), sorted(COFFEE))
        for entity in COFFEE:
            state, attrs, replace = app.published[entity]
            self.assertTrue(replace, entity)
            self.assertIsInstance(state, str, entity)
            self.assertEqual(attrs["v"], "1", entity)
            for key, value in attrs.items():
                self.assertTrue(pub.leaves_ok(value), (entity, key, value))
        self.assertEqual(coffee_state(app)[0], "idle")
        self.assertEqual(fake.last(app, "sensor.coffee_recipes")[0], "4 Pour Recipe")
        self.assertEqual(fake.last(app, "sensor.coffee_baseline")[0], "building")
        self.assertEqual(fake.last(app, "sensor.coffee_beans")[0], "unknown")
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "no_agent")
        self.assertEqual(fake.last(app, "sensor.coffee_live")[0], "idle")

    def test_plugin_started_republishes_all_seven(self):
        app = fake.make_app()
        before = len(app.history)
        fake.fire(app, "plugin_started")
        self.assertEqual({e for _, e, _, _ in app.history[before:]}, set(COFFEE))

    def test_the_ledger_and_recent_json_exist_from_the_start(self):
        app = fake.make_app(recipes=())
        self.assertEqual(json.loads((app.dir / "coffee_feedback.json").read_text()), {"version": 1, "cycles": []})
        self.assertTrue((app.dir / "media" / "brews").is_dir())
        recent = json.loads((app.dir / "media" / "recent.json").read_text())
        self.assertEqual((recent["v"], recent["step_s"], recent["brews"], recent["bands"]), (1, 2, [], {}))

    def test_the_machine_class_and_asleep(self):
        app = fake.make_app()
        fake.set_entity(app, "sensor.pour_over_plug_power", "0.9")
        self.assertEqual((coffee_state(app)[0], coffee_state(app)[1]["machine"]), ("asleep", "asleep"))
        fake.set_entity(app, "switch.pour_over_plug", "off")
        self.assertEqual(coffee_state(app)[1]["machine"], "off")


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = fake.make_app()
        brew(cls.app)
        fake.advance(cls.app, 30)

    def test_the_record(self):
        record = fake.ledger(self.app)[-1]
        self.assertEqual((record["id"], record["outcome"], record["source"], record["variant"], record["recipe_match"]),
                         (BREW_ID, "complete", "tablet", "usual", "sent"))
        self.assertEqual(record["first_bloom_at"], fake.iso(T0 + 28).replace(".000000", ""))
        self.assertEqual(record["enjoy_at"], cm.cf.iso(T0 + 235.1))
        self.assertEqual((record["total_s"], record["drawdown_s"]), (207, 62))
        self.assertEqual((record["cup_g"], record["water_ml"]), (217.4, 255.0))
        self.assertGreaterEqual(record["coverage"], 0.95)
        self.assertEqual((record["run_id"], record["dose_g"], record["dose_basis"]), ("r1", 15.0, "sent"))
        self.assertEqual(record["completion_class"], "complete")
        self.assertIn("picked_up_at", record)
        self.assertEqual((record["who"], record["notify"], record["push"]), ("none", "none", "none"))
        self.assertEqual(record["recipe"]["key"], cp.recipe_key(cp.normalize(fake.USUAL)))

    def test_one_run_for_the_maintenance_rows(self):
        self.assertEqual(len(run_ledger.ledger(fake.ledger(self.app)).runs), 1)

    def test_the_curve_file_has_one_value_a_second(self):
        data = json.loads((self.app.dir / "media" / "brews" / f"{BREW_ID}.json").read_text())
        self.assertEqual((data["id"], data["step_s"], data["end_s"]), (BREW_ID, 1, 207))
        self.assertEqual(len(data["cup"]), 208)
        self.assertEqual(len(data["water"]), 208)
        self.assertEqual(data["water"][-1], 2550)
        self.assertEqual([idx for _, idx in data["pours"]], [0, 1, 2, 3])
        self.assertEqual(data["t0"], T0 + 28)

    def test_the_states_it_walked_through(self):
        self.assertEqual(states_seen(self.app), ["idle", "starting", "grinding", "brewing", "ready", "picked_up",
                                                 "idle"])

    def test_live_once_a_second_and_state_only_at_transitions(self):
        live = [t for t, e, s, _ in self.app.history if e == "sensor.coffee_live" and T0 + 28 <= t <= T0 + 235]
        self.assertGreaterEqual(len(live), 200)
        state = [t for t, e, s, _ in self.app.history if e == "sensor.coffee_state" and T0 <= t <= T0 + 300]
        self.assertLess(len(state), 40)

    def test_coffee_live_ends_with_the_curve(self):
        state, attrs = fake.last(self.app, "sensor.coffee_live")
        self.assertEqual((state, attrs["brew_id"], attrs["end_s"]), ("ended", BREW_ID, "207"))
        self.assertEqual(len(attrs["cup"].split(",")), 208)

    def test_one_house_event_at_ready(self):
        reports = [d for e, d in self.app.fired if e == "house_events_report"]
        self.assertEqual(reports, [{"icon": "mdi:coffee", "text": "Coffee ready", "effect": "217 g"}])

    def test_recent_json(self):
        doc = json.loads((self.app.dir / "media" / "recent.json").read_text())
        self.assertEqual([b["id"] for b in doc["brews"]], [BREW_ID])
        self.assertEqual(doc["step_s"], 2)
        self.assertEqual(len(doc["brews"][0]["cup"]), 104)

    def test_the_brews_entity(self):
        state, attrs = fake.last(self.app, "sensor.coffee_brews")
        self.assertEqual(attrs["brews"][0]["id"], BREW_ID)
        self.assertEqual(attrs["brews"][0]["total_s"], "207")
        self.assertEqual(attrs["brews_60d"], "1")
        self.assertTrue(attrs["last_curve"])

    def test_the_link_went_on_for_the_brew_and_off_ten_minutes_later(self):
        app = fake.make_app()
        brew(app)
        self.assertEqual(calls(app, "switch/turn_on"), [{"entity_id": "switch.xbloom_studio_connect"}])
        picked_up = fake.ledger(app)[-1]["picked_up_at"]
        quiet_end = cm.cf.epoch(picked_up) + 600
        fake.advance(app, quiet_end - 5 - app.now)
        self.assertEqual(calls(app, "switch/turn_off"), [])
        fake.advance(app, 20)
        self.assertEqual(len(calls(app, "switch/turn_off")), 1)


class RecordedTapeTests(unittest.TestCase):
    """Real brews cut out of the recorder with scripts/coffee_tape.py."""

    def test_every_recorded_brew_gives_a_record_and_a_curve_a_second(self):
        if not TAPES:
            self.skipTest("no recorded brew yet")
        for path in TAPES:
            with self.subTest(path.name):
                doc = json.loads(path.read_text())
                start = cm.cf.epoch(doc["start"])
                app = fake.make_app(now=start)
                fake.replay(app, [(t, tuple(step)) for t, step in doc["tape"]], start=start)
                fake.advance(app, 60)
                record = [r for r in fake.ledger(app) if r.get("first_bloom_at")][-1]
                for key in ("first_bloom_at", "enjoy_at", "total_s", "drawdown_s", "cup_g", "water_ml", "coverage"):
                    self.assertIn(key, record)
                data = json.loads((app.dir / "media" / "brews" / f"{record['id']}.json").read_text())
                self.assertLessEqual(len(data["cup"]), data["end_s"] + 1)
                self.assertGreater(len(data["water"]), 0.9 * data["end_s"])


class StartTests(unittest.TestCase):
    def test_starting_then_grinding(self):
        app = fake.make_app()
        fake.op(app, "start", {"variant": "usual"})
        self.assertEqual(coffee_state(app)[0], "starting")
        self.assertEqual(calls(app, "switch/turn_on"), [{"entity_id": "switch.xbloom_studio_connect"}])
        self.assertEqual(calls(app, "xbloom/start_brew"), [])
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready")
        sent = calls(app, "xbloom/start_brew")
        self.assertEqual(sent, [{"return_response": True, "recipe_name": "4 Pour Recipe",
                                 "context": {"coffee_brew_id": BREW_ID}}])
        fake.fire(app, "xbloom_brew_started", {"recipe_name": "4 Pour Recipe", "run_id": "r1",
                                               "context": {"coffee_brew_id": BREW_ID}})
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["brew_id"], attrs["source"], attrs["variant"]),
                         ("grinding", BREW_ID, "tablet", "usual"))

    def test_a_second_start_while_starting_does_nothing(self):
        app = fake.make_app()
        fake.op(app, "start", {"variant": "usual"})
        fake.advance(app, 2)
        fake.op(app, "start", {"variant": "usual"}, user_id=MIKKEL)
        fake.fire(app, "xbloom_connect_ready")
        self.assertEqual(len(calls(app, "xbloom/start_brew")), 1)
        self.assertEqual(coffee_state(app)[1]["brew_id"], BREW_ID)

    def test_a_refusal_is_start_failed_with_the_machines_reason_then_idle(self):
        app = fake.make_app()
        fake.op(app, "start", {"variant": "usual"})
        fake.fire(app, "xbloom_connect_failed", {"reason": "machine_busy"})
        self.assertEqual(len(calls(app, "xbloom/start_brew")), 1)
        fake.fire(app, "xbloom_brew_failed", {"reason": "machine_not_found", "recipe_name": "4 Pour Recipe",
                                              "run_id": "r1", "context": {"coffee_brew_id": BREW_ID}})
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["start_error"]), ("start_failed", "machine_not_found"))
        fake.advance(app, 70)
        self.assertEqual(coffee_state(app)[0], "idle")
        self.assertEqual(fake.ledger(app), [])

    def test_no_answer_after_45_s(self):
        app = fake.make_app()
        app.responses["xbloom/start_brew"] = fake.ok({"run_id": None, "duplicate": True})
        fake.op(app, "start", {"variant": "usual"})
        fake.advance(app, 16)
        self.assertEqual(len(calls(app, "xbloom/start_brew")), 1)
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["start_error"]), ("start_failed", "machine_busy"))
        app2 = fake.make_app()
        app2.responses["xbloom/start_brew"] = {"success": False, "error": {"message": "x"}}
        fake.op(app2, "start", {"variant": "usual"})
        fake.advance(app2, 16)
        self.assertEqual(coffee_state(app2)[1]["start_error"], "no_answer")
        app3 = fake.make_app()
        fake.op(app3, "start", {"variant": "usual"})
        fake.advance(app3, 44)
        self.assertEqual(coffee_state(app3)[0], "starting")
        fake.advance(app3, 2)
        self.assertEqual(coffee_state(app3)[1]["start_error"], "no_answer")

    def test_the_start_goes_at_once_on_a_live_link(self):
        app = fake.make_app()
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.op(app, "start", {"variant": "usual"})
        self.assertEqual(len(calls(app, "xbloom/start_brew")), 1)
        self.assertEqual(calls(app, "switch/turn_on"), [])

    def test_without_the_recipe_in_the_library(self):
        app = fake.make_app(recipes=())
        fake.op(app, "start", {"variant": "usual"})
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["start_error"]), ("start_failed", "recipe_not_found"))
        self.assertEqual(calls(app, "xbloom/start_brew"), [])

    def test_tweak_once_and_another_recipe(self):
        app = fake.make_app()
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.op(app, "start", {"variant": "tweak", "dose": "16", "grind_size": 44}, user_id=MIKKEL)
        self.assertEqual(calls(app, "xbloom/start_brew")[-1]["grind_size"], 44)
        self.assertEqual(calls(app, "xbloom/start_brew")[-1]["dose"], 16.0)
        self.assertEqual(coffee_state(app)[1]["variant"], "tweak")
        self.assertEqual(coffee_state(app)[1]["source"], "phone")
        app = fake.make_app()
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.op(app, "start", {"variant": "other", "recipe_id": "7654321"}, as_text=False)
        self.assertEqual(calls(app, "xbloom/start_brew")[-1]["recipe_name"], "Iced")

    def test_the_last_recipe_brewed_becomes_the_one_the_button_brews(self):
        app = fake.make_app()
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.op(app, "start", {"variant": "other", "recipe_id": "7654321"}, as_text=False)
        brew_id = coffee_state(app)[1]["brew_id"]
        fake.fire(app, "xbloom_brew_started", {"recipe_name": "Iced", "total_pours": 2, "run_id": "r1",
                                               "context": {"coffee_brew_id": brew_id}})
        fake.set_entity(app, "sensor.xbloom_studio_brew_status", "grinding")
        self.assertEqual(coffee_state(app)[1]["variant"], "other")
        self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"], "7654321")
        again = fake.make_app(state_dir=app.dir, now=app.now + 1, states=app.states)
        self.assertEqual(fake.last(again, "sensor.coffee_recipes")[1]["usual_id"], "7654321")

    def test_select_makes_a_recipe_the_one_the_button_brews(self):
        app = fake.make_app()
        fake.op(app, "select", {"recipe_id": "7654321"})
        self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"], "7654321")
        fake.op(app, "select", {"recipe_id": "nope"})
        self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"], "7654321")

    def test_a_tweak_sends_grind_and_temperature_for_this_brew_only(self):
        app = fake.make_app()
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.op(app, "start", {"variant": "tweak", "grind_size": 42, "temperature": 90})
        sent = calls(app, "xbloom/start_brew")[-1]
        self.assertEqual((sent["grind_size"], sent["temperature"]), (42, 90.0))
        recipe = app._tracker.brew["recipe"]
        self.assertEqual((recipe["grind"], [p["temp_c"] for p in recipe["pours"]]), (42, [90.0] * 4))
        self.assertEqual(calls(app, "xbloom/update_recipe"), [])
        self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"], "81696")

    def test_a_tweaked_brew_saves_into_its_recipe_while_it_runs(self):
        app = fake.make_app()
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.op(app, "start", {"variant": "tweak", "dose": 16, "ratio": 16, "grind_size": 42, "temperature": 90})
        brew_id = app._tracker.brew["id"]
        app.responses["xbloom/get_recipe"] = fake.ok({"recipe": dict(fake.USUAL)})
        app.responses["xbloom/update_recipe"] = fake.ok({"ok": True, "name": "4 Pour Recipe"})
        fake.op(app, "save_brew", {"brew_id": brew_id})
        saved = json.loads(calls(app, "xbloom/update_recipe")[0]["recipe_json"])
        self.assertEqual((saved["id"], saved["dose_g"], saved["ratio"], saved["grind_size"]), ("81696", 16.0, "1:16", 42))
        self.assertAlmostEqual(sum(p["volume_ml"] for p in saved["pours"]), 256.0, delta=0.2)
        self.assertEqual({p["temperature_c"] for p in saved["pours"]}, {90.0})
        self.assertEqual(calls(app, "xbloom/get_recipe")[-1]["name"], "4 Pour Recipe")

    def test_a_tweaked_brew_saves_as_a_new_recipe_that_becomes_the_selected_one(self):
        app = fake.make_app()
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.op(app, "start", {"variant": "tweak", "grind_size": 42})
        brew_id = app._tracker.brew["id"]
        stored = {**fake.USUAL, "share_url": "https://share", "pours": [{**p, "id": 7, "recipe_id": 81696}
                                                                         for p in fake.USUAL["pours"]]}
        app.responses["xbloom/get_recipe"] = fake.ok({"recipe": stored})
        app.responses["xbloom/add_recipe"] = fake.ok({"ok": True, "name": "Fine 42"})
        new = {k: v for k, v in fake.USUAL.items() if k != "id"} | {"name": "Fine 42", "grinder_size": 42}
        app.responses["xbloom/list_recipes"] = fake.ok({"recipes": [fake.USUAL, fake.OTHER, new]})
        fake.op(app, "save_brew", {"brew_id": brew_id, "new_name": " Fine 42 "})
        self.assertEqual(calls(app, "xbloom/update_recipe"), [])
        added = json.loads(calls(app, "xbloom/add_recipe")[0]["recipe_json"])
        self.assertEqual((added["name"], added["grind_size"], "id" in added, "share_url" in added), ("Fine 42", 42, False,
                                                                                                    False))
        self.assertEqual([("id" in p, "recipe_id" in p) for p in added["pours"]], [(False, False)] * 4)
        self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"], "Fine 42")

    def test_save_as_new_refuses_a_name_already_in_the_library(self):
        app = fake.make_app()
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.op(app, "start", {"variant": "tweak", "grind_size": 42})
        fake.op(app, "save_brew", {"brew_id": app._tracker.brew["id"], "new_name": fake.OTHER["name"]})
        self.assertEqual(calls(app, "xbloom/add_recipe"), [])
        self.assertEqual(calls(app, "xbloom/update_recipe"), [])

    def test_save_brew_for_an_unknown_brew_does_nothing(self):
        app = fake.make_app()
        fake.op(app, "save_brew", {"brew_id": "c1"})
        self.assertEqual(calls(app, "xbloom/update_recipe"), [])
        self.assertTrue(any(level == "WARNING" for level, _ in app.logs))

    def test_invalid_ops_are_ignored(self):
        app = fake.make_app()
        for name, data in (("start", {"variant": "tweak", "dose": 99}), ("start", {"variant": "tweak", "temperature": 99}),
                           ("start", {"variant": "espresso"}),
                           ("brew", {}), ("notify", {"person": "bob"}), ("rate", {"brew_id": "c1", "taste": "meh"})):
            fake.op(app, name, data)
        fake.fire(app, "coffee_command", {"op": "start", "data": "{not json"}, TABLET)
        self.assertEqual(coffee_state(app)[0], "idle")
        self.assertEqual(calls(app, "xbloom/start_brew"), [])
        self.assertTrue(any(level == "WARNING" for level, _ in app.logs))

    def test_stop_pause_and_resume_call_the_integration(self):
        app = fake.make_app()
        fake.set_entity(app, "sensor.xbloom_studio_brew_status", "grinding")
        fake.op(app, "pause")
        fake.set_entity(app, "binary_sensor.xbloom_studio_brew_paused", "on")
        fake.op(app, "resume")
        fake.set_entity(app, "binary_sensor.xbloom_studio_brew_paused", "off")
        fake.op(app, "stop")
        self.assertEqual([n for n, _ in app.calls if n.startswith("xbloom/brew") or n == "xbloom/stop_brew"],
                         ["xbloom/brew_pause", "xbloom/brew_resume", "xbloom/stop_brew"])
        fake.set_entity(app, "sensor.xbloom_studio_brew_status", "idle")
        self.assertEqual(coffee_state(app)[1]["stop_reason"], "home_assistant")


class CupTests(unittest.TestCase):
    def scale(self, app, grams):
        fake.set_entity(app, "sensor.xbloom_studio_scale_weight", grams)

    def cups(self, app):
        seen = []
        for _, entity, _, attrs in app.history:
            if entity == "sensor.coffee_state" and (not seen or seen[-1] != attrs["cup"]):
                seen.append(attrs["cup"])
        return seen

    def test_readied_at_rest_without_the_cup_waits_for_it_then_starts_by_itself(self):
        app = fake.make_app(cup=False)
        self.scale(app, "-113.64")
        fake.advance(app, 2)
        self.assertEqual(coffee_state(app)[1]["cup"], "absent")
        fake.op(app, "start", {"variant": "usual"})
        state, attrs = coffee_state(app)
        brew_id = attrs["brew_id"]
        self.assertEqual((state, attrs["cup"], brew_id), ("awaiting_cup", "absent", f"c{int(app.now)}"))
        self.assertEqual(calls(app, "switch/turn_on"), [{"entity_id": "switch.xbloom_studio_connect"}])
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        for grams in ("-105.72", "13.91", "220.41", "163.35"):
            self.scale(app, grams)
            fake.advance(app, 0.2)
        fake.advance(app, 1.3)
        self.assertEqual(coffee_state(app)[0], "awaiting_cup")
        self.assertEqual(calls(app, "xbloom/start_brew"), [])
        fake.advance(app, 0.3)
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["cup"], attrs["brew_id"]), ("starting", "present", brew_id))
        self.assertEqual(calls(app, "xbloom/start_brew"), [{"return_response": True, "recipe_name": "4 Pour Recipe",
                                                            "context": {"coffee_brew_id": brew_id}}])

    def test_the_cup_on_before_the_dripper_and_the_magnet_cup_come_off_starts_at_once(self):
        app = fake.make_app(cup=False)
        for grams in ("270.8", "231.2", "157.2"):
            self.scale(app, grams)
            fake.advance(app, 3)
        self.assertEqual(coffee_state(app)[1]["cup"], "present")
        fake.op(app, "start", {"variant": "usual"})
        self.assertEqual(coffee_state(app)[0], "starting")

    def test_an_unknown_cup_waits_and_the_cup_is_already_on_starts_at_once(self):
        app = fake.make_app(cup=False)
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.op(app, "start", {"variant": "usual"})
        self.assertEqual(coffee_state(app)[:1] + (coffee_state(app)[1]["cup"],), ("awaiting_cup", "unknown"))
        self.assertEqual(calls(app, "xbloom/start_brew"), [])
        fake.op(app, "cup_confirmed", user_id=MIKKEL)
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["cup"]), ("starting", "present"))
        self.assertEqual(len(calls(app, "xbloom/start_brew")), 1)

    def test_the_cup_is_already_on_counts_only_while_waiting_and_never_after_a_lift(self):
        app = fake.make_app(cup=False)
        fake.op(app, "cup_confirmed")
        self.assertEqual((coffee_state(app)[0], coffee_state(app)[1]["cup"]), ("idle", "unknown"))
        self.scale(app, "-270.6")
        fake.advance(app, 2)
        fake.op(app, "start", {"variant": "usual"})
        fake.op(app, "cup_confirmed")
        self.assertEqual(coffee_state(app)[0], "awaiting_cup")
        self.assertEqual(calls(app, "xbloom/start_brew"), [])

    def test_the_magnet_cup_is_no_cup(self):
        app = fake.make_app(cup=False)
        fake.op(app, "start", {"variant": "usual"})
        self.scale(app, "39.6")
        fake.advance(app, 30)
        self.assertEqual((coffee_state(app)[0], coffee_state(app)[1]["cup"]), ("awaiting_cup", "unknown"))

    def test_cancel_stop_or_two_minutes_without_a_cup_leave_nothing(self):
        app = fake.make_app(cup=False)
        for end in ("cancel", "stop"):
            fake.op(app, "start", {"variant": "usual"})
            self.assertEqual(coffee_state(app)[0], "awaiting_cup")
            fake.op(app, end)
            self.assertEqual(coffee_state(app)[0], "idle")
            fake.advance(app, 5)
        fake.op(app, "start", {"variant": "usual"})
        fake.advance(app, 119)
        self.assertEqual(coffee_state(app)[0], "awaiting_cup")
        fake.advance(app, 1)
        self.assertEqual(coffee_state(app)[0], "idle")
        self.assertEqual((calls(app, "xbloom/start_brew"), calls(app, "xbloom/stop_brew"), fake.ledger(app)),
                         ([], [], []))
        self.assertEqual([m.split(": ", 1)[1] for _, m in app.logs if " dropped: " in m], ["cancelled", "cancelled",
                                                                                             "no cup"])
        fake.op(app, "cancel")
        self.assertEqual(coffee_state(app)[0], "idle")

    def test_a_brew_started_on_the_machine_ends_the_wait(self):
        app = fake.make_app(cup=False)
        fake.op(app, "start", {"variant": "usual"})
        fake.set_entity(app, "sensor.xbloom_studio_brew_status", "grinding")
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["source"]), ("grinding", "machine"))
        self.assertIn("the machine started a brew", " ".join(m for _, m in app.logs))
        self.assertEqual(calls(app, "xbloom/start_brew"), [])

    def test_a_restart_drops_the_wait_and_forgets_the_cup_until_the_next_frame(self):
        app = fake.make_app(cup=False)
        self.scale(app, "-113.64")
        fake.advance(app, 2)
        fake.op(app, "start", {"variant": "usual"})
        self.assertEqual(coffee_state(app)[0], "awaiting_cup")
        again = fake.make_app(state_dir=app.dir, now=app.now + 1, states=app.states, cup=False)
        self.assertEqual((coffee_state(again)[0], coffee_state(again)[1]["cup"]), ("idle", "unknown"))
        fake.set_entity(again, "sensor.xbloom_studio_scale_weight", "157.16")
        fake.advance(again, 2)
        self.assertEqual(coffee_state(again)[1]["cup"], "present")
        self.assertEqual(calls(again, "xbloom/start_brew"), [])

    def test_a_sleeping_machine_is_nudged_awake_for_a_bounded_while(self):
        app = fake.make_app(cup=False)
        fake.set_entity(app, "sensor.pour_over_plug_power", "0.8")
        fake.op(app, "connect")
        self.assertEqual((len(calls(app, "switch/turn_on")), calls(app, "xbloom/back_to_home")), (1, []))
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        self.assertEqual(len(calls(app, "xbloom/back_to_home")), 1)
        fake.advance(app, 5)
        self.assertEqual(len(calls(app, "xbloom/back_to_home")), 2)
        fake.advance(app, cm.WAKE_NUDGES * cm.WAKE_CHECK_S + 60)
        self.assertEqual(len(calls(app, "xbloom/back_to_home")), cm.WAKE_NUDGES)
        awake = fake.make_app(cup=False)
        fake.op(awake, "connect")
        fake.fire(awake, "xbloom_connect_ready", {"summary": {}})
        fake.advance(awake, 30)
        self.assertEqual(calls(awake, "xbloom/back_to_home"), [])

    def test_repeated_connects_keep_one_chain_of_nudges(self):
        app = fake.make_app(cup=False)
        fake.set_entity(app, "sensor.pour_over_plug_power", "0.8")
        fake.op(app, "connect")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        for _ in range(10):
            fake.advance(app, 1)
            fake.op(app, "connect")
            fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        self.assertEqual(len(calls(app, "xbloom/back_to_home")), 3)
        fake.advance(app, cm.WAKE_NUDGES * cm.WAKE_CHECK_S + 60)
        self.assertEqual(len(calls(app, "xbloom/back_to_home")), cm.WAKE_NUDGES)

    def test_no_nudge_follows_a_start_that_went_out(self):
        app = fake.make_app(cup=False)
        self.scale(app, "-270.6")
        fake.advance(app, 2)
        fake.set_entity(app, "sensor.pour_over_plug_power", "0.8")
        fake.op(app, "start", {"variant": "usual"})
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        self.scale(app, "270.8")
        fake.advance(app, 2)
        self.assertEqual(len(calls(app, "xbloom/start_brew")), 1)
        before = len(calls(app, "xbloom/back_to_home"))
        fake.advance(app, 60)
        self.assertEqual(len(calls(app, "xbloom/back_to_home")), before)

    def test_waking_zeroes_the_scale_and_ends_the_nudges(self):
        app = fake.make_app(cup=False)
        self.scale(app, "-270.6")
        fake.advance(app, 2)
        fake.set_entity(app, "sensor.pour_over_plug_power", "0.8")
        self.scale(app, "50.0")
        self.assertEqual(coffee_state(app)[1]["cup"], "unknown")
        fake.op(app, "start", {"variant": "usual"})
        self.assertEqual(coffee_state(app)[0], "awaiting_cup")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        self.scale(app, "0.0")
        fake.set_entity(app, "sensor.pour_over_plug_power", "2.1")
        fake.advance(app, 10)
        self.assertEqual(len(calls(app, "xbloom/back_to_home")), 1)
        self.scale(app, "270.8")
        fake.advance(app, 2)
        self.assertEqual((coffee_state(app)[0], coffee_state(app)[1]["cup"]), ("starting", "present"))

    def test_the_emptied_cup_back_after_a_pickup_starts_the_next_cup_at_once(self):
        app = fake.make_app()
        brew(app, power=False)
        self.assertEqual((coffee_state(app)[0], coffee_state(app)[1]["cup"]), ("picked_up", "absent"))
        self.scale(app, "-2.6")
        fake.advance(app, 2)
        self.assertEqual(coffee_state(app)[1]["cup"], "present")
        fake.op(app, "start", {"variant": "usual"})
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["cup"]), ("starting", "present"))
        self.assertEqual(len(calls(app, "xbloom/start_brew")), 2)

    def test_a_wake_noticed_after_the_cup_was_seen_holds_no_cup(self):
        app = fake.make_app(cup=False)
        fake.set_entity(app, "sensor.pour_over_plug_power", "0.8")
        self.scale(app, "270.8")
        fake.advance(app, 2)
        self.assertEqual(coffee_state(app)[1]["cup"], "present")
        fake.set_entity(app, "sensor.pour_over_plug_power", "2.1")
        for grams in ("-113.64", "-0.04"):
            self.scale(app, grams)
            fake.advance(app, 2)
        fake.op(app, "start", {"variant": "usual"})
        self.assertEqual((coffee_state(app)[0], coffee_state(app)[1]["cup"]), ("awaiting_cup", "unknown"))

    def test_a_cup_seen_on_a_link_that_went_is_unknown_until_the_next_frame(self):
        app = fake.make_app(cup=False)
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        self.scale(app, "-113.64")
        fake.advance(app, 2)
        self.assertEqual(coffee_state(app)[1]["cup"], "absent")
        fake.fire(app, "xbloom_connect_auto_stopped", {"reason": "idle_timeout"})
        self.assertEqual(coffee_state(app)[1]["cup"], "unknown")
        self.scale(app, "157.16")
        fake.advance(app, 2)
        self.assertEqual(coffee_state(app)[1]["cup"], "present")

    def test_a_brew_left_on_the_scale_is_not_picked_up_when_the_machine_falls_asleep(self):
        doc = json.loads((Path(__file__).resolve().parent / "fixtures" / "tape_2026-10-20.json").read_text())
        start = cm.cf.epoch(doc["start"])
        app = fake.make_app(now=start, cup=False)
        fake.replay(app, [(t, tuple(step)) for t, step in doc["tape"] if t < 320], start=start)
        fake.advance(app, 600)
        self.assertEqual(coffee_state(app)[0], "ready")
        self.scale(app, "50.0")
        fake.advance(app, 2.2)
        fake.set_entity(app, "sensor.pour_over_plug_power", "0.7")
        fake.advance(app, 30)
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["machine"], attrs["cup"]), ("ready", "asleep", "unknown"))
        self.assertNotIn("picked_up_at", attrs)
        self.assertNotIn("picked_up_at", [r for r in fake.ledger(app) if r.get("first_bloom_at")][-1])

    def test_the_recorded_brew_had_its_cup_on_before_the_hold(self):
        doc = json.loads((Path(__file__).resolve().parent / "fixtures" / "tape_2026-10-20.json").read_text())
        start = cm.cf.epoch(doc["start"])
        app = fake.make_app(now=start, cup=False)
        fake.replay(app, [(t, tuple(step)) for t, step in doc["tape"]], start=start)
        fake.advance(app, 60)
        self.assertEqual(states_seen(app), ["idle", "starting", "grinding", "brewing", "ready", "picked_up"])
        self.assertEqual(self.cups(app), ["unknown", "absent", "present", "unknown", "present", "absent"])


class LinkTests(unittest.TestCase):
    def test_an_idle_held_link_is_connected_though_silent(self):
        app = fake.make_app()
        fake.op(app, "connect")
        self.assertEqual(coffee_state(app)[1]["link"], "connecting")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        self.assertEqual(coffee_state(app)[1]["link"], "connected")
        fake.advance(app, 120)
        self.assertEqual(coffee_state(app)[1]["link"], "connected")
        fake.fire(app, "xbloom_connect_auto_stopped", {"reason": "idle_timeout"})
        fake.set_entity(app, "switch.xbloom_studio_connect", "off")
        self.assertEqual(coffee_state(app)[1]["link"], "not_connected")

    def test_a_failed_connect_and_a_switch_turned_off(self):
        app = fake.make_app()
        app.switch_follows = False
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.fire(app, "xbloom_connect_ready", {"summary": {}})
        fake.fire(app, "xbloom_connect_failed", {"reason": "connection_lost"})
        self.assertEqual(coffee_state(app)[1]["link"], "connecting")
        fake.set_entity(app, "switch.xbloom_studio_connect", "off")
        self.assertEqual(coffee_state(app)[1]["link"], "not_connected")

    def test_a_held_link_stays_connected_through_a_silent_grind_or_pause(self):
        app = fake.make_app()
        tape = [s for s in fake.synthetic_brew(BREW_ID, None) if s[0] <= 60 and s[1][0] != "call"]
        fake.replay(app, tape)
        fake.set_entity(app, "sensor.xbloom_studio_scale_weight", "40.0")
        fake.advance(app, 30)
        self.assertEqual(coffee_state(app)[1]["link"], "connected")
        self.assertEqual(fake.last(app, "sensor.coffee_live")[0], "live")
        self.assertTrue(all(app._tracker.curve.fresh[-30:]))

    def test_a_running_brew_on_a_link_we_lost_is_judged_by_its_frames(self):
        app = fake.make_app()
        tape = [s for s in fake.synthetic_brew(BREW_ID, None) if s[0] <= 60 and s[1][0] != "call"]
        fake.replay(app, tape)
        fake.fire(app, "xbloom_connect_stopped", {})
        fake.set_entity(app, "switch.xbloom_studio_connect", "off")
        fake.set_entity(app, "sensor.xbloom_studio_scale_weight", "40.0")
        self.assertEqual(coffee_state(app)[1]["link"], "connected")
        fake.advance(app, 15)
        self.assertEqual(coffee_state(app)[1]["link"], "not_connected")
        self.assertEqual(fake.last(app, "sensor.coffee_live")[0], "stale")


class RestoreTests(unittest.TestCase):
    def test_values_restored_by_an_ha_restart_are_no_news(self):
        app = fake.make_app()
        fake.set_entity(app, "sensor.xbloom_studio_brew_status", "grinding")
        fake.advance(app, 30)
        for entity in ("event.xbloom_studio_brew_event", "sensor.xbloom_studio_scale_weight",
                       "sensor.xbloom_studio_status_updated"):
            fake.set_entity(app, entity, "unavailable")
        fake.set_entity(app, "event.xbloom_studio_brew_event", fake.iso(app.now - 3600),
                        {"event_type": "brew_done", "recipe_name": ""})
        fake.set_entity(app, "sensor.xbloom_studio_scale_weight", "216.0")
        fake.set_entity(app, "sensor.xbloom_studio_status_updated", fake.iso(app.now - 3600))
        state, attrs = coffee_state(app)
        self.assertEqual((state, attrs["link"]), ("grinding", "not_connected"))
        self.assertIsNone(app._tracker.cup)


class ConnectTests(unittest.TestCase):
    def test_a_rise_through_10_w_turns_connect_on_at_once(self):
        app = fake.make_app()
        fake.set_entity(app, "sensor.pour_over_plug_power", "38.0")
        self.assertEqual(len(calls(app, "switch/turn_on")), 1)

    def test_one_trigger_per_brew_not_one_per_heater_pulse(self):
        app = fake.make_app()
        app.switch_follows = False
        rows = POWER["brew_2026_10_17"]
        for ts, value in rows:
            fake.advance(app, max(0.0, ts - rows[0][0] + T0 - app.now))
            fake.set_entity(app, "sensor.pour_over_plug_power", value)
        self.assertEqual(len(calls(app, "switch/turn_on")), 1)

    def test_waking_up_or_an_ha_restart_is_no_trigger(self):
        app = fake.make_app()
        fake.set_entity(app, "sensor.pour_over_plug_power", "0.9")
        fake.set_entity(app, "sensor.pour_over_plug_power", "2.3")
        fake.set_entity(app, "sensor.pour_over_plug_power", "unavailable")
        fake.set_entity(app, "sensor.pour_over_plug_power", "30.0")
        self.assertEqual(calls(app, "switch/turn_on"), [])

    def test_the_connect_op(self):
        app = fake.make_app()
        fake.op(app, "connect")
        self.assertEqual(len(calls(app, "switch/turn_on")), 1)

    def test_no_reconnect_loop_while_the_machine_idles_awake(self):
        app = fake.make_app()
        fake.set_entity(app, "sensor.pour_over_plug_power", "38.0")
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.set_entity(app, "sensor.pour_over_plug_power", "2.3")
        for _ in range(12):
            fake.advance(app, 600)
            if calls(app, "switch/turn_off") and app.states["switch.xbloom_studio_connect"]["state"] == "on":
                fake.set_entity(app, "switch.xbloom_studio_connect", "off")
        self.assertEqual((len(calls(app, "switch/turn_on")), len(calls(app, "switch/turn_off"))), (1, 1))

    def test_retries_while_the_machine_works(self):
        app = fake.make_app()
        fake.set_entity(app, "sensor.pour_over_plug_power", "38.0")
        for _ in range(3):
            fake.fire(app, "xbloom_connect_failed", {"reason": "machine_busy"})
            fake.set_entity(app, "switch.xbloom_studio_connect", "off")
            fake.advance(app, 25)
        fake.advance(app, 60)
        self.assertEqual(len(calls(app, "switch/turn_on")), 3)

    def test_a_person_switching_it_off_stops_automatic_connects(self):
        app = fake.make_app()
        fake.set_entity(app, "switch.xbloom_studio_connect", "on")
        fake.set_entity(app, "switch.xbloom_studio_connect", "off", user_id=MIKKEL)
        fake.set_entity(app, "sensor.pour_over_plug_power", "38.0")
        self.assertEqual(calls(app, "switch/turn_on"), [])
        fake.op(app, "connect")
        self.assertEqual(len(calls(app, "switch/turn_on")), 1)


class WhoTests(unittest.TestCase):
    def test_a_start_from_a_persons_phone_pushes_to_them_with_rating_buttons(self):
        app = fake.make_app()
        brew(app, user=MIKKEL)
        sent = app.notifier.sent
        self.assertEqual(len(sent), 1)
        push = sent[0]
        self.assertEqual((push["title"], push["message"], push["target"]),
                         ("Coffee's ready", "217 g, 3:27, the usual", ["mikkel"]))
        self.assertEqual(push["link"], "/dashboard-rooftop/home#room=kitchen")
        self.assertEqual(push["data"]["data"]["tag"], f"coffee_{BREW_ID}")
        self.assertEqual([a["action"] for a in push["data"]["data"]["actions"]],
                         [f"COFFEE_RATE|{BREW_ID}|{t}" for t in ("sour", "balanced", "bitter")])
        record = fake.ledger(app)[-1]
        self.assertEqual((record["who"], record["who_method"], record["push"]), ("mikkel", "dashboard_action", "sent"))
        fake.fire(app, "mobile_app_notification_action", {"action": f"COFFEE_RATE|{BREW_ID}|sour"}, MIKKEL)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["rating"], record["rated_by"]), ("sour", "mikkel"))
        self.assertEqual(fake.last(app, "sensor.coffee_brews")[1]["brews"][0]["rating"], "sour")

    def test_push_failed_when_nothing_was_delivered(self):
        app = fake.make_app()
        app.notifier.deliver = 0
        brew(app, user=MIKKEL)
        self.assertEqual(fake.ledger(app)[-1]["push"], "failed")

    def test_a_tablet_start_with_nobody_resolved_pushes_to_nobody(self):
        app = fake.make_app()
        brew(app)
        self.assertEqual(app.notifier.sent, [])
        self.assertEqual(fake.ledger(app)[-1]["push"], "none")

    def test_sole_occupancy_names_a_machine_start(self):
        app = fake.make_app()
        app.attribution.sole = "kristine"
        brew(app, ours=False)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["source"], record["who"], record["who_method"], record["notify"]),
                         ("machine", "kristine", "sole_occupancy", "kristine"))
        self.assertEqual(app.notifier.sent[0]["target"], ["kristine"])
        app = fake.make_app(sole_occupancy=False)
        app.attribution.sole = "kristine"
        brew(app, ours=False)
        self.assertEqual(fake.ledger(app)[-1]["who"], "none")

    def test_a_chip_pick_while_idle_goes_to_the_next_brew(self):
        app = fake.make_app()
        fake.op(app, "notify", {"person": "claudia"})
        self.assertEqual(coffee_state(app)[1]["notify"], "claudia")
        brew(app)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["who"], record["who_method"], record["notify"]), ("claudia", "chip", "claudia"))
        self.assertEqual(app.notifier.sent[0]["target"], ["claudia"])

    def test_bermuda_names_mikkel_when_his_phone_came_to_the_machine(self):
        app = fake.make_app()
        mikkel = fake.CONFIG["bermuda_phones"][0]
        fake.set_entity(app, mikkel["area"], "Kitchen")
        fake.advance(app, 60)
        fake.set_entity(app, mikkel["distance"], "1.4")
        brew(app, ours=False)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["who"], record["who_method"]), ("mikkel", "bermuda"))
        self.assertEqual(record["who_evidence"]["mikkel"]["closest_m"], "1.4")
        self.assertEqual(record["who_evidence"]["pick"], "mikkel")

    def test_bermuda_names_claudia_when_she_is_clearly_closer(self):
        app = fake.make_app()
        mikkel, claudia = fake.CONFIG["bermuda_phones"][:2]
        fake.set_entity(app, "person.claudia", "home")
        for phone in (mikkel, claudia):
            fake.set_entity(app, phone["area"], "Kitchen")
        fake.advance(app, 60)
        fake.set_entity(app, mikkel["distance"], "1.9")
        fake.set_entity(app, claudia["distance"], "0.7")
        brew(app, ours=False)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["who"], record["who_method"]), ("claudia", "bermuda"))

    def test_bermuda_names_nobody_when_two_phones_are_equally_near(self):
        app = fake.make_app()
        mikkel, claudia = fake.CONFIG["bermuda_phones"][:2]
        fake.set_entity(app, "person.claudia", "home")
        for phone in (mikkel, claudia):
            fake.set_entity(app, phone["area"], "Kitchen")
        fake.advance(app, 60)
        fake.set_entity(app, mikkel["distance"], "1.2")
        fake.set_entity(app, claudia["distance"], "1.0")
        brew(app, ours=False)
        record = fake.ledger(app)[-1]
        self.assertEqual(record["who"], "none")
        self.assertEqual(record["who_evidence"]["reason"], "tie")

    def test_no_push_for_a_plug_only_brew(self):
        app = fake.make_app()
        app.attribution.sole = "kristine"
        start = app.now
        for ts, value in POWER["brew_2026_10_17"]:
            fake.advance(app, max(0.0, ts - POWER["brew_2026_10_17"][0][0] + start - app.now))
            fake.set_entity(app, "sensor.pour_over_plug_power", value)
        fake.advance(app, 120)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["source"], record["outcome"], record["who"], record["push"]),
                         ("power", "unobserved", "kristine", "none"))
        self.assertEqual(app.notifier.sent, [])
        self.assertEqual(record["dose_basis"], "usual")

    def test_the_tablet_wakes_for_a_machine_start_only(self):
        app = fake.make_app()
        brew(app, ours=False)
        wake = [d for n, d in app.calls if n == "notify/mobile_app_oppopad4pro"]
        brew_id = fake.ledger(app)[-1]["id"]
        self.assertEqual(wake, [{"message": "command_screen_on"},
                                {"message": "command_webview",
                                 "data": {"command": f"/dashboard-rooftop/home#coffee&takeover={brew_id}"}}])
        app = fake.make_app()
        brew(app)
        self.assertEqual([d for n, d in app.calls if n == "notify/mobile_app_oppopad4pro"], [])
        app = fake.make_app()
        fake.set_entity(app, "binary_sensor.oppopad4pro_interactive", "on")
        fake.set_entity(app, "binary_sensor.oppopad4pro_interactive", "off")
        brew(app, ours=False)
        self.assertEqual([d for n, d in app.calls if n == "notify/mobile_app_oppopad4pro"], [])


class BeansTests(unittest.TestCase):
    def two_bags(self, **args):
        daybreak = {**fake.USUAL, "id": None, "name": "Daybreak"}
        signature = {**fake.OTHER, "id": None, "name": "Signature Brew"}
        app = fake.make_app(recipes=(daybreak, signature, fake.USUAL), usual_name="Daybreak", **args)
        fake.op(app, "beans_add", {"grams": 214, "new_name": "Daybreak"})
        fake.op(app, "beans_add", {"grams": 500, "new_name": "Signature Brew"})
        return app

    def bean_balances(self, app):
        return {bag["bean_id"]: bag["remaining"] for bag in fake.last(app, "sensor.coffee_beans")[1]["bags"]}

    def test_add_brew_open_another_bag_and_undo(self):
        app = fake.make_app()
        fake.op(app, "beans_add", {"grams": 250, "new_name": "Kenya Kiambu"})
        state, attrs = fake.last(app, "sensor.coffee_beans")
        self.assertEqual((state, attrs["bean_name"], attrs["brews_left"], attrs["dose_g"]), ("250", "Kenya Kiambu",
                                                                                            "16", "15"))
        brew(app)
        self.assertEqual(fake.last(app, "sensor.coffee_beans")[0], "235")
        record = fake.ledger(app)[-1]
        self.assertEqual((record["bean"], record["debited_g"]), ({"id": "b1", "name": "Kenya Kiambu"}, 15.0))
        fake.advance(app, 600)
        fake.op(app, "beans_add", {"grams": "250", "new_name": "Ethiopia Guji"})
        state, attrs = fake.last(app, "sensor.coffee_beans")
        self.assertEqual((state, attrs["bean_id"]), ("250", "b2"))
        self.assertEqual([(bag["bean_id"], bag["remaining"]) for bag in attrs["bags"]],
                         [("b2", "250"), ("b1", "235")])
        fake.op(app, "beans_undo", {"op_id": attrs["last_op_id"]})
        state, attrs = fake.last(app, "sensor.coffee_beans")
        self.assertEqual((state, attrs["bean_id"]), ("235", "b1"))
        self.assertNotIn("last_op_id", attrs)

    def test_add_rejects_a_name_that_cleans_to_empty(self):
        app = self.two_bags()
        before = fake.last(app, "sensor.coffee_beans")

        fake.op(app, "beans_add", {"grams": 100, "new_name": "珈琲"})

        self.assertEqual(fake.last(app, "sensor.coffee_beans"), before)
        self.assertTrue(any(level == "WARNING" and message.startswith("beans_add ignored")
                            for level, message in app.logs))

    def test_start_for_a_bag_uses_its_recipe_and_cohort_without_changing_the_usual(self):
        app = self.two_bags(advisor_entity="ai_task.stub")
        daybreak = rated_usual(app, 0, "sour")
        signature = cp.by_id(app._recipes, "Signature Brew")
        signature_key = cp.recipe_key(signature)
        signature_bean = {"id": "b2", "name": "Signature Brew"}
        prior = {**rated_usual(app, 1, "balanced"), "bean": signature_bean,
                 "recipe": {"id": signature["id"], "name": signature["name"], "key": signature_key}}
        seed_ledger(app, [daybreak, prior])
        fake.op(app, "select", {"recipe_id": "Daybreak"})
        before = fake.last(app, "sensor.coffee_baseline")[1]
        self.assertEqual((before["bean_id"], before["n"]), ("b1", "1"))
        app._advice.data.update(state="trial_queued", bean_id="b1", **{"from": 46, "to": 44})

        brew(app, user=MIKKEL, start={"bean_id": "b2", "variant": "other", "recipe_id": "Daybreak"})

        sent = calls(app, "xbloom/start_brew")[-1]
        self.assertEqual(sent["recipe_name"], "Signature Brew")
        self.assertNotIn("grind_size", sent)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["variant"], record["bean"], record["recipe"]["key"], record["debited_g"], record["who"]),
                         ("usual", signature_bean, signature_key, 18.0, "mikkel"))
        self.assertEqual(record["baseline_id"], cm.cb.baseline_id([prior["id"]], signature_key, "b2"))
        self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"], "Daybreak")
        self.assertEqual(fake.last(app, "sensor.coffee_baseline")[1]["baseline_id"], before["baseline_id"])
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "trial_queued")
        state, attrs = fake.last(app, "sensor.coffee_beans")
        self.assertEqual((state, attrs["bean_id"]), ("214", "b1"))
        self.assertEqual([(b["recipe_id"], b["remaining"]) for b in attrs["bags"]],
                         [("Signature Brew", "482"), ("Daybreak", "214")])

        fake.op(app, "rate", {"brew_id": BREW_ID, "taste": "balanced"})
        self.assertEqual(len(cm.ca.rated_evidence(fake.ledger(app), "b2", signature_key)), 2)
        fake.op(app, "select", {"recipe_id": "Signature Brew"})
        self.assertEqual(fake.last(app, "sensor.coffee_baseline")[1]["n"], "2")
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "none")

    def test_start_for_an_unknown_or_unmatched_bag_is_ignored(self):
        app = fake.make_app()
        fake.op(app, "beans_add", {"grams": 250, "new_name": "Kenya"})
        for bean_id in ("b9", "b1"):
            fake.op(app, "start", {"bean_id": bean_id})
        self.assertEqual(coffee_state(app)[0], "idle")
        self.assertEqual(calls(app, "xbloom/start_brew"), [])
        self.assertEqual(sum(level == "WARNING" and "Start ignored" in message for level, message in app.logs), 2)

    def test_usual_start_debits_the_matching_bag_with_two_open(self):
        app = self.two_bags()
        brew(app)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["bean"], record["debited_g"]), ({"id": "b1", "name": "Daybreak"}, 15.0))
        self.assertEqual([b["remaining"] for b in fake.last(app, "sensor.coffee_beans")[1]["bags"]], ["500", "199"])

    def test_start_for_the_usual_bag_keeps_the_requested_variant_and_trial(self):
        tweak = {"dose": 16, "ratio": 16, "grind_size": 42, "temperature": 90}
        for requested, variant, sent_overrides, advice_state in (
            ({"variant": "usual"}, "trial", {"grind_size": 44}, "trial_brewed"),
            ({"variant": "base"}, "base", {}, "trial_queued"),
            ({"variant": "tweak", **tweak}, "tweak", tweak, "trial_queued"),
        ):
            with self.subTest(variant=requested["variant"]):
                app = self.two_bags(advisor_entity="ai_task.stub")
                app._advice.data.update(state="trial_queued", bean_id="b1", **{"from": 46, "to": 44})

                brew(app, start={"bean_id": "b1", **requested})

                sent = calls(app, "xbloom/start_brew")[-1]
                self.assertEqual(sent["recipe_name"], "Daybreak")
                self.assertEqual({key: sent[key] for key in tweak if key in sent}, sent_overrides)
                record = fake.ledger(app)[-1]
                self.assertEqual((record["variant"], record["bean"], record["debited_g"]),
                                 (variant, {"id": "b1", "name": "Daybreak"}, sent_overrides.get("dose", 15)))
                self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], advice_state)
                self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"], "Daybreak")

    def test_another_recipe_brew_keeps_the_usual_with_two_open_bags(self):
        for source in ("phone", "inferred"):
            for one_bag in (False, True):
                with self.subTest(source=source, one_bag=one_bag):
                    app = self.two_bags()
                    if one_bag:
                        fake.op(app, "beans_empty", {"bean_id": "b2"})
                    started = {"run_id": "r1", "recipe_name": "Signature Brew"}
                    if source == "phone":
                        fake.op(app, "start", {"variant": "other", "recipe_id": "Signature Brew"}, user_id=MIKKEL)
                        started["context"] = {"coffee_brew_id": coffee_state(app)[1]["brew_id"]}
                    fake.fire(app, "xbloom_brew_started", started)

                    self.assertEqual(coffee_state(app)[1]["variant"], "other")
                    self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"],
                                     "Signature Brew" if one_bag else "Daybreak")

    def test_a_tea_brew_takes_no_beans_and_keeps_the_usual(self):
        tea = {**fake.OTHER, "id": "555", "name": "Tea Green", "cup_type": 4, "grinder_size_enabled": 2,
               "dose_g": 5.0, "pours": [fake.pour(90, 180), fake.pour(80, 60)]}
        for source in ("phone", "inferred"):
            with self.subTest(source=source):
                app = fake.make_app(recipes=(fake.USUAL, tea))
                fake.op(app, "beans_add", {"grams": 250, "new_name": "Daybreak"})
                started = {"run_id": "r1", "recipe_name": "Tea Green"}
                if source == "phone":
                    fake.op(app, "start", {"variant": "other", "recipe_id": "555"}, user_id=MIKKEL)
                    started["context"] = {"coffee_brew_id": coffee_state(app)[1]["brew_id"]}
                fake.fire(app, "xbloom_brew_started", started)

                self.assertEqual(coffee_state(app)[1]["variant"], "other")
                self.assertIsNone(app._tracker.brew["bean"])
                self.assertNotIn("baseline", app._tracker.brew)
                self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"], "81696")

        fake.op(app, "select", {"recipe_id": "555"})
        self.assertEqual(fake.last(app, "sensor.coffee_recipes")[1]["usual_id"], "81696")

    def test_rating_a_bag_brew_does_not_ask_for_advice_on_the_other_bag(self):
        app = self.two_bags(advisor_entity="ai_task.stub")
        seed_ledger(app, [rated_usual(app, i, "sour") for i in range(4)])
        brew(app, start={"bean_id": "b2"})
        fake.op(app, "rate", {"brew_id": BREW_ID, "taste": "balanced"})
        self.assertEqual(calls(app, "ai_task/generate_data"), [])

    def test_unmatched_template_with_two_bags_tags_no_bean(self):
        app = self.two_bags()
        fake.op(app, "select", {"recipe_id": "81696"})
        self.assertNotIn("bean_id", fake.last(app, "sensor.coffee_baseline")[1])
        self.assertEqual(fake.last(app, "sensor.coffee_beans")[1]["bean_id"], "b2")

        brew(app)

        record = fake.ledger(app)[-1]
        self.assertIsNone(record["bean"])
        self.assertEqual(record["debited_g"], 0)
        self.assertEqual([b["remaining"] for b in fake.last(app, "sensor.coffee_beans")[1]["bags"]], ["500", "214"])

    def test_empty_closes_only_that_bag_and_survives_restart(self):
        app = self.two_bags()
        fake.op(app, "beans_empty", {"bean_id": "b1"})
        self.assertIn(("INFO", "Beans: emptied Daybreak"), app.logs)
        fake.op(app, "beans_empty", {"bean_id": "b1"})
        self.assertIn(("WARNING", "beans_empty ignored: b1"), app.logs)

        again = fake.make_app(state_dir=app.dir, now=app.now + 1, recipes=())
        self.assertEqual([b["bean_id"] for b in fake.last(again, "sensor.coffee_beans")[1]["bags"]], ["b2"])
        self.assertEqual(fake.last(again, "sensor.coffee_baseline")[1]["bean_id"], "b2")

    def test_retag_moves_the_dose_and_updates_the_finished_brew_and_baseline(self):
        app = self.two_bags()
        tape = fake.synthetic_brew(BREW_ID)
        fake.replay(app, [step for step in tape if step[0] <= 240])
        self.assertEqual(coffee_state(app)[0], "ready")
        self.assertEqual(fake.last(app, "sensor.coffee_baseline")[1]["n"], "1")
        fake.op(app, "rate", {"brew_id": BREW_ID, "taste": "balanced"})
        before = fake.ledger(app)[-1]
        before_history = len(app.history)

        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})

        after = {**before, "bean": {"id": "b2", "name": "Signature Brew"}, "deltas": {}, "in_band": None,
                 "baseline_id": None}
        self.assertEqual(fake.ledger(app)[-1], after)
        self.assertEqual(self.bean_balances(app), {"b1": "214", "b2": "485"})
        self.assertEqual(coffee_state(app)[1]["bean_id"], "b2")
        self.assertEqual(coffee_state(app)[1]["bean_name"], "Signature Brew")
        brews = fake.last(app, "sensor.coffee_brews")[1]
        self.assertEqual(brews["brews"][0]["bean_name"], "Signature Brew")
        self.assertEqual(brews["rated_current_beans"], "0")
        self.assertEqual(fake.last(app, "sensor.coffee_baseline")[1]["n"], "0")
        self.assertEqual(cm.ca.rated_evidence(fake.ledger(app), "b2", before["recipe"]["key"]), [after])
        published = {entity for _, entity, _, _ in app.history[before_history:]}
        self.assertTrue({"sensor.coffee_beans", "sensor.coffee_brews", "sensor.coffee_state"} <= published)
        state = json.loads((app.dir / "coffee_state.json").read_text())
        op = state["beans"]["ops"][-1]
        self.assertEqual((op["kind"], op["brew_id"], op["bean_id"]), ("retag", BREW_ID, "b2"))

        fake.op(app, "picked_up", {"brew_id": BREW_ID})
        self.assertEqual(fake.ledger(app)[-1]["bean"], after["bean"])

    def test_a_second_retag_moves_the_dose_back_once_after_restart(self):
        app = self.two_bags()
        brew(app, power=False)
        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})
        app = fake.make_app(state_dir=app.dir, now=app.now + 1, recipes=())
        self.assertEqual(self.bean_balances(app), {"b1": "214", "b2": "485"})

        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b1"})
        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b1"})

        self.assertEqual(self.bean_balances(app), {"b1": "199", "b2": "500"})
        self.assertEqual(fake.ledger(app)[-1]["bean"], {"id": "b1", "name": "Daybreak"})

    def test_retag_debits_the_target_when_the_old_bag_is_closed(self):
        app = self.two_bags()
        brew(app, power=False)
        fake.op(app, "beans_empty", {"bean_id": "b1"})

        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})

        self.assertEqual(self.bean_balances(app), {"b2": "485"})
        self.assertEqual(fake.ledger(app)[-1]["bean"]["id"], "b2")
        fake.op(app, "beans_add", {"bean_id": "b1", "grams": 100})
        self.assertEqual(self.bean_balances(app), {"b1": "100", "b2": "485"})

    def test_retag_uses_the_brew_finish_for_the_24_hour_window(self):
        app = self.two_bags()
        brew(app, power=False)
        record = fake.ledger(app)[-1]
        finish = cm.cf.epoch(record["ts"])
        app.now = finish + 86400
        before = (self.bean_balances(app), fake.ledger(app), len(app.logs))

        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})

        self.assertEqual((self.bean_balances(app), fake.ledger(app)), before[:2])
        self.assertTrue(any(level == "WARNING" and "beans_retag" in msg for level, msg in app.logs[before[2]:]))

        app.now = finish + 86400 - 1
        self.assertGreater(app.now - cm.cf.epoch(record["started_at"]), 86400)
        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})
        self.assertEqual(self.bean_balances(app), {"b1": "214", "b2": "485"})

    def test_retag_rejects_invalid_brews_or_target_beans(self):
        app = self.two_bags()
        brew(app, power=False)
        fake.op(app, "beans_empty", {"bean_id": "b2"})
        before = (self.bean_balances(app), fake.ledger(app), (app.dir / "coffee_state.json").read_text())
        for brew_id, bean_id in ((BREW_ID, "b9"), (BREW_ID, "b2"), (BREW_ID, "b1"), ("unknown", "b1")):
            with self.subTest(brew_id=brew_id, bean_id=bean_id):
                log_start = len(app.logs)
                fake.op(app, "beans_retag", {"brew_id": brew_id, "bean_id": bean_id})
                self.assertEqual((self.bean_balances(app), fake.ledger(app),
                                  (app.dir / "coffee_state.json").read_text()), before)
                self.assertTrue(any(level == "WARNING" and "beans_retag" in msg
                                    for level, msg in app.logs[log_start:]))

    def test_retag_uses_the_recorded_dose_for_an_untagged_brew(self):
        app = self.two_bags()
        fake.op(app, "select", {"recipe_id": "81696"})
        brew(app, power=False)
        self.assertIsNone(fake.ledger(app)[-1]["bean"])

        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})

        self.assertEqual(self.bean_balances(app), {"b1": "214", "b2": "485"})
        record = fake.ledger(app)[-1]
        self.assertEqual((record["bean"]["id"], record["debited_g"]), ("b2", 15.0))

    def test_retag_charges_a_stopped_brew_only_if_it_ground(self):
        for ground in (False, True):
            with self.subTest(ground=ground):
                app = self.two_bags()
                fake.op(app, "select", {"recipe_id": "81696"})
                tape = [step for step in fake.synthetic_brew(BREW_ID) if step[0] < 24]
                tape.append((24, ("event", "xbloom_brew_stopped", {"by": "machine", "ground": ground,
                                                                  "run_id": "r1",
                                                                  "context": {"coffee_brew_id": BREW_ID}})))
                fake.replay(app, tape)
                self.assertIsNone(fake.ledger(app)[-1]["bean"])
                app = fake.make_app(state_dir=app.dir, now=app.now + 1, recipes=())

                fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})

                record = fake.ledger(app)[-1]
                self.assertEqual((record["bean"]["id"], record["debited_g"]), ("b2", 15.0 if ground else 0))
                self.assertEqual(self.bean_balances(app), {"b1": "214", "b2": "485" if ground else "500"})

    def test_undo_replays_the_retagged_brew_debit_to_its_new_bag(self):
        app = self.two_bags()
        fake.op(app, "beans_add", {"bean_id": "b1", "grams": 100})
        op_id = fake.last(app, "sensor.coffee_beans")[1]["last_op_id"]
        brew(app, power=False)
        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})

        fake.op(app, "beans_undo", {"op_id": op_id})

        self.assertEqual(self.bean_balances(app), {"b1": "214", "b2": "485"})
        self.assertEqual(fake.ledger(app)[-1]["bean"]["id"], "b2")
        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b1"})
        self.assertEqual(self.bean_balances(app), {"b1": "199", "b2": "500"})

    def test_retag_ledger_write_failure_keeps_the_dose_on_the_original_bag(self):
        app = self.two_bags()
        brew(app, power=False)
        before = fake.ledger(app)
        write_json = cm.feedback_io.write_json

        def fail_ledger_write(path, data):
            if Path(path) == app.ledger_file:
                raise OSError("ledger unavailable")
            return write_json(path, data)

        with patch.object(cm.feedback_io, "write_json", side_effect=fail_ledger_write):
            fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})

        self.assertEqual(fake.ledger(app), before)
        self.assertEqual(self.bean_balances(app), {"b1": "199", "b2": "500"})
        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})
        self.assertEqual(self.bean_balances(app), {"b1": "214", "b2": "485"})

    def test_restart_recovers_a_retag_if_the_final_state_write_failed(self):
        app = self.two_bags()
        brew(app, power=False)
        write_json = cm.feedback_io.write_json
        state_writes = []

        def fail_final_state_write(path, data):
            if Path(path) == app.state_file:
                state_writes.append(path)
                if len(state_writes) > 1:
                    raise OSError("state unavailable")
            return write_json(path, data)

        with patch.object(cm.feedback_io, "write_json", side_effect=fail_final_state_write):
            fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})

        self.assertGreaterEqual(len(state_writes), 2)
        self.assertEqual(fake.ledger(app)[-1]["bean"]["id"], "b2")
        app = fake.make_app(state_dir=app.dir, now=app.now + 1, recipes=())
        self.assertEqual(self.bean_balances(app), {"b1": "214", "b2": "485"})
        fake.op(app, "beans_retag", {"brew_id": BREW_ID, "bean_id": "b2"})
        self.assertEqual(self.bean_balances(app), {"b1": "214", "b2": "485"})

    def test_a_stopped_brew_that_ground_debits_its_dose(self):
        app = fake.make_app()
        fake.op(app, "beans_add", {"grams": 100, "bean_id": None, "new_name": "Kenya"})
        tape = [s for s in fake.synthetic_brew(BREW_ID, None) if s[0] <= 60]
        tape.append((61, ("event", "xbloom_brew_stopped", {"by": "machine", "ground": True, "run_id": "r1",
                                                           "context": {"coffee_brew_id": BREW_ID}})))
        fake.replay(app, tape)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["outcome"], record["stop_reason"], record["completion_class"]),
                         ("stopped", "machine", "interrupted"))
        self.assertEqual(fake.last(app, "sensor.coffee_beans")[0], "85")
        self.assertEqual(len(run_ledger.ledger(fake.ledger(app)).runs), 0)

    def test_a_stop_before_the_machine_took_it_leaves_no_record_and_no_debit(self):
        app = fake.make_app()
        fake.op(app, "beans_add", {"grams": 100, "new_name": "Kenya"})
        fake.op(app, "start", {"variant": "usual"})
        fake.op(app, "stop")
        self.assertEqual(fake.ledger(app), [])
        self.assertEqual(fake.last(app, "sensor.coffee_beans")[0], "100")


class TankTests(unittest.TestCase):
    def mid_brew(self, extra, until=None):
        """A filled tank and a brew of the usual, whole or cut at `until` s, with the steps `extra` played along."""
        app = fake.make_app()
        fake.op(app, "water_filled")
        tape = fake.synthetic_brew(BREW_ID, None)
        tape = [(0, ("op", "start", {"variant": "usual"}, MIKKEL))] + [s for s in tape if s[1][0] != "op"]
        fake.replay(app, [s for s in tape if until is None or s[0] <= until] + extra)
        return app

    def test_unknown_until_the_first_fill(self):
        app = fake.make_app()
        self.assertEqual(coffee_state(app)[1]["tank_ml"], "946")
        brew(app)
        attrs = coffee_state(app)[1]
        self.assertEqual(attrs["tank_ml"], "946")
        self.assertNotIn("tank_left_ml", attrs)
        self.assertNotIn("tank_filled_at", attrs)
        self.assertEqual(coffee_state(fake.make_app(tank_ml=1000))[1]["tank_ml"], "1000")

    def test_a_fill_and_a_brew_that_poured_255_ml(self):
        app = fake.make_app()
        fake.op(app, "water_filled")
        attrs = coffee_state(app)[1]
        self.assertEqual((attrs["tank_left_ml"], attrs["tank_filled_at"]), ("946", cm.cf.iso(T0)))
        self.assertIn(("INFO", "Water tank filled"), app.logs)
        brew(app)
        self.assertEqual(fake.ledger(app)[-1]["water_ml"], 255.0)
        self.assertEqual(coffee_state(app)[1]["tank_left_ml"], "691")
        app._debit_water(app._tracker.last)
        app._publish_state(force=True)
        self.assertEqual(coffee_state(app)[1]["tank_left_ml"], "691")

    def test_the_tank_is_saved_with_the_beans_and_survives_a_restart(self):
        app = fake.make_app()
        fake.op(app, "water_filled")
        brew(app)
        saved = json.loads((app.dir / "coffee_state.json").read_text())
        self.assertEqual((saved["tank"]["filled_at"], saved["tank"]["used_ml"], saved["tank"]["debited_id"]),
                         (cm.cf.iso(T0), 255.0, BREW_ID))
        again = fake.make_app(state_dir=app.dir, now=app.now, states=app.states)
        attrs = coffee_state(again)[1]
        self.assertEqual((attrs["tank_left_ml"], attrs["tank_filled_at"]), ("691", cm.cf.iso(T0)))

    def test_a_stopped_brew_takes_the_water_it_poured(self):
        app = fake.make_app()
        fake.op(app, "water_filled")
        tape = [s for s in fake.synthetic_brew(BREW_ID, None) if s[0] <= 60]
        tape.append((61, ("event", "xbloom_brew_stopped", {"by": "machine", "ground": True, "run_id": "r1",
                                                           "context": {"coffee_brew_id": BREW_ID}})))
        fake.replay(app, tape)
        record = fake.ledger(app)[-1]
        self.assertEqual(record["outcome"], "stopped")
        self.assertTrue(0 < record["water_ml"] < 255)
        self.assertEqual(coffee_state(app)[1]["tank_left_ml"], str(int(round(946 - record["water_ml"]))))

    def test_a_brew_stopped_before_the_first_pour_takes_nothing(self):
        app = fake.make_app()
        fake.op(app, "water_filled")
        tape = [s for s in fake.synthetic_brew(BREW_ID, None) if s[0] <= 20]
        tape.append((21, ("event", "xbloom_brew_stopped", {"by": "machine", "ground": True, "run_id": "r1",
                                                           "context": {"coffee_brew_id": BREW_ID}})))
        fake.replay(app, tape)
        self.assertEqual(fake.ledger(app)[-1]["outcome"], "stopped")
        self.assertEqual(coffee_state(app)[1]["tank_left_ml"], "946")

    def test_a_fill_before_the_first_pour_leaves_no_offset_behind_when_the_brew_is_stopped(self):
        stop = {"by": "machine", "ground": True, "run_id": "r1", "context": {"coffee_brew_id": BREW_ID}}
        app = self.mid_brew([(15, ("state", "sensor.xbloom_studio_water_dispensed", "3.0")),
                             (16, ("op", "water_filled")), (21, ("event", "xbloom_brew_stopped", stop))], until=20)
        self.assertEqual(coffee_state(app)[0], "stopped")
        self.assertEqual((app._tank.offset_ml, coffee_state(app)[1]["tank_left_ml"]), (None, "946"))

    def test_a_plug_only_brew_takes_the_usuals_pours(self):
        app = fake.make_app()
        fake.op(app, "water_filled")
        start = app.now
        for ts, value in POWER["brew_2026_10_17"]:
            fake.advance(app, max(0.0, ts - POWER["brew_2026_10_17"][0][0] + start - app.now))
            fake.set_entity(app, "sensor.pour_over_plug_power", value)
        fake.advance(app, 120)
        record = fake.ledger(app)[-1]
        self.assertEqual(record["source"], "power")
        self.assertNotIn("water_ml", record)
        self.assertEqual(coffee_state(app)[1]["tank_left_ml"], "691")

    def test_a_low_water_warning_mid_brew_is_logged_and_leaves_the_count(self):
        seen = []
        app = self.mid_brew([(89.9, ("call", lambda app: seen.append(app._tracker.water))),
                             (90, ("state", "sensor.xbloom_studio_machine_status", "no_water")),
                             (91, ("state", "sensor.xbloom_studio_machine_status", "ok")),
                             (92, ("state", "sensor.xbloom_studio_machine_status", "no_water"))])
        self.assertTrue(0 < seen[0] < 255)
        self.assertEqual(fake.ledger(app)[-1]["faults"], ["no_water"])
        self.assertEqual([line for _, line in app.logs if "Low-water" in line],
                         [f"Low-water warning after {seen[0]:.0f} ml"])
        self.assertEqual((app._tank.empties, app._tank.dry), ([], False))
        self.assertEqual(coffee_state(app)[1]["tank_left_ml"], "691")
        self.assertFalse(any(p["data"]["data"]["tag"] == "coffee_fault" for p in app.notifier.sent))

    def test_a_brew_halted_for_water_shows_paused_until_the_water_runs(self):
        seen = []
        paused = "binary_sensor.xbloom_studio_brew_paused"
        look = ("call", lambda app: seen.append((coffee_state(app)[0], coffee_state(app)[1].get("fault"))))
        self.mid_brew([(90, ("state", "sensor.xbloom_studio_machine_status", "no_water")),
                       (119, ("state", paused, "on")), (119.4, ("state", paused, "off")), (119.5, look),
                       (135, look)])
        self.assertEqual(seen, [("paused", "no_water"), ("brewing", "no_water")])

    def test_no_water_while_idle_leaves_the_tank_as_it_is(self):
        app = fake.make_app()
        fake.op(app, "water_filled")
        fake.set_entity(app, "sensor.xbloom_studio_machine_status", "ok")
        fake.set_entity(app, "sensor.xbloom_studio_machine_status", "no_water")
        self.assertEqual((app._tank.dry, coffee_state(app)[1]["tank_left_ml"]), (False, "946"))

    def test_a_second_fault_or_the_end_of_the_brew_does_not_empty_it_again(self):
        stop = {"by": "machine", "ground": True, "run_id": "r1", "context": {"coffee_brew_id": BREW_ID}}
        app = self.mid_brew([(90, ("state", "sensor.xbloom_studio_machine_status", "no_water")),
                             (95, ("state", "sensor.xbloom_studio_machine_status", "dose_water_error")),
                             (100, ("event", "xbloom_brew_stopped", stop))], until=100)
        self.assertEqual(coffee_state(app)[0], "stopped")
        self.assertEqual(len(app._tank.empties), 1)

    def test_a_fill_mid_brew_counts_only_the_water_poured_after_it(self):
        seen = []
        app = self.mid_brew([(119.9, ("call", lambda app: seen.append(app._tracker.water))),
                             (120, ("op", "water_filled"))])
        self.assertTrue(0 < seen[0] < 255)
        self.assertEqual(coffee_state(app)[1]["tank_left_ml"], str(int(round(946 - (255 - seen[0])))))
        self.assertEqual(coffee_state(app)[1]["tank_filled_at"], cm.cf.iso(T0 + 120))

    def test_a_fill_between_brews_leaves_no_offset(self):
        app = fake.make_app()
        brew(app)
        self.assertGreater(app._tracker.water, 0)
        fake.op(app, "water_filled")
        self.assertIsNone(app._tank.offset_ml)
        self.assertEqual(coffee_state(app)[1]["tank_left_ml"], "946")

    def test_a_brew_the_machine_fails_for_no_water_empties_the_tank(self):
        app = fake.make_app()
        fake.op(app, "water_filled")
        tape = [s for s in fake.synthetic_brew(BREW_ID, None) if s[0] <= 60]
        tape.append((61, ("event", "xbloom_brew_failed", {"reason": "no_water", "run_id": "r1",
                                                          "context": {"coffee_brew_id": BREW_ID}})))
        fake.replay(app, tape)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["outcome"], record["stop_reason"], record["faults"]),
                         ("failed", "fault", ["no_water"]))
        self.assertEqual(len(app._tank.empties), 1)
        self.assertEqual(coffee_state(app)[1]["tank_left_ml"], "0")


    def test_a_brew_that_runs_dry_is_no_ready_cup_and_a_stuck_start_says_out_of_water(self):
        app = self.mid_brew([(90, ("state", "sensor.xbloom_studio_machine_status", "no_water")),
                             (120, ("call", lambda app: app._apply(app._tracker.power(("ended", T0, app.now, 7, True)))))],
                            until=120)
        fake.set_entity(app, "switch.xbloom_studio_connect", "off")
        fake.fire(app, "xbloom_connect_stopped", {})
        fake.advance(app, 150)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["outcome"], record["stop_reason"]), ("failed", "ran_dry"))
        self.assertEqual(coffee_state(app)[1]["stop_reason"], "ran_dry")
        self.assertTrue(app._tank.dry)
        fake.advance(app, 600)
        fake.op(app, "water_filled")
        fake.cup_on(app)
        fake.op(app, "start", {"variant": "usual"})
        fake.fire(app, "xbloom_brew_failed", {"reason": "machine_busy",
                                              "context": {"coffee_brew_id": coffee_state(app)[1]["brew_id"]}})
        self.assertEqual(coffee_state(app)[1]["start_error"], "out_of_water")

    def test_a_start_refused_for_no_water_then_a_brew_counts_as_a_refill(self):
        app = fake.make_app()
        fake.op(app, "water_filled")
        brew(app)
        fake.advance(app, 600)
        fake.cup_on(app)
        fake.op(app, "start", {"variant": "usual"})
        fake.fire(app, "xbloom_brew_failed", {"reason": "no_water", "run_id": "r1",
                                              "context": {"coffee_brew_id": coffee_state(app)[1]["brew_id"]}})
        self.assertEqual(coffee_state(app)[1]["start_error"], "no_water")
        self.assertTrue(app._tank.dry)
        self.assertEqual(len(app._tank.empties), 1)
        fake.advance(app, 70)
        brew(app, brew_id="c1792476200")
        self.assertFalse(app._tank.dry)
        self.assertGreater(int(coffee_state(app)[1]["tank_left_ml"]), 946 - 400)


class WhoFilledTests(unittest.TestCase):
    def counts(self, app):
        attrs = fake.last(app, "sensor.coffee_brews")[1]
        return attrs.get("who_brews"), attrs.get("who_fills")

    def test_a_tap_is_logged_with_the_resident_whose_account_it_was(self):
        app = fake.make_app()
        fake.op(app, "water_filled", user_id=MIKKEL)
        fake.advance(app, 60)
        fake.op(app, "water_filled")
        self.assertEqual(app._tank.fills, [{"at": cm.cf.iso(T0), "source": "tap", "user": "mikkel"},
                                           {"at": cm.cf.iso(T0 + 60), "source": "tap", "user": None}])

    def test_the_log_is_saved_and_survives_a_restart(self):
        app = fake.make_app()
        fake.op(app, "water_filled", user_id=MIKKEL)
        saved = json.loads((app.dir / "coffee_state.json").read_text())
        self.assertEqual(saved["tank"]["fills"], [{"at": cm.cf.iso(T0), "source": "tap", "user": "mikkel"}])
        again = fake.make_app(state_dir=app.dir, now=app.now, states=app.states)
        self.assertEqual(again._tank.fills, app._tank.fills)

    def test_the_brew_after_a_tap_tells_who_filled(self):
        for tap_user, brew_user, who_brews, who_fills in (
                (TABLET, MIKKEL, "mikkel:1", "mikkel:1"), (TABLET, TABLET, "none:1", "none:1"),
                (MIKKEL, TABLET, "none:1", "mikkel:1"), (MIKKEL, KRISTINE, "kristine:1", "kristine:1")):
            with self.subTest(tap=tap_user, brew=brew_user):
                app = fake.make_app()
                fake.op(app, "water_filled", user_id=tap_user)
                self.assertEqual(self.counts(app), (None, None))
                brew(app, user=brew_user)
                self.assertEqual(self.counts(app), (who_brews, who_fills))

    def test_a_second_tap_within_half_an_hour_is_the_same_fill(self):
        app = fake.make_app()
        fake.op(app, "water_filled", user_id=MIKKEL)
        fake.advance(app, 600)
        fake.op(app, "water_filled", user_id=MIKKEL)
        brew(app, user=MIKKEL)
        self.assertEqual(len(app._tank.fills), 2)
        self.assertEqual(self.counts(app), ("mikkel:1", "mikkel:1"))

    def test_a_tap_no_brew_follows_counts_when_its_window_has_passed(self):
        app = fake.make_app()
        fake.advance(app, 300)
        fake.op(app, "water_filled", user_id=MIKKEL)
        fake.advance(app, 899)
        self.assertEqual(self.counts(app), (None, None))
        fake.advance(app, 3)
        self.assertEqual(self.counts(app), (None, "mikkel:1"))

    def test_a_restart_inside_the_window_still_settles_the_fill(self):
        app = fake.make_app()
        fake.op(app, "water_filled", user_id=MIKKEL)
        fake.advance(app, 600)
        again = fake.make_app(state_dir=app.dir, now=app.now, states=app.states)
        self.assertEqual(self.counts(again), (None, None))
        fake.advance(again, 902)
        self.assertEqual(self.counts(again), (None, "mikkel:1"))

    def test_a_refill_seen_from_a_brew_is_logged_and_counted_for_that_brew(self):
        app = fake.make_app()
        fake.op(app, "water_filled")
        brew(app)
        fake.advance(app, 600)
        fake.cup_on(app)
        fake.op(app, "start", {"variant": "usual"})
        fake.fire(app, "xbloom_brew_failed", {"reason": "no_water", "run_id": "r1",
                                              "context": {"coffee_brew_id": coffee_state(app)[1]["brew_id"]}})
        fake.advance(app, 70)
        brew(app, user=MIKKEL, brew_id="c1792476200")
        revealing = fake.ledger(app)[-1]
        self.assertEqual(revealing["who"], "mikkel")
        self.assertEqual([(f["source"], f.get("brew")) for f in app._tank.fills], [("tap", None),
                                                                                  ("inferred", revealing["id"])])
        self.assertEqual(self.counts(app), ("mikkel:1,none:1", "mikkel:1,none:1"))

    def test_a_chip_pick_while_the_brew_is_ready_changes_the_count(self):
        app = fake.make_app()
        fake.replay(app, [s for s in fake.synthetic_brew(BREW_ID, None) if s[0] <= 250])
        self.assertEqual(coffee_state(app)[0], "ready")
        self.assertEqual(self.counts(app)[0], "none:1")
        fake.op(app, "notify", {"person": "claudia"})
        self.assertEqual(self.counts(app)[0], "claudia:1")


class AdvisorTests(unittest.TestCase):
    def test_no_agent_by_default_and_no_ask(self):
        app = fake.make_app()
        fake.op(app, "beans_add", {"grams": 250, "new_name": "Kenya"})
        seed_ledger(app, [rated_usual(app, i, "sour") for i in range(4)])
        brew(app)
        fake.op(app, "rate", {"brew_id": BREW_ID, "taste": "sour"}, user_id=MIKKEL)
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "no_agent")
        self.assertEqual(calls(app, "ai_task/generate_data"), [])
        fake.op(app, "trial_accept", {"advice_id": "a1"})
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "no_agent")

    def flow(self):
        app = fake.make_app(advisor_entity="ai_task.stub")
        app.responses["ai_task/generate_data"] = fake.ok({"conversation_id": "x", "data": {
            "action": "try", "to": 44, "confidence": "medium", "why": "Three of your four cups were sour."}})
        fake.op(app, "beans_add", {"grams": 250, "new_name": "Kenya"})
        seed_ledger(app, [rated_usual(app, i, "sour") for i in range(3)] + [rated_usual(app, 3, "balanced")])
        brew(app)
        self.assertEqual(calls(app, "ai_task/generate_data"), [])
        fake.op(app, "rate", {"brew_id": BREW_ID, "taste": "sour"}, user_id=MIKKEL)
        asked = calls(app, "ai_task/generate_data")
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0]["entity_id"], "ai_task.stub")
        self.assertEqual(set(asked[0]["structure"]), {"action", "to", "confidence", "why"})
        state, attrs = fake.last(app, "sensor.coffee_advice")
        self.assertEqual((state, attrs["from"], attrs["to"], attrs["confidence"]), ("suggested", "46", "44", "medium"))
        return app, attrs["advice_id"]

    def test_the_whole_trial_and_only_keep_changes_the_recipe(self):
        app, advice_id = self.flow()
        fake.op(app, "trial_accept", {"advice_id": advice_id})
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "trial_queued")
        app.now += 3600
        brew(app, brew_id=f"c{int(app.now)}")
        sent = calls(app, "xbloom/start_brew")[-1]
        self.assertEqual(sent["grind_size"], 44)
        record = fake.ledger(app)[-1]
        self.assertEqual((record["variant"], record["trial"], record["recipe"]["grind"]), ("trial", "grind_size:46>44",
                                                                                           44))
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "trial_brewed")
        self.assertEqual(calls(app, "xbloom/update_recipe"), [])
        app.responses["xbloom/get_recipe"] = fake.ok({"recipe": dict(fake.USUAL)})
        app.responses["xbloom/update_recipe"] = fake.ok({"ok": True, "name": "4 Pour Recipe"})
        fake.op(app, "trial_keep", {"advice_id": advice_id})
        updates = calls(app, "xbloom/update_recipe")
        self.assertEqual(len(updates), 1)
        saved = json.loads(updates[0]["recipe_json"])
        self.assertEqual((saved["grind_size"], saved["grinder_size"], saved["id"]), (44, 44, "81696"))
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "none")

    def test_revert_and_dismiss_never_touch_the_recipe(self):
        app, advice_id = self.flow()
        fake.op(app, "trial_accept", {"advice_id": advice_id})
        app.now += 3600
        brew(app, brew_id=f"c{int(app.now)}")
        fake.op(app, "trial_revert", {"advice_id": advice_id})
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "none")
        app, advice_id = self.flow()
        fake.op(app, "advice_dismiss", {"advice_id": advice_id})
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "dismissed")
        self.assertEqual(calls(app, "xbloom/update_recipe"), [])

    def test_a_base_start_keeps_the_trial_queued(self):
        app, advice_id = self.flow()
        fake.op(app, "trial_accept", {"advice_id": advice_id})
        app.now += 3600
        tape = fake.synthetic_brew(f"c{int(app.now)}", None)
        tape = [(0, ("op", "start", {"variant": "base"}, TABLET))] + [s for s in tape if s[1][0] != "op"]
        fake.cup_on(app)
        fake.replay(app, tape)
        self.assertNotIn("grind_size", calls(app, "xbloom/start_brew")[-1])
        self.assertEqual(fake.ledger(app)[-1]["variant"], "base")
        self.assertEqual(fake.last(app, "sensor.coffee_advice")[0], "trial_queued")

    def test_a_reply_asks_again_and_a_failure_is_an_error(self):
        app, advice_id = self.flow()
        app.responses["ai_task/generate_data"] = {"success": False, "error": {"message": "timeout"}}
        fake.op(app, "advisor_reply", {"advice_id": advice_id, "text": "It tasted bitter, not sour."}, user_id=MIKKEL)
        self.assertEqual(len(calls(app, "ai_task/generate_data")), 2)
        state, attrs = fake.last(app, "sensor.coffee_advice")
        self.assertEqual((state, attrs["error"]), ("error", "timeout"))
        self.assertEqual([e["role"] for e in attrs["thread"]], ["advisor", "person"])
        self.assertEqual(attrs["thread"][1]["who"], "mikkel")


class RestartTests(unittest.TestCase):
    def half(self):
        app = fake.make_app()
        tape = fake.synthetic_brew(BREW_ID, None)
        fake.replay(app, [s for s in tape if s[0] <= 100])
        fake.advance(app, T0 + 100 - app.now)
        self.assertEqual(coffee_state(app)[0], "brewing")
        app._save_state()
        return app, [(t, s) for t, s in tape if t > 110]

    def test_a_brew_in_flight_resumes_after_a_quick_restart(self):
        app, rest = self.half()
        again = fake.make_app(state_dir=app.dir, now=T0 + 110, states=app.states)
        self.assertEqual(coffee_state(again)[0], "brewing")
        fake.replay(again, rest, start=T0)
        record = fake.ledger(again)[-1]
        self.assertEqual((record["outcome"], record["total_s"]), ("complete", 207))
        self.assertLess(record["coverage"], 1.0)
        data = json.loads((again.dir / "media" / "brews" / f"{BREW_ID}.json").read_text())
        self.assertIn(None, data["cup"])

    def test_a_cup_lifted_after_a_restart_while_ready_is_picked_up(self):
        app = fake.make_app()
        fake.cup_on(app)
        fake.replay(app, [(0, ("op", "start", {"variant": "usual"}, TABLET))]
                    + [s for s in fake.synthetic_brew(BREW_ID, None) if s[0] < 250 and s[1][0] != "op"])
        fake.advance(app, 10)
        app._save_state()
        again = fake.make_app(state_dir=app.dir, now=app.now + 1, states=app.states)
        self.assertEqual(coffee_state(again)[0], "ready")
        fake.set_entity(again, "sensor.xbloom_studio_scale_weight", "-270.6")
        fake.advance(again, 5)
        self.assertEqual(coffee_state(again)[0], "picked_up")

    def test_a_brew_too_old_to_resume_is_closed_as_abandoned(self):
        app, _ = self.half()
        states = dict(app.states)
        again = fake.make_app(state_dir=app.dir, now=app.now + 1500, states=states)
        record = fake.ledger(again)[-1]
        self.assertEqual((record["outcome"], record["stop_reason"]), ("stopped", "abandoned"))
        self.assertEqual(coffee_state(again)[0], "stopped")


class GuardTests(unittest.TestCase):
    def test_no_attribute_or_method_shadows_appdaemon(self):
        source = (Path(cm.__file__)).read_text()
        tree = ast.parse(source)
        assigned = {node.attr for node in ast.walk(tree)
                    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
                    and isinstance(node.value, ast.Name) and node.value.id == "self"}
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "CoffeeMachine")
        defined = {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.assertEqual(sorted((assigned | defined) & APPDAEMON_NAMES), [])

    def test_log_lines_are_ascii(self):
        app = fake.make_app(recipes=({**fake.USUAL, "name": "Café — 4 Pour Recipe"},),
                            usual_name="Café — 4 Pour Recipe")
        brew(app, user=MIKKEL)
        fake.op(app, "beans_add", {"grams": 250, "new_name": "Käffe"})
        self.assertTrue(app.logs)
        for level, message in app.logs:
            self.assertTrue(message.isascii(), message)

    def test_the_yaml_has_no_log_key_and_flat_values(self):
        self.assertNotIn("log", fake.CONFIG)
        self.assertEqual(fake.CONFIG["dependencies"], "MobileNotifier")
        for key, value in fake.CONFIG.items():
            self.assertNotIsInstance(value, dict, key)


if __name__ == "__main__":
    unittest.main()
