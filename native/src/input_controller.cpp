#include "input_controller.hpp"
#include "json_util.hpp"

#include <windows.h>

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <iostream>
#include <sstream>

namespace eh {
namespace {

// ---- Dynamic ViGEmClient C ABI (zero compile-time dependency; works instantly once ViGEmBus + ViGEmClient.dll exist)
using PVIGEM_CLIENT = void*;
using PVIGEM_TARGET = void*;
using VIGEM_ERROR = uint32_t;
constexpr VIGEM_ERROR kVigemErrorNone = 0x20000000u;

#pragma pack(push, 1)
struct XusbReport {
    uint16_t wButtons = 0;
    uint8_t bLeftTrigger = 0;
    uint8_t bRightTrigger = 0;
    int16_t sThumbLX = 0;
    int16_t sThumbLY = 0;
    int16_t sThumbRX = 0;
    int16_t sThumbRY = 0;
};
#pragma pack(pop)

using FnVigemAlloc = PVIGEM_CLIENT(__cdecl*)();
using FnVigemFree = void(__cdecl*)(PVIGEM_CLIENT);
using FnVigemConnect = VIGEM_ERROR(__cdecl*)(PVIGEM_CLIENT);
using FnVigemDisconnect = void(__cdecl*)(PVIGEM_CLIENT);
using FnTargetX360Alloc = PVIGEM_TARGET(__cdecl*)();
using FnTargetFree = void(__cdecl*)(PVIGEM_TARGET);
using FnTargetAdd = VIGEM_ERROR(__cdecl*)(PVIGEM_CLIENT, PVIGEM_TARGET);
using FnTargetRemove = VIGEM_ERROR(__cdecl*)(PVIGEM_CLIENT, PVIGEM_TARGET);
using FnTargetX360Update = VIGEM_ERROR(__cdecl*)(PVIGEM_CLIENT, PVIGEM_TARGET, XusbReport);

std::string to_lower_ascii(std::string s) {
    for (char& c : s) c = (char)std::tolower((unsigned char)c);
    return s;
}

std::wstring utf8_to_wide(std::string_view s) {
    if (s.empty()) return {};
    int n = MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), nullptr, 0);
    std::wstring out((size_t)n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), out.data(), n);
    return out;
}

std::wstring to_lower_w(std::wstring s) {
    for (auto& ch : s) ch = (wchar_t)towlower(ch);
    return s;
}

struct VkInfo {
    WORD vk = 0;
    bool extended = false;
};

VkInfo lookup_vk(const std::string& raw_name) {
    const std::string k = to_lower_ascii(raw_name);
    if (k.size() == 1) {
        char c = k[0];
        if (c >= 'a' && c <= 'z') return {(WORD)(c - 'a' + 'A'), false};
        if (c >= '0' && c <= '9') return {(WORD)c, false};
        switch (c) {
            case '-': return {VK_OEM_MINUS, false};
            case '=': return {VK_OEM_PLUS, false};
            case '[': return {VK_OEM_4, false};
            case ']': return {VK_OEM_6, false};
            case '\\': return {VK_OEM_5, false};
            case ';': return {VK_OEM_1, false};
            case '\'': return {VK_OEM_7, false};
            case ',': return {VK_OEM_COMMA, false};
            case '.': return {VK_OEM_PERIOD, false};
            case '/': return {VK_OEM_2, false};
            case '`': return {VK_OEM_3, false};
            default: break;
        }
    }
    if (k.size() >= 2 && k[0] == 'f' && std::isdigit((unsigned char)k[1])) {
        int fn = std::atoi(k.c_str() + 1);
        if (fn >= 1 && fn <= 24) return {(WORD)(VK_F1 + fn - 1), false};
    }
    if (k == "space") return {VK_SPACE, false};
    if (k == "enter" || k == "return") return {VK_RETURN, false};
    if (k == "esc" || k == "escape") return {VK_ESCAPE, false};
    if (k == "tab") return {VK_TAB, false};
    if (k == "backspace" || k == "bs") return {VK_BACK, false};
    if (k == "shift" || k == "lshift") return {VK_LSHIFT, false};
    if (k == "rshift") return {VK_RSHIFT, false};
    if (k == "ctrl" || k == "lctrl" || k == "control") return {VK_LCONTROL, false};
    if (k == "rctrl") return {VK_RCONTROL, true};
    if (k == "alt" || k == "lalt") return {VK_LMENU, false};
    if (k == "ralt") return {VK_RMENU, true};
    if (k == "win" || k == "lwin" || k == "super") return {VK_LWIN, true};
    if (k == "rwin") return {VK_RWIN, true};
    if (k == "capslock") return {VK_CAPITAL, false};
    if (k == "left") return {VK_LEFT, true};
    if (k == "right") return {VK_RIGHT, true};
    if (k == "up") return {VK_UP, true};
    if (k == "down") return {VK_DOWN, true};
    if (k == "insert" || k == "ins") return {VK_INSERT, true};
    if (k == "delete" || k == "del") return {VK_DELETE, true};
    if (k == "home") return {VK_HOME, true};
    if (k == "end") return {VK_END, true};
    if (k == "pageup" || k == "pgup") return {VK_PRIOR, true};
    if (k == "pagedown" || k == "pgdn") return {VK_NEXT, true};
    return {0, false};
}

