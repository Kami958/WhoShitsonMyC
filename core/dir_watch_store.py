"""目录监控规则与增长事件历史持久化（dir_watch.json / dir_watch_events.json）。

职责：
- 规则校验（路径有效、禁止盘符/共享根、去重）与原子持久化；
- 超阈值增长事件记录持久化（默认保留最新 500 条，不限制保留天数），支持按目录、时间、写入程序筛选及按条件清理；
- 线程安全（模块级互斥锁），供后台监控引擎与 HTTP 接口并发读写。
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import threading
import time
import uuid
from typing import Any

from core import applog, i18n, store

_LOCK = threading.Lock()
_RULES_FILENAME = "dir_watch.json"
_EVENTS_FILENAME = "dir_watch_events.json"

DEFAULT_THRESHOLD_MB = 50
MIN_THRESHOLD_MB = 1
MAX_THRESHOLD_MB = 102400
# 不限制同时监控的目录数量
MAX_WATCH_RULES: int | None = None
MAX_NOTE_LEN = 120
# 增长记录保留最新 500 条，不限制保留天数
MAX_EVENTS = 500
MAX_EVENT_AGE_DAYS: int | None = None
MAX_TOP_FILES = 5
MAX_EVENT_PROCESSES = 8
UNKNOWN_PROCESS_FILTER = "__unknown__"
CLEAR_MODES = frozenset({"all", "older_than_days", "date_range", "keep_latest"})


class DirWatchError(Exception):
    """目录监控规则校验或存储错误。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _rules_path() -> str:
    return os.path.join(store.app_data_dir(), _RULES_FILENAME)


def _events_path() -> str:
    return os.path.join(store.app_data_dir(), _EVENTS_FILENAME)


def _is_drive_or_share_root(path: str) -> bool:
    """判断路径是否为磁盘根目录（如 ``C:\\``）或 UNC 共享根目录（如 ``\\\\host\\share``）。"""
    p = os.path.abspath(path)
    drive, tail = os.path.splitdrive(p)
    if drive:
        # 普通盘符根 C:\ 或 UNC 共享根 \\server\share\
        return not tail or tail in ("\\", "/")
    # POSIX 根
    return p == "/"


def normalize_watch_path(raw_path: str, *, require_exists: bool = True) -> str:
    """规范化监控目录路径并校验合法性。"""
    text = str(raw_path or "").strip()
    if not text:
        raise DirWatchError(
            "INVALID_PATH",
            i18n.t("请选择需要监控的目录。", "Please choose a directory to monitor."),
        )
    if "\x00" in text:
        raise DirWatchError(
            "INVALID_PATH",
            i18n.t("目录路径包含非法字符。", "The directory path contains invalid characters."),
        )
    abspath = os.path.abspath(text)
    if _is_drive_or_share_root(abspath):
        raise DirWatchError(
            "DRIVE_ROOT_FORBIDDEN",
            i18n.t(
                "不支持直接监控整个盘符根目录，请选择具体的子目录。",
                "Monitoring an entire drive root is not supported. Please choose a specific subfolder.",
            ),
        )
    norm = abspath.rstrip("\\/")
    if require_exists and not os.path.isdir(norm):
        raise DirWatchError(
            "PATH_NOT_FOUND",
            i18n.t(
                f"目录不存在或无法访问：{norm}",
                f"Directory does not exist or cannot be accessed: {norm}",
            ),
        )
    return norm


def _parse_threshold_mb(raw: Any, default: int = DEFAULT_THRESHOLD_MB) -> int:
    if raw is None or raw == "":
        return int(default)
    if isinstance(raw, bool):
        raise DirWatchError(
            "INVALID_THRESHOLD",
            i18n.t(
                f"增长阈值需为 {MIN_THRESHOLD_MB} 到 {MAX_THRESHOLD_MB} MB 之间的整数。",
                f"Threshold must be an integer between {MIN_THRESHOLD_MB} and {MAX_THRESHOLD_MB} MB.",
            ),
        )
    try:
        fval = float(raw)
        if not math.isfinite(fval):
            raise ValueError("non-finite")
        val = int(round(fval))
    except (TypeError, ValueError, OverflowError) as exc:
        raise DirWatchError(
            "INVALID_THRESHOLD",
            i18n.t(
                f"增长阈值需为 {MIN_THRESHOLD_MB} 到 {MAX_THRESHOLD_MB} MB 之间的整数。",
                f"Threshold must be an integer between {MIN_THRESHOLD_MB} and {MAX_THRESHOLD_MB} MB.",
            ),
        ) from exc
    if val < MIN_THRESHOLD_MB or val > MAX_THRESHOLD_MB:
        raise DirWatchError(
            "INVALID_THRESHOLD",
            i18n.t(
                f"增长阈值需在 {MIN_THRESHOLD_MB} 到 {MAX_THRESHOLD_MB} MB 之间。",
                f"Threshold must be between {MIN_THRESHOLD_MB} and {MAX_THRESHOLD_MB} MB.",
            ),
        )
    return val


