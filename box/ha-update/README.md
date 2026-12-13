# ha-update-restart

Restarts Home Assistant once for a staged update batch, only while the flat is empty, and checks the result. The agent that stages the updates arms a run; the box does the waiting, so no chat session has to stay open.

The run happens when all of these hold:

1. A run is armed (`/data/ha-update/armed.json`).
2. `zone.home` is `0` and has been for at least 10 minutes. A HA restart resets `last_changed`, so the 10 minutes count from the later of the last departure and the last HA start.
3. Nobody is heading home: every resident GPS fix (`device_tracker.of9p`, `device_tracker.kristine_iphone`, `device_tracker.claudias_iphone`) is more than 1.5 km from `zone.home` after subtracting its `gps_accuracy`. The distance check accepts fixes of any age, since the iPhones only report after a move of about 500 m. A tracker without a fix is skipped and is used as soon as it reports one. A closer fix can pass via Fitness if Home Assistant updated the tracker within the last 15 minutes, reported GPS accuracy is at most 50 m, and its uncertainty circle intersects the active `zone.fitness` while staying more than 25 m from the home coordinates.
4. No parcel is close: nothing in `sensor.parcel_aggregator_incoming_parcels` is `out_for_delivery`, or due today with `planned_from` within 60 minutes (an open window or a passed ETA counts as close). For an Amazon.de parcel still in transit with a whole-day estimate, use the actual time from the carrier's account listing when it has an Amazon delivery on the same day. An unreadable list blocks.

A restart takes arrival auto-unlock and the intercom down for 2-3 minutes, which is what gates 3 and 4 protect. `status` and `run --dry` print each gate's verdict, and every run JSON carries them under `gates`.

Then it checks the configuration (`check_config`), copies the compose file to `docker-compose.yaml.bak-ha-update-<stamp>`, tars `.storage` to `storage-backup-ha-update-<stamp>.tar.gz` (the last 5 of each are kept), stops HA with a 120 s grace period and recreates the container once. When HA answers it waits for AppDaemon's namespace restart plus 3 minutes, then verifies:

| Check | Pass |
| --- | --- |
| core | `RUNNING`, and the armed version if `--core` was given |
| repairs | none created since the restart, no `restart_required` left |
| z2m | `binary_sensor.zigbee2mqtt_bridge_connection_state` is `on` |
| AppDaemon | reconnected, apps re-initialised, no ERROR line after that |
| touched domains | every enabled config entry `loaded` |
| HA log | no ERROR/CRITICAL line from a touched domain |

If HA is not `RUNNING` 10 minutes after the recreate and the run was armed with `--core`, the rollback image is retagged to the compose image, `.storage` is restored from the tarball and HA is recreated again.

Each run writes `/data/ha-update/runs/<stamp>.json` and `last.json` and consumes the arm file, whatever the result. The Acer watch `agent-watch-ha-update-restart` reads those files: a pass only leaves a report, a failure sends a Signal message.

## Automatic Marketplace updates

The timer also runs with `--marketplace`. If no manual batch is armed, it checks for pending integration patch releases during the same empty-flat window. It honors skipped versions, pins, prereleases and local overrides. An update must match an enabled, loaded Marketplace integration; the current local files must match the installed upstream tag and the offered tag must contain a verifiable manifest and integration tree. Exact transitions listed in `MARKETPLACE_REVIEWED` use the same checks. Core, host, firmware and app updates have their own update flow.

The runner backs up integration files, installs the exact offered version, and compares the on-disk files and reported Marketplace version before one normal restart. It checks the maintenance window again before restarting. If it closes, the staged batch keeps priority at the next window. Interrupted installs resume verification of the same batch. A failed install is not retried automatically for the same version; a source-verification deferral is checked again after six hours or when the version changes.

`/data/ha-update/marketplace.json` reports pending decisions and attempted versions. Per-restart results identify the integrations changed and their backups under `/data/ha-update/marketplace-backups/`, retained for the last five batches. If files are restored after a rejected installation or failed configuration check, use the report to reconcile any version discrepancy in Marketplace before allowing another update.

To see the selection without installing anything, use `sudo ha-update-restart run --dry --marketplace` with no armed batch. To run the helper without collecting Marketplace updates, use `sudo ha-update-restart run`. The timer reads the service definition after `systemctl daemon-reload`.

## Host rounds

