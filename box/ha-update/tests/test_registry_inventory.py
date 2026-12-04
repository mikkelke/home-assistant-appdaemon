import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location("registry_inventory", Path(__file__).parents[1] / "registry_inventory.py")
registry = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(registry)

RUNNING_ID = "sha256:" + "a" * 64
NEW_ID = "sha256:" + "b" * 64
TARGET = registry.image_platform("linux", "x86_64")
REF = "registry.example:5000/test/app:latest"


def manifest_bytes(image_id):
    return json.dumps({"schemaVersion": 2, "config": {"digest": image_id}}).encode()


def digest_of(content):
    return "sha256:" + hashlib.sha256(content).hexdigest()


class RegistryInventory(unittest.TestCase):
    def test_selects_linux_amd64_child_and_compares_its_config_digest(self):
        manifest = manifest_bytes(RUNNING_ID)
        digest = digest_of(manifest)
        index = json.dumps({"manifests": [
            {"platform": {"os": "windows", "architecture": "amd64"}, "digest": NEW_ID},
            {"platform": {"os": "linux", "architecture": "amd64"}, "digest": digest},
            {"platform": {"os": "unknown", "architecture": "unknown"}, "digest": RUNNING_ID},
        ]}).encode()
        with mock.patch.object(registry, "registry_response", side_effect=[index, manifest]) as response:
            resolved = registry.resolve_reference(REF, TARGET)
        pinned = f"registry.example:5000/test/app@{digest}"
        self.assertEqual(resolved, {"remote_image_id": RUNNING_ID, "remote_manifest": pinned})
        self.assertEqual(response.call_args_list, [mock.call(REF, "--raw"), mock.call(pinned, "--raw")])

    def test_rejects_index_with_no_matching_platform(self):
        index = b'{"manifests": [{"platform": {"os": "windows", "architecture": "amd64"}}]}'
        with mock.patch.object(registry, "registry_response", return_value=index):
            with self.assertRaisesRegex(registry.RegistryError, "no manifest matches linux/amd64"):
                registry.resolve_reference(REF, TARGET)

    def test_verifies_single_image_platform_against_pinned_config(self):
        manifest = manifest_bytes(RUNNING_ID)
        windows_config = b'{"os": "windows", "architecture": "amd64"}'
        with mock.patch.object(registry, "registry_response", side_effect=[manifest, windows_config]) as response:
            with self.assertRaisesRegex(registry.RegistryError, "image config does not match linux/amd64"):
                registry.resolve_reference(REF, TARGET)
        pinned = f"registry.example:5000/test/app@{digest_of(manifest)}"
        self.assertEqual(response.call_args, mock.call(pinned, "--format", "{{json .Image}}"))

    def test_rejects_bytes_that_do_not_match_pinned_digest(self):
        with mock.patch.object(registry, "registry_response", return_value=manifest_bytes(NEW_ID)):
            with self.assertRaisesRegex(registry.RegistryError, "manifest does not match the requested digest"):
                registry.resolve_reference(f"registry.example:5000/test/app@{RUNNING_ID}", TARGET)

    def test_reports_lookup_results_and_reuses_resolver_for_same_ref_and_platform(self):
        def fake_resolver(ref, _):
            if ref == "unknown/image:tag":
                raise registry.RegistryError("image reference was not found")
            return {"remote_image_id": NEW_ID, "remote_manifest": f"registry.example:5000/test/app@{NEW_ID}"}

        rows = [
            {"name": "current", "image": REF, "image_id": NEW_ID},
            {"name": "available", "image": REF, "image_id": RUNNING_ID, "architecture": "amd64"},
            {"name": "local", "image": "local-app:local", "image_id": RUNNING_ID, "local_only": True},
            {"name": "missing", "image": "unknown/image:tag", "image_id": RUNNING_ID},
        ]
        with mock.patch.object(registry, "resolve_reference", side_effect=fake_resolver) as resolver:
            result = registry.inventory(rows, "linux", "x86_64")
        self.assertEqual([row["status"] for row in result], ["current", "available", "local_only", "unavailable"])
        self.assertEqual(result[-1]["error"], "image reference was not found")
        self.assertEqual(resolver.call_count, 2)

    def test_registry_lookup_times_out_with_a_per_reference_error(self):
        with mock.patch.object(registry.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 12)) as run:
            result = registry.look_up(REF, TARGET)
        self.assertEqual(result, {"error": "registry lookup timed out"})
        self.assertEqual(run.call_args.kwargs["timeout"], registry.REGISTRY_TIMEOUT)
        self.assertEqual(run.call_args.args[0], ["docker", "buildx", "imagetools", "inspect", "--raw", "--", REF])

    def test_gets_latest_stable_core_independently_of_the_configured_image(self):
        response = io.BytesIO(b'{"channel": "stable", "homeassistant": {"default": "2026.12.0"}}')
        with mock.patch.object(registry.urllib.request, "urlopen", return_value=response):
            result = registry.home_assistant_stable()
        self.assertEqual(result["version"], "2026.12.0")
        self.assertEqual(result["image"], "ghcr.io/home-assistant/home-assistant:2026.12.0")

    def test_published_releases_uses_only_known_sources_and_deduplicates_repositories(self):
        rows = [{"image": "traefik:v3.7"}, {"image": "docker.io/library/traefik:v3.7"},
                {"image": "ghcr.io/duartesantos8/opengym-api:1.4.5"},
                {"image": "ghcr.io/duartesantos8/opengym-web:1.4.5"},
                {"image": "unmapped-project:1.0"}]
        with mock.patch.object(registry, "github_release", side_effect=lambda repo: {"repo": repo}) as release:
            result = registry.published_releases(rows)
        self.assertEqual(result["traefik"], {"repo": "traefik/traefik"})
        self.assertEqual(result["ghcr.io/duartesantos8/opengym-api"], result["ghcr.io/duartesantos8/opengym-web"])
        self.assertNotIn("unmapped-project", result)
        self.assertCountEqual(release.call_args_list, [mock.call("traefik/traefik"), mock.call("duartesantos8/opengym")])

    def test_github_release_rejects_prerelease(self):
        response = io.BytesIO(b'{"draft": false, "prerelease": true, "tag_name": "v3.8.0-rc3"}')
        with mock.patch.object(registry.urllib.request, "urlopen", return_value=response):
            result = registry.github_release("traefik/traefik")
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("tag", result)
