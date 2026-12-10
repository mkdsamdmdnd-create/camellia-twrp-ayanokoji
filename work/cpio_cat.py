#!/usr/bin/env python3
"""Print (or extract) named entries from a newc cpio, e.g. the TWRP ramdisk.

    python3 work/cpio_cat.py work/twrp_new/ramdisk.cpio system/etc/twrp.flags
    python3 work/cpio_cat.py work/twrp_new/ramdisk.cpio --list system/etc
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
    path, args = sys.argv[1], sys.argv[2:]
    raw = open(path, "rb").read()
    listing = bool(args) and args[0] == "--list"
    if listing:
        args = args[1:]
    for name, data in entries(raw):
        if name == "TRAILER!!!":
            break
        if not args:
            continue
        if listing:
            if any(name.startswith(a) for a in args):
                print(f"{name:60s} {len(data):>9,}")
            continue
        if name in args:
            print(f"===== {name} ({len(data):,} bytes) =====")
            sys.stdout.write(data.decode("utf8", "replace"))
            if not data.endswith(b"\n"):
                print()


if __name__ == "__main__":
    main()
