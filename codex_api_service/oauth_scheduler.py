"""多 OAuth 账号的额度权重、并发限制与等待队列。"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

from .account_models import AccountModels


PLAN_FACTORS = {"pro": 1.0, "plus": 0.05, "business": 0.05}
FIVE_HOUR_SECONDS = 5 * 60 * 60
WEEKLY_SECONDS = 7 * 24 * 60 * 60


@dataclass(frozen=True)
class DispatchWindow:
    """按真实窗口时长把剩余量统一折算成周额度。"""

    seconds: int
    remaining_percent: float
    resets_at: float

    @property
    def capacity(self) -> float:
        """一份 5h 满额相当于四分之一周，其他单窗口保持原基准。"""
        return 0.25 if self.seconds == FIVE_HOUR_SECONDS else 1.0

    def rate(self, now: float) -> float:
        """每分钟可分配的周额度，重置时间缺失时按完整周期估算。"""
        remaining = max(0.0, self.remaining_percent) / 100 * self.capacity
        seconds = self.resets_at - now if self.resets_at > 0 else self.seconds
        return remaining / max(seconds / 60, 1.0)


@dataclass(frozen=True)
class AccountCandidate:
    """描述调度器需要的账号非敏感状态。"""

    key: str
    plan_type: str = "unknown"
    windows: tuple[DispatchWindow, ...] = ()
    enabled: bool = True
    status: str = "available"
    max_concurrency: int | None = None
    weight_multiplier: float = 1.0
    # 独立使用调度器时可不提供目录，账号池总是传入当前授权的目录。
    models: AccountModels | None = None

    @property
    def available(self) -> bool:
        """耗尽时排除候选，不能只将权重清零后仍允许被选中。"""
        return self.enabled and self.status == "available" and all(w.remaining_percent > 0 for w in self.windows)

    def quota_details(self, now: float) -> list[dict]:
        """详情与调度共用窗口速率，相同速率的窗口共同限制分配。"""
        rates = [window.rate(now) for window in self.windows]
        minimum = min(rates, default=None)
        return [
            {
                "limitWindowSeconds": window.seconds,
                "capacity": window.capacity,
                "ratePerMinute": rate,
                "limiting": rate == minimum,
            }
            for window, rate in zip(self.windows, rates)
        ]


class BoundAccountUnavailable(RuntimeError):
    """表示响应链绑定账号当前不能继续请求。"""

    status_code = 409
    error_code = "previous_response_account_unavailable"


class QueueWaitTimeout(RuntimeError):
    """表示请求等待并发槽位超时。"""


class NoAvailableOAuthAccounts(RuntimeError):
    """表示当前没有可调度的 OAuth 账号，不应继续等待并发槽。"""

    status_code = 503
    error_code = "oauth_accounts_unavailable"
    error_type = "service_unavailable_error"


class ModelNotSupported(RuntimeError):
    """存在正常账号，但没有可调用目标模型的账号。"""

    status_code = 400
    error_code = "model_not_found"
    error_type = "invalid_request_error"


class ModelCatalogUnavailable(RuntimeError):
    """目录暂时不可用时不能误报模型不存在。"""

    status_code = 503
    error_code = "model_catalog_unavailable"
    error_type = "service_unavailable_error"


def account_dispatch_weight(account: AccountCandidate, *, now: float | None = None) -> float:
    """取更紧张的窗口速率，套餐和自定义倍率各应用一次。"""
    if not account.available:
        return 0.0
    current = time.time() if now is None else now
    plan_factor = PLAN_FACTORS.get(account.plan_type.strip().lower(), 0.05)
    # 首次读取额度之前沿用原来的 100% / 300 分钟兜底，避免凭空添加额度窗口。
    rate = min((window.rate(current) for window in account.windows), default=1 / 300)
    return plan_factor * rate * account.weight_multiplier


class AccountLease:
    """表示一次请求占用的全局和账号并发槽位。"""

    def __init__(self, scheduler: "OAuthScheduler", account_key: str) -> None:
        self._scheduler = scheduler
        self.account_key = account_key
        self._released = False

    async def release(self) -> None:
        """幂等释放当前请求占用的槽位。"""
        if self._released:
            return
        self._released = True
        await self._scheduler._release(self.account_key)

    async def __aenter__(self) -> "AccountLease":
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.release()


class OAuthScheduler:
    """使用平滑加权轮询分配账号，并原子执行两级并发限制。"""

    def __init__(
        self,
        *,
        global_max: int | None,
        queue_timeout_seconds: float = 600,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.global_max = global_max
        self.queue_timeout_seconds = queue_timeout_seconds
        self.clock = clock
        self._accounts: dict[str, AccountCandidate] = {}
        self._account_active: dict[str, int] = {}
        self._global_active = 0
        self._smooth_current: dict[str, float] = {}
        self._condition = asyncio.Condition()
        self._waiters: deque[object] = deque()

    def update_accounts(self, accounts: list[AccountCandidate]) -> None:
        """替换调度账号快照，同时保留仍存在账号的累计权重和计数。"""
        multiplier_changed = any(
            item.key in self._accounts and item.weight_multiplier != self._accounts[item.key].weight_multiplier
            for item in accounts
        )
        self._accounts = {item.key: item for item in accounts}
        self._account_active = {key: self._account_active.get(key, 0) for key in self._accounts}
        # 手动调整立即以新比例开始，不让旧累计分数拖延；在途请求和槽位计数保持不变。
        self._smooth_current = {
            key: 0.0 if multiplier_changed else self._smooth_current.get(key, 0.0)
            for key in self._accounts
        }
        if self._waiters:
            asyncio.create_task(self._wake_waiters())

    async def _wake_waiters(self) -> None:
        """账号或模型目录变化后，让排队请求立即重新判断候选。"""
        async with self._condition:
            self._condition.notify_all()

    def active_snapshot(self) -> tuple[int, dict[str, int], int]:
        """返回当前全局并发、账号并发和等待队列计数。"""
        return self._global_active, dict(self._account_active), len(self._waiters)

    def candidates(self) -> tuple[AccountCandidate, ...]:
        """供账号池复用当前候选，避免模型目录、预计占比与实际可调度范围不一致。"""
        return tuple(self._accounts.values())

    async def acquire(
        self,
        *,
        bound_account_key: str | None = None,
        excluded_account_keys: set[str] | None = None,
        model: str | None = None,
    ) -> AccountLease:
        """按 FIFO 等待并原子获取全局与账号槽位。"""
        token = object()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.queue_timeout_seconds
        async with self._condition:
            self._waiters.append(token)
            try:
                while True:
                    if self._waiters[0] is token:
                        account_key = self._choose_available(bound_account_key, excluded_account_keys or set(), model)
                        if account_key is not None:
                            self._waiters.popleft()
                            self._global_active += 1
                            self._account_active[account_key] = self._account_active.get(account_key, 0) + 1
                            self._condition.notify_all()
                            return AccountLease(self, account_key)
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise QueueWaitTimeout("OAuth account concurrency queue timed out")
                    await asyncio.wait_for(self._condition.wait(), timeout=remaining)
            except asyncio.TimeoutError as error:
                raise QueueWaitTimeout("OAuth account concurrency queue timed out") from error
            finally:
                if token in self._waiters:
                    self._waiters.remove(token)
                    self._condition.notify_all()

    def _choose_available(
        self, bound_account_key: str | None, excluded_account_keys: set[str], model: str | None,
    ) -> str | None:
        """在当前槽位状态下选择绑定账号或普通加权账号。"""
        if bound_account_key is not None:
            account = self._accounts.get(bound_account_key)
            if account is None or not account.available:
                raise BoundAccountUnavailable(
                    "previous_response_id 所属 OAuth 账户当前不可用，请重新登录该账号或不带 previous_response_id 发起新会话"
                )
        eligible = [
            item
            for item in self._accounts.values()
            if item.key not in excluded_account_keys
            and (bound_account_key is None or item.key == bound_account_key)
            and item.available
        ]
        if not eligible:
            raise NoAvailableOAuthAccounts("没有可用的 OAuth 账号，请检查账号登录状态、启用状态和额度")
        if model:
            # 在真正发放并发槽时检查最新目录，绑定请求只允许选择原账号。
            now = self.clock()
            support = {item.key: item.models.supports(model, now) if item.models else True for item in eligible}
            eligible = [item for item in eligible if support[item.key]]
            if not eligible:
                if None in support.values():
                    raise ModelCatalogUnavailable("账号模型目录暂不可用，请稍后重试")
                raise ModelNotSupported(f"当前可调度的账号均不支持模型 {model}")
        if self.global_max is not None and self._global_active >= self.global_max:
            return None
        candidates = [item for item in eligible if self._has_account_slot(item)]
        if not candidates:
            return None
        if bound_account_key is not None:
            return bound_account_key
        # 所有候选共享一个时刻，保证同样的重置时间得到相同的分数。
        now = self.clock()
        weighted = [(item, account_dispatch_weight(item, now=now)) for item in candidates]
        total = sum(weight for _, weight in weighted)
        for item, weight in weighted:
            self._smooth_current[item.key] = self._smooth_current.get(item.key, 0.0) + weight
        selected = max(weighted, key=lambda pair: (self._smooth_current[pair[0].key], pair[0].key))[0]
        self._smooth_current[selected.key] -= total
        return selected.key

    def _has_account_slot(self, account: AccountCandidate) -> bool:
        """判断账号是否仍有独立并发槽位。"""
        return account.max_concurrency is None or self._account_active.get(account.key, 0) < account.max_concurrency

    async def _release(self, account_key: str) -> None:
        """释放一次全局和账号并发占用，并唤醒队首。"""
        async with self._condition:
            self._global_active = max(0, self._global_active - 1)
            self._account_active[account_key] = max(0, self._account_active.get(account_key, 0) - 1)
            self._condition.notify_all()
