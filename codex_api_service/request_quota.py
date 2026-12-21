"""提取请求额度快照，用同一账号已完成的串行请求校准用量估算。"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

# 短时间的连续样本可降低其他客户端用量和整数取整对估算的影响。
MAX_SAMPLE_GAP = 300
MIN_SAMPLES = 3


class QuotaWindow(BaseModel):
    """一个窗口的剩余百分比、观测变化和估算消耗，后两者单位为百分点。"""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    kind: Literal["primary", "secondary"]
    minutes: Literal[300, 10080]
    remaining_percent: float = Field(ge=0, le=100)
    reset_at: int | None = Field(default=None, gt=0, le=253402300799)
    change_pp: float | None = Field(default=None, ge=0, le=100)
    estimate_pp: float | None = Field(default=None, gt=0, le=100)
    samples: int = Field(default=0, ge=0)


class RequestQuota(BaseModel):
    """只保留可公开的数值和固定枚举，持久化时不包含原始响应头。"""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    observed_at: float = Field(gt=0, le=253402300799)
    previous_at: float | None = Field(default=None, gt=0, le=253402300799)
    windows: tuple[QuotaWindow, ...] = Field(min_length=1, max_length=2)

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> RequestQuota | None:
        """按实际时长识别窗口，忽略 Pro 的零时长占位和损坏的读数。"""
        now = time.time()
        windows = {}
        for kind in ("primary", "secondary"):
            prefix = f"x-codex-{kind}-"
            try:
                minutes = int(headers.get(prefix + "window-minutes", "0"))
                if minutes not in (300, 10080):
                    continue
                used = float(headers.get(prefix + "used-percent", ""))
                if not 0 <= used <= 100:
                    continue
            except ValueError:
                continue
            reset_at = None
            for name, base in (("reset-at", 0), ("reset-after-seconds", int(now))):
                try:
                    value = int(headers.get(prefix + name, "0"))
                except ValueError:
                    continue
                if value > 0 and base + value <= 253402300799:
                    reset_at = base + value
                    break
            windows[minutes] = QuotaWindow(
                kind=kind, minutes=minutes, remaining_percent=100 - used, reset_at=reset_at,
            )
        return cls(observed_at=now, windows=tuple(windows.values())) if windows else None

    @classmethod
    def from_log(cls, value: object) -> RequestQuota | None:
        """旧日志或损坏的额度字段不影响其余请求元数据。"""
        if not isinstance(value, dict):
            return None
        try:
            return cls.model_validate(value)
        except ValidationError:
            return None


@dataclass
class _Samples:
    """一个重置周期内同窗口的校准样本，包括未观察到百分比变化的请求。"""

    count: int = 0
    tokens: int = 0
    change: float = 0


class QuotaHistory:
    """每个账号独立的常量空间历史，仅在当前授权生命周期内比较。"""

    def __init__(self) -> None:
        self.last: RequestQuota | None = None
        self._samples: dict[int, _Samples] = {}
        self._completed: tuple[str, str | None, int] | None = None
        self._pending: tuple[str, str | None, int] | None = None
        self._serial = False

    def start(self, *, concurrent: bool) -> None:
        """并发、重试、断流或上次未拿到完整用量时切断连续样本。"""
        self._serial = not concurrent
        self._pending = self._completed if self._serial else None
        self._completed = None
        if self._pending is None:
            self._samples.clear()

    def observe(self, snapshot: RequestQuota) -> RequestQuota:
        """按收到响应头的顺序比较，当前请求的 Tokens 尚未产生。"""
        last = self.last
        previous = {w.minutes: w for w in last.windows} if last else {}
        windows = []
        for window in snapshot.windows:
            old = previous.get(window.minutes)
            if (
                old and old.reset_at and old.reset_at == window.reset_at
                and old.remaining_percent >= window.remaining_percent
            ):
                change = old.remaining_percent - window.remaining_percent
                window = window.model_copy(update={"change_pp": change})
            windows.append(window)
        self.last = snapshot.model_copy(update={
            "windows": tuple(windows), "previous_at": last.observed_at if last else None,
        })
        return self.last

    def finish(self, snapshot: RequestQuota, model: str, tier: str | None, tokens: int) -> RequestQuota:
        """将区间变化与上一条已完成请求配对，按本次 Tokens 粗估消耗。"""
        if not self._serial or self.last is not snapshot or not 0 < tokens <= 2**63 - 1:
            return snapshot
        previous = self._pending
        self._pending = None
        self._completed = (model, tier, tokens)
        gap = snapshot.observed_at - (snapshot.previous_at or 0)
        if not previous or previous[:2] != (model, tier) or not 0 < gap <= MAX_SAMPLE_GAP:
            self._samples.clear()
            return snapshot

        windows = []
        for window in snapshot.windows:
            if window.change_pp is None:
                self._samples.pop(window.minutes, None)
            else:
                samples = self._samples.setdefault(window.minutes, _Samples())
                samples.tokens += previous[2]
                samples.count += 1
                samples.change += window.change_pp
                if samples.count >= MIN_SAMPLES and samples.change >= 1:
                    estimate = samples.change * tokens / samples.tokens
                    if 0 < estimate <= 100:
                        window = window.model_copy(update={"estimate_pp": estimate, "samples": samples.count})
            windows.append(window)
        return snapshot.model_copy(update={"windows": tuple(windows)})
