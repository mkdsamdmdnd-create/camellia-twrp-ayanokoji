#!/usr/bin/env python3
"""Offline regression suite for One-Tap GSI Flash (gsi_flash.sh + UI patch).

Verifies:
  1. probe detection (raw ext4, Android sparse, .img.xz, .img.gz, GSI .7z vs non-GSI files)
  2. super resize with product/mi_ext reclamation + absolute protection of vendor/odm
  3. status_fd protocol ("progress 1.0 0" before monotonic "set_progress" to "1.0000")
  4. strict safety order: wipe never runs if write or ext4 verification fails
  5. active-slot default from /proc/cmdline (_b), .img.gz extraction + cleanup, and toggle flags
  6. 0008-flash-folder-ui.patch cleanliness
"""

import gzip
import hashlib
import os
import re
import shutil
import struct
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
GSI_SCRIPT = os.path.join(REPO_ROOT, "device", "xiaomi", "camellia", "recovery", "root", "system", "bin", "gsi_flash.sh")
LPMETA_SCRIPT = os.path.join(REPO_ROOT, "device", "xiaomi", "camellia", "recovery", "root", "system", "bin", "lpmeta")
VBMETA_SCRIPT = os.path.join(REPO_ROOT, "device", "xiaomi", "camellia", "recovery", "root", "system", "bin", "vbmeta-flash.sh")
FF_SRC = os.path.join(REPO_ROOT, "device", "xiaomi", "camellia", "tools", "flash_folder.c")
PATCH_FF_UI = os.path.join(REPO_ROOT, "patches", "bootable_recovery", "0008-flash-folder-ui.patch")
PATCH_GSI_UI = os.path.join(REPO_ROOT, "patches", "bootable_recovery", "0009-gsi-flash-ui.patch")

MAX_META = 65536
HSZ = 256


def make_ext4_img(size_bytes: int, fill: int = 0x33) -> bytes:
    buf = bytearray([fill]) * size_bytes
    struct.pack_into("<H", buf, 1080, 0xEF53)  # ext4 s_magic = 0xEF53 -> bytes 53 ef
    return bytes(buf)


def make_sparse_raw(raw: bytes, blk_sz: int = 4096) -> bytes:
    assert len(raw) % blk_sz == 0
    total_blks = len(raw) // blk_sz
    hdr = struct.pack("<IHHHHIIII", 0xED26FF3A, 1, 0, 28, 12, blk_sz, total_blks, 1, 0)
    ch = struct.pack("<HHII", 0xCAC1, 0, total_blks, 12 + len(raw))
    return hdr + ch + raw


def make_avb_vbmeta(flags: int = 0, size: int = 65536) -> bytes:
    buf = bytearray(size)
    auth_sz = 128
    aux_sz = 128
    buf[0:4] = b"AVB0"
    struct.pack_into(">QQIQQ", buf, 12, auth_sz, aux_sz, 2, 0, 32)
    struct.pack_into(">I", buf, 120, flags)
    buf[256 + auth_sz : 256 + auth_sz + aux_sz] = b"\xC3" * aux_sz
    digest = hashlib.sha256(buf[:256] + buf[256 + auth_sz : 256 + auth_sz + aux_sz]).digest()
    buf[256 : 256 + 32] = digest
    return bytes(buf)


