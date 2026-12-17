"""通过隔离账号和内存上游验证模型发现、过滤和错误恢复。"""

import asyncio
import json
from pathlib import Path
import time

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from codex_api_service.account_models import MAX_CACHE_AGE_SECONDS
from codex_api_service.app import create_app
from codex_api_service.auth import CodexCredentials
from codex_api_service.codex_client import CodexHTTPStatusError
from codex_api_service.config import ApiConfig, AppConfig, AuthConfig, CodexConfig
from codex_api_service.oauth_scheduler import ModelCatalogUnavailable, ModelNotSupported


def credential(token: str, account: str) -> CodexCredentials:
    """生成仅供本地模拟使用的授权。"""
    return CodexCredentials(token, "fake-refresh", 4_102_444_800_000, account)


class Upstream:
    """记录每次查询和推理的授权，支持故障、阻塞和不同账号目录。"""

    def __init__(self) -> None:
        self.models = {"a": ["common", "only-a"], "b": ["common", "only-b"]}
        self.queries = []
        self.requests = []
        self.rejected = set()
        self.broken = set()
        self.paused = set()
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.partial = False
        self.invalid = set()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        """模型接口只返回目录，推理可在首个流式事件前后拒绝。"""
        token = request.headers["authorization"].removeprefix("Bearer ")
        if request.method == "GET":
            self.queries.append(token)
            assert request.url.host == "service.test"
            assert request.url.path == "/custom/models"
            assert request.url.params["client_version"] == request.headers["version"]
            assert request.headers["accept"] == "application/json"
            if token in self.paused:
                self.started.set()
                await self.resume.wait()
            if token in self.broken:
                return httpx.Response(503, text="private-upstream-details")
            models = [
                {"slug": model, "visibility": "list", "supported_reasoning_levels": [{"effort": "xhigh"}]}
                for model in self.models[token]
            ]
            return httpx.Response(200, json={"models": [
                *models, {"slug": "hidden", "visibility": "hide"}, {"slug": "blocked", "supported_in_api": False},
            ]})
        model = json.loads(request.content)["model"]
        self.requests.append((token, model))
        if token in self.invalid:
            return httpx.Response(401, json={"error": {"code": "invalid_token"}})
        if (token, model) in self.rejected:
            error = {"code": "model_not_found", "message": "rejected by account"}
            if self.partial:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
                    'data: {"type":"response.output_text.delta","delta":"partial"}\n\n'
                    + 'data: ' + json.dumps({"type": "error", "error": error}) + '\n\n'
                ))
            return httpx.Response(400, json={"error": error})
        return httpx.Response(200, json={"id": f"resp_{token}", "output_text": "ok"})


@pytest_asyncio.fixture
async def accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """跳过全局 CLI 登录，仅为两个测试账号启用真实管理接口和调度器。"""
    server = Upstream()
    transport = httpx.MockTransport(server)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: AsyncClient(transport=transport, **kw))
    monkeypatch.setattr("codex_api_service.codex_client._codex_client_version", lambda: "1.2.3")
    app = create_app(config=AppConfig(
        project_root=tmp_path, api=ApiConfig(local_api_key="local"),
        auth=AuthConfig(import_auth_path=tmp_path / "missing"),
        codex=CodexConfig(default_model="legacy", responses_url="https://service.test/custom/responses"),
    ))
    pool = app.state.oauth_account_pool
    pool._initialized = True
    a = await pool.store.import_credentials(credential("a", "first"), source="web-oauth")
    b = await pool.store.import_credentials(credential("b", "second"), source="codex-cli")
    pool._rebuild_runtimes()
    pool.scheduler._smooth_current[a.key] = 100
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield pool, server, a.key, b.key, client
    finally:
        server.resume.set()
        await pool.close()


