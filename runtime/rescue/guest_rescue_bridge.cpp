#include "guest_rescue_bridge.hpp"

#include <algorithm>
#include <array>
#include <cstring>

namespace skyrecomp::rescue {
namespace {

constexpr uint32_t kMainRamEnd = layout::kMainRamBase + layout::kMainRamSize;
constexpr uint32_t kLdrPcMask = 0xFFFF0000u;
constexpr uint32_t kLdrPcBase = 0xE59F0000u;

bool InStrict4MiBRam(GuestMemoryView mem, uint32_t guest_addr, size_t byte_count) noexcept {
    if (!mem.in_range(guest_addr, byte_count)) return false;
    if (guest_addr < layout::kMainRamBase) return false;
    const uint64_t end = static_cast<uint64_t>(guest_addr) + static_cast<uint64_t>(byte_count);
    return end <= kMainRamEnd;
}

bool IsAligned4(uint32_t addr) noexcept {
    return (addr & 3u) == 0u;
}

uint8_t* WritableSlice(uint8_t* main_ram,
                       size_t main_ram_size,
                       uint32_t guest_addr,
                       size_t byte_count) noexcept {
    GuestMemoryView view(main_ram, main_ram_size);
    if (!InStrict4MiBRam(view, guest_addr, byte_count)) return nullptr;
    return main_ram + (guest_addr - layout::kMainRamBase);
}

bool ReadCipherTablesFromRam(GuestMemoryView mem,
                             const pmdsky::SymbolAddresses& syms,
                             RescueCipherTables& out,
                             std::string* error_out) noexcept {
    const uint8_t* map_ptr = mem.raw_ptr(syms.WONDER_MAIL_BITS_MAP, 32);
    const uint8_t* swap_ptr = mem.raw_ptr(syms.ARM9_UNKNOWN_TABLE__NA_209E12C, 54);
    const uint8_t* enc_ptr = mem.raw_ptr(syms.WONDER_MAIL_ENCRYPTION_TABLE, 256);
    if (!map_ptr || !swap_ptr || !enc_ptr ||
        !InStrict4MiBRam(mem, syms.WONDER_MAIL_BITS_MAP, 32) ||
        !InStrict4MiBRam(mem, syms.ARM9_UNKNOWN_TABLE__NA_209E12C, 54) ||
        !InStrict4MiBRam(mem, syms.WONDER_MAIL_ENCRYPTION_TABLE, 256)) {
        if (error_out) *error_out = "Wonder Mail cipher tables are outside guest Main RAM";
        return false;
    }

    if (static_cast<char>(map_ptr[0]) != '&') {
        if (error_out) *error_out = "Guest Wonder Mail alphabet is not initialized yet";
        return false;
    }

    std::array<bool, 54> seen{};
    for (size_t i = 0; i < 54; ++i) {
        const uint8_t v = swap_ptr[i];
        if (v >= 54 || seen[v]) {
            if (error_out) *error_out = "Guest Wonder Mail swap54 table is invalid";
            return false;
        }
        seen[v] = true;
    }

    for (size_t i = 0; i < 32; ++i) {
        out.alphabet[i] = static_cast<char>(map_ptr[i]);
    }
    std::memcpy(out.swap54.data(), swap_ptr, 54);
    std::memcpy(out.encryption_table.data(), enc_ptr, 256);
    return true;
}

SosMailRaw ReadSlotRaw(GuestMemoryView mem, const RescueMemoryLayout& layout, int slot_index) noexcept {
    SosMailRaw raw{};
    const uint32_t addr = layout.mail_slots_addr + static_cast<uint32_t>(slot_index) * kSosMailRawSize;
    const uint8_t* ptr = mem.raw_ptr(addr, kSosMailRawSize);
    if (ptr) {
        std::memcpy(raw.data(), ptr, kSosMailRawSize);
    }
    return raw;
}

bool WriteSlotRaw(uint8_t* main_ram,
                  size_t main_ram_size,
                  const RescueMemoryLayout& layout,
                  int slot_index,
                  const SosMailRaw& raw) noexcept {
    if (slot_index < 0 || static_cast<size_t>(slot_index) >= kSosMailSlotCount) return false;
    const uint32_t addr = layout.mail_slots_addr + static_cast<uint32_t>(slot_index) * kSosMailRawSize;
    uint8_t* dst = WritableSlice(main_ram, main_ram_size, addr, kSosMailRawSize);
    if (!dst) return false;
    std::memcpy(dst, raw.data(), kSosMailRawSize);
    return true;
}

uint8_t LookupMaxRescueAttempts(GuestMemoryView mem,
                                  const RescueMemoryLayout& layout,
                                  uint8_t dungeon_id) noexcept {
    if (layout.dungeon_restrictions_addr != 0) {
        const uint32_t entry_addr =
            layout.dungeon_restrictions_addr + static_cast<uint32_t>(dungeon_id) * 12u;
        if (InStrict4MiBRam(mem, entry_addr, 5)) {
            const int8_t val = mem.read_or<int8_t>(entry_addr + 4u, 3);
            if (val > 0) return static_cast<uint8_t>(val);
        }
    }
    return 3;
}

bool HistoryContainsMailId(GuestMemoryView mem,
                           const RescueMemoryLayout& layout,
                           uint64_t mail_id) noexcept {
    for (size_t i = 0; i < kHistoryEntryCount; ++i) {
        const uint32_t entry_addr = layout.history_addr + 4u + static_cast<uint32_t>(i * 8u);
        if (mem.read_or<uint64_t>(entry_addr, 0ULL) == mail_id) {
            return true;
        }
    }
    return false;
}

void RecordHistoryMailId(uint8_t* main_ram,
                         size_t main_ram_size,
                         const RescueMemoryLayout& layout,
                         uint64_t mail_id) noexcept {
    uint8_t* hist = WritableSlice(main_ram, main_ram_size, layout.history_addr, kHistoryTableBytes);
    if (!hist) return;

    uint32_t cursor = 0;
    std::memcpy(&cursor, hist, sizeof(cursor));
    const uint32_t slot = cursor % static_cast<uint32_t>(kHistoryEntryCount);
    std::memcpy(hist + 4u + slot * 8u, &mail_id, sizeof(mail_id));
    const uint32_t next_cursor = (slot + 1u) % static_cast<uint32_t>(kHistoryEntryCount);
    std::memcpy(hist, &next_cursor, sizeof(next_cursor));
}

bool EncodeSlotPassword(const RescueMail& mail,
                        const RescueCipherTables& tables,
                        std::string& out_password) {
    RescueMail tmp = mail;
    if (tmp.mail_type == static_cast<uint8_t>(RescueMailType::SosReceived)) {
        tmp.mail_type = static_cast<uint8_t>(RescueMailType::SosRequest);
    } else if (tmp.mail_type == static_cast<uint8_t>(RescueMailType::ThankYouReceived)) {
        tmp.mail_type = static_cast<uint8_t>(RescueMailType::ThankYouTemplate);
    }
    return EncodeRescuePassword(tmp, tables, out_password);
}

bool ValidateWritePreconditions(uint8_t* main_ram,
                                size_t main_ram_size,
                                pmdsky::Region region,
                                RescueMemoryLayout& layout,
                                std::string* error_out) noexcept {
    if (!main_ram || main_ram_size < layout::kMainRamSize) {
        if (error_out) *error_out = "Guest Main RAM is unavailable";
        return false;
    }
    GuestMemoryView mem(main_ram, main_ram_size);
    if (!IsOutsideDungeon(mem, region)) {
        if (error_out) *error_out = "Exit the dungeon before modifying Rescue Mail";
        return false;
    }
    return ResolveRescueMemoryLayout(mem, region, layout, error_out);
}

} // namespace

bool ResolveRescueMemoryLayout(GuestMemoryView mem,
                               pmdsky::Region region,
                               RescueMemoryLayout& out,
                               std::string* error_out) noexcept {
    out = RescueMemoryLayout{};
    if (!mem.valid()) {
        if (error_out) *error_out = "Guest RAM view is invalid";
        return false;
    }

    const auto& syms = pmdsky::Get(region);
    if (!ReadCipherTablesFromRam(mem, syms, out.cipher_tables, error_out)) {
        return false;
    }

    // ARM9 GetSosMailCount + 0x08 is `ldr r1, [pc, #imm]` pointing to SOS_MAIL_STATE pointer literal.
    const uint32_t ldr_addr = syms.GetSosMailCount + 0x08u;
    const auto insn = mem.read<uint32_t>(ldr_addr);
    if (!insn.has_value()) {
        if (error_out) *error_out = "GetSosMailCount is outside guest RAM";
        return false;
    }
    if ((*insn & kLdrPcMask) != kLdrPcBase || ((*insn >> 12u) & 0xFu) != 1u) {
        if (error_out) *error_out = "Unexpected ARM instruction at GetSosMailCount+0x08";
        return false;
    }
    const uint32_t pool_addr = ldr_addr + 8u + (*insn & 0xFFFu);
    const auto state_ptr = mem.read<uint32_t>(pool_addr);
    if (!state_ptr.has_value() || !IsAligned4(*state_ptr) ||
        !InStrict4MiBRam(mem, *state_ptr, 0x0Cu)) {
        if (error_out) *error_out = "Invalid SOS_MAIL_STATE pointer in guest RAM";
        return false;
    }

    const uint32_t mail_slots_ptr = mem.read_or<uint32_t>(*state_ptr + 0x00u, 0u);
    const uint32_t history_ptr = mem.read_or<uint32_t>(*state_ptr + 0x04u, 0u);
    const uint32_t extra_ptr = mem.read_or<uint32_t>(*state_ptr + 0x08u, 0u);

    if (!IsAligned4(mail_slots_ptr) ||
        !InStrict4MiBRam(mem, mail_slots_ptr, kSosMailSlotCount * kSosMailRawSize) ||
        !IsAligned4(history_ptr) ||
        !InStrict4MiBRam(mem, history_ptr, kHistoryTableBytes) ||
        !IsAligned4(extra_ptr) ||
        !InStrict4MiBRam(mem, extra_ptr, kExtraStructBytes)) {
        if (error_out) *error_out = "Friend Rescue mailbox buffers are not initialized in RAM";
        return false;
    }

    // Optional DUNGEON_RESTRICTIONS literal pool at GetMaxRescueAttempts + 0x08 (`ldr r0, [pc, #imm]`)
    const uint32_t max_ldr_addr = syms.GetMaxRescueAttempts + 0x08u;
    if (const auto max_insn = mem.read<uint32_t>(max_ldr_addr); max_insn.has_value()) {
        if ((*max_insn & 0xFFFFF000u) == 0xE59F0000u) {
            const uint32_t max_pool = max_ldr_addr + 8u + (*max_insn & 0xFFFu);
            const uint32_t table_ptr = mem.read_or<uint32_t>(max_pool, 0u);
            if (InStrict4MiBRam(mem, table_ptr, 12u)) {
                out.dungeon_restrictions_addr = table_ptr;
            }
        }
    }

    out.sos_mail_state_addr = *state_ptr;
    out.mail_slots_addr = mail_slots_ptr;
    out.history_addr = history_ptr;
    out.extra_addr = extra_ptr;
    out.valid = true;
    return true;
}

bool IsOutsideDungeon(GuestMemoryView mem, pmdsky::Region region) noexcept {
    if (!mem.valid()) return false;
    const auto& syms = pmdsky::Get(region);
    const auto ptr = mem.read<uint32_t>(syms.DUNGEON_PTR);
    return ptr.has_value() && *ptr == 0u;
}

std::string ReadPlayerTeamName(GuestMemoryView mem, pmdsky::Region region) {
    if (!mem.valid()) return "Explorer";
    const auto& syms = pmdsky::Get(region);
    const uint8_t* ptr = mem.raw_ptr(syms.TEAM_NAME, 10);
    if (!ptr || !InStrict4MiBRam(mem, syms.TEAM_NAME, 10)) {
        return "Explorer";
    }
    size_t len = 0;
    while (len < 10 && ptr[len] != 0) {
        ++len;
    }
    if (len == 0) return "Explorer";
    return std::string(reinterpret_cast<const char*>(ptr), len);
}

MailboxSnapshot ScanMailbox(GuestMemoryView mem, pmdsky::Region region) {
    MailboxSnapshot snap{};
    snap.outside_dungeon = IsOutsideDungeon(mem, region);
    snap.player_team_name = ReadPlayerTeamName(mem, region);

    RescueMemoryLayout layout{};
    if (!ResolveRescueMemoryLayout(mem, region, layout)) {
        return snap;
    }
    snap.valid = true;

    // Slot 0: Player's own SOS (type 1 = active SOS, type 7 = revived after A-OK)
    {
        const RescueMail slot0 = UnpackRawSosMail(ReadSlotRaw(mem, layout, 0));
        if (slot0.mail_type == static_cast<uint8_t>(RescueMailType::SosRequest)) {
            ScannedMail sm{};
            sm.slot_index = 0;
            sm.mail = slot0;
            EncodeSlotPassword(slot0, layout.cipher_tables, sm.password);
            snap.own_sos = std::move(sm);
        } else if (slot0.mail_type == static_cast<uint8_t>(RescueMailType::OwnSosRevived)) {
            snap.own_revived = true;
        }
    }

    // Slot 1: Player's outgoing Thank-You Mail (type 5)
    {
        const RescueMail slot1 = UnpackRawSosMail(ReadSlotRaw(mem, layout, 1));
        if (slot1.mail_type == static_cast<uint8_t>(RescueMailType::ThankYouTemplate)) {
            ScannedMail sm{};
            sm.slot_index = 1;
            sm.mail = slot1;
            EncodeSlotPassword(slot1, layout.cipher_tables, sm.password);
            snap.own_thank_you = std::move(sm);
        }
    }

    // Slots 2..31: Received SOS (2), Completed A-OK (4), Received Thank-You (6)
    for (int slot = 2; slot < static_cast<int>(kSosMailSlotCount); ++slot) {
        const RescueMail entry = UnpackRawSosMail(ReadSlotRaw(mem, layout, slot));
        if (entry.mail_type == static_cast<uint8_t>(RescueMailType::Empty)) {
            ++snap.free_slot_count;
            continue;
        }
        ScannedMail sm{};
        sm.slot_index = slot;
        sm.mail = entry;
        EncodeSlotPassword(entry, layout.cipher_tables, sm.password);
        if (entry.mail_type == static_cast<uint8_t>(RescueMailType::SosReceived)) {
            snap.received_sos.push_back(std::move(sm));
        } else if (entry.mail_type == static_cast<uint8_t>(RescueMailType::AokCompleted)) {
            snap.completed_aok.push_back(std::move(sm));
        } else if (entry.mail_type == static_cast<uint8_t>(RescueMailType::ThankYouReceived)) {
            snap.completed_thank_you.push_back(std::move(sm));
        }
    }
    return snap;
}

bool InjectReceivedSos(uint8_t* main_ram,
                       size_t main_ram_size,
                       pmdsky::Region region,
                       std::string_view password,
                       std::string* error_out) {
    RescueMemoryLayout layout{};
    if (!ValidateWritePreconditions(main_ram, main_ram_size, region, layout, error_out)) {
        return false;
    }

    RescueMail mail{};
    if (!DecodeRescuePassword(password, layout.cipher_tables, mail, error_out)) {
        return false;
    }
    if (mail.mail_type != static_cast<uint8_t>(RescueMailType::SosRequest)) {
        if (error_out) *error_out = "Password is not an SOS Mail request";
        return false;
    }

    GuestMemoryView mem(main_ram, main_ram_size);
    if (HistoryContainsMailId(mem, layout, mail.mail_id)) {
        if (error_out) *error_out = "You have already rescued this SOS mission";
        return false;
    }

    int free_slot = -1;
    for (int slot = 2; slot < static_cast<int>(kSosMailSlotCount); ++slot) {
        const RescueMail existing = UnpackRawSosMail(ReadSlotRaw(mem, layout, slot));
        if (existing.mail_type == static_cast<uint8_t>(RescueMailType::Empty)) {
            if (free_slot < 0) free_slot = slot;
            continue;
        }
        if ((existing.mail_type == static_cast<uint8_t>(RescueMailType::SosReceived) ||
             existing.mail_type == static_cast<uint8_t>(RescueMailType::AokCompleted) ||
             existing.mail_type == static_cast<uint8_t>(RescueMailType::ThankYouReceived)) &&
            existing.mail_id == mail.mail_id) {
            if (error_out) *error_out = "This SOS Mail is already in your mailbox";
            return false;
        }
    }

    if (free_slot < 0) {
        if (error_out) *error_out = "Friend Rescue mailbox is full (all 30 slots occupied)";
        return false;
    }

    mail.mail_type = static_cast<uint8_t>(RescueMailType::SosReceived);
    mail.is_password_mail = 1;
    mail.max_rescue_attempts = LookupMaxRescueAttempts(mem, layout, mail.dungeon_id);

    RecordHistoryMailId(main_ram, main_ram_size, layout, mail.mail_id);
    if (!WriteSlotRaw(main_ram, main_ram_size, layout, free_slot, PackRawSosMail(mail))) {
        if (error_out) *error_out = "Failed to write SOS Mail into guest RAM";
        return false;
    }
    return true;
}

bool InjectReceivedAok(uint8_t* main_ram,
                       size_t main_ram_size,
                       pmdsky::Region region,
                       std::string_view password,
                       std::string* error_out) {
    RescueMemoryLayout layout{};
    if (!ValidateWritePreconditions(main_ram, main_ram_size, region, layout, error_out)) {
        return false;
    }

    RescueMail aok{};
    if (!DecodeRescuePassword(password, layout.cipher_tables, aok, error_out)) {
        return false;
    }
    if (aok.mail_type != static_cast<uint8_t>(RescueMailType::AokCompleted)) {
        if (error_out) *error_out = "Password is not an A-OK Mail completion";
        return false;
    }

    GuestMemoryView mem(main_ram, main_ram_size);
    SosMailRaw slot0_raw = ReadSlotRaw(mem, layout, 0);
    const RescueMail slot0 = UnpackRawSosMail(slot0_raw);
    if (slot0.mail_type != static_cast<uint8_t>(RescueMailType::SosRequest)) {
        if (error_out) *error_out = "No active outgoing SOS Mail in Slot 0 awaiting revival";
        return false;
    }
    if (slot0.mail_id != aok.mail_id ||
        slot0.dungeon_id != aok.dungeon_id ||
        slot0.floor != aok.floor) {
        if (error_out) *error_out = "A-OK Mail does not match your pending SOS request";
        return false;
    }

    // Apply exact ov03 0x233EB40 mutation:
    // 1. Mark Slot 0 as revived (type 7) and propagate rescuer's version_flags.
    slot0_raw[0x00] = static_cast<uint8_t>(RescueMailType::OwnSosRevived);
    slot0_raw[0xAE] = aok.version_flags;
    if (!WriteSlotRaw(main_ram, main_ram_size, layout, 0, slot0_raw)) {
        if (error_out) *error_out = "Failed to update Slot 0 SOS state";
        return false;
    }

    // 2. Clear helper monster (0x44 bytes) and set optional reward item (6 bytes at +0x44).
    uint8_t* extra = WritableSlice(main_ram, main_ram_size, layout.extra_addr, kExtraStructBytes);
    if (!extra) {
        if (error_out) *error_out = "Failed to access Friend Rescue extra buffer";
        return false;
    }
    std::memset(extra, 0, kExtraStructBytes);
    if (aok.reward_item != 0) {
        const uint16_t flags = 1;
        std::memcpy(extra + 0x44, &flags, sizeof(flags));
        std::memcpy(extra + 0x46, &aok.reward_param, sizeof(aok.reward_param));
        std::memcpy(extra + 0x48, &aok.reward_item, sizeof(aok.reward_item));
    }

    // 3. Populate Slot 1 with outgoing Thank-You Mail template (type 5).
    RescueMail ty = aok;
    ty.mail_type = static_cast<uint8_t>(RescueMailType::ThankYouTemplate);
    ty.is_password_mail = 1;
    ty.max_rescue_attempts = LookupMaxRescueAttempts(mem, layout, aok.dungeon_id);
    if (!WriteSlotRaw(main_ram, main_ram_size, layout, 1, PackRawSosMail(ty))) {
        if (error_out) *error_out = "Failed to write Thank-You template into Slot 1";
        return false;
    }
    return true;
}

bool InjectReceivedThankYou(uint8_t* main_ram,
                            size_t main_ram_size,
                            pmdsky::Region region,
                            std::string_view password,
                            std::string* error_out) {
    RescueMemoryLayout layout{};
    if (!ValidateWritePreconditions(main_ram, main_ram_size, region, layout, error_out)) {
        return false;
    }

    RescueMail ty{};
    if (!DecodeRescuePassword(password, layout.cipher_tables, ty, error_out)) {
        return false;
    }
    if (ty.mail_type != static_cast<uint8_t>(RescueMailType::ThankYouTemplate)) {
        if (error_out) *error_out = "Password is not a Thank-You Mail";
        return false;
    }

    GuestMemoryView mem(main_ram, main_ram_size);
    int match_slot = -1;
    for (int slot = 2; slot < static_cast<int>(kSosMailSlotCount); ++slot) {
        const RescueMail existing = UnpackRawSosMail(ReadSlotRaw(mem, layout, slot));
        if (existing.mail_type == static_cast<uint8_t>(RescueMailType::AokCompleted) &&
            existing.mail_id == ty.mail_id &&
            existing.rescuer_id == ty.rescuer_id &&
            existing.dungeon_id == ty.dungeon_id &&
            existing.floor == ty.floor) {
            match_slot = slot;
            break;
        }
    }
    if (match_slot < 0) {
        if (error_out) {
            *error_out = "No matching completed A-OK Mail found for this Thank-You reward";
        }
        return false;
    }

    ty.mail_type = static_cast<uint8_t>(RescueMailType::ThankYouReceived);
    ty.is_password_mail = 1;
    ty.max_rescue_attempts = LookupMaxRescueAttempts(mem, layout, ty.dungeon_id);
    if (!WriteSlotRaw(main_ram, main_ram_size, layout, match_slot, PackRawSosMail(ty))) {
        if (error_out) *error_out = "Failed to write Thank-You Mail into guest RAM";
        return false;
    }
    return true;
}

bool InjectPasswordAuto(uint8_t* main_ram,
                        size_t main_ram_size,
                        pmdsky::Region region,
                        std::string_view password,
                        InjectedPasswordKind* kind_out,
                        RescueMail* mail_out,
                        std::string* error_out) {
    if (kind_out) *kind_out = InjectedPasswordKind::None;
    RescueMemoryLayout layout{};
    if (!ValidateWritePreconditions(main_ram, main_ram_size, region, layout, error_out)) {
        return false;
    }

    RescueMail decoded{};
    if (!DecodeRescuePassword(password, layout.cipher_tables, decoded, error_out)) {
        return false;
    }
    if (mail_out) *mail_out = decoded;

    if (decoded.mail_type == static_cast<uint8_t>(RescueMailType::SosRequest)) {
        if (!InjectReceivedSos(main_ram, main_ram_size, region, password, error_out)) return false;
        if (kind_out) *kind_out = InjectedPasswordKind::SosRequest;
        return true;
    }
    if (decoded.mail_type == static_cast<uint8_t>(RescueMailType::AokCompleted)) {
        if (!InjectReceivedAok(main_ram, main_ram_size, region, password, error_out)) return false;
        if (kind_out) *kind_out = InjectedPasswordKind::AokCompletion;
        return true;
    }
    if (decoded.mail_type == static_cast<uint8_t>(RescueMailType::ThankYouTemplate)) {
        if (!InjectReceivedThankYou(main_ram, main_ram_size, region, password, error_out)) return false;
        if (kind_out) *kind_out = InjectedPasswordKind::ThankYouReceipt;
        return true;
    }
    if (error_out) *error_out = "Unsupported Rescue Mail password kind";
    return false;
}

} // namespace skyrecomp::rescue
