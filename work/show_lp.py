#!/usr/bin/env python3
"""Show slot-0/1 partition extents from a 4 MiB super dump (or several)."""
import struct
import sys


def show(path):
    buf = open(path, "rb").read()
    if struct.unpack_from("<I", buf, 4096)[0] != 0x616C4467:
        print(f"{path}: no liblp geometry")
        return
    mx = struct.unpack_from("<I", buf, 4096 + 40)[0]
    slots = struct.unpack_from("<I", buf, 4096 + 44)[0]
    print(f"\n### {path}  max={mx} slots={slots}")
    for slot in range(slots):
        off = 12288 + mx * slot
        if struct.unpack_from("<I", buf, off)[0] != 0x414C5030:
            print(f"  slot {slot}: no metadata")
            continue
        hsz = struct.unpack_from("<I", buf, off + 8)[0]
        t = off + hsz

        def desc(i):
            return struct.unpack_from("<III", buf, off + 80 + i * 12)

        p_off, p_num, p_es = desc(0)
        e_off, e_num, e_es = desc(1)
        g_off, g_num, g_es = desc(2)

        def nm(o):
            return buf[o:o + 36].split(b"\0")[0].decode()

        groups = [nm(t + g_off + i * g_es) for i in range(g_num)]
        print(f"  slot {slot}: parts={p_num} extents={e_num} "
              f"groups={groups}")
        for i in range(p_num):
            en = t + p_off + i * p_es
            attrs, fe, ne, gi = struct.unpack_from("<IIII", buf, en + 36)
            info = []
            for j in range(ne):
                ee = t + e_off + (fe + j) * e_es
                ns, tt, td, ts = struct.unpack_from("<QIII", buf, ee)
                info.append(f"{td * 512 / 1048576:.1f}MiB+{ns * 512 / 1048576:.1f}MiB")
            print(f"    {nm(en):16s} grp={groups[gi]:34s} "
                  f"attrs=0x{attrs:x} {' '.join(info)}")


for p in sys.argv[1:]:
    show(p)
