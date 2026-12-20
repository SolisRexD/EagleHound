#include "dxgi_capture.hpp"
#include "window_target.hpp"

#include <d3d11.h>
#include <d3dcompiler.h>
#include <dwmapi.h>
#include <dxgi1_2.h>
#include <objbase.h>
#include <shellscalingapi.h>
#include <wincodec.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Graphics.Capture.h>
#include <winrt/Windows.Graphics.DirectX.Direct3D11.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.interop.h>
#include <wrl/client.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <cstring>

using Microsoft::WRL::ComPtr;

namespace eh {

void enable_per_monitor_dpi_awareness() {
    static bool done = false;
    if (done) return;
    done = true;
    if (SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)) return;
    if (SUCCEEDED(SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE))) return;
    SetProcessDPIAware();
}

namespace {

constexpr const char* kDownscaleHLSL = R"(
Texture2D srcTex : register(t0);
SamplerState linSamp : register(s0);

struct VSOut {
    float4 pos : SV_Position;
    float2 uv  : TEXCOORD0;
};

VSOut VSMain(uint id : SV_VertexID) {
    VSOut o;
    float2 uv = float2((id << 1) & 2, id & 2);
    o.uv = uv;
    o.pos = float4(uv.x * 2.0 - 1.0, 1.0 - uv.y * 2.0, 0.0, 1.0);
    return o;
}

float4 PSMain(VSOut i) : SV_Target {
    return srcTex.Sample(linSamp, i.uv);
}
)";

// Align dimensions to multiples of 32 (Qwen4 patch=16 * merge=2) so Basalt server skips CPU bicubic resize!
void compute_target_size(int sw, int sh, int max_side, int& dw, int& dh) {
    dw = sw;
    dh = sh;
    if (max_side > 0 && std::max(sw, sh) > max_side) {
        const double scale = (double)max_side / (double)std::max(sw, sh);
        dw = std::max(32, (int)std::lround(sw * scale));
        dh = std::max(32, (int)std::lround(sh * scale));
    }
    dw = std::max(32, ((dw + 16) / 32) * 32);
    dh = std::max(32, ((dh + 16) / 32) * 32);
}

namespace wgc = winrt::Windows::Graphics::Capture;
namespace graphics = winrt::Windows::Graphics;

std::wstring window_text(HWND hwnd) {
    const int length = GetWindowTextLengthW(hwnd);
    if (length <= 0) return {};
    std::wstring title(static_cast<size_t>(length) + 1, L'\0');
    title.resize(static_cast<size_t>(GetWindowTextW(hwnd, title.data(), length + 1)));
    return title;
}

BOOL CALLBACK enum_win_proc(HWND hwnd, LPARAM lparam) {
    auto& selection = *reinterpret_cast<window::Selection*>(lparam);
    if (!IsWindowVisible(hwnd)) return TRUE;
    selection.consider(hwnd, window_text(hwnd));
    return !selection.ambiguous;
}

struct WindowSource {
    std::wstring needle;
    HWND hwnd = nullptr;
    DWORD pid = 0;
    DWORD tid = 0;
    graphics::SizeInt32 size{};
    window::Crop crop{};
    wgc::GraphicsCaptureItem item{nullptr};
    wgc::Direct3D11CaptureFramePool pool{nullptr};
    wgc::GraphicsCaptureSession session{nullptr};
    ComPtr<ID3D11Texture2D> client_tex;
    ULONGLONG started_at = 0;
    bool received_frame = false;

    ~WindowSource() {
        try {
            if (session) session.Close();
            if (pool) pool.Close();
        } catch (const winrt::hresult_error& error) {
            std::fprintf(stderr, "[CAPTURE] WGC close failed (0x%08X)\n", static_cast<unsigned>(error.code()));
        }
    }

