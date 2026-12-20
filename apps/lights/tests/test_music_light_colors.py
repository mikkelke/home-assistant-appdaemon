"""Unit tests for MusicLightColors: album-art colour for living-room and island lights, AL keeps brightness."""

from __future__ import annotations

import io
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call

_LIGHTS_DIR = Path(__file__).resolve().parents[1]
if str(_LIGHTS_DIR) not in sys.path:
    sys.path.insert(0, str(_LIGHTS_DIR))

if "appdaemon.plugins.hass.hassapi" not in sys.modules:
    ad = types.ModuleType("appdaemon")
    plugins = types.ModuleType("appdaemon.plugins")
    hassmod = types.ModuleType("appdaemon.plugins.hass")
    hassapi = types.ModuleType("appdaemon.plugins.hass.hassapi")
    hassapi.Hass = object
    sys.modules["appdaemon"] = ad
    sys.modules["appdaemon.plugins"] = plugins
    sys.modules["appdaemon.plugins.hass"] = hassmod
    sys.modules["appdaemon.plugins.hass.hassapi"] = hassapi

import music_light_colors as mlc  # noqa: E402

try:
    from PIL import Image  # noqa: E402
except ImportError:  # the box installs Pillow from apps/lights/requirements.txt
    Image = None

LIVING_SPEAKER = "media_player.living_room"
KITCHEN_SPEAKER = "media_player.kitchen"
CORNER = "light.living_room_corner_light"
WINDOW = "light.living_room_window_light"
WALL = "light.living_room_wall_lights"
ISLAND = "light.island_lights"
HELPER = "input_boolean.music_light_colors"
FIRE = "sensor.fire_safety"


def _cfg(light, al_main, suffix):
    return {
        "light": light,
        "al_main": f"switch.adaptive_lighting_{al_main}",
        "al_adapt_color": f"switch.adaptive_lighting_adapt_color_{suffix}",
        "al_sleep_mode": f"switch.adaptive_lighting_sleep_mode_{suffix}",
    }


ARGS = {
    "enabled_entity": HELPER,
    "fire_safety_entity": FIRE,
    "fire_safety_active_states": ["pre_alarm", "alarm", "hushed"],
    "release_after_s": 60,
    "recheck_delay_s": 2,
    "manual_check_delay_s": 3,
    "transition_s": 2,
    "zones": {
        "living": {
            "speaker": LIVING_SPEAKER,
            "lights": [
                _cfg(CORNER, "living_room_corner_light", "living_room_corner_light"),
                _cfg(WINDOW, "living_room_window_light", "living_room_window_light"),
                _cfg(WALL, "living_room_wall_lights", "living_room_wall_lights"),
            ],
        },
        "kitchen": {
            "speaker": KITCHEN_SPEAKER,
            "lights": [_cfg(ISLAND, "island_lights", "island_lights")],
        },
    },
}


def adapt(light):
    return "switch.adaptive_lighting_adapt_color_" + light.split("light.", 1)[1]


def main(light):
    name = light.split("light.", 1)[1]
    return "switch.adaptive_lighting_" + name


def sleep(light):
    return "switch.adaptive_lighting_sleep_mode_" + light.split("light.", 1)[1]


class FakeApp(mlc.MusicLightColors):
    """Real app logic over a fake AppDaemon: state dict, manual clock and timers."""

    def __init__(self, states, palette_for=None):
        self.args = ARGS
        self.states = dict(states)
        self.now = 0.0
        self.timers = []
        self._next = 0
        self.turn_on = MagicMock()
        self.turn_off = MagicMock()
        self.call_service = MagicMock()
        self.log = MagicMock()
        self.listeners = []
        self.fetched = []
        self.images = palette_for or {}

    def listen_state(self, cb, entity, **kw):
        self.listeners.append((cb, entity, kw))

    def get_state(self, entity, attribute=None):
        return self.states.get((entity, attribute) if attribute else entity)

    def run_in(self, cb, delay, **kw):
        self._next += 1
        self.timers.append((self.now + delay, self._next, cb, kw))
        return self._next

    def cancel_timer(self, handle):
        self.timers = [t for t in self.timers if t[1] != handle]

    def advance(self, seconds):
        end = self.now + seconds
        while True:
            due = sorted(t for t in self.timers if t[0] <= end)
            if not due:
                break
            t = due[0]
            self.timers.remove(t)
            self.now = max(self.now, t[0])
            t[2](t[3])
        self.now = end

    def _fetch_image(self, url):
        self.fetched.append(url)
        return self.images[url]

    def set(self, entity, value, attribute=None):
        old = self.states.get((entity, attribute) if attribute else entity)
        self.states[(entity, attribute) if attribute else entity] = value
        for cb, ent, kw in list(self.listeners):
            if ent != entity or kw.get("attribute") != attribute:
                continue
            if "new" in kw and kw["new"] != value:
                continue
            extra = {k: v for k, v in kw.items() if k not in ("attribute", "new")}
            cb(entity, attribute, old, value, extra)

    def play(self, speaker, pic, title="Song", ctype="music"):
        self.states[(speaker, "media_content_type")] = ctype
        self.states[(speaker, "media_title")] = title
        self.states[(speaker, "entity_picture")] = pic
        self.set(speaker, "playing")


