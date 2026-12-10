#!/usr/bin/env python3
"""Make `/vendor` (and the rest of slot A) mountable again by repointing metadata slot 0.

Why this is needed
------------------
`super` carries two independent liblp metadata slots. Slot 0 is what gets read when the
device boots slot A, slot 1 when it boots slot B. On this phone they describe *different*
layouts: slot 0 still had the old MIUI map (`vendor_a` at 5391 MiB, 640.4 MiB long) while
slot 1 (written by the EvolutionX install) puts `product_b` at 2491 MiB, 3015.9 MiB long.
`product_b` therefore physically covers the first 116 MiB of `vendor_a`, including its ext4
superblock, so on slot A `mount /vendor` fails with

    I:Can't probe device /dev/block/dm-3
    Failed to mount '/vendor' (Invalid argument)

and `e2fsck -n /dev/block/mapper/vendor_a` says "Bad magic number in super-block".

The MIUI data that used to live there is gone (no image of it exists on this machine), so
the repair is to make slot 0 describe the layout that *is* on disk: copy slot 1's metadata
into slot 0, renaming every `_b` partition and its partition group to `_a`. Both slots then
map the same extents, and TWRP mounts `/vendor`, `/system_root`, `/system_ext` and `/product`
whichever slot the bootloader picks.

Slot 1 (and therefore slot B) is never modified. The whole 4 MiB metadata area is backed up
on the phone first.

Usage (device in TWRP, adb connected):
    python3 work/mirror_slot0.py show     # read-only: both metadata slots
    python3 work/mirror_slot0.py plan     # read-only: what apply would write
    python3 work/mirror_slot0.py apply    # back up, write slot 0 primary + backup, verify
"""
import hashlib
import os
import struct
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fix_super import (  # noqa: E402
    DEV,
    LP_METADATA_GEOMETRY_SIZE,
    LP_PARTITION_RESERVED_BYTES,
    Geometry,
    Slot,
    adb,
)

DUMP_BYTES = 4 << 20
DUMP_ON_PHONE = "/sdcard/super_meta_before_mirror.bin"
NAME_FIELD = 36


def pull():
    local = os.path.join(tempfile.gettempdir(), "lp_mirror.bin")
    adb("shell", f"dd if={DEV} of={DUMP_ON_PHONE} bs=1M count={DUMP_BYTES >> 20} 2>/dev/null")
    adb("pull", DUMP_ON_PHONE, local)
    return open(local, "rb").read()


def slot_at(buf, geom, index, kind="primary"):
    off = geom.primary(index) if kind == "primary" else geom.backup(index)
    return Slot(buf, off)


def describe(s, label):
    groups = [g[0] for g in s.groups()]
    print(f"\n== {label} (offset {s.offset}) groups={groups}")
    for name, attrs, first_ext, num_ext, gi in s.partitions():
        spans = []
        for i in range(num_ext):
            off, num, esize = struct.unpack_from("<III", s.buf, s.offset + 80 + 12)
            e = s.tables[off + (first_ext + i) * esize:off + (first_ext + i + 1) * esize]
            num_sectors, target_type, target_data, _ = struct.unpack_from("<QIII", e, 0)
            spans.append(f"{target_data * 512 / 1048576:.1f}MiB+{num_sectors * 512 / 1048576:.1f}MiB")
        print(f"   {name:16s} group={groups[gi]:32s} attrs=0x{attrs:x} {' '.join(spans) or '(no extents)'}")


def rename(tables, base, descriptor, esize_expected):
    """Append `_a` to every *_b name in one table; returns the names changed."""
    off, count, esize = struct.unpack_from("<III", tables, descriptor)
    assert esize == esize_expected, f"unexpected entry size {esize} (expected {esize_expected})"
    changed = []
    for i in range(count):
        start = base + off + i * esize
        raw = bytes(tables[start:start + NAME_FIELD]).split(b"\x00")[0]
        if not raw.endswith(b"_b"):
            continue
        new = raw[:-2] + b"_a"
        tables[start:start + NAME_FIELD] = new.ljust(NAME_FIELD, b"\x00")
        changed.append((raw.decode(), new.decode()))
    return changed


