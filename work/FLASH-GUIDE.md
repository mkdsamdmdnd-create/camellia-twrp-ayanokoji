# EvolutionX 16 (camellia) — why TWRP fails at `Error applying update: 7` and how to flash it

## What recovery.log shows

Both attempts fail identically, at "Step 1/2":

- `I:operation_start: 'Flashing'` … `Installing zip file '/sdcard/EvolutionX-...zip'` → `Flashing A/B zip to inactive slot: B` → error
- `I:operation_start: 'Sideload'` → `adb sideload` → same error

The real failure, in order (line numbers from `recovery.log`):

```
dynamic_partition_control_android.cc(511)  Skip snapshot creation..
dynamic_partition_control_android.cc(524)  PrepareSnapshotPartitionsForUpdate failed in recovery.
                                           Attempt to overwrite existing partitions if possible
dynamic_partition_control_android.cc(356)  Created metadata for new update from slot A in /dev/block/by-name/super
dynamic_partition_control_android.cc(1035) Added group mediatek_dynamic_partitions_b with size 9122611200
builder.cpp(536)                           [liblp] Attempting to create duplication partition with name: system_b
dynamic_partition_control_android.cc(1054) Cannot add partition system_b to group mediatek_dynamic_partitions_b
dynamic_partition_control_android.cc(1006) Not using snapshot on VAB device because sideloading.
delta_performer.cc(822)                    Unable to initialize partition metadata for slot B
download_action.cc(222)                    Error ErrorCode::kInstallDeviceOpenError (7)
Error applying update: 7 (ErrorCode::kInstallDeviceOpenError)  Updater process ended with ERROR: 1
```

### Root cause

1. This TWRP build sets `ro.virtual_ab.skip_snapshot_creation=true` (it is in TWRP's
   `prop.default` in the recovery ramdisk, and its `update_engine_sideload` contains the
   `Skip snapshot creation..` code that reads it). That forces update_engine off the normal
   Virtual‑A/B snapshot path and onto the "overwrite the target partitions directly" fallback.
2. In that fallback, update_engine builds the target‑slot (B) metadata with
   `MetadataBuilder::NewForUpdate(super, source=A, target=B, always_keep_source_slot=false)`.
   liblp's `UpdateMetadataForInPlaceSnapshot()` then renames every `*_a` partition in the
   super's metadata slot to `*_b`, and `DeleteGroupsWithSuffix(builder, "_b")` is supposed to
   delete those again (groups + their partitions) before they are re-added.
3. On this device the super metadata group is named **`mediatek_dynamic_partitions`**
   (no `_a`/`_b` suffix). So nothing is deleted, while the renamed `system_b` remains in the
   builder. (This layout is deduced from the log: the payload declares the unsuffixed group,
   no `Removing group *_b` lines appear, `Added group ..._b` succeeds, yet `system_b` already
   exists when it is re-added.) → `AddPartition("system_b")` returns "Attempting to create duplication partition"
   → update_engine cannot initialise slot B metadata → `kInstallDeviceOpenError` (error 7).

So it is not a corrupt download and not a broken ROM zip (payload hash/metadata verified fine).
It is TWRP's patched update_engine failing to rebuild dynamic-partition metadata for this
device's super layout. The ROM is a *pure A/B payload OTA* (only `payload.bin`,
`payload_properties.txt`, `care_map.pb`, `metadata`, no `META-INF` installer script), so TWRP
can only run it through that broken path.

### What the failure leaves behind

The run itself stops while preparing metadata, before the payload copy — but the phone does not
stay untouched, and an earlier version of this note was wrong to say so. What is actually on the
device (dumped super metadata and both slots mounted, 2026-12-06):

- **Slot B holds the installed ROM.** `system_b`, `system_ext_b`, `vendor_b` and `product_b` all
  carry valid ext4 filesystems with EvolutionX 16 content: `/system_root` reads
  `ro.build.display.id=BP4A.251205.006` and `/vendor` reads
  `ro.vendor.build.date=Mon May 25 17:06:49 UTC 2026` (Xiaomi `camellia` vendor).
