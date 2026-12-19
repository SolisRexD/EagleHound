#pragma once

#include <string>
#include <vector>

#ifdef _WIN32
#include <windows.h>
#endif

namespace eh {

// Domain-agnostic actuator interface for future real-time game/desktop/robot control.
class Actuator {
public:
    virtual ~Actuator() = default;
    virtual bool key_down(const std::string& key) = 0;
    virtual bool key_up(const std::string& key) = 0;
    virtual void release_all() = 0;
};

#ifdef _WIN32
class Win32InputActuator final : public Actuator {
public:
    ~Win32InputActuator() override { release_all(); }

    bool key_down(const std::string& key) override {
        const WORD vk = resolve_vk(key);
        if (!vk) return false;
        INPUT in{};
        in.type = INPUT_KEYBOARD;
        in.ki.wVk = vk;
        if (SendInput(1, &in, sizeof(INPUT)) != 1) return false;
        held_.push_back(vk);
        return true;
    }

    bool key_up(const std::string& key) override {
        const WORD vk = resolve_vk(key);
        if (!vk) return false;
        INPUT in{};
        in.type = INPUT_KEYBOARD;
        in.ki.wVk = vk;
        in.ki.dwFlags = KEYEVENTF_KEYUP;
        return SendInput(1, &in, sizeof(INPUT)) == 1;
    }

    void release_all() override {
        for (auto it = held_.rbegin(); it != held_.rend(); ++it) {
            INPUT in{};
            in.type = INPUT_KEYBOARD;
            in.ki.wVk = *it;
            in.ki.dwFlags = KEYEVENTF_KEYUP;
            SendInput(1, &in, sizeof(INPUT));
        }
        held_.clear();
    }

private:
    static WORD resolve_vk(const std::string& key) {
        if (key.size() == 1) {
            char c = key[0];
            if (c >= 'a' && c <= 'z') return (WORD)(c - 'a' + 'A');
            if ((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')) return (WORD)c;
        }
        if (key == "space") return VK_SPACE;
        if (key == "left") return VK_LEFT;
        if (key == "right") return VK_RIGHT;
        if (key == "up") return VK_UP;
        if (key == "down") return VK_DOWN;
        if (key == "enter") return VK_RETURN;
        if (key == "esc") return VK_ESCAPE;
        if (key == "tab") return VK_TAB;
        if (key == "shift") return VK_SHIFT;
        if (key == "ctrl") return VK_CONTROL;
        if (key == "alt") return VK_MENU;
        return 0;
    }

    std::vector<WORD> held_;
};
#endif

}  // namespace eh
