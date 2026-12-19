#pragma once

#include <cstdint>
#include <string>
#include <vector>

namespace eh {

// Hardware-accelerated DXGI Desktop Duplication + D3D11 GPU bilinear downscale capturer,
// with automatic DPI-aware GDI fallback (and window-targeted capture when window_title is set).
class ScreenCapturer {
public:
    ScreenCapturer();
    ~ScreenCapturer();
    ScreenCapturer(const ScreenCapturer&) = delete;
    ScreenCapturer& operator=(const ScreenCapturer&) = delete;

    bool init(int monitor_index, int max_side, const std::string& window_title, std::string& err);

    // Captures a downscaled BGRA frame. Returns:
    //   1  = new frame written to out_bgra (with out_w, out_h)
    //   0  = timeout / desktop unchanged since last DXGI frame (zero CPU work!)
    //  -1  = fatal capture error (message in err)
    int capture(int timeout_ms, std::vector<uint8_t>& out_bgra, int& out_w, int& out_h, std::string& err);

    std::string backend_name() const;
    int source_width() const { return src_w_; }
    int source_height() const { return src_h_; }
    int target_width() const { return dst_w_; }
    int target_height() const { return dst_h_; }

private:
    struct Impl;
    Impl* impl_ = nullptr;
    int src_w_ = 0;
    int src_h_ = 0;
    int dst_w_ = 0;
    int dst_h_ = 0;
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