- **Slot A's dynamic partitions no longer hold filesystems.** The two metadata slots describe
  *different* layouts: slot 0 (used when booting slot A) puts `vendor_a` at 5391 MiB, 640.4 MiB
  long, while slot 1 (used when booting slot B) puts `product_b` at 2491 MiB, 3015.9 MiB long.
  `product_b` therefore covers 5391–5507 MiB, i.e. the first 116 MiB of `vendor_a` — including its
  ext4 superblock at +1 KiB, which is why `e2fsck -n /dev/block/mapper/vendor_a` answers
  `Bad magic number in super-block`. So on slot A the dm device for `/vendor` exists but there is
  nothing mountable behind it — that, and not TWRP, is why `Can't probe device /dev/block/dm-3` →
  `Failed to mount '/vendor' (Invalid argument)` appears. Flags and fstab cannot change this; slot
  A mounts again only after `super` is reflashed (or slot 0's metadata is repointed at slot B's
  extents, which makes it a copy of the ROM rather than MIUI).
- **Both `boot_a` and `boot_b` contain TWRP**, not the ROM kernel, so the ROM boots again only
  after `evolutionx-boot.img` is flashed to the active slot's boot partition.

## Fix: flash it from the ROM's own recovery

The ROM ships its recovery inside the `boot` partition image (AOSP recovery-as-boot: it
contains `system/bin/recovery`, `update_engine_sideload`, `minadbd`, `fastbootd`). I extracted
it from the payload for you:

- [evolutionx-boot.img](evolutionx-boot.img) — ROM boot/recovery image (64 MiB, AVB-signed)
- [evolutionx-vbmeta.img](evolutionx-vbmeta.img), [evolutionx-vbmeta_system.img](evolutionx-vbmeta_system.img), [evolutionx-vbmeta_vendor.img](evolutionx-vbmeta_vendor.img) — only needed if the device refuses to boot afterwards

This recovery's `update_engine_sideload` has **no** `skip_snapshot_creation` code, so it uses
the normal Virtual‑A/B snapshot path — the code path that hits the duplicate-partition error is
never entered.

### Steps

Prerequisite: stock **MIUI 14 (V14.0.x)** firmware base, unlocked bootloader.

1. Power off, hold **Vol‑ + Power** to enter fastboot, then:

   ```bash
   fastboot devices
   fastboot flash boot evolutionx-boot.img
   fastboot reboot recovery        # if it doesn't come up: hold Vol+ + Power
   ```

2. In the ROM recovery: **Factory reset → Format data / factory reset** (required on a first
   install from MIUI).
3. **Apply update → Apply from ADB**, then:

   ```bash
   adb sideload EvolutionX-16.0-20260525-camellia-11.7-Unofficial.zip
   ```

4. Let it finish, then **Reboot system**. First boot takes several minutes (data is encrypted
   again on first boot; that is expected).

If the device panics/refuses to boot (AVB): reboot to fastboot and

```bash
fastboot --disable-verity --disable-verification flash vbmeta evolutionx-vbmeta.img
```

### Notes

- This replaces TWRP in the boot partition with the ROM's kernel + recovery. Do **not** flash
  TWRP.img afterwards — on this device recovery lives in `boot.img`, so flashing TWRP removes
  the ROM kernel and the ROM will not boot.
- To unpack the payload again (e.g. to get `vbmeta`, or the full `system`/`vendor` images):
  `python3 ota/extract_payload.py boot vbmeta` (add partition names as arguments).
- Alternative, if you must keep TWRP: TWRP's `prop.default` would have to be repacked with
  `ro.virtual_ab.skip_snapshot_creation` removed/`0` so update_engine takes the snapshot path.
  That is untested on this device and is a modification of the recovery image.

## Running TWRP on slot B so `/vendor` mounts (verified)

