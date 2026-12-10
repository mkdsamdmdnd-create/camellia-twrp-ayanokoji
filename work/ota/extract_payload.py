import struct, zipfile, sys, os

HERE = os.path.dirname(os.path.abspath(__file__))
ZIP = os.path.join(HERE, "..", "..", "EvolutionX-16.0-20260525-camellia-11.7-Unofficial.zip")
OUT_DIR = os.getcwd()

def varint(buf, i):
    r = 0; s = 0
    while True:
        b = buf[i]; i += 1
        r |= (b & 0x7f) << s
        if not b & 0x80:
            return r, i
        s += 7

def parse(buf):
    i = 0; out = []
    while i < len(buf):
        key, i = varint(buf, i)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            v, i = varint(buf, i)
        elif wt == 1:
            v = buf[i:i+8]; i += 8
        elif wt == 2:
            ln, i = varint(buf, i)
            v = buf[i:i+ln]; i += ln
        elif wt == 5:
            v = buf[i:i+4]; i += 4
        else:
            raise ValueError(f"wire type {wt}")
        out.append((fn, wt, v))
    return out

TYPES = {0: "REPLACE", 1: "REPLACE_BZ", 2: "MOVE", 3: "BSDIFF", 4: "SOURCE_COPY",
         5: "SOURCE_BSDIFF", 6: "ZERO", 7: "DISCARD", 8: "REPLACE_XZ", 9: "PUFFDIFF",
         10: "ZUCCHINI", 13: "REPLACE_ZSTD"}

zf = zipfile.ZipFile(ZIP)
with zf.open("payload.bin") as f:
    magic = f.read(4)
    version, = struct.unpack(">Q", f.read(8))
    man_size, = struct.unpack(">Q", f.read(8))
    sig_size = struct.unpack(">I", f.read(4))[0] if version >= 2 else 0
    manifest = f.read(man_size)
    data_start = 4 + 8 + 8 + (4 if version >= 2 else 0) + man_size + sig_size
    print(f"version={version} manifest={man_size} sig={sig_size} data_start={data_start}")

parts = []
for fn, wt, v in parse(manifest):
    if fn != 13:
        continue
    name = None; size = 0; ops = []
    for pfn, pwt, pv in parse(v):
        if pfn == 1:
            name = pv.decode()
        elif pfn == 6:
            for ifn, iwt, iv in parse(pv):
                if ifn == 1:
                    size = iv
        elif pfn == 8:
            op = {}
            for ofn, owt, ov in parse(pv):
                if ofn == 1: op["type"] = ov
                elif ofn == 2: op["off"] = ov
                elif ofn == 3: op["len"] = ov
                elif ofn == 7: op["dst_len"] = ov
            ops.append(op)
    parts.append((name, size, ops))
    kinds = {}
    for op in ops:
        kinds[TYPES.get(op.get("type"), op.get("type"))] = kinds.get(TYPES.get(op.get("type"), op.get("type")), 0) + 1
    print(f"{name:14s} size={size:>12,d} ops={len(ops):>4} kinds={kinds}")

want = sys.argv[1:] or ["boot"]
for name, size, ops in parts:
    if name not in want:
        continue
    out_path = f"{name}.img"
    print(f"extracting {name} -> {out_path} ({size} bytes)", flush=True)
    with zf.open("payload.bin") as f, open(out_path + ".tmp", "wb") as out:
        for op in ops:
            t = op.get("type")
            f.seek(data_start + op["off"])
            blob = f.read(op["len"])
            if t == 0:
                data = blob
            elif t == 1:
                import bz2; data = bz2.decompress(blob)
            elif t == 8:
                import lzma; data = lzma.decompress(blob)
            elif t == 6:
                data = b"\0" * op.get("dst_len", 0)
            else:
                raise SystemExit(f"unsupported op type {t} in {name}")
            out.write(data)
    os.replace(out_path + ".tmp", out_path)
    print("done", out_path, os.path.getsize(out_path))
