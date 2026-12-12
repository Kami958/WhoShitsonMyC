"""本地后端协议常量、执行模式枚举与统一 JSON 响应外层结构。"""

from __future__ import annotations

from typing import Any

API_VERSION = 1

# 3 种唯一后端执行模式（所有动作均须显式归属其中之一）
MODE_DIRECT = "direct"
MODE_SERIAL = "serial"
MODE_LONG_TASK = "long_task"

VALID_MODES = frozenset({MODE_DIRECT, MODE_SERIAL, MODE_LONG_TASK})

# 标准错误码
ERR_BUSY = "BUSY"
ERR_INVALID_ARGS = "INVALID_ARGS"
ERR_UNKNOWN_ACTION = "UNKNOWN_ACTION"
ERR_NOT_FOUND = "NOT_FOUND"
ERR_TASK_CANCELLED = "TASK_CANCELLED"
ERR_ASK_EXPIRED = "ASK_EXPIRED"
ERR_ASK_TIMEOUT = "ASK_TIMEOUT"
ERR_INTERNAL = "INTERNAL_ERROR"
ERR_SHUTDOWN_REJECTED = "SHUTDOWN_REJECTED"
ERR_USER_CANCELLED = "USER_CANCELLED"
ERR_CONFIRM_TIMEOUT = "CONFIRM_TIMEOUT"
ERR_SAFETY_RISK_REJECTED = "SAFETY_RISK_REJECTED"
ERR_SAFETY_RISK_TIMEOUT = "SAFETY_RISK_TIMEOUT"
ERR_FORBIDDEN = "FORBIDDEN"
ERR_GUI_UNAVAILABLE = "GUI_UNAVAILABLE"
ERR_GUI_INTERRUPTED = "GUI_INTERRUPTED"
ERR_GUI_STEP_FAILED = "GUI_STEP_FAILED"
ERR_GUI_DISCONNECTED = "GUI_DISCONNECTED"
ERR_GUI_PAUSED = "GUI_PAUSED_BY_USER"


def ok_envelope(data: Any = None, *, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """构造成功响应外层结构。"""
    out: dict[str, Any] = {
        "ok": True,
        "api_version": API_VERSION,
        "data": data,
    }
    if meta:
        out["meta"] = meta
    return out


def err_envelope(
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造失败响应外层结构。"""
    err: dict[str, Any] = {
        "code": str(code or ERR_INTERNAL),
        "message": str(message or ""),
    }
    if details:
        err["details"] = details
    return {
        "ok": False,
        "api_version": API_VERSION,
        "error": err,
    }


def http_status_for_error(code: str) -> int:
    """将标准错误码映射为合理的 HTTP 状态码。"""
    if code in (ERR_USER_CANCELLED, ERR_SAFETY_RISK_REJECTED, ERR_FORBIDDEN, ERR_GUI_DISCONNECTED):
        return 403
    if code in (ERR_CONFIRM_TIMEOUT, ERR_SAFETY_RISK_TIMEOUT):
        return 408
    if code in (ERR_BUSY, ERR_SHUTDOWN_REJECTED, ERR_GUI_INTERRUPTED, ERR_GUI_PAUSED):
        return 409
    if code in (ERR_INVALID_ARGS, ERR_ASK_EXPIRED, ERR_GUI_STEP_FAILED):
        return 400
    if code in (ERR_UNKNOWN_ACTION, ERR_NOT_FOUND):
        return 404
    if code == ERR_GUI_UNAVAILABLE:
        return 503
    return 500