TWRP can only mount `/vendor` while **slot B** is active, because that is where the extents with a
filesystem live. Done and checked on 2026-12-06: after a fresh reboot TWRP comes up as
`ro.boot.slot_suffix=_b` and both `/system_root` and `/vendor` mount.

1. `fastboot --set-active=b`
2. `fastboot --disable-verity --disable-verification flash vbmeta_b <vbmeta_b image>` — required.
   Slot B's `vbmeta` still had verification enabled (flags `0x1`), and with it the bootloader
   rejects the repacked, AVB-invalid TWRP `boot_b` and drops straight back to fastboot. `vbmeta_a`
   already had flags `0x3`, which is why the identical TWRP image boots on slot A. The original
   `vbmeta_b` is backed up on the phone as `/sdcard/vbmeta_b-backup.img`.
3. `fastboot reboot recovery` — a plain `fastboot reboot` requests a normal boot, which cannot work
   here (there is no bootable system for it), and lands in fastboot.
4. In TWRP: **Mount → System / Vendor**, or `adb shell twrp mount /system_root` and
   `twrp mount /vendor`.

Result on slot B: `/dev/block/dm-2` mounted at `/system_root` and `/dev/block/dm-4` at `/vendor`
(both `ext4 ro`), with `/vendor/build.prop` (`ro.vendor.build.date=Mon May 25 17:06:49 UTC 2026`)
and `/vendor/firmware` readable, and `/system_root/system/build.prop` showing
`ro.build.display.id=BP4A.251205.006`. `TWRP-lpfix.img` no longer overrides `/vendor` with the
non-existent `/dev/block/mapper/vendor`, so TWRP uses the dynamic partition it maps from `super`
itself. `boot_b` (previously an older TWRP build) is backed up on the phone as
`/sdcard/boot_b-backup.img`; to boot the ROM again, flash `evolutionx-boot.img` to the active
slot's boot partition.

### If TWRP comes up on slot A: fixed in the metadata, no longer a failure (2026-12-06)

The bootloader does not always honour the stored slot. Observed at 08:15: with
`fastboot getvar current-slot` reporting `b` and the `misc` slot field reading `_b`, the device
still booted `boot_a`. TWRP then mapped `vendor_a`, `mount /vendor` failed with
`Can't probe device /dev/block/dm-3`, and the result looked like "both slots are broken".

That was a metadata problem, not a build problem. Metadata slot 0 (used when booting slot A) still
described the old MIUI layout, whose `vendor_a` extent (5391 MiB, 640.4 MiB long) is physically
covered by slot B's `product_b` (2491 MiB, 3015.9 MiB long) — the first 116 MiB of `vendor_a`,
including its ext4 superblock, had been overwritten by the ROM install.

`work/mirror_slot0.py` copies metadata slot 1 into slot 0 and renames every `_b` partition (and its
group) to `_a`, so both slots now map the same, valid extents:

| partition | extent |
|---|---|
| `system_a` | 1 MiB + 1042.3 MiB |
| `system_ext_a` | 1043.5 MiB + 947.2 MiB |
| `vendor_a` | 1991 MiB + 499.5 MiB |
| `product_a` | 2491 MiB + 3015.9 MiB |

Both the primary and the backup copy of slot 0's metadata are written, so a reboot cannot bring the
old layout back. Verified from the device: `e2fsck -n /dev/block/mapper/vendor_a` now prints
`vendor: clean, 2126/2176 files` — identical to `vendor_b` — and `system_a` is clean too. Slot 1
(and therefore slot B) is untouched. The pre-change 4 MiB metadata area is on the phone as
`/sdcard/super_meta_before_mirror.bin` (md5 `6e8f392d37cc8da0479a665ae7cac575`); `dd` it back over
the start of `super` to undo.

So a fallback to `_a` is now harmless. If it happens anyway, `fastboot --set-active=b` followed by
`fastboot reboot recovery` still returns to `_b` (verified twice; a plain `adb reboot recovery`
issued from a working slot-B TWRP also returns on `_b`).

Check what is running with:

