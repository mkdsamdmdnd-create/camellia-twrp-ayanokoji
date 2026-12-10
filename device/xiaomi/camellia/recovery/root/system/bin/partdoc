#!/system/bin/bash
# partdoc - Universal Partition Doctor, Corruption Recovery & Smart Mount System
#
# Subcommands:
#   scan | audit                    Full read-only GPT/liblp/FS/AVB/IO health report
#   diagnose <target>               Detailed forensic probe (SBs, flags, geometry)
#   mount <target> [mp] [mode]      Smart mount (auto|rw|ro|noload|salvage fallback)
#   mount-slot <a|b> [prefix]       Map & mount slot A or B super partitions via dmctl
#   mount-all                       Mount all physical + active/cross-slot partitions
#   umount-all                      Cleanly unmount rescue/dynamic/persist mounts
#   sync-slot-dm [auto|restore]     Bridge broken super DM nodes to healthy slot (ro)
#   boot-sync                       Boot helper: auto-bridge broken slot DM nodes
#   repair <target> [mode]          Progressive repair (safe|deep|rebuild)
#   repair-all [safe|deep]          Audit and repair all fixable corruptions
#   unshare <target>                Remove ext4 shared_blocks dedupe for RW access
#   rebuild-journal <target>        Strip and recreate a corrupt ext4 journal
#   fix-gpt [sda|sdb|sdc|all]       Verify/repair GPT headers & backup tables
#   emergency-snapshot              Back up GPT, super liblp & critical partitions
#
# Targets: data, metadata, persist, protect1/protect_f, protect2/protect_s,
#   nvdata, nvcfg, sdcard1, usb_otg, system[_a|_b], system_ext[_a|_b],
#   vendor[_a|_b], product[_a|_b], super, gpt, vbmeta, or /dev/block/...
set -u
PATH=/sbin:/system/bin:/system/xbin:$PATH
export PATH

ROOT="${PD_ROOT:-}"
BYNAME="$ROOT/dev/block/by-name"
MAPPER="$ROOT/dev/block/mapper"
LOG="${PD_LOG:-$ROOT/tmp/partdoc.log}"
mkdir -p "$(dirname "$LOG")" "$ROOT/tmp/partdoc" 2>/dev/null || true

log()  { printf '%s\n' "$*" | tee -a "$LOG"; }
info() { printf '  %s\n' "$*" | tee -a "$LOG"; }
warn() { printf 'WARN: %s\n' "$*" | tee -a "$LOG"; }
err()  { printf 'ERR:  %s\n' "$*" | tee -a "$LOG"; }
die()  { err "$*"; exit 1; }

run_logged() {
    "$@" 2>&1 | tee -a "$LOG"
    return "${PIPESTATUS[0]}"
}

# ---- little-endian / hex readers (avoid assuming GNU extensions) ----
hex_at() {   # <dev> <byte_off> <len>
    dd if="$1" bs=1 skip="$2" count="$3" 2>/dev/null | od -An -v -t x1 | tr -d ' \t\n'
}

