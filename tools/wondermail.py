#!/usr/bin/env python3
"""
SkyRecompiled -- Wonder Mail S & Online Rescue Codec
===================================================
Bitstream codec, checksum verifier, and 54-character password encoder/decoder
for Pokémon Mystery Dungeon: Explorers of Sky.

Supports:
  - Wonder Mail S (34-character missions)
  - Friend Rescue SOS Mail (54-character rescue requests)
  - Friend Rescue A-OK Mail (54-character rescue completions)
  - Friend Rescue Thank-You Mail

Ensures 100% offline password compatibility so players never rely exclusively
on online servers!
"""

from __future__ import annotations

import argparse
import binascii
import struct
import sys
from dataclasses import dataclass
from typing import Optional, Tuple

# Official 32-character alphabet extracted directly from Explorers of Sky ROM
# (Address 0x0209E0E8 in ARM9 Main)
WONDER_MAIL_CHARSET = "&67NPR89F0+#STXY45MCHJ-K12=%3Q@W"
CHAR_TO_VAL = {c: i for i, c in enumerate(WONDER_MAIL_CHARSET)}

# Official 34-position bit-swap permutation table for Wonder Mail S
# (Address 0x0209E108 in ARM9 Main)
BITS_SWAP = [
    7, 27, 13, 31, 21, 26, 6, 1, 23, 28, 9, 30, 10, 32, 16, 33,
    15, 8, 29, 17, 20, 0, 19, 22, 5, 18, 14, 4, 3, 24, 2, 11, 12, 25
]
INVERSE_SWAP = [0] * len(BITS_SWAP)
for i, pos in enumerate(BITS_SWAP):
    INVERSE_SWAP[pos] = i

# Official 54-position swap permutation table for Friend Rescue Mail
# (Address 0x0209E12C in NA ARM9 Main)
RESCUE_BITS_SWAP = [
    13, 7, 25, 15, 4, 29, 42, 49, 8, 19, 45, 24, 14, 26, 27, 41,
    1, 32, 33, 34, 17, 51, 38, 0, 53, 10, 43, 31, 18, 35, 44, 23,
    39, 16, 28, 48, 11, 2, 36, 9, 50, 5, 40, 52, 46, 3, 30, 12,
    37, 20, 47, 22, 6, 21
]

# Official 256-byte Wonder Mail / Rescue encryption table
# (Address 0x0209E2A0 in NA ARM9 Main)
WONDER_MAIL_ENCRYPTION_TABLE = (
    0x2E, 0x75, 0x3F, 0x99, 0x09, 0x6C, 0xBC, 0x61, 0x7C, 0x2A, 0x96, 0x4A, 0xF4, 0x6D, 0x29, 0xFA,
    0x90, 0x14, 0x9D, 0x33, 0x6F, 0xCB, 0x49, 0x3C, 0x48, 0x80, 0x7B, 0x46, 0x67, 0x01, 0x17, 0x59,
    0xB8, 0xFA, 0x70, 0xC0, 0x44, 0x78, 0x48, 0xFB, 0x26, 0x80, 0x81, 0xFC, 0xFD, 0x61, 0x70, 0xC7,
    0xFE, 0xA8, 0x70, 0x28, 0x6C, 0x9C, 0x07, 0xA4, 0xCB, 0x3F, 0x70, 0xA3, 0x8C, 0xD6, 0xFF, 0xB0,
    0x7A, 0x3A, 0x35, 0x54, 0xE9, 0x9A, 0x3B, 0x61, 0x16, 0x41, 0xE9, 0xA3, 0x90, 0xA3, 0xE9, 0xEE,
    0x0E, 0xFA, 0xDC, 0x9B, 0xD6, 0xFB, 0x24, 0xB5, 0x41, 0x9A, 0x20, 0xBA, 0xB3, 0x51, 0x7A, 0x36,
    0x3E, 0x60, 0x0E, 0x3D, 0x02, 0xB0, 0x34, 0x57, 0x69, 0x81, 0xEB, 0x67, 0xF3, 0xEB, 0x8C, 0x47,
    0x93, 0xCE, 0x2A, 0xAF, 0x35, 0xF4, 0x74, 0x87, 0x50, 0x2C, 0x39, 0x68, 0xBB, 0x47, 0x1A, 0x02,
    0xA3, 0x93, 0x64, 0x2E, 0x8C, 0xAD, 0xB1, 0xC4, 0x61, 0x04, 0x5F, 0xBD, 0x59, 0x21, 0x1C, 0xE7,
    0x0E, 0x29, 0x26, 0x97, 0x70, 0xA9, 0xCD, 0x18, 0xA3, 0x7B, 0x74, 0x70, 0x96, 0xDE, 0xA6, 0x72,
    0xDD, 0x13, 0x93, 0xAA, 0x90, 0x6C, 0xA7, 0xB5, 0x76, 0x2F, 0xA8, 0x7A, 0xC8, 0x81, 0x06, 0xBB,
    0x85, 0x75, 0x11, 0x0C, 0xD2, 0xD1, 0xC9, 0xF8, 0x81, 0x70, 0xEE, 0xC8, 0x71, 0x53, 0x3D, 0xAF,
    0x76, 0xCB, 0x0D, 0xC1, 0x56, 0x28, 0xE8, 0x3C, 0x61, 0x64, 0x4B, 0xB8, 0xEF, 0x3B, 0x41, 0x09,
    0x72, 0x07, 0x50, 0xAD, 0xF3, 0x2E, 0x5C, 0x43, 0xFF, 0xC3, 0xB3, 0x32, 0x7A, 0x3E, 0x9C, 0xA3,
    0xC2, 0xAB, 0x10, 0x60, 0x99, 0xFB, 0x08, 0x8A, 0x90, 0x57, 0x8A, 0x7F, 0x61, 0x90, 0x21, 0x88,
    0x55, 0xE8, 0xFC, 0x4B, 0x0D, 0x4A, 0x7A, 0x48, 0xC9, 0xB0, 0xC7, 0xA6, 0xD0, 0x04, 0x7E, 0x05,
)


