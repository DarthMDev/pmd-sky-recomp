#include "online_rescue_service.hpp"

#include "dungeon_names.hpp"

#include <algorithm>
#include <cctype>
#include <cstdio>
#include <fstream>
#include <map>
#include <random>
#include <sstream>
#include <variant>

namespace skyrecomp::rescue {
namespace {

constexpr uint64_t kScanIntervalMs = 500;
constexpr uint64_t kBasePollIntervalMs = 15000;
constexpr uint64_t kMaxPollBackoffMs = 120000;
constexpr size_t kMaxSavedClaims = 32;

// ─────────────────────────────────────────────────────────────────────────────
// Minimal self-contained JSON parser/serializer for flat rescue payloads
// ─────────────────────────────────────────────────────────────────────────────
struct JsonValue;
using JsonArray = std::vector<JsonValue>;
using JsonObject = std::map<std::string, JsonValue, std::less<>>;

struct JsonValue {
    using Storage = std::variant<std::nullptr_t, bool, int64_t, std::string, JsonArray, JsonObject>;
    Storage data{nullptr};

    [[nodiscard]] bool is_null() const noexcept { return std::holds_alternative<std::nullptr_t>(data); }
    [[nodiscard]] bool is_object() const noexcept { return std::holds_alternative<JsonObject>(data); }
    [[nodiscard]] bool is_array() const noexcept { return std::holds_alternative<JsonArray>(data); }

    [[nodiscard]] const JsonObject* as_object() const noexcept {
        return std::get_if<JsonObject>(&data);
    }
    [[nodiscard]] const JsonArray* as_array() const noexcept {
        return std::get_if<JsonArray>(&data);
    }
    [[nodiscard]] std::string as_string(std::string fallback = {}) const {
        if (const auto* s = std::get_if<std::string>(&data)) return *s;
        return fallback;
    }
    [[nodiscard]] bool as_bool(bool fallback = false) const noexcept {
        if (const auto* b = std::get_if<bool>(&data)) return *b;
        return fallback;
    }
    [[nodiscard]] int64_t as_int(int64_t fallback = 0) const noexcept {
        if (const auto* i = std::get_if<int64_t>(&data)) return *i;
        return fallback;
    }
};

const JsonValue* GetField(const JsonObject& obj, std::string_view key) noexcept {
    const auto it = obj.find(key);
    return it == obj.end() ? nullptr : &it->second;
}

std::string GetString(const JsonObject& obj, std::string_view key, std::string fallback = {}) {
    const JsonValue* v = GetField(obj, key);
    return v ? v->as_string(std::move(fallback)) : fallback;
}

bool GetBool(const JsonObject& obj, std::string_view key, bool fallback = false) noexcept {
    const JsonValue* v = GetField(obj, key);
    return v ? v->as_bool(fallback) : fallback;
}

int64_t GetInt(const JsonObject& obj, std::string_view key, int64_t fallback = 0) noexcept {
    const JsonValue* v = GetField(obj, key);
    return v ? v->as_int(fallback) : fallback;
}

class JsonParser {
public:
    explicit JsonParser(std::string_view src) noexcept : src_(src) {}

    bool Parse(JsonValue& out) {
        SkipWs();
        if (!ParseValue(out, 0)) return false;
        SkipWs();
        return pos_ == src_.size();
    }

private:
    static constexpr int kMaxDepth = 16;

    void SkipWs() noexcept {
        while (pos_ < src_.size() && std::isspace(static_cast<unsigned char>(src_[pos_]))) {
            ++pos_;
        }
    }

    bool ParseValue(JsonValue& out, int depth) {
        if (depth > kMaxDepth) return false;
        SkipWs();
        if (pos_ >= src_.size()) return false;
        const char ch = src_[pos_];
        if (ch == '{') return ParseObject(out, depth);
        if (ch == '[') return ParseArray(out, depth);
        if (ch == '"') {
            std::string s;
            if (!ParseString(s)) return false;
            out.data = std::move(s);
            return true;
        }
        if (ch == 't' && src_.substr(pos_, 4) == "true") {
            pos_ += 4;
            out.data = true;
            return true;
        }
        if (ch == 'f' && src_.substr(pos_, 5) == "false") {
            pos_ += 5;
            out.data = false;
            return true;
        }
        if (ch == 'n' && src_.substr(pos_, 4) == "null") {
            pos_ += 4;
            out.data = nullptr;
            return true;
        }
        if (ch == '-' || (ch >= '0' && ch <= '9')) {
            return ParseNumber(out);
        }
        return false;
    }

    bool ParseString(std::string& out) {
        if (pos_ >= src_.size() || src_[pos_] != '"') return false;
        ++pos_;
        out.clear();
        while (pos_ < src_.size()) {
            const char ch = src_[pos_++];
            if (ch == '"') return true;
            if (static_cast<unsigned char>(ch) < 0x20) return false;
            if (ch == '\\') {
                if (pos_ >= src_.size()) return false;
                const char esc = src_[pos_++];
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
                        if (pos_ + 4 > src_.size()) return false;
                        uint32_t cp = 0;
                        for (int i = 0; i < 4; ++i) {
                            const char h = src_[pos_++];
                            cp <<= 4;
                            if (h >= '0' && h <= '9') cp |= static_cast<uint32_t>(h - '0');
                            else if (h >= 'a' && h <= 'f') cp |= static_cast<uint32_t>(h - 'a' + 10);
                            else if (h >= 'A' && h <= 'F') cp |= static_cast<uint32_t>(h - 'A' + 10);
                            else return false;
                        }
                        if (cp < 0x80) {
                            out.push_back(static_cast<char>(cp));
                        } else if (cp < 0x800) {
                            out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
                            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
                        } else {
                            out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
                            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
                            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
                        }
                        break;
                    }
                    default:
                        return false;
                }
            } else {
                out.push_back(ch);
            }
        }
        return false;
    }

    bool ParseNumber(JsonValue& out) {
        const size_t start = pos_;
        if (src_[pos_] == '-') ++pos_;
        if (pos_ >= src_.size() || !std::isdigit(static_cast<unsigned char>(src_[pos_]))) {
            return false;
        }
        while (pos_ < src_.size() && std::isdigit(static_cast<unsigned char>(src_[pos_]))) {
            ++pos_;
        }
        if (pos_ < src_.size() && (src_[pos_] == '.' || src_[pos_] == 'e' || src_[pos_] == 'E')) {
            if (src_[pos_] == '.') {
                ++pos_;
                while (pos_ < src_.size() && std::isdigit(static_cast<unsigned char>(src_[pos_]))) {
                    ++pos_;
                }
            }
            if (pos_ < src_.size() && (src_[pos_] == 'e' || src_[pos_] == 'E')) {
                ++pos_;
                if (pos_ < src_.size() && (src_[pos_] == '+' || src_[pos_] == '-')) ++pos_;
                while (pos_ < src_.size() && std::isdigit(static_cast<unsigned char>(src_[pos_]))) {
                    ++pos_;
                }
            }
        }
        const std::string token(src_.substr(start, pos_ - start));
        try {
            out.data = static_cast<int64_t>(std::stoll(token));
        } catch (...) {
            out.data = static_cast<int64_t>(0);
        }
        return true;
    }

    bool ParseArray(JsonValue& out, int depth) {
        ++pos_; // skip '['
        JsonArray arr;
        SkipWs();
        if (pos_ < src_.size() && src_[pos_] == ']') {
            ++pos_;
            out.data = std::move(arr);
            return true;
        }
        while (pos_ < src_.size()) {
            JsonValue elem;
            if (!ParseValue(elem, depth + 1)) return false;
            arr.push_back(std::move(elem));
            SkipWs();
            if (pos_ >= src_.size()) return false;
            if (src_[pos_] == ']') {
                ++pos_;
                out.data = std::move(arr);
                return true;
            }
            if (src_[pos_] != ',') return false;
            ++pos_;
        }
        return false;
    }

    bool ParseObject(JsonValue& out, int depth) {
        ++pos_; // skip '{'
        JsonObject obj;
        SkipWs();
        if (pos_ < src_.size() && src_[pos_] == '}') {
            ++pos_;
            out.data = std::move(obj);
            return true;
        }
        while (pos_ < src_.size()) {
            SkipWs();
            std::string key;
            if (!ParseString(key)) return false;
            SkipWs();
            if (pos_ >= src_.size() || src_[pos_] != ':') return false;
            ++pos_;
            JsonValue val;
            if (!ParseValue(val, depth + 1)) return false;
            obj.insert_or_assign(std::move(key), std::move(val));
            SkipWs();
            if (pos_ >= src_.size()) return false;
            if (src_[pos_] == '}') {
                ++pos_;
                out.data = std::move(obj);
                return true;
            }
            if (src_[pos_] != ',') return false;
            ++pos_;
        }
        return false;
    }

    std::string_view src_;
    size_t pos_ = 0;
};

bool ParseJsonObject(std::string_view body, JsonObject& out) {
    JsonParser parser(body);
    JsonValue val;
    if (!parser.Parse(val)) return false;
    const auto* obj = val.as_object();
    if (!obj) return false;
    out = *obj;
    return true;
}

std::string EscapeJsonString(std::string_view s) {
    std::string out;
    out.reserve(s.size() + 4);
    out.push_back('"');
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char hex[7];
                    std::snprintf(hex, sizeof(hex), "\\u%04x", c);
                    out += hex;
                } else {
                    out.push_back(static_cast<char>(c));
                }
                break;
        }
    }
    out.push_back('"');
    return out;
}

