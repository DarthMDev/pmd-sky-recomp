#!/usr/bin/env python3
"""
Unit tests for SkyRecompiled Wonder Mail S & Friend Rescue bitstream codec.
Verifies 34-character Wonder Mail S and 54-character SOS/A-OK passwords.
"""

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tools.wondermail import (
    MissionData,
    RescueMailData,
    encode_wondermail_s,
    decode_wondermail_s,
    encode_rescue_mail,
    decode_rescue_mail,
    create_aok_from_sos,
    create_thank_you_from_aok,
    verify_rescue_linkage,
    format_rescue_password,
    mail_id_to_hex,
    re_clean_password,
    WONDER_MAIL_CHARSET,
    RESCUE_BITS_SWAP,
)


class TestWonderMailS(unittest.TestCase):
    def test_roundtrip_basic_mission(self):
        mission = MissionData(
            type=1,
            subtype=2,
            dungeon_id=14,  # Apple Woods
            floor=9,
            client_id=25,   # Pikachu
            target_id=133,  # Eevee
            item_wanted=50,
            reward_type=1,
            item_reward=105, # Golden Apple
            restriction_type=0,
            restriction=0,
        )
        pwd = encode_wondermail_s(mission)
        self.assertEqual(len(pwd), 34)
        for char in pwd:
            self.assertIn(char, WONDER_MAIL_CHARSET)

        decoded = decode_wondermail_s(pwd)
        self.assertEqual(decoded.type, mission.type)
        self.assertEqual(decoded.subtype, mission.subtype)
        self.assertEqual(decoded.dungeon_id, mission.dungeon_id)
        self.assertEqual(decoded.floor, mission.floor)
        self.assertEqual(decoded.client_id, mission.client_id)
        self.assertEqual(decoded.target_id, mission.target_id)
        self.assertEqual(decoded.item_wanted, mission.item_wanted)
        self.assertEqual(decoded.item_reward, mission.item_reward)

    def test_roundtrip_edge_boundaries(self):
        # Maximum allowed bits in field limits
        mission = MissionData(
            type=0xF,
            subtype=0xF,
            dungeon_id=0x7F,
            floor=0x7F,
            client_id=0x7FF,
            target_id=0x7FF,
            item_wanted=0x7FF,
            reward_type=0xF,
            item_reward=0x7FF,
            restriction_type=0xF,
            restriction=0x7FF,
        )
        pwd = encode_wondermail_s(mission)
        decoded = decode_wondermail_s(pwd)
        self.assertEqual(decoded.dungeon_id, 0x7F)
        self.assertEqual(decoded.floor, 0x7F)
        self.assertEqual(decoded.client_id, 0x7FF)

    def test_checksum_corruption_detection(self):
        mission = MissionData(dungeon_id=5, floor=3, client_id=1, target_id=4)
        pwd = encode_wondermail_s(mission)
        
        # Tamper with first character
        corrupted_char = 'W' if pwd[0] != 'W' else '&'
        corrupted = corrupted_char + pwd[1:]
        with self.assertRaises(ValueError):
            decode_wondermail_s(corrupted)

    def test_whitespace_and_newline_tolerance(self):
        mission = MissionData(dungeon_id=20, floor=15, client_id=10, target_id=20)
        pwd = encode_wondermail_s(mission)
        formatted = f"{pwd[:17]}\n{pwd[17:]}\n   "
        decoded = decode_wondermail_s(formatted)
        self.assertEqual(decoded.dungeon_id, 20)
        self.assertEqual(decoded.floor, 15)


