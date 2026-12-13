#!/system/bin/sh
# partial-flash.sh - Prepare and flash a single partition image on demand
# from payload.bin, .zip (containing payload.bin or *.img), .tgz/.tar.gz/.tar, or raw .img.
#
# Subcommands:
#   partial-flash prepare <src_file>
#   partial-flash flash   <stub_img_path> <tw_flash_partition> [vbmeta_disable] [both_slots]
#   partial-flash cleanup

PATH=/sbin:/system/bin:/system/xbin:/system/sbin:$PATH
export PATH

STUB_DIR=/tmp/partial_imgs
STATE_DIR=/tmp/partial_state
PT_BIN="${PT_BIN:-/system/bin/payload_tool}"
VB_BIN="${VB_BIN:-/system/bin/vbmeta-flash.sh}"
LOG=/tmp/partial-flash.log

say() {
	echo "$*"
	echo "$*" >> "$LOG" 2>/dev/null
}

die() {
	say "E:$*"
	exit 1
}

hex_at() {  # hex_at <file> <off> <len>
	dd if="$1" bs=1 skip="$2" count="$3" 2>/dev/null | od -An -v -t x1 | tr -d ' \n'
}

hex_at_off() {  # hex_at_off <file> <off> <len>
	dd if="$1" bs=4096 skip=$(( $2 / 4096 )) count=1 2>/dev/null | \
		dd bs=1 skip=$(( $2 % 4096 )) count="$3" 2>/dev/null | od -An -v -t x1 | tr -d ' \n'
}

# 64-bit numeric helpers (Android mksh $(( )) and [ -gt ] overflow at 2 GiB)
u64_mb() { awk -v n="${1:-0}" 'BEGIN { printf "%d", int(n / 1048576) }'; }
u64_need_kb() { awk -v n="${1:-0}" 'BEGIN { printf "%d", int(n / 1024) + 16384 }'; }
u64_gt() { awk -v a="${1:-0}" -v b="${2:-0}" 'BEGIN { exit !((a + 0) > (b + 0)) }'; }
u64_lt() { awk -v a="${1:-0}" -v b="${2:-0}" 'BEGIN { exit !((a + 0) < (b + 0)) }'; }
u64_le() { awk -v a="${1:-0}" -v b="${2:-0}" 'BEGIN { exit !((a + 0) <= (b + 0)) }'; }

cleanup_all_stages() {
	rm -rf "$STUB_DIR" "$STATE_DIR" 2>/dev/null
	rm -rf /data/local/tmp/partial_stage /sdcard1/TWRP/.partial_stage /tmp/partial_stage 2>/dev/null
}

dir_free_kb() {  # prints available KiB if writable, else prints -1
	d="$1"
	mkdir -p "$d" 2>/dev/null || { echo "-1"; return; }
	t="$d/.pf_probe_$$"
	: > "$t" 2>/dev/null || { echo "-1"; return; }
	rm -f "$t" 2>/dev/null
	df -k "$d" 2>/dev/null | awk 'NR==2 {print $4}'
}

pick_stage_dir() {  # pick_stage_dir <need_kb> -> sets STAGE_DIR or dies
	need_kb="${1:-65536}"
	best_dir=""
	best_kb=-1
	# Prefer /data/local/tmp (decrypted f2fs), then /sdcard1, then /tmp (tmpfs)
	for cand in /data/local/tmp/partial_stage /sdcard1/TWRP/.partial_stage /tmp/partial_stage; do
		fk=$(dir_free_kb "$cand")
		case "$fk" in ''|*[!0-9]*) fk=-1 ;; esac
		if [ "$cand" = "/data/local/tmp/partial_stage" ] && ! u64_lt "$fk" "$need_kb" && ! u64_lt "$fk" 524288; then
			STAGE_DIR="$cand"
			return 0
		fi
		if u64_gt "$fk" "$best_kb"; then
			best_kb="$fk"
			best_dir="$cand"
		fi
	done
	if [ -z "$best_dir" ] || u64_lt "$best_kb" "$need_kb"; then
		need_mb=$(awk -v k="$need_kb" 'BEGIN { printf "%d", int((k + 1023) / 1024) }')
		have_mb=$(awk -v k="$best_kb" 'BEGIN { m = int(k / 1024); printf "%d", (m < 0 ? 0 : m) }')
		die "Need ~${need_mb} MiB free for staging (best writable has ${have_mb} MiB). Decrypt Data or insert SD card."
	fi
	STAGE_DIR="$best_dir"
	return 0
}

