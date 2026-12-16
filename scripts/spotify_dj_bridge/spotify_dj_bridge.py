"""Spotify DJ bridge: starts Spotify DJ on a house Sonos through the Spotify app on an Android phone.

Spotify's Web API does not list the house Sonos speakers, so the phone's Spotify app opens the DJ
playlist and picks the speaker in its Connect sheet. Runs on the Acer, which keeps an adb link to
the phone. POST /dj {"device": "<Connect name>"} answers 202 at once and works in the background;
GET /status gives the last run. One run at a time.
"""

import argparse
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DJ_URI = "spotify:playlist:37i9dQZF1EYkqdzj48dyYq"
SPOTIFY = "com.spotify.music"
CONNECT_LABEL = "connect to a device"
PHONEDRIVER = "/home/mke/.local/bin/phonedriver"


def parse_snapshot(snapshot):
    """[(label, value or hint, resource_id, x, y)] in points for the on-screen elements of a phonedriver snapshot."""
    screen = (((snapshot.get("header") or {}).get("device") or {}).get("screen")) or {}
    width, height = screen.get("w", 1e9), screen.get("h", 1e9)
    out = []
    for e in snapshot.get("elements") or []:
        b = e.get("bounds") or {}
        if not b.get("w") or not b.get("h"):
            continue
        x, y = round(b["x"] + b["w"] / 2), round(b["y"] + b["h"] / 2)
        if not (0 <= x < width and 0 <= y < height):
            continue
        out.append((e.get("label") or "", e.get("value") or e.get("hint") or "", e.get("id") or "", x, y))
    return out


def find(nodes, text=None, rid=None, prefix=None):
    for label, value, r, x, y in nodes:
        if text is not None and text.lower() in (label.lower(), value.lower()):
            return x, y
        if prefix is not None and label.lower().startswith(prefix):
            return x, y
        if rid is not None and r.endswith("/" + rid):
            return x, y
    return None


def connect_target(nodes):
    """Device the player's Connect button names, e.g. 'Kitchen + 3 • Lossless'; '' when none shows."""
    for label, value, _r, _x, _y in nodes:
        if label.lower().startswith(CONNECT_LABEL):
            return value.split(" • ")[0].strip()
    return ""


def is_device(label, device):
    label, name = label.lower(), device.lower()
    return label == name or label.startswith(name + " + ")


def find_device(nodes, device):
    """Connect sheet row for a device; the playing device heads the sheet as '<name> + <n>' when grouped."""
    for label, _v, _r, x, y in nodes:
        if is_device(label, device):
            return x, y
    return None


def play_button(nodes):
    for label, _v, r, x, y in nodes:
        if r.endswith("/play_pause_button"):
            return label, (x, y)
    return None


