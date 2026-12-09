#!/usr/bin/env python3
"""
SkyRecompiled -- ROM Extractor, Decompressor & Static Recompiler Pipeline
========================================================================
Clean-room offline preparation tool for Pokémon Mystery Dungeon: Explorers of Sky.

Responsibilities:
  1. Verify input Nintendo DS ROM SHA-1 against known No-Intro hashes
     (Clean USA 'NA' first; Clean Europe 'EU' & custom SkyTemple hacks modular).
  2. Parse NDS header, NitroSDK _start_ModuleParams, ARM9/ARM7 autoload blocks,
     FAT, and ARM9 overlay table (y9.bin).
  3. Perform exact NitroSDK backward LZ77 (MIi_UncompressBackward / BLZ)
     decompression whenever arm9.bin or any overlay is compressed.
  4. Parse pmdsky-debug resymgen YAML symbol tables (zero external Python deps!),
     preferring runtime relocated addresses (ITCM, ARM7 WRAM, ARM7 RAM), and
     classify every function entry point accurately as ARM vs Thumb.
  5. Emit extracted binaries, per-bank nds_recompile TOML configs, manifest.json,
     and optionally invoke nds_recompile in parallel across all 34 active banks.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Set, Tuple

PROFILE_SCHEMA_VERSION = 1
TRANSLATOR_VERSION = "sky-asm-translator-v1"
EXPECTED_GAME_CODES: Dict[str, str] = {
    "NA": "C2SE",
    "EU": "C2SP",
}
NDS_MAIN_RAM_START = 0x02000000
NDS_MAIN_RAM_END = 0x02400000
NDS_ITCM_START = 0x01FF8000
NDS_ITCM_END = 0x02000000
VANILLA_MAX_OVERLAY_ID = 35
SKY_FIXED_HOOK_IDS: Tuple[str, ...] = (
    "widescreen_culling",
    "camera_entity_interpolation",
    "weather_shader_guest_read",
    "hybrid_hud_guest_read",
)

KNOWN_ROMS: Dict[str, Tuple[str, str]] = {
    "5fa96ca8d8dd6405d6cd2bad73ed68bc73a9d152": (
        "NA",
        "Pokemon Mystery Dungeon: Explorers of Sky (USA)",
    ),
    "c838a5adf1ed32d2da8454976e5b1a1aa189c139": (
        "EU",
        "Pokemon Mystery Dungeon: Explorers of Sky (Europe)",
    ),
}

NITRO_MAGIC = struct.pack("<II", 0xDEC00621, 0x2106C0DE)


# ─────────────────────────────────────────────────────────────────────────────
# NitroSDK MIi_UncompressBackward (BLZ) Decompressor
# ─────────────────────────────────────────────────────────────────────────────
def blz_decompress_backward(buf: bytes) -> bytes:
    """Exact implementation of NitroSDK MIi_UncompressBackward."""
    if len(buf) < 8:
        raise ValueError("BLZ buffer shorter than 8-byte trailer")
    top_and_bottom, add_size = struct.unpack_from("<II", buf, len(buf) - 8)
    if top_and_bottom == 0 and add_size == 0:
        return buf
    hdr_size = (top_and_bottom >> 24) & 0xFF
    comp_size = top_and_bottom & 0x00FFFFFF
    if hdr_size < 8 or comp_size > len(buf):
        raise ValueError(
            f"Invalid BLZ trailer: hdr_size=0x{hdr_size:X} comp_size=0x{comp_size:X} len=0x{len(buf):X}"
        )
    orig_size = len(buf) + add_size
    out = bytearray(orig_size)
    out[: len(buf)] = buf

    src = len(buf) - hdr_size
    src_stop = len(buf) - comp_size
    dst = orig_size

    while src > src_stop:
        src -= 1
        flags = out[src]
        for _ in range(8):
            if src <= src_stop:
                break
            if (flags & 0x80) == 0:
                src -= 1
                dst -= 1
                out[dst] = out[src]
            else:
                src -= 2
                hi = out[src + 1]
                lo = out[src]
                length = (hi >> 4) + 3
                disp = (((hi & 0x0F) << 8) | lo) + 3
                for _ in range(length):
                    b = out[dst + disp - 1]
                    dst -= 1
                    out[dst] = b
            flags = (flags << 1) & 0xFF

    if dst != src_stop:
        raise ValueError(f"BLZ decompression boundary mismatch: dst=0x{dst:X} != 0x{src_stop:X}")
    return bytes(out)


# ─────────────────────────────────────────────────────────────────────────────
# Zero-Dependency Parser for pmdsky-debug resymgen YAML Symbol Tables
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class PmdSymbol:
    name: str
    addresses: Dict[str, List[int]] = field(default_factory=dict)
    lengths: Dict[str, int] = field(default_factory=dict)


@dataclass
class PmdBlock:
    name: str
    addresses: Dict[str, int] = field(default_factory=dict)
    lengths: Dict[str, int] = field(default_factory=dict)
    subregions: List[str] = field(default_factory=list)
    functions: List[PmdSymbol] = field(default_factory=list)
    data: List[PmdSymbol] = field(default_factory=list)


def _parse_int(val: str) -> int:
    """Parse a decimal or hexadecimal integer with an optional YAML comment."""
    val = val.strip()
    if "#" in val:
        val = val.split("#", 1)[0].strip()
    return int(val, 0)


def parse_resymgen_yaml(path: Path) -> Dict[str, PmdBlock]:
    """Parse pmdsky-debug YAML files without requiring PyYAML."""
    blocks: Dict[str, PmdBlock] = {}
    cur_block: Optional[PmdBlock] = None
    sec_indent2: Optional[str] = None
    cur_sym: Optional[PmdSymbol] = None
    sym_field: Optional[str] = None
    addr_ver_list_key: Optional[str] = None
    skip_multiline_indent: Optional[int] = None

    with path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line_stripped = raw_line.rstrip("\r\n")
            if not line_stripped.strip() or line_stripped.lstrip().startswith("#"):
                continue
            indent = len(line_stripped) - len(line_stripped.lstrip(" "))
            if skip_multiline_indent is not None:
                if indent > skip_multiline_indent:
                    continue
                skip_multiline_indent = None

            content = line_stripped.strip()
            if content.endswith(("|", "|-", "|+", ">", ">-", ">+")):
                skip_multiline_indent = indent
                # Still check if it reset a state at indent 2 or 6
                if indent == 2:
                    sec_indent2 = None
                    cur_sym = None
                elif indent == 6:
                    sym_field = None
                    addr_ver_list_key = None
                continue

            if indent == 0 and content.endswith(":"):
                bname = content[:-1].strip()
                cur_block = PmdBlock(name=bname)
                blocks[bname] = cur_block
                sec_indent2 = None
                cur_sym = None
                sym_field = None
                addr_ver_list_key = None
            elif indent == 2 and cur_block is not None:
                cur_sym = None
                sym_field = None
                addr_ver_list_key = None
                if content.endswith("[]"):
                    sec_indent2 = None
                elif content.endswith(":"):
                    sec_indent2 = content[:-1].strip()
                else:
                    sec_indent2 = None
            elif indent == 4 and cur_block is not None:
                addr_ver_list_key = None
                if sec_indent2 == "address" and ":" in content:
                    k, v = content.split(":", 1)
                    if v.strip():
                        cur_block.addresses[k.strip()] = _parse_int(v)
                elif sec_indent2 == "length" and ":" in content:
                    k, v = content.split(":", 1)
                    if v.strip():
                        cur_block.lengths[k.strip()] = _parse_int(v)
                elif sec_indent2 == "subregions" and content.startswith("- "):
                    cur_block.subregions.append(content[2:].strip())
                elif sec_indent2 in ("functions", "data") and content.startswith("- name:"):
                    sname = content.split(":", 1)[1].strip().strip("\"'")
                    cur_sym = PmdSymbol(name=sname)
                    if sec_indent2 == "functions":
                        cur_block.functions.append(cur_sym)
                    else:
                        cur_block.data.append(cur_sym)
                    sym_field = None
            elif indent == 6 and cur_sym is not None:
                addr_ver_list_key = None
                if content.endswith(":"):
                    sym_field = content[:-1].strip()
                else:
                    sym_field = None
            elif indent == 8 and cur_sym is not None:
                if sym_field == "address":
                    if content.endswith(":"):
                        addr_ver_list_key = content[:-1].strip()
                        cur_sym.addresses.setdefault(addr_ver_list_key, [])
                    elif ":" in content:
                        addr_ver_list_key = None
                        k, v = content.split(":", 1)
                        if v.strip():
                            cur_sym.addresses[k.strip()] = [_parse_int(v)]
                elif sym_field == "length" and ":" in content:
                    addr_ver_list_key = None
                    k, v = content.split(":", 1)
                    if v.strip():
                        cur_sym.lengths[k.strip()] = _parse_int(v)
            elif indent == 10 and cur_sym is not None and sym_field == "address":
                if addr_ver_list_key and content.startswith("- "):
                    cur_sym.addresses[addr_ver_list_key].append(_parse_int(content[2:]))

    return blocks


def load_pmd_block_with_subregions(yml_path: Path) -> PmdBlock:
    """Load the main symbol block and merge symbols from its subregions."""
    top_blocks = parse_resymgen_yaml(yml_path)
    if not top_blocks:
        raise ValueError(f"No YAML blocks found in {yml_path}")
    main_block = next(iter(top_blocks.values()))
    subdir = yml_path.with_suffix("")
    for sub_name in main_block.subregions:
        sub_path = subdir / sub_name
        if sub_path.exists():
            sub_blocks = parse_resymgen_yaml(sub_path)
            for sb in sub_blocks.values():
                main_block.functions.extend(sb.functions)
                main_block.data.extend(sb.data)
    return main_block


# ─────────────────────────────────────────────────────────────────────────────
# ARM vs Thumb Function Mode Classification
# ─────────────────────────────────────────────────────────────────────────────
def collect_call_mode_hints(
    buf: bytes,
    base_addr: int,
    code_copies: List[Tuple[int, int, int]],
) -> Tuple[Set[int], Set[int]]:
    """
    Scan binary for unambiguous interworking call/pointer mode hints:
      - ARM BL   -> target is ARM
      - ARM BLX  -> target is Thumb
      - Thumb BL -> target is Thumb
      - Thumb BLX-> target is ARM
    Returns (arm_targets, thumb_targets).
    """
    arm_targets: Set[int] = set()
    thumb_targets: Set[int] = set()

    def runtime_base_for_offset(off: int) -> int:
        """Map a buffer offset to the address where its code executes."""
        src_addr = base_addr + off
        for rt_start, src_start, sz in code_copies:
            if src_start <= src_addr < src_start + sz:
                return rt_start + (src_addr - src_start)
        return src_addr

    n = len(buf)
    for off in range(0, n - 3, 4):
        w = struct.unpack_from("<I", buf, off)[0]
        pc_base = runtime_base_for_offset(off)
        # ARM unconditional/conditional BL (cond 0xE = AL, 0x0 = EQ, 0x1 = NE)
        top = w >> 28
        if top in (0xE, 0x0, 0x1, 0x2, 0x3, 0xA, 0xB, 0xC, 0xD) and (w & 0x0F000000) == 0x0B000000:
            imm24 = w & 0x00FFFFFF
            if imm24 & 0x800000:
                imm24 -= 0x1000000
            target = (pc_base + 8 + (imm24 << 2)) & 0xFFFFFFFF
            arm_targets.add(target)
        elif (w & 0xFE000000) == 0xFA000000:
            # ARM BLX immediate -> Thumb
            imm24 = w & 0x00FFFFFF
            if imm24 & 0x800000:
                imm24 -= 0x1000000
            h_bit = (w >> 23) & 0x2
            target = (pc_base + 8 + (imm24 << 2) + h_bit) & 0xFFFFFFFF
            thumb_targets.add(target & ~1)

    for off in range(0, n - 3, 2):
        hw0, hw1 = struct.unpack_from("<HH", buf, off)
        if (hw0 & 0xF800) == 0xF000:
            pc_base = runtime_base_for_offset(off)
            hi11 = hw0 & 0x07FF
            if hi11 & 0x0400:
                hi11 -= 0x0800
            lo11 = hw1 & 0x07FF
            if (hw1 & 0xF800) == 0xF800:
                # Thumb BL -> Thumb
                target = (pc_base + 4 + (hi11 << 12) + (lo11 << 1)) & 0xFFFFFFFF
                thumb_targets.add(target & ~1)
            elif (hw1 & 0xF800) == 0xE800 and (hw1 & 1) == 0:
                # Thumb BLX -> ARM (aligned PC)
                aligned_pc = (pc_base + 4) & ~3
                target = (aligned_pc + (hi11 << 12) + (lo11 << 1)) & 0xFFFFFFFF
                arm_targets.add(target & ~3)

    return arm_targets, thumb_targets


def classify_func_mode(
    raw_addr: int,
    buf: bytes,
    base_addr: int,
    code_copies: List[Tuple[int, int, int]],
    arm_hints: Set[int],
    thumb_hints: Set[int],
) -> Tuple[int, str]:
    """Return (clean_aligned_addr, 'arm' | 'thumb')."""
    if raw_addr & 1:
        return (raw_addr & ~1), "thumb"
    if raw_addr & 2:
        return raw_addr, "thumb"

    # Map runtime addr -> buffer offset
    src_addr = raw_addr
    for rt_start, src_start, sz in code_copies:
        if rt_start <= raw_addr < rt_start + sz:
            src_addr = src_start + (raw_addr - rt_start)
            break
    off = src_addr - base_addr
    if off < 0 or off + 4 > len(buf):
        return raw_addr, "arm"

    w0 = struct.unpack_from("<I", buf, off)[0]
    hw0, hw1 = w0 & 0xFFFF, (w0 >> 16) & 0xFFFF

    # Check unambiguous Thumb prologues FIRST (even before noisy cross-scan hints):
    #   - PUSH {..., lr} (0xB5xx) or PUSH {...} (0xB4xx)
    #   - SWI #imm; BX lr (0xDFxx followed by 0x4770 -> 0x4770DFxx)
    #   - BX lr (0x4770) or BX pc (0x4778) Thumb veneer
    #   - SUB sp, #imm (0xB080..0xB0FF)
    if (hw0 & 0xFE00) == 0xB400:
        return raw_addr, "thumb"
    if (hw0 & 0xFF00) == 0xDF00 and hw1 == 0x4770:
        return raw_addr, "thumb"
    if hw0 in (0x4770, 0x4778):
        return raw_addr, "thumb"
    if (hw0 & 0xFF80) == 0xB080 and (w0 >> 28) != 0xE:
        return raw_addr, "thumb"

    # Unambiguous ARM first instruction (condition AL = 0xE):
    if (w0 >> 28) == 0xE:
        return raw_addr, "arm"

    # Consult caller BL/BLX hints when top nibble != 0xE:
    in_arm = raw_addr in arm_hints
    in_thumb = raw_addr in thumb_hints
    if in_thumb and not in_arm:
        return raw_addr, "thumb"
    if in_arm and not in_thumb:
        return raw_addr, "arm"

    # Fallback inspection of second word: if w0 has cond != 0xE and looks like
    # two valid 16-bit Thumb instructions (e.g., MOV/CMP/LDR/ADD/BX), choose thumb.
    if (hw1 == 0x4770) or ((hw0 & 0xF800) == 0x4800) or ((hw0 & 0xE000) == 0x2000):
        return raw_addr, "thumb"

    return raw_addr, "arm"


_IDENT_RE = re.compile(r"[^A-Za-z0-9_]")


def sanitize_c_ident(name: str, addr: int) -> str:
    """Convert a symbol name to a C identifier suitable for code generation."""
    cleaned = _IDENT_RE.sub("_", name).strip("_")
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"sym_{cleaned}" if cleaned else f"fn_{addr:08X}"
    if cleaned.startswith(("afunc_", "tfunc_")):
        cleaned = f"sym_{cleaned}"
    return cleaned


def pick_symbol_addrs(sym: PmdSymbol, region: str, prefer_tags: List[str]) -> List[int]:
    """Return addresses for the first matching tag, then fall back to the region."""
    for tag in prefer_tags:
        key = f"{region}-{tag}"
        if key in sym.addresses and sym.addresses[key]:
            return sym.addresses[key]
    return sym.addresses.get(region, [])


def pick_symbol_len(sym: PmdSymbol, region: str, prefer_tags: List[str]) -> Optional[int]:
    """Return the length for the first matching tag, then fall back to the region."""
    for tag in prefer_tags:
        key = f"{region}-{tag}"
        if key in sym.lengths:
            return sym.lengths[key]
    return sym.lengths.get(region)


def choose_shard_count(size_bytes: int) -> int:
    """Note: runner/CMakeLists.txt requires shards >= 2 (*_[0-9][0-9].c)."""
    if size_bytes >= 0x60000:
        return 12
    if size_bytes >= 0x40000:
        return 8
    if size_bytes >= 0x18000:
        return 4
    return 2


# ─────────────────────────────────────────────────────────────────────────────
# Bank Builder & TOML Emitter
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class BankSpec:
    bank_name: str
    cpu: str
    bin_path: Path
    toml_path: Path
    load_address: int
    size: int
    entry_pc: int
    sha1: str
    shards: int
    entry_count: int
    data_range_count: int
    code_copy_count: int


def write_bank_toml(
    toml_path: Path,
    prog_name: str,
    prog_id: str,
    load_address: int,
    size: int,
    entry_pc: int,
    sha1_hex: str,
    md5_hex: str,
    entries: List[Tuple[int, str, str]],  # (addr, mode, unique_c_name)
    data_ranges: List[Tuple[int, int, str]],  # (start, end, note)
    code_copies: List[Tuple[int, int, int, str]],  # (rt_start, src_start, sz, name)
) -> None:
    """Write the recompiler configuration for one bank."""
    lines: List[str] = [
        f"# AUTO-GENERATED by SkyRecompiled translator/prepare_rom.py -- DO NOT EDIT.",
        "[program]",
        f'name = "{prog_name}"',
        f'id = "{prog_id}"',
        f"load_address = 0x{load_address:08X}",
        f"size = 0x{size:X}",
        f"entry_pc = 0x{entry_pc:08X}",
        "",
        "[identity]",
        f'sha1 = "{sha1_hex}"',
        f'md5 = "{md5_hex}"',
        "",
    ]

    for rt_start, src_start, sz, cc_name in code_copies:
        lines.extend([
            "[[code_copy]]",
            f'name = "{cc_name}"',
            f"runtime_start = 0x{rt_start:08X}",
            f"source_start = 0x{src_start:08X}",
            f"size = 0x{sz:X}",
            "",
        ])

    for start, end, note in data_ranges:
        safe_note = note.replace("\\", "\\\\").replace('"', '\\"')
        lines.extend([
            "[[data_range]]",
            f"start = 0x{start:08X}",
            f"end = 0x{end:08X}",
            f'note = "{safe_note}"',
            "",
        ])

    for addr, mode, cname in entries:
        lines.extend([
            "[[entry_point]]",
            f"addr = 0x{addr:08X}",
            f'mode = "{mode}"',
            f'name = "{cname}"',
            "",
        ])

    toml_path.write_text("\n".join(lines), encoding="utf-8")


def deduplicate_and_filter(
    raw_entries: List[Tuple[int, str, str]],
    raw_data_ranges: List[Tuple[int, int, str]],
    valid_ranges: List[Tuple[int, int]],
) -> Tuple[List[Tuple[int, str, str]], List[Tuple[int, int, str]]]:
    """Ensure all entry points lie within valid runtime ranges, have unique C names,
    and never collide with [[data_range]] intervals."""

    def in_valid(a: int) -> bool:
        """Check whether the address lies inside a valid runtime range."""
        return any(lo <= a < hi for lo, hi in valid_ranges)

    by_addr: Dict[int, Tuple[str, str]] = {}
    for addr, mode, raw_name in raw_entries:
        align = 2 if mode == "thumb" else 4
        if addr % align != 0 or not in_valid(addr):
            continue
        if addr not in by_addr:
            by_addr[addr] = (mode, sanitize_c_ident(raw_name, addr))

    sorted_addrs = sorted(by_addr.keys())
    name_counts: Dict[str, int] = {}
    for addr in sorted_addrs:
        _, nm = by_addr[addr]
        name_counts[nm] = name_counts.get(nm, 0) + 1

    used_names: Set[str] = set()
    final_entries: List[Tuple[int, str, str]] = []
    entry_addr_set = set(sorted_addrs)

    for addr in sorted_addrs:
        mode, nm = by_addr[addr]
        if name_counts[nm] > 1 or nm in used_names:
            nm = f"{nm}_{addr:08X}"
        while nm in used_names:
            nm = f"{nm}_dup"
        used_names.add(nm)
        final_entries.append((addr, mode, nm))

    # Filter & merge non-colliding data_ranges
    clean_dr: List[Tuple[int, int, str]] = []
    for start, end, note in sorted(raw_data_ranges, key=lambda x: (x[0], x[1])):
        if start >= end:
            continue
        # Never emit a data_range that contains a declared entry_point
        if any(start <= ea < end for ea in entry_addr_set):
            continue
        clean_dr.append((start, end, note))

    return final_entries, clean_dr


def scan_arm_code_seeds(
    data: bytes,
    base_addr: int,
    limit: int,
    code_copies: List[Tuple[int, int, int]],
    prefix: str,
) -> List[Tuple[int, str, str]]:
    """Conservative ARM function discovery (BL, BLX imm, and STMFD {..,lr} prologues)."""
    seeds: List[Tuple[int, str, str]] = []

    def to_runtime(src_addr: int) -> int:
        """Translate an address through the code copy ranges when applicable."""
        for rt_s, src_s, sz in code_copies:
            if src_s <= src_addr < src_s + sz:
                return rt_s + (src_addr - src_s)
        return src_addr

    end_off = min(len(data), max(0, limit))
    for off in range(0, end_off - 3, 4):
        w = struct.unpack_from("<I", data, off)[0]
        rt_pc = to_runtime(base_addr + off)
        # Unconditional ARM BL target
        if (w & 0xFF000000) == 0xEB000000:
            imm24 = w & 0x00FFFFFF
            if imm24 & 0x800000:
                imm24 -= 0x1000000
            target = (rt_pc + 8 + (imm24 << 2)) & 0xFFFFFFFF
            seeds.append((target, "arm", f"{prefix}_bl_{target:08X}"))
        # Unambiguous ARM BLX immediate -> Thumb target
        elif (w & 0xFE000000) == 0xFA000000:
            imm24 = w & 0x00FFFFFF
            if imm24 & 0x800000:
                imm24 -= 0x1000000
            h_bit = (w >> 23) & 0x2
            target = ((rt_pc + 8 + (imm24 << 2) + h_bit) & 0xFFFFFFFF) & ~1
            seeds.append((target, "thumb", f"{prefix}_blx_{target:08X}"))
        # Standard MWCC ARM prologue STMFD sp!, {..., lr} + unconditional ARM op
        if (w & 0xFFFF4000) == 0xE92D4000 and off + 8 <= end_off:
            w1 = struct.unpack_from("<I", data, off + 4)[0]
            if (w1 >> 28) == 0xE:
                seeds.append((rt_pc, "arm", f"{prefix}_fn_{rt_pc:08X}"))
    return seeds


def scan_thumb_code_seeds(
    data: bytes,
    base_addr: int,
    limit: int,
    code_copies: List[Tuple[int, int, int]],
    seed_addrs: List[int],
    prefix: str,
) -> List[Tuple[int, str, str]]:
    """Trace known Thumb seeds to discover Thumb BL and Thumb-to-ARM BLX call targets."""
    seeds: List[Tuple[int, str, str]] = []
    end_off = min(len(data), max(0, limit))
    if end_off < 4 or not seed_addrs:
        return seeds

    def to_runtime(src_addr: int) -> int:
        for rt_s, src_s, sz in code_copies:
            if src_s <= src_addr < src_s + sz:
                return rt_s + (src_addr - src_s)
        return src_addr

    def to_buffer_offset(rt_addr: int) -> Optional[int]:
        clean = rt_addr & ~1
        for rt_s, src_s, sz in code_copies:
            if rt_s <= clean < rt_s + sz:
                off = (src_s - base_addr) + (clean - rt_s)
                if 0 <= off < len(data):
                    return off
                return None
        off = clean - base_addr
        if 0 <= off < end_off:
            return off
        return None

    visited: Set[int] = set()
    queue: List[int] = []
    for raw_seed in seed_addrs:
        clean_seed = raw_seed & ~1
        if clean_seed not in visited:
            visited.add(clean_seed)
            queue.append(clean_seed)

    while queue:
        cur_rt = queue.pop(0)
        start_off = to_buffer_offset(cur_rt)
        if start_off is None:
            continue
        # If scanning inside a code_copy source block, allow scanning up to len(data); otherwise end_off.
        scan_cap = len(data) if any(rt_s <= cur_rt < rt_s + sz for rt_s, _src_s, sz in code_copies) else end_off
        off = start_off
        steps = 0
        while off + 2 <= scan_cap and steps < 512:
            hw0 = struct.unpack_from("<H", data, off)[0]
            if (hw0 & 0xF800) == 0xF000 and off + 4 <= scan_cap:
                hw1 = struct.unpack_from("<H", data, off + 2)[0]
                hi11 = hw0 & 0x07FF
                if hi11 & 0x0400:
                    hi11 -= 0x0800
                lo11 = hw1 & 0x07FF
                rt_pc = to_runtime(base_addr + off)
                if (hw1 & 0xF800) == 0xF800:
                    target = ((rt_pc + 4 + (hi11 << 12) + (lo11 << 1)) & 0xFFFFFFFF) & ~1
                    seeds.append((target, "thumb", f"{prefix}_tbl_{target:08X}"))
                    if target not in visited:
                        visited.add(target)
                        queue.append(target)
                elif (hw1 & 0xF800) == 0xE800 and (hw1 & 1) == 0:
                    aligned_pc = (rt_pc + 4) & ~3
                    target = ((aligned_pc + (hi11 << 12) + (lo11 << 1)) & 0xFFFFFFFF) & ~3
                    seeds.append((target, "arm", f"{prefix}_tblx_{target:08X}"))
                off += 4
                steps += 2
                continue
            if hw0 == 0x4770 or (hw0 & 0xFF00) == 0xBD00 or (hw0 & 0xFF80) == 0x4700:
                break
            if (hw0 & 0xF800) == 0xE000:
                imm11 = hw0 & 0x07FF
                if imm11 & 0x0400:
                    imm11 -= 0x0800
                target = ((to_runtime(base_addr + off) + 4 + (imm11 << 1)) & 0xFFFFFFFF) & ~1
                if target not in visited and to_buffer_offset(target) is not None:
                    visited.add(target)
                    queue.append(target)
                break
            if (hw0 & 0xF000) == 0xD000 and (hw0 & 0x0F00) not in (0x0E00, 0x0F00):
                imm8 = hw0 & 0x00FF
                if imm8 & 0x80:
                    imm8 -= 0x100
                target = ((to_runtime(base_addr + off) + 4 + (imm8 << 1)) & 0xFFFFFFFF) & ~1
                if target not in visited and to_buffer_offset(target) is not None:
                    visited.add(target)
                    queue.append(target)
            off += 2
            steps += 1
    return seeds


@contextmanager
def _exclusive_dir_lock(lock_path: Path):
    """Serialize concurrent readers/writers of an extraction or generation directory."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _is_recognized_bank_output_dir(gen_dir: Path) -> bool:
    """Return True if gen_dir is empty or contains only recognized generated bank artifacts."""
    if not gen_dir.exists():
        return True
    if not gen_dir.is_dir():
        return False
    entries = list(gen_dir.iterdir())
    if not entries:
        return True
    if (gen_dir / "profile.json").is_file():
        return True
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.is_file() and entry.name.startswith("sky_") and entry.suffix in (".c", ".h"):
            continue
        return False
    return True


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via a temporary sibling file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(text)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def compute_executable_sha256(banks: List[BankSpec]) -> str:
    """Compute a deterministic SHA-256 across all extracted executable bank identities."""
    payload = [
        {
            "bank": b.bank_name,
            "cpu": b.cpu,
            "load_address": b.load_address,
            "size": b.size,
            "sha1": b.sha1,
            "code_copies": b.code_copy_count,
        }
        for b in sorted(banks, key=lambda item: item.bank_name)
    ]
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_symbols_sha256(symbols_dir: Path) -> str:
    """Compute a deterministic SHA-256 across all YAML symbol files in symbols_dir."""
    h = hashlib.sha256()
    if symbols_dir.is_dir():
        for yml in sorted(symbols_dir.rglob("*.yml")):
            rel = yml.relative_to(symbols_dir).as_posix().encode("utf-8")
            h.update(rel)
            h.update(b"\x00")
            h.update(yml.read_bytes())
            h.update(b"\x00")
    return h.hexdigest()