@dataclass
class MissionData:
    type: int = 0
    subtype: int = 0
    dungeon_id: int = 1
    floor: int = 1
    client_id: int = 1
    target_id: int = 1
    item_wanted: int = 0
    reward_type: int = 1
    item_reward: int = 0
    restriction_type: int = 0
    restriction: int = 0


@dataclass
class RescueMailData:
    kind: str  # "SOS", "A-OK", "THANK-YOU"
    dungeon_id: int
    floor: int
    team_name: str
    client_species: int = 0  # Optional display metadata; not stored in 54-char code
    rescue_id: int = 0       # 64-bit mail_id in authentic EoS Friend Rescue
    revives_left: int = 3
    dungeon_seed: int = 0    # 24-bit PRNG preseed (SOS only)
    rescuer_id: int = 0      # 64-bit rescuer identifier
    reward_item: int = 0     # 11-bit item ID (A-OK / Thank-You only)
    reward_param: int = 0    # 11-bit item quantity/param (A-OK / Thank-You only)
    version_flags: int = 2   # Bit 1 = Explorers of Sky flag


def mail_id_to_hex(mail_id: int) -> str:
    """Format a 64-bit mail/rescuer ID as 16-char lowercase hex."""
    return f"{mail_id & 0xFFFFFFFFFFFFFFFF:016x}"


def format_rescue_password(password: str, group_len: int = 6, groups_per_line: int = 3) -> str:
    """Format a 54-character Rescue password into groups of 6 across 3 lines."""
    clean = normalize_and_validate_password(password, 54, "Rescue password")
    groups = [clean[i : i + group_len] for i in range(0, len(clean), group_len)]
    lines = [
        " ".join(groups[i : i + groups_per_line])
        for i in range(0, len(groups), groups_per_line)
    ]
    return "\n".join(lines)


class BitWriter:
    def __init__(self) -> None:
        self.bits: list[int] = []

    def write_bits(self, value: int, num_bits: int) -> None:
        for i in range(num_bits - 1, -1, -1):
            self.bits.append((value >> i) & 1)

    def to_bytes(self) -> bytes:
        out = bytearray()
        for i in range(0, len(self.bits), 8):
            chunk = self.bits[i : i + 8]
            val = 0
            for b in chunk:
                val = (val << 1) | b
            val <<= (8 - len(chunk))
            out.append(val)
        return bytes(out)

    def to_5bit_symbols(self) -> list[int]:
        symbols: list[int] = []
        for i in range(0, len(self.bits), 5):
            chunk = self.bits[i : i + 5]
            val = 0
            for b in chunk:
                val = (val << 1) | b
            val <<= (5 - len(chunk))
            symbols.append(val)
        return symbols