`arm --host` turns the batch into an OS round, run under the same gates: backups (compose, `.storage`, and the compose files of every `--project`), `apt-get update`, `full-upgrade` and `autoremove --purge` (Ubuntu keeps the running and the newest kernel, so the previous one stays in GRUB; log in `runs/<stamp>-apt.log`), `docker compose up -d` for the `--recreate` services and each `--project`, a clean HA stop, then a reboot. `ha-update-restart-boot.service` runs `post-boot` at the next boot: it waits for HA, restarts zigbee2mqtt when `mqtt` was recreated, and adds host checks to the usual ones: running kernel is the newest installed, no `reboot-required`, `apt-get -s full-upgrade` has nothing left (phased packages do not count), every container that ran before is running and not unhealthy, recreated services run the staged image, no dead Z-Wave node, every Kuma monitor up, Traefik answers for ha, ma, rethink and the Ziti router SNI, and no Traefik `ERR` since boot. A host round has no automatic rollback; the previous kernel is the fallback. `run --dry --host` shows the plan and runs every check against the running box.

```
sudo ha-update-restart arm --host --recreate mqtt,zwavejs2mqtt --project /data/opengym --touched mqtt,zwave_js --note "..."
```

SSH to the box rides Ziti, so it drops while Traefik or the ziti router restarts and during the reboot.

## Use

```
sudo ha-update-restart arm --touched gls,parcel_aggregator --note "GLS 2.0.1, Parcel Aggregator 3.0.0" \
    --session "claude --resume <id>"
sudo ha-update-restart arm --touched gls --core 2026.11.3 --rollback-image ha-rollback:2026.11.1
sudo ha-update-restart run --dry   # gates and every check against the running HA, changes nothing; works unarmed
sudo ha-update-restart status
sudo ha-update-restart inventory  # local maintenance inventory as JSON
```

`--touched` takes integration domains (the `custom_components/<domain>` folder name). Arming again replaces the armed batch. To disarm, `sudo rm /data/ha-update/armed.json`.

The inventory includes Home Assistant update entities and Marketplace decisions, running containers and their current Compose image references, Ubuntu package candidates and holds, and the armed batch. It reads local package and image metadata, so it leaves latest upstream Core and registry versions to a separate check. Any unreadable source appears under `errors` and makes the command exit nonzero. The inventory never arms maintenance or refreshes package metadata.

Before a dry run on staged but not yet loaded HACS updates, expect the repairs check to fail on their `restart_required` issues; that is the check working.

## Reviewed Core rollout

Install the reviewed `rooftop-core-rollout.json` in `/usr/local/share/ha-update/`.
Pre-pull the exact target digest and retain the original local image. Install and
test an Assist Auto Language version that supports both Core releases. Check the
candidate configuration in an isolated target container and make a verified
online recorder backup under `/data/ha-update/` before arming.

Write a root-controlled `/data/ha-update/core-preflight.json` with `result: "valid"`,
`candidate_image_id`, the SHA-256 values `compose_sha256` for the live Compose
file and `assist_sha256` for the checked integration's `__init__.py`,
`integrations_sha256` from calling `core_integrations_sha256` on the isolated
preflight copy's `custom_components`, and the absolute `recorder_receipt` path
to the recorder backup's `verified.json`.
The receipt identifies its sibling `home-assistant_v2.db` with `file`, `bytes`,
`schema`, and `quick_check: "ok"`.

`sudo ha-update-restart arm --core-rollout` refuses to replace queued work.
`run --dry` checks the armed plan without changing the running configuration.
The timer rechecks the receipt, original image and empty-flat gates, saves the
original Compose file and storage, and changes only the Core image. It verifies
the target image, Core version, Assist and normal post-restart checks. A failed
or interrupted rollout restores the previous Compose file, image and storage.
The verified recorder backup remains available for separate recovery if needed.

## Tests

```
python3 -m unittest discover -s box/ha-update/tests
```

## Install

```
sudo install -m 0755 ha-update-restart /usr/local/sbin/ha-update-restart
sudo install -m 0644 ha-update-restart.service ha-update-restart.timer ha-update-restart-boot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ha-update-restart.timer
sudo systemctl enable ha-update-restart-boot.service
```

Python 3 standard library on the host. The HA calls run inside the `homeassistant` container (its aiohttp) with the token of the `ha-mcp` container, so both containers must be running.

## Scheduled update review on Acer

The review collects Home Assistant update entities, running Compose images and Ubuntu's
cached APT candidates. It checks the registry digests for the configured image tags and
reads the stable Core release feed and official releases for explicitly mapped containers.
It records local builds, failed lookups, and known
compatibility pins explicitly. A configured tag check covers that release channel.
Checking a different release series or an integration with no update entity still needs
an upstream lookup.

The Acer timer checks four times daily. It calls the Signal agent's
`gpt-6.1-terra` review profile at low effort only when the evidence changes.
Signal can read `/srv/agent-spool/rooftop/.state/maintenance-review.json` on demand.
The model writes a review under the Signal agent's existing read-only profile. The
Rooftop timer installs eligible Marketplace patches. Use `arm --if-idle` for reviewed
maintenance batches. It checks for queued work and pending host verification under
the same lock as the timer.