le16() {
    local h
    h=$(hex_at "$1" "$2" 2)
    [ "${#h}" = 4 ] || { echo 0; return; }
    echo $(( 16#${h:2:2}${h:0:2} ))
}

le32() {
    local h
    h=$(hex_at "$1" "$2" 4)
    [ "${#h}" = 8 ] || { echo 0; return; }
    echo $(( 16#${h:6:2}${h:4:2}${h:2:2}${h:0:2} ))
}

le64() {
    local lo hi
    lo=$(le32 "$1" "$2")
    hi=$(le32 "$1" $(($2 + 4)))
    echo $((lo + hi * 4294967296))
}

be32() {
    local h
    h=$(hex_at "$1" "$2" 4)
    [ "${#h}" = 8 ] || { echo 0; return; }
    echo $(( 16#$h ))
}

# Size of a block device in bytes.  A dm node that was just created - or one
# that reuses a kernel minor from an earlier removed mapping - can report 0 or
# the stale size of the previous user of that minor until its bdev is fully
# set up (seen after Format Data recycled the userdata minor).  sysfs reads
# the live gendisk and is never stale, so prefer it, and retry briefly while
# blockdev still reports nothing.
dev_sysfs_bytes() {   # <dev> -> bytes on stdout; non-zero exit if unavailable
    local d r n s mm maj min
    d=$(readlink -f "$1" 2>/dev/null) || d=$1
    n=${d##*/}
    s=""
    # /sys/dev/block/<major>:<minor> is the only sysfs path that covers both
    # whole disks and partitions (/sys/block only lists whole disks).
    mm=$(stat -c '%t:%T' "$d" 2>/dev/null) || mm=""
    case "$mm" in
        *:*)
            maj=$(( 16#${mm%%:*} ))
            min=$(( 16#${mm##*:} ))
            s=$(cat "/sys/dev/block/$maj:$min/size" 2>/dev/null) || s=""
            ;;
    esac
    if [ -z "$s" ] && [ -n "$n" ]; then
        s=$(cat "/sys/block/$n/size" 2>/dev/null) || s=""
    fi
    case "$s" in ''|*[!0-9]*) return 1 ;; esac
    echo $((s * 512))
}

dev_bytes() {
    local d=$1 b=0 s="" i=0
    if [ -b "$d" ]; then
        b=$(blockdev --getsize64 "$d" 2>/dev/null || echo 0)
        s=$(dev_sysfs_bytes "$d" 2>/dev/null) || s=""
        if [ -n "$s" ] && [ "$s" -gt 0 ] && [ "$s" != "${b:-0}" ]; then
            b=$s
        fi
        while [ "${b:-0}" -le 0 ] && [ "$i" -lt 5 ]; do
            i=$((i + 1))
            sleep 0.02 2>/dev/null || :
            b=$(blockdev --getsize64 "$d" 2>/dev/null || echo 0)
            s=$(dev_sysfs_bytes "$d" 2>/dev/null) || s=""
            if [ -n "$s" ] && [ "$s" -gt 0 ]; then b=$s; fi
        done
    elif [ -f "$d" ]; then
        b=$(stat -c %s "$d" 2>/dev/null || echo 0)
    fi
    case "$b" in ''|*[!0-9]*) b=0 ;; esac
    echo "${b:-0}"
}

pick_rescue_dir() {
    local label=$1 stamp
    stamp=$(date +%Y%m%d-%H%M%S 2>/dev/null || echo "now")
    if [ -d "$ROOT/sdcard1" ] && grep -q " $ROOT/sdcard1 " /proc/mounts 2>/dev/null; then
        echo "$ROOT/sdcard1/TWRP/$label-$stamp"
    elif [ -d "$ROOT/sdcard" ] && grep -q " $ROOT/data " /proc/mounts 2>/dev/null; then
        echo "$ROOT/sdcard/TWRP/$label-$stamp"
    elif [ -n "$ROOT" ] && [ -d "$ROOT/sdcard1" ]; then
        echo "$ROOT/sdcard1/TWRP/$label-$stamp"
    else
        echo ""
    fi
}

snapshot_dev() {   # <dev> <label> [max_bytes_if_huge]
    local dev=$1 label=$2 cap=${3:-67108864} sz dir out bs cnt
    sz=$(dev_bytes "$dev")
    [ "$sz" -gt 0 ] || return 0
    dir=$(pick_rescue_dir "PartDoc-Rescue")
    if [ -z "$dir" ]; then
        dir="$ROOT/tmp/partdoc/rescue"
    fi
    mkdir -p "$dir" 2>/dev/null || return 0
    out="$dir/${label}.img"
    if [ "$sz" -le "$cap" ]; then
        dd if="$dev" of="$out" bs=4096 2>/dev/null && sync
    else
        cnt=$((cap / 4096))
        [ "$cnt" -gt 0 ] || cnt=4096
        out="$dir/${label}.head.img"
        dd if="$dev" of="$out" bs=4096 count="$cnt" 2>/dev/null && sync
    fi
    [ -s "$out" ] && info "snapshot saved: $out ($(dev_bytes "$out") bytes)"
    return 0
}

is_mounted_dev() {
    local dev=$1 real
    real=$(readlink -f "$dev" 2>/dev/null || echo "$dev")
    awk -v d="$dev" -v r="$real" '($1==d || $1==r){found=1; exit} END{exit !found}' /proc/mounts 2>/dev/null
}

dev_mountpoint() {
    local dev=$1 real
    real=$(readlink -f "$dev" 2>/dev/null || echo "$dev")
    awk -v d="$dev" -v r="$real" '($1==d || $1==r){print $2; exit}' /proc/mounts 2>/dev/null
}

mp_is_mounted() {
    awk -v m="$1" '$2==m{found=1; exit} END{exit !found}' /proc/mounts 2>/dev/null
}

unmount_target() {
    local dev=$1 real mp
    real=$(readlink -f "$dev" 2>/dev/null || echo "$dev")
    while :; do
        mp=$(dev_mountpoint "$dev")
        [ -z "$mp" ] && break
        umount "$mp" 2>/dev/null || umount -l "$mp" 2>/dev/null || break
    done
    # Also tear down any idle dm holder wrapping userdata if target is sdc59
    if [ "$dev" = "$BYNAME/userdata" ] || [ "$real" = "$BYNAME/userdata" ]; then
        if [ -e "$MAPPER/userdata" ] && ! is_mounted_dev "$MAPPER/userdata"; then
            dmremove userdata >/dev/null 2>&1 || true
        fi
    fi
}

slot_suffix_active() {
    local s
    s=$(getprop ro.boot.slot_suffix 2>/dev/null || true)
    case "$s" in
        _b|b|B) echo "_b" ;;
        *) echo "_a" ;;
    esac
}

slot_suffix_other() {
    [ "$(slot_suffix_active)" = "_a" ] && echo "_b" || echo "_a"
}

slot_idx_for_sfx() {
    [ "$1" = "_b" ] && echo 1 || echo 0
}

# ---- target resolution -> DEV, FSTYPE_HINT, DEF_MP, CLASS ----
# CLASS: raw_critical | rebuildable | dynamic | data | external | meta_infra
resolve_target() {
    local t=$1
    t="${t#/}"
    RES_DEV=""; RES_HINT=""; RES_MP=""; RES_CLASS=""; RES_LABEL="$t"
    case "$t" in
        data|userdata)
            if [ -e "$MAPPER/userdata" ]; then RES_DEV="$MAPPER/userdata"; else RES_DEV="$BYNAME/userdata"; fi
            RES_HINT="f2fs"; RES_MP="$ROOT/data"; RES_CLASS="data" ;;
        metadata)
            RES_DEV="$BYNAME/metadata"; RES_HINT="ext4"; RES_MP="$ROOT/metadata"; RES_CLASS="rebuildable" ;;
        persist)
            RES_DEV="$BYNAME/persist"; RES_HINT="ext4"; RES_MP="$ROOT/persist"; RES_CLASS="persist" ;;
        protect1|protect_f)
            RES_DEV="$BYNAME/protect1"; RES_HINT="ext4"; RES_MP="$ROOT/protect_f"; RES_CLASS="rebuildable" ;;
        protect2|protect_s)
            RES_DEV="$BYNAME/protect2"; RES_HINT="ext4"; RES_MP="$ROOT/protect_s"; RES_CLASS="rebuildable" ;;
        nvdata)
            RES_DEV="$BYNAME/nvdata"; RES_HINT="ext4"; RES_MP="$ROOT/nvdata"; RES_CLASS="rebuildable" ;;
        nvcfg)
            RES_DEV="$BYNAME/nvcfg"; RES_HINT="ext4"; RES_MP="$ROOT/nvcfg"; RES_CLASS="rebuildable" ;;
        sdcard1|sdcard)
            if [ -e "$ROOT/dev/block/mmcblk0p1" ]; then RES_DEV="$ROOT/dev/block/mmcblk0p1"
            else RES_DEV="$ROOT/dev/block/mmcblk0"; fi
            RES_HINT="vfat"; RES_MP="$ROOT/sdcard1"; RES_CLASS="external" ;;
        usb_otg|usbotg|usb)
            if [ -e "$ROOT/dev/block/sda1" ]; then RES_DEV="$ROOT/dev/block/sda1"
            elif [ -e "$ROOT/dev/block/sdd1" ]; then RES_DEV="$ROOT/dev/block/sdd1"
            else RES_DEV="$ROOT/dev/block/sdd"; fi
            RES_HINT="vfat"; RES_MP="$ROOT/usb_otg"; RES_CLASS="external" ;;
        system|system_root|system_a|system_b|system_ext|system_ext_a|system_ext_b|vendor|vendor_a|vendor_b|product|product_a|product_b)
            local base="$t" sfx
            case "$base" in
                system_root) base="system"; sfx=$(slot_suffix_active) ;;
                *_a) sfx="_a"; base="${base%_a}" ;;
                *_b) sfx="_b"; base="${base%_b}" ;;
                *) sfx=$(slot_suffix_active) ;;
            esac
            RES_LABEL="${base}${sfx}"
            RES_DEV="$MAPPER/${base}${sfx}"
            RES_HINT="ext4"
            case "$base" in
                system) RES_MP="$ROOT/system_root" ;;
                *) RES_MP="$ROOT/$base" ;;
            esac
            RES_CLASS="dynamic" ;;
        super)
            RES_DEV="$BYNAME/super"; RES_HINT="liblp"; RES_MP=""; RES_CLASS="meta_infra" ;;
        gpt)
            RES_DEV="$ROOT/dev/block/sdc"; RES_HINT="gpt"; RES_MP=""; RES_CLASS="meta_infra" ;;
        vbmeta|vbmeta_a|vbmeta_b)
            RES_DEV="$BYNAME/$t"; RES_HINT="avb"; RES_MP=""; RES_CLASS="meta_infra" ;;
        *)
            if [ -e "/$t" ]; then
                RES_DEV="/$t"; RES_HINT="auto"; RES_MP="$ROOT/mnt/partdoc/$(basename "$t")"; RES_CLASS="external"
            elif [ -e "$BYNAME/$t" ]; then
                RES_DEV="$BYNAME/$t"; RES_HINT="auto"; RES_MP="$ROOT/mnt/partdoc/$t"; RES_CLASS="external"
            elif [ -e "$MAPPER/$t" ]; then
                RES_DEV="$MAPPER/$t"; RES_HINT="auto"; RES_MP="$ROOT/mnt/partdoc/$t"; RES_CLASS="dynamic"
            else
                return 1
            fi ;;
    esac
    return 0
}

run_lpmeta() {
    local lpmeta_bin
    lpmeta_bin=$(command -v lpmeta 2>/dev/null || echo /system/bin/lpmeta)
    bash "$lpmeta_bin" "$@"
}

