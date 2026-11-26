"""与业务无关的存档归属、目录和检索契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class SpillScope:
    """由宿主绑定的访问范围，不作为模型工具参数暴露。"""

    tenant_id: str = ""
    user_id: str = ""
    thread_id: str = ""


@dataclass(frozen=True)
class SpillMetadata:
    """宿主提供的发现线索，内核不解释标签的业务含义。"""

    entity_types: tuple[str, ...] = ()
    topics: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    summary: str = ""


class SpillArchiveStore(Protocol):
    """同一访问范围内的原文、目录、文本和实体键查询。"""

    def put(self, content: str, *, source: str = "", query: str = "", call_id: str = "") -> str | None: ...

    def get(self, spill_id: str) -> str | None: ...

    def list_archives(self, *, offset: int = 0, limit: int = 5) -> dict[str, Any]: ...

    def search_archives(
        self,
        *,
        query: str = "",
        entity_key: str = "",
        offset: int = 0,
        limit: int = 5,
        entity_type: str = "",
        topic: str = "",
        alias: str = "",
        source: str = "",
    ) -> dict[str, Any]: ...
