#!/usr/bin/env python3
"""Repack TWRP.img with extra ramdisk changes.

Modes:
  (default)  patch /system/etc/twrp.flags only -> TWRP-parts.img
  --lpfix    also add /system/bin/lpfix.sh + a service block in
             /init.recovery.service.rc -> TWRP-lpfix.img

Flag patch (backup / install-image lists):
  * VBmeta, VBMeta System, VBMeta Vendor  -> backup=1 as well as flashimg=1
  * DTBO                                  -> slotselect (device only has dtbo_a/dtbo_b)
  * Bootloader (lk)                       -> backup=1;flashimg=1;slotselect

Also fixes "Flash current TWRP":
  * injecttwrp binary is missing in the stock build; add our reimplementation
    (uses magiskboot, present in the ramdisk).
  * ramdisk-files.sha256sum is stale (7 files mismatch) and would make TWRP
    refuse with "ramdisk files have been modified"; regenerate it from the
    actual ramdisk contents, and add the new files to ramdisk-files.txt so
    they survive a self-flash.

Install Image gets a vbmeta helper: on the flashimage_confirm page a "Disable
verification" checkbox appears when the selected target is /vbmeta,
/vbmeta_system or /vbmeta_vendor.  Ticking it swaps the confirm slider for one
that runs /system/bin/vbmeta-flash.sh, which sets the AVB
HASHTREE_DISABLED/VERIFICATION_DISABLED flags in the image (recomputing the
header hash) and writes it, i.e. what
`fastboot --disable-verity --disable-verification flash vbmeta` does.

Everything else in the ramdisk is copied byte-for-byte; kernel, cmdline and
dtb are unchanged, the header v2 SHA-1 id is recomputed, and the AVB2 hash
footer is regenerated with updated image size, SHA-256 digest and offset.
"""
import gzip
import hashlib
import os
import stat
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "TWRP.img")
SCRIPT = os.path.join(HERE, "lpfix.sh")
INJECT = os.path.join(HERE, "injecttwrp")
LPMETA = os.path.join(HERE, "lpmeta")
VBMETA_SH = os.path.join(HERE, "vbmeta-flash.sh")
TOUCH_SH = os.path.join(HERE, "nvt-touch-resume.sh")
FORMAT_SH = os.path.join(HERE, "format-data.sh")
TOOLS_SH = os.path.join(HERE, "twrp-tools.sh")
PARTDOC_SH = os.path.join(HERE, "partdoc.sh")
DMREMOVE = os.path.join(HERE, "dmremove")
DMCTL = os.path.join(HERE, "dmctl")
PARTIAL_SH = os.path.join(HERE, "partial-flash.sh")
PAYLOAD_TOOL = os.path.join(HERE, "payload_tool")
# Magisk's official release is itself a flashable zip.  The Root entry just hands
# it to TWRP's own installer (`twrp install`), so the image only has to carry the
# file - no patching code of our own.
MAGISK_ZIP = os.path.join(HERE, "magisk", "magisk.zip")
RC_APPEND = (
    b"service lpfixd /system/bin/bash /system/bin/lpfix.sh\n"
    b"    class default\n"
    b"    user root\n"
    b"    group root system\n"
    b"    oneshot\n"
    b"    seclabel u:r:recovery:s0\n"
    b"\n"
    b"# Novatek touchscreen: TWRP blanks the panel but never resumes the driver,\n"
    b"# so the IC stays in gesture mode and touch appears dead after a reboot.\n"
    b"service nvt_touch /system/bin/sh /system/bin/nvt-touch-resume.sh\n"
    b"    class default\n"
    b"    user root\n"
    b"    group root system\n"
    b"    oneshot\n"
    b"    seclabel u:r:recovery:s0\n"
    b"\n"
    b"# Bridge broken/overwritten active super DM targets to intact other-slot extents.\n"
    b"service partdoc_boot /system/bin/bash /system/bin/partdoc boot-sync\n"
    b"    class default\n"
    b"    user root\n"
    b"    group root system\n"
    b"    oneshot\n"
    b"    seclabel u:r:recovery:s0\n"
)

FLAGS_VBMETA_ANCHOR = b"# VBMeta\n"
FLAGS_ANCHOR = b"\n# External Storage\n"

FULL_PARTITIONS_BLOCK = (
    b"# VBMeta\n"
    b'/vbmeta\t\t\temmc\t\t/dev/block/by-name/vbmeta\t\t\t\tflags=display="VBMeta";backup=1;flashimg=1;slotselect\n'
    b'/vbmeta_system\t\temmc\t\t/dev/block/by-name/vbmeta_system\t\t\tflags=display="VBMeta System";backup=1;flashimg=1;slotselect\n'
    b'/vbmeta_vendor\t\temmc\t\t/dev/block/by-name/vbmeta_vendor\t\t\tflags=display="VBMeta Vendor";backup=1;flashimg=1;slotselect\n'
    b"\n# Boot / DTBO\n"
    b'/vendor_boot\t\temmc\t\t/dev/block/by-name/vendor_boot\t\t\t\tflags=display="Vendor Boot";backup=1;flashimg=1;slotselect\n'
    b'/dtbo\t\t\temmc\t\t/dev/block/by-name/dtbo\t\t\t\t\tflags=display="DTBO";backup=1;flashimg=1;slotselect\n'
    b"\n# Dynamic partitions inside super (raw images: backup / restore / install)\n"
    b'/system_image\t\temmc\t\t/dev/block/mapper/system\t\t\tflags=display="System Image";backup=1;flashimg=1;slotselect\n'
    b'/system_ext_image\temmc\t\t/dev/block/mapper/system_ext\t\t\tflags=display="System_EXT Image";backup=1;flashimg=1;slotselect\n'
    b'/vendor_image\t\temmc\t\t/dev/block/mapper/vendor\t\t\tflags=display="Vendor Image";backup=1;flashimg=1;slotselect\n'
    b'/product_image\t\temmc\t\t/dev/block/mapper/product\t\t\tflags=display="Product Image";backup=1;flashimg=1;slotselect\n'
    b"\n# Persistent / NVRAM / Vendor Data\n"
    b'/protect_f\t\text4\t\t/dev/block/by-name/protect1\t\t\t\tflags=display="Protect_f";backup=1\n'
    b'/protect_f_image\temmc\t\t/dev/block/by-name/protect1\t\t\t\tflags=display="Protect_f Image";backup=1;flashimg=1\n'
    b'/protect_s\t\text4\t\t/dev/block/by-name/protect2\t\t\t\tflags=display="Protect_s";backup=1\n'
    b'/protect_s_image\temmc\t\t/dev/block/by-name/protect2\t\t\t\tflags=display="Protect_s Image";backup=1;flashimg=1\n'
    b'/nvdata\t\t\text4\t\t/dev/block/by-name/nvdata\t\t\t\tflags=display="Nvdata";backup=1\n'
    b'/nvdata_image\t\temmc\t\t/dev/block/by-name/nvdata\t\t\t\tflags=display="Nvdata Image";backup=1;flashimg=1\n'
    b'/nvcfg\t\t\text4\t\t/dev/block/by-name/nvcfg\t\t\t\tflags=display="Nvcfg";backup=1\n'
    b'/nvcfg_image\t\temmc\t\t/dev/block/by-name/nvcfg\t\t\t\tflags=display="Nvcfg Image";backup=1;flashimg=1\n'
    b'/persist\t\text4\t\t/dev/block/by-name/persist\t\t\t\tflags=display="Persist";backup=1\n'
    b'/persist_image\t\temmc\t\t/dev/block/by-name/persist\t\t\t\tflags=display="Persist Image";backup=1;flashimg=1\n'
    b'/persistbak\t\temmc\t\t/dev/block/by-name/persistbak\t\t\t\tflags=display="PersistBak";backup=1;flashimg=1\n'
    b'/metadata_image\t\temmc\t\t/dev/block/by-name/metadata\t\t\t\tflags=display="Metadata Image";backup=1;flashimg=1\n'
    b'/nvram\t\t\temmc\t\t/dev/block/by-name/nvram\t\t\t\tflags=display="NVRAM";backup=1;flashimg=1\n'
    b'/proinfo\t\temmc\t\t/dev/block/by-name/proinfo\t\t\t\tflags=display="Proinfo";backup=1;flashimg=1\n'
    b'/frp\t\t\temmc\t\t/dev/block/by-name/frp\t\t\t\t\tflags=display="FRP";backup=1;flashimg=1\n'
    b'/expdb\t\t\temmc\t\t/dev/block/by-name/expdb\t\t\t\tflags=display="Expdb";backup=1;flashimg=1\n'
    b'/seccfg\t\t\temmc\t\t/dev/block/by-name/seccfg\t\t\t\tflags=display="Seccfg";backup=1;flashimg=1\n'
    b'/sec1\t\t\temmc\t\t/dev/block/by-name/sec1\t\t\t\tflags=display="Sec1";backup=1;flashimg=1\n'
    b'/devinfo\t\temmc\t\t/dev/block/by-name/devinfo\t\t\t\tflags=display="Devinfo";backup=1;flashimg=1\n'
    b'/gsort\t\t\temmc\t\t/dev/block/by-name/gsort\t\t\t\tflags=display="Gsort";backup=1;flashimg=1\n'
    b'/ffu\t\t\temmc\t\t/dev/block/by-name/ffu\t\t\t\t\tflags=display="FFU";backup=1;flashimg=1\n'
    b'/countrycode\t\temmc\t\t/dev/block/by-name/countrycode\t\t\t\tflags=display="CountryCode";backup=1;flashimg=1\n'
    b'/flashinfo\t\temmc\t\t/dev/block/by-name/flashinfo\t\t\t\tflags=display="Flashinfo";backup=1;flashimg=1\n'
    b"\n# Misc / Splash / OEM\n"
    b'/misc\t\t\temmc\t\t/dev/block/by-name/misc\t\t\t\tflags=display="Misc";backup=1;flashimg=1\n'
    b'/para\t\t\temmc\t\t/dev/block/by-name/para\t\t\t\tflags=display="Para";backup=1;flashimg=1\n'
    b'/boot_para\t\temmc\t\t/dev/block/by-name/boot_para\t\t\t\tflags=display="Boot Para";backup=1;flashimg=1\n'
    b'/logo\t\t\temmc\t\t/dev/block/by-name/logo\t\t\t\tflags=display="Logo";backup=1;flashimg=1\n'
    b'/cust\t\t\temmc\t\t/dev/block/by-name/cust\t\t\t\tflags=display="Cust";backup=1;flashimg=1\n'
    b'/rescue\t\t\temmc\t\t/dev/block/by-name/rescue\t\t\t\tflags=display="Rescue";backup=1;flashimg=1\n'
    b"\n# Firmware / Modem (A/B slotselect where partitioned as *_a/*_b)\n"
    b'/bootloader\t\temmc\t\t/dev/block/by-name/lk\t\t\t\t\tflags=display="Bootloader";backup=1;flashimg=1;slotselect\n'
    b'/preloader\t\temmc\t\t/dev/block/by-name/preloader_ufs\t\t\tflags=display="Preloader";backup=1;flashimg=1;slotselect\n'
    b'/md1img\t\t\temmc\t\t/dev/block/by-name/md1img\t\t\t\tflags=display="Modem (md1img)";backup=1;flashimg=1;slotselect\n'
    b'/tee\t\t\temmc\t\t/dev/block/by-name/tee\t\t\t\t\tflags=display="TEE";backup=1;flashimg=1;slotselect\n'
    b'/scp\t\t\temmc\t\t/dev/block/by-name/scp\t\t\t\t\tflags=display="SCP";backup=1;flashimg=1;slotselect\n'
    b'/sspm\t\t\temmc\t\t/dev/block/by-name/sspm\t\t\t\tflags=display="SSPM";backup=1;flashimg=1;slotselect\n'
    b'/dpm\t\t\temmc\t\t/dev/block/by-name/dpm\t\t\t\t\tflags=display="DPM";backup=1;flashimg=1;slotselect\n'
    b'/mcupm\t\t\temmc\t\t/dev/block/by-name/mcupm\t\t\t\tflags=display="MCUPM";backup=1;flashimg=1;slotselect\n'
    b'/gz\t\t\temmc\t\t/dev/block/by-name/gz\t\t\t\t\tflags=display="GZ";backup=1;flashimg=1;slotselect\n'
    b'/spmfw\t\t\temmc\t\t/dev/block/by-name/spmfw\t\t\t\tflags=display="SPMFW";backup=1;flashimg=1;slotselect\n'
    b'/pi_img\t\t\temmc\t\t/dev/block/by-name/pi_img\t\t\t\tflags=display="PI Image";backup=1;flashimg=1;slotselect\n'
    b'/efuse\t\t\temmc\t\t/dev/block/by-name/efuse\t\t\t\tflags=display="Efuse";backup=1;flashimg=1\n'
    b'/otp\t\t\temmc\t\t/dev/block/by-name/otp\t\t\t\t\tflags=display="OTP";backup=1;flashimg=1\n'
)

