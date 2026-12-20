#include "profile.hpp"

#include <algorithm>
#include <cctype>
#include <charconv>
#include <cmath>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <sstream>

namespace eh {
namespace {

std::string trim(std::string_view sv) {
    size_t a = 0;
    while (a < sv.size() && std::isspace((unsigned char)sv[a])) ++a;
    size_t b = sv.size();
    while (b > a && std::isspace((unsigned char)sv[b - 1])) --b;
    return std::string(sv.substr(a, b - a));
}

std::string strip_comment(std::string_view line) {
    bool in_quote = false;
    for (size_t i = 0; i < line.size(); ++i) {
        if (line[i] == '"' && (i == 0 || line[i - 1] != '\\')) in_quote = !in_quote;
        if (!in_quote && line[i] == '#') return std::string(line.substr(0, i));
    }
    return std::string(line);
}

std::string unquote(std::string s) {
    s = trim(s);
    if (s.size() >= 2 && s.front() == '"' && s.back() == '"') {
        return s.substr(1, s.size() - 2);
    }
    return s;
}

bool parse_bool(const std::string& s, bool fallback) {
    if (s == "true" || s == "1") return true;
    if (s == "false" || s == "0") return false;
    return fallback;
}

MacroDef parse_macro_spec(const std::string& spec) {
    MacroDef m;
    std::string keys_part = spec;
    const size_t colon = spec.rfind(':');
    if (colon != std::string::npos) {
        keys_part = trim(spec.substr(0, colon));
        m.hold_ms = std::clamp(std::atoi(trim(spec.substr(colon + 1)).c_str()), 20, 2500);
    }
    size_t start = 0;
    while (start < keys_part.size()) {
        const size_t plus = keys_part.find('+', start);
        const std::string tok = trim(plus == std::string::npos ? keys_part.substr(start) : keys_part.substr(start, plus - start));
        if (!tok.empty()) m.keys.push_back(tok);
        if (plus == std::string::npos) break;
        start = plus + 1;
    }
    return m;
}

}  // namespace

bool set_session_option(InferenceConfig& cfg, const std::string& key, const std::string& value, std::string& err) {
    auto number = [&](auto& target, int minimum) {
        auto parsed = target;
        const auto end = value.data() + value.size();
        const auto result = std::from_chars(value.data(), end, parsed);
        if (result.ec != std::errc{} || result.ptr != end || !std::isfinite(double(parsed)) || parsed < minimum)
            return false;
        target = parsed;
        return true;
    };
    if (key == "context_tokens" && number(cfg.context_tokens, 1)) return true;
    if (key == "token_watermark" && number(cfg.token_watermark, 0)) return true;
    if (key == "memory_write_hz" && number(cfg.memory_write_hz, 0) && cfg.memory_write_hz <= 1000) return true;
    if (key == "vision_keep" && number(cfg.vision_keep, 1)) return true;
    if (key == "action_keep" && number(cfg.action_keep, 0)) return true;
    if (key == "max_new" && number(cfg.max_new, 1)) return true;
    if (key == "vision_eviction" && (value == "auto" || value == "on" || value == "off")) {
        cfg.vision_eviction = value;
        return true;
    }
    if (key == "reset_mode" && (value == "compact" || value == "soft_reset")) {
        cfg.reset_mode = value;
        return true;
    }
    if (key == "compact_every") {
        std::cerr << "[WARN] compact_every ignored: compaction now uses KV tokens only\n";
        return true;
    }
    err = "invalid [inference] " + key + " = " + value;
    return false;
}

bool load_profile(const std::filesystem::path& profile_dir, Profile& out, std::string& err) {
    const auto toml_path = profile_dir / "profile.toml";
    std::ifstream in(toml_path, std::ios::binary);
    if (!in) {
        err = "cannot open profile.toml: " + toml_path.string();
        return false;
    }

    std::string section;
    std::string manual_file = "manual.md";
    std::string schema_file;
    std::string tools_file;
    std::string brain_manual_file;
    std::string line;
    while (std::getline(in, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        std::string clean = trim(strip_comment(line));
        if (clean.empty()) continue;
        if (clean.front() == '[' && clean.back() == ']') {
            section = trim(clean.substr(1, clean.size() - 2));
            continue;
        }
        const size_t eq = clean.find('=');
        if (eq == std::string::npos) continue;
        const std::string key = trim(clean.substr(0, eq));
        const std::string val = trim(clean.substr(eq + 1));

        if (section.empty()) {
            if (key == "name") out.name = unquote(val);
            else if (key == "mode") out.mode = unquote(val);
            else if (key == "description") out.description = unquote(val);
            else if (key == "manual_file") manual_file = unquote(val);
            else if (key == "schema_file") schema_file = unquote(val);
            else if (key == "tools_file") tools_file = unquote(val);
            else if (key == "focus_guard") out.focus_guard = unquote(val);
            else if (key == "default_lease_ms") out.default_lease_ms = std::clamp(std::atoi(val.c_str()), 80, 2500);
        } else if (section == "capture") {
            if (key == "window_title") out.capture.window_title = unquote(val);
            else if (key == "monitor_index") out.capture.monitor_index = std::atoi(val.c_str());
            else if (key == "max_side") out.capture.max_side = std::max(64, std::atoi(val.c_str()));
            else if (key == "fast_max_side") out.capture.fast_max_side = std::max(64, std::atoi(val.c_str()));
            else if (key == "detail_max_side") out.capture.detail_max_side = std::max(64, std::atoi(val.c_str()));
            else if (key == "jpeg_quality") out.capture.jpeg_quality = std::clamp(std::atoi(val.c_str()), 30, 100);
            else if (key == "capture_fps") out.capture.capture_fps = std::clamp(std::atoi(val.c_str()), 5, 120);
            else if (key == "ring_buffer_frames") out.capture.ring_buffer_frames = std::clamp(std::atoi(val.c_str()), 4, 60);
            else if (key == "pair_mode") out.capture.pair_mode = parse_bool(val, true);
            else if (key == "pair_min_delta_ms") out.capture.pair_min_delta_ms = std::max(10, std::atoi(val.c_str()));
            else if (key == "pair_max_delta_ms") out.capture.pair_max_delta_ms = std::max(20, std::atoi(val.c_str()));
            else if (key == "block_diff_threshold") out.capture.block_diff_threshold = std::strtof(val.c_str(), nullptr);
            else if (key == "min_changed_blocks") out.capture.min_changed_blocks = std::max(0, std::atoi(val.c_str()));
            else if (key == "idle_heartbeat_ms") out.capture.idle_heartbeat_ms = std::max(0, std::atoi(val.c_str()));
            else if (key == "prefetch") out.capture.prefetch = parse_bool(val, true);
        } else if (section == "inference") {
            if (key == "context_tokens" || key == "token_watermark" || key == "max_new" ||
                key == "memory_write_hz" || key == "vision_keep" || key == "vision_eviction" ||
                key == "action_keep" || key == "reset_mode" || key == "compact_every") {
                if (!set_session_option(out.inference, key, unquote(val), err)) return false;
            }
            else if (key == "effort") out.inference.effort = unquote(val);
            else if (key == "compact_max_chars") out.inference.compact_max_chars = std::max(200, std::atoi(val.c_str()));
            else if (key == "temperature") out.inference.temperature = std::max(0.0f, std::strtof(val.c_str(), nullptr));
            else if (key == "top_p") out.inference.top_p = std::clamp(std::strtof(val.c_str(), nullptr), 0.05f, 1.0f);
            else if (key == "penalty_repeat") out.inference.penalty_repeat = std::max(0.1f, std::strtof(val.c_str(), nullptr));
            else if (key == "penalty_present") out.inference.penalty_present = std::strtof(val.c_str(), nullptr);
            else if (key == "penalty_last_n") out.inference.penalty_last_n = std::clamp(std::atoi(val.c_str()), 0, 4096);
        } else if (section == "planner") {
            if (key == "enabled") out.planner.enabled = parse_bool(val, false);
            else if (key == "plan_on_start") out.planner.plan_on_start = parse_bool(val, true);
            else if (key == "plan_every") out.planner.plan_every = std::max(0, std::atoi(val.c_str()));
            else if (key == "plan_effort") out.planner.plan_effort = unquote(val);
            else if (key == "plan_max_new") out.planner.plan_max_new = std::clamp(std::atoi(val.c_str()), 64, 1024);
            else if (key == "stuck_sec") out.planner.stuck_sec = std::clamp(std::strtof(val.c_str(), nullptr), 0.4f, 10.0f);
            else if (key == "stuck_diff_threshold") out.planner.stuck_diff_threshold = std::clamp(std::strtof(val.c_str(), nullptr), 1.0f, 30.0f);
        } else if (section == "brain") {
            if (key == "enabled") out.brain.enabled = parse_bool(val, false);
            else if (key == "base_url") out.brain.base_url = unquote(val);
            else if (key == "api_key") out.brain.api_key = unquote(val);
            else if (key == "model") out.brain.model = unquote(val);
            else if (key == "manual_file") brain_manual_file = unquote(val);
            else if (key == "default_order") out.brain.default_order = unquote(val);
            else if (key == "interval_ms") out.brain.interval_ms = std::clamp(std::atoi(val.c_str()), 400, 30000);
            else if (key == "max_tokens") out.brain.max_tokens = std::clamp(std::atoi(val.c_str()), 32, 1024);
            else if (key == "timeout_ms") out.brain.timeout_ms = std::clamp(std::atoi(val.c_str()), 2000, 60000);
            else if (key == "temperature") out.brain.temperature = std::clamp(std::strtof(val.c_str(), nullptr), 0.0f, 1.5f);
            else if (key == "reasoning_effort") out.brain.reasoning_effort = unquote(val);
            else if (key == "disable_thinking") out.brain.disable_thinking = parse_bool(val, false);
        } else if (section == "mouse") {
            if (key == "counts_per_screen_x") out.mouse.counts_per_screen_x = std::clamp(std::strtod(val.c_str(), nullptr), 50.0, 20000.0);
            else if (key == "counts_per_screen_y") out.mouse.counts_per_screen_y = std::clamp(std::strtod(val.c_str(), nullptr), 50.0, 20000.0);
            else if (key == "yaw_counts_per_sec") out.mouse.yaw_counts_per_sec = std::clamp(std::strtod(val.c_str(), nullptr), 50.0, 10000.0);
            else if (key == "pitch_counts_per_sec") out.mouse.pitch_counts_per_sec = std::clamp(std::strtod(val.c_str(), nullptr), 50.0, 10000.0);
            else if (key == "smooth_step_ms") out.mouse.smooth_step_ms = std::clamp(std::atoi(val.c_str()), 8, 500);
            else if (key == "drag_step_ms") out.mouse.drag_step_ms = std::clamp(std::atoi(val.c_str()), 24, 800);
        } else if (section == "keymap") {
            out.keymap[key] = unquote(val);
        } else if (section == "macros") {
            std::string low = key;
            std::transform(low.begin(), low.end(), low.begin(), [](unsigned char c) { return (char)std::tolower(c); });
            MacroDef m = parse_macro_spec(unquote(val));
            if (!m.keys.empty()) out.macros[low] = std::move(m);
        }
    }

    const auto manual_path = profile_dir / manual_file;
    std::ifstream mf(manual_path, std::ios::binary);
    if (!mf) {
        err = "cannot open manual file: " + manual_path.string();
        return false;
    }
    std::ostringstream ss;
    ss << mf.rdbuf();
    out.system_manual = ss.str();
    if (out.system_manual.empty()) {
        err = "manual file is empty: " + manual_path.string();
        return false;
    }

    if (!schema_file.empty()) {
        const auto spath = profile_dir / schema_file;
        std::ifstream sf(spath, std::ios::binary);
        if (!sf) {
            err = "cannot open schema_file: " + spath.string();
            return false;
        }
        std::ostringstream sss;
        sss << sf.rdbuf();
        out.grammar_json = sss.str();
    }

    if (!tools_file.empty()) {
        const auto tpath = profile_dir / tools_file;
        std::ifstream tf(tpath, std::ios::binary);
        if (!tf) {
            err = "cannot open tools_file: " + tpath.string();
            return false;
        }
        std::ostringstream tss;
        tss << tf.rdbuf();
        out.tools_json = tss.str();
    }

    if (!brain_manual_file.empty()) {
        const auto bpath = profile_dir / brain_manual_file;
        std::ifstream bf(bpath, std::ios::binary);
        if (!bf) {
            err = "cannot open brain manual_file: " + bpath.string();
            return false;
        }
        std::ostringstream bss;
        bss << bf.rdbuf();
        out.brain.system_manual = bss.str();
    }
    return true;
}

}  // namespace eh
