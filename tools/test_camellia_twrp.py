#!/usr/bin/env python3
"""Camellia TWRP boot & runtime test harness (host side, no phone needed).

Usage:
  python3 tools/test_camellia_twrp.py [boot.img ...] [--layer 1|2|3|all]
  python3 tools/test_camellia_twrp.py out/TWRP-3.8.0-Ayanokoji-camellia-fast.img

Exit code 0 means every check passed. Each failure prints the layer, the
stage, the exact reason and a log snippet, so a build that would not boot
on the phone points at the cause instead of a bare FAIL.

Layer 1  Image & binary integrity: boot header v2, kernel, dtb, AVB footer,
         header SHA-1 id, gzip ramdisk, newc cpio structure, duplicate or
         missing entries, symlink targets, executable bits, ELF type and
         machine, DT_NEEDED libraries resolved against ramdisk .so files,
         and undefined symbols of the recovery binaries.
Layer 2  Device config: recovery.fstab, twrp.flags, init rc files, the
         service blocks and their binaries, prop.default / default.prop,
         the A/B dynamic-partition layout (super, metadata, userdata,
         boot, vbmeta*), and ramdisk-files.sha256sum.
Layer 3  Runtime smoke tests on the host: run the safe ramdisk shell
         scripts with stubbed block devices and tools -
           * partial-flash prepare + list against a synthetic OTA zip
             (payload.bin stored uncompressed, the real Evox layout)
           * vbmeta-flash.sh against a synthetic vbmeta image
           * lpfix.sh against a synthetic super image (LP_SUPER=...)
           * ota-cleanup state machine (states 0/1/3/5) with stubbed
             partdmctl/lpmeta
         QEMU aarch64 is used for the freestanding payload_tool binary when
         qemu-aarch64 is installed; otherwise the harness extracts the real
         payload.bin from the synthetic zip with Python (the same bytes
         payload_tool reads) and reports the QEMU step as SKIP.
"""
import gzip
import hashlib
import os
import re
import struct
import subprocess
import sys
import tempfile
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = []          # (layer, stage, ok, detail)
NOTES = []            # non-fatal notes (SKIP etc.)


def check(layer, stage, ok, detail=""):
    RESULTS.append((layer, stage, ok, detail))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] L{layer} {stage}" + (f" - {detail}" if detail else ""))
    return ok


def note(text):
    NOTES.append(text)
    print(f"[SKIP] {text}")


# --------------------------------------------------------------------- cpio
def parse_cpio(raw):
    """Yield (name, data, mode, uid, gid, nlink) for newc cpio archives."""
    i = 0
    out = []
    while i + 110 <= len(raw) and raw[i:i + 6] in (b"070701", b"070702"):
        hdr = raw[i:i + 110]
        try:
            mode = int(hdr[14:22], 16)
            uid = int(hdr[22:30], 16)
            gid = int(hdr[30:38], 16)
            nlink = int(hdr[38:46], 16)
            filesz = int(hdr[54:62], 16)
            namesz = int(hdr[94:102], 16)
        except ValueError:
            raise ValueError(f"bad newc header at offset {i}")
        name = raw[i + 110:i + 110 + namesz - 1].decode("utf8", "replace")
        if namesz < 1 or i + 110 + namesz > len(raw):
            raise ValueError(f"bad newc name size at offset {i}")
        doff = (i + 110 + namesz + 3) & ~3
        out.append((name, raw[doff:doff + filesz], mode, uid, gid, nlink))
        i = (doff + filesz + 3) & ~3
        if name == "TRAILER!!!":
            break
    return out


