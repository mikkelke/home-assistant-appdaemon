#!/usr/bin/env python3
"""Verify that the room displays run the shipped icon assets before AppDaemon deploy."""

import argparse
import fcntl
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import time


BOX = "mke@10.21.0.5"
ESPHOME_DIR = "/data/esphome"
ASSETS = ("common/room-display-mdi-glyph.h", "common/room-display-mdi-glyphs.yaml")
NODES = {
    "bathroom-display": ("bathroom", "10.21.0.236", ("bathroom-display.yaml",)),
    "bedroom-display": ("bedroom", "10.21.0.42", ("bedroom-display.yaml", "bedroom-display/display.yaml")),
}
LOCAL_BIN = Path.home() / ".local/bin"
POLL_SECONDS = 10
IDLE_TIMEOUT = 600
POST_OTA_TIMEOUT = 180
VERSION_PATTERN = re.compile(r"[0-9a-f]{7,40}")
BUILD_REVISION_PATTERN = re.compile(r"rooftop: esphome [^,]+, git ([0-9a-f]{7,40}),")
FIRMWARE_PATTERN = re.compile(r"firmware: (/\S+) \(\d+ bytes, sha256 ([0-9a-f]{64})\)\s*$")

DEVICE_INFO = """
import asyncio
import re
import sys
import yaml
from aioesphomeapi import APIClient

async def version(node, address):
    with open(f"/config/{node}.yaml") as config:
        key_name = re.search(r"^\\s+key: !secret (\\w+_api_key)\\s*$", config.read(), re.M)[1]
    with open("/config/secrets.yaml") as secrets:
        key = yaml.safe_load(secrets)[key_name]
    client = APIClient(address, 6053, None, noise_psk=key, expected_name=node)
    await client.connect()
    try:
        info = await client.device_info()
        if info.project_name != f"mikkel.{node}":
            raise ValueError("unexpected project")
        print(info.project_version)
    finally:
        await client.disconnect()

try:
    asyncio.run(asyncio.wait_for(version(*sys.argv[1:]), 10))
except Exception as error:
    sys.exit(f"Cannot read ESPHome device info: {type(error).__name__}")
"""

ROOM_STATE = """
import json
import sys
import urllib.request
import yaml

try:
    with open("/data/appdaemon/appdaemon.yaml") as config:
        # Skip unrelated YAML tags while reading the existing HASS connection.
        class Loader(yaml.SafeLoader):
            pass
        Loader.add_multi_constructor("!", lambda loader, suffix, node: loader.construct_scalar(node))
        plugin = yaml.load(config, Loader=Loader)["appdaemon"]["plugins"]["HASS"]
    request = urllib.request.Request(
        f"{plugin['ha_url'].rstrip('/')}/api/states/binary_sensor.{sys.argv[1]}_active",
        headers={"Authorization": "Bearer " + plugin["token"]},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        print(json.load(response)["state"])
except Exception as error:
    sys.exit(f"Cannot read room occupancy: {type(error).__name__}")
"""


class DeployError(RuntimeError):
    pass


def rooftop(*args):
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", BOX, shlex.join(args)]


def read_box(*args, source=None):
    return subprocess.run(rooftop(*args), input=source, check=True, stdout=subprocess.PIPE,
                          text=True, timeout=30).stdout.strip()


def git(*args):
    return read_box("sudo", "git", "-C", ESPHOME_DIR, *args)