    bool check_target(CaptureBounds& bounds, std::string& err) {
        DWORD owner = 0;
        if (!tid || GetWindowThreadProcessId(hwnd, &owner) != tid || owner != pid ||
            !window::Selection{needle}.matches(window_text(hwnd))) {
            err = "window closed, replaced or title no longer matches";
            return false;
        }
        DWORD cloaked = 0;
        if (!IsWindowVisible(hwnd) || IsIconic(hwnd) ||
            FAILED(DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, &cloaked, sizeof(cloaked))) || cloaked) {
            err = "window hidden, minimized or cloaked; restore it and restart";
            return false;
        }
        DWORD affinity = WDA_NONE;
        if (GetWindowDisplayAffinity(hwnd, &affinity) && affinity != WDA_NONE) {
            err = "window is protected against capture";
            return false;
        }
        RECT frame{}, client{};
        if (FAILED(DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, &frame, sizeof(frame))) ||
            !GetClientRect(hwnd, &client)) {
            err = "cannot query window frame and client area";
            return false;
        }
        SetLastError(ERROR_SUCCESS);
        if (!MapWindowPoints(hwnd, nullptr, reinterpret_cast<POINT*>(&client), 2) && GetLastError() != ERROR_SUCCESS) {
            err = "cannot map window client area to physical pixels";
            return false;
        }
        const auto current = window::client_crop(frame, client, size.Width, size.Height);
        if (!current || (crop.width && *current != crop)) {
            err = "window frame or client crop changed or does not match WGC; restart at a stable size";
            return false;
        }
        crop = *current;
        bounds = {client.left, client.top, crop.width, crop.height};
        return true;
    }

    bool select_target(const std::string& title, CaptureBounds& bounds, std::string& err) {
        const int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, title.c_str(), -1, nullptr, 0);
        if (!window::valid_title(title) || count <= 1) {
            err = "invalid UTF-8 window title";
            return false;
        }
        needle.resize(static_cast<size_t>(count));
        MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, title.c_str(), -1, needle.data(), count);
        needle.pop_back();
        window::Selection selection{needle};
        if (!EnumWindows(enum_win_proc, reinterpret_cast<LPARAM>(&selection)) || !selection.handle) {
            err = selection.ambiguous ? "multiple windows match; use a more specific title: " + title
                                      : "cannot find a visible window matching: " + title;
            return false;
        }
        hwnd = selection.handle;
        tid = GetWindowThreadProcessId(hwnd, &pid);
        if (GetAwarenessFromDpiAwarenessContext(GetThreadDpiAwarenessContext()) != DPI_AWARENESS_PER_MONITOR_AWARE ||
            !wgc::GraphicsCaptureSession::IsSupported()) {
            err = "window capture requires per-monitor DPI awareness and Windows Graphics Capture";
            return false;
        }
        auto factory = winrt::get_activation_factory<wgc::GraphicsCaptureItem, IGraphicsCaptureItemInterop>();
        winrt::check_hresult(factory->CreateForWindow(hwnd, winrt::guid_of<wgc::GraphicsCaptureItem>(),
                                                     winrt::put_abi(item)));
        size = item.Size();
        return check_target(bounds, err);
    }

    void init_session(ID3D11Device* device) {
        ComPtr<IDXGIDevice> dxgi;
        winrt::check_hresult(device->QueryInterface(IID_PPV_ARGS(&dxgi)));
        winrt::com_ptr<IInspectable> wrapper;
        winrt::check_hresult(CreateDirect3D11DeviceFromDXGIDevice(dxgi.Get(), wrapper.put()));
        pool = wgc::Direct3D11CaptureFramePool::CreateFreeThreaded(
            wrapper.as<graphics::DirectX::Direct3D11::IDirect3DDevice>(),
            graphics::DirectX::DirectXPixelFormat::B8G8R8A8UIntNormalized, 2, size);
        session = pool.CreateCaptureSession(item);
        session.IsCursorCaptureEnabled(false);

        D3D11_TEXTURE2D_DESC desc{};
        desc.Width = static_cast<UINT>(crop.width);
        desc.Height = static_cast<UINT>(crop.height);
        desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1;
        desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        winrt::check_hresult(device->CreateTexture2D(&desc, nullptr, &client_tex));
    }

    int acquire(ID3D11DeviceContext* context, std::string& err) {
        if (!started_at) {
            session.StartCapture();
            started_at = GetTickCount64();
        }
        auto frame = pool.TryGetNextFrame();
        if (!frame) {
            if (!received_frame && GetTickCount64() - started_at >= 5000) {
                err = "WGC produced no initial frame within 5 seconds";
                return -1;
            }
            return 0;
        }
        received_frame = true;
        if (auto newer = pool.TryGetNextFrame()) {
            frame.Close();
            frame = std::move(newer);
        }
        auto access = frame.Surface().as<::Windows::Graphics::DirectX::Direct3D11::IDirect3DDxgiInterfaceAccess>();
        ComPtr<ID3D11Texture2D> texture;
        winrt::check_hresult(access->GetInterface(IID_PPV_ARGS(&texture)));
        D3D11_TEXTURE2D_DESC desc{};
        texture->GetDesc(&desc);
        const auto content = frame.ContentSize();
        if (content.Width != size.Width || content.Height != size.Height ||
            desc.Width != static_cast<UINT>(size.Width) || desc.Height != static_cast<UINT>(size.Height) ||
            desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM) {
            err = "WGC frame size or format changed; restart window capture";
            return -1;
        }
        const D3D11_BOX box{static_cast<UINT>(crop.left), static_cast<UINT>(crop.top), 0,
                            static_cast<UINT>(crop.left + crop.width), static_cast<UINT>(crop.top + crop.height), 1};
        context->CopySubresourceRegion(client_tex.Get(), 0, 0, 0, 0, texture.Get(), 0, &box);
        frame.Close();
        return 1;
    }
};

