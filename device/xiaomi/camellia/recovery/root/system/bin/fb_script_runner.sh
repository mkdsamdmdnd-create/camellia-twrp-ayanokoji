#!/system/bin/bash
# fb_script_runner.sh - Smart Flash planner/executor for TWRP.
#
# Usage:
#   fb_script_runner.sh plan <folder|.img|.rar|.7z|.sh|.bat>
#   fb_script_runner.sh exec <folder|.img|.rar|.7z|.sh|.bat>
#   fb_script_runner.sh --getvar <name>
#   fb_script_runner.sh --shim <fastboot args...>   (internal)
#
# The runner inspects the selected item:
#   * folder / .img  -> flash_folder batch (8-worker parallel engine)
#   * .rar / .7z     -> payload.bin -> payload_tool, flash script -> translator,
#                       loose *.img -> flash_folder batch
#   * .sh / .bat     -> fastboot script translator
#
# It captures every fastboot command with a PATH shim, then produces a dry-run
# plan or executes it.  Consecutive flash commands are combined into one
# flash_folder batch manifest.  Protected partitions (preloader, seccfg, nvram,
# ...) are always skipped with a warning.
set -u

SELF=${BASH_SOURCE[0]:-$0}
if [[ "$SELF" != /* ]]; then
    SELF="$(cd "$(dirname "$SELF")" 2>/dev/null && pwd)/${SELF##*/}"
fi

FF_BIN=${FF_BIN:-/system/bin/flash_folder}
LPMETA_BIN=${LPMETA_BIN:-/system/bin/lpmeta}
PAYLOAD_BIN=${PAYLOAD_BIN:-/system/bin/payload_tool}
UNRAR_BIN=${UNRAR_BIN:-/system/bin/7zz}
MKE2FS_BIN=${MKE2FS_BIN:-/system/bin/mke2fs}
MAKEF2FS_BIN=${MAKEF2FS_BIN:-/system/bin/make_f2fs}
BLKDISCARD_BIN=${BLKDISCARD_BIN:-/system/bin/blkdiscard}
UMOUNT_BIN=${UMOUNT_BIN:-}
BASH_BIN=${BASH_BIN:-/system/bin/bash}
SHIM_BIN=${SHIM_BIN:-/system/bin/fb_shim}
FB_ROOT=${FB_ROOT:-}
FB_SLOT=${FB_SLOT:-}
FB_STATE_DIR=${FB_STATE_DIR:-}

RUN_MODE=plan
TARGET_PATH=""
GETVAR_VAR=""
CUR_SLOT_LETTER=a
CUR_SLOT_SUFFIX=_a
RAW_SOURCE_KIND="other"
FF_THREADS=${FF_THREADS:-8}
WORK_DIR=""
SOURCE_TMP=""
EXTRACT_DIR=""
EXTRACT_REASON=""
QUEUE_FILE=""
SCRIPT_DIR=""
HAD_ERROR=0
BATCH_SEQ=0
BATCH_HAS_USERDATA=0
BATCH_HAS_SUPER=0
AUTO_WIPE_USERDATA=0
AUTO_WIPE_SLOT=a
declare -a BATCH_LINES=()
declare -a SHIM_ARGS=()

cleanup() {
    if [ -n "${SOURCE_TMP:-}" ] && [ -d "$SOURCE_TMP" ]; then
        rm -rf "$SOURCE_TMP" 2>/dev/null || true
    fi
    if [ -n "${EXTRACT_DIR:-}" ] && [ -d "$EXTRACT_DIR" ]; then
        rm -rf "$EXTRACT_DIR" 2>/dev/null || true
    fi
    if [ -n "${WORK_DIR:-}" ] && [ -d "$WORK_DIR" ]; then
        rm -rf "$WORK_DIR" 2>/dev/null || true
    fi
}
trap cleanup EXIT INT TERM HUP

err() { printf 'ERROR: %s\n' "$*" >&2; }
note() { printf 'NOTE: %s\n' "$*"; }

# ---------------- argument parsing / slot detection ----------------

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --shim)
                RUN_MODE=shim
                shift
                SHIM_ARGS=("$@")
                return 0
                ;;
            --getvar)
                RUN_MODE=getvar
                shift
                GETVAR_VAR=${1:-}
                return 0
                ;;
            --root) FB_ROOT=${2:-}; shift 2 ;;
            --slot) FB_SLOT=${2:-}; shift 2 ;;
            --flash-folder) FF_BIN=${2:-}; shift 2 ;;
            --lpmeta) LPMETA_BIN=${2:-}; shift 2 ;;
            --payload-tool) PAYLOAD_BIN=${2:-}; shift 2 ;;
            --unrar) UNRAR_BIN=${2:-}; shift 2 ;;
            --mke2fs) MKE2FS_BIN=${2:-}; shift 2 ;;
            --make-f2fs) MAKEF2FS_BIN=${2:-}; shift 2 ;;
            --umount) UMOUNT_BIN=${2:-}; shift 2 ;;
            --bash) BASH_BIN=${2:-}; shift 2 ;;
            --shim-bin) SHIM_BIN=${2:-}; shift 2 ;;
            plan|exec)
                RUN_MODE=$1
                shift
                TARGET_PATH=${1:-}
                shift
                ;;
            *)
                err "unknown argument: $1"
                exit 2
                ;;
        esac
    done
}

init_slot() {
    local s=$FB_SLOT
    if [ -z "$s" ] && [ -r /proc/cmdline ]; then
        local cmdline=""
        IFS= read -r cmdline < /proc/cmdline 2>/dev/null || true
        if [[ $cmdline =~ androidboot\.slot_suffix=_([ab]) ]]; then
            s=${BASH_REMATCH[1]}
        fi
    fi
    s=${s#_}
    s=${s,,}
    case "$s" in
        b) CUR_SLOT_LETTER=b ;;
        *) CUR_SLOT_LETTER=a ;;
    esac
    CUR_SLOT_SUFFIX="_${CUR_SLOT_LETTER}"
}

# ---------------- fastboot query helpers ----------------

fb_root_path() {
    local p=$1
    if [ -n "$FB_ROOT" ]; then
        printf '%s%s' "${FB_ROOT%/}" "$p"
    else
        printf '%s' "$p"
    fi
}

fb_resolve_dev() {
    local part=$1 letter=${2:-$CUR_SLOT_LETTER}
    local prefix=""
    [ -n "$FB_ROOT" ] && prefix="${FB_ROOT%/}"
    local cands=()
    case "$part" in
        *_a|*_b) cands+=("$part") ;;
        *) cands+=("${part}_${letter}" "$part") ;;
    esac
    local c p
    for c in "${cands[@]}"; do
        for p in "$prefix/dev/block/by-name/$c" "$prefix/dev/block/mapper/$c"; do
            if [ -e "$p" ]; then
                printf '%s' "$p"
                return 0
            fi
        done
    done
    return 1
}

fb_getvar_value() {
    local var=$1
    case "$var" in
        current-slot)
            printf '%s' "$CUR_SLOT_LETTER"
            ;;
        product)
            printf 'camellia'
            ;;
        slot-count)
            printf '2'
            ;;
        max-download-size)
            printf '0x10000000'
            ;;
        serialno)
            printf 'camellia'
            ;;
        unlocked)
            printf 'no'
            ;;
        is-logical:*)
            local p=${var#is-logical:}
            if [ -x "$LPMETA_BIN" ] && LP_SLOT=$([ "$CUR_SLOT_LETTER" = b ] && echo 1 || echo 0) \
                    "$LPMETA_BIN" size "$p" >/dev/null 2>&1; then
                printf 'yes'
            else
                printf 'no'
            fi
            ;;
        partition-size:*)
            local p=${var#partition-size:}
            local dev=""
            dev=$(fb_resolve_dev "$p" "$CUR_SLOT_LETTER") || dev=""
            if [ -n "$dev" ] && [ -e "$dev" ]; then
                local sz=""
                sz=$(stat -c %s "$dev" 2>/dev/null || wc -c < "$dev" 2>/dev/null | tr -d ' ')
                if [ -n "$sz" ]; then printf '0x%x' "$sz"; fi
            fi
            ;;
        *)
            printf ''
            ;;
    esac
}

fb_print_getvar() {
    local var=$1
    if [ "$var" = "all" ]; then
        local v
        for v in product current-slot slot-count max-download-size serialno unlocked; do
            printf '%s: %s\n' "$v" "$(fb_getvar_value "$v")"
        done
    else
        printf '%s: %s\n' "$var" "$(fb_getvar_value "$var")"
    fi
    printf 'Finished. Total time: 0.001s\n'
}