def revision_has_assets(revision, refs, asset_blobs):
    # Asset blob ids are independent of later, unrelated ESPHome commits.
    for path, digest in asset_blobs.items():
        result = subprocess.run(
            rooftop("sudo", "git", "-C", ESPHOME_DIR, "rev-parse", f"{revision}:{path}"),
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode or result.stdout.strip() != digest:
            return False
    config = "\n".join(git("show", f"{revision}:{path}") for path in refs)
    return all(path in config for path in ASSETS)


def device_version(node, address):
    value = read_box("sudo", "docker", "exec", "-i", "esphome", "python", "-", node, address,
                     source=DEVICE_INFO)
    if not VERSION_PATTERN.fullmatch(value):
        raise DeployError(f"{node}: unexpected firmware project version {value!r}")
    return value


def wait_for_idle(room, revision):
    deadline = time.monotonic() + IDLE_TIMEOUT
    while True:
        if git("rev-parse", "HEAD") != revision:
            raise DeployError("ESPHome source revision changed during the deploy; retry")
        state = read_box("sudo", "python3", "-", room, source=ROOM_STATE)
        if state == "off":
            return
        if time.monotonic() >= deadline:
            raise DeployError(f"{room} is {state}; retry the deploy once the room is idle")
        time.sleep(POLL_SECONDS)


def build(node, revision):
    build_revision = None
    firmware = None
    environment = dict(os.environ, ESP_ACER_JOB_DIR=f"room-display-icons-{node}-{secrets.token_hex(6)}")
    with subprocess.Popen([LOCAL_BIN / "esp-acer-build", node, "--no-upload"],
                          env=environment, text=True, stdout=subprocess.PIPE) as process:
        for line in process.stdout:
            print(line, end="", flush=True)
            if match := BUILD_REVISION_PATTERN.search(line):
                build_revision = match[1]
            if match := FIRMWARE_PATTERN.search(line):
                firmware = match.groups()
        if process.wait():
            raise DeployError(f"{node}: Acer build failed")
    if firmware is None:
        raise DeployError(f"{node}: Acer build did not report a firmware checksum")
    if not Path(firmware[0]).is_relative_to(Path("/home/mke/offload/jobs") / environment["ESP_ACER_JOB_DIR"]):
        raise DeployError(f"{node}: esp-acer-build must support isolated ESP_ACER_JOB_DIR builds")
    if build_revision is None or not revision.startswith(build_revision):
        raise DeployError(f"{node}: Acer build did not use the expected ESPHome revision")
    return firmware


def upload(node, room, address, revision, firmware, expected_hash):
    # Match the existing helper's lock while reading its per-node output.
    # Its printed hash also detects a build that ran between the two locks.
    lock_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or Path.home() / ".cache")
    with (lock_dir / f"esp-acer-build-{node}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise DeployError(f"{node}: another firmware build is active; retry the deploy") from error
        remote_file = read_box("sudo", "mktemp", f"{ESPHOME_DIR}/.room-display-ota.XXXXXXXX")
        try:
            with subprocess.Popen([LOCAL_BIN / "acer-ssh", "/bin/cat", "--", firmware],
                                  stdout=subprocess.PIPE) as source:
                try:
                    subprocess.run(rooftop("sudo", "tee", remote_file), stdin=source.stdout,
                                   stdout=subprocess.DEVNULL, check=True, timeout=90)
                    if source.wait(timeout=10):
                        raise DeployError(f"{node}: Acer artifact transfer failed")
                except (subprocess.SubprocessError, OSError):
                    source.kill()
                    raise
            actual_hash = read_box("sudo", "sha256sum", remote_file).split()[0]
            if actual_hash != expected_hash:
                raise DeployError(f"{node}: transferred firmware differs from the Acer build")
            print(f"{node}: waiting for {room} to be idle", flush=True)
            wait_for_idle(room, revision)
            subprocess.run(rooftop(
                "sudo", "docker", "exec", "-e", "PYTHONDONTWRITEBYTECODE=1", "esphome", "esphome", "upload",
                f"/config/{node}.yaml", "--device", address, "--file", f"/config/{Path(remote_file).name}",
            ), check=True, timeout=120)
        finally:
            subprocess.run(rooftop("sudo", "rm", "--", remote_file), timeout=30, check=True)


def verify_boot(node, address, revision):
    # ESPHome marks the first boot successful after 60 seconds. Check after that.
    time.sleep(65)
    deadline = time.monotonic() + POST_OTA_TIMEOUT
    while True:
        try:
            actual = device_version(node, address)
        except (DeployError, subprocess.SubprocessError):
            actual = None
        if actual and revision.startswith(actual):
            return
        if time.monotonic() >= deadline:
            raise DeployError(f"{node}: device did not report shipped firmware {revision[:7]} after OTA")
        time.sleep(POLL_SECONDS)


def main(check_only=False):
    revision = git("rev-parse", "HEAD")
    asset_blobs = {path: git("rev-parse", f"{revision}:{path}") for path in ASSETS}
    pending = []
    for node, (room, address, refs) in NODES.items():
        if not revision_has_assets(revision, refs, asset_blobs):
            raise DeployError(f"{node}: committed ESPHome config does not use the generated icon assets")
        actual = device_version(node, address)
        if revision_has_assets(actual, refs, asset_blobs):
            print(f"{node}: icon assets verified on running firmware {actual}", flush=True)
            continue
        pending.append((node, room, address))
    if check_only and pending:
        raise DeployError("updated icon assets are required on " + ", ".join(node for node, _, _ in pending))
    for node, room, address in pending:
        firmware, digest = build(node, revision)
        upload(node, room, address, revision, firmware, digest)
        verify_boot(node, address, revision)
        print(f"{node}: updated and verified at {revision[:7]}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true", help="verify the live icon assets without OTA")
    try:
        main(parser.parse_args().check_only)
    except (DeployError, subprocess.SubprocessError, OSError) as exc:
        sys.exit(f"Room display firmware: {exc}")
