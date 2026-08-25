import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class ShareNode:
    fid: str
    name: str
    size: int
    is_dir: bool
    share_fid_token: str = ""
    children: List["ShareNode"] = field(default_factory=list)

    def walk_files(self):
        for child in self.children:
            if child.is_dir:
                yield from child.walk_files()
            else:
                yield child

    def to_dict(self) -> dict:
        return {
            "fid": self.fid,
            "name": self.name,
            "size": self.size,
            "is_dir": self.is_dir,
            "share_fid_token": self.share_fid_token,
            "children": [c.to_dict() for c in self.children],
        }


class ProviderError(Exception):
    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


QUARK_RE = re.compile(r"https?://(?:pan|drive)\.quark\.cn/s/([0-9a-zA-Z]+)")


def detect_provider(url: str) -> Optional[str]:
    if QUARK_RE.search(url):
        return "quark"
    return None


def extract_pwd(url: str) -> str:
    m = re.search(r"[?&]pwd=([0-9a-zA-Z]+)", url)
    return m.group(1) if m else ""