class BitReader:
    def __init__(self, data: bytes | list[int]) -> None:
        if isinstance(data, (bytes, bytearray)):
            self.bits: list[int] = []
            for b in data:
                for i in range(7, -1, -1):
                    self.bits.append((b >> i) & 1)
        else:
            self.bits = list(data)
        self.pos = 0

    def read_bits(self, num_bits: int) -> int:
        if self.pos + num_bits > len(self.bits):
            raise ValueError("Unexpected end of bitstream")
        val = 0
        for _ in range(num_bits):
            val = (val << 1) | self.bits[self.pos]
            self.pos += 1
        return val


def compute_checksum(symbols: list[int]) -> int:
    """10-bit Fletcher-style modular checksum (2 x 5-bit accumulator)."""
    c1 = 0
    c2 = 0
    for s in symbols:
        c1 = (c1 + s) & 0x1F
        c2 = (c2 + c1) & 0x1F
    return (c1 << 5) | c2


# ─────────────────────────────────────────────────────────────────────────────
# Wonder Mail S (34-Character Codes)
# ─────────────────────────────────────────────────────────────────────────────
def encode_wondermail_s(mission: MissionData) -> str:
    bw = BitWriter()
    bw.write_bits(mission.type & 0xF, 4)
    bw.write_bits(mission.subtype & 0xF, 4)
    bw.write_bits(mission.dungeon_id & 0x7F, 7)
    bw.write_bits(mission.floor & 0x7F, 7)
    bw.write_bits(mission.client_id & 0x7FF, 11)
    bw.write_bits(mission.target_id & 0x7FF, 11)
    bw.write_bits(mission.item_wanted & 0x7FF, 11)
    bw.write_bits(mission.reward_type & 0xF, 4)
    bw.write_bits(mission.item_reward & 0x7FF, 11)
    bw.write_bits(mission.restriction_type & 0xF, 4)
    bw.write_bits(mission.restriction & 0x7FF, 11)

    # Pad payload to exactly 136 bits (17 bytes)
    while len(bw.bits) < 136:
        bw.bits.append(0)

    # 136-bit payload -> 17 bytes for 32-bit CRC (CRC32)
    payload_bytes = bw.to_bytes()[:17]
    crc = binascii.crc32(payload_bytes) & 0xFFFFFFFF

    # Append 32-bit CRC
    bw.write_bits(crc, 32)
    # Append 2 padding bits to reach 170 bits (34 * 5-bit symbols)
    bw.write_bits(0, 2)

    raw_symbols = bw.to_5bit_symbols()
    assert len(raw_symbols) == 34

    # Apply official 34-position bit swap
    scrambled = [0] * 34
    for i, target_pos in enumerate(BITS_SWAP):
        scrambled[target_pos] = raw_symbols[i]

    return "".join(WONDER_MAIL_CHARSET[s] for s in scrambled)


def decode_wondermail_s(password: str) -> MissionData:
    clean = normalize_and_validate_password(password, 34, "Wonder Mail S password")

    scrambled = [CHAR_TO_VAL[c] for c in clean]
    # Unscramble
    unscrambled = [0] * 34
    for i, target_pos in enumerate(BITS_SWAP):
        unscrambled[i] = scrambled[target_pos]

    # Convert 34 symbols to 170 bits
    bits: list[int] = []
    for s in unscrambled:
        for i in range(4, -1, -1):
            bits.append((s >> i) & 1)

    # Extract 136-bit payload (17 bytes)
    payload_bytes = bytearray()
    for i in range(0, 136, 8):
        byte_val = 0
        for b in bits[i : i + 8]:
            byte_val = (byte_val << 1) | b
        payload_bytes.append(byte_val)

    # Extract 32-bit CRC32 (bits 136..168)
    expected_crc = 0
    for b in bits[136:168]:
        expected_crc = (expected_crc << 1) | b

    actual_crc = binascii.crc32(bytes(payload_bytes)) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        raise ValueError("Invalid Wonder Mail S checksum (CRC32 mismatch)")

    # Unpack mission fields from the 136-bit payload
    br = BitReader(bits[:136])
    m = MissionData()
    m.type = br.read_bits(4)
    m.subtype = br.read_bits(4)
    m.dungeon_id = br.read_bits(7)
    m.floor = br.read_bits(7)
    m.client_id = br.read_bits(11)
    m.target_id = br.read_bits(11)
    m.item_wanted = br.read_bits(11)
    m.reward_type = br.read_bits(4)
    m.item_reward = br.read_bits(11)
    m.restriction_type = br.read_bits(4)
    m.restriction = br.read_bits(11)
    return m


