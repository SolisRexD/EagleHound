#pragma once

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <winsock2.h>

#include <atomic>
#include <cerrno>
#include <cstdint>
#include <functional>
#include <string>
#include <thread>

namespace eh {

class LocalCommandReceiver {
public:
    using Callback = std::function<void(std::string)>;

    LocalCommandReceiver() = default;
    LocalCommandReceiver(const LocalCommandReceiver&) = delete;
    LocalCommandReceiver& operator=(const LocalCommandReceiver&) = delete;

    ~LocalCommandReceiver() { stop(); }

    bool start(uint16_t port, Callback callback) {
        if (thread_.joinable() || !callback) return false;
        WSADATA data{};
        if (WSAStartup(MAKEWORD(2, 2), &data) != 0) return false;
        winsock_started_ = true;
        listen_socket_ = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (listen_socket_ == INVALID_SOCKET) {
            WSACleanup();
            return false;
        }
        sockaddr_in address{};
        address.sin_family = AF_INET;
        address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        address.sin_port = htons(port);
        if (bind(listen_socket_, reinterpret_cast<const sockaddr*>(&address), sizeof(address)) == SOCKET_ERROR ||
            listen(listen_socket_, 1) == SOCKET_ERROR) {
            closesocket(listen_socket_);
            listen_socket_ = INVALID_SOCKET;
            WSACleanup();
            winsock_started_ = false;
            return false;
        }
        callback_ = std::move(callback);
        stop_requested_.store(false);
        thread_ = std::thread([this] { run(); });
        return true;
    }

    void stop() {
        stop_requested_.store(true);
        if (listen_socket_ != INVALID_SOCKET) {
            shutdown(listen_socket_, SD_BOTH);
            closesocket(listen_socket_);
            listen_socket_ = INVALID_SOCKET;
        }
        if (thread_.joinable()) thread_.join();
        if (winsock_started_) {
            WSACleanup();
            winsock_started_ = false;
        }
    }

private:
    void run() {
        while (!stop_requested_.load()) {
            sockaddr_in peer{};
            int peer_size = sizeof(peer);
            SOCKET client = accept(listen_socket_, reinterpret_cast<sockaddr*>(&peer), &peer_size);
            if (client == INVALID_SOCKET) {
                if (!stop_requested_.load()) continue;
                break;
            }
            std::string pending;
            char buffer[2048];
            while (!stop_requested_.load()) {
                const int count = recv(client, buffer, sizeof(buffer), 0);
                if (count <= 0) break;
                pending.append(buffer, static_cast<size_t>(count));
                size_t newline = 0;
                while ((newline = pending.find('\n')) != std::string::npos) {
                    std::string line = pending.substr(0, newline);
                    pending.erase(0, newline + 1);
                    if (!line.empty() && callback_) callback_(std::move(line));
                }
            }
            shutdown(client, SD_BOTH);
            closesocket(client);
        }
    }

    SOCKET listen_socket_ = INVALID_SOCKET;
    std::atomic<bool> stop_requested_{false};
    Callback callback_;
    std::thread thread_;
    bool winsock_started_ = false;
};

}  // namespace eh
