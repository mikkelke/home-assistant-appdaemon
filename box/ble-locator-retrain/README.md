# BleLocator weekly retrain

`scripts/ble_locator_retrain.py` retrains the BleLocator room model every Sunday night and puts the new
model live only if it is no worse than the live one. Its docstring has the rules. It runs on Acer as a user
timer and reaches the rooftop box over `ssh rooftop` as root through `sudo -n`. When it keeps the live model, or
cannot run, Mikkel gets one line of facts on Signal through Acer's notifier (`~/offload/jobs/agent-watch`); a
pass sends nothing.

The job is light (a real run on Acer on 2026-12-16 took 77 s), so it runs straight from the timer rather than
through `~/offload/bin/job.py`.

## Install

From the repo root, on Acer. Needs key-based `ssh rooftop` to a user with passwordless `sudo` (the box is
reached the same way by `rooftop-maintenance-review`), and Python 3 with PyYAML on Acer (the box runs only stdlib scripts).

```
install -D -m 0644 -t ~/.local/lib/ble-locator scripts/ble_locator_retrain.py scripts/ble_locator_train.py
install -D -m 0644 -t ~/.config/systemd/user box/ble-locator-retrain/ble-locator-retrain.service box/ble-locator-retrain/ble-locator-retrain.timer
systemctl --user daemon-reload
systemctl --user enable --now ble-locator-retrain.timer
systemctl --user start ble-locator-retrain.service
```

The last line is the first run; check it with `journalctl` below and the AppDaemon log on the box.

## Run by hand

```
python3 scripts/ble_locator_retrain.py --dry-run
systemctl --user start ble-locator-retrain.service
journalctl --user -u ble-locator-retrain.service -n 30
```

A dry run prints the per-subject table and what a real run would do, and changes and sends nothing.