# ---------------- fastboot shim (capture mode) ----------------

do_shim() {
    local args=("$@")
    if [ -n "${FB_QUEUE:-}" ]; then
        local q=$FB_QUEUE
        if [ -n "$FB_STATE_DIR" ]; then
            local k
            for ((k = 0; k < ${#args[@]}; k++)); do
                local a=${args[$k]}
                if [[ "$a" == --set-active=* ]]; then
                    local l=${a#*=}; l=${l#_}; l=${l:0:1}; l=${l,,}
                    case "$l" in a|b) printf '%s' "$l" > "$FB_STATE_DIR/slot" ;; esac
                fi
                if [ "$a" = "--set-active" ] && [ $((k + 1)) -lt ${#args[@]} ]; then
                    local l2=${args[$((k + 1))]}; l2=${l2#_}; l2=${l2:0:1}; l2=${l2,,}
                    case "$l2" in a|b) printf '%s' "$l2" > "$FB_STATE_DIR/slot" ;; esac
                fi
            done
        fi
        printf '%s\n' "${#args[@]}" >> "$q"
        local a
        for a in "${args[@]}"; do
            printf '%s\0' "$a" >> "$q"
        done
    fi

    if [ -n "$FB_STATE_DIR" ] && [ -r "$FB_STATE_DIR/slot" ]; then
        local st=""
        IFS= read -r st < "$FB_STATE_DIR/slot" 2>/dev/null || true
        case "$st" in a|b) CUR_SLOT_LETTER=$st; CUR_SLOT_SUFFIX="_$st" ;; esac
    fi

    local cmd="" i=0 n=${#args[@]} a
    while [ $i -lt $n ]; do
        a=${args[$i]}
        case "$a" in
            --set-active=*|--slot=*) i=$((i + 1)) ;;
            --set-active|--slot|-s|-S|-c|--cmdline|--base|--os-version|--os-patch-level|--kernel-offset|--ramdisk-offset|--tags-offset|--dtb|--dtb-offset|--header-version|--page-size) i=$((i + 2)) ;;
            -*) i=$((i + 1)) ;;
            *) cmd=$a; i=$((i + 1)); break ;;
        esac
    done

    if [ "$cmd" = "devices" ]; then
        printf 'camellia\tfastboot\n'
    fi
    if [ "$cmd" = "getvar" ]; then
        local var=${args[$i]:-}
        fb_print_getvar "$var"
    fi
    if [ "$cmd" = "set_active" ] && [ $i -lt $n ]; then
        local sv=${args[$i]}; sv=${sv#_}; sv=${sv:0:1}; sv=${sv,,}
        if [ -n "$FB_STATE_DIR" ]; then
            case "$sv" in a|b) printf '%s' "$sv" > "$FB_STATE_DIR/slot" ;; esac
        fi
    fi
    exit 0
}

# ---------------- work directories ----------------

make_work_dir() {
    if [ -n "$FB_STATE_DIR" ]; then
        WORK_DIR=$FB_STATE_DIR
        mkdir -p "$WORK_DIR" || { err "cannot create work dir: $WORK_DIR"; exit 1; }
    else
        WORK_DIR="/tmp/fb_smart_$$"
        rm -rf "$WORK_DIR" 2>/dev/null || true
        mkdir -p "$WORK_DIR" || { err "cannot create work dir: $WORK_DIR"; exit 1; }
    fi
}

fb_dir_is_mounted() {
    local d=$1
    if [ -n "$FB_ROOT" ]; then
        [ -d "$d" ]
        return $?
    fi
    [ -d "$d" ] || return 1
    local rp=""
    rp=$(cd "$d" 2>/dev/null && pwd -P) || rp=$d
    case "$rp" in
        /data|/data/*) grep -qE '[[:space:]]/data[[:space:]]' /proc/mounts 2>/dev/null ;;
        /sdcard|/sdcard/*) grep -qE '[[:space:]]/(sdcard|data)[[:space:]]' /proc/mounts 2>/dev/null ;;
        *) return 0 ;;
    esac
}

prepare_extract_dir() {
    local archive=$1 need=$2
    local adir="" cand="" chosen="" reason=""
    adir=$(cd "$(dirname "$archive")" 2>/dev/null && pwd) || adir=$(dirname "$archive")
    local -a cands=()
    if [ -n "$FB_ROOT" ]; then
        cands=("${FB_ROOT%/}/sdcard" "${FB_ROOT%/}/data/media/0")
    else
        cands=("/sdcard" "/data/media/0")
    fi
    local sd_unavail=0 sd_nospace=0
    for cand in "${cands[@]}"; do
        if ! fb_dir_is_mounted "$cand"; then
            sd_unavail=1
            continue
        fi
        if ! mkdir -p "$cand/.twrp_probe_$$" 2>/dev/null; then
            sd_unavail=1
            continue
        fi
        rmdir "$cand/.twrp_probe_$$" 2>/dev/null || true
        if "$FF_BIN" space "$cand" "$need" > "$WORK_DIR/space.out" 2>&1; then
            chosen=$cand
            reason="fast internal storage"
            break
        else
            sd_nospace=1
        fi
    done
    if [ -z "$chosen" ]; then
        if ! "$FF_BIN" space "$adir" "$need" > "$WORK_DIR/space.out" 2>&1; then
            sed 's/^/  /' "$WORK_DIR/space.out" >&2 2>/dev/null || cat "$WORK_DIR/space.out" >&2
            err "not enough free space to extract $archive (need $need bytes)"
            return 1
        fi
        chosen=$adir
        if [ "$sd_nospace" = 1 ]; then
            reason="fallback: insufficient space on /sdcard"
        else
            reason="fallback: /sdcard unmounted or not writable"
        fi
    fi
    SOURCE_TMP="${chosen%/}/.twrp_extract_$$"
    EXTRACT_DIR=$SOURCE_TMP
    EXTRACT_REASON=$reason
    rm -rf "$SOURCE_TMP" 2>/dev/null || true
    if ! mkdir -p "$SOURCE_TMP" 2>/dev/null; then
        err "cannot create extraction directory: $SOURCE_TMP"
        return 1
    fi
    return 0
}

# ---------------- archive helpers ----------------

rar_parse_list() {
    local slt=$1 out=$2
    awk '
        /^----------/ { in_files = 1; path = ""; size = 0; is_dir = 0; next }
        !in_files { next }
        /^Path = / {
            if (path != "" && !is_dir) print path "\t" size
            path = substr($0, 8)
            gsub(/\\/, "/", path)
            sub(/\/+$/, "", path)
            size = 0
            is_dir = 0
            next
        }
        /^Size = / { if (path != "") size = substr($0, 8) + 0; next }
        /^Folder = \+/ { if (path != "") is_dir = 1; next }
        /^Attributes = [^ \t]*D/ { if (path != "") is_dir = 1; next }
        END { if (path != "" && !is_dir) print path "\t" size }
    ' "$slt" > "$out"
}

archive_kind_label() {
    case "${1,,}" in
        *.7z) printf '7Z' ;;
        *) printf 'RAR' ;;
    esac
}

rar_first_basename_match() {
    local list=$1 pattern=$2
    local path size base
    while IFS=$'\t' read -r path size; do
        [ -z "$path" ] && continue
        base=${path##*/}
        if [[ "${base,,}" == $pattern ]]; then
            printf '%s' "$path"
            return 0
        fi
    done < "$list"
    return 1
}

rar_find_script() {
    local list=$1 found=""
    found=$(rar_first_basename_match "$list" "flash_all.sh") || \
    found=$(rar_first_basename_match "$list" "flashall.sh") || \
    found=$(rar_first_basename_match "$list" "*flash*.sh") || \
    found=$(rar_first_basename_match "$list" "flash_all.bat") || \
    found=$(rar_first_basename_match "$list" "flashall.bat") || \
    found=$(rar_first_basename_match "$list" "*flash*.bat") || found=""
    printf '%s' "$found"
}

rar_find_payload() {
    local list=$1
    local v=""
    v=$(rar_first_basename_match "$list" "payload.bin") || v=""
    printf '%s' "$v"
}

rar_make_placeholders() {
    local list=$1 root=$2 path size target
    while IFS=$'\t' read -r path size; do
        [ -z "$path" ] && continue
        target="$root/$path"
        mkdir -p "$(dirname "$target")" 2>/dev/null || true
        [ -e "$target" ] || : > "$target" 2>/dev/null || true
    done < "$list"
}

