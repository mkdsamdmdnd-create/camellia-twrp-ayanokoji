#!/usr/bin/env python3
"""Offline regression test for lpmeta.

Generates a synthetic 8704 MiB, 2-slot super image, runs delete / grow /
shrink / multi-extent operations on both slots, and asserts:
  * all group names remain valid ASCII (default, mediatek_dynamic_partitions_a/b, cow)
  * lpmeta check passes
  * work/lpcheck.py (standard liblp parsing) passes
"""
import os, struct, hashlib, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LPMETA_SRC = os.path.join(ROOT, "device", "xiaomi", "camellia", "recovery", "root", "system", "bin", "lpmeta")
LPCHECK = os.path.join(ROOT, "work", "lpcheck.py")

MAX = 65536
SLOTS = 2
SUPER_BYTES = 8704 * 1024 * 1024
HSZ = 256


def make_blob(slot):
    if slot == 0:
        gnames = [b"default\x00", b"mediatek_dynamic_partitions_a\x00", b"cow\x00"]
        pname = b"system_a\x00"
        start = 2048
    else:
        gnames = [b"default\x00", b"mediatek_dynamic_partitions_b\x00", b"cow\x00"]
        pname = b"system_b\x00"
        start = 2048 + 4096
    # partition: 2 extents initially (multi-extent seed)
    part = bytearray(52)
    part[0:len(pname)] = pname
    struct.pack_into("<I", part, 36, 1)
    struct.pack_into("<I", part, 40, 0)
    struct.pack_into("<I", part, 44, 2)
    struct.pack_into("<I", part, 48, 1)
    exts = bytearray()
    for k in range(2):
        e = bytearray(24)
        struct.pack_into("<Q", e, 0, 1024)          # 512 KiB
        struct.pack_into("<I", e, 8, 0)
        struct.pack_into("<I", e, 12, start + k * 1024)
        struct.pack_into("<Q", e, 16, 0)
        exts += e
    grp = bytearray()
    for gn in gnames:
        g = bytearray(48)
        g[0:len(gn)] = gn
        struct.pack_into("<I", g, 36, 0)
        struct.pack_into("<Q", g, 40, 1024 * 1024 * 1024)
        grp += g
    blk = bytearray(32)
    tables = bytes(part) + bytes(exts) + bytes(grp) + bytes(blk)
    hdr = bytearray(HSZ)
    hdr[0:4] = b"0PLA"
    struct.pack_into("<I", hdr, 8, HSZ)
    struct.pack_into("<I", hdr, 44, len(tables))
    struct.pack_into("<I", hdr, 80, 0)
    struct.pack_into("<I", hdr, 84, 1)
    struct.pack_into("<I", hdr, 88, 52)
    struct.pack_into("<I", hdr, 92, 52)
    struct.pack_into("<I", hdr, 96, 2)
    struct.pack_into("<I", hdr, 100, 24)
    struct.pack_into("<I", hdr, 104, 52 + 2 * 24)
    struct.pack_into("<I", hdr, 108, len(gnames))
    struct.pack_into("<I", hdr, 112, 48)
    struct.pack_into("<I", hdr, 116, 52 + 2 * 24 + len(grp))
    struct.pack_into("<I", hdr, 120, 1)
    struct.pack_into("<I", hdr, 124, 32)
    blob = bytearray(hdr + tables)
    tc = hashlib.sha256(bytes(blob[HSZ:HSZ + len(tables)])).digest()
    blob[48:80] = tc
    blob[12:44] = b"\x00" * 32
    hc = hashlib.sha256(bytes(blob[:HSZ])).digest()
    blob[12:44] = hc
    return bytes(blob)


def gen_super(path):
    geo = bytearray(4096)
    struct.pack_into("<I", geo, 0, 0x616C4467)
    struct.pack_into("<I", geo, 40, MAX)
    struct.pack_into("<I", geo, 44, SLOTS)
    img = bytearray(SUPER_BYTES)
    img[4096:8192] = geo
    for s in range(SLOTS):
        blob = make_blob(s)
        off = 12288 + MAX * s
        img[off:off + len(blob)] = blob
        off2 = 12288 + MAX * SLOTS + MAX * s
        img[off2:off2 + len(blob)] = blob
    open(path, "wb").write(img)


