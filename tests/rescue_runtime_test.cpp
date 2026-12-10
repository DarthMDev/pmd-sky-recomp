#include "rescue/guest_rescue_bridge.hpp"
#include "rescue/online_rescue_service.hpp"
#include "rescue/rescue_http_client.hpp"
#include "rescue/rescue_mail_codec.hpp"
#include "skyrecomp/pmdsky_addrs.hpp"

#include <algorithm>
#include <cassert>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <iostream>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace {

using namespace skyrecomp;
using namespace skyrecomp::rescue;

void WriteU32(std::vector<uint8_t>& ram, uint32_t guest_addr, uint32_t value) {
    assert(guest_addr >= layout::kMainRamBase);
    const size_t offset = static_cast<size_t>(guest_addr - layout::kMainRamBase);
    assert(offset + 4 <= ram.size());
    std::memcpy(ram.data() + offset, &value, sizeof(value));
}

void WriteBytes(std::vector<uint8_t>& ram, uint32_t guest_addr, const void* src, size_t len) {
    assert(guest_addr >= layout::kMainRamBase);
    const size_t offset = static_cast<size_t>(guest_addr - layout::kMainRamBase);
    assert(offset + len <= ram.size());
    std::memcpy(ram.data() + offset, src, len);
}

std::vector<uint8_t> CreateSyntheticRam(pmdsky::Region region,
                                        uint32_t* out_slots_addr = nullptr,
                                        uint32_t* out_history_addr = nullptr,
                                        uint32_t* out_extra_addr = nullptr) {
    std::vector<uint8_t> ram(layout::kMainRamSize, 0);
    const auto& syms = pmdsky::Get(region);
    const RescueCipherTables tables = DefaultSkyCipherTables();

    WriteBytes(ram, syms.WONDER_MAIL_BITS_MAP, tables.alphabet.data(), tables.alphabet.size());
    WriteBytes(ram, syms.ARM9_UNKNOWN_TABLE__NA_209E12C, tables.swap54.data(), tables.swap54.size());
    WriteBytes(ram, syms.WONDER_MAIL_ENCRYPTION_TABLE, tables.encryption_table.data(), tables.encryption_table.size());

    const char team_name[10] = "Pokepals\0";
    WriteBytes(ram, syms.TEAM_NAME, team_name, sizeof(team_name));
    WriteU32(ram, syms.DUNGEON_PTR, 0u);

    constexpr uint32_t kStateAddr = 0x02100000u;
    constexpr uint32_t kSlotsAddr = 0x02101000u;
    constexpr uint32_t kHistoryAddr = 0x02103000u;
    constexpr uint32_t kExtraAddr = 0x02103200u;
    constexpr uint32_t kRestrictionsAddr = 0x02104000u;

    // ARM9 literal pool pattern: `ldr r1, [pc, #0x10]` at GetSosMailCount + 0x08 -> GetSosMailCount + 0x20
    WriteU32(ram, syms.GetSosMailCount + 0x08u, 0xE59F1010u);
    WriteU32(ram, syms.GetSosMailCount + 0x20u, kStateAddr);

    WriteU32(ram, kStateAddr + 0x00u, kSlotsAddr);
    WriteU32(ram, kStateAddr + 0x04u, kHistoryAddr);
    WriteU32(ram, kStateAddr + 0x08u, kExtraAddr);

    // Optional DUNGEON_RESTRICTIONS: `ldr r0, [pc, #0x10]` at GetMaxRescueAttempts + 0x08
    WriteU32(ram, syms.GetMaxRescueAttempts + 0x08u, 0xE59F0010u);
    WriteU32(ram, syms.GetMaxRescueAttempts + 0x20u, kRestrictionsAddr);
    // Dungeon 12 & 20 restriction byte: max_rescue_attempts lives at offset +4 of the 12-byte entry
    const uint8_t five = 5;
    WriteBytes(ram, kRestrictionsAddr + 12u * 12u + 4u, &five, 1);
    WriteBytes(ram, kRestrictionsAddr + 20u * 12u + 4u, &five, 1);

    if (out_slots_addr) *out_slots_addr = kSlotsAddr;
    if (out_history_addr) *out_history_addr = kHistoryAddr;
    if (out_extra_addr) *out_extra_addr = kExtraAddr;
    return ram;
}

