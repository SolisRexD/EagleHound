#pragma once

#include "input_controller.hpp"

#include <atomic>
#include <cstdint>
#include <string>
#include <vector>

namespace eh {

enum class ViewTier : int {
    Fast = 0,
    Normal = 1,
    Detail = 2,
};

// Hardware-accelerated DXGI Desktop Duplication + 3-tier D3D11 GPU bilinear downscale capturer
// (0ms switching between Fast / Normal / Detail tiers), with automatic DPI-aware GDI fallback.
class ScreenCapturer {
public:
    ScreenCapturer();
    ~ScreenCapturer();
    ScreenCapturer(const ScreenCapturer&) = delete;
    ScreenCapturer& operator=(const ScreenCapturer&) = delete;

    bool init(int monitor_index, int fast_side, int normal_side, int detail_side,
              const std::string& window_title, std::string& err);

    // 0ms atomic resolution switch for subsequent captured frames.
    void set_tier(ViewTier tier);
    ViewTier tier() const;

    // Captures a downscaled BGRA frame at the active resolution tier.
    // Returns: 1 = new frame, 0 = timeout / unchanged DXGI desktop, -1 = error.
    int capture(int timeout_ms, std::vector<uint8_t>& out_bgra, int& out_w, int& out_h, std::string& err);

    std::string backend_name() const;
    CaptureBounds capture_bounds() const;
    int source_width() const { return src_w_; }
    int source_height() const { return src_h_; }
    int target_width(ViewTier t = ViewTier::Normal) const;
    int target_height(ViewTier t = ViewTier::Normal) const;

private:
    struct Impl;
    Impl* impl_ = nullptr;
    int src_w_ = 0;
    int src_h_ = 0;
};

// Native Windows WIC JPEG encoder (in-memory, zero disk I/O, ~1-2ms for 672x378).
class WicJpegEncoder {
public:
    WicJpegEncoder();
    ~WicJpegEncoder();
    WicJpegEncoder(const WicJpegEncoder&) = delete;
    WicJpegEncoder& operator=(const WicJpegEncoder&) = delete;

    bool init(std::string& err);
    bool encode_bgra(const uint8_t* bgra, int width, int height, int quality,
                     std::vector<uint8_t>& out_jpeg, std::string& err);

private:
    struct Impl;
    Impl* impl_ = nullptr;
};

void enable_per_monitor_dpi_awareness();

}  // namespace eh
