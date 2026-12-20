#pragma once

#include "async_brain.hpp"
#include "input_controller.hpp"

#include <filesystem>
#include <map>
#include <string>

namespace eh {

struct CaptureConfig {
    std::string window_title;
    int monitor_index = 0;
    int max_side = 672;          // normal tier default
    int fast_max_side = 480;     // fast combat tier
    int detail_max_side = 1024;  // high-res detail inspection tier
    int jpeg_quality = 78;
    int capture_fps = 60;
    int ring_buffer_frames = 20;
    bool pair_mode = true;
    int pair_min_delta_ms = 33;
    int pair_max_delta_ms = 85;
    float block_diff_threshold = 12.0f;
    int min_changed_blocks = 2;
    int idle_heartbeat_ms = 2000;
    bool prefetch = true;        // 1-step eager frame_pair prefetch overlapped with decode
};

struct InferenceConfig {
    int max_new = 144;
    std::string effort = "off";
    int context_tokens = 0;
    int token_watermark = 0;
    double memory_write_hz = 3.0;
    int vision_keep = 32;
    int action_keep = 0;
    std::string vision_eviction = "auto";
    std::string reset_mode = "compact";
    int compact_max_chars = 800;
    float temperature = 0.2f;
    float top_p = 0.9f;
    float penalty_repeat = 1.08f;
    float penalty_present = 0.0f;
    int penalty_last_n = 256;
};

struct PlannerConfig {
    bool enabled = false;         // enables System-2 planning pulse + Stuck Detector
    bool plan_on_start = true;    // run a planning pulse on Turn 1 to establish initial multi-second route
    int plan_every = 24;          // periodic System-2 planning pulse interval in turns (0 = disabled)
    std::string plan_effort = "low";
    int plan_max_new = 320;
    float stuck_sec = 1.2f;       // seconds of low visual motion while holding move keys -> stuck alert
    float stuck_diff_threshold = 6.5f;
};

struct Profile {
    std::string name = "desktop_general";
    std::string mode = "observe";  // "observe" or "control"
    std::string description;
    std::string system_manual;
    std::string grammar_json;      // optional custom grammar override from schema.json
    std::string tools_json;        // optional Qwen4 native OpenAI-format tools array from tools.json
    std::string focus_guard;
    int default_lease_ms = 280;
    CaptureConfig capture;
    InferenceConfig inference;
    PlannerConfig planner;
    BrainConfig brain;
    MouseCalib mouse;
    std::map<std::string, std::string> keymap;
    std::map<std::string, MacroDef> macros;
};

bool set_session_option(InferenceConfig& cfg, const std::string& key, const std::string& value, std::string& err);
bool load_profile(const std::filesystem::path& profile_dir, Profile& out, std::string& err);

}  // namespace eh