uint16_t lookup_x360_button(const std::string& raw_name) {
    const std::string b = to_lower_ascii(raw_name);
    if (b == "up" || b == "dpad_up") return 0x0001;
    if (b == "down" || b == "dpad_down") return 0x0002;
    if (b == "left" || b == "dpad_left") return 0x0004;
    if (b == "right" || b == "dpad_right") return 0x0008;
    if (b == "start") return 0x0010;
    if (b == "back" || b == "select") return 0x0020;
    if (b == "ls" || b == "l3") return 0x0040;
    if (b == "rs" || b == "r3") return 0x0080;
    if (b == "lb" || b == "l1") return 0x0100;
    if (b == "rb" || b == "r1") return 0x0200;
    if (b == "guide" || b == "xbox") return 0x0400;
    if (b == "a") return 0x1000;
    if (b == "b") return 0x2000;
    if (b == "x") return 0x4000;
    if (b == "y") return 0x8000;
    return 0;
}

std::vector<std::string> parse_json_string_array(std::string_view raw_arr) {
    std::vector<std::string> out;
    size_t pos = json::skip_ws(raw_arr, 0);
    if (pos >= raw_arr.size() || raw_arr[pos] != '[') return out;
    ++pos;
    while (pos < raw_arr.size()) {
        pos = json::skip_ws(raw_arr, pos);
        if (pos >= raw_arr.size() || raw_arr[pos] == ']') break;
        if (raw_arr[pos] == ',') { ++pos; continue; }
        std::string item;
        if (json::parse_json_string(raw_arr, pos, item)) {
            if (!item.empty()) out.push_back(std::move(item));
        } else {
            if (!json::skip_value(raw_arr, pos)) break;
        }
    }
    return out;
}

}  // namespace

struct InputController::VigemImpl {
    HMODULE dll = nullptr;
    PVIGEM_CLIENT client = nullptr;
    PVIGEM_TARGET target = nullptr;
    FnVigemAlloc fn_alloc = nullptr;
    FnVigemFree fn_free = nullptr;
    FnVigemConnect fn_connect = nullptr;
    FnVigemDisconnect fn_disconnect = nullptr;
    FnTargetX360Alloc fn_x360_alloc = nullptr;
    FnTargetFree fn_target_free = nullptr;
    FnTargetAdd fn_target_add = nullptr;
    FnTargetRemove fn_target_remove = nullptr;
    FnTargetX360Update fn_x360_update = nullptr;

