#include "nitrofs/nitrofs_mod_loader.hpp"

#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <sstream>
#include <string>
#include <utility>
#include <vector>

using namespace skyrecomp::nitrofs;
namespace fs = std::filesystem;

namespace {

void store16(uint8_t* p, uint16_t v) {
    p[0] = static_cast<uint8_t>(v & 0xFFu);
    p[1] = static_cast<uint8_t>((v >> 8) & 0xFFu);
}

void store32(uint8_t* p, uint32_t v) {
    p[0] = static_cast<uint8_t>(v & 0xFFu);
    p[1] = static_cast<uint8_t>((v >> 8) & 0xFFu);
    p[2] = static_cast<uint8_t>((v >> 16) & 0xFFu);
    p[3] = static_cast<uint8_t>((v >> 24) & 0xFFu);
}

uint16_t read16(const uint8_t* p) {
    return static_cast<uint16_t>(uint16_t{p[0]} | (uint16_t{p[1]} << 8));
}

uint32_t read32(const uint8_t* p) {
    return uint32_t{p[0]} | (uint32_t{p[1]} << 8) | (uint32_t{p[2]} << 16) |
           (uint32_t{p[3]} << 24);
}

struct TempDir {
    fs::path path;
    bool created = false;
    explicit TempDir(const char* label) {
        std::error_code ec;
        static int seq = 0;
        const fs::path base = fs::temp_directory_path(ec);
        assert(!ec);
        for (int attempt = 0; attempt < 1024; ++attempt) {
            ++seq;
            fs::path candidate = base /
                ("sky-nitrofs-test-" + std::string(label) + "-" +
                 std::to_string(seq) + "-" + std::to_string(std::rand()));
            if (fs::create_directory(candidate, ec) && !ec) {
                path = std::move(candidate);
                created = true;
                return;
            }
        }
        assert(created && "Failed to create unique temporary directory");
    }
    ~TempDir() {
        if (created) {
            std::error_code ec;
            fs::remove_all(path, ec);
        }
    }
};

void write_bytes(const fs::path& p, const std::vector<uint8_t>& bytes) {
    fs::create_directories(p.parent_path());
    std::ofstream f(p, std::ios::binary | std::ios::trunc);
    assert(static_cast<bool>(f));
    if (!bytes.empty()) {
        f.write(reinterpret_cast<const char*>(bytes.data()), static_cast<std::streamsize>(bytes.size()));
    }
    assert(static_cast<bool>(f));
}

void write_text(const fs::path& p, const std::string& text) {
    fs::create_directories(p.parent_path());
    std::ofstream f(p, std::ios::binary | std::ios::trunc);
    assert(static_cast<bool>(f));
    f.write(text.data(), static_cast<std::streamsize>(text.size()));
    assert(static_cast<bool>(f));
}

std::string json_escape(const std::string& s) {
    std::string out;
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default: out.push_back(static_cast<char>(c)); break;
        }
    }
    return out;
}

std::string path_utf8(const fs::path& p) {
    const std::u8string u8 = p.u8string();
    return std::string(reinterpret_cast<const char*>(u8.data()), u8.size());
}

