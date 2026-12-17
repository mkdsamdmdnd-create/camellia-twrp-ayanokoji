#!/usr/bin/env python3
"""Repack twrp-camellia.img with the fixed ramdisk files.

Applies on top of the CI-built image:
  * restores first_stage_ramdisk/fstab.mt6833 and fstab.emmc (needed for
    first-stage mount when recovery-as-boot normal-boots Android)
  * system/bin/lpmeta           <- work/lpmeta (corruption fix)
  * system/bin/payload_tool     <- work/payload_tool (parallel + vbmeta patch)
  * system/bin/twrp-tools.sh    <- device/.../twrp-tools.sh
  * system/bin/update_engine_sideload = symlink to payload_tool (Install hook)
  * system/bin/update_engine_sideload.orig = stock updater (fallback target)
  * regenerates ramdisk-files.txt and ramdisk-files.sha256sum
  * rebuilds boot header v2 SHA-1 id and the AVB footer

Usage: repack_camellia.py <base.img> <out.img>
"""
import gzip, hashlib, importlib.util, os, struct, sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FSDIR = os.path.join(ROOT, "device/xiaomi/camellia/recovery/root/first_stage_ramdisk")
FLASH_FOLDER = os.path.join(HERE, "flash_folder")
RECOVERY_BIN = os.path.join(ROOT, "device/xiaomi/camellia/recovery/root/system/bin")
PREBUILT_7ZZ = os.path.join(ROOT, "device/xiaomi/camellia/prebuilt/7zz")
SEVENZ_LICENSE = os.path.join(ROOT, "device/xiaomi/camellia/prebuilt/7z-License.txt")