    bool init(std::string& note) {
        dll = LoadLibraryW(L"ViGEmClient.dll");
        if (!dll) {
            note = "ViGEmClient.dll not found (keyboard+mouse active; install ViGEmBus + ViGEmClient.dll for Xbox 360 gamepad)";
            return false;
        }
        fn_alloc = reinterpret_cast<FnVigemAlloc>(GetProcAddress(dll, "vigem_alloc"));
        fn_free = reinterpret_cast<FnVigemFree>(GetProcAddress(dll, "vigem_free"));
        fn_connect = reinterpret_cast<FnVigemConnect>(GetProcAddress(dll, "vigem_connect"));
        fn_disconnect = reinterpret_cast<FnVigemDisconnect>(GetProcAddress(dll, "vigem_disconnect"));
        fn_x360_alloc = reinterpret_cast<FnTargetX360Alloc>(GetProcAddress(dll, "vigem_target_x360_alloc"));
        fn_target_free = reinterpret_cast<FnTargetFree>(GetProcAddress(dll, "vigem_target_free"));
        fn_target_add = reinterpret_cast<FnTargetAdd>(GetProcAddress(dll, "vigem_target_add"));
        fn_target_remove = reinterpret_cast<FnTargetRemove>(GetProcAddress(dll, "vigem_target_remove"));
        fn_x360_update = reinterpret_cast<FnTargetX360Update>(GetProcAddress(dll, "vigem_target_x360_update"));
        if (!fn_alloc || !fn_connect || !fn_x360_alloc || !fn_target_add || !fn_x360_update) {
            note = "ViGEmClient.dll missing required exports";
            cleanup();
            return false;
        }
        client = fn_alloc();
        if (!client || fn_connect(client) != kVigemErrorNone) {
            note = "ViGEmBus driver not connected (run: winget install Nefarius.ViGEmBus)";
            cleanup();
            return false;
        }
        target = fn_x360_alloc();
        if (!target || fn_target_add(client, target) != kVigemErrorNone) {
            note = "ViGEmBus virtual Xbox 360 attach failed";
            cleanup();
            return false;
        }
        note = "ViGEmBus Xbox 360 virtual gamepad attached";
        return true;
    }

    void update(const XusbReport& rep) {
        if (client && target && fn_x360_update) {
            fn_x360_update(client, target, rep);
        }
    }

    void cleanup() {
        if (client && target) {
            XusbReport neutral{};
            if (fn_x360_update) fn_x360_update(client, target, neutral);
            if (fn_target_remove) fn_target_remove(client, target);
        }
        if (target && fn_target_free) fn_target_free(target);
        target = nullptr;
        if (client) {
            if (fn_disconnect) fn_disconnect(client);
            if (fn_free) fn_free(client);
        }
        client = nullptr;
        if (dll) {
            FreeLibrary(dll);
            dll = nullptr;
        }
    }

    ~VigemImpl() { cleanup(); }
};

InputController::InputController() : vigem_(new VigemImpl()) {}

InputController::~InputController() {
    shutdown();
    delete vigem_;
}

bool InputController::init(const InputSafetyConfig& cfg,
                           const std::map<std::string, std::string>& logical_keymap,
                           const CaptureBounds& bounds,
                           std::string& status_msg) {
    shutdown();
    cfg_ = cfg;
    keymap_ = logical_keymap;
    bounds_ = bounds;
    armed_.store(true);

    std::string gp_note = "gamepad disabled";
    if (cfg_.enable_gamepad && !cfg_.dry_run) {
        gamepad_ready_.store(vigem_->init(gp_note));
    } else if (cfg_.dry_run) {
        gp_note = "dry-run shadow mode (no OS input injected)";
    }

    running_.store(true);
    worker_ = std::thread(&InputController::worker_loop, this);
    status_msg = "keyboard(scancode+unicode)+mouse(abs/rel) | " + gp_note +
                 (cfg_.focus_guard.empty() ? "" : (" | focus_guard=" + cfg_.focus_guard));
    return true;
}

void InputController::shutdown() {
    if (!running_.exchange(false)) return;
    if (worker_.joinable()) worker_.join();
    {
        std::lock_guard<std::mutex> lk(mu_);
        release_all_locked();
    }
    vigem_->cleanup();
    gamepad_ready_.store(false);
}

void InputController::update_bounds(const CaptureBounds& bounds) {
    std::lock_guard<std::mutex> lk(mu_);
    bounds_ = bounds;
}

void InputController::set_armed(bool v) {
    armed_.store(v);
    if (!v) release_all();
}

bool InputController::foreground_matches_guard() const {
    if (cfg_.focus_guard.empty()) return true;
    HWND fg = GetForegroundWindow();
    if (!fg) return false;
    int len = GetWindowTextLengthW(fg);
    if (len <= 0) return false;
    std::wstring title((size_t)len + 1, L'\0');
    GetWindowTextW(fg, title.data(), len + 1);
    title.resize((size_t)len);
    const std::wstring needle = to_lower_w(utf8_to_wide(cfg_.focus_guard));
    return to_lower_w(title).find(needle) != std::wstring::npos;
}

std::string InputController::resolve_key_name(const std::string& name) const {
    const std::string low = to_lower_ascii(name);
    auto it = keymap_.find(low);
    return it != keymap_.end() ? it->second : low;
}

