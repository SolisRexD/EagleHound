#include "async_brain.hpp"
#include "json_util.hpp"

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <winhttp.h>

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <iostream>
#include <sstream>

namespace eh {
namespace {

std::wstring utf8_to_wide_b(std::string_view s) {
    if (s.empty()) return {};
    int n = MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), nullptr, 0);
    if (n <= 0) return {};
    std::wstring out((size_t)n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), out.data(), n);
    return out;
}

std::string clean_single_line(std::string_view s, size_t max_bytes = 360) {
    std::string out;
    out.reserve(s.size());
    for (char c : s) {
        if (c == '\r' || c == '\n' || c == '\t') {
            if (!out.empty() && out.back() != ' ') out.push_back(' ');
        } else {
            out.push_back(c);
        }
    }
    while (!out.empty() && out.front() == ' ') out.erase(out.begin());
    while (!out.empty() && out.back() == ' ') out.pop_back();
    if (out.size() > max_bytes) {
        // UTF-8 safe byte truncation
        size_t cut = max_bytes;
        while (cut > 0 && ((unsigned char)out[cut] & 0xC0) == 0x80) --cut;
        out.resize(cut);
    }
    return out;
}

struct ParsedHttpUrl {
    bool secure = true;
    std::wstring host;
    INTERNET_PORT port = 443;
    std::wstring path;
};

bool parse_http_url(const std::string& url, ParsedHttpUrl& out) {
    std::wstring wurl = utf8_to_wide_b(url);
    URL_COMPONENTS uc{};
    uc.dwStructSize = sizeof(uc);
    wchar_t host_buf[256]{};
    wchar_t path_buf[1024]{};
    uc.lpszHostName = host_buf;
    uc.dwHostNameLength = 256;
    uc.lpszUrlPath = path_buf;
    uc.dwUrlPathLength = 1024;
    if (!WinHttpCrackUrl(wurl.c_str(), (DWORD)wurl.size(), 0, &uc)) return false;
    out.secure = (uc.nScheme == INTERNET_SCHEME_HTTPS);
    out.host = std::wstring(uc.lpszHostName, uc.dwHostNameLength);
    out.port = uc.nPort;
    out.path = std::wstring(uc.lpszUrlPath, uc.dwUrlPathLength);
    if (out.path.empty()) out.path = L"/";
    return !out.host.empty();
}

}  // namespace

AsyncBrain::~AsyncBrain() { stop(); }

