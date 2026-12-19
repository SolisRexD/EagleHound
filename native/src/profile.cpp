#include "profile.hpp"

#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <fstream>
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

}  // namespace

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
            else if (key == "focus_guard") out.focus_guard = unquote(val);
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
            if (key == "max_new") out.inference.max_new = std::max(1, std::atoi(val.c_str()));
            else if (key == "effort") out.inference.effort = unquote(val);
            else if (key == "compact_every") out.inference.compact_every = std::max(0, std::atoi(val.c_str()));
            else if (key == "token_watermark") out.inference.token_watermark = std::max(0, std::atoi(val.c_str()));
            else if (key == "compact_max_chars") out.inference.compact_max_chars = std::max(200, std::atoi(val.c_str()));
            else if (key == "temperature") out.inference.temperature = std::max(0.0f, std::strtof(val.c_str(), nullptr));
            else if (key == "top_p") out.inference.top_p = std::clamp(std::strtof(val.c_str(), nullptr), 0.05f, 1.0f);
            else if (key == "penalty_repeat") out.inference.penalty_repeat = std::max(0.1f, std::strtof(val.c_str(), nullptr));
            else if (key == "penalty_present") out.inference.penalty_present = std::strtof(val.c_str(), nullptr);
            else if (key == "penalty_last_n") out.inference.penalty_last_n = std::clamp(std::atoi(val.c_str()), 0, 4096);
        } else if (section == "keymap") {
            out.keymap[key] = unquote(val);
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
    return true;
}

}  // namespace eh
