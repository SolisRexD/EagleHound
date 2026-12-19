#include "input_controller.hpp"
#include "json_util.hpp"
#include "memory.hpp"
#include "profile.hpp"
#include "ring_buffer.hpp"

#include <cassert>
#include <cmath>
#include <iostream>
#include <thread>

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

    // 2. Profile loader (all 4 profiles: observe + control + custom schema + keymap)
    {
        eh::Profile p;
        std::string err;
        assert(eh::load_profile("profiles/hollow_knight", p, err));
        assert(p.name == "hollow_knight" && p.mode == "observe");
        assert(p.capture.pair_mode == true && p.capture.prefetch == true);
        assert(p.capture.fast_max_side == 480 && p.capture.max_side == 896 && p.capture.detail_max_side == 1024);
        assert(p.system_manual.find("严禁盲猜地名") != std::string::npos);

        eh::Profile play;
        assert(eh::load_profile("profiles/hollow_knight_play", play, err));
        assert(play.name == "hollow_knight_play" && play.mode == "control");
        assert(play.focus_guard == "Hollow Knight");
        assert(play.keymap.at("jump") == "z" && play.keymap.at("attack") == "x");

        eh::Profile dc;
        assert(eh::load_profile("profiles/desktop_control", dc, err));
        assert(dc.name == "desktop_control" && dc.mode == "control");
        assert(!dc.grammar_json.empty() && dc.grammar_json.find("mouse") != std::string::npos);

        eh::Profile dg;
        assert(eh::load_profile("profiles/desktop_general", dg, err));
        assert(dg.name == "desktop_general");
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
        ring.push(make_frame(3, 0.08, 20, 4));
        ring.push(make_frame(4, 0.12, 20, 0));
        ring.push(make_frame(5, 0.16, 20, 0));

        eh::CapturedFrame fa, fb;
        assert(ring.pick_pair(0.05, 0.14, fa, fb));
        assert(fb.frame_id == 5 && fa.frame_id == 3);
    }

    // 4. RollingMemory preserves user directives, sticky control goal, & milestones across idle frames
    {
        eh::RollingMemory mem;
        mem.add_user_directive("请重点关注左上角血量与Boss前摇");
        mem.record_turn(eh::parse_observer_reply(
            R"({"goal":"向右探索并找长椅","step":"跳上岩石平台","hold":["right"],"tap":["jump"],"ms":200,"view":"fast"})"));
        mem.record_turn(eh::parse_observer_reply(
            R"({"summary":"主菜单保持静止","key_event":"菜单选择","changed":false})"));
        const std::string rendered = mem.render(800);
        assert(rendered.find("请重点关注左上角血量与Boss前摇") != std::string::npos);
        assert(rendered.find("向右探索并找长椅") != std::string::npos);
        assert(rendered.find("菜单选择") == std::string::npos);
    }

    // 5. InputController action parsing (keyboard + chords + Unicode + mouse + gamepad) & dry-run lease safety
    {
        const auto cmd = eh::InputController::parse_action_json(
            R"({"goal":"战斗","step":"跳劈","hold":["right"],"tap":["jump","ctrl+c"],"ms":180,"type":"你好世界","mouse":{"x":0.5,"y":0.25,"click":"left","scroll_y":-3},"gamepad":{"lx":0.8,"ly":-0.2,"rt":1.0,"buttons":["a","x"]}})");
        assert(cmd.hold_keys.size() == 1 && cmd.hold_keys[0] == "right");
        assert(cmd.tap_keys.size() == 2 && cmd.tap_keys[1] == "ctrl+c");
        assert(cmd.lease_ms == 180);
        assert(cmd.type_text == "你好世界");
        assert(cmd.mouse.has_move_abs && std::fabs(cmd.mouse.x - 0.5) < 1e-6 && cmd.mouse.click == "left" && cmd.mouse.scroll_y == -3);
        assert(cmd.gamepad.active && std::fabs(cmd.gamepad.lx - 0.8f) < 1e-5 && cmd.gamepad.buttons.size() == 2);

        eh::InputController ctrl;
        eh::InputSafetyConfig scfg;
        scfg.dry_run = true;
        std::string status;
        assert(ctrl.init(scfg, {{"jump", "z"}, {"attack", "x"}}, {0, 0, 2560, 1440}, status));
        ctrl.apply(cmd);
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
        ctrl.release_all();
        ctrl.shutdown();
    }

    std::cout << "ALL NATIVE CORE UNIT TESTS PASSED!\n";
    return 0;
}
