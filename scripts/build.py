#!/usr/bin/env python3
"""
SkyRecompiled -- Top-Level Build Orchestrator
===========================================
Automates the full build pipeline for Pokémon Mystery Dungeon: Explorers of Sky
Static Recompilation:
  1. Verifies prerequisites and initializes third_party dependencies if needed.
  2. Compiles the static recompiler (nds_recompile).
  3. Generates clean-room FreeBIOS C dispatch banks.
  4. Extracts and recompiles all 34 game modules (prepare_rom.py).
  5. Configures and builds the native runner (nds_runner).
  6. Optionally packages SkyRecompiled.app on macOS.

Usage:
  python3 scripts/build.py [--rom <path>] [--package] [--clean] [--jobs N]
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_DIR = REPO_ROOT / "build"
CMAKE_BUILD_DIR = BUILD_DIR / "cmake"
RECOMPILER_BUILD_DIR = BUILD_DIR / "recompiler"
RUNNER_BUILD_DIR = BUILD_DIR / "runner"
GENERATED_BIOS_DIR = BUILD_DIR / "generated_bios"
GENERATED_BANKS_DIR = BUILD_DIR / "generated_sky_us"
DEFAULT_ROM_PATH = REPO_ROOT / "roms" / "pmdsky.us.nds"
SDL3_WINDOWS_DLL = Path("x86_64-w64-mingw32/bin/SDL3.dll")
CLEAN_USA_SHA1 = "5fa96ca8d8dd6405d6cd2bad73ed68bc73a9d152"
CLEAN_EU_SHA1 = "c838a5adf1ed32d2da8454976e5b1a1aa189c139"
PROFILE_SCHEMA_VERSION = 1
TRANSLATOR_VERSION = "sky-asm-translator-v1"

# Ensure Homebrew and standard tool paths are accessible
for extra_path in ["/opt/homebrew/bin", "/usr/local/bin"]:
    if Path(extra_path).exists() and extra_path not in os.environ.get("PATH", ""):
        os.environ["PATH"] = f"{extra_path}{os.pathsep}{os.environ.get('PATH', '')}"


def log(msg: str) -> None:
    """Format and print an informational build status message."""
    print(f"\033[1;36m[SkyRecompiled:build]\033[0m {msg}", flush=True)


def log_err(msg: str) -> None:
    """Format and print an error message to standard error."""
    print(f"\033[1;31m[SkyRecompiled:build ERROR]\033[0m {msg}", file=sys.stderr, flush=True)


def run_cmd(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    """Execute a subprocess command, exiting immediately on failure."""
    display_cmd = " ".join(cmd)
    log(f"Running: {display_cmd}")
    res = subprocess.run(cmd, cwd=cwd or REPO_ROOT, env=env)
    if res.returncode != 0:
        log_err(f"Command failed with exit code {res.returncode}: {display_cmd}")
        sys.exit(res.returncode)


def check_prerequisites() -> None:
    """Verify that required build tools are installed and available on PATH."""
    log("Checking prerequisites...")
    required_tools = ["cmake", "ninja"]
    if sys.platform == "win32":
        required_tools += ["gcc", "g++"]
    for tool in required_tools:
        if not shutil.which(tool):
            log_err(f"Missing required tool on PATH: '{tool}'. See CONTRIBUTING.md.")
            sys.exit(1)


def windows_compiler_args() -> list[str]:
    """Return CMake compiler and linker flags for MinGW-w64 on Windows."""
    if sys.platform != "win32":
        return []
    return [
        "-DCMAKE_C_COMPILER=gcc",
        "-DCMAKE_CXX_COMPILER=g++",
        # Bundle the compiler runtime in the executable; SDL3 is staged separately.
        "-DCMAKE_EXE_LINKER_FLAGS=-static -Wl,--stack,67108864",
    ]


def ensure_third_party() -> None:
    """Verify and update pinned dependencies before building."""
    bash = shutil.which("bash")
    if sys.platform == "win32":
        git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        if git_bash.is_file():
            bash = str(git_bash)
    if not bash:
        log_err("Bash is required to verify third-party dependencies. See README.md.")
        sys.exit(1)
    env = {**os.environ, "SKY_THIRD_PARTY_DIR": (REPO_ROOT / "third_party").as_posix()}
    run_cmd([bash, str(REPO_ROOT / "scripts" / "setup_third_party.sh")], env=env)


def build_recompiler(jobs: int, build_type: str) -> Path:
    """Build the offline nds_recompile static recompiler executable."""
    log(f"Building nds_recompile ({build_type})...")
    RECOMPILER_BUILD_DIR.mkdir(parents=True, exist_ok=True)
    exe_name = "nds_recompile.exe" if sys.platform == "win32" else "nds_recompile"
    recompiler_bin = RECOMPILER_BUILD_DIR / exe_name

    cmake_args = [
        "cmake",
        "-S", str(REPO_ROOT / "translator"),
        "-B", str(CMAKE_BUILD_DIR / "recompiler"),
        f"-DSKY_RECOMPILER_OUTPUT_DIR={RECOMPILER_BUILD_DIR}",
        "-G", "Ninja",
        f"-DCMAKE_BUILD_TYPE={build_type}",
        *windows_compiler_args(),
    ]
    run_cmd(cmake_args)
    run_cmd(["cmake", "--build", str(CMAKE_BUILD_DIR / "recompiler"), "--target", "nds_recompile", f"-j{jobs}"])

    if not recompiler_bin.exists():
        log_err(f"Expected recompiler binary not found at {recompiler_bin}")
        sys.exit(1)
    log(f"Static recompiler ready: {recompiler_bin}")
    return recompiler_bin


def generate_freebios(
    recompiler_bin: Path,
    ndsrecomp_root: Path = REPO_ROOT / "third_party" / "ndsrecomp",
    output_dir: Path = GENERATED_BIOS_DIR,
) -> None:
    """Generate FreeBIOS dispatch banks when their tool or inputs change."""
    output_dir.mkdir(parents=True, exist_ok=True)
    cpus = (9, 7)
    configs = [ndsrecomp_root / "bios" / f"freebios{cpu}.toml" for cpu in cpus]
    binaries = [
        ndsrecomp_root / "third_party" / "freebios" / f"drastic_bios_arm{cpu}.bin"
        for cpu in cpus
    ]
    generated = [
        f"freebios_arm{cpu}{suffix}"
        for cpu in cpus
        for suffix in (".c", ".h", "_dispatch.c")
    ]
    fingerprint = "\n".join(
        hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (recompiler_bin, *configs, *binaries)
    )
    stamp = output_dir / ".freebios-inputs"
    if (not stamp.is_file() or stamp.read_text() != fingerprint
            or not all((output_dir / name).is_file() for name in generated)):
        log("Generating FreeBIOS C dispatch banks...")
        with tempfile.TemporaryDirectory(dir=output_dir) as scratch:
            staging = Path(scratch)
            for cpu, config, binary in zip(cpus, configs, binaries):
                # Runner CMake expects a single unsharded translation unit per CPU.
                run_cmd([
                    str(recompiler_bin),
                    "--config", str(config),
                    "--bin", str(binary),
                    "--out", scratch,
                    "--bank", f"freebios_arm{cpu}",
                    "--shards", "1",
                ])
            stamp.unlink(missing_ok=True)
            for name in generated:
                (staging / name).replace(output_dir / name)
            (staging / stamp.name).write_text(fingerprint)
            (staging / stamp.name).replace(stamp)
        log("FreeBIOS generation complete.")
    else:
        log("FreeBIOS C dispatch banks already generated.")

    # Stub native BIOS dispatch files required by CMakeLists
    for name in ["arm9_bios", "arm7_bios"]:
        c_file = output_dir / f"{name}.c"
        disp_file = output_dir / f"{name}_dispatch.c"
        if not c_file.exists():
            c_file.write_text(f"// Clean-room stub for {name}\n#include <stddef.h>\n", encoding="utf-8")
        if not disp_file.exists():
            disp_file.write_text(
                f'#include <stddef.h>\n#include "runtime_arm.h"\n'
                f'const NdsDispatchEntry g_dispatch_{name}[1] = {{0}};\n'
                f'const unsigned g_dispatch_{name}_len = 0;\n',
                encoding="utf-8",
            )


def find_rom(rom_arg: str | None) -> Path:
    """Locate and return the path to the Explorers of Sky ROM image."""
    if rom_arg:
        p = Path(rom_arg).expanduser().resolve()
        if p.exists():
            return p
        log_err(f"Specified ROM path does not exist: {p}")
        sys.exit(1)

    if DEFAULT_ROM_PATH.exists():
        return DEFAULT_ROM_PATH

    log_err(
        f"No ROM specified and default ROM not found at {DEFAULT_ROM_PATH}.\n"
        f"Please provide your legally owned Explorers of Sky ROM with --rom <path>"
    )
    sys.exit(1)


@contextmanager
def lock_generation_dir(gen_dir: Path):
    """Acquire an exclusive OS lock matching prepare_rom.py while reading generated banks."""
    resolved_gen = gen_dir.resolve()
    resolved_gen.parent.mkdir(parents=True, exist_ok=True)
    lock_path = resolved_gen.parent / f".{resolved_gen.name}.lock"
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


def has_clean_banks_for_region(build_dir: Path, region_mode: str) -> bool:
    """Return True if --skip-recompile has complete clean banks without requiring --rom."""
    us_dir = build_dir / "generated_sky_us"
    if not us_dir.exists() and (build_dir / "generated_sky_na").exists():
        us_dir = build_dir / "generated_sky_na"
    eu_dir = build_dir / "generated_sky_eu"
    has_us = us_dir.is_dir() and any(us_dir.glob("*_dispatch.c"))
    has_eu = eu_dir.is_dir() and any(eu_dir.glob("*_dispatch.c"))
    if region_mode == "NA":
        return has_us
    if region_mode == "EU":
        return has_eu
    if region_mode == "dual":
        return has_us and has_eu
    return has_us or has_eu
def custom_profile_id(region: str, rom_sha1: str) -> str:
    """Return the deterministic isolated profile identifier for a custom ROM."""
    reg_code = "us" if region in ("NA", "US") else region.lower()
    return f"custom_{reg_code}_{rom_sha1[:12].lower()}"


def resolve_custom_build_paths(build_dir: Path, region: str, rom_sha1: str) -> dict[str, Path]:
    """Return isolated extraction, bank, runner, and profile paths for a custom ROM."""
    pid = custom_profile_id(region, rom_sha1)
    return {
        "profile_id": Path(pid),
        "extracted_dir": build_dir / f"extracted_sky_{pid}",
        "generated_dir": build_dir / f"generated_sky_{pid}",
        "runner_dir": build_dir / f"runner-{pid}",
        "runner_cmake_dir": build_dir / "cmake" / f"runner-{pid}",
        "profile_dir": build_dir / "profiles" / pid,
        "profile_json": build_dir / "profiles" / pid / "profile.json",
    }


def get_user_profiles_dir() -> Path:
    """Return the user-storage directory where launcher custom ASM profiles live."""
    sys_name = platform.system()
    if sys_name == "Darwin":
        base = Path.home() / "Library" / "Application Support" / "SkyRecompiled"
    elif sys_name == "Windows":
        appdata = os.environ.get("APPDATA")
        base = (Path(appdata) if appdata else Path.home() / "AppData" / "Roaming") / "SkyRecompiled"
    else:
        xdg_data = os.environ.get("XDG_DATA_HOME")
        base = (Path(xdg_data) if xdg_data else Path.home() / ".local" / "share") / "SkyRecompiled"
    return base / "profiles"


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via a temporary sibling file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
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


def is_custom_bank_cache_valid(
    generated_dir: Path,
    rom_sha1: str,
    region: str,
    recompiler_bin: Path,
    symbols_dir: Path | None = None,
) -> bool:
    """Check whether generated custom ASM banks match the exact ROM, region, symbols, and recompiler."""
    profile_path = generated_dir / "profile.json"
    if not profile_path.is_file() or not recompiler_bin.is_file():
        return False
    try:
        doc = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    if doc.get("schema_version") != PROFILE_SCHEMA_VERSION:
        return False
    if doc.get("translator_version") != TRANSLATOR_VERSION:
        return False
    if doc.get("rom_sha1") != rom_sha1 or doc.get("region") != region:
        return False
    if doc.get("hooks_mode") != "disabled":
        return False
    resolved_symbols = symbols_dir if symbols_dir is not None else (REPO_ROOT / "third_party" / "pmdsky-debug" / "symbols")
    if resolved_symbols.is_dir():
        expected_symbols_sha = compute_symbols_sha256(resolved_symbols)
        if doc.get("symbols_sha256") != expected_symbols_sha:
            return False
    recompiler_sha256 = hashlib.sha256(recompiler_bin.read_bytes()).hexdigest()
    if doc.get("recompiler_sha256") != recompiler_sha256:
        return False
    gen_files = doc.get("generated_files")
    if not isinstance(gen_files, list) or not gen_files:
        return False
    for name in gen_files:
        if not isinstance(name, str) or not name or "/" in name or "\\" in name or ".." in name:
            return False
        if not (generated_dir / name).is_file():
            return False
    return True


def write_custom_profile_manifest(
    profile_json_path: Path,
    rom_path: Path,
    runner_bin: Path,
    extracted_dir: Path,
    generated_dir: Path,
    region: str,
    rom_sha1: str,
    *,
    custom_profile_name: str | None = None,
    register_profiles_dir: Path | None = None,
    extra_profile_out: Path | None = None,
) -> Path:
    """Validate compiled custom bank metadata and atomically emit profile.json."""
    bank_profile_path = generated_dir / "profile.json"
    if not bank_profile_path.is_file():
        raise FileNotFoundError(f"Generated bank metadata missing: {bank_profile_path}")
    bank_meta: dict[str, Any] = json.loads(bank_profile_path.read_text(encoding="utf-8"))
    if bank_meta.get("rom_sha1") != rom_sha1:
        raise ValueError("Generated bank metadata ROM SHA-1 mismatch")
    exec_sha = bank_meta.get("executable_sha256", "")
    fp_sha = bank_meta.get("build_fingerprint", "")
    if not (isinstance(exec_sha, str) and len(exec_sha) == 64):
        raise ValueError("Generated bank metadata missing valid executable_sha256")
    if not (isinstance(fp_sha, str) and len(fp_sha) == 64):
        raise ValueError("Generated bank metadata missing valid build_fingerprint")
    if bank_meta.get("hooks_mode") != "disabled":
        raise ValueError(f"Custom ASM profile requires hooks_mode='disabled', got {bank_meta.get('hooks_mode')!r}")

    pid = custom_profile_id(region, rom_sha1)
    display_name = (
        custom_profile_name.strip()
        if custom_profile_name and custom_profile_name.strip()
        else f"Custom ASM ({region} {rom_sha1[:8]})"
    )
    payload = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "translator_version": TRANSLATOR_VERSION,
        "profile_id": pid,
        "name": display_name,
        "rom_path": str(rom_path.resolve()),
        "rom_sha1": rom_sha1,
        "executable_sha256": exec_sha,
        "build_fingerprint": fp_sha,
        "region": region,
        "is_custom_rom": True,
        "game_code": bank_meta.get("game_code", ""),
        "hooks_mode": "disabled",
        "hooks": bank_meta.get("hooks", {}),
        "has_overlay36": bool(bank_meta.get("has_overlay36", False)),
        "active_overlays": bank_meta.get("active_overlays", []),
        "extra_overlays": bank_meta.get("extra_overlays", []),
        "warnings": bank_meta.get("warnings", []),
        "bank_count": int(bank_meta.get("bank_count", 0)),
        "runner_path": str(runner_bin.resolve()),
        "generated_dir": str(generated_dir.resolve()),
        "extracted_dir": str(extracted_dir.resolve()),
        "built_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    encoded = json.dumps(payload, indent=2) + "\n"
    atomic_write_text(profile_json_path, encoded)
    if register_profiles_dir is not None:
        reg_path = register_profiles_dir / pid / "profile.json"
        if reg_path.resolve() != profile_json_path.resolve():
            atomic_write_text(reg_path, encoded)
    if extra_profile_out is not None:
        resolved_extra = extra_profile_out.resolve()
        if resolved_extra == bank_profile_path.resolve():
            raise ValueError(f"--profile-out cannot target generated bank metadata file: {resolved_extra}")
        if resolved_extra != profile_json_path.resolve():
            atomic_write_text(resolved_extra, encoded)
        return resolved_extra
    return profile_json_path


def identify_rom_build_target(
    rom_path: Path,
    forced_region: str | None = None,
    *,
    allow_custom_rom: bool = False,
    expected_rom_sha1: str | None = None,
) -> tuple[str, str, bool]:
    """Compute ROM SHA-1 and enforce clean vs explicit custom ASM build opt-in."""
    rom_bytes = rom_path.read_bytes()
    sha1 = hashlib.sha1(rom_bytes).hexdigest()
    if expected_rom_sha1:
        expected = expected_rom_sha1.strip().lower()
        if sha1 != expected:
            log_err(f"ROM SHA-1 mismatch: expected {expected}, got {sha1} ({rom_path})")
            sys.exit(1)
    if sha1 == CLEAN_USA_SHA1:
        if forced_region and forced_region != "NA":
            log_err(f"Region mismatch: ROM is NA, requested {forced_region}")
            sys.exit(1)
        return sha1, "NA", False
    if sha1 == CLEAN_EU_SHA1:
        if forced_region and forced_region != "EU":
            log_err(f"Region mismatch: ROM is EU, requested {forced_region}")
            sys.exit(1)
        return sha1, "EU", False
    if not allow_custom_rom:
        log_err(
            f"ROM SHA-1 mismatch ({sha1})! Not clean USA ({CLEAN_USA_SHA1}) or Europe ({CLEAN_EU_SHA1}).\n"
            f"Pass --allow-custom-rom --region NA|EU for SkyTemple/custom ASM ROMs."
        )
        sys.exit(1)
    if forced_region not in ("NA", "EU"):
        log_err("Custom ASM builds require an explicit --region NA or --region EU.")
        sys.exit(1)
    return sha1, forced_region, True


def compile_game_banks(
    rom_path: Path,
    recompiler_bin: Path,
    forced_region: str | None = None,
    *,
    allow_custom_rom: bool = False,
    skip_recompile: bool = False,
    jobs: int = multiprocessing.cpu_count(),
    build_dir: Path = BUILD_DIR,
    expected_rom_sha1: str | None = None,
) -> tuple[str, str, bool, dict[str, Path] | None]:
    """Verify ROM checksum and trigger AOT recompilation of clean or custom ASM cartridge banks."""
    log(f"Verifying and extracting ROM: {rom_path}")
    sha1, region, is_custom = identify_rom_build_target(
        rom_path,
        forced_region,
        allow_custom_rom=allow_custom_rom,
        expected_rom_sha1=expected_rom_sha1,
    )
    log(f"ROM SHA-1: {sha1} (Region: {region}, Custom ASM: {'yes' if is_custom else 'no'})")

    prepare_script = REPO_ROOT / "translator" / "prepare_rom.py"
    if not is_custom:
        reg_code = "us" if region == "NA" else "eu"
        clean_gen_dir = build_dir / f"generated_sky_{reg_code}"
        if skip_recompile and any(clean_gen_dir.glob("*_dispatch.c")):
            log(f"Skipping ROM extraction (clean {region} game banks already present).")
            return sha1, region, False, None
        run_cmd([
            sys.executable, str(prepare_script), "--rom", str(rom_path),
            "--expected-rom-sha1", sha1,
            "--compile", "--recompiler", str(recompiler_bin), "--jobs", str(jobs),
        ])
        return sha1, region, False, None

    custom_paths = resolve_custom_build_paths(build_dir, region, sha1)
    if skip_recompile and is_custom_bank_cache_valid(
        custom_paths["generated_dir"], sha1, region, recompiler_bin
    ):
        log(f"Skipping custom ROM recompilation (valid isolated cache at {custom_paths['generated_dir']}).")
        return sha1, region, True, custom_paths

    run_cmd([
        sys.executable, str(prepare_script),
        "--rom", str(rom_path),
        "--expected-rom-sha1", sha1,
        "--allow-custom-rom",
        "--region", region,
        "--out-dir", str(custom_paths["extracted_dir"]),
        "--gen-dir", str(custom_paths["generated_dir"]),
        "--compile",
        "--recompiler", str(recompiler_bin),
        "--jobs", str(jobs),
    ])
    return sha1, region, True, custom_paths


def build_runner(
    jobs: int, build_type: str, region_mode: str = "auto",
    *, sdl3_sdk: Path | None = None, without_game_banks: bool = False,
    custom_bank_dir: Path | None = None, custom_rom_sha1: str | None = None,
    custom_runner_dir: Path | None = None, custom_cmake_dir: Path | None = None,
) -> Path:
    """Configure and build the native nds_runner executable."""
    log(f"Building nds_runner ({build_type}, region={region_mode})...")
    if custom_runner_dir is not None:
        runner_build_dir = custom_runner_dir
    elif without_game_banks:
        runner_build_dir = BUILD_DIR / "runner-fallback"
    else:
        runner_build_dir = RUNNER_BUILD_DIR
    runner_cmake_dir = custom_cmake_dir or (CMAKE_BUILD_DIR / runner_build_dir.name)

    us_banks = BUILD_DIR / "generated_sky_us"
    if not us_banks.exists() and (BUILD_DIR / "generated_sky_na").exists():
        us_banks = BUILD_DIR / "generated_sky_na"
    eu_banks = BUILD_DIR / "generated_sky_eu"

    def has_banks(bank_dir: Path) -> bool:
        """Check whether the given directory contains generated dispatch banks."""
        return bank_dir.exists() and any(bank_dir.glob("*_dispatch.c"))

    is_apple = platform.system() == "Darwin"
    cmake_args = [
        "cmake",
        "-S", str(REPO_ROOT),
        "-B", str(runner_cmake_dir),
        f"-DSKY_RUNNER_OUTPUT_DIR={runner_build_dir}",
        "-G", "Ninja",
        # Clear stale bank/profile settings before selecting the requested region/profile.
        "-U", "NDS_TITLE_BANK_DIR*", "-U", "NDS_TITLE_ROM_SHA1*", "-U", "NDS_STANDARD_REVIEW",
        f"-DCMAKE_BUILD_TYPE={build_type}",
        f"-DNDS_BUILD_PROFILE={'quick' if build_type == 'Debug' else 'release'}",
        "-DNDS_BOOTSTRAP_FIRMWARE=ON",
        f"-DNDS_ENABLE_COMPUTE_RENDERER={'OFF' if is_apple or sys.platform == 'win32' else 'ON'}",
        f"-DNDS_GENERATED_DIR={GENERATED_BIOS_DIR}",
        f"-DNDS_RECOMP_UI_ROOT={REPO_ROOT / 'third_party' / 'recomp-ui'}",
        *windows_compiler_args(),
    ]

    if without_game_banks:
        log("Building a runner that uses runtime execution for the cartridge.")
    elif custom_bank_dir is not None and custom_rom_sha1 is not None:
        log(f"Configuring isolated custom ASM runner ({custom_rom_sha1[:12]})...")
        cmake_args.extend([
            f"-DNDS_TITLE_BANK_DIR={custom_bank_dir}",
            f"-DNDS_TITLE_ROM_SHA1={custom_rom_sha1}",
        ])
    elif region_mode == "dual" or (region_mode == "auto" and has_banks(us_banks) and has_banks(eu_banks)):
        log("Configuring dual-region runner (USA + Europe)...")
        cmake_args.extend([
            f"-DNDS_TITLE_BANK_DIRS={us_banks};{eu_banks}",
            f"-DNDS_TITLE_ROM_SHA1S={CLEAN_USA_SHA1};{CLEAN_EU_SHA1}",
        ])
    elif region_mode == "EU" or (not has_banks(us_banks) and has_banks(eu_banks)):
        log("Configuring Europe (EU) runner...")
        cmake_args.extend([
            f"-DNDS_TITLE_BANK_DIR={eu_banks}",
            f"-DNDS_TITLE_ROM_SHA1={CLEAN_EU_SHA1}",
        ])
    else:
        log("Configuring USA (NA) runner...")
        cmake_args.extend([
            f"-DNDS_TITLE_BANK_DIR={us_banks}",
            f"-DNDS_TITLE_ROM_SHA1={CLEAN_USA_SHA1}",
        ])
    if is_apple and Path("/opt/homebrew").exists():
        cmake_args.append("-DCMAKE_PREFIX_PATH=/opt/homebrew")
    if sdl3_sdk:
        if sys.platform == "win32":
            cmake_args.append(f"-DSDL3_DIR={sdl3_sdk / 'cmake'}")
        else:
            cmake_args.append(f"-DCMAKE_PREFIX_PATH={sdl3_sdk}")

    run_cmd(cmake_args)
    run_cmd(["cmake", "--build", str(runner_cmake_dir), "--target", "nds_runner", f"-j{jobs}"])

    exe_name = "nds_runner.exe" if sys.platform == "win32" else "nds_runner"
    runner_bin = runner_build_dir / exe_name
    if not runner_bin.exists():
        log_err(f"Runner binary not found at {runner_bin}")
        sys.exit(1)

    if sdl3_sdk:
        if sys.platform == "win32":
            shutil.copy2(sdl3_sdk / SDL3_WINDOWS_DLL, runner_build_dir)
            shutil.copy2(sdl3_sdk / "LICENSE.txt", runner_build_dir / "SDL3-LICENSE.txt")
        else:
            so_candidates = sorted(
                (p for p in sdl3_sdk.rglob("libSDL3.so*") if p.is_file() and not p.is_symlink()),
                key=lambda p: (len(p.name), p.name),
                reverse=True,
            )
            if not so_candidates:
                log_err(f"Could not locate libSDL3.so* inside SDL3 SDK prefix: {sdl3_sdk}")
                sys.exit(1)
            shutil.copy2(so_candidates[0], runner_build_dir / "libSDL3.so.0")
            staged_lic = False
            for lic in (sdl3_sdk / "LICENSE.txt", sdl3_sdk / "share" / "licenses" / "SDL3" / "LICENSE.txt"):
                if lic.is_file():
                    shutil.copy2(lic, runner_build_dir / "SDL3-LICENSE.txt")
                    staged_lic = True
                    break
            if not staged_lic:
                log_err(f"Could not locate SDL3 LICENSE.txt inside SDL3 SDK prefix: {sdl3_sdk}")
                sys.exit(1)
    log(f"Runner build SUCCESS: {runner_bin}")
    return runner_bin


def main() -> None:
    """Parse command-line arguments and run the SkyRecompiled build orchestration pipeline."""
    parser = argparse.ArgumentParser(description="SkyRecompiled Top-Level Build Orchestrator")
    parser.add_argument("--rom", type=str, default=None, help="Path to Explorers of Sky (USA) .nds ROM")
    parser.add_argument("--clean", action="store_true", help="Clean build directory before building")
    parser.add_argument("--build-type", choices=["Release", "Debug", "RelWithDebInfo"], default="Release")
    parser.add_argument("--jobs", "-j", type=int, default=multiprocessing.cpu_count(), help="Parallel build jobs")
    parser.add_argument("--region", choices=["NA", "EU", "dual", "auto"], default="auto", help="Cartridge region target")
    parser.add_argument("--skip-recompile", action="store_true", help="Skip prepare_rom.py if banks exist")
    parser.add_argument("--allow-custom-rom", action="store_true", help="Allow modified/SkyTemple custom ASM ROMs in isolated caches")
    parser.add_argument("--custom-profile-name", type=str, default=None, help="Optional display name for the built custom ASM profile")
    parser.add_argument("--register-profile", action="store_true", help="Register the built custom ASM profile into user storage")
    parser.add_argument("--profiles-dir", type=Path, default=None, help="Explicit profile registry directory (implies --register-profile)")
    parser.add_argument("--expected-rom-sha1", type=str, default=None, help="Verify ROM SHA-1 matches this 40-hex digest before building")
    parser.add_argument("--profile-out", type=Path, default=None, help="Optional invocation-specific path to also write profile.json")
    parser.add_argument("--sdl3-sdk", type=Path, help="Windows/Linux: SDL3 development SDK or install prefix folder")
    parser.add_argument("--without-game-banks", action="store_true", help="Build in build/runner-fallback without a ROM or statically compiled game banks")
    parser.add_argument("--package", action="store_true", help="Package macOS SkyRecompiled.app bundle")
    args = parser.parse_args()
    if args.expected_rom_sha1 is not None:
        expected_sha1 = args.expected_rom_sha1.strip().lower()
        if len(expected_sha1) != 40 or any(c not in "0123456789abcdef" for c in expected_sha1):
            parser.error("--expected-rom-sha1 must be a 40-character hexadecimal SHA-1 digest")
        args.expected_rom_sha1 = expected_sha1
        if args.without_game_banks:
            parser.error("--expected-rom-sha1 cannot be combined with --without-game-banks")
        if args.skip_recompile and not args.allow_custom_rom and args.rom is None:
            parser.error("--expected-rom-sha1 requires --rom (cannot be used with ROM-less --skip-recompile)")
    if args.allow_custom_rom and args.without_game_banks:
        parser.error("--allow-custom-rom cannot be combined with --without-game-banks")
    if args.allow_custom_rom and args.package:
        parser.error("--package is only supported for clean ROM builds; custom ASM profiles run from their isolated runner directory.")
    if sys.platform == "win32":
        if args.sdl3_sdk is None:
            parser.error("Windows builds require --sdl3-sdk pointing to the extracted SDL3 MinGW SDK.")
        args.sdl3_sdk = args.sdl3_sdk.resolve()
        for relative in ("cmake/SDL3Config.cmake", SDL3_WINDOWS_DLL, "LICENSE.txt"):
            if not (args.sdl3_sdk / relative).is_file():
                parser.error(f"SDL3 MinGW SDK file missing: {args.sdl3_sdk / relative}")
    elif args.sdl3_sdk is not None:
        args.sdl3_sdk = args.sdl3_sdk.resolve()
        if not args.sdl3_sdk.is_dir():
            parser.error(f"SDL3 SDK prefix directory does not exist: {args.sdl3_sdk}")

    if args.clean:
        log("Cleaning build directory...")
        if BUILD_DIR.exists():
            shutil.rmtree(BUILD_DIR)
        log("Clean complete.")

    check_prerequisites()
    ensure_third_party()

    recompiler_bin = build_recompiler(args.jobs, args.build_type)
    generate_freebios(recompiler_bin)

    custom_rom_sha1: str | None = None
    custom_region: str | None = None
    custom_paths: dict[str, Path] | None = None
    is_custom_build = False
    resolved_rom_path: Path | None = None

    if not args.without_game_banks:
        if args.skip_recompile and not args.allow_custom_rom and args.rom is None and args.expected_rom_sha1 is None and has_clean_banks_for_region(BUILD_DIR, args.region):
            log("Skipping ROM extraction (clean game banks already present).")
        else:
            resolved_rom_path = find_rom(args.rom)
            custom_rom_sha1, custom_region, is_custom_build, custom_paths = compile_game_banks(
                resolved_rom_path,
                recompiler_bin,
                forced_region=args.region if args.region in ("NA", "EU") else None,
                allow_custom_rom=args.allow_custom_rom,
                skip_recompile=args.skip_recompile,
                jobs=args.jobs,
                expected_rom_sha1=args.expected_rom_sha1,
            )

    if is_custom_build and custom_paths:
        with lock_generation_dir(custom_paths["generated_dir"]):
            if not custom_rom_sha1 or not custom_region or not is_custom_bank_cache_valid(
                custom_paths["generated_dir"], custom_rom_sha1, custom_region, recompiler_bin
            ):
                log_err(
                    f"Generated custom bank cache at {custom_paths['generated_dir']} is missing or invalid for ROM {custom_rom_sha1}; refusing to link."
                )
                sys.exit(1)
            runner_bin = build_runner(
                args.jobs, args.build_type, region_mode=custom_region or args.region,
                sdl3_sdk=args.sdl3_sdk, without_game_banks=False,
                custom_bank_dir=custom_paths["generated_dir"],
                custom_rom_sha1=custom_rom_sha1,
                custom_runner_dir=custom_paths["runner_dir"],
                custom_cmake_dir=custom_paths["runner_cmake_dir"],
            )
            if resolved_rom_path and custom_rom_sha1 and custom_region:
                register_dir: Path | None = None
                if args.profiles_dir is not None:
                    register_dir = args.profiles_dir.expanduser().resolve()
                elif args.register_profile:
                    register_dir = get_user_profiles_dir()
                profile_out = write_custom_profile_manifest(
                    custom_paths["profile_json"],
                    resolved_rom_path,
                    runner_bin,
                    custom_paths["extracted_dir"],
                    custom_paths["generated_dir"],
                    custom_region,
                    custom_rom_sha1,
                    custom_profile_name=args.custom_profile_name,
                    register_profiles_dir=register_dir,
                    extra_profile_out=args.profile_out.expanduser().resolve() if args.profile_out is not None else None,
                )
                log(f"Custom ASM profile ready: {profile_out}")
    else:
        runner_bin = build_runner(
            args.jobs, args.build_type, region_mode=args.region,
            sdl3_sdk=args.sdl3_sdk, without_game_banks=args.without_game_banks,
        )

    if not args.without_game_banks and not is_custom_build and (args.package or platform.system() == "Darwin"):
        log("Packaging macOS application bundle...")
        package_script = REPO_ROOT / "scripts" / "package_macos_app.py"
        if package_script.exists():
            run_cmd([sys.executable, str(package_script)])
        else:
            log("Packaging script not yet created; skipping.")

    log("\033[1;32mSkyRecompiled build finished successfully!\033[0m")
    log(f"Executable: {runner_bin}")
    if args.without_game_banks:
        log(f'Launch check: "{runner_bin}" --help')
    elif sys.platform == "win32":
        log("Interactive launch from PowerShell: python scripts/launcher.py")
    else:
        log("Interactive launch: ./scripts/run_sky.sh")


if __name__ == "__main__":
    main()
