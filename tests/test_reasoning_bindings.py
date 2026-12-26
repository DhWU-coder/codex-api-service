"""用两个模拟账号验证 Responses 请求的推理项归属，隔离真实账号和上游。"""

import json
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from codex_api_service.app import create_app
from codex_api_service.auth import CodexCredentials
from codex_api_service.config import AppConfig, AuthConfig, CodexConfig
from codex_api_service.model_catalog import ModelCatalogEntry
from codex_api_service.response_bindings import reasoning_keys


def reasoning(name: str) -> dict:
    """构造没有真实内容的推理项。"""
    return {"type": "reasoning", "id": f"rs_{name}", "encrypted_content": f"opaque_{name}", "summary": []}


def events(*items: dict) -> httpx.Response:
    """按真实 SSE 格式交给客户端解析。"""
    body = "".join(f"data: {json.dumps(item)}\n\n" for item in items)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body + "data: [DONE]\n\n")


@pytest_asyncio.fixture
async def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """使用相同模型和权重，正常轮换时相邻两次请求必然落在不同账号。"""
    sent = []
    replies = []

    def upstream(request: httpx.Request) -> httpx.Response:
        """记录真实转发内容，按测试安排返回事件或完整响应。"""
        assert request.method == "POST"
        name = request.headers["authorization"].removeprefix("Bearer ")
        sent.append((name, json.loads(request.content)))
        if replies:
            return replies.pop(0)
        return httpx.Response(200, json={"id": f"resp_{len(sent)}", "output": [reasoning(name)]})

    transport = httpx.MockTransport(upstream)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: AsyncClient(transport=transport, **kw))
    monkeypatch.setattr("codex_api_service.codex_client._codex_client_version", lambda: "1.2.3")
    app = create_app(config=AppConfig(
        project_root=tmp_path, auth=AuthConfig(import_auth_path=tmp_path / "missing"),
        codex=CodexConfig(default_model="test", responses_url="https://service.test/responses"),
    ))
    pool = app.state.oauth_account_pool
    pool._initialized = True
    for name in ("a", "b"):
        credentials = CodexCredentials(name, "fake-refresh", 4_102_444_800_000, f"account-{name}")
        await pool.store.import_credentials(credentials, source="web-oauth")
    pool._rebuild_runtimes()
    for runtime in pool.runtimes.values():
        runtime.models.update((ModelCatalogEntry("test", "测试"),))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, pool, sent, replies
    finally:
        await pool.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("item_events", [False, True])
async def test_follow_up_uses_output_account_without_changing_rotation(service, stream: bool, item_events: bool) -> None:
    """完整响应和仅逐项返回的流都可续接，普通请求仍按权重轮换。"""
    client, pool, sent, replies = service
    item = reasoning("first")
    if item_events:
        replies.append(events(
            {"type": "response.output_item.added", "item": {"type": "reasoning", "id": item["id"]}},
            {"type": "response.output_item.done", "item": item},
            {"type": "response.completed", "response": {"id": "resp_first", "output": []}},
        ))
    else:
        replies.append(httpx.Response(200, json={"id": "resp_first", "output": [item]}))
    first = await client.post("/v1/responses", json={"input": "开始", "stream": stream})
    assert first.status_code == 200 and item["encrypted_content"] in first.text
    owner = pool.bindings.lookup("resp_first")
    assert owner and pool.bindings.lookup_reasoning(reasoning_keys([item])) == {owner}
    for replay in (
        item, {"type": "item_reference", "id": item["id"]},
        {"type": "reasoning", "encrypted_content": item["encrypted_content"]},
    ):
        follow_up = await client.post("/v1/responses", json={"input": [replay], "stream": not stream})
        assert follow_up.status_code == 200 and "error" not in follow_up.text
        assert sent[-1][0] == sent[0][0] and sent[-1][1]["input"] == [replay]
    # 普通消息的 ID 和用户输入的相同字符串均不应触发绑定。
    ordinary = {"type": "message", "role": "user", "id": item["id"], "content": item["id"]}
    assert (await client.post("/v1/responses", json={"input": [ordinary]})).status_code == 200
    assert sent[-1][0] != sent[0][0]
    assert pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
async def test_stream_with_split_identifiers_without_response_id(service) -> None:
    """流中只有 added 带 ID、done 带密文，即使最终响应缺少 ID 也能按任一字段续接。"""
    client, _, sent, replies = service
    by_id = {"type": "reasoning", "id": "rs_split"}
    by_content = {"type": "reasoning", "encrypted_content": "opaque_split"}
    replies.append(events(
        {"type": "response.output_item.added", "item": by_id},
        {"type": "response.output_item.done", "item": by_content},
        {"type": "response.completed", "response": {"status": "completed"}},
    ))
    first = await client.post("/v1/responses", json={"input": "开始", "stream": True})
    assert "response.completed" in first.text
    for field in (by_id, by_content):
        assert (await client.post("/v1/responses", json={"input": [field]})).status_code == 200
    assert len(sent) == 3 and len({name for name, _ in sent}) == 1


