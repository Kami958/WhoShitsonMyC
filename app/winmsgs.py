"""窗口与业务错误提示文案转发层（权威实现已下沉至 core.winmsgs，供后端与旧桥接共用）。"""

from __future__ import annotations

from core.winmsgs import (  # noqa: F401
    _data_dir_choice_error_message,
    _data_dir_unavailable_message,
    _delete_error_message,
    _history_read_failed_message,
    _history_recovered_message,
    _history_write_failed_message,
    _import_link_failed_message,
    _link_registry_recovered_message,
    _link_registry_write_failed_message,
    _migrate_error_message,
    _settings_recovered_message,
    _settings_write_failed_message,
    _snapshot_dir_choice_error_message,
    _snapshot_dir_error_message,
    _snapshot_dir_not_saved_message,
    _snapshot_dir_reset_error_message,
    _storage_next_step,
    _storage_reason_text,
)
