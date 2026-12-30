"""多 OAuth 账号客户端池与统一请求执行入口。"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from .account_models import AccountModels, fetch_account_models
from .auth import OAuthLoginRequired, credentials_expired_or_near
from .binding_diagnostics import BindingDiagnostics
from .binding_failures import failure_reason
from .codex_client import CodexClient, CodexHTTPStatusError, _codex_client_version
from .codex_usage import (
    CodexUsageAuthError, CodexUsageSession, fetch_codex_usage_snapshot, merge_request_quota, usage_failure_reason,
)
from .config import AppConfig
from .continuation import IncompleteHistory, QuotaExhausted, continuation_payload
from .log_cleanup import purge_account_logs
from .model_catalog import ModelCatalogEntry, ModelCatalogSnapshot
from .oauth_accounts import OAuthAccountRecord, OAuthAccountStore
from .oauth_credentials import AccountPoolAuth
from .oauth_login import OAuthLoginManager
from .oauth_scheduler import (
    FIVE_HOUR_SECONDS, WEEKLY_SECONDS, AccountCandidate, AccountLease, BoundAccountUnavailable,
    DispatchWindow, ModelCatalogUnavailable, ModelNotSupported, NoAvailableOAuthAccounts, OAuthScheduler, QueueWaitTimeout,
    account_dispatch_weight,
)
from .oauth_sync import OAuthSyncService
from .request_log import new_log_id
from .request_quota import QuotaHistory, RequestQuota
from .response_bindings import ResponseBinding, ResponseBindingStore, reasoning_keys
from .usage_log import extract_usage

ACCOUNT_REFRESH_TIMEOUT_SECONDS = 30.0
USAGE_STALE_AFTER_FAILURES = 3
SESSION_CLEANUP_TIMEOUT_SECONDS = 10.0
SYNC_TIMEOUT_SECONDS = 5.0
BACKGROUND_POLL_SECONDS = 5.0
logger = logging.getLogger(__name__)


def _integer(value: Any) -> int:
    """把额度窗口时长安全转换为整数。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


@dataclass
class AccountRuntime:
    """保存单个账号客户端与可公开的运行状态。"""

    record: OAuthAccountRecord
    client: CodexClient
    usage: dict[str, Any] | None = None
    status: str = "available"
    last_error: str | None = None
    next_refresh_at: float = 0.0
    last_successful_refresh_at: float = 0.0
    # 单个响应头可能只更新 5h。保留另一窗口的真实采样时刻，防止它约束后来的请求。
    window_observed_at: dict[int, float] = field(default_factory=dict)
    # 同一轮的会话重试和并发等待者共享一次结果，计数只属于当前授权。
    usage_refresh_failures: int = 0
    # 指纹仅用于检测凭据变更，不包含明文令牌，也不出现在管理接口或日志中。
    credentials_fingerprint: str | None = field(default=None, repr=False)
    auth_generation: int = 0
    reset_usage_session: bool = False
    models: AccountModels = field(default_factory=AccountModels)
    quota_history: QuotaHistory = field(default_factory=QuotaHistory)

    def usage_stale(self, now: float) -> bool:
        """短暂失败先提示重试，保留后台长期未按计划刷新的过期检测。"""
        if self.usage_refresh_failures >= USAGE_STALE_AFTER_FAILURES:
            return True
        # 首次读取和授权切换时，尚未安排下一次刷新，不能据此判断后台停滞。
        return self.next_refresh_at > 0 and now > self.next_refresh_at + 30


@dataclass
class RequestBinding:
    """请求内的临时输出索引不进入诊断，也不跨账号重试复用。"""

    log_id: str = field(default_factory=new_log_id)
    info: BindingDiagnostics = field(default_factory=BindingDiagnostics)
    output_keys: set[str] = field(default_factory=set, repr=False)

    def observe(self, item: object) -> None:
        """合并逐项事件和完整输出，ID 与密文可能分开到达。"""
        if isinstance(item, dict) and item.get("type") == "reasoning":
            self.info.output_reasoning = True
            self.output_keys.update(reasoning_keys([item]))
            self.info.output_keys = len(self.output_keys)


