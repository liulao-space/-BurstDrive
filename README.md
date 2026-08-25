# BurstDrive · KK 网盘分享链接下载器

Web 界面的 KK 网盘分享链接下载工具。粘贴链接 → 勾选文件 → 多线程下载。

## 功能特点

- 免转存直链：默认直接获取下载直链，不占网盘空间
- 接力转存兜底：直链不可用时自动降级转存后取链
- 断点续传：支持暂停 / 继续，大文件可挂机
- aria2c 多线程下载引擎，更稳定

## 安装与运行

前置依赖：

- macOS：先安装 aria2 → `brew install aria2`
- Windows：安装 Python 3.10+（勾选 Add to PATH）

网页版（推荐使用）：
./run.sh # 浏览器打开 http://127.0.0.1:8765

桌面版（打包成独立 App）：

- macOS： bash build-mac.sh → 产出 dist/BurstDrive.app
- Windows：powershell -ExecutionPolicy Bypass -File build-win.ps1 → 产出 dist/BurstDrive.exe