```bash
adb shell 'getprop ro.boot.slot_suffix'   # _a / _b both mount /vendor now
```

## Dynamic partitions in the TWRP UI: system, system_ext, vendor, product, super

TWRP 12.1 mounts the four logical partitions out of `super`, but it refuses to back them up or use
them as flash targets: any fstab entry with the `logical` flag sets `Is_Super`, and
`TWPartitionManager::Prepare_Super_Volume()` then calls `Set_Can_Be_Backed_Up(false)` and
`Set_Can_Be_Wiped(false)` (`partition.cpp` / `partitionmanager.cpp`, android-12.1). That is why
they were visible under Mount but absent from Backup and Install Image.

`TWRP-lpfix.img` therefore adds a raw (dd) target for each of them to `/system/etc/twrp.flags`:

```
/system_image      emmc  /dev/block/mapper/system      flags=display="System Image";backup=1;flashimg=1;slotselect
/system_ext_image  emmc  /dev/block/mapper/system_ext  flags=display="System_EXT Image";backup=1;flashimg=1;slotselect
/vendor_image      emmc  /dev/block/mapper/vendor      flags=display="Vendor Image";backup=1;flashimg=1;slotselect
/product_image     emmc  /dev/block/mapper/product     flags=display="Product Image";backup=1;flashimg=1;slotselect
```

`slotselect` appends the active `_a`/`_b` suffix, so the path always resolves to the running slot's
mapper node. Result: **Backup** lists System Image / System_EXT Image / Vendor Image / Product Image
and **Install → Install Image** can write to any of them. These are raw images, not tar archives —
which is exactly the format a GSI comes in.

`/super` is deliberately **not** listed. TWRP creates it itself (`Setup_Super_Partition()`) and
`recovery.log` already shows it as `Super (system system_ext vendor product)`, 8704 MiB, with
`Can_Be_Backed_Up` and `Can_Flash_Img` — so super can be backed up and restored/flashed whole
without a second, conflicting entry.

### Resizing: `lpmeta`

The image targets are only as large as the current liblp extent (`system_a` is 1042.3 MiB, which is
smaller than most GSIs). `system/bin/lpmeta` resizes the logical partitions in super itself, from
the TWRP terminal or over adb:

```
adb shell lpmeta info                 # partitions, sizes, extents, group usage
adb shell lpmeta free                 # free space inside super
adb shell lpmeta delete product       # free product's 3 GB (no extents left)
adb shell lpmeta grow system 2000     # grow system to 2000 MiB
adb shell lpmeta shrink vendor 400
adb shell lpmeta fs system            # e2fsck + resize2fs after a recovery restart
```

It grows by appending an extra extent, which liblp allows and dm-linear maps as one contiguous
virtual device, so the new space does not have to sit next to the old extent. Free space is only
allocated if **both** metadata slots leave it unused, so this cannot recreate the `vendor_a`
overlap. Each write keeps a rollback copy in `/tmp/lpmeta/rollback.bin` and re-reads the metadata to
check the checksums, bounds and overlaps before exiting; if any check fails it restores the backup.
`LP_SLOT=1 lpmeta info` inspects the other slot's metadata; `LP_SUPER=<file>` works on a copy.

After `grow`/`shrink`/`delete` the dm device keeps its old size until recovery restarts, so:

```
adb reboot recovery                   # re-read metadata, remap
adb shell lpmeta fs system            # grow the ext4 filesystem into the new space
```

### Flashing a GSI

1. Copy the GSI to the phone (`adb push system.img /sdcard/`).
2. `adb shell lpmeta grow system $(( ($(stat -c %s /sdcard/system.img) + 1048575) / 1048576 + 1 ))`
   (one extra MiB of slack) — if there is not enough free space the tool says so; free some
   with `lpmeta delete product` (or `lpmeta shrink`), then retry.
3. `adb reboot recovery`, then `adb shell lpmeta fs system` (same-size images do not need this).
4. TWRP → **Install → Install Image** → pick the GSI → **System Image** → flash. A GSI that ships
   `super.img` or a payload zip should be flashed whole to **Super** instead (or via
   `fastboot flash super`).
