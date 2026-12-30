"""在不同 OAuth 账号之间用可见历史重建 Responses 上下文。"""

from __future__ import annotations

from typing import Any

from .binding_diagnostics import HistoryProblem
from .oauth_scheduler import BoundAccountUnavailable
from .response_bindings import ResponseBinding, reasoning_keys


class QuotaExhausted(RuntimeError):
    """没有可继续当前会话的备用账号时，提示等待额度恢复。"""

    status_code = 429
    error_code = "usage_limit_reached"
    error_type = "rate_limit_error"


class IncompleteHistory(BoundAccountUnavailable):
    """用固定原因记录拦截位置，错误与日志均不包含用户提供的字段值。"""

    def __init__(self, reason: HistoryProblem) -> None:
        self.reason = reason
        problem = {
            "messages": "缺少可见对话历史",
            "tools": "工具调用与结果未完整配对",
            "private_reference": "包含无法还原的消息或文件引用",
            "compaction": "包含依赖原账号的加密压缩内容",
            "unsupported": "包含无法跨账号回放的历史项",
        }[reason]
        super().__init__(f"无法自动接续会话，{problem}。请回传完整的可见对话和配对的工具调用与结果，或发起新会话")


def _visible(content: object) -> bool:
    """空白文本或空内容块不能证明客户端回传了历史消息。"""
    if isinstance(content, str):
        return bool(content.strip())
    return isinstance(content, list) and any(
        isinstance(block, dict) and any(
            isinstance(block.get(key), str) and block[key].strip()
            for key in ("text", "refusal", "image_url", "file_data")
        )
        for block in content
    )


def continuation_payload(
    payload: dict[str, Any], binding: ResponseBinding, *, switching: bool,
) -> dict[str, Any]:
    """换号时重建可见历史。后续仍有旧推理项时，仅保留目标账号生成的推理项。"""
    items = payload.get("input")
    if not isinstance(items, list):
        raise IncompleteHistory("messages")
    kept = []
    pending: dict[str, str] = {}
    has_history = False
    has_user = False
    for item in items:
        if not isinstance(item, dict):
            raise IncompleteHistory("unsupported")
        kind = item.get("type")
        if kind in ("reasoning", "item_reference"):
            keys = reasoning_keys([item], include_references=True)
            if kind == "item_reference" and not keys:
                # 单独的消息引用无法还原成可见内容。
                raise IncompleteHistory("private_reference")
            if not switching and keys and all(binding.owners.get(key) == binding.account_key for key in keys):
                kept.append(item)
            continue
        # 加密压缩记录和文件引用依赖原账号，无法仅凭标识在目标账号还原。
        if kind == "compaction" or item.get("encrypted_content"):
            raise IncompleteHistory("compaction")
        # 工具输出同样可能携带私有文件，不能仅检查对话正文。
        content = item.get("output") if kind in ("function_call_output", "custom_tool_call_output") else item.get("content")
        if item.get("file_id") or (isinstance(content, list) and any(
            isinstance(block, dict) and block.get("file_id") for block in content
        )):
            raise IncompleteHistory("private_reference")
        if kind in (None, "message") and item.get("role") in ("system", "developer", "user", "assistant"):
            if _visible(content):
                has_user |= item["role"] == "user"
                has_history |= has_user and item["role"] == "assistant"
        elif kind in ("function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output"):
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or not call_id:
                raise IncompleteHistory("tools")
            if kind.endswith("_output"):
                if pending.pop(call_id, None) != kind or "output" not in item:
                    raise IncompleteHistory("tools")
                has_history |= has_user
            elif call_id in pending:
                raise IncompleteHistory("tools")
            else:
                pending[call_id] = kind + "_output"
        else:
            # 不认识的上游私有项不可直接跨账号转发，也不能静默丢弃。
            raise IncompleteHistory("unsupported")
        # 保留工具的 call_id 和顺序，移除上游分配的输出对象 ID，不改写原始请求。
        kept.append({key: value for key, value in item.items() if key != "id"})
    if pending:
        raise IncompleteHistory("tools")
    if not has_history:
        raise IncompleteHistory("messages")
    return {**payload, "input": kept}
