# pan-dl 网盘链接下载器

Web 界面的夸克网盘分享链接下载工具。粘贴链接 → 勾选文件 → 多线程下载。

## 快速开始

```bash
./run.sh
# 浏览器打开 http://127.0.0.1:8765
```

> 仓库只包含源码。以下均为构建产物、不入库，由脚本自动生成：`.venv/`（虚拟环境）、`build/`、`dist/`、`resources/bin/`（aria2c 二进制）。
> 桌面版打包请用 `build-mac.sh` / `build-win.ps1`：macOS 需先 `brew install aria2`，脚本会自动收集 aria2c 到 `resources/bin/`；Windows 脚本会自动下载 `aria2c.exe`。

## Windows 桌面版打包

Windows 版需要在 Windows 机器上构建一次，产物为单文件 `dist\BurstDrive.exe`。

本地打包：

1. 安装 Python 3.10+：https://www.python.org/downloads/ ，安装时勾选 `Add Python to PATH`
2. 把整个 `pan-dl` 项目文件夹复制到 Windows 机器
3. 在项目目录打开 PowerShell，执行：

```powershell
powershell -ExecutionPolicy Bypass -File .\build-win.ps1
```

脚本会自动创建虚拟环境、安装依赖、生成图标、下载官方 Windows 版 `aria2c.exe`，并通过 PyInstaller 打包。

GitHub Actions 打包：

1. 推送代码到 GitHub
2. 打开仓库的 `Actions` → `Build Windows`
3. 点 `Run workflow`
4. 构建完成后，在 `Artifacts` 下载 `BurstDrive-windows`

常见问题：

- 首次运行如遇 SmartScreen，点「更多信息」→「仍要运行」（未签名个人构建属正常现象）
- 如提示缺少 WebView2，安装 Microsoft Edge WebView2 Runtime 后重试
- 如下载 `aria2c.exe` 失败，可手动下载 `aria2-1.37.0-win-64bit-build1.zip`，把其中的 `aria2c.exe` 放到 `resources\bin\aria2c.exe`，再重新执行脚本
- PyInstaller 不支持在 macOS 上可靠交叉打包 Windows `.exe`，请在 Windows 环境构建

## 使用步骤

1. **设置页**：粘贴夸克网盘 Cookie（pan.quark.cn 登录后 F12 → Network → 任意请求 Request Headers 里复制 Cookie 全值）→ 点「测试夸克连接」确认账号与可用空间
2. **解析下载页**：粘贴分享链接（提取码可自动识别）→ 解析 → 勾选文件 → 创建任务
3. **任务列表页**：实时进度 / 速度 / 暂停继续

## 工作原理（重要，请先读）

### 夸克网盘：免转存直链（默认）→ 接力转存（自动降级）

```
路径A 免转存直链（默认，不占网盘空间！）
  分享链接 → stoken → POST /1/clouddrive/file/share/download
  （必须带 pr=ucpro&fr=pc 参数 + 客户端UA绕过23018大小限制 + CDN请求需带Cookie）
  → 直接多线程下载，与网盘容量完全无关

路径B 接力转存（路径A失败时自动降级，如未登录/接口变动）
  按可用空间分批转存临时目录 → 取直链后立即删除释放空间 → 循环下载
```

**免费号限速实测**：直链可下载但速度为账号级限速（约 0.4~0.6 MB/s 聚合，
多连接无法突破，8并发实测每连接均被压到 0.05MB/s）。小文件无感；
超大文件需要挂机（支持断点续传随时暂停恢复）。VIP 账号同通道即满速。

### 下载引擎

默认支持两种下载引擎：

- `aria2c`：推荐。成熟多连接下载器，当前真实 43GB 任务实测约 3MB/s，更稳。
- `python`：内置备用引擎，适合无 aria2c 环境，但大文件更容易被夸克 QoS 掐流。

macOS 安装 aria2c：

```bash
brew install aria2
```

设置页「下载引擎」选择 `自动` 或 `强制 aria2c` 即可。

**硬约束（仅路径B相关）**：接力转存要求单个文件 ≤ 可用空间。

## 目录结构

```
backend/
├── main.py               FastAPI 路由 + 任务运行器
├── config.py             配置（~/.pan-dl/config.json, 0600）
├── core/
│   ├── downloader.py     分片下载引擎（Range 并发/断点续传/直链重取）
│   └── tasks.py          任务管理 + SSE 进度
└── providers/
    ├── base.py           链接识别 + ShareNode 模型
    └── quark.py          夸克全流程
frontend/index.html       单页界面（零依赖原生 JS）
tests/test_downloader.py  下载引擎测试（本地 Range 服务器模拟中断续传）
```

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/quark/parse` `{url, passcode}` | 解析分享返回文件树 |
| POST | `/api/tasks` `{provider, url, passcode, rel_paths}` | 创建下载任务 |
| GET | `/api/tasks/stream` | SSE 实时任务快照 |
| POST | `/api/tasks/{id}/pause` · `/resume` | 暂停 / 继续 |
| GET/POST | `/api/settings` | 读取 / 更新配置 |

## 已知限制与风险

- 网盘接口无官方保证，失效时只需改对应 provider 文件
- 高频使用有触发风控的可能（转存/删除已做保守间隔）
- Cookie 等同账号凭据，仅存本机 `~/.pan-dl/config.json`，请勿外泄

## 测试

```bash
.venv/bin/python tests/test_downloader.py   # 引擎：分片并发/中断续传/MD5 校验
```
