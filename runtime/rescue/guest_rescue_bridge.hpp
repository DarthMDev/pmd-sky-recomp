#pragma once

#include "rescue_mail_codec.hpp"
#include "skyrecomp/guest_mem.hpp"
#include "skyrecomp/pmdsky_addrs.hpp"

#include <cstddef>
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace skyrecomp::rescue {

inline constexpr size_t kSosMailSlotCount = 32;
inline constexpr size_t kHistoryEntryCount = 32;
inline constexpr size_t kHistoryTableBytes = 4 + kHistoryEntryCount * 8; // 0x104
inline constexpr size_t kExtraStructBytes = 0x4A;                      // Helper monster (0x44) + item (0x06)

/// Resolved guest RAM pointers and live cipher tables for Friend Rescue state.
struct RescueMemoryLayout {
    uint32_t sos_mail_state_addr = 0;
    uint32_t mail_slots_addr = 0;         // struct sos_mail[32] (32 * 0xB0 = 0x1600 bytes)
    uint32_t history_addr = 0;            // { uint32_t cursor; uint64_t ids[32]; }
    uint32_t extra_addr = 0;              // 0x4A bytes (helper monster + thank-you item)
    uint32_t dungeon_restrictions_addr = 0;
    RescueCipherTables cipher_tables{};
    bool valid = false;
};

struct ScannedMail {
    int slot_index = -1;
    RescueMail mail{};
    std::string password; // Canonical 54-char EoS password representation
};

struct MailboxSnapshot {
    bool valid = false;
    bool outside_dungeon = false;
    std::string player_team_name;
    int free_slot_count = 0;
    std::optional<ScannedMail> own_sos;          // Slot 0 if mail_type == 1
    bool own_revived = false;                    // Slot 0 if mail_type == 7
    std::optional<ScannedMail> own_thank_you;    // Slot 1 if mail_type == 5
    std::vector<ScannedMail> received_sos;       // Slots 2..31 with mail_type == 2
    std::vector<ScannedMail> completed_aok;      // Slots 2..31 with mail_type == 4
    std::vector<ScannedMail> completed_thank_you;// Slots 2..31 with mail_type == 6
};

enum class InjectedPasswordKind {
    None = 0,
    SosRequest,
    AokCompletion,
    ThankYouReceipt,
};

/// Resolves guest RAM Friend Rescue table pointers via ARM9 literal pools and reads cipher tables.
[[nodiscard]] bool ResolveRescueMemoryLayout(GuestMemoryView mem,
                                             pmdsky::Region region,
                                             RescueMemoryLayout& out,
                                             std::string* error_out = nullptr) noexcept;

/// Returns true only when `DUNGEON_PTR` in guest RAM is 0 (player is in ground/menu mode).
[[nodiscard]] bool IsOutsideDungeon(GuestMemoryView mem,
                                    pmdsky::Region region) noexcept;

/// Reads the player's team name (max 10 chars) from guest RAM, falling back to "Explorer".
[[nodiscard]] std::string ReadPlayerTeamName(GuestMemoryView mem,
                                             pmdsky::Region region);

/// Non-mutating scan of the player's Friend Rescue mailbox in live guest RAM.
[[nodiscard]] MailboxSnapshot ScanMailbox(GuestMemoryView mem,
                                          pmdsky::Region region);

/// Validates and injects a 54-char SOS password into slots 2..31 + history ring buffer.
[[nodiscard]] bool InjectReceivedSos(uint8_t* main_ram,
                                     size_t main_ram_size,
                                     pmdsky::Region region,
                                     std::string_view password,
                                     std::string* error_out = nullptr);

/// Validates and applies a 54-char A-OK password to Slot 0 (revive), Slot 1 (Thank-You), and extra item.
[[nodiscard]] bool InjectReceivedAok(uint8_t* main_ram,
                                     size_t main_ram_size,
                                     pmdsky::Region region,
                                     std::string_view password,
                                     std::string* error_out = nullptr);

/// Validates and injects a 54-char Thank-You password into the matching completed rescue slot (2..31).
[[nodiscard]] bool InjectReceivedThankYou(uint8_t* main_ram,
                                          size_t main_ram_size,
                                          pmdsky::Region region,
                                          std::string_view password,
                                          std::string* error_out = nullptr);

/// Decodes a 54-char Rescue password and dispatches to SOS, A-OK, or Thank-You injection.
[[nodiscard]] bool InjectPasswordAuto(uint8_t* main_ram,
                                      size_t main_ram_size,
                                      pmdsky::Region region,
                                      std::string_view password,
                                      InjectedPasswordKind* kind_out = nullptr,
                                      RescueMail* mail_out = nullptr,
                                      std::string* error_out = nullptr);

} // namespace skyrecomp::rescue
