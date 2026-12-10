#include "rescue_mail_codec.hpp"

#include <algorithm>
#include <cctype>
#include <cstdio>
#include <cstring>

namespace skyrecomp::rescue {
namespace {

constexpr std::array<char, 32> kDefaultAlphabet = {
    '&', '6', '7', 'N', 'P', 'R', '8', '9', 'F', '0', '+', '#', 'S', 'T', 'X', 'Y',
    '4', '5', 'M', 'C', 'H', 'J', '-', 'K', '1', '2', '=', '%', '3', 'Q', '@', 'W',
};

constexpr std::array<uint8_t, 54> kDefaultSwap54 = {
    13, 7, 25, 15, 4, 29, 42, 49, 8, 19, 45, 24, 14, 26, 27, 41,
    1, 32, 33, 34, 17, 51, 38, 0, 53, 10, 43, 31, 18, 35, 44, 23,
    39, 16, 28, 48, 11, 2, 36, 9, 50, 5, 40, 52, 46, 3, 30, 12,
    37, 20, 47, 22, 6, 21,
};

constexpr std::array<uint8_t, 256> kDefaultEncryptionTable = {
    0x2E, 0x75, 0x3F, 0x99, 0x09, 0x6C, 0xBC, 0x61, 0x7C, 0x2A, 0x96, 0x4A, 0xF4, 0x6D, 0x29, 0xFA,
    0x90, 0x14, 0x9D, 0x33, 0x6F, 0xCB, 0x49, 0x3C, 0x48, 0x80, 0x7B, 0x46, 0x67, 0x01, 0x17, 0x59,
    0xB8, 0xFA, 0x70, 0xC0, 0x44, 0x78, 0x48, 0xFB, 0x26, 0x80, 0x81, 0xFC, 0xFD, 0x61, 0x70, 0xC7,
    0xFE, 0xA8, 0x70, 0x28, 0x6C, 0x9C, 0x07, 0xA4, 0xCB, 0x3F, 0x70, 0xA3, 0x8C, 0xD6, 0xFF, 0xB0,
    0x7A, 0x3A, 0x35, 0x54, 0xE9, 0x9A, 0x3B, 0x61, 0x16, 0x41, 0xE9, 0xA3, 0x90, 0xA3, 0xE9, 0xEE,
    0x0E, 0xFA, 0xDC, 0x9B, 0xD6, 0xFB, 0x24, 0xB5, 0x41, 0x9A, 0x20, 0xBA, 0xB3, 0x51, 0x7A, 0x36,
    0x3E, 0x60, 0x0E, 0x3D, 0x02, 0xB0, 0x34, 0x57, 0x69, 0x81, 0xEB, 0x67, 0xF3, 0xEB, 0x8C, 0x47,
    0x93, 0xCE, 0x2A, 0xAF, 0x35, 0xF4, 0x74, 0x87, 0x50, 0x2C, 0x39, 0x68, 0xBB, 0x47, 0x1A, 0x02,
    0xA3, 0x93, 0x64, 0x2E, 0x8C, 0xAD, 0xB1, 0xC4, 0x61, 0x04, 0x5F, 0xBD, 0x59, 0x21, 0x1C, 0xE7,
    0x0E, 0x29, 0x26, 0x97, 0x70, 0xA9, 0xCD, 0x18, 0xA3, 0x7B, 0x74, 0x70, 0x96, 0xDE, 0xA6, 0x72,
    0xDD, 0x13, 0x93, 0xAA, 0x90, 0x6C, 0xA7, 0xB5, 0x76, 0x2F, 0xA8, 0x7A, 0xC8, 0x81, 0x06, 0xBB,
    0x85, 0x75, 0x11, 0x0C, 0xD2, 0xD1, 0xC9, 0xF8, 0x81, 0x70, 0xEE, 0xC8, 0x71, 0x53, 0x3D, 0xAF,
    0x76, 0xCB, 0x0D, 0xC1, 0x56, 0x28, 0xE8, 0x3C, 0x61, 0x64, 0x4B, 0xB8, 0xEF, 0x3B, 0x41, 0x09,
    0x72, 0x07, 0x50, 0xAD, 0xF3, 0x2E, 0x5C, 0x43, 0xFF, 0xC3, 0xB3, 0x32, 0x7A, 0x3E, 0x9C, 0xA3,
    0xC2, 0xAB, 0x10, 0x60, 0x99, 0xFB, 0x08, 0x8A, 0x90, 0x57, 0x8A, 0x7F, 0x61, 0x90, 0x21, 0x88,
    0x55, 0xE8, 0xFC, 0x4B, 0x0D, 0x4A, 0x7A, 0x48, 0xC9, 0xB0, 0xC7, 0xA6, 0xD0, 0x04, 0x7E, 0x05,
};

void WriteLsbBits(uint8_t* buf, size_t& bit_pos, uint64_t value, int num_bits) noexcept {
    for (int b = 0; b < num_bits; ++b) {
        if ((value >> b) & 1ULL) {
            buf[bit_pos >> 3] |= static_cast<uint8_t>(1U << (bit_pos & 7U));
        }
        ++bit_pos;
    }
}

uint64_t ReadLsbBits(const uint8_t* buf, size_t& bit_pos, int num_bits) noexcept {
    uint64_t value = 0;
    for (int b = 0; b < num_bits; ++b) {
        if ((buf[bit_pos >> 3] >> (bit_pos & 7U)) & 1U) {
            value |= (1ULL << b);
        }
        ++bit_pos;
    }
    return value;
}

uint8_t ComputeRescueChecksum(const uint8_t* plain32) noexcept {
    uint32_t acc = 0;
    for (size_t i = 0; i < 32; ++i) {
        acc = (acc + plain32[i] + static_cast<uint32_t>(i + 1)) & 0xFFU;
    }
    return static_cast<uint8_t>(acc);
}

void CryptRescuePayload(uint8_t* payload32,
                        uint8_t key,
                        const RescueCipherTables& tables,
                        bool decrypt) noexcept {
    const int period = ((key & 0x0F) + (key >> 4) + 8) & 0xFF;
    const int step = (key & 1) ? 1 : -1;
    for (int i = 0; i < 32; ++i) {
        const int idx = (static_cast<int>(key) + (i % period) * step) & 0xFF;
        const uint8_t enc = tables.encryption_table[static_cast<size_t>(idx)];
        if (decrypt) {
            payload32[i] = static_cast<uint8_t>(payload32[i] - enc);
        } else {
            payload32[i] = static_cast<uint8_t>(payload32[i] + enc);
        }
    }
}

int LookupAlphabetIndex(char ch, const RescueCipherTables& tables) noexcept {
    for (size_t i = 0; i < tables.alphabet.size(); ++i) {
        if (tables.alphabet[i] == ch) {
            return static_cast<int>(i);
        }
    }
    return -1;
}

bool ValidateCipherTables(const RescueCipherTables& tables, std::string* error_out) {
    std::array<bool, 54> seen{};
    for (size_t i = 0; i < tables.swap54.size(); ++i) {
        const uint8_t target = tables.swap54[i];
        if (target >= 54 || seen[target]) {
            if (error_out) *error_out = "Invalid swap54 cipher permutation table";
            return false;
        }
        seen[target] = true;
    }
    return true;
}

uint16_t ReadU16LE(const uint8_t* p) noexcept {
    return static_cast<uint16_t>(p[0]) | (static_cast<uint16_t>(p[1]) << 8U);
}

uint32_t ReadU32LE(const uint8_t* p) noexcept {
    return static_cast<uint32_t>(p[0]) | (static_cast<uint32_t>(p[1]) << 8U) |
           (static_cast<uint32_t>(p[2]) << 16U) | (static_cast<uint32_t>(p[3]) << 24U);
}

uint64_t ReadU64LE(const uint8_t* p) noexcept {
    return static_cast<uint64_t>(ReadU32LE(p)) |
           (static_cast<uint64_t>(ReadU32LE(p + 4)) << 32U);
}

void WriteU16LE(uint8_t* p, uint16_t v) noexcept {
    p[0] = static_cast<uint8_t>(v & 0xFFU);
    p[1] = static_cast<uint8_t>((v >> 8U) & 0xFFU);
}

void WriteU32LE(uint8_t* p, uint32_t v) noexcept {
    p[0] = static_cast<uint8_t>(v & 0xFFU);
    p[1] = static_cast<uint8_t>((v >> 8U) & 0xFFU);
    p[2] = static_cast<uint8_t>((v >> 16U) & 0xFFU);
    p[3] = static_cast<uint8_t>((v >> 24U) & 0xFFU);
}

void WriteU64LE(uint8_t* p, uint64_t v) noexcept {
    WriteU32LE(p, static_cast<uint32_t>(v & 0xFFFFFFFFULL));
    WriteU32LE(p + 4, static_cast<uint32_t>((v >> 32U) & 0xFFFFFFFFULL));
}

bool IsSupportedPasswordKind(uint8_t mail_type) noexcept {
    return mail_type == 1 || mail_type == 4 || mail_type == 5;
}

} // namespace

RescueCipherTables DefaultSkyCipherTables() noexcept {
    RescueCipherTables t;
    t.alphabet = kDefaultAlphabet;
    t.swap54 = kDefaultSwap54;
    t.encryption_table = kDefaultEncryptionTable;
    return t;
}

std::string MailIdToHex(uint64_t mail_id) {
    char buf[17];
    std::snprintf(buf, sizeof(buf), "%016llx", static_cast<unsigned long long>(mail_id));
    return std::string(buf, 16);
}

std::optional<uint64_t> HexToMailId(std::string_view hex) {
    if (hex.size() != 16) return std::nullopt;
    uint64_t value = 0;
    for (char ch : hex) {
        uint64_t nibble = 0;
        if (ch >= '0' && ch <= '9') {
            nibble = static_cast<uint64_t>(ch - '0');
        } else if (ch >= 'a' && ch <= 'f') {
            nibble = static_cast<uint64_t>(ch - 'a' + 10);
        } else if (ch >= 'A' && ch <= 'F') {
            nibble = static_cast<uint64_t>(ch - 'A' + 10);
        } else {
            return std::nullopt;
        }
        value = (value << 4U) | nibble;
    }
    return value;
}

bool NormalizePassword(std::string_view input,
                       const RescueCipherTables& tables,
                       std::string& out_clean,
                       std::string* error_out) {
    out_clean.clear();
    out_clean.reserve(kRescuePasswordLength);
    for (unsigned char uc : input) {
        if (std::isspace(uc)) continue;
        const char upper = static_cast<char>(std::toupper(uc));
        if (LookupAlphabetIndex(upper, tables) < 0) {
            if (error_out) {
                *error_out = std::string("Invalid Rescue password character: ") + upper;
            }
            return false;
        }
        if (out_clean.size() >= kRescuePasswordLength) {
            if (error_out) {
                *error_out = "Rescue password must be 54 characters (got >54)";
            }
            return false;
        }
        out_clean.push_back(upper);
    }
    if (out_clean.size() != kRescuePasswordLength) {
        if (error_out) {
            *error_out = "Rescue password must be 54 characters (got " +
                         std::to_string(out_clean.size()) + ")";
        }
        return false;
    }
    return true;
}

std::string FormatPassword(std::string_view password, const RescueCipherTables& tables) {
    std::string clean;
    if (!NormalizePassword(password, tables, clean)) {
        return std::string(password);
    }
    std::string out;
    out.reserve(kRescuePasswordLength + 8);
    for (size_t i = 0; i < clean.size(); ++i) {
        if (i > 0) {
            if (i % 18 == 0) {
                out.push_back('\n');
            } else if (i % 6 == 0) {
                out.push_back(' ');
            }
        }
        out.push_back(clean[i]);
    }
    return out;
}

bool EncodeRescuePassword(const RescueMail& mail,
                          const RescueCipherTables& tables,
                          std::string& out_password,
                          std::string* error_out) {
    if (!ValidateCipherTables(tables, error_out)) return false;
    if (!IsSupportedPasswordKind(mail.mail_type)) {
        if (error_out) {
            *error_out = "Unsupported rescue mail_type for password encoding: " +
                         std::to_string(mail.mail_type);
        }
        return false;
    }
    if (mail.dungeon_id > 0x7F || mail.floor > 0x7F || mail.revives_left > 0x0F ||
        mail.reward_item > 0x7FF || mail.reward_param > 0x7FF) {
        if (error_out) *error_out = "RescueMail field out of password bit range";
        return false;
    }

    std::array<uint8_t, 32> plain{};
    size_t bit_pos = 0;
    WriteLsbBits(plain.data(), bit_pos, mail.mail_type, 4);
    WriteLsbBits(plain.data(), bit_pos, mail.dungeon_id, 7);
    WriteLsbBits(plain.data(), bit_pos, mail.floor, 7);
    if (mail.mail_type == 1) {
        WriteLsbBits(plain.data(), bit_pos, mail.dungeon_seed & 0xFFFFFFU, 24);
    }
    WriteLsbBits(plain.data(), bit_pos, mail.mail_id, 64);
    WriteLsbBits(plain.data(), bit_pos, mail.revives_left, 4);

    std::array<uint8_t, 10> name_bytes{};
    const size_t copy_len = std::min<size_t>(mail.team_name.size(), 10);
    if (copy_len > 0) {
        std::memcpy(name_bytes.data(), mail.team_name.data(), copy_len);
    }
    for (uint8_t b : name_bytes) {
        WriteLsbBits(plain.data(), bit_pos, b, 8);
    }

    if (mail.mail_type != 1) {
        WriteLsbBits(plain.data(), bit_pos, mail.reward_param & 0x3FFU, 10);
        WriteLsbBits(plain.data(), bit_pos, mail.reward_item & 0x3FFU, 10);
    }
    WriteLsbBits(plain.data(), bit_pos, mail.rescuer_id, 64);
    WriteLsbBits(plain.data(), bit_pos, mail.version_flags & 1U, 1);
    WriteLsbBits(plain.data(), bit_pos, 1U, 1); // Sky extension flag always set on encode
    if (mail.mail_type != 1) {
        WriteLsbBits(plain.data(), bit_pos, (mail.reward_param >> 10U) & 1U, 1);
        WriteLsbBits(plain.data(), bit_pos, (mail.reward_item >> 10U) & 1U, 1);
    }

    const uint8_t checksum = ComputeRescueChecksum(plain.data());
    CryptRescuePayload(plain.data(), checksum, tables, false);

    std::array<uint8_t, 34> buf{};
    buf[0] = checksum;
    std::memcpy(buf.data() + 1, plain.data(), 32);

    std::array<char, kRescuePasswordLength> raw_chars{};
    for (size_t i = 0; i < kRescuePasswordLength; ++i) {
        size_t char_bit_pos = i * 5;
        const uint8_t sym =
            static_cast<uint8_t>(ReadLsbBits(buf.data(), char_bit_pos, 5));
        raw_chars[i] = tables.alphabet[sym];
    }

    out_password.assign(kRescuePasswordLength, '&');
    for (size_t i = 0; i < kRescuePasswordLength; ++i) {
        out_password[tables.swap54[i]] = raw_chars[i];
    }
    return true;
}

bool DecodeRescuePassword(std::string_view password,
                          const RescueCipherTables& tables,
                          RescueMail& out_mail,
                          std::string* error_out) {
    if (!ValidateCipherTables(tables, error_out)) return false;

    std::string clean;
    if (!NormalizePassword(password, tables, clean, error_out)) return false;

    std::array<uint8_t, 34> buf{};
    for (size_t i = 0; i < kRescuePasswordLength; ++i) {
        const char ch = clean[tables.swap54[i]];
        const int val = LookupAlphabetIndex(ch, tables);
        if (val < 0) {
            if (error_out) *error_out = "Invalid character in Rescue password";
            return false;
        }
        size_t char_bit_pos = i * 5;
        WriteLsbBits(buf.data(), char_bit_pos, static_cast<uint64_t>(val), 5);
    }

    const uint8_t checksum = buf[0];
    std::array<uint8_t, 32> plain{};
    std::memcpy(plain.data(), buf.data() + 1, 32);
    CryptRescuePayload(plain.data(), checksum, tables, true);

    if (ComputeRescueChecksum(plain.data()) != checksum) {
        if (error_out) *error_out = "Invalid Rescue Mail checksum";
        return false;
    }

    RescueMail decoded{};
    size_t bit_pos = 0;
    decoded.mail_type = static_cast<uint8_t>(ReadLsbBits(plain.data(), bit_pos, 4));
    if (!IsSupportedPasswordKind(decoded.mail_type)) {
        if (error_out) {
            *error_out = "Invalid Rescue Mail type code: " + std::to_string(decoded.mail_type);
        }
        return false;
    }
    decoded.dungeon_id = static_cast<uint8_t>(ReadLsbBits(plain.data(), bit_pos, 7));
    decoded.floor = static_cast<uint8_t>(ReadLsbBits(plain.data(), bit_pos, 7));
    if (decoded.mail_type == 1) {
        decoded.dungeon_seed = static_cast<uint32_t>(ReadLsbBits(plain.data(), bit_pos, 24));
    }
    decoded.mail_id = ReadLsbBits(plain.data(), bit_pos, 64);
    decoded.revives_left = static_cast<uint8_t>(ReadLsbBits(plain.data(), bit_pos, 4));

    std::array<char, 10> name_bytes{};
    for (size_t i = 0; i < 10; ++i) {
        name_bytes[i] = static_cast<char>(ReadLsbBits(plain.data(), bit_pos, 8));
    }
    const auto nul = std::find(name_bytes.cbegin(), name_bytes.cend(), '\0');
    decoded.team_name.assign(name_bytes.cbegin(), nul);

    if (decoded.mail_type != 1) {
        decoded.reward_param = static_cast<uint16_t>(ReadLsbBits(plain.data(), bit_pos, 10));
        decoded.reward_item = static_cast<uint16_t>(ReadLsbBits(plain.data(), bit_pos, 10));
    }
    decoded.rescuer_id = ReadLsbBits(plain.data(), bit_pos, 64);
    const uint8_t ver0 = static_cast<uint8_t>(ReadLsbBits(plain.data(), bit_pos, 1));
    const uint8_t ver1 = static_cast<uint8_t>(ReadLsbBits(plain.data(), bit_pos, 1));
    decoded.version_flags = static_cast<uint8_t>((ver1 << 1U) | ver0);

    if (decoded.mail_type != 1 && (decoded.version_flags & 2U) != 0U) {
        const uint16_t param_hi = static_cast<uint16_t>(ReadLsbBits(plain.data(), bit_pos, 1));
        const uint16_t item_hi = static_cast<uint16_t>(ReadLsbBits(plain.data(), bit_pos, 1));
        decoded.reward_param |= static_cast<uint16_t>(param_hi << 10U);
        decoded.reward_item |= static_cast<uint16_t>(item_hi << 10U);
    }
    decoded.is_password_mail = 1;
    out_mail = std::move(decoded);
    return true;
}

SosMailRaw PackRawSosMail(const RescueMail& mail) noexcept {
    SosMailRaw raw{};
    raw[0x00] = mail.mail_type;
    raw[0x04] = mail.dungeon_id;
    raw[0x05] = mail.floor;
    const bool is_sos = (mail.mail_type == static_cast<uint8_t>(RescueMailType::SosRequest) ||
                         mail.mail_type == static_cast<uint8_t>(RescueMailType::SosReceived));
    WriteU32LE(raw.data() + 0x08, is_sos ? (mail.dungeon_seed & 0xFFFFFFU) : 0U);
    WriteU64LE(raw.data() + 0x0C, mail.wfc_id);
    WriteU64LE(raw.data() + 0x14, mail.mail_id);
    raw[0x1C] = mail.revives_left;

    const size_t copy_len = std::min<size_t>(mail.team_name.size(), 10);
    if (copy_len > 0) {
        std::memcpy(raw.data() + 0x1D, mail.team_name.data(), copy_len);
    }

    WriteU16LE(raw.data() + 0xA0, mail.reward_param);
    WriteU16LE(raw.data() + 0xA2, mail.reward_item);
    WriteU64LE(raw.data() + 0xA4, mail.rescuer_id);
    raw[0xAC] = mail.max_rescue_attempts;
    raw[0xAD] = mail.is_password_mail;
    raw[0xAE] = mail.version_flags;
    return raw;
}

RescueMail UnpackRawSosMail(const SosMailRaw& raw) noexcept {
    RescueMail mail{};
    mail.mail_type = raw[0x00];
    mail.dungeon_id = raw[0x04];
    mail.floor = raw[0x05];
    mail.dungeon_seed = ReadU32LE(raw.data() + 0x08) & 0xFFFFFFU;
    mail.wfc_id = ReadU64LE(raw.data() + 0x0C);
    mail.mail_id = ReadU64LE(raw.data() + 0x14);
    mail.revives_left = raw[0x1C];

    size_t name_len = 0;
    while (name_len < 10 && raw[0x1D + name_len] != 0) {
        ++name_len;
    }
    mail.team_name.assign(reinterpret_cast<const char*>(raw.data() + 0x1D), name_len);

    mail.reward_param = ReadU16LE(raw.data() + 0xA0);
    mail.reward_item = ReadU16LE(raw.data() + 0xA2);
    mail.rescuer_id = ReadU64LE(raw.data() + 0xA4);
    mail.max_rescue_attempts = raw[0xAC];
    mail.is_password_mail = raw[0xAD];
    mail.version_flags = raw[0xAE];
    return mail;
}

} // namespace skyrecomp::rescue
