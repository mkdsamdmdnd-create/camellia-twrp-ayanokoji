#!/usr/bin/env python3
"""Verify the rebuilt TWRP-lpfix.img against pristine TWRP.img.

Checks the boot header / kernel / AVB trailer are untouched, that the ramdisk
differs only in the files the lpfix build is supposed to touch, that no /vendor
block-device override is left, and that the ramdisk's own
ramdisk-files.sha256sum validates.

Usage: verify_img.py <new.img> <pristine TWRP.img>
"""
import gzip
import hashlib
import os
import stat
import struct
import sys
import xml.etree.ElementTree as ET

EXPECT_CHANGED = {
    "system/etc/twrp.flags",
    "ramdisk-files.txt",
    "ramdisk-files.sha256sum",
    "init.recovery.service.rc",
    "init.recovery.usb.rc",
    "system/bin/recovery",
    "system/bin/twrp",
    "twres/portrait.xml",
}
EXPECT_ADDED = {"system/bin/lpfix.sh", "system/bin/injecttwrp",
                "system/bin/lpmeta", "system/bin/vbmeta-flash.sh",
                "system/bin/nvt-touch-resume.sh", "system/bin/format-data.sh",
                "system/bin/dmremove", "system/bin/dmctl",
                "system/bin/twrp-tools.sh", "system/bin/partdoc",
                "system/bin/partial-flash", "system/bin/payload_tool",
                "system/bin/magisk.zip"}

# Raw targets for the partitions that live inside super. TWRP's data structures
# refuse to back up or flash a partition that carries the "logical" flag, so the
# super constituents are exposed through emmc entries on their mapper nodes.
EXPECT_IMAGE_LINES = {
    "/system_image": ("/dev/block/mapper/system", 'display="System Image"'),
    "/system_ext_image": ("/dev/block/mapper/system_ext", 'display="System_EXT Image"'),
    "/vendor_image": ("/dev/block/mapper/vendor", 'display="Vendor Image"'),
    "/product_image": ("/dev/block/mapper/product", 'display="Product Image"'),
}