class Phone:
    """adb for intents and keys, phonedriver's on-device agent for reading and tapping the screen.

    uiautomator dump needs an idle screen and takes 11-12 s on Spotify's animated player.
    """

    def __init__(self, serial):
        self.serial = serial

    def shell(self, *args, timeout=15):
        res = subprocess.run(["adb", "-s", self.serial, "shell", *args], capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            raise RuntimeError(f"adb {' '.join(args)}: {res.stderr.strip() or res.returncode}")
        return res.stdout

    def driver(self, *args, timeout=10):
        cmd = [PHONEDRIVER, "--device", self.serial, "--session", "spotify-dj-bridge", "--share", "--json", "--no-settle", *args]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            raise RuntimeError(f"phonedriver {' '.join(args)}: {(res.stderr or res.stdout).strip() or res.returncode}")
        return res.stdout

    def nodes(self):
        return parse_snapshot(json.loads(self.driver("snapshot")))

    def tap(self, xy):
        self.driver("tap", f"{xy[0]},{xy[1]}")

    def wait_for(self, timeout, **query):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            nodes = self.nodes()
            if find(nodes, **query):
                return nodes
            time.sleep(0.15)
        return None

    def wait_settled(self, timeout, **query):
        """Wait until the queried element holds still: the Connect sheet slides up for ~0.5 s."""
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            nodes = self.nodes()
            at = find(nodes, **query)
            if at and at == last:
                return nodes
            last = at
            time.sleep(0.1)
        return None


def start_dj(phone, device, steps=None):
    steps = steps if steps is not None else []
    t0 = time.monotonic()

    def mark(name):
        steps.append((name, round(time.monotonic() - t0, 2)))

    phone.shell("input", "keyevent", "KEYCODE_WAKEUP")
    phone.shell("wm", "dismiss-keyguard")
    phone.shell("am", "start", "-a", "android.intent.action.VIEW", "-d", DJ_URI, SPOTIFY)
    mark("intent")
    nodes = phone.wait_for(20, prefix=CONNECT_LABEL)
    if not nodes:
        raise RuntimeError("Spotify player did not open")
    mark("player")
    if not is_device(connect_target(nodes), device):
        pick_device(phone, find(nodes, prefix=CONNECT_LABEL), device)
        mark("picked")
    ensure_playing(phone, device)
    mark("playing")
    return steps


def open_sheet(phone, entry):
    """A tap while the DJ player is still loading can be swallowed, so tap again if no sheet shows."""
    for _ in range(3):
        phone.tap(entry)
        nodes = phone.wait_settled(4, text="This phone")
        if nodes:
            return nodes
        nodes = phone.nodes()
        if find(nodes, text="This phone"):
            return phone.wait_settled(3, text="This phone") or nodes
        entry = find(nodes, prefix=CONNECT_LABEL) or entry
    raise RuntimeError("Connect sheet did not open")


def pick_device(phone, entry, device):
    """Tapping a row closes the Connect sheet by itself; a BACK during that close drops to the mini-player."""
    nodes = open_sheet(phone, entry)
    for _ in range(4):
        row, this_phone = find_device(nodes, device), find(nodes, text="This phone")
        if row and this_phone and row[1] < this_phone[1]:
            phone.shell("input", "keyevent", "KEYCODE_BACK")
            return
        if row:
            phone.tap(row)
            return
        phone.shell("input", "swipe", "620", "2300", "620", "1500", "400")
        nodes = phone.wait_settled(3, text="This phone") or phone.nodes()
    phone.shell("input", "keyevent", "KEYCODE_BACK")
    raise RuntimeError(f"{device} is not in Spotify's device list")


def ensure_playing(phone, device):
    """DJ loads paused; press play only once the full player names the device."""
    end = time.monotonic() + 10
    target = ""
    while time.monotonic() < end:
        nodes = phone.nodes()
        button, target = play_button(nodes), connect_target(nodes)
        if button and is_device(target, device):
            label, xy = button
            if label.lower() == "play":
                phone.tap(xy)
            return
        time.sleep(0.15)
    raise RuntimeError(f"Spotify is on {target or 'no named device'}, not {device}")


class Bridge:
    def __init__(self, phone):
        self.phone = phone
        self.lock = threading.Lock()
        self.last = {"state": "idle"}

    def submit(self, device):
        if not self.lock.acquire(blocking=False):
            return False
        self.last = {"state": "running", "device": device, "started": time.time()}
        threading.Thread(target=self._run, args=(device,), daemon=True).start()
        return True

    def _run(self, device):
        started = self.last["started"]
        try:
            steps = start_dj(self.phone, device)
            self.last = {"state": "done", "device": device, "started": started,
                         "seconds": round(time.time() - started, 1), "steps": steps}
        except Exception as err:  # noqa: BLE001 - every failure is reported through /status and the log
            self.last = {"state": "failed", "device": device, "started": started, "error": str(err)}
        finally:
            print(json.dumps(self.last), flush=True)
            self.lock.release()


def handler_for(bridge):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/status":
                self._send(200, bridge.last)
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/dj":
                self._send(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                device = str(json.loads(self.rfile.read(length) or b"{}").get("device") or "").strip()
            except (ValueError, AttributeError):
                device = ""
            if not device:
                self._send(400, {"error": "device missing"})
            elif bridge.submit(device):
                self._send(202, {"accepted": True, "device": device})
            else:
                self._send(409, {"error": "busy", "last": bridge.last})

        def log_message(self, fmt, *args):
            print(fmt % args, flush=True)

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="10.99.0.2")
    ap.add_argument("--port", type=int, default=10240)
    ap.add_argument("--serial", default="127.0.0.1:15559")
    args = ap.parse_args()
    ThreadingHTTPServer((args.host, args.port), handler_for(Bridge(Phone(args.serial)))).serve_forever()


if __name__ == "__main__":
    main()
