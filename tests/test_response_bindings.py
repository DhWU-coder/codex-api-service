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


def test_failed_write_survives_restart_for_15_days_without_routing(tmp_path: Path) -> None:
    """保留失败的原始时间，读取、关联及重启都不延长有效期，正常绑定仍为 30 天。"""
    from codex_api_service.binding_diagnostics import BindingDiagnostics

    path = tmp_path / "state.sqlite3"
    now = [100.0]
    store = ResponseBindingStore(path, clock=lambda: now[0])
    keys = reasoning_keys([{"type": "reasoning", "id": "rs_failed", "encrypted_content": "opaque_sensitive"}])
    store.bind("resp_ok", "a")
    assert store.note_failed_write("resp_failed", keys, log_id="req_origin", account_key="a", reason="locked")
    store.close()

    now[0] += 15 * 86400 - 1
    info = BindingDiagnostics()
    reopened = ResponseBindingStore(path, clock=lambda: now[0])
    assert reopened.resolve("resp_failed", keys, info, log_id="req_replay").account_key is None
    assert info.previous == "write_failed" and info.failed_keys == 2
    assert not reopened.lookup_reasoning(keys) and reopened.lookup("resp_failed") is None
    failures = reopened.failures.related("req_replay", now[0])
    assert len(failures) == 1 and failures[0].log_id == "req_origin"
    assert failures[0].failed_at == 100 and failures[0].account_key == "a" and failures[0].reason == "locked"
    now[0] += 1
    reopened.resolve("resp_failed", keys, info)
    assert info.previous == "missing" and info.failed_keys == 0
    assert reopened.lookup("resp_ok") == "a"
    assert not reopened.failures.related("req_replay", now[0])
    reopened.close()

    # 即使后台清理尚未来得及执行，启动时也会移除已到期的关联记录。
    again = ResponseBindingStore(path, clock=lambda: now[0])
    again.close()
    evidence_path = tmp_path / "binding_failures.sqlite3"
    with sqlite3.connect(evidence_path) as db:
        assert db.execute("SELECT COUNT(*) FROM failures").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM matches").fetchone() == (0,)
    for value in (b"resp_failed", b"rs_failed", b"opaque_sensitive"):
        assert value not in evidence_path.read_bytes()


def test_failed_output_cleanup_is_scoped_and_persistent(tmp_path: Path) -> None:
    """补写一条标识只清除这一条。删除账号还会清理关联，不影响其他账号。"""
    from codex_api_service.binding_diagnostics import BindingDiagnostics

    path = tmp_path / "state.sqlite3"
    store = ResponseBindingStore(path)
    keys = reasoning_keys([{"type": "reasoning", "id": "rs_failed"}])
    info = BindingDiagnostics()
    for account in ("a", "b"):
        store.note_failed_write(f"resp_{account}", keys if account == "a" else set(),
                                log_id=f"req_{account}", account_key=account, reason="io")
    store.resolve("resp_b", keys, info, log_id="req_both")
    assert len(store.failures.related("req_both", store.clock())) == 2
    store.bind("resp_a", "a")
    store.resolve("resp_a", keys, info)
    assert info.previous == "hit" and info.failed_keys == 1
    store.bind(None, "a", item_keys=keys)
    store.close()

    reopened = ResponseBindingStore(path)
    reopened.resolve("resp_a", keys, info)
    assert info.previous == "hit" and info.matched == 1 and info.failed_keys == 0
    assert [f.log_id for f in reopened.failures.related("req_both", reopened.clock())] == ["req_b"]
    reopened.failures.delete_account("b")
    assert not reopened.failures.related("req_both", reopened.clock())
    reopened.resolve("resp_b", set(), info)
    assert info.previous == "missing"
    reopened.close()


def test_diagnostic_db_failure_uses_memory_then_recovers(tmp_path: Path) -> None:
    """模拟诊断库锁定，仍可定位失败和原请求，恢复后补存保留最初的时间。"""
    from codex_api_service.binding_diagnostics import BindingDiagnostics

    now = [100.0]
    path = tmp_path / "state.sqlite3"
    store = ResponseBindingStore(path, clock=lambda: now[0])
    info = BindingDiagnostics()
    with sqlite3.connect(tmp_path / "binding_failures.sqlite3") as lock:
        lock.execute("BEGIN EXCLUSIVE")
        assert not store.note_failed_write("resp_old", set(), log_id="req_old", account_key="a", reason="io")
        assert store.resolve("resp_old", set(), info, log_id="req_retry").account_key is None
        assert info.previous == "write_failed"
        assert store.failures.related("req_retry", now[0])[0].log_id == "req_old"
        # 诊断库不可用不应使正常的绑定提交失败。
        store.bind("resp_new", "b")
        assert store.lookup("resp_new") == "b"
    now[0] += 61
    store.failures.cleanup(now[0])
    store.close()
    reopened = ResponseBindingStore(path, clock=lambda: now[0])
    assert reopened.failures.related("req_retry", now[0])[0].failed_at == 100
    reopened.resolve("resp_old", set(), info)
    assert info.previous == "write_failed"
    reopened.close()


def test_failed_evidence_cleanup_retries_before_next_lookup(tmp_path: Path) -> None:
    """清理期间诊断库被锁定，恢复后不得把已补写和已删除账号的记录重新展示。"""
    store = ResponseBindingStore(tmp_path / "state.sqlite3")
    keys = reasoning_keys([{"type": "reasoning", "id": "rs_previous"}])
    store.note_failed_write(None, keys, log_id="req_a", account_key="a", reason="other")
    store.note_failed_write("resp_b", set(), log_id="req_b", account_key="b", reason="locked")
    store.resolve("resp_b", keys, log_id="req_history")
    assert len(store.failures.related("req_history", store.clock())) == 2
    with sqlite3.connect(store.failures.path) as lock:
        lock.execute("BEGIN IMMEDIATE")
        store.bind(None, "a", item_keys=keys)
        store.failures.delete_account("b")
    assert not store.failures.related("req_history", store.clock())
    store.close()


def test_shutdown_retries_failed_evidence_and_keeps_only_latest_source(tmp_path: Path) -> None:
    """服务正常退出时尝试补存，重复失败后旧关联不能指向新请求。"""
    path = tmp_path / "state.sqlite3"
    store = ResponseBindingStore(path)
    store.note_failed_write("resp_repeat", set(), log_id="req_1", account_key="a", reason="locked")
    store.resolve("resp_repeat", set(), log_id="req_first")
    with sqlite3.connect(store.failures.path) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        assert not store.note_failed_write("resp_repeat", set(), log_id="req_2", account_key="a", reason="full")
        store.resolve("resp_repeat", set(), log_id="req_latest")
    store.close()
    reopened = ResponseBindingStore(path)
    assert not reopened.failures.related("req_first", reopened.clock())
    found = reopened.failures.related("req_latest", reopened.clock())
    assert len(found) == 1 and found[0].log_id == "req_2" and found[0].reason == "full"
    reopened.close()
