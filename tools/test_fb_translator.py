#!/usr/bin/env python3
"""Offline test suite for fb_script_runner.sh + fb_shim + RAR5 + flash_folder batch.

Covers:
  1. HyperPro-ID style flash_all.sh (--set-active=a, blank seccfg, preloader,
     logo.bin, vbmeta*, sparse super.img, erase metadata, userdata, reboot, read -p)
  2. flash_all.bat (%~dp0 expansion, backslash conversion, > nul, pause, ||)
  3. Real RAR5 archive (Rar! v5) containing flash_all.sh + images/ + cleanup
  4. Unknown fastboot commands (SKIPPED + exit 0)
  5. Hard safety blocklist (12 protected partitions untouched on flash/erase)
  6. Parallel batch flashing (byte-for-byte raw + sparse + vbmeta flags=3 & hash)

Usage: python3 tools/test_fb_translator.py [--keep]
"""
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FF_SRC = os.path.join(ROOT, "device", "xiaomi", "camellia", "tools", "flash_folder.c")
RUNNER = os.path.join(ROOT, "device", "xiaomi", "camellia", "recovery", "root", "system", "bin", "fb_script_runner.sh")
SHIM = os.path.join(ROOT, "device", "xiaomi", "camellia", "recovery", "root", "system", "bin", "fb_shim")

BLK = 4096
FAILS = []

PROTECTED = [
    "preloader", "preloader2", "preloader_a", "preloader_b",
    "seccfg", "nvram", "nvdata", "protect1", "protect2",
    "persist", "proinfo", "efuse",
]


def check(name, ok, detail=""):
    print(("[PASS] " if ok else "[FAIL] ") + name + ((" - " + detail) if detail else ""))
    if not ok:
        FAILS.append(name)
    return ok


def make_file(path, size, fill=b"\x00"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)
        if fill != b"\x00":
            f.seek(0)
            left = size
            block = fill * 65536
            while left > 0:
                n = min(left, len(block))
                f.write(block[:n])
                left -= n


def make_sparse(path):
    """Sparse image: 4 MiB RAW + 8 MiB FILL + 4 MiB DONT_CARE + 4 MiB RAW = 20 MiB."""
    chunks = [
        (0xCAC1, 1024, bytes([0x11]) * (1024 * BLK)),
        (0xCAC2, 2048, struct.pack("<I", 0xCAFEBABE)),
        (0xCAC3, 1024, b""),
        (0xCAC1, 1024, bytes([0x33]) * (1024 * BLK)),
    ]
    total_blks = sum(c[1] for c in chunks)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(struct.pack("<IHHHHIIII", 0xED26FF3A, 1, 0, 28, 12, BLK,
                            total_blks, len(chunks), 0))
        for t, blocks, data in chunks:
            total_sz = 12 + len(data) if t in (0xCAC1, 0xCAC2) else 12
            f.write(struct.pack("<HHII", t, 0, blocks, total_sz))
            f.write(data)
    return chunks, total_blks * BLK


def expected_sparse(chunks, total):
    out = bytearray(total)
    off = 0
    for t, blocks, data in chunks:
        n = blocks * BLK
        if t == 0xCAC1:
            out[off:off + n] = data
        elif t == 0xCAC2:
            out[off:off + n] = data * (n // 4)
        elif t == 0xCAC3:
            out[off:off + n] = b"\xEE" * n
        off += n
    return bytes(out)


def make_vbmeta(path):
    hdr = bytearray(256)
    hdr[0:4] = b"AVB0"
    struct.pack_into(">II", hdr, 4, 1, 0)
    struct.pack_into(">QQ", hdr, 12, 64, 64)
    struct.pack_into(">I", hdr, 28, 2)
    struct.pack_into(">QQ", hdr, 32, 0, 32)
    struct.pack_into(">I", hdr, 120, 0)
    auth = bytearray(64)
    aux = os.urandom(64)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(hdr + auth + aux)
    return bytes(aux)


def verify_vbmeta(path, expected_aux):
    raw = open(path, "rb").read(384)
    hdr = raw[:256]
    auth = raw[256:320]
    aux = raw[320:384]
    flags = struct.unpack_from(">I", hdr, 120)[0]
    digest = hashlib.sha256(hdr + aux).digest()
    return flags == 3 and auth[:32] == digest and aux == expected_aux


def vint(v):
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def make_rar5(path, files):
    """Build a spec-compliant RAR5 store archive (verified with WinRAR 7.20 `rar t`)."""
    out = bytearray(b"Rar!\x1a\x07\x01\x00")

    def emit(body, data=b""):
        hdr = vint(len(body)) + body
        crc = zlib.crc32(hdr) & 0xFFFFFFFF
        out.extend(struct.pack("<I", crc) + hdr + data)

    emit(vint(1) + vint(0) + vint(0))
    for name, data in files:
        nb = name.encode("utf-8")
        body = (
            vint(2) + vint(0x0002) + vint(len(data)) +
            vint(0x04) + vint(len(data)) + vint(0o100644) +
            struct.pack("<I", zlib.crc32(data) & 0xFFFFFFFF) +
            vint(0) + vint(3) + vint(len(nb)) + nb
        )
        emit(body, data)
    emit(vint(5) + vint(0) + vint(0))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "wb").write(bytes(out))


