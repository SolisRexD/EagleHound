#pragma once

#include <windows.h>

#include <atomic>
#include <functional>
#include <string>
#include <string_view>

namespace eh::record {

enum class GameControls { MouseOnly, Minecraft, Range, HollowKnight };

struct InputEvent {
    enum Kind { Key, Button, Motion, Wheel } kind;
    std::string control;
    bool down = false;
    int dx = 0;
    int dy = 0;
};

struct Target {
    HWND window;
    DWORD process;
    DWORD thread;

    bool active() const;
};

using ActionSink = std::function<void(const InputEvent&)>;
using ActionSource = std::function<void(std::atomic<bool>& stop, const ActionSink&)>;

GameControls controls_for(std::string_view profile, std::wstring_view executable);
const char* game_control(GameControls game, USHORT key);
void relative_mouse(const RAWMOUSE& mouse, const ActionSink& sink);
ActionSource raw_input_hook(Target target, GameControls game,
                            std::function<void()> split, std::function<void()> keyframe);

}
