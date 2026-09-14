# BurstDrive · KK 网盘分享链接下载器

Web 界面的 KK 网盘分享链接下载工具。粘贴链接 → 勾选文件 → 多线程下载。

## 功能特点

- 免转存直链：默认直接获取下载直链，不占网盘空间
- 接力转存兜底：直链不可用时自动降级转存后取链
- 断点续传：支持暂停 / 继续，大文件可挂机
- aria2c 多线程下载引擎，更稳定

## 下载安装（推荐）

到 [GitHub Releases](https://github.com/liulao-space/BurstDrive/releases) 下载对应平台的安装包：

- **macOS（Apple Silicon，M1/M2/M3/M4）**：下载 `BurstDrive-mac-arm64.dmg`，双击挂载后把 BurstDrive 拖入「应用程序」文件夹即完成安装
- Windows / Intel Mac 安装包后续版本提供

安装包已内置 Python 运行环境和 aria2c 下载引擎，**无需安装任何依赖**。

## macOS 首次打开（重要）

应用未购买 Apple 开发者证书签名，首次双击打开会被系统拦截，提示「无法验证开发者」或「已损坏」。这不是应用真的损坏，只需手动放行一次：

1. 打开「应用程序」文件夹，找到 BurstDrive
2. **按住 Control 键（或右键）点击** BurstDrive → 在菜单中选择「打开」
3. 弹出的确认框里再点「打开」

之后就可以正常双击启动了，只需操作这一次。

如果仍提示「已损坏，无法打开」，在终端执行一次后重试：

```bash
xattr -cr /Applications/BurstDrive.app
```

## 从源码运行

前置依赖：

- macOS：先安装 aria2 → `brew install aria2`
- Windows：安装 Python 3.10+（勾选 Add to PATH）

网页版：`./run.sh` → 浏览器打开 http://127.0.0.1:8765

自己打包桌面版：

- macOS：`bash build-mac.sh` → 产出 `dist/BurstDrive.app`
- Windows：`powershell -ExecutionPolicy Bypass -File build-win.ps1` → 产出 `dist/BurstDrive.exe`