PORTRAIT = "twres/portrait.xml"

NEW_FILES = ("system/bin/lpfix.sh", "system/bin/injecttwrp", "system/bin/lpmeta",
             "system/bin/vbmeta-flash.sh", "system/bin/nvt-touch-resume.sh",
             "system/bin/format-data.sh", "system/bin/twrp-tools.sh",
             "system/bin/partdoc", "system/bin/dmremove", "system/bin/dmctl",
             "system/bin/partial-flash", "system/bin/payload_tool",
             "system/bin/magisk.zip")

EXTRA_BINS = (
    ("system/bin/lpfix.sh", SCRIPT, "sh"),
    ("system/bin/injecttwrp", INJECT, "sh"),
    ("system/bin/lpmeta", LPMETA, "sh"),
    ("system/bin/nvt-touch-resume.sh", TOUCH_SH, "sh"),
    ("system/bin/format-data.sh", FORMAT_SH, "sh"),
    ("system/bin/twrp-tools.sh", TOOLS_SH, "sh"),
    ("system/bin/partdoc", PARTDOC_SH, "sh"),
    ("system/bin/dmremove", DMREMOVE, "elf"),
    ("system/bin/dmctl", DMCTL, "elf"),
    ("system/bin/partial-flash", PARTIAL_SH, "sh"),
    ("system/bin/payload_tool", PAYLOAD_TOOL, "elf"),
    ("system/bin/magisk.zip", MAGISK_ZIP, "zip"),
)

# ---- vbmeta "Disable verification" support (twres/portrait.xml) -------------
# The stock page has one partitionlist bound to tw_flash_partition.  The
# checkbox objects below bind to tw_vbmeta_disable and are only rendered when
# tw_flash_partition is one of the three vbmeta targets; GUICheckbox toggles
# the variable between 0 and 1.  The two confirm sliders then pick the normal
# TWRP flash path or the flag-patching script.
VB_TARGETS = ("vbmeta", "vbmeta_system", "vbmeta_vendor")

VB_PARTLIST_ANCHOR = (
    b"\t\t\t\t<data name=\"tw_flash_partition\"/>\n"
    b"\t\t\t\t<listtype name=\"flashimg\"/>\n"
    b"\t\t\t</partitionlist>\n"
)
VB_SLIDER_ANCHOR = (
    b"\t\t\t<slider>\n"
    b"\t\t\t\t<text>{@swipe_flash=Swipe to confirm Flash}</text>\n"
    b"\t\t\t\t<actions>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_back=flashimage_confirm</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action=flashimage</action>\n"
)
VB_SLIDER_END = b"\t\t\t\t<action function=\"flashimage\"/>\n\t\t\t</slider>\n"
VB_ENTRY_ANCHOR = (
    b"\t\t\t\t\t<action function=\"set\">tw_is_slot_part=0</action>\n"
    b"\t\t\t\t\t<action function=\"page\">flashimage_confirm</action>\n"
)

# ---- touchscreen fix (twres/portrait.xml) ----------------------------------
# TWRP blanks the panel when its screen timeout expires and never unblanks it,
# so the Novatek nt36672C keeps its gesture-mode state, nvt_ts_resume() is
# never called and the screen stops answering touch until the device is
# rebooted.  Disabling the timeout on every entry to the main page keeps the
# panel (and therefore the touch driver) alive.
SCREEN_TIMEOUT_ANCHOR = (
    b"\t\t<page name=\"main\">\n"
    b"\t\t\t<action>\n"
    b"\t\t\t\t<actions>\n"
)
SCREEN_TIMEOUT_PATCH = SCREEN_TIMEOUT_ANCHOR + (
    b"\t\t\t\t\t<action function=\"set\">tw_screen_timeout_secs=0</action>\n"
)

