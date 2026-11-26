"""模型调用前瘦身工具结果，并重建可发现的存档目录。"""

from agent_core.compaction.pruner import PruneConfig, prune_tool_results
from agent_core.compaction.spill import SpillStore
from agent_core.compaction.spill_tool import spill_directory
from agent_core.middleware.base import Middleware, MiddlewareAction, MiddlewareContext, MiddlewareResult
from agent_core.protocol.messages import Message


class SpillRetrievalMiddleware(Middleware):
    """先生成受限模型视图，再交给上下文摘要中间件。"""

    priority = 19

    def __init__(self, store: SpillStore, *, prune_config: PruneConfig | None = None) -> None:
        self._store = store
        self._config = prune_config or PruneConfig()

    async def before_model(self, context: MiddlewareContext) -> MiddlewareResult:
        messages = [m for m in context.messages if m.name != "spill_directory"]
        messages, _ = prune_tool_results(messages, config=self._config, spill_store=self._store)
        directory = spill_directory(self._store)
        if directory:
            # 目录插在对话前面，不能插入尚未闭合的工具调用与结果之间。
            position = 0
            while position < len(messages) and messages[position].role == "system":
                position += 1
            messages.insert(position, Message(role="user", name="spill_directory", content=directory))
        if messages == context.messages:
            return MiddlewareResult(action=MiddlewareAction.CONTINUE)
        context.messages = messages
        return MiddlewareResult(action=MiddlewareAction.MODIFY, data={"messages": messages})
