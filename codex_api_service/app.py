"""FastAPI 应用入口和 OpenAI-compatible 路由。"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .admin import patch_config_file, safe_config_snapshot
from .anthropic_compat import (
    anthropic_content_block_start_sse,
    anthropic_content_block_stop_sse,
    anthropic_error_sse,
    anthropic_message_delta_sse,
    anthropic_message_id_from_response,
    anthropic_message_start_sse,
    anthropic_message_stop_sse,
    anthropic_messages_to_codex_input,
    anthropic_tool_choice_to_codex_tool_choice,
    anthropic_tool_use_delta_sse,
    anthropic_tool_use_start_sse,
    anthropic_tools_to_codex_tools,
    anthropic_text_delta_sse,
    build_anthropic_message,
    codex_event_function_call,
)
from .auth import CodexAuth, credentials_expired_or_near
from .binding_diagnostics import BindingDiagnostics
from .codex_client import (
    CodexClient,
    CodexHTTPStatusError,
    CodexUnexpectedResponseError,
    _codex_client_version,
    codex_event_error,
)
from .codex_usage import CodexUsageFetchError, fetch_codex_usage_snapshot
from .config import AppConfig, load_config
from .dashboard_summary import summarize_request_logs
from .model_catalog import (
    CodexModelCatalog,
    ModelCatalogSnapshot,
    anthropic_model_list_response,
    build_anthropic_aliases,
    model_from_anthropic_alias,
    model_list_response,
)
from .openai_compat import (
    InvalidChatImageError,
    build_chat_completion,
    build_chat_delta_sse,
    build_chat_finish_sse,
    build_chat_tool_call_sse,
    build_chat_usage_sse,
    build_response_object,
    chat_messages_to_codex_input,
    codex_event_completed_response,
    codex_event_text_delta,
    encode_sse,
    normalize_responses_input,
    openai_tool_choice_to_codex_tool_choice,
    openai_tools_to_codex_tools,
    response_stream_event,
)
from .oauth_pool import OAuthAccountPool
from .request_log import RequestLogStore
from .request_statistics import estimate_revision, request_estimates, request_statistics
from .request_quota import RequestQuota
from .request_policy import resolve_request_policy
from .usage_log import UsageLogger


def create_app(
    *,
    config: AppConfig | None = None,
    codex_client: Any | None = None,
    model_catalog: Any | None = None,
    model_catalog_runner: Any | None = None,
) -> FastAPI:
    """创建 FastAPI 应用，测试可注入 fake Codex client。"""
    # 未显式传入配置时，从当前项目根目录加载 config.yaml。
    app_config = config or load_config()
    # 注入单客户端的场景也把认证文件落在项目账号库内，不再暴露旧路径配置。
    account_store_path = app_config.auth.account_store_path or app_config.project_root / ".codex-oauth"
    auth = CodexAuth(
        auth_path=account_store_path / "single-account-auth.json",
        import_auth_path=app_config.auth.import_auth_path,
    )
    account_pool = None if codex_client is not None else OAuthAccountPool(config=app_config)
    client = codex_client or account_pool
    usage_logger = UsageLogger(project_root=app_config.project_root, usage_config=app_config.usage)
    request_log = RequestLogStore(
        path=app_config.project_root / "logs" / "requests.jsonl",
        usage_path=app_config.usage.path,
    )
    catalog = model_catalog or CodexModelCatalog(config_getter=lambda: app_config, runner=model_catalog_runner)

    async def current_models(*, refresh: bool = False) -> ModelCatalogSnapshot:
        """账号池模式统一使用可调度目录，单客户端沿用原来的目录提供者。"""
        if account_pool is not None:
            return await account_pool.model_catalog(refresh=refresh)
        return await catalog.snapshot(refresh=refresh)

    app = FastAPI(title="Codex OpenAI API Service", version="0.1.0")

    if account_pool is not None:
        @app.on_event("startup")
        async def start_oauth_account_pool() -> None:
            """服务启动时同步账号库并启动额度刷新任务。"""
            await account_pool.ensure_initialized()

        @app.on_event("shutdown")
        async def stop_oauth_account_pool() -> None:
            """服务退出时清理账号池后台任务和状态库。"""
            await account_pool.close()

    @app.exception_handler(HTTPException)
    async def openai_http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        """把 FastAPI HTTPException 统一转换成 OpenAI-compatible error envelope。"""
        if isinstance(exc.detail, dict):
            message = str(exc.detail.get("message") or json.dumps(exc.detail, ensure_ascii=False))
            error_code = exc.detail.get("code") if isinstance(exc.detail.get("code"), str) else None
            error_type = exc.detail.get("type") if isinstance(exc.detail.get("type"), str) else None
        else:
            message = str(exc.detail)
            error_code = None
            error_type = None
        return JSONResponse(
            status_code=exc.status_code,
            content=_openai_error_payload(
                message,
                exc.status_code,
                error_code=error_code,
                error_type=error_type,
            ),
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        """返回简单健康检查结果。"""
        return {"status": "ok"}

    @app.get("/v1/models")
    async def list_models(request: Request) -> dict[str, Any]:
        """返回 OpenAI-compatible 模型列表。"""
        _require_local_auth(request, app_config)
        started = time.perf_counter()
        snapshot = await current_models()
        _require_model_catalog(snapshot)
        response_body = model_list_response(snapshot)
        request_log.record(
            method="GET",
            path="/v1/models",
            model=None,
            status_code=200,
            duration_ms=_duration_ms(started),
            client_ip=_request_client_ip(request),
        )
        return response_body

    @app.get("/anthropic/v1/models")
    async def anthropic_model_discovery(request: Request) -> dict[str, Any]:
        """返回 Anthropic 网关模型发现所需的模型列表。"""
        _require_local_auth(request, app_config)
        started = time.perf_counter()
        snapshot = await current_models()
        _require_model_catalog(snapshot)
        response_body = anthropic_model_list_response(snapshot)
        request_log.record(
            method="GET",
            path="/anthropic/v1/models",
            model=None,
            status_code=200,
            duration_ms=_duration_ms(started),
            client_ip=_request_client_ip(request),
        )
        return response_body

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Any:
        """处理 OpenAI Chat Completions 请求。"""
        _require_local_auth(request, app_config)
        started = time.perf_counter()
        body = await request.json()
        model = str(body.get("model") or app_config.codex.default_model)
        payload = _chat_body_to_codex_payload(body, app_config, model)
        request_metadata = {
            **_request_policy_log_fields(body, payload),
            "client_ip": _request_client_ip(request),
        }
        if bool(body.get("stream")):
            return StreamingResponse(
                _stream_chat_completion(
                    client,
                    payload,
                    model,
                    usage_logger,
                    request_log,
                    started,
                    request_metadata,
                ),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        try:
            codex_response = await client.create_response(payload)
        except Exception as error:
            _raise_non_stream_error(
                error=error,
                method="POST",
                path="/v1/chat/completions",
                model=model,
                request_log=request_log,
                started=started,
                request_metadata=request_metadata,
                client=client,
            )
        _record_success(
            client, request_log, usage_logger, codex_response, request_metadata,
            started=started, path="/v1/chat/completions", model=model,
        )
        return JSONResponse(build_chat_completion(codex_response, model=model))

    @app.post("/v1/responses")
    async def responses(request: Request) -> Any:
        """处理 OpenAI Responses API 请求。"""
        _require_local_auth(request, app_config)
        started = time.perf_counter()
        body = await request.json()
        model = str(body.get("model") or app_config.codex.default_model)
        payload = _responses_body_to_codex_payload(body, app_config, model)
        request_metadata = {
            **_request_policy_log_fields(body, payload),
            "client_ip": _request_client_ip(request),
        }
        if bool(body.get("stream")):
            return StreamingResponse(
                _stream_response(client, payload, model, usage_logger, request_log, started, request_metadata),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        try:
            codex_response = await client.create_response(payload)
        except Exception as error:
            _raise_non_stream_error(
                error=error,
                method="POST",
                path="/v1/responses",
                model=model,
                request_log=request_log,
                started=started,
                request_metadata=request_metadata,
                client=client,
            )
        _record_success(
            client, request_log, usage_logger, codex_response, request_metadata,
            started=started, path="/v1/responses", model=model,
        )
        return JSONResponse(build_response_object(codex_response, model=model))

    @app.post("/anthropic/messages")
    @app.post("/anthropic/v1/messages")
    async def anthropic_messages(request: Request) -> Any:
        """处理 Anthropic Messages-compatible 请求。"""
        _require_local_auth(request, app_config)
        started = time.perf_counter()
        path = request.url.path
        body = await request.json()
        snapshot = await current_models()
        requested_model, codex_model = _anthropic_requested_and_codex_model(body.get("model"), snapshot, app_config)
        payload = _anthropic_body_to_codex_payload(body, app_config, codex_model)
        request_metadata = {
            **_request_policy_log_fields(body, payload),
            "client_ip": _request_client_ip(request),
        }
        if bool(body.get("stream")):
            return StreamingResponse(
                _stream_anthropic_message(
                    client,
                    payload,
                    requested_model,
                    path,
                    usage_logger,
                    request_log,
                    started,
                    request_metadata,
                ),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        try:
            codex_response = await client.create_response(payload)
        except Exception as error:
            _raise_non_stream_error(
                error=error,
                method="POST",
                path=path,
                model=requested_model,
                request_log=request_log,
                started=started,
                request_metadata=request_metadata,
                client=client,
            )
        _record_success(
            client, request_log, usage_logger, codex_response, request_metadata,
            started=started, path=path, model=requested_model, usage_model=codex_model,
        )
        return JSONResponse(build_anthropic_message(codex_response, model=requested_model))

    @app.get("/admin/config")
    async def admin_config(request: Request) -> dict[str, Any]:
        """返回控制台安全配置快照。"""
        _require_local_auth(request, app_config)
        return safe_config_snapshot(app_config)

    @app.get("/admin/models")
    async def admin_models(request: Request, refresh: bool = False) -> dict[str, Any]:
        """返回控制台模型选择器使用的动态模型目录。"""
        _require_local_auth(request, app_config)
        snapshot = await current_models(refresh=refresh)
        # 管理台需要区分账号目录为空和旧版目录服务异常，避免恢复无权限的选项。
        if account_pool is None:
            _require_model_catalog(snapshot)
        return _admin_model_catalog_response(snapshot)

    @app.patch("/admin/config")
    async def admin_config_patch(request: Request) -> dict[str, Any]:
        """写入控制台支持的配置字段。"""
        nonlocal app_config
        _require_local_auth(request, app_config)
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="config patch must be an object")
        try:
            result = patch_config_file(project_root=app_config.project_root, patch=body)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if result.get("applied") is True:
            app_config = load_config(project_root=app_config.project_root)
            if account_pool is None:
                client.config = app_config.codex
            else:
                account_pool.config = app_config
                account_pool.scheduler.global_max = app_config.concurrency.global_max
                account_pool.scheduler.queue_timeout_seconds = app_config.concurrency.queue_timeout_seconds
            usage_logger.usage_config = app_config.usage
            app.state.config = app_config
        return result

    @app.get("/admin/connections")
    def admin_connections(request: Request) -> dict[str, Any]:
        """返回当前监听配置对应的本地及局域网连接入口。"""
        _require_local_auth(request, app_config)
        return _connection_info(app_config)

    @app.get("/admin/health")
    async def admin_health(request: Request) -> dict[str, Any]:
        """返回控制台状态条需要的运行健康信息。"""
        _require_local_auth(request, app_config)
        credentials = auth.load()
        urls = _startup_urls(app_config)
        return {
            "server": urls,
            "oauth": _oauth_status(credentials),
            "usage": {
                "enabled": app_config.usage.enabled,
                "path": str(app_config.usage.path),
                "writable": _path_can_be_written(app_config.usage.path),
            },
            "ui": {"built": (_ui_static_root() / "index.html").exists()},
            "codex": {
                "client_version": _codex_client_version(),
                "default_model": app_config.codex.default_model,
                "fast_mode": app_config.codex.fast_mode,
            },
        }

    @app.post("/admin/auth/reload")
    async def admin_auth_reload(request: Request) -> Any:
        """从 Codex CLI/App 登录文件重新导入 OAuth 凭据。"""
        _require_local_auth(request, app_config)
        if account_pool is not None:
            record = await account_pool.sync_global()
            if record is None:
                return JSONResponse(
                    status_code=409,
                    content={"oauth": {"available": False, "reloaded": False}, "message": "未找到新的 Codex 登录凭据"},
                )
            return {"oauth": {"available": True, "expired": False, "reloaded": True}}
        credentials = auth.reload_import_credentials()
        if credentials is None:
            return JSONResponse(
                status_code=409,
                content={
                    "oauth": _oauth_status(None, reloaded=False),
                    "message": "未找到可用的 Codex 登录凭据，请先在 Codex CLI 或 App 完成登录",
                },
            )
        return {"oauth": _oauth_status(credentials, reloaded=True)}

    @app.get("/admin/codex/usage")
    async def admin_codex_usage(request: Request) -> dict[str, Any]:
        """返回当前 OAuth 账号的 Codex 额度状态。"""
        _require_local_auth(request, app_config)
        if account_pool is not None:
            await account_pool.ensure_initialized()
            accounts = account_pool.snapshot()["accounts"]
            usage = next((item.get("usage") for item in accounts if item.get("usage")), None)
            if isinstance(usage, dict):
                return usage
            raise HTTPException(status_code=502, detail="Codex usage status unavailable")
        try:
            return await fetch_codex_usage_snapshot(client_version=_codex_client_version())
        except CodexUsageFetchError as error:
            raise HTTPException(status_code=502, detail="Codex usage status unavailable") from error
        except Exception as error:
            raise HTTPException(status_code=502, detail="Codex usage status unavailable") from error

    @app.get("/admin/oauth/accounts")
    async def admin_oauth_accounts(request: Request) -> dict[str, Any]:
        """返回多 OAuth 账号和调度状态。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            return {
                "accounts": [],
                "dispatchRevision": 0,
                "dispatchMode": "multi",
                "singleAccountKey": None,
                "globalCurrentConcurrency": 0,
                "globalMaxConcurrency": None,
                "waitingQueueSize": 0,
            }
        await account_pool.ensure_initialized()
        return account_pool.snapshot()

    @app.post("/admin/oauth/accounts/sync")
    async def admin_oauth_accounts_sync(request: Request) -> dict[str, Any]:
        """同步当前 Codex CLI/App 登录到正确项目账号。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        await account_pool.ensure_initialized()
        record = await account_pool.sync_global()
        return {"synced": record is not None, **account_pool.snapshot()}

    @app.post("/admin/oauth/accounts/refresh")
    async def admin_oauth_accounts_refresh(request: Request) -> dict[str, Any]:
        """立即并发刷新全部启用账号的额度。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        await account_pool.ensure_initialized()
        return await account_pool.refresh_enabled_accounts()

    @app.put("/admin/oauth/dispatch")
    async def admin_oauth_dispatch_update(request: Request) -> dict[str, Any]:
        """原子保存单账户或多账户调度策略。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        await account_pool.ensure_initialized()
        body = await request.json()
        enabled_keys = body.get("enabledAccountKeys")
        try:
            return await account_pool.set_dispatch(
                mode=str(body.get("mode") or ""),
                single_account_key=body.get("singleAccountKey") if isinstance(body.get("singleAccountKey"), str) else None,
                enabled_account_keys=set(enabled_keys) if isinstance(enabled_keys, list) else None,
                # 缺少版本的旧调度草稿不能重新启用账号。
                expected_revision=body.get("dispatchRevision"),
                client_ip=_request_client_ip(request),
            )
        except OSError as error:
            raise HTTPException(status_code=500, detail="账号设置保存失败，请检查文件权限和剩余空间") from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/admin/oauth/login")
    async def admin_oauth_login_start(request: Request) -> dict[str, Any]:
        """从 Web 发起隔离的浏览器或设备码 OAuth 登录。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        body = await request.json()
        return await account_pool.login.start(device_auth=bool(body.get("deviceAuth", False)))

    @app.get("/admin/oauth/login/active")
    async def admin_oauth_login_active(request: Request) -> dict[str, Any]:
        """返回当前活动登录，供页面刷新后恢复进度。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        return {"session": account_pool.login.active()}

    @app.get("/admin/oauth/login/{session_id}")
    async def admin_oauth_login_status(session_id: str, request: Request) -> dict[str, Any]:
        """读取 Web OAuth 登录进度。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        result = account_pool.login.status(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="OAuth login session not found")
        if result["status"] == "success":
            account_pool._rebuild_runtimes()
        return result

    @app.delete("/admin/oauth/login/{session_id}")
    async def admin_oauth_login_cancel(session_id: str, request: Request) -> dict[str, Any]:
        """取消正在进行的 Web OAuth 登录。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        result = await account_pool.login.cancel(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="OAuth login session not found")
        return result

    @app.patch("/admin/oauth/accounts/{account_key}")
    async def admin_oauth_account_patch(account_key: str, request: Request) -> dict[str, Any]:
        """更新账号别名、启停状态、并发上限或权重倍率。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        body = await request.json()
        if "enabled" in body and not isinstance(body["enabled"], bool):
            raise HTTPException(status_code=409, detail="启停状态必须为布尔值")
        try:
            await account_pool.store.update(
                account_key,
                alias=body.get("alias") if "alias" in body else None,
                enabled=body.get("enabled") if "enabled" in body else None,
                expected_revision=body.get("dispatchRevision"),
                client_ip=_request_client_ip(request),
                max_concurrency=body.get("maxConcurrency", ...) if "maxConcurrency" in body else ...,
                weight_multiplier=body.get("weightMultiplier") if "weightMultiplier" in body else ...,
            )
        except KeyError as error:
            raise HTTPException(status_code=404, detail="OAuth account not found") from error
        except OSError as error:
            raise HTTPException(status_code=500, detail="账号设置保存失败，请检查文件权限和剩余空间") from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        account_pool._rebuild_runtimes()
        return account_pool.snapshot()

    @app.get("/admin/oauth/accounts/{account_key}/activation-history")
    async def admin_oauth_activation_history(account_key: str, request: Request) -> dict[str, Any]:
        """按需读取启停记录，避免轮询快照携带客户端地址。"""
        _require_local_auth(request, app_config)
        if account_pool is None or account_pool.store.get(account_key) is None:
            raise HTTPException(status_code=404, detail="OAuth account not found")
        return {"items": account_pool.store.activation_history(account_key)}

    @app.delete("/admin/oauth/accounts/{account_key}")
    async def admin_oauth_account_delete(account_key: str, request: Request) -> dict[str, Any]:
        """删除项目账号、本地认证文件和可明确归属的请求与用量日志。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        try:
            await account_pool.delete_account(account_key)
        except OSError as error:
            raise HTTPException(status_code=500, detail="账号或日志清理失败，请检查文件权限和剩余空间") from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail="OAuth account not found") from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return account_pool.snapshot()

    @app.post("/admin/oauth/accounts/{account_key}/refresh")
    async def admin_oauth_account_refresh(account_key: str, request: Request) -> dict[str, Any]:
        """立即刷新单个账号额度。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        await account_pool.ensure_initialized()
        usage = await account_pool.refresh_account(account_key, manual=True)
        if usage is None and account_pool.store.get(account_key) is None:
            raise HTTPException(status_code=404, detail="OAuth account not found")
        return account_pool.snapshot()

    @app.post("/admin/oauth/accounts/{account_key}/models/refresh")
    async def admin_oauth_models_refresh(account_key: str, request: Request) -> dict[str, Any]:
        """单独刷新选中账号的模型目录，不触发额度刷新或模型生成。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            raise HTTPException(status_code=409, detail="Multi OAuth account pool is unavailable")
        await account_pool.ensure_initialized()
        try:
            return await account_pool.refresh_models(account_key)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="OAuth account not found") from error

    @app.get("/admin/requests")
    async def admin_requests(request: Request, limit: str = "100", cursor: str | None = None) -> dict[str, Any]:
        """在工作线程读取请求元数据，提供游标时优先返回新增记录。"""
        _require_local_auth(request, app_config)
        # 与统计页使用相同的账号快照，保留原始窗口和旧版估值供客户端对照。
        accounts = account_pool.usage_for_statistics() if account_pool else []
        result = await asyncio.to_thread(
            request_log.page, limit=limit, cursor=cursor,
            account_keys={a["key"] for a in accounts} if account_pool else None,
            estimate_revision=estimate_revision(accounts),
            estimate=lambda entries, count: request_estimates(entries, count, accounts),
        )

        # 即使没有新增日志，菜单也能及时反映账号重命名、登录或失效。
        if account_pool:
            result["accounts"] = [
                {"key": a["key"], "alias": a["alias"], "plan": (a.get("usage") or {}).get("planType")}
                for a in accounts
            ]
        return result

    @app.get("/admin/requests/statistics")
    async def admin_request_statistics(request: Request) -> dict[str, Any]:
        """从完整请求历史读取各账号的独立周期统计，不触发上游额度刷新。"""
        _require_local_auth(request, app_config)
        accounts = account_pool.usage_for_statistics() if account_pool else None
        # 大文件读取和聚合放在工作线程，避免长时间阻塞转发中的请求。
        return await asyncio.to_thread(request_statistics, request_log, accounts)

    @app.get("/admin/requests/{log_id}/binding-failures")
    async def admin_binding_failures(log_id: str, request: Request) -> dict[str, Any]:
        """按需查找关联日志，和日志列表共用鉴权及已登录账号范围。"""
        _require_local_auth(request, app_config)
        if account_pool is None:
            return {"items": []}
        store = account_pool.bindings
        failures = store.failures.related(log_id, store.clock())
        if not failures:
            return {"items": []}
        entries = await asyncio.to_thread(request_log.by_ids, {log_id, *(f.log_id for f in failures)})
        accounts = {a["key"] for a in account_pool.usage_for_statistics()}
        current = entries.get(log_id)
        if not current or (current.account_key and current.account_key not in accounts):
            return {"items": []}
        items = []
        for failure in failures:
            if failure.account_key not in accounts:
                continue
            # 原日志可能延迟落盘或已经清理。只返回与故障账号一致的那一条。
            source = entries.get(failure.log_id)
            items.append({
                "account_key": failure.account_key, "failed_at": failure.failed_at,
                "reason": failure.reason,
                "entry": source.to_dict() if source and source.account_key == failure.account_key else None,
            })
        return {"items": items}

    @app.get("/admin/dashboard")
    def admin_dashboard(request: Request, range: str = "today", recent_days: int = 7) -> dict[str, Any]:
        """按完整持久化历史返回轻量看板聚合结果。"""
        _require_local_auth(request, app_config)
        try:
            return summarize_request_logs(
                request_log.list_recent(limit="all"),
                range_preset=range,
                recent_days=max(1, min(recent_days, 365)),
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/ui", response_class=HTMLResponse)
    async def ui_index() -> Any:
        """返回 React 控制台入口或构建缺失提示页。"""
        index_path = _ui_static_root() / "index.html"
        if index_path.exists():
            return FileResponse(index_path)
        return HTMLResponse(_fallback_ui_html())

    # 如果前端已经构建，挂载静态资源目录供 /ui 的 index.html 引用。
    static_root = _ui_static_root()
    assets_root = static_root / "assets"
    if assets_root.exists():
        app.mount("/assets", StaticFiles(directory=assets_root), name="ui-assets")

    # 保存配置和 client，便于调试或外部测试读取应用状态。
    app.state.config = app_config
    app.state.codex_client = client
    app.state.oauth_account_pool = account_pool
    app.state.usage_logger = usage_logger
    app.state.request_log = request_log
    app.state.model_catalog = catalog
    return app


def _require_model_catalog(snapshot: ModelCatalogSnapshot) -> None:
    """模型目录为空时返回统一 503，避免客户端拿到空选择器。"""
    if snapshot.models:
        return
    raise HTTPException(status_code=503, detail="No Codex models available")


def _admin_model_catalog_response(snapshot: ModelCatalogSnapshot) -> dict[str, Any]:
    """把内部模型目录快照转换成控制台 API 响应。"""
    body: dict[str, Any] = {
        "models": [
            {
                "id": entry.id,
                "display_name": entry.display_name,
                "default_reasoning_effort": entry.default_reasoning_effort,
                "supported_reasoning_efforts": list(entry.supported_reasoning_efforts),
                "source": entry.source,
            }
            for entry in snapshot.models
        ],
        "effective_default_model": snapshot.effective_default_model,
        "source": snapshot.source,
        "cache_state": snapshot.cache_state,
    }
    if snapshot.warning:
        body["warning"] = snapshot.warning
    return body


def _anthropic_requested_and_codex_model(
    requested_model_value: Any,
    snapshot: ModelCatalogSnapshot,
    config: AppConfig,
) -> tuple[str, str]:
    """解析 Anthropic 请求模型名，同时保留响应里的公开模型名。"""
    if requested_model_value:
        requested_model = str(requested_model_value)
        return requested_model, model_from_anthropic_alias(requested_model, snapshot)
    if snapshot.models:
        aliases = build_anthropic_aliases(snapshot)
        default_alias = aliases.public_by_real.get(snapshot.effective_default_model)
        requested_model = default_alias or aliases.public_by_real[snapshot.models[0].id]
        return requested_model, model_from_anthropic_alias(requested_model, snapshot)
    return "sonnet", config.codex.default_model


def _require_local_auth(request: Request, config: AppConfig) -> None:
    """在配置 local_api_key 时校验本地 Bearer token。"""
    api_key = config.api.local_api_key
    if not api_key:
        return
    expected = f"Bearer {api_key}"
    if request.headers.get("authorization") == expected:
        return
    if request.headers.get("x-api-key") == api_key:
        return
    raise HTTPException(status_code=401, detail="Unauthorized")


def _oauth_status(credentials: Any | None, *, reloaded: bool | None = None) -> dict[str, Any]:
    """把 OAuth 凭据转换成控制台安全状态，不暴露 token 内容。"""
    status = {
        "available": credentials is not None,
        "expired": credentials_expired_or_near(credentials) if credentials is not None else False,
    }
    if reloaded is not None:
        status["reloaded"] = reloaded
    return status


def _chat_body_to_codex_payload(body: dict[str, Any], config: AppConfig, model: str) -> dict[str, Any]:
    """把 Chat Completions 请求体转换为 Codex payload。"""
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise HTTPException(status_code=400, detail="messages must be a list")
    payload = _base_codex_payload(config, model, body)
    try:
        payload["input"] = chat_messages_to_codex_input(messages)
    except InvalidChatImageError as exc:
        # 在创建 StreamingResponse 之前校验，确保流式调用也能收到 HTTP 400。
        raise HTTPException(
            status_code=400,
            detail={"message": str(exc), "type": "invalid_request_error", "code": "invalid_image"},
        ) from exc
    tools = openai_tools_to_codex_tools(body.get("tools"))
    if tools:
        payload["tools"] = tools
    tool_choice = openai_tool_choice_to_codex_tool_choice(body.get("tool_choice"))
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    if isinstance(body.get("parallel_tool_calls"), bool):
        payload["parallel_tool_calls"] = body["parallel_tool_calls"]
    return payload


def _responses_body_to_codex_payload(body: dict[str, Any], config: AppConfig, model: str) -> dict[str, Any]:
    """把 Responses API 请求体转换为 Codex payload。"""
    if "input" not in body:
        raise HTTPException(status_code=400, detail="input is required")
    payload = _base_codex_payload(config, model, body)
    payload["input"] = normalize_responses_input(body["input"])
    # Responses 原生函数定义与 Chat 嵌套格式共用转换逻辑，避免工具参数被遗漏。
    tools = openai_tools_to_codex_tools(body.get("tools"))
    if tools:
        payload["tools"] = tools
    tool_choice = openai_tool_choice_to_codex_tool_choice(body.get("tool_choice"))
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    if isinstance(body.get("parallel_tool_calls"), bool):
        payload["parallel_tool_calls"] = body["parallel_tool_calls"]
    if isinstance(body.get("instructions"), str):
        payload["instructions"] = body["instructions"]
    if isinstance(body.get("previous_response_id"), str) and body["previous_response_id"]:
        # 仅交给本地账号池核对推理项归属，账号池在转发上游之前移除此字段。
        payload["previous_response_id"] = body["previous_response_id"]
    return payload


def _anthropic_body_to_codex_payload(body: dict[str, Any], config: AppConfig, model: str) -> dict[str, Any]:
    """把 Anthropic Messages 请求体转换为 Codex payload。"""
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise HTTPException(status_code=400, detail="messages must be a list")
    payload = _base_codex_payload(config, model, body)
    payload["input"] = anthropic_messages_to_codex_input(messages, system=body.get("system"))
    tools = anthropic_tools_to_codex_tools(body.get("tools"))
    if tools:
        payload["tools"] = tools
    tool_choice = anthropic_tool_choice_to_codex_tool_choice(body.get("tool_choice"))
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    return payload


def _base_codex_payload(config: AppConfig, model: str, body: dict[str, Any]) -> dict[str, Any]:
    """生成 Codex backend 的基础 payload。"""
    policy = resolve_request_policy(body, config.codex, model)
    payload: dict[str, Any] = {
        "model": model,
        "instructions": config.codex.instructions,
        "stream": True,
        "store": False,
        "reasoning": policy.reasoning,
    }
    if config.codex.include_reasoning:
        payload["include"] = ["reasoning.encrypted_content"]
    if policy.service_tier is not None:
        payload["service_tier"] = policy.service_tier
    return payload


def _request_policy_log_fields(body: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """从最终上游 payload 提取允许持久化的安全策略元数据。"""
    reasoning = payload.get("reasoning")
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    service_tier = payload.get("service_tier")
    return {
        "stream": bool(body.get("stream")),
        "reasoning_effort": effort if isinstance(effort, str) else None,
        "fast_mode": service_tier == "priority",
        "service_tier": service_tier if isinstance(service_tier, str) else None,
    }


def _request_client_ip(request: Request) -> str | None:
    """读取 TCP 直连客户端 IP，不信任可由调用方伪造的转发请求头。"""
    if request.client is None:
        return None
    host = request.client.host.strip()
    return host or None


async def _stream_chat_completion(
    client: Any,
    payload: dict[str, Any],
    model: str,
    usage_logger: UsageLogger,
    request_log: RequestLogStore,
    started: float,
    request_metadata: dict[str, Any],
) -> AsyncIterator[str]:
    """把 Codex SSE 转成 Chat Completions SSE。"""
    response_id = "resp_stream"
    created = int(time.time())
    emitted_tool_call_ids: set[str] = set()
    tool_call_index = 0
    completed_response: dict[str, Any] | None = None
    try:
        async for event in client.stream_response(payload):
            event_error = codex_event_error(event)
            if event_error is not None:
                raise event_error
            completed = codex_event_completed_response(event)
            if completed is not None:
                completed_response = completed
                response_id = str(completed.get("id") or response_id)
                completion = build_chat_completion(completed, model=model)
                completed_message = completion["choices"][0]["message"]
                for tool_call in completed_message.get("tool_calls", []):
                    call_id = tool_call.get("id")
                    if not isinstance(call_id, str) or call_id in emitted_tool_call_ids:
                        continue
                    function = tool_call.get("function")
                    if not isinstance(function, dict):
                        continue
                    yield build_chat_tool_call_sse(
                        response_id=response_id,
                        model=model,
                        function_call={
                            "call_id": call_id,
                            "name": function.get("name"),
                            "arguments": function.get("arguments"),
                        },
                        index=tool_call_index,
                        created=created,
                    )
                    emitted_tool_call_ids.add(call_id)
                    tool_call_index += 1
                finish_reason = (
                    "tool_calls"
                    if emitted_tool_call_ids
                    else completion["choices"][0]["finish_reason"]
                )
                yield build_chat_finish_sse(
                    response_id=response_id,
                    model=model,
                    finish_reason=finish_reason,
                    created=created,
                )
                usage = completed.get("usage")
                if isinstance(usage, dict):
                    yield build_chat_usage_sse(response_id=response_id, model=model, usage=usage, created=created)
                continue
            function_call = codex_event_function_call(event)
            if function_call is not None:
                call_id = function_call.get("call_id") or function_call.get("id")
                call_key = call_id if isinstance(call_id, str) else "call_local"
                if call_key not in emitted_tool_call_ids:
                    yield build_chat_tool_call_sse(
                        response_id=response_id,
                        model=model,
                        function_call=function_call,
                        index=tool_call_index,
                        created=created,
                    )
                    emitted_tool_call_ids.add(call_key)
                    tool_call_index += 1
                continue
            delta = codex_event_text_delta(event)
            if delta is not None:
                yield build_chat_delta_sse(response_id=response_id, model=model, delta=delta, created=created)
        if completed_response is None:
            raise CodexUnexpectedResponseError(
                upstream_status_code=200,
                content_type="text/event-stream",
                body="SSE stream ended before response.completed",
            )
    except Exception as error:
        # 流式响应已经开始后不能再改 HTTP 状态码，只能用 SSE error 事件优雅结束。
        message = _friendly_error_message(error)
        status_code = _error_status_code(error)
        error_code = _error_code(error)
        error_type = _error_type(error)
        request_log.record(
            method="POST",
            path="/v1/chat/completions",
            model=model,
            status_code=status_code,
            duration_ms=_duration_ms(started),
            error=f"{error_code}: {message}" if error_code else message,
            **request_metadata,
            **_request_account_log_fields(client),
        )
        yield _stream_error_sse(
            message=message,
            status_code=status_code,
            error_code=error_code,
            error_type=error_type,
        )
        yield "data: [DONE]\n\n"
        return
    if completed_response is not None:
        _record_success(
            client, request_log, usage_logger, completed_response, request_metadata,
            started=started, path="/v1/chat/completions", model=model,
        )
    yield "data: [DONE]\n\n"


async def _stream_response(
    client: Any,
    payload: dict[str, Any],
    model: str,
    usage_logger: UsageLogger,
    request_log: RequestLogStore,
    started: float,
    request_metadata: dict[str, Any],
) -> AsyncIterator[str]:
    """把 Codex SSE 转成 Responses API SSE。"""
    completed_response: dict[str, Any] | None = None
    try:
        async for event in client.stream_response(payload):
            event_error = codex_event_error(event)
            if event_error is not None:
                raise event_error
            completed = codex_event_completed_response(event)
            if completed is not None:
                completed_response = completed
            yield response_stream_event(event)
        if completed_response is None:
            raise CodexUnexpectedResponseError(
                upstream_status_code=200,
                content_type="text/event-stream",
                body="SSE stream ended before response.completed",
            )
    except Exception as error:
        # Responses API 流也保持 SSE 完整结束，避免客户端看到网络层断流。
        message = _friendly_error_message(error)
        status_code = _error_status_code(error)
        error_code = _error_code(error)
        error_type = _error_type(error)
        request_log.record(
            method="POST",
            path="/v1/responses",
            model=model,
            status_code=status_code,
            duration_ms=_duration_ms(started),
            error=f"{error_code}: {message}" if error_code else message,
            **request_metadata,
            **_request_account_log_fields(client, path="/v1/responses"),
        )
        yield _stream_error_sse(
            message=message,
            status_code=status_code,
            error_code=error_code,
            error_type=error_type,
        )
        yield "data: [DONE]\n\n"
        return
    if completed_response is not None:
        _record_success(
            client, request_log, usage_logger, completed_response, request_metadata,
            started=started, path="/v1/responses", model=model,
        )
    yield "data: [DONE]\n\n"


async def _stream_anthropic_message(
    client: Any,
    payload: dict[str, Any],
    model: str,
    path: str,
    usage_logger: UsageLogger,
    request_log: RequestLogStore,
    started: float,
    request_metadata: dict[str, Any],
) -> AsyncIterator[str]:
    """把 Codex SSE 转成 Anthropic Messages SSE。"""
    message_id = "msg_resp_stream"
    content_open = False
    content_index = 0
    emitted_content = False
    completed_response: dict[str, Any] | None = None
    yield anthropic_message_start_sse(message_id=message_id, model=model)
    try:
        async for event in client.stream_response(payload):
            event_error = codex_event_error(event)
            if event_error is not None:
                raise event_error
            completed = codex_event_completed_response(event)
            if completed is not None:
                completed_response = completed
                message_id = anthropic_message_id_from_response(completed)
                continue
            function_call = codex_event_function_call(event)
            if function_call is not None:
                if content_open:
                    yield anthropic_content_block_stop_sse(index=content_index)
                    content_index += 1
                    content_open = False
                yield anthropic_tool_use_start_sse(function_call, index=content_index)
                yield anthropic_tool_use_delta_sse(function_call, index=content_index)
                yield anthropic_content_block_stop_sse(index=content_index)
                content_index += 1
                emitted_content = True
                continue
            delta = codex_event_text_delta(event)
            if delta is not None:
                if not content_open:
                    yield anthropic_content_block_start_sse(index=content_index)
                    content_open = True
                    emitted_content = True
                yield anthropic_text_delta_sse(delta, index=content_index)
        if completed_response is None:
            raise CodexUnexpectedResponseError(
                upstream_status_code=200,
                content_type="text/event-stream",
                body="SSE stream ended before response.completed",
            )
    except Exception as error:
        message = _friendly_error_message(error)
        status_code = _error_status_code(error)
        error_type = _error_type(error)
        request_log.record(
            method="POST",
            path=path,
            model=model,
            status_code=status_code,
            duration_ms=_duration_ms(started),
            error=message,
            **request_metadata,
            **_request_account_log_fields(client),
        )
        if content_open:
            yield anthropic_content_block_stop_sse(index=content_index)
        yield anthropic_error_sse(message=message, error_type=error_type or "api_error")
        return
    if content_open:
        yield anthropic_content_block_stop_sse(index=content_index)
    elif not emitted_content:
        yield anthropic_content_block_start_sse(index=content_index)
        yield anthropic_content_block_stop_sse(index=content_index)
    if completed_response is not None:
        _record_success(
            client, request_log, usage_logger, completed_response, request_metadata,
            started=started, path=path, model=model,
        )
        yield anthropic_message_delta_sse(
            usage=completed_response.get("usage"),
            stop_reason=build_anthropic_message(completed_response, model=model)["stop_reason"],
        )
    else:
        yield anthropic_message_delta_sse()
    yield anthropic_message_stop_sse()


def _record_success(
    client: Any, request_log: RequestLogStore, usage_logger: UsageLogger,
    response: dict[str, Any], request_metadata: dict[str, Any], *,
    started: float, path: str, model: str, usage_model: str | None = None,
) -> None:
    """所有入口共用同一次账号快照，用量日志只附带账号键，保留上游实际模型名。"""
    account_fields = _request_account_log_fields(client, path=path)
    key = account_fields.get("account_key")
    usage, request_id = response.get("usage"), _request_id(response)
    usage_logger.log(
        model=usage_model or model, usage=usage, request_id=request_id,
        account_key=key if isinstance(key, str) else None,
    )
    request_log.record(
        method="POST", path=path, model=model, status_code=200, duration_ms=_duration_ms(started),
        usage=usage, request_id=request_id, **request_metadata, **account_fields,
    )


def _request_id(response: dict[str, Any]) -> str | None:
    """从响应中读取 request/response id。"""
    value = response.get("id") or response.get("request_id")
    return value if isinstance(value, str) else None


def _request_account_log_fields(
    client: Any, *, path: str = "",
) -> dict[str, str | RequestQuota | BindingDiagnostics]:
    """响应链拦截可能没有选中账号，也应独立保留结构化诊断。"""
    safe_fields: dict[str, str | RequestQuota | BindingDiagnostics] = {}
    try:
        if isinstance(client, OAuthAccountPool):
            # 仅使用服务自己生成的日志编号，不信任客户端或上游提供的 ID。
            log_id = client.request_log_id()
            if log_id:
                safe_fields["log_id"] = log_id
        if path == "/v1/responses":
            getter = getattr(client, "request_binding_diagnostics", None)
            binding = getter() if callable(getter) else None
            if isinstance(binding, BindingDiagnostics):
                safe_fields["binding"] = binding
        metadata_getter = getattr(client, "request_account_metadata", None)
        metadata = metadata_getter() if callable(metadata_getter) else None
    except Exception:
        # 日志辅助信息不能反过来影响正常 API 响应。
        return safe_fields
    if not isinstance(metadata, dict):
        return safe_fields

    for field_name in ("account_key", "account_alias"):
        value = metadata.get(field_name)
        if isinstance(value, str) and value.strip():
            safe_fields[field_name] = value.strip()
    # 只接受账号池成功接续后写入的结构化信息，不记录历史消息或上游错误正文。
    source, reason = metadata.get("switched_from"), metadata.get("switch_reason")
    if "account_key" in safe_fields and isinstance(source, str) and source and reason in ("5h", "Weekly", "quota"):
        safe_fields.update(switched_from=source, switch_reason=reason)
    # 仅接受账号池构造的结构化快照，拒绝任意外部字典或原始响应头。
    if "account_key" in safe_fields and isinstance(metadata.get("quota"), RequestQuota):
        safe_fields["quota"] = metadata["quota"]
    return safe_fields


def _raise_non_stream_error(
    *,
    error: Exception,
    method: str,
    path: str,
    model: str,
    request_log: RequestLogStore,
    started: float,
    request_metadata: dict[str, Any],
    client: Any,
) -> None:
    """记录非流式请求错误，并转换成 OpenAI 客户端可读的 JSON HTTP 错误。"""
    # 非流式响应尚未发送，可以直接使用正确 HTTP 状态码和 JSON detail。
    message = _friendly_error_message(error)
    status_code = _error_status_code(error)
    error_code = _error_code(error)
    error_type = _error_type(error)
    request_log.record(
        method=method,
        path=path,
        model=model,
        status_code=status_code,
        duration_ms=_duration_ms(started),
        error=f"{error_code}: {message}" if error_code else message,
        **request_metadata,
        **_request_account_log_fields(client, path=path),
    )
    raise HTTPException(
        status_code=status_code,
        detail={
            key: value
            for key, value in (
                ("message", message),
                ("type", error_type),
                ("code", error_code),
            )
            if value is not None
        },
    )


def _openai_error_payload(
    message: str,
    status_code: int,
    *,
    error_code: str | None = None,
    error_type: str | None = None,
) -> dict[str, Any]:
    """构造 OpenAI-compatible JSON 错误响应。"""
    return {
        "error": {
            "message": message,
            "type": error_type or _openai_error_type(status_code),
            "param": None,
            "code": error_code,
        }
    }


def _openai_error_type(status_code: int) -> str:
    """按 HTTP 状态码映射 OpenAI 常见错误类型。"""
    if status_code == 401:
        return "authentication_error"
    if status_code == 503:
        return "service_unavailable_error"
    if 400 <= status_code < 500:
        return "invalid_request_error"
    return "api_error"


def _friendly_error_message(error: Exception) -> str:
    """把上游异常转换成前端可展示的短错误。"""
    if isinstance(error, CodexHTTPStatusError):
        if error.error_code == "invalid_encrypted_content":
            # 上游可能在原始消息中回显推理项 ID。保留错误码，避免写入请求日志。
            return "上游无法验证加密推理内容，请使用原会话完整的推理项重试，或发起新会话"
        if isinstance(error.error_message, str) and error.error_message.strip():
            return error.error_message.strip()
        try:
            body = json.loads(error.body)
        except (TypeError, json.JSONDecodeError):
            return str(error)
        if isinstance(body, dict):
            nested_error = body.get("error")
            if isinstance(nested_error, dict):
                message = nested_error.get("message")
                if isinstance(message, str) and message.strip():
                    return message.strip()
            for key in ("detail", "message"):
                message = body.get(key)
                if isinstance(message, str) and message.strip():
                    return message.strip()
    return str(error)


def _error_status_code(error: Exception) -> int:
    """从异常中提取适合请求日志展示的状态码。"""
    # CodexHTTPStatusError 和 CodexUnexpectedResponseError 都带 status_code 字段。
    status_code = getattr(error, "status_code", None)
    if isinstance(status_code, int):
        return status_code
    return 500


def _error_code(error: Exception) -> str | None:
    """读取供调用方稳定判断的本地错误码。"""
    value = getattr(error, "error_code", None)
    return value if isinstance(value, str) and value else None


def _error_type(error: Exception) -> str | None:
    """读取上游错误类型，供 OpenAI-compatible 响应和流式事件使用。"""
    value = getattr(error, "error_type", None)
    return value if isinstance(value, str) and value else None


def _stream_error_sse(
    *,
    message: str,
    status_code: int,
    error_code: str | None = None,
    error_type: str | None = None,
) -> str:
    """构造流式错误 SSE 事件。"""
    return encode_sse(
        {
            "error": {
                "message": message,
                "status_code": status_code,
                "type": error_type or _openai_error_type(status_code),
                **({"code": error_code} if error_code else {}),
            }
        }
    )


def _duration_ms(started: float) -> int:
    """计算从 started 到当前的毫秒耗时。"""
    return int((time.perf_counter() - started) * 1000)


def _path_can_be_written(path: Path) -> bool:
    """检查目标文件所在路径是否可写，不创建实际日志内容。"""
    # 父目录不存在时沿着祖先目录向上查找第一个存在的位置。
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return os.access(parent, os.W_OK)


def _ui_static_root() -> Path:
    """返回 React 控制台构建产物目录。"""
    return Path(__file__).resolve().parent / "static" / "ui"


def _fallback_ui_html() -> str:
    """生成前端未构建时的轻量提示页面。"""
    return """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Codex API Console</title>
  </head>
  <body>
    <main style="font-family: -apple-system, BlinkMacSystemFont, sans-serif; padding: 32px;">
      <h1>Codex API Console</h1>
      <p>前端还没有构建，请运行 <code>npm --prefix frontend run build</code>。</p>
    </main>
  </body>
