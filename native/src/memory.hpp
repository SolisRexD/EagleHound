#pragma once

#include "json_util.hpp"

#include <algorithm>
#include <cstdint>
#include <string>
#include <string_view>
#include <unordered_set>
#include <vector>

namespace eh {

inline std::vector<uint32_t> utf8_codepoints(std::string_view s) {
    std::vector<uint32_t> out;
    out.reserve(s.size());
    size_t i = 0;
    while (i < s.size()) {
        unsigned char c = (unsigned char)s[i];
        uint32_t cp = c;
        size_t len = 1;
        if ((c & 0x80) == 0) {
            len = 1;
        } else if ((c & 0xE0) == 0xC0 && i + 1 < s.size()) {
            cp = ((c & 0x1F) << 6) | ((unsigned char)s[i + 1] & 0x3F);
            len = 2;
        } else if ((c & 0xF0) == 0xE0 && i + 2 < s.size()) {
            cp = ((c & 0x0F) << 12) | (((unsigned char)s[i + 1] & 0x3F) << 6) | ((unsigned char)s[i + 2] & 0x3F);
            len = 3;
        } else if ((c & 0xF8) == 0xF0 && i + 3 < s.size()) {
            cp = ((c & 0x07) << 18) | (((unsigned char)s[i + 1] & 0x3F) << 12) |
                 (((unsigned char)s[i + 2] & 0x3F) << 6) | ((unsigned char)s[i + 3] & 0x3F);
            len = 4;
        }
        out.push_back(cp);
        i += len;
    }
    return out;
}

inline std::string utf8_truncate_chars(std::string_view s, size_t max_chars) {
    size_t i = 0, chars = 0;
    while (i < s.size() && chars < max_chars) {
        unsigned char c = (unsigned char)s[i];
        size_t len = (c & 0x80) == 0 ? 1 : ((c & 0xE0) == 0xC0 ? 2 : ((c & 0xF0) == 0xE0 ? 3 : 4));
        if (i + len > s.size()) break;
        i += len;
        ++chars;
    }
    return std::string(s.substr(0, i));
}

inline double text_similarity(std::string_view a, std::string_view b) {
    if (a.empty() || b.empty()) return 0.0;
    if (a == b) return 1.0;
    auto ca = utf8_codepoints(a);
    auto cb = utf8_codepoints(b);
    if (ca.size() < 2 || cb.size() < 2) return a == b ? 1.0 : 0.0;
    std::unordered_set<uint64_t> sa, sb;
    sa.reserve(ca.size());
    sb.reserve(cb.size());
    for (size_t i = 0; i + 1 < ca.size(); ++i) sa.insert(((uint64_t)ca[i] << 32) | ca[i + 1]);
    for (size_t i = 0; i + 1 < cb.size(); ++i) sb.insert(((uint64_t)cb[i] << 32) | cb[i + 1]);
    size_t inter = 0;
    for (uint64_t k : sa)
        if (sb.count(k)) ++inter;
    const size_t uni = sa.size() + sb.size() - inter;
    return uni ? (double)inter / (double)uni : 0.0;
}

struct ParsedReply {
    std::string summary;
    std::string key_event;
    std::string landmark;
    std::string goal;
    std::string step;
    std::string view;
    std::vector<std::string> plan;
    std::optional<bool> changed;
};

inline std::vector<std::string> parse_string_array_field(std::string_view raw_arr) {
    std::vector<std::string> out;
    size_t pos = 0;
    while (pos < raw_arr.size() && std::isspace((unsigned char)raw_arr[pos])) ++pos;
    // Handle stringified JSON array (e.g. from XML tool_call parameter)
    std::string unq_storage;
    if (pos < raw_arr.size() && raw_arr[pos] == '"') {
        if (json::parse_json_string(raw_arr, pos, unq_storage)) {
            raw_arr = unq_storage;
            pos = 0;
            while (pos < raw_arr.size() && std::isspace((unsigned char)raw_arr[pos])) ++pos;
        }
    }
    if (pos >= raw_arr.size() || raw_arr[pos] != '[') return out;
    ++pos;
    while (pos < raw_arr.size()) {
        while (pos < raw_arr.size() && (std::isspace((unsigned char)raw_arr[pos]) || raw_arr[pos] == ',')) ++pos;
        if (pos >= raw_arr.size() || raw_arr[pos] == ']') break;
        std::string item;
        if (json::parse_json_string(raw_arr, pos, item)) {
            if (!item.empty()) out.push_back(std::move(item));
        } else {
            if (!json::skip_value(raw_arr, pos)) break;
        }
    }
    return out;
}

inline ParsedReply parse_observer_reply(std::string_view raw) {
    ParsedReply r;
    if (auto landmark = json::get_string(raw, "landmark")) r.landmark = *landmark;
    if (auto ke = json::get_string(raw, "key_event")) {
        if (*ke != "无" && *ke != "无变化" && *ke != "静止") r.key_event = *ke;
    }
    r.changed = json::get_bool(raw, "changed");
    if (r.landmark.empty() && r.changed != false) r.landmark = r.key_event;
    if (auto g = json::get_string(raw, "goal")) r.goal = *g;
    if (auto st = json::get_string(raw, "step")) r.step = *st;
    if (auto vw = json::get_string(raw, "view")) r.view = *vw;
    else if (auto vw2 = json::get_string(raw, "v")) r.view = *vw2;
    if (auto pl = json::find_field_raw(raw, "plan")) r.plan = parse_string_array_field(*pl);
    if (r.goal.empty() && !r.plan.empty()) r.goal = r.plan.front();
    if (auto s = json::get_string(raw, "summary")) {
        r.summary = *s;
    } else if (auto note = json::get_string(raw, "note")) {
        r.summary = *note;
    } else if (!r.goal.empty() || !r.step.empty()) {
        r.summary = r.goal + (r.step.empty() ? "" : (" -> " + r.step));
    } else if (!r.plan.empty()) {
        r.summary = r.plan.front();
    } else {
        r.summary = std::string(raw);
        return r;
    }
    return r;
}

class RollingMemory {
public:
    explicit RollingMemory(size_t max_directives = 6, size_t max_milestones = 10)
        : max_directives_(max_directives), max_milestones_(max_milestones) {}

