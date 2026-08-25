import asyncio
import io
import random
import time
import uuid
from typing import Dict, List, Optional, Tuple

import httpx
import qrcode
import qrcode.image.svg

from backend.config import Config
from backend.providers.base import (
    ProviderError,
    ShareNode,
    QUARK_RE,
    extract_pwd,
)


def cfg_has_cookie(cfg: Config) -> bool:
    return bool(cfg.quark_cookie)


class QuarkEntry:
    def __init__(self, node: ShareNode, rel_path: str):
        self.node = node
        self.rel_path = rel_path
        self.new_fid: str = ""
        self.transferred: bool = False
        self.cached_url: str = ""


def pack_batches(entries, budget: int):
    sorted_entries = sorted(entries, key=lambda e: e.node.size, reverse=True)
    bins: List[List] = []
    loads: List[int] = []
    for e in sorted_entries:
        placed = False
        for i, load in enumerate(loads):
            if load + e.node.size <= budget:
                bins[i].append(e)
                loads[i] += e.node.size
                placed = True
                break
        if not placed:
            bins.append([e])
            loads.append(e.node.size)
    return bins


class QuarkPlan:
    def __init__(self):
        self.pwd_id = ""
        self.stoken = ""
        self.title = ""
        self.roots: List[ShareNode] = []
        self.entries: List[QuarkEntry] = []
        self.mode = "transfer"
        self.tmp_dir_fid = ""
        self.finalized = False
        self.batch_count = 0
        self.guest = False

    def describe(self) -> dict:
        return {
            "mode": self.mode,
            "title": self.title,
            "pwd_id": self.pwd_id,
            "files": [
                {
                    "name": e.node.name,
                    "rel_path": e.rel_path,
                    "size": e.node.size,
                    "fid": e.node.fid,
                    "share_fid_token": e.node.share_fid_token,
                }
                for e in self.entries
            ],
        }


