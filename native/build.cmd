@echo off
setlocal
call "D:\VS2022\VC\Auxiliary\Build\vcvars64.bat"
if errorlevel 1 exit /b 1
set "PATH=D:\VS2022\Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin;D:\VS2022\Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja;%PATH%"
cd /d "%~dp0"
cmake -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
if errorlevel 1 exit /b 1
cmake --build build -j
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
native\build\eaglehound_native_tests.exe
