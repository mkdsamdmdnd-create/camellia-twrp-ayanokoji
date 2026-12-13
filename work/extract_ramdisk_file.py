#!/usr/bin/env python3
"""Extract one file from a boot image ramdisk.

Usage:
  python3 work/extract_ramdisk_file.py <boot.img> <path/in/ramdisk> <out-file>
"""
import gzip
import importlib.util
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def load_helpers():
    spec = importlib.util.spec_from_file_location("rt", os.path.join(HERE, "repack_twrp.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    rt = load_helpers()
    image, want, out_path = sys.argv[1:4]
    want = want.lstrip("/")
    d = open(image, "rb").read()
    if d[:8] != b"ANDROID!":
        sys.exit("not an Android boot image")
    (ksize, _kaddr, rsize, _raddr, ssize, _saddr, _tags,
     page, hver, _osver) = struct.unpack_from("<10I", d, 8)
    if hver != 2 or ssize != 0:
        sys.exit(f"unsupported boot image (header {hver}, second {ssize})")
    roff = page + ((ksize + page - 1) // page) * page
    cpio = gzip.decompress(d[roff:roff + rsize])
    entries, _ = rt.parse_cpio(cpio)
    for name, _start, doff, end, _hdr, filesz in entries:
        if name.lstrip("/") == want:
            open(out_path, "wb").write(cpio[doff:doff + filesz])
            print(f"{want}: {filesz:,} bytes -> {out_path}")
            return
    sys.exit(f"ramdisk has no {want}")


if __name__ == "__main__":
    main()