def build_slot0(buf, geom):
    """Slot 1's metadata, with `_b` names turned into `_a`, padded to a full metadata slot."""
    src = slot_at(buf, geom, 1)
    hsz, tsz = src.header_size, src.tables_size
    blob = bytearray(geom.max_size)
    blob[:hsz + tsz] = src.buf[src.offset:src.offset + hsz + tsz]

    parts = rename(blob, hsz, 80, 52)
    groups = rename(blob, hsz, 104, 48)
    if not parts:
        raise SystemExit("slot 1 has no *_b partitions - refusing to write an empty slot 0")

    # Re-seal the copied metadata: new tables checksum, then the header checksum.
    tables = bytes(blob[hsz:hsz + tsz])
    struct.pack_into("<I", blob, 44, tsz)
    blob[48:80] = hashlib.sha256(tables).digest()
    blob[12:44] = b"\x00" * 32
    blob[12:44] = hashlib.sha256(bytes(blob[:hsz])).digest()
    return bytes(blob), parts, groups


def write_slot0(blob, geom):
    local = os.path.join(tempfile.gettempdir(), "lp_slot0.bin")
    open(local, "wb").write(blob)
    adb("push", local, "/tmp/lp_slot0.bin")
    for kind, off in (("primary", geom.primary(0)), ("backup", geom.backup(0))):
        assert off % 4096 == 0, off
        print(f"writing {len(blob):,} bytes to super offset {off:,} (slot 0 {kind})")
        adb("shell", f"dd if=/tmp/lp_slot0.bin of={DEV} bs=4096 seek={off // 4096} conv=notrunc 2>&1")
    adb("shell", "sync")
    os.remove(local)


def cmd_show():
    buf = pull()
    geom = Geometry(buf[LP_PARTITION_RESERVED_BYTES:LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE])
    print(f"geometry: max_size={geom.max_size:,} slots={geom.slot_count} block={geom.block_size}")
    for i in range(geom.slot_count):
        describe(slot_at(buf, geom, i), f"slot {i} primary")


def cmd_apply(apply):
    buf = pull()
    geom = Geometry(buf[LP_PARTITION_RESERVED_BYTES:LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE])
    print(f"geometry: max_size={geom.max_size:,} slots={geom.slot_count} block={geom.block_size}")
    describe(slot_at(buf, geom, 0), "slot 0 primary (current)")
    describe(slot_at(buf, geom, 1), "slot 1 primary (source)")

    blob, parts, groups = build_slot0(buf, geom)
    print("\nrename partitions:", ", ".join(f"{a}->{b}" for a, b in parts))
    print("rename groups:    ", ", ".join(f"{a}->{b}" for a, b in groups) or "(none)")

    # Sanity check the blob parses as valid liblp metadata before it goes anywhere.
    check = bytearray(geom.max_size)
    check[:len(blob)] = blob
    Slot(bytes(check), 0)
    print("new slot 0 metadata parses and its checksums verify")

    if not apply:
        print("\n(dry run - pass apply to write)")
        return

    write_slot0(blob, geom)

    # Verify from the device, not from what we sent.
    buf2 = pull()
    s0 = slot_at(buf2, geom, 0)
    s1 = slot_at(buf2, geom, 1)
    names = [p[0] for p in s0.partitions()]
    print(f"\nre-read slot 0: checksums OK, partitions={names}")
    bad = [n for n in names if n.endswith("_b")]
    if bad:
        raise SystemExit(f"slot 0 still has _b partitions: {bad}")

    def spans(s):
        out = {}
        for name, _, first_ext, num_ext, _ in s.partitions():
            off, num, esize = struct.unpack_from("<III", s.buf, s.offset + 80 + 12)
            total = 0
            start = None
            for i in range(num_ext):
                e = s.tables[off + (first_ext + i) * esize:off + (first_ext + i + 1) * esize]
                num_sectors, _tt, target_data, _ = struct.unpack_from("<QIII", e, 0)
                start = target_data if start is None else start
                total += num_sectors
            out[name] = (start, total)
        return out

    a, b = spans(s0), spans(s1)
    for name_a, (start, sectors) in a.items():
        name_b = name_a[:-2] + "_b"
        if name_b not in b:
            raise SystemExit(f"{name_a}: no counterpart {name_b} in slot 1")
        if b[name_b] != (start, sectors):
            raise SystemExit(f"{name_a} {start},{sectors} != {name_b} {b[name_b]}")
        print(f"verified {name_a:16s} maps the same {sectors * 512 / 1048576:.1f}MiB as {name_b}")
    print("\nslot 0 now mirrors slot 1. Both slots map the same, valid extents.")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "show"
    if mode == "show":
        cmd_show()
    elif mode == "plan":
        cmd_apply(apply=False)
    elif mode == "apply":
        cmd_apply(apply=True)
    else:
        raise SystemExit(__doc__)
