#!/system/bin/sh
# nvt_touch_wake_watch.sh (enhanced)
# Zero-fork backlight brightness monitor to detect screen wake and re-kick touch driver.

FB_BLANK=/sys/class/graphics/fb0/blank
BACKLIGHT=/sys/class/leds/lcd-backlight/brightness

sleep 2

prev=""
[ -r "$BACKLIGHT" ] && read -r prev < "$BACKLIGHT" 2>/dev/null

while true; do
    sleep 0.05
    cur=""
    [ -r "$BACKLIGHT" ] && read -r cur < "$BACKLIGHT" 2>/dev/null

    if [ "$prev" = "0" ] && [ -n "$cur" ] && [ "$cur" != "0" ]; then
        log -t nvt_touch_wake "Screen woke (backlight > 0), re-kicking touch driver"
        echo 4 > "$FB_BLANK"
        sleep 0.03
        echo 0 > "$FB_BLANK"
    fi
    prev="$cur"
done
