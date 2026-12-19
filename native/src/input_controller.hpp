#pragma once

#include <atomic>
#include <chrono>
#include <cstdint>
#include <map>
#include <mutex>
#include <optional>
#include <set>
#include <string>
#include <thread>
#include <vector>

namespace eh {

// Normalized screen region corresponding to the captured source (physical pixels on virtual desktop).
struct CaptureBounds {
    int left = 0;
    int top = 0;
    int width = 1920;
    int height = 1080;
};

// Sensitivity & smoothing calibration for FPS / 3D first-person games (Minecraft, CS2) and timeline drags.
struct MouseCalib {
    double counts_per_screen_x = 1200.0;  // raw mouse counts to turn across 1 full screen width (horizontal FOV)
    double counts_per_screen_y = 675.0;   // raw mouse counts to pitch across 1 full screen height (vertical FOV)
    double yaw_counts_per_sec = 900.0;    // continuous horizontal scan counts/sec at yaw = 1.0
    double pitch_counts_per_sec = 550.0;  // continuous vertical scan counts/sec at pitch = 1.0
    int smooth_step_ms = 24;              // micro-step interpolation duration for relative aim flicks
    int drag_step_ms = 120;               // smooth interpolation duration for absolute drags
};

struct MouseAction {
    bool has_move_abs = false;
    double x = 0.5;   // [0.0, 1.0] normalized within CaptureBounds
    double y = 0.5;
    bool has_move_rel = false;
    int dx = 0;       // raw relative counts (smoothly micro-stepped in worker_loop)
    int dy = 0;
    bool has_aim_norm = false;
    double rx = 0.0;  // normalized screen-width offset [-0.5, 0.5] -> scaled by MouseCalib::counts_per_screen_x
    double ry = 0.0;  // normalized screen-height offset [-0.5, 0.5] -> scaled by MouseCalib::counts_per_screen_y
    int smooth_ms = 0;  // 0 = use MouseCalib::smooth_step_ms
    bool has_look_rate = false;
    float yaw_rate = 0.0f;    // [-1.0, 1.0] continuous horizontal look velocity (OVON/MC/CS scan)
    float pitch_rate = 0.0f;  // [-1.0, 1.0] continuous vertical look velocity
    bool has_hold_buttons = false;
    std::vector<std::string> hold_buttons;  // "left", "right", "middle" kept held continuously via 1ms latch
    std::string click;         // "", "left", "right", "middle", "double_left", "x1", "x2"
    std::string drag_button;   // optional smooth drag from (x,y) to (drag_x, drag_y)
    double drag_x = 0.5;
    double drag_y = 0.5;
    int scroll_y = 0;          // positive = scroll up, negative = scroll down (in notches)
    int scroll_x = 0;
};

struct GamepadState {
    bool active = false;
    float lx = 0.0f;  // [-1.0, 1.0] left stick X
    float ly = 0.0f;  // [-1.0, 1.0] left stick Y (positive = up)
    float rx = 0.0f;  // [-1.0, 1.0] right stick X
    float ry = 0.0f;  // [-1.0, 1.0] right stick Y
    float lt = 0.0f;  // [0.0, 1.0] left trigger
    float rt = 0.0f;  // [0.0, 1.0] right trigger
    std::vector<std::string> buttons;  // "a","b","x","y","lb","rb","ls","rs","start","back","up","down","left","right"
};

// Configurable duration-aware action macro (e.g. jump_high = "jump:280", pogo = "down+attack:110")
struct MacroDef {
    std::vector<std::string> keys;  // logical or physical keys pressed simultaneously
    int hold_ms = 65;               // hold duration in ms
};

// One timed segment inside a receding-horizon MPC action sequence ("seq").
struct ActionStep {
    std::vector<std::string> hold_keys;
    std::vector<std::string> tap_keys;
    int tap_ms = 65;
    int duration_ms = 240;
    std::string type_text;
    MouseAction mouse;
    GamepadState gamepad;
};

// Unified action command parsed from model JSON (works for games, desktop automation, and virtual gamepad).
struct ActionCommand {
    std::vector<std::string> hold_keys;   // logical or physical keys kept held seamlessly while renewed
    std::vector<std::string> tap_keys;    // keys/macros/chords tapped once (e.g. "jump_high", "pogo", "ctrl+c")
    int tap_ms = 65;                      // default tap duration in ms
    int lease_ms = 280;                   // dead-man watchdog timeout in ms (single-step mode)
    std::string type_text;                // UTF-8 text typed via KEYEVENTF_UNICODE (works with Chinese & English)
    MouseAction mouse;
    GamepadState gamepad;
    // Receding-horizon MPC action chunking:
    bool keep_queue = false;              // true = keep executing remaining queued seq steps without preemption
    std::vector<ActionStep> seq;          // optional multi-step timed sequence (preempts prior queue in <1ms)
    // Closed-loop Stateful Latch mode (human-like continuous hold until visual feedback changes state):
    bool latch_mode = false;              // true when parsed from {"m":"L|R|S","j":0|1,"a":"N|A|..."}
    std::string latch_move;               // "L", "R", "U", "DN", "S" (stop)
    int latch_jump = 0;                   // 1 = hold jump continuously, 0 = release jump
    std::string latch_act;                // "N", "A", "US", "PG", "D", "C", "DC", "UC", "I", "HL", "M"
};

struct InputSafetyConfig {
    bool dry_run = true;                  // default safe: print actions without OS injection
    bool enable_gamepad = true;           // dynamically attach ViGEmBus Xbox 360 controller if driver present
    std::string focus_guard;              // if non-empty, only inject when foreground window title contains this
    int default_lease_ms = 280;
    int max_lease_ms = 2500;
};

// Complete native Windows input controller:
//  - Full 104-key hardware scan-code keyboard + chord combos + Unicode text typing
//  - Configurable duration-aware macros (jump_high, jump_low, pogo, etc.) with crisp rising-edge retrigger
//  - Receding-horizon MPC timed action sequence ("seq") with <1ms visual-loop preemption
//  - Full normalized-absolute & relative mouse + clicks + drags + horizontal/vertical scroll
//  - Dynamic ViGEmBus virtual Xbox 360 gamepad (dual analog sticks, triggers, 14 buttons)
//  - 1-2ms background lease/tap/queue watchdog thread + F12 emergency kill switch + foreground focus guard
class InputController {
public:
    InputController();
    ~InputController();
    InputController(const InputController&) = delete;
    InputController& operator=(const InputController&) = delete;

