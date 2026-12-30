"""用两个模拟账号验证 Responses 请求的推理项归属，隔离真实账号和上游。"""

import asyncio
import json
import sqlite3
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
@pytest.mark.parametrize("stream", [False, True])
async def test_stream_with_split_identifiers_without_response_id(service, stream: bool) -> None:
    """流中只有 added 带 ID、done 带密文，即使最终响应缺少 ID 也能按任一字段续接。"""
    client, _, sent, replies = service
    by_id = {"type": "reasoning", "id": "rs_split"}
    by_content = {"type": "reasoning", "encrypted_content": "opaque_split"}
    replies.append(events(
        {"type": "response.output_item.added", "item": by_id},
        {"type": "response.output_item.done", "item": by_content},
        {"type": "response.completed", "response": {"status": "completed"}},
    ))
    first = await client.post("/v1/responses", json={"input": "开始", "stream": stream})
    assert first.status_code == 200
    info = (await client.get("/admin/requests")).json()["items"][0]["binding"]
    assert info["output_reasoning"] and info["output_keys"] == 2
    assert not info["has_response_id"] and info["write"] == "saved"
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
    logs = (await client.get("/admin/requests")).json()["items"]
    assert logs[0]["binding"]["matched"] == 2 and logs[0]["binding"]["input_keys"] == 4
    assert {row["binding"]["lookup"] for row in logs if row["status_code"] == 409} == {
        "conflict", "previous_unresolved", "missing",
    }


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


def conversation() -> list[dict]:
    """同时包含可见对话、推理和已完成的并行工具调用。"""
    return [
        {"role": "developer", "content": "保留指令"},
        {"role": "user", "content": "读取两个文件"},
        reasoning("start"),
        {"type": "message", "role": "assistant", "id": "msg_first", "content": "开始读取"},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read", "arguments": "{}"},
        {"type": "custom_tool_call", "id": "ct_1", "call_id": "call_2", "name": "more", "input": "file"},
        {"type": "custom_tool_call_output", "call_id": "call_2", "output": "第二份结果"},
        {"type": "function_call_output", "call_id": "call_1", "output": "第一份结果"},
        {"role": "user", "content": "继续总结"},
    ]


def set_quota(pool, key: str, *, short: int = 80, week: int = 80) -> None:
    """向调度器提供仍在有效期的两个主额度窗口。"""
    pool._apply_usage(pool.runtimes[key], {"rateLimit": {"allowed": True, "windows": [
        {"limitWindowSeconds": 18000, "remainingPercent": short, "resetAt": 4_102_444_800},
        {"limitWindowSeconds": 604800, "remainingPercent": week, "resetAt": 4_102_444_800},
    ]}})


