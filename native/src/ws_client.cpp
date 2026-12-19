#include "ws_client.hpp"

#include <windows.h>
#include <winhttp.h>

#include <algorithm>
#include <cstring>

namespace eh {
namespace {

std::wstring to_wide(const std::string& s) {
    if (s.empty()) return {};
    int n = MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), nullptr, 0);
    std::wstring out((size_t)n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), out.data(), n);
    return out;
}

struct ParsedWsUrl {
    bool secure = false;
    std::string host;
    INTERNET_PORT port = 80;
    std::string path = "/v1/stream/session";
};

bool parse_ws_url(const std::string& url, ParsedWsUrl& out) {
    std::string s = url;
    if (s.rfind("ws://", 0) == 0) {
        out.secure = false;
        s = s.substr(5);
        out.port = 80;
    } else if (s.rfind("wss://", 0) == 0) {
        out.secure = true;
        s = s.substr(6);
        out.port = 443;
    } else if (s.rfind("http://", 0) == 0) {
        out.secure = false;
        s = s.substr(7);
        out.port = 80;
    } else if (s.rfind("https://", 0) == 0) {
        out.secure = true;
        s = s.substr(8);
        out.port = 443;
    } else {
        return false;
    }

    size_t slash = s.find('/');
    std::string hostport = (slash == std::string::npos) ? s : s.substr(0, slash);
    out.path = (slash == std::string::npos || slash == s.size() - 1) ? "/v1/stream/session" : s.substr(slash);

    size_t colon = hostport.rfind(':');
    if (colon != std::string::npos && hostport.find(']') == std::string::npos) {
        out.host = hostport.substr(0, colon);
        out.port = (INTERNET_PORT)std::atoi(hostport.substr(colon + 1).c_str());
    } else {
        out.host = hostport;
    }
    return !out.host.empty() && out.port > 0;
}

bool is_loopback(const std::string& host) {
    return host == "127.0.0.1" || host == "localhost" || host == "::1";
}

}  // namespace

struct WsClient::Impl {
    HINTERNET h_session = nullptr;
    HINTERNET h_connect = nullptr;
    HINTERNET h_ws = nullptr;
};

WsClient::WsClient() : impl_(new Impl()) {}
WsClient::~WsClient() {
    close();
    delete impl_;
}

bool WsClient::connect(const std::string& url, const std::string& api_key, std::string& err) {
    close();
    ParsedWsUrl u;
    if (!parse_ws_url(url, u)) {
        err = "invalid ws url: " + url;
        return false;
    }

    const DWORD access = is_loopback(u.host) ? WINHTTP_ACCESS_TYPE_NO_PROXY : WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY;
    impl_->h_session = WinHttpOpen(L"EagleHoundNative/1.0", access, WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!impl_->h_session) {
        err = "WinHttpOpen failed (" + std::to_string(GetLastError()) + ")";
        return false;
    }
    WinHttpSetTimeouts(impl_->h_session, 10000, 10000, 30000, 0);

    std::wstring whost = to_wide(u.host);
    impl_->h_connect = WinHttpConnect(impl_->h_session, whost.c_str(), u.port, 0);
    if (!impl_->h_connect) {
        err = "WinHttpConnect failed (" + std::to_string(GetLastError()) + ")";
        close();
        return false;
    }

    std::wstring wpath = to_wide(u.path);
    DWORD req_flags = u.secure ? WINHTTP_FLAG_SECURE : 0;
    HINTERNET h_req = WinHttpOpenRequest(impl_->h_connect, L"GET", wpath.c_str(), L"HTTP/1.1",
                                         WINHTTP_NO_REFERER, WINHTTP_DEFAULT_ACCEPT_TYPES, req_flags);
    if (!h_req) {
        err = "WinHttpOpenRequest failed (" + std::to_string(GetLastError()) + ")";
        close();
        return false;
    }

    if (!WinHttpSetOption(h_req, WINHTTP_OPTION_UPGRADE_TO_WEB_SOCKET, nullptr, 0)) {
        err = "WinHttpSetOption(UPGRADE_TO_WEB_SOCKET) failed (" + std::to_string(GetLastError()) + ")";
        WinHttpCloseHandle(h_req);
        close();
        return false;
    }

    std::wstring extra_headers;
    if (!api_key.empty()) {
        extra_headers = L"Authorization: Bearer " + to_wide(api_key) + L"\r\n";
    }
    BOOL ok = WinHttpSendRequest(
        h_req,
        extra_headers.empty() ? WINHTTP_NO_ADDITIONAL_HEADERS : extra_headers.c_str(),
        extra_headers.empty() ? 0 : (DWORD)-1L,
        WINHTTP_NO_REQUEST_DATA, 0, 0, 0);
    if (!ok || !WinHttpReceiveResponse(h_req, nullptr)) {
        err = "WebSocket handshake failed (" + std::to_string(GetLastError()) + ")";
        WinHttpCloseHandle(h_req);
        close();
        return false;
    }

    DWORD status = 0, status_sz = sizeof(status);
    WinHttpQueryHeaders(h_req, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                        WINHTTP_HEADER_NAME_BY_INDEX, &status, &status_sz, WINHTTP_NO_HEADER_INDEX);
    if (status != 101) {
        err = "WebSocket upgrade rejected with HTTP " + std::to_string(status);
        WinHttpCloseHandle(h_req);
        close();
        return false;
    }

    impl_->h_ws = WinHttpWebSocketCompleteUpgrade(h_req, 0);
    WinHttpCloseHandle(h_req);
    if (!impl_->h_ws) {
        err = "WinHttpWebSocketCompleteUpgrade failed (" + std::to_string(GetLastError()) + ")";
        close();
        return false;
    }
    return true;
}

