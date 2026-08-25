import asyncio
import faulthandler
import json
import logging
import signal
import sys
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

faulthandler.register(signal.SIGUSR1)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("/tmp/pandl-app.log")],
)

from backend.config import Config, config as cfg
from backend.core.aria2 import Aria2LowSpeed, Aria2RetryableError, Aria2Unavailable, allocated_size, aria2_available, download_with_aria2
from backend.core.downloader import DownloadCancelled, FileDownloader
from backend.core.downloader_v2 import V2Downloader, allocated_bytes as v2_allocated_bytes
from backend.core.tasks import (
    STATUS_DOWNLOADING,
    STATUS_PREPARING,
    DownloadTask,
    TaskItem,
    TaskManager,
)
from backend.providers.base import ProviderError
from backend.providers.quark import QuarkProvider

app = FastAPI(title="pan-dl", version="0.1.0")

quark = QuarkProvider(cfg)
manager = TaskManager(cfg)

def _app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parent.parent


FRONTEND = _app_root() / "frontend" / "index.html"
FAVICON = _app_root() / "frontend" / "favicon.svg"


class ParseRequest(BaseModel):
    url: str
    passcode: str = ""


class TaskCreateRequest(BaseModel):
    provider: str
    url: str
    passcode: str = ""
    rel_paths: List[str]
    dest_dir: Optional[str] = None


class SettingsUpdate(BaseModel):
    quark_cookie: Optional[str] = None
    download_dir: Optional[str] = None
    max_concurrent_tasks: Optional[int] = None
    connections_per_task: Optional[int] = None
    segment_mb: Optional[int] = None
    download_engine: Optional[str] = None
    aria2_min_speed_mb: Optional[int] = None
    aria2_watch_seconds: Optional[int] = None
    aria2_max_restarts: Optional[int] = None
    aria2_refresh_every_restarts: Optional[int] = None
    aria2_mirror_count: Optional[int] = None
    aria2_disk_cache_mb: Optional[int] = None
    aria2_lowest_speed_kb: Optional[int] = None
    v2_url_pool_size: Optional[int] = None
    aria2_uri_selector: Optional[str] = None
    quark_prefer_path: Optional[str] = None
    quark_auth_mode: Optional[str] = None


def quark_guest_mode() -> bool:
    return cfg.quark_auth_mode == "guest" or (cfg.quark_auth_mode == "auto" and not cfg.quark_cookie)


def require_quark_login_if_needed():
    if cfg.quark_auth_mode == "login" and not cfg.quark_cookie:
        raise ProviderError("当前设置为登录模式，请先到设置页扫码登录夸克账号", code="auth")


def safe_dest(root: str, rel_path: str) -> Path:
    root_path = Path(root).expanduser().resolve()
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p and p not in (".", "..")]
    dest = root_path.joinpath(*parts)
    if not str(dest).startswith(str(root_path)):
        raise ProviderError("非法保存路径", code="bad_path")
    return dest


async def retry_quark_network(task: DownloadTask, label: str, fn):
    attempts = 0
    while True:
        try:
            return await fn()
        except ProviderError as exc:
            if exc.code != "network":
                raise
            attempts += 1
            if attempts > cfg.aria2_max_restarts:
                raise IOError(f"{label}多次网络连接失败，请稍后重试")
            task.current_file = f"{label}网络重试{attempts}次"
            await asyncio.sleep(min(30, 2 + attempts))


async def sleep_with_status(task: DownloadTask, message: str, seconds: int):
    for remaining in range(seconds, 0, -1):
        if task.cancel_event.is_set():
            raise DownloadCancelled()
        task.current_file = f"{message} · {remaining}s 后重试"
        await asyncio.sleep(1)


