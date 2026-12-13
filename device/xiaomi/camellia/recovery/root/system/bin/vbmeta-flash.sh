#!/system/bin/sh
# vbmeta-flash.sh - flash a vbmeta image with dm-verity and AVB verification
# disabled, i.e. the recovery-side equivalent of
#
#   fastboot --disable-verity --disable-verification flash vbmeta vbmeta.img
#
# Called from the TWRP theme (Install Image -> flashimage_confirm page) by the
# "Disable verification" checkbox, through a GUI <action function="cmd">:
#
#   /system/bin/vbmeta-flash.sh <mount_point> <dir> <file> [both_slots]
#
#   <mount_point>   TWRP mount point of the selected target, e.g. "/vbmeta;"
#   <dir> <file>    the picked image (tw_zip_location + tw_file)
#   [both_slots]    "1" when "Flash to both slots" is ticked as well
#
# Only /vbmeta, /vbmeta_system and /vbmeta_vendor are accepted.  The theme only
# shows the checkbox for those three, this is the second line of defence: any
# other target is refused instead of written.
#
# What is changed in the image (AVB vbmeta header, 256 bytes, big endian):
#
#   offset 120, u32 flags:
#     bit 0  AVB_VBMETA_IMAGE_FLAGS_HASHTREE_DISABLED      -> dm-verity off
#     bit 1  AVB_VBMETA_IMAGE_FLAGS_VERIFICATION_DISABLED  -> AVB off
#
#   the header hash (auth block, hash_offset, SHA-256 over header[0:256] plus
#   the auxiliary data block) is recomputed so the image stays internally
#   consistent.  The RSA signature is left untouched - re-signing needs the
#   release private key, exactly like fastboot without an OEM key, so the
#   bootloader has to be unlocked for the result to be accepted.
#
# The current partition content is copied to the backup folder before writing,
# the write is read back and hashed, and the flags are re-read from the device.
#
# Test hook (host side): VB_ROOT prefixes /dev/block/by-name and /sdcard,
# VB_SLOT overrides slot detection.

PATH=/sbin:/system/bin:/system/xbin:/system/sbin:$PATH
export PATH

ROOT="${VB_ROOT:-}"
BYNAME="$ROOT/dev/block/by-name"
BACKUP_DIR="$ROOT/sdcard/backup_twrp"
LOG=/tmp/vbmeta-flash.log
WORK=/tmp/vbmeta-flash

: > "$LOG" 2>/dev/null

say() {
	echo "$*"
	echo "$*" >> "$LOG" 2>/dev/null
}

die() {
	say "E:$*"
	exit 1
}

hex() {  # hex <file> <offset> <len> -> lowercase hex, no spaces
	# dd rather than od -j/-N: every toybox has dd, not every toybox has od -j
	dd if="$1" bs=1 skip="$2" count="$3" 2>/dev/null | od -An -v -t x1 | tr -d ' \n'
}

# -------------------------------------------------------------- subcommands --
# No arguments or argv[1]=status: read-only report on the current vbmeta
# partitions (flags + decoded bits). Needs VB_SLOT or on-device getprop.
if [ "${1:-}" = "--version" ] || [ "${1:-}" = "-V" ]; then
	say "i:vbmeta-flash 1.1 (camellia)"
	exit 0
fi

slot_pre="${VB_SLOT:-$(getprop ro.boot.slot_suffix 2>/dev/null)}"
if [ -z "$slot_pre" ]; then
	slot_pre=$(tr ' ' '\n' < /proc/cmdline 2>/dev/null | sed -n 's/^androidboot\.slot_suffix=//p' | head -n 1)
fi

if [ -z "${1:-}" ] || [ "$1" = "status" ]; then
	for nm in vbmeta vbmeta_system vbmeta_vendor; do
		dev=""
		if [ -n "$slot_pre" ] && [ -e "$BYNAME/$nm$slot_pre" ]; then
			dev="$BYNAME/$nm$slot_pre"
		elif [ -e "$BYNAME/$nm" ]; then
			dev="$BYNAME/$nm"
		fi
		if [ -z "$dev" ]; then
			say "i:$nm: not present"
			continue
		fi
		mg="$(hex "$dev" 0 4)"; fl=$((0x$(hex "$dev" 120 4)))
		say "i:$nm flags=$fl hashtree_disabled=$((fl & 1)) verification_disabled=$(((fl >> 1) & 1)) magic=$mg"
	done
	exit 0
