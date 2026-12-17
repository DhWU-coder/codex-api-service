"""当前 OAuth 授权对应的上游模型目录和临时拒绝记录。"""

from __future__ import annotations

from dataclasses import dataclass, field
import time

import httpx

from .codex_client import _codex_headers
from .model_catalog import ModelCatalogEntry, parse_model_entries


REFRESH_SECONDS = 300
RETRY_SECONDS = 60
MAX_CACHE_AGE_SECONDS = 1800
REJECTION_SECONDS = 600


async def fetch_account_models(responses_url: str, access: str) -> tuple[ModelCatalogEntry, ...]:
    """沿用实际推理通道和授权，仅向同一服务读取模型元数据。"""
    endpoint = httpx.URL(responses_url)
    path = endpoint.path.rstrip("/")
    if not path.endswith("/responses"):
        raise ValueError("当前推理通道没有对应的模型目录地址")
    url = endpoint.copy_with(path=path.removesuffix("responses") + "models", query=None)
    headers = {**_codex_headers(access), "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get(url, headers=headers, params={"client_version": headers["version"]})
        response.raise_for_status()
        body = response.json()
    # 兼容同一通道下的 Codex 目录及 OpenAI 格式。非法回包不能清除有效缓存。
    raw = body.get("models", body.get("data")) if isinstance(body, dict) else None
    if not isinstance(raw, list) or any(
        not isinstance(item, dict) or not any(
            isinstance(item.get(key), str) and item[key].strip() for key in ("slug", "id", "model")
        ) for item in raw
    ):
        raise ValueError("模型目录格式无效")
    visible = [
        item for item in raw
        if item.get("visibility", "list") == "list" and item.get("visible") is not False
        and item.get("supported_in_api") is not False
    ]
    return parse_model_entries(visible, source="account")


@dataclass
class AccountModels:
    """按授权隔离缓存。目录刷新不会提前解除上游明确拒绝的模型。"""

    entries: tuple[ModelCatalogEntry, ...] = ()
    updated_at: float = 0
    next_refresh_at: float = 0
    failed: bool = False
    rejected_until: dict[str, float] = field(default_factory=dict)

    def update(self, entries: tuple[ModelCatalogEntry, ...]) -> None:
        """保留上游顺序，去重后仅缓存界面和调度使用的字段。"""
        self.entries = tuple({entry.id: entry for entry in entries}.values())
        self.updated_at = time.time()
        self.next_refresh_at = self.updated_at + REFRESH_SECONDS
        self.failed = False

    def mark_failed(self) -> None:
        """同一授权查询失败时保留最后一次成功结果，并单独退避。"""
        self.failed = True
        self.next_refresh_at = time.time() + RETRY_SECONDS

    def reject(self, model: str) -> None:
        """只暂停上游明确拒绝的模型，仍可分配此账号的其他模型。"""
        self.rejected_until[model] = time.time() + REJECTION_SECONDS

    def available(self, now: float) -> tuple[ModelCatalogEntry, ...] | None:
        """区分未知目录和已确认的空目录，过期记录只能用于展示。"""
        if not self.updated_at or now - self.updated_at >= MAX_CACHE_AGE_SECONDS:
            return None
        return tuple(entry for entry in self.entries if self.rejected_until.get(entry.id, 0) <= now)

    def supports(self, model: str, now: float) -> bool | None:
        """明确被拒优先，读取失败时不把未列出的新模型判为无权限。"""
        if self.rejected_until.get(model, 0) > now:
            return False
        entries = self.available(now)
        if entries is None:
            return None
        if any(entry.id == model for entry in entries):
            return True
        return None if self.failed else False

    def snapshot(self, *, refreshing: bool) -> dict:
        """对外只暴露模型名称、更新时间和临时排除信息。"""
        now = time.time()
        return {
            "status": "unknown" if self.failed or self.available(now) is None else "ready",
            "refreshing": refreshing,
            "updatedAt": self.updated_at,
            "error": "模型目录读取失败，稍后自动重试" if self.failed else None,
            "models": [entry.id for entry in self.entries],
            "rejected": [
                {"id": model, "retryAt": until}
                for model, until in self.rejected_until.items() if until > now
            ],
        }