Install the updated helper as above and install the registry checker on Rooftop:

```sh
sudo install -D -m 0644 registry_inventory.py /usr/local/lib/rooftop-maintenance/registry_inventory.py
```

On Acer, as the user already running the Rooftop read-only mirror:

```sh
install -D -m 0644 acer/review.py ~/.local/lib/rooftop-maintenance/review.py
install -D -m 0644 acer/rooftop-maintenance-review.service ~/.config/systemd/user/rooftop-maintenance-review.service
install -D -m 0644 acer/rooftop-maintenance-review.timer ~/.config/systemd/user/rooftop-maintenance-review.timer
systemctl --user daemon-reload
systemctl --user enable --now rooftop-maintenance-review.timer
systemctl --user start rooftop-maintenance-review.service
```

## Kitchen tablet updates

AppDaemon requests stable Kiosk Satellite updates on the kitchen OPPO Pad once Family
Room has been vacant for five minutes. It waits for the kiosk to reconnect, hold
mode to turn off and Assist to be idle. The app must be in the foreground, or the
screen must be off with Android reporting an unknown foreground app. Each release
gets at most two automatic attempts, spaced at least six hours apart.
AppDaemon checks the installed version after 15 minutes and logs if the result
is still unverified. For a release that stays pending, check the helper and tablet
before retrying from Home Assistant.

Acer starts the [app's bundled update helper](https://github.com/jxlarrea/kiosk-satellite/blob/2026.12.2/docs/updates.md#optional-update-helper)
through the existing `kitchen-tablet-link.service` ADB connection. The Acer timer
checks every minute and starts the helper again after a tablet or ADB restart.
The helper stays local to the tablet and Android verifies the update's signature.

Install these units on Acer as the user running the tablet link, from `box/ha-update`:

```sh
install -D -m 0644 acer/kitchen-tablet-update-helper.service ~/.config/systemd/user/kitchen-tablet-update-helper.service
install -D -m 0644 acer/kitchen-tablet-update-helper.timer ~/.config/systemd/user/kitchen-tablet-update-helper.timer
systemctl --user daemon-reload
systemctl --user enable --now kitchen-tablet-update-helper.timer
systemctl --user start kitchen-tablet-update-helper.service
adb -s 127.0.0.1:15557 shell 'content read --uri content://me.jxl.kiosk_satellite.update-helper/start | sh'
```

Check for `ready` from the last command and deploy AppDaemon using the repository
deploy script. Check `update.kitchen_tablet_update` after the next update window to
verify the installed release.

## Summer house nightly update

`acer/sommerhus_update.py` runs on the Acer (systemd user timer, every 15 minutes between 01:00 and 04:45 Copenhagen time) and updates the summer-house Home Assistant over its API. The token is read from `~/.config/sommerhus-update/token` (0600) and is never logged.

Gates, all must hold: window 01-05, at most one run per calendar day, `input_select.sommerhus_varme` was `Tom` for the whole last 2 h (history API), the fridge door did not open and the comfort temperature did not change in that time, and the pre-check is green. `sidste_aktivitet` is not used: the pump itself pushes whole-house power above 2500 W during frost heating, which would block cold winter nights.

Selection: `update.*` entities that are on, from hassio add-ons and HACS. Never OS, Supervisor, mqtt device firmware, prereleases, skipped versions or major jumps. Core only when the target patch number is at least 1, last, one per night. Mosquitto goes before Zigbee2MQTT, at most one of cloudflared/openziti per night. Skips and reasons go to the state file.

Flow: full backup `sommerhus-auto-*` (must exist with size > 0, last 5 kept), add-ons one at a time, HACS items then `check_config` and one restart, Core last, then a post-check for up to 15 min (API, Zigbee2MQTT bridge, the four room sensors, both heating automations, `climate.varmepumpe`). Any failure sends one Signal push with versions and backup id; nothing is rolled back.

HACS installs fail until the Marketplace warning is accepted once in the summer-house UI. Such items are skipped with a reason, reported in the push, and not retried for 7 days.

State: `/srv/agent-spool/rooftop/.state/sommerhus-update.json`. The agent-watch job `ha_update_restart_watch.py` alerts if `checked_at` is older than 26 h.

Flags: `--dry` (plan only, writes nothing), `--ignore-window`, `--now` (skip the time gates, still requires `Tom`), `--test-notify`.

```
install -D -m 0755 acer/sommerhus_update.py ~/.local/lib/sommerhus-update/sommerhus_update.py
install -D -m 0644 acer/sommerhus-update.service ~/.config/systemd/user/sommerhus-update.service
install -D -m 0644 acer/sommerhus-update.timer ~/.config/systemd/user/sommerhus-update.timer
systemctl --user daemon-reload
systemctl --user enable --now sommerhus-update.timer
```
