# BurstDrive 桌面版

pan-dl 的桌面封装：原生窗口 + 内置 aria2c，双击即用，无需装 Python。

## Mac（本机已构建）

- 产物：`dist/BurstDrive.app`（约 55MB）
- 首次打开：右键 → 打开（未签名 ad-hoc，绕过 Gatekeeper），之后可正常双击
- 关闭窗口 = 隐藏到后台继续下载；Dock 点击重新打开；右键 Dock 图标 → 退出
- 数据与网页版共用：`~/.pan-dl/`、下载目录不变

## Windows（另一台电脑上构建一次）

1. 装 Python 3.10+：https://www.python.org/downloads/ （安装时勾选 Add to PATH）
2. 把整个 `pan-dl` 项目文件夹拷到 Windows 机器
3. 在项目目录打开 PowerShell，执行：
   ```powershell
   powershell -ExecutionPolicy Bypass -File build-win.ps1
   ```
4. 产物：`dist\BurstDrive.exe`（单文件）
5. 首次运行 SmartScreen 提示：点「更多信息」→「仍要运行」

脚本自动完成：建 venv 装依赖 → 生成图标 → 下载 aria2 官方 win-64bit 发布包（原样解压 exe）→ PyInstaller 打包。

## 架构说明

- 桌面壳：pywebview（mac=WKWebView / win=Edge WebView2），后端 FastAPI 以线程跑在同一进程
- 端口：默认 8765，被占用自动顺延至 8815；可用环境变量 `PAN_DL_PORT` 改起始端口
- aria2c：
  - Mac 包内为 Homebrew 官方二进制原样复制（程序本体零修改），其依赖的 dylib 一并打入 `resources/bin/lib`，启动时经 `DYLD_LIBRARY_PATH` 加载——不要求目标机器装有 brew
  - Windows 包内为 aria2 官方 GitHub release 的 `aria2c.exe` 原样解压
- 引擎检测 `/api/engines` 中 `aria2_available: true` 即代表命中包内 aria2c

## 已知限制

- 双平台均未签名：Mac 右键打开 / Win 点仍要运行属个人自用正常现象
- Mac 包仅 arm64（Apple Silicon）；Intel 机器需要另出 x86_64 构建
- 关窗隐藏后 Windows 托盘图标提供「显示主窗口 / 退出」；Mac 用 Dock 等价操作

## 本地开发调试（非打包模式）

```bash
.venv/bin/python desktop/app.py     # 与打包版行为一致
```
