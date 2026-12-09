#pragma once

#include "guest_rescue_bridge.hpp"
#include "rescue_http_client.hpp"

#include <condition_variable>
#include <cstdint>
#include <deque>
#include <filesystem>
#include <functional>
#include <mutex>
#include <optional>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

namespace skyrecomp::rescue {

inline constexpr const char* kDefaultRescueEndpoint =
    "https://sky-rescue-worker.darthanonymous1.workers.dev";
inline constexpr size_t kBoardPageSize = 8;
inline constexpr size_t kMaxBoardPages = 13; // 8 * 13 = 104 missions (matches Rescue Team DX)
inline constexpr size_t kMaxBoardEntries = kBoardPageSize;

using HttpTransportFn = std::function<HttpResponse(const HttpRequest&)>;

struct OutgoingSosRecord {
    std::string rescue_uuid;
    std::string owner_token;
    std::string endpoint;
    std::string mail_id_hex;
    std::string sos_password;
    uint8_t dungeon_id = 0;
    uint8_t floor = 0;
    std::string team_name;
    std::string status = "local_only"; // local_only, open, claimed, completed, expired
    std::string rescuer_team_name;
    std::string cached_aok_password;
    bool revived_in_game = false;
    bool thank_you_uploaded = false;
    bool post_rejected = false;
    uint64_t next_post_retry_ms = 0;
    bool ty_rejected = false;
    uint64_t next_ty_retry_ms = 0;
};

struct ClaimRecord {
    std::string rescue_uuid;
    std::string claim_token;
    std::string endpoint;
    std::string mail_id_hex;
    std::string sos_password;
    uint8_t dungeon_id = 0;
    uint8_t floor = 0;
    std::string team_name;
    bool sos_injected = false;
    bool aok_uploaded = false;
    bool thank_you_injected = false;
    std::string completed_aok_password;
    bool aok_rejected = false;
    uint64_t next_aok_retry_ms = 0;
};

struct BoardListing {
    std::string rescue_uuid;
    std::string mail_id_hex;
    uint8_t dungeon_id = 0;
    uint8_t floor = 0;
    std::string team_name;
    uint8_t revives_left = 3;
    std::string status;
};

struct ToastNotice {
    std::string title;
    std::string body;
};

struct BoardControlFlags {
    bool online_enabled = false;
    bool busy = false;
    bool has_prev = false;
    bool has_next = false;
    size_t board_count = 0;
    bool has_active_password = false;
};

struct PendingUnclaim {
    std::string rescue_uuid;
    std::string claim_token;
    std::string endpoint;
    uint64_t next_retry_ms = 0;
};

struct RescueUiSnapshot {
    bool online_enabled = true;
    bool auto_sync = true;
    bool outside_dungeon = false;
    bool ram_ready = false;
    bool busy = false;
    std::string endpoint;
    std::string player_team_name = "Explorer";
    std::string status_line = "Ready";
    std::string own_sos_summary = "No active SOS request";
    bool can_post_own_sos = false;
    bool can_apply_aok = false;
    bool can_upload_aok = false;
    bool can_send_thank_you = false;
    bool can_cancel_own_sos = false;
    std::string active_password;
    std::vector<BoardListing> board;
    size_t board_page = 0;        // 0-based page index (0..kMaxBoardPages-1)
    size_t board_total_pages = 1; // 1..kMaxBoardPages
    size_t board_total_open = 0;  // Total open SOS listings matching filter
    bool board_has_prev = false;
    bool board_has_next = false;
    size_t active_claim_count = 0;
};

/// Asynchronous coordinator bridging live Friend Rescue RAM state with the Pelipper Online Rescue Board.
class OnlineRescueService {
public:
    explicit OnlineRescueService(HttpTransportFn transport = nullptr);
    ~OnlineRescueService();

    OnlineRescueService(const OnlineRescueService&) = delete;
    OnlineRescueService& operator=(const OnlineRescueService&) = delete;

    /// Configures endpoint URL, online/auto-sync toggles, and optional atomic state file path.
    bool Configure(std::string_view endpoint,
                   bool online_enabled,
                   bool auto_sync,
                   const std::filesystem::path& state_path,
                   std::string* error_out = nullptr);

    /// Main-thread per-frame pump: drains async HTTP results, applies safe guest RAM updates, and throttles scans/polls.
    void Tick(uint8_t* main_ram,
              size_t main_ram_size,
              pmdsky::Region region,
              uint64_t now_ms);

    /// Triggers an async GET /v1/rescues?status=open&limit=8&offset=... refresh for current page.
    bool RequestRefreshBoard(std::string* error_out = nullptr);

    /// Advances to the next Rescue Board page (up to kMaxBoardPages) and fetches it asynchronously.
    bool RequestNextBoardPage(std::string* error_out = nullptr);

    /// Returns to the previous Rescue Board page and fetches it asynchronously.
    bool RequestPrevBoardPage(std::string* error_out = nullptr);

    /// Triggers an async POST /v1/rescues for the player's Slot 0 SOS Mail.
    bool RequestPostOwnSos(std::string* error_out = nullptr);

    /// Triggers an async POST /v1/rescues/:id/claim for board slot `index`.
    bool RequestClaimBoardEntry(size_t index,
                                std::string* error_out = nullptr,
                                std::string_view expected_uuid = {});

