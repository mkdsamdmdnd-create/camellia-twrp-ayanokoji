#!/usr/bin/env bash
# Flash a TWRP image to boot_a, make slot A active, reboot and wait for recovery.
#
#   ./work/flash_recovery.sh ../TWRP-lpfix.img
#
# Slot B is not usable for TWRP on this device (any TWRP image bootloops there),
# slot A is where recovery was working, so this always targets boot_a.
set -euo pipefail
IMG="${1:?usage: flash_recovery.sh <image>}"
export MSYS2_ARG_CONV_EXCL='*'

fastboot devices
echo "--- current slot before ---"
fastboot getvar current-slot 2>&1 | tail -2

echo "--- set active slot a ---"
fastboot --set-active=a 2>&1 | tail -2 || fastboot set_active a 2>&1 | tail -2

echo "--- flash boot_a $(basename "$IMG") ---"
fastboot flash boot_a "$IMG" 2>&1 | tail -4

echo "--- current slot after ---"
fastboot getvar current-slot 2>&1 | tail -2

echo "--- reboot ---"
fastboot reboot 2>&1 | tail -2

for i in $(seq 1 45); do
	s=$(adb get-state 2>/dev/null || true)
	if [ -n "$s" ]; then
		echo "adb state=$s after $((i * 2))s"
		break
	fi
	sleep 2
done
adb devices