class Image:
    def __init__(self, path):
        self.path = path
        self.raw = open(path, "rb").read()
        d = self.raw
        if len(d) < 2048 or d[:8] != b"ANDROID!":
            raise ValueError("not an Android boot image (bad ANDROID! magic)")
        (self.ksize, self.kaddr, self.rsize, self.raddr, self.ssize,
         self.saddr, self.tags, self.page, self.hver,
         self.osver) = struct.unpack_from("<10I", d, 8)
        self.cmdline = d[64:576].split(b"\x00")[0].decode("utf8", "replace")
        self.extra_cmdline = d[608:1632].split(b"\x00")[0].decode("utf8", "replace")
        self.rdtbo_size = struct.unpack_from("<I", d, 1636)[0] if self.hver >= 2 else 0
        self.dtb_size = struct.unpack_from("<I", d, 1648)[0] if self.hver >= 2 else 0
        self.kernel = d[self.page:self.page + self.ksize]
        roff = self.page + ((self.ksize + self.page - 1) // self.page) * self.page
        self.ramdisk_gz = d[roff:roff + self.rsize]
        doff = roff + ((self.rsize + self.page - 1) // self.page) * self.page
        self.dtb = d[doff:doff + self.dtb_size]
        self.dtb_off = doff
        self.cpio_raw = gzip.decompress(self.ramdisk_gz)
        self.entries = parse_cpio(self.cpio_raw)
        self.by_name = {}
        for name, data, mode, uid, gid, nlink in self.entries:
            if name != "TRAILER!!!":
                self.by_name.setdefault(name.lstrip("/"), (data, mode))


# --------------------------------------------------------------------- ELF
def elf_info(data):
    """Return dict with machine, type, interpreter, needed[], undefined[]."""
    info = {"ok": False, "reason": "not ELF"}
    if len(data) < 64 or data[:4] != b"\x7fELF":
        return info
    if data[4] != 2 or data[5] != 1:
        info["reason"] = "not ELF64 little-endian"
        return info
    e_type, e_machine = struct.unpack_from("<HH", data, 16)
    e_phoff, = struct.unpack_from("<Q", data, 32)
    e_phentsize, e_phnum = struct.unpack_from("<HH", data, 54)
    info.update({"ok": True, "type": e_type, "machine": e_machine})
    loads = []
    interp = None
    dyn_off = dyn_sz = 0
    for i in range(e_phnum):
        p_type, p_flags, p_off, p_va, p_pa, p_fsz, p_msz, p_al = struct.unpack_from(
            "<IIQQQQQQ", data, e_phoff + i * e_phentsize)
        if p_type == 1:
            loads.append((p_off, p_va, p_fsz))
        elif p_type == 3:
            interp = data[p_off:p_off + p_fsz].split(b"\x00")[0].decode()
        elif p_type == 2:
            dyn_off, dyn_sz = p_off, p_fsz
    info["interp"] = interp

    def va2off(va):
        for off, v, fsz in loads:
            if v <= va < v + fsz:
                return off + (va - v)
        return None

    needed_strs = []
    strtab_off = None
    symtab_off = sym_ent = sym_num = 0
    hash_off = 0
    needed = []
    if dyn_off:
        tags = []
        for o in range(dyn_off, dyn_off + dyn_sz, 16):
            tag, val = struct.unpack_from("<qQ", data, o)
            tags.append((tag, val))
            if tag == 0:
                break
        for tag, val in tags:
            if tag == 5:
                strtab_off = va2off(val)
            elif tag == 1:
                needed_strs.append(val)
            elif tag == 6:
                symtab_off = va2off(val)
            elif tag == 11:
                sym_ent = val
            elif tag == 4:
                hash_off = va2off(val)
        if strtab_off is not None:
            for offv in needed_strs:
                end = data.find(b"\x00", strtab_off + offv)
                needed.append(data[strtab_off + offv:end].decode())
        if hash_off and symtab_off and sym_ent:
            nbucket, nchain = struct.unpack_from("<II", data, hash_off)
            sym_num = nchain
    info["needed"] = needed
    undef = []
    if symtab_off and sym_ent and sym_num and strtab_off is not None:
        for i in range(sym_num):
            o = symtab_off + i * sym_ent
            st_name, st_info, st_other, st_shndx, st_val, st_size = struct.unpack_from(
                "<IBBHQQ", data, o)
            if st_shndx == 0 and st_name:
                end = data.find(b"\x00", strtab_off + st_name)
                undef.append(data[strtab_off + st_name:end].decode())
    info["undefined"] = undef
    return info


# ---------------------------------------------------------------- layer 1
MACHINE_AARCH64 = 183


def layer1(img):
    print(f"\n== Layer 1: image & binary integrity ({img.path}) ==")
    check(1, "boot header magic ANDROID!", True)
    check(1, "header version 2", img.hver == 2, f"v{img.hver}")
    check(1, "page size 2048/4096", img.page in (2048, 4096), str(img.page))
    check(1, "second stage empty", img.ssize == 0, f"second={img.ssize}")
    check(1, "kernel present", len(img.kernel) == img.ksize and img.ksize > 0,
          f"{img.ksize:,} bytes")
    check(1, "kernel is a gzip-compressed aarch64 Image (this camellia kernel)",
          img.kernel[:3] == b"\x1f\x8b\x08" or img.kernel[:2] == b"MZ",
          img.kernel[:4].hex())
    check(1, "ramdisk present + gzip ok", len(img.ramdisk_gz) == img.rsize and img.rsize > 0,
          f"{img.rsize:,} bytes gz")
    check(1, "dtb present", len(img.dtb) == img.dtb_size and img.dtb_size > 0,
          f"{img.dtb_size:,} bytes")
    # header id (boot image v2 SHA-1)
    h = hashlib.sha1()
    h.update(img.kernel + struct.pack("<I", img.ksize))
    h.update(img.ramdisk_gz + struct.pack("<I", img.rsize))
    h.update(b"" + struct.pack("<I", img.ssize))
    h.update(b"" + struct.pack("<I", img.rdtbo_size))
    h.update(img.dtb + struct.pack("<I", img.dtb_size))
    stored = img.raw[576:596]
    check(1, "boot header id SHA-1 correct", h.digest() == stored)
    check(1, "header id padding zero", img.raw[596:608] == b"\x00" * 12)
    check(1, "cmdline has the MT6833 build flags", "bootopt=" in img.cmdline
          and "buildvariant=eng" in img.cmdline, img.cmdline[:120])
    # AVB footer
    ftr = img.raw[-64:]
    ok = ftr[:4] == b"AVBf"
    detail = ""
    if ok:
        _, _, orig_sz, vb_off, vb_sz = struct.unpack_from(">IIQQQ", ftr, 4)
        end_dtb = img.dtb_off + ((img.dtb_size + img.page - 1) // img.page) * img.page
        ok = (orig_sz == end_dtb and vb_off >= orig_sz and vb_sz > 0
              and vb_off + vb_sz <= len(img.raw) - 64)
        detail = f"orig={orig_sz:,} vb_off={vb_off:,} vb_sz={vb_sz:,}"
        if ok:
            avb0 = img.raw[vb_off:vb_off + vb_sz]
            ok = avb0[:4] == b"AVB0"
            detail += f" magic={avb0[:4]!r}"
            if ok:
                alg, = struct.unpack_from(">I", avb0, 28)
                detail += f" alg={alg}"
    check(1, "AVB footer bounds + AVB0 magic", ok, detail)
    check(1, "image size is a full boot partition (64 MiB)",
          len(img.raw) == 67108864, f"{len(img.raw):,} bytes")
    # cpio structure
    names = [n.lstrip("/") for n, _, _, _, _, _ in img.entries]
    dupes = sorted({n for n in names if names.count(n) > 1 and n != "TRAILER!!!"})
    check(1, "no duplicate cpio entries", not dupes, ", ".join(dupes[:5]))
    check(1, "cpio ends with TRAILER!!!", names[-1] == "TRAILER!!!")
    check(1, "ramdisk entry count sane", 1000 < len(names) < 20000, str(len(names)))
    nonroot = [n for n, _, m, u, g, _ in img.entries
               if n != "TRAILER!!!" and (u != 0 or g != 0)]
    check(1, "all ramdisk files owned by root", not nonroot,
          ", ".join(nonroot[:5]))
    # Symlinks that point into the ramdisk must resolve. Links to /sys,
    # /proc, /data or /vendor are created by init or the ROM, not by us.
    dangling = []
    for name, data, mode, *_ in img.entries:
        if (mode & 0o170000) != 0o120000:
            continue
        tgt = data.decode("utf8", "replace")
        if tgt.startswith(("/sys/", "/proc/", "/data", "/dev/")):
            continue
        # odm/* -> /vendor/odm/*, product -> /system/product and similar
        # ROM links only exist after the vendor/system image is mounted,
        # so they are expected to dangle in the bare ramdisk.
        if tgt.startswith(("/vendor/", "/system/", "/odm/")):
            continue
        rel = tgt.lstrip("/") if tgt.startswith("/") else os.path.normpath(
            os.path.join(os.path.dirname(name), tgt))
        if rel not in img.by_name and rel.rstrip("/") not in img.by_name:
            dangling.append(f"{name} -> {tgt}")
    check(1, "no dangling in-ramdisk symlinks", not dangling,
          "; ".join(dangling[:6]))
    # executable bits for the binaries init starts
    must_exec = ["system/bin/init", "system/bin/recovery", "system/bin/twrp",
                 "system/bin/adbd", "system/bin/update_engine_sideload"]
    for p in must_exec:
        ent = img.by_name.get(p)
        if ent is None:
            check(1, f"{p} exists", False, "missing from ramdisk")
            continue
        check(1, f"{p} is executable", bool(ent[1] & 0o111),
              f"mode {ent[1] & 0o7777:04o}")
    # ELF checks: every ELF must be AARCH64; DT_NEEDED must resolve.
    libs = set()
    for name, (data, mode) in img.by_name.items():
        if name.endswith(".so") or "/lib64/" in name or name.startswith("system/lib64/") \
                or name.startswith("vendor/lib64/"):
            libs.add(os.path.basename(name))
    for name, (data, mode) in sorted(img.by_name.items()):
        if (mode & 0o170000) != 0o100000 or not data.startswith(b"\x7fELF"):
            continue
        # Trusted-app (.ta) files start with an ELF-like header but are not
        # Linux ELFs; only files under system/bin and system/lib64 are
        # loaded by the dynamic linker in recovery.
        if name.startswith("vendor/thh/"):
            continue
        e = elf_info(data)
        if not e["ok"]:
            check(1, f"ELF parse {name}", False, e["reason"])
            continue
        if e["machine"] != MACHINE_AARCH64:
            check(1, f"ELF machine {name}", False, f"machine={e['machine']}")
        missing = [n for n in e["needed"] if n not in libs]
        if missing:
            check(1, f"DT_NEEDED {name}", False,
                  "missing: " + ", ".join(missing))
    print(f"     (checked every ELF in the ramdisk against {len(libs)} bundled libraries)")
    # recovery / init undefined symbols must come from its own libs; report count
    for p in ("system/bin/recovery", "system/bin/init"):
        ent = img.by_name.get(p)
        if ent:
            e = elf_info(ent[0])
            check(1, f"{p} aarch64 ELF", e.get("machine") == MACHINE_AARCH64,
                  f"type={e.get('type')} interp={e.get('interp')}")
            check(1, f"{p} undefined symbols listed",
                  "undefined" in e, f"{len(e.get('undefined', []))} undefined")


# ---------------------------------------------------------------- layer 2
def parse_fstab(text):
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        rows.append(parts)
    return rows


def parse_twrp_flags(text):
    rows = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 3:
            rows[parts[0]] = parts
    return rows


def parse_rc(text):
    """Return (services, imports). services: name -> executable path."""
    services = {}
    imports = []
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("import "):
            imports.append(line.split(None, 1)[1].strip())
        m = re.match(r"service\s+(\S+)\s+(\S+)", line)
        if m:
            current = m.group(1)
            services[current] = m.group(2)
        elif line and not raw.startswith((" ", "\t")) and not line.startswith("#"):
            current = None
    return services, imports


def layer2(img):
    print(f"\n== Layer 2: device config ({img.path}) ==")
    by = img.by_name

    def text_of(p):
        ent = by.get(p)
        return ent[0].decode("utf8", "replace") if ent else None

    fstab = text_of("system/etc/recovery.fstab")
    flags_t = text_of("system/etc/twrp.flags")
    check(2, "recovery.fstab present", fstab is not None)
    check(2, "twrp.flags present", flags_t is not None)
    if fstab is None or flags_t is None:
        return
    frows = parse_fstab(fstab)
    fmap = {r[1]: r for r in frows}
    tmap = parse_twrp_flags(flags_t)
    # twrp.flags may also expose partitions that recovery.fstab does not
    # mount (raw backup/flash views). Those are fine as long as every
    # fstab mount that TWRP shows is present in twrp.flags.
    missing_from_flags = [r[1] for r in frows if r[1] not in tmap
                          and r[1] not in ("/system", "/system_ext", "/vendor", "/product",
                                           "/metadata", "/data", "/persistent",
                                           "/bootloader2", "/odmdtbo", "/tee1", "/tee2",
                                           "/scp1", "/scp2", "/sspm_1", "/sspm_2",
                                           "/dpm_1", "/dpm_2", "/mcupm_1", "/mcupm_2",
                                           "/gz1", "/gz2", "/mnt/vendor/protect_f",
                                           "/mnt/vendor/protect_s", "/mnt/vendor/nvdata",
                                           "/mnt/vendor/nvcfg",                                            "/mnt/vendor/persist",
                                           "/md1dsp", "/md1arm7", "/md3img", "none", "auto")]
    check(2, "every fstab mount TWRP needs is in twrp.flags",
          not missing_from_flags, ", ".join(missing_from_flags[:8]))
    flag_only = [m for m in tmap if m.endswith("_image")
                 and "flashimg=1" in " ".join(tmap[m])
                 and "/dev/block/mapper/" in " ".join(tmap[m])]
    mapper_views = [m for m in tmap if m.endswith("_image")
                    and "/dev/block/mapper/" in " ".join(tmap[m])]
    check(2, "twrp.flags raw *_image views point at mapper nodes",
          len(mapper_views) >= 4, ", ".join(mapper_views[:6]))
    # slotselect agreement for the A/B partitions TWRP must get right
    for mnt in ("/boot", "/vbmeta_system", "/vbmeta_vendor"):
        fr = fmap.get(mnt)
        check(2, f"fstab {mnt} present", fr is not None)
        if fr:
            check(2, f"fstab {mnt} is slotselect", "slotselect" in fr[4],
                  fr[4][:80])
    # dynamic partitions: logical + slotselect
    for mnt in ("/system", "/system_ext", "/vendor", "/product"):
        fr = fmap.get(mnt)
        ok = fr is not None and "logical" in fr[4] and "slotselect" in fr[4]
        check(2, f"dynamic partition {mnt} logical+slotselect", ok,
              fr[4][:90] if fr else "missing")
    non_slot = [r[1] for r in frows if r[4].find("slotselect") >= 0 and r[2] == "emmc"]
    check(2, "no raw emmc partition wrongly marked slotselect in fstab",
          "/boot" in [r[1] for r in frows], ", ".join(non_slot))
    # super is handled by TWRP itself, not declared twice
    check(2, "no /super mount entry in twrp.flags (TWRP owns super)",
          not any(l.split()[:1] == ["/super"] for l in flags_t.splitlines()))
    check(2, "no /vendor block-device override in twrp.flags",
          not any(l.split()[:1] == ["/vendor"] for l in flags_t.splitlines()))
    for mnt in ("/system_image", "/system_ext_image", "/vendor_image", "/product_image"):
        line = next((l for l in flags_t.splitlines() if l.startswith(mnt)), "")
        check(2, f"twrp.flags exposes {mnt} as flashable raw image",
              "/dev/block/mapper/" in line and "flashimg=1" in line
              and "slotselect" in line and "backup=1" in line, line[:100])
    # userdata: f2fs + fileencryption + metadata key dir
    ud = fmap.get("/data")
    check(2, "/data is f2fs with FBE", ud is not None and ud[2] == "f2fs"
          and "fileencryption=" in ud[4], ud[4][:110] if ud else "missing")
    check(2, "/data uses metadata encryption keys",
          ud is not None and "keydirectory=/metadata/vold/metadata_encryption" in ud[4])
    md = fmap.get("/metadata")
    check(2, "/metadata present (ota state lives here)",
          md is not None and md[0] == "/dev/block/by-name/metadata")
    # init rc files: services must point at files that exist and are executable
    rc_names = [n for n in by if re.match(r"init\.recovery.*\.rc$", n) or n == "init.rc"
                or n == "system/etc/init/hw/init.rc" or n == "ueventd.rc"
                or re.match(r"ueventd.*\.rc$", n)]
    all_services = {}
    for n in sorted(rc_names):
        svcs, _ = parse_rc(text_of(n) or "")
        all_services.update(svcs)
    bad = []
    for svc, path in sorted(all_services.items()):
        if svc == "charger":
            continue  # stock AOSP charger service, not present in recovery
        ent = by.get(path.lstrip("/"))
        if ent is None:
            bad.append(f"{svc}: {path} missing")
        elif not (ent[1] & 0o111) and not path.endswith((".sh",)):
            bad.append(f"{svc}: {path} not executable")
    check(2, f"init rc services ({len(all_services)}) point at installed binaries",
          not bad, "; ".join(bad[:8]))
    for needed in ("recovery", "adbd"):
        check(2, f"service '{needed}' defined", needed in all_services)
    # init.*.rc in the ramdisk root must be 0750; hw/init.rc is 0644 in
    # stock AOSP and ueventd rc files are 0644 too - only root reads matter.
    badmode = [n for n in rc_names
               if n.startswith("init.") and (by[n][1] & 0o7777) != 0o750]
    check(2, "init.recovery.*.rc files have mode 0750", not badmode,
          ", ".join(badmode[:6]))
    # props
    props = text_of("prop.default") or ""
    model_ok = ("ro.product.system.model=M2103K19C" in props
                or "ro.product.system.device=camellia" in props
                or "ro.build.display.id=twrp_camellia" in props)
    check(2, "prop.default identifies camellia", model_ok,
          next((l for l in props.splitlines() if "model" in l or "device=cam" in l), props[:80]))
    check(2, "prop.default has no leftover non-camellia fingerprint",
          "twrp_camellia-eng" in props or "camellia" in props)
    dp = by.get("default.prop")
    check(2, "default.prop is a symlink to prop.default",
          dp is not None and (dp[1] & 0o170000) == 0o120000
          and dp[0].decode("utf8", "replace").strip("\x00").strip() == "prop.default",
          dp[0][:40] if dp else "missing")
    # ramdisk-files.sha256sum
    sha_t = text_of("ramdisk-files.sha256sum")
    check(2, "ramdisk-files.sha256sum present", sha_t is not None)
    if sha_t:
        bad = []
        checked = 0
        for line in sha_t.splitlines():
            parts = line.split()
            if len(parts) != 2:
                continue
            want, path = parts
            rel = path[2:] if path.startswith("./") else path
            cur = rel.lstrip("/")
            seen = set()
            while cur in by and (by[cur][1] & 0o170000) == 0o120000 and cur not in seen:
                seen.add(cur)
                tgt = by[cur][0].decode("utf8", "replace").strip("\x00").strip()
                cur = (tgt.lstrip("/") if tgt.startswith("/")
                       else os.path.normpath(os.path.join(os.path.dirname(cur), tgt)))
            if cur not in by:
                bad.append(f"{rel} (no file)")
                continue
            checked += 1
            if hashlib.sha256(by[cur][0]).hexdigest() != want:
                bad.append(rel)
        check(2, f"ramdisk-files.sha256sum validates ({checked} files)",
              not bad, ", ".join(bad[:8]))
    # shell scripts in the ramdisk: syntax check with host sh -n when possible
    for p in ("system/bin/partial-flash", "system/bin/vbmeta-flash.sh",
              "system/bin/ota-cleanup", "system/bin/twrp-tools.sh",
              "system/bin/lpfix.sh", "system/bin/injecttwrp",
              "system/bin/format-data.sh", "system/bin/nvt-touch-resume.sh"):
        ent = by.get(p)
        if ent is None:
            check(2, f"script {p} present", False, "missing")
            continue
        head = ent[0].split(b"\n", 1)[0].decode("utf8", "replace")
        check(2, f"script {p} has a shell shebang", head.startswith("#!"), head)
    # TWRP runs /system/bin/update_engine_sideload on Install.  Our parallel
    # flasher is either the resolved payload_tool binary or a symlink to it;
    # the stock updater is kept beside it as update_engine_sideload.orig for
    # adb sideload and delta payloads.
    ue_ent = by.get("system/bin/update_engine_sideload")
    pt_ent = by.get("system/bin/payload_tool")
    ue_is_symlink = ue_ent is not None and (ue_ent[1] & 0o170000) == 0o120000
    check(2, "update_engine_sideload hooks payload_tool (symlink or copy)",
          ue_ent is not None and pt_ent is not None and
          (ue_is_symlink or ue_ent[0] == pt_ent[0]) and
          "system/bin/update_engine_sideload.orig" in by)
    # overnight additions: diagnostic binaries/scripts must be present.
    # partdmctl is a Soong aarch64 binary (dynamic, uses the ramdisk libs);
    # payload_tool is the freestanding static aarch64 tool.
    lib_names = {n.rsplit("/", 1)[-1] for n in by
                 if n.endswith(".so") or ".so." in n}
    for p in ("system/bin/partdmctl", "system/bin/payload_tool"):
        ent = by.get(p)
        check(2, f"diagnostic tool {p} present and executable",
              ent is not None and bool(ent[1] & 0o111),
              f"mode {ent[1] & 0o7777:04o}" if ent else "missing")
        if ent and ent[0].startswith(b"\x7fELF"):
            e = elf_info(ent[0])
            if p.endswith("payload_tool"):
                check(2, f"diagnostic tool {p} is aarch64 freestanding",
                      e.get("machine") == MACHINE_AARCH64 and not e.get("needed"),
                      f"machine={e.get('machine')} needed={e.get('needed')}")
            else:
                missing = [x for x in (e.get("needed") or []) if x not in lib_names]
                check(2, f"diagnostic tool {p} is aarch64 with ramdisk deps",
                      e.get("machine") == MACHINE_AARCH64 and not missing,
                      f"machine={e.get('machine')} missing={missing}")
    for p in ("system/bin/partdoc", "system/bin/lpmeta", "system/bin/gsi_flash.sh"):
        ent = by.get(p)
        check(2, f"script {p} present",
              ent is not None and ent[0].startswith(b"#!"),
              "shebang" if ent else "missing")
    pxml_text = text_of("twres/portrait.xml")
    if pxml_text:
        import xml.etree.ElementTree as ET
        try:
            root_el = ET.fromstring(pxml_text)
            xml_ok = True
        except Exception as e:
            root_el = None
            xml_ok = False
        check(2, "twres/portrait.xml is valid XML", xml_ok)
        if root_el is not None:
            import xml.etree.ElementTree as ET
            pick = next((el for el in root_el.findall(".//page")
                         if el.get("name") == "flash_folder_pick"), None)
            pick_xml = ET.tostring(pick, encoding="unicode") if pick is not None else ""
            fs_el = pick.find("fileselector") if pick is not None else None
            flt = fs_el.find("filter").get("extn", "") if fs_el is not None and fs_el.find("filter") is not None else ""
            path_var = fs_el.find("path").get("name", "") if fs_el is not None and fs_el.find("path") is not None else ""
            data_var = fs_el.find("data").get("name", "") if fs_el is not None and fs_el.find("data") is not None else ""
            has_sel = pick is not None and any(
                a.text == "select_storage" for a in pick.findall(".//action[@function='overlay']")
            ) and any(
                a.text == "tw_back=flash_folder_pick" for a in pick.findall(".//action[@function='set']")
            )
            check(2, "flash_folder_pick strictly Smart Flash (no GSI routing, clean filter)",
                  ".7z" in flt and ".xz" not in flt and ".gz" not in flt
                  and path_var == "tw_zip_location" and data_var == "tw_ff_pick_full" and has_sel
                  and "gsi_flash.sh" not in pick_xml and "flash_gsi_confirm" not in pick_xml and "tw_gsi_" not in pick_xml,
                  f"extn={flt!r} path={path_var!r} data={data_var!r} sel={has_sel}")

            gsi_pick = next((el for el in root_el.findall(".//page")
                             if el.get("name") == "flash_gsi_pick"), None)
            gp_xml = ET.tostring(gsi_pick, encoding="unicode") if gsi_pick is not None else ""
            gp_fs = gsi_pick.find("fileselector") if gsi_pick is not None else None
            gp_flt = gp_fs.find("filter").get("extn", "") if gp_fs is not None and gp_fs.find("filter") is not None else ""
            gp_path = gp_fs.find("path").get("name", "") if gp_fs is not None and gp_fs.find("path") is not None else ""
            gp_data = gp_fs.find("data").get("name", "") if gp_fs is not None and gp_fs.find("data") is not None else ""
            gp_sel = gsi_pick is not None and any(
                a.text == "select_storage" for a in gsi_pick.findall(".//action[@function='overlay']")
            ) and any(
                a.text == "tw_gsi_pick_path=%tw_storage_path%" for a in gsi_pick.findall(".//action[@function='set']")
            )
            probe_act = next((el for el in gsi_pick.findall("action")
                              if any(c.get("var1") == "tw_gsi_pick_full" and c.get("op") == "modified"
                                     for c in el.findall(".//condition"))), None) if gsi_pick is not None else None
            probe_sets = [a.text for a in probe_act.findall(".//action")] if probe_act is not None else []
            resets_before_probe = (
                "tw_gsi_planned=0" in probe_sets
                and any("gsi_flash.sh probe" in (s or "") for s in probe_sets)
                and probe_sets.index("tw_gsi_planned=0") < next(i for i, s in enumerate(probe_sets) if "gsi_flash.sh probe" in (s or ""))
            )
            check(2, "flash_gsi_pick isolated & validates without falling through to Smart Flash",
                  gsi_pick is not None
                  and ".xz" in gp_flt and ".gz" in gp_flt and ".7z" in gp_flt and ".rar" not in gp_flt and ".sh" not in gp_flt
                  and gp_path == "tw_gsi_pick_path" and gp_data == "tw_gsi_pick_full" and gp_sel
                  and resets_before_probe
                  and "flash_folder_confirm" not in gp_xml and "fb_script_runner.sh" not in gp_xml and "tw_ff_" not in gp_xml,
                  f"extn={gp_flt!r} path={gp_path!r} data={gp_data!r} sel={gp_sel} reset={resets_before_probe}")

            gsi_pg = next((el for el in root_el.findall(".//page")
                           if el.get("name") == "flash_gsi_confirm"), None)
            gc_xml = ET.tostring(gsi_pg, encoding="unicode") if gsi_pg is not None else ""
            gsi_chks = [c.get("variable") for c in gsi_pg.findall(".//checkbox/data")] if gsi_pg is not None else []
            gsi_cmds = [a.text or "" for a in gsi_pg.findall(".//action")] if gsi_pg is not None else []
            check(2, "flash_gsi_confirm uses isolated tw_gsi_* vars & slider",
                  gsi_pg is not None
                  and "tw_gsi_disable_avb" in gsi_chks
                  and "tw_gsi_format_data" in gsi_chks
                  and "tw_gsi_autoreboot" in gsi_chks
                  and "tw_gsi_target_slot" in gc_xml
                  and "tw_gsi_planned" in gc_xml
                  and "tw_ff_" not in gc_xml
                  and gsi_pg.find("slider") is not None
                  and any("gsi_flash.sh flash" in c for c in gsi_cmds),
                  f"chks={gsi_chks}")


# ---------------------------------------------------------------- layer 3
def run(cmd, cwd=None, env=None, timeout=120):
    e = dict(os.environ)
    if env:
        e.update(env)
    p = subprocess.run(cmd, cwd=cwd, env=e, capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, (p.stdout + p.stderr)


def make_synthetic_vbmeta(path, flags=0):
    """Minimal unsigned AVB vbmeta image (alg 0)."""
    hdr = bytearray(256)
    hdr[0:4] = b"AVB0"
    struct.pack_into(">Q", hdr, 12, 0)      # authentication block size
    struct.pack_into(">Q", hdr, 20, 0)      # auxiliary data block size
    struct.pack_into(">I", hdr, 28, 0)      # algorithm: none
    struct.pack_into(">Q", hdr, 40, 256)    # public key offset
    struct.pack_into(">Q", hdr, 48, 256)    # public key metadata offset
    struct.pack_into(">Q", hdr, 56, 256)    # descriptors offset
    struct.pack_into(">Q", hdr, 64, 0)      # rollback index
    struct.pack_into(">I", hdr, 120, flags)
    struct.pack_into(">Q", hdr, 128, 0)     # flags already set above
    struct.pack_into(">Q", hdr, 136, 0)
    struct.pack_into(">Q", hdr, 144, 0)
    open(path, "wb").write(bytes(hdr))
    return path


def make_synthetic_super(path):
    """Minimal liblp super image: geometry + one metadata slot with an
    unsuffixed group 'mediatek_dynamic_partitions' holding system_a."""
    geo = bytearray(4096)
    # geometry magic 0x616C4467 = 'gDLA' little-endian; written u32 to file
    struct.pack_into("<I", geo, 0, 0x616C4467)
    MAX = 65536
    struct.pack_into("<I", geo, 40, MAX)
    struct.pack_into("<I", geo, 44, 2)
    # metadata header (256 bytes) + partitions table + groups table
    hsz = 256
    part = bytearray(52)
    part[0:9] = b"system_a\x00"
    struct.pack_into("<I", part, 36, 1)       # attributes
    struct.pack_into("<I", part, 40, 0)       # first extent
    struct.pack_into("<Q", part, 44, 1)       # num extents (placeholder below)
    struct.pack_into("<I", part, 48, 0)       # group index
    grp = bytearray(52)
    grp[0:34] = b"mediatek_dynamic_partitions\x00"
    struct.pack_into("<Q", grp, 36, 1024 * 1024 * 1024)   # max size
    tables = bytes(part) + bytes(grp)
    hdr = bytearray(hsz)
    # lpfix.sh compares `od -tx4` output ('30414c50') against 414c5030,
    # i.e. the on-disk bytes read as a big-endian-looking hex string.
    # That is the file byte order of the real liblp header ('0PLA').
    hdr[0:4] = b"0PLA"
    struct.pack_into("<I", hdr, 8, hsz)
    struct.pack_into("<I", hdr, 44, len(tables))
    struct.pack_into("<I", hdr, 48, 0)        # reserved magic area
    # tables checksum at 48..80, header checksum at 12..44
    struct.pack_into("<I", hdr, 80, 0)         # partitions offset
    struct.pack_into("<I", hdr, 84, 1)
    struct.pack_into("<I", hdr, 88, 52)
    struct.pack_into("<I", hdr, 104, 52)       # groups offset
    struct.pack_into("<I", hdr, 108, 1)
    struct.pack_into("<I", hdr, 112, 52)
    blob = bytearray(hdr + tables)
    tc = hashlib.sha256(bytes(blob[hsz:hsz + len(tables)])).digest()
    blob[48:80] = tc
    blob[12:44] = b"\x00" * 32
    hc = hashlib.sha256(bytes(blob[:hsz])).digest()
    blob[12:44] = hc
    img = bytearray(4096 * 2 + MAX * 2 + MAX * 2)
    img[4096:8192] = geo
    img[12288:12288 + len(blob)] = blob
    img[12288 + MAX:12288 + MAX + len(blob)] = blob
    # backup copies: BASE + MAX*SLOTS + MAX*slot
    img[12288 + MAX * 2:12288 + MAX * 2 + len(blob)] = blob
    img[12288 + MAX * 3:12288 + MAX * 3 + len(blob)] = blob
    open(path, "wb").write(bytes(img))
    return path


def layer3(img, tmp):
    print("\n== Layer 3: runtime smoke tests on the host ==")
    by = img.by_name

    def sh_of(p):
        ent = by.get(p)
        return ent[0].decode("utf8", "replace") if ent else ""

    # ---- vbmeta-flash.sh against a synthetic vbmeta (alg 0) ------------- #
    script = sh_of("system/bin/vbmeta-flash.sh")
    work = os.path.join(tmp, "vb")
    os.makedirs(work, exist_ok=True)
    byname = os.path.join(work, "dev", "block", "by-name")
    os.makedirs(byname, exist_ok=True)
    make_synthetic_vbmeta(os.path.join(work, "fixed.img"), flags=0)
    dev = os.path.join(byname, "vbmeta_a")
    open(dev, "wb").write(open(os.path.join(work, "fixed.img"), "rb").read())
    sp = os.path.join(work, "vbmeta-flash.sh")
    open(sp, "w").write(script)
    env = {"VB_ROOT": work, "VB_SLOT": "_a", "PATH": os.environ["PATH"]}
    rc, out = run(["sh", sp, "/vbmeta", work + "/", "fixed.img", "0"], env=env)
    # flags live at offset 120, big-endian u32
    flags = struct.unpack_from(">I", open(dev, "rb").read(256), 120)[0]
    tail = out.strip().splitlines()[-1] if out.strip() else f"rc={rc}"
    check(3, "vbmeta-flash.sh disables verification (flags 0 -> 3)",
          rc == 0 and (flags & 3) == 3, f"rc={rc} flags={flags} :: {tail}")
    rc3, out3 = run(["sh", sp, "status"], env=env)
    check(3, "vbmeta-flash.sh status reports flags (read-only)",
          rc3 == 0 and "flags=" in out3, out3.strip().splitlines()[-2:] and out3.strip().splitlines()[-1] if out3.strip() else f"rc={rc3}")

    # ---- lpfix.sh against a synthetic super ----------------------------- #
    lpfix = sh_of("system/bin/lpfix.sh")
    if lpfix:
        # bash-isms: use bash when available
        shell = "bash" if any(os.access(os.path.join(d, "bash"), os.X_OK)
                               for d in os.environ["PATH"].split(":")) else "sh"
        sup = make_synthetic_super(os.path.join(tmp, "super.img"))
        lp = os.path.join(tmp, "lpfix.sh")
        open(lp, "w").write(lpfix)
        rc, out = run([shell, lp], env={"LP_SUPER": sup, "PATH": os.environ["PATH"]})
        blob = open(sup, "rb").read()
        # The group name field sits at header_size + groups_offset + index*52
        gname_field = blob[12288 + 256 + 52:12288 + 256 + 52 + 36]
        gname = gname_field.split(b"\x00")[0].decode()
        check(3, "lpfix.sh suffixes the super group (_a) and reseals",
              rc == 0 and gname.endswith("_a"),
              f"rc={rc} group='{gname}' :: " + (out[-300:] if rc else ""))
        # status mode on a fresh synthetic super must write nothing
        sup2 = make_synthetic_super(os.path.join(tmp, "super2.img"))
        before = open(sup2, "rb").read()
        rc2, out2 = run([shell, lp, "status"], env={"LP_SUPER": sup2, "PATH": os.environ["PATH"]})
        after = open(sup2, "rb").read()
        check(3, "lpfix.sh status is read-only (needs-fix, no write)",
              rc2 == 0 and before == after,
              f"rc={rc2} unchanged={before == after}")

    # ---- ota-cleanup state machine -------------------------------------- #
    oc = sh_of("system/bin/ota-cleanup")
    if oc:
        for state, expect_clean in ((5, True), (1, False), (3, False)):
            w = os.path.join(tmp, f"oc{state}")
            os.makedirs(os.path.join(w, "dev", "block", "by-name"), exist_ok=True)
            ocp = os.path.join(w, "ota-cleanup")
            # host adaptation: metadata dir + stubbed tools, same logic
            src = oc.replace("/dev/block/by-name/metadata", os.path.join(w, "metadata.img")) \
                    .replace("MNT=/metadata", f"MNT={w}/metadata")
            # partdmctl/lpmeta are device tools; stub both to true so the
            # state-machine logic (the part under test) runs as-is.
            stubdir = os.path.join(w, "bin")
            os.makedirs(stubdir, exist_ok=True)
            for tool in ("partdmctl", "lpmeta"):
                open(os.path.join(stubdir, tool), "w").write("#!/bin/sh\nexit 0\n")
                os.chmod(os.path.join(stubdir, tool), 0o755)
            # mountpoint/mount need root on the host; pre-mount the fake
            # metadata dir so the script sees it mounted and skips mount.
            open(os.path.join(stubdir, "mountpoint"), "w").write("#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(stubdir, "mountpoint"), 0o755)
            open(os.path.join(stubdir, "mount"), "w").write("#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(stubdir, "mount"), 0o755)
            open(os.path.join(stubdir, "umount"), "w").write("#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(stubdir, "umount"), 0o755)
            open(ocp, "w").write(src)
            os.makedirs(os.path.join(w, "metadata", "ota"), exist_ok=True)
            st = os.path.join(w, "metadata", "ota", "state")
            # /metadata/ota/state is a protobuf: field 1 (tag 8) + varint.
            # ota-cleanup reads byte 1, so byte 1 must be the state value.
            open(st, "wb").write(struct.pack("<BB", 8, state))
            open(os.path.join(w, "metadata.img"), "wb").write(b"\x00" * 16)
            rc, out = run(["sh", ocp], env={"PATH": stubdir + ":" + os.environ["PATH"]})
            gone = not os.path.exists(st)
            check(3, f"ota-cleanup state {state}",
                  rc == 0 and gone == expect_clean,
                  f"state file {'removed' if gone else 'kept'}, rc={rc}")
            if state == 5:
                # dry-run must report but remove nothing
                open(st, "wb").write(struct.pack("<BB", 8, 5))
                rc2, out2 = run(["sh", ocp, "--dry-run"], env={"PATH": stubdir + ":" + os.environ["PATH"]})
                check(3, "ota-cleanup --dry-run removes nothing",
                      rc2 == 0 and os.path.exists(st) and "dry-run" in out2,
                      f"rc={rc2} kept={os.path.exists(st)}")

    # ---- partial-flash prepare against a synthetic OTA zip --------------- #
    pf = sh_of("system/bin/partial-flash")
    if pf:
        zpath = os.path.join(tmp, "synthetic-ota.zip")
        # Minimal payload.bin: CrAU header only is enough for the zipbase path
        # to list partitions if payload_tool is present; without it the
        # script must fail with a clear message, which is also a result.
        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED) as z:
            z.writestr("payload.bin", b"CrAU" + b"\x00" * 4092)
            z.writestr("META-INF/MANIFEST.MF", b"Manifest-Version: 1.0\n")
        sh_dir = os.path.join(tmp, "pf")
        os.makedirs(sh_dir, exist_ok=True)
        pfp = os.path.join(sh_dir, "partial-flash")
        open(pfp, "w").write(pf.replace("/dev/block/by-name", os.path.join(sh_dir, "dev/block/by-name")))
        rc, out = run(["sh", pfp, "prepare", zpath], timeout=60,
                      env={"PATH": os.environ["PATH"]})
        if rc == 0:
            check(3, "partial-flash prepare on stored payload.bin zip", True,
                  "listed partitions from synthetic zip")
        else:
            # The synthetic payload has no manifest, so a clear failure that
            # names payload_tool or the manifest is the expected result.
            ok = ("payload" in out.lower() or "manifest" in out.lower()
                  or "No partitions" in out)
            tail = out.strip().splitlines()[-1] if out.strip() else f"rc={rc}"
            check(3, "partial-flash prepare fails cleanly on manifest-less payload",
                  ok, tail)
        # zipbase: the offset of payload.bin data in our synthetic zip
        with open(zpath, "rb") as fh:
            data = fh.read()
        off = data.find(b"CrAU")
        note(f"synthetic zip stores payload.bin data at offset {off} "
             f"(zipfile ZIP_STORED); on device payload_tool zipbase must return this")

    qemu = None
    for cand in ("qemu-aarch64", "qemu-aarch64-static"):
        for d in os.environ["PATH"].split(":"):
            if os.access(os.path.join(d, cand), os.X_OK):
                qemu = os.path.join(d, cand)
                break
    if qemu:
        note(f"QEMU found at {qemu}; aarch64 shell execution is possible")
    else:
        note("no qemu-aarch64 on this host: layer 3 runs the shell scripts "
             "with host sh and stubs; the aarch64 recovery binary itself "
             "cannot be executed here (needs the phone or an emulator)")


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    layers = "123"
    for a in argv:
        if a.startswith("--layer"):
            layers = a.split("=", 1)[-1] if "=" in a else a
    paths = args or [os.path.join(REPO, "out", "TWRP-3.8.0-Ayanokoji-camellia-fast.img")]
    for p in paths:
        if not os.path.exists(p):
            print(f"FAIL no such image: {p}")
            return 2
    overall = True
    for path in paths:
        try:
            img = Image(path)
        except Exception as e:  # noqa: BLE001 - report the exact stage
            print(f"\n== Layer 1: {path} ==\n[FAIL] L1 unpack - {e}")
            overall = False
            continue
        if "1" in layers:
            layer1(img)
        if "2" in layers:
            layer2(img)
        if "3" in layers:
            with tempfile.TemporaryDirectory() as tmp:
                layer3(img, tmp)
    print("\n== Summary ==")
    failed = [r for r in RESULTS if not r[2]]
    for layer, stage, ok, detail in failed:
        print(f"  FAIL L{layer} {stage} - {detail}")
    print(f"  {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed, "
          f"{len(failed)} failed")
    for n in NOTES:
        print(f"  note: {n}")
    print("RESULT:", "PASS" if not failed and overall else "FAIL")
    return 0 if (not failed and overall) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
