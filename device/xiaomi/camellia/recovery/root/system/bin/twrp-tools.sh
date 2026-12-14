#!/system/bin/sh
# twrp-tools.sh - recovery utility helpers wired into TWRP Advanced/Reboot UI.
#
# Subcommands:
#   backup-imei               Back up NVRAM/persist/calibration partitions + SHA-256
#   export-logs               Bundle all recovery/custom logs + dmesg/getprop/mounts
#   disable-vbmeta <a|b|...>  Set dm-verity + AVB disable flags (0x3) on a slot's vbmeta*
#   vbmeta-status [a|b]       Print AVB flags of vbmeta*/slot (read-only)
#   slot-info                 Print active/inactive slot and bootdevice (read-only)
#   ota-status                Print Virtual A/B merge state byte (read-only)
#   free-space                Print free space of storage + super gaps (read-only)
#   dm-list                   List device-mapper devices via dmctl (read-only)
#   versions                  Print versions of bundled camellia tools (read-only)
#   slot-switch <a|b> [--dry-run]  Report active slot and target boot devs; with
#                                --dry-run writes nothing. Without it, refuses
#                                unless TT_ALLOW_SLOT_SWITCH=1 (TWRP owns slots;
#                                this tool must never silently change them).
PATH=/sbin:/system/bin:/system/xbin:$PATH
export PATH

LOG=/tmp/twrp-tools.log
ROOT="${TT_ROOT:-}"
BYNAME="$ROOT/dev/block/by-name"

say() {
    echo "$*"
    echo "$*" >>"$LOG" 2>/dev/null
}

# Tell the TWRP GUI how far we are (0-100). The GUI reads progress=N lines.
progress() {
    echo "progress=$1"
}

die() {
    say "E:$*"
    exit 1
}

hex() {
    dd if="$1" bs=1 skip="$2" count="$3" 2>/dev/null | od -An -v -t x1 | tr -d ' \n'
}

is_mounted() {
    grep -q " $1 " /proc/mounts 2>/dev/null
}

pick_dest() {
    prefix="$1"
    allow_tmp="${2:-0}"
    stamp=$(date +%Y%m%d-%H%M%S 2>/dev/null || echo "now")
    base=""
    if [ -d "$ROOT/sdcard1" ] && is_mounted "$ROOT/sdcard1"; then
        base="$ROOT/sdcard1/TWRP"
    elif [ -d "$ROOT/sdcard" ] && is_mounted "$ROOT/data"; then
        base="$ROOT/sdcard/TWRP"
    elif [ -d "$ROOT/sdcard1" ] && [ -n "$ROOT" ]; then
        base="$ROOT/sdcard1/TWRP"
    elif [ "$allow_tmp" = 1 ]; then
        base="$ROOT/tmp/TWRP"
    else
        die "no writable storage mounted (/sdcard1 or /data)"
    fi
    dest="$base/$prefix-$stamp"
    mkdir -p "$dest" || die "cannot create $dest"
    echo "$dest"
}

cmd_backup_imei() {
    dest=$(pick_dest "IMEI-Backup" 0) || exit 1
    say "Backing up critical partitions to $dest"
    parts="nvram nvdata nvcfg protect1 protect2 persist persistbak proinfo seccfg sec1 efuse devinfo para misc"
    sums="$dest/sha256sums.txt"
    : >"$sums"
    count=0
    total=0
    for p in $parts; do
        [ -e "$BYNAME/$p" ] && total=$((total + 1))
    done
    progress 5
    for p in $parts; do
        dev="$BYNAME/$p"
        if [ ! -e "$dev" ]; then
            say "skip $p (not present)"
            continue
        fi
        out="$dest/$p.img"
        dd if="$dev" of="$out" bs=4096 2>/dev/null || die "dd failed for $p"
        sz=$(wc -c <"$out" | tr -d ' ')
        h=$(sha256sum "$out" | cut -c1-64)
        printf '%s  %s.img\n' "$h" "$p" >>"$sums"
        say "ok   $p ($sz bytes)"
        count=$((count + 1))
        [ "$total" -gt 0 ] && progress $((5 + (count * 90) / total))
    done
    sync
    [ "$count" -gt 0 ] || die "no critical partitions found"
    (cd "$dest" && sha256sum -c sha256sums.txt >/dev/null 2>&1) || die "backup checksum verification failed"
    say "Done: $count partitions backed up & verified in $dest"
}