void InputController::send_key_event(const std::string& phys_key, bool down) {
    if (cfg_.dry_run) return;
    const VkInfo vi = lookup_vk(phys_key);
    if (!vi.vk) return;
    const UINT scan = MapVirtualKeyW(vi.vk, MAPVK_VK_TO_VSC);
    INPUT in{};
    in.type = INPUT_KEYBOARD;
    in.ki.wVk = vi.vk;
    in.ki.wScan = (WORD)scan;
    DWORD flags = 0;
    if (scan != 0) flags |= KEYEVENTF_SCANCODE;
    if (vi.extended) flags |= KEYEVENTF_EXTENDEDKEY;
    if (!down) flags |= KEYEVENTF_KEYUP;
    in.ki.dwFlags = flags;
    SendInput(1, &in, sizeof(INPUT));
}

void InputController::send_chord(const std::string& chord, int tap_ms) {
    if (cfg_.dry_run) return;
    std::vector<std::string> parts;
    std::stringstream ss(chord);
    std::string tok;
    while (std::getline(ss, tok, '+')) {
        if (!tok.empty()) parts.push_back(resolve_key_name(tok));
    }
    if (parts.empty()) return;
    for (const auto& k : parts) send_key_event(k, true);
    std::this_thread::sleep_for(std::chrono::milliseconds(std::clamp(tap_ms, 15, 250)));
    for (auto it = parts.rbegin(); it != parts.rend(); ++it) send_key_event(*it, false);
}

void InputController::send_unicode_text(const std::string& utf8_text) {
    if (cfg_.dry_run || utf8_text.empty()) return;
    const std::wstring ws = utf8_to_wide(utf8_text);
    std::vector<INPUT> events;
    events.reserve(ws.size() * 2);
    for (wchar_t wc : ws) {
        INPUT down{};
        down.type = INPUT_KEYBOARD;
        down.ki.wScan = (WORD)wc;
        down.ki.dwFlags = KEYEVENTF_UNICODE;
        INPUT up = down;
        up.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP;
        events.push_back(down);
        events.push_back(up);
    }
    if (!events.empty()) {
        SendInput((UINT)events.size(), events.data(), sizeof(INPUT));
    }
}

