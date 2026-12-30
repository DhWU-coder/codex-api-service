"""独立保存绑定写入失败的诊断证据，失败标识绝不参与账号路由。"""

from __future__ import annotations

import logging
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass
from itertools import batched
from pathlib import Path

from .binding_diagnostics import FailureReason

logger = logging.getLogger(__name__)
FAILURE_TTL = 15 * 24 * 60 * 60
MEMORY_LIMIT = 2048

# 只映射 SQLite 主错误码，不保存可能含路径、SQL 或其他私有信息的异常消息。
_REASONS: dict[int, FailureReason] = {
    sqlite3.SQLITE_BUSY: "locked", sqlite3.SQLITE_LOCKED: "locked",
    sqlite3.SQLITE_READONLY: "readonly", sqlite3.SQLITE_FULL: "full",
    sqlite3.SQLITE_CANTOPEN: "open", sqlite3.SQLITE_IOERR: "io",
    sqlite3.SQLITE_CORRUPT: "corrupt", sqlite3.SQLITE_NOTADB: "corrupt",
    sqlite3.SQLITE_CONSTRAINT: "constraint",
}


def failure_reason(error: sqlite3.Error) -> FailureReason:
    """扩展错误码的低八位是 SQLite 主错误码。"""
    code = getattr(error, "sqlite_errorcode", 0)
    if not code and str(error).lower() in {"database is locked", "database table is locked"}:
        return "locked"
    return _REASONS.get(code & 255, "other")


@dataclass(frozen=True)
class Failure:
    """同一输出的响应和推理摘要共用这一组来源信息。"""

    log_id: str
    account_key: str
    failed_at: float
    reason: FailureReason


