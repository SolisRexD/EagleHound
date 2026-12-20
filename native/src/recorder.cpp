#include "recorder.hpp"

#include "dxgi_capture.hpp"
#include "json_util.hpp"
#include "window_target.hpp"

#include <winrt/base.h>

#include <chrono>
#include <cmath>
#include <condition_variable>
#include <deque>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <set>
#include <sstream>
#include <stdexcept>
#include <thread>

namespace eh::record {
namespace {

using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
using json::quote;
namespace fs = std::filesystem;
constexpr auto kFfmpeg = LR"(D:\ffmpeg\bin\ffmpeg.exe)";

void check_fps(int fps) {
    if (fps < 10 || fps > 60) throw std::invalid_argument("record fps must be 10..60");
}

std::string strings(const auto& values) {
    std::string result = "[";
    for (const auto& value : values) {
        if (result.size() > 1) result += ',';
        result += quote(value);
    }
    return result + "]";
}

std::string policy_payload(const ActionCommand& command, int turn, uint64_t observation) {
    std::ostringstream out;
    out << R"({"shadow":true,"turn":)" << turn << R"(,"observation_id":)" << observation;
    auto write_step = [&](const auto& step, int duration) {
        out << R"("hold":)" << strings(step.hold_keys) << R"(,"tap":)" << strings(step.tap_keys)
            << R"(,"ms":)" << duration << R"(,"tap_ms":)" << step.tap_ms;
        const auto& mouse = step.mouse;
        out << R"(,"mouse":{"scroll_x":)" << mouse.scroll_x << R"(,"scroll_y":)" << mouse.scroll_y;
        if (mouse.has_move_rel) out << R"(,"dx":)" << mouse.dx << R"(,"dy":)" << mouse.dy;
        if (mouse.has_move_abs) out << R"(,"x":)" << mouse.x << R"(,"y":)" << mouse.y;
        if (mouse.has_aim_norm) out << R"(,"rx":)" << mouse.rx << R"(,"ry":)" << mouse.ry;
        if (mouse.has_look_rate) out << R"(,"yaw":)" << mouse.yaw_rate << R"(,"pitch":)" << mouse.pitch_rate;
        if (mouse.has_hold_buttons) out << R"(,"hold":)" << strings(mouse.hold_buttons);
        if (!mouse.click.empty()) out << R"(,"click":)" << quote(mouse.click);
        if (!mouse.drag_button.empty())
            out << R"(,"drag_button":)" << quote(mouse.drag_button) << R"(,"drag_x":)" << mouse.drag_x
                << R"(,"drag_y":)" << mouse.drag_y;
        out << R"(,"smooth_ms":)" << mouse.smooth_ms << '}';
        const auto& pad = step.gamepad;
        if (pad.active)
            out << R"(,"gamepad":{"lx":)" << pad.lx << R"(,"ly":)" << pad.ly << R"(,"rx":)" << pad.rx
                << R"(,"ry":)" << pad.ry << R"(,"lt":)" << pad.lt << R"(,"rt":)" << pad.rt
                << R"(,"buttons":)" << strings(pad.buttons) << '}';
    };
    if (command.latch_mode) {
        out << R"(,"m":)" << quote(command.latch_move) << R"(,"j":)" << command.latch_jump
            << R"(,"a":)" << quote(command.latch_act);
    } else {
        out << R"(,"keep":)" << std::boolalpha << command.keep_queue << ',';
        write_step(command, command.lease_ms);
        out << R"(,"seq":[)";
        for (const auto& step : command.seq) {
            if (&step != &command.seq.front()) out << ',';
            out << '{';
            write_step(step, step.duration_ms);
            out << '}';
        }
        out << ']';
    }
    return out.str() + '}';
}

std::string human_payload(const InputEvent& input) {
    if (input.kind == InputEvent::Motion)
        return R"({"dx":)" + std::to_string(input.dx) + R"(,"dy":)" + std::to_string(input.dy) + '}';
    if (input.kind == InputEvent::Wheel)
        return R"({"wheel_x":)" + std::to_string(input.dx) + R"(,"wheel_y":)" + std::to_string(input.dy) + '}';
    return std::string(input.kind == InputEvent::Key ? R"({"key":)" : R"({"button":)") +
           quote(input.control) + R"(,"down":)" + (input.down ? "true}" : "false}");
}

class Encoder {
    winrt::handle pipe_;
    winrt::handle process_;

public:
    Encoder(const fs::path& directory, int width, int height, int fps) {
        SECURITY_ATTRIBUTES security{sizeof(security), nullptr, TRUE};
        winrt::handle read;
        winrt::check_bool(CreatePipe(read.put(), pipe_.put(), &security, 1024 * 1024));
        winrt::check_bool(SetHandleInformation(pipe_.get(), HANDLE_FLAG_INHERIT, 0));
        std::wostringstream args;
        args << L'"' << kFfmpeg << L"\" -nostdin -hide_banner -v error -n -f rawvideo -pix_fmt bgra -video_size "
             << width << L'x' << height << L" -framerate " << fps
             << L" -i pipe:0 -an -c:v libx264 -threads 4 -preset veryfast -tune zerolatency -crf 18"
             << L" -g " << fps << L" -bf 0 -pix_fmt yuv420p -movflags +faststart video_main.mp4";
        auto command = args.str();
        winrt::file_handle log{CreateFileW((directory / L"ffmpeg.log").c_str(), GENERIC_WRITE, FILE_SHARE_READ,
                                           &security, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, nullptr)};
        if (!log) throw std::runtime_error("cannot create FFmpeg log");
        STARTUPINFOEXW start{};
        start.StartupInfo.cb = sizeof(start);
        start.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
        start.StartupInfo.hStdInput = read.get();
        start.StartupInfo.hStdOutput = start.StartupInfo.hStdError = log.get();
        SIZE_T bytes = 0;
        InitializeProcThreadAttributeList(nullptr, 1, 0, &bytes);
        std::vector<BYTE> storage(bytes);
        start.lpAttributeList = reinterpret_cast<LPPROC_THREAD_ATTRIBUTE_LIST>(storage.data());
        winrt::check_bool(InitializeProcThreadAttributeList(start.lpAttributeList, 1, 0, &bytes));
        std::unique_ptr<std::remove_pointer_t<LPPROC_THREAD_ATTRIBUTE_LIST>, decltype(&DeleteProcThreadAttributeList)>
            attributes(start.lpAttributeList, DeleteProcThreadAttributeList);
        HANDLE handles[] = {read.get(), log.get()};
        winrt::check_bool(UpdateProcThreadAttribute(attributes.get(), 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                                   handles, sizeof(handles), nullptr, nullptr));
        PROCESS_INFORMATION child{};
        winrt::check_bool(CreateProcessW(kFfmpeg, command.data(), nullptr, nullptr, TRUE,
                                         CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT, nullptr,
                                         directory.c_str(), &start.StartupInfo, &child));
        process_.attach(child.hProcess);
        CloseHandle(child.hThread);
    }