def compute_configs_sha256(banks: List[BankSpec]) -> str:
    """Compute a deterministic SHA-256 across all generated bank TOML configs."""
    h = hashlib.sha256()
    for b in sorted(banks, key=lambda item: item.bank_name):
        h.update(b.bank_name.encode("utf-8"))
        h.update(b"\x00")
        h.update(b.toml_path.read_bytes())
        h.update(b"\x00")
    return h.hexdigest()


def compute_build_fingerprint(
    rom_sha1: str,
    executable_sha256: str,
    region: str,
    max_function_bytes: int,
    hooks_mode: str,
    symbols_sha256: str = "",
    configs_sha256: str = "",
    recompiler_sha256: Optional[str] = None,
) -> str:
    """Compute a cache-isolation fingerprint covering inputs, symbols, configs, translator, options, and hooks."""
    payload = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "translator_version": TRANSLATOR_VERSION,
        "rom_sha1": rom_sha1,
        "executable_sha256": executable_sha256,
        "symbols_sha256": symbols_sha256,
        "configs_sha256": configs_sha256,
        "region": region,
        "max_function_bytes": max_function_bytes,
        "hooks_mode": hooks_mode,
        "recompiler_sha256": recompiler_sha256,
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _extract_rom_game_code(rom: bytes) -> str:
    raw = rom[0x0C:0x10]
    if all(b == 0 for b in raw):
        return ""
    return "".join(chr(b) if 0x20 <= b <= 0x7E else "?" for b in raw)


