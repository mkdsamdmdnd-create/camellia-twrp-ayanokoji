#!/system/bin/sh
# nvt-touch-resume.sh - put the Novatek nt36672C touchscreen into normal
# reporting mode once the TWRP UI is up.
#
# Background: TWRP blanks the panel (lcd-backlight -> 0, fb0 blank) after its
# screen timeout expires, and on this device nothing unblanks it again, so the
# kernel's nvt_ts_resume() never runs.  The IC is left in wakeup-gesture mode
# ("nvt_ts_wakeup_gesture_report" in dmesg), normal touch reports stop and the
# screen looks dead until the next reboot - which is why the first boot into
# recovery responds to touch and a later one does not.
#
# twres/portrait.xml now forces tw_screen_timeout_secs=0 on the main page so
# the blanking does not happen at all.  This script is the second half of the
# fix: it performs one real blank -> unblank transition early in the boot,
# which runs nvt_ts_resume() (verified on device: "nvt_ts_resume 2824: start
# ... nvt_irq_enable enable=1 ... nvt_ts_resume 2863: end") and guarantees the
# IC is awake even if a previous session left it asleep.
LOG=/tmp/nvt-touch.log
FB=/sys/class/graphics/fb0/blank

case "${1:-}" in
	--version|-V)
		echo "nvt-touch-resume 1.1 (camellia)"
		exit 0
		;;
	--status)
		fb_val=$(cat "$FB" 2>/dev/null); [ -n "$fb_val" ] || { bl=$(cat /sys/class/leds/lcd-backlight/brightness 2>/dev/null); [ -n "$bl" ] && { [ "$bl" = "0" ] && fb_val="1(bl=0)" || fb_val="0(bl=$bl)"; } || fb_val="unknown"; }; irq_val=$(cat /proc/nvt_irq_control 2>/dev/null); [ -n "$irq_val" ] || irq_val="unknown"; echo "fb_blank=$fb_val irq_control=$irq_val"
		exit 0
		;;
esac

log() { echo "[$(date +%H:%M:%S)] $*" >> $LOG; }

log "start"
n=0
while [ ! -e $FB ] && [ $n -lt 30 ]; do
	sleep 1
	n=$((n + 1))
done
if [ ! -e $FB ]; then
	log "no $FB, nothing to do"
	exit 0
fi

# let the touch driver probe and TWRP draw the UI before the transition
sleep 10
log "forcing nvt_ts_resume via fb0 blank/unblank"
echo 1 > $FB
sleep 1
echo 0 > $FB
sleep 1
log "irq_control=$(cat /proc/nvt_irq_control 2>/dev/null) tp_info=$(cat /proc/nvt_tp_info 2>/dev/null)"
log "done"