MAIN2_SUBTITLE_OLD = (
    b"\t\t\t<text style=\"text_m\">\n"
    b"\t\t\t\t<condition var1=\"tw_no_cpu_temp\" var2=\"0\"/>\n"
    b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
    b"\t\t\t\t<text>%tw_version%</text>\n"
    b"\t\t\t</text>\n"
)
MAIN2_SUBTITLE_NEW = (
    b"\t\t\t<text style=\"text_m\">\n"
    b"\t\t\t\t<conditions>\n"
    b"\t\t\t\t\t<condition var1=\"tw_no_cpu_temp\" var2=\"0\"/>\n"
    b"\t\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
    b"\t\t\t\t</conditions>\n"
    b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
    b"\t\t\t\t<text>%tw_version%  [Slot %tw_active_slot%]</text>\n"
    b"\t\t\t</text>\n\n"
    b"\t\t\t<text style=\"text_m\">\n"
    b"\t\t\t\t<conditions>\n"
    b"\t\t\t\t\t<condition var1=\"tw_no_cpu_temp\" var2=\"0\"/>\n"
    b"\t\t\t\t\t<condition var1=\"tw_has_boot_slots\" op=\"!=\" var2=\"1\"/>\n"
    b"\t\t\t\t</conditions>\n"
    b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
    b"\t\t\t\t<text>%tw_version%</text>\n"
    b"\t\t\t</text>\n"
)

ADV_LISTBOX_ANCHOR = (
    b"\t\t\t<listbox style=\"advanced_listbox\">\n"
    b"\t\t\t\t<placement x=\"%indent%\" y=\"%row13a_y%\" w=\"%content_width%\" h=\"%listbox_advanced_height%\"/>\n"
)
ADV_LISTBOX_ITEMS = (
    b"\t\t\t\t<listitem name=\"Root\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=advanced</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/twrp install /system/bin/magisk.zip</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text1=Flash Magisk?</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text2=Installs Magisk from the bundled zip</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text3=Do not power off while flashing.</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text4=</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Flashing Magisk...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text2=</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Magisk flashed - reboot to system</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_slider_text=Swipe to Root</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">confirm_action</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Flash Partial Partitions\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_partial_src_full=</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_partial_src_file=</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">partial_pick_src</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Partition Doctor &amp; Smart Mount\">\n"
    b"\t\t\t\t\t<action function=\"page\">partdoc_menu</action>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Dynamic Partitions (lpmeta)\">\n"
    b"\t\t\t\t\t<condition var1=\"tw_is_super\" op=\"=\" var2=\"1\"/>\n"
    b"\t\t\t\t\t<action function=\"page\">lpmeta_menu</action>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Backup Critical (IMEI/NVRAM/Persist)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=advanced</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/twrp-tools.sh backup-imei</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text1=Backup Critical Partitions?</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text2=NVRAM, NVData, Persist, Protect, Proinfo</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Backing up critical partitions...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Critical Backup Complete</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_slider_text=Swipe to Backup</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">confirm_action</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Export All Logs (Debug Bundle)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=advanced</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/twrp-tools.sh export-logs</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Exporting recovery &amp; debug logs...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Debug Logs Exported</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
)

REBOOT_SLOT_OLD = (
    b"\t\t\t<text style=\"text_m\">\n"
    b"\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
    b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row17_y%\" placement=\"5\"/>\n"
    b"\t\t\t\t<text>{@current_boot_slot=Current Slot: %tw_active_slot%}</text>\n"
    b"\t\t\t</text>\n\n"
    b"\t\t\t<button style=\"main_button\">\n"
    b"\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
    b"\t\t\t\t<placement x=\"%indent%\" y=\"%row19_y%\"/>\n"
    b"\t\t\t\t<text>{@boot_slot_a=Slot A}</text>\n"
    b"\t\t\t\t<actions>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_back=reboot</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action=setbootslot</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action_param=A</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action_text1={@changing_boot_slot=Changing Boot Slot}</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action_text2=</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_complete_text1={@changing_boot_slot_complete=Change Boot Slot Complete}</action>\n"
    b"\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t</actions>\n"
    b"\t\t\t</button>\n\n"
    b"\t\t\t<button style=\"main_button\">\n"
    b"\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
    b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row19_y%\"/>\n"
    b"\t\t\t\t<text>{@boot_slot_b=Slot B}</text>\n"
    b"\t\t\t\t<actions>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_back=reboot</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action=setbootslot</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action_param=B</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action_text1={@changing_boot_slot=Changing Boot Slot}</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action_text2=</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_complete_text1={@changing_boot_slot_complete=Change Boot Slot Complete}</action>\n"
    b"\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t</actions>\n"
    b"\t\t\t</button>\n"
)


def reboot_slot_new():
    out = (
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
        b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row15a_y%\" placement=\"5\"/>\n"
        b"\t\t\t\t<text>{@current_boot_slot=Current Slot: %tw_active_slot%}</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<checkbox>\n"
        b"\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row17a_y%\"/>\n"
        b"\t\t\t\t<text>Disable VBMeta on target slot</text>\n"
        b"\t\t\t\t<data variable=\"tw_slot_disable_vbmeta\"/>\n"
        b"\t\t\t</checkbox>\n\n"
    )
    for slot, x_var, label in (("A", "%indent%", "{@boot_slot_a=Slot A}"),
                               ("B", "%center_x%", "{@boot_slot_b=Slot B}")):
        sb = slot.encode()
        sl = slot.lower().encode()
        xb = x_var.encode()
        lb = label.encode()
        out += (
            b"\t\t\t<button style=\"main_button\">\n"
            b"\t\t\t\t<conditions>\n"
            b"\t\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
            b"\t\t\t\t\t<condition var1=\"tw_slot_disable_vbmeta\" op=\"!=\" var2=\"1\"/>\n"
            b"\t\t\t\t</conditions>\n"
            b"\t\t\t\t<placement x=\"" + xb + b"\" y=\"%row19_y%\"/>\n"
            b"\t\t\t\t<text>" + lb + b"</text>\n"
            b"\t\t\t\t<actions>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_back=reboot</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action=setbootslot</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action_param=" + sb + b"</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action_text1={@changing_boot_slot=Changing Boot Slot}</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action_text2=</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_complete_text1={@changing_boot_slot_complete=Change Boot Slot Complete}</action>\n"
            b"\t\t\t\t\t<action function=\"page\">action_page</action>\n"
            b"\t\t\t\t</actions>\n"
            b"\t\t\t</button>\n\n"
            b"\t\t\t<button style=\"main_button\">\n"
            b"\t\t\t\t<conditions>\n"
            b"\t\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
            b"\t\t\t\t\t<condition var1=\"tw_slot_disable_vbmeta\" var2=\"1\"/>\n"
            b"\t\t\t\t</conditions>\n"
            b"\t\t\t\t<placement x=\"" + xb + b"\" y=\"%row19_y%\"/>\n"
            b"\t\t\t\t<text>" + lb + b" (+VBMeta Off)</text>\n"
            b"\t\t\t\t<actions>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_back=reboot</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/twrp-tools.sh disable-vbmeta " + sl + b"</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_has_action2=1</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action2=setbootslot</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action2_param=" + sb + b"</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_slot_disable_vbmeta=0</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action_text1=Disabling VBMeta &amp; Switching Slot...</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action_text2=</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_complete_text1=Slot Changed (VBMeta Disabled)</action>\n"
            b"\t\t\t\t\t<action function=\"page\">action_page</action>\n"
            b"\t\t\t\t</actions>\n"
            b"\t\t\t</button>\n\n"
        )
    return out