std::string SerializeOutgoingSos(const OutgoingSosRecord& r) {
    std::ostringstream oss;
    oss << "{"
        << "\"rescue_uuid\":" << EscapeJsonString(r.rescue_uuid) << ","
        << "\"owner_token\":" << EscapeJsonString(r.owner_token) << ","
        << "\"endpoint\":" << EscapeJsonString(r.endpoint) << ","
        << "\"mail_id_hex\":" << EscapeJsonString(r.mail_id_hex) << ","
        << "\"sos_password\":" << EscapeJsonString(r.sos_password) << ","
        << "\"dungeon_id\":" << static_cast<int>(r.dungeon_id) << ","
        << "\"floor\":" << static_cast<int>(r.floor) << ","
        << "\"team_name\":" << EscapeJsonString(r.team_name) << ","
        << "\"status\":" << EscapeJsonString(r.status) << ","
        << "\"rescuer_team_name\":" << EscapeJsonString(r.rescuer_team_name) << ","
        << "\"cached_aok_password\":" << EscapeJsonString(r.cached_aok_password) << ","
        << "\"revived_in_game\":" << (r.revived_in_game ? "true" : "false") << ","
        << "\"thank_you_uploaded\":" << (r.thank_you_uploaded ? "true" : "false")
        << "}";
    return oss.str();
}

std::string SerializeClaimRecord(const ClaimRecord& c) {
    std::ostringstream oss;
    oss << "{"
        << "\"rescue_uuid\":" << EscapeJsonString(c.rescue_uuid) << ","
        << "\"claim_token\":" << EscapeJsonString(c.claim_token) << ","
        << "\"endpoint\":" << EscapeJsonString(c.endpoint) << ","
        << "\"mail_id_hex\":" << EscapeJsonString(c.mail_id_hex) << ","
        << "\"sos_password\":" << EscapeJsonString(c.sos_password) << ","
        << "\"dungeon_id\":" << static_cast<int>(c.dungeon_id) << ","
        << "\"floor\":" << static_cast<int>(c.floor) << ","
        << "\"team_name\":" << EscapeJsonString(c.team_name) << ","
        << "\"sos_injected\":" << (c.sos_injected ? "true" : "false") << ","
        << "\"aok_uploaded\":" << (c.aok_uploaded ? "true" : "false") << ","
        << "\"thank_you_injected\":" << (c.thank_you_injected ? "true" : "false") << ","
        << "\"completed_aok_password\":" << EscapeJsonString(c.completed_aok_password)
        << "}";
    return oss.str();
}

} // namespace

OnlineRescueService::OnlineRescueService(HttpTransportFn transport)
    : transport_(transport ? std::move(transport)
                           : HttpTransportFn([](const HttpRequest& req) { return PerformHttpRequest(req); })) {
    worker_ = std::thread(&OnlineRescueService::WorkerLoop, this);
    std::lock_guard<std::mutex> lock(mu_);
    RebuildSnapshotLocked();
}

OnlineRescueService::~OnlineRescueService() {
    {
        std::lock_guard<std::mutex> lock(mu_);
        stop_worker_ = true;
    }
    cv_.notify_all();
    if (worker_.joinable()) {
        worker_.join();
    }
}

bool OnlineRescueService::Configure(std::string_view endpoint,
                                    bool online_enabled,
                                    bool auto_sync,
                                    const std::filesystem::path& state_path,
                                    std::string* error_out) {
    std::string normalized;
    if (!NormalizeRescueEndpoint(endpoint, normalized, error_out)) {
        return false;
    }

    std::lock_guard<std::mutex> lock(mu_);
    const bool endpoint_changed = (normalized != endpoint_);
    const bool state_path_changed = (!state_path.empty() && state_path != state_path_);
    endpoint_ = std::move(normalized);
    if (endpoint_changed) {
        ++endpoint_epoch_;
        board_.clear();
        board_page_ = 0;
        board_total_pages_ = 1;
        board_total_open_ = 0;
        board_has_prev_ = false;
        board_has_next_ = false;
        ClearPendingOnlineJobsLocked();
    }
    online_enabled_ = online_enabled;
    auto_sync_ = auto_sync;
    if (!online_enabled_) {
        ClearPendingOnlineJobsLocked();
    }
    if (!state_path.empty()) {
        state_path_ = state_path;
    }
    if (state_path_changed) {
        LoadStateLocked();
    }
    if (!online_enabled_) {
        status_line_ = "Offline mode (manual passwords active)";
    } else if (status_line_ == "Offline mode (manual passwords active)") {
        status_line_ = "Ready";
    }
    RebuildSnapshotLocked();
    return true;
}

void OnlineRescueService::ClearPendingOnlineJobsLocked() {
    ++read_epoch_;
    job_queue_.clear();
    post_in_flight_ = false;
    refresh_in_flight_ = false;
    poll_own_in_flight_ = false;
    cancel_in_flight_ = false;
    thank_you_in_flight_ = false;
    uploading_claim_uuid_.clear();
    polling_ty_claim_uuid_.clear();
    unclaiming_uuid_.clear();
}

std::string OnlineRescueService::GenerateClientToken() {
    std::random_device rd;
    const uint64_t hi = (static_cast<uint64_t>(rd()) << 32) ^ static_cast<uint64_t>(rd());
    const uint64_t lo = (static_cast<uint64_t>(rd()) << 32) ^ (++token_seq_);
    char buf[33];
    std::snprintf(buf, sizeof(buf), "%016llx%016llx",
                  static_cast<unsigned long long>(hi),
                  static_cast<unsigned long long>(lo));
    return std::string(buf, 32);
}

void OnlineRescueService::PersistStateOrMarkPendingLocked() {
    state_save_pending_ = !SaveStateLocked();
}

void OnlineRescueService::NoteJobTransportFailureLocked(const HttpJob& job, uint64_t now_ms) {
    const uint64_t retry_at = std::max(next_poll_ms_, now_ms + kBasePollIntervalMs);
    switch (job.kind) {
        case JobKind::PostSos:
            if (outgoing_sos_ && outgoing_sos_->mail_id_hex == job.target_mail_id_hex) {
                outgoing_sos_->next_post_retry_ms = next_poll_ms_;
            }
            break;
        case JobKind::UploadAok:
            for (auto& claim : claims_) {
                if (claim.rescue_uuid == job.target_uuid) {
                    claim.next_aok_retry_ms = next_poll_ms_;
                    break;
                }
            }
            break;
        case JobKind::SendThankYou:
            if (outgoing_sos_ && outgoing_sos_->rescue_uuid == job.target_uuid) {
                outgoing_sos_->next_ty_retry_ms = next_poll_ms_;
            }
            break;
        case JobKind::UnclaimEntry:
            for (auto& u : pending_unclaims_) {
                if (u.rescue_uuid == job.target_uuid &&
                    (u.endpoint.empty() || u.endpoint == job.origin_endpoint) &&
                    (job.payload_claim_token.empty() || u.claim_token == job.payload_claim_token)) {
                    u.next_retry_ms = retry_at;
                    break;
                }
            }
            break;
        default:
            break;
    }
}

void OnlineRescueService::WorkerLoop() {
    while (true) {
        HttpJob job;
        {
            std::unique_lock<std::mutex> lock(mu_);
            cv_.wait(lock, [&] { return stop_worker_ || !job_queue_.empty(); });
            if (stop_worker_) break;
            if (!online_enabled_) {
                ClearPendingOnlineJobsLocked();
                in_flight_ = false;
                RebuildSnapshotLocked();
                continue;
            }
            job = std::move(job_queue_.front());
            job_queue_.pop_front();
            in_flight_ = true;
            RebuildSnapshotLocked();
        }

        HttpResponse resp = transport_(job.request);

        {
            std::lock_guard<std::mutex> lock(mu_);
            completed_queue_.push_back(CompletedJob{std::move(job), std::move(resp)});
            in_flight_ = !job_queue_.empty();
            RebuildSnapshotLocked();
        }
    }
}

void OnlineRescueService::EnqueueJob(HttpJob job) {
    job.endpoint_epoch = endpoint_epoch_;
    job.read_epoch = read_epoch_;
    if (job.origin_endpoint.empty()) {
        job.origin_endpoint = endpoint_;
    }
    job_queue_.push_back(std::move(job));
    cv_.notify_one();
}

void OnlineRescueService::NoteNetworkFailure(uint64_t now_ms) {
    ++consecutive_failures_;
    const uint32_t shift = std::min<uint32_t>(consecutive_failures_ - 1, 3u);
    const uint64_t delay = std::min<uint64_t>(kMaxPollBackoffMs, kBasePollIntervalMs << shift);
    next_poll_ms_ = now_ms + delay;
}

void OnlineRescueService::ResetNetworkBackoff() {
    consecutive_failures_ = 0;
}

void OnlineRescueService::PushToast(std::string title, std::string body) {
    if (toasts_.size() >= 8) {
        toasts_.pop_front();
    }
    toasts_.push_back(ToastNotice{std::move(title), std::move(body)});
}

bool OnlineRescueService::PopToast(std::string& title_out, std::string& body_out) {
    std::lock_guard<std::mutex> lock(mu_);
    if (toasts_.empty()) return false;
    title_out = std::move(toasts_.front().title);
    body_out = std::move(toasts_.front().body);
    toasts_.pop_front();
    return true;
}

RescueUiSnapshot OnlineRescueService::GetSnapshot() const {
    std::lock_guard<std::mutex> lock(mu_);
    return snapshot_;
}