# ---- "Flash IMG from folder" theme patch (twres/portrait.xml) -------------
# The Advanced listbox gets one new entry.  The picker selects a folder; the
# confirm page runs the dry-run scan into the console, then shows the swipe
# slider.  Flashing only starts after the swipe.
FF_ADV_ANCHOR = (
    b'\t\t\t\t<listitem name="Flash Partial Partitions">\n'
    b'\t\t\t\t\t<actions>\n'
    b'\t\t\t\t\t\t<action function="set">tw_partial_src_full=</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_partial_src_file=</action>\n'
    b'\t\t\t\t\t\t<action function="page">partial_pick_src</action>\n'
    b'\t\t\t\t\t</actions>\n'
    b'\t\t\t\t</listitem>\n'
)
FF_ADV_ITEM = (
    b'\t\t\t\t<listitem name="Smart Flash (Folder / RAR / Script)">\n'
    b'\t\t\t\t\t<actions>\n'
    b'\t\t\t\t\t\t<action function="set">tw_ff_pick_full=</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_ff_pick_name=</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_ff_scan_started=0</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_ff_scanned=0</action>\n'
    b'\t\t\t\t\t\t<action function="page">flash_folder_pick</action>\n'
    b'\t\t\t\t\t</actions>\n'
    b'\t\t\t\t</listitem>\n'
)
FF_PAGES = (
    b'\t\t<page name="flash_folder_pick">\n'
    b'\t\t\t<template name="page"/>\n'
    b'\n'
    b'\t\t\t<text style="text_l">\n'
    b'\t\t\t\t<placement x="%col1_x_header%" y="%row3_header_y%"/>\n'
    b'\t\t\t\t<text>Smart Flash (Folder / RAR / Script)</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<text style="text_m">\n'
    b'\t\t\t\t<placement x="%col1_x_header%" y="%row4_header_y%"/>\n'
    b'\t\t\t\t<text>Select any .img inside the target folder, or a .rar / .7z / .sh / .bat (%tw_storage_display_name%)</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<template name="sort_options"/>\n'
    b'\n'
    b'\t\t\t<fileselector>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row3_y%" w="%content_width%" h="%fileselector_install_height%"/>\n'
    b'\t\t\t\t<text>%tw_zip_location%</text>\n'
    b'\t\t\t\t<filter extn=".img;.rar;.7z;.sh;.bat;.IMG;.RAR;.7Z;.SH;.BAT" folders="1" files="1"/>\n'
    b'\t\t\t\t<path name="tw_zip_location" default="/sdcard"/>\n'
    b'\t\t\t\t<data name="tw_ff_pick_full"/>\n'
    b'\t\t\t\t<selection name="tw_ff_pick_name"/>\n'
    b'\t\t\t</fileselector>\n'
    b'\n'
    b'\t\t\t<button style="main_button_half_height">\n'
    b'\t\t\t\t<placement x="%indent%" y="%row21a_y%"/>\n'
    b'\t\t\t\t<text>{@select_storage_btn=Select Storage}</text>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_back=flash_folder_pick</action>\n'
    b'\t\t\t\t\t<action function="overlay">select_storage</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</button>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<conditions>\n'
    b'\t\t\t\t\t<condition var1="tw_ff_pick_full" op="modified"/>\n'
    b'\t\t\t\t</conditions>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scanned=0</action>\n'
    b'\t\t\t\t\t<action function="page">flash_folder_confirm</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<touch key="home"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_pick_full=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_pick_name=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scanned=0</action>\n'
    b'\t\t\t\t\t<action function="page">main</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<touch key="back"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_pick_full=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_pick_name=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scanned=0</action>\n'
    b'\t\t\t\t\t<action function="page">advanced</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\t\t</page>\n'
    b'\n'
    b'\t\t<page name="flash_folder_confirm">\n'
    b'\t\t\t<template name="page"/>\n'
    b'\n'
    b'\t\t\t<text style="text_l">\n'
    b'\t\t\t\t<placement x="%col1_x_header%" y="%row3_header_y%"/>\n'
    b'\t\t\t\t<text>Smart Flash (Folder / RAR / Script)</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<text style="text_m">\n'
    b'\t\t\t\t<placement x="%col1_x_header%" y="%row4_header_y%"/>\n'
    b'\t\t\t\t<text>%tw_ff_pick_full%</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<template name="console"/>\n'
    b'\t\t\t<template name="progress_bar"/>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<condition var1="tw_ff_scan_started" var2="0"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scan_started=1</action>\n'
    b'\t\t\t\t\t<action function="cmd">/system/bin/fb_script_runner.sh plan "%tw_ff_pick_full%"</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scanned=1</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<slider>\n'
    b'\t\t\t\t<condition var1="tw_ff_scanned" var2="1"/>\n'
    b'\t\t\t\t<text>Swipe to Execute Smart Flash</text>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_back=flash_folder_pick</action>\n'
    b'\t\t\t\t\t<action function="set">tw_action=cmd</action>\n'
    b'\t\t\t\t\t<action function="set">tw_action_param=/system/bin/fb_script_runner.sh exec "%tw_ff_pick_full%"</action>\n'
    b'\t\t\t\t\t<action function="set">tw_has_action2=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_action_text1=Executing Smart Flash...</action>\n'
    b'\t\t\t\t\t<action function="set">tw_action_text2=RAR / 7z / fastboot script / 8-worker batch</action>\n'
    b'\t\t\t\t\t<action function="set">tw_complete_text1=Smart Flash Complete</action>\n'
    b'\t\t\t\t\t<action function="page">action_page</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</slider>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<touch key="home"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_pick_full=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_pick_name=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scanned=0</action>\n'
    b'\t\t\t\t\t<action function="page">main</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<touch key="back"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_pick_full=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_pick_name=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_ff_scanned=0</action>\n'
    b'\t\t\t\t\t<action function="page">flash_folder_pick</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\t\t</page>\n'
)
GSI_ADV_ITEM = (
    b'\t\t\t\t<listitem name="One-Tap GSI Flash">\n'
    b'\t\t\t\t\t<actions>\n'
    b'\t\t\t\t\t\t<action function="set">tw_gsi_pick_full=</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_gsi_pick_name=</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_gsi_probe_done=0</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_gsi_probe_err=0</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_gsi_plan_started=0</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t\t\t<action function="set">tw_gsi_storage_pending=0</action>\n'
    b'\t\t\t\t\t\t<action function="page">flash_gsi_pick</action>\n'
    b'\t\t\t\t\t</actions>\n'
    b'\t\t\t\t</listitem>\n'
)
GSI_PAGES = (
    b'\t\t<page name="flash_gsi_pick">\n'
    b'\t\t\t<template name="page"/>\n'
    b'\n'
    b'\t\t\t<text style="text_l">\n'
    b'\t\t\t\t<placement x="%col1_x_header%" y="%row3_header_y%"/>\n'
    b'\t\t\t\t<text>One-Tap GSI Flash</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<text style="text_m">\n'
    b'\t\t\t\t<placement x="%col1_x_header%" y="%row4_header_y%"/>\n'
    b'\t\t\t\t<text>Select GSI image (.img / .img.xz / .img.gz / .7z) [%tw_gsi_pick_path%]</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<template name="sort_options"/>\n'
    b'\n'
    b'\t\t\t<fileselector>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row3_y%" w="%content_width%" h="%fileselector_install_height%"/>\n'
    b'\t\t\t\t<text>%tw_gsi_pick_path%</text>\n'
    b'\t\t\t\t<filter extn=".img;.xz;.gz;.7z;.IMG;.XZ;.GZ;.7Z" folders="1" files="1"/>\n'
    b'\t\t\t\t<path name="tw_gsi_pick_path" default="/sdcard"/>\n'
    b'\t\t\t\t<data name="tw_gsi_pick_full"/>\n'
    b'\t\t\t\t<selection name="tw_gsi_pick_name"/>\n'
    b'\t\t\t</fileselector>\n'
    b'\n'
    b'\t\t\t<text style="text_m_fail">\n'
    b'\t\t\t\t<condition var1="tw_gsi_probe_err" var2="1"/>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row20_y%"/>\n'
    b'\t\t\t\t<text>Invalid GSI: requires &gt;=512 MiB raw ext4 / sparse system image</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<button style="main_button_half_height">\n'
    b'\t\t\t\t<placement x="%indent%" y="%row21a_y%"/>\n'
    b'\t\t\t\t<text>{@select_storage_btn=Select Storage}</text>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_storage_pending=1</action>\n'
    b'\t\t\t\t\t<action function="set">tw_back=flash_gsi_pick</action>\n'
    b'\t\t\t\t\t<action function="overlay">select_storage</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</button>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<conditions>\n'
    b'\t\t\t\t\t<condition var1="tw_gsi_storage_pending" var2="1"/>\n'
    b'\t\t\t\t</conditions>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_pick_path=%tw_storage_path%</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_storage_pending=0</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<conditions>\n'
    b'\t\t\t\t\t<condition var1="tw_gsi_pick_full" op="modified"/>\n'
    b'\t\t\t\t</conditions>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_plan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_err=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_done=0</action>\n'
    b'\t\t\t\t\t<action function="cmd">/system/bin/gsi_flash.sh probe "%tw_gsi_pick_full%"</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_done=1</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<conditions>\n'
    b'\t\t\t\t\t<condition var1="tw_gsi_probe_done" var2="1"/>\n'
    b'\t\t\t\t\t<condition var1="tw_operation_status" var2="0"/>\n'
    b'\t\t\t\t</conditions>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_done=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_err=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_target_slot=%tw_active_slot%</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_disable_avb=1</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_format_data=1</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_autoreboot=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_plan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t\t<action function="page">flash_gsi_confirm</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<conditions>\n'
    b'\t\t\t\t\t<condition var1="tw_gsi_probe_done" var2="1"/>\n'
    b'\t\t\t\t\t<condition var1="tw_operation_status" op="!=" var2="0"/>\n'
    b'\t\t\t\t</conditions>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_done=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_err=1</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<touch key="home"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_pick_full=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_pick_name=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_done=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_err=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_plan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_storage_pending=0</action>\n'
    b'\t\t\t\t\t<action function="page">main</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<touch key="back"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_pick_full=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_pick_name=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_done=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_err=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_plan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_storage_pending=0</action>\n'
    b'\t\t\t\t\t<action function="page">advanced</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\t\t</page>\n'
    b'\n'
    b'\t\t<page name="flash_gsi_confirm">\n'
    b'\t\t\t<template name="page"/>\n'
    b'\n'
    b'\t\t\t<text style="text_l">\n'
    b'\t\t\t\t<placement x="%col1_x_header%" y="%row3_header_y%"/>\n'
    b'\t\t\t\t<text>One-Tap GSI Flash</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<text style="text_m">\n'
    b'\t\t\t\t<placement x="%col1_x_header%" y="%row4_header_y%"/>\n'
    b'\t\t\t\t<text>%tw_gsi_pick_full%</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<console>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row2_y%" w="%content_width%" h="512"/>\n'
    b'\t\t\t</console>\n'
    b'\n'
    b'\t\t\t<button style="main_button_half_height_full_width">\n'
    b'\t\t\t\t<conditions>\n'
    b'\t\t\t\t\t<condition var1="tw_gsi_target_slot" op="!=" var2="B"/>\n'
    b'\t\t\t\t</conditions>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row11_y%"/>\n'
    b'\t\t\t\t<text>Target Slot: A (reuses vendor_a)  [Tap for Slot B]</text>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_target_slot=B</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_plan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</button>\n'
    b'\n'
    b'\t\t\t<button style="main_button_half_height_full_width">\n'
    b'\t\t\t\t<conditions>\n'
    b'\t\t\t\t\t<condition var1="tw_gsi_target_slot" var2="B"/>\n'
    b'\t\t\t\t</conditions>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row11_y%"/>\n'
    b'\t\t\t\t<text>Target Slot: B (reuses vendor_b)  [Tap for Slot A]</text>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_target_slot=A</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_plan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</button>\n'
    b'\n'
    b'\t\t\t<checkbox>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row13a_y%"/>\n'
    b'\t\t\t\t<text>Disable AVB (vbmeta flags=3)</text>\n'
    b'\t\t\t\t<data variable="tw_gsi_disable_avb"/>\n'
    b'\t\t\t</checkbox>\n'
    b'\n'
    b'\t\t\t<checkbox>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row15a_y%"/>\n'
    b'\t\t\t\t<text>Format Data (F2FS) + Erase Metadata</text>\n'
    b'\t\t\t\t<data variable="tw_gsi_format_data"/>\n'
    b'\t\t\t</checkbox>\n'
    b'\n'
    b'\t\t\t<text style="text_m_accent">\n'
    b'\t\t\t\t<placement x="%indent%" y="%row17a_y%"/>\n'
    b'\t\t\t\t<text>Flashes GSI first; wipes Data &amp; Metadata strictly last</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<checkbox>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row19a_y%"/>\n'
    b'\t\t\t\t<text>Auto-reboot to System after flash</text>\n'
    b'\t\t\t\t<data variable="tw_gsi_autoreboot"/>\n'
    b'\t\t\t</checkbox>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<condition var1="tw_gsi_plan_started" var2="0"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_plan_started=1</action>\n'
    b'\t\t\t\t\t<action function="cmd">/system/bin/gsi_flash.sh plan "%tw_gsi_pick_full%" "%tw_gsi_target_slot%"</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=1</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<text style="text_m_fail">\n'
    b'\t\t\t\t<conditions>\n'
    b'\t\t\t\t\t<condition var1="tw_gsi_planned" var2="1"/>\n'
    b'\t\t\t\t\t<condition var1="tw_operation_status" op="!=" var2="0"/>\n'
    b'\t\t\t\t</conditions>\n'
    b'\t\t\t\t<placement x="%indent%" y="%row21a_y%"/>\n'
    b'\t\t\t\t<text>Preflight failed - check log above (flash blocked)</text>\n'
    b'\t\t\t</text>\n'
    b'\n'
    b'\t\t\t<slider>\n'
    b'\t\t\t\t<conditions>\n'
    b'\t\t\t\t\t<condition var1="tw_gsi_planned" var2="1"/>\n'
    b'\t\t\t\t\t<condition var1="tw_operation_status" var2="0"/>\n'
    b'\t\t\t\t</conditions>\n'
    b'\t\t\t\t<text>Swipe to Flash GSI to Slot %tw_gsi_target_slot%</text>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_back=flash_gsi_pick</action>\n'
    b'\t\t\t\t\t<action function="set">tw_action=cmd</action>\n'
    b'\t\t\t\t\t<action function="set">tw_action_param=/system/bin/gsi_flash.sh flash "%tw_gsi_pick_full%" "%tw_gsi_target_slot%" "%tw_gsi_disable_avb%" "%tw_gsi_format_data%" "%tw_gsi_autoreboot%"</action>\n'
    b'\t\t\t\t\t<action function="set">tw_has_action2=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_action_text1=Flashing GSI to Slot %tw_gsi_target_slot%...</action>\n'
    b'\t\t\t\t\t<action function="set">tw_action_text2=Resizing super (no fastbootd), flashing &amp; configuring</action>\n'
    b'\t\t\t\t\t<action function="set">tw_complete_text1=GSI Flash Complete</action>\n'
    b'\t\t\t\t\t<action function="page">action_page</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</slider>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<touch key="home"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_pick_full=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_pick_name=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_done=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_err=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_plan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_storage_pending=0</action>\n'
    b'\t\t\t\t\t<action function="page">main</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\n'
    b'\t\t\t<action>\n'
    b'\t\t\t\t<touch key="back"/>\n'
    b'\t\t\t\t<actions>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_pick_full=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_pick_name=</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_done=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_probe_err=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_plan_started=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_planned=0</action>\n'
    b'\t\t\t\t\t<action function="set">tw_gsi_storage_pending=0</action>\n'
    b'\t\t\t\t\t<action function="page">flash_gsi_pick</action>\n'
    b'\t\t\t\t</actions>\n'
    b'\t\t\t</action>\n'
    b'\t\t</page>\n'
)