LPMETA_PAGE = (
    b"\t\t<page name=\"partdoc_menu\">\n"
    b"\t\t\t<template name=\"page\"/>\n\n"
    b"\t\t\t<text style=\"text_l\">\n"
    b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row3_header_y%\"/>\n"
    b"\t\t\t\t<text>Partition Doctor</text>\n"
    b"\t\t\t</text>\n\n"
    b"\t\t\t<text style=\"text_m\">\n"
    b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
    b"\t\t\t\t<text>Scan, Repair &amp; Smart Mount (Slot %tw_active_slot%)</text>\n"
    b"\t\t\t</text>\n\n"
    b"\t\t\t<listbox style=\"advanced_listbox\">\n"
    b"\t\t\t\t<placement x=\"%indent%\" y=\"%row2a_y%\" w=\"%content_width%\" h=\"%listbox_advanced_height%\"/>\n"
    b"\t\t\t\t<listitem name=\"Full Health Scan &amp; Corruption Audit\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=partdoc_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partdoc scan</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Scanning GPT, super &amp; filesystems...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Health Audit Complete</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Smart Mount Every Partition (Auto Fallback)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=partdoc_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partdoc mount-all</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Smart mounting all partitions...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Smart Mount Complete</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Mount Slot B Dynamic ROM (/system..product)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=partdoc_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partdoc mount-slot b</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Mapping &amp; mounting Slot B...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Slot B Mounted</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Mount Slot A Dynamic ROM (/system..product)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=partdoc_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partdoc mount-slot a</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Mapping &amp; mounting Slot A...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Slot A Mounted</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Unmount Rescue &amp; Dynamic Mounts\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=partdoc_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partdoc umount-all</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Unmounting rescue targets...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Unmounted</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Heal / Restore Super DM Mappings\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=partdoc_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partdoc sync-slot-dm restore</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Restoring native slot DM maps...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=DM Maps Restored</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Safe Repair Corruptions (Non-Destructive)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=partdoc_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partdoc repair-all safe</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text1=Run Safe Non-Destructive Repair?</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text2=Fixes liblp twin, GPT &amp; safe fsck preen</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Running safe repairs...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Safe Repair Complete</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_slider_text=Swipe for Safe Repair</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">confirm_action</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Deep Repair Corruptions (Force fsck + Journal)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=partdoc_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partdoc repair-all deep</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text1=Run Deep Filesystem Repair?</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text2=Backup SB restore, forced fsck &amp; journal fix</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Running deep corruption repair...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Deep Repair Complete</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_slider_text=Swipe for Deep Repair</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">confirm_action</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Emergency Snapshot (GPT + Super + Critical)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=partdoc_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partdoc emergency-snapshot</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text1=Create Emergency Recovery Snapshot?</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text2=Saves GPT, super metadata &amp; critical parts</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Saving emergency snapshot...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Emergency Snapshot Complete</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_slider_text=Swipe to Snapshot</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">confirm_action</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t</listbox>\n\n"
    b"\t\t\t<text style=\"text_m_accent\">\n"
    b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row17_y%\" placement=\"5\"/>\n"
    b"\t\t\t\t<text>Log saved to /tmp/partdoc.log</text>\n"
    b"\t\t\t</text>\n\n"
    b"\t\t\t<action>\n"
    b"\t\t\t\t<touch key=\"home\"/>\n"
    b"\t\t\t\t<action function=\"page\">main</action>\n"
    b"\t\t\t</action>\n\n"
    b"\t\t\t<action>\n"
    b"\t\t\t\t<touch key=\"back\"/>\n"
    b"\t\t\t\t<action function=\"page\">advanced</action>\n"
    b"\t\t\t</action>\n"
    b"\t\t</page>\n\n"
    b"\t\t<page name=\"lpmeta_menu\">\n"
    b"\t\t\t<template name=\"page\"/>\n\n"
    b"\t\t\t<text style=\"text_l\">\n"
    b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row3_header_y%\"/>\n"
    b"\t\t\t\t<text>Dynamic Partitions</text>\n"
    b"\t\t\t</text>\n\n"
    b"\t\t\t<text style=\"text_m\">\n"
    b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
    b"\t\t\t\t<text>Super Manager (Slot %tw_active_slot%)</text>\n"
    b"\t\t\t</text>\n\n"
    b"\t\t\t<listbox style=\"advanced_listbox\">\n"
    b"\t\t\t\t<placement x=\"%indent%\" y=\"%row2a_y%\" w=\"%content_width%\" h=\"%listbox_advanced_height%\"/>\n"
    b"\t\t\t\t<listitem name=\"Show Super Layout &amp; Free Space\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=lpmeta_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/lpmeta info &amp;&amp; echo '' &amp;&amp; /system/bin/lpmeta free</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Reading super metadata...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Super Info Complete</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Grow System by +512 MiB\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=lpmeta_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/lpmeta grow-by system 512</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text1=Grow System by +512 MiB?</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text2=Reboot recovery afterwards to remap dm</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Growing system partition...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=System Grown (+512 MiB)</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_slider_text=Swipe to Grow System</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">confirm_action</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Grow System to Max Free Space\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=lpmeta_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/lpmeta grow-max system</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text1=Grow System to Max Free Gap?</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text2=Reboot recovery afterwards to remap dm</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Growing system partition...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=System Grown to Max</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_slider_text=Swipe to Grow System</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">confirm_action</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Delete Product (Free Space for GSI)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=lpmeta_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/lpmeta delete product</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text1=Delete Product Extents in Super?</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text2=Frees product space on active slot</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Removing product extents...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=Product Deleted</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_slider_text=Swipe to Delete Product</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">confirm_action</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t\t<listitem name=\"Resize System Filesystem (after reboot)\">\n"
    b"\t\t\t\t\t<actions>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_back=lpmeta_menu</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/lpmeta fs system</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text1=Resize System Ext4 Filesystem?</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_text2=Run after rebooting recovery post-grow</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_action_text1=Checking &amp; resizing system...</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_complete_text1=System Filesystem Resized</action>\n"
    b"\t\t\t\t\t\t<action function=\"set\">tw_slider_text=Swipe to Resize System</action>\n"
    b"\t\t\t\t\t\t<action function=\"page\">confirm_action</action>\n"
    b"\t\t\t\t\t</actions>\n"
    b"\t\t\t\t</listitem>\n"
    b"\t\t\t</listbox>\n\n"
    b"\t\t\t<text style=\"text_m_accent\">\n"
    b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row17_y%\" placement=\"5\"/>\n"
    b"\t\t\t\t<text>Reboot recovery after grow/delete to remap dm</text>\n"
    b"\t\t\t</text>\n\n"
    b"\t\t\t<action>\n"
    b"\t\t\t\t<touch key=\"home\"/>\n"
    b"\t\t\t\t<action function=\"page\">main</action>\n"
    b"\t\t\t</action>\n\n"
    b"\t\t\t<action>\n"
    b"\t\t\t\t<touch key=\"back\"/>\n"
    b"\t\t\t\t<action function=\"page\">advanced</action>\n"
    b"\t\t\t</action>\n"
    b"\t\t</page>\n"
)


