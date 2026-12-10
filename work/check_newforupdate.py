import struct, subprocess

with open("work/ue/system/lib64/liblp.so", "rb") as f:
    d = f.read()

out = subprocess.check_output(["readelf", "-r", "-W", "work/ue/system/lib64/liblp.so"], text=True)
got_map = {}
for line in out.splitlines():
    parts = line.split()
    if len(parts) >= 5 and "JUMP_SLOT" in line:
        got_map[int(parts[0], 16)] = parts[4]

plt_map = {}
for stub in range(0x25fe0, 0x26400, 16):
    w0, w1 = struct.unpack_from("<II", d, stub)
    if (w0 & 0x9f00001f) == 0x90000010 and (w1 & 0xffc003ff) == 0xf9400211:
        immhi = (w0 >> 5) & 0x7ffff; immlo = (w0 >> 29) & 3
        imm = (immhi << 2) | immlo
        if imm & (1 << 20): imm -= (1 << 21)
        got = (stub & ~0xfff) + (imm << 12) + ((w1 >> 10) & 0xfff) * 8
        plt_map[stub] = got_map.get(got, hex(got))

print("=== Calls in liblp.so NewForUpdate (0x10fb4..0x116a0) ===")
for addr in range(0x10fb4, 0x116a0, 4):
    w = struct.unpack_from("<I", d, addr)[0]
    if (w & 0xfc000000) == 0x94000000:
        imm26 = w & 0x3ffffff
        if imm26 & (1 << 25): imm26 -= (1 << 26)
        tgt = addr + imm26 * 4
        print(f"  0x{addr:x}: bl {plt_map.get(tgt, hex(tgt))}")
    elif (w & 0x7e000000) == 0x36000000:
        op = "tbnz" if (w & 0x01000000) else "tbz"
        rt = w & 0x1f
        bit = ((w >> 31) << 5) | ((w >> 19) & 0x1f)
        imm14 = (w >> 5) & 0x3fff
        if imm14 & (1 << 13): imm14 -= (1 << 14)
        if rt in (19, 22, 23):
            print(f"  0x{addr:x}: {op} w{rt}, #{bit}, 0x{addr + imm14*4:x}")
