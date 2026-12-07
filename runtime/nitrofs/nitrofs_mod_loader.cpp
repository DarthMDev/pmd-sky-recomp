#include "nitrofs_mod_loader.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <cctype>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <limits>
#include <map>
#include <set>
#include <unordered_map>
#include <unordered_set>

#if !defined(_WIN32)
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace skyrecomp::nitrofs {
namespace {

constexpr size_t kMaxManifestBytes = 16u * 1024u * 1024u;
constexpr size_t kMaxTomlBytes = 1024u * 1024u;
constexpr size_t kMaxRomSizeBytes = 512ull * 1024ull * 1024ull;  // 512 MiB
constexpr int kMaxJsonDepth = 32;
constexpr uint16_t kMaxFntDirs = 4096;

bool set_error(std::string* error, const std::string& message) {
    if (error) *error = message;
    return false;
}

uint16_t load_le16(const uint8_t* p) {
    return static_cast<uint16_t>(uint16_t{p[0]} | (uint16_t{p[1]} << 8));
}

uint32_t load_le32(const uint8_t* p) {
    return uint32_t{p[0]} | (uint32_t{p[1]} << 8) | (uint32_t{p[2]} << 16) |
           (uint32_t{p[3]} << 24);
}

void store_le16(uint8_t* p, uint16_t v) {
    p[0] = static_cast<uint8_t>(v & 0xFFu);
    p[1] = static_cast<uint8_t>((v >> 8) & 0xFFu);
}

void store_le32(uint8_t* p, uint32_t v) {
    p[0] = static_cast<uint8_t>(v & 0xFFu);
    p[1] = static_cast<uint8_t>((v >> 8) & 0xFFu);
    p[2] = static_cast<uint8_t>((v >> 16) & 0xFFu);
    p[3] = static_cast<uint8_t>((v >> 24) & 0xFFu);
}

std::string path_to_utf8(const std::filesystem::path& p) {
    const std::u8string u8 = p.u8string();
    return std::string(reinterpret_cast<const char*>(u8.data()), u8.size());
}

std::filesystem::path utf8_to_path(std::string_view sv) {
    std::u8string u8(sv.size(), u'\0');
    for (size_t i = 0; i < sv.size(); ++i) {
        u8[i] = static_cast<char8_t>(static_cast<uint8_t>(sv[i]));
    }
    return std::filesystem::path(u8);
}

bool decode_next_utf8_codepoint(std::string_view input, size_t& pos, uint32_t& out_cp) {
    if (pos >= input.size()) return false;
    const uint8_t b0 = static_cast<uint8_t>(input[pos]);
    if (b0 < 0x80u) {
        out_cp = b0;
        pos += 1;
        return true;
    }
    if ((b0 & 0xE0u) == 0xC0u) {
        if (pos + 1 >= input.size()) return false;
        const uint8_t b1 = static_cast<uint8_t>(input[pos + 1]);
        if ((b1 & 0xC0u) != 0x80u) return false;
        const uint32_t cp = ((uint32_t{b0 & 0x1Fu}) << 6) | uint32_t{b1 & 0x3Fu};
        if (cp < 0x80u) return false;  // Overlong
        out_cp = cp;
        pos += 2;
        return true;
    }
    if ((b0 & 0xF0u) == 0xE0u) {
        if (pos + 2 >= input.size()) return false;
        const uint8_t b1 = static_cast<uint8_t>(input[pos + 1]);
        const uint8_t b2 = static_cast<uint8_t>(input[pos + 2]);
        if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u) return false;
        const uint32_t cp = (uint32_t{b0 & 0x0Fu} << 12) |
                            (uint32_t{b1 & 0x3Fu} << 6) |
                            uint32_t{b2 & 0x3Fu};
        if (cp < 0x800u || (cp >= 0xD800u && cp <= 0xDFFFu)) return false;
        out_cp = cp;
        pos += 3;
        return true;
    }
    if ((b0 & 0xF8u) == 0xF0u) {
        if (pos + 3 >= input.size()) return false;
        const uint8_t b1 = static_cast<uint8_t>(input[pos + 1]);
        const uint8_t b2 = static_cast<uint8_t>(input[pos + 2]);
        const uint8_t b3 = static_cast<uint8_t>(input[pos + 3]);
        if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u || (b3 & 0xC0u) != 0x80u)
            return false;
        const uint32_t cp = (uint32_t{b0 & 0x07u} << 18) |
                            (uint32_t{b1 & 0x3Fu} << 12) |
                            (uint32_t{b2 & 0x3Fu} << 6) |
                            uint32_t{b3 & 0x3Fu};
        if (cp < 0x10000u || cp > 0x10FFFFu) return false;
        out_cp = cp;
        pos += 4;
        return true;
    }
    return false;
}