def partial_pages(with_vbmeta=True):
    vb_boxes = vb_checkboxes() if with_vbmeta else b""
    vb_slider = (
        b"\n\t\t\t<slider>\n"
        b"\t\t\t\t<conditions>\n"
        b"\t\t\t\t\t<condition var1=\"tw_vbmeta_disable\" op=\"!=\" var2=\"1\"/>\n"
        b"\t\t\t\t</conditions>\n"
        b"\t\t\t\t<text>Swipe to Extract &amp; Flash Image</text>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_back=partial_pick_img</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partial-flash flash \"%tw_partial_img_full%\" \"%tw_flash_partition%\" \"0\" \"%tw_flash_both_slots%\"</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_action_text1=Flashing %tw_partial_img_file%...</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_action_text2=Extracting single image &amp; writing partition</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_complete_text1=Partial Image Flashed</action>\n"
        b"\t\t\t\t\t<action function=\"page\">action_page</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_flash_both_slots=0</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</slider>\n"
    )
    if with_vbmeta:
        vb_slider += (
            b"\n\t\t\t<slider>\n"
            b"\t\t\t\t<conditions>\n"
            b"\t\t\t\t\t<condition var1=\"tw_vbmeta_disable\" var2=\"1\"/>\n"
            b"\t\t\t\t</conditions>\n"
            b"\t\t\t\t<text>Swipe to Flash (Disable Verification)</text>\n"
            b"\t\t\t\t<actions>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_back=partial_pick_img</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/partial-flash flash \"%tw_partial_img_full%\" \"%tw_flash_partition%\" \"1\" \"%tw_flash_both_slots%\"</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action_text1=Flashing %tw_partial_img_file%...</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_action_text2=Extracting &amp; patching verification flags</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_complete_text1=VBMeta Flashed (Verity Disabled)</action>\n"
            b"\t\t\t\t\t<action function=\"page\">action_page</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_vbmeta_disable=0</action>\n"
            b"\t\t\t\t\t<action function=\"set\">tw_flash_both_slots=0</action>\n"
            b"\t\t\t\t</actions>\n"
            b"\t\t\t</slider>\n"
        )
    return (
        b"\n\t\t<page name=\"partial_pick_src\">\n"
        b"\t\t\t<template name=\"page\"/>\n\n"
        b"\t\t\t<text style=\"text_l\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row3_header_y%\"/>\n"
        b"\t\t\t\t<text>Flash Partial Partitions</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
        b"\t\t\t\t<text>Select payload.bin, .zip, .tgz or image (%tw_storage_display_name%)</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<template name=\"sort_options\"/>\n\n"
        b"\t\t\t<fileselector>\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row3_y%\" w=\"%content_width%\" h=\"%fileselector_install_height%\"/>\n"
        b"\t\t\t\t<text>%tw_zip_location%</text>\n"
        b"\t\t\t\t<filter folders=\"1\" files=\"1\"/>\n"
        b"\t\t\t\t<path name=\"tw_zip_location\" default=\"/sdcard\"/>\n"
        b"\t\t\t\t<data name=\"tw_partial_src_full\"/>\n"
        b"\t\t\t\t<selection name=\"tw_partial_src_file\"/>\n"
        b"\t\t\t</fileselector>\n\n"
        b"\t\t\t<button style=\"main_button_half_height\">\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row21a_y%\"/>\n"
        b"\t\t\t\t<text>{@select_storage_btn=Select Storage}</text>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_back=partial_pick_src</action>\n"
        b"\t\t\t\t\t<action function=\"overlay\">select_storage</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</button>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<conditions>\n"
        b"\t\t\t\t\t<condition var1=\"tw_partial_src_full\" op=\"modified\"/>\n"
        b"\t\t\t\t</conditions>\n"
        b"\t\t\t\t<action function=\"page\">partial_confirm_src</action>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<touch key=\"home\"/>\n"
        b"\t\t\t\t<action function=\"page\">main</action>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<touch key=\"back\"/>\n"
        b"\t\t\t\t<action function=\"page\">advanced</action>\n"
        b"\t\t\t</action>\n"
        b"\t\t</page>\n\n"
        b"\t\t<page name=\"partial_confirm_src\">\n"
        b"\t\t\t<template name=\"page\"/>\n\n"
        b"\t\t\t<text style=\"text_l\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row3_header_y%\"/>\n"
        b"\t\t\t\t<text>Flash Partial Partitions</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
        b"\t\t\t\t<text>Confirm source file to inspect</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m_accent\">\n"
        b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row2_y%\" placement=\"5\"/>\n"
        b"\t\t\t\t<text>%tw_partial_src_file%</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row3_y%\" placement=\"5\"/>\n"
        b"\t\t\t\t<text>%tw_partial_src_full%</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row5_y%\" placement=\"5\"/>\n"
        b"\t\t\t\t<text>Lists available .img partitions first.</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row6_y%\" placement=\"5\"/>\n"
        b"\t\t\t\t<text>Only the single selected .img is extracted to flash.</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%center_x%\" y=\"%row8_y%\" placement=\"5\"/>\n"
        b"\t\t\t\t<text>{@back_cancel=Press back button to cancel.}</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<slider>\n"
        b"\t\t\t\t<text>Swipe to Inspect / Load Images</text>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_back=partial_pick_src</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_action_text1=Inspecting %tw_partial_src_file%...</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_action_text2=Checking for payload.bin or .img files</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_complete_text1=Source Inspection Failed</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_operation_state=0</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_operation_status=0</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_partial_launched=0</action>\n"
        b"\t\t\t\t\t<action function=\"page\">partial_prepare_page</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</slider>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<touch key=\"back\"/>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_partial_src_full=</action>\n"
        b"\t\t\t\t\t<action function=\"page\">partial_pick_src</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<touch key=\"home\"/>\n"
        b"\t\t\t\t<action function=\"page\">main</action>\n"
        b"\t\t\t</action>\n"
        b"\t\t</page>\n\n"
        b"\t\t<page name=\"partial_prepare_page\">\n"
        b"\t\t\t<template name=\"page\"/>\n\n"
        b"\t\t\t<text style=\"text_l\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row3_header_y%\"/>\n"
        b"\t\t\t\t<text>%tw_action_text1%</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
        b"\t\t\t\t<text>%tw_action_text2%</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<template name=\"console\"/>\n"
        b"\t\t\t<template name=\"progress_bar\"/>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<conditions>\n"
        b"\t\t\t\t\t<condition var1=\"tw_operation_state\" var2=\"1\"/>\n"
        b"\t\t\t\t\t<condition var1=\"tw_operation_status\" var2=\"0\"/>\n"
        b"\t\t\t\t</conditions>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_operation_state=0</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_partial_img_dir=/tmp</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_partial_img_full=</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_partial_img_file=</action>\n"
        b"\t\t\t\t\t<action function=\"page\">partial_pick_img</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<conditions>\n"
        b"\t\t\t\t\t<condition var1=\"tw_operation_state\" var2=\"1\"/>\n"
        b"\t\t\t\t\t<condition var1=\"tw_operation_status\" op=\"!=\" var2=\"0\"/>\n"
        b"\t\t\t\t</conditions>\n"
        b"\t\t\t\t<action function=\"page\">action_complete</action>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<condition var1=\"tw_partial_launched\" var2=\"0\"/>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_partial_launched=1</action>\n"
        b"\t\t\t\t\t<action function=\"cmd\">/system/bin/partial-flash prepare \"%tw_partial_src_full%\"</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</action>\n"
        b"\t\t</page>\n\n"
        b"\t\t<page name=\"partial_pick_img\">\n"
        b"\t\t\t<template name=\"page\"/>\n\n"
        b"\t\t\t<text style=\"text_l\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row3_header_y%\"/>\n"
        b"\t\t\t\t<text>Select Image to Flash</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
        b"\t\t\t\t<text>Source: %tw_partial_src_file%</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<action function=\"set\">tw_partial_img_dir=/tmp/partial_imgs</action>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<template name=\"sort_options\"/>\n\n"
        b"\t\t\t<fileselector>\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row3_y%\" w=\"%content_width%\" h=\"%fileselector_install_height%\"/>\n"
        b"\t\t\t\t<text>%tw_partial_img_dir%</text>\n"
        b"\t\t\t\t<filter folders=\"0\" files=\"1\"/>\n"
        b"\t\t\t\t<path name=\"tw_partial_img_dir\" default=\"/tmp/partial_imgs\"/>\n"
        b"\t\t\t\t<data name=\"tw_partial_img_full\"/>\n"
        b"\t\t\t\t<selection name=\"tw_partial_img_file\"/>\n"
        b"\t\t\t</fileselector>\n\n"
        b"\t\t\t<button style=\"main_button_half_height\">\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row21a_y%\"/>\n"
        b"\t\t\t\t<text>Choose Another File</text>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_partial_src_full=</action>\n"
        b"\t\t\t\t\t<action function=\"page\">partial_pick_src</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</button>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<conditions>\n"
        b"\t\t\t\t\t<condition var1=\"tw_partial_img_full\" op=\"modified\"/>\n"
        b"\t\t\t\t</conditions>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_vbmeta_disable=0</action>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_flash_both_slots=0</action>\n"
        b"\t\t\t\t\t<action function=\"page\">partial_flash_confirm</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<touch key=\"home\"/>\n"
        b"\t\t\t\t<action function=\"page\">main</action>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<touch key=\"back\"/>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_partial_src_full=</action>\n"
        b"\t\t\t\t\t<action function=\"page\">partial_pick_src</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</action>\n"
        b"\t\t</page>\n\n"
        b"\t\t<page name=\"partial_flash_confirm\">\n"
        b"\t\t\t<template name=\"page\"/>\n\n"
        b"\t\t\t<text style=\"text_l\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row3_header_y%\"/>\n"
        b"\t\t\t\t<text>Flash Partial Image</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%col1_x_header%\" y=\"%row4_header_y%\"/>\n"
        b"\t\t\t\t<text>Select target partition to flash</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m_accent\">\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row2_y%\"/>\n"
        b"\t\t\t\t<text>Image:</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row3_y%\"/>\n"
        b"\t\t\t\t<text>%tw_partial_img_file%</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<text style=\"text_m\">\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row5a_y%\"/>\n"
        b"\t\t\t\t<text>From: %tw_partial_src_file%</text>\n"
        b"\t\t\t</text>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<action function=\"set\">tw_vbmeta_disable=0</action>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<partitionlist>\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row7_y%\" w=\"%content_width%\" h=\"%partitionlist_flashimage_height%\"/>\n"
        b"\t\t\t\t<icon selected=\"radio_true\" unselected=\"radio_false\"/>\n"
        b"\t\t\t\t<text>{@flash_image_select=Select Partition to Flash Image:}</text>\n"
        b"\t\t\t\t<data name=\"tw_flash_partition\"/>\n"
        b"\t\t\t\t<listtype name=\"flashimg\"/>\n"
        b"\t\t\t</partitionlist>\n"
        + vb_boxes +
        b"\n\t\t\t<button style=\"checkbox\">\n"
        b"\t\t\t\t<conditions>\n"
        b"\t\t\t\t\t<condition var1=\"tw_is_slot_part\" op=\"=\" var2=\"1\"/>\n"
        b"\t\t\t\t\t<condition var1=\"tw_flash_both_slots\" op=\"=\" var2=\"0\"/>\n"
        b"\t\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
        b"\t\t\t\t</conditions>\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row19a_y%\" textplacement=\"6\"/>\n"
        b"\t\t\t\t<text>{@flash_ab_both_slots=Flash to both slots}</text>\n"
        b"\t\t\t\t<image resource=\"checkbox_false\"/>\n"
        b"\t\t\t\t<action function=\"set\">tw_flash_both_slots=1</action>\n"
        b"\t\t\t</button>\n"
        b"\n\t\t\t<button style=\"checkbox\">\n"
        b"\t\t\t\t<conditions>\n"
        b"\t\t\t\t\t<condition var1=\"tw_is_slot_part\" op=\"=\" var2=\"1\"/>\n"
        b"\t\t\t\t\t<condition var1=\"tw_flash_both_slots\" op=\"=\" var2=\"1\"/>\n"
        b"\t\t\t\t\t<condition var1=\"tw_has_boot_slots\" var2=\"1\"/>\n"
        b"\t\t\t\t</conditions>\n"
        b"\t\t\t\t<placement x=\"%indent%\" y=\"%row19a_y%\" textplacement=\"6\"/>\n"
        b"\t\t\t\t<text>{@flash_ab_both_slots=Flash to both slots}</text>\n"
        b"\t\t\t\t<image resource=\"checkbox_true\"/>\n"
        b"\t\t\t\t<action function=\"set\">tw_flash_both_slots=0</action>\n"
        b"\t\t\t</button>\n"
        + vb_slider +
        b"\n\t\t\t<action>\n"
        b"\t\t\t\t<touch key=\"home\"/>\n"
        b"\t\t\t\t<action function=\"page\">main</action>\n"
        b"\t\t\t</action>\n\n"
        b"\t\t\t<action>\n"
        b"\t\t\t\t<touch key=\"back\"/>\n"
        b"\t\t\t\t<actions>\n"
        b"\t\t\t\t\t<action function=\"set\">tw_partial_img_full=</action>\n"
        b"\t\t\t\t\t<action function=\"page\">partial_pick_img</action>\n"
        b"\t\t\t\t</actions>\n"
        b"\t\t\t</action>\n"
        b"\t\t</page>\n"
        b"\t</pages>\n"
    )


