"""用可手算的额度变化验证周期校准和日志回填。"""

from dataclasses import replace
from datetime import UTC, datetime
import json

import pytest
from httpx import ASGITransport, AsyncClient

from codex_api_service.app import create_app
from codex_api_service.config import AppConfig, UsageConfig
from codex_api_service.quota_calibration import Pair, Samples, fit_cycle, paired_drops
from codex_api_service.quota_constraints import Charge, constrain
from codex_api_service.request_log import RequestLogEntry, RequestLogStore
from codex_api_service.request_quota import QuotaWindow, RequestQuota
from codex_api_service.request_statistics import request_estimates, request_statistics

START = 1_790_000_000
SHORT = 18_000
WEEK = 604_800


def call(i, week, short=None, *, offset=0, parts=(70, 20, 10), drift=0):
    """响应头比完成早一秒，按 30 秒间隔生成同一账号的串行调用。"""
    at = START + offset + i * 30
    windows = [QuotaWindow(kind="primary", remaining_percent=week, minutes=10080,
                           reset_at=START + (offset // WEEK + 1) * WEEK + drift)]
    if short is not None:
        windows.append(QuotaWindow(kind="secondary", remaining_percent=short, minutes=300,
                                   reset_at=START + offset + SHORT + drift))
    ordinary, cached, output = parts
    return RequestLogEntry(
        id=f"{offset}-{i}", timestamp=datetime.fromtimestamp(at + 1, UTC).isoformat(),
        path="/v1/responses", method="POST", duration_ms=1500, model="m", status_code=200,
        account_alias="同名", account_key="a",
        quota=RequestQuota(observed_at=at, previous_at=at - 30, windows=tuple(windows)),
        usage={"total": sum(parts), "input": ordinary + cached, "cached": cached,
               "output": output, "reasoning": output // 2},
    )


def append(path, rows):
    """使用与本机历史相同的序列化格式，确保只读回放不影响原日志。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        for row in rows:
            print(json.dumps(row.to_dict()), file=stream)


def test_separate_components_normalize_to_each_window(tmp_path):
    """短窗口的比例为 2:1:4，周窗口的总降幅为 1，不能给零变化的两条请求免计。"""
    rows = [
        replace(call(0, 100), quota=None),
        call(1, 100, 100, parts=(100, 0, 0), drift=-12),
        call(2, 100, 98, parts=(0, 100, 0)),
        call(3, 99, 97, parts=(0, 0, 100)),
        call(4, 99, 93, parts=(100, 100, 100)),
    ]
    path = tmp_path / "logs"
    append(path, rows)
    before = path.read_bytes()
    store = RequestLogStore(path=path)
    short, week = request_statistics(store, None)["accounts"][0]["cycles"]
    estimates = request_estimates(store.account_entries(), 5, [])
    for minutes, factor, cycle in [(300, 1, short), (10080, 1 / 7, week)]:
        values = [estimates[row.id][minutes] for row in rows]
        # 首张 5h 快照仍为满额，之前那条无快照请求的 2% 只能计入 1%。周读数无需下调。
        expected = [x * factor for x in (2, 2, 1, 4, 7)]
        if minutes == 300:
            assert cycle["unconstrained_pp"] == 16 and values[0]["unconstrained_pp"] == 2
            expected[0] = 1
        else:
            assert "unconstrained_pp" not in cycle
        assert [v["estimate_pp"] for v in values] == pytest.approx(expected)
        assert all(v["samples"] == 3 and not v["historical"] for v in values)
        assert cycle["estimate_pp"] == pytest.approx(sum(expected))
        assert cycle["successes"] == cycle["estimated"] == 5
    assert (short["observed_pp"], week["observed_pp"]) == (7, 1)
    assert path.read_bytes() == before and rows[0].quota is None


def test_history_uses_earlier_same_account_model_tier_and_window_only(tmp_path):
    """周单窗口按总量降级。当前轮只借用历史系数，后续轮的样本不得倒灌。"""
    rows = [call(0, 99)]
    rows.extend(call(i, remaining, offset=WEEK) for i, remaining in enumerate([90, 90, 89, 89]))
    next_call = call(1, 100, 100, offset=2 * WEEK, parts=(170, 20, 10))
    rows.extend([
        next_call, replace(next_call, id="other", account_key="b"),
        replace(next_call, id="model", model="different"), replace(next_call, id="fast", fast_mode=True),
        replace(next_call, id="tier", service_tier="priority"), replace(next_call, id="failed", status_code=500),
        replace(next_call, id="missing", usage=None), replace(next_call, id="unknown", model=None),
        replace(next_call, id="bad", usage={**next_call.usage, "cached": 201}),
    ])
    rows.extend(call(i, 80 - i, offset=3 * WEEK) for i in range(4))
    estimates = request_estimates(rows[::-1], len(rows), [])
    assert len(estimates) == 9
    assert estimates[next_call.id] == {10080: {"samples": 3, "estimate_pp": pytest.approx(2 / 3), "historical": True}}
    assert estimates[rows[-1].id][10080] == {"samples": 3, "estimate_pp": 1, "historical": False}
    path = tmp_path / "history"
    append(path, rows)
    account = next(a for a in request_statistics(RequestLogStore(path=path), None)["accounts"] if a["key"] == "a")
    short, first, second, third, fourth = account["cycles"]
    assert short["estimated"] == 0 and first["estimate_pp"] is None
    assert second["estimate_pp"] == pytest.approx(4 / 3)
    assert third["historical"] == third["estimated"] == 1
    assert third["estimate_pp"] == pytest.approx(2 / 3)
    assert fourth["estimate_pp"] == 4


def test_serial_pairs_reject_interleaved_calls_and_broken_snapshots():
    """在账号时间线上先找相邻记录，不能过滤掉并发、失败、跨重置等干扰再拼接。"""
    a, b = call(0, 95, 90), call(1, 94, 89)
    assert paired_drops([b, a]) == {a.id: Pair({10080: 1, 300: 1}, 28.5)}
    for invalid in [
        call(1, 94), call(1, 96, 89), call(1, 94, 91), call(1, 94, 89, drift=61),
        replace(b, quota=b.quota.model_copy(update={"previous_at": START - 1})),
        replace(b, model="other"), replace(b, status_code=429), replace(b, service_tier="priority"),
        replace(b, duration_ms=32000), replace(b, usage=None), replace(b, timestamp="broken"),
    ]:
        assert not paired_drops([a, invalid])
    later = call(121, 94, 89)
    assert not paired_drops([a, replace(later, quota=later.quota.model_copy(update={"previous_at": START}))])
    # 第三条请求未收到快照，且启动更早、结束更晚，也不能用中间两次快照的差值。
    long = replace(call(2, 94), duration_ms=70000, quota=None)
    assert not paired_drops([a, b, long])
    between = replace(long, timestamp=datetime.fromtimestamp(START + 15, UTC).isoformat(), duration_ms=1000)
    assert not paired_drops([a, b, between])


def test_constrained_fit_and_zero_change():
    """真实读数有取整噪声，普通回归得到负值时需在非负边界上重新求解。"""
    samples = Samples()
    for x, y in [((10, 0, 0), 0), ((10, 10, 0), 0), ((0, 0, 10), 0)]:
        samples.add(x, {10080: y}, 10080)
    assert samples.rates() is None
    samples.add((0, 10, 0), {10080: 2}, 10080)
    assert samples.rates() == pytest.approx([0, 0.1, 0])


@pytest.mark.asyncio
async def test_log_delta_updates_old_estimates_without_returning_old_rows(tmp_path):
    """只加载两条时仍按完整历史校准，新增读数触发旧行重算，空增量不重复传输。"""
    path = tmp_path / "logs" / "requests.jsonl"
    rows = [call(i, 90 - i) for i in range(4)] + [call(4, 84)]
    append(path, rows[:3])
    config = AppConfig(project_root=tmp_path, usage=UsageConfig(path=tmp_path / "usage.jsonl"))
    app = create_app(config=config, codex_client=object())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/admin/requests"
        page = (await client.get(url, params={"limit": 2})).raise_for_status().json()
        assert not page["estimates"]
        for i, amount in [(3, 1), (4, 1.5)]:
            append(path, [rows[i]])
            page = (await client.get(url, params={"limit": 2, "cursor": page["cursor"]})).raise_for_status().json()
            assert page["delta"] and [item["id"] for item in page["items"]] == [rows[i].id]
            assert set(page["estimates"]) == {rows[i].id, rows[i - 1].id}
            assert page["estimates"][rows[i - 1].id]["10080"]["estimate_pp"] == pytest.approx(amount)
        empty = (await client.get(url, params={"limit": 2, "cursor": page["cursor"]})).json()
        assert empty == {"items": [], "delta": True, "cursor": page["cursor"]}
        stats = (await client.get(url + "/statistics")).json()["accounts"][0]["cycles"][0]
        assert stats["estimate_pp"] == pytest.approx(7.5) and stats["estimated"] == 5


@pytest.mark.parametrize("n,drop,weight", [(10, 5, 0.5), (10, 3, 1), (9, 5, 1)])
def test_idle_reweighting_only_with_evidence(n, drop, weight):
    """空闲 20 分钟的区间只有在短空档数量充分且合计异常时才降权。"""
    parts = (100, 0, 0)
    pairs = [(parts, Pair({10080: 1}, 300))] * n + [(parts, Pair({10080: drop}, 1200))]
    history = Samples()
    local = fit_cycle(pairs, 10080, history)
    for fit in (local, history):
        assert fit.count == n + 1
        assert fit.rates()[0] == pytest.approx((n + drop * weight) / ((n + weight) * 100))


def test_shared_cap_across_models_and_legacy_estimates(tmp_path):
    """两个模型都只有日志原估值，共享快照上限，末次读数之后的调用仍保留估算。"""
    rows = []
    for i, (remaining, amount) in enumerate([(100, 4), (100, 12), (100, 7)]):
        entry = call(i, remaining)
        sample = entry.quota.windows[0].model_copy(update={"estimate_pp": amount, "samples": 8})
        rows.append(replace(entry, model=f"model-{i}", quota=entry.quota.model_copy(update={"windows": (sample,)})))
    path = tmp_path / "requests.jsonl"
    append(path, rows)
    store = RequestLogStore(path=path)
    original = path.read_bytes()
    week = request_statistics(store, None)["accounts"][0]["cycles"][0]
    assert week["unconstrained_pp"] == 23 and week["estimate_pp"] == 8
    assert week["observed_pp"] == 0 and week["estimated"] == 3
    estimates = request_estimates(store.account_entries(), 3, [])
    assert estimates[rows[0].id][10080] == {
        "samples": 8, "original": True, "historical": False, "estimate_pp": 0.25, "unconstrained_pp": 4,
    }
    assert estimates[rows[1].id][10080]["estimate_pp"] == 0.75
    assert rows[2].id not in estimates and path.read_bytes() == original
    # 只请求最近两条时，仍要考虑上一条不可见的 4%。
    recent = request_estimates(store.account_entries(), 2, [])
    assert recent == {rows[1].id: estimates[rows[1].id]}


def test_snapshot_limits_completed_calls_and_caps_tail_only_when_necessary():
    """并发请求按完成时间排序。未完成、恰好同时完成和尾部请求留给后续快照或整轮上限。"""
    charges = [Charge(str(at), at, raw, 8, False, False) for at, raw in [(4, 60), (1, 10), (2, 60)]]
    constrain(charges, [(2, 97), (1, 100), (3, 99)])
    # 时刻 2 仅前一条受限，时刻 3 的异常回升不可信。剩余 96 个百分点由其余请求分摊。
    assert [item.amount for item in charges] == pytest.approx([4, 48, 48])
    assert sum(c.amount for c in charges) == pytest.approx(100)


def test_multiple_snapshot_limits_and_incomplete_coverage():
    """早期累计约束不可被后来的大降幅冲掉，未覆盖的尾部不能被补到满额。"""
    charges = [Charge(str(i), i, 4, 8, False, False) for i in range(5)]
    # 同时刻多个读数应采用更紧的一条，且不同的输入顺序不会改变结果。
    constrain(charges, [(0.5, 100), (1.5, 100), (2.5, 96), (2.5, 98), (3.5, 50)])
    assert [item.amount for item in charges] == pytest.approx([0.5, 0.5, 2, 4, 4])
