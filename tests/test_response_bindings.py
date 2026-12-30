import sqlite3
from pathlib import Path

from codex_api_service.response_bindings import ResponseBindingStore, reasoning_keys


def test_response_binding_survives_restart_without_storing_raw_id(tmp_path: Path) -> None:
    """验证响应链绑定可持久化，数据库不保存原始 response ID。"""
    path = tmp_path / "state.sqlite3"
    store = ResponseBindingStore(path, ttl_seconds=60, clock=lambda: 100)
    store.bind("resp_sensitive", "account-a")
    store.close()

    reopened = ResponseBindingStore(path, ttl_seconds=60, clock=lambda: 120)
    assert reopened.lookup("resp_sensitive") == "account-a"
    reopened.close()

    connection = sqlite3.connect(path)
    rows = connection.execute("SELECT response_hash FROM response_bindings").fetchall()
    connection.close()
    assert rows and rows[0][0] != "resp_sensitive"


def test_expired_response_binding_is_removed(tmp_path: Path) -> None:
    """验证过期响应链不会继续绑定旧账号。"""
    now = [100.0]
    store = ResponseBindingStore(tmp_path / "state.sqlite3", ttl_seconds=10, clock=lambda: now[0])
    store.bind("resp_old", "account-a")
    now[0] = 111

    assert store.lookup("resp_old") is None
    assert store.cleanup() == 0
    store.close()


def test_reasoning_bindings_survive_restart_without_plaintext(tmp_path: Path) -> None:
    """重启后可以分别按推理 ID 和密文定位原账号，原值均不落库。"""
    path = tmp_path / "state.sqlite3"
    item = {"type": "reasoning", "id": "rs_sensitive", "encrypted_content": "opaque_value"}
    store = ResponseBindingStore(path, ttl_seconds=60, clock=lambda: 100)
    store.bind("resp_original", "a", item_keys=reasoning_keys([item, item]))
    store.close()
    for value in (b"rs_sensitive", b"opaque_value", b"resp_original"):
        assert value not in path.read_bytes()

    now = [120.0]
    store = ResponseBindingStore(path, ttl_seconds=60, clock=lambda: now[0])
    try:
        assert store.lookup("resp_original") == "a"
        assert store.lookup("rs_sensitive") is None
        for field in ("id", "encrypted_content"):
            assert store.lookup_reasoning(reasoning_keys([{"type": "reasoning", field: item[field]}])) == {"a"}
        # 另一个账号出现相同标识也不能覆盖旧绑定。到期后只有仍然有效的归属参与判断。
        keys = reasoning_keys([item])
        store.bind(None, "b", item_keys=keys)
        assert store.lookup_reasoning(keys) == {"a", "b"}
        now[0] = 160
        assert store.lookup_reasoning(keys) == {"b"}
        assert store.cleanup() == 3
        now[0] = 180
        assert not store.lookup_reasoning(keys)
        assert store.cleanup() == 2
    finally:
        store.close()


def test_reasoning_keys_are_scoped_and_batched(tmp_path: Path) -> None:
    """忽略消息、工具调用和无效字段，长对话分批查询仍能检测全部归属。"""
    assert not reasoning_keys([
        None, "rs_1", {"type": "message", "id": "rs_2", "encrypted_content": "text"},
        {"type": "function_call", "id": "rs_3"}, {"type": "item_reference", "id": "rs_4"},
        {"type": "reasoning", "id": "msg_5", "encrypted_content": " "},
    ])
    store = ResponseBindingStore(tmp_path / "state.sqlite3")
    try:
        keys = reasoning_keys([{"type": "reasoning", "id": f"rs_{i}"} for i in range(1200)])
        assert len(keys) == 1200
        store.bind(None, "a", item_keys=keys)
        other = reasoning_keys([{"type": "reasoning", "id": "rs_extra"}])
        store.bind(None, "b", item_keys=other)
        assert store.lookup_reasoning(keys | other) == {"a", "b"}
    finally:
        store.close()


