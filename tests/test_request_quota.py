"""用本地模拟上游验证额度采样、历史估算和请求隔离。"""

import asyncio
import json
from pathlib import Path
import time

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from codex_api_service.app import create_app
from codex_api_service.auth import CodexCredentials
from codex_api_service.codex_usage import merge_request_quota, summarize_codex_usage
from codex_api_service.config import AppConfig, AuthConfig, CodexConfig
from codex_api_service.model_catalog import ModelCatalogEntry
from codex_api_service.request_log import RequestLogStore
from codex_api_service.request_quota import QuotaHistory, RequestQuota


def headers(used=10, minutes=300, reset=2_000_000_000, kind="primary"):
    """只有明确支持的数值可以进入请求日志。"""
    prefix = f"x-codex-{kind}-"
    return {
        prefix + "window-minutes": str(minutes),
        prefix + "used-percent": str(used),
        prefix + "reset-at": str(reset),
        "x-codex-turn-state": "private-opaque",
        "set-cookie": "private-cookie",
    }


def test_parse_real_durations_partial_missing_and_invalid_headers():
    """Pro 的主窗口可能是 Weekly，空的次窗口不能制造 5h 余量。"""
    pro = RequestQuota.from_headers({**headers(0, 10080), **headers(0, 0, 0, "secondary")})
    assert [(w.minutes, w.remaining_percent) for w in pro.windows] == [(10080, 100)]
    for invalid in ("", -1, 101, "inf", "nan", "invalid"):
        assert RequestQuota.from_headers(headers(invalid)) is None
    assert RequestQuota.from_headers({"x-codex-primary-used-percent": "0"}) is None
    partial = RequestQuota.from_headers({
        **headers(12.5, reset="invalid"), "x-codex-primary-reset-after-seconds": "3600",
        **headers("bad", 10080, kind="secondary"),
    })
    assert len(partial.windows) == 1
    assert partial.windows[0].remaining_percent == 87.5
    assert partial.windows[0].reset_at == int(partial.observed_at) + 3600
    assert "private" not in partial.model_dump_json()


def test_merge_preserves_missing_window_credits_and_rejects_older_readings():
    """部分有效响应头不会抹掉 RPC 的额外数据，也不能用迟到读数恢复余量。"""
    usage = summarize_codex_usage({
        "rateLimits": {"planType": "plus", "credits": {"balance": "3"},
                       "secondary": {"windowDurationMins": 10080, "usedPercent": 10}},
        "rateLimitsByLimitId": {"extra": {"limitName": "extra"}},
    })
    merged = merge_request_quota(usage, RequestQuota.from_headers(headers(85)))
    assert [w["remainingPercent"] for w in merged["rateLimit"]["windows"]] == [15, 90]
    assert merged["credits"] == usage["credits"] and merged["planType"] == "plus"
    assert merged["additionalRateLimits"] == usage["additionalRateLimits"]
    assert merge_request_quota(merged, RequestQuota.from_headers(headers(84))) is None
    assert merge_request_quota(merged, RequestQuota.from_headers(headers(99, reset=1_999_999_999))) is None
    new = merge_request_quota(merged, RequestQuota.from_headers(headers(0, reset=2_000_018_000)))
    assert new["rateLimit"]["windows"][0]["remainingPercent"] == 100


def test_estimate_uses_prior_tokens_and_independent_windows():
    """零变化也计入样本，归因使用之前已完成的请求，不把当前快照差直接算给本次。"""
    history = QuotaHistory()

    def call(used, tokens, *, reset=2_000_000_000, model="test", tier=None, concurrent=False, week=20):
        history.start(concurrent=concurrent)
        raw = RequestQuota.from_headers({**headers(used, reset=reset), **headers(week, 10080, kind="secondary")})
        return history.finish(history.observe(raw), model, tier, tokens).windows

    assert call(10, 100)[0].change_pp is None
    assert call(10, 200)[0].change_pp == 0
    assert call(12, 300)[0].estimate_pp is None
    short, week = call(12, 60)
    assert short.estimate_pp == pytest.approx(0.2)
    assert short.change_pp == 0 and short.samples == 3
    assert week.estimate_pp is None
    reset, week = call(0, 66, reset=2_000_018_000, week=21)
    assert reset.change_pp is None and reset.estimate_pp is None
    assert week.samples == 4 and week.estimate_pp == pytest.approx(0.1)
    assert call(2, 100, week=22, concurrent=True)[1].estimate_pp is None
    assert call(3, 100, week=23)[1].estimate_pp is None
    assert call(4, 100, week=24, model="other")[1].estimate_pp is None
    assert call(5, 100, week=25, model="other", tier="priority")[1].estimate_pp is None


