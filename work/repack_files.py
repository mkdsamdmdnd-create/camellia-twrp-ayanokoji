#!/usr/bin/env python3
"""Replace a few files inside a TWRP boot image ramdisk, no full rebuild.

Usage:
  python3 work/repack_files.py <base-boot.img> <out-boot.img> \
      system/bin/payload_tool=work/payload_tool \
      system/bin/partial-flash=work/partial-flash.sh

The kernel, dtb and cmdline stay the same.  The boot header (ramdisk size,
SHA-1 id) and the AVB footer are regenerated.  The two changed files keep
their mode from the original ramdisk.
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


def norm(p):
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def main():
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    rt = load_helpers()
    base, out_path = sys.argv[1], sys.argv[2]
    repl = {}
    for arg in sys.argv[3:]:
        dest, src = arg.split("=", 1)
        repl[norm(dest)] = open(src, "rb").read()

    d = open(base, "rb").read()
    if d[:8] != b"ANDROID!":
        sys.exit("not an Android boot image")
    (ksize, kaddr, rsize, raddr, ssize, saddr, tags,
     page, hver, osver) = struct.unpack_from("<10I", d, 8)
    if hver != 2 or ssize != 0:
        sys.exit(f"unsupported boot image (header {hver}, second {ssize})")
    rdtbo_sz = struct.unpack_from("<I", d, 1636)[0]
    dtb_sz = struct.unpack_from("<I", d, 1648)[0]

    kernel = d[page:page + ksize]
    roff = page + ((ksize + page - 1) // page) * page
    ramdisk_gz = d[roff:roff + rsize]
    dtb_start = roff + ((rsize + page - 1) // page) * page
    dtb = d[dtb_start:dtb_start + dtb_sz]
    avb_pos = d.find(b"AVB0", dtb_start + dtb_sz)
    if avb_pos < 0:
        sys.exit("appended AVB vbmeta not found")
    if d[-64:-60] != b"AVBf":
        sys.exit("AVB footer not found")
    orig_vb_sz = struct.unpack_from(">Q", d, len(d) - 64 + 28)[0]
    orig_avb0 = d[avb_pos:avb_pos + orig_vb_sz]

    cpio = gzip.decompress(ramdisk_gz)
    entries, _ = rt.parse_cpio(cpio)
    content = {name: cpio[doff:doff + filesz]
               for name, start, doff, end, hdr, filesz in entries}

    added = {}
    for k, blob in repl.items():
        if k not in content:
            # A path that is not there yet gets a new root-owned 0755 entry.
            print(f"add {k}: {len(blob):,} bytes")
            added[k] = blob
            continue
        print(f"replace {k}: {len(content[k]):,} -> {len(blob):,} bytes")
        content[k] = blob

    # Update ramdisk-files.sha256sum for the files we changed.
    sha_name = "ramdisk-files.sha256sum"
    if sha_name in content:
        lines = content[sha_name].decode("utf8", "replace").splitlines()
        out_lines = []
        for line in lines:
            parts = line.split()
            if len(parts) == 2 and norm(parts[1]) in repl:
                h = hashlib.sha256(repl[norm(parts[1])]).hexdigest()
                rel = parts[1]
                out_lines.append(f"{h}  {rel}")
                print(f"sha256sum: {rel} -> {h[:16]}...")
            else:
                out_lines.append(line)
        content[sha_name] = ("\n".join(out_lines) + "\n").encode()

    buf = bytearray()
    done = set()
    wrote_added = False
    for name, start, doff, end, hdr, filesz in entries:
        if name == "TRAILER!!!" and not wrote_added:
            # New entries must come before the cpio trailer.
            for k, blob in added.items():
                buf += rt.newc_entry(k, blob, 0o100755)
            wrote_added = True
        if name in repl or (name == sha_name and sha_name in content):
            buf += rt.render(name, hdr, content[name])
            done.add(name)
        else:
            buf += cpio[start:end]
    if added and not wrote_added:
        sys.exit("internal error: no cpio trailer to insert before")
    missing = (set(repl) - set(added) | {sha_name}) - done
    if missing:
        sys.exit(f"internal error: not replaced: {sorted(missing)}")
    print(f"replaced: {sorted(done)}")
    if added:
        print(f"added: {sorted(added)}")

    new_gz = gzip.compress(bytes(buf), 9)
    hdr = bytearray(d[:page])
    struct.pack_into("<I", hdr, 16, len(new_gz))
    h = hashlib.sha1()
    h.update(kernel + struct.pack("<I", ksize))
    h.update(new_gz + struct.pack("<I", len(new_gz)))
    h.update(b"" + struct.pack("<I", ssize))
    h.update(b"" + struct.pack("<I", rdtbo_sz))
    h.update(dtb + struct.pack("<I", dtb_sz))
    hdr[576:596] = h.digest()
    hdr[596:608] = b"\0" * 12

    def pad(b, size):
        return b + b"\0" * ((-len(b)) % size)

    img_core = bytes(hdr) + pad(kernel, page) + pad(new_gz, page) + pad(dtb, page)
    vb_off, avb0, avb_footer = rt.build_avb_metadata(orig_avb0, img_core)
    if vb_off + len(avb0) > len(d) - 64:
        sys.exit(f"image + AVB ({vb_off + len(avb0):,}) exceeds {len(d):,}")
    img = bytearray(len(d))
    img[:len(img_core)] = img_core
    img[vb_off:vb_off + len(avb0)] = avb0
    img[-64:] = avb_footer
    open(out_path, "wb").write(bytes(img))
    print(f"wrote {out_path} ({len(img):,} bytes, ramdisk {rsize:,} -> {len(new_gz):,})")
    print("md5", hashlib.md5(bytes(img)).hexdigest())


if __name__ == "__main__":
    main()
