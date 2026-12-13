#!/bin/bash
export MSYS2_ARG_CONV_EXCL='*'
S=55izlnpbcaonayy5
adb -s $S reboot bootloader
sleep 7
fastboot -s $S devices
fastboot -s $S getvar current-slot 2>&1
fastboot -s $S set_active a 2>&1
fastboot -s $S reboot recovery 2>&1
sleep 12
adb -s $S shell 'getprop ro.twrp.version; getprop ro.boot.slot_suffix; getprop sys.usb.state; ls -l /system/etc/mke2fs.conf; grep -c "Failed to start usb driver" /tmp/recovery.log 2>/dev/null; echo grep-mtp-done'
adb -s $S pull /tmp/recovery.log work/live_slot_a.log
echo DONE_A