// Build a clean-room synthetic NDS ROM with optional unmapped overlay entries, ARM9/ARM7
// placeholders, root + `data/` subdirectory files, valid FNT/FAT, power-of-two sizing, and CRC-16.
std::vector<uint8_t> make_synthetic_rom(
    const std::vector<std::pair<uint32_t, std::vector<uint8_t>>>& overlays,
    const std::vector<uint8_t>& root_blob,
    const std::vector<uint8_t>& target_blob,
    const std::vector<uint8_t>& untouched_blob,
    size_t min_power_of_two_size = 0x20000u) {
    uint32_t unmapped_count = 0;
    for (const auto& [fid, _] : overlays) {
        unmapped_count = std::max(unmapped_count, fid + 1u);
    }

    // FNT with 2 directories: 0xF000 (root -> root.bin + dir `data`) and 0xF001 (`data/` -> target.bin, untouched.bin)
    // root_fid = unmapped_count; data/ first_fid = unmapped_count + 1.
    std::vector<uint8_t> root_sub;
    const std::string root_name = "root.bin";
    root_sub.push_back(static_cast<uint8_t>(root_name.size()));
    root_sub.insert(root_sub.end(), root_name.begin(), root_name.end());
    const std::string data_dir_name = "data";
    root_sub.push_back(static_cast<uint8_t>(0x80u | data_dir_name.size()));
    root_sub.insert(root_sub.end(), data_dir_name.begin(), data_dir_name.end());
    root_sub.push_back(0x01u);  // 0xF001 LE
    root_sub.push_back(0xF0u);
    root_sub.push_back(0x00u);  // end of root dir

    std::vector<uint8_t> data_sub;
    const std::string target_name = "target.bin";
    data_sub.push_back(static_cast<uint8_t>(target_name.size()));
    data_sub.insert(data_sub.end(), target_name.begin(), target_name.end());
    const std::string untouched_name = "untouched.bin";
    data_sub.push_back(static_cast<uint8_t>(untouched_name.size()));
    data_sub.insert(data_sub.end(), untouched_name.begin(), untouched_name.end());
    data_sub.push_back(0x00u);

    const uint32_t dir_table_sz = 2u * 8u;
    const uint32_t root_sub_off = dir_table_sz;
    const uint32_t data_sub_off = root_sub_off + static_cast<uint32_t>(root_sub.size());

    std::vector<uint8_t> fnt(data_sub_off + data_sub.size(), 0);
    store32(fnt.data() + 0u, root_sub_off);
    store16(fnt.data() + 4u, static_cast<uint16_t>(unmapped_count));
    store16(fnt.data() + 6u, 2u);
    store32(fnt.data() + 8u, data_sub_off);
    store16(fnt.data() + 12u, static_cast<uint16_t>(unmapped_count + 1u));
    store16(fnt.data() + 14u, 0xF000u);
    std::memcpy(fnt.data() + root_sub_off, root_sub.data(), root_sub.size());
    std::memcpy(fnt.data() + data_sub_off, data_sub.data(), data_sub.size());
    while ((fnt.size() % 4u) != 0u) fnt.push_back(0x00u);

    const uint32_t total_fids = unmapped_count + 3u;
    std::vector<uint8_t> rom(0x8000u, 0x00u);
    std::memcpy(rom.data(), "SKY_MOD_TEST", 12);
    std::memcpy(rom.data() + 0x0Cu, "YKEA", 4);

    // Minimal ARM9 + ARM7 headers at 0x8000 / 0x8100 (before FNT/FAT)
    const uint32_t arm9_off = 0x8000u;
    const std::vector<uint8_t> arm9_stub = {0xFEu, 0xFFu, 0xFFu, 0xEAu};  // b .
    const uint32_t arm7_off = 0x8100u;
    const std::vector<uint8_t> arm7_stub = {0xFEu, 0xFFu, 0xFFu, 0xEAu};
    rom.resize(0x8200u, 0x00u);
    std::memcpy(rom.data() + arm9_off, arm9_stub.data(), arm9_stub.size());
    std::memcpy(rom.data() + arm7_off, arm7_stub.data(), arm7_stub.size());
    store32(rom.data() + 0x20u, arm9_off);
    store32(rom.data() + 0x24u, 0x02000000u);
    store32(rom.data() + 0x28u, 0x02000000u);
    store32(rom.data() + 0x2Cu, static_cast<uint32_t>(arm9_stub.size()));
    store32(rom.data() + 0x30u, arm7_off);
    store32(rom.data() + 0x34u, 0x02380000u);
    store32(rom.data() + 0x38u, 0x02380000u);
    store32(rom.data() + 0x3Cu, static_cast<uint32_t>(arm7_stub.size()));

    // Place unmapped overlay data before FNT/FAT just like retail DS ROMs.
    std::vector<std::pair<uint32_t, uint32_t>> fat_entries(total_fids, {0u, 0u});
    for (const auto& [fid, blob] : overlays) {
        while ((rom.size() % 4u) != 0u) rom.push_back(0x00u);
        uint32_t s = static_cast<uint32_t>(rom.size());
        rom.insert(rom.end(), blob.begin(), blob.end());
        uint32_t e = static_cast<uint32_t>(rom.size());
        fat_entries[fid] = {s, e};
    }

    while ((rom.size() % 4u) != 0u) rom.push_back(0x00u);
    const uint32_t fnt_off = static_cast<uint32_t>(rom.size());
    rom.insert(rom.end(), fnt.begin(), fnt.end());

    const uint32_t fat_off = static_cast<uint32_t>(rom.size());
    const uint32_t fat_sz = total_fids * 8u;
    rom.resize(fat_off + fat_sz, 0x00u);

    auto append_file = [&](uint32_t fid, const std::vector<uint8_t>& data) {
        while ((rom.size() % 4u) != 0u) rom.push_back(0x00u);
        uint32_t s = static_cast<uint32_t>(rom.size());
        rom.insert(rom.end(), data.begin(), data.end());
        uint32_t e = static_cast<uint32_t>(rom.size());
        fat_entries[fid] = {s, e};
    };

    append_file(unmapped_count, root_blob);
    append_file(unmapped_count + 1u, target_blob);
    append_file(unmapped_count + 2u, untouched_blob);

    for (uint32_t fid = 0; fid < total_fids; ++fid) {
        store32(rom.data() + fat_off + size_t{fid} * 8u, fat_entries[fid].first);
        store32(rom.data() + fat_off + size_t{fid} * 8u + 4u, fat_entries[fid].second);
    }

    const uint32_t used_sz = static_cast<uint32_t>(rom.size());
    size_t target_sz = std::max(rom.size(), min_power_of_two_size);
    size_t pow2_sz = 0x200u;
    while (pow2_sz < target_sz) pow2_sz <<= 1u;
    rom.resize(pow2_sz, 0xFFu);

    store32(rom.data() + 0x40u, fnt_off);
    store32(rom.data() + 0x44u, static_cast<uint32_t>(fnt.size()));
    store32(rom.data() + 0x48u, fat_off);
    store32(rom.data() + 0x4Cu, fat_sz);
    store32(rom.data() + 0x80u, used_sz);
    if (pow2_sz >= 0x20000u) {
        int bits = 0;
        for (size_t v = pow2_sz; v > 1u; v >>= 1u) ++bits;
        rom[0x14u] = static_cast<uint8_t>(bits - 17);
    }
    store16(rom.data() + 0x15Eu, nds_crc16(rom.data(), 0x15Eu));
    return rom;
}