void OnlineRescueService::CopySnapshot(RescueUiSnapshot& out) const {
    std::lock_guard<std::mutex> lock(mu_);
    out.online_enabled = snapshot_.online_enabled;
    out.auto_sync = snapshot_.auto_sync;
    out.outside_dungeon = snapshot_.outside_dungeon;
    out.ram_ready = snapshot_.ram_ready;
    out.busy = snapshot_.busy;
    out.endpoint.assign(snapshot_.endpoint);
    out.player_team_name.assign(snapshot_.player_team_name);
    out.status_line.assign(snapshot_.status_line);
    out.own_sos_summary.assign(snapshot_.own_sos_summary);
    out.can_post_own_sos = snapshot_.can_post_own_sos;
    out.can_apply_aok = snapshot_.can_apply_aok;
    out.can_upload_aok = snapshot_.can_upload_aok;
    out.can_send_thank_you = snapshot_.can_send_thank_you;
    out.can_cancel_own_sos = snapshot_.can_cancel_own_sos;
    out.active_password.assign(snapshot_.active_password);
    out.board.resize(snapshot_.board.size());
    for (size_t i = 0; i < snapshot_.board.size(); ++i) {
        out.board[i].rescue_uuid.assign(snapshot_.board[i].rescue_uuid);
        out.board[i].mail_id_hex.assign(snapshot_.board[i].mail_id_hex);
        out.board[i].dungeon_id = snapshot_.board[i].dungeon_id;
        out.board[i].floor = snapshot_.board[i].floor;
        out.board[i].team_name.assign(snapshot_.board[i].team_name);
        out.board[i].revives_left = snapshot_.board[i].revives_left;
        out.board[i].status.assign(snapshot_.board[i].status);
    }
    out.board_page = snapshot_.board_page;
    out.board_total_pages = snapshot_.board_total_pages;
    out.board_total_open = snapshot_.board_total_open;
    out.board_has_prev = snapshot_.board_has_prev;
    out.board_has_next = snapshot_.board_has_next;
    out.active_claim_count = snapshot_.active_claim_count;
}

BoardControlFlags OnlineRescueService::GetBoardControlFlags() const noexcept {
    std::lock_guard<std::mutex> lock(mu_);
    return BoardControlFlags{
        .online_enabled = snapshot_.online_enabled,
        .busy = snapshot_.busy,
        .has_prev = snapshot_.board_has_prev,
        .has_next = snapshot_.board_has_next,
        .board_count = snapshot_.board.size(),
        .has_active_password = !snapshot_.active_password.empty(),
    };
}

