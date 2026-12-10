import struct, subprocess

with open("work/ue/system/bin/update_engine_sideload", "rb") as f:
    d = f.read()

# Resolve PLT names via DT_JMPREL
out = subprocess.check_output(["readelf", "-r", "work/ue/system/bin/update_engine_sideload"], text=True)
got_map = {}
for line in out.splitlines():
    parts = line.split()
    if len(parts) >= 5 and "JUMP_SLOT" in line:
        got_map[int(parts[0], 16)] = parts[4]

# Note PLT stubs on aarch64: ADRP x16, ...; LDR x17, [x16, #off]; ADD x16, ...; BR x17
plt_map = {}
for addr in range(0x1fded0, 0x1ff9f0, 16):
    w0, w1, w2, w3 = struct.unpack_from("<IIII", d, addr)
    if (w0 & 0x9f00001f) == 0x90000010:  # adrp x16
        immhi = (w0 >> 5) & 0x7ffff
        immlo = (w0 >> 29) & 3
        imm = (immhi << 2) | immlo
        if imm & (1 << 20): imm -= (1 << 21)
        page = (addr & ~0xfff) + (imm << 12)
        if (w1 & 0xffc003ff) == 0xf9400211:  # ldr x17, [x16, #imm12*8]
            off12 = ((w1 >> 10) & 0xfff) * 8
            got_addr = page + off12
            if got_addr in got_map:
                plt_map[addr] = got_map[got_addr]

targets = {
    0x192b0: "Added group ",
    0x19f75: "Cannot add partition ",
    0x1af84: "DEBUG - replacing:",
    0x1c842: "Will overwrite existing partitions",
}

for off in range(0xbc000, 0x1fdec0, 4):
    insn1 = struct.unpack_from("<I", d, off)[0]
    if (insn1 & 0x9f000000) == 0x90000000:
        rd = insn1 & 0x1f
        immhi = (insn1 >> 5) & 0x7ffff
        immlo = (insn1 >> 29) & 3
        imm = (immhi << 2) | immlo
        if imm & (1 << 20): imm -= (1 << 21)
        page = (off & ~0xfff) + (imm << 12)
        for k in range(1, 5):
            insn2 = struct.unpack_from("<I", d, off + 4*k)[0]
            if (insn2 & 0xffc00000) == 0x91000000 and ((insn2 >> 5) & 0x1f) == rd:
                val = page + ((insn2 >> 10) & 0xfff)
                if val in targets:
                    print(f"XREF at 0x{off:x} -> {targets[val]}")

print("=== Disasm 0xd7950..0xd7d60 ===")
for addr in range(0xd7950, 0xd7d60, 4):
    w = struct.unpack_from("<I", d, addr)[0]
    tag = ""
    if (w & 0xfc000000) == 0x94000000:
        imm26 = w & 0x3ffffff
        if imm26 & (1 << 25): imm26 -= (1 << 26)
        tgt = addr + imm26 * 4
        tag = f"bl 0x{tgt:x} ({plt_map.get(tgt, '')})"
    elif (w & 0xfc000000) == 0x14000000:
        imm26 = w & 0x3ffffff
        if imm26 & (1 << 25): imm26 -= (1 << 26)
        tag = f"b 0x{addr + imm26 * 4:x}"
    elif (w & 0x7e000000) == 0x34000000:
        op = "cbnz" if (w & 0x01000000) else "cbz"
        rt = w & 0x1f
        imm19 = (w >> 5) & 0x7ffff
        if imm19 & (1 << 18): imm19 -= (1 << 19)
        tag = f"{op} w{rt}, 0x{addr + imm19 * 4:x}"
    elif (w & 0x7e000000) == 0x36000000:
        op = "tbnz" if (w & 0x01000000) else "tbz"
        rt = w & 0x1f
        bit = ((w >> 31) << 5) | ((w >> 19) & 0x1f)
        imm14 = (w >> 5) & 0x3fff
        if imm14 & (1 << 13): imm14 -= (1 << 14)
        tag = f"{op} w{rt}, #{bit}, 0x{addr + imm14 * 4:x}"
    print(f"  0x{addr:x}: {w:08x}  {tag}")