std::vector<uint8_t> read_fid_bytes(const std::vector<uint8_t>& rom, uint32_t fid) {
    const uint32_t fat_off = read32(rom.data() + 0x48u);
    const uint32_t s = read32(rom.data() + fat_off + size_t{fid} * 8u);
    const uint32_t e = read32(rom.data() + fat_off + size_t{fid} * 8u + 4u);
    assert(s <= e && e <= rom.size());
    return std::vector<uint8_t>(rom.begin() + static_cast<std::ptrdiff_t>(s),
                                rom.begin() + static_cast<std::ptrdiff_t>(e));
}

void test_path_and_id_validation() {
    assert(is_valid_mod_id("sky_mod-01"));
    assert(!is_valid_mod_id(""));
    assert(!is_valid_mod_id("bad id"));
    assert(!is_valid_mod_id("mod/1"));

    std::string err;
    assert(validate_virtual_path("data/font/font.bin", &err));
    assert(validate_virtual_path("data/café.bin", &err));  // Latin-1 representable UTF-8
    assert(!validate_virtual_path("", &err));
    assert(!validate_virtual_path("/leading.bin", &err));
    assert(!validate_virtual_path("../escape.bin", &err));
    assert(!validate_virtual_path("data\\win.bin", &err));
    assert(!validate_virtual_path("C:/abs.bin", &err));
    assert(!validate_virtual_path("data/日本語.bin", &err));  // Non-Latin-1 rejected
    std::string long_name(128, 'a');
    assert(!validate_virtual_path(long_name, &err));
}