    void write(const std::vector<uint8_t>& pixels) {
        size_t offset = 0;
        while (offset < pixels.size()) {
            DWORD written = 0;
            if (!WriteFile(pipe_.get(), pixels.data() + offset, static_cast<DWORD>(pixels.size() - offset),
                           &written, nullptr) || !written)
                throw std::runtime_error("FFmpeg pipe closed; see partial episode ffmpeg.log");
            offset += written;
        }
    }

    void finish() {
        pipe_.close();
        if (WaitForSingleObject(process_.get(), 30000) != WAIT_OBJECT_0) {
            TerminateProcess(process_.get(), 1);
            throw std::runtime_error("FFmpeg did not finish within 30 seconds");
        }
        DWORD status = 0;
        winrt::check_bool(GetExitCodeProcess(process_.get(), &status));
        if (status != 0) throw std::runtime_error("FFmpeg failed; see partial episode ffmpeg.log");
    }
};

struct Sample {
    Clock::time_point time;
    bool split = false;
    bool repeat = false;
    int width = 0;
    int height = 0;
    uint64_t id = 0;
    std::vector<uint8_t> bgra;
    std::string fields;
    std::string controls;
};

fs::path next_directory(const fs::path& root) {
    static std::atomic<unsigned> count{0};
    SYSTEMTIME now{};
    GetLocalTime(&now);
    char name[96]{};
    std::snprintf(name, sizeof(name), "eh_%04d%02d%02d_%02d%02d%02d_%03d_%lu_%04u",
                  now.wYear, now.wMonth, now.wDay, now.wHour, now.wMinute, now.wSecond, now.wMilliseconds,
                  GetCurrentProcessId(), ++count);
    return root / name;
}

class Clip {
    const Options& options_;
    fs::path destination_;
    fs::path partial_;
    int width_, height_;
    Clock::time_point origin_;
    std::ofstream events_;
    std::unique_ptr<Encoder> encoder_;
    std::deque<Sample> pending_;
    std::vector<uint8_t> last_pixels_;
    GridSummary last_grid_;
    uint64_t last_id_ = 0;
    std::string last_controls_;
    std::string last_state_;
    int64_t frames_ = 0;
    int64_t repeats_ = 0;
    int64_t tail_holds_ = 0;
    int64_t late_ = 0;
    int64_t early_ = 0;
    double max_error_ = 0;