def evaluate_hook_compatibility(
    is_custom_rom: bool,
    region: str,
    banks: List[BankSpec],
    decoded_overlays: List[Tuple[int, int, int, int, int, bytes]],
    arm9_ram: int,
    arm9_size: int,
) -> Tuple[str, Dict[str, Dict[str, Any]], List[str]]:
    """Evaluate compatibility of fixed-address Sky runtime hooks against extracted layout."""
    warnings: List[str] = []
    if not is_custom_rom:
        hooks = {
            hook_id: {
                "enabled": True,
                "compatible": True,
                "reason": "Verified clean ROM matches pmdsky-debug guest addresses.",
            }
            for hook_id in SKY_FIXED_HOOK_IDS
        }
        return "full", hooks, warnings

    ov_ranges = {
        oid: (ram_addr, ram_addr + ram_size)
        for oid, ram_addr, ram_size, _s, _e, _b in decoded_overlays
    }
    arm9_ok = arm9_ram <= 0x02000000 and (arm9_ram + arm9_size) > arm9_ram
    extra_ov_ids = sorted(oid for oid, *_ in decoded_overlays if oid > VANILLA_MAX_OVERLAY_ID)
    detail_suffix = (
        f" Extra overlay(s) present: {', '.join(f'ov{oid:02d}' for oid in extra_ov_ids)}."
        if extra_ov_ids
        else ""
    )
    if not arm9_ok or 29 not in ov_ranges:
        warnings.append(
            "Custom ASM layout differs from standard ARM9/overlay ranges; all fixed-address Sky hooks remain disabled."
        )
    hooks = {
        hook_id: {
            "enabled": False,
            "compatible": False,
            "reason": (
                f"Disabled by custom ASM safety policy for region {region}: "
                "fixed-address guest RAM/call hooks cannot run safely on modified executables."
                + detail_suffix
            ),
        }
        for hook_id in SKY_FIXED_HOOK_IDS
    }
    return "disabled", hooks, warnings


