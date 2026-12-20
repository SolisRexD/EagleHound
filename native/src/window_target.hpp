#pragma once

#include <windows.h>

#include <optional>
#include <string_view>

namespace eh::window {

inline bool valid_title(std::string_view title) {
    return title.find_first_not_of(" \t\r\n") != std::string_view::npos &&
           !title.starts_with("--") && title.find('\0') == std::string_view::npos;
}

inline const char* mode_error(std::string_view title, bool live_input, int calibrate_dx, int synthetic_turns) {
    if (title.empty()) return nullptr;
    if (!valid_title(title)) return "window capture requires a non-empty title substring";
    if (live_input || calibrate_dx != 0)
        return "window capture is shadow-only; remove --live-input and --calibrate-mouse";
    if (synthetic_turns > 0) return "window capture cannot be combined with --synthetic";
    return nullptr;
}

struct Selection {
    std::wstring_view needle;
    HWND handle = nullptr;
    bool ambiguous = false;

    bool matches(std::wstring_view title) const {
        return !needle.empty() && title.size() >= needle.size() &&
               FindStringOrdinal(FIND_FROMSTART, title.data(), static_cast<int>(title.size()),
                                 needle.data(), static_cast<int>(needle.size()), TRUE) >= 0;
    }

    void consider(HWND candidate, std::wstring_view title) {
        if (!matches(title)) return;
        if (handle) ambiguous = true;
        handle = ambiguous ? nullptr : candidate;
    }
};

struct Crop {
    int left;
    int top;
    int width;
    int height;

    bool operator==(const Crop&) const = default;
};

inline std::optional<Crop> client_crop(RECT frame, RECT client, int texture_width, int texture_height) {
    if (texture_width <= 0 || texture_height <= 0 ||
        frame.right - frame.left != texture_width || frame.bottom - frame.top != texture_height ||
        client.left < frame.left || client.top < frame.top ||
        client.right > frame.right || client.bottom > frame.bottom ||
        client.right <= client.left || client.bottom <= client.top) return std::nullopt;
    return Crop{client.left - frame.left, client.top - frame.top,
                client.right - client.left, client.bottom - client.top};
}

}
