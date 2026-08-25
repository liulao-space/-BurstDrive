# -*- mode: python ; coding: utf-8 -*-
import sys

from PyInstaller.utils.hooks import collect_submodules

hidden = (
    ["backend.main"]
    + collect_submodules("backend")
    + collect_submodules("uvicorn")
    + collect_submodules("webview")
)

a = Analysis(
    ["desktop/app.py"],
    pathex=["."],
    binaries=[],
    datas=[
        ("frontend", "frontend"),
        ("resources", "resources"),
    ],
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)

if sys.platform == "darwin":
    pyz = PYZ(a.pure)
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="BurstDrive",
        debug=False,
        console=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name="BurstDrive",
    )
    app = BUNDLE(
        coll,
        name="BurstDrive.app",
        icon="resources/icon.icns",
        info_plist={
            "CFBundleDisplayName": "BurstDrive",
            "CFBundleName": "BurstDrive",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
        },
    )
else:
    pyz = PYZ(a.pure)
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="BurstDrive",
        debug=False,
        console=False,
        icon="resources/icon.ico",
    )
