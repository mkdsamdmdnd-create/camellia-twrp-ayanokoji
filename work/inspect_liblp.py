import struct

with open("work/ue/system/lib64/liblp.so", "rb") as f:
    d = f.read()

def dump(start, end, title):
    print(f"=== {title} ===")
    last_adrp = {}
    for addr in range(start, end, 4):
        w = struct.unpack_from("<I", d, addr)[0]
        tag = ""
        if (w & 0x9f000000) == 0x90000000:
            rd = w & 0x1f
            immhi = (w >> 5) & 0x7ffff
            immlo = (w >> 29) & 3
            imm = (immhi << 2) | immlo
            if imm & (1 << 20): imm -= (1 << 21)
            last_adrp[rd] = (addr & ~0xfff) + (imm << 12)
        elif (w & 0xffc00000) == 0x91000000:
            rn = (w >> 5) & 0x1f
            if rn in last_adrp:
                val = last_adrp[rn] + ((w >> 10) & 0xfff)
                endp = d.find(b"\x00", val)
                if endp != -1 and 2 <= endp - val < 120:
                    s = d[val:endp]
                    if all(32 <= b < 127 for b in s):
                        tag = f'str "{s.decode()}"'
        elif (w & 0xfc000000) == 0x94000000:
            imm26 = w & 0x3ffffff
            if imm26 & (1 << 25): imm26 -= (1 << 26)
            tag = f"bl 0x{addr + imm26*4:x}"
        elif (w & 0xfc000000) == 0x14000000:
            imm26 = w & 0x3ffffff
            if imm26 & (1 << 25): imm26 -= (1 << 26)
            tag = f"b 0x{addr + imm26*4:x}"
        elif (w & 0x7e000000) == 0x34000000:
            op = "cbnz" if (w & 0x01000000) else "cbz"
            rt = w & 0x1f
            imm19 = (w >> 5) & 0x7ffff
            if imm19 & (1 << 18): imm19 -= (1 << 19)
            tag = f"{op} w{rt}, 0x{addr + imm19*4:x}"
        elif (w & 0x7e000000) == 0x36000000:
            op = "tbnz" if (w & 0x01000000) else "tbz"
            rt = w & 0x1f
            bit = ((w >> 31) << 5) | ((w >> 19) & 0x1f)
            imm14 = (w >> 5) & 0x3fff
            if imm14 & (1 << 13): imm14 -= (1 << 14)
            tag = f"{op} w{rt}, #{bit}, 0x{addr + imm14*4:x}"
        print(f"  0x{addr:x}: {w:08x}  {tag}")

dump(0x11a64, 0x11cc0, "MetadataBuilder::AddPartition")
dump(0x10fb4, 0x11450, "MetadataBuilder::NewForUpdate")
