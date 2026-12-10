#!/usr/bin/env python3
"""Print `sha256  name` for every ramdisk entry of a boot image (header v2)."""
import gzip
import hashlib
import struct
import sys


def entries(raw):
    i = 0
    while raw[i:i + 6] == b"070701":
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
(ksize, kaddr, rsize, raddr, ssize, saddr, tags, page, hver,
 osver) = struct.unpack_from("<10I", d, 8)
roff = page + ((ksize + page - 1) // page) * page
cpio = gzip.decompress(d[roff:roff + rsize])
print(f"# header v{hver} page={page} kernel={ksize} ramdisk={rsize} "
      f"image={len(d)} tail={hashlib.sha256(d[-288:]).hexdigest()[:16]}", file=sys.stderr)
print(f"# kernel {hashlib.sha256(d[page:page + ksize]).hexdigest()[:16]}", file=sys.stderr)
for name, data, mode in entries(cpio):
    kind = mode & 0o170000
    tag = "L" if kind == 0o120000 else ("D" if kind == 0o040000 else "F")
    print(f"{hashlib.sha256(data).hexdigest()} {tag} {mode & 0o7777:04o} {name}")
