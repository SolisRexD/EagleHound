#ifdef NDEBUG
#undef NDEBUG
#endif

#include "async_brain.hpp"
#include "input_controller.hpp"
#include "json_util.hpp"
#include "memory.hpp"
#include "profile.hpp"
#include "ring_buffer.hpp"
#include "session_policy.hpp"
#include "vision_stream.hpp"
#include "window_target.hpp"

#include <cassert>
#include <cmath>
#include <iostream>
#include <thread>

int main() {
    {
        eh::VisionStream vision;
        std::string error;
        assert(vision.configure("b", R"({"capabilities":["evict_actions","vision_b236"]})", error));
        assert(vision.tokens() == 236 && !vision.fallback);
        const auto first = R"({"fusion":"b","vis_tokens":236,"history_rows":16,"history_frames":0,"packet_bytes":966656,"pts_ms":0,"encode_ms":5,"compress_ms":1.5,"xfer_ms":0.1,"transport":"pinned","source_seq":1,"completed":1})";
        assert(vision.receipt(first, 1));
        assert(!vision.receipt(first, 2));
        assert(vision.receipt(R"({"fusion":"b","vis_tokens":236,"history_rows":16,"history_frames":1,"packet_bytes":966656,"pts_ms":160,"encode_ms":5,"compress_ms":1.5,"xfer_ms":0,"transport":"local","source_seq":5,"completed":4})", 1.25));
        assert(vision.window.vit_hz == 12);
        eh::VisionStream fallback;
        assert(fallback.configure("b", R"({"capabilities":[]})", error));
        assert(fallback.tokens() == 224 && fallback.fallback);
        assert(!fallback.receipt(first, 1));
        assert(fallback.receipt(R"({"fusion":"a2","vis_tokens":224,"source_seq":1,"completed":1,"encode_ms":2})", 1));
        assert(!fallback.configure("a2", R"({"capabilities":["vision_b236"]})", error));
    }
    {
        eh::InferenceConfig cfg;
        eh::SessionPolicy policy;
        std::string error;
        assert(cfg.memory_write_hz == 3.0 && cfg.vision_keep == 32);
        assert(policy.configure(cfg, R"({"root_len":420})", error));
        assert(!policy.evict && policy.context == 32768 && policy.watermark == 28000);
        assert(policy.configure(cfg, R"({"root_len":420,"context_tokens":65536,"capabilities":["evict_vision"]})", error));
        assert(policy.evict && policy.watermark == 56000);
        assert(eh::set_session_option(cfg, "context_tokens", "32768", error));
        assert(eh::set_session_option(cfg, "memory_write_hz", "2.5", error));
        assert(cfg.memory_write_hz == 2.5);
        assert(!eh::set_session_option(cfg, "memory_write_hz", "nan", error));
        assert(!eh::set_session_option(cfg, "memory_write_hz", "-1", error));
        assert(!eh::set_session_option(cfg, "vision_keep", "0", error));
        assert(!eh::set_session_option(cfg, "max_new", "32tokens", error));
        assert(!eh::set_session_option(cfg, "reset_mode", "silent", error));
        assert(policy.configure(cfg, R"({"root_len":420,"context_tokens":65536,"capabilities":{"evict_vision":true}})", error));
        assert(policy.evict && policy.watermark == 28000);
        assert(eh::set_session_option(cfg, "vision_eviction", "on", error));
        assert(!policy.configure(cfg, R"({"root_len":420,"capabilities":[]})", error));
        assert(policy.configure(cfg, R"({"root_len":420})", error) && policy.evict);
        cfg.token_watermark = 34000;
        assert(!policy.configure(cfg, R"({"root_len":420})", error));
        cfg.token_watermark = 0;
        assert(policy.configure(cfg, R"({"root_len":420})", error));
        const auto output = policy.step_tokens(144, "off");
        const auto plan = policy.step_tokens(320, "low");
        const auto input = policy.visual_tokens(1024, 576) + 64;
        assert(input == 640 && policy.visual_tokens(673, 385) == 22 * 13);
        assert(policy.set_position(28000 - input - output - 1));
        assert(policy.fits(input + output) && !policy.fits(input + plan));
        assert(!policy.fits(input + output + 1));
        policy.reserve(input, output);
        assert(!policy.fits(1));
        assert(policy.confirm_input(27600, output));
        assert(policy.finish(27610, 90) && policy.used == 27700);
        assert(!policy.confirm_input(32700, output));
        assert(!policy.finish(32700, 100));
        assert(!policy.set_position(410));
        assert(policy.set_position(600));
        policy.reserve(100, output);
        assert(policy.finish(0, -1) && policy.used == 700 + output);
        assert(policy.confirm_input(800, output));
        assert(policy.finish(27800, -1) && policy.used == 27800 + output);
        assert(!policy.fits(1));
    }
    {
        eh::InferenceConfig cfg;
        eh::SessionPolicy policy;
        std::string error;
        assert(!eh::set_session_option(cfg, "action_keep", "-1", error));
        assert(!eh::set_session_option(cfg, "action_keep", "4.5", error));
        assert(eh::set_session_option(cfg, "action_keep", "6", error));
        assert(policy.configure(cfg, R"({"root_len":100,"capabilities":["evict_vision"]})", error));
        assert(policy.evict && policy.action_keep == 0);
        const auto ready = R"({"root_len":100,"capabilities":["evict_vision","evict_actions"]})";
        assert(policy.configure(cfg, ready, error) && policy.action_keep == 6);
        cfg.vision_eviction = "off";
        assert(policy.configure(cfg, ready, error) && !policy.evict && !policy.action_keep);
        cfg.vision_eviction = "auto";
        assert(eh::set_session_option(cfg, "action_keep", "0", error));
        assert(policy.configure(cfg, ready, error) && !policy.action_keep);
        assert(!policy.is_action(R"({"summary":"waiting"})"));
        assert(!policy.is_action(R"({"m":"R","j":1})"));
        assert(!policy.is_action(R"({"tap":["space"])"));
        assert(!policy.is_action(R"({"tap":["space"]} extra)"));
        assert(policy.is_action(R"({"m":"R","j":0,"a":"N"})"));
        assert(policy.is_action(R"({"hold":[],"tap":[]})"));
        assert(!policy.is_action(R"({"yaw":0.5})"));
        assert(policy.is_action(R"({"yaw":0.5,"pitch":0})"));
        assert(!policy.is_action(R"({"tap":"wrong type"})"));
        assert(!policy.is_action(R"({"tap":[],"summary":"text"})"));
        assert(!policy.is_action(R"({"m":"R","j":1,"a":"N","key_event":"save"})"));
        const auto first = eh::InputController::parse_action_json(R"({"hold":["w","d"],"type":"secret"})");
        const auto second = eh::InputController::parse_action_json(R"({"hold":["d","w"],"type":"private"})");
        assert(policy.action_label(first) == policy.action_label(second));
        assert(policy.action_label(first).find("secret") == std::string::npos);
        assert(first.type_text == "secret");
    }
    {
        eh::RollingMemory memory;
        assert(memory.record_action("left", 0).empty());
        assert(memory.record_action("left", 0.3).empty());
        assert(memory.record_action("right", 0.5) == "[Action change: left -> right]\n");
        assert(memory.record_action("jump", 0.6).empty());
        assert(memory.record_action("right", 1.1).empty());
        assert(memory.record_action("jump", 1.5) == "[Action change: right -> jump]\n");
        for (int index = 0; index < 1000; ++index)
            assert(memory.record_action("jump", 2.0 + index / 3.0).empty());
        assert(!memory.record_action("release", 401).empty());
        assert(!memory.record_action("pause", 402).empty());
        const auto summary = memory.render(800);
        assert(summary.find("left -> right") == std::string::npos);
        assert(summary.find("release -> pause") < summary.find("jump -> release"));
        assert(memory.render_anchors(200).find("release -> pause") != std::string::npos);
        assert(memory.add_user_directive("save this"));
        assert(memory.add_landmark("blue rock"));
        const auto short_summary = memory.render(200);
        assert(eh::utf8_codepoints(short_summary).size() <= 200);
        assert(short_summary.find("save this") != std::string::npos);
        assert(short_summary.find("blue rock") != std::string::npos);
    }
    {
        eh::MemoryWriteClock clock(3.0), transient(0);
        int writes = 0;
        for (int tick = 0; tick < 60; ++tick) {
            if (clock.sample(tick / 20.0)) ++writes;
            assert(!transient.sample(tick / 20.0));
        }
        assert(writes == 9);
        assert(clock.sample(90.0) && !clock.sample(90.01));
    }
    {
        eh::RollingMemory memory;
        for (int index = 0; index < 8; ++index)
            memory.add_user_directive(std::to_string(index) + std::string(160, 'x'));
        assert(memory.add_user_directive("守住南门"));
        assert(memory.record_turn(eh::parse_observer_reply(R"({"key_event":"河畔木桥","changed":true})")));
        assert(!memory.record_turn(eh::parse_observer_reply(R"({"key_event":"静态误报","changed":false})")));
        assert(memory.record_turn(eh::parse_observer_reply(R"({"landmark":"红色灯塔"})")));
        for (int index = 0; index < 24; ++index) {
            eh::ParsedReply reply;
            reply.goal = std::to_string(index);
            reply.summary = std::string(200, 'x');
            reply.changed = true;
            memory.record_turn(reply);
        }
        for (const auto& summary : {memory.render(200), memory.render_anchors(200)}) {
            assert(eh::utf8_codepoints(summary).size() <= 200);
            assert(summary.find("守住南门") != std::string::npos);
            assert(summary.find("红色灯塔") != std::string::npos);
            assert(summary.find("河畔木桥") != std::string::npos);
            assert(summary.find("静态误报") == std::string::npos);
        }
    }
    {
        using namespace std::chrono_literals;
        eh::PrefetchClock clock;
        const auto now = eh::PrefetchClock::Time{};
        clock.frame_ready(now);
        assert(!clock.take(now + 1s));
        clock.finish(44, 14);
        clock.frame_ready(now);
        assert(!clock.take(now + 21ms));
        assert(clock.take(now + 22ms));
        assert(!clock.take(now + 24ms));
        clock.finish(45, 120);
        clock.frame_ready(now);
        assert(!clock.take(now + 1s));
        clock.finish(650, 14);
        clock.frame_ready(now);
        assert(clock.take(now + 40ms));
        clock.frame_ready(now);
        clock.finish();
        assert(!clock.take(now + 1s));
    }
    {
        using namespace eh::window;
        assert(!valid_title("") && !valid_title("  \t") && !valid_title("--live-input"));
        assert(valid_title("空洞骑士"));
        assert(!mode_error("", true, 0, 0));
        assert(!mode_error("空洞骑士", false, 0, 0));
        assert(mode_error("空洞骑士", true, 0, 0));
        assert(mode_error("空洞骑士", false, -100, 0));
        assert(mode_error("空洞骑士", false, 0, 1));

        Selection target{L"空洞 knight"};
        target.consider(HWND_BOTTOM, L"Other app");
        assert(!target.handle && !target.ambiguous);
        target.consider(HWND_BOTTOM, L"测试 - 空洞 KNIGHT 2");
        assert(target.handle == HWND_BOTTOM && !target.ambiguous);
        target.consider(HWND_TOPMOST, L"空洞 Knight");
        assert(!target.handle && target.ambiguous);
        assert(!Selection{L""}.matches(L"anything"));

        const RECT frame{-550, -100, 250, 500};
        const RECT client{-545, -65, 245, 495};
        const auto crop = client_crop(frame, client, 800, 600);
        const Crop expected{5, 35, 790, 560};
        assert(crop == expected);
        assert(client_crop({50, 100, 850, 700}, {55, 135, 845, 695}, 800, 600) == crop);
        assert(client_crop(frame, {-545, -60, 245, 495}, 800, 600) != crop);
        assert(!client_crop(frame, client, 799, 600));
        assert(!client_crop(frame, client, 800, 601));
        assert(!client_crop(frame, {-551, -65, 245, 495}, 800, 600));
        assert(!client_crop(frame, {-545, -65, 245, 501}, 800, 600));
        assert(!client_crop(frame, {10, 10, 10, 30}, 800, 600));
        const Crop borderless{0, 0, 800, 600};
        assert(client_crop(frame, frame, 800, 600) == borderless);
    }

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
        assert(p.inference.memory_write_hz == 3 && p.inference.vision_eviction == "auto");
        eh::Profile dual;
        assert(eh::load_profile("profiles/hollow_knight_dual", dual, err));
        assert(dual.inference.action_keep == 6 && !p.inference.action_keep);
        assert(dual.inference.token_watermark == 0 && dual.inference.reset_mode == "compact");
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
        auto detail = make_frame(6, 0.20, 20, 0);
        detail.width = 128;
        detail.bgra.resize(128 * 36 * 4, 20);
        ring.push(std::move(detail));
        assert(ring.pick_pair(0.05, 0.14, fa, fb));
        assert(fa.frame_id == 6 && fb.frame_id == 6 && fa.width == fb.width);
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

    // 6. MPC receding-horizon seq parsing + keep + macro execution + preemption in dry-run
    {
        const auto mpc = eh::InputController::parse_action_json(
            R"({"plan":["先向左到左悬台下方","大跳上左悬台","右大跳上高台"],"seq":[{"hold":["left"],"ms":200},{"hold":["left"],"tap":["jump_high"],"ms":280},{"hold":["right"],"tap":["jump_high"],"ms":300}],"keep":false,"view":"normal"})");
        assert(mpc.seq.size() == 3);
        assert(mpc.seq[0].hold_keys.size() == 1 && mpc.seq[0].hold_keys[0] == "left" && mpc.seq[0].duration_ms == 200);
        assert(mpc.seq[1].tap_keys.size() == 1 && mpc.seq[1].tap_keys[0] == "jump_high" && mpc.seq[1].duration_ms == 280);
        assert(mpc.seq[2].hold_keys[0] == "right");

        eh::RollingMemory mem;
        mem.record_turn(eh::parse_observer_reply(
            R"({"plan":["先向左到左悬台下方","大跳上左悬台","右大跳上高台"],"step":"向左助跑","view":"normal"})"));
        const std::string hint = mem.render_plan_hint();
        assert(hint.find("1.先向左到左悬台下方") != std::string::npos);
        assert(hint.find("2.大跳上左悬台") != std::string::npos);
        const std::string comp = mem.render(800);
        assert(comp.find("当前多步路线计划") != std::string::npos);

        eh::InputController ctrl;
        eh::InputSafetyConfig scfg;
        scfg.dry_run = true;
        std::string status;
        std::map<std::string, eh::MacroDef> macros;
        macros["jump_high"] = {{"jump"}, 280};
        macros["pogo"] = {{"down", "attack"}, 110};
        assert(ctrl.init(scfg, {{"left", "left"}, {"right", "right"}, {"down", "down"}, {"jump", "z"}, {"attack", "x"}},
                         {0, 0, 1920, 1080}, status, macros));
        ctrl.apply(mpc);
        assert(ctrl.is_active_move_intent());
        assert(ctrl.queued_steps() == 3);

        // Keep does not preempt running queue
        const auto keep_cmd = eh::InputController::parse_action_json(R"({"keep":true})");
        assert(keep_cmd.keep_queue);
        ctrl.apply(keep_cmd);
        assert(ctrl.queued_steps() == 3);

        // New urgent action preempts immediately (<1ms) - test compact string command syntax too!
        const auto urgent = eh::InputController::parse_action_json(R"({"seq":["A:90","L:200","R+JH:280","PG:110"],"v":"f"})");
        assert(urgent.seq.size() == 4);
        assert(urgent.seq[0].tap_keys.size() == 1 && urgent.seq[0].tap_keys[0] == "attack" && urgent.seq[0].duration_ms == 90);
        assert(urgent.seq[1].hold_keys.size() == 1 && urgent.seq[1].hold_keys[0] == "left" && urgent.seq[1].duration_ms == 200);
        assert(urgent.seq[2].hold_keys[0] == "right" && urgent.seq[2].tap_keys[0] == "jump_high" && urgent.seq[2].duration_ms == 280);
        assert(urgent.seq[3].tap_keys[0] == "pogo" && urgent.seq[3].duration_ms == 110);
        ctrl.apply(urgent);
        assert(ctrl.queued_steps() == 4);
        ctrl.release_all();
        ctrl.shutdown();
    }

    // 7. Closed-loop Latch mode + proprioception + AsyncBrain base64 & chat content parsing
    {
        const auto l1 = eh::InputController::parse_action_json(R"({"m":"R","j":1,"a":"A"})");
        assert(l1.latch_mode && l1.latch_move == "R" && l1.latch_jump == 1 && l1.latch_act == "A");
        const auto l2 = eh::InputController::parse_action_json(R"({"m":"S","j":0,"a":"N"})");
        assert(l2.latch_mode && l2.latch_move == "S" && l2.latch_jump == 0 && l2.latch_act == "N");

        eh::InputController ctrl;
        eh::InputSafetyConfig scfg;
        scfg.dry_run = true;
        std::string status;
        assert(ctrl.init(scfg, {{"left", "left"}, {"right", "right"}, {"jump", "z"}, {"attack", "x"}},
                         {0, 0, 1920, 1080}, status));
        ctrl.apply(l1);
        assert(ctrl.is_active_move_intent());
        const std::string held = ctrl.describe_held_state();
        assert(held.find("R") != std::string::npos && held.find("JUMP") != std::string::npos);
        ctrl.apply(l2);
        assert(!ctrl.is_active_move_intent());
        assert(ctrl.describe_held_state() == "IDLE");
        ctrl.shutdown();

        const uint8_t raw[3] = {'H', 'i', '!'};
        assert(eh::AsyncBrain::base64_encode(raw, 3) == "SGkh");
        const std::string resp = R"({"choices":[{"message":{"content":"向右走(m=R)到井口正上方立刻停步(m=S)下落"}}]})";
        assert(eh::AsyncBrain::extract_chat_content(resp) == "向右走(m=R)到井口正上方立刻停步(m=S)下落");
    }

    // 8. Mouse hold latch, calibrated rx/ry micro-step aim, yaw/pitch continuous scan & 4 new profiles
    {
        // Load all 4 new profiles and verify [mouse] calibration & lease parsing
        eh::Profile p_bili, p_mc, p_cs, p_go;
        std::string err;
        assert(eh::load_profile("profiles/bilibili_watch", p_bili, err));
        assert(p_bili.mode == "control" && p_bili.mouse.drag_step_ms == 160 && p_bili.default_lease_ms == 400);

        assert(eh::load_profile("profiles/minecraft_nav", p_mc, err));
        assert(p_mc.mode == "control" && p_mc.mouse.counts_per_screen_x == 1200.0 &&
               p_mc.mouse.yaw_counts_per_sec == 750.0 && p_mc.default_lease_ms == 600);

        assert(eh::load_profile("profiles/cs_range", p_cs, err));
        assert(p_cs.mode == "control" && p_cs.mouse.counts_per_screen_x == 1400.0 &&
               p_cs.mouse.smooth_step_ms == 22 && p_cs.capture.min_changed_blocks == 0);

        assert(eh::load_profile("profiles/go_board", p_go, err));
        assert(p_go.mode == "control" && p_go.capture.max_side == 1280 && !p_go.capture.pair_mode);

        // Parse top-level MC/CS compact mouse JSON (rx/ry, yaw/pitch, mb latch)
        const auto mc_cmd = eh::InputController::parse_action_json(
            R"({"step":"挖橡木","hold":["w"],"tap":[],"rx":0.25,"ry":-0.1,"yaw":0.5,"pitch":0.0,"mb":"L","click":"","view":"normal"})");
        assert(mc_cmd.mouse.has_aim_norm && std::abs(mc_cmd.mouse.rx - 0.25) < 1e-6 && std::abs(mc_cmd.mouse.ry + 0.1) < 1e-6);
        assert(mc_cmd.mouse.has_look_rate && std::abs(mc_cmd.mouse.yaw_rate - 0.5f) < 1e-5f);
        assert(mc_cmd.mouse.has_hold_buttons && mc_cmd.mouse.hold_buttons.size() == 1 && mc_cmd.mouse.hold_buttons[0] == "left");

        // Parse nested mouse hold + smooth drag
        const auto bili_cmd = eh::InputController::parse_action_json(
            R"({"summary":"拖进度条","tap":[],"mouse":{"x":0.2,"y":0.92,"click":"","drag_button":"left","drag_x":0.55,"drag_y":0.92,"scroll_y":0},"view":"normal"})");
        assert(bili_cmd.mouse.has_move_abs && bili_cmd.mouse.drag_button == "left" && std::abs(bili_cmd.mouse.drag_x - 0.55) < 1e-6);

        // Auto-normalize Qwen4-VL native [0, 1000] coordinates (and preserve raw pixels > 1000 for bounds division)
        const auto qwen_grid = eh::InputController::parse_action_json(
            R"({"mouse":{"x":540,"y":72,"click":"left","drag_button":"left","drag_x":765,"drag_y":280,"scroll_y":0}})");
        assert(qwen_grid.mouse.has_move_abs);
        assert(std::abs(qwen_grid.mouse.x - 0.54) < 1e-6 && std::abs(qwen_grid.mouse.y - 0.072) < 1e-6);
        assert(std::abs(qwen_grid.mouse.drag_x - 0.765) < 1e-6 && std::abs(qwen_grid.mouse.drag_y - 0.28) < 1e-6);

        const auto qwen_edge = eh::InputController::parse_action_json(
            R"({"mouse":{"x":0,"y":500,"click":"left","scroll_y":0}})");
        assert(std::abs(qwen_edge.mouse.x - 0.0) < 1e-6 && std::abs(qwen_edge.mouse.y - 0.5) < 1e-6);

        const auto raw_px = eh::InputController::parse_action_json(
            R"({"mouse":{"x":1280,"y":720,"click":"left","scroll_y":0}})");
        assert(std::abs(raw_px.mouse.x - 1280.0) < 1e-6 && std::abs(raw_px.mouse.y - 720.0) < 1e-6);

        // Verify InputController dry-run latch + yaw_rate + release + calibrate_sweep
        eh::InputController ctrl;
        eh::InputSafetyConfig scfg;
        scfg.dry_run = true;
        scfg.default_lease_ms = p_mc.default_lease_ms;
        std::string status;
        assert(ctrl.init(scfg, p_mc.keymap, {0, 0, 1920, 1080}, status, p_mc.macros, p_mc.mouse));
        ctrl.apply(mc_cmd);
        assert(ctrl.is_active_move_intent());
        const std::string held = ctrl.describe_held_state();
        assert(held.find("LMB") != std::string::npos && held.find("YAW+") != std::string::npos);

        const auto stop_cmd = eh::InputController::parse_action_json(
            R"({"hold":[],"tap":[],"rx":0,"ry":0,"yaw":0,"pitch":0,"mb":"N","click":""})");
        ctrl.apply(stop_cmd);
        assert(!ctrl.is_active_move_intent());
        assert(ctrl.describe_held_state() == "IDLE");
        ctrl.calibrate_sweep(120, 0, 20);
        ctrl.shutdown();
    }

    std::cout << "ALL NATIVE CORE UNIT TESTS PASSED!\n";
    return 0;
}
