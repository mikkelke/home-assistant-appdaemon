#!/home/mke/.local/lib/sommerhus-update/venv/bin/python
import argparse
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

CPH = ZoneInfo("Europe/Copenhagen")
BASES = ["https://sommerhus.me2go.dk"]
TOKEN_FILE = os.path.expanduser("~/.config/sommerhus-update/token")
STATE_FILE = "/srv/agent-spool/rooftop/.state/sommerhus-update.json"
NOTIFY_PY = "/home/mke/offload/jobs/agent-watch/venv/bin/python"
NOTIFY_BIN = "/home/mke/offload/jobs/agent-watch/bin"
KIND = "sommerhus-update"
BACKUP_PREFIX = "sommerhus-auto-"
KEEP_BACKUPS = 5

SELECT = "input_select.sommerhus_varme"
ACTIVITY = "input_datetime.sommerhus_sidste_aktivitet"
FRIDGE = "binary_sensor.samsung_refrigerator_tp1x_ref_21k_fridge_door_open"
COMFORT = "input_number.sommerhus_komforttemperatur"
SENSORS = ["sensor.stue_temperature", "sensor.sovevaerelse_ost_temperature",
           "sensor.badevaerelse_temperature", "sensor.kokken_under_vask_temperature"]
Z2M = "binary_sensor.zigbee2mqtt_bridge_connection_state"
AUTOMATIONS = ["automation.sommerhus_varme_styring", "automation.sommerhus_varme_alarm"]
CLIMATE = "climate.varmepumpe"
CORE = "update.home_assistant_core_update"
NEVER = {"update.home_assistant_operating_system_update", "update.home_assistant_supervisor_update"}
TUNNELS = ("cloudflared", "openziti")
GATE_HOURS = 2
WINDOW = range(1, 5)
FEATURE_BACKUP = 8

TIMEOUTS = {"addon": 1200, "hacs": 600, "tunnel": 1200, "core": 1800}