void OnlineRescueService::HandleCompletedJob(const CompletedJob& completed,
                                              uint8_t* main_ram,
                                              size_t main_ram_size,
                                              pmdsky::Region region,
                                              uint64_t now_ms) {
    const auto& job = completed.job;
    const auto& resp = completed.response;
    const bool is_read_job = (job.kind == JobKind::RefreshBoard ||
                              job.kind == JobKind::PollOwnSos ||
                              job.kind == JobKind::PollThankYou);
    const bool stale_read = is_read_job &&
                            (!online_enabled_ ||
                             job.endpoint_epoch != endpoint_epoch_ ||
                             job.read_epoch != read_epoch_);

    switch (job.kind) {
        case JobKind::RefreshBoard:
            if (!stale_read) {
                refresh_in_flight_ = false;
            }
            break;
        case JobKind::PostSos:
            post_in_flight_ = false;
            break;
        case JobKind::PollOwnSos:
            if (!stale_read || job.read_epoch == read_epoch_) {
                poll_own_in_flight_ = false;
            }
            break;
        case JobKind::CancelSos:
            cancel_in_flight_ = false;
            break;
        case JobKind::UploadAok:
            if (uploading_claim_uuid_ == job.target_uuid) {
                uploading_claim_uuid_.clear();
            }
            break;
        case JobKind::SendThankYou:
            thank_you_in_flight_ = false;
            break;
        case JobKind::PollThankYou:
            if (polling_ty_claim_uuid_ == job.target_uuid) {
                polling_ty_claim_uuid_.clear();
            }
            break;
        case JobKind::UnclaimEntry:
            if (unclaiming_uuid_ == job.target_uuid) {
                unclaiming_uuid_.clear();
            }
            break;
        default:
            break;
    }

    if (stale_read) {
        return;
    }

    if (!resp.error.empty() || resp.status_code == 0) {
        NoteNetworkFailure(now_ms);
        NoteJobTransportFailureLocked(job, now_ms);
        if (job.kind == JobKind::PollOwnSos && !job.force_apply_aok) {
            return;
        }
        if (job.kind != JobKind::PollThankYou && job.kind != JobKind::UnclaimEntry) {
            status_line_ = resp.error.empty() ? "Network request failed" : resp.error;
        }
        return;
    }

    JsonObject obj;
    if (!ParseJsonObject(resp.body, obj)) {
        if (resp.status_code >= 500 || job.kind == JobKind::UnclaimEntry) {
            NoteNetworkFailure(now_ms);
            NoteJobTransportFailureLocked(job, now_ms);
        }
        if (job.kind == JobKind::PollOwnSos && !job.force_apply_aok) {
            return;
        }
        if (job.kind != JobKind::PollThankYou && job.kind != JobKind::UnclaimEntry) {
            status_line_ = "Invalid response from Rescue Board (HTTP " +
                           std::to_string(resp.status_code) + ")";
        }
        return;
    }

    if (resp.status_code >= 200 && resp.status_code < 300) {
        ResetNetworkBackoff();
    } else if (resp.status_code >= 500) {
        NoteNetworkFailure(now_ms);
        NoteJobTransportFailureLocked(job, now_ms);
    }

    const std::string server_err = GetString(obj, "error");

    switch (job.kind) {
        case JobKind::RefreshBoard: {
            if (job.endpoint_epoch != endpoint_epoch_) {
                return;
            }
            if (resp.status_code != 200) {
                status_line_ = server_err.empty() ? "Failed to load Rescue Board" : server_err;
                return;
            }
            const JsonValue* arr_val = GetField(obj, "rescues");
            const JsonArray* arr = arr_val ? arr_val->as_array() : nullptr;
            if (!arr) {
                status_line_ = "Malformed board list response";
                return;
            }
            board_.clear();
            for (const auto& entry_val : *arr) {
                const JsonObject* entry = entry_val.as_object();
                if (!entry) continue;
                BoardListing item;
                item.rescue_uuid = GetString(*entry, "id");
                item.mail_id_hex = GetString(*entry, "mail_id_hex");
                item.dungeon_id = static_cast<uint8_t>(std::clamp<int64_t>(GetInt(*entry, "dungeon_id"), 0, 127));
                item.floor = static_cast<uint8_t>(std::clamp<int64_t>(GetInt(*entry, "floor"), 0, 127));
                item.team_name = GetString(*entry, "team_name", "Team");
                item.revives_left = static_cast<uint8_t>(std::clamp<int64_t>(GetInt(*entry, "revives_left", 3), 0, 15));
                item.status = GetString(*entry, "status", "open");
                // Skip player's own active SOS if visible on open list
                if (outgoing_sos_ && item.rescue_uuid == outgoing_sos_->rescue_uuid) {
                    continue;
                }
                if (!item.rescue_uuid.empty()) {
                    board_.push_back(std::move(item));
                }
                if (board_.size() >= kBoardPageSize) break;
            }
            const int64_t total_raw = GetInt(obj, "total", -1);
            const bool has_more = GetBool(obj, "has_more", false);
            board_total_open_ = total_raw >= 0
                                    ? static_cast<size_t>(total_raw)
                                    : (job.target_page * kBoardPageSize + board_.size());
            const size_t raw_pages = (board_total_open_ + kBoardPageSize - 1) / kBoardPageSize;
            board_total_pages_ = std::clamp<size_t>(raw_pages, 1, kMaxBoardPages);

            if (board_.empty() && job.target_page > 0 && job.target_page >= board_total_pages_ &&
                !job.is_page_clamp_retry) {
                board_page_ = board_total_pages_ - 1;
                if (online_enabled_) {
                    EnqueueBoardFetchLocked(board_page_, true);
                }
                return;
            }

            board_page_ = std::min(job.target_page, board_total_pages_ - 1);
            board_has_prev_ = (board_page_ > 0);
            board_has_next_ = (board_page_ + 1 < board_total_pages_) &&
                              (has_more || ((board_page_ + 1) * kBoardPageSize < board_total_open_));
            status_line_ = "Page " + std::to_string(board_page_ + 1) + "/" +
                           std::to_string(board_total_pages_) + " (" +
                           std::to_string(board_total_open_) + " open SOS)";
            return;
        }

        case JobKind::PostSos: {
            if (!outgoing_sos_ || outgoing_sos_->mail_id_hex != job.target_mail_id_hex) return;
            if (resp.status_code == 201 || resp.status_code == 200) {
                outgoing_sos_->rescue_uuid = GetString(obj, "id");
                const std::string srv_owner = GetString(obj, "owner_token");
                if (!srv_owner.empty()) {
                    outgoing_sos_->owner_token = srv_owner;
                }
                outgoing_sos_->endpoint = job.origin_endpoint;
                outgoing_sos_->status = GetString(obj, "status", "open");
                outgoing_sos_->post_rejected = false;
                outgoing_sos_->next_post_retry_ms = 0;
                status_line_ = "SOS posted to Pelipper Board!";
                PersistStateOrMarkPendingLocked();
                PushToast("Pelipper Board",
                          "SOS posted for " + DungeonDisplayName(outgoing_sos_->dungeon_id) +
                              " B" + std::to_string(outgoing_sos_->floor) + "F");
            } else if (resp.status_code == 400 || resp.status_code == 403 ||
                       resp.status_code == 404 || resp.status_code == 409) {
                outgoing_sos_->post_rejected = true;
                status_line_ = server_err.empty() ? "SOS rejected by Rescue Board" : server_err;
            } else {
                outgoing_sos_->next_post_retry_ms = next_poll_ms_;
                status_line_ = server_err.empty() ? "Failed to post SOS" : server_err;
            }
            return;
        }

        case JobKind::ClaimEntry: {
            if (resp.status_code != 200) {
                if (job.endpoint_epoch == endpoint_epoch_) {
                    status_line_ = server_err.empty() ? "Could not claim SOS mission" : server_err;
                }
                return;
            }
            const std::string sos_pwd = GetString(obj, "sos_password");
            const std::string claim_tok = GetString(obj, "claim_token");
            const std::string mail_hex = GetString(obj, "mail_id_hex");
            if (sos_pwd.empty() || claim_tok.empty()) {
                status_line_ = "Incomplete claim response from server";
                return;
            }
            std::string inject_err;
            if (!InjectReceivedSos(main_ram, main_ram_size, region, sos_pwd, &inject_err)) {
                status_line_ = inject_err;
                // Retain a pending unclaim tied to the originating endpoint & token.
                if (!job.target_uuid.empty() && !claim_tok.empty() && !job.origin_endpoint.empty()) {
                    pending_unclaims_.erase(
                        std::remove_if(pending_unclaims_.begin(),
                                       pending_unclaims_.end(),
                                       [&](const PendingUnclaim& u) {
                                           return u.rescue_uuid == job.target_uuid &&
                                                  u.endpoint == job.origin_endpoint;
                                       }),
                        pending_unclaims_.end());
                    pending_unclaims_.push_back(PendingUnclaim{
                        .rescue_uuid = job.target_uuid,
                        .claim_token = claim_tok,
                        .endpoint = job.origin_endpoint,
                    });
                    PersistStateOrMarkPendingLocked();
                    if (online_enabled_ && job.origin_endpoint == endpoint_ &&
                        unclaiming_uuid_.empty()) {
                        unclaiming_uuid_ = job.target_uuid;
                        HttpJob unclaim_job;
                        unclaim_job.kind = JobKind::UnclaimEntry;
                        unclaim_job.origin_endpoint = job.origin_endpoint;
                        unclaim_job.target_uuid = job.target_uuid;
                        unclaim_job.payload_claim_token = claim_tok;
                        unclaim_job.request.method = "POST";
                        unclaim_job.request.url =
                            job.origin_endpoint + "/v1/rescues/" + job.target_uuid + "/unclaim";
                        unclaim_job.request.body =
                            "{\"claim_token\":" + EscapeJsonString(claim_tok) + "}";
                        EnqueueJob(std::move(unclaim_job));
                    }
                }
                return;
            }

            ClaimRecord rec;
            rec.rescue_uuid = job.target_uuid;
            rec.claim_token = claim_tok;
            rec.endpoint = job.origin_endpoint;
            rec.mail_id_hex = mail_hex;
            rec.sos_password = sos_pwd;
            rec.dungeon_id = static_cast<uint8_t>(std::clamp<int64_t>(GetInt(obj, "dungeon_id"), 0, 127));
            rec.floor = static_cast<uint8_t>(std::clamp<int64_t>(GetInt(obj, "floor"), 0, 127));
            rec.team_name = GetString(obj, "team_name", "Team");
            rec.sos_injected = true;

            claims_.erase(std::remove_if(claims_.begin(),
                                         claims_.end(),
                                         [&](const ClaimRecord& c) { return c.rescue_uuid == rec.rescue_uuid; }),
                          claims_.end());
            claims_.push_back(rec);
            if (claims_.size() > kMaxSavedClaims) {
                claims_.erase(claims_.begin());
            }
            if (job.endpoint_epoch == endpoint_epoch_) {
                board_.erase(std::remove_if(board_.begin(),
                                            board_.end(),
                                            [&](const BoardListing& b) { return b.rescue_uuid == rec.rescue_uuid; }),
                             board_.end());
                if (board_total_open_ > 0) {
                    --board_total_open_;
                }
                const size_t raw_pages = (board_total_open_ + kBoardPageSize - 1) / kBoardPageSize;
                board_total_pages_ = std::clamp<size_t>(raw_pages, 1, kMaxBoardPages);
                const size_t prev_page = board_page_;
                board_page_ = std::min(board_page_, board_total_pages_ - 1);
                board_has_prev_ = (board_page_ > 0);
                board_has_next_ = (board_page_ + 1 < board_total_pages_) &&
                                  ((board_page_ + 1) * kBoardPageSize < board_total_open_);
                if (board_page_ != prev_page && online_enabled_ && !refresh_in_flight_) {
                    EnqueueBoardFetchLocked(board_page_, true);
                }
            }
            status_line_ = "Added SOS from Team " + rec.team_name + " to Friend Rescue!";
            PersistStateOrMarkPendingLocked();
            PushToast("SOS Received!",
                      DungeonDisplayName(rec.dungeon_id) + " B" + std::to_string(rec.floor) +
                          "F added to Pelipper Post Office");
            return;
        }

        case JobKind::UnclaimEntry: {
            if (resp.status_code == 200 || resp.status_code == 403 ||
                resp.status_code == 404 || resp.status_code == 409) {
                pending_unclaims_.erase(
                    std::remove_if(pending_unclaims_.begin(),
                                   pending_unclaims_.end(),
                                   [&](const PendingUnclaim& u) {
                                       return u.rescue_uuid == job.target_uuid &&
                                              (u.endpoint.empty() || u.endpoint == job.origin_endpoint) &&
                                              (job.payload_claim_token.empty() ||
                                               u.claim_token == job.payload_claim_token);
                                   }),
                    pending_unclaims_.end());
                PersistStateOrMarkPendingLocked();
            } else {
                NoteJobTransportFailureLocked(job, now_ms);
            }
            return;
        }

        case JobKind::CancelSos: {
            if (resp.status_code == 200 && outgoing_sos_ &&
                outgoing_sos_->rescue_uuid == job.target_uuid) {
                outgoing_sos_->status = "expired";
                outgoing_sos_->owner_token.clear();
                status_line_ = "Cancelled SOS listing on Pelipper Board";
                PersistStateOrMarkPendingLocked();
            } else if (!server_err.empty()) {
                status_line_ = server_err;
            }
            return;
        }

        case JobKind::PollOwnSos: {
            if (!outgoing_sos_ || outgoing_sos_->rescue_uuid != job.target_uuid) {
                return;
            }
            if (resp.status_code != 200) {
                if (job.force_apply_aok) {
                    status_line_ = server_err.empty() ? "Could not check board for A-OK Mail" : server_err;
                }
                return;
            }
            const JsonValue* row_val = GetField(obj, "rescue");
            const JsonObject* row = row_val ? row_val->as_object() : nullptr;
            if (!row) {
                if (job.force_apply_aok) {
                    status_line_ = "Malformed rescue response from board";
                }
                return;
            }
            const std::string new_status = GetString(*row, "status", outgoing_sos_->status);
            const std::string rescuer_team = GetString(*row, "rescuer_team_name");
            const std::string aok_pwd = GetString(*row, "aok_password");
            const bool status_changed = (new_status != outgoing_sos_->status);
            outgoing_sos_->status = new_status;
            if (!rescuer_team.empty()) {
                outgoing_sos_->rescuer_team_name = rescuer_team;
            }
            if (!aok_pwd.empty() && outgoing_sos_->cached_aok_password != aok_pwd) {
                outgoing_sos_->cached_aok_password = aok_pwd;
                status_line_ = "A-OK Mail received from Team " +
                               (rescuer_team.empty() ? std::string("Rescuer") : rescuer_team) + "!";
                if ((auto_sync_ || job.force_apply_aok) && !outgoing_sos_->revived_in_game &&
                    IsOutsideDungeon(GuestMemoryView(main_ram, main_ram_size), region)) {
                    std::string apply_err;
                    if (InjectReceivedAok(main_ram, main_ram_size, region, aok_pwd, &apply_err)) {
                        outgoing_sos_->revived_in_game = true;
                        force_next_scan_ = true;
                        status_line_ = "A-OK Mail applied! Continue from Friend Rescue";
                        PushToast("Team Revived!",
                                  "A-OK Mail applied from " +
                                      (rescuer_team.empty() ? std::string("a rescuer") : rescuer_team) +
                                      "! Continue in Friend Rescue");
                    } else {
                        if (job.force_apply_aok) {
                            status_line_ = apply_err;
                        }
                        PushToast("A-OK Ready!",
                                  "Open Online Rescue -> Receive A-OK when ready");
                    }
                } else {
                    PushToast("A-OK Ready!",
                              "Someone rescued you! Receive A-OK in Online Rescue");
                }
            } else if (job.force_apply_aok && outgoing_sos_->cached_aok_password.empty()) {
                status_line_ = (new_status == "claimed")
                                   ? "Rescuer is on the way - no A-OK Mail yet"
                                   : "No A-OK Mail posted yet";
            } else if (status_changed && new_status == "claimed") {
                PushToast("Rescuer On The Way!",
                          "Team " + (rescuer_team.empty() ? std::string("Rescuer") : rescuer_team) +
                              " claimed your SOS");
            }
            PersistStateOrMarkPendingLocked();
            return;
        }

        case JobKind::UploadAok: {
            auto it = std::find_if(claims_.begin(), claims_.end(), [&](const ClaimRecord& c) {
                return c.rescue_uuid == job.target_uuid;
            });
            if (it == claims_.end()) return;
            if (resp.status_code == 200) {
                it->aok_uploaded = true;
                it->aok_rejected = false;
                it->next_aok_retry_ms = 0;
                it->completed_aok_password = job.payload_password;
                status_line_ = "Uploaded A-OK Mail for Team " + it->team_name + "!";
                PersistStateOrMarkPendingLocked();
                PushToast("A-OK Delivered!",
                          "Sent revival A-OK Mail for Team " + it->team_name);
            } else if (resp.status_code == 400 || resp.status_code == 403 ||
                       resp.status_code == 404 || resp.status_code == 409) {
                it->aok_rejected = true;
                status_line_ = server_err.empty() ? "A-OK Mail rejected by server" : server_err;
            } else {
                it->next_aok_retry_ms = next_poll_ms_;
                status_line_ = server_err.empty() ? "Failed to upload A-OK Mail" : server_err;
            }
            return;
        }

        case JobKind::SendThankYou: {
            if (!outgoing_sos_ || outgoing_sos_->rescue_uuid != job.target_uuid) return;
            if (resp.status_code == 200) {
                outgoing_sos_->thank_you_uploaded = true;
                outgoing_sos_->ty_rejected = false;
                outgoing_sos_->next_ty_retry_ms = 0;
                status_line_ = "Thank-You Mail delivered to your rescuer!";
                PersistStateOrMarkPendingLocked();
                PushToast("Thank-You Sent!", "Reward mail delivered online");
            } else if (resp.status_code == 400 || resp.status_code == 403 ||
                       resp.status_code == 404 || resp.status_code == 409) {
                outgoing_sos_->ty_rejected = true;
                status_line_ = server_err.empty() ? "Thank-You Mail rejected by server" : server_err;
            } else {
                outgoing_sos_->next_ty_retry_ms = next_poll_ms_;
                status_line_ = server_err.empty() ? "Failed to send Thank-You Mail" : server_err;
            }
            return;
        }

        case JobKind::PollThankYou: {
            if (resp.status_code != 200) return;
            const JsonValue* row_val = GetField(obj, "rescue");
            const JsonObject* row = row_val ? row_val->as_object() : nullptr;
            if (!row) return;
            const std::string ty_pwd = GetString(*row, "thank_you_password");
            if (ty_pwd.empty()) return;
            auto it = std::find_if(claims_.begin(), claims_.end(), [&](const ClaimRecord& c) {
                return c.rescue_uuid == job.target_uuid;
            });
            if (it == claims_.end() || it->thank_you_injected) return;
            if (!IsOutsideDungeon(GuestMemoryView(main_ram, main_ram_size), region)) return;

            std::string ty_err;
            if (InjectReceivedThankYou(main_ram, main_ram_size, region, ty_pwd, &ty_err)) {
                it->thank_you_injected = true;
                force_next_scan_ = true;
                status_line_ = "Received Thank-You Mail from Team " + it->team_name + "!";
                PersistStateOrMarkPendingLocked();
                PushToast("Thank-You Mail!",
                          "Gift received from Team " + it->team_name + " in Pelipper Post Office");
            }
            return;
        }
    }
}

