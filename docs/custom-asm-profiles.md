# Custom ASM Profiles (SkyTemple ROM Hacks)

SkyRecompiled separates zero-recompile **NitroFS asset mods** (`mods/` / `active_mods.json`) from **Custom ASM Profiles** for ROM hacks that modify ARM9 or overlay executable code (including SkyTemple ASM patches and extra overlays like `overlay 36`).

- **Asset-only mod** (sprites, portraits, text, music, scripts): Drop it in `mods/` — no recompilation needed.
- **Custom ASM ROM hack** (ARM9, existing overlays, or `overlay 36` code changes): Build an isolated **Custom ASM Profile** so your hack gets its own recompiled banks, runner, and save directory without touching clean-ROM saves.

---

## Quick Start

### Option A: Avalonia Desktop Launcher
1. On the **Play** tab, click **Browse ROM (.nds)...** and select your custom `.nds` ROM.
2. Choose its base region (**NA** or **EU**), enter an optional profile name, and click **Build Custom ASM Profile** (or **Import profile.json...** if you already built one).
3. Once built, the **Play** tab displays `Custom ASM Profile • Hooks Disabled` (and `Overlay 36` if present). Click **Launch SkyRecompiled** to play.

> **Windows note:** Building a Custom ASM Profile on Windows requires the SDL3 MinGW SDK (`SKY_SDL3_SDK` environment variable or `--sdl3-sdk` via CLI).

### Option B: CLI Build & Launch
```bash
# 1. Build an isolated custom ASM runner and register its profile
python3 scripts/build.py \
  --rom /path/to/hack.nds \
  --allow-custom-rom \
  --region NA \
  --custom-profile-name "My SkyTemple Hack" \
  --register-profile

# 2. Launch with isolated saves & savestates (authorizes the profile's runner_path)
python3 scripts/launcher.py \
  --custom-profile build/profiles/custom_us_<hash12>/profile.json
```

---

## Compatibility Matrix

| Feature / Layout | Status | Notes |
|---|---|---|
| Controlled ARM9 executable edits | Supported | Recompiled with `_start_ModuleParams` and ITCM autoload validation |
| Existing overlays (`ov00`–`ov35`), compressed (BLZ) & uncompressed | Supported | Decompressed size validated against `y9.bin` |
| Extra overlays (`ov36`+) without YAML symbol files | Supported | Discovered via `y9.bin`; seeds entry 0, `sinit`, ARM `BL`/`BLX`, and Thumb `BL`/`BLX` |
| Cross-overlay calls into ARM9 / ITCM | Supported | Automatically seeded into the ARM9 bank |
| NitroFS asset mods (`mods/` / `--mods-manifest`) | Supported | Stacks cleanly on top of a Custom ASM Profile without recompiling |

---

## Save Isolation & Recompilation Rules

Each Custom ASM Profile uses its own deterministic ID (`custom_<us|eu>_<rom_sha1[:12]>`) so clean-ROM data is never overwritten:

| Data | Clean ROM Location | Custom ASM Profile Location |
|---|---|---|
| 128 KiB EEPROM Save | `<DataDir>/saves/pmdsky.sav` | `<DataDir>/saves/profiles/<profile_id>/pmdsky.sav` |
| Savestates | `<DataDir>/savestates/<sha1>/` | `<DataDir>/savestates/profiles/<profile_id>/<sha1>/` |
| Profile Manifest | — | `build/profiles/<profile_id>/profile.json` |
| Isolated Runner | `build/runner/nds_runner` | `build/runner-<profile_id>/nds_runner` |

- If you modify your `.nds` ROM on disk after building a profile, the launcher refuses to start with stale banks until you rebuild the profile.

---

## Limitations & Disabled Features

- **Fixed-address runtime enhancements are disabled (`--disable-sky-hooks`):** Features that read or patch fixed vanilla guest memory addresses (widescreen dungeon sprite culling, 120Hz camera/entity/ground interpolation, weather shader guest reads, and hybrid single-screen guest UI detection) are turned off automatically on custom ASM builds so shifted addresses cannot cause crashes or corruption. Host-only overlays such as the FPS meter continue to work.
- **Invalid ROM layouts are rejected before launch:** Malformed headers, duplicate overlay IDs, out-of-bounds Main RAM overlays (`>= 0x02400000`), invalid BLZ sizes, or malformed `sinit` / autoload tables fail closed before compilation.
- **Online Friend Rescue:** Online matching is not available for Custom ASM Profiles (offline password rescue remains unaffected).
