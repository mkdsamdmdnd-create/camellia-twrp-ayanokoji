#!/system/bin/bash
# gsi_flash.sh - One-Tap GSI Flash for Xiaomi camellia (zero fastbootd).
#
# Subcommands:
#   gsi_flash.sh probe <file>
#     Exit 0 if <file> looks like a single GSI (.img/.img.xz/.img.gz/.7z), else 1.
#   gsi_flash.sh plan <file> [slot]
#     Dry-run preflight: prints image info, vendor check, super resize plan & warnings.
#   gsi_flash.sh [--status_fd=FD] flash <file> [slot] [disable_vbmeta] [wipe_data] [auto_reboot]
#     Executes super resize (no fastbootd), live dm remap, parallel/chunked flash,
#     ext4 verification, vbmeta flags=3 patching, userdata F2FS + metadata wipe, setslot.

set -u

PATH=/sbin:/system/bin:/system/xbin:/system/sbin:$PATH
export PATH

GSI_ROOT=${GSI_ROOT:-${FB_ROOT:-}}
LPMETA_BIN=${LPMETA_BIN:-/system/bin/lpmeta}
DMCTL_BIN=${DMCTL_BIN:-/system/bin/partdmctl}
DMREMOVE_BIN=${DMREMOVE_BIN:-/system/bin/dmremove}
VBMETA_BIN=${VBMETA_BIN:-/system/bin/vbmeta-flash.sh}
PAYLOAD_BIN=${PAYLOAD_BIN:-/system/bin/payload_tool}
FF_BIN=${FF_BIN:-/system/bin/flash_folder}
SIMG2IMG_BIN=${SIMG2IMG_BIN:-/system/bin/simg2img}
SEVENZ_BIN=${SEVENZ_BIN:-/system/bin/7zz}
MAKEF2FS_BIN=${MAKEF2FS_BIN:-/system/bin/make_f2fs}
MKE2FS_BIN=${MKE2FS_BIN:-/system/bin/mke2fs}
BLKDISCARD_BIN=${BLKDISCARD_BIN:-/system/bin/blkdiscard}
UMOUNT_BIN=${UMOUNT_BIN:-}
BASH_BIN=${BASH_BIN:-$(command -v bash 2>/dev/null || echo /system/bin/bash)}
SH_BIN=${SH_BIN:-$([ -x /system/bin/sh ] && echo /system/bin/sh || echo "$BASH_BIN")}
GSI_REBOOT_BIN=${GSI_REBOOT_BIN:-reboot}
GSI_STATUS_FD=${GSI_STATUS_FD:-}
GSI_MIN_BYTES=${GSI_MIN_BYTES:-536870912}

WORK_DIR="/tmp/gsi_flash_$$"
EXTRACT_DIR=""
PIPE_BROKEN=0
STATUS_INITED=0
LAST_PCT=-1

cleanup() {
    if [ -n "${EXTRACT_DIR:-}" ] && [ -d "$EXTRACT_DIR" ]; then
        rm -rf "$EXTRACT_DIR" 2>/dev/null || true
    fi
    if [ -n "${WORK_DIR:-}" ] && [ -d "$WORK_DIR" ]; then
        rm -rf "$WORK_DIR" 2>/dev/null || true
    fi
}
trap cleanup EXIT INT TERM HUP

log() { printf '%s\n' "$*"; }
err() { printf 'ERROR: %s\n' "$*" >&2; }

emit_progress() {
    local pct=${1:-0}
    [ "$pct" -lt 0 ] 2>/dev/null && pct=0
    [ "$pct" -gt 100 ] 2>/dev/null && pct=100
    [ "$pct" -le "$LAST_PCT" ] && return 0
    LAST_PCT=$pct
    printf 'progress=%d\n' "$pct"
    if [ -n "${GSI_STATUS_FD:-}" ] && [ "$PIPE_BROKEN" -eq 0 ]; then
        if [ "$STATUS_INITED" -eq 0 ]; then
            if ! printf 'progress 1.0 0\n' >&"$GSI_STATUS_FD" 2>/dev/null; then
                PIPE_BROKEN=1
                return 0
            fi
            STATUS_INITED=1
        fi
        local frac=""
        if [ "$pct" -ge 100 ]; then
            frac="1.0000"
        else
            frac=$(printf '0.%02d00' "$pct")
        fi
        if ! printf 'set_progress %s\n' "$frac" >&"$GSI_STATUS_FD" 2>/dev/null; then
            PIPE_BROKEN=1
        fi
    fi
}

file_bytes() {
    local f=$1 sz=""
    if [ -b "$f" ] && command -v blockdev >/dev/null 2>&1; then
        sz=$(blockdev --getsize64 "$f" 2>/dev/null || echo "")
    fi
    [ -z "$sz" ] && sz=$(stat -c %s "$f" 2>/dev/null || echo "")
    [ -z "$sz" ] && sz=$(wc -c < "$f" 2>/dev/null | tr -d '[:space:]' || echo "")
    printf '%s' "${sz:-0}"
}

hex_at() {
    local f=$1 off=$2 cnt=$3
    dd if="$f" bs=1 skip="$off" count="$cnt" 2>/dev/null | od -An -v -t x1 | tr -d ' \t\r\n'
}