struct GpuTierTarget {
    int w = 0;
    int h = 0;
    ComPtr<ID3D11Texture2D> rt_tex;
    ComPtr<ID3D11RenderTargetView> rtv;
    ComPtr<ID3D11Texture2D> staging_tex;
};

}  // namespace

struct ScreenCapturer::Impl {
    bool use_dxgi = false;
    std::array<int, 3> tier_max_sides{480, 672, 1024};
    std::atomic<int> active_tier{1};
    std::optional<WindowSource> window;
    CaptureBounds bounds{};

    ComPtr<ID3D11Device> dev;
    ComPtr<ID3D11DeviceContext> ctx;
    ComPtr<IDXGIOutput1> output1;
    ComPtr<IDXGIOutputDuplication> dup;
    ComPtr<ID3D11VertexShader> vs;
    ComPtr<ID3D11PixelShader> ps;
    ComPtr<ID3D11SamplerState> sampler;
    std::array<GpuTierTarget, 3> tiers;

    bool init_device(IDXGIAdapter* adapter, std::string& err) {
        const D3D_FEATURE_LEVEL levels[] = {D3D_FEATURE_LEVEL_11_0, D3D_FEATURE_LEVEL_10_1};
        if (FAILED(D3D11CreateDevice(adapter, adapter ? D3D_DRIVER_TYPE_UNKNOWN : D3D_DRIVER_TYPE_HARDWARE,
                                     nullptr, D3D11_CREATE_DEVICE_BGRA_SUPPORT, levels, 2, D3D11_SDK_VERSION,
                                     &dev, nullptr, &ctx))) {
            err = "D3D11CreateDevice failed";
            return false;
        }
        return true;
    }

    bool init_dxgi(int mon_idx, int& sw, int& sh, std::string& err) {
        ComPtr<IDXGIFactory1> factory;
        if (FAILED(CreateDXGIFactory1(IID_PPV_ARGS(&factory)))) {
            err = "CreateDXGIFactory1 failed";
            return false;
        }
        ComPtr<IDXGIAdapter1> chosen_adapter;
        ComPtr<IDXGIOutput> chosen_output;
        int cur_idx = 0;
        for (UINT ai = 0;; ++ai) {
            ComPtr<IDXGIAdapter1> adapter;
            if (factory->EnumAdapters1(ai, &adapter) == DXGI_ERROR_NOT_FOUND) break;
            for (UINT oi = 0;; ++oi) {
                ComPtr<IDXGIOutput> output;
                if (adapter->EnumOutputs(oi, &output) == DXGI_ERROR_NOT_FOUND) break;
                if (cur_idx == mon_idx) {
                    chosen_adapter = adapter;
                    chosen_output = output;
                    break;
                }
                ++cur_idx;
            }
            if (chosen_output) break;
        }
        if (!chosen_output) {
            err = "DXGI monitor index not found";
            return false;
        }

        DXGI_OUTPUT_DESC odesc{};
        chosen_output->GetDesc(&odesc);
        bounds.left = odesc.DesktopCoordinates.left;
        bounds.top = odesc.DesktopCoordinates.top;
        sw = odesc.DesktopCoordinates.right - odesc.DesktopCoordinates.left;
        sh = odesc.DesktopCoordinates.bottom - odesc.DesktopCoordinates.top;
        bounds.width = sw;
        bounds.height = sh;
        if (sw <= 0 || sh <= 0) {
            err = "invalid DXGI output dimensions";
            return false;
        }

        if (!init_device(chosen_adapter.Get(), err)) return false;
        if (FAILED(chosen_output.As(&output1))) {
            err = "IDXGIOutput1 query failed";
            return false;
        }
        use_dxgi = recreate_duplication(err) && init_scaler(sw, sh, err);
        return use_dxgi;
    }