std::string AsyncBrain::base64_encode(const uint8_t* data, size_t len) {
    static constexpr char kTab[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    out.reserve(((len + 2) / 3) * 4);
    size_t i = 0;
    while (i + 3 <= len) {
        const uint32_t n = ((uint32_t)data[i] << 16) | ((uint32_t)data[i + 1] << 8) | data[i + 2];
        out.push_back(kTab[(n >> 18) & 63]);
        out.push_back(kTab[(n >> 12) & 63]);
        out.push_back(kTab[(n >> 6) & 63]);
        out.push_back(kTab[n & 63]);
        i += 3;
    }
    if (i < len) {
        uint32_t n = (uint32_t)data[i] << 16;
        if (i + 1 < len) n |= (uint32_t)data[i + 1] << 8;
        out.push_back(kTab[(n >> 18) & 63]);
        out.push_back(kTab[(n >> 12) & 63]);
        out.push_back(i + 1 < len ? kTab[(n >> 6) & 63] : '=');
        out.push_back('=');
    }
    return out;
}

std::string AsyncBrain::extract_chat_content(std::string_view resp_json) {
    // OpenAI /chat/completions shape: {"choices":[{"message":{"content":"..."}}]}
    if (auto choices = json::find_field_raw(resp_json, "choices")) {
        std::string_view arr = *choices;
        const size_t obj = arr.find('{');
        if (obj != std::string_view::npos) {
            const std::string_view first_choice = arr.substr(obj);
            if (auto msg = json::find_field_raw(first_choice, "message")) {
                if (auto content = json::get_string(*msg, "content")) {
                    return clean_single_line(*content);
                }
            }
        }
    }
    if (auto content = json::get_string(resp_json, "content")) {
        return clean_single_line(*content);
    }
    return {};
}

bool AsyncBrain::start(const BrainConfig& cfg, std::string& status_msg) {
    stop();
    cfg_ = cfg;
    {
        std::lock_guard<std::mutex> lk(mu_);
        current_order_ = cfg_.default_order;
    }
    if (!cfg_.enabled || cfg_.base_url.empty() || cfg_.model.empty()) {
        api_active_.store(false);
        status_msg = "AsyncBrain standby (set EAGLEHOUND_BRAIN_URL/KEY/MODEL or --brain-url/--brain-model to activate external LLM Brain)";
        return true;
    }
    api_active_.store(true);
    running_.store(true);
    worker_ = std::thread(&AsyncBrain::worker_loop, this);
    status_msg = "AsyncBrain ACTIVE -> " + cfg_.model + " @ " + cfg_.base_url +
                 " (interval=" + std::to_string(cfg_.interval_ms) + "ms)";
    return true;
}

void AsyncBrain::stop() {
    if (!running_.exchange(false)) return;
    cv_.notify_all();
    if (worker_.joinable()) worker_.join();
    api_active_.store(false);
}

void AsyncBrain::set_order_callback(std::function<void(const std::string&, double)> cb) {
    std::lock_guard<std::mutex> lk(mu_);
    on_order_cb_ = std::move(cb);
}

void AsyncBrain::submit_frame(std::vector<uint8_t> jpeg_bytes, const std::string& status_note, bool urgent) {
    if (!api_active_.load() || jpeg_bytes.empty()) return;
    {
        std::lock_guard<std::mutex> lk(mu_);
        pending_jpeg_ = std::move(jpeg_bytes);
        pending_status_ = status_note;
        has_pending_frame_ = true;
        if (urgent) urgent_requested_ = true;
    }
    if (urgent) cv_.notify_one();
}

void AsyncBrain::add_user_directive(const std::string& msg) {
    if (msg.empty()) return;
    {
        std::lock_guard<std::mutex> lk(mu_);
        user_directives_.push_back(msg);
        if (user_directives_.size() > 5) user_directives_.pop_front();
        if (!api_active_.load()) {
            // In local-only mode, user chat directly updates the cerebellum's standing order!
            current_order_ = msg;
            order_version_.fetch_add(1);
        } else {
            urgent_requested_ = true;
        }
    }
    cv_.notify_one();
}

std::string AsyncBrain::current_order() const {
    std::lock_guard<std::mutex> lk(mu_);
    return current_order_;
}

bool AsyncBrain::call_chat_completions(const std::vector<uint8_t>& jpeg, const std::string& user_prompt,
                                       std::string& out_reply, std::string& err) {
    std::string endpoint = cfg_.base_url;
    while (!endpoint.empty() && endpoint.back() == '/') endpoint.pop_back();
    if (endpoint.size() < 17 || endpoint.rfind("/chat/completions") != endpoint.size() - 17) {
        endpoint += "/chat/completions";
    }

    ParsedHttpUrl u;
    if (!parse_http_url(endpoint, u)) {
        err = "invalid brain URL: " + endpoint;
        return false;
    }

    const std::string b64 = base64_encode(jpeg.data(), jpeg.size());
    const std::string sys_prompt =
        cfg_.system_manual +
        "\n\n=== 大脑输出协议（必须严格遵守，严禁发明未定义键名）===\n"
        "你是高层【大脑】，负责看高清截屏与小脑反馈，向本地 10-16Hz 【小脑】下达清晰、可直接视觉验证的执行指令。\n"
        "每次只输出 1 句精炼中文（<=75字，禁Markdown），只能使用以下合法键码：\n"
        "- m=L/R/U/DN/S（持续方向或停步）\n"
        "- j=1（按住跳键拉满高度）/ j=0（松开跳键）\n"
        "- a=J（点按跳键：对话翻页/弹窗确认/短跳）、a=A（挥刀）、a=US（上劈）、a=PG（下劈）、a=D（冲刺）、a=C（法术）、a=I（仅用于开启交互/进门/坐椅，禁用于翻页）、a=HL（回血）、a=ESC（退出菜单）、a=N（无）。\n"
        "严禁输出 JL/JH/seq 等非法键码！若小脑反馈画面静止无变化，必须换有效按键脱困。";

    std::ostringstream body;
    body << "{\"model\":" << json::quote(cfg_.model)
         << ",\"max_tokens\":" << cfg_.max_tokens
         << ",\"temperature\":" << cfg_.temperature;
    if (!cfg_.reasoning_effort.empty()) {
        body << ",\"reasoning_effort\":" << json::quote(cfg_.reasoning_effort);
    }
    if (cfg_.disable_thinking) {
        body << ",\"enable_thinking\":false";
    }
    body << ",\"messages\":["
         << "{\"role\":\"system\",\"content\":" << json::quote(sys_prompt) << "},"
         << "{\"role\":\"user\",\"content\":["
         << "{\"type\":\"text\",\"text\":" << json::quote(user_prompt) << "},"
         << "{\"type\":\"image_url\",\"image_url\":{\"url\":\"data:image/jpeg;base64," << b64 << "\"}}"
         << "]}]}";
    const std::string payload = body.str();

    HINTERNET hSession = WinHttpOpen(L"EagleHoundBrain/1.0", WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY,
                                     WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!hSession) { err = "WinHttpOpen failed"; return false; }
    WinHttpSetTimeouts(hSession, 4000, 4000, cfg_.timeout_ms, cfg_.timeout_ms);

    HINTERNET hConnect = WinHttpConnect(hSession, u.host.c_str(), u.port, 0);
    if (!hConnect) { WinHttpCloseHandle(hSession); err = "WinHttpConnect failed"; return false; }

    DWORD flags = u.secure ? WINHTTP_FLAG_SECURE : 0;
    HINTERNET hReq = WinHttpOpenRequest(hConnect, L"POST", u.path.c_str(), nullptr,
                                        WINHTTP_NO_REFERER, WINHTTP_DEFAULT_ACCEPT_TYPES, flags);
    if (!hReq) {
        WinHttpCloseHandle(hConnect);
        WinHttpCloseHandle(hSession);
        err = "WinHttpOpenRequest failed";
        return false;
    }

    std::wstring headers = L"Content-Type: application/json\r\n";
    if (!cfg_.api_key.empty()) {
        headers += L"Authorization: Bearer " + utf8_to_wide_b(cfg_.api_key) + L"\r\n";
    }

    BOOL ok = WinHttpSendRequest(hReq, headers.c_str(), (DWORD)headers.size(),
                                 (LPVOID)payload.data(), (DWORD)payload.size(), (DWORD)payload.size(), 0);
    if (ok) ok = WinHttpReceiveResponse(hReq, nullptr);

    DWORD status_code = 0;
    DWORD status_sz = sizeof(status_code);
    if (ok) WinHttpQueryHeaders(hReq, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                                WINHTTP_HEADER_NAME_BY_INDEX, &status_code, &status_sz, WINHTTP_NO_HEADER_INDEX);

    std::string resp;
    if (ok) {
        DWORD avail = 0;
        while (WinHttpQueryDataAvailable(hReq, &avail) && avail > 0) {
            std::string chunk(avail, '\0');
            DWORD read = 0;
            if (!WinHttpReadData(hReq, chunk.data(), avail, &read) || read == 0) break;
            chunk.resize(read);
            resp += chunk;
        }
    }

    WinHttpCloseHandle(hReq);
    WinHttpCloseHandle(hConnect);
    WinHttpCloseHandle(hSession);

    if (!ok || status_code < 200 || status_code >= 300) {
        err = "HTTP " + std::to_string(status_code) + " " + clean_single_line(resp, 180);
        return false;
    }

    out_reply = extract_chat_content(resp);
    if (out_reply.empty()) {
        err = "empty content in brain response";
        return false;
    }
    return true;
}

void AsyncBrain::worker_loop() {
    auto last_call = std::chrono::steady_clock::now() - std::chrono::seconds(10);
    while (running_.load()) {
        std::vector<uint8_t> jpeg;
        std::string status_note;
        std::string user_prompt;
        {
            std::unique_lock<std::mutex> lk(mu_);
            const auto next_due = last_call + std::chrono::milliseconds(std::max(500, cfg_.interval_ms));
            cv_.wait_until(lk, next_due, [&]() {
                return !running_.load() || (has_pending_frame_ && urgent_requested_);
            });
            if (!running_.load()) break;
            if (!has_pending_frame_) continue;
            jpeg = pending_jpeg_;
            status_note = pending_status_;
            has_pending_frame_ = false;
            urgent_requested_ = false;

            std::ostringstream up;
            if (!user_directives_.empty()) {
                up << "用户长期要求：";
                for (size_t i = 0; i < user_directives_.size(); ++i) {
                    if (i) up << "；";
                    up << user_directives_[i];
                }
                up << "\n";
            }
            if (!history_journal_.empty()) {
                up << "最近大脑决策轨迹：\n";
                for (const auto& h : history_journal_) up << "- " << h << "\n";
            }
            if (!status_note.empty()) up << "小脑当前状态：" << status_note << "\n";
            up << "请根据当前最新高清画面，给本地小脑下达下一阶段清晰可视觉验证的执行指令：";
            user_prompt = up.str();
        }

        const auto t0 = std::chrono::steady_clock::now();
        std::string reply, err;
        if (call_chat_completions(jpeg, user_prompt, reply, err)) {
            const double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
            last_latency_ms_.store(ms);
            std::function<void(const std::string&, double)> cb;
            {
                std::lock_guard<std::mutex> lk(mu_);
                current_order_ = reply;
                history_journal_.push_back(reply);
                if (history_journal_.size() > 6) history_journal_.pop_front();
                cb = on_order_cb_;
            }
            order_version_.fetch_add(1);
            if (cb) cb(reply, ms);
            std::printf("\n[BRAIN | %.0fms] %s\n", ms, reply.c_str());
            std::fflush(stdout);
        } else {
            std::fprintf(stderr, "\n[BRAIN WARN] %s\n", err.c_str());
            std::fflush(stderr);
        }
        last_call = std::chrono::steady_clock::now();
    }
}

}  // namespace eh
