#include "dxgi_capture.hpp"
#include "input_controller.hpp"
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

constexpr const char* kControlGrammarJson =
    R"({"kind":"json_schema","schema":{"type":"object","properties":{"goal":{"type":"string"},"step":{"type":"string"},"hold":{"type":"array","items":{"type":"string"}},"tap":{"type":"array","items":{"type":"string"}},"ms":{"type":"integer"},"view":{"type":"string","enum":["fast","normal","detail","detail_once"]}},"required":["goal","step","hold","tap","ms","view"],"additionalProperties":false}})";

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
    int pair_mode_override = -1;
    int prefetch_override = -1;
    bool live_input = false;  // default false = dry-run shadow mode for safety!
    bool no_gamepad = false;
    std::string focus_guard_override;
    std::string window_override;
    int synthetic_turns = 0;
};

void print_usage() {
    std::cout
        << "EagleHound Native C++20 High-Frequency Streaming & Control Client\n"
        << "Usage: eaglehound_flow [options]\n"
        << "  --url <ws://...>          Basalt stream WS endpoint (default ws://127.0.0.1:18093/v1/stream/session)\n"
        << "  --profile <dir>           Profile dir (profiles/hollow_knight, hollow_knight_play, desktop_control...)\n"
        << "  --monitor <index>         DXGI monitor index override (0 = primary)\n"
        << "  --window <title>          Target window title substring (uses DPI-aware GDI)\n"
        << "  --max-side <px>           Override normal tier max side\n"
        << "  --max-new <tokens>        Override max generated tokens per turn\n"
        << "  --compact-every <N>       Override auto-compact frame interval\n"
        << "  --single-frame            Disable 2-frame wpatch2 pair mode\n"
        << "  --no-prefetch             Disable 1-step eager frame_pair prefetch overlap\n"
        << "  --live-input              ENABLE REAL OS KEYBOARD/MOUSE/GAMEPAD INJECTION (default: dry-run shadow)\n"
        << "  --focus-guard <title>     Only inject input when foreground window title matches substring\n"
        << "  --no-gamepad              Disable ViGEmBus virtual Xbox 360 gamepad attachment\n"
        << "  --synthetic <N>           Send N synthetic multi-tier motion pairs and exit (for E2E testing)\n"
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
        else if (arg == "--no-prefetch") a.prefetch_override = 0;
        else if (arg == "--prefetch") a.prefetch_override = 1;
        else if (arg == "--live-input") a.live_input = true;
        else if (arg == "--no-gamepad") a.no_gamepad = true;
        else if (arg == "--focus-guard") a.focus_guard_override = next();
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
            buf[idx + 0] = 35;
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
        for (int y = std::max(0, box_y - 10); y < std::min(h, box_y + 56); ++y) {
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
    if (cfg.penalty_present != 0.0f && cfg.penalty_last_n > 0) {
        ss << ",\"penalty_present\":" << cfg.penalty_present;
    }
    ss << "}";
    return ss.str();
}

const char* tier_name(eh::ViewTier t) {
    switch (t) {
        case eh::ViewTier::Fast: return "fast";
        case eh::ViewTier::Detail: return "detail";
        default: return "normal";
    }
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
    if (args.prefetch_override >= 0) profile.capture.prefetch = (args.prefetch_override != 0);
    if (!args.focus_guard_override.empty()) profile.focus_guard = args.focus_guard_override;

    const bool is_control_mode = (profile.mode == "control");
    const std::string grammar_json = !profile.grammar_json.empty()
                                         ? profile.grammar_json
                                         : (is_control_mode ? kControlGrammarJson : kObserverGrammarJson);

    const std::filesystem::path run_dir =
        args.run_dir.empty() ? (std::filesystem::path("runs") / ("native_" + now_stamp())) : std::filesystem::path(args.run_dir);
    std::filesystem::create_directories(run_dir);
    std::ofstream jsonl_out(run_dir / "transcript.jsonl", std::ios::binary);
    std::ofstream md_out(run_dir / "transcript.md", std::ios::binary);
    md_out << "# EagleHound Native Transcript (" << profile.name << " | mode=" << profile.mode << " | " << now_hms() << ")\n\n";
    md_out.flush();

    eh::WicJpegEncoder jpeg_enc;
    if (!jpeg_enc.init(err)) {
        std::cerr << "[ERROR] WIC JPEG init failed: " << err << "\n";
        return 1;
    }

    eh::InputController input_ctrl;
    if (is_control_mode) {
        eh::InputSafetyConfig scfg;
        scfg.dry_run = !args.live_input;
        scfg.enable_gamepad = !args.no_gamepad;
        scfg.focus_guard = profile.focus_guard;
        std::string istatus;
        input_ctrl.init(scfg, profile.keymap, {0, 0, 1920, 1080}, istatus);
        std::cout << "[INPUT] " << istatus << " | F12=Emergency Kill Switch\n";
    }

    eh::WsClient ws;
    std::cout << "[INIT] Profile=" << profile.name
              << " | mode=" << profile.mode
              << " | pair=" << (profile.capture.pair_mode ? "ON(wpatch2)" : "OFF")
              << " | prefetch=" << (profile.capture.prefetch ? "ON" : "OFF")
              << " | tiers=" << profile.capture.fast_max_side << "/" << profile.capture.max_side << "/" << profile.capture.detail_max_side
              << " | temp=" << profile.inference.temperature
              << " | rep=" << profile.inference.penalty_repeat << "\n";
    std::cout << "[INIT] Connecting to " << args.url << " ...\n";
    if (!ws.connect(args.url, args.api_key, err)) {
        std::cerr << "[ERROR] WS connect failed: " << err << "\n";
        return 1;
    }

    std::ostringstream start_ss;
    start_ss << "{\"type\":\"start\",\"system\":" << eh::json::quote(profile.system_manual)
             << ",\"tools\":[],\"grammar\":" << grammar_json
             << ",\"effort\":\"off\",\"max_new\":1}";
    if (!ws.send_text(start_ss.str(), err)) {
        std::cerr << "[ERROR] send start failed: " << err << "\n";
        return 1;
    }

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

    eh::FrameRingBuffer ring((size_t)profile.capture.ring_buffer_frames);
    std::atomic<uint64_t> captured_count{0};
    std::atomic<int> desired_tier{(int)eh::ViewTier::Normal};
    std::atomic<int> revert_after_detail{-1};  // >=0: revert to this tier after 1 detail frame

    std::mutex state_mu;
    std::condition_variable state_cv;
    bool turn_in_flight = false;
    bool prefetched_in_pipe = false;     // true when next frame_pair was already sent during current decode!
    bool prefetch_requested = false;     // set on first text_delta to wake scheduler for 1-step prefetch
    int aborted_finishes = 0;
    int frames_since_compact = 0;
    int turn_counter = 0;
    bool user_turn_open = true;
    std::string current_turn_text;
    std::string last_displayed_summary;
    eh::RollingMemory memory;
    std::queue<std::string> pending_user_msgs;
    bool expect_user_reply = false;
    double last_encode_ms = 0.0;
    double last_jpeg_ms = 0.0;
    size_t last_payload_bytes = 0;
    int last_vis_tokens = 0;
    SteadyClock::time_point step_sent_at = SteadyClock::now();
    SteadyClock::time_point last_turn_finished_at = SteadyClock::now();
    std::atomic<int> completed_turns{0};

    // Background 60Hz capture thread (live mode only)
    std::thread capture_thread;
    if (args.synthetic_turns <= 0) {
        eh::ScreenCapturer probe_cap;
        if (!probe_cap.init(profile.capture.monitor_index, profile.capture.fast_max_side,
                            profile.capture.max_side, profile.capture.detail_max_side,
                            profile.capture.window_title, err)) {
            std::cerr << "[ERROR] capture init failed: " << err << "\n";
            return 1;
        }
        if (is_control_mode) input_ctrl.update_bounds(probe_cap.capture_bounds());
        std::cout << "[CAPTURE] backend=" << probe_cap.backend_name()
                  << " | src=" << probe_cap.source_width() << "x" << probe_cap.source_height()
                  << " -> fast=" << probe_cap.target_width(eh::ViewTier::Fast) << "x" << probe_cap.target_height(eh::ViewTier::Fast)
                  << " normal=" << probe_cap.target_width(eh::ViewTier::Normal) << "x" << probe_cap.target_height(eh::ViewTier::Normal)
                  << " detail=" << probe_cap.target_width(eh::ViewTier::Detail) << "x" << probe_cap.target_height(eh::ViewTier::Detail)
                  << " @ " << profile.capture.capture_fps << "Hz\n";
        std::cout << "[TIP] 终端输入中文回车可随时实时插话打断；F12 急停输入；Ctrl+C 安全退出。\n\n";

        capture_thread = std::thread([&]() {
            eh::ScreenCapturer local_cap;
            std::string cerr;
            if (!local_cap.init(profile.capture.monitor_index, profile.capture.fast_max_side,
                                profile.capture.max_side, profile.capture.detail_max_side,
                                profile.capture.window_title, cerr)) {
                std::cerr << "[CAPTURE ERROR] " << cerr << "\n";
                g_stop.store(true);
                return;
            }
            const int frame_period_ms = std::max(8, 1000 / profile.capture.capture_fps);
            std::vector<uint8_t> bgra;
            int w = 0, h = 0;
            while (!g_stop.load()) {
                local_cap.set_tier((eh::ViewTier)desired_tier.load());
                const auto t_start = SteadyClock::now();
                int rc = local_cap.capture(frame_period_ms, bgra, w, h, cerr);
                if (rc == 1) {
                    if (is_control_mode) input_ctrl.update_bounds(local_cap.capture_bounds());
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
                last_vis_tokens = (int)eh::json::get_int(msg, "vis_tokens").value_or(0);
                continue;
            }
            if (kind == "user_ok" || kind == "compact_ok") continue;
            if (kind == "text_delta") {
                bool wake_prefetch = false;
                {
                    std::lock_guard<std::mutex> lk(state_mu);
                    if (aborted_finishes > 0 || !turn_in_flight) continue;
                    const bool first_delta = current_turn_text.empty();
                    current_turn_text += eh::json::get_string(msg, "text").value_or("");
                    if (first_delta && profile.capture.prefetch && profile.capture.pair_mode &&
                        !prefetched_in_pipe && pending_user_msgs.empty() &&
                        !(profile.inference.compact_every > 0 && frames_since_compact >= profile.inference.compact_every)) {
                        prefetch_requested = true;
                        wake_prefetch = true;
                    }
                }
                if (wake_prefetch) state_cv.notify_one();
                continue;
            }
            if (kind == "error") {
                std::cerr << "\n[SERVER ERROR] " << eh::json::get_string(msg, "message").value_or(msg) << "\n";
                std::lock_guard<std::mutex> lk(state_mu);
                turn_in_flight = false;
                prefetched_in_pipe = false;
                prefetch_requested = false;
                current_turn_text.clear();
                state_cv.notify_all();
                continue;
            }
            if (kind == "turn_finished") {
                const auto finished_at = SteadyClock::now();
                eh::ActionCommand pending_action;
                bool run_action = false;
                std::lock_guard<std::mutex> lk(state_mu);
                if (aborted_finishes > 0) {
                    --aborted_finishes;
                    state_cv.notify_all();
                    continue;
                }
                const double e2e_ms = std::chrono::duration<double, std::milli>(finished_at - step_sent_at).count();
                const double wall_delta_ms = std::chrono::duration<double, std::milli>(finished_at - last_turn_finished_at).count();
                last_turn_finished_at = finished_at;
                const std::string raw = current_turn_text;
                current_turn_text.clear();
                turn_in_flight = false;
                prefetch_requested = false;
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

                // Model-driven dynamic resolution switch ("fast" | "normal" | "detail" | "detail_once")
                if (!rep.view.empty()) {
                    if (rep.view == "fast") {
                        desired_tier.store((int)eh::ViewTier::Fast);
                        revert_after_detail.store(-1);
                    } else if (rep.view == "normal") {
                        desired_tier.store((int)eh::ViewTier::Normal);
                        revert_after_detail.store(-1);
                    } else if (rep.view == "detail") {
                        desired_tier.store((int)eh::ViewTier::Detail);
                        revert_after_detail.store(-1);
                    } else if (rep.view == "detail_once") {
                        revert_after_detail.store(desired_tier.load());
                        desired_tier.store((int)eh::ViewTier::Detail);
                    }
                }

                std::string act_desc;
                if (is_control_mode) {
                    pending_action = eh::InputController::parse_action_json(raw);
                    act_desc = eh::InputController::describe_action(pending_action);
                    run_action = true;
                }

                const std::string ts = now_hms();
                const char* tag = is_control_mode
                                      ? (input_ctrl.is_dry_run() ? "SHADOW" : (input_ctrl.is_armed() ? "CTRL" : "SAFE"))
                                      : ((rep.changed == true && !rep.key_event.empty()) ? "关键"
                                         : (rep.changed == true ? "变化" : (rep.changed == false ? "静止" : "回复")));

                jsonl_out << "{\"ts\":" << eh::json::quote(ts)
                          << ",\"turn_id\":" << tid
                          << ",\"changed\":" << (rep.changed ? (*rep.changed ? "true" : "false") : "null")
                          << ",\"key_event\":" << eh::json::quote(rep.key_event)
                          << ",\"goal\":" << eh::json::quote(rep.goal)
                          << ",\"step\":" << eh::json::quote(rep.step)
                          << ",\"view\":" << eh::json::quote(rep.view)
                          << ",\"action\":" << eh::json::quote(act_desc)
                          << ",\"summary\":" << eh::json::quote(rep.summary)
                          << ",\"reason\":" << eh::json::quote(finish)
                          << ",\"e2e_ms\":" << e2e_ms
                          << ",\"wall_ms\":" << wall_delta_ms
                          << ",\"enc_ms\":" << last_encode_ms
                          << ",\"vis_tokens\":" << last_vis_tokens
                          << ",\"pp_ms\":" << pp_ms
                          << ",\"dec_ms\":" << dec_ms
                          << ",\"gen\":" << gen_tokens
                          << ",\"tok_s\":" << tok_s
                          << ",\"prompt_tokens\":" << prompt_tokens
                          << ",\"jpeg_ms\":" << last_jpeg_ms
                          << ",\"payload_bytes\":" << last_payload_bytes
                          << "}\n";
                jsonl_out.flush();

                md_out << "- **[" << ts << " | T" << tid << " | " << tag << "]** ";
                if (is_control_mode) {
                    md_out << "`" << act_desc << "` | " << rep.summary;
                } else {
                    md_out << (!rep.key_event.empty() ? ("[" + rep.key_event + "] ") : "") << rep.summary;
                }
                md_out << " *(wall " << (int)wall_delta_ms << "ms, enc " << (int)last_encode_ms
                       << " [" << last_vis_tokens << "vt], pp " << (int)pp_ms
                       << ", dec " << (int)dec_ms << "ms, " << gen_tokens << "t @ " << (int)tok_s << "t/s)*\n";
                md_out.flush();

                const bool is_dup = !is_control_mode && !rep.summary.empty() && !last_displayed_summary.empty() &&
                                    eh::text_similarity(rep.summary, last_displayed_summary) >= 0.90;
                const bool show = is_control_mode || expect_user_reply || last_displayed_summary.empty() ||
                                  (rep.changed == true && !is_dup) ||
                                  (!rep.changed.has_value() && !is_dup && !rep.summary.empty());
                if (show) {
                    expect_user_reply = false;
                    if (!rep.summary.empty()) last_displayed_summary = rep.summary;
                    if (is_control_mode) {
                        std::printf("[%s | T%d | %s | %s | wall=%.0fms (enc=%.1f[%dvt] pp=%.1f dec=%.1f, %lldt@%.0ft/s)] %s | %s\n",
                                    ts.c_str(), tid, tag, tier_name((eh::ViewTier)desired_tier.load()),
                                    wall_delta_ms, last_encode_ms, last_vis_tokens, pp_ms, dec_ms,
                                    (long long)gen_tokens, tok_s, act_desc.c_str(), rep.summary.c_str());
                    } else {
                        std::printf("[%s | T%d | %s | wall=%.0fms (enc=%.1f[%dvt] pp=%.1f dec=%.1f, %lldt@%.0ft/s, %.1fKB)] %s%s\n",
                                    ts.c_str(), tid, tag, wall_delta_ms, last_encode_ms, last_vis_tokens, pp_ms, dec_ms,
                                    (long long)gen_tokens, tok_s, last_payload_bytes / 1024.0,
                                    (!rep.key_event.empty() ? ("[" + rep.key_event + "] ").c_str() : ""),
                                    rep.summary.c_str());
                    }
                    std::fflush(stdout);
                }

                // Auto-compact check (only when no frame is prefetched ahead of compact)
                if (!prefetched_in_pipe &&
                    ((profile.inference.compact_every > 0 && frames_since_compact >= profile.inference.compact_every) ||
                     (profile.inference.token_watermark > 0 && prompt_tokens >= profile.inference.token_watermark))) {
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
                if (run_action) input_ctrl.apply(pending_action);
                state_cv.notify_all();
            }
        }
    });

    const std::string step_json = build_step_json(profile.inference);
    bool has_last_sent = false;
    eh::GridSummary last_sent_grid{};
    uint64_t last_sent_frame_id = 0;
    auto last_sent_time = SteadyClock::now() - std::chrono::seconds(10);

    auto pack_and_send_pair = [&](const eh::CapturedFrame& fa, const eh::CapturedFrame& fb,
                                  bool open_user, bool is_prefetch) -> bool {
        const auto tj0 = SteadyClock::now();
        std::vector<uint8_t> jpg_a, jpg_b;
        if (profile.capture.pair_mode) {
            if (!jpeg_enc.encode_bgra(fa.bgra.data(), fa.width, fa.height, profile.capture.jpeg_quality, jpg_a, err) ||
                !jpeg_enc.encode_bgra(fb.bgra.data(), fb.width, fb.height, profile.capture.jpeg_quality, jpg_b, err)) {
                return false;
            }
        } else {
            if (!jpeg_enc.encode_bgra(fb.bgra.data(), fb.width, fb.height, profile.capture.jpeg_quality, jpg_b, err)) {
                return false;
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

        {
            std::lock_guard<std::mutex> lk(state_mu);
            last_jpeg_ms = jms;
            last_payload_bytes = bin.size();
        }

        std::ostringstream fmeta;
        if (profile.capture.pair_mode) {
            char tbuf[64];
            std::snprintf(tbuf, sizeof(tbuf), "%s<%.1f seconds>", open_user ? "\n<|im_start|>user\n" : "", fb.t_sec);
            fmeta << "{\"type\":\"frame_pair\",\"fmt\":\"jpeg\",\"w\":" << fb.width << ",\"h\":" << fb.height
                  << ",\"pre_text\":" << eh::json::quote(tbuf)
                  << ",\"text\":" << eh::json::quote(kFrameCloseText)
                  << (is_prefetch ? ",\"prefetch\":true" : "") << "}";
        } else {
            fmeta << "{\"type\":\"frame\",\"fmt\":\"jpeg\",\"w\":" << fb.width << ",\"h\":" << fb.height
                  << ",\"bytes\":" << bin.size()
                  << ",\"text\":" << eh::json::quote(kFrameCloseText) << "}";
        }
        if (!ws.send_text(fmeta.str(), err) || !ws.send_binary(bin.data(), bin.size(), err)) return false;

        // If this was a one-shot detail pulse, immediately revert tier for subsequent frames.
        const int rev = revert_after_detail.exchange(-1);
        if (rev >= 0) desired_tier.store(rev);
        return true;
    };

    if (args.synthetic_turns > 0) {
        // Automated multi-tier dynamic resolution + prefetch + compact benchmark!
        const int tier_w[] = {480, 672, 896, 1024, 672, 480};
        const int tier_h[] = {288, 384, 512, 576, 384, 288};
        for (int i = 0; i < args.synthetic_turns && !g_stop.load(); ++i) {
            const int ti = i % 6;
            const int sw = tier_w[ti], sh = tier_h[ti];
            const int x0 = std::min(sw - 120, 60 + i * 50);
            const int x1 = std::min(sw - 100, x0 + 40);
            eh::CapturedFrame fa, fb;
            fa.width = fb.width = sw;
            fa.height = fb.height = sh;
            fa.t_sec = 0.15 * i;
            fb.t_sec = 0.15 * (i + 1);
            fa.bgra = make_synthetic_bgra(sw, sh, x0, sh / 2 - 24, 255, 255, 255, false);
            fb.bgra = make_synthetic_bgra(sw, sh, x1, sh / 2 - 24, 255, 255, 255, (i % 2 == 1));

            bool open_user = false;
            bool need_send_frame = true;
            {
                std::unique_lock<std::mutex> lk(state_mu);
                // If prefetch is enabled and previous turn is mid-decode (after first text_delta), overlap send!
                if (profile.capture.prefetch && turn_in_flight && !prefetched_in_pipe &&
                    !(profile.inference.compact_every > 0 && frames_since_compact >= profile.inference.compact_every)) {
                    state_cv.wait(lk, [&]() { return g_stop.load() || prefetch_requested || !turn_in_flight; });
                    if (g_stop.load()) break;
                    if (turn_in_flight && prefetch_requested) {
                        prefetch_requested = false;
                        prefetched_in_pipe = true;
                        lk.unlock();
                        if (!pack_and_send_pair(fa, fb, true, true)) break;
                        need_send_frame = false;
                        lk.lock();
                    }
                }
                state_cv.wait(lk, [&]() { return g_stop.load() || (!turn_in_flight && aborted_finishes == 0); });
                if (g_stop.load()) break;
                turn_in_flight = true;
                open_user = !user_turn_open;
                user_turn_open = false;
                if (!need_send_frame) prefetched_in_pipe = false;
                ++turn_counter;
                ++frames_since_compact;
                current_turn_text.clear();
                step_sent_at = SteadyClock::now();
            }

            if (need_send_frame) {
                if (!pack_and_send_pair(fa, fb, open_user, false)) {
                    std::cerr << "[ERROR] synthetic send pair failed: " << err << "\n";
                    break;
                }
            }
            if (!ws.send_text(step_json, err)) {
                std::cerr << "[ERROR] send step failed: " << err << "\n";
                break;
            }
        }
        std::unique_lock<std::mutex> lk(state_mu);
        state_cv.wait_for(lk, std::chrono::seconds(15), [&]() { return g_stop.load() || !turn_in_flight; });
        g_stop.store(true);
    } else {
        // Live event-driven loop with 1-step eager prefetch overlap!
        while (!g_stop.load()) {
            std::string user_msg;
            bool do_prefetch = false;
            bool start_prefetched_step = false;
            {
                std::unique_lock<std::mutex> lk(state_mu);
                state_cv.wait_for(lk, std::chrono::milliseconds(10), [&]() {
                    return g_stop.load() ||
                           (turn_in_flight && prefetch_requested && !prefetched_in_pipe) ||
                           (!turn_in_flight && (prefetched_in_pipe || !pending_user_msgs.empty() || !ring.empty()));
                });
                if (g_stop.load()) break;
                if (turn_in_flight) {
                    if (prefetch_requested && !prefetched_in_pipe && pending_user_msgs.empty()) {
                        prefetch_requested = false;
                        do_prefetch = true;
                    } else {
                        continue;
                    }
                } else if (prefetched_in_pipe) {
                    prefetched_in_pipe = false;
                    turn_in_flight = true;
                    user_turn_open = false;
                    ++turn_counter;
                    ++frames_since_compact;
                    current_turn_text.clear();
                    step_sent_at = SteadyClock::now();
                    start_prefetched_step = true;
                } else if (!pending_user_msgs.empty()) {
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

            if (start_prefetched_step) {
                if (!ws.send_text(step_json, err)) {
                    std::cerr << "[ERROR] send prefetched step failed: " << err << "\n";
                    break;
                }
                continue;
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
                std::this_thread::sleep_for(std::chrono::milliseconds(4));
                continue;
            }

            const auto now_tp = SteadyClock::now();
            if (has_last_sent && profile.capture.min_changed_blocks > 0) {
                const auto m = eh::compare_grids(last_sent_grid, fb.grid, profile.capture.block_diff_threshold);
                const auto idle_ms = std::chrono::duration_cast<std::chrono::milliseconds>(now_tp - last_sent_time).count();
                if (m.changed_blocks < profile.capture.min_changed_blocks &&
                    (profile.capture.idle_heartbeat_ms <= 0 || idle_ms < profile.capture.idle_heartbeat_ms)) {
                    if (do_prefetch) continue;  // skip prefetch if scene is completely static
                    std::this_thread::sleep_for(std::chrono::milliseconds(8));
                    continue;
                }
            }

            if (do_prefetch) {
                if (pack_and_send_pair(fa, fb, true, true)) {
                    std::lock_guard<std::mutex> lk(state_mu);
                    prefetched_in_pipe = true;
                    last_sent_grid = fb.grid;
                    last_sent_frame_id = fb.frame_id;
                    last_sent_time = now_tp;
                    has_last_sent = true;
                }
                continue;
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
                step_sent_at = SteadyClock::now();
            }

            last_sent_grid = fb.grid;
            last_sent_frame_id = fb.frame_id;
            last_sent_time = now_tp;
            has_last_sent = true;

            if (!pack_and_send_pair(fa, fb, open_user, false) || !ws.send_text(step_json, err)) {
                std::cerr << "[ERROR] WS send failed: " << err << "\n";
                break;
            }
        }
    }

    if (is_control_mode) input_ctrl.shutdown();
    std::string eerr;
    ws.send_text("{\"type\":\"end\"}", eerr);
    ws.close();
    if (capture_thread.joinable()) capture_thread.join();
    if (reader_thread.joinable()) reader_thread.join();
    std::cout << "[DONE] Completed " << completed_turns.load() << " turns. Log: " << (run_dir / "transcript.md").string() << "\n";
    return 0;
}
