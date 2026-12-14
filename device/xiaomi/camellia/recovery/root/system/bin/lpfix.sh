#!/system/bin/bash
# lpfix.sh - runs automatically at TWRP boot (see init.recovery.service.rc).
#
# Give every liblp partition-group name its slot suffix ("_a" on metadata slot 0,
# "_b" on metadata slot 1) and re-seal the SHA-256 checksums.
#
# Why: this TWRP has no libsnapshot, so update_engine falls back to "overwrite the
# target partitions in place". That path renames every *_a partition to *_b and then
# deletes groups ending in "_b" to make room. When the metadata group has no slot
# suffix (e.g. "main" or "mediatek_dynamic_partitions"), nothing is deleted, and
# AddPartition("system_b") fails -> "Cannot add partition system_b to group ..." ->
# "Error applying update: 7 (ErrorCode::kInstallDeviceOpenError)".
#
# Idempotent: if the groups are already suffixed the script only logs and exits.
# Set LP_SUPER=/path/to/copy to run it against a file instead of the block device.
#
# Subcommands:
#   (none)      suffix groups and reseal (default, boot-time behaviour)
#   status      read-only: report each metadata copy's group names + state
#   --version

LOG=/tmp/lpfix.log
if ! { : >>"$LOG"; } 2>/dev/null; then LOG=/dev/null; fi
case "${1:-}" in
    status|--version|-V) ;;
    *) exec >>"$LOG" 2>&1 ;;
esac
log() { echo "[lpfix] $*"; }

LP_MODE="fix"
case "${1:-}" in
    status) LP_MODE="status" ;;
    --version|-V) echo "lpfix 1.1 (camellia)"; exit 0 ;;
esac

TMP=/tmp/lpfix
mkdir -p "$TMP"

# init starts this before recovery switches SELinux to permissive; block-device
# writes are denied while enforcing, so wait for (or ask for) permissive mode.
for try in {1..5}; do
    [ -e /sys/fs/selinux/enforce ] || break
    [ "$(cat /sys/fs/selinux/enforce 2>/dev/null)" = "0" ] && break
    echo 0 > /sys/fs/selinux/enforce 2>/dev/null
    sleep 1
done

u32() { od -An -tu4 -j "$2" -N 4 "$1" 2>/dev/null | tr -d ' \t\n'; }
h32() { od -An -tx4 -j "$2" -N 4 "$1" 2>/dev/null | tr -d ' \t\n'; }
hexstr() { dd if="$1" bs=1 skip="$2" count="$3" 2>/dev/null | sha256sum | cut -c1-64; }

