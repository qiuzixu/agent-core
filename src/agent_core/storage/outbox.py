"""事件 Outbox 与工具操作去重的默认存储实现。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from agent_core.errors import ToolOperationUncertainError
from agent_core.protocol.runtime import RunEvent, ToolResult
from agent_core.storage._sqlite_utils import _run_in_thread
from agent_core.storage._sqlite_utils import ensure_wal as _ensure_wal


def _clone_event(event: RunEvent) -> RunEvent:
    """复制事件，避免调用方继续修改待投递对象。"""
    return RunEvent.from_dict(event.to_dict())


def _clone_result(result: ToolResult) -> ToolResult:
    """复制工具结果，避免缓存对象被调用方修改。"""
    return ToolResult.from_dict(result.to_dict())


class MemoryEventOutbox:
    """进程内事件 Outbox，适合测试和单进程开发。"""

    def __init__(self) -> None:
        self._events: dict[str, tuple[RunEvent, bool]] = {}

    async def append(self, event: RunEvent) -> None:
        self._events.setdefault(event.event_id, (_clone_event(event), False))

    async def pending(self, run_id: str, *, limit: int = 100) -> list[RunEvent]:
        values = [
            event
            for event, published in self._events.values()
            if event.run_id == run_id and not published
        ]
        values.sort(key=lambda item: item.sequence)
        return [_clone_event(event) for event in values[: max(1, int(limit))]]

    async def mark_published(self, event_id: str) -> None:
        current = self._events.get(event_id)
        if current is not None:
            self._events[event_id] = (current[0], True)


class MemoryToolOperationStore:
    """进程内非幂等工具结果存储。"""

    def __init__(self) -> None:
        self._results: dict[str, tuple[str, str, ToolResult]] = {}
        self._inflight: dict[str, tuple[str, str, bool]] = {}
        self._lock = asyncio.Lock()

    async def claim(
        self,
        operation_id: str,
        *,
        tool_name: str,
        arguments_hash: str,
    ) -> tuple[bool, ToolResult | None]:
        async with self._lock:
            current = self._results.get(operation_id)
            if current is not None:
                if (current[0], current[1]) != (tool_name, arguments_hash):
                    raise ValueError(f"operation_id {operation_id!r} 已绑定其他工具参数")
                return False, _clone_result(current[2])
            inflight = self._inflight.get(operation_id)
            if inflight is not None:
                if inflight[:2] != (tool_name, arguments_hash):
                    raise ValueError(f"operation_id {operation_id!r} 已绑定其他工具参数")
                if inflight[2]:
                    raise ToolOperationUncertainError(operation_id)
                return False, None
            self._inflight[operation_id] = (tool_name, arguments_hash, False)
            return True, None

    async def get(
        self,
        operation_id: str,
        *,
        tool_name: str,
        arguments_hash: str,
    ) -> ToolResult | None:
        async with self._lock:
            current = self._results.get(operation_id)
            if current is None:
                return None
            stored_tool, stored_hash, result = current
            if (stored_tool, stored_hash) != (tool_name, arguments_hash):
                raise ValueError(f"operation_id {operation_id!r} 已绑定其他工具参数")
            return _clone_result(result)

    async def save(
        self,
        operation_id: str,
        result: ToolResult,
        *,
        tool_name: str,
        arguments_hash: str,
    ) -> None:
        async with self._lock:
            current = self._results.get(operation_id)
            if current is not None and (current[0], current[1]) != (tool_name, arguments_hash):
                raise ValueError(f"operation_id {operation_id!r} 已绑定其他工具参数")
            inflight = self._inflight.get(operation_id)
            if inflight != (tool_name, arguments_hash, False):
                raise ToolOperationUncertainError(operation_id)
            self._results.setdefault(
                operation_id,
                (tool_name, arguments_hash, _clone_result(result)),
            )
            self._inflight.pop(operation_id, None)

    async def mark_uncertain(
        self, operation_id: str, *, tool_name: str, arguments_hash: str
    ) -> None:
        """工具结果不明时冻结该操作号。"""
        async with self._lock:
            current = self._inflight.get(operation_id)
            if current is not None:
                if current[:2] != (tool_name, arguments_hash):
                    raise ValueError(f"operation_id {operation_id!r} 已绑定其他工具参数")
                self._inflight[operation_id] = (tool_name, arguments_hash, True)

    async def reconcile(self, operation_id: str, result: ToolResult) -> None:
        """核对外部结果后写入终态。"""
        if result.operation_id not in {None, operation_id}:
            raise ValueError("核对结果的 operation_id 不匹配")
        async with self._lock:
            current = self._inflight.get(operation_id)
            if current is None or not current[2] or current[0] != result.tool_name:
                raise ValueError("只能核对结果未知且工具名称匹配的操作")
            resolved = _clone_result(result)
            resolved.operation_id = operation_id
            self._results[operation_id] = (current[0], current[1], resolved)
            del self._inflight[operation_id]

    async def release(self, operation_id: str) -> None:
        async with self._lock:
            current = self._inflight.get(operation_id)
            if current is not None and not current[2]:
                del self._inflight[operation_id]


class SqliteEventOutbox:
    """SQLite 事件 Outbox，进程重启后仍可继续投递未确认事件。"""

    DDL = """
    CREATE TABLE IF NOT EXISTS agent_event_outbox (
        event_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        event_json TEXT NOT NULL,
        published INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_agent_event_outbox_pending
        ON agent_event_outbox(run_id, published, sequence);
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(Path(db_path).resolve())
        with sqlite3.connect(self._db_path, timeout=30.0) as conn:
            _ensure_wal(conn)
            conn.executescript(self.DDL)

    async def append(self, event: RunEvent) -> None:
        value = json.dumps(event.to_dict(), ensure_ascii=False)
        created_at = datetime.now(UTC).isoformat()

        def op() -> None:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO agent_event_outbox"
                    "(event_id, run_id, sequence, event_json, created_at) VALUES (?, ?, ?, ?, ?)",
                    (event.event_id, event.run_id, event.sequence, value, created_at),
                )

        await _run_in_thread(op)

    async def pending(self, run_id: str, *, limit: int = 100) -> list[RunEvent]:
        def op() -> list[tuple[Any, ...]]:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                return conn.execute(
                    "SELECT event_json FROM agent_event_outbox "
                    "WHERE run_id=? AND published=0 ORDER BY sequence LIMIT ?",
                    (run_id, max(1, int(limit))),
                ).fetchall()

        rows = await _run_in_thread(op)
        return [RunEvent.from_dict(json.loads(str(row[0]))) for row in rows]

    async def mark_published(self, event_id: str) -> None:
        def op() -> None:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                conn.execute(
                    "UPDATE agent_event_outbox SET published=1 WHERE event_id=?",
                    (event_id,),
                )

        await _run_in_thread(op)