# ─────────────────────────────────────────────────────────────────────────────
# Full ROM Extraction & Bank Preparation Pipeline
# ─────────────────────────────────────────────────────────────────────────────
def prepare_rom(
    rom_path: Path,
    symbols_dir: Path,
    out_dir: Path,
    allow_custom_rom: bool = False,
    forced_region: Optional[str] = None,
    rom_bytes: Optional[bytes] = None,
) -> Tuple[str, str, List[BankSpec]]:
    """Identify the ROM and prepare the binary inputs and configs for its banks."""
    rom = rom_bytes if rom_bytes is not None else rom_path.read_bytes()
    if len(rom) < 0x200:
        raise ValueError("ROM size is too small for a Nintendo DS header")
    rom_sha1 = hashlib.sha1(rom).hexdigest()

    if rom_sha1 in KNOWN_ROMS:
        region, rom_title_desc = KNOWN_ROMS[rom_sha1]
    elif allow_custom_rom and forced_region in ("NA", "EU"):
        region = forced_region
        rom_title_desc = f"Custom/Modified Explorers of Sky ROM ({region})"
    else:
        raise SystemExit(
            f"[prepare_rom] ERROR: Unrecognized ROM SHA-1: {rom_sha1}\n"
            f"Expected Clean USA SHA-1:    5fa96ca8d8dd6405d6cd2bad73ed68bc73a9d152\n"
            f"Expected Clean Europe SHA-1: c838a5adf1ed32d2da8454976e5b1a1aa189c139\n"
            f"(Pass --allow-custom-rom --region NA|EU for SkyTemple ROM hacks.)"
        )

    if forced_region and forced_region != region:
        raise SystemExit(f"[prepare_rom] Region mismatch: ROM is {region}, requested {forced_region}")

    arm9_off, arm9_entry, arm9_ram, arm9_size = struct.unpack_from("<IIII", rom, 0x20)
    arm7_off, arm7_entry, arm7_ram, arm7_size = struct.unpack_from("<IIII", rom, 0x30)
    fnt_off, fnt_size, fat_off, fat_size = struct.unpack_from("<IIII", rom, 0x40)
    ov9_off, ov9_size, ov7_off, ov7_size = struct.unpack_from("<IIII", rom, 0x50)

    def _check_region(offset: int, size: int, label: str) -> None:
        if offset < 0 or size < 0 or offset > len(rom) or size > len(rom) - offset:
            raise ValueError(f"{label} lies outside the ROM")

    _check_region(arm9_off, arm9_size, "ARM9")
    _check_region(arm7_off, arm7_size, "ARM7")
    _check_region(fnt_off, fnt_size, "FNT")
    _check_region(fat_off, fat_size, "FAT")
    _check_region(ov9_off, ov9_size, "ARM9 overlay table")
    if fat_size % 8 != 0:
        raise ValueError(f"Invalid FAT size: 0x{fat_size:X}")
    if ov9_size % 32 != 0:
        raise ValueError(f"Invalid ARM9 overlay table size: 0x{ov9_size:X}")
    if arm9_ram % 4 != 0 or not (NDS_MAIN_RAM_START <= arm9_ram < NDS_MAIN_RAM_END):
        raise ValueError(f"Invalid ARM9 load address: 0x{arm9_ram:08X}")
    if arm7_ram % 4 != 0 or not (NDS_MAIN_RAM_START <= arm7_ram < 0x04000000):
        raise ValueError(f"Invalid ARM7 load address: 0x{arm7_ram:08X}")
    if arm7_size < 0x1E8:
        raise ValueError("ARM7 binary is too small for autoload parameters")

    print(f"[prepare_rom] Verified {rom_title_desc}")
    print(f"[prepare_rom]   SHA-1: {rom_sha1} (Region: {region})")

    bins_dir = out_dir / "bins"
    cfgs_dir = out_dir / "configs"
    bins_dir.mkdir(parents=True, exist_ok=True)
    cfgs_dir.mkdir(parents=True, exist_ok=True)

    banks: List[BankSpec] = []

    # ── 1. ARM9 Main + ITCM Autoload ─────────────────────────────────────────
    arm9_raw = bytearray(rom[arm9_off : arm9_off + arm9_size])
    magic_idx = arm9_raw.find(NITRO_MAGIC)
    if magic_idx < 28:
        raise RuntimeError("Could not locate NitroSDK _start_ModuleParams magic in arm9.bin")
    mp_off = magic_idx - 28
    (
        al_list,
        al_list_end,
        al_start,
        bss_start,
        bss_end,
        comp_static_end,
        sdk_ver,
    ) = struct.unpack_from("<IIIIIII", arm9_raw, mp_off)

    if comp_static_end != 0:
        comp_len = comp_static_end - arm9_ram
        if comp_len < 8 or comp_len > len(arm9_raw):
            raise ValueError(f"Invalid ARM9 compressed_static_end length: 0x{comp_len:X}")
        print(f"[prepare_rom] Decompressing BLZ arm9.bin (0x{comp_len:X} B)...")
        arm9_img = bytearray(blz_decompress_backward(bytes(arm9_raw[:comp_len])))
        # NitroSDK crt0 clears compressed_static_end to 0 after decompression
        struct.pack_into("<I", arm9_img, mp_off + 20, 0)
    else:
        arm9_img = arm9_raw

    arm9_bytes = bytes(arm9_img)
    arm9_end = arm9_ram + len(arm9_bytes)
    if arm9_end > NDS_MAIN_RAM_END:
        raise ValueError(f"Decompressed ARM9 image exceeds Main RAM: 0x{arm9_end:08X}")
    if al_list > al_list_end or (al_list_end - al_list) % 12 != 0:
        raise ValueError(f"Invalid ARM9 autoload list range [0x{al_list:08X}, 0x{al_list_end:08X})")
    if al_list < arm9_ram or al_list_end > arm9_end:
        raise ValueError(f"ARM9 autoload list lies outside ARM9 image: [0x{al_list:08X}, 0x{al_list_end:08X})")
    if not (arm9_ram <= al_start <= arm9_end):
        raise ValueError(f"ARM9 autoload start lies outside ARM9 image: 0x{al_start:08X}")
    if bss_start > bss_end or bss_start < arm9_ram or bss_end > NDS_MAIN_RAM_END:
        raise ValueError(f"Invalid ARM9 BSS range [0x{bss_start:08X}, 0x{bss_end:08X})")

    arm9_code_copies: List[Tuple[int, int, int, str]] = []
    arm9_cc_tuples: List[Tuple[int, int, int]] = []
    cur_al_src = al_start
    num_al = (al_list_end - al_list) // 12
    for idx in range(num_al):
        adst, asize, _abss = struct.unpack_from("<III", arm9_bytes, (al_list - arm9_ram) + idx * 12)
        if cur_al_src < arm9_ram or cur_al_src + asize > arm9_end:
            raise ValueError(
                f"ARM9 autoload block {idx} source [0x{cur_al_src:08X}, 0x{cur_al_src + asize:08X}) "
                f"lies outside ARM9 image"
            )
        if adst == 0x01FF8000 and asize > 0:
            arm9_code_copies.append((adst, cur_al_src, asize, "itcm"))
            arm9_cc_tuples.append((adst, cur_al_src, asize))
        cur_al_src += asize

    if (arm9_entry & 1) == 0 and arm9_entry % 4 != 0:
        raise ValueError(f"Unaligned ARM9 entry_pc: 0x{arm9_entry:08X}")
    arm9_entry_clean = arm9_entry & ~1
    if not (
        (arm9_ram <= arm9_entry_clean < arm9_end)
        or any(rt <= arm9_entry_clean < rt + sz for rt, _src, sz in arm9_cc_tuples)
    ):
        raise ValueError(f"ARM9 entry_pc 0x{arm9_entry:08X} lies outside valid executable ranges")

    arm9_block = load_pmd_block_with_subregions(symbols_dir / "arm9.yml")
    arm9_hints, arm9_th_hints = collect_call_mode_hints(arm9_bytes, arm9_ram, arm9_cc_tuples)

    arm9_entry_mode = "thumb" if (arm9_entry & 1) else "arm"
    arm9_raw_entries: List[Tuple[int, str, str]] = [(arm9_entry_clean, arm9_entry_mode, "_start")]
    for sym in arm9_block.functions:
        for raw_a in pick_symbol_addrs(sym, region, ["ITCM"]):
            ca, mode = classify_func_mode(
                raw_a, arm9_bytes, arm9_ram, arm9_cc_tuples, arm9_hints, arm9_th_hints
            )
            arm9_raw_entries.append((ca, mode, sym.name))

    # Pre-scan all active overlays so cross-overlay BL/BLX calls into ARM9/ITCM
    # (e.g. unnamed helpers in arm9 called by ov34/ov11/ov29/ov36) are seeded too!
    decoded_overlays: List[Tuple[int, int, int, int, int, bytes]] = []
    cross_arm9_seeds: List[Tuple[int, str, str]] = []
    seen_oids: Set[int] = set()
    num_overlays = ov9_size // 32
    for idx in range(num_overlays):
        (
            oid,
            ram_addr,
            ram_size,
            bss_size,
            sinit_s,
            sinit_e,
            fid,
            comp_flag,
        ) = struct.unpack_from("<IIIIIIII", rom, ov9_off + idx * 32)
        if oid in seen_oids:
            raise ValueError(f"Duplicate overlay ID {oid:02d} in ARM9 overlay table")
        seen_oids.add(oid)
        if fid * 8 + 8 > fat_size:
            raise ValueError(f"Overlay {oid:02d} references out-of-bounds FAT index {fid}")
        f_start, f_end = struct.unpack_from("<II", rom, fat_off + fid * 8)
        if f_start > f_end or f_end > len(rom):
            raise ValueError(f"Overlay {oid:02d} has invalid FAT range [{f_start:#x}, {f_end:#x})")
        raw_ov = rom[f_start:f_end]
        if (comp_flag & 0x01000000) != 0:
            comp_size = comp_flag & 0x00FFFFFF
            if comp_size != 0:
                if comp_size < 8 or comp_size > len(raw_ov):
                    raise ValueError(
                        f"Overlay {oid:02d} compressed size mismatch: comp=0x{comp_size:X}, fat=0x{len(raw_ov):X}"
                    )
                ov_src = raw_ov[:comp_size]
            else:
                ov_src = raw_ov
            ov_bytes = blz_decompress_backward(ov_src)
        else:
            ov_bytes = raw_ov
        if len(ov_bytes) != ram_size:
            raise ValueError(
                f"Overlay {oid:02d} size mismatch: got 0x{len(ov_bytes):X}, header expects 0x{ram_size:X}"
            )
        if ram_size <= 0x20 and all(b == 0 for b in ov_bytes):
            continue
        if ram_addr % 4 != 0 or not (NDS_MAIN_RAM_START <= ram_addr < NDS_MAIN_RAM_END):
            raise ValueError(f"Overlay {oid:02d} has invalid load address 0x{ram_addr:08X}")
        if ram_addr + ram_size + bss_size > NDS_MAIN_RAM_END:
            raise ValueError(
                f"Overlay {oid:02d} exceeds Main RAM bounds: end=0x{ram_addr + ram_size + bss_size:08X}"
            )
        if sinit_s != 0 or sinit_e != 0:
            if (
                sinit_s > sinit_e
                or sinit_s % 4 != 0
                or (sinit_e - sinit_s) % 4 != 0
                or sinit_s < ram_addr
                or sinit_e > ram_addr + ram_size
            ):
                raise ValueError(
                    f"Overlay {oid:02d} has malformed sinit range [0x{sinit_s:08X}, 0x{sinit_e:08X})"
                )
        decoded_overlays.append((oid, ram_addr, ram_size, sinit_s, sinit_e, ov_bytes))
        text_lim = (sinit_s - ram_addr) if (ram_addr < sinit_s <= ram_addr + ram_size) else ram_size
        pre_arm_seeds = scan_arm_code_seeds(ov_bytes, ram_addr, text_lim, [], f"ov{oid:02d}")
        pre_thumb_seeds: List[int] = [t for t, m, _nm in pre_arm_seeds if m == "thumb"]
        if ram_addr <= sinit_s < sinit_e <= ram_addr + ram_size:
            for ptr_addr in range(sinit_s, sinit_e, 4):
                fn_ptr = struct.unpack_from("<I", ov_bytes, ptr_addr - ram_addr)[0]
                if (fn_ptr & 1) and ram_addr <= (fn_ptr & ~1) < ram_addr + ram_size:
                    pre_thumb_seeds.append(fn_ptr & ~1)
        pre_ov_arm_hints, pre_ov_th_hints = collect_call_mode_hints(ov_bytes, ram_addr, [])
        pre_ov_arm_hints |= arm9_hints
        pre_ov_th_hints |= arm9_th_hints
        _, pre_m0 = classify_func_mode(ram_addr, ov_bytes, ram_addr, [], pre_ov_arm_hints, pre_ov_th_hints)
        if pre_m0 == "thumb":
            pre_thumb_seeds.append(ram_addr)
        ov_yml = symbols_dir / f"overlay{oid:02d}.yml"
        if ov_yml.exists():
            pre_ov_block = load_pmd_block_with_subregions(ov_yml)
            for sym in pre_ov_block.functions:
                for raw_a in pick_symbol_addrs(sym, region, []):
                    ca, mode = classify_func_mode(
                        raw_a, ov_bytes, ram_addr, [], pre_ov_arm_hints, pre_ov_th_hints
                    )
                    if mode == "thumb":
                        pre_thumb_seeds.append(ca)
        pre_thumb_call_seeds = scan_thumb_code_seeds(
            ov_bytes, ram_addr, text_lim, [], pre_thumb_seeds, f"ov{oid:02d}"
        )
        for t, m, nm in pre_arm_seeds + pre_thumb_call_seeds:
            if (arm9_ram <= t < bss_start) or (NDS_ITCM_START <= t < NDS_ITCM_END):
                cross_arm9_seeds.append((t, m, nm))

    arm9_raw_dr: List[Tuple[int, int, str]] = [
        (arm9_ram + mp_off, arm9_ram + mp_off + 36, "_start_ModuleParams"),
        (bss_start, arm9_ram + len(arm9_bytes), "autoload_source_overwritten_by_bss"),
    ]
    for dsym in arm9_block.data:
        dlen = pick_symbol_len(dsym, region, ["ITCM"])
        if dlen and dlen > 0:
            for da in pick_symbol_addrs(dsym, region, ["ITCM"]):
                if (arm9_ram <= da and da + dlen <= bss_start) or any(
                    rt <= da and da + dlen <= rt + sz for rt, _src, sz in arm9_cc_tuples
                ):
                    arm9_raw_dr.append((da, da + dlen, dsym.name))

    def not_in_drs(addr: int, drs: List[Tuple[int, int, str]]) -> bool:
        """Check that the address lies outside every declared data range."""
        return not any(s <= addr < e for s, e, _ in drs)

    # Dynamic .text upper bound (avoids scanning .rodata/.data on both NA and EU)
    arm9_main_fn_addrs = [a for a, _, _ in arm9_raw_entries if arm9_ram <= a < bss_start]
    arm9_text_limit = (
        min(bss_start - arm9_ram, (max(arm9_main_fn_addrs) - arm9_ram) + 0x1000)
        if arm9_main_fn_addrs
        else (bss_start - arm9_ram)
    )

    # Heuristic ARM9 + ITCM function seeds (never overriding explicit data ranges)
    itcm_seeds: List[Tuple[int, str, str]] = []
    for rt_s, src_s, cc_sz in arm9_cc_tuples:
        src_off = src_s - arm9_ram
        itcm_seeds.extend(
            scan_arm_code_seeds(
                arm9_bytes[src_off : src_off + cc_sz], rt_s, cc_sz, [], "itcm"
            )
        )

    for t, m, nm in (
        scan_arm_code_seeds(arm9_bytes, arm9_ram, arm9_text_limit, arm9_cc_tuples, "arm9")
        + itcm_seeds
        + cross_arm9_seeds
    ):
        if (
            (arm9_ram <= t < arm9_ram + arm9_text_limit)
            or any(rt <= t < rt + sz for rt, _src, sz in arm9_cc_tuples)
        ) and not_in_drs(t, arm9_raw_dr):
            arm9_raw_entries.append((t, m, nm))

    arm9_thumb_seeds = [a for a, m, _nm in arm9_raw_entries if m == "thumb"]
    for t, m, nm in scan_thumb_code_seeds(
        arm9_bytes, arm9_ram, arm9_text_limit, arm9_cc_tuples, arm9_thumb_seeds, "arm9"
    ):
        if (
            (arm9_ram <= t < arm9_ram + arm9_text_limit)
            or any(rt <= t < rt + sz for rt, _src, sz in arm9_cc_tuples)
        ) and not_in_drs(t, arm9_raw_dr):
            arm9_raw_entries.append((t, m, nm))

    arm9_valid_ranges = [(arm9_ram, bss_start)] + [
        (rt, rt + sz) for rt, _src, sz in arm9_cc_tuples
    ]
    if not any(lo <= arm9_entry_clean < hi for lo, hi in arm9_valid_ranges):
        raise ValueError(f"ARM9 entry_pc 0x{arm9_entry:08X} lies outside valid executable ranges")
    arm9_entries, arm9_drs = deduplicate_and_filter(
        arm9_raw_entries, arm9_raw_dr, arm9_valid_ranges
    )
    if not arm9_entries or not any(addr == arm9_entry_clean for addr, _m, _n in arm9_entries):
        raise ValueError(f"ARM9 entry_pc 0x{arm9_entry:08X} was excluded from valid entry points")

    reg_suffix = f"_{region.lower()}"
    arm9_bin_path = bins_dir / f"sky_arm9_main{reg_suffix}.bin"
    arm9_toml_path = cfgs_dir / f"sky_arm9_main{reg_suffix}.toml"
    arm9_bin_path.write_bytes(arm9_bytes)
    arm9_sha1 = hashlib.sha1(arm9_bytes).hexdigest()
    arm9_md5 = hashlib.md5(arm9_bytes).hexdigest()
    write_bank_toml(
        arm9_toml_path,
        f"PMD Explorers of Sky ({region}) -- ARM9 Main + ITCM",
        f"C2S_{region}_ARM9",
        arm9_ram,
        len(arm9_bytes),
        arm9_entry_clean,
        arm9_sha1,
        arm9_md5,
        arm9_entries,
        arm9_drs,
        arm9_code_copies,
    )
    banks.append(
        BankSpec(
            bank_name=f"sky_arm9_main{reg_suffix}",
            cpu="arm9",
            bin_path=arm9_bin_path,
            toml_path=arm9_toml_path,
            load_address=arm9_ram,
            size=len(arm9_bytes),
            entry_pc=arm9_entry_clean,
            sha1=arm9_sha1,
            shards=16,
            entry_count=len(arm9_entries),
            data_range_count=len(arm9_drs),
            code_copy_count=len(arm9_code_copies),
        )
    )

    # ── 2. ARM7 Main + WRAM (0x037F8000) + RAM (0x027E0000) ──────────────────
    arm7_bytes = rom[arm7_off : arm7_off + arm7_size]
    arm7_end = arm7_ram + len(arm7_bytes)
    # Locate ARM7 autoload descriptors at end of arm7.bin (0x23801D0 params)
    a7_al_list, a7_al_list_end, a7_al_start, _a7_bss_s = struct.unpack_from(
        "<IIII", arm7_bytes, 0x1D0
    )
    if a7_al_list > a7_al_list_end or (a7_al_list_end - a7_al_list) % 12 != 0:
        raise ValueError(f"Invalid ARM7 autoload list range [0x{a7_al_list:08X}, 0x{a7_al_list_end:08X})")
    if a7_al_list < arm7_ram or a7_al_list_end > arm7_end:
        raise ValueError(f"ARM7 autoload list lies outside ARM7 image: [0x{a7_al_list:08X}, 0x{a7_al_list_end:08X})")
    if not (arm7_ram <= a7_al_start <= arm7_end):
        raise ValueError(f"ARM7 autoload start lies outside ARM7 image: 0x{a7_al_start:08X}")
    arm7_code_copies: List[Tuple[int, int, int, str]] = []
    arm7_cc_tuples: List[Tuple[int, int, int]] = []
    cur_a7_src = a7_al_start
    for idx in range((a7_al_list_end - a7_al_list) // 12):
        adst, asize, _abss = struct.unpack_from(
            "<III", arm7_bytes, (a7_al_list - arm7_ram) + idx * 12
        )
        if cur_a7_src < arm7_ram or cur_a7_src + asize > arm7_end:
            raise ValueError(
                f"ARM7 autoload block {idx} source [0x{cur_a7_src:08X}, 0x{cur_a7_src + asize:08X}) "
                f"lies outside ARM7 image"
            )
        label = "arm7_wram" if adst >= 0x03000000 else f"arm7_ram_{idx}"
        arm7_code_copies.append((adst, cur_a7_src, asize, label))
        arm7_cc_tuples.append((adst, cur_a7_src, asize))
        cur_a7_src += asize

    if (arm7_entry & 1) == 0 and arm7_entry % 4 != 0:
        raise ValueError(f"Unaligned ARM7 entry_pc: 0x{arm7_entry:08X}")
    arm7_entry_clean = arm7_entry & ~1
    if not (
        (arm7_ram <= arm7_entry_clean < arm7_end)
        or any(rt <= arm7_entry_clean < rt + sz for rt, _src, sz in arm7_cc_tuples)
    ):
        raise ValueError(f"ARM7 entry_pc 0x{arm7_entry:08X} lies outside valid executable ranges")

    arm7_block = load_pmd_block_with_subregions(symbols_dir / "arm7.yml")
    a7_hints, a7_th_hints = collect_call_mode_hints(arm7_bytes, arm7_ram, arm7_cc_tuples)

    arm7_entry_mode = "thumb" if (arm7_entry & 1) else "arm"
    arm7_raw_entries: List[Tuple[int, str, str]] = [(arm7_entry_clean, arm7_entry_mode, "_start_arm7")]
    for sym in arm7_block.functions:
        for raw_a in pick_symbol_addrs(sym, region, ["WRAM", "RAM"]):
            ca, mode = classify_func_mode(
                raw_a, arm7_bytes, arm7_ram, arm7_cc_tuples, a7_hints, a7_th_hints
            )
            arm7_raw_entries.append((ca, mode, sym.name))

    arm7_raw_dr: List[Tuple[int, int, str]] = [
        (arm7_ram + 0x1D0, arm7_ram + 0x1E8, "arm7_module_params"),
        (a7_al_start, arm7_ram + len(arm7_bytes), "arm7_autoload_sources"),
    ]
    for dsym in arm7_block.data:
        dlen = pick_symbol_len(dsym, region, ["WRAM", "RAM"])
        if dlen and dlen > 0:
            for da in pick_symbol_addrs(dsym, region, ["WRAM", "RAM"]):
                arm7_raw_dr.append((da, da + dlen, dsym.name))

    for t, m, nm in scan_arm_code_seeds(
        arm7_bytes, arm7_ram, len(arm7_bytes), arm7_cc_tuples, "arm7"
    ):
        if not_in_drs(t, arm7_raw_dr):
            arm7_raw_entries.append((t, m, nm))

    arm7_thumb_seeds = [a for a, m, _nm in arm7_raw_entries if m == "thumb"]
    for t, m, nm in scan_thumb_code_seeds(
        arm7_bytes, arm7_ram, len(arm7_bytes), arm7_cc_tuples, arm7_thumb_seeds, "arm7"
    ):
        if not_in_drs(t, arm7_raw_dr):
            arm7_raw_entries.append((t, m, nm))

    arm7_valid_ranges = [(arm7_ram, a7_al_start)] + [
        (rt, rt + sz) for rt, _src, sz in arm7_cc_tuples
    ]
    if not any(lo <= arm7_entry_clean < hi for lo, hi in arm7_valid_ranges):
        raise ValueError(f"ARM7 entry_pc 0x{arm7_entry:08X} lies outside valid executable ranges")
    arm7_entries, arm7_drs = deduplicate_and_filter(
        arm7_raw_entries, arm7_raw_dr, arm7_valid_ranges
    )
    if not arm7_entries or not any(addr == arm7_entry_clean for addr, _m, _n in arm7_entries):
        raise ValueError(f"ARM7 entry_pc 0x{arm7_entry:08X} was excluded from valid entry points")

    arm7_bin_path = bins_dir / f"sky_arm7_main{reg_suffix}.bin"
    arm7_toml_path = cfgs_dir / f"sky_arm7_main{reg_suffix}.toml"
    arm7_bin_path.write_bytes(arm7_bytes)
    arm7_sha1 = hashlib.sha1(arm7_bytes).hexdigest()
    arm7_md5 = hashlib.md5(arm7_bytes).hexdigest()
    write_bank_toml(
        arm7_toml_path,
        f"PMD Explorers of Sky ({region}) -- ARM7 Driver",
        f"C2S_{region}_ARM7",
        arm7_ram,
        len(arm7_bytes),
        arm7_entry_clean,
        arm7_sha1,
        arm7_md5,
        arm7_entries,
        arm7_drs,
        arm7_code_copies,
    )
    banks.append(
        BankSpec(
            bank_name=f"sky_arm7_main{reg_suffix}",
            cpu="arm7",
            bin_path=arm7_bin_path,
            toml_path=arm7_toml_path,
            load_address=arm7_ram,
            size=len(arm7_bytes),
            entry_pc=arm7_entry_clean,
            sha1=arm7_sha1,
            shards=4,
            entry_count=len(arm7_entries),
            data_range_count=len(arm7_drs),
            code_copy_count=len(arm7_code_copies),
        )
    )

    # ── 3. ARM9 Overlays (ov00 .. ov35) ──────────────────────────────────────
    for oid, ram_addr, ram_size, sinit_s, sinit_e, ov_bytes in decoded_overlays:
        ov_yml = symbols_dir / f"overlay{oid:02d}.yml"
        ov_block = load_pmd_block_with_subregions(ov_yml) if ov_yml.exists() else PmdBlock(f"overlay{oid}")

        ov_arm_hints, ov_th_hints = collect_call_mode_hints(ov_bytes, ram_addr, [])
        # Merge cross-calls from arm9 into non-overlapping/exact hints
        ov_arm_hints |= arm9_hints
        ov_th_hints |= arm9_th_hints

        ov_raw_entries: List[Tuple[int, str, str]] = []
        # Offset 0 of every active NitroSDK overlay in EoS is an entry function
        c0, m0 = classify_func_mode(
            ram_addr, ov_bytes, ram_addr, [], ov_arm_hints, ov_th_hints
        )
        ov_raw_entries.append((c0, m0, f"ov{oid:02d}_entry"))

        # Static initializers [sinit_s, sinit_e)
        ov_raw_dr: List[Tuple[int, int, str]] = []
        if ram_addr <= sinit_s < sinit_e <= ram_addr + ram_size:
            ov_raw_dr.append((sinit_s, sinit_e, f"ov{oid:02d}_sinit_table"))
            for ptr_addr in range(sinit_s, sinit_e, 4):
                fn_ptr = struct.unpack_from("<I", ov_bytes, ptr_addr - ram_addr)[0]
                if fn_ptr != 0 and ram_addr <= (fn_ptr & ~1) < ram_addr + ram_size:
                    ca, mode = classify_func_mode(
                        fn_ptr, ov_bytes, ram_addr, [], ov_arm_hints, ov_th_hints
                    )
                    ov_raw_entries.append((ca, mode, f"ov{oid:02d}_sinit_{ca:08X}"))

        # pmdsky-debug named functions
        for sym in ov_block.functions:
            for raw_a in pick_symbol_addrs(sym, region, []):
                ca, mode = classify_func_mode(
                    raw_a, ov_bytes, ram_addr, [], ov_arm_hints, ov_th_hints
                )
                ov_raw_entries.append((ca, mode, sym.name))

        # pmdsky-debug data ranges
        for dsym in ov_block.data:
            dlen = pick_symbol_len(dsym, region, [])
            if dlen and dlen > 0:
                for da in pick_symbol_addrs(dsym, region, []):
                    if ram_addr <= da and da + dlen <= ram_addr + ram_size:
                        ov_raw_dr.append((da, da + dlen, dsym.name))

        # Heuristic prologue + internal BL/BLX discovery across all overlays
        text_lim = (sinit_s - ram_addr) if (ram_addr < sinit_s <= ram_addr + ram_size) else ram_size
        for t, m, nm in scan_arm_code_seeds(ov_bytes, ram_addr, text_lim, [], f"ov{oid:02d}"):
            if ram_addr <= t < ram_addr + text_lim and not_in_drs(t, ov_raw_dr):
                ov_raw_entries.append((t, m, nm))

        ov_thumb_seeds = [a for a, m, _nm in ov_raw_entries if m == "thumb"]
        for t, m, nm in scan_thumb_code_seeds(
            ov_bytes, ram_addr, text_lim, [], ov_thumb_seeds, f"ov{oid:02d}"
        ):
            if ram_addr <= t < ram_addr + text_lim and not_in_drs(t, ov_raw_dr):
                ov_raw_entries.append((t, m, nm))

        ov_entries, ov_drs = deduplicate_and_filter(
            ov_raw_entries, ov_raw_dr, [(ram_addr, ram_addr + ram_size)]
        )
        if not ov_entries:
            raise ValueError(f"Overlay {oid:02d} produced no valid entry points")
        first_entry_pc = ov_entries[0][0]

        bank_name = f"sky_arm9_ov{oid:02d}{reg_suffix}"
        ov_bin_path = bins_dir / f"{bank_name}.bin"
        ov_toml_path = cfgs_dir / f"{bank_name}.toml"
        ov_bin_path.write_bytes(ov_bytes)
        ov_sha1 = hashlib.sha1(ov_bytes).hexdigest()
        ov_md5 = hashlib.md5(ov_bytes).hexdigest()
        write_bank_toml(
            ov_toml_path,
            f"PMD Explorers of Sky ({region}) -- Overlay {oid:02d}",
            f"C2S_{region}_OV{oid:02d}",
            ram_addr,
            ram_size,
            first_entry_pc,
            ov_sha1,
            ov_md5,
            ov_entries,
            ov_drs,
            [],
        )
        banks.append(
            BankSpec(
                bank_name=bank_name,
                cpu="arm9",
                bin_path=ov_bin_path,
                toml_path=ov_toml_path,
                load_address=ram_addr,
                size=ram_size,
                entry_pc=first_entry_pc,
                sha1=ov_sha1,
                shards=choose_shard_count(ram_size),
                entry_count=len(ov_entries),
                data_range_count=len(ov_drs),
                code_copy_count=0,
            )
        )

    is_custom_rom = rom_sha1 not in KNOWN_ROMS
    game_code = _extract_rom_game_code(rom)
    executable_sha256 = compute_executable_sha256(banks)
    symbols_sha256 = compute_symbols_sha256(symbols_dir)
    configs_sha256 = compute_configs_sha256(banks)
    hooks_mode, hooks, warnings = evaluate_hook_compatibility(
        is_custom_rom, region, banks, decoded_overlays, arm9_ram, len(arm9_bytes)
    )
    if is_custom_rom and game_code and game_code != EXPECTED_GAME_CODES.get(region):
        warnings.append(
            f"ROM header game code '{game_code}' differs from expected '{EXPECTED_GAME_CODES.get(region)}' for region {region}."
        )
    active_overlays = sorted(oid for oid, *_ in decoded_overlays)
    extra_overlays = sorted(oid for oid in active_overlays if oid > VANILLA_MAX_OVERLAY_ID)
    has_overlay36 = 36 in active_overlays
    build_fingerprint = compute_build_fingerprint(
        rom_sha1,
        executable_sha256,
        region,
        8192,
        hooks_mode,
        symbols_sha256=symbols_sha256,
        configs_sha256=configs_sha256,
    )

    manifest = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "translator_version": TRANSLATOR_VERSION,
        "rom_sha1": rom_sha1,
        "executable_sha256": executable_sha256,
        "symbols_sha256": symbols_sha256,
        "configs_sha256": configs_sha256,
        "build_fingerprint": build_fingerprint,
        "region": region,
        "title": rom_title_desc,
        "is_custom_rom": is_custom_rom,
        "game_code": game_code,
        "hooks_mode": hooks_mode,
        "hooks": hooks,
        "has_overlay36": has_overlay36,
        "active_overlays": active_overlays,
        "extra_overlays": extra_overlays,
        "warnings": warnings,
        "bank_count": len(banks),
        "banks": [
            {
                "bank": b.bank_name,
                "cpu": b.cpu,
                "bin": str(b.bin_path.resolve()),
                "toml": str(b.toml_path.resolve()),
                "load_address": f"0x{b.load_address:08X}",
                "size": b.size,
                "entry_pc": f"0x{b.entry_pc:08X}",
                "sha1": b.sha1,
                "shards": b.shards,
                "entry_points": b.entry_count,
                "data_ranges": b.data_range_count,
                "code_copies": b.code_copy_count,
            }
            for b in banks
        ],
    }
    manifest_path = out_dir / "manifest.json"
    _atomic_write_text(manifest_path, json.dumps(manifest, indent=2) + "\n")

    total_entries = sum(b.entry_count for b in banks)
    total_drs = sum(b.data_range_count for b in banks)
    print(
        f"[prepare_rom] Generated {len(banks)} banks ({total_entries} seeded entry points, "
        f"{total_drs} data ranges) -> {out_dir}"
    )
    return rom_sha1, region, banks


