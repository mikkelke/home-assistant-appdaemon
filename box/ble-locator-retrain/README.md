# BleLocator weekly retrain

`scripts/ble_locator_retrain.py` retrains the BleLocator room model every Sunday night and puts the new
model live only if it is no worse than the live one. Its docstring has the rules. It runs as root on the box,
beside the recorder, the logs and the model file it reads and writes, at the lowest CPU and I/O priority.
When it keeps the live model, or cannot run, Mikkel gets one line of facts on his phone; a pass sends nothing.

## Install

From the repo root, on the box:

```
sudo install -d /usr/local/lib/ble-locator
sudo install -m 0644 scripts/ble_locator_retrain.py scripts/ble_locator_train.py /usr/local/lib/ble-locator/
sudo install -m 0644 box/ble-locator-retrain/ble-locator-retrain.service box/ble-locator-retrain/ble-locator-retrain.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ble-locator-retrain.timer
```

Python 3 with PyYAML on the host. The push uses the token of the `ha-mcp` container, so Docker must be running.

## Run by hand

```
sudo python3 /usr/local/lib/ble-locator/ble_locator_retrain.py --dry-run
sudo python3 /usr/local/lib/ble-locator/ble_locator_retrain.py --dry-run --model /data/appdaemon/apps/presence/ble_locator_model.2026-11-27.json
sudo systemctl start ble-locator-retrain.service
journalctl -u ble-locator-retrain.service -n 30
```

A dry run prints the per-subject table and what a real run would do, and changes and sends nothing. With
`--model` it retrains from an older copy of the model file, which shows a pass when the live model has no
new robot window.

## Tests

```
python3 -m unittest discover -s apps/presence/tests
```
