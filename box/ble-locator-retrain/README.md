# BleLocator weekly retrain

`scripts/ble_locator_retrain.py` retrains the BleLocator room model every Sunday night and puts the new
model live only if it is no worse than the live one. Its docstring has the rules. It runs on Acer as a user
timer: the fit and the replays run there, and everything on the rooftop box goes over `ssh rooftop` as root
through `sudo -n`: the reads, two small scripts that pick the recorder rows and the readings log's tail, the swap
of the model file and the push. When it keeps the live model, or cannot run, Mikkel gets one line of facts on
his phone; a pass sends nothing. A pass writes the model file and its backup on the box and waits for
AppDaemon to log `model of <date> loaded`.

The job is light (about six minutes at the lowest priority), so it runs straight from the timer like the
other user timers on Acer rather than through `~/offload/bin/job.py`.

## Install

From the repo root, on Acer. Needs key-based `ssh rooftop` to a user with passwordless `sudo` (the box is
reached the same way by `rooftop-maintenance-review`), and Python 3 with PyYAML on Acer and on the box.

```
install -D -m 0644 -t ~/.local/lib/ble-locator scripts/ble_locator_retrain.py scripts/ble_locator_train.py
install -D -m 0644 -t ~/.config/systemd/user box/ble-locator-retrain/ble-locator-retrain.service box/ble-locator-retrain/ble-locator-retrain.timer
systemctl --user daemon-reload
systemctl --user enable --now ble-locator-retrain.timer
```

## Run by hand

```
python3 scripts/ble_locator_retrain.py --dry-run
python3 scripts/ble_locator_retrain.py --dry-run --model /data/appdaemon/apps/presence/ble_locator_model.2026-11-27.json
systemctl --user start ble-locator-retrain.service
journalctl --user -u ble-locator-retrain.service -n 30
```

A dry run prints the per-subject table and what a real run would do, and changes and sends nothing. With
`--model` (a path on the box) it retrains from an older copy of the model file, which shows a pass when the live
model has no new robot window.

## Tests

```
python3 -m unittest discover -s apps/presence/tests
```
