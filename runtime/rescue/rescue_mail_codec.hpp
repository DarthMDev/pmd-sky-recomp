#pragma once

#include <array>
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>

namespace skyrecomp::rescue {

inline constexpr size_t kRescuePasswordLength = 54;
inline constexpr size_t kSosMailRawSize = 0xB0; // 176 bytes

enum class RescueMailType : uint8_t {
    Empty = 0,
    SosRequest = 1,       // Slot 0 outgoing SOS / password kind 1
    SosReceived = 2,      // Slots 2..31 received SOS waiting to be attempted
    AokCompleted = 4,     // Slots 2..31 cleared rescue / password kind 4
    ThankYouTemplate = 5, // Slot 1 outgoing Thank-You / password kind 5
    ThankYouReceived = 6, // Slots 2..31 received Thank-You
    OwnSosRevived = 7,    // Slot 0 after A-OK applied
};

/// Authentic Explorers of Sky Wonder Mail / Friend Rescue cipher tables.
struct RescueCipherTables {
    std::array<char, 32> alphabet{};
    std::array<uint8_t, 54> swap54{};
    std::array<uint8_t, 256> encryption_table{};
};

/// Returns built-in authentic Explorers of Sky cipher tables (for unit tests / offline tools).
[[nodiscard]] RescueCipherTables DefaultSkyCipherTables() noexcept;

/// Decoded/logical Friend Rescue mail payload matching ARM9 `sos_mail` (0xB0 bytes).
struct RescueMail {
    uint8_t mail_type = 0;       // +0x00: 1 = SOS, 4 = A-OK, 5 = Thank-You (password kinds)
    uint8_t dungeon_id = 0;      // +0x04
    uint8_t floor = 0;           // +0x05
    uint32_t dungeon_seed = 0;   // +0x08 (24-bit PRNG preseed, SOS only)
    uint64_t wfc_id = 0;         // +0x0C
    uint64_t mail_id = 0;        // +0x14
    uint8_t revives_left = 3;    // +0x1C (0..15)
    std::string team_name;       // +0x1D (up to 10 chars)
    uint16_t reward_param = 0;   // +0xA0 (11-bit item param/quantity)
    uint16_t reward_item = 0;    // +0xA2 (11-bit item ID)
    uint64_t rescuer_id = 0;     // +0xA4
    uint8_t max_rescue_attempts = 3; // +0xAC
    uint8_t is_password_mail = 1;    // +0xAD
    uint8_t version_flags = 2;       // +0xAE (bit 1 = Sky)
};

using SosMailRaw = std::array<uint8_t, kSosMailRawSize>;

/// Formats a 64-bit mail or rescuer ID as 16 lowercase hexadecimal digits.
[[nodiscard]] std::string MailIdToHex(uint64_t mail_id);

/// Parses 16 hexadecimal characters into a 64-bit mail or rescuer ID.
[[nodiscard]] std::optional<uint64_t> HexToMailId(std::string_view hex);

/// Strips whitespace, uppercases ASCII letters, and checks 54-char length + charset.
[[nodiscard]] bool NormalizePassword(std::string_view input,
                                     const RescueCipherTables& tables,
                                     std::string& out_clean,
                                     std::string* error_out = nullptr);

/// Formats a valid 54-character password into 3 lines of 3x6 character groups.
[[nodiscard]] std::string FormatPassword(std::string_view password,
                                         const RescueCipherTables& tables = DefaultSkyCipherTables());

/// Encodes a RescueMail (`mail_type` 1, 4, or 5) into a 54-character EoS password.
[[nodiscard]] bool EncodeRescuePassword(const RescueMail& mail,
                                        const RescueCipherTables& tables,
                                        std::string& out_password,
                                        std::string* error_out = nullptr);

/// Decodes and checksum-verifies a 54-character EoS Rescue password.
[[nodiscard]] bool DecodeRescuePassword(std::string_view password,
                                        const RescueCipherTables& tables,
                                        RescueMail& out_mail,
                                        std::string* error_out = nullptr);

/// Serializes a RescueMail into the 176-byte (0xB0) guest RAM `sos_mail` struct layout.
[[nodiscard]] SosMailRaw PackRawSosMail(const RescueMail& mail) noexcept;

/// Reads a 176-byte (0xB0) guest RAM `sos_mail` struct into a RescueMail.
[[nodiscard]] RescueMail UnpackRawSosMail(const SosMailRaw& raw) noexcept;

} // namespace skyrecomp::rescue
