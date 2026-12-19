#include "actuator.hpp"
#include "dxgi_capture.hpp"
#include "json_util.hpp"
#include "memory.hpp"
#include "profile.hpp"
#include "ring_buffer.hpp"
#include "ws_client.hpp"

#include <windows.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <mutex>
#include <queue>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

namespace {

std::atomic<bool> g_stop{false};

void handle_sigint(int) {
    g_stop.store(true);
}

using SteadyClock = std::chrono::steady_clock;

std::string now_hms() {
    std::time_t t = std::time(nullptr);
    std::tm tm{};
    localtime_s(&tm, &t);
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%02d:%02d:%02d", tm.tm_hour, tm.tm_min, tm.tm_sec);
    return buf;
}

std::string now_stamp() {
    std::time_t t = std::time(nullptr);
    std::tm tm{};
    localtime_s(&tm, &t);
    char buf[32];
    std::snprintf(buf, sizeof(buf), "%04d%02d%02d_%02d%02d%02d",
                  tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday,
                  tm.tm_hour, tm.tm_min, tm.tm_sec);
    return buf;
}

constexpr const char* kObserverGrammarJson =
    R"({"kind":"json_schema","schema":{"type":"object","properties":{"summary":{"type":"string"},"key_event":{"type":"string"},"changed":{"type":"boolean"}},"required":["summary","key_event","changed"],"additionalProperties":false}})";

constexpr const char* kFrameCloseText = "\n<|im_end|>\n<|im_start|>assistant\n";

struct CliArgs {
    std::string url = "ws://127.0.0.1:18093/v1/stream/session";
    std::string api_key;
    std::string profile_path = "profiles/hollow_knight";
    std::string run_dir;
    int monitor_override = -1;
    int max_side_override = 0;
    int max_new_override = 0;
    int compact_every_override = -1;
    int pair_mode_override = -1;  // -1: profile default, 0: off, 1: on
    std::string window_override;
    int synthetic_turns = 0;  // >0: run automated synthetic motion pairs for E2E verification
};

void print_usage() {
    std::cout
        << "EagleHound Native C++20 High-Frequency Streaming Client\n"
        << "Usage: eaglehound_flow [options]\n"
        << "  --url <ws://...>          Basalt stream WS endpoint (default ws://127.0.0.1:18093/v1/stream/session)\n"
        << "  --profile <dir>           Profile directory containing profile.toml + manual.md\n"
        << "  --monitor <index>         DXGI monitor index override (0 = primary)\n"
        << "  --window <title>          Target window title substring (uses DPI-aware GDI)\n"
        << "  --max-side <px>           Override max capture side (default from profile, e.g. 672)\n"
        << "  --max-new <tokens>        Override max generated tokens per turn\n"
        << "  --compact-every <N>       Override auto-compact frame interval\n"
        << "  --single-frame            Disable 2-frame wpatch2 pair mode (use legacy single frame)\n"
        << "  --synthetic <N>           Send N synthetic moving-sprite pairs and exit (for E2E testing)\n"
        << "  --run-dir <path>          Custom transcript output directory\n";
}

bool parse_args(int argc, char** argv, CliArgs& a) {
    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        auto next = [&]() -> std::string {
            return (i + 1 < argc) ? std::string(argv[++i]) : std::string();
        };
        if (arg == "--help" || arg == "-h") { print_usage(); return false; }
        else if (arg == "--url") a.url = next();
        else if (arg == "--api-key") a.api_key = next();
        else if (arg == "--profile") a.profile_path = next();
        else if (arg == "--monitor") a.monitor_override = std::atoi(next().c_str());
        else if (arg == "--window") a.window_override = next();
        else if (arg == "--max-side") a.max_side_override = std::atoi(next().c_str());
        else if (arg == "--max-new") a.max_new_override = std::atoi(next().c_str());
        else if (arg == "--compact-every") a.compact_every_override = std::atoi(next().c_str());
        else if (arg == "--single-frame") a.pair_mode_override = 0;
        else if (arg == "--pair") a.pair_mode_override = 1;
        else if (arg == "--synthetic") a.synthetic_turns = std::atoi(next().c_str());
        else if (arg == "--run-dir") a.run_dir = next();
    }
    return true;
}

