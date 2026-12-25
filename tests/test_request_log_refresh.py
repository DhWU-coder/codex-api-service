"""验证自动刷新仅处理新增日志，并在历史失效时回退到完整范围。"""

from datetime import UTC, datetime
import json

from codex_api_service.request_log import RequestLogStore


def append(store, request_id):
    """模拟同一个请求先写用量日志，再写请求元数据。"""
    usage = {"input": 12, "output": 3, "total": 15}
    with store.usage_path.open("a", encoding="utf-8") as stream:
        event = {"timestamp": datetime.now(UTC).isoformat(), "request_id": request_id, "usage": usage}
        print(json.dumps(event), file=stream)
    return store.record(method="POST", path="/v1/responses", model="test", status_code=200,
                        duration_ms=12, request_id=request_id, usage=usage, account_key="account")


def test_incremental_refresh_reuses_history_and_deduplicates_usage(tmp_path, monkeypatch):
    """从空文件开始，正常追加不重扫历史，日志、看板和按账号统计读取同一批数据。"""
    store = RequestLogStore(path=tmp_path / "requests", usage_path=tmp_path / "usage")
    initial = store.page(limit="all")
    assert initial["items"] == [] and not initial["delta"]

    def unexpected_scan():
        raise AssertionError("正常追加不应重新读取完整历史")

    monkeypatch.setattr(store, "_read_persisted_entries", unexpected_scan)
    first = append(store, "one")
    assert store.account_entries() == [first]
    page = store.page(limit="all", cursor=initial["cursor"])
    assert page["items"] == [first.to_dict()] and page["delta"]
    assert store.page(limit="all", cursor=page["cursor"])["items"] == []
    second = append(store, "two")
    assert store.list_recent(limit="all") == [second.to_dict(), first.to_dict()]
    assert store.page(limit="all", cursor=page["cursor"])["items"] == [second.to_dict()]
    assert store.page(limit=1, cursor=page["cursor"])["delta"] is False
    assert store.page(limit=1)["items"] == [second.to_dict()]


def test_history_change_invalidates_cursors(tmp_path):
    """过期游标、乱序追加、日志轮换和截断都不能被当作头部新增。"""
    path = tmp_path / "requests"
    store = RequestLogStore(path=path, usage_path=tmp_path / "usage")
    item = append(store, "original").to_dict()
    cursor = store.page(limit=100)["cursor"]
    for invalid in ("broken", cursor + "9", cursor + "-1", cursor + "1" * 5000):
        assert not store.page(limit=100, cursor=invalid)["delta"]
    with path.open("a") as file:
        print(json.dumps({**item, "timestamp": "2020-01-01T00:00:00Z", "id": "older"}), file=file)
    changed = store.page(limit=100, cursor=cursor)
    assert not changed["delta"] and changed["items"][-1]["id"] == "older"
    path.rename(tmp_path / "archived")
    path.write_text(json.dumps({**item, "id": "replacement"}) + "\n")
    replaced = store.page(limit=100, cursor=changed["cursor"])
    assert not replaced["delta"] and replaced["items"][0]["id"] == "replacement"
    path.write_text("")
    truncated = store.page(limit=100, cursor=replaced["cursor"])
    assert not truncated["delta"] and truncated["items"][0]["path"] == "/usage/history"


def test_late_request_supersedes_imported_usage(tmp_path):
    """两次落盘之间发生读取时，正式记录到达后移除旧用量占位行。"""
    usage = tmp_path / "usage"
    store = RequestLogStore(path=tmp_path / "requests", usage_path=usage)
    usage.write_text(json.dumps({"timestamp": "2020-01-01T00:00:00Z", "request_id": "one",
                                 "usage": {"total": 3, "input": 2, "output": 1}}) + "\n")
    before = store.page(limit="all")
    assert before["items"][0]["path"] == "/usage/history"
    entry = store.record(method="POST", path="/v1/responses", model="test", status_code=200,
                         duration_ms=12, request_id="one")
    after = store.page(limit="all", cursor=before["cursor"])
    assert not after["delta"] and after["items"] == [entry.to_dict()]