class OAuthAccountPool:
    """按额度权重选择隔离的 OAuth 客户端执行请求。"""

    def __init__(self, *, config: AppConfig) -> None:
        root = config.auth.account_store_path or config.project_root / ".codex-oauth"
        import_path = config.auth.import_auth_path or Path.home() / ".codex" / "auth.json"
        self.config = config
        self.store = OAuthAccountStore(root)
        self.sync = OAuthSyncService(store=self.store, import_path=import_path)
        self.login = OAuthLoginManager(store=self.store)
        self.scheduler = OAuthScheduler(
            global_max=config.concurrency.global_max,
            queue_timeout_seconds=config.concurrency.queue_timeout_seconds,
        )
        self.bindings = ResponseBindingStore(root / "state.sqlite3")
        self.runtimes: dict[str, AccountRuntime] = {}
        self._deleting: set[str] = set()
        self._initialize_lock = asyncio.Lock()
        # 仅换号和首次重建期间互斥。没有持有者和等待者时释放锁，普通请求仍可并发。
        self._switch_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._initialized = False
        self._background_task: asyncio.Task[None] | None = None
        self._usage_sessions: dict[str, CodexUsageSession] = {}
        # 同账号自动与手动刷新共享任务，避免在会话锁前堆积无限等待者。
        self._refresh_tasks: dict[str, asyncio.Task[dict[str, Any] | None]] = {}
        # 模型查询单独合并并发，不与额度读取共用超时或错误状态。
        self._model_tasks: dict[str, asyncio.Task[None]] = {}
        # ContextVar 让同一账户池处理并发请求时，各请求读取到自己的账户信息。
        self._request_account: ContextVar[dict[str, str | RequestQuota] | None] = ContextVar(
            f"oauth_request_account_{id(self)}",
            default=None,
        )

        # 查不到绑定的 409 发生在选账号之前，诊断必须与账号快照分开。
        self._request_binding: ContextVar[RequestBinding | None] = ContextVar(
            f"oauth_request_binding_{id(self)}", default=None,
        )

    async def ensure_initialized(self) -> None:
        """首次请求时同步当前登录并构建账号客户端。"""
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return
            await self.sync.sync_once(force=True)
            self._rebuild_runtimes()
            self._initialized = True
            self._background_task = asyncio.create_task(self._background_loop())
            for key, runtime in self.runtimes.items():
                if runtime.record.enabled:
                    self._start_account_refresh(key)
            self._start_due_models()

    async def close(self) -> None:
        """停止后台任务、额度会话和本地状态库。"""
        if self._background_task is not None:
            self._background_task.cancel()
            await asyncio.gather(self._background_task, return_exceptions=True)
        tasks = [*self._refresh_tasks.values(), *self._model_tasks.values()]
        self._refresh_tasks.clear()
        self._model_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.login.close()
        sessions = list(self._usage_sessions.values())
        self._usage_sessions.clear()
        if sessions:
            await asyncio.gather(*(self._close_usage_session(session) for session in sessions), return_exceptions=True)
        self.bindings.close()

    def _start_model_refresh(self, key: str) -> asyncio.Task[None]:
        """同一账号只保留一个查询任务，切换授权时在任务内丢弃旧结果。"""
        task = self._model_tasks.get(key)
        if task is None or task.done():
            task = asyncio.create_task(self._refresh_models(key))
            self._model_tasks[key] = task
        return task

    def _start_due_models(self) -> None:
        """后台只轮询启用且已有授权的账号，手动刷新也可查看已停用账号。"""
        now = time.time()
        for key, runtime in self.runtimes.items():
            if runtime.record.enabled and runtime.credentials_fingerprint and runtime.models.next_refresh_at <= now:
                self._start_model_refresh(key)

    async def _refresh_models(self, key: str) -> None:
        """按当前授权读取，只有授权刷新明确失效时才切换来源。"""
        runtime = self.runtimes.get(key)
        if runtime is None or key in self._deleting:
            return
        for _attempt in range(5):
            if not self._check_account_credentials(runtime):
                return
            models = runtime.models
            authorizations = self.store.authorizations(key)
            selected = authorizations.select()
            if selected is None or selected.fingerprint != runtime.credentials_fingerprint:
                continue
            try:
                if credentials_expired_or_near(selected.credentials):
                    # 原生额度会话可能正在轮换同一凭据，等它结束后再决定是否还要刷新。
                    usage_task = self._refresh_tasks.get(key)
                    if usage_task and not usage_task.done():
                        await asyncio.wait({usage_task})
                        continue
                    try:
                        refreshed = await asyncio.to_thread(runtime.client.auth.refresh_selected, selected)
                        if self.runtimes.get(key) is not runtime:
                            return
                        authorizations.save_refreshed(selected, refreshed)
                    except OAuthLoginRequired as error:
                        if not self._reject_authorization(runtime, error, selected.fingerprint):
                            return
                    # 重新选择授权，避免在刷新期间覆盖并发登录的目录。
                    self._check_account_credentials(runtime)
                    self._update_scheduler()
                    continue
                async with asyncio.timeout(10):
                    entries = await fetch_account_models(self.config.codex.responses_url, selected.credentials.access)
            except Exception:
                # 原始网络错误或响应可能携带敏感信息，不写到账号快照或日志。
                entries = None
            if self.runtimes.get(key) is not runtime or not self._check_account_credentials(runtime):
                return
            if models is not runtime.models:
                continue
            if entries is None:
                models.mark_failed()
            else:
                models.update(entries)
            self._update_scheduler()
            return
        # 授权频繁变化时退避，避免每次调用都重新发起查询。
        runtime.models.mark_failed()
        self._update_scheduler()

    async def refresh_models(self, key: str) -> dict[str, Any]:
        """手动刷新只查询选中账号，返回与轮询相同的安全快照。"""
        self._rebuild_runtimes()
        if key not in self.runtimes:
            raise KeyError(key)
        task = self._start_model_refresh(key)
        await asyncio.wait({task})
        if task.cancelled() or key not in self.runtimes:
            raise KeyError(key)
        task.result()
        return self.snapshot()

    async def _prepare_models(
        self, *, refresh: bool = False, bound: str | None = None,
        model: str | None = None, attempted: set[str] | None = None,
    ) -> None:
        """发现接口等待完整目录，推理只等到有一个匹配账号，其他查询继续在后台运行。"""
        now = time.time()
        keys = self._available_keys() - (attempted or set())
        if bound is not None:
            keys &= {bound}
        pending = set()
        for key in keys:
            models = self.runtimes[key].models
            if refresh or (models.available(now) is None and models.next_refresh_at <= now):
                pending.add(self._start_model_refresh(key))
        while pending:
            if model and any(
                self.runtimes[key].models.supports(model, time.time()) for key in keys & self._available_keys()
            ):
                return
            # wait 不传播调用方取消，账号删除也只取消自己的目录任务。
            _, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)

    async def model_catalog(self, *, refresh: bool = False) -> ModelCatalogSnapshot:
        """只汇总可调度账号的模型，配置的旧默认值不能把不支持的模型加回来。"""
        await self.ensure_initialized()
        self._rebuild_runtimes()
        await self._prepare_models(refresh=refresh)
        entries: dict[str, ModelCatalogEntry] = {}
        stale = False
        now = time.time()
        for key in sorted(self._available_keys()):
            models = self.runtimes[key].models
            available = models.available(now)
            stale |= models.failed or available is None
            for entry in available or ():
                entries.setdefault(entry.id, entry)
        default = self.config.codex.default_model
        ordered = sorted(entries.values(), key=lambda entry: entry.id != default)
        return ModelCatalogSnapshot(
            models=tuple(ordered),
            effective_default_model=ordered[0].id if ordered else "",
            source="accounts",
            cache_state="stale" if stale else "fresh",
            warning="部分账号的模型目录暂不可用，已保留最近查询结果" if stale else None,
        )

    async def _acquire_for_model(
        self, model: str | None, bound: str | None, attempted: set[str], last_error: Exception | None,
    ) -> AccountLease:
        """先检查当前模型候选，重试耗尽时保留真正的上游错误。"""
        if model:
            await self._prepare_models(bound=bound, model=model, attempted=attempted)
        try:
            return await self.scheduler.acquire(
                bound_account_key=bound, excluded_account_keys=attempted, model=model,
            )
        except ModelNotSupported:
            if isinstance(last_error, ModelCatalogUnavailable):
                raise last_error
            if isinstance(last_error, CodexHTTPStatusError) and (
                last_error.error_code == "model_not_found" or last_error.status_code == 429
            ):
                raise last_error
            raise

    def _reject_model(self, runtime: AccountRuntime, model: str, error: CodexHTTPStatusError) -> None:
        """迟到的模型拒绝不能影响新登录，也不能把整个账号踢出轮换。"""
        if self.runtimes.get(runtime.record.key) is not runtime or not self._check_account_credentials(runtime):
            return
        if error.credentials_fingerprint and error.credentials_fingerprint != runtime.credentials_fingerprint:
            return
        runtime.models.reject(model)
        self._update_scheduler()

    async def _check_backup_model(self, runtime: AccountRuntime, model: str | None) -> None:
        """切换到备用授权后先查它自己的目录，不能沿用旧授权的模型权限。"""
        if not model:
            return
        await self._prepare_models(bound=runtime.record.key)
        supported = runtime.models.supports(model, time.time())
        if supported is None:
            raise ModelCatalogUnavailable("备用授权的模型目录暂不可用，请稍后重试")
        if not supported:
            raise ModelNotSupported(f"备用授权不支持模型 {model}")

    async def create_response(self, payload: dict[str, Any]) -> dict[str, Any]:
        """非流式客户端聚合完成后只产出一次，退出前释放并发槽。"""
        async with aclosing(self._dispatch_response(payload, stream=False)) as responses:
            return await anext(responses)

    def stream_response(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """直接返回调度迭代器，调用方关闭流时同步释放账号槽。"""
        return self._dispatch_response(payload, stream=True)

    def _quota_reason(self, key: str, error: CodexHTTPStatusError | None = None) -> str | None:
        """仅采用未重置的主额度零读数或明确的用量错误，普通频率限制不触发接续。"""
        runtime = self.runtimes.get(key)
        if (not runtime or not runtime.record.enabled or key in self._deleting
                or runtime.status not in {"available", "rate_limited"}):
            return None
        now = time.time()
        windows = self._dispatch_windows(runtime.usage)
        for seconds, label in ((WEEKLY_SECONDS, "Weekly"), (FIVE_HOUR_SECONDS, "5h")):
            for window in windows:
                if window.seconds != seconds or window.remaining_percent > 0:
                    continue
                if window.resets_at > now or (not window.resets_at and not runtime.usage_stale(now)):
                    return label
        if error and "usage_limit_reached" in (error.error_code, error.error_type):
            return "quota"
        return None

    async def _dispatch_response(
        self, payload: dict[str, Any], *, stream: bool,
    ) -> AsyncIterator[dict[str, Any]]:
        """流式和聚合请求共用调度、额度检查、接续与完成登记。"""
        self._request_account.set(None)
        binding = RequestBinding()
        self._request_binding.set(binding)
        await self.ensure_initialized()
        self._rebuild_runtimes()
        async with AsyncExitStack() as stack:
            attempts = self._attempt_responses(payload, stream=stream, stack=stack, binding=binding)
            async with aclosing(attempts):
                try:
                    async for event in attempts:
                        yield event
                except IncompleteHistory as error:
                    binding.info.blocked = error.reason
                    raise

    async def _lock_continuation(self, stack: AsyncExitStack, context: ResponseBinding) -> None:
        """换号与重建使用相同的等待上限，按固定顺序加锁，等待时不占调度槽。"""
        refs = {context.route_id} if context.route_id else context.response_refs
        try:
            async with asyncio.timeout(self.scheduler.queue_timeout_seconds):
                for ref in sorted(refs):
                    lock = self._switch_locks.setdefault(ref, asyncio.Lock())
                    await stack.enter_async_context(lock)
        except TimeoutError as error:
            raise QueueWaitTimeout("等待同一会话接续超时，请稍后重试") from error

    async def _attempt_responses(
        self, payload: dict[str, Any], *, stream: bool, stack: AsyncExitStack, binding: RequestBinding,
    ) -> AsyncIterator[dict[str, Any]]:
        """先校验历史再尝试接续，只有已完成的响应才能改变绑定。"""
        previous = payload.get("previous_response_id")
        item_keys = reasoning_keys(payload.get("input"), include_references=True)
        context = self.bindings.resolve(previous, item_keys, binding.info, log_id=binding.log_id)
        original = self._upstream_payload(payload)
        upstream = original
        if context and context.account_key is None:
            # 先拒绝只有增量的请求。并发重建成功后，等待者复用已选目标。
            upstream = continuation_payload(original, context, switching=True)
            await self._lock_continuation(stack, context)
            context = self.bindings.resolve(previous, item_keys, binding.info, log_id=binding.log_id)
            if context and context.account_key is not None:
                await stack.aclose()
                upstream = original
        bound = context.account_key if context else None
        model = payload.get("model")
        if context and context.needs_replay(item_keys):
            # 只携带当前账号的推理项时走普通续接，允许使用本账号的新文件或新工具。
            upstream = continuation_payload(original, context, switching=False)
        attempted: set[str] = set()
        last_error: Exception | None = None
        switch_reason = None
        while bound is not None or bool(self._available_keys() - attempted):
            if switch_reason and bound and context:
                # 同一会话的并行请求可能同时发现额度耗尽，先等在途接续完成再复查目标。
                await self._lock_continuation(stack, context)
                current = self.bindings.resolve(previous, item_keys, binding.info, log_id=binding.log_id)
                if not current or current.account_key is None:
                    raise BoundAccountUnavailable("会话绑定已过期，请发起新会话")
                if current.account_key != bound:
                    # 路由已由并发请求更新，不再持有旧锁；新目标也可能刚好耗尽。
                    await stack.aclose()
                    context = current
                    bound = current.account_key
                    switch_reason = None
                    upstream = continuation_payload(original, current, switching=False)
                    last_error = None
                    continue
                context = current
                attempted.add(bound)
                bound = None
                upstream = continuation_payload(original, context, switching=True)
                continue
            try:
                lease = await self._acquire_for_model(model, bound, attempted, last_error)
            except BoundAccountUnavailable:
                # 排队期间原账号也可能刚好耗尽。停用、删除和登录失效仍沿用原错误。
                if not context or not bound or not (switch_reason := self._quota_reason(bound)):
                    raise
                continue
            attempted.add(lease.account_key)
            runtime = self.runtimes[lease.account_key]
            self._set_request_account(runtime.record)
            emitted = False
            try:
                if not stream:
                    response = await self._create_with_authorizations(runtime, upstream)
                    self._remember_response(response, runtime, upstream, context, switch_reason, binding)
                    yield response
                    return
                # 中途失败的流只丢弃本次收集的摘要，不能改变任何已有绑定。
                async for event in self._stream_with_authorizations(runtime, upstream):
                    emitted = True
                    if event.get("type") in ("response.output_item.added", "response.output_item.done"):
                        binding.observe(event.get("item"))
                    response = event.get("response")
                    if event.get("type") == "response.completed" and isinstance(response, dict):
                        self._remember_response(response, runtime, upstream, context, switch_reason, binding)
                    yield event
                return
            except (ModelNotSupported, ModelCatalogUnavailable) as error:
                if emitted or bound is not None:
                    raise
                last_error = error
            except OAuthLoginRequired as error:
                last_error = error
                if bound is not None:
                    raise self._bound_auth_error() from error
                if emitted:
                    raise
            except CodexHTTPStatusError as error:
                last_error = error
                # 非流式聚合也可能已收到上游工具调用，不能换号重放。
                emitted = emitted or error.emitted
                if model and error.error_code == "model_not_found":
                    self._reject_model(runtime, model, error)
                    if emitted or bound is not None:
                        raise
                    continue
                if error.status_code not in {401, 403, 429}:
                    raise
                await self._handle_switchable_error(runtime, error)
                if bound is not None and error.status_code in {401, 403}:
                    raise self._bound_auth_error() from error
                if emitted:
                    raise
                if context and context.account_key and error.status_code == 429:
                    reason = self._quota_reason(lease.account_key, error)
                    if not reason:
                        raise
                    if bound is not None:
                        switch_reason = reason
            finally:
                await lease.release()
        if switch_reason and (last_error is None or getattr(last_error, "status_code", None) == 429):
            raise QuotaExhausted("当前没有可接续的账号，请等待额度重置或启用其他支持该模型的账号")
        if isinstance(last_error, (ModelNotSupported, ModelCatalogUnavailable)):
            raise last_error
        if isinstance(last_error, CodexHTTPStatusError) and (
            last_error.status_code == 429 or last_error.error_code == "model_not_found"
        ):
            raise last_error
        raise NoAvailableOAuthAccounts("没有可用的 OAuth 账号，请检查账号登录状态、启用状态和额度") from last_error

    async def _create_with_authorizations(self, runtime: AccountRuntime, payload: dict[str, Any]) -> dict[str, Any]:
        """同账号内先回退授权，保持绑定链、调度槽和请求元数据不变。"""
        attempted: set[str | None] = set()
        for _attempt in range(4):
            fingerprint = runtime.credentials_fingerprint
            attempted.add(fingerprint)
            try:
                return await runtime.client.create_response(payload)
            except (OAuthLoginRequired, CodexHTTPStatusError) as error:
                if not self._is_auth_failure(error):
                    raise
                ready = self._reject_authorization(runtime, error, fingerprint)
                if isinstance(error, CodexHTTPStatusError) and error.emitted:
                    raise
                if not ready or runtime.credentials_fingerprint in attempted:
                    raise
                await self._check_backup_model(runtime, payload.get("model"))
        raise OAuthLoginRequired("OAuth authorization changed too frequently")

    async def _stream_with_authorizations(self, runtime: AccountRuntime, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """仅在尚未输出任何事件时回退，已输出的流不能重放。"""
        attempted: set[str | None] = set()
        for _attempt in range(4):
            fingerprint = runtime.credentials_fingerprint
            attempted.add(fingerprint)
            emitted = False
            try:
                async for event in runtime.client.stream_response(payload):
                    emitted = True
                    yield event
                return
            except (OAuthLoginRequired, CodexHTTPStatusError) as error:
                if not self._is_auth_failure(error):
                    raise
                ready = self._reject_authorization(runtime, error, fingerprint)
                if emitted or not ready or runtime.credentials_fingerprint in attempted:
                    raise
                await self._check_backup_model(runtime, payload.get("model"))
        raise OAuthLoginRequired("OAuth authorization changed too frequently")

    @staticmethod
    def _is_auth_failure(error: Exception) -> bool:
        """额度、服务过载和网络异常均不能消耗备用授权。"""
        return isinstance(error, OAuthLoginRequired) or (
            isinstance(error, CodexHTTPStatusError)
            and error.error_code != "model_not_found" and error.status_code in {401, 403}
        )

    def _reject_authorization(self, runtime: AccountRuntime, error: Exception, fingerprint: str | None) -> bool:
        """拒绝实际失败来源，迟到的旧错误不能隔离当前新授权。"""
        rejected = getattr(error, "credentials_fingerprint", None) or fingerprint
        try:
            if rejected:
                self.store.authorizations(runtime.record.key).reject(rejected)
        except OSError:
            self._mark_login_required(runtime)
            runtime.last_error += "；认证失败状态保存失败"
            return False
        ready = self._check_account_credentials(runtime)
        self._update_scheduler()
        return ready

    def request_account_metadata(self) -> dict[str, str | RequestQuota] | None:
        """返回当前请求最后一次实际选中账户的安全元数据。"""
        metadata = self._request_account.get()
        return dict(metadata) if metadata is not None else None

    def request_log_id(self) -> str | None:
        """流式和非流式都使用同一个请求上下文中的本地日志编号。"""
        binding = self._request_binding.get()
        return binding.log_id if binding else None

    def request_binding_diagnostics(self) -> BindingDiagnostics | None:
        """只返回可持久化的统计和结果，避免后续事件影响已写入的快照。"""
        binding = self._request_binding.get()
        return binding.info.model_copy() if binding else None

    def _observe_output_item(self, item: object) -> None:
        """聚合响应使用与流式请求相同的逐项记录规则。"""
        binding = self._request_binding.get()
        if binding:
            binding.observe(item)

    async def sync_global(self) -> OAuthAccountRecord | None:
        """强制同步全局 Codex 登录并刷新运行账号集合。"""
        record = await self.sync.sync_once(force=True, manual=True)
        self._rebuild_runtimes()
        if record is not None and record.enabled:
            await self.refresh_account(record.key)
        return record

    async def refresh_account(self, key: str, *, manual: bool = False) -> dict[str, Any] | None:
        """等待该账号的共享刷新，调用方断开不能取消其他调用方等待的任务。"""
        return await asyncio.shield(self._start_account_refresh(key, manual=manual))

    def _start_account_refresh(self, key: str, *, manual: bool = False) -> asyncio.Task[dict[str, Any] | None]:
        """启动单账号任务；后台调度只派发，不等待整个批次完成。"""
        task = self._refresh_tasks.get(key)
        if task is None or task.done():
            task = asyncio.create_task(self._refresh_account_bounded(key, manual=manual))
            self._refresh_tasks[key] = task
        return task

    async def _refresh_account_bounded(self, key: str, *, manual: bool) -> dict[str, Any] | None:
        """给完整刷新设置时限，失败后淘汰会话并保留最后成功数据。"""
        runtime = self.runtimes.get(key)
        # 只有显式的单账号手动刷新能查询停用账号，排队期间也可能发生停用。
        if runtime is None or key in self._deleting or (not manual and not runtime.record.enabled):
            return None
        generation = runtime.auth_generation
        before = runtime.usage
        try:
            self._check_account_credentials(runtime)
            generation = runtime.auth_generation
            async with asyncio.timeout(ACCOUNT_REFRESH_TIMEOUT_SECONDS):
                for _attempt in range(3):
                    self._check_account_credentials(runtime)
                    fingerprint = runtime.credentials_fingerprint
                    attempt_generation = runtime.auth_generation
                    before = runtime.usage
                    try:
                        usage = await self._refresh_account_once(key, manual=manual)
                        if usage is None and runtime.status == "available" and runtime.auth_generation != attempt_generation:
                            # 原生会话刷新了凭据或期间发生新登录，立即用新代次重读一次。
                            generation = runtime.auth_generation
                            continue
                        return usage
                    except CodexUsageAuthError as error:
                        # RPC 同样绑定实际开始读取的授权，旧会话错误不能误伤新登录。
                        if not self._reject_authorization(runtime, error, fingerprint):
                            session = self._usage_sessions.pop(key, None)
                            if session is not None:
                                await self._close_usage_session(session)
                            return None
                        generation = runtime.auth_generation
                return None
        except Exception as error:
            if self._refresh_is_current(runtime, generation):
                # 等待 RPC 时若已收到有效响应头，迟到的异常不能让更新后的额度重新报错。
                if runtime.usage is before:
                    runtime.usage_refresh_failures += 1
                    runtime.last_error = usage_failure_reason(error).value
                runtime.next_refresh_at = time.time() + 30
            # 不透传原始异常，避免把上游凭据或响应内容写进管理接口。
            session = self._usage_sessions.pop(key, None)
            if session is not None:
                await self._close_usage_session(session)
            return None

    @staticmethod
    async def _close_usage_session(session: CodexUsageSession) -> None:
        """为会话清理设置独立上限，坏会话不能阻塞后续刷新或停服。"""
        try:
            async with asyncio.timeout(SESSION_CLEANUP_TIMEOUT_SECONDS):
                await session.close()
        except Exception:
            logger.warning("额度读取会话清理失败或超时，已停止复用")

    async def _refresh_account_once(self, key: str, *, manual: bool) -> dict[str, Any] | None:
        """读取指定账号额度并更新调度权重。"""
        runtime = self.runtimes.get(key)
        if runtime is None:
            return None
        credentials_ready = self._check_account_credentials(runtime)
        self._update_scheduler()
        generation = runtime.auth_generation
        if runtime.reset_usage_session:
            session = self._usage_sessions.pop(key, None)
            runtime.reset_usage_session = False
            if session is not None:
                await self._close_usage_session(session)
        if not credentials_ready:
            runtime.next_refresh_at = time.time() + 30
            return None
        # 重试或等待旧会话关闭后，再次确认后台任务仍允许发起查询。
        if key in self._deleting or (not manual and not runtime.record.enabled):
            return None
        if not self._refresh_is_current(runtime, generation):
            return None
        session = self._usage_sessions.get(key)
        if session is None:
            selected = self.store.authorizations(key).select()
            session = CodexUsageSession(account_home=selected.auth_path.parent)
            self._usage_sessions[key] = session
        before = runtime.usage
        usage = await fetch_codex_usage_snapshot(
            client_version=_codex_client_version(),
            app_server_rpc=session.read_rate_limits,
        )
        # 调用失败或重新登录可能发生在额度请求期间，旧结果不能覆盖新的认证状态。
        if not self._refresh_is_current(runtime, generation):
            return None
        if runtime.usage is not before and runtime.usage:
            # RPC 等待期间可能连续收到多份响应头，按窗口保留较新的数据。
            latest = runtime.usage["rateLimit"]["windows"]
            old = {w["limitWindowSeconds"]: w for w in (before or {}).get("rateLimit", {}).get("windows", [])}
            changed = {w["limitWindowSeconds"]: w for w in latest if old.get(w["limitWindowSeconds"]) is not w}
            limit = usage.get("rateLimit", {})
            windows = {w["limitWindowSeconds"]: w for w in limit.get("windows", [])}
            windows.update(changed)
            usage = {**usage, "rateLimit": {**limit, "windows": [windows[k] for k in sorted(windows)]}}
        return self._apply_usage(runtime, usage)

    def _apply_usage(
        self, runtime: AccountRuntime, usage: dict[str, Any], *, header_at: float | None = None,
    ) -> dict[str, Any]:
        """让响应头和后台额度查询共用限流、调度及刷新规则。"""
        # 未收到明确的限流标记时，任一调度窗口归零也要暂停，等待新快照恢复。
        windows = self._dispatch_windows(usage)
        remaining = min((window.remaining_percent for window in windows), default=100.0)
        if remaining <= 0:
            # 账号详情的主额度状态与本地调度一致，附加模型的独立额度保持原样。
            usage = {**usage, "rateLimit": {**usage["rateLimit"], "allowed": False, "limitReached": True}}
        # 合并响应头和后台结果时，未被更新的窗口保留原对象和采样时间。
        previous = {w["limitWindowSeconds"]: w for w in
                    (runtime.usage or {}).get("rateLimit", {}).get("windows", [])}
        now = time.time()
        observed = {}
        for window in usage.get("rateLimit", {}).get("windows", []):
            seconds = window["limitWindowSeconds"]
            if previous.get(seconds) is window:
                observed[seconds] = runtime.window_observed_at.get(seconds, runtime.last_successful_refresh_at)
            else:
                observed[seconds] = header_at if header_at is not None else now
        runtime.window_observed_at = observed
        runtime.usage = usage
        runtime.last_successful_refresh_at = now
        runtime.usage_refresh_failures = 0
        runtime.status = "available" if usage.get("rateLimit", {}).get("allowed", True) else "rate_limited"
        runtime.last_error = None
        interval = 30 if remaining < 5 else 60 if remaining < 10 else 300
        # 高频请求不能把包含附加额度的定时刷新一直推迟。
        due = runtime.last_successful_refresh_at + interval
        runtime.next_refresh_at = min(runtime.next_refresh_at, due) if header_at is not None else due
        self._update_scheduler()
        return usage

    async def refresh_enabled_accounts(self) -> dict[str, Any]:
        """并发刷新全部启用账号，并返回最新脱敏快照。"""
        enabled_keys = [key for key, runtime in self.runtimes.items() if runtime.record.enabled]
        await asyncio.gather(*(self.refresh_account(key) for key in enabled_keys), return_exceptions=True)
        return self.snapshot()

    async def delete_account(self, key: str) -> None:
        """删除账号，并关闭该账号持有的额度会话。"""
        if self.store.get(key) is None:
            raise KeyError(key)
        if self.store.dispatch_mode == "single" and key == self.store.single_account_key:
            raise ValueError("select another single account before deleting this account")
        if key in self._deleting or self.scheduler.active_snapshot()[1].get(key):
            raise ValueError("该账号正在处理请求或删除中，请稍后重试")
        # 扫描日志期间禁止新请求选中该账号，其他账号仍可正常转发。
        self._deleting.add(key)
        self._update_scheduler()
        try:
            await self._remove_account(key)
        finally:
            self._deleting.discard(key)
            self._rebuild_runtimes()

    async def _remove_account(self, key: str) -> None:
        """停止后台查询，再一起清理账号、请求和用量。"""
        # 等待查询结束后再移除目录，迟到的结果不会写入重新添加的同名账号。
        for tasks in (self._model_tasks, self._refresh_tasks):
            task = tasks.pop(key, None)
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        # app-server 仍以账号目录作为 CODEX_HOME，必须先停进程再删除凭据目录。
        session = self._usage_sessions.pop(key, None)
        if session is not None:
            await self._close_usage_session(session)
        cleanup = purge_account_logs(
            self.config.project_root / "logs" / "requests.jsonl", self.config.usage.path, {key},
        )
        await self.store.delete(key, cleanup=cleanup)
        self.bindings.failures.delete_account(key)

    def usage_for_statistics(self) -> list[dict[str, Any]]:
        """日志轮询仅读取内存中的额度与归属，不检查凭据或更新调度状态。"""
        now = time.time()
        return [
            {
                "key": runtime.record.key, "alias": runtime.record.alias, "usage": runtime.usage,
                "lastSuccessfulRefreshAt": runtime.last_successful_refresh_at,
                "windowObservedAt": runtime.window_observed_at,
                "usageStale": runtime.usage_stale(now),
            }
            for runtime in self.runtimes.values()
            # 额度已用完或手动停用不影响查阅历史，只有授权失效才隐藏。
            if runtime.credentials_fingerprint and runtime.status not in {"login_required", "auth_error"}
        ]

    def snapshot(self) -> dict[str, Any]:
        """返回不包含 token 的多账号管理快照。"""
        self._rebuild_runtimes()
        global_active, account_active, waiting_count = self.scheduler.active_snapshot()
        items = []
        # 预计占比和详情与本次调度快照使用相同的窗口、倍率和时间。
        now = time.time()
        candidates = self.scheduler.candidates()
        weights = {item.key: account_dispatch_weight(item, now=now) for item in candidates}
        details = {item.key: item.quota_details(now) for item in candidates}
        weight_total = sum(weights.values()) or 1.0
        for record in self.store.list():
            runtime = self.runtimes.get(record.key)
            items.append(
                {
                    "key": record.key,
                    "alias": record.alias,
                    "enabled": record.enabled,
                    "source": self.store.authorizations(record.key).active_source or record.source,
                    "authorizations": self.store.authorizations(record.key).snapshot(),
                    "maxConcurrency": record.max_concurrency,
                    "currentConcurrency": account_active.get(record.key, 0),
                    "status": runtime.status if runtime else "login_required",
                    "lastError": runtime.last_error if runtime else None,
                    "usage": runtime.usage if runtime else None,
                    "modelCatalog": runtime.models.snapshot(
                        refreshing=record.key in self._model_tasks and not self._model_tasks[record.key].done(),
                    ) if runtime else None,
                    "weight": weights.get(record.key, 0.0),
                    "weightWindows": details.get(record.key, []),
                    "weightMultiplier": record.weight_multiplier,
                    "estimatedShare": weights.get(record.key, 0.0) / weight_total,
                    "nextRefreshAt": runtime.next_refresh_at if runtime and record.enabled else 0,
                    "lastSuccessfulRefreshAt": runtime.last_successful_refresh_at if runtime else 0,
                    "usageRefreshFailures": runtime.usage_refresh_failures if runtime else 0,
                    "usageStale": runtime is None or runtime.usage_stale(now),
                    "usageRefreshing": record.key in self._refresh_tasks and not self._refresh_tasks[record.key].done(),
                }
            )
        return {
            "accounts": items,
            "dispatchRevision": self.store.dispatch_revision,
            "dispatchMode": self.store.dispatch_mode,
            "singleAccountKey": self.store.single_account_key,
            "globalCurrentConcurrency": global_active,
            "globalMaxConcurrency": self.scheduler.global_max,
            "waitingQueueSize": waiting_count,
        }

    async def set_dispatch(
        self,
        *,
        mode: str,
        single_account_key: str | None = None,
        enabled_account_keys: set[str] | None = None,
        expected_revision: object = ...,
        client_ip: str | None = None,
    ) -> dict[str, Any]:
        """原子更新调度策略，并立即刷新运行时和调度候选。"""
        await self.store.set_dispatch(
            mode=mode,
            single_account_key=single_account_key,
            enabled_account_keys=enabled_account_keys,
            expected_revision=expected_revision,
            client_ip=client_ip,
        )
        self._rebuild_runtimes()
        return self.snapshot()

    def _rebuild_runtimes(self) -> None:
        """根据注册表增量重建账号客户端。"""
        records = {item.key: item for item in self.store.list()}
        for key in list(self.runtimes):
            if key not in records:
                self.runtimes.pop(key)
        for key, record in records.items():
            existing = self.runtimes.get(key)
            if existing is not None:
                # 恢复调度后在下一轮主动更新，不沿用停用时的缓存期限。
                if record.enabled and not existing.record.enabled:
                    existing.next_refresh_at = 0
                existing.record = record
                # 同账号重新登录可能不改变注册信息，仍必须重新核对凭据。
                self._check_account_credentials(existing)
                continue
            auth = AccountPoolAuth(self.store.authorizations(key))
            self.runtimes[key] = AccountRuntime(
                record=record,
                client=CodexClient(auth=auth, config=self.config.codex),
            )
            runtime = self.runtimes[key]
            runtime.client.on_attempt = partial(self._start_quota_attempt, runtime)
            runtime.client.on_quota = partial(self._observe_quota, runtime)
            runtime.client.on_output_item = self._observe_output_item
            self._check_account_credentials(self.runtimes[key])
        self._update_scheduler()

    def _check_account_credentials(self, runtime: AccountRuntime) -> bool:
        """检查隔离凭据，失效账号只有换成新的未过期凭据才允许重新入池。"""
        selected = self.store.authorizations(runtime.record.key).select()
        if selected is None:
            if runtime.status != "login_required" or runtime.credentials_fingerprint is not None:
                self._mark_login_required(runtime)
            return False
        credentials = selected.credentials
        fingerprint = selected.fingerprint
        blocked = runtime.status in {"login_required", "auth_error"}
        if blocked and credentials_expired_or_near(credentials):
            return False
        if fingerprint != runtime.credentials_fingerprint:
            runtime.reset_usage_session = runtime.reset_usage_session or blocked or runtime.credentials_fingerprint is not None
            runtime.credentials_fingerprint = fingerprint
            runtime.auth_generation += 1
            runtime.models = AccountModels()
            runtime.quota_history = QuotaHistory()
            runtime.next_refresh_at = 0
            if blocked or runtime.usage_refresh_failures:
                runtime.usage_refresh_failures = 0
                runtime.last_error = None
            if blocked:
                runtime.status = "available"
        return True

    def _mark_login_required(self, runtime: AccountRuntime) -> None:
        """立即隔离认证失败账号，保留启用设置供重新登录后恢复。"""
        runtime.credentials_fingerprint = None
        runtime.models = AccountModels()
        runtime.quota_history = QuotaHistory()
        runtime.status = "login_required"
        runtime.usage_refresh_failures = 0
        runtime.last_error = "OAuth 凭据缺失或失效，请重新登录"
        runtime.auth_generation += 1
        runtime.reset_usage_session = True
        runtime.next_refresh_at = time.time() + 30
        self._update_scheduler()

    def _refresh_is_current(self, runtime: AccountRuntime, generation: int) -> bool:
        """防止旧额度读取结果复活已失效、已删除或刚更换凭据的账号。"""
        if self.runtimes.get(runtime.record.key) is not runtime:
            return False
        ready = self._check_account_credentials(runtime)
        self._update_scheduler()
        return ready and runtime.auth_generation == generation

    @staticmethod
    def _bound_auth_error() -> BoundAccountUnavailable:
        """绑定会话认证失败时明确报错，禁止切换到其他账号继续上下文。"""
        return BoundAccountUnavailable("原会话的 OAuth 账号认证失效，请重新登录该账号或发起新会话")

    async def _handle_switchable_error(self, runtime: AccountRuntime, error: CodexHTTPStatusError) -> None:
        """处理认证或额度错误，并让普通请求切换其他账号。"""
        if error.status_code in {401, 403}:
            # 授权回退层已经按实际指纹处理，不能再次拒绝刚切换的备用凭据。
            self._check_account_credentials(runtime)
        else:
            runtime.status = "rate_limited"
            runtime.last_error = "5 小时额度或请求频率受限"
            if runtime.record.enabled:
                await self.refresh_account(runtime.record.key)
        self._update_scheduler()

    async def _background_loop(self) -> None:
        """后台同步全局登录，并按每账号自适应时间刷新额度。"""
        last_forced_sync = time.monotonic()
        try:
            while True:
                await asyncio.sleep(BACKGROUND_POLL_SECONDS)
                try:
                    force_sync = time.monotonic() - last_forced_sync >= 300
                    async with asyncio.timeout(SYNC_TIMEOUT_SECONDS):
                        record = await self.sync.sync_once(force=force_sync)
                    if force_sync:
                        last_forced_sync = time.monotonic()
                    if record is not None:
                        self._rebuild_runtimes()
                        if record.enabled:
                            self._start_account_refresh(record.key)
                except Exception:
                    # 单次同步失败不能让刷新循环永久退出，也不能暴露原始认证错误。
                    logger.warning("OAuth 登录同步失败，后台额度刷新将继续重试")
                now = time.time()
                self.bindings.failures.cleanup(self.bindings.clock())
                for key, runtime in self.runtimes.items():
                    if runtime.record.enabled and key not in self._deleting and runtime.next_refresh_at <= now:
                        self._start_account_refresh(key)
                self._start_due_models()
        except asyncio.CancelledError:
            return

    def _available_keys(self) -> set[str]:
        """返回当前启用且未被暂停的账号键。"""
        return {item.key for item in self.scheduler.candidates() if item.available}

    def _update_scheduler(self) -> None:
        self.scheduler.update_accounts(self._candidates())

    def _candidates(self) -> list[AccountCandidate]:
        """把账号运行状态转换为调度快照。"""
        candidates = []
        for runtime in self.runtimes.values():
            candidates.append(
                AccountCandidate(
                    key=runtime.record.key,
                    plan_type=str((runtime.usage or {}).get("planType") or "unknown"),
                    windows=self._dispatch_windows(runtime.usage),
                    enabled=runtime.record.enabled and runtime.record.key not in self._deleting,
                    status=runtime.status,
                    max_concurrency=runtime.record.max_concurrency,
                    weight_multiplier=runtime.record.weight_multiplier,
                    models=runtime.models,
                )
            )
        return candidates

    @staticmethod
    def _upstream_payload(payload: dict[str, Any]) -> dict[str, Any]:
        """移除仅供本地账号粘性使用、Codex backend 不支持的字段。"""
        upstream = dict(payload)
        upstream.pop("previous_response_id", None)
        return upstream

    def _start_quota_attempt(self, runtime: AccountRuntime) -> None:
        """同一请求的重试也要清除前一次响应头，并中断并发请求的校准。"""
        self._set_request_account(runtime.record)
        active = self.scheduler.active_snapshot()[1].get(runtime.record.key, 0)
        runtime.quota_history.start(concurrent=active > 1)

    def _observe_quota(self, runtime: AccountRuntime, snapshot: RequestQuota, fingerprint: str) -> None:
        """请求上下文保存独立快照，账号状态仅接收当前有效授权的读数。"""
        key = runtime.record.key
        metadata = self._request_account.get()
        if not metadata or metadata.get("account_key") != key or self.runtimes.get(key) is not runtime:
            return
        if runtime.credentials_fingerprint is None:
            return
        if fingerprint != runtime.credentials_fingerprint:
            # 发请求前可能自动刷新了令牌，也可能是旧授权的响应迟到。
            if not self._check_account_credentials(runtime) or fingerprint != runtime.credentials_fingerprint:
                return
        observed = runtime.quota_history.observe(snapshot)
        self._request_account.set({**metadata, "quota": observed})
        if runtime.status == "available" and runtime.record.enabled:
            usage = merge_request_quota(runtime.usage, observed)
            if usage is not None:
                self._apply_usage(runtime, usage, header_at=observed.observed_at)

    def _remember_response(
        self, response: dict[str, Any], runtime: AccountRuntime, payload: dict[str, Any],
        context: ResponseBinding | None, switch_reason: str | None, binding: RequestBinding,
    ) -> None:
        """只绑定上游完成的输出，额度估算仅写入当前请求日志。"""
        info = binding.info
        output = response.get("output")
        if isinstance(output, list):
            for item in output:
                binding.observe(item)
        if response.get("status") in (None, "completed"):
            response_id = response.get("id")
            if not isinstance(response_id, str) or not response_id:
                response_id = None
            info.has_response_id = response_id is not None
            info.output_reasoning = bool(info.output_reasoning)
            has_output_key = info.has_response_id or bool(binding.output_keys)
            moves_route = context is not None and context.account_key != runtime.record.key
            if not has_output_key and not moves_route:
                info.write = "no_keys"
            else:
                try:
                    self.bindings.bind(
                        response_id, runtime.record.key,
                        item_keys=binding.output_keys, context=context,
                    )
                except sqlite3.Error as error:
                    # 已生成结果不能重试，避免重复执行工具。只记录失败事实，不回显数据库异常。
                    info.write = "failed"
                    info.write_error = failure_reason(error)
                    if has_output_key:
                        info.evidence_saved = self.bindings.note_failed_write(
                            response_id, binding.output_keys, log_id=binding.log_id,
                            account_key=runtime.record.key, reason=info.write_error,
                        )
                    logger.warning("响应已完成，但会话绑定写入失败")
                else:
                    info.write = "saved" if has_output_key else "route_only"
                    info.rebuilt = context is not None and context.account_key is None
            if context and switch_reason and info.write in ("saved", "route_only"):
                # 记录在最终成功请求上，保留目标账号的额度和 Tokens，失败尝试不被计为成功切换。
                self._request_account.set({
                    **(self._request_account.get() or {}),
                    "switched_from": context.account_key, "switch_reason": switch_reason,
                })
        metadata = self._request_account.get() or {}
        quota = metadata.get("quota")
        model = payload.get("model")
        if isinstance(quota, RequestQuota) and isinstance(model, str):
            usage = extract_usage(response.get("usage"))
            if usage:
                enriched = runtime.quota_history.finish(quota, model, payload.get("service_tier"), usage["total"])
                self._request_account.set({**metadata, "quota": enriched})

    def _set_request_account(self, record: OAuthAccountRecord) -> None:
        """把已选账户写入当前异步请求上下文。"""
        self._request_account.set(
            {
                "account_key": record.key,
                "account_alias": record.alias,
            }
        )

    @staticmethod
    def _dispatch_windows(usage: dict[str, Any] | None) -> tuple[DispatchWindow, ...]:
        """按时长识别主额度的 5h 和 Weekly，非标准组合沿用最短窗口兜底。"""
        if not isinstance(usage, dict):
            return ()
        rate_limit = usage.get("rateLimit")
        windows = rate_limit.get("windows", []) if isinstance(rate_limit, dict) else []
        by_seconds: dict[int, DispatchWindow] = {}
        for item in windows:
            if not isinstance(item, dict):
                continue
            seconds = _integer(item.get("limitWindowSeconds"))
            if seconds > 0:
                by_seconds[seconds] = DispatchWindow(
                    seconds, float(item.get("remainingPercent", 100)), float(item.get("resetAt") or 0),
                )
        if FIVE_HOUR_SECONDS in by_seconds:
            # 保留旧版对非标准组合的 5h 优先规则，只与同一主额度的周窗口配对。
            return tuple(by_seconds[s] for s in (FIVE_HOUR_SECONDS, WEEKLY_SECONDS) if s in by_seconds)
        return (by_seconds[min(by_seconds)],) if by_seconds else ()