</html>"""


def _print_config(config: AppConfig) -> None:
    """打印不含密钥的有效配置，供启动前检查。"""
    safe_config = {
        "server": {"host": config.server.host, "port": config.server.port},
        "api": {"local_api_key_configured": bool(config.api.local_api_key)},
        "codex": {
            "default_model": config.codex.default_model,
            "available_models": list(config.codex.available_models),
            "responses_url": config.codex.responses_url,
            "timeout_seconds": config.codex.timeout_seconds,
            "reasoning_effort": config.codex.reasoning_effort,
        },
        "usage": {"enabled": config.usage.enabled, "path": str(config.usage.path)},
    }
    print(json.dumps(safe_config, ensure_ascii=False, indent=2))


def _startup_urls(config: AppConfig, *, lan_host: str | None = None) -> dict[str, str]:
    """生成启动时展示给用户的本地访问地址。"""
    # 0.0.0.0 是监听地址，不适合用户直接复制访问；展示时转换成本机地址。
    display_host = "127.0.0.1" if config.server.host == "0.0.0.0" else config.server.host
    server_url = f"http://{config.server.host}:{config.server.port}"
    display_base = f"http://{display_host}:{config.server.port}"
    urls = {
        "server": server_url,
        "api": f"{display_base}/v1",
        "console": f"{display_base}/ui",
        "health": f"{display_base}/health",
    }
    if config.server.host == "0.0.0.0":
        # 只有通配监听才需要提示局域网入口，避免本机模式输出多余地址。
        if lan_host:
            lan_base = f"http://{lan_host}:{config.server.port}"
            urls["lan_api"] = f"{lan_base}/v1"
            urls["lan_console"] = f"{lan_base}/ui"
        else:
            urls["lan_note"] = "not detected, use your machine LAN IP"
    return urls


def _connection_info(config: AppConfig) -> dict[str, Any]:
    """只为实际监听的接口生成连接地址，缺失网卡信息时不猜测地址。"""
    host, port = config.server.host, config.server.port
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() == "localhost"
    wildcard = host in {"0.0.0.0", "::"}
    local_host = ("::1" if host == "::" else "127.0.0.1") if wildcard else host
    lan_host = _detect_lan_host() if host == "0.0.0.0" else None
    if not wildcard and not loopback:
        lan_host = host

    def addresses(address: str) -> dict[str, str]:
        """IPv6 使用方括号，端口及所有入口统一来自当前服务配置。"""
        url_host = f"[{address}]" if ":" in address else address
        base = f"http://{url_host}:{port}"
        return {
            "host": address,
            "api": f"{base}/v1",
            "console": f"{base}/ui",
            "health": f"{base}/health",
            "models": f"{base}/v1/models",
        }

    return {
        "listenHost": host,
        "port": port,
        "local": addresses(local_host) if wildcard or loopback else None,
        "localNote": None if wildcard or loopback else "当前仅监听指定网络接口，请使用局域网连接地址。",
        "lan": addresses(lan_host) if lan_host else None,
        "lanNote": None if lan_host else (
            "当前仅允许本机连接，尚未开放局域网监听。" if loopback
            else "未检测到局域网 IP，请检查服务电脑的网络连接。"
        ),
    }


def _detect_lan_host() -> str | None:
    """检测当前机器最可能被局域网访问的 IPv4 地址。"""
    try:
        # UDP connect 不会真正发送数据，只利用系统路由表选择出口网卡地址。
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            host = sock.getsockname()[0]
    except OSError:
        return None

    # 回环地址不能被局域网其他机器访问，所以检测到时当作失败处理。
    if not host or host.startswith("127."):
        return None
    return host


def _print_startup_banner(config: AppConfig) -> None:
    """打印启动入口，帮助用户直接找到控制台地址。"""
    # 只在通配监听时检测局域网 IP，普通本机监听无需做网络探测。
    lan_host = _detect_lan_host() if config.server.host == "0.0.0.0" else None
    urls = _startup_urls(config, lan_host=lan_host)
    # flush=True 保证 launchd 日志和前台终端都能尽快看到入口地址。
    print("", flush=True)
    print("Codex API Service starting", flush=True)
    print(f"  Server:      {urls['server']}", flush=True)
    print(f"  Local API:   {urls['api']}", flush=True)
    print(f"  Local UI:    {urls['console']}", flush=True)
    if "lan_api" in urls:
        print(f"  External API:     {urls['lan_api']}", flush=True)
        print(f"  External Console: {urls['lan_console']}", flush=True)
    elif "lan_note" in urls:
        print(f"  External address: {urls['lan_note']}", flush=True)
    print(f"  Health:      {urls['health']}", flush=True)
    if config.server.host == "0.0.0.0" and not config.api.local_api_key:
        print(
            "  WARNING: 当前允许外部访问但未配置 API key，任何可连接该端口的设备都能调用服务。",
            flush=True,
        )
    print("", flush=True)


def main() -> None:
    """命令行入口，支持打印配置或启动服务。"""
    parser = argparse.ArgumentParser(description="Run local Codex OpenAI-compatible API service.")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml.")
    parser.add_argument("--print-config", action="store_true", help="Print effective config without secrets.")
    args = parser.parse_args()
    config = load_config(project_root=Path.cwd(), config_path=Path(args.config))
    if args.print_config:
        _print_config(config)
        return
    _print_startup_banner(config)
    # 当前服务直接暴露端口，关闭代理头解析才能保证 request.client 是真实 TCP 来源。
    uvicorn.run(
        create_app(config=config),
        host=config.server.host,
        port=config.server.port,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