# ─────────────────────────────────────────────────────────────────────────────
# Friend Rescue SOS / A-OK / Thank-You Mail (Authentic EoS 54-Character Codes)
# ─────────────────────────────────────────────────────────────────────────────
RESCUE_KIND_CODES = {"SOS": 1, "A-OK": 4, "THANK-YOU": 5}
CODE_TO_RESCUE_KIND = {v: k for k, v in RESCUE_KIND_CODES.items()}


def _write_lsb_bits(buf: bytearray, bit_pos: int, value: int, num_bits: int) -> int:
    """Write `num_bits` LSB-first into `buf` starting at `bit_pos` (EoS BitStreamWrite)."""
    for b in range(num_bits):
        if (value >> b) & 1:
            byte_idx = bit_pos >> 3
            bit_idx = bit_pos & 7
            buf[byte_idx] |= (1 << bit_idx)
        bit_pos += 1
    return bit_pos


def _read_lsb_bits(buf: bytes | bytearray, bit_pos: int, num_bits: int) -> Tuple[int, int]:
    """Read `num_bits` LSB-first from `buf` starting at `bit_pos` (EoS BitStreamRead)."""
    val = 0
    for b in range(num_bits):
        byte_idx = bit_pos >> 3
        bit_idx = bit_pos & 7
        if (buf[byte_idx] >> bit_idx) & 1:
            val |= (1 << b)
        bit_pos += 1
    return val, bit_pos


def _compute_rescue_checksum(plain: bytes | bytearray) -> int:
    """8-bit modular checksum matching ARM9 0x0204DC34 / 0x0204DCF4."""
    acc = 0
    for idx, b in enumerate(plain[:32]):
        acc = (acc + b + (idx + 1)) & 0xFF
    return acc


def _crypt_rescue_payload(payload: bytearray, key: int, *, decrypt: bool) -> None:
    """Apply or invert WONDER_MAIL_ENCRYPTION_TABLE stream matching ARM9 0x0204E02C / 0x0204E0A0."""
    key_u8 = key & 0xFF
    period = ((key_u8 & 0xF) + (key_u8 >> 4) + 8) & 0xFF
    step = 1 if (key_u8 & 1) else -1
    for i in range(32):
        tbl_idx = (key_u8 + (i % period) * step) & 0xFF
        tbl_val = WONDER_MAIL_ENCRYPTION_TABLE[tbl_idx]
        if decrypt:
            payload[i] = (payload[i] - tbl_val) & 0xFF
        else:
            payload[i] = (payload[i] + tbl_val) & 0xFF


