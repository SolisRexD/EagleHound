#include "raw_input_hook.hpp"

#include <array>
#include <cstdio>
#include <set>
#include <stdexcept>
#include <utility>

namespace eh::record {

bool Target::active() const {
    DWORD owner = 0;
    if (!window || GetForegroundWindow() != window || !IsWindowVisible(window) || IsIconic(window) ||
        GetWindowThreadProcessId(window, &owner) != thread || owner != process) return false;
    GUITHREADINFO info{sizeof(info)};
    if (!GetGUIThreadInfo(thread, &info) || info.hwndCaret) return false;
    wchar_t name[128]{};
    if (info.hwndFocus && GetClassNameW(info.hwndFocus, name, 128) &&
        (FindStringOrdinal(FIND_FROMSTART, name, -1, L"edit", -1, TRUE) >= 0 ||
         FindStringOrdinal(FIND_FROMSTART, name, -1, L"password", -1, TRUE) >= 0)) return false;
    return true;
}

GameControls controls_for(std::string_view profile, std::wstring_view executable) {
    auto is = [&](const wchar_t* name) {
        return CompareStringOrdinal(executable.data(), static_cast<int>(executable.size()), name, -1, TRUE) == CSTR_EQUAL;
    };
    if (profile == "minecraft_nav" && (is(L"javaw.exe") || is(L"Minecraft.Windows.exe")))
        return GameControls::Minecraft;
    if (profile == "cs_range" && is(L"cs2.exe")) return GameControls::Range;
    if (profile.starts_with("hollow_knight") && (is(L"hollow_knight.exe") || is(L"Hollow Knight.exe")))
        return GameControls::HollowKnight;
    return GameControls::MouseOnly;
}

const char* game_control(GameControls game, USHORT key) {
    if (game == GameControls::MouseOnly) return nullptr;
    if (game == GameControls::HollowKnight) {
        switch (key) {
            case VK_LEFT: return "left";
            case VK_RIGHT: return "right";
            case VK_UP: return "up";
            case VK_DOWN: return "down";
            case 'Z': return "z";
            case 'X': return "x";
            case 'C': return "c";
            case 'A': return "a";
            case 'F': return "f";
            case 'S': return "s";
            case 'D': return "d";
            default: return nullptr;
        }
    }
    switch (key) {
        case 'W': return "w";
        case 'A': return "a";
        case 'S': return "s";
        case 'D': return "d";
        case 'E': return "e";
        case 'R': return game == GameControls::Range ? "r" : nullptr;
        case VK_SPACE: return "space";
        case VK_CONTROL: return "ctrl";
        case VK_SHIFT: return "shift";
        default: return nullptr;
    }
}

void relative_mouse(const RAWMOUSE& mouse, const ActionSink& sink) {
    if (!(mouse.usFlags & MOUSE_MOVE_ABSOLUTE) && (mouse.lLastX || mouse.lLastY))
        sink({InputEvent::Motion, {}, false, static_cast<int>(mouse.lLastX), static_cast<int>(mouse.lLastY)});
    struct Button { USHORT press, release; const char* name; };
    static constexpr Button buttons[] = {
        {RI_MOUSE_LEFT_BUTTON_DOWN, RI_MOUSE_LEFT_BUTTON_UP, "left"},
        {RI_MOUSE_RIGHT_BUTTON_DOWN, RI_MOUSE_RIGHT_BUTTON_UP, "right"},
        {RI_MOUSE_MIDDLE_BUTTON_DOWN, RI_MOUSE_MIDDLE_BUTTON_UP, "middle"},
        {RI_MOUSE_BUTTON_4_DOWN, RI_MOUSE_BUTTON_4_UP, "x1"},
        {RI_MOUSE_BUTTON_5_DOWN, RI_MOUSE_BUTTON_5_UP, "x2"}
    };
    for (const auto& button : buttons) {
        if (mouse.usButtonFlags & button.press) sink({InputEvent::Button, button.name, true});
        if (mouse.usButtonFlags & button.release) sink({InputEvent::Button, button.name, false});
    }
    const int delta = static_cast<SHORT>(mouse.usButtonData);
    if (mouse.usButtonFlags & RI_MOUSE_WHEEL) sink({InputEvent::Wheel, {}, false, 0, delta});
    if (mouse.usButtonFlags & RI_MOUSE_HWHEEL) sink({InputEvent::Wheel, {}, false, delta, 0});
}

namespace {

struct Subscription {
    HWND sink = nullptr;
    UINT count = 0;
    std::array<RAWINPUTDEVICE, 2> devices{{{1, 2, RIDEV_INPUTSINK, nullptr}, {1, 6, RIDEV_INPUTSINK, nullptr}}};