class ScopedTempDir {
public:
    explicit ScopedTempDir(std::string_view prefix) {
        static uint64_t seq = 0;
        const auto ticks = static_cast<unsigned long long>(
            std::chrono::steady_clock::now().time_since_epoch().count());
        path_ = std::filesystem::temp_directory_path() /
                (std::string(prefix) + "_" + std::to_string(ticks) + "_" + std::to_string(++seq));
        std::error_code ec;
        std::filesystem::create_directories(path_, ec);
    }
    ~ScopedTempDir() {
        std::error_code ec;
        std::filesystem::remove_all(path_, ec);
    }
    [[nodiscard]] const std::filesystem::path& path() const noexcept { return path_; }

private:
    std::filesystem::path path_;
};

template <typename Pred>
bool PumpUntil(OnlineRescueService& svc,
               std::vector<uint8_t>& ram,
               pmdsky::Region region,
               uint64_t& now_ms,
               Pred pred) {
    for (int i = 0; i < 400; ++i) {
        svc.Tick(ram.data(), ram.size(), region, now_ms);
        if (pred()) return true;
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
        now_ms += 500;
    }
    svc.Tick(ram.data(), ram.size(), region, now_ms);
    return pred();
}

void TestCodecRoundTrips() {
    const RescueCipherTables tables = DefaultSkyCipherTables();

    RescueMail sos;
    sos.mail_type = 1;
    sos.dungeon_id = 20;
    sos.floor = 12;
    sos.dungeon_seed = 0xABCDEFu;
    sos.mail_id = 0x1122334455667788ULL;
    sos.revives_left = 4;
    sos.team_name = "Sunflora";
    sos.version_flags = 2;

    std::string sos_pwd;
    std::string err;
    assert(EncodeRescuePassword(sos, tables, sos_pwd, &err));
    assert(sos_pwd.size() == kRescuePasswordLength);

    const std::string formatted = FormatPassword(sos_pwd, tables);
    assert(formatted.find('\n') != std::string::npos);

    RescueMail decoded_sos;
    assert(DecodeRescuePassword(formatted, tables, decoded_sos, &err));
    assert(decoded_sos.mail_type == 1);
    assert(decoded_sos.dungeon_id == 20);
    assert(decoded_sos.floor == 12);
    assert(decoded_sos.dungeon_seed == 0xABCDEFu);
    assert(decoded_sos.mail_id == 0x1122334455667788ULL);
    assert(decoded_sos.revives_left == 4);
    assert(decoded_sos.team_name == "Sunflora");

    // Tamper 1 character -> checksum or structural decode must reject
    std::string corrupted = sos_pwd;
    corrupted[10] = (corrupted[10] == 'Q') ? 'R' : 'Q';
    assert(!DecodeRescuePassword(corrupted, tables, decoded_sos, &err));

    // A-OK & Thank-You passwords
    RescueMail aok = sos;
    aok.mail_type = 4;
    aok.rescuer_id = 0xCAFEBABE12345678ULL;
    aok.team_name = "Grovyle";
    std::string aok_pwd;
    assert(EncodeRescuePassword(aok, tables, aok_pwd, &err));

    RescueMail decoded_aok;
    assert(DecodeRescuePassword(aok_pwd, tables, decoded_aok, &err));
    assert(decoded_aok.mail_type == 4);
    assert(decoded_aok.mail_id == sos.mail_id);
    assert(decoded_aok.rescuer_id == 0xCAFEBABE12345678ULL);
    assert(decoded_aok.team_name == "Grovyle");

    RescueMail ty = aok;
    ty.mail_type = 5;
    ty.reward_item = 115; // Reviver Seed or Golden Seed range (11-bit)
    ty.reward_param = 2;
    ty.team_name = "Sunflora";
    std::string ty_pwd;
    assert(EncodeRescuePassword(ty, tables, ty_pwd, &err));

    RescueMail decoded_ty;
    assert(DecodeRescuePassword(ty_pwd, tables, decoded_ty, &err));
    assert(decoded_ty.mail_type == 5);
    assert(decoded_ty.reward_item == 115);
    assert(decoded_ty.reward_param == 2);
    assert(decoded_ty.rescuer_id == 0xCAFEBABE12345678ULL);

    // 0xB0 raw struct round-trip
    const SosMailRaw raw = PackRawSosMail(ty);
    const RescueMail unpacked = UnpackRawSosMail(raw);
    assert(unpacked.mail_type == 5);
    assert(unpacked.mail_id == ty.mail_id);
    assert(unpacked.rescuer_id == ty.rescuer_id);
    assert(unpacked.reward_item == 115);
    assert(unpacked.reward_param == 2);
}