# ---- Map a dynamic logical partition live via lpmeta + dmctl ----
ensure_dm_mapped() {   # <name_with_slot> [ro|rw]
    local pname=$1 mode=${2:-rw} sfx="_a" slot=0 extents=""
    case "$pname" in
        *_b) sfx="_b"; slot=1 ;;
        *_a) sfx="_a"; slot=0 ;;
    esac
    if [ -e "$MAPPER/$pname" ] && [ -e "$(readlink -f "$MAPPER/$pname" 2>/dev/null || echo /nope)" ]; then
        if [ -z "$ROOT" ] && command -v dmctl >/dev/null 2>&1; then
            # Check if existing DM device size matches metadata size
            local want_sec=0 cur_bytes=0
            extents=$(LP_SLOT="$slot" run_lpmeta dm-args "$pname" 2>/dev/null) || return 1
            local line
            for line in $extents; do
                want_sec=$((want_sec + ${line##*:}))
            done
            cur_bytes=$(dev_bytes "$MAPPER/$pname")
            if [ "$cur_bytes" -eq "$((want_sec * 512))" ]; then
                echo "$(readlink -f "$MAPPER/$pname")"
                return 0
            fi
            is_mounted_dev "$MAPPER/$pname" && { echo "$(readlink -f "$MAPPER/$pname")"; return 0; }
            # Preserve valid bridged cross-slot mapping (size differs from native slot)
            probe_dev "$MAPPER/$pname" fast >/dev/null 2>&1 || true
            case "$PRB_STATE" in
                HEALTHY|SHARED_BLOCKS_RO|MOUNTED)
                    echo "$(readlink -f "$MAPPER/$pname")"
                    return 0 ;;
            esac
        else
            echo "$(readlink -f "$MAPPER/$pname")"
            return 0
        fi
    fi
    command -v dmctl >/dev/null 2>&1 || return 1
    [ -z "$ROOT" ] || return 1
    extents=$(LP_SLOT="$slot" run_lpmeta dm-args "$pname" 2>/dev/null) || return 1
    # shellcheck disable=SC2086
    dmctl map "$pname" "$mode" $extents 2>/dev/null || return 1
    return 0
}

# ---- Raw superblock / filesystem forensics (sets PRB_*) ----
probe_dev() {
    local dev=$1 fast=${2:-0} sz
    PRB_FS="unknown"; PRB_STATE="UNKNOWN"; PRB_DETAIL=""; PRB_BDEV="$dev"
    PRB_BSIZE=0; PRB_FS_BLOCKS=0; PRB_DEV_BLOCKS=0; PRB_BACKUP_SB=""; PRB_EXT4_FLAGS=""

    [ -e "$dev" ] || { PRB_STATE="MISSING_DEV"; PRB_DETAIL="device node absent"; return 1; }
    sz=$(dev_bytes "$dev")
    if [ "${sz:-0}" -le 4096 ]; then
        PRB_STATE="ZERO_SIZE"
        PRB_DETAIL="device size ${sz:-0} bytes (blockdev+sysfs, retried)"
        return 1
    fi

    # 1. Check primary ext2/3/4 magic at offset 1080 (0xef53 -> LE bytes 53ef)
    local ext4_m f2fs_m f2fs_bak erofs_m oem_3 fat_sig squash_m head16
    ext4_m=$(hex_at "$dev" 1080 2)
    f2fs_m=$(hex_at "$dev" 1024 4)
    erofs_m="$f2fs_m"
    squash_m=$(hex_at "$dev" 0 4)
    oem_3=$(dd if="$dev" bs=1 skip=3 count=8 2>/dev/null | tr -d '\000')
    fat_sig=$(hex_at "$dev" 510 2)

    if [ "$ext4_m" = "53ef" ]; then
        PRB_FS="ext4"
        local lo hi log_bs compat incompat rocompat state_f fs_bytes
        lo=$(le32 "$dev" 1028)
        hi=$(le32 "$dev" 1360)
        log_bs=$(le32 "$dev" 1048)
        [ "$log_bs" -le 6 ] 2>/dev/null || log_bs=2
        compat=$(le32 "$dev" 1116)
        incompat=$(le32 "$dev" 1120)
        rocompat=$(le32 "$dev" 1124)
        state_f=$(le16 "$dev" 1082)
        PRB_BSIZE=$((1024 << log_bs))
        [ "$((incompat & 0x80))" -eq 0 ] && hi=0
        PRB_FS_BLOCKS=$((lo + hi * 4294967296))
        PRB_DEV_BLOCKS=$((sz / PRB_BSIZE))
        fs_bytes=$((PRB_FS_BLOCKS * PRB_BSIZE))

        [ "$((compat & 0x04))" -ne 0 ] && PRB_EXT4_FLAGS="${PRB_EXT4_FLAGS}has_journal,"
        [ "$((rocompat & 0x4000))" -ne 0 ] && PRB_EXT4_FLAGS="${PRB_EXT4_FLAGS}shared_blocks,"
        [ "$((incompat & 0x10000))" -ne 0 ] && PRB_EXT4_FLAGS="${PRB_EXT4_FLAGS}encrypt,"

        if [ "$fs_bytes" -gt "$sz" ]; then
            PRB_STATE="GEOMETRY_EXCEEDS_DEV"
            PRB_DETAIL="fs=${PRB_FS_BLOCKS} blocks ($((fs_bytes / 1048576))MiB) > dev=${PRB_DEV_BLOCKS} blocks ($((sz / 1048576))MiB)"
        elif [ "$((state_f & 0x02))" -ne 0 ]; then
            PRB_STATE="ERRORS_DETECTED"
            PRB_DETAIL="ext4 superblock error flag set ($PRB_EXT4_FLAGS)"
        elif [ "$((rocompat & 0x4000))" -ne 0 ]; then
            PRB_STATE="SHARED_BLOCKS_RO"
            PRB_DETAIL="$((fs_bytes / 1048576))MiB ($PRB_EXT4_FLAGS)"
        elif is_mounted_dev "$dev"; then
            PRB_STATE="MOUNTED"
            PRB_DETAIL="$((fs_bytes / 1048576))MiB @ $(dev_mountpoint "$dev")"
        elif [ "$fast" = "fast" ]; then
            PRB_STATE="HEALTHY"
            PRB_DETAIL="$((fs_bytes / 1048576))MiB ($PRB_EXT4_FLAGS quick-probe)"
        else
            # Quick non-destructive check via e2fsck -n for journal/dir damage
            local e_out
            e_out=$(e2fsck -n "$dev" 2>&1)
            local rc=$?
            if [ "$rc" -eq 0 ]; then
                PRB_STATE="HEALTHY"
                PRB_DETAIL="$((fs_bytes / 1048576))MiB ($PRB_EXT4_FLAGS clean)"
            elif printf '%s' "$e_out" | grep -qiE 'Superblock checksum|bad magic|superblock.*corrupt'; then
                local bak
                bak=$(find_ext4_backup_sb "$dev" || true)
                if [ -n "$bak" ]; then
                    set -- $bak
                    PRB_BSIZE="$1"; PRB_BACKUP_SB="$2"
                    PRB_STATE="CORRUPT_PRIMARY_SB_BACKUP_OK"
                    PRB_DETAIL="primary SB checksum/header damaged; backup SB at block $2 (bs=$1)"
                else
                    PRB_STATE="CORRUPT_SB_NO_BACKUP"
                    PRB_DETAIL="primary SB checksum invalid and no backup SB in range"
                fi
            elif printf '%s' "$e_out" | grep -qiE 'journal'; then
                PRB_STATE="DIRTY_OR_CORRUPT_JOURNAL"
                PRB_DETAIL="e2fsck -n rc=$rc (journal/dirty)"
            else
                PRB_STATE="FS_ERRORS"
                PRB_DETAIL="e2fsck -n rc=$rc"
            fi
        fi
        return 0
    fi

    # 2. Check ext4 backup superblocks if primary superblock was zeroed/corrupt
    local bak
    bak=$(find_ext4_backup_sb "$dev" || true)
    if [ -n "$bak" ]; then
        set -- $bak
        PRB_FS="ext4"
        PRB_BSIZE="$1"
        PRB_BACKUP_SB="$2"
        PRB_STATE="CORRUPT_PRIMARY_SB_BACKUP_OK"
        PRB_DETAIL="primary SB damaged, intact ext4 backup SB at block $2 (bs=$1)"
        return 0
    fi

    # 3. Check F2FS (magic 0xf2f52010 -> LE 1020f5f2 at +1024 primary / +5120 backup)
    f2fs_bak=$(hex_at "$dev" 5120 4)
    if [ "$f2fs_m" = "1020f5f2" ] || [ "$f2fs_bak" = "1020f5f2" ]; then
        PRB_FS="f2fs"
        if [ "$f2fs_m" != "1020f5f2" ]; then
            PRB_STATE="F2FS_PRIMARY_SB_CORRUPT"
            PRB_DETAIL="primary F2FS SB (+1024) damaged; backup SB (+5120) intact"
        elif is_mounted_dev "$dev"; then
            PRB_STATE="MOUNTED"
            PRB_DETAIL="f2fs mounted @ $(dev_mountpoint "$dev")"
        else
            local f_out frc
            f_out=$(fsck.f2fs --dry-run "$dev" 2>&1)
            frc=$?
            if [ "$frc" -eq 0 ] && ! printf '%s' "$f_out" | grep -qiE 'corrupt|inconsistent|unclean|FSCK_.*NEED'; then
                PRB_STATE="HEALTHY"
                PRB_DETAIL="f2fs clean ($((sz / 1048576))MiB)"
            else
                PRB_STATE="FS_ERRORS"
                PRB_DETAIL="fsck.f2fs --dry-run rc=$frc"
            fi
        fi
        return 0
    fi

    # 4. EROFS (0xe0f5e1e2 -> LE e2e1f5e0 at +1024) / SquashFS
    if [ "$erofs_m" = "e2e1f5e0" ]; then
        PRB_FS="erofs"
        if grep -qw erofs /proc/filesystems 2>/dev/null; then
            PRB_STATE="HEALTHY"; PRB_DETAIL="erofs image"
        else
            PRB_STATE="UNSUPPORTED_KERNEL_FS"; PRB_DETAIL="erofs image (kernel lacks CONFIG_EROFS_FS)"
        fi
        return 0
    fi
    if [ "$squash_m" = "3aff26ed" ]; then
        PRB_FS="sparse_img"
        PRB_STATE="SPARSE_RAW_MISMATCH"
        PRB_DETAIL="Android sparse header flashed raw without simg2img"
        return 0
    fi
    if [ "$squash_m" = "68737173" ]; then
        PRB_FS="squashfs"
        if grep -qw squashfs /proc/filesystems 2>/dev/null; then
            PRB_STATE="HEALTHY"; PRB_DETAIL="squashfs image"
        else
            PRB_STATE="UNSUPPORTED_KERNEL_FS"; PRB_DETAIL="squashfs image (kernel lacks driver)"
        fi
        return 0
    fi

    # 5. exFAT / NTFS / FAT
    case "$oem_3" in
        EXFAT*)
            PRB_FS="exfat"
            if is_mounted_dev "$dev"; then PRB_STATE="MOUNTED"; PRB_DETAIL="exfat @ $(dev_mountpoint "$dev")"
            else
                fsck.exfat "$dev" >/dev/null 2>&1 && { PRB_STATE="HEALTHY"; PRB_DETAIL="exfat clean"; } || { PRB_STATE="FS_ERRORS"; PRB_DETAIL="exfat check reported errors"; }
            fi
            return 0 ;;
        NTFS*)
            PRB_FS="ntfs"
            if is_mounted_dev "$dev"; then PRB_STATE="MOUNTED"; PRB_DETAIL="ntfs @ $(dev_mountpoint "$dev")"
            else
                fsck.ntfs -n "$dev" >/dev/null 2>&1 && { PRB_STATE="HEALTHY"; PRB_DETAIL="ntfs clean"; } || { PRB_STATE="FS_ERRORS"; PRB_DETAIL="ntfs dirty/errors"; }
            fi
            return 0 ;;
    esac
    if [ "$fat_sig" = "55aa" ]; then
        local fat_id
        fat_id=$(dd if="$dev" bs=1 skip=54 count=32 2>/dev/null | tr -cd 'A-Z0-9')
        case "$fat_id" in
            *FAT*)
                PRB_FS="vfat"
                if is_mounted_dev "$dev"; then PRB_STATE="MOUNTED"; PRB_DETAIL="vfat @ $(dev_mountpoint "$dev")"
                else
                    fsck.fat -b "$dev" >/dev/null 2>&1 && { PRB_STATE="HEALTHY"; PRB_DETAIL="vfat clean"; } || { PRB_STATE="FS_ERRORS"; PRB_DETAIL="vfat dirty bit / errors"; }
                fi
                return 0 ;;
        esac
    fi

    # 6. Distinguish all-zeros vs encrypted/overwritten
    head16=$(hex_at "$dev" 1024 16)
    if [ "$head16" = "00000000000000000000000000000000" ] && [ "$(hex_at "$dev" 0 16)" = "00000000000000000000000000000000" ]; then
        PRB_STATE="ZEROED_NO_FS"
        PRB_DETAIL="no superblock (zeroed/empty, $((sz / 1048576))MiB)"
    elif [ "$dev" = "$BYNAME/userdata" ] && [ ! -e "$MAPPER/userdata" ]; then
        PRB_FS="f2fs(encrypted)"
        PRB_STATE="ENCRYPTED_LOCKED"
        PRB_DETAIL="userdata is FBE/metadata encrypted and not yet unlocked"
    else
        PRB_STATE="NO_VALID_FS"
        PRB_DETAIL="unrecognized header ($((sz / 1048576))MiB; overwritten/corrupt/raw)"
    fi
    return 0
}