u32_le_at() {
    local h
    h=$(hex_at "$1" "$2" 4)
    [ ${#h} -eq 8 ] || { echo 0; return; }
    local b0=${h:0:2} b1=${h:2:2} b2=${h:4:2} b3=${h:6:2}
    echo $(( 16#$b3 * 16777216 + 16#$b2 * 65536 + 16#$b1 * 256 + 16#$b0 ))
}

detect_active_slot() {
    local cmdline="${GSI_ROOT%/}/proc/cmdline"
    [ -r "$cmdline" ] || cmdline="/proc/cmdline"
    if [ -r "$cmdline" ] && grep -q 'androidboot\.slot_suffix=_b' "$cmdline" 2>/dev/null; then
        echo b
    else
        echo a
    fi
}

normalize_slot() {
    local s=${1:-}
    case "${s,,}" in
        b|_b|1) echo b ;;
        a|_a|0) echo a ;;
        *) detect_active_slot ;;
    esac
}

classify_path_kind() {
    local p=${1:-}
    if [ -n "$GSI_ROOT" ]; then
        local rp=${GSI_ROOT%/}
        case "$p" in
            "$rp") p="/" ;;
            "$rp"/*) p="${p#$rp}" ;;
        esac
    fi
    case "$p" in
        /sdcard|/sdcard/*|/data|/data/*|/storage/emulated/*) echo internal ;;
        /sdcard1|/sdcard1/*|/external_sd|/external_sd/*|/usb-otg|/usb-otg/*) echo external ;;
        *) echo other ;;
    esac
}

is_known_non_gsi_img_name() {
    local b=${1##*/}
    b=${b,,}
    case "$b" in
        super.img|super_*.img|boot.img|boot_[ab].img|init_boot*.img|vendor_boot*.img|recovery.img|recovery_[ab].img|\
        vendor.img|vendor_[ab].img|odm.img|odm_[ab].img|product.img|product_[ab].img|system_ext.img|system_ext_[ab].img|mi_ext.img|mi_ext_[ab].img|\
        vbmeta.img|vbmeta_*.img|dtbo.img|dtbo_[ab].img|userdata.img|metadata.img|persist.img|\
        logo.img|logo_[ab].img|preloader*.img|lk.img|lk_[ab].img|tee.img|tee_[ab].img|scp.img|scp_[ab].img|spmfw*.img|\
        dpm.img|dpm_[ab].img|mcupm.img|mcupm_[ab].img|sspm.img|sspm_[ab].img|gz.img|gz_[ab].img|pi_img*.img|cam_vpu*.img|\
        md1img*.img|audio_dsp*.img|cache.img|misc.img|frp.img|nvram.img|nvdata.img|nvcfg.img|\
        protect1.img|protect2.img|proinfo.img|seccfg.img|efuse.img)
            return 0 ;;
    esac
    return 1
}

# Echoes: "ext4 <bytes>" or "sparse <uncompressed_bytes>" or returns 1.
inspect_img_header() {
    local f=$1
    [ -f "$f" ] || return 1
    local sz
    sz=$(file_bytes "$f")
    [ "${sz:-0}" -ge 2048 ] || return 1
    local m0 m1080 m4096
    m0=$(hex_at "$f" 0 4)
    case "$m0" in
        414e4452|564e4452|41564230|d00dfeed|43724155) return 1 ;; # ANDROID!, VNDRBOOT, AVB0, DTB, CrAU
    esac
    if [ "$m0" = "3aff26ed" ]; then
        local blk_sz total_blks
        blk_sz=$(u32_le_at "$f" 12)
        total_blks=$(u32_le_at "$f" 16)
        [ "$blk_sz" -ge 512 ] && [ "$total_blks" -gt 0 ] || return 1
        echo "sparse $(( blk_sz * total_blks ))"
        return 0
    fi
    m1080=$(hex_at "$f" 1080 2)
    if [ "$m1080" = "53ef" ]; then
        m4096=$(hex_at "$f" 4096 4)
        # Reject super/liblp geometry misnamed as .img
        [ "$m4096" = "67446c61" ] || [ "$m4096" = "616c4467" ] && return 1
        # Reject non-system partition ext4 labels / last_mounted paths
        local vol="" mnt=""
        vol=$(dd if="$f" bs=1 skip=1144 count=16 2>/dev/null | tr -d '\000' | tr '[:upper:]' '[:lower:]')
        mnt=$(dd if="$f" bs=1 skip=1160 count=64 2>/dev/null | tr -d '\000' | tr '[:upper:]' '[:lower:]')
        case "$vol" in
            vendor*|product*|system_ext*|odm*|userdata|data|metadata|persist|cache) return 1 ;;
        esac
        case "$mnt" in
            /vendor*|/product*|/system_ext*|/odm*|/data*|/metadata*|/persist*|/cache*) return 1 ;;
        esac
        echo "ext4 $sz"
        return 0
    fi
    return 1
}

archive_tool_avail() {
    [ -x "$SEVENZ_BIN" ] || command -v "$SEVENZ_BIN" >/dev/null 2>&1
}

