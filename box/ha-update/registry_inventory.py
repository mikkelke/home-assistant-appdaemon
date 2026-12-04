#!/usr/bin/env python3
"""Compare running Docker image IDs with the manifests behind configured references.

Stdin is a JSON array with image and image_id fields for each container. Rows may
declare a local-only image or override the default architecture and OS. Available
means the registry offers a different image, without implying version order.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import platform
import re
import subprocess
import sys
import urllib.error
import urllib.request


WORKERS = 4
REGISTRY_TIMEOUT = 12
CORE_FEED = "https://version.home-assistant.io/stable.json"
CORE_IMAGE = "ghcr.io/home-assistant/home-assistant"
USER_AGENT = "rooftop-maintenance-inventory/1.0"
# An upstream release is separate evidence from the configured registry manifest.
RELEASE_REPOS = {
    "acockburn/appdaemon": "AppDaemon/appdaemon",
    "ghcr.io/duartesantos8/opengym-api": "duartesantos8/opengym",
    "ghcr.io/duartesantos8/opengym-mcp": "duartesantos8/opengym",
    "ghcr.io/duartesantos8/opengym-web": "duartesantos8/opengym",
    "ghcr.io/esphome/esphome": "esphome/esphome",
    "ghcr.io/homeassistant-ai/ha-mcp": "homeassistant-ai/ha-mcp",
    "ghcr.io/midasvo/podimo-rs": "midasvo/podimo-rs",
    "ghcr.io/music-assistant/server": "music-assistant/server",
    "henrygd/beszel-agent": "henrygd/beszel",
    "koenkk/zigbee2mqtt": "Koenkk/zigbee2mqtt",
    "louislam/uptime-kuma": "louislam/uptime-kuma",
    "lscr.io/linuxserver/faster-whisper": "linuxserver/docker-faster-whisper",
    "lscr.io/linuxserver/piper": "linuxserver/docker-piper",
    "openziti/ziti-router": "openziti/ziti",
    "traefik": "traefik/traefik",
    "zwavejs/zwave-js-ui": "zwave-js/zwave-js-ui",
}
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
IMAGE_REF = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,254}")
ARCHITECTURE_ALIASES = {"x86_64": "amd64", "x86-64": "amd64", "aarch64": "arm64", "i386": "386", "i686": "386"}
DEFAULT_VARIANTS = {"amd64": "v1", "arm64": "v8"}


class RegistryError(Exception):
    """The configured image reference could not be verified."""


def image_platform(os_name, architecture, variant=""):
    arch = ARCHITECTURE_ALIASES.get(architecture.lower(), architecture.lower())
    return os_name.lower(), arch, variant or DEFAULT_VARIANTS.get(arch, "")


def platform_of(descriptor):
    return image_platform(descriptor.get("os") or "", descriptor.get("architecture") or "",
                          descriptor.get("variant") or "")


def registry_response(ref, *flags):
    try:
        return subprocess.run(
            ["docker", "buildx", "imagetools", "inspect", *flags, "--", ref],
            check=True, capture_output=True, timeout=REGISTRY_TIMEOUT,
        ).stdout
    except FileNotFoundError as e:
        raise RegistryError("Docker CLI is unavailable") from e
    except subprocess.TimeoutExpired as e:
        raise RegistryError("registry lookup timed out") from e
    except subprocess.CalledProcessError as e:
        error = e.stderr.lower()
        if any(term in error for term in (b"denied", b"unauthorized", b"forbidden", b"401", b"403")):
            raise RegistryError("registry authorization failed") from e
        if any(term in error for term in (b"not found", b"manifest unknown", b"404")):
            raise RegistryError("image reference was not found") from e
        if b"too many requests" in error or b"429" in error:
            raise RegistryError("registry rate limit reached") from e
        raise RegistryError(f"Docker registry lookup exited with status {e.returncode}") from e


def json_object(raw):
    try:
        document = json.loads(raw)
    except (ValueError, UnicodeError) as e:
        raise RegistryError("registry lookup did not return valid JSON") from e
    if not isinstance(document, dict):
        raise RegistryError("registry lookup returned an unexpected document")
    return document


def repository(ref):
    name = ref.split("@", 1)[0]
    if ":" in name.rsplit("/", 1)[-1]:
        name = name.rsplit(":", 1)[0]
    return name


def raw_manifest(ref):
    raw = registry_response(ref, "--raw")
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if "@" in ref and ref.rsplit("@", 1)[1] != digest:
        raise RegistryError("image manifest does not match the requested digest")
    return json_object(raw), digest


def resolve_reference(ref, target_platform):
    if not IMAGE_REF.fullmatch(ref):
        raise RegistryError("invalid configured image reference")
    manifest, manifest_digest = raw_manifest(ref)
    if "manifests" in manifest:
        matches = {entry.get("digest") for entry in manifest["manifests"]
                   if platform_of(entry.get("platform") or {}) == target_platform}
        if len(matches) != 1:
            reason = "multiple manifests match" if matches else "no manifest matches"
            raise RegistryError(f"{reason} {'/'.join(filter(None, target_platform))}")
        digest = matches.pop()
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise RegistryError("platform manifest lacks a valid digest")
        manifest, manifest_digest = raw_manifest(f"{repository(ref)}@{digest}")
    else:
        pinned = f"{repository(ref)}@{manifest_digest}"
        config = json_object(registry_response(pinned, "--format", "{{json .Image}}"))
        if platform_of(config) != target_platform:
            raise RegistryError(f"image config does not match {'/'.join(filter(None, target_platform))}")
    image_id = (manifest.get("config") or {}).get("digest")
    if manifest.get("schemaVersion") != 2 or not isinstance(image_id, str) or not DIGEST.fullmatch(image_id):
        raise RegistryError("platform manifest lacks a valid image config digest")
    return {"remote_image_id": image_id, "remote_manifest": f"{repository(ref)}@{manifest_digest}"}


def look_up(ref, target_platform):
    try:
        return resolve_reference(ref, target_platform)
    except (RegistryError, OSError, TypeError, AttributeError) as e:
        return {"error": str(e) if isinstance(e, RegistryError) else "unable to read registry image metadata"}


def inventory(rows, os_name, architecture):
    result = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {}
        pending = []
        for row in rows:
            ref = row.get("image")
            if row.get("local_only") is True or not row.get("image"):
                pending.append((row, None))
                continue
            target = image_platform(row.get("os") or os_name, row.get("architecture") or architecture,
                                    row.get("variant") or "")
            key = ref, target
            if key not in futures:
                futures[key] = pool.submit(look_up, *key)
            pending.append((row, futures[key]))

        for row, future in pending:
            if row.get("local_only") is True:
                result.append({**row, "status": "local_only"})
                continue
            if future is None:
                result.append({**row, "status": "unavailable", "error": "no configured image reference"})
                continue
            evidence = future.result()
            if "error" in evidence:
                status = "unavailable"
            elif not DIGEST.fullmatch(row.get("image_id") or ""):
                status = "unavailable"
                evidence = {**evidence, "error": "missing or invalid running image ID"}
            else:
                status = "current" if evidence["remote_image_id"] == row["image_id"] else "available"
            result.append({**row, **evidence, "status": status})
    return result


def home_assistant_stable():
    try:
        request = urllib.request.Request(CORE_FEED, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=REGISTRY_TIMEOUT) as response:
            document = json_object(response.read(32_768))
        version = document["homeassistant"]["default"]
        if document["channel"] != "stable" or not re.fullmatch(r"\d{4}\.\d+\.\d+", version):
            raise RegistryError("did not find a stable Core version")
    except (RegistryError, OSError, KeyError, TypeError) as e:
        return {"status": "unavailable", "source": CORE_FEED,
                "error": str(e) if isinstance(e, RegistryError) else "unable to read the stable Core feed"}
    return {"status": "verified", "source": CORE_FEED, "version": version, "image": f"{CORE_IMAGE}:{version}"}


def github_release(repo):
    source = f"https://api.github.com/repos/{repo}/releases/latest"
    request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT,
                                                      "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=REGISTRY_TIMEOUT) as response:
            release = json_object(response.read(1_048_576))
        tag = release.get("tag_name")
        if (release.get("draft") is not False or release.get("prerelease") is not False or
                not isinstance(tag, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", tag)):
            raise RegistryError("upstream did not return a confirmed stable release")
        return {"source": source, "status": "verified", "tag": tag,
                "release_url": f"https://github.com/{repo}/releases/tag/{tag}"}
    except urllib.error.HTTPError as e:
        error = "no latest stable release was published" if e.code == 404 else f"GitHub API HTTP {e.code}"
    except (OSError, RegistryError) as e:
        error = str(e) if isinstance(e, RegistryError) else "unable to read the upstream release"
    return {"source": source, "status": "unavailable", "error": error}


def published_releases(rows):
    repositories = {repository(row["image"]).removeprefix("docker.io/").removeprefix("library/")
                    for row in rows if row.get("image") and row.get("local_only") is not True}
    mapped = {name: RELEASE_REPOS[name] for name in sorted(repositories & RELEASE_REPOS.keys())}
    upstream = sorted(set(mapped.values()))
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        releases = dict(zip(upstream, pool.map(github_release, upstream)))
    return {image: releases[repo] for image, repo in mapped.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--os", default=platform.system().lower())
    parser.add_argument("--arch", default=platform.machine())
    parser.add_argument("--home-assistant", action="store_true", help="include the official latest stable Core release")
    parser.add_argument("--releases", action="store_true", help="include stable releases from known upstream repositories")
    args = parser.parse_args()
    rows = json.load(sys.stdin)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        parser.error("stdin must be a JSON array of containers")
    result = {"containers": inventory(rows, args.os, args.arch)}
    if args.home_assistant:
        result["home_assistant"] = home_assistant_stable()
    if args.releases:
        result["container_releases"] = published_releases(rows)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