class QuarkProvider:
    H5 = "https://drive-h.quark.cn"
    PC = "https://drive-pc.quark.cn"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.client: Optional[httpx.AsyncClient] = None
        self._tmp_fid_cache = ""

    def _ensure_client(self, guest: bool = False) -> httpx.AsyncClient:
        if self.client is None:
            cookies = {}
            if self.cfg.quark_cookie and not guest:
                for pair in self.cfg.quark_cookie.split(";"):
                    pair = pair.strip()
                    if "=" in pair:
                        k, v = pair.split("=", 1)
                        cookies[k.strip()] = v.strip()
            self.client = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=15.0),
                headers={
                    "User-Agent": self.cfg.quark_ua,
                    "Referer": "https://pan.quark.cn/",
                    "Origin": "https://pan.quark.cn",
                },
                cookies=cookies,
                follow_redirects=True,
            )
        return self.client

    def _request_client(self, guest: bool = False) -> httpx.AsyncClient:
        if guest:
            return httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=15.0),
                headers={
                    "User-Agent": self.cfg.quark_ua,
                    "Referer": "https://pan.quark.cn/",
                    "Origin": "https://pan.quark.cn",
                },
                follow_redirects=True,
            )
        return self._ensure_client()

    async def close(self):
        if self.client:
            await self.client.aclose()
            self.client = None

    def persist_cookies(self):
        if not self.client:
            return
        cookie_str = self._merged_cookie_string(self.client)
        if cookie_str:
            self.cfg.quark_cookie = cookie_str
            self.cfg.save()

    @staticmethod
    def _check(data: dict, context: str) -> dict:
        if data.get("code") != 0:
            msg = data.get("message") or "unknown error"
            code = data.get("code")
            if "提取码" in msg:
                raise ProviderError(msg, code="passcode")
            raise ProviderError(f"{context}失败: [{code}] {msg}", code="api")
        return data.get("data") or {}

    async def _get(self, base: str, path: str, params: dict, guest: bool = False) -> dict:
        try:
            if guest:
                async with self._request_client(guest=True) as client:
                    resp = await client.get(base + path, params=params)
            else:
                resp = await self._ensure_client().get(base + path, params=params)
        except httpx.HTTPError as exc:
            raise ProviderError(f"夸克网络连接失败: {exc}", code="network") from exc
        return await self._parse(resp, path)

    async def _post(self, base: str, path: str, payload: dict, guest: bool = False, params: Optional[dict] = None) -> dict:
        try:
            if guest:
                async with self._request_client(guest=True) as client:
                    resp = await client.post(
                        base + path,
                        json=payload,
                        params=params,
                        headers={"Content-Type": "application/json"},
                    )
            else:
                resp = await self._ensure_client().post(
                    base + path,
                    json=payload,
                    params=params,
                    headers={"Content-Type": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise ProviderError(f"夸克网络连接失败: {exc}", code="network") from exc
        return await self._parse(resp, path)

    @staticmethod
    async def _parse(resp: httpx.Response, context: str) -> dict:
        if resp.status_code >= 400:
            msg = ""
            try:
                body = resp.json()
                msg = body.get("message") or ""
            except Exception:
                pass
            hint = {401: "未登录或 Cookie 已失效，请到设置页更新夸克 Cookie",
                    429: "请求过于频繁"}.get(resp.status_code, f"HTTP {resp.status_code}")
            detail = f"{hint} {msg}".strip()
            raise ProviderError(f"{context}: {detail}", code="auth" if resp.status_code == 401 else "http")
        data = resp.json()
        return QuarkProvider._check(data, context)

    async def check(self) -> dict:
        data = await self._get(self.PC, "/1/clouddrive/member", {"pr": "ucpro", "fr": "pc"})
        total = int(data.get("total_capacity") or 0)
        used = int(data.get("use_capacity") or 0)
        return {
            "ok": True,
            "nickname": data.get("nickname") or "",
            "member_type": data.get("member_type") or "NORMAL",
            "total_capacity": total,
            "use_capacity": used,
            "free_capacity": max(total - used, 0),
            "has_cookie": bool(self.cfg.quark_cookie),
        }

    async def parse_share(self, url: str, passcode: str = "", guest: bool = False) -> QuarkPlan:
        m = QUARK_RE.search(url)
        if not m:
            raise ProviderError("无法识别的夸克分享链接", code="bad_link")
        pwd_id = m.group(1)
        if not passcode:
            passcode = extract_pwd(url)

        plan = QuarkPlan()
        plan.guest = guest
        plan.pwd_id = pwd_id
        token_data = await self._post(
            self.H5,
            "/1/clouddrive/share/sharepage/token",
            {"pwd_id": pwd_id, "passcode": passcode},
            guest=guest,
        )
        plan.stoken = token_data["stoken"]
        plan.title = token_data.get("title") or pwd_id

        async def build(pdir_fid: str) -> List[ShareNode]:
            items = await self._list_share_page(pwd_id, plan.stoken, pdir_fid, guest=guest)
            nodes: List[ShareNode] = []
            for item in items:
                node = ShareNode(
                    fid=item["fid"],
                    name=item.get("file_name") or item.get("share_name") or "",
                    size=int(item.get("size") or 0),
                    is_dir=bool(item.get("dir")),
                    share_fid_token=item.get("share_fid_token") or "",
                )
                if node.is_dir:
                    node.children = await build(node.fid)
                nodes.append(node)
            return nodes

        plan.roots = await build("0")
        stack = [(node, node.name) for node in plan.roots]
        entries: List[QuarkEntry] = []

        def add_recursive(node: ShareNode, rel_prefix: str):
            if node.is_dir:
                for child in node.children:
                    add_recursive(child, f"{rel_prefix}/{node.name}".lstrip("/"))
            else:
                entries.append(QuarkEntry(node, (f"{rel_prefix}/{node.name}".lstrip("/") if rel_prefix else node.name)))

        for root in plan.roots:
            add_recursive(root, "")
        plan.entries = entries
        return plan

    async def build_plan(self, url: str, passcode: str, selected_rel_paths: List[str], guest: bool = False) -> QuarkPlan:
        plan = await self.parse_share(url, passcode, guest=guest)
        index = {e.rel_path: e for e in plan.entries}
        chosen: List[QuarkEntry] = []
        for key in selected_rel_paths:
            entry = index.get(key)
            if entry:
                chosen.append(entry)
        if not chosen:
            raise ProviderError("未选中任何文件", code="empty")
        plan.entries = chosen

        mode = self.cfg.quark_prefer_path
        if mode not in ("transfer", "auto"):
            mode = "auto"
        plan.mode = "transfer"
        return plan

    async def _list_share_page(self, pwd_id: str, stoken: str, pdir_fid: str, guest: bool = False) -> List[dict]:
        items: List[dict] = []
        page = 1
        while True:
            data = await self._get(
                self.H5,
                "/1/clouddrive/share/sharepage/detail",
                {
                    "pr": "ucpro",
                    "fr": "h5",
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "pdir_fid": pdir_fid,
                    "_page": page,
                    "_size": 200,
                    "_fetch_banner": 0,
                    "_fetch_share": 0,
                    "_fetch_total": 1,
                    "_sort": "file_type:asc,file_name:asc",
                },
                guest=guest,
            )
            batch = data.get("list") or []
            items.extend(batch)
            total = int((data.get("metadata") or {}).get("_total") or len(items))
            if len(items) >= total or not batch:
                break
            page += 1
        return items

    async def _ensure_tmp_dir(self) -> str:
        if self._tmp_fid_cache:
            return self._tmp_fid_cache
        data = await self._get(
            self.PC,
            "/1/clouddrive/file/sort",
            {
                "pr": "ucpro",
                "fr": "pc",
                "pdir_fid": "0",
                "_page": 1,
                "_size": 200,
                "_fetch_total": 1,
                "_sort": "file_type:asc,file_name:asc",
            },
        )
        for item in data.get("list") or []:
            if item.get("file_name") == ".pan-dl-tmp" and item.get("dir"):
                self._tmp_fid_cache = item["fid"]
                return self._tmp_fid_cache
        created = await self._post(
            self.PC,
            "/1/clouddrive/file",
            {"pdir_fid": "0", "file_name": ".pan-dl-tmp", "dir_path": "", "dir_init_lock": False},
            params={"pr": "ucpro", "fr": "pc"},
        )
        self._tmp_fid_cache = created["fid"]
        return self._tmp_fid_cache

    async def prepare_transfer(self, plan: QuarkPlan) -> None:
        info = await self.check()
        free = int(info.get("free_capacity") or 0)
        total = int(info.get("total_capacity") or 0)
        used = int(info.get("use_capacity") or 0)
        budget = int(free * 0.99)
        biggest = max(e.node.size for e in plan.entries)
        if budget <= 0 or biggest > budget:
            raise ProviderError(
                f"最大单个文件 {biggest / 1e9:.2f}GB，账号可用空间仅 {free / 1e9:.2f}GB"
                f"（总容量 {total / 1e9:.1f}GB / 已用 {used / 1e9:.1f}GB）。"
                "接力转存模式要求：单个文件大小 ≤ 可用空间（多个文件可超总量自动接力）；"
                "请清理网盘空间、换更大容量账号或开会员后重试",
                code="no_space",
            )

        bins = pack_batches(plan.entries, budget)
        groups: List[List[QuarkEntry]] = []
        for bin_entries in bins:
            seen: set = set()
            current: List[QuarkEntry] = []
            for e in bin_entries:
                if e.node.name in seen:
                    if current:
                        groups.append(current)
                    current = []
                    seen = set()
                current.append(e)
                seen.add(e.node.name)
            if current:
                groups.append(current)

        plan.batch_count = len(groups)
        for i, group in enumerate(groups):
            await self._save_and_link(plan, group)
            await self._delete_fids([e.new_fid for e in group])

    async def _save_and_link(self, plan: QuarkPlan, entries: List[QuarkEntry]) -> None:
        parent_fid = await self._ensure_tmp_dir()
        sub_name = f"b-{uuid.uuid4().hex[:8]}"
        created = await self._post(
            self.PC,
            "/1/clouddrive/file",
            {
                "pdir_fid": parent_fid,
                "file_name": sub_name,
                "dir_path": "",
                "dir_init_lock": False,
            },
            params={"pr": "ucpro", "fr": "pc"},
        )
        sub_fid = created["fid"]
        data = await self._post(
            self.H5,
            "/1/clouddrive/share/sharepage/save",
            {
                "to_pdir_fid": sub_fid,
                "fid_list": [e.node.fid for e in entries],
                "fid_token_list": [e.node.share_fid_token for e in entries],
                "pwd_id": plan.pwd_id,
                "stoken": plan.stoken,
            },
        )
        task_id = data.get("task_id")
        if task_id:
            await self._poll_task(task_id)
        await asyncio.sleep(1.5)
        name_map = await self._index_own_files(sub_fid)
        for entry in entries:
            fid = name_map.get(entry.node.name)
            if not fid:
                raise ProviderError(f"转存后未找到文件: {entry.node.name}", code="transfer")
            entry.new_fid = fid
            entry.transferred = True
            entry.cached_url = await self._own_download_url(fid)

    async def _delete_fids(self, fids: List[str]) -> None:
        if not fids:
            return
        try:
            await self._post(
                self.PC,
                "/1/clouddrive/file/delete",
                {"action_type": 2, "filelist": fids, "exclude_fids": []},
                params={"pr": "ucpro", "fr": "pc"},
            )
        except (ProviderError, httpx.HTTPError):
            pass

    async def _poll_task(self, task_id: str) -> dict:
        retry = 0
        while True:
            data = await self._get(
                self.H5,
                "/1/clouddrive/task",
                {"pr": "ucpro", "fr": "h5", "task_id": task_id, "retry_index": retry},
            )
            status = data.get("status")
            if status == 2:
                return data
            if status not in (0, 1):
                err = (data.get("save_as_save_as_response") or {}).get("error_msg") or "task failed"
                raise ProviderError(f"转存任务失败: {err}", code="task")
            retry += 1
            if retry > 120:
                raise ProviderError("转存任务超时", code="task")
            await asyncio.sleep(0.5)

    async def _index_own_files(self, pdir_fid: str) -> Dict[str, str]:
        result: Dict[str, str] = {}
        page = 1
        while True:
            data = await self._get(
                self.PC,
                "/1/clouddrive/file/sort",
                {
                    "pr": "ucpro",
                    "fr": "pc",
                    "pdir_fid": pdir_fid,
                    "_page": page,
                    "_size": 200,
                    "_fetch_total": 1,
                    "_sort": "file_type:asc,file_name:asc",
                },
            )
            batch = data.get("list") or []
            for item in batch:
                if not item.get("dir"):
                    result[item["file_name"]] = item["fid"]
            total = int((data.get("metadata") or {}).get("_total") or len(result))
            if len(result) >= total or not batch:
                break
            page += 1
        return result

    async def _own_download_url(self, fid: str) -> str:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Content-Type": "application/json",
            "Referer": "https://pan.quark.cn/",
        }
        params = {
            "pr": "ucpro",
            "fr": "pc",
            "__dt": str(random.randint(100, 9999)),
            "__t": str(int(time.time() * 1000)),
        }
        try:
            resp = await self._ensure_client().post(
                self.PC + "/1/clouddrive/file/download",
                json={"fids": [fid]},
                params=params,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"夸克网络连接失败: {exc}", code="network") from exc
        body = resp.json()
        if body.get("code") == 23018:
            headers["User-Agent"] = self.cfg.quark_ua
            try:
                resp = await self._ensure_client().post(
                    self.PC + "/1/clouddrive/file/download",
                    json={"fids": [fid]},
                    params=params,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                raise ProviderError(f"夸克网络连接失败: {exc}", code="network") from exc
            body = resp.json()
        data = self._check(body, "获取下载直链")
        items = (
            data
            if isinstance(data, list)
            else [data] if isinstance(data, dict) and data.get("download_url") else (data.get("data") or data.get("list") or [])
        )
        for item in items:
            if isinstance(item, dict) and item.get("download_url"):
                return item["download_url"]
        raise ProviderError("获取下载直链失败", code="dlink")

    async def _share_direct_url(self, plan: QuarkPlan, entry: QuarkEntry) -> str:
        params = {
            "pr": "ucpro",
            "fr": "pc",
            "uc_param_str": "",
            "__dt": str(random.randint(100, 9999)),
            "__t": str(int(time.time() * 1000)),
        }
        payload = {
            "fids": [entry.node.fid],
            "pwd_id": plan.pwd_id,
            "stoken": plan.stoken,
            "fids_token": [entry.node.share_fid_token],
        }
        try:
            if plan.guest:
                async with self._request_client(guest=True) as client:
                    resp = await client.post(
                        self.PC + "/1/clouddrive/file/share/download",
                        json=payload,
                        params=params,
                        headers={"Content-Type": "application/json"},
                    )
            else:
                resp = await self._ensure_client().post(
                    self.PC + "/1/clouddrive/file/share/download",
                    json=payload,
                    params=params,
                    headers={"Content-Type": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise ProviderError(f"夸克网络连接失败: {exc}", code="network") from exc
        body = resp.json()
        if body.get("code") == 23018:
            if plan.guest:
                raise ProviderError("免登录下载受夸克官方限制：该文件需要登录账号后才能获取直链", code="login_required")
            try:
                resp = await self._ensure_client().post(
                    self.PC + "/1/clouddrive/file/share/download",
                    json=payload,
                    params=params,
                    headers={"Content-Type": "application/json", "User-Agent": self.cfg.quark_ua},
                )
            except httpx.HTTPError as exc:
                raise ProviderError(f"夸克网络连接失败: {exc}", code="network") from exc
            body = resp.json()
        data = self._check(body, "分享直链获取")
        items = (
            data
            if isinstance(data, list)
            else [data] if isinstance(data, dict) and data.get("download_url") else (data.get("data") or data.get("list") or [])
        )
        for item in items:
            if isinstance(item, dict) and item.get("download_url"):
                return item["download_url"]
        raise ProviderError("分享直链返回为空", code="dlink")

    async def probe_mode(self, plan: QuarkPlan) -> str:
        if plan.guest:
            url = await self._share_direct_url(plan, plan.entries[0])
            plan.entries[0].cached_url = url
            return "direct"
        if not cfg_has_cookie(self.cfg):
            return "guest"
        try:
            url = await self._share_direct_url(plan, plan.entries[0])
            plan.entries[0].cached_url = url
            return "direct"
        except ProviderError as exc:
            if exc.code == "network":
                raise
            return "relay"
        except httpx.HTTPError:
            return "relay"

    @staticmethod
    def _merged_cookie_string(client: httpx.AsyncClient) -> str:
        merged: Dict[str, str] = {}
        for c in client.cookies.jar:
            if c.name and c.value is not None:
                merged[c.name] = c.value
        return "; ".join(f"{k}={v}" for k, v in merged.items())

    def _download_headers(self) -> Dict[str, str]:
        client = self._ensure_client()
        headers = {
            "User-Agent": self.cfg.quark_ua,
            "Referer": "https://pan.quark.cn/",
        }
        cookie_str = self._merged_cookie_string(client)
        if cookie_str:
            headers["Cookie"] = cookie_str
        return headers

    def _guest_download_headers(self) -> Dict[str, str]:
        return {
            "User-Agent": self.cfg.quark_ua,
            "Referer": "https://pan.quark.cn/",
        }

    async def url_for(
        self, plan: QuarkPlan, entry: QuarkEntry, refresh: bool = False
    ) -> Tuple[str, Dict[str, str]]:
        if plan.mode == "direct":
            if refresh or not entry.cached_url:
                entry.cached_url = await self._share_direct_url(plan, entry)
            url = entry.cached_url
        elif plan.mode == "guest":
            if refresh or not entry.cached_url:
                entry.cached_url = await self._share_direct_url(plan, entry)
            url = entry.cached_url
            return url, self._guest_download_headers()
        else:
            if refresh or not entry.cached_url:
                await self._save_and_link(plan, [entry])
                await self._delete_fids([entry.new_fid])
            url = entry.cached_url
        return url, self._guest_download_headers() if plan.guest else self._download_headers()

    async def finalize_plan(self, plan: QuarkPlan) -> None:
        plan.finalized = True

    async def list_own_files(self, pdir_fid: str = "0") -> Dict[str, object]:
        data = await self._get(
            self.PC,
            "/1/clouddrive/file/sort",
            {
                "pr": "ucpro",
                "fr": "pc",
                "pdir_fid": pdir_fid,
                "_page": 1,
                "_size": 500,
                "_fetch_total": 1,
                "_sort": "file_type:asc,file_size:desc",
            },
        )
        items = []
        for item in data.get("list") or []:
            items.append(
                {
                    "fid": item["fid"],
                    "name": item.get("file_name") or "",
                    "size": int(item.get("size") or 0),
                    "is_dir": bool(item.get("dir")),
                    "updated_at": item.get("updated_at") or 0,
                }
            )
        total = int((data.get("metadata") or {}).get("_total") or len(items))
        return {"items": items, "total": total}

    async def delete_files(self, fids: List[str]) -> None:
        await self._delete_fids(fids)

    async def qr_create(self) -> Dict[str, str]:
        request_id = str(uuid.uuid4())
        async with httpx.AsyncClient(
            timeout=15.0,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"},
        ) as client:
            resp = await client.get(
                "https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin",
                params={"client_id": "532", "v": "1.2", "request_id": request_id},
            )
        body = resp.json()
        if body.get("status") != 2000000:
            raise ProviderError(f"获取二维码失败: {body.get('message')}", code="qr")
        token = (body.get("data", {}).get("members", {}) or {}).get("token")
        if not token:
            raise ProviderError("获取二维码失败: 无 token", code="qr")
        qr_url = (
            "https://su.quark.cn/4_eMHBJ?token=" + token
            + "&client_id=532&ssb=weblogin&uc_param_str="
            + "&uc_biz_str=S%3Acustom%7COPT%3ASAREA%400%7COPT%3AIMMERSIVE%401%7COPT%3ABACK_BTN_STYLE%400"
        )
        img = qrcode.make(qr_url, image_factory=qrcode.image.svg.SvgPathImage, border=2)
        buf = io.BytesIO()
        img.save(buf)
        svg = buf.getvalue().decode("utf-8")
        return {"token": token, "svg": svg}

    async def qr_poll(self, token: str) -> Dict[str, object]:
        request_id = str(uuid.uuid4())
        async with httpx.AsyncClient(
            timeout=15.0,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"},
        ) as client:
            resp = await client.get(
                "https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken",
                params={
                    "client_id": "532",
                    "v": "1.2",
                    "token": token,
                    "request_id": request_id,
                },
            )
        body = resp.json()
        status = body.get("status")
        message = body.get("message") or ""
        members = (body.get("data", {}) or {}).get("members", {}) or {}

        if status == 2000000 and members.get("service_ticket"):
            ticket = members["service_ticket"]
            await self._exchange_ticket(ticket)
            info = {}
            try:
                info = await self.check()
            except (ProviderError, httpx.HTTPError):
                pass
            return {"state": "success", "member": info}
        if status == 50004001:
            return {"state": "waiting", "message": "等待扫码"}
        if status in (50004002, 50004003, 50004004):
            return {"state": "expired", "message": "二维码已失效，请刷新重试"}
        return {"state": "waiting", "message": message or "等待扫码"}

    async def _exchange_ticket(self, service_ticket: str):
        client = self._ensure_client()
        resp = await client.get(
            "https://pan.quark.cn/account/info",
            params={"st": service_ticket, "lw": "scan"},
        )
        if resp.status_code >= 400:
            raise ProviderError(f"登录票据换取 Cookie 失败: HTTP {resp.status_code}", code="qr")
        try:
            await client.get("https://pan.quark.cn/")
        except httpx.HTTPError:
            pass
        self.persist_cookies()