class BindingFailureStore:
    """以输出摘要去重，只有发生故障或关联命中才建立记录。"""

    def __init__(self, path: Path, now: float) -> None:
        self.path = path
        self._db: sqlite3.Connection | None = None
        # 诊断库也不可用时，分别限制输出和回查关联的内存占用。
        self._pending: OrderedDict[str, Failure] = OrderedDict()
        self._links: OrderedDict[tuple[str, str], Failure] = OrderedDict()
        # 主库已提交或账号已删除时，诊断库若被锁定，恢复后先补清理再读写。
        self._discard_keys: OrderedDict[str, None] = OrderedDict()
        self._removed_accounts: set[str] = set()
        self._next_cleanup = 0.0
        self._retry_at = 0.0
        self.cleanup(now)

    def _connect(self) -> sqlite3.Connection:
        """主库被锁时仍可使用独立库。诊断库异常后下一次操作可以重新打开。"""
        if self._db is None:
            db = sqlite3.connect(self.path, timeout=0.025, check_same_thread=False)
            try:
                db.executescript("""
                    PRAGMA foreign_keys = ON;
                    CREATE TABLE IF NOT EXISTS failures (
                        output_hash TEXT PRIMARY KEY, log_id TEXT NOT NULL, account_key TEXT NOT NULL,
                        failed_at REAL NOT NULL, reason TEXT NOT NULL
                    ) WITHOUT ROWID;
                    CREATE INDEX IF NOT EXISTS failures_time ON failures(failed_at);
                    CREATE INDEX IF NOT EXISTS failures_account ON failures(account_key);
                    CREATE TABLE IF NOT EXISTS matches (
                        log_id TEXT NOT NULL,
                        output_hash TEXT NOT NULL REFERENCES failures(output_hash) ON DELETE CASCADE,
                        PRIMARY KEY(log_id, output_hash)
                    ) WITHOUT ROWID;
                    CREATE INDEX IF NOT EXISTS matches_output ON matches(output_hash);
                """)
            except sqlite3.Error:
                db.close()
                raise
            self._db = db
        if self._discard_keys or self._removed_accounts:
            with self._db as db:
                db.executemany("DELETE FROM failures WHERE account_key = ?", ((a,) for a in self._removed_accounts))
                db.executemany("DELETE FROM failures WHERE output_hash = ?", ((k,) for k in self._discard_keys))
            self._discard_keys.clear()
            self._removed_accounts.clear()
        return self._db

    def close(self) -> None:
        """独立释放诊断库连接。"""
        if self._db is not None:
            self._db.close()
            self._db = None

    def flush(self, now: float) -> None:
        """正常退出前再尝试一次，减少临时锁定期间在内存中等待的记录。"""
        if self._pending or self._links or self._discard_keys or self._removed_accounts:
            self.cleanup(now, force=True)

    def _unavailable(self) -> None:
        """诊断不可用不能改变原请求结果或触发重试生成。"""
        self.close()
        logger.warning("绑定失败证据库暂不可用，仅使用当前进程的诊断缓存")

    @staticmethod
    def _save(db: sqlite3.Connection, entries: dict[str, Failure]) -> None:
        """替换同一摘要时级联移除旧关联，避免历史回查指向后来的故障。"""
        db.executemany(
            "INSERT OR REPLACE INTO failures VALUES (?, ?, ?, ?, ?)",
            ((key, f.log_id, f.account_key, f.failed_at, f.reason) for key, f in entries.items()),
        )

    def record(self, keys: set[str], failure: Failure) -> bool:
        """写入失败时只保留有界内存副本，供后续回查和定时补存。"""
        entries = dict.fromkeys(keys, failure)
        self._forget_memory(keys)
        try:
            with self._connect() as db:
                self._save(db, entries)
            return True
        except sqlite3.Error:
            self._unavailable()
            self._pending.update(entries)
            self._retry_at = min(self._retry_at, failure.failed_at + 60)
            while len(self._pending) > MEMORY_LIMIT:
                self._pending.popitem(last=False)
            return False

    def _forget_memory(self, keys: set[str]) -> None:
        """已成功补写或被替代的标识不再用于后续诊断。"""
        for key in keys:
            self._pending.pop(key, None)
        for pair in list(self._links):
            if pair[1] in keys:
                del self._links[pair]

    def discard(self, keys: set[str]) -> None:
        """只在主库提交成功后清理相同输出，级联删除回查关联。"""
        self._forget_memory(keys)
        if not keys:
            return
        try:
            with self._connect() as db:
                # 大多数输出从未失败过，避免为每个正常请求申请诊断库写锁。
                for batch in batched(keys, 500):
                    placeholders = ",".join("?" for _ in batch)
                    where = f"WHERE output_hash IN ({placeholders})"
                    if db.execute("SELECT 1 FROM failures " + where, batch).fetchone():
                        db.execute("DELETE FROM failures " + where, batch)
        except sqlite3.Error:
            self._discard_keys.update(dict.fromkeys(keys))
            while len(self._discard_keys) > MEMORY_LIMIT:
                self._discard_keys.popitem(last=False)
            self._unavailable()

    def delete_account(self, account_key: str) -> None:
        """同步清理已删除账号的故障及回查关联。"""
        for cache in (self._pending, self._links):
            for key, failure in list(cache.items()):
                if failure.account_key == account_key:
                    del cache[key]
        try:
            with self._connect() as db:
                db.execute("DELETE FROM failures WHERE account_key = ?", (account_key,))
        except sqlite3.Error:
            self._removed_accounts.add(account_key)
            self._unavailable()

    def match(self, keys: set[str], now: float, log_id: str | None) -> set[str]:
        """仅匹配未过期的精确摘要。回查不会刷新失败时间。"""
        if not keys:
            return set()
        cutoff = now - FAILURE_TTL
        hits = {key: f for key in keys if (f := self._pending.get(key)) and f.failed_at > cutoff}
        persisted: dict[str, Failure] = {}
        try:
            with self._connect() as db:
                for batch in batched(keys - hits.keys(), 500):
                    placeholders = ",".join("?" for _ in batch)
                    rows = db.execute(
                        "SELECT output_hash, log_id, account_key, failed_at, reason FROM failures "
                        f"WHERE output_hash IN ({placeholders}) AND failed_at > ?", (*batch, cutoff),
                    )
                    persisted.update((key, Failure(*fields)) for key, *fields in rows)
                if log_id and persisted:
                    db.executemany("INSERT OR IGNORE INTO matches VALUES (?, ?)", ((log_id, k) for k in persisted))
        except sqlite3.Error:
            # 即使能读不能写，也可以在内存中关联本次回查。
            self._unavailable()
            hits.update(persisted)
        if log_id:
            for key, failure in hits.items():
                self._links[log_id, key] = failure
            while len(self._links) > MEMORY_LIMIT:
                self._links.popitem(last=False)
        return hits.keys() | persisted.keys()

    def related(self, log_id: str, now: float) -> list[Failure]:
        """按本地日志编号读取关联来源。同一条请求命中多个摘要只展示一次。"""
        cutoff = now - FAILURE_TTL
        found = {f for (rid, _), f in self._links.items() if rid == log_id and f.failed_at > cutoff}
        try:
            rows = self._connect().execute(
                "SELECT DISTINCT f.log_id, f.account_key, f.failed_at, f.reason FROM matches m "
                "JOIN failures f USING(output_hash) WHERE m.log_id = ? AND f.failed_at > ?", (log_id, cutoff),
            )
            found.update(Failure(*row) for row in rows)
        except sqlite3.Error:
            self._unavailable()
        return sorted(found, key=lambda f: (f.failed_at, f.log_id), reverse=True)

    def cleanup(self, now: float, *, force: bool = False) -> None:
        """启动时和每小时回收过期记录，有待补存数据时每分钟重试。"""
        pending = self._pending or self._links or self._discard_keys or self._removed_accounts
        if not force and now < (self._retry_at if pending else self._next_cleanup):
            return
        self._retry_at = self._next_cleanup = now + 60
        cutoff = now - FAILURE_TTL
        for cache in (self._pending, self._links):
            for key, failure in list(cache.items()):
                if failure.failed_at <= cutoff:
                    del cache[key]
        try:
            with self._connect() as db:
                db.execute("DELETE FROM failures WHERE failed_at <= ?", (cutoff,))
                self._save(db, self._pending)
                # 只补存仍对应同一失败来源的链接，防止新的失败覆盖旧来源。
                db.executemany(
                    "INSERT OR IGNORE INTO matches SELECT ?, output_hash FROM failures WHERE output_hash = ? AND log_id = ?",
                    ((rid, key, f.log_id) for (rid, key), f in self._links.items()),
                )
            self._pending.clear()
            self._links.clear()
            self._next_cleanup = now + 3600
        except sqlite3.Error:
            self._unavailable()