@pytest.mark.asyncio
async def test_discovery_and_manual_refresh_are_scoped_to_active_accounts(accounts) -> None:
    """通过管理口刷新单账号，两个对外目录不包含配置旧值、隐藏项和停用账号。"""
    pool, server, a, b, client = accounts
    path = f"/admin/oauth/accounts/{a}/models/refresh"
    assert (await client.post(path)).status_code == 401
    assert server.queries == []
    client.headers["Authorization"] = "Bearer local"
    assert (await client.post("/admin/oauth/accounts/invalid/models/refresh")).status_code == 404
    snapshot = (await client.post(path)).json()
    assert server.queries == ["a"]
    by_key = {item["key"]: item["modelCatalog"] for item in snapshot["accounts"]}
    assert by_key[a]["models"] == ["common", "only-a"]
    assert by_key[a]["updatedAt"] > 0 and by_key[b]["status"] == "unknown"
    admin = (await client.get("/admin/models")).json()
    assert {item["id"] for item in admin["models"]} == {"common", "only-a", "only-b"}
    assert admin["models"][0]["supported_reasoning_efforts"] == ["xhigh"]
    assert admin["source"] == "accounts" and admin["effective_default_model"] == "common"
    assert server.queries == ["a", "b"] and not server.requests
    await pool.set_dispatch(mode="single", single_account_key=b)
    assert [m["id"] for m in (await client.get("/v1/models")).json()["data"]] == ["common", "only-b"]
    aliases = (await client.get("/anthropic/v1/models")).json()["data"]
    assert [item["id"] for item in aliases] == ["claude-sonnet-common", "claude-sonnet-only-b"]
    response = await client.post("/anthropic/v1/messages", json={
        "model": aliases[-1]["id"], "messages": [{"role": "user", "content": "test"}],
    })
    assert response.status_code == 200 and server.requests == [("b", "only-b")]
    server.models["b"] = ["changed"]
    refreshed = (await client.get("/admin/models?refresh=true")).json()
    assert [m["id"] for m in refreshed["models"]] == ["changed"]
    assert server.queries == ["a", "b", "b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_rejection_is_local_to_model_and_only_retries_before_output(accounts, stream: bool) -> None:
    """按模型筛选先于权重，实际拒绝优先于刷新，另一个模型仍能使用原账号。"""
    pool, server, a, b, _ = accounts
    await pool.create_response({"model": "only-b"})
    assert server.requests == [("b", "only-b")]
    server.rejected.add(("a", "common"))
    if stream:
        events = [event async for event in pool.stream_response({"model": "common"})]
        assert events[-1]["response"]["id"] == "resp_b"
    else:
        assert (await pool.create_response({"model": "common"}))["id"] == "resp_b"
    assert server.requests[-2:] == [("a", "common"), ("b", "common")]
    assert pool.request_account_metadata()["account_key"] == b
    assert pool.bindings.lookup("resp_b") == b
    await pool.refresh_models(a)
    assert pool.runtimes[a].status == "available"
    await pool.create_response({"model": "common"})
    await pool.create_response({"model": "only-a"})
    assert server.requests[-2:] == [("b", "common"), ("a", "only-a")]
    assert pool.scheduler.active_snapshot()[0] == 0
    state = pool.runtimes[a].models
    assert state.snapshot(refreshing=False)["rejected"][0]["id"] == "common"
    assert state.supports("common", state.rejected_until["common"] + 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("bound,partial", [(True, False), (False, True)])
async def test_bound_or_started_stream_is_never_replayed(accounts, bound: bool, partial: bool) -> None:
    """首个事件已发出、或请求绑定原账号时，拒绝结果只影响后续请求。"""
    pool, server, a, _, _ = accounts
    server.rejected.add(("a", "common"))
    server.partial = partial
    payload = {"model": "common"}
    if bound:
        pool.bindings.bind("previous", a)
        payload["previous_response_id"] = "previous"
    stream = pool.stream_response(payload)
    if partial:
        assert (await anext(stream))["delta"] == "partial"
    with pytest.raises(CodexHTTPStatusError) as error:
        await anext(stream)
    assert error.value.error_code == "model_not_found" and error.value.status_code == 400
    assert server.requests == [("a", "common")]
    assert pool.scheduler.active_snapshot()[0] == 0
    if bound:
        with pytest.raises(ModelNotSupported):
            await pool.create_response(payload)
        assert server.requests == [("a", "common")]


@pytest.mark.asyncio
async def test_aggregated_partial_output_is_never_replayed(accounts) -> None:
    """非流式请求在内部已收到增量时也不应换号重放。"""
    pool, server, _, _, _ = accounts
    server.partial = True
    server.rejected.add(("a", "common"))
    with pytest.raises(CodexHTTPStatusError) as error:
        await pool.create_response({"model": "common"})
    assert error.value.error_code == "model_not_found" and error.value.emitted
    assert server.requests == [("a", "common")]
    assert pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True])