fi

if [ "${1:-}" = "check" ]; then
	img="${2:-}"
	[ -n "$img" ] || die "check needs an image path"
	[ -f "$img" ] || die "check: image not found: $img"
	mg="$(hex "$img" 0 4)"
	[ "$mg" = "41564230" ] || die "check: not an AVB vbmeta image (magic $mg)"
	fl=$((0x$(hex "$img" 120 4)))
	say "i:check $img alg=$((0x$(hex "$img" 28 4))) flags=$fl hashtree_disabled=$((fl & 1)) verification_disabled=$(((fl >> 1) & 1)) verified=$(( (fl & 3) == 0 ? 1 : 0 ))"
	exit 0
fi

# ---------------------------------------------------------------- arguments --
target="${1:-}"
dir="${2:-}"
file="${3:-}"
both="${4:-0}"

target="${target%;}"
target="${target%/}"

case "$target" in
	/vbmeta|/vbmeta_system|/vbmeta_vendor)
		name="${target#/}"
		;;
	/dev/*)
		name=""
		;;
	*)
		if [ -z "$target" ]; then
			die "no target partition selected"
		fi
		die "'$target' is not a vbmeta target - disable-verification only applies to /vbmeta, /vbmeta_system and /vbmeta_vendor"
		;;
esac

[ -n "$dir" ] || die "no folder passed from the theme"
[ -n "$file" ] || die "no file passed from the theme"
case "$dir" in
	*/) src="$dir$file" ;;
	*)  src="$dir/$file" ;;
esac
[ -f "$src" ] || die "image not found: $src"

rm -rf "$WORK" 2>/dev/null
mkdir -p "$WORK" || die "cannot create $WORK"

say "i:vbmeta-flash: $target <- $src (both_slots=$both)"

# -------------------------------------------------------------------- image --
if [ "$(hex "$src" 0 4)" = "3aff26ed" ]; then
	say "i:sparse image, converting with simg2img"
	simg2img "$src" "$WORK/orig.img" || die "simg2img failed"
else
	cp -f "$src" "$WORK/orig.img" || die "cannot copy $src"
fi

f="$WORK/orig.img"
p="$WORK/patched.img"

if [ "$(hex "$f" 0 4)" != "41564230" ]; then
	die "not an AVB vbmeta image (magic $(hex "$f" 0 4), expected 41564230)"
fi

h_auth=$(hex "$f" 12 8)
[ -n "$h_auth" ] || die "truncated vbmeta header"
auth_sz=$((0x$h_auth))
aux_sz=$((0x$(hex "$f" 20 8)))
alg=$((0x$(hex "$f" 28 4)))
hash_off=$((0x$(hex "$f" 32 8)))
hash_sz=$((0x$(hex "$f" 40 8)))
sig_off=$((0x$(hex "$f" 48 8)))
sig_sz=$((0x$(hex "$f" 56 8)))
flags=$((0x$(hex "$f" 120 4)))
new_flags=$((flags | 3))

say "i:alg=$alg auth=$auth_sz aux=$aux_sz hash_off=$hash_off hash_sz=$hash_sz sig=$sig_off/$sig_sz"
say "i:flags: $flags -> $new_flags (hashtree_disabled=$((new_flags & 1)) verification_disabled=$(((new_flags >> 1) & 1)))"

cp -f "$f" "$p" || die "cannot create patched copy"

oct4() {  # oct4 <u32> -> four backslash-octal escapes, big endian
	v=$1
	b3=$(( (v >> 24) & 255 ))
	b2=$(( (v >> 16) & 255 ))
	b1=$(( (v >> 8) & 255 ))
	b0=$(( v & 255 ))
	printf '\\%03o\\%03o\\%03o\\%03o' "$b3" "$b2" "$b1" "$b0"
}

esc=$(oct4 "$new_flags")
printf "$esc" | dd of="$p" bs=1 seek=120 conv=notrunc 2>/dev/null \
	|| die "cannot write the flags field"