    double elapsed(const Sample& sample) const {
        return std::chrono::duration<double, std::milli>(sample.time - origin_).count();
    }

    double pts() const { return static_cast<double>(frames_) * 1000.0 / options_.fps; }

    void flush_until(double time) {
        while (!pending_.empty() && elapsed(pending_.front()) <= time) {
            auto& event = pending_.front();
            events_ << R"({"t_ms":)" << elapsed(event) << ',' << event.fields << "}\n";
            if (!event.controls.empty()) last_controls_ = std::move(event.controls);
            pending_.pop_front();
        }
    }

    void write_frame(double time, bool repeat, bool tail = false) {
        flush_until(time);
        const auto grid = repeat && frames_ ? last_grid_ : compute_grid_bgra(last_pixels_.data(), width_, height_);
        const auto diff = frames_ ? compare_grids(last_grid_, grid, 0).mean_diff : 0.0f;
        encoder_->write(last_pixels_);
        events_ << R"({"type":"frame","camera_id":"main","t_ms":)" << time << R"(,"pts_ms":)" << pts()
                << R"(,"frame_idx":)" << frames_ << R"(,"width":)" << width_ << R"(,"height":)" << height_
                << R"(,"diff_score":)" << diff << R"(,"observation_id":)" << last_id_
                << R"(,"repeat":)" << std::boolalpha << repeat << R"(,"tail_hold":)" << tail << "}\n";
        events_ << R"({"type":"proprio","t_ms":)" << time << R"(,"state":{)" << last_controls_
                << last_state_ << "}}\n";
        max_error_ = std::max(max_error_, std::abs(time - pts()));
        last_grid_ = grid;
        ++frames_;
        if (repeat) ++repeats_;
        if (tail) ++tail_holds_;
    }

public:
    Clip(const Options& options, const Sample& first)
        : options_(options), destination_(next_directory(options.root)), partial_(destination_.wstring() + L".partial"),
          width_(first.width), height_(first.height), origin_(first.time) {
        if (!fs::create_directories(partial_)) throw std::runtime_error("episode already exists");
        std::cout << "[REC] Recording " << winrt::to_string(partial_.wstring()) << "\n" << std::flush;
        events_.exceptions(std::ios::failbit | std::ios::badbit);
        events_.open(partial_ / L"events.jsonl", std::ios::binary);
        events_ << std::fixed << std::setprecision(6);
        encoder_ = std::make_unique<Encoder>(partial_, width_, height_, options.fps);
    }

    void append(Sample sample) {
        if (!sample.width) {
            pending_.push_back(std::move(sample));
            if (pending_.size() > 32768) throw std::runtime_error("no video frame to synchronize inputs");
            return;
        }
        if (sample.width != width_ || sample.height != height_)
            throw std::runtime_error("frame size changed within episode");
        const double time = elapsed(sample);
        const auto slot = std::llround(time * options_.fps / 1000.0);
        if (slot < frames_) {
            ++early_;
            return;
        }
        if (slot - frames_ > options_.fps * 2) throw std::runtime_error("video stalled for over two seconds");
        while (frames_ < slot) {
            write_frame(pts(), true);
            ++late_;
        }
        if (!sample.repeat || !frames_) last_pixels_ = std::move(sample.bgra);
        last_id_ = sample.id;
        last_controls_ = std::move(sample.controls);
        last_state_ = std::move(sample.fields);
        write_frame(time, sample.repeat);
    }