void TestGuestBridgeRegion(pmdsky::Region region) {
    uint32_t slots_addr = 0;
    uint32_t history_addr = 0;
    uint32_t extra_addr = 0;
    std::vector<uint8_t> ram = CreateSyntheticRam(region, &slots_addr, &history_addr, &extra_addr);
    const auto& syms = pmdsky::Get(region);
    const RescueCipherTables tables = DefaultSkyCipherTables();

    RescueMemoryLayout mem_layout;
    std::string err;
    assert(ResolveRescueMemoryLayout(GuestMemoryView(ram.data(), ram.size()), region, mem_layout, &err));
    assert(mem_layout.valid);
    assert(mem_layout.mail_slots_addr == slots_addr);

    assert(ReadPlayerTeamName(GuestMemoryView(ram.data(), ram.size()), region) == "Pokepals");
    assert(IsOutsideDungeon(GuestMemoryView(ram.data(), ram.size()), region));

    // Seed Slot 0 with outgoing SOS
    RescueMail own_sos;
    own_sos.mail_type = 1;
    own_sos.dungeon_id = 20;
    own_sos.floor = 9;
    own_sos.dungeon_seed = 0x123456u;
    own_sos.mail_id = 0x9988776655443322ULL;
    own_sos.revives_left = 3;
    own_sos.team_name = "Pokepals";
    const SosMailRaw raw_own = PackRawSosMail(own_sos);
    WriteBytes(ram, slots_addr, raw_own.data(), raw_own.size());

    MailboxSnapshot snap = ScanMailbox(GuestMemoryView(ram.data(), ram.size()), region);
    assert(snap.valid);
    assert(snap.own_sos.has_value());
    assert(snap.own_sos->slot_index == 0);
    assert(snap.free_slot_count == 30);

    // Reject writes while inside a dungeon (`DUNGEON_PTR != 0`)
    WriteU32(ram, syms.DUNGEON_PTR, 0x02200000u);
    RescueMail foreign_sos;
    foreign_sos.mail_type = 1;
    foreign_sos.dungeon_id = 12;
    foreign_sos.floor = 4;
    foreign_sos.dungeon_seed = 0x00BEEFu;
    foreign_sos.mail_id = 0x0102030405060708ULL;
    foreign_sos.team_name = "FriendA";
    std::string foreign_pwd;
    assert(EncodeRescuePassword(foreign_sos, tables, foreign_pwd, &err));

    assert(!InjectReceivedSos(ram.data(), ram.size(), region, foreign_pwd, &err));
    assert(err.find("dungeon") != std::string::npos);

    // Exit dungeon and inject SOS -> slot 2 populated + history ring buffer updated + duplicate blocked
    WriteU32(ram, syms.DUNGEON_PTR, 0u);
    assert(InjectReceivedSos(ram.data(), ram.size(), region, foreign_pwd, &err));
    assert(!InjectReceivedSos(ram.data(), ram.size(), region, foreign_pwd, &err)); // Duplicate mail_id rejected

    snap = ScanMailbox(GuestMemoryView(ram.data(), ram.size()), region);
    assert(snap.received_sos.size() == 1);
    assert(snap.received_sos[0].slot_index == 2);
    assert(snap.received_sos[0].mail.dungeon_seed == 0x00BEEFu);
    assert(snap.received_sos[0].mail.max_rescue_attempts == 5);
    assert(snap.free_slot_count == 29);

    // Apply matching A-OK for Slot 0 -> Slot 0 becomes OwnSosRevived (7), Slot 1 becomes ThankYouTemplate (5)
    RescueMail aok = own_sos;
    aok.mail_type = 4;
    aok.rescuer_id = 0xFEDCBA9876543210ULL;
    aok.team_name = "Helper";
    std::string aok_pwd;
    assert(EncodeRescuePassword(aok, tables, aok_pwd, &err));
    assert(InjectReceivedAok(ram.data(), ram.size(), region, aok_pwd, &err));

    snap = ScanMailbox(GuestMemoryView(ram.data(), ram.size()), region);
    assert(!snap.own_sos.has_value());
    assert(snap.own_revived);
    assert(snap.own_thank_you.has_value());
    assert(snap.own_thank_you->mail.rescuer_id == 0xFEDCBA9876543210ULL);

    // Simulate Slot 2 completed by rescuer -> mail_type becomes 4 (AokCompleted) and rescuer receives Thank-You
    RescueMail helper_completed = foreign_sos;
    helper_completed.mail_type = 4;
    helper_completed.rescuer_id = 0x0A0B0C0D0E0F1011ULL;
    helper_completed.team_name = "Pokepals";
    const SosMailRaw raw_completed = PackRawSosMail(helper_completed);
    WriteBytes(ram, slots_addr + 2u * kSosMailRawSize, raw_completed.data(), raw_completed.size());

    RescueMail ty_reply = helper_completed;
    ty_reply.mail_type = 5;
    ty_reply.reward_item = 73;
    ty_reply.reward_param = 1;
    ty_reply.team_name = "FriendA";
    std::string ty_reply_pwd;
    assert(EncodeRescuePassword(ty_reply, tables, ty_reply_pwd, &err));
    assert(InjectReceivedThankYou(ram.data(), ram.size(), region, ty_reply_pwd, &err));

    snap = ScanMailbox(GuestMemoryView(ram.data(), ram.size()), region);
    assert(snap.completed_thank_you.size() == 1);
    assert(snap.completed_thank_you[0].mail.reward_item == 73);
}

