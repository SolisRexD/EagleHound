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

// Auto-normalize Qwen4-VL native [0, 1000] grid coordinates (and raw pixel fallback > 1000) into [0.0, 1.0].
void normalize_abs_mouse_coords(double& x, double& y, int bounds_w = 0, int bounds_h = 0) {
    if (!std::isfinite(x)) x = 0.0;
    if (!std::isfinite(y)) y = 0.0;
    if (x > 1.0 || y > 1.0) {
        if (x <= 1000.0 && y <= 1000.0) {
            if (x > 1.0 || x <= 0.0 || x == 1.0) x /= 1000.0;
            if (y > 1.0 || y <= 0.0 || y == 1.0) y /= 1000.0;
        } else if (bounds_w > 1 && bounds_h > 1) {
            x /= (double)bounds_w;
            y /= (double)bounds_h;
        } else {
            // Leave raw pixel coordinates > 1000 untouched at parse time so send_mouse_action()
            // can normalize against the live capture monitor bounds.
            return;
        }
    }
    x = std::clamp(x, 0.0, 1.0);
    y = std::clamp(y, 0.0, 1.0);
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
                           std::string& status_msg,
                           const std::map<std::string, MacroDef>& macros,
                           const MouseCalib& mouse_calib) {
    shutdown();
    cfg_ = cfg;
    keymap_ = logical_keymap;
    macros_ = macros;
    mouse_calib_ = mouse_calib;
    bounds_ = bounds;
    armed_.store(true);
    last_worker_tick_ = std::chrono::steady_clock::now();

    std::string gp_note = "gamepad disabled";
    if (cfg_.enable_gamepad && !cfg_.dry_run) {
        gamepad_ready_.store(vigem_->init(gp_note));
    } else if (cfg_.dry_run) {
        gp_note = "dry-run shadow mode (no OS input injected)";
    }

    running_.store(true);
    worker_ = std::thread(&InputController::worker_loop, this);
    status_msg = "keyboard(scancode+unicode)+mouse(abs/rel-smooth/latch/yaw)+macros(" + std::to_string(macros_.size()) + ") | " + gp_note +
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

void InputController::send_mouse_button_event(const std::string& btn, bool down) {
    if (cfg_.dry_run) return;
    const std::string b = to_lower_ascii(btn);
    INPUT in{};
    in.type = INPUT_MOUSE;
    if (b == "left" || b == "l") in.mi.dwFlags = down ? MOUSEEVENTF_LEFTDOWN : MOUSEEVENTF_LEFTUP;
    else if (b == "right" || b == "r") in.mi.dwFlags = down ? MOUSEEVENTF_RIGHTDOWN : MOUSEEVENTF_RIGHTUP;
    else if (b == "middle" || b == "m") in.mi.dwFlags = down ? MOUSEEVENTF_MIDDLEDOWN : MOUSEEVENTF_MIDDLEUP;
    else if (b == "x1") { in.mi.dwFlags = down ? MOUSEEVENTF_XDOWN : MOUSEEVENTF_XUP; in.mi.mouseData = XBUTTON1; }
    else if (b == "x2") { in.mi.dwFlags = down ? MOUSEEVENTF_XDOWN : MOUSEEVENTF_XUP; in.mi.mouseData = XBUTTON2; }
    else return;
    SendInput(1, &in, sizeof(INPUT));
}

void InputController::send_mouse_rel_raw(int dx, int dy) {
    if (cfg_.dry_run || (dx == 0 && dy == 0)) return;
    INPUT in{};
    in.type = INPUT_MOUSE;
    in.mi.dx = dx;
    in.mi.dy = dy;
    in.mi.dwFlags = MOUSEEVENTF_MOVE;
    SendInput(1, &in, sizeof(INPUT));
}

void InputController::apply_mouse_buttons_locked(const std::set<std::string>& desired) {
    for (auto it = held_mouse_physical_.begin(); it != held_mouse_physical_.end();) {
        if (!desired.count(*it)) {
            send_mouse_button_event(*it, false);
            it = held_mouse_physical_.erase(it);
        } else {
            ++it;
        }
    }
    for (const auto& b : desired) {
        if (!held_mouse_physical_.count(b)) {
            send_mouse_button_event(b, true);
            held_mouse_physical_.insert(b);
        }
    }
}

void InputController::calibrate_sweep(int total_dx, int total_dy, int duration_ms) {
    const int dur = std::clamp(duration_ms, 20, 1500);
    const int steps = std::clamp(dur / 2, 10, 500);
    const double step_x = (double)total_dx / (double)steps;
    const double step_y = (double)total_dy / (double)steps;
    double acc_x = 0.0;
    double acc_y = 0.0;
    int sent_x = 0;
    int sent_y = 0;
    for (int i = 0; i < steps; ++i) {
        if (!armed_.load()) break;
        acc_x += step_x;
        acc_y += step_y;
        const int ix = (int)std::trunc(acc_x);
        const int iy = (int)std::trunc(acc_y);
        acc_x -= ix;
        acc_y -= iy;
        if (ix != 0 || iy != 0) {
            send_mouse_rel_raw(ix, iy);
            sent_x += ix;
            sent_y += iy;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
    }
    if (armed_.load()) {
        const int rem_x = total_dx - sent_x;
        const int rem_y = total_dy - sent_y;
        if (rem_x != 0 || rem_y != 0) {
            send_mouse_rel_raw(rem_x, rem_y);
        }
    }
}

void InputController::send_mouse_action(const MouseAction& m) {
    if (cfg_.dry_run) return;
    const bool has_real_mouse_op =
        !m.click.empty() || !m.drag_button.empty() || m.scroll_y != 0 || m.scroll_x != 0;
    // Never hijack/warp the user's cursor on pure wait/idle turns where click/drag/scroll are empty.
    if (!has_real_mouse_op) return;

    double sx = m.x;
    double sy = m.y;
    normalize_abs_mouse_coords(sx, sy, bounds_.width, bounds_.height);
    double dx = m.drag_x;
    double dy = m.drag_y;
    normalize_abs_mouse_coords(dx, dy, bounds_.width, bounds_.height);

    auto to_pixel = [&](double nx, double ny) -> POINT {
        nx = std::clamp(nx, 0.0, 1.0);
        ny = std::clamp(ny, 0.0, 1.0);
        POINT pt{};
        pt.x = (LONG)std::lround((double)bounds_.left + nx * (double)std::max(1, bounds_.width - 1));
        pt.y = (LONG)std::lround((double)bounds_.top + ny * (double)std::max(1, bounds_.height - 1));
        return pt;
    };

    auto hits_own_console = [&](double nx, double ny) -> bool {
        const HWND own_con = GetConsoleWindow();
        const DWORD own_pid = GetCurrentProcessId();
        const POINT pt = to_pixel(nx, ny);
        const HWND hit = WindowFromPoint(pt);
        if (!hit) return false;
        const HWND root = GetAncestor(hit, GA_ROOT);
        if (own_con && (hit == own_con || root == own_con)) return true;
        DWORD hit_pid = 0;
        GetWindowThreadProcessId(root ? root : hit, &hit_pid);
        return hit_pid == own_pid;
    };

    // Guard against clicking the Windows taskbar bottom-right "Show Desktop" sliver,
    // which toggles minimizing/restoring all windows if a sentinel (1,1)/(1000,1000) slips through.
    if ((!m.click.empty() || !m.drag_button.empty()) && sx >= 0.994 && sy >= 0.96) {
        std::fprintf(stderr, "[SAFETY] blocked mouse action at (%.3f,%.3f): hits taskbar Show-Desktop corner\n", sx, sy);
        std::fflush(stderr);
        return;
    }

    if ((!m.click.empty() || !m.drag_button.empty()) && hits_own_console(sx, sy)) {
        std::fprintf(stderr, "[SAFETY] blocked mouse action at (%.3f,%.3f): lands on own console window\n", sx, sy);
        std::fflush(stderr);
        return;
    }

    auto to_abs_virtual = [&](double nx, double ny, LONG& out_x, LONG& out_y) {
        const POINT pt = to_pixel(nx, ny);
        const int vx = GetSystemMetrics(SM_XVIRTUALSCREEN);
        const int vy = GetSystemMetrics(SM_YVIRTUALSCREEN);
        const int vw = std::max(1, GetSystemMetrics(SM_CXVIRTUALSCREEN));
        const int vh = std::max(1, GetSystemMetrics(SM_CYVIRTUALSCREEN));
        out_x = (LONG)std::lround(((double)(pt.x - vx) * 65535.0) / std::max(1, vw - 1));
        out_y = (LONG)std::lround(((double)(pt.y - vy) * 65535.0) / std::max(1, vh - 1));
    };

    auto move_abs = [&](double nx, double ny) {
        INPUT in{};
        in.type = INPUT_MOUSE;
        to_abs_virtual(nx, ny, in.mi.dx, in.mi.dy);
        in.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK;
        SendInput(1, &in, sizeof(INPUT));
    };

    if (m.has_move_abs) move_abs(sx, sy);
    if (!m.drag_button.empty()) {
        if (!m.has_move_abs) move_abs(sx, sy);
        send_mouse_button_event(m.drag_button, true);
        std::this_thread::sleep_for(std::chrono::milliseconds(12));
        const int dur_ms = std::clamp(m.smooth_ms > 0 ? m.smooth_ms : mouse_calib_.drag_step_ms, 24, 800);
        const int steps = std::clamp(dur_ms / 4, 6, 120);
        for (int i = 1; i <= steps; ++i) {
            if (!armed_.load()) break;
            const double t = (double)i / (double)steps;
            move_abs(sx + (dx - sx) * t, sy + (dy - sy) * t);
            std::this_thread::sleep_for(std::chrono::milliseconds(4));
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(12));
        send_mouse_button_event(m.drag_button, false);
    } else if (!m.click.empty()) {
        if (m.click == "double_left") {
            for (int i = 0; i < 2; ++i) {
                send_mouse_button_event("left", true);
                send_mouse_button_event("left", false);
                if (i == 0) std::this_thread::sleep_for(std::chrono::milliseconds(30));
            }
        } else {
            send_mouse_button_event(m.click, true);
            std::this_thread::sleep_for(std::chrono::milliseconds(15));
            send_mouse_button_event(m.click, false);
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
    for (const auto& b : held_mouse_physical_) send_mouse_button_event(b, false);
    held_mouse_physical_.clear();
    held_mouse_desired_.clear();
    rel_rem_x_ = 0.0;
    rel_rem_y_ = 0.0;
    rel_frac_x_ = 0.0;
    rel_frac_y_ = 0.0;
    cur_yaw_rate_ = 0.0f;
    cur_pitch_rate_ = 0.0f;
    rate_accum_x_ = 0.0;
    rate_accum_y_ = 0.0;
    active_taps_.clear();
    step_queue_.clear();
    step_queue_idx_ = 0;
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

bool InputController::is_active_move_intent() const {
    std::lock_guard<std::mutex> lk(mu_);
    for (const auto& k : held_desired_) {
        if (k == "left" || k == "right" || k == "up" || k == "down" ||
            k == "a" || k == "d" || k == "w" || k == "s") {
            return true;
        }
    }
    if (std::abs(cur_yaw_rate_) > 0.05f || std::abs(cur_pitch_rate_) > 0.05f ||
        std::abs(rel_rem_x_) > 1.0 || std::abs(rel_rem_y_) > 1.0) {
        return true;
    }
    if (cur_gamepad_.active && (std::abs(cur_gamepad_.lx) > 0.25f || std::abs(cur_gamepad_.ly) > 0.25f)) {
        return true;
    }
    return false;
}

size_t InputController::queued_steps() const {
    std::lock_guard<std::mutex> lk(mu_);
    if (step_queue_idx_ >= step_queue_.size()) return 0;
    return step_queue_.size() - step_queue_idx_;
}

std::string InputController::describe_held_state() const {
    std::lock_guard<std::mutex> lk(mu_);
    std::string out;
    auto add_tok = [&](const std::string& tok) {
        if (!out.empty()) out += "+";
        out += tok;
    };
    for (const auto& k : held_desired_) {
        if (k == "left") add_tok("L");
        else if (k == "right") add_tok("R");
        else if (k == "up") add_tok("U");
        else if (k == "down") add_tok("DN");
        else if (k == "z") add_tok("JUMP");
        else add_tok(k);
    }
    for (const auto& b : held_mouse_desired_) {
        if (b == "left") add_tok("LMB");
        else if (b == "right") add_tok("RMB");
        else if (b == "middle") add_tok("MMB");
        else add_tok("MB:" + b);
    }
    if (cur_yaw_rate_ > 0.05f) add_tok("YAW+");
    else if (cur_yaw_rate_ < -0.05f) add_tok("YAW-");
    if (cur_pitch_rate_ > 0.05f) add_tok("PITCH+");
    else if (cur_pitch_rate_ < -0.05f) add_tok("PITCH-");
    return out.empty() ? "IDLE" : out;
}

void InputController::start_step_locked(const ActionStep& step,
                                        std::chrono::steady_clock::time_point now,
                                        std::vector<std::string>& out_chords,
                                        std::string& out_type_text,
                                        MouseAction& out_mouse,
                                        bool& out_has_mouse) {
    const int step_tap_ms = std::clamp(step.tap_ms, 20, 1500);
    held_desired_.clear();
    for (const auto& k : step.hold_keys) {
        if (!k.empty()) held_desired_.insert(resolve_key_name(k));
    }

    // Track keys that must force a crisp rising edge (released briefly for 14ms then re-pressed).
    std::set<std::string> force_retrigger;

    auto schedule_tap_key = [&](const std::string& phys, int dur_ms) {
        if (phys.empty()) return;
        const int clamped_dur = std::clamp(dur_ms, 20, 2000);
        active_taps_.erase(
            std::remove_if(active_taps_.begin(), active_taps_.end(),
                           [&](const TapEntry& te) { return te.key == phys; }),
            active_taps_.end());
        if (held_physical_.count(phys) && !held_desired_.count(phys)) {
            force_retrigger.insert(phys);
            const auto st = now + std::chrono::milliseconds(14);
            active_taps_.push_back({phys, st, st + std::chrono::milliseconds(clamped_dur)});
        } else {
            active_taps_.push_back({phys, now, now + std::chrono::milliseconds(clamped_dur)});
        }
    };

    for (const auto& raw_t : step.tap_keys) {
        if (raw_t.empty()) continue;
        const std::string low = to_lower_ascii(raw_t);
        auto mit = macros_.find(low);
        if (mit != macros_.end()) {
            for (const auto& mk : mit->second.keys) {
                schedule_tap_key(resolve_key_name(mk), mit->second.hold_ms);
            }
        } else if (raw_t.find('+') != std::string::npos) {
            out_chords.push_back(raw_t);
        } else {
            schedule_tap_key(resolve_key_name(raw_t), step_tap_ms);
        }
    }

    std::set<std::string> union_keys = held_desired_;
    for (const auto& te : active_taps_) {
        if (te.start_at <= now && te.release_at > now && !force_retrigger.count(te.key)) {
            union_keys.insert(te.key);
        }
    }
    apply_keyboard_state_locked(union_keys);

    // 1. Continuous mouse button latch (left/right/middle)
    held_mouse_desired_.clear();
    if (step.mouse.has_hold_buttons) {
        for (const auto& raw_b : step.mouse.hold_buttons) {
            const std::string b = to_lower_ascii(raw_b);
            if (b == "left" || b == "l") held_mouse_desired_.insert("left");
            else if (b == "right" || b == "r") held_mouse_desired_.insert("right");
            else if (b == "middle" || b == "m") held_mouse_desired_.insert("middle");
            else if (b == "x1" || b == "x2") held_mouse_desired_.insert(b);
        }
    }
    if (held_mouse_desired_ != held_mouse_physical_) {
        apply_mouse_buttons_locked(held_mouse_desired_);
    }

    // 2. Smooth micro-stepped relative aim ramp (raw dx/dy and/or calibrated normalized rx/ry)
    double target_dx = 0.0;
    double target_dy = 0.0;
    if (step.mouse.has_move_rel) {
        target_dx += (double)step.mouse.dx;
        target_dy += (double)step.mouse.dy;
    }
    if (step.mouse.has_aim_norm) {
        target_dx += std::clamp(step.mouse.rx, -1.0, 1.0) * mouse_calib_.counts_per_screen_x;
        target_dy += std::clamp(step.mouse.ry, -1.0, 1.0) * mouse_calib_.counts_per_screen_y;
    }
    if (std::abs(target_dx) >= 0.5 || std::abs(target_dy) >= 0.5) {
        rel_rem_x_ = target_dx;
        rel_rem_y_ = target_dy;
        rel_frac_x_ = 0.0;
        rel_frac_y_ = 0.0;
        const int smooth_ms = std::clamp(
            step.mouse.smooth_ms > 0 ? step.mouse.smooth_ms : mouse_calib_.smooth_step_ms, 8, 500);
        rel_deadline_ = now + std::chrono::milliseconds(smooth_ms);
    } else {
        rel_rem_x_ = 0.0;
        rel_rem_y_ = 0.0;
        rel_frac_x_ = 0.0;
        rel_frac_y_ = 0.0;
    }

    // 3. Continuous angular-velocity look latch (OVON / MC / CS scanning)
    if (step.mouse.has_look_rate) {
        cur_yaw_rate_ = std::clamp(step.mouse.yaw_rate, -1.0f, 1.0f);
        cur_pitch_rate_ = std::clamp(step.mouse.pitch_rate, -1.0f, 1.0f);
        if (std::abs(cur_yaw_rate_) < 0.01f) { cur_yaw_rate_ = 0.0f; rate_accum_x_ = 0.0; }
        if (std::abs(cur_pitch_rate_) < 0.01f) { cur_pitch_rate_ = 0.0f; rate_accum_y_ = 0.0; }
    } else {
        cur_yaw_rate_ = 0.0f;
        cur_pitch_rate_ = 0.0f;
        rate_accum_x_ = 0.0;
        rate_accum_y_ = 0.0;
    }

    if (step.gamepad.active || cur_gamepad_.active) {
        cur_gamepad_ = step.gamepad;
        apply_gamepad_state(cur_gamepad_);
    }

    out_type_text = step.type_text;
    out_mouse = step.mouse;
    out_has_mouse = (step.mouse.has_move_abs || !step.mouse.click.empty() ||
                     !step.mouse.drag_button.empty() || step.mouse.scroll_y != 0 || step.mouse.scroll_x != 0);
}

void InputController::execute_immediate_actions(const std::vector<std::string>& chords, int tap_ms,
                                                const std::string& type_text,
                                                const MouseAction& mouse, bool has_mouse) {
    for (const auto& ch : chords) send_chord(ch, tap_ms);
    if (!type_text.empty()) send_unicode_text(type_text);
    if (has_mouse) send_mouse_action(mouse);
}

void InputController::apply(const ActionCommand& cmd) {
    if (!armed_.load()) return;
    if (!cfg_.dry_run && !foreground_matches_guard()) {
        release_all();
        return;
    }

    const auto now = std::chrono::steady_clock::now();

    // Receding-horizon keep: allow currently running seq to finish smoothly without preemption.
    if (cmd.keep_queue && cmd.seq.empty() && cmd.hold_keys.empty() && cmd.tap_keys.empty()) {
        std::lock_guard<std::mutex> lk(mu_);
        if (has_active_lease_ && step_queue_idx_ < step_queue_.size()) {
            const int ext = std::clamp(cmd.lease_ms > 0 ? cmd.lease_ms : cfg_.default_lease_ms, 80, cfg_.max_lease_ms);
            const auto candidate = now + std::chrono::milliseconds(ext);
            if (candidate > lease_deadline_) lease_deadline_ = candidate;
            return;
        }
    }

    // Build normalized step list (Latch state, multi-step MPC seq, or 1-step legacy command).
    std::vector<ActionStep> steps;
    if (cmd.latch_mode) {
        ActionStep s;
        const std::string mv = to_lower_ascii(cmd.latch_move);
        if (mv == "l" || mv == "left") s.hold_keys.push_back("left");
        else if (mv == "r" || mv == "right") s.hold_keys.push_back("right");
        else if (mv == "u" || mv == "up") s.hold_keys.push_back("up");
        else if (mv == "dn" || mv == "down") s.hold_keys.push_back("down");
        if (cmd.latch_jump == 1) s.hold_keys.push_back("jump");

        const std::string ac = to_lower_ascii(cmd.latch_act);
        if (ac == "j" || ac == "jl" || ac == "jump_low") s.tap_keys.push_back("jump_low");
        else if (ac == "jh" || ac == "jump_high") s.tap_keys.push_back("jump_high");
        else if (ac == "a" || ac == "attack") s.tap_keys.push_back("attack");
        else if (ac == "us" || ac == "up_slash") s.tap_keys.push_back("up_slash");
        else if (ac == "pg" || ac == "pogo") s.tap_keys.push_back("pogo");
        else if (ac == "d" || ac == "dash") s.tap_keys.push_back("dash");
        else if (ac == "c" || ac == "cast") s.tap_keys.push_back("cast");
        else if (ac == "dc" || ac == "down_cast") s.tap_keys.push_back("down_cast");
        else if (ac == "uc" || ac == "up_cast") s.tap_keys.push_back("up_cast");
        else if (ac == "i" || ac == "interact") s.tap_keys.push_back("interact");
        else if (ac == "hl" || ac == "heal") s.tap_keys.push_back("heal");
        else if (ac == "m" || ac == "map") s.tap_keys.push_back("quick_map");
        else if (ac == "esc" || ac == "pause") s.tap_keys.push_back("pause");

        s.tap_ms = cmd.tap_ms;
        // Closed-loop latch: hold continuously until visual feedback updates state (1500ms disconnect watchdog).
        s.duration_ms = 1500;
        steps.push_back(std::move(s));
    } else if (!cmd.seq.empty()) {
        steps = cmd.seq;
    } else {
        ActionStep s;
        s.hold_keys = cmd.hold_keys;
        s.tap_keys = cmd.tap_keys;
        s.tap_ms = cmd.tap_ms;
        s.duration_ms = cmd.lease_ms > 0 ? cmd.lease_ms : cfg_.default_lease_ms;
        s.type_text = cmd.type_text;
        s.mouse = cmd.mouse;
        s.gamepad = cmd.gamepad;
        steps.push_back(std::move(s));
    }

    // Compute total bounded horizon (clamped to max_lease_ms for dead-man safety).
    int total_ms = 0;
    for (auto& s : steps) {
        s.duration_ms = std::clamp(s.duration_ms > 0 ? s.duration_ms : cfg_.default_lease_ms, 40, cfg_.max_lease_ms);
        total_ms += s.duration_ms;
    }
    total_ms = std::clamp(total_ms, 40, cfg_.max_lease_ms);

    std::vector<std::string> chords;
    std::string type_text;
    MouseAction mouse;
    bool has_mouse = false;
    int step0_tap_ms = steps[0].tap_ms;

    {
        std::lock_guard<std::mutex> lk(mu_);
        // Instant <1ms preemption of any previous queued sequence!
        step_queue_ = std::move(steps);
        step_queue_idx_ = 0;
        start_step_locked(step_queue_[0], now, chords, type_text, mouse, has_mouse);
        last_worker_tick_ = now;
        step_deadline_ = now + std::chrono::milliseconds(step_queue_[0].duration_ms);
        lease_deadline_ = now + std::chrono::milliseconds(total_ms);
        const bool mouse_active = !held_mouse_desired_.empty() ||
                                  std::abs(rel_rem_x_) >= 0.5 || std::abs(rel_rem_y_) >= 0.5 ||
                                  std::abs(cur_yaw_rate_) >= 0.01f || std::abs(cur_pitch_rate_) >= 0.01f;
        has_active_lease_ = !held_desired_.empty() || !active_taps_.empty() || cur_gamepad_.active ||
                            mouse_active || (step_queue_.size() > 1);
    }

    execute_immediate_actions(chords, std::clamp(step0_tap_ms, 20, 400), type_text, mouse, has_mouse);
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

        // 2. Focus guard + lease watchdog + MPC step advancement + tap expiry + smooth mouse micro-steps
        const auto now = std::chrono::steady_clock::now();
        std::vector<std::string> next_chords;
        std::string next_type;
        MouseAction next_mouse;
        bool next_has_mouse = false;
        int next_tap_ms = 65;
        int emit_dx = 0;
        int emit_dy = 0;

        {
            std::lock_guard<std::mutex> lk(mu_);
            const double dt_sec = std::clamp(
                std::chrono::duration<double>(now - last_worker_tick_).count(), 0.001, 0.05);
            last_worker_tick_ = now;

            if (has_active_lease_) {
                if (!armed_.load() || (!cfg_.dry_run && !foreground_matches_guard()) || now >= lease_deadline_) {
                    release_all_locked();
                } else {
                    if (step_queue_idx_ + 1 < step_queue_.size() && now >= step_deadline_) {
                        ++step_queue_idx_;
                        next_tap_ms = step_queue_[step_queue_idx_].tap_ms;
                        start_step_locked(step_queue_[step_queue_idx_], now, next_chords, next_type, next_mouse, next_has_mouse);
                        step_deadline_ = now + std::chrono::milliseconds(step_queue_[step_queue_idx_].duration_ms);
                    }

                    if (!active_taps_.empty()) {
                        active_taps_.erase(
                            std::remove_if(active_taps_.begin(), active_taps_.end(),
                                           [&](const TapEntry& te) { return now >= te.release_at; }),
                            active_taps_.end());
                    }

                    std::set<std::string> union_keys = held_desired_;
                    for (const auto& te : active_taps_) {
                        if (te.start_at <= now && te.release_at > now) {
                            union_keys.insert(te.key);
                        }
                    }
                    if (union_keys != held_physical_) {
                        apply_keyboard_state_locked(union_keys);
                    }
                    if (held_mouse_desired_ != held_mouse_physical_) {
                        apply_mouse_buttons_locked(held_mouse_desired_);
                    }

                    // Smooth micro-stepped relative aim interpolation
                    if (std::abs(rel_rem_x_) >= 0.5 || std::abs(rel_rem_y_) >= 0.5) {
                        const double rem_sec = std::chrono::duration<double>(rel_deadline_ - now).count();
                        if (rem_sec <= 0.002) {
                            rel_frac_x_ += rel_rem_x_;
                            rel_frac_y_ += rel_rem_y_;
                            rel_rem_x_ = 0.0;
                            rel_rem_y_ = 0.0;
                        } else {
                            const double frac = std::clamp(dt_sec / rem_sec, 0.0, 1.0);
                            const double sx = rel_rem_x_ * frac;
                            const double sy = rel_rem_y_ * frac;
                            rel_rem_x_ -= sx;
                            rel_rem_y_ -= sy;
                            rel_frac_x_ += sx;
                            rel_frac_y_ += sy;
                        }
                        int ix = (int)std::trunc(rel_frac_x_);
                        int iy = (int)std::trunc(rel_frac_y_);
                        rel_frac_x_ -= ix;
                        rel_frac_y_ -= iy;
                        if (rel_rem_x_ == 0.0 && std::abs(rel_frac_x_) >= 0.5) {
                            ix += (int)std::lround(rel_frac_x_);
                            rel_frac_x_ = 0.0;
                        }
                        if (rel_rem_y_ == 0.0 && std::abs(rel_frac_y_) >= 0.5) {
                            iy += (int)std::lround(rel_frac_y_);
                            rel_frac_y_ = 0.0;
                        }
                        emit_dx += ix;
                        emit_dy += iy;
                    }

                    // Continuous angular-velocity scanning (yaw_rate / pitch_rate)
                    if (std::abs(cur_yaw_rate_) >= 0.01f || std::abs(cur_pitch_rate_) >= 0.01f) {
                        rate_accum_x_ += (double)cur_yaw_rate_ * mouse_calib_.yaw_counts_per_sec * dt_sec;
                        rate_accum_y_ += (double)cur_pitch_rate_ * mouse_calib_.pitch_counts_per_sec * dt_sec;
                        const int rx = (int)std::trunc(rate_accum_x_);
                        const int ry = (int)std::trunc(rate_accum_y_);
                        rate_accum_x_ -= rx;
                        rate_accum_y_ -= ry;
                        emit_dx += rx;
                        emit_dy += ry;
                    }

                    const bool mouse_active = !held_mouse_desired_.empty() ||
                                              std::abs(rel_rem_x_) >= 0.5 || std::abs(rel_rem_y_) >= 0.5 ||
                                              std::abs(cur_yaw_rate_) >= 0.01f || std::abs(cur_pitch_rate_) >= 0.01f;
                    has_active_lease_ = !held_desired_.empty() || !active_taps_.empty() || cur_gamepad_.active ||
                                        mouse_active || (step_queue_idx_ + 1 < step_queue_.size());
                }
            }
        }

        if (emit_dx != 0 || emit_dy != 0) {
            send_mouse_rel_raw(emit_dx, emit_dy);
        }
        if (!next_chords.empty() || !next_type.empty() || next_has_mouse) {
            execute_immediate_actions(next_chords, std::clamp(next_tap_ms, 20, 400), next_type, next_mouse, next_has_mouse);
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
    }
}

namespace {

void parse_mouse_hold_shorthand(const std::string& raw_mb, MouseAction& m) {
    const std::string mb = to_lower_ascii(raw_mb);
    m.has_hold_buttons = true;
    m.hold_buttons.clear();
    if (mb == "l" || mb == "left") m.hold_buttons.push_back("left");
    else if (mb == "r" || mb == "right") m.hold_buttons.push_back("right");
    else if (mb == "m" || mb == "middle") m.hold_buttons.push_back("middle");
    else if (mb == "lr" || mb == "both") {
        m.hold_buttons.push_back("left");
        m.hold_buttons.push_back("right");
    }
    // "n", "none", "" -> empty hold_buttons (explicitly release held mouse buttons)
}

ActionStep parse_step_object(std::string_view raw) {
    ActionStep s;
    if (auto h = json::find_field_raw(raw, "hold")) s.hold_keys = parse_json_string_array(*h);
    if (auto t = json::find_field_raw(raw, "tap")) s.tap_keys = parse_json_string_array(*t);
    if (auto ms = json::get_int(raw, "tap_ms")) s.tap_ms = (int)*ms;
    if (auto dm = json::get_int(raw, "ms")) s.duration_ms = (int)*dm;
    if (auto dm2 = json::get_int(raw, "lease_ms")) s.duration_ms = (int)*dm2;
    if (auto txt = json::get_string(raw, "type")) s.type_text = *txt;

    if (auto mraw = json::find_field_raw(raw, "mouse")) {
        auto mx = json::get_double(*mraw, "x");
        auto my = json::get_double(*mraw, "y");
        if (mx && my) {
            s.mouse.has_move_abs = true;
            s.mouse.x = *mx;
            s.mouse.y = *my;
            normalize_abs_mouse_coords(s.mouse.x, s.mouse.y);
        }
        auto dx = json::get_int(*mraw, "dx");
        auto dy = json::get_int(*mraw, "dy");
        if (dx || dy) {
            s.mouse.has_move_rel = true;
            s.mouse.dx = (int)dx.value_or(0);
            s.mouse.dy = (int)dy.value_or(0);
        }
        auto rx = json::get_double(*mraw, "rx");
        auto ry = json::get_double(*mraw, "ry");
        if (rx || ry) {
            s.mouse.has_aim_norm = true;
            s.mouse.rx = rx.value_or(0.0);
            s.mouse.ry = ry.value_or(0.0);
        }
        if (auto sm = json::get_int(*mraw, "smooth_ms")) s.mouse.smooth_ms = (int)*sm;
        auto yaw = json::get_double(*mraw, "yaw");
        auto pitch = json::get_double(*mraw, "pitch");
        if (yaw || pitch) {
            s.mouse.has_look_rate = true;
            s.mouse.yaw_rate = (float)yaw.value_or(0.0);
            s.mouse.pitch_rate = (float)pitch.value_or(0.0);
        }
        if (auto mh = json::find_field_raw(*mraw, "hold")) {
            s.mouse.has_hold_buttons = true;
            s.mouse.hold_buttons = parse_json_string_array(*mh);
        }
        if (auto mb = json::get_string(*mraw, "mb")) {
            parse_mouse_hold_shorthand(*mb, s.mouse);
        }
        if (auto clk = json::get_string(*mraw, "click")) s.mouse.click = *clk;
        if (auto db = json::get_string(*mraw, "drag_button")) {
            s.mouse.drag_button = *db;
            s.mouse.drag_x = json::get_double(*mraw, "drag_x").value_or(s.mouse.x);
            s.mouse.drag_y = json::get_double(*mraw, "drag_y").value_or(s.mouse.y);
            normalize_abs_mouse_coords(s.mouse.drag_x, s.mouse.drag_y);
        }
        s.mouse.scroll_y = (int)json::get_int(*mraw, "scroll_y").value_or(0);
        s.mouse.scroll_x = (int)json::get_int(*mraw, "scroll_x").value_or(0);
    }

    // Top-level compact mouse shorthands (minimal tokens for high-Hz MC / CS / OVON schemas)
    if (!s.mouse.has_move_rel) {
        auto dx = json::get_int(raw, "dx");
        auto dy = json::get_int(raw, "dy");
        if (dx || dy) {
            s.mouse.has_move_rel = true;
            s.mouse.dx = (int)dx.value_or(0);
            s.mouse.dy = (int)dy.value_or(0);
        }
    }
    if (!s.mouse.has_aim_norm) {
        auto rx = json::get_double(raw, "rx");
        auto ry = json::get_double(raw, "ry");
        if (rx || ry) {
            s.mouse.has_aim_norm = true;
            s.mouse.rx = rx.value_or(0.0);
            s.mouse.ry = ry.value_or(0.0);
        }
    }
    if (s.mouse.smooth_ms == 0) {
        if (auto sm = json::get_int(raw, "smooth_ms")) s.mouse.smooth_ms = (int)*sm;
    }
    if (!s.mouse.has_look_rate) {
        auto yaw = json::get_double(raw, "yaw");
        auto pitch = json::get_double(raw, "pitch");
        if (yaw || pitch) {
            s.mouse.has_look_rate = true;
            s.mouse.yaw_rate = (float)yaw.value_or(0.0);
            s.mouse.pitch_rate = (float)pitch.value_or(0.0);
        }
    }
    if (!s.mouse.has_hold_buttons) {
        if (auto mh = json::find_field_raw(raw, "mouse_hold")) {
            s.mouse.has_hold_buttons = true;
            s.mouse.hold_buttons = parse_json_string_array(*mh);
        } else if (auto mb = json::get_string(raw, "mb")) {
            parse_mouse_hold_shorthand(*mb, s.mouse);
        }
    }
    if (s.mouse.click.empty()) {
        if (auto clk = json::get_string(raw, "click")) s.mouse.click = *clk;
    }
    if (s.mouse.scroll_y == 0) s.mouse.scroll_y = (int)json::get_int(raw, "scroll_y").value_or(0);
    if (s.mouse.scroll_x == 0) s.mouse.scroll_x = (int)json::get_int(raw, "scroll_x").value_or(0);

    if (auto graw = json::find_field_raw(raw, "gamepad")) {
        auto lx = json::get_double(*graw, "lx");
        auto ly = json::get_double(*graw, "ly");
        auto rx = json::get_double(*graw, "rx");
        auto ry = json::get_double(*graw, "ry");
        auto lt = json::get_double(*graw, "lt");
        auto rt = json::get_double(*graw, "rt");
        auto btns = json::find_field_raw(*graw, "buttons");
        if (lx || ly || rx || ry || lt || rt || btns) {
            s.gamepad.active = true;
            s.gamepad.lx = (float)lx.value_or(0.0);
            s.gamepad.ly = (float)ly.value_or(0.0);
            s.gamepad.rx = (float)rx.value_or(0.0);
            s.gamepad.ry = (float)ry.value_or(0.0);
            s.gamepad.lt = (float)lt.value_or(0.0);
            s.gamepad.rt = (float)rt.value_or(0.0);
            if (btns) s.gamepad.buttons = parse_json_string_array(*btns);
        }
    }
    return s;
}

ActionStep parse_compact_step_string(std::string_view spec) {
    ActionStep s;
    auto trim_sv = [](std::string_view sv) {
        size_t a = 0, b = sv.size();
        while (a < b && std::isspace((unsigned char)sv[a])) ++a;
        while (b > a && std::isspace((unsigned char)sv[b - 1])) --b;
        return sv.substr(a, b - a);
    };
    spec = trim_sv(spec);
    if (spec.empty()) return s;

    std::string_view codes_part = spec;
    const size_t colon = spec.rfind(':');
    if (colon != std::string_view::npos) {
        codes_part = trim_sv(spec.substr(0, colon));
        std::string ms_str(trim_sv(spec.substr(colon + 1)));
        const int parsed_ms = std::atoi(ms_str.c_str());
        if (parsed_ms > 0) s.duration_ms = parsed_ms;
    }

    size_t start = 0;
    while (start < codes_part.size()) {
        const size_t plus = codes_part.find('+', start);
        const std::string_view raw_tok = trim_sv(plus == std::string_view::npos
                                                     ? codes_part.substr(start)
                                                     : codes_part.substr(start, plus - start));
        const std::string tok = to_lower_ascii(std::string(raw_tok));
        if (tok == "l" || tok == "left") s.hold_keys.push_back("left");
        else if (tok == "r" || tok == "right") s.hold_keys.push_back("right");
        else if (tok == "u" || tok == "up") s.hold_keys.push_back("up");
        else if (tok == "dn" || tok == "down") s.hold_keys.push_back("down");
        else if (tok == "jh" || tok == "jump_high") s.tap_keys.push_back("jump_high");
        else if (tok == "jl" || tok == "jump_low" || tok == "j" || tok == "jump") s.tap_keys.push_back("jump_low");
        else if (tok == "a" || tok == "attack") s.tap_keys.push_back("attack");
        else if (tok == "us" || tok == "up_slash") s.tap_keys.push_back("up_slash");
        else if (tok == "pg" || tok == "pogo") s.tap_keys.push_back("pogo");
        else if (tok == "d" || tok == "dash") s.tap_keys.push_back("dash");
        else if (tok == "c" || tok == "cast") s.tap_keys.push_back("cast");
        else if (tok == "dc" || tok == "down_cast") s.tap_keys.push_back("down_cast");
        else if (tok == "uc" || tok == "up_cast") s.tap_keys.push_back("up_cast");
        else if (tok == "hl" || tok == "heal") s.tap_keys.push_back("heal");
        else if (tok == "i" || tok == "interact") s.tap_keys.push_back("interact");
        else if (tok == "m" || tok == "map" || tok == "quick_map") s.tap_keys.push_back("quick_map");
        else if (tok == "w" || tok == "wait" || tok == "noop") { /* explicit wait */ }
        else if (!tok.empty()) s.tap_keys.push_back(tok);

        if (plus == std::string_view::npos) break;
        start = plus + 1;
    }
    return s;
}

std::vector<ActionStep> parse_seq_array(std::string_view raw_arr) {
    std::vector<ActionStep> out;
    size_t pos = 0;
    while (pos < raw_arr.size() && std::isspace((unsigned char)raw_arr[pos])) ++pos;
    if (pos >= raw_arr.size() || raw_arr[pos] != '[') return out;
    ++pos;
    while (pos < raw_arr.size()) {
        while (pos < raw_arr.size() && (std::isspace((unsigned char)raw_arr[pos]) || raw_arr[pos] == ',')) ++pos;
        if (pos >= raw_arr.size() || raw_arr[pos] == ']') break;
        if (raw_arr[pos] == '"') {
            std::string item;
            if (json::parse_json_string(raw_arr, pos, item)) {
                if (!item.empty()) out.push_back(parse_compact_step_string(item));
            } else {
                break;
            }
            continue;
        }
        const size_t start = pos;
        if (!json::skip_value(raw_arr, pos)) break;
        const std::string_view elem = raw_arr.substr(start, pos - start);
        if (!elem.empty() && elem.front() == '{') {
            out.push_back(parse_step_object(elem));
        }
    }
    return out;
}

std::string describe_step(const ActionStep& s) {
    std::ostringstream ss;
    if (!s.hold_keys.empty()) {
        ss << "H[";
        for (size_t i = 0; i < s.hold_keys.size(); ++i) ss << (i ? "," : "") << s.hold_keys[i];
        ss << "]";
    }
    if (!s.tap_keys.empty()) {
        if (ss.tellp() > 0) ss << "+";
        ss << "T[";
        for (size_t i = 0; i < s.tap_keys.size(); ++i) ss << (i ? "," : "") << s.tap_keys[i];
        ss << "]";
    }
    if (!s.type_text.empty()) ss << " type=\"" << s.type_text << "\"";
    if (s.mouse.has_move_abs) ss << " mouse=(" << s.mouse.x << "," << s.mouse.y << ")";
    if (s.mouse.has_move_rel) ss << " mrel=(" << s.mouse.dx << "," << s.mouse.dy << ")";
    if (s.mouse.has_aim_norm) ss << " aim=(" << s.mouse.rx << "," << s.mouse.ry << ")";
    if (s.mouse.has_look_rate) ss << " look=(" << s.mouse.yaw_rate << "," << s.mouse.pitch_rate << ")";
    if (s.mouse.has_hold_buttons && !s.mouse.hold_buttons.empty()) {
        ss << " mhold=[";
        for (size_t i = 0; i < s.mouse.hold_buttons.size(); ++i) ss << (i ? "," : "") << s.mouse.hold_buttons[i];
        ss << "]";
    }
    if (!s.mouse.drag_button.empty()) {
        ss << " drag(" << s.mouse.drag_button << "->" << s.mouse.drag_x << "," << s.mouse.drag_y << ")";
    }
    if (!s.mouse.click.empty()) ss << " click=" << s.mouse.click;
    if (s.mouse.scroll_y != 0) ss << " scroll=" << s.mouse.scroll_y;
    if (s.gamepad.active) ss << " gp";
    if (ss.tellp() == 0) ss << "wait";
    ss << "(" << s.duration_ms << "ms)";
    return ss.str();
}

}  // namespace

ActionCommand InputController::parse_action_json(std::string_view raw) {
    ActionCommand cmd;
    // Closed-loop Stateful Latch JSON: {"m":"L|R|U|DN|S","j":0|1,"a":"N|A|US|PG|D|C|DC|UC|I|HL|M"}
    if (auto mv = json::get_string(raw, "m")) {
        cmd.latch_mode = true;
        cmd.latch_move = *mv;
        cmd.latch_jump = (int)json::get_int(raw, "j").value_or(0);
        cmd.latch_act = json::get_string(raw, "a").value_or("N");
        return cmd;
    }
    const ActionStep top = parse_step_object(raw);
    cmd.hold_keys = top.hold_keys;
    cmd.tap_keys = top.tap_keys;
    cmd.tap_ms = top.tap_ms;
    cmd.lease_ms = top.duration_ms;
    cmd.type_text = top.type_text;
    cmd.mouse = top.mouse;
    cmd.gamepad = top.gamepad;
    if (auto k = json::get_bool(raw, "keep")) cmd.keep_queue = *k;
    if (auto sraw = json::find_field_raw(raw, "seq")) {
        std::string_view sv = *sraw;
        size_t p = 0;
        while (p < sv.size() && std::isspace((unsigned char)sv[p])) ++p;
        if (p < sv.size() && sv[p] == '"') {
            std::string unq;
            if (json::parse_json_string(sv, p, unq)) {
                cmd.seq = parse_seq_array(unq);
            }
        } else {
            cmd.seq = parse_seq_array(sv);
        }
    }
    return cmd;
}

std::string InputController::describe_action(const ActionCommand& cmd) {
    if (cmd.latch_mode) {
        std::ostringstream ss;
        ss << "LATCH[m=" << cmd.latch_move << " j=" << cmd.latch_jump;
        if (!cmd.latch_act.empty() && cmd.latch_act != "N" && cmd.latch_act != "n") {
            ss << " a=" << cmd.latch_act;
        }
        ss << "]";
        return ss.str();
    }
    if (cmd.keep_queue && cmd.seq.empty() && cmd.hold_keys.empty() && cmd.tap_keys.empty()) {
        return "KEEP_SEQ";
    }
    if (!cmd.seq.empty()) {
        std::ostringstream ss;
        ss << "SEQ(" << cmd.seq.size() << "): ";
        for (size_t i = 0; i < cmd.seq.size(); ++i) {
            if (i) ss << " -> ";
            ss << describe_step(cmd.seq[i]);
        }
        return ss.str();
    }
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
    if (cmd.mouse.has_aim_norm) ss << "aim=(" << cmd.mouse.rx << "," << cmd.mouse.ry << ") ";
    if (cmd.mouse.has_look_rate) ss << "look=(" << cmd.mouse.yaw_rate << "," << cmd.mouse.pitch_rate << ") ";
    if (cmd.mouse.has_hold_buttons && !cmd.mouse.hold_buttons.empty()) {
        ss << "mhold=[";
        for (size_t i = 0; i < cmd.mouse.hold_buttons.size(); ++i) ss << (i ? "," : "") << cmd.mouse.hold_buttons[i];
        ss << "] ";
    }
    if (!cmd.mouse.drag_button.empty()) {
        ss << "drag(" << cmd.mouse.drag_button << "->" << cmd.mouse.drag_x << "," << cmd.mouse.drag_y << ") ";
    }
    if (!cmd.mouse.click.empty()) ss << "click=" << cmd.mouse.click << " ";
    if (cmd.mouse.scroll_y != 0) ss << "scroll=" << cmd.mouse.scroll_y << " ";
    if (cmd.gamepad.active) {
        ss << "gp(L=" << cmd.gamepad.lx << "," << cmd.gamepad.ly << " btns=" << cmd.gamepad.buttons.size() << ") ";
    }
    const std::string res = ss.str();
    return res.empty() ? "noop" : res;
}

}  // namespace eh