bool OnlineRescueService::ReconcileMailbox(uint8_t* main_ram,
                                           size_t main_ram_size,
                                           pmdsky::Region region,
                                           uint64_t now_ms) {
    GuestMemoryView mem(main_ram, main_ram_size);
    const bool due_for_scan =
        force_next_scan_ || (now_ms >= last_scan_ms_ + kScanIntervalMs);
    if (!due_for_scan) return false;

    last_scan_ms_ = now_ms;
    force_next_scan_ = false;
    last_mailbox_ = ScanMailbox(mem, region);
    if (!last_mailbox_.valid) return true;

    bool state_dirty = false;

    // 1. Track Slot 0 outgoing SOS / revival
    if (last_mailbox_.own_sos.has_value()) {
        const auto& sm = *last_mailbox_.own_sos;
        const std::string hex = MailIdToHex(sm.mail.mail_id);
        if (!outgoing_sos_.has_value() || outgoing_sos_->mail_id_hex != hex) {
            OutgoingSosRecord rec;
            rec.mail_id_hex = hex;
            rec.sos_password = sm.password;
            rec.dungeon_id = sm.mail.dungeon_id;
            rec.floor = sm.mail.floor;
            rec.team_name = sm.mail.team_name;
            rec.status = "local_only";
            outgoing_sos_ = std::move(rec);
            state_dirty = true;
        } else if (outgoing_sos_->sos_password != sm.password && !sm.password.empty()) {
            outgoing_sos_->sos_password = sm.password;
            outgoing_sos_->post_rejected = false;
            outgoing_sos_->next_post_retry_ms = 0;
            state_dirty = true;
        }

        if (online_enabled_ && auto_sync_ && !post_in_flight_ &&
            outgoing_sos_->status == "local_only" && !outgoing_sos_->sos_password.empty() &&
            !outgoing_sos_->post_rejected && now_ms >= outgoing_sos_->next_post_retry_ms) {
            bool can_post = true;
            if (outgoing_sos_->owner_token.empty()) {
                outgoing_sos_->owner_token = GenerateClientToken();
                outgoing_sos_->endpoint = endpoint_;
                if (!SaveStateLocked()) {
                    state_save_pending_ = true;
                    can_post = false;
                } else {
                    state_save_pending_ = false;
                }
                state_dirty = false;
            }
            if (can_post) {
                post_in_flight_ = true;
                HttpJob job;
                job.kind = JobKind::PostSos;
                job.target_mail_id_hex = outgoing_sos_->mail_id_hex;
                job.request.method = "POST";
                job.request.url = endpoint_ + "/v1/rescues";
                job.request.body = "{\"sos_password\":" + EscapeJsonString(outgoing_sos_->sos_password) +
                                   ",\"owner_token\":" + EscapeJsonString(outgoing_sos_->owner_token) + "}";
                EnqueueJob(std::move(job));
            }
        }

        // If we already polled and cached the A-OK while offline or in-dungeon, apply now when safe
        if (auto_sync_ && last_mailbox_.outside_dungeon &&
            !outgoing_sos_->cached_aok_password.empty() && !outgoing_sos_->revived_in_game) {
            if (InjectReceivedAok(main_ram, main_ram_size, region, outgoing_sos_->cached_aok_password)) {
                outgoing_sos_->revived_in_game = true;
                state_dirty = true;
                last_mailbox_ = ScanMailbox(mem, region);
                PushToast("Team Revived!",
                          "Applied received A-OK Mail — continue your adventure!");
            }
        }
    } else if (last_mailbox_.own_revived && outgoing_sos_.has_value() && !outgoing_sos_->revived_in_game) {
        outgoing_sos_->revived_in_game = true;
        state_dirty = true;
    }

    // 2. Track Slot 1 outgoing Thank-You Mail
    if (last_mailbox_.own_thank_you.has_value() && outgoing_sos_.has_value()) {
        const auto& ty = *last_mailbox_.own_thank_you;
        if (MailIdToHex(ty.mail.mail_id) == outgoing_sos_->mail_id_hex &&
            online_enabled_ && auto_sync_ && !outgoing_sos_->thank_you_uploaded &&
            !outgoing_sos_->ty_rejected && now_ms >= outgoing_sos_->next_ty_retry_ms &&
            (outgoing_sos_->endpoint.empty() || outgoing_sos_->endpoint == endpoint_) &&
            !thank_you_in_flight_ && !outgoing_sos_->rescue_uuid.empty() &&
            !outgoing_sos_->owner_token.empty() && outgoing_sos_->status == "completed") {
            thank_you_in_flight_ = true;
            HttpJob job;
            job.kind = JobKind::SendThankYou;
            job.target_uuid = outgoing_sos_->rescue_uuid;
            job.request.method = "POST";
            job.request.url = endpoint_ + "/v1/rescues/" + outgoing_sos_->rescue_uuid + "/thank-you";
            job.request.body = "{\"thank_you_password\":" + EscapeJsonString(ty.password) +
                               ",\"owner_token\":" + EscapeJsonString(outgoing_sos_->owner_token) + "}";
            EnqueueJob(std::move(job));
        }
    }

    // 3. Detect completed A-OK Mail in Slots 2..31 and auto-upload
    for (const auto& sm : last_mailbox_.completed_aok) {
        const std::string hex = MailIdToHex(sm.mail.mail_id);
        for (auto& claim : claims_) {
            if (claim.mail_id_hex != hex || claim.aok_uploaded) continue;
            if (claim.completed_aok_password != sm.password && !sm.password.empty()) {
                claim.completed_aok_password = sm.password;
                claim.aok_rejected = false;
                claim.next_aok_retry_ms = 0;
                state_dirty = true;
            }
            if (online_enabled_ && auto_sync_ && uploading_claim_uuid_.empty() &&
                !claim.aok_rejected && now_ms >= claim.next_aok_retry_ms &&
                (claim.endpoint.empty() || claim.endpoint == endpoint_) &&
                !claim.completed_aok_password.empty() && !claim.claim_token.empty()) {
                uploading_claim_uuid_ = claim.rescue_uuid;
                HttpJob job;
                job.kind = JobKind::UploadAok;
                job.target_uuid = claim.rescue_uuid;
                job.payload_password = claim.completed_aok_password;
                job.request.method = "POST";
                job.request.url = endpoint_ + "/v1/rescues/" + claim.rescue_uuid + "/complete";
                job.request.body = "{\"aok_password\":" + EscapeJsonString(claim.completed_aok_password) +
                                   ",\"claim_token\":" + EscapeJsonString(claim.claim_token) + "}";
                EnqueueJob(std::move(job));
            }
        }
    }

    // 4. Periodic active-rescue polling
    if (online_enabled_ && auto_sync_ && now_ms >= next_poll_ms_) {
        next_poll_ms_ = now_ms + kBasePollIntervalMs;
        if (outgoing_sos_.has_value() && !outgoing_sos_->rescue_uuid.empty() &&
            (outgoing_sos_->endpoint.empty() || outgoing_sos_->endpoint == endpoint_) &&
            !poll_own_in_flight_ &&
            (outgoing_sos_->status == "open" || outgoing_sos_->status == "claimed" ||
             (outgoing_sos_->status == "completed" && outgoing_sos_->cached_aok_password.empty()))) {
            poll_own_in_flight_ = true;
            HttpJob job;
            job.kind = JobKind::PollOwnSos;
            job.target_uuid = outgoing_sos_->rescue_uuid;
            job.request.method = "GET";
            job.request.url = endpoint_ + "/v1/rescues/" + outgoing_sos_->rescue_uuid;
            EnqueueJob(std::move(job));
        }
        if (polling_ty_claim_uuid_.empty() && !claims_.empty()) {
            const size_t n = claims_.size();
            const size_t start = poll_ty_cursor_ % n;
            for (size_t offset = 0; offset < n; ++offset) {
                const size_t idx = (start + offset) % n;
                const auto& claim = claims_[idx];
                if (claim.aok_uploaded && !claim.thank_you_injected &&
                    !claim.rescue_uuid.empty() &&
                    (claim.endpoint.empty() || claim.endpoint == endpoint_)) {
                    polling_ty_claim_uuid_ = claim.rescue_uuid;
                    poll_ty_cursor_ = (idx + 1) % n;
                    HttpJob job;
                    job.kind = JobKind::PollThankYou;
                    job.target_uuid = claim.rescue_uuid;
                    job.request.method = "GET";
                    job.request.url = endpoint_ + "/v1/rescues/" + claim.rescue_uuid;
                    EnqueueJob(std::move(job));
                    break;
                }
            }
        }
    }

    // Retry any due pending unclaim releases for the active endpoint
    if (online_enabled_ && unclaiming_uuid_.empty() && !pending_unclaims_.empty()) {
        for (const auto& u : pending_unclaims_) {
            if (u.endpoint == endpoint_ && !u.rescue_uuid.empty() &&
                !u.claim_token.empty() && now_ms >= u.next_retry_ms) {
                unclaiming_uuid_ = u.rescue_uuid;
                HttpJob unclaim_job;
                unclaim_job.kind = JobKind::UnclaimEntry;
                unclaim_job.origin_endpoint = u.endpoint;
                unclaim_job.target_uuid = u.rescue_uuid;
                unclaim_job.payload_claim_token = u.claim_token;
                unclaim_job.request.method = "POST";
                unclaim_job.request.url = u.endpoint + "/v1/rescues/" + u.rescue_uuid + "/unclaim";
                unclaim_job.request.body = "{\"claim_token\":" + EscapeJsonString(u.claim_token) + "}";
                EnqueueJob(std::move(unclaim_job));
                break;
            }
        }
    }

    if (state_dirty || state_save_pending_) {
        PersistStateOrMarkPendingLocked();
    }
    return true;
}