UNRAR_PY = r"""#!/usr/bin/env python3
import os, struct, sys, zlib

def read_vint(b, pos):
    val = 0; shift = 0
    while True:
        byte = b[pos]; pos += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80): return val, pos
        shift += 7

def parse_rar5(path):
    raw = open(path, "rb").read()
    assert raw[:8] == b"Rar!\x1a\x07\x01\x00", "not RAR5"
    pos = 8
    entries = []
    while pos < len(raw):
        crc, = struct.unpack_from("<I", raw, pos); pos += 4
        crc_start = pos
        hsz, hstart = read_vint(raw, pos)
        hend = hstart + hsz
        assert (zlib.crc32(raw[crc_start:hend]) & 0xFFFFFFFF) == crc, "header crc"
        p = hstart
        htype, p = read_vint(raw, p)
        hflags, p = read_vint(raw, p)
        dsz = 0
        if hflags & 0x02:
            dsz, p = read_vint(raw, p)
        if htype == 2:
            fflags, p = read_vint(raw, p)
            usz, p = read_vint(raw, p)
            _attr, p = read_vint(raw, p)
            if fflags & 0x04: p += 4
            _comp, p = read_vint(raw, p)
            _os, p = read_vint(raw, p)
            nlen, p = read_vint(raw, p)
            name = raw[p:p+nlen].decode("utf-8")
            entries.append((name, usz, raw[hend:hend+dsz]))
        pos = hend + dsz
        if htype == 5:
            break
    return entries

cmd = sys.argv[1]
if cmd == "l":
    rar = sys.argv[-1]
    print("----------")
    for name, sz, _ in parse_rar5(rar):
        print(f"Path = {name}\nSize = {sz}\n")
elif cmd in ("e", "x"):
    stdout_mode = "-so" in sys.argv
    outdir = "."
    for a in sys.argv[2:]:
        if a.startswith("-o"):
            outdir = a[2:]
    pos_args = [a for a in sys.argv[2:] if not a.startswith("-")]
    rar = pos_args[0]
    want = pos_args[1] if len(pos_args) > 1 else None
    for name, _, data in parse_rar5(rar):
        if want and name != want and os.path.basename(name) != os.path.basename(want):
            continue
        if stdout_mode:
            sys.stdout.buffer.write(data)
            sys.exit(0)
        rel = os.path.basename(name) if cmd == "e" else name
        dest = os.path.join(outdir, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        open(dest, "wb").write(data)
    if stdout_mode:
        sys.exit(1)
"""


def setup_env(td):
    ff_bin = os.path.join(td, "flash_folder")
    p = subprocess.run(
        ["gcc", "-DFF_HOST", "-O2", "-Wall", "-Wextra", "-Werror", "-pthread", FF_SRC, "-o", ff_bin],
        capture_output=True, text=True,
    )
    check("flash_folder compiles cleanly (-DFF_HOST -Werror)", p.returncode == 0, p.stderr.strip())
    if p.returncode != 0:
        sys.exit(1)

    unrar_bin = os.path.join(td, "unrar_rar5")
    open(unrar_bin, "w").write(UNRAR_PY)
    os.chmod(unrar_bin, 0o755)

    tool_log = os.path.join(td, "tools.log")
    mke2fs_bin = os.path.join(td, "mke2fs")
    open(mke2fs_bin, "w").write(f"#!/usr/bin/env bash\necho \"mke2fs $*\" >> \"{tool_log}\"\n")
    os.chmod(mke2fs_bin, 0o755)

    makef2fs_bin = os.path.join(td, "make_f2fs")
    open(makef2fs_bin, "w").write(f"#!/usr/bin/env bash\necho \"make_f2fs $*\" >> \"{tool_log}\"\n")
    os.chmod(makef2fs_bin, 0o755)

    payload_bin = os.path.join(td, "payload_tool")
    open(payload_bin, "w").write(f"#!/usr/bin/env bash\necho \"payload_tool $*\" >> \"{tool_log}\"\n")
    os.chmod(payload_bin, 0o755)

    lpmeta_bin = os.path.join(td, "lpmeta")
    open(lpmeta_bin, "w").write(f"#!/usr/bin/env bash\necho \"lpmeta $*\" >> \"{tool_log}\"\n")
    os.chmod(lpmeta_bin, 0o755)

    umount_bin = os.path.join(td, "umount")
    open(umount_bin, "w").write(f"#!/usr/bin/env bash\necho \"umount $*\" >> \"{tool_log}\"\n")
    os.chmod(umount_bin, 0o755)

    return {
        "ff": ff_bin, "unrar": unrar_bin, "mke2fs": mke2fs_bin,
        "make_f2fs": makef2fs_bin, "payload": payload_bin, "lpmeta": lpmeta_bin,
        "umount": umount_bin, "tool_log": tool_log,
    }


def make_root(root_dir):
    byname = os.path.join(root_dir, "dev", "block", "by-name")
    for p in ("boot_a", "boot_b", "logo_a", "logo_b", "vbmeta_a", "vbmeta_b",
              "vbmeta_system_a", "vbmeta_system_b", "metadata"):
        make_file(os.path.join(byname, p), 1024 * 1024, b"\x00")
    make_file(os.path.join(byname, "super"), 24 * 1024 * 1024, b"\xEE")
    make_file(os.path.join(byname, "userdata"), 4 * 1024 * 1024, b"\x00")
    for p in PROTECTED:
        make_file(os.path.join(byname, p), 262144, b"\xA5")
    return byname


