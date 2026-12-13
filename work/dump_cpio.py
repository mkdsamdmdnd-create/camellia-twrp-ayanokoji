#!/usr/bin/env python3
"""Print or extract named entries from a boot image ramdisk without touching other files.

usage: dump_cpio.py IMAGE [entry ...]     (no entry = list all names)
"""
import gzip
import struct
import sys


def entries(raw):
    i = 0
    while raw[i:i + 6] in (b"070701", b"070702"):
        hdr = raw[i:i + 110]
        namesz = int(hdr[94:102], 16)
        filesz = int(hdr[54:62], 16)
        mode = int(hdr[14:22], 16)
        name = raw[i + 110:i + 110 + namesz - 1].decode("utf8", "replace")
        doff = (i + 110 + namesz + 3) & ~3
        end = (doff + filesz + 3) & ~3
        yield name, raw[doff:doff + filesz], mode
        i = end


d = open(sys.argv[1], "rb").read()
ksize = struct.unpack_from("<I", d, 8)[0]
rsize = struct.unpack_from("<I", d, 16)[0]
page = struct.unpack_from("<I", d, 36)[0]
roff = page + ((ksize + page - 1) // page) * page
cpio = gzip.decompress(d[roff:roff + rsize])

want = sys.argv[2:]
for name, data, mode in entries(cpio):
    if not want:
        print(f"{mode & 0o170000:06o} {mode & 0o7777:04o} {len(data):8d} {name}")
    elif name in want:
        print(f"===== {name} ({len(data)} bytes)")
        sys.stdout.write(data.decode("utf8", "replace"))
        if not data.endswith(b"\n"):
            print()
