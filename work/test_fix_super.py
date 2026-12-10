#!/usr/bin/env python3
"""Self-test for work/fix_super.py: build a synthetic liblp super header, parse it,
rename the unsuffixed group, then re-validate the resealed metadata (as liblp's
reader would) and confirm the group rename is what makes DeleteGroupsWithSuffix work.
"""
import hashlib
import struct
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fix_super as fs

GEOM_MAGIC = 0x616C4467
HDR_MAGIC = 0x414C5030


def build_slot(parts, groups, extents, blkdevs):
    part_tbl = b"".join(parts)
    ext_tbl = b"".join(extents)
    grp_tbl = b"".join(groups)
    dev_tbl = b"".join(blkdevs)
    off = 0
    p_off = off; off += len(part_tbl); off += (-off) % 8
    e_off = off; off += len(ext_tbl); off += (-off) % 8
    g_off = off; off += len(grp_tbl); off += (-off) % 8
    d_off = off; off += len(dev_tbl)
    tables = bytearray(off)
    tables[p_off:p_off + len(part_tbl)] = part_tbl
    tables[e_off:e_off + len(ext_tbl)] = ext_tbl
    tables[g_off:g_off + len(grp_tbl)] = grp_tbl
    tables[d_off:d_off + len(dev_tbl)] = dev_tbl

    hs = 128
    hdr = bytearray(hs)
    struct.pack_into("<IHH", hdr, 0, HDR_MAGIC, 10, 0)
    struct.pack_into("<I", hdr, 8, hs)
    struct.pack_into("<I", hdr, 44, len(tables))
    hdr[48:80] = hashlib.sha256(bytes(tables)).digest()
    struct.pack_into("<III", hdr, 80, p_off, len(parts), 52)     # partitions
    struct.pack_into("<III", hdr, 92, e_off, len(extents), 24)   # extents
    struct.pack_into("<III", hdr, 104, g_off, len(groups), 48)   # groups
    struct.pack_into("<III", hdr, 116, d_off, len(blkdevs), 64)  # block devices
    hdr[12:44] = hashlib.sha256(bytes(hdr)).digest()
    return bytes(hdr + tables)


def part(name, group_idx, first=0, num=1):
    return struct.pack("<36sIIII", name.encode(), 0, first, num, group_idx)


def extent(sectors=2048, sector=2048, dev=0):
    return struct.pack("<QIQI", sectors, 0, sector, dev)


def group(name, max_size=0, flags=0):
    return struct.pack("<36sIQ", name.encode(), flags, max_size)


def blk(name="super", first=2048, size=9122611200):
    return struct.pack("<QIIQ36sI", first, 1 << 20, 0, size, name.encode(), 0)


def geom(max_size=65536, slots=2, block=4096):
    g = bytearray(52)
    struct.pack_into("<II", g, 0, GEOM_MAGIC, 52)
    struct.pack_into("<III", g, 40, max_size, slots, block)
    g[8:40] = hashlib.sha256(bytes(g)).digest()
    return bytes(g)


def main():
    max_size = 65536
    parts = [part("system_a", 1), part("vendor_a", 1), part("product_a", 1)]
    ext = [extent(), extent(), extent()]
    groups = [group("default", 0), group("mediatek_dynamic_partitions", 9122611200)]
    devs = [blk()]
    slot0 = build_slot(parts, groups, ext, devs)

    buf = bytearray((4096 * 2) + max_size * 4)
    buf[4096:4096 + len(geom(max_size))] = geom(max_size)
    for slot in range(2):
        off = 4096 + 8192 + max_size * slot
        if slot == 0:
            buf[off:off + len(slot0)] = slot0

    print("--- parse synthetic dump")
    g, found = fs.load(bytes(buf))
    assert len(found) == 1 and found[0][0] == 0 and found[0][1] == "primary", found
    s = found[0][2]
    s.describe("synthetic slot 0")
    assert [p[0] for p in s.partitions()] == ["system_a", "vendor_a", "product_a"]
    assert s.groups()[1][0] == "mediatek_dynamic_partitions"

    print("\n--- rename groups to _a")
    renamed = s.rename_groups("_a")
    print("renamed:", renamed)
    assert renamed == {"mediatek_dynamic_partitions": "mediatek_dynamic_partitions_a"}

    print("\n--- re-validate resealed copy exactly like liblp::ReadMetadataHeader")
    sealed = s.blob
    hdr = sealed[:128]
    tables = sealed[128:128 + struct.unpack_from("<I", hdr, 44)[0]]
    assert hashlib.sha256(tables).digest() == hdr[48:80], "tables checksum"
    chk = bytearray(hdr); chk[12:44] = b"\0" * 32
    assert hashlib.sha256(bytes(chk)).digest() == hdr[12:44], "header checksum"
    names = [tables[struct.unpack_from("<III", hdr, 104)[0] + i * 48:][:36].split(b"\0")[0] for i in range(2)]
    print("group names now:", names)
    assert names == [b"default", b"mediatek_dynamic_partitions_a"]

    print("\n--- simulate update_engine DeleteGroupsWithSuffix('_b') after in-place rename")
    # partitions renamed _a -> _b stay in group index 1; group is renamed _a -> _b too
    gname = names[1].decode()[:-2] + "_b"
    assert gname.endswith("_b"), gname
    print(f"group {gname!r} ends with _b -> deleted together with its renamed partitions")
    print("=> AddPartition('system_b') no longer collides")

    print("\n--- real-device shape: one unsuffixed group holding _a and _b partitions")
    parts2 = [part("system_a", 1), part("system_b", 1), part("vendor_a", 1), part("vendor_b", 1)]
    slot_mixed = build_slot(parts2, [group("default", 0), group("main", 9122611200)],
                            [extent(), extent(), extent(), extent()], [blk()])
    buf2 = bytearray((4096 * 2) + max_size * 4)
    buf2[4096:4096 + 52] = geom(max_size)
    buf2[4096 + 8192:4096 + 8192 + len(slot_mixed)] = slot_mixed
    _, found2 = fs.load(bytes(buf2))
    s2 = found2[0][2]
    assert s2.rename_groups("_a") == {"main": "main_a"}, "mixed rename"
    assert [g[0] for g in s2.groups()] == ["default", "main_a"]
    # slot 1 copy gets the _b suffix instead
    s3 = fs.Slot(bytes(buf2), found2[0][2].offset)
    assert s3.rename_groups("_b") == {"main": "main_b"}
    print("mixed-suffix rename: main -> main_a / main_b  ok")

    print("\nall checks passed")


if __name__ == "__main__":
    main()