    bool add_user_directive(std::string_view text) {
        if (text.starts_with("[tool ")) return false;
        return remember(directives_, utf8_truncate_chars(text, 160), max_directives_);
    }

    bool add_landmark(std::string_view text) {
        return remember(landmarks_, utf8_truncate_chars(text, 80), max_milestones_);
    }

    std::string record_action(const std::string& label, double seconds) {
        if (last_action_.empty()) last_action_ = label;
        if (label == last_action_ || seconds < next_change_) return {};
        const auto note = "[Action change: " + last_action_ + " -> " + label + "]";
        last_action_ = label;
        next_change_ = seconds + 1.0;
        remember(changes_, note, 3);
        return note + "\n";
    }

    bool record_turn(const ParsedReply& rep) {
        if (!rep.plan.empty()) {
            plan_steps_.clear();
            for (size_t i = 0; i < rep.plan.size() && i < 4; ++i) {
                plan_steps_.push_back(utf8_truncate_chars(rep.plan[i], 40));
            }
        }
        if (!rep.goal.empty()) {
            const std::string g = utf8_truncate_chars(rep.goal, 48);
            if (current_goal_ != g) {
                if (!current_goal_.empty() &&
                    (milestones_.empty() || text_similarity(milestones_.back(), current_goal_) < 0.70)) {
                    milestones_.push_back("完成/切换目标:" + current_goal_);
                    if (milestones_.size() > max_milestones_) {
                        milestones_.erase(milestones_.begin(), milestones_.begin() + (milestones_.size() - max_milestones_));
                    }
                }
                current_goal_ = g;
            }
        }
        if (!rep.step.empty()) current_step_ = utf8_truncate_chars(rep.step, 48);
        if (!rep.summary.empty()) last_summary_ = rep.summary;
        std::string cand;
        if (rep.landmark.empty() && rep.changed == true && !rep.summary.empty()) {
            if (milestones_.empty() || text_similarity(milestones_.back(), rep.summary) < 0.45) {
                cand = utf8_truncate_chars(rep.summary, 48);
            }
        }
        if (!cand.empty()) {
            if (milestones_.empty() || text_similarity(milestones_.back(), cand) < 0.70) {
                milestones_.push_back(std::move(cand));
                if (milestones_.size() > max_milestones_) {
                    milestones_.erase(milestones_.begin(), milestones_.begin() + (milestones_.size() - max_milestones_));
                }
            }
        }
        return add_landmark(rep.landmark);
    }