std::vector<uint8_t> make_synthetic_bgra(int w, int h, int box_x, int box_y, uint8_t b, uint8_t g, uint8_t r,
                                         bool slash_arc) {
    std::vector<uint8_t> buf((size_t)w * (size_t)h * 4);
    for (int y = 0; y < h; ++y) {
        for (int x = 0; x < w; ++x) {
            size_t idx = ((size_t)y * (size_t)w + (size_t)x) * 4;
            buf[idx + 0] = 35;  // dark blue cave background
            buf[idx + 1] = 22;
            buf[idx + 2] = 16;
            buf[idx + 3] = 255;
        }
    }
    for (int y = box_y; y < std::min(h, box_y + 48); ++y) {
        for (int x = box_x; x < std::min(w, box_x + 32); ++x) {
            size_t idx = ((size_t)y * (size_t)w + (size_t)x) * 4;
            buf[idx + 0] = b;
            buf[idx + 1] = g;
            buf[idx + 2] = r;
            buf[idx + 3] = 255;
        }
    }
    if (slash_arc) {
        for (int y = box_y - 10; y < std::min(h, box_y + 56); ++y) {
            if (y < 0) continue;
            for (int x = box_x + 34; x < std::min(w, box_x + 92); ++x) {
                size_t idx = ((size_t)y * (size_t)w + (size_t)x) * 4;
                buf[idx + 0] = 255;
                buf[idx + 1] = 255;
                buf[idx + 2] = 255;
                buf[idx + 3] = 255;
            }
        }
    }
    return buf;
}

std::string build_step_json(const eh::InferenceConfig& cfg) {
    std::ostringstream ss;
    ss << "{\"type\":\"step\",\"max_new\":" << cfg.max_new
       << ",\"effort\":" << eh::json::quote(cfg.effort);
    if (cfg.temperature > 0.0f) {
        ss << ",\"temperature\":" << cfg.temperature
           << ",\"top_p\":" << cfg.top_p;
    }
    if (cfg.penalty_repeat > 1.0f && cfg.penalty_last_n > 0) {
        ss << ",\"penalty_repeat\":" << cfg.penalty_repeat
           << ",\"penalty_last_n\":" << cfg.penalty_last_n;
    }
    ss << "}";
    return ss.str();
}

}  // namespace

