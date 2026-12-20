#include "async_brain.hpp"
#include "dxgi_capture.hpp"
#include "input_controller.hpp"
#include "json_util.hpp"
#include "memory.hpp"
#include "profile.hpp"
#include "recorder.hpp"
#include "ring_buffer.hpp"
#include "window_target.hpp"
#include "ws_client.hpp"

#include <windows.h>
#include <objbase.h>
#include <winrt/base.h>

#include <atomic>
#include <charconv>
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
#include <memory>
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
constexpr const char* kToolFrameCloseText = "\n<|im_end|>\n";

struct CliArgs {
    std::string url = "ws://127.0.0.1:18093/v1/stream/session";
    std::string api_key;
    std::filesystem::path profile_path;
    std::filesystem::path run_dir;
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
    std::string brain_url_override;
    std::string brain_key_override;
    std::string brain_model_override;
    int synthetic_turns = 0;
    int calibrate_mouse_dx = 0;
    bool record = false;
    bool record_only = false;
    std::filesystem::path record_dir;
    int record_fps = 0;
};

std::string get_env_str(const char* name) {
    char* val = nullptr;
    size_t len = 0;
    if (_dupenv_s(&val, &len, name) == 0 && val) {
        std::string s(val);
        std::free(val);
        return s;
    }
    return {};
}

void print_usage() {
    std::cout
        << "EagleHound Native C++20 High-Frequency Streaming & Control Client\n"
        << "Usage: eaglehound_flow [options]\n"
        << "  --url <ws://...>          Basalt stream WS endpoint (default ws://127.0.0.1:18093/v1/stream/session)\n"
        << "  --profile <dir>           Profile dir (profiles/hollow_knight, hollow_knight_dual, hollow_knight_play, desktop_control...)\n"
        << "  --monitor <index>         DXGI monitor index override (0 = primary)\n"
        << "  --window <substring>      Unique visible window, case-insensitive (WGC client area, Win10 2004+)\n"
        << "                            Shadow only. No desktop fallback. Occlusion/spanning displays OK.\n"
        << "                            Ignores --monitor. Rejects --live-input, --calibrate-mouse and --synthetic.\n"
        << "                            Stops on minimize, hide, close, title mismatch or crop/size change.\n"
        << "  --max-side <px>           Override normal tier max side\n"
        << "  --max-new <tokens>        Override max generated tokens per turn\n"
        << "  --compact-every <N>       Override auto-compact frame interval\n"
        << "  --single-frame            Disable 2-frame wpatch2 pair mode\n"
        << "  --no-prefetch             Disable 1-step eager frame_pair prefetch overlap\n"
        << "  --live-input              ENABLE REAL OS KEYBOARD/MOUSE/GAMEPAD INJECTION (default: dry-run shadow)\n"
        << "  --focus-guard <title>     Only inject input when foreground window title matches substring\n"
        << "  --brain-url <https://...> External OpenAI-compatible VLM Brain base URL (or env EAGLEHOUND_BRAIN_URL)\n"
        << "  --brain-key <key>         External Brain API key (or env EAGLEHOUND_BRAIN_KEY)\n"
        << "  --brain-model <name>      External Brain model name (or env EAGLEHOUND_BRAIN_MODEL)\n"
        << "  --no-gamepad              Disable ViGEmBus virtual Xbox 360 gamepad attachment\n"
        << "  --calibrate-mouse <dx>    Wait 3s then send smooth relative mouse sweep of <dx> counts to calibrate FPS/MC sensitivity\n"
        << "  --synthetic <N>           Send N synthetic motion pairs and exit (for E2E testing)\n"
        << "  --record-only             Human demo, no inference. Requires explicit --window.\n"
        << "  --record                  Shadow DAgger: --window + control profile, no OS injection.\n"
        << "                            F9 start/split, F10 mark, F12 or focus loss ends. Avoid private content.\n"
        << "                            Fixed --max-side (native aligned for demos; profile normal for DAgger).\n"
        << "  --record-dir <path>       FlowEpisode output root (default runs/episodes)\n"
        << "  --record-fps <10..60>     Recording sample rate in Hz (default 24)\n"
        << "  --run-dir <path>          Custom transcript output directory\n";
}

