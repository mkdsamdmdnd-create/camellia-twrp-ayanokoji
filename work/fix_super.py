#!/usr/bin/env python3
"""Inspect / repair the logical-partition (liblp) metadata in the `super` partition.

The TWRP failure "Cannot add partition system_b to group mediatek_dynamic_partitions_b"
happens because the device's metadata keeps its partitions in a partition group whose
name has no slot suffix ("mediatek_dynamic_partitions" / "default"). update_engine
renames every *_a partition to *_b for the target slot and then calls
DeleteGroupsWithSuffix(builder, "_b"), which only deletes *groups* ending in "_b".
With an unsuffixed group nothing is deleted and AddPartition("system_b") hits the
renamed leftover -> kInstallDeviceOpenError (error 7).

Fixing the group name on the device (adding the slot suffix) makes that deletion work,
so plain "Install zip" / "adb sideload" in TWRP succeeds.

Usage (device must be in TWRP, adb connected):
    python3 work/fix_super.py dump     # read-only: show geometry, groups, partitions
    python3 work/fix_super.py repair   # back up, rename groups, rewrite metadata
    python3 work/fix_super.py verify   # re-read and validate checksums
    python3 work/fix_super.py restore work/super_backup_<stamp>.bin
"""
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import time

DEV = "/dev/block/by-name/super"
LP_PARTITION_RESERVED_BYTES = 4096
LP_METADATA_GEOMETRY_SIZE = 4096
LP_METADATA_HEADER_MAGIC = 0x414C5030
LP_METADATA_MAJOR_VERSION = 10
GEOMETRY_MAGIC = 0x616C4467
HERE = os.path.dirname(os.path.abspath(__file__))
DUMP = os.path.join(HERE, "super_lp.bin")
DUMP_BYTES = 4 << 20