void TestOnlineServiceLifecycleAndPersistence() {
    ScopedTempDir tmp_dir("sky_rescue_lifecycle");
    const std::filesystem::path state_path = tmp_dir.path() / "state.json";

    const RescueCipherTables tables = DefaultSkyCipherTables();

    // Prepare foreign SOS for the board + A-OK for player's own SOS
    RescueMail other_sos;
    other_sos.mail_type = 1;
    other_sos.dungeon_id = 14;
    other_sos.floor = 7;
    other_sos.dungeon_seed = 0x55AA11u;
    other_sos.mail_id = 0x3333444455556666ULL;
    other_sos.team_name = "Pika";
    std::string other_sos_pwd;
    assert(EncodeRescuePassword(other_sos, tables, other_sos_pwd));

    std::vector<uint8_t> ram = CreateSyntheticRam(pmdsky::Region::NA);
    uint32_t slots_addr = 0;
    {
        RescueMemoryLayout layout_tmp;
        assert(ResolveRescueMemoryLayout(GuestMemoryView(ram.data(), ram.size()), pmdsky::Region::NA, layout_tmp));
        slots_addr = layout_tmp.mail_slots_addr;
    }

    // Seed Slot 0 with player's own SOS
    RescueMail own_sos;
    own_sos.mail_type = 1;
    own_sos.dungeon_id = 20;
    own_sos.floor = 11;
    own_sos.dungeon_seed = 0x224466u;
    own_sos.mail_id = 0xAAAABBBBCCCCDDDDULL;
    own_sos.team_name = "Pokepals";
    const SosMailRaw raw_own = PackRawSosMail(own_sos);
    WriteBytes(ram, slots_addr, raw_own.data(), raw_own.size());

    RescueMail own_aok = own_sos;
    own_aok.mail_type = 4;
    own_aok.rescuer_id = 0x1234123412341234ULL;
    own_aok.team_name = "Wiggly";
    std::string own_aok_pwd;
    assert(EncodeRescuePassword(own_aok, tables, own_aok_pwd));

    struct MockServerState {
        std::mutex mu;
        bool own_posted = false;
        bool other_claimed = false;
        std::string uploaded_aok;
        std::string uploaded_ty;
    } mock;

    HttpTransportFn transport = [&](const HttpRequest& req) -> HttpResponse {
        std::lock_guard<std::mutex> lock(mock.mu);
        if (req.method == "POST" && req.url == "https://rescue.example/v1/rescues") {
            mock.own_posted = true;
            return HttpResponse{
                201,
                "{\"id\":\"sos-uuid-1\",\"owner_token\":\"own-tok-1\",\"status\":\"open\"}",
                "",
            };
        }
        if (req.method == "GET" && req.url.find("/v1/rescues?status=open") != std::string::npos) {
            return HttpResponse{
                200,
                "{\"rescues\":[{\"id\":\"board-uuid-2\",\"mail_id_hex\":\"3333444455556666\","
                "\"dungeon_id\":14,\"floor\":7,\"team_name\":\"Pika\",\"revives_left\":3,\"status\":\"open\"}]}",
                "",
            };
        }
        if (req.method == "POST" && req.url == "https://rescue.example/v1/rescues/board-uuid-2/claim") {
            mock.other_claimed = true;
            return HttpResponse{
                200,
                "{\"id\":\"board-uuid-2\",\"claim_token\":\"claim-tok-2\",\"mail_id_hex\":\"3333444455556666\","
                "\"sos_password\":\"" + other_sos_pwd + "\",\"dungeon_id\":14,\"floor\":7,\"team_name\":\"Pika\"}",
                "",
            };
        }
        if (req.method == "POST" && req.url == "https://rescue.example/v1/rescues/board-uuid-2/complete") {
            mock.uploaded_aok = req.body;
            return HttpResponse{200, "{\"status\":\"completed\"}", ""};
        }
        if (req.method == "POST" && req.url == "https://rescue.example/v1/rescues/sos-uuid-1/thank-you") {
            mock.uploaded_ty = req.body;
            return HttpResponse{200, "{\"status\":\"completed\"}", ""};
        }
        if (req.method == "GET" && req.url == "https://rescue.example/v1/rescues/sos-uuid-1") {
            return HttpResponse{
                200,
                "{\"rescue\":{\"id\":\"sos-uuid-1\",\"status\":\"completed\","
                "\"rescuer_team_name\":\"Wiggly\",\"aok_password\":\"" + own_aok_pwd + "\"}}",
                "",
            };
        }
        if (req.method == "GET" && req.url == "https://rescue.example/v1/rescues/board-uuid-2") {
            return HttpResponse{
                200,
                "{\"rescue\":{\"id\":\"board-uuid-2\",\"status\":\"completed\"}}",
                "",
            };
        }
        return HttpResponse{404, "{\"error\":\"not found\"}", ""};
    };

    uint64_t now_ms = 20000;
    {
        OnlineRescueService svc(transport);
        std::string cfg_err;
        assert(svc.Configure("https://rescue.example/", true, true, state_path, &cfg_err));

        // 1. Auto-post own SOS + poll own SOS -> injects A-OK -> revives Slot 0 & generates Slot 1 Thank-You -> auto-uploads Thank-You!
        assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
            std::lock_guard<std::mutex> lock(mock.mu);
            return mock.own_posted && !mock.uploaded_ty.empty();
        }));

        // Verify Slot 0 revived in RAM
        MailboxSnapshot snap = ScanMailbox(GuestMemoryView(ram.data(), ram.size()), pmdsky::Region::NA);
        assert(snap.own_revived);
        assert(snap.own_thank_you.has_value());

        // 2. Refresh board -> claim foreign SOS -> injected into Slot 2!
        assert(svc.RequestRefreshBoard(&cfg_err));
        assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
            return svc.GetSnapshot().board.size() == 1;
        }));
        assert(svc.RequestClaimBoardEntry(0, &cfg_err));
        assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
            std::lock_guard<std::mutex> lock(mock.mu);
            return mock.other_claimed && svc.GetSnapshot().active_claim_count == 1;
        }));

        // 3. Complete claimed SOS in Slot 2 -> OnlineRescueService auto-uploads A-OK!
        RescueMail completed_other = other_sos;
        completed_other.mail_type = 4;
        completed_other.rescuer_id = 0x9999888877776666ULL;
        completed_other.team_name = "Pokepals";
        const SosMailRaw raw_completed = PackRawSosMail(completed_other);
        WriteBytes(ram, slots_addr + 2u * kSosMailRawSize, raw_completed.data(), raw_completed.size());

        now_ms += 1000;
        assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
            std::lock_guard<std::mutex> lock(mock.mu);
            return !mock.uploaded_aok.empty();
        }));
    }

    // 4. Reload persisted state in Offline mode and verify state survives + online requests are blocked
    {
        OnlineRescueService offline_svc([](const HttpRequest&) {
            assert(false && "Offline mode must not issue HTTP requests");
            return HttpResponse{};
        });
        std::string err;
        assert(offline_svc.Configure("https://rescue.example", false, false, state_path, &err));
        assert(!offline_svc.RequestRefreshBoard(&err));
        assert(err.find("Offline") != std::string::npos);

        const RescueUiSnapshot ui = offline_svc.GetSnapshot();
        assert(!ui.online_enabled);
        assert(ui.active_claim_count == 1);
    }
}