# write 32 raw bytes from a hex digest
hex2bin() {
    local h="$1" o="" i d t
    for ((i = 0; i < 64; i += 2)); do
        d=$((16#${h:i:2}))
        printf -v t '%03o' "$d"
        o="$o\\0$t"
    done
    printf '%b' "$o"
}

# write a 36-byte, NUL-padded liblp name field
pad36() {
    local s="$1" i
    printf '%s' "$s"
    for ((i = ${#s}; i < 36; i++)); do printf '\0'; done
}

# ---------------------------------------------------------------- find super
SUPER=${LP_SUPER:-}
if [ -z "$SUPER" ]; then
    for try in {1..20}; do
        for c in /dev/block/by-name/super \
                 /dev/block/platform/bootdevice/by-name/super \
                 /dev/block/platform/mtk-msdc.0/by-name/super; do
            [ -e "$c" ] && { SUPER=$c; break 2; }
        done
        sleep 0.5
    done
fi
if [ -z "$SUPER" ] && [ -e /dev/block/sdc58 ]; then
    SUPER=/dev/block/sdc58
fi
[ -n "$SUPER" ] && [ -e "$SUPER" ] || { log "no super block device, nothing to do"; exit 0; }

# ---------------------------------------------------------------- geometry
dd if="$SUPER" of="$TMP/geom" bs=4096 skip=1 count=1 2>/dev/null
if [ "$(h32 "$TMP/geom" 0)" != "616c4467" ]; then
    log "no liblp geometry at +4096, not a dynamic-partition super - skip"
    exit 0
fi
MAX=$(u32 "$TMP/geom" 40)
SLOTS=$(u32 "$TMP/geom" 44)
if [ -z "$MAX" ] || [ -z "$SLOTS" ] || [ "$MAX" -lt 4096 ] || [ "$SLOTS" -lt 1 ]; then
    log "implausible geometry (max=$MAX slots=$SLOTS) - skip"
    exit 0
fi
log "super=$SUPER max_size=$MAX slots=$SLOTS selinux=$(cat /sys/fs/selinux/enforce 2>/dev/null)"

BASE=12288                       # 4096 reserved + 2 * 4096 geometry
TOTAL=$((BASE + MAX * SLOTS * 2))

# one rollback copy of the whole metadata area (274 KB on this device)
dd if="$SUPER" of="$TMP/backup.bin" bs=4096 count=$(((TOTAL + 4095) / 4096)) 2>/dev/null

CHANGED=0

patch_copy() {   # $1 = absolute offset, $2 = suffix, $3 = label
    local off="$1" sfx="$2" label="$3"
    local blob="$TMP/meta" hsz tsz p_off p_num p_es g_off g_num g_es
    local i name gidx entry newname dirty=0

    dd if="$SUPER" of="$blob" bs=1 skip="$off" count=512 2>/dev/null
    if [ "$(h32 "$blob" 0)" != "414c5030" ]; then
        log "$label: no metadata header - skip"
        return
    fi
    hsz=$(u32 "$blob" 8)
    tsz=$(u32 "$blob" 44)
    if [ -z "$hsz" ] || [ -z "$tsz" ] || [ "$hsz" -gt 4096 ] || [ "$tsz" -gt 1048576 ]; then
        log "$label: implausible sizes (header=$hsz tables=$tsz) - skip"
        return
    fi
    dd if="$SUPER" of="$blob" bs=1 skip="$off" count=$((hsz + tsz)) 2>/dev/null

    p_off=$(u32 "$blob" 80); p_num=$(u32 "$blob" 84); p_es=$(u32 "$blob" 88)
    g_off=$(u32 "$blob" 104); g_num=$(u32 "$blob" 108); g_es=$(u32 "$blob" 112)
    if [ -z "$g_es" ] || [ "$g_es" -lt 36 ] || [ "$g_num" -eq 0 ]; then
        log "$label: no group table - skip"
        return
    fi

    declare -A used=()
    for ((i = 0; i < p_num; i++)); do
        entry=$((hsz + p_off + i * p_es))
        name=$(dd if="$blob" bs=1 skip="$entry" count=36 2>/dev/null | tr -d '\000')
        case "$name" in
            *"$sfx") gidx=$(u32 "$blob" $((entry + 48))); used[$gidx]=1 ;;
        esac
    done

    if [ "$LP_MODE" = "status" ]; then
        for gidx in "${!used[@]}"; do
            entry=$((hsz + g_off + gidx * g_es))
            name=$(dd if="$blob" bs=1 skip="$entry" count=36 2>/dev/null | tr -d '\000')
            case "$name" in
                *"$sfx") st="ok-suffixed" ;;
                default|"") st="skip" ;;
                *) st="needs-fix" ;;
            esac
            log "$label: group '$name' $st"
        done
        return
    fi

    for gidx in "${!used[@]}"; do
        entry=$((hsz + g_off + gidx * g_es))
        name=$(dd if="$blob" bs=1 skip="$entry" count=36 2>/dev/null | tr -d '\000')
        case "$name" in
            "") continue ;;
            *"$sfx") log "$label: group '$name' already suffixed"; continue ;;
            default) log "$label: group 'default' cannot be renamed - skip"; continue ;;
        esac
        newname="${name}${sfx}"
        if [ ${#newname} -gt 36 ]; then newname="${name:0:34}${sfx}"; fi
        pad36 "$newname" | dd of="$blob" bs=1 seek="$entry" count=36 conv=notrunc 2>/dev/null
        log "$label: group '$name' -> '$newname'"
        dirty=1
    done

    [ "$dirty" -eq 1 ] || return

    # reseal: tables checksum, then header checksum over the header with it zeroed
    hex2bin "$(hexstr "$blob" "$hsz" "$tsz")" |
        dd of="$blob" bs=1 seek=48 count=32 conv=notrunc 2>/dev/null
    dd if=/dev/zero of="$TMP/z32" bs=32 count=1 2>/dev/null
    dd if="$TMP/z32" of="$blob" bs=1 seek=12 count=32 conv=notrunc 2>/dev/null
    hex2bin "$(hexstr "$blob" 0 "$hsz")" |
        dd of="$blob" bs=1 seek=12 count=32 conv=notrunc 2>/dev/null

    dd if="$blob" of="$SUPER" bs=1 seek="$off" count=$((hsz + tsz)) conv=notrunc 2>/dev/null
    CHANGED=1
}

for ((slot = 0; slot < SLOTS; slot++)); do
    sfx="_a"; [ "$slot" -eq 1 ] && sfx="_b"
    if [ "$slot" -gt 1 ]; then sfx="_$slot"; fi
    patch_copy $((BASE + MAX * slot)) "$sfx" "slot$slot primary"
    patch_copy $((BASE + MAX * SLOTS + MAX * slot)) "$sfx" "slot$slot backup"
done

[ "$CHANGED" -eq 1 ] || { log "metadata already correct, nothing to change"; exit 0; }

sync

# ---------------------------------------------------------------- verify
BAD=0
for ((slot = 0; slot < SLOTS; slot++)); do
    sfx="_a"; [ "$slot" -eq 1 ] && sfx="_b"
    if [ "$slot" -gt 1 ]; then sfx="_$slot"; fi
    for kind in primary backup; do
        if [ "$kind" = primary ]; then off=$((BASE + MAX * slot)); else off=$((BASE + MAX * SLOTS + MAX * slot)); fi
        blob="$TMP/meta"
        dd if="$SUPER" of="$blob" bs=1 skip="$off" count=512 2>/dev/null
        hsz=$(u32 "$blob" 8); tsz=$(u32 "$blob" 44)
        dd if="$SUPER" of="$blob" bs=1 skip="$off" count=$((hsz + tsz)) 2>/dev/null
        [ "$(hexstr "$blob" "$hsz" "$tsz")" = "$(od -An -tx1 -j 48 -N 32 "$blob" | tr -d ' \n')" ] || BAD=1
        for ((i = 0; i < $(u32 "$blob" 84); i++)); do
            entry=$((hsz + $(u32 "$blob" 80) + i * $(u32 "$blob" 88)))
            name=$(dd if="$blob" bs=1 skip="$entry" count=36 2>/dev/null | tr -d '\000')
            case "$name" in *"$sfx")
                gidx=$(u32 "$blob" $((entry + 48)))
                gentry=$((hsz + $(u32 "$blob" 104) + gidx * $(u32 "$blob" 112)))
                gname=$(dd if="$blob" bs=1 skip="$gentry" count=36 2>/dev/null | tr -d '\000')
                case "$gname" in *"$sfx") ;; *) BAD=1; log "verify $kind slot$slot: '$name' still in '$gname'";; esac
            ;; esac
        done
    done
done

if [ "$BAD" -eq 1 ]; then
    log "verification FAILED - restoring metadata backup"
    dd if="$TMP/backup.bin" of="$SUPER" bs=4096 conv=notrunc 2>/dev/null
    sync
    exit 1
fi

log "metadata repaired and verified"
sync
exit 0
