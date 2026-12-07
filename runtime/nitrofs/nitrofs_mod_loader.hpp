#pragma once

#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace skyrecomp::nitrofs {

/// Metadata and location of a single enabled NitroFS replacement layer.
struct ModLayerSpec {
    std::string id;
    std::string name;
    int priority = 100;
    std::filesystem::path folder;
};

/// Conflict chain recorded when multiple layers override the same virtual NitroFS path.
struct ModConflictRecord {
    std::string virtual_path;
    std::vector<std::string> mod_chain;
    std::string winner_id;
};

/// Summary returned after mounting NitroFS mod layers into an in-memory NDS ROM buffer.
struct ModApplySummary {
    size_t layers_applied = 0;
    size_t files_overridden = 0;
    size_t total_layer_writes = 0;
    size_t original_rom_size = 0;
    size_t patched_rom_size = 0;
    uint32_t patched_used_rom_size = 0;
    std::vector<std::pair<std::string, size_t>> per_layer_counts;
    std::vector<ModConflictRecord> conflicts;
};

/// Validate mod ID characters (non-empty ASCII `[A-Za-z0-9_-]`).
bool is_valid_mod_id(std::string_view id);

/// Validate a NitroFS virtual path with strict parity against `tools/sky_mod_packer.py`
/// and `ModManagerService.cs`.
bool validate_virtual_path(std::string_view path, std::string* error = nullptr);

/// Compute Nintendo DS header CRC-16 (Modbus polynomial 0xA001, seed 0xFFFF).
uint16_t nds_crc16(const uint8_t* data, size_t len);

/// Parse an `active_mods.json` manifest (version 1) emitted by the SkyRecompiled launcher,
/// returning layers sorted deterministically by `(priority ascending, id ascending)`.
bool load_active_mods_manifest(const std::filesystem::path& manifest_path,
                               std::vector<ModLayerSpec>* out_layers,
                               std::string* error);

/// Discover enabled mod layers inside a `mods/` directory by parsing `mod.toml` metadata,
/// returning layers sorted deterministically by `(priority ascending, id ascending)`.
bool discover_mods_in_directory(const std::filesystem::path& mods_dir,
                                std::vector<ModLayerSpec>* out_layers,
                                std::string* error);

/// Apply NitroFS replacement layers to an in-memory ROM buffer, preserving existing file IDs,
/// unmapped overlay FAT entries, executable binaries, and Slot-1 power-of-two sizing.
/// Provides strong exception/error safety: `rom` is only mutated on success.
bool apply_nitrofs_mod_layers(std::vector<uint8_t>& rom,
                              const std::vector<ModLayerSpec>& layers,
                              ModApplySummary* summary,
                              std::string* error,
                              bool strict_existing_only = true);

/// Convenience entry point for `nds_runner --mods-manifest <file>`.
bool apply_mods_from_manifest(std::vector<uint8_t>& rom,
                              const std::filesystem::path& manifest_path,
                              ModApplySummary* summary,
                              std::string* error);

/// Convenience entry point for `nds_runner --mods-dir <dir>`.
bool apply_mods_from_directory(std::vector<uint8_t>& rom,
                               const std::filesystem::path& mods_dir,
                               ModApplySummary* summary,
                               std::string* error);

}  // namespace skyrecomp::nitrofs
