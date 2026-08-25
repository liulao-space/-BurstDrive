import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger("pandl.downloader")

CHUNK = 256 * 1024
META_SUFFIX = ".pandl.json"
EXPIRED_CODES = {403, 410}
STALL_SECONDS = 20
THROUGHPUT_WINDOW_SECONDS = 30
THROUGHPUT_MIN_BYTES = 64 * 1024
REQUEST_CHUNK_BYTES = 8 * 1024 * 1024


class DownloadCancelled(Exception):
    pass


class LinkExpired(Exception):
    pass


def _part_file(dest: Path) -> Path:
    return dest.with_name(dest.name + ".part")


def _meta_file(dest: Path) -> Path:
    return dest.with_name(dest.name + META_SUFFIX)


class Segment:
    __slots__ = ("start", "end", "done")

    def __init__(self, start: int, end: int, done: int = 0):
        self.start = start
        self.end = end
        self.done = done

    @property
    def remaining(self) -> int:
        return self.end - self.start - self.done

    @property
    def total(self) -> int:
        return self.end - self.start


def _split_segments(size: int, segment_bytes: int) -> List[Segment]:
    segments: List[Segment] = []
    pos = 0
    while pos < size:
        seg_end = min(pos + segment_bytes, size)
        segments.append(Segment(pos, seg_end))
        pos = seg_end
    return segments


