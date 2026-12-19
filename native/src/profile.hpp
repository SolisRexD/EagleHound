#pragma once

#include <filesystem>
#include <string>

namespace eh {

struct CaptureConfig {
    std::string window_title;
    int monitor_index = 0;
    int max_side = 672;
    int jpeg_quality = 85;
    int capture_fps = 60;
    int ring_buffer_frames = 20;
    bool pair_mode = true;
    int pair_min_delta_ms = 50;
    int pair_max_delta_ms = 140;
    float block_diff_threshold = 12.0f;
    int min_changed_blocks = 2;
    int idle_heartbeat_ms = 2000;
};

struct InferenceConfig {
    int max_new = 144;
    std::string effort = "off";
    int compact_every = 45;
    int token_watermark = 22000;
    int compact_max_chars = 800;
    float temperature = 0.2f;
    float top_p = 0.9f;
    float penalty_repeat = 1.08f;
    int penalty_last_n = 256;
};

struct Profile {
    std::string name = "desktop_general";
    std::string description;
    std::string system_manual;
    CaptureConfig capture;
    InferenceConfig inference;
};

bool load_profile(const std::filesystem::path& profile_dir, Profile& out, std::string& err);

}  // namespace eh