void TestBoardPagination() {
    ScopedTempDir tmp_dir("sky_rescue_pagination");
    const std::filesystem::path state_path = tmp_dir.path() / "state.json";

    std::vector<uint8_t> ram = CreateSyntheticRam(pmdsky::Region::NA);
    uint32_t slots_addr = 0;
    {
        RescueMemoryLayout layout_tmp;
        assert(ResolveRescueMemoryLayout(GuestMemoryView(ram.data(), ram.size()), pmdsky::Region::NA, layout_tmp));
        slots_addr = layout_tmp.mail_slots_addr;
    }

    // Seed Slot 0 with own SOS so PostSos populates outgoing_sos_->rescue_uuid
    RescueMail own_sos;
    own_sos.mail_type = 1;
    own_sos.dungeon_id = 5;
    own_sos.floor = 3;
    own_sos.dungeon_seed = 0x112233u;
    own_sos.mail_id = 0x7777666655554444ULL;
    own_sos.team_name = "Pokepals";
    const SosMailRaw raw_own = PackRawSosMail(own_sos);
    WriteBytes(ram, slots_addr, raw_own.data(), raw_own.size());

    struct MockPaginationServer {
        std::mutex mu;
        size_t total_items = 20;
        bool own_posted = false;
        std::vector<std::string> requested_urls;
    } mock;

    auto make_board_json = [](size_t offset, size_t limit, size_t total) -> std::string {
        const size_t end = std::min(total, offset + limit);
        const size_t count = end > offset ? (end - offset) : 0;
        const bool has_more = end < total;
        std::string out = "{\"total\":" + std::to_string(total) +
                          ",\"limit\":" + std::to_string(limit) +
                          ",\"offset\":" + std::to_string(offset) +
                          ",\"has_more\":" + std::string(has_more ? "true" : "false") +
                          ",\"count\":" + std::to_string(count) +
                          ",\"rescues\":[";
        for (size_t i = offset; i < end; ++i) {
            if (i > offset) out += ",";
            out += "{\"id\":\"board-page-item-" + std::to_string(i) + "\","
                   "\"mail_id_hex\":\"0000000000000001\","
                   "\"dungeon_id\":10,\"floor\":" + std::to_string((i % 20) + 1) + ","
                   "\"team_name\":\"P" + std::to_string(i) + "\","
                   "\"revives_left\":3,\"status\":\"open\"}";
        }
        out += "]}";
        return out;
    };

    auto parse_query_size = [](const std::string& url, std::string_view key, size_t fallback) -> size_t {
        const std::string needle = std::string(key) + "=";
        const size_t pos = url.find(needle);
        if (pos == std::string::npos) return fallback;
        return static_cast<size_t>(std::strtoull(url.c_str() + pos + needle.size(), nullptr, 10));
    };

    HttpTransportFn transport = [&](const HttpRequest& req) -> HttpResponse {
        std::lock_guard<std::mutex> lock(mock.mu);
        if (req.method == "POST" && req.url == "https://rescue.example/v1/rescues") {
            mock.own_posted = true;
            return HttpResponse{
                201,
                "{\"id\":\"own-uuid-99\",\"owner_token\":\"own-tok-99\",\"status\":\"open\"}",
                "",
            };
        }
        if (req.method == "GET" && req.url.find("/v1/rescues?status=open") != std::string::npos) {
            mock.requested_urls.push_back(req.url);
            const size_t limit = parse_query_size(req.url, "limit", kBoardPageSize);
            const size_t offset = parse_query_size(req.url, "offset", 0);
            return HttpResponse{200, make_board_json(offset, limit, mock.total_items), ""};
        }
        if (req.method == "GET" && req.url == "https://rescue.example/v1/rescues/own-uuid-99") {
            return HttpResponse{
                200,
                "{\"rescue\":{\"id\":\"own-uuid-99\",\"status\":\"open\"}}",
                "",
            };
        }
        return HttpResponse{404, "{\"error\":\"not found\"}", ""};
    };

    uint64_t now_ms = 50000;
    OnlineRescueService svc(transport);
    std::string err;
    assert(svc.Configure("https://rescue.example", true, true, state_path, &err));

    // Wait for own SOS upload so outgoing_sos_->rescue_uuid == "own-uuid-99"
    assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
        std::lock_guard<std::mutex> lock(mock.mu);
        return mock.own_posted && svc.GetSnapshot().can_cancel_own_sos;
    }));

    // Page 1 (8 of 20) + verify exclude_id is included
    assert(svc.RequestRefreshBoard(&err));
    assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
        const auto s = svc.GetSnapshot();
        return !s.busy && s.board_total_open == 20 && s.board.size() == 8;
    }));
    {
        std::lock_guard<std::mutex> lock(mock.mu);
        assert(!mock.requested_urls.empty());
        assert(mock.requested_urls.back().find("limit=8") != std::string::npos);
        assert(mock.requested_urls.back().find("offset=0") != std::string::npos);
        assert(mock.requested_urls.back().find("exclude_id=own-uuid-99") != std::string::npos);
    }
    RescueUiSnapshot snap = svc.GetSnapshot();
    assert(snap.board_page == 0);
    assert(snap.board_total_pages == 3);
    assert(snap.board_total_open == 20);
    assert(!snap.board_has_prev);
    assert(snap.board_has_next);
    assert(!svc.RequestPrevBoardPage(&err));

    // Page 2 (items 8..15)
    assert(svc.RequestNextBoardPage(&err));
    assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
        const auto s = svc.GetSnapshot();
        return !s.busy && s.board_page == 1 && s.board.size() == 8;
    }));
    snap = svc.GetSnapshot();
    assert(snap.board_has_prev);
    assert(snap.board_has_next);
    assert(snap.board[0].rescue_uuid == "board-page-item-8");

    // Page 3 (items 16..19 -> 4 items)
    assert(svc.RequestNextBoardPage(&err));
    assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
        const auto s = svc.GetSnapshot();
        return !s.busy && s.board_page == 2 && s.board.size() == 4;
    }));
    snap = svc.GetSnapshot();
    assert(snap.board_has_prev);
    assert(!snap.board_has_next);
    assert(snap.board[0].rescue_uuid == "board-page-item-16");
    assert(!svc.RequestNextBoardPage(&err));

    // Back to Page 2
    assert(svc.RequestPrevBoardPage(&err));
    assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
        const auto s = svc.GetSnapshot();
        return !s.busy && s.board_page == 1 && s.board.size() == 8;
    }));

    // Verify 150 total items caps board_total_pages == kMaxBoardPages (13) and cannot go past page 13
    {
        std::lock_guard<std::mutex> lock(mock.mu);
        mock.total_items = 150;
    }
    for (size_t target = 2; target < kMaxBoardPages; ++target) {
        assert(svc.RequestNextBoardPage(&err));
        assert(PumpUntil(svc, ram, pmdsky::Region::NA, now_ms, [&]() {
            const auto s = svc.GetSnapshot();
            return !s.busy && s.board_page == target;
        }));
    }
    snap = svc.GetSnapshot();
    assert(snap.board_page == kMaxBoardPages - 1);
    assert(snap.board_total_pages == kMaxBoardPages);
    assert(snap.board_total_open == 150);
    assert(snap.board_has_prev);
    assert(!snap.board_has_next);
    assert(!svc.RequestNextBoardPage(&err));
}