def bind_first(pool) -> tuple[str, str]:
    """原会话和无关会话都属于首个账号，另一个账号可用于接续。"""
    source, target = pool.runtimes
    pool.bindings.bind("resp_start", source, item_keys=reasoning_keys([reasoning("start")]))
    pool.bindings.bind("resp_other", source, item_keys=reasoning_keys([reasoning("other")]))
    return source, target


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("window", ["Weekly", "5h"])
async def test_quota_switch_preserves_visible_history_and_is_sticky(service, stream: bool, window: str) -> None:
    """预先耗尽时跳过原账号，保持模型、指令、工具配对，日志和后续请求归新账号。"""
    client, pool, sent, replies = service
    source, target = bind_first(pool)
    set_quota(pool, source, short=0, week=0 if window == "Weekly" else 30)
    replies.append(events(
        {"type": "response.output_item.done", "item": reasoning("new")},
        {"type": "response.completed", "response": {
            "id": "resp_new", "usage": {"input_tokens": 42, "output_tokens": 7, "total_tokens": 49},
        }},
    ))
    payload = {
        "input": conversation(), "model": "test", "reasoning": {"effort": "high"},
        "instructions": "原始指令", "previous_response_id": "resp_start", "stream": stream,
    }
    result = await client.post("/v1/responses", json=payload)
    assert result.status_code == 200 and "resp_new" in result.text
    assert len(sent) == 1 and pool.bindings.lookup("resp_new") == target
    forwarded = sent[0][1]
    assert forwarded["model"] == "test" and forwarded["reasoning"]["effort"] == "high"
    assert forwarded["instructions"] == "原始指令" and "previous_response_id" not in forwarded
    assert [item.get("role") for item in forwarded["input"]] == [
        "developer", "user", "assistant", None, None, None, None, "user",
    ]
    assert not any("id" in item or "encrypted_content" in item for item in forwarded["input"])
    assert [i["call_id"] for i in forwarded["input"] if "call_id" in i] == ["call_1", "call_2", "call_2", "call_1"]
    assert forwarded["input"][-2]["output"] == "第一份结果"
    logs = (await client.get("/admin/requests")).json()["items"]
    assert len(logs) == 1 and logs[0]["usage"]["total"] == 49
    assert logs[0]["switched_from"] == source and logs[0]["account_key"] == target
    assert logs[0]["switch_reason"] == window and "opaque_start" not in json.dumps(logs)

    # 原账号额度恢复后仍使用接续账号，同时剔除旧密文，保留接续账号的推理项。
    set_quota(pool, source)
    history = [*conversation(), reasoning("new"), {"role": "assistant", "content": "完成"}]
    follow = await client.post("/v1/responses", json={"input": history, "previous_response_id": "resp_new"})
    assert follow.status_code == 200 and sent[-1][0] == sent[0][0]
    assert [i for i in sent[-1][1]["input"] if i.get("type") == "reasoning"] == [reasoning("new")]
    assert "switched_from" not in (await client.get("/admin/requests")).json()["items"][0]
    # 没有新的推理输出时，客户端只回放旧项也不能回到旧账号。
    assert (await client.post("/v1/responses", json={"input": conversation()})).status_code == 200
    assert sent[-1][0] == sent[0][0]
    # 旧响应 ID 仍归原账号生成，不能把一句增量当作已经重建的可见对话。
    incomplete = await client.post("/v1/responses", json={"input": "继续", "previous_response_id": "resp_start"})
    assert incomplete.status_code == 409 and len(sent) == 3
    assert pool.bindings.resolve("resp_other", set()).account_key == source
    assert pool.bindings.lookup_reasoning(reasoning_keys([reasoning("start")])) == {source}
    assert pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("mode", ["frequency", "header", "refresh", "explicit", "started"])
async def test_quota_switch_after_upstream_error(service, monkeypatch, stream: bool, mode: str) -> None:
    """收到 429 时仅明确的用量耗尽可以接续，临时限流和已有输出不会重放。"""
    client, pool, sent, replies = service
    source, target = bind_first(pool)

    async def refresh(key: str) -> None:
        """模拟查询确认额度，避免访问真实账号。"""
        assert key == source
        if mode == "refresh":
            set_quota(pool, key, short=0)

    monkeypatch.setattr(pool, "refresh_account", refresh)
    if mode == "started":
        replies.append(events(
            {"type": "response.output_text.delta", "delta": "已开始"},
            {"type": "error", "code": "usage_limit_reached", "message": "用量不足"},
        ))
    elif mode == "explicit":
        replies.append(events({"type": "error", "error": {"type": "usage_limit_reached", "message": "用量不足"}}))
    else:
        headers = {} if mode != "header" else {
            "x-codex-secondary-window-minutes": "10080", "x-codex-secondary-used-percent": "100",
            "x-codex-secondary-reset-after-seconds": "6000",
        }
        replies.append(httpx.Response(429, headers=headers, json={"error": {"code": "rate_limit_exceeded"}}))
    result = await client.post("/v1/responses", json={"stream": stream, "input": conversation()})
    assert reasoning("start") in sent[0][1]["input"]
    if mode in ("frequency", "started"):
        assert len(sent) == 1 and "error" in result.text
        assert pool.bindings.resolve("resp_start", set()).account_key == source
    else:
        assert len(sent) == 2 and sent[0][0] != sent[1][0]
        assert "error" not in result.text and "opaque_start" not in json.dumps(sent[1][1])
        row = (await client.get("/admin/requests")).json()["items"][0]
        assert row["account_key"] == target and row["switched_from"] == source and row["quota"] is None
        assert row["switch_reason"] == {"header": "Weekly", "refresh": "5h", "explicit": "quota"}[mode]
    assert pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