def base_states():
    s = {}
    for light in (CORNER, WINDOW, WALL, ISLAND):
        s[light] = "on"
        s[main(light)] = "on"
        s[adapt(light)] = "on"
        s[sleep(light)] = "off"
        s[(main(light), "manual_control")] = []
        s[(main(light), "manual_control_color")] = []
        s[(main(light), "manual_control_brightness")] = []
    s[LIVING_SPEAKER] = "idle"
    s[KITCHEN_SPEAKER] = "idle"
    s[HELPER] = "on"
    s[FIRE] = "clear"
    return s


PALETTE = [[0, 90], [120, 80], [240, 70]]
URL = "https://i.scdn.co/image/a"


def make(states=None, images=None):
    st = base_states()
    st.update(states or {})
    app = FakeApp(st, {URL: "a"} if images is None else images)
    app.initialize()
    mlc.extract_palette = lambda data, *a, **k: [list(c) for c in PALETTE] if data != "grey" else []
    return app


def start_living(app, pic=URL):
    app.play(LIVING_SPEAKER, pic)
    app.advance(0)


def colour_calls(app, light=None):
    return [
        c for c in app.turn_on.call_args_list
        if "hs_color" in c.kwargs and (light is None or c.args[0] == light)
    ]


class Activation(unittest.TestCase):
    def setUp(self):
        self._orig = mlc.extract_palette

    def tearDown(self):
        mlc.extract_palette = self._orig

    def test_playing_music_colours_lights_without_brightness_or_power(self):
        app = make()
        start_living(app)
        calls = colour_calls(app)
        self.assertEqual([c.args[0] for c in calls], [CORNER, WINDOW, WALL])
        self.assertEqual([c.kwargs["hs_color"] for c in calls], PALETTE)
        for c in app.turn_on.call_args_list:
            self.assertEqual(set(c.kwargs) - {"hs_color", "transition"}, set())
        self.assertIn(call(adapt(CORNER)), app.turn_off.call_args_list)
        app.turn_off.assert_has_calls([call(adapt(CORNER)), call(adapt(WINDOW)), call(adapt(WALL))])
        for c in app.turn_off.call_args_list:
            self.assertIn("adapt_color", c.args[0])
        self.assertEqual(app.turn_off.call_count, 3)

    def test_kitchen_island_gets_first_colour_and_zones_are_independent(self):
        app = make()
        app.play(KITCHEN_SPEAKER, URL)
        app.advance(0)
        self.assertEqual([c.args[0] for c in colour_calls(app)], [ISLAND])
        self.assertEqual(colour_calls(app)[0].kwargs["hs_color"], PALETTE[0])

    def test_fewer_colours_than_lights_cycle(self):
        mlc_palette = [[10, 90], [200, 90]]
        app = make()
        mlc.extract_palette = lambda *a, **k: [list(c) for c in mlc_palette]
        start_living(app)
        self.assertEqual(
            [c.kwargs["hs_color"] for c in colour_calls(app)], [[10, 90], [200, 90], [10, 90]]
        )

    def test_rotation_steps_colours_through_palette_and_stops_on_release(self):
        app = make()
        app.args = dict(ARGS, rotate_every_s=12, rotate_transition_s=5)
        app.initialize()
        start_living(app)
        app.turn_on.reset_mock()
        app.advance(12)
        calls = colour_calls(app)
        self.assertEqual([c.kwargs["hs_color"] for c in calls], [PALETTE[1], PALETTE[2], PALETTE[0]])
        self.assertTrue(all(c.kwargs["transition"] == 5 for c in calls))
        app.set(HELPER, "off")
        app.turn_on.reset_mock()
        app.advance(60)
        self.assertEqual(colour_calls(app), [])

    def _bright_tempo_app(self, bpm=None, energy=None):
        args = dict(ARGS, brightness_pct=100, beats_per_step=16, step_min_s=5, step_max_s=16,
                    energy_beats_per_step=[[0.8, 2], [0.65, 4], [0.5, 8]],
                    default_bpm=110, tempo_url="https://tempo")
        args["zones"] = {
            name: dict(z, lights=[dict(c, al_adapt_brightness=c["al_adapt_color"].replace("adapt_color", "adapt_brightness"))
                                  for c in z["lights"]])
            for name, z in ARGS["zones"].items()
        }
        app = make()
        app.args = args
        for light in (CORNER, WINDOW, WALL, ISLAND):
            app.states[adapt(light).replace("adapt_color", "adapt_brightness")] = "on"
        app._lookup_features = lambda track: (bpm, energy)
        app.states[(LIVING_SPEAKER, "media_content_id")] = "spotify:track:abc"
        app.listeners = []
        app.initialize()
        return app

    def test_take_sets_high_brightness_once_and_release_gives_it_back(self):
        app = self._bright_tempo_app()
        start_living(app)
        first = colour_calls(app, CORNER)[0]
        self.assertEqual(first.kwargs["brightness_pct"], 100)
        ab = adapt(CORNER).replace("adapt_color", "adapt_brightness")
        self.assertIn(call(ab), app.turn_off.call_args_list)
        app.states[ab] = "off"
        app.turn_on.reset_mock()
        app.advance(20)
        self.assertTrue(all("brightness_pct" not in c.kwargs for c in colour_calls(app)))
        app.set(HELPER, "off")
        self.assertIn(call(ab), app.turn_on.call_args_list)

    def test_person_set_brightness_is_kept(self):
        app = self._bright_tempo_app()
        app.states[(main(CORNER), "manual_control_brightness")] = [CORNER]
        start_living(app)
        self.assertNotIn("brightness_pct", colour_calls(app, CORNER)[0].kwargs)
        self.assertEqual(colour_calls(app, WINDOW)[0].kwargs["brightness_pct"], 100)

    def test_step_follows_tempo_and_is_clamped(self):
        fast = self._bright_tempo_app(bpm=192)
        start_living(fast)
        self.assertAlmostEqual(fast._step_s("living"), 5.0)
        slow = self._bright_tempo_app(bpm=60)
        start_living(slow)
        self.assertAlmostEqual(slow._step_s("living"), 16.0)
        mid = self._bright_tempo_app(bpm=None)
        start_living(mid)
        self.assertAlmostEqual(mid._step_s("living"), 16 * 60 / 110)
        mid.turn_on.reset_mock()
        mid.advance(9)
        calls = colour_calls(mid)
        self.assertEqual(len(calls), 3)
        self.assertAlmostEqual(calls[0].kwargs["transition"], round(16 * 60 / 110 * 0.8, 1))

    def test_energy_makes_steps_wilder(self):
        calm = self._bright_tempo_app(bpm=120, energy=0.3)
        start_living(calm)
        self.assertAlmostEqual(calm._step_s("living"), 8.0)
        party = self._bright_tempo_app(bpm=120, energy=0.9)
        party._step_min_s = 1
        start_living(party)
        self.assertAlmostEqual(party._step_s("living"), 1.0)

    def test_energetic_track_cuts_hard(self):
        app = self._bright_tempo_app(bpm=120, energy=0.9)
        app._hard_cut_energy = 0.8
        start_living(app)
        app.turn_on.reset_mock()
        app.advance(5)
        self.assertTrue(all(c.kwargs["transition"] == 0 for c in colour_calls(app)))

    def test_spotify_track_id_from_spotify_and_music_assistant(self):
        rx = mlc._SPOTIFY_TRACK
        self.assertEqual(rx.search("spotify:track:6Xe9wT5xeZETPwtaP2ynUz").group(1), "6Xe9wT5xeZETPwtaP2ynUz")
        self.assertEqual(rx.search("spotify--bf5aZpFh://track/6Xe9wT5xeZETPwtaP2ynUz").group(1), "6Xe9wT5xeZETPwtaP2ynUz")
        self.assertIsNone(rx.search("spotify:playlist:6Xe9wT5xeZETPwtaP2ynUz"))

    def test_helper_switches_itself_off_after_the_session(self):
        app = make()
        app.args = dict(ARGS, auto_off_after_session=True)
        app.listeners = []
        app.initialize()
        app.turn_off.reset_mock()
        start_living(app)
        app.play(KITCHEN_SPEAKER, URL)
        app.advance(0)
        app.set(LIVING_SPEAKER, "paused")
        app.advance(61)
        self.assertNotIn(call(HELPER), app.turn_off.call_args_list)
        app.set(KITCHEN_SPEAKER, "idle")
        app.advance(61)
        self.assertIn(call(HELPER), app.turn_off.call_args_list)

    def test_tv_audio_does_not_trigger(self):
        app = make()
        app.play(LIVING_SPEAKER, URL, ctype="tvshow")
        app.advance(0)
        self.assertEqual(app.fetched, [])
        app.turn_on.assert_not_called()

    def test_no_picture_does_not_trigger(self):
        app = make()
        app.play(LIVING_SPEAKER, None)
        app.advance(0)
        self.assertEqual(app.fetched, [])

    def test_helper_off_blocks_and_missing_helper_counts_as_on(self):
        app = make({HELPER: "off"})
        start_living(app)
        app.turn_on.assert_not_called()
        app2 = make()
        del app2.states[HELPER]
        start_living(app2)
        self.assertEqual(len(colour_calls(app2)), 3)

    def test_track_change_recolours(self):
        app = make(images={URL: "a", URL + "2": "b"})
        start_living(app)
        app.turn_on.reset_mock()
        app.turn_off.reset_mock()
        app.set(LIVING_SPEAKER, URL + "2", attribute="entity_picture")
        app.advance(0)
        self.assertEqual(app.fetched, [URL, URL + "2"])
        self.assertEqual(len(colour_calls(app)), 3)
        app.turn_off.assert_not_called()

    def test_same_picture_is_not_fetched_twice(self):
        app = make()
        start_living(app)
        app.set(LIVING_SPEAKER, "Other", attribute="media_title")
        app.advance(0)
        self.assertEqual(app.fetched, [URL])

    def test_palette_cached_per_url(self):
        app = make(images={URL: "a", URL + "2": "b"})
        start_living(app)
        app.set(LIVING_SPEAKER, URL + "2", attribute="entity_picture")
        app.advance(0)
        app.set(LIVING_SPEAKER, URL, attribute="entity_picture")
        app.advance(0)
        self.assertEqual(app.fetched, [URL, URL + "2"])

    def test_download_failure_leaves_lights_alone(self):
        app = make(images={})
        start_living(app)
        app.turn_on.assert_not_called()
        app.turn_off.assert_not_called()

    def test_greyscale_art_leaves_al_alone(self):
        app = make(images={URL: "grey"})
        start_living(app)
        app.turn_on.assert_not_called()
        app.turn_off.assert_not_called()


