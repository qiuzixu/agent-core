"""存档默认实现的兼容入口，存储与索引实现在 storage 层。"""

from agent_core.storage.spill import InMemorySpillStore as SpillStore

__all__ = ["SpillStore"]
