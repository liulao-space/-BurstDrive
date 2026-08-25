from __future__ import annotations

import math
import os
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def resource_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS"))
    return ROOT


def setup_runtime_env() -> None:
    bindir = resource_dir() / "resources" / "bin"
    if bindir.is_dir():
        os.environ["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "")
    libdir = bindir / "lib"
    if sys.platform == "darwin" and libdir.is_dir():
        prev = os.environ.get("DYLD_LIBRARY_PATH", "")
        os.environ["DYLD_LIBRARY_PATH"] = str(libdir) + (os.pathsep + prev if prev else "")


def pick_port(base: int) -> int:
    for port in range(base, base + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise SystemExit("8765-8815 端口均被占用")


def start_server(port: int):
    import uvicorn

    from backend.main import app

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(80):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return server
        except OSError:
            time.sleep(0.1)
    raise SystemExit("本地服务启动失败")


def main() -> None:
    base_port = int(os.environ.get("PAN_DL_PORT", "8765"))
    setup_runtime_env()
    port = pick_port(base_port)
    server = start_server(port)

    import webview

    icon = resource_dir() / "resources" / "icon.png"
    window = webview.create_window(
        "BurstDrive",
        f"http://127.0.0.1:{port}",
        width=1180,
        height=800,
        min_size=(920, 620),
    )

    state = {"visible": True}
    quitting = threading.Event()

    def on_shown():
        state["visible"] = True

    def on_closing():
        window.hide()
        state["visible"] = False
        return False

    try:
        window.events.shown += on_shown
    except Exception:
        pass
    try:
        window.events.closing += on_closing
    except Exception:
        pass

    def show_window(source=None):
        try:
            window.show()
            state["visible"] = True
        except Exception:
            pass

    def quit_app(source=None):
        if quitting.is_set():
            return
        quitting.set()
        try:
            window.destroy()
        except Exception:
            pass

    if sys.platform == "darwin":
        try:
            from AppKit import NSApplication, NSApplicationDidBecomeActiveNotification
            from Foundation import NSObject, NSNotificationCenter

            class Reopener(NSObject):
                def onActive_(self, note):
                    if not state["visible"]:
                        show_window()

            reopener = Reopener.alloc().init()
            NSNotificationCenter.defaultCenter(
            ).addObserver_selector_name_object_(
                reopener,
                "onActive:",
                NSApplicationDidBecomeActiveNotification,
                None,
            )
            NSApplication.sharedApplication()
        except Exception:
            pass

    if os.name == "nt":
        def tray_thread():
            try:
                import pystray
                from PIL import Image

                image = Image.open(icon)

                def tray_show(icon_ref, item):
                    show_window()

                def tray_quit(icon_ref, item):
                    quit_app()

                menu = pystray.Menu(
                    pystray.Item("显示主窗口", tray_show, default=True),
                    pystray.Item("退出", tray_quit),
                )
                tray = pystray.Icon("BurstDrive", image, "BurstDrive", menu)
                tray.run_detached()
            except Exception:
                pass

        threading.Thread(target=tray_thread, daemon=True).start()

    def stop_server():
        try:
            server.should_exit = True
        except Exception:
            pass
        for _ in range(30):
            if not server.should_exit:
                break
            time.sleep(0.1)

    try:
        webview.start(debug=False)
    finally:
        stop_server()
        time.sleep(0.3)
        os._exit(0)


if __name__ == "__main__":
    main()
