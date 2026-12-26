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