bool WsClient::send_text(const std::string& text, std::string& err) {
    std::lock_guard<std::mutex> lk(send_mu_);
    if (!impl_->h_ws) { err = "not connected"; return false; }
    DWORD rc = WinHttpWebSocketSend(impl_->h_ws, WINHTTP_WEB_SOCKET_UTF8_MESSAGE_BUFFER_TYPE,
                                    (PVOID)text.data(), (DWORD)text.size());
    if (rc != ERROR_SUCCESS) {
        err = "WinHttpWebSocketSend(text) failed (" + std::to_string(rc) + ")";
        return false;
    }
    return true;
}

bool WsClient::send_binary(const uint8_t* data, size_t len, std::string& err) {
    std::lock_guard<std::mutex> lk(send_mu_);
    if (!impl_->h_ws) { err = "not connected"; return false; }
    DWORD rc = WinHttpWebSocketSend(impl_->h_ws, WINHTTP_WEB_SOCKET_BINARY_MESSAGE_BUFFER_TYPE,
                                    (PVOID)data, (DWORD)len);
    if (rc != ERROR_SUCCESS) {
        err = "WinHttpWebSocketSend(binary) failed (" + std::to_string(rc) + ")";
        return false;
    }
    return true;
}

bool WsClient::recv_text(std::string& out_text, bool& closed, std::string& err) {
    out_text.clear();
    closed = false;
    if (!impl_->h_ws) { err = "not connected"; return false; }
    char buf[8192];
    while (true) {
        DWORD nread = 0;
        WINHTTP_WEB_SOCKET_BUFFER_TYPE btype{};
        DWORD rc = WinHttpWebSocketReceive(impl_->h_ws, buf, sizeof(buf), &nread, &btype);
        if (rc != ERROR_SUCCESS) {
            err = "WinHttpWebSocketReceive failed (" + std::to_string(rc) + ")";
            return false;
        }
        if (btype == WINHTTP_WEB_SOCKET_CLOSE_BUFFER_TYPE) {
            closed = true;
            return false;
        }
        if (btype == WINHTTP_WEB_SOCKET_UTF8_FRAGMENT_BUFFER_TYPE) {
            out_text.append(buf, nread);
            continue;
        }
        if (btype == WINHTTP_WEB_SOCKET_UTF8_MESSAGE_BUFFER_TYPE) {
            out_text.append(buf, nread);
            return true;
        }
        // Ignore unexpected binary frames from server.
    }
}

void WsClient::close() {
    std::lock_guard<std::mutex> lk(send_mu_);
    if (impl_->h_ws) {
        WinHttpWebSocketClose(impl_->h_ws, WINHTTP_WEB_SOCKET_SUCCESS_CLOSE_STATUS, nullptr, 0);
        WinHttpCloseHandle(impl_->h_ws);
        impl_->h_ws = nullptr;
    }
    if (impl_->h_connect) {
        WinHttpCloseHandle(impl_->h_connect);
        impl_->h_connect = nullptr;
    }
    if (impl_->h_session) {
        WinHttpCloseHandle(impl_->h_session);
        impl_->h_session = nullptr;
    }
}

}  // namespace eh
