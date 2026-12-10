#!/usr/bin/env python3
"""Extract one ramdisk entry to a file (for `strings` / offline inspection).

    python3 work/cpio_get.py work/twrp_new/ramdisk.cpio system/bin/twrp /c/tmp/twrp_bin
"""
import sys


def entries(raw):
    i = 0
    while raw[i:i + 6] == b"070701":
        hdr = raw[i:i + 110]
        namesz = int(hdr[94:102], 16)
        filesz = int(hdr[54:62], 16)
        name = raw[i + 110:i + 110 + namesz - 1].decode("utf8", "replace")
        doff = (i + 110 + namesz + 3) & ~3
        yield name, raw[doff:doff + filesz]
        i = (doff + filesz + 3) & ~3


def main():
    cpio, want, out = sys.argv[1], sys.argv[2], sys.argv[3]
    for name, data in entries(open(cpio, "rb").read()):
        if name == want:
            open(out, "wb").write(data)
            print(f"{name}: {len(data):,} bytes -> {out}")
            return
    raise SystemExit(f"{want} not found")


if __name__ == "__main__":
    main()