async def test_expired_authorization_is_renewed_before_discovery(accounts, invalid: bool) -> None:
    """没有目录时也能刷新过期授权，刷新明确失败才选择同一账号的备用来源。"""
    pool, server, a, _, _ = accounts
    await pool.store.import_credentials(CodexCredentials("expired", "refresh", 1, "first"), source="codex-cli")
    server.models["renewed"] = ["updated"]

    def renew(token: str) -> CodexCredentials:
        """模拟授权成功续期或已明确失效。"""
        assert token == "refresh"
        if invalid:
            raise RuntimeError("invalid_grant")
        return credential("renewed", "first")

    pool.runtimes[a].client.auth.refresh_func = renew
    await pool.refresh_models(a)
    expected = "a" if invalid else "renewed"
    assert server.queries == [expected]
    assert pool.runtimes[a].models.supports(server.models[expected][-1], time.time())
    assert pool.runtimes[a].status == "available" and not server.requests


@pytest.mark.asyncio
async def test_deleting_account_during_manual_refresh_returns_not_found(accounts) -> None:
    """手动刷新期间删除账号，等待者收到正常错误且不会恢复旧目录。"""
    pool, server, a, _, client = accounts
    server.paused.add("a")
    client.headers["Authorization"] = "Bearer local"
    refreshing = asyncio.create_task(client.post(f"/admin/oauth/accounts/{a}/models/refresh"))
    await asyncio.wait_for(server.started.wait(), 1)
    await pool.delete_account(a)
    assert (await refreshing).status_code == 404
    assert a not in pool.runtimes and a not in pool._model_tasks


@pytest.mark.asyncio
async def test_rejection_and_unknown_catalog_do_not_confirm_missing_model(accounts) -> None:
    """还有账号目录未知时，单个账号拒绝不足以断定该模型不存在。"""
    pool, server, _, _, _ = accounts
    server.broken.add("b")
    server.rejected.add(("a", "common"))
    with pytest.raises(ModelCatalogUnavailable):
        await pool.create_response({"model": "common"})
    assert server.requests == [("a", "common")]


@pytest.mark.asyncio
async def test_all_rejected_returns_model_error_and_skips_future_attempts(accounts) -> None:
    """已知所有账号拒绝后，后续请求无需再次访问上游，也不误报没有账号。"""
    pool, server, _, _, client = accounts
    client.headers["Authorization"] = "Bearer local"
    server.rejected = {("a", "common"), ("b", "common")}
    for _attempt in range(2):
        response = await client.post("/v1/responses", json={"input": "test", "model": "common"})
        assert response.status_code == 400 and response.json()["error"]["code"] == "model_not_found"
    assert server.requests == [("a", "common"), ("b", "common")]
    assert {m["id"] for m in (await client.get("/v1/models")).json()["data"]} == {"only-a", "only-b"}
    assert pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
