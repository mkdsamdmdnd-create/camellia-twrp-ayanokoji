# Bug list - camellia TWRP (EvolutionX 16)

Status of every important problem found on this phone.
"Needs build" means the fix is in the source but no TWRP image has it yet.
Overnight note (2026-12-13, branch `overnight-twrp-upgrade`): all source
fixes below are committed; the repack image
`out/TWRP-3.8.0-Ayanokoji-camellia-overnight.img` carries every ramdisk-side
fix and passes the host harness 83/83. The C++ recovery patches (0004-0007)
still need one full CI build. The phone was not connected overnight, so
on-device re-test is still pending.

## Fixed

### 1. TWRP crashed (signal 11) after applying an OTA - FIXED, needs build
- File: `patches/bootable_recovery/0006-fix-super-remap-crash.patch`
- Overnight: verified present, commit history `de55b23`/`fb161d2` line;
  needs the 50-minute CI build (C++ patch, cannot be repacked).
- Cause: `Prepare_All_Super_Volumes()` used an iterator after it was erased, and
  the super volumes were remapped even when the install failed.
- Fix: safe erase loop, and remap only on `INSTALL_SUCCESS`.
- Note: the OTA itself was **not** failing. The payload applied and the slot
  switched. TWRP only crashed after it, at the remap step.

### 2. Partial flash was very slow - FIXED, needs build
- Files: `device/xiaomi/camellia/tools/payload_tool.c`,
  `device/xiaomi/camellia/recovery/root/system/bin/partial-flash`
- Overnight: `payload_tool info/check/--version` added (commit `3259f84`),
  `partial-flash info/check` added (commit `77f5cbc`). Host test on a
  synthetic CrAU payload: info/check/list/extract all pass. The fast
  in-place zip path from the earlier fix is already in the overnight image.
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
  recovery ramdisk, so `work/repack_files.py` puts them into the image.
  Kernel, dtb and cmdline stay the same; only the ramdisk, its SHA-1 id and
  the AVB footer change.
- Tested with a CPU emulator on the PC (no phone needed):
  `payload_tool zipbase work/evox.zip` returns `3901` (the real offset), and
  `payload_tool extract work/evox.zip boot /tmp/boot_test.img 3901` makes a
  file with the same md5 as the known-good boot image
  (`532b9f9d09fe5006022c3635415eae58`). The on-device timing is not measured yet.

### 3. Super volumes remapped before the OTA - FIXED, needs build
- File: `patches/bootable_recovery/0005-unmap-super-before-ota.patch`
- Overnight: unchanged, still needs the CI build.

### 4. Command output was not visible in the TWRP UI - FIXED, needs build
- File: `patches/bootable_recovery/0004-stream-command-output.patch`
- Overnight: unchanged, still needs the CI build.

### 7. Zip install stopped at once with no moving progress bar - FIXED, flashed
- Symptom: Install of `Evox.zip` showed "Step 1/2" and 0% for minutes, then
  `Error applying update: 7 (ErrorCode::kInstallDeviceOpenError)`.
- Cause: a leftover Virtual A/B merge of slot A, left by an earlier OTA that
  never booted Android. Two things block a new update after that merge:
  1. `libsnapshot` cannot clean up in recovery, so it writes state
     `MergeCompleted` (5) to `/metadata/ota/state`. Then
     `SnapshotManager::BeginUpdate()` refuses every update:
     "An update is already in progress, cannot begin a new update".
     The 7 silent minutes are `CleanupPreviousUpdateAction` finishing that
     old merge. It reports no progress to TWRP, so the bar does not move.
  2. The old `*_a-cow` extents stay in super's metadata and take
     3197 MiB, so super had 0 MiB free for a new snapshot.
- Fix: `/system/bin/ota-cleanup` (in the ramdisk) unmaps and deletes the
  leftover `*-cow` partitions with `partdmctl`/`lpmeta`, and removes
  `/metadata/ota/state` and the snapshot files. It does this only when the
  state is 0 (none) or 5 (merge completed), so it never breaks a running
  update. `update_engine_sideload` is now a small wrapper script that runs
  `ota-cleanup` and then `exec`s `/system/bin/update_engine_sideload.bin`.
- Source fix for the next build:
  `patches/bootable_recovery/0007-clear-stale-snapshot-state.patch` calls the
  same script before `Run_Update_Binary`. Then the wrapper is not needed.
- Tested on the phone: after the cleanup, the same `Evox.zip` installed with
  exit code 0 ("Step 1/2 Step 2/2", about 11 minutes), slot B holds the new
  ROM with its own `*_b-cow` and the phone booted EvolutionX.
- Image: `out/TWRP-3.8.0-Ayanokoji-camellia-fast.img`
  (md5 `e4decaff68e98e333d44fb77d7032621`).

## Open

### 5. Cloud build fails on the runner (not in the code)
- Runs `48979290104`, `48984725740`: "hosted runner lost communication".
- Run `48990559365`: timed out at 90 minutes with `-j1`.
- Current workflow: `mka bootimage -j1`, timeout 150 min (was 90), 8 GiB swap.
- Overnight: workflow hardened further (commit `c975e58`): the fast tools
  job now also runs `tools/test_camellia_twrp.py` when an image exists, and
  the full build no longer pins to `main` only (branch
  `overnight-twrp-upgrade` can trigger it). No CI run was started overnight
  (no `gh` CLI on this host); one 50-minute run is still owed.
- The last `-j1` run was still working at 90 minutes, so the timeout was the
  problem, not the code. `-j2` is not used: it lost the runner heartbeat twice.
- The tools job (fast, about 2 minutes) compiles the C tools, so a fresh
  `payload_tool` can also be taken from the `aarch64-tools` artifact.

### 8. ROM kernel + TWRP ramdisk does not boot - OPEN, do not use
- Overnight: re-checked, still open by design. `vbmeta-flash.sh status/check`
  (commit `6f9dac9`) lets you confirm AVB state before any slot experiment;
  do not flash `out/TWRP-3.8.0-Ayanokoji-camellia-evox-hybrid.img`.
- Idea: keep the ROM kernel (`boot.img`) and put the TWRP ramdisk on top
  (`work/make_hybrid.py`, and the same thing with `magiskboot`).
- Result: both images make the phone fall back to the bootloader right after
  the reboot. The plain TWRP image (own kernel) boots fine on both slots.
- So the phone cannot have Android and TWRP in `boot` at the same time.
  Recovery lives in `boot` here. Flash `boot.img` to the active slot to boot
  EvolutionX; flash the TWRP image to boot TWRP.

### 6. Boot slot is not always honoured
- The bootloader sometimes boots slot A when the stored slot says B.
  `fastboot --set-active=b` then a reboot fixes it. Not a TWRP bug.
- Overnight: `twrp-tools.sh slot-switch` now inspects slots read-only
  (`--dry-run`) and refuses to change the active slot (commit `676ed33`),
  so this tool can never make the slot state worse.

## Known device facts
- TWRP lives in `boot` (recovery-as-boot). Flashing TWRP over the ROM boot image
  removes the ROM kernel, so that slot boots TWRP and not Android.
- Both `boot_a` and `boot_b` hold the TWRP image
  `out/TWRP-3.8.0-Ayanokoji-camellia-fast.img`
  (md5 `e4decaff68e98e333d44fb77d7032621`). TWRP boots from slot A and slot B.
- EvolutionX 16 (`BP4A.251205.006`) is installed in super: `/dev/block/mapper/
  system_a` reads that build id. The super metadata describes the `*_a`
  partitions in both metadata slots.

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
