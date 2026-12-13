#!/bin/bash
export MSYS2_ARG_CONV_EXCL='*'
S=55izlnpbcaonayy5
adb -s $S devices
echo "=== PROPS ==="
adb -s $S shell 'getprop ro.twrp.version; getprop twrp.all.users.decrypted; getprop sys.usb.state; getprop sys.usb.config; getprop ro.boot.slot_suffix; getprop ro.build.fingerprint; getprop ro.hardware; getprop ro.product.device'
echo "=== USB ==="
adb -s $S shell 'ls -l /dev/mtp_usb /config/usb_gadget/g1/UDC 2>&1; cat /sys/class/udc/*/state 2>&1; getprop sys.usb.ffs.mtp.ready; getprop sys.usb.ffs.adb.ready'
echo "=== SERVICES ==="
adb -s $S shell 'getprop init.svc_mtpd; getprop init.svc_adbd; ps -A 2>/dev/null | grep -iE "mtp|adbd|ueventd|tee|keymaster"'
echo "=== MKE2FS ==="
adb -s $S shell 'ls -l /system/etc/mke2fs.conf; head -5 /system/etc/mke2fs.conf'
echo "=== MOUNTS ==="
adb -s $S shell 'df -h 2>&1 | head -30; echo ---; mount 2>&1 | grep -E "data|metadata|super|emmc" | head -20'
echo "=== PARTITIONS ==="
adb -s $S shell 'ls /dev/block/by-name/ 2>&1 | tr "\n" " "; echo'
echo "=== DISPLAY/TOUCH ==="
adb -s $S shell 'cat /sys/class/leds/lcd-backlight/brightness 2>&1; cat /sys/class/leds/lcd-backlight/max_brightness 2>&1; ls /sys/class/input/ 2>&1; getprop persist.twrp.touchscreen 2>&1; ls -l /dev/input/event* 2>&1'
echo "=== TEE/KEYMASTER ==="
adb -s $S shell 'ls -l /dev/tee* /dev/te* 2>&1 | head; getprop | grep -iE "tee|keymaster|gatekeeper|widevine"'
echo "=== PULL LOG ==="
adb -s $S pull /tmp/recovery.log work/live_recovery.log
adb -s $S shell 'ls -l /tmp/recovery.log; wc -l /tmp/recovery.log'
echo "=== DMSG ERRORS ==="
adb -s $S shell 'dmesg 2>&1 | grep -iE "error|fail" | tail -30'
