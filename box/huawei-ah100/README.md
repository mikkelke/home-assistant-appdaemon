# Huawei AH100 setup replies

`v0.3.0-setup-replies.patch` paces the CH100's unit, clock and profile commands. The session waits for the matching unit reply (`0x02`) before writing the clock, then for the clock reply (`0x08`) before writing the profile (`0x09`). A missing reply adds at most 0.5 seconds after its GATT write returns. The existing BLE write timeout applies to the write itself.

The notification callback sets the event directly, including when a reply arrives inside the GATT write. The existing write lock keeps the setup sequence together. Sleep releases the wait, and each write checks the wake ID and connection. Session teardown cancels the waiter. A graceful profile switch still lets an awake manual-profile weighing finish.

The base is upstream `v0.3.0` at `e8a2d3c5e46323cd52cc4431dc90c6e721f0f81e`. Upstream PR #2 adds an HCI trace tool under `tools/diagnostics/`. [Release](https://github.com/frankbrg/huawei-ah100/releases/tag/v0.3.0) · [PR #2 files](https://github.com/frankbrg/huawei-ah100/pull/2/files)

## Test on a clean upstream checkout

Set `scale_patch` to the absolute path of this patch. From the upstream checkout at `v0.3.0`, use Python 3.14 and the upstream `requirements-dev.txt` dependencies.

```sh
git apply --check "$scale_patch"
git apply "$scale_patch"
python -m pytest -q
```

The session tests exercise immediate replies, missing replies, late replies across two wakes, graceful stop and forced teardown. The coordinator tests exercise the normal reply path with real session processing.

## Stage and verify on Rooftop

After the AppDaemon repo PR merges, use `mktemp -d` to make a staging directory outside any Git worktree. Copy the installed `custom_components/huawei_ah100/session.py` into that directory at the same relative path. From the staging directory, apply the runtime hunk. Both the pristine release and the 25 November copy with `Timing:` diagnostics accept it directly.

```sh
target=custom_components/huawei_ah100/session.py
git apply --check --include="$target" "$scale_patch"
git apply --include="$target" "$scale_patch"
test "$(grep -c SETUP_REPLY_TIMEOUT_SECONDS "$target")" -eq 2
git apply --reverse --check --include="$target" "$scale_patch"
```

Back up the installed file, then install the verified staged copy at the same path under the HA config directory. Include `huawei_ah100` in the maintenance batch and check that its config entry loads after the HA restart. HACS replaces custom component files on update. For a new release, check upstream for equivalent pacing and revalidate the patch against the new source before staging. [HA restart procedure](../ha-update/README.md)

For the first physical check, use a claimed weighing on the local Bluetooth adapter. Identify it by `connected ... via BleakClientBlueZDBus`. Check the unit and clock replies, a fresh decoded `0x0E` and exactly one saved measurement on that wake. Record weight-only and full-composition results separately. An ESPHome success verifies the proxy path. Acceptance is ten ordinary first-attempt weighings with one fresh result apiece, including at least three via the local Bluetooth adapter before removing the timing logs. Check that unclaimed weighings are still excluded from the profile. A local-adapter wake with both replies in order and no result calls for investigating the next protocol step.

To roll back, stage the backed-up file or reverse the source hunk on the matching patched version, then use the same restart procedure.
