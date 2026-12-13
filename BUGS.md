# Bug list - camellia TWRP (EvolutionX 16)

Status of every important problem found on this phone.
"Needs build" means the fix is in the source but no TWRP image has it yet.

## Fixed

### 1. TWRP crashed (signal 11) after applying an OTA - FIXED, needs build
- File: `patches/bootable_recovery/0006-fix-super-remap-crash.patch`
- Cause: `Prepare_All_Super_Volumes()` used an iterator after it was erased, and
  the super volumes were remapped even when the install failed.
- Fix: safe erase loop, and remap only on `INSTALL_SUCCESS`.
- Note: the OTA itself was **not** failing. The payload applied and the slot
  switched. TWRP only crashed after it, at the remap step.

### 2. Partial flash was very slow - FIXED, needs build
- Files: `device/xiaomi/camellia/tools/payload_tool.c`,
  `device/xiaomi/camellia/recovery/root/system/bin/partial-flash`
- Cause, two parts:
  1. The whole `payload.bin` (2.4 GiB) was copied out of the zip to `/sdcard1`
     before any partition was flashed. The SD card writes at about 4-14 MB/s, so
     that alone took many minutes.
  2. Each partition was decoded to a temp image, then copied with `dd`, then
     partly read back for a hash check. That is 3 full passes over the data.
- Fix:
  - `payload_tool zipbase <zip>` finds the `payload.bin` data offset inside the
    zip. The zip stores it uncompressed ("Stored"), so TWRP now reads it in
    place. Nothing is copied out.
  - `payload_tool extract ... <blockdev> [base]` writes the decoded extents
    straight into the partition. No temp image, no `dd`, no read-back.
    The payload's own per-op SHA-256 hashes are still checked.
  - "Flash to both slots" writes the first slot and then copies it with `dd`.
- Expected: one read of the payload instead of three writes plus a read.
  The `dd` copy is still used only for the second slot.
- No 50-minute build needed for this fix. Both changed files are in the
  recovery ramdisk, so `work/repack_files.py` puts them into the current
  image: `out/TWRP-3.8.0-Ayanokoji-camellia-fast.img`
  (md5 `90b5a684ff0f70b61d561e3d4a19c11e`, 64 MiB). Kernel, dtb and cmdline are
  the same. Only the ramdisk, its SHA-1 id and the AVB footer changed.
- Tested with a CPU emulator on the PC (no phone needed):
  `payload_tool zipbase work/evox.zip` returns `3901` (the real offset), and
  `payload_tool extract work/evox.zip boot /tmp/boot_test.img 3901` makes a
  file with the same md5 as the known-good boot image
  (`532b9f9d09fe5006022c3635415eae58`). The on-device timing is not measured yet.

### 3. Super volumes remapped before the OTA - FIXED, needs build
- File: `patches/bootable_recovery/0005-unmap-super-before-ota.patch`

### 4. Command output was not visible in the TWRP UI - FIXED, needs build
- File: `patches/bootable_recovery/0004-stream-command-output.patch`

## Open

### 5. Cloud build fails on the runner (not in the code)
- Runs `48979290104`, `48984725740`: "hosted runner lost communication".
- Run `48990559365`: timed out at 90 minutes with `-j1`.
- Current workflow: `mka bootimage -j1`, timeout 150 min (was 90), 8 GiB swap.
- The last `-j1` run was still working at 90 minutes, so the timeout was the
  problem, not the code. `-j2` is not used: it lost the runner heartbeat twice.
- The tools job (fast, about 2 minutes) compiles the C tools, so a fresh
  `payload_tool` can also be taken from the `aarch64-tools` artifact.

### 6. Boot slot is not always honoured
- The bootloader sometimes boots slot A when the stored slot says B.
  `fastboot --set-active=b` then a reboot fixes it. Not a TWRP bug.

## Known device facts
- TWRP lives in `boot` (recovery-as-boot). Flashing TWRP over the ROM boot image
  removes the ROM kernel.
- Slot B holds EvolutionX 16. `boot_b` currently holds the ROM kernel with the
  TWRP ramdisk injected with `magiskboot`.
- `/vendor` and `/system_root` mount only while slot B is active.

## The build command

Run this when you have time. It pushes, starts the cloud build, waits, puts the
finished image in `out/`, and sends a Windows notification on success or failure:

```bash
bash work/queued-build.sh
```

- Takes about 50 minutes.
- Success: `out/TWRP-3.8.0-Ayanokoji-camellia-boot.img` plus its `.md5`.
- Failure: notification says FAILED and the last log lines are printed.
- Use `bash work/queued-build.sh --no-push` to build the commit already on GitHub.
