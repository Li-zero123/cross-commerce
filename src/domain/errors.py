"""领域错误层级。

ERPError 携带 ERP 错误封套 code/message 与 HTTP 状态，供 UI 与后续 Agent 统一处理；
DataMissingError 表示关键数据缺失，按规格「缺汇率/费率/明细即停」不得继续认定。
"""
from __future__ import annotations


class DomainError(Exception):
    """业务/领域错误基类。"""


class ERPError(DomainError):
    def __init__(self, message: str, *, code: int | None = None, status: int | None = None, path: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.path = path


class ERPAuthError(ERPError):
    """认证失败：返回 code!=0、缺少 access_token、401 刷新后仍失败。"""


class ERPScopeError(ERPError):
    """越权（403 / scope_denied）。"""


class ERPValidationError(ERPError):
    """参数或请求不合法（本地白名单校验失败，或 ERP 返回 400 类错误封套）。"""


class ERPNotFoundError(ERPError):
    """路径/资源不存在（404）。"""


class ERPTransportError(DomainError):
    """网络层错误：超时、连接失败、TLS 校验失败、重试耗尽。"""


class ERPParseError(DomainError):
    """响应不是预期 JSON 结构。"""

    def __init__(self, message: str, *, path: str | None = None):
        super().__init__(message)
        self.message = message
        self.path = path


class DataMissingError(DomainError):
    """关键数据缺失（缺汇率/费率/明细/字段），按规则停止认定。"""


class IdempotencyConflictError(DomainError):
    """同一幂等键对应不同内容（idempotency_conflict）。"""


class PermissionDeniedError(DomainError):
    """RBAC 越权或审批人无权操作（PermissionDenied）。"""


class InvalidTransitionError(DomainError):
    """审批状态机非法迁移或未授权执行。"""


class LLMError(DomainError):
    """LLM 调用失败（未配置/网络/非 200/响应无法解析）；上层按显式降级处理。"""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.status = status
