"""按完整账号键清理配套日志，保留无法唯一归属的历史行。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any

# 大文件扫描在工作线程执行，只有最终合并新增行与替换文件时才需要暂停追加。
LOG_WRITE_LOCK = Lock()


def _rows(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """跳过无法解析的行，复制时这些内容仍会原样保留。"""
    if not path.exists():
        return
    with path.open("rb") as source:
        for index, line in enumerate(source):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield index, row


def _removals(requests: Path, usage: Path, keys: set[str], project: str) -> tuple[set[int], set[int]]:
    """旧版用量缺少账号键，只有两份文件中都唯一的请求 ID 才可用于关联。"""
    requests_out: set[int] = set()
    usage_out: set[int] = set()
    seen: set[str] = set()
    eligible: set[str] = set()
    for index, row in _rows(requests):
        key = row.get("account_key")
        remove = isinstance(key, str) and key in keys
        if remove:
            requests_out.add(index)
        rid = row.get("request_id")
        if isinstance(rid, str) and rid.strip():
            if rid in seen:
                eligible.discard(rid)
            elif remove:
                eligible.add(rid)
            seen.add(rid)

    legacy: dict[str, int] = {}
    for index, row in _rows(usage):
        key = row.get("account_key")
        rid = row.get("request_id")
        # 共享用量路径时，其他项目即使碰巧使用相同的账号键也不参与清理。
        local = row.get("project_root") in (None, project)
        if local and isinstance(key, str) and key in keys:
            usage_out.add(index)
        if isinstance(rid, str) and rid in eligible:
            # 第二次命中同一 ID 时视为歧义，即使其中一行有显式账号键也保留旧行。
            if rid in legacy or not local or key is not None:
                legacy.pop(rid, None)
                eligible.remove(rid)
            else:
                legacy[rid] = index
    usage_out.update(legacy.values())
    return requests_out, usage_out


_Change = tuple[Path, os.stat_result, Path, int]


def _prepare(
    paths: tuple[Path, Path], keys: set[str], temporary: ExitStack,
) -> tuple[list[_Change], tuple[int, int]]:
    """在各自的文件系统内流式复制保留行，记录复制位置供提交时补齐新增数据。"""
    stamps = [path.stat() if path.exists() else None for path in paths]
    removed = _removals(*paths, keys, str(paths[0].parent.parent.resolve()))
    changes = []
    for path, stamp, skipped in zip(paths, stamps, removed):
        if not skipped or stamp is None:
            continue
        if path.is_symlink():
            raise OSError("不支持替换符号链接日志")
        folder = Path(temporary.enter_context(TemporaryDirectory(dir=path.parent)))
        output = folder / "filtered"
        with path.open("rb") as source, output.open("xb") as target:
            os.chmod(output, 0o600)
            for index, line in enumerate(source):
                if index not in skipped:
                    target.write(line)
            target.flush()
            os.fsync(target.fileno())
            changes.append((path, stamp, output, source.tell()))
    return changes, (len(removed[0]), len(removed[1]))


@asynccontextmanager
async def purge_account_logs(requests: Path, usage: Path, keys: set[str]) -> AsyncIterator[tuple[int, int]]:
    """替换两份日志并同步保存注册表，任一步失败则恢复原文件。"""
    if not keys or "" in keys:
        raise ValueError("清理日志必须指定完整账号标识")
    with ExitStack() as temporary:
        changes, counts = await asyncio.to_thread(_prepare, (requests, usage), keys, temporary)
        # 进入提交阶段后不再异步等待，避免在注册表写入前插入其他请求。
        with LOG_WRITE_LOCK, ExitStack() as rollback:
            for path, stamp, output, offset in changes:
                current = path.stat()
                if not os.path.samestat(stamp, current) or current.st_size < max(offset, stamp.st_size):
                    raise OSError("日志已被其他进程替换或截断")
                if current.st_size == stamp.st_size and current.st_mtime_ns != stamp.st_mtime_ns:
                    raise OSError("日志已被其他进程改写")
                if current.st_size > offset:
                    with path.open("rb") as source, output.open("ab") as target:
                        source.seek(offset)
                        shutil.copyfileobj(source, target)
                        target.flush()
                        os.fsync(target.fileno())
                backup = output.with_name("original")
                os.link(path, backup)
                os.replace(output, path)
                rollback.callback(os.replace, backup, path)
            yield counts
            rollback.pop_all()