async def quark_runner(task: DownloadTask):
    payload = getattr(task, "_payload")
    task.status = STATUS_PREPARING
    require_quark_login_if_needed()
    guest = quark_guest_mode()
    plan = await retry_quark_network(
        task,
        "解析分享",
        lambda: quark.build_plan(payload["url"], payload.get("passcode", ""), payload["rel_paths"], guest=guest),
    )
    task.title = plan.title
    task.items = [
        TaskItem(name=e.node.name, rel_path=e.rel_path, size=e.node.size)
        for e in plan.entries
    ]
    task.reset_progress()

    mode = await retry_quark_network(task, "检测直链", lambda: quark.probe_mode(plan))
    plan.mode = mode
    task.mode = mode
    if mode == "guest":
        plan.guest = True
    if mode == "relay":
        task.current_file = "接力转存中（取直链后立即释放空间）"
        await retry_quark_network(task, "接力转存", lambda: quark.prepare_transfer(plan))
    task.status = STATUS_DOWNLOADING

    for entry, item in zip(plan.entries, list(task.items)):
        if item.size > 0 and item.downloaded >= item.size:
            continue
        if task.cancel_event.is_set():
            raise DownloadCancelled()
        task.current_file = item.name

        dest = safe_dest(task.dest_dir, item.rel_path)
        if item.downloaded == 0:
            prior = min(allocated_size(dest), item.size)
            if prior > 0:
                item.downloaded = prior
                task.downloaded += prior
        meta_path = dest.with_name(dest.name + ".pandl.json")
        if meta_path.exists() and item.downloaded == 0:
            try:
                import json as _json

                mdata = _json.loads(meta_path.read_text("utf-8"))
                prior = sum(int(s.get("done") or 0) for s in mdata.get("segments") or [])
                if 0 < prior <= item.size:
                    item.downloaded = prior
                    task.downloaded += prior
            except Exception:
                pass

        attempt = {"n": 0}

        async def url_fn(e=entry, p=plan):
            attempt["n"] += 1
            return await quark.url_for(p, e, refresh=attempt["n"] > 1)

        async def urls_fn(e=entry, p=plan):
            count = max(1, min(int(cfg.aria2_mirror_count), 5))
            first_url, headers = await url_fn(e, p)
            urls = [first_url]
            for _ in range(count - 1):
                try:
                    next_url, _ = await quark.url_for(p, e, refresh=True)
                    if next_url not in urls:
                        urls.append(next_url)
                except ProviderError:
                    break
                await asyncio.sleep(0.4)
            return urls, headers

        def progress(delta, _item=item, _task=task):
            _item.downloaded += delta
            _task.downloaded += delta
            _task.note_progress(delta)

        def absolute_progress(value, _item=item, _task=task):
            value = min(max(int(value), 0), _item.size)
            delta = value - _item.downloaded
            if delta > 0:
                _item.downloaded = value
                _task.downloaded += delta
                _task.note_progress(delta)

        if cfg.download_engine == "v2":
            prior = min(v2_allocated_bytes(dest), item.size)
            if prior > item.downloaded:
                delta = prior - item.downloaded
                item.downloaded = prior
                task.downloaded += delta

            cached_v2_url = {"url": None, "headers": None}
            cached_v2_pool = {"urls": [], "headers": None, "idx": 0}
            v2_lock = asyncio.Lock()

            async def v2_url_fn(force_refresh=False):
                async with v2_lock:
                    pool_size = max(1, min(int(cfg.v2_url_pool_size), 20))
                    if pool_size == 1:
                        if force_refresh or not cached_v2_url["url"]:
                            cached_v2_url["url"], cached_v2_url["headers"] = await url_fn()
                        return cached_v2_url["url"], cached_v2_url["headers"]
                    if force_refresh or not cached_v2_pool["urls"]:
                        urls = []
                        headers = None
                        for i in range(pool_size):
                            u, h = await quark.url_for(plan, entry, refresh=i > 0 or force_refresh)
                            headers = h
                            if u not in urls:
                                urls.append(u)
                            await asyncio.sleep(0.15)
                        cached_v2_pool["urls"] = urls
                        cached_v2_pool["headers"] = headers
                        cached_v2_pool["idx"] = 0
                    urls = cached_v2_pool["urls"]
                    idx = int(cached_v2_pool["idx"])
                    cached_v2_pool["idx"] = idx + 1
                    return urls[idx % len(urls)], cached_v2_pool["headers"]

            downloader = V2Downloader(
                dest_path=dest,
                size=item.size,
                url_fn=v2_url_fn,
                connections=max(1, cfg.connections_per_task),
                progress_cb=None,
                absolute_progress_cb=absolute_progress,
                cancel_event=task.cancel_event,
                min_speed_mb=max(1, cfg.aria2_min_speed_mb or 1),
            )
            await downloader.run()
            continue

        if cfg.download_engine in ("auto", "aria2") and aria2_available():
            restarts = 0
            aria2_done = False
            cached_aria2_url = None
            cached_aria2_headers = None
            refresh_every = max(1, cfg.aria2_refresh_every_restarts)
            while True:
                should_refresh = cached_aria2_url is None or (restarts > 0 and restarts % refresh_every == 0)
                if should_refresh:
                    try:
                        cached_aria2_url, cached_aria2_headers = await urls_fn()
                    except ProviderError as exc:
                        if exc.code != "network":
                            raise
                        restarts += 1
                        if restarts > cfg.aria2_max_restarts:
                            raise IOError("夸克网络多次连接失败，请稍后重试")
                        await sleep_with_status(
                            task,
                            f"{item.name} · 夸克网络重试{restarts}次",
                            min(300, 30 + restarts * 10),
                        )
                        continue
                try:
                    task.current_file = f"{item.name} · aria2 重启{restarts}次"
                    await download_with_aria2(
                        url=cached_aria2_url,
                        headers=cached_aria2_headers,
                        dest_path=dest,
                        connections=max(1, cfg.connections_per_task),
                        progress_cb=progress,
                        absolute_progress_cb=absolute_progress,
                        cancel_event=task.cancel_event,
                        min_speed_mb=cfg.aria2_min_speed_mb,
                        watch_seconds=cfg.aria2_watch_seconds,
                        initial_downloaded=item.downloaded,
                        uri_selector=cfg.aria2_uri_selector,
                        disk_cache_mb=cfg.aria2_disk_cache_mb,
                        lowest_speed_kb=cfg.aria2_lowest_speed_kb,
                    )
                    for leftover in (
                        dest.with_name(dest.name + ".part"),
                        dest.with_name(dest.name + ".pandl.json"),
                    ):
                        try:
                            if leftover.exists():
                                leftover.unlink()
                        except OSError:
                            pass
                    aria2_done = True
                    break
                except Aria2LowSpeed:
                    restarts += 1
                    if restarts > cfg.aria2_max_restarts:
                        raise IOError("aria2 多次低速重启仍无法稳定提速，请稍后重试或降低速度阈值")
                    cached_aria2_url = None
                    await sleep_with_status(
                        task,
                        f"{item.name} · 低速等待重试{restarts}次",
                        min(60, 20 + restarts * 5),
                    )
                    continue
                except Aria2RetryableError:
                    restarts += 1
                    if restarts > cfg.aria2_max_restarts:
                        raise IOError("aria2 多次断链重试仍无法稳定下载，请稍后重试")
                    await sleep_with_status(
                        task,
                        f"{item.name} · aria2 断链重试{restarts}次",
                        min(600, 30 + restarts * 15),
                    )
                    continue
                except Aria2Unavailable:
                    if cfg.download_engine == "aria2":
                        raise
                    break
                except asyncio.CancelledError:
                    raise DownloadCancelled()
                except Exception:
                    if cfg.download_engine == "aria2":
                        raise
                    break
            if aria2_done:
                continue

        downloader = FileDownloader(
            dest_path=dest,
            size=item.size,
            url_fn=url_fn,
            connections=max(1, cfg.connections_per_task),
            segment_mb=cfg.segment_mb,
            progress_cb=progress,
        )
        try:
            await downloader.run()
        finally:
            await downloader.aclose()
    await quark.finalize_plan(plan)
    quark.persist_cookies()


