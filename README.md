# camellia-twrp-ayanokoji

Custom TWRP 3.8.0 (`twrp-12.1`) source build and toolkit for Xiaomi Redmi Note 10 5G / POCO M3 Pro 5G (`camellia` / `mt6833`), built in the cloud via GitHub Actions (`device/xiaomi/camellia` + source patches to `bootable/recovery`).

## Key Features

- **Full C++ Source Build (`twrp-12.1`)**:
  - Compiles `boot.img` (`BOARD_USES_RECOVERY_AS_BOOT := true`) cleanly from `minimal-manifest-twrp` (`twrp-12.1`) + `device/xiaomi/camellia` + `patches/bootable_recovery/*.patch` on GitHub Actions (`build-twrp-source`).
  - Sets `TW_MAIN_VERSION_STR` to `3.8.0` and `TW_DEVICE_VERSION` to `Ayanokoji` (`3.8.0-Ayanokoji`) and silences noisy boot/super probe `Display_Error` spam directly in `partitionmanager.cpp` / `twrp-functions.cpp`.
- **Flash Partial Partitions (`Advanced -> Flash Partial Partitions`)**:
  - Supports `payload.bin`, `.zip` (OTA with `payload.bin` or image archives), `.tgz` / `.tar`, and raw `.img`.
  - Indexes archive entries / `CrAU` v2 manifest first without unpacking all `.img` files upfront, then extracts and flashes only the selected partition using compiled AArch64 `payload_tool` (`REPLACE`, `REPLACE_BZ`, `REPLACE_XZ` LZMA2, `ZERO`, SHA-256 verification).
- **Partition Doctor & Smart Mount (`Advanced -> Partition Doctor & Smart Mount`)**:
  - Boot-time `partdoc_boot` and interactive diagnostics/repair for `super` dynamic partitions (`system`, `system_ext`, `vendor`, `product`) across A/B slots via `dmctl` + `partdoc`.
- **Dynamic Partitions Manager (`lpmeta`) & Hardware/FBE Fixes**:
  - Inspect/resize `super` layout (`lpmeta`), 48-partition `twrp.flags` coverage, block-level FBE `Format Data` (`dmremove` + `format-data.sh`), `Disable verification` checkbox on `/vbmeta*` + slot toggle, Novatek touchscreen wake helper, Beanpod TEE / Gatekeeper / Keymaster 4.1 FBE blobs, and Google USB VID:PID (`18d1:4ee1/4ee2`).

## Repository Layout

```text
.
├── .github/workflows/build.yml        # Toolkit CI + full TWRP 12.1 cloud build (mka bootimage)
├── device/xiaomi/camellia/            # Complete TWRP device tree, HALs, props, blobs & tools/
│   ├── BoardConfig.mk
│   ├── BoardConfigTWRP.mk
│   ├── device.mk / twrp_camellia.mk / system.prop
│   ├── bootctrl/ / libmtk_bsg/ / mtk_plpath_utils/
│   ├── prebuilt/                      # kernel, camellia.dtb, dtbo.img
│   ├── recovery/root/                 # init.*.rc, Beanpod TEE blobs, twrp.flags, recovery scripts
│   └── tools/                         # dmctl.c, dmremove.c, payload_tool.c + Android.bp
├── patches/bootable_recovery/         # Clean git diffs applied over TeamWin android-12.1
│   ├── 0001-version-and-probe-cleanups.patch
│   └── 0002-theme-ui-and-partial-flash.patch
├── Makefile                           # Local static AArch64 tool build & repack/verify helpers
└── work/                              # Local repack/verify utilities
```

## Cloud Source Build (GitHub Actions)

1. Push changes to `device/`, `patches/`, or `.github/workflows/build.yml` on `main` (or trigger **Build and Verify TWRP (Cloud Source + Toolkit)** manually via `workflow_dispatch`).
2. `build-twrp-source` syncs `minimal-manifest-twrp` `twrp-12.1`, copies `device/xiaomi/camellia`, applies `patches/bootable_recovery/*.patch`, runs `lunch twrp_camellia-eng && mka bootimage`, and uploads `twrp-camellia-source-boot-img` (`TWRP-3.8.0-Ayanokoji-camellia-boot.img`).
