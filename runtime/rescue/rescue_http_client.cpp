#include "rescue_http_client.hpp"

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cstring>

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <winhttp.h>
#elif defined(__linux__) && defined(SKY_HAVE_LIBCURL)
#include <curl/curl.h>
#endif

namespace skyrecomp::rescue {
namespace {

bool StartsWithInsensitive(std::string_view str, std::string_view prefix) noexcept {
    if (str.size() < prefix.size()) return false;
    for (size_t i = 0; i < prefix.size(); ++i) {
        if (std::tolower(static_cast<unsigned char>(str[i])) !=
            std::tolower(static_cast<unsigned char>(prefix[i]))) {
            return false;
        }
    }
    return true;
}

bool IsHostBoundary(std::string_view s, size_t pos) noexcept {
    if (pos >= s.size()) return true;
    const char ch = s[pos];
    return ch == ':' || ch == '/' || ch == '?' || ch == '#';
}

} // namespace

bool IsAllowedRescueUrl(std::string_view url, std::string* error_out) {
    if (url.empty() || url.size() > 1024) {
        if (error_out) *error_out = "Rescue URL must be non-empty and under 1024 characters";
        return false;
    }
    for (unsigned char ch : url) {
        if (ch <= 0x20 || ch == 0x7F) {
            if (error_out) *error_out = "Rescue URL contains invalid whitespace or control characters";
            return false;
        }
    }

    size_t host_start = 0;
    bool is_https = false;
    if (StartsWithInsensitive(url, "https://")) {
        is_https = true;
        host_start = 8;
    } else if (StartsWithInsensitive(url, "http://")) {
        host_start = 7;
    } else {
        if (error_out) *error_out = "Rescue URL must start with https:// (or http://localhost / http://127.0.0.1)";
        return false;
    }

    const std::string_view rest = url.substr(host_start);
    const size_t slash = rest.find_first_of("/?#");
    const std::string_view authority = (slash == std::string_view::npos) ? rest : rest.substr(0, slash);
    if (authority.empty() || authority.find('@') != std::string_view::npos) {
        if (error_out) *error_out = "Rescue URL host is missing or contains forbidden credentials";
        return false;
    }

    if (!is_https) {
        const bool is_localhost = StartsWithInsensitive(authority, "localhost") &&
                                  IsHostBoundary(authority, 9);
        const bool is_loopback_v4 = StartsWithInsensitive(authority, "127.0.0.1") &&
                                    IsHostBoundary(authority, 9);
        if (!is_localhost && !is_loopback_v4) {
            if (error_out) *error_out = "Plain HTTP is allowed only for localhost or 127.0.0.1";
            return false;
        }
    }
    return true;
}

bool NormalizeRescueEndpoint(std::string_view raw_url,
                             std::string& out_normalized,
                             std::string* error_out) {
    while (!raw_url.empty() && std::isspace(static_cast<unsigned char>(raw_url.front()))) {
        raw_url.remove_prefix(1);
    }
    while (!raw_url.empty() &&
           (std::isspace(static_cast<unsigned char>(raw_url.back())) || raw_url.back() == '/')) {
        raw_url.remove_suffix(1);
    }
    if (raw_url.find('?') != std::string_view::npos ||
        raw_url.find('#') != std::string_view::npos) {
        if (error_out) *error_out = "Rescue endpoint base URL cannot contain '?' or '#'";
        return false;
    }
    if (!IsAllowedRescueUrl(raw_url, error_out)) return false;
    out_normalized.assign(raw_url);
    return true;
}

#if !defined(__APPLE__)

#if defined(_WIN32)
namespace {

std::wstring ToWide(std::string_view s) {
    if (s.empty()) return {};
    const int needed = MultiByteToWideChar(CP_UTF8, 0, s.data(), static_cast<int>(s.size()), nullptr, 0);
    if (needed <= 0) return {};
    std::wstring out(static_cast<size_t>(needed), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.data(), static_cast<int>(s.size()), out.data(), needed);
    return out;
}

} // namespace

HttpResponse PerformHttpRequest(const HttpRequest& request) {
    HttpResponse resp{};
    std::string url_err;
    if (!IsAllowedRescueUrl(request.url, &url_err)) {
        resp.error = std::move(url_err);
        return resp;
    }

    const std::wstring wide_url = ToWide(request.url);
    if (wide_url.empty()) {
        resp.error = "Invalid UTF-8 URL";
        return resp;
    }

    URL_COMPONENTS uc{};
    uc.dwStructSize = sizeof(uc);
    wchar_t host_buf[256]{};
    wchar_t path_buf[1024]{};
    uc.lpszHostName = host_buf;
    uc.dwHostNameLength = sizeof(host_buf) / sizeof(wchar_t);
    uc.lpszUrlPath = path_buf;
    uc.dwUrlPathLength = sizeof(path_buf) / sizeof(wchar_t);

    if (!WinHttpCrackUrl(wide_url.c_str(), static_cast<DWORD>(wide_url.size()), 0, &uc)) {
        resp.error = "Failed to parse Rescue URL";
        return resp;
    }

    HINTERNET session = WinHttpOpen(
        L"SkyRecompiled/1.0",
        WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY,
        WINHTTP_NO_PROXY_NAME,
        WINHTTP_NO_PROXY_BYPASS,
        0);
    if (!session) {
        resp.error = "WinHttpOpen failed";
        return resp;
    }

    WinHttpSetTimeouts(
        session,
        kHttpConnectTimeoutSeconds * 1000,
        kHttpConnectTimeoutSeconds * 1000,
        kHttpTotalTimeoutSeconds * 1000,
        kHttpTotalTimeoutSeconds * 1000);

    HINTERNET connect = WinHttpConnect(session, host_buf, uc.nPort, 0);
    if (!connect) {
        WinHttpCloseHandle(session);
        resp.error = "WinHttpConnect failed";
        return resp;
    }

    const std::wstring wide_method = ToWide(request.method);
    const DWORD flags = (uc.nScheme == INTERNET_SCHEME_HTTPS) ? WINHTTP_FLAG_SECURE : 0;
    HINTERNET hreq = WinHttpOpenRequest(
        connect,
        wide_method.c_str(),
        path_buf[0] ? path_buf : L"/",
        nullptr,
        WINHTTP_NO_REFERER,
        WINHTTP_DEFAULT_ACCEPT_TYPES,
        flags);
    if (!hreq) {
        WinHttpCloseHandle(connect);
        WinHttpCloseHandle(session);
        resp.error = "WinHttpOpenRequest failed";
        return resp;
    }

    std::wstring headers = L"Accept: application/json\r\n";
    if (!request.body.empty()) {
        headers += L"Content-Type: " + ToWide(request.content_type) + L"\r\n";
    }

    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::seconds(kHttpTotalTimeoutSeconds);
    auto remaining_ms = [&deadline]() -> DWORD {
        const auto now = std::chrono::steady_clock::now();
        if (now >= deadline) return 0;
        const auto ms =
            std::chrono::duration_cast<std::chrono::milliseconds>(deadline - now).count();
        return static_cast<DWORD>(std::max<long long>(1, ms));
    };

    DWORD send_rem = remaining_ms();
    DWORD conn_rem = std::min<DWORD>(send_rem, static_cast<DWORD>(kHttpConnectTimeoutSeconds * 1000));
    WinHttpSetOption(hreq, WINHTTP_OPTION_CONNECT_TIMEOUT, &conn_rem, sizeof(conn_rem));
    WinHttpSetOption(hreq, WINHTTP_OPTION_SEND_TIMEOUT, &send_rem, sizeof(send_rem));
    WinHttpSetOption(hreq, WINHTTP_OPTION_RECEIVE_TIMEOUT, &send_rem, sizeof(send_rem));

    const BOOL sent = WinHttpSendRequest(
        hreq,
        headers.c_str(),
        static_cast<DWORD>(headers.size()),
        request.body.empty() ? WINHTTP_NO_REQUEST_DATA : const_cast<char*>(request.body.data()),
        static_cast<DWORD>(request.body.size()),
        static_cast<DWORD>(request.body.size()),
        0);
    DWORD recv_rem = remaining_ms();
    if (!sent || recv_rem == 0) {
        WinHttpCloseHandle(hreq);
        WinHttpCloseHandle(connect);
        WinHttpCloseHandle(session);
        resp.error = recv_rem == 0 ? "HTTP request timed out" : "HTTP send failed";
        return resp;
    }
    WinHttpSetOption(hreq, WINHTTP_OPTION_RECEIVE_TIMEOUT, &recv_rem, sizeof(recv_rem));
    if (!WinHttpReceiveResponse(hreq, nullptr)) {
        WinHttpCloseHandle(hreq);
        WinHttpCloseHandle(connect);
        WinHttpCloseHandle(session);
        resp.error = "HTTP request timed out or failed";
        return resp;
    }

    DWORD status_code = 0;
    DWORD status_size = sizeof(status_code);
    WinHttpQueryHeaders(
        hreq,
        WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
        WINHTTP_HEADER_NAME_BY_INDEX,
        &status_code,
        &status_size,
        WINHTTP_NO_HEADER_INDEX);
    resp.status_code = static_cast<int>(status_code);

    DWORD avail = 0;
    while (true) {
        DWORD rem = remaining_ms();
        if (rem == 0) {
            resp.error = "HTTP request timed out";
            break;
        }
        WinHttpSetOption(hreq, WINHTTP_OPTION_RECEIVE_TIMEOUT, &rem, sizeof(rem));
        if (!WinHttpQueryDataAvailable(hreq, &avail)) {
            resp.error = "WinHttpQueryDataAvailable failed";
            break;
        }
        if (avail == 0) {
            break;
        }
        if (resp.body.size() + avail > kMaxHttpResponseBytes) {
            resp.error = "Response exceeded 256 KiB limit";
            break;
        }
        rem = remaining_ms();
        if (rem == 0) {
            resp.error = "HTTP request timed out";
            break;
        }
        WinHttpSetOption(hreq, WINHTTP_OPTION_RECEIVE_TIMEOUT, &rem, sizeof(rem));
        const size_t prev = resp.body.size();
        resp.body.resize(prev + avail);
        DWORD read_bytes = 0;
        if (!WinHttpReadData(hreq, resp.body.data() + prev, avail, &read_bytes)) {
            resp.error = "WinHttpReadData failed";
            break;
        }
        resp.body.resize(prev + read_bytes);
    }

    WinHttpCloseHandle(hreq);
    WinHttpCloseHandle(connect);
    WinHttpCloseHandle(session);
    return resp;
}

#elif defined(__linux__) && defined(SKY_HAVE_LIBCURL)

namespace {

size_t CurlWriteCallback(char* ptr, size_t size, size_t nmemb, void* userdata) {
    auto* out = static_cast<std::string*>(userdata);
    const size_t bytes = size * nmemb;
    if (out->size() + bytes > kMaxHttpResponseBytes) {
        return 0; // Abort transfer on overflow
    }
    out->append(ptr, bytes);
    return bytes;
}

} // namespace

HttpResponse PerformHttpRequest(const HttpRequest& request) {
    HttpResponse resp{};
    std::string url_err;
    if (!IsAllowedRescueUrl(request.url, &url_err)) {
        resp.error = std::move(url_err);
        return resp;
    }

    static const bool curl_init = (curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK);
    (void)curl_init;

    CURL* curl = curl_easy_init();
    if (!curl) {
        resp.error = "curl_easy_init failed";
        return resp;
    }

    struct curl_slist* headers = nullptr;
    headers = curl_slist_append(headers, "Accept: application/json");
    if (!request.body.empty()) {
        const std::string ct = "Content-Type: " + request.content_type;
        headers = curl_slist_append(headers, ct.c_str());
    }

    curl_easy_setopt(curl, CURLOPT_URL, request.url.c_str());
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers);
    curl_easy_setopt(curl, CURLOPT_USERAGENT, "SkyRecompiled/1.0");
    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, static_cast<long>(kHttpConnectTimeoutSeconds));
    curl_easy_setopt(curl, CURLOPT_TIMEOUT, static_cast<long>(kHttpTotalTimeoutSeconds));
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, CurlWriteCallback);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &resp.body);
    curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L);

    if (request.method == "POST") {
        curl_easy_setopt(curl, CURLOPT_POST, 1L);
        curl_easy_setopt(curl, CURLOPT_POSTFIELDS, request.body.data());
        curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE, static_cast<long>(request.body.size()));
    }

    const CURLcode rc = curl_easy_perform(curl);
    if (rc != CURLE_OK) {
        resp.error = curl_easy_strerror(rc);
    } else {
        long code = 0;
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &code);
        resp.status_code = static_cast<int>(code);
    }

    curl_slist_free_all(headers);
    curl_easy_cleanup(curl);
    return resp;
}

#else

HttpResponse PerformHttpRequest(const HttpRequest& request) {
    HttpResponse resp{};
    std::string url_err;
    if (!IsAllowedRescueUrl(request.url, &url_err)) {
        resp.error = std::move(url_err);
        return resp;
    }
    resp.error = "Online Rescue HTTP client unavailable (built without libcurl)";
    return resp;
}

#endif

#endif // !__APPLE__

} // namespace skyrecomp::rescue
