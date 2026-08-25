import asyncio
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional

from backend.config import Config
from backend.core.downloader import DownloadCancelled
from backend.providers.base import ProviderError


STATUS_PENDING = "pending"
STATUS_PREPARING = "preparing"
STATUS_DOWNLOADING = "downloading"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"


@dataclass
class TaskItem:
    name: str
    rel_path: str
    size: int
    downloaded: int = 0
    skipped: bool = False
    error: str = ""


class DownloadTask:
    def __init__(self, title: str, provider_name: str, mode: str, dest_dir: Path):
        self.id = uuid.uuid4().hex[:12]
        self.title = title
        self.provider = provider_name
        self.mode = mode
        self.dest_dir = dest_dir
        self.status = STATUS_PENDING
        self.error = ""
        self.items: List[TaskItem] = []
        self.current_file = ""
        self.downloaded = 0
        self.speed = 0.0
        self.created_at = time.time()
        self.finished_at = 0.0
        self.active_seconds = 0.0
        self._active_ts: Optional[float] = None
        self.cancel_event = asyncio.Event()
        self._last_downloaded = 0
        self._last_ts = time.monotonic()
        self._last_progress_ts = self._last_ts

    def to_record(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "provider": self.provider,
            "mode": self.mode,
            "dest_dir": str(self.dest_dir),
            "status": self.status,
            "error": self.error,
            "items": [asdict(i) for i in self.items],
            "downloaded": self.downloaded,
            "active_seconds": round(self.active_seconds, 1),
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "payload": getattr(self, "_payload", None),
        }

    @classmethod
    def from_record(cls, data: dict) -> "DownloadTask":
        task = cls(
            title=data.get("title") or "",
            provider_name=data.get("provider") or "",
            mode=data.get("mode") or "auto",
            dest_dir=Path(data.get("dest_dir") or "."),
        )
        task.id = data.get("id") or task.id
        task.status = data.get("status") or STATUS_CANCELLED
        if task.status in (STATUS_PENDING, STATUS_PREPARING, STATUS_DOWNLOADING):
            task.status = STATUS_CANCELLED
        task.error = data.get("error") or ""
        task.items = [TaskItem(**i) for i in data.get("items") or []]
        task.downloaded = int(data.get("downloaded") or sum(i.downloaded for i in task.items))
        task.active_seconds = float(data.get("active_seconds") or 0.0)
        task.created_at = float(data.get("created_at") or time.time())
        task.finished_at = float(data.get("finished_at") or 0.0)
        payload = data.get("payload")
        if isinstance(payload, dict):
            setattr(task, "_payload", payload)
        return task

    @property
    def total(self) -> int:
        return sum(i.size for i in self.items)

    def tick_time(self):
        now = time.monotonic()
        if self.status == STATUS_DOWNLOADING and self._active_ts is not None:
            self.active_seconds += min(now - self._active_ts, 5.0)
        self._active_ts = now

    def tick_speed(self):
        now = time.monotonic()
        dt = now - self._last_ts
        if dt >= 0.5:
            instant = max(self.downloaded - self._last_downloaded, 0) / dt
            if instant > 0:
                self._last_progress_ts = now
                self.speed = instant if self.speed <= 0 else self.speed * 0.65 + instant * 0.35
            elif now - self._last_progress_ts >= 3:
                self.speed = 0.0
            else:
                self.speed *= 0.92
                if self.speed < 1024:
                    self.speed = 0.0
            self._last_downloaded = self.downloaded
            self._last_ts = now

    def note_progress(self, delta: int):
        if delta <= 0:
            return
        self._last_progress_ts = time.monotonic()

    def reset_progress(self):
        self.downloaded = 0
        self.speed = 0.0
        now = time.monotonic()
        self._last_downloaded = 0
        self._last_ts = now
        self._last_progress_ts = now

    def snapshot(self) -> dict:
        done_files = sum(1 for i in self.items if i.skipped or (i.size > 0 and i.downloaded >= i.size))
        skipped_files = sum(1 for i in self.items if i.skipped)
        skipped_bytes = sum(i.size for i in self.items if i.skipped)
        eta = 0.0
        if self.speed > 1 and self.status == STATUS_DOWNLOADING:
            eta = max(self.total - self.downloaded, 0) / self.speed
        return {
            "id": self.id,
            "title": self.title,
            "provider": self.provider,
            "mode": self.mode,
            "status": self.status,
            "error": self.error,
            "current_file": self.current_file,
            "total": self.total,
            "downloaded": min(self.downloaded, self.total),
            "speed": round(self.speed),
            "eta": round(eta),
            "active_seconds": round(self.active_seconds),
            "files_total": len(self.items),
            "files_done": done_files,
            "files_skipped": skipped_files,
            "bytes_skipped": skipped_bytes,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "items": [
                {
                    "name": i.name,
                    "rel_path": i.rel_path,
                    "size": i.size,
                    "downloaded": min(i.downloaded, i.size),
                    "skipped": i.skipped,
                    "error": i.error,
                }
                for i in self.items
            ],
        }


