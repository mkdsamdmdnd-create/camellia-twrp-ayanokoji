#!/usr/bin/env python3
"""Put one boot image's kernel together with another image's ramdisk.

Usage:
  python3 work/make_hybrid.py <kernel-base.img> <ramdisk-source.img> <out.img>

The header, kernel, dtb and cmdline come from the base image (the ROM
boot.img), the ramdisk comes from the source image (the TWRP image). The
ramdisk size, the header SHA-1 id and the AVB block and footer are rebuilt.
"""
import gzip
import hashlib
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


def parts(path):
    d = open(path, "rb").read()
    if d[:8] != b"ANDROID!":
        sys.exit(f"{path}: not an Android boot image")
    (ksize, _kaddr, rsize, _raddr, ssize, _saddr, _tags,
     page, hver, _osver) = struct.unpack_from("<10I", d, 8)
    if hver != 2 or ssize != 0:
        sys.exit(f"{path}: unsupported boot image (header {hver}, second {ssize})")
    rdtbo_sz = struct.unpack_from("<I", d, 1636)[0]
    dtb_sz = struct.unpack_from("<I", d, 1648)[0]
    kernel = d[page:page + ksize]
    roff = page + ((ksize + page - 1) // page) * page
    ramdisk = d[roff:roff + rsize]
    dtb_start = roff + ((rsize + page - 1) // page) * page
    dtb = d[dtb_start:dtb_start + dtb_sz]
    return d, page, ksize, kernel, rsize, ramdisk, rdtbo_sz, dtb, dtb_sz, dtb_start


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    rt = load_helpers()
    base_path, ram_path, out_path = sys.argv[1:4]

    bd, page, ksize, kernel, _, _, _, _, _, _ = parts(base_path)
    _, _, _, _, _, ramdisk, rdtbo_sz, dtb, dtb_sz, dtb_start = parts(base_path)
    sd, _, _, _, _, sramdisk, _, _, _, _ = parts(ram_path)

    # The source ramdisk may be raw cpio or gzip. Keep gzip, because the boot
    # header of this device stores a gzip ramdisk.
    if sramdisk[:2] == b"\x1f\x8b":
        new_ram = sramdisk
    else:
        new_ram = gzip.compress(sramdisk, 9)
    gzip.decompress(new_ram)  # fail early on a bad stream

    avb_pos = bd.find(b"AVB0", dtb_start + dtb_sz)
    if avb_pos < 0:
        sys.exit("base image has no appended AVB block")
    if bd[-64:-60] != b"AVBf":
        sys.exit("base image has no AVB footer")
    orig_vb_sz = struct.unpack_from(">Q", bd, len(bd) - 64 + 28)[0]
    orig_avb0 = bd[avb_pos:avb_pos + orig_vb_sz]

    hdr = bytearray(bd[:page])
    struct.pack_into("<I", hdr, 16, len(new_ram))
    h = hashlib.sha1()
    h.update(kernel + struct.pack("<I", ksize))
    h.update(new_ram + struct.pack("<I", len(new_ram)))
    h.update(b"" + struct.pack("<I", 0))
    h.update(b"" + struct.pack("<I", rdtbo_sz))
    h.update(dtb + struct.pack("<I", dtb_sz))
    hdr[576:596] = h.digest()
    hdr[596:608] = b"\0" * 12

    def pad(b):
        return b + b"\0" * ((-len(b)) % page)

    img_core = bytes(hdr) + pad(kernel) + pad(new_ram) + pad(dtb)
    vb_off, avb0, footer = rt.build_avb_metadata(orig_avb0, img_core)
    size = len(bd)
    if vb_off + len(avb0) > size - 64:
        sys.exit(f"image + AVB ({vb_off + len(avb0):,}) exceeds {size:,}")
    img = bytearray(size)
    img[:len(img_core)] = img_core
    img[vb_off:vb_off + len(avb0)] = avb0
    img[-64:] = footer
    open(out_path, "wb").write(bytes(img))
    print(f"kernel from {base_path} ({ksize:,} bytes, md5 {hashlib.md5(kernel).hexdigest()[:16]})")
    print(f"ramdisk from {ram_path} ({len(new_ram):,} bytes)")
    print(f"wrote {out_path} ({size:,} bytes)")
    print("md5", hashlib.md5(bytes(img)).hexdigest())


if __name__ == "__main__":
    main()