    std::string render_plan_hint() const {
        if (plan_steps_.empty()) return "";
        std::string out = "[当前路线:";
        for (size_t i = 0; i < plan_steps_.size(); ++i) {
            if (i) out += " -> ";
            out += std::to_string(i + 1) + "." + plan_steps_[i];
        }
        out += "]";
        return out;
    }

    std::string render_anchors(size_t max_chars) const {
        auto section = [](const std::vector<std::string>& entries, std::string label, size_t limit) {
            if (entries.empty() || limit < 2) return std::string{};
            for (auto item = entries.rbegin(); item != entries.rend(); ++item) {
                if (item != entries.rbegin()) label += "；";
                label += *item;
            }
            return utf8_truncate_chars(label, limit - 1) + "\n";
        };
        const size_t anchors = changes_.empty() ? max_chars : max_chars - max_chars / 3;
        const auto users = section(directives_, "用户长期要求（新到旧）：",
                                   landmarks_.empty() ? anchors : anchors / 2);
        const auto notes = users + section(landmarks_, "关键地标（新到旧）：", anchors - utf8_codepoints(users).size());
        return notes + section(changes_, "动作转折（新到旧）：", max_chars - utf8_codepoints(notes).size());
    }

    std::string render(size_t max_chars = 800) const {
        if (directives_.empty() && landmarks_.empty() && changes_.empty() && milestones_.empty() &&
            current_goal_.empty() && plan_steps_.empty()) {
            return utf8_truncate_chars(last_summary_.empty() ? "stream summary" : last_summary_, max_chars);
        }
        const auto anchors = render_anchors(max_chars * 2 / 3);
        auto build = [&](size_t skip_milestones, size_t state_cap) {
            std::string out = "[历史记忆压缩]\n" + anchors;
            if (!plan_steps_.empty()) {
                out += "当前多步路线计划：";
                for (size_t i = 0; i < plan_steps_.size(); ++i) {
                    if (i) out += " -> ";
                    out += std::to_string(i + 1) + "." + plan_steps_[i];
                }
                out += "\n";
            } else if (!current_goal_.empty()) {
                out += "当前执行目标：" + current_goal_;
                if (!current_step_.empty()) out += "（微步骤：" + current_step_ + "）";
                out += "\n";
            }
            if (skip_milestones < milestones_.size()) {
                out += "关键进展：";
                for (size_t i = skip_milestones; i < milestones_.size(); ++i) {
                    if (i > skip_milestones) out += " -> ";
                    out += milestones_[i];
                }
                out += "\n";
            }
            if (!last_summary_.empty()) {
                out += "当前状态：" + utf8_truncate_chars(last_summary_, state_cap) + "\n";
            }
            out += "请严格遵循上述用户长期要求与多步路线计划，延续时间线观察并执行。";
            return out;
        };

        std::string res = build(0, 200);
        size_t skip = 0;
        while (utf8_codepoints(res).size() > max_chars && skip < milestones_.size()) {
            ++skip;
            res = build(skip, 120);
        }
        return utf8_truncate_chars(res, max_chars);
    }

private:
    static bool remember(std::vector<std::string>& entries, std::string text, size_t limit) {
        if (!limit || text.empty() || (!entries.empty() && entries.back() == text)) return false;
        if (entries.size() == limit) entries.erase(entries.begin());
        entries.push_back(std::move(text));
        return true;
    }

    size_t max_directives_;
    size_t max_milestones_;
    std::vector<std::string> directives_;
    std::vector<std::string> landmarks_;
    std::vector<std::string> changes_;
    std::string last_action_;
    double next_change_ = 0;
    std::vector<std::string> milestones_;
    std::vector<std::string> plan_steps_;
    std::string current_goal_;
    std::string current_step_;
    std::string last_summary_;
};

}  // namespace eh