    std::vector<uint8_t> take_pixels() { return std::move(last_pixels_); }

    void finish() {
        if (!pending_.empty()) {
            const double tail = elapsed(pending_.back());
            if (tail - pts() > 2000.0) throw std::runtime_error("video stalled before final input");
            while (pts() + 500.0 / options_.fps < tail) write_frame(pts(), true, true);
            write_frame(std::max(pts(), tail), true, true);
        }
        events_.close();
        encoder_->finish();
        if (!fs::file_size(partial_ / L"ffmpeg.log")) fs::remove(partial_ / L"ffmpeg.log");
        const auto& mouse = options_.mouse;
        std::ofstream meta;
        meta.exceptions(std::ios::failbit | std::ios::badbit);
        meta.open(partial_ / L"meta.json", std::ios::binary);
        meta << std::setprecision(15) << R"({"schema_version":"flow_episode_v1","domain":)"
             << quote(options_.controls == GameControls::MouseOnly ? "desktop" : "pc_game")
             << R"(,"body_type":"kbd_mouse","task_prompt":)" << quote(options_.task)
             << R"(,"fps":)" << options_.fps << R"(,"resolution":[)" << width_ << ',' << height_
             << R"(],"streams":{"camera":["main"],"audio":false,"action":true,"proprio":true})"
             << R"(,"mouse_calib":{"counts_per_screen_x":)" << mouse.counts_per_screen_x
             << R"(,"counts_per_screen_y":)" << mouse.counts_per_screen_y
             << R"(,"yaw_counts_per_sec":)" << mouse.yaw_counts_per_sec
             << R"(,"pitch_counts_per_sec":)" << mouse.pitch_counts_per_sec
             << R"(,"smooth_step_ms":)" << mouse.smooth_step_ms << R"(,"drag_step_ms":)" << mouse.drag_step_ms
             << R"(},"window_title":)" << quote(options_.window) << R"(,"profile":)" << quote(options_.profile)
             << R"(,"record_mode":)" << quote(options_.dagger ? "dagger_shadow" : "human")
             << R"(,"source_url":"","license":"","quality_scores":{"frames":)" << frames_
             << R"(,"repeated_frames":)" << repeats_ << R"(,"missed_slots":)" << late_
             << R"(,"tail_hold_frames":)" << tail_holds_
             << R"(,"discarded_same_slot":)" << early_ << R"(,"max_pts_error_ms":)" << max_error_ << "}}\n";
        meta.close();
        fs::rename(partial_, destination_);
        std::cout << "[REC] Saved " << winrt::to_string(destination_.wstring()) << " | frames=" << frames_
                  << " repeats=" << repeats_ << " max_pts_error_ms=" << max_error_ << "\n" << std::flush;
    }
};

}

struct EpisodeWriter::Impl {
    Options options;
    ProprioSource proprio;
    std::mutex mutex;
    std::condition_variable ready;
    std::deque<Sample> queue;
    size_t bytes = 0;
    bool started = false;
    bool rotating = false;
    bool closing = false;
    std::exception_ptr failure;
    std::set<std::string> keys;
    std::set<std::string> buttons;
    Clock::time_point last_override{};
    std::thread worker;

    Impl(Options config, ProprioSource source) : options(std::move(config)), proprio(std::move(source)) {
        check_fps(options.fps);
        if (options.root.empty()) throw std::invalid_argument("record directory cannot be empty");
        options.root = fs::absolute(options.root);
        if (!fs::is_regular_file(kFfmpeg)) throw std::runtime_error("missing D:\\ffmpeg\\bin\\ffmpeg.exe");
        worker = std::thread([this] {
            try {
                write_loop();
            } catch (...) {
                std::lock_guard lock(mutex);
                failure = std::current_exception();
                closing = true;
            }
        });
    }

