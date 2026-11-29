"""通用 JSON 文件存取：安全键、原子替换与读取。

本模块只提供文件基础设施，不知道记录语义。角色历史与记忆复用路径校验、
同目录临时文件和 os.replace，避免各自实现一套写盘逻辑。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from conversation.role.types import RoleError

_SAFE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
    "CONIN$",
    "CONOUT$",
}


class StoreKeyError(RoleError, ValueError):
    """存档键不能安全地用作文件名。"""


def safe_key(key: str) -> str:
    """返回可安全用作单级文件名的键；拒绝路径分隔符与特殊目录名。"""
    if (
        not key
        or key in {".", ".."}
        or key.rstrip(" .") != key
        or not _SAFE_KEY.fullmatch(key)
        or key.split(".", 1)[0].upper() in _WINDOWS_RESERVED
    ):
        raise StoreKeyError(f"非法的存档键: {key!r}")
    return key


def read_json(path: str | Path, default: Any = None) -> Any:
    """读取 JSON；文件不存在时返回 default。"""
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_write_json(path: str | Path, payload: Any) -> None:
    """写入同目录临时文件后原子替换，避免写一半损坏旧存档。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.stem}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()