def _safe_int(raw: Any, default: int = 0) -> int:
    try:
        fval = float(raw)
        if not math.isfinite(fval):
            return default
        return int(fval)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(raw: Any, default: float = 0.0) -> float:
    try:
        fval = float(raw)
        return fval if math.isfinite(fval) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _parse_bool(raw: Any, default: bool) -> bool:
    if raw is None:
        return bool(default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return bool(default)


def _clean_note(raw: Any) -> str:
    text = str(raw or "").strip().replace("\r", " ").replace("\n", " ")
    return text[:MAX_NOTE_LEN]


def _atomic_write_json(path: str, data: Any) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _load_json_list(path: str, *, raise_on_corrupt: bool = False) -> list[dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        applog.warn(f"dir_watch_store load failed ({os.path.basename(path)}): {exc}")
        if raise_on_corrupt:
            raise DirWatchError(
                "CORRUPT_STORE",
                i18n.t(
                    "监控规则配置文件损坏，已停止写入以避免覆盖原数据。",
                    "The watch rules config file is corrupted; saving was aborted to avoid overwriting it.",
                ),
            ) from exc
        return []
    if isinstance(raw, dict):
        items = raw.get("items") or raw.get("rules") or raw.get("events") or []
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    return [dict(x) for x in items if isinstance(x, dict)]


def _sanitize_rule(raw: dict[str, Any]) -> dict[str, Any] | None:
    rid = str(raw.get("id") or "").strip()
    path = str(raw.get("path") or "").strip()
    if not rid or not path:
        return None
    try:
        norm = normalize_watch_path(path, require_exists=False)
    except DirWatchError:
        return None
    try:
        threshold_mb = _parse_threshold_mb(raw.get("threshold_mb"), DEFAULT_THRESHOLD_MB)
    except DirWatchError:
        threshold_mb = DEFAULT_THRESHOLD_MB
    try:
        created_at = float(raw.get("created_at") or time.time())
    except (TypeError, ValueError):
        created_at = time.time()
    return {
        "id": rid,
        "path": norm,
        "enabled": _parse_bool(raw.get("enabled"), True),
        "threshold_mb": threshold_mb,
        "notify": _parse_bool(raw.get("notify"), True),
        "note": _clean_note(raw.get("note")),
        "created_at": created_at,
    }


def _load_rules_locked(*, raise_on_corrupt: bool = False) -> list[dict[str, Any]]:
    raw_list = _load_json_list(_rules_path(), raise_on_corrupt=raise_on_corrupt)
    out: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    seen_ids: set[str] = set()
    for item in raw_list:
        clean = _sanitize_rule(item)
        if clean is None:
            continue
        pkey = os.path.normcase(clean["path"])
        if pkey in seen_paths or clean["id"] in seen_ids:
            continue
        seen_paths.add(pkey)
        seen_ids.add(clean["id"])
        out.append(clean)
    return out


def _save_rules_locked(rules: list[dict[str, Any]]) -> None:
    _atomic_write_json(_rules_path(), {"version": 1, "rules": rules})


def list_rules() -> list[dict[str, Any]]:
    """返回全部目录监控规则副本。"""
    with _LOCK:
        return [dict(r) for r in _load_rules_locked()]


def add_rule(
    raw: dict[str, Any],
    *,
    require_exists: bool = True,
) -> dict[str, Any]:
    """新增一条监控目录规则并持久化。"""
    if not isinstance(raw, dict):
        raise DirWatchError(
            "INVALID_ARGS",
            i18n.t("参数格式无效。", "Invalid parameters."),
        )
    norm_path = normalize_watch_path(raw.get("path") or "", require_exists=require_exists)
    threshold_mb = _parse_threshold_mb(raw.get("threshold_mb"), DEFAULT_THRESHOLD_MB)
    enabled = _parse_bool(raw.get("enabled"), True)
    notify = _parse_bool(raw.get("notify"), True)
    note = _clean_note(raw.get("note"))

    with _LOCK:
        rules = _load_rules_locked(raise_on_corrupt=True)
        target_key = os.path.normcase(norm_path)
        for existing in rules:
            if os.path.normcase(existing["path"]) == target_key:
                raise DirWatchError(
                    "DUPLICATE_WATCH",
                    i18n.t(
                        "该目录已在监控列表中，请直接编辑现有规则。",
                        "This directory is already being monitored. Please edit the existing rule.",
                    ),
                )
        rule = {
            "id": uuid.uuid4().hex[:12],
            "path": norm_path,
            "enabled": enabled,
            "threshold_mb": threshold_mb,
            "notify": notify,
            "note": note,
            "created_at": time.time(),
        }
        rules.append(rule)
        _save_rules_locked(rules)
        return dict(rule)


def update_rule(
    rule_id: str,
    patch: dict[str, Any],
    *,
    require_exists: bool = True,
) -> dict[str, Any]:
    """编辑已有监控规则（支持改路径、阈值、通知开关、备注、启停）。"""
    rid = str(rule_id or "").strip()
    if not rid or not isinstance(patch, dict):
        raise DirWatchError(
            "INVALID_ARGS",
            i18n.t("规则标识无效。", "Invalid rule id."),
        )
    with _LOCK:
        rules = _load_rules_locked(raise_on_corrupt=True)
        idx = next((i for i, r in enumerate(rules) if r["id"] == rid), -1)
        if idx < 0:
            raise DirWatchError(
                "NOT_FOUND",
                i18n.t("未找到对应的监控目录规则。", "Watch rule not found."),
            )
        cur = dict(rules[idx])
        if "path" in patch and patch.get("path") is not None:
            raw_new = str(patch.get("path") or "").strip()
            same_as_cur = False
            try:
                norm_check = normalize_watch_path(raw_new, require_exists=False)
                same_as_cur = os.path.normcase(norm_check) == os.path.normcase(cur["path"])
            except DirWatchError:
                same_as_cur = False
            new_path = normalize_watch_path(
                raw_new,
                require_exists=(require_exists and not same_as_cur),
            )
            new_key = os.path.normcase(new_path)
            for j, other in enumerate(rules):
                if j != idx and os.path.normcase(other["path"]) == new_key:
                    raise DirWatchError(
                        "DUPLICATE_WATCH",
                        i18n.t(
                            "目标目录已在监控列表中。",
                            "The target directory is already monitored.",
                        ),
                    )
            cur["path"] = new_path
        if "threshold_mb" in patch:
            cur["threshold_mb"] = _parse_threshold_mb(
                patch.get("threshold_mb"), cur["threshold_mb"]
            )
        if "enabled" in patch:
            cur["enabled"] = _parse_bool(patch.get("enabled"), cur["enabled"])
        if "notify" in patch:
            cur["notify"] = _parse_bool(patch.get("notify"), cur["notify"])
        if "note" in patch:
            cur["note"] = _clean_note(patch.get("note"))
        rules[idx] = cur
        _save_rules_locked(rules)
        return dict(cur)


def toggle_rule(rule_id: str, enabled: bool) -> dict[str, Any]:
    """启用或暂停指定监控规则。"""
    return update_rule(rule_id, {"enabled": bool(enabled)}, require_exists=False)


def delete_rule(rule_id: str) -> bool:
    """删除指定监控规则；找到并删除返回 True。"""
    rid = str(rule_id or "").strip()
    if not rid:
        return False
    with _LOCK:
        rules = _load_rules_locked(raise_on_corrupt=True)
        kept = [r for r in rules if r["id"] != rid]
        if len(kept) == len(rules):
            return False
        _save_rules_locked(kept)
        return True


def _sanitize_event(raw: dict[str, Any]) -> dict[str, Any] | None:
    eid = str(raw.get("id") or "").strip() or uuid.uuid4().hex[:12]
    watch_path = str(raw.get("watch_path") or "").strip()
    if not watch_path:
        return None
    ts = _safe_float(raw.get("timestamp"), time.time()) or time.time()
    top_files_in = raw.get("top_files") if isinstance(raw.get("top_files"), list) else []
    top_files: list[dict[str, Any]] = []
    for item in top_files_in[:MAX_TOP_FILES]:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("rel") or "").strip()
        if not rel:
            continue
        top_files.append(
            {
                "rel": rel,
                "delta": max(0, _safe_int(item.get("delta"), 0)),
            }
        )
    procs_in = raw.get("processes") if isinstance(raw.get("processes"), list) else []
    procs: list[dict[str, Any]] = []
    for item in procs_in[:MAX_EVENT_PROCESSES]:
        if not isinstance(item, dict):
            continue
        conf = str(item.get("confidence") or "inferred").strip().lower()
        if conf not in ("exact", "active", "inferred"):
            conf = "inferred"
        procs.append(
            {
                "pid": max(0, _safe_int(item.get("pid"), 0)),
                "name": str(item.get("name") or "").strip() or "unknown",
                "exe": str(item.get("exe") or "").strip(),
                "confidence": conf,
                "bytes": max(0, _safe_int(item.get("bytes"), 0)),
                "hits": max(0, _safe_int(item.get("hits"), 0)),
            }
        )
    mode = str(raw.get("mode") or "basic").strip().lower()
    if mode not in ("etw", "basic"):
        mode = "basic"
    return {
        "id": eid,
        "rule_id": str(raw.get("rule_id") or "").strip(),
        "watch_path": watch_path,
        "timestamp": ts,
        "net_bytes": max(0, _safe_int(raw.get("net_bytes"), 0)),
        "written_bytes": max(0, _safe_int(raw.get("written_bytes"), 0)),
        "file_count": max(0, _safe_int(raw.get("file_count"), 0)),
        "overflowed": bool(raw.get("overflowed")),
        "top_files": top_files,
        "mode": mode,
        "processes": procs,
    }


def _prune_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按发生时间倒序排列并保留最新 ``MAX_EVENTS`` 条（不做任何天数淘汰）。"""
    ordered = list(events)
    ordered.sort(key=lambda e: float(e.get("timestamp") or 0.0), reverse=True)
    return ordered[:MAX_EVENTS]


def _load_events_locked() -> list[dict[str, Any]]:
    raw_list = _load_json_list(_events_path())
    cleaned = []
    for item in raw_list:
        ev = _sanitize_event(item)
        if ev is not None:
            cleaned.append(ev)
    return _prune_events(cleaned)


def _save_events_locked(events: list[dict[str, Any]]) -> None:
    _atomic_write_json(_events_path(), {"version": 1, "events": events})


def _format_local_ts(ts: float) -> str:
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""


def _event_matches_filters(
    ev: dict[str, Any],
    *,
    rule_id: str = "",
    process: str = "",
    since_ts: float | None = None,
    until_ts: float | None = None,
    time_query: str = "",
) -> bool:
    if rule_id and ev.get("rule_id") != rule_id:
        return False
    ts = float(ev.get("timestamp") or 0.0)
    if since_ts is not None and ts < since_ts:
        return False
    if until_ts is not None and ts > until_ts:
        return False
    if time_query:
        ts_text = _format_local_ts(ts)
        if time_query not in ts_text.lower():
            return False
    if process:
        procs = ev.get("processes") if isinstance(ev.get("processes"), list) else []
        if process == UNKNOWN_PROCESS_FILTER:
            if procs:
                return False
        else:
            proc_low = process.lower()
            if not any(
                str((p or {}).get("name") or "").strip().lower() == proc_low
                for p in procs
                if isinstance(p, dict)
            ):
                return False
    return True


def _collect_process_options(events: list[dict[str, Any]]) -> tuple[list[str], bool]:
    """提取历史记录中出现过的全部写入程序名称（去重保大小写）及是否含未捕获进程记录。"""
    seen_low: dict[str, str] = {}
    has_unknown = False
    for ev in events:
        procs = ev.get("processes") if isinstance(ev.get("processes"), list) else []
        if not procs:
            has_unknown = True
            continue
        for p in procs:
            if not isinstance(p, dict):
                continue
            name = str(p.get("name") or "").strip()
            if not name:
                continue
            low = name.lower()
            if low not in seen_low:
                seen_low[low] = name
    names = sorted(seen_low.values(), key=lambda s: s.lower())
    return names, has_unknown


def append_event(
    event: dict[str, Any],
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """追加一条增长记录并按最新 ``MAX_EVENTS`` 条滚动保留（不限制天数）。"""
    _ = now_ts
    clean = _sanitize_event(event)
    if clean is None:
        raise DirWatchError("INVALID_EVENT", "Invalid watch event payload.")
    with _LOCK:
        events = _load_events_locked()
        events.insert(0, clean)
        events = _prune_events(events)
        _save_events_locked(events)
        return dict(clean)


def query_events(
    *,
    rule_id: str | None = None,
    process: str | None = None,
    since_ts: float | None = None,
    until_ts: float | None = None,
    time_query: str | None = None,
    limit: int | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """查询历史增长记录并返回总数及写入程序筛选选项（最新在前，默认不截断）。"""
    _ = now_ts
    rid = str(rule_id or "").strip()
    proc = str(process or "").strip()
    tq = str(time_query or "").strip().lower()
    since_val = _safe_float(since_ts, -1.0) if since_ts not in (None, "") else None
    if since_val is not None and since_val <= 0.0:
        since_val = None
    until_val = _safe_float(until_ts, -1.0) if until_ts not in (None, "") else None
    if until_val is not None and until_val <= 0.0:
        until_val = None
    lim: int | None = None
    if limit not in (None, ""):
        parsed_lim = _safe_int(limit, 0)
        if parsed_lim > 0:
            lim = parsed_lim

    with _LOCK:
        all_events = _load_events_locked()
        total_count = len(all_events)
        scope_events = [e for e in all_events if not rid or e.get("rule_id") == rid]
        proc_options, has_unknown = _collect_process_options(scope_events)
        matched = [
            e
            for e in scope_events
            if _event_matches_filters(
                e,
                rule_id="",
                process=proc,
                since_ts=since_val,
                until_ts=until_val,
                time_query=tq,
            )
        ]
        out = matched[:lim] if lim is not None else matched
        return {
            "events": [dict(e) for e in out],
            "count": len(out),
            "matched_count": len(matched),
            "total_count": total_count,
            "process_options": proc_options,
            "has_unknown_process": has_unknown,
        }


def list_events(
    *,
    rule_id: str | None = None,
    process: str | None = None,
    since_ts: float | None = None,
    until_ts: float | None = None,
    time_query: str | None = None,
    limit: int | None = None,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """查询历史增长记录（最新在前，默认全量返回无上限）。"""
    return query_events(
        rule_id=rule_id,
        process=process,
        since_ts=since_ts,
        until_ts=until_ts,
        time_query=time_query,
        limit=limit,
        now_ts=now_ts,
    )["events"]


_STRICT_INT_RE = re.compile(r"^[+-]?\d+$")


def _parse_strict_int(raw: Any, *, min_val: int, max_val: int, err_msg: str) -> int:
    if raw is None or raw == "" or isinstance(raw, bool):
        raise DirWatchError("INVALID_ARGS", err_msg)
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise DirWatchError("INVALID_ARGS", err_msg)
        val = int(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not _STRICT_INT_RE.fullmatch(s):
            raise DirWatchError("INVALID_ARGS", err_msg)
        val = int(s)
    else:
        raise DirWatchError("INVALID_ARGS", err_msg)
    if val < min_val or val > max_val:
        raise DirWatchError("INVALID_ARGS", err_msg)
    return val


def prune_events_by_policy(
    *,
    rule_id: str | None = None,
    mode: str = "all",
    days: Any = None,
    since_ts: Any = None,
    until_ts: Any = None,
    keep_count: Any = None,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """按组合条件清理或预览清理增长记录。

    支持策略（均可叠加 ``rule_id`` 限定到单个目录，不传则作用于全部目录）：
    - ``all``: 清空作用范围内全部记录；
    - ``older_than_days``: 删除早于 ``days`` 天前的记录；
    - ``date_range``: 删除时间戳落在 ``[since_ts, until_ts]`` 区间内的记录；
    - ``keep_latest``: 按时间倒序保留最新 ``keep_count`` 条，删除更早的记录。
    """
    rid = str(rule_id or "").strip()
    m = str(mode or "all").strip().lower()
    if m not in CLEAR_MODES:
        raise DirWatchError(
            "INVALID_ARGS",
            i18n.t("不支持的清理方式。", "Unsupported cleanup mode."),
        )

    now = time.time() if now_ts is None else float(now_ts)
    cutoff_ts: float | None = None
    range_since: float | None = None
    range_until: float | None = None
    keep_n: int | None = None

    if m == "older_than_days":
        d_val = _parse_strict_int(
            days,
            min_val=1,
            max_val=36500,
            err_msg=i18n.t("天数需为 1 到 36500 之间的整数。", "Days must be an integer between 1 and 36500."),
        )
        cutoff_ts = now - d_val * 86400.0
    elif m == "date_range":
        if since_ts not in (None, ""):
            if isinstance(since_ts, bool):
                raise DirWatchError("INVALID_ARGS", i18n.t("开始时间格式无效。", "Invalid start time."))
            val = _safe_float(since_ts, -1.0)
            if val <= 0.0:
                raise DirWatchError("INVALID_ARGS", i18n.t("开始时间格式无效。", "Invalid start time."))
            range_since = val
        if until_ts not in (None, ""):
            if isinstance(until_ts, bool):
                raise DirWatchError("INVALID_ARGS", i18n.t("结束时间格式无效。", "Invalid end time."))
            val = _safe_float(until_ts, -1.0)
            if val <= 0.0:
                raise DirWatchError("INVALID_ARGS", i18n.t("结束时间格式无效。", "Invalid end time."))
            range_until = val
        if range_since is None and range_until is None:
            raise DirWatchError(
                "INVALID_ARGS",
                i18n.t("请至少指定开始日期或结束日期。", "Please specify at least a start date or an end date."),
            )
        if range_since is not None and range_until is not None and range_since > range_until:
            range_since, range_until = range_until, range_since
    elif m == "keep_latest":
        keep_n = _parse_strict_int(
            keep_count,
            min_val=0,
            max_val=MAX_EVENTS,
            err_msg=i18n.t(
                f"保留条数需为 0 到 {MAX_EVENTS} 之间的整数。",
                f"Keep count must be an integer between 0 and {MAX_EVENTS}.",
            ),
        )

    with _LOCK:
        events = _load_events_locked()
        kept: list[dict[str, Any]] = []
        removed_ids: list[str] = []
        scope_seen = 0

        for ev in events:
            in_scope = (not rid) or (ev.get("rule_id") == rid)
            if not in_scope:
                kept.append(ev)
                continue
            scope_seen += 1
            ts = float(ev.get("timestamp") or 0.0)
            should_remove = False
            if m == "all":
                should_remove = True
            elif m == "older_than_days":
                should_remove = cutoff_ts is not None and ts < cutoff_ts
            elif m == "date_range":
                after_start = range_since is None or ts >= range_since
                before_end = range_until is None or ts <= range_until
                should_remove = after_start and before_end
            elif m == "keep_latest":
                should_remove = keep_n is not None and scope_seen > keep_n

            if should_remove:
                removed_ids.append(str(ev.get("id") or ""))
            else:
                kept.append(ev)

        removed = len(removed_ids)
        if not dry_run and (removed > 0 or (m == "all" and not rid and os.path.isfile(_events_path()))):
            _save_events_locked(kept)

        return {
            "mode": m,
            "rule_id": rid,
            "dry_run": bool(dry_run),
            "removed": removed,
            "remaining": len(kept),
            "scope_total": scope_seen,
            "scope_remaining": max(0, scope_seen - removed),
            "remaining_events": [dict(e) for e in kept] if not dry_run else [],
        }


def clear_events(*, rule_id: str | None = None) -> int:
    """清空全部或指定监控规则的历史记录，返回删除条数。"""
    return int(prune_events_by_policy(rule_id=rule_id, mode="all", dry_run=False)["removed"])
