import json
import os
import threading
from pathlib import Path
from typing import Optional

CONFIG_DIR = Path.home() / ".pan-dl"
CONFIG_FILE = CONFIG_DIR / "config.json"

DEFAULT_QUARK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/2.5.20.240409 Chrome/100.0.4896.160 "
    "Electron/23.3.13 Safari/537.36 Channel/pckk_other_ch"
)


def _default_download_dir() -> str:
    return str(Path.home() / "Downloads" / "pan-dl")


class Config:
    def __init__(self):
        self._lock = threading.Lock()
        self.quark_cookie: str = ""
        self.download_dir: str = _default_download_dir()
        self.max_concurrent_tasks: int = 2
        self.connections_per_task: int = 1
        self.segment_mb: int = 64
        self.download_engine: str = "auto"
        self.aria2_min_speed_mb: int = 0
        self.aria2_watch_seconds: int = 300
        self.aria2_max_restarts: int = 200
        self.aria2_refresh_every_restarts: int = 2
        self.aria2_mirror_count: int = 1
        self.aria2_uri_selector: str = "adaptive"
        self.aria2_disk_cache_mb: int = 64
        self.aria2_lowest_speed_kb: int = 64
        self.v2_url_pool_size: int = 1
        self.quark_ua: str = DEFAULT_QUARK_UA
        self.quark_prefer_path: str = "auto"
        self.quark_auth_mode: str = "auto"
        self.load()

    def load(self):
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text("utf-8"))
                for key in (
                    "quark_cookie",
                    "download_dir",
                    "download_engine",
                    "quark_ua",
                    "quark_prefer_path",
                    "quark_auth_mode",
                    "aria2_uri_selector",
                ):
                    setattr(self, key, data.get(key, "") or getattr(self, key))
                for key in (
                    "max_concurrent_tasks",
                    "connections_per_task",
                    "segment_mb",
                    "aria2_min_speed_mb",
                    "aria2_watch_seconds",
                    "aria2_max_restarts",
                    "aria2_refresh_every_restarts",
                    "aria2_mirror_count",
                    "aria2_disk_cache_mb",
                    "aria2_lowest_speed_kb",
                    "v2_url_pool_size",
                ):
                    v = data.get(key)
                    if isinstance(v, int) and (v > 0 or key == "aria2_min_speed_mb"):
                        setattr(self, key, v)
            except (json.JSONDecodeError, OSError):
                pass

    def save(self):
        with self._lock:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            data = {
                "quark_cookie": self.quark_cookie,
                "download_dir": self.download_dir,
                "max_concurrent_tasks": self.max_concurrent_tasks,
                "connections_per_task": self.connections_per_task,
                "segment_mb": self.segment_mb,
                "download_engine": self.download_engine,
                "aria2_min_speed_mb": self.aria2_min_speed_mb,
                "aria2_watch_seconds": self.aria2_watch_seconds,
                "aria2_max_restarts": self.aria2_max_restarts,
                "aria2_refresh_every_restarts": self.aria2_refresh_every_restarts,
                "aria2_mirror_count": self.aria2_mirror_count,
                "aria2_uri_selector": self.aria2_uri_selector,
                "aria2_disk_cache_mb": self.aria2_disk_cache_mb,
                "aria2_lowest_speed_kb": self.aria2_lowest_speed_kb,
                "v2_url_pool_size": self.v2_url_pool_size,
                "quark_ua": self.quark_ua,
                "quark_prefer_path": self.quark_prefer_path,
                "quark_auth_mode": self.quark_auth_mode,
            }
            tmp = CONFIG_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, CONFIG_FILE)

    def public(self) -> dict:
        return {
            "has_quark_cookie": bool(self.quark_cookie),
            "quark_cookie_preview": self._preview(self.quark_cookie),
            "download_dir": self.download_dir,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "connections_per_task": self.connections_per_task,
            "segment_mb": self.segment_mb,
            "download_engine": self.download_engine,
            "aria2_min_speed_mb": self.aria2_min_speed_mb,
            "aria2_watch_seconds": self.aria2_watch_seconds,
            "aria2_max_restarts": self.aria2_max_restarts,
            "aria2_refresh_every_restarts": self.aria2_refresh_every_restarts,
            "aria2_mirror_count": self.aria2_mirror_count,
            "aria2_uri_selector": self.aria2_uri_selector,
            "aria2_disk_cache_mb": self.aria2_disk_cache_mb,
            "aria2_lowest_speed_kb": self.aria2_lowest_speed_kb,
            "v2_url_pool_size": self.v2_url_pool_size,
            "quark_prefer_path": self.quark_prefer_path,
            "quark_auth_mode": self.quark_auth_mode,
        }

    @staticmethod
    def _preview(value: Optional[str]) -> str:
        if not value:
            return ""
        if len(value) <= 12:
            return "***"
        return value[:6] + "..." + value[-4:]


config = Config()
