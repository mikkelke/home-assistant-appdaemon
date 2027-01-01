# tests/test_intercom.py - unit tests for Intercom's pure/persistence surface
# (resume_decision, the ring-state save/load helpers, and _handle_trigger's
# clean-edge-vs-replay-edge branching) - mirrors test_lock_health.py's
# stub-and-import pattern.
# Run from repo root: python3 -m unittest discover -s apps/intercom/tests -q
# Imports the real module by stubbing the appdaemon package (not installed locally),
# so the code under test is the deployed code, not a duplicate.

import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Stub appdaemon.plugins.hass.hassapi before importing the app module.
_hassapi = types.ModuleType("appdaemon.plugins.hass.hassapi")
_hassapi.Hass = object
for name, mod in (
    ("appdaemon", types.ModuleType("appdaemon")),
    ("appdaemon.plugins", types.ModuleType("appdaemon.plugins")),
    ("appdaemon.plugins.hass", types.ModuleType("appdaemon.plugins.hass")),
    ("appdaemon.plugins.hass.hassapi", _hassapi),
):
    sys.modules.setdefault(name, mod)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import intercom  # noqa: E402

NOW = datetime(2026, 7, 27, 12, 0, 0, tzinfo=timezone.utc)


class ResumeDecisionTests(unittest.TestCase):
    def test_succeeded_discards_regardless_of_age(self):
        self.assertEqual(
            intercom.resume_decision({"succeeded": True}, age_s=5, max_age_s=60), "discard_succeeded")
        self.assertEqual(
            intercom.resume_decision({"succeeded": True}, age_s=99999, max_age_s=60), "discard_succeeded")

    def test_missing_succeeded_key_defaults_falsy(self):
        self.assertEqual(intercom.resume_decision({}, age_s=10, max_age_s=60), "alert")

    def test_negative_age_is_stale(self):
        self.assertEqual(intercom.resume_decision({"succeeded": False}, age_s=-1, max_age_s=60), "discard_stale")

    def test_within_window_is_alert(self):
        self.assertEqual(intercom.resume_decision({"succeeded": False}, age_s=0, max_age_s=60), "alert")
        self.assertEqual(intercom.resume_decision({"succeeded": False}, age_s=30, max_age_s=60), "alert")
        self.assertEqual(intercom.resume_decision({"succeeded": False}, age_s=60, max_age_s=60), "alert")  # boundary

    def test_over_max_age_is_stale(self):
        self.assertEqual(intercom.resume_decision({"succeeded": False}, age_s=61, max_age_s=60), "discard_stale")


def _bare_intercom(state_file):
    """A bare, un-initialized Intercom instance (bypasses initialize()/AD wiring
    entirely, via __new__ - hass.Hass is stubbed to `object` above) with just
    _state_file set - enough to exercise the ring-persistence helpers below, which
    only ever touch self._state_file and self.log."""
    app = intercom.Intercom.__new__(intercom.Intercom)
    app._state_file = state_file
    app.log = lambda *a, **kw: None
    return app


class RingStateRoundTripTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.state_file = Path(tmpdir.name) / "intercom_state.json"
        self.app = _bare_intercom(self.state_file)

    def test_missing_file_loads_empty_dict(self):
        self.assertEqual(self.app._load_ring_state(), {})

    def test_save_then_load_round_trip(self):
        records = {"binary_sensor.front": {"ring_ts": NOW.isoformat(), "ring_label": "front door",
                                            "lock_entity": "lock.front", "succeeded": False}}
        self.app._save_ring_state(records)
        self.assertEqual(self.app._load_ring_state(), records)

    def test_save_is_atomic_no_leftover_tmp_file(self):
        self.app._save_ring_state({"a": 1})
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        self.assertTrue(self.state_file.exists())
        self.assertFalse(tmp.exists())

    def test_persist_ring_writes_expected_schema(self):
        self.app._persist_ring("binary_sensor.front", NOW, "front door", "lock.front")
        on_disk = json.loads(self.state_file.read_text())
        self.assertEqual(on_disk, {
            "binary_sensor.front": {
                "ring_ts": NOW.isoformat(),
                "ring_label": "front door",
                "lock_entity": "lock.front",
                "succeeded": False,
            }
        })

    def test_mark_ring_succeeded_updates_existing_record_only(self):
        self.app._persist_ring("binary_sensor.front", NOW, "front door", "lock.front")
        self.app._mark_ring_succeeded("binary_sensor.front")
        self.assertTrue(self.app._load_ring_state()["binary_sensor.front"]["succeeded"])
        # No record for this entity yet - must not fabricate one.
        self.app._mark_ring_succeeded("binary_sensor.back")
        self.assertNotIn("binary_sensor.back", self.app._load_ring_state())

    def test_forget_ring_deletes_and_is_idempotent(self):
        self.app._persist_ring("binary_sensor.front", NOW, "front door", "lock.front")
        self.app._forget_ring("binary_sensor.front")
        self.assertEqual(self.app._load_ring_state(), {})
        self.app._forget_ring("binary_sensor.front")  # second call: no-op, must not raise
        self.assertEqual(self.app._load_ring_state(), {})

    def test_parse_ts_round_trip_and_unparseable(self):
        self.assertEqual(intercom.Intercom._parse_ts(NOW.isoformat()), NOW)
        self.assertIsNone(intercom.Intercom._parse_ts(None))
        self.assertIsNone(intercom.Intercom._parse_ts(""))
        self.assertIsNone(intercom.Intercom._parse_ts("not-a-timestamp"))


def _fake_handle_trigger_app(state_file, states):
    """A bare Intercom instance with the minimal duck-typed AD surface
    _handle_trigger touches, so its clean_edge/replay-edge branching can be
    exercised without a real AppDaemon runtime. run_in is captured, not executed -
    this does not exercise _perform_unlock/_verify_unlock or the real timer
    lifecycle, only what _handle_trigger itself decides to schedule/persist."""
    app = intercom.Intercom.__new__(intercom.Intercom)
    app._state_file = state_file
    app.trigger_map = {
        "binary_sensor.front": {
            "message": "Someone is at the front door",
            "lock": "lock.front",
            "followup": "I opened the front door",
            "door_sensor": None,
            "ring_label": "front door",
        }
    }
    app.last_trigger_at = {}
    app.pending_unlocks = {}
    app.unlock_outcomes = {}
    app.abb_unlock_doors = {}  # unconfigured (default) - _handle_trigger's ABB branch must be a no-op
    app.voice_before_unlock = {}  # unconfigured: unlock dispatches immediately
    app.voice_before_unlock_message = "Door is opening."
    app.voice_before_unlock_tts = "tts.piper"
    app.voice_before_unlock_ceiling_s = 8.0
    app._voice_unlock_pending = {}
    app.auto_open_entity = "input_boolean.auto_open"
    app.debounce_s = 5
    app.unlock_delay_s = 1
    app.unlock_repeat_count = 2
    app.unlock_repeat_interval_s = 7
    app.sonos_notifier = None  # skip TTS/submit_to_executor entirely - not under test here
    app.run_in_calls = []

    app.get_now = lambda: NOW
    app.log = lambda *a, **kw: None
    app.get_state = lambda entity, attribute=None: states.get(entity)
    app.fire_event = lambda *a, **kw: None
    app.timer_running = lambda handle: False
    app.cancel_timer = lambda handle: None

    def fake_run_in(callback, delay, **kwargs):
        app.run_in_calls.append((delay, kwargs))
        return f"handle-{len(app.run_in_calls)}"
    app.run_in = fake_run_in
    return app


class HandleTriggerEdgeTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.state_file = Path(tmpdir.name) / "intercom_state.json"
        self.states = {"input_boolean.auto_open": "on", "lock.front": "locked"}
        self.app = _fake_handle_trigger_app(self.state_file, self.states)

    def test_clean_edge_schedules_unlocks_and_persists(self):
        self.app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        self.assertEqual(len(self.app.run_in_calls), self.app.unlock_repeat_count)
        on_disk = json.loads(self.state_file.read_text())
        self.assertIn("binary_sensor.front", on_disk)
        self.assertFalse(on_disk["binary_sensor.front"]["succeeded"])

    def test_replay_edge_never_schedules_unlocks_or_persists(self):
        self.app._handle_trigger("binary_sensor.front", "state", "unavailable", "on", {})
        self.assertEqual(self.app.run_in_calls, [])
        self.assertFalse(self.state_file.exists())

    def test_unknown_to_on_is_also_a_replay_edge(self):
        self.app._handle_trigger("binary_sensor.front", "state", "unknown", "on", {})
        self.assertEqual(self.app.run_in_calls, [])
        self.assertFalse(self.state_file.exists())

    def test_non_on_new_state_is_ignored_entirely(self):
        self.app._handle_trigger("binary_sensor.front", "state", "on", "off", {})
        self.assertEqual(self.app.run_in_calls, [])
        self.assertFalse(self.state_file.exists())


class AbbRingTriggerTests(unittest.TestCase):
    """An ABB SIP ring is handled as a clean edge of its door's ESP sensor."""

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.state_file = Path(tmpdir.name) / "intercom_state.json"
        self.states = {"input_boolean.auto_open": "on", "lock.front": "locked"}
        self.app = _fake_handle_trigger_app(self.state_file, self.states)
        self.app.abb_ring_sensors = {"100000002": "binary_sensor.front"}

    def test_abb_ring_schedules_the_unlock(self):
        self.app._on_abb_ring("abb_welcome_ring", {"station_id": "100000002"}, {})
        self.assertEqual(len(self.app.run_in_calls), self.app.unlock_repeat_count)
        self.assertIn("binary_sensor.front", json.loads(self.state_file.read_text()))

    def test_the_esp_edge_after_an_abb_ring_is_debounced(self):
        self.app._on_abb_ring("abb_welcome_ring", {"station_id": "100000002"}, {})
        self.app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        self.assertEqual(len(self.app.run_in_calls), self.app.unlock_repeat_count)

    def test_an_abb_ring_after_the_esp_edge_is_debounced(self):
        self.app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        self.app._on_abb_ring("abb_welcome_ring", {"station_id": "100000002"}, {})
        self.assertEqual(len(self.app.run_in_calls), self.app.unlock_repeat_count)

    def test_unmapped_or_missing_station_does_nothing(self):
        for data in ({"station_id": "100000009"}, {"station_id": ""}, {}, None):
            with self.subTest(data=data):
                self.app._on_abb_ring("abb_welcome_ring", data, {})
        self.assertEqual(self.app.run_in_calls, [])
        self.assertFalse(self.state_file.exists())


# ---------------------------------------------------------------------------
# ABB-native unlock experiment (see abb_unlock_doors in intercom.yaml).
#
# Unlike _fake_handle_trigger_app above (which only inspects what
# _handle_trigger decides to schedule/persist), these tests need to actually
# fire the captured run_in callbacks - the ack watchdog's timeout, and the ESP
# ladder's unlock_callback/_verify_unlock chain it can fall back to - so the
# fixture mirrors test_abb_welcome_bridge.py's Clock + capture-and-replay
# run_in pattern instead.
# ---------------------------------------------------------------------------


class Clock:
    def __init__(self, at):
        self.at = at

    def now(self):
        return self.at


def _run_scheduled(app, callback_name):
    """Run (and consume) every currently-captured run_in call bound to the
    given function name - mirrors test_abb_welcome_bridge.py's helper of the
    same name/contract. A callback that schedules more work of a DIFFERENT
    name (e.g. the timeout scheduling the ESP ladder) lands in run_in_calls
    for a later pass, not this one."""
    pending = app.run_in_calls
    app.run_in_calls = []
    ran = 0
    remaining = []
    for callback, delay, kwargs in pending:
        if getattr(callback, "__name__", "") == callback_name:
            callback(kwargs)
            ran += 1
        else:
            remaining.append((callback, delay, kwargs))
    app.run_in_calls = remaining + app.run_in_calls
    return ran


def _fake_abb_app(tmpdir, clock, states, abb_unlock_doors=None, voice_before_unlock=None,
                  abb_rescue_back_station=""):
    """A bare Intercom instance with the full duck-typed AD surface the
    ABB-native unlock path touches: run_in is captured AND replayable (see
    _run_scheduled), submit_to_executor runs inline (so _press_abb_button's
    call_service is recorded synchronously), and call_service/create_task are
    recorded - enough to exercise the ring path, the ack-timeout ESP fallback,
    and the external-press watchdog end to end."""
    app = intercom.Intercom.__new__(intercom.Intercom)
    tmp = Path(tmpdir)
    app._state_file = tmp / "intercom_state.json"
    app.trigger_map = {
        "binary_sensor.front": {
            "message": "Someone is at the front door",
            "lock": "lock.front",
            "followup": "I opened the front door",
            "door_sensor": None,
            "ring_label": "front door",
        },
        "binary_sensor.back": {
            "message": "Someone is at the back door",
            "lock": "lock.back",
            "followup": "I opened the back door",
            "door_sensor": None,
            "ring_label": "back door",
        },
    }
    app.back_lock = "lock.back"
    app.abb_rescue_back_station = abb_rescue_back_station
    app.door_lock_info = {"front door": {"lock": "lock.front", "door_sensor": None}}
    app.abb_unlock_doors = dict(abb_unlock_doors or {})
    app.abb_button_to_door = {v: k for k, v in app.abb_unlock_doors.items()}
    app.abb_unlock_ack_timeout_s = 2.5
    app.voice_before_unlock = dict(voice_before_unlock or {})
    app.voice_before_unlock_message = "Door is opening."
    app.voice_before_unlock_tts = "tts.piper"
    app.voice_before_unlock_ceiling_s = 8.0
    app._voice_unlock_pending = {}
    app._abb_watchdogs = {}
    app._own_abb_press_at = {}

    app.last_trigger_at = {}
    app.pending_unlocks = {}
    app.unlock_outcomes = {}
    app.auto_open_entity = "input_boolean.auto_open"
    app.debounce_s = 5
    app.unlock_delay_s = 1
    app.unlock_repeat_count = 2
    app.unlock_repeat_interval_s = 7
    app.sonos_notifier = None  # skip TTS - not under test here
    app.notify_target = "mikkel"
    app.abb_bridge = None
    app._street_courier = None

    app.get_now = clock.now
    app.logs = []
    app.log = lambda msg, level="INFO": app.logs.append((level, msg))
    app.get_state = lambda entity, attribute=None: states.get(entity)
    app.events = []
    app.fire_event = lambda name, **kwargs: app.events.append((name, kwargs))
    app.timer_running = lambda handle: False
    app.cancel_timer = lambda handle: None

    app.run_in_calls = []

    def fake_run_in(callback, delay, **kwargs):
        app.run_in_calls.append((callback, delay, kwargs))
        return f"handle-{len(app.run_in_calls)}"
    app.run_in = fake_run_in

    def inline_executor(fn, *args, **kwargs):
        fn(*args, **kwargs)
    app.submit_to_executor = inline_executor

    app.service_calls = []
    app.call_service = lambda service, **kwargs: app.service_calls.append((service, kwargs))

    app.pushes = []

    class FakeNotifier:
        def notify(self, **kwargs):  # plain callable: Intercom wraps it in create_task
            app.pushes.append(kwargs)
            return None
    app.mobile_notifier = FakeNotifier()
    app.created_tasks = []
    app.create_task = lambda x: app.created_tasks.append(x)
    return app


def _opened(app):
    """The cause of every house feed row that reports a confirmed auto-open: one per ring the intercom opened."""
    return [kwargs["cause"] for name, kwargs in app.events
            if name == "house_events_report" and kwargs["effect"].startswith("Opened")]


class AbbNativeUnlockTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmpdir = tmpdir.name
        self.clock = Clock(NOW)
        self.states = {"input_boolean.auto_open": "on", "lock.front": "locked"}

    def _app(self, abb_unlock_doors=None, voice_before_unlock=None):
        return _fake_abb_app(self.tmpdir, self.clock, self.states, abb_unlock_doors, voice_before_unlock)

    # --- voice_before_unlock: ring -> recording -> announcement -> unlock ---

    def test_voice_before_unlock_defers_the_unlock_and_speaks_first(self):
        """The visitor is only in frame until the door opens, and this gateway
        needs ~2s for a first video frame while the unlock fires at ~+0.45s -
        so opening immediately guarantees an empty clip."""
        app = self._app(
            {"front door": "button.abb_front"},
            voice_before_unlock={"front door": "camera.abb_front"},
        )
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        # Spoke, and did NOT press the button yet.
        self.assertTrue(
            any(c[0] == "abb_welcome/play_audio" for c in app.service_calls),
            "should have spoken before unlocking",
        )
        self.assertEqual(
            [c for c in app.service_calls if c[0] == "button/press"], []
        )
        self.assertIn("_deferred_unlock", [cb.__name__ for cb, _, _ in app.run_in_calls])

        # ...and the unlock happens once the wait elapses.
        _run_scheduled(app, "_deferred_unlock")
        self.assertEqual(
            [c for c in app.service_calls if c[0] == "button/press"],
            [("button/press", {"entity_id": "button.abb_front"})],
        )

    def test_unlock_still_happens_when_the_voice_is_rejected(self):
        """SAFETY: the announcement can never gate the door.

        play_audio has been rejected outright and has sent zero packets on live
        rings, so a voice failure must cost the wait and nothing else.
        """
        app = self._app(
            {"front door": "button.abb_front"},
            voice_before_unlock={"front door": "camera.abb_front"},
        )

        def reject(service, **kwargs):
            app.service_calls.append((service, kwargs))
            if service == "abb_welcome/play_audio":
                return {"success": False, "error": {"code": "x", "message": "in use"}}
            return None

        app.call_service = reject
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        _run_scheduled(app, "_deferred_unlock")
        self.assertEqual(
            [c for c in app.service_calls if c[0] == "button/press"],
            [("button/press", {"entity_id": "button.abb_front"})],
        )

    # --- the door opens on the sentence ending, not on a timer ---

    def _press(self, app):
        return [c for c in app.service_calls if c[0] == "button/press"]

    def test_announcement_finishing_opens_the_door_without_waiting_for_the_ceiling(self):
        """The whole point: play_audio returns only once the last 20 ms frame
        has been sent, so the bridge's event IS the sentence ending - the door
        follows it instead of a timer that guesses when it will be."""
        app = self._app(
            {"front door": "button.abb_front"},
            voice_before_unlock={"front door": "camera.abb_front"},
        )
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        self.assertEqual(self._press(app), [], "must not open before the sentence")

        app._on_announcement_spoken("abb_announcement_spoken", {"door": "front door"}, {})
        self.assertEqual(
            self._press(app),
            [("button/press", {"entity_id": "button.abb_front"})],
        )

    def test_ceiling_cannot_open_the_door_a_second_time(self):
        """The announcement and the ceiling race by design. Exactly one wins -
        a door that opens twice would re-buzz whoever is standing there."""
        app = self._app(
            {"front door": "button.abb_front"},
            voice_before_unlock={"front door": "camera.abb_front"},
        )
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        app._on_announcement_spoken("abb_announcement_spoken", {"door": "front door"}, {})
        _run_scheduled(app, "_deferred_unlock")  # the ceiling fires late anyway

        self.assertEqual(len(self._press(app)), 1)

    def test_ceiling_still_opens_the_door_when_the_sentence_never_plays(self):
        """SAFETY, unchanged: the station's talkback can refuse every attempt,
        and then no event ever comes. The door must still open."""
        app = self._app(
            {"front door": "button.abb_front"},
            voice_before_unlock={"front door": "camera.abb_front"},
        )
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        _run_scheduled(app, "_deferred_unlock")

        self.assertEqual(
            self._press(app),
            [("button/press", {"entity_id": "button.abb_front"})],
        )

    def test_announcement_for_a_door_we_are_not_holding_is_ignored(self):
        """The bridge speaks at the back door too; nothing is waiting there."""
        app = self._app(
            {"front door": "button.abb_front"},
            voice_before_unlock={"front door": "camera.abb_front"},
        )
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        app._on_announcement_spoken("abb_announcement_spoken", {"door": "back door"}, {})

        self.assertEqual(self._press(app), [], "another door must not open ours")

    def test_a_stale_ceiling_does_not_open_the_door_for_a_superseded_ring(self):
        """A second ring replaces the hold on that door. The first ring's timer
        is still armed and must not act for a ring nobody is holding any more -
        the newer ring carries its own sentence and its own ceiling."""
        app = self._app(
            {"front door": "button.abb_front"},
            voice_before_unlock={"front door": "camera.abb_front"},
        )
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        stale_cb, stale_kwargs = [
            (cb, kw)
            for cb, _, kw in app.run_in_calls
            if getattr(cb, "__name__", "") == "_deferred_unlock"
        ][0]

        # A newer ring takes the door over, with its own ring_ts.
        app._voice_unlock_pending["front door"] = {
            "ring_ts": stale_kwargs["ring_ts"] + timedelta(seconds=99),
            "handle": "handle-newer",
            "args": dict(stale_kwargs),
        }
        stale_cb(stale_kwargs)  # the first ring's ceiling fires late

        self.assertEqual(self._press(app), [], "stale ceiling must not open the door")
        self.assertIn("front door", app._voice_unlock_pending, "newer hold survives")

    def test_unlock_still_happens_when_the_voice_raises(self):
        """A hung or throwing announcement must not leave the door shut."""
        app = self._app(
            {"front door": "button.abb_front"},
            voice_before_unlock={"front door": "camera.abb_front"},
        )

        def boom(service, **kwargs):
            if service == "abb_welcome/play_audio":
                raise RuntimeError("tts exploded")
            app.service_calls.append((service, kwargs))

        app.call_service = boom
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        _run_scheduled(app, "_deferred_unlock")
        self.assertEqual(
            [c for c in app.service_calls if c[0] == "button/press"],
            [("button/press", {"entity_id": "button.abb_front"})],
        )

    def test_unconfigured_door_unlocks_immediately_as_before(self):
        """No voice configured -> unchanged behaviour, no deferral."""
        app = self._app({"front door": "button.abb_front"})
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        self.assertEqual(
            [c for c in app.service_calls if c[0] == "button/press"],
            [("button/press", {"entity_id": "button.abb_front"})],
        )
        self.assertNotIn(
            "_deferred_unlock", [cb.__name__ for cb, _, _ in app.run_in_calls]
        )

    # --- a repeat ring inside one visit: its sentence has already played ---

    def _with_bridge(self, app, spoken):
        asked = []

        class FakeBridge:
            def voice_already_spoken(self, door):
                asked.append(door)
                return spoken
        app.get_app = lambda name: FakeBridge()
        return asked

    def _held_front_door_app(self):
        return self._app(
            {"front door": "button.abb_front"},
            voice_before_unlock={"front door": "camera.abb_front"},
        )

    def _assert_door_is_held(self, app):
        """The hold exactly as it has always been: ceiling armed, record kept,
        door shut until the sentence or the ceiling releases it."""
        self.assertEqual(self._press(app), [])
        self.assertEqual(
            [(cb.__name__, delay) for cb, delay, _ in app.run_in_calls
             if cb.__name__ == "_deferred_unlock"],
            [("_deferred_unlock", app.voice_before_unlock_ceiling_s)],
        )
        self.assertEqual(list(app._voice_unlock_pending), ["front door"])
        self.assertTrue(any(
            msg.startswith("VOICE-BEFORE-UNLOCK door=front door") for _, msg in app.logs
        ))
        self.assertFalse(any("VOICE-REPEAT" in msg for _, msg in app.logs))
        _run_scheduled(app, "_deferred_unlock")
        self.assertEqual(
            self._press(app), [("button/press", {"entity_id": "button.abb_front"})]
        )

    def test_repeat_ring_after_the_sentence_opens_now_without_a_hold(self):
        """The bridge folds a repeat ring into the open visit and never speaks
        again, so a hold would only ever end on the ceiling."""
        app = self._held_front_door_app()
        asked = self._with_bridge(app, True)
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        self.assertEqual(asked, ["front door"])
        self.assertEqual(
            self._press(app), [("button/press", {"entity_id": "button.abb_front"})]
        )
        self.assertEqual(app._voice_unlock_pending, {})
        self.assertNotIn(
            "_deferred_unlock", [cb.__name__ for cb, _, _ in app.run_in_calls]
        )
        self.assertIn(
            ("INFO", "VOICE-REPEAT door=front door already spoke this visit, opening now"),
            app.logs,
        )
        self.assertFalse(any(
            msg.startswith("VOICE-BEFORE-UNLOCK door=") for _, msg in app.logs
        ))

        # Nothing is held, so a late announcement cannot open it a second time.
        app._on_announcement_spoken("abb_announcement_spoken", {"door": "front door"}, {})
        self.assertEqual(len(self._press(app)), 1)

    def test_repeat_ring_dispatches_what_the_hold_would_have_stored(self):
        held = self._held_front_door_app()
        self._with_bridge(held, False)
        held_calls = []
        held._dispatch_unlock = lambda *args: held_calls.append(args)
        held._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        held._on_announcement_spoken("abb_announcement_spoken", {"door": "front door"}, {})

        repeat = self._held_front_door_app()
        self._with_bridge(repeat, True)
        repeat_calls = []
        repeat._dispatch_unlock = lambda *args: repeat_calls.append(args)
        repeat._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        self.assertEqual(len(held_calls), 1)
        self.assertEqual(repeat_calls, held_calls)

    def test_bridge_reporting_no_sentence_yet_still_holds_the_door(self):
        app = self._held_front_door_app()
        asked = self._with_bridge(app, False)
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        self.assertEqual(asked, ["front door"])
        self._assert_door_is_held(app)

    def test_bridge_absent_still_holds_the_door(self):
        app = self._held_front_door_app()
        app.get_app = lambda name: None
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        self._assert_door_is_held(app)

    def test_bridge_lookup_raising_still_holds_the_door(self):
        app = self._held_front_door_app()

        def boom(name):
            raise RuntimeError("bridge exploded")
        app.get_app = boom
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        self._assert_door_is_held(app)

    def test_bridge_method_raising_still_holds_the_door(self):
        app = self._held_front_door_app()

        class BadBridge:
            def voice_already_spoken(self, door):
                raise ValueError("mid-reload")
        app.get_app = lambda name: BadBridge()
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        self._assert_door_is_held(app)

    def test_a_stale_cached_bridge_is_never_asked(self):
        """A bridge that reloaded on its own leaves its old instance with a visit
        nobody will close. Only the live bridge may answer."""
        app = self._held_front_door_app()

        class StaleBridge:
            def voice_already_spoken(self, door):
                return True
        app.abb_bridge = StaleBridge()
        self._with_bridge(app, False)
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        self._assert_door_is_held(app)

    def test_abb_ack_in_time_succeeds_without_esp_unlock(self):
        app = self._app({"front door": "button.abb_front"})
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        # Pressed the ABB button (not the ESP lock), armed exactly the ack
        # watchdog, and scheduled NO ESP unlock_callback attempts.
        self.assertEqual(app.service_calls, [("button/press", {"entity_id": "button.abb_front"})])
        self.assertIn("front door", app._abb_watchdogs)
        scheduled = [cb.__name__ for cb, _, _ in app.run_in_calls]
        self.assertEqual(scheduled, ["on_timeout"])

        # ESP lock reports the physical ack 0.8s later.
        self.clock.at = NOW + timedelta(seconds=0.8)
        self.states["lock.front"] = "unlocking"
        app._on_esp_lock_ack("lock.front", "state", "locked", "unlocking", {"door_label": "front door"})

        self.assertNotIn("front door", app._abb_watchdogs)
        self.assertTrue(any("ABB-UNLOCK ok door=front door" in msg for _, msg in app.logs))
        self.assertEqual(_opened(app), ["Someone rang the front door"])
        self.assertEqual(app.pushes, [])
        on_disk = json.loads((Path(self.tmpdir) / "intercom_state.json").read_text())
        self.assertTrue(on_disk["binary_sensor.front"]["succeeded"])

        # A later ack for the same, already-resolved watchdog must not double-report.
        app._on_esp_lock_ack("lock.front", "state", "unlocking", "unlocked", {"door_label": "front door"})
        self.assertEqual(_opened(app), ["Someone rang the front door"])
        self.assertEqual(app.pushes, [])
        # The ESP ladder itself was never touched.
        self.assertEqual(app.service_calls, [("button/press", {"entity_id": "button.abb_front"})])

    def test_abb_ack_timeout_falls_back_to_esp_success_reports_once(self):
        app = self._app({"front door": "button.abb_front"})
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        self.assertEqual(_run_scheduled(app, "on_timeout"), 1)
        self.assertTrue(any(
            level == "WARNING" and "ABB-UNLOCK timeout door=front door" in msg for level, msg in app.logs
        ))
        self.assertNotIn("front door", app._abb_watchdogs)

        # Falls through to the UNCHANGED ESP ladder: unlock_repeat_count attempts.
        scheduled = [cb.__name__ for cb, _, _ in app.run_in_calls]
        self.assertEqual(scheduled, ["unlock_callback"] * app.unlock_repeat_count)

        _run_scheduled(app, "unlock_callback")
        self.assertIn(("lock/unlock", {"entity_id": "lock.front"}), app.service_calls)
        self.states["lock.front"] = "unlocking"  # ESP's physical ack, before either verify runs
        _run_scheduled(app, "_verify_unlock")

        self.assertEqual(_opened(app), ["Someone rang the front door"])  # exactly once, not once per attempt
        self.assertEqual(app.pushes, [])

    def test_a_food_courier_ring_is_not_pushed_and_is_one_feed_row_not_one_per_attempt(self):
        app = self._app({"front door": "button.abb_front"})
        app.get_app = lambda name: None
        app._street_courier = ("food", NOW)
        self.states.update({"person.mikkel": "home", "person.kristine": "home"})
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        _run_scheduled(app, "on_timeout")
        _run_scheduled(app, "unlock_callback")
        self.states["lock.front"] = "unlocking"
        _run_scheduled(app, "_verify_unlock")

        self.assertEqual(app.pushes, [])
        self.assertEqual(_opened(app), ["Someone rang the front door"])

    def test_esp_ladder_stops_after_first_confirmed_unlock(self):
        app = self._app(abb_unlock_doors={})
        running = set()
        cancelled = []
        app.timer_running = lambda handle: handle in running
        app.cancel_timer = lambda handle: (cancelled.append(handle), running.discard(handle))
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        later_handles = list(app.pending_unlocks["binary_sensor.front"][1:])
        running.update(app.pending_unlocks["binary_sensor.front"])

        first_attempt = app.run_in_calls.pop(0)
        running.discard(app.pending_unlocks["binary_sensor.front"][0])
        first_attempt[0](first_attempt[2])
        self.states["lock.front"] = "unlocking"
        _run_scheduled(app, "_verify_unlock")

        self.assertEqual(cancelled, later_handles)
        self.assertNotIn("binary_sensor.front", app.pending_unlocks)
        self.assertEqual(_opened(app), ["Someone rang the front door"])
        self.assertEqual(app.pushes, [])

    def test_esp_ladder_keeps_retrying_while_unconfirmed(self):
        app = self._app(abb_unlock_doors={})
        running = set()
        cancelled = []
        app.timer_running = lambda handle: handle in running
        app.cancel_timer = lambda handle: (cancelled.append(handle), running.discard(handle))
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        running.update(app.pending_unlocks["binary_sensor.front"])

        first_attempt = app.run_in_calls.pop(0)
        first_attempt[0](first_attempt[2])
        _run_scheduled(app, "_verify_unlock")

        self.assertEqual(cancelled, [])
        self.assertEqual([cb.__name__ for cb, _, _ in app.run_in_calls], ["unlock_callback"] * (app.unlock_repeat_count - 1))

    def test_abb_ack_timeout_then_esp_failure_reports_once(self):
        app = self._app({"front door": "button.abb_front"})
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        _run_scheduled(app, "on_timeout")
        _run_scheduled(app, "unlock_callback")
        # Lock state never changes - every attempt fails to verify.
        _run_scheduled(app, "_verify_unlock")

        titles = [p["title"] for p in app.pushes]
        self.assertEqual(titles, ["Intercom auto-open failed"])  # exactly once
        self.assertEqual(_opened(app), [])

    def test_unconfigured_abb_unlock_doors_is_a_no_op(self):
        app = self._app(abb_unlock_doors={})
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})

        self.assertEqual(app.service_calls, [])  # no ABB button ever pressed
        self.assertEqual(app._abb_watchdogs, {})
        scheduled = [cb.__name__ for cb, _, _ in app.run_in_calls]
        self.assertEqual(scheduled, ["unlock_callback"] * app.unlock_repeat_count)

    def test_external_press_arms_watchdog_and_falls_back(self):
        app = self._app({"front door": "button.abb_front"})
        app._on_abb_button_state("button.abb_front", "state", "2020-01-01T00:00:00+00:00", NOW.isoformat(), {})

        self.assertIn("front door", app._abb_watchdogs)
        self.assertIsNone(app._abb_watchdogs["front door"]["trigger_entity"])
        scheduled = [cb.__name__ for cb, _, _ in app.run_in_calls]
        self.assertEqual(scheduled, ["on_timeout"])
        self.assertTrue(any(
            "ABB-UNLOCK external press detected door=front door" in msg for _, msg in app.logs
        ))

        _run_scheduled(app, "on_timeout")
        self.assertNotIn("front door", app._abb_watchdogs)
        scheduled = [cb.__name__ for cb, _, _ in app.run_in_calls]
        self.assertEqual(scheduled, ["unlock_callback"] * app.unlock_repeat_count)

        # No ring context - the ESP fallback runs, but there is no ring to
        # report on, success or failure.
        _run_scheduled(app, "unlock_callback")
        self.states["lock.front"] = "unlocking"
        _run_scheduled(app, "_verify_unlock")
        self.assertEqual(app.pushes, [])
        self.assertEqual(app.events, [])

    def test_own_press_does_not_arm_second_watchdog(self):
        app = self._app({"front door": "button.abb_front"})
        app._handle_trigger("binary_sensor.front", "state", "off", "on", {})
        self.assertEqual(len(app.run_in_calls), 1)  # the one watchdog _start_abb_unlock armed

        # The state change our own press causes arrives back at the button entity.
        app._on_abb_button_state("button.abb_front", "state", "unknown", NOW.isoformat(), {})

        self.assertEqual(len(app.run_in_calls), 1)  # unchanged - no second watchdog armed

    def test_stale_button_timestamp_is_ignored(self):
        app = self._app({"front door": "button.abb_front"})
        stale = (NOW - timedelta(hours=2)).isoformat()
        app._on_abb_button_state("button.abb_front", "state", "unknown", stale, {})

        self.assertEqual(app._abb_watchdogs, {})
        self.assertEqual(app.run_in_calls, [])
        self.assertTrue(any("stale" in msg.lower() for _, msg in app.logs))


