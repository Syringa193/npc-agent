"""可重建 BM25 索引：中文按字符二元组、英文按词，索引始终是派生缓存。

`LorebookIndex` 按 role 建分片；每次检索前用记录指纹判断是否需要重建，
秘密记录不进入索引。召回结果仍由调用方按 audience 和当前视图过滤。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Iterable

from .records import MemoryRecord
from .store import MemoryStore

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+", re.IGNORECASE)
_CJK_RE = re.compile(r"^[\u3400-\u9fff]+$")


def tokenize(text: str) -> list[str]:
    """把中英文文本切成稳定 token；中文用二元组，单字保留。"""
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text.lower()):
        value = match.group(0)
        if not _CJK_RE.match(value):
            tokens.append(value)
        elif len(value) == 1:
            tokens.append(value)
        else:
            tokens.extend(value[index : index + 2] for index in range(len(value) - 1))
    return tokens


def record_fingerprint(records: Iterable[MemoryRecord]) -> str:
    """返回一组记录的稳定指纹；任何字段变化都会触发索引重建。"""
    raw = json.dumps(
        [
            record.to_dict()
            for record in sorted(records, key=lambda item: item.id)
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _searchable(record: MemoryRecord) -> str:
    """把记忆的可检索字段拼成索引文本。"""
    return " ".join(
        [
            record.text,
            record.kind,
            record.location,
            *record.entities,
            *record.tags,
        ]
    )


class BM25Index:
    """单角色 BM25 文档索引；upsert/remove 保持 df 与平均长度同步。"""

    def __init__(self, *, k1: float = 1.5, b: float = 0.75) -> None:
        """保存 BM25 参数与空倒排统计。"""
        self._k1 = max(0.0, float(k1))
        self._b = min(1.0, max(0.0, float(b)))
        self._records: dict[str, MemoryRecord] = {}
        self._tokens: dict[str, Counter[str]] = {}
        self._lengths: dict[str, int] = {}
        self._df: Counter[str] = Counter()
        self._total_length = 0

    def rebuild(self, records: Iterable[MemoryRecord]) -> None:
        """清空后按记录集重建索引。"""
        self._records.clear()
        self._tokens.clear()
        self._lengths.clear()
        self._df.clear()
        self._total_length = 0
        for record in records:
            self.upsert(record)

    def upsert(self, record: MemoryRecord) -> None:
        """新增或替换一条记录；同 id 先移除旧统计。"""
        self.remove(record.id)
        tokens = Counter(tokenize(_searchable(record)))
        self._records[record.id] = record
        self._tokens[record.id] = tokens
        self._lengths[record.id] = sum(tokens.values())
        self._total_length += self._lengths[record.id]
        for token in tokens:
            self._df[token] += 1

    def remove(self, record_id: str) -> None:
        """移除一条记录并回退 df 与总长度。"""
        tokens = self._tokens.pop(record_id, None)
        if tokens is None:
            return
        self._records.pop(record_id, None)
        length = self._lengths.pop(record_id, 0)
        self._total_length -= length
        for token in tokens:
            self._df[token] -= 1
            if self._df[token] <= 0:
                del self._df[token]

    def search(self, query: str, *, limit: int = 6) -> list[MemoryRecord]:
        """按 BM25 分数返回非零命中记录，分数相同按记录 id 稳定排序。"""
        if limit <= 0 or not self._records:
            return []
        terms = set(tokenize(query))
        if not terms:
            return []
        count = len(self._records)
        average = self._total_length / count if count else 0.0
        scored: list[tuple[float, str]] = []
        for record_id, tokens in self._tokens.items():
            length = self._lengths[record_id]
            score = 0.0
            for term in terms:
                frequency = tokens.get(term, 0)
                if not frequency:
                    continue
                document_frequency = self._df.get(term, 0)
                inverse = math.log(
                    1.0 + (count - document_frequency + 0.5)
                    / (document_frequency + 0.5)
                )
                denominator = frequency + self._k1 * (
                    1.0 - self._b + self._b * length / average
                )
                score += inverse * frequency * (self._k1 + 1.0) / denominator
            if score > 0:
                scored.append((score, record_id))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [self._records[record_id] for _, record_id in scored[:limit]]


class LorebookIndex:
    """按 role 分片的 BM25 派生索引；指纹不变时复用旧索引。"""

    def __init__(self, store: MemoryStore) -> None:
        """绑定记忆存储并初始化分片与指纹。"""
        self._store = store
        self._indexes: dict[str, BM25Index] = {}
        self._fingerprints: dict[str, str] = {}

    def search(
        self, role_id: str, query: str, *, limit: int = 6
    ) -> list[MemoryRecord]:
        """同步该角色的非秘密记录后检索。"""
        self.sync(role_id)
        index = self._indexes.get(role_id)
        return index.search(query, limit=limit) if index is not None else []

    def sync(self, role_id: str) -> None:
        """只在记录内容变化时重建该角色的索引。"""
        records = [
            record for record in self._store.for_role(role_id) if not record.secret
        ]
        fingerprint = record_fingerprint(records)
        if self._fingerprints.get(role_id) == fingerprint:
            return
        index = BM25Index()
        index.rebuild(records)
        self._indexes[role_id] = index
        self._fingerprints[role_id] = fingerprint

    def remove_role(self, role_id: str) -> None:
        """移除一个角色的派生索引。"""
        self._indexes.pop(role_id, None)
        self._fingerprints.pop(role_id, None)

    def clear(self) -> None:
        """清空全部角色分片与指纹。"""
        self._indexes.clear()
        self._fingerprints.clear()


__all__ = [
    "BM25Index",
    "LorebookIndex",
    "record_fingerprint",
    "tokenize",
]
