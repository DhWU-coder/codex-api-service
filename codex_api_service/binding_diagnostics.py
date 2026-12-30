"""请求日志仅保存可核实的绑定证据，不携带输入、输出或索引值。"""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, NonNegativeInt, ValidationError


HistoryProblem = Literal["messages", "tools", "private_reference", "compaction", "unsupported"]


class BindingDiagnostics(BaseModel):
    """输入按去重后的索引计数，一个推理项可同时提供 ID 和密文两个索引。"""

    model_config = ConfigDict(strict=True, extra="ignore", validate_assignment=True)
    previous: Literal["none", "hit", "missing", "expired", "write_failed", "unchecked"] = "none"
    input_keys: NonNegativeInt = 0
    matched: NonNegativeInt = 0
    expired: NonNegativeInt = 0
    # 仅统计当前进程确实见过输出写入失败、且库中没有记录的标识。
    failed_keys: NonNegativeInt = 0
    lookup: Literal["new", "bound", "route", "missing", "conflict", "previous_unresolved", "read_failed"] = "new"
    blocked: HistoryProblem | None = None
    # 未收到完整输出时，没看到推理项不代表上游没有返回推理项。
    output_reasoning: bool | None = None
    output_keys: NonNegativeInt = 0
    has_response_id: bool | None = None
    write: Literal["not_completed", "no_keys", "route_only", "saved", "failed"] = "not_completed"
    rebuilt: bool = False

    @classmethod
    def from_log(cls, value: object) -> Self | None:
        """兼容无诊断的旧行，损坏的诊断不能令整条请求日志消失。"""
        if not isinstance(value, dict) or not {"lookup", "write"} <= value.keys():
            return None
        try:
            return cls.model_validate(value)
        except ValidationError:
            return None
