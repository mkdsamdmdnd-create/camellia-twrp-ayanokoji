import struct, subprocess

with open("work/ue/system/bin/update_engine_sideload", "rb") as f:
    d = f.read()

out = subprocess.check_output(["readelf", "-r", "work/ue/system/bin/update_engine_sideload"], text=True)
got_map = {}
for line in out.splitlines():
    parts = line.split()
    if len(parts) >= 5 and "JUMP_SLOT" in line:
        got_map[int(parts[0], 16)] = parts[4]

# Print first PLT stub bytes to see exact pattern
for a in [0x1fded0, 0x1fdee0, 0x1fdef0, 0x1fdf00]:
    w0,w1,w2,w3 = struct.unpack_from("<IIII", d, a)
    print(f"PLT 0x{a:x}: {w0:08x} {w1:08x} {w2:08x} {w3:08x}")

plt_map = {}
# Standard aarch64 PLT is 16 bytes starting at 0x1fdef0 (after 32-byte header at 0x1fded0)
for addr in range(0x1fdef0, 0x1ffa10, 16):
    if addr + 16 > len(d): break
    w0, w1, w2, w3 = struct.unpack_from("<IIII", d, addr)
    if (w0 & 0x9f00001f) == 0x90000010:
        immhi = (w0 >> 5) & 0x7ffff
        immlo = (w0 >> 29) & 3
        imm = (immhi << 2) | immlo
        if imm & (1 << 20): imm -= (1 << 21)
        page = (addr & ~0xfff) + (imm << 12)
        if (w1 & 0xffc003ff) == 0xf9400211:
            off12 = ((w1 >> 10) & 0xfff) * 8
            got_addr = page + off12
            plt_map[addr] = got_map.get(got_addr, f"got_0x{got_addr:x}")

for addr in [0x1fdf00, 0x1fdf20, 0x1fdf70, 0x1fdfa0, 0x1fe270, 0x1fe290, 0x1fe340, 0x1fe430, 0x1fe4d0, 0x1fe4e0, 0x1fe4f0, 0x1fe500, 0x1fe510, 0x1fe520, 0x1fe530]:
    print(f"0x{addr:x} -> {plt_map.get(addr, '?')}")

# Find callers of 0xd7950 (DEBUG - replacing:)
print("=== Callers of 0xd7950 area ===")
# Check function prologue before 0xd7950
for addr in range(0xd78c0, 0xd7d60, 4):
    w = struct.unpack_from("<I", d, addr)[0]
    if (w & 0xfc000000) == 0x94000000:
        imm26 = w & 0x3ffffff
        if imm26 & (1 << 25): imm26 -= (1 << 26)
        tgt = addr + imm26 * 4
        if tgt in plt_map:
            print(f"  0x{addr:x}: bl {plt_map[tgt]}")
        else:
            print(f"  0x{addr:x}: bl 0x{tgt:x}")

print("=== Calls in 0xd7140..0xd7470 ===")
for addr in range(0xd7140, 0xd7470, 4):
    w = struct.unpack_from("<I", d, addr)[0]
    if (w & 0xfc000000) == 0x94000000:
        imm26 = w & 0x3ffffff
        if imm26 & (1 << 25): imm26 -= (1 << 26)
        tgt = addr + imm26 * 4
        print(f"  0x{addr:x}: bl {plt_map.get(tgt, hex(tgt))}")