is_gpt_disk() {
    local d=$1
    [ -e "$d" ] || return 1
    [ "$(hex_at "$d" 512 8)" = "4546492050415254" ] || [ "$(hex_at "$d" 4096 8)" = "4546492050415254" ]
}

check_gpt_dev() {   # <dev>: echoes status; returns 0 if healthy, 1 if real corruption, 2 if non-GPT
    local d=$1 out
    is_gpt_disk "$d" || return 2
    out=$(sgdisk --verify "$d" 2>&1)
    if printf '%s' "$out" | grep -qiE 'CRC|corrupt|damaged|Caution|mismatch|second header|backup header|Invalid|destroyed'; then
        printf '%s\n' "$out"
        return 1
    fi
    return 0
}

# ---- Audit commands ----
audit_gpt() {
    log "--- [1/5] GPT Partition Tables ---"
    local d out rc
    for d in "$ROOT/dev/block/sda" "$ROOT/dev/block/sdb" "$ROOT/dev/block/sdc"; do
        [ -e "$d" ] || continue
        out=$(check_gpt_dev "$d")
        rc=$?
        if [ "$rc" -eq 2 ]; then
            info "skip   $(basename "$d"): raw boot LUN / non-GPT ($(($(dev_bytes "$d") / 1048576))MiB)"
        elif [ "$rc" -eq 0 ]; then
            info "OK     $(basename "$d"): GPT CRC & headers valid"
        else
            warn "GPT    $(basename "$d"): $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-160)"
        fi
    done
}

audit_super() {
    log "--- [2/5] Super / liblp Metadata & Cross-Slot Overlap ---"
    if [ ! -e "$BYNAME/super" ]; then
        info "skip: no super partition"
        return 0
    fi
    local chk_out
    chk_out=$(LP_SUPER="$BYNAME/super" run_lpmeta check 2>&1)
    if [ $? -eq 0 ]; then
        info "OK     all super liblp metadata copies valid"
    else
        warn "SUPER  metadata error detected:"
        printf '%s\n' "$chk_out" | while IFS= read -r l; do info "  $l"; done
    fi
    # Check unsuffixed group names
    local hdr_g
    hdr_g=$(LP_SUPER="$BYNAME/super" LP_SLOT=0 run_lpmeta info 2>/dev/null | awk '/^(mediatek_dynamic_partitions|qti_dynamic_partitions|main) /{print $1}')
    if [ -n "$hdr_g" ]; then
        warn "SUPER  unsuffixed group name '$hdr_g' (run lpfix.sh)"
    fi
    # Report whether slot A & slot B share physical sectors in super
    local s0 s1
    s0=$(LP_SUPER="$BYNAME/super" LP_SLOT=0 run_lpmeta info 2>/dev/null | awk 'NF>=4 && $2 ~ /MiB$/ && $1 ~ /_a$/{print $1"("$4")"}' | tr '\n' ' ')
    s1=$(LP_SUPER="$BYNAME/super" LP_SLOT=1 run_lpmeta info 2>/dev/null | awk 'NF>=4 && $2 ~ /MiB$/ && $1 ~ /_b$/{print $1"("$4")"}' | tr '\n' ' ')
    info "SlotA: ${s0:-(empty)}"
    info "SlotB: ${s1:-(empty)}"
}

audit_dmesg_io() {
    log "--- [3/5] Kernel Storage I/O & Hardware Health ---"
    if [ -n "$ROOT" ]; then
        info "skip: test root"
        return 0
    fi
    local errs
    errs=$(dmesg 2>/dev/null | grep -iE 'blk_update_request.*I/O error|ufshcd.*error|mmc0:.*error|Buffer I/O error|unhandled media error' | tail -n 10 || true)
    if [ -z "$errs" ]; then
        info "OK     no UFS/MMC hardware I/O errors in dmesg"
    else
        warn "HW-IO  hardware storage errors seen in dmesg:"
        printf '%s\n' "$errs" | while IFS= read -r l; do info "  $l"; done
    fi
}

audit_vbmeta() {
    log "--- [4/5] AVB / VBMeta Verification State ---"
    local s base dev magic flags
    for s in _a _b; do
        for base in vbmeta vbmeta_system vbmeta_vendor; do
            dev="$BYNAME/${base}${s}"
            [ -e "$dev" ] || continue
            magic=$(dd if="$dev" bs=4 count=1 2>/dev/null)
            if [ "$magic" != "AVB0" ]; then
                warn "${base}${s}: bad AVB0 magic"
            else
                flags=$(be32 "$dev" 120)
                info "OK     ${base}${s}: AVB0 flags=$flags"
            fi
        done
    done
}

audit_partitions() {
    log "--- [5/5] Filesystem & Dynamic Partition Health ---"
    local t
    for t in data metadata persist protect1 protect2 nvdata nvcfg sdcard1 \
             system_a system_ext_a vendor_a product_a \
             system_b system_ext_b vendor_b product_b; do
        resolve_target "$t" || continue
        if [ "$RES_CLASS" = "dynamic" ] && [ ! -e "$RES_DEV" ]; then
            # Attempt transient RO inspect via dmctl only during scan? Report unmapped cleanly!
            local sfx="_a" slot=0 extents=""
            case "$RES_LABEL" in *_b) sfx="_b"; slot=1 ;; esac
            extents=$(LP_SUPER="$BYNAME/super" LP_SLOT="$slot" run_lpmeta dm-args "$RES_LABEL" 2>/dev/null || true)
            if [ -z "$extents" ]; then
                printf '  %-14s [%-7s] EMPTY (0 extents in super)\n' "$RES_LABEL" "-" | tee -a "$LOG"
                continue
            fi
            if [ -z "$ROOT" ] && command -v dmctl >/dev/null 2>&1; then
                if dmctl map "$RES_LABEL" ro $extents >/dev/null 2>&1; then
                    probe_dev "$MAPPER/$RES_LABEL"
                    printf '  %-14s [%-14s] %-28s %s (mapped ro)\n' "$RES_LABEL" "$PRB_FS" "$PRB_STATE" "$PRB_DETAIL" | tee -a "$LOG"
                    continue
                fi
            fi
            printf '  %-14s [%-14s] UNMAPPED (extents present)\n' "$RES_LABEL" "-" | tee -a "$LOG"
            continue
        fi
        probe_dev "$RES_DEV"
        printf '  %-14s [%-14s] %-28s %s\n' "$RES_LABEL" "$PRB_FS" "$PRB_STATE" "$PRB_DETAIL" | tee -a "$LOG"
    done
}

