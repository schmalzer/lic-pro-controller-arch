# Lic Pro Controller on Linux

Make a **PowerA wireless Switch controller** — the kind that shows up over
Bluetooth as **`Lic Pro Controller`** — work as a normal gamepad on Linux
(Arch and derivatives). Tested driving **Dolphin**, and works anywhere that
reads a standard evdev/SDL joystick (Steam, RetroArch, etc.).

> **TL;DR:** these PowerA pads have no kernel driver and BlueZ can't build a
> gamepad from them, so this project runs a small userspace bridge that reads
> the controller's raw Bluetooth HID and re-emits it as a virtual gamepad. A
> systemd service runs it automatically.

---

## Why this is needed

Out of the box, a `Lic Pro Controller` does **not** become a usable gamepad on
Linux:

- The kernel's `hid-nintendo` driver **won't bind** it.
- BlueZ pairs and reports `Connected: yes`, and its `input` plugin grabs the
  controller's L2CAP HID channels — but fails to produce a working device.
- Net result: **no `/dev/input/js0`**, nothing in `/proc/bus/input/devices`,
  no `dmesg` activity. Dolphin/Steam/`evtest` see nothing.

## How it works

`classic_switch_bridge.py` (originally by **carlip** — see [CREDITS](#credits)):

1. Opens the controller's **raw Bluetooth L2CAP HID channels** directly
   (PSM `0x11` control + `0x13` interrupt).
2. Parses the HID input reports using a byte/bit map (`config.json`).
3. Re-emits them as a **virtual `uinput` gamepad** named
   `Switch-Classic-Bridge`, which every app reads normally.

It needs **root** (raw L2CAP sockets + `uinput`) and runs continuously; the
included systemd unit handles starting it and retrying until the controller is
awake.

---

## Install (Arch Linux)

```sh
# 1. Pair the controller first
#    Hold the SYNC button until the LEDs scroll, then:
bluetoothctl
#   power on
#   scan on              # wait for "Lic Pro Controller"
#   pair  <MAC>
#   trust <MAC>
#   connect <MAC>
#   exit

# 2. Install (auto-detects the paired controller's MAC)
git clone https://github.com/schmalzer/lic-pro-controller-arch.git
cd lic-pro-controller-arch
sudo ./install.sh
#   ...or pass the MAC explicitly:  sudo ./install.sh AA:BB:CC:DD:EE:FF
```

The installer:
- installs deps (`python-evdev`, `evtest`),
- puts the bridge in `/usr/local/bin/`, config in `/etc/classic_switch_bridge/`,
- generates and enables `switch-bridge.service` with your MAC,
- sets `hid-nintendo` to autoload (harmless).

**Uninstall:** `sudo ./uninstall.sh`

### Dependencies
- `python-evdev` (the only thing the script imports)
- `evtest` (optional, for verifying input)

Non-Arch distros: install the equivalents (Debian/Ubuntu:
`python3-evdev evtest`) and run the steps in `install.sh` by hand — only the
package-manager line is Arch-specific.

---

## Usage

With the service installed, just **power on and tap a button**; the bridge
connects within ~5s and `Switch-Classic-Bridge` appears.

**In Dolphin:** Controllers → Port 1 → Configure → Device =
`evdev/0/Switch-Classic-Bridge`, enable **Background Input**, then map buttons.

### Run manually (no service)
```sh
PAD_MAC=<MAC> sudo -E python3 /usr/local/bin/classic_switch_bridge.py
```

### Service management
```sh
systemctl status switch-bridge
journalctl -u switch-bridge -f
sudo systemctl stop switch-bridge      # pause
sudo systemctl disable switch-bridge   # stop auto-start
```

---

## Calibration (if buttons/axes are wrong)

The bundled `config.json` matched the author's unit. If yours differs:

```sh
sudo systemctl stop switch-bridge

# Interactive remap (writes ~/.config/classic_switch_bridge.json):
PAD_MAC=<MAC> sudo -E python3 /usr/local/bin/classic_switch_bridge.py --wizard

# ...or inspect raw reports to see which byte/bit each button toggles:
PAD_MAC=<MAC> sudo -E python3 /usr/local/bin/classic_switch_bridge.py --spy

# Install the new map and restart:
sudo cp ~/.config/classic_switch_bridge.json /etc/classic_switch_bridge/config.json
sudo systemctl start switch-bridge
```

PRs adding verified `config.json` profiles for other PowerA models are welcome.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Connection refused` (errno 111) on connect | BlueZ is holding the HID channels. `sudo bluetoothctl disconnect <MAC>` and restart the service. If persistent, add `DisablePlugins=input` under `[General]` in `/etc/bluetooth/main.conf` and `sudo systemctl restart bluetooth` (disables BT keyboards/mice). |
| Service `inactive`/looping restarts | Controller is asleep — tap a button, wait ~5s. Retries are expected (`Restart=always`, `StartLimitIntervalSec=0`). |
| `no input packets received` | Controller asleep; tap SYNC and relaunch. |
| Buttons/axes wrong or dead | Recalibrate with `--wizard` / `--spy` (see above). |
| Verify the virtual pad | `sudo evtest` → pick `Switch-Classic-Bridge`, press buttons. |

---

## Repository layout

```
.
├── install.sh                     # Arch installer (auto-detects MAC)
├── uninstall.sh
└── src/
    ├── classic_switch_bridge.py   # the bridge (supports --spy / --wizard)
    ├── config.json                # button/axis map
    └── switch-bridge.service.in   # systemd unit template (@PAD_MAC@)
```

---

## Credits

The core bridge (`classic_switch_bridge.py`) was written by **carlip** and
published in the Linux Mint forums thread *"[SOLVED] Lic Pro Controller"*. This
repository packages that work for Arch Linux with an installer and a systemd
service, plus documentation.

If you are carlip and would like different attribution, licensing, or removal,
please open an issue.

## License

MIT — see [LICENSE](LICENSE). Applies to the packaging/installer/docs in this
repo; the original bridge remains the work of its author (see Credits).
