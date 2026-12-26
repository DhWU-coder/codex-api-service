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

from .oauth_scheduler import BoundAccountUnavailable


@dataclass(frozen=True)
class ResponseBinding:
    """原始归属用于判断哪些推理项可以回传，接续路由用于选择本轮账号。"""

    account_key: str
    owners: dict[str, str]
    response_refs: set[str]
    route_id: str | None = None

    def needs_replay(self, item_keys: set[str]) -> bool:
        """回传旧响应 ID 或非当前账号的推理项时，仍需检查可见历史。"""
        return self.route_id is not None and (
            any(key != self.account_key for key in self.owners.values())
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
        # 仅发生过换号的会话需要额外路由，不能直接覆盖推理项的真实来源。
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
                # 仅用已登记过的历史引用和本次完成的输出建立关联，绝不从未知输入创建绑定。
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

    def _reasoning_rows(self, item_keys: set[str]) -> list[tuple[str, str, str]]:
        """逐项保留有效归属，长对话分批以避免超出 SQLite 参数数量限制。"""
        matches = []
        now = self.clock()
        for batch in batched(item_keys, 500):
            placeholders = ",".join("?" for _ in batch)
            matches.extend(self._connection.execute(
                "SELECT item_hash, account_key, COALESCE(response_hash, item_hash) FROM reasoning_bindings "
                f"WHERE item_hash IN ({placeholders}) AND expires_at > ?",
                (*batch, now),
            ))
        return matches

    def lookup_reasoning(self, item_keys: set[str]) -> set[str]:
        """返回原始账号集合，接续不会改变密文的原始归属。"""
        return {key for _, key, _ in self._reasoning_rows(item_keys)}

    def resolve(self, previous: object, item_keys: set[str]) -> ResponseBinding | None:
        """合并显式响应链与推理项，只允许已成功接续的同一条链跨越原始账号。"""
        rows = self._reasoning_rows(item_keys)
        owners = {item: key for item, key, _ in rows}
        destinations = {ref: key for _, key, ref in rows}
        conflict = "会话中混用了不同 OAuth 账号的历史记录，请只保留原账号的上下文或发起新会话"
        if len(owners) != len(rows) or any(destinations[ref] != key for _, key, ref in rows):
            raise BoundAccountUnavailable(conflict)
        if isinstance(previous, str) and previous:
            bound = self.lookup(previous)
            if bound is None:
                raise BoundAccountUnavailable("previous_response_id 的账号绑定不存在或已过期，请发起新会话")
            ref = self._hash(previous)
            if ref in destinations and destinations[ref] != bound:
                raise BoundAccountUnavailable(conflict)
            owners[ref] = bound
            destinations[ref] = bound
        if not destinations:
            if item_keys:
                raise BoundAccountUnavailable("推理项的账号绑定不存在或已过期，请使用原会话的 previous_response_id 或发起新会话")
            return None

        routes = set()
        now = self.clock()
        for batch in batched(destinations, 500):
            placeholders = ",".join("?" for _ in batch)
            for ref, route, target in self._connection.execute(
                f"SELECT ref_hash, route_id, account_key FROM continuation_routes "
                f"WHERE ref_hash IN ({placeholders}) AND expires_at > ?", (*batch, now),
            ):
                routes.add(route)
                destinations[ref] = target
        if len(routes) > 1 or len(set(destinations.values())) > 1:
            raise BoundAccountUnavailable(conflict)
        return ResponseBinding(next(iter(destinations.values())), owners, set(destinations), next(iter(routes), None))

    def lookup(self, response_id: str) -> str | None:
        """读取未过期绑定，过期数据会立即清理。"""
        key = self._hash(response_id)
        row = self._connection.execute(
            "SELECT account_key, expires_at FROM response_bindings WHERE response_hash = ?",
            (key,),
        ).fetchone()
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
        return responses.rowcount + items.rowcount + routes.rowcount

    def close(self) -> None:
        """关闭本地 SQLite 连接。"""
        self._connection.close()

    @staticmethod
    def _hash(response_id: str) -> str:
        """生成不可逆的响应 ID 索引。"""
        return hashlib.sha256(response_id.encode("utf-8")).hexdigest()