void OnlineRescueService::Tick(uint8_t* main_ram,
                               size_t main_ram_size,
                               pmdsky::Region region,
                               uint64_t now_ms) {
    std::lock_guard<std::mutex> lock(mu_);
    bool changed = !completed_queue_.empty();
    while (!completed_queue_.empty()) {
        CompletedJob done = std::move(completed_queue_.front());
        completed_queue_.pop_front();
        HandleCompletedJob(done, main_ram, main_ram_size, region, now_ms);
    }

    if (main_ram && main_ram_size >= layout::kMainRamSize) {
        if (ReconcileMailbox(main_ram, main_ram_size, region, now_ms)) {
            changed = true;
        }
    }
    if (changed) {
        RebuildSnapshotLocked();
    }
}

void OnlineRescueService::EnqueueBoardFetchLocked(size_t target_page, bool is_clamp_retry) {
    target_page = std::min(target_page, kMaxBoardPages - 1);
    refresh_in_flight_ = true;
    status_line_ = "Loading Rescue Board page " + std::to_string(target_page + 1) + "...";
    HttpJob job;
    job.kind = JobKind::RefreshBoard;
    job.target_page = target_page;
    job.is_page_clamp_retry = is_clamp_retry;
    job.request.method = "GET";
    job.request.url = endpoint_ + "/v1/rescues?status=open&limit=" +
                      std::to_string(kBoardPageSize) + "&offset=" +
                      std::to_string(target_page * kBoardPageSize);
    if (outgoing_sos_ && !outgoing_sos_->rescue_uuid.empty()) {
        job.request.url += "&exclude_id=" + outgoing_sos_->rescue_uuid;
    }
    EnqueueJob(std::move(job));
}

bool OnlineRescueService::RequestRefreshBoard(std::string* error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!online_enabled_) {
        if (error_out) *error_out = "Online Rescues are disabled (Offline mode)";
        return false;
    }
    if (refresh_in_flight_) {
        if (error_out) *error_out = "Board refresh already in progress";
        return false;
    }
    EnqueueBoardFetchLocked(board_page_);
    RebuildSnapshotLocked();
    return true;
}

bool OnlineRescueService::RequestNextBoardPage(std::string* error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!online_enabled_) {
        if (error_out) *error_out = "Online Rescues are disabled (Offline mode)";
        return false;
    }
    if (refresh_in_flight_) {
        if (error_out) *error_out = "Board refresh already in progress";
        return false;
    }
    if (!board_has_next_ || board_page_ + 1 >= kMaxBoardPages) {
        if (error_out) *error_out = "Already on last page";
        return false;
    }
    EnqueueBoardFetchLocked(board_page_ + 1);
    RebuildSnapshotLocked();
    return true;
}

bool OnlineRescueService::RequestPrevBoardPage(std::string* error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!online_enabled_) {
        if (error_out) *error_out = "Online Rescues are disabled (Offline mode)";
        return false;
    }
    if (refresh_in_flight_) {
        if (error_out) *error_out = "Board refresh already in progress";
        return false;
    }
    if (board_page_ == 0) {
        if (error_out) *error_out = "Already on first page";
        return false;
    }
    EnqueueBoardFetchLocked(board_page_ - 1);
    RebuildSnapshotLocked();
    return true;
}

bool OnlineRescueService::RequestPostOwnSos(std::string* error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!online_enabled_) {
        if (error_out) *error_out = "Online Rescues are disabled (Offline mode)";
        return false;
    }
    if (!last_mailbox_.valid || !last_mailbox_.own_sos.has_value()) {
        if (error_out) *error_out = "No active SOS Mail found in Slot 0";
        return false;
    }
    if (post_in_flight_) {
        if (error_out) *error_out = "SOS upload already in progress";
        return false;
    }
    const auto& sm = *last_mailbox_.own_sos;
    const std::string hex = MailIdToHex(sm.mail.mail_id);
    if (!outgoing_sos_ || outgoing_sos_->mail_id_hex != hex) {
        OutgoingSosRecord rec;
        rec.mail_id_hex = hex;
        rec.sos_password = sm.password;
        rec.dungeon_id = sm.mail.dungeon_id;
        rec.floor = sm.mail.floor;
        rec.team_name = sm.mail.team_name;
        outgoing_sos_ = std::move(rec);
    }
    if (outgoing_sos_->status != "local_only" && outgoing_sos_->status != "expired") {
        if (error_out) *error_out = "SOS is already posted on the Rescue Board";
        return false;
    }

    if (outgoing_sos_->owner_token.empty()) {
        outgoing_sos_->owner_token = GenerateClientToken();
    }
    outgoing_sos_->endpoint = endpoint_;
    if (!SaveStateLocked()) {
        state_save_pending_ = true;
        status_line_ = "Failed to save rescue state; SOS not posted";
        if (error_out) *error_out = "Unable to save rescue state; SOS not posted";
        RebuildSnapshotLocked();
        return false;
    }
    state_save_pending_ = false;

    post_in_flight_ = true;
    status_line_ = "Posting SOS to Pelipper Board...";
    HttpJob job;
    job.kind = JobKind::PostSos;
    job.target_mail_id_hex = outgoing_sos_->mail_id_hex;
    job.request.method = "POST";
    job.request.url = endpoint_ + "/v1/rescues";
    job.request.body = "{\"sos_password\":" + EscapeJsonString(outgoing_sos_->sos_password) +
                       ",\"owner_token\":" + EscapeJsonString(outgoing_sos_->owner_token) + "}";
    EnqueueJob(std::move(job));
    RebuildSnapshotLocked();
    return true;
}

bool OnlineRescueService::RequestClaimBoardEntry(size_t index,
                                                 std::string* error_out,
                                                 std::string_view expected_uuid) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!online_enabled_) {
        if (error_out) *error_out = "Online Rescues are disabled (Offline mode)";
        return false;
    }
    if (index >= board_.size()) {
        if (error_out) *error_out = "No rescue listing in this slot";
        return false;
    }
    const auto& entry = board_[index];
    if (!expected_uuid.empty() && entry.rescue_uuid != expected_uuid) {
        if (error_out) *error_out = "Board listing changed; please confirm again";
        return false;
    }
    if (!last_mailbox_.valid || !last_mailbox_.outside_dungeon) {
        if (error_out) *error_out = "Exit the dungeon before claiming a rescue";
        return false;
    }
    if (last_mailbox_.free_slot_count <= 0) {
        if (error_out) *error_out = "Friend Rescue mailbox is full";
        return false;
    }
    std::string rescuer = last_mailbox_.player_team_name.empty()
                              ? std::string("Explorer")
                              : last_mailbox_.player_team_name;
    status_line_ = "Claiming SOS from Team " + entry.team_name + "...";
    HttpJob job;
    job.kind = JobKind::ClaimEntry;
    job.target_uuid = entry.rescue_uuid;
    job.target_mail_id_hex = entry.mail_id_hex;
    job.team_name = rescuer;
    job.request.method = "POST";
    job.request.url = endpoint_ + "/v1/rescues/" + entry.rescue_uuid + "/claim";
    job.request.body = "{\"rescuer_team_name\":" + EscapeJsonString(rescuer) + "}";
    EnqueueJob(std::move(job));
    RebuildSnapshotLocked();
    return true;
}

