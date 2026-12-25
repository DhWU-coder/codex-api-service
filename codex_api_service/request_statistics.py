"""按账号及上游实际重置周期统计本服务请求，不推算缺少边界的历史周期。"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
import time
from typing import Any

from .request_log import RequestLogEntry, RequestLogStore
from .usage_log import extract_usage

# 首次响应头的倒计时可能早于正式重置点十几秒，按组内最早时间限制归并范围。
RESET_DRIFT_SECONDS = 60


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
    first: tuple[float, float] | None = None
    last: tuple[float, float] | None = None

    def observe(self, at: float, remaining: float) -> None:
        # 并发时完成顺序可能和响应头顺序不同，按采样时间确定首末读数。
        if self.first is None or at < self.first[0]:
            self.first = (at, remaining)
        if self.last is None or at > self.last[0]:
            self.last = (at, remaining)

    def record(self, entry: RequestLogEntry, estimate: float | None) -> None:
        self.requests += 1
        if 200 <= entry.status_code < 400:
            self.successes += 1
            if estimate is not None:
                self.estimate += estimate
                self.estimated += 1
        # 与请求日志使用相同的真实用量，缓存和推理明细不重复加到总量里。
        usage = extract_usage(entry.usage)
        if usage is not None:
            self.reported += 1
            self.usage.update(usage)

    def summary(self, minutes: int) -> dict[str, Any]:
        drop = None
        if self.first and self.last and self.first[0] < self.last[0] and self.first[1] >= self.last[1]:
            drop = round(self.first[1] - self.last[1], 8)
        return {
            "minutes": minutes, "start_at": self.start, "end_at": self.end,
            "requests": self.requests, "successes": self.successes,
            "usage": dict(self.usage) if self.reported else None, "reported": self.reported,
            "estimate_pp": self.estimate if self.estimated else None, "estimated": self.estimated,
            "observed_pp": drop,
        }


def _cycles(entries: list[RequestLogEntry], account: dict[str, Any], minutes: int, now: float) -> list[dict[str, Any]]:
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
        try:
            if entry.quota:
                at = entry.quota.observed_at
            else:
                stamp = datetime.fromisoformat(entry.timestamp)
                at = (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).timestamp()
        except (ValueError, OverflowError, OSError):
            continue
        index = bisect_right(starts, at) - 1
        if index >= 0 and at < cycles[index].end:
            cycles[index].record(entry, None)

    if live_reset and live:
        at = account.get("lastSuccessfulRefreshAt", 0)
        current = by_reset[live_reset]
        if current.start <= at < current.end and live.get("remainingPercent") is not None:
            current.observe(at, live["remainingPercent"])
    return [cycle.summary(minutes) for cycle in cycles]


def request_statistics(store: RequestLogStore, accounts: list[dict[str, Any]]) -> dict[str, Any]:
    """一次返回各账号的轻量周期摘要，账号重命名、同名或切换授权不影响归属。"""
    grouped: dict[str, list[RequestLogEntry]] = defaultdict(list)
    for entry in store.account_entries():
        if entry.account_key:
            grouped[entry.account_key].append(entry)
    now = time.time()
    active = {account["key"]: account for account in accounts}
    result = []
    for key in dict.fromkeys([*active, *grouped]):
        account = active.get(key, {})
        entries = grouped[key]
        alias = account.get("alias") or next((e.account_alias for e in entries if e.account_alias), None)
        result.append({
            "key": key, "alias": alias, "plan": (account.get("usage") or {}).get("planType"),
            "cycles": [row for minutes in (300, 10080) for row in _cycles(entries, account, minutes, now)],
        })
    return {"as_of": now, "accounts": result}
