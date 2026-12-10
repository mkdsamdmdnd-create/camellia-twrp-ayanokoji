#!/usr/bin/env bash
# Capture Novatek touch state across two consecutive boots into TWRP.
#   ./work/touch_probe.sh 2
set -uo pipefail
export MSYS2_ARG_CONV_EXCL='*'
OUT="${1:-2}"
T=C:/Users/awank/AppData/Local/Temp/twrpi

wait_recovery() {
	local i
	for i in $(seq 1 60); do
		if [ "$(adb get-state 2>/dev/null)" = "recovery" ]; then
			sleep 5
			return 0
		fi
		sleep 2
	done
	return 1
}

dump() {
	local tag="$1"
	{
		echo "### $tag"
		adb shell "echo pidof=\$(pidof recovery)"
		adb shell "echo irqctl=[\$(cat /proc/nvt_irq_control 2>&1)]"
		adb shell "echo gesture=[\$(cat /proc/nvt_gesture_mode 2>&1)]"
		adb shell "echo tpid=[\$(cat /proc/nvt_tp_info 2>&1)]"
		adb shell "echo irqline=[\$(grep -i nvt /proc/interrupts 2>&1)]"
		adb shell "echo gesture_lines=\$(dmesg | grep -c 'irq/52-NVT-ts')"
		adb shell "echo last_nvt=\$(dmesg | grep -E 'NVT-ts|irq/52' | tail -1)"
		adb shell "echo evdev=[\$(grep -A1 'Name=\"NVT' /proc/bus/input/devices | tr '\n' ' ')]"
	} 2>&1
}

i=1
while [ "$i" -le "$OUT" ]; do
	if [ "$i" -gt 1 ]; then
		adb reboot recovery
		sleep 5
	fi
	if ! wait_recovery; then
		echo "### boot $i: no recovery adb"
		exit 1
	fi
	dump "boot $i" | tee -a "$T/touch_state.txt"
	i=$((i + 1))
done