unique_stub_name() {  # unique_stub_name <orig_entry> -> echoes unique basename.img
	raw_name="$1"
	base="${raw_name##*/}"
	if [ ! -e "$STUB_DIR/$base" ]; then
		echo "$base"
		return
	fi
	alt=$(echo "$raw_name" | sed 's|^\./||; s|/|__|g')
	if [ ! -e "$STUB_DIR/$alt" ]; then
		echo "$alt"
		return
	fi
	n=2
	while [ -e "$STUB_DIR/${n}_$base" ]; do n=$((n + 1)); done
	echo "${n}_$base"
}

register_payload() {  # register_payload <payload_path> [base_offset]
	ppath="$1"
	poff="${2:-0}"
	[ -f "$ppath" ] || die "payload.bin missing: $ppath"
	[ "$(hex_at_off "$ppath" "$poff" 4)" = "43724155" ] || die "Invalid payload.bin header (expected CrAU) at offset $poff"

	plist=$("$PT_BIN" list "$ppath" "$poff") || die "Failed to parse payload.bin manifest"
	count=0
	: > "$STATE_DIR/entries"
	echo "$plist" | while IFS='	' read -r pname psz pops; do
		[ -n "$pname" ] || continue
		stub="${pname}.img"
		: > "$STUB_DIR/$stub" || die "Cannot create stub $stub"
		printf '%s\tpayload\t%s\t%s\n' "$stub" "$pname" "$psz" >> "$STATE_DIR/entries"
		mb=$(u64_mb "$psz")
		say "  + $stub (${mb} MiB, $pops ops)"
	done
	count=$(wc -l < "$STATE_DIR/entries" | tr -d ' ')
	[ "$count" -gt 0 ] || die "No partitions found inside payload.bin"
	{
		printf 'PF_MODE=payload\n'
		printf 'PF_SRC=%s\n' "$SRC_FILE"
		printf 'PF_STAGE=%s\n' "$STAGE_DIR"
		printf 'PF_PAYLOAD=%s\n' "$ppath"
		printf 'PF_BASE=%s\n' "$poff"
	} > "$STATE_DIR/meta"
	say "i:Listed $count partition images from payload.bin (none extracted yet)"
}

