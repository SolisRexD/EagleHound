#pragma once

#include "memory.hpp"
#include "profile.hpp"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <limits>

namespace eh {

class MemoryWriteClock {
public:
    explicit MemoryWriteClock(double hz) : hz_(hz) {}

    bool sample(double seconds) {
        if (hz_ == 0 || seconds < next_) return false;
        const double period = 1.0 / hz_;
        next_ = next_ < 0 || seconds >= next_ + period ? seconds + period : next_ + period;
        return true;
    }

private:
    double hz_;
    double next_ = -1;
};

struct SessionPolicy {
    int64_t context = 0;
    int64_t watermark = 0;
    int64_t root = 0;
    int64_t used = 0;
    bool evict = false;
    int action_keep = 0;

    bool configure(const InferenceConfig& cfg, std::string_view ready, std::string& error) {
        const auto advertised = json::get_int(ready, "context_tokens").value_or(
            json::get_int(ready, "max_context").value_or(0));
        context = cfg.context_tokens ? cfg.context_tokens : (advertised ? advertised : 32768);
        if (advertised) context = std::min(context, advertised);
        if (context <= 0 || context > std::numeric_limits<int>::max()) {
            error = "invalid server context capacity";
            return false;
        }
        watermark = cfg.token_watermark ? cfg.token_watermark : context * 28000 / 32768;
        root = json::get_int(ready, "root_len").value_or(-1);
        used = json::get_int(ready, "pos").value_or(root);
        if (root < 0 || used < root || used >= watermark || watermark > context) {
            error = "require 0 <= root_len <= initial KV < token_watermark <= context_tokens";
            return false;
        }

        const auto capabilities = json::find_field_raw(ready, "capabilities");
        const auto names = parse_string_array_field(capabilities.value_or("[]"));
        auto supports = [&](std::string_view feature) {
            return std::find(names.begin(), names.end(), feature) != names.end() ||
                   json::get_bool(capabilities.value_or("{}"), feature).value_or(false);
        };
        evict = cfg.vision_eviction == "on" || (cfg.vision_eviction == "auto" && supports("evict_vision"));
        action_keep = evict && supports("evict_actions") ? cfg.action_keep : 0;
        if (capabilities && ((evict && !supports("evict_vision")) ||
                             (cfg.reset_mode == "soft_reset" && !supports("soft_reset")))) {
            error = "server capabilities lack requested evict_vision or soft_reset";
            return false;
        }
        return true;
    }

    static bool is_action(std::string_view raw) {
        size_t pos = json::skip_ws(raw, 0);
        if (pos == raw.size() || raw[pos] != '{' || !json::skip_value(raw, pos) ||
            json::skip_ws(raw, pos) != raw.size()) return false;
        for (const auto key : {"summary", "key_event", "landmark"})
            if (json::find_field_raw(raw, key)) return false;
        if (json::find_field_raw(raw, "m")) {
            const auto move = json::get_string(raw, "m");
            const auto jump = json::find_field_raw(raw, "j");
            return (move == "L" || move == "R" || move == "U" || move == "DN" || move == "S") &&
                   (jump == "0" || jump == "1") && !json::get_string(raw, "a").value_or("").empty();
        }
        for (const auto key : {"hold", "tap", "seq", "mouse_hold"})
            if (json::find_field_raw(raw, key).value_or("").starts_with("[")) return true;
        for (const auto key : {"mouse", "gamepad"})
            if (json::find_field_raw(raw, key).value_or("").starts_with("{")) return true;
        return json::get_string(raw, "mb") || json::get_string(raw, "click") ||
               json::get_double(raw, "scroll_x") || json::get_double(raw, "scroll_y") ||
               (json::get_double(raw, "rx") && json::get_double(raw, "ry")) ||
               (json::get_double(raw, "dx") && json::get_double(raw, "dy")) ||
               (json::get_double(raw, "yaw") && json::get_double(raw, "pitch"));
    }

    static std::string action_label(ActionCommand command) {
        auto redact = [](auto& step) {
            if (!step.type_text.empty()) step.type_text = "[redacted]";
            std::sort(step.hold_keys.begin(), step.hold_keys.end());
            std::sort(step.mouse.hold_buttons.begin(), step.mouse.hold_buttons.end());
        };
        redact(command);
        for (auto& step : command.seq) redact(step);
        return utf8_truncate_chars(InputController::describe_action(command), 48);
    }

    static int64_t visual_tokens(int width, int height) {
        return ((int64_t(width) + 31) / 32) * ((int64_t(height) + 31) / 32);
    }

    static int64_t step_tokens(int max_new, std::string_view effort) {
        return int64_t(max_new) + (effort == "off" ? 128 : 512);
    }

    bool fits(int64_t reservation) const {
        return reservation >= 0 && reservation < watermark - used;
    }

    bool set_position(int64_t pos) {
        if (pos < root || pos > context) return false;
        used = pos;
        return true;
    }

    bool confirm_input(int64_t pos, int64_t output) {
        if (pos < root || pos > context - output) return false;
        used_before_step = pos;
        used = pos + output;
        return true;
    }

    bool finish(int64_t prompt, int64_t generated) {
        if (prompt <= 0) return true;
        if (prompt > context) return false;
        if (generated < 0) {
            const auto reservation = used - used_before_step;
            return set_position(std::max(used, std::min(context, prompt + reservation)));
        }
        return generated <= context - prompt &&
               set_position(std::max(used_before_step, prompt) + generated);
    }

    void reserve(int64_t input, int64_t output) {
        used_before_step = used;
        used += input + output;
    }

private:
    int64_t used_before_step = 0;
};

}  // namespace eh
