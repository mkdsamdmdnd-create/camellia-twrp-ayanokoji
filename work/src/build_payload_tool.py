#!/usr/bin/env python3
"""Minimal freestanding AArch64 ELF64 static linker supporting .text, .rodata, .data, and .bss."""
import os
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

PAGE_SIZE = 0x1000
BASE_VADDR = 0x400000

# AArch64 relocation types
R_AARCH64_ABS64 = 257
R_AARCH64_ABS32 = 258
R_AARCH64_PREL64 = 260
R_AARCH64_PREL32 = 261
R_AARCH64_ADR_PREL_LO21 = 274
R_AARCH64_ADR_PREL_PG_HI21 = 275
R_AARCH64_ADD_ABS_LO12_NC = 277
R_AARCH64_LDST8_ABS_LO12_NC = 278
R_AARCH64_JUMP26 = 282
R_AARCH64_CALL26 = 283
R_AARCH64_LDST16_ABS_LO12_NC = 284
R_AARCH64_LDST32_ABS_LO12_NC = 285
R_AARCH64_LDST64_ABS_LO12_NC = 286
R_AARCH64_LDST128_ABS_LO12_NC = 299


def align_up(v, a):
    return (v + a - 1) & ~(a - 1)


def sign_ext(v, bits):
    m = 1 << (bits - 1)
    return (v & (m - 1)) - (v & m)


def parse_obj(obj):
    if obj[:4] != b"\x7fELF" or obj[4] != 2:
        raise ValueError("Expected ELF64 object")
    shoff, = struct.unpack_from("<Q", obj, 40)
    shentsz, shnum, shstrndx = struct.unpack_from("<HHH", obj, 58)
    secs = []
    for i in range(shnum):
        o = shoff + i * shentsz
        sh_name, sh_type, sh_flags, sh_addr, sh_off, sh_size, sh_link, sh_info, sh_align, sh_entsz = (
            struct.unpack_from("<IIQQQQIIQQ", obj, o)
        )
        raw = b"" if (sh_type == 8 or sh_size == 0) else obj[sh_off:sh_off + sh_size]
        secs.append({
            "idx": i,
            "name_off": sh_name,
            "type": sh_type,
            "flags": sh_flags,
            "size": sh_size,
            "link": sh_link,
            "info": sh_info,
            "align": max(sh_align, 1),
            "entsz": sh_entsz,
            "raw": raw,
        })
    shstr = secs[shstrndx]["raw"]
    for s in secs:
        end = shstr.find(b"\0", s["name_off"])
        s["name"] = shstr[s["name_off"]:end].decode("utf8", "replace")
    return secs