@pytest_asyncio.fixture
async def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """真实账号池和日志，所有上游请求都由内存队列接管，不读取本机授权。"""
    responses = []

    async def upstream(request):
        assert request.method == "POST"
        return responses.pop(0)

    transport = httpx.MockTransport(upstream)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: AsyncClient(transport=transport, **kw))
    monkeypatch.setattr("codex_api_service.codex_client._codex_client_version", lambda: "1.2.3")
    app = create_app(config=AppConfig(
        project_root=tmp_path, auth=AuthConfig(import_auth_path=tmp_path / "missing"),
        codex=CodexConfig(default_model="test", responses_url="https://service.test/custom/responses"),
    ))
    pool = app.state.oauth_account_pool
    pool._initialized = True
    account = await pool.store.import_credentials(
        CodexCredentials("fake", "fake-refresh", 4_102_444_800_000, "first"), source="web-oauth",
    )
    pool._rebuild_runtimes()
    runtime = pool.runtimes[account.key]
    runtime.models.update((ModelCatalogEntry("test", "test"),))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield pool, runtime, responses, client
    finally:
        await pool.close()


def completed(identifier="resp_1", tokens=100):
    """构造上游已完成事件的响应体。"""
    return {"id": identifier, "output_text": "ok", "usage": {
        "input_tokens": tokens - 10, "output_tokens": 10, "total_tokens": tokens,
    }}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("path", ["/v1/responses", "/v1/chat/completions", "/anthropic/v1/messages"])
async def test_log_quota_on_all_routes_and_reload(service, tmp_path, path, stream):
    """三条入口都只写本地请求日志，流式和非流式响应均不泄露账户额度。"""
    pool, runtime, responses, client = service
    body = {"input": "test"} if path == "/v1/responses" else {"messages": [{"role": "user", "content": "test"}]}
    responses.append(httpx.Response(200, headers=headers(10), json=completed()))
    due = runtime.next_refresh_at = time.time() + 150
    result = await client.post(path, json={**body, "stream": stream})
    assert result.status_code == 200 and "remaining_percent" not in result.text
    assert runtime.next_refresh_at == due
    assert runtime.usage["rateLimit"]["windows"][0]["remainingPercent"] == 90
    assert runtime.last_successful_refresh_at > 0
    item = (await client.get("/admin/requests")).json()["items"][0]
    assert item["account_key"] == runtime.record.key and item["usage"]["total"] == 100
    assert item["quota"]["windows"][0]["remaining_percent"] == 90
    event = json.loads(pool.config.usage.path.read_text())
    assert event["account_key"] == runtime.record.key and "account_alias" not in event
    log = tmp_path / "logs" / "requests.jsonl"
    assert "private" not in log.read_text()
    assert RequestLogStore(path=log).list_recent()[0] == item


@pytest.mark.asyncio
async def test_log_polling_only_reads_existing_account_usage(service, monkeypatch):
    """轮询不能触发凭据检查或调度更新，且应能读取已有的当前窗口。"""
    pool, runtime, _, client = service
    now = time.time()
    runtime.last_successful_refresh_at = now
    runtime.usage = {"planType": "plus", "rateLimit": {"windows": [
        {"limitWindowSeconds": 18000, "resetAt": int(now) + 600, "remainingPercent": 90},
    ]}}

    def unexpected_rebuild():
        raise AssertionError("读取统计不能重建账号池")

    monkeypatch.setattr(pool, "_rebuild_runtimes", unexpected_rebuild)
    assert (await client.get("/admin/requests")).status_code == 200
    account = (await client.get("/admin/requests/statistics")).json()["accounts"][0]
    assert account["key"] == runtime.record.key and account["plan"] == "plus"
    assert account["cycles"][0]["requests"] == 0 and account["cycles"][0]["estimate_pp"] is None


@pytest.mark.asyncio
async def test_estimate_persists_without_rewriting_history(service, tmp_path):
    """从四次串行调用校准并落盘，额度为零时实时暂停调度。"""
    pool, runtime, responses, client = service
    for index, used in enumerate((96, 97, 98, 100)):
        responses.append(httpx.Response(200, headers=headers(used), json=completed(f"resp_{index}")))
        result = await client.post("/v1/responses", json={"input": "test"})
        assert result.status_code == 200
    assert runtime.status == "rate_limited" and not pool._available_keys()
    items = RequestLogStore(path=tmp_path / "logs" / "requests.jsonl").list_recent()
    windows = {i["request_id"]: i["quota"]["windows"][0] for i in items}
    assert windows["resp_0"]["remaining_percent"] == 4
    assert windows["resp_3"]["remaining_percent"] == 0
    assert windows["resp_3"]["estimate_pp"] == pytest.approx(4 / 3)