@app.on_event("startup")
async def startup():
    manager.register_runner("quark", quark_runner)
    manager.start_monitor()
    Path(cfg.download_dir).expanduser().mkdir(parents=True, exist_ok=True)


@app.on_event("shutdown")
async def shutdown():
    await quark.close()


@app.get("/")
async def index():
    return FileResponse(FRONTEND)


@app.get("/favicon.svg")
async def favicon():
    return FileResponse(FAVICON, media_type="image/svg+xml")


@app.post("/api/quark/parse")
async def quark_parse(body: ParseRequest):
    try:
        require_quark_login_if_needed()
        plan = await quark.parse_share(body.url, body.passcode, guest=quark_guest_mode())
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc), "code": exc.code})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    free = None
    if cfg.quark_cookie and not quark_guest_mode():
        try:
            free = (await quark.check())["free_capacity"]
            quark.persist_cookies()
        except Exception:
            free = None

    def total_size(nodes) -> int:
        return sum(n.size if not n.is_dir else total_size(n.children) for n in nodes)

    return {
        "title": plan.title,
        "pwd_id": plan.pwd_id,
        "tree": [n.to_dict() for n in plan.roots],
        "total_size": total_size(plan.roots),
        "free_capacity": free,
    }


@app.post("/api/quark/check")
async def quark_check():
    try:
        return await quark.check()
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc), "code": exc.code})


