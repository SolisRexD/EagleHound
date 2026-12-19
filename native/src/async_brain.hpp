#pragma once

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace eh {

struct BrainConfig {
    bool enabled = false;
    std::string base_url;         // e.g. https://api.openai.com/v1 or lab internal vLLM/API URL
    std::string api_key;          // Bearer token (also reads EAGLEHOUND_BRAIN_KEY)
    std::string model;            // e.g. gpt-4o / claude-sonnet-4-5 / qwen-vl-max (also reads EAGLEHOUND_BRAIN_MODEL)
    std::string system_manual;    // full domain encyclopedia loaded from brain_manual_file
    std::string default_order;    // fallback tactical order before first API reply (or when offline)
    int interval_ms = 1500;       // periodic background brain tick interval
    int max_tokens = 320;         // leave headroom for reasoning_content on thinking models
    int timeout_ms = 12000;       // HTTP request timeout
    float temperature = 0.2f;
    std::string reasoning_effort; // optional: "none" / "minimal" / "low"
    bool disable_thinking = false; // sends "enable_thinking": false for Qwen/compatible fast APIs
};

// Non-blocking asynchronous "Big Brain" (System-2) running on its own thread.
// Calls any OpenAI-compatible multimodal /chat/completions API at 0.3-1 Hz (or immediately on STUCK/USER events)
// without EVER blocking the 15-20 Hz local Qwen4-35B Cerebellum loop.
class AsyncBrain {
public:
    AsyncBrain() = default;
    ~AsyncBrain();
    AsyncBrain(const AsyncBrain&) = delete;
    AsyncBrain& operator=(const AsyncBrain&) = delete;

    // Starts the background brain thread if configured with base_url + model; otherwise stays in local-default mode.
    bool start(const BrainConfig& cfg, std::string& status_msg);
    void stop();

    bool is_api_active() const { return api_active_.load(); }
    void set_order_callback(std::function<void(const std::string&, double)> cb);
    void submit_frame(std::vector<uint8_t> jpeg_bytes, const std::string& status_note, bool urgent = false);
    void add_user_directive(const std::string& msg);

    // Lock-light getters for the 15-20 Hz Cerebellum hot loop
    std::string current_order() const;
    uint64_t order_version() const { return order_version_.load(); }
    double last_latency_ms() const { return last_latency_ms_.load(); }

    // Exposed for unit testing
    static std::string base64_encode(const uint8_t* data, size_t len);
    static std::string extract_chat_content(std::string_view resp_json);

private:
    void worker_loop();
    bool call_chat_completions(const std::vector<uint8_t>& jpeg, const std::string& user_prompt,
                               std::string& out_reply, std::string& err);

    BrainConfig cfg_;
    std::atomic<bool> running_{false};
    std::atomic<bool> api_active_{false};
    std::atomic<uint64_t> order_version_{0};
    std::atomic<double> last_latency_ms_{0.0};
    std::thread worker_;

    mutable std::mutex mu_;
    std::condition_variable cv_;
    std::vector<uint8_t> pending_jpeg_;
    std::string pending_status_;
    bool has_pending_frame_ = false;
    bool urgent_requested_ = false;

    std::string current_order_;
    std::deque<std::string> user_directives_;
    std::deque<std::string> history_journal_;
    std::function<void(const std::string&, double)> on_order_cb_;
};

}  // namespace eh
