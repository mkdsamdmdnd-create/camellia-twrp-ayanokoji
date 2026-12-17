#!/usr/bin/env python3
"""Offline test suite for payload_tool (A/B sideload wrapper, --status_fd progress,
parallel workers, verify_dev, vbmeta AVB patching, broken pipe, and fallback).
"""

import hashlib
import lzma
import os
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
import zipfile
import zlib

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_PATH = os.path.join(REPO_ROOT, "device", "xiaomi", "camellia", "tools", "payload_tool.c")


def pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def pb_tag_varint(fn: int, v: int) -> bytes:
    return pb_varint((fn << 3) | 0) + pb_varint(v)


def pb_tag_bytes(fn: int, b: bytes) -> bytes:
    return pb_varint((fn << 3) | 2) + pb_varint(len(b)) + b


def make_avb_vbmeta(size: int = 8192) -> bytes:
    buf = bytearray(size)
    auth_sz = 128
    aux_sz = 128
    buf[0:4] = b"AVB0"
    struct.pack_into(">QQIQQ", buf, 12, auth_sz, aux_sz, 2, 0, 32)
    struct.pack_into(">I", buf, 120, 0)  # flags = 0
    buf[256 + auth_sz : 256 + auth_sz + aux_sz] = b"\xA5" * aux_sz
    digest = hashlib.sha256(buf[:256] + buf[256 + auth_sz : 256 + auth_sz + aux_sz]).digest()
    buf[256 : 256 + 32] = digest
    return bytes(buf)


def build_crau_zip(zip_path: str, parts: list) -> None:
    """Build an uncompressed ZIP containing a valid CrAU v2 payload.bin.

    parts: list of (name, raw_bytes, op_types_cycle)
    Each 4096-byte block becomes one InstallOperation so multi-worker fork mode triggers.
    """
    bsize = 4096
    data_blob = bytearray()
    part_msgs = []
    for name, raw, op_cycle in parts:
        assert len(raw) % bsize == 0
        nblocks = len(raw) // bsize
        ops_msgs = []
        for blk in range(nblocks):
            chunk = raw[blk * bsize : (blk + 1) * bsize]
            if chunk == b"\x00" * bsize:
                op_type = 6  # ZERO
                blob = b""
            else:
                op_type = op_cycle[blk % len(op_cycle)]
                if op_type == 8:  # REPLACE_XZ
                    blob = lzma.compress(chunk, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC32)
                else:
                    op_type = 0  # REPLACE
                    blob = chunk
            doff = len(data_blob)
            data_blob.extend(blob)
            ext_msg = pb_tag_varint(1, blk) + pb_tag_varint(2, 1)
            op_msg = (
                pb_tag_varint(1, op_type)
                + (pb_tag_varint(2, doff) + pb_tag_varint(3, len(blob)) if op_type != 6 else b"")
                + pb_tag_bytes(6, ext_msg)
            )
            if op_type != 6:
                op_msg += pb_tag_bytes(8, hashlib.sha256(blob).digest())
            ops_msgs.append(op_msg)

        part_hash = hashlib.sha256(raw).digest()
        pinfo = pb_tag_varint(1, len(raw)) + pb_tag_bytes(2, part_hash)
        pmsg = pb_tag_bytes(1, name.encode()) + pb_tag_bytes(7, pinfo)
        for om in ops_msgs:
            pmsg += pb_tag_bytes(8, om)
        part_msgs.append(pmsg)

    manifest = pb_tag_varint(3, bsize) + b"".join(pb_tag_bytes(13, pm) for pm in part_msgs)
    payload = bytearray()
    payload.extend(b"CrAU")
    payload.extend(struct.pack(">Q", 2))
    payload.extend(struct.pack(">Q", len(manifest)))
    payload.extend(struct.pack(">I", 0))
    payload.extend(manifest)
    payload.extend(data_blob)

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("payload.bin", bytes(payload))