def vb_checkboxes():
    out = b""
    for t in VB_TARGETS:
        out += (
            b"\n\t\t\t<checkbox>\n"
            b"\t\t\t\t<conditions>\n"
            b"\t\t\t\t\t<condition var1=\"tw_flash_partition\" var2=\"/"
            + t.encode() + b";\"/>\n"
            b"\t\t\t\t</conditions>\n"
            b"\t\t\t\t<placement x=\"%indent%\" y=\"%row17a_y%\"/>\n"
            b"\t\t\t\t<text>Disable verification</text>\n"
            b"\t\t\t\t<data variable=\"tw_vbmeta_disable\"/>\n"
            b"\t\t\t</checkbox>\n"
        )
    return out


VB_SLIDER_PATCHED = (
    b"\n\t\t\t<slider>\n"
    b"\t\t\t\t<conditions>\n"
    b"\t\t\t\t\t<condition var1=\"tw_vbmeta_disable\" var2=\"1\"/>\n"
    b"\t\t\t\t</conditions>\n"
    b"\t\t\t\t<text>Swipe to flash with verification disabled</text>\n"
    b"\t\t\t\t<actions>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_back=flashimage_confirm</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action=flashimage</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action_text1={@flashing_image=Flashing Image...}</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_action_text2=</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_complete_text1={@image_flashed_verity_off=Image flashed with verification disabled}</action>\n"
    b"\t\t\t\t\t<action function=\"page\">action_page</action>\n"
    b"\t\t\t\t\t<action function=\"cmd\">/system/bin/vbmeta-flash.sh \"%tw_flash_partition%\" \"%tw_zip_location%\" \"%tw_file%\" \"%tw_flash_both_slots%\"</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_vbmeta_disable=0</action>\n"
    b"\t\t\t\t\t<action function=\"set\">tw_flash_both_slots=0</action>\n"
    b"\t\t\t\t</actions>\n"
    b"\t\t\t</slider>\n"
)


def patch_portrait(xml, with_vbmeta=True):
    """Add screen-timeout fix, slot badge, advanced tools, lpmeta, partial flash, and vbmeta UI."""
    for anchor, what in ((SCREEN_TIMEOUT_ANCHOR, "main page entry action"),
                         (MAIN2_SUBTITLE_OLD, "main2 version subtitle"),
                         (ADV_LISTBOX_ANCHOR, "advanced listbox"),
                         (b"\t</pages>\n", "pages end tag")):
        if xml.count(anchor) != 1:
            sys.exit(f"portrait.xml: {what} anchor found {xml.count(anchor)} times")
    xml = xml.replace(SCREEN_TIMEOUT_ANCHOR, SCREEN_TIMEOUT_PATCH)
    xml = xml.replace(MAIN2_SUBTITLE_OLD, MAIN2_SUBTITLE_NEW)
    xml = xml.replace(ADV_LISTBOX_ANCHOR, ADV_LISTBOX_ANCHOR + ADV_LISTBOX_ITEMS)
    if with_vbmeta:
        for anchor, what in ((VB_PARTLIST_ANCHOR, "flashimage partitionlist"),
                             (VB_SLIDER_ANCHOR, "flashimage confirm slider"),
                             (VB_SLIDER_END, "flashimage slider end"),
                             (VB_ENTRY_ANCHOR, "flashimage_confirm entry action"),
                             (REBOOT_SLOT_OLD, "reboot slot buttons")):
            if xml.count(anchor) != 1:
                sys.exit(f"portrait.xml: {what} anchor found {xml.count(anchor)} times")

        xml = xml.replace(VB_PARTLIST_ANCHOR, VB_PARTLIST_ANCHOR + vb_checkboxes())

        slider_conditions = (
            b"\t\t\t<slider>\n"
            b"\t\t\t\t<conditions>\n"
            b"\t\t\t\t\t<condition var1=\"tw_vbmeta_disable\" op=\"!=\" var2=\"1\"/>\n"
            b"\t\t\t\t</conditions>\n"
        )
        xml = xml.replace(
            VB_SLIDER_ANCHOR,
            slider_conditions + VB_SLIDER_ANCHOR[len(b"\t\t\t<slider>\n"):])
        xml = xml.replace(VB_SLIDER_END, VB_SLIDER_END + VB_SLIDER_PATCHED)
        xml = xml.replace(
            VB_ENTRY_ANCHOR,
            b"\t\t\t\t\t<action function=\"set\">tw_vbmeta_disable=0</action>\n"
            + VB_ENTRY_ANCHOR)
        xml = xml.replace(REBOOT_SLOT_OLD, reboot_slot_new())

    xml = xml.replace(b"\t</pages>\n", LPMETA_PAGE + partial_pages(with_vbmeta=with_vbmeta))
    return xml


def parse_cpio(raw):
    i = 0
    entries = []
    while raw[i:i + 6] == b"070701":
        hdr = raw[i:i + 110]
        namesz = int(hdr[94:102], 16)
        filesz = int(hdr[54:62], 16)
        name = raw[i + 110:i + 110 + namesz - 1].decode("utf8", "replace")
        doff = (i + 110 + namesz + 3) & ~3
        end = (doff + filesz + 3) & ~3
        entries.append((name, i, doff, end, hdr, filesz))
        i = end
    return entries, i


def newc_entry(name, data, mode=0o100755, ino=0):
    nb = name.encode() + b"\0"
    fields = (ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(nb), 0)
    hdr = b"070701" + b"".join(b"%08x" % f for f in fields)
    pad_n = (-(110 + len(nb))) % 4
    pad_d = (-len(data)) % 4
    return hdr + nb + b"\0" * pad_n + data + b"\0" * pad_d


def render(name, hdr, data):
    h = bytearray(hdr)
    h[54:62] = b"%08x" % len(data)
    return (bytes(h) + name.encode() + b"\0"
            + b"\0" * ((-(110 + len(name) + 1)) % 4)
            + data + b"\0" * ((-len(data)) % 4))


def is_symlink(hdr):
    try:
        mode = int(hdr[14:22], 16)
        return stat.S_ISLNK(mode)
    except (ValueError, OverflowError):
        return False


