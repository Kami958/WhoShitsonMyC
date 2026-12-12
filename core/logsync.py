"""把设置里的日志开关与最低等级同步到 applog（零 UI 依赖，供后端与桌面共同复用）。"""

from __future__ import annotations

from core import applog, store


def _audit_keys_and_types() -> tuple[tuple[str, ...], set[str], set[str]]:
    """从 settings_schema 动态派生全部非 UI 设置审计键，避免新增安全/业务开关漏记日志。"""
    from core import settings_schema

    extra_keys = ("snapshot_dir_configured", "snapshot_dir")
    keys: list[str] = []
    bool_keys: set[str] = {"snapshot_dir_is_custom"}
    int_keys: set[str] = set()
    seen: set[str] = set()
    schema = settings_schema.get_settings_schema("zh", include_ui=False)
    for item in schema.get("items") or []:
        key = str(item.get("key") or "").strip()
        if not key or key in seen:
            continue
        if item.get("category") == "ui":
            continue
        seen.add(key)
        keys.append(key)
        kind = str(item.get("type") or "").strip().lower()
        if kind in ("bool", "boolean"):
            bool_keys.add(key)
        elif kind in ("int", "integer"):
            int_keys.add(key)
    for k in extra_keys:
        if k not in seen:
            keys.append(k)
            seen.add(k)
    return tuple(keys), bool_keys, int_keys


def diff_common_settings(before: dict, after: dict) -> list[str]:
    """对比非 UI 设置，只返回变更字段的「名: 旧 -> 新」。"""
    keys, bool_keys, int_keys = _audit_keys_and_types()
    parts: list[str] = []
    for key in keys:
        if key not in before and key not in after:
            continue
        if key == "delete_blacklist":
            b = before.get("delete_blacklist") or []
            a = after.get("delete_blacklist") or []
            if not isinstance(b, list):
                b = []
            if not isinstance(a, list):
                a = []

            def _bl_key(items: list) -> list[tuple[str, str]]:
                out: list[tuple[str, str]] = []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    out.append(
                        (
                            str(it.get("path") or "").strip().lower(),
                            str(it.get("mode") or "prefix").strip().lower(),
                        )
                    )
                out.sort()
                return out

            if _bl_key(b) == _bl_key(a):
                continue
        elif key in bool_keys:
            if bool(before.get(key)) == bool(after.get(key)):
                continue
        elif key == "log_level":
            b = str(before.get(key) or "INFO").strip().upper()
            a = str(after.get(key) or "INFO").strip().upper()
            if b == a:
                continue
        elif key in int_keys:
            if int(before.get(key) or 0) == int(after.get(key) or 0):
                continue
        elif key in ("snapshot_dir", "snapshot_dir_configured"):
            b = str(before.get(key) or "").strip().rstrip("\\/").lower()
            a = str(after.get(key) or "").strip().rstrip("\\/").lower()
            if b == a:
                continue
        else:
            if before.get(key) == after.get(key):
                continue
        parts.append(
            f"{key}: {settings_field_log_value(key, before)}"
            f" -> {settings_field_log_value(key, after)}"
        )
    return parts


def settings_field_log_value(key: str, data: dict) -> str:
    """通用设置字段的日志可读值。"""
    _, bool_keys, int_keys = _audit_keys_and_types()
    if key == "delete_blacklist":
        bl = data.get("delete_blacklist") or []
        n = len(bl) if isinstance(bl, list) else 0
        return f"{n} rules"
    if key in bool_keys:
        return "true" if bool(data.get(key)) else "false"
    if key == "log_level":
        return str(data.get(key) or "INFO").strip().upper() or "INFO"
    if key in int_keys:
        return str(int(data.get(key) or 0))
    if key in ("snapshot_dir", "snapshot_dir_configured"):
        raw = str(data.get(key) or "").strip()
        if not raw:
            return "(builtin)" if key == "snapshot_dir_configured" else "-"
        return raw
    val = data.get(key)
    if val is None or val == "":
        return "-"
    return str(val)


def sync_log_level_to_applog() -> str:
    """把日志最低等级同步到 applog。

    优先级：设置项显式值（yaml / 设置页）> 环境变量 ``WSMC_LOG_LEVEL`` / ``WSMC_DEBUG`` > 默认 INFO。
    返回生效后的等级名。
    """
    if store.is_log_level_explicit():
        level = store.get_log_level()
        return applog.set_min_level(level)
    level = applog.set_min_level(None)
    store._log_level = level  # noqa: SLF001
    return level


def sync_log_sanitize_to_applog() -> bool:
    """把路径脱敏开关同步到 applog。

    优先级：设置项显式值（yaml / 设置页）> 环境变量 ``WSMC_LOG_SANITIZE`` > 默认开。
    返回生效后的开关值。
    """
    if store.is_log_sanitize_explicit():
        enabled = store.get_log_sanitize()
    else:
        env = applog.env_log_sanitize()
        if env is None:
            enabled = store.get_log_sanitize()
        else:
            enabled = env
            store._log_sanitize = enabled  # noqa: SLF001
    return applog.set_sanitize_enabled(enabled)
