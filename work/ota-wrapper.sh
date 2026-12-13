#!/system/bin/sh
# TWRP runs /system/bin/update_engine_sideload as a child process. This
# wrapper frees a stale finished Virtual A/B merge first, then hands over
# to the real binary. Without it, a zip install after a merge that finished
# in recovery stops at "An update is already in progress".
/system/bin/ota-cleanup
exec /system/bin/update_engine_sideload.bin "$@"
