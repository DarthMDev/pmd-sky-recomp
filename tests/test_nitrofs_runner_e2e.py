#!/usr/bin/env python3
"""End-to-end NitroFS zero-recompile runtime mounting tests against real nds_runner.

Builds a clean-room synthetic Nintendo DS ROM containing a tiny ARMv4T guest
program that reads the FAT and NitroFS payloads over emulated Slot-1 hardware
registers (AUXSPICNT 0x040001A0, CARDCMD 0x040001A8, ROMCTRL 0x040001A4,
CARDDATA 0x04100010), then executes real `nds_runner` with --mods-manifest and
--mods-dir to prove:
  1. Baseline reads original asset bytes and original payload length.
  2. Single mod replaces target asset bytes & grows length without modifying ROM on disk.
  3. Clean base ROM SHA-1 stays identical before and during modded execution.
  4. Multiple layers resolve deterministically by (priority, id), preserving untouched
     files and unmapped overlay FAT entries.
  5. Clearing/disabling mods reverts cleanly to baseline bytes.
  6. Invalid paths, missing/malformed manifests, mutually exclusive flags, and
     symlinks fail closed with non-zero exit code.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tools.sky_mod_packer import _nds_crc16

OVERLAY_MAGIC = 0x4F564C30  # "0LVO" / LE bytes b"0LVO" -> wait: LE word read
UNTOUCHED_MAGIC = 0x53544159  # LE word "YATS" / b"YATS"
BASE_MAGIC = 0x42415345       # "ESAB"
MOD_A_MAGIC = 0x4D4F4441      # "ADOM"
MOD_B_MAGIC = 0x4D4F4442      # "BDOM"
MOD_Z_MAGIC = 0x4D4F445A      # "ZDOM"

EXPLICIT_RUNNER_PATH: Optional[Path] = None


def resolve_runner_path() -> Optional[Path]:
    if EXPLICIT_RUNNER_PATH is not None:
        return EXPLICIT_RUNNER_PATH
    env_runner = os.environ.get("SKY_E2E_RUNNER")
    if env_runner:
        return Path(env_runner)
    exe_name = "nds_runner.exe" if sys.platform == "win32" else "nds_runner"
    for candidate in (
        REPO_ROOT / "build" / "runner-fallback" / exe_name,
        REPO_ROOT / "build" / "runner" / exe_name,
    ):
        if candidate.is_file():
            return candidate
    return None


def assemble_arm9_card_reader_program() -> bytes:
    """Assemble a clean-room ARM9 machine-code probe that reads NitroFS over Slot-1."""
    words: list[int] = []
    labels: dict[str, int] = {}
    branch_fixups: list[tuple[int, str, bool]] = []
    ldr_lit_fixups: list[tuple[int, str, int]] = []  # (inst_idx, lit_name, rd)
    literals: dict[str, int] = {}
    literal_order: list[str] = []

    COND_EQ = 0x0
    COND_NE = 0x1
    COND_AL = 0xE

    def label(name: str) -> None:
        labels[name] = len(words)

    def emit(word: int) -> None:
        words.append(word & 0xFFFFFFFF)

    def dp_reg(cond: int, op: int, s: int, rn: int, rd: int, rm: int, shift_imm: int = 0, shift_type: int = 0) -> None:
        word = (cond << 28) | (op << 21) | (s << 20) | (rn << 16) | (rd << 12) | (shift_imm << 7) | (shift_type << 5) | rm
        emit(word)

    def dp_imm(cond: int, op: int, s: int, rn: int, rd: int, imm8: int, rot4: int = 0) -> None:
        word = (cond << 28) | (1 << 25) | (op << 21) | (s << 20) | (rn << 16) | (rd << 12) | (rot4 << 8) | (imm8 & 0xFF)
        emit(word)

    def mov_imm(rd: int, imm8: int, cond: int = COND_AL) -> None:
        dp_imm(cond, 0xD, 0, 0, rd, imm8)

    def mov_reg(rd: int, rm: int, cond: int = COND_AL) -> None:
        dp_reg(cond, 0xD, 0, 0, rd, rm)

    def orr_lsl(rd: int, rn: int, rm: int, shift_imm: int, cond: int = COND_AL) -> None:
        dp_reg(cond, 0xC, 0, rn, rd, rm, shift_imm=shift_imm, shift_type=0)

    def orr_lsr(rd: int, rn: int, rm: int, shift_imm: int, cond: int = COND_AL) -> None:
        dp_reg(cond, 0xC, 0, rn, rd, rm, shift_imm=shift_imm, shift_type=1)

    def and_reg(rd: int, rn: int, rm: int, cond: int = COND_AL) -> None:
        dp_reg(cond, 0x0, 0, rn, rd, rm)

    def and_imm(rd: int, rn: int, imm8: int, rot4: int = 0, cond: int = COND_AL) -> None:
        dp_imm(cond, 0x0, 0, rn, rd, imm8, rot4=rot4)

    def add_imm(rd: int, rn: int, imm8: int, cond: int = COND_AL) -> None:
        dp_imm(cond, 0x4, 0, rn, rd, imm8)

    def sub_reg(rd: int, rn: int, rm: int, cond: int = COND_AL) -> None:
        dp_reg(cond, 0x2, 0, rn, rd, rm)

    def cmp_reg(rn: int, rm: int, cond: int = COND_AL) -> None:
        dp_reg(cond, 0xA, 1, rn, 0, rm)

    def tst_reg(rn: int, rm: int, cond: int = COND_AL) -> None:
        dp_reg(cond, 0x8, 1, rn, 0, rm)

    def ldr_imm(rd: int, rn: int, offset: int = 0, cond: int = COND_AL) -> None:
        assert 0 <= offset < 4096
        emit((cond << 28) | (1 << 26) | (1 << 24) | (1 << 23) | (1 << 20) | (rn << 16) | (rd << 12) | offset)

    def str_imm(rd: int, rn: int, offset: int = 0, cond: int = COND_AL) -> None:
        assert 0 <= offset < 4096
        emit((cond << 28) | (1 << 26) | (1 << 24) | (1 << 23) | (rn << 16) | (rd << 12) | offset)

    def strh_imm(rd: int, rn: int, offset: int = 0, cond: int = COND_AL) -> None:
        assert 0 <= offset < 256
        imm_hi = (offset >> 4) & 0xF
        imm_lo = offset & 0xF
        emit((cond << 28) | (1 << 24) | (1 << 23) | (1 << 22) | (rn << 16) | (rd << 12) | (imm_hi << 8) | 0xB0 | imm_lo)

    def ldr_lit(rd: int, name: str, value: int) -> None:
        if name not in literals:
            literals[name] = value
            literal_order.append(name)
        idx = len(words)
        emit(0)
        ldr_lit_fixups.append((idx, name, rd))

    def branch(target: str, link: bool = False, cond: int = COND_AL) -> None:
        idx = len(words)
        emit((cond << 28) | (0x5 << 25) | ((1 if link else 0) << 24))
        branch_fixups.append((idx, target, link))

    # --- ARM9 entry (at 0x02000000) ---
    # Register map:
    #   R10 = 0x040001A0 (Slot-1 control regs: +0 AUXSPICNT, +4 ROMCTRL, +8 CARDCMD0, +12 CARDCMD1)
    #   R11 = 0x04100010 (CARDDATA)
    #   R9  = 0x00800000 (DRQ ready bit)
    #   R8  = fat_off (from [0x027FFE48])
    ldr_lit(10, "io_slot1", 0x040001A0)
    ldr_lit(11, "carddata", 0x04100010)
    ldr_lit(9, "drq_bit", 0x00800000)
    ldr_lit(1, "hdr_fat_ptr", 0x027FFE48)
    ldr_imm(8, 1, 0)  # R8 = fat_off

    # Ensure AUXSPICNT = 0x8000 (enabled, Slot-1 ROM mode)
    ldr_lit(1, "aux_rom", 0x00008000)
    strh_imm(1, 10, 0)

    # Read FID 0 (overlay) start -> check first 4 bytes == OVERLAY_MAGIC
    mov_reg(4, 8)
    branch("read_card_word", link=True)
    # R4 = ov0_start
    branch("read_card_word", link=True)
    ldr_lit(1, "ov_magic", OVERLAY_MAGIC)
    cmp_reg(4, 1)
    mov_imm(7, 1, cond=COND_EQ)
    mov_imm(7, 0, cond=COND_NE)

    # Read FID 2 (data/untouched.bin, FAT entry at fat_off + 16) -> check == UNTOUCHED_MAGIC
    add_imm(4, 8, 16)
    branch("read_card_word", link=True)
    branch("read_card_word", link=True)
    ldr_lit(1, "untouched_magic", UNTOUCHED_MAGIC)
    cmp_reg(4, 1)
    mov_imm(2, 1, cond=COND_EQ)
    mov_imm(2, 0, cond=COND_NE)
    orr_lsl(7, 7, 2, 8)  # R7 = (untouched_ok << 8) | overlay_ok

    # Read FID 1 (data/target.bin, FAT entry at fat_off + 8): start and end
    add_imm(4, 8, 8)
    branch("read_card_word", link=True)
    mov_reg(3, 4)  # R3 = target_start

    add_imm(4, 8, 12)
    branch("read_card_word", link=True)
    sub_reg(1, 4, 3)  # R1 = target_len = end - start
    orr_lsl(12, 7, 1, 16)  # R12 = (len << 16) | (untouched_ok << 8) | overlay_ok

    # Read first 4 bytes of target.bin into R0
    mov_reg(4, 3)
    branch("read_card_word", link=True)
    mov_reg(0, 4)

    label("halt")
    branch("halt")

    # Subroutine: read_card_word(R4 = rom_addr) -> R4 = 32-bit word
    # Uses R5, R6
    label("read_card_word")
    mov_imm(5, 0xB7)
    ldr_lit(6, "mask_b3", 0xFF000000)
    and_reg(6, 4, 6)
    orr_lsr(5, 5, 6, 16)  # (addr >> 24) << 8
    ldr_lit(6, "mask_b2", 0x00FF0000)
    and_reg(6, 4, 6)
    orr_lsl(5, 5, 6, 0)   # (addr >> 16) << 16
    ldr_lit(6, "mask_b1", 0x0000FF00)
    and_reg(6, 4, 6)
    orr_lsl(5, 5, 6, 16)  # ((addr >> 8) & FF) << 24
    str_imm(5, 10, 8)     # CARDCMD[0..3]
    and_imm(6, 4, 0xFF)
    str_imm(6, 10, 12)    # CARDCMD[4..7]
    ldr_lit(5, "romctrl_read4", 0xA7000000)
    str_imm(5, 10, 4)     # start 4-byte transfer
    label("wait_drq")
    ldr_imm(5, 10, 4)
    tst_reg(5, 9)
    branch("wait_drq", cond=COND_EQ)
    ldr_imm(4, 11, 0)     # read CARDDATA
    emit(0xE12FFF1E)      # bx lr

    # Place literal pool aligned right after code
    lit_offsets: dict[str, int] = {}
    for name in literal_order:
        lit_offsets[name] = len(words)
        emit(literals[name])

    for idx, target, _link in branch_fixups:
        offset = labels[target] - (idx + 2)
        words[idx] = (words[idx] & 0xFF000000) | (offset & 0x00FFFFFF)

    for idx, name, rd in ldr_lit_fixups:
        byte_off = (lit_offsets[name] - (idx + 2)) * 4
        assert 0 <= byte_off < 4096
        words[idx] = (COND_AL << 28) | (1 << 26) | (1 << 24) | (1 << 23) | (1 << 20) | (15 << 16) | (rd << 12) | byte_off

    return b"".join(struct.pack("<I", w) for w in words)


def build_synthetic_probe_rom(
    overlay0_bytes: bytes,
    target_bytes: bytes,
    untouched_bytes: bytes,
) -> bytes:
    """Create a 128 KiB power-of-two direct-boot NDS ROM with ARM9 Slot-1 reader."""
    arm9_code = assemble_arm9_card_reader_program()
    arm7_code = struct.pack("<I", 0xEAFFFFFE)  # b .

    # FNT with root dir (0xF000) -> subdir `data` (0xF001) -> target.bin (fid 1), untouched.bin (fid 2).
    # fid 0 is unmapped (overlay0).
    data_sub = bytearray()
    for fname in (b"target.bin", b"untouched.bin"):
        data_sub.append(len(fname))
        data_sub.extend(fname)
    data_sub.append(0x00)

    root_sub = bytearray()
    root_sub.append(0x80 | len(b"data"))
    root_sub.extend(b"data")
    root_sub.extend(struct.pack("<H", 0xF001))
    root_sub.append(0x00)

    dir_table_sz = 16
    root_sub_off = dir_table_sz
    data_sub_off = root_sub_off + len(root_sub)
    fnt = bytearray(data_sub_off + len(data_sub))
    struct.pack_into("<IHH", fnt, 0, root_sub_off, 1, 2)
    struct.pack_into("<IHH", fnt, 8, data_sub_off, 1, 0xF000)
    fnt[root_sub_off:data_sub_off] = root_sub
    fnt[data_sub_off:] = data_sub
    while len(fnt) % 4 != 0:
        fnt.append(0x00)

    rom = bytearray(0x8000)
    rom[0x00:0x0C] = b"SKY_E2E_TEST"
    rom[0x0C:0x10] = b"YKEA"

    # Place ARM9 at >= 0x8000 (no secure area required, and Card 0xB7 reads >= 0x8000 directly).
    arm9_off = len(rom)
    rom.extend(arm9_code)
    while len(rom) % 4 != 0:
        rom.append(0x00)

    arm7_off = len(rom)
    rom.extend(arm7_code)
    while len(rom) % 4 != 0:
        rom.append(0x00)

    # Overlay 0 (fid 0) unmapped FAT data placed before FNT/FAT (like retail DS ROMs)
    ov0_off = len(rom)
    rom.extend(overlay0_bytes)
    ov0_end = len(rom)
    while len(rom) % 4 != 0:
        rom.append(0x00)

    fnt_off = len(rom)
    rom.extend(fnt)
    fat_off = len(rom)
    fat_sz = 3 * 8
    rom.extend(b"\x00" * fat_sz)

    target_off = len(rom)
    rom.extend(target_bytes)
    target_end = len(rom)
    while len(rom) % 4 != 0:
        rom.append(0x00)

    untouched_off = len(rom)
    rom.extend(untouched_bytes)
    untouched_end = len(rom)
    while len(rom) % 4 != 0:
        rom.append(0x00)

    struct.pack_into("<II", rom, fat_off + 0, ov0_off, ov0_end)
    struct.pack_into("<II", rom, fat_off + 8, target_off, target_end)
    struct.pack_into("<II", rom, fat_off + 16, untouched_off, untouched_end)

    used_sz = len(rom)
    # 128 KiB power-of-two capacity
    target_sz = 0x20000
    rom.extend(b"\xff" * (target_sz - len(rom)))

    struct.pack_into("<IIII", rom, 0x20, arm9_off, 0x02000000, 0x02000000, len(arm9_code))
    struct.pack_into("<IIII", rom, 0x30, arm7_off, 0x02380000, 0x02380000, len(arm7_code))
    struct.pack_into("<IIII", rom, 0x40, fnt_off, len(fnt), fat_off, fat_sz)
    rom[0x14] = 0  # 128 KiB << 0 == 128 KiB
    struct.pack_into("<I", rom, 0x80, used_sz)
    struct.pack_into("<H", rom, 0x15E, _nds_crc16(bytes(rom[:0x15E])))
    return bytes(rom)


class TestNitroFSRunnerE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        runner = resolve_runner_path()
        if runner is None or not runner.is_file():
            if EXPLICIT_RUNNER_PATH is not None or os.environ.get("SKY_E2E_RUNNER"):
                raise AssertionError(f"Requested runner binary not found: {runner}")
            raise unittest.SkipTest("nds_runner binary not built yet (skipping live E2E check)")
        cls.runner_bin = runner.resolve()

    def _run_probe(
        self,
        console_dir: Path,
        rom_path: Path,
        extra_args: list[str],
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            str(self.runner_bin),
            str(console_dir),
            "50000",
            "--boot",
            "direct",
            "--freebios",
            "--generated-firmware",
            "--no-save",
            "--no-coverage-manifest",
            "--rom",
            str(rom_path),
            *extra_args,
        ]
        try:
            return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
        except subprocess.TimeoutExpired as exc:
            raise AssertionError(
                f"nds_runner timed out after 30s for cmd={cmd}\nSTDOUT:\n{exc.stdout}\nSTDERR:\n{exc.stderr}"
            ) from exc

    @staticmethod
    def _parse_arm9_regs(stderr: str) -> tuple[int, int]:
        m = re.search(r"ARM9:\s+PC=[0-9A-F]+\s+.*?R0=([0-9A-F]{8})\s+R12=([0-9A-F]{8})", stderr)
        if not m:
            raise AssertionError(f"Could not parse ARM9 register dump from stderr:\n{stderr}")
        return int(m.group(1), 16), int(m.group(2), 16)

    def test_zero_recompile_runtime_mounting_e2e(self) -> None:
        base_target = struct.pack("<I", BASE_MAGIC) + b"__BASE_TARGET__"  # 19 bytes
        base_untouched = struct.pack("<I", UNTOUCHED_MAGIC) + b"_STAY"
        base_overlay = struct.pack("<I", OVERLAY_MAGIC) + b"_OV0"
        rom_bytes = build_synthetic_probe_rom(base_overlay, base_target, base_untouched)
        base_sha1 = hashlib.sha1(rom_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            console_dir = root / "console"
            console_dir.mkdir(parents=True)
            rom_path = root / "probe.nds"
            rom_path.write_bytes(rom_bytes)

            # 1. Baseline unmodded run
            res_base = self._run_probe(console_dir, rom_path, [])
            self.assertEqual(res_base.returncode, 0, msg=res_base.stderr)
            self.assertIn(f"SHA-1 {base_sha1}", res_base.stderr)
            r0, r12 = self._parse_arm9_regs(res_base.stderr)
            self.assertEqual(r0, BASE_MAGIC)
            self.assertEqual(r12 >> 16, len(base_target))
            self.assertEqual(r12 & 0xFFFF, 0x0101)  # untouched_ok=1, overlay_ok=1

            # 2. Single longer replacement via --mods-manifest
            mod_a_bytes = struct.pack("<I", MOD_A_MAGIC) + (b"X" * 64)  # 68 bytes (longer)
            mods_dir = root / "mods"
            mod_a_dir = mods_dir / "mod_a"
            (mod_a_dir / "romfs" / "data").mkdir(parents=True)
            (mod_a_dir / "mod.toml").write_text('id = "mod_a"\npriority = 10\n', encoding="utf-8")
            (mod_a_dir / "romfs" / "data" / "target.bin").write_bytes(mod_a_bytes)

            manifest_one = root / "active_one.json"
            manifest_one.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "enabled_mods": [
                            {
                                "id": "mod_a",
                                "name": "Mod A",
                                "priority": 10,
                                "folder": str(mod_a_dir),
                                "file_count": 1,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            res_mod1 = self._run_probe(console_dir, rom_path, ["--mods-manifest", str(manifest_one)])
            self.assertEqual(res_mod1.returncode, 0, msg=res_mod1.stderr)
            self.assertIn(f"base SHA-1 {base_sha1} preserved", res_mod1.stderr)
            self.assertIn("[mods] mounted 1 layer(s), 1 file(s) overridden", res_mod1.stderr)
            r0, r12 = self._parse_arm9_regs(res_mod1.stderr)
            self.assertEqual(r0, MOD_A_MAGIC)
            self.assertEqual(r12 >> 16, len(mod_a_bytes))
            self.assertEqual(r12 & 0xFFFF, 0x0101)
            # On-disk clean ROM must remain untouched!
            self.assertEqual(hashlib.sha1(rom_path.read_bytes()).hexdigest(), base_sha1)

            # 3. Multi-layer priority + tie-break conflict resolution (shorter winner payload)
            mod_b_bytes = struct.pack("<I", MOD_B_MAGIC) + b"B"  # 5 bytes, priority 50
            mod_z_bytes = struct.pack("<I", MOD_Z_MAGIC) + b"Z_WINS"  # 10 bytes, priority 50 (tie -> "mod_z" > "mod_b")
            mod_b_dir = mods_dir / "mod_b"
            mod_z_dir = mods_dir / "mod_z"
            (mod_b_dir / "romfs" / "data").mkdir(parents=True)
            (mod_z_dir / "romfs" / "data").mkdir(parents=True)
            (mod_b_dir / "mod.toml").write_text('id = "mod_b"\npriority = 50\n', encoding="utf-8")
            (mod_z_dir / "mod.toml").write_text('id = "mod_z"\npriority = 50\n', encoding="utf-8")
            (mod_b_dir / "romfs" / "data" / "target.bin").write_bytes(mod_b_bytes)
            (mod_z_dir / "romfs" / "data" / "target.bin").write_bytes(mod_z_bytes)

            manifest_multi = root / "active_multi.json"
            manifest_multi.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "enabled_mods": [
                            {"id": "mod_z", "priority": 50, "folder": str(mod_z_dir)},
                            {"id": "mod_b", "priority": 50, "folder": str(mod_b_dir)},
                            {"id": "mod_a", "priority": 10, "folder": str(mod_a_dir)},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res_multi = self._run_probe(console_dir, rom_path, ["--mods-manifest", str(manifest_multi)])
            self.assertEqual(res_multi.returncode, 0, msg=res_multi.stderr)
            self.assertIn("[mods] conflict 'data/target.bin': mod_a -> mod_b -> mod_z (winner: mod_z)", res_multi.stderr)
            r0, r12 = self._parse_arm9_regs(res_multi.stderr)
            self.assertEqual(r0, MOD_Z_MAGIC)
            self.assertEqual(r12 >> 16, len(mod_z_bytes))
            self.assertEqual(r12 & 0xFFFF, 0x0101)

            # 4. Disabled manifest (enabled_mods: []) cleanly reverts to baseline
            manifest_empty = root / "active_empty.json"
            manifest_empty.write_text(json.dumps({"version": 1, "enabled_mods": []}), encoding="utf-8")
            res_empty = self._run_probe(console_dir, rom_path, ["--mods-manifest", str(manifest_empty)])
            self.assertEqual(res_empty.returncode, 0, msg=res_empty.stderr)
            r0, r12 = self._parse_arm9_regs(res_empty.stderr)
            self.assertEqual(r0, BASE_MAGIC)
            self.assertEqual(r12 >> 16, len(base_target))
            self.assertEqual(r12 & 0xFFFF, 0x0101)

            # 5. Direct --mods-dir execution reads winner from mod.toml priorities
            res_dir = self._run_probe(console_dir, rom_path, ["--mods-dir", str(mods_dir)])
            self.assertEqual(res_dir.returncode, 0, msg=res_dir.stderr)
            r0, r12 = self._parse_arm9_regs(res_dir.stderr)
            self.assertEqual(r0, MOD_Z_MAGIC)
            self.assertEqual(r12 >> 16, len(mod_z_bytes))

            # 6. Fail-closed negative cases
            # 6a. Mutually exclusive CLI flags
            res_both = self._run_probe(
                console_dir, rom_path, ["--mods-manifest", str(manifest_one), "--mods-dir", str(mods_dir)]
            )
            self.assertEqual(res_both.returncode, 2, msg=res_both.stderr)
            self.assertIn("--mods-manifest and --mods-dir cannot be used together", res_both.stderr)

            # 6a-2. Missing or empty --mods-manifest / --mods-dir value
            res_missing_val = self._run_probe(console_dir, rom_path, ["--mods-manifest"])
            self.assertEqual(res_missing_val.returncode, 2, msg=res_missing_val.stderr)
            self.assertIn("missing path after --mods-manifest", res_missing_val.stderr)

            res_empty_val = self._run_probe(console_dir, rom_path, ["--mods-dir", ""])
            self.assertEqual(res_empty_val.returncode, 2, msg=res_empty_val.stderr)
            self.assertIn("missing path after --mods-dir", res_empty_val.stderr)

            # 6b. Missing manifest
            res_missing = self._run_probe(console_dir, rom_path, ["--mods-manifest", str(root / "missing.json")])
            self.assertEqual(res_missing.returncode, 1, msg=res_missing.stderr)
            self.assertIn("NitroFS mod mounting failed", res_missing.stderr)

            # 6c. Malformed JSON
            bad_json = root / "bad.json"
            bad_json.write_text("{not json", encoding="utf-8")
            res_bad_json = self._run_probe(console_dir, rom_path, ["--mods-manifest", str(bad_json)])
            self.assertEqual(res_bad_json.returncode, 1, msg=res_bad_json.stderr)
            self.assertIn("NitroFS mod mounting failed", res_bad_json.stderr)

            # 6d. Non-existent NitroFS path (strict replacement-only)
            adder_dir = root / "adder_mod"
            (adder_dir / "romfs" / "data").mkdir(parents=True)
            (adder_dir / "romfs" / "data" / "added.bin").write_bytes(b"NOPE")
            adder_manifest = root / "adder.json"
            adder_manifest.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "enabled_mods": [{"id": "adder", "priority": 10, "folder": str(adder_dir)}],
                    }
                ),
                encoding="utf-8",
            )
            res_adder = self._run_probe(console_dir, rom_path, ["--mods-manifest", str(adder_manifest)])
            self.assertEqual(res_adder.returncode, 1, msg=res_adder.stderr)
            self.assertIn("cannot add new NitroFS path", res_adder.stderr)

            # 6e. Symlink inside mod layer (non-Windows)
            if sys.platform != "win32":
                outside = root / "outside.bin"
                outside.write_bytes(b"ESCAPE")
                sym_dir = root / "sym_mod"
                (sym_dir / "romfs" / "data").mkdir(parents=True)
                (sym_dir / "romfs" / "data" / "target.bin").symlink_to(outside)
                sym_manifest = root / "sym.json"
                sym_manifest.write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "enabled_mods": [{"id": "sym", "priority": 10, "folder": str(sym_dir)}],
                        }
                    ),
                    encoding="utf-8",
                )
                res_sym = self._run_probe(console_dir, rom_path, ["--mods-manifest", str(sym_manifest)])
                self.assertEqual(res_sym.returncode, 1, msg=res_sym.stderr)
                self.assertIn("Symlinks are not allowed", res_sym.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--runner", type=Path, default=None)
    known, remaining = parser.parse_known_args()
    if known.runner is not None:
        EXPLICIT_RUNNER_PATH = known.runner
    unittest.main(argv=[sys.argv[0], *remaining])