    void write_loop() {
        std::unique_ptr<Clip> clip;
        for (;;) {
            Sample sample;
            {
                std::unique_lock lock(mutex);
                ready.wait(lock, [&] { return closing || !queue.empty(); });
                if (failure) return;
                if (queue.empty()) break;
                sample = std::move(queue.front());
                queue.pop_front();
                bytes -= sample.bgra.size();
            }
            if (sample.split || !clip) {
                if (clip) clip->finish();
                if (clip && sample.repeat) sample.bgra = clip->take_pixels();
                clip = std::make_unique<Clip>(options, sample);
            }
            clip->append(std::move(sample));
        }
        if (clip) clip->finish();
    }

    void post(Sample sample) {
        if (closing) return;
        if (queue.size() >= 32768 || bytes + sample.bgra.size() > 128 * 1024 * 1024) {
            failure = std::make_exception_ptr(std::runtime_error("record queue full; reduce --max-side or --record-fps"));
            closing = true;
        } else {
            bytes += sample.bgra.size();
            queue.push_back(std::move(sample));
        }
        ready.notify_one();
    }

    std::string held_controls() const {
        return R"("keys":)" + strings(keys) + R"(,"buttons":)" + strings(buttons);
    }

    void event(Clock::time_point when, std::string fields, bool controls_changed = false) {
        Sample sample;
        sample.time = when;
        sample.fields = std::move(fields);
        if (controls_changed) sample.controls = held_controls();
        post(std::move(sample));
    }