    bool init_scaler(int sw, int sh, std::string& err) {
        ComPtr<ID3DBlob> vs_blob, ps_blob, err_blob;
        if (FAILED(D3DCompile(kDownscaleHLSL, std::strlen(kDownscaleHLSL), nullptr, nullptr, nullptr,
                              "VSMain", "vs_4_0", 0, 0, &vs_blob, &err_blob)) ||
            FAILED(D3DCompile(kDownscaleHLSL, std::strlen(kDownscaleHLSL), nullptr, nullptr, nullptr,
                              "PSMain", "ps_4_0", 0, 0, &ps_blob, &err_blob))) {
            err = "HLSL compile failed";
            return false;
        }
        if (FAILED(dev->CreateVertexShader(vs_blob->GetBufferPointer(), vs_blob->GetBufferSize(), nullptr, &vs)) ||
            FAILED(dev->CreatePixelShader(ps_blob->GetBufferPointer(), ps_blob->GetBufferSize(), nullptr, &ps))) {
            err = "CreateShader failed";
            return false;
        }

        D3D11_SAMPLER_DESC sdesc{};
        sdesc.Filter = D3D11_FILTER_MIN_MAG_MIP_LINEAR;
        sdesc.AddressU = sdesc.AddressV = sdesc.AddressW = D3D11_TEXTURE_ADDRESS_CLAMP;
        if (FAILED(dev->CreateSamplerState(&sdesc, &sampler))) {
            err = "CreateSamplerState failed";
            return false;
        }

        // Pre-allocate all 3 resolution tiers (Fast / Normal / Detail) for 0ms dynamic switching!
        for (int ti = 0; ti < 3; ++ti) {
            auto& t = tiers[(size_t)ti];
            compute_target_size(sw, sh, tier_max_sides[(size_t)ti], t.w, t.h);
            D3D11_TEXTURE2D_DESC td{};
            td.Width = (UINT)t.w;
            td.Height = (UINT)t.h;
            td.MipLevels = 1;
            td.ArraySize = 1;
            td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
            td.SampleDesc.Count = 1;
            td.Usage = D3D11_USAGE_DEFAULT;
            td.BindFlags = D3D11_BIND_RENDER_TARGET;
            if (FAILED(dev->CreateTexture2D(&td, nullptr, &t.rt_tex)) ||
                FAILED(dev->CreateRenderTargetView(t.rt_tex.Get(), nullptr, &t.rtv))) {
                err = "CreateRenderTargetView failed";
                return false;
            }
            td.Usage = D3D11_USAGE_STAGING;
            td.BindFlags = 0;
            td.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
            if (FAILED(dev->CreateTexture2D(&td, nullptr, &t.staging_tex))) {
                err = "CreateTexture2D staging failed";
                return false;
            }
        }

        return true;
    }

    bool recreate_duplication(std::string& err) {
        dup.Reset();
        HRESULT hr = output1->DuplicateOutput(dev.Get(), &dup);
        if (FAILED(hr)) {
            err = "DuplicateOutput failed";
            return false;
        }
        return true;
    }

    int capture_dxgi(int timeout_ms, std::vector<uint8_t>& out_bgra, int& out_w, int& out_h, std::string& err) {
        DXGI_OUTDUPL_FRAME_INFO info{};
        ComPtr<IDXGIResource> res;
        HRESULT hr = dup->AcquireNextFrame((UINT)std::max(0, timeout_ms), &info, &res);
        if (hr == DXGI_ERROR_WAIT_TIMEOUT) return 0;
        if (hr == DXGI_ERROR_ACCESS_LOST) {
            if (!recreate_duplication(err)) return -1;
            return 0;
        }
        if (FAILED(hr)) {
            err = "AcquireNextFrame failed";
            return -1;
        }

        ComPtr<ID3D11Texture2D> src_tex;
        hr = res.As(&src_tex);
        if (FAILED(hr)) {
            dup->ReleaseFrame();
            err = "IDXGIResource->ID3D11Texture2D failed";
            return -1;
        }

        const int result = scale(src_tex.Get(), out_bgra, out_w, out_h, err);
        dup->ReleaseFrame();
        return result;
    }

