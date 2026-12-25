"""按账号及上游实际重置周期统计本服务请求，不推算缺少边界的历史周期。"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import sumprod
import time
from typing import Any

from .quota_calibration import (
    RESET_DRIFT_SECONDS, ModelKey, Samples, TokenParts, completed_at, model_key, paired_drops, token_parts,
)
from .request_log import RequestLogEntry, RequestLogStore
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
    estimated: int = 0
    historical: int = 0
    records: dict[ModelKey, list[tuple[str, TokenParts, float | None]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    first: tuple[float, float] | None = None
    last: tuple[float, float] | None = None

    def observe(self, at: float, remaining: float) -> None:
        # 并发时完成顺序可能和响应头顺序不同，按采样时间确定首末读数。
        if self.first is None or at < self.first[0]:
            self.first = (at, remaining)
        if self.last is None or at > self.last[0]:
            self.last = (at, remaining)

    def record(self, entry: RequestLogEntry, original: float | None) -> None:
        self.requests += 1
        if 200 <= entry.status_code < 400:
            self.successes += 1
            key, parts = model_key(entry), token_parts(entry)
            if key and parts:
                self.records[key].append((entry.id, parts, original))
        # 与请求日志使用相同的真实用量，缓存和推理明细不重复加到总量里。
        usage = extract_usage(entry.usage)
        if usage is not None:
            self.reported += 1
            self.usage.update(usage)

    def calibrate(
        self, minutes: int, drops: dict[str, dict[int, float]], history: dict[ModelKey, Samples],
        estimates: Estimates | None,
    ) -> None:
        """先用本轮全部有效配对校准，再回算本轮请求。历史样本只供后续周期借用。"""
        for key, records in self.records.items():
            local = Samples()
            for entry_id, parts, _ in records:
                if (sample := drops.get(entry_id)) and minutes in sample:
                    local.add(parts, sample, minutes)

            # 先确定本轮所用系数，再把样本放入历史，防止稀疏的新样本污染借用的系数。
            weights = local.rates()
            historical = weights is None
            count = local.count
            if historical:
                weights = history[key].rates()
                count = history[key].count
            for entry_id, parts, original in records:
                estimate = original
                if weights:
                    estimate = sumprod(parts, weights)
                    self.historical += int(historical)
                    if estimates is not None:
                        estimates.setdefault(entry_id, {})[minutes] = {
                            "estimate_pp": estimate, "samples": count, "historical": historical,
                        }
                if estimate is not None:
                    self.estimate += estimate
                    self.estimated += 1
                if (sample := drops.get(entry_id)) and minutes in sample:
                    history[key].add(parts, sample, minutes)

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
            "observed_pp": drop,
        }


def _cycles(
    entries: list[RequestLogEntry], account: dict[str, Any], minutes: int, now: float,
    drops: dict[str, dict[int, float]], estimates: Estimates | None,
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
    windows = (account.get("usage") or {}).get("rateLimit", {}).get("windows", [])
    live = next((w for w in windows if w.get("limitWindowSeconds") == seconds), None)
    live_reset = (live or {}).get("resetAt") or 0
    if account.get("usageStale") or not now < live_reset <= now + seconds + RESET_DRIFT_SECONDS:
        live_reset = 0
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
            cycle.record(entry, sample.estimate_pp)
            continue
        # 无该窗口快照时只接受落在已知半开区间内的记录，空档和更早的历史不补算。
        at = entry.quota.observed_at if entry.quota else completed_at(entry)
        if at is None:
            continue
        index = bisect_right(starts, at) - 1
        if index >= 0 and at < cycles[index].end:
            cycles[index].record(entry, None)

    if live_reset and live:
        at = account.get("lastSuccessfulRefreshAt", 0)
        current = by_reset[live_reset]
        if current.start <= at < current.end and live.get("remainingPercent") is not None:
            current.observe(at, live["remainingPercent"])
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