class SqliteToolOperationStore:
    """SQLite 非幂等工具结果存储；未知结果需核对后才能继续。"""

    DDL = """
    CREATE TABLE IF NOT EXISTS agent_tool_operations (
        operation_id TEXT PRIMARY KEY,
        tool_name TEXT NOT NULL,
        arguments_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'running',
        result_json TEXT,
        created_at TEXT NOT NULL,
        claim_expires_at TEXT
    );
    """

    def __init__(self, db_path: str | Path, *, stale_after_seconds: float = 300.0) -> None:
        if stale_after_seconds <= 0:
            raise ValueError("stale_after_seconds 必须大于 0")
        self._db_path = str(Path(db_path).resolve())
        self._stale_after = timedelta(seconds=stale_after_seconds)
        with sqlite3.connect(self._db_path, timeout=30.0) as conn:
            _ensure_wal(conn)
            conn.executescript(self.DDL)
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(agent_tool_operations)")}
            if "status" not in columns:
                conn.execute(
                    "ALTER TABLE agent_tool_operations ADD COLUMN status TEXT NOT NULL DEFAULT 'completed'"
                )
            if "claim_expires_at" not in columns:
                conn.execute("ALTER TABLE agent_tool_operations ADD COLUMN claim_expires_at TEXT")

    def _claim_deadline(self, created_at: str, claim_expires_at: str | None) -> datetime:
        """兼容旧表中没有认领到期时间的记录。"""
        if claim_expires_at:
            return datetime.fromisoformat(claim_expires_at)
        return datetime.fromisoformat(created_at) + self._stale_after

    async def get(
        self,
        operation_id: str,
        *,
        tool_name: str,
        arguments_hash: str,
    ) -> ToolResult | None:
        def op() -> Any:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                return conn.execute(
                    "SELECT tool_name, arguments_hash, status, result_json "
                    "FROM agent_tool_operations WHERE operation_id=?",
                    (operation_id,),
                ).fetchone()

        row = await _run_in_thread(op)
        if row is None:
            return None
        if (str(row[0]), str(row[1])) != (tool_name, arguments_hash):
            raise ValueError(f"operation_id {operation_id!r} 已绑定其他工具参数")
        if str(row[2]) != "completed" or row[3] is None:
            return None
        return ToolResult.from_dict(json.loads(str(row[3])))

    async def claim(
        self,
        operation_id: str,
        *,
        tool_name: str,
        arguments_hash: str,
    ) -> tuple[bool, ToolResult | None]:
        """用 SQLite 写锁原子认领操作，跨进程只允许一个执行者。"""
        def op() -> tuple[bool, str | None, bool]:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT tool_name, arguments_hash, status, result_json, created_at, claim_expires_at "
                    "FROM agent_tool_operations WHERE operation_id=?",
                    (operation_id,),
                ).fetchone()
                if row is not None:
                    if (str(row[0]), str(row[1])) != (tool_name, arguments_hash):
                        raise ValueError(f"operation_id {operation_id!r} 已绑定其他工具参数")
                    if str(row[2]) == "running":
                        expires_at = self._claim_deadline(str(row[4]), str(row[5]) if row[5] else None)
                        if expires_at <= datetime.now(UTC):
                            conn.execute(
                                "UPDATE agent_tool_operations SET status='uncertain' "
                                "WHERE operation_id=? AND status='running'",
                                (operation_id,),
                            )
                            return False, None, True
                    if str(row[2]) == "completed" and not row[3]:
                        conn.execute(
                            "UPDATE agent_tool_operations SET status='uncertain' "
                            "WHERE operation_id=? AND status='completed'",
                            (operation_id,),
                        )
                        return False, None, True
                    conn.commit()
                    completed = str(row[2]) == "completed"
                    cached = str(row[3]) if completed and row[3] else None
                    return False, cached, str(row[2]) == "uncertain"
                now = datetime.now(UTC)
                conn.execute(
                    "INSERT INTO agent_tool_operations"
                    "(operation_id, tool_name, arguments_hash, status, result_json, "
                    "created_at, claim_expires_at) "
                    "VALUES (?, ?, ?, 'running', NULL, ?, ?)",
                    (
                        operation_id,
                        tool_name,
                        arguments_hash,
                        now.isoformat(),
                        (now + self._stale_after).isoformat(),
                    ),
                )
                conn.commit()
                return True, None, False

        owner, result_json, uncertain = await _run_in_thread(op)
        if uncertain:
            raise ToolOperationUncertainError(operation_id)
        return owner, ToolResult.from_dict(json.loads(result_json)) if result_json else None

    async def save(
        self,
        operation_id: str,
        result: ToolResult,
        *,
        tool_name: str,
        arguments_hash: str,
    ) -> None:
        value = json.dumps(result.to_dict(), ensure_ascii=False)

        def op() -> None:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                cursor = conn.execute(
                    "UPDATE agent_tool_operations SET status='completed', result_json=? "
                    "WHERE operation_id=? AND tool_name=? AND arguments_hash=? AND status='running'",
                    (value, operation_id, tool_name, arguments_hash),
                )
                if cursor.rowcount != 1:
                    raise ToolOperationUncertainError(operation_id)

        await _run_in_thread(op)

    async def inspect(self, operation_id: str) -> dict[str, str | None] | None:
        """读取操作状态和参数摘要，供外部核对。"""
        def op() -> tuple[Any, ...] | None:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = cast(
                    tuple[Any, ...] | None,
                    conn.execute(
                        "SELECT tool_name, arguments_hash, status, created_at, claim_expires_at "
                        "FROM agent_tool_operations WHERE operation_id=?",
                        (operation_id,),
                    ).fetchone(),
                )
                if row is not None and str(row[2]) == "running":
                    expires_at = self._claim_deadline(str(row[3]), str(row[4]) if row[4] else None)
                    if expires_at <= datetime.now(UTC):
                        conn.execute(
                            "UPDATE agent_tool_operations SET status='uncertain' "
                            "WHERE operation_id=? AND status='running'",
                            (operation_id,),
                        )
                        row = (*row[:2], "uncertain", *row[3:])
                return row

        row = await _run_in_thread(op)
        if row is None:
            return None
        return {
            "operation_id": operation_id,
            "tool_name": str(row[0]),
            "arguments_hash": str(row[1]),
            "status": str(row[2]),
            "created_at": str(row[3]),
            "claim_expires_at": str(row[4]) if row[4] else None,
        }

    async def reconcile(self, operation_id: str, result: ToolResult) -> None:
        """外部结果经核对后写入终态；不会再次执行工具。"""
        if result.operation_id not in {None, operation_id}:
            raise ValueError("核对结果的 operation_id 不匹配")
        resolved = _clone_result(result)
        resolved.operation_id = operation_id
        value = json.dumps(resolved.to_dict(), ensure_ascii=False)

        def op() -> None:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT tool_name, status, created_at, claim_expires_at "
                    "FROM agent_tool_operations WHERE operation_id=?",
                    (operation_id,),
                ).fetchone()
                if row is None or str(row[0]) != result.tool_name:
                    raise ValueError("核对操作不存在或工具名称不匹配")
                expires_at = self._claim_deadline(str(row[2]), str(row[3]) if row[3] else None)
                if str(row[1]) != "uncertain" and not (
                    str(row[1]) == "running" and expires_at <= datetime.now(UTC)
                ):
                    raise ValueError("只能核对已过期或结果未知的操作")
                cursor = conn.execute(
                    "UPDATE agent_tool_operations SET status='completed', result_json=? "
                    "WHERE operation_id=? AND status IN ('running', 'uncertain')",
                    (value, operation_id),
                )
                if cursor.rowcount != 1:
                    raise ToolOperationUncertainError(operation_id)

        await _run_in_thread(op)

    async def mark_uncertain(
        self, operation_id: str, *, tool_name: str, arguments_hash: str
    ) -> None:
        """工具调用失败或超时时，保留操作号并等待外部结果核对。"""
        def op() -> None:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                conn.execute(
                    "UPDATE agent_tool_operations SET status='uncertain' "
                    "WHERE operation_id=? AND tool_name=? AND arguments_hash=? AND status='running'",
                    (operation_id, tool_name, arguments_hash),
                )

        await _run_in_thread(op)

    async def release(self, operation_id: str) -> None:
        def op() -> None:
            with sqlite3.connect(self._db_path, timeout=30.0) as conn:
                conn.execute(
                    "DELETE FROM agent_tool_operations WHERE operation_id=? AND status='running'",
                    (operation_id,),
                )

        await _run_in_thread(op)


__all__ = [
    "MemoryEventOutbox",
    "MemoryToolOperationStore",
    "SqliteEventOutbox",
    "SqliteToolOperationStore",
    "ToolOperationUncertainError",
]