def encode_rescue_mail(data: RescueMailData) -> str:
    kind_upper = data.kind.upper()
    if kind_upper not in RESCUE_KIND_CODES:
        raise ValueError(f"Invalid Rescue Mail kind: {data.kind!r}")
    if not (0 <= data.dungeon_id <= 0x7F):
        raise ValueError(f"dungeon_id out of range [0..127]: {data.dungeon_id}")
    if not (0 <= data.floor <= 0x7F):
        raise ValueError(f"floor out of range [0..127]: {data.floor}")
    if not (0 <= data.dungeon_seed <= 0xFFFFFF):
        raise ValueError(f"dungeon_seed out of range [0..0xFFFFFF]: {data.dungeon_seed}")
    if not (0 <= data.rescue_id <= 0xFFFFFFFFFFFFFFFF):
        raise ValueError(f"rescue_id out of 64-bit range: {data.rescue_id}")
    if not (0 <= data.revives_left <= 0xF):
        raise ValueError(f"revives_left out of range [0..15]: {data.revives_left}")
    if not (0 <= data.rescuer_id <= 0xFFFFFFFFFFFFFFFF):
        raise ValueError(f"rescuer_id out of 64-bit range: {data.rescuer_id}")
    if not (0 <= data.reward_item <= 0x7FF):
        raise ValueError(f"reward_item out of range [0..2047]: {data.reward_item}")
    if not (0 <= data.reward_param <= 0x7FF):
        raise ValueError(f"reward_param out of range [0..2047]: {data.reward_param}")

    kind_code = RESCUE_KIND_CODES[kind_upper]
    plain = bytearray(32)
    pos = 0
    pos = _write_lsb_bits(plain, pos, kind_code, 4)
    pos = _write_lsb_bits(plain, pos, data.dungeon_id, 7)
    pos = _write_lsb_bits(plain, pos, data.floor, 7)
    if kind_code == 1:
        pos = _write_lsb_bits(plain, pos, data.dungeon_seed, 24)
    pos = _write_lsb_bits(plain, pos, data.rescue_id, 64)
    pos = _write_lsb_bits(plain, pos, data.revives_left, 4)

    raw_name = data.team_name.encode("latin-1", errors="replace")[:10]
    padded_name = raw_name + b"\x00" * (10 - len(raw_name))
    for b in padded_name:
        pos = _write_lsb_bits(plain, pos, b, 8)

    if kind_code != 1:
        pos = _write_lsb_bits(plain, pos, data.reward_param & 0x3FF, 10)
        pos = _write_lsb_bits(plain, pos, data.reward_item & 0x3FF, 10)

    pos = _write_lsb_bits(plain, pos, data.rescuer_id, 64)
    pos = _write_lsb_bits(plain, pos, data.version_flags & 1, 1)
    # Match ARM9 StructToSosMailPassword (0x0205C60C): always set Sky bit 1 on encode
    pos = _write_lsb_bits(plain, pos, 1, 1)
    if kind_code != 1:
        pos = _write_lsb_bits(plain, pos, (data.reward_param >> 10) & 1, 1)
        pos = _write_lsb_bits(plain, pos, (data.reward_item >> 10) & 1, 1)

    checksum = _compute_rescue_checksum(plain)
    _crypt_rescue_payload(plain, checksum, decrypt=False)

    # 34-byte buffer: [checksum, encrypted_payload[0..31], 0x00]
    buf = bytes([checksum]) + bytes(plain) + b"\x00"
    raw_chars = []
    for i in range(54):
        sym, _ = _read_lsb_bits(buf, i * 5, 5)
        raw_chars.append(WONDER_MAIL_CHARSET[sym])

    scrambled = [""] * 54
    for i, target_pos in enumerate(RESCUE_BITS_SWAP):
        scrambled[target_pos] = raw_chars[i]
    return "".join(scrambled)


