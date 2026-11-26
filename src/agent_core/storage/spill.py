"""带目录和实体键索引的进程内存档，所有读取均按请求归属隔离。"""

from __future__ import annotations

import re
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from typing import Any

from agent_core.ports.spill import SpillMetadata, SpillScope

_EMPTY_SCOPE = SpillScope()


@dataclass(frozen=True)
class _Archive:
    """正文与目录元数据共用存储生命周期。"""

    scope: SpillScope
    content: str
    source: str
    query: str
    call_id: str
    created_at: str
    entity_keys: tuple[str, ...]
    metadata: SpillMetadata


class InMemorySpillStore:
    """有界 LRU，淘汰时同步清理索引；业务键提取器由宿主注入。"""

    def __init__(
        self,
        *,
        max_entries: int = 256,
        max_chars_per_entry: int = 512 * 1024,
        entity_key_extractor: Callable[[str], list[str]] | None = None,
        metadata_extractor: Callable[[str, str, str], SpillMetadata] | None = None,
    ) -> None:
        if max_entries <= 0 or max_chars_per_entry <= 0:
            raise ValueError("存档数量和单条字符上限必须为正整数")
        self._store: OrderedDict[str, _Archive] = OrderedDict()
        self._index: dict[tuple[SpillScope, str], set[str]] = {}
        self._lock = Lock()
        self._max_entries = max_entries
        self._max_chars = max_chars_per_entry
        self._extractor = entity_key_extractor
        self._metadata_extractor = metadata_extractor
        self._scope: ContextVar[SpillScope] = ContextVar("spill_scope", default=_EMPTY_SCOPE)

    @contextmanager
    def bind(self, scope: SpillScope) -> Iterator[None]:
        """请求入口绑定归属，异常或取消后同样恢复。"""
        token = self._scope.set(scope)
        try:
            yield
        finally:
            self._scope.reset(token)

    def put(self, content: str, *, source: str = "", query: str = "", call_id: str = "") -> str | None:
        """保存原文和来源；索引失败时仍可使用目录和文本搜索。"""
        if not content or len(content) > self._max_chars:
            return None
        keys: tuple[str, ...] = ()
        if self._extractor is not None:
            try:
                keys = tuple(dict.fromkeys(key for key in self._extractor(content) if 0 < len(key) <= 256))[
                    :1024
                ]
            except (ValueError, TypeError, RecursionError):
                keys = ()
        metadata = SpillMetadata()
        if self._metadata_extractor is not None:
            try:
                projected = self._metadata_extractor(content, source[:128], query[:512])
                metadata = SpillMetadata(
                    self._labels(projected.entity_types, 8),
                    self._labels(projected.topics, 16),
                    self._labels(projected.aliases, 32),
                    projected.summary[:240],
                )
            except Exception:
                # 发现线索生成失败不能丢失原文或阻断工具执行。
                metadata = SpillMetadata()
        scope = self._scope.get()
        archive = _Archive(
            scope,
            content,
            source[:128],
            query[:512],
            call_id[:128],
            datetime.now(UTC).isoformat(),
            keys,
            metadata,
        )
        return self._save_archive(archive)

    def _save_archive(self, archive: _Archive) -> str | None:
        """保存已规整的存档，持久实现覆盖此提交点。"""
        with self._lock:
            spill_id = f"spill-{uuid.uuid4().hex}"
            while spill_id in self._store:
                spill_id = f"spill-{uuid.uuid4().hex}"
            while len(self._store) >= self._max_entries:
                removed_id, removed = self._store.popitem(last=False)
                self._remove_index(removed_id, removed)
            self._store[spill_id] = archive
            for key in archive.entity_keys:
                self._index.setdefault((archive.scope, key), set()).add(spill_id)
        return spill_id

    @staticmethod
    def _labels(values: tuple[str, ...], limit: int) -> tuple[str, ...]:
        """标签有界去重，保留宿主提供的展示形式。"""
        labels: dict[str, str] = {}
        for value in values:
            text = value.strip()[:80]
            if text:
                labels.setdefault(text.casefold(), text)
            if len(labels) >= limit:
                break
        return tuple(labels.values())

    def _remove_index(self, spill_id: str, archive: _Archive) -> None:
        """调用方持锁时删除倒排项。"""
        for key in archive.entity_keys:
            indexed = self._index.get((archive.scope, key))
            if indexed is not None:
                indexed.discard(spill_id)
                if not indexed:
                    del self._index[(archive.scope, key)]

    def get(self, spill_id: str) -> str | None:
        """精确匹配 ID；越权与不存在均返回空值。"""
        with self._lock:
            archive = self._store.get(spill_id)
            if archive is None or archive.scope != self._scope.get():
                return None
            self._store.move_to_end(spill_id)
            return archive.content

    @staticmethod
    def _metadata(spill_id: str, archive: _Archive) -> dict[str, Any]:
        """只返回轻量目录，实体键展示少量预览。"""
        return {
            "spill_id": spill_id,
            "source": archive.source,
            "query": archive.query,
            "call_id": archive.call_id,
            "created_at": archive.created_at,
            "total_chars": len(archive.content),
            "preview": archive.content[:160],
            "entity_keys": list(archive.entity_keys[:8]),
            "entity_key_count": len(archive.entity_keys),
            "entity_types": list(archive.metadata.entity_types),
            "topics": list(archive.metadata.topics),
            "aliases": list(archive.metadata.aliases[:8]),
            "alias_count": len(archive.metadata.aliases),
            "summary": archive.metadata.summary,
        }

    def _visible(self) -> list[tuple[str, _Archive]]:
        """调用方持锁；目录按创建时间排序，不随 LRU 读取变动。"""
        scope = self._scope.get()
        return sorted(
            ((key, item) for key, item in self._store.items() if item.scope == scope),
            key=lambda pair: pair[1].created_at,
            reverse=True,
        )

    def list_archives(self, *, offset: int = 0, limit: int = 5) -> dict[str, Any]:
        """分页列出当前归属的存档。"""
        offset, limit = max(0, offset), max(1, min(limit, 20))
        with self._lock:
            visible = self._visible()
            items = [self._metadata(key, item) for key, item in visible[offset : offset + limit]]
        end = offset + len(items)
        return {
            "archives": items,
            "total": len(visible),
            "offset": offset,
            "next_offset": end if end < len(visible) else None,
        }

    def search_archives(
        self,
        *,
        query: str = "",
        entity_key: str = "",
        offset: int = 0,
        limit: int = 5,
        entity_type: str = "",
        topic: str = "",
        alias: str = "",
        source: str = "",
    ) -> dict[str, Any]:
        """正文和发现线索搜索；各筛选条件取交集，多快照分别返回。"""
        filters = {
            "entity_types": entity_type.strip()[:80].casefold(),
            "topics": topic.strip()[:80].casefold(),
            "aliases": alias.strip()[:80].casefold(),
            "source": source.strip()[:128].casefold(),
        }
        if not query.strip() and not entity_key and not any(filters.values()):
            return {
                "matches": [],
                "total": 0,
                "offset": 0,
                "next_offset": None,
                "error": "请提供搜索文本、精确实体键或分类筛选条件。",
            }
        query = query.strip()[:256]
        offset, limit = max(0, offset), max(1, min(limit, 20))
        with self._lock:
            visible = [
                (key, item)
                for key, item in self._candidates(entity_key)
                if self._matches_filters(item, filters)
                and (not query or self._query_fields(item, query))
            ]
            items = []
            for key, item in visible[offset : offset + limit]:
                fields = self._query_fields(item, query) if query else []
                if query and "content" in fields:
                    position = item.content.lower().find(query.lower())
                elif entity_key:
                    match = re.search(
                        r"(?<![A-Za-z0-9_-])" + re.escape(entity_key) + r"(?![A-Za-z0-9_-])",
                        item.content,
                    )
                    position = match.start() if match is not None else 0
                else:
                    position = 0
                start = max(0, position - 160)
                metadata = self._metadata(key, item)
                metadata.update({"snippet": item.content[start : start + 512], "snippet_offset": start})
                metadata["match_fields"] = list(
                    dict.fromkeys(
                        [
                            *fields,
                            *(name for name, value in filters.items() if value),
                            *(["entity_key"] if entity_key else []),
                        ]
                    )
                )
                items.append(metadata)
        end = offset + len(items)
        return {
            "matches": items,
            "total": len(visible),
            "offset": offset,
            "next_offset": end if end < len(visible) else None,
        }

    def _candidates(self, entity_key: str) -> list[tuple[str, _Archive]]:
        """调用方持锁，按精确实体键限制可见候选。"""
        indexed = self._index.get((self._scope.get(), entity_key), set()) if entity_key else None
        return [(key, item) for key, item in self._visible() if indexed is None or key in indexed]

    @staticmethod
    def _matches_filters(archive: _Archive, filters: dict[str, str]) -> bool:
        """分类和别名按完整标签匹配，来源按完整工具名匹配。"""
        for field, expected in filters.items():
            if not expected:
                continue
            values = (archive.source,) if field == "source" else getattr(archive.metadata, field)
            if not any(expected == value.casefold() for value in values):
                return False
        return True

    @staticmethod
    def _query_fields(archive: _Archive, query: str) -> list[str]:
        """返回实际命中的字段，元数据命中不伪装成正文命中。"""
        needle = query.casefold()
        fields = {
            "content": archive.content,
            "source": archive.source,
            "query": archive.query,
            "summary": archive.metadata.summary,
            "entity_types": "\n".join(archive.metadata.entity_types),
            "topics": "\n".join(archive.metadata.topics),
            "aliases": "\n".join(archive.metadata.aliases),
        }
        return [name for name, value in fields.items() if needle in value.casefold()]

    def clear(self) -> None:
        """宿主生命周期管理：同时清空所有归属的存档与索引。"""
        with self._lock:
            self._store.clear()
            self._index.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)