@app.post("/api/quark/qrcode")
async def quark_qrcode():
    try:
        return await quark.qr_create()
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc), "code": exc.code})


class QRPollRequest(BaseModel):
    token: str


@app.get("/api/quark/files")
async def quark_files(pdir_fid: str = "0"):
    try:
        return await quark.list_own_files(pdir_fid)
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc), "code": exc.code})


class DeleteFilesRequest(BaseModel):
    fids: List[str]


@app.post("/api/quark/files/delete")
async def quark_delete_files(body: DeleteFilesRequest):
    if not body.fids:
        raise HTTPException(status_code=400, detail="fids 不能为空")
    try:
        await quark.delete_files(body.fids)
        return {"ok": True}
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc), "code": exc.code})


@app.post("/api/quark/qrcode/poll")
async def quark_qrcode_poll(body: QRPollRequest):
    try:
        return await quark.qr_poll(body.token)
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc), "code": exc.code})


@app.post("/api/tasks")
async def create_task(body: TaskCreateRequest):
    provider = body.provider
    if provider != "quark":
        raise HTTPException(status_code=400, detail="provider 必须是 quark")
    if not body.rel_paths:
        raise HTTPException(status_code=400, detail="请选择至少一个文件")

    dest_root = body.dest_dir or cfg.download_dir
    task = DownloadTask(
        title="", provider_name=provider, mode="auto", dest_dir=Path(dest_root).expanduser()
    )
    setattr(
        task,
        "_payload",
        {"url": body.url, "passcode": body.passcode, "rel_paths": body.rel_paths},
    )
    manager.add_task(task)
    return {"id": task.id}


@app.get("/api/tasks")
async def list_tasks(all: int = 0):
    return manager.list_snapshots(include_completed=bool(all))


@app.get("/api/tasks/stream")
async def stream_tasks():
    async def gen():
        yield f"data: {json.dumps(manager.list_snapshots(include_completed=True), ensure_ascii=False)}\n\n"
        while True:
            await asyncio.sleep(1)
            yield f"data: {json.dumps(manager.list_snapshots(include_completed=True), ensure_ascii=False)}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/tasks/{task_id}/{action}")
async def task_action(task_id: str, action: str):
    if action == "pause":
        ok = manager.pause(task_id)
    elif action == "resume":
        ok = manager.resume(task_id)
    else:
        raise HTTPException(status_code=400, detail="action 仅支持 pause/resume")
    if not ok:
        raise HTTPException(status_code=409, detail="当前状态不允许该操作")
    return {"ok": True}


@app.delete("/api/tasks/{task_id}")
async def delete_task(task_id: str):
    ok = manager.remove(task_id)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True}


@app.get("/api/settings")
async def get_settings():
    return cfg.public()


@app.post("/api/settings")
async def update_settings(body: SettingsUpdate):
    data = body.model_dump(exclude_none=True)
    if "quark_cookie" in data:
        cfg.quark_cookie = data["quark_cookie"].strip()
        await quark.close()
    if "download_dir" in data and data["download_dir"]:
        cfg.download_dir = data["download_dir"]
        Path(cfg.download_dir).expanduser().mkdir(parents=True, exist_ok=True)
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
        if key in data and isinstance(data[key], int) and (data[key] > 0 or key == "aria2_min_speed_mb"):
            setattr(cfg, key, data[key])
    if "quark_prefer_path" in data and data["quark_prefer_path"] in ("auto", "transfer"):
        cfg.quark_prefer_path = data["quark_prefer_path"]
    if "download_engine" in data and data["download_engine"] in ("auto", "aria2", "python", "v2"):
        cfg.download_engine = data["download_engine"]
    if "aria2_uri_selector" in data and data["aria2_uri_selector"] in ("inorder", "feedback", "adaptive"):
        cfg.aria2_uri_selector = data["aria2_uri_selector"]
    if "quark_auth_mode" in data and data["quark_auth_mode"] in ("auto", "login", "guest"):
        cfg.quark_auth_mode = data["quark_auth_mode"]
    cfg.save()
    return cfg.public()


@app.get("/api/engines")
async def engines():
    return {"aria2_available": aria2_available(), "download_engine": cfg.download_engine}


if __name__ == "__main__":
    import os

    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PAN_DL_PORT", "8765")))
