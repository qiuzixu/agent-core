"""验证持久存档的重启恢复、事务原子性、容量策略和访问隔离。"""

import asyncio
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_core.compaction.pruner import PruneConfig, prune_text, prune_tool_results
from agent_core.compaction.spill import SpillStore
from agent_core.compaction.spill_tool import build_spill_tool, spill_directory
from agent_core.ports.spill import SpillMetadata, SpillScope
from agent_core.protocol.messages import tool_message
from agent_core.storage.spill_sqlite import SqliteSpillStore


def _metadata(content: str, source: str, query: str) -> SpillMetadata:
    """使用通用标签验证重启后无需重新执行投影。"""
    return SpillMetadata(("对象",), ("状态",), ("一号",), "对象状态快照")


async def test_restart_preserves_content_directory_index_and_tools(tmp_path: Path) -> None:
    path = tmp_path / "spill.db"
    scope = SpillScope("tenant", "user", "thread")
    content = '{"id":"E-001","detail":"' + "内容" * 5000 + '"}'
    store = SqliteSpillStore(
        path, entity_key_extractor=lambda text: [json.loads(text)["id"]], metadata_extractor=_metadata,
    )
    with store.bind(scope):
        identifier = store.put(content, source="lookup", query="查询一号", call_id="call-1")
        original = store.list_archives()["archives"][0]
    assert identifier is not None
    # 新实例不注入投影器，依然能够使用已提交的全部发现线索。
    recovered = SqliteSpillStore(path)
    tools = {tool["name"]: tool["func"] for tool in build_spill_tool(recovered)}
    with recovered.bind(scope):
        assert recovered.get(identifier) == content
        assert recovered.get(identifier + "4") is None
        assert recovered.list_archives()["archives"][0] == original
        result = recovered.search_archives(entity_key="E-001", entity_type="对象", topic="状态", alias="一号")
        assert result["matches"][0]["spill_id"] == identifier
        found = json.loads(await tools["search_spill_archives"](query="状态"))
        assert found["matches"][0]["spill_id"] == identifier
        assert len(await tools["read_spilled_content"](identifier, limit=1000000)) <= 8192
    # 另一个进程通过同一文件与归属找回完整原文。
    script = (
        "import json, sys; from agent_core.storage.spill_sqlite import SqliteSpillStore; "
        "from agent_core.ports.spill import SpillScope; s=SqliteSpillStore(sys.argv[1]); "
        "scope=s.bind(SpillScope('tenant','user','thread')); scope.__enter__(); "
        "print(json.dumps(s.get(sys.argv[2])))"
    )
    process = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", script, str(path), identifier],
        capture_output=True, text=True, check=True, timeout=15,
    )
    assert json.loads(process.stdout) == content


@pytest.mark.parametrize("foreign", [
    SpillScope("other", "user", "thread"), SpillScope("tenant", "other", "thread"),
    SpillScope("tenant", "user", "other"), SpillScope(),
])
def test_reopened_store_enforces_scope_on_every_read(tmp_path: Path, foreign: SpillScope) -> None:
    path = tmp_path / "spill.db"
    store = SqliteSpillStore(path, entity_key_extractor=lambda text: ["E-001"])
    with store.bind(SpillScope("tenant", "user", "thread")):
        identifier = store.put("对象 E-001 的原文")
    assert identifier is not None
    other = SqliteSpillStore(path)
    with other.bind(foreign):
        assert other.get(identifier) is None
        assert other.list_archives()["total"] == 0
        assert other.search_archives(query="原文")["total"] == 0
        assert other.search_archives(entity_key="E-001")["total"] == 0


def test_capacity_rejection_keeps_old_references_and_raw_new_result(tmp_path: Path) -> None:
    path = tmp_path / "spill.db"
    store = SqliteSpillStore(path, max_entries=1, entity_key_extractor=lambda text: [text[:5]])
    first = store.put("E-001 原始快照")
    assert first is not None
    reopened = SqliteSpillStore(path, max_entries=1)
    content = "第二份原文" * 5000
    messages = [tool_message(content, tool_call_id="call-2", name="lookup")]
    pruned, count = prune_tool_results(messages, config=PruneConfig(), spill_store=reopened)
    assert count == 0 and pruned is messages
    assert len(reopened) == 1 and reopened.get(first) == "E-001 原始快照"
    assert reopened.search_archives(entity_key="E-001")["total"] == 1


def test_failed_index_write_rolls_back_content_and_never_returns_reference(tmp_path: Path) -> None:
    path = tmp_path / "spill.db"
    store = SqliteSpillStore(path, entity_key_extractor=lambda text: [text])
    first = store.put("E-001")
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TRIGGER fail_index BEFORE INSERT ON spill_entity_keys "
            "BEGIN SELECT RAISE(ABORT, '模拟索引保存失败'); END",
        )
    assert store.put("E-002") is None
    assert len(store) == 1 and store.get(str(first)) == "E-001"
    assert store.search_archives(entity_key="E-002")["total"] == 0
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM spill_entity_keys").fetchone()[0] == 1