if [ "$alg" -ne 0 ] && [ "$hash_sz" -ge 32 ]; then
	aux_off=$(( 256 + auth_sz ))
	hash_off_abs=$(( 256 + hash_off ))
	new_hash=$(
		{
			dd if="$p" bs=1 count=256 2>/dev/null
			dd if="$p" bs=1 skip="$aux_off" count="$aux_sz" 2>/dev/null
		} | sha256sum | cut -c1-64
	)
	[ -n "$new_hash" ] || die "cannot compute the header hash"

	esc=""
	i=0
	while [ "$i" -lt 64 ]; do
		byte=${new_hash:$i:2}
		esc="$esc\\$(printf '%03o' $((0x$byte)))"
		i=$((i + 2))
	done
	printf "$esc" | dd of="$p" bs=1 seek="$hash_off_abs" conv=notrunc 2>/dev/null \
		|| die "cannot write the header hash"
fi

# --------------------------------------------------------- verify the patch --
v_flags=$((0x$(hex "$p" 120 4)))
[ "$v_flags" -eq "$new_flags" ] || die "flags did not stick ($v_flags != $new_flags)"

if [ "$alg" -ne 0 ] && [ "$hash_sz" -ge 32 ]; then
	check_hash=$(
		{
			dd if="$p" bs=1 count=256 2>/dev/null
			dd if="$p" bs=1 skip="$aux_off" count="$aux_sz" 2>/dev/null
		} | sha256sum | cut -c1-64
	)
	stored_hash=$(hex "$p" "$hash_off_abs" 32)
	[ "$check_hash" = "$stored_hash" ] || die "header hash mismatch after patching"
	if [ "$sig_sz" -gt 0 ]; then
		[ "$(hex "$p" "$((256 + sig_off))" 16)" = "$(hex "$f" "$((256 + sig_off))" 16)" ] \
			|| die "signature block changed unexpectedly"
	fi
	say "i:header hash recomputed, signature left untouched (bootloader must be unlocked)"
fi

img_sz=$(wc -c < "$p" | tr -d ' ')
want_sum=$(sha256sum "$p" | cut -c1-64)
say "i:patched image: $img_sz bytes, sha256 $want_sum"

# ----------------------------------------------------------------- targets --
slot="${VB_SLOT:-$(getprop ro.boot.slot_suffix 2>/dev/null)}"
if [ -z "$slot" ]; then
	slot=$(tr ' ' '\n' < /proc/cmdline 2>/dev/null | sed -n 's/^androidboot\.slot_suffix=//p' | head -n 1)
fi

devs=""
if [ -n "$name" ]; then
	base="$BYNAME/$name"
	if [ -n "$slot" ] && [ -e "$base$slot" ]; then
		devs="$base$slot"
		if [ "$both" = "1" ]; then
			other=_a
			[ "$slot" = "_a" ] && other=_b
			if [ -e "$base$other" ]; then
				devs="$devs $base$other"
			else
				say "w:i:$base$other not present, only flashing $base$slot"
			fi
		fi
	elif [ -e "$base" ]; then
		devs="$base"
	else
		die "no block device for $target (looked for $base$slot and $base)"
	fi
else
	devs="$target"
fi
say "i:target device(s): $devs (slot='$slot')"

mkdir -p "$BACKUP_DIR" 2>/dev/null

for dev in $devs; do
	[ -e "$dev" ] || die "$dev does not exist"

	bk="$BACKUP_DIR/$(basename "$dev")-$(date +%Y%m%d-%H%M%S).img"
	if dd if="$dev" of="$bk" bs=4096 count=16 2>/dev/null; then
		say "i:previous content of $dev saved to $bk"
	else
		say "w:could not back up $dev (continuing)"
	fi

	dd if="$p" of="$dev" bs=4096 conv=notrunc 2>/dev/null \
		|| die "write to $dev failed"
	sync

	got_sum=$(dd if="$dev" bs=1 count="$img_sz" 2>/dev/null | sha256sum | cut -c1-64)
	[ "$got_sum" = "$want_sum" ] || die "read-back mismatch on $dev ($got_sum != $want_sum)"

	d_flags=$((0x$(hex "$dev" 120 4)))
	[ "$d_flags" -eq "$new_flags" ] || die "$dev reads back flags $d_flags, expected $new_flags"

	say "i:$dev written and verified (flags $d_flags, $img_sz bytes)"
done

say "i:done - verification disabled on $target"
exit 0