cmd_export_logs() {
    dest=$(pick_dest "Logs" 1) || exit 1
    say "Exporting logs to $dest"
    progress 10
    copied=0
    for f in /tmp/recovery.log /tmp/format-data.log /tmp/lpfix.log /tmp/nvt-touch.log /tmp/vbmeta-flash.log /tmp/twrp-tools.log /tmp/partdoc.log /tmp/partial-flash.log; do
        if [ -f "$f" ]; then
            cp -f "$f" "$dest/" && copied=$((copied + 1))
        fi
    done
    progress 55
    if [ -d /tmp/lpmeta ]; then
        mkdir -p "$dest/lpmeta"
        cp -f /tmp/lpmeta/*.log "$dest/lpmeta/" 2>/dev/null || true
    fi
    dmesg >"$dest/dmesg.txt" 2>/dev/null || true
    getprop >"$dest/getprop.txt" 2>/dev/null || true
    cat /proc/mounts >"$dest/mounts.txt" 2>/dev/null || true
    ls -la /dev/block/by-name /dev/block/mapper >"$dest/blockdevs.txt" 2>/dev/null || true
    if command -v lpmeta >/dev/null 2>&1; then
        lpmeta info >"$dest/lpmeta-info.txt" 2>&1 || true
        lpmeta free >>"$dest/lpmeta-info.txt" 2>&1 || true
    fi
    progress 90
    sync
    say "Done: exported $copied log files + system diagnostics to $dest"
}

cmd_vbmeta_status() {
    arg="${1:-active}"
    cur=$(getprop ro.boot.slot_suffix 2>/dev/null)
    [ -n "$cur" ] || cur="_a"
    case "$arg" in
        a|_a|A) sfx="_a" ;;
        b|_b|B) sfx="_b" ;;
        active) sfx="$cur" ;;
        inactive) [ "$cur" = "_a" ] && sfx="_b" || sfx="_a" ;;
        *) die "unknown slot '$arg'" ;;
    esac
    say "vbmeta status slot $sfx"
    for base in vbmeta vbmeta_system vbmeta_vendor; do
        dev="$BYNAME/${base}${sfx}"
        if [ ! -e "$dev" ]; then say "skip ${base}${sfx} (missing)"; continue; fi
        hdr="/tmp/tt_vb_hdr.$$"; dd if="$dev" of="$hdr" bs=256 count=1 2>/dev/null || { say "E:cannot read ${base}${sfx}"; continue; }
        if [ "$(hex "$hdr" 0 4)" != "41564230" ]; then say "skip ${base}${sfx} (no AVB0 magic)"; rm -f "$hdr"; continue; fi
        flags=$((0x$(hex "$hdr" 120 4)))
        alg=$((0x$(hex "$hdr" 28 4)))
        rm -f "$hdr"
        say "ok   ${base}${sfx} flags=$flags hashtree_disabled=$((flags & 1)) verification_disabled=$(((flags >> 1) & 1)) alg=$alg"
    done
}

cmd_slot_info() {
    cur=$(getprop ro.boot.slot_suffix 2>/dev/null); [ -n "$cur" ] || cur=_a
    other=_b; [ "$cur" = "_b" ] && other=_a
    say "active slot suffix: $cur"
    say "inactive slot suffix: $other"
    say "ro.boot.slot: $(getprop ro.boot.slot 2>/dev/null)"
    say "sys.boot.reason: $(getprop sys.boot.reason 2>/dev/null)"
    for s in _a _b; do
        for b in boot vbmeta dtbo; do
            dev="$BYNAME/$b$s"
            if [ -e "$dev" ]; then say "present $b$s $dev"; else say "missing $b$s"; fi
        done
    done
}

cmd_ota_status() {
    mnt="$ROOT/metadata"
    state=0
    # state file is protobuf: tag 8 (field 1 varint) then state byte
    if [ -r "$mnt/ota/state" ]; then
        state=$(od -An -tu1 -j1 -N1 "$mnt/ota/state" 2>/dev/null | tr -d ' \n'); [ -z "$state" ] && state=0
    fi
    case "$state" in
        0) lbl=None ;; 1) lbl=Initiated ;; 2) lbl=Unverified ;; 3) lbl=Merging ;;
        4) lbl=MergeNeedsReboot ;; 5) lbl=MergeCompleted ;; 6) lbl=MergeFailed ;; 7) lbl=Cancelled ;;
        *) lbl=unknown ;;
    esac
    say "OTA state: $state ($lbl)"
}

cmd_free_space() {
    say "Storage free space:"
    df -k / 2>/dev/null | tail -n +2 | while read -r fs sz used avail pct mp; do say "  $mp free=${avail}KiB total=${sz}KiB"; done || true
    seen_mp=" "
    for cand in "$ROOT/sdcard1" "$ROOT/data" "$ROOT/sdcard"; do
        [ -d "$cand" ] || continue
        line=$(df -k "$cand" 2>/dev/null | tail -n +2 | head -n 1) || continue
        [ -n "$line" ] || continue
        set -- $line
        avail="$4"; mp="$6"
        case "$seen_mp" in *" $mp "*) continue ;; esac
        seen_mp="${seen_mp}${mp} "
        say "  $mp free=${avail}KiB"
    done
    if command -v lpmeta >/dev/null 2>&1; then
        lpmeta free 2>&1 | while IFS= read -r l; do say "  $l"; done || true
    fi
}

cmd_dm_list() {
    if command -v dmctl >/dev/null 2>&1; then
        dmctl list 2>&1 | while IFS= read -r l; do say "  $l"; done || true
        c=$(dmctl count 2>/dev/null || echo '?')
        say "dm devices: $c"
    elif [ -e /proc/modules ]; then
        say "dmctl not available; /sys/block dm nodes:"
        for d in "$ROOT/sys/block/dm-"*; do [ -e "$d" ] && say "  $(basename "$d")"; done
    else
        say "dmctl not available"
    fi
}

cmd_versions() {
    for t in payload_tool dmctl dmremove; do
        if command -v "$t" >/dev/null 2>&1; then say "ok   $t: $("$t" --version 2>/dev/null | head -n 1)"; else say "skip $t (not found)"; fi
    done
    for s in vbmeta-flash.sh format-data.sh partial-flash ota-cleanup lpfix.sh; do
        if [ -x "$ROOT/system/bin/$s" ]; then say "ok   $s: $(sh "$ROOT/system/bin/$s" --version 2>/dev/null | head -n 1)"; else say "skip $s"; fi
    done
}

cmd_slot_switch() {
    tgt="${1:-}"; dry="${2:-}"
    case "$tgt" in a|_a|A) sfx=_a ;; b|_b|B) sfx=_b ;; *) die "slot-switch needs a or b" ;; esac
    cur=$(getprop ro.boot.slot_suffix 2>/dev/null); [ -n "$cur" ] || cur=_a
    say "active slot: $cur target: $sfx dry-run=${dry:-no}"
    for b in boot vbmeta dtbo; do
        dev="$BYNAME/$b$sfx"
        if [ -e "$dev" ]; then say "present $b$sfx $dev"; else say "missing $b$sfx"; fi
    done
    if [ "$dry" = "--dry-run" ]; then say "dry-run: no slot change made"; return 0; fi
    if [ "${TT_ALLOW_SLOT_SWITCH:-0}" != "1" ]; then
        die "refusing to switch slots: TWRP owns slot selection. Re-run with --dry-run to inspect, or set TT_ALLOW_SLOT_SWITCH=1 explicitly."
    fi
    say "slot switch acknowledged but not performed by this script (use TWRP Reboot menu)"
}

cmd_disable_vbmeta() {
    arg="${1:-active}"
    cur=$(getprop ro.boot.slot_suffix 2>/dev/null)
    [ -n "$cur" ] || cur="_a"
    case "$arg" in
        a|_a|A) sfx="_a" ;;
        b|_b|B) sfx="_b" ;;
        active) sfx="$cur" ;;
        inactive) [ "$cur" = "_a" ] && sfx="_b" || sfx="_a" ;;
        *) die "unknown slot '$arg'" ;;
    esac

    [ -x /system/bin/vbmeta-flash.sh ] || die "vbmeta-flash.sh not installed"
    work="/tmp/tt_vb.$$"
    rm -rf "$work"
    mkdir -p "$work" || die "cannot create $work"

    say "Disabling AVB/dm-verity on slot $sfx"
    progress 10
    step=10
    for base in vbmeta vbmeta_system vbmeta_vendor; do
        dev="$BYNAME/${base}${sfx}"
        [ -e "$dev" ] || { say "skip ${base}${sfx} (missing)"; continue; }
        dd if="$dev" of="$work/hdr" bs=256 count=1 2>/dev/null || { rm -rf "$work"; die "cannot read $dev"; }
        if [ "$(hex "$work/hdr" 0 4)" != "41564230" ]; then
            say "skip ${base}${sfx} (no AVB0 magic)"
            continue
        fi
        flags=$((0x$(hex "$work/hdr" 120 4)))
        if [ "$((flags & 3))" -eq 3 ]; then
            say "ok   ${base}${sfx} already disabled (flags=$flags)"
            continue
        fi
        auth_sz=$((0x$(hex "$work/hdr" 12 8)))
        aux_sz=$((0x$(hex "$work/hdr" 20 8)))
        img_sz=$((256 + auth_sz + aux_sz))
        dd if="$dev" of="$work/${base}.img" bs=1 count="$img_sz" 2>/dev/null || { rm -rf "$work"; die "cannot read $dev"; }
        VB_ROOT="$ROOT" VB_SLOT="$sfx" /system/bin/vbmeta-flash.sh "/$base" "$work" "${base}.img" 0 \
            || { rm -rf "$work"; die "vbmeta-flash.sh failed on ${base}${sfx}"; }
        step=$((step + 25))
        progress "$step"
    done
    rm -rf "$work"
    say "Done: slot $sfx vbmeta verification disabled"
}

: >"$LOG" 2>/dev/null
cmd="${1:-}"
[ -n "$cmd" ] || die "usage: twrp-tools.sh <backup-imei|export-logs|disable-vbmeta [slot]|vbmeta-status [slot]|slot-info|ota-status|free-space|dm-list|versions|slot-switch <a|b> [--dry-run]>"
shift
case "$cmd" in
    backup-imei)    cmd_backup_imei ;;
    export-logs)    cmd_export_logs ;;
    disable-vbmeta) cmd_disable_vbmeta "${1:-active}" ;;
    vbmeta-status)  cmd_vbmeta_status "${1:-active}" ;;
    slot-info)      cmd_slot_info ;;
    ota-status)     cmd_ota_status ;;
    free-space)     cmd_free_space ;;
    dm-list)        cmd_dm_list ;;
    versions)       cmd_versions ;;
    slot-switch)    cmd_slot_switch "${1:-}" "${2:-}" ;;
    *) die "unknown command '$cmd'" ;;
esac