    int scale(ID3D11Texture2D* texture, std::vector<uint8_t>& out_bgra, int& out_w, int& out_h, std::string& err) {
        const int ti = std::clamp(active_tier.load(), 0, 2);
        auto& t = tiers[(size_t)ti];
        ComPtr<ID3D11ShaderResourceView> srv;
        HRESULT hr = dev->CreateShaderResourceView(texture, nullptr, &srv);
        if (FAILED(hr)) {
            err = "CreateShaderResourceView failed";
            return -1;
        }

        D3D11_VIEWPORT vp{0.0f, 0.0f, (float)t.w, (float)t.h, 0.0f, 1.0f};
        ID3D11RenderTargetView* rtvs[] = {t.rtv.Get()};
        ID3D11ShaderResourceView* srvs[] = {srv.Get()};
        ID3D11SamplerState* samps[] = {sampler.Get()};
        ctx->OMSetRenderTargets(1, rtvs, nullptr);
        ctx->RSSetViewports(1, &vp);
        ctx->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
        ctx->IASetInputLayout(nullptr);
        ctx->VSSetShader(vs.Get(), nullptr, 0);
        ctx->PSSetShader(ps.Get(), nullptr, 0);
        ctx->PSSetShaderResources(0, 1, srvs);
        ctx->PSSetSamplers(0, 1, samps);
        ctx->Draw(3, 0);

        ID3D11ShaderResourceView* null_srv[] = {nullptr};
        ctx->PSSetShaderResources(0, 1, null_srv);
        ctx->CopyResource(t.staging_tex.Get(), t.rt_tex.Get());

        D3D11_MAPPED_SUBRESOURCE mapped{};
        hr = ctx->Map(t.staging_tex.Get(), 0, D3D11_MAP_READ, 0, &mapped);
        if (FAILED(hr)) {
            err = "Map staging texture failed";
            return -1;
        }

        const size_t row_bytes = (size_t)t.w * 4;
        out_bgra.resize(row_bytes * (size_t)t.h);
        const uint8_t* src_ptr = static_cast<const uint8_t*>(mapped.pData);
        for (int y = 0; y < t.h; ++y) {
            std::memcpy(out_bgra.data() + (size_t)y * row_bytes, src_ptr + (size_t)y * mapped.RowPitch, row_bytes);
        }
        ctx->Unmap(t.staging_tex.Get(), 0);
        out_w = t.w;
        out_h = t.h;
        return 1;
    }

    int capture_gdi(int& sw, int& sh, std::vector<uint8_t>& out_bgra, int& out_w, int& out_h, std::string& err) {
        sw = GetSystemMetrics(SM_CXSCREEN);
        sh = GetSystemMetrics(SM_CYSCREEN);
        bounds = {0, 0, sw, sh};
        if (sw <= 0 || sh <= 0) {
            err = "invalid capture rect";
            return -1;
        }
        const int ti = std::clamp(active_tier.load(), 0, 2);
        int dw = 0, dh = 0;
        compute_target_size(sw, sh, tier_max_sides[(size_t)ti], dw, dh);

        HWND desktop = GetDesktopWindow();
        HDC src_dc = GetWindowDC(desktop);
        HDC mem_dc = CreateCompatibleDC(src_dc);
        HBITMAP bmp = CreateCompatibleBitmap(src_dc, dw, dh);
        HGDIOBJ old = SelectObject(mem_dc, bmp);
        SetStretchBltMode(mem_dc, HALFTONE);
        SetBrushOrgEx(mem_dc, 0, 0, nullptr);
        BOOL ok = StretchBlt(mem_dc, 0, 0, dw, dh, src_dc, 0, 0, sw, sh, SRCCOPY);
        if (ok) {
            BITMAPINFOHEADER bi{};
            bi.biSize = sizeof(bi);
            bi.biWidth = dw;
            bi.biHeight = -dh;
            bi.biPlanes = 1;
            bi.biBitCount = 32;
            bi.biCompression = BI_RGB;
            out_bgra.resize((size_t)dw * (size_t)dh * 4);
            ok = GetDIBits(mem_dc, bmp, 0, (UINT)dh, out_bgra.data(), reinterpret_cast<BITMAPINFO*>(&bi), DIB_RGB_COLORS) != 0;
        }
        SelectObject(mem_dc, old);
        DeleteObject(bmp);
        DeleteDC(mem_dc);
        ReleaseDC(desktop, src_dc);
        if (!ok) {
            err = "GDI StretchBlt/GetDIBits failed";
            return -1;
        }
        out_w = dw;
        out_h = dh;
        return 1;
    }
};

