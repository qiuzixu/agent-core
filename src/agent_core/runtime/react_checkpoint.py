"""ReAct checkpoint 消息的兼容解码。"""

from __future__ import annotations

import json
from typing import Any

from agent_core.protocol.messages import Message


def messages_from_checkpoint(state: dict[str, Any]) -> list[Message]:
    """从 checkpoint 恢复内部消息，兼容 OpenAI tool-call 格式。"""
    messages: list[Message] = []
    for item in state.get("messages", []):
        if not isinstance(item, dict):
            continue
        tool_calls: list[dict[str, Any]] = []
        for call in item.get("tool_calls", []) or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function", {})
            if isinstance(function, dict) and function:
                raw_args = function.get("arguments", "{}")
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    args = {}
                name = function.get("name", call.get("name", ""))
            else:
                args = call.get("args", {})
                name = call.get("name", "")
            tool_calls.append(
                {
                    "id": call.get("id", ""),
                    "type": "function",
                    "name": name,
                    "args": args if isinstance(args, dict) else {},
                }
            )
        messages.append(
            Message(
                role=item.get("role", "user"),
                content=str(item.get("content") or ""),
                name=item.get("name"),
                tool_call_id=item.get("tool_call_id"),
                tool_calls=tool_calls,
            )
        )
    return messages
