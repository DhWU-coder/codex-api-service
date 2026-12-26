"""持久化 Responses API 响应链与 OAuth 账号绑定。"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from itertools import batched
from pathlib import Path
from typing import Callable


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
                PRIMARY KEY (item_hash, account_key)
            ) WITHOUT ROWID
            """
        )
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS reasoning_expiry ON reasoning_bindings(expires_at)"
        )
        self._connection.commit()
        self._next_reasoning_cleanup = 0.0

    def bind(self, response_id: str | None, account_key: str, *, item_keys: set[str] | None = None) -> None:
        """同一事务写入已完成响应及其输出项，允许上游只提供推理项。"""
        now = self.clock()
        expires_at = now + self.ttl_seconds
        with self._connection:
            if response_id:
                self._connection.execute(
                    "INSERT OR REPLACE INTO response_bindings(response_hash, account_key, expires_at) VALUES (?, ?, ?)",
                    (self._hash(response_id), account_key, expires_at),
                )
            if item_keys:
                self._connection.executemany(
                    "INSERT OR REPLACE INTO reasoning_bindings(item_hash, account_key, expires_at) VALUES (?, ?, ?)",
                    ((key, account_key, expires_at) for key in item_keys),
                )
            # 过期索引立即失效，按小时回收不再被引用的推理项，避免每次写入都执行清理。
            if now >= self._next_reasoning_cleanup:
                self._connection.execute("DELETE FROM reasoning_bindings WHERE expires_at <= ?", (now,))
                self._next_reasoning_cleanup = now + 3600

    def lookup_reasoning(self, item_keys: set[str]) -> set[str]:
        """批量查找有效归属，长对话分批以避免超出 SQLite 参数数量限制。"""
        accounts: set[str] = set()
        now = self.clock()
        for batch in batched(item_keys, 500):
            placeholders = ",".join("?" for _ in batch)
            rows = self._connection.execute(
                f"SELECT DISTINCT account_key FROM reasoning_bindings WHERE item_hash IN ({placeholders}) AND expires_at > ?",
                (*batch, now),
            )
            accounts.update(row[0] for row in rows)
        return accounts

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
        return responses.rowcount + items.rowcount

    def close(self) -> None:
        """关闭本地 SQLite 连接。"""
        self._connection.close()

    @staticmethod
    def _hash(response_id: str) -> str:
        """生成不可逆的响应 ID 索引。"""
        return hashlib.sha256(response_id.encode("utf-8")).hexdigest()
