# 2026-12-16 开发起点

- E:\EagleHound 初始为空，已初始化本地 Git。设计见 docs/mvp.md，尚未实现。
- Windows 11，i7-14650HX，约 32 GiB RAM，RTX 5070 Ti Laptop 12 GiB。默认 Python 3.14.7，建议本地用 uv 的 3.12.14 对齐远端。
- 用户确认相邻目录 E:\Study\isaacsim 中的部署说明部分过时，待更新。已通过 SSH 只读检查容器 isaac-sim-6，/isaac-sim/VERSION 为 6.0.1-rc.7+release.42383.32955d8d.gl，python.sh 为 3.12.13，可见 8 张 RTX 5090。未分配 GPU，未启动仿真或串流。
- 相机示例位于 /isaac-sim/standalone_examples/api/isaacsim.sensors.experimental.rtx/camera_opencv_pinhole.py。远端访问实验室网关模型列表未认证返回 401。真实图像请求与模型路由待验证。
- 本机借用 SuperMimic Windows 虚拟环境中的 MuJoCo 3.11.0 做内存场景探测。直接设定机体偏航 90° 和 0°，前向相机 320×240，红色像素从 0 变为 12319。仅验证渲染，不代表轨迹执行或搜索闭环通过。后续 EagleHound 自建环境。
- Epic 安装清单显示 UE 5.8.2，编辑器文件存在，未启动。用户说明 Gazebo 尚未配置，本机当前终端未找到 gz 和 ros2 命令。
