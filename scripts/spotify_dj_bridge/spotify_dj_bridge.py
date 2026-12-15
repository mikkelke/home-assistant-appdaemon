"""Spotify DJ bridge: starts Spotify DJ on a house Sonos through the Spotify app on an Android phone.

Spotify's Web API does not list the house Sonos speakers, so the phone's Spotify app opens the DJ
playlist and picks the speaker in its Connect sheet. Runs on the Acer, which keeps an adb link to
the phone. POST /dj {"device": "<Connect name>"} answers 202 at once and works in the background;
GET /status gives the last run. One run at a time.
"""

import argparse
import json
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DJ_URI = "spotify:playlist:37i9dQZF1EYkqdzj48dyYq"
SPOTIFY = "com.spotify.music"
CONNECT_ID = "connect_entry_point"
NODE = re.compile(r"<node [^>]*>")
BOUNDS = re.compile(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"')


def parse_nodes(xml):
    """[(text, desc, resource_id, x, y)] for every on-screen node of a uiautomator dump."""
    out = []
    for raw in NODE.findall(xml):
        b = BOUNDS.search(raw)
        if not b:
            continue
        x1, y1, x2, y2 = map(int, b.groups())
        if x2 <= x1 or y2 <= y1:
            continue

        def attr(name):
            m = re.search(rf' {name}="([^"]*)"', raw)
            return m.group(1) if m else ""

        out.append((attr("text"), attr("content-desc"), attr("resource-id"), (x1 + x2) // 2, (y1 + y2) // 2))
    return out


def find(nodes, text=None, rid=None):
    for t, d, r, x, y in nodes:
        if text is not None and text.lower() in (t.lower(), d.lower()):
            return x, y
        if rid is not None and r.endswith("/" + rid):
            return x, y
    return None


def find_device(nodes, device):
    """Connect sheet row for a device; the playing device heads the sheet as '<name> + <n>' when grouped."""
    name = device.lower()
    for t, _d, _r, x, y in nodes:
        label = t.lower()
        if label == name or label.startswith(name + " + "):
            return x, y
    return None


def play_button(nodes):
    for _t, d, r, x, y in nodes:
        if r.endswith("/play_pause_button"):
            return d, (x, y)
    return None


class Phone:
    def __init__(self, serial):
        self.serial = serial

    def shell(self, *args, timeout=15):
        res = subprocess.run(["adb", "-s", self.serial, "shell", *args], capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            raise RuntimeError(f"adb {' '.join(args)}: {res.stderr.strip() or res.returncode}")
        return res.stdout

    def nodes(self):
        self.shell("uiautomator", "dump", "/sdcard/dj_ui.xml", timeout=20)
        return parse_nodes(self.shell("cat", "/sdcard/dj_ui.xml"))

    def tap(self, xy):
        self.shell("input", "tap", str(xy[0]), str(xy[1]))

    def wait_for(self, timeout, **query):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            xy = find(self.nodes(), **query)
            if xy:
                return xy
            time.sleep(0.5)
        return None


def start_dj(phone, device):
    phone.shell("input", "keyevent", "KEYCODE_WAKEUP")
    phone.shell("wm", "dismiss-keyguard")
    phone.shell("am", "start", "-a", "android.intent.action.VIEW", "-d", DJ_URI, SPOTIFY)
    entry = phone.wait_for(20, rid=CONNECT_ID)
    if not entry:
        raise RuntimeError("Spotify player did not open")
    phone.tap(entry)
    if not phone.wait_for(10, text="This phone"):
        raise RuntimeError("Connect sheet did not open")
    for _ in range(4):
        nodes = phone.nodes()
        row = find_device(nodes, device)
        this_phone = find(nodes, text="This phone")
        if row and this_phone and row[1] < this_phone[1]:
            break
        if row:
            phone.tap(row)
            time.sleep(2)
            break
        phone.shell("input", "swipe", "620", "2300", "620", "1500", "400")
        time.sleep(0.6)
    else:
        phone.shell("input", "keyevent", "KEYCODE_BACK")
        raise RuntimeError(f"{device} is not in Spotify's device list")
    ensure_playing(phone)


def ensure_playing(phone):
    """The active device heads the Connect sheet; DJ then loads paused and the sheet is still open."""
    end = time.monotonic() + 10
    while time.monotonic() < end:
        nodes = phone.nodes()
        if find(nodes, rid="bottom_sheet_grapple"):
            phone.shell("input", "keyevent", "KEYCODE_BACK")
            time.sleep(0.8)
            continue
        button = play_button(nodes)
        if button:
            desc, xy = button
            if desc.lower() == "play":
                phone.tap(xy)
            return
        time.sleep(0.5)
    raise RuntimeError("Spotify player did not come back after picking the device")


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
            start_dj(self.phone, device)
            self.last = {"state": "done", "device": device, "started": started, "seconds": round(time.time() - started, 1)}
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