class TaskManager:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tasks: Dict[str, DownloadTask] = {}
        self._runners: Dict[str, Callable[[DownloadTask], Awaitable[None]]] = {}
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._store_path = Path.home() / ".pan-dl" / "tasks.json"
        self._last_save = 0.0
        self.load()

    @property
    def semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(max(1, self.cfg.max_concurrent_tasks))
        return self._semaphore

    def register_runner(self, provider: str, runner: Callable[[DownloadTask], Awaitable[None]]):
        self._runners[provider] = runner

    def add_task(self, task: DownloadTask):
        self.tasks[task.id] = task
        self.save(force=True)
        self._launch(task)

    def _launch(self, task: DownloadTask):
        runner = self._runners.get(task.provider)
        if not runner:
            task.status = STATUS_FAILED
            task.error = f"未知下载器: {task.provider}"
            self.save(force=True)
            return
        task.status = STATUS_PENDING
        task.error = ""
        task.finished_at = 0.0
        task.cancel_event.clear()
        self.save(force=True)
        asyncio.get_running_loop().create_task(self._guarded_run(task))

    async def _guarded_run(self, task: DownloadTask):
        try:
            async with self.semaphore:
                await self._runners[task.provider](task)
            if task.status not in (STATUS_CANCELLED, STATUS_FAILED):
                task.status = STATUS_COMPLETED
                task.finished_at = time.time()
        except DownloadCancelled:
            task.status = STATUS_CANCELLED
            task.finished_at = time.time()
        except ProviderError as exc:
            task.status = STATUS_FAILED
            task.error = str(exc)
            task.finished_at = time.time()
        except Exception as exc:
            task.status = STATUS_FAILED
            task.error = f"{type(exc).__name__}: {exc}"
            task.finished_at = time.time()
        finally:
            self.save(force=True)

    def pause(self, task_id: str) -> bool:
        task = self.tasks.get(task_id)
        if task and task.status in (STATUS_DOWNLOADING, STATUS_PREPARING, STATUS_PENDING):
            task.cancel_event.set()
            self.save(force=True)
            return True
        return False

    def resume(self, task_id: str) -> bool:
        task = self.tasks.get(task_id)
        if task and task.status in (STATUS_CANCELLED, STATUS_FAILED):
            self._launch(task)
            return True
        return False

    def remove(self, task_id: str) -> bool:
        task = self.tasks.pop(task_id, None)
        if not task:
            return False
        task.cancel_event.set()
        self.save(force=True)
        return True

    def list_snapshots(self, include_completed: bool = False) -> List[dict]:
        tasks = sorted(self.tasks.values(), key=lambda t: t.created_at)
        if not include_completed:
            tasks = [t for t in tasks if t.status != STATUS_COMPLETED]
        return [t.snapshot() for t in tasks]

    def start_monitor(self):
        async def _monitor():
            while True:
                for t in self.tasks.values():
                    t.tick_time()
                    if t.status == STATUS_DOWNLOADING:
                        t.tick_speed()
                        self.save()
                await asyncio.sleep(0.5)

        asyncio.get_running_loop().create_task(_monitor())

    def load(self):
        if not self._store_path.exists():
            return
        try:
            data = json.loads(self._store_path.read_text("utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        for row in data.get("tasks") or []:
            try:
                task = DownloadTask.from_record(row)
            except (TypeError, ValueError):
                continue
            self.tasks[task.id] = task

    def save(self, force: bool = False):
        now = time.monotonic()
        if not force and now - self._last_save < 2.0:
            return
        self._last_save = now
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        active = [t.to_record() for t in self.tasks.values() if t.status != STATUS_COMPLETED]
        tmp = self._store_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"tasks": active}, ensure_ascii=False, indent=2), "utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._store_path)
