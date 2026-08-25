# BurstDrive Windows 构建脚本
# 用法: 在项目目录打开 PowerShell，执行  powershell -ExecutionPolicy Bypass -File build-win.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "==> [1/5] 检查 Python" -ForegroundColor Green
try { $null = python --version } catch {
    Write-Host "未找到 python，请先安装 Python 3.10+ (https://www.python.org/downloads/) 并勾选 Add to PATH"; exit 1
}

Write-Host "==> [2/5] 虚拟环境与依赖" -ForegroundColor Green
if (-not (Test-Path ".venv")) { python -m venv .venv }
& .venv\Scripts\python.exe -m pip install -q --upgrade pip
& .venv\Scripts\python.exe -m pip install -q -r requirements.txt -r requirements-desktop.txt

Write-Host "==> [3/5] 图标" -ForegroundColor Green
& .venv\Scripts\python.exe desktop\make_icon.py

Write-Host "==> [4/5] 下载官方 aria2 (win-64bit)" -ForegroundColor Green
$ariaExe = "resources\bin\aria2c.exe"
if (Test-Path "resources\bin\aria2c") { Remove-Item -Force "resources\bin\aria2c" }
if (Test-Path "resources\bin\lib") { Remove-Item -Recurse -Force "resources\bin\lib" }
if (-not (Test-Path $ariaExe)) {
    New-Item -ItemType Directory -Force -Path resources\bin | Out-Null
    $url = "https://github.com/aria2/aria2/releases/download/release-1.37.0/aria2-1.37.0-win-64bit-build1.zip"
    $zip = "$env:TEMP\aria2-win.zip"
    Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
    Expand-Archive -Path $zip -DestinationPath "$env:TEMP\aria2-win" -Force
    Copy-Item "$env:TEMP\aria2-win\aria2-1.37.0-win-64bit-build1\aria2c.exe" $ariaExe
}
& $ariaExe --version | Select-Object -First 1

Write-Host "==> [5/5] PyInstaller 构建 exe" -ForegroundColor Green
if (Test-Path build) { Remove-Item -Recurse -Force build }
if (Test-Path dist)  { Remove-Item -Recurse -Force dist }
& .venv\Scripts\pyinstaller.exe BurstDrive.spec --noconfirm

Write-Host ""
Write-Host "完成: dist\BurstDrive.exe" -ForegroundColor Green
Write-Host "首次运行如遇 SmartScreen: 点『更多信息』→『仍要运行』(个人自用未签名属正常)"