class Failure(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


class Ha:
    def __init__(self, bases=BASES, token_file=TOKEN_FILE):
        with open(token_file) as f:
            self._token = f.read().strip()
        self.bases = bases

    def _request(self, method, path, body=None, timeout=60):
        last = None
        for base in self.bases:
            req = urllib.request.Request(
                base + path, method=method,
                data=None if body is None else json.dumps(body).encode(),
                headers={"Authorization": "Bearer " + self._token, "User-Agent": "Mozilla/5.0",
                         "Content-Type": "application/json"})
            try:
                with OPENER.open(req, timeout=timeout) as r:
                    return json.load(r)
            except Exception as e:
                last = type(e).__name__ + (f" {e.code}" if isinstance(e, urllib.error.HTTPError) else "")
        raise ConnectionError(f"{method} {path.split('?')[0]}: {last}")

    def _ws(self, message, timeout):
        from websockets.sync.client import connect
        last = None
        for base in self.bases:
            url = base.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
            try:
                with connect(url, additional_headers={"User-Agent": "Mozilla/5.0"}, open_timeout=20,
                             max_size=None) as w:
                    w.recv(timeout=20)
                    w.send(json.dumps({"type": "auth", "access_token": self._token}))
                    if json.loads(w.recv(timeout=20))["type"] != "auth_ok":
                        raise ConnectionError("ws auth failed")
                    w.send(json.dumps({"id": 1, **message}))
                    deadline = time.time() + timeout
                    while True:
                        reply = json.loads(w.recv(timeout=max(1, deadline - time.time())))
                        if reply.get("id") == 1 and reply.get("type") == "result":
                            if not reply.get("success"):
                                err = reply.get("error", {})
                                raise Failure(f"ws {message['type']}: {err.get('code')} {str(err.get('message'))[:200]}")
                            return reply.get("result")
            except Failure:
                raise
            except Exception as e:
                last = type(e).__name__
        raise ConnectionError(f"ws {message['type']}: {last}")

    def states(self):
        return {s["entity_id"]: s for s in self._request("GET", "/api/states")}

    def state(self, entity):
        return self._request("GET", "/api/states/" + entity)

    def running(self):
        return self._request("GET", "/api/config", timeout=15).get("state") == "RUNNING"

    def history(self, entities, start, end):
        path = ("/api/history/period/" + urllib.parse.quote(start.isoformat()) + "?filter_entity_id="
                + ",".join(entities) + "&minimal_response&no_attributes&end_time="
                + urllib.parse.quote(end.isoformat()))
        out = {}
        for series in self._request("GET", path, timeout=120):
            if series:
                out[series[0]["entity_id"]] = [x["state"] for x in series]
        return out

    def registry(self):
        reply = self._ws({"type": "config/entity_registry/list"}, 60)
        return {e["entity_id"]: e["platform"] for e in reply}

    def backup(self, name):
        try:
            self._ws({"type": "call_service", "domain": "hassio", "service": "backup_full",
                      "service_data": {"name": name}}, 1500)
        except ConnectionError:
            pass

    def backups(self):
        return self._ws({"type": "backup/info"}, 60)["backups"]

    def backup_delete(self, backup_id):
        self._ws({"type": "backup/delete", "backup_id": backup_id}, 120)

    def install(self, entity, backup_flag):
        data = {"entity_id": entity}
        if backup_flag:
            data["backup"] = False
        try:
            self._ws({"type": "call_service", "domain": "update", "service": "install",
                      "service_data": data}, 1800)
        except ConnectionError:
            pass

    def check_config(self):
        return self._request("POST", "/api/config/core/check_config", {}, timeout=90).get("result") == "valid"

    def restart(self):
        try:
            self._request("POST", "/api/services/homeassistant/restart", {}, timeout=30)
        except ConnectionError:
            pass


def is_number(value):
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


def is_pre(version):
    return bool(re.search(r"(?i)(alpha|beta|rc|dev|pre|nightly|snapshot|test|[0-9]a[0-9]|[0-9]b[0-9])", version))


def major(version):
    m = re.match(r"v?(\d+)", version)
    return int(m.group(1)) if m else None


def core_patch(version):
    parts = version.split(".")
    return int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None


def kind_of(entity, platform):
    if entity == CORE:
        return "core"
    if platform == "marketplace":
        return "hacs"
    if any(t in entity for t in TUNNELS):
        return "tunnel"
    return "addon"


def select_updates(states, registry):
    plan, skipped = [], []
    for entity, st in sorted(states.items()):
        if not entity.startswith("update.") or st["state"] != "on":
            continue
        a = st["attributes"]
        old, new = a.get("installed_version") or "", a.get("latest_version") or ""
        platform = registry.get(entity)

        def skip(why):
            skipped.append({"entity": entity, "from": old, "to": new, "why": why})

        title = str(a.get("title") or "").lower()
        if entity in NEVER or "operating system" in title or "supervisor" in title:
            skip("os/supervisor never automatic")
        elif platform not in ("hassio", "marketplace"):
            skip(f"platform {platform} (device firmware)")
        elif a.get("in_progress"):
            skip("already in progress")
        elif a.get("skipped_version") and a["skipped_version"] == new:
            skip("version skipped by user")
        elif is_pre(new):
            skip("prerelease")
        else:
            kind = kind_of(entity, platform)
            if major(old) is not None and major(old) != major(new):
                skip("major version jump")
                continue
            if kind == "core":
                patch = core_patch(new)
                if patch is None or patch < 1:
                    skip("core patch 0")
                    continue
            plan.append({"entity": entity, "from": old, "to": new, "kind": kind,
                         "backup_flag": bool(a.get("supported_features", 0) & FEATURE_BACKUP)})
    tunnels = [p for p in plan if p["kind"] == "tunnel"]
    for extra in tunnels[1:]:
        plan.remove(extra)
        skipped.append({"entity": extra["entity"], "from": extra["from"], "to": extra["to"],
                        "why": "one tunnel add-on per night"})
    order = {"addon": 0, "hacs": 1, "tunnel": 2, "core": 3}
    plan.sort(key=lambda p: (order[p["kind"]], "mosquitto" not in p["entity"], p["entity"]))
    return plan, skipped


def check_health(states, restarted):
    problems, pending = [], []
    if states.get(Z2M, {}).get("state") != "on":
        problems.append("zigbee2mqtt bridge not connected")
    for sensor in SENSORS:
        value = states.get(sensor, {}).get("state")
        if is_number(value):
            continue
        if value == "unknown" and restarted:
            pending.append(sensor)
        else:
            problems.append(f"{sensor} {value}")
    for automation in AUTOMATIONS:
        if states.get(automation, {}).get("state") != "on":
            problems.append(f"{automation} {states.get(automation, {}).get('state')}")
    if states.get(CLIMATE, {}).get("state") in (None, "unavailable"):
        problems.append("climate.varmepumpe unavailable")
    return problems, pending


def gate_reason(ha, now, state, opts):
    if not opts.get("now"):
        if not opts.get("ignore_window") and now.astimezone(CPH).hour not in WINDOW:
            return "outside window 01-05"
        if state.get("last_run_date") == now.astimezone(CPH).date().isoformat():
            return "already ran today"
        start = now - dt.timedelta(hours=GATE_HOURS)
        hist = ha.history([SELECT, FRIDGE, COMFORT], start, now)
        select, fridge, comfort = hist.get(SELECT), hist.get(FRIDGE), hist.get(COMFORT)
        if not select or set(select) != {"Tom"}:
            return f"house not Tom for {GATE_HOURS} h"
        if not fridge or set(fridge) != {"off"}:
            return "fridge door opened or unknown within 2 h"
        if not comfort or len(comfort) > 1:
            return "comfort temperature changed or unknown within 2 h"
    if ha.state(SELECT)["state"] != "Tom":
        return "house not Tom"
    return None


def require_tom(ha):
    if ha.state(SELECT)["state"] != "Tom":
        raise Failure("house no longer Tom, stopped")
    if ha.state(FRIDGE)["state"] == "on":
        raise Failure("fridge door open, stopped")


def pin(ha, p):
    a = ha.state(p["entity"])["attributes"]
    if a.get("latest_version") != p["to"] or a.get("installed_version") != p["from"] or a.get("in_progress"):
        raise Failure(f"{p['entity']} changed under the run (now {a.get('installed_version')} to {a.get('latest_version')})")


def versions(states, plan):
    return {p["entity"]: states.get(p["entity"], {}).get("attributes", {}).get("installed_version") for p in plan}


def wait_until(predicate, timeout, sleep, interval=10):
    waited = 0
    start = time.monotonic()
    while max(waited, time.monotonic() - start) <= timeout:
        try:
            if predicate():
                return True
        except Exception:
            pass
        sleep(interval)
        waited += interval
    return False


def wait_api(ha, timeout, sleep):
    return wait_until(ha.running, timeout, sleep, 5)


def restart_and_wait(ha, sleep):
    ha.restart()
    seen_down = False
    for _ in range(40):
        try:
            if not ha.running():
                seen_down = True
        except Exception:
            seen_down = True
        if seen_down:
            break
        sleep(3)
    if not seen_down:
        raise Failure("restart not observed")
    if not wait_api(ha, 900, sleep):
        raise Failure("API did not return after restart")


def installed(ha, p):
    a = ha.state(p["entity"])["attributes"]
    return a.get("installed_version") == p["to"] and not a.get("in_progress")


def do_backup(ha, now, sleep):
    name = BACKUP_PREFIX + now.astimezone(CPH).strftime("%Y%m%d-%H%M")
    ha.backup(name)

    def find():
        for b in ha.backups():
            if b["name"] == name and sum(x.get("size", 0) for x in b["agents"].values()) > 0:
                return b
        return None

    if not wait_until(lambda: find() is not None, 1200, sleep):
        raise Failure("backup missing or empty")
    chosen = find()
    own = sorted((b for b in ha.backups() if b["name"].startswith(BACKUP_PREFIX)),
                 key=lambda b: b["date"], reverse=True)
    for old in own[KEEP_BACKUPS:]:
        try:
            ha.backup_delete(old["backup_id"])
        except Exception as e:
            print(f"backup delete failed: {e}", file=sys.stderr)
    return chosen["backup_id"], name


def send_signal(text):
    code = ("import sys; sys.path.insert(0, sys.argv[3]); import notify; "
            "sent, errors = notify.send(sys.argv[1], kind=sys.argv[2]); sys.exit(0 if 'signal' in sent else 1)")
    subprocess.run([NOTIFY_PY, "-c", code, text, KIND, NOTIFY_BIN], check=True, timeout=120)


def write_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def load_state(path):
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def run(ha, opts, now, sleep=time.sleep, notify=send_signal, state_path=STATE_FILE):
    dry = opts.get("dry")
    state = load_state(state_path)
    stamp = now.astimezone(CPH).isoformat(timespec="seconds")

    def finish(result, extra=None, last_run=False):
        state.update(extra or {})
        state.update({"checked_at": stamp, "result": result})
        if last_run:
            state.update({"last_run": stamp, "last_run_date": now.astimezone(CPH).date().isoformat()})
        if not dry:
            write_state(state_path, state)
        return result

    def safe_notify(text):
        try:
            notify(text)
        except Exception as e:
            state["push_failed"] = str(e)
            print(f"push failed: {e}", file=sys.stderr)

    states = ha.states()
    reason = gate_reason(ha, now, state, opts)
    if reason:
        return finish("gated: " + reason)
    problems, _ = check_health(states, False)
    if problems:
        today = now.astimezone(CPH).date().isoformat()
        if state.get("gate_pushed_date") != today and not dry:
            state["gate_pushed_date"] = today
            safe_notify("Sommerhus-opdatering udsat: " + "; ".join(problems) + ". Intet aendret paa sommerhuset.")
        return finish("gated: pre-check " + "; ".join(problems))
    if any(s["attributes"].get("in_progress") for e, s in states.items() if e.startswith("update.")):
        return finish("gated: an update is in progress")
    plan, skipped = select_updates(states, ha.registry())
    blocked = state.get("hacs_blocked_date")
    if blocked and (now.astimezone(CPH).date() - dt.date.fromisoformat(blocked)).days < 7:
        skipped += [{"entity": p["entity"], "from": p["from"], "to": p["to"],
                     "why": "HACS needs its Marketplace warning accepted in the UI"}
                    for p in plan if p["kind"] == "hacs"]
        plan = [p for p in plan if p["kind"] != "hacs"]
    if not plan:
        return finish("nothing to update", {"skipped": skipped, "updated": []})
    if dry:
        print(json.dumps({"plan": plan, "skipped": skipped}, indent=1))
        return "dry"

    done, slug = [], None
    state.update({"skipped": skipped, "updated": [], "backup": None})
    finish("running", last_run=True)
    try:
        require_tom(ha)
        slug, name = do_backup(ha, now, sleep)
        state["backup"] = {"id": slug, "name": name}
        restarted = False
        has_core = any(p["kind"] == "core" for p in plan)
        hacs_done = False
        for i, p in enumerate(plan):
            require_tom(ha)
            pin(ha, p)
            try:
                ha.install(p["entity"], p["backup_flag"])
            except Failure as e:
                if p["kind"] == "hacs" and "Marketplace" in str(e):
                    skipped.append({"entity": p["entity"], "from": p["from"], "to": p["to"],
                                    "why": "HACS needs its Marketplace warning accepted in the UI"})
                    state["skipped"] = skipped
                    state["hacs_blocked_date"] = now.astimezone(CPH).date().isoformat()
                    nxt = plan[i + 1]["kind"] if i + 1 < len(plan) else None
                    if nxt != "hacs" and hacs_done and not has_core:
                        restart_and_wait(ha, sleep)
                        restarted = True
                    continue
                raise
            if not wait_until(lambda p=p: installed(ha, p), TIMEOUTS[p["kind"]], sleep):
                raise Failure(f"{p['entity']} stayed on {p['from']}")
            done.append({k: p[k] for k in ("entity", "from", "to")})
            state["updated"] = done
            nxt = plan[i + 1]["kind"] if i + 1 < len(plan) else None
            if p["kind"] == "hacs":
                hacs_done = True
            if p["kind"] == "hacs" and nxt != "hacs":
                require_tom(ha)
                if not ha.check_config():
                    raise Failure("check_config failed after HACS updates")
                if not has_core:
                    restart_and_wait(ha, sleep)
                    restarted = True
            elif p["kind"] == "core":
                restarted = True
                if not wait_api(ha, 900, sleep):
                    raise Failure("API did not return after core update")
        final = {"problems": ["API unreachable"], "pending": []}

        def healthy():
            final["problems"], final["pending"] = check_health(ha.states(), restarted)
            return not final["problems"]

        if not wait_until(healthy, 900, sleep, 20):
            raise Failure("post-check: " + "; ".join(final["problems"]))
        state["sensors_pending"] = final.get("pending", [])
    except Exception as e:
        try:
            now_states = ha.states()
        except Exception:
            now_states = {}
        current = versions(now_states, plan)
        finish("failed: " + str(e), {"installed": current}, last_run=True)
        safe_notify(f"Sommerhus-opdatering FEJLEDE: {e}. Installeret nu: "
               + ", ".join(f"{k.removeprefix('update.')} {v}" for k, v in current.items())
               + f". Backup: {slug}. Intet rullet tilbage.")
        return "failed"
    if done:
        safe_notify("Sommerhus opdateret: " + ", ".join(f"{d['entity'].removeprefix('update.')} {d['from']} til {d['to']}"
                                                for d in done) + f". Backup: {slug}."
             + "".join(f" Sprunget over: {x['entity'].removeprefix('update.')} ({x['why']})."
                       for x in skipped if "Marketplace" in x["why"])
                 + (f" Sensorer endnu ukendte efter genstart: {len(state['sensors_pending'])}."
                    if state.get("sensors_pending") else ""))
    finish("ok", last_run=True)
    return "ok"


def report_error(e):
    now = dt.datetime.now(CPH)
    try:
        state = load_state(STATE_FILE)
    except Exception:
        try:
            send_signal(f"Sommerhus-opdatering kunne ikke koere: {e}. State-filen er ulaeselig, intet aendret.")
        except Exception as pe:
            print(f"push failed: {pe}", file=sys.stderr)
        return
    state.update({"checked_at": now.isoformat(timespec="seconds"), "result": f"error: {e}"})
    if state.get("error_pushed_date") != now.date().isoformat():
        try:
            send_signal(f"Sommerhus-opdatering kunne ikke koere: {e}. Intet aendret paa sommerhuset.")
            state["error_pushed_date"] = now.date().isoformat()
        except Exception as pe:
            print(f"push failed: {pe}", file=sys.stderr)
    try:
        write_state(STATE_FILE, state)
    except Exception as we:
        print(f"state write failed: {we}", file=sys.stderr)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--ignore-window", action="store_true")
    ap.add_argument("--now", action="store_true")
    ap.add_argument("--test-notify", action="store_true")
    args = ap.parse_args(argv)
    if args.test_notify:
        send_signal("Test fra sommerhus-update: notifikationer virker. Ingen handling.")
        return 0
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    lock = open(STATE_FILE + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("sommerhus-update already running", file=sys.stderr)
        return 0
    try:
        result = run(Ha(), vars(args), dt.datetime.now(dt.timezone.utc))
    except Exception as e:
        print(f"sommerhus-update error: {e}", file=sys.stderr)
        if not args.dry:
            report_error(e)
        return 1
    print(result)
    return 0 if result in ("ok", "dry", "nothing to update") or result.startswith("gated") else 1


if __name__ == "__main__":
    sys.exit(main())