handle_zip() {
	zip_list="$STATE_DIR/zip.list"
	unzip -lq "$SRC_FILE" > "$zip_list" 2>/dev/null || die "Failed to read ZIP index: $SRC_FILE"

	# Parse `unzip -lq` output lines between dashed separators
	parsed="$STATE_DIR/zip.parsed"
	awk '
		/^-+[ \t]+-+/ { sep++; next }
		sep == 1 && NF >= 4 && $1 ~ /^[0-9]+$/ {
			sz = $1
			line = $0
			sub(/^[ \t]*[0-9]+[ \t]+[^ \t]+[ \t]+[^ \t]+[ \t]+/, "", line)
			if (line !~ /\/$/ && line !~ /^__MACOSX\//) {
				printf "%s\t%s\n", sz, line
			}
		}
	' "$zip_list" > "$parsed"

	# Check for payload.bin (prefer root-level first)
	p_row=$(awk -F'\t' '$2 == "payload.bin" { print; exit }' "$parsed")
	if [ -z "$p_row" ]; then
		p_row=$(awk -F'\t' '$2 ~ /(^|\/)payload\.bin$/ { print; exit }' "$parsed")
	fi

	if [ -n "$p_row" ]; then
		p_sz=$(printf '%s' "$p_row" | cut -f1)
		p_ent=$(printf '%s' "$p_row" | cut -f2)
		p_mb=$(u64_mb "$p_sz")

		# Store-method payload.bin: read it in place, no multi-GiB copy.
		p_base=$("$PT_BIN" zipbase "$SRC_FILE" "$p_ent" 2>/dev/null)
		case "$p_base" in ''|*[!0-9]*) p_base="" ;; esac
		if [ -n "$p_base" ]; then
			pick_stage_dir 65536
			rm -f "$zip_list" "$parsed"
			say "i:ZIP contains $p_ent (${p_mb} MiB) stored at offset $p_base -> reading it in place (no extraction)"
			register_payload "$SRC_FILE" "$p_base"
			return 0
		fi

		need_kb=$(u64_need_kb "$p_sz")
		pick_stage_dir "$need_kb"
		say "i:ZIP contains $p_ent (${p_mb} MiB) compressed -> extracting payload.bin to $STAGE_DIR..."
		unzip -oq "$SRC_FILE" -d "$STAGE_DIR" "$p_ent" || die "Failed to extract $p_ent from ZIP"
		rm -f "$zip_list" "$parsed"
		register_payload "$STAGE_DIR/$p_ent"
		return 0
	fi

	# Otherwise collect all *.img entries without extracting them
	img_list="$STATE_DIR/zip.imgs"
	awk -F'\t' 'tolower($2) ~ /\.img$/ { print }' "$parsed" > "$img_list"
	rm -f "$zip_list" "$parsed"

	: > "$STATE_DIR/entries"
	while IFS='	' read -r esz epath; do
		[ -n "$epath" ] || continue
		stub=$(unique_stub_name "$epath")
		: > "$STUB_DIR/$stub" || die "Cannot create stub $stub"
		printf '%s\tzip\t%s\t%s\n' "$stub" "$epath" "$esz" >> "$STATE_DIR/entries"
		mb=$(u64_mb "$esz")
		say "  + $stub <- $epath (${mb} MiB)"
	done < "$img_list"
	rm -f "$img_list"

	count=$(wc -l < "$STATE_DIR/entries" | tr -d ' ')
	[ "$count" -gt 0 ] || die "No payload.bin or .img files found inside ZIP"

	pick_stage_dir 65536
	{
		printf 'PF_MODE=zip\n'
		printf 'PF_SRC=%s\n' "$SRC_FILE"
		printf 'PF_STAGE=%s\n' "$STAGE_DIR"
		printf 'PF_PAYLOAD=\n'
	} > "$STATE_DIR/meta"
	say "i:Indexed $count .img files from ZIP (lazy single-file extraction on flash)"
}

handle_tar() {
	tflag="$1"  # "z" for tgz/tar.gz, "" for raw tar
	tlist="$STATE_DIR/tar.list"
	if [ -n "$tflag" ]; then
		tar -tzf "$SRC_FILE" > "$tlist" 2>/dev/null || die "Failed to list .tgz archive: $SRC_FILE"
		tmode=tgz
	else
		tar -tf "$SRC_FILE" > "$tlist" 2>/dev/null || die "Failed to list .tar archive: $SRC_FILE"
		tmode=tar
	fi

	p_ent=$(awk '$0 == "payload.bin" || $0 == "./payload.bin" { print; exit }' "$tlist")
	if [ -z "$p_ent" ]; then
		p_ent=$(awk '/(^|\/)payload\.bin$/ { print; exit }' "$tlist")
	fi

	if [ -n "$p_ent" ]; then
		pick_stage_dir 1048576
		say "i:Archive contains $p_ent -> extracting payload.bin to $STAGE_DIR..."
		if [ -n "$tflag" ]; then
			tar -xzf "$SRC_FILE" -C "$STAGE_DIR" "$p_ent" || die "Failed to extract $p_ent"
		else
			tar -xf "$SRC_FILE" -C "$STAGE_DIR" "$p_ent" || die "Failed to extract $p_ent"
		fi
		rm -f "$tlist"
		p_clean="${p_ent#./}"
		register_payload "$STAGE_DIR/$p_clean"
		return 0
	fi

	: > "$STATE_DIR/entries"
	awk '!/\/$/ && tolower($0) ~ /\.img$/ { print }' "$tlist" | while IFS= read -r epath; do
		[ -n "$epath" ] || continue
		stub=$(unique_stub_name "$epath")
		: > "$STUB_DIR/$stub" || die "Cannot create stub $stub"
		printf '%s\t%s\t%s\t0\n' "$stub" "$tmode" "$epath" >> "$STATE_DIR/entries"
		say "  + $stub <- $epath"
	done
	rm -f "$tlist"

	count=$(wc -l < "$STATE_DIR/entries" | tr -d ' ')
	[ "$count" -gt 0 ] || die "No payload.bin or .img files found inside archive"

	pick_stage_dir 65536
	{
		printf 'PF_MODE=%s\n' "$tmode"
		printf 'PF_SRC=%s\n' "$SRC_FILE"
		printf 'PF_STAGE=%s\n' "$STAGE_DIR"
		printf 'PF_PAYLOAD=\n'
	} > "$STATE_DIR/meta"
	say "i:Indexed $count .img files from archive (lazy single-file extraction on flash)"
}