    void start(GameControls game) {
        sink = CreateWindowExW(0, L"STATIC", L"EagleHound recording", 0, 0, 0, 0, 0,
                              HWND_MESSAGE, nullptr, GetModuleHandleW(nullptr), nullptr);
        if (!sink) throw std::runtime_error("cannot create Raw Input receiver");
        for (auto& device : devices) device.hwndTarget = sink;
        const UINT requested = game == GameControls::MouseOnly ? 1 : 2;
        if (!RegisterRawInputDevices(devices.data(), requested, sizeof(RAWINPUTDEVICE)))
            throw std::runtime_error("cannot register foreground recording input");
        count = requested;
    }

    ~Subscription() {
        for (auto& device : devices) {
            device.dwFlags = RIDEV_REMOVE;
            device.hwndTarget = nullptr;
        }
        if (count && !RegisterRawInputDevices(devices.data(), count, sizeof(RAWINPUTDEVICE)))
            std::fprintf(stderr, "[REC] Raw Input release failed: %lu\n", GetLastError());
        if (sink) DestroyWindow(sink);
    }
};

bool chat_key(GameControls game, USHORT key) {
    return key == VK_RETURN || key == VK_OEM_3 ||
           (game == GameControls::Minecraft && (key == 'T' || key == VK_OEM_2)) ||
           (game == GameControls::Range && (key == 'Y' || key == 'U'));
}

}

ActionSource raw_input_hook(Target target, GameControls game,
                            std::function<void()> split, std::function<void()> keyframe) {
    return [target, game, split = std::move(split), keyframe = std::move(keyframe)]
           (std::atomic<bool>& stop, const ActionSink& sink) {
        if (stop.load() || !target.active()) {
            stop.store(true);
            return;
        }
        Subscription input;
        input.start(game);
        std::set<USHORT> pressed;
        bool previous_split = true;
        bool previous_marker = false;
        while (!stop.load() && target.active()) {
            const bool split_down = (GetAsyncKeyState(VK_F9) & 0x8000) != 0;
            const bool mark_down = (GetAsyncKeyState(VK_F10) & 0x8000) != 0;
            if (GetAsyncKeyState(VK_F12) & 0x8000) break;
            if (split_down && !previous_split) split();
            if (mark_down && !previous_marker) keyframe();
            previous_split = split_down;
            previous_marker = mark_down;
            MSG message{};
            if (!PeekMessageW(&message, input.sink, WM_INPUT, WM_INPUT, PM_REMOVE)) {
                MsgWaitForMultipleObjectsEx(0, nullptr, 5, QS_RAWINPUT, MWMO_INPUTAVAILABLE);
                continue;
            }
            if (message.message != WM_INPUT || !target.active()) break;
            RAWINPUT data{};
            UINT size = sizeof(data);
            const UINT copied = GetRawInputData(reinterpret_cast<HRAWINPUT>(message.lParam), RID_INPUT,
                                                &data, &size, sizeof(RAWINPUTHEADER));
            DefWindowProcW(input.sink, WM_INPUT, message.wParam, message.lParam);
            if (copied == static_cast<UINT>(-1)) throw std::runtime_error("GetRawInputData failed");
            if (!data.header.hDevice) continue;
            if (data.header.dwType == RIM_TYPEMOUSE) {
                relative_mouse(data.data.mouse, sink);
            } else if (data.header.dwType == RIM_TYPEKEYBOARD && game != GameControls::MouseOnly) {
                const auto key = data.data.keyboard.VKey;
                const bool down = !(data.data.keyboard.Flags & RI_KEY_BREAK);
                if (down && chat_key(game, key)) break;
                const char* control = game_control(game, key);
                if (!control) continue;
                if (down ? pressed.insert(key).second : pressed.erase(key) != 0)
                    sink({InputEvent::Key, control, down});
            }
        }
        stop.store(true);
    };
}

}