void test_manifest_mounting_precedence_overlays_and_power_of_two() {
    TempDir tmp("manifest");
    const std::vector<uint8_t> ov0 = {'O', 'V', '0', '0'};
    const std::vector<uint8_t> ov1 = {'O', 'V', '0', '1', '_', 'E', 'X'};
    const std::vector<uint8_t> root_orig = {'R', 'O', 'O', 'T'};
    const std::vector<uint8_t> target_orig = {'O', 'R', 'I', 'G'};
    const std::vector<uint8_t> untouched_orig = {'S', 'T', 'A', 'Y'};

    const std::vector<uint8_t> base_rom = make_synthetic_rom(
        {{0u, ov0}, {1u, ov1}}, root_orig, target_orig, untouched_orig, 0x20000u);

    // Mod A (prio 10) vs Mod Z (prio 10 -> higher ID wins ties), overriding target.bin and growing past 128 KiB boundary.
    const fs::path mod_a_dir = tmp.path / "mods" / "a_unicode_é";
    const fs::path mod_z_dir = tmp.path / "mods" / "z_winner";
    std::vector<uint8_t> mod_a_root(100000u, 0xAAu);  // forces patched ROM > 128 KiB -> expands to 256 KiB!
    std::vector<uint8_t> mod_a_target = {'M', 'O', 'D', '_', 'A'};
    std::vector<uint8_t> mod_z_target = {'Z', 'Z', 'Z', 'Z', 'Z', 'Z'};

    write_bytes(mod_a_dir / "romfs" / "root.bin", mod_a_root);
    write_bytes(mod_a_dir / "romfs" / "data" / "target.bin", mod_a_target);
    write_bytes(mod_z_dir / "romfs" / "data" / "target.bin", mod_z_target);

    const fs::path manifest_path = tmp.path / "active_mods.json";
    // Put z_winner FIRST in JSON array to prove deterministic sort by (priority, id).
    std::ostringstream json;
    json << "{\n"
         << "  \"version\": 1,\n"
         << "  \"enabled_mods\": [\n"
         << "    { \"id\": \"z_winner\", \"name\": \"Z Winner\", \"priority\": 10, \"folder\": \""
         << json_escape(path_utf8(mod_z_dir)) << "\", \"file_count\": 1 },\n"
         << "    { \"id\": \"a_mod\", \"name\": \"A Mod\", \"priority\": 10, \"folder\": \""
         << json_escape(path_utf8(mod_a_dir)) << "\", \"file_count\": 2 }\n"
         << "  ]\n"
         << "}\n";
    write_text(manifest_path, json.str());

    std::vector<uint8_t> patched = base_rom;
    ModApplySummary summary;
    std::string err;
    assert(apply_mods_from_manifest(patched, manifest_path, &summary, &err));

    assert(summary.layers_applied == 2);
    assert(summary.files_overridden == 2);
    assert(summary.conflicts.size() == 1);
    assert(summary.conflicts[0].virtual_path == "data/target.bin");
    assert(summary.conflicts[0].winner_id == "z_winner");
    assert((summary.conflicts[0].mod_chain == std::vector<std::string>{"a_mod", "z_winner"}));

    // Verify power-of-two expansion from 128 KiB -> 256 KiB and valid DS header metadata
    assert(patched.size() == 0x40000u);
    assert((patched.size() & (patched.size() - 1u)) == 0u);
    assert(patched[0x14u] == 1u);  // 128 KiB << 1 == 256 KiB
    assert(read32(patched.data() + 0x80u) == summary.patched_used_rom_size);
    assert(summary.patched_used_rom_size > 0x20000u && summary.patched_used_rom_size <= 0x40000u);
    assert(nds_crc16(reinterpret_cast<const uint8_t*>("123456789"), 9) == 0x4B37u);
    assert(read16(patched.data() + 0x15Eu) == nds_crc16(patched.data(), 0x15Eu));

    // Verify FNT file IDs (0,1 = overlays; 2 = root.bin; 3 = target.bin; 4 = untouched.bin) preserved
    assert(read_fid_bytes(patched, 0u) == ov0);
    assert(read_fid_bytes(patched, 1u) == ov1);
    assert(read_fid_bytes(patched, 2u) == mod_a_root);
    assert(read_fid_bytes(patched, 3u) == mod_z_target);
    assert(read_fid_bytes(patched, 4u) == untouched_orig);

    // Empty manifest leaves ROM byte-for-byte identical
    const fs::path empty_manifest = tmp.path / "empty_mods.json";
    write_text(empty_manifest, "{\"version\": 1, \"enabled_mods\": []}\n");
    std::vector<uint8_t> unchanged = base_rom;
    ModApplySummary empty_summary;
    assert(apply_mods_from_manifest(unchanged, empty_manifest, &empty_summary, &err));
    assert(unchanged == base_rom);
    assert(empty_summary.files_overridden == 0);
}