async def test_incomplete_history_or_no_backup_never_moves_binding(service) -> None:
    """没有可见历史、工具未配对、账号私有引用或没有可用额度时明确报错并保留原链。"""
    client, pool, sent, _ = service
    source, target = bind_first(pool)
    set_quota(pool, source, week=0)
    for history in (
        "继续", [reasoning("start")], conversation()[:-2], conversation()[5:],
        [*conversation(), {"type": "item_reference", "id": "msg_external"}],
        [*conversation(), {"type": "compaction", "encrypted_content": "private"}],
        [*conversation(), {"role": "user", "content": [{"type": "input_file", "file_id": "file_x"}]}],
    ):
        result = await client.post("/v1/responses", json={"previous_response_id": "resp_start", "input": history})
        assert result.status_code == 409 and "完整" in result.text
    set_quota(pool, target, short=0)
    result = await client.post("/v1/responses", json={"input": conversation()})
    assert result.status_code == 429 and "等待额度重置" in result.text
    assert pool.bindings.resolve(None, reasoning_keys(conversation())).account_key == source
    assert sent == [] and pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
async def test_second_move_and_failed_stream_preserve_session(service) -> None:
    """切换中断时不登记新账号。随后成功切换两次，老推理项也能找到当前账号。"""
    client, pool, sent, replies = service
    source, second = bind_first(pool)
    set_quota(pool, source, short=0)
    replies.append(events({"type": "response.output_item.done", "item": reasoning("aborted")}))
    failed = await client.post("/v1/responses", json={"input": conversation(), "stream": True})
    assert "error" in failed.text and pool.bindings.resolve(None, reasoning_keys(conversation())).account_key == source
    assert not pool.bindings.lookup_reasoning(reasoning_keys([reasoning("aborted")]))
    replies.append(httpx.Response(200, json={"id": "resp_second", "output": [reasoning("second")]}))
    assert (await client.post("/v1/responses", json={"input": conversation()})).status_code == 200
    set_quota(pool, second, week=0)
    credentials = CodexCredentials("c", "fake-refresh", 4_102_444_800_000, "account-c")
    third = await pool.store.import_credentials(credentials, source="web-oauth")
    pool._rebuild_runtimes()
    pool.runtimes[third.key].models.update((ModelCatalogEntry("test", "测试"),))
    history = [*conversation(), reasoning("second")]
    result = await client.post("/v1/responses", json={"input": history, "previous_response_id": "resp_second"})
    assert result.status_code == 200 and sent[-1][0] == "c"
    assert not any(i.get("type") == "reasoning" for i in sent[-1][1]["input"])
    assert pool.bindings.resolve("resp_second", reasoning_keys(conversation())).account_key == third.key
    assert pool.bindings.resolve(None, reasoning_keys([reasoning("other")])).account_key == source
    assert pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_parallel_followups_wait_for_one_switch(service, monkeypatch, missing: bool) -> None:
    """并行重建或换号只让一个请求选账号，等待者不占槽，完成后复用结果。"""
    client, pool, sent, _ = service
    if not missing:
        source, second = bind_first(pool)
        set_quota(pool, source, week=0)
    third = await pool.store.import_credentials(
        CodexCredentials("c", "fake-refresh", 4_102_444_800_000, "account-c"), source="web-oauth",
    )
    pool._rebuild_runtimes()
    pool.runtimes[third.key].models.update((ModelCatalogEntry("test", "测试"),))
    started, finish = asyncio.Event(), asyncio.Event()
    create = pool._create_with_authorizations

    async def pause(runtime, payload):
        """首个接续请求在上游阻塞，另一个账号仍有空闲槽。"""
        started.set()
        await finish.wait()
        return await create(runtime, payload)

    monkeypatch.setattr(pool, "_create_with_authorizations", pause)
    data = {"input": conversation()}
    if missing:
        data["previous_response_id"] = "resp_start"
    first = asyncio.create_task(client.post("/v1/responses", json=data))
    await asyncio.wait_for(started.wait(), timeout=2)
    follow = asyncio.create_task(client.post("/v1/responses", json={
        "input": conversation(), "previous_response_id": "resp_start",
    }))
    try:
        await asyncio.sleep(0)
        assert pool.scheduler.active_snapshot()[0] == 1
    finally:
        finish.set()
        results = await asyncio.wait_for(asyncio.gather(first, follow), timeout=2)
    assert all(r.status_code == 200 for r in results)
    assert len(sent) == 2 and sent[0][0] == sent[1][0]
    logs = (await client.get("/admin/requests")).json()["items"]
    assert logs[0]["account_key"] == logs[1]["account_key"]
    if missing:
        assert sum(row["binding"]["rebuilt"] for row in logs) == 1
        assert {row["binding"]["lookup"] for row in logs} == {"missing", "route"}
        assert all("opaque_start" not in str(body) for _, body in sent)
    else:
        assert sum("switched_from" in row for row in logs) == 1
        assert logs[0]["account_key"] in {second, third.key}
    assert pool.scheduler.active_snapshot()[0] == 0


