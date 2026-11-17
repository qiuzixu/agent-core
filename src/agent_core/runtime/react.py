"""手写 ReAct 循环（tool-calling agent）。

执行模型：
1. LLM 收到用户问题 + 工具描述
2. LLM 决定调用哪些工具（或直接回答）
3. 若有 tool_calls → 执行工具 → 把结果追加到消息历史 → 再问 LLM
4. 若无 tool_calls → 输出最终文本答案
5. 超过 max_iterations 且仍有工具调用 → 明确失败，避免把中间文本当成最终回答

stream() 方法的工具调用处理：
- 模型文本到达时立即逐块 yield
- 工具调用收集完整后并发执行，工具结果写入消息，再进入下一轮模型调用

共享内核与策略点：
- ``run`` / ``stream`` 是两个薄包装，只负责 Run 生命周期收口（状态、事件、异常）。
- ``_iterate`` 统一负责消息构造、checkpoint 恢复、中间件、工具预算与循环调度；
  模型轮次和工具批处理分别交给包内辅助模块执行。
- 两条路径的差异点集中在 ``react_model._LoopMode``：非流式一轮调用 ``llm.chat``；
  流式一轮消费 ``llm.stream_chat``，文本增量经 ``_LoopEvent.text_delta``
  逐块向上游转发，tool_calls 增量按 ID 归并后组装成 assistant 消息。
  流式"已发文本不可重试"的守卫也由内核依据 text_delta 是否非空统一执行。

Checkpoint 集成：
- 提供 checkpointer 参数后，每轮 LLM 调用后自动保存快照
- 支持时间旅行：可通过 agent.get_history(thread_id) 查看历史版本
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast

from agent_core.checkpoint import Checkpointer
from agent_core.compaction.region import estimate_input_tokens
from agent_core.errors import ModelOutputValidationError
from agent_core.middleware import (
    Middleware,
    MiddlewareAction,
    MiddlewareContext,
    MiddlewareManager,
    ParallelToolPolicy,
)
from agent_core.model import ContextUsage, ModelAdapter
from agent_core.prompts.templates import PromptTemplate
from agent_core.protocol.messages import (
    Message,
    system_message,
    user_message,
)
from agent_core.protocol.runtime import RunContext, RunStatus
from agent_core.runtime.modes import AgentMode
from agent_core.runtime.react_checkpoint import messages_from_checkpoint
from agent_core.runtime.react_model import _RUN_MODE, _STREAM_MODE, ModelRoundRunner, _LoopMode
from agent_core.runtime.react_tools import ToolBatchRunner
from agent_core.runtime.state import transition_run_status
from agent_core.tools import ToolExecutor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _LoopEvent:
    """共享内核向薄包装暴露的单个事件。

    Attributes:
        text_delta: 流式文本增量；普通路径恒为空。
        answer: Agent Loop 正常结束时的最终回答；循环中不产出。
    """

    text_delta: str = ""
    answer: str | None = None


class _SafeFormatDict(dict[str, Any]):
    """str.format_map 安全字典：未知占位符原样保留，不抛 KeyError。

    提示词模板可能包含旧版占位符（如 {history}）或用户自定义文本中的
    花括号，直接 .format() 会崩溃。此字典对缺失键返回 "{key}" 原文，
    保证 /context/usage 和对话链路对模板容错。
    """

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _template_text(template: str | PromptTemplate | None) -> str:
    """把模板参数统一成字符串原文。

    提示词热更新后，调用方（例如 vanilla 的 deps）会直接传 ``PromptTemplate``
    对象；运行时只按字符串模板做 ``format_map``，对象没有该方法会抛
    AttributeError。这里统一取 ``content``，None 视为未配置模板。
    """
    if template is None:
        return ""
    if isinstance(template, PromptTemplate):
        return template.content
    return template


class ReActAgent:
    """手写 ReAct 循环的 tool-calling agent。"""

    mode = AgentMode.REACT

    def __init__(
        self,
        llm: ModelAdapter,
        tool_executor: ToolExecutor,
        *,
        system_prompt: str,
        tool_definitions: list[dict[str, Any]],
        max_iterations: int = 5,
        max_tool_calls: int = 20,
        middleware: list[Middleware] | None = None,
        checkpointer: Checkpointer | None = None,
        thread_id: str = "default",
        max_repeated_tool_calls: int = 3,
        parallel_policy: ParallelToolPolicy | None = None,
        memory_context_template: str | PromptTemplate | None = None,
    ) -> None:
        self._llm = llm
        self._system_prompt = system_prompt
        self._memory_context_template = _template_text(memory_context_template)
        self._tool_definitions = tool_definitions
        self._max_iterations = max_iterations
        self._max_tool_calls = max_tool_calls
        self._max_repeated_tool_calls = max(0, int(max_repeated_tool_calls))
        self._parallel_policy = parallel_policy or ParallelToolPolicy.from_env()
        self._middleware_manager = MiddlewareManager(middleware)
        self._model_runner = ModelRoundRunner(llm, tool_definitions, self._middleware_manager)
        self._tool_runner = ToolBatchRunner(
            tool_executor,
            self._middleware_manager,
            self._parallel_policy,
            thread_id,
            self._persist_tool_progress,
        )
        self._checkpointer = checkpointer
        self._thread_id = thread_id

    # ──────────────────────────────────────────────
    # 普通（非流式）执行
    # ──────────────────────────────────────────────

    async def run(
        self,
        user_input: str,
        *,
        memory_context: str | None = None,
        thread_id: str | None = None,
        run_metadata: dict[str, Any] | None = None,
        run_context: RunContext | None = None,
        checkpoint_state: dict[str, Any] | None = None,
    ) -> str:
        """执行完整的 Agent Loop，并统一收口运行状态。"""
        runtime_context = self._prepare_context(
            user_input,
            thread_id=thread_id,
            run_metadata=run_metadata,
            run_context=run_context,
            checkpoint_state=checkpoint_state,
        )
        try:
            answer = ""
            async for event in self._iterate(
                _RUN_MODE,
                user_input,
                memory_context=memory_context,
                thread_id=thread_id,
                run_metadata=run_metadata,
                run_context=runtime_context,
                checkpoint_state=checkpoint_state,
            ):
                if event.answer is not None:
                    answer = event.answer
        except asyncio.CancelledError:
            # 租约丢失引发的取消由 Runtime 收口为 interrupted，Agent 不抢落终态。
            if not runtime_context.metadata.get("_lease_lost", False):
                await self._finish_run(runtime_context, "cancelled", "run_cancelled")
            raise
        except Exception as exc:
            await self._finish_run(
                runtime_context,
                "failed",
                "run_failed",
                error=str(exc),
            )
            raise

        await self._finish_run(
            runtime_context,
            "completed",
            "run_completed",
            answer=answer,
        )
        return answer

    # ──────────────────────────────────────────────
    # 流式执行（完整支持工具调用）
    # ──────────────────────────────────────────────

    async def stream(
        self,
        user_input: str,
        *,
        memory_context: str | None = None,
        thread_id: str | None = None,
        run_metadata: dict[str, Any] | None = None,
        run_context: RunContext | None = None,
        checkpoint_state: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """逐块流式执行 Agent Loop，并统一收口运行状态。"""
        runtime_context = self._prepare_context(
            user_input,
            thread_id=thread_id,
            run_metadata=run_metadata,
            run_context=run_context,
            checkpoint_state=checkpoint_state,
        )
        try:
            async for event in self._iterate(
                _STREAM_MODE,
                user_input,
                memory_context=memory_context,
                thread_id=thread_id,
                run_metadata=run_metadata,
                run_context=runtime_context,
                checkpoint_state=checkpoint_state,
            ):
                if event.text_delta:
                    yield event.text_delta
        except (asyncio.CancelledError, GeneratorExit):
            # 流式取消同理：lease_lost 标记存在时不抢先保存 cancelled。
            if not runtime_context.metadata.get("_lease_lost", False):
                await self._finish_run(runtime_context, "cancelled", "run_cancelled")
            raise
        except Exception as exc:
            await self._finish_run(
                runtime_context,
                "failed",
                "run_failed",
                error=str(exc),
            )
            raise

        await self._finish_run(runtime_context, "completed", "run_completed")

    # ──────────────────────────────────────────────
    # 共享 Agent Loop 内核
    # ──────────────────────────────────────────────

    def _prepare_context(
        self,
        user_input: str,
        *,
        thread_id: str | None,
        run_metadata: dict[str, Any] | None,
        run_context: RunContext | None,
        checkpoint_state: dict[str, Any] | None,
    ) -> RunContext:
        """构造或复用 RunContext，并回填 checkpoint 快照基底。

        直接 API 以 checkpoint_state 恢复时回填快照基底；否则恢复批次期间
        ``_persist_tool_progress`` 会以空 dict 为基底，丢失
        iteration/last_answer/tool_calls_used。
        """
        metadata = dict(run_metadata or {})
        runtime_context = run_context or RunContext(
            thread_id=thread_id or self._thread_id,
            run_id=str(metadata.get("run_id") or uuid.uuid4()),
            metadata=metadata,
        )
        if run_context is None:
            runtime_context.emit("run_started", input=user_input)
        if checkpoint_state and not runtime_context.checkpoint:
            runtime_context.checkpoint = checkpoint_state
        return runtime_context

    # 主循环：消息构造 -> checkpoint 恢复 -> before_model -> LLM -> after_model
    # -> 工具执行 -> checkpoint 保存 -> 下一轮模型调用。
    async def _iterate(
        self,
        mode: _LoopMode,
        user_input: str,
        *,
        memory_context: str | None = None,
        thread_id: str | None = None,
        run_metadata: dict[str, Any] | None = None,
        run_context: RunContext,
        checkpoint_state: dict[str, Any] | None = None,
    ) -> AsyncIterator[_LoopEvent]:
        """run / stream 共享的 Agent Loop 内核。

        生命周期状态由 ``run`` / ``stream`` 统一管理；本方法只驱动循环本身。
        流式路径每次 yield 一个文本增量事件；循环正常结束时统一产出
        ``_LoopEvent.answer``（含 completed checkpoint 直接恢复的场景）。

        Yields:
            ``_LoopEvent``：text_delta 为流式文本增量，answer 为最终回答。
        """
        # 1. 恢复或新建消息历史。
        #    有 checkpoint.messages 时继续使用完整历史；否则由 system + memory + 用户输入构造。
        checkpoint = checkpoint_state or {}
        messages = (
            messages_from_checkpoint(checkpoint)
            if checkpoint.get("messages")
            else self._build_initial_messages(user_input, memory_context)
        )
        # 2. 初始化恢复所需的运行变量。
        #    last_answer 只保留最近一次有效文本；metadata 会透传给中间件。
        last_answer = str(checkpoint.get("last_answer", ""))
        metadata = self._runtime_metadata(run_context, dict(run_metadata or {}))
        transition_run_status(run_context, "running")
        # 恢复执行时沿用已有上下文的会话 ID，避免快照落到默认会话；
        # 流式与普通执行使用同一套会话隔离规则。
        checkpoint_thread = thread_id or run_context.thread_id

        # 3. 已完成快照不用重跑，直接返回最终回答。
        if checkpoint.get("phase") == "completed":
            if last_answer:
                yield _LoopEvent(answer=last_answer)
                return
            raise ModelOutputValidationError("completed checkpoint 缺少最终回答")

        # 4. 断点恢复阶段：优先重放上次还没执行完的工具。
        #    phase=execute_tools 表示 LLM 已产出工具调用，但部分工具尚未完成。
        start_iteration = int(checkpoint.get("next_iteration", checkpoint.get("iteration", 0)))
        pending_tool_calls = checkpoint.get("pending_tool_calls")
        if checkpoint.get("phase") == "execute_tools" and isinstance(pending_tool_calls, list):
            restore_ctx = MiddlewareContext(
                messages=messages,
                iteration=int(checkpoint.get("iteration", start_iteration)),
                metadata=metadata,
                emit=run_context.emit,
            )
            # 然后补执行之前未完成的工具（只重放 pending 集合，已完成的不重放）：
            messages = await self._tool_runner.execute(pending_tool_calls, messages, restore_ctx, run_context)
            # 恢复路径短路：如果有 direct_to_client 结果，跳过后续 LLM 循环直接返回。
            direct_payload = restore_ctx.metadata.pop("_direct_to_client_result", None)
            if direct_payload is not None:
                import json as _json

                value = direct_payload.get("value")
                last_answer = (
                    _json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value or "")
                )
                start_iteration = self._max_iterations  # 跳过主循环，直接走到最终 yield
            else:
                start_iteration = int(checkpoint.get("iteration", 0)) + 1
            # 然后保存一次新的 checkpoint
            await self._save_checkpoint(
                checkpoint_thread,
                messages,
                start_iteration - 1,
                last_answer,
                int(checkpoint.get("tool_calls_used", 0)),
                run_context,
                phase="model",
                pending_tool_calls=[],
            )

        # 5. 普通主循环：最多 max_iterations 轮；每轮都可能“模型回答”或“模型调工具”。
        tool_calls_used = int(checkpoint.get("tool_calls_used", 0))
        for iteration in range(start_iteration, self._max_iterations):
            # 每轮使用独立 MiddlewareContext，避免上一轮的临时状态泄漏到下一轮。
            run_context.iteration = iteration
            ctx = MiddlewareContext(
                messages=messages,
                iteration=iteration,
                metadata=metadata,
                emit=run_context.emit,
            )

            # 5.1 before_model：中间件可以拦截请求，或压缩/改写消息历史。
            mw_result = await self._middleware_manager.execute_before_model(ctx)
            if mw_result.action == MiddlewareAction.STOP:
                raise ModelOutputValidationError(
                    mw_result.error or mw_result.data.get("reason", "模型调用被中间件阻止")
                )
            if mw_result.action == MiddlewareAction.MODIFY:
                messages = mw_result.data.get("messages", messages)

            # 5.2 策略点：一轮模型调用。
            # 非流式：llm.chat 返回完整响应；流式：消费 stream_chat，
            # 文本增量逐块转发给调用方，tool_calls 增量按 ID 归并。
            response: Message | None = None
            text_parts: list[str] = []
            async for item in self._model_runner.run(mode, messages, iteration, ctx, run_context):
                if isinstance(item, Message):
                    response = item
                elif item.text:
                    text_parts.append(item.text)
                    # 真正逐块向上游发送；调用方可以立即转成 SSE 数据帧。
                    yield _LoopEvent(text_delta=item.text)
            assert response is not None

            # 5.3 保存模型响应。
            messages.append(response)
            # 这一步非常关键：下一轮模型必须看到自己上一轮说的话和工具调用，
            # 否则 tool_calls 与后续 tool_message 会失去配对关系。
            run_context.emit(
                "model_finished",
                iteration=iteration,
                tool_calls=len(response.tool_calls),
            )
            ctx.llm_response = response

            # 5.4 after_model：中间件可校验、改写、要求重试或阻断模型输出。
            mw_result = await self._middleware_manager.execute_after_model(ctx)
            if mw_result.action == MiddlewareAction.RETRY:
                messages.pop()
                if text_parts:
                    # 流式路径特有：文本已经发给上游，无法安全重试当前响应。
                    raise ModelOutputValidationError("流式文本已经发送，after_model 不能安全重试当前响应。")
                continue
            if mw_result.action == MiddlewareAction.STOP:
                raise ModelOutputValidationError(
                    mw_result.error or mw_result.data.get("reason", "模型输出被中间件阻止")
                )

            if response.content:
                last_answer = response.content

            # 5.5 全局工具预算守卫：防止模型在多轮循环中耗尽外部资源。
            next_tool_calls_used = tool_calls_used + len(response.tool_calls)
            if next_tool_calls_used > self._max_tool_calls:
                raise ModelOutputValidationError(
                    f"ReAct agent 工具调用次数超过上限（{self._max_tool_calls}）"
                )

            # ── Checkpoint：每轮 LLM 回复后自动保存快照 ──────────
            await self._save_checkpoint(
                checkpoint_thread,
                messages,
                iteration,
                last_answer,
                next_tool_calls_used,
                run_context,
                phase="execute_tools" if response.tool_calls else "completed",
                pending_tool_calls=response.tool_calls,
                metadata={**metadata, "iteration": iteration, "answer_preview": last_answer[:80]},
            )

            # 5.6 没有工具调用时，本轮文本就是最终答案。
            if not response.tool_calls:
                if not response.content:
                    raise ModelOutputValidationError(mode.empty_final_error)
                logger.debug("ReAct %s第 %d 轮结束（无工具调用）", mode.label, iteration + 1)
                break
            # 11. 有工具调用：检查数量
            tool_calls_used = next_tool_calls_used
            run_context.tool_calls_used = tool_calls_used

            # 5.7 死循环守卫：必须放在工具真正执行前，避免继续产生副作用。
            self._assert_no_tool_loop(messages, run_context)

            if mode.streaming:
                logger.debug(
                    "ReAct 流式第 %d 轮执行工具: %s",
                    iteration + 1,
                    [tc["name"] for tc in response.tool_calls],
                )
            # 执行工具调用
            messages = await self._tool_runner.execute(response.tool_calls, messages, ctx, run_context)
            # direct_to_client 短路：工具声明"结果直接给客户端"时跳过 LLM 生成。
            direct_payload = ctx.metadata.pop("_direct_to_client_result", None)
            if direct_payload is not None:
                import json as _json

                value = direct_payload.get("value")
                last_answer = (
                    _json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value or "")
                )
                logger.debug(
                    "ReAct 工具 %s 声明 direct_to_client，跳过 LLM 生成直接返回",
                    direct_payload.get("tool_name"),
                )
                break
            # 13. 工具执行后再次保存 checkpoint
            await self._save_checkpoint(
                checkpoint_thread,
                messages,
                iteration,
                last_answer,
                tool_calls_used,
                run_context,
                phase="model",
                pending_tool_calls=[],
                metadata={**metadata, "iteration": iteration, "answer_preview": last_answer[:80]},
            )

        else:
            logger.warning("ReAct %s达到最大迭代次数 %d", mode.label, self._max_iterations)
            raise ModelOutputValidationError(
                f"ReAct agent 达到最大迭代次数（{self._max_iterations}），尚未生成不含工具调用的最终回答。"
            )

        # 6. 循环正常结束时，必须有可返回的最终回答。
        if not last_answer:
            raise ModelOutputValidationError(mode.missing_answer_error)

        yield _LoopEvent(answer=last_answer)

    # ──────────────────────────────────────────────
    # 内部辅助方法
    # ──────────────────────────────────────────────

    @staticmethod
    def _runtime_metadata(
        runtime_context: RunContext,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        """把 Run 身份写入中间件元数据，供审批和审计中间件使用。"""
        result = {**runtime_context.metadata, **metadata}
        result.setdefault("agent_mode", AgentMode.REACT.value)
        result["run_id"] = runtime_context.run_id
        result["thread_id"] = runtime_context.thread_id
        if runtime_context.user_id is not None:
            result["user_id"] = runtime_context.user_id
        if runtime_context.tenant_id is not None:
            result["tenant_id"] = runtime_context.tenant_id
        return result

    def _build_initial_messages(
        self,
        user_input: str,
        memory_context: str | None,
    ) -> list[Message]:
        """构造初始消息列表。

        memory_context_template 来自 PromptRegistry（memory_context_prefix），
        未传入时使用内置默认格式保持向后兼容。
        """
        msgs: list[Message] = [system_message(self._system_prompt)]
        if memory_context:
            if self._memory_context_template:
                user_content = self._memory_context_template.format_map(
                    _SafeFormatDict(
                        memory_context=memory_context,
                        history=memory_context,
                        user_input=user_input,
                    )
                )
            else:
                user_content = f"会话相关记忆：\n{memory_context}\n\n用户问题：{user_input}"
        else:
            user_content = user_input
        msgs.append(user_message(user_content))
        return msgs

    async def context_usage(
        self,
        user_input: str,
        *,
        memory_context: str | None = None,
    ) -> ContextUsage:
        """统计下一次模型调用的输入 token 与窗口上限。

        精确优先：Provider 提供 tokenizer 时直接返回其计数。
        估算兜底：Provider 没有 tokenizer（例如标准 OpenAI 兼容端点）时，
        按“消息 + 工具 schema”的字符数估算，并用 exact=False 明确标记，
        供 /context/usage 前端区分“精确值”与“估算值”。
        """
        messages = self._build_initial_messages(user_input, memory_context)
        usage = await self._llm.context_usage(messages, tools=self._tool_definitions)
        if usage.input_tokens is not None:
            return usage
        return ContextUsage(
            input_tokens=estimate_input_tokens(
                messages,
                tool_definitions=self._tool_definitions,
            ),
            context_window_tokens=usage.context_window_tokens,
            exact=False,
            source=f"{usage.source}+char_estimate",
        )

    async def _save_checkpoint(
        self,
        thread_id: str,
        messages: list[Message],
        iteration: int,
        last_answer: str,
        tool_calls_used: int,
        runtime_context: RunContext,
        *,
        phase: str,
        pending_tool_calls: list[dict[str, Any]],
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """保存可恢复的完整循环状态，并通知 RuntimeStore。"""
        # 快照完整保存：消息、下一轮起点、阶段、未完成工具、预算和业务 state。
        # phase 含义：execute_tools=挂起等待工具执行；model=下一轮从 LLM 开始；completed=结束。
        state = {
            "messages": [message.to_dict() for message in messages],
            "iteration": iteration,
            "next_iteration": iteration + 1 if phase in {"model", "completed"} else iteration,
            "last_answer": last_answer,
            "tool_calls_used": tool_calls_used,
            "phase": phase,
            "pending_tool_calls": pending_tool_calls,
            "state": dict(runtime_context.state),
        }
        runtime_context.checkpoint = state
        if runtime_context.checkpoint_callback is not None:
            result = runtime_context.checkpoint_callback(state)
            if hasattr(result, "__await__"):
                await result
        if self._checkpointer:
            await self._checkpointer.save(
                thread_id,
                {**state, "run_context": runtime_context.to_dict()},
                metadata=metadata or {"iteration": iteration},
            )

    @staticmethod
    def _tool_call_signature(call: dict[str, Any]) -> str:
        """归一化工具签名，防止模型用等价 JSON 绕过死循环检测。"""
        name = str(call.get("name", ""))
        args = call.get("args", {})
        try:
            args_text = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            args_text = repr(args)
        return f"{name}:{args_text}"

    @staticmethod
    def _tool_call_signatures(messages: list[Message]) -> list[str]:
        """按消息顺序提取完整工具调用签名序列。"""
        return [ReActAgent._tool_call_signature(call) for message in messages for call in message.tool_calls]

    def _assert_no_tool_loop(self, messages: list[Message], runtime_context: RunContext) -> None:
        """同一工具同一参数连续调用超过阈值时，直接终止本轮 Agent Loop。"""
        if self._max_repeated_tool_calls <= 0:
            return
        signatures = self._tool_call_signatures(messages)
        tail = signatures[-self._max_repeated_tool_calls :]
        if len(tail) == self._max_repeated_tool_calls and len(set(tail)) == 1:
            last_call = next(
                (call for message in reversed(messages) for call in reversed(message.tool_calls)),
                None,
            )
            tool_name = str(last_call.get("name", "")) if last_call else ""
            runtime_context.emit(
                "loop_detected",
                tool_name=tool_name,
                repeat_count=len(tail),
            )
            raise ModelOutputValidationError(
                f"ReAct agent 检测到同一工具同一参数连续调用 {self._max_repeated_tool_calls} 次，已强制终止。"
            )

    async def _finish_run(
        self,
        runtime_context: RunContext,
        status: RunStatus,
        event_type: str,
        **payload: Any,
    ) -> None:
        """设置终态并立即通知持久化回调，所有退出路径共用。"""
        if runtime_context.status == "waiting_retry" and status in {"completed", "failed"}:
            # 业务级挂起是可恢复状态，不应被普通终态覆盖。
            return
        if runtime_context.status != status:
            transition_run_status(runtime_context, status)
            runtime_context.emit(event_type, **payload)

        callback = runtime_context.checkpoint_callback
        if callback is None:
            return
        try:
            result = callback(runtime_context.checkpoint)
            if hasattr(result, "__await__"):
                await result
        except Exception:
            # 状态收口不能被二次持久化异常覆盖；RuntimeCompat 的 finally 还会再保存一次。
            logger.exception(
                "持久化 Agent run 终态失败: %s/%s",
                runtime_context.thread_id,
                runtime_context.run_id,
            )

    async def _persist_tool_progress(
        self,
        runtime_context: RunContext,
        messages: list[Message],
        pending_tool_calls: list[dict[str, Any]],
    ) -> None:
        """保存并发工具批次的阶段性进度，恢复时只重放尚未完成的调用。"""
        # 并发批次每完成一个工具就保存一次：恢复时 pending 里的才重放，
        # completed_indices 里的工具不会重复产生副作用。
        state = {
            **runtime_context.checkpoint,
            "messages": [message.to_dict() for message in messages],
            "phase": "execute_tools" if pending_tool_calls else "model",
            "pending_tool_calls": pending_tool_calls,
        }
        if not pending_tool_calls:
            state["next_iteration"] = int(state.get("iteration", 0)) + 1
        runtime_context.checkpoint = state
        callback = runtime_context.checkpoint_callback
        if callback is not None:
            result = callback(state)
            if hasattr(result, "__await__"):
                await result
        if self._checkpointer is not None:
            await self._checkpointer.save(
                runtime_context.thread_id,
                {**state, "run_context": runtime_context.to_dict()},
                metadata={"iteration": int(state.get("iteration", 0)), "phase": state["phase"]},
            )

    # ──────────────────────────────────────────────
    # 时间旅行接口
    # ──────────────────────────────────────────────

    async def get_checkpoint_history(self, thread_id: str | None = None) -> list[dict[str, Any]]:
        """返回指定 thread 的 checkpoint 版本列表（需要 checkpointer）。

        checkpoint 保存使用的是每次运行传入的 ``thread_id``；当运行时会话与构造
        Agent 时的默认会话不同（例如经由 AgentRuntime 运行），必须显式传入。
        """
        if not self._checkpointer:
            return []
        list_versions = getattr(self._checkpointer, "list_versions", None)
        if list_versions is None:
            # 内存和文件快照只有当前状态，没有时间旅行版本列表。
            return []
        loader = cast(
            Callable[[str], Awaitable[list[dict[str, Any]]]],
            list_versions,
        )
        return await loader(thread_id or self._thread_id)

    async def rollback_to(self, version_id: str, *, thread_id: str | None = None) -> bool:
        """回滚指定 thread 的 checkpoint 版本（需要 checkpointer）。"""
        if not self._checkpointer:
            return False
        rollback = getattr(self._checkpointer, "rollback", None)
        if rollback is None:
            return False
        rollback_version = cast(
            Callable[[str, str], Awaitable[bool]],
            rollback,
        )
        return await rollback_version(thread_id or self._thread_id, version_id)
