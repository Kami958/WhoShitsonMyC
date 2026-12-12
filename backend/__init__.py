"""唯一后端服务底座：3 模式动作调度、全局 SSE 事件总线、本地 HTTP 服务与短命扫描隔离。"""

from .events import EventHub
from .protocol import (
    API_VERSION,
    MODE_DIRECT,
    MODE_LONG_TASK,
    MODE_SERIAL,
    err_envelope,
    ok_envelope,
)
from .scheduler import BackendScheduler, TaskContext

__all__ = [
    "API_VERSION",
    "BackendScheduler",
    "EventHub",
    "MODE_DIRECT",
    "MODE_LONG_TASK",
    "MODE_SERIAL",
    "TaskContext",
    "err_envelope",
    "ok_envelope",
]