bool OnlineRescueService::RequestApplyReceivedAok(uint8_t* main_ram,
                                                  size_t main_ram_size,
                                                  pmdsky::Region region,
                                                  std::string* error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!outgoing_sos_) {
        if (error_out) *error_out = "No active SOS request";
        return false;
    }
    if (outgoing_sos_->cached_aok_password.empty()) {
        if (online_enabled_ && !outgoing_sos_->rescue_uuid.empty() &&
            (outgoing_sos_->endpoint.empty() || outgoing_sos_->endpoint == endpoint_)) {
            if (poll_own_in_flight_) {
                if (error_out) *error_out = "Already checking board for A-OK Mail";
                return false;
            }
            poll_own_in_flight_ = true;
            status_line_ = "Checking board for A-OK Mail...";
            HttpJob job;
            job.kind = JobKind::PollOwnSos;
            job.target_uuid = outgoing_sos_->rescue_uuid;
            job.force_apply_aok = true;
            job.request.method = "GET";
            job.request.url = endpoint_ + "/v1/rescues/" + outgoing_sos_->rescue_uuid;
            EnqueueJob(std::move(job));
            RebuildSnapshotLocked();
            return true;
        }
        if (error_out) *error_out = "No received A-OK Mail ready to apply";
        return false;
    }
    std::string err;
    if (!InjectReceivedAok(main_ram, main_ram_size, region, outgoing_sos_->cached_aok_password, &err)) {
        status_line_ = err;
        if (error_out) *error_out = err;
        RebuildSnapshotLocked();
        return false;
    }
    outgoing_sos_->revived_in_game = true;
    force_next_scan_ = true;
    status_line_ = "A-OK Mail applied! Continue from Friend Rescue";
    PersistStateOrMarkPendingLocked();
    PushToast("Team Revived!", "A-OK Mail applied — continue your adventure!");
    RebuildSnapshotLocked();
    return true;
}

bool OnlineRescueService::RequestUploadCompletedAok(std::string* error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!online_enabled_) {
        if (error_out) *error_out = "Online Rescues are disabled (Offline mode)";
        return false;
    }
    if (!last_mailbox_.valid) {
        if (error_out) *error_out = "Game mailbox is not ready yet";
        return false;
    }
    if (!uploading_claim_uuid_.empty()) {
        if (error_out) *error_out = "A-OK upload already in progress";
        return false;
    }

    for (const auto& sm : last_mailbox_.completed_aok) {
        const std::string hex = MailIdToHex(sm.mail.mail_id);
        for (auto& claim : claims_) {
            if (claim.mail_id_hex != hex || claim.aok_uploaded) continue;
            uploading_claim_uuid_ = claim.rescue_uuid;
            status_line_ = "Uploading A-OK completion...";
            HttpJob job;
            job.kind = JobKind::UploadAok;
            job.target_uuid = claim.rescue_uuid;
            job.payload_password = sm.password;
            job.request.method = "POST";
            job.request.url = endpoint_ + "/v1/rescues/" + claim.rescue_uuid + "/complete";
            job.request.body = "{\"aok_password\":" + EscapeJsonString(sm.password) +
                               ",\"claim_token\":" + EscapeJsonString(claim.claim_token) + "}";
            EnqueueJob(std::move(job));
            RebuildSnapshotLocked();
            return true;
        }
    }

    if (error_out) *error_out = "No unuploaded completed online A-OK Mail found";
    return false;
}

bool OnlineRescueService::RequestSendThankYou(std::string* error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!online_enabled_) {
        if (error_out) *error_out = "Online Rescues are disabled (Offline mode)";
        return false;
    }
    if (!outgoing_sos_ || outgoing_sos_->rescue_uuid.empty() || outgoing_sos_->owner_token.empty()) {
        if (error_out) *error_out = "No online rescue record found for Thank-You Mail";
        return false;
    }
    if (!last_mailbox_.valid || !last_mailbox_.own_thank_you.has_value()) {
        if (error_out) *error_out = "No outgoing Thank-You Mail found in Slot 1";
        return false;
    }
    const auto& ty = *last_mailbox_.own_thank_you;
    if (MailIdToHex(ty.mail.mail_id) != outgoing_sos_->mail_id_hex) {
        if (error_out) *error_out = "Slot 1 Thank-You Mail does not match your online SOS";
        return false;
    }
    if (thank_you_in_flight_) {
        if (error_out) *error_out = "Thank-You upload already in progress";
        return false;
    }

    thank_you_in_flight_ = true;
    status_line_ = "Sending Thank-You Mail...";
    HttpJob job;
    job.kind = JobKind::SendThankYou;
    job.target_uuid = outgoing_sos_->rescue_uuid;
    job.request.method = "POST";
    job.request.url = endpoint_ + "/v1/rescues/" + outgoing_sos_->rescue_uuid + "/thank-you";
    job.request.body = "{\"thank_you_password\":" + EscapeJsonString(ty.password) +
                       ",\"owner_token\":" + EscapeJsonString(outgoing_sos_->owner_token) + "}";
    EnqueueJob(std::move(job));
    RebuildSnapshotLocked();
    return true;
}

bool OnlineRescueService::RequestCancelOwnSos(std::string* error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!online_enabled_) {
        if (error_out) *error_out = "Online Rescues are disabled (Offline mode)";
        return false;
    }
    if (!outgoing_sos_ || outgoing_sos_->rescue_uuid.empty() || outgoing_sos_->owner_token.empty() ||
        (outgoing_sos_->status != "open" && outgoing_sos_->status != "claimed")) {
        if (error_out) *error_out = "No cancellable open/claimed SOS listing";
        return false;
    }
    if (cancel_in_flight_) {
        if (error_out) *error_out = "Cancel already in progress";
        return false;
    }

    cancel_in_flight_ = true;
    status_line_ = "Cancelling online SOS...";
    HttpJob job;
    job.kind = JobKind::CancelSos;
    job.target_uuid = outgoing_sos_->rescue_uuid;
    job.request.method = "POST";
    job.request.url = endpoint_ + "/v1/rescues/" + outgoing_sos_->rescue_uuid + "/cancel";
    job.request.body = "{\"owner_token\":" + EscapeJsonString(outgoing_sos_->owner_token) + "}";
    EnqueueJob(std::move(job));
    RebuildSnapshotLocked();
    return true;
}

bool OnlineRescueService::ImportManualPassword(uint8_t* main_ram,
                                               size_t main_ram_size,
                                               pmdsky::Region region,
                                               std::string_view password,
                                               std::string* message_out) {
    InjectedPasswordKind kind = InjectedPasswordKind::None;
    RescueMail decoded{};
    std::string err;
    if (!InjectPasswordAuto(main_ram, main_ram_size, region, password, &kind, &decoded, &err)) {
        std::lock_guard<std::mutex> lock(mu_);
        status_line_ = err;
        RebuildSnapshotLocked();
        if (message_out) *message_out = err;
        return false;
    }

    std::string ok_msg;
    switch (kind) {
        case InjectedPasswordKind::SosRequest:
            ok_msg = "Imported SOS Mail for " + DungeonDisplayName(decoded.dungeon_id) +
                     " B" + std::to_string(decoded.floor) + "F";
            break;
        case InjectedPasswordKind::AokCompletion:
            ok_msg = "Imported A-OK Mail! Team revived";
            break;
        case InjectedPasswordKind::ThankYouReceipt:
            ok_msg = "Imported Thank-You Mail reward!";
            break;
        default:
            ok_msg = "Imported Rescue password";
            break;
    }

    std::lock_guard<std::mutex> lock(mu_);
    if (kind == InjectedPasswordKind::AokCompletion && outgoing_sos_ &&
        outgoing_sos_->mail_id_hex == MailIdToHex(decoded.mail_id)) {
        outgoing_sos_->revived_in_game = true;
        PersistStateOrMarkPendingLocked();
    }
    force_next_scan_ = true;
    status_line_ = ok_msg;
    PushToast("Password Imported", ok_msg);
    RebuildSnapshotLocked();
    if (message_out) *message_out = ok_msg;
    return true;
}