ScreenCapturer::ScreenCapturer() : impl_(new Impl()) {}
ScreenCapturer::~ScreenCapturer() { delete impl_; }

bool ScreenCapturer::init(int monitor_index, int fast_side, int normal_side, int detail_side,
                          const std::string& window_title, std::string& err) {
    enable_per_monitor_dpi_awareness();
    impl_->tier_max_sides = {fast_side, normal_side, detail_side};
    if (!window_title.empty()) {
        try {
            auto& source = impl_->window.emplace();
            if (!source.select_target(window_title, impl_->bounds, err) || !impl_->init_device(nullptr, err)) return false;
            source.init_session(impl_->dev.Get());
            src_w_ = impl_->bounds.width;
            src_h_ = impl_->bounds.height;
            return impl_->init_scaler(src_w_, src_h_, err);
        } catch (const winrt::hresult_error& error) {
            err = "WGC init failed: " + winrt::to_string(error.message());
            return false;
        }
    }
    std::string dxgi_err;
    if (impl_->init_dxgi(monitor_index, src_w_, src_h_, dxgi_err)) return true;
    impl_->use_dxgi = false;
    src_w_ = GetSystemMetrics(SM_CXSCREEN);
    src_h_ = GetSystemMetrics(SM_CYSCREEN);
    impl_->bounds = {0, 0, std::max(1, src_w_), std::max(1, src_h_)};
    for (int ti = 0; ti < 3; ++ti) {
        compute_target_size(impl_->bounds.width, impl_->bounds.height, impl_->tier_max_sides[(size_t)ti],
                            impl_->tiers[(size_t)ti].w, impl_->tiers[(size_t)ti].h);
    }
    return true;
}

void ScreenCapturer::set_tier(ViewTier tier) {
    impl_->active_tier.store(std::clamp((int)tier, 0, 2));
}

ViewTier ScreenCapturer::tier() const {
    return (ViewTier)std::clamp(impl_->active_tier.load(), 0, 2);
}

int ScreenCapturer::capture(int timeout_ms, std::vector<uint8_t>& out_bgra, int& out_w, int& out_h, std::string& err) {
    if (impl_->window) {
        try {
            auto& source = *impl_->window;
            int result = source.acquire(impl_->ctx.Get(), err);
            if (result == 1) result = impl_->scale(source.client_tex.Get(), out_bgra, out_w, out_h, err);
            if (result >= 0 && !source.check_target(impl_->bounds, err)) return -1;
            return result;
        } catch (const winrt::hresult_error& error) {
            err = "WGC capture failed: " + winrt::to_string(error.message());
            return -1;
        }
    }
    if (impl_->use_dxgi) {
        return impl_->capture_dxgi(timeout_ms, out_bgra, out_w, out_h, err);
    }
    return impl_->capture_gdi(src_w_, src_h_, out_bgra, out_w, out_h, err);
}

std::string ScreenCapturer::backend_name() const {
    if (impl_->window) return "WGC-client+D3D11-GPU(3-tier,shadow-only)";
    return impl_->use_dxgi ? "DXGI+D3D11-GPU(3-tier)" : "GDI-DPIAware(3-tier)";
}

CaptureBounds ScreenCapturer::capture_bounds() const {
    return impl_->bounds;
}

int ScreenCapturer::target_width(ViewTier t) const {
    return impl_->tiers[(size_t)std::clamp((int)t, 0, 2)].w;
}

int ScreenCapturer::target_height(ViewTier t) const {
    return impl_->tiers[(size_t)std::clamp((int)t, 0, 2)].h;
}