def test_continuation_route_links_identifiers_across_restarts_and_expires(tmp_path: Path) -> None:
    """回放时先只带 ID，再只带密文或响应 ID，跨重启也应命中同一条接续记录。"""
    path = tmp_path / "state.sqlite3"
    now = [100.0]
    item = {"type": "reasoning", "id": "rs_first_private", "encrypted_content": "opaque_private"}
    by_id = reasoning_keys([{"type": "reasoning", "id": item["id"]}])
    by_content = reasoning_keys([{"type": "reasoning", "encrypted_content": item["encrypted_content"]}])
    store = ResponseBindingStore(path, ttl_seconds=30, clock=lambda: now[0])
    store.bind("resp_a", "a", item_keys=reasoning_keys([item]))
    store.bind("resp_b", "b", context=store.resolve(None, by_id))
    store.close()

    reopened = ResponseBindingStore(path, ttl_seconds=30, clock=lambda: now[0])
    try:
        assert reopened.resolve("resp_a", set()).account_key == "b"
        assert reopened.resolve(None, by_content).account_key == "b"
        assert reopened.resolve("resp_b", by_content | by_id).account_key == "b"
        assert reopened.lookup("resp_a") == "a"
        reopened.bind("resp_c", "c", context=reopened.resolve("resp_b", set()))
        assert reopened.resolve(None, by_id).account_key == "c"
        now[0] = 130
        assert reopened.cleanup() == 8
        assert not reopened.lookup_reasoning(by_id | by_content)
    finally:
        reopened.close()
    assert all(value not in path.read_bytes() for value in (b"rs_first_private", b"opaque_private", b"resp_a"))


def test_binding_schema_upgrades_existing_records(tmp_path: Path) -> None:
    """旧表没有输出分组信息时仍能安全查找和接续，迁移可重复执行。"""
    path = tmp_path / "state.sqlite3"
    keys = reasoning_keys([{"type": "reasoning", "id": "rs_legacy"}])
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE reasoning_bindings (item_hash TEXT NOT NULL, account_key TEXT NOT NULL, "
                   "expires_at REAL NOT NULL, PRIMARY KEY (item_hash, account_key)) WITHOUT ROWID")
        db.execute("INSERT INTO reasoning_bindings VALUES (?, 'a', 500)", (next(iter(keys)),))
    db.close()
    store = ResponseBindingStore(path, clock=lambda: 100)
    try:
        assert store.lookup_reasoning(keys) == {"a"}
        store.bind("resp_migrated", "b", context=store.resolve(None, keys))
        assert store.resolve(None, keys).account_key == "b"
    finally:
        store.close()


def test_rebuilt_route_survives_restart_without_claiming_original_ownership(tmp_path: Path) -> None:
    """重建只记录接续关系，重启、换号后仍过滤旧项，过期后重新要求可见历史。"""
    path = tmp_path / "state.sqlite3"
    now = [100.0]
    old = reasoning_keys([{"type": "reasoning", "id": "rs_missing", "encrypted_content": "opaque_missing"}])
    other = reasoning_keys([{"type": "reasoning", "id": "rs_other"}])
    store = ResponseBindingStore(path, ttl_seconds=30, clock=lambda: now[0])
    store.bind("resp_new", "a", item_keys=other, context=store.resolve("resp_missing", old))
    store.close()

    reopened = ResponseBindingStore(path, ttl_seconds=30, clock=lambda: now[0])
    try:
        assert reopened.lookup("resp_missing") is None and not reopened.lookup_reasoning(old)
        assert reopened.resolve("resp_missing", set()).needs_replay(set())
        for key in old:
            assert reopened.resolve(None, {key}).account_key == "a"
        context = reopened.resolve("resp_new", old | other)
        assert context.needs_replay(old | other)
        assert not reopened.resolve("resp_new", other).needs_replay(other)
        reopened.bind("resp_final", "b", context=context)
        assert reopened.resolve("resp_missing", old).account_key == "b"
        assert reopened.lookup_reasoning(other) == {"a"}
        now[0] = 130
        assert reopened.resolve("resp_missing", old).account_key is None
    finally:
        reopened.close()
    assert all(raw not in path.read_bytes() for raw in (b"rs_missing", b"opaque_missing", b"resp_missing"))


def test_failed_write_evidence_is_temporary_and_never_routes(tmp_path: Path) -> None:
    """写入故障证据只保留在内存中，成功补写、超时或重启后不再报告。"""
    from codex_api_service.binding_diagnostics import BindingDiagnostics

    path = tmp_path / "state.sqlite3"
    now = [100.0]
    store = ResponseBindingStore(path, ttl_seconds=30, clock=lambda: now[0])
    keys = reasoning_keys([{"type": "reasoning", "id": "rs_failed"}])
    info = BindingDiagnostics()
    store.note_failed_write("resp_failed", keys)
    assert store.resolve("resp_failed", keys, info).account_key is None
    assert info.previous == "write_failed" and info.failed_keys == 1
    store.bind("resp_failed", "a", item_keys=keys)
    assert store.resolve("resp_failed", keys, info).account_key == "a"
    assert info.previous == "hit" and info.failed_keys == 0
    store.note_failed_write("resp_lost", set())
    now[0] += 30
    store.resolve("resp_lost", set(), info)
    assert info.previous == "missing"
    store.note_failed_write("resp_other", set())
    store.close()
    reopened = ResponseBindingStore(path, clock=lambda: now[0])
    try:
        reopened.resolve("resp_other", set(), info)
        assert info.previous == "missing"
    finally:
        reopened.close()