class Eligibility(unittest.TestCase):
    def setUp(self):
        self._orig = mlc.extract_palette

    def tearDown(self):
        mlc.extract_palette = self._orig

    def test_off_light_untouched(self):
        app = make({WINDOW: "off"})
        start_living(app)
        self.assertEqual([c.args[0] for c in colour_calls(app)], [CORNER, WALL])
        self.assertNotIn(call(adapt(WINDOW)), app.turn_off.call_args_list)

    def test_main_al_off_skipped(self):
        app = make({main(CORNER): "off"})
        start_living(app)
        self.assertNotIn(CORNER, [c.args[0] for c in colour_calls(app)])

    def test_sleep_mode_skipped(self):
        app = make({sleep(WALL): "on"})
        start_living(app)
        self.assertNotIn(WALL, [c.args[0] for c in colour_calls(app)])

    def test_manual_colour_skipped(self):
        app = make({(main(CORNER), "manual_control_color"): [CORNER]})
        start_living(app)
        self.assertNotIn(CORNER, [c.args[0] for c in colour_calls(app)])
        self.assertNotIn(call(adapt(CORNER)), app.turn_off.call_args_list)

    def test_fire_safety_active_skips_and_hands_off(self):
        app = make({FIRE: "alarm"})
        start_living(app)
        app.turn_on.assert_not_called()
        app2 = make()
        start_living(app2)
        app2.turn_on.reset_mock()
        app2.set(FIRE, "alarm")
        self.assertEqual(
            [c.args[0] for c in app2.turn_on.call_args_list],
            [adapt(CORNER), adapt(WALL), adapt(WINDOW)],
        )
        app2.call_service.assert_not_called()

    def test_light_turning_on_mid_session_gets_colour(self):
        app = make({WINDOW: "off"})
        start_living(app)
        app.turn_on.reset_mock()
        app.set(WINDOW, "on")
        app.advance(1)
        app.turn_on.assert_not_called()
        app.advance(1.5)
        self.assertEqual([c.args[0] for c in colour_calls(app)], [WINDOW])
        self.assertEqual(colour_calls(app)[0].kwargs["hs_color"], PALETTE[1])

    def test_main_al_back_on_and_sleep_off_recheck(self):
        app = make({main(CORNER): "off", sleep(WALL): "on"})
        start_living(app)
        app.set(main(CORNER), "on")
        app.set(sleep(WALL), "off")
        app.advance(3)
        self.assertEqual(sorted(c.args[0] for c in colour_calls(app)), sorted([CORNER, WINDOW, WALL]))

    def test_taken_light_hands_off_when_main_al_off_or_sleep_on(self):
        app = make()
        start_living(app)
        app.turn_on.reset_mock()
        app.set(main(CORNER), "off")
        app.set(sleep(WINDOW), "on")
        self.assertEqual([c.args[0] for c in app.turn_on.call_args_list], [adapt(CORNER), adapt(WINDOW)])
        app.call_service.assert_not_called()


