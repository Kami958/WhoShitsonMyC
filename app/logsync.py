"""把设置页里的日志开关同步到 applog（兼容旧导入路径，实际逻辑在 core.logsync）。"""

from __future__ import annotations

from core.logsync import (
    diff_common_settings as _diff_common_settings,
    settings_field_log_value as _settings_field_log_value,
    sync_log_level_to_applog as _sync_log_level_to_applog,
    sync_log_sanitize_to_applog as _sync_log_sanitize_to_applog,
)

__all__ = [
    "_diff_common_settings",
    "_settings_field_log_value",
    "_sync_log_level_to_applog",
    "_sync_log_sanitize_to_applog",
]