# ---------------------------------------------------------------------------
# ABB rescue (see abb_rescue_back_station in intercom.yaml): back door only. When
# ESP attempt 1 of a ring is not confirmed, the ABB integration is asked to
# unlock inside the call HA already holds with the station; a later ESP attempt
# that finds the lock already unlocking confirms the ring instead of pulsing.
# ---------------------------------------------------------------------------


class AbbRescueTests(unittest.TestCase):
    BACK = "binary_sensor.back"
    FRONT = "binary_sensor.front"
    RESCUE = ("abb_welcome/unlock_in_call", {"station_id": "100000001"})
    PULSE = ("lock/unlock", {"entity_id": "lock.back"})

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmpdir = tmpdir.name
        self.clock = Clock(NOW)
        self.states = {"input_boolean.auto_open": "on", "lock.front": "locked", "lock.back": "locked"}

    def _ring(self, sensor=None, station="100000001"):
        sensor = sensor or self.BACK
        app = _fake_abb_app(self.tmpdir, self.clock, self.states, abb_rescue_back_station=station)
        app.unlock_repeat_count = 3
        self.running = set()
        self.cancelled = []
        app.timer_running = lambda handle: handle in self.running
        app.cancel_timer = lambda handle: (self.cancelled.append(handle), self.running.discard(handle))
        app._handle_trigger(sensor, "state", "off", "on", {})
        self.running.update(app.pending_unlocks[sensor])
        return app

    def _attempt(self, app, sensor=None):
        """Fire the ladder's next ESP attempt, as its timer would."""
        self.running.discard(app.pending_unlocks[sensor or self.BACK][0])
        index = [cb.__name__ for cb, _, _ in app.run_in_calls].index("unlock_callback")
        callback, _, kwargs = app.run_in_calls.pop(index)
        callback(kwargs)

    def _failed_first_attempt(self, app):
        self._attempt(app)
        _run_scheduled(app, "_verify_unlock")

    def _rescues(self, app):
        return [c for c in app.service_calls if c[0] == "abb_welcome/unlock_in_call"]

    def _pulses(self, app):
        return [c for c in app.service_calls if c[0] == "lock/unlock"]

    def _logged(self, app, text):
        return any(text in msg for _, msg in app.logs)

    def test_a_confirmed_first_attempt_does_not_rescue(self):
        app = self._ring()
        self._attempt(app)
        self.states["lock.back"] = "unlocking"
        _run_scheduled(app, "_verify_unlock")

        self.assertEqual(self._rescues(app), [])
        self.assertEqual(_opened(app), ["Someone rang the back door"])
        self.assertEqual(app.pushes, [])

    def test_an_unconfirmed_first_attempt_rescues_exactly_once_per_ring(self):
        app = self._ring()
        self._failed_first_attempt(app)

        self.assertEqual(self._rescues(app), [self.RESCUE])
        self.assertIn(("INFO", "ABB-RESCUE attempt door=back door station=100000001"), app.logs)
        self.assertEqual([cb.__name__ for cb, _, _ in app.run_in_calls], ["unlock_callback"] * 2)

        for _ in range(2):  # attempts 2 and 3 pulse and fail too
            self._attempt(app)
            _run_scheduled(app, "_verify_unlock")
        self.assertEqual(self._rescues(app), [self.RESCUE])
        self.assertEqual(len(self._pulses(app)), 3)
        self.assertEqual([p["title"] for p in app.pushes], ["Intercom auto-open failed"])
        self.assertEqual(_opened(app), [])

    def _verify(self, app, attempt):
        app._verify_unlock({
            "lock_entity": "lock.back", "state_before": "locked", "unlock_attempt": attempt,
            "followup": None, "door_sensor": None, "trigger_entity": self.BACK, "ring_ts": NOW,
        })

    def test_only_a_failed_first_attempt_rescues(self):
        app = self._ring()
        self._verify(app, 2)
        self.assertEqual(self._rescues(app), [])
        self._verify(app, 1)
        self.assertEqual(self._rescues(app), [self.RESCUE])

    def test_a_second_verify_of_the_first_attempt_does_not_rescue_again(self):
        app = self._ring()
        self._verify(app, 1)
        self._verify(app, 1)
        self.assertEqual(self._rescues(app), [self.RESCUE])

    def test_an_unclear_lock_state_after_the_first_attempt_rescues_too(self):
        app = self._ring()
        self._attempt(app)
        self.states["lock.back"] = "jammed"
        _run_scheduled(app, "_verify_unlock")

        self.assertTrue(self._logged(app, "Unlock state unclear"))
        self.assertEqual(self._rescues(app), [self.RESCUE])

    def test_a_lock_unlocking_at_the_next_attempt_confirms_the_ring_without_a_pulse(self):
        app = self._ring()
        self._failed_first_attempt(app)
        last_attempt = app.pending_unlocks[self.BACK][-1]
        self.states["lock.back"] = "unlocking"
        self._attempt(app)

        self.assertEqual(self._pulses(app), [self.PULSE])  # attempt 1's only
        self.assertTrue(self._logged(app, "ABB-RESCUE ok door=back door"))
        self.assertTrue(self._logged(
            app, "AUTO-OPEN: confirmed unlock of lock.back after back door ring (attempt abb-rescue)"))
        self.assertTrue(app.unlock_outcomes[self.BACK]["succeeded"])
        on_disk = json.loads((Path(self.tmpdir) / "intercom_state.json").read_text())
        self.assertTrue(on_disk[self.BACK]["succeeded"])
        self.assertEqual(_opened(app), ["Someone rang the back door"])
        self.assertEqual(app.pushes, [])
        self.assertEqual(self.cancelled, [last_attempt])
        self.assertNotIn(self.BACK, app.pending_unlocks)
        self.assertNotIn("_verify_unlock", [cb.__name__ for cb, _, _ in app.run_in_calls])

    def test_an_unlocked_lock_at_the_next_attempt_confirms_the_ring_too(self):
        app = self._ring()
        self._failed_first_attempt(app)
        self.states["lock.back"] = "unlocked"
        self._attempt(app)

        self.assertEqual(self._pulses(app), [self.PULSE])
        self.assertEqual(_opened(app), ["Someone rang the back door"])
        self.assertEqual(app.pushes, [])

    def test_a_lock_still_locked_at_the_next_attempt_is_pulsed_as_before(self):
        app = self._ring()
        self._failed_first_attempt(app)
        self._attempt(app)

        self.assertEqual(self._pulses(app), [self.PULSE, self.PULSE])
        self.assertFalse(self._logged(app, "ABB-RESCUE ok"))
        self.assertFalse(app.unlock_outcomes[self.BACK]["succeeded"])
        self.states["lock.back"] = "unlocking"
        _run_scheduled(app, "_verify_unlock")
        self.assertTrue(self._logged(
            app, "AUTO-OPEN: confirmed unlock of lock.back after back door ring (attempt 2)"))
        self.assertEqual(_opened(app), ["Someone rang the back door"])
        self.assertEqual(app.pushes, [])

    def test_another_rings_rescue_does_not_suppress_this_rings_pulse(self):
        app = self._ring()
        app.unlock_outcomes[self.BACK] = {
            "ring_ts": NOW + timedelta(seconds=30), "succeeded": False,
            "ring_label": "back door", "abb_rescue": True,
        }
        self.states["lock.back"] = "unlocking"
        self._attempt(app)

        self.assertEqual(self._pulses(app), [self.PULSE])
        self.assertFalse(self._logged(app, "ABB-RESCUE ok"))

    def test_without_the_key_nothing_is_ever_rescued(self):
        app = self._ring(station="")
        self._failed_first_attempt(app)
        self.states["lock.back"] = "unlocking"
        self._attempt(app)

        self.assertEqual(self._rescues(app), [])
        self.assertFalse(self._logged(app, "ABB-RESCUE"))
        self.assertNotIn("abb_rescue", app.unlock_outcomes[self.BACK])
        self.assertEqual(self._pulses(app), [self.PULSE, self.PULSE])  # unlocking is pulsed again, as before

    def test_an_already_unlocked_lock_is_still_pulsed_when_no_rescue_fired(self):
        self.states["lock.back"] = "unlocked"
        app = self._ring()
        self._attempt(app)

        self.assertEqual(self._pulses(app), [self.PULSE])
        self.assertTrue(self._logged(
            app, "Lock lock.back already unlocked, but sending unlock command again (attempt 1)"))

    def test_the_front_door_never_rescues(self):
        app = self._ring(sensor=self.FRONT)
        self._attempt(app, self.FRONT)
        _run_scheduled(app, "_verify_unlock")
        self.states["lock.front"] = "unlocking"
        self._attempt(app, self.FRONT)

        self.assertEqual(self._rescues(app), [])
        self.assertFalse(self._logged(app, "ABB-RESCUE"))
        self.assertEqual(self._pulses(app), [("lock/unlock", {"entity_id": "lock.front"})] * 2)

    def test_a_superseded_ring_does_not_rescue(self):
        app = self._ring()
        self._attempt(app)
        app.unlock_outcomes[self.BACK]["ring_ts"] = NOW + timedelta(seconds=30)  # a newer ring owns the record
        _run_scheduled(app, "_verify_unlock")

        self.assertEqual(self._rescues(app), [])

    def test_a_rescue_the_integration_rejects_is_logged_and_the_ladder_carries_on(self):
        app = self._ring()

        def reject(service, **kwargs):
            app.service_calls.append((service, kwargs))
            if service == "abb_welcome/unlock_in_call":
                return {"success": False, "error": {"code": "service_not_found", "message": "no such service"}}
            return None

        app.call_service = reject
        self._failed_first_attempt(app)

        self.assertIn(
            ("WARNING", "ABB-RESCUE REJECTED station=100000001 service_not_found: no such service"), app.logs)
        self.assertEqual([cb.__name__ for cb, _, _ in app.run_in_calls], ["unlock_callback"] * 2)

    def _assert_failed_rescue_leaves_the_ring_alone(self, app):
        self._failed_first_attempt(app)
        self.assertEqual([cb.__name__ for cb, _, _ in app.run_in_calls], ["unlock_callback"] * 2)
        for _ in range(2):
            self._attempt(app)
            _run_scheduled(app, "_verify_unlock")
        self.assertEqual([p["title"] for p in app.pushes], ["Intercom auto-open failed"])
        self.assertEqual(_opened(app), [])

    def test_a_rescue_call_that_raises_does_not_disturb_the_ladder_or_the_failure_report(self):
        app = self._ring()
        record_call = app.call_service

        def call_service(service, **kwargs):
            if service == "abb_welcome/unlock_in_call":
                raise RuntimeError("synthetic")
            record_call(service, **kwargs)

        app.call_service = call_service
        self._assert_failed_rescue_leaves_the_ring_alone(app)
        self.assertIn(("WARNING", "ABB-RESCUE call failed for station 100000001: synthetic"), app.logs)

    def test_a_rescue_that_cannot_be_dispatched_does_not_disturb_the_ladder_or_the_failure_report(self):
        app = self._ring()
        run_inline = app.submit_to_executor

        def submit_to_executor(function, *args, **kwargs):
            if function == app._call_abb_rescue:
                raise RuntimeError("synthetic")
            run_inline(function, *args, **kwargs)

        app.submit_to_executor = submit_to_executor
        self._assert_failed_rescue_leaves_the_ring_alone(app)
        self.assertIn(("WARNING", "ABB-RESCUE dispatch failed for back door: synthetic"), app.logs)