@pytest.mark.asyncio
async def test_switch_checks_model_and_excludes_expired_reading(service) -> None:
    """已重置的旧快照不触发接续，无模型权限时不得换成另一个模型。"""
    client, pool, sent, _ = service
    source, target = bind_first(pool)
    pool._apply_usage(pool.runtimes[source], {"rateLimit": {"windows": [
        {"limitWindowSeconds": 18000, "remainingPercent": 0, "resetAt": 1},
    ]}})
    assert (await client.post("/v1/responses", json={"input": conversation()})).status_code == 409
    set_quota(pool, source, short=0)
    pool.runtimes[target].models.update((ModelCatalogEntry("another", "其他模型"),))
    result = await client.post("/v1/responses", json={"input": conversation()})
    assert result.status_code == 400 and result.json()["error"]["code"] == "model_not_found"
    assert not sent and pool.bindings.resolve("resp_start", set()).account_key == source


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_missing_binding_rebuild_and_followup(service, tmp_path, stream: bool) -> None:
    """未知推理只用于查找接续目标，永远不归到重建后的账号。"""
    client, pool, sent, replies = service
    output = reasoning("fresh")
    replies.append(httpx.Response(200, json={"id": "resp_fresh", "output": [output]}))
    data = {
        "input": conversation(), "stream": stream, "previous_response_id": "resp_unknown",
        "instructions": "保留请求指令", "reasoning": {"effort": "high"},
    }
    result = await client.post("/v1/responses", json=data)
    assert result.status_code == 200 and "error" not in result.text
    name, body = sent[0]
    assert "previous_response_id" not in body and body["instructions"] == "保留请求指令"
    assert body["model"] == "test" and body["reasoning"]["effort"] == "high"
    assert all("id" not in item and item.get("type") != "reasoning" for item in body["input"])
    assert [item["call_id"] for item in body["input"] if "call_id" in item] == [
        "call_1", "call_2", "call_2", "call_1",
    ]
    row = (await client.get("/admin/requests")).json()["items"][0]
    assert "switched_from" not in row and row["account_key"] == pool.bindings.lookup("resp_fresh")
    assert row["binding"] == {
        "previous": "missing", "input_keys": 2, "matched": 0, "expired": 0, "failed_keys": 0, "lookup": "missing",
        "blocked": None, "output_reasoning": True, "output_keys": 2, "has_response_id": True,
        "write": "saved", "rebuilt": True,
    }
    assert not pool.bindings.lookup("resp_unknown")
    assert not pool.bindings.lookup_reasoning(reasoning_keys(conversation()))
    assert pool.bindings.lookup_reasoning(reasoning_keys([output])) == {row["account_key"]}
    # 重放完整历史只转发新账号产生的推理，旧响应 ID 不能单独替代历史。
    for payload in (
        {"input": conversation()},
        {"input": [*conversation(), output], "previous_response_id": "resp_fresh"},
        {"input": [i for i in conversation() if i.get("type") != "reasoning"], "previous_response_id": "resp_unknown"},
    ):
        assert (await client.post("/v1/responses", json=payload)).status_code == 200
        assert sent[-1][0] == name and "opaque_start" not in str(sent[-1])
        assert (output in sent[-1][1]["input"]) == (output in payload["input"])
        info = (await client.get("/admin/requests")).json()["items"][0]["binding"]
        assert info["lookup"] == "route" and not info["rebuilt"]
    short = await client.post("/v1/responses", json={"previous_response_id": "resp_unknown", "input": "继续"})
    assert short.status_code == 409 and len(sent) == 4
    # 日志沿用已有的请求 ID 字段，诊断不含任何原始标识或摘要。
    persisted = (tmp_path / "logs" / "requests.jsonl").read_text()
    for value in ("resp_unknown", "rs_start", "opaque_start", "rs_fresh", "opaque_fresh", "保留请求指令",
                  "第一份结果", *reasoning_keys(conversation()), *reasoning_keys([output])):
        assert value not in persisted


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_missing_binding_block_reasons(service, stream: bool) -> None:
    """选账号前的 409 也有诊断，不编造账号、输出和过期原因。"""
    client, _, sent, _ = service
    for history, reason in (
        ("继续", "messages"),
        ([reasoning("unknown"), {"role": "user", "content": "继续"}], "messages"),
        ([{"role": "user", "content": " "}, {"role": "assistant", "content": "回复"}], "messages"),
        (conversation()[:-2], "tools"),
        ([*conversation(), {"type": "compaction", "encrypted_content": "private"}], "compaction"),
        ([*conversation(), {"type": "item_reference", "id": "msg_private"}], "private_reference"),
        ([*conversation()[:7], {**conversation()[7], "output": [{"file_id": "file_private"}]}], "private_reference"),
        ([*conversation(), {"type": "private_item"}], "unsupported"),
    ):
        response = await client.post("/v1/responses", json={
            "previous_response_id": "resp_missing", "input": history, "stream": stream,
        })
        assert "新会话" in response.text and "previous_response_account_unavailable" in response.text
        row = (await client.get("/admin/requests")).json()["items"][0]
        assert row["status_code"] == 409 and row["account_key"] is None
        info = row["binding"]
        assert info["lookup"] == "missing" and info["previous"] == "missing" and not info["expired"]
        assert info["blocked"] == reason and not info["rebuilt"]
        assert info["output_reasoning"] is None and info["write"] == "not_completed"
    assert not sent