class Release(unittest.TestCase):
    def setUp(self):
        self._orig = mlc.extract_palette

    def tearDown(self):
        mlc.extract_palette = self._orig

    def assert_released(self, app, lights):
        for light in lights:
            self.assertIn(call(adapt(light)), app.turn_on.call_args_list)
            app.call_service.assert_any_call(
                "adaptive_lighting/set_manual_control",
                entity_id=main(light), lights=[light], manual_control=False,
            )
            app.call_service.assert_any_call(
                "adaptive_lighting/apply",
                entity_id=main(light), lights=[light], turn_on_lights=False,
            )

    def test_short_pause_keeps_lights(self):
        app = make()
        start_living(app)
        app.turn_on.reset_mock()
        app.set(LIVING_SPEAKER, "paused")
        app.advance(30)
        app.set(LIVING_SPEAKER, "playing")
        app.advance(60)
        app.turn_on.assert_not_called()
        app.call_service.assert_not_called()
        self.assertEqual(app.fetched, [URL])

    def test_release_after_61_seconds(self):
        app = make()
        start_living(app)
        app.turn_on.reset_mock()
        app.set(LIVING_SPEAKER, "paused")
        app.advance(59)
        app.call_service.assert_not_called()
        app.advance(2)
        self.assert_released(app, [CORNER, WINDOW, WALL])

    def test_release_only_taken_lights(self):
        app = make({WINDOW: "off", main(WALL): "off"})
        start_living(app)
        app.turn_on.reset_mock()
        app.set(LIVING_SPEAKER, "idle")
        app.advance(61)
        self.assert_released(app, [CORNER])
        called = [c.kwargs.get("entity_id") for c in app.call_service.call_args_list]
        self.assertNotIn(main(WALL), called)
        self.assertNotIn(main(WINDOW), called)

    def test_helper_off_releases_immediately(self):
        app = make()
        start_living(app)
        app.turn_on.reset_mock()
        app.set(HELPER, "off")
        self.assert_released(app, [CORNER, WINDOW, WALL])

    def test_light_with_other_owner_at_release_only_gets_adapt_color_back(self):
        app = make()
        start_living(app)
        app.states[sleep(CORNER)] = "on"
        app.set(HELPER, "off")
        self.assertIn(call(adapt(CORNER)), app.turn_on.call_args_list)
        called = [c.kwargs.get("entity_id") for c in app.call_service.call_args_list]
        self.assertNotIn(main(CORNER), called)

    def test_terminate_releases(self):
        app = make()
        start_living(app)
        app.turn_on.reset_mock()
        app.terminate()
        self.assert_released(app, [CORNER, WINDOW, WALL])

    def test_greyscale_after_coloured_track_releases(self):
        app = make(images={URL: "a", URL + "g": "grey"})
        start_living(app)
        app.turn_on.reset_mock()
        app.set(LIVING_SPEAKER, URL + "g", attribute="entity_picture")
        app.advance(0)
        self.assert_released(app, [CORNER, WINDOW, WALL])

    def test_brightness_mark_from_our_call_is_cleared_narrowly(self):
        app = make()
        start_living(app)
        app.states[(main(CORNER), "manual_control_brightness")] = [CORNER]
        app.advance(3)
        app.call_service.assert_called_once_with(
            "adaptive_lighting/set_manual_control",
            entity_id=main(CORNER), lights=[CORNER], manual_control=False,
        )

    def test_person_brightness_mark_is_left(self):
        app = make({(main(CORNER), "manual_control_brightness"): [CORNER]})
        start_living(app)
        app.advance(3)
        app.call_service.assert_not_called()


