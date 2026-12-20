#pragma once

#include "dxgi_capture.hpp"
#include "ring_buffer.hpp"

#include <chrono>
#include <cstring>
#include <string>
#include <vector>

namespace eh {

struct VisionPacket {
    std::string header;
    std::vector<uint8_t> payload;
};

class FoveaCrop {
    std::vector<uint8_t> overview_, detail_, wide_jpeg_, crop_jpeg_;
    std::chrono::steady_clock::time_point next_{};

public:
    bool due(std::chrono::steady_clock::time_point now) {
        if (now < next_) return false;
        constexpr auto interval = std::chrono::nanoseconds(1'000'000'000 / 24);
        next_ = now - next_ >= interval ? now + interval : next_ + interval;
        return true;
    }

    bool prepare(const CapturedFrame& frame, WicJpegEncoder& encoder, int quality, bool temporal,
                 VisionPacket& packet, std::string& error, int center_x = 512, int center_y = 288) {
        packet.header.clear();
        packet.payload.clear();
        if (frame.width != 1024 || frame.height != 576 || frame.bgra.size() != 1024 * 576 * 4) {
            error = "fusion needs a 1024x576 BGRA frame";
            return false;
        }
        if (temporal) {
            if (!encoder.encode_bgra(frame.bgra.data(), 1024, 576, quality, packet.payload, error)) return false;
            packet.header = R"({"type":"vision_offer","fmt":"jpeg","w":1024,"h":576})";
            return true;
        }
        const int left = std::clamp(center_x, 192, 832) - 192;
        const int top = std::clamp(center_y, 176, 400) - 176;
        detail_.resize(384 * 352 * 4);
        for (int row = 0; row < 352; ++row)
            std::memcpy(detail_.data() + row * 384 * 4,
                        frame.bgra.data() + ((top + row) * 1024 + left) * 4, 384 * 4);
        overview_.resize(448 * 192 * 4);
        for (int row = 0; row < 192; ++row) {
            for (int col = 0; col < 448; ++col) {
                const int begin = col * 1024 / 448, end = (col + 1) * 1024 / 448;
                auto* dst = overview_.data() + (row * 448 + col) * 4;
                int sums[3]{};
                for (int line = 0; line < 3; ++line) {
                    const auto* src = frame.bgra.data() + (row * 3 + line) * 1024 * 4;
                    for (int pixel = begin; pixel < end; ++pixel)
                        for (int channel = 0; channel < 3; ++channel)
                            sums[channel] += src[pixel * 4 + channel];
                }
                for (int channel = 0; channel < 3; ++channel)
                    dst[channel] = static_cast<uint8_t>(sums[channel] / (3 * (end - begin)));
                dst[3] = 255;
            }
        }
        if (!encoder.encode_bgra(overview_.data(), 448, 192, quality, wide_jpeg_, error) ||
            !encoder.encode_bgra(detail_.data(), 384, 352, quality, crop_jpeg_, error)) return false;
        const auto size = static_cast<uint32_t>(wide_jpeg_.size());
        packet.payload.resize(4 + wide_jpeg_.size() + crop_jpeg_.size());
        std::memcpy(packet.payload.data(), &size, 4);
        std::memcpy(packet.payload.data() + 4, wide_jpeg_.data(), wide_jpeg_.size());
        std::memcpy(packet.payload.data() + 4 + size, crop_jpeg_.data(), crop_jpeg_.size());
        packet.header = R"({"type":"frame_pair","fusion":"a1","fmt":"jpeg","w":448,"h":192,"prefetch":true})";
        return true;
    }
};

}