cmd_prepare() {
	SRC_FILE="${1:-}"
	: > "$LOG" 2>/dev/null
	[ -n "$SRC_FILE" ] || die "No file selected"
	[ -f "$SRC_FILE" ] || die "File not found: $SRC_FILE"

	cleanup_all_stages
	mkdir -p "$STUB_DIR" "$STATE_DIR" || die "Cannot create staging dirs in /tmp"
	say "i:Inspecting $SRC_FILE..."

	m4=$(hex_at "$SRC_FILE" 0 4)
	m2="${m4%"${m4#????}"}"
	lc_ext=$(echo "$SRC_FILE" | tr 'A-Z' 'a-z')

	if [ "$m4" = "43724155" ]; then
		pick_stage_dir 65536
		register_payload "$SRC_FILE"
	elif [ "$m4" = "504b0304" ] || [ "$m4" = "504b0506" ] || [ "${lc_ext%.zip}" != "$lc_ext" ]; then
		handle_zip
	elif [ "$m2" = "1f8b" ] || [ "${lc_ext%.tgz}" != "$lc_ext" ] || [ "${lc_ext%.tar.gz}" != "$lc_ext" ]; then
		handle_tar "z"
	elif [ "$(hex_at "$SRC_FILE" 257 5)" = "7573746172" ] || [ "${lc_ext%.tar}" != "$lc_ext" ]; then
		handle_tar ""
	elif [ "$m4" = "3aff26ed" ] || [ "$m4" = "414e4452" ] || [ "$m4" = "41564230" ] || [ "${lc_ext%.img}" != "$lc_ext" ]; then
		stub="${SRC_FILE##*/}"
		: > "$STUB_DIR/$stub" || die "Cannot create stub $stub"
		printf '%s\traw\t%s\t0\n' "$stub" "$SRC_FILE" > "$STATE_DIR/entries"
		pick_stage_dir 16384
		{
			printf 'PF_MODE=raw\n'
			printf 'PF_SRC=%s\n' "$SRC_FILE"
			printf 'PF_STAGE=%s\n' "$STAGE_DIR"
			printf 'PF_PAYLOAD=\n'
		} > "$STATE_DIR/meta"
		say "  + $stub (direct image)"
	else
		die "Unsupported or unrecognized format (magic=$m4): $SRC_FILE"
	fi
}

load_meta() {
	[ -f "$STATE_DIR/meta" ] || die "No active partial-flash session. Select a source file first."
	[ -f "$STATE_DIR/entries" ] || die "Partial-flash index missing."
	PF_BASE=0
	while IFS='=' read -r k v; do
		case "$k" in
			PF_MODE)    PF_MODE="$v" ;;
			PF_SRC)     PF_SRC="$v" ;;
			PF_STAGE)   PF_STAGE="$v" ;;
			PF_PAYLOAD) PF_PAYLOAD="$v" ;;
			PF_BASE)    PF_BASE="$v" ;;
		esac
	done < "$STATE_DIR/meta"
}