    void finish() {
        {
            std::lock_guard lock(mutex);
            closing = true;
        }
        ready.notify_one();
        if (worker.joinable()) worker.join();
    }
};

EpisodeWriter::EpisodeWriter(Options options, ProprioSource proprio)
    : impl_(std::make_unique<Impl>(std::move(options), std::move(proprio))) {}

EpisodeWriter::~EpisodeWriter() {
    impl_->finish();
}

void EpisodeWriter::close() {
    impl_->finish();
    if (impl_->failure) std::rethrow_exception(impl_->failure);
}

void EpisodeWriter::frame(const CapturedFrame& frame, bool repeat) {
    if (frame.width <= 0 || frame.height <= 0 || frame.width % 2 || frame.height % 2 ||
        (!repeat && frame.bgra.size() != static_cast<size_t>(frame.width) * frame.height * 4))
        throw std::invalid_argument("expected an even-sized BGRA frame");
    Sample sample;
    sample.id = frame.frame_id;
    sample.width = frame.width;
    sample.height = frame.height;
    sample.repeat = repeat;
    if (!repeat) sample.bgra = frame.bgra;
    const auto state = impl_->proprio ? impl_->proprio() : std::map<std::string, double>{};
    std::lock_guard lock(impl_->mutex);
    if (impl_->failure) std::rethrow_exception(impl_->failure);
    if (impl_->closing) throw std::logic_error("recording already closed");
    if (repeat && !impl_->started) throw std::invalid_argument("cannot repeat before first frame");
    sample.time = Clock::now();
    if (impl_->rotating) {
        sample.split = true;
        impl_->rotating = false;
        impl_->last_override = {};
    }
    sample.controls = impl_->held_controls();
    for (const auto& [key, value] : state) {
        if (!std::isfinite(value) || key == "keys" || key == "buttons") throw std::invalid_argument("invalid proprio");
        sample.fields += ',' + quote(key) + ':' + std::to_string(value);
    }
    impl_->started = true;
    impl_->post(std::move(sample));
}

void EpisodeWriter::human(const InputEvent& input) {
    std::lock_guard lock(impl_->mutex);
    if (!impl_->started || impl_->closing) return;
    const auto when = Clock::now();
    const bool dagger = impl_->options.dagger;
    if (dagger && (impl_->last_override == Clock::time_point{} || when - impl_->last_override > 500ms))
        impl_->event(when, R"("type":"marker","tag":"human_takeover","note":"physical input during shadow policy")");
    impl_->last_override = when;
    const bool controls_changed = input.kind == InputEvent::Key || input.kind == InputEvent::Button;
    if (controls_changed) {
        auto& held = input.kind == InputEvent::Key ? impl_->keys : impl_->buttons;
        if (input.down) held.insert(input.control);
        else held.erase(input.control);
    }
    impl_->event(when, R"("type":"action","modality":"kbd_mouse","source":)" +
                       quote(dagger ? "dagger_override" : "human") + R"(,"payload":)" + human_payload(input),
                 controls_changed);
}

void EpisodeWriter::policy(const ActionCommand& action, int turn, uint64_t observation) {
    if (!impl_->options.dagger) return;
    const auto modality = action.latch_mode || !action.seq.empty() ? "high_level" :
                          (action.gamepad.active ? "gamepad" : "kbd_mouse");
    std::string fields = R"("type":"action","source":"policy","modality":)" + quote(modality) +
                         R"(,"payload":)" + policy_payload(action, turn, observation);
    std::lock_guard lock(impl_->mutex);
    if (impl_->started && !impl_->closing) impl_->event(Clock::now(), std::move(fields));
}

void EpisodeWriter::split() {
    std::lock_guard lock(impl_->mutex);
    if (impl_->started && !impl_->closing) impl_->rotating = true;
}

void EpisodeWriter::keyframe() {
    std::lock_guard lock(impl_->mutex);
    if (impl_->started && !impl_->closing)
        impl_->event(Clock::now(), R"("type":"marker","tag":"keyframe","note":"F10")");
}

void produce(int fps, std::atomic<bool>& stop, EpisodeWriter& writer, FrameSource frames,
             ActionSource actions, const FrameSink& inference) {
    check_fps(fps);
    std::exception_ptr input_error;
    std::exception_ptr frame_error;
    std::thread input;
    try {
        winrt::handle timer{CreateWaitableTimerExW(nullptr, nullptr, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION,
                                                   TIMER_MODIFY_STATE | SYNCHRONIZE)};
        if (!timer) throw std::runtime_error("high resolution recording timer unavailable");
        uint64_t id = 0;
        int64_t tick = 0;
        int width = 0, height = 0;
        Clock::time_point start{};
        while (!stop.load()) {
            CapturedFrame frame;
            const bool fresh = frames(frame);
            if (stop.load()) break;
            if (!fresh && !id) {
                std::this_thread::sleep_for(2ms);
                continue;
            }
            if (!id) {
                width = frame.width;
                height = frame.height;
            }
            if (!fresh) {
                frame.width = width;
                frame.height = height;
            }
            frame.frame_id = ++id;
            writer.frame(frame, !fresh);
            if (id == 1) {
                start = Clock::now();
                input = std::thread([&] {
                    try {
                        actions(stop, [&](const InputEvent& event) { writer.human(event); });
                    } catch (...) {
                        input_error = std::current_exception();
                        stop.store(true);
                    }
                });
            }
            if (fresh && inference) inference(std::move(frame));
            const auto elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
            tick = std::max(tick + 1, elapsed * fps / 1'000'000'000 + 1);
            LARGE_INTEGER due{};
            due.QuadPart = -std::max<int64_t>(1, (tick * 1'000'000'000 / fps - elapsed) / 100);
            if (!SetWaitableTimer(timer.get(), &due, 0, nullptr, nullptr, FALSE) ||
                WaitForSingleObject(timer.get(), INFINITE) != WAIT_OBJECT_0)
                throw std::runtime_error("recording timer failed");
        }
    } catch (...) {
        frame_error = std::current_exception();
        stop.store(true);
    }
    frames = {};
    if (input.joinable()) input.join();
    writer.close();
    if (input_error) std::rethrow_exception(input_error);
    if (frame_error) std::rethrow_exception(frame_error);
}

namespace {

std::wstring title_of(HWND window) {
    std::wstring title(static_cast<size_t>(GetWindowTextLengthW(window)) + 1, L'\0');
    title.resize(GetWindowTextW(window, title.data(), static_cast<int>(title.size())));
    return title;
}

BOOL CALLBACK find_target(HWND window, LPARAM context) {
    auto& selection = *reinterpret_cast<window::Selection*>(context);
    if (IsWindowVisible(window)) selection.consider(window, title_of(window));
    return !selection.ambiguous;
}

Target select_target(const std::string& title) {
    if (!window::valid_title(title)) throw std::invalid_argument("recording requires --window");
    const auto needle = winrt::to_hstring(title);
    window::Selection selection{needle};
    if (!EnumWindows(find_target, reinterpret_cast<LPARAM>(&selection)) || !selection.handle)
        throw std::runtime_error("recording requires exactly one visible matching window");
    Target target{selection.handle, 0, 0};
    target.thread = GetWindowThreadProcessId(target.window, &target.process);
    if (!target.thread || !target.process || target.process == GetCurrentProcessId())
        throw std::runtime_error("invalid recording target");
    return target;
}

std::wstring image_name(DWORD process) {
    winrt::handle handle{OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, process)};
    if (!handle) return {};
    std::wstring path(32768, L'\0');
    DWORD count = static_cast<DWORD>(path.size());
    if (!QueryFullProcessImageNameW(handle.get(), 0, path.data(), &count)) return {};
    path.resize(count);
    return fs::path(path).filename().wstring();
}

struct Apartment {
    Apartment() { winrt::init_apartment(winrt::apartment_type::multi_threaded); }
    ~Apartment() { winrt::uninit_apartment(); }
};

}

Recorder::Recorder(Options options) : options_(std::move(options)) {}

void Recorder::run(std::atomic<bool>& stop, const FrameSink& inference) try {
    Apartment apartment;
    const auto target = select_target(options_.window);
    options_.controls = controls_for(options_.profile, image_name(target.process));
    std::cout << "[REC] Waiting for consent: focus " << quote(options_.window) << " and press F9.\n"
              << "[REC] " << (options_.dagger ? "Shadow policy + corrections" : "Human only")
              << " | client video + relative mouse"
              << (options_.controls == GameControls::MouseOnly ? " (no keyboard)" : " + game controls only")
              << " | F9 split, F10 mark, F12 or focus loss ends. Avoid private screens and chat.\n" << std::flush;
    bool previous = true;
    while (!stop.load()) {
        if (!IsWindow(target.window)) throw std::runtime_error("recording target closed");
        if (target.active()) {
            if (GetAsyncKeyState(VK_F12) & 0x8000) return;
            const bool down = (GetAsyncKeyState(VK_F9) & 0x8000) != 0;
            if (down && !previous) break;
            previous = down;
        } else {
            previous = true;
        }
        std::this_thread::sleep_for(8ms);
    }
    if (stop.load()) return;
    auto capture = std::make_shared<ScreenCapturer>();
    std::string error;
    if (!capture->init(0, 320, options_.max_side, 320, options_.window, error))
        throw std::runtime_error(error);
    if (!target.active() || select_target(options_.window).window != target.window)
        throw std::runtime_error("recording target changed while arming");
    options_.window = winrt::to_string(title_of(target.window));
    std::cout << "[REC] ACTIVE " << capture->backend_name() << ' ' << capture->target_width() << 'x'
              << capture->target_height() << " @ " << options_.fps << "Hz\n" << std::flush;
    auto writer = std::make_shared<EpisodeWriter>(options_);
    auto actions = raw_input_hook(target, options_.controls, [&] { writer->split(); }, [&] { writer->keyframe(); });
    FrameSource frames = [capture = std::move(capture), target, &stop](CapturedFrame& frame) {
        if (!target.active()) {
            stop.store(true);
            return false;
        }
        std::string message;
        const int result = capture->capture(0, frame.bgra, frame.width, frame.height, message);
        if (!target.active()) {
            stop.store(true);
            return false;
        }
        if (result < 0) throw std::runtime_error(message);
        return result == 1;
    };
    active_.store(writer);
    produce(options_.fps, stop, *writer, std::move(frames), std::move(actions), inference);
    active_.store(nullptr);
} catch (const winrt::hresult_error& error) {
    throw std::runtime_error(winrt::to_string(error.message()));
}

void Recorder::policy(const ActionCommand& command, int turn, uint64_t observation) {
    if (auto writer = active_.load()) writer->policy(command, turn, observation);
}

}