class FileDownloader:
    def __init__(
        self,
        dest_path: Path,
        size: int,
        url_fn: Callable[[], Awaitable[Tuple[str, Dict[str, str]]]],
        connections: int = 16,
        segment_mb: int = 64,
        progress_cb: Optional[Callable[[int], None]] = None,
        client: Optional[httpx.AsyncClient] = None,
    ):
        self.dest = dest_path
        self.size = size
        self.url_fn = url_fn
        self.connections = max(1, min(connections, 64))
        self.segment_bytes = max(4 * 1024 * 1024, segment_mb * 1024 * 1024)
        self.progress_cb = progress_cb
        self.cancel_event = asyncio.Event()
        self.client = client or httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=15.0, read=STALL_SECONDS, write=30.0, pool=30.0),
        )
        self._owns_client = client is None
        self._lock = asyncio.Lock()
        self._segments: List[Segment] = []
        self._last_save = 0.0
        self.fd: Optional[int] = None

    async def check_disk_space(self) -> None:
        free = shutil_disk_free(self.dest.parent)
        need = self.size - self._existing_progress()
        if free < need + (512 * 1024 * 1024):
            raise IOError(
                f"磁盘空间不足: 需要 {need / 1e9:.2f}GB, 剩余 {free / 1e9:.2f}GB"
            )

    def _existing_progress(self) -> int:
        return sum(s.done for s in self._segments)

    async def run(self) -> None:
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        await self.check_disk_space()
        self._load_or_init_state()

        part = _part_file(self.dest)
        meta = _meta_file(self.dest)

        if all(s.remaining <= 0 for s in self._segments):
            await self._finish(part, meta)
            return

        try:
            attempt = 0
            last_done = sum(s.done for s in self._segments)
            no_progress_rounds = 0
            while True:
                if self.cancel_event.is_set():
                    raise DownloadCancelled()
                attempt += 1
                try:
                    await self._download_round()
                    break
                except DownloadCancelled:
                    raise
                except LinkExpired as exc:
                    done_now = sum(s.done for s in self._segments)
                    if done_now > last_done + 512 * 1024:
                        last_done = done_now
                        no_progress_rounds = 0
                        attempt = 1
                        logger.info("round made progress (%.2fGB), continuing", done_now / 1e9)
                    else:
                        no_progress_rounds += 1
                        if no_progress_rounds >= 15:
                            raise IOError(
                                "连续多轮无法取得进展（可能被临时限速），"
                                "请稍后在任务列表点「继续」恢复下载"
                            )
                    logger.info("link refresh (round %d): %s", attempt, exc)
                    await asyncio.sleep(min(2 ** min(attempt, 5), 20))
        finally:
            self._save_state(force=True)

        if all(s.remaining <= 0 for s in self._segments):
            await self._finish(part, meta)
        else:
            if self.cancel_event.is_set():
                raise DownloadCancelled()
            raise IOError("下载未完成但连接已结束")

    async def _download_round(self) -> None:
        url, headers = await self.url_fn()
        logger.info("round start url=%s... conns=%d pending=%d",
                    url[:60], self.connections, sum(1 for s in self._segments if s.remaining > 0))
        pending = [s for s in self._segments if s.remaining > 0]
        if not pending:
            return

        probe_headers = dict(headers)
        probe_headers["Range"] = f"bytes={pending[0].start + pending[0].done}-{pending[0].end - 1}"
        async with self.client.stream("GET", url, headers=probe_headers) as resp:
            if resp.status_code in EXPIRED_CODES:
                raise LinkExpired(str(resp.status_code))
            if resp.status_code == 206:
                supports_range = True
            elif resp.status_code == 200:
                supports_range = False
            else:
                raise IOError(f"下载响应异常: HTTP {resp.status_code}")
            await resp.aclose()

        if not supports_range:
            self.connections = 1
            await self._single_stream(url, headers)
            return

        queue: asyncio.Queue = asyncio.Queue()
        for seg in pending:
            queue.put_nowait(seg)

        async def worker():
            while True:
                try:
                    seg = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                await self._fetch_segment(url, headers, seg)

        workers = [asyncio.create_task(worker()) for _ in range(self.connections)]
        try:
            await asyncio.gather(*workers)
            logger.info("round complete")
        except BaseException as exc:
            logger.warning("round aborted: %s: %s", type(exc).__name__, str(exc)[:80])
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise

    async def _fetch_segment(self, url: str, headers: Dict[str, str], seg: Segment) -> None:
        retries = 0
        while seg.remaining > 0:
            if self.cancel_event.is_set():
                raise DownloadCancelled()
            start = seg.start + seg.done
            req_end = min(seg.end - 1, start + REQUEST_CHUNK_BYTES - 1)
            req_headers = dict(headers)
            req_headers["Range"] = f"bytes={start}-{req_end}"
            try:
                async with self.client.stream("GET", url, headers=req_headers) as resp:
                    if resp.status_code in EXPIRED_CODES:
                        raise LinkExpired(str(resp.status_code))
                    if resp.status_code != 206:
                        raise IOError(f"分片请求异常: HTTP {resp.status_code}")
                    aiter = resp.aiter_bytes(CHUNK)
                    window_start = time.monotonic()
                    window_bytes = 0
                    while True:
                        try:
                            chunk = await asyncio.wait_for(
                                aiter.__anext__(), timeout=STALL_SECONDS
                            )
                        except StopAsyncIteration:
                            break
                        except asyncio.TimeoutError:
                            logger.info("seg %d-%d stalled, will refresh", seg.start, seg.end)
                            raise LinkExpired("stalled")
                        if self.cancel_event.is_set():
                            raise DownloadCancelled()
                        if not chunk:
                            continue
                        remain_in_seg = seg.remaining
                        data = chunk[:remain_in_seg]
                        os.pwrite(self.fd, data, start)
                        seg.done += len(data)
                        start += len(data)
                        window_bytes += len(data)
                        if self.progress_cb:
                            self.progress_cb(len(data))
                        elapsed = time.monotonic() - window_start
                        if elapsed >= THROUGHPUT_WINDOW_SECONDS:
                            if window_bytes < THROUGHPUT_MIN_BYTES:
                                logger.info(
                                    "seg %d-%d trickle (%dB in %.0fs), will refresh",
                                    seg.start, seg.end, window_bytes, elapsed,
                                )
                                raise LinkExpired("trickle")
                            window_start = time.monotonic()
                            window_bytes = 0
                        if seg.remaining <= 0:
                            break
                self._maybe_save_state()
                if seg.remaining > 0:
                    logger.info(
                        "seg %d-%d stream ended early at %.1fMB, will refresh",
                        seg.start, seg.end, seg.done / 1e6,
                    )
                    raise LinkExpired("stream ended early")
                retries = 0
            except LinkExpired:
                raise
            except httpx.ReadTimeout:
                raise LinkExpired("read timeout")
            except (httpx.HTTPError, IOError) as exc:
                logger.info("segment retry %d (seg %.1fMB done): %s: %s",
                            retries + 1, seg.done / 1e6, type(exc).__name__, str(exc)[:60])
                retries += 1
                if retries > 6:
                    raise IOError(f"分片重试失败: {exc}")
                await asyncio.sleep(min(2 ** retries, 15))

    async def _single_stream(self, url: str, headers: Dict[str, str]) -> None:
        seg_all = Segment(0, self.size, 0)
        if self._segments:
            done = sum(s.done for s in self._segments)
            seg_all.done = done
        if seg_all.remaining <= 0:
            return
        req_headers = dict(headers)
        req_headers.pop("Range", None)
        mode = "r+b"
        offset = seg_all.start + seg_all.done
        async with self.client.stream("GET", url, headers=req_headers) as resp:
            if resp.status_code >= 400:
                raise IOError(f"下载失败: HTTP {resp.status_code}")
            skipped = 0
            async for chunk in resp.aiter_bytes(CHUNK):
                if self.cancel_event.is_set():
                    raise DownloadCancelled()
                if skipped + len(chunk) <= offset:
                    skipped += len(chunk)
                    continue
                if skipped < offset:
                    cut = offset - skipped
                    chunk = chunk[cut:]
                    skipped = offset
                os.pwrite(self.fd, chunk, offset)
                offset += len(chunk)
                seg_all.done += len(chunk)
                if self.progress_cb:
                    self.progress_cb(len(chunk))
        self._segments = [seg_all]
        self._save_state(force=True)

    def _load_or_init_state(self) -> None:
        meta_path = _meta_file(self.dest)
        part = _part_file(self.dest)
        loaded = False
        if meta_path.exists() and part.exists():
            try:
                data = json.loads(meta_path.read_text("utf-8"))
                if int(data.get("size") or 0) == self.size:
                    self._segments = [
                        Segment(int(s["start"]), int(s["end"]), int(s["done"]))
                        for s in data.get("segments") or []
                    ]
                    loaded = bool(self._segments)
            except (json.JSONDecodeError, OSError, ValueError):
                loaded = False
        if not loaded:
            if self.size <= 0:
                self._segments = [Segment(0, 0)]
            else:
                self._segments = _split_segments(self.size, self.segment_bytes)
            self._save_state(force=True)
        self.fd = os.open(str(part), os.O_RDWR | os.O_CREAT, 0o644)
        actual = os.fstat(self.fd).st_size
        if actual != self.size:
            os.ftruncate(self.fd, self.size)

    def _save_state(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_save < 2.0:
            return
        self._last_save = now
        data = {
            "size": self.size,
            "dest": str(self.dest),
            "segments": [
                {"start": s.start, "end": s.end, "done": s.done}
                for s in self._segments
            ],
        }
        tmp_meta = _meta_file(self.dest).with_suffix(".tmp")
        tmp_meta.write_text(json.dumps(data), "utf-8")
        os.replace(tmp_meta, _meta_file(self.dest))

    def _maybe_save_state(self) -> None:
        self._save_state(force=False)

    async def _finish(self, part: Path, meta: Path) -> None:
        os.fsync(self.fd)
        os.close(self.fd)
        self.fd = None
        os.replace(part, self.dest)
        if meta.exists():
            meta.unlink()

    def close_fd(self):
        if getattr(self, "fd", None) is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    async def aclose(self):
        self.close_fd()
        if self._owns_client and self.client:
            await self.client.aclose()


def shutil_disk_free(path: Path) -> int:
    import shutil

    usage = shutil.disk_usage(str(path))
    return usage.free
