"""项目内多 OAuth 账号的安全存储与管理。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import math
import os
import shutil
import time
from collections.abc import Iterator
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from .auth import CodexCredentials, _credentials_from_auth_payload, _parse_auth_file
from .oauth_credentials import AccountAuthorizations, atomic_json_write


MIN_WEIGHT_MULTIPLIER = 0.000001
MAX_WEIGHT_MULTIPLIER = 1_000_000
# 限制注册表中审计记录的体积，账号删除时一并清理。
ACTIVATION_HISTORY_LIMIT = 500
REVISION_CONFLICT = "账号启停状态或调度策略已变更，请刷新并重新打开设置"


def _validated_weight_multiplier(value: Any) -> float:
    """仅接受安全范围内的有限正数，避免极端倍率破坏浮点调度。"""
    message = "权重倍率必须是 0.000001 至 1000000 之间的数字"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(message)
    try:
        multiplier = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(message) from error
    if not math.isfinite(multiplier) or not MIN_WEIGHT_MULTIPLIER <= multiplier <= MAX_WEIGHT_MULTIPLIER:
        raise ValueError(message)
    return multiplier


def _identity_alias(id_token: str | None) -> str | None:
    """从 ID Token 的公开身份声明提取展示名，不记录或验证敏感凭据。"""
    if not id_token:
        return None
    parts = id_token.split(".")
    if len(parts) < 2:
        return None
    try:
        encoded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, binascii.Error):
        return None
    if not isinstance(payload, dict):
        return None
    for field_name in ("email", "name"):
        value = payload.get(field_name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


@dataclass(frozen=True)
class OAuthAccountRecord:
    """描述一个不包含敏感凭据的 OAuth 账号。"""

    key: str
    alias: str
    enabled: bool = True
    source: str = "unknown"
    max_concurrency: int | None = None
    weight_multiplier: float = 1.0


class OAuthAccountStore:
    """把多个 OAuth 凭据按真实账号身份隔离保存。"""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.accounts_dir = self.root / "accounts"
        self.registry_path = self.root / "registry.json"
        self._registry_lock = asyncio.Lock()
        self._account_locks: dict[str, asyncio.Lock] = {}
        self._records: dict[str, OAuthAccountRecord] = {}
        # 只保留已删除账号的不可逆标识，防止全局 CLI 的定时同步将其加回。
        self._skip_auto_import: set[str] = set()
        self._authorizations: dict[str, AccountAuthorizations] = {}
        self.dispatch_revision = 0
        self._activation_events: list[dict[str, Any]] = []
        self.dispatch_mode = "multi"
        self.single_account_key: str | None = None
        self._prepare_directories()
        self._load_registry()

    def list(self) -> list[OAuthAccountRecord]:
        """返回按别名排序的账号注册快照。"""
        return sorted(self._records.values(), key=lambda item: (item.alias.lower(), item.key))

    def get(self, key: str) -> OAuthAccountRecord | None:
        """读取单个账号注册信息。"""
        return self._records.get(key)

    def activation_history(self, key: str) -> list[dict[str, Any]]:
        """只向管理界面返回目标账号的启停记录，最近的在前。"""
        return [event.copy() for event in reversed(self._activation_events) if event["accountKey"] == key]

    def _check_revision(self, expected: object, *, reactivating: bool) -> None:
        """持有注册表锁时比较版本，避免校验与写入之间发生其他修改。"""
        # 内部调用使用省略值，旧版 HTTP 客户端无版本时不能重新启用停用账号。
        if expected is ... or (expected is None and not reactivating):
            return
        if type(expected) is not int or expected != self.dispatch_revision:
            raise ValueError(REVISION_CONFLICT)

    @contextmanager
    def _registry_change(self, source: str, client_ip: str | None = None) -> Iterator[None]:
        """在锁内原子提交设置、版本与启停日志，写入失败恢复内存快照。"""
        records = self._records.copy()
        skipped = self._skip_auto_import.copy()
        mode, single = self.dispatch_mode, self.single_account_key
        revision, events = self.dispatch_revision, self._activation_events
        try:
            yield
            # 新增与删除会改变调度草稿可选项，同号同步、改名和调权不会。
            changed = [
                key for key, old in records.items()
                if key in self._records and old.enabled != self._records[key].enabled
            ]
            policy_changed = (mode, single) != (self.dispatch_mode, self.single_account_key)
            if changed or records.keys() != self._records.keys() or policy_changed:
                self.dispatch_revision += 1
                timestamp = time.time()
                history = [event for event in events if event["accountKey"] in self._records]
                history.extend({
                    "accountKey": key,
                    "timestamp": timestamp,
                    "before": records[key].enabled,
                    "after": self._records[key].enabled,
                    "source": source,
                    "clientIp": client_ip,
                } for key in changed)
                self._activation_events = history[-ACTIVATION_HISTORY_LIMIT:]
            self._save_registry()
        except Exception:
            self._records, self._skip_auto_import = records, skipped
            self.dispatch_mode, self.single_account_key = mode, single
            self.dispatch_revision, self._activation_events = revision, events
            raise

    def auth_path(self, key: str) -> Path:
        """返回指定账号的认证文件路径。"""
        return self.accounts_dir / key / "auth.json"

    def authorizations(self, key: str) -> AccountAuthorizations:
        """按账号复用授权管理器，旧来源仅用于首次迁移。"""
        if key not in self._authorizations:
            record = self.get(key)
            self._authorizations[key] = AccountAuthorizations(
                self.auth_path(key).parent, legacy_source=record.source if record else "unknown",
            )
        return self._authorizations[key]

    def rejected_credentials_fingerprint(self, key: str) -> str | None:
        """读取认证失败指纹，服务重启后仍能拒绝同一份失效凭据。"""
        path = self.accounts_dir / key / "auth-rejection.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        fingerprint = value.get("fingerprint") if isinstance(value, dict) else None
        return fingerprint if isinstance(fingerprint, str) and fingerprint else None

    def reject_credentials(self, key: str, fingerprint: str) -> None:
        """只保存不可逆指纹，不修改原始凭据和用户选择的账号启用状态。"""
        self.authorizations(key).reject(fingerprint)
        if self.rejected_credentials_fingerprint(key) == fingerprint:
            return
        self._atomic_json_write(
            self.accounts_dir / key / "auth-rejection.json",
            {"fingerprint": fingerprint},
            mode=0o600,
        )

    async def import_credentials(self, credentials: CodexCredentials, *, source: str) -> OAuthAccountRecord:
        """根据凭据中的真实账号标识更新或新增账号。"""
        payload = {
            "OPENAI_API_KEY": None,
            "auth_mode": "chatgpt",
            "tokens": {
                **({"id_token": credentials.id_token} if credentials.id_token else {}),
                "access_token": credentials.access,
                "refresh_token": credentials.refresh,
                "account_id": credentials.account_id,
            },
            "expires": credentials.expires,
        }
        record = await self._import(credentials, payload=payload, source=source, updated_at=time.time())
        assert record is not None  # 手动添加不受自动同步限制。
        return record

    async def import_auth_file(
        self, path: Path | str, *, source: str, automatic: bool = False,
    ) -> OAuthAccountRecord | None:
        """按真实账号归档 Codex 原生 auth.json，并保留顶层元数据。"""
        source_path = Path(path)
        try:
            payload = json.loads(source_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError("OAuth auth file is invalid") from error
        if not isinstance(payload, dict):
            raise ValueError("OAuth auth file is invalid")
        credentials = _credentials_from_auth_payload(payload)
        if credentials is None:
            raise ValueError("OAuth auth file is invalid")
        return await self._import(
            credentials, payload=payload, source=source, updated_at=source_path.stat().st_mtime, automatic=automatic,
        )

    async def _import(
        self,
        credentials: CodexCredentials,
        *,
        payload: dict[str, Any],
        source: str,
        updated_at: float,
        automatic: bool = False,
    ) -> OAuthAccountRecord | None:
        """在识别账号后保存指定认证内容和注册信息。"""
        account_id = (credentials.account_id or "").strip()
        if not account_id:
            raise ValueError("OAuth credentials missing account id")
        key = hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:16]
        lock = self._account_locks.setdefault(key, asyncio.Lock())
        async with lock:
            # 在账号锁内判断，删除期间已排队的自动同步也不能恢复账号。
            if automatic and key in self._skip_auto_import:
                return None
            account_dir = self.accounts_dir / key
            account_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(account_dir, 0o700)
            authorizations = self.authorizations(key)
            authorizations.import_payload(payload, source=source, updated_at=updated_at)
            selected = authorizations.select()
            async with self._registry_lock:
                existing = self._records.get(key)
                generated_alias = f"账号 {key[-6:]}"
                identity_alias = _identity_alias(credentials.id_token)
                # 只补全系统生成的旧别名，用户手动名称永远优先保留。
                if existing and existing.alias != generated_alias:
                    alias = existing.alias
                else:
                    alias = identity_alias or generated_alias
                record = OAuthAccountRecord(
                    key=key,
                    alias=alias,
                    enabled=existing.enabled if existing else self.dispatch_mode == "multi",
                    source=selected.source if selected and selected.source != "legacy" else source,
                    max_concurrency=existing.max_concurrency if existing else None,
                    weight_multiplier=existing.weight_multiplier if existing else 1.0,
                )
                with self._registry_change("import"):
                    self._records[key] = record
                    self._skip_auto_import.discard(key)
            return record

    async def update(
        self,
        key: str,
        *,
        alias: str | None = None,
        enabled: bool | None = None,
        expected_revision: object = ...,
        client_ip: str | None = None,
        max_concurrency: int | None | object = ...,
        weight_multiplier: float | object = ...,
    ) -> OAuthAccountRecord:
        """更新账号的非敏感管理字段。"""
        async with self._registry_lock:
            current = self._records.get(key)
            if current is None:
                raise KeyError(key)
            next_limit = current.max_concurrency if max_concurrency is ... else max_concurrency
            if next_limit is not None and (not isinstance(next_limit, int) or isinstance(next_limit, bool) or next_limit <= 0):
                raise ValueError("max_concurrency must be empty or a positive integer")
            # 先验证所有输入，再改变启停状态，避免非法倍率造成部分设置已保存。
            next_multiplier = current.weight_multiplier if weight_multiplier is ... else _validated_weight_multiplier(weight_multiplier)
            if enabled is not None:
                if not isinstance(enabled, bool):
                    raise ValueError("启停状态必须为布尔值")
                self._check_revision(expected_revision, reactivating=enabled and not current.enabled)
            source = "single_switch" if self.dispatch_mode == "single" else "account_toggle"
            with self._registry_change(source, client_ip):
                if enabled is not None:
                    if self.dispatch_mode == "single" and enabled:
                        # 单账户模式启用另一账号等同于切换唯一调度账号。
                        self.single_account_key = key
                        self._records = {
                            record_key: replace(record, enabled=record_key == key)
                            for record_key, record in self._records.items()
                        }
                        current = self._records[key]
                    elif self.dispatch_mode == "single" and key == self.single_account_key and not enabled:
                        raise ValueError("single account mode must keep the selected account enabled")
                    elif self.dispatch_mode == "multi" and not enabled:
                        enabled_count = sum(1 for item in self._records.values() if item.enabled)
                        if current.enabled and enabled_count <= 1:
                            raise ValueError("multi account mode requires at least one enabled account")
                record = replace(
                    current,
                    alias=(alias.strip() if alias is not None else current.alias) or current.alias,
                    enabled=current.enabled if enabled is None else enabled,
                    max_concurrency=next_limit,
                    weight_multiplier=next_multiplier,
                )
                self._records[key] = record
            return record

    async def set_dispatch(
        self,
        *,
        mode: str,
        single_account_key: str | None = None,
        enabled_account_keys: set[str] | None = None,
        expected_revision: object = ...,
        client_ip: str | None = None,
    ) -> None:
        """原子保存调度模式，并同步所有账号启停状态。"""
        normalized_mode = mode.strip().lower()
        async with self._registry_lock:
            if normalized_mode == "single":
                if not single_account_key or single_account_key not in self._records:
                    raise ValueError("single account mode requires a valid account")
                selected_keys = {single_account_key}
            elif normalized_mode == "multi":
                selected_keys = set(enabled_account_keys or set())
                if not selected_keys:
                    raise ValueError("multi account mode requires at least one enabled account")
                if not selected_keys.issubset(self._records):
                    raise ValueError("multi account mode contains an unknown account")
            else:
                raise ValueError("dispatch mode must be single or multi")

            self._check_revision(
                expected_revision, reactivating=any(not self._records[key].enabled for key in selected_keys),
            )
            with self._registry_change(f"dispatch_{normalized_mode}", client_ip):
                self.dispatch_mode = normalized_mode
                self.single_account_key = single_account_key if normalized_mode == "single" else None
                self._records = {
                    key: replace(record, enabled=key in selected_keys)
                    for key, record in self._records.items()
                }

    async def delete(
        self, key: str, *, cleanup: AbstractAsyncContextManager | None = None,
    ) -> None:
        """删除账号注册信息及其项目内凭据。"""
        lock = self._account_locks.setdefault(key, asyncio.Lock())
        async with lock:
            async with self._registry_lock:
                if key not in self._records:
                    raise KeyError(key)
                if self.dispatch_mode == "single" and key == self.single_account_key:
                    raise ValueError("select another single account before deleting this account")
                # 通过保护检查后才清理日志，注册表未落盘时同步恢复账号与日志。
                async with cleanup if cleanup is not None else nullcontext():
                    with self._registry_change("delete"):
                        self._records.pop(key)
                        self._skip_auto_import.add(key)
                    self._authorizations.pop(key, None)
            shutil.rmtree(self.accounts_dir / key, ignore_errors=True)

    def _prepare_directories(self) -> None:
        """创建账号库目录并收紧权限。"""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.accounts_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        os.chmod(self.accounts_dir, 0o700)

    def _load_registry(self) -> None:
        """读取非敏感账号注册信息。"""
        try:
            raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return
        entries = raw.get("accounts") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            return
        revision = raw.get("dispatch_revision")
        if type(revision) is int and revision >= 0:
            self.dispatch_revision = revision
        skipped = raw.get("skip_auto_import", [])
        if isinstance(skipped, list):
            self._skip_auto_import = {key for key in skipped if isinstance(key, str)}
        mode = raw.get("dispatch_mode")
        if mode in {"single", "multi"}:
            self.dispatch_mode = mode
        single_key = raw.get("single_account_key")
        self.single_account_key = single_key if self.dispatch_mode == "single" and isinstance(single_key, str) else None
        registry_changed = False
        for item in entries:
            if not isinstance(item, dict) or not isinstance(item.get("key"), str):
                continue
            try:
                multiplier = _validated_weight_multiplier(item.get("weight_multiplier", 1.0))
            except ValueError:
                # 旧数据或手工写坏的倍率不能令账号消失，安全回退为默认自动权重。
                multiplier = 1.0
            try:
                record = OAuthAccountRecord(
                    key=item["key"],
                    alias=str(item.get("alias") or item["key"]),
                    # 兼容缺少启停字段的旧账号，避免字符串 "false" 被当成真值。
                    enabled=item.get("enabled", True) is True,
                    source=str(item.get("source") or "unknown"),
                    max_concurrency=item.get("max_concurrency"),
                    weight_multiplier=multiplier,
                )
            except (TypeError, ValueError):
                continue
            generated_alias = f"账号 {record.key[-6:]}"
            if record.alias == generated_alias:
                # 旧账号直接读取自己的本地凭据补全名称，不依赖它再次成为当前 CLI 登录。
                credentials = _parse_auth_file(self.auth_path(record.key))
                identity_alias = _identity_alias(credentials.id_token) if credentials else None
                if identity_alias:
                    record = replace(record, alias=identity_alias)
                    registry_changed = True
            self._records[record.key] = record
        # 仅恢复已知的审计字段，不向接口透传注册表的其他内容。
        events = raw.get("activation_events", [])
        if isinstance(events, list):
            fields = ("accountKey", "timestamp", "before", "after", "source", "clientIp")
            self._activation_events = [
                {field: event.get(field) for field in fields}
                for event in events[-ACTIVATION_HISTORY_LIMIT:]
                if isinstance(event, dict) and isinstance(event.get("accountKey"), str)
                and event["accountKey"] in self._records
                and isinstance(event.get("timestamp"), (int, float))
                and isinstance(event.get("before"), bool) and isinstance(event.get("after"), bool)
                and isinstance(event.get("source"), str)
                and (event.get("clientIp") is None or isinstance(event["clientIp"], str))
            ]
        if registry_changed:
            self._save_registry()

    def _save_registry(self) -> None:
        """原子保存账号注册表。"""
        self._atomic_json_write(
            self.registry_path,
            {
                "dispatch_revision": self.dispatch_revision,
                "activation_events": self._activation_events,
                "dispatch_mode": self.dispatch_mode,
                "single_account_key": self.single_account_key,
                "accounts": [asdict(item) for item in self.list()],
                "skip_auto_import": sorted(self._skip_auto_import),
            },
            mode=0o600,
        )

    @staticmethod
    def _atomic_json_write(path: Path, payload: dict[str, Any], *, mode: int) -> None:
        """在同目录写临时文件后原子替换目标文件。"""
        atomic_json_write(path, payload, mode=mode)
