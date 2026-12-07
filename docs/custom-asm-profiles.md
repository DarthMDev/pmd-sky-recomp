# Custom ASM Profiles (SkyTemple ARM9 / Overlays / Overlay 36)

SkyRecompiled separates zero-recompile **NitroFS asset mod layers** (`active_mods.json` / `mods/`) from **Custom ASM Profiles** for ROM hacks that modify executable ARM/Thumb instructions (such as SkyTemple ASM patches or custom overlay 36 code).

## Profile Contract & Cache Isolation

Custom ASM builds never reuse clean ROM banks (`build/generated_sky_us` / `build/generated_sky_eu`) or clean save files (`saves/pmdsky.sav`). Each custom ROM gets a deterministic profile ID derived from its explicitly selected base region (`NA` or `EU`) and SHA-1 prefix:

```text
profile_id = custom_<us|eu>_<rom_sha1[:12]>
```

| Artifact / Data | Clean Profile Location | Custom ASM Profile Location |
|---|---|---|
| Extracted binaries & TOMLs | `build/extracted_sky_<region>/` | `build/extracted_sky_<profile_id>/` |
| Recompiled C banks | `build/generated_sky_<region>/` | `build/generated_sky_<profile_id>/` |
| Native runner binary | `build/runner/nds_runner` | `build/runner-<profile_id>/nds_runner` |
| Profile metadata | `manifest.json` only | `build/profiles/<profile_id>/profile.json` (+ user `<DataDir>/profiles/<profile_id>/profile.json`) |
| 128 KiB EEPROM save | `<DataDir>/saves/pmdsky.sav` | `<DataDir>/saves/profiles/<profile_id>/pmdsky.sav` |
| Savestates | `<DataDir>/savestates/<sha1>/` | `<DataDir>/savestates/profiles/<profile_id>/` |

### `manifest.json` / `profile.json` v1 Identity Fields
- `schema_version`: `1`
- `translator_version`: `"sky-asm-translator-v1"`
- `rom_sha1`: 40-char lowercase hex SHA-1 of the custom `.nds` ROM
- `executable_sha256`: canonical SHA-256 across extracted ARM9, ARM7, and active overlay bank hashes, load addresses, sizes, and autoload copies
- `build_fingerprint`: SHA-256 over `schema_version`, `translator_version`, `rom_sha1`, `executable_sha256`, `region`, `max_function_bytes`, `hooks_mode`, and `recompiler_sha256`
- `hooks_mode`: `"disabled"` (enforced for all custom ASM profiles)
- `has_overlay36` / `active_overlays` / `extra_overlays`: detected overlay inventory

Changing any executable bytes produces a new `rom_sha1`, `executable_sha256`, and `build_fingerprint` and routes into a separate isolated build/cache directory. Changing `rom_sha1` on disk after building a profile fails closed at launch until the profile is rebuilt.

## Tested Compatibility Matrix

| Feature / Layout | Support Status | Notes |
|---|---|---|
| Controlled ARM9 executable edits | Supported (Tested) | Recompiled in `sky_arm9_main_<region>` with `_start_ModuleParams`, autoload ITCM validation, and ARM/Thumb seeds |
| Existing overlays (`ov00`..`ov35`), compressed (BLZ) & uncompressed | Supported (Tested) | Decompressed size validated against `y9.bin` `ram_size`; `sinit` and call seeds scanned automatically |
| Extra overlays (`ov36`+) without YAML symbol files | Supported (Tested) | Discovered via `y9.bin` table length; seeds entry offset 0, static initializers (`[sinit_s, sinit_e)`), ARM `BL`/`BLX`, and Thumb `BL`/`BLX` |
| ARM/Thumb interworking & cross-overlay calls into ARM9/ITCM | Supported (Tested) | Cross-overlay `BL`/`BLX` targets in ARM9/ITCM are pre-seeded into the ARM9 bank |
| NitroFS asset replacement layers (`--mods-manifest` / `--mods-dir`) | Supported (Tested) | Coexists cleanly on top of a Custom ASM runner without recompiling banks |
| Repeated overlay load/unload & isolated EEPROM save/reload | Supported | Preserves 131,072-byte `eeprom` (`save_type = "eeprom"`) configuration |

## Fixed-Address Runtime Hook Policy

Clean Explorers of Sky builds use fixed guest addresses (`include/skyrecomp/pmdsky_addrs.hpp`) for widescreen dungeon sprite culling, subpixel camera/entity/ground interpolation, weather shader state reads, and single-screen HUD state detection. Because SkyTemple ASM patches can shift guest functions and global structs, **Custom ASM Profiles enforce `hooks_mode = "disabled"`**:
- Launchers pass `--disable-sky-hooks` alongside `--rom`, isolated `--save-path`, and isolated `--savestate-dir`.
- `nds_runner` also refuses fixed-address Sky runtime hooks for any non-clean ROM SHA-1 and logs `[sky] fixed-address runtime hooks: disabled`.
- Pure host-side overlays (such as the FPS meter and post-process display shader filters that do not read guest RAM) remain unaffected.

## CLI & Launcher Workflows

### Build an Isolated Custom ASM Profile
```bash
python3 scripts/build.py \
  --rom /path/to/hack.nds \
  --allow-custom-rom \
  --region NA \
  --custom-profile-name "My SkyTemple Hack" \
  --register-profile
```

### Launch via CLI Launcher
```bash
python3 scripts/launcher.py --custom-profile build/profiles/custom_us_<hash12>/profile.json
```

### Avalonia Desktop Launcher
1. Browse and select a custom `.nds` ROM on the **Play** tab.
2. When no matching profile is registered yet, explicitly choose base region (`NA` or `EU`) and click **Build Custom ASM Profile** (or **Import profile.json...**).
3. Once built/registered, the **Play** tab displays `Custom ASM Profile • Hooks Disabled` (plus `Overlay 36` if present) and switches the **Saves & Logs** tab to the isolated profile save directory.

## Unsupported Layouts & Exclusions
- **Fail-closed header/table checks**: truncated sections, duplicate overlay IDs, overlays exceeding Main RAM (`>= 0x02400000`), invalid BLZ lengths, misaligned or out-of-bounds `sinit` tables, invalid `ModuleParams` autoload lists, or invalid BSS/entry ranges are rejected before compilation or launch.
- **Unverified ROMs without explicit opt-in**: `prepare_rom.py`, `scripts/build.py`, `scripts/launcher.py`, and the Avalonia launcher never silently treat a modified ROM as clean.
- **Online Friend Rescue**: Milestone 4 Phase 5 keeps online service eligibility distinct from custom ASM profiles.