cmd_scan() {
    : >"$LOG" 2>/dev/null
    log "=== PARTDOC FULL SYSTEM HEALTH AUDIT ==="
    log "Active kernel slot: $(slot_suffix_active)"
    audit_gpt
    audit_super
    audit_dmesg_io
    audit_vbmeta
    audit_partitions
    log "=== AUDIT COMPLETE (log: $LOG) ==="
}

cmd_diagnose() {
    local target=$1
    resolve_target "$target" || die "unknown target '$target'"
    log "=== DIAGNOSE $RES_LABEL ==="
    if [ "$RES_CLASS" = "dynamic" ]; then
        ensure_dm_mapped "$RES_LABEL" ro >/dev/null || true
    fi
    probe_dev "$RES_DEV"
    log "device:  $PRB_BDEV ($(dev_bytes "$PRB_BDEV") bytes)"
    log "fs:      $PRB_FS"
    log "state:   $PRB_STATE"
    log "detail:  $PRB_DETAIL"
    if [ "$PRB_FS" = "ext4" ] && command -v tune2fs >/dev/null 2>&1; then
        tune2fs -l "$PRB_BDEV" 2>&1 | head -n 28 | tee -a "$LOG"
    elif [ "$PRB_FS" = "f2fs" ] && command -v fsck.f2fs >/dev/null 2>&1; then
        fsck.f2fs -l "$PRB_BDEV" 2>&1 | head -n 28 | tee -a "$LOG"
    fi
}

# ---- Repair Methods ----
find_ext4_backup_sb() {   # echoes "<bs> <block>" if found
    local dev=$1 sz bs grp bpg bblk b_off
    sz=$(dev_bytes "$dev")
    for bs in 4096 2048 1024; do
        bpg=$((bs * 8))
        for grp in 1 3 5 7 9 25 27 49 81; do
            if [ "$bs" = 1024 ]; then bblk=$((grp * bpg + 1)); else bblk=$((grp * bpg)); fi
            b_off=$((bblk * bs))
            [ "$((b_off + 2048))" -le "$sz" ] || continue
            if [ "$(hex_at "$dev" $((b_off + 56)) 2)" = "53ef" ]; then
                echo "$bs $bblk"
                return 0
            fi
        done
    done
    return 1
}

repair_ext4() {   # <dev> <label> <safe|deep|rebuild> <class>
    local dev=$1 label=$2 mode=$3 cls=$4 undo_dir undo_arg=""
    unmount_target "$dev"
    probe_dev "$dev"

    if [ "$PRB_STATE" = "GEOMETRY_EXCEEDS_DEV" ]; then
        warn "$label: filesystem (${PRB_FS_BLOCKS} blocks) > device (${PRB_DEV_BLOCKS} blocks)"
        if [ "$cls" = "dynamic" ] && [ -z "$ROOT" ]; then
            local need_mib=$(( (PRB_FS_BLOCKS * PRB_BSIZE + 1048575) / 1048576 ))
            info "attempting lpmeta grow $label -> ${need_mib}MiB + live dmctl remap"
            if run_lpmeta grow "$label" "$need_mib" >/dev/null 2>&1; then
                dmctl remove "$label" >/dev/null 2>&1 || true
                ensure_dm_mapped "$label" rw >/dev/null || true
                probe_dev "$dev"
            else
                err "$label: cannot grow in super (other slot overlaps or group full); refusing destructive resize"
                return 1
            fi
        else
            err "$label: block count exceeds device; inspect before truncating"
            return 1
        fi
    fi

    if [ "$PRB_STATE" = "ERRORS_DETECTED" ] || [ "$PRB_STATE" = "FS_ERRORS" ] || [ "$PRB_STATE" = "DIRTY_OR_CORRUPT_JOURNAL" ]; then
        local chk_sb
        chk_sb=$(e2fsck -n "$dev" 2>&1 || true)
        if printf '%s' "$chk_sb" | grep -qiE 'Superblock checksum|bad magic|superblock.*corrupt'; then
            PRB_STATE="CORRUPT_PRIMARY_SB_BACKUP_OK"
        fi
    fi

    if [ "$PRB_STATE" = "CORRUPT_PRIMARY_SB_BACKUP_OK" ] || [ "$PRB_STATE" = "ZEROED_NO_FS" ] || [ "$PRB_STATE" = "NO_VALID_FS" ]; then
        local bak
        bak=$(find_ext4_backup_sb "$dev" || true)
        if [ -n "$bak" ]; then
            set -- $bak
            local bs=$1 blk=$2
            log "$label: recovering ext4 using backup superblock $blk (bs=$bs)"
            snapshot_dev "$dev" "${label}-pre-sb-fix" 16777216
            if [ "$mode" = "safe" ]; then
                run_logged e2fsck -b "$blk" -B "$bs" -p "$dev"
                local brc=$?
                [ "$brc" -le 1 ] && return 0
                warn "$label: -p needs -y (rc=$brc); re-run in deep mode to force backup SB restore"
                return 1
            else
                run_logged e2fsck -b "$blk" -B "$bs" -y "$dev"
                local brc=$?
                [ "$brc" -le 1 ] && return 0
                return "$brc"
            fi
        fi
        if [ "$mode" = "rebuild" ]; then
            return 2
        fi
        warn "$label: no intact ext4 superblock found (use deep/rebuild for reformat if appropriate)"
        return 1
    fi

    # Safe preen first
    run_logged e2fsck -p "$dev"
    local rc=$?
    if [ "$rc" -le 1 ]; then
        log "$label: ext4 clean/repaired (e2fsck -p rc=$rc)"
        return 0
    fi
    if [ "$mode" = "safe" ]; then
        warn "$label: safe preen stopped (rc=$rc); use deep mode to force repair"
        return 1
    fi

    snapshot_dev "$dev" "${label}-pre-deep" 16777216
    undo_dir="$ROOT/tmp/partdoc/undo"
    mkdir -p "$undo_dir" 2>/dev/null || true
    [ -d "$undo_dir" ] && undo_arg="-z $undo_dir/${label}.e2undo"

    if [ "$PRB_STATE" = "DIRTY_OR_CORRUPT_JOURNAL" ]; then
        log "$label: attempting forced e2fsck (with journal check)"
        run_logged e2fsck -f -y $undo_arg "$dev"
        local jrc=$?
        [ "$jrc" -le 1 ] && return 0
        warn "$label: journal replay failed (rc=$jrc); stripping and recreating ext4 journal"
        run_logged tune2fs -f -O ^has_journal "$dev" || true
        run_logged e2fsck -f -y "$dev" || true
        run_logged tune2fs -O has_journal "$dev" || run_logged tune2fs -j "$dev" || true
        run_logged e2fsck -f -y "$dev"
        local jrc2=$?
        [ "$jrc2" -le 1 ] && return 0
        return "$jrc2"
    fi

    log "$label: running e2fsck -f -y"
    run_logged e2fsck -f -y $undo_arg "$dev"
    local drc=$?
    [ "$drc" -le 1 ] && return 0
    return "$drc"
}

repair_f2fs() {   # <dev> <label> <safe|deep|rebuild>
    local dev=$1 label=$2 mode=$3
    unmount_target "$dev"
    local m1 m2
    m1=$(hex_at "$dev" 1024 4)
    m2=$(hex_at "$dev" 5120 4)
    if [ "$m1" != "1020f5f2" ] && [ "$m2" = "1020f5f2" ]; then
        log "$label: F2FS primary superblock corrupt (+1024), backup (+5120) intact - restoring"
        snapshot_dev "$dev" "${label}-pre-f2fs-sb" 16777216
        dd if="$dev" of="$ROOT/tmp/partdoc/f2fs_sb_bak.bin" bs=4096 skip=1 count=1 2>/dev/null \
            && dd if="$ROOT/tmp/partdoc/f2fs_sb_bak.bin" of="$dev" bs=4096 count=1 conv=notrunc 2>/dev/null \
            && sync
        rm -f "$ROOT/tmp/partdoc/f2fs_sb_bak.bin"
    fi

    if [ "$mode" = "safe" ]; then
        log "$label: running fsck.f2fs -a"
        run_logged fsck.f2fs -a "$dev"
        return $?
    elif [ "$mode" = "deep" ]; then
        snapshot_dev "$dev" "${label}-pre-f2fs-deep" 16777216
        log "$label: running fsck.f2fs -f -y"
        run_logged fsck.f2fs -f -y "$dev"
        return $?
    fi
    return 1
}