# Outputs: "<mode> <uncompressed_bytes> <entry_name>"
# mode is one of: raw_ext4, raw_sparse, arc_7z, arc_xz, arc_gz
inspect_source() {
    local src=$1
    [ -f "$src" ] || return 1
    local lb=${src,,}
    if [[ "$lb" == *.img.xz ]] || [[ "$lb" == *.xz ]]; then
        if archive_tool_avail; then
            local slt="" usz=0
            slt=$("$SEVENZ_BIN" l -slt "$src" 2>/dev/null || true)
            usz=$(printf '%s\n' "$slt" | awk -F ' = ' '/^Size = /{s=$2+0; exit} END{printf "%d", s+0}')
            [ "${usz:-0}" -le 0 ] && usz=$(( $(file_bytes "$src") * 3 ))
            echo "arc_xz $usz ${src##*/}"
            return 0
        fi
        return 1
    fi
    if [[ "$lb" == *.img.gz ]] || [[ "$lb" == *.gz ]]; then
        local usz=0
        if archive_tool_avail; then
            local slt=""
            slt=$("$SEVENZ_BIN" l -slt "$src" 2>/dev/null || true)
            usz=$(printf '%s\n' "$slt" | awk -F ' = ' '/^Size = /{s=$2+0; exit} END{printf "%d", s+0}')
        elif command -v gzip >/dev/null 2>&1; then
            usz=$(gzip -l "$src" 2>/dev/null | awk 'NR==2{print $2+0}')
        fi
        [ "${usz:-0}" -le 0 ] && usz=$(( $(file_bytes "$src") * 3 ))
        echo "arc_gz $usz ${src##*/}"
        return 0
    fi
    if [[ "$lb" == *.7z ]]; then
        archive_tool_avail || return 1
        local slt="" parsed=""
        slt=$("$SEVENZ_BIN" l -slt "$src" 2>/dev/null) || return 1
        parsed=$(printf '%s\n' "$slt" | awk -F ' = ' '
            /^Path = / { p=$2; sz=0; dir=0 }
            /^Size = / { sz=$2+0 }
            /^Folder = \+/ { dir=1 }
            /^Attributes = .*D/ { dir=1 }
            /^$/ { if (p != "" && !dir) printf "%s\t%d\n", p, sz; p="" }
            END { if (p != "" && !dir) printf "%s\t%d\n", p, sz }
        ')
        local has_rom=0 nimg=0 img_entry="" img_sz=0 path sz base lb_b
        while IFS=$'\t' read -r path sz; do
            [ -z "$path" ] && continue
            base=${path##*/}; lb_b=${base,,}
            case "$lb_b" in
                payload.bin|flash_all*.sh|flashall*.sh|flash_all*.bat|flashall*.bat|*flash*.sh|*flash*.bat)
                    has_rom=1; break ;;
                *.img)
                    if is_known_non_gsi_img_name "$base"; then
                        has_rom=1; break
                    fi
                    nimg=$((nimg + 1))
                    img_entry=$path
                    img_sz=$sz
                    ;;
            esac
        done <<< "$parsed"
        [ "$has_rom" -eq 0 ] && [ "$nimg" -eq 1 ] && [ "${img_sz:-0}" -gt 0 ] || return 1
        echo "arc_7z $img_sz $img_entry"
        return 0
    fi
    local info=""
    info=$(inspect_img_header "$src") || return 1
    local kind=${info%% *} bytes=${info#* }
    if [ "$kind" = "sparse" ]; then
        echo "raw_sparse $bytes ${src##*/}"
    else
        echo "raw_ext4 $bytes ${src##*/}"
    fi
    return 0
}

peek_compressed_magic_ok() {
    local src=$1 lb=${1,,}
    local tmp_hdr="/tmp/gsi_probe_hdr_$$.bin"
    rm -f "$tmp_hdr" 2>/dev/null || true
    if archive_tool_avail; then
        "$SEVENZ_BIN" e -y -so "$src" 2>/dev/null | dd of="$tmp_hdr" bs=4096 count=2 2>/dev/null || true
    elif [[ "$lb" == *.gz ]] && command -v gzip >/dev/null 2>&1; then
        gzip -dc "$src" 2>/dev/null | dd of="$tmp_hdr" bs=4096 count=2 2>/dev/null || true
    fi
    if [ ! -s "$tmp_hdr" ]; then
        rm -f "$tmp_hdr" 2>/dev/null || true
        return 1
    fi
    local ok=1 m0 m1080
    m0=$(hex_at "$tmp_hdr" 0 4)
    m1080=$(hex_at "$tmp_hdr" 1080 2)
    if [ "$m0" = "3aff26ed" ] || [ "$m1080" = "53ef" ]; then
        ok=0
    fi
    rm -f "$tmp_hdr" 2>/dev/null || true
    return "$ok"
}

cmd_probe() {
    local src=${1:-}
    [ -f "$src" ] || return 1
    local base=${src##*/} lb=${src,,}
    case "$lb" in
        *.tar.xz|*.tar.gz|*.tgz)
            return 1
            ;;
        *.img.xz|*.img.gz)
            local meta=""
            meta=$(inspect_source "$src") || return 1
            local rest=${meta#* }
            local sz=${rest%% *}
            [ "${sz:-0}" -ge "$GSI_MIN_BYTES" ] || return 1
            peek_compressed_magic_ok "$src"
            return $?
            ;;
        *.7z)
            local meta=""
            meta=$(inspect_source "$src") || return 1
            local rest=${meta#* }
            local sz=${rest%% *}
            [ "${sz:-0}" -ge "$GSI_MIN_BYTES" ] || return 1
            return 0
            ;;
        *.img)
            is_known_non_gsi_img_name "$base" && [ "${base,,}" != "system.img" ] && return 1
            local meta=""
            meta=$(inspect_source "$src") || return 1
            local rest=${meta#* }
            local sz=${rest%% *}
            [ "${sz:-0}" -ge "$GSI_MIN_BYTES" ] || return 1
            if [ "${base,,}" = "system.img" ]; then
                local dir=""
                dir=$(dirname "$src")
                if [ -f "$dir/boot.img" ] || [ -f "$dir/super.img" ]; then
                    return 1
                fi
            fi
            return 0
            ;;
    esac
    return 1
}

resolve_dev() {
    local name=$1 slot=${2:-}
    local roots=()
    if [ -n "$GSI_ROOT" ]; then
        local rp=${GSI_ROOT%/}
        roots=("$rp/dev/block/by-name" "$rp/dev/block/mapper" "$rp/dev/block")
    else
        roots=(/dev/block/by-name /dev/block/platform/bootdevice/by-name /dev/block/mapper /dev/block)
    fi
    local r
    for r in "${roots[@]}"; do
        [ -n "$slot" ] && [ -e "$r/${name}_${slot}" ] && { printf '%s' "$r/${name}_${slot}"; return 0; }
        [ -e "$r/$name" ] && { printf '%s' "$r/$name"; return 0; }
    done
    return 1
}

run_lpmeta() {
    local sidx=$1; shift
    local super_dev=""
    if [ -n "$GSI_ROOT" ]; then
        super_dev=$(resolve_dev super "") || super_dev=""
        LP_SUPER="$super_dev" LP_SLOT="$sidx" "$BASH_BIN" "$LPMETA_BIN" "$@"
    else
        LP_SLOT="$sidx" "$BASH_BIN" "$LPMETA_BIN" "$@"
    fi
}

lp_part_mib() {
    local sidx=$1 pname=$2
    run_lpmeta "$sidx" size "$pname" 2>/dev/null || echo ""
}

lp_largest_gap_mib() {
    local sidx=$1 out=""
    out=$(run_lpmeta "$sidx" free 2>/dev/null || true)
    printf '%s\n' "$out" | awk '/^free:/ { g=$2; gsub(/[^0-9]/,"",g); if (g+0 > m) m=g+0 } END { printf "%d", m+0 }'
}

EXTRACT_WHERE=""

pick_extract_dir() {
    local src=$1 need_bytes=$2
    EXTRACT_DIR=""
    EXTRACT_WHERE=""
    local sd=""
    if [ -n "$GSI_ROOT" ]; then
        sd="${GSI_ROOT%/}/sdcard"
    else
        sd="/sdcard"
    fi
    local avail_kb=0 need_kb=$(( (need_bytes + 33554432 + 1023) / 1024 ))
    if [ -d "$sd" ] && [ -w "$sd" ]; then
        local mounted=1
        if [ -z "$GSI_ROOT" ] && ! grep -qE '[[:space:]]/(sdcard|data)([[:space:]]|$)' /proc/mounts 2>/dev/null; then
            mounted=0
        fi
        if [ "$mounted" -eq 1 ]; then
            avail_kb=$(df -k "$sd" 2>/dev/null | awk 'NR==2{print $4+0}')
            if [ "${avail_kb:-0}" -ge "$need_kb" ]; then
                EXTRACT_DIR="$sd/.twrp_extract_gsi_$$"
                EXTRACT_WHERE="internal"
                return 0
            fi
        fi
    fi
    local sdir=""
    sdir=$(dirname "$src")
    if [ -d "$sdir" ] && [ -w "$sdir" ]; then
        avail_kb=$(df -k "$sdir" 2>/dev/null | awk 'NR==2{print $4+0}')
        if [ "${avail_kb:-0}" -ge "$need_kb" ]; then
            EXTRACT_DIR="$sdir/.twrp_extract_gsi_$$"
            EXTRACT_WHERE="source_dir"
            return 0
        fi
    fi
    return 1
}

teardown_userdata_dm() {
    if [ -x "$DMCTL_BIN" ] || command -v "$DMCTL_BIN" >/dev/null 2>&1; then
        "$DMCTL_BIN" remove userdata >/dev/null 2>&1 || true
    fi
    if [ -x "$DMREMOVE_BIN" ] || command -v "$DMREMOVE_BIN" >/dev/null 2>&1; then
        "$DMREMOVE_BIN" userdata >/dev/null 2>&1 || true
    fi
}

unmount_system_paths() {
    local mp=""
    for mp in /system_root /system; do
        if [ -n "${UMOUNT_BIN:-}" ]; then
            "$UMOUNT_BIN" "$mp" >/dev/null 2>&1 || true
        else
            umount "$mp" >/dev/null 2>&1 || umount -l "$mp" >/dev/null 2>&1 || true
        fi
    done
}

unmount_data_paths() {
    local mp=""
    for mp in /sdcard /data/media/0 /data/media /data /metadata; do
        if [ -n "${UMOUNT_BIN:-}" ]; then
            "$UMOUNT_BIN" "$mp" >/dev/null 2>&1 || true
        else
            umount "$mp" >/dev/null 2>&1 || true
        fi
    done
}

raw_wipe_block() {
    local dev=$1
    if [ -n "$BLKDISCARD_BIN" ] && [ -x "$BLKDISCARD_BIN" ]; then
        "$BLKDISCARD_BIN" "$dev" 2>/dev/null && return 0
    fi
    local sz=0
    sz=$(file_bytes "$dev")
    if [ "${sz:-0}" -gt 0 ] && [ "$sz" -le 67108864 ]; then
        local cnt=$((sz / 4096)) rem=$((sz % 4096))
        [ "$cnt" -gt 0 ] && { dd if=/dev/zero of="$dev" bs=4096 count="$cnt" conv=notrunc 2>/dev/null || return 1; }
        [ "$rem" -gt 0 ] && { dd if=/dev/zero of="$dev" bs=1 seek=$((cnt * 4096)) count="$rem" conv=notrunc 2>/dev/null || return 1; }
        sync 2>/dev/null || true
        return 0
    fi
    dd if=/dev/zero of="$dev" bs=65536 count=256 conv=fsync 2>/dev/null || dd if=/dev/zero of="$dev" bs=65536 count=256 conv=notrunc 2>/dev/null
    sync 2>/dev/null || true
}

format_userdata_f2fs() {
    local dev=$1
    if [ -x "$MAKEF2FS_BIN" ] || command -v "$MAKEF2FS_BIN" >/dev/null 2>&1; then
        if "$MAKEF2FS_BIN" -f -g android -O extra_attr,project_quota,inode_checksum,sb_checksum "$dev" 2>/dev/null; then
            return 0
        fi
        "$MAKEF2FS_BIN" -f -g android "$dev"
        return $?
    fi
    "$MKE2FS_BIN" -t ext4 -F "$dev"
}

check_vendor_and_plan() {
    local slot=$1 need_mib=$2 mode=$3
    local sidx=0 other=1
    [ "$slot" = "b" ] && { sidx=1; other=0; }

    local v_mib=""
    v_mib=$(lp_part_mib "$sidx" "vendor_${slot}")
    if [ -z "$v_mib" ] || [ "$v_mib" -le 0 ] 2>/dev/null; then
        err "vendor_${slot} does not exist or is empty in super slot ${sidx} (flash base ROM before GSI)"
        return 1
    fi

    local cur_mib=""
    cur_mib=$(lp_part_mib "$sidx" "system_${slot}")
    if [ -z "$cur_mib" ]; then
        err "system_${slot} not found in super slot ${sidx}"
        return 1
    fi

    log "Target: system_${slot} (current ${cur_mib} MiB, vendor_${slot}=${v_mib} MiB)"
    log "Needed: ${need_mib} MiB"

    if [ "$cur_mib" -ge "$need_mib" ]; then
        log "Super plan: system_${slot} already fits (${cur_mib} >= ${need_mib} MiB)"
        return 0
    fi

    local add_mib=$((need_mib - cur_mib))
    local gap_mib
    gap_mib=$(lp_largest_gap_mib "$sidx")
    log "Super plan: grow system_${slot} by +${add_mib} MiB (largest gap=${gap_mib} MiB)"

    if [ "$gap_mib" -lt "$add_mib" ]; then
        # Check stale same-suffix partitions in inactive slot (e.g. *_a inside slot 1)
        local other_list="" pname psuf_del=()
        other_list=$(run_lpmeta "$other" list "_${slot}" 2>/dev/null || true)
        while read -r pname pmib _; do
            [ -z "${pname:-}" ] && continue
            local mnum=${pmib%MiB}
            if [[ "$pname" == *"_${slot}" ]] && [ "${mnum:-0}" -gt 0 ] 2>/dev/null; then
                psuf_del+=("$pname")
            fi
        done <<< "$other_list"
        if [ ${#psuf_del[@]} -gt 0 ]; then
            log "  - Clean stale _${slot} entries from inactive metadata slot ${other}: ${psuf_del[*]}"
            if [ "$mode" = "exec" ]; then
                for pname in "${psuf_del[@]}"; do
                    run_lpmeta "$other" delete "$pname" || return 1
                done
                gap_mib=$(lp_largest_gap_mib "$sidx")
            else
                # Estimate gap including reclaimed extents for plan preview
                local freed=0 p
                for p in "${psuf_del[@]}"; do
                    local pm
                    pm=$(lp_part_mib "$other" "$p")
                    freed=$((freed + ${pm:-0}))
                done
                gap_mib=$((gap_mib + freed))
            fi
        fi
    fi

    if [ "$gap_mib" -lt "$add_mib" ]; then
        local prod_mib
        prod_mib=$(lp_part_mib "$sidx" "product_${slot}")
        if [ "${prod_mib:-0}" -gt 0 ] 2>/dev/null; then
            log "  - Delete product_${slot} (${prod_mib} MiB) to free space (vendor_${slot}/odm_${slot} untouched)"
            if [ "$mode" = "exec" ]; then
                run_lpmeta "$sidx" delete "product_${slot}" || return 1
                gap_mib=$(lp_largest_gap_mib "$sidx")
            else
                gap_mib=$((gap_mib + prod_mib))
            fi
        fi
    fi

    if [ "$gap_mib" -lt "$add_mib" ]; then
        local miext_mib
        miext_mib=$(lp_part_mib "$sidx" "mi_ext_${slot}")
        if [ "${miext_mib:-0}" -gt 0 ] 2>/dev/null; then
            log "  - Delete mi_ext_${slot} (${miext_mib} MiB) to free space (vendor_${slot}/odm_${slot} untouched)"
            if [ "$mode" = "exec" ]; then
                run_lpmeta "$sidx" delete "mi_ext_${slot}" || return 1
                gap_mib=$(lp_largest_gap_mib "$sidx")
            else
                gap_mib=$((gap_mib + miext_mib))
            fi
        fi
    fi

    if [ "$gap_mib" -lt "$add_mib" ]; then
        err "Insufficient free gap in super (${gap_mib} MiB available, need +${add_mib} MiB); vendor/odm protected"
        return 1
    fi

    if [ "$mode" = "exec" ]; then
        run_lpmeta "$sidx" grow "system_${slot}" "$need_mib" || return 1
        run_lpmeta "$sidx" check || return 1
    fi
    return 0
}

cmd_plan() {
    local src=${1:-} slot
    slot=$(normalize_slot "${2:-}")
    [ -f "$src" ] || { err "file not found: $src"; return 1; }
    local meta=""
    meta=$(inspect_source "$src") || { err "not a valid raw ext4 / sparse / .img.xz / .img.gz / .7z GSI"; return 1; }
    local kind=${meta%% *} rest=${meta#* }
    local bytes=${rest%% *} entry=${rest#* }
    local mib=$(( (bytes + 1048575) / 1048576 ))
    log "GSI Image: ${src##*/} ($kind, $((bytes / 1048576)) MiB / $bytes bytes)"
    [ "$kind" = "arc_7z" ] && log "Archive Entry: $entry"
    check_vendor_and_plan "$slot" "$mib" plan || return 1
    if [ "$(classify_path_kind "$src")" = "internal" ]; then
        log "WARNING: GSI is on internal /sdcard — GSI will flash & verify FIRST, then Format Data runs strictly last"
    fi
    log "AVB vbmeta flags=3 + F2FS userdata + metadata wipe ready (zero fastbootd)"
    return 0
}

WORK_IMG=""

extract_compressed_gsi() {
    local src=$1 kind=$2 entry=$3 need_bytes=$4
    WORK_IMG=""
    pick_extract_dir "$src" "$need_bytes" || {
        err "not enough free space on /sdcard or source storage to extract GSI"
        return 1
    }
    local where=$EXTRACT_WHERE
    mkdir -p "$EXTRACT_DIR" || { err "cannot create extract dir: $EXTRACT_DIR"; return 1; }
    log "Extracting compressed GSI to $EXTRACT_DIR ($where)..."
    local out_img="$EXTRACT_DIR/gsi_extracted.img"
    case "$kind" in
        arc_7z)
            "$SEVENZ_BIN" x -y -mmt=8 -o"$EXTRACT_DIR" "$src" "$entry" >/dev/null 2>"$WORK_DIR/7z.err" || {
                err "7zz extraction failed for $src"
                cat "$WORK_DIR/7z.err" >&2 2>/dev/null || true
                return 1
            }
            if [ -f "$EXTRACT_DIR/$entry" ]; then
                out_img="$EXTRACT_DIR/$entry"
            else
                local found=""
                found=$(find "$EXTRACT_DIR" -type f -name '*.img' | head -n 1)
                [ -n "$found" ] && [ -f "$found" ] && out_img="$found"
            fi
            ;;
        arc_xz)
            "$SEVENZ_BIN" e -y -so "$src" > "$out_img" 2>"$WORK_DIR/7z.err" || {
                err "xz decompression failed for $src"
                cat "$WORK_DIR/7z.err" >&2 2>/dev/null || true
                return 1
            }
            ;;
        arc_gz)
            if archive_tool_avail; then
                "$SEVENZ_BIN" e -y -so "$src" > "$out_img" 2>"$WORK_DIR/7z.err" || {
                    err "gz decompression failed for $src"
                    return 1
                }
            else
                gzip -dc "$src" > "$out_img" || { err "gzip decompression failed"; return 1; }
            fi
            ;;
    esac
    [ -f "$out_img" ] || { err "extracted GSI image missing"; return 1; }
    WORK_IMG="$out_img"
}

write_gsi_image() {
    local img=$1 slot=$2 target_dev=$3 raw_bytes=$4
    if [ -x "$FF_BIN" ] || command -v "$FF_BIN" >/dev/null 2>&1; then
        local mf="$WORK_DIR/gsi_batch.tsv"
        printf 'system\t%s\t-\t%s\n' "$slot" "$img" > "$mf"
        local ff_args=()
        [ -n "$GSI_ROOT" ] && ff_args+=(--root "$GSI_ROOT")
        ff_args+=(--slot "_$slot")
        local fifo="$WORK_DIR/ff.fifo"
        mkfifo "$fifo"
        "$FF_BIN" batch "${ff_args[@]}" "$mf" > "$fifo" 2>&1 &
        local ff_pid=$!
        local line=""
        while IFS= read -r line; do
            case "$line" in
                progress=*)
                    local rp=${line#progress=}
                    case "$rp" in
                        *[!0-9]*|"") ;;
                        *)
                            local sc=$(( (rp * 85) / 100 ))
                            [ "$sc" -gt 85 ] && sc=85
                            [ "$sc" -lt 1 ] && sc=1
                            emit_progress "$sc"
                            ;;
                    esac
                    ;;
                *)
                    printf '%s\n' "$line"
                    ;;
            esac
        done < "$fifo"
        rm -f "$fifo"
        wait "$ff_pid" || return 1
        emit_progress 85
        return 0
    fi

    local m0
    m0=$(hex_at "$img" 0 4)
    if [ "$m0" = "3aff26ed" ]; then
        "$SIMG2IMG_BIN" "$img" "$target_dev" || return 1
        emit_progress 85
        return 0
    fi

    local chunk_mb=32
    local chunk_bytes=$((chunk_mb * 1048576))
    local total_chunks=$(( (raw_bytes + chunk_bytes - 1) / chunk_bytes ))
    local i=0
    while [ "$i" -lt "$total_chunks" ]; do
        dd if="$img" of="$target_dev" bs=4194304 skip=$((i * 8)) seek=$((i * 8)) count=8 conv=notrunc 2>/dev/null || return 1
        i=$((i + 1))
        local pct=$(( (i * 85) / total_chunks ))
        [ "$pct" -lt 1 ] && pct=1
        emit_progress "$pct"
    done
    sync 2>/dev/null || true
    return 0
}

