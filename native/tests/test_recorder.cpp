#ifdef NDEBUG
#undef NDEBUG
#endif

#include "recorder.hpp"
#include "json_util.hpp"

#include <cassert>
#include <fstream>
#include <iostream>
#include <thread>

namespace {

using namespace eh::record;
using namespace std::chrono_literals;
namespace fs = std::filesystem;

void controls() {
    assert(controls_for("minecraft_nav", L"javaw.exe") == GameControls::Minecraft);
    assert(controls_for("minecraft_nav", L"chrome.exe") == GameControls::MouseOnly);
    assert(controls_for("desktop_control", L"cs2.exe") == GameControls::MouseOnly);
    assert(controls_for("cs_range", L"cs2.exe") == GameControls::Range);
    assert(controls_for("hollow_knight_play", L"HOLLOW_KNIGHT.EXE") == GameControls::HollowKnight);
    assert(!game_control(GameControls::MouseOnly, 'W'));
    assert(!game_control(GameControls::Minecraft, VK_F9));
    assert(!game_control(GameControls::Minecraft, 'T'));
    assert(!game_control(GameControls::Range, VK_RETURN));
    assert(std::string_view(game_control(GameControls::Minecraft, 'W')) == "w");
    assert(std::string_view(game_control(GameControls::HollowKnight, 'Z')) == "z");
    RAWMOUSE mouse{};
    mouse.lLastX = -12;
    mouse.lLastY = 15;
    mouse.usButtonFlags = RI_MOUSE_WHEEL | RI_MOUSE_LEFT_BUTTON_DOWN | RI_MOUSE_BUTTON_4_UP;
    mouse.usButtonData = static_cast<USHORT>(-WHEEL_DELTA);
    std::vector<InputEvent> events;
    auto accept = [&](const InputEvent& event) { events.push_back(event); };
    relative_mouse(mouse, accept);
    assert(events.size() == 4);
    assert(events[0].dx == -12 && events[0].dy == 15);
    assert(events[1].control == "left" && events[1].down);
    assert(events[2].control == "x1" && !events[2].down);
    assert(events[3].kind == InputEvent::Wheel && events[3].dy == -120);
    mouse.usFlags = MOUSE_MOVE_ABSOLUTE;
    mouse.usButtonFlags = 0;
    relative_mouse(mouse, accept);
    assert(events.size() == 4);
}

void invalid_samples(const fs::path& root) {
    Options options;
    options.root = root;
    for (const int fps : {9, 61}) {
        options.fps = fps;
        try {
            EpisodeWriter invalid(options);
            assert(false);
        } catch (const std::invalid_argument&) {}
    }
    options.fps = 10;
    EpisodeWriter writer(options);
    eh::CapturedFrame frame;
    frame.width = frame.height = 16;
    for (bool repeat : {true, false}) {
        try {
            writer.frame(frame, repeat);
            assert(false);
        } catch (const std::invalid_argument&) {}
    }
    writer.close();
    assert(!fs::exists(root));
}

void pixels(eh::CapturedFrame& frame, int index, bool pressed) {
    frame.width = 320;
    frame.height = 192;
    frame.bgra.assign(static_cast<size_t>(frame.width) * frame.height * 4, 255);
    for (int row = 0; row < frame.height; ++row) {
        for (int col = 0; col < frame.width; ++col) {
            const auto offset = (static_cast<size_t>(row) * frame.width + col) * 4;
            const bool target = std::abs(col - (index * 7 % frame.width)) < 15 && row > 64 && row < 128;
            const bool indicator = col < 48 && row < 48 && pressed;
            frame.bgra[offset] = indicator ? 255 : 24;
            frame.bgra[offset + 1] = indicator || target ? 255 : 32;
            frame.bgra[offset + 2] = indicator ? 255 : 48;
        }
    }
}

std::string read_file(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    assert(input);
    return {std::istreambuf_iterator<char>(input), {}};
}

void release_before_cut_and_stop(const fs::path& root) {
    Options options;
    options.root = root;
    options.dagger = true;
    options.controls = GameControls::Minecraft;
    options.profile = "synthetic";
    options.window = "Synthetic trailing release";
    EpisodeWriter writer(options);
    eh::CapturedFrame frame;
    pixels(frame, 1, true);
    frame.frame_id = 1;
    writer.frame(frame);
    writer.human({InputEvent::Button, "left", true});
    std::this_thread::sleep_for(45479us);
    writer.human({InputEvent::Button, "left", false});
    writer.split();
    frame.frame_id = 2;
    writer.frame(frame, true);
    writer.human({InputEvent::Key, "w", true});
    std::this_thread::sleep_for(97ms);
    writer.human({InputEvent::Key, "w", false});
    writer.close();

    const double period = 1000.0 / options.fps;
    int clips = 0;
    for (const auto& entry : fs::directory_iterator(root)) {
        const auto clip = entry.path();
        assert(clip.extension() != ".partial");
        const auto meta = read_file(clip / "meta.json");
        assert(meta.find(R"("tail_hold_frames":0)") == std::string::npos);
        std::istringstream events(read_file(clip / "events.jsonl"));
        std::string row;
        double previous = -1, release = -1, last_pts = -1, last_frame = -1;
        bool released = false;
        while (std::getline(events, row)) {
            const auto stamp = eh::json::get_double(row, "t_ms").value();
            assert(stamp >= previous);
            previous = stamp;
            const auto kind = eh::json::get_string(row, "type");
            if (kind == "action" && row.find(R"("down":false)") != std::string::npos) release = stamp;
            if (kind == "frame") {
                last_frame = stamp;
                last_pts = eh::json::get_double(row, "pts_ms").value();
                if (stamp > 0) {
                    assert(eh::json::get_bool(row, "repeat").value());
                    assert(eh::json::get_bool(row, "tail_hold").value());
                }
            }
            if (kind == "proprio")
                released = row.find(R"("keys":[],"buttons":[])") != std::string::npos;
        }
        assert(release > period && last_frame >= release && std::abs(last_pts - release) < period);
        assert(released);
        ++clips;
    }
    assert(clips == 2);
}

void synthetic(const fs::path& root, bool dagger) {
    Options options;
    options.root = root;
    options.profile = "synthetic";
    options.window = "Synthetic \"同步\"";
    if (!dagger) options.task = "Synthetic action alignment test";
    options.controls = GameControls::Minecraft;
    options.dagger = dagger;
    options.fps = dagger ? 24 : 60;
    options.mouse.counts_per_screen_x = 1366.5;
    EpisodeWriter writer(options, [] { return std::map<std::string, double>{{"test_speed", 7.25}}; });
    std::atomic<bool> stop{false};
    int counter = 0;
    int sent = 0;
    bool pressed = false;
    FrameSource source = [&](eh::CapturedFrame& frame) {
        const int number = counter++;
        if (number == (dagger ? 60 : 12)) {
            stop.store(true);
            return false;
        }
        if (dagger && number == 47) writer.split();
        if (number == 3) writer.keyframe();
        if (number > 0 && number % 6 == 0) {
            pressed = !pressed;
            writer.human({InputEvent::Button, "left", pressed});
        }
        if (!dagger && number == 4) return false;
        pixels(frame, number, pressed);
        return true;
    };
    ActionSource actions = [](std::atomic<bool>&, const ActionSink& send) {
        send({InputEvent::Key, "w", true});
        send({InputEvent::Motion, {}, false, -7, 3});
        send({InputEvent::Key, "w", false});
    };
    FrameSink model = [&](eh::CapturedFrame&& frame) {
        ++sent;
        if (sent != 2) return;
        eh::ActionCommand proposal;
        proposal.hold_keys = {"fwd"};
        proposal.mouse.has_move_rel = true;
        proposal.mouse.dx = 9;
        proposal.type_text = "OMIT_SENSITIVE_TEXT";
        proposal.seq.emplace_back().type_text = "OMIT_SENSITIVE_TEXT";
        writer.policy(proposal, 7, frame.frame_id);
    };
    produce(options.fps, stop, writer, source, actions, model);
    assert(sent == (dagger ? 60 : 11));
    std::vector<fs::path> clips;
    for (const auto& entry : fs::directory_iterator(root)) {
        assert(entry.path().extension() != ".partial");
        clips.push_back(entry.path());
    }
    std::sort(clips.begin(), clips.end());
    assert(clips.size() == (dagger ? 2u : 1u));
    for (const auto& clip : clips) {
        assert(fs::file_size(clip / "video_main.mp4") > 0);
        const auto meta = read_file(clip / "meta.json");
        assert(eh::json::get_string(meta, "schema_version") == "flow_episode_v1");
        assert(eh::json::get_string(meta, "task_prompt") == options.task);
        assert(eh::json::get_string(meta, "window_title") == options.window);
        assert(eh::json::get_int(meta, "fps") == options.fps);
        assert(meta.find("1366.5") != std::string::npos);
        const auto content = read_file(clip / "events.jsonl");
        const auto has = [&](std::string_view text) { return content.find(text) != std::string::npos; };
        assert(!has("OMIT_SENSITIVE_TEXT"));
        assert(has(R"("test_speed":7.25)"));
        assert(has(dagger ? R"("source":"dagger_override")" : R"("source":"human")"));
        if (clip == clips.front()) {
            assert(has(R"("tag":"keyframe")"));
            assert(has(R"("tag":"human_takeover")") == dagger);
            assert(has(R"("source":"policy")") == dagger);
            assert(has(R"("observation_id":2,"keep")") == dagger);
            assert(has(R"("dx":-7,"dy":3)"));
        }
        std::istringstream stream(content);
        std::string row;
        double previous = -1;
        int index = 0;
        while (std::getline(stream, row)) {
            const auto time = eh::json::get_double(row, "t_ms").value();
            assert(time >= 0 && time >= previous);
            previous = time;
            if (eh::json::get_string(row, "type") != "frame") continue;
            const auto pts = eh::json::get_double(row, "pts_ms").value();
            assert(eh::json::get_int(row, "frame_idx") == index);
            assert(std::abs(pts - index * 1000.0 / options.fps) < 0.001);
            assert(std::abs(time - pts) < 1000.0 / options.fps);
            ++index;
        }
        assert(index > 0);
    }
}

}

int main() {
    std::wstring executable(32768, L'\0');
    executable.resize(GetModuleFileNameW(nullptr, executable.data(), static_cast<DWORD>(executable.size())));
    const auto root = fs::path(executable).parent_path() / "recorder_samples" /
                      (std::to_string(GetCurrentProcessId()) + "_" + std::to_string(GetTickCount64()));
    controls();
    invalid_samples(root / "invalid");
    synthetic(root / "dagger", true);
    synthetic(root / "human", false);
    release_before_cut_and_stop(root / "tail");
    std::cout << "Recorder tests passed; synthetic samples: " << root << '\n';
}
