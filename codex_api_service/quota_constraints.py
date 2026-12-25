"""用同一额度周期内的累计快照约束请求估值，避免逐次分配整数降幅。"""

from __future__ import annotations

from dataclasses import dataclass
from math import fsum

# 上游余量往往只显示整数，连续多次相同的读数仍可能对应非零消耗。
ROUNDING_MARGIN_PP = 1.0


@dataclass
class Charge:
    """仅用于重算的成功请求，原日志和用于校准的样本不受调整影响。"""

    entry_id: str
    completed: float
    raw: float
    samples: int
    historical: bool
    original: bool
    scale: float = 1.0

    @property
    def amount(self) -> float:
        return self.raw * self.scale


@dataclass
class _Segment:
    """同一段按统一比例下调，保留各请求按 Tokens 计算的相对消耗。"""

    end: int
    cost: float
    budget: float


def constrain(charges: list[Charge], snapshots: list[tuple[float, float]]) -> None:
    """按时间扫描快照，找出实际起限制作用的累计上界，整轮最多计 100 个百分点。"""
    if not charges:
        return
    charges.sort(key=lambda item: item.completed)
    segments: list[_Segment] = []
    start = 0
    previous = 0.0

    def add(end: int, bound: float) -> None:
        nonlocal start, previous
        cost = fsum(item.raw for item in charges[start:end])
        start = end
        if not cost:
            return
        segment = _Segment(end, cost, bound - previous)
        # 后段比例更小时，前段上界并未用尽。合并后重新分摊，避免把平台期请求压成零。
        while segments and segments[-1].budget * segment.cost >= segment.budget * segments[-1].cost:
            earlier = segments.pop()
            segment.cost += earlier.cost
            segment.budget += earlier.budget
        segments.append(segment)
        previous = bound

    end = 0
    highest = 0.0
    # 毫秒精度可能使两次采样同一时刻，先处理较紧的上限，保证两个读数都满足。
    for at, remaining in sorted(snapshots, key=lambda sample: (sample[0], -sample[1])):
        # 响应头采样先于生成完成，不能用本次读数限制本次请求或并发中的请求。
        while end < len(charges) and charges[end].completed < at:
            end += 1
        # 同轮余量回升可能来自迟到的读数，不据此倒扣已观测到的消耗。
        bound = min(100.0, 100.0 - remaining + ROUNDING_MARGIN_PP)
        if bound < highest:
            continue
        highest = bound
        if end > start:
            add(end, bound)
    if start < len(charges):
        add(len(charges), 100.0)

    start = 0
    for segment in segments:
        # 其他客户端也可能消耗额度，快照只提供上限，绝不放大任何一条估值。
        if segment.cost - segment.budget > 1e-10:
            scale = segment.budget / segment.cost
            for item in charges[start:segment.end]:
                item.scale = scale
        start = segment.end