class AbbRescueConfigTests(unittest.TestCase):
    """initialize() reads abb_rescue_back_station as one plain string."""

    def _initialized(self, **extra):
        app = intercom.Intercom.__new__(intercom.Intercom)
        app.args = {
            "front_sensor": "binary_sensor.front",
            "back_sensor": "binary_sensor.back",
            "front_lock": "lock.front",
            "back_lock": "lock.back",
            **extra,
        }
        app.logs = []
        app.log = lambda msg, level="INFO": app.logs.append((level, msg))
        app.get_app = lambda name: None
        app.get_state = lambda entity, attribute=None: "locked"
        app.listen_state = lambda *a, **kw: None
        app.listen_event = lambda *a, **kw: None
        app._resume_pending_rings = lambda: None
        app.initialize()
        return app

    def test_an_absent_or_empty_key_means_off(self):
        for extra in ({}, {"abb_rescue_back_station": ""}, {"abb_rescue_back_station": None}):
            with self.subTest(extra=extra):
                app = self._initialized(**extra)
                self.assertEqual(app.abb_rescue_back_station, "")
                self.assertFalse(any("ABB-RESCUE" in msg for _, msg in app.logs))

    def test_the_station_is_read_as_a_stripped_string(self):
        for raw in ("100000001", " 100000001 ", 100000001):
            with self.subTest(raw=raw):
                app = self._initialized(abb_rescue_back_station=raw)
                self.assertEqual(app.abb_rescue_back_station, "100000001")
                self.assertIn(("INFO", "ABB-RESCUE enabled for the back door, station 100000001"), app.logs)