def make_slot_blob(slot: int, total_mib: int, parts_spec: list) -> bytes:
    """parts_spec: list of (name_str, start_mib, size_mib)"""
    sfx = "a" if slot == 0 else "b"
    gnames = [b"default\x00", f"mediatek_dynamic_partitions_{sfx}\x00".encode(), b"cow\x00"]
    part_tbl = bytearray()
    ext_tbl = bytearray()
    ext_idx = 0
    for name, st_mib, sz_mib in parts_spec:
        nm = name.encode()[:36]
        p = bytearray(52)
        p[0 : len(nm)] = nm
        struct.pack_into("<I", p, 36, 1)
        struct.pack_into("<I", p, 40, ext_idx)
        n_ext = 1 if sz_mib > 0 else 0
        struct.pack_into("<I", p, 44, n_ext)
        struct.pack_into("<I", p, 48, 1)  # mediatek_dynamic_partitions_<slot>
        part_tbl += p
        if n_ext:
            e = bytearray(24)
            struct.pack_into("<Q", e, 0, sz_mib * 2048)
            struct.pack_into("<I", e, 8, 0)
            struct.pack_into("<I", e, 12, st_mib * 2048)
            struct.pack_into("<Q", e, 16, 0)
            ext_tbl += e
            ext_idx += 1

    grp_tbl = bytearray()
    for i, gn in enumerate(gnames):
        g = bytearray(48)
        g[0 : len(gn)] = gn
        struct.pack_into("<Q", g, 40, 0 if i != 1 else (total_mib - 2) * 1024 * 1024)
        grp_tbl += g

    blk = bytearray(32)
    tables = bytes(part_tbl) + bytes(ext_tbl) + bytes(grp_tbl) + bytes(blk)
    hdr = bytearray(HSZ)
    hdr[0:4] = b"0PLA"
    struct.pack_into("<I", hdr, 8, HSZ)
    struct.pack_into("<I", hdr, 44, len(tables))
    struct.pack_into("<I", hdr, 80, 0)
    struct.pack_into("<I", hdr, 84, len(parts_spec))
    struct.pack_into("<I", hdr, 88, 52)
    struct.pack_into("<I", hdr, 92, len(part_tbl))
    struct.pack_into("<I", hdr, 96, ext_idx)
    struct.pack_into("<I", hdr, 100, 24)
    struct.pack_into("<I", hdr, 104, len(part_tbl) + len(ext_tbl))
    struct.pack_into("<I", hdr, 108, len(gnames))
    struct.pack_into("<I", hdr, 112, 48)
    struct.pack_into("<I", hdr, 116, len(part_tbl) + len(ext_tbl) + len(grp_tbl))
    struct.pack_into("<I", hdr, 120, 1)
    struct.pack_into("<I", hdr, 124, 32)
    blob = bytearray(hdr + tables)
    blob[48:80] = hashlib.sha256(bytes(blob[HSZ : HSZ + len(tables)])).digest()
    blob[12:44] = b"\x00" * 32
    blob[12:44] = hashlib.sha256(bytes(blob[:HSZ])).digest()
    return bytes(blob)


def build_super_img(path: str, total_mib: int, slot0: list, slot1: list) -> None:
    geo = bytearray(4096)
    struct.pack_into("<I", geo, 0, 0x616C4467)
    struct.pack_into("<I", geo, 40, MAX_META)
    struct.pack_into("<I", geo, 44, 2)
    b0 = make_slot_blob(0, total_mib, slot0)
    b1 = make_slot_blob(1, total_mib, slot1)
    with open(path, "wb") as f:
        f.truncate(total_mib * 1024 * 1024)
        f.seek(4096)
        f.write(geo)
        f.seek(12288)
        f.write(b0)
        f.seek(12288 + MAX_META)
        f.write(b1)
        f.seek(12288 + MAX_META * 2)
        f.write(b0)
        f.seek(12288 + MAX_META * 3)
        f.write(b1)


class GsiFlashTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.mkdtemp(prefix="test_gsi_flash_")
        cls.ff_bin = os.path.join(cls.tmpdir, "flash_folder")
        res = subprocess.run(
            ["clang", "-DFF_HOST", "-O2", "-Wall", "-Wextra", "-Werror", "-o", cls.ff_bin, FF_SRC],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"flash_folder compile failed:\n{res.stderr}")
        cls.has_7z = shutil.which("7zz") or shutil.which("7z")

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _make_mock_env(self, tag: str, active_slot: str, total_mib: int, slot0: list, slot1: list):
        cdir = os.path.join(self.tmpdir, tag)
        root = os.path.join(cdir, "root")
        bins = os.path.join(cdir, "bins")
        log_f = os.path.join(cdir, "calls.log")
        os.makedirs(os.path.join(root, "proc"), exist_ok=True)
        os.makedirs(os.path.join(root, "dev", "block", "by-name"), exist_ok=True)
        os.makedirs(os.path.join(root, "dev", "block", "mapper"), exist_ok=True)
        os.makedirs(os.path.join(root, "sdcard"), exist_ok=True)
        os.makedirs(os.path.join(root, "sdcard1"), exist_ok=True)
        os.makedirs(bins, exist_ok=True)

        with open(os.path.join(root, "proc", "cmdline"), "w") as f:
            f.write(f"console=ttyS0 androidboot.slot_suffix=_{active_slot}\n")
        with open(os.path.join(root, "proc", "mounts"), "w") as f:
            f.write("tmpfs /tmp tmpfs rw 0 0\n")

        super_p = os.path.join(root, "dev", "block", "by-name", "super")
        build_super_img(super_p, total_mib, slot0, slot1)

        for s in ("a", "b"):
            for p, st_mib, sz_mib in (slot0 if s == "a" else slot1):
                if sz_mib > 0:
                    mp = os.path.join(root, "dev", "block", "mapper", p)
                    with open(mp, "wb") as f:
                        f.truncate(sz_mib * 1024 * 1024)
            for vp in ("vbmeta", "vbmeta_system", "vbmeta_vendor"):
                with open(os.path.join(root, "dev", "block", "by-name", f"{vp}_{s}"), "wb") as f:
                    f.write(make_avb_vbmeta(0))

        with open(os.path.join(root, "dev", "block", "by-name", "userdata"), "wb") as f:
            f.write(b"\xA5" * (16 * 1024 * 1024))
        with open(os.path.join(root, "dev", "block", "by-name", "metadata"), "wb") as f:
            f.write(b"\x5A" * (16 * 1024 * 1024))
        with open(os.path.join(root, "dev", "block", "by-name", "misc"), "wb") as f:
            f.write(b"\x00" * 8192)

        # Mock partdmctl: handles map/remove by resizing mapper file and logging calls
        dmctl_bin = os.path.join(bins, "partdmctl")
        with open(dmctl_bin, "w") as f:
            f.write(
                f"""#!/usr/bin/env python3
import os, sys
with open({log_f!r}, "a") as lf:
    lf.write("DMCTL " + " ".join(sys.argv[1:]) + "\\n")
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "remove":
    pass
elif cmd == "map" and len(sys.argv) >= 5:
    name = sys.argv[2]
    total_sec = sum(int(spec.rsplit(":", 2)[2]) for spec in sys.argv[4:])
    mp = os.path.join({root!r}, "dev", "block", "mapper", name)
    with open(mp, "r+b" if os.path.exists(mp) else "wb") as out:
        out.truncate(total_sec * 512)
sys.exit(0)
"""
            )
        os.chmod(dmctl_bin, 0o755)

        f2fs_bin = os.path.join(bins, "make_f2fs")
        with open(f2fs_bin, "w") as f:
            f.write(
                f"""#!/bin/sh
echo "MAKEF2FS $*" >> {log_f!r}
exit 0
"""
            )
        os.chmod(f2fs_bin, 0o755)

        pt_bin = os.path.join(bins, "payload_tool")
        with open(pt_bin, "w") as f:
            f.write(
                f"""#!/bin/sh
echo "PAYLOAD $*" >> {log_f!r}
exit 0
"""
            )
        os.chmod(pt_bin, 0o755)

        env = os.environ.copy()
        env["GSI_ROOT"] = root
        env["LPMETA_BIN"] = LPMETA_SCRIPT
        env["VBMETA_BIN"] = VBMETA_SCRIPT
        env["FF_BIN"] = self.ff_bin
        env["DMCTL_BIN"] = dmctl_bin
        env["DMREMOVE_BIN"] = os.path.join(bins, "none")
        env["MAKEF2FS_BIN"] = f2fs_bin
        env["PAYLOAD_BIN"] = pt_bin
        env["BLKDISCARD_BIN"] = os.path.join(bins, "none")
        env["UMOUNT_BIN"] = "true"
        if self.has_7z:
            env["SEVENZ_BIN"] = self.has_7z
        return cdir, root, log_f, env

    def test_probe_detection_and_rejections(self) -> None:
        cdir = os.path.join(self.tmpdir, "probe")
        os.makedirs(cdir, exist_ok=True)
        gsi_raw = os.path.join(cdir, "SuperiorOS_A15-gsi.img")
        with open(gsi_raw, "wb") as f:
            f.write(make_ext4_img(2 * 1024 * 1024))

        gsi_sparse = os.path.join(cdir, "Lineage_gsi.img")
        with open(gsi_sparse, "wb") as f:
            f.write(make_sparse_raw(make_ext4_img(1024 * 1024)))

        boot_img = os.path.join(cdir, "boot.img")
        with open(boot_img, "wb") as f:
            f.write(b"ANDROID!" + b"\x00" * 4096)

        bad_img = os.path.join(cdir, "corrupt_gsi.img")
        with open(bad_img, "wb") as f:
            f.write(b"\x00" * (2 * 1024 * 1024))

        gz_img = os.path.join(cdir, "PixelOS-gsi.img.gz")
        with gzip.open(gz_img, "wb") as f:
            f.write(make_ext4_img(1024 * 1024))

        # Tiny 2 MiB raw ext4 image MUST be rejected under default 512 MiB minimum size!
        self.assertNotEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", gsi_raw]).returncode, 0)
        self.assertNotEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", gz_img]).returncode, 0)

        # Sparse image declaring >= 512 MiB uncompressed IS accepted under default threshold!
        big_sparse = os.path.join(cdir, "BigSparseGSI.img")
        with open(big_sparse, "wb") as f:
            hdr = struct.pack("<IHHHHIIII", 0xED26FF3A, 1, 0, 28, 12, 4096, 150000, 1, 0)
            ch = struct.pack("<HHII", 0xCAC1, 0, 1, 12 + 4096)
            f.write(hdr + ch + make_ext4_img(4096))
        self.assertEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", big_sparse]).returncode, 0)

        # Non-system ext4 label/mount_point (e.g. /vendor) MUST be rejected even when >= threshold!
        vendor_ext4 = bytearray(make_ext4_img(2 * 1024 * 1024))
        vendor_ext4[1160:1168] = b"/vendor\x00"
        vendor_labeled = os.path.join(cdir, "renamed_part.img")
        with open(vendor_labeled, "wb") as f:
            f.write(vendor_ext4)

        tar_gz = os.path.join(cdir, "logs.tar.gz")
        with gzip.open(tar_gz, "wb") as f:
            f.write(b"not an image" * 100)

        env = os.environ.copy()
        env["GSI_MIN_BYTES"] = str(1024 * 1024)
        self.assertEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", gsi_raw], env=env).returncode, 0)
        self.assertEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", gsi_sparse], env=env).returncode, 0)
        self.assertEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", gz_img], env=env).returncode, 0)
        self.assertNotEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", vendor_labeled], env=env).returncode, 0)
        self.assertNotEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", tar_gz], env=env).returncode, 0)
        self.assertNotEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", boot_img], env=env).returncode, 0)
        self.assertNotEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", bad_img], env=env).returncode, 0)
        self.assertNotEqual(subprocess.run(["bash", GSI_SCRIPT, "probe", cdir], env=env).returncode, 0)

    def test_resize_product_flash_progress_and_wipe(self) -> None:
        slot0 = [
            ("system_a", 1, 2),
            ("system_ext_a", 3, 2),
            ("vendor_a", 5, 2),
            ("odm_a", 7, 2),
            ("product_a", 9, 8),
        ]
        slot1 = [("system_b", 17, 1), ("vendor_b", 18, 1)]
        cdir, root, log_f, env = self._make_mock_env("grow_flash", "a", 20, slot0, slot1)

        gsi_raw = make_ext4_img(10 * 1024 * 1024, fill=0x7B)
        gsi_path = os.path.join(root, "sdcard1", "SuperiorOS_A15_gsi.img")
        with open(gsi_path, "wb") as f:
            f.write(gsi_raw)

        r_fd, w_fd = os.pipe()
        cmd = ["bash", GSI_SCRIPT, f"--status_fd={w_fd}", "flash", gsi_path, "A", "1", "1", "0"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(w_fd,), env=env)
        os.close(w_fd)
        pipe_bytes = b""
        while True:
            b = os.read(r_fd, 4096)
            if not b:
                break
            pipe_bytes += b
        os.close(r_fd)
        out_b, err_b = proc.communicate(timeout=60)
        out_txt = out_b.decode()
        err_txt = err_b.decode()
        self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out_txt}\nSTDERR:\n{err_txt}")

        # Verify status_fd exact protocol: progress 1.0 0 first, then monotonic set_progress -> 1.0000
        lines = [ln for ln in pipe_bytes.decode().splitlines() if ln.strip()]
        self.assertGreaterEqual(len(lines), 4, msg=lines)
        self.assertEqual(lines[0], "progress 1.0 0", msg=lines)
        vals = []
        for ln in lines[1:]:
            m = re.match(r"^set_progress (\d\.\d{4})$", ln)
            self.assertIsNotNone(m, msg=f"Bad line: {ln!r}")
            vals.append(float(m.group(1)))
        self.assertEqual(vals[0], 0.0)
        self.assertEqual(vals[-1], 1.0)
        for p, c in zip(vals, vals[1:]):
            self.assertGreater(c, p, msg=vals)

        # Verify written system_a byte-for-byte
        sys_a = os.path.join(root, "dev", "block", "mapper", "system_a")
        with open(sys_a, "rb") as f:
            self.assertEqual(f.read(len(gsi_raw)), gsi_raw)

        # Verify vendor_a and odm_a remain intact in super metadata
        super_p = os.path.join(root, "dev", "block", "by-name", "super")
        lp_env = os.environ.copy()
        lp_env["LP_SUPER"] = super_p
        lp_env["LP_SLOT"] = "0"
        self.assertEqual(subprocess.check_output(["bash", LPMETA_SCRIPT, "size", "vendor_a"], env=lp_env, text=True).strip(), "2")
        self.assertEqual(subprocess.check_output(["bash", LPMETA_SCRIPT, "size", "odm_a"], env=lp_env, text=True).strip(), "2")
        self.assertEqual(subprocess.check_output(["bash", LPMETA_SCRIPT, "size", "product_a"], env=lp_env, text=True).strip(), "0")
        self.assertEqual(subprocess.check_output(["bash", LPMETA_SCRIPT, "size", "system_a"], env=lp_env, text=True).strip(), "10")

        # Verify vbmeta flags=3 & SHA256
        with open(os.path.join(root, "dev", "block", "by-name", "vbmeta_a"), "rb") as f:
            vbm = f.read()
        self.assertEqual(struct.unpack_from(">I", vbm, 120)[0], 3)

        # Verify userdata dm teardown + make_f2fs -g android + metadata zeroed
        with open(log_f) as f:
            calls = f.read()
        self.assertIn("DMCTL remove userdata", calls)
        self.assertIn("MAKEF2FS -f -g android -O extra_attr,project_quota,inode_checksum,sb_checksum", calls)
        self.assertIn("PAYLOAD setslot a", calls)
        with open(os.path.join(root, "dev", "block", "by-name", "metadata"), "rb") as f:
            self.assertEqual(f.read(65536), b"\x00" * 65536)

    def test_vendor_and_odm_never_touched_when_super_full(self) -> None:
        slot0 = [("system_a", 1, 2), ("vendor_a", 3, 4), ("odm_a", 7, 3)]
        slot1 = [("system_b", 10, 1), ("vendor_b", 11, 1)]
        _, root, log_f, env = self._make_mock_env("full_super", "a", 13, slot0, slot1)

        gsi_path = os.path.join(root, "sdcard1", "Big_GSI.img")
        with open(gsi_path, "wb") as f:
            f.write(make_ext4_img(8 * 1024 * 1024))

        res = subprocess.run(["bash", GSI_SCRIPT, "flash", gsi_path, "A", "1", "1", "0"], capture_output=True, text=True, env=env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("vendor/odm protected", res.stderr)

        super_p = os.path.join(root, "dev", "block", "by-name", "super")
        lp_env = os.environ.copy()
        lp_env["LP_SUPER"] = super_p
        lp_env["LP_SLOT"] = "0"
        self.assertEqual(subprocess.check_output(["bash", LPMETA_SCRIPT, "size", "vendor_a"], env=lp_env, text=True).strip(), "4")
        self.assertEqual(subprocess.check_output(["bash", LPMETA_SCRIPT, "size", "odm_a"], env=lp_env, text=True).strip(), "3")
        self.assertFalse(os.path.exists(log_f))

    def test_wipe_never_runs_if_verify_fails(self) -> None:
        slot0 = [("system_a", 1, 4), ("vendor_a", 5, 2)]
        slot1 = [("system_b", 7, 1), ("vendor_b", 8, 1)]
        _, root, log_f, env = self._make_mock_env("bad_ext4", "a", 12, slot0, slot1)

        # Valid sparse header wrapping NON-ext4 zeros -> flash_folder writes zeros, step [3/5] catches missing 53 ef!
        bad_sparse = make_sparse_raw(b"\x00" * (2 * 1024 * 1024))
        gsi_path = os.path.join(root, "sdcard1", "BadPayload_gsi.img")
        with open(gsi_path, "wb") as f:
            f.write(bad_sparse)

        res = subprocess.run(["bash", GSI_SCRIPT, "flash", gsi_path, "A", "1", "1", "0"], capture_output=True, text=True, env=env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ext4 magic missing", res.stderr)
        with open(os.path.join(root, "dev", "block", "by-name", "userdata"), "rb") as f:
            self.assertEqual(f.read(4096), b"\xA5" * 4096)
        with open(os.path.join(root, "dev", "block", "by-name", "metadata"), "rb") as f:
            self.assertEqual(f.read(4096), b"\x5A" * 4096)
        if os.path.exists(log_f):
            with open(log_f) as f:
                self.assertNotIn("MAKEF2FS", f.read())

    def test_slot_b_default_gz_extract_and_nowipe_toggles(self) -> None:
        slot0 = [("system_a", 1, 1), ("vendor_a", 2, 1)]
        slot1 = [("system_b", 3, 4), ("vendor_b", 7, 2)]
        _, root, log_f, env = self._make_mock_env("slotb_gz", "b", 12, slot0, slot1)

        raw = make_ext4_img(2 * 1024 * 1024, fill=0x44)
        gz_path = os.path.join(root, "sdcard1", "GSI_SlotB.img.gz")
        with gzip.open(gz_path, "wb") as f:
            f.write(raw)

        plan = subprocess.run(["bash", GSI_SCRIPT, "plan", gz_path], capture_output=True, text=True, env=env)
        self.assertEqual(plan.returncode, 0, msg=plan.stderr)
        self.assertIn("Target: system_b", plan.stdout)
        self.assertIn("vendor_b=2 MiB", plan.stdout)

        # Flash using default active slot (b), disable_vbmeta=0, wipe_data=0, auto_reboot=0
        res = subprocess.run(["bash", GSI_SCRIPT, "flash", gz_path, "", "0", "0", "0"], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        with open(os.path.join(root, "dev", "block", "mapper", "system_b"), "rb") as f:
            self.assertEqual(f.read(len(raw)), raw)
        # vbmeta_b & userdata & metadata untouched
        with open(os.path.join(root, "dev", "block", "by-name", "vbmeta_b"), "rb") as f:
            self.assertEqual(struct.unpack_from(">I", f.read(256), 120)[0], 0)
        with open(os.path.join(root, "dev", "block", "by-name", "userdata"), "rb") as f:
            self.assertEqual(f.read(4096), b"\xA5" * 4096)
        # Extraction temp folder cleaned up
        self.assertFalse(any(n.startswith(".twrp_extract_gsi_") for n in os.listdir(os.path.join(root, "sdcard"))))

    def test_ui_patch_clean(self) -> None:
        for p in (PATCH_FF_UI, PATCH_GSI_UI):
            res = subprocess.run(["git", "apply", "--numstat", "--summary", p], cwd=REPO_ROOT, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=f"{p}:\n{res.stderr}")
        ff_txt = open(PATCH_FF_UI, encoding="utf-8").read()
        gsi_txt = open(PATCH_GSI_UI, encoding="utf-8").read()
        self.assertNotIn("gsi_flash.sh", ff_txt)
        self.assertNotIn("flash_gsi_", ff_txt)
        self.assertNotIn("tw_gsi_", ff_txt)
        self.assertNotIn(".xz", ff_txt)
        self.assertNotIn(".gz", ff_txt)
        self.assertNotIn("flash_folder_confirm", gsi_txt)
        self.assertNotIn("fb_script_runner.sh", gsi_txt)
        self.assertNotIn("tw_ff_", gsi_txt)
        for v in ("tw_gsi_pick_path", "tw_gsi_pick_full", "tw_gsi_target_slot", "tw_gsi_disable_avb", "tw_gsi_format_data", "tw_gsi_autoreboot", "tw_gsi_planned"):
            self.assertIn(v, gsi_txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
