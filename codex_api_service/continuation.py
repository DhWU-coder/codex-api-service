"""在不同 OAuth 账号之间用可见历史重建 Responses 上下文。"""

from __future__ import annotations

from typing import Any

from .oauth_scheduler import BoundAccountUnavailable
from .response_bindings import ResponseBinding, reasoning_keys


class QuotaExhausted(RuntimeError):
    """没有可继续当前会话的备用账号时，提示等待额度恢复。"""

    status_code = 429
    error_code = "usage_limit_reached"
    error_type = "rate_limit_error"


def _missing_history() -> BoundAccountUnavailable:
    """终止不完整的换号请求，避免模型在没有上文时误作答。"""
    return BoundAccountUnavailable(
        "无法自动接续会话，请回传完整的可见对话和配对的工具调用与结果，或等待原账号额度重置"
    )


def continuation_payload(
    payload: dict[str, Any], binding: ResponseBinding, *, switching: bool,
) -> dict[str, Any]:
    """换号时重建可见历史。后续仍有旧推理项时，仅保留目标账号生成的推理项。"""
    items = payload.get("input")
    if not isinstance(items, list):
        raise _missing_history()
    kept = []
    pending: dict[str, str] = {}
    has_history = False
    has_user = False
    for item in items:
        if not isinstance(item, dict):
            raise _missing_history()
        kind = item.get("type")
        if kind in ("reasoning", "item_reference"):
            keys = reasoning_keys([item], include_references=True)
            if kind == "item_reference" and not keys:
                # 单独的消息引用无法还原成可见内容。
                raise _missing_history()
            if not switching and keys and all(binding.owners.get(key) == binding.account_key for key in keys):
                kept.append(item)
            continue
        # 加密压缩记录和文件引用依赖原账号，无法仅凭标识在目标账号还原。
        if kind == "compaction" or item.get("encrypted_content"):
            raise _missing_history()
        if kind in (None, "message") and item.get("role") in ("system", "developer", "user", "assistant"):
            content = item.get("content")
            if isinstance(content, list) and any(
                isinstance(block, dict) and block.get("file_id") for block in content
            ):
                raise _missing_history()
            if content:
                has_user |= item["role"] == "user"
                has_history |= item["role"] == "assistant"
        elif kind in ("function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output"):
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or not call_id:
                raise _missing_history()
            if kind.endswith("_output"):
                if pending.pop(call_id, None) != kind or "output" not in item:
                    raise _missing_history()
                has_history = True
            elif call_id in pending:
                raise _missing_history()
            else:
                pending[call_id] = kind + "_output"
        else:
            # 不认识的上游私有项不可直接跨账号转发，也不能静默丢弃。
            raise _missing_history()
        # 保留工具的 call_id 和顺序，移除上游分配的输出对象 ID，不改写原始请求。
        kept.append({key: value for key, value in item.items() if key != "id"})
    if pending or not has_user or not has_history:
        raise _missing_history()
    return {**payload, "input": kept}