class BackDoorFallbackTests(unittest.TestCase):
    """A person's unanswered back door press outside a ring gets one ABB press, never more."""

    BUTTON = "button.abb_back"

    def _app(self, **extra):
        self.clock = Clock(NOW)
        self.states = {"lock.back": "locked"}
        self.timers, self.listeners, self.calls = [], [], []
        app = intercom.Intercom.__new__(intercom.Intercom)
        app.args = {
            "front_sensor": "binary_sensor.front", "back_sensor": "binary_sensor.back",
            "front_lock": "lock.front", "back_lock": "lock.back",
            "back_door_fallback_button": self.BUTTON, "back_door_press_user_ids": ["person"], **extra,
        }
        self.logs = []
        app.log = lambda msg, **kw: self.logs.append(msg)
        app.get_app = lambda name: None
        app.get_now = self.clock.now
        app.get_state = lambda entity, attribute=None: self.states.get(entity)
        app.listen_state = lambda callback, *a, **kw: self.listeners.append(callback.__name__)
        app.listen_event = lambda callback, *a, **kw: self.listeners.append(callback.__name__)
        app._resume_pending_rings = lambda: None
        app.run_in = lambda callback, delay, **kw: self.timers.append((callback, delay, kw))
        app.submit_to_executor = lambda fn, *a: fn(*a)
        app.call_service = lambda service, **kw: self.calls.append((service, kw))
        app.initialize()
        return app

    def _press(self, app, entity_id="lock.back", user="person", delay=0):
        """A press handled `delay` seconds after Home Assistant fired it."""
        fired = (self.clock.at - timedelta(seconds=delay)).isoformat()
        app._on_back_door_press("call_service", {
            "domain": "lock", "service": "unlock", "service_data": {"entity_id": entity_id},
            "metadata": {"time_fired": fired, "context": {"user_id": user}},
        }, {})

    def _expire(self, seconds=1.5):
        self.clock.at += timedelta(seconds=seconds)
        timers, self.timers = self.timers, []
        for callback, _, kwargs in timers:
            callback(kwargs)

    def test_an_unanswered_press_gets_one_abb_press(self):
        for entity_id in ("lock.back", ["lock.back"]):
            with self.subTest(entity_id=entity_id):
                app = self._app()
                self._press(app, entity_id)
                self.assertEqual([delay for _, delay, _ in self.timers], [1.5])
                self._expire()
                self.assertEqual(self.calls, [("button/press", {"entity_id": self.BUTTON})])
                self.assertEqual(self.timers, [])

    def test_an_answered_press_never_reaches_abb(self):
        app = self._app()
        self._press(app)
        app._on_back_door_answer("lock.back", "state", "locked", "unlocking", {})
        self._expire()
        self.assertEqual(self.calls, [])

    def test_only_a_listed_account_opening_a_locked_back_door_counts(self):
        app = self._app()
        self._press(app, user="appdaemon")
        self._press(app, user=None)
        self._press(app, entity_id="lock.front")
        for state in ("unlocking", "unavailable"):
            self.states["lock.back"] = state
            self._press(app)
        self.assertEqual(self.timers, [])

    def test_only_a_fresh_press_on_a_still_locked_door_opens(self):
        for delay, seconds, state, expected in (
            (0, 4, "locked", 1), (0, 4.1, "locked", 0), (3, 1.5, "locked", 0), (0, 1.5, "unavailable", 0),
        ):
            with self.subTest(delay=delay, seconds=seconds, state=state):
                app = self._app()
                self._press(app, delay=delay)
                self.states["lock.back"] = state
                self._expire(seconds)
                self.assertEqual(len(self.calls), expected)

    def test_a_rejected_abb_press_is_logged(self):
        app = self._app()
        app.call_service = lambda service, **kw: {"success": False, "error": "busy"}
        self._press(app)
        self._expire()
        self.assertTrue(any("rejected" in msg for msg in self.logs))

    def test_two_quick_presses_get_one_abb_press(self):
        app = self._app()
        self._press(app)
        self.clock.at += timedelta(seconds=1)
        self._press(app)
        self._expire()
        self.assertEqual(len(self.calls), 1)

    def test_a_ring_at_either_street_door_keeps_abb_out(self):
        for sensor in ("binary_sensor.front", "binary_sensor.back"):
            for age, expected in ((-1, 0), (60, 0), (120, 1)):
                with self.subTest(sensor=sensor, age=age):
                    app = self._app()
                    app.last_trigger_at[sensor] = NOW - timedelta(seconds=age)
                    self._press(app)
                    self._expire()
                    self.assertEqual(len(self.calls), expected)

    def test_a_missing_button_or_account_list_means_off(self):
        for key in ("back_door_fallback_button", "back_door_press_user_ids"):
            with self.subTest(key=key):
                self._app(**{key: None})
                self.assertNotIn("_on_back_door_press", self.listeners)