@pytest.mark.asyncio
async def test_internal_retry_does_not_reuse_snapshot(service, monkeypatch):
    """重试最终响应缺少额度头时，不能沿用上次失败尝试的快照。"""
    pool, runtime, responses, client = service

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    responses.extend([
        httpx.Response(503, headers=headers(20), json={"error": {"message": "busy"}}),
        httpx.Response(200, json=completed()),
    ])
    result = await client.post("/v1/responses", json={"input": "test"})
    assert result.status_code == 200
    assert (await client.get("/admin/requests")).json()["items"][0]["quota"] is None
    assert runtime.usage["rateLimit"]["windows"][0]["remainingPercent"] == 80


@pytest.mark.asyncio
async def test_headers_update_before_body_and_concurrent_logs_stay_isolated(service):
    """第一条流阻塞时第二条先完成，每条记录仍保留自己响应头里的值。"""
    pool, runtime, responses, client = service
    waiting, release = asyncio.Event(), asyncio.Event()

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            waiting.set()
            await release.wait()
            data = {"type": "response.completed", "response": completed("resp_slow")}
            yield f"data: {json.dumps(data)}\n\n".encode()

    responses.extend([
        httpx.Response(200, headers={**headers(20), "content-type": "text/event-stream"}, stream=SlowBody()),
        httpx.Response(200, headers=headers(22), json=completed("resp_fast")),
    ])
    first = asyncio.create_task(client.post("/v1/responses", json={"input": "test", "stream": True}))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert runtime.usage["rateLimit"]["windows"][0]["remainingPercent"] == 80
        await client.post("/v1/responses", json={"input": "test"})
    finally:
        release.set()
        await first
    assert runtime.usage["rateLimit"]["windows"][0]["remainingPercent"] == 78
    items = (await client.get("/admin/requests")).json()["items"]
    windows = {i["request_id"]: i["quota"]["windows"][0] for i in items}
    assert windows["resp_slow"]["remaining_percent"] == 80
    assert windows["resp_fast"]["change_pp"] == 2
    assert all(w["estimate_pp"] is None for w in windows.values())


@pytest.mark.asyncio
async def test_slow_rpc_keeps_new_header_and_restores_other_fields(service, monkeypatch):
    """定时刷新晚于主额度响应时，仍要带回套餐和次窗口，同时保留已观察到的限流。"""
    pool, runtime, responses, client = service
    waiting, release = asyncio.Event(), asyncio.Event()

    async def delayed_snapshot(**kwargs):
        waiting.set()
        await release.wait()
        return summarize_codex_usage({"rateLimits": {
            "planType": "plus",
            "primary": {"windowDurationMins": 300, "usedPercent": 98, "resetsAt": 2_000_000_000},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 55},
        }})

    monkeypatch.setattr("codex_api_service.oauth_pool.fetch_codex_usage_snapshot", delayed_snapshot)
    monkeypatch.setattr("codex_api_service.oauth_pool._codex_client_version", lambda: "1.2.3")
    task = asyncio.create_task(pool.refresh_account(runtime.record.key))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        responses.append(httpx.Response(200, headers=headers(100), json=completed()))
        await client.post("/v1/responses", json={"input": "test"})
    finally:
        release.set()
        await task
    assert runtime.status == "rate_limited" and runtime.usage["planType"] == "plus"
    assert [w["remainingPercent"] for w in runtime.usage["rateLimit"]["windows"]] == [0, 45]


@pytest.mark.asyncio
async def test_newer_header_clears_failures_even_if_pending_refresh_times_out(service, monkeypatch):
    """新响应头先恢复额度时，旧查询的失败不能再增加失败次数。"""
    pool, runtime, responses, client = service
    waiting, release = asyncio.Event(), asyncio.Event()

    async def timeout(**kwargs):
        waiting.set()
        await release.wait()
        raise TimeoutError("private details")

    monkeypatch.setattr("codex_api_service.oauth_pool.fetch_codex_usage_snapshot", timeout)
    monkeypatch.setattr("codex_api_service.oauth_pool._codex_client_version", lambda: "1.2.3")
    runtime.usage_refresh_failures = 3
    runtime.last_error = "额度读取超时"
    task = asyncio.create_task(pool.refresh_account(runtime.record.key))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        responses.append(httpx.Response(200, headers=headers(12), json=completed()))
        await client.post("/v1/responses", json={"input": "test"})
        assert runtime.usage_refresh_failures == 0 and runtime.last_error is None
    finally:
        release.set()
        await task
    account = (await client.get("/admin/oauth/accounts")).json()["accounts"][0]
    assert account["usageRefreshFailures"] == 0 and not account["usageStale"]
    assert account["lastError"] is None and account["usage"]["rateLimit"]["windows"][0]["remainingPercent"] == 88


