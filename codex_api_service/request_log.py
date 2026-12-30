"""记录本地 API 请求元数据，供控制台日志页查看。"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

from .binding_diagnostics import BindingDiagnostics
from .log_cleanup import LOG_WRITE_LOCK
from .request_quota import RequestQuota
from .usage_log import extract_usage


def new_log_id() -> str:
    """本地日志编号可在绑定写入前生成，不依赖上游是否返回响应 ID。"""
    return f"req_{uuid4().hex}"


@dataclass(frozen=True)
class _FileStamp:
    """文件替换、截断或原地改写都需要使之前的游标失效。"""

    inode: int
    size: int
    modified: int


HistorySignature = tuple[_FileStamp | None, _FileStamp | None]


@dataclass(frozen=True)
class RequestLogEntry:
    """单条 API 请求日志，禁止保存 prompt、response 正文或密钥。"""

    id: str
    timestamp: str
    method: str
    path: str
    model: str | None
    status_code: int
    duration_ms: int
    usage: dict[str, int] | None = None
    request_id: str | None = None
    error: str | None = None
    stream: bool | None = None
    reasoning_effort: str | None = None
    fast_mode: bool | None = None
    service_tier: str | None = None
    account_key: str | None = None
    account_alias: str | None = None
    # 只在接续成功时记录来源键与耗尽窗口，实际用量仍归最终执行账号。
    switched_from: str | None = None
    switch_reason: str | None = None
    client_ip: str | None = None
    quota: RequestQuota | None = None
    binding: BindingDiagnostics | None = None

    def to_dict(self) -> dict[str, Any]:
        """转换成 JSON 响应可序列化的 dict。"""
        return {
            "id": self.id,
            "timestamp": self.timestamp,
            "method": self.method,
            "path": self.path,
            "model": self.model,
            "status_code": self.status_code,
            "duration_ms": self.duration_ms,
            "usage": self.usage,
            "request_id": self.request_id,
            "error": self.error,
            "stream": self.stream,
            "reasoning_effort": self.reasoning_effort,
            "fast_mode": self.fast_mode,
            "service_tier": self.service_tier,
            "account_key": self.account_key,
            "account_alias": self.account_alias,
            **({"switched_from": self.switched_from, "switch_reason": self.switch_reason}
               if self.switched_from and self.switch_reason else {}),
            "client_ip": self.client_ip,
            "quota": self.quota.model_dump(mode="json") if self.quota else None,
            **({"binding": self.binding.to_log()} if self.binding else {}),
        }


@dataclass(frozen=True)
class _History:
    """同一版本只允许在倒序列表头部追加，轮询游标记录版本和已读条数。"""

    signature: HistorySignature
    version: str
    entries: list[RequestLogEntry]
    legacy_ids: frozenset[str]


class RequestLogStore:
    """为控制台提供请求历史；未设置持久化路径时使用内存环形队列。"""

    def __init__(self, *, max_entries: int = 200, path: Path | None = None, usage_path: Path | None = None) -> None:
        """初始化固定容量日志队列。"""
        # path 存在时同时做 JSONL 持久化；usage_path 用于兼容旧版只写 usage 的历史。
        self.path = path
        self.usage_path = usage_path
        self._items: deque[RequestLogEntry] = deque(maxlen=max_entries)
        # 只在后台读取时合并新增行，模型请求完成时无需复制整份历史。
        self._history_cache: _History | None = None
        self._history_lock = Lock()
        if self.path or self.usage_path:
            self._history()

    def record(
        self,
        *,
        method: str,
        path: str,
        model: str | None,
        status_code: int,
        duration_ms: int,
        usage: dict[str, Any] | None = None,
        request_id: str | None = None,
        error: str | None = None,
        stream: bool | None = None,
        reasoning_effort: str | None = None,
        fast_mode: bool | None = None,
        service_tier: str | None = None,
        account_key: str | None = None,
        account_alias: str | None = None,
        switched_from: str | None = None,
        switch_reason: str | None = None,
        client_ip: str | None = None,
        quota: RequestQuota | None = None,
        binding: BindingDiagnostics | None = None,
        log_id: str | None = None,
    ) -> RequestLogEntry:
        """追加一条请求元数据日志。"""
        # usage 统一映射到 codex-usage 的字段，方便前端直接显示。
        normalized_usage = extract_usage(usage)
        entry = RequestLogEntry(
            id=log_id or new_log_id(),
            timestamp=datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            method=method,
            path=path,
            model=model,
            status_code=status_code,
            duration_ms=max(0, int(duration_ms)),
            usage=normalized_usage,
            request_id=request_id,
            error=error,
            stream=stream,
            reasoning_effort=reasoning_effort,
            fast_mode=fast_mode,
            service_tier=service_tier,
            account_key=account_key,
            account_alias=account_alias,
            switched_from=switched_from,
            switch_reason=switch_reason,
            client_ip=client_ip,
            quota=quota,
            binding=binding,
        )
        if self.path:
            self._append_persisted_entry(entry)
        else:
            self._items.appendleft(entry)
        return entry

    def list_recent(self, *, limit: int | str = 100) -> list[dict[str, Any]]:
        """按时间倒序返回最近请求。"""
        return self.page(limit=limit)["items"]

    def page(
        self, *, limit: int | str, cursor: str | None = None,
        account_keys: set[str] | None = None, estimate_revision: str = "",
        estimate: Callable[[list[RequestLogEntry], int], dict] | None = None,
    ) -> dict[str, Any]:
        """仅在加载范围和历史版本均匹配时返回增量，旧客户端默认读取完整范围。"""
        history = self._history()
        entries = history.entries
        # 授权范围变化时旧游标必须失效，未记录账号的历史只保留在全部日志里。
        if account_keys is not None:
            entries = [row for row in entries if not row.account_key or row.account_key in account_keys]
        size = len(entries)
        all_items = str(limit).lower() == "all"
        try:
            count = size if all_items else max(1, min(int(limit), 5000))
        except (TypeError, ValueError):
            count = 100
        scope = "all" if all_items else str(count)
        if account_keys is not None:
            scope += ":" + ",".join(sorted(account_keys))
        prefix = f"{history.version}:{scope}:"
        previous = cursor[len(prefix):] if cursor and cursor.startswith(prefix) else ""
        # 快照版本单独比较，后台刷新只需重发估值，避免重传全部历史行。
        position, _, revision = previous.partition(":")
        offset = int(position) if position.isdecimal() and len(position) <= 18 else -1
        delta = 0 <= offset <= size
        length = min(count, size - offset) if delta else count
        result = {
            "items": [entry.to_dict() for entry in entries[:length]],
            "cursor": f"{prefix}{size}" + (f":{estimate_revision}" if estimate_revision else ""),
            "delta": delta,
        }
        # 和游标共用同一历史快照。无变化时跳过重算，避免轮询反复传输估值。
        if estimate and (not delta or length or revision != estimate_revision):
            result["estimates"] = estimate(entries, count)
        return result

    def by_ids(self, ids: set[str]) -> dict[str, RequestLogEntry]:
        """同一份历史快照中只提取所需的本地日志，不受列表加载条数限制。"""
        return {entry.id: entry for entry in self._history().entries if entry.id in ids}

    def account_entries(self) -> list[RequestLogEntry]:
        """按新到旧读取有账号标识的完整历史，跳过无法归属的旧版用量记录。"""
        return [entry for entry in self._history().entries if entry.account_key]

    def _history(self) -> _History:
        """串行更新只读快照，避免日志列表与统计同时轮询时重复读盘。"""
        with self._history_lock:
            signature = self._persisted_signature()
            if self.path is None:
                items = list(self._items)
                if signature[1]:
                    ids = {entry.request_id for entry in items if entry.request_id}
                    items.extend(_entries_from_usage_log(self.usage_path, existing_request_ids=ids))
                    items.sort(key=lambda entry: entry.timestamp, reverse=True)
                return _History(signature, uuid4().hex, items, frozenset())
            cached = self._history_cache
            if cached and signature == cached.signature:
                return cached
            added = self._new_entries(cached, signature) if cached else None
            if cached and added is not None:
                history = _History(signature, cached.version, added + cached.entries, cached.legacy_ids)
            else:
                loaded = self._read_persisted_entries()
                loaded.sort(key=lambda entry: entry.timestamp, reverse=True)
                legacy_ids = frozenset(e.request_id for e in loaded if e.path == "/usage/history" and e.request_id)
                history = _History(signature, uuid4().hex, loaded, legacy_ids)
            # 并发写入时不把跨越两次文件状态的结果当成下一轮增量起点。
            if signature == self._persisted_signature():
                self._history_cache = history
            return history

    def _new_entries(self, cached: _History, signature: HistorySignature) -> list[RequestLogEntry] | None:
        """只读取追加的两个文件尾部，独立导入的旧用量和乱序记录回退到全量合并。"""
        added = []
        for path, before, after in zip((self.path, self.usage_path), cached.signature, signature):
            if before == after:
                continue
            if not path or not after or (before and (before.inode != after.inode or after.size <= before.size)):
                return None
            offset = before.size if before else 0
            with path.open("rb") as file:
                if offset:
                    file.seek(offset - 1)
                    if file.read(1) != b"\n":
                        return None
                tail = file.read(after.size - offset)
            if not tail.endswith(b"\n"):
                return None
            request_ids = {entry.request_id for entry in added if entry.request_id}
            for line in tail.splitlines():
                try:
                    item = json.loads(line)
                except ValueError:
                    return None
                if not isinstance(item, dict):
                    continue
                if path == self.usage_path:
                    # 服务同时写两份日志，同一请求的用量不能再生成一条历史记录。
                    if item.get("request_id") not in request_ids:
                        return None
                else:
                    entry = _entry_from_dict(item)
                    if entry is not None:
                        # 若先读到了配套用量而请求稍后才写入，重新合并以移除旧占位行。
                        if entry.request_id in cached.legacy_ids:
                            return None
                        added.append(entry)
        added.sort(key=lambda entry: entry.timestamp, reverse=True)
        if cached.entries and added and added[-1].timestamp < cached.entries[0].timestamp:
            return None
        return added

    def _persisted_signature(self) -> HistorySignature:
        """用文件大小和纳秒修改时间判断历史缓存是否仍有效。"""

        def file_signature(path: Path | None) -> _FileStamp | None:
            if path is None or not path.exists():
                return None
            stat = path.stat()
            return _FileStamp(stat.st_ino, stat.st_size, stat.st_mtime_ns)

        return file_signature(self.path), file_signature(self.usage_path)

    def _read_persisted_entries(self) -> list[RequestLogEntry]:
        """从新版请求日志和旧版 usage 日志读取全部可用历史。"""
        loaded: list[RequestLogEntry] = []

        # 新版请求日志优先加载，里面包含接口、状态和耗时等更完整的元数据。
        if self.path is not None and self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                entry = _entry_from_dict(item)
                if entry is not None:
                    loaded.append(entry)

        # 旧版只写 codex-usage 日志；看板统计仍应能回收这些 token 历史。
        existing_request_ids = {entry.request_id for entry in loaded if entry.request_id}
        loaded.extend(_entries_from_usage_log(self.usage_path, existing_request_ids=existing_request_ids))
        return loaded

    def _append_persisted_entry(self, entry: RequestLogEntry) -> None:
        """把单条请求元数据追加写入 JSONL。"""
        # 持久化内容仍然只包含元数据，不包含 prompt、completion 或密钥。
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with LOG_WRITE_LOCK, self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n")


def _entry_from_dict(item: dict[str, Any]) -> RequestLogEntry | None:
    """把持久化 JSON object 恢复成 RequestLogEntry。"""
    # 历史文件可能被手动编辑或损坏，字段不完整时跳过该行。
    try:
        return RequestLogEntry(
            id=str(item["id"]),
            timestamp=str(item["timestamp"]),
            method=str(item["method"]),
            path=str(item["path"]),
            model=item["model"] if isinstance(item.get("model"), str) else None,
            status_code=int(item["status_code"]),
            duration_ms=int(item["duration_ms"]),
            usage=item["usage"] if isinstance(item.get("usage"), dict) else None,
            request_id=item["request_id"] if isinstance(item.get("request_id"), str) else None,
            error=item["error"] if isinstance(item.get("error"), str) else None,
            stream=item["stream"] if isinstance(item.get("stream"), bool) else None,
            reasoning_effort=(
                item["reasoning_effort"] if isinstance(item.get("reasoning_effort"), str) else None
            ),
            fast_mode=item["fast_mode"] if isinstance(item.get("fast_mode"), bool) else None,
            service_tier=item["service_tier"] if isinstance(item.get("service_tier"), str) else None,
            account_key=item["account_key"] if isinstance(item.get("account_key"), str) else None,
            account_alias=item["account_alias"] if isinstance(item.get("account_alias"), str) else None,
            switched_from=item["switched_from"] if isinstance(item.get("switched_from"), str) else None,
            switch_reason=item["switch_reason"] if item.get("switch_reason") in ("5h", "Weekly", "quota") else None,
            client_ip=item["client_ip"] if isinstance(item.get("client_ip"), str) else None,
            quota=RequestQuota.from_log(item.get("quota")),
            binding=BindingDiagnostics.from_log(item.get("binding")),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _entries_from_usage_log(usage_path: Path | None, *, existing_request_ids: set[str]) -> list[RequestLogEntry]:
    """把旧版 codex-usage JSONL 转换成看板可用的请求元数据。"""
    # 没有 usage 文件时不做兼容加载，保持纯请求日志行为。
    if usage_path is None or not usage_path.exists():
        return []

    entries: list[RequestLogEntry] = []
    for index, line in enumerate(usage_path.read_text(encoding="utf-8").splitlines()):
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        entry = _entry_from_usage_event(item, index=index, existing_request_ids=existing_request_ids)
        if entry is not None:
            entries.append(entry)
    return entries


def _entry_from_usage_event(
    item: dict[str, Any],
    *,
    index: int,
    existing_request_ids: set[str],
) -> RequestLogEntry | None:
    """把单条 codex-usage 事件恢复成只读历史记录。"""
    # usage 历史没有原始接口和耗时，使用明确的 synthetic path 避免误导为实时请求。
    try:
        usage = extract_usage(item.get("usage"))
        if usage is None:
            return None
        request_id = item.get("request_id") if isinstance(item.get("request_id"), str) else None
        if request_id is not None and request_id in existing_request_ids:
            return None
        entry_id = f"req_usage_{request_id}" if request_id else f"req_usage_{index}"
        return RequestLogEntry(
            id=entry_id,
            timestamp=str(item["timestamp"]),
            method="POST",
            path="/usage/history",
            model=item["model"] if isinstance(item.get("model"), str) else None,
            status_code=200,
            duration_ms=0,
            usage=usage,
            request_id=request_id,
            # 新用量即使单独导入也必须遵循当前账号的可见范围。
            account_key=item.get("account_key") if isinstance(item.get("account_key"), str) else None,
            error=None,
        )
    except (KeyError, TypeError, ValueError):
        return None
