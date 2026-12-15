"""Spotify DJ bridge: Connect-sheet parsing and the device-picking rules."""

import unittest
from unittest.mock import MagicMock, patch

import spotify_dj_bridge as b


def node(text="", desc="", rid="", bounds=(0, 0, 100, 100)):
    x1, y1, x2, y2 = bounds
    return f'<node index="0" text="{text}" resource-id="{rid}" content-desc="{desc}" bounds="[{x1},{y1}][{x2},{y2}]" />'


def sheet(active=None, rows=("Bathroom", "Bedroom")):
    parts = [node(rid="com.spotify.music:id/bottom_sheet_grapple", bounds=(500, 1000, 700, 1020))]
    if active:
        parts.append(node(text=active, bounds=(100, 1140, 900, 1180)))
    parts.append(node(text="This phone", bounds=(100, 1810, 900, 1860)))
    for i, name in enumerate(rows):
        parts.append(node(text=name, bounds=(100, 1900 + i * 100, 900, 1960 + i * 100)))
    parts.append(node(text="Offscreen", bounds=(0, 0, 0, 0)))
    return "<hierarchy>" + "".join(parts) + "</hierarchy>"


class Parse(unittest.TestCase):
    def test_offscreen_nodes_dropped(self):
        texts = [n[0] for n in b.parse_nodes(sheet())]
        self.assertIn("Bathroom", texts)
        self.assertNotIn("Offscreen", texts)

    def test_find_device_matches_group_label(self):
        nodes = b.parse_nodes(sheet(active="Kitchen + 3"))
        self.assertEqual(b.find_device(nodes, "Kitchen"), (500, 1160))
        self.assertIsNone(b.find_device(nodes, "Kitch"))
        self.assertEqual(b.find_device(nodes, "bathroom"), (500, 1930))


class StartDJ(unittest.TestCase):
    def phone(self, dumps):
        phone = MagicMock()
        phone.nodes.side_effect = [b.parse_nodes(d) for d in dumps]
        phone.wait_for.return_value = (263, 2415)
        return phone

    @patch.object(b, "ensure_playing")
    @patch.object(b.time, "sleep")
    def test_active_device_header_is_not_tapped(self, _sleep, ensure):
        phone = self.phone([sheet(active="Kitchen + 3")])
        b.start_dj(phone, "Kitchen")
        tapped = [c.args[0] for c in phone.tap.call_args_list]
        self.assertNotIn((500, 1160), tapped)
        ensure.assert_called_once()

    @patch.object(b, "ensure_playing")
    @patch.object(b.time, "sleep")
    def test_listed_device_is_tapped(self, _sleep, ensure):
        phone = self.phone([sheet(active="Kitchen + 3")])
        b.start_dj(phone, "Bathroom")
        self.assertIn((500, 1930), [c.args[0] for c in phone.tap.call_args_list])

    @patch.object(b, "ensure_playing")
    @patch.object(b.time, "sleep")
    def test_missing_device_raises(self, _sleep, ensure):
        phone = self.phone([sheet()] * 4)
        with self.assertRaises(RuntimeError):
            b.start_dj(phone, "Garage")
        ensure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