// ---- WIC in-memory JPEG encoder

struct WicJpegEncoder::Impl {
    ComPtr<IWICImagingFactory> factory;
    bool com_inited = false;
};

WicJpegEncoder::WicJpegEncoder() : impl_(new Impl()) {}
WicJpegEncoder::~WicJpegEncoder() {
    if (impl_) {
        impl_->factory.Reset();
        if (impl_->com_inited) CoUninitialize();
        delete impl_;
    }
}

bool WicJpegEncoder::init(std::string& err) {
    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (SUCCEEDED(hr)) impl_->com_inited = true;
    else if (hr != RPC_E_CHANGED_MODE) {
        err = "CoInitializeEx failed";
        return false;
    }
    hr = CoCreateInstance(CLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&impl_->factory));
    if (FAILED(hr)) {
        err = "CoCreateInstance(WICImagingFactory) failed";
        return false;
    }
    return true;
}

bool WicJpegEncoder::encode_bgra(const uint8_t* bgra, int width, int height, int quality,
                                 std::vector<uint8_t>& out_jpeg, std::string& err) {
    if (!impl_->factory || !bgra || width <= 0 || height <= 0) {
        err = "WicJpegEncoder not initialized or empty input";
        return false;
    }
    ComPtr<IStream> mem_stream;
    if (FAILED(CreateStreamOnHGlobal(nullptr, TRUE, &mem_stream))) {
        err = "CreateStreamOnHGlobal failed";
        return false;
    }
    ComPtr<IWICBitmapEncoder> encoder;
    if (FAILED(impl_->factory->CreateEncoder(GUID_ContainerFormatJpeg, nullptr, &encoder)) ||
        FAILED(encoder->Initialize(mem_stream.Get(), WICBitmapEncoderNoCache))) {
        err = "WIC CreateEncoder(JPEG) failed";
        return false;
    }
    ComPtr<IWICBitmapFrameEncode> frame;
    ComPtr<IPropertyBag2> props;
    if (FAILED(encoder->CreateNewFrame(&frame, &props))) {
        err = "WIC CreateNewFrame failed";
        return false;
    }
    PROPBAG2 opt{};
    opt.pstrName = const_cast<LPOLESTR>(L"ImageQuality");
    VARIANT var;
    VariantInit(&var);
    var.vt = VT_R4;
    var.fltVal = std::clamp(quality, 30, 100) / 100.0f;
    props->Write(1, &opt, &var);

    if (FAILED(frame->Initialize(props.Get())) ||
        FAILED(frame->SetSize((UINT)width, (UINT)height))) {
        err = "WIC frame Initialize/SetSize failed";
        return false;
    }
    WICPixelFormatGUID fmt = GUID_WICPixelFormat24bppBGR;
    frame->SetPixelFormat(&fmt);

    const UINT stride = (UINT)width * 3;
    std::vector<uint8_t> bgr((size_t)stride * (size_t)height);
    const size_t n = (size_t)width * (size_t)height;
    uint8_t* dst = bgr.data();
    for (size_t i = 0; i < n; ++i) {
        dst[i * 3 + 0] = bgra[i * 4 + 0];
        dst[i * 3 + 1] = bgra[i * 4 + 1];
        dst[i * 3 + 2] = bgra[i * 4 + 2];
    }
    if (FAILED(frame->WritePixels((UINT)height, stride, (UINT)bgr.size(), bgr.data())) ||
        FAILED(frame->Commit()) || FAILED(encoder->Commit())) {
        err = "WIC WritePixels/Commit failed";
        return false;
    }

    HGLOBAL hglob = nullptr;
    if (FAILED(GetHGlobalFromStream(mem_stream.Get(), &hglob)) || !hglob) {
        err = "GetHGlobalFromStream failed";
        return false;
    }
    const SIZE_T sz = GlobalSize(hglob);
    const void* ptr = GlobalLock(hglob);
    if (!ptr || sz == 0) {
        if (ptr) GlobalUnlock(hglob);
        err = "GlobalLock failed";
        return false;
    }
    out_jpeg.resize(sz);
    std::memcpy(out_jpeg.data(), ptr, sz);
    GlobalUnlock(hglob);
    return true;
}

}  // namespace eh