def run_recompiler_for_bank(
    recompiler: Path,
    bank: BankSpec,
    gen_dir: Path,
    audit_only: bool,
    max_function_bytes: int,
) -> Tuple[str, int, str]:
    """Audit or compile one bank and collect the subprocess result."""
    cmd = [
        str(recompiler),
        "--config",
        str(bank.toml_path),
        "--bin",
        str(bank.bin_path),
        "--bank",
        bank.bank_name,
    ]
    if audit_only:
        cmd.append("--audit")
    else:
        cmd.extend([
            "--out",
            str(gen_dir),
            "--validate-live-bytes",
            "--coalesce-fallthroughs",
            "--max-function-bytes",
            str(max_function_bytes),
            "--shards",
            str(bank.shards),
            "--stable-address-shards",
        ])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    return bank.bank_name, proc.returncode, out


def resolve_output_dirs(
    repo_root: Path,
    rom_sha1: str,
    region: str,
    out_dir: Path,
    gen_dir: Path,
    is_default_out: bool,
    is_default_gen: bool,
) -> Tuple[Path, Path]:
    """Resolve extraction and generated-bank cache directories, isolating custom ROMs."""
    reg_code = "us" if region in ("NA", "US") else region.lower()
    if rom_sha1 in KNOWN_ROMS:
        resolved_out = (repo_root / "build" / f"extracted_sky_{reg_code}") if is_default_out else out_dir
        resolved_gen = (repo_root / "build" / f"generated_sky_{reg_code}") if is_default_gen else gen_dir
    else:
        tag = rom_sha1[:12]
        resolved_out = (
            (repo_root / "build" / f"extracted_sky_custom_{reg_code}_{tag}")
            if is_default_out
            else out_dir
        )
        resolved_gen = (
            (repo_root / "build" / f"generated_sky_custom_{reg_code}_{tag}")
            if is_default_gen
            else gen_dir
        )
    return resolved_out, resolved_gen


