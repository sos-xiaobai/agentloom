"""AgentLoom 统一异常类型；HTTP 层和 MCP 层共用。"""
from __future__ import annotations

from typing import Any


class LoomError(Exception):
    """所有可预期错误的基类。"""

    code = "INTERNAL_ERROR"
    http_status = 500
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Any | None = None,
        http_status: int | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if details is not None:
            self.details = details
        if http_status is not None:
            self.http_status = http_status
        # None -> 继承类属性（ProviderError/CapabilityError 默认 retryable=True）；
        # 显式 True/False 优先，便于永久错误（未知能力/取消）覆盖默认。
        self.retryable = bool(type(self).retryable if retryable is None else retryable)

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        details = getattr(self, "details", None)
        if details is not None:
            err["details"] = details
        if self.retryable:
            err["retryable"] = True
        return {"error": err}


class ConfigError(LoomError):
    code = "CONFIG_INVALID"
    http_status = 500


class ValidationError(LoomError):
    code = "VALIDATION_ERROR"
    http_status = 422


class SpecError(ValidationError):
    code = "WORKFLOW_INVALID"

    def __init__(self, message: str, errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message, details={"errors": errors or []})
        self.errors = errors or []


class NotFoundError(LoomError):
    code = "NOT_FOUND"
    http_status = 404


class ConflictError(LoomError):
    code = "CONFLICT"
    http_status = 409


class StateError(ConflictError):
    code = "INVALID_STATE"


class ProviderError(LoomError):
    code = "PROVIDER_ERROR"
    http_status = 502
    retryable = True


class CapabilityError(LoomError):
    code = "CAPABILITY_ERROR"
    http_status = 502
    retryable = True


class OutputValidationError(LoomError):
    code = "OUTPUT_INVALID"
    http_status = 422


class BudgetExceeded(LoomError):
    code = "BUDGET_EXCEEDED"
    http_status = 409
