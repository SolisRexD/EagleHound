# 2026-12-16 开发起点

- E:\EagleHound 初始为空，已初始化本地 Git。设计见 docs/mvp.md，尚未实现。
- Windows 11，i7-14650HX，约 32 GiB RAM，RTX 5070 Ti Laptop 12 GiB。默认 Python 3.14.7，建议本地用 uv 的 3.12.14 对齐远端。
- 部署说明在相邻目录 E:\Study\isaacsim。已通过 SSH 只读检查容器 isaac-sim-6，/isaac-sim/VERSION 为 6.0.1-rc.7+release.42383.32955d8d.gl，python.sh 为 3.12.13，可见 8 张 RTX 5090。未分配 GPU，未启动仿真或串流。
- 相机示例位于 /isaac-sim/standalone_examples/api/isaacsim.sensors.experimental.rtx/camera_opencv_pinhole.py。远端访问实验室网关模型列表未认证返回 401。真实图像请求与模型路由待验证。