resolve_targets() {  # resolve_targets <tw_flash_partition> <both_slots> -> sets TARGET_DEVS, TARGET_NAME
	mnt="${1%;}"
	mnt="${mnt%/}"
	both="${2:-0}"
	[ -n "$mnt" ] || die "No target partition selected"
	TARGET_NAME="${mnt#/}"

	slot=$(getprop ro.boot.slot_suffix 2>/dev/null)
	if [ -z "$slot" ]; then
		slot=$(tr ' ' '\n' < /proc/cmdline 2>/dev/null | sed -n 's/^androidboot\.slot_suffix=//p' | head -n 1)
	fi

	# Look up exact block device and slotselect flag in /etc/twrp.flags, then /etc/recovery.fstab
	fline=""
	for ftab in /etc/twrp.flags /etc/recovery.fstab; do
		[ -r "$ftab" ] || continue
		fline=$(awk -v m="$mnt" '$1 == m && $1 !~ /^#/ { print $3 "\t" $4; exit }' "$ftab")
		[ -n "$fline" ] && break
	done

	dev_base=""
	slotted=0
	if [ -n "$fline" ]; then
		dev_base=$(printf '%s' "$fline" | cut -f1)
		cflags=$(printf '%s' "$fline" | cut -f2)
		case "$cflags" in *slotselect*) slotted=1 ;; esac
	else
		# Direct fallback if partition name is in by-name, mapper, or explicit block dev
		if [ -b "$mnt" ]; then
			dev_base="$mnt"
		elif [ -e "/dev/block/by-name/${TARGET_NAME}" ]; then
			dev_base="/dev/block/by-name/${TARGET_NAME}"
		elif [ -e "/dev/block/mapper/${TARGET_NAME}" ]; then
			dev_base="/dev/block/mapper/${TARGET_NAME}"
			slotted=1
		elif [ -n "$slot" ] && [ -e "/dev/block/by-name/${TARGET_NAME}${slot}" ]; then
			dev_base="/dev/block/by-name/${TARGET_NAME}"
			slotted=1
		fi
	fi
	[ -n "$dev_base" ] || die "Cannot resolve block device for $mnt"

	# Check non-slot fallback if slotted not explicitly set in fstab
	if [ "$slotted" -eq 0 ] && [ -n "$slot" ] && [ ! -e "$dev_base" ] && [ -e "${dev_base}${slot}" ]; then
		slotted=1
	fi

	TARGET_DEVS=""
	if [ "$slotted" -eq 1 ] && [ -n "$slot" ] && [ -e "${dev_base}${slot}" ]; then
		TARGET_DEVS="${dev_base}${slot}"
		if [ "$both" = "1" ]; then
			other=_a
			[ "$slot" = "_a" ] && other=_b
			if [ -e "${dev_base}${other}" ]; then
				TARGET_DEVS="$TARGET_DEVS ${dev_base}${other}"
			else
				say "w:Inactive slot device ${dev_base}${other} not mapped; flashing active slot only."
			fi
		fi
	elif [ -e "$dev_base" ]; then
		TARGET_DEVS="$dev_base"
	else
		die "Target block device does not exist: ${dev_base}${slot} / ${dev_base}"
	fi
}

unmount_target_if_busy() {
	dev="$1"
	real_dev=$(readlink -f "$dev" 2>/dev/null || echo "$dev")
	awk -v d1="$dev" -v d2="$real_dev" '$1 == d1 || $1 == d2 { print $2 }' /proc/mounts | while IFS= read -r mp; do
		[ -n "$mp" ] || continue
		say "i:Unmounting $mp before flashing $dev"
		umount "$mp" 2>/dev/null || umount -lf "$mp" 2>/dev/null
	done
}

