#!/usr/bin/env python3
"""End-to-end and build-orchestration tests for Custom ASM Profiles.

Verifies:
  1. scripts/build.py custom profile cache isolation, invalidation on SHA-1 or
     recompiler change, and fail-closed rejection without explicit --allow-custom-rom
     or --region NA|EU.
  2. Real nds_recompile compilation via translator/prepare_rom.py --allow-custom-rom
     for modified ARM9, BLZ-compressed overlays, and YAML-less overlay 36 (with
     ARM<->Thumb interworking and static initializers), producing isolated profile.json.
  3. Real nds_runner execution of two controlled ASM variants (V1 vs V2), verifying:
     - Fixed-address Sky runtime hooks stay disabled on custom ROMs and with
       --disable-sky-hooks.
     - Controlled ARM9 edit, ov01 ARM->Thumb BLX helper, ov36 Thumb sinit + cross-call
       into ARM9, and repeated ov01/ov36 reload execute their expected register results.
     - NitroFS zero-recompile mod mounting (--mods-dir) coexists on top of custom ASM.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import scripts.build as build_mod
import translator.prepare_rom as prepare_rom_mod
from tools.sky_mod_packer import _nds_crc16

EXPLICIT_RUNNER_PATH: Optional[Path] = None
EXPLICIT_RECOMPILER_PATH: Optional[Path] = None
REQUIRE_E2E: bool = False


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


def resolve_recompiler_path() -> Optional[Path]:
    if EXPLICIT_RECOMPILER_PATH is not None:
        return EXPLICIT_RECOMPILER_PATH
    env_recomp = os.environ.get("SKY_E2E_RECOMPILER")
    if env_recomp:
        return Path(env_recomp)
    exe_name = "nds_recompile.exe" if sys.platform == "win32" else "nds_recompile"
    candidate = REPO_ROOT / "build" / "recompiler" / exe_name
    return candidate if candidate.is_file() else None


def _arm_bl(from_addr: int, to_addr: int) -> int:
    delta = (to_addr - (from_addr + 8)) >> 2
    return 0xEB000000 | (delta & 0x00FFFFFF)


def _arm_blx_thumb(from_addr: int, to_thumb_addr: int) -> int:
    diff = to_thumb_addr - (from_addr + 8)
    h_bit = (diff >> 1) & 1
    imm24 = (diff >> 2) & 0x00FFFFFF
    return 0xFA000000 | (h_bit << 24) | imm24


def _blz_compress_nops_64() -> bytes:
    """Build a valid BLZ-compressed 64-byte payload matching test_prepare_rom."""
    prefix = struct.pack("<III", 0xE12FFF1E, 0xE1A00000, 0xE1A00000)
    nop = b"\x00\x00\xA0\xE1"
    expected_len = 64
    stream = (b"\x01\x90" * 4) + nop + bytes([0x0F])
    comp_size = len(stream) + 8
    top_and_bottom = (8 << 24) | comp_size
    add_size = expected_len - (len(prefix) + comp_size)
    return prefix + stream + struct.pack("<II", top_and_bottom, add_size)


def _assemble_arm9_custom_asm_program(arm9_tag: int) -> bytes:
    """Build ARM9 image with ModuleParams, helpers at +0x200/+0x240, and main at +0x400."""
    words = [0] * (0x1000 // 4)

    def put_word(byte_off: int, val: int) -> None:
        words[byte_off // 4] = val & 0xFFFFFFFF

    arm9_ram = 0x02000000

    # ModuleParams at +0x100 and NITRO_MAGIC at +0x11C
    al_list = arm9_ram + 0x180
    al_list_end = al_list + 12
    al_start = arm9_ram + 0x1C0
    bss_start = arm9_ram + 0xE00
    bss_end = arm9_ram + 0xF00
    put_word(0x100, al_list)
    put_word(0x104, al_list_end)
    put_word(0x108, al_start)
    put_word(0x10C, bss_start)
    put_word(0x110, bss_end)
    put_word(0x114, 0)
    put_word(0x118, 0x04020000)
    put_word(0x11C, 0xDEC00621)
    put_word(0x120, 0x2106C0DE)

    # 1 ITCM autoload entry (0x01FF8000, size 0x20)
    put_word(0x180, 0x01FF8000)
    put_word(0x184, 0x20)
    put_word(0x188, 0)
    put_word(0x1C0, 0xE12FFF1E)  # bx lr in ITCM source

    # +0x200: arm9_custom_helper() -> LDR R0, [PC, #4]; BX LR; .word arm9_tag
    put_word(0x200, 0xE59F0000)  # ldr r0, [pc, #0] -> reads 0x208
    put_word(0x204, 0xE12FFF1E)  # bx lr
    put_word(0x208, arm9_tag)

    # +0x240: arm9_cross_helper(r0) -> ADD R0, R0, #0x10; BX LR
    put_word(0x240, 0xE2800010)
    put_word(0x244, 0xE12FFF1E)

    # +0x400: entry_pc main routine
    code: list[int] = []
    labels: dict[str, int] = {}
    branch_fixups: list[tuple[int, str]] = []
    ldr_lit_fixups: list[tuple[int, str, int]] = []
    literals: dict[str, int] = {}
    literal_order: list[str] = []

    COND_EQ = 0x0
    COND_NE = 0x1
    COND_LO = 0x3
    COND_AL = 0xE

    def cur_pc() -> int:
        return arm9_ram + 0x400 + len(code) * 4

    def emit(w: int) -> None:
        code.append(w & 0xFFFFFFFF)

    def label(name: str) -> None:
        labels[name] = len(code)

    def dp_reg(cond: int, op: int, s: int, rn: int, rd: int, rm: int, shift_imm: int = 0, shift_type: int = 0) -> None:
        emit((cond << 28) | (op << 21) | (s << 20) | (rn << 16) | (rd << 12) | (shift_imm << 7) | (shift_type << 5) | rm)

    def dp_imm(cond: int, op: int, s: int, rn: int, rd: int, imm8: int, rot4: int = 0) -> None:
        emit((cond << 28) | (1 << 25) | (op << 21) | (s << 20) | (rn << 16) | (rd << 12) | (rot4 << 8) | (imm8 & 0xFF))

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
        emit((cond << 28) | (1 << 26) | (1 << 24) | (1 << 23) | (1 << 20) | (rn << 16) | (rd << 12) | offset)

    def str_imm(rd: int, rn: int, offset: int = 0, cond: int = COND_AL) -> None:
        emit((cond << 28) | (1 << 26) | (1 << 24) | (1 << 23) | (rn << 16) | (rd << 12) | offset)

    def strh_imm(rd: int, rn: int, offset: int = 0, cond: int = COND_AL) -> None:
        imm_hi = (offset >> 4) & 0xF
        imm_lo = offset & 0xF
        emit((cond << 28) | (1 << 24) | (1 << 23) | (1 << 22) | (rn << 16) | (rd << 12) | (imm_hi << 8) | 0xB0 | imm_lo)

    def ldr_lit(rd: int, name: str, value: int) -> None:
        if name not in literals:
            literals[name] = value
            literal_order.append(name)
        idx = len(code)
        emit(0)
        ldr_lit_fixups.append((idx, name, rd))

    def branch(target: str, link: bool = False, cond: int = COND_AL) -> None:
        idx = len(code)
        emit((cond << 28) | (0x5 << 25) | ((1 if link else 0) << 24))
        branch_fixups.append((idx, target))

    def emit_bx_reg(rm: int) -> None:
        emit(0xE12FFF10 | rm)

    def emit_blx_reg(rm: int) -> None:
        emit(0xE12FFF30 | rm)

    # SP = 0x023C0000, Slot-1 setup
    ldr_lit(13, "stack_top", 0x023C0000)
    ldr_lit(10, "io_slot1", 0x040001A0)
    ldr_lit(11, "carddata", 0x04100010)
    ldr_lit(9, "drq_bit", 0x00800000)
    ldr_lit(1, "hdr_fat_ptr", 0x027FFE48)
    ldr_imm(8, 1, 0)  # R8 = fat_off
    ldr_lit(1, "aux_rom", 0x00008000)
    strh_imm(1, 10, 0)

    # 1. Call controlled ARM9 helper at 0x02000200 -> store in R12
    emit(_arm_bl(cur_pc(), 0x02000200))
    mov_reg(12, 0)

    # 2. Load overlay 01 (FID 1 -> FAT entry fat_off + 8) into 0x02320000
    add_imm(0, 8, 8)
    ldr_lit(1, "ov01_ram", 0x02320000)
    branch("load_fat_file", link=True)
    ldr_lit(1, "ov01_ram", 0x02320000)
    emit_blx_reg(1)
    and_imm(7, 0, 0xFF)  # R7[7:0] = ov01_res (expected 0x13)

    # 3. Load overlay 36 (FID 36 -> fat_off + 36*8 = fat_off + 0x120) into 0x023A0000
    ldr_lit(0, "fid36_off", 36 * 8)
    dp_reg(COND_AL, 0x4, 0, 8, 0, 0)  # add r0, r8, r0
    ldr_lit(1, "ov36_ram", 0x023A0000)
    branch("load_fat_file", link=True)

    # Call ov36 Thumb sinit at 0x023A0021
    ldr_lit(1, "ov36_sinit_thumb", 0x023A0021)
    emit_blx_reg(1)
    and_imm(0, 0, 0xFF)
    orr_lsl(7, 7, 0, 8)  # R7[15:8] = sinit_res (expected 0x07)

    # Call ov36 entry at 0x023A0000
    ldr_lit(1, "ov36_ram", 0x023A0000)
    emit_blx_reg(1)
    and_imm(0, 0, 0xFF)
    orr_lsl(7, 7, 0, 16)  # R7[23:16] = ov36_res (expected 0x35 for V1, 0x45 for V2)

    # 4. Repeated overlay load/unload test: zero & reload both ov01 and ov36, verifying identical return values
    ldr_lit(1, "ov01_ram", 0x02320000)
    mov_imm(2, 0)
    str_imm(2, 1, 0)
    add_imm(0, 8, 8)
    branch("load_fat_file", link=True)
    ldr_lit(1, "ov01_ram", 0x02320000)
    emit_blx_reg(1)
    emit(0xE3500013)  # cmp r0, #0x13
    mov_imm(7, 0, cond=COND_NE)

    ldr_lit(1, "ov36_ram", 0x023A0000)
    mov_imm(2, 0)
    str_imm(2, 1, 0)
    ldr_lit(0, "fid36_off", 36 * 8)
    dp_reg(COND_AL, 0x4, 0, 8, 0, 0)
    branch("load_fat_file", link=True)
    ldr_lit(1, "ov36_ram", 0x023A0000)
    emit_blx_reg(1)
    and_imm(0, 0, 0xFF)
    emit(0xE1A02827)  # mov r2, r7, lsr #16
    and_imm(2, 2, 0xFF)
    cmp_reg(0, 2)
    mov_imm(7, 0, cond=COND_NE)

    # 5. Read NitroFS FID 37 (data/target.bin) first word byte 0 -> R7[31:24]
    ldr_lit(4, "fid37_off", 37 * 8)
    dp_reg(COND_AL, 0x4, 0, 8, 4, 4)  # add r4, r8, r4
    branch("read_card_word", link=True)
    branch("read_card_word", link=True)  # R4 = first 4 bytes of data/target.bin
    and_imm(4, 4, 0xFF)
    orr_lsl(0, 7, 4, 24)  # R0 = (nitrofs_b0 << 24) | (ov36 << 16) | (sinit << 8) | ov01

    label("halt")
    branch("halt")

    # Subroutine: load_fat_file(r0 = fat_entry_rom_addr, r1 = dst_ram)
    # Uses R2, R3, R4, R5, R6
    label("load_fat_file")
    emit(0xE92D4010)  # stmfd sp!, {r4, lr}
    mov_reg(2, 1)     # r2 = dst
    mov_reg(4, 0)
    branch("read_card_word", link=True)
    mov_reg(3, 4)     # r3 = cur_rom_addr
    add_imm(4, 0, 4)
    branch("read_card_word", link=True)
    mov_reg(1, 4)  # R1 = end_rom_addr
    label("copy_loop_start")
    cmp_reg(3, 1)
    idx_exit = len(code)
    emit((0x2 << 28) | (0x5 << 25))  # bhs copy_done (cur >= end)
    branch_fixups.append((idx_exit, "copy_done"))
    mov_reg(4, 3)
    branch("read_card_word", link=True)
    str_imm(4, 2, 0)
    add_imm(2, 2, 4)
    add_imm(3, 3, 4)
    branch("copy_loop_start")
    label("copy_done")
    emit(0xE8BD8010)  # ldmfd sp!, {r4, pc}

    # Subroutine: read_card_word(R4 = rom_addr) -> R4 = word
    label("read_card_word")
    mov_imm(5, 0xB7)
    ldr_lit(6, "mask_b3", 0xFF000000)
    and_reg(6, 4, 6)
    orr_lsr(5, 5, 6, 16)
    ldr_lit(6, "mask_b2", 0x00FF0000)
    and_reg(6, 4, 6)
    orr_lsl(5, 5, 6, 0)
    ldr_lit(6, "mask_b1", 0x0000FF00)
    and_reg(6, 4, 6)
    orr_lsl(5, 5, 6, 16)
    str_imm(5, 10, 8)
    and_imm(6, 4, 0xFF)
    str_imm(6, 10, 12)
    ldr_lit(5, "romctrl_read4", 0xA7000000)
    str_imm(5, 10, 4)
    label("wait_drq")
    ldr_imm(5, 10, 4)
    tst_reg(5, 9)
    branch("wait_drq", cond=COND_EQ)
    ldr_imm(4, 11, 0)
    emit(0xE12FFF1E)

    lit_offsets: dict[str, int] = {}
    for name in literal_order:
        lit_offsets[name] = len(code)
        emit(literals[name])

    for idx, target in branch_fixups:
        offset = labels[target] - (idx + 2)
        code[idx] = (code[idx] & 0xFF000000) | (offset & 0x00FFFFFF)

    for idx, name, rd in ldr_lit_fixups:
        byte_off = (lit_offsets[name] - (idx + 2)) * 4
        assert 0 <= byte_off < 4096
        code[idx] = (COND_AL << 28) | (1 << 26) | (1 << 24) | (1 << 23) | (1 << 20) | (15 << 16) | (rd << 12) | byte_off

    for i, w in enumerate(code):
        put_word(0x400 + i * 4, w)

    return b"".join(struct.pack("<I", w) for w in words)


def build_custom_asm_synthetic_rom(arm9_tag: int, ov36_tag: int) -> bytes:
    """Create a 256 KiB custom ASM NDS ROM with ARM9, ARM7, ov01, BLZ ov02, ov36, and NitroFS."""
    arm9_bytes = _assemble_arm9_custom_asm_program(arm9_tag)

    # ARM7 binary with autoload descriptor + BX lr / infinite loop
    arm7_ram = 0x02380000
    arm7 = bytearray(0x400)
    a7_al_list = arm7_ram + 0x1E8
    a7_al_list_end = a7_al_list + 12
    a7_al_start = arm7_ram + 0x300
    a7_bss_s = arm7_ram + 0x380
    struct.pack_into("<IIII", arm7, 0x1D0, a7_al_list, a7_al_list_end, a7_al_start, a7_bss_s)
    struct.pack_into("<III", arm7, 0x1E8, 0x037F8000, 0x20, 0)
    struct.pack_into("<I", arm7, 0x200, 0xEAFFFFFE)  # b .
    struct.pack_into("<I", arm7, 0x300, 0xE12FFF1E)

    # Overlay 01 (0x02320000): ARM entry calls Thumb helper via BLX (returns 0x13)
    ov01 = bytearray(0x40)
    struct.pack_into("<I", ov01, 0x00, 0xE92D4000)  # stmfd sp!, {lr}
    struct.pack_into("<I", ov01, 0x04, _arm_blx_thumb(0x02320004, 0x02320010))
    struct.pack_into("<I", ov01, 0x08, 0xE2800001)  # add r0, r0, #1
    struct.pack_into("<I", ov01, 0x0C, 0xE8BD8000)  # ldmfd sp!, {pc}
    struct.pack_into("<HH", ov01, 0x10, 0x2012, 0x4770)  # mov r0, #0x12; bx lr

    # Overlay 02 (0x02330000): BLZ-compressed 64-byte payload
    ov02_comp = _blz_compress_nops_64()

    # Overlay 36 (0x023A0000, no YAML): ARM entry cross-calls arm9_cross_helper + Thumb sinit
    ov36 = bytearray(0x60)
    struct.pack_into("<I", ov36, 0x00, 0xE92D4000)  # stmfd sp!, {lr}
    struct.pack_into("<I", ov36, 0x04, 0xE3A00000 | (ov36_tag & 0xFF))  # mov r0, #ov36_tag
    struct.pack_into("<I", ov36, 0x08, _arm_bl(0x023A0008, 0x02000240))  # bl arm9_cross_helper (+0x10)
    struct.pack_into("<I", ov36, 0x0C, 0xE2800005)  # add r0, r0, #5
    struct.pack_into("<I", ov36, 0x10, 0xE8BD8000)  # ldmfd sp!, {pc}
    struct.pack_into("<HH", ov36, 0x20, 0x2007, 0x4770)  # Thumb sinit: mov r0, #7; bx lr
    struct.pack_into("<I", ov36, 0x40, 0x023A0021)  # sinit table entry (Thumb bit set)

    # NitroFS FNT: root (first_file=37, 0 files, subdir `data` 0xF001) -> `target.bin` (FID 37)
    data_sub = bytearray([len(b"target.bin")]) + bytearray(b"target.bin") + bytearray([0x00])
    root_sub = bytearray([0x80 | len(b"data")]) + bytearray(b"data") + bytearray(struct.pack("<H", 0xF001)) + bytearray([0x00])
    dir_table_sz = 16
    root_sub_off = dir_table_sz
    data_sub_off = root_sub_off + len(root_sub)
    fnt = bytearray(data_sub_off + len(data_sub))
    struct.pack_into("<IHH", fnt, 0, root_sub_off, 37, 2)
    struct.pack_into("<IHH", fnt, 8, data_sub_off, 37, 0xF000)
    fnt[root_sub_off:data_sub_off] = root_sub
    fnt[data_sub_off:] = data_sub
    while len(fnt) % 4 != 0:
        fnt.append(0x00)

    rom = bytearray(0x8000)
    rom[0x00:0x0C] = b"CUSTOM_ASM01"
    rom[0x0C:0x10] = b"C2SE"

    arm9_off = len(rom)
    rom.extend(arm9_bytes)

    arm7_off = len(rom)
    rom.extend(arm7)

    # 37 overlay entries (ov00..ov36) + 1 NitroFS file (FID 37)
    ov_table = bytearray(37 * 32)
    fat_entries: list[tuple[int, int]] = []
    for oid in range(37):
        start = len(rom)
        if oid == 1:
            rom.extend(ov01)
            end = len(rom)
            struct.pack_into("<IIIIIIII", ov_table, oid * 32, oid, 0x02320000, len(ov01), 0, 0, 0, oid, 0)
        elif oid == 2:
            rom.extend(ov02_comp)
            end = len(rom)
            comp_flag = 0x01000000 | len(ov02_comp)
            struct.pack_into("<IIIIIIII", ov_table, oid * 32, oid, 0x02330000, 64, 0, 0, 0, oid, comp_flag)
        elif oid == 36:
            rom.extend(ov36)
            end = len(rom)
            struct.pack_into(
                "<IIIIIIII", ov_table, oid * 32, oid, 0x023A0000, len(ov36), 0, 0x023A0040, 0x023A0044, oid, 0
            )
        else:
            rom.extend(b"\x00" * 0x10)
            end = len(rom)
            struct.pack_into("<IIIIIIII", ov_table, oid * 32, oid, 0x022DC000, 0x10, 0, 0, 0, oid, 0)
        fat_entries.append((start, end))
        while len(rom) % 4 != 0:
            rom.append(0x00)

    ov9_off = len(rom)
    rom.extend(ov_table)
    fnt_off = len(rom)
    rom.extend(fnt)
    fat_off = len(rom)
    fat_sz = 38 * 8
    rom.extend(b"\x00" * fat_sz)

    target_off = len(rom)
    rom.extend(b"BASE_ASM_ASSET!!")
    target_end = len(rom)
    fat_entries.append((target_off, target_end))

    for idx, (s, e) in enumerate(fat_entries):
        struct.pack_into("<II", rom, fat_off + idx * 8, s, e)

    used_sz = len(rom)
    target_cap = 0x40000  # 256 KiB
    assert used_sz <= target_cap
    rom.extend(b"\xFF" * (target_cap - len(rom)))

    struct.pack_into("<IIII", rom, 0x20, arm9_off, 0x02000400, 0x02000000, len(arm9_bytes))
    struct.pack_into("<IIII", rom, 0x30, arm7_off, 0x02380200, arm7_ram, len(arm7))
    struct.pack_into("<IIII", rom, 0x40, fnt_off, len(fnt), fat_off, fat_sz)
    struct.pack_into("<IIII", rom, 0x50, ov9_off, len(ov_table), 0, 0)
    rom[0x14] = 1  # 128 KiB << 1 == 256 KiB
    struct.pack_into("<I", rom, 0x80, used_sz)
    struct.pack_into("<H", rom, 0x15E, _nds_crc16(bytes(rom[:0x15E])))
    return bytes(rom)


def write_minimal_symbols(symbols_dir: Path) -> None:
    symbols_dir.mkdir(parents=True, exist_ok=True)
    (symbols_dir / "arm9.yml").write_text(
        "arm9:\n  address:\n    NA: 0x02000000\n  functions: []\n  data: []\n",
        encoding="utf-8",
    )
    (symbols_dir / "arm7.yml").write_text(
        "arm7:\n  address:\n    NA: 0x02380000\n  functions: []\n  data: []\n",
        encoding="utf-8",
    )


class TestCustomAsmProfilesE2E(unittest.TestCase):
    def test_build_py_custom_profile_isolation_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rom_path = root / "hack.nds"
            rom_bytes = build_custom_asm_synthetic_rom(0x11223344, 0x20)
            rom_path.write_bytes(rom_bytes)
            sha1 = hashlib.sha1(rom_bytes).hexdigest()

            # 1. Fail-closed without --allow-custom-rom or explicit region
            with self.assertRaises(SystemExit):
                build_mod.identify_rom_build_target(rom_path, "NA", allow_custom_rom=False)
            with self.assertRaises(SystemExit):
                build_mod.identify_rom_build_target(rom_path, None, allow_custom_rom=True)

            got_sha, got_reg, is_custom = build_mod.identify_rom_build_target(
                rom_path, "NA", allow_custom_rom=True
            )
            self.assertEqual((got_sha, got_reg, is_custom), (sha1, "NA", True))

            # 2. Isolated custom paths never collide with clean dirs
            paths = build_mod.resolve_custom_build_paths(root / "build", "NA", sha1)
            self.assertEqual(str(paths["profile_id"]), f"custom_us_{sha1[:12]}")
            self.assertIn(sha1[:12], str(paths["generated_dir"]))
            self.assertIn(sha1[:12], str(paths["runner_dir"]))
            self.assertNotEqual(paths["generated_dir"], root / "build" / "generated_sky_us")

            # 3. Cache validation & invalidation
            gen_dir = paths["generated_dir"]
            ext_dir = paths["extracted_dir"]
            gen_dir.mkdir(parents=True)
            ext_dir.mkdir(parents=True)
            fake_recomp = root / "nds_recompile"
            fake_recomp.write_bytes(b"RECOMP_V1")
            recomp_sha = hashlib.sha256(fake_recomp.read_bytes()).hexdigest()
            symbols_dir = root / "symbols"
            write_minimal_symbols(symbols_dir)
            symbols_sha = build_mod.compute_symbols_sha256(symbols_dir)
            (gen_dir / "sky_arm9_main_na_dispatch.c").write_text("// ok\n", encoding="utf-8")
            (gen_dir / "profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "translator_version": build_mod.TRANSLATOR_VERSION,
                        "rom_sha1": sha1,
                        "executable_sha256": "a" * 64,
                        "symbols_sha256": symbols_sha,
                        "build_fingerprint": "b" * 64,
                        "recompiler_sha256": recomp_sha,
                        "region": "NA",
                        "hooks_mode": "disabled",
                        "has_overlay36": True,
                        "bank_count": 5,
                        "generated_files": ["sky_arm9_main_na_dispatch.c"],
                    }
                ),
                encoding="utf-8",
            )
            self.assertTrue(build_mod.is_custom_bank_cache_valid(gen_dir, sha1, "NA", fake_recomp, symbols_dir))
            self.assertFalse(build_mod.is_custom_bank_cache_valid(gen_dir, "f" * 40, "NA", fake_recomp, symbols_dir))

            (symbols_dir / "arm9.yml").write_text(
                "arm9:\n  address:\n    NA: 0x02000004\n  functions: []\n  data: []\n",
                encoding="utf-8",
            )
            self.assertFalse(
                build_mod.is_custom_bank_cache_valid(gen_dir, sha1, "NA", fake_recomp, symbols_dir),
                "Changing arm9.yml must invalidate custom bank cache",
            )
            write_minimal_symbols(symbols_dir)
            self.assertTrue(build_mod.is_custom_bank_cache_valid(gen_dir, sha1, "NA", fake_recomp, symbols_dir))

            fake_recomp.write_bytes(b"RECOMP_V2")
            self.assertFalse(build_mod.is_custom_bank_cache_valid(gen_dir, sha1, "NA", fake_recomp, symbols_dir))

            # 4. write_custom_profile_manifest populates isolated profile + registry copy
            fake_runner = root / "nds_runner"
            fake_runner.write_bytes(b"RUNNER")
            reg_dir = root / "user_profiles"
            out_profile = build_mod.write_custom_profile_manifest(
                paths["profile_json"],
                rom_path,
                fake_runner,
                ext_dir,
                gen_dir,
                "NA",
                sha1,
                custom_profile_name="Synthetic Hack",
                register_profiles_dir=reg_dir,
            )
            self.assertTrue(out_profile.is_file())
            reg_copy = reg_dir / f"custom_us_{sha1[:12]}" / "profile.json"
            self.assertTrue(reg_copy.is_file())
            doc = json.loads(reg_copy.read_text(encoding="utf-8"))
            self.assertEqual(doc["hooks_mode"], "disabled")
            self.assertTrue(doc["has_overlay36"])

    def test_recompiler_compiles_custom_arm9_blz_overlay_and_overlay36(self) -> None:
        recompiler = resolve_recompiler_path()
        if recompiler is None or not recompiler.is_file():
            if EXPLICIT_RECOMPILER_PATH is not None or os.environ.get("SKY_E2E_RECOMPILER"):
                raise AssertionError(f"Requested recompiler binary not found: {recompiler}")
            raise unittest.SkipTest("nds_recompile binary not built yet (skipping recompiler E2E check)")

        rom_v1 = build_custom_asm_synthetic_rom(0x11223344, 0x20)
        rom_v2 = build_custom_asm_synthetic_rom(0x55667788, 0x30)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            symbols_dir = root / "symbols"
            write_minimal_symbols(symbols_dir)
            prepare_script = REPO_ROOT / "translator" / "prepare_rom.py"

            p_v1 = root / "v1.nds"
            p_v2 = root / "v2.nds"
            p_v1.write_bytes(rom_v1)
            p_v2.write_bytes(rom_v2)

            out_v1, gen_v1 = root / "out_v1", root / "gen_v1"
            out_v2, gen_v2 = root / "out_v2", root / "gen_v2"
            gen_v1.mkdir(parents=True)
            stale_file = gen_v1 / "sky_stale_removed.c"
            stale_file.write_text("// should be cleaned\n", encoding="utf-8")

            for rom_p, out_d, gen_d in ((p_v1, out_v1, gen_v1), (p_v2, out_v2, gen_v2)):
                res = subprocess.run(
                    [
                        sys.executable,
                        str(prepare_script),
                        "--rom",
                        str(rom_p),
                        "--symbols-dir",
                        str(symbols_dir),
                        "--out-dir",
                        str(out_d),
                        "--gen-dir",
                        str(gen_d),
                        "--allow-custom-rom",
                        "--region",
                        "NA",
                        "--compile",
                        "--recompiler",
                        str(recompiler),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
                self.assertEqual(res.returncode, 0, msg=f"prepare_rom --compile failed:\n{res.stdout}\n{res.stderr}")

            self.assertFalse(stale_file.exists(), "Stale generated bank file should be pruned cleanly")
            for bank_stem in (
                "sky_arm9_main_na",
                "sky_arm7_main_na",
                "sky_arm9_ov01_na",
                "sky_arm9_ov02_na",
                "sky_arm9_ov36_na",
            ):
                self.assertTrue((gen_v1 / f"{bank_stem}_dispatch.c").is_file(), f"Missing {bank_stem}_dispatch.c")
                self.assertTrue((gen_v2 / f"{bank_stem}_dispatch.c").is_file(), f"Missing {bank_stem}_dispatch.c")

            prof1 = json.loads((gen_v1 / "profile.json").read_text(encoding="utf-8"))
            prof2 = json.loads((gen_v2 / "profile.json").read_text(encoding="utf-8"))
            self.assertEqual(prof1["hooks_mode"], "disabled")
            self.assertTrue(prof1["has_overlay36"])
            self.assertEqual(prof1["extra_overlays"], [36])
            self.assertNotEqual(prof1["executable_sha256"], prof2["executable_sha256"])
            self.assertNotEqual(prof1["build_fingerprint"], prof2["build_fingerprint"])

    def test_runner_executes_custom_asm_v1_v2_overlay36_and_nitrofs_mods(self) -> None:
        runner = resolve_runner_path()
        if runner is None or not runner.is_file():
            if EXPLICIT_RUNNER_PATH is not None or os.environ.get("SKY_E2E_RUNNER"):
                raise AssertionError(f"Requested runner binary not found: {runner}")
            raise unittest.SkipTest("nds_runner binary not built yet (skipping live E2E check)")

        rom_v1 = build_custom_asm_synthetic_rom(0x11223344, 0x20)
        rom_v2 = build_custom_asm_synthetic_rom(0x55667788, 0x30)

        def run_rom(console_dir: Path, rom_path: Path, extra_args: list[str]) -> subprocess.CompletedProcess[str]:
            cmd = [
                str(runner.resolve()),
                str(console_dir),
                "120000",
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
            return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)

        def parse_regs(stderr: str) -> tuple[int, int]:
            m = re.search(r"ARM9:\s+PC=[0-9A-F]+\s+.*?R0=([0-9A-F]{8})\s+R12=([0-9A-F]{8})", stderr)
            if not m:
                raise AssertionError(f"Could not parse ARM9 register dump:\n{stderr}")
            return int(m.group(1), 16), int(m.group(2), 16)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            console_dir = root / "console"
            console_dir.mkdir(parents=True)
            p_v1 = root / "v1.nds"
            p_v2 = root / "v2.nds"
            p_v1.write_bytes(rom_v1)
            p_v2.write_bytes(rom_v2)

            # 1. V1 custom ROM executes ARM9 helper + ov01 + ov36 (sinit & cross-call) + reload
            r1 = run_rom(console_dir, p_v1, [])
            self.assertEqual(r1.returncode, 0, msg=r1.stderr)
            self.assertIn("[sky] fixed-address runtime hooks: disabled", r1.stderr)
            r0_1, r12_1 = parse_regs(r1.stderr)
            self.assertEqual(r12_1, 0x11223344)
            self.assertEqual(r0_1, 0x42350713)

            # 2. V1 with explicit --disable-sky-hooks flag
            r1_flag = run_rom(console_dir, p_v1, ["--disable-sky-hooks"])
            self.assertEqual(r1_flag.returncode, 0, msg=r1_flag.stderr)
            self.assertIn("[sky] fixed-address runtime hooks: disabled (--disable-sky-hooks)", r1_flag.stderr)
            self.assertEqual(parse_regs(r1_flag.stderr), (0x42350713, 0x11223344))

            # 3. V2 custom ROM reflects controlled ARM9 and overlay 36 ASM edits
            r2 = run_rom(console_dir, p_v2, ["--disable-sky-hooks"])
            self.assertEqual(r2.returncode, 0, msg=r2.stderr)
            r0_2, r12_2 = parse_regs(r2.stderr)
            self.assertEqual(r12_2, 0x55667788)
            self.assertEqual(r0_2, 0x42450713)

            # 4. NitroFS asset mod coexistence on top of custom ASM V1
            mods_dir = root / "mods"
            mod_dir = mods_dir / "asset_pack"
            (mod_dir / "romfs" / "data").mkdir(parents=True)
            (mod_dir / "mod.toml").write_text('id = "asset_pack"\npriority = 10\n', encoding="utf-8")
            (mod_dir / "romfs" / "data" / "target.bin").write_bytes(b"MODA_OVERLAY_TEST")

            r1_mod = run_rom(console_dir, p_v1, ["--mods-dir", str(mods_dir), "--disable-sky-hooks"])
            self.assertEqual(r1_mod.returncode, 0, msg=r1_mod.stderr)
            self.assertIn("[mods] mounted 1 layer(s), 1 file(s) overridden", r1_mod.stderr)
            self.assertEqual(parse_regs(r1_mod.stderr), (0x4D350713, 0x11223344))

    def test_compiled_custom_bank_runner_registers_and_executes_v1(self) -> None:
        require_e2e = REQUIRE_E2E or os.environ.get("SKY_REQUIRE_E2E") == "1"
        recompiler = resolve_recompiler_path()
        if recompiler is None or not recompiler.is_file():
            if require_e2e or EXPLICIT_RECOMPILER_PATH is not None:
                self.fail("nds_recompile binary not built or missing")
            raise unittest.SkipTest("nds_recompile binary not built yet")
        if not (REPO_ROOT / "build" / "generated_bios" / "arm9_bios.c").is_file():
            if require_e2e:
                self.fail("FreeBIOS generated sources not present")
            raise unittest.SkipTest("FreeBIOS generated sources not present")
        sdl3_sdk: Optional[Path] = None
        env_sdk = os.environ.get("SKY_SDL3_SDK")
        if env_sdk:
            sdk_path = Path(env_sdk).resolve()
            self.assertTrue(sdk_path.is_dir(), f"SKY_SDL3_SDK directory does not exist: {sdk_path}")
            sdl3_sdk = sdk_path
        elif sys.platform == "win32":
            if require_e2e:
                self.fail("SKY_SDL3_SDK must be set on Windows")
            raise unittest.SkipTest("SKY_SDL3_SDK not set on Windows")

        rom_v1 = build_custom_asm_synthetic_rom(0x11223344, 0x20)
        v1_sha1 = hashlib.sha1(rom_v1).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            symbols_dir = root / "symbols"
            write_minimal_symbols(symbols_dir)
            p_v1 = root / "v1.nds"
            p_v1.write_bytes(rom_v1)
            out_v1, gen_v1 = root / "out_v1", root / "gen_v1"

            res = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "translator" / "prepare_rom.py"),
                    "--rom", str(p_v1),
                    "--symbols-dir", str(symbols_dir),
                    "--out-dir", str(out_v1),
                    "--gen-dir", str(gen_v1),
                    "--allow-custom-rom",
                    "--region", "NA",
                    "--compile",
                    "--recompiler", str(recompiler),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            self.assertEqual(res.returncode, 0, msg=f"{res.stdout}\n{res.stderr}")

            custom_runner_dir = root / "custom_runner"
            custom_cmake_dir = root / "custom_cmake"
            runner_bin = build_mod.build_runner(
                jobs=os.cpu_count() or 4,
                build_type="Release",
                region_mode="NA",
                sdl3_sdk=sdl3_sdk,
                without_game_banks=False,
                custom_bank_dir=gen_v1,
                custom_rom_sha1=v1_sha1,
                custom_runner_dir=custom_runner_dir,
                custom_cmake_dir=custom_cmake_dir,
            )
            console_dir = root / "console"
            console_dir.mkdir(parents=True)
            run_res = subprocess.run(
                [
                    str(runner_bin),
                    str(console_dir),
                    "120000",
                    "--boot", "direct",
                    "--freebios",
                    "--generated-firmware",
                    "--no-save",
                    "--no-coverage-manifest",
                    "--rom", str(p_v1),
                    "--disable-sky-hooks",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(run_res.returncode, 0, msg=run_res.stderr)
            self.assertIn(f"[dispatch] registered configured title banks for {v1_sha1}", run_res.stderr)
            m = re.search(r"ARM9:\s+PC=[0-9A-F]+\s+.*?R0=([0-9A-F]{8})\s+R12=([0-9A-F]{8})", run_res.stderr)
            self.assertIsNotNone(m, msg=run_res.stderr)
            self.assertEqual((int(m.group(1), 16), int(m.group(2), 16)), (0x42350713, 0x11223344))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--runner", type=Path, default=None)
    parser.add_argument("--recompiler", type=Path, default=None)
    parser.add_argument("--require-e2e", action="store_true")
    known, remaining = parser.parse_known_args()
    if known.runner is not None:
        EXPLICIT_RUNNER_PATH = known.runner
    if known.recompiler is not None:
        EXPLICIT_RECOMPILER_PATH = known.recompiler
    if known.require_e2e:
        REQUIRE_E2E = True
    unittest.main(argv=[sys.argv[0], *remaining])
