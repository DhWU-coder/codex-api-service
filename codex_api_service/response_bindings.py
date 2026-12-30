"""持久化 Responses API 响应链与 OAuth 账号绑定。"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import Callable
from uuid import uuid4

from .binding_diagnostics import BindingDiagnostics, FailureReason
from .binding_failures import BindingFailureStore, Failure
from .oauth_scheduler import BoundAccountUnavailable


@dataclass(frozen=True)
class ResponseBinding:
    """原始归属用于判断哪些推理项可以回传，接续路由用于选择本轮账号。"""

    # 只有全部来源都缺失、尚未成功重建时才没有目标账号。
    account_key: str | None
    owners: dict[str, str]
    response_refs: set[str]
    route_id: str | None = None

    def needs_replay(self, item_keys: set[str]) -> bool:
        """回传旧响应 ID 或非当前账号的推理项时，仍需检查可见历史。"""
        return self.route_id is not None and (
            any(ref.startswith("missing:") for ref in self.response_refs)
            or any(key != self.account_key for key in self.owners.values())
            or not item_keys.issubset(self.owners)
        )


def reasoning_keys(items: object, *, include_references: bool = False) -> set[str]:
    """仅为结构化推理项生成索引，不解析密文或扫描消息正文。"""
    keys: set[str] = set()
    if not isinstance(items, list):
        return keys
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind != "reasoning" and not (include_references and kind == "item_reference"):
            continue
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id.startswith("rs_") and len(item_id) > 3:
            keys.add("id:" + hashlib.sha256(item_id.encode()).hexdigest())
        # 部分客户端回放时省略 ID。分别索引两个字段，也能发现它们指向不同账号的情况。
        encrypted = item.get("encrypted_content")
        if kind == "reasoning" and isinstance(encrypted, str) and encrypted.strip():
            keys.add("content:" + hashlib.sha256(encrypted.encode()).hexdigest())
    return keys


class ResponseBindingStore:
    """使用响应与推理项的哈希保存可跨重启恢复的账号绑定。"""

    def __init__(
        self,
        path: Path | str,
        *,
        ttl_seconds: int = 30 * 24 * 60 * 60,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS response_bindings (
                response_hash TEXT PRIMARY KEY,
                account_key TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        # 保留旧响应链表。相同推理项若出现在不同账号的输出中，保留全部归属供调度前检查。
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS reasoning_bindings (
                item_hash TEXT NOT NULL,
                account_key TEXT NOT NULL,
                expires_at REAL NOT NULL,
                response_hash TEXT,
                PRIMARY KEY (item_hash, account_key)
            ) WITHOUT ROWID
            """
        )
        # 老版本只记录推理项，保留已有绑定。新输出的响应 ID、推理 ID 和密文共用一个路由索引。
        columns = self._connection.execute("PRAGMA table_info(reasoning_bindings)")
        if not any(row[1] == "response_hash" for row in columns):
            self._connection.execute("ALTER TABLE reasoning_bindings ADD COLUMN response_hash TEXT")
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS reasoning_expiry ON reasoning_bindings(expires_at)"
        )
        # 换号或绑定缺失后重建的会话需要额外路由，不能直接覆盖推理项的真实来源。
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS continuation_routes (
                ref_hash TEXT PRIMARY KEY,
                route_id TEXT NOT NULL,
                account_key TEXT NOT NULL,
                expires_at REAL NOT NULL
            ) WITHOUT ROWID
            """
        )
        self._connection.execute("CREATE INDEX IF NOT EXISTS continuation_id ON continuation_routes(route_id)")
        self._connection.execute("CREATE INDEX IF NOT EXISTS continuation_expiry ON continuation_routes(expires_at)")
        self._connection.commit()
        self._next_reasoning_cleanup = 0.0
        self.failures = BindingFailureStore(self.path.with_name("binding_failures.sqlite3"), self.clock())

    def note_failed_write(
        self, response_id: str | None, item_keys: set[str], *, log_id: str, account_key: str, reason: FailureReason,
    ) -> bool:
        """主库写入失败时，只有本轮真实输出可用于关联，旧输入绝不算作失败标识。"""
        keys = item_keys | ({self._hash(response_id)} if response_id else set())
        return bool(keys) and self.failures.record(keys, Failure(log_id, account_key, self.clock(), reason))

    def bind(
        self, response_id: str | None, account_key: str, *, item_keys: set[str] | None = None,
        context: ResponseBinding | None = None,
    ) -> None:
        """同一事务写入已完成响应及其输出项，允许上游只提供推理项。"""
        now = self.clock()
        expires_at = now + self.ttl_seconds
        response_hash = self._hash(response_id) if response_id else uuid4().hex
        with self._connection:
            if response_id:
                self._connection.execute(
                    "INSERT OR REPLACE INTO response_bindings(response_hash, account_key, expires_at) VALUES (?, ?, ?)",
                    (response_hash, account_key, expires_at),
                )
            if item_keys:
                self._connection.executemany(
                    "INSERT OR REPLACE INTO reasoning_bindings(item_hash, account_key, expires_at, response_hash) "
                    "VALUES (?, ?, ?, ?)",
                    ((key, account_key, expires_at, response_hash) for key in item_keys),
                )
            if context and (context.route_id or context.account_key != account_key):
                # 未知输入只登记在独立的接续路由中，绝不从它推断密文归属。
                route = context.route_id or uuid4().hex
                refs = {response_hash} if response_id or item_keys else set()
                if context.account_key != account_key:
                    refs.update(context.response_refs)
                    if context.route_id:
                        self._connection.execute(
                            "UPDATE continuation_routes SET account_key = ? WHERE route_id = ?",
                            (account_key, route),
                        )
                self._connection.executemany(
                    "INSERT OR REPLACE INTO continuation_routes VALUES (?, ?, ?, ?)",
                    ((ref, route, account_key, expires_at) for ref in refs),
                )
            # 过期索引立即失效，按小时回收不再被引用的推理项，避免每次写入都执行清理。
            if now >= self._next_reasoning_cleanup:
                self._connection.execute("DELETE FROM reasoning_bindings WHERE expires_at <= ?", (now,))
                self._connection.execute("DELETE FROM continuation_routes WHERE expires_at <= ?", (now,))
                self._next_reasoning_cleanup = now + 3600
        # 提交成功后再清除同标识的失败证据，事务回滚时仍可排查。
        self.failures.discard((item_keys or set()) | ({response_hash} if response_id else set()))

    def _reasoning_rows(self, item_keys: set[str]) -> list[tuple[str, str, str, float]]:
        """保留尚未清理的过期证据，长对话分批以避免超出 SQLite 参数数量限制。"""
        matches = []
        for batch in batched(item_keys, 500):
            placeholders = ",".join("?" for _ in batch)
            matches.extend(self._connection.execute(
                "SELECT item_hash, account_key, COALESCE(response_hash, item_hash), expires_at "
                f"FROM reasoning_bindings WHERE item_hash IN ({placeholders})", batch,
            ))
        return matches

    def lookup_reasoning(self, item_keys: set[str]) -> set[str]:
        """返回原始账号集合，接续不会改变密文的原始归属。"""
        now = self.clock()
        return {key for _, key, _, expiry in self._reasoning_rows(item_keys) if expiry > now}

    def resolve(
        self, previous: object, item_keys: set[str], diagnostics: BindingDiagnostics | None = None,
        *, log_id: str | None = None,
    ) -> ResponseBinding | None:
        """区分无历史、缺失、过期与冲突。查询失败不能当成没有绑定。"""
        info = diagnostics if diagnostics is not None else BindingDiagnostics()
        info.input_keys = len(item_keys)
        previous_ref = self._hash(previous) if isinstance(previous, str) and previous else None
        info.previous = "unchecked" if previous_ref else "none"
        if not previous_ref and not item_keys:
            return None
        try:
            return self._resolve_refs(previous_ref, item_keys, info, log_id)
        except sqlite3.Error as error:
            info.lookup = "read_failed"
            raise RuntimeError("读取会话绑定失败，请稍后重试") from error

    def _resolve_refs(
        self, previous_ref: str | None, item_keys: set[str], info: BindingDiagnostics, log_id: str | None,
    ) -> ResponseBinding:
        """先查真实来源，再查接续账号。旧标识即使能定位重建目标也不能获得真实归属。"""
        now = self.clock()
        records = self._reasoning_rows(item_keys)
        rows = [(item, key, ref) for item, key, ref, expiry in records if expiry > now]
        owners = {item: key for item, key, _ in rows}
        info.matched = len(owners)
        expired = {item for item, _, _, expiry in records if expiry <= now} - owners.keys()
        info.expired = len(expired)
        # 主库的确切归属和过期记录优先，故障证据只解释查无记录的标识。
        row = self._response_row(previous_ref) if previous_ref else None
        unresolved = item_keys - owners.keys() - expired
        if previous_ref and not row:
            unresolved.add(previous_ref)
        failed = self.failures.match(unresolved, now, log_id)
        info.failed_keys = len(failed & item_keys)
        destinations = {ref: key for _, key, ref in rows}
        missing = {"missing:" + item for item in item_keys - owners.keys()}
        conflict = "会话中混用了不同 OAuth 账号的历史记录，请只保留原账号的上下文或发起新会话"
        if len(owners) != len(rows) or any(destinations[ref] != key for _, key, ref in rows):
            info.lookup = "conflict"
            raise BoundAccountUnavailable(conflict)

        missing_previous = None
        if previous_ref:
            if row and row[1] > now:
                info.previous = "hit"
                if previous_ref in destinations and destinations[previous_ref] != row[0]:
                    info.lookup = "conflict"
                    raise BoundAccountUnavailable(conflict)
                owners[previous_ref] = destinations[previous_ref] = row[0]
            else:
                info.previous = "expired" if row else "missing"
                if previous_ref in failed:
                    info.previous = "write_failed"
                missing_previous = "missing:" + previous_ref
                missing.add(missing_previous)

        routes = set()
        for batch in batched(destinations.keys() | missing, 500):
            placeholders = ",".join("?" for _ in batch)
            for ref, route, target in self._connection.execute(
                f"SELECT ref_hash, route_id, account_key FROM continuation_routes "
                f"WHERE ref_hash IN ({placeholders}) AND expires_at > ?", (*batch, now),
            ):
                routes.add(route)
                destinations[ref] = target
        if len(routes) > 1 or len(set(destinations.values())) > 1:
            info.lookup = "conflict"
            raise BoundAccountUnavailable(conflict)
        if not destinations:
            info.lookup = "missing"
            return ResponseBinding(None, {}, missing)
        if missing_previous and missing_previous not in destinations:
            # 不用另一段已知历史替代无法确认的显式响应链。
            info.lookup = "previous_unresolved"
            raise BoundAccountUnavailable("无法确认 previous_response_id 与推理项属于同一会话，请检查历史或发起新会话")
        info.lookup = "route" if routes else "bound"
        return ResponseBinding(next(iter(destinations.values())), owners, set(destinations), next(iter(routes), None))

    def _response_row(self, key: str) -> tuple[str, float] | None:
        """诊断查询保留过期时间，清理后只能报告无记录。"""
        return self._connection.execute(
            "SELECT account_key, expires_at FROM response_bindings WHERE response_hash = ?", (key,),
        ).fetchone()

    def lookup(self, response_id: str) -> str | None:
        """读取未过期绑定，过期数据会立即清理。"""
        key = self._hash(response_id)
        row = self._response_row(key)
        if row is None:
            return None
        if float(row[1]) <= self.clock():
            self._connection.execute("DELETE FROM response_bindings WHERE response_hash = ?", (key,))
            self._connection.commit()
            return None
        return str(row[0])

    def cleanup(self) -> int:
        """删除全部过期绑定并返回删除数量。"""
        now = self.clock()
        with self._connection:
            responses = self._connection.execute("DELETE FROM response_bindings WHERE expires_at <= ?", (now,))
            items = self._connection.execute("DELETE FROM reasoning_bindings WHERE expires_at <= ?", (now,))
            routes = self._connection.execute("DELETE FROM continuation_routes WHERE expires_at <= ?", (now,))
        self.failures.cleanup(now, force=True)
        return responses.rowcount + items.rowcount + routes.rowcount

    def close(self) -> None:
        """关闭本地 SQLite 连接。"""
        self.failures.flush(self.clock())
        self.failures.close()
        self._connection.close()

    @staticmethod
    def _hash(response_id: str) -> str:
        """生成不可逆的响应 ID 索引。"""
        return hashlib.sha256(response_id.encode("utf-8")).hexdigest()
