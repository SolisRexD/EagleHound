#pragma once

#include <cstdint>
#include <functional>
#include <mutex>
#include <string>
#include <vector>

namespace eh {

// Pure native WinHTTP WebSocket client (bypasses Clash/system proxy for loopback).
class WsClient {
public:
    WsClient();
    ~WsClient();
    WsClient(const WsClient&) = delete;
    WsClient& operator=(const WsClient&) = delete;

    bool connect(const std::string& url, const std::string& api_key, std::string& err);
    bool send_text(const std::string& text, std::string& err);
    bool send_binary(const uint8_t* data, size_t len, std::string& err);
    // Blocks until one full UTF-8 text message arrives. Returns false on close/error.
    bool recv_text(std::string& out_text, bool& closed, std::string& err);
    void close();

private:
    struct Impl;
    Impl* impl_ = nullptr;
    std::mutex send_mu_;
};

}  // namespace eh
