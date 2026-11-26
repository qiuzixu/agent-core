"""通用存档发现、受限回读、归属隔离与压缩接线验证。"""

import asyncio
import json

import pytest

from agent_core.compaction.pruner import PruneConfig, prune_tool_results
from agent_core.compaction.spill import SpillStore
from agent_core.compaction.spill_middleware import SpillRetrievalMiddleware
from agent_core.compaction.spill_tool import MAX_TOOL_CHARS, build_spill_tool
from agent_core.middleware.base import MiddlewareContext
from agent_core.ports.spill import SpillArchiveStore, SpillMetadata, SpillScope
from agent_core.protocol.messages import assistant_message, tool_message, user_message


def _keys(content: str) -> list[str]:
    """测试宿主提供实体投影，内核不理解字段业务含义。"""
    return [item["id"] for item in json.loads(content)["records"]]


def _payload(key: str, value: str = "内容") -> str:
    return json.dumps({"records": [{"id": key, "value": value}]}, ensure_ascii=False)


def test_directory_and_exact_index_keep_multiple_snapshots() -> None:
    store = SpillStore(entity_key_extractor=_keys)
    contract: SpillArchiveStore = store
    first = contract.put(_payload("E-001"), source="lookup", query='{"name":"对象"}', call_id="c1")
    other = contract.put(_payload("E-0012"))
    second = contract.put(_payload("E-001", "更新"))
    hits = contract.search_archives(entity_key="E-001")
    assert [item["spill_id"] for item in hits["matches"]] == [second, first]
    assert other not in [item["spill_id"] for item in hits["matches"]]
    directory = contract.list_archives(offset=2, limit=1)
    entry = directory["archives"][0]
    assert entry["spill_id"] == first
    assert entry["source"] == "lookup" and entry["call_id"] == "c1"
    assert entry["created_at"] and entry["query"] == '{"name":"对象"}'
    assert directory["next_offset"] is None
    assert contract.get(str(first) + "4") is None


@pytest.mark.parametrize(
    "foreign",
    [
        SpillScope("other", "u", "t"),
        SpillScope("tenant", "other", "t"),
        SpillScope("tenant", "u", "other"),
        SpillScope(),
    ],
)
def test_all_read_paths_deny_foreign_scope(foreign: SpillScope) -> None:
    store = SpillStore(entity_key_extractor=_keys)
    with store.bind(SpillScope("tenant", "u", "t")):
        identifier = store.put(_payload("E-001"))
    assert identifier is not None
    with store.bind(foreign):
        assert store.get(identifier) is None
        assert store.list_archives()["total"] == 0
        assert store.search_archives(query="E-001")["total"] == 0
        assert store.search_archives(entity_key="E-001")["total"] == 0


async def test_concurrent_scope_binding_and_exception_cleanup() -> None:
    store = SpillStore()

    async def worker(thread: str) -> None:
        with store.bind(SpillScope("tenant", "u", thread)):
            identifier = store.put(thread)
            await asyncio.sleep(0)
            assert store.list_archives()["total"] == 1
            assert store.get(str(identifier)) == thread

    await asyncio.gather(worker("a"), worker("b"))
    assert store.list_archives()["total"] == 0
    with pytest.raises(RuntimeError), store.bind(SpillScope("tenant", "u", "a")):
        raise RuntimeError("验证异常后清理归属")
    assert store.list_archives()["total"] == 0


def test_lru_and_clear_remove_directory_and_index() -> None:
    store = SpillStore(max_entries=2, entity_key_extractor=_keys)
    first = store.put(_payload("E-001"))
    second = store.put(_payload("E-002"))
    assert first and second
    store.get(first)
    store.put(_payload("E-003"))
    assert store.get(second) is None
    assert store.search_archives(entity_key="E-002")["total"] == 0
    assert store.list_archives()["total"] == 2
    store.clear()
    assert store.list_archives()["total"] == 0
    assert store.search_archives(entity_key="E-001")["total"] == 0


