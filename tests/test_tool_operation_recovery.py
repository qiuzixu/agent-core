"""非幂等工具在进程崩溃或结果不明时的恢复测试。"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from agent_core.ports.storage import ToolOperationStore
from agent_core.protocol.messages import Message, assistant_message
from agent_core.protocol.runtime import RunContext, ToolResult
from agent_core.runtime.react import ReActAgent
from agent_core.storage.outbox import (
    MemoryToolOperationStore,
    SqliteToolOperationStore,
    ToolOperationUncertainError,
)
from agent_core.tools.executor import ToolExecutor, ToolRegistry


@pytest.mark.asyncio
async def test_stale_claim_requires_reconciliation_and_rejects_old_save(tmp_path: Path) -> None:
    db_path = tmp_path / "operations.db"
    first = SqliteToolOperationStore(db_path, stale_after_seconds=0.01)
    assert await first.claim("op-1", tool_name="submit", arguments_hash="hash") == (True, None)
    assert (await first.inspect("op-1"))["status"] == "running"

    await asyncio.sleep(0.03)
    second = SqliteToolOperationStore(db_path, stale_after_seconds=0.01)
    assert (await second.inspect("op-1"))["status"] == "uncertain"
    with pytest.raises(ToolOperationUncertainError):
        await second.claim("op-1", tool_name="submit", arguments_hash="hash")
    assert (await second.inspect("op-1"))["status"] == "uncertain"

    confirmed = ToolResult(tool_name="submit", success=True, value={"id": "external-1"})
    await second.reconcile("op-1", confirmed)
    with pytest.raises(ToolOperationUncertainError):
        await first.save(
            "op-1",
            ToolResult(tool_name="submit", success=True, value={"id": "late"}),
            tool_name="submit",
            arguments_hash="hash",
        )
    assert (await first.inspect("op-1"))["status"] == "completed"
    owner, cached = await first.claim("op-1", tool_name="submit", arguments_hash="hash")
    assert owner is False
    assert cached is not None
    assert cached.value == {"id": "external-1"}
    assert cached.operation_id == "op-1"


@pytest.mark.asyncio
async def test_reconcile_refuses_active_claim_and_accepts_legacy_running_row(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE agent_tool_operations (operation_id TEXT PRIMARY KEY, "
            "tool_name TEXT NOT NULL, arguments_hash TEXT NOT NULL, "
            "status TEXT NOT NULL, result_json TEXT, created_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO agent_tool_operations VALUES (?, ?, ?, ?, ?, ?)",
            (
                "legacy",
                "submit",
                "hash",
                "running",
                None,
                (datetime.now(UTC) - timedelta(minutes=10)).isoformat(),
            ),
        )
    store = SqliteToolOperationStore(db_path, stale_after_seconds=60)
    assert await store.claim("active", tool_name="submit", arguments_hash="hash") == (True, None)
    with pytest.raises(ValueError, match="只能核对"):
        await store.reconcile("active", ToolResult(tool_name="submit", success=False))
    with pytest.raises(ToolOperationUncertainError):
        await store.claim("legacy", tool_name="submit", arguments_hash="hash")
    await store.reconcile("legacy", ToolResult(tool_name="submit", success=False, error="外部未执行"))
    assert (await store.inspect("legacy"))["status"] == "completed"


@pytest.mark.asyncio
async def test_failed_non_idempotent_call_does_not_release_unknown_operation(tmp_path: Path) -> None:
    calls = 0

    async def submit(**_kwargs: object) -> str:
        nonlocal calls
        calls += 1
        raise RuntimeError("响应丢失")

    registry = ToolRegistry()
    registry.register("submit", submit, "提交操作", idempotent=False)
    store = SqliteToolOperationStore(tmp_path / "failed.db", stale_after_seconds=0.01)
    executor = ToolExecutor(registry, operation_store=store)

    with pytest.raises(ToolOperationUncertainError):
        await executor.execute_result("submit", {}, operation_id="op-2")
    assert (await store.inspect("op-2"))["status"] == "uncertain"
    with pytest.raises(ToolOperationUncertainError):
        await executor.execute_result("submit", {}, operation_id="op-2")
    assert calls == 1

    await store.reconcile("op-2", ToolResult(tool_name="submit", success=True, value="已提交"))
    recovered = await executor.execute_result("submit", {}, operation_id="op-2")
    assert recovered.success is True
    assert recovered.value == "已提交"
    assert calls == 1


@pytest.mark.asyncio
async def test_memory_operation_failure_also_requires_reconciliation() -> None:
    store = MemoryToolOperationStore()
    calls = 0

    async def submit(**_kwargs: object) -> str:
        nonlocal calls
        calls += 1
        raise RuntimeError("响应丢失")

    registry = ToolRegistry()
    registry.register("submit", submit, "提交操作", idempotent=False)
    executor = ToolExecutor(registry, operation_store=store)
    with pytest.raises(ToolOperationUncertainError):
        await executor.execute_result("submit", {}, operation_id="memory-op")
    await store.release("memory-op")
    with pytest.raises(ToolOperationUncertainError):
        await executor.execute_result("submit", {}, operation_id="memory-op")
    assert calls == 1

    await store.reconcile("memory-op", ToolResult(tool_name="submit", success=True, value="已提交"))
    recovered = await executor.execute_result("submit", {}, operation_id="memory-op")
    assert recovered.success is True
    assert recovered.value == "已提交"
    assert calls == 1


@pytest.mark.asyncio
async def test_non_idempotent_tool_requires_atomic_claim() -> None:
    class LegacyStore:
        async def get(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def save(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    calls = 0

    async def submit() -> str:
        nonlocal calls
        calls += 1
        return "已提交"

    registry = ToolRegistry()
    registry.register("submit", submit, "提交操作", idempotent=False)
    executor = ToolExecutor(registry, operation_store=cast(ToolOperationStore, LegacyStore()))

    result = await executor.execute_result("submit", {}, operation_id="legacy-op")
    assert result.success is False
    assert result.operation_id == "legacy-op"
    assert "claim()" in (result.error or "")
    assert calls == 0


@pytest.mark.asyncio
async def test_react_stops_before_model_can_issue_a_new_tool_call(tmp_path: Path) -> None:
    class Model:
        calls = 0

        async def chat(self, messages: list[Message], **_kwargs: Any) -> Message:
            del messages
            self.calls += 1
            if self.calls == 1:
                return assistant_message(
                    "",
                    tool_calls=[{"id": "call-1", "name": "submit", "args": {}}],
                )
            return assistant_message("已处理")

    calls = 0

    async def submit() -> str:
        nonlocal calls
        calls += 1
        raise RuntimeError("响应丢失")

    model = Model()
    registry = ToolRegistry()
    registry.register("submit", submit, "提交操作", idempotent=False)
    store = SqliteToolOperationStore(tmp_path / "react.db")
    agent = ReActAgent(
        model,
        ToolExecutor(registry, operation_store=store),
        system_prompt="测试",
        tool_definitions=registry.build_tool_definitions(),
    )
    context = RunContext(thread_id="thread-1", run_id="run-1")
    with pytest.raises(ToolOperationUncertainError):
        await agent.run("提交", run_context=context)
    assert context.status == "failed"
    assert context.checkpoint["phase"] == "execute_tools"
    assert model.calls == 1
    assert calls == 1

    operation_id = "run-1:iteration:0:tool:call-1"
    await store.reconcile(operation_id, ToolResult(tool_name="submit", success=True, value="已提交"))
    resumed = RunContext(thread_id="thread-1", run_id="run-1")
    answer = await agent.run("", run_context=resumed, checkpoint_state=context.checkpoint)
    assert answer == "已处理"
    assert calls == 1
    assert model.calls == 2


@pytest.mark.asyncio
async def test_result_persistence_failure_is_not_returned_to_model(tmp_path: Path) -> None:
    class FailingStore(SqliteToolOperationStore):
        async def save(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            raise OSError("数据库写入失败")

    calls = 0

    async def submit() -> str:
        nonlocal calls
        calls += 1
        return "外部已提交"

    registry = ToolRegistry()
    registry.register("submit", submit, "提交操作", idempotent=False)
    store = FailingStore(tmp_path / "save-failure.db", stale_after_seconds=0.01)
    executor = ToolExecutor(registry, operation_store=store)

    with pytest.raises(ToolOperationUncertainError):
        await executor.execute_result("submit", {}, operation_id="save-failure")
    assert calls == 1
    await asyncio.sleep(0.03)
    with pytest.raises(ToolOperationUncertainError):
        await executor.execute_result("submit", {}, operation_id="save-failure")
    assert (await store.inspect("save-failure"))["status"] == "uncertain"
    assert calls == 1