void InputController::send_mouse_action(const MouseAction& m) {
    if (cfg_.dry_run) return;
    auto to_abs_virtual = [&](double nx, double ny, LONG& out_x, LONG& out_y) {
        nx = std::clamp(nx, 0.0, 1.0);
        ny = std::clamp(ny, 0.0, 1.0);
        const int vx = GetSystemMetrics(SM_XVIRTUALSCREEN);
        const int vy = GetSystemMetrics(SM_YVIRTUALSCREEN);
        const int vw = std::max(1, GetSystemMetrics(SM_CXVIRTUALSCREEN));
        const int vh = std::max(1, GetSystemMetrics(SM_CYVIRTUALSCREEN));
        const double px = (double)bounds_.left + nx * (double)std::max(1, bounds_.width - 1);
        const double py = (double)bounds_.top + ny * (double)std::max(1, bounds_.height - 1);
        out_x = (LONG)std::lround(((px - vx) * 65535.0) / std::max(1, vw - 1));
        out_y = (LONG)std::lround(((py - vy) * 65535.0) / std::max(1, vh - 1));
    };

    auto move_abs = [&](double nx, double ny) {
        INPUT in{};
        in.type = INPUT_MOUSE;
        to_abs_virtual(nx, ny, in.mi.dx, in.mi.dy);
        in.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK;
        SendInput(1, &in, sizeof(INPUT));
    };

    auto button_event = [&](const std::string& btn, bool down) {
        INPUT in{};
        in.type = INPUT_MOUSE;
        if (btn == "left") in.mi.dwFlags = down ? MOUSEEVENTF_LEFTDOWN : MOUSEEVENTF_LEFTUP;
        else if (btn == "right") in.mi.dwFlags = down ? MOUSEEVENTF_RIGHTDOWN : MOUSEEVENTF_RIGHTUP;
        else if (btn == "middle") in.mi.dwFlags = down ? MOUSEEVENTF_MIDDLEDOWN : MOUSEEVENTF_MIDDLEUP;
        else if (btn == "x1") { in.mi.dwFlags = down ? MOUSEEVENTF_XDOWN : MOUSEEVENTF_XUP; in.mi.mouseData = XBUTTON1; }
        else if (btn == "x2") { in.mi.dwFlags = down ? MOUSEEVENTF_XDOWN : MOUSEEVENTF_XUP; in.mi.mouseData = XBUTTON2; }
        else return;
        SendInput(1, &in, sizeof(INPUT));
    };

    if (m.has_move_abs) move_abs(m.x, m.y);
    if (m.has_move_rel && (m.dx != 0 || m.dy != 0)) {
        INPUT in{};
        in.type = INPUT_MOUSE;
        in.mi.dx = m.dx;
        in.mi.dy = m.dy;
        in.mi.dwFlags = MOUSEEVENTF_MOVE;
        SendInput(1, &in, sizeof(INPUT));
    }
    if (!m.drag_button.empty()) {
        if (!m.has_move_abs) move_abs(m.x, m.y);
        button_event(m.drag_button, true);
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
        move_abs(m.drag_x, m.drag_y);
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
        button_event(m.drag_button, false);
    } else if (!m.click.empty()) {
        if (m.click == "double_left") {
            for (int i = 0; i < 2; ++i) {
                button_event("left", true);
                button_event("left", false);
                if (i == 0) std::this_thread::sleep_for(std::chrono::milliseconds(30));
            }
        } else {
            button_event(m.click, true);
            std::this_thread::sleep_for(std::chrono::milliseconds(15));
            button_event(m.click, false);
        }
    }
    if (m.scroll_y != 0) {
        INPUT in{};
        in.type = INPUT_MOUSE;
        in.mi.dwFlags = MOUSEEVENTF_WHEEL;
        in.mi.mouseData = (DWORD)(m.scroll_y * WHEEL_DELTA);
        SendInput(1, &in, sizeof(INPUT));
    }
    if (m.scroll_x != 0) {
        INPUT in{};
        in.type = INPUT_MOUSE;
        in.mi.dwFlags = MOUSEEVENTF_HWHEEL;
        in.mi.mouseData = (DWORD)(m.scroll_x * WHEEL_DELTA);
        SendInput(1, &in, sizeof(INPUT));
    }
}

void InputController::apply_gamepad_state(const GamepadState& gp) {
    if (cfg_.dry_run || !gamepad_ready_.load()) return;
    XusbReport rep{};
    if (gp.active) {
        auto to_axis = [](float v) -> int16_t {
            v = std::clamp(v, -1.0f, 1.0f);
            return (int16_t)std::lround(v * 32767.0f);
        };
        auto to_trig = [](float v) -> uint8_t {
            v = std::clamp(v, 0.0f, 1.0f);
            return (uint8_t)std::lround(v * 255.0f);
        };
        rep.sThumbLX = to_axis(gp.lx);
        rep.sThumbLY = to_axis(gp.ly);
        rep.sThumbRX = to_axis(gp.rx);
        rep.sThumbRY = to_axis(gp.ry);
        rep.bLeftTrigger = to_trig(gp.lt);
        rep.bRightTrigger = to_trig(gp.rt);
        for (const auto& b : gp.buttons) rep.wButtons |= lookup_x360_button(b);
    }
    vigem_->update(rep);
}

void InputController::apply_keyboard_state_locked(const std::set<std::string>& desired) {
    // Release keys no longer desired
    for (auto it = held_physical_.begin(); it != held_physical_.end();) {
        if (!desired.count(*it)) {
            send_key_event(*it, false);
            it = held_physical_.erase(it);
        } else {
            ++it;
        }
    }
    // Press newly desired keys
    for (const auto& k : desired) {
        if (!held_physical_.count(k)) {
            send_key_event(k, true);
            held_physical_.insert(k);
        }
    }
}

void InputController::release_all_locked() {
    for (const auto& k : held_physical_) send_key_event(k, false);
    held_physical_.clear();
    held_desired_.clear();
    active_taps_.clear();
    if (cur_gamepad_.active) {
        cur_gamepad_ = GamepadState{};
        apply_gamepad_state(cur_gamepad_);
    }
    has_active_lease_ = false;
}

void InputController::release_all() {
    std::lock_guard<std::mutex> lk(mu_);
    release_all_locked();
}

