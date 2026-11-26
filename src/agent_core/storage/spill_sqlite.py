"""事务提交的持久存档；容量满时拒绝新增，已有引用不被自动淘汰。"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Any

from agent_core.ports.spill import SpillMetadata, SpillScope
from agent_core.storage.spill import InMemorySpillStore, _Archive

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS spill_archives (
    spill_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    total_chars INTEGER NOT NULL,
    preview TEXT NOT NULL,
    source TEXT NOT NULL,
    query TEXT NOT NULL,
    call_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    entity_keys TEXT NOT NULL,
    metadata TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS spill_scope_created
    ON spill_archives(tenant_id, user_id, thread_id, created_at DESC, spill_id);
CREATE INDEX IF NOT EXISTS spill_call_lookup
    ON spill_archives(tenant_id, user_id, thread_id, call_id, content_hash);
CREATE TABLE IF NOT EXISTS spill_entity_keys (
    spill_id TEXT NOT NULL REFERENCES spill_archives(spill_id) ON DELETE CASCADE,
    entity_key TEXT NOT NULL,
    PRIMARY KEY (spill_id, entity_key)
);
CREATE INDEX IF NOT EXISTS spill_entity_lookup ON spill_entity_keys(entity_key, spill_id);
"""


class SqliteSpillStore(InMemorySpillStore):
    """复用规整与检索语义，每次操作独立连接，支持多实例读取同一数据库。"""

    def __init__(
        self,
        path: str | Path,
        *,
        max_entries: int = 256,
        max_chars_per_entry: int = 512 * 1024,
        entity_key_extractor: Callable[[str], list[str]] | None = None,
        metadata_extractor: Callable[[str, str, str], SpillMetadata] | None = None,
    ) -> None:
        if str(path) == ":memory:":
            raise ValueError("持久存档必须使用真实数据库文件")
        super().__init__(
            max_entries=max_entries,
            max_chars_per_entry=max_chars_per_entry,
            entity_key_extractor=entity_key_extractor,
            metadata_extractor=metadata_extractor,
        )
        self._path = Path(path).expanduser().resolve()

    @contextmanager
    def _connection(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        """按需创建数据库；读取使用只读连接，异常转换为统一存储错误。"""
        try:
            if create:
                self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    descriptor = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(descriptor)
            uri = self._path.as_uri() + ("?mode=rw" if create else "?mode=ro")
            with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys = ON")
                if create:
                    connection.execute("PRAGMA synchronous = FULL")
                    connection.executescript(_SCHEMA)
                with connection:
                    yield connection
        except (sqlite3.Error, OSError) as exc:
            raise OSError("存档数据库暂不可用") from exc

    def _save_archive(self, archive: _Archive) -> str | None:
        """正文与全部索引在同一事务内提交，提交失败不发布引用。"""
        spill_id = f"spill-{uuid.uuid4().hex}"
        try:
            content_hash = sha256(archive.content.encode("utf-8")).hexdigest()
            with self._connection(create=True) as connection:
                # 锁定计数与插入，避免多个进程同时越过容量上限。
                connection.execute("BEGIN IMMEDIATE")
                if archive.call_id:
                    existing = connection.execute(
                        "SELECT spill_id FROM spill_archives WHERE tenant_id = ? AND user_id = ? "
                        "AND thread_id = ? AND call_id = ? AND content_hash = ? "
                        "AND source = ? AND query = ? AND content = ?",
                        (*self._scope_values(), archive.call_id, content_hash,
                         archive.source, archive.query, archive.content),
                    ).fetchone()
                    if existing is not None:
                        return str(existing[0])
                count = connection.execute("SELECT count(*) FROM spill_archives").fetchone()[0]
                if count >= self._max_entries:
                    logger.warning("存档容量已满，保留已有引用并拒绝新增存档")
                    return None
                connection.execute(
                    "INSERT INTO spill_archives VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        spill_id,
                        archive.scope.tenant_id,
                        archive.scope.user_id,
                        archive.scope.thread_id,
                        archive.content,
                        content_hash,
                        len(archive.content),
                        archive.content[:160],
                        archive.source,
                        archive.query,
                        archive.call_id,
                        archive.created_at,
                        json.dumps(archive.entity_keys, ensure_ascii=False),
                        json.dumps(asdict(archive.metadata), ensure_ascii=False),
                    ),
                )
                connection.executemany(
                    "INSERT INTO spill_entity_keys VALUES (?, ?)",
                    [(spill_id, key) for key in archive.entity_keys],
                )
        except (OSError, ValueError):
            logger.warning("存档保存失败，未发布引用，调用方应保留完整原文")
            return None
        return spill_id

    def _scope_values(self) -> tuple[str, str, str]:
        """所有查询固定使用宿主绑定的三个归属字段。"""
        scope = self._scope.get()
        return scope.tenant_id, scope.user_id, scope.thread_id

    @staticmethod
    def _archive(row: sqlite3.Row) -> _Archive:
        """还原已保存的元数据，不依赖重启后重新运行业务投影器。"""
        metadata = json.loads(row["metadata"])
        return _Archive(
            SpillScope(row["tenant_id"], row["user_id"], row["thread_id"]),
            row["content"],
            row["source"],
            row["query"],
            row["call_id"],
            row["created_at"],
            tuple(json.loads(row["entity_keys"])),
            SpillMetadata(
                tuple(metadata["entity_types"]),
                tuple(metadata["topics"]),
                tuple(metadata["aliases"]),
                metadata["summary"],
            ),
        )

    def get(self, spill_id: str) -> str | None:
        """按完整 ID 和完整归属读取，猜到其他归属的 ID 也不放行。"""
        if not self._path.exists():
            return None
        with self._connection() as connection:
            row = connection.execute(
                "SELECT content FROM spill_archives WHERE spill_id = ? "
                "AND tenant_id = ? AND user_id = ? AND thread_id = ?",
                (spill_id, *self._scope_values()),
            ).fetchone()
        return str(row[0]) if row is not None else None

    def list_archives(self, *, offset: int = 0, limit: int = 5) -> dict[str, Any]:
        """目录只加载当前页的预览与元数据，避免每次模型调用搬运全部正文。"""
        offset, limit = max(0, offset), max(1, min(limit, 20))
        total = 0
        items: list[dict[str, Any]] = []
        if self._path.exists():
            with self._connection() as connection:
                connection.execute("BEGIN")
                scope = self._scope_values()
                total = connection.execute(
                    "SELECT count(*) FROM spill_archives "
                    "WHERE tenant_id = ? AND user_id = ? AND thread_id = ?", scope,
                ).fetchone()[0]
                rows = connection.execute(
                    "SELECT spill_id, tenant_id, user_id, thread_id, preview AS content, "
                    "total_chars, source, query, call_id, created_at, entity_keys, metadata "
                    "FROM spill_archives WHERE tenant_id = ? AND user_id = ? AND thread_id = ? "
                    "ORDER BY created_at DESC, spill_id DESC LIMIT ? OFFSET ?", (*scope, limit, offset),
                ).fetchall()
                for row in rows:
                    item = self._metadata(row["spill_id"], self._archive(row))
                    item["total_chars"] = row["total_chars"]
                    items.append(item)
        end = offset + len(items)
        return {
            "archives": items, "total": total, "offset": offset,
            "next_offset": end if end < total else None,
        }

    def _candidates(self, entity_key: str) -> list[tuple[str, _Archive]]:
        """读取当前归属的候选快照，实体精确过滤使用持久索引。"""
        if not self._path.exists():
            return []
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT a.* FROM spill_archives a "
                "WHERE a.tenant_id = ? AND a.user_id = ? AND a.thread_id = ? "
                + ("AND EXISTS (SELECT 1 FROM spill_entity_keys k "
                   "WHERE k.spill_id = a.spill_id AND k.entity_key = ?) " if entity_key else "")
                + "ORDER BY a.created_at DESC, a.spill_id DESC",
                (*self._scope_values(), entity_key) if entity_key else self._scope_values(),
            ).fetchall()
        return [(row["spill_id"], self._archive(row)) for row in rows]

    def clear(self) -> None:
        """仅供宿主显式清空全部归属的存档，级联清理实体索引。"""
        if self._path.exists():
            with self._connection(create=True) as connection:
                connection.execute("DELETE FROM spill_archives")

    def __len__(self) -> int:
        if not self._path.exists():
            return 0
        with self._connection() as connection:
            return int(connection.execute("SELECT count(*) FROM spill_archives").fetchone()[0])