def build_binary(src_path, out_path):
    obj_path = os.path.splitext(out_path)[0] + ".o"
    cmd = [
        "clang", "--target=aarch64-linux-gnu", "-O2", "-ffreestanding",
        "-fno-builtin", "-fno-stack-protector", "-fno-asynchronous-unwind-tables",
        "-fno-jump-tables", "-fno-pie", "-fno-common",
        "-Wall", "-Wextra", "-Wno-unused-function",
        "-c", src_path, "-o", obj_path,
    ]
    subprocess.run(cmd, check=True)
    with open(obj_path, "rb") as f:
        obj = f.read()

    secs = parse_obj(obj)
    shf_alloc = 0x2
    shf_write = 0x1

    rx_secs = []
    rw_secs = []
    bss_secs = []
    symtab_sec = None
    rela_secs = []

    for s in secs:
        if s["type"] == 2:
            symtab_sec = s
        elif s["type"] == 4:
            rela_secs.append(s)
        elif (s["flags"] & shf_alloc) and s["size"] > 0:
            if s["flags"] & shf_write:
                if s["type"] == 8:
                    bss_secs.append(s)
                else:
                    rw_secs.append(s)
            else:
                rx_secs.append(s)

    if symtab_sec is None:
        raise RuntimeError("No symbol table in object")

    ehdr_sz = 64
    num_ph = 2 if (rw_secs or bss_secs) else 1
    phdr_sz = 56
    rx_off = ehdr_sz + num_ph * phdr_sz

    # Layout RX segment (.text + .rodata)
    rx_buf = bytearray(rx_off)
    sec_vaddr = {}
    sec_foff = {}

    # Put .text first so entry is predictable, then remaining RX sections
    rx_ordered = sorted(rx_secs, key=lambda s: (0 if s["name"] == ".text" else 1, s["idx"]))
    cur_off = rx_off
    for s in rx_ordered:
        al = max(s["align"], 4)
        cur_off = align_up(cur_off, al)
        if len(rx_buf) < cur_off:
            rx_buf.extend(b"\0" * (cur_off - len(rx_buf)))
        sec_foff[s["idx"]] = cur_off
        sec_vaddr[s["idx"]] = BASE_VADDR + cur_off
        rx_buf.extend(s["raw"])
        cur_off += s["size"]
    rx_filesz = len(rx_buf)

    # Layout RW segment (.data followed by .bss) on next aligned file/vaddr boundary
    img_buf = rx_buf
    rw_foff = align_up(rx_filesz, 16)
    rw_vaddr = align_up(BASE_VADDR + rw_foff, PAGE_SIZE) + (rw_foff & (PAGE_SIZE - 1))
    rw_filesz = 0
    rw_memsz = 0
    if num_ph == 2:
        if len(img_buf) < rw_foff:
            img_buf.extend(b"\0" * (rw_foff - len(img_buf)))
        cur_rw = 0
        for s in rw_secs:
            al = max(s["align"], 8)
            cur_rw = align_up(cur_rw, al)
            pad = (rw_foff + cur_rw) - len(img_buf)
            if pad > 0:
                img_buf.extend(b"\0" * pad)
            sec_foff[s["idx"]] = rw_foff + cur_rw
            sec_vaddr[s["idx"]] = rw_vaddr + cur_rw
            img_buf.extend(s["raw"])
            cur_rw += s["size"]
        rw_filesz = len(img_buf) - rw_foff
        cur_memsz = cur_rw
        for s in bss_secs:
            al = max(s["align"], 8)
            cur_memsz = align_up(cur_memsz, al)
            sec_vaddr[s["idx"]] = rw_vaddr + cur_memsz
            cur_memsz += s["size"]
        rw_memsz = max(cur_memsz, rw_filesz)

    # Parse symbols
    strtab = secs[symtab_sec["link"]]["raw"]
    syms = []
    n_syms = symtab_sec["size"] // symtab_sec["entsz"]
    for i in range(n_syms):
        o = i * symtab_sec["entsz"]
        st_name, st_info, st_other, st_shndx, st_val, st_size = struct.unpack_from("<IBBHQQ", symtab_sec["raw"], o)
        end = strtab.find(b"\0", st_name)
        name = strtab[st_name:end].decode("utf8", "replace")
        syms.append((name, st_info, st_shndx, st_val, st_size))

    entry_vaddr = None
    for name, st_info, st_shndx, st_val, _ in syms:
        if name == "_start" and st_shndx in sec_vaddr:
            entry_vaddr = sec_vaddr[st_shndx] + st_val
            break
    if entry_vaddr is None:
        raise RuntimeError("_start symbol not found")

    # Apply relocations
    ldst_shifts = {
        R_AARCH64_LDST8_ABS_LO12_NC: 0,
        R_AARCH64_LDST16_ABS_LO12_NC: 1,
        R_AARCH64_LDST32_ABS_LO12_NC: 2,
        R_AARCH64_LDST64_ABS_LO12_NC: 3,
        R_AARCH64_LDST128_ABS_LO12_NC: 4,
    }

    for rsec in rela_secs:
        tidx = rsec["info"]
        if tidx not in sec_foff:
            continue
        base_foff = sec_foff[tidx]
        base_vaddr = sec_vaddr[tidx]
        for o in range(0, rsec["size"], rsec["entsz"]):
            r_off, r_info, r_add = struct.unpack_from("<QQq", rsec["raw"], o)
            sym_i = r_info >> 32
            rtype = r_info & 0xFFFFFFFF
            sname, _, s_shndx, s_val, _ = syms[sym_i]
            if s_shndx == 0:
                raise RuntimeError(f"Undefined external symbol: {sname}")
            if s_shndx not in sec_vaddr:
                raise RuntimeError(f"Symbol {sname} in unallocated section {s_shndx}")

            S = sec_vaddr[s_shndx] + s_val
            A = r_add
            P = base_vaddr + r_off
            foff = base_foff + r_off

            if rtype in (R_AARCH64_CALL26, R_AARCH64_JUMP26):
                insn, = struct.unpack_from("<I", img_buf, foff)
                delta = (S + A) - P
                assert (delta & 3) == 0, f"unaligned branch target {delta}"
                imm26 = (delta >> 2) & 0x3FFFFFF
                struct.pack_into("<I", img_buf, foff, (insn & 0xFC000000) | imm26)
            elif rtype == R_AARCH64_ADR_PREL_PG_HI21:
                insn, = struct.unpack_from("<I", img_buf, foff)
                pg_delta = ((S + A) & ~0xFFF) - (P & ~0xFFF)
                imm = pg_delta >> 12
                immlo = imm & 0x3
                immhi = (imm >> 2) & 0x7FFFF
                struct.pack_into("<I", img_buf, foff, (insn & 0x9F00001F) | (immlo << 29) | (immhi << 5))
            elif rtype == R_AARCH64_ADR_PREL_LO21:
                insn, = struct.unpack_from("<I", img_buf, foff)
                imm = (S + A) - P
                immlo = imm & 0x3
                immhi = (imm >> 2) & 0x7FFFF
                struct.pack_into("<I", img_buf, foff, (insn & 0x9F00001F) | (immlo << 29) | (immhi << 5))
            elif rtype == R_AARCH64_ADD_ABS_LO12_NC:
                insn, = struct.unpack_from("<I", img_buf, foff)
                imm12 = (S + A) & 0xFFF
                struct.pack_into("<I", img_buf, foff, (insn & 0xFFC003FF) | (imm12 << 10))
            elif rtype in ldst_shifts:
                insn, = struct.unpack_from("<I", img_buf, foff)
                sh = ldst_shifts[rtype]
                val = (S + A) & 0xFFF
                assert (val & ((1 << sh) - 1)) == 0, f"unaligned ldst reloc for {sname}: {val}"
                imm12 = val >> sh
                struct.pack_into("<I", img_buf, foff, (insn & 0xFFC003FF) | (imm12 << 10))
            elif rtype == R_AARCH64_PREL32:
                struct.pack_into("<i", img_buf, foff, (S + A) - P)
            elif rtype == R_AARCH64_PREL64:
                struct.pack_into("<q", img_buf, foff, (S + A) - P)
            elif rtype == R_AARCH64_ABS32:
                struct.pack_into("<I", img_buf, foff, (S + A) & 0xFFFFFFFF)
            elif rtype == R_AARCH64_ABS64:
                struct.pack_into("<Q", img_buf, foff, S + A)
            else:
                raise RuntimeError(f"Unsupported relocation type {rtype} for {sname}")

    # Write ELF64 Header + Program Headers
    ehdr = struct.pack(
        "<16sHHIQQQIHHHHHH",
        b"\x7fELF\x02\x01\x01\x00" + b"\0" * 8,
        2, 183, 1, entry_vaddr, ehdr_sz, 0, 0,
        ehdr_sz, phdr_sz, num_ph, 0, 0, 0,
    )
    phdrs = struct.pack(
        "<IIQQQQQQ",
        1, 5, 0, BASE_VADDR, BASE_VADDR, rx_filesz, rx_filesz, PAGE_SIZE,
    )
    if num_ph == 2:
        phdrs += struct.pack(
            "<IIQQQQQQ",
            1, 6, rw_foff, rw_vaddr, rw_vaddr, rw_filesz, rw_memsz, PAGE_SIZE,
        )

    img_buf[0:ehdr_sz] = ehdr
    img_buf[ehdr_sz:ehdr_sz + len(phdrs)] = phdrs

    with open(out_path, "wb") as f:
        f.write(img_buf)
    os.chmod(out_path, 0o755)
    print(f"Built {out_path} ({len(img_buf)} bytes, entry=0x{entry_vaddr:x}, rx={rx_filesz}, rw={rw_filesz}/{rw_memsz if num_ph == 2 else 0})")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(f"Usage: {sys.argv[0]} <src.c> <out_bin>")
    build_binary(sys.argv[1], sys.argv[2])
