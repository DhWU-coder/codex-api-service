"""按账号和重置时间验证实际日志的周期归属与估算口径。"""

from datetime import UTC, datetime
import json

from codex_api_service.request_log import RequestLogStore
from codex_api_service.request_quota import QuotaWindow, RequestQuota
from codex_api_service.request_statistics import request_statistics

START = 1_790_000_000
SHORT = START + 18000
WEEK = START + 604800


def window(minutes, end, remaining, estimate=None):
    """窗口名不决定时长，只有周额度时也可能是主窗口。"""
    return QuotaWindow(kind="primary", minutes=minutes, remaining_percent=remaining,
                       reset_at=end, estimate_pp=estimate)


def record(store, at, *windows, key="a", usage=True, status=200):
    """按指定时间构造响应头，模拟跨界、失败和历史记录。"""
    return store.record(
        method="POST", path="/v1/responses", model="test", status_code=status, duration_ms=1,
        account_key=key, account_alias="同名账号", quota=RequestQuota(observed_at=at, windows=windows) if windows else None,
        usage={"total": 100, "input": 90, "output": 10, "cached": 20, "reasoning": 3} if usage else None,
    )


def test_independent_cycles_and_accounts():
    """两个窗口各计一次，重置后不继承之前的估算，乱序完成按快照时间计算降幅。"""
    store = RequestLogStore()
    record(store, START + 100, window(300, SHORT, 80, 1.2), window(10080, WEEK, 58, 0.3))
    record(store, START, window(300, SHORT - 18, 100), window(10080, WEEK + 1, 60))
    record(store, SHORT, window(300, SHORT + 18000, 100), window(10080, WEEK, 55, 0.4))
    record(store, SHORT, window(10080, WEEK, 0), key="b", usage=False, status=429)
    record(store, SHORT, window(10080, WEEK, 0), key=None)
    accounts = {item["key"]: item["cycles"] for item in request_statistics(store, None)["accounts"]}
    assert set(accounts) == {"a", "b"}
    first, second, week = accounts["a"]
    assert first == {
        "minutes": 300, "start_at": START, "end_at": SHORT, "requests": 2, "successes": 2,
        "usage": {"total": 200, "input": 180, "output": 20, "cached": 40, "reasoning": 6},
        "reported": 2, "estimate_pp": 1.2, "estimated": 1, "observed_pp": 20,
    }
    assert second["requests"] == 1 and second["usage"]["total"] == 100
    assert second["estimate_pp"] is None and second["observed_pp"] is None
    assert week["requests"] == 3 and week["usage"]["total"] == 300
    assert week["estimate_pp"] == 0.7 and week["estimated"] == 2 and week["observed_pp"] == 5
    assert len(accounts["b"]) == 1
    assert accounts["b"][0]["successes"] == 0 and accounts["b"][0]["usage"] is None


def test_only_assign_known_intervals(tmp_path):
    """无快照的旧记录按半开区间归属，提前重置、周期间空档和无效时间都不重复统计。"""
    path = tmp_path / "requests.jsonl"
    store = RequestLogStore(path=path, max_entries=1)
    record(store, START, window(300, SHORT, 54))
    record(store, SHORT - 100, window(300, SHORT + 17900, 100))
    record(store, SHORT + 20000, window(300, SHORT + 38000, 100))
    # 模拟内存队列外的持久化历史。
    item = record(RequestLogStore(), START).to_dict()
    with path.open("a") as file:
        for at in [START - 1, START, SHORT - 100, SHORT + 17900, SHORT + 19999, None]:
            stamp = datetime.fromtimestamp(at, UTC).isoformat() if at else "bad-date"
            print(json.dumps({**item, "id": stamp, "timestamp": stamp}), file=file)
    cycles = request_statistics(store, None)["accounts"][0]["cycles"]
    assert [c["requests"] for c in cycles] == [2, 2, 1]
    assert cycles[0]["end_at"] == cycles[1]["start_at"] == SHORT - 100


def test_current_snapshot_only_supplements_observations(monkeypatch):
    """账号池快照可修正首个响应的偏移，但不凭空多算一次请求或补齐估算。"""
    monkeypatch.setattr("codex_api_service.request_statistics.time.time", lambda: START + 300)
    store = RequestLogStore()
    record(store, START - 17, window(300, SHORT - 18, 100))
    record(store, START, window(10080, WEEK, 80))
    account = {
        "key": "a", "alias": "新名称", "lastSuccessfulRefreshAt": START + 200,
        "usage": {"planType": "plus", "rateLimit": {"windows": [
            {"limitWindowSeconds": 18000, "resetAt": SHORT, "remainingPercent": 95},
            {"limitWindowSeconds": 604800, "resetAt": WEEK, "remainingPercent": 80},
        ]}},
    }
    result = request_statistics(store, [account])["accounts"][0]
    assert result["alias"] == "新名称"
    short, week = result["cycles"]
    assert short["end_at"] == SHORT and short["requests"] == 2
    assert short["observed_pp"] == 5 and short["estimate_pp"] is None
    assert week["observed_pp"] == 0
    account["usageStale"] = True
    assert request_statistics(store, [account])["accounts"][0]["cycles"][0]["observed_pp"] is None


def test_refresh_jitter_keeps_boundary_request(monkeypatch):
    """已有稳定重置时间时，账号刷新相差一秒也不应丢掉周期起点的旧请求。"""
    monkeypatch.setattr("codex_api_service.request_statistics.time.time", lambda: START + 500)
    store = RequestLogStore()
    record(store, START, window(300, SHORT, 100))
    record(store, START + 100, window(10080, WEEK, 99))
    record(store, START + 200, window(10080, WEEK, 97))
    for offset in [0, 1, -1]:
        account = {"key": "a", "usage": {"rateLimit": {"windows": [
            {"limitWindowSeconds": 604800, "resetAt": WEEK + offset, "remainingPercent": 97},
        ]}}}
        week = request_statistics(store, [account])["accounts"][0]["cycles"][1]
        assert week["start_at"] == START and week["requests"] == 3