cmd_flash() {
    local src=${1:-}
    [ -f "$src" ] || { err "GSI file not found: $src"; return 1; }
    local slot
    slot=$(normalize_slot "${2:-}")
    local disable_vbmeta=${3:-1}
    local wipe_data=${4:-1}
    local auto_reboot=${5:-0}
    local sidx=0
    [ "$slot" = "b" ] && sidx=1

    mkdir -p "$WORK_DIR" || return 1
    emit_progress 0

    local meta=""
    meta=$(inspect_source "$src") || { err "unsupported or invalid GSI file: $src"; return 1; }
    local kind=${meta%% *} rest=${meta#* }
    local bytes=${rest%% *} entry=${rest#* }

    local work_img="$src"
    if [ "$kind" = "arc_7z" ] || [ "$kind" = "arc_xz" ] || [ "$kind" = "arc_gz" ]; then
        extract_compressed_gsi "$src" "$kind" "$entry" "$bytes" || return 1
        work_img="$WORK_IMG"
        local post_info=""
        post_info=$(inspect_img_header "$work_img") || {
            err "extracted file is neither raw ext4 nor Android sparse: $work_img"
            return 1
        }
        bytes=${post_info#* }
        kind="raw_${post_info%% *}"
    fi

    local need_mib=$(( (bytes + 1048575) / 1048576 ))
    log "[1/5] Pre-flight & super resize for system_${slot} (${need_mib} MiB)..."
    check_vendor_and_plan "$slot" "$need_mib" exec || return 1
    emit_progress 5

    unmount_system_paths

    # Live-remap system_<slot> via partdmctl (no fastbootd)
    if [ -x "$DMCTL_BIN" ] || command -v "$DMCTL_BIN" >/dev/null 2>&1; then
        local dm_args=""
        dm_args=$(run_lpmeta "$sidx" dm-args "system_${slot}" 2>/dev/null || true)
        if [ -n "$dm_args" ]; then
            "$DMCTL_BIN" remove "system_${slot}" >/dev/null 2>&1 || true
            if [ -x "$DMREMOVE_BIN" ] || command -v "$DMREMOVE_BIN" >/dev/null 2>&1; then
                "$DMREMOVE_BIN" "system_${slot}" >/dev/null 2>&1 || true
            fi
            # shellcheck disable=SC2086
            "$DMCTL_BIN" map "system_${slot}" rw $dm_args || {
                err "partdmctl map system_${slot} failed"
                return 1
            }
        fi
    fi

    local target_dev=""
    target_dev=$(resolve_dev "system_${slot}" "") || {
        err "target mapper device missing for system_${slot}"
        return 1
    }
    local dev_sz
    dev_sz=$(file_bytes "$target_dev")
    if [ "${dev_sz:-0}" -lt "$bytes" ]; then
        err "target $target_dev ($dev_sz bytes) is smaller than GSI ($bytes bytes)"
        return 1
    fi

    log "[2/5] Flashing GSI to $target_dev..."
    write_gsi_image "$work_img" "$slot" "$target_dev" "$bytes" || {
        err "failed writing GSI to $target_dev"
        return 1
    }
    sync 2>/dev/null || true

    log "[3/5] Verifying written ext4 superblock on system_${slot}..."
    local m1080
    m1080=$(hex_at "$target_dev" 1080 2)
    if [ "$m1080" != "53ef" ]; then
        err "ext4 magic missing at offset 1080 on $target_dev (got '$m1080' != 53ef); aborting before wipe"
        return 1
    fi
    local gsi_ver="Android" gsi_id=""
    if [ -z "$GSI_ROOT" ]; then
        mkdir -p "$WORK_DIR/syschk"
        if mount -o ro "$target_dev" "$WORK_DIR/syschk" 2>/dev/null; then
            gsi_ver=$(grep -m1 '^ro\.system\.build\.version\.release=' \
                "$WORK_DIR/syschk/system/build.prop" "$WORK_DIR/syschk/build.prop" 2>/dev/null | cut -d= -f2 || true)
            gsi_id=$(grep -m1 '^ro\.build\.display\.id=' \
                "$WORK_DIR/syschk/system/build.prop" "$WORK_DIR/syschk/build.prop" 2>/dev/null | cut -d= -f2 || true)
            umount "$WORK_DIR/syschk" 2>/dev/null || umount -l "$WORK_DIR/syschk" 2>/dev/null || true
            [ -n "$gsi_ver" ] || gsi_ver="Android"
        fi
    fi
    log "  Verified ext4 on system_${slot} (Android $gsi_ver${gsi_id:+ / $gsi_id})"
    emit_progress 87

    if [ "$disable_vbmeta" = "1" ]; then
        log "[4/5] Disabling AVB on slot _${slot} vbmeta partitions (flags=3)..."
        if [ -x "$VBMETA_BIN" ] || command -v "$VBMETA_BIN" >/dev/null 2>&1; then
            mkdir -p "$WORK_DIR/vbm"
            local vpart
            for vpart in vbmeta vbmeta_system vbmeta_vendor; do
                local vdev=""
                vdev=$(resolve_dev "$vpart" "$slot") || continue
                dd if="$vdev" of="$WORK_DIR/vbm/${vpart}_${slot}.img" bs=4096 count=16 2>/dev/null || continue
                VB_ROOT="${GSI_ROOT:-}" VB_SLOT="_${slot}" "$SH_BIN" "$VBMETA_BIN" "/$vpart" "$WORK_DIR/vbm" "${vpart}_${slot}.img" 0 || {
                    err "vbmeta-flash failed on ${vpart}_${slot}"
                    return 1
                }
            done
            VB_ROOT="${GSI_ROOT:-}" VB_SLOT="_${slot}" "$SH_BIN" "$VBMETA_BIN" status || true
        else
            log "  NOTE: $VBMETA_BIN not available; skipping vbmeta"
        fi
    else
        log "[4/5] AVB vbmeta patching skipped (unchecked)"
    fi
    emit_progress 92

    # Clean extraction temp folder before touching /data
    if [ -n "${EXTRACT_DIR:-}" ] && [ -d "$EXTRACT_DIR" ]; then
        rm -rf "$EXTRACT_DIR" 2>/dev/null || true
        EXTRACT_DIR=""
    fi

    if [ "$wipe_data" = "1" ]; then
        log "[5/5] Formatting userdata (F2FS android+project_quota) & raw-erasing metadata..."
        cd / 2>/dev/null || true
        sync 2>/dev/null || true
        unmount_data_paths
        teardown_userdata_dm

        local ud_dev="" md_dev=""
        if ud_dev=$(resolve_dev "userdata" ""); then
            raw_wipe_block "$ud_dev" || { err "userdata discard/zero failed"; return 1; }
            format_userdata_f2fs "$ud_dev" || { err "userdata F2FS format failed"; return 1; }
        else
            err "userdata block device not found"
            return 1
        fi
        if md_dev=$(resolve_dev "metadata" ""); then
            raw_wipe_block "$md_dev" || { err "metadata raw-erase failed"; return 1; }
        fi
    else
        log "[5/5] Format Data / metadata erase skipped (unchecked)"
    fi
    emit_progress 99

    if [ -x "$PAYLOAD_BIN" ] || command -v "$PAYLOAD_BIN" >/dev/null 2>&1; then
        if [ -z "$GSI_ROOT" ] || [ -e "${GSI_ROOT%/}/dev/block/by-name/misc" ]; then
            "$PAYLOAD_BIN" setslot "$slot" 2>/dev/null || log "  NOTE: setslot $slot skipped"
        fi
    fi

    sync 2>/dev/null || true
    emit_progress 100
    log "DONE: GSI flashed to slot _${slot} | Android=${gsi_ver} | AVB=${disable_vbmeta} | Wipe=${wipe_data}"

    if [ "$auto_reboot" = "1" ]; then
        log "Rebooting to System (Slot _${slot})..."
        "$GSI_REBOOT_BIN"
    fi
    return 0
}

while [ $# -gt 0 ]; do
    case "$1" in
        --status_fd=*) GSI_STATUS_FD=${1#--status_fd=}; shift ;;
        --status_fd) GSI_STATUS_FD=${2:-}; shift 2 ;;
        --root=*) GSI_ROOT=${1#--root=}; shift ;;
        --root) GSI_ROOT=${2:-}; shift 2 ;;
        *) break ;;
    esac
done

case "${1:-}" in
    probe) shift; cmd_probe "$@" ;;
    plan)  shift; cmd_plan "$@" ;;
    flash) shift; cmd_flash "$@" ;;
    --version|-V) echo "gsi_flash 1.0 (camellia)"; exit 0 ;;
    *)
        echo "Usage: gsi_flash.sh [--status_fd=N] probe|plan|flash <file> [args...]" >&2
        exit 1
        ;;
esac
