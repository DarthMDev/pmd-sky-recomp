#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>

namespace skyrecomp::rescue {

inline constexpr size_t kMaxHttpResponseBytes = 256u * 1024u; // 256 KiB cap
inline constexpr int kHttpConnectTimeoutSeconds = 5;
inline constexpr int kHttpTotalTimeoutSeconds = 10;

struct HttpRequest {
    std::string method = "GET"; // "GET" or "POST"
    std::string url;
    std::string body;
    std::string content_type = "application/json";
};

struct HttpResponse {
    int status_code = 0;
    std::string body;
    std::string error;
};

/// Validates that `url` uses https:// (or http://127.0.0.1 / http://localhost) and has no control/userinfo hazards.
[[nodiscard]] bool IsAllowedRescueUrl(std::string_view url, std::string* error_out = nullptr);

/// Normalizes a base rescue endpoint URL (trims whitespace and trailing slashes) and validates it.
[[nodiscard]] bool NormalizeRescueEndpoint(std::string_view raw_url,
                                           std::string& out_normalized,
                                           std::string* error_out = nullptr);

/// Performs a synchronous HTTP(S) request with bounded timeouts and payload limits.
/// Implemented in rescue_http_client_apple.mm (Apple) and rescue_http_client.cpp (Windows/Linux).
[[nodiscard]] HttpResponse PerformHttpRequest(const HttpRequest& request);

} // namespace skyrecomp::rescue