async def test_discovery_without_original_marker_and_bounded_single_line_read() -> None:
    store = SpillStore(entity_key_extractor=_keys)
    content = _payload("E-001", "甲" * 50000 + "定位内容" + "乙" * 50000)
    identifier = store.put(content, source="lookup")
    tools = {item["name"]: item["func"] for item in build_spill_tool(store)}
    # 调用方不持有原始标记，先通过精确实体键发现存档。
    found = json.loads(await tools["search_spill_archives"](entity_key="E-001"))
    assert found["matches"][0]["spill_id"] == identifier
    result = await tools["read_spilled_content"](spill_id=identifier, search="定位内容", limit=1000000)
    assert "定位内容" in result and len(result) <= MAX_TOOL_CHARS
    assert "offset=" in result


async def test_directory_search_and_tool_parameters_are_bounded() -> None:
    store = SpillStore(entity_key_extractor=_keys)
    for index in range(30):
        store.put(_payload(f"E-{index:03}", "内容" * 1000), query="查询" * 500)
    definitions = build_spill_tool(store)
    tools = {item["name"]: item["func"] for item in definitions}
    for item in definitions:
        assert not {"tenant_id", "user_id", "thread_id", "scope"} & item["parameters"]["properties"].keys()
    for name, arguments in [
        ("list_spill_archives", {"limit": 100000}),
        ("search_spill_archives", {"query": "内容", "limit": 100000}),
    ]:
        text = await tools[name](**arguments)
        result = json.loads(text)
        assert len(text) <= MAX_TOOL_CHARS
        assert result["total"] == 30 and result["next_offset"] > 0
    empty = json.loads(await tools["search_spill_archives"]())
    assert empty["error"]


async def test_middleware_preserves_tool_pairs_and_rebuilds_directory() -> None:
    store = SpillStore(entity_key_extractor=_keys)
    call = {"id": "c1", "name": "lookup", "args": {"query": "对象"}}
    assistant = assistant_message("", tool_calls=[call])
    result = tool_message(_payload("E-001", "内容" * 5000), tool_call_id="c1", name="lookup")
    context = MiddlewareContext(messages=[user_message("查询对象"), assistant, result])
    middleware = SpillRetrievalMiddleware(store)
    await middleware.before_model(context)
    assert len(store) == 1
    shortened = context.messages[-1]
    assert shortened.tool_call_id == "c1"
    assert context.messages[-2] == assistant
    assert len(shortened.content) < len(result.content)
    metadata = store.list_archives()["archives"][0]
    assert metadata["source"] == "lookup" and metadata["query"] == '{"query": "对象"}'
    # 旧消息全部不再进入上下文，目录仍可通过同一存储重新生成。
    context.messages = [user_message("查询对象详情")]
    await middleware.before_model(context)
    assert "list_spill_archives" in context.messages[0].content
    await middleware.before_model(context)
    assert sum(item.name == "spill_directory" for item in context.messages) == 1


def test_readback_results_do_not_recursively_create_archives() -> None:
    store = SpillStore()
    message = tool_message("原文" * 5000, tool_call_id="c1", name="read_spilled_content")
    _, changed = prune_tool_results([message], config=PruneConfig(), spill_store=store)
    assert changed == 0 and len(store) == 0


async def test_escaped_metadata_does_not_break_size_or_pagination() -> None:
    """JSON 转义放大的目录仍有有效记录和可前进的偏移。"""
    store = SpillStore(entity_key_extractor=lambda _: ["\x00" * 240 + str(i) for i in range(8)])
    store.put("\x00" * 200, source="\x00" * 128, query="\x00" * 512, call_id="\x00" * 128)
    definitions = {item["name"]: item["func"] for item in build_spill_tool(store)}
    for name, arguments in [
        ("list_spill_archives", {}),
        ("search_spill_archives", {"query": "\x00"}),
    ]:
        text = await definitions[name](**arguments)
        assert len(text) <= MAX_TOOL_CHARS
        result = json.loads(text)
        items = result.get("archives", result.get("matches"))
        assert len(items) == 1 and result["next_offset"] is None


