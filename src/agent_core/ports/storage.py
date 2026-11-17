"""Agent Core 的可替换存储端口。

协议描述运行时需要的最小能力；内置 SQLite/PostgreSQL 实现位于
``agent_core.storage``，Redis 或业务自己的存储也可以实现这些协议。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from agent_core.access import AccessContext
from agent_core.protocol.messages import Message
from agent_core.protocol.runtime import (
    ApprovalRecord,
    ApprovalStatus,
    RunContext,
    RunEvent,
    ToolResult,
)


class ApprovalStore(Protocol):
    """审批记录持久化协议。"""

    async def save_approval(self, approval: ApprovalRecord) -> None: ...

    async def load_approval(self, approval_id: str) -> ApprovalRecord | None: ...

    async def transition_approval(
        self,
        approval: ApprovalRecord,
        *,
        expected_status: ApprovalStatus = "pending",
    ) -> bool:
        """仅当记录仍处于预期状态时保存新状态。"""
        ...

    async def list_approvals(
        self,
        *,
        status: str = "pending",
        limit: int = 100,
    ) -> list[ApprovalRecord]:
        """按状态列出审批记录，用于跨进程展示待审批列表。"""
        ...


class RunStore(Protocol):
    """运行实例持久化协议。

    实现应按 ``RunContext`` 中的 tenant/user/thread 作用域隔离数据，并在保存时
    处理版本冲突和幂等键。Core 只要求最小的读取、保存和恢复能力。
    """

    async def save_run(self, context: RunContext) -> None:
        """保存运行上下文。实现可以在这里递增并回写 ``context.version``。"""
        ...

    async def load_run(self, thread_id: str, run_id: str) -> RunContext | None:
        """按会话和运行 ID读取运行上下文。"""
        ...

    async def find_run_by_idempotency(
        self,
        tenant_id: str | None,
        user_id: str | None,
        idempotency_key: str,
    ) -> RunContext | None:
        """查找同一作用域内已经存在的幂等请求。"""
        ...


@runtime_checkable
class RecoverableRunStore(Protocol):
    """支持按状态扫描 run 的扩展协议。

    普通 ``RunStore`` 只服务单次 run 的保存/读取；重试调度器这类后台扫描
    需要后端显式暴露按状态查询能力，避免 runtime 用 getattr 依赖隐式接口。
    """

    async def list_runs_by_status(self, status: str) -> list[RunContext]:
        """返回指定状态的全部 run；生产后端应按状态建索引。"""
        ...


class SessionStore(Protocol):
    """对话消息历史存储协议。"""

    async def load_messages(
        self, thread_id: str, *, access: AccessContext | None = None
    ) -> list[Message]: ...

    async def append_messages(
        self,
        thread_id: str,
        messages: Sequence[Message],
        *,
        access: AccessContext | None = None,
    ) -> None: ...

    async def replace_messages(
        self,
        thread_id: str,
        messages: Sequence[Message],
        *,
        access: AccessContext | None = None,
    ) -> None: ...

    async def delete_thread(self, thread_id: str, *, access: AccessContext | None = None) -> None: ...

    async def list_threads(self, *, access: AccessContext | None = None) -> list[str]: ...


class ContextStore(Protocol):
    """结构化长期上下文存储协议。"""

    async def get_context(self, thread_id: str, *, access: AccessContext | None = None) -> dict[str, Any]: ...

    async def update_context(
        self,
        thread_id: str,
        values: dict[str, Any],
        *,
        access: AccessContext | None = None,
    ) -> dict[str, Any]: ...

    async def clear_context(self, thread_id: str, *, access: AccessContext | None = None) -> None: ...


@runtime_checkable
class WorkflowExecutionData(Protocol):
    """工作流执行数据的结构化契约。

    ``ports`` 不能反向依赖具体存储，这里只约束保存/恢复所需的最小字段。
    具体实现可以继续使用 ``storage.workflow.WorkflowExecution``。
    """

    execution_id: str
    definition_id: str
    execution_type: str
    user_id: str | None
    tenant_id: str | None
    status: str
    current_step: str | None
    steps_completed: int
    total_steps: int
    input_data: dict[str, Any]
    result_data: dict[str, Any]
    events: list[dict[str, Any]]
    version: int
    created_at: str
    updated_at: str


class WorkflowStore(Protocol):
    """工作流执行实例存储协议。"""

    async def save_execution(self, execution: WorkflowExecutionData) -> None: ...

    async def load_execution(self, execution_id: str) -> WorkflowExecutionData | None: ...


class EventSink(Protocol):
    """运行事件发布协议，可接 SSE、WebSocket、日志或消息队列。"""

    async def publish(self, event: RunEvent) -> None: ...


class EventOutbox(Protocol):
    """运行事件可靠投递协议。

    事件先写入 outbox，再交给进程外 EventSink；只有发布成功后才能确认，
    这样消息总线短暂不可用时不会因为运行状态已经落库而丢事件。
    """

    async def append(self, event: RunEvent) -> None: ...

    async def pending(self, run_id: str, *, limit: int = 100) -> list[RunEvent]: ...

    async def mark_published(self, event_id: str) -> None: ...


class ToolOperationStore(Protocol):
    """非幂等工具的操作结果去重协议。"""

    async def claim(
        self,
        operation_id: str,
        *,
        tool_name: str,
        arguments_hash: str,
    ) -> tuple[bool, ToolResult | None]:
        """原子认领操作；返回 (当前调用方是否获得执行权, 已有结果)。"""
        ...

    async def get(
        self,
        operation_id: str,
        *,
        tool_name: str,
        arguments_hash: str,
    ) -> ToolResult | None: ...

    async def save(
        self,
        operation_id: str,
        result: ToolResult,
        *,
        tool_name: str,
        arguments_hash: str,
    ) -> None: ...

    async def release(self, operation_id: str) -> None:
        """仅在确认没有外部副作用时释放未完成的操作认领。"""
