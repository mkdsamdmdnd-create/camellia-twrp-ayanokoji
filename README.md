# camellia-twrp-ayanokoji

Custom TWRP toolkit and ramdisk patcher for Xiaomi Redmi Note 10 5G / POCO M3 Pro 5G (`camellia` / `mt6833`), adding dynamic partition recovery, OTA partial flashing, and hardware/UX fixes on top of a stock `TWRP.img`.

## Key Features

- **Flash Partial Partitions (`Advanced -> Flash Partial Partitions`)**:
  - Supports `payload.bin`, `.zip` (OTA with `payload.bin` or image archives), `.tgz` / `.tar`, and raw `.img`.
  - Indexes archive entries / `CrAU` v2 manifest first without unpacking all `.img` files upfront.
  - Extracts only the single selected `.img` on flash using a freestanding static AArch64 `payload_tool` (`REPLACE`, `REPLACE_BZ`, `REPLACE_XZ` LZMA2, `ZERO`, SHA-256 verification) or archive extraction, with 64-bit size handling (`>2 GiB` safe), sparse conversion (`simg2img`), and optional VBMeta verification-disable support.
- **Partition Doctor & Smart Mount (`Advanced -> Partition Doctor & Smart Mount`)**:
  - Boot-time `partdoc_boot` and interactive diagnostics/repair for `super` dynamic partitions (`system`, `system_ext`, `vendor`, `product`) across active/inactive A/B slots via static `dmctl` + `partdoc`.
  - Resolves broken slot dm-linear mappings and repairs filesystem/mount issues so all super partitions mount cleanly.
- **Dynamic Partitions Manager (`lpmeta` & UI)**:
  - Inspect `super` layout/free space, grow `system`, delete `product` for GSIs, and resize ext4 filesystems.
- **Expanded Partition Support & Boot/Hardware Fixes**:
  - 48-partition `twrp.flags` coverage (slotted A/B + non-slotted firmware/NVRAM/persist/protect/metadata image backup & flash).
  - Block-level FBE-safe `Format Data` (`dmremove` + `format-data.sh`).
  - `Disable verification` checkbox on `/vbmeta`, `/vbmeta_system`, `/vbmeta_vendor` + slot-switch VBMeta disable toggle.
  - Novatek touchscreen wake helper (`nvt-touch-resume.sh`), Google USB VID:PID (`18d1:4ee2`), critical IMEI/NVRAM/Persist backup & debug log export (`twrp-tools.sh`), and silenced boot probe error spam in `recovery`.

## Repository Layout

```text
.
├── Makefile
├── work/
│   ├── repack_twrp.py          # Patches ramdisk, portrait.xml, twrp.flags, USB/service rc & repacks AVB boot image
│   ├── verify_img.py           # Structural, XML, binary-patch & ramdisk manifest verification
│   ├── verify_sha.sh           # Extracts ramdisk and checks all ramdisk-files.sha256sum entries
│   ├── partial-flash.sh        # On-device partial partition indexer & lazy single-image flasher
│   ├── partdoc.sh              # Partition Doctor & Smart Mount engine
│   ├── lpfix.sh                # Boot-time lpmeta / dm-linear setup
│   ├── lpmeta                  # Dynamic partition (super) CLI manager
│   ├── vbmeta-flash.sh         # AVB flags patching + hash recalculation + read-back verify
│   ├── format-data.sh          # Safe encrypted /data wipe helper
│   ├── twrp-tools.sh           # Critical partition backup, log export & slot vbmeta tools
│   ├── injecttwrp              # Safe active-slot recovery flasher
│   ├── nvt-touch-resume.sh     # Display/touch wake helper
│   └── src/
│       ├── build_dmremove.py   # Minimal freestanding AArch64 ELF64 builder (.text + .rodata)
│       ├── build_payload_tool.py # Freestanding AArch64 ELF64 builder (.text + .rodata + .data + .bss)
│       ├── dmctl.c             # Device-mapper ioctl helper
│       ├── dmremove.c          # Device-mapper teardown helper
│       └── payload_tool.c      # Standalone CrAU v2 OTA payload inspector & extractor
```

## Build & Verify (WSL / Linux)

Requirements: `python3`, `clang` (with AArch64 target support), `gzip`, `cpio`, `sha256sum`, and base `TWRP.img` placed at the repo root.

```bash
# Compile static AArch64 tools (dmremove, dmctl, payload_tool)
make binaries

# Repack TWRP-lpfix.img from base TWRP.img
make build

# Verify header, AVB metadata, XML theme, binary patches, and all ramdisk SHA-256s
make verify
```

See [work/FLASH-GUIDE.md](work/FLASH-GUIDE.md) for flashing and recovery usage notes.