void OnlineRescueService::RebuildSnapshotLocked() {
    RescueUiSnapshot& s = snapshot_;
    s.online_enabled = online_enabled_;
    s.auto_sync = auto_sync_;
    s.outside_dungeon = last_mailbox_.outside_dungeon;
    s.ram_ready = last_mailbox_.valid;
    s.busy = in_flight_ || !job_queue_.empty();
    s.endpoint.assign(endpoint_);
    if (last_mailbox_.player_team_name.empty()) {
        s.player_team_name.assign("Explorer");
    } else {
        s.player_team_name.assign(last_mailbox_.player_team_name);
    }
    s.status_line.assign(status_line_);
    if (state_save_pending_) {
        s.status_line.append(" (warning: state not yet saved)");
    }
    s.board.resize(board_.size());
    for (size_t i = 0; i < board_.size(); ++i) {
        s.board[i].rescue_uuid.assign(board_[i].rescue_uuid);
        s.board[i].mail_id_hex.assign(board_[i].mail_id_hex);
        s.board[i].dungeon_id = board_[i].dungeon_id;
        s.board[i].floor = board_[i].floor;
        s.board[i].team_name.assign(board_[i].team_name);
        s.board[i].revives_left = board_[i].revives_left;
        s.board[i].status.assign(board_[i].status);
    }
    s.board_page = board_page_;
    s.board_total_pages = board_total_pages_;
    s.board_total_open = board_total_open_;
    s.board_has_prev = board_has_prev_;
    s.board_has_next = board_has_next_;
    s.active_claim_count = claims_.size();

    if (last_mailbox_.own_sos.has_value()) {
        const auto& sm = *last_mailbox_.own_sos;
        s.own_sos_summary.assign(DungeonDisplayName(sm.mail.dungeon_id));
        s.own_sos_summary.append(" B");
        s.own_sos_summary.append(std::to_string(sm.mail.floor));
        s.own_sos_summary.append("F");
        if (outgoing_sos_ && outgoing_sos_->mail_id_hex == MailIdToHex(sm.mail.mail_id)) {
            s.own_sos_summary.append(" [");
            s.own_sos_summary.append(outgoing_sos_->status);
            s.own_sos_summary.push_back(']');
            if (!outgoing_sos_->rescuer_team_name.empty()) {
                s.own_sos_summary.append(" by ");
                s.own_sos_summary.append(outgoing_sos_->rescuer_team_name);
            }
        }
        s.active_password = FormatPassword(sm.password);
    } else if (!last_mailbox_.completed_aok.empty()) {
        s.active_password = FormatPassword(last_mailbox_.completed_aok.front().password);
        s.own_sos_summary.assign("Completed A-OK ready (");
        s.own_sos_summary.append(std::to_string(last_mailbox_.completed_aok.size()));
        s.own_sos_summary.push_back(')');
    } else if (last_mailbox_.own_thank_you.has_value()) {
        s.active_password = FormatPassword(last_mailbox_.own_thank_you->password);
        s.own_sos_summary.assign("Thank-You Mail ready to send");
    } else {
        s.own_sos_summary.assign("No active SOS request");
        s.active_password.clear();
    }

    s.can_post_own_sos =
        online_enabled_ && last_mailbox_.valid && last_mailbox_.own_sos.has_value() &&
        (!outgoing_sos_ || outgoing_sos_->status == "local_only" ||
         outgoing_sos_->status == "expired");
    s.can_apply_aok =
        last_mailbox_.valid && last_mailbox_.outside_dungeon &&
        last_mailbox_.own_sos.has_value() && outgoing_sos_.has_value() &&
        !outgoing_sos_->revived_in_game &&
        (!outgoing_sos_->cached_aok_password.empty() ||
         (online_enabled_ && !outgoing_sos_->rescue_uuid.empty() &&
          (outgoing_sos_->endpoint.empty() || outgoing_sos_->endpoint == endpoint_)));
    s.can_send_thank_you =
        online_enabled_ && last_mailbox_.valid && last_mailbox_.own_thank_you.has_value() &&
        outgoing_sos_.has_value() && !outgoing_sos_->thank_you_uploaded &&
        !outgoing_sos_->rescue_uuid.empty() && outgoing_sos_->status == "completed";
    s.can_cancel_own_sos =
        online_enabled_ && outgoing_sos_.has_value() && !outgoing_sos_->rescue_uuid.empty() &&
        (outgoing_sos_->status == "open" || outgoing_sos_->status == "claimed");

    s.can_upload_aok = false;
    if (online_enabled_ && last_mailbox_.valid) {
        for (const auto& sm : last_mailbox_.completed_aok) {
            const std::string hex = MailIdToHex(sm.mail.mail_id);
            for (const auto& c : claims_) {
                if (c.mail_id_hex == hex && !c.aok_uploaded) {
                    s.can_upload_aok = true;
                    break;
                }
            }
            if (s.can_upload_aok) break;
        }
    }
}

bool OnlineRescueService::SaveStateLocked() const {
    if (state_path_.empty()) return true;
    std::error_code ec;
    if (state_path_.has_parent_path()) {
        std::filesystem::create_directories(state_path_.parent_path(), ec);
        if (ec) return false;
    }

    std::ostringstream oss;
    oss << "{\"version\":1";
    if (outgoing_sos_.has_value()) {
        oss << ",\"outgoing_sos\":" << SerializeOutgoingSos(*outgoing_sos_);
    } else {
        oss << ",\"outgoing_sos\":null";
    }
    oss << ",\"claims\":[";
    for (size_t i = 0; i < claims_.size(); ++i) {
        if (i > 0) oss << ",";
        oss << SerializeClaimRecord(claims_[i]);
    }
    oss << "],\"pending_unclaims\":[";
    for (size_t i = 0; i < pending_unclaims_.size(); ++i) {
        if (i > 0) oss << ",";
        oss << "{"
            << "\"rescue_uuid\":" << EscapeJsonString(pending_unclaims_[i].rescue_uuid) << ","
            << "\"claim_token\":" << EscapeJsonString(pending_unclaims_[i].claim_token) << ","
            << "\"endpoint\":" << EscapeJsonString(pending_unclaims_[i].endpoint)
            << "}";
    }
    oss << "]}\n";

    std::filesystem::path tmp = state_path_;
    tmp += ".tmp";
    {
        std::ofstream out(tmp, std::ios::binary | std::ios::trunc);
        if (!out) return false;
        const std::string data = oss.str();
        out.write(data.data(), static_cast<std::streamsize>(data.size()));
        out.flush();
        if (!out) return false;
    }
    std::filesystem::rename(tmp, state_path_, ec);
    return !ec;
}

void OnlineRescueService::LoadStateLocked() {
    outgoing_sos_.reset();
    claims_.clear();
    pending_unclaims_.clear();
    if (state_path_.empty()) return;

    std::ifstream in(state_path_, std::ios::binary);
    if (!in) return;
    std::ostringstream ss;
    ss << in.rdbuf();

    JsonObject root;
    if (!ParseJsonObject(ss.str(), root)) return;

    if (const JsonValue* out_val = GetField(root, "outgoing_sos");
        out_val && out_val->is_object()) {
        const JsonObject& o = *out_val->as_object();
        OutgoingSosRecord rec;
        rec.rescue_uuid = GetString(o, "rescue_uuid");
        rec.owner_token = GetString(o, "owner_token");
        rec.endpoint = GetString(o, "endpoint");
        rec.mail_id_hex = GetString(o, "mail_id_hex");
        rec.sos_password = GetString(o, "sos_password");
        rec.dungeon_id = static_cast<uint8_t>(std::clamp<int64_t>(GetInt(o, "dungeon_id"), 0, 127));
        rec.floor = static_cast<uint8_t>(std::clamp<int64_t>(GetInt(o, "floor"), 0, 127));
        rec.team_name = GetString(o, "team_name");
        rec.status = GetString(o, "status", "local_only");
        rec.rescuer_team_name = GetString(o, "rescuer_team_name");
        rec.cached_aok_password = GetString(o, "cached_aok_password");
        rec.revived_in_game = GetBool(o, "revived_in_game");
        rec.thank_you_uploaded = GetBool(o, "thank_you_uploaded");
        if (!rec.mail_id_hex.empty()) {
            outgoing_sos_ = std::move(rec);
        }
    }

    if (const JsonValue* claims_val = GetField(root, "claims");
        claims_val && claims_val->is_array()) {
        for (const auto& item_val : *claims_val->as_array()) {
            const JsonObject* c = item_val.as_object();
            if (!c) continue;
            ClaimRecord rec;
            rec.rescue_uuid = GetString(*c, "rescue_uuid");
            rec.claim_token = GetString(*c, "claim_token");
            rec.endpoint = GetString(*c, "endpoint");
            rec.mail_id_hex = GetString(*c, "mail_id_hex");
            rec.sos_password = GetString(*c, "sos_password");
            rec.dungeon_id = static_cast<uint8_t>(std::clamp<int64_t>(GetInt(*c, "dungeon_id"), 0, 127));
            rec.floor = static_cast<uint8_t>(std::clamp<int64_t>(GetInt(*c, "floor"), 0, 127));
            rec.team_name = GetString(*c, "team_name");
            rec.sos_injected = GetBool(*c, "sos_injected");
            rec.aok_uploaded = GetBool(*c, "aok_uploaded");
            rec.thank_you_injected = GetBool(*c, "thank_you_injected");
            rec.completed_aok_password = GetString(*c, "completed_aok_password");
            if (!rec.rescue_uuid.empty() && !rec.mail_id_hex.empty()) {
                claims_.push_back(std::move(rec));
            }
            if (claims_.size() >= kMaxSavedClaims) break;
        }
    }

    if (const JsonValue* unclaims_val = GetField(root, "pending_unclaims");
        unclaims_val && unclaims_val->is_array()) {
        for (const auto& item_val : *unclaims_val->as_array()) {
            const JsonObject* u = item_val.as_object();
            if (!u) continue;
            PendingUnclaim rec;
            rec.rescue_uuid = GetString(*u, "rescue_uuid");
            rec.claim_token = GetString(*u, "claim_token");
            rec.endpoint = GetString(*u, "endpoint");
            if (!rec.rescue_uuid.empty() && !rec.claim_token.empty() && !rec.endpoint.empty()) {
                pending_unclaims_.push_back(std::move(rec));
            }
        }
    }
}

} // namespace skyrecomp::rescue