void append_utf8_codepoint(uint32_t cp, std::string& out) {
    if (cp <= 0x7Fu) {
        out.push_back(static_cast<char>(cp));
    } else if (cp <= 0x7FFu) {
        out.push_back(static_cast<char>(0xC0u | ((cp >> 6) & 0x1Fu)));
        out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
    } else if (cp <= 0xFFFFu) {
        out.push_back(static_cast<char>(0xE0u | ((cp >> 12) & 0x0Fu)));
        out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
    } else {
        out.push_back(static_cast<char>(0xF0u | ((cp >> 18) & 0x07u)));
        out.push_back(static_cast<char>(0x80u | ((cp >> 12) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
    }
}

bool utf8_to_latin1(std::string_view utf8, std::string* out_latin1, std::string* error) {
    if (!validate_virtual_path(utf8, error)) return false;
    std::string result;
    result.reserve(utf8.size());
    size_t pos = 0;
    while (pos < utf8.size()) {
        uint32_t cp = 0;
        if (!decode_next_utf8_codepoint(utf8, pos, cp) || cp > 0xFFu) {
            return set_error(error, "NitroFS path is not representable in the FNT: '" + std::string(utf8) + "'");
        }
        result.push_back(static_cast<char>(cp));
    }
    if (out_latin1) *out_latin1 = std::move(result);
    return true;
}

std::string latin1_to_utf8(std::string_view latin1) {
    std::string out;
    out.reserve(latin1.size());
    for (uint8_t c : latin1) {
        append_utf8_codepoint(c, out);
    }
    return out;
}

#if !defined(_WIN32)
bool read_fd_bounded(int fd,
                     const std::string& label,
                     size_t max_bytes,
                     std::vector<uint8_t>* out,
                     std::string* error) {
    struct stat sb {};
    if (::fstat(fd, &sb) != 0) {
        return set_error(error, "Cannot stat opened file '" + label + "': " + std::strerror(errno));
    }
    if (!S_ISREG(sb.st_mode)) {
        return set_error(error, "Expected regular file at '" + label + "'");
    }
    if (sb.st_size < 0 || static_cast<uint64_t>(sb.st_size) > max_bytes) {
        return set_error(error, "File exceeds size limit (" + std::to_string(max_bytes) +
                                " bytes): '" + label + "'");
    }
    const size_t file_sz = static_cast<size_t>(sb.st_size);
    out->resize(file_sz);
    size_t offset = 0;
    while (offset < file_sz) {
        const ssize_t n = ::read(fd, out->data() + offset, file_sz - offset);
        if (n < 0) {
            if (errno == EINTR) continue;
            return set_error(error, "Failed to read '" + label + "': " + std::strerror(errno));
        }
        if (n == 0) break;
        offset += static_cast<size_t>(n);
    }
    if (offset != file_sz) {
        return set_error(error, "Failed to read complete contents of '" + label + "'");
    }
    return true;
}
#endif

bool read_regular_file_nofollow(const std::filesystem::path& path,
                              size_t max_bytes,
                              std::vector<uint8_t>* out,
                              std::string* error) {
    std::error_code ec;
    const auto st = std::filesystem::symlink_status(path, ec);
    if (ec) {
        return set_error(error, "Cannot stat '" + path_to_utf8(path) + "': " + ec.message());
    }
    if (std::filesystem::is_symlink(st)) {
        return set_error(error, "Refusing to follow symlink: '" + path_to_utf8(path) + "'");
    }
    if (!std::filesystem::is_regular_file(st)) {
        return set_error(error, "Expected regular file at '" + path_to_utf8(path) + "'");
    }

#if !defined(_WIN32)
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) {
        return set_error(error, "Failed to open '" + path_to_utf8(path) + "': " + std::strerror(errno));
    }
    const bool ok = read_fd_bounded(fd, path_to_utf8(path), max_bytes, out, error);
    ::close(fd);
    return ok;
#else
    const auto file_sz = std::filesystem::file_size(path, ec);
    if (ec) {
        return set_error(error, "Cannot query size of '" + path_to_utf8(path) + "': " + ec.message());
    }
    if (file_sz > max_bytes) {
        return set_error(error, "File exceeds size limit (" + std::to_string(max_bytes) +
                                " bytes): '" + path_to_utf8(path) + "'");
    }

    std::ifstream ifs(path, std::ios::binary);
    if (!ifs) {
        return set_error(error, "Failed to open '" + path_to_utf8(path) + "'");
    }
    out->resize(static_cast<size_t>(file_sz));
    if (file_sz > 0) {
        ifs.read(reinterpret_cast<char*>(out->data()), static_cast<std::streamsize>(file_sz));
        if (!ifs || static_cast<size_t>(ifs.gcount()) != static_cast<size_t>(file_sz)) {
            return set_error(error, "Failed to read complete contents of '" + path_to_utf8(path) + "'");
        }
    }
    return true;
#endif
}

bool read_file_bounded(const std::filesystem::path& path,
                       size_t max_bytes,
                       std::vector<uint8_t>* out,
                       std::string* error) {
    return read_regular_file_nofollow(path, max_bytes, out, error);
}

bool read_layer_file_contained(const std::filesystem::path& layer_folder,
                               const std::filesystem::path& rel_romfs_path,
                               size_t max_bytes,
                               std::vector<uint8_t>* out,
                               std::string* error) {
    std::error_code ec;
    const std::filesystem::path romfs_dir = layer_folder / "romfs";
    const auto romfs_st = std::filesystem::symlink_status(romfs_dir, ec);
    if (ec || std::filesystem::is_symlink(romfs_st) || !std::filesystem::is_directory(romfs_st)) {
        return set_error(error, "Mod romfs is missing, invalid, or a symlink: '" +
                                path_to_utf8(romfs_dir) + "'");
    }

#if !defined(_WIN32)
    std::vector<std::string> parts;
    for (const auto& part : rel_romfs_path) {
        const std::string p = path_to_utf8(part);
        if (p.empty() || p == "." || p == "..") {
            return set_error(error, "Invalid relative path component in mod layer");
        }
        parts.push_back(p);
    }
    if (parts.empty()) {
        return set_error(error, "Empty relative path in mod layer");
    }

    int dir_fd = ::open(romfs_dir.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    if (dir_fd < 0) {
        return set_error(error, "Cannot open mod romfs directory '" + path_to_utf8(romfs_dir) +
                                "': " + std::strerror(errno));
    }
    for (size_t i = 0; i + 1 < parts.size(); ++i) {
        const int next_fd = ::openat(dir_fd, parts[i].c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
        ::close(dir_fd);
        if (next_fd < 0) {
            return set_error(error, "Cannot traverse mod directory '" + parts[i] +
                                    "': " + std::strerror(errno));
        }
        dir_fd = next_fd;
    }
    const int file_fd = ::openat(dir_fd, parts.back().c_str(), O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    ::close(dir_fd);
    if (file_fd < 0) {
        const int err_no = errno;
        if (err_no == ELOOP) {
            return set_error(error, "Symlinks are not allowed in mod layers: '" +
                                    path_to_utf8(rel_romfs_path) + "'");
        }
        return set_error(error, "Failed to open '" + path_to_utf8(rel_romfs_path) +
                                "': " + std::strerror(err_no));
    }
    const bool ok = read_fd_bounded(file_fd, path_to_utf8(rel_romfs_path), max_bytes, out, error);
    ::close(file_fd);
    return ok;
#else
    std::filesystem::path cur = romfs_dir;
    for (const auto& part : rel_romfs_path) {
        if (part.empty() || part == "." || part == "..") {
            return set_error(error, "Invalid relative path component in mod layer");
        }
        cur /= part;
        const auto st = std::filesystem::symlink_status(cur, ec);
        if (ec) {
            return set_error(error, "Cannot stat '" + path_to_utf8(cur) + "': " + ec.message());
        }
        if (std::filesystem::is_symlink(st)) {
            return set_error(error, "Symlinks are not allowed in mod layers: '" + path_to_utf8(cur) + "'");
        }
    }
    return read_regular_file_nofollow(cur, max_bytes, out, error);
#endif
}

// ── Strict RFC-8259 JSON parser (for active_mods.json) ──────────────────────

struct JsonValue {
    enum class Kind { Null, Bool, Int, Double, String, Array, Object };
    Kind kind = Kind::Null;
    bool bool_val = false;
    int64_t int_val = 0;
    double double_val = 0.0;
    std::string str_val;
    std::vector<JsonValue> array_val;
    std::vector<std::string> object_keys;
    std::vector<JsonValue> object_vals;

    const JsonValue* find(std::string_view key) const {
        if (kind != Kind::Object) return nullptr;
        for (size_t i = 0; i < object_keys.size(); ++i) {
            if (object_keys[i] == key) return &object_vals[i];
        }
        return nullptr;
    }
};

class JsonParser {
public:
    explicit JsonParser(std::string_view text) : _s(text) {}

    bool parse(JsonValue& out, std::string* error) {
        skip_ws();
        if (!parse_value(out, 0, error)) return false;
        skip_ws();
        if (_pos != _s.size()) {
            return set_error(error, "Unexpected trailing content in active_mods.json");
        }
        return true;
    }

private:
    std::string_view _s;
    size_t _pos = 0;

    void skip_ws() {
        while (_pos < _s.size()) {
            char c = _s[_pos];
            if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
                ++_pos;
            } else {
                break;
            }
        }
    }

    bool parse_hex4(uint16_t& out) {
        if (_pos + 4 > _s.size()) return false;
        uint16_t val = 0;
        for (int i = 0; i < 4; ++i) {
            char c = _s[_pos + i];
            uint16_t digit = 0;
            if (c >= '0' && c <= '9') digit = static_cast<uint16_t>(c - '0');
            else if (c >= 'a' && c <= 'f') digit = static_cast<uint16_t>(10 + (c - 'a'));
            else if (c >= 'A' && c <= 'F') digit = static_cast<uint16_t>(10 + (c - 'A'));
            else return false;
            val = static_cast<uint16_t>((val << 4) | digit);
        }
        _pos += 4;
        out = val;
        return true;
    }

    bool parse_string(std::string& out, std::string* error) {
        if (_pos >= _s.size() || _s[_pos] != '"') {
            return set_error(error, "Expected JSON string");
        }
        ++_pos;
        out.clear();
        while (_pos < _s.size()) {
            const uint8_t ch = static_cast<uint8_t>(_s[_pos]);
            if (ch == '"') {
                ++_pos;
                return true;
            }
            if (ch < 0x20u) {
                return set_error(error, "Unescaped control character in JSON string");
            }
            if (ch == '\\') {
                ++_pos;
                if (_pos >= _s.size()) {
                    return set_error(error, "Unterminated escape in JSON string");
                }
                char esc = _s[_pos++];
                switch (esc) {
                    case '"': out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/': out.push_back('/'); break;
                    case 'b': out.push_back('\b'); break;
                    case 'f': out.push_back('\f'); break;
                    case 'n': out.push_back('\n'); break;
                    case 'r': out.push_back('\r'); break;
                    case 't': out.push_back('\t'); break;
                    case 'u': {
                        uint16_t u1 = 0;
                        if (!parse_hex4(u1)) {
                            return set_error(error, "Invalid \\uXXXX escape in JSON string");
                        }
                        if (u1 >= 0xD800u && u1 <= 0xDBFFu) {
                            if (_pos + 2 > _s.size() || _s[_pos] != '\\' || _s[_pos + 1] != 'u') {
                                return set_error(error, "Lone high surrogate in JSON string");
                            }
                            _pos += 2;
                            uint16_t u2 = 0;
                            if (!parse_hex4(u2) || u2 < 0xDC00u || u2 > 0xDFFFu) {
                                return set_error(error, "Invalid low surrogate in JSON string");
                            }
                            const uint32_t cp =
                                0x10000u + ((uint32_t{u1 - 0xD800u} << 10) | uint32_t{u2 - 0xDC00u});
                            append_utf8_codepoint(cp, out);
                        } else if (u1 >= 0xDC00u && u1 <= 0xDFFFu) {
                            return set_error(error, "Unexpected low surrogate in JSON string");
                        } else {
                            append_utf8_codepoint(u1, out);
                        }
                        break;
                    }
                    default:
                        return set_error(error, "Invalid escape sequence in JSON string");
                }
            } else {
                uint32_t cp = 0;
                size_t before = _pos;
                if (!decode_next_utf8_codepoint(_s, _pos, cp)) {
                    return set_error(error, "Invalid UTF-8 byte sequence in JSON string");
                }
                out.append(_s.substr(before, _pos - before));
            }
        }
        return set_error(error, "Unterminated JSON string");
    }

    bool parse_number(JsonValue& out, std::string* error) {
        const size_t start = _pos;
        if (_pos < _s.size() && _s[_pos] == '-') ++_pos;
        if (_pos >= _s.size() || !std::isdigit(static_cast<unsigned char>(_s[_pos]))) {
            return set_error(error, "Invalid JSON number");
        }
        if (_s[_pos] == '0') {
            ++_pos;
            if (_pos < _s.size() && std::isdigit(static_cast<unsigned char>(_s[_pos]))) {
                return set_error(error, "Leading zeros are invalid in JSON numbers");
            }
        } else {
            while (_pos < _s.size() && std::isdigit(static_cast<unsigned char>(_s[_pos]))) {
                ++_pos;
            }
        }
        bool is_float = false;
        if (_pos < _s.size() && _s[_pos] == '.') {
            is_float = true;
            ++_pos;
            if (_pos >= _s.size() || !std::isdigit(static_cast<unsigned char>(_s[_pos]))) {
                return set_error(error, "Invalid JSON fractional number");
            }
            while (_pos < _s.size() && std::isdigit(static_cast<unsigned char>(_s[_pos]))) {
                ++_pos;
            }
        }
        if (_pos < _s.size() && (_s[_pos] == 'e' || _s[_pos] == 'E')) {
            is_float = true;
            ++_pos;
            if (_pos < _s.size() && (_s[_pos] == '+' || _s[_pos] == '-')) ++_pos;
            if (_pos >= _s.size() || !std::isdigit(static_cast<unsigned char>(_s[_pos]))) {
                return set_error(error, "Invalid JSON exponent");
            }
            while (_pos < _s.size() && std::isdigit(static_cast<unsigned char>(_s[_pos]))) {
                ++_pos;
            }
        }

        const std::string token(_s.substr(start, _pos - start));
        if (!is_float) {
            errno = 0;
            char* endptr = nullptr;
            long long parsed = std::strtoll(token.c_str(), &endptr, 10);
            if (errno == 0 && endptr == token.c_str() + token.size()) {
                out.kind = JsonValue::Kind::Int;
                out.int_val = static_cast<int64_t>(parsed);
                return true;
            }
        }
        errno = 0;
        char* endptr = nullptr;
        double parsed_double = std::strtod(token.c_str(), &endptr);
        if (errno != 0 || endptr != token.c_str() + token.size()) {
            return set_error(error, "Out-of-range JSON number");
        }
        out.kind = JsonValue::Kind::Double;
        out.double_val = parsed_double;
        return true;
    }

    bool parse_value(JsonValue& out, int depth, std::string* error) {
        if (depth > kMaxJsonDepth) {
            return set_error(error, "JSON nesting depth exceeds limit");
        }
        skip_ws();
        if (_pos >= _s.size()) {
            return set_error(error, "Unexpected end of JSON");
        }
        char c = _s[_pos];
        if (c == '"') {
            out.kind = JsonValue::Kind::String;
            return parse_string(out.str_val, error);
        }
        if (c == '{') {
            ++_pos;
            out.kind = JsonValue::Kind::Object;
            skip_ws();
            if (_pos < _s.size() && _s[_pos] == '}') {
                ++_pos;
                return true;
            }
            std::unordered_set<std::string> seen_keys;
            while (true) {
                skip_ws();
                std::string key;
                if (!parse_string(key, error)) return false;
                if (!seen_keys.insert(key).second) {
                    return set_error(error, "Duplicate JSON object key: '" + key + "'");
                }
                skip_ws();
                if (_pos >= _s.size() || _s[_pos] != ':') {
                    return set_error(error, "Expected ':' after JSON object key");
                }
                ++_pos;
                JsonValue val;
                if (!parse_value(val, depth + 1, error)) return false;
                out.object_keys.push_back(std::move(key));
                out.object_vals.push_back(std::move(val));
                skip_ws();
                if (_pos >= _s.size()) {
                    return set_error(error, "Unterminated JSON object");
                }
                if (_s[_pos] == '}') {
                    ++_pos;
                    return true;
                }
                if (_s[_pos] != ',') {
                    return set_error(error, "Expected ',' or '}' in JSON object");
                }
                ++_pos;
            }
        }
        if (c == '[') {
            ++_pos;
            out.kind = JsonValue::Kind::Array;
            skip_ws();
            if (_pos < _s.size() && _s[_pos] == ']') {
                ++_pos;
                return true;
            }
            while (true) {
                JsonValue elem;
                if (!parse_value(elem, depth + 1, error)) return false;
                out.array_val.push_back(std::move(elem));
                skip_ws();
                if (_pos >= _s.size()) {
                    return set_error(error, "Unterminated JSON array");
                }
                if (_s[_pos] == ']') {
                    ++_pos;
                    return true;
                }
                if (_s[_pos] != ',') {
                    return set_error(error, "Expected ',' or ']' in JSON array");
                }
                ++_pos;
            }
        }
        if (c == 't' && _s.substr(_pos, 4) == "true") {
            _pos += 4;
            out.kind = JsonValue::Kind::Bool;
            out.bool_val = true;
            return true;
        }
        if (c == 'f' && _s.substr(_pos, 5) == "false") {
            _pos += 5;
            out.kind = JsonValue::Kind::Bool;
            out.bool_val = false;
            return true;
        }
        if (c == 'n' && _s.substr(_pos, 4) == "null") {
            _pos += 4;
            out.kind = JsonValue::Kind::Null;
            return true;
        }
        if (c == '-' || std::isdigit(static_cast<unsigned char>(c))) {
            return parse_number(out, error);
        }
        return set_error(error, "Invalid token in active_mods.json");
    }
};

// ── Strict mod.toml subset parser (matches sky_mod_packer.py & ModManagerService.cs) ──

std::string_view trim_ascii(std::string_view sv) {
    while (!sv.empty() && std::isspace(static_cast<unsigned char>(sv.front())))
        sv.remove_prefix(1);
    while (!sv.empty() && std::isspace(static_cast<unsigned char>(sv.back())))
        sv.remove_suffix(1);
    return sv;
}

std::string strip_toml_comment(std::string_view line) {
    bool in_double = false;
    bool in_single = false;
    for (size_t i = 0; i < line.size(); ++i) {
        char c = line[i];
        if (c == '\\' && in_double && i + 1 < line.size()) {
            ++i;
            continue;
        }
        if (c == '"' && !in_single) {
            in_double = !in_double;
        } else if (c == '\'' && !in_double) {
            in_single = !in_single;
        } else if (c == '#' && !in_double && !in_single) {
            return std::string(line.substr(0, i));
        }
    }
    return std::string(line);
}

bool unquote_toml_string(std::string_view raw,
                         const std::string& toml_path,
                         std::string_view key,
                         std::string& out,
                         std::string* error) {
    if (raw.size() >= 2 && raw.front() == '"' && raw.back() == '"') {
        out.clear();
        const std::string_view inner = raw.substr(1, raw.size() - 2);
        for (size_t i = 0; i < inner.size(); ++i) {
            if (inner[i] == '\\' && i + 1 < inner.size()) {
                char esc = inner[++i];
                switch (esc) {
                    case '"': out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case 'n': out.push_back('\n'); break;
                    case 'r': out.push_back('\r'); break;
                    case 't': out.push_back('\t'); break;
                    default:
                        out.push_back('\\');
                        out.push_back(esc);
                        break;
                }
            } else {
                out.push_back(inner[i]);
            }
        }
        return true;
    }
    if (raw.size() >= 2 && raw.front() == '\'' && raw.back() == '\'') {
        out = std::string(raw.substr(1, raw.size() - 2));
        return true;
    }
    return set_error(error, "Invalid string value for '" + std::string(key) +
                            "' in " + toml_path);
}

bool parse_toml_int(std::string_view raw,
                    const std::string& toml_path,
                    int& out,
                    std::string* error) {
    std::string_view unquoted = raw;
    if (raw.size() >= 2 &&
        ((raw.front() == '"' && raw.back() == '"') ||
         (raw.front() == '\'' && raw.back() == '\''))) {
        unquoted = trim_ascii(raw.substr(1, raw.size() - 2));
    }
    if (unquoted.empty() || unquoted == "true" || unquoted == "false") {
        return set_error(error, "Invalid mod priority in " + toml_path);
    }

    std::string normalized;
    normalized.reserve(unquoted.size());
    for (size_t i = 0; i < unquoted.size(); ++i) {
        const char c = unquoted[i];
        if (c == '_') {
            if (i == 0 || i + 1 >= unquoted.size() ||
                !std::isdigit(static_cast<unsigned char>(unquoted[i - 1])) ||
                !std::isdigit(static_cast<unsigned char>(unquoted[i + 1]))) {
                return set_error(error, "Invalid mod priority in " + toml_path + ": " + std::string(unquoted));
            }
            continue;
        }
        normalized.push_back(c);
    }

    errno = 0;
    char* endptr = nullptr;
    long long val = std::strtoll(normalized.c_str(), &endptr, 10);
    if (errno != 0 || endptr != normalized.c_str() + normalized.size() ||
        val < std::numeric_limits<int>::min() ||
        val > std::numeric_limits<int>::max()) {
        return set_error(error, "Invalid mod priority in " + toml_path + ": " + std::string(unquoted));
    }
    out = static_cast<int>(val);
    return true;
}

size_t find_unquoted_equals(std::string_view line) {
    bool in_double = false;
    bool in_single = false;
    for (size_t i = 0; i < line.size(); ++i) {
        const char c = line[i];
        if (c == '\\' && in_double && i + 1 < line.size()) {
            ++i;
            continue;
        }
        if (c == '"' && !in_single) {
            in_double = !in_double;
        } else if (c == '\'' && !in_double) {
            in_single = !in_single;
        } else if (c == '=' && !in_double && !in_single) {
            return i;
        }
    }
    return std::string_view::npos;
}

bool decode_toml_key(std::string_view raw_key,
                     const std::string& toml_path,
                     std::string& out_key,
                     std::string* error) {
    if (raw_key.size() >= 2 &&
        ((raw_key.front() == '"' && raw_key.back() == '"') ||
         (raw_key.front() == '\'' && raw_key.back() == '\''))) {
        return unquote_toml_string(raw_key, toml_path, "key", out_key, error);
    }
    if (raw_key.empty() || raw_key.front() == '.' || raw_key.back() == '.') {
        return set_error(error, "Invalid mod.toml key '" + std::string(raw_key) + "' in " + toml_path);
    }
    for (size_t i = 0; i < raw_key.size(); ++i) {
        const char c = raw_key[i];
        if (c == '.') {
            if (i + 1 < raw_key.size() && raw_key[i + 1] == '.') {
                return set_error(error, "Invalid mod.toml key '" + std::string(raw_key) + "' in " + toml_path);
            }
            continue;
        }
        const bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                        (c >= '0' && c <= '9') || c == '_' || c == '-';
        if (!ok) {
            return set_error(error, "Invalid mod.toml key '" + std::string(raw_key) + "' in " + toml_path);
        }
    }
    out_key = std::string(raw_key);
    return true;
}

bool parse_toml_bool(std::string_view raw,
                     const std::string& toml_path,
                     bool& out,
                     std::string* error) {
    std::string_view unquoted = raw;
    if (raw.size() >= 2 &&
        ((raw.front() == '"' && raw.back() == '"') ||
         (raw.front() == '\'' && raw.back() == '\''))) {
        unquoted = trim_ascii(raw.substr(1, raw.size() - 2));
    }
    std::string lower;
    lower.reserve(unquoted.size());
    for (char c : unquoted) {
        lower.push_back(static_cast<char>(std::tolower(static_cast<unsigned char>(c))));
    }
    if (lower == "true") {
        out = true;
        return true;
    }
    if (lower == "false") {
        out = false;
        return true;
    }
    return set_error(error, "Invalid mod enabled flag in " + toml_path + ": " + std::string(raw));
}

struct ParsedModMeta {
    std::string id;
    std::string name;
    int priority = 100;
    bool enabled = true;
};

bool parse_mod_toml(const std::filesystem::path& toml_path,
                    const std::string& default_id,
                    ParsedModMeta& out,
                    std::string* error) {
    out = ParsedModMeta{};
    out.id = default_id;

    std::error_code ec;
    const auto st = std::filesystem::symlink_status(toml_path, ec);
    if (ec && ec != std::errc::no_such_file_or_directory) {
        return set_error(error, "Cannot inspect mod.toml at '" + path_to_utf8(toml_path) + "': " + ec.message());
    }
    if (!ec && std::filesystem::exists(st)) {
        if (std::filesystem::is_symlink(st)) {
            return set_error(error, "Refusing to follow symlinked mod.toml: '" + path_to_utf8(toml_path) + "'");
        }
    } else {
        return true;
    }

    std::vector<uint8_t> raw_bytes;
    if (!read_file_bounded(toml_path, kMaxTomlBytes, &raw_bytes, error)) {
        return false;
    }
    const std::string content(reinterpret_cast<const char*>(raw_bytes.data()), raw_bytes.size());
    const std::string toml_utf8 = path_to_utf8(toml_path);

    bool in_section = false;
    size_t pos = 0;
    while (pos <= content.size()) {
        size_t nl = content.find('\n', pos);
        if (nl == std::string::npos) nl = content.size();
        std::string_view line(content.data() + pos, nl - pos);
        if (!line.empty() && line.back() == '\r') line.remove_suffix(1);
        pos = nl + 1;

        const std::string stripped_buf = strip_toml_comment(line);
        const std::string_view stripped = trim_ascii(stripped_buf);
        if (stripped.empty()) continue;
        if (stripped.front() == '[') {
            in_section = true;
            continue;
        }
        const size_t eq = find_unquoted_equals(stripped);
        if (eq == std::string_view::npos) {
            return set_error(error, "Invalid mod.toml in " + toml_utf8 + ": missing '='");
        }
        if (in_section) continue;

        const std::string_view raw_key = trim_ascii(stripped.substr(0, eq));
        const std::string_view val = trim_ascii(stripped.substr(eq + 1));
        if (raw_key.empty() || val.empty()) {
            return set_error(error, "Invalid mod.toml key/value in " + toml_utf8);
        }
        std::string key;
        if (!decode_toml_key(raw_key, toml_utf8, key, error)) return false;

        if (raw_key.find('.') != std::string_view::npos) {
            const std::string_view root_seg = raw_key.substr(0, raw_key.find('.'));
            if (root_seg == "id" || root_seg == "name" || root_seg == "author" ||
                root_seg == "version" || root_seg == "description" ||
                root_seg == "priority" || root_seg == "enabled") {
                return set_error(error, "Invalid dotted key '" + key + "' conflicts with scalar field in " + toml_utf8);
            }
        }

        if (key == "id") {
            if (!unquote_toml_string(val, toml_utf8, key, out.id, error)) return false;
        } else if (key == "name") {
            if (!unquote_toml_string(val, toml_utf8, key, out.name, error)) return false;
        } else if (key == "priority") {
            if (!parse_toml_int(val, toml_utf8, out.priority, error)) return false;
        } else if (key == "enabled") {
            if (!parse_toml_bool(val, toml_utf8, out.enabled, error)) return false;
        }
    }
    if (out.name.empty()) out.name = out.id;
    return true;
}

void sort_layers_deterministic(std::vector<ModLayerSpec>& layers) {
    std::sort(layers.begin(), layers.end(), [](const ModLayerSpec& a, const ModLayerSpec& b) {
        if (a.priority != b.priority) return a.priority < b.priority;
        return a.id < b.id;
    });
}

// ── NitroFS FNT / FAT parser & ROM rebuilding ───────────────────────────────

struct ParsedNitroFS {
    uint32_t fnt_off = 0;
    uint32_t fnt_sz = 0;
    uint32_t fat_off = 0;
    uint32_t fat_sz = 0;
    uint32_t num_fat_entries = 0;
    std::vector<std::pair<uint32_t, uint32_t>> fat_ranges;
    // Key is Latin-1 relative virtual path (matching raw FNT bytes) -> file ID.
    std::map<std::string, uint32_t> file_ids;
};

bool check_rom_region(uint32_t offset, uint32_t size, size_t rom_size, const char* label, std::string* error) {
    if (uint64_t{offset} + uint64_t{size} > rom_size) {
        return set_error(error, std::string(label) + " lies outside the ROM");
    }
    return true;
}

bool validate_fnt_component(std::string_view name, std::string* error) {
    if (name.empty() || name.size() > 127 || name == "." || name == "..") {
        return set_error(error, "Invalid NitroFS FNT entry component");
    }
    for (uint8_t b : name) {
        if (b < 0x20u || b == '/' || b == '\\' || b == ':') {
            return set_error(error, "Invalid character in NitroFS FNT component");
        }
    }
    return true;
}

bool parse_base_rom_nitrofs(const std::vector<uint8_t>& rom, ParsedNitroFS& out, std::string* error) {
    if (rom.size() < 0x200u) {
        return set_error(error, "ROM size is too small for a Nintendo DS header");
    }
    out = ParsedNitroFS{};
    out.fnt_off = load_le32(rom.data() + 0x40u);
    out.fnt_sz = load_le32(rom.data() + 0x44u);
    out.fat_off = load_le32(rom.data() + 0x48u);
    out.fat_sz = load_le32(rom.data() + 0x4Cu);

    if (!check_rom_region(out.fnt_off, out.fnt_sz, rom.size(), "FNT", error) ||
        !check_rom_region(out.fat_off, out.fat_sz, rom.size(), "FAT", error)) {
        return false;
    }
    if (out.fnt_sz < 8u || (out.fat_sz % 8u) != 0u) {
        return set_error(error, "Invalid NitroFS FNT/FAT size");
    }

    out.num_fat_entries = out.fat_sz / 8u;
    out.fat_ranges.reserve(out.num_fat_entries);
    for (uint32_t i = 0; i < out.num_fat_entries; ++i) {
        const uint32_t s = load_le32(rom.data() + out.fat_off + size_t{i} * 8u);
        const uint32_t e = load_le32(rom.data() + out.fat_off + size_t{i} * 8u + 4u);
        if (s > e || e > rom.size()) {
            return set_error(error, "Invalid FAT range for file ID " + std::to_string(i));
        }
        out.fat_ranges.emplace_back(s, e);
    }

    const uint16_t num_dirs = load_le16(rom.data() + out.fnt_off + 6u);
    if (num_dirs == 0u || num_dirs > kMaxFntDirs || uint32_t{num_dirs} * 8u > out.fnt_sz) {
        return set_error(error, "Invalid NitroFS directory count: " + std::to_string(num_dirs));
    }

    struct DirEntry {
        uint32_t sub_off = 0;
        uint16_t first_fid = 0;
        uint16_t parent_id = 0;
    };
    std::vector<DirEntry> dir_table(num_dirs);
    for (uint16_t d = 0; d < num_dirs; ++d) {
        const uint8_t* p = rom.data() + out.fnt_off + size_t{d} * 8u;
        const uint32_t sub_off = load_le32(p);
        const uint16_t first_fid = load_le16(p + 4u);
        const uint16_t parent_id = load_le16(p + 6u);
        if (sub_off < uint32_t{num_dirs} * 8u || sub_off >= out.fnt_sz ||
            first_fid > out.num_fat_entries) {
            return set_error(error, "Invalid FNT directory entry " + std::to_string(d));
        }
        dir_table[d] = DirEntry{sub_off, first_fid, parent_id};
    }

    std::unordered_map<uint16_t, std::string> dir_paths;
    dir_paths[0xF000u] = "";
    std::vector<uint16_t> bfs_queue;
    bfs_queue.push_back(0xF000u);
    std::vector<bool> visited_dirs(num_dirs, false);
    visited_dirs[0] = true;
    std::unordered_set<uint32_t> claimed_fids;

    const size_t fnt_end = size_t{out.fnt_off} + size_t{out.fnt_sz};
    size_t q_idx = 0;
    while (q_idx < bfs_queue.size()) {
        const uint16_t dir_id = bfs_queue[q_idx++];
        const uint16_t dir_idx = static_cast<uint16_t>(dir_id - 0xF000u);
        uint32_t cur_file_id = dir_table[dir_idx].first_fid;
        const std::string cur_path = dir_paths[dir_id];

        size_t pos = size_t{out.fnt_off} + size_t{dir_table[dir_idx].sub_off};
        bool terminated = false;
        while (pos < fnt_end) {
            const uint8_t t_len = rom[pos++];
            if (t_len == 0x00u) {
                terminated = true;
                break;
            }
            const bool is_dir = (t_len & 0x80u) != 0u;
            const size_t name_len = t_len & 0x7Fu;
            if (name_len == 0u || pos + name_len + (is_dir ? 2u : 0u) > fnt_end) {
                return set_error(error, "Truncated FNT name in directory " + std::to_string(dir_idx));
            }
            const std::string name(reinterpret_cast<const char*>(rom.data() + pos), name_len);
            pos += name_len;
            if (!validate_fnt_component(name, error)) return false;

            const std::string vpath = cur_path.empty() ? name : (cur_path + "/" + name);
            if (is_dir) {
                const uint16_t sub_dir_id = load_le16(rom.data() + pos);
                pos += 2u;
                if (sub_dir_id < 0xF000u || sub_dir_id >= 0xF000u + num_dirs) {
                    return set_error(error, "Invalid FNT subdirectory ID");
                }
                const uint16_t sub_idx = static_cast<uint16_t>(sub_dir_id - 0xF000u);
                if (visited_dirs[sub_idx]) {
                    return set_error(error, "Cycle or duplicate reference in FNT directory tree");
                }
                visited_dirs[sub_idx] = true;
                dir_paths[sub_dir_id] = vpath;
                bfs_queue.push_back(sub_dir_id);
            } else {
                if (cur_file_id >= out.num_fat_entries) {
                    return set_error(error, "FNT references missing file ID " + std::to_string(cur_file_id));
                }
                if (out.file_ids.contains(vpath) || claimed_fids.contains(cur_file_id)) {
                    return set_error(error, "Duplicate NitroFS file entry: '" + latin1_to_utf8(vpath) + "'");
                }
                out.file_ids.emplace(vpath, cur_file_id);
                claimed_fids.insert(cur_file_id);
                ++cur_file_id;
            }
        }
        if (!terminated) {
            return set_error(error, "Unterminated FNT directory entry " + std::to_string(dir_idx));
        }
    }
    return true;
}

struct StagedModFile {
    std::string latin1_vpath;
    std::string utf8_vpath;
    std::filesystem::path rel_romfs_path;
};

bool collect_layer_files(const std::filesystem::path& layer_folder,
                         std::vector<StagedModFile>& out_files,
                         std::string* error) {
    out_files.clear();
    std::error_code ec;
    const auto layer_st = std::filesystem::symlink_status(layer_folder, ec);
    if (ec || std::filesystem::is_symlink(layer_st) || !std::filesystem::is_directory(layer_st)) {
        return set_error(error, "Mod folder is missing, invalid, or a symlink: '" +
                                path_to_utf8(layer_folder) + "'");
    }

    const std::filesystem::path romfs_dir = layer_folder / "romfs";
    const auto romfs_st = std::filesystem::symlink_status(romfs_dir, ec);
    if (ec || !std::filesystem::exists(romfs_st)) {
        return set_error(error, "Mod does not contain a 'romfs' directory: '" +
                                path_to_utf8(romfs_dir) + "'");
    }
    if (std::filesystem::is_symlink(romfs_st)) {
        return set_error(error, "Mod romfs must not be a symlink: '" +
                                path_to_utf8(romfs_dir) + "'");
    }
    if (!std::filesystem::is_directory(romfs_st)) {
        return set_error(error, "Mod romfs is not a directory: '" +
                                path_to_utf8(romfs_dir) + "'");
    }

    struct StackFrame {
        std::filesystem::path dir;
        std::string rel_prefix;
    };
    std::vector<StackFrame> stack;
    stack.push_back(StackFrame{romfs_dir, ""});

    while (!stack.empty()) {
        StackFrame cur = std::move(stack.back());
        stack.pop_back();

        std::vector<std::filesystem::path> children;
        for (auto it = std::filesystem::directory_iterator(cur.dir, ec);
             !ec && it != std::filesystem::directory_iterator();
             it.increment(ec)) {
            children.push_back(it->path());
        }
        if (ec) {
            return set_error(error, "Failed to enumerate '" + path_to_utf8(cur.dir) +
                                    "': " + ec.message());
        }
        std::sort(children.begin(), children.end(),
                  [](const std::filesystem::path& a, const std::filesystem::path& b) {
                      return a.filename().generic_u8string() < b.filename().generic_u8string();
                  });

        std::vector<StackFrame> subdirs;
        for (const auto& child : children) {
            const auto st = std::filesystem::symlink_status(child, ec);
            if (ec) {
                return set_error(error, "Failed to stat '" + path_to_utf8(child) + "': " + ec.message());
            }
            if (std::filesystem::is_symlink(st)) {
                return set_error(error, "Symlinks are not allowed in mod layers: '" +
                                        path_to_utf8(child) + "'");
            }
            const std::string fname = path_to_utf8(child.filename());
            const std::string rel = cur.rel_prefix.empty() ? fname : (cur.rel_prefix + "/" + fname);
            if (std::filesystem::is_directory(st)) {
                subdirs.push_back(StackFrame{child, rel});
            } else if (std::filesystem::is_regular_file(st)) {
                std::string latin1;
                if (!utf8_to_latin1(rel, &latin1, error)) return false;
                out_files.push_back(StagedModFile{
                    std::move(latin1),
                    rel,
                    utf8_to_path(rel),
                });
            } else {
                return set_error(error, "Unsupported special file in mod layer: '" +
                                        path_to_utf8(child) + "'");
            }
        }
        // Push subdirs in reverse so LIFO processes them lexicographically
        for (auto it = subdirs.rbegin(); it != subdirs.rend(); ++it) {
            stack.push_back(std::move(*it));
        }
    }

    std::sort(out_files.begin(), out_files.end(),
              [](const StagedModFile& a, const StagedModFile& b) {
                  return a.latin1_vpath < b.latin1_vpath;
              });
    return true;
}

}  // namespace

bool is_valid_mod_id(std::string_view id) {
    if (id.empty()) return false;
    for (char c : id) {
        const bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                        (c >= '0' && c <= '9') || c == '_' || c == '-';
        if (!ok) return false;
    }
    return true;
}

bool validate_virtual_path(std::string_view path, std::string* error) {
    if (path.empty() || path.front() == '/' ||
        path.find('\\') != std::string_view::npos ||
        path.find(':') != std::string_view::npos) {
        return set_error(error, "Invalid NitroFS path: '" + std::string(path) + "'");
    }

    size_t start = 0;
    while (start <= path.size()) {
        size_t slash = path.find('/', start);
        if (slash == std::string_view::npos) slash = path.size();
        const std::string_view part = path.substr(start, slash - start);
        if (part.empty() || part == "." || part == "..") {
            return set_error(error, "Invalid NitroFS path: '" + std::string(path) + "'");
        }

        size_t latin1_len = 0;
        size_t p = 0;
        while (p < part.size()) {
            uint32_t cp = 0;
            if (!decode_next_utf8_codepoint(part, p, cp) || cp > 0xFFu) {
                return set_error(error, "NitroFS path is not representable in the FNT: '" +
                                        std::string(path) + "'");
            }
            if (cp < 32u) {
                return set_error(error, "Invalid NitroFS path component: '" +
                                        std::string(part) + "'");
            }
            ++latin1_len;
        }
        if (latin1_len > 127u) {
            return set_error(error, "Invalid NitroFS path component: '" +
                                    std::string(part) + "'");
        }
        if (slash == path.size()) break;
        start = slash + 1;
    }
    return true;
}

uint16_t nds_crc16(const uint8_t* data, size_t len) {
    uint16_t crc = 0xFFFFu;
    for (size_t i = 0; i < len; ++i) {
        crc ^= data[i];
        for (int bit = 0; bit < 8; ++bit) {
            if (crc & 1u) {
                crc = static_cast<uint16_t>((crc >> 1) ^ 0xA001u);
            } else {
                crc = static_cast<uint16_t>(crc >> 1);
            }
        }
    }
    return crc;
}

bool load_active_mods_manifest(const std::filesystem::path& manifest_path,
                               std::vector<ModLayerSpec>* out_layers,
                               std::string* error) {
    if (!out_layers) return set_error(error, "out_layers is null");
    out_layers->clear();

    std::vector<uint8_t> raw_bytes;
    if (!read_file_bounded(manifest_path, kMaxManifestBytes, &raw_bytes, error)) {
        return false;
    }

    const std::string text(reinterpret_cast<const char*>(raw_bytes.data()), raw_bytes.size());
    JsonValue root;
    JsonParser parser(text);
    if (!parser.parse(root, error)) return false;

    if (root.kind != JsonValue::Kind::Object) {
        return set_error(error, "active_mods.json root must be a JSON object");
    }
    const JsonValue* version_val = root.find("version");
    if (!version_val || version_val->kind != JsonValue::Kind::Int || version_val->int_val != 1) {
        return set_error(error, "active_mods.json requires integer version == 1");
    }
    const JsonValue* enabled_val = root.find("enabled_mods");
    if (!enabled_val || enabled_val->kind != JsonValue::Kind::Array) {
        return set_error(error, "active_mods.json requires array field 'enabled_mods'");
    }

    const std::filesystem::path base_dir = manifest_path.parent_path();
    std::vector<ModLayerSpec> layers;
    layers.reserve(enabled_val->array_val.size());
    std::unordered_set<std::string> seen_ids;

    for (const auto& elem : enabled_val->array_val) {
        if (elem.kind != JsonValue::Kind::Object) {
            return set_error(error, "Each element in enabled_mods must be a JSON object");
        }
        const JsonValue* id_v = elem.find("id");
        const JsonValue* folder_v = elem.find("folder");
        const JsonValue* priority_v = elem.find("priority");
        if (!id_v || id_v->kind != JsonValue::Kind::String ||
            !folder_v || folder_v->kind != JsonValue::Kind::String ||
            !priority_v || priority_v->kind != JsonValue::Kind::Int) {
            return set_error(error, "enabled_mods entry missing required string id/folder or integer priority");
        }
        if (priority_v->int_val < std::numeric_limits<int>::min() ||
            priority_v->int_val > std::numeric_limits<int>::max()) {
            return set_error(error, "Mod priority out of 32-bit range");
        }
        if (!is_valid_mod_id(id_v->str_val)) {
            return set_error(error, "Invalid mod ID in manifest: '" + id_v->str_val + "'");
        }
        if (!seen_ids.insert(id_v->str_val).second) {
            return set_error(error, "Duplicate mod ID in manifest: '" + id_v->str_val + "'");
        }
        if (folder_v->str_val.empty()) {
            return set_error(error, "Empty folder path for mod '" + id_v->str_val + "'");
        }

        ModLayerSpec spec;
        spec.id = id_v->str_val;
        const JsonValue* name_v = elem.find("name");
        if (name_v) {
            if (name_v->kind != JsonValue::Kind::String) {
                return set_error(error, "Optional mod 'name' must be a string");
            }
            spec.name = name_v->str_val;
        }
        if (spec.name.empty()) spec.name = spec.id;
        spec.priority = static_cast<int>(priority_v->int_val);
        std::filesystem::path folder_path = utf8_to_path(folder_v->str_val);
        if (!folder_path.is_absolute() && !base_dir.empty()) {
            folder_path = base_dir / folder_path;
        }
        spec.folder = std::move(folder_path);
        layers.push_back(std::move(spec));
    }

    sort_layers_deterministic(layers);
    *out_layers = std::move(layers);
    return true;
}

bool discover_mods_in_directory(const std::filesystem::path& mods_dir,
                                std::vector<ModLayerSpec>* out_layers,
                                std::string* error) {
    if (!out_layers) return set_error(error, "out_layers is null");
    out_layers->clear();

    std::error_code ec;
    const auto dir_st = std::filesystem::symlink_status(mods_dir, ec);
    if (ec || !std::filesystem::exists(dir_st)) {
        return set_error(error, "Mods directory does not exist: '" + path_to_utf8(mods_dir) + "'");
    }
    if (std::filesystem::is_symlink(dir_st)) {
        return set_error(error, "Mods directory must not be a symlink: '" + path_to_utf8(mods_dir) + "'");
    }
    if (!std::filesystem::is_directory(dir_st)) {
        return set_error(error, "Mods path is not a directory: '" + path_to_utf8(mods_dir) + "'");
    }

    std::vector<std::filesystem::path> entries;
    for (auto it = std::filesystem::directory_iterator(mods_dir, ec);
         !ec && it != std::filesystem::directory_iterator();
         it.increment(ec)) {
        entries.push_back(it->path());
    }
    if (ec) {
        return set_error(error, "Failed to enumerate mods directory: " + ec.message());
    }
    std::sort(entries.begin(), entries.end(),
              [](const std::filesystem::path& a, const std::filesystem::path& b) {
                  return a.filename().generic_u8string() < b.filename().generic_u8string();
              });

    std::unordered_set<std::string> seen_ids;
    std::vector<ModLayerSpec> active;

    for (const auto& entry : entries) {
        const auto entry_st = std::filesystem::symlink_status(entry, ec);
        if (ec) {
            return set_error(error, "Failed to stat mod entry '" + path_to_utf8(entry) + "': " + ec.message());
        }
        if (std::filesystem::is_symlink(entry_st)) {
            return set_error(error, "Symlinked mod entries are not allowed: '" + path_to_utf8(entry) + "'");
        }
        if (!std::filesystem::is_directory(entry_st)) {
            continue;
        }

        const std::filesystem::path romfs_dir = entry / "romfs";
        const auto romfs_st = std::filesystem::symlink_status(romfs_dir, ec);
        if (ec && ec != std::errc::no_such_file_or_directory) {
            return set_error(error, "Failed to stat romfs at '" + path_to_utf8(romfs_dir) + "': " + ec.message());
        }
        if (!ec && std::filesystem::exists(romfs_st)) {
            if (std::filesystem::is_symlink(romfs_st)) {
                return set_error(error, "Mod romfs must not be a symlink: '" + path_to_utf8(romfs_dir) + "'");
            }
            if (!std::filesystem::is_directory(romfs_st)) {
                continue;
            }
        } else {
            continue;
        }

        ParsedModMeta meta;
        if (!parse_mod_toml(entry / "mod.toml", path_to_utf8(entry.filename()), meta, error)) {
            return false;
        }
        if (!is_valid_mod_id(meta.id)) {
            return set_error(error, "Invalid mod ID: '" + meta.id + "'");
        }
        if (!seen_ids.insert(meta.id).second) {
            return set_error(error, "Duplicate mod ID: '" + meta.id + "'");
        }
        if (!meta.enabled) continue;

        ModLayerSpec spec;
        spec.id = std::move(meta.id);
        spec.name = std::move(meta.name);
        spec.priority = meta.priority;
        spec.folder = entry;
        active.push_back(std::move(spec));
    }

    sort_layers_deterministic(active);
    *out_layers = std::move(active);
    return true;
}

bool apply_nitrofs_mod_layers(std::vector<uint8_t>& rom,
                              const std::vector<ModLayerSpec>& layers,
                              ModApplySummary* summary,
                              std::string* error,
                              bool strict_existing_only) {
    if (!strict_existing_only) {
        return set_error(error, "Adding or deleting NitroFS paths at runtime is unsupported; only replacement of existing files is supported");
    }
    ParsedNitroFS fs;
    if (!parse_base_rom_nitrofs(rom, fs, error)) return false;

    std::vector<ModLayerSpec> ordered = layers;
    std::unordered_set<std::string> seen_ids;
    for (const auto& layer : ordered) {
        if (!is_valid_mod_id(layer.id)) {
            return set_error(error, "Invalid mod ID: '" + layer.id + "'");
        }
        if (!seen_ids.insert(layer.id).second) {
            return set_error(error, "Duplicate mod ID: '" + layer.id + "'");
        }
    }
    sort_layers_deterministic(ordered);

    // Collect overrides per file ID (winner overwrites earlier layers).
    struct WinningOverride {
        std::filesystem::path layer_folder;
        std::filesystem::path rel_romfs_path;
    };
    std::unordered_map<uint32_t, WinningOverride> overrides_by_fid;
    std::map<std::string, std::vector<std::string>> touch_history;
    std::vector<std::pair<std::string, size_t>> per_layer_counts;
    size_t total_writes = 0;

    for (const auto& layer : ordered) {
        std::vector<StagedModFile> files;
        if (!collect_layer_files(layer.folder, files, error)) return false;

        for (const auto& f : files) {
            auto it = fs.file_ids.find(f.latin1_vpath);
            if (it == fs.file_ids.end()) {
                return set_error(error, "Mod '" + layer.id + "' cannot add new NitroFS path '" +
                                        f.utf8_vpath + "' in strict replacement mode");
            }
            overrides_by_fid[it->second] = WinningOverride{layer.folder, f.rel_romfs_path};
            touch_history[f.utf8_vpath].push_back(layer.id);
            ++total_writes;
        }
        per_layer_counts.emplace_back(layer.id, files.size());
    }

    ModApplySummary result;
    result.layers_applied = ordered.size();
    result.files_overridden = overrides_by_fid.size();
    result.total_layer_writes = total_writes;
    result.original_rom_size = rom.size();
    result.patched_rom_size = rom.size();
    result.patched_used_rom_size =
        rom.size() >= 0x84u ? load_le32(rom.data() + 0x80u) : static_cast<uint32_t>(rom.size());
    result.per_layer_counts = std::move(per_layer_counts);
    for (auto& [vpath, chain] : touch_history) {
        if (chain.size() > 1u) {
            ModConflictRecord rec;
            rec.virtual_path = vpath;
            rec.winner_id = chain.back();
            rec.mod_chain = std::move(chain);
            result.conflicts.push_back(std::move(rec));
        }
    }

    if (ordered.empty() || overrides_by_fid.empty()) {
        if (summary) *summary = std::move(result);
        return true;
    }

    std::unordered_set<uint32_t> named_fids;
    named_fids.reserve(fs.file_ids.size());
    uint64_t raw_payload_start = rom.size();
    if (!fs.file_ids.empty()) {
        raw_payload_start = std::numeric_limits<uint64_t>::max();
        for (const auto& [_, fid] : fs.file_ids) {
            named_fids.insert(fid);
            raw_payload_start = std::min<uint64_t>(raw_payload_start, fs.fat_ranges[fid].first);
        }
    }

    std::vector<uint64_t> header_section_ends = {
        uint64_t{fs.fnt_off} + fs.fnt_sz,
        uint64_t{fs.fat_off} + fs.fat_sz,
    };
    auto add_header_pair = [&](size_t off_pos, size_t sz_pos) {
        const uint32_t off = load_le32(rom.data() + off_pos);
        const uint32_t sz = load_le32(rom.data() + sz_pos);
        if (sz > 0u && uint64_t{off} + sz <= rom.size()) {
            header_section_ends.push_back(uint64_t{off} + sz);
        }
    };
    add_header_pair(0x20u, 0x2Cu);  // ARM9
    add_header_pair(0x30u, 0x3Cu);  // ARM7
    add_header_pair(0x50u, 0x54u);  // ARM9 overlay table
    add_header_pair(0x58u, 0x5Cu);  // ARM7 overlay table

    const uint32_t icon_off = load_le32(rom.data() + 0x68u);
    if (icon_off > 0u && uint64_t{icon_off} + 2u <= rom.size()) {
        const uint16_t ver = load_le16(rom.data() + icon_off);
        uint32_t banner_sz = 0x840u;
        if (ver == 0x0002u) banner_sz = 0x940u;
        else if (ver == 0x0003u) banner_sz = 0xA40u;
        else if (ver == 0x0103u) banner_sz = 0x23C0u;
        if (uint64_t{icon_off} + banner_sz <= rom.size()) {
            header_section_ends.push_back(uint64_t{icon_off} + banner_sz);
        }
    }

    uint64_t max_section_end = raw_payload_start;
    for (uint64_t end_pos : header_section_ends) {
        max_section_end = std::max(max_section_end, end_pos);
    }
    const size_t preserve_end = static_cast<size_t>(std::min<uint64_t>(rom.size(), max_section_end));

    // Pre-budget preserved + untouched/unmapped payload sizes before reading winning overrides.
    auto align4 = [](uint64_t sz) -> uint64_t { return (sz + 3u) & ~uint64_t{3u}; };
    uint64_t fixed_budget = align4(preserve_end);
    for (uint32_t fid = 0; fid < fs.num_fat_entries; ++fid) {
        const uint32_t s = fs.fat_ranges[fid].first;
        const uint32_t e = fs.fat_ranges[fid].second;
        if (!named_fids.contains(fid)) {
            if (e > preserve_end) {
                fixed_budget = align4(fixed_budget) + uint64_t{e - s};
            }
        } else if (!overrides_by_fid.contains(fid)) {
            fixed_budget = align4(fixed_budget) + uint64_t{e - s};
        }
        if (fixed_budget > kMaxRomSizeBytes) {
            return set_error(error, "Patched NitroFS ROM exceeds 512 MiB limit");
        }
    }

    // Read all winning override payloads within the remaining 512 MiB budget.
    uint64_t running_budget = fixed_budget;
    std::unordered_map<uint32_t, std::vector<uint8_t>> override_bytes;
    override_bytes.reserve(overrides_by_fid.size());
    for (const auto& [fid, src] : overrides_by_fid) {
        const uint64_t aligned_cur = align4(running_budget);
        if (aligned_cur > kMaxRomSizeBytes) {
            return set_error(error, "Patched NitroFS ROM exceeds 512 MiB limit");
        }
        const size_t remaining_budget = static_cast<size_t>(kMaxRomSizeBytes - aligned_cur);
        std::vector<uint8_t> data;
        if (!read_layer_file_contained(src.layer_folder, src.rel_romfs_path, remaining_budget, &data, error)) {
            return false;
        }
        running_budget = aligned_cur + data.size();
        override_bytes.emplace(fid, std::move(data));
    }

    std::vector<uint8_t> patched(rom.begin(), rom.begin() + static_cast<std::ptrdiff_t>(preserve_end));
    while ((patched.size() % 4u) != 0u) patched.push_back(0x00u);

    auto append_aligned = [&](const uint8_t* ptr, size_t len, uint32_t& out_start, uint32_t& out_end) -> bool {
        while ((patched.size() % 4u) != 0u) patched.push_back(0x00u);
        if (len > kMaxRomSizeBytes || patched.size() + len > kMaxRomSizeBytes) {
            return set_error(error, "Patched NitroFS ROM exceeds 512 MiB limit");
        }
        out_start = static_cast<uint32_t>(patched.size());
        patched.insert(patched.end(), ptr, ptr + static_cast<std::ptrdiff_t>(len));
        out_end = static_cast<uint32_t>(patched.size());
        return true;
    };

    for (uint32_t fid = 0; fid < fs.num_fat_entries; ++fid) {
        uint32_t start_off = fs.fat_ranges[fid].first;
        uint32_t end_off = fs.fat_ranges[fid].second;
        if (!named_fids.contains(fid)) {
            if (end_off > preserve_end) {
                if (!append_aligned(rom.data() + start_off, end_off - start_off, start_off, end_off)) {
                    return false;
                }
            }
        } else {
            auto ov_it = override_bytes.find(fid);
            if (ov_it != override_bytes.end()) {
                if (!append_aligned(ov_it->second.data(), ov_it->second.size(), start_off, end_off)) {
                    return false;
                }
            } else {
                if (!append_aligned(rom.data() + start_off, end_off - start_off, start_off, end_off)) {
                    return false;
                }
            }
        }
        uint8_t* fat_entry = patched.data() + fs.fat_off + size_t{fid} * 8u;
        store_le32(fat_entry, start_off);
        store_le32(fat_entry + 4u, end_off);
    }

    if (patched.size() > kMaxRomSizeBytes) {
        return set_error(error, "Patched NitroFS ROM exceeds 512 MiB limit");
    }
    const uint32_t used_rom_size = static_cast<uint32_t>(patched.size());

    // DS Slot-1 reads mask offsets by (rom.size() - 1) in ndsrecomp io.cpp; pad to power of 2.
    const size_t min_target = std::max<size_t>({patched.size(), rom.size(), size_t{0x200u}});
    const size_t target_size = std::bit_ceil(min_target);
    if (target_size > kMaxRomSizeBytes) {
        return set_error(error, "Power-of-two padded ROM size exceeds 512 MiB limit");
    }
    patched.resize(target_size, 0xFFu);

    if (target_size >= 0x20000u) {
        patched[0x14u] = static_cast<uint8_t>(std::countr_zero(target_size) - 17);
    }
    store_le32(patched.data() + 0x80u, used_rom_size);
    const uint16_t hdr_crc = nds_crc16(patched.data(), 0x15Eu);
    store_le16(patched.data() + 0x15Eu, hdr_crc);

    result.patched_rom_size = patched.size();
    result.patched_used_rom_size = used_rom_size;

    rom.swap(patched);
    if (summary) *summary = std::move(result);
    return true;
}

bool apply_mods_from_manifest(std::vector<uint8_t>& rom,
                              const std::filesystem::path& manifest_path,
                              ModApplySummary* summary,
                              std::string* error) {
    std::vector<ModLayerSpec> layers;
    if (!load_active_mods_manifest(manifest_path, &layers, error)) return false;
    return apply_nitrofs_mod_layers(rom, layers, summary, error, true);
}

bool apply_mods_from_directory(std::vector<uint8_t>& rom,
                               const std::filesystem::path& mods_dir,
                               ModApplySummary* summary,
                               std::string* error) {
    std::vector<ModLayerSpec> layers;
    if (!discover_mods_in_directory(mods_dir, &layers, error)) return false;
    return apply_nitrofs_mod_layers(rom, layers, summary, error, true);
}

}  // namespace skyrecomp::nitrofs
