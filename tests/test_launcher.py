#!/usr/bin/env python3
"""Unit tests for scripts/launcher.py settings persistence, reset, and ROM verification."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import scripts.launcher as launcher


class TestLauncher(unittest.TestCase):
    def test_verify_sha1_missing_empty_and_progress(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            missing = base / "missing.nds"
            self.assertFalse(launcher.verify_sha1(str(missing)))

            empty = base / "empty.nds"
            empty.write_bytes(b"")
            self.assertFalse(launcher.verify_sha1(str(empty)))

            sample = base / "Pokémon Mystery Dungeon (Spaces & Unicode é).nds"
            payload = b"SKY_RECOMPILED_TEST_ROM" * 1024
            sample.write_bytes(payload)
            sample_sha1 = hashlib.sha1(payload).hexdigest()

            self.assertFalse(launcher.verify_sha1(str(sample)))
            seen_progress: list[tuple[float, str]] = []
            with mock.patch.object(launcher, "VALID_ROM_SHA1S", {sample_sha1}):
                self.assertTrue(
                    launcher.verify_sha1(
                        str(sample),
                        progress_cb=lambda pct, msg: seen_progress.append((pct, msg)),
                    )
                )
            self.assertTrue(seen_progress)
            self.assertAlmostEqual(seen_progress[-1][0], 60.0)
            self.assertIn("100%", seen_progress[-1][1])

    def test_save_settings_preserves_unrelated_keys_and_unicode_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            settings_file = Path(td) / "nested" / "settings.toml"
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text(
                '# Existing\nrescue_endpoint = "https://example.invalid"\nui_theme = "dark"\n',
                encoding="utf-8",
            )

            rom_path = "/Users/Player One/ROMs/Pokémon Explorers of Sky (USA).nds"
            launcher.save_settings(settings_file, {"rom_path": rom_path})

            loaded = launcher.load_settings(settings_file)
            self.assertEqual(loaded["rom_path"], rom_path)
            self.assertEqual(loaded["rescue_endpoint"], "https://example.invalid")
            self.assertEqual(loaded["ui_theme"], "dark")
            self.assertEqual(list(settings_file.parent.iterdir()), [settings_file])

    def test_clear_saved_rom_path_preserves_other_settings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            settings_file = Path(td) / "settings.toml"
            launcher.save_settings(
                settings_file,
                {"rom_path": "/tmp/sky.nds", "custom_flag": "enabled"},
                merge=False,
            )
            launcher.clear_saved_rom_path(settings_file)
            loaded = launcher.load_settings(settings_file)
            self.assertNotIn("rom_path", loaded)
            self.assertEqual(loaded["custom_flag"], "enabled")
            self.assertEqual(list(settings_file.parent.iterdir()), [settings_file])

            # Clearing again when rom_path is absent is a clean no-op
            launcher.clear_saved_rom_path(settings_file)
            self.assertEqual(launcher.load_settings(settings_file), {"custom_flag": "enabled"})

    def test_resolve_active_mods_manifest_and_runner_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            user_dir = Path(td)
            manifest = user_dir / "active_mods.json"

            # Missing manifest -> None
            self.assertIsNone(launcher.resolve_active_mods_manifest(user_dir))

            # Empty enabled_mods -> None
            manifest.write_text(json.dumps({"version": 1, "enabled_mods": []}), encoding="utf-8")
            self.assertIsNone(launcher.resolve_active_mods_manifest(user_dir))

            # Non-empty enabled_mods -> resolved
            manifest.write_text(
                json.dumps({"version": 1, "enabled_mods": [{"id": "hd_font", "priority": 10, "folder": "/tmp/hd_font"}]}),
                encoding="utf-8",
            )
            self.assertEqual(launcher.resolve_active_mods_manifest(user_dir), manifest)

            # --no-mods suppresses auto-discovery and explicit override
            self.assertIsNone(
                launcher.resolve_active_mods_manifest(user_dir, cli_manifest="/tmp/custom.json", no_mods=True)
            )

            # Explicit override wins when --no-mods is false
            self.assertEqual(
                launcher.resolve_active_mods_manifest(user_dir, cli_manifest="/tmp/custom.json"),
                Path("/tmp/custom.json"),
            )

            # Invalid JSON -> ignored cleanly (None)
            manifest.write_text("{bad json", encoding="utf-8")
            self.assertIsNone(launcher.resolve_active_mods_manifest(user_dir))

            base_cmd = launcher.build_runner_command(
                Path("/bin/nds_runner"),
                Path("/cfg/game.toml"),
                user_dir / "console",
                "/roms/sky.nds",
                user_dir / "saves" / "pmdsky.sav",
                user_dir / "savestates",
                user_dir / "sky_settings.toml",
            )
            self.assertNotIn("--mods-manifest", base_cmd)

            modded_cmd = launcher.build_runner_command(
                Path("/bin/nds_runner"),
                Path("/cfg/game.toml"),
                user_dir / "console",
                "/roms/sky.nds",
                user_dir / "saves" / "pmdsky.sav",
                user_dir / "savestates",
                user_dir / "sky_settings.toml",
                mods_manifest=manifest,
            )
            self.assertEqual(modded_cmd[-2:], ["--mods-manifest", str(manifest)])

            custom_cmd = launcher.build_runner_command(
                Path("/bin/custom_runner"),
                Path("/cfg/game.toml"),
                user_dir / "console",
                "/roms/hack.nds",
                user_dir / "saves" / "profiles" / "custom_us_0123456789ab" / "pmdsky.sav",
                user_dir / "savestates" / "profiles" / "custom_us_0123456789ab",
                user_dir / "sky_settings.toml",
                mods_manifest=manifest,
                disable_sky_hooks=True,
            )
            self.assertEqual(custom_cmd[-3:], ["--mods-manifest", str(manifest), "--disable-sky-hooks"])

            rescue_cmd = launcher.build_runner_command(
                Path("/bin/nds_runner"),
                Path("/cfg/game.toml"),
                user_dir / "console",
                "/roms/sky.nds",
                user_dir / "saves" / "pmdsky.sav",
                user_dir / "savestates",
                user_dir / "sky_settings.toml",
                rescue_endpoint="https://rescue.example",
                rescue_offline=True,
            )
            self.assertEqual(
                rescue_cmd[-3:],
                ["--rescue-endpoint", "https://rescue.example", "--rescue-offline"],
            )

    def test_load_custom_profile_validation_and_mismatch_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rom_path = root / "hack.nds"
            rom_bytes = b"CUSTOM_ASM_TEST" * 1024
            rom_path.write_bytes(rom_bytes)
            rom_sha1 = hashlib.sha1(rom_bytes).hexdigest()
            runner_path = root / "custom_nds_runner"
            runner_path.write_bytes(b"runner")

            profile_path = root / "profile.json"
            base_doc = {
                "schema_version": 1,
                "profile_id": f"custom_us_{rom_sha1[:12]}",
                "region": "NA",
                "is_custom_rom": True,
                "rom_path": str(rom_path),
                "rom_sha1": rom_sha1,
                "executable_sha256": "a" * 64,
                "build_fingerprint": "b" * 64,
                "hooks_mode": "disabled",
                "runner_path": str(runner_path),
            }
            profile_path.write_text(json.dumps(base_doc), encoding="utf-8")
            loaded = launcher.load_custom_profile(profile_path)
            self.assertEqual(loaded["profile_id"], base_doc["profile_id"])
            self.assertEqual(launcher.compute_file_sha1(str(rom_path)), rom_sha1)

            # Reject tampered hooks_mode != "disabled"
            bad_hooks = {**base_doc, "hooks_mode": "full"}
            bad_hooks_path = root / "bad_hooks.json"
            bad_hooks_path.write_text(json.dumps(bad_hooks), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "hooks_mode"):
                launcher.load_custom_profile(bad_hooks_path)

            # Reject traversal profile_id
            bad_id = {**base_doc, "profile_id": "../escape"}
            bad_id_path = root / "bad_id.json"
            bad_id_path.write_text(json.dumps(bad_id), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "profile_id"):
                launcher.load_custom_profile(bad_id_path)

            # Mutating ROM byte causes launcher.main() --custom-profile to fail closed without launching runner
            mutated_rom = bytearray(rom_bytes)
            mutated_rom[0] ^= 0xFF
            rom_path.write_bytes(mutated_rom)
            fake_cfg = root / "game.toml"
            fake_cfg.write_text("[system]\n", encoding="utf-8")
            with mock.patch.object(launcher, "find_config_file", return_value=fake_cfg), \
                 mock.patch.object(launcher, "get_user_data_dir", return_value=root / "user_data"), \
                 mock.patch.object(launcher.subprocess, "Popen") as mock_popen, \
                 mock.patch.object(sys, "argv", ["launcher.py", "--custom-profile", str(profile_path)]):
                with self.assertRaises(SystemExit) as ctx:
                    launcher.main()
                self.assertNotEqual(ctx.exception.code, 0)
                mock_popen.assert_not_called()

    def test_csharp_launcher_suite(self) -> None:
        dotnet = shutil.which("dotnet") or (
            "/usr/local/share/dotnet/dotnet" if Path("/usr/local/share/dotnet/dotnet").is_file() else None
        )
        if not dotnet:
            self.skipTest("dotnet SDK not installed")
        sdk_check = subprocess.run([dotnet, "--list-sdks"], capture_output=True, text=True, check=False)
        if sdk_check.returncode != 0 or not sdk_check.stdout.strip():
            self.skipTest("dotnet SDK not installed")

        csproj = REPO_ROOT / "tests" / "SkyRecompiled.Launcher.Tests" / "SkyRecompiled.Launcher.Tests.csproj"
        run_res = subprocess.run(
            [dotnet, "run", "--project", str(csproj)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            run_res.returncode,
            0,
            msg=f"C# launcher tests failed:\nSTDOUT:\n{run_res.stdout}\nSTDERR:\n{run_res.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
