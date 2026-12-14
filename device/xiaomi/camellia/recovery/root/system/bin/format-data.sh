#!/system/bin/sh
# Format /data (userdata) at block level so it works even when the partition
# is FBE/metadata-encrypted and TWRP's own wipe (DATAMEDIA) refuses to touch it
# or dm-default-key still holds the underlying block device open.
# Also drops the FBE key material on the metadata partition so Android
# re-initialises encryption on the next boot instead of reusing stale keys.
PATH=/sbin:/system/bin:/system/xbin:$PATH
export PATH

LOG=/tmp/format-data.log
: >"$LOG"

say() {
    echo "$*"
    echo "$*" >>"$LOG"
}

# Tell the TWRP GUI how far we are (0-100). The GUI reads progress=N lines.
progress() {
    echo "progress=$1"
}

run_logged() {
    out=$("$@" 2>&1)
    rc=$?
    if [ -n "$out" ]; then
        printf '%s\n' "$out"
        printf '%s\n' "$out" >>"$LOG"
    fi
    return $rc
}

case "${1:-}" in
    --version|-V)
        echo "format-data 1.1 (camellia)"
        exit 0
        ;;
esac

say "=== format-data start ==="

# Read-only subcommands --------------------------------------------------------
case "${1:-}" in
    --version|-V)
        say "format-data 1.1 (camellia)"
        exit 0
        ;;
    dry-run|check)
        # Report what would be formatted without touching anything.
        for dev in /dev/block/by-name/userdata /dev/block/by-name/metadata; do
            if [ -e "$dev" ]; then
                real=$(readlink -f "$dev" 2>/dev/null); [ -n "$real" ] || real="$dev"
                sz=$(blockdev --getsize64 "$dev" 2>/dev/null || echo '?')
                say "i:present $dev -> $real size_bytes=$sz"
            else
                say "i:missing $dev"
            fi
        done
        for mp in userdata metadata; do
            if grep -q " $mp " /proc/mounts 2>/dev/null || grep -q "/$mp " /proc/mounts 2>/dev/null; then
                say "i:mounted /$mp"
            fi
        done
        exit 0
        ;;
esac

USERDATA=/dev/block/by-name/userdata
METADATA=/dev/block/by-name/metadata

if [ ! -e "$USERDATA" ]; then
    say "E:userdata device not found: $USERDATA"
    exit 1
fi

real_ud=$(readlink -f "$USERDATA" 2>/dev/null)
[ -n "$real_ud" ] || real_ud="$USERDATA"
ud_base=${real_ud##*/}
say "userdata=$USERDATA ($real_ud)"
progress 10

# Unmount any active /data or emulated storage mounts first (deepest first).
for mp in $(awk '$2 ~ /^\/(storage|sdcard|data)(\/|$)/ {print $2}' /proc/mounts 2>/dev/null | sort -r); do
    say "Unmounting $mp"
    umount "$mp" 2>/dev/null || umount -l "$mp" 2>/dev/null || true
done

progress 30
# Tear down any device-mapper device (e.g. dm-6 / userdata from metadata
# encryption) claiming userdata, otherwise make_f2fs fails with EBUSY.
removed_dms=""
for slave in /sys/block/dm-*/slaves/"$ud_base"; do
    [ -e "$slave" ] || continue
    dm_dir=${slave%/slaves/*}
    dm_dev=${dm_dir##*/}
    dm_name=$(cat "$dm_dir/dm/name" 2>/dev/null)
    if [ -n "$dm_name" ]; then
        say "Removing dm device $dm_name ($dm_dev)"
        i=0
        while [ "$i" -lt 5 ]; do
            if run_logged dmremove "$dm_name"; then
                break
            fi
            i=$((i + 1))
            usleep 200000 2>/dev/null || sleep 1
        done
        if [ -e "$slave" ]; then
            say "E:dm device $dm_name still holding $ud_base"
            exit 1
        fi
        [ -L "/dev/block/mapper/$dm_name" ] && rm -f "/dev/block/mapper/$dm_name"
        removed_dms="$removed_dms $dm_dev"
    fi
done

progress 45
# Remove FBE key material from the metadata partition.
if [ -e "$METADATA" ]; then
    real_mt=$(readlink -f "$METADATA" 2>/dev/null)
    [ -n "$real_mt" ] || real_mt="$METADATA"
    mt_mnt=$(awk -v d1="$METADATA" -v d2="$real_mt" '$1 == d1 || $1 == d2 {print $2; exit}' /proc/mounts 2>/dev/null)
    did_mount=0
    if [ -z "$mt_mnt" ]; then
        mt_mnt=/tmp/fmt_mt
        mkdir -p "$mt_mnt"
        if mount "$METADATA" "$mt_mnt" 2>/dev/null; then
            did_mount=1
        else
            mt_mnt=""
            say "W:could not mount metadata ($METADATA)"
        fi
    fi
    if [ -n "$mt_mnt" ]; then
        if [ -e "$mt_mnt/vold/metadata_encryption" ]; then
            say "Removing $mt_mnt/vold/metadata_encryption"
            rm -rf "$mt_mnt/vold/metadata_encryption"
        fi
        sync
        if [ "$did_mount" = 1 ]; then
            umount "$mt_mnt" 2>/dev/null || true
        fi
    fi
fi

# Format userdata as f2fs with Android options (-g android), matching fstab.
progress 60
say "Formatting $real_ud as f2fs..."
run_logged make_f2fs -f -g android -l userdata "$real_ud"
rc=$?
say "make_f2fs rc=$rc"
if [ "$rc" -ne 0 ]; then
    say "=== format-data end rc=$rc ==="
    exit "$rc"
fi

progress 80
if command -v sload_f2fs >/dev/null 2>&1; then
    run_logged sload_f2fs -t /data "$real_ud"
    s_rc=$?
    say "sload_f2fs rc=$s_rc"
    if [ "$s_rc" -ne 0 ]; then
        say "=== format-data end rc=$s_rc ==="
        exit "$s_rc"
    fi
fi

progress 90
mkdir -p /tmp/fmt_data
if mount -t f2fs "$real_ud" /tmp/fmt_data 2>/dev/null; then
    mkdir -p /tmp/fmt_data/media/0
    chown 1023:1023 /tmp/fmt_data/media /tmp/fmt_data/media/0 2>/dev/null || true
    chmod 0770 /tmp/fmt_data/media /tmp/fmt_data/media/0 2>/dev/null || true
    sync
    umount /tmp/fmt_data 2>/dev/null || true
    say "Verified f2fs mount and /data/media/0"
else
    say "W:post-format mount check failed"
fi
rmdir /tmp/fmt_data 2>/dev/null || true

# Point any removed dm-* path (e.g. /dev/block/dm-6) at the raw userdata node
# for the remainder of this recovery session so TWRP's cached
# Decrypted_Block_Device mounts cleanly without requiring a reboot.
for dm_dev in $removed_dms; do
    [ -e "/dev/block/$dm_dev" ] || ln -sf "$real_ud" "/dev/block/$dm_dev"
done

# Mount /data back with fstab options so internal storage is immediately usable.
mount -t f2fs -o rw,nosuid,nodev,noatime,discard,noflush_merge,fsync_mode=nobarrier,reserve_root=134217,resgid=1065,inlinecrypt "$real_ud" /data 2>/dev/null \
    || mount -t f2fs "$real_ud" /data 2>/dev/null \
    || say "W:could not remount /data"

sync
say "=== format-data end rc=0 ==="
exit 0
