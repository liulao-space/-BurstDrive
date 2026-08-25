import asyncio
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

from backend.core.downloader import DownloadCancelled


CHUNK = 256 * 1024
SCAN_BLOCK_BYTES = 16 * 1024 * 1024
JOB_BYTES = 4 * 1024 * 1024
class V2Stalled(Exception):
    pass


@dataclass
class RangeJob:
    start: int
    end: int

    @property
    def size(self) -> int:
        return self.end - self.start


def allocated_bytes(path: Path) -> int:
    try:
        return path.stat().st_blocks * 512
    except OSError:
        return 0


def sparse_missing_ranges(path: Path, size: int, block_bytes: int = SCAN_BLOCK_BYTES) -> List[RangeJob]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if os.fstat(fd).st_size != size:
            os.ftruncate(fd, size)
        missing: List[RangeJob] = []
        offset = 0
        while offset < size:
            end = min(offset + block_bytes, size)
            try:
                data_off = os.lseek(fd, offset, os.SEEK_DATA)
            except OSError:
                missing.append(RangeJob(offset, size))
                break
            if data_off >= end:
                missing.append(RangeJob(offset, end))
                offset = end
                continue
            if data_off > offset:
                missing.append(RangeJob(offset, min(data_off, end)))
            try:
                hole_off = os.lseek(fd, data_off, os.SEEK_HOLE)
            except OSError:
                hole_off = end
            offset = max(min(hole_off, end), offset + 1)
    finally:
        os.close(fd)
    return merge_ranges(missing)


def merge_ranges(ranges: List[RangeJob]) -> List[RangeJob]:
    if not ranges:
        return []
    ranges = sorted(ranges, key=lambda r: r.start)
    merged = [ranges[0]]
    for r in ranges[1:]:
        last = merged[-1]
        if r.start <= last.end:
            last.end = max(last.end, r.end)
        else:
            merged.append(r)
    return merged


class V2Downloader:
    def __init__(
        self,
        dest_path: Path,
        size: int,
        url_fn: Callable[[bool], Awaitable[Tuple[str, Dict[str, str]]]],
        connections: int,
        progress_cb: Optional[Callable[[int], None]],
        absolute_progress_cb: Optional[Callable[[int], None]],
        cancel_event: asyncio.Event,
        min_speed_mb: int = 1,
    ):
        self.dest = dest_path
        self.size = size
        self.url_fn = url_fn
        self.connections = max(1, min(connections, 1024))
        self.progress_cb = progress_cb
        self.absolute_progress_cb = absolute_progress_cb
        self.cancel_event = cancel_event
        self.min_speed = max(1, min_speed_mb) * 1024 * 1024
        self.range_min_speed = max(16 * 1024, self.min_speed // max(self.connections * 4, 1))
        self._fd: Optional[int] = None
        self._last_disk_sync = 0.0
        self._client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=30.0),
            limits=httpx.Limits(max_connections=max(8, self.connections * 2), max_keepalive_connections=self.connections),
        )

    async def run(self):
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.dest), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if os.fstat(self._fd).st_size != self.size:
                os.ftruncate(self._fd, self.size)
            while True:
                if self.cancel_event.is_set():
                    raise DownloadCancelled()
                missing = sparse_missing_ranges(self.dest, self.size)
                if not missing:
                    return
                queue: asyncio.Queue[RangeJob] = asyncio.Queue()
                for r in missing:
                    for start in range(r.start, r.end, JOB_BYTES):
                        queue.put_nowait(RangeJob(start, min(start + JOB_BYTES, r.end)))
                workers = [asyncio.create_task(self._worker(queue, i)) for i in range(self.connections)]
                await asyncio.gather(*workers)
        finally:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            await self._client.aclose()

    async def _worker(self, queue: asyncio.Queue, worker_id: int):
        while not self.cancel_event.is_set():
            try:
                job = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            attempts = 0
            last_error: Optional[Exception] = None
            while attempts < 8:
                attempts += 1
                try:
                    await self._download_range(job, force_refresh=attempts > 1)
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    last_error = exc
                    missing = self._missing_within(job)
                    if not missing:
                        break
                    job = missing[0]
                    for extra in missing[1:]:
                        queue.put_nowait(extra)
                    await asyncio.sleep(min(20, attempts * 2))
            else:
                missing = self._missing_within(job)
                if missing:
                    detail = f": {last_error}" if last_error else ""
                    raise IOError(f"v2 分片多次失败，已停止避免假下载中{detail}")
            queue.task_done()

    def _missing_within(self, job: RangeJob) -> List[RangeJob]:
        ranges = []
        for r in sparse_missing_ranges(self.dest, self.size):
            start = max(job.start, r.start)
            end = min(job.end, r.end)
            if start < end:
                ranges.append(RangeJob(start, end))
        return ranges

    async def _download_range(self, job: RangeJob, force_refresh: bool = False):
        if self._fd is None:
            raise IOError("downloader not open")
        url, headers = await self.url_fn(force_refresh)
        written = 0
        req_headers = dict(headers)
        req_headers["Range"] = f"bytes={job.start}-{job.end - 1}"
        started = time.monotonic()
        last_check = started
        window_bytes = 0
        async with self._client.stream("GET", url, headers=req_headers) as resp:
            if resp.status_code in (401, 403, 410, 412, 429):
                raise V2Stalled(f"HTTP {resp.status_code}")
            if resp.status_code != 206:
                raise IOError(f"HTTP {resp.status_code}")
            async for chunk in resp.aiter_bytes(CHUNK):
                if self.cancel_event.is_set():
                    raise DownloadCancelled()
                if not chunk:
                    continue
                remain = job.size - written
                data = chunk[:remain]
                os.pwrite(self._fd, data, job.start + written)
                written += len(data)
                window_bytes += len(data)
                if self.progress_cb:
                    self.progress_cb(len(data))
                now = time.monotonic()
                if self.absolute_progress_cb and now - self._last_disk_sync >= 2:
                    self.absolute_progress_cb(min(allocated_bytes(self.dest), self.size))
                    self._last_disk_sync = now
                if now - last_check >= 20:
                    if window_bytes / max(now - last_check, 1) < self.range_min_speed:
                        raise V2Stalled("slow range")
                    last_check = now
                    window_bytes = 0
                if written >= job.size:
                    return
        if written < job.size:
            raise V2Stalled("range ended early")