def build_avb_metadata(orig_avb0, img_core):
    """Return unsigned (alg=0) AVB0 block + 64-byte AVBf footer for img_core."""
    if orig_avb0[:4] != b"AVB0" or len(orig_avb0) < 256:
        sys.exit("invalid original AVB0 header")
    auth_sz, aux_sz = struct.unpack_from(">QQ", orig_avb0, 12)
    d_off, d_sz = struct.unpack_from(">QQ", orig_avb0, 96)
    orig_aux = orig_avb0[256 + auth_sz:256 + auth_sz + aux_sz]
    descs = bytearray(orig_aux[d_off:d_off + d_sz])

    orig_sz = len(img_core)
    pos = 0
    patched_hash = False
    while pos < len(descs):
        tag, nb = struct.unpack_from(">QQ", descs, pos)
        if tag == 2:
            alg_nm = bytes(descs[pos + 24:pos + 56]).split(b"\0")[0]
            if alg_nm != b"sha256":
                sys.exit(f"unsupported AVB hash algorithm {alg_nm!r}")
            plen, slen, dlen, _ = struct.unpack_from(">IIII", descs, pos + 56)
            off_str = pos + 132
            salt = bytes(descs[off_str + plen:off_str + plen + slen])
            dig = hashlib.sha256(salt + img_core).digest()
            if len(dig) != dlen:
                sys.exit(f"AVB digest length mismatch ({len(dig)} != {dlen})")
            struct.pack_into(">Q", descs, pos + 16, orig_sz)
            descs[off_str + plen + slen:off_str + plen + slen + dlen] = dig
            patched_hash = True
        pos += 16 + nb
    if not patched_hash:
        sys.exit("no AVB HashDescriptor found in original AVB0")

    new_aux = bytes(descs).ljust((len(descs) + 63) & ~63, b"\0")
    new_hdr = bytearray(orig_avb0[:256])
    struct.pack_into(">QQ", new_hdr, 12, 0, len(new_aux))
    struct.pack_into(">I", new_hdr, 28, 0)         # AVB_ALGORITHM_TYPE_NONE
    new_hdr[32:96] = b"\0" * 64                    # hash/sig/pk offsets & sizes
    struct.pack_into(">QQ", new_hdr, 96, 0, len(descs))
    avb0 = bytes(new_hdr) + new_aux
    vb_off = (orig_sz + 4095) & ~4095
    footer = struct.pack(">4sIIQQQ28s", b"AVBf", 1, 0, orig_sz, vb_off,
                         len(avb0), b"\0" * 28)
    return vb_off, avb0, footer


# Suppress Display_Error=1 on automatic background/boot probes inside
# /system/bin/recovery (Process_Fstab, Prepare_Super_Volume,
# Setup_Fstab_Partitions, Update_System_Details, Partition_Property_Get).
# Intentional UI mounts/backups/wipes keep Display_Error=1 untouched.
RECOVERY_PROBE_PATCHES = (
    (0x0fe588, 0xb94057e8, 0xaa1403e0, 0x12000101, 0x2a1f03e1, "Process_Fstab Mount #1"),
    (0x0fe59c, 0xb94057e8, 0xaa1903e0, 0x12000101, 0x2a1f03e1, "Process_Fstab Mount #2"),
    (0x0fec1c, 0xf9400fe0, 0x94050776, 0x52800021, 0x2a1f03e1, "Prepare_Super_Volume Update_Size"),
    (0x0ff844, 0x120002b9, 0xaa1703e0, 0x2a1903e1, 0x2a1f03e1, "Setup_Fstab_Partitions Mount #1"),
    (0x0ff854, 0xb4000098, 0xaa1803e0, 0x2a1903e1, 0x2a1f03e1, "Setup_Fstab_Partitions Mount #2"),
    (0x100af0, 0x54003da0, 0xf9400340, 0x52800021, 0x2a1f03e1, "Update_System_Details Update_Size"),
    (0x1232b0, 0x94047606, 0x910303e1, 0x52800022, 0x2a1f03e2, "Partition_Property_Get Mount_By_Path"),
)


def patch_version_string(blob, label):
    """Bump hardcoded TWRP version string from 3.7_12-Ayanokoji to 3.8.0-Ayanokoji."""
    old_v = b"3.7_12-Ayanokoji\x00"
    new_v = b"3.8.0-Ayanokoji\x00\x00"
    assert len(old_v) == len(new_v)
    if blob.count(old_v) != 1:
        sys.exit(f"{label}: expected 1 occurrence of {old_v!r}, got {blob.count(old_v)}")
    return blob.replace(old_v, new_v, 1)


def patch_recovery_binary(rec_bytes):
    """Clear Display_Error on TWRP background mount/size probes and bump version."""
    buf = bytearray(patch_version_string(rec_bytes, "system/bin/recovery"))
    for off, prev2, prev1, old_insn, new_insn, label in RECOVERY_PROBE_PATCHES:
        got_p2, got_p1, got_old = struct.unpack_from("<III", buf, off - 8)
        if (got_p2, got_p1, got_old) != (prev2, prev1, old_insn):
            sys.exit(f"recovery patch mismatch at 0x{off:x} ({label}): "
                     f"got ({got_p2:#x}, {got_p1:#x}, {got_old:#x})")
        struct.pack_into("<I", buf, off, new_insn)
    return bytes(buf)