5. Wipe data (the GSI needs its own `/data`), then reboot. `vbmeta` verification is already
   disabled on both slots.

Alternative that skips TWRP's UI: reboot to fastbootd from TWRP (**Reboot → Fastboot**) and use
`fastboot flash system system.img` — fastbootd talks liblp directly, but it still needs the free
space from step 2 to exist.

### vbmeta: "Disable verification" checkbox

**Install → Install Image** → pick a vbmeta image → in the partition list select `/vbmeta`,
`/vbmeta_system` or `/vbmeta_vendor`. Only for those three targets a **Disable verification**
checkbox appears (it sits between the partition list and "Flash to both slots"). Tick it and the
confirm slider turns into **"Swipe to flash with verification disabled"**, which runs
`/system/bin/vbmeta-flash.sh` instead of TWRP's plain image write. That is the recovery-side
equivalent of:

```
fastboot --disable-verity --disable-verification flash vbmeta vbmeta.img
```

The script

* sets `AVB_VBMETA_IMAGE_FLAGS_HASHTREE_DISABLED` (bit 0 → dm-verity off) and
  `AVB_VBMETA_IMAGE_FLAGS_VERIFICATION_DISABLED` (bit 1 → AVB off) in the 256-byte vbmeta header
  (`flags`, offset 120, big endian),
* recomputes the header hash (SHA-256 over `header[0:256]` + the auxiliary data block) so the image
  stays internally consistent. The RSA signature is left alone — re-signing needs the release key,
  exactly like fastboot — so the bootloader has to be unlocked,
* saves the current partition content to `/sdcard/backup_twrp/vbmeta*_<slot>-<date>.img` first,
* writes the image, syncs, reads it back and compares SHA-256, then re-reads the flags from the
  partition.

"Flash to both slots" is honoured (writes `vbmeta_a` and `vbmeta_b`). Every run is logged to
`/tmp/vbmeta-flash.log`. Any other target (`/boot`, `/system_image`, …) is refused by the script, so
the checkbox cannot be used to patch the wrong partition. Unticking the box and swiping gives the
normal, unpatched TWRP flash.

### Touchscreen: dead touch on the second boot into recovery

TWRP blanks the panel when its screen timeout expires (`lcd-backlight` → 0). On this device
nothing unblanks it again, so the kernel never calls `nvt_ts_resume()` for the Novatek nt36672C.
The IC stays in wakeup-gesture mode — `dmesg` fills with `nvt_ts_wakeup_gesture_report:
gesture_id = 1` — normal touch reports stop and the screen ignores touch until the next reboot.
That is why the first boot into TWRP answers to touch and a later one looks dead.

The build fixes it in two places:

* `twres/portrait.xml`: every entry to the main page sets `tw_screen_timeout_secs=0`, so TWRP
  never blanks the panel. This is the same switch as Settings → Screen → "Enable screen
  timeout", forced off.
* `system/bin/nvt-touch-resume.sh`, run once per boot by the `nvt_touch` init service: performs
  one real `fb0` blank → unblank transition, which runs `nvt_ts_resume()` (and
  `nvt_irq_enable enable=1`) so the IC is awake even if the previous session left it asleep.
  Log: `/tmp/nvt-touch.log`.

Side effect: the recovery screen no longer sleeps on its own. Measured on device, 120 s idle
after boot: `nvt_ts_wakeup_gesture` count 0, no `nvt_ts_suspend`, backlight still 204.

### Flashing this build

The current build is `TWRP-lpfix.img`, md5 `441f038801248d51f55a89f7c4fb0428`. Flash it to the
slot TWRP boots from (`boot_a` on this unit — `boot_b` holds the ROM boot image and any TWRP
image there bootloops):

```bash
fastboot --set-active=a
fastboot flash boot_a TWRP-lpfix.img
fastboot reboot recovery
```