def test_metadata_only_discovery_and_intersecting_filters() -> None:
    """不依赖正文出现主题词，多个筛选仍取交集并保留快照分页。"""
    store = SpillStore(
        metadata_extractor=lambda *_: SpillMetadata(
            entity_types=("设备",),
            topics=("维护",),
            aliases=("设备甲", "Device A"),
            summary="设备维护记录",
        )
    )
    first = store.put('{"value":1}', source="lookup", query='{"area":"南区"}')
    store.put('{"value":2}', source="other")
    newest = store.put('{"value":3}', source="lookup")
    found = store.search_archives(
        entity_type="设备", topic="维护", alias="device a", source="LOOKUP", limit=1
    )
    assert found["total"] == 2 and found["next_offset"] == 1
    assert found["matches"][0]["spill_id"] == newest
    assert store.search_archives(source="lookup", offset=1)["matches"][0]["spill_id"] == first
    match = store.search_archives(query="设备甲")["matches"][0]
    assert match["match_fields"] == ["aliases"]
    assert match["snippet_offset"] == 0 and "设备甲" not in match["snippet"]
    assert store.search_archives(query="南区")["matches"][0]["spill_id"] == first
    assert store.search_archives(entity_type="设备", topic="未知主题")["total"] == 0
    assert store.search_archives(alias="Device")["total"] == 0
    assert store.search_archives(query="Device")["total"] == 3


def test_discovery_metadata_cannot_escape_scope_or_eviction() -> None:
    """主题命中也必须遵守归属和存档生命周期。"""
    store = SpillStore(max_entries=1, metadata_extractor=lambda *_: SpillMetadata(topics=("维护",)))
    with store.bind(SpillScope("t", "u", "one")):
        first = store.put("原文")
        assert store.search_archives(topic="维护")["total"] == 1
    for scope in (
        SpillScope("other", "u", "one"),
        SpillScope("t", "other", "one"),
        SpillScope("t", "u", "two"),
    ):
        with store.bind(scope):
            assert store.search_archives(topic="维护")["total"] == 0
            assert store.search_archives(query="维护")["total"] == 0
    store.put("替换原文")
    with store.bind(SpillScope("t", "u", "one")):
        assert store.get(str(first)) is None
        assert store.search_archives(topic="维护")["total"] == 0
    store.clear()
    assert store.search_archives(query="维护")["total"] == 0


async def test_metadata_limits_escaped_output_and_projection_failure() -> None:
    """过大标签和转义输出受限，投影异常仍保存原文。"""

    def project(*_: str) -> SpillMetadata:
        return SpillMetadata(
            entity_types=tuple("\x00" * 200 + str(i) for i in range(20)),
            topics=tuple(str(i) + "\x00" * 200 for i in range(40)),
            aliases=tuple(str(i) + "\x00" * 200 for i in range(50)),
            summary="\x00" * 10000,
        )

    store = SpillStore(metadata_extractor=project)
    store.put("\x00" * 1000, source="\x00" * 128, query="\x00" * 512)
    for tool in build_spill_tool(store)[1:]:
        text = await tool["func"](**({"query": "\x00"} if tool["name"].startswith("search") else {}))
        assert len(text) <= MAX_TOOL_CHARS
        result = json.loads(text)
        assert result["total"] == 1 and result["next_offset"] is None
    item = store.list_archives()["archives"][0]
    assert len(item["summary"]) == 240 and len(item["topics"]) <= 16

    def broken(*_: str) -> SpillMetadata:
        raise RuntimeError("测试元数据生成失败")

    fallback = SpillStore(metadata_extractor=broken)
    identifier = fallback.put("仍可回读")
    assert fallback.get(str(identifier)) == "仍可回读"
    assert fallback.search_archives(query="仍可回读")["total"] == 1
    assert fallback.list_archives()["archives"][0]["summary"] == ""
