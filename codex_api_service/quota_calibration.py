"""离线校准同一账号的请求额度。每次读取只依赖已有日志，不修改上游读数。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import sqrt, sumprod

from .request_log import RequestLogEntry
from .request_quota import MIN_SAMPLES, RequestQuota
from .usage_log import extract_usage

# 允许首次倒计时的秒级漂移。过长的空档更容易混入其他客户端的用量。
RESET_DRIFT_SECONDS = 60
MAX_GAP_SECONDS = 3600
# 仅当短空档的样本足够且长空档整体降幅异常时才降低后者的权重。
SHORT_IDLE_SECONDS = 300
MIN_ACTIVE_PAIRS = 10
MIN_ACTIVE_DROP = 3
# 日志只记录毫秒级的结束时刻和持续时间。
CLOCK_SLACK = 0.003
type TokenParts = tuple[int, int, int]
type ModelKey = tuple[str, str | None]


def completed_at(entry: RequestLogEntry) -> float | None:
    """旧记录没有响应头时，使用与日志一致的 UTC 完成时间。"""
    try:
        stamp = datetime.fromisoformat(entry.timestamp)
        return (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def model_key(entry: RequestLogEntry) -> ModelKey | None:
    """旧版只有快速模式标志，和当前的优先档位保持一致。"""
    if not entry.model or not 200 <= entry.status_code < 400:
        return None
    return entry.model, entry.service_tier or ("priority" if entry.fast_mode else None)


def token_parts(entry: RequestLogEntry) -> TokenParts | None:
    """缓存已包含在输入里，推理已包含在输出里。缺少可信用量时不外推。"""
    usage = extract_usage(entry.usage)
    if not usage or not 0 < usage["total"] <= 2**63 - 1:
        return None
    parts = usage["input"] - usage["cached"], usage["cached"], usage["output"]
    return parts if min(parts) >= 0 and sum(parts) == usage["total"] else None


def _drops(first: RequestQuota, second: RequestQuota) -> dict[int, float]:
    """双窗口必须同时连续，避免用跨 5h 重置的区间拟合周额度。"""
    if first.observed_at != second.previous_at or not 0 < second.observed_at - first.observed_at <= MAX_GAP_SECONDS:
        return {}
    before = {w.minutes: w for w in first.windows}
    if len(before) != len(second.windows):
        return {}
    result = {}
    for window in second.windows:
        old = before.get(window.minutes)
        if not old or not old.reset_at or not window.reset_at:
            return {}
        if abs(old.reset_at - window.reset_at) > RESET_DRIFT_SECONDS or old.remaining_percent < window.remaining_percent:
            return {}
        # 只选有下降的区间会高估单位成本，保留读数被取整后相同的区间。
        result[window.minutes] = old.remaining_percent - window.remaining_percent
    return result


@dataclass(frozen=True)
class Pair:
    """同一对请求共享空闲秒数，两个窗口的降幅分别定标。"""

    drops: dict[int, float]
    idle: float


def paired_drops(entries: list[RequestLogEntry]) -> dict[str, Pair]:
    """在单账号完整的时间线上配对。先排除重叠和断链，再按模型、周期分组。"""
    # 从最早带快照的请求开始检查重叠，早于首个响应头结束的并发请求也需要排除。
    first = min((e.quota.observed_at - e.duration_ms / 1000 for e in entries
                 if e.quota and 0 <= e.duration_ms <= 2**63 - 1), default=None)
    if first is None:
        return {}
    calls = []
    for entry in entries:
        end = completed_at(entry)
        if end is not None and end >= first - CLOCK_SLACK and 0 <= entry.duration_ms <= 2**63 - 1:
            calls.append((end - entry.duration_ms / 1000, end, entry))
    calls.sort(key=lambda call: call[0])
    result = {}
    busy_until = 0.0
    for index, (start, end, entry) in enumerate(calls[:-1]):
        next_start, next_end, following = calls[index + 1]
        # 更早启动的长请求也可能覆盖整个区间。无快照、失败或其他模型的请求同样会切断配对。
        overlaps = busy_until > start + CLOCK_SLACK or end > next_start + CLOCK_SLACK
        busy_until = max(busy_until, end)
        a, b = entry.quota, following.quota
        if overlaps or not a or not b or entry.account_key != following.account_key:
            continue
        if not (start - CLOCK_SLACK <= a.observed_at <= end + CLOCK_SLACK
                and next_start - CLOCK_SLACK <= b.observed_at <= next_end + CLOCK_SLACK):
            continue
        if index + 2 < len(calls) and calls[index + 2][0] < b.observed_at - CLOCK_SLACK:
            continue
        key = model_key(entry)
        if not key or key != model_key(following) or not token_parts(following):
            continue
        # 响应头先于生成结束，降幅属于前一次请求。其用量在加入样本前检查。
        if drops := _drops(a, b):
            result[entry.id] = Pair(drops, max(0.0, next_start - end))
    return result


def _solve(matrix: list[list[float]], target: list[float], indices: list[int]) -> list[float] | None:
    """对至多三列的归一化方程做带主元的消元，相关性过高时不拆分估价。"""
    rows = [[matrix[i][j] for j in indices] + [target[i]] for i in indices]
    for col in range(len(rows)):
        pivot = max(range(col, len(rows)), key=lambda i: abs(rows[i][col]))
        rows[col], rows[pivot] = rows[pivot], rows[col]
        if abs(rows[col][col]) < 1e-9:
            return None
        base = [v / rows[col][col] for v in rows[col]]
        for i, row in enumerate(rows):
            if i != col:
                rows[i] = [x - row[col] * y for x, y in zip(row, base)]
        rows[col] = base
    weights = [0.0] * 3
    for i, row in zip(indices, rows):
        weights[i] = row[-1]
    return weights


def _nonnegative(gram: list[list[float]], rhs: list[float]) -> list[float] | None:
    """枚举三个系数的七种非空组合，取残差最小的非负解，无需额外数值库。"""
    norms = [sqrt(gram[i][i]) for i in range(3)]
    if not all(norms):
        return None
    matrix = [[v / norms[i] / norms[j] for j, v in enumerate(row)] for i, row in enumerate(gram)]
    target = [v / n for v, n in zip(rhs, norms)]
    best, score = None, 0.0
    for mask in range(7, 0, -1):
        weights = _solve(matrix, target, [i for i in range(3) if mask & (1 << i)])
        if weights is None:
            return None
        # 在每个子空间的最小二乘解处，残差平方和等于常量 yᵀy 减去 wᵀXᵀy。
        if min(weights) >= 0 and sumprod(weights, target) > score:
            best = [v / n for v, n in zip(weights, norms)]
            score = sumprod(weights, target)
            if mask == 7:
                break
    return best


@dataclass
class Samples:
    """只累积拟合所需的和与内积，借用历史系数时不用重新遍历所有旧样本。"""

    count: int = 0
    drop: float = 0
    totals: list[float] = field(default_factory=lambda: [0.0] * 3)
    gram: list[list[float]] = field(default_factory=lambda: [[0.0] * 3 for _ in range(3)])
    target: list[float] = field(default_factory=lambda: [0.0] * 3)
    short: list[float] = field(default_factory=lambda: [0.0] * 3)
    has_short: bool = True

    def add(self, parts: TokenParts, drops: dict[int, float], minutes: int, weight: float = 1.0) -> None:
        """累计目标窗口和短窗口的观测值，二者只共享输入输出的相对比例。"""
        self.count += 1
        self.drop += weight * drops[minutes]
        self.has_short &= 300 in drops
        for i, x in enumerate(parts):
            self.totals[i] += weight * x
            self.target[i] += weight * x * drops[minutes]
            self.short[i] += weight * x * drops.get(300, 0)
            for j, y in enumerate(parts):
                self.gram[i][j] += weight * x * y

    def rates(self) -> list[float] | None:
        """分别定标，使样本预测合计等于该窗口的观测降幅。分量不可辨时按总量估算。"""
        if self.count < MIN_SAMPLES or self.drop < 1:
            return None
        target = self.short if self.has_short and any(self.short) else self.target
        weights = _nonnegative(self.gram, target) or [1.0] * 3
        scale = self.drop / sumprod(weights, self.totals)
        return [w * scale for w in weights]


def fit_cycle(pairs: list[tuple[TokenParts, Pair]], minutes: int, history: Samples) -> Samples:
    """用本轮短空档预测长空档的总降幅，避免单个整数跳变触发降权。"""
    active = Samples()
    idle = Samples()
    for parts, pair in pairs:
        group = active if pair.idle <= SHORT_IDLE_SECONDS else idle
        group.add(parts, pair.drops, minutes)

    rates = active.rates() if active.count >= MIN_ACTIVE_PAIRS and active.drop >= MIN_ACTIVE_DROP else None
    expected = sumprod(idle.totals, rates) if rates else None
    downweight = expected is not None and idle.drop > max(2 * expected, expected + 2)
    local = Samples()
    for parts, pair in pairs:
        weight = sqrt(SHORT_IDLE_SECONDS / pair.idle) if downweight and pair.idle > SHORT_IDLE_SECONDS else 1.0
        # 降权同时作用于拟合与定标，历史系数也不能重新放大已识别的异常区间。
        local.add(parts, pair.drops, minutes, weight)
        history.add(parts, pair.drops, minutes, weight)
    return local