def main() -> int:
    """Parse CLI arguments and prepare, audit, or compile the ROM banks."""
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Prepare & statically recompile PMD: Explorers of Sky ROM")
    parser.add_argument("--rom", required=True, type=Path, help="Path to legally owned EoS .nds ROM")
    parser.add_argument(
        "--symbols-dir",
        type=Path,
        default=repo_root / "third_party" / "pmdsky-debug" / "symbols",
        help="Path to pmdsky-debug/symbols directory",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Directory for extracted binaries and generated TOML configs (defaults to build/extracted_sky_<region> or isolated custom cache)",
    )
    parser.add_argument("--allow-custom-rom", action="store_true", help="Allow modified/SkyTemple ROMs")
    parser.add_argument("--region", choices=["NA", "EU"], help="Explicit region override for custom ROMs")
    parser.add_argument("--audit", action="store_true", help="Run nds_recompile --audit across all banks")
    parser.add_argument("--compile", action="store_true", help="Emit C static banks via nds_recompile")
    parser.add_argument(
        "--recompiler",
        type=Path,
        default=repo_root / "build" / "recompiler" / ("nds_recompile.exe" if os.name == "nt" else "nds_recompile"),
        help="Path to built nds_recompile binary",
    )
    parser.add_argument(
        "--gen-dir",
        type=Path,
        default=None,
        help="Output directory for generated C bank shards (defaults to build/generated_sky_<region> or isolated custom cache)",
    )
    parser.add_argument("--max-function-bytes", type=int, default=8192, help="Max function chunk bytes (<=8192)")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 8, help="Parallel recompiler workers")
    parser.add_argument(
        "--expected-rom-sha1",
        type=str,
        default=None,
        help="Fail if the ROM snapshot SHA-1 does not match this expected 40-hex digest",
    )

    args = parser.parse_args()
    if not args.rom.is_file():
        print(f"[prepare_rom] ERROR: ROM file not found: {args.rom}", file=sys.stderr)
        return 1

    is_default_out = args.out_dir is None
    is_default_gen = args.gen_dir is None
    default_out_us = repo_root / "build" / "extracted_sky_us"
    default_gen_us = repo_root / "build" / "generated_sky_us"

    # Read ROM once so hashing, cache directory selection, and bank extraction use the same snapshot.
    rom_snapshot = args.rom.read_bytes()
    rom_sha1 = hashlib.sha1(rom_snapshot).hexdigest()
    if args.expected_rom_sha1 is not None:
        expected_sha1 = args.expected_rom_sha1.strip().lower()
        if len(expected_sha1) != 40 or any(c not in "0123456789abcdef" for c in expected_sha1):
            print(
                f"[prepare_rom] ERROR: --expected-rom-sha1 must be a 40-character hex SHA-1 digest, got {args.expected_rom_sha1!r}",
                file=sys.stderr,
            )
            return 1
        if rom_sha1 != expected_sha1:
            print(
                f"[prepare_rom] ERROR: ROM SHA-1 mismatch: expected {expected_sha1}, got {rom_sha1} ({args.rom})",
                file=sys.stderr,
            )
            return 1
    detected_region = KNOWN_ROMS.get(rom_sha1, (args.region or "NA", ""))[0]

    out_dir, gen_dir = resolve_output_dirs(
        repo_root,
        rom_sha1,
        detected_region,
        args.out_dir or default_out_us,
        args.gen_dir or default_gen_us,
        is_default_out,
        is_default_gen,
    )

    resolved_out = out_dir.resolve()
    resolved_gen = gen_dir.resolve()

    if args.compile:
        if (
            resolved_out == resolved_gen
            or resolved_out.is_relative_to(resolved_gen)
            or resolved_gen.is_relative_to(resolved_out)
        ):
            print(
                f"[prepare_rom] ERROR: --out-dir ({resolved_out}) and --gen-dir ({resolved_gen}) must not be equal or overlap.",
                file=sys.stderr,
            )
            return 1
        if not _is_recognized_bank_output_dir(resolved_gen):
            print(
                f"[prepare_rom] ERROR: Refusing to overwrite unrecognized non-empty --gen-dir: {resolved_gen}",
                file=sys.stderr,
            )
            return 1

    out_lock_path = resolved_out.parent / f".{resolved_out.name}.lock"
    gen_lock_path = resolved_gen.parent / f".{resolved_gen.name}.lock"
    locks_to_acquire = [out_lock_path]
    if args.compile:
        locks_to_acquire.append(gen_lock_path)
    locks_to_acquire = sorted(set(locks_to_acquire), key=lambda p: str(p))

    with ExitStack() as lock_stack:
        for lp in locks_to_acquire:
            lock_stack.enter_context(_exclusive_dir_lock(lp))
        sha1, region, banks = prepare_rom(
            args.rom,
            args.symbols_dir,
            out_dir,
            allow_custom_rom=args.allow_custom_rom,
            forced_region=args.region,
            rom_bytes=rom_snapshot,
        )

        if not args.audit and not args.compile:
            return 0

        if not args.recompiler.is_file():
            print(f"[prepare_rom] ERROR: nds_recompile not found at {args.recompiler}", file=sys.stderr)
            return 1

        recompiler_sha256 = hashlib.sha256(args.recompiler.read_bytes()).hexdigest()
        manifest_path = out_dir / "manifest.json"
        manifest_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        compiled_fingerprint = compute_build_fingerprint(
            sha1,
            manifest_doc["executable_sha256"],
            region,
            args.max_function_bytes,
            manifest_doc["hooks_mode"],
            symbols_sha256=manifest_doc.get("symbols_sha256", ""),
            configs_sha256=manifest_doc.get("configs_sha256", ""),
            recompiler_sha256=recompiler_sha256,
        )
        manifest_doc["recompiler_sha256"] = recompiler_sha256
        manifest_doc["max_function_bytes"] = args.max_function_bytes
        manifest_doc["build_fingerprint"] = compiled_fingerprint
        _atomic_write_text(manifest_path, json.dumps(manifest_doc, indent=2) + "\n")

        mode_label = "Auditing" if args.audit else f"Recompiling -> {gen_dir}"
        print(f"[prepare_rom] {mode_label} {len(banks)} banks using {args.jobs} threads...")

        if args.audit:
            failures = 0
            results: Dict[str, str] = {}
            with ThreadPoolExecutor(max_workers=args.jobs) as pool:
                futs = {
                    pool.submit(
                        run_recompiler_for_bank,
                        args.recompiler,
                        b,
                        gen_dir,
                        True,
                        args.max_function_bytes,
                    ): b
                    for b in banks
                }
                for fut in as_completed(futs):
                    bname, rc, log = fut.result()
                    results[bname] = log
                    if rc != 0:
                        failures += 1
                        print(f"\n[FAIL] {bname} (exit {rc}):\n{log}", file=sys.stderr)

            for b in banks:
                log = results[b.bank_name]
                finder_line = next((ln for ln in log.splitlines() if ln.startswith("[finder] functions=")), "")
                not_impl = ""
                if "NOT-IMPLEMENTED ops" in log:
                    after = log.split("NOT-IMPLEMENTED ops", 1)[1].splitlines()[1:3]
                    not_impl = " | not_impl=" + ",".join(s.strip() for s in after if s.strip())
                print(f"  {b.bank_name:15s}: {finder_line + not_impl}")

            if failures:
                print(f"[prepare_rom] ERROR: {failures} bank(s) failed.", file=sys.stderr)
                return 1
            print(f"[prepare_rom] SUCCESS: All {len(banks)} banks processed cleanly!")
            return 0

        resolved_gen.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=resolved_gen.parent, prefix=f".{resolved_gen.name}.") as staging_tmp:
            staging_dir = Path(staging_tmp)
            failures = 0
            results = {}
            with ThreadPoolExecutor(max_workers=args.jobs) as pool:
                futs = {
                    pool.submit(
                        run_recompiler_for_bank,
                        args.recompiler,
                        b,
                        staging_dir,
                        False,
                        args.max_function_bytes,
                    ): b
                    for b in banks
                }
                for fut in as_completed(futs):
                    bname, rc, log = fut.result()
                    results[bname] = log
                    if rc != 0:
                        failures += 1
                        print(f"\n[FAIL] {bname} (exit {rc}):\n{log}", file=sys.stderr)

            for b in banks:
                log = results[b.bank_name]
                emit_line = next((ln for ln in log.splitlines() if ln.startswith("[emit] bank ")), "")
                print(f"  {b.bank_name:15s}: {emit_line}")

            if failures:
                print(f"[prepare_rom] ERROR: {failures} bank(s) failed.", file=sys.stderr)
                return 1

            staged_files = sorted(p.name for p in staging_dir.iterdir() if p.is_file())
            profile_doc = {
                "schema_version": PROFILE_SCHEMA_VERSION,
                "translator_version": TRANSLATOR_VERSION,
                "rom_sha1": sha1,
                "executable_sha256": manifest_doc["executable_sha256"],
                "symbols_sha256": manifest_doc.get("symbols_sha256", ""),
                "configs_sha256": manifest_doc.get("configs_sha256", ""),
                "build_fingerprint": compiled_fingerprint,
                "recompiler_sha256": recompiler_sha256,
                "max_function_bytes": args.max_function_bytes,
                "region": region,
                "is_custom_rom": manifest_doc["is_custom_rom"],
                "game_code": manifest_doc["game_code"],
                "hooks_mode": manifest_doc["hooks_mode"],
                "hooks": manifest_doc["hooks"],
                "has_overlay36": manifest_doc["has_overlay36"],
                "active_overlays": manifest_doc["active_overlays"],
                "extra_overlays": manifest_doc["extra_overlays"],
                "warnings": manifest_doc["warnings"],
                "bank_count": len(banks),
                "extracted_dir": str(out_dir.resolve()),
                "generated_dir": str(gen_dir.resolve()),
                "generated_files": staged_files,
            }
            _atomic_write_text(staging_dir / "profile.json", json.dumps(profile_doc, indent=2) + "\n")

            if not _is_recognized_bank_output_dir(resolved_gen):
                raise RuntimeError(f"Refusing to overwrite unrecognized non-empty --gen-dir: {resolved_gen}")
            backup_dir: Optional[Path] = None
            if resolved_gen.exists():
                backup_dir = resolved_gen.parent / f".{resolved_gen.name}.bak.{os.getpid()}"
                if backup_dir.exists():
                    shutil.rmtree(backup_dir)
                os.replace(resolved_gen, backup_dir)
            try:
                os.replace(staging_dir, resolved_gen)
            except Exception:
                if backup_dir is not None and backup_dir.exists() and not resolved_gen.exists():
                    os.replace(backup_dir, resolved_gen)
                raise
            if backup_dir is not None and backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)

    print(f"[prepare_rom] SUCCESS: All {len(banks)} banks processed cleanly!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
