"""ReAct 工具批处理、优先级调度与结果回填。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from agent_core.errors import ToolOperationUncertainError
from agent_core.middleware import MiddlewareAction, MiddlewareContext, MiddlewareManager, ParallelToolPolicy
from agent_core.protocol.messages import Message, tool_message
from agent_core.protocol.runtime import RunContext
from agent_core.runtime.state import transition_run_status
from agent_core.tools import ToolExecutor, ToolResult

logger = logging.getLogger("agent_core.runtime.react")


class ToolBatchRunner:
    """执行一轮模型产生的工具调用，并保留断点恢复语义。"""

    def __init__(
        self,
        tool_executor: ToolExecutor,
        middleware_manager: MiddlewareManager,
        parallel_policy: ParallelToolPolicy,
        default_thread_id: str,
        persist_progress: Callable[[RunContext, list[Message], list[dict[str, Any]]], Awaitable[None]],
    ) -> None:
        self._tool_executor = tool_executor
        self._middleware_manager = middleware_manager
        self._parallel_policy = parallel_policy
        self._default_thread_id = default_thread_id
        self._persist_progress = persist_progress

    @staticmethod
    def _maybe_suspend_on_retryable_result(
        runtime_context: RunContext,
        tool_call: dict[str, Any],
        result: ToolResult,
    ) -> bool:
        """业务级挂起：工具显式返回 retryable/suspend 时，暂停 run 并保留上下文。"""
        if result.success or not result.retryable:
            return False
        if result.metadata.get("suspend") is False:
            return False

        previous = runtime_context.state.get("pending_retry") or {}
        retry_count = int(previous.get("retry_count", 0)) + 1
        delay_seconds = max(0.0, float(result.metadata.get("retry_after_seconds", 1.0)))
        next_retry_at = (datetime.now(UTC) + timedelta(seconds=delay_seconds)).isoformat()

        runtime_context.state["pending_retry"] = {
            "tool_name": str(tool_call.get("name", "")),
            "arguments": dict(tool_call.get("args") or {}),
            "error_kind": result.error_kind,
            "error": result.error,
            "retry_count": retry_count,
            "retry_after_seconds": delay_seconds,
            "next_retry_at": next_retry_at,
            "metadata": dict(result.metadata),
        }
        transition_run_status(runtime_context, "waiting_retry")
        runtime_context.emit(
            "run_waiting_retry",
            tool_name=str(tool_call.get("name", "")),
            retry_count=retry_count,
            next_retry_at=next_retry_at,
            error_kind=result.error_kind,
            error=result.error,
        )
        return True

    async def execute(
        self,
        tool_calls: list[dict[str, Any]],
        messages: list[Message],
        ctx: MiddlewareContext,
        runtime_context: RunContext | None = None,
    ) -> list[Message]:
        """按优先级分批执行工具；高优先级失败会阻断更低优先级工具。"""

        # 并发工具的执行结果必须按原始调用顺序回填，不能按完成先后顺序回填。
        success_by_index: dict[int, bool] = {}
        ordered_results: dict[int, Message] = {}
        completed_indices: set[int] = set()
        progress_messages: list[Message] = []
        # direct_to_client 结果收集：声明"直接给客户端、跳过 LLM"的工具结果。
        direct_results: dict[int, ToolResult] = {}

        # 单个工具的完整执行链：事件 -> before_tool -> 执行 -> after_tool。
        async def execute_one(index: int, tc: dict[str, Any]) -> Message:
            tool_ctx = MiddlewareContext(
                messages=list(messages),
                iteration=ctx.iteration,
                tool_name=tc["name"],
                tool_args=tc.get("args", {}),
                llm_response=ctx.llm_response,
                metadata=dict(ctx.metadata),
                emit=runtime_context.emit if runtime_context is not None else ctx.emit,
                run_context=runtime_context,
            )
            if runtime_context is not None:
                runtime_context.emit(
                    "tool_started",
                    tool_name=tc["name"],
                    tool_call_id=tc.get("id"),
                    arguments=tool_ctx.tool_args,
                )

            mw_result = await self._middleware_manager.execute_before_tool(tool_ctx)
            if mw_result.action == MiddlewareAction.STOP:
                logger.warning("中间件阻止工具 %s 执行", tc["name"])
                result = f"[工具 {tc['name']} 被阻止执行]"
                tool_ctx.metadata["tool_success"] = False
                success_by_index[index] = False
                if runtime_context is not None:
                    runtime_context.emit(
                        "tool_finished",
                        tool_name=tc["name"],
                        tool_call_id=tc.get("id"),
                        success=False,
                        result={"error_kind": "approval", "error": result},
                    )
            else:
                operation_id = self._tool_operation_id(runtime_context, tc, index)
                structured_result = await self._tool_executor.execute_result(
                    tc["name"],
                    tc.get("args", {}),
                    operation_id=operation_id,
                )
                result = structured_result.to_text()
                # 通用动作透传：工具可在 metadata.client_actions 中声明浏览器动作，
                # Runtime 只按字典原样收集，不理解任何业务语义（低空实体留在应用层）。
                declared_actions = structured_result.metadata.get("client_actions")
                if isinstance(declared_actions, list) and declared_actions and runtime_context is not None:
                    existing_actions = runtime_context.state.get("client_actions")
                    if not isinstance(existing_actions, list):
                        existing_actions = []
                        runtime_context.state["client_actions"] = existing_actions
                    existing_actions.extend(action for action in declared_actions if isinstance(action, dict))
                tool_ctx.metadata["tool_success"] = structured_result.success
                success_by_index[index] = structured_result.success
                if structured_result.direct_to_client and structured_result.success:
                    direct_results[index] = structured_result
                if runtime_context is not None:
                    runtime_context.emit(
                        "tool_finished",
                        tool_name=tc["name"],
                        tool_call_id=tc.get("id"),
                        success=structured_result.success,
                        result=structured_result.to_dict(),
                    )
                    self._maybe_suspend_on_retryable_result(
                        runtime_context,
                        tc,
                        structured_result,
                    )

            tool_ctx.tool_result = result
            await self._middleware_manager.execute_after_tool(tool_ctx)
            return tool_message(
                content=result,
                tool_call_id=tc["id"],
                name=tc["name"],
            )

        # 工具异常不直接打断整批并发；转成失败 tool_message 让模型看到错误。
        async def execute_indexed(index: int, tool_call: dict[str, Any]) -> tuple[int, Message]:
            try:
                return index, await execute_one(index, tool_call)
            except ToolOperationUncertainError:
                raise
            except Exception as exc:
                success_by_index[index] = False
                error_text = str(exc)
                logger.exception(
                    "工具 %s 的执行链异常",
                    tool_call["name"],
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
                content = f"[工具 {tool_call['name']} 执行异常] {error_text}"
                outcome = tool_message(
                    content=content,
                    tool_call_id=tool_call["id"],
                    name=tool_call["name"],
                )
                if runtime_context is not None:
                    runtime_context.emit(
                        "tool_finished",
                        tool_name=tool_call["name"],
                        tool_call_id=tool_call.get("id"),
                        success=False,
                        result={"error_kind": "execution", "error": error_text},
                    )
                return index, outcome

        # 一个可并发批次；每个子批次完成后立即持久化未完成工具，便于断点恢复。
        async def run_batch(batch: list[tuple[int, dict[str, Any]]]) -> None:
            tasks = [asyncio.create_task(execute_indexed(index, tool_call)) for index, tool_call in batch]
            try:
                for completed in asyncio.as_completed(tasks):
                    index, outcome = await completed
                    ordered_results[index] = outcome
                    progress_messages.append(outcome)
                    completed_indices.add(index)
                    if runtime_context is not None:
                        pending = [
                            tool_call
                            for pending_index, tool_call in enumerate(tool_calls)
                            if pending_index not in completed_indices
                        ]
                        if pending:
                            await self._persist_progress(
                                runtime_context,
                                [*messages, *progress_messages],
                                pending,
                            )
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        def priority_of(index: int, tool_call: dict[str, Any]) -> int:
            # tool_executor 类型为 ToolExecutor，spec_for 恒存在，无需 getattr 防御。
            spec = self._tool_executor.spec_for(tool_call["name"])
            return spec.priority if spec is not None else 100

        # 先按工具 spec.priority 分层；数字小的优先级更高。
        priority_entries = [
            (priority_of(index, tool_call), index, tool_call) for index, tool_call in enumerate(tool_calls)
        ]
        priorities = sorted({priority for priority, _, _ in priority_entries})

        # 逐层执行。只要更高优先级层有失败，后续所有低优先级工具都短路为阻断结果。
        for priority in priorities:
            batch = [
                (index, tool_call)
                for entry_priority, index, tool_call in priority_entries
                if entry_priority == priority
            ]
            blocked = any(success is False for success in success_by_index.values())
            if blocked:
                for index, tool_call in batch:
                    content = f"[工具 {tool_call['name']} 被更高优先级工具失败阻断]"
                    ordered_results[index] = tool_message(
                        content=content,
                        tool_call_id=tool_call["id"],
                        name=tool_call["name"],
                    )
                    success_by_index[index] = False
                    progress_messages.append(ordered_results[index])
                    completed_indices.add(index)
                    if runtime_context is not None:
                        runtime_context.emit(
                            "tool_finished",
                            tool_name=tool_call["name"],
                            tool_call_id=tool_call.get("id"),
                            success=False,
                            result={
                                "error_kind": "priority_gate",
                                "error": content,
                            },
                        )
                continue

            # 并行策略再把同一优先级拆成多个子批次，控制最大并发数。
            for sub_batch in self._parallel_policy.split(batch):
                await run_batch(sub_batch)

        messages.extend(ordered_results[index] for index in range(len(tool_calls)))
        # 有 direct_to_client 结果时，把第一个写回 ctx.metadata 供调用方短路 LLM 生成。
        if direct_results:
            first = direct_results[min(direct_results)]
            ctx.metadata["_direct_to_client_result"] = first.to_dict()
        return messages

    def _tool_operation_id(
        self,
        runtime_context: RunContext | None,
        tool_call: dict[str, Any],
        index: int,
    ) -> str:
        """为一次工具调用生成恢复期间稳定的操作号。"""
        run_id = runtime_context.run_id if runtime_context is not None else self._default_thread_id
        call_id = str(tool_call.get("id") or f"index-{index}")
        iteration = runtime_context.iteration if runtime_context is not None else 0
        return f"{run_id}:iteration:{iteration}:tool:{call_id}"