    bool init(const InputSafetyConfig& cfg,
              const std::map<std::string, std::string>& logical_keymap,
              const CaptureBounds& bounds,
              std::string& status_msg,
              const std::map<std::string, MacroDef>& macros = {},
              const MouseCalib& mouse_calib = {});
    void shutdown();

    void update_bounds(const CaptureBounds& bounds);
    void apply(const ActionCommand& cmd);
    void release_all();
    // Utility: sends a smooth calibrated relative sweep (for quick 1-second MC/CS sensitivity calibration).
    void calibrate_sweep(int total_dx, int total_dy, int duration_ms = 120);

    bool is_dry_run() const { return cfg_.dry_run; }
    bool is_armed() const { return armed_.load(); }
    bool has_gamepad() const { return gamepad_ready_.load(); }
    bool is_active_move_intent() const;
    size_t queued_steps() const;
    std::string describe_held_state() const;  // proprioception string, e.g. "R+JUMP" or "IDLE"
    void set_armed(bool v);

    // Parses control-mode JSON into ActionCommand + returns formatted short action summary for logs.
    static ActionCommand parse_action_json(std::string_view raw_json);
    static std::string describe_action(const ActionCommand& cmd);

private:
    struct TapEntry {
        std::string key;
        std::chrono::steady_clock::time_point start_at;
        std::chrono::steady_clock::time_point release_at;
    };

    void worker_loop();
    bool foreground_matches_guard() const;
    std::string resolve_key_name(const std::string& name) const;
    void start_step_locked(const ActionStep& step, std::chrono::steady_clock::time_point now,
                           std::vector<std::string>& out_chords,
                           std::string& out_type_text,
                           MouseAction& out_mouse,
                           bool& out_has_mouse);
    void execute_immediate_actions(const std::vector<std::string>& chords, int tap_ms,
                                   const std::string& type_text,
                                   const MouseAction& mouse, bool has_mouse);
    void apply_keyboard_state_locked(const std::set<std::string>& desired_keys);
    void apply_mouse_buttons_locked(const std::set<std::string>& desired_buttons);
    void send_mouse_button_event(const std::string& btn, bool down);
    void send_mouse_rel_raw(int dx, int dy);
    void send_key_event(const std::string& phys_key, bool down);
    void send_chord(const std::string& chord, int tap_ms);
    void send_unicode_text(const std::string& utf8_text);
    void send_mouse_action(const MouseAction& m);
    void apply_gamepad_state(const GamepadState& gp);
    void release_all_locked();

    struct VigemImpl;
    VigemImpl* vigem_ = nullptr;

    InputSafetyConfig cfg_;
    std::map<std::string, std::string> keymap_;
    std::map<std::string, MacroDef> macros_;
    MouseCalib mouse_calib_;
    CaptureBounds bounds_;

    std::atomic<bool> running_{false};
    std::atomic<bool> armed_{true};
    std::atomic<bool> gamepad_ready_{false};
    std::thread worker_;

    mutable std::mutex mu_;
    std::set<std::string> held_desired_;
    std::set<std::string> held_physical_;
    std::set<std::string> held_mouse_desired_;
    std::set<std::string> held_mouse_physical_;
    // Smooth micro-stepped relative aim ramp & continuous angular velocity state (driven by worker_loop)
    double rel_rem_x_ = 0.0;
    double rel_rem_y_ = 0.0;
    double rel_frac_x_ = 0.0;
    double rel_frac_y_ = 0.0;
    std::chrono::steady_clock::time_point rel_deadline_;
    float cur_yaw_rate_ = 0.0f;
    float cur_pitch_rate_ = 0.0f;
    double rate_accum_x_ = 0.0;
    double rate_accum_y_ = 0.0;
    std::chrono::steady_clock::time_point last_worker_tick_;
    std::vector<TapEntry> active_taps_;
    std::vector<ActionStep> step_queue_;
    size_t step_queue_idx_ = 0;
    std::chrono::steady_clock::time_point step_deadline_;
    GamepadState cur_gamepad_;
    std::chrono::steady_clock::time_point lease_deadline_;
    bool has_active_lease_ = false;
    bool prev_f12_down_ = false;
};

}  // namespace eh