    /// Applies any cached received A-OK Mail into Slot 0 / Slot 1 on the main thread.
    bool RequestApplyReceivedAok(uint8_t* main_ram,
                                 size_t main_ram_size,
                                 pmdsky::Region region,
                                 std::string* error_out = nullptr);

    /// Uploads completed A-OK Mail(s) from Slots 2..31 to POST /v1/rescues/:id/complete.
    bool RequestUploadCompletedAok(std::string* error_out = nullptr);

    /// Uploads outgoing Thank-You Mail from Slot 1 to POST /v1/rescues/:id/thank-you.
    bool RequestSendThankYou(std::string* error_out = nullptr);

    /// Cancels the player's open/claimed SOS request on the board via POST /v1/rescues/:id/cancel.
    bool RequestCancelOwnSos(std::string* error_out = nullptr);

    /// Imports an offline/manual 54-char SOS, A-OK, or Thank-You password directly into guest RAM.
    bool ImportManualPassword(uint8_t* main_ram,
                              size_t main_ram_size,
                              pmdsky::Region region,
                              std::string_view password,
                              std::string* message_out = nullptr);

    /// Pops the next queued in-game toast notification, if any.
    bool PopToast(std::string& title_out, std::string& body_out);

    /// Returns a thread-safe UI snapshot for the in-game overlay.
    [[nodiscard]] RescueUiSnapshot GetSnapshot() const;

    /// Copies the UI snapshot into `out`, reusing `out`'s existing heap capacity.
    void CopySnapshot(RescueUiSnapshot& out) const;

    /// Allocation-free read of board button/slot enablement flags for per-frame UI rendering.
    [[nodiscard]] BoardControlFlags GetBoardControlFlags() const noexcept;

private:
    enum class JobKind {
        RefreshBoard,
        PostSos,
        ClaimEntry,
        UnclaimEntry,
        CancelSos,
        PollOwnSos,
        UploadAok,
        SendThankYou,
        PollThankYou,
    };

    struct HttpJob {
        JobKind kind = JobKind::RefreshBoard;
        HttpRequest request;
        std::string origin_endpoint;
        std::string target_uuid;
        std::string target_mail_id_hex;
        std::string payload_password;
        std::string payload_claim_token;
        std::string team_name;
        size_t target_page = 0;
        bool is_page_clamp_retry = false;
        uint64_t endpoint_epoch = 1;
        uint64_t read_epoch = 1;
        bool force_apply_aok = false;
    };

    struct CompletedJob {
        HttpJob job;
        HttpResponse response;
    };

    void WorkerLoop();
    void EnqueueJob(HttpJob job);
    void EnqueueBoardFetchLocked(size_t target_page, bool is_clamp_retry = false);
    void ClearPendingOnlineJobsLocked();
    void NoteJobTransportFailureLocked(const HttpJob& job, uint64_t now_ms);
    std::string GenerateClientToken();
    void PersistStateOrMarkPendingLocked();
    void HandleCompletedJob(const CompletedJob& completed,
                            uint8_t* main_ram,
                            size_t main_ram_size,
                            pmdsky::Region region,
                            uint64_t now_ms);
    void ReconcileMailbox(uint8_t* main_ram,
                          size_t main_ram_size,
                          pmdsky::Region region,
                          uint64_t now_ms);
    void PushToast(std::string title, std::string body);
    void RebuildSnapshotLocked();
    [[nodiscard]] bool SaveStateLocked() const;
    void LoadStateLocked();
    void NoteNetworkFailure(uint64_t now_ms);
    void ResetNetworkBackoff();

    HttpTransportFn transport_;
    mutable std::mutex mu_;
    std::condition_variable cv_;
    std::deque<HttpJob> job_queue_;
    std::deque<CompletedJob> completed_queue_;
    std::thread worker_;
    bool stop_worker_ = false;
    bool in_flight_ = false;

    std::string endpoint_ = kDefaultRescueEndpoint;
    uint64_t endpoint_epoch_ = 1;
    uint64_t read_epoch_ = 1;
    bool online_enabled_ = true;
    bool auto_sync_ = true;
    std::filesystem::path state_path_;
    bool state_save_pending_ = false;
    size_t poll_ty_cursor_ = 0;
    uint64_t token_seq_ = 0;

    MailboxSnapshot last_mailbox_{};
    std::optional<OutgoingSosRecord> outgoing_sos_;
    std::vector<ClaimRecord> claims_;
    std::vector<PendingUnclaim> pending_unclaims_;
    std::string unclaiming_uuid_;
    std::vector<BoardListing> board_;
    size_t board_page_ = 0;
    size_t board_total_pages_ = 1;
    size_t board_total_open_ = 0;
    bool board_has_prev_ = false;
    bool board_has_next_ = false;
    std::deque<ToastNotice> toasts_;
    std::string status_line_ = "Ready";

    uint64_t last_scan_ms_ = 0;
    bool force_next_scan_ = true;
    uint64_t next_poll_ms_ = 0;
    uint32_t consecutive_failures_ = 0;

    bool post_in_flight_ = false;
    bool refresh_in_flight_ = false;
    bool poll_own_in_flight_ = false;
    bool cancel_in_flight_ = false;
    bool thank_you_in_flight_ = false;
    std::string uploading_claim_uuid_;
    std::string polling_ty_claim_uuid_;

    RescueUiSnapshot snapshot_{};
};

} // namespace skyrecomp::rescue
