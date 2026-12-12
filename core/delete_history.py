"""删除日志持久化（delete_history.json）：追加、过滤查询、清空与损坏备份恢复。

特性：
- 持久化保存在应用数据目录下的 ``delete_history.json``，使用 UTF-8 缩进 JSON 便于人工核查；
- 按时间倒序最多保留最新 ``MAX_DELETE_HISTORY`` 条（默认 1000 条），单条与批量均原子写入；
- 读取损坏时自动备份原件并记录恢复状态，防止静默覆写唯一现场。
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
import uuid
from typing import Any

from . import applog
from .corrupt_backup import backup_corrupt_file

_LOCK = threading.Lock()
_FILENAME = "delete_history.json"
MAX_DELETE_HISTORY = 1000

_VALID_SOURCES = frozenset({"gui", "cli"})
_VALID_OPS = frozenset({"single", "batch"})
_VALID_MODES = frozenset({"recycle", "permanent"})
_VALID_STATUSES = frozenset({"ok", "failed"})

_recovered_path = ""
_recovered_reason = ""
_recovered_backup = ""


def history_file_path(*, create_dir: bool = False) -> str:
    """返回 ``delete_history.json`` 绝对路径（默认只读解析不强建目录）。"""
    from . import store

    base = store.app_data_dir() if create_dir else store.app_base_dir_path()
    return os.path.join(base, _FILENAME)


def history_recovery() -> dict[str, str] | None:
    """本次会话删除日志是否曾从损坏文件恢复；供界面提示。"""
    if not _recovered_reason:
        return None
    return {
        "path": _recovered_path,
        "reason": _recovered_reason,
        "backup": _recovered_backup,
    }


def _recover_history(path: str, reason: str) -> None:
    global _recovered_path, _recovered_reason, _recovered_backup
    if _recovered_path == path and _recovered_backup and os.path.isfile(_recovered_backup):
        return
    backup = backup_corrupt_file(path)
    _recovered_path = path
    _recovered_reason = reason
    _recovered_backup = backup
    applog.warn(
        f"delete history unreadable | reason={reason} backup={backup or '(none)'}"
    )


def _ensure_history_backup(path: str) -> None:
    global _recovered_backup
    if not _recovered_reason or _recovered_path != path:
        return
    if _recovered_backup and os.path.isfile(_recovered_backup):
        return
    if not os.path.isfile(path):
        return
    backup = backup_corrupt_file(path)
    if backup:
        _recovered_backup = backup
        return
    raise OSError("corrupt delete history backup unavailable")


def _clear_history_recovery() -> None:
    global _recovered_path, _recovered_reason, _recovered_backup
    _recovered_path = ""
    _recovered_reason = ""
    _recovered_backup = ""


def _sanitize_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    path = str(raw.get("path") or "").strip()
    rel_path = str(raw.get("rel_path") or "").strip()
    root = str(raw.get("root") or "").strip()
    if not path and not rel_path and not root:
        return None

    source = str(raw.get("source") or "gui").strip().lower()
    if source not in _VALID_SOURCES:
        source = "gui"

    op = str(raw.get("op") or "single").strip().lower()
    if op not in _VALID_OPS:
        op = "single"

    mode = str(raw.get("mode") or ("permanent" if raw.get("permanent") else "recycle")).strip().lower()
    if mode not in _VALID_MODES:
        mode = "recycle"

    status = str(raw.get("status") or ("ok" if raw.get("ok") else "failed")).strip().lower()
    if status not in _VALID_STATUSES:
        status = "failed"

    try:
        ts = float(raw.get("ts") or 0.0)
    except (TypeError, ValueError):
        ts = 0.0
    if not math.isfinite(ts) or ts <= 0.0:
        ts = time.time()

    try:
        size = max(0, int(raw.get("size") or 0))
    except (TypeError, ValueError):
        size = 0

    entry_id = str(raw.get("id") or "").strip()
    if not entry_id:
        entry_id = f"d_{int(ts * 1000)}_{uuid.uuid4().hex[:8]}"

    return {
        "id": entry_id,
        "ts": ts,
        "source": source,
        "op": op,
        "mode": mode,
        "status": status,
        "path": path,
        "root": root,
        "rel_path": rel_path,
        "is_dir": bool(raw.get("is_dir", False)),
        "size": size,
        "batch_id": str(raw.get("batch_id") or "").strip(),
        "code": str(raw.get("code") or "").strip(),
        "error": str(raw.get("error") or "").strip(),
    }


def _load_unlocked(*, create_dir: bool = False) -> tuple[str, list[dict[str, Any]]]:
    try:
        path = history_file_path(create_dir=create_dir)
    except OSError as exc:
        applog.warn(f"delete history path unavailable | reason={type(exc).__name__}")
        return "", []

    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return path, []
    except (OSError, ValueError) as exc:
        _recover_history(path, type(exc).__name__)
        return path, []

    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict) and isinstance(data.get("items"), list):
        raw_items = data.get("items") or []
    else:
        _recover_history(path, "invalid_schema")
        return path, []

    items: list[dict[str, Any]] = []
    for raw in raw_items:
        norm = _sanitize_entry(raw)
        if norm is not None:
            items.append(norm)
            if len(items) >= MAX_DELETE_HISTORY:
                break
    return path, items


def _save_unlocked(path: str, items: list[dict[str, Any]]) -> None:
    from . import store

    if getattr(store, "_data_wiped", False):
        raise OSError("app data wiped")
    _ensure_history_backup(path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = {
        "version": 1,
        "updated_at": time.time(),
        "items": items[:MAX_DELETE_HISTORY],
    }
    fd, tmp_path = tempfile.mkstemp(prefix="delete_history.", suffix=".tmp", dir=parent or None)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, allow_nan=False)
            fh.write("\n")
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def append_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """一次性追加一条或多条删除日志并原子落盘（按时间倒序保留最新 1000 条）。"""
    if not entries:
        return []
    cleaned: list[dict[str, Any]] = []
    for raw in entries:
        norm = _sanitize_entry(raw)
        if norm is not None:
            cleaned.append(norm)
    if not cleaned:
        return []

    try:
        with _LOCK:
            path, existing = _load_unlocked(create_dir=True)
            if not path:
                return []
            # 批次内按执行顺序传入，落盘时最新在前
            merged = list(reversed(cleaned)) + existing
            if len(merged) > MAX_DELETE_HISTORY:
                merged = merged[:MAX_DELETE_HISTORY]
            _save_unlocked(path, merged)
            _clear_history_recovery()
        return cleaned
    except Exception as exc:  # noqa: BLE001
        applog.warn(f"append delete history failed | reason={type(exc).__name__}: {exc}")
        return []


def record_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
    """追加单条删除日志。"""
    saved = append_entries([entry])
    return saved[0] if saved else None


def list_history(
    *,
    limit: int = 200,
    status: str = "",
    mode: str = "",
    source: str = "",
    query: str = "",
) -> dict[str, Any]:
    """查询删除日志，支持状态、方式、来源与路径/错误关键词过滤。"""
    try:
        if isinstance(limit, bool):
            lim = 200
        else:
            lim = max(1, min(MAX_DELETE_HISTORY, int(limit or 200)))
    except (TypeError, ValueError):
        lim = 200
    f_status = str(status or "").strip().lower()
    if f_status in ("", "all"):
        f_status = ""
    f_mode = str(mode or "").strip().lower()
    if f_mode in ("", "all"):
        f_mode = ""
    f_source = str(source or "").strip().lower()
    if f_source in ("", "all"):
        f_source = ""
    needle = str(query or "").strip().lower()

    with _LOCK:
        path, all_items = _load_unlocked(create_dir=False)

    filtered: list[dict[str, Any]] = []
    for it in all_items:
        if f_status and it.get("status") != f_status:
            continue
        if f_mode and it.get("mode") != f_mode:
            continue
        if f_source and it.get("source") != f_source:
            continue
        if needle:
            hay = " ".join(
                [
                    str(it.get("path") or ""),
                    str(it.get("rel_path") or ""),
                    str(it.get("root") or ""),
                    str(it.get("code") or ""),
                    str(it.get("error") or ""),
                ]
            ).lower()
            if needle not in hay:
                continue
        filtered.append(dict(it))

    return {
        "ok": True,
        "items": filtered[:lim],
        "total": len(all_items),
        "matched": len(filtered),
        "log_path": path,
    }


def clear_history() -> dict[str, Any]:
    """清空删除日志并持久化空结构。"""
    path = ""
    try:
        with _LOCK:
            path, existing = _load_unlocked(create_dir=True)
            if not path:
                return {"ok": False, "error": "delete history path unavailable", "cleared": 0, "log_path": ""}
            cleared = len(existing)
            _save_unlocked(path, [])
            _clear_history_recovery()
        return {"ok": True, "cleared": cleared, "log_path": path}
    except OSError as exc:
        applog.warn(f"clear delete history failed | reason={type(exc).__name__}: {exc}")
        return {
            "ok": False,
            "error": f"clear delete history failed: {exc}",
            "cleared": 0,
            "log_path": path,
        }
