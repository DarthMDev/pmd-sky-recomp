#!/usr/bin/env python3
"""Unit test runner for C++20 Online Rescue runtime + Python/TS/C++ 3-way codec parity."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
WORKER_SCRIPT = REPO_ROOT / "services" / "rescue-worker" / "src" / "index.ts"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import wondermail  # noqa: E402


class TestRescueRuntime(unittest.TestCase):
    """Compiles and runs the C++20 rescue runtime tests and verifies 3-way password parity."""

    @classmethod
    def setUpClass(cls) -> None:
        build_dir = REPO_ROOT / "build"
        build_dir.mkdir(parents=True, exist_ok=True)

        cxx_compiler = os.environ.get("CXX") or (
            "g++" if os.name == "nt" and shutil.which("g++") else "clang++"
        )
        exe_suffix = ".exe" if os.name == "nt" else ""
        cls.bin_path = build_dir / f"test_rescue_runtime{exe_suffix}"

        rescue_dir = REPO_ROOT / "runtime" / "rescue"
        srcs = [
            str(REPO_ROOT / "tests" / "rescue_runtime_test.cpp"),
            str(rescue_dir / "rescue_mail_codec.cpp"),
            str(rescue_dir / "guest_rescue_bridge.cpp"),
            str(rescue_dir / "rescue_http_client.cpp"),
            str(rescue_dir / "online_rescue_service.cpp"),
        ]
        platform_flags: list[str] = []
        if sys.platform == "darwin":
            srcs.append(str(rescue_dir / "rescue_http_client_apple.mm"))
            platform_flags.extend(["-fobjc-arc", "-framework", "Foundation", "-pthread"])
        elif os.name == "nt":
            if Path(cxx_compiler).stem.startswith("g++"):
                platform_flags.append("-static")
            platform_flags.extend(["-lwinhttp", "-pthread"])
        else:
            platform_flags.append("-pthread")

        compile_cmd = [
            cxx_compiler,
            "-std=c++20",
            "-UNDEBUG",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-I{REPO_ROOT / 'include'}",
            f"-I{REPO_ROOT / 'runtime'}",
            *srcs,
            *platform_flags,
            "-o",
            str(cls.bin_path),
        ]
        compile_res = subprocess.run(compile_cmd, capture_output=True, text=True)
        if compile_res.returncode != 0:
            raise AssertionError(
                f"Rescue C++20 test compilation failed:\nCMD: {' '.join(compile_cmd)}\n"
                f"STDERR:\n{compile_res.stderr}"
            )

    def test_cpp20_rescue_runtime_suite(self) -> None:
        run_res = subprocess.run([str(self.bin_path)], capture_output=True, text=True)
        self.assertEqual(
            run_res.returncode,
            0,
            f"Rescue C++20 runtime tests failed:\nSTDOUT:\n{run_res.stdout}\nSTDERR:\n{run_res.stderr}",
        )
        self.assertIn("ALL RESCUE RUNTIME TESTS PASSED", run_res.stdout)

    def test_three_way_password_parity_python_ts_cpp(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js not available for TS parity verification")

        vectors = [
            {
                "mail_type": 1,
                "dungeon_id": 20,
                "floor": 12,
                "dungeon_seed": 0xABCDEF,
                "mail_id": 0x1122334455667788,
                "rescuer_id": 0,
                "revives_left": 4,
                "team_name": "Sunflora",
                "reward_item": 0,
                "reward_param": 0,
            },
            {
                "mail_type": 4,
                "dungeon_id": 20,
                "floor": 12,
                "dungeon_seed": 0xABCDEF,
                "mail_id": 0x1122334455667788,
                "rescuer_id": 0xCAFEBABE12345678,
                "revives_left": 3,
                "team_name": "Grovyle",
                "reward_item": 0,
                "reward_param": 0,
            },
            {
                "mail_type": 5,
                "dungeon_id": 50,
                "floor": 99,
                "dungeon_seed": 0,
                "mail_id": 0xFEDCBA0987654321,
                "rescuer_id": 0xCAFEBABE12345678,
                "revives_left": 2,
                "team_name": "Pokepals",
                "reward_item": 115,
                "reward_param": 3,
            },
        ]

        kind_names = {1: "SOS", 4: "A-OK", 5: "THANK-YOU"}

        # Run TS type-stripped module check once for all passwords encoded by Python & C++
        encoded_pairs: list[tuple[dict, str]] = []
        for vec in vectors:
            py_mail = wondermail.RescueMailData(
                kind=kind_names[vec["mail_type"]],
                dungeon_id=vec["dungeon_id"],
                floor=vec["floor"],
                dungeon_seed=vec["dungeon_seed"] if vec["mail_type"] == 1 else 0,
                rescue_id=vec["mail_id"],
                rescuer_id=vec["rescuer_id"],
                revives_left=vec["revives_left"],
                team_name=vec["team_name"],
                reward_item=vec["reward_item"] if vec["mail_type"] != 1 else 0,
                reward_param=vec["reward_param"] if vec["mail_type"] != 1 else 0,
            )
            py_pwd = wondermail.encode_rescue_mail(py_mail)

            cpp_res = subprocess.run(
                [
                    str(self.bin_path),
                    "--encode-vector",
                    str(vec["mail_type"]),
                    str(vec["dungeon_id"]),
                    str(vec["floor"]),
                    f"{vec['dungeon_seed']:x}",
                    f"{vec['mail_id']:016x}",
                    f"{vec['rescuer_id']:016x}",
                    str(vec["revives_left"]),
                    vec["team_name"],
                    str(vec["reward_item"]),
                    str(vec["reward_param"]),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            cpp_pwd = cpp_res.stdout.strip()
            self.assertEqual(py_pwd, cpp_pwd, f"Python vs C++ mismatch for {vec}")

            dec_res = subprocess.run(
                [str(self.bin_path), "--decode-password", py_pwd],
                capture_output=True,
                text=True,
                check=True,
            )
            expected_dec = (
                f"{vec['mail_type']}|{vec['dungeon_id']}|{vec['floor']}|"
                f"{vec['dungeon_seed'] if vec['mail_type'] == 1 else 0}|{vec['mail_id']:016x}|{vec['rescuer_id']:016x}|"
                f"{vec['revives_left']}|{vec['team_name']}|"
                f"{vec['reward_item'] if vec['mail_type'] != 1 else 0}|{vec['reward_param'] if vec['mail_type'] != 1 else 0}"
            )
            self.assertEqual(dec_res.stdout.strip(), expected_dec)
            encoded_pairs.append((vec, py_pwd))

        # Verify TypeScript worker decodes all 3 passwords identically
        ts_driver = """