void test_directory_discovery_toml_rules() {
    TempDir tmp("modsdir");
    const std::vector<uint8_t> base_rom = make_synthetic_rom(
        {{0u, {'O', 'V'}}}, {'R'}, {'B', 'A', 'S', 'E'}, {'U'});

    const fs::path mods_dir = tmp.path / "mods";
    fs::create_directories(mods_dir / "ignored_notes");
    write_text(mods_dir / "ignored_notes" / "mod.toml", "id = \"bad id\"\n");

    write_text(mods_dir / "m1" / "mod.toml",
               "id = \"low\" # inline comment\npriority = 5\nenabled = true\n[extra]\nid = \"wrong\"\n");
    write_bytes(mods_dir / "m1" / "romfs" / "data" / "target.bin", {'L', 'O'});

    write_text(mods_dir / "m2" / "mod.toml",
               "id = \"high\"\npriority = 1_000\nextra.setting = \"x\"\n\"custom=setting\" = \"x\"\nenabled = true\n");
    write_bytes(mods_dir / "m2" / "romfs" / "data" / "target.bin", {'H', 'I', 'G', 'H', '!'});

    write_text(mods_dir / "m3" / "mod.toml",
               "id = \"disabled_layer\"\npriority = 9_999\nenabled = false\n");
    write_bytes(mods_dir / "m3" / "romfs" / "data" / "target.bin", {'N', 'O'});

    write_text(mods_dir / "m4" / "mod.toml",
               "id = \"disabled_quoted_double\"\npriority = 99999\n\"enabled\" = false\n");
    write_bytes(mods_dir / "m4" / "romfs" / "data" / "target.bin", {'N', 'O', '2'});

    write_text(mods_dir / "m5" / "mod.toml",
               "id = \"disabled_quoted_single\"\npriority = 99999\n'enabled' = false\n");
    write_bytes(mods_dir / "m5" / "romfs" / "data" / "target.bin", {'N', 'O', '3'});

    std::vector<uint8_t> rom = base_rom;
    ModApplySummary summary;
    std::string err;
    assert(apply_mods_from_directory(rom, mods_dir, &summary, &err));
    assert(summary.layers_applied == 2);
    assert(read_fid_bytes(rom, 2u) == (std::vector<uint8_t>{'H', 'I', 'G', 'H', '!'}));
}