cmd_flash() {
	stub_arg="${1:-}"
	part_arg="${2:-}"
	vb_disable="${3:-0}"
	both_slots="${4:-0}"

	: > "$LOG" 2>/dev/null
	load_meta

	stub="${stub_arg##*/}"
	[ -n "$stub" ] || die "No image selected to flash"
	row=$(awk -F'\t' -v s="$stub" '$1 == s { print; exit }' "$STATE_DIR/entries")
	[ -n "$row" ] || die "Selected image '$stub' not found in current session index"

	emode=$(printf '%s' "$row" | cut -f2)
	eorig=$(printf '%s' "$row" | cut -f3)
	esize=$(printf '%s' "$row" | cut -f4)

	resolve_targets "$part_arg" "$both_slots"
	say "i:Flashing [$emode:$eorig] -> $part_arg ($TARGET_DEVS)"

	WORK_DIR="$PF_STAGE/work_$$"
	mkdir -p "$WORK_DIR" || die "Cannot create extract work dir in $PF_STAGE"

	cleanup_extract=1
	img_path=""
	case "$emode" in
		payload)
			# Write the decoded extents straight into the partition: no temp image
			# (saves one full-size write + read per partition).
			if [ "$vb_disable" != "1" ]; then
				first_dev=""
				for d in $TARGET_DEVS; do first_dev="$d"; break; done
				fsz=$(blockdev --getsize64 "$first_dev" 2>/dev/null)
				if [ -n "$fsz" ] && ! u64_gt "$esize" "$fsz"; then
					unmount_target_if_busy "$first_dev"
					blockdev --setrw "$first_dev" 2>/dev/null || true
					mb=$(u64_mb "$esize")
					say "i:Writing $mb MiB straight to $first_dev (payload hashes checked per op)"
					"$PT_BIN" extract "$PF_PAYLOAD" "$eorig" "$first_dev" "$PF_BASE" \
						|| die "Failed writing $eorig to $first_dev"
					sync
					blocks=$(awk -v n="$esize" 'BEGIN { printf "%d", int((n + 1048575) / 1048576) }')
					for dev in $TARGET_DEVS; do
						[ "$dev" = "$first_dev" ] && continue
						unmount_target_if_busy "$dev"
						blockdev --setrw "$dev" 2>/dev/null || true
						say "i:Copying $first_dev -> $dev"
						dd if="$first_dev" of="$dev" bs=1048576 count="$blocks" conv=notrunc 2>&1 \
							|| die "Copy failed on $dev"
						sync
					done
					rm -rf "$WORK_DIR"
					say "i:Done flashing $stub -> $TARGET_DEVS"
					exit 0
				fi
			fi
			need_kb=$(u64_need_kb "$esize")
			fk=$(dir_free_kb "$PF_STAGE")
			if [ "$fk" = "-1" ] || u64_lt "$fk" "$need_kb"; then
				pick_stage_dir "$need_kb"
				WORK_DIR="$STAGE_DIR/work_$$"
				mkdir -p "$WORK_DIR" || die "Cannot create extract work dir in $STAGE_DIR"
			fi
			img_path="$WORK_DIR/${stub}"
			"$PT_BIN" extract "$PF_PAYLOAD" "$eorig" "$img_path" "$PF_BASE" \
				|| { rm -rf "$WORK_DIR"; die "Failed extracting $eorig from payload.bin"; }
			;;
		zip)
			need_kb=$(u64_need_kb "$esize")
			fk=$(dir_free_kb "$PF_STAGE")
			if [ "$fk" = "-1" ] || u64_lt "$fk" "$need_kb"; then
				pick_stage_dir "$need_kb"
				WORK_DIR="$STAGE_DIR/work_$$"
				mkdir -p "$WORK_DIR" || die "Cannot create extract work dir in $STAGE_DIR"
			fi
			say "i:Extracting single file $eorig from ZIP..."
			unzip -oq "$PF_SRC" -d "$WORK_DIR" "$eorig" \
				|| { rm -rf "$WORK_DIR"; die "Failed extracting $eorig from ZIP"; }
			img_path="$WORK_DIR/$eorig"
			;;
		tgz)
			say "i:Extracting single file $eorig from .tgz..."
			tar -xzf "$PF_SRC" -C "$WORK_DIR" "$eorig" \
				|| { rm -rf "$WORK_DIR"; die "Failed extracting $eorig from archive"; }
			img_path="$WORK_DIR/${eorig#./}"
			;;
		tar)
			say "i:Extracting single file $eorig from .tar..."
			tar -xf "$PF_SRC" -C "$WORK_DIR" "$eorig" \
				|| { rm -rf "$WORK_DIR"; die "Failed extracting $eorig from archive"; }
			img_path="$WORK_DIR/${eorig#./}"
			;;
		raw)
			img_path="$eorig"
			cleanup_extract=0
			;;
		*)
			rm -rf "$WORK_DIR"
			die "Unknown extraction mode: $emode"
			;;
	esac

	[ -f "$img_path" ] || { [ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"; die "Extracted image missing: $img_path"; }

	if [ "$vb_disable" = "1" ]; then
		mnt_clean="${part_arg%;}"
		mnt_clean="${mnt_clean%/}"
		case "$mnt_clean" in
			/vbmeta|/vbmeta_system|/vbmeta_vendor)
				"$VB_BIN" "$part_arg" "$(dirname "$img_path")" "$(basename "$img_path")" "$both_slots"
				rc=$?
				[ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"
				exit $rc
				;;
			*)
				[ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"
				die "Disable verification only applies to /vbmeta, /vbmeta_system, /vbmeta_vendor (got $mnt_clean)"
				;;
		esac
	fi

	if [ "$(hex_at "$img_path" 0 4)" = "3aff26ed" ]; then
		say "i:Sparse image detected, converting with simg2img..."
		raw_img="$WORK_DIR/unsparse.img"
		simg2img "$img_path" "$raw_img" \
			|| { [ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"; die "simg2img failed"; }
		[ "$cleanup_extract" -eq 1 ] && rm -f "$img_path"
		img_path="$raw_img"
		cleanup_extract=1
	fi

	img_sz=$(wc -c < "$img_path" | tr -d ' ')
	[ -n "$img_sz" ] && u64_gt "$img_sz" 0 || { [ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"; die "Extracted image is 0 bytes"; }

	for dev in $TARGET_DEVS; do
		[ -e "$dev" ] || { [ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"; die "Missing target block device: $dev"; }
		dev_sz=$(blockdev --getsize64 "$dev" 2>/dev/null)
		if [ -n "$dev_sz" ] && u64_gt "$img_sz" "$dev_sz"; then
			[ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"
			die "Image ($img_sz bytes) exceeds $dev ($dev_sz bytes). Check Dynamic Partitions if logical!"
		fi

		unmount_target_if_busy "$dev"
		blockdev --setrw "$dev" 2>/dev/null || true

		say "i:Writing $img_sz bytes -> $dev..."
		dd if="$img_path" of="$dev" bs=65536 conv=notrunc 2>&1 \
			|| { [ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"; die "Write failed on $dev"; }
		sync

		# Verify written data matches (full SHA-256 up to 128 MiB, first 1 MiB for giant partitions)
		if u64_le "$img_sz" 134217728; then
			want=$(sha256sum "$img_path" | cut -c1-64)
			got=$( { dd if="$dev" bs=65536 count=$(( img_sz / 65536 )) 2>/dev/null; \
			         rem=$(( img_sz % 65536 )); \
			         [ "$rem" -gt 0 ] && dd if="$dev" bs=1 skip=$(( img_sz - rem )) count="$rem" 2>/dev/null; \
			       } | sha256sum | cut -c1-64 )
			[ "$want" = "$got" ] || { [ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"; die "Read-back verification failed on $dev ($got != $want)"; }
			say "i:Verified SHA-256 on $dev ($want)"
		else
			want=$(dd if="$img_path" bs=65536 count=16 2>/dev/null | sha256sum | cut -c1-64)
			got=$(dd if="$dev" bs=65536 count=16 2>/dev/null | sha256sum | cut -c1-64)
			[ "$want" = "$got" ] || { [ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"; die "Header read-back verification failed on $dev"; }
			say "i:Verified 1 MiB header SHA-256 on $dev ($want)"
		fi
	done

	[ "$cleanup_extract" -eq 1 ] && rm -rf "$WORK_DIR"
	say "i:Done flashing $stub -> $TARGET_DEVS"
	exit 0
}

case "${1:-}" in
	prepare) cmd_prepare "${2:-}" ;;
	flash)   cmd_flash "${2:-}" "${3:-}" "${4:-0}" "${5:-0}" ;;
	cleanup) cleanup_all_stages ;;
	*)       die "Usage: partial-flash prepare <src> | flash <stub> <part> [vbmeta] [both] | cleanup" ;;
esac
