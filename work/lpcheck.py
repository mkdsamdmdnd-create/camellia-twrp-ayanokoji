#!/usr/bin/env python3
"""Validate every liblp metadata slot in a super image or 4 MiB metadata dump.

Checks the header/tables SHA-256 checksums, that every linear extent lies
inside the super partition, and that no two extents overlap.

    python3 work/lpcheck.py /c/tmp/lptest.img
"""
import hashlib
import struct
import sys

GEOM_OFF = 4096
GEOM_MAGIC = 0x616C4467
META_MAGIC = 0x414C5030


def check(path, super_bytes=None):
    buf = open(path, "rb").read()
    if struct.unpack_from("<I", buf, GEOM_OFF)[0] != GEOM_MAGIC:
        raise SystemExit(f"{path}: no liblp geometry")
    mx = struct.unpack_from("<I", buf, GEOM_OFF + 40)[0]
    slots = struct.unpack_from("<I", buf, GEOM_OFF + 44)[0]
    if super_bytes is None:
        super_bytes = len(buf)
    limit = super_bytes // 512
    bad = 0
    for slot in range(slots):
        for kind, off in (("primary", 12288 + mx * slot),
                          ("backup", 12288 + mx * slots + mx * slot)):
            if off + 128 > len(buf) or struct.unpack_from("<I", buf, off)[0] != META_MAGIC:
                print(f"slot {slot} {kind}: no metadata")
                continue
            hsz = struct.unpack_from("<I", buf, off + 8)[0]
            tsz = struct.unpack_from("<I", buf, off + 44)[0]
            hdr = bytearray(buf[off:off + hsz])
            want = bytes(hdr[12:44])
            hdr[12:44] = b"\x00" * 32
            ok_h = hashlib.sha256(bytes(hdr)).digest() == want
            tables = buf[off + hsz:off + hsz + tsz]
            ok_t = hashlib.sha256(tables).digest() == buf[off + 48:off + 80]
            if not (ok_h and ok_t):
                print(f"slot {slot} {kind}: checksum mismatch (header={ok_h} tables={ok_t})")
                bad += 1
                continue

            def desc(i):
                return struct.unpack_from("<III", buf, off + 80 + i * 12)

            p_off, p_num, p_es = desc(0)
            e_off, e_num, e_es = desc(1)
            spans = []
            problems = []
            for i in range(p_num):
                pe = off + hsz + p_off + i * p_es
                name = buf[pe:pe + 36].split(b"\x00")[0].decode()
                _attrs, first, num, _grp = struct.unpack_from("<IIII", buf, pe + 36)
                for j in range(num):
                    ee = off + hsz + e_off + (first + j) * e_es
                    sectors, ttype, start, _src = struct.unpack_from("<QIII", buf, ee)
                    if ttype != 0:
                        problems.append(f"{name}: non-linear extent")
                        continue
                    if start + sectors > limit:
                        problems.append(f"{name}: extent past end of super")
                    spans.append((start, start + sectors, name))
            spans.sort()
            for a, b in zip(spans, spans[1:]):
                if b[0] < a[1]:
                    problems.append(f"overlap: {a[2]} [{a[0]},{a[1]}) and {b[2]} [{b[0]},{b[1]})")
            if problems:
                bad += 1
                print(f"slot {slot} {kind}: " + "; ".join(problems))
            else:
                print(f"slot {slot} {kind}: checksums ok, {p_num} partitions, "
                      f"{len(spans)} extents, no overlaps")
    return bad


if __name__ == "__main__":
    size = int(sys.argv[2]) if len(sys.argv) > 2 else None
    sys.exit(1 if check(sys.argv[1], size) else 0)
