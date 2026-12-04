"""Verify icon generation without reaching the public catalog or rooftop."""

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "room_display_icons", Path(__file__).parents[1] / "room_display_icons.py"
)
icons = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(icons)


class IconGenerationTests(unittest.TestCase):
    def test_new_task_icon_changes_both_artifacts_and_invalid_icon_changes_neither(self):
        catalog = {
            "help-circle-outline": 0xF0625,
            "cup-water": 0xF01AB,
            "snowflake": 0xF0717,
            "water-off": 0xF058D,
        }
        with tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temporary)
            for relative_path in icons.DISPLAY_YAMLS:
                target = root / relative_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
            source = root / "apps/home_pulse"
            source.mkdir(parents=True)
            for name in ("house_upcoming.py", "bathroom_display.py", "bathroom_display.yaml"):
                (source / name).touch()
            (source / "upcoming_ice.py").write_text('ICON = "mdi:snowflake"\n', encoding="utf-8")
            tasks = source / "house_upcoming.yaml"
            tasks.write_text("once: [{icon: mdi:water-off}]\n", encoding="utf-8")
            args = ["--esphome-dir", str(root), "--appdaemon-dir", str(root)]

            with patch.object(icons, "mdi_catalog", return_value=catalog) as lookup:
                self.assertEqual(icons.main([*args, "--check"]), 1)
                self.assertEqual(icons.main(args), 0)
                lookup.reset_mock()
                self.assertEqual(icons.main([*args, "--check"]), 0)
                lookup.assert_not_called()
                files = [root / relative_path for relative_path in (icons.HEADER, icons.GLYPHS)]
                header, glyphs = original = [path.read_text(encoding="utf-8") for path in files]
                self.assertIn('{"mdi:snowflake", "\\U000F0717"}', header)
                self.assertIn('{"mdi:water-off", "\\U000F058D"}', header)
                self.assertIn('"\\U000F0717"', glyphs)
                self.assertIn('"\\U000F058D"', glyphs)

                tasks.write_text("once: [{icon: mdi:misspelled-icon}]\n", encoding="utf-8")
                with contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(icons.main(args), 2)
                self.assertIn("mdi:misspelled-icon", error.getvalue())
                self.assertEqual([path.read_text(encoding="utf-8") for path in files], original)