rebuild_partition() {   # <dev> <label> <hint> <cls>
    local dev=$1 label=$2 hint=$3 cls=$4
    case "$cls" in
        persist)
            local bakdir
            bakdir=$(pick_rescue_dir "PartDoc-PersistBak")
            if [ -z "$bakdir" ] && [ "${PARTDOC_FORCE:-0}" != 1 ]; then
                die "refusing persist rebuild without writable /sdcard1 backup (set PARTDOC_FORCE=1 to override)"
            fi
            snapshot_dev "$dev" "$label" 67108864
            log "$label: rebuilding clean ext4 filesystem"
            run_logged mke2fs -t ext4 -F "$dev"
            return $? ;;
        rebuildable)
            snapshot_dev "$dev" "$label" 67108864
            log "$label: rebuilding clean ext4 filesystem"
            run_logged mke2fs -t ext4 -F "$dev"
            return $? ;;
        external)
            case "$hint" in
                exfat) run_logged mkexfatfs "$dev" ;;
                ntfs)  run_logged mkfs.ntfs -f "$dev" ;;
                *)     run_logged mkfs.fat "$dev" ;;
            esac
            return $? ;;
        data|dynamic|meta_infra)
            die "refusing blind rebuild of $label ($cls): use format-data.sh for userdata or flash ROM image for dynamic partitions" ;;
    esac
}

cmd_repair() {
    local target=$1 mode=${2:-safe}
    case "$mode" in safe|deep|rebuild) ;; *) die "repair mode must be safe, deep, or rebuild" ;; esac
    resolve_target "$target" || die "unknown target '$target'"

    if [ "$RES_LABEL" = "super" ]; then
        LP_SUPER="$BYNAME/super" run_logged run_lpmeta repair-meta || return 1
        [ -z "$ROOT" ] && [ -x /system/bin/lpfix.sh ] && run_logged /system/bin/bash /system/bin/lpfix.sh || true
        return 0
    fi
    if [ "$RES_LABEL" = "gpt" ]; then
        cmd_fix_gpt all "$mode"
        return $?
    fi
    if [ "$RES_CLASS" = "dynamic" ]; then
        ensure_dm_mapped "$RES_LABEL" rw >/dev/null || die "cannot map $RES_LABEL in super"
        RES_DEV="$MAPPER/$RES_LABEL"
    fi

    probe_dev "$RES_DEV"
    log "=== REPAIR $RES_LABEL (fs=$PRB_FS state=$PRB_STATE mode=$mode) ==="

    if [ "$PRB_STATE" = "UNSUPPORTED_KERNEL_FS" ]; then
        warn "$RES_LABEL: $PRB_DETAIL (cannot mount natively on this kernel)"
        return 1
    fi
    if [ "$PRB_STATE" = "ENCRYPTED_LOCKED" ]; then
        warn "$RES_LABEL: userdata is FBE encrypted & locked; decrypt first or use format-data.sh"
        return 1
    fi

    local rc=0
    case "$PRB_FS" in
        ext4)
            repair_ext4 "$RES_DEV" "$RES_LABEL" "$mode" "$RES_CLASS"
            rc=$?
            if [ "$rc" -eq 2 ] && [ "$mode" = "rebuild" ]; then
                rebuild_partition "$RES_DEV" "$RES_LABEL" "$RES_HINT" "$RES_CLASS"
                rc=$?
            fi ;;
        f2fs)
            repair_f2fs "$RES_DEV" "$RES_LABEL" "$mode"
            rc=$? ;;
        vfat)
            unmount_target "$RES_DEV"
            run_logged fsck.fat -a -w "$RES_DEV"
            rc=$? ;;
        exfat)
            unmount_target "$RES_DEV"
            run_logged fsck.exfat "$RES_DEV"
            rc=$? ;;
        ntfs)
            unmount_target "$RES_DEV"
            run_logged fsck.ntfs -b -d "$RES_DEV"
            rc=$? ;;
        sparse_img)
            if [ "$mode" = "deep" ] && command -v simg2img >/dev/null 2>&1; then
                local stmp
                stmp=$(pick_rescue_dir "PartDoc-Unsparse")
                [ -n "$stmp" ] || stmp="$ROOT/tmp/partdoc"
                mkdir -p "$stmp" 2>/dev/null || die "no workspace to unsparse $RES_LABEL"
                unmount_target "$RES_DEV"
                log "$RES_LABEL: converting raw Android sparse image with simg2img"
                run_logged simg2img "$RES_DEV" "$stmp/raw.img" || { rm -f "$stmp/raw.img"; die "simg2img failed"; }
                local rsz dsz
                rsz=$(dev_bytes "$stmp/raw.img"); dsz=$(dev_bytes "$RES_DEV")
                if [ "$rsz" -gt "$dsz" ]; then
                    rm -f "$stmp/raw.img"
                    die "$RES_LABEL: unsparsed size ($rsz) exceeds partition ($dsz)"
                fi
                dd if="$stmp/raw.img" of="$RES_DEV" bs=4096 conv=notrunc 2>/dev/null && sync
                rm -f "$stmp/raw.img"
                rc=0
            else
                warn "$RES_LABEL: Android sparse header detected; use deep mode to convert with simg2img"
                rc=1
            fi ;;
        *)
            if [ "$mode" = "rebuild" ]; then
                rebuild_partition "$RES_DEV" "$RES_LABEL" "$RES_HINT" "$RES_CLASS"
                rc=$?
            else
                warn "$RES_LABEL: $PRB_DETAIL (no auto-fix for non-FS state in '$mode' mode)"
                rc=1
            fi ;;
    esac
    return "$rc"
}

cmd_unshare() {
    local target=$1
    resolve_target "$target" || die "unknown target '$target'"
    if [ "$RES_CLASS" = "dynamic" ]; then
        ensure_dm_mapped "$RES_LABEL" rw >/dev/null || die "cannot map $RES_LABEL"
        RES_DEV="$MAPPER/$RES_LABEL"
    fi
    unmount_target "$RES_DEV"
    probe_dev "$RES_DEV"
    [ "$PRB_FS" = "ext4" ] || die "$RES_LABEL is $PRB_FS, not ext4"
    log "$RES_LABEL: running e2fsck -E unshare_blocks + resize2fs"
    run_logged e2fsck -f -y -E unshare_blocks "$RES_DEV"
    [ "$?" -le 1 ] || die "unshare failed"
    run_logged resize2fs "$RES_DEV" || true
    log "$RES_LABEL: shared_blocks cleared"
}

cmd_rebuild_journal() {
    local target=$1
    resolve_target "$target" || die "unknown target '$target'"
    if [ "$RES_CLASS" = "dynamic" ]; then
        ensure_dm_mapped "$RES_LABEL" rw >/dev/null || die "cannot map $RES_LABEL"
        RES_DEV="$MAPPER/$RES_LABEL"
    fi
    unmount_target "$RES_DEV"
    probe_dev "$RES_DEV"
    [ "$PRB_FS" = "ext4" ] || die "$RES_LABEL is $PRB_FS, not ext4"
    snapshot_dev "$RES_DEV" "${RES_LABEL}-pre-journal" 16777216
    log "$RES_LABEL: rebuilding ext4 journal"
    run_logged tune2fs -f -O ^has_journal "$RES_DEV" || die "cannot strip journal"
    run_logged e2fsck -f -y "$RES_DEV"
    [ "$?" -le 1 ] || die "e2fsck failed after stripping journal"
    run_logged tune2fs -O has_journal "$RES_DEV" || run_logged tune2fs -j "$RES_DEV" || die "cannot recreate journal"
    run_logged e2fsck -f -y "$RES_DEV"
    [ "$?" -le 1 ] || die "e2fsck failed after recreating journal"
}

cmd_fix_gpt() {
    local which=${1:-all} mode=${2:-safe} list d out g_rc rc=0
    case "$which" in
        all) list="$ROOT/dev/block/sda $ROOT/dev/block/sdb $ROOT/dev/block/sdc" ;;
        *)   [ -e "$ROOT/dev/block/$which" ] && list="$ROOT/dev/block/$which" || list="$which" ;;
    esac
    for d in $list; do
        [ -e "$d" ] || continue
        out=$(check_gpt_dev "$d")
        g_rc=$?
        [ "$g_rc" -eq 2 ] && continue
        if [ "$g_rc" -eq 0 ]; then
            info "OK     $d: GPT CRC & headers valid"
        else
            warn "GPT issue on $d:"
            printf '%s\n' "$out" | tee -a "$LOG"
            if [ "$mode" != "safe" ] || printf '%s' "$out" | grep -qiE "second header|backup"; then
                snapshot_dev "$d" "gpt-$(basename "$d")" 1048576
                run_logged sgdisk --move-second-header "$d" || rc=1
                check_gpt_dev "$d" >/dev/null || rc=1
            else
                rc=1
            fi
        fi
    done
    return "$rc"
}

