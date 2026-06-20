#!/usr/bin/env bash
#
# Installer for the Lic Pro Controller bridge on Arch Linux.
#
#   sudo ./install.sh [MAC]
#
# If MAC is omitted, it is taken from $PAD_MAC, or auto-detected from a
# currently-paired "Lic Pro Controller" via bluetoothctl.
#
set -euo pipefail

BIN_DST=/usr/local/bin/classic_switch_bridge.py
CONF_DIR=/etc/classic_switch_bridge
CONF_DST="$CONF_DIR/config.json"
UNIT_DST=/etc/systemd/system/switch-bridge.service

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$SCRIPT_DIR/src"

die() { echo "error: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo ./install.sh [MAC]"

# --- resolve controller MAC ---------------------------------------------------
MAC="${1:-${PAD_MAC:-}}"
if [ -z "$MAC" ]; then
  echo ">> No MAC given; looking for a paired 'Lic Pro Controller'..."
  MAC="$(bluetoothctl devices 2>/dev/null | awk '/Lic Pro Controller/{print $2; exit}')" || true
fi
[ -n "$MAC" ] || die "could not determine controller MAC.
Pair it first (hold SYNC, then in 'bluetoothctl': scan on / pair <MAC> / trust <MAC>),
then re-run:  sudo ./install.sh AA:BB:CC:DD:EE:FF"
echo ">> Using controller MAC: $MAC"

# --- dependencies -------------------------------------------------------------
if command -v pacman >/dev/null 2>&1; then
  echo ">> Installing dependencies (python-evdev, evtest)..."
  pacman -S --needed --noconfirm python-evdev evtest
else
  echo "!! pacman not found. Install the equivalents of 'python-evdev' and 'evtest' manually." >&2
fi

# --- install files ------------------------------------------------------------
echo ">> Installing bridge to $BIN_DST"
install -Dm755 "$SRC/classic_switch_bridge.py" "$BIN_DST"

echo ">> Installing config to $CONF_DST"
install -Dm644 "$SRC/config.json" "$CONF_DST"

echo ">> Installing service to $UNIT_DST"
sed "s|@PAD_MAC@|$MAC|g" "$SRC/switch-bridge.service.in" > "$UNIT_DST"
chmod 644 "$UNIT_DST"

# autoload hid-nintendo (harmless; helps genuine Pro Controllers too)
echo "hid-nintendo" > /etc/modules-load.d/hid-nintendo.conf

# --- enable -------------------------------------------------------------------
echo ">> Enabling service..."
systemctl daemon-reload
systemctl enable --now switch-bridge.service || true

cat <<EOF

Done.

  - Wake the controller (tap a button / SYNC) and it connects within ~5s.
  - Check it:        systemctl status switch-bridge
  - Live logs:       journalctl -u switch-bridge -f
  - Verify gamepad:  sudo evtest   (pick "Switch-Classic-Bridge")

In Dolphin: Controllers -> Configure -> Device = evdev/0/Switch-Classic-Bridge,
enable Background Input, then map the buttons.

If buttons/axes are wrong for your unit, recalibrate:
  sudo systemctl stop switch-bridge
  PAD_MAC=$MAC sudo -E python3 $BIN_DST --wizard   # or --spy
  sudo cp ~/.config/classic_switch_bridge.json $CONF_DST
  sudo systemctl start switch-bridge
EOF
