import asyncio
import os
import re
import signal
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence, Union


class Aria2Unavailable(Exception):
    pass


class Aria2LowSpeed(Exception):
    pass


class Aria2RetryableError(Exception):
    pass


SIZE_UNITS = {
    "B": 1,
    "KiB": 1024,
    "MiB": 1024 ** 2,
    "GiB": 1024 ** 3,
    "TiB": 1024 ** 4,
}


def parse_size(value: str, unit: str) -> int:
    return int(float(value) * SIZE_UNITS[unit])


def parse_speed(value: str, unit: str) -> float:
    return float(value) * SIZE_UNITS[unit]


def aria2_available() -> bool:
    return shutil.which("aria2c") is not None


def allocated_size(path: Path) -> int:
    try:
        stat = path.stat()
    except OSError:
        return 0
    return int(getattr(stat, "st_blocks", 0) * 512)


def _aria2_processes():
    if os.name == "nt":
        return
    result = subprocess.run(["pgrep", "-f", "aria2c"], capture_output=True, text=True)
    for raw in result.stdout.splitlines():
        raw = raw.strip()
        if not raw.isdigit():
            continue
        pid = int(raw)
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
        if cmd.returncode == 0:
            yield pid, cmd.stdout.strip()


def running_aria2_for_target(dest_path: Path) -> list[int]:
    parent = str(dest_path.parent)
    name = dest_path.name
    result = []
    for pid, command in _aria2_processes():
        if "aria2c" in command and parent in command and name in command:
            result.append(pid)
    return result


def kill_aria2_for_target(dest_path: Path, keep_oldest: bool = False) -> int:
    killed = 0
    pids = running_aria2_for_target(dest_path)
    if keep_oldest and pids:
        pids = sorted(pids)[1:]
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            killed += 1
        except OSError:
            pass
    if killed:
        time.sleep(1)
        remaining = sorted(running_aria2_for_target(dest_path))
        keep_pid = remaining[0] if keep_oldest and remaining else None
        for pid in remaining:
            if pid == keep_pid:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return killed


