"""验证账号清理只移除明确归属的记录，失败和并发追加不会丢失其他账号数据。"""

import json
from pathlib import Path

import pytest

from codex_api_service import log_cleanup
from codex_api_service.log_cleanup import purge_account_logs


def _line(key: str | None, identifier: str | None, **extra) -> bytes:
    """同名账号用不同完整键区分，旧用量行可能没有账号和请求 ID。"""
    return (json.dumps({"account_key": key, "request_id": identifier, **extra}) + "\r\n").encode()


@pytest.mark.asyncio
async def test_preserve_ambiguous_legacy_rows_and_other_accounts(tmp_path: Path) -> None:
    """无主记录、重复 ID、显式归属其他账号的用量和损坏行都按原字节保留。"""
    requests, usage = tmp_path / "requests", tmp_path / "usage"
    target, active = "deleted-123456", "live-123456"
    kept = _line(active, "shared") + b"bad json\n" + _line(None, None)
    requests.write_bytes(kept + b"".join(_line(target, rid) for rid in ("shared", "unique", "twice", "other")))
    keep_usage = (
        _line(None, "shared") + _line(None, "twice") * 2 + _line(active, "other")
        + _line(None, None) + _line(target, "foreign", project_root="/another-project") + b"{"
    )
    usage.write_bytes(_line(None, "unique") + _line(target, None) + keep_usage)
    async with purge_account_logs(requests, usage, {target}) as counts:
        assert counts == (4, 2)
    assert requests.read_bytes() == kept
    assert usage.read_bytes() == keep_usage


@pytest.mark.asyncio
async def test_append_during_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """工作线程完成后和最终替换前追加的日志不能被覆盖。"""
    requests, usage = tmp_path / "requests", tmp_path / "usage"
    prepare = log_cleanup._prepare
    for path in (requests, usage):
        path.write_bytes(_line("remove", "old"))

    def append_after_copy(*args):
        result = prepare(*args)
        for path in (requests, usage):
            with path.open("ab") as file:
                file.write(_line("keep", "new"))
        return result

    monkeypatch.setattr(log_cleanup, "_prepare", append_after_copy)
    async with purge_account_logs(requests, usage, {"remove"}) as counts:
        assert counts == (1, 1)
    assert requests.read_bytes() == usage.read_bytes() == _line("keep", "new")


@pytest.mark.asyncio
async def test_second_replace_error_restores_first_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """第二个日志无法替换时，恢复第一个文件且清理临时副本。"""
    requests, usage = tmp_path / "requests", tmp_path / "usage"
    original = _line("remove", "old")
    requests.write_bytes(original)
    usage.write_bytes(original)
    replace = log_cleanup.os.replace

    def fail_usage(source, destination):
        if destination == usage:
            raise OSError("模拟用量文件写入失败")
        replace(source, destination)

    monkeypatch.setattr(log_cleanup.os, "replace", fail_usage)
    with pytest.raises(OSError, match="模拟"):
        async with purge_account_logs(requests, usage, {"remove"}):
            pytest.fail("替换失败后不得修改账号注册表")
    assert requests.read_bytes() == usage.read_bytes() == original
    assert set(tmp_path.iterdir()) == {requests, usage}
