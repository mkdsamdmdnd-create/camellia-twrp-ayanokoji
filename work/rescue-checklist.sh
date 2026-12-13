#!/system/bin/sh
# rescue-checklist.sh - read-only rescue triage for the camellia phone.
# Prints, in order: slot info, vbmeta flags, OTA state, super free space,
# DM devices. Writes nothing. Exit 0 always (report only), 1 if a tool is
# missing so the caller knows the report is incomplete.
#
#   rescue-checklist.sh          full report
#   rescue-checklist.sh --short  slot + vbmeta + ota only
PATH=/sbin:/system/bin:/system/xbin:$PATH
export PATH

SHORT=0
case "${1:-}" in
    --short) SHORT=1 ;;
    --version|-V) echo "rescue-checklist 1.1 (camellia)"; exit 0 ;;
esac

missing=0
echo "=== camellia rescue checklist ==="
if [ -x /system/bin/twrp-tools.sh ]; then
    sh /system/bin/twrp-tools.sh slot-info 2>&1 || missing=1
    sh /system/bin/twrp-tools.sh vbmeta-status active 2>&1 || missing=1
    sh /system/bin/twrp-tools.sh ota-status 2>&1 || missing=1
else
    echo "twrp-tools.sh missing"; missing=1
fi
if [ "$SHORT" = 0 ]; then
    if [ -x /system/bin/twrp-tools.sh ]; then
        sh /system/bin/twrp-tools.sh free-space 2>&1 || missing=1
        sh /system/bin/twrp-tools.sh dm-list 2>&1 || missing=1
    fi
    if [ -x /system/bin/vbmeta-flash.sh ]; then
        sh /system/bin/vbmeta-flash.sh status 2>&1 || true
    fi
    if [ -x /system/bin/lpfix.sh ]; then
        sh /system/bin/lpfix.sh status 2>&1 || true
    fi
fi
echo "=== end (missing=$missing) ==="
exit $missing