async def download_with_aria2(
    url: Union[str, Sequence[str]],
    headers: Dict[str, str],
    dest_path: Path,
    connections: int,
    progress_cb: Optional[Callable[[int], None]],
    cancel_event: asyncio.Event,
    absolute_progress_cb: Optional[Callable[[int], None]] = None,
    min_speed_mb: int = 0,
    watch_seconds: int = 45,
    initial_downloaded: int = 0,
    uri_selector: str = "adaptive",
    disk_cache_mb: int = 64,
    lowest_speed_kb: int = 64,
) -> None:
    aria2c = shutil.which("aria2c")
    if not aria2c:
        raise Aria2Unavailable("aria2c 未安装")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    stat_path = dest_path.parent / ".pandl-aria2-server-stat"
    existing = running_aria2_for_target(dest_path)
    if existing:
        raise IOError("该文件已有 aria2c 下载进程在运行，请不要重复创建任务")
    args = [
        aria2c,
        "--continue=true",
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--file-allocation=none",
        f"--split={connections}",
        f"--max-connection-per-server={connections}",
        "--min-split-size=1M",
        "--piece-length=1M",
        "--max-tries=0",
        "--retry-wait=5",
        "--timeout=20",
        "--connect-timeout=15",
        f"--lowest-speed-limit={max(0, int(lowest_speed_kb))}K",
        "--summary-interval=1",
        "--console-log-level=notice",
        "--download-result=hide",
        "--enable-color=false",
        f"--uri-selector={uri_selector if uri_selector in ('inorder', 'feedback', 'adaptive') else 'adaptive'}",
        "--reuse-uri=true",
        f"--disk-cache={max(0, int(disk_cache_mb))}M",
        "--server-stat-timeout=3600",
        "--server-stat-if",
        str(stat_path),
        "--server-stat-of",
        str(stat_path),
        "--dir",
        str(dest_path.parent),
        "--out",
        dest_path.name,
    ]
    for key, value in headers.items():
        args.extend(["--header", f"{key}: {value}"])
    urls = [url] if isinstance(url, str) else list(url)
    args.extend(urls)

    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(dest_path.parent),
    )

    async def cancel_monitor():
        while proc.returncode is None:
            if cancel_event.is_set():
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()
                return
            await asyncio.sleep(1)

    monitor_task = asyncio.create_task(cancel_monitor())
    output = []
    last_reported = max(initial_downloaded, 0)
    started_at = time.monotonic()
    last_progress_at = started_at
    last_disk_check_at = started_at
    speed_window_started_at = started_at
    speed_window_started_bytes = last_reported
    low_since: Optional[float] = None
    low_speed_restart = False
    progress_re = re.compile(r"([0-9]+(?:\.[0-9]+)?)(B|KiB|MiB|GiB|TiB)/")
    speed_re = re.compile(r"DL:([0-9]+(?:\.[0-9]+)?)(B|KiB|MiB|GiB|TiB)")
    try:
        if proc.stdout:
            buf = ""
            while True:
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(4096), timeout=1)
                except asyncio.TimeoutError:
                    chunk = b""
                if chunk:
                    text = chunk.decode("utf-8", errors="ignore")
                    buf = (buf + text)[-8192:]
                    output.append(text.strip())
                    if len(output) > 20:
                        output.pop(0)
                    matches = progress_re.findall(buf)
                    if matches:
                        downloaded = parse_size(*matches[-1])
                        if absolute_progress_cb:
                            absolute_progress_cb(downloaded)
                        else:
                            delta = max(downloaded - last_reported, 0)
                            if delta and progress_cb:
                                progress_cb(delta)
                        if downloaded > last_reported:
                            last_progress_at = time.monotonic()
                        last_reported = downloaded
                elif proc.returncode is not None:
                    break
                now = time.monotonic()
                if absolute_progress_cb and now - last_disk_check_at >= 2:
                    disk_downloaded = allocated_size(dest_path)
                    if disk_downloaded > last_reported:
                        absolute_progress_cb(disk_downloaded)
                        last_reported = disk_downloaded
                        last_progress_at = now
                    last_disk_check_at = now
                    if min_speed_mb > 0 and now - speed_window_started_at >= watch_seconds:
                        window_speed = max(disk_downloaded - speed_window_started_bytes, 0) / max(now - speed_window_started_at, 1)
                        threshold = min_speed_mb * 1024 * 1024
                        if window_speed < threshold:
                            low_speed_restart = True
                            proc.terminate()
                            break
                        speed_window_started_at = now
                        speed_window_started_bytes = disk_downloaded
                if watch_seconds > 0 and time.monotonic() - started_at > 25:
                    if time.monotonic() - last_progress_at >= watch_seconds:
                        low_speed_restart = True
                        proc.terminate()
                        break
                if min_speed_mb > 0 and time.monotonic() - started_at > 25:
                    speed_matches = speed_re.findall(buf)
                    if speed_matches:
                        speed = parse_speed(*speed_matches[-1])
                        threshold = min_speed_mb * 1024 * 1024
                        now = time.monotonic()
                        if speed < threshold:
                            low_since = low_since or now
                            if now - low_since >= watch_seconds:
                                low_speed_restart = True
                                proc.terminate()
                                break
                        else:
                            low_since = None
        code = await proc.wait()
    finally:
        await monitor_task

    if cancel_event.is_set():
        raise asyncio.CancelledError()
    if low_speed_restart:
        raise Aria2LowSpeed(f"aria2c 连续 {watch_seconds}s 真实落盘速度低于 {min_speed_mb}MB/s，自动刷新直链重启")
    if code != 0:
        tail = "\n".join(output[-5:])
        if code in (1, 5, 7, 9):
            raise Aria2RetryableError(f"aria2c 连接中断，退出码 {code}: {tail}")
        raise IOError(f"aria2c 下载失败，退出码 {code}: {tail}")
