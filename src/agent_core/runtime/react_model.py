"""ReAct 单轮模型调用及流式响应归并。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from agent_core.errors import ModelInvocationError
from agent_core.middleware import MiddlewareContext, MiddlewareManager
from agent_core.model import ModelAdapter, StreamChunk
from agent_core.protocol.messages import Message, assistant_message
from agent_core.protocol.runtime import RunContext


@dataclass(frozen=True)
class _LoopMode:
    """普通和流式路径的一轮模型调用策略。"""

    streaming: bool
    label: str
    invocation_failure: str

    @property
    def empty_final_error(self) -> str:
        """生成最终响应为空时的错误文案。"""
        return f"ReAct agent {self.label}最终响应为空，不能使用上一轮中间文本作为答案。"

    @property
    def missing_answer_error(self) -> str:
        """循环结束仍无有效回答时的错误文案。"""
        return f"ReAct agent {self.label}未能提取到有效回答。"

    def invocation_error(self, iteration: int, exc: Exception) -> ModelInvocationError:
        """构造模型调用异常并保留原有文案。"""
        return ModelInvocationError(f"ReAct agent 第 {iteration + 1} 轮{self.invocation_failure}：{exc}")


_RUN_MODE = _LoopMode(streaming=False, label="", invocation_failure=" LLM 调用失败")
_STREAM_MODE = _LoopMode(streaming=True, label="流式", invocation_failure="流式调用失败")


class ModelRoundRunner:
    """统一执行普通与流式模型调用，并处理异常重试。"""

    def __init__(
        self,
        llm: ModelAdapter,
        tool_definitions: list[dict[str, Any]],
        middleware_manager: MiddlewareManager,
    ) -> None:
        self._llm = llm
        self._tool_definitions = tool_definitions
        self._middleware_manager = middleware_manager

    async def run(
        self,
        mode: _LoopMode,
        messages: list[Message],
        iteration: int,
        ctx: MiddlewareContext,
        runtime_context: RunContext,
    ) -> AsyncIterator[Message | StreamChunk]:
        """按路径策略执行一轮模型调用。"""
        if mode.streaming:
            async for item in self._stream_round(mode, messages, iteration, ctx, runtime_context):
                yield item
        else:
            async for item in self._chat_round(mode, messages, iteration, ctx, runtime_context):
                yield item

    async def _chat_round(
        self,
        mode: _LoopMode,
        messages: list[Message],
        iteration: int,
        ctx: MiddlewareContext,
        runtime_context: RunContext,
    ) -> AsyncIterator[Message]:
        """普通路径调用模型，允许中间件决定重试。"""
        while True:
            try:
                yield await self._llm.chat(messages, tools=self._tool_definitions or None)
                return
            except Exception as exc:
                if await self._middleware_manager.handle_exception(exc, ctx):
                    runtime_context.emit("model_retry", iteration=iteration, error=str(exc))
                    continue
                raise mode.invocation_error(iteration, exc) from exc

    async def _stream_round(
        self,
        mode: _LoopMode,
        messages: list[Message],
        iteration: int,
        ctx: MiddlewareContext,
        runtime_context: RunContext,
    ) -> AsyncIterator[Message | StreamChunk]:
        """转发文本增量并按调用 ID 归并工具调用。"""
        text_parts: list[str] = []
        tool_calls_by_key: dict[str, dict[str, Any]] = {}
        while True:
            text_parts.clear()
            tool_calls_by_key.clear()
            try:
                async for chunk in self._llm.stream_chat(
                    messages,
                    tools=self._tool_definitions or None,
                ):
                    if chunk.text:
                        text_parts.append(chunk.text)
                        yield chunk
                    if chunk.is_tool_call and chunk.tool_calls:
                        for call_index, tool_call in enumerate(chunk.tool_calls):
                            key = str(tool_call.get("id") or f"index:{call_index}")
                            current = tool_calls_by_key.setdefault(key, {})
                            current.update(
                                {
                                    field: value
                                    for field, value in tool_call.items()
                                    if field != "args" and value is not None and value != ""
                                }
                            )
                            args = tool_call.get("args")
                            if isinstance(args, dict):
                                current_args = current.setdefault("args", {})
                                if isinstance(current_args, dict):
                                    current_args.update(args)
                                else:
                                    current["args"] = dict(args)
            except Exception as exc:
                if await self._middleware_manager.handle_exception(exc, ctx):
                    runtime_context.emit("model_retry", iteration=iteration, error=str(exc))
                    continue
                raise mode.invocation_error(iteration, exc) from exc
            break
        yield assistant_message("".join(text_parts), tool_calls=list(tool_calls_by_key.values()))
