import asyncio
import hashlib
import http.server
import os
import random
import socketserver
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.core.downloader import DownloadCancelled, FileDownloader
from backend.core.downloader_v2 import RangeJob, V2Downloader

FILE_SIZE = 24 * 1024 * 1024
PORT = 8901


class RangeHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = Path(__file__).parent / "fixture.bin"
        size = FILE_SIZE
        range_header = self.headers.get("Range")
        if range_header:
            start = int(range_header.split("=")[1].split("-")[0])
            end = size - 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(end - start + 1))
        else:
            start = 0
            end = size - 1
            self.send_response(200)
            self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            try:
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
                    import time as _t
                    _t.sleep(0.003)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def log_message(self, *args):
        pass


def start_server():
    socketserver.TCPServer.allow_reuse_address = True
    server = socketserver.ThreadingTCPServer(("127.0.0.1", PORT), RangeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


async def main():
    fixture = Path(__file__).parent / "fixture.bin"
    if not fixture.exists() or fixture.stat().st_size != FILE_SIZE:
        fixture.write_bytes(random.randbytes(FILE_SIZE))
    expected_md5 = hashlib.md5(fixture.read_bytes()).hexdigest()

    server = start_server()
    url = f"http://127.0.0.1:{PORT}/fixture.bin"
    dest = Path("/tmp/pandl-test/downloaded.bin")
    meta = dest.with_suffix(dest.suffix + ".pandl.json")

    async def url_fn():
        return url, {}

    async def run_download(cancel_after=None):
        dl = FileDownloader(
            dest_path=dest,
            size=FILE_SIZE,
            url_fn=url_fn,
            connections=4,
            segment_mb=4,
        )
        task = asyncio.create_task(dl.run())
        if cancel_after:
            await asyncio.sleep(cancel_after)
            dl.cancel_event.set()
            try:
                await task
            except DownloadCancelled:
                pass
            await dl.aclose()
            return False
        await task
        await dl.aclose()
        return True

    print("[1] cancel midway to simulate interruption")
    await run_download(cancel_after=0.4)
    assert dest.with_suffix(dest.suffix + ".part").exists(), "part file missing after cancel"
    saved = sum(s["done"] for s in __import__("json").loads(meta.read_text())["segments"])
    print(f"    interrupted at {saved / FILE_SIZE * 100:.1f}%")

    print("[2] resume and finish")
    ok = await run_download()
    assert ok
    got_md5 = hashlib.md5(dest.read_bytes()).hexdigest()
    assert got_md5 == expected_md5, f"md5 mismatch: {got_md5}"
    assert not meta.exists(), "meta should be cleaned"
    print(f"    md5 verified: {got_md5[:16]}... PASS")

    print("[3] fresh single download")
    dest.unlink(missing_ok=True)
    ok = await run_download()
    assert ok and hashlib.md5(dest.read_bytes()).hexdigest() == expected_md5
    print("    PASS")

    print("[4] v2 repeated range failures surface an error")
    v2 = V2Downloader(
        dest_path=Path("/tmp/pandl-test/v2-fail.bin"),
        size=1024,
        url_fn=lambda force_refresh=False: (url, {}),
        connections=1,
        progress_cb=None,
        absolute_progress_cb=None,
        cancel_event=asyncio.Event(),
    )

    async def fail_range(job, force_refresh=False):
        raise RuntimeError("simulated range failure")

    async def no_sleep(_seconds):
        return None

    import backend.core.downloader_v2 as v2_mod

    original_sleep = v2_mod.asyncio.sleep
    v2._download_range = fail_range
    v2._missing_within = lambda job: [job]
    v2_mod.asyncio.sleep = no_sleep
    q = asyncio.Queue()
    q.put_nowait(RangeJob(0, 1024))
    try:
        try:
            await v2._worker(q, 0)
            raise AssertionError("v2 worker should fail after repeated range errors")
        except IOError as exc:
            assert "v2 分片多次失败" in str(exc)
    finally:
        v2_mod.asyncio.sleep = original_sleep
        await v2._client.aclose()
    print("    PASS")

    server.shutdown()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