def decode_rescue_mail(password: str) -> RescueMailData:
    clean = normalize_and_validate_password(password, 54, "Rescue password")

    unscrambled = [clean[target_pos] for target_pos in RESCUE_BITS_SWAP]
    buf = bytearray(34)
    for i, ch in enumerate(unscrambled):
        _write_lsb_bits(buf, i * 5, CHAR_TO_VAL[ch], 5)

    checksum = buf[0]
    plain = bytearray(buf[1:33])
    _crypt_rescue_payload(plain, checksum, decrypt=True)

    actual_checksum = _compute_rescue_checksum(plain)
    if actual_checksum != checksum:
        raise ValueError("Invalid Rescue Mail checksum")

    pos = 0
    kind_code, pos = _read_lsb_bits(plain, pos, 4)
    if kind_code not in CODE_TO_RESCUE_KIND:
        raise ValueError(f"Invalid Rescue Mail kind code: {kind_code}")
    kind_str = CODE_TO_RESCUE_KIND[kind_code]

    dungeon_id, pos = _read_lsb_bits(plain, pos, 7)
    floor, pos = _read_lsb_bits(plain, pos, 7)
    dungeon_seed = 0
    if kind_code == 1:
        dungeon_seed, pos = _read_lsb_bits(plain, pos, 24)
    rescue_id, pos = _read_lsb_bits(plain, pos, 64)
    revives_left, pos = _read_lsb_bits(plain, pos, 4)

    name_bytes = bytearray()
    for _ in range(10):
        b, pos = _read_lsb_bits(plain, pos, 8)
        name_bytes.append(b)
    nul_idx = name_bytes.find(0)
    if nul_idx != -1:
        name_bytes = name_bytes[:nul_idx]
    team_name = name_bytes.decode("latin-1", errors="replace")

    reward_param = 0
    reward_item = 0
    if kind_code != 1:
        reward_param, pos = _read_lsb_bits(plain, pos, 10)
        reward_item, pos = _read_lsb_bits(plain, pos, 10)

    rescuer_id, pos = _read_lsb_bits(plain, pos, 64)
    ver0, pos = _read_lsb_bits(plain, pos, 1)
    ver1, pos = _read_lsb_bits(plain, pos, 1)
    version_flags = (ver1 << 1) | ver0

    if kind_code != 1 and (version_flags & 2) != 0:
        param_hi, pos = _read_lsb_bits(plain, pos, 1)
        item_hi, pos = _read_lsb_bits(plain, pos, 1)
        reward_param |= (param_hi << 10)
        reward_item |= (item_hi << 10)

    return RescueMailData(
        kind=kind_str,
        dungeon_id=dungeon_id,
        floor=floor,
        team_name=team_name,
        client_species=0,
        rescue_id=rescue_id,
        revives_left=revives_left,
        dungeon_seed=dungeon_seed,
        rescuer_id=rescuer_id,
        reward_item=reward_item,
        reward_param=reward_param,
        version_flags=version_flags,
    )


def create_aok_from_sos(
    sos: RescueMailData,
    *,
    rescuer_team: Optional[str] = None,
    rescuer_id: int = 0xCAFEBABECAFED00D,
    reward_item: int = 0,
    reward_param: int = 0,
) -> RescueMailData:
    """Create a linked A-OK Mail response from an SOS Mail request."""
    if sos.kind.upper() != "SOS":
        raise ValueError(f"Expected SOS mail, got {sos.kind!r}")
    if sos.revives_left <= 0:
        raise ValueError("Cannot create A-OK mail: no revives left")
    return RescueMailData(
        kind="A-OK",
        dungeon_id=sos.dungeon_id,
        floor=sos.floor,
        team_name=(rescuer_team or sos.team_name)[:10],
        client_species=sos.client_species,
        rescue_id=sos.rescue_id,
        revives_left=sos.revives_left - 1,
        dungeon_seed=0,
        rescuer_id=rescuer_id,
        reward_item=reward_item,
        reward_param=reward_param,
        version_flags=sos.version_flags or 2,
    )


def create_thank_you_from_aok(
    aok: RescueMailData,
    *,
    team_name: Optional[str] = None,
    reward_item: Optional[int] = None,
    reward_param: Optional[int] = None,
) -> RescueMailData:
    """Create a linked Thank-You Mail receipt from an A-OK Mail completion."""
    if aok.kind.upper() != "A-OK":
        raise ValueError(f"Expected A-OK mail, got {aok.kind!r}")
    return RescueMailData(
        kind="THANK-YOU",
        dungeon_id=aok.dungeon_id,
        floor=aok.floor,
        team_name=(team_name or aok.team_name)[:10],
        client_species=aok.client_species,
        rescue_id=aok.rescue_id,
        revives_left=aok.revives_left,
        dungeon_seed=0,
        rescuer_id=aok.rescuer_id,
        reward_item=aok.reward_item if reward_item is None else reward_item,
        reward_param=aok.reward_param if reward_param is None else reward_param,
        version_flags=aok.version_flags or 2,
    )


def verify_rescue_linkage(earlier: RescueMailData, later: RescueMailData) -> bool:
    """Verify that two Rescue Mail records share identity across an SOS->A-OK or A-OK->THANK-YOU step."""
    transition = (earlier.kind.upper(), later.kind.upper())
    if transition not in {("SOS", "A-OK"), ("A-OK", "THANK-YOU")}:
        return False
    if (
        earlier.dungeon_id != later.dungeon_id
        or earlier.floor != later.floor
        or earlier.rescue_id != later.rescue_id
    ):
        return False
    if transition == ("A-OK", "THANK-YOU") and earlier.rescuer_id != later.rescuer_id:
        return False
    return True