check_space_for_rar() {
    local archive=$1 need=$2
    local tdir=${EXTRACT_DIR:-}
    [ -z "$tdir" ] && tdir=$(dirname "$archive") || tdir=$(dirname "$tdir")
    if ! "$FF_BIN" space "$tdir" "$need" > "$WORK_DIR/space.out" 2>&1; then
        sed 's/^/  /' "$WORK_DIR/space.out" >&2 2>/dev/null || cat "$WORK_DIR/space.out" >&2
        err "not enough free space on $tdir to extract $archive (need $need bytes)"
        return 1
    fi
    return 0
}

# ---------------- capture: shell scripts and bat files ----------------

fb_tokenize() {
    local s=$1
    TOKENS=()
    local cur="" quote="" c i n=${#s}
    for ((i = 0; i < n; i++)); do
        c=${s:i:1}
        if [ -n "$quote" ]; then
            if [ "$c" = "$quote" ]; then
                quote=""
            else
                cur+="$c"
            fi
        else
            case "$c" in
                "'"|'"') quote=$c ;;
                " "|$'\t')
                    if [ -n "$cur" ]; then TOKENS+=("$cur"); cur=""; fi
                    ;;
                *) cur+="$c" ;;
            esac
        fi
    done
    if [ -n "$cur" ]; then TOKENS+=("$cur"); fi
}

queue_record() {
    local q=$1
    shift
    printf '%s\n' "$#" >> "$q"
    local a
    for a in "$@"; do
        printf '%s\0' "$a" >> "$q"
    done
}

