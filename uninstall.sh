#!/usr/bin/env bash
#
# Uninstaller for the Lic Pro Controller bridge.
#   sudo ./uninstall.sh
#
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo ./uninstall.sh" >&2; exit 1; }

systemctl disable --now switch-bridge.service 2>/dev/null || true
rm -f /etc/systemd/system/switch-bridge.service
systemctl daemon-reload

rm -f /usr/local/bin/classic_switch_bridge.py
rm -rf /etc/classic_switch_bridge
rm -f /etc/modules-load.d/hid-nintendo.conf

echo "Removed bridge, service, and config."
echo "Note: the controller's Bluetooth pairing is untouched."
echo "      Remove it with: bluetoothctl remove <MAC>"