def re_clean_password(raw_str: str) -> str:
    """Strips whitespace and non-charset formatting characters after uppercasing."""
    return "".join(c for c in raw_str.upper() if c in CHAR_TO_VAL)


def normalize_and_validate_password(raw_str: str, expected_len: int, label: str = "Password") -> str:
    """Strip whitespace, uppercase, and validate length and Explorers of Sky charset symbols."""
    cleaned = "".join(ch for ch in raw_str if not ch.isspace()).upper()
    for idx, ch in enumerate(cleaned):
        if ch not in CHAR_TO_VAL:
            raise ValueError(f"Invalid {label} character {ch!r} at position {idx}")
    if len(cleaned) != expected_len:
        raise ValueError(f"Invalid {label} length: expected {expected_len} chars, got {len(cleaned)}")
    return cleaned


def format_multiline(password: str, line_len: int = 17) -> str:
    """Formats password for in-game display (17 chars x 2 lines or 18 chars x 3 lines)."""
    return "\n".join(password[i : i + line_len] for i in range(0, len(password), line_len))


def main() -> None:
    parser = argparse.ArgumentParser(description="SkyRecompiled Wonder Mail S & Rescue Codec")
    sub = parser.add_subparsers(dest="cmd")

    p_wm = sub.add_parser("create-wm", help="Create a Wonder Mail S code")
    p_wm.add_argument("--dungeon", type=int, default=1, help="Dungeon ID")
    p_wm.add_argument("--floor", type=int, default=1, help="Floor number")
    p_wm.add_argument("--client", type=int, default=1, help="Client species ID")
    p_wm.add_argument("--target", type=int, default=1, help="Target species ID")
    p_wm.add_argument("--reward-item", type=int, default=100, help="Reward Item ID")

    p_sos = sub.add_parser("create-sos", help="Create a 54-char SOS Rescue Mail")
    p_sos.add_argument("--dungeon", type=int, default=24, help="Dungeon ID")
    p_sos.add_argument("--floor", type=int, default=15, help="Floor number")
    p_sos.add_argument("--team", type=str, default="Pokepals", help="Team name")
    p_sos.add_argument("--species", type=int, default=25, help="Fainted leader species (Pikachu=25)")

    p_dec = sub.add_parser("decode", help="Decode a Wonder Mail S or Rescue password")
    p_dec.add_argument("password", type=str, help="Password string")

    args = parser.parse_args()
    if not args.cmd:
        parser.print_help()
        sys.exit(1)

    if args.cmd == "create-wm":
        m = MissionData(
            dungeon_id=args.dungeon,
            floor=args.floor,
            client_id=args.client,
            target_id=args.target,
            item_reward=args.reward_item,
        )
        pwd = encode_wondermail_s(m)
        print("Wonder Mail S Code (34 chars):")
        print(format_multiline(pwd, 17))

    elif args.cmd == "create-sos":
        r = RescueMailData(
            kind="SOS",
            dungeon_id=args.dungeon,
            floor=args.floor,
            team_name=args.team,
            client_species=args.species,
            rescue_id=0x12345678,
        )
        pwd = encode_rescue_mail(r)
        print("SOS Rescue Password (54 chars):")
        print(format_multiline(pwd, 18))

    elif args.cmd == "decode":
        clean = "".join(ch for ch in args.password if not ch.isspace()).upper()
        if len(clean) == 34:
            m = decode_wondermail_s(args.password)
            print(f"Decoded Wonder Mail S: Dungeon={m.dungeon_id}, Floor={m.floor}, Client={m.client_id}, Target={m.target_id}, RewardItem={m.item_reward}")
        elif len(clean) == 54:
            r = decode_rescue_mail(args.password)
            print(f"Decoded {r.kind} Rescue: Team='{r.team_name}', Dungeon={r.dungeon_id}, Floor={r.floor}, Species={r.client_species}, ID={r.rescue_id:#x}")
        else:
            print(f"ERROR: Unknown password length ({len(clean)} characters). Expected 34 or 54.")


if __name__ == "__main__":
    main()
