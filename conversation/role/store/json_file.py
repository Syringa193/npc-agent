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


def atomic_write_json(
    path: str | Path, payload: Any, *, compact: bool = False
) -> None:
    """写入同目录临时文件后原子替换，避免写一半损坏旧存档。

    compact 用于派生缓存与检查点等机器读取的大文件，避免缩进带来的额外
    编码与体积；供人编辑的项目/配置保持默认缩进。
    """

    def write(handle) -> None:
        """按 compact 选项写出 JSON。"""
        json.dump(
            payload,
            handle,
            ensure_ascii=False,
            indent=None if compact else 2,
            separators=(",", ":") if compact else None,
            allow_nan=False,
        )

    _atomic_replace(path, write)


def atomic_write_text(path: str | Path, text: str) -> None:
    """原子替换写入已编码文本；供追加式检查点日志重建基文件。"""
    _atomic_replace(path, lambda handle: handle.write(text), newline="\n")


def compact_json(
    payload: Any, *, sort_keys: bool = False, default: Any = None
) -> str:
    """返回紧凑且拒绝非有限数字的 JSON 文本。"""
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        sort_keys=sort_keys,
        default=default,
    )


def reject_constant(value: str) -> None:
    """拒绝 JSON 非有限数字字面量（NaN/Infinity）。"""
    raise ValueError(f"JSON 包含非有限数字: {value}")


def _atomic_replace(
    path: str | Path, write, *, newline: str | None = None
) -> None:
    """写入同目录临时文件后 fsync 并原子替换。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.stem}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(
            fd, "w", encoding="utf-8", newline=newline
        ) as handle:
            write(handle)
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
