#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

echo "==> [1/5] Python 环境"
if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt -r requirements-desktop.txt

echo "==> [2/5] 图标"
.venv/bin/python desktop/make_icon.py

echo "==> [3/5] 收集 aria2c（原样复制 + 依赖库）"
ARIA_SRC="$(command -v aria2c || true)"
if [ -z "$ARIA_SRC" ]; then
  echo "错误: 本机未找到 aria2c，请先 brew install aria2"; exit 1
fi
RES_BIN="resources/bin"
rm -rf "$RES_BIN"
mkdir -p "$RES_BIN/lib"
cp "$ARIA_SRC" "$RES_BIN/aria2c"
chmod +x "$RES_BIN/aria2c"
otool -L "$ARIA_SRC" | awk 'NR>1 {print $1}' | while read -r dep; do
  case "$dep" in
    /System/Library/*|/usr/lib/*) ;;
    *) cp -L "$dep" "$RES_BIN/lib/$(basename "$dep")" ;;
  esac
done
ls "$RES_BIN/lib" | sed 's/^/    lib\//'
echo "    验证隔离运行:"
env -i HOME="$HOME" DYLD_LIBRARY_PATH="$PWD/$RES_BIN/lib" "$PWD/$RES_BIN/aria2c" --version | head -1 | sed 's/^/    /'

echo "==> [4/5] PyInstaller 构建 .app"
rm -rf build dist
.venv/bin/pyinstaller BurstDrive.spec --noconfirm

echo "==> [5/5] ad-hoc 签名"
codesign --force --deep -s - dist/BurstDrive.app 2>/dev/null || true

echo ""
echo "完成: dist/BurstDrive.app"
