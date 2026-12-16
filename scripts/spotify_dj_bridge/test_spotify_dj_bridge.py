import unittest
from unittest import mock

import spotify_dj_bridge as b


def el(label="", hint=None, rid=None, x=0, y=0, w=100, h=40):
    return {"label": label, "value": None, "hint": hint, "id": rid, "bounds": {"x": x, "y": y, "w": w, "h": h}}


def snap(*elements):
    return b.parse_snapshot({"header": {"device": {"screen": {"w": 354.3, "h": 792.0}}}, "elements": list(elements)})


PLAYER_ON_KITCHEN = snap(el("Connect to a device. Opens the devices menu", "Kitchen + 3 • Lossless", x=10, y=672),
                         el("Pause", rid="com.spotify.music:id/play_pause_button", x=150, y=580))
PLAYER_ON_PHONE = snap(el("Connect to a device. Opens the devices menu", None, x=10, y=672),
                       el("Play", rid="com.spotify.music:id/play_pause_button", x=150, y=580))


def sheet(active, rows):
    els = [el("Close", rid="com.spotify.music:id/bottom_sheet_grapple", y=247)]
    y = 300
    if active:
        els.append(el(active, y=y))
        y += 140
    els.append(el("This phone", y=y))
    for name in rows:
        y += 56
        els.append(el(name, y=y))
    return snap(*els)


class Parse(unittest.TestCase):
    def test_zero_size_and_offscreen_elements_dropped(self):
        self.assertEqual(snap(el("Hidden", w=0), el("Below", y=900), el("Shown", x=0, y=0)), [("Shown", "", "", 50, 20)])

    def test_find_device_matches_group_label(self):
        nodes = sheet("Kitchen + 3", ["Bathroom"])
        self.assertIsNotNone(b.find_device(nodes, "kitchen"))
        self.assertIsNone(b.find_device(nodes, "Kitch"))

    def test_connect_target(self):
        self.assertEqual(b.connect_target(PLAYER_ON_KITCHEN), "Kitchen + 3")
        self.assertEqual(b.connect_target(PLAYER_ON_PHONE), "")


class StartDJ(unittest.TestCase):
    def setUp(self):
        self.phone = mock.MagicMock()
        patch = mock.patch.object(b, "ensure_playing")
        self.ensure = patch.start()
        self.addCleanup(patch.stop)
        sleep = mock.patch.object(b.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def test_already_on_device_skips_sheet(self):
        self.phone.wait_for.return_value = PLAYER_ON_KITCHEN
        steps = b.start_dj(self.phone, "Kitchen")
        self.phone.tap.assert_not_called()
        self.ensure.assert_called_once()
        self.assertEqual([s[0] for s in steps], ["intent", "player", "playing"])

    def test_active_device_header_is_not_tapped(self):
        self.phone.wait_for.return_value = PLAYER_ON_PHONE
        self.phone.wait_settled.return_value = sheet("Bathroom + 1", ["Bedroom"])
        b.start_dj(self.phone, "Bathroom")
        self.assertEqual(self.phone.tap.call_count, 1)  # the Connect entry only

    def test_listed_device_is_tapped(self):
        nodes = sheet(None, ["Bathroom", "Bedroom"])
        self.phone.wait_for.return_value = PLAYER_ON_PHONE
        self.phone.wait_settled.return_value = nodes
        b.start_dj(self.phone, "Bedroom")
        self.assertEqual(self.phone.tap.call_args_list[-1], mock.call(b.find_device(nodes, "Bedroom")))
        self.phone.shell.assert_any_call("input", "keyevent", "KEYCODE_WAKEUP")
        self.assertNotIn(mock.call("input", "keyevent", "KEYCODE_BACK"), self.phone.shell.call_args_list)
        self.ensure.assert_called_once_with(self.phone, "Bedroom")

    def test_missing_device_raises(self):
        nodes = sheet(None, ["Bathroom"])
        self.phone.wait_for.return_value = PLAYER_ON_PHONE
        self.phone.wait_settled.return_value = nodes
        with self.assertRaisesRegex(RuntimeError, "Kitchen is not in"):
            b.start_dj(self.phone, "Kitchen")
        self.phone.shell.assert_any_call("input", "keyevent", "KEYCODE_BACK")

    def test_swallowed_entry_tap_is_repeated(self):
        nodes = sheet(None, ["Bathroom"])
        self.phone.wait_for.return_value = PLAYER_ON_PHONE
        self.phone.wait_settled.side_effect = [None, nodes]
        self.phone.nodes.return_value = PLAYER_ON_PHONE
        b.start_dj(self.phone, "Bathroom")
        entry = b.find(PLAYER_ON_PHONE, prefix=b.CONNECT_LABEL)
        self.assertEqual(self.phone.tap.call_args_list[:2], [mock.call(entry), mock.call(entry)])
        self.assertEqual(self.phone.tap.call_args_list[-1], mock.call(b.find_device(nodes, "Bathroom")))

    def test_sheet_that_never_opens_raises(self):
        self.phone.wait_for.return_value = PLAYER_ON_PHONE
        self.phone.wait_settled.return_value = None
        self.phone.nodes.return_value = PLAYER_ON_PHONE
        with self.assertRaisesRegex(RuntimeError, "Connect sheet did not open"):
            b.start_dj(self.phone, "Bathroom")
        self.assertEqual(self.phone.tap.call_count, 3)


class Settle(unittest.TestCase):
    def test_waits_until_sheet_stops_moving(self):
        phone = b.Phone("x")
        moving = [sheet(None, ["Bathroom"]), sheet("Bedroom", ["Bathroom"]), sheet("Bedroom", ["Bathroom"])]
        with mock.patch.object(b.Phone, "nodes", side_effect=moving), mock.patch.object(b.time, "sleep"):
            nodes = phone.wait_settled(5, text="This phone")
        self.assertIs(nodes, moving[2])


PLAYER_ON_BATHROOM = snap(el("Connect to a device. Opens the devices menu", "Bathroom", x=10, y=672),
                          el("Play", rid="com.spotify.music:id/play_pause_button", x=150, y=580))


class EnsurePlaying(unittest.TestCase):
    def test_waits_for_sheet_to_close_and_device_to_show(self):
        phone = mock.MagicMock()
        phone.nodes.side_effect = [sheet(None, []), snap(), PLAYER_ON_PHONE, PLAYER_ON_BATHROOM]
        with mock.patch.object(b.time, "sleep"):
            b.ensure_playing(phone, "Bathroom")
        phone.shell.assert_not_called()
        phone.tap.assert_called_once_with((200, 600))

    def test_already_playing_is_left_alone(self):
        phone = mock.MagicMock()
        phone.nodes.return_value = PLAYER_ON_KITCHEN
        b.ensure_playing(phone, "Kitchen")
        phone.tap.assert_not_called()

    def test_wrong_named_device_is_reported(self):
        phone = mock.MagicMock()
        phone.nodes.return_value = snap(el("Connect to a device. Opens the devices menu", "Bedroom", x=10, y=672),
                                        el("Play", rid="com.spotify.music:id/play_pause_button", x=150, y=580))
        clock = iter(range(0, 100, 3))
        with mock.patch.object(b.time, "sleep"), mock.patch.object(b.time, "monotonic", side_effect=lambda: next(clock)):
            with self.assertRaisesRegex(RuntimeError, "on Bedroom, not Bathroom"):
                b.ensure_playing(phone, "Bathroom")
        phone.tap.assert_not_called()


if __name__ == "__main__":
    unittest.main()