void TestHttpUrlValidation() {
    std::string norm;
    std::string err;
    assert(NormalizeRescueEndpoint("  https://rescue.example/  ", norm, &err));
    assert(norm == "https://rescue.example");
    assert(NormalizeRescueEndpoint("http://127.0.0.1:8787/", norm, &err));
    assert(norm == "http://127.0.0.1:8787");
    assert(NormalizeRescueEndpoint("http://localhost:8787", norm, &err));
    assert(NormalizeRescueEndpoint("https://rescue.example/prefix/", norm, &err));
    assert(norm == "https://rescue.example/prefix");
    assert(!NormalizeRescueEndpoint("https://rescue.example/?foo=bar", norm, &err));
    assert(!NormalizeRescueEndpoint("https://rescue.example/#frag", norm, &err));
    assert(!NormalizeRescueEndpoint("http://example.com", norm, &err));
    assert(!NormalizeRescueEndpoint("https://user:pass@example.com", norm, &err));
}

int RunEncodeVector(int argc, char** argv) {
    if (argc < 12) {
        std::cerr << "Usage: --encode-vector <mail_type> <dungeon_id> <floor> <seed_hex> "
                     "<mail_id_hex> <rescuer_id_hex> <revives_left> <team_name> <reward_item> <reward_param>\n";
        return 2;
    }
    RescueMail mail;
    mail.mail_type = static_cast<uint8_t>(std::stoul(argv[2]));
    mail.dungeon_id = static_cast<uint8_t>(std::stoul(argv[3]));
    mail.floor = static_cast<uint8_t>(std::stoul(argv[4]));
    mail.dungeon_seed = static_cast<uint32_t>(std::stoul(argv[5], nullptr, 16));
    const auto mail_id = HexToMailId(argv[6]);
    const auto rescuer_id = HexToMailId(argv[7]);
    if (!mail_id || !rescuer_id) {
        std::cerr << "Invalid hex ID\n";
        return 2;
    }
    mail.mail_id = *mail_id;
    mail.rescuer_id = *rescuer_id;
    mail.revives_left = static_cast<uint8_t>(std::stoul(argv[8]));
    mail.team_name = argv[9];
    mail.reward_item = static_cast<uint16_t>(std::stoul(argv[10]));
    mail.reward_param = static_cast<uint16_t>(std::stoul(argv[11]));

    std::string pwd;
    std::string err;
    if (!EncodeRescuePassword(mail, DefaultSkyCipherTables(), pwd, &err)) {
        std::cerr << err << "\n";
        return 1;
    }
    std::cout << pwd << "\n";
    return 0;
}

