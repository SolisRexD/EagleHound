#pragma once

#include "json_util.hpp"

#include <iomanip>
#include <sstream>
#include <string>

namespace eh {

struct VisionWindow {
    int64_t source_seq = 0;
    int64_t completed = 0;
    int64_t first_completed = 0;
    int decisions = 0;
    double first_ack = 0;
    double first_done = 0;
    double vit_hz = -1;
    double dec_hz = -1;
    double comp_ms = -1;
    double xfer_ms = -1;
    double pts_ms = -1;
    std::string transport;
};

struct VisionStream {
    std::string fusion = "off";
    bool fallback = false;
    VisionWindow window;

    bool configure(std::string_view request, std::string_view ready, std::string& error) {
        if (request == "off") return true;
        const auto names = json::find_field_raw(ready, "capabilities").value_or("[]");
        bool direction = false;
        error = "ready.capabilities must be a string array";
        if (!names.starts_with('[') || !names.ends_with(']')) return false;
        size_t offset = json::skip_ws(names, 1);
        while (offset < names.size() - 1) {
            std::string name;
            if (!json::parse_json_string(names, offset, name)) return false;
            if (name == "vision_b160") {
                error = "vision_b160 cannot supply 236 rows or A2; switch engine";
                return false;
            }
            if (name == "vision_b236") direction = true;
            offset = json::skip_ws(names, offset);
            if (offset == names.size() - 1) break;
            if (offset >= names.size() || names[offset++] != ',') return false;
        }
        if (direction && request == "a2") {
            error = "A2 requires an engine without a compressor";
            return false;
        }
        fusion = direction ? "b" : "a2";
        fallback = request != fusion;
        error.clear();
        return true;
    }

    int tokens() const { return fusion == "b" ? 236 : 224; }

    bool receipt(std::string_view packet, double now) {
        auto integer = [&](std::string_view key) {
            const auto raw = json::find_field_raw(packet, key).value_or("");
            const auto value = json::get_int(packet, key).value_or(-1);
            return std::to_string(value) == raw ? value : int64_t(-1);
        };
        auto timing = [&](std::string_view key) {
            return json::get_double(packet, key).value_or(-1);
        };
        const auto seq = integer("source_seq"), completed = integer("completed");
        if (json::get_string(packet, "fusion") != fusion || integer("vis_tokens") != tokens() ||
            seq <= window.source_seq || completed <= window.completed || completed > seq ||
            timing("encode_ms") < 0) return false;
        const auto transfer = timing("xfer_ms");
        const auto transport = json::get_string(packet, "transport").value_or("");
        if (json::find_field_raw(packet, "xfer_ms") && transfer < 0) return false;
        if (fusion == "b") {
            const auto history = integer("history_frames");
            if (integer("history_rows") != 16 || history < 0 || history > 1 ||
                integer("packet_bytes") != 236 * 2048 * 2 || timing("compress_ms") < 0 ||
                transfer < 0 || (transport != "pinned" && transport != "local") ||
                timing("pts_ms") < 0) return false;
            window.comp_ms = timing("compress_ms");
            window.pts_ms = timing("pts_ms");
        }
        if (!window.completed) {
            window.first_ack = now;
            window.first_completed = completed;
        }
        if (now > window.first_ack)
            window.vit_hz = (completed - window.first_completed) / (now - window.first_ack);
        window.source_seq = seq;
        window.completed = completed;
        window.xfer_ms = transfer;
        window.transport = transport;
        return true;
    }

    void finish(double now, std::ostream& transcript, std::ostream& markdown) {
        if (!window.decisions++) window.first_done = now;
        if (now > window.first_done)
            window.dec_hz = (window.decisions - 1) / (now - window.first_done);
        transcript << ",\"fusion\":" << json::quote(fusion)
                   << ",\"fallback\":" << (fallback ? "true" : "false")
                   << ",\"source_seq\":" << window.source_seq
                   << ",\"completed\":" << window.completed
                   << ",\"transport\":" << json::quote(window.transport);
        std::ostringstream display;
        display << std::fixed << std::setprecision(2) << (fusion == "b" ? "B" : "A2")
                << (fallback ? " (fallback)" : "") << " " << tokens() << "vt";
        auto metric = [&](const char* key, const char* label, double value) {
            transcript << ",\"" << key << "\":";
            if (value >= 0) transcript << value;
            else transcript << "null";
            if (label) {
                display << " | " << label << "=";
                if (value >= 0) display << value;
                else display << "-";
            }
        };
        metric("pts_ms", nullptr, window.pts_ms);
        metric("comp_ms", "comp_ms", window.comp_ms);
        metric("xfer_ms", "xfer_ms", window.xfer_ms);
        metric("vit_hz", "ViT Hz", window.vit_hz);
        metric("dec_hz", "Dec Hz", window.dec_hz);
        markdown << "- " << display.str() << "\n";
        std::printf("[VISION] %s\n", display.str().c_str());
    }
};

}
