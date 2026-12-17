#!/usr/bin/env python3
"""Offline test for the flash_folder C backend.

Builds the portable host version (-DFF_HOST) and runs it against a temporary
block-device tree made of regular files:

  * raw images (boot.img, DPM.img) are written byte-for-byte
  * an Android sparse super.img is unsparsed (RAW + FILL + DONT_CARE)
  * vbmeta.img gets AVB flags |= 3
  * userdata.img and unknown.img are skipped
  * a folder with super.img + system.img is blocked
  * an image larger than its target is refused
  * logical partitions resolve through /dev/block/mapper
  * the verbose log shows several worker IDs writing the large super.img

Usage: python3 tools/test_flash_folder.py [--keep]
"""
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "device", "xiaomi", "camellia", "tools", "flash_folder.c")

BLK = 4096
FAILS = []


def check(name, ok, detail=""):
    print(("[PASS] " if ok else "[FAIL] ") + name + ((" - " + detail) if detail else ""))
    if not ok:
        FAILS.append(name)
    return ok


def run(args):
    p = subprocess.run(args, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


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
    """Sparse image: 8 MiB RAW, 32 MiB FILL, 8 MiB DONT_CARE, 32 MiB RAW,
    32 MiB zero FILL, 8 MiB RAW.  Expanded size 120 MiB."""
    chunks = [
        (0xCAC1, 2048, bytes([0x11]) * (2048 * BLK)),
        (0xCAC2, 8192, struct.pack("<I", 0xABABABAB)),
        (0xCAC3, 2048, b""),
        (0xCAC1, 8192, bytes([0x22]) * (8192 * BLK)),
        (0xCAC2, 8192, struct.pack("<I", 0)),
        (0xCAC1, 2048, bytes([0x33]) * (2048 * BLK)),
    ]
    total_blks = sum(c[1] for c in chunks)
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
    """384-byte vbmeta with SHA256_RSA2048 (alg=2), 64-byte auth and 64-byte
    aux blocks.  The expected header hash is sha256(hdr[0:256] + aux)."""
    hdr = bytearray(256)
    hdr[0:4] = b"AVB0"
    struct.pack_into(">Q", hdr, 12, 64)   # authentication block size
    struct.pack_into(">Q", hdr, 20, 64)   # auxiliary data block size
    struct.pack_into(">I", hdr, 28, 2)    # algorithm: SHA256_RSA2048
    struct.pack_into(">Q", hdr, 32, 0)    # hash offset in the auth block
    struct.pack_into(">Q", hdr, 40, 32)   # hash size
    struct.pack_into(">I", hdr, 120, 0)   # flags
    auth = bytearray(64)
    auth[0:32] = b"\xAA" * 32
    aux = bytearray(64)
    aux[0:8] = b"TESTAUX1"
    with open(path, "wb") as f:
        f.write(hdr + auth + aux)
    return bytes(hdr), bytes(aux)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def main():
    keep = "--keep" in sys.argv
    tmp = tempfile.mkdtemp(prefix="flash_folder_test_")
    try:
        cc = os.environ.get("CC", "cc")
        extra_cflags = os.environ.get("FF_CFLAGS", "").split()
        binpath = os.path.join(tmp, "flash_folder")
        subprocess.run([cc, "-DFF_HOST", "-O2", "-Wall", "-Wextra", "-Werror",
                        "-pthread", *extra_cflags, "-o", binpath, SRC], check=True)

        root = os.path.join(tmp, "root")
        byname = os.path.join(root, "dev", "block", "by-name")
        mapper = os.path.join(root, "dev", "block", "mapper")
        os.makedirs(byname)
        os.makedirs(mapper)

        # Targets.  super is 120 MiB; its DONT_CARE region starts at 40 MiB.
        make_file(os.path.join(byname, "boot_a"), 1 << 20)
        make_file(os.path.join(byname, "dpm_a"), 512 << 10)
        make_file(os.path.join(byname, "vbmeta_a"), 4096)
        make_file(os.path.join(byname, "super"), 120 << 20)
        with open(os.path.join(byname, "super"), "r+b") as f:
            f.seek(40 << 20)
            f.write(b"\xEE" * (8 << 20))
        make_file(os.path.join(byname, "userdata_a"), 4096)
        make_file(os.path.join(byname, "big_a"), 1 << 20)
        make_file(os.path.join(mapper, "system_a"), 2 << 20)
        make_file(os.path.join(mapper, "vendor_a"), 2 << 20)

        imgs = os.path.join(tmp, "imgs")
        os.makedirs(imgs)
        boot = os.urandom(1 << 20)
        dpm = os.urandom(512 << 10)
        with open(os.path.join(imgs, "boot.img"), "wb") as f:
            f.write(boot)
        with open(os.path.join(imgs, "DPM.img"), "wb") as f:
            f.write(dpm)
        vb_hdr, vb_aux = make_vbmeta(os.path.join(imgs, "vbmeta.img"))
        chunks, total = make_sparse(os.path.join(imgs, "super.img"))
        with open(os.path.join(imgs, "userdata.img"), "wb") as f:
            f.write(os.urandom(4096))
        with open(os.path.join(imgs, "unknown.img"), "wb") as f:
            f.write(os.urandom(4096))

        # ---- scan ----
        rc, out = run([binpath, "scan", "--root", root, "--slot", "_a", imgs])
        check("scan exits 0", rc == 0, f"rc={rc}")
        check("scan maps boot.img -> boot_a", "boot.img -> " in out and "boot_a" in out)
        check("scan maps DPM.img -> dpm_a (lowercase fallback)",
              "DPM.img -> " in out and "dpm_a" in out)
        check("scan maps super.img -> super", "super.img -> " in out and "/super" in out)
        check("scan marks vbmeta for verification disable",
              "vbmeta.img -> " in out and "disable verification" in out)
        check("scan skips userdata.img", "SKIPPED userdata.img" in out)
        check("scan skips unknown.img", "SKIPPED unknown.img" in out)
        check("scan reports the matched total", "matched: 4 images" in out, out.strip().splitlines()[-1])

        # ---- flash ----
        rc, out = run([binpath, "flash", "--root", root, "--slot", "_a",
                       "--verbose", imgs])
        check("flash exits 0", rc == 0, f"rc={rc}\n{out[-800:]}")
        check("flash writes boot.img byte-for-byte",
              read(os.path.join(byname, "boot_a")) == boot)
        check("flash writes DPM.img byte-for-byte",
              read(os.path.join(byname, "dpm_a")) == dpm)
        check("flash unsparses super.img byte-for-byte",
              read(os.path.join(byname, "super")) == expected_sparse(chunks, total))
        vb = read(os.path.join(byname, "vbmeta_a"))
        flags = struct.unpack_from(">I", vb, 120)[0]
        check("flash patches vbmeta flags |= 3", (flags & 3) == 3, f"flags={flags}")
        import hashlib
        want_hash = hashlib.sha256(vb_hdr[:120] + struct.pack(">I", flags) + vb_hdr[124:256] + vb_aux).digest()
        check("flash recomputes the AVB header hash", vb[256:288] == want_hash)
        check("flash leaves userdata.img untouched",
              read(os.path.join(byname, "userdata_a")) == b"\x00" * 4096)
        check("flash does not create an unknown target",
              not os.path.exists(os.path.join(byname, "unknown_a")))

        workers = {int(x) for x in re.findall(r"worker=(\d+) job=super\.img", out)}
        check("large super.img is written by several workers",
              len(workers) >= 2, f"workers={sorted(workers)}")
        check("flash reports per-image status", "super.img: " in out and "boot.img: " in out and "MiB/s" in out)
        check("flash reports total elapsed time and speed", "done: 4 images" in out and "MiB/s)" in out.splitlines()[-1])

        # ---- pointing at one file resolves its parent folder ----
        viafile = os.path.join(tmp, "viafile")
        os.makedirs(viafile)
        for n in ("boot.img", "DPM.img", "vbmeta.img", "super.img",
                  "userdata.img", "unknown.img"):
            shutil.copy2(os.path.join(imgs, n), os.path.join(viafile, n))
        # reset targets so the sparse DONT_CARE region is 0xEE again
        make_file(os.path.join(byname, "boot_a"), 1 << 20)
        make_file(os.path.join(byname, "dpm_a"), 512 << 10)
        make_file(os.path.join(byname, "vbmeta_a"), 4096)
        make_file(os.path.join(byname, "super"), 120 << 20)
        with open(os.path.join(byname, "super"), "r+b") as f:
            f.seek(40 << 20)
            f.write(b"\xEE" * (8 << 20))

        sel = os.path.join(viafile, "boot.img")
        rc, out = run([binpath, "scan", "--root", root, "--slot", "_a", sel])
        first = out.splitlines()[0] if out else ""
        check("file input resolves its parent folder",
              f"Folder: {viafile} (selected via boot.img)" in out, first)
        check("file input scan maps every image in the folder",
              all(x in out for x in ("boot.img -> ", "DPM.img -> ",
                                     "vbmeta.img -> ", "super.img -> ")))
        rc, out = run([binpath, "flash", "--root", root, "--slot", "_a", sel])
        check("file input flash flashes all images in the folder",
              rc == 0 and "done: 4 images" in out and
              f"Folder: {viafile}" in out, f"rc={rc}")
        check("file input boot.img byte-for-byte",
              read(os.path.join(byname, "boot_a")) == boot)
        check("file input DPM.img byte-for-byte",
              read(os.path.join(byname, "dpm_a")) == dpm)
        check("file input super.img unsparsed byte-for-byte",
              read(os.path.join(byname, "super")) == expected_sparse(chunks, total))
        vb2 = read(os.path.join(byname, "vbmeta_a"))
        check("file input vbmeta flags |= 3",
              (struct.unpack_from(">I", vb2, 120)[0] & 3) == 3)

        # ---- conflict: super.img + system.img ----
        conflict = os.path.join(tmp, "conflict")
        os.makedirs(conflict)
        with open(os.path.join(conflict, "super.img"), "wb") as f:
            f.write(os.urandom(4 << 20))
        with open(os.path.join(conflict, "system.img"), "wb") as f:
            f.write(os.urandom(1 << 20))
        before = read(os.path.join(byname, "super"))
        rc, out = run([binpath, "flash", "--root", root, "--slot", "_a", conflict])
        check("conflict folder is blocked", rc != 0 and "blocked" in out.lower(), f"rc={rc}")
        check("conflict folder writes nothing",
              read(os.path.join(byname, "super")) == before)

        # ---- bounds: image larger than target ----
        bounds = os.path.join(tmp, "bounds")
        os.makedirs(bounds)
        with open(os.path.join(bounds, "big.img"), "wb") as f:
            f.write(os.urandom(2 << 20))
        rc, out = run([binpath, "scan", "--root", root, "--slot", "_a", bounds])
        check("oversized image is skipped", "SKIPPED big.img" in out and "too small" in out)
        rc, out = run([binpath, "flash", "--root", root, "--slot", "_a", bounds])
        check("oversized image is not flashed", rc != 0)

        # ---- logical partitions through mapper ----
        logical = os.path.join(tmp, "logical")
        os.makedirs(logical)
        system = os.urandom(1 << 20)
        vendor = os.urandom(1 << 20)
        with open(os.path.join(logical, "system.img"), "wb") as f:
            f.write(system)
        with open(os.path.join(logical, "vendor.img"), "wb") as f:
            f.write(vendor)
        rc, out = run([binpath, "flash", "--root", root, "--slot", "_a", logical])
        check("logical partitions flash through mapper", rc == 0, f"rc={rc}")
        check("system.img lands in mapper/system_a",
              read(os.path.join(mapper, "system_a"))[:len(system)] == system)
        check("vendor.img lands in mapper/vendor_a",
              read(os.path.join(mapper, "vendor_a"))[:len(vendor)] == vendor)

        # ---- non-4MiB partial/edge chunk size ----
        edge_dir = os.path.join(tmp, "edge")
        os.makedirs(edge_dir)
        edge_sz = 5 * 1024 * 1024 + 12345
        edge_data = os.urandom(edge_sz)
        edge_tgt = os.path.join(byname, "edge_a")
        make_file(edge_tgt, edge_sz + 8192, b"\xCC")
        with open(os.path.join(edge_dir, "edge.img"), "wb") as f:
            f.write(edge_data)
        rc, out = run([binpath, "flash", "--root", root, "--slot", "_a", edge_dir])
        check("edge partial chunk flash exits 0", rc == 0, f"rc={rc}")
        check("edge partial chunk written byte-for-byte",
              read(edge_tgt)[:edge_sz] == edge_data and read(edge_tgt)[edge_sz:] == b"\xCC" * 8192)

        # ---- corrupted sparse images must fail safely before writing ----
        for bad_kind, bad_blob in (
            ("bad_major_ver", struct.pack("<IHHHHIIII", 0xED26FF3A, 2, 0, 28, 12, BLK, 1, 1, 0)),
            ("zero_total_sz_loop", struct.pack("<IHHHHIIII", 0xED26FF3A, 1, 0, 28, 12, BLK, 1, 1, 0) + struct.pack("<HHII", 0xCAC3, 0, 1, 0)),
            ("trunc_raw_chunk", struct.pack("<IHHHHIIII", 0xED26FF3A, 1, 0, 28, 12, BLK, 2, 1, 0) + struct.pack("<HHII", 0xCAC1, 0, 2, 12 + BLK)),
        ):
            bdir = os.path.join(tmp, f"bad_{bad_kind}")
            os.makedirs(bdir)
            with open(os.path.join(bdir, "super.img"), "wb") as f:
                f.write(bad_blob)
            sup_before = read(os.path.join(byname, "super"))[:4096]
            rc, out = run([binpath, "flash", "--root", root, "--slot", "_a", bdir])
            check(f"corrupt sparse ({bad_kind}) refused", rc != 0 and "bad sparse image" in out, f"rc={rc}")
            check(f"corrupt sparse ({bad_kind}) writes nothing", read(os.path.join(byname, "super"))[:4096] == sup_before)

        # ---- read-only target device rejection ----
        ro_dir = os.path.join(tmp, "ro_test")
        os.makedirs(ro_dir)
        ro_tgt = os.path.join(byname, "rotest_a")
        make_file(ro_tgt, 65536, b"\x77")
        os.chmod(ro_tgt, 0o444)
        with open(os.path.join(ro_dir, "rotest.img"), "wb") as f:
            f.write(os.urandom(32768))
        try:
            rc, out = run([binpath, "scan", "--root", root, "--slot", "_a", ro_dir])
            check("read-only target skipped in scan", "target is read-only" in out, out.strip())
            rc, out = run([binpath, "flash", "--root", root, "--slot", "_a", ro_dir])
            check("read-only target refused in flash", rc != 0, f"rc={rc}")
            check("read-only target untouched", read(ro_tgt) == b"\x77" * 65536)
        finally:
            os.chmod(ro_tgt, 0o644)

        print("\n== Summary ==")
        if FAILS:
            print(f"  {len(FAILS)} failed: " + ", ".join(FAILS))
            print("RESULT: FAIL")
            return 1
        print("  all checks passed")
        print("RESULT: PASS")
        return 0
    finally:
        if keep:
            print(f"kept {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