capture_bat() {
    local bat=$1 queue=$2
    local sdir=""
    sdir=$(cd "$(dirname "$bat")" 2>/dev/null && pwd) || sdir=$(dirname "$bat")
    local line rest seg lower tok idx found
    while IFS= read -r line || [ -n "$line" ]; do
        line=${line%$'\r'}
        line="${line#"${line%%[![:space:]]*}"}"
        lower=${line,,}
        case "$lower" in
            ""|@echo*|echo*|echo.*|rem*|::*|pause*|set\ *|title\ *|cls*) continue ;;
        esac
        local dp="${sdir%/}/"
        shopt -s nocasematch
        while [[ "$line" == *'%~dp0'* ]]; do
            line=${line//%~dp0/$dp}
        done
        shopt -u nocasematch
        line=${line//\\//}
        line=${line//||/$'\x01'}
        line=${line//&&/$'\x01'}
        rest=$line
        while [ -n "$rest" ]; do
            if [[ "$rest" == *$'\x01'* ]]; then
                seg=${rest%%$'\x01'*}
                rest=${rest#*$'\x01'}
            else
                seg=$rest
                rest=""
            fi
            seg="${seg#"${seg%%[![:space:]]*}"}"
            seg="${seg%"${seg##*[![:space:]]}"}"
            [ -z "$seg" ] && continue
            while [[ "$seg" == @* ]]; do seg=${seg#@}; done
            if [[ "${seg,,}" == call\ * ]]; then
                seg=${seg#call }
                seg="${seg#"${seg%%[![:space:]]*}"}"
            fi
            fb_tokenize "$seg"
            found=-1
            for ((idx = 0; idx < ${#TOKENS[@]}; idx++)); do
                tok=${TOKENS[$idx]}
                tok=${tok##*/}
                if [ "${tok,,}" = "fastboot" ] || [ "${tok,,}" = "fastboot.exe" ]; then
                    found=$idx
                    break
                fi
            done
            [ "$found" -lt 0 ] && continue
            local args=()
            for ((idx = found + 1; idx < ${#TOKENS[@]}; idx++)); do
                tok=${TOKENS[$idx]}
                case "$tok" in
                    '>'|'1>'|'2>'|'>>'|'1>>'|'2>>'|'&>')
                        idx=$((idx + 1))
                        continue
                        ;;
                    %*|%1|%2|%3|%4|%5|%6|%7|%8|%9|'^'*) continue ;;
                    \>*|2\>*|1\>*) continue ;;
                esac
                args+=("$tok")
            done
            queue_record "$queue" "${args[@]}"
        done
    done < "$bat"
}

capture_script() {
    local script=$1 kind=$2
    QUEUE_FILE="$WORK_DIR/queue.txt"
    : > "$QUEUE_FILE"
    if [ "$kind" = "bat" ]; then
        capture_bat "$script" "$QUEUE_FILE"
        return 0
    fi
    local shimdir="$WORK_DIR/shim"
    mkdir -p "$shimdir"
    local shim_sh="${BASH_BIN:-$BASH}"
    if [ -n "$SHIM_BIN" ] && [ -f "$SHIM_BIN" ]; then
        { printf '#!%s\n' "$shim_sh"; tail -n +2 "$SHIM_BIN"; } > "$shimdir/fastboot"
    else
        printf '#!%s\nexec "%s" --shim "$@"\n' "$shim_sh" "$SELF" > "$shimdir/fastboot"
    fi
    chmod 755 "$shimdir/fastboot" 2>/dev/null || true
    local runscript="$WORK_DIR/run_script.sh"
    tr -d '\r' < "$script" > "$runscript" 2>/dev/null || cp "$script" "$runscript"
    local yesfile="$WORK_DIR/yes.txt"
    : > "$yesfile"
    local i=0
    while [ $i -lt 200 ]; do
        printf 'y\n' >> "$yesfile"
        i=$((i + 1))
    done
    local sdir=""
    sdir=$(cd "$(dirname "$script")" 2>/dev/null && pwd) || sdir=$(dirname "$script")
    SCRIPT_DIR=$sdir
    export FB_QUEUE="$QUEUE_FILE"
    export FB_RUNNER="$SELF"
    export FB_BASH="$shim_sh"
    export FB_ROOT FB_SLOT CUR_SLOT_LETTER CUR_SLOT_SUFFIX
    export FB_STATE_DIR="${FB_STATE_DIR:-$WORK_DIR}"
    export FF_BIN LPMETA_BIN PAYLOAD_BIN UNRAR_BIN MKE2FS_BIN MAKEF2FS_BIN BLKDISCARD_BIN
    local rc=0
    (
        cd "$sdir" || exit 1
        PATH="$shimdir:$PATH" "$BASH_BIN" "$runscript" < "$yesfile" \
            > "$WORK_DIR/script.log" 2>&1
    ) || rc=$?
    unset FB_QUEUE FB_RUNNER FB_BASH FB_STATE_DIR
    if [ $rc -ne 0 ]; then
        note "script exited with status $rc (continuing with captured commands)"
        if [ "$RUN_MODE" = "exec" ] && [ ! -s "$QUEUE_FILE" ]; then
            HAD_ERROR=1
        fi
    fi
    return 0
}

# ---------------- execution helpers ----------------

fb_format_userdata_android() {
    local dev=$1
    if [ -x "$MAKEF2FS_BIN" ]; then
        if "$MAKEF2FS_BIN" -f -g android -O extra_attr,project_quota,inode_checksum,sb_checksum "$dev" 2>/dev/null; then
            return 0
        fi
        "$MAKEF2FS_BIN" -f -g android "$dev"
        return $?
    fi
    "$MKE2FS_BIN" -t ext4 -F "$dev"
}

fb_format_dev() {
    local dev=$1 fs=${2:-ext4}
    case "$fs" in
        f2fs)
            fb_format_userdata_android "$dev"
            ;;
        *)
            "$MKE2FS_BIN" -t "$fs" -F "$dev"
            ;;
    esac
}

fb_wipe_userdata() {
    fb_format_userdata_android "$1"
}

fb_raw_wipe_block() {
    local dev=$1
    if [ -n "$BLKDISCARD_BIN" ] && [ -x "$BLKDISCARD_BIN" ]; then
        "$BLKDISCARD_BIN" "$dev" 2>/dev/null && return 0
    fi
    local sz=0
    if [ -b "$dev" ] && command -v blockdev >/dev/null 2>&1; then
        sz=$(blockdev --getsize64 "$dev" 2>/dev/null || echo 0)
    elif [ -f "$dev" ]; then
        sz=$(wc -c < "$dev" 2>/dev/null || echo 0)
    fi
    if [ "${sz:-0}" -gt 0 ] && [ "$sz" -le 67108864 ]; then
        local blk=4096
        local cnt=$((sz / blk))
        if [ "$cnt" -gt 0 ]; then
            dd if=/dev/zero of="$dev" bs="$blk" count="$cnt" conv=notrunc 2>/dev/null || return 1
        fi
        local rem=$((sz - cnt * blk))
        if [ "$rem" -gt 0 ]; then
            dd if=/dev/zero of="$dev" bs=1 seek=$((cnt * blk)) count="$rem" conv=notrunc 2>/dev/null || return 1
        fi
        return 0
    fi
    # Large partition: wipe first 16 MiB (headers, superblocks, encryption footers).
    dd if=/dev/zero of="$dev" bs=65536 count=256 conv=notrunc 2>/dev/null
}

fb_erase_other() {
    local dev=$1 base=${2:-}
    fb_umount_part "$base" "$dev"
    fb_raw_wipe_block "$dev"
}

fb_lpmeta_run() {
    local slotnum=0
    [ "$CUR_SLOT_LETTER" = b ] && slotnum=1
    LP_SLOT=$slotnum "$LPMETA_BIN" "$@"
}

fb_is_protected() {
    local part=${1,,}
    part=${part%_a}
    part=${part%_b}
    case "$part" in
        preloader|preloader2|preloader_*|seccfg|nvram|nvdata|protect1|protect2|persist|proinfo|efuse)
            return 0 ;;
    esac
    return 1
}

fb_classify_path() {
    local p=${1:-}
    [ -z "$p" ] && { printf 'other'; return 0; }
    if [ -n "$FB_ROOT" ]; then
        local rp=${FB_ROOT%/}
        case "$p" in
            "$rp") p="/" ;;
            "$rp"/*) p="${p#$rp}" ;;
        esac
    fi
    case "$p" in
        /sdcard|/sdcard/*|/data|/data/*|/storage/emulated/*)
            printf 'internal'
            return 0
            ;;
        /sdcard1|/sdcard1/*|/external_sd|/external_sd/*|/usb-otg|/usb-otg/*|/usb_otg|/usb_otg/*)
            printf 'external'
            return 0
            ;;
    esac
    printf 'other'
}

fb_source_storage_kind() {
    local p k any_ext=0
    for p in "$TARGET_PATH" "$EXTRACT_DIR" "$SOURCE_TMP" "$SCRIPT_DIR"; do
        [ -z "$p" ] && continue
        k=$(fb_classify_path "$p")
        if [ "$k" = "internal" ]; then
            printf 'internal'
            return 0
        fi
        [ "$k" = "external" ] && any_ext=1
    done
    if [ "$any_ext" = 1 ]; then
        printf 'external'
    else
        printf 'other'
    fi
}

fb_umount_part() {
    local base=${1,,} dev=${2:-}
    base=${base%_a}; base=${base%_b}
    local mp=""
    case "$base" in
        userdata) mp="/data" ;;
        *) [ -n "$base" ] && mp="/$base" ;;
    esac
    if [ -n "${UMOUNT_BIN:-}" ]; then
        [ -n "$mp" ] && { "$UMOUNT_BIN" "$mp" >/dev/null 2>&1 || true; }
        return 0
    fi
    if [ -n "$mp" ] && grep -qE "[[:space:]]${mp}[[:space:]]" /proc/mounts 2>/dev/null; then
        umount "$mp" >/dev/null 2>&1 || umount -l "$mp" >/dev/null 2>&1 || true
    fi
    if [ -n "$dev" ]; then
        umount "$dev" >/dev/null 2>&1 || umount -l "$dev" >/dev/null 2>&1 || true
    fi
}

fb_teardown_userdata_dm() {
    [ -n "$FB_ROOT" ] && return 0
    if [ -x /system/bin/partdmctl ]; then
        /system/bin/partdmctl remove userdata >/dev/null 2>&1 || true
    fi
    if [ -x /system/bin/dmremove ]; then
        /system/bin/dmremove userdata >/dev/null 2>&1 || true
    fi
}

fb_umount_data() {
    fb_umount_part "userdata" "${1:-}"
    fb_teardown_userdata_dm
}

fb_verify_super_slots() {
    local lbin="" cand=""
    for cand in "$LPMETA_BIN" /system/bin/lpmeta /sbin/lpmeta; do
        [ -n "$cand" ] && [ -x "$cand" ] && { lbin=$cand; break; }
    done
    [ -z "$lbin" ] && lbin=$(command -v lpmeta 2>/dev/null || true)
    [ -n "$lbin" ] || return 0
    local super_arg=""
    if [ -n "$FB_ROOT" ]; then
        super_arg=$(fb_resolve_dev "super" "$CUR_SLOT_LETTER" 2>/dev/null || true)
    fi
    local info0="" info1=""
    if [ -n "$super_arg" ]; then
        info0=$(LP_SUPER="$super_arg" LP_SLOT=0 "$lbin" info 2>/dev/null || true)
        info1=$(LP_SUPER="$super_arg" LP_SLOT=1 "$lbin" info 2>/dev/null || true)
    else
        info0=$(LP_SLOT=0 "$lbin" info 2>/dev/null || true)
        info1=$(LP_SLOT=1 "$lbin" info 2>/dev/null || true)
    fi
    [ -z "$info0" ] && [ -z "$info1" ] && return 0
    local awk_prog='/^GROUP/{exit} /^PARTITION/{in_p=1; next} in_p && $2 ~ /^[0-9]+MiB$/ && $3 ~ /^[0-9]+$/ { ext=$3+0; sz=$2; gsub(/[^0-9]/,"",sz); if (ext>0 && sz+0>0) { c++; m+=sz } } END { printf "%d %d", c+0, m+0 }'
    local s0 s1 c0 m0 c1 m1
    s0=$(printf '%s\n' "$info0" | awk "$awk_prog")
    s1=$(printf '%s\n' "$info1" | awk "$awk_prog")
    c0=${s0% *}; m0=${s0#* }
    c1=${s1% *}; m1=${s1#* }
    printf 'SUPER slot check (target _%s): slot_a=%s parts (%s MiB), slot_b=%s parts (%s MiB)\n' \
        "$CUR_SLOT_LETTER" "$c0" "$m0" "$c1" "$m1"
    if [ "$CUR_SLOT_LETTER" = "a" ] && [ "$c0" -eq 0 ] && [ "$c1" -gt 0 ]; then
        printf 'WARNING: target slot _a has EMPTY logical partitions in super while slot _b is populated (%s parts, %s MiB)!\n' "$c1" "$m1"
    elif [ "$CUR_SLOT_LETTER" = "b" ] && [ "$c1" -eq 0 ] && [ "$c0" -gt 0 ]; then
        printf 'WARNING: target slot _b has EMPTY logical partitions in super while slot _a is populated (%s parts, %s MiB)!\n' "$c0" "$m0"
    fi
}

flush_batch() {
    if [ ${#BATCH_LINES[@]} -eq 0 ]; then
        BATCH_HAS_USERDATA=0
        BATCH_HAS_SUPER=0
        return 0
    fi
    if [ "$RUN_MODE" != "exec" ]; then
        BATCH_LINES=()
        BATCH_HAS_USERDATA=0
        BATCH_HAS_SUPER=0
        return 0
    fi
    if [ "$BATCH_HAS_USERDATA" = 1 ] && [ "$(fb_source_storage_kind)" = "external" ]; then
        fb_umount_data
    fi
    BATCH_SEQ=$((BATCH_SEQ + 1))
    local mf="$WORK_DIR/batch_${BATCH_SEQ}.tsv"
    printf '%s\n' "${BATCH_LINES[@]}" > "$mf"
    local args=()
    [ -n "$FB_ROOT" ] && args+=(--root "$FB_ROOT")
    args+=(--slot "$CUR_SLOT_SUFFIX")
    if ! "$FF_BIN" batch "${args[@]}" "$mf"; then
        err "batch flash failed"
        HAD_ERROR=1
    elif [ "$BATCH_HAS_SUPER" = 1 ]; then
        fb_verify_super_slots
    fi
    BATCH_LINES=()
    BATCH_HAS_USERDATA=0
    BATCH_HAS_SUPER=0
}

run_ff_command() {
    local which=$1 input=$2
    local args=()
    [ -n "$FB_ROOT" ] && args+=(--root "$FB_ROOT")
    args+=(--slot "$CUR_SLOT_SUFFIX")
    if [ "$which" = "plan" ]; then
        "$FF_BIN" scan "${args[@]}" "$input"
    else
        local rc=0
        "$FF_BIN" flash "${args[@]}" "$input" || rc=$?
        if [ $rc -eq 0 ]; then
            if [ -f "$input/super.img" ] || [ -f "$(dirname "$input")/super.img" ]; then
                fb_verify_super_slots
            fi
        fi
        return $rc
    fi
}

run_folder_mode() {
    local input=$1
    printf 'MODE Folder IMG batch\n'
    printf 'TARGET_SLOT %s\n' "$CUR_SLOT_LETTER"
    if run_ff_command "$RUN_MODE" "$input"; then
        return 0
    fi
    [ "$RUN_MODE" = "exec" ] && HAD_ERROR=1
    return 1
}

# ---------------- command translation ----------------

do_set_active() {
    flush_batch
    local raw=${1:-}
    local letter=${raw#_}
    letter=${letter:0:1}
    letter=${letter,,}
    case "$letter" in
        a|b) ;;
        *)
            printf 'SKIPPED set-active %s (unsupported: set-active)\n' "$raw"
            return 0
            ;;
    esac
    printf 'SET_ACTIVE %s\n' "$letter"
    if [ "$RUN_MODE" = "exec" ]; then
        local rc=0 slotnum=0 pbin="" bctl="" tbin=""
        [ "$letter" = "b" ] && slotnum=1
        for pbin in "$PAYLOAD_BIN" /system/bin/payload_tool /sbin/payload_tool; do
            [ -n "$pbin" ] && [ -x "$pbin" ] && break
            pbin=""
        done
        [ -z "$pbin" ] && pbin=$(command -v payload_tool 2>/dev/null || true)
        if [ -n "$pbin" ] && [ -x "$pbin" ]; then
            "$pbin" setslot "$letter" || rc=$?
        else
            for bctl in /system/bin/bootctl /sbin/bootctl; do
                [ -x "$bctl" ] && break
                bctl=""
            done
            [ -z "$bctl" ] && bctl=$(command -v bootctl 2>/dev/null || true)
            if [ -n "$bctl" ]; then
                "$bctl" set-active-boot-slot "$slotnum" >/dev/null 2>&1 || "$bctl" set-active="$letter" || rc=$?
            else
                for tbin in /system/bin/twrp /sbin/twrp; do
                    [ -x "$tbin" ] && break
                    tbin=""
                done
                [ -z "$tbin" ] && tbin=$(command -v twrp 2>/dev/null || true)
                if [ -n "$tbin" ]; then
                    "$tbin" setslot "$letter" || rc=$?
                else
                    note "set-active $letter: no payload_tool/bootctl available"
                fi
            fi
        fi
        if [ $rc -ne 0 ]; then
            err "failed to set active slot $letter"
            HAD_ERROR=1
        fi
    fi
    CUR_SLOT_LETTER=$letter
    CUR_SLOT_SUFFIX="_$letter"
}

fb_record_userdata_deferral() {
    local slot_letter=${1:-$CUR_SLOT_LETTER}
    if [ "$RAW_SOURCE_KIND" = "internal" ]; then
        printf 'DEFERRED: userdata wipe/flash (working files are on /sdcard — run Wipe -> Format Data in TWRP after flashing)\n'
        return 0
    fi
    AUTO_WIPE_USERDATA=1
    AUTO_WIPE_SLOT=$slot_letter
    printf 'DEFERRED (post-flash auto-format queued): userdata F2FS (android+project_quota) & metadata raw-erase after /sdcard temp cleanup\n'
}

fb_post_flash_userdata_cleanup() {
    if [ "$RUN_MODE" != "exec" ] || [ "$AUTO_WIPE_USERDATA" != 1 ]; then
        return 0
    fi
    # Step (a): delete extraction temp dir first so nothing holds /sdcard open.
    if [ -n "${SOURCE_TMP:-}" ] && [ -d "$SOURCE_TMP" ]; then
        rm -rf "$SOURCE_TMP" 2>/dev/null || true
    fi
    SOURCE_TMP=""
    if [ -n "${EXTRACT_DIR:-}" ] && [ -d "$EXTRACT_DIR" ]; then
        rm -rf "$EXTRACT_DIR" 2>/dev/null || true
    fi
    EXTRACT_DIR=""

    if [ "$HAD_ERROR" != 0 ]; then
        printf 'DEFERRED: userdata wipe/flash (skipped because earlier flash/slot step reported an error)\n'
        return 0
    fi
    if [ "$RAW_SOURCE_KIND" = "internal" ]; then
        printf 'DEFERRED: userdata wipe/flash (working files are on /sdcard — run Wipe -> Format Data in TWRP after flashing)\n'
        return 0
    fi

    cd / 2>/dev/null || true
    sync 2>/dev/null || true
    local mp=""
    for mp in /sdcard /data/media/0 /data/media /data /metadata; do
        if [ -n "${UMOUNT_BIN:-}" ]; then
            "$UMOUNT_BIN" "$mp" >/dev/null 2>&1 || true
        else
            umount "$mp" >/dev/null 2>&1 || true
        fi
    done

    local mounts_file="/proc/mounts"
    [ -n "$FB_ROOT" ] && mounts_file="${FB_ROOT%/}/proc/mounts"
    if [ -r "$mounts_file" ] && grep -qE '[[:space:]]/(data|metadata)([[:space:]]|$)' "$mounts_file" 2>/dev/null; then
        printf 'DEFERRED: userdata wipe/flash (/data or /metadata still mounted — run Wipe -> Format Data in TWRP after flashing)\n'
        return 0
    fi

    local ud_dev="" md_dev=""
    if ud_dev=$(fb_resolve_dev "userdata" "$AUTO_WIPE_SLOT"); then
        fb_teardown_userdata_dm
        fb_raw_wipe_block "$ud_dev" || { err "discard/zero userdata failed"; HAD_ERROR=1; return 1; }
        fb_format_userdata_android "$ud_dev" || { err "format userdata failed"; HAD_ERROR=1; return 1; }
    else
        printf 'SKIPPED auto-format userdata (no matching partition)\n'
    fi
    if md_dev=$(fb_resolve_dev "metadata" "$AUTO_WIPE_SLOT"); then
        fb_raw_wipe_block "$md_dev" || { err "raw-erase metadata failed"; HAD_ERROR=1; return 1; }
    fi
    cd / 2>/dev/null || true
    sync 2>/dev/null || true
    printf 'DONE: userdata formatted (F2FS android+project_quota) & metadata raw-erased — ready to reboot without PC\n'
}

handle_flash() {
    local part=${1:-}
    local file=${2:-}
    if [ -z "$part" ] || [ -z "$file" ]; then
        printf 'SKIPPED flash (missing partition or file argument)\n'
        return 0
    fi
    if fb_is_protected "$part"; then
        local base=${part,,}
        base=${base%_a}; base=${base%_b}
        printf 'SKIPPED flash %s (protected partition: %s)\n' "$part" "$base"
        return 0
    fi
    local base=${part,,}
    base=${base%_a}; base=${base%_b}
    if [ "$base" = "userdata" ]; then
        printf 'WARNING: userdata will be wiped\n'
        if [ "$(fb_source_storage_kind)" = "internal" ]; then
            fb_record_userdata_deferral "$CUR_SLOT_LETTER"
            return 0
        fi
    fi
    if [ -n "$SCRIPT_DIR" ] && [[ "$file" != /* ]]; then
        file="${SCRIPT_DIR%/}/$file"
    fi
    local flagstr=""
    if [ "$OPT_DV" = 1 ]; then flagstr+="disable-verity,"; fi
    if [ "$OPT_DISABLE" = 1 ]; then flagstr+="disable-verification,"; fi
    case "$base" in
        vbmeta*) flagstr+="patch-vbmeta," ;;
    esac
    flagstr=${flagstr%,}
    [ -z "$flagstr" ] && flagstr="-"

    local slots=()
    if [ "$OPT_SLOT" = "all" ]; then
        slots=(a b)
    elif [ "$OPT_SLOT" = "a" ] || [ "$OPT_SLOT" = "b" ]; then
        slots=("$OPT_SLOT")
    else
        slots=("$CUR_SLOT_LETTER")
    fi
    local ts
    for ts in "${slots[@]}"; do
        printf 'FLASH %s slot=%s flags=%s file=%s\n' "$part" "$ts" "$flagstr" "$file"
        if [ "$RUN_MODE" = "exec" ]; then
            [ "$base" = "userdata" ] && BATCH_HAS_USERDATA=1
            [ "$base" = "super" ] && BATCH_HAS_SUPER=1
            BATCH_LINES+=("$(printf '%s\t%s\t%s\t%s' "$part" "$ts" "$flagstr" "$file")")
        fi
    done
}

handle_erase() {
    flush_batch
    local part=${1:-}
    if [ -z "$part" ]; then
        printf 'SKIPPED erase (missing partition)\n'
        return 0
    fi
    if fb_is_protected "$part"; then
        local base=${part,,}
        base=${base%_a}; base=${base%_b}
        printf 'SKIPPED erase %s (protected partition: %s)\n' "$part" "$base"
        return 0
    fi
    local base=${part,,}
    base=${base%_a}; base=${base%_b}
    local letter=$CUR_SLOT_LETTER
    [ "$OPT_SLOT" = "a" ] || [ "$OPT_SLOT" = "b" ] && letter=$OPT_SLOT
    if [ "$base" = "metadata" ]; then
        printf 'WARNING: metadata will be wiped (raw erase)\n'
        printf 'ERASE %s\n' "$part"
        if [ "$RUN_MODE" = "exec" ]; then
            local dev=""
            if dev=$(fb_resolve_dev "$part" "$letter"); then
                if ! fb_erase_other "$dev" "$base"; then
                    err "erase metadata failed"; HAD_ERROR=1
                fi
            else
                printf 'SKIPPED erase %s (no matching partition)\n' "$part"
            fi
        fi
        return 0
    fi
    if [ "$base" = "userdata" ]; then
        printf 'WARNING: userdata will be wiped (clean data format)\n'
        if [ "$(fb_source_storage_kind)" = "internal" ]; then
            fb_record_userdata_deferral "$letter"
            return 0
        fi
        printf 'ERASE %s\n' "$part"
        if [ "$RUN_MODE" = "exec" ]; then
            [ "$(fb_source_storage_kind)" = "external" ] && fb_umount_data
            local dev=""
            if dev=$(fb_resolve_dev "$part" "$letter"); then
                if ! fb_erase_other "$dev" "$base"; then
                    err "erase userdata failed"; HAD_ERROR=1
                fi
            else
                printf 'SKIPPED erase %s (no matching partition)\n' "$part"
            fi
        fi
        return 0
    fi
    printf 'ERASE %s\n' "$part"
    if [ "$RUN_MODE" = "exec" ]; then
        local dev=""
        if dev=$(fb_resolve_dev "$part" "$letter"); then
            if ! fb_erase_other "$dev" "$base"; then
                err "erase $part failed"; HAD_ERROR=1
            fi
        else
            printf 'SKIPPED erase %s (no matching partition)\n' "$part"
        fi
    fi
}

handle_format() {
    flush_batch
    local fs=$1 part=${2:-}
    if [ -z "$part" ]; then
        printf 'SKIPPED format (missing partition)\n'
        return 0
    fi
    if fb_is_protected "$part"; then
        local base=${part,,}
        base=${base%_a}; base=${base%_b}
        printf 'SKIPPED format %s (protected partition: %s)\n' "$part" "$base"
        return 0
    fi
    local base=${part,,}
    base=${base%_a}; base=${base%_b}
    if [ "$base" = "userdata" ]; then
        printf 'WARNING: userdata will be wiped (clean data format)\n'
        if [ "$(fb_source_storage_kind)" = "internal" ]; then
            fb_record_userdata_deferral "$CUR_SLOT_LETTER"
            return 0
        fi
    fi
    if [ "$base" = "metadata" ]; then
        printf 'WARNING: metadata will be wiped (mke2fs -t ext4)\n'
    fi
    printf 'FORMAT %s fs=%s\n' "$part" "$fs"
    if [ "$RUN_MODE" = "exec" ]; then
        [ "$base" = "userdata" ] && [ "$(fb_source_storage_kind)" = "external" ] && fb_umount_data
        local letter=$CUR_SLOT_LETTER
        [ "$OPT_SLOT" = "a" ] || [ "$OPT_SLOT" = "b" ] && letter=$OPT_SLOT
        local dev=""
        if dev=$(fb_resolve_dev "$part" "$letter"); then
            fb_umount_part "$base" "$dev"
            if ! fb_format_dev "$dev" "$fs"; then
                err "format $part failed"; HAD_ERROR=1
            fi
        else
            printf 'SKIPPED format %s (no matching partition)\n' "$part"
        fi
    fi
}

handle_wipe() {
    flush_batch
    local src_kind=""
    src_kind=$(fb_source_storage_kind)
    printf 'WARNING: userdata will be wiped (clean data format)\n'
    printf 'WARNING: metadata will be wiped (raw erase)\n'
    if [ "$src_kind" = "internal" ]; then
        fb_record_userdata_deferral "$CUR_SLOT_LETTER"
    else
        printf 'ERASE userdata\n'
    fi
    printf 'ERASE metadata\n'
    if [ "$RUN_MODE" = "exec" ]; then
        local dev=""
        if dev=$(fb_resolve_dev "metadata" "$CUR_SLOT_LETTER"); then
            fb_erase_other "$dev" "metadata" || { err "erase metadata failed"; HAD_ERROR=1; }
        else
            printf 'SKIPPED erase metadata (no matching partition)\n'
        fi
        if [ "$src_kind" != "internal" ]; then
            if dev=$(fb_resolve_dev "userdata" "$CUR_SLOT_LETTER"); then
                fb_erase_other "$dev" "userdata" || { err "erase userdata failed"; HAD_ERROR=1; }
            else
                printf 'SKIPPED erase userdata (no matching partition)\n'
            fi
        fi
    fi
}

bytes_to_mib() {
    local s=${1:-0}
    local bytes=0
    if [[ "$s" =~ ^0[xX][0-9a-fA-F]+$ ]] || [[ "$s" =~ ^[0-9]+$ ]]; then
        bytes=$((s))
    fi
    local mib=$(( (bytes + 1048575) / 1048576 ))
    [ "$mib" -lt 1 ] && mib=1
    printf '%s' "$mib"
}

handle_logical() {
    flush_batch
    local cmd=$1 part=${2:-} sizearg=${3:-}
    if [ -z "$part" ]; then
        printf 'SKIPPED %s (missing partition)\n' "$cmd"
        return 0
    fi
    if fb_is_protected "$part"; then
        local base=${part,,}
        base=${base%_a}; base=${base%_b}
        printf 'SKIPPED %s %s (protected partition: %s)\n' "$cmd" "$part" "$base"
        return 0
    fi
    local base=${part,,}
    base=${base%_a}; base=${base%_b}
    case "$cmd" in
        create-logical-partition)
            local mib=""
            mib=$(bytes_to_mib "$sizearg")
            printf 'LPMETA grow %s %s (create-logical-partition)\n' "$part" "$mib"
            if [ "$RUN_MODE" = "exec" ]; then
                if ! fb_lpmeta_run grow "$base" "$mib"; then
                    err "lpmeta grow $base failed"; HAD_ERROR=1
                fi
            fi
            ;;
        delete-logical-partition)
            printf 'LPMETA delete %s (delete-logical-partition)\n' "$part"
            if [ "$RUN_MODE" = "exec" ]; then
                if ! fb_lpmeta_run delete "$base"; then
                    err "lpmeta delete $base failed"; HAD_ERROR=1
                fi
            fi
            ;;
        resize-logical-partition)
            local mib=""
            mib=$(bytes_to_mib "$sizearg")
            printf 'LPMETA resize %s %s MiB (resize-logical-partition)\n' "$part" "$mib"
            if [ "$RUN_MODE" = "exec" ]; then
                local cur=""
                cur=$(fb_lpmeta_run size "$base" 2>/dev/null | tr -dc '0-9' | head -c 12)
                local op=grow
                if [ -n "$cur" ] && [ "$mib" -le "$cur" ]; then op=shrink; fi
                if ! fb_lpmeta_run "$op" "$base" "$mib"; then
                    err "lpmeta $op $base failed"; HAD_ERROR=1
                fi
            fi
            ;;
        *)
            printf 'SKIPPED (unsupported: %s)\n' "$cmd"
            ;;
    esac
}

handle_update() {
    flush_batch
    local zip=${1:-}
    if [ -z "$zip" ]; then
        printf 'SKIPPED update (missing zip)\n'
        return 0
    fi
    if [ -n "$SCRIPT_DIR" ] && [[ "$zip" != /* ]]; then
        zip="${SCRIPT_DIR%/}/$zip"
    fi
    printf 'PAYLOAD flash %s slot=%s\n' "$zip" "$CUR_SLOT_LETTER"
    if [ "$RUN_MODE" = "exec" ]; then
        if ! "$PAYLOAD_BIN" flash "$zip" "$CUR_SLOT_LETTER"; then
            err "payload update failed"; HAD_ERROR=1
        fi
    fi
}

handle_flashall() {
    flush_batch
    local dir=${1:-${SCRIPT_DIR:-$PWD}}
    printf 'BATCH flash_folder flash %s slot=%s\n' "$dir" "$CUR_SLOT_LETTER"
    if [ "$RUN_MODE" = "exec" ]; then
        if ! run_ff_command exec "$dir"; then
            HAD_ERROR=1
        fi
    fi
}

handle_invocation() {
    local args=("$@")
    local n=${#args[@]}
    local i=0 a
    local -a pos=()
    OPT_DV=0
    OPT_DISABLE=0
    OPT_SLOT=""
    OPT_W=0
    OPT_SKIP_REBOOT=0
    local setactive=""
    while [ $i -lt $n ]; do
        a=${args[$i]}
        case "$a" in
            --set-active=*) setactive=${a#*=}; i=$((i + 1)) ;;
            --set-active) setactive=${args[$((i + 1))]:-}; i=$((i + 2)) ;;
            --slot=*) OPT_SLOT=${a#*=}; i=$((i + 1)) ;;
            --slot) OPT_SLOT=${args[$((i + 1))]:-}; i=$((i + 2)) ;;
            --disable-verity) OPT_DV=1; i=$((i + 1)) ;;
            --disable-verification) OPT_DISABLE=1; i=$((i + 1)) ;;
            --skip-reboot) OPT_SKIP_REBOOT=1; i=$((i + 1)) ;;
            -w) OPT_W=1; i=$((i + 1)) ;;
            -s|-S|-c|--cmdline|--base|--os-version|--os-patch-level|--kernel-offset|--ramdisk-offset|--tags-offset|--dtb|--dtb-offset|--header-version|--page-size) i=$((i + 2)) ;;
            -*) i=$((i + 1)) ;;
            *) pos+=("$a"); i=$((i + 1)) ;;
        esac
    done

    if [ -n "$setactive" ]; then
        do_set_active "$setactive"
    fi

    local cmd=${pos[0]:-}
    if [ "$OPT_W" = 1 ]; then
        handle_wipe
        if [ -z "$cmd" ]; then return 0; fi
    fi
    if [ -z "$cmd" ]; then
        if [ -n "$setactive" ]; then return 0; fi
        return 0
    fi

    local p1=${pos[1]:-}
    local p2=${pos[2]:-}
    case "$cmd" in
        devices)
            # Query answered by the shim during capture.
            return 0
            ;;
        getvar)
            return 0
            ;;
        set_active)
            do_set_active "$p1"
            ;;
        flash)
            handle_flash "$p1" "$p2"
            ;;
        flash:raw)
            if [ -n "${pos[3]:-}" ]; then
                printf 'SKIPPED flash:raw %s (raw kernel+ramdisk assembly unsupported; pass packed .img)\n' "$p1"
            else
                handle_flash "$p1" "$p2"
            fi
            ;;
        erase)
            handle_erase "$p1"
            ;;
        format|format:*)
            local fs=ext4
            if [[ "$cmd" == format:* ]]; then fs=${cmd#format:}; fi
            handle_format "$fs" "$p1"
            ;;
        create-logical-partition|delete-logical-partition|resize-logical-partition)
            handle_logical "$cmd" "$p1" "$p2"
            ;;
        update)
            handle_update "$p1"
            ;;
        flashall)
            handle_flashall "$SCRIPT_DIR"
            ;;
        reboot|reboot-bootloader|reboot-recovery|reboot-fastboot|reboot-fastbootd)
            flush_batch
            printf 'DEFERRED: reboot (use TWRP Reboot menu — run Flash Current TWRP first if you want to keep TWRP)\n'
            ;;
        blank|oem|flashing|stage|fetch|parse|snapshot-update|gsi)
            local prot=""
            local t
            for t in "$p1" "$p2"; do
                if [ -n "$t" ] && fb_is_protected "$t"; then
                    prot=${t,,}; prot=${prot%_a}; prot=${prot%_b}
                fi
            done
            if [ -n "$prot" ]; then
                printf 'SKIPPED (protected partition: %s; unsupported: %s)\n' "$prot" "$cmd"
            else
                printf 'SKIPPED (unsupported: %s)\n' "$cmd"
            fi
            ;;
        *)
            # If an unknown command names a protected partition, say so too.
            if [ -n "$p1" ] && fb_is_protected "$p1"; then
                local b=${p1,,}; b=${b%_a}; b=${b%_b}
                printf 'SKIPPED (protected partition: %s; unsupported: %s)\n' "$b" "$cmd"
            else
                printf 'SKIPPED (unsupported: %s)\n' "$cmd"
            fi
            ;;
    esac
}

process_queue() {
    BATCH_LINES=()
    BATCH_SEQ=0
    if [ ! -f "$QUEUE_FILE" ]; then return 0; fi
    local argc line a k
    local -a args=()
    while IFS= read -r argc; do
        [ -z "$argc" ] && continue
        case "$argc" in *[!0-9]*) continue ;; esac
        args=()
        for ((k = 0; k < argc; k++)); do
            IFS= read -r -d '' a || a=""
            args+=("$a")
        done
        if [ ${#args[@]} -gt 0 ]; then
            handle_invocation "${args[@]}"
        fi
    done < "$QUEUE_FILE"
    flush_batch
    return 0
}

# ---------------- source modes ----------------

dir_find_script() {
    local dir=$1 f b lb found=""
    local cands=()
    for f in "$dir"/*; do
        [ -f "$f" ] || continue
        b=${f##*/}
        lb=${b,,}
        case "$lb" in
            flash_all.sh|flashall.sh) printf '%s' "$f"; return 0 ;;
            flash_all.bat|flashall.bat) cands+=("$f") ;;
            *flash*.sh|*flash*.bat) cands+=("$f") ;;
        esac
    done
    for f in "${cands[@]}"; do
        b=${f##*/}; lb=${b,,}
        case "$lb" in
            *.sh) printf '%s' "$f"; return 0 ;;
        esac
    done
    for f in "${cands[@]}"; do
        printf '%s' "$f"; return 0
    done
    return 1
}

run_script_source() {
    local script=$1 label=$2
    local script_dir=""
    script_dir=$(cd "$(dirname "$script")" 2>/dev/null && pwd) || script_dir=$(dirname "$script")
    SCRIPT_DIR=$script_dir
    printf 'MODE %s\n' "$label"
    printf 'TARGET_SLOT %s\n' "$CUR_SLOT_LETTER"
    local kind=sh
    [[ "${script,,}" == *.bat ]] && kind=bat
    capture_script "$script" "$kind"
    process_queue
    return 0
}

run_rar_script() {
    local rar=$1 entry=$2 list=$3 total=$4
    local base=${entry##*/} kind_lbl
    kind_lbl=$(archive_kind_label "$rar")
    printf 'MODE %s + %s\n' "$kind_lbl" "$base"
    printf 'TARGET_SLOT %s\n' "$CUR_SLOT_LETTER"
    local kind=sh
    [[ "${base,,}" == *.bat ]] && kind=bat
    local extracted="$SOURCE_TMP/$entry"
    if [ "$RUN_MODE" = "plan" ]; then
        printf 'Extraction target: %s (%s)\n' "$SOURCE_TMP" "$EXTRACT_REASON"
        rar_make_placeholders "$list" "$SOURCE_TMP"
        mkdir -p "$(dirname "$extracted")" 2>/dev/null || true
        if ! "$UNRAR_BIN" e -so "-mmt=$FF_THREADS" "$rar" "$entry" > "$extracted" 2>"$WORK_DIR/unrar_err.txt"; then
            if ! "$UNRAR_BIN" x -y "-mmt=$FF_THREADS" -o"$SOURCE_TMP" "$rar" "$entry" >/dev/null 2>>"$WORK_DIR/unrar_err.txt"; then
                err "cannot read $entry from archive"
                sed 's/^/  /' "$WORK_DIR/unrar_err.txt" >&2 2>/dev/null || true
                return 1
            fi
        fi
    else
        local need=$((total + total / 100 + 16777216))
        check_space_for_rar "$rar" "$need" || return 1
        printf 'Extracting archive to %s (%s)\n' "$SOURCE_TMP" "$EXTRACT_REASON"
        if ! "$UNRAR_BIN" x -y "-mmt=$FF_THREADS" -o"$SOURCE_TMP" "$rar" > "$WORK_DIR/unrar.log" 2>&1; then
            err "malformed or truncated archive ($rar): extraction failed"
            tail -n 20 "$WORK_DIR/unrar.log" >&2 2>/dev/null || true
            rm -rf "$SOURCE_TMP" 2>/dev/null || true
            return 1
        fi
        if [ ! -f "$extracted" ] && [ -f "$SOURCE_TMP/$base" ]; then
            extracted="$SOURCE_TMP/$base"
        fi
        if [ ! -f "$extracted" ]; then
            err "script $entry not found after extraction"
            return 1
        fi
    fi
    capture_script "$extracted" "$kind"
    process_queue
    fb_post_flash_userdata_cleanup
    return 0
}

run_rar_payload() {
    local rar=$1 entry=$2 list=$3 total=$4
    local pbase=${entry##*/} kind_lbl
    kind_lbl=$(archive_kind_label "$rar")
    printf 'MODE %s + %s\n' "$kind_lbl" "$pbase"
    printf 'TARGET_SLOT %s\n' "$CUR_SLOT_LETTER"
    if [ "$RUN_MODE" = "plan" ]; then
        printf 'Extraction target: %s (%s)\n' "$SOURCE_TMP" "$EXTRACT_REASON"
        printf 'PAYLOAD flash %s slot=%s (will extract payload from archive)\n' "$entry" "$CUR_SLOT_LETTER"
        return 0
    fi
    local psize=""
    psize=$(awk -F '\t' -v e="$entry" '$1 == e { print $2; exit }' "$list")
    if [ -z "$psize" ]; then psize=$total; fi
    local need=$((psize + psize / 100 + 16777216))
    check_space_for_rar "$rar" "$need" || return 1
    printf 'Extracting %s to %s (%s)\n' "$entry" "$SOURCE_TMP" "$EXTRACT_REASON"
    if ! "$UNRAR_BIN" e -y "-mmt=$FF_THREADS" -o"$SOURCE_TMP" "$rar" "$entry" > "$WORK_DIR/unrar.log" 2>&1; then
        err "malformed or truncated archive ($rar): payload extraction failed"
        tail -n 20 "$WORK_DIR/unrar.log" >&2 2>/dev/null || true
        rm -rf "$SOURCE_TMP" 2>/dev/null || true
        return 1
    fi
    local pfile="$SOURCE_TMP/$pbase"
    [ -f "$pfile" ] || pfile="$SOURCE_TMP/$entry"
    if [ ! -f "$pfile" ]; then
        err "payload.bin not found after extraction"
        return 1
    fi
    printf 'PAYLOAD flash %s slot=%s\n' "$pfile" "$CUR_SLOT_LETTER"
    if ! "$PAYLOAD_BIN" flash "$pfile" "$CUR_SLOT_LETTER"; then
        err "payload flash failed"
        HAD_ERROR=1
    fi
    return 0
}

run_rar_images() {
    local rar=$1 list=$2 total=$3 kind_lbl=""
    kind_lbl=$(archive_kind_label "$rar")
    printf 'MODE %s + images\n' "$kind_lbl"
    printf 'TARGET_SLOT %s\n' "$CUR_SLOT_LETTER"
    if [ "$RUN_MODE" = "plan" ]; then
        printf 'Extraction target: %s (%s)\n' "$SOURCE_TMP" "$EXTRACT_REASON"
        local path size base lb part
        while IFS=$'\t' read -r path size; do
            [ -z "$path" ] && continue
            base=${path##*/}
            lb=${base,,}
            [[ "$lb" == *.img ]] || continue
            part=${base%.*}
            part=${part,,}
            if [ "$part" = "userdata" ] || [ "$part" = "metadata" ]; then
                printf 'SKIPPED %s (protected partition (userdata/metadata))\n' "$base"
                continue
            fi
            if fb_is_protected "$part"; then
                local pb=${part%_a}; pb=${pb%_b}
                printf 'SKIPPED %s (protected partition: %s)\n' "$base" "$pb"
                continue
            fi
            printf 'FLASH %s slot=%s flags=- file=%s\n' "$part" "$CUR_SLOT_LETTER" "$path"
        done < "$list"
        return 0
    fi
    local need=$((total + total / 100 + 16777216))
    check_space_for_rar "$rar" "$need" || return 1
    printf 'Extracting archive to %s (%s)\n' "$SOURCE_TMP" "$EXTRACT_REASON"
    if ! "$UNRAR_BIN" x -y "-mmt=$FF_THREADS" -o"$SOURCE_TMP" "$rar" > "$WORK_DIR/unrar.log" 2>&1; then
        err "archive extraction failed ($rar)"
        tail -n 20 "$WORK_DIR/unrar.log" >&2 2>/dev/null || true
        rm -rf "$SOURCE_TMP" 2>/dev/null || true
        return 1
    fi
    local imgdir="$SOURCE_TMP"
    if [ -d "$SOURCE_TMP/images" ]; then imgdir="$SOURCE_TMP/images"; fi
    local first=""
    shopt -s nullglob globstar
    local imgs=( "$imgdir"/**/*.img )
    shopt -u nullglob globstar
    if [ ${#imgs[@]} -eq 0 ]; then
        err "no .img files found in archive"
        return 1
    fi
    imgdir=$(dirname "${imgs[0]}")
    if ! run_ff_command exec "$imgdir"; then
        HAD_ERROR=1
    fi
    return 0
}

run_rar() {
    local rar=$1
    if [ ! -x "$UNRAR_BIN" ] && ! command -v "$UNRAR_BIN" >/dev/null 2>&1; then
        err "archive extractor not found: $UNRAR_BIN"
        return 1
    fi
    local slt="$WORK_DIR/rar_slt.txt"
    local list="$WORK_DIR/rar_list.tsv"
    if ! "$UNRAR_BIN" l -slt "$rar" > "$slt" 2>"$WORK_DIR/rar_err.txt"; then
        err "malformed or truncated RAR archive ($rar): cannot list contents"
        sed 's/^/  /' "$WORK_DIR/rar_err.txt" >&2 2>/dev/null || true
        return 1
    fi
    rar_parse_list "$slt" "$list"
    if [ ! -s "$list" ]; then
        err "archive has no files: $rar"
        return 1
    fi
    local total=""
    total=$(awk -F '\t' '{ s += $2 } END { printf "%d", s }' "$list")
    [ -z "$total" ] && total=0
    local script="" payload=""
    script=$(rar_find_script "$list") || script=""
    payload=$(rar_find_payload "$list") || payload=""
    local size_base=$total
    if [ -z "$script" ] && [ -n "$payload" ]; then
        size_base=$(awk -F '\t' -v e="$payload" '$1 == e { print $2; exit }' "$list")
        [ -z "$size_base" ] && size_base=$total
    fi
    local need=$((size_base + size_base / 100 + 16777216))
    prepare_extract_dir "$rar" "$need" || return 1
    if [ -n "$script" ]; then
        run_rar_script "$rar" "$script" "$list" "$total"
    elif [ -n "$payload" ]; then
        run_rar_payload "$rar" "$payload" "$list" "$total"
    else
        run_rar_images "$rar" "$list" "$total"
    fi
}

run_target() {
    local input=$TARGET_PATH
    if [ -d "$input" ]; then
        local script=""
        script=$(dir_find_script "$input") || script=""
        if [ -n "$script" ]; then
            run_script_source "$script" "Direct ${script##*/}"
        else
            run_folder_mode "$input"
        fi
        return $?
    fi
    if [ ! -f "$input" ]; then
        err "no such file or folder: $input"
        return 1
    fi
    local base=${input##*/}
    local lb=${base,,}
    case "$lb" in
        *.rar|*.7z)
            run_rar "$input"
            ;;
        *.sh|*.bat)
            run_script_source "$input" "Direct $base"
            ;;
        *.img)
            local dir=""
            dir=$(dirname "$input")
            local script=""
            script=$(dir_find_script "$dir") || script=""
            if [ -n "$script" ]; then
                run_script_source "$script" "Direct ${script##*/}"
            else
                run_folder_mode "$input"
            fi
            ;;
        *)
            err "unsupported file type: $input"
            return 1
            ;;
    esac
}

main() {
    parse_args "$@"
    init_slot
    if [ "$RUN_MODE" = "shim" ]; then
        do_shim "${SHIM_ARGS[@]}"
        exit 0
    fi
    if [ "$RUN_MODE" = "getvar" ]; then
        fb_print_getvar "$GETVAR_VAR"
        exit 0
    fi
    if [ -z "$TARGET_PATH" ] || [ ! -e "$TARGET_PATH" ]; then
        err "no such file or folder: ${TARGET_PATH:-<empty>}"
        exit 1
    fi
    make_work_dir
    RAW_SOURCE_KIND=$(fb_classify_path "$TARGET_PATH")
    run_target
    local rc=$?
    if [ "$RUN_MODE" = "exec" ] && [ "$HAD_ERROR" != 0 ]; then
        exit 1
    fi
    exit $rc
}

main "$@"