cmd_repair_all() {
    local mode=${1:-safe} fixed=0
    log "=== PARTDOC REPAIR-ALL ($mode) ==="
    LP_SUPER="$BYNAME/super" run_logged run_lpmeta repair-meta || true
    cmd_fix_gpt all "$mode" || true
    local t
    for t in metadata persist protect1 protect2 nvdata nvcfg data sdcard1; do
        resolve_target "$t" || continue
        probe_dev "$RES_DEV"
        case "$PRB_STATE" in
            HEALTHY|MOUNTED|ENCRYPTED_LOCKED|MISSING_DEV|UNSUPPORTED_KERNEL_FS)
                continue ;;
            ZEROED_NO_FS|NO_VALID_FS)
                [ "$mode" = "rebuild" ] || { warn "$RES_LABEL: $PRB_STATE (skipped in $mode mode)"; continue; } ;;
        esac
        cmd_repair "$t" "$mode" && fixed=$((fixed + 1)) || true
    done
    log "=== REPAIR-ALL COMPLETE (repaired: $fixed) ==="
}

# ---- Smart Mounting Engine ----
try_mount_dev() {   # <dev> <fs> <mp> <mode:auto|rw|ro|noload|salvage> <cls>
    local dev=$1 fs=$2 mp=$3 mode=$4 cls=$5
    mkdir -p "$mp" 2>/dev/null || return 1
    if is_mounted_dev "$dev" && [ "$(dev_mountpoint "$dev")" = "$mp" ]; then
        return 0
    fi
    mp_is_mounted "$mp" && umount "$mp" 2>/dev/null || true

    local opts_list=""
    case "$mode" in
        rw)      opts_list="rw ro ro,noload" ;;
        ro)      opts_list="ro ro,noload ro,norecovery" ;;
        noload)  opts_list="ro,noload ro,norecovery" ;;
        *)
            if [ "$cls" = "dynamic" ]; then
                opts_list="ro ro,noload ro,norecovery"
            else
                opts_list="rw ro ro,noload ro,norecovery"
            fi ;;
    esac

    local opt tfs
    case "$fs" in
        ext4|ext3|ext2)
            for opt in $opts_list; do
                if mount -t "$fs" -o "$opt" "$dev" "$mp" 2>/dev/null; then
                    log "MOUNT  $mp <- $dev ($fs, $opt)"
                    return 0
                fi
            done ;;
        f2fs)
            for opt in rw ro "ro,checkpoint=disable"; do
                [ "$cls" = "dynamic" ] && [ "$opt" = "rw" ] && continue
                [ "$mode" = "ro" ] && [ "$opt" = "rw" ] && continue
                if mount -t f2fs -o "$opt" "$dev" "$mp" 2>/dev/null; then
                    log "MOUNT  $mp <- $dev (f2fs, $opt)"
                    return 0
                fi
            done ;;
        vfat)
            if mount -t vfat "$dev" "$mp" 2>/dev/null; then
                log "MOUNT  $mp <- $dev (vfat)"
                return 0
            fi ;;
        exfat)
            if mount -t exfat "$dev" "$mp" 2>/dev/null || exfat-fuse "$dev" "$mp" 2>/dev/null; then
                log "MOUNT  $mp <- $dev (exfat)"
                return 0
            fi ;;
        ntfs)
            if mount.ntfs "$dev" "$mp" 2>/dev/null || mount -t ntfs "$dev" "$mp" 2>/dev/null; then
                log "MOUNT  $mp <- $dev (ntfs)"
                return 0
            fi ;;
        auto|"")
            for tfs in ext4 f2fs vfat exfat; do
                if mount -t "$tfs" -o ro "$dev" "$mp" 2>/dev/null; then
                    log "MOUNT  $mp <- $dev ($tfs, ro)"
                    return 0
                fi
            done ;;
    esac
    return 1
}

cmd_mount() {
    local target=$1 mp=${2:-} mode=${3:-auto}
    resolve_target "$target" || die "unknown target '$target'"
    [ -n "$mp" ] || mp="$RES_MP"
    if [ "$RES_CLASS" = "dynamic" ]; then
        ensure_dm_mapped "$RES_LABEL" ro >/dev/null || die "cannot map $RES_LABEL in super"
        RES_DEV="$MAPPER/$RES_LABEL"
    fi
    probe_dev "$RES_DEV"
    if try_mount_dev "$RES_DEV" "$PRB_FS" "$mp" "$mode" "$RES_CLASS"; then
        return 0
    fi
    if [ "$mode" = "salvage" ] || [ "$mode" = "auto" ]; then
        warn "$RES_LABEL: direct mount failed ($PRB_STATE); attempting safe pre-mount recovery"
        if cmd_repair "$target" safe; then
            probe_dev "$RES_DEV"
            try_mount_dev "$RES_DEV" "$PRB_FS" "$mp" "$mode" "$RES_CLASS" && return 0
        fi
    fi
    err "unable to mount $RES_LABEL at $mp ($PRB_STATE: $PRB_DETAIL)"
    return 1
}

cmd_mount_slot() {
    local want=$1 base_mp=${2:-} sfx="_a" slot=0 mounted=0
    case "$want" in
        b|_b|B|1) sfx="_b"; slot=1 ;;
        a|_a|A|0) sfx="_a"; slot=0 ;;
        *) die "slot must be a or b" ;;
    esac
    log "=== SMART MOUNT DYNAMIC SLOT $sfx ==="
    local base pname dev mp target_mp
    for base in system system_ext vendor product; do
        pname="${base}${sfx}"
        [ "$base" = "system" ] && mp="$ROOT/system_root" || mp="$ROOT/$base"
        [ -n "$base_mp" ] && mp="${base_mp}/${base}"
        if ! ensure_dm_mapped "$pname" ro >/dev/null; then
            warn "$pname: not present in super slot $slot"
            continue
        fi
        dev="$MAPPER/$pname"
        probe_dev "$dev" fast
        if try_mount_dev "$dev" "$PRB_FS" "$mp" ro dynamic; then
            mounted=$((mounted + 1))
            if [ -z "$base_mp" ]; then
                ln -snf "$dev" "$MAPPER/$base" 2>/dev/null || true
            fi
        else
            warn "$pname: failed to mount ($PRB_STATE: $PRB_DETAIL)"
        fi
    done
    log "Slot $sfx dynamic mount finished ($mounted/4 mounted)"
    [ "$mounted" -gt 0 ]
}

dm_open_count() {   # <name>: prints open count or 0
    command -v dmctl >/dev/null 2>&1 || { echo 0; return; }
    dmctl list 2>/dev/null | awk -v n="$1" '$2==n {for(i=1;i<=NF;i++) if($i ~ /^open=/){sub(/^open=/,"",$i); print $i; exit}}'
}

cmd_sync_slot_dm() {
    local mode=${1:-auto} act oth act_slot oth_slot base aname oname extents oext mp
    [ -z "$ROOT" ] && command -v dmctl >/dev/null 2>&1 || return 0
    [ -e "$BYNAME/super" ] || return 0
    act=$(slot_suffix_active)
    oth=$(slot_suffix_other)
    act_slot=$(slot_idx_for_sfx "$act")
    oth_slot=$(slot_idx_for_sfx "$oth")

    if [ "$mode" = "restore" ]; then
        log "=== RESTORING NATIVE SLOT $act DM TABLES ==="
        for base in system system_ext vendor product; do
            aname="${base}${act}"
            [ "$base" = "system" ] && mp="$ROOT/system_root" || mp="$ROOT/$base"
            mp_is_mounted "$mp" && umount "$mp" 2>/dev/null || true
            extents=$(LP_SLOT="$act_slot" run_lpmeta dm-args "$aname" 2>/dev/null || true)
            [ -n "$extents" ] || continue
            dmctl map "$aname" rw $extents >/dev/null 2>&1 && info "RESTORE $aname -> slot $act (rw)" || warn "could not restore $aname"
        done
        return 0
    fi

    for base in system system_ext vendor product; do
        aname="${base}${act}"
        oname="${base}${oth}"
        [ -e "$MAPPER/$aname" ] || continue
        is_mounted_dev "$MAPPER/$aname" && continue
        probe_dev "$MAPPER/$aname" fast
        case "$PRB_STATE" in
            ZEROED_NO_FS|NO_VALID_FS|CORRUPT_SB_NO_BACKUP|GEOMETRY_EXCEEDS_DEV) ;;
            *) continue ;;
        esac

        oext=$(LP_SLOT="$oth_slot" run_lpmeta dm-args "$oname" 2>/dev/null || true)
        [ -n "$oext" ] || continue
        local pdev="pd_probe_${base}"
        dmctl remove "$pdev" >/dev/null 2>&1 || true
        if dmctl map "$pdev" ro $oext >/dev/null 2>&1; then
            probe_dev "$MAPPER/$pdev" fast
            dmctl remove "$pdev" >/dev/null 2>&1 || true
            case "$PRB_STATE" in
                HEALTHY|SHARED_BLOCKS_RO|ERRORS_DETECTED|DIRTY_OR_CORRUPT_JOURNAL|FS_ERRORS)
                    local w=0
                    while [ "$(dm_open_count "$aname")" -gt 0 ] 2>/dev/null && [ "$w" -lt 8 ]; do
                        sleep 0.5
                        w=$((w + 1))
                    done
                    if dmctl map "$aname" ro $oext >/dev/null 2>&1; then
                        ln -snf "$MAPPER/$aname" "$MAPPER/$base" 2>/dev/null || true
                        log "BRIDGE $aname ($act broken) -> $oname (ro)"
                    fi ;;
            esac
        fi
    done
    return 0
}