class Recovery(unittest.TestCase):
    def setUp(self):
        self._orig = mlc.extract_palette

    def tearDown(self):
        mlc.extract_palette = self._orig

    def test_adapt_color_left_off_while_idle_is_released(self):
        app = make({adapt(CORNER): "off", adapt(ISLAND): "off"})
        self.assertIn(call(adapt(CORNER)), app.turn_on.call_args_list)
        self.assertIn(call(adapt(ISLAND)), app.turn_on.call_args_list)
        app.call_service.assert_any_call(
            "adaptive_lighting/apply", entity_id=main(CORNER), lights=[CORNER], turn_on_lights=False
        )
        self.assertNotIn(call(adapt(WINDOW)), app.turn_on.call_args_list)

    def test_adapt_color_left_off_while_playing_is_adopted_and_coloured(self):
        st = base_states()
        st[adapt(CORNER)] = "off"
        st[LIVING_SPEAKER] = "playing"
        st[(LIVING_SPEAKER, "media_content_type")] = "music"
        st[(LIVING_SPEAKER, "entity_picture")] = URL
        app = FakeApp(st, {URL: "a"})
        app.initialize()
        mlc.extract_palette = lambda *a, **k: [list(c) for c in PALETTE]
        app.advance(0)
        self.assertEqual(len(colour_calls(app)), 3)
        app.turn_off.assert_has_calls([call(adapt(WINDOW)), call(adapt(WALL))])
        self.assertNotIn(call(adapt(CORNER)), app.turn_off.call_args_list)