def test_unwritable_location_does_not_truncate_original(tmp_path: Path) -> None:
    parent = tmp_path / "普通文件"
    parent.write_text("不能作为目录", encoding="utf-8")
    store = SqliteSpillStore(parent / "spill.db")
    content = "完整工具原文" * 5000
    assert prune_text(content, PruneConfig(), spill_store=store) == content
    assert not parent.is_dir()


def test_commit_failure_does_not_publish_reference_or_partial_record(tmp_path: Path) -> None:
    path = tmp_path / "spill.db"
    store = SqliteSpillStore(path, entity_key_extractor=lambda text: [text])
    first = store.put("E-001")
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE commit_guard (missing TEXT REFERENCES spill_archives(spill_id) "
            "DEFERRABLE INITIALLY DEFERRED)",
        )
        connection.execute(
            "CREATE TRIGGER fail_commit AFTER INSERT ON spill_entity_keys "
            "BEGIN INSERT INTO commit_guard VALUES ('missing'); END",
        )
    # 外键在事务提交时才失败，不能提前把未提交 ID 返回给调用方。
    assert store.put("E-002") is None
    assert len(store) == 1 and store.get(str(first)) == "E-001"
    assert store.search_archives(entity_key="E-002")["total"] == 0
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM commit_guard").fetchone()[0] == 0


def test_unavailable_database_skips_directory_without_hiding_storage_failure(tmp_path: Path) -> None:
    path = tmp_path / "spill.db"
    path.write_bytes(b"invalid sqlite")
    store = SqliteSpillStore(path)
    assert spill_directory(store) == ""
    with pytest.raises(OSError, match="存档数据库暂不可用"):
        store.get("spill-missing")
    content = "原文" * 5000
    assert prune_text(content, PruneConfig(), spill_store=store) == content


def test_sqlite_capacity_is_atomic_across_instances(tmp_path: Path) -> None:
    path = tmp_path / "spill.db"

    def save(number: int) -> str | None:
        store = SqliteSpillStore(path, max_entries=2)
        with store.bind(SpillScope("tenant", "user", "thread")):
            return store.put(f"快照 {number}")

    with ThreadPoolExecutor(max_workers=4) as executor:
        identifiers = list(executor.map(save, range(8)))
    successful = [identifier for identifier in identifiers if identifier]
    assert len(successful) == 2
    store = SqliteSpillStore(path)
    with store.bind(SpillScope("tenant", "user", "thread")):
        assert store.list_archives()["total"] == 2
        assert all(store.get(identifier) is not None for identifier in successful)


def test_unicode_nulls_pagination_exact_keys_and_explicit_clear(tmp_path: Path) -> None:
    store = SqliteSpillStore(tmp_path / "spill.db", entity_key_extractor=lambda text: [text[:5]])
    first = store.put("E-001\x00首行🙂\n尾行")
    second = store.put("E-002 引号 ' OR 1=1 --")
    assert first is not None and second is not None
    entry = store.list_archives(offset=1, limit=1)["archives"][0]
    assert entry["total_chars"] == len("E-001\x00首行🙂\n尾行")
    assert entry["preview"] == store.get(first)
    assert store.search_archives(entity_key="E-00")["total"] == 0
    assert store.search_archives(query="' OR 1=1 --")["matches"][0]["spill_id"] == second
    store.clear()
    assert len(store) == 0
    assert SqliteSpillStore(store._path).search_archives(entity_key="E-001")["total"] == 0


def test_raised_storage_error_preserves_complete_message(monkeypatch: pytest.MonkeyPatch) -> None:
    store = SpillStore()

    def fail(*args: object, **kwargs: object) -> str:
        raise RuntimeError("模拟存储故障")

    monkeypatch.setattr(store, "put", fail)
    content = "原文" * 5000
    assert prune_text(content, PruneConfig(), spill_store=store) == content


def test_replayed_tool_call_reuses_committed_reference_at_capacity(tmp_path: Path) -> None:
    store = SqliteSpillStore(tmp_path / "spill.db", max_entries=1)
    original = store.put("同一调用原文", source="lookup", query="查询", call_id="call-1")
    reopened = SqliteSpillStore(tmp_path / "spill.db", max_entries=1)
    assert reopened.put("同一调用原文", source="lookup", query="查询", call_id="call-1") == original
    assert reopened.put("同一调用的新原文", source="lookup", query="查询", call_id="call-1") is None
    assert len(reopened) == 1


async def test_tools_distinguish_unavailable_store_from_missing_archive(tmp_path: Path) -> None:
    path = tmp_path / "spill.db"
    path.write_bytes(b"invalid sqlite")
    tools = {item["name"]: item["func"] for item in build_spill_tool(SqliteSpillStore(path))}
    assert "暂不可用" in await tools["read_spilled_content"]("spill-missing")
    assert "暂不可用" in json.loads(await tools["list_spill_archives"]())["error"]
    assert "暂不可用" in json.loads(await tools["search_spill_archives"](query="原文"))["error"]
