cmake_minimum_required(VERSION 3.20)
project(eaglehound_native LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_executable(eaglehound_flow
    src/main.cpp
    src/profile.cpp
    src/dxgi_capture.cpp
    src/ws_client.cpp
    src/input_controller.cpp
    src/async_brain.cpp
)

target_include_directories(eaglehound_flow PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/src)

if (MSVC)
    target_compile_options(eaglehound_flow PRIVATE /W4 /utf-8 /EHsc /permissive-)
    target_compile_definitions(eaglehound_flow PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
endif()

target_link_libraries(eaglehound_flow PRIVATE
    d3d11
    dxgi
    d3dcompiler
    dwmapi
    windowsapp
    windowscodecs
    winhttp
    ole32
    user32
    gdi32
    shcore
)

# Standalone unit tests for ring buffer, grid motion gating, rolling memory, input controller, and JSON/Profile parsing
add_executable(eaglehound_native_tests
    tests/test_native_core.cpp
    src/profile.cpp
    src/input_controller.cpp
    src/async_brain.cpp
)
target_include_directories(eaglehound_native_tests PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/src)
if (MSVC)
    target_compile_options(eaglehound_native_tests PRIVATE /W4 /utf-8 /EHsc /permissive-)
    target_compile_definitions(eaglehound_native_tests PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
endif()
target_link_libraries(eaglehound_native_tests PRIVATE user32 winhttp)
