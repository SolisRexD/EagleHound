#pragma once

#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <mutex>
#include <optional>
#include <vector>

namespace eh {

struct PrefetchClock {
    using Time = std::chrono::steady_clock::time_point;
    Time deadline = Time::max();
    double previous_pp = 0.0;

    void finish(double pp_ms = 0, double dec_ms = 0) {
        deadline = Time::max();
        previous_pp = dec_ms > 0 && dec_ms <= pp_ms ? pp_ms : 0.0;
    }

    void frame_ready(Time now) {
        if (previous_pp > 0)
            deadline = now + std::chrono::microseconds((int64_t)(std::min(40.0, previous_pp / 2) * 1000));
    }

    bool take(Time now) {
        if (now < deadline) return false;
        deadline = Time::max();
        return true;
    }
};

// 16x9 coarse luminance grid for fast, particle-noise-resistant motion gating.
struct GridSummary {
    static constexpr int kCols = 16;
    static constexpr int kRows = 9;
    static constexpr int kCells = kCols * kRows;
    std::array<float, kCells> luma{};
};

inline GridSummary compute_grid_bgra(const uint8_t* bgra, int w, int h) {
    GridSummary g;
    if (!bgra || w <= 0 || h <= 0) return g;
    for (int gy = 0; gy < GridSummary::kRows; ++gy) {
        const int y0 = gy * h / GridSummary::kRows;
        const int y1 = std::max(y0 + 1, (gy + 1) * h / GridSummary::kRows);
        const int y_step = std::max(1, (y1 - y0) / 8);
        for (int gx = 0; gx < GridSummary::kCols; ++gx) {
            const int x0 = gx * w / GridSummary::kCols;
            const int x1 = std::max(x0 + 1, (gx + 1) * w / GridSummary::kCols);
            const int x_step = std::max(1, (x1 - x0) / 8);
            double sum = 0.0;
            int cnt = 0;
            for (int y = y0; y < y1; y += y_step) {
                const uint8_t* row = bgra + (size_t)y * (size_t)w * 4;
                for (int x = x0; x < x1; x += x_step) {
                    const uint8_t* px = row + (size_t)x * 4;
                    // Rec.601 luma from BGRA
                    sum += 0.114 * px[0] + 0.587 * px[1] + 0.299 * px[2];
                    ++cnt;
                }
            }
            g.luma[(size_t)gy * GridSummary::kCols + gx] = cnt > 0 ? (float)(sum / cnt) : 0.0f;
        }
    }
    return g;
}

struct MotionMetric {
    int changed_blocks = 0;
    float mean_diff = 0.0f;
    float max_diff = 0.0f;
};

inline MotionMetric compare_grids(const GridSummary& a, const GridSummary& b, float block_threshold) {
    MotionMetric m;
    double sum = 0.0;
    for (int i = 0; i < GridSummary::kCells; ++i) {
        const float d = std::fabs(a.luma[i] - b.luma[i]);
        sum += d;
        if (d > m.max_diff) m.max_diff = d;
        if (d >= block_threshold) ++m.changed_blocks;
    }
    m.mean_diff = (float)(sum / GridSummary::kCells);
    return m;
}

struct CapturedFrame {
    uint64_t frame_id = 0;
    double t_sec = 0.0;
    int width = 0;
    int height = 0;
    std::vector<uint8_t> bgra;
    GridSummary grid;
    float energy_from_prev = 0.0f;  // local motion energy vs immediately preceding captured frame
};

class FrameRingBuffer {
public:
    explicit FrameRingBuffer(size_t capacity = 20) : cap_(std::max<size_t>(4, capacity)) {
        slots_.resize(cap_);
    }

    void push(CapturedFrame frame) {
        std::lock_guard<std::mutex> lk(mu_);
        if (count_ > 0) {
            const auto& prev = slots_[(head_ + cap_ - 1) % cap_];
            auto m = compare_grids(prev.grid, frame.grid, 6.0f);
            frame.energy_from_prev = m.mean_diff + 0.25f * m.max_diff;
        }
        slots_[head_] = std::move(frame);
        head_ = (head_ + 1) % cap_;
        if (count_ < cap_) ++count_;
    }

    bool empty() const {
        std::lock_guard<std::mutex> lk(mu_);
        return count_ == 0;
    }

    // Selects [frame_a, frame_b] where frame_b is the latest frame and frame_a is the highest-motion
    // (or temporally closest) partner frame in [t_now - max_delta_s, t_now - min_delta_s].
    bool pick_pair(double min_delta_s, double max_delta_s, CapturedFrame& out_a, CapturedFrame& out_b) const {
        std::lock_guard<std::mutex> lk(mu_);
        if (count_ == 0) return false;
        const size_t latest_idx = (head_ + cap_ - 1) % cap_;
        const CapturedFrame& latest = slots_[latest_idx];
        out_b = latest;

        if (count_ == 1) {
            out_a = latest;
            return true;
        }

        const double target_mid = 0.5 * (min_delta_s + max_delta_s);
        size_t best_idx = latest_idx;
        double best_score = -1e9;
        bool found_in_window = false;

        for (size_t k = 1; k < count_; ++k) {
            const size_t idx = (head_ + cap_ - 1 - k) % cap_;
            const CapturedFrame& cand = slots_[idx];
            if (cand.width != latest.width || cand.height != latest.height) continue;
            const double dt = latest.t_sec - cand.t_sec;
            if (dt >= min_delta_s && dt <= max_delta_s) {
                found_in_window = true;
                auto m = compare_grids(cand.grid, latest.grid, 8.0f);
                // Prefer high transient motion energy (captures 60ms nail slash / hit flash) near target delta.
                const double score = (double)cand.energy_from_prev * 2.0 + (double)m.max_diff * 0.5 -
                                     std::fabs(dt - target_mid) * 5.0;
                if (score > best_score) {
                    best_score = score;
                    best_idx = idx;
                }
            }
        }

        if (!found_in_window) {
            // Fallback to the closest available older frame matching resolution.
            double best_dt_err = 1e9;
            for (size_t k = 1; k < count_; ++k) {
                const size_t idx = (head_ + cap_ - 1 - k) % cap_;
                const CapturedFrame& cand = slots_[idx];
                if (cand.width != latest.width || cand.height != latest.height) continue;
                const double err = std::fabs((latest.t_sec - cand.t_sec) - target_mid);
                if (err < best_dt_err) {
                    best_dt_err = err;
                    best_idx = idx;
                }
            }
        }

        out_a = slots_[best_idx];
        return true;
    }

private:
    size_t cap_;
    std::vector<CapturedFrame> slots_;
    size_t head_ = 0;
    size_t count_ = 0;
    mutable std::mutex mu_;
};

}  // namespace eh