int main(int argc, char** argv) {
    SetConsoleOutputCP(CP_UTF8);
    SetConsoleCP(CP_UTF8);
    std::signal(SIGINT, handle_sigint);
    eh::enable_per_monitor_dpi_awareness();

    CliArgs args;
    if (!parse_args(argc, argv, args)) return 0;

    eh::Profile profile;
    std::string err;
    if (!eh::load_profile(args.profile_path, profile, err)) {
        std::cerr << "[ERROR] " << err << "\n";
        return 1;
    }
    if (args.monitor_override >= 0) profile.capture.monitor_index = args.monitor_override;
    if (!args.window_override.empty()) profile.capture.window_title = args.window_override;
    if (args.max_side_override > 0) profile.capture.max_side = args.max_side_override;
    if (args.max_new_override > 0) profile.inference.max_new = args.max_new_override;
    if (args.compact_every_override >= 0) profile.inference.compact_every = args.compact_every_override;
    if (args.pair_mode_override >= 0) profile.capture.pair_mode = (args.pair_mode_override != 0);

    // Prepare transcript directory
    const std::filesystem::path run_dir =
        args.run_dir.empty() ? (std::filesystem::path("runs") / ("native_" + now_stamp())) : std::filesystem::path(args.run_dir);
    std::filesystem::create_directories(run_dir);
    std::ofstream jsonl_out(run_dir / "transcript.jsonl", std::ios::binary);
    std::ofstream md_out(run_dir / "transcript.md", std::ios::binary);
    md_out << "# EagleHound Native Transcript (" << profile.name << " | " << now_hms() << ")\n\n";
    md_out.flush();

    eh::WicJpegEncoder jpeg_enc;
    if (!jpeg_enc.init(err)) {
        std::cerr << "[ERROR] WIC JPEG init failed: " << err << "\n";
        return 1;
    }

    eh::WsClient ws;
    std::cout << "[INIT] Profile=" << profile.name
              << " | pair_mode=" << (profile.capture.pair_mode ? "ON(wpatch2)" : "OFF")
              << " | max_side=" << profile.capture.max_side
              << " | temp=" << profile.inference.temperature
              << " | repeat_penalty=" << profile.inference.penalty_repeat << "\n";
    std::cout << "[INIT] Connecting to " << args.url << " ...\n";
    if (!ws.connect(args.url, args.api_key, err)) {
        std::cerr << "[ERROR] WS connect failed: " << err << "\n";
        return 1;
    }

    // Send start with full profile manual anchored in root_anchor (max_new=1)
    std::ostringstream start_ss;
    start_ss << "{\"type\":\"start\",\"system\":" << eh::json::quote(profile.system_manual)
             << ",\"tools\":[],\"grammar\":" << kObserverGrammarJson
             << ",\"effort\":\"off\",\"max_new\":1}";
    if (!ws.send_text(start_ss.str(), err)) {
        std::cerr << "[ERROR] send start failed: " << err << "\n";
        return 1;
    }

    // Wait for ready
    std::string ready_msg;
    bool closed = false;
    while (true) {
        if (!ws.recv_text(ready_msg, closed, err)) {
            std::cerr << "[ERROR] before ready: " << (closed ? "closed" : err) << "\n";
            return 1;
        }
        auto kind = eh::json::get_string(ready_msg, "type").value_or("");
        if (kind == "ready") {
            auto root_len = eh::json::get_int(ready_msg, "root_len").value_or(0);
            std::cout << "[READY] root_anchor=" << root_len << " tokens | transcript=" << (run_dir / "transcript.md").string() << "\n";
            break;
        }
        if (kind == "error") {
            std::cerr << "[ERROR] server rejected start: " << eh::json::get_string(ready_msg, "message").value_or(ready_msg) << "\n";
            return 1;
        }
    }

    const auto session_t0 = SteadyClock::now();
    auto elapsed_sec = [&]() {
        return std::chrono::duration<double>(SteadyClock::now() - session_t0).count();
    };

    // Shared state between capture thread, stdin interjection thread, WS reader thread, and main scheduler
    eh::FrameRingBuffer ring((size_t)profile.capture.ring_buffer_frames);
    std::atomic<uint64_t> captured_count{0};

    std::mutex state_mu;
    std::condition_variable state_cv;
    bool turn_in_flight = false;
    int aborted_finishes = 0;
    int frames_since_compact = 0;
    int turn_counter = 0;
    bool user_turn_open = true;  // true right after start or compact; false after assistant turn_finished
    std::string current_turn_text;
    std::string last_displayed_summary;
    eh::RollingMemory memory;
    std::queue<std::string> pending_user_msgs;
    bool expect_user_reply = false;
    double last_encode_ms = 0.0;
    double last_jpeg_ms = 0.0;
    size_t last_payload_bytes = 0;
    SteadyClock::time_point step_sent_at = SteadyClock::now();
    std::atomic<int> completed_turns{0};

    // Background 60Hz capture thread (only in live mode)
    std::thread capture_thread;
    if (args.synthetic_turns <= 0) {
        eh::ScreenCapturer cap;
        if (!cap.init(profile.capture.monitor_index, profile.capture.max_side, profile.capture.window_title, err)) {
            std::cerr << "[ERROR] capture init failed: " << err << "\n";
            return 1;
        }
        std::cout << "[CAPTURE] backend=" << cap.backend_name()
                  << " | src=" << cap.source_width() << "x" << cap.source_height()
                  << " -> dst=" << cap.target_width() << "x" << cap.target_height()
                  << " @ " << profile.capture.capture_fps << "Hz\n";
        std::cout << "[TIP] 在终端直接输入中文并回车可随时实时插话打断；按 Ctrl+C 安全退出。\n\n";

        capture_thread = std::thread([&]() {
            eh::ScreenCapturer local_cap;
            std::string cerr;
            if (!local_cap.init(profile.capture.monitor_index, profile.capture.max_side, profile.capture.window_title, cerr)) {
                std::cerr << "[CAPTURE ERROR] " << cerr << "\n";
                g_stop.store(true);
                return;
            }
            const int frame_period_ms = std::max(8, 1000 / profile.capture.capture_fps);
            std::vector<uint8_t> bgra;
            int w = 0, h = 0;
            while (!g_stop.load()) {
                const auto t_start = SteadyClock::now();
                int rc = local_cap.capture(frame_period_ms, bgra, w, h, cerr);
                if (rc == 1) {
                    eh::CapturedFrame f;
                    f.frame_id = ++captured_count;
                    f.t_sec = elapsed_sec();
                    f.width = w;
                    f.height = h;
                    f.grid = eh::compute_grid_bgra(bgra.data(), w, h);
                    f.bgra = bgra;
                    ring.push(std::move(f));
                    state_cv.notify_one();
                } else if (rc < 0) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(50));
                }
                const auto spent = std::chrono::duration_cast<std::chrono::milliseconds>(SteadyClock::now() - t_start).count();
                if (spent < frame_period_ms) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(frame_period_ms - spent));
                }
            }
        });
    }

    // Background console stdin interjection thread (live mode only)
    std::thread stdin_thread;
    if (args.synthetic_turns <= 0) {
        stdin_thread = std::thread([&]() {
            std::string line;
            while (!g_stop.load() && std::getline(std::cin, line)) {
                if (!line.empty() && line.back() == '\r') line.pop_back();
                if (line.empty()) continue;
                if (line == "/quit" || line == "/exit") {
                    g_stop.store(true);
                    state_cv.notify_all();
                    break;
                }
                {
                    std::lock_guard<std::mutex> lk(state_mu);
                    pending_user_msgs.push(line);
                    if (turn_in_flight) {
                        ++aborted_finishes;
                        turn_in_flight = false;
                        current_turn_text.clear();
                        std::string ierr;
                        ws.send_text("{\"type\":\"interrupt\"}", ierr);
                    }
                }
                state_cv.notify_one();
            }
        });
        stdin_thread.detach();
    }

    // Dedicated WS reader thread
    std::thread reader_thread([&]() {
        std::string msg, rerr;
        bool ws_closed = false;
        while (!g_stop.load()) {
            if (!ws.recv_text(msg, ws_closed, rerr)) {
                if (!g_stop.load()) {
                    std::cerr << "\n[WS CLOSED] " << (ws_closed ? "server closed" : rerr) << "\n";
                    g_stop.store(true);
                    state_cv.notify_all();
                }
                break;
            }
            const std::string kind = eh::json::get_string(msg, "type").value_or("");
            if (kind == "frame_ok") {
                std::lock_guard<std::mutex> lk(state_mu);
                last_encode_ms = eh::json::get_double(msg, "encode_ms").value_or(0.0);
                continue;
            }
            if (kind == "user_ok" || kind == "compact_ok") continue;
            if (kind == "text_delta") {
                std::lock_guard<std::mutex> lk(state_mu);
                if (aborted_finishes > 0 || !turn_in_flight) continue;
                current_turn_text += eh::json::get_string(msg, "text").value_or("");
                continue;
            }
            if (kind == "error") {
                std::cerr << "\n[SERVER ERROR] " << eh::json::get_string(msg, "message").value_or(msg) << "\n";
                std::lock_guard<std::mutex> lk(state_mu);
                turn_in_flight = false;
                current_turn_text.clear();
                state_cv.notify_all();
                continue;
            }
            if (kind == "turn_finished") {
                const auto finished_at = SteadyClock::now();
                std::lock_guard<std::mutex> lk(state_mu);
                if (aborted_finishes > 0) {
                    --aborted_finishes;
                    state_cv.notify_all();
                    continue;
                }
                const double e2e_ms = std::chrono::duration<double, std::milli>(finished_at - step_sent_at).count();
                const std::string raw = current_turn_text;
                current_turn_text.clear();
                turn_in_flight = false;
                user_turn_open = false;
                const int tid = turn_counter;

                std::string finish = "stop";
                double pp_ms = 0.0, dec_ms = 0.0, tok_s = 0.0;
                int64_t prompt_tokens = 0, gen_tokens = 0;
                if (auto metrics_raw = eh::json::find_field_raw(msg, "metrics")) {
                    finish = eh::json::get_string(*metrics_raw, "finish").value_or("stop");
                    pp_ms = eh::json::get_double(*metrics_raw, "pp_ms").value_or(0.0);
                    dec_ms = eh::json::get_double(*metrics_raw, "dec_ms").value_or(0.0);
                    tok_s = eh::json::get_double(*metrics_raw, "tok_s").value_or(0.0);
                    prompt_tokens = eh::json::get_int(*metrics_raw, "prompt_tokens").value_or(0);
                    gen_tokens = eh::json::get_int(*metrics_raw, "gen").value_or(0);
                }

                const eh::ParsedReply rep = eh::parse_observer_reply(raw);
                memory.record_turn(rep);

                const std::string ts = now_hms();
                const char* tag = (rep.changed == true && !rep.key_event.empty()) ? "关键"
                                : (rep.changed == true ? "变化" : (rep.changed == false ? "静止" : "回复"));

                // Record every turn to jsonl + md
                jsonl_out << "{\"ts\":" << eh::json::quote(ts)
                          << ",\"turn_id\":" << tid
                          << ",\"changed\":" << (rep.changed ? (*rep.changed ? "true" : "false") : "null")
                          << ",\"key_event\":" << eh::json::quote(rep.key_event)
                          << ",\"summary\":" << eh::json::quote(rep.summary)
                          << ",\"reason\":" << eh::json::quote(finish)
                          << ",\"e2e_ms\":" << e2e_ms
                          << ",\"enc_ms\":" << last_encode_ms
                          << ",\"pp_ms\":" << pp_ms
                          << ",\"dec_ms\":" << dec_ms
                          << ",\"gen\":" << gen_tokens
                          << ",\"tok_s\":" << tok_s
                          << ",\"prompt_tokens\":" << prompt_tokens
                          << ",\"jpeg_ms\":" << last_jpeg_ms
                          << ",\"payload_bytes\":" << last_payload_bytes
                          << "}\n";
                jsonl_out.flush();

                md_out << "- **[" << ts << " | T" << tid << " | " << tag << "]** "
                       << (!rep.key_event.empty() ? ("[" + rep.key_event + "] ") : "")
                       << rep.summary
                       << " *(e2e " << (int)e2e_ms << "ms = jpeg " << (int)last_jpeg_ms
                       << " + enc " << (int)last_encode_ms << " + pp " << (int)pp_ms
                       << " + dec " << (int)dec_ms << "ms, " << gen_tokens << "t @ " << (int)tok_s << "t/s)*\n";
                md_out.flush();

                const bool is_dup = !rep.summary.empty() && !last_displayed_summary.empty() &&
                                    eh::text_similarity(rep.summary, last_displayed_summary) >= 0.90;
                const bool show = expect_user_reply || last_displayed_summary.empty() ||
                                  (rep.changed == true && !is_dup) ||
                                  (!rep.changed.has_value() && !is_dup && !rep.summary.empty());
                if (show) {
                    expect_user_reply = false;
                    if (!rep.summary.empty()) last_displayed_summary = rep.summary;
                    std::printf("[%s | T%d | %s | e2e=%.0fms (enc=%.1f pp=%.1f dec=%.1f, %lldt@%.0ft/s, %.1fKB)] %s%s\n",
                                ts.c_str(), tid, tag, e2e_ms, last_encode_ms, pp_ms, dec_ms,
                                (long long)gen_tokens, tok_s, last_payload_bytes / 1024.0,
                                (!rep.key_event.empty() ? ("[" + rep.key_event + "] ").c_str() : ""),
                                rep.summary.c_str());
                    std::fflush(stdout);
                }

                // Auto-compact check
                if ((profile.inference.compact_every > 0 && frames_since_compact >= profile.inference.compact_every) ||
                    (profile.inference.token_watermark > 0 && prompt_tokens >= profile.inference.token_watermark)) {
                    const std::string csum = memory.render((size_t)profile.inference.compact_max_chars);
                    std::string cerr;
                    ws.send_text("{\"type\":\"compact\",\"summary\":" + eh::json::quote(csum) + "}", cerr);
                    frames_since_compact = 0;
                    user_turn_open = true;
                    std::printf("[%s | COMPACT] memory compressed (%zu bytes, prompt_tokens=%lld)\n",
                                ts.c_str(), csum.size(), (long long)prompt_tokens);
                    std::fflush(stdout);
                }

                completed_turns.fetch_add(1);
                state_cv.notify_all();
            }
        }
    });

    // Main event-driven inference scheduler loop
    const std::string step_json = build_step_json(profile.inference);
    bool has_last_sent = false;
    eh::GridSummary last_sent_grid{};
    uint64_t last_sent_frame_id = 0;
    auto last_sent_time = SteadyClock::now() - std::chrono::seconds(10);

    if (args.synthetic_turns > 0) {
        // Automated synthetic motion test (exercises real WIC JPEG + SESS_FRAME_PAIR + wpatch2 + compact + sampling!)
        const int sw = 672, sh = 378;
        for (int i = 0; i < args.synthetic_turns && !g_stop.load(); ++i) {
            const int x0 = 120 + i * 90;
            const int x1 = x0 + 55;
            auto bgra_a = make_synthetic_bgra(sw, sh, x0, 180, 255, 255, 255, false);
            auto bgra_b = make_synthetic_bgra(sw, sh, x1, 180, 255, 255, 255, (i % 2 == 1));
            std::vector<uint8_t> jpg_a, jpg_b;
            const auto tj0 = SteadyClock::now();
            if (!jpeg_enc.encode_bgra(bgra_a.data(), sw, sh, profile.capture.jpeg_quality, jpg_a, err) ||
                !jpeg_enc.encode_bgra(bgra_b.data(), sw, sh, profile.capture.jpeg_quality, jpg_b, err)) {
                std::cerr << "[ERROR] synthetic jpeg encode failed: " << err << "\n";
                break;
            }
            const double jms = std::chrono::duration<double, std::milli>(SteadyClock::now() - tj0).count();

            std::vector<uint8_t> bin;
            const uint32_t len_a = (uint32_t)jpg_a.size();
            bin.resize(4 + jpg_a.size() + jpg_b.size());
            std::memcpy(bin.data(), &len_a, 4);
            std::memcpy(bin.data() + 4, jpg_a.data(), jpg_a.size());
            std::memcpy(bin.data() + 4 + jpg_a.size(), jpg_b.data(), jpg_b.size());

            bool open_user = false;
            {
                std::unique_lock<std::mutex> lk(state_mu);
                state_cv.wait(lk, [&]() { return g_stop.load() || (!turn_in_flight && aborted_finishes == 0); });
                if (g_stop.load()) break;
                turn_in_flight = true;
                open_user = !user_turn_open;
                user_turn_open = false;
                ++turn_counter;
                ++frames_since_compact;
                current_turn_text.clear();
                last_jpeg_ms = jms;
                last_payload_bytes = bin.size();
                step_sent_at = SteadyClock::now();
            }

            char tbuf[64];
            std::snprintf(tbuf, sizeof(tbuf), "%s<%.1f seconds>", open_user ? "\n<|im_start|>user\n" : "", 0.2 * (i + 1));
            std::ostringstream fmeta;
            fmeta << "{\"type\":\"frame_pair\",\"fmt\":\"jpeg\",\"w\":" << sw << ",\"h\":" << sh
                  << ",\"pre_text\":" << eh::json::quote(tbuf)
                  << ",\"text\":" << eh::json::quote(kFrameCloseText) << "}";
            if (!ws.send_text(fmeta.str(), err) || !ws.send_binary(bin.data(), bin.size(), err) ||
                !ws.send_text(step_json, err)) {
                std::cerr << "[ERROR] send failed: " << err << "\n";
                break;
            }
        }
        // Wait for final turn to finish
        std::unique_lock<std::mutex> lk(state_mu);
        state_cv.wait_for(lk, std::chrono::seconds(15), [&]() { return g_stop.load() || !turn_in_flight; });
        g_stop.store(true);
    } else {
        // Live event-driven loop: sends next pair the instant previous turn finishes!
        while (!g_stop.load()) {
            std::string user_msg;
            {
                std::unique_lock<std::mutex> lk(state_mu);
                state_cv.wait_for(lk, std::chrono::milliseconds(15), [&]() {
                    return g_stop.load() || (!turn_in_flight && (!pending_user_msgs.empty() || !ring.empty()));
                });
                if (g_stop.load()) break;
                if (turn_in_flight) continue;
                if (!pending_user_msgs.empty()) {
                    user_msg = std::move(pending_user_msgs.front());
                    pending_user_msgs.pop();
                    memory.add_user_directive(user_msg);
                    turn_in_flight = true;
                    expect_user_reply = true;
                    ++turn_counter;
                    current_turn_text.clear();
                    step_sent_at = SteadyClock::now();
                }
            }

            if (!user_msg.empty()) {
                std::printf("[%s | USER] %s\n", now_hms().c_str(), user_msg.c_str());
                std::fflush(stdout);
                if (!ws.send_text("{\"type\":\"user\",\"text\":" + eh::json::quote(user_msg) + "}", err) ||
                    !ws.send_text(step_json, err)) {
                    std::cerr << "[ERROR] send user failed: " << err << "\n";
                    break;
                }
                continue;
            }

            eh::CapturedFrame fa, fb;
            if (!ring.pick_pair(profile.capture.pair_min_delta_ms / 1000.0,
                                profile.capture.pair_max_delta_ms / 1000.0, fa, fb)) {
                continue;
            }
            if (has_last_sent && fb.frame_id == last_sent_frame_id) {
                std::this_thread::sleep_for(std::chrono::milliseconds(5));
                continue;
            }

            // Grid-block motion gate (immune to tiny particle flicker, instant on real motion)
            const auto now_tp = SteadyClock::now();
            if (has_last_sent && profile.capture.min_changed_blocks > 0) {
                const auto m = eh::compare_grids(last_sent_grid, fb.grid, profile.capture.block_diff_threshold);
                const auto idle_ms = std::chrono::duration_cast<std::chrono::milliseconds>(now_tp - last_sent_time).count();
                if (m.changed_blocks < profile.capture.min_changed_blocks &&
                    (profile.capture.idle_heartbeat_ms <= 0 || idle_ms < profile.capture.idle_heartbeat_ms)) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(10));
                    continue;
                }
            }

            const auto tj0 = SteadyClock::now();
            std::vector<uint8_t> jpg_a, jpg_b;
            if (profile.capture.pair_mode) {
                if (!jpeg_enc.encode_bgra(fa.bgra.data(), fa.width, fa.height, profile.capture.jpeg_quality, jpg_a, err) ||
                    !jpeg_enc.encode_bgra(fb.bgra.data(), fb.width, fb.height, profile.capture.jpeg_quality, jpg_b, err)) {
                    std::cerr << "[ERROR] jpeg encode failed: " << err << "\n";
                    continue;
                }
            } else {
                if (!jpeg_enc.encode_bgra(fb.bgra.data(), fb.width, fb.height, profile.capture.jpeg_quality, jpg_b, err)) {
                    std::cerr << "[ERROR] jpeg encode failed: " << err << "\n";
                    continue;
                }
            }
            const double jms = std::chrono::duration<double, std::milli>(SteadyClock::now() - tj0).count();

            std::vector<uint8_t> bin;
            if (profile.capture.pair_mode) {
                const uint32_t len_a = (uint32_t)jpg_a.size();
                bin.resize(4 + jpg_a.size() + jpg_b.size());
                std::memcpy(bin.data(), &len_a, 4);
                std::memcpy(bin.data() + 4, jpg_a.data(), jpg_a.size());
                std::memcpy(bin.data() + 4 + jpg_a.size(), jpg_b.data(), jpg_b.size());
            } else {
                bin = std::move(jpg_b);
            }

            bool open_user = false;
            {
                std::lock_guard<std::mutex> lk(state_mu);
                if (turn_in_flight || !pending_user_msgs.empty()) continue;
                turn_in_flight = true;
                open_user = !user_turn_open;
                user_turn_open = false;
                ++turn_counter;
                ++frames_since_compact;
                current_turn_text.clear();
                last_jpeg_ms = jms;
                last_payload_bytes = bin.size();
                step_sent_at = SteadyClock::now();
            }

            last_sent_grid = fb.grid;
            last_sent_frame_id = fb.frame_id;
            last_sent_time = now_tp;
            has_last_sent = true;

            std::ostringstream fmeta;
            if (profile.capture.pair_mode) {
                char tbuf[64];
                std::snprintf(tbuf, sizeof(tbuf), "%s<%.1f seconds>", open_user ? "\n<|im_start|>user\n" : "", fb.t_sec);
                fmeta << "{\"type\":\"frame_pair\",\"fmt\":\"jpeg\",\"w\":" << fb.width << ",\"h\":" << fb.height
                      << ",\"pre_text\":" << eh::json::quote(tbuf)
                      << ",\"text\":" << eh::json::quote(kFrameCloseText) << "}";
            } else {
                fmeta << "{\"type\":\"frame\",\"fmt\":\"jpeg\",\"w\":" << fb.width << ",\"h\":" << fb.height
                      << ",\"bytes\":" << bin.size()
                      << ",\"text\":" << eh::json::quote(kFrameCloseText) << "}";
            }
            if (!ws.send_text(fmeta.str(), err) || !ws.send_binary(bin.data(), bin.size(), err) ||
                !ws.send_text(step_json, err)) {
                std::cerr << "[ERROR] WS send failed: " << err << "\n";
                break;
            }
        }
    }

    std::string eerr;
    ws.send_text("{\"type\":\"end\"}", eerr);
    ws.close();
    if (capture_thread.joinable()) capture_thread.join();
    if (reader_thread.joinable()) reader_thread.join();
    std::cout << "[DONE] Completed " << completed_turns.load() << " turns. Log: " << (run_dir / "transcript.md").string() << "\n";
    return 0;
}
