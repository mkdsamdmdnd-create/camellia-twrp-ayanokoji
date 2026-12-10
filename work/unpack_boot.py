#!/usr/bin/env python3
"""Unpack a MTK/Android boot image (header v0/v1/v2) ramdisk (gzip+newc cpio)."""
import gzip
import os
import struct
import sys


def read_header(path):
    with open(path, "rb") as f:
        d = f.read(4096)
    fields = struct.unpack_from("<8s10I", d, 0)
    magic = fields[0]
    if magic != b"ANDROID!":
        raise SystemExit(f"{path}: not an android boot image ({magic!r})")
    (ksize, kaddr, rsize, raddr, ssize, saddr, tags, pagesize) = fields[1:9]
    hdr_version = struct.unpack_from("<I", d, 40)[0]
    cmdline = d[64:64 + 512].split(b"\x00")[0]
    extra = d[608:608 + 1024].split(b"\x00")[0] if hdr_version >= 1 else b""
    return dict(ksize=ksize, rsize=rsize, pagesize=pagesize,
                hdr_version=hdr_version, cmdline=cmdline, extra=extra)


def unpack(path, outdir):
    header = read_header(path)
    page = header["pagesize"]
    with open(path, "rb") as f:
        data = f.read()
    koff = page
    roff = page + ((header["ksize"] + page - 1) // page) * page
    kernel = data[koff:koff + header["ksize"]]
    ramdisk = data[roff:roff + header["rsize"]]
    os.makedirs(outdir, exist_ok=True)
    with open(os.path.join(outdir, "kernel"), "wb") as f:
        f.write(kernel)
    with open(os.path.join(outdir, "ramdisk.gz"), "wb") as f:
        f.write(ramdisk)
    raw = gzip.decompress(ramdisk)
    with open(os.path.join(outdir, "ramdisk.cpio"), "wb") as f:
        f.write(raw)
    print(f"{path}: page={page} hdr={header['hdr_version']} kernel={len(kernel)} "
          f"ramdisk={len(ramdisk)} cpio={len(raw)}")
    print("  cmdline:", header["cmdline"].decode(errors="replace"))
    if header["extra"]:
        print("  extra:", header["extra"].decode(errors="replace"))
    return header


def cpio_list(raw):
    """Yield (name, size, offset_of_data, mode) for newc cpio."""
    i = 0
    while i + 110 <= len(raw):
        if raw[i:i + 6] not in (b"070701", b"070702"):
            break
        namesize = int(raw[i + 94:i + 102], 16)
        filesize = int(raw[i + 54:i + 62], 16)
        mode = int(raw[i + 14:i + 22], 16)
        name = raw[i + 110:i + 110 + namesize - 1].decode(errors="replace")
        data_off = i + 110 + namesize
        data_off += (4 - data_off % 4) % 4
        yield name, filesize, data_off, mode
        nxt = data_off + filesize
        nxt += (4 - nxt % 4) % 4
        i = nxt
        if name == "TRAILER!!!":
            break


def cpio_extract(raw, outdir):
    import io
    skipped = []
    for name, size, off, mode in cpio_list(raw):
        if name in ("TRAILER!!!",):
            break
        target = os.path.join(outdir, name.lstrip("/"))
        if os.path.islink(name):
            pass
        if name.endswith("/"):
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(target, "wb") as f:
            f.write(raw[off:off + size])
        if mode & 0o170000 == 0o120000:  # symlink stored as content
            dest = raw[off:off + size].decode(errors="replace")
            os.remove(target)
            try:
                os.symlink(dest, target)
            except OSError:
                skipped.append(name)
    print(f"  extracted into {outdir}" + (f" (symlinks failed: {len(skipped)})" if skipped else ""))


if __name__ == "__main__":
    img = sys.argv[1]
    outdir = sys.argv[2]
    hdr = unpack(img, outdir)
    raw = open(os.path.join(outdir, "ramdisk.cpio"), "rb").read()
    if len(sys.argv) > 3 and sys.argv[3] == "--extract":
        cpio_extract(raw, outdir)
