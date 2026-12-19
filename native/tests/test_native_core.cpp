#include "json_util.hpp"
#include "memory.hpp"
#include "profile.hpp"
#include "ring_buffer.hpp"

#include <cassert>
#include <cmath>
#include <iostream>

int main() {
    // 1. JSON helpers (UTF-8 + escapes + nested object)
    {
        const std::string s = R"({"type":"turn_finished","metrics":{"finish":"stop","pp_ms":52.5,"gen":80},"text":"小骑士\"挥砍\""})";
        assert(eh::json::get_string(s, "type").value() == "turn_finished");
        assert(eh::json::get_string(s, "text").value() == "小骑士\"挥砍\"");
        auto m = eh::json::find_field_raw(s, "metrics");
        assert(m.has_value());
        assert(eh::json::get_string(*m, "finish").value() == "stop");
        assert(std::fabs(eh::json::get_double(*m, "pp_ms").value() - 52.5) < 1e-6);
        assert(eh::json::get_int(*m, "gen").value() == 80);
    }

    // 2. Profile loader (Hollow Knight & Desktop General)
    {
        eh::Profile p;
        std::string err;
        assert(eh::load_profile("profiles/hollow_knight", p, err));
        assert(p.name == "hollow_knight");
        assert(p.capture.pair_mode == true);
        assert(p.capture.max_side == 672);
        assert(p.inference.temperature > 0.0f);
        assert(p.system_manual.find("空洞骑士") != std::string::npos);

        eh::Profile d;
        assert(eh::load_profile("profiles/desktop_general", d, err));
        assert(d.name == "desktop_general");
        assert(d.system_manual.find("桌面") != std::string::npos);
    }

    // 3. Grid motion gating + RingBuffer temporal pair picker (peak motion selection!)
    {
        eh::FrameRingBuffer ring(10);
        auto make_frame = [](uint64_t id, double t, uint8_t bg, int flash_blocks) {
            eh::CapturedFrame f;
            f.frame_id = id;
            f.t_sec = t;
            f.width = 64;
            f.height = 36;
            f.bgra.assign((size_t)(f.width * f.height * 4), bg);
            // Put high-contrast flash in top-left flash_blocks
            for (int y = 0; y < 4 * flash_blocks && y < f.height; ++y) {
                for (int x = 0; x < 16; ++x) {
                    size_t idx = ((size_t)y * f.width + x) * 4;
                    f.bgra[idx] = f.bgra[idx + 1] = f.bgra[idx + 2] = 250;
                }
            }
            f.grid = eh::compute_grid_bgra(f.bgra.data(), f.width, f.height);
            return f;
        };

        ring.push(make_frame(1, 0.00, 20, 0));
        ring.push(make_frame(2, 0.04, 20, 0));
        ring.push(make_frame(3, 0.08, 20, 4));  // transient nail slash peak!
        ring.push(make_frame(4, 0.12, 20, 0));
        ring.push(make_frame(5, 0.16, 20, 0));  // latest frame

        eh::CapturedFrame fa, fb;
        assert(ring.pick_pair(0.05, 0.14, fa, fb));
        assert(fb.frame_id == 5);
        assert(fa.frame_id == 3);  // MUST pick the transient slash peak frame!
    }

    // 4. RollingMemory preserves user directives & milestones across idle frames
    {
        eh::RollingMemory mem;
        mem.add_user_directive("请重点关注左上角血量与Boss前摇");
        mem.record_turn(eh::parse_observer_reply(
            R"({"summary":"小骑士进入德特茅斯广场","key_event":"进入德特茅斯","changed":true})"));
        for (int i = 0; i < 10; ++i) {
            mem.record_turn(eh::parse_observer_reply(
                R"({"summary":"主菜单保持静止","key_event":"菜单选择","changed":false})"));
        }
        const std::string rendered = mem.render(800);
        assert(rendered.find("请重点关注左上角血量与Boss前摇") != std::string::npos);
        assert(rendered.find("进入德特茅斯") != std::string::npos);
        assert(rendered.find("菜单选择") == std::string::npos);  // changed=false key_event ignored!
    }

    std::cout << "ALL NATIVE CORE UNIT TESTS PASSED!\n";
    return 0;
}