@pytest.mark.asyncio
async def test_old_authorization_cannot_restore_quota_after_logout(service):
    """失效授权的迟到响应不能恢复账号，也不能把旧快照带进下一次请求。"""
    pool, runtime, responses, client = service
    fingerprint = runtime.credentials_fingerprint
    pool._start_quota_attempt(runtime)
    pool._mark_login_required(runtime)
    pool._observe_quota(runtime, RequestQuota.from_headers(headers(10)), fingerprint)
    assert runtime.status == "login_required" and runtime.usage is None
    assert "quota" not in pool.request_account_metadata()


@pytest.mark.asyncio
async def test_no_estimate_for_failed_request_and_no_raw_metadata_in_log(service, tmp_path):
    """上游失败仍可保留快照，旧版日志和损坏的快照也应正常读取。"""
    pool, runtime, responses, client = service
    responses.append(httpx.Response(400, headers=headers(40), json={"error": {"message": "bad"}}))
    response = await client.post("/v1/responses", json={"input": "test"})
    assert response.status_code == 400
    item = (await client.get("/admin/requests")).json()["items"][0]
    window = item["quota"]["windows"][0]
    assert window["remaining_percent"] == 60 and window["estimate_pp"] is None
    log = tmp_path / "logs" / "requests.jsonl"
    del item["quota"]
    with log.open("a") as output:
        for row in (item, {**item, "quota": {"windows": "private"}}):
            output.write(json.dumps(row) + "\n")
    items = RequestLogStore(path=log).list_recent()
    assert len(items) == 3 and sum(i["quota"] is None for i in items) == 2
    assert "private" not in json.dumps(items)


@pytest.mark.parametrize("break_at", ["model", "tier", "gap", "reset", "recovery", "retry", "no_tokens"])
def test_break_in_calibration_never_attributes_old_samples(break_at):
    """任何一项条件中断都不应让已积累的校准样本沿用到下一批。"""
    history = QuotaHistory()
    for index in range(5):
        history.start(concurrent=False)
        if index == 4 and break_at == "retry":
            history.start(concurrent=False)
        reset = 2_000_018_000 if index == 4 and break_at == "reset" else 2_000_000_000
        used = 0 if index == 4 and break_at == "recovery" else index + 10
        raw = RequestQuota.from_headers(headers(used, reset=reset))
        elapsed = 500 if index == 4 and break_at == "gap" else index
        snapshot = history.observe(raw.model_copy(update={"observed_at": 1_900_000_000 + elapsed}))
        result = history.finish(
            snapshot, "other" if index == 4 and break_at == "model" else "test",
            "priority" if index == 4 and break_at == "tier" else None,
            0 if index == 4 and break_at == "no_tokens" else 100,
        )
        assert result.windows[0].estimate_pp == (1 if index == 3 else None)


@pytest.mark.asyncio
async def test_only_authorized_accounts_visible_and_history_restored(service, tmp_path):
    """授权失效隐藏日志并重置游标，恢复授权或仅限额时照常显示，历史不受影响。"""
    pool, runtime, responses, client = service
    responses.append(httpx.Response(200, json=completed()))
    await client.post("/v1/responses", json={"input": "test"})
    log = tmp_path / "logs" / "requests.jsonl"
    store = RequestLogStore(path=log)
    store.record(method="POST", path="/old", model="test", status_code=200, duration_ms=2, account_key="removed")
    original = log.read_bytes()
    runtime.status = "rate_limited"
    page = (await client.get("/admin/requests?limit=1")).json()
    assert [a["key"] for a in page["accounts"]] == [runtime.record.key]
    assert [e["path"] for e in page["items"]] == ["/v1/responses"]
    assert len((await client.get("/admin/requests/statistics")).json()["accounts"]) == 1
    runtime.status = "login_required"
    hidden = (await client.get("/admin/requests", params={"cursor": page["cursor"], "limit": 1})).json()
    assert not hidden["delta"] and hidden["accounts"] == hidden["items"] == []
    assert (await client.get("/admin/requests/statistics")).json()["accounts"] == []
    runtime.status = "available"
    restored = (await client.get("/admin/requests", params={"cursor": hidden["cursor"], "limit": 1})).json()
    assert restored["items"] == page["items"] and log.read_bytes() == original