def adb(*args, check=True):
    cmd = ["adb"] + list(args)
    res = subprocess.run(cmd, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise SystemExit(f"{' '.join(cmd)} failed ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
    return res


def pull_metadata(path=DUMP):
    adb("shell", f"dd if={DEV} of=/tmp/lp_dump.bin bs=1M count={DUMP_BYTES >> 20} 2>/dev/null")
    adb("pull", "/tmp/lp_dump.bin", path)
    return open(path, "rb").read()


class Geometry:
    def __init__(self, raw):
        magic, struct_size = struct.unpack_from("<II", raw, 0)
        if magic != GEOMETRY_MAGIC:
            raise SystemExit("no liblp geometry at offset 4096 (not a dynamic-partition super?)")
        (self.max_size, self.slot_count, self.block_size) = struct.unpack_from("<III", raw, 40)
        stored = raw[8:40]
        tmp = bytearray(raw[:struct_size])
        tmp[8:40] = b"\0" * 32
        if hashlib.sha256(bytes(tmp)).digest() != stored:
            raise SystemExit("geometry checksum mismatch in dump")

    def primary(self, slot):
        return LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE * 2 + self.max_size * slot

    def backup(self, slot):
        start = LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE * 2 + self.max_size * self.slot_count
        return start + self.max_size * slot


class Slot:
    """One copy (primary or backup) of a liblp metadata slot."""

    def __init__(self, buf, offset):
        self.offset = offset
        h = buf[offset:offset + 256]
        self.magic, self.major, self.minor = struct.unpack_from("<IHH", h, 0)
        if self.magic != LP_METADATA_HEADER_MAGIC:
            raise ValueError("bad header magic")
        if self.major != LP_METADATA_MAJOR_VERSION:
            raise ValueError(f"unsupported major version {self.major}")
        self.header_size = struct.unpack_from("<I", h, 8)[0]
        self.header_checksum = h[12:44]
        self.tables_size = struct.unpack_from("<I", h, 44)[0]
        self.tables_checksum = h[48:80]
        self.tables_offset = offset + self.header_size
        self.buf = buf
        self.tables = bytearray(buf[self.tables_offset:self.tables_offset + self.tables_size])
        self._validate()

    def _validate(self):
        if hashlib.sha256(bytes(self.tables)).digest() != self.tables_checksum:
            raise ValueError("tables checksum mismatch")
        hdr = bytearray(self.buf[self.offset:self.offset + self.header_size])
        hdr[12:44] = b"\0" * 32
        if hashlib.sha256(bytes(hdr)).digest() != self.header_checksum:
            raise ValueError("header checksum mismatch")
        if self.tables_size > 1 << 20:
            raise ValueError("implausible tables size")

    def table(self, index):
        off, num, esize = struct.unpack_from("<III", self.buf, self.offset + 80 + index * 12)
        items = []
        for i in range(num):
            start = off + i * esize
            items.append(self.tables[start:start + esize])
        return items

    def groups(self):
        out = []
        for e in self.table(2):
            name = e[:36].split(b"\0")[0].decode()
            flags, max_size = struct.unpack_from("<IQ", e, 36)
            out.append((name, flags, max_size))
        return out

    def partitions(self):
        out = []
        for e in self.table(0):
            name = e[:36].split(b"\0")[0].decode()
            attrs, first_ext, num_ext, group_idx = struct.unpack_from("<IIII", e, 36)
            out.append((name, attrs, first_ext, num_ext, group_idx))
        return out

    def block_devices(self):
        out = []
        for e in self.table(3):
            first, align, align_off, size = struct.unpack_from("<QIIQ", e, 0)
            name = e[24:60].split(b"\0")[0].decode()
            out.append((name, first, size))
        return out

    # ---- repair -------------------------------------------------------
    def rename_groups(self, suffix):
        """Append `suffix` to every group used by a partition whose name carries
        `suffix` but where the group name itself has no slot suffix. Returns
        {old: new}."""
        parts = self.partitions()
        groups = self.groups()
        off, num, esize = struct.unpack_from("<III", self.buf, self.offset + 80 + 2 * 12)
        used = {p[4] for p in parts if p[0].endswith(suffix)}
        renamed = {}
        for idx in sorted(used):
            name, flags, max_size = groups[idx]
            if name.endswith(suffix) or not name:
                continue
            if name == "default":
                raise SystemExit(
                    "slot partitions live in the 'default' group, which liblp refuses "
                    "to rename/remove; this case needs a manual re-group")

            new_name = name + suffix
            if len(new_name) > 36:
                raise SystemExit(f"group name {new_name!r} does not fit in 36 bytes")
            entry = off + idx * esize
            self.tables[entry:entry + 36] = new_name.encode().ljust(36, b"\0")
            renamed[name] = new_name
        if renamed:
            self._reseal()
        return renamed

    def _reseal(self):
        hdr = bytearray(self.buf[self.offset:self.offset + self.header_size])
        struct.pack_into("<I", hdr, 44, len(self.tables))
        hdr[48:80] = hashlib.sha256(bytes(self.tables)).digest()
        hdr[12:44] = b"\0" * 32
        hdr[12:44] = hashlib.sha256(bytes(hdr)).digest()
        self.header_checksum = hdr[12:44]
        self.tables_checksum = hdr[48:80]
        blob = bytearray(self.header_size + len(self.tables))
        blob[:self.header_size] = hdr
        blob[self.header_size:] = self.tables
        self.blob = bytes(blob)

    def describe(self, label):
        print(f"\n== {label}  (offset {self.offset}, header_size {self.header_size})")
        print(f"   flags=0x{struct.unpack_from('<I', self.buf, self.offset + 128)[0]:x}"
              if self.header_size >= 132 else "")
        groups = self.groups()
        print("   groups:")
        for i, (name, flags, max_size) in enumerate(groups):
            print(f"     [{i}] {name!r} flags=0x{flags:x} max_size={max_size:,}")
        print("   partitions:")
        for name, attrs, first_ext, num_ext, gi in self.partitions():
            gname = groups[gi][0] if gi < len(groups) else "?"
            print(f"     {name:16s} group={gname!r} attrs=0x{attrs:x} extents={num_ext}@{first_ext}")
        for name, first, size in self.block_devices():
            print(f"   block device {name!r} first_logical_sector={first} size={size:,}")


def load(buf):
    """Return [(slot_index, kind, Slot)] for every readable copy."""
    geom = Geometry(buf[LP_PARTITION_RESERVED_BYTES:LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE])
    print(f"geometry: max_size={geom.max_size:,} slots={geom.slot_count} block={geom.block_size}")
    found = []
    for slot in range(geom.slot_count):
        for kind, off in (("primary", geom.primary(slot)), ("backup", geom.backup(slot))):
            if off + 256 > len(buf):
                continue
            try:
                found.append((slot, kind, Slot(buf, off)))
            except ValueError as e:
                print(f"slot {slot} {kind}: unreadable ({e})")
    return geom, found


def cmd_dump():
    buf = pull_metadata()
    geom, found = load(buf)
    for slot, kind, s in found:
        s.describe(f"slot {slot} {kind}")
    return buf, geom, found


def cmd_repair(apply):
    buf, geom, found = cmd_dump()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(HERE, f"super_backup_{stamp}.bin")
    shutil.copyfile(DUMP, backup)
    print(f"\nraw metadata dump saved: {backup}")

    writes = {}
    for slot, kind, s in found:
        suffix = "_a" if slot == 0 else "_b"
        parts = s.partitions()
        if not parts:
            continue
        if not any(p[0].endswith(suffix) for p in parts):
            print(f"slot {slot} {kind}: no {suffix}-suffixed partitions, leaving alone")
            continue
        renamed = s.rename_groups(suffix)
        if not renamed:
            print(f"slot {slot} {kind}: group names already correct")
            continue
        print(f"slot {slot} {kind}: rename {renamed}")
        writes[s.offset] = (kind, s)

    if not writes:
        print("nothing to repair")
        return

    if not apply:
        print("\n(dry run - pass --apply to write)")
        return

    # Check we can tell adb which block device to write to.
    adb("shell", "test -b " + DEV)
    for off in sorted(writes):
        kind, s = writes[off]
        blob = s.blob + b"\0" * (geom.max_size - len(s.blob))
        local = os.path.join(HERE, f"slot_{off}.bin")
        open(local, "wb").write(blob)
        print(f"writing {len(blob):,} bytes to super @ {off} ({kind})")
        adb("push", local, "/tmp/lp_slot.bin")
        adb("shell", f"dd if=/tmp/lp_slot.bin of={DEV} bs=4096 seek={off // 4096} conv=notrunc 2>&1")
        os.remove(local)
    adb("shell", "sync")

    # Verify from the device.
    buf2 = pull_metadata()
    _, found2 = load(buf2)
    bad = 0
    for slot, kind, s in found2:
        suffix = "_a" if slot == 0 else "_b"
        groups = s.groups()
        gnames = [g[0] for g in groups]
        for name, _, _, _, gi in s.partitions():
            if name.endswith(suffix) and not gnames[gi].endswith(suffix):
                print(f"verify slot {slot} {kind}: {name} still in unsuffixed group {gnames[gi]!r}")
                bad += 1
        print(f"verify slot {slot} {kind}: checksums ok, groups={gnames}")
    if bad:
        raise SystemExit("verification failed")
    print("\nmetadata rewritten and re-validated.")


def cmd_verify():
    buf = pull_metadata()
    geom, found = load(buf)
    for slot, kind, s in found:
        s.describe(f"slot {slot} {kind} (checksums OK)")


def cmd_restore(path):
    geom = None
    with open(path, "rb") as f:
        buf = f.read()
        geom = Geometry(buf[LP_PARTITION_RESERVED_BYTES:LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE])
    total = LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE * 2 + geom.max_size * geom.slot_count * 2
    print(f"restoring {total:,} bytes from {path}")
    adb("push", path, "/tmp/lp_restore.bin")
    adb("shell", f"dd if=/tmp/lp_restore.bin of={DEV} bs=4096 count={total // 4096} conv=notrunc 2>&1")
    adb("shell", "sync")
    print("done")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "dump"
    if mode == "dump":
        cmd_dump()
    elif mode == "repair":
        cmd_repair(apply="--apply" in sys.argv)
    elif mode == "verify":
        cmd_verify()
    elif mode == "restore":
        cmd_restore(sys.argv[2])
    else:
        raise SystemExit(__doc__)