def run_runner(tools, root_dir, mode, target, slot="_a"):
    cmd = [
        "bash", RUNNER,
        "--root", root_dir,
        "--slot", slot,
        "--flash-folder", tools["ff"],
        "--unrar", tools["unrar"],
        "--mke2fs", tools["mke2fs"],
        "--make-f2fs", tools["make_f2fs"],
        "--payload-tool", tools["payload"],
        "--lpmeta", tools["lpmeta"],
        "--umount", tools["umount"],
        "--bash", "/bin/bash",
        "--shim-bin", SHIM,
        mode, target,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def main():
    keep = "--keep" in sys.argv
    td = tempfile.mkdtemp(prefix="fb_trans_test_")
    try:
        tools = setup_env(td)

        # ---- 1. HyperPro-ID style flash_all.sh ----
        r1 = os.path.join(td, "root1")
        bn1 = make_root(r1)
        d1 = os.path.join(td, "rom1")
        img1 = os.path.join(d1, "images")
        os.makedirs(img1, exist_ok=True)
        make_file(os.path.join(img1, "preloader_camellia.bin"), 65536, b"\x5A")
        logo_bytes = os.urandom(512 * 1024)
        open(os.path.join(img1, "logo.bin"), "wb").write(logo_bytes)
        ud_bytes = os.urandom(512 * 1024)
        open(os.path.join(img1, "userdata.img"), "wb").write(ud_bytes)
        vb_aux = make_vbmeta(os.path.join(img1, "vbmeta.img"))
        vbs_aux = make_vbmeta(os.path.join(img1, "vbmeta_system.img"))
        sp_chunks, sp_total = make_sparse(os.path.join(img1, "super.img"))

        sh_path = os.path.join(d1, "flash_all.sh")
        open(sh_path, "w").write("""#!/bin/bash
read -p "Flash HyperPro-ID? [y/N] " ans
fastboot $* --set-active=a
fastboot $* blank seccfg
fastboot $* flash preloader images/preloader_camellia.bin
fastboot $* flash logo images/logo.bin
fastboot $* flash vbmeta images/vbmeta.img
fastboot $* flash vbmeta_system images/vbmeta_system.img
fastboot $* flash super images/super.img
fastboot $* erase metadata
fastboot $* flash userdata images/userdata.img
fastboot $* reboot
""")
        os.chmod(sh_path, 0o755)

        res_plan = run_runner(tools, r1, "plan", sh_path, slot="_b")
        out_p = res_plan.stdout + res_plan.stderr
        check("flash_all.sh plan exits 0 (did not hang on read -p)", res_plan.returncode == 0, out_p.strip()[:200])
        check("plan prints SET_ACTIVE a", "SET_ACTIVE a" in out_p)
        check("plan skips protected seccfg", "protected partition: seccfg" in out_p)
        check("plan skips protected preloader", "SKIPPED flash preloader (protected partition: preloader)" in out_p)
        check("plan schedules logo/vbmeta/super", "FLASH logo slot=a" in out_p and "FLASH vbmeta slot=a" in out_p and "FLASH super slot=a" in out_p)
        check("plan warns metadata wipe", "WARNING: metadata will be wiped" in out_p)
        check("plan warns userdata wipe", "WARNING: userdata will be wiped" in out_p)
        check("plan defers reboot", "DEFERRED: reboot" in out_p)
        check("plan does not modify preloader", open(os.path.join(bn1, "preloader"), "rb").read() == b"\xA5" * 262144)
        check("plan does not modify logo_a", open(os.path.join(bn1, "logo_a"), "rb").read(16) == b"\x00" * 16)

        res_exec = run_runner(tools, r1, "exec", sh_path, slot="_b")
        out_e = res_exec.stdout + res_exec.stderr
        check("flash_all.sh exec exits 0", res_exec.returncode == 0, out_e.strip()[:250])
        check("exec flashes logo_a byte-for-byte", open(os.path.join(bn1, "logo_a"), "rb").read(len(logo_bytes)) == logo_bytes)
        check("exec flashes sparse super byte-for-byte", open(os.path.join(bn1, "super"), "rb").read(sp_total) == expected_sparse(sp_chunks, sp_total))
        check("exec flashes userdata byte-for-byte", open(os.path.join(bn1, "userdata"), "rb").read(len(ud_bytes)) == ud_bytes)
        check("exec patches vbmeta_a flags=3 + AVB hash", verify_vbmeta(os.path.join(bn1, "vbmeta_a"), vb_aux))
        check("exec patches vbmeta_system_a flags=3 + AVB hash", verify_vbmeta(os.path.join(bn1, "vbmeta_system_a"), vbs_aux))
        tlog = open(tools["tool_log"]).read()
        check("exec sets active slot via payload_tool", "payload_tool setslot a" in tlog and "no payload_tool/bootctl available" not in out_e)
        check("exec raw-erases metadata without mke2fs",
              "umount /metadata" in tlog and "mke2fs" not in tlog and
              open(os.path.join(bn1, "metadata"), "rb").read() == b"\x00" * (1024 * 1024))
        check("exec leaves preloader & seccfg untouched",
              open(os.path.join(bn1, "preloader"), "rb").read() == b"\xA5" * 262144 and
              open(os.path.join(bn1, "seccfg"), "rb").read() == b"\xA5" * 262144)

        # ---- 2. flash_all.bat (%~dp0 + backslashes + > nul + pause) ----
        r2 = os.path.join(td, "root2")
        bn2 = make_root(r2)
        d2 = os.path.join(td, "rom2")
        img2 = os.path.join(d2, "images")
        os.makedirs(img2, exist_ok=True)
        boot_bytes = os.urandom(512 * 1024)
        open(os.path.join(img2, "boot.img"), "wb").write(boot_bytes)
        bat_path = os.path.join(d2, "flash_all.bat")
        open(bat_path, "w").write(
            "@echo off\r\n"
            "fastboot %* --set-active=b > nul\r\n"
            "fastboot %* flash boot %~dp0images\\boot.img || exit /b 1\r\n"
            "pause\r\n"
            "fastboot %* reboot\r\n"
        )
        res_bat = run_runner(tools, r2, "exec", bat_path, slot="_a")
        check("flash_all.bat exec exits 0", res_bat.returncode == 0, (res_bat.stdout + res_bat.stderr).strip()[:200])
        check("flash_all.bat resolves %~dp0images\\boot.img -> boot_b",
              open(os.path.join(bn2, "boot_b"), "rb").read(len(boot_bytes)) == boot_bytes)

        # ---- 3. Real RAR5 archive containing flash_all.sh + images/ ----
        r3 = os.path.join(td, "root3")
        bn3 = make_root(r3)
        rar_dir = os.path.join(td, "rar_store")
        rar_path = os.path.join(rar_dir, "rom.rar")
        rar_boot = os.urandom(256 * 1024)
        rar_logo = os.urandom(256 * 1024)
        rar_vb_path = os.path.join(td, "rar_vb.img")
        rar_vb_aux = make_vbmeta(rar_vb_path)
        rar_vb = open(rar_vb_path, "rb").read()
        rar_sh = (
            b"#!/bin/bash\n"
            b"fastboot flash boot images/boot.img\n"
            b"fastboot flash logo images/logo.bin\n"
            b"fastboot flash vbmeta images/vbmeta.img\n"
            b"fastboot reboot\n"
        )
        make_rar5(rar_path, [
            ("flash_all.sh", rar_sh),
            ("images/boot.img", rar_boot),
            ("images/logo.bin", rar_logo),
            ("images/vbmeta.img", rar_vb),
        ])
        res_rp = run_runner(tools, r3, "plan", rar_path, slot="_a")
        check("RAR5 plan exits 0", res_rp.returncode == 0, (res_rp.stdout + res_rp.stderr).strip()[:200])
        check("RAR5 plan cleans temp extraction dir",
              not any(n.startswith(".twrp_extract_") for n in os.listdir(rar_dir)))

        res_re = run_runner(tools, r3, "exec", rar_path, slot="_a")
        check("RAR5 exec exits 0", res_re.returncode == 0, (res_re.stdout + res_re.stderr).strip()[:200])
        check("RAR5 exec flashes boot_a byte-for-byte",
              open(os.path.join(bn3, "boot_a"), "rb").read(len(rar_boot)) == rar_boot)
        check("RAR5 exec flashes logo_a byte-for-byte",
              open(os.path.join(bn3, "logo_a"), "rb").read(len(rar_logo)) == rar_logo)
        check("RAR5 exec patches vbmeta_a flags=3 + hash",
              verify_vbmeta(os.path.join(bn3, "vbmeta_a"), rar_vb_aux))
        check("RAR5 exec cleans temp extraction dir",
              not any(n.startswith(".twrp_extract_") for n in os.listdir(rar_dir)))

        # ---- 4. Unknown fastboot commands ----
        r4 = os.path.join(td, "root4")
        make_root(r4)
        unk_sh = os.path.join(td, "unk.sh")
        open(unk_sh, "w").write("#!/bin/bash\nfastboot oem something_weird\nfastboot xyzzy foo bar\n")
        res_u = run_runner(tools, r4, "exec", unk_sh)
        out_u = res_u.stdout + res_u.stderr
        check("unknown commands exit 0", res_u.returncode == 0, out_u.strip())
        check("unknown commands log SKIPPED", "SKIPPED (unsupported: oem)" in out_u and "SKIPPED (unsupported: xyzzy)" in out_u)

        # ---- 5. Hard safety blocklist (all 12 protected partitions) ----
        r5 = os.path.join(td, "root5")
        bn5 = make_root(r5)
        prot_sh = os.path.join(td, "prot.sh")
        dummy = os.path.join(td, "dummy.bin")
        make_file(dummy, 4096, b"\x99")
        lines = ["#!/bin/bash\n"]
        for p in PROTECTED:
            lines.append(f"fastboot flash {p} {dummy}\n")
            lines.append(f"fastboot erase {p}\n")
        open(prot_sh, "w").write("".join(lines))
        res_pr = run_runner(tools, r5, "exec", prot_sh)
        out_pr = res_pr.stdout + res_pr.stderr
        check("protected script exits 0", res_pr.returncode == 0)
        all_untouched = all(open(os.path.join(bn5, p), "rb").read() == b"\xA5" * 262144 for p in PROTECTED)
        check("all 12 protected partitions untouched on flash+erase", all_untouched)
        check("all 12 protected partitions logged SKIPPED",
              out_pr.count("SKIPPED flash ") == len(PROTECTED) and out_pr.count("SKIPPED erase ") == len(PROTECTED))

        # ---- 6. Userdata wipe/flash safety (/sdcard deferred vs /sdcard1 umount /data) ----
        r6 = os.path.join(td, "root6")
        bn6 = make_root(r6)
        sd_dir = os.path.join(r6, "sdcard", "hos")
        sd_imgs = os.path.join(sd_dir, "images")
        os.makedirs(sd_imgs, exist_ok=True)
        boot6 = os.urandom(256 * 1024)
        ud6 = os.urandom(256 * 1024)
        open(os.path.join(sd_imgs, "boot.img"), "wb").write(boot6)
        open(os.path.join(sd_imgs, "userdata.img"), "wb").write(ud6)
        sd_sh = os.path.join(sd_dir, "flash_all.sh")
        open(sd_sh, "w").write("""#!/bin/bash
fastboot flash boot images/boot.img
fastboot flash userdata images/userdata.img
fastboot erase userdata
fastboot format:f2fs userdata
fastboot -w
""")
        os.chmod(sd_sh, 0o755)
        log_before = len(open(tools["tool_log"]).read()) if os.path.exists(tools["tool_log"]) else 0
        res_sd_p = run_runner(tools, r6, "plan", sd_sh)
        out_sd_p = res_sd_p.stdout + res_sd_p.stderr
        check("/sdcard plan warns userdata wipe (4x)", out_sd_p.count("WARNING: userdata will be wiped") == 4)
        check("/sdcard plan defers userdata (4x)",
              out_sd_p.count("DEFERRED: userdata wipe/flash (working files are on /sdcard") == 4)

        res_sd_e = run_runner(tools, r6, "exec", sd_sh)
        out_sd_e = res_sd_e.stdout + res_sd_e.stderr
        log_after = open(tools["tool_log"]).read()[log_before:]
        check("/sdcard exec exits 0", res_sd_e.returncode == 0, out_sd_e.strip()[:200])
        check("/sdcard exec still flashes boot_a", open(os.path.join(bn6, "boot_a"), "rb").read(len(boot6)) == boot6)
        check("/sdcard exec leaves userdata untouched", open(os.path.join(bn6, "userdata"), "rb").read(len(ud6)) == b"\x00" * len(ud6))
        check("/sdcard exec does not umount /data", "umount /data" not in log_after)

        # External storage (/sdcard1): umount /data cleanly before flashing userdata
        r7 = os.path.join(td, "root7")
        bn7 = make_root(r7)
        ext_dir = os.path.join(r7, "sdcard1", "hos")
        ext_imgs = os.path.join(ext_dir, "images")
        os.makedirs(ext_imgs, exist_ok=True)
        open(os.path.join(ext_imgs, "userdata.img"), "wb").write(ud6)
        ext_sh = os.path.join(ext_dir, "flash_all.sh")
        open(ext_sh, "w").write("#!/bin/bash\nfastboot flash userdata images/userdata.img\n")
        os.chmod(ext_sh, 0o755)
        log_before7 = len(open(tools["tool_log"]).read())
        res_ext_p = run_runner(tools, r7, "plan", ext_sh)
        out_ext_p = res_ext_p.stdout + res_ext_p.stderr
        check("/sdcard1 plan warns userdata wipe", "WARNING: userdata will be wiped" in out_ext_p)
        check("/sdcard1 plan schedules FLASH userdata", "FLASH userdata slot=a" in out_ext_p)
        res_ext_e = run_runner(tools, r7, "exec", ext_sh)
        log_after7 = open(tools["tool_log"]).read()[log_before7:]
        check("/sdcard1 exec exits 0", res_ext_e.returncode == 0)
        check("/sdcard1 exec calls umount /data", "umount /data" in log_after7)
        check("/sdcard1 exec flashes userdata byte-for-byte", open(os.path.join(bn7, "userdata"), "rb").read(len(ud6)) == ud6)

        # ---- 7. erase vs format, spaces in paths, -s/--skip-reboot/flash:raw, bad RAR5, super slot mismatch ----
        r8 = os.path.join(td, "root8")
        bn8 = make_root(r8)
        make_file(os.path.join(bn8, "metadata"), 1024 * 1024, b"\x55")
        sp_dir = os.path.join(td, "my rom folder")
        sp_imgs = os.path.join(sp_dir, "my images")
        os.makedirs(sp_imgs, exist_ok=True)
        boot8 = os.urandom(256 * 1024)
        open(os.path.join(sp_imgs, "boot image.img"), "wb").write(boot8)
        sp_sh = os.path.join(sp_dir, "my flash script.sh")
        open(sp_sh, "w").write("""#!/bin/bash
fastboot -s SERIAL123 --skip-reboot flash:raw boot "my images/boot image.img"
fastboot flash:raw boot kernel.img ramdisk.img
fastboot erase metadata
""")
        os.chmod(sp_sh, 0o755)
        log_b8 = len(open(tools["tool_log"]).read())
        res8 = run_runner(tools, r8, "exec", sp_sh)
        out8 = res8.stdout + res8.stderr
        log_a8 = open(tools["tool_log"]).read()[log_b8:]
        check("spaces + -s + flash:raw exec exits 0", res8.returncode == 0, out8.strip()[:200])
        check("spaces + flash:raw flashes boot_a byte-for-byte", open(os.path.join(bn8, "boot_a"), "rb").read(len(boot8)) == boot8)
        check("2-arg flash:raw skipped cleanly", "SKIPPED flash:raw boot" in out8)
        check("erase metadata raw-zeroes 0x55 bytes without mke2fs",
              open(os.path.join(bn8, "metadata"), "rb").read() == b"\x00" * (1024 * 1024) and "mke2fs" not in log_a8 and "umount /metadata" in log_a8)

        # Explicit format:ext4 metadata invokes mke2fs -t ext4 -F after umount /metadata
        fmt_sh = os.path.join(td, "fmt_meta.sh")
        open(fmt_sh, "w").write("#!/bin/bash\nfastboot format:ext4 metadata\n")
        os.chmod(fmt_sh, 0o755)
        log_bf = len(open(tools["tool_log"]).read())
        res_f = run_runner(tools, r8, "exec", fmt_sh)
        log_af = open(tools["tool_log"]).read()[log_bf:]
        check("format:ext4 metadata unmounts and runs mke2fs -t ext4 -F",
              res_f.returncode == 0 and "umount /metadata" in log_af and "mke2fs -t ext4 -F" in log_af and
              log_af.index("umount /metadata") < log_af.index("mke2fs -t ext4 -F"))

        # Truncated/corrupt RAR5 archive fails cleanly and cleans up temp dir
        bad_rar_dir = os.path.join(td, "bad_rar_dir")
        os.makedirs(bad_rar_dir, exist_ok=True)
        bad_rar = os.path.join(bad_rar_dir, "broken.rar")
        open(bad_rar, "wb").write(b"Rar!\x1a\x07\x01\x00\xDE\xAD\xBE\xEF")
        res_br = run_runner(tools, r8, "exec", bad_rar)
        out_br = res_br.stdout + res_br.stderr
        check("corrupt RAR5 fails cleanly", res_br.returncode != 0 and "malformed or truncated RAR archive" in out_br)
        check("corrupt RAR5 cleans up .twrp_extract_*", not any(x.startswith(".twrp_extract_") for x in os.listdir(bad_rar_dir)))

        # Post-super slot mismatch warning via mock lpmeta
        lp_mismatch = os.path.join(td, "lpmeta_mismatch")
        open(lp_mismatch, "w").write("""#!/usr/bin/env bash
if [ "${1:-}" = "info" ]; then
  if [ "${LP_SLOT:-0}" = "1" ]; then
    printf 'PARTITION        SIZE  EXTENTS  RANGES\\n'
    printf 'system_b     2500MiB        1   1M+2500M\\n'
    printf 'GROUP            MAX     USED\\n'
    printf 'main_b       8704MiB   2500MiB\\n'
  else
    printf 'PARTITION        SIZE  EXTENTS  RANGES\\n'
    printf 'system_a        0MiB        0   (empty)\\n'
    printf 'GROUP            MAX     USED\\n'
    printf 'main_a       8704MiB      0MiB\\n'
  fi
fi
""")
        os.chmod(lp_mismatch, 0o755)
        r9 = os.path.join(td, "root9")
        bn9 = make_root(r9)
        sup_dir = os.path.join(td, "sup9")
        os.makedirs(sup_dir, exist_ok=True)
        open(os.path.join(sup_dir, "super.img"), "wb").write(os.urandom(1024 * 1024))
        sup_sh = os.path.join(sup_dir, "flash_all.sh")
        open(sup_sh, "w").write("#!/bin/bash\nfastboot flash super super.img\n")
        os.chmod(sup_sh, 0o755)
        tools_mm = dict(tools, lpmeta=lp_mismatch)
        res9 = run_runner(tools_mm, r9, "exec", sup_sh, slot="_a")
        out9 = res9.stdout + res9.stderr
        check("post-super slot check summary + empty target warning printed",
              res9.returncode == 0 and
              "SUPER slot check (target _a): slot_a=0 parts (0 MiB), slot_b=1 parts (2500 MiB)" in out9 and
              "WARNING: target slot _a has EMPTY logical partitions in super while slot _b is populated" in out9,
              out9.strip()[-300:])

        # ---- 8. Real .7z archive (with directories + nested folder) via system 7z ----
        sevenz_bin = shutil.which("7z") or shutil.which("7zz")
        if sevenz_bin:
            r10 = os.path.join(td, "root10")
            bn10 = make_root(r10)
            sz_src = os.path.join(td, "sz_src", "HyperPro-ROM")
            sz_imgs = os.path.join(sz_src, "images")
            os.makedirs(sz_imgs, exist_ok=True)
            sz_boot = os.urandom(256 * 1024)
            sz_logo = os.urandom(256 * 1024)
            sz_vb_aux = make_vbmeta(os.path.join(sz_imgs, "vbmeta.img"))
            open(os.path.join(sz_imgs, "boot.img"), "wb").write(sz_boot)
            open(os.path.join(sz_imgs, "logo.bin"), "wb").write(sz_logo)
            open(os.path.join(sz_src, "flash_all.sh"), "w").write(
                "#!/bin/bash\n"
                "fastboot flash boot images/boot.img\n"
                "fastboot flash logo images/logo.bin\n"
                "fastboot flash vbmeta images/vbmeta.img\n"
                "fastboot reboot\n"
            )
            sz_store = os.path.join(td, "sz_store")
            os.makedirs(sz_store, exist_ok=True)
            sz_arch = os.path.join(sz_store, "HyperPro-ID.7z")
            subprocess.run([sevenz_bin, "a", sz_arch, "HyperPro-ROM"],
                           cwd=os.path.join(td, "sz_src"), capture_output=True, check=True)
            tools_7z = dict(tools, unrar=sevenz_bin)
            res10_p = run_runner(tools_7z, r10, "plan", sz_arch, slot="_a")
            out10_p = res10_p.stdout + res10_p.stderr
            check(".7z plan exits 0 (directories handled cleanly)",
                  res10_p.returncode == 0 and "MODE 7Z + flash_all.sh" in out10_p and
                  "FLASH boot slot=a" in out10_p, out10_p.strip()[:250])
            check(".7z plan cleans temp extraction dir",
                  not any(n.startswith(".twrp_extract_") for n in os.listdir(sz_store)))
            res10_e = run_runner(tools_7z, r10, "exec", sz_arch, slot="_a")
            out10_e = res10_e.stdout + res10_e.stderr
            check(".7z exec exits 0", res10_e.returncode == 0, out10_e.strip()[:250])
            check(".7z exec flashes boot_a byte-for-byte",
                  open(os.path.join(bn10, "boot_a"), "rb").read(len(sz_boot)) == sz_boot)
            check(".7z exec flashes logo_a byte-for-byte",
                  open(os.path.join(bn10, "logo_a"), "rb").read(len(sz_logo)) == sz_logo)
            check(".7z exec patches vbmeta_a flags=3 + hash",
                  verify_vbmeta(os.path.join(bn10, "vbmeta_a"), sz_vb_aux))
            check(".7z exec cleans temp extraction dir",
                  not any(n.startswith(".twrp_extract_") for n in os.listdir(sz_store)))
        else:
            print("[SKIP] system 7z not found for .7z archive test")

        # ---- 9. External archive -> prefers /sdcard internal extraction + -mmt=8 + userdata deferral + fallback ----
        base_arch_tool = sevenz_bin if sevenz_bin else tools["unrar"]
        spy_unrar = os.path.join(td, "spy_unrar")
        open(spy_unrar, "w").write(
            f"#!/usr/bin/env bash\necho \"unrar $*\" >> \"{tools['tool_log']}\"\nexec \"{base_arch_tool}\" \"$@\"\n"
        )
        os.chmod(spy_unrar, 0o755)
        tools_spy = dict(tools, unrar=spy_unrar)

        r11 = os.path.join(td, "root11")
        bn11 = make_root(r11)
        make_file(os.path.join(bn11, "metadata"), 1024 * 1024, b"\x55")
        make_file(os.path.join(bn11, "userdata"), 4 * 1024 * 1024, b"\x77")
        os.makedirs(os.path.join(r11, "sdcard"), exist_ok=True)
        sd11 = os.path.join(r11, "sdcard1", "roms")
        os.makedirs(sd11, exist_ok=True)
        boot11 = os.urandom(256 * 1024)
        ud11 = os.urandom(256 * 1024)
        arch11_src = os.path.join(td, "arch11_src")
        os.makedirs(os.path.join(arch11_src, "images"), exist_ok=True)
        open(os.path.join(arch11_src, "images", "boot.img"), "wb").write(boot11)
        open(os.path.join(arch11_src, "images", "userdata.img"), "wb").write(ud11)
        open(os.path.join(arch11_src, "flash_all.sh"), "w").write(
            "#!/bin/bash\nfastboot flash boot images/boot.img\nfastboot flash userdata images/userdata.img\n"
        )
        if sevenz_bin:
            arch11 = os.path.join(sd11, "ext_rom.7z")
            subprocess.run([sevenz_bin, "a", arch11, "flash_all.sh", "images"], cwd=arch11_src, capture_output=True, check=True)
        else:
            arch11 = os.path.join(sd11, "ext_rom.rar")
            make_rar5(arch11, [
                ("flash_all.sh", open(os.path.join(arch11_src, "flash_all.sh"), "rb").read()),
                ("images/boot.img", boot11),
                ("images/userdata.img", ud11),
            ])

        log_b11 = len(open(tools["tool_log"]).read())
        res11_p = run_runner(tools_spy, r11, "plan", arch11, slot="_a")
        out11_p = res11_p.stdout + res11_p.stderr
        check("sdcard1->sdcard plan prefers internal /sdcard + queues auto-format",
              res11_p.returncode == 0 and
              "/sdcard/.twrp_extract_" in out11_p and
              "(fast internal storage)" in out11_p and
              "WARNING: userdata will be wiped" in out11_p and
              "DEFERRED (post-flash auto-format queued): userdata F2FS (android+project_quota) & metadata raw-erase" in out11_p,
              out11_p.strip()[:300])
        check("sdcard1->sdcard plan cleans /sdcard/.twrp_extract_*",
              not any(n.startswith(".twrp_extract_") for n in os.listdir(os.path.join(r11, "sdcard"))))

        res11_e = run_runner(tools_spy, r11, "exec", arch11, slot="_a")
        out11_e = res11_e.stdout + res11_e.stderr
        log_a11 = open(tools["tool_log"]).read()[log_b11:]
        check("sdcard1->sdcard exec exits 0 & extracts to /sdcard",
              res11_e.returncode == 0 and "Extracting archive to " in out11_e and
              "/sdcard/.twrp_extract_" in out11_e and "(fast internal storage)" in out11_e,
              out11_e.strip()[:300])
        check("7zz/unrar receives -mmt=8 multi-threading flag", "-mmt=8" in log_a11)
        check("sdcard1->sdcard exec flashes boot_a byte-for-byte",
              open(os.path.join(bn11, "boot_a"), "rb").read(len(boot11)) == boot11)
        check("sdcard1->sdcard exec cleans /sdcard/.twrp_extract_* before umount & auto-formats userdata + erases metadata",
              not any(n.startswith(".twrp_extract_") for n in os.listdir(os.path.join(r11, "sdcard"))) and
              all(u in log_a11 for u in ("umount /sdcard", "umount /data/media", "umount /data", "umount /metadata")) and
              "make_f2fs -f -g android -O extra_attr,project_quota,inode_checksum,sb_checksum" in log_a11 and
              "mke2fs" not in log_a11 and
              open(os.path.join(bn11, "userdata"), "rb").read(65536) == b"\x00" * 65536 and
              open(os.path.join(bn11, "metadata"), "rb").read() == b"\x00" * (1024 * 1024) and
              "DONE: userdata formatted (F2FS android+project_quota) & metadata raw-erased" in out11_e,
              out11_e.strip()[-300:])

        # Fallback case 1: /sdcard lacks free space -> falls back to /sdcard1, unmounts /data, flashes userdata
        r12 = os.path.join(td, "root12")
        bn12 = make_root(r12)
        sd12_internal = os.path.join(r12, "sdcard")
        os.makedirs(sd12_internal, exist_ok=True)
        sd12_ext = os.path.join(r12, "sdcard1", "roms")
        os.makedirs(sd12_ext, exist_ok=True)
        arch12 = os.path.join(sd12_ext, os.path.basename(arch11))
        shutil.copy2(arch11, arch12)
        ff_full_sd = os.path.join(td, "ff_full_sd")
        open(ff_full_sd, "w").write(
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"space\" ] && [ \"${{2:-}}\" = \"{sd12_internal}\" ]; then\n"
            f"  echo 'space: INSUFFICIENT' >&2; exit 1\n"
            f"fi\n"
            f"exec \"{tools['ff']}\" \"$@\"\n"
        )
        os.chmod(ff_full_sd, 0o755)
        tools_full_sd = dict(tools_spy, ff=ff_full_sd)
        log_b12 = len(open(tools["tool_log"]).read())
        res12_e = run_runner(tools_full_sd, r12, "exec", arch12, slot="_a")
        out12_e = res12_e.stdout + res12_e.stderr
        log_a12 = open(tools["tool_log"]).read()[log_b12:]
        check("full /sdcard falls back to /sdcard1 & flashes userdata after umount /data",
              res12_e.returncode == 0 and
              "fallback: insufficient space on /sdcard" in out12_e and
              "/sdcard1/roms/.twrp_extract_" in out12_e and
              "umount /data" in log_a12 and
              open(os.path.join(bn12, "userdata"), "rb").read(len(ud11)) == ud11,
              out12_e.strip()[:300])
        check("fallback cleans /sdcard1 .twrp_extract_*",
              not any(n.startswith(".twrp_extract_") for n in os.listdir(sd12_ext)))

        # Fallback case 2: /sdcard unmounted/missing -> falls back to /sdcard1 cleanly
        r13 = os.path.join(td, "root13")
        bn13 = make_root(r13)
        sd13_ext = os.path.join(r13, "sdcard1", "roms")
        os.makedirs(sd13_ext, exist_ok=True)
        arch13 = os.path.join(sd13_ext, os.path.basename(arch11))
        shutil.copy2(arch11, arch13)
        res13_p = run_runner(tools_spy, r13, "plan", arch13, slot="_a")
        out13_p = res13_p.stdout + res13_p.stderr
        check("unmounted /sdcard falls back cleanly with reason in plan",
              res13_p.returncode == 0 and
              "fallback: /sdcard unmounted or not writable" in out13_p and
              "/sdcard1/roms/.twrp_extract_" in out13_p,
              out13_p.strip()[:250])

        # ---- 10. Source archive directly on /sdcard STILL defers userdata & safety guard when /data still mounted ----
        r14 = os.path.join(td, "root14")
        bn14 = make_root(r14)
        make_file(os.path.join(bn14, "userdata"), 4 * 1024 * 1024, b"\x77")
        sd14_roms = os.path.join(r14, "sdcard", "roms")
        os.makedirs(sd14_roms, exist_ok=True)
        arch14 = os.path.join(sd14_roms, os.path.basename(arch11))
        shutil.copy2(arch11, arch14)
        log_b14 = len(open(tools["tool_log"]).read())
        res14_e = run_runner(tools_spy, r14, "exec", arch14, slot="_a")
        out14_e = res14_e.stdout + res14_e.stderr
        log_a14 = open(tools["tool_log"]).read()[log_b14:]
        check("archive directly on /sdcard still defers userdata cleanly",
              res14_e.returncode == 0 and
              "DEFERRED: userdata wipe/flash (working files are on /sdcard" in out14_e and
              "make_f2fs" not in log_a14 and "umount /data" not in log_a14 and
              open(os.path.join(bn14, "userdata"), "rb").read(65536) == b"\x77" * 65536 and
              os.path.exists(arch14),
              out14_e.strip()[-300:])

        # Busy mount safety check: if /proc/mounts still lists /data after umount, do not force-format
        r15 = os.path.join(td, "root15")
        bn15 = make_root(r15)
        make_file(os.path.join(bn15, "userdata"), 4 * 1024 * 1024, b"\x77")
        os.makedirs(os.path.join(r15, "proc"), exist_ok=True)
        open(os.path.join(r15, "proc", "mounts"), "w").write("/dev/block/sda99 /data f2fs rw 0 0\n")
        os.makedirs(os.path.join(r15, "sdcard"), exist_ok=True)
        sd15_ext = os.path.join(r15, "sdcard1", "roms")
        os.makedirs(sd15_ext, exist_ok=True)
        arch15 = os.path.join(sd15_ext, os.path.basename(arch11))
        shutil.copy2(arch11, arch15)
        log_b15 = len(open(tools["tool_log"]).read())
        res15_e = run_runner(tools_spy, r15, "exec", arch15, slot="_a")
        out15_e = res15_e.stdout + res15_e.stderr
        log_a15 = open(tools["tool_log"]).read()[log_b15:]
        check("busy /data still mounted aborts auto-format safely",
              res15_e.returncode == 0 and
              "/data or /metadata still mounted" in out15_e and
              "make_f2fs" not in log_a15 and
              open(os.path.join(bn15, "userdata"), "rb").read(65536) == b"\x77" * 65536,
              out15_e.strip()[-300:])

    finally:
        if keep:
            print("kept tempdir:", td)
        else:
            shutil.rmtree(td, ignore_errors=True)

    print("\n== Summary ==")
    if FAILS:
        print(f"  {len(FAILS)} check(s) failed: {FAILS}")
        print("RESULT: FAIL")
        return 1
    print("  all checks passed")
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