void InputController::apply(const ActionCommand& cmd) {
    if (!armed_.load()) return;
    if (!cfg_.dry_run && !foreground_matches_guard()) {
        release_all();
        return;
    }

    const auto now = std::chrono::steady_clock::now();
    const int lease = std::clamp(cmd.lease_ms > 0 ? cmd.lease_ms : cfg_.default_lease_ms, 40, cfg_.max_lease_ms);
    const int tap_ms = std::clamp(cmd.tap_ms, 20, 400);

    std::vector<std::string> chords;
    {
        std::lock_guard<std::mutex> lk(mu_);
        held_desired_.clear();
        for (const auto& k : cmd.hold_keys) {
            if (!k.empty()) held_desired_.insert(resolve_key_name(k));
        }

        // Schedule single-key taps into active_taps_ (non-blocking!), run '+' chords directly.
        for (const auto& raw_t : cmd.tap_keys) {
            if (raw_t.empty()) continue;
            if (raw_t.find('+') != std::string::npos) {
                chords.push_back(raw_t);
            } else {
                const std::string phys = resolve_key_name(raw_t);
                active_taps_.push_back({phys, now + std::chrono::milliseconds(tap_ms)});
            }
        }

        std::set<std::string> union_keys = held_desired_;
        for (const auto& te : active_taps_) union_keys.insert(te.key);
        apply_keyboard_state_locked(union_keys);

        if (cmd.gamepad.active || cur_gamepad_.active) {
            cur_gamepad_ = cmd.gamepad;
            apply_gamepad_state(cur_gamepad_);
        }

        lease_deadline_ = now + std::chrono::milliseconds(lease);
        has_active_lease_ = !union_keys.empty() || cur_gamepad_.active;
    }

    // Immediate non-held actions (chords, Unicode typing, mouse clicks/moves/scroll)
    for (const auto& ch : chords) send_chord(ch, tap_ms);
    if (!cmd.type_text.empty()) send_unicode_text(cmd.type_text);
    if (cmd.mouse.has_move_abs || cmd.mouse.has_move_rel || !cmd.mouse.click.empty() ||
        !cmd.mouse.drag_button.empty() || cmd.mouse.scroll_y != 0 || cmd.mouse.scroll_x != 0) {
        send_mouse_action(cmd.mouse);
    }
}

