"""按账号及上游实际重置周期统计本服务请求，不推算缺少边界的历史周期。"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import blake2s
from math import fsum, inf, sumprod
import time
from typing import Any

from .quota_calibration import (
    RESET_DRIFT_SECONDS, ModelKey, Pair, Samples, TokenParts, completed_at, fit_cycle, model_key, paired_drops, token_parts,
)
from .quota_constraints import Charge, constrain
from .request_log import RequestLogEntry, RequestLogStore
from .request_quota import QuotaWindow
from .usage_log import extract_usage

# 日志列表按请求和窗口读取重算值，原始响应头不变。
type Estimates = dict[str, dict[int, dict[str, Any]]]


@dataclass
class _Cycle:
    """每轮独立记账。账号余量读数和单条请求估算是两套独立数据。"""

    start: int
    end: int
    requests: int = 0
    successes: int = 0
    usage: Counter[str] = field(default_factory=Counter)
    reported: int = 0
    estimate: float = 0
    unbounded: float = 0
    estimated: int = 0
    historical: int = 0
    snapshots: list[tuple[float, float]] = field(default_factory=list)
    records: dict[ModelKey, list[tuple[RequestLogEntry, TokenParts, QuotaWindow | None]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    first: tuple[float, float] | None = None
    last: tuple[float, float] | None = None

    def observe(self, at: float, remaining: float) -> None:
        self.snapshots.append((at, remaining))
        # 并发时完成顺序可能和响应头顺序不同，按采样时间确定首末读数。
        if self.first is None or at < self.first[0]:
            self.first = (at, remaining)
        if self.last is None or at > self.last[0]:
            self.last = (at, remaining)

    def record(self, entry: RequestLogEntry, original: QuotaWindow | None) -> None:
        self.requests += 1
        if 200 <= entry.status_code < 400:
            self.successes += 1
            key, parts = model_key(entry), token_parts(entry)
            if key and parts:
                self.records[key].append((entry, parts, original))
        # 与请求日志使用相同的真实用量，缓存和推理明细不重复加到总量里。
        usage = extract_usage(entry.usage)
        if usage is not None:
            self.reported += 1
            self.usage.update(usage)

    def calibrate(
        self, minutes: int, drops: dict[str, Pair], history: dict[ModelKey, Samples],
        estimates: Estimates | None,
    ) -> None:
        """先用本轮全部有效配对校准，再回算本轮请求。历史样本只供后续周期借用。"""
        charges: list[Charge] = []
        for key, records in self.records.items():
            pairs = [(parts, pair) for entry, parts, _ in records
                     if (pair := drops.get(entry.id)) and minutes in pair.drops]
            # 在写入本轮样本前取历史系数，后续周期只能借用此前的有效样本。
            prior = history[key]
            old_weights, old_count = prior.rates(), prior.count
            local = fit_cycle(pairs, minutes, prior)
            weights = local.rates()
            historical = weights is None and old_weights is not None
            weights = weights or old_weights
            count = old_count if historical else local.count
            for entry, parts, original in records:
                if weights:
                    raw, samples = sumprod(parts, weights), count
                elif original and original.estimate_pp is not None:
                    raw, samples = original.estimate_pp, original.samples
                else:
                    continue
                # 日志时间精确到毫秒，不能让同一请求的响应头约束其自身。
                end = completed_at(entry)
                completed = max(end if end is not None else inf, entry.quota.observed_at if entry.quota else 0)
                charges.append(Charge(entry.id, completed, raw, samples, historical, weights is None))

        # 同一窗口所有模型共享一次上限。先约束完整周期，再裁剪日志页的可见条数。
        constrain(charges, self.snapshots)
        self.estimated = len(charges)
        self.historical = sum(item.historical for item in charges)
        self.unbounded = fsum(item.raw for item in charges)
        self.estimate = min(100.0, fsum(item.amount for item in charges))
        if estimates is not None:
            for item in charges:
                if item.original and item.scale == 1:
                    continue
                estimates.setdefault(item.entry_id, {})[minutes] = {
                    "estimate_pp": item.amount, "samples": item.samples, "historical": item.historical,
                    **({"original": True} if item.original else {}),
                    **({"unconstrained_pp": item.raw} if item.scale < 1 else {}),
                }

    def summary(self, minutes: int) -> dict[str, Any]:
        drop = None
        if self.first and self.last and self.first[0] < self.last[0] and self.first[1] >= self.last[1]:
            drop = round(self.first[1] - self.last[1], 8)
        return {
            "minutes": minutes, "start_at": self.start, "end_at": self.end,
            "requests": self.requests, "successes": self.successes,
            "usage": dict(self.usage) if self.reported else None, "reported": self.reported,
            "estimate_pp": self.estimate if self.estimated else None, "estimated": self.estimated,
            **({"historical": self.historical} if self.historical else {}),
            **({"unconstrained_pp": self.unbounded} if self.unbounded > self.estimate else {}),
            "observed_pp": drop,
        }


def _live_window(account: dict[str, Any], seconds: int, now: float) -> dict[str, Any] | None:
    """读取同一份有效窗口，保证游标失效条件和实际参与估算的快照一致。"""
    if account.get("usageStale"):
        return None
    windows = (account.get("usage") or {}).get("rateLimit", {}).get("windows", [])
    for window in windows:
        reset = window.get("resetAt") or 0
        if window.get("limitWindowSeconds") == seconds and now < reset <= now + seconds + RESET_DRIFT_SECONDS:
            return window
    return None


def _observed_at(account: dict[str, Any], seconds: int) -> float:
    """旧版快照只有账号级更新时间，新版优先使用各窗口自己的采样时间。"""
    return account.get("windowObservedAt", {}).get(seconds, account.get("lastSuccessfulRefreshAt", 0))


def estimate_revision(accounts: list[dict[str, Any]]) -> str:
    """后台读数和有效期也会影响估算。用短摘要避免把快照内容放入轮询地址。"""
    now = time.time()
    windows = [
        (account["key"], seconds, window["resetAt"], window.get("remainingPercent"),
         _observed_at(account, seconds))
        for account in accounts for seconds in (18000, 604800)
        if (window := _live_window(account, seconds, now))
    ]
    return blake2s(repr(sorted(windows)).encode(), digest_size=8).hexdigest() if windows else ""


def _cycles(
    entries: list[RequestLogEntry], account: dict[str, Any], minutes: int, now: float,
    drops: dict[str, Pair], estimates: Estimates | None,
) -> list[dict[str, Any]]:
    """先确定真实周期，再将同一窗口的每个请求最多归入其中一轮。"""
    seconds = minutes * 60
    resets: Counter[int] = Counter()
    samples = {}
    for entry in entries:
        if not entry.quota:
            continue
        for window in entry.quota.windows:
            if window.minutes == minutes and window.reset_at:
                resets[window.reset_at] += 1
                samples[entry.id] = window
                break

    # 使用账号池已读到的主额度补齐当前窗口，不额外发请求，不把后台刷新计入调用次数。
    live = _live_window(account, seconds, now)
    live_reset = live["resetAt"] if live else 0
    if live_reset:
        # 刷新读数只用于补齐边界，不能改变历史请求的重置时间频次。
        resets.setdefault(live_reset, 0)
    if not resets:
        return []

    groups: list[list[int]] = []
    for reset in sorted(resets):
        if not groups or reset - groups[-1][0] > RESET_DRIFT_SECONDS:
            groups.append([])
        groups[-1].append(reset)

    cycles: list[_Cycle] = []
    by_reset: dict[int, _Cycle] = {}
    for group in groups:
        # 已有多条请求时采用日志中最常见的重置点，避免刷新偏差导致边界请求忽进忽出。
        # 只有首条倒计时的周期优先用账号快照校正，历史频次相同取较晚的时间。
        if live_reset in group and sum(resets[t] for t in group) <= 1:
            end = live_reset
        else:
            end = max(group, key=lambda t: (resets[t], t))
        cycle = _Cycle(end - seconds, end)
        if cycles:
            # 提前开启新一轮时，旧周期随之截止。
            cycles[-1].end = min(cycles[-1].end, cycle.start)
        cycles.append(cycle)
        for reset in group:
            by_reset[reset] = cycle

    starts = [cycle.start for cycle in cycles]
    for entry in entries:
        sample = samples.get(entry.id)
        if sample and entry.quota:
            # 跨重置点才完成的长请求，以及首个响应头有漂移的请求，都跟随自己的快照。
            cycle = by_reset[sample.reset_at]
            cycle.observe(entry.quota.observed_at, sample.remaining_percent)
            cycle.record(entry, sample)
            continue
        # 无该窗口快照时只接受落在已知半开区间内的记录，空档和更早的历史不补算。
        at = entry.quota.observed_at if entry.quota else completed_at(entry)
        if at is None:
            continue
        index = bisect_right(starts, at) - 1
        if index >= 0 and at < cycles[index].end:
            cycles[index].record(entry, None)

    if live_reset and live:
        at = _observed_at(account, seconds)
        current = by_reset[live_reset]
        remaining = live.get("remainingPercent")
        if (current.start <= at < current.end and at <= now
                and isinstance(remaining, (int, float)) and 0 <= remaining <= 100):
            current.observe(at, remaining)
    history: dict[ModelKey, Samples] = defaultdict(Samples)
    for cycle in cycles:
        cycle.calibrate(minutes, drops, history, estimates)
    return [cycle.summary(minutes) for cycle in cycles]


def request_statistics(store: RequestLogStore, accounts: list[dict[str, Any]] | None) -> dict[str, Any]:
    """一次返回各账号的轻量周期摘要，账号重命名、同名或切换授权不影响归属。"""
    records = store.account_entries()
    # 空账号池不能从旧日志恢复账号。仅未启用账号池的单客户端允许独立统计。
    if accounts is not None:
        keys = {account["key"] for account in accounts}
        records = [row for row in records if row.account_key in keys]
    return _summarize(records, accounts or [])


def request_estimates(entries: list[RequestLogEntry], count: int, accounts: list[dict[str, Any]]) -> Estimates:
    """校准使用同一份完整历史，返回范围覆盖加载中的旧行，方便增量刷新后同步重算值。"""
    keys = {e.account_key for e in entries[:count] if e.account_key}
    estimates: Estimates = {}
    if keys:
        _summarize([e for e in entries if e.account_key in keys], accounts, estimates)
    return {e.id: estimates[e.id] for e in entries[:count] if e.id in estimates}


def _summarize(
    records: list[RequestLogEntry], accounts: list[dict[str, Any]], estimates: Estimates | None = None,
) -> dict[str, Any]:
    """统计页和日志页共用周期归属及校准过程，统计页不构造逐条估值表。"""
    grouped: dict[str, list[RequestLogEntry]] = defaultdict(list)
    for entry in records:
        if entry.account_key:
            grouped[entry.account_key].append(entry)
    now = time.time()
    active = {account["key"]: account for account in accounts}
    result = []
    for key in dict.fromkeys([*active, *grouped]):
        account = active.get(key, {})
        entries = grouped[key]
        drops = paired_drops(entries)
        alias = account.get("alias") or next((e.account_alias for e in entries if e.account_alias), None)
        result.append({
            "key": key, "alias": alias, "plan": (account.get("usage") or {}).get("planType"),
            "cycles": [row for minutes in (300, 10080)
                       for row in _cycles(entries, account, minutes, now, drops, estimates)],
        })
    return {"as_of": now, "accounts": result}
