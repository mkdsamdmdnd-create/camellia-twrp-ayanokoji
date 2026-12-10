#!/usr/bin/env python3
"""Dump selected ramdisk entries (flat names) from an Android boot image.
Usage: dump_entries.py <image> <outdir> [name-prefix ...]"""
import gzip
import os
import struct
import sys


def parse_cpio(raw):
    i = 0
    entries = []
    while raw[i:i + 6] == b"070701":
        hdr = raw[i:i + 110]
        namesz = int(hdr[94:102], 16)
        filesz = int(hdr[54:62], 16)
        mode = int(hdr[14:22], 16)
        name = raw[i + 110:i + 110 + namesz - 1].decode("utf8", "replace")
        doff = (i + 110 + namesz + 3) & ~3
        end = (doff + filesz + 3) & ~3
        entries.append((name, doff, filesz, mode))
        if name == "TRAILER!!!":
            break
        i = end
    return entries


img, out = sys.argv[1], sys.argv[2]
prefixes = sys.argv[3:]
d = open(img, "rb").read()
(ksize, kaddr, rsize, raddr, ssize, saddr, tags, page, hver,
 osver) = struct.unpack_from("<10I", d, 8)
roff = page + ((ksize + page - 1) // page) * page
cpio = gzip.decompress(d[roff:roff + rsize])
entries = parse_cpio(cpio)
os.makedirs(out, exist_ok=True)
with open(os.path.join(out, "_listing.txt"), "w", encoding="utf8",
          newline="\n") as f:
    for name, doff, filesz, mode in entries:
        f.write(f"{mode:08o} {filesz:8d} {name}\n")
for name, doff, filesz, mode in entries:
    if not prefixes or any(name.startswith(p) for p in prefixes):
        flat = name.replace("/", "__")
        if (mode & 0o170000) == 0o120000:
            flat += ".link"
        with open(os.path.join(out, flat), "wb") as f:
            f.write(cpio[doff:doff + filesz])
print(f"{len(entries)} entries, dumped matches for {prefixes}")