# ---------------------------------------------------------------------------
# Courier wording: a ring says what sensor.home_delivery's door_courier_kind
# says is due. Only the words change - the notifier gets the same single call
# (so SonosNotifier's quiet hours, rooms and volume apply exactly as before).
# ---------------------------------------------------------------------------


class SpyNotifier:
    def __init__(self):
        self.calls = []

    def notify(self, **kwargs):
        self.calls.append(kwargs)


def _fake_courier_app(state_file, states, clock):
    app = _fake_handle_trigger_app(state_file, states)
    app.trigger_map["binary_sensor.back"] = {
        "message": "Someone is at the back door", "lock": "lock.back", "followup": "I opened the back door",
        "door_sensor": None, "ring_label": "back door"}
    app.trigger_map["binary_sensor.apartment"] = {
        "message": "Someone is at the apartment door", "lock": None, "followup": None,
        "ring_label": "apartment door", "apartment": True}
    app.delivery_entity = "sensor.home_delivery"
    app.owner_entity = "person.mikkel"
    app._street_courier = None
    app.sonos_notifier = SpyNotifier()
    app.submit_to_executor = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    app.get_now = clock.now
    app.get_state = lambda entity, attribute=None: states.get((entity, attribute)) if attribute else states.get(entity)
    return app


class CourierWordingTests(unittest.TestCase):
    KIND = ("sensor.home_delivery", "door_courier_kind")

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.clock = Clock(NOW)
        self.states = {"input_boolean.auto_open": "on", "lock.front": "locked", "lock.back": "locked",
                       "person.mikkel": "home", self.KIND: "food"}
        self.app = _fake_courier_app(Path(tmpdir.name) / "intercom_state.json", self.states, self.clock)

    def ring(self, sensor="binary_sensor.front", old="off", later=0):
        self.clock.at = NOW + timedelta(seconds=later)
        self.app._handle_trigger(sensor, "state", old, "on", {})

    def spoken(self):
        return [call["message"] for call in self.app.sonos_notifier.calls]

    def test_food_with_mikkel_home_says_the_food_is_here_and_that_the_door_was_opened(self):
        self.ring()
        self.assertEqual(self.app.sonos_notifier.calls, [{"message": "The food is here. I opened the front door."}])

    def test_food_while_mikkel_is_away_is_named_as_his(self):
        for step, away in enumerate(("not_home", "work")):
            with self.subTest(away=away):
                self.states["person.mikkel"] = away
                self.ring(later=10 * step)
                self.assertEqual(self.spoken()[-1], "Mikkel's food is here. I opened the front door.")

    def test_groceries_and_parcels_while_mikkel_is_away_are_named_as_his(self):
        self.states["person.mikkel"] = "not_home"
        for step, (kind, here) in enumerate((("groceries", "Mikkel's groceries are here."),
                                             ("parcel", "A parcel for Mikkel is probably here."))):
            with self.subTest(kind=kind):
                self.states[self.KIND] = kind
                self.states["input_boolean.auto_open"] = "on"
                self.ring(later=20 * step)
                self.states["input_boolean.auto_open"] = "off"
                self.ring(later=20 * step + 10)
                self.assertEqual(self.spoken()[-2:], [f"{here} I opened the front door.", here])

    def test_food_with_auto_open_off_does_not_claim_to_have_opened_the_door(self):
        self.states["input_boolean.auto_open"] = "off"
        self.ring()
        self.states["person.mikkel"] = "not_home"
        self.ring(later=10)
        self.assertEqual(self.spoken(), ["The food is here.", "Mikkel's food is here."])
        self.assertEqual(self.app.run_in_calls, [])

    def test_a_replay_edge_never_claims_an_opened_door_and_never_unlocks(self):
        self.ring(old="unavailable")
        self.assertEqual(self.spoken(), ["The food is here."])
        self.assertEqual(self.app.run_in_calls, [])

    def test_the_back_door_says_it_opened_the_back_door(self):
        self.ring("binary_sensor.back")
        self.assertEqual(self.spoken(), ["The food is here. I opened the back door."])

    def test_groceries_and_parcels_use_their_own_words(self):
        for step, (kind, here) in enumerate((("groceries", "The groceries are here."), ("parcel", "A parcel is probably here."))):
            with self.subTest(kind=kind):
                self.states[self.KIND] = kind
                self.states["input_boolean.auto_open"] = "on"
                self.ring(later=20 * step)
                self.states["input_boolean.auto_open"] = "off"
                self.ring(later=20 * step + 10)
                self.assertEqual(self.spoken()[-2:], [f"{here} I opened the front door.", here])

    def test_no_courier_due_keeps_todays_words(self):
        cases = {"no kind": None, "an unknown kind": "mystery", "a malformed kind": ["food"], "an empty kind": ""}
        for step, (name, kind) in enumerate(cases.items()):
            with self.subTest(name):
                self.states[self.KIND] = kind
                self.states["input_boolean.auto_open"] = "on"
                self.ring(later=20 * step)
                self.states["input_boolean.auto_open"] = "off"
                self.ring(later=20 * step + 10)
                self.assertEqual(self.spoken()[-2:], ["Someone is at the front door and I opened the front door",
                                                      "Someone is at the front door"])

    def test_a_sensor_that_cannot_be_read_keeps_todays_words_and_the_unlock(self):
        def broken(entity, attribute=None):
            if entity == "sensor.home_delivery":
                raise RuntimeError("sensor read failed")
            return self.states.get(entity)
        self.app.get_state = broken
        self.ring()
        self.assertEqual(self.spoken(), ["Someone is at the front door and I opened the front door"])
        self.assertEqual(len(self.app.run_in_calls), self.app.unlock_repeat_count)

    def test_an_owner_who_cannot_be_read_is_not_called_away(self):
        for step, owner in enumerate((None, "unknown", "unavailable")):
            with self.subTest(owner=owner):
                self.states["person.mikkel"] = owner
                self.ring(later=10 * step)
                self.assertEqual(self.spoken()[-1], "The food is here. I opened the front door.")

    def test_the_unlock_is_scheduled_exactly_as_without_a_courier(self):
        self.ring()
        with_courier = [delay for delay, _ in self.app.run_in_calls]
        self.states[self.KIND] = None
        self.app.run_in_calls.clear()
        self.ring(later=60)
        self.assertEqual(len(with_courier), self.app.unlock_repeat_count)
        self.assertEqual(with_courier, [delay for delay, _ in self.app.run_in_calls])

    def test_an_apartment_ding_soon_after_a_matched_street_ring_says_the_courier_is_at_the_door(self):
        for step, (kind, words) in enumerate((("food", "The food is at the door."),
                                              ("groceries", "The groceries are at the door."),
                                              ("parcel", "The parcel is at the door."))):
            with self.subTest(kind=kind):
                self.states[self.KIND] = kind
                self.ring(later=1000 * step)
                self.states[self.KIND] = None
                self.ring("binary_sensor.apartment", later=1000 * step + 90)
                self.assertEqual(self.spoken()[-1], words)

    def test_the_apartment_window_is_ten_minutes(self):
        for step, (later, words) in enumerate(((600, "The food is at the door."),
                                               (601, "Someone is at the apartment door"))):
            with self.subTest(later=later):
                self.app._street_courier = None
                self.ring(later=1000 * step)
                self.ring("binary_sensor.apartment", later=1000 * step + later)
                self.assertEqual(self.spoken()[-1], words)

    def test_an_apartment_ding_with_no_matched_street_ring_keeps_todays_words(self):
        self.ring("binary_sensor.apartment")
        self.states[self.KIND] = None
        self.ring(later=30)
        self.ring("binary_sensor.apartment", later=60)
        self.assertEqual(self.spoken(), ["Someone is at the apartment door",
                                         "Someone is at the front door and I opened the front door",
                                         "Someone is at the apartment door"])

    def test_the_apartment_ding_is_not_a_street_ring(self):
        self.ring("binary_sensor.apartment")
        self.states[self.KIND] = None
        self.ring("binary_sensor.apartment", later=30)
        self.assertEqual(self.spoken(), ["Someone is at the apartment door"] * 2)

    def test_a_matched_street_ring_is_remembered_with_its_kind_and_time(self):
        self.states[self.KIND] = "parcel"
        self.ring()
        self.assertEqual(self.app._street_courier, ("parcel", NOW))
        self.ring(later=30)
        self.assertEqual(self.app._street_courier, ("parcel", NOW + timedelta(seconds=30)))

    def test_the_words_come_from_a_pure_function(self):
        self.assertEqual(intercom.courier_message("food", False, "I opened the front door"),
                         "The food is here. I opened the front door.")
        self.assertEqual(intercom.courier_message("food", True, None), "Mikkel's food is here.")
        self.assertEqual(intercom.courier_message("groceries", True, None), "Mikkel's groceries are here.")
        self.assertEqual(intercom.courier_message("parcel", True, None), "A parcel for Mikkel is probably here.")
        self.assertEqual(intercom.courier_message("parcel", True, "I opened the back door"),
                         "A parcel for Mikkel is probably here. I opened the back door.")
        self.assertEqual(intercom.courier_message("groceries", False, None), "The groceries are here.")
        self.assertEqual(intercom.courier_message("parcel", False, None), "A parcel is probably here.")


if __name__ == "__main__":
    unittest.main()
