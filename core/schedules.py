"""自动扫描任务规则存储与二元唯一校验（schedules.json）。

支持两类触发条件：
1. ``time``：定时计划（``interval`` 每隔 N 小时 / ``daily`` 每天 HH:MM / ``weekly`` 每周星期几 HH:MM）。
2. ``free_below``：剩余空间小于 X GB 时扫描一次（单次边沿触发，空间恢复至阈值以上自动重新武装）。

规则列表以「规范化目标路径 + 规范化触发规则」保证二元唯一，同路径不同阈值可自由共存。
"""

from __future__ import annotations

import datetime
import json
import os
import threading
import time
import uuid
from typing import Any

from core import applog, i18n, store

_LOCK = threading.Lock()
_FILENAME = "schedules.json"


class ScheduleError(Exception):
    """定时任务校验或存储错误。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class DuplicateScheduleError(ScheduleError):
    """同路径下已存在完全相同的触发规则。"""

    def __init__(self) -> None:
        super().__init__(
            "DUPLICATE_SCHEDULE",
            i18n.t(
                "该路径下已存在相同规则的任务，不可重复添加。",
                "A task with the same rule already exists for this path.",
            ),
        )


def _schedules_path() -> str:
    return os.path.join(store.app_data_dir(), _FILENAME)


def normalize_root_path(root: str) -> str:
    raw = str(root or "").strip()
    if not raw:
        raise ScheduleError(
            "INVALID_ROOT",
            i18n.t("请选择有效的目标路径。", "Please choose a valid target path."),
        )
    abspath = os.path.abspath(raw)
    # 盘符根统一保留反斜杠（如 C:\），普通目录去尾斜杠
    drive, tail = os.path.splitdrive(abspath)
    if drive and (not tail or tail in ("\\", "/")):
        return drive + "\\"
    return abspath.rstrip("\\/")


_INTERVAL_UNITS: dict[str, tuple[int, int, int]] = {
    "minute": (5, 1440, 1),
    "hour": (1, 168, 60),
    "day": (1, 365, 1440),
}


def resolve_interval_minutes(rule: dict[str, Any]) -> int:
    """将间隔定时规则解析为总分钟数（兼容旧版 hours 与新版 interval_unit/interval_value）。"""
    explicit = rule.get("interval_minutes")
    if explicit is not None:
        try:
            mins = int(explicit)
            if mins > 0:
                return mins
        except (TypeError, ValueError):
            pass
    unit = str(rule.get("interval_unit") or "").strip().lower()
    if unit in _INTERVAL_UNITS and rule.get("interval_value") is not None:
        try:
            val = int(rule["interval_value"])
            if val > 0:
                return val * _INTERVAL_UNITS[unit][2]
        except (TypeError, ValueError):
            pass
    try:
        hours = int(rule.get("hours") or 6)
    except (TypeError, ValueError):
        hours = 6
    return max(1, hours) * 60


def normalize_rule_payload(
    raw: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """校验并规范化单条定时任务规则字典。"""
    src = dict(raw or {})
    root = normalize_root_path(str(src.get("root") or (existing or {}).get("root") or ""))
    kind = str(src.get("kind") or (existing or {}).get("kind") or "time").strip().lower()
    if kind not in ("time", "free_below"):
        raise ScheduleError(
            "INVALID_KIND",
            i18n.t("不支持的触发条件类型。", "Unsupported trigger kind."),
        )

    enabled = (
        bool(src["enabled"])
        if "enabled" in src
        else (bool(existing.get("enabled", True)) if existing else True)
    )
    now = time.time()
    out: dict[str, Any] = {
        "id": str((existing or {}).get("id") or uuid.uuid4().hex),
        "root": root,
        "kind": kind,
        "enabled": enabled,
        "created_at": float((existing or {}).get("created_at") or now),
        "last_triggered_at": float((existing or {}).get("last_triggered_at") or 0.0),
        "last_trigger_key": str((existing or {}).get("last_trigger_key") or ""),
        "armed": bool((existing or {}).get("armed", True)),
    }

    if kind == "time":
        mode = str(src.get("mode") or (existing or {}).get("mode") or "daily").strip().lower()
        if mode not in ("interval", "daily", "weekly"):
            raise ScheduleError(
                "INVALID_MODE",
                i18n.t("不支持的定时周期类型。", "Unsupported schedule mode."),
            )
        out["mode"] = mode
        if mode == "interval":
            raw_unit = src.get("interval_unit", (existing or {}).get("interval_unit"))
            raw_val = src.get("interval_value", (existing or {}).get("interval_value"))
            if raw_unit is None and raw_val is None:
                unit = "hour"
                raw_val = src.get("hours", (existing or {}).get("hours", 6))
            else:
                unit = str(raw_unit or "hour").strip().lower()
                if raw_val is None:
                    raw_val = src.get("hours", (existing or {}).get("hours", 6))
            if unit not in _INTERVAL_UNITS:
                raise ScheduleError(
                    "INVALID_ARGS",
                    i18n.t("间隔单位仅支持分钟、小时或天。", "Interval unit must be minute, hour, or day."),
                )
            lo, hi, factor = _INTERVAL_UNITS[unit]
            try:
                val = int(raw_val)
            except (TypeError, ValueError) as exc:
                raise ScheduleError(
                    "INVALID_ARGS",
                    i18n.t("间隔数值必须为整数。", "Interval value must be an integer."),
                ) from exc
            if val < lo or val > hi:
                unit_label = {"minute": "分钟", "hour": "小时", "day": "天"}[unit]
                raise ScheduleError(
                    "INVALID_ARGS",
                    i18n.t(
                        f"间隔数值需在 {lo} 到 {hi} {unit_label}之间。",
                        f"Interval value must be between {lo} and {hi} ({unit}).",
                    ),
                )
            out["interval_unit"] = unit
            out["interval_value"] = val
            out["interval_minutes"] = val * factor
            if unit == "hour":
                out["hours"] = val
        else:
            try:
                hour = int(src.get("hour", (existing or {}).get("hour", 3)))
                minute = int(src.get("minute", (existing or {}).get("minute", 0)))
            except (TypeError, ValueError) as exc:
                raise ScheduleError(
                    "INVALID_ARGS",
                    i18n.t("时间格式无效。", "Invalid time value."),
                ) from exc
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ScheduleError(
                    "INVALID_ARGS",
                    i18n.t("时间需在 00:00 到 23:59 之间。", "Time must be between 00:00 and 23:59."),
                )
            out["hour"] = hour
            out["minute"] = minute
            if mode == "weekly":
                try:
                    weekday = int(src.get("weekday", (existing or {}).get("weekday", 0)))
                except (TypeError, ValueError) as exc:
                    raise ScheduleError(
                        "INVALID_ARGS",
                        i18n.t("星期选择无效。", "Invalid weekday."),
                    ) from exc
                if not (0 <= weekday <= 6):
                    raise ScheduleError(
                        "INVALID_ARGS",
                        i18n.t("星期需在 0（周一）到 6（周日）之间。", "Weekday must be between 0 and 6."),
                    )
                out["weekday"] = weekday
    else:
        try:
            gb = float(src.get("threshold_gb", (existing or {}).get("threshold_gb", 10)))
        except (TypeError, ValueError) as exc:
            raise ScheduleError(
                "INVALID_ARGS",
                i18n.t("剩余空间阈值必须为数字。", "Free-space threshold must be a number."),
            ) from exc
        gb = round(gb, 2)
        if gb <= 0 or gb > 100000:
            raise ScheduleError(
                "INVALID_ARGS",
                i18n.t("剩余空间阈值需大于 0 GB。", "Free-space threshold must be greater than 0 GB."),
            )
        out["threshold_gb"] = int(gb) if gb.is_integer() else gb
    return out


def rule_unique_key(rule: dict[str, Any]) -> tuple[Any, ...]:
    """计算（规范化路径, 规范化规则）二元唯一键。"""
    norm_root = os.path.normcase(normalize_root_path(str(rule.get("root") or "")))
    kind = str(rule.get("kind") or "time").strip().lower()
    if kind == "time":
        mode = str(rule.get("mode") or "daily").strip().lower()
        if mode == "interval":
            return (norm_root, "time", "interval", resolve_interval_minutes(rule))
        if mode == "weekly":
            return (
                norm_root,
                "time",
                "weekly",
                int(rule.get("weekday") or 0),
                int(rule.get("hour") or 0),
                int(rule.get("minute") or 0),
            )
        return (
            norm_root,
            "time",
            "daily",
            int(rule.get("hour") or 0),
            int(rule.get("minute") or 0),
        )
    gb = round(float(rule.get("threshold_gb") or 0), 2)
    return (norm_root, "free_below", gb)


def _load_unlocked(*, strict: bool = False) -> list[dict[str, Any]]:
    try:
        path = _schedules_path()
    except OSError as exc:
        if strict:
            raise ScheduleError(
                "STORAGE_READ_ERROR",
                i18n.t("无法访问定时任务存储目录，已中止写入以防覆盖原有规则。", "Cannot access schedule storage directory; write aborted."),
            ) from exc
        return []
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        items = data.get("rules") if isinstance(data, dict) else data
        if not isinstance(items, list):
            if strict:
                raise ScheduleError(
                    "STORAGE_READ_ERROR",
                    i18n.t("定时任务配置文件格式异常，已中止写入以防覆盖原有规则。", "Invalid schedules.json format; write aborted."),
                )
            return []
        out: list[dict[str, Any]] = []
        for it in items:
            if isinstance(it, dict):
                try:
                    out.append(normalize_rule_payload(it, existing=it))
                except ScheduleError:
                    continue
        return out
    except (OSError, ValueError) as exc:
        applog.warn(f"read schedules.json failed: {exc}")
        if strict:
            raise ScheduleError(
                "STORAGE_READ_ERROR",
                i18n.t("读取定时任务文件失败或文件已损坏，已中止写入以防覆盖原有规则。", "Failed to read schedules.json; write aborted to avoid overwriting existing rules."),
            ) from exc
        return []


def _save_unlocked(rules: list[dict[str, Any]]) -> None:
    path = _schedules_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    raw = json.dumps({"version": 1, "rules": rules}, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def list_rules() -> list[dict[str, Any]]:
    with _LOCK:
        return [dict(r) for r in _load_unlocked()]


def add_rule(raw: dict[str, Any]) -> dict[str, Any]:
    with _LOCK:
        rules = _load_unlocked(strict=True)
        item = normalize_rule_payload(raw)
        key = rule_unique_key(item)
        if any(rule_unique_key(r) == key for r in rules):
            raise DuplicateScheduleError()
        rules.append(item)
        _save_unlocked(rules)
        return dict(item)


def update_rule(rule_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    rid = str(rule_id or "").strip()
    with _LOCK:
        rules = _load_unlocked(strict=True)
        idx = next((i for i, r in enumerate(rules) if r.get("id") == rid), -1)
        if idx < 0:
            raise ScheduleError(
                "NOT_FOUND",
                i18n.t("找不到这条定时任务。", "Scheduled task not found."),
            )
        prev = rules[idx]
        updated = normalize_rule_payload(raw, existing=prev)
        # 规则发生变化时重置武装态，确保新阈值或新时间立即可触发
        if rule_unique_key(updated) != rule_unique_key(prev):
            updated["armed"] = True
            updated["last_trigger_key"] = ""
        key = rule_unique_key(updated)
        if any(i != idx and rule_unique_key(r) == key for i, r in enumerate(rules)):
            raise DuplicateScheduleError()
        rules[idx] = updated
        _save_unlocked(rules)
        return dict(updated)


def toggle_rule(rule_id: str, enabled: bool) -> dict[str, Any]:
    rid = str(rule_id or "").strip()
    with _LOCK:
        rules = _load_unlocked(strict=True)
        for r in rules:
            if r.get("id") == rid:
                r["enabled"] = bool(enabled)
                if r["enabled"] and r.get("kind") == "free_below":
                    r["armed"] = True
                _save_unlocked(rules)
                return dict(r)
        raise ScheduleError(
            "NOT_FOUND",
            i18n.t("找不到这条定时任务。", "Scheduled task not found."),
        )


def delete_rule(rule_id: str) -> bool:
    rid = str(rule_id or "").strip()
    with _LOCK:
        rules = _load_unlocked(strict=True)
        next_rules = [r for r in rules if r.get("id") != rid]
        if len(next_rules) == len(rules):
            return False
        _save_unlocked(next_rules)
        return True


def mark_rule_triggered(
    rule_id: str,
    *,
    triggered_at: float,
    trigger_key: str = "",
    armed: bool | None = None,
) -> None:
    rid = str(rule_id or "").strip()
    with _LOCK:
        try:
            rules = _load_unlocked(strict=True)
        except ScheduleError:
            return
        changed = False
        for r in rules:
            if r.get("id") == rid:
                r["last_triggered_at"] = float(triggered_at)
                if trigger_key:
                    r["last_trigger_key"] = str(trigger_key)
                if armed is not None:
                    r["armed"] = bool(armed)
                changed = True
                break
        if changed:
            _save_unlocked(rules)


def set_rule_armed(rule_id: str, armed: bool) -> None:
    rid = str(rule_id or "").strip()
    with _LOCK:
        try:
            rules = _load_unlocked(strict=True)
        except ScheduleError:
            return
        changed = False
        for r in rules:
            if r.get("id") == rid and bool(r.get("armed", True)) != bool(armed):
                r["armed"] = bool(armed)
                changed = True
                break
        if changed:
            _save_unlocked(rules)


def compute_rule_next_trigger(
    rule: dict[str, Any],
    *,
    now_dt: datetime.datetime | None = None,
) -> dict[str, Any] | None:
    """计算单条已启用 ``time`` 规则的下一次触发时刻与剩余秒数。

    已停用规则或非定时（如 ``free_below``）规则返回 ``None``。
    """
    if not isinstance(rule, dict) or not rule.get("enabled"):
        return None
    kind = str(rule.get("kind") or "time").strip().lower()
    if kind != "time":
        return None

    dt = now_dt or datetime.datetime.now()
    now_ts = dt.timestamp()
    minute_key = dt.strftime("%Y-%m-%d %H:%M")
    cur_min = dt.replace(second=0, microsecond=0)
    mode = str(rule.get("mode") or "daily").strip().lower()

    if mode == "interval":
        interval_secs = max(300, resolve_interval_minutes(rule) * 60)
        anchor = float(rule.get("last_triggered_at") or rule.get("created_at") or now_ts)
        next_ts = max(now_ts, anchor + interval_secs)
        cand = datetime.datetime.fromtimestamp(next_ts)
    elif mode == "weekly":
        wd = int(rule.get("weekday") or 0) % 7
        h = max(0, min(23, int(rule.get("hour") or 0)))
        m = max(0, min(59, int(rule.get("minute") or 0)))
        days_ahead = (wd - dt.weekday()) % 7
        cand = dt.replace(hour=h, minute=m, second=0, microsecond=0) + datetime.timedelta(
            days=days_ahead
        )
        if days_ahead == 0 and (
            cand < cur_min
            or (cand == cur_min and str(rule.get("last_trigger_key") or "") == minute_key)
        ):
            cand += datetime.timedelta(days=7)
        next_ts = cand.timestamp()
    else:
        # daily
        h = max(0, min(23, int(rule.get("hour") or 0)))
        m = max(0, min(59, int(rule.get("minute") or 0)))
        cand = dt.replace(hour=h, minute=m, second=0, microsecond=0)
        if cand < cur_min or (
            cand == cur_min and str(rule.get("last_trigger_key") or "") == minute_key
        ):
            cand += datetime.timedelta(days=1)
        next_ts = cand.timestamp()

    return {
        "mode": mode,
        "next_ts": float(next_ts),
        "next_dt": cand,
        "remaining_s": max(0.0, float(next_ts) - now_ts),
    }


def attach_next_trigger_to_rule(
    rule: dict[str, Any],
    *,
    now_dt: datetime.datetime | None = None,
) -> dict[str, Any]:
    """返回浅拷贝规则并在接口响应层附带 ``next_trigger_at`` 与 ``next_trigger_in_s``。"""
    out = dict(rule or {})
    info = compute_rule_next_trigger(out, now_dt=now_dt)
    if info is not None:
        out["next_trigger_at"] = round(float(info["next_ts"]), 3)
        out["next_trigger_in_s"] = max(0, int(round(float(info["remaining_s"]))))
    else:
        out["next_trigger_at"] = None
        out["next_trigger_in_s"] = None
    return out


def attach_next_trigger(
    rules: list[dict[str, Any]],
    *,
    now_dt: datetime.datetime | None = None,
) -> list[dict[str, Any]]:
    """批量为规则列表附带下一次触发时刻（不修改磁盘持久化字段）。"""
    dt = now_dt or datetime.datetime.now()
    return [attach_next_trigger_to_rule(r, now_dt=dt) for r in (rules or [])]


def compute_next_trigger_info(
    rules: list[dict[str, Any]] | None = None,
    *,
    now_dt: datetime.datetime | None = None,
) -> dict[str, Any] | None:
    """计算全部已启用自动扫描规则中最近一次会触发的任务信息。

    优先选出所有启用中的 ``time`` 规则里下次触发时间最早的一条；
    若没有启用的定时规则，则回落返回第一条启用的 ``free_below`` 空间监测规则；
    全部禁用或无规则时返回 ``None``。
    """
    items = list_rules() if rules is None else list(rules)
    if not items:
        return None
    dt = now_dt or datetime.datetime.now()

    best_time: dict[str, Any] | None = None
    first_space: dict[str, Any] | None = None

    for r in items:
        if not isinstance(r, dict) or not r.get("enabled"):
            continue
        kind = str(r.get("kind") or "time").strip().lower()
        root = str(r.get("root") or "").strip()
        if kind == "time":
            info = compute_rule_next_trigger(r, now_dt=dt)
            if info is None:
                continue
            next_ts = float(info["next_ts"])
            if best_time is None or next_ts < float(best_time["next_ts"]):
                best_time = {
                    "kind": "time",
                    "mode": info["mode"],
                    "root": root,
                    "next_ts": next_ts,
                    "next_dt": info["next_dt"],
                    "rule": dict(r),
                }
        elif kind == "free_below" and first_space is None:
            first_space = {
                "kind": "free_below",
                "root": root,
                "threshold_gb": r.get("threshold_gb"),
                "armed": bool(r.get("armed", True)),
                "rule": dict(r),
            }

    return best_time if best_time is not None else first_space