void InputController::worker_loop() {
    while (running_.load()) {
        // 1. Global F12 emergency kill switch (edge-triggered)
        const bool f12 = (GetAsyncKeyState(VK_F12) & 0x8000) != 0;
        if (f12 && !prev_f12_down_) {
            const bool next = !armed_.load();
            armed_.store(next);
            if (!next) {
                std::lock_guard<std::mutex> lk(mu_);
                release_all_locked();
                std::fprintf(stderr, "\n[SAFETY] F12 KILL SWITCH TRIGGERED -> INPUT DISARMED & RELEASED ALL!\n");
            } else {
                std::fprintf(stderr, "\n[SAFETY] F12 PRESSED -> INPUT RE-ARMED.\n");
            }
            std::fflush(stderr);
        }
        prev_f12_down_ = f12;

        // 2. Focus guard + lease watchdog + tap expiry
        const auto now = std::chrono::steady_clock::now();
        {
            std::lock_guard<std::mutex> lk(mu_);
            if (has_active_lease_) {
                if (!armed_.load() || (!cfg_.dry_run && !foreground_matches_guard()) || now >= lease_deadline_) {
                    release_all_locked();
                } else if (!active_taps_.empty()) {
                    bool changed = false;
                    active_taps_.erase(
                        std::remove_if(active_taps_.begin(), active_taps_.end(),
                                       [&](const TapEntry& te) {
                                           if (now >= te.release_at) { changed = true; return true; }
                                           return false;
                                       }),
                        active_taps_.end());
                    if (changed) {
                        std::set<std::string> union_keys = held_desired_;
                        for (const auto& te : active_taps_) union_keys.insert(te.key);
                        apply_keyboard_state_locked(union_keys);
                        has_active_lease_ = !union_keys.empty() || cur_gamepad_.active;
                    }
                }
            }
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
    }
}

ActionCommand InputController::parse_action_json(std::string_view raw) {
    ActionCommand cmd;
    if (auto h = json::find_field_raw(raw, "hold")) cmd.hold_keys = parse_json_string_array(*h);
    if (auto t = json::find_field_raw(raw, "tap")) cmd.tap_keys = parse_json_string_array(*t);
    if (auto ms = json::get_int(raw, "tap_ms")) cmd.tap_ms = (int)*ms;
    if (auto lm = json::get_int(raw, "ms")) cmd.lease_ms = (int)*lm;
    if (auto lm2 = json::get_int(raw, "lease_ms")) cmd.lease_ms = (int)*lm2;
    if (auto txt = json::get_string(raw, "type")) cmd.type_text = *txt;

    if (auto mraw = json::find_field_raw(raw, "mouse")) {
        auto mx = json::get_double(*mraw, "x");
        auto my = json::get_double(*mraw, "y");
        if (mx && my) {
            cmd.mouse.has_move_abs = true;
            cmd.mouse.x = *mx;
            cmd.mouse.y = *my;
        }
        auto dx = json::get_int(*mraw, "dx");
        auto dy = json::get_int(*mraw, "dy");
        if (dx || dy) {
            cmd.mouse.has_move_rel = true;
            cmd.mouse.dx = (int)dx.value_or(0);
            cmd.mouse.dy = (int)dy.value_or(0);
        }
        if (auto clk = json::get_string(*mraw, "click")) cmd.mouse.click = *clk;
        if (auto db = json::get_string(*mraw, "drag_button")) {
            cmd.mouse.drag_button = *db;
            cmd.mouse.drag_x = json::get_double(*mraw, "drag_x").value_or(cmd.mouse.x);
            cmd.mouse.drag_y = json::get_double(*mraw, "drag_y").value_or(cmd.mouse.y);
        }
        cmd.mouse.scroll_y = (int)json::get_int(*mraw, "scroll_y").value_or(0);
        cmd.mouse.scroll_x = (int)json::get_int(*mraw, "scroll_x").value_or(0);
    }

    if (auto graw = json::find_field_raw(raw, "gamepad")) {
        auto lx = json::get_double(*graw, "lx");
        auto ly = json::get_double(*graw, "ly");
        auto rx = json::get_double(*graw, "rx");
        auto ry = json::get_double(*graw, "ry");
        auto lt = json::get_double(*graw, "lt");
        auto rt = json::get_double(*graw, "rt");
        auto btns = json::find_field_raw(*graw, "buttons");
        if (lx || ly || rx || ry || lt || rt || btns) {
            cmd.gamepad.active = true;
            cmd.gamepad.lx = (float)lx.value_or(0.0);
            cmd.gamepad.ly = (float)ly.value_or(0.0);
            cmd.gamepad.rx = (float)rx.value_or(0.0);
            cmd.gamepad.ry = (float)ry.value_or(0.0);
            cmd.gamepad.lt = (float)lt.value_or(0.0);
            cmd.gamepad.rt = (float)rt.value_or(0.0);
            if (btns) cmd.gamepad.buttons = parse_json_string_array(*btns);
        }
    }
    return cmd;
}

std::string InputController::describe_action(const ActionCommand& cmd) {
    std::ostringstream ss;
    if (!cmd.hold_keys.empty()) {
        ss << "hold=[";
        for (size_t i = 0; i < cmd.hold_keys.size(); ++i) ss << (i ? "," : "") << cmd.hold_keys[i];
        ss << "] ";
    }
    if (!cmd.tap_keys.empty()) {
        ss << "tap=[";
        for (size_t i = 0; i < cmd.tap_keys.size(); ++i) ss << (i ? "," : "") << cmd.tap_keys[i];
        ss << "] ";
    }
    if (!cmd.type_text.empty()) ss << "type=\"" << cmd.type_text << "\" ";
    if (cmd.mouse.has_move_abs) ss << "mouse=(" << cmd.mouse.x << "," << cmd.mouse.y << ") ";
    if (cmd.mouse.has_move_rel) ss << "mrel=(" << cmd.mouse.dx << "," << cmd.mouse.dy << ") ";
    if (!cmd.mouse.click.empty()) ss << "click=" << cmd.mouse.click << " ";
    if (cmd.mouse.scroll_y != 0) ss << "scroll=" << cmd.mouse.scroll_y << " ";
    if (cmd.gamepad.active) {
        ss << "gp(L=" << cmd.gamepad.lx << "," << cmd.gamepad.ly << " btns=" << cmd.gamepad.buttons.size() << ") ";
    }
    const std::string res = ss.str();
    return res.empty() ? "noop" : res;
}

}  // namespace eh