@unittest.skipIf(Image is None, "Pillow not installed")
class PaletteExtraction(unittest.TestCase):
    @staticmethod
    def png(img):
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()

    def test_picks_dominant_colours_with_hue_gap_and_saturation_floor(self):
        img = Image.new("RGB", (100, 100), (200, 20, 20))
        for x in range(100):
            for y in range(100):
                if x >= 60:
                    img.putpixel((x, y), (20, 40, 210))
                if y >= 85:
                    img.putpixel((x, y), (10, 10, 10))
                if x < 15 and y < 15:
                    img.putpixel((x, y), (250, 250, 250))
        palette = mlc.extract_palette(self.png(img))
        self.assertGreaterEqual(len(palette), 2)
        self.assertTrue(palette[0][0] in range(0, 5) or palette[0][0] > 355)
        self.assertTrue(225 <= palette[1][0] <= 240)
        for _h, s in palette:
            self.assertGreaterEqual(s, 60)

    def test_muted_warm_cover_is_spread_into_distinct_vivid_colours(self):
        img = Image.new("RGB", (100, 100), (209, 186, 156))
        for x in range(50, 100):
            for y in range(100):
                img.putpixel((x, y), (91, 70, 61))
        palette = mlc.extract_palette(self.png(img))
        self.assertEqual(len(palette), 4)
        self.assertTrue(10 <= palette[0][0] <= 40)
        hues = [h for h, _s in palette]
        for i, a in enumerate(hues):
            for b in hues[i + 1:]:
                self.assertGreaterEqual(min(abs(a - b), 360 - abs(a - b)), 30)
        self.assertTrue(all(s == 100 for _h, s in palette))

    def test_greyscale_cover_gives_nothing(self):
        img = Image.new("RGB", (100, 100), (128, 128, 128))
        for x in range(50):
            for y in range(100):
                img.putpixel((x, y), (30, 30, 30))
        self.assertEqual(mlc.extract_palette(self.png(img)), [])

    def test_at_most_four_colours(self):
        img = Image.new("RGB", (120, 20))
        cols = [(220, 20, 20), (220, 220, 20), (20, 220, 20), (20, 220, 220), (20, 20, 220), (220, 20, 220)]
        for i, c in enumerate(cols):
            for x in range(i * 20, i * 20 + 20):
                for y in range(20):
                    img.putpixel((x, y), c)
        self.assertEqual(len(mlc.extract_palette(self.png(img))), 4)


if __name__ == "__main__":
    unittest.main()
