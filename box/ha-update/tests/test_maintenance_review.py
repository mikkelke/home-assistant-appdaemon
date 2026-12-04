import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "acer" / "review.py"
spec = importlib.util.spec_from_file_location("maintenance_review", path)
review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(review)


class MaintenanceReviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.status = Path(directory.name) / "status.json"
        status_patch = patch.object(review, "STATUS", self.status)
        status_patch.start()
        self.addCleanup(status_patch.stop)
        self.inventory = {
            "home_assistant": {"core": "2026.11.3"},
            "containers": [],
            "ubuntu": {},
            "maintenance": {"armed": None},
            "limitations": [],
            "errors": {},
        }

    def test_queue_status_change_reuses_review(self):
        with patch.object(review, "call", side_effect=[self.inventory, {}, self.inventory, {}]):
            with patch.object(review, "review", return_value={"summary": "Afventer", "checks": []}) as model:
                self.assertEqual(review.main(), 0)
                self.inventory["maintenance"]["armed"] = {"core": "2026.11.3"}
                self.assertEqual(review.main(), 0)
                model.assert_called_once()
        status = json.loads(self.status.read_text())
        self.assertEqual(status["inventory"]["maintenance"]["armed"], {"core": "2026.11.3"})

    def test_model_error_keeps_prior_result_and_reports_failure(self):
        previous = {"fingerprint": "old", "reviewed_at": "yesterday", "review": {"summary": "Afventer"}}
        self.status.write_text(json.dumps(previous))
        with patch.object(review, "call", side_effect=[self.inventory, {}]):
            with patch.object(review, "review", side_effect=ValueError("unexpected review format")):
                self.assertEqual(review.main(), 1)
        status = json.loads(self.status.read_text())
        self.assertEqual(status["phase"], "review")
        self.assertEqual(status["previous_review"]["review"], previous["review"])
        self.assertNotIn("review", status)