def make_misc_img(size: int = 8192) -> bytes:
    buf = bytearray(size)
    bc = bytearray(32)
    bc[0:4] = b"_a\x00\x00"
    bc[4:8] = struct.pack("<I", 0x42414342)  # BACB
    bc[8] = 1
    bc[9] = 2
    crc = zlib.crc32(bc[:28]) & 0xFFFFFFFF
    bc[28:32] = struct.pack("<I", crc)
    buf[2048:2080] = bc
    return bytes(buf)


def compile_host(out_bin: str, sanitizers: bool = False) -> None:
    cmd = ["clang", "-D__ANDROID_BUILD__", "-Wall", "-Wextra", "-Werror", "-o", out_bin, SRC_PATH]
    if sanitizers:
        cmd[2:2] = ["-fsanitize=address,undefined", "-fno-omit-frame-pointer", "-O1", "-g"]
    else:
        cmd[2:2] = ["-O2"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Compile failed ({cmd}):\n{res.stderr}")


def setup_fake_root(root: str, part_sizes: dict) -> None:
    os.makedirs(os.path.join(root, "proc"), exist_ok=True)
    os.makedirs(os.path.join(root, "dev", "block", "by-name"), exist_ok=True)
    os.makedirs(os.path.join(root, "system", "bin"), exist_ok=True)
    with open(os.path.join(root, "proc", "cmdline"), "w") as f:
        f.write("console=ttyS0 androidboot.slot_suffix=_a quiet\n")
    with open(os.path.join(root, "proc", "mounts"), "w") as f:
        f.write("tmpfs /tmp tmpfs rw 0 0\n")
    with open(os.path.join(root, "dev", "block", "by-name", "misc"), "wb") as f:
        f.write(make_misc_img())
    for name, sz in part_sizes.items():
        for sfx, fill in (("_a", b"\x11"), ("_b", b"\x22")):
            p = os.path.join(root, "dev", "block", "by-name", name + sfx)
            with open(p, "wb") as f:
                f.write(fill * (sz + 4096))


class PayloadToolProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.mkdtemp(prefix="test_payload_tool_")
        cls.bin_o2 = os.path.join(cls.tmpdir, "payload_tool_o2")
        compile_host(cls.bin_o2, sanitizers=False)
        cls.bin_asan = os.path.join(cls.tmpdir, "payload_tool_asan")
        compile_host(cls.bin_asan, sanitizers=True)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _build_fixture(self, tag: str):
        case_dir = os.path.join(self.tmpdir, tag)
        root = os.path.join(case_dir, "root")
        os.makedirs(case_dir, exist_ok=True)
        # >32 ops total across multiple partitions to exercise multi-worker clone + XZ + ZERO + REPLACE
        boot_raw = bytearray()
        for i in range(48):
            if i % 7 == 0:
                boot_raw.extend(b"\x00" * 4096)
            else:
                boot_raw.extend(bytes([(i * 37 + j) & 0xFF for j in range(4096)]))
        vboot_raw = bytearray()
        for i in range(36):
            vboot_raw.extend(bytes([((i + 11) * 53 + j) & 0xFF for j in range(4096)]))
        vbmeta_raw = make_avb_vbmeta(8192)

        parts = [
            ("boot", bytes(boot_raw), [0, 8]),
            ("vendor_boot", bytes(vboot_raw), [8, 0]),
            ("vbmeta", vbmeta_raw, [0]),
        ]
        zip_path = os.path.join(case_dir, "ota.zip")
        build_crau_zip(zip_path, parts)
        setup_fake_root(root, {n: len(d) for n, d, _ in parts})
        return case_dir, root, zip_path, {n: d for n, d, _ in parts}

    def _run_sideload(self, bin_path: str, case_dir: str, root: str, zip_path: str, use_asan: bool, space_fd: bool = False):
        link_path = os.path.join(case_dir, "update_engine_sideload")
        if os.path.lexists(link_path):
            os.unlink(link_path)
        os.symlink(bin_path, link_path)

        r_fd, w_fd = os.pipe()
        cmd = [link_path, f"--payload=file://{zip_path}", f"--root={root}"]
        if space_fd:
            cmd.extend(["--status_fd", str(w_fd)])
        else:
            cmd.append(f"--status_fd={w_fd}")
        if use_asan:
            cmd = ["setarch", "x86_64", "-R"] + cmd

        env = os.environ.copy()
        env["ASAN_OPTIONS"] = "detect_leaks=0"
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(w_fd,),
            env=env,
        )
        os.close(w_fd)
        chunks = []
        while True:
            buf = os.read(r_fd, 4096)
            if not buf:
                break
            chunks.append(buf)
        os.close(r_fd)
        out_b, err_b = proc.communicate(timeout=30)
        return proc.returncode, b"".join(chunks).decode("utf-8", errors="replace"), out_b.decode(), err_b.decode()

    def _assert_valid_progress_and_writes(self, rc, pipe_text, stdout_text, stderr_text, root, expected):
        self.assertEqual(rc, 0, msg=f"rc={rc}\nstdout:\n{stdout_text}\nstderr:\n{stderr_text}")
        lines = [ln for ln in pipe_text.splitlines() if ln.strip()]
        self.assertGreaterEqual(len(lines), 5, msg=f"Too few progress lines: {lines!r}")
        self.assertNotIn("global_progress", pipe_text)
        self.assertEqual(lines[0], "progress 1.0 0", msg=f"Expected 'progress 1.0 0' first, got {lines!r}")

        pat = re.compile(r"^set_progress (\d\.\d{4})$")
        vals = []
        for ln in lines[1:]:
            m = pat.match(ln)
            self.assertIsNotNone(m, msg=f"Invalid progress line: {ln!r}")
            vals.append(float(m.group(1)))

        self.assertEqual(vals[0], 0.0, msg=f"Expected 0.0000 start, got {vals}")
        self.assertEqual(vals[-1], 1.0, msg=f"Expected 1.0000 end, got {vals}")
        self.assertTrue(any(0.0 < v < 0.9 for v in vals), msg=f"Missing write-phase progress: {vals}")
        self.assertTrue(any(0.9 <= v < 1.0 for v in vals), msg=f"Missing verify-phase progress: {vals}")
        for prev, cur in zip(vals, vals[1:]):
            self.assertGreater(cur, prev, msg=f"Non-monotonic progress: {vals}")

        # Verify target slot _b received exact contents; _a untouched
        for name in ("boot", "vendor_boot"):
            with open(os.path.join(root, "dev", "block", "by-name", f"{name}_b"), "rb") as f:
                got = f.read(len(expected[name]))
            self.assertEqual(got, expected[name], msg=f"{name}_b mismatch")
            with open(os.path.join(root, "dev", "block", "by-name", f"{name}_a"), "rb") as f:
                untouched = f.read(len(expected[name]))
            self.assertEqual(untouched, b"\x11" * len(expected[name]), msg=f"{name}_a was modified!")

        # Verify vbmeta_b AVB flags |= 3 + valid AVB hash
        with open(os.path.join(root, "dev", "block", "by-name", "vbmeta_b"), "rb") as f:
            vbm = f.read(len(expected["vbmeta"]))
        self.assertEqual(struct.unpack_from(">I", vbm, 120)[0], 3)
        auth_sz, aux_sz = struct.unpack_from(">QQ", vbm, 12)
        want_hash = hashlib.sha256(vbm[:256] + vbm[256 + auth_sz : 256 + auth_sz + aux_sz]).digest()
        self.assertEqual(vbm[256 : 256 + 32], want_hash)

        # Verify misc active slot switched to _b
        with open(os.path.join(root, "dev", "block", "by-name", "misc"), "rb") as f:
            misc = f.read(8192)
        self.assertEqual(misc[2048:2050], b"_b")
        expected_crc = zlib.crc32(misc[2048:2076]) & 0xFFFFFFFF
        self.assertEqual(struct.unpack_from("<I", misc, 2076)[0], expected_crc)

    def test_progress_o2_and_space_fd(self) -> None:
        case_dir, root, zip_path, expected = self._build_fixture("o2")
        rc, pipe_txt, out_txt, err_txt = self._run_sideload(self.bin_o2, case_dir, root, zip_path, use_asan=False, space_fd=True)
        self._assert_valid_progress_and_writes(rc, pipe_txt, out_txt, err_txt, root, expected)

    def test_progress_asan_ubsan(self) -> None:
        case_dir, root, zip_path, expected = self._build_fixture("asan")
        rc, pipe_txt, out_txt, err_txt = self._run_sideload(self.bin_asan, case_dir, root, zip_path, use_asan=True, space_fd=False)
        self._assert_valid_progress_and_writes(rc, pipe_txt, out_txt, err_txt, root, expected)

    def test_broken_status_pipe_does_not_abort(self) -> None:
        case_dir, root, zip_path, expected = self._build_fixture("broken_pipe")
        link_path = os.path.join(case_dir, "update_engine_sideload")
        os.symlink(self.bin_o2, link_path)
        r_fd, w_fd = os.pipe()
        os.close(r_fd)  # Immediate EPIPE on first status write!
        proc = subprocess.run(
            [link_path, f"--payload=file://{zip_path}", f"--root={root}", f"--status_fd={w_fd}"],
            pass_fds=(w_fd,),
            capture_output=True,
            text=True,
            timeout=30,
        )
        os.close(w_fd)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertRegex(proc.stderr, r"payload_tool: status_fd=\d+ write failed errno=32")
        with open(os.path.join(root, "dev", "block", "by-name", "boot_b"), "rb") as f:
            self.assertEqual(f.read(len(expected["boot"])), expected["boot"])

    def test_fallback_preserves_status_fd_and_args(self) -> None:
        case_dir = os.path.join(self.tmpdir, "fallback")
        root = os.path.join(case_dir, "root")
        setup_fake_root(root, {"boot": 8192})

        # Create dummy ZIP with no payload.bin (must fall back cleanly)
        non_crau = os.path.join(case_dir, "delta_or_other.zip")
        with zipfile.ZipFile(non_crau, "w") as zf:
            zf.writestr("META-INF/com/google/android/updater-script", "ui_print hi;\n")

        args_dump = os.path.join(case_dir, "orig_args.txt")
        orig_bin = os.path.join(root, "system", "bin", "update_engine_sideload.orig")
        with open(orig_bin, "w") as f:
            f.write(
                f"""#!/usr/bin/env python3
import os, sys
with open({args_dump!r}, "w") as out:
    out.write("\\n".join(sys.argv[1:]))
for a in sys.argv[1:]:
    if a.startswith("--status_fd="):
        fd = int(a.split("=", 1)[1])
        os.write(fd, b"set_progress 0.42\\n")
sys.exit(0)
"""
            )
        os.chmod(orig_bin, 0o755)

        link_path = os.path.join(case_dir, "update_engine_sideload")
        os.symlink(self.bin_o2, link_path)

        r_fd, w_fd = os.pipe()
        cmd = [link_path, f"--payload=file://{non_crau}", f"--status_fd={w_fd}", f"--root={root}", "--headers=foo"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(w_fd,))
        os.close(w_fd)
        pipe_bytes = b""
        while True:
            b = os.read(r_fd, 4096)
            if not b:
                break
            pipe_bytes += b
        os.close(r_fd)
        out_b, err_b = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, msg=err_b.decode())
        self.assertEqual(pipe_bytes.decode(), "set_progress 0.42\n")
        with open(args_dump) as f:
            received = f.read().splitlines()
        self.assertEqual(received, cmd[1:])


if __name__ == "__main__":
    unittest.main(verbosity=2)