import { parseRescueMail } from __WORKER_URI__;
import fs from 'node:fs';
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const results = input.map((pwd) => {
  const d = parseRescueMail(pwd);
  return `${d.mailType}|${d.dungeonId}|${d.floor}|${d.dungeonSeed}|${d.mailIdHex}|${d.rescuerIdHex}|${d.revivesLeft}|${d.teamName}|${d.rewardItem}|${d.rewardParam}`;
});
console.log(JSON.stringify(results));
""".replace("__WORKER_URI__", repr(WORKER_SCRIPT.resolve().as_uri()))
        import json

        ver_res = subprocess.run([node, "--version"], capture_output=True, text=True)
        if ver_res.returncode != 0:
            self.skipTest("Node.js --version failed")
        parts = ver_res.stdout.strip().lstrip("v").split(".")
        try:
            major, minor = int(parts[0]), int(parts[1])
        except (ValueError, IndexError):
            self.skipTest(f"Unrecognized Node.js version: {ver_res.stdout!r}")
        if (major, minor) < (22, 6):
            self.skipTest(f"Node.js >= 22.6 required for TypeScript strip-types (got {ver_res.stdout.strip()})")
        ts_flags = ["--experimental-strip-types"] if (major, minor) < (23, 6) else []

        ts_res = subprocess.run(
            [node, *ts_flags, "--input-type=module", "-e", ts_driver],
            input=json.dumps([pwd for _, pwd in encoded_pairs]),
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            ts_res.returncode,
            0,
            f"TypeScript parity driver failed:\nSTDOUT:\n{ts_res.stdout}\nSTDERR:\n{ts_res.stderr}",
        )
        ts_outputs = json.loads(ts_res.stdout)
        self.assertEqual(len(ts_outputs), len(encoded_pairs))
        for (vec, _), ts_line in zip(encoded_pairs, ts_outputs):
            expected = (
                f"{vec['mail_type']}|{vec['dungeon_id']}|{vec['floor']}|"
                f"{vec['dungeon_seed'] if vec['mail_type'] == 1 else 0}|{vec['mail_id']:016x}|{vec['rescuer_id']:016x}|"
                f"{vec['revives_left']}|{vec['team_name']}|"
                f"{vec['reward_item'] if vec['mail_type'] != 1 else 0}|{vec['reward_param'] if vec['mail_type'] != 1 else 0}"
            )
            self.assertEqual(ts_line, expected)


if __name__ == "__main__":
    unittest.main()
