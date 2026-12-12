"""计划任务触发历史持久化（schedule_history.json）与单调递增 run_id 分配。

特性：
- 持久化保存在应用数据目录下的 ``schedule_history.json``，按触发时间/编号倒序最多保留 200 条；
- 顶层持久化维护单调递增整数 ``next_run_id``（1, 2, 3, ...），清空历史后绝不回退，
  确保新快照的 ``schedule_run_id`` 永远不会与历史已存在快照冲突；
- 进程重启时可依据当前活跃运行集合自动纠偏因异常退出残留的 ``running`` 状态记录。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Any

from core import applog, i18n, store

_LOCK = threading.Lock()
_FILENAME = "schedule_history.json"
MAX_HISTORY_ITEMS = 200

_VALID_STATUSES = frozenset({"running", "ok", "cancelled", "error"})
_VALID_TRIGGER_TYPES = frozenset({"threshold", "interval", "daily", "weekly", "cron", "manual"})


def _history_path(*, create_dir: bool = False) -> str:
    """返回 ``schedule_history.json`` 绝对路径（默认只读解析不建目录）。"""
    base = store.app_data_dir() if create_dir else store.app_base_dir_path()
    return os.path.join(base, _FILENAME)


def normalize_trigger_type(
    trigger_type: str = "",
    *,
    trigger_kind: str = "",
    mode: str = "",
) -> str:
    """归一化计划任务触发类型：threshold / interval / daily / weekly / cron / manual。"""
    t = str(trigger_type or "").strip().lower()
    if t in _VALID_TRIGGER_TYPES:
        return t
    if t == "free_below":
        return "threshold"
    k = str(trigger_kind or "").strip().lower()
    m = str(mode or "").strip().lower()
    if k == "free_below":
        return "threshold"
    if k == "time" or t == "time":
        if m in ("interval", "daily", "weekly"):
            return m
        return "cron"
    if m in ("interval", "daily", "weekly"):
        return m
    return "manual"


def _fmt_gb_threshold(val: Any) -> str:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "?"
    if num.is_integer():
        return str(int(num))
    return f"{round(num, 2):g}"


def format_trigger_detail(
    rule: dict[str, Any] | None = None,
    *,
    trigger_kind: str = "",
    free_bytes: int | None = None,
    threshold_gb: float | int | None = None,
) -> str:
    """根据触发规则与实时参数生成清晰、克制的本地化触发原因描述。"""
    r = rule if isinstance(rule, dict) else {}
    kind = str(trigger_kind or r.get("kind") or "").strip().lower()
    if kind == "free_below":
        thr = threshold_gb if threshold_gb is not None else r.get("threshold_gb")
        thr_txt = _fmt_gb_threshold(thr)
        if free_bytes is not None and int(free_bytes) >= 0:
            free_gb = int(free_bytes) / float(1024**3)
            return i18n.t(
                f"剩余空间 {free_gb:.2f} GB < 阈值 {thr_txt} GB",
                f"Free space {free_gb:.2f} GB < threshold {thr_txt} GB",
            )
        return i18n.t(
            f"剩余空间低于阈值 {thr_txt} GB",
            f"Free space below {thr_txt} GB",
        )
    if kind == "time":
        mode = str(r.get("mode") or "").strip().lower()
        if mode == "interval":
            unit = str(r.get("interval_unit") or "hour").strip().lower()
            raw_val = r.get("interval_value")
            if raw_val is None:
                raw_val = r.get("hours") or 6
                unit = "hour"
            try:
                val = max(1, int(raw_val))
            except (TypeError, ValueError):
                val = 6
            unit_zh = {"minute": "分钟", "hour": "小时", "day": "天"}.get(unit, "小时")
            unit_en = {
                "minute": "minute" if val == 1 else "minutes",
                "hour": "hour" if val == 1 else "hours",
                "day": "day" if val == 1 else "days",
            }.get(unit, "hours")
            return i18n.t(f"每隔 {val} {unit_zh}定时扫描", f"Every {val} {unit_en}")
        if mode == "daily":
            hh = max(0, min(23, int(r.get("hour") or 0)))
            mm = max(0, min(59, int(r.get("minute") or 0)))
            return i18n.t(f"每天 {hh:02d}:{mm:02d} 定时扫描", f"Daily at {hh:02d}:{mm:02d}")
        if mode == "weekly":
            wd = int(r.get("weekday") or 0) % 7
            hh = max(0, min(23, int(r.get("hour") or 0)))
            mm = max(0, min(59, int(r.get("minute") or 0)))
            wd_zh = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[wd]
            wd_en = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[wd]
            return i18n.t(
                f"每{wd_zh} {hh:02d}:{mm:02d} 定时扫描",
                f"Weekly {wd_en} at {hh:02d}:{mm:02d}",
            )
        return i18n.t("定时自动扫描", "Scheduled scan")
    return i18n.t("自动扫描任务", "Scheduled scan")


def _sanitize_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    try:
        run_id = int(raw.get("run_id") or 0)
    except (TypeError, ValueError):
        return None
    if run_id <= 0:
        return None
    status = str(raw.get("status") or "error").strip().lower()
    if status not in _VALID_STATUSES:
        status = "error"
    detail = str(raw.get("trigger_detail") or raw.get("reason") or "").strip()
    trig_kind = str(raw.get("trigger_kind") or "").strip()
    trig_type = normalize_trigger_type(
        str(raw.get("trigger_type") or ""),
        trigger_kind=trig_kind,
    )
    try:
        started_at = float(raw.get("started_at") or 0.0)
    except (TypeError, ValueError):
        started_at = 0.0
    raw_fin = raw.get("finished_at")
    finished_at: float | None
    if raw_fin is None or raw_fin == "":
        finished_at = None
    else:
        try:
            finished_at = float(raw_fin)
        except (TypeError, ValueError):
            finished_at = None
    raw_el = raw.get("elapsed_s")
    elapsed_s: float | None
    if raw_el is None or raw_el == "":
        elapsed_s = None
    else:
        try:
            elapsed_s = round(max(0.0, float(raw_el)), 2)
        except (TypeError, ValueError):
            elapsed_s = None
    return {
        "run_id": run_id,
        "task_id": str(raw.get("task_id") or "").strip(),
        "path": str(raw.get("path") or "").strip(),
        "trigger_type": trig_type,
        "trigger_kind": trig_kind,
        "trigger_detail": detail,
        "reason": detail,
        "started_at": round(started_at, 3),
        "finished_at": round(finished_at, 3) if finished_at is not None else None,
        "elapsed_s": elapsed_s,
        "status": status,
        "snapshot_path": str(raw.get("snapshot_path") or "").strip(),
        "error": str(raw.get("error") or "").strip(),
    }


def _load_unlocked() -> tuple[int, list[dict[str, Any]]]:
    try:
        path = _history_path(create_dir=False)
    except OSError:
        return 1, []
    if not os.path.isfile(path):
        return 1, []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        applog.warn(f"read schedule_history.json failed: {exc}")
        return 1, []
    if not isinstance(data, dict):
        return 1, []
    raw_items = data.get("items")
    items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        seen_ids: set[int] = set()
        for raw in raw_items:
            item = _sanitize_item(raw)
            if item is None or item["run_id"] in seen_ids:
                continue
            seen_ids.add(item["run_id"])
            items.append(item)
    items.sort(key=lambda it: (int(it["run_id"]), float(it["started_at"])), reverse=True)
    items = items[:MAX_HISTORY_ITEMS]
    max_id = max((int(it["run_id"]) for it in items), default=0)
    try:
        stored_next = int(data.get("next_run_id") or 1)
    except (TypeError, ValueError):
        stored_next = 1
    next_run_id = max(1, stored_next, max_id + 1)
    return next_run_id, items


def _save_unlocked(next_run_id: int, items: list[dict[str, Any]]) -> None:
    path = _history_path(create_dir=True)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    trimmed = list(items)[:MAX_HISTORY_ITEMS]
    max_id = max((int(it.get("run_id") or 0) for it in trimmed), default=0)
    safe_next = max(1, int(next_run_id or 1), max_id + 1)
    payload = {
        "version": 1,
        "next_run_id": safe_next,
        "items": trimmed,
    }
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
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


def peek_next_run_id() -> int:
    """只读查看下一个将分配的递增 run_id（不写盘）。"""
    with _LOCK:
        nxt, _items = _load_unlocked()
        return nxt


def start_run(
    *,
    task_id: str,
    path: str,
    trigger_type: str = "",
    trigger_kind: str = "",
    mode: str = "",
    trigger_detail: str = "",
    started_at: float | None = None,
) -> dict[str, Any]:
    """分配全新单调递增 run_id，并将 running 记录持久化写入头部。"""
    ts = float(started_at if started_at is not None else time.time())
    norm_type = normalize_trigger_type(trigger_type, trigger_kind=trigger_kind, mode=mode)
    detail = str(trigger_detail or "").strip()
    with _LOCK:
        next_run_id, items = _load_unlocked()
        max_id = max((int(it["run_id"]) for it in items), default=0)
        run_id = max(1, next_run_id, max_id + 1)
        entry: dict[str, Any] = {
            "run_id": run_id,
            "task_id": str(task_id or "").strip(),
            "path": str(path or "").strip(),
            "trigger_type": norm_type,
            "trigger_kind": str(trigger_kind or "").strip(),
            "trigger_detail": detail,
            "reason": detail,
            "started_at": round(ts, 3),
            "finished_at": None,
            "elapsed_s": None,
            "status": "running",
            "snapshot_path": "",
            "error": "",
        }
        items.insert(0, entry)
        items = items[:MAX_HISTORY_ITEMS]
        try:
            _save_unlocked(run_id + 1, items)
        except OSError as exc:
            applog.warn(f"persist schedule_history start_run failed: {exc}")
        return dict(entry)


def finish_run(
    run_id: int,
    *,
    status: str,
    finished_at: float | None = None,
    elapsed_s: float | None = None,
    snapshot_path: str = "",
    error: str = "",
) -> dict[str, Any] | None:
    """更新指定 run_id 的终态并持久化；若记录已被用户清空则返回 None 且绝不回退 next_run_id。"""
    rid = int(run_id or 0)
    if rid <= 0:
        return None
    final_status = str(status or "error").strip().lower()
    if final_status not in ("ok", "cancelled", "error"):
        final_status = "error"
    fin_ts = float(finished_at if finished_at is not None else time.time())
    with _LOCK:
        next_run_id, items = _load_unlocked()
        target: dict[str, Any] | None = None
        for it in items:
            if int(it.get("run_id") or 0) == rid:
                target = it
                break
        if target is None:
            return None
        started = float(target.get("started_at") or fin_ts)
        el = float(elapsed_s) if elapsed_s is not None else max(0.0, fin_ts - started)
        target["status"] = final_status
        target["finished_at"] = round(fin_ts, 3)
        target["elapsed_s"] = round(max(0.0, el), 2)
        target["snapshot_path"] = str(snapshot_path or "").strip()
        target["error"] = str(error or "").strip()
        try:
            _save_unlocked(next_run_id, items)
        except OSError as exc:
            applog.warn(f"persist schedule_history finish_run failed: {exc}")
        return dict(target)


def _reconcile_stale_unlocked(
    next_run_id: int,
    items: list[dict[str, Any]],
    active_run_ids: set[int],
) -> int:
    now_ts = time.time()
    fixed = 0
    for it in items:
        if it.get("status") == "running" and int(it.get("run_id") or 0) not in active_run_ids:
            started = float(it.get("started_at") or now_ts)
            it["status"] = "cancelled"
            it["finished_at"] = round(now_ts, 3)
            it["elapsed_s"] = round(max(0.0, now_ts - started), 2)
            if not it.get("error"):
                it["error"] = i18n.t("任务因程序中断而中止", "Interrupted by process exit")
            fixed += 1
    if fixed > 0:
        try:
            _save_unlocked(next_run_id, items)
        except OSError as exc:
            applog.warn(f"persist schedule_history reconcile failed: {exc}")
    return fixed


def reconcile_stale_running(active_run_ids: set[int] | None = None) -> int:
    """将磁盘中残留但已不在当前进程运行的 ``running`` 记录安全收口为 ``cancelled``。"""
    active = set(active_run_ids or ())
    with _LOCK:
        next_run_id, items = _load_unlocked()
        return _reconcile_stale_unlocked(next_run_id, items, active)


def _enrich_item_for_view(it: dict[str, Any], now_ts: float) -> dict[str, Any]:
    out = dict(it)
    snap_path = str(out.get("snapshot_path") or "").strip()
    out["snapshot_exists"] = bool(snap_path and os.path.isfile(snap_path))
    if out.get("status") == "running" and out.get("elapsed_s") is None:
        started = float(out.get("started_at") or now_ts)
        out["elapsed_s"] = round(max(0.0, now_ts - started), 2)
    return out


def list_history(
    limit: int = 100,
    *,
    active_run_ids: set[int] | None = None,
) -> dict[str, Any]:
    """查询触发历史（按时间/run_id 倒序），动态补齐 ``snapshot_exists``。"""
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = 100
    lim = max(1, min(lim, MAX_HISTORY_ITEMS))
    with _LOCK:
        next_run_id, items = _load_unlocked()
        if active_run_ids is not None:
            _reconcile_stale_unlocked(next_run_id, items, set(active_run_ids))
        now_ts = time.time()
        view = [_enrich_item_for_view(it, now_ts) for it in items[:lim]]
        return {
            "items": view,
            "total": len(items),
            "next_run_id": next_run_id,
        }


def clear_history() -> dict[str, Any]:
    """清空所有触发历史条目，但严格保留持久化递增 ``next_run_id`` 绝不回退。"""
    with _LOCK:
        next_run_id, items = _load_unlocked()
        cleared = len(items)
        max_id = max((int(it.get("run_id") or 0) for it in items), default=0)
        preserved_next = max(1, next_run_id, max_id + 1)
        try:
            _save_unlocked(preserved_next, [])
        except OSError as exc:
            applog.warn(f"persist schedule_history clear failed: {exc}")
            raise
        return {
            "cleared": cleared,
            "next_run_id": preserved_next,
            "items": [],
        }