@pytest.mark.asyncio
async def test_rate_limit_does_not_move_reasoning_to_another_account(service, monkeypatch: pytest.MonkeyPatch) -> None:
    """绑定账号遭到上游限流时，保留 429 并只查询原账号额度。"""
    client, pool, sent, replies = service
    first = await client.post("/v1/responses", json={"input": "开始"})
    refreshed = []

    async def refresh(key: str) -> None:
        """模拟额度检查，禁止触发真实登录或额度查询。"""
        refreshed.append(key)

    monkeypatch.setattr(pool, "refresh_account", refresh)
    replies.append(httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}}))
    result = await client.post("/v1/responses", json={"input": first.json()["output"]})
    assert result.status_code == 429 and refreshed == [pool.bindings.lookup(first.json()["id"])]
    assert len(sent) == 2 and sent[0][0] == sent[1][0]
    assert pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
async def test_conflicting_or_missing_bindings_fail_before_dispatch(service) -> None:
    """跨账号混合历史、未知上下文与失效的显式响应链不发送给上游。"""
    client, pool, sent, _ = service
    for text in ("甲", "乙"):
        assert (await client.post("/v1/responses", json={"input": text})).status_code == 200
    first, second = (reasoning(name) for name, _ in sent)
    assert first != second
    for payload in (
        {"input": [first, second]},
        {"input": [{**first, "encrypted_content": second["encrypted_content"]}]},
        {"input": [second], "previous_response_id": "resp_1"},
        {"input": [first], "previous_response_id": "resp_missing"},
        {"input": [reasoning("unknown")]},
    ):
        result = await client.post("/v1/responses", json=payload)
        assert result.status_code == 409 and "新会话" in result.json()["error"]["message"]
        assert "rs_" not in result.text and "opaque_" not in result.text
    assert len(sent) == 2 and pool.scheduler.active_snapshot()[0] == 0
    # 旧项可以靠有效的显式绑定或同一历史中的已知项续接，但不从输入写入新绑定。
    old = reasoning("old")
    for payload in ({"input": [old], "previous_response_id": "resp_1"}, {"input": [old, first]}):
        assert (await client.post("/v1/responses", json=payload)).status_code == 200
        assert sent[-1][0] == sent[0][0] and "previous_response_id" not in sent[-1][1]
    assert not pool.bindings.lookup_reasoning(reasoning_keys([old]))


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_disabled_original_account_does_not_fall_back(service, stream: bool) -> None:
    """禁用原账号后，通过 JSON 或流式错误提示重新开会话，不换号。"""
    client, pool, sent, _ = service
    first = await client.post("/v1/responses", json={"input": "开始"})
    await pool.store.update(pool.bindings.lookup(first.json()["id"]), enabled=False)
    result = await client.post("/v1/responses", json={"input": first.json()["output"], "stream": stream})
    if stream:
        assert result.text.endswith("data: [DONE]\n\n")
        error = json.loads(result.text.splitlines()[0].removeprefix("data: "))["error"]
        assert error["status_code"] == 409
    else:
        assert result.status_code == 409
        error = result.json()["error"]
    assert "原会话" in error["message"] and "新会话" in error["message"]
    assert len(sent) == 1 and pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_unfinished_events_never_create_bindings(service, stream: bool) -> None:
    """中途结束时，不使用已输出的推理项建立会话。"""
    client, pool, sent, replies = service
    item = reasoning("partial")
    replies.append(events({"type": "response.output_item.done", "item": item}))
    result = await client.post("/v1/responses", json={"input": "开始", "stream": stream})
    assert "error" in result.text and len(sent) == 1
    assert not pool.bindings.lookup_reasoning(reasoning_keys([item]))
    assert pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
async def test_upstream_validation_error_is_not_replayed_or_logged_verbatim(service, tmp_path: Path) -> None:
    """原账号仍无法验证时保留错误码，无自动重试或包含推理项的错误日志。"""
    client, _, sent, replies = service
    first = await client.post("/v1/responses", json={"input": "开始"})
    replies.append(events({"type": "error", "code": "invalid_encrypted_content", "message": "rs_private"}))
    result = await client.post("/v1/responses", json={"input": first.json()["output"]})
    assert result.status_code == 400 and result.json()["error"]["code"] == "invalid_encrypted_content"
    assert "新会话" in result.text and "rs_private" not in result.text
    assert len(sent) == 2 and sent[0][0] == sent[1][0]
    assert "rs_private" not in (tmp_path / "logs" / "requests.jsonl").read_text()