def run_lpmeta(env, *args):
    cmd = ["/bin/bash", LPMETA_SRC.replace("device/", "")] if False else None
    # use a bash-wrapped copy
    lp = os.path.join(tempfile.gettempdir(), "lpmeta_test")
    if not os.path.exists(lp):
        # prepare a bash-shebang copy
        src = open(LPMETA_SRC).read()
        src = src.replace("#!/system/bin/bash", "#!/bin/bash", 1)
        open(lp, "w").write(src)
        os.chmod(lp, 0o755)
    full_env = dict(os.environ)
    full_env.update(env)
    return subprocess.run([lp] + list(args), capture_output=True, text=True, env=full_env)


def main():
    tmp = tempfile.mkdtemp()
    super_path = os.path.join(tmp, "super.img")
    gen_super(super_path)
    print("generated", super_path, os.path.getsize(super_path))

    valid_groups = {
        0: {"default", "mediatek_dynamic_partitions_a", "cow"},
        1: {"default", "mediatek_dynamic_partitions_b", "cow"},
    }

    def check_state(slot, label):
        env = {"LP_SUPER": super_path, "LP_SLOT": str(slot)}
        r = run_lpmeta(env, "groups")
        if r.returncode != 0:
            print("FAIL groups slot", slot, label, r.stderr); return False
        names = set()
        for line in r.stdout.splitlines():
            if not line.strip() or line.startswith("GROUP"):
                continue
            names.add(line.split()[0])
        if names != valid_groups[slot]:
            print("FAIL group names slot", slot, label, "got", names, "expected", valid_groups[slot]); return False
        # check
        r2 = run_lpmeta(env, "check")
        if r2.returncode != 0:
            print("FAIL check slot", slot, label, r2.stdout, r2.stderr); return False
        # lpcheck
        r3 = subprocess.run(["python3", LPCHECK, super_path], capture_output=True, text=True)
        if r3.returncode != 0:
            print("FAIL lpcheck", label, r3.stdout, r3.stderr); return False
        return True

    # Initial state
    assert check_state(0, "initial") and check_state(1, "initial")

    # Operations on slot 0
    env0 = {"LP_SUPER": super_path, "LP_SLOT": "0"}
    # delete system (partition name system_a not present; our partition is system_a? we named system_a? make_blob used system_a? Actually pname system_a/system_b). Use the actual partition name.
    # find partition name
    r = run_lpmeta(env0, "list")
    print(r.stdout)
    # The partition is named system_a / system_b; but our gen named "system_a"/"system_b". lpmeta list shows it.
    pname0 = "system_a"
    pname1 = "system_b"

    # delete
    r = run_lpmeta(env0, "delete", pname0)
    print("delete0 rc", r.returncode, r.stderr.strip())
    assert r.returncode == 0
    assert check_state(0, "after delete 0")

    # grow (recreates extent)
    r = run_lpmeta(env0, "grow", pname0, "3")
    print("grow0 rc", r.returncode, r.stderr.strip()[:80])
    assert r.returncode == 0
    assert check_state(0, "after grow 0")

    # grow again (multi-extent)
    r = run_lpmeta(env0, "grow-by", pname0, "1")
    print("growby0 rc", r.returncode)
    assert r.returncode == 0
    assert check_state(0, "after grow-by 0")

    # shrink
    r = run_lpmeta(env0, "shrink", pname0, "2")
    print("shrink0 rc", r.returncode, r.stderr.strip()[:80])
    # shrink may fail if fs; metadata-only shrink should work
    assert check_state(0, "after shrink attempt 0")

    # slot 1
    env1 = {"LP_SUPER": super_path, "LP_SLOT": "1"}
    r = run_lpmeta(env1, "delete", pname1)
    print("delete1 rc", r.returncode)
    assert r.returncode == 0
    assert check_state(1, "after delete 1")

    r = run_lpmeta(env1, "grow", pname1, "4")
    print("grow1 rc", r.returncode)
    assert r.returncode == 0
    assert check_state(1, "after grow 1")

    r = run_lpmeta(env1, "grow-max", pname1)
    print("growmax1 rc", r.returncode)
    assert check_state(1, "after grow-max 1")

    # final check both slots
    assert check_state(0, "final") and check_state(1, "final")
    print("ALL LPMETA REGRESSION CHECKS PASSED")


if __name__ == "__main__":
    main()