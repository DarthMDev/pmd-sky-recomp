#!/usr/bin/env python3
"""Unit test runner for C++20 NitroFS runtime mod loader (zero-ROM)."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestNitroFSRuntime(unittest.TestCase):
    """Compiles and runs the C++20 NitroFS mod loader verification suite."""

    def test_nitrofs_cpp20_runtime_suite(self) -> None:
        build_dir = REPO_ROOT / "build"
        build_dir.mkdir(parents=True, exist_ok=True)

        cxx_compiler = os.environ.get("CXX") or (
            "g++" if os.name == "nt" and shutil.which("g++") else "clang++"
        )
        exe_suffix = ".exe" if os.name == "nt" else ""
        bin_path = build_dir / f"test_nitrofs_runtime{exe_suffix}"
        static_flags = (
            ["-static"]
            if os.name == "nt" and Path(cxx_compiler).stem.startswith("g++")
            else []
        )

        compile_cmd = [
            cxx_compiler,
            "-std=c++20",
            "-UNDEBUG",
            *static_flags,
            f"-I{REPO_ROOT / 'runtime'}",
            str(REPO_ROOT / "tests" / "nitrofs_runtime_test.cpp"),
            str(REPO_ROOT / "runtime" / "nitrofs" / "nitrofs_mod_loader.cpp"),
            "-o",
            str(bin_path),
        ]
        compile_res = subprocess.run(compile_cmd, capture_output=True, text=True)
        self.assertEqual(
            compile_res.returncode,
            0,
            f"NitroFS C++20 test compilation failed:\n{compile_res.stderr}",
        )

        run_res = subprocess.run([str(bin_path)], capture_output=True, text=True)
        self.assertEqual(
            run_res.returncode,
            0,
            f"NitroFS C++20 test execution failed:\nSTDOUT:\n{run_res.stdout}\nSTDERR:\n{run_res.stderr}",
        )
        self.assertIn("ALL NITROFS RUNTIME TESTS PASSED", run_res.stdout)


if __name__ == "__main__":
    unittest.main()