def load(path):
    d = open(path, "rb").read()
    (ksize, kaddr, rsize, raddr, ssize, saddr, tags, page, hver,
     osver) = struct.unpack_from("<10I", d, 8)
    rdtbo_sz = struct.unpack_from("<I", d, 1636)[0] if hver >= 2 else 0
    dtb_sz = struct.unpack_from("<I", d, 1648)[0] if hver >= 2 else 0
    roff = page + ((ksize + page - 1) // page) * page
    doff = roff + ((rsize + page - 1) // page) * page
    return d, page, (ksize, rsize, ssize, rdtbo_sz, dtb_sz, hver, doff), gzip.decompress(d[roff:roff + rsize])


def parse(raw):
    i = 0
    out = []
    while raw[i:i + 6] == b"070701":
        hdr = raw[i:i + 110]
        namesz = int(hdr[94:102], 16)
        filesz = int(hdr[54:62], 16)
        mode = int(hdr[14:22], 16)
        name = raw[i + 110:i + 110 + namesz - 1].decode("utf8", "replace")
        doff = (i + 110 + namesz + 3) & ~3
        end = (doff + filesz + 3) & ~3
        out.append((name, raw[doff:doff + filesz], mode))
        if name == "TRAILER!!!":
            break
        i = end
    return out


new, ref = sys.argv[1], sys.argv[2]
dn, pn, hn, cn = load(new)
dr, pr, hr, cr = load(ref)
print(f"new: header v{hn[5]} page={pn} kernel={hn[0]:,} ramdisk.gz={hn[1]:,} "
      f"dtb={hn[4]:,} file={len(dn):,}")
print(f"ref: header v{hr[5]} page={pr} kernel={hr[0]:,} ramdisk.gz={hr[1]:,} "
      f"dtb={hr[4]:,} file={len(dr):,}")

ok = True


def check(cond, msg):
    global ok
    print(("ok   " if cond else "FAIL ") + msg)
    ok = ok and cond


check(len(dn) == len(dr), "image size unchanged")
check(dn[8:16] == dr[8:16], "kernel size/addr unchanged")
check(dn[20:576] == dr[20:576],
      "header fields unchanged (ramdisk addr, tags, page size, version, os, "
      "product/cmdline)")
check(dn[596:pn] == dr[596:pr], "extra cmdline area unchanged")
kern_n = dn[pn:pn + hn[0]]
ram_n = dn[pn + ((hn[0] + pn - 1) // pn) * pn:][:hn[1]]
dtb_n = dn[hn[6]:hn[6] + hn[4]]
id_sha1 = hashlib.sha1(kern_n + struct.pack("<I", hn[0]) + ram_n
                       + struct.pack("<I", hn[1])
                       + struct.pack("<I", hn[2])
                       + struct.pack("<I", hn[3])
                       + dtb_n + struct.pack("<I", hn[4])).digest()
check(id_sha1 == dn[576:596], "boot header v2 id (SHA1 of kernel+ramdisk+dtb) correct")
check(dn[pn:pn + hn[0]] == dr[pr:pr + hr[0]], "kernel byte-identical")
check(dtb_n == dr[hr[6]:hr[6] + hr[4]], "dtb byte-identical")

end_dtb = hn[6] + ((hn[4] + pn - 1) // pn) * pn
ftr = dn[-64:]
ftr_ok = ftr[:4] == b"AVBf"
orig_sz = vb_off = vb_sz = 0
if ftr_ok:
    _, _, orig_sz, vb_off, vb_sz = struct.unpack_from(">IIQQQ", ftr, 4)
check(ftr_ok and orig_sz == end_dtb and vb_off >= orig_sz and vb_off % 4096 == 0
      and vb_off + vb_sz <= len(dn) - 64,
      f"AVBf footer bounds valid (orig_sz={orig_sz:,} vb_off={vb_off:,} vb_sz={vb_sz})")
avb_ok = False
if ftr_ok and vb_off + 256 <= len(dn) - 64:
    avb0 = dn[vb_off:vb_off + vb_sz]
    if avb0[:4] == b"AVB0":
        auth_sz, aux_sz = struct.unpack_from(">QQ", avb0, 12)
        alg = struct.unpack_from(">I", avb0, 28)[0]
        d_off, d_sz = struct.unpack_from(">QQ", avb0, 96)
        aux = avb0[256 + auth_sz:256 + auth_sz + aux_sz]
        if alg == 0 and auth_sz == 0 and aux_sz % 64 == 0:
            pos = d_off
            while pos < d_off + d_sz:
                tag, nb = struct.unpack_from(">QQ", aux, pos)
                if tag == 2:
                    isz = struct.unpack_from(">Q", aux, pos + 16)[0]
                    plen, slen, dlen, _ = struct.unpack_from(">IIII", aux, pos + 56)
                    salt = aux[pos + 132 + plen:pos + 132 + plen + slen]
                    dig = aux[pos + 132 + plen + slen:pos + 132 + plen + slen + dlen]
                    avb_ok = (isz == orig_sz and hashlib.sha256(salt + dn[:orig_sz]).digest() == dig)
                pos += 16 + nb
check(avb_ok, "AVB0 unsigned metadata + HashDescriptor SHA-256 valid")

en, er = parse(cn), parse(cr)
names_n = [e[0] for e in en]
names_r = [e[0] for e in er]
added = [n for n in names_n if n not in names_r]
removed = [n for n in names_r if n not in names_n]
check(set(added) == EXPECT_ADDED, f"added entries exactly {sorted(EXPECT_ADDED)}"
      f" (got {added})")
check(not removed, f"no ramdisk entries removed (got {removed})")
check([n for n in names_n if n not in EXPECT_ADDED] == names_r,
      "all other entries kept in their original order")

ref_map = {n: (d, m) for n, d, m in er}
changed = [n for n, d, m in en
           if n not in EXPECT_ADDED and ref_map[n] != (d, m)]
check(set(changed) == EXPECT_CHANGED,
      f"changed entries exactly {sorted(EXPECT_CHANGED)} (got {sorted(changed)})")

content = {n: d for n, d, _ in en}
links = {n for n, _, m in en if (m & 0o170000) == 0o120000}

flags = content["system/etc/twrp.flags"].decode()
# The old broken entry pointed the filesystem view of /vendor at the mapper
# node; the raw image target /vendor_image is expected and harmless.
vendor_lines = [l for l in flags.splitlines()
                if l.split() and l.split()[0] == "/vendor"]
check(not vendor_lines, f"no /vendor block-device override in twrp.flags "
      f"(got {vendor_lines})")
for needle in ('display="VBMeta";backup=1;flashimg=1;slotselect',
               'display="VBMeta System";backup=1;flashimg=1;slotselect',
               'display="VBMeta Vendor";backup=1;flashimg=1;slotselect',
               'display="DTBO";backup=1;flashimg=1;slotselect',
               'display="Bootloader";backup=1;flashimg=1;slotselect'):
    check(needle in flags, f"twrp.flags edit present: {needle}")

flag_lines = {l.split()[0]: l for l in flags.splitlines() if l.startswith("/")}
for mount, (device, display) in EXPECT_IMAGE_LINES.items():
    line = flag_lines.get(mount, "")
    check(device in line and display in line and "flashimg=1" in line
          and "backup=1" in line and "slotselect" in line,
          f"twrp.flags exposes {mount} -> {device} (flashimage+backup+slotselect)")
check(not any(k == "/super" for k in flag_lines),
      "/super left to TWRP's own Setup_Super_Partition (no duplicate entry)")
check(any(l.startswith("/super") is False for l in flags.splitlines()) and
      "/dev/block/mapper/system\n" not in flags,
      "logical partitions themselves are not re-declared as fs entries")

for mount, ab in (("/vendor_boot", True), ("/md1img", True), ("/tee", True),
                  ("/scp", True), ("/sspm", True), ("/dpm", True),
                  ("/mcupm", True), ("/gz", True), ("/spmfw", True),
                  ("/pi_img", True), ("/preloader", True),
                  ("/nvram", False), ("/proinfo", False), ("/cust", False),
                  ("/rescue", False), ("/persistbak", False),
                  ("/metadata_image", False), ("/misc", False),
                  ("/para", False), ("/boot_para", False),
                  ("/expdb", False), ("/seccfg", False), ("/sec1", False),
                  ("/efuse", False), ("/otp", False), ("/devinfo", False),
                  ("/gsort", False), ("/ffu", False), ("/countrycode", False),
                  ("/flashinfo", False), ("/nvdata_image", False),
                  ("/nvcfg_image", False), ("/protect_f_image", False),
                  ("/protect_s_image", False), ("/persist_image", False)):
    line = flag_lines.get(mount, "")
    ok_part = ("backup=1" in line and "flashimg=1" in line
               and (("slotselect" in line) == ab))
    check(ok_part, f"twrp.flags exposes {mount} (backup+flashimg, slotselect={ab})")

rc = content["init.recovery.service.rc"].decode()
check("service lpfixd /system/bin/bash /system/bin/lpfix.sh" in rc,
      "lpfix service installed in init.recovery.service.rc")
check("service nvt_touch /system/bin/sh /system/bin/nvt-touch-resume.sh" in rc,
      "nvt touch-resume service installed in init.recovery.service.rc")
check("service partdoc_boot /system/bin/bash /system/bin/partdoc boot-sync" in rc,
      "partdoc boot-sync service installed in init.recovery.service.rc")
check(b"fb0/blank" in content["system/bin/nvt-touch-resume.sh"],
      "touch-resume script drives fb0 blank/unblank")

usb_rc = content["init.recovery.usb.rc"].decode()
check("0x18d1" in usb_rc and "0x4ee2" in usb_rc and "0x4ee1" in usb_rc,
      "init.recovery.usb.rc uses Google USB VID:PID (18d1:4ee2/4ee1)")
check("0x22d9" not in usb_rc and "0x2765" not in usb_rc and "0x2764" not in usb_rc,
      "init.recovery.usb.rc has no OPPO VID:PID remaining")

ELF_ADDED = ("system/bin/dmremove", "system/bin/dmctl", "system/bin/payload_tool")
for f in sorted(EXPECT_ADDED):
    if f in ELF_ADDED:
        check(f in content and content[f][:4] == b"\x7fELF", f"{f} present as ELF")
    elif f == "system/bin/magisk.zip":
        check(f in content and content[f][:4] == b"PK\x03\x04",
              f"{f} present as a flashable zip")
    else:
        check(f in content and (content[f][:2] == b"#!"), f"{f} present with shebang")


def resolve(rel):
    seen = set()
    cur = rel
    while cur in links:
        if cur in seen:
            break
        seen.add(cur)
        tgt = content[cur].decode("utf8", "replace").strip("\x00").strip()
        cur = (tgt.lstrip("/") if tgt.startswith("/")
               else os.path.normpath(os.path.join(os.path.dirname(cur), tgt)))
    return cur


bad = checked = 0
for line in content["ramdisk-files.sha256sum"].decode().splitlines():
    parts = line.split()
    if len(parts) != 2:
        continue
    want, path = parts
    rel = path[2:] if path.startswith("./") else path
    got = resolve(rel)
    if got not in content:
        continue
    checked += 1
    if hashlib.sha256(content[got]).hexdigest() != want:
        bad += 1
        print(f"     mismatch: {rel}")
check(bad == 0 and checked > 3000,
      f"ramdisk-files.sha256sum validates ({checked} files, {bad} bad)")

listed = content["ramdisk-files.txt"].decode().splitlines()
check(all(f in listed for f in EXPECT_ADDED), "new files listed in ramdisk-files.txt")

# ---- vbmeta "Disable verification" checkbox ----
theme = content["twres/portrait.xml"].decode()
xml_ok = True
try:
    ET.fromstring(content["twres/portrait.xml"])
except ET.ParseError:
    xml_ok = False
check(xml_ok, "portrait.xml parses as valid XML")
check(theme.count("tw_vbmeta_disable") >= 6,
      f"portrait.xml wires the vbmeta checkbox ({theme.count('tw_vbmeta_disable')} "
      "tw_vbmeta_disable references)")
for mount in ("/vbmeta", "/vbmeta_system", "/vbmeta_vendor"):
    check(f'<condition var1="tw_flash_partition" var2="{mount};"/>' in theme,
          f"checkbox only shown for {mount}")

# ---- touchscreen: TWRP must not blank the panel (Novatek stays asleep) ----
main_page = theme.find('<page name="main">')
check(main_page >= 0 and
      'tw_screen_timeout_secs=0' in theme[main_page:main_page + 400],
      "main page entry disables TWRP's screen timeout (Novatek touch stays alive)")
check('<data variable="tw_vbmeta_disable"/>' in theme,
      "checkbox reads/writes tw_vbmeta_disable")
check('<text>Disable verification</text>' in theme,
      "checkbox is labelled Disable verification")
check("disable_verification_chk" not in theme and "swipe_flash_verity_off" not in theme,
      "portrait.xml has no missing string resource references")
check('<condition var1="tw_vbmeta_disable" op="!=" var2="1"/>' in theme,
      "stock confirm slider hidden while the box is ticked")
check('<condition var1="tw_vbmeta_disable" var2="1"/>' in theme,
      "patched confirm slider only shown while the box is ticked")
check('/system/bin/vbmeta-flash.sh "%tw_flash_partition%" "%tw_zip_location%" '
      '"%tw_file%" "%tw_flash_both_slots%"' in theme,
      "patched slider runs vbmeta-flash.sh with the selected target")
check(theme.count("<action function=\"set\">tw_vbmeta_disable=0</action>") >= 4,
      "tw_vbmeta_disable reset on entry and after patched flash (flashimage + partial)")
check(theme.count("<action function=\"flashimage\"/>") == 1,
      "the stock flashimage action survives untouched")

script = content["system/bin/vbmeta-flash.sh"].decode()
check(theme.count('tw_action_param=/system/bin/format-data.sh') == 2,
      "format-data routes both wipe paths through format-data.sh")
check("/vbmeta|/vbmeta_system|/vbmeta_vendor" in script,
      "vbmeta-flash.sh only accepts the three vbmeta targets")
check("new_flags=$((flags | 3))" in script,
      "vbmeta-flash.sh sets HASHTREE_DISABLED|VERIFICATION_DISABLED")
check("seek=120" in script and "sha256sum" in script,
      "vbmeta-flash.sh patches flags at offset 120 and rehashes")
check(script.count("sha256sum") >= 4, "vbmeta-flash.sh verifies the write")

lpmeta_s = content["system/bin/lpmeta"].decode()
check("cmd_grow_by" in lpmeta_s and "cmd_grow_max" in lpmeta_s,
      "lpmeta supports grow-by and grow-max subcommands")
inject_s = content["system/bin/injecttwrp"].decode()
check("INJECTTWRP_BOTH_SLOTS" in inject_s and "bs=4096" in inject_s and "ANDROID!" in inject_s,
      "injecttwrp enforces active-slot default, 4K blocks, and ANDROID! magic check")
tools_s = content["system/bin/twrp-tools.sh"].decode()
check("backup-imei" in tools_s and "export-logs" in tools_s and "disable-vbmeta" in tools_s,
      "twrp-tools.sh implements backup-imei, export-logs, and disable-vbmeta")

check('name="partdoc_menu"' in theme, "portrait.xml defines partdoc_menu page")
check("partdoc scan" in theme and "partdoc mount-all" in theme and "partdoc repair-all deep" in theme,
      "partdoc_menu wires scan, mount-all, and repair-all actions")
check("Slot %tw_active_slot%" in theme, "main2 displays active slot badge")
check('name="lpmeta_menu"' in theme, "portrait.xml defines lpmeta_menu page")
check("twrp-tools.sh backup-imei" in theme, "Advanced menu includes Backup Critical (IMEI/Persist)")
check("twrp-tools.sh export-logs" in theme, "Advanced menu includes Export All Logs")
check("<listitem name=\"Root\">" in theme and
      "tw_action_param=/system/bin/twrp install /system/bin/magisk.zip" in theme,
      "Advanced menu includes Root (flashes the bundled Magisk zip)")
check(theme.count("Swipe to Root") == 1,
      "Root needs a confirmation swipe")
check("magisk-root.sh" not in theme and "Unroot" not in theme,
      "no leftover patch/unroot entries in the theme")
check("tw_slot_disable_vbmeta" in theme, "Reboot page includes Disable VBMeta on target slot toggle")

for pg in ("partial_pick_src", "partial_confirm_src", "partial_prepare_page",
           "partial_pick_img", "partial_flash_confirm"):
    check(f'name="{pg}"' in theme, f"portrait.xml defines {pg} page")
check("Flash Partial Partitions" in theme and "partial-flash prepare" in theme and "partial-flash flash" in theme,
      "portrait.xml wires Flash Partial Partitions menu and prepare/flash actions")

import xml.etree.ElementTree as ET
try:
    ET.fromstring(theme)
    check(True, "portrait.xml parses as well-formed XML")
except ET.ParseError as e:
    check(False, f"portrait.xml XML parse failed: {e}")

rec = content["system/bin/recovery"]
rec_patches = (
    (0x0fe588, 0x2a1f03e1, "Process_Fstab Mount #1"),
    (0x0fe59c, 0x2a1f03e1, "Process_Fstab Mount #2"),
    (0x0fec1c, 0x2a1f03e1, "Prepare_Super_Volume Update_Size"),
    (0x0ff844, 0x2a1f03e1, "Setup_Fstab_Partitions Mount #1"),
    (0x0ff854, 0x2a1f03e1, "Setup_Fstab_Partitions Mount #2"),
    (0x100af0, 0x2a1f03e1, "Update_System_Details Update_Size"),
    (0x1232b0, 0x2a1f03e2, "Partition_Property_Get Mount_By_Path"),
)
for off, want, label in rec_patches:
    got = struct.unpack_from("<I", rec, off)[0]
    check(got == want, f"recovery binary silences {label} (0x{off:x}={got:#x})")
check(b"3.8.0-Ayanokoji\x00" in rec and b"3.7_12-Ayanokoji" not in rec,
      "recovery binary displays version 3.8.0-Ayanokoji")
check(b"3.8.0-Ayanokoji\x00" in content["system/bin/twrp"] and b"3.7_12-Ayanokoji" not in content["system/bin/twrp"],
      "twrp CLI binary displays version 3.8.0-Ayanokoji")

print("\nRESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
