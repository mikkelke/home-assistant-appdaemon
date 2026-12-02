"""One real microphone request, two observable outcomes, durable retry and no device writes."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from test_assist_turn_log import FIXED_RUN, PIPELINE, SATELLITE, atl, event, llm_run

import assist_bathroom_check as audit


class BathroomCheck(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.now = datetime(2026, 12, 1, 16, 3, 12, tzinfo=timezone.utc)
        self.states = {"main": {"state": "on", "attributes": {"brightness": 255}},
                       "spot": {"state": "on", "attributes": {"brightness": 255}},
                       "al": {"state": "on", "attributes": {"manual_control": ["main", "spot"]}}, "adapt": "on"}
        self.start()

    def start(self):
        self.app = audit.AssistBathroomCheck.__new__(audit.AssistBathroomCheck)
        self.app.args = {"turn_log": self.directory / "turns", "receipts": self.directory / "state",
                         "satellite": SATELLITE, "lights": ["main", "spot"], "adaptive": "al",
                         "adaptive_brightness": "adapt"}
        self.app._now = lambda: self.now
        self.app.get_state = lambda entity, **kw: self.states[entity]
        self.app.get_history = Mock(return_value=[[{"entity_id": SATELLITE, "state": "listening",
                                                    "last_changed": self.now + timedelta(milliseconds=10)}]])
        self.app.call_service = Mock(return_value={"success": True, "ad_status": "OK"})
        self.app.log = self.app.run_every = self.app.cancel_timer = Mock()
        self.app.initialize()

    def add(self, text="Kan du sætte lyset på maks?", name=audit.LIGHT, args=None, payload=None, **extra):
        tools = [] if not name else [{"name": name, "args": {"brightness_pct": 100} if args is None else args,
                                      "result": {"at": self.now.isoformat(), "error": False, **(payload or {})}}]
        turn = {"timestamp": self.now.isoformat(), "heard": text, "run_id": "physical", "satellite": SATELLITE,
                "conversation_id": "conv", "stt_s": 1.0, "tool_calls": tools, **extra}
        atl.append_jsonl(self.app.log_file, [turn])
        self.app._poll({})

    def test_trace_projection_links_actual_script_return_to_tool_id(self):
        events = llm_run()
        calls = next(e["data"]["chat_log_delta"]["tool_calls"] for e in events
                     if "tool_calls" in e.get("data", {}).get("chat_log_delta", {}))
        calls[0]["tool_name"] = audit.RADIO
        delta = next(e["data"]["chat_log_delta"] for e in events
                     if e.get("data", {}).get("chat_log_delta", {}).get("role") == "tool_result")
        delta.update(tool_name=audit.RADIO, result={"error": False, "data": {"result": {
            "status": "playing", "tracks": [{"title": "Seed", "artist": "Artist", "uri": "uri", "unwanted": 5}],
            "room": "media_player.bathroom", "queue_items": 26, "unrelated": "BULKY"}}})
        call = atl.parse_turn(PIPELINE, FIXED_RUN, events)["tool_calls"][0]
        self.assertEqual(call["result"]["queue_items"], 26)
        self.assertEqual(call["result"]["track"]["title"], "Seed")
        self.assertNotIn("BULKY", str(call))
        delta["tool_call_id"] = "another"
        self.assertNotIn("result", atl.parse_turn(PIPELINE, FIXED_RUN, events)["tool_calls"][0])

    def test_no_synthetic_run_and_no_old_turns(self):
        self.add(satellite=None)
        self.add(stt_s=None)
        self.app.get_history.return_value = []
        self.add()
        self.assertEqual(self.app.data["checks"]["light"], {})

    def test_light_survives_restart_and_notifies_only_after_two_adapt_cycles(self):
        self.add()
        self.app.call_service.assert_not_called()
        self.start()
        self.now += timedelta(seconds=38)
        self.app._poll({})
        saved = json.loads(self.app.state_file.read_text())["checks"]["light"]
        self.assertIn("100 %", saved["verified"]["message"])
        self.assertNotIn("notify", saved)
        self.app.call_service.assert_called_once()
        self.assertEqual(self.app.call_service.call_args.args[0], "persistent_notification/create")
        self.start()
        self.app._poll({})
        self.app.call_service.assert_not_called()

    def test_failed_or_wrong_light_is_reported_once_and_remains_armed(self):
        for args in ({"brightness_pct": 65}, {"brightness_pct": 65}):
            self.add(args=args)
        self.app.call_service.assert_called_once()
        self.add()
        self.states["al"]["attributes"]["manual_control"] = ["main"]
        self.now += timedelta(seconds=40)
        self.app._poll({})
        self.assertNotIn("verified", self.app.data["checks"]["light"])
        self.assertIn("first_unconfirmed", self.app.data["checks"]["light"])

    def test_zero_and_generic_radio_are_not_checks(self):
        self.add(text="Set the lights to zero percent", args={"brightness_pct": 0})
        self.add("Play song radio for Levels", audit.RADIO, {"action": "play", "use_liked": False})
        self.assertEqual(self.app.data["checks"], {"radio": {}, "light": {}})

    def test_misroute_from_physical_request_is_visible(self):
        self.add("Can you set the bathroom lights to maximum?", None)
        self.add("Start Spotify radio from my saved song", None)
        self.assertEqual(self.app.call_service.call_count, 2)
        self.assertTrue(all("first_unconfirmed" in c for c in self.app.data["checks"].values()))

    def test_saved_song_choice_keeps_source_and_needs_final_queue_evidence(self):
        self.add("Start song radio from my latest saved song", audit.RADIO,
                 {"action": "search", "use_liked": True}, {"status": "matches", "liked_uris": ["spotify:track:seed"]})
        self.app.call_service.assert_not_called()
        self.start()
        self.add("That one", audit.RADIO, {"action": "play", "query": "spotify:track:seed"},
                 {"status": "playing", "room": "media_player.bathroom", "queue_items": 26,
                  "track": {"title": "Seed", "artist": "Artist", "uri": "spotify:track:seed"}})
        self.assertIn("26 numre", self.app.data["checks"]["radio"]["verified"]["message"])

    def test_failed_notification_retries_on_restart_without_rechecking_utterance(self):
        self.app.call_service.return_value = {"success": False}
        self.add("Spil sangradio fra min senest gemte sang", audit.RADIO, {"action": "play", "use_liked": True},
                 {"status": "unavailable", "reason": "unknown_speaker"})
        self.assertIn("notify", self.app.data["checks"]["radio"])
        self.start()
        self.app._poll({})
        self.app.get_history.assert_not_called()
        self.app.call_service.assert_called_once()
        self.assertNotIn("notify", self.app.data["checks"]["radio"])
