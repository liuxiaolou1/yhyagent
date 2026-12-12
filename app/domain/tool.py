"""领域工具定义与审核结果模型。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class ToolRiskLevel(StrEnum):
    """工具风险等级，供工具审核器决定自动放行、规则拦截还是人工审批。"""

    SAFE = "safe"              # 只读、无副作用
    MODERATE = "moderate"      # 外部请求或可逆写入
    DANGEROUS = "dangerous"    # 不可逆写操作 / 删除 / 资金敏感 / 命令执行


class ExecutionTarget(StrEnum):
    """命令执行目标环境：云端服务器 Docker 沙箱或用户本机反向隧道 Runner。"""

    CLOUD = "cloud"
    LOCAL = "local"


class CommandPermissionMode(StrEnum):
    """会话级命令权限模式。"""

    REQUEST_REVIEW = "request_review"  # 默认：每条命令均需人工审批
    AUTO = "auto"                      # 智能：云端 Docker 沙箱自动执行 / 本地仅只读自动放行
    TURBO = "turbo"                    # 全自动：本会话免审批执行（保留硬底线拦截与脱敏）


class ApprovalAction(StrEnum):
    """前端/交互式人工审批支持的判决动作。"""

    APPROVE = "approve"
    APPROVE_PREFIX = "approve_prefix"
    APPROVE_AND_TURBO = "approve_and_turbo"
    REJECT = "reject"


class CommandResult(BaseModel):
    """命令执行器返回的标准化结果对象。"""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    cwd: str = ""
    duration_ms: int = 0
    target: str = ExecutionTarget.CLOUD.value
    timed_out: bool = False
    terminated_by_user: bool = False
    imported_files: list[dict[str, Any]] = Field(default_factory=list)


class ToolSpec(BaseModel):
    """暴露给模型和审核器的工具元数据（JSON Schema 格式）。"""

    name: str
    description: str
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "required": []}
    )
    risk_level: ToolRiskLevel = ToolRiskLevel.SAFE


class ReviewDecision(BaseModel):
    """系统对一次 ToolCall 的审核判决。"""

    approved: bool
    reason: str = ""
    reviewer: str = "policy"
    action: str = ""
    granted_prefix: str = ""


class Tool(ABC):
    """领域层工具抽象，具体实现放在 adapters/tools/。"""

    @property
    @abstractmethod
    def spec(self) -> ToolSpec:
        """返回工具规格说明。"""

    @abstractmethod
    async def execute(self, arguments: dict[str, Any]) -> str:
        """执行工具并返回字符串形式的结果。"""