@pytest.mark.asyncio
async def test_delete_account_clears_both_logs_and_invalidates_cursor(service, tmp_path, monkeypatch):
    """在途时拒绝删除，保存注册表失败则恢复日志，成功后旧用量不会重新导入。"""
    pool, runtime, responses, client = service
    key = runtime.record.key
    responses.append(httpx.Response(200, json=completed()))
    await client.post("/v1/responses", json={"input": "test"})
    cursor = (await client.get("/admin/requests")).json()["cursor"]
    path = f"/admin/oauth/accounts/{key}"
    files = [tmp_path / "logs" / "requests.jsonl", pool.config.usage.path]
    original = [file.read_bytes() for file in files]
    assert all(original)
    async with await pool.scheduler.acquire(bound_account_key=key):
        assert (await client.delete(path)).status_code == 409
    assert [file.read_bytes() for file in files] == original

    def reject_write():
        raise OSError("模拟注册表保存失败")

    with monkeypatch.context() as patch:
        patch.setattr(pool.store, "_save_registry", reject_write)
        assert (await client.delete(path)).status_code == 500
    assert pool.store.get(key) and pool.scheduler.candidates()[0].available
    assert [file.read_bytes() for file in files] == original
    assert (await client.delete(path)).status_code == 200
    assert all(file.read_bytes() == b"" for file in files)
    page = (await client.get("/admin/requests", params={"cursor": cursor})).json()
    assert not page["delta"] and page["items"] == page["accounts"] == []
    assert (await client.get("/admin/requests/statistics")).json()["accounts"] == []


@pytest.mark.asyncio
async def test_live_snapshot_updates_estimates_without_new_requests(service, tmp_path):
    """缓存中的新额度只触发估值更新，旧读数过期后撤回约束，不重复返回历史行。"""
    pool, runtime, _, client = service
    now = time.time()
    reset = int(now) + 9000
    log = RequestLogStore(path=tmp_path / "logs" / "requests.jsonl")
    entry = log.record(
        method="POST", path="/v1/responses", model="test", status_code=200, duration_ms=50,
        account_key=runtime.record.key, usage=completed()["usage"],
        quota=RequestQuota.from_log({"observed_at": now - 1, "windows": [{
            "kind": "primary", "minutes": 300, "reset_at": reset, "remaining_percent": 100,
            "estimate_pp": 8, "samples": 4,
        }]}),
    )
    url = "/admin/requests"
    page = (await client.get(url)).json()
    assert page["estimates"] == {}
    runtime.last_successful_refresh_at = time.time()
    runtime.usage = {"rateLimit": {"windows": [
        {"limitWindowSeconds": 18000, "resetAt": reset, "remainingPercent": 99},
    ]}}
    changed = (await client.get(url, params={"cursor": page["cursor"]})).json()
    assert changed["delta"] and not changed["items"]
    assert changed["estimates"][entry.id]["300"]["estimate_pp"] == 2
    stats = (await client.get(url + "/statistics")).json()["accounts"][0]["cycles"][0]
    assert stats["estimate_pp"] == 2 and stats["unconstrained_pp"] == 8
    repeat = (await client.get(url, params={"cursor": changed["cursor"]})).json()
    assert "estimates" not in repeat
    runtime.usage_refresh_failures = 10
    stale = (await client.get(url, params={"cursor": changed["cursor"]})).json()
    assert stale["delta"] and not stale["items"] and stale["estimates"] == {}


@pytest.mark.asyncio
async def test_partial_header_keeps_weekly_snapshot_time(service):
    """只收到 5h 快照时不能刷新旧周读数的时间，否则会过早约束期间完成的调用。"""
    pool, runtime, _, _ = service
    pool._apply_usage(runtime, summarize_codex_usage({"rateLimits": {
        "primary": {"windowDurationMins": 300, "usedPercent": 5, "resetsAt": 2_000_000_000},
        "secondary": {"windowDurationMins": 10080, "usedPercent": 15, "resetsAt": 2_000_000_000},
    }}))
    previous = runtime.last_successful_refresh_at
    newer = RequestQuota.from_headers(headers(9)).model_copy(update={"observed_at": previous + 10})
    pool._apply_usage(runtime, merge_request_quota(runtime.usage, newer), header_at=newer.observed_at)
    assert pool.usage_for_statistics()[0]["windowObservedAt"] == {18000: previous + 10, 604800: previous}