cmd_boot_sync() {
    local try=0 act
    for try in 1 2 3 4 5 6; do
        [ -e /sys/fs/selinux/enforce ] || break
        [ "$(cat /sys/fs/selinux/enforce 2>/dev/null)" = "0" ] && break
        sleep 1
    done
    act=$(slot_suffix_active)
    for try in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
        [ -e "$BYNAME/super" ] && [ -e "$MAPPER/product${act}" ] && break
        sleep 0.5
    done
    sleep 1
    log "=== PARTDOC BOOT-SYNC ==="
    cmd_sync_slot_dm auto
}

cmd_mount_all() {
    log "=== PARTDOC MOUNT-ALL (PHYSICAL + A/B SUPER FALLBACK) ==="
    local ok=0 t
    cmd_sync_slot_dm auto || true
    # 1. Mount physical & external partitions
    for t in data metadata persist protect1 protect2 nvdata nvcfg sdcard1 usb_otg; do
        resolve_target "$t" || continue
        [ -e "$RES_DEV" ] || continue
        probe_dev "$RES_DEV" fast
        [ "$PRB_STATE" = "ENCRYPTED_LOCKED" ] && { info "skip $RES_LABEL (encrypted/locked)"; continue; }
        [ "$PRB_STATE" = "ZEROED_NO_FS" ] && { info "skip $RES_LABEL (empty/zeroed)"; continue; }
        [ "$PRB_STATE" = "NO_VALID_FS" ] && [ "$t" != "sdcard1" ] && { info "skip $RES_LABEL ($PRB_DETAIL)"; continue; }
        if try_mount_dev "$RES_DEV" "$PRB_FS" "$RES_MP" auto "$RES_CLASS"; then
            ok=$((ok + 1))
        elif cmd_repair "$t" safe >/dev/null 2>&1; then
            probe_dev "$RES_DEV" fast
            try_mount_dev "$RES_DEV" "$PRB_FS" "$RES_MP" auto "$RES_CLASS" && ok=$((ok + 1))
        fi
    done

    # 2. Dynamic super partitions: prefer active slot; fallback cleanly to inactive slot if active is overwritten
    local act oth act_slot oth_slot base aname oname mp omount
    act=$(slot_suffix_active)
    oth=$(slot_suffix_other)
    act_slot=$(slot_idx_for_sfx "$act")
    oth_slot=$(slot_idx_for_sfx "$oth")
    for base in system system_ext vendor product; do
        [ "$base" = "system" ] && mp="$ROOT/system_root" || mp="$ROOT/$base"
        aname="${base}${act}"
        oname="${base}${oth}"
        if ensure_dm_mapped "$aname" ro >/dev/null && probe_dev "$MAPPER/$aname" fast && try_mount_dev "$MAPPER/$aname" "$PRB_FS" "$mp" ro dynamic; then
            ln -snf "$MAPPER/$aname" "$MAPPER/$base" 2>/dev/null || true
            ok=$((ok + 1))
            continue
        fi
        # Try inactive slot fallback
        if ensure_dm_mapped "$oname" ro >/dev/null; then
            probe_dev "$MAPPER/$oname" fast
            omount="$ROOT/mnt/slot${oth}/$base"
            if try_mount_dev "$MAPPER/$oname" "$PRB_FS" "$omount" ro dynamic; then
                ok=$((ok + 1))
                # Also mount onto standard mountpoint if empty so every standard path works
                if ! mp_is_mounted "$mp"; then
                    if try_mount_dev "$MAPPER/$oname" "$PRB_FS" "$mp" ro dynamic; then
                        ln -snf "$MAPPER/$oname" "$MAPPER/$base" 2>/dev/null || true
                        log "FALLBACK $mp <- cross-slot $oname ($act overwritten)"
                    fi
                fi
            fi
        fi
    done
    log "=== MOUNT-ALL COMPLETE ($ok mount actions ok) ==="
    return 0
}

cmd_umount_all() {
    log "=== UNMOUNTING RESCUE & NON-STORAGE MOUNTS ==="
    local mp
    for mp in "$ROOT"/mnt/slot_*/* "$ROOT"/mnt/partdoc/* \
              "$ROOT/system_root" "$ROOT/system_ext" "$ROOT/vendor" "$ROOT/product" \
              "$ROOT/persist" "$ROOT/protect_f" "$ROOT/protect_s" \
              "$ROOT/nvdata" "$ROOT/nvcfg" "$ROOT/metadata"; do
        [ -d "$mp" ] || continue
        if mp_is_mounted "$mp"; then
            umount "$mp" 2>/dev/null || umount -l "$mp" 2>/dev/null || true
            info "unmounted $mp"
        fi
    done
    log "Done"
}

cmd_emergency_snapshot() {
    local dir d
    dir=$(pick_rescue_dir "Emergency-Snapshot")
    [ -n "$dir" ] || die "no writable storage mounted (/sdcard1 or /data)"
    mkdir -p "$dir" || die "cannot create $dir"
    log "Saving emergency recovery snapshot to $dir"
    for d in sda sdb sdc; do
        is_gpt_disk "$ROOT/dev/block/$d" || continue
        sgdisk --backup="$dir/gpt-$d.bin" "$ROOT/dev/block/$d" >/dev/null 2>&1 || true
    done
    if [ -e "$BYNAME/super" ]; then
        dd if="$BYNAME/super" of="$dir/super_lp_4m.bin" bs=4096 count=1024 2>/dev/null
    fi
    if [ -e "$BYNAME/userdata" ]; then
        dd if="$BYNAME/userdata" of="$dir/userdata_head_4m.bin" bs=4096 count=1024 2>/dev/null
    fi
    if [ -z "$ROOT" ] && [ -x /system/bin/twrp-tools.sh ]; then
        /system/bin/twrp-tools.sh backup-imei 2>&1 | tee -a "$LOG" || true
    fi
    (cd "$dir" && sha256sum *.bin > sha256sums.txt 2>/dev/null) || true
    sync
    log "Snapshot complete in $dir"
}

usage() {
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
}

[ $# -ge 1 ] || usage
cmd=$1; shift
case "$cmd" in
    scan|audit)        cmd_scan ;;
    diagnose)          [ $# -ge 1 ] || usage; cmd_diagnose "$1" ;;
    mount)             [ $# -ge 1 ] || usage; cmd_mount "$1" "${2:-}" "${3:-auto}" ;;
    mount-slot)        [ $# -ge 1 ] || usage; cmd_mount_slot "$1" "${2:-}" ;;
    mount-all)         cmd_mount_all ;;
    umount-all)        cmd_umount_all ;;
    sync-slot-dm)      cmd_sync_slot_dm "${1:-auto}" ;;
    boot-sync)         cmd_boot_sync ;;
    repair)            [ $# -ge 1 ] || usage; cmd_repair "$1" "${2:-safe}" ;;
    repair-all)        cmd_repair_all "${1:-safe}" ;;
    unshare)           [ $# -ge 1 ] || usage; cmd_unshare "$1" ;;
    rebuild-journal)   [ $# -ge 1 ] || usage; cmd_rebuild_journal "$1" ;;
    fix-gpt)           cmd_fix_gpt "${1:-all}" "${2:-safe}" ;;
    emergency-snapshot) cmd_emergency_snapshot ;;
    *)                 usage ;;
esac