def main():
    with_lpfix = "--lpfix" in sys.argv
    with_vbmeta = "--no-vbmeta" not in sys.argv
    new_files = (NEW_FILES if with_vbmeta else
                 tuple(f for f in NEW_FILES if not f.endswith("vbmeta-flash.sh")))
    out_name = ("TWRP-lpfix-novbmeta.img" if (with_lpfix and not with_vbmeta)
                else "TWRP-lpfix.img" if with_lpfix
                else "TWRP-parts-novbmeta.img" if not with_vbmeta
                else "TWRP-parts.img")
    out_path = os.path.join(HERE, "..", out_name)

    d = open(SRC, "rb").read()
    if d[:8] != b"ANDROID!":
        sys.exit("not an Android boot image")
    (ksize, kaddr, rsize, raddr, ssize, saddr, tags,
     page, hver, osver) = struct.unpack_from("<10I", d, 8)
    if hver != 2:
        sys.exit(f"unexpected header version {hver}")
    if ssize != 0:
        sys.exit(f"unexpected second stage size {ssize}")
    rdtbo_sz = struct.unpack_from("<I", d, 1636)[0]
    dtb_sz = struct.unpack_from("<I", d, 1648)[0]

    kernel = d[page:page + ksize]
    roff = page + ((ksize + page - 1) // page) * page
    ramdisk_gz = d[roff:roff + rsize]
    dtb_start = roff + ((rsize + page - 1) // page) * page
    dtb = d[dtb_start:dtb_start + dtb_sz]
    avb_pos = d.find(b"AVB0", dtb_start + dtb_sz)
    if avb_pos < 0:
        sys.exit("could not find the appended AVB vbmeta")
    ftr = d[-64:]
    if ftr[:4] != b"AVBf":
        sys.exit("could not find the AVBf footer")
    orig_vb_sz = struct.unpack_from(">Q", ftr, 28)[0]
    orig_avb0 = d[avb_pos:avb_pos + orig_vb_sz]
    print(f"kernel {ksize:,}  ramdisk.gz {rsize:,}  dtb {dtb_sz:,}  avb @ {avb_pos:,}")

    cpio = gzip.decompress(ramdisk_gz)
    entries, _ = parse_cpio(cpio)
    names = [e[0] for e in entries]
    for req in ("system/bin/bash", "system/bin/toybox", "system/bin/recovery",
                "init.recovery.service.rc", "init.recovery.usb.rc",
                "system/etc/twrp.flags", "ramdisk-files.txt",
                "ramdisk-files.sha256sum"):
        if req not in names:
            sys.exit(f"ramdisk is missing {req}")

    # ---- patch flags ----
    flags = None
    for name, start, doff, end, hdr, filesz in entries:
        if name == "system/etc/twrp.flags":
            flags = cpio[doff:doff + filesz]
    if flags is None:
        sys.exit("twrp.flags not found")
    if b"/system_image" in flags:
        sys.exit("twrp.flags already carries the dynamic partition block")
    vb_pos = flags.find(FLAGS_VBMETA_ANCHOR)
    ext_pos = flags.find(FLAGS_ANCHOR)
    if vb_pos < 0 or ext_pos < 0 or vb_pos >= ext_pos:
        sys.exit("twrp.flags anchors not found in expected order")
    flags = flags[:vb_pos] + FULL_PARTITIONS_BLOCK + flags[ext_pos:]

    # ---- patch USB VID/PID in init.recovery.usb.rc (standard Google MTP+ADB) ----
    usb_rc = None
    for name, start, doff, end, hdr, filesz in entries:
        if name == "init.recovery.usb.rc":
            usb_rc = cpio[doff:doff + filesz]
    if usb_rc is None:
        sys.exit("init.recovery.usb.rc not found")
    for old_u, new_u in (
        (b"write /config/usb_gadget/g1/idVendor 0x22d9\n"
         b"    write /config/usb_gadget/g1/idProduct 0x2764",
         b"write /config/usb_gadget/g1/idVendor 0x18d1\n"
         b"    write /config/usb_gadget/g1/idProduct 0x4ee1"),
        (b"write /config/usb_gadget/g1/idVendor 0x22d9\n"
         b"    write /config/usb_gadget/g1/idProduct 0x2765",
         b"write /config/usb_gadget/g1/idVendor 0x18d1\n"
         b"    write /config/usb_gadget/g1/idProduct 0x4ee2"),
    ):
        if usb_rc.count(old_u) != 1:
            sys.exit(f"init.recovery.usb.rc pattern not found once: {old_u!r}")
        usb_rc = usb_rc.replace(old_u, new_u)

    # ---- patch rc (optional) ----
    rc_new = None
    if with_lpfix:
        rc_old = None
        for name, start, doff, end, hdr, filesz in entries:
            if name == "init.recovery.service.rc":
                rc_old = cpio[doff:doff + filesz]
        if rc_old is None or b"service recovery /system/bin/recovery" not in rc_old:
            sys.exit("unexpected init.recovery.service.rc layout")
        rc_new = rc_old.rstrip(b"\n") + b"\n" + RC_APPEND

    extra_blobs = []
    for dest, src_path, kind in EXTRA_BINS:
        blob = open(src_path, "rb").read()
        if kind == "elf":
            if not blob.startswith(b"\x7fELF"):
                sys.exit(f"{dest} is not an ELF binary")
        elif kind == "zip" and not blob.startswith(b"PK\x03\x04"):
            sys.exit(f"{dest} is not a zip")
        elif kind == "sh" and not blob.startswith(b"#!"):
            sys.exit(f"{dest} is missing its shebang")
        extra_blobs.append((dest, blob))
    vbflash = open(VBMETA_SH, "rb").read()
    if not vbflash.startswith(b"#!"):
        sys.exit("vbmeta-flash.sh is missing its shebang")

    # ---- silence noisy background mount-probe errors & bump version ----
    rec_raw = None
    twrp_raw = None
    for name, start, doff, end, hdr, filesz in entries:
        if name == "system/bin/recovery":
            rec_raw = cpio[doff:doff + filesz]
        elif name == "system/bin/twrp":
            twrp_raw = cpio[doff:doff + filesz]
    if rec_raw is None:
        sys.exit("system/bin/recovery not found")
    if twrp_raw is None:
        sys.exit("system/bin/twrp not found")
    rec_patched = patch_recovery_binary(rec_raw)
    twrp_patched = patch_version_string(twrp_raw, "system/bin/twrp")

    # ---- build final content map (for checksum regeneration) ----
    content = {}
    linkmap = {}
    for name, start, doff, end, hdr, filesz in entries:
        data = cpio[doff:doff + filesz]
        if name == "system/etc/twrp.flags":
            data = flags
        elif name == "init.recovery.usb.rc":
            data = usb_rc
        elif name == "system/bin/recovery":
            data = rec_patched
        elif name == "system/bin/twrp":
            data = twrp_patched
        elif with_lpfix and name == "init.recovery.service.rc":
            data = rc_new
        content[name] = data
        linkmap[name] = is_symlink(hdr)
    for dest, blob in extra_blobs:
        content[dest] = blob
        linkmap[dest] = False

    if with_vbmeta:
        content["system/bin/vbmeta-flash.sh"] = vbflash
        linkmap["system/bin/vbmeta-flash.sh"] = False

    # ---- theme: screen-timeout fix + optional vbmeta checkbox + format-data ----
    if PORTRAIT not in content:
        sys.exit("twres/portrait.xml not found in the ramdisk")
    if b"tw_vbmeta_disable" in content[PORTRAIT]:
        sys.exit("twres/portrait.xml already carries the vbmeta checkbox")
    content[PORTRAIT] = patch_portrait(content[PORTRAIT], with_vbmeta=with_vbmeta)

    # ---- format data: route the wipe (DATAMEDIA) path through the
    # block-level format-data.sh so it works on FBE-encrypted userdata. ----
    fd_old = (b"\t\t\t\t\t<action function=\"set\">tw_action=wipe</action>\n"
              b"\t\t\t\t\t<action function=\"set\">tw_action_param=DATAMEDIA</action>\n")
    fd_new = (b"\t\t\t\t\t<action function=\"set\">tw_action=cmd</action>\n"
              b"\t\t\t\t\t<action function=\"set\">tw_action_param=/system/bin/format-data.sh</action>\n"
              b"\t\t\t\t\t<action function=\"set\">tw_has_action2=0</action>\n")
    if content[PORTRAIT].count(fd_old) != 2:
        sys.exit(f"portrait.xml: wipe/DATAMEDIA anchor found "
                 f"{content[PORTRAIT].count(fd_old)} times")
    content[PORTRAIT] = content[PORTRAIT].replace(fd_old, fd_new)

    # ---- regenerate ramdisk-files.txt ----
    orig_files_list = content["ramdisk-files.txt"].decode("utf8", "replace")
    files_list_lines = orig_files_list.splitlines()
    for p in new_files:
        if p not in files_list_lines:
            files_list_lines.append(p)
    new_files_list = ("\n".join(files_list_lines) + "\n").encode()
    content["ramdisk-files.txt"] = new_files_list

    # ---- regenerate ramdisk-files.sha256sum ----
    orig_sha = content["ramdisk-files.sha256sum"].decode("utf8", "replace")

    def resolve(rel):
        seen = set()
        cur = rel
        while cur in content and linkmap.get(cur, False):
            if cur in seen:
                break
            seen.add(cur)
            tgt = content[cur].decode("utf8", "replace").strip("\x00").strip()
            if tgt.startswith("/"):
                cur = tgt.lstrip("/")
            else:
                cur = os.path.normpath(os.path.join(os.path.dirname(cur), tgt))
        return cur

    new_sha_lines = []
    listed = set()
    for line in orig_sha.splitlines():
        parts = line.split()
        if len(parts) != 2:
            new_sha_lines.append(line)
            continue
        _, p = parts
        rel = p[2:] if p.startswith("./") else p
        cur = resolve(rel)
        if cur in content:
            h = hashlib.sha256(content[cur]).hexdigest()
            new_sha_lines.append(f"{h}  ./{rel}")
            listed.add(rel)
        else:
            new_sha_lines.append(line)
            listed.add(rel)
    for p in new_files:
        if p not in listed:
            h = hashlib.sha256(content[p]).hexdigest()
            new_sha_lines.append(f"{h}  ./{p}")
            listed.add(p)
    new_sha_text = ("\n".join(new_sha_lines) + "\n").encode()

    content["ramdisk-files.sha256sum"] = new_sha_text

    # ---- render cpio ----
    out = bytearray()
    replaced = set()
    added = False
    ino_next = 900000
    for name, start, doff, end, hdr, filesz in entries:
        if name == "TRAILER!!!":
            if not added:
                for p, blob in extra_blobs:
                    ino_next += 1
                    out += newc_entry(p, blob, 0o100755, ino=ino_next)
                if with_vbmeta:
                    ino_next += 1
                    out += newc_entry("system/bin/vbmeta-flash.sh", vbflash, 0o100755, ino=ino_next)
                added = True
            out += cpio[start:end]
            continue
        if name in ("system/etc/twrp.flags", "init.recovery.usb.rc",
                    "system/bin/recovery", "system/bin/twrp",
                    "ramdisk-files.txt", "ramdisk-files.sha256sum", PORTRAIT):
            out += render(name, hdr, content[name])
            replaced.add(name)
            continue
        if with_lpfix and name == "init.recovery.service.rc":
            out += render(name, hdr, content[name])
            replaced.add(name)
            continue
        out += cpio[start:end]
    if "system/etc/twrp.flags" not in replaced:
        sys.exit("failed to patch twrp.flags")
    if PORTRAIT not in replaced:
        sys.exit("failed to patch portrait.xml")
    if "ramdisk-files.txt" not in replaced or "ramdisk-files.sha256sum" not in replaced:
        sys.exit("failed to patch ramdisk file lists")
    if with_lpfix and ("init.recovery.service.rc" not in replaced or not added):
        sys.exit("failed to inject lpfix")
    print(f"ramdisk: {len(entries)} entries, cpio {len(cpio):,} -> {len(out):,}")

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
    vb_off, avb0, avb_footer = build_avb_metadata(orig_avb0, img_core)
    if vb_off + len(avb0) > len(d) - 64:
        sys.exit(f"image + AVB ({vb_off + len(avb0):,}) exceeds partition size {len(d):,}")

    img = bytearray(len(d))
    img[:len(img_core)] = img_core
    img[vb_off:vb_off + len(avb0)] = avb0
    img[-64:] = avb_footer
    img = bytes(img)
    open(out_path, "wb").write(img)
    print(f"wrote {out_path} ({len(img):,} bytes, orig_sz={len(img_core):,}, vb_off={vb_off:,})")
    print("md5", hashlib.md5(img).hexdigest())


if __name__ == "__main__":
    main()
