#!/usr/bin/env python3
"""Compile freestanding AArch64 C into a minimal static ELF64 binary."""
import argparse
import os
import struct
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SRC = os.path.join(HERE, "dmremove.c")
DEFAULT_OUT = os.path.join(HERE, "..", "dmremove")
BASE_VADDR = 0x400000


def parse_elf64_obj(raw):
    shoff = struct.unpack_from("<Q", raw, 40)[0]
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", raw, 58)
    shdrs = []
    for i in range(shnum):
        off = shoff + i * shentsize
        shdrs.append(struct.unpack_from("<IIQQQQIIQQ", raw, off))
    shstr_off = shdrs[shstrndx][4]
    shstr_sz = shdrs[shstrndx][5]
    shstr = raw[shstr_off:shstr_off + shstr_sz]

    def sname(idx):
        end = shstr.find(b"\0", idx)
        return shstr[idx:end].decode()

    sections = {}
    for idx, sh in enumerate(shdrs):
        name = sname(sh[0])
        data = raw[sh[4]:sh[4] + sh[5]] if sh[1] != 8 else b"\0" * sh[5]
        sections[idx] = (name, sh, data)
    return sections


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=DEFAULT_SRC)
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as td:
        obj = os.path.join(td, "obj.o")
        subprocess.run([
            "clang", "--target=aarch64-linux-gnu", "-O2", "-ffreestanding",
            "-fno-stack-protector", "-fno-asynchronous-unwind-tables",
            "-fno-jump-tables", "-fno-pie", "-c", args.src, "-o", obj,
        ], check=True)
        raw = open(obj, "rb").read()

    sections = parse_elf64_obj(raw)
    by_name = {name: (idx, sh, data) for idx, (name, sh, data) in sections.items()}

    # Collect PROGBITS / NOBITS allocatable sections in deterministic order
    alloc = []
    for idx, (name, sh, data) in sorted(sections.items()):
        sh_flags = sh[2]
        if (sh_flags & 0x2) and name in (".text", ".rodata") or name.startswith(".rodata."):
            alloc.append((idx, name, sh, bytearray(data)))

    # Place ELF header + 1 PT_LOAD phdr at offset 0 (size 120 bytes, align 16)
    ehdr_sz = 64
    phdr_sz = 56
    cursor = ehdr_sz + phdr_sz
    sec_vaddr = {}
    sec_buf = {}
    for idx, name, sh, buf in alloc:
        align = max(16, sh[8])
        cursor = (cursor + align - 1) & ~(align - 1)
        sec_vaddr[idx] = BASE_VADDR + cursor
        sec_buf[idx] = buf
        cursor += len(buf)

    # Symbols
    sym_idx, sym_sh, sym_data = by_name[".symtab"]
    syms = []
    for i in range(0, len(sym_data), 24):
        st_name, st_info, st_other, st_shndx, st_value, st_size = struct.unpack_from("<IBBHQQ", sym_data, i)
        syms.append((st_name, st_info, st_other, st_shndx, st_value, st_size))

    str_data = by_name[".strtab"][2]

    def sym_name(off):
        return str_data[off:str_data.find(b"\0", off)].decode()

    entry_vaddr = None
    for st_name, st_info, st_other, st_shndx, st_value, st_size in syms:
        if sym_name(st_name) == "_start":
            entry_vaddr = sec_vaddr[st_shndx] + st_value
    if entry_vaddr is None:
        raise RuntimeError("_start symbol not found")

    # Apply RELA relocations
    for idx, (name, sh, data) in sections.items():
        if sh[1] != 4:  # SHT_RELA
            continue
        target_sec = sh[7]
        if target_sec not in sec_buf:
            continue
        buf = sec_buf[target_sec]
        base_p = sec_vaddr[target_sec]
        for i in range(0, len(data), 24):
            r_offset, r_info, r_addend = struct.unpack_from("<QQq", data, i)
            r_sym = r_info >> 32
            r_type = r_info & 0xffffffff
            _, _, _, st_shndx, st_value, _ = syms[r_sym]
            s_addr = sec_vaddr[st_shndx] + st_value + r_addend
            p_addr = base_p + r_offset
            insn = struct.unpack_from("<I", buf, r_offset)[0]
            if r_type == 275:  # R_AARCH64_ADR_PREL_PG_HI21
                delta = (s_addr >> 12) - (p_addr >> 12)
                immlo = delta & 0x3
                immhi = (delta >> 2) & 0x7ffff
                insn = (insn & ~((0x3 << 29) | (0x7ffff << 5))) | (immlo << 29) | (immhi << 5)
            elif r_type == 277:  # R_AARCH64_ADD_ABS_LO12_NC
                imm12 = s_addr & 0xfff
                insn = (insn & ~(0xfff << 10)) | (imm12 << 10)
            elif r_type == 278:  # R_AARCH64_LDST8_ABS_LO12_NC
                imm12 = s_addr & 0xfff
                insn = (insn & ~(0xfff << 10)) | (imm12 << 10)
            elif r_type == 284:  # R_AARCH64_LDST16_ABS_LO12_NC
                imm12 = (s_addr & 0xfff) >> 1
                insn = (insn & ~(0xfff << 10)) | (imm12 << 10)
            elif r_type == 285:  # R_AARCH64_LDST32_ABS_LO12_NC
                imm12 = (s_addr & 0xfff) >> 2
                insn = (insn & ~(0xfff << 10)) | (imm12 << 10)
            elif r_type == 286:  # R_AARCH64_LDST64_ABS_LO12_NC
                imm12 = (s_addr & 0xfff) >> 3
                insn = (insn & ~(0xfff << 10)) | (imm12 << 10)
            elif r_type == 299:  # R_AARCH64_LDST128_ABS_LO12_NC
                imm12 = (s_addr & 0xfff) >> 4
                insn = (insn & ~(0xfff << 10)) | (imm12 << 10)
            elif r_type in (282, 283):  # R_AARCH64_JUMP26 / CALL26
                imm26 = ((s_addr - p_addr) >> 2) & 0x3ffffff
                insn = (insn & ~0x3ffffff) | imm26
            else:
                raise RuntimeError(f"unsupported relocation type {r_type}")
            struct.pack_into("<I", buf, r_offset, insn)

    image = bytearray(cursor)
    for idx, _, _, _ in alloc:
        off = sec_vaddr[idx] - BASE_VADDR
        image[off:off + len(sec_buf[idx])] = sec_buf[idx]

    # ELF64 header
    ehdr = struct.pack(
        "<16sHHIQQQIHHHHHH",
        b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8,
        2,      # ET_EXEC
        183,    # EM_AARCH64
        1,      # EV_CURRENT
        entry_vaddr,
        ehdr_sz,
        0, 0,
        ehdr_sz,
        phdr_sz, 1,
        0, 0, 0,
    )
    # Single RWX PT_LOAD segment
    phdr = struct.pack(
        "<IIQQQQQQ",
        1,      # PT_LOAD
        7,      # PF_R | PF_W | PF_X
        0,
        BASE_VADDR,
        BASE_VADDR,
        len(image),
        len(image),
        0x1000,
    )
    image[:ehdr_sz] = ehdr
    image[ehdr_sz:ehdr_sz + phdr_sz] = phdr

    open(args.out, "wb").write(image)
    os.chmod(args.out, 0o755)
    print(f"wrote {args.out} ({len(image)} bytes, entry={hex(entry_vaddr)})")


if __name__ == "__main__":
    main()