class TestFriendRescueMail(unittest.TestCase):
    def test_roundtrip_sos_mail(self):
        rescue = RescueMailData(
            kind="SOS",
            dungeon_id=24,   # Temporal Tower
            floor=23,
            team_name="Pokepals",
            rescue_id=0x0123456789ABCDEF,
            revives_left=3,
            dungeon_seed=0xABCDEF,
            rescuer_id=0,
        )
        pwd = encode_rescue_mail(rescue)
        self.assertEqual(len(pwd), 54)
        for char in pwd:
            self.assertIn(char, WONDER_MAIL_CHARSET)

        decoded = decode_rescue_mail(pwd)
        self.assertEqual(decoded.kind, "SOS")
        self.assertEqual(decoded.dungeon_id, 24)
        self.assertEqual(decoded.floor, 23)
        self.assertEqual(decoded.team_name, "Pokepals")
        self.assertEqual(decoded.rescue_id, 0x0123456789ABCDEF)
        self.assertEqual(decoded.revives_left, 3)
        self.assertEqual(decoded.dungeon_seed, 0xABCDEF)
        self.assertEqual(decoded.version_flags & 2, 2)
        self.assertEqual(mail_id_to_hex(decoded.rescue_id), "0123456789abcdef")

        formatted = format_rescue_password(pwd)
        self.assertEqual(len(formatted.splitlines()), 3)
        self.assertEqual(decode_rescue_mail(formatted).rescue_id, 0x0123456789ABCDEF)

    def test_roundtrip_aok_mail_with_sky_11bit_reward(self):
        aok = RescueMailData(
            kind="A-OK",
            dungeon_id=30,  # Zero Isle North
            floor=40,
            team_name="Rescuers",
            rescue_id=0xFEDCBA9876543210,
            revives_left=2,
            rescuer_id=0x1122334455667788,
            reward_item=0x4A5,   # Tests bit 10 (>1023) for Sky extension
            reward_param=0x401,  # Tests bit 10 (>1023)
        )
        pwd = encode_rescue_mail(aok)
        self.assertEqual(len(pwd), 54)
        decoded = decode_rescue_mail(pwd)
        self.assertEqual(decoded.kind, "A-OK")
        self.assertEqual(decoded.dungeon_id, 30)
        self.assertEqual(decoded.floor, 40)
        self.assertEqual(decoded.team_name, "Rescuers")
        self.assertEqual(decoded.rescue_id, 0xFEDCBA9876543210)
        self.assertEqual(decoded.rescuer_id, 0x1122334455667788)
        self.assertEqual(decoded.reward_item, 0x4A5)
        self.assertEqual(decoded.reward_param, 0x401)
        self.assertEqual(decoded.revives_left, 2)

    def test_invalid_lengths(self):
        with self.assertRaises(ValueError):
            decode_rescue_mail("SHORTPASSWORD")
        with self.assertRaises(ValueError):
            decode_wondermail_s("SHORTPASSWORD")

    def test_roundtrip_thank_you_and_full_rescue_cycle(self):
        sos = RescueMailData(
            kind="SOS",
            dungeon_id=42,
            floor=17,
            team_name="Explorers",
            rescue_id=0xA5A55A5A12345678,
            revives_left=3,
            dungeon_seed=0x5A5A5A,
        )
        sos_pwd = encode_rescue_mail(sos)
        decoded_sos = decode_rescue_mail(sos_pwd)

        aok = create_aok_from_sos(
            decoded_sos,
            rescuer_team="Saviors",
            rescuer_id=0x8877665544332211,
            reward_item=105,
            reward_param=1,
        )
        aok_pwd = encode_rescue_mail(aok)
        decoded_aok = decode_rescue_mail(aok_pwd)
        self.assertEqual(decoded_aok.kind, "A-OK")
        self.assertEqual(decoded_aok.revives_left, 2)
        self.assertEqual(decoded_aok.rescuer_id, 0x8877665544332211)
        self.assertEqual(decoded_aok.reward_item, 105)
        self.assertTrue(verify_rescue_linkage(decoded_sos, decoded_aok))

        ty = create_thank_you_from_aok(decoded_aok, team_name="Explorers", reward_item=119, reward_param=1)
        ty_pwd = encode_rescue_mail(ty)
        decoded_ty = decode_rescue_mail(ty_pwd)
        self.assertEqual(decoded_ty.kind, "THANK-YOU")
        self.assertEqual(decoded_ty.rescue_id, sos.rescue_id)
        self.assertEqual(decoded_ty.rescuer_id, 0x8877665544332211)
        self.assertEqual(decoded_ty.team_name, "Explorers")
        self.assertEqual(decoded_ty.reward_item, 119)
        self.assertTrue(verify_rescue_linkage(decoded_aok, decoded_ty))
        self.assertFalse(verify_rescue_linkage(decoded_sos, decoded_ty))

    def test_rescue_id_full_64bit_width(self):
        for rid in (0x0000000000000000, 0x0000000080000000, 0x8000000000000001, 0xFFFFFFFFFFFFFFFF):
            sos = RescueMailData(
                kind="SOS",
                dungeon_id=1,
                floor=2,
                team_name="WidthTest",
                rescue_id=rid,
                revives_left=3,
                dungeon_seed=0x13579B,
            )
            pwd = encode_rescue_mail(sos)
            decoded = decode_rescue_mail(pwd)
            self.assertEqual(decoded.rescue_id, rid)

    def test_checksum_tamper_detection_on_payload_positions(self):
        sos = RescueMailData(
            kind="SOS",
            dungeon_id=12,
            floor=8,
            team_name="TamperTst",
            rescue_id=0x1122334455667788,
            revives_left=5,
            dungeon_seed=0x334455,
        )
        pwd = encode_rescue_mail(sos)
        for raw_idx in range(53):
            pos = RESCUE_BITS_SWAP[raw_idx]
            alt = "W" if pwd[pos] != "W" else "&"
            corrupted = pwd[:pos] + alt + pwd[pos + 1 :]
            with self.assertRaisesRegex(ValueError, "Invalid Rescue Mail checksum"):
                decode_rescue_mail(corrupted)

    def test_lowercase_and_hyphen_handling(self):
        sos = RescueMailData(
            kind="SOS",
            dungeon_id=7,
            floor=5,
            team_name="Hyphens",
            rescue_id=0x1234567890ABCDEF,
            revives_left=3,
            dungeon_seed=0x010203,
        )
        pwd = encode_rescue_mail(sos)
        self.assertEqual(re_clean_password(pwd.lower()), pwd)
        decoded = decode_rescue_mail(pwd.lower())
        self.assertEqual(decoded.rescue_id, 0x1234567890ABCDEF)

        found_hyphen = False
        for rid in range(0x100, 0x300):
            cand = encode_rescue_mail(
                RescueMailData("SOS", 7, 5, "Hyphens", rescue_id=rid, revives_left=3)
            )
            if "-" in cand:
                found_hyphen = True
                self.assertEqual(decode_rescue_mail(cand.lower()).rescue_id, rid)
                break
        self.assertTrue(found_hyphen)

    def test_rejects_invalid_characters(self):
        mission_pwd = encode_wondermail_s(MissionData(dungeon_id=1, floor=1))
        for bad_ch in ("O", "I", "!"):
            bad_pwd = bad_ch + mission_pwd[1:]
            with self.assertRaisesRegex(ValueError, "Invalid Wonder Mail S password character"):
                decode_wondermail_s(bad_pwd)

        sos_pwd = encode_rescue_mail(
            RescueMailData("SOS", 1, 1, "Team", rescue_id=0x11223344, revives_left=3)
        )
        for bad_ch in ("O", "I", "!"):
            bad_pwd = sos_pwd[:5] + bad_ch + sos_pwd[6:]
            with self.assertRaisesRegex(ValueError, "Invalid Rescue password character"):
                decode_rescue_mail(bad_pwd)

    def test_rejects_invalid_rescue_kind_and_field_bounds(self):
        with self.assertRaisesRegex(ValueError, "Invalid Rescue Mail kind"):
            encode_rescue_mail(RescueMailData("INVALID", 1, 1, "Team", rescue_id=1, revives_left=3))
        with self.assertRaisesRegex(ValueError, "dungeon_id out of range"):
            encode_rescue_mail(RescueMailData("SOS", 200, 1, "Team", rescue_id=1, revives_left=3))
        with self.assertRaisesRegex(ValueError, "rescue_id out of 64-bit range"):
            encode_rescue_mail(RescueMailData("SOS", 1, 1, "Team", rescue_id=1 << 64, revives_left=3))
        with self.assertRaisesRegex(ValueError, "revives_left out of range"):
            encode_rescue_mail(RescueMailData("SOS", 1, 1, "Team", rescue_id=1, revives_left=16))


if __name__ == "__main__":
    unittest.main()