async def test_outage_retains_cache_without_misreporting_permission(accounts) -> None:
    """上游超时或失败不能覆盖正确目录、泄露响应、隔离账号或把未知权限报成不存在。"""
    pool, server, a, b, _ = accounts
    await pool.refresh_models(a)
    server.broken.update({"a", "b"})
    snapshot = await pool.model_catalog(refresh=True)
    assert snapshot.cache_state == "stale" and {m.id for m in snapshot.models} == {"common", "only-a"}
    public = pool.snapshot()
    assert "private-upstream" not in json.dumps(public)
    assert all(i["modelCatalog"]["status"] == "unknown" and i["status"] == "available" for i in public["accounts"])
    assert pool.runtimes[b].models.updated_at == 0
    await pool.create_response({"model": "only-a"})
    with pytest.raises(ModelCatalogUnavailable):
        await pool.create_response({"model": "only-b"})
    pool.runtimes[a].models.updated_at -= MAX_CACHE_AGE_SECONDS
    with pytest.raises(ModelCatalogUnavailable):
        await pool.create_response({"model": "only-a"})
    assert server.requests == [("a", "only-a")] and len(server.queries) == 3
    server.broken.clear()
    await pool.refresh_models(b)
    assert (await pool.create_response({"model": "only-b"}))["id"] == "resp_b"


@pytest.mark.asyncio
async def test_slow_directory_coalesces_and_does_not_block_other_accounts(accounts) -> None:
    """同一账号查询共享任务，切换授权后丢弃旧结果，其他账号可照常推理。"""
    pool, server, a, _, _ = accounts
    server.paused.add("a")
    first = asyncio.create_task(pool.refresh_models(a))
    await asyncio.wait_for(server.started.wait(), 1)
    second = asyncio.create_task(pool.refresh_models(a))
    response = await asyncio.wait_for(pool.create_response({"model": "only-b"}), 1)
    assert response["id"] == "resp_b"
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert not second.done()
    server.models["replacement"] = ["new"]
    await pool.store.import_credentials(credential("replacement", "first"), source="codex-cli")
    server.resume.set()
    snapshot = await asyncio.wait_for(second, 1)
    item = next(item for item in snapshot["accounts"] if item["key"] == a)
    assert item["modelCatalog"]["models"] == ["new"]
    assert server.queries == ["a", "b", "replacement"]
    assert "replacement" not in json.dumps(snapshot)


@pytest.mark.asyncio
async def test_backup_authorization_must_have_requested_model(accounts) -> None:
    """主授权被拒后先检查同一账号的新目录，备用授权无权限时再换账号。"""
    pool, server, a, _, _ = accounts
    await pool.store.import_credentials(credential("latest", "first"), source="codex-cli")
    server.models["latest"] = ["common"]
    server.models["a"] = ["only-a"]
    server.invalid.add("latest")
    await pool.model_catalog()
    result = await pool.create_response({"model": "common"})
    assert result["id"] == "resp_b"
    assert server.requests == [("latest", "common"), ("b", "common")]
    assert pool.runtimes[a].models.supports("only-a", time.time())
    assert not pool.runtimes[a].models.supports("common", time.time())


@pytest.mark.asyncio
async def test_waiting_request_rechecks_model_and_background_refresh_recovers(accounts) -> None:
    """队首等待并发时发现模型已下线应立即报错，后台刷新后同一模型可再用。"""
    pool, server, a, _, _ = accounts
    await pool.store.update(a, max_concurrency=1)
    await pool.model_catalog()
    lease = await pool.scheduler.acquire(bound_account_key=a)
    try:
        waiting = asyncio.create_task(pool.create_response({"model": "only-a"}))
        await asyncio.sleep(0)
        assert not waiting.done() and pool.scheduler.active_snapshot()[2] == 1
        server.models["a"] = ["common"]
        await pool.refresh_models(a)
        with pytest.raises(ModelNotSupported):
            await asyncio.wait_for(waiting, 1)
        assert not server.requests
    finally:
        await lease.release()
    server.models["a"] = ["only-a"]
    pool.runtimes[a].models.next_refresh_at = 0
    pool._start_due_models()
    await pool._model_tasks[a]
    assert (await pool.create_response({"model": "only-a"}))["id"] == "resp_a"
