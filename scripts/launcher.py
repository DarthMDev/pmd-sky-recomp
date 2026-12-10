#!/usr/bin/env python3
"""
SkyRecompiled -- Cross-Platform Native Launcher & ROM Setup
===========================================================
Universal GUI launcher and first-run ROM selector for:
  - macOS (Apple Silicon & Intel)
  - Windows (x64)
  - Linux (x86_64 & arm64)

Features:
  - Native OS GUI file picker on first launch (osascript / PowerShell / Zenity / KDialog / Tkinter)
  - Clean SHA-1 verification for both USA (5fa96ca8d8dd6405d6cd2bad73ed68bc73a9d152)
    and Europe (c838a5adf1ed32d2da8454976e5b1a1aa189c139) ROMs
  - Persistent user settings across launches
  - Standard OS user directories:
      macOS:   ~/Library/Application Support/SkyRecompiled/
      Windows: %APPDATA%/SkyRecompiled/
      Linux:   ~/.local/share/SkyRecompiled/
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

CLEAN_USA_SHA1 = "5fa96ca8d8dd6405d6cd2bad73ed68bc73a9d152"
CLEAN_EU_SHA1 = "c838a5adf1ed32d2da8454976e5b1a1aa189c139"
VALID_ROM_SHA1S = {CLEAN_USA_SHA1, CLEAN_EU_SHA1}
PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SHA1_HEX_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def get_user_data_dir() -> Path:
    sys_name = platform.system()
    if sys_name == "Darwin":
        return Path.home() / "Library" / "Application Support" / "SkyRecompiled"
    elif sys_name == "Windows":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "SkyRecompiled"
    else:  # Linux / BSD
        xdg_data = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
        return base / "SkyRecompiled"


def find_config_file() -> Path:
    """Locate game.toml configuration across package and repo layouts."""
    script_dir = Path(__file__).resolve().parent
    repo_root = script_dir.parent

    config_candidates = [
        # Inside macOS .app bundle
        script_dir.parent / "Resources" / "game.toml",
        script_dir / "game.toml",
        script_dir / "config" / "game.toml",
        repo_root / "config" / "game.toml",
        repo_root / "game.toml",
    ]
    config_file = next((p for p in config_candidates if p.is_file()), None)
    if not config_file:
        raise FileNotFoundError("Could not locate game.toml cartridge configuration.")
    return config_file


def find_binary_and_config() -> tuple[Path, Path]:
    """Locate the nds_runner executable and game.toml configuration across package and repo layouts."""
    script_dir = Path(__file__).resolve().parent
    repo_root = script_dir.parent

    # Candidate runner paths
    exe_name = "nds_runner.exe" if platform.system() == "Windows" else "nds_runner"
    runner_candidates = [
        # Inside macOS .app bundle
        script_dir / exe_name,
        script_dir.parent / "MacOS" / exe_name,
        # Package layout (both root/bin/ and scripts/../bin/)
        script_dir.parent / "bin" / exe_name,
        script_dir / "bin" / exe_name,
        script_dir / exe_name,
        # Repository layout
        repo_root / "build" / "runner" / exe_name,
        repo_root / "build" / "runner-fallback" / exe_name,
        repo_root / "build" / exe_name,
    ]
    runner_bin = next((p for p in runner_candidates if p.is_file()), None)
    if not runner_bin:
        raise FileNotFoundError(f"Could not locate {exe_name}. Please build SkyRecompiled first.")

    config_file = find_config_file()
    return runner_bin, config_file


def alert(title: str, message: str) -> None:
    sys_name = platform.system()
    if sys_name == "Darwin":
        try:
            safe_title = title.replace('"', '\\"')
            safe_msg = message.replace('"', '\\"')
            apple_script = f'display alert "{safe_title}" message "{safe_msg}" as critical'
            res = subprocess.run(["osascript", "-e", apple_script], capture_output=True)
            if res.returncode == 0:
                return
        except Exception:
            pass
        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            root.update()
            root.lift()
            root.attributes("-topmost", True)
            messagebox.showerror(title, message)
            root.destroy()
            return
        except Exception:
            pass
    elif sys_name == "Windows":
        try:
            safe_title = title.replace("'", "''")
            safe_msg = message.replace("'", "''")
            ps_script = (
                f"[System.Windows.Forms.MessageBox]::Show('{safe_msg}', '{safe_title}', "
                "[System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Error)"
            )
            subprocess.run(["powershell", "-WindowStyle", "Hidden", "-Command", ps_script])
            return
        except Exception:
            pass
        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(title, message)
            root.destroy()
            return
        except Exception:
            pass
    else:  # Linux
        try:
            subprocess.run(["zenity", "--error", f"--title={title}", f"--text={message}"])
            return
        except Exception:
            pass
        try:
            subprocess.run(["kdialog", "--error", message, "--title", title])
            return
        except Exception:
            pass
        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(title, message)
            root.destroy()
            return
        except Exception:
            pass

    print(f"\n[ERROR: {title}] {message}\n", file=sys.stderr)


def pick_rom() -> Optional[str]:
    sys_name = platform.system()
    prompt = "Select your legally owned Pokémon Mystery Dungeon: Explorers of Sky (USA or Europe) .nds ROM"

    if sys_name == "Darwin":
        # 1. Native macOS AppleScript (displays prompt instructions at top of file dialog)
        try:
            apple_script = (
                'try\n'
                f'  set f to choose file with prompt "{prompt}" of type {{"nds"}}\n'
                '  return POSIX path of f\n'
                'on error number -128\n'
                '  return "USER_CANCELLED"\n'
                'on error\n'
                '  return ""\n'
                'end try'
            )
            res = subprocess.run(["osascript", "-e", apple_script], capture_output=True, text=True)
            if res.returncode == 0:
                out = res.stdout.strip()
                if out == "USER_CANCELLED":
                    return None
                if out:
                    return out
        except Exception:
            pass

        # 2. Tkinter fallback
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.update()
            root.lift()
            root.attributes("-topmost", True)
            path = filedialog.askopenfilename(
                title=prompt,
                filetypes=[
                    ("Nintendo DS ROM", "*.nds"),
                    ("All Files", "*.*"),
                ],
            )
            root.destroy()
            return path if path else None
        except Exception:
            pass

        return None

    elif sys_name == "Windows":
        # 1. Native PowerShell OpenFileDialog (works on every modern Windows installation out of the box)
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$f = New-Object System.Windows.Forms.OpenFileDialog; "
            "$f.Filter = 'Nintendo DS ROM (*.nds)|*.nds|All Files (*.*)|*.*'; "
            f"$f.Title = '{prompt}'; "
            "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $f.FileName }"
        )
        try:
            res = subprocess.run(
                ["powershell", "-WindowStyle", "Hidden", "-Command", ps_script],
                capture_output=True,
                text=True,
            )
            out = res.stdout.strip()
            if out:
                return out
        except Exception:
            pass

        # 2. Tkinter fallback
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            path = filedialog.askopenfilename(
                title=prompt,
                filetypes=[("Nintendo DS ROM", "*.nds"), ("All Files", "*.*")],
            )
            root.destroy()
            if path:
                return path
        except Exception:
            pass

    else:  # Linux / BSD
        # 1. Zenity (GNOME / Ubuntu / Fedora standard)
        try:
            res = subprocess.run(
                [
                    "zenity",
                    "--file-selection",
                    f"--title={prompt}",
                    "--file-filter=Nintendo DS ROM (*.nds) | *.nds *.NDS",
                    "--file-filter=All Files | *",
                ],
                capture_output=True,
                text=True,
            )
            out = res.stdout.strip()
            if out:
                return out
        except Exception:
            pass

        # 2. KDialog (KDE Plasma standard)
        try:
            res = subprocess.run(
                [
                    "kdialog",
                    "--getopenfilename",
                    str(Path.home()),
                    "*.nds *.NDS|Nintendo DS ROM (*.nds)",
                    "--title",
                    prompt,
                ],
                capture_output=True,
                text=True,
            )
            out = res.stdout.strip()
            if out:
                return out
        except Exception:
            pass

        # 3. Tkinter
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            path = filedialog.askopenfilename(
                title=prompt,
                filetypes=[("Nintendo DS ROM", "*.nds"), ("All Files", "*.*")],
            )
            root.destroy()
            if path:
                return path
        except Exception:
            pass

    # Terminal / headless fallback
    print("\n" + "=" * 60)
    print("  SkyRecompiled -- Initial Setup")
    print("=" * 60)
    print(f"{prompt}\n")
    try:
        val = input("Enter full path to .nds ROM (or Enter to cancel): ").strip().strip('"').strip("'")
        return val if val else None
    except (EOFError, KeyboardInterrupt):
        return None


class ProgressDialog:
    def __init__(self, title: str = "SkyRecompiled", message: str = "Starting SkyRecompiled..."):
        self.root = None
        try:
            import tkinter as tk
            from tkinter import ttk
            self.tk = tk
            self.ttk = ttk
            self.root = tk.Tk()
            self.root.title(title)
            self.root.resizable(False, False)

            w, h = 420, 115
            ws = self.root.winfo_screenwidth()
            hs = self.root.winfo_screenheight()
            x = max(0, (ws // 2) - (w // 2))
            y = max(0, (hs // 2) - (h // 2))
            self.root.geometry(f"{w}x{h}+{x}+{y}")
            self.root.attributes("-topmost", True)
            self.root.lift()

            frame = ttk.Frame(self.root, padding="18 16 18 16")
            frame.pack(fill=tk.BOTH, expand=True)

            self.label = ttk.Label(frame, text=message, font=("Helvetica", 12))
            self.label.pack(anchor=tk.W, pady=(0, 10))

            self.pb = ttk.Progressbar(frame, orient="horizontal", length=380, mode="determinate")
            self.pb.pack(fill=tk.X, expand=True)
            self.pb["maximum"] = 100
            self.pb["value"] = 0

            self.root.update()
        except Exception:
            self.root = None

    def update(self, value: float, text: Optional[str] = None) -> None:
        if not self.root:
            return
        try:
            self.pb["value"] = value
            if text:
                self.label.config(text=text)
            self.root.update()
        except Exception:
            pass

    def close(self) -> None:
        if not self.root:
            return
        try:
            self.root.destroy()
            self.root = None
        except Exception:
            pass


def compute_file_sha1(path_str: str, progress_cb=None) -> Optional[str]:
    p = Path(path_str)
    if not p.is_file():
        return None
    size = p.stat().st_size
    if size == 0:
        return None
    h = hashlib.sha1()
    read_bytes = 0
    with p.open("rb") as f:
        while chunk := f.read(1048576):  # 1MB chunks
            h.update(chunk)
            read_bytes += len(chunk)
            if progress_cb:
                pct = (read_bytes / size) * 60.0
                progress_cb(pct, f"Verifying ROM integrity... {int((read_bytes / size) * 100)}%")
    return h.hexdigest().lower()


def verify_sha1(path_str: str, progress_cb=None) -> bool:
    digest = compute_file_sha1(path_str, progress_cb=progress_cb)
    return digest in VALID_ROM_SHA1S if digest is not None else False


def load_settings(settings_file: Path) -> dict[str, str]:
    if not settings_file.exists():
        return {}
    settings: dict[str, str] = {}
    for line in settings_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            settings[k.strip()] = v.strip().strip('"').strip("'")
    return settings


def save_settings(
    settings_file: Path,
    settings: dict[str, str],
    *,
    merge: bool = True,
) -> None:
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    merged = load_settings(settings_file) if merge else {}
    merged.update(settings)
    lines = [
        "# SkyRecompiled User Configuration",
        *[f'{k} = "{v}"' for k, v in sorted(merged.items())],
    ]
    payload = "\n".join(lines) + "\n"
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=settings_file.parent,
            prefix=f".{settings_file.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, settings_file)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def clear_saved_rom_path(settings_file: Path) -> None:
    settings = load_settings(settings_file)
    if "rom_path" in settings:
        settings.pop("rom_path", None)
        save_settings(settings_file, settings, merge=False)


def resolve_active_mods_manifest(
    user_dir: Path,
    cli_manifest: Optional[str] = None,
    no_mods: bool = False,
) -> Optional[Path]:
    """Resolve active_mods.json manifest path for nds_runner --mods-manifest."""
    if no_mods:
        return None
    if cli_manifest:
        return Path(cli_manifest)
    candidate = user_dir / "active_mods.json"
    if not candidate.is_file():
        return None
    try:
        doc = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    if (
        isinstance(doc, dict)
        and type(doc.get("version")) is int
        and doc["version"] == 1
        and isinstance(doc.get("enabled_mods"), list)
        and len(doc["enabled_mods"]) > 0
    ):
        return candidate
    return None


def load_custom_profile(profile_path: Path) -> dict[str, Any]:
    """Load and fail-closed validate a Custom ASM profile.json manifest."""
    if not profile_path.is_file():
        raise ValueError(f"Custom ASM profile not found: {profile_path}")
    try:
        doc = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"Unable to parse custom ASM profile {profile_path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("Custom ASM profile JSON root must be an object.")
    if type(doc.get("schema_version")) is not int or doc["schema_version"] != 1:
        raise ValueError("Unsupported custom ASM profile schema_version (expected 1).")
    profile_id = doc.get("profile_id")
    if not isinstance(profile_id, str) or not PROFILE_ID_RE.match(profile_id):
        raise ValueError("Invalid custom ASM profile_id.")
    if doc.get("region") not in ("NA", "EU"):
        raise ValueError("Custom ASM profile region must be 'NA' or 'EU'.")
    if doc.get("is_custom_rom") is not True:
        raise ValueError("Custom ASM profile must have is_custom_rom = true.")
    rom_sha1 = doc.get("rom_sha1")
    if not isinstance(rom_sha1, str) or not SHA1_HEX_RE.match(rom_sha1):
        raise ValueError("Custom ASM profile rom_sha1 must be 40 lowercase hex chars.")
    expected_profile_id = f"custom_{'eu' if doc['region'] == 'EU' else 'us'}_{rom_sha1[:12]}"
    if profile_id != expected_profile_id:
        raise ValueError(
            f"Custom ASM profile_id '{profile_id}' does not match expected '{expected_profile_id}'."
        )
    exec_sha256 = doc.get("executable_sha256")
    if not isinstance(exec_sha256, str) or not SHA256_HEX_RE.match(exec_sha256):
        raise ValueError("Custom ASM profile executable_sha256 must be 64 lowercase hex chars.")
    build_fp = doc.get("build_fingerprint")
    if not isinstance(build_fp, str) or not SHA256_HEX_RE.match(build_fp):
        raise ValueError("Custom ASM profile build_fingerprint must be 64 lowercase hex chars.")
    if doc.get("hooks_mode") != "disabled":
        raise ValueError("Custom ASM profile requires hooks_mode = 'disabled'.")
    runner_path = doc.get("runner_path")
    if (
        not isinstance(runner_path, str)
        or not runner_path.strip()
        or not Path(runner_path).is_absolute()
        or not Path(runner_path).is_file()
    ):
        raise ValueError(f"Custom ASM runner executable missing or not absolute: {runner_path!r}")
    return doc


def build_runner_command(
    runner_bin: Path,
    config_file: Path,
    console_dir: Path,
    rom_path: str,
    save_path: Path,
    savestate_dir: Path,
    sky_settings_file: Path,
    mods_manifest: Optional[Path] = None,
    disable_sky_hooks: bool = False,
    rescue_endpoint: Optional[str] = None,
    rescue_offline: bool = False,
) -> list[str]:
    cmd = [
        str(runner_bin),
        str(console_dir),
        "--interactive",
        "--config", str(config_file),
        "--rom", str(rom_path),
        "--save-path", str(save_path),
        "--savestate-dir", str(savestate_dir),
        "--runtime-settings-path", str(sky_settings_file),
        "--rtc-host",
    ]
    if mods_manifest is not None:
        cmd.extend(["--mods-manifest", str(mods_manifest)])
    if disable_sky_hooks:
        cmd.append("--disable-sky-hooks")
    if rescue_endpoint and rescue_endpoint.strip():
        cmd.extend(["--rescue-endpoint", rescue_endpoint.strip()])
    if rescue_offline:
        cmd.append("--rescue-offline")
    return cmd


def main() -> None:
    parser = argparse.ArgumentParser(description="SkyRecompiled Launcher")
    parser.add_argument("--rom", type=str, default=None, help="Explicit ROM path override")
    parser.add_argument("--reset-rom", action="store_true", help="Prompt to select a new ROM")
    parser.add_argument("--mods-manifest", type=str, default=None, help="Explicit active_mods.json manifest path")
    parser.add_argument("--no-mods", action="store_true", help="Disable NitroFS mod layer mounting for this launch")
    parser.add_argument(
        "--custom-profile",
        type=str,
        default=None,
        help="Explicit path to a Custom ASM profile.json manifest (authorizes executing the profile's runner_path)",
    )
    parser.add_argument("--rescue-endpoint", type=str, default=None, help="Override Pelipper Online Rescue Board URL")
    parser.add_argument("--rescue-offline", action="store_true", help="Disable online rescue network requests")
    parser.add_argument("--check-runner", action="store_true", help="Verify that nds_runner locates and starts with --help")
    args = parser.parse_args()

    custom_profile: Optional[dict[str, Any]] = None
    if args.custom_profile:
        try:
            custom_profile = load_custom_profile(Path(args.custom_profile).expanduser().resolve())
            runner_bin = Path(custom_profile["runner_path"])
            config_file = find_config_file()
        except (ValueError, FileNotFoundError) as exc:
            parser.exit(1, f"[SkyRecompiled] {exc}\n")
    else:
        try:
            runner_bin, config_file = find_binary_and_config()
        except FileNotFoundError as exc:
            parser.exit(1, f"[SkyRecompiled] {exc}\n")

    if args.check_runner:
        res = subprocess.run([str(runner_bin), "--help"], check=False)
        sys.exit(res.returncode)

    user_dir = get_user_data_dir()
    user_dir.mkdir(parents=True, exist_ok=True)
    saves_dir = user_dir / "saves"
    saves_dir.mkdir(parents=True, exist_ok=True)
    console_dir = user_dir / "console"
    console_dir.mkdir(parents=True, exist_ok=True)
    settings_file = user_dir / "settings.toml"

    os.environ["TK_SILENCE_DEPRECATION"] = "1"
    progress = None

    if custom_profile is not None:
        rom_path = args.rom or custom_profile.get("rom_path")
        if not rom_path or not Path(rom_path).is_file():
            parser.exit(1, f"[SkyRecompiled] Custom profile ROM not found: {rom_path!r}\n")
        actual_sha1 = compute_file_sha1(rom_path)
        if actual_sha1 != custom_profile["rom_sha1"]:
            parser.exit(
                1,
                f"[SkyRecompiled] Custom ROM SHA-1 mismatch (got {actual_sha1}, profile expects {custom_profile['rom_sha1']}). Rebuild the custom ASM profile.\n",
            )
        profile_id = custom_profile["profile_id"]
        save_path = saves_dir / "profiles" / profile_id / "pmdsky.sav"
        save_path.parent.mkdir(parents=True, exist_ok=True)
        savestate_dir = user_dir / "savestates" / "profiles" / profile_id
        savestate_dir.mkdir(parents=True, exist_ok=True)
        disable_sky_hooks = True
        progress = ProgressDialog("SkyRecompiled", "Starting Custom ASM Profile...")
        progress.update(90, "Launching custom ASM runner (hooks disabled)...")
    else:
        settings = load_settings(settings_file)
        rom_path = args.rom or settings.get("rom_path")

        if args.reset_rom:
            clear_saved_rom_path(settings_file)
            settings.pop("rom_path", None)
            rom_path = None

        while not rom_path or not verify_sha1(rom_path):
            if rom_path and not verify_sha1(rom_path):
                alert(
                    "Invalid ROM Selected",
                    "The selected file does not match a verified clean Explorers of Sky ROM (USA or Europe SHA-1 mismatch).\n\n"
                    "Please select an authentic, unmodified Pokémon Mystery Dungeon: Explorers of Sky .nds cartridge dump.",
                )
            chosen = pick_rom()
            if not chosen:
                print("[SkyRecompiled] ROM selection cancelled by user.")
                sys.exit(0)

            progress = ProgressDialog("SkyRecompiled", "Verifying cartridge ROM...")
            if verify_sha1(chosen, progress.update):
                rom_path = chosen
                settings["rom_path"] = rom_path
                save_settings(settings_file, settings)
                progress.update(75, "Configuring game environment & saves...")
            else:
                progress.close()
                progress = None
                rom_path = chosen  # will loop and show alert

        if not progress:
            progress = ProgressDialog("SkyRecompiled", "Starting SkyRecompiled...")
            progress.update(40, "Loading static recompilation banks...")

        progress.update(90, "Launching game engine...")

        save_path = saves_dir / "pmdsky.sav"
        savestate_dir = user_dir / "savestates"
        savestate_dir.mkdir(parents=True, exist_ok=True)
        disable_sky_hooks = False

    sky_settings_file = user_dir / "sky_settings.toml"
    cli_rescue_endpoint = (args.rescue_endpoint or "").strip() or None
    if disable_sky_hooks:
        rescue_endpoint = cli_rescue_endpoint
        rescue_offline = bool(args.rescue_offline)
    else:
        launcher_settings = load_settings(settings_file)
        rescue_endpoint = cli_rescue_endpoint or launcher_settings.get("rescue_endpoint")
        rescue_offline = bool(args.rescue_offline) or (
            str(launcher_settings.get("rescue_offline", "")).strip().lower() in ("true", "1")
        )
    mods_manifest = resolve_active_mods_manifest(
        user_dir,
        cli_manifest=args.mods_manifest,
        no_mods=args.no_mods,
    )

    cmd = build_runner_command(
        runner_bin,
        config_file,
        console_dir,
        rom_path,
        save_path,
        savestate_dir,
        sky_settings_file,
        mods_manifest=mods_manifest,
        disable_sky_hooks=disable_sky_hooks,
        rescue_endpoint=rescue_endpoint,
        rescue_offline=rescue_offline,
    )

    log_path = user_dir / "nds_runner.log"
    try:
        log_path.write_text("$ " + " ".join(cmd) + "\n", encoding="utf-8")
    except OSError:
        pass

    print(f"\033[1;32m[SkyRecompiled]\033[0m Launching: {runner_bin}")
    print(f"  ROM:       {rom_path}")
    print(f"  Save file: {save_path}")

    proc = subprocess.Popen(cmd)
    progress.close()
    proc.wait()
    sys.exit(proc.returncode)


if __name__ == "__main__":
    main()