void test_fail_closed_and_strong_error_safety() {
    TempDir tmp("errors");
    const std::vector<uint8_t> base_rom = make_synthetic_rom(
        {}, {'R'}, {'B', 'A', 'S', 'E'}, {'U'});

    std::string err;
    ModApplySummary summary;

    // 1. Adding new NitroFS path rejected in strict_existing_only mode without mutating rom
    {
        const fs::path add_dir = tmp.path / "adder";
        write_bytes(add_dir / "romfs" / "data" / "new_file.bin", {1, 2, 3});
        std::vector<uint8_t> rom = base_rom;
        ModLayerSpec layer{"adder", "Adder", 10, add_dir};
        assert(!apply_nitrofs_mod_layers(rom, {layer}, &summary, &err, true));
        assert(rom == base_rom);
    }

    // 2. Duplicate mod IDs rejected
    {
        const fs::path d1 = tmp.path / "d1";
        const fs::path d2 = tmp.path / "d2";
        write_bytes(d1 / "romfs" / "data" / "target.bin", {1});
        write_bytes(d2 / "romfs" / "data" / "target.bin", {2});
        const fs::path dup_manifest = tmp.path / "dup.json";
        write_text(dup_manifest,
                   "{\"version\": 1, \"enabled_mods\": ["
                   "{\"id\": \"same\", \"priority\": 1, \"folder\": \"" + json_escape(path_utf8(d1)) + "\"},"
                   "{\"id\": \"same\", \"priority\": 2, \"folder\": \"" + json_escape(path_utf8(d2)) + "\"}"
                   "]}");
        std::vector<uint8_t> rom = base_rom;
        assert(!apply_mods_from_manifest(rom, dup_manifest, &summary, &err));
        assert(rom == base_rom);
    }

    // 3. Invalid manifest JSON / duplicate keys / wrong version / non-object
    for (const char* bad_json : {
             "{bad json",
             "{\"version\": 1, \"version\": 1, \"enabled_mods\": []}",
             "{\"version\": 2, \"enabled_mods\": []}",
             "{\"version\": true, \"enabled_mods\": []}",
             "[]",
         }) {
        const fs::path bad_p = tmp.path / "bad.json";
        write_text(bad_p, bad_json);
        std::vector<ModLayerSpec> out;
        assert(!load_active_mods_manifest(bad_p, &out, &err));
    }

    // 3b. Escaped Unicode \u00E9 folder path (matches System.Text.Json output)
    {
        const fs::path escaped_mod = tmp.path / fs::path(u8"Jos\u00E9 Sky Data") / "mod_u";
        write_bytes(escaped_mod / "romfs" / "data" / "target.bin", {'U', 'N', 'I', 'C'});
        const fs::path escaped_manifest = tmp.path / "escaped.json";
        const std::string raw_utf8 = path_utf8(escaped_mod);
        const auto pos = raw_utf8.find("Jos\xC3\xA9");
        assert(pos != std::string::npos);
        const std::string with_escape =
            json_escape(raw_utf8.substr(0, pos + 3)) + "\\u00E9" +
            json_escape(raw_utf8.substr(pos + 5));
        write_text(escaped_manifest,
                   "{\"version\": 1, \"enabled_mods\": ["
                   "{\"id\": \"mod_u\", \"priority\": 10, \"folder\": \"" + with_escape + "\"}"
                   "]}");
        std::vector<uint8_t> rom = base_rom;
        assert(apply_mods_from_manifest(rom, escaped_manifest, &summary, &err));
        assert(read_fid_bytes(rom, 1u) == (std::vector<uint8_t>{'U', 'N', 'I', 'C'}));
    }

    // 3c. Invalid dotted TOML keys rejected (including dotted keys rooted at scalar metadata fields)
    for (const char* bad_toml : {
             "id = \"bad_dot_lead\"\n.bad = 1\n",
             "id = \"bad_dot_trail\"\nbad. = 1\n",
             "id = \"bad_dot_double\"\na..b = 1\n",
             "id = \"bad_dot_scalar\"\nenabled.extra = false\n",
         }) {
        const fs::path bad_mods = tmp.path / "bad_toml_mods";
        std::error_code ec;
        fs::remove_all(bad_mods, ec);
        write_text(bad_mods / "m_bad" / "mod.toml", bad_toml);
        write_bytes(bad_mods / "m_bad" / "romfs" / "data" / "target.bin", {1});
        std::vector<ModLayerSpec> out;
        assert(!discover_mods_in_directory(bad_mods, &out, &err));
    }
#if !defined(_WIN32)
    {
        const fs::path outside = tmp.path / "outside.bin";
        write_bytes(outside, {9, 9, 9});
        const fs::path sym_mod = tmp.path / "sym_mod";
        fs::create_directories(sym_mod / "romfs" / "data");
        std::error_code ec;
        fs::create_symlink(outside, sym_mod / "romfs" / "data" / "target.bin", ec);
        if (!ec) {
            std::vector<uint8_t> rom = base_rom;
            ModLayerSpec layer{"sym_mod", "Sym", 10, sym_mod};
            assert(!apply_nitrofs_mod_layers(rom, {layer}, &summary, &err, true));
            assert(rom == base_rom);
        }
    }
#endif

    // 5. Truncated / corrupt FNT/FAT rejected
    {
        std::vector<uint8_t> tiny = {0x00, 0x01};
        std::vector<ModLayerSpec> none;
        assert(!apply_nitrofs_mod_layers(tiny, none, &summary, &err, true));

        // Valid full header whose FAT entry extends beyond the buffer
        std::vector<uint8_t> bad_fat_rom = base_rom;
        const uint32_t fat_off = read32(bad_fat_rom.data() + 0x48u);
        store32(bad_fat_rom.data() + fat_off + 4u, static_cast<uint32_t>(bad_fat_rom.size() + 64u));
        const std::vector<uint8_t> expected_unchanged = bad_fat_rom;
        assert(!apply_nitrofs_mod_layers(bad_fat_rom, none, &summary, &err, true));
        assert(bad_fat_rom == expected_unchanged);
    }
}

}  // namespace

int main() {
    test_path_and_id_validation();
    test_manifest_mounting_precedence_overlays_and_power_of_two();
    test_directory_discovery_toml_rules();
    test_fail_closed_and_strong_error_safety();
    std::cout << "ALL NITROFS RUNTIME TESTS PASSED" << std::endl;
    return 0;
}