@pytest.mark.asyncio
async def test_expired_binding_and_cleanup_evidence(service) -> None:
    """真实过期记录可定位原因，清理后不得误称过期或断言此前写入失败。"""
    client, pool, sent, _ = service
    pool.bindings.clock = lambda: 100
    bind_first(pool)
    pool.bindings.clock = lambda: 100 + pool.bindings.ttl_seconds
    data = {"input": [reasoning("start")], "previous_response_id": "resp_start"}
    for previous, count in (("expired", 2), ("missing", 0)):
        result = await client.post("/v1/responses", json=data)
        assert result.status_code == 409
        info = (await client.get("/admin/requests")).json()["items"][0]["binding"]
        assert info["previous"] == previous and info["expired"] == count and info["matched"] == 0
        pool.bindings.cleanup()
    assert not sent
    # 单独提供已失效的上一轮响应 ID 时，完整历史也可重建。
    data["input"] = [i for i in conversation() if i.get("type") != "reasoning"]
    assert (await client.post("/v1/responses", json=data)).status_code == 200
    assert (await client.get("/admin/requests")).json()["items"][0]["binding"]["rebuilt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_binding_write_error_does_not_repeat_or_publish_success(service, monkeypatch, stream: bool) -> None:
    """写入故障不能重试已执行过的操作，失败原因只记录安全枚举。"""
    client, pool, sent, _ = service

    def fail(*args, **kwargs):
        """模拟带敏感细节的存储故障。"""
        raise sqlite3.OperationalError("private-database-data")

    monkeypatch.setattr(pool.bindings, "bind", fail)
    response = await client.post("/v1/responses", json={"input": conversation(), "stream": stream})
    assert response.status_code == 200 and "resp_1" in response.text
    row = (await client.get("/admin/requests")).json()["items"][0]
    assert row["binding"]["write"] == "failed" and not row["binding"]["rebuilt"]
    assert row["binding"]["output_reasoning"] and row["binding"]["output_keys"] == 2
    assert len(sent) == 1 and "private-database-data" not in str(row)
    assert pool.bindings.resolve(None, reasoning_keys(conversation())).account_key is None
    # 用同一轮真实输出回查，不能把无关会话、历史输入或失败的输出归到某个账号。
    follow = await client.post("/v1/responses", json={
        "input": [reasoning(sent[0][0]), reasoning("unrelated")], "previous_response_id": "resp_1",
    })
    assert follow.status_code == 409 and len(sent) == 1
    info = (await client.get("/admin/requests")).json()["items"][0]["binding"]
    assert info["previous"] == "write_failed" and info["failed_keys"] == 2 and info["input_keys"] == 4
    assert info["matched"] == 0 and info["lookup"] == "missing"
    monkeypatch.setattr(pool.bindings, "_reasoning_rows", fail)
    response = await client.post("/v1/responses", json={"input": conversation()})
    row = (await client.get("/admin/requests")).json()["items"][0]
    assert response.status_code == 500 and len(sent) == 1 and row["binding"]["lookup"] == "read_failed"
    assert "private-database-data" not in str(row) + response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_binding_incomplete_stream_and_output_variants(service, stream: bool) -> None:
    """区分中断时见过推理项、仅响应 ID、无标识推理和未提供任何标识。"""
    client, pool, _, replies = service
    replies.append(events({"type": "response.output_item.added", "item": reasoning("partial")}))
    response = await client.post("/v1/responses", json={"input": conversation(), "stream": stream})
    assert "error" in response.text
    info = (await client.get("/admin/requests")).json()["items"][0]["binding"]
    assert info["output_reasoning"] and info["write"] == "not_completed" and not info["rebuilt"]
    assert pool.bindings.resolve(None, reasoning_keys(conversation())).account_key is None
    for data, response, has_reasoning, write in (
        ("测试", {"id": "resp_only", "output": []}, False, "saved"),
        ("测试", {"output": [{"type": "reasoning"}]}, True, "no_keys"),
        (conversation(), {"output": []}, False, "route_only"),
    ):
        replies.append(httpx.Response(200, json=response))
        await client.post("/v1/responses", json={"input": data, "stream": stream})
        info = (await client.get("/admin/requests")).json()["items"][0]["binding"]
        assert info["output_reasoning"] is has_reasoning and info["output_keys"] == 0
        assert info["has_response_id"] == ("id" in response) and info["write"] == write
        assert info["rebuilt"] == (write == "route_only")


@pytest.mark.asyncio
async def test_rebuild_conflicts_and_disabled_account_never_reassign(service) -> None:
    """可见历史不能覆盖已知冲突，停用重建目标后也不能偷偷再选账号。"""
    client, pool, sent, _ = service
    source, target = bind_first(pool)
    pool.bindings.bind("resp_conflict", target, item_keys=reasoning_keys([reasoning("conflict")]))
    for data in (
        {"input": [*conversation(), reasoning("conflict")]},
        {"input": conversation(), "previous_response_id": "resp_missing"},
    ):
        assert (await client.post("/v1/responses", json=data)).status_code == 409
    history = [reasoning("unknown") if i.get("type") == "reasoning" else i for i in conversation()]
    assert (await client.post("/v1/responses", json={"input": history})).status_code == 200
    owner = pool.bindings.lookup("resp_1")
    assert owner in (source, target)
    await pool.store.update(owner, enabled=False)
    assert (await client.post("/v1/responses", json={"input": history})).status_code == 409
    assert len(sent) == 1


def test_binding_diagnostics_ignore_unknown_and_invalid_log_fields(tmp_path) -> None:
    """旧日志仍可读，拒绝把未知字段、类型不符或非法枚举透传给控制台。"""
    from codex_api_service.request_log import RequestLogStore

    path = tmp_path / "requests.jsonl"
    row = {
        "id": "request", "method": "POST", "path": "/v1/responses", "timestamp": "2026-12-30T00:00:00Z",
        "status_code": 200, "duration_ms": 2,
    }
    info = {"lookup": "new", "write": "saved", "extra": "opaque_missing"}
    path.write_text("".join(json.dumps({**row, **more}) + "\n" for more in (
        {}, {"binding": info}, {"binding": {**info, "matched": "rs_secret"}},
        {"binding": {**info, "write": "rs_other"}},
    )))
    logs = RequestLogStore(path=path).list_recent()
    assert len(logs) == 4 and sum("binding" in log for log in logs) == 1
    assert "rs_" not in str(logs) and "opaque_missing" not in str(logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_binding_failures_link_original_log_across_restarts(service, stream, tmp_path) -> None:
    """模拟真实 SQLite 写锁与两次重启，跨分页定位原日志，限制账号范围，验证到期与脱敏。"""
    from codex_api_service.response_bindings import ResponseBindingStore

    client, pool, sent, _ = service
    path = pool.bindings.path
    now = [1000.0]
    pool.bindings.clock = lambda: now[0]
    pool.bindings._connection.execute("PRAGMA busy_timeout = 5")
    with sqlite3.connect(path) as lock:
        lock.execute("BEGIN IMMEDIATE")
        response = await client.post("/v1/responses", json={"input": "不记录正文", "stream": stream})
    assert response.status_code == 200 and "resp_1" in response.text and len(sent) == 1
    origin = (await client.get("/admin/requests?limit=1")).json()["items"][0]
    assert origin["binding"]["write_error"] == "locked" and origin["binding"]["evidence_saved"]
    pool.bindings.close()
    now[0] += 60
    pool.bindings = ResponseBindingStore(path, clock=lambda: now[0])
    payload = {"input": [reasoning(sent[0][0])], "previous_response_id": "resp_1", "stream": stream}
    replay = await client.post("/v1/responses", json=payload)
    assert "previous_response_account_unavailable" in replay.text and len(sent) == 1
    current = (await client.get("/admin/requests?limit=1")).json()["items"][0]
    assert current["id"] != origin["id"] and current["account_key"] is None
    assert current["binding"]["previous"] == "write_failed" and current["binding"]["failed_keys"] == 2
    pool.bindings.close()
    pool.bindings = ResponseBindingStore(path, clock=lambda: now[0])
    url = f"/admin/requests/{current['id']}/binding-failures"
    result = (await client.get(url)).json()
    assert result["items"] == [{
        "failed_at": 1000, "reason": "locked", "account_key": origin["account_key"], "entry": origin,
    }]
    for value in ("不记录正文", "opaque_", "rs_", *reasoning_keys(payload["input"])):
        assert value not in str(result)
    for value in ("不记录正文", "opaque_", "rs_", "resp_1"):
        assert value.encode() not in pool.bindings.failures.path.read_bytes()
    # 原账号不再可见时，不能从一条无账号的 409 查到该账号的信息。
    runtime = pool.runtimes[origin["account_key"]]
    runtime.status = "login_required"
    assert (await client.get(url)).json()["items"] == []
    runtime.status = "available"
    now[0] = 1000 + 15 * 86400
    assert (await client.get(url)).json()["items"] == []
    assert "output_hash" not in (tmp_path / "logs" / "requests.jsonl").read_text()