int RunDecodePassword(int argc, char** argv) {
    if (argc < 3) {
        std::cerr << "Usage: --decode-password <password>\n";
        return 2;
    }
    RescueMail mail;
    std::string err;
    if (!DecodeRescuePassword(argv[2], DefaultSkyCipherTables(), mail, &err)) {
        std::cerr << err << "\n";
        return 1;
    }
    std::cout << static_cast<int>(mail.mail_type) << "|"
              << static_cast<int>(mail.dungeon_id) << "|"
              << static_cast<int>(mail.floor) << "|"
              << mail.dungeon_seed << "|"
              << MailIdToHex(mail.mail_id) << "|"
              << MailIdToHex(mail.rescuer_id) << "|"
              << static_cast<int>(mail.revives_left) << "|"
              << mail.team_name << "|"
              << mail.reward_item << "|"
              << mail.reward_param << "\n";
    return 0;
}

} // namespace

int main(int argc, char** argv) {
    if (argc >= 2 && std::string_view(argv[1]) == "--encode-vector") {
        return RunEncodeVector(argc, argv);
    }
    if (argc >= 2 && std::string_view(argv[1]) == "--decode-password") {
        return RunDecodePassword(argc, argv);
    }

    TestCodecRoundTrips();
    TestGuestBridgeRegion(pmdsky::Region::NA);
    TestGuestBridgeRegion(pmdsky::Region::EU);
    TestOnlineServiceLifecycleAndPersistence();
    TestBoardPagination();
    TestHttpUrlValidation();

    std::cout << "ALL RESCUE RUNTIME TESTS PASSED\n";
    return 0;
}
