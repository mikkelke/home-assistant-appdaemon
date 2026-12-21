# Door passage shadow

Run from the repository root on Acer with Python 3.10 or later on Rooftop. This script uses the existing Rooftop SSH alias and reads Home Assistant Recorder in a single read-only snapshot. It generates no HA events and changes no person, room or device. A run re-evaluates the trailing window, so later evidence can revise a prior result. Do not sum overlapping reports.

```sh
ssh rooftop 'python3 - --hours 720' < scripts/presence_shadow.py
ssh rooftop 'python3 - --hours 24 --details' < scripts/presence_shadow.py
```

With --details, an optional --at ISO timestamp with UTC offset inside the window selects a retrospective occupancy lookup. Only outside excludes a resident. Unknown and a possible visitor block inference by elimination. Never use this report to establish safe vacancy. DoorEntry already uses BLE and Wi-Fi, so agreement is not an independent accuracy test. A phone left at home, a missed contact or someone crossing alongside an identified resident can fool both sources.

A named passage needs a unique matching contact, a close, and a distinct person transition. The arrival search starts two minutes early and both directions wait up to 15 minutes. A second candidate sharing the same transition makes both uncertain. An unattributed opening or a lost source cuts the history. The lookup stays uncertain during an opening. The timeline uses opening time as the crossing estimate and includes one preceding record for continuity. Its event timestamps are Unix milliseconds. The report window start and end are Unix seconds. Detailed output is private and is never logged by the timer.

Install after review on Acer, then compare the journal against a fresh replay. Run `systemctl --user disable --now presence-shadow.timer` to stop sampling. No HA or AppDaemon restart is required.

```sh
install -Dm600 scripts/presence_shadow.py ~/.local/lib/presence-shadow/presence_shadow.py
install -m644 box/presence-shadow/presence-shadow.service box/presence-shadow/presence-shadow.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now presence-shadow.timer
systemctl --user start presence-shadow.service
journalctl --user -u presence-shadow.service -n 8
```
