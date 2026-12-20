#pragma once

#include "input_controller.hpp"
#include "raw_input_hook.hpp"
#include "ring_buffer.hpp"

#include <atomic>
#include <filesystem>
#include <functional>
#include <memory>
#include <string>

namespace eh::record {

struct Options {
    std::filesystem::path root = L"runs/episodes";
    int fps = 24;
    int max_side = 0;
    bool dagger = false;
    std::string window;
    std::string profile;
    std::string task;
    MouseCalib mouse;
    GameControls controls = GameControls::MouseOnly;
};

using FrameSource = std::function<bool(CapturedFrame&)>;
using FrameSink = std::function<void(CapturedFrame&&)>;
using ProprioSource = std::function<std::map<std::string, double>()>;

class EpisodeWriter {
public:
    explicit EpisodeWriter(Options options, ProprioSource proprio = {});
    ~EpisodeWriter();
    EpisodeWriter(const EpisodeWriter&) = delete;
    EpisodeWriter& operator=(const EpisodeWriter&) = delete;

    void frame(const CapturedFrame& frame, bool repeat = false);
    void human(const InputEvent& input);
    void policy(const ActionCommand& action, int turn, uint64_t observation);
    void split();
    void keyframe();
    void close();

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

void produce(int fps, std::atomic<bool>& stop, EpisodeWriter& writer, FrameSource frames,
             ActionSource actions, const FrameSink& inference = {});

class Recorder {
public:
    explicit Recorder(Options options);
    void run(std::atomic<bool>& stop, const FrameSink& inference = {});
    void policy(const ActionCommand& command, int turn, uint64_t observation);

private:
    Options options_;
    std::atomic<std::shared_ptr<EpisodeWriter>> active_;
};

}