def patch_portrait(blob):
    if b'name=' + bytes([34]) + b'Smart Flash (Folder / RAR / Script)' + bytes([34]) not in blob:
        if FF_ADV_ANCHOR not in blob:
            sys.exit('portrait.xml: Advanced anchor not found')
        blob = blob.replace(FF_ADV_ANCHOR, FF_ADV_ANCHOR + FF_ADV_ITEM, 1)
        if b'\t</pages>\n' not in blob:
            sys.exit('portrait.xml: </pages> anchor not found')
        blob = blob.replace(b'\t</pages>\n', FF_PAGES + b'\t</pages>\n', 1)
    if b'name=' + bytes([34]) + b'One-Tap GSI Flash' + bytes([34]) not in blob:
        if FF_ADV_ITEM not in blob:
            sys.exit('portrait.xml: Smart Flash listitem anchor not found')
        blob = blob.replace(FF_ADV_ITEM, FF_ADV_ITEM + GSI_ADV_ITEM, 1)
        if b'\t</pages>\n' not in blob:
            sys.exit('portrait.xml: </pages> anchor not found for GSI')
        blob = blob.replace(b'\t</pages>\n', GSI_PAGES + b'\t</pages>\n', 1)
    return blob


def load_rt():
    spec = importlib.util.spec_from_file_location("rt", os.path.join(HERE, "repack_twrp.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    rt = load_rt()
    base, outp = sys.argv[1], sys.argv[2]

    d = open(base, "rb").read()
    if d[:8] != b"ANDROID!":
        sys.exit("not an Android boot image")
    (ksize, kaddr, rsize, raddr, ssize, saddr, tags, page, hver, osver) = struct.unpack_from("<10I", d, 8)
    if hver != 2 or ssize != 0:
        sys.exit(f"unsupported boot image (hdr={hver} ssize={ssize})")
    rdtbo_sz = struct.unpack_from("<I", d, 1636)[0]
    dtb_sz = struct.unpack_from("<I", d, 1648)[0]
    kernel = d[page:page + ksize]
    roff = page + ((ksize + page - 1) // page) * page
    ramdisk_gz = d[roff:roff + rsize]
    dtb_start = roff + ((rsize + page - 1) // page) * page
    dtb = d[dtb_start:dtb_start + dtb_sz]
    avb_pos = d.find(b"AVB0", dtb_start + dtb_sz)
    if avb_pos < 0 or d[-64:-60] != b"AVBf":
        sys.exit("appended AVB block/footer missing")
    orig_vb_sz = struct.unpack_from(">Q", d, len(d) - 64 + 28)[0]
    orig_avb0 = d[avb_pos:avb_pos + orig_vb_sz]

    cpio = gzip.decompress(ramdisk_gz)
    entries, _ = rt.parse_cpio(cpio)
    content = {name: cpio[doff:doff + filesz] for name, start, doff, end, hdr, filesz in entries}
    linkmap = {name: rt.is_symlink(hdr) for name, start, doff, end, hdr, filesz in entries}

    # Stock updater kept as the fallback target for payload_tool.
    if "system/bin/update_engine_sideload.orig" in content:
        stock_ue = content["system/bin/update_engine_sideload.orig"]
    elif not linkmap.get("system/bin/update_engine_sideload", False) and len(content.get("system/bin/update_engine_sideload", b"")) > 1000000:
        stock_ue = content["system/bin/update_engine_sideload"]
    else:
        sys.exit("base image has no stock update_engine_sideload to preserve")

    repl = {
        "system/bin/lpmeta": open(os.path.join(RECOVERY_BIN, "lpmeta"), "rb").read(),
        "system/bin/payload_tool": open(os.path.join(HERE, "payload_tool"), "rb").read(),
        "system/bin/twrp-tools.sh": open(os.path.join(RECOVERY_BIN, "twrp-tools.sh"), "rb").read(),
    }
    for k in repl:
        if k not in content:
            sys.exit(f"missing entry in base: {k}")

    # Entries to add: (path, data, mode)
    added = [
        ("system/bin/update_engine_sideload.orig", stock_ue, 0o100755),
        ("system/bin/flash_folder", open(FLASH_FOLDER, "rb").read(), 0o100755),
        ("system/bin/fb_script_runner.sh", open(os.path.join(RECOVERY_BIN, "fb_script_runner.sh"), "rb").read(), 0o100755),
        ("system/bin/gsi_flash.sh", open(os.path.join(RECOVERY_BIN, "gsi_flash.sh"), "rb").read(), 0o100755),
        ("system/bin/fb_shim", open(os.path.join(RECOVERY_BIN, "fb_shim"), "rb").read(), 0o100755),
        ("system/bin/7zz", open(PREBUILT_7ZZ, "rb").read(), 0o100755),
        ("system/etc/7z-License.txt", open(SEVENZ_LICENSE, "rb").read(), 0o100644),
        ("first_stage_ramdisk/fstab.mt6833", open(os.path.join(FSDIR, "fstab.mt6833"), "rb").read(), 0o100644),
        ("first_stage_ramdisk/fstab.emmc", open(os.path.join(FSDIR, "fstab.emmc"), "rb").read(), 0o100644),
    ]
    # If the base already has an entry, treat it as a replacement instead.
    added_final = []
    for p, blob, mode in added:
        if p in content:
            repl[p] = blob
        else:
            added_final.append((p, blob, mode))

    for k, v in repl.items():
        content[k] = v
        linkmap[k] = False
    for k, v, mode in added_final:
        content[k] = v
        linkmap[k] = False

    # Theme: add "Flash IMG from folder" under Advanced and its two pages.
    if "twres/portrait.xml" not in content:
        sys.exit("base image has no twres/portrait.xml")
    content["twres/portrait.xml"] = patch_portrait(content["twres/portrait.xml"])
    repl["twres/portrait.xml"] = content["twres/portrait.xml"]

    # Make update_engine_sideload a symlink to payload_tool (no second copy).
    link_target = "payload_tool"
    content["system/bin/update_engine_sideload"] = link_target.encode()
    linkmap["system/bin/update_engine_sideload"] = True

    # ramdisk-files.txt: add the new files if not already listed
    files_list = content["ramdisk-files.txt"].decode("utf8", "replace").splitlines()
    for p, _, _ in added_final:
        if p not in files_list:
            files_list.append(p)
    # Make sure the first_stage files are listed too (even if replaced).
    for p in ("first_stage_ramdisk/fstab.mt6833", "first_stage_ramdisk/fstab.emmc"):
        if p not in files_list:
            files_list.append(p)
    content["ramdisk-files.txt"] = ("\n".join(files_list) + "\n").encode()

    def resolve(rel):
        seen = set(); cur = rel
        while cur in content and linkmap.get(cur, False):
            if cur in seen:
                break
            seen.add(cur)
            tgt = content[cur].decode("utf8", "replace").strip("\x00").strip()
            cur = tgt.lstrip("/") if tgt.startswith("/") else os.path.normpath(os.path.join(os.path.dirname(cur), tgt))
        return cur

    # ramdisk-files.sha256sum: recompute from current content, add missing entries
    new_sha_lines = []
    listed = set()
    for line in content["ramdisk-files.sha256sum"].decode("utf8", "replace").splitlines():
        parts = line.split()
        if len(parts) != 2:
            new_sha_lines.append(line); continue
        _, p = parts
        rel = p[2:] if p.startswith("./") else p
        cur = resolve(rel)
        if cur in content:
            h = hashlib.sha256(content[cur]).hexdigest()
            new_sha_lines.append(f"{h}  ./{rel}")
        else:
            new_sha_lines.append(line)
        listed.add(rel)
    for p in [x[0] for x in added_final] + ["first_stage_ramdisk/fstab.mt6833", "first_stage_ramdisk/fstab.emmc"]:
        if p in content and p not in listed:
            new_sha_lines.append(f"{hashlib.sha256(content[p]).hexdigest()}  ./{p}")
            listed.add(p)
    content["ramdisk-files.sha256sum"] = ("\n".join(new_sha_lines) + "\n").encode()

    # Render cpio
    out = bytearray()
    ino_next = 900000
    added_done = False
    for name, start, doff, end, hdr, filesz in entries:
        if name == "TRAILER!!!":
            if not added_done:
                for p, blob, mode in added_final:
                    ino_next += 1
                    out += rt.newc_entry(p, blob, mode, ino=ino_next)
                added_done = True
            out += cpio[start:end]
            continue
        if name == "system/bin/update_engine_sideload":
            out += rt.newc_entry(name, link_target.encode(), 0o120777, ino=ino_next)
            ino_next += 1
            continue
        if name in repl or name in ("ramdisk-files.txt", "ramdisk-files.sha256sum"):
            out += rt.render(name, hdr, content[name])
            continue
        out += cpio[start:end]

    new_gz = gzip.compress(bytes(out), 9)
    hdr = bytearray(d[:page])
    struct.pack_into("<I", hdr, 16, len(new_gz))
    h = hashlib.sha1()
    h.update(kernel + struct.pack("<I", ksize))
    h.update(new_gz + struct.pack("<I", len(new_gz)))
    h.update(b"" + struct.pack("<I", ssize))
    h.update(b"" + struct.pack("<I", rdtbo_sz))
    h.update(dtb + struct.pack("<I", dtb_sz))
    hdr[576:596] = h.digest()
    hdr[596:608] = b"\0" * 12

    def pad(b, size):
        return b + b"\0" * ((-len(b)) % size)

    img_core = bytes(hdr) + pad(kernel, page) + pad(new_gz, page) + pad(dtb, page)
    vb_off, avb0, avb_footer = rt.build_avb_metadata(orig_avb0, img_core)
    if vb_off + len(avb0) > len(d) - 64:
        sys.exit(f"image+AVB {vb_off+len(avb0)} exceeds {len(d)}")
    img = bytearray(len(d))
    img[:len(img_core)] = img_core
    img[vb_off:vb_off + len(avb0)] = avb0
    img[-64:] = avb_footer
    img = bytes(img)
    open(outp, "wb").write(img)
    print(f"ramdisk {rsize} -> {len(new_gz)} gz, cpio {len(cpio)} -> {len(out)}, orig_sz={len(img_core)}")
    print(f"wrote {outp} ({len(img)} bytes) md5 {hashlib.md5(img).hexdigest()}")


if __name__ == "__main__":
    main()
