"""通用 JSON 文件存取：原子替换与读取。

本模块只提供文件基础设施，不知道记录或角色语义；测试侧记忆存档等外部
消费者复用同目录临时文件和 os.replace，避免重复实现写盘逻辑。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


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
        _fsync_parent(path.parent)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _fsync_parent(directory: Path) -> None:
    """POSIX 上 fsync 父目录，确保 rename 本身掉电不丢；Windows 跳过。"""
    if os.name != "posix":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