bool parse_args(int argc, wchar_t** argv, CliArgs& a) {
    for (int i = 1; i < argc; ++i) {
        const auto arg = winrt::to_string(argv[i]);
        auto next_wide = [&]() -> const wchar_t* {
            if (i + 1 >= argc || std::wstring_view(argv[i + 1]).starts_with(L"--")) return L"";
            return argv[++i];
        };
        auto next = [&]() { return winrt::to_string(next_wide()); };
        if (arg == "--help" || arg == "-h") { print_usage(); std::exit(0); }
        else if (arg == "--url") a.url = next();
        else if (arg == "--api-key") a.api_key = next();
        else if (arg == "--profile") {
            a.profile_path = next_wide();
            if (a.profile_path.empty()) {
                std::cerr << "[ERROR] --profile requires a profile directory\n";
                return false;
            }
        }
        else if (arg == "--monitor") a.monitor_override = std::atoi(next().c_str());
        else if (arg == "--window" || arg.starts_with("--window=")) {
            const auto title = arg == "--window" ? next() : arg.substr(9);
            if (!a.window_override.empty() || !eh::window::valid_title(title)) {
                std::cerr << "[ERROR] specify --window once with a non-empty title substring\n";
                return false;
            }
            a.window_override = title;
        }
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
        else if (arg == "--brain-url") a.brain_url_override = next();
        else if (arg == "--brain-key") a.brain_key_override = next();
        else if (arg == "--brain-model") a.brain_model_override = next();
        else if (arg == "--synthetic") a.synthetic_turns = std::atoi(next().c_str());
        else if (arg == "--calibrate-mouse") a.calibrate_mouse_dx = std::atoi(next().c_str());
        else if (arg == "--run-dir") a.run_dir = next_wide();
        else if (arg == "--record") a.record = true;
        else if (arg == "--record-only") a.record_only = true;
        else if (arg == "--record-dir") {
            a.record_dir = next_wide();
            if (a.record_dir.empty()) {
                std::cerr << "[ERROR] --record-dir requires a path\n";
                return false;
            }
        }
        else if (arg == "--record-fps") {
            const auto value = next();
            const auto end = value.data() + value.size();
            const auto result = std::from_chars(value.data(), end, a.record_fps);
            if (result.ec != std::errc{} || result.ptr != end || a.record_fps < 10 || a.record_fps > 60) {
                std::cerr << "[ERROR] --record-fps requires an integer in 10..60\n";
                return false;
            }
        }
        else {
            std::cerr << "[ERROR] unrecognized argument; see --help\n";
            return false;
        }
    }
    if (a.record && a.record_only) {
        std::cerr << "[ERROR] choose --record or --record-only, not both\n";
        return false;
    }
    if (a.record || a.record_only) {
        if (a.window_override.empty() || a.live_input || a.calibrate_mouse_dx || a.synthetic_turns) {
            std::cerr << "[ERROR] recording requires explicit --window; no live input, calibration or synthetic mode\n";
            return false;
        }
    } else if (a.record_fps || !a.record_dir.empty()) {
        std::cerr << "[ERROR] recording options require --record or --record-only\n";
        return false;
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

std::string build_step_json(const eh::InferenceConfig& cfg,
                            const std::string& effort_override = "",
                            int max_new_override = 0) {
    const std::string eff = effort_override.empty() ? cfg.effort : effort_override;
    const int mn = max_new_override > 0 ? max_new_override : cfg.max_new;
    std::ostringstream ss;
    ss << "{\"type\":\"step\",\"max_new\":" << mn
       << ",\"effort\":" << eh::json::quote(eff);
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

std::string trim_single_line(std::string_view s, size_t max_chars) {
    std::string out;
    out.reserve(s.size());
    for (char c : s) {
        if (c == '\r' || c == '\n' || c == '\t') {
            if (!out.empty() && out.back() != ' ') out.push_back(' ');
        } else {
            out.push_back(c);
        }
    }
    return eh::utf8_truncate_chars(out, max_chars);
}

const char* tier_name(eh::ViewTier t) {
    switch (t) {
        case eh::ViewTier::Fast: return "fast";
        case eh::ViewTier::Detail: return "detail";
        default: return "normal";
    }
}

}  // namespace

int wmain(int argc, wchar_t** argv) {
    SetConsoleOutputCP(CP_UTF8);
    SetConsoleCP(CP_UTF8);
    std::signal(SIGINT, handle_sigint);
    eh::enable_per_monitor_dpi_awareness();

    CliArgs args;
    if (!parse_args(argc, argv, args)) return 1;

    eh::Profile profile;
    std::string err;
    if (args.calibrate_mouse_dx == 0 || !args.profile_path.empty()) {
        if (args.profile_path.empty()) args.profile_path = "profiles/hollow_knight";
        if (!eh::load_profile(args.profile_path, profile, err)) {
            std::cerr << "[ERROR] " << err << "\n";
            return 1;
        }
    }
    if (!args.window_override.empty()) profile.capture.window_title = args.window_override;
    const bool window_mode = !profile.capture.window_title.empty();
    if (const char* reason = eh::window::mode_error(profile.capture.window_title, args.live_input,
                                                     args.calibrate_mouse_dx, args.synthetic_turns)) {
        std::cerr << "[ERROR] " << reason << "\n";
        return 1;
    }

    if (args.calibrate_mouse_dx != 0) {
        eh::InputController calib_ctrl;
        eh::InputSafetyConfig scfg;
        scfg.dry_run = false;
        scfg.enable_gamepad = false;
        std::string istatus;
        calib_ctrl.init(scfg, {}, {0, 0, 1920, 1080}, istatus);
        std::cout << "[CALIB] Smooth 500Hz relative mouse sweep: dx=" << args.calibrate_mouse_dx
                  << " counts over 120ms.\n"
                  << "[CALIB] Click into your 3D game window (Minecraft / CS2 -insecure offline) now...\n";
        for (int sec = 3; sec >= 1 && !g_stop.load(); --sec) {
            std::cout << "[CALIB] Firing in " << sec << "...\n" << std::flush;
            std::this_thread::sleep_for(std::chrono::seconds(1));
        }
        if (!g_stop.load()) {
            calib_ctrl.calibrate_sweep(args.calibrate_mouse_dx, 0, 120);
            std::cout << "[CALIB] Sweep sent (dx=" << args.calibrate_mouse_dx << ").\n"
                      << "[CALIB] Formula: if crosshair moved fraction f of screen width (e.g. f=0.5 for half-screen),\n"
                      << "[CALIB] set [mouse] counts_per_screen_x = " << args.calibrate_mouse_dx
                      << " / f in profile.toml (and counts_per_screen_y = counts_per_screen_x * 9 / 16).\n";
        }
        calib_ctrl.shutdown();
        return 0;
    }

    if (args.monitor_override >= 0) profile.capture.monitor_index = args.monitor_override;
    if (args.max_side_override > 0) profile.capture.max_side = args.max_side_override;
    std::unique_ptr<eh::record::Recorder> recorder;
    if (args.record || args.record_only) {
        if (args.record && profile.mode != "control") {
            std::cerr << "[ERROR] --record needs a control profile, e.g. --profile profiles/minecraft_nav\n";
            return 1;
        }
        eh::record::Options options;
        if (!args.record_dir.empty()) options.root = args.record_dir;
        if (args.record_fps) options.fps = args.record_fps;
        options.max_side = args.record ? profile.capture.max_side : args.max_side_override;
        options.dagger = args.record;
        options.window = args.window_override;
        options.profile = profile.name;
        options.mouse = profile.mouse;
        recorder = std::make_unique<eh::record::Recorder>(std::move(options));
        if (args.record_only) {
            try {
                recorder->run(g_stop);
                return 0;
            } catch (const std::exception& error) {
                std::cerr << "[REC ERROR] " << error.what() << "\n";
                return 1;
            }
        }
    }
    if (args.max_new_override > 0) profile.inference.max_new = args.max_new_override;
    if (args.compact_every_override >= 0) profile.inference.compact_every = args.compact_every_override;
    if (args.pair_mode_override >= 0) profile.capture.pair_mode = (args.pair_mode_override != 0);
    if (args.prefetch_override >= 0) profile.capture.prefetch = (args.prefetch_override != 0);
    if (!args.focus_guard_override.empty()) profile.focus_guard = args.focus_guard_override;
    if (!args.brain_url_override.empty()) profile.brain.base_url = args.brain_url_override;
    else if (profile.brain.base_url.empty()) profile.brain.base_url = get_env_str("EAGLEHOUND_BRAIN_URL");
    if (!args.brain_key_override.empty()) profile.brain.api_key = args.brain_key_override;
    else if (profile.brain.api_key.empty()) profile.brain.api_key = get_env_str("EAGLEHOUND_BRAIN_KEY");
    if (!args.brain_model_override.empty()) profile.brain.model = args.brain_model_override;
    else if (profile.brain.model.empty()) profile.brain.model = get_env_str("EAGLEHOUND_BRAIN_MODEL");

    const bool is_control_mode = (profile.mode == "control");
    const bool is_dual_brain = profile.brain.enabled;
    const bool use_native_tools = !profile.tools_json.empty();
    const std::string grammar_json = !profile.grammar_json.empty()
                                         ? profile.grammar_json
                                         : (is_control_mode ? kControlGrammarJson : kObserverGrammarJson);

    eh::WicJpegEncoder jpeg_enc;
    if (!jpeg_enc.init(err)) {
        std::cerr << "[ERROR] WIC JPEG init failed: " << err << "\n";
        return 1;
    }
    eh::ScreenCapturer capturer;
    if (!recorder && args.synthetic_turns <= 0 &&
        !capturer.init(profile.capture.monitor_index, profile.capture.fast_max_side,
                       profile.capture.max_side, profile.capture.detail_max_side,
                       profile.capture.window_title, err)) {
        std::cerr << "[ERROR] capture init failed: " << err << "\n";
        return 1;
    }

    const std::filesystem::path run_dir =
        args.run_dir.empty() ? (std::filesystem::path("runs") / ("native_" + now_stamp())) : args.run_dir;
    std::filesystem::create_directories(run_dir);
    std::ofstream jsonl_out(run_dir / "transcript.jsonl", std::ios::binary);
    std::ofstream md_out(run_dir / "transcript.md", std::ios::binary);
    md_out << "# EagleHound Native Transcript (" << profile.name << " | mode=" << profile.mode << " | " << now_hms() << ")\n\n";
    md_out.flush();

    eh::InputController input_ctrl;
    if (is_control_mode) {
        eh::InputSafetyConfig scfg;
        scfg.dry_run = window_mode || !args.live_input;
        scfg.enable_gamepad = !window_mode && !args.no_gamepad;
        scfg.focus_guard = profile.focus_guard;
        scfg.default_lease_ms = profile.default_lease_ms;
        std::string istatus;
        input_ctrl.init(scfg, profile.keymap, {0, 0, 1920, 1080}, istatus, profile.macros, profile.mouse);
        std::cout << "[INPUT] " << istatus
                  << " | mouse_calib=" << (int)profile.mouse.counts_per_screen_x << "x" << (int)profile.mouse.counts_per_screen_y
                  << " scan=" << (int)profile.mouse.yaw_counts_per_sec << "/" << (int)profile.mouse.pitch_counts_per_sec
                  << " smooth=" << profile.mouse.smooth_step_ms << "ms"
                  << " | F12=Emergency Kill Switch\n";
    }

    eh::AsyncBrain brain;
    if (is_dual_brain) {
        std::string bstatus;
        brain.start(profile.brain, bstatus);
        std::cout << "[BRAIN] " << bstatus << "\n";
    }

    eh::WsClient ws;
    std::cout << "[INIT] Profile=" << profile.name
              << " | mode=" << profile.mode
              << (is_dual_brain ? " | DUAL-BRAIN(Latch)" : "")
              << " | proto=" << (use_native_tools ? "qwen4_tool_call" : "json_schema")
              << " | planner=" << (profile.planner.enabled ? ("ON(" + profile.planner.plan_effort + "/every " + std::to_string(profile.planner.plan_every) + ")") : "OFF")
              << " | pair=" << (profile.capture.pair_mode ? "ON(wpatch2)" : "OFF")
              << " | prefetch=" << (profile.capture.prefetch ? "ON" : "OFF")
              << " | tiers=" << profile.capture.fast_max_side << "/" << profile.capture.max_side << "/" << profile.capture.detail_max_side
              << " | compact=" << profile.inference.compact_every
              << " | max_new=" << profile.inference.max_new << "\n";
    std::cout << "[INIT] Connecting to " << args.url << " ...\n";
    if (!ws.connect(args.url, args.api_key, err)) {
        std::cerr << "[ERROR] WS connect failed: " << err << "\n";
        return 1;
    }

    std::ostringstream start_ss;
    start_ss << "{\"type\":\"start\",\"system\":" << eh::json::quote(profile.system_manual)
             << ",\"tools\":" << (use_native_tools ? profile.tools_json : "[]");
    if (use_native_tools) {
        // Enforce Basalt native tools grammar so every turn MUST invoke `act` (0% prose/noop),
        // while leaving `think` enabled so System-2 effort="low" pulses can <think> before <tool_call>!
        start_ss << ",\"grammar\":{\"kind\":\"tools\",\"tools\":" << profile.tools_json
                 << ",\"tool_choice\":{\"type\":\"function\",\"function\":{\"name\":\"act\"}}}";
    } else {
        start_ss << ",\"grammar\":" << grammar_json;
    }
    start_ss << ",\"effort\":\"off\",\"max_new\":1}";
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
    uint64_t active_observation = 0, prefetched_observation = 0;
    std::atomic<int> desired_tier{(int)eh::ViewTier::Normal};
    std::atomic<int> revert_after_detail{-1};  // >=0: revert to this tier after 1 detail frame

    std::mutex state_mu;
    std::condition_variable state_cv;
    bool turn_in_flight = false;
    bool prefetched_in_pipe = false;     // true when next frame_pair was already sent during current decode!
    eh::PrefetchClock prefetch;
    int aborted_finishes = 0;
    int frames_since_compact = 0;
    int turn_counter = 0;
    bool user_turn_open = true;
    std::string current_turn_text;
    std::string current_turn_reasoning;
    std::string current_tool_name;
    std::string current_tool_args;
    std::string last_displayed_summary;
    eh::RollingMemory memory;
    std::queue<std::string> pending_user_msgs;
    bool expect_user_reply = false;
    double last_encode_ms = 0.0;
    double last_jpeg_ms = 0.0;
    size_t last_payload_bytes = 0;
    double sent_jpeg_ms = 0.0;
    size_t sent_payload_bytes = 0;
    int last_vis_tokens = 0;
    int64_t last_prompt_tokens = 0;
    SteadyClock::time_point step_sent_at = SteadyClock::now();
    SteadyClock::time_point last_turn_finished_at = SteadyClock::now();
    double frame_ack_ms = 0.0;
    std::atomic<int> completed_turns{0};
    std::map<std::string, int> recent_act_counts;

    auto can_prefetch_locked = [&]() {
        const bool next_is_plan = profile.planner.enabled && profile.planner.plan_every > 0 &&
                                  (turn_counter + 1) % profile.planner.plan_every == 0;
        const auto& cfg = profile.inference;
        return profile.capture.prefetch && profile.capture.pair_mode && turn_in_flight &&
               !prefetched_in_pipe && pending_user_msgs.empty() && !expect_user_reply &&
               !aborted_finishes && !next_is_plan &&
               (cfg.compact_every <= 0 || frames_since_compact < cfg.compact_every) &&
               (cfg.token_watermark <= 0 || last_prompt_tokens < std::max(1024, cfg.token_watermark - 1500));
    };
    auto request_prefetch_locked = [&]() {
        if (!can_prefetch_locked()) return;
        prefetch.deadline = SteadyClock::now();
        state_cv.notify_one();
    };
    auto wait_for_frame_slot = [&](std::unique_lock<std::mutex>& lock) {
        while (turn_in_flight && !g_stop.load()) {
            const auto now = SteadyClock::now();
            if (prefetch.take(now) && can_prefetch_locked()) return true;
            state_cv.wait_until(lock, std::min(prefetch.deadline, now + std::chrono::milliseconds(10)));
        }
        return false;
    };

    auto drain_recent_actions_locked = [&]() -> std::string {
        if (recent_act_counts.empty()) return "无";
        std::ostringstream ss;
        bool first = true;
        for (const auto& [act, cnt] : recent_act_counts) {
            if (!first) ss << ", ";
            first = false;
            ss << act << "x" << cnt;
        }
        recent_act_counts.clear();
        return ss.str();
    };

    if (is_dual_brain) {
        brain.set_order_callback([&](const std::string& order, double ms) {
            std::lock_guard<std::mutex> lk(state_mu);
            const std::string ts = now_hms();
            jsonl_out << "{\"ts\":" << eh::json::quote(ts)
                      << ",\"type\":\"brain_order\",\"brain_ms\":" << ms
                      << ",\"order\":" << eh::json::quote(order) << "}\n";
            jsonl_out.flush();
            md_out << "- **[" << ts << " | BRAIN | " << (int)ms << "ms]** " << order << "\n";
            md_out.flush();
        });
    }

    // Background 60Hz capture thread (live mode only)
    std::thread capture_thread;
    std::atomic<bool> capture_failed{false};
    if (recorder) {
        capture_thread = std::thread([&] {
            try {
                recorder->run(g_stop, [&](eh::CapturedFrame&& frame) {
                    frame.t_sec = elapsed_sec();
                    frame.grid = eh::compute_grid_bgra(frame.bgra.data(), frame.width, frame.height);
                    ring.push(std::move(frame));
                    state_cv.notify_one();
                });
            } catch (const std::exception& error) {
                std::cerr << "[REC ERROR] " << error.what() << "\n";
                capture_failed.store(true);
            }
            g_stop.store(true);
            state_cv.notify_all();
        });
    } else if (args.synthetic_turns <= 0) {
        if (is_control_mode) input_ctrl.update_bounds(capturer.capture_bounds());
        std::cout << "[CAPTURE] backend=" << capturer.backend_name()
                  << " | src=" << capturer.source_width() << "x" << capturer.source_height()
                  << " -> fast=" << capturer.target_width(eh::ViewTier::Fast) << "x" << capturer.target_height(eh::ViewTier::Fast)
                  << " normal=" << capturer.target_width(eh::ViewTier::Normal) << "x" << capturer.target_height(eh::ViewTier::Normal)
                  << " detail=" << capturer.target_width(eh::ViewTier::Detail) << "x" << capturer.target_height(eh::ViewTier::Detail)
                  << " @ " << profile.capture.capture_fps << "Hz\n";
        std::cout << "[TIP] 终端输入中文回车可随时实时插话打断；F12 急停输入；Ctrl+C 安全退出。\n\n";

        capture_thread = std::thread([&]() {
            std::string cerr;
            auto fail_capture = [&]() {
                std::cerr << "[CAPTURE ERROR] " << cerr << "\n";
                capture_failed.store(true);
                g_stop.store(true);
                state_cv.notify_all();
            };
            if (window_mode && FAILED(CoInitializeEx(nullptr, COINIT_MULTITHREADED))) {
                cerr = "window capture thread COM initialization failed";
                fail_capture();
                return;
            }
            const int frame_period_ms = std::max(8, 1000 / profile.capture.capture_fps);
            std::vector<uint8_t> bgra;
            int w = 0, h = 0;
            while (!g_stop.load()) {
                capturer.set_tier((eh::ViewTier)desired_tier.load());
                const auto t_start = SteadyClock::now();
                int rc = capturer.capture(frame_period_ms, bgra, w, h, cerr);
                if (rc == 1) {
                    if (is_control_mode) input_ctrl.update_bounds(capturer.capture_bounds());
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
                    if (window_mode) {
                        fail_capture();
                        break;
                    }
                    std::this_thread::sleep_for(std::chrono::milliseconds(50));
                }
                const auto spent = std::chrono::duration_cast<std::chrono::milliseconds>(SteadyClock::now() - t_start).count();
                if (spent < frame_period_ms) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(frame_period_ms - spent));
                }
            }
            if (window_mode) CoUninitialize();
        });
    }

    // Background console stdin interjection thread (live mode only)
    std::thread stdin_thread;
    if (!recorder && args.synthetic_turns <= 0) {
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
                    prefetch.finish();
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
                const auto now = SteadyClock::now();
                frame_ack_ms = std::chrono::duration<double, std::milli>(now - last_turn_finished_at).count();
                last_jpeg_ms = sent_jpeg_ms;
                last_payload_bytes = sent_payload_bytes;
                if (!profile.planner.enabled && profile.inference.effort == "off" && !expect_user_reply) {
                    prefetch.frame_ready(now);
                    state_cv.notify_one();
                }
                last_encode_ms = eh::json::get_double(msg, "encode_ms").value_or(0.0);
                last_vis_tokens = (int)eh::json::get_int(msg, "vis_tokens").value_or(0);
                continue;
            }
            if (kind == "user_ok" || kind == "compact_ok") continue;
            if (kind == "reasoning_delta") {
                std::lock_guard<std::mutex> lk(state_mu);
                if (aborted_finishes > 0 || !turn_in_flight) continue;
                current_turn_reasoning += eh::json::get_string(msg, "text").value_or("");
                continue;
            }
            if (kind == "tool_start") {
                std::lock_guard<std::mutex> lk(state_mu);
                request_prefetch_locked();
                continue;
            }
            if (kind == "tool_call") {
                {
                    std::lock_guard<std::mutex> lk(state_mu);
                    if (aborted_finishes > 0 || !turn_in_flight) continue;
                    const bool first_tool = current_tool_args.empty();
                    current_tool_name = eh::json::get_string(msg, "name").value_or("act");
                    if (auto araw = eh::json::find_field_raw(msg, "arguments")) {
                        std::string_view sv = *araw;
                        size_t p = 0;
                        while (p < sv.size() && std::isspace((unsigned char)sv[p])) ++p;
                        if (p < sv.size() && sv[p] == '"') {
                            std::string unq;
                            if (eh::json::parse_json_string(sv, p, unq)) current_tool_args = std::move(unq);
                        } else {
                            current_tool_args = std::string(sv);
                        }
                    }
                    if (first_tool) request_prefetch_locked();
                }
                continue;
            }
            if (kind == "text_delta") {
                {
                    std::lock_guard<std::mutex> lk(state_mu);
                    if (aborted_finishes > 0 || !turn_in_flight) continue;
                    const bool first_delta = current_turn_text.empty();
                    current_turn_text += eh::json::get_string(msg, "text").value_or("");
                    if (first_delta && !use_native_tools) request_prefetch_locked();
                }
                continue;
            }
            if (kind == "error") {
                std::cerr << "\n[SERVER ERROR] " << eh::json::get_string(msg, "message").value_or(msg) << "\n";
                std::lock_guard<std::mutex> lk(state_mu);
                turn_in_flight = false;
                prefetched_in_pipe = false;
                prefetch.finish();
                current_turn_text.clear();
                current_turn_reasoning.clear();
                current_tool_name.clear();
                current_tool_args.clear();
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
                    current_turn_text.clear();
                    current_turn_reasoning.clear();
                    current_tool_name.clear();
                    current_tool_args.clear();
                    state_cv.notify_all();
                    continue;
                }
                const double e2e_ms = std::chrono::duration<double, std::milli>(finished_at - step_sent_at).count();
                const double wall_delta_ms = std::chrono::duration<double, std::milli>(finished_at - last_turn_finished_at).count();
                last_turn_finished_at = finished_at;
                const std::string raw_text = current_turn_text;
                const std::string raw_reasoning = current_turn_reasoning;
                const std::string raw_tool = current_tool_args;
                const std::string raw = !raw_tool.empty() ? raw_tool : raw_text;
                current_turn_text.clear();
                current_turn_reasoning.clear();
                current_tool_name.clear();
                current_tool_args.clear();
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
                if (prompt_tokens > 0) last_prompt_tokens = prompt_tokens;
                prefetch.finish(pp_ms, dec_ms);

                const eh::ParsedReply rep = eh::parse_observer_reply(raw);
                memory.record_turn(rep);

                // Model-driven dynamic resolution switch ("fast"/"f" | "normal"/"n" | "detail"/"d" | "detail_once"/"d1")
                if (!rep.view.empty()) {
                    if (rep.view == "fast" || rep.view == "f") {
                        desired_tier.store((int)eh::ViewTier::Fast);
                        revert_after_detail.store(-1);
                    } else if (rep.view == "normal" || rep.view == "n") {
                        desired_tier.store((int)eh::ViewTier::Normal);
                        revert_after_detail.store(-1);
                    } else if (rep.view == "detail" || rep.view == "d") {
                        desired_tier.store((int)eh::ViewTier::Detail);
                        revert_after_detail.store(-1);
                    } else if (rep.view == "detail_once" || rep.view == "d1") {
                        revert_after_detail.store(desired_tier.load());
                        desired_tier.store((int)eh::ViewTier::Detail);
                    }
                }

                std::string act_desc;
                if (is_control_mode) {
                    if (!raw_tool.empty() || (!raw.empty() && raw.find('{') != std::string::npos)) {
                        pending_action = eh::InputController::parse_action_json(raw);
                        if (recorder) {
                            pending_action.type_text.clear();
                            for (auto& step : pending_action.seq) step.type_text.clear();
                            recorder->policy(pending_action, tid, active_observation);
                        }
                        act_desc = eh::InputController::describe_action(pending_action);
                        run_action = true;
                        if (is_dual_brain) recent_act_counts[act_desc]++;
                    } else {
                        act_desc = "noop(text)";
                    }
                }

                const std::string think_short = raw_reasoning.empty() ? "" : trim_single_line(raw_reasoning, 90);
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
                          << ",\"think\":" << eh::json::quote(think_short)
                          << ",\"reason\":" << eh::json::quote(finish)
                          << ",\"e2e_ms\":" << e2e_ms
                          << ",\"wall_ms\":" << wall_delta_ms
                          << ",\"frame_ack_ms\":" << frame_ack_ms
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
                frame_ack_ms = 0.0;

                md_out << "- **[" << ts << " | T" << tid << " | " << tag << "]** ";
                if (is_control_mode) {
                    md_out << "`" << act_desc << "` | " << rep.summary;
                    if (!think_short.empty()) md_out << " *(think: " << think_short << ")*";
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
                        if (!think_short.empty()) {
                            std::printf("[%s | T%d | THINK] %s\n", ts.c_str(), tid, think_short.c_str());
                        }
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
                    // In Dual-Brain Cerebellum mode, rewind cleanly with empty summary (~1ms); Brain's [ORDER] is injected on next frame!
                    const std::string csum = is_dual_brain ? std::string() : memory.render((size_t)profile.inference.compact_max_chars);
                    std::string cerr;
                    ws.send_text("{\"type\":\"compact\",\"summary\":" + eh::json::quote(csum) + "}", cerr);
                    frames_since_compact = 0;
                    last_prompt_tokens = 0;
                    user_turn_open = true;
                    if (!is_dual_brain) {
                        std::printf("[%s | COMPACT] memory compressed (%zu bytes, prompt_tokens=%lld)\n",
                                    ts.c_str(), csum.size(), (long long)prompt_tokens);
                        std::fflush(stdout);
                    }
                }

                completed_turns.fetch_add(1);
                if (run_action) input_ctrl.apply(pending_action);
                state_cv.notify_all();
            }
        }
    });

    const std::string step_json = build_step_json(profile.inference);
    const std::string plan_step_json = profile.planner.enabled
                                           ? build_step_json(profile.inference, profile.planner.plan_effort, profile.planner.plan_max_new)
                                           : step_json;
    const char* frame_close_text = use_native_tools ? kToolFrameCloseText : kFrameCloseText;

    bool has_last_sent = false;
    eh::GridSummary last_sent_grid{};
    uint64_t last_sent_frame_id = 0;
    auto last_sent_time = SteadyClock::now() - std::chrono::seconds(10);

    // 0ms visual Stuck Detector + Dual-Brain order sync state
    bool stuck_tracking = false;
    SteadyClock::time_point stuck_since = SteadyClock::now();
    SteadyClock::time_point last_stuck_alert = SteadyClock::now() - std::chrono::seconds(10);
    SteadyClock::time_point last_brain_feed = SteadyClock::now() - std::chrono::seconds(10);
    uint64_t last_injected_order_ver = UINT64_MAX;

    auto build_cerebellum_note = [&](bool after_compact_or_first) -> std::string {
        if (!is_dual_brain) return "";
        std::string note = "[K:" + input_ctrl.describe_held_state() + "]";
        const uint64_t ver = brain.order_version();
        if (after_compact_or_first || ver != last_injected_order_ver) {
            const std::string ord = brain.current_order();
            if (!ord.empty()) note = "[ORDER:" + ord + "] " + note;
            last_injected_order_ver = ver;
        }
        return note;
    };

    auto pack_and_send_pair = [&](const eh::CapturedFrame& fa, const eh::CapturedFrame& fb,
                                  bool open_user, bool is_prefetch,
                                  const std::string& extra_note = "",
                                  bool feed_brain_urgent = false,
                                  const std::string& brain_status = "") -> bool {
        err.clear();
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
        if (capture_failed.load()) {
            err = "capture stopped";
            return false;
        }

        // Non-blocking feed to AsyncBrain (0ms impact on Cerebellum hot path!)
        if (is_dual_brain && brain.is_api_active()) {
            const auto now_b = SteadyClock::now();
            if (feed_brain_urgent ||
                std::chrono::duration_cast<std::chrono::milliseconds>(now_b - last_brain_feed).count() >= 500) {
                last_brain_feed = now_b;
                std::string recent_acts;
                {
                    std::lock_guard<std::mutex> lk(state_mu);
                    recent_acts = drain_recent_actions_locked();
                }
                std::string st = brain_status.empty() ? ("KEYS=" + input_ctrl.describe_held_state()) : brain_status;
                st += " | 最近小脑输出: " + recent_acts;
                brain.submit_frame(jpg_b, st, feed_brain_urgent);
            }
        }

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

        std::string pre_text;
        {
            char tbuf[64];
            std::snprintf(tbuf, sizeof(tbuf), "%s<%.1f seconds>", open_user ? "\n<|im_start|>user\n" : "", fb.t_sec);
            pre_text = tbuf;
            if (!extra_note.empty()) pre_text += " " + extra_note;
        }

        std::ostringstream fmeta;
        if (profile.capture.pair_mode) {
            fmeta << "{\"type\":\"frame_pair\",\"fmt\":\"jpeg\",\"w\":" << fb.width << ",\"h\":" << fb.height
                  << ",\"pre_text\":" << eh::json::quote(pre_text)
                  << ",\"text\":" << eh::json::quote(frame_close_text)
                  << (is_prefetch ? ",\"prefetch\":true" : "") << "}";
        } else {
            fmeta << "{\"type\":\"frame\",\"fmt\":\"jpeg\",\"w\":" << fb.width << ",\"h\":" << fb.height
                  << ",\"bytes\":" << bin.size()
                  << ",\"text\":" << eh::json::quote(frame_close_text) << "}";
        }
        {
            std::lock_guard<std::mutex> lk(state_mu);
            if (is_prefetch && args.synthetic_turns <= 0 && !can_prefetch_locked()) return false;
            if (!ws.send_text(fmeta.str(), err) || !ws.send_binary(bin.data(), bin.size(), err)) return false;
            sent_jpeg_ms = jms;
            sent_payload_bytes = bin.size();
            if (is_prefetch) {
                prefetched_in_pipe = true;
                prefetched_observation = fb.frame_id;
            } else {
                active_observation = fb.frame_id;
            }
        }

        // If this was a one-shot detail pulse, immediately revert tier for subsequent frames.
        const int rev = revert_after_detail.exchange(-1);
        if (rev >= 0) desired_tier.store(rev);
        return true;
    };

    if (args.synthetic_turns > 0) {
        // Automated benchmark! In Dual-Brain mode, lock resolution to profile's max_side to measure true Cerebellum Hz!
        const int tier_w[] = {672, 896, 1024, 896, 672, 896};
        const int tier_h[] = {384, 512, 576, 512, 384, 512};
        const int dual_w = (profile.capture.max_side / 32) * 32;
        const int dual_h = ((int)std::lround(dual_w * 9.0 / 16.0) / 32) * 32;
        for (int i = 0; i < args.synthetic_turns && !g_stop.load(); ++i) {
            const int ti = i % 6;
            const int sw = is_dual_brain ? std::max(320, dual_w) : tier_w[ti];
            const int sh = is_dual_brain ? std::max(192, dual_h) : tier_h[ti];
            const int x0 = std::min(sw - 120, 60 + (i * 25) % std::max(100, sw - 180));
            const int x1 = std::min(sw - 100, x0 + 32);
            eh::CapturedFrame fa, fb;
            fa.width = fb.width = sw;
            fa.height = fb.height = sh;
            fa.t_sec = 0.06 * i;
            fb.t_sec = 0.06 * (i + 1);
            fa.bgra = make_synthetic_bgra(sw, sh, x0, sh / 2 - 24, 255, 255, 255, false);
            fb.bgra = make_synthetic_bgra(sw, sh, x1, sh / 2 - 24, 255, 255, 255, (i % 3 == 1));

            const bool is_plan_turn = !is_dual_brain && profile.planner.enabled &&
                                      ((i == 0 && profile.planner.plan_on_start) ||
                                       (profile.planner.plan_every > 0 && i > 0 && (i % profile.planner.plan_every == 0)));

            bool open_user = false;
            bool need_send_frame = true;
            std::string plan_hint;
            int fsc = 0;
            {
                std::unique_lock<std::mutex> lk(state_mu);
                if (!is_plan_turn && profile.capture.prefetch && turn_in_flight && !prefetched_in_pipe &&
                    !(profile.inference.compact_every > 0 && frames_since_compact >= profile.inference.compact_every)) {
                    const bool ready = wait_for_frame_slot(lk);
                    if (g_stop.load()) break;
                    if (ready) {
                        prefetched_in_pipe = true;
                        fsc = frames_since_compact;
                        plan_hint = is_dual_brain ? build_cerebellum_note(fsc == 0) : memory.render_plan_hint();
                        lk.unlock();
                        if (!pack_and_send_pair(fa, fb, true, true, plan_hint)) break;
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
                fsc = frames_since_compact;
                ++turn_counter;
                ++frames_since_compact;
                current_turn_text.clear();
                current_turn_reasoning.clear();
                current_tool_args.clear();
                plan_hint = is_dual_brain ? build_cerebellum_note(fsc == 0) : memory.render_plan_hint();
                step_sent_at = SteadyClock::now();
            }

            if (need_send_frame) {
                std::string note = plan_hint;
                if (is_plan_turn) {
                    if (!note.empty()) note += " ";
                    note += "[PLAN_PULSE: 请先简短<think>分析当前地形与威胁，再调用act更新未来2-5秒plan与动作队列seq]";
                }
                if (!pack_and_send_pair(fa, fb, open_user, false, note)) {
                    std::cerr << "[ERROR] synthetic send pair failed: " << err << "\n";
                    break;
                }
            }
            if (!ws.send_text(is_plan_turn ? plan_step_json : step_json, err)) {
                std::cerr << "[ERROR] send step failed: " << err << "\n";
                break;
            }
        }
        std::unique_lock<std::mutex> lk(state_mu);
        state_cv.wait_for(lk, std::chrono::seconds(15), [&]() { return g_stop.load() || !turn_in_flight; });
        g_stop.store(true);
    } else {
        // Live event-driven loop with 1-step eager prefetch + 0ms Stuck Detector + Dual-Brain / System-2!
        while (!g_stop.load()) {
            std::string user_msg;
            bool do_prefetch = false;
            bool start_prefetched_step = false;
            {
                std::unique_lock<std::mutex> lk(state_mu);
                if (turn_in_flight) do_prefetch = wait_for_frame_slot(lk);
                if (!do_prefetch && !prefetched_in_pipe && pending_user_msgs.empty() && ring.empty())
                    state_cv.wait_for(lk, std::chrono::milliseconds(10));
                if (g_stop.load()) break;
                if (!pending_user_msgs.empty() && !is_dual_brain) prefetched_in_pipe = false;
                if (!do_prefetch && prefetched_in_pipe) {
                    prefetched_in_pipe = false;
                    active_observation = prefetched_observation;
                    turn_in_flight = true;
                    user_turn_open = false;
                    ++turn_counter;
                    ++frames_since_compact;
                    current_turn_text.clear();
                    current_turn_reasoning.clear();
                    current_tool_args.clear();
                    step_sent_at = SteadyClock::now();
                    start_prefetched_step = true;
                } else if (!do_prefetch && !pending_user_msgs.empty()) {
                    user_msg = std::move(pending_user_msgs.front());
                    pending_user_msgs.pop();
                    memory.add_user_directive(user_msg);
                    if (is_dual_brain) {
                        // In Dual-Brain mode, user message steers AsyncBrain (or direct Cerebellum order) without breaking Cerebellum JSON!
                        brain.add_user_directive(user_msg);
                        std::printf("[%s | USER -> BRAIN] %s\n", now_hms().c_str(), user_msg.c_str());
                        std::fflush(stdout);
                        user_msg.clear();
                        continue;
                    }
                    turn_in_flight = true;
                    expect_user_reply = true;
                    ++turn_counter;
                    current_turn_text.clear();
                    current_turn_reasoning.clear();
                    current_tool_args.clear();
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
                const std::string& ustep = profile.planner.enabled ? plan_step_json : step_json;
                if (!ws.send_text("{\"type\":\"user\",\"text\":" + eh::json::quote(user_msg) + "}", err) ||
                    !ws.send_text(ustep, err)) {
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

            // 0ms visual Stuck Detector (works for both Dual-Brain and single-brain planner mode!)
            std::string sensor_alert;
            std::string brain_urgent_note;
            bool trigger_plan_pulse = false;
            bool feed_brain_urgent = false;
            if (is_control_mode && (profile.planner.enabled || is_dual_brain) && has_last_sent) {
                const auto sm = eh::compare_grids(last_sent_grid, fb.grid, profile.planner.stuck_diff_threshold);
                // In Dual-Brain mode, detect BOTH movement stalls (wall) AND static-screen deadlocks (dialogue/bench/menu)!
                const bool stuck_cond = is_dual_brain
                                            ? (sm.changed_blocks <= 1)
                                            : (input_ctrl.is_active_move_intent() && sm.changed_blocks <= 1);
                if (stuck_cond) {
                    if (!stuck_tracking) {
                        stuck_tracking = true;
                        stuck_since = now_tp;
                    } else {
                        const double stuck_s = std::chrono::duration<double>(now_tp - stuck_since).count();
                        const double since_alert = std::chrono::duration<double>(now_tp - last_stuck_alert).count();
                        if (stuck_s >= (double)profile.planner.stuck_sec && since_alert >= 2.2) {
                            last_stuck_alert = now_tp;
                            stuck_tracking = false;
                            if (is_dual_brain) {
                                char bbuf[256];
                                std::snprintf(bbuf, sizeof(bbuf),
                                              "STUCK: 画面已静止停滞 %.1fs (当前按住=%s)，此前按键无效！请检查是否在对话框(需a=J翻页)/长椅(需m=L/R起身)/菜单(需a=ESC)/撞墙(需换向绕路)！",
                                              stuck_s, input_ctrl.describe_held_state().c_str());
                                brain_urgent_note = bbuf;
                                feed_brain_urgent = true;
                                sensor_alert = "[STUCK! 画面静止无进展，若在弹窗按a=J翻页，若撞墙立刻换向或j=1起跳]";
                                std::printf("[%s | STUCK] %.1fs static screen -> waking AsyncBrain with telemetry\n",
                                            now_hms().c_str(), stuck_s);
                                std::fflush(stdout);
                            } else {
                                char abuf[256];
                                std::snprintf(abuf, sizeof(abuf),
                                              "[SENSOR: 已持续移动但画面停滞 %.1fs，前方被高墙或障碍阻挡！严禁继续顶墙！请立刻<think>观察低矮悬浮台阶或反方向绕路并更新plan与seq]",
                                              stuck_s);
                                sensor_alert = abuf;
                                trigger_plan_pulse = true;
                                revert_after_detail.store(desired_tier.load());
                                desired_tier.store((int)eh::ViewTier::Detail);
                                std::printf("[%s | STUCK] %.1fs low motion while moving -> System-2 planning pulse + 1024p\n",
                                            now_hms().c_str(), stuck_s);
                                std::fflush(stdout);
                            }
                        }
                    }
                } else {
                    stuck_tracking = false;
                }
            }

            if (do_prefetch) {
                if (trigger_plan_pulse || feed_brain_urgent) continue;
                std::string plan_hint;
                {
                    std::lock_guard<std::mutex> lk(state_mu);
                    plan_hint = is_dual_brain ? build_cerebellum_note(frames_since_compact == 0) : memory.render_plan_hint();
                }
                if (pack_and_send_pair(fa, fb, true, true, plan_hint)) {
                    last_sent_grid = fb.grid;
                    last_sent_frame_id = fb.frame_id;
                    last_sent_time = now_tp;
                    has_last_sent = true;
                } else if (!err.empty()) {
                    std::cerr << "[ERROR] prefetch failed: " << err << "\n";
                    break;
                }
                continue;
            }

            bool open_user = false;
            std::string plan_hint;
            int next_tid = 0;
            {
                std::lock_guard<std::mutex> lk(state_mu);
                if (turn_in_flight || !pending_user_msgs.empty()) continue;
                turn_in_flight = true;
                open_user = !user_turn_open;
                user_turn_open = false;
                const bool fresh_window = (frames_since_compact == 0);
                ++turn_counter;
                next_tid = turn_counter;
                ++frames_since_compact;
                current_turn_text.clear();
                current_turn_reasoning.clear();
                current_tool_args.clear();
                plan_hint = is_dual_brain ? build_cerebellum_note(fresh_window) : memory.render_plan_hint();
                step_sent_at = SteadyClock::now();
            }

            if (!is_dual_brain && profile.planner.enabled) {
                if ((next_tid == 1 && profile.planner.plan_on_start) ||
                    (profile.planner.plan_every > 0 && next_tid > 1 && (next_tid % profile.planner.plan_every == 0))) {
                    trigger_plan_pulse = true;
                }
            }

            std::string extra_note = plan_hint;
            if (!sensor_alert.empty()) {
                if (!extra_note.empty()) extra_note += " ";
                extra_note += sensor_alert;
            } else if (trigger_plan_pulse) {
                if (!extra_note.empty()) extra_note += " ";
                extra_note += "[PLAN_PULSE: 请先简短<think>审视当前全图地形、血量与敌人，再调用act更新未来2-5秒plan与动作序列seq]";
            }

            last_sent_grid = fb.grid;
            last_sent_frame_id = fb.frame_id;
            last_sent_time = now_tp;
            has_last_sent = true;

            if (!pack_and_send_pair(fa, fb, open_user, false, extra_note, feed_brain_urgent, brain_urgent_note) ||
                !ws.send_text(trigger_plan_pulse ? plan_step_json : step_json, err)) {
                std::cerr << "[ERROR] WS send failed: " << err << "\n";
                break;
            }
        }
    }

    g_stop.store(true);
    if (is_control_mode) input_ctrl.shutdown();
    if (capture_thread.joinable()) capture_thread.join();
    if (is_dual_brain) brain.stop();
    std::string eerr;
    ws.send_text("{\"type\":\"end\"}", eerr);
    ws.close();
    if (reader_thread.joinable()) reader_thread.join();
    std::cout << "[DONE] Completed " << completed_turns.load() << " turns. Log: " << (run_dir / "transcript.md").string() << "\n";
    return capture_failed.load() ? 1 : 0;
}
