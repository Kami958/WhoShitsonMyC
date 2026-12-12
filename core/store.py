"""应用数据目录、设置与快照存放位置。

数据目录按当前运行账户解析并验证访问。默认快照目录在数据目录下的
snapshots，用户可以改到其他文件夹并把已有快照迁过去。
应用设置默认不落盘：无 settings.yaml 时用内置默认。用户改过设置后自动写入
该文件，恢复默认会删除文件并把内存值重置为内置默认。
"""

from __future__ import annotations

import copy
import errno
import os
import re
import shutil
import tempfile
import threading
import time
import version as _version
from collections.abc import Callable
from typing import Any

from .compress import (
    drop_cache_for,
    is_snapshot_filename,
)
from . import applog
from . import fs_delete
from . import fs_paths
from . import i18n
from . import user_dirs
from . import wingeom
from . import store_paths
from .corrupt_backup import backup_corrupt_file

from .store_paths import (
    _is_rotational_system_drive,
    _same_dir,
    default_scan_workers,
    is_rotational_drive,
    migrate_data_root,
    migrate_snapshots,
    probe_writable_dir,
)

from .store_values import (
    _MFT_PROCS_MAX,
    _WORKERS_MAX,
    _WORKERS_MIN,
    _CLI_CONFIRM_TIMEOUT_DEFAULT,
    _CLI_CONFIRM_TIMEOUT_MAX,
    _CLI_CONFIRM_TIMEOUT_MIN,
    _as_bool,
    _as_int,
    _as_str,
    _clamp_cli_confirm_timeout,
    _clamp_mft_procs,
    _clamp_mft_read,
    _clamp_workers,
    _drive_perf_from_yaml,
    _drive_perf_to_yaml,
    _has_invalid_preset_tree_style,
    _is_valid_ui_tree_style,
    _perf_tests_from_yaml,
    _perf_tests_to_yaml,
    _default_delete_blacklist,
    _normalize_delete_blacklist,
    _normalize_lang,
    _normalize_log_level,
    _normalize_pinned_snapshots,
    _normalize_snapshot_dir,
    _normalize_snapshot_order,
    _normalize_snapshot_sort,
    _normalize_size_source,
    _normalize_theme,
    _normalize_ui_anim_speed,
    _normalize_ui_colors,
    _normalize_ui_hover_group_min,
    _normalize_ui_preset_config,
    _normalize_ui_presets,
    _normalize_ui_toast_seconds,
    _normalize_ui_tool_panel_width,
    _normalize_ui_tree_anim,
    _normalize_ui_tree_style,
    _normalize_ui_version,
    _normalize_window_size,
    _parse_bool,
    _pinned_snapshots_to_yaml,
    _put_raw_pair,
    _snapshot_order_to_yaml,
    _ui_colors_to_yaml,
    _ui_presets_to_yaml,
    _yaml_quote,
    _yaml_unquote,
    resolve_theme,
)

from .store_yaml import (
    _common_view,
    _load_settings_yaml,
    _patch_settings_yaml_perf_tests,
    _read_settings_yaml,
    _ui_view,
    _write_settings_yaml,
)

_APP_DIR_NAME = "WhoShitsOnMyC"
_SETTINGS_FILE = "settings.yaml"


class StoreError(Exception):
    """快照存储管理相关错误。"""


class SnapshotDirUnavailable(OSError):
    """当前生效的快照目录无法创建或当前账户不能写入。

    ``reason`` 是机器码，由界面层翻译成完整文案；``path`` 是出问题的目录。
    """

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"snapshot dir unavailable: {path or '(empty)'} ({reason})")
        self.path = path
        self.reason = reason or "unknown"


class DataDirUnavailable(OSError):
    """默认或用户选择的文件夹不能作为应用数据根使用。

    ``reason`` 是机器码，由界面层翻译成完整文案；``path`` 是出问题的文件夹。
    """

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"data folder unavailable: {path or '(empty)'} ({reason})")
        self.path = path
        self.reason = reason or "unknown"


# 设置文件读取失败时的会话状态：失败原因、损坏副本与对应文件。
_settings_recovered_path = ""
_settings_recovered_reason = ""
_settings_recovered_backup = ""


# 卸载 wipe 后置位：禁止再 makedirs 把 WhoShitsOnMyC 建回来（直到进程退出）
_data_wiped = False


# 数据目录只在启动初始化时确定，解析对象是当前运行账户。
_app_data_root = ""
_storage_initialized = False
_storage_ok = False
_storage_state: dict = {}
_current_user: user_dirs.CurrentUser | None = None
_DATA_DIR_POINTER_SUFFIX = ".data-dir"
_storage_lock = threading.RLock()


def _pointer_path() -> str:
    """用户主动选过的数据目录记录，位于当前运行账户的本地数据目录下。"""
    user = _current_user
    if user is None or not user.local_app_data:
        return ""
    return os.path.join(
        user.local_app_data, _APP_DIR_NAME + _DATA_DIR_POINTER_SUFFIX
    )


def _read_data_dir_pointer_from(local_app_data: str) -> tuple[str, bool]:
    """从指定的本地数据目录下读取 ``WhoShitsOnMyC.data-dir`` 指针。"""
    if not local_app_data:
        return "", False
    path = os.path.join(
        local_app_data, _APP_DIR_NAME + _DATA_DIR_POINTER_SUFFIX
    )
    if not os.path.isfile(path):
        return "", False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value = fh.read(4096).strip()
    except OSError as exc:
        applog.warn(
            f"data folder pointer unreadable | reason={type(exc).__name__}"
        )
        return "", True
    if not value or not os.path.isabs(value):
        applog.warn("data folder pointer invalid | reason=not_absolute")
        return "", True
    return os.path.normpath(value), False


def _read_data_dir_pointer() -> tuple[str, bool]:
    """读取用户主动选择过的数据目录。

    返回 ``(path, invalid)``。没有记录时是 ``("", False)``；记录存在但
    读不出或内容不是绝对路径时是 ``("", True)``，调用方据此提示用户。
    """
    user = _current_user
    if user is None or not user.local_app_data:
        return "", False
    return _read_data_dir_pointer_from(user.local_app_data)


def resolve_effective_data_dir() -> str:
    """无副作用解析当前运行账户生效的数据目录（含 ``.data-dir`` 指针）。

    不创建目录、不读写设置；供后台启动期定位 ``runtime.json`` / ``install.json``
    与 ``core.store`` 共用同一套目录解析与指针规则。
    """
    local_app = ""
    try:
        user = user_dirs.open_current_user()
        if user.local_app_data and os.path.isdir(user.local_app_data):
            local_app = user.local_app_data
    except Exception:  # noqa: BLE001
        pass
    if not local_app:
        env_local = os.environ.get("LOCALAPPDATA", "").strip()
        if env_local and os.path.isdir(env_local):
            local_app = env_local
    if local_app:
        stored, _invalid = _read_data_dir_pointer_from(local_app)
        if stored:
            return _resolve_data_root(stored)
        return os.path.join(local_app, _APP_DIR_NAME)
    if _app_data_root:
        return _app_data_root
    return os.path.join(tempfile.gettempdir(), _APP_DIR_NAME)


def _write_data_dir_pointer(target: str) -> bool:
    """记住用户主动选择的数据目录，下次启动继续使用。"""
    path = _pointer_path()
    if not path:
        return False
    temp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(temp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(target + "\n")
        os.replace(temp, path)
        return True
    except Exception as exc:  # noqa: BLE001 - 记住失败只能退回本次会话
        applog.warn(
            "data folder pointer write failed"
            f" | reason={type(exc).__name__}"
        )
        try:
            if os.path.exists(temp):
                os.remove(temp)
        except OSError:
            pass
        return False


def _probe_writable_dir(path: str) -> str:
    """验证当前运行账户能否写入目录。"""
    return store_paths.probe_writable_dir(path)


def _path_within(path: str, root: str) -> bool:
    """路径是否位于 root 之内（同一路径也算，委托 ``core.fs_paths.is_under_path``）。"""
    return fs_paths.is_under_path(path, root)


def initialize_storage() -> dict:
    """确定当前运行账户的数据目录并读取设置。

    数据目录跟随当前运行账户，不跨账户复制数据。
    解析或验证失败时不创建目录、不写入设置，调用方据此暂停扫描与快照。
    """
    with _storage_lock:
        return _initialize_storage_locked()


def _initialize_storage_locked() -> dict:
    """在锁内执行一次启动存储初始化。"""
    global _storage_initialized, _storage_ok, _app_data_root, _storage_state
    global _current_user
    if _storage_initialized:
        return dict(_storage_state)
    _storage_initialized = True

    try:
        user = user_dirs.open_current_user()
    except user_dirs.UserLookupError as exc:
        _storage_ok = False
        _storage_state = {
            "ok": False,
            "app_data_dir": "",
            "path": "",
            "reason": exc.reason,
            "account": user_dirs.current_account_name(),
            "pointer_invalid": False,
        }
        applog.warn(f"current user lookup failed | reason={exc.reason}")
        return dict(_storage_state)
    except Exception as exc:  # noqa: BLE001
        _storage_ok = False
        _storage_state = {
            "ok": False,
            "app_data_dir": "",
            "path": "",
            "reason": "identity_unavailable",
            "account": user_dirs.current_account_name(),
            "pointer_invalid": False,
        }
        applog.exception("current user lookup failed", exc)
        return dict(_storage_state)

    _current_user = user
    stored, pointer_invalid = _read_data_dir_pointer()
    root = (
        _resolve_data_root(stored)
        if stored
        else os.path.join(user.local_app_data, _APP_DIR_NAME)
    )

    reason = _probe_writable_dir(root)
    if reason:
        _storage_ok = False
        _storage_state = {
            "ok": False,
            "app_data_dir": root,
            "path": root,
            "reason": reason,
            "account": user.account,
            "pointer_invalid": pointer_invalid,
        }
        applog.warn(
            "data folder unavailable for current user"
            f" | reason={reason}"
        )
        return dict(_storage_state)

    _app_data_root = root
    _clear_settings_recovery()
    try:
        had_traces = _has_existing_usage_traces(root)
        _apply_loaded(
            _recover_settings_document(settings_path()),
            had_existing_traces=had_traces,
        )
    except OSError as exc:
        applog.exception("read settings after storage init failed", exc)

    _storage_ok = True
    _storage_state = {
        "ok": True,
        "app_data_dir": root,
        "account": user.account,
        "pointer_invalid": pointer_invalid,
    }
    return dict(_storage_state)


def _app_base_dir_path() -> str:
    """应用数据根路径（**不**创建目录）。

    ``initialize_storage`` 已经按当前运行账户验证过；未初始化时先初始化。
    失败时抛 :class:`DataDirUnavailable`，不把数据写进未经验证的位置。
    """
    if _app_data_root:
        return _app_data_root
    state = initialize_storage()
    if not state.get("ok"):
        raise DataDirUnavailable(
            str(state.get("path") or ""),
            str(state.get("reason") or "unknown"),
        )
    return _app_data_root


def app_base_dir_path() -> str:
    """应用数据根路径（不创建目录）；供统一删除口识别受保护目录。"""
    return _app_base_dir_path()


def _safe_app_base_path() -> str:
    """尽量取应用数据根路径，只用于错误提示，取不到返回空串。"""
    try:
        return _app_base_dir_path()
    except OSError:
        return ""


def storage_ready() -> bool:
    """数据目录是否已经按当前运行账户验证可用。"""
    return bool(initialize_storage().get("ok"))


def preferred_pick_dir() -> str:
    """原生对话框的起始目录，必须是当前运行账户能访问的位置。"""
    user = _current_user
    if user is None:
        initialize_storage()
        user = _current_user
    if user is None:
        return ""
    for candidate in (user.home_dir, user.public_dir, user.local_app_data):
        if user.accessible_dir(candidate):
            return candidate
    return ""


def _storage_reason(exc: OSError) -> str:
    """把创建目录失败的原因收成机器键，由界面层翻译成完整文案。"""
    if isinstance(exc, FileExistsError):
        return "already_file"
    if isinstance(exc, NotADirectoryError):
        return "not_dir"
    if isinstance(exc, FileNotFoundError):
        return "missing_parent"
    if isinstance(exc, PermissionError):
        return "permission"
    if getattr(exc, "errno", None) == errno.ENOSPC:
        return "no_space"
    if not _safe_app_base_path():
        return "no_base"
    return "unknown"


def storage_error_payload(exc: OSError) -> dict:
    """目录创建失败的结构化结果，供 API 转成用户可读文案。"""
    filename = getattr(exc, "filename", "") or ""
    path = str(getattr(exc, "path", "") or filename or _safe_app_base_path())
    reason = str(getattr(exc, "reason", "") or _storage_reason(exc))
    return {
        "error": "storage_unavailable",
        "path": path,
        "reason": reason,
    }


def storage_status() -> dict:
    """检查应用数据根与当前生效的快照目录。

    数据目录不可用时返回 ``ok`` 为假，并带路径、原因与当前运行账户；
    自定义快照目录不可写时 ``ok`` 仍为 True，另带不可用标记。
    """
    state = initialize_storage()
    if not state.get("ok"):
        return dict(state)
    base = _app_data_root
    account = str(state.get("account") or "")
    if _snapshot_dir:
        reason = _probe_writable_dir(_snapshot_dir)
        info = {
            "ok": True,
            "app_data_dir": base,
            "account": account,
            "snapshot_dir": _snapshot_dir,
            "snapshot_dir_is_custom": True,
        }
        if reason:
            info.update(
                {
                    "snapshot_dir_unavailable": True,
                    "path": _snapshot_dir,
                    "reason": reason,
                }
            )
        return info

    try:
        snap = builtin_snapshot_dir()
    except OSError as exc:
        info = storage_error_payload(exc)
        info["app_data_dir"] = base
        info["account"] = account
        info["path"] = info.get("path") or os.path.join(base, "snapshots")
        info["ok"] = False
        info["snapshot_dir_unavailable"] = True
        return info
    reason = _probe_writable_dir(snap)
    if reason:
        return {
            "ok": False,
            "app_data_dir": base,
            "account": account,
            "path": snap,
            "reason": reason,
            "snapshot_dir_unavailable": True,
        }
    return {
        "ok": True,
        "app_data_dir": base,
        "account": account,
        "snapshot_dir": snap,
    }


_LEGACY_IMPORT_FILES = (_SETTINGS_FILE, "links.json", "migration_history.json")


def _data_folder_is_empty() -> bool:
    """当前数据文件夹是否还没有设置文件和快照。"""
    root = _app_data_root
    if not root:
        return True
    if os.path.isfile(os.path.join(root, _SETTINGS_FILE)):
        return False
    snap_dir = os.path.join(root, "snapshots")
    try:
        with os.scandir(snap_dir) as it:
            for item in it:
                try:
                    if item.is_file() and is_snapshot_filename(item.name):
                        return False
                except OSError:
                    continue
    except OSError:
        return True
    return True


def _legacy_data_candidate_paths() -> list[dict]:
    """列出其他 Windows 账户下可能存在的旧版本数据文件夹。

    只读检测，不复制、不修改。当前账户的数据文件夹不列入；不可读的
    位置会保留在结果中，供界面提示用户确认。
    """
    user = _current_user
    if user is None or not user.local_app_data or not user.home_dir:
        return []
    current_local = os.path.normcase(os.path.abspath(user.local_app_data))
    users_root = os.path.dirname(os.path.abspath(user.home_dir))
    try:
        entries = list(os.scandir(users_root))
    except OSError:
        return []
    found = []
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        local = os.path.join(entry.path, "AppData", "Local", _APP_DIR_NAME)
        try:
            if os.path.normcase(os.path.abspath(local)) == current_local:
                continue
        except OSError:
            continue
        try:
            with os.scandir(local) as it:
                local_entries = list(it)
        except FileNotFoundError:
            continue
        except PermissionError:
            # 目录可能存在但当前账户无权读取，仍然提示用户去确认。
            found.append({
                "path": local,
                "account": entry.name,
                "has_settings": False,
                "snapshots": 0,
                "readable": False,
                "unverified": True,
            })
            continue
        except OSError:
            continue
        has_settings = any(
            item.name == _SETTINGS_FILE and item.is_file()
            for item in local_entries
        )
        snap_dir = os.path.join(local, "snapshots")
        snapshots = 0
        readable = True
        if os.path.isdir(snap_dir):
            try:
                with os.scandir(snap_dir) as it:
                    for item in it:
                        try:
                            if item.is_file() and is_snapshot_filename(item.name):
                                snapshots += 1
                        except OSError:
                            readable = False
            except PermissionError:
                readable = False
            except OSError:
                readable = False
        elif not has_settings:
            continue
        if not has_settings and snapshots == 0:
            continue
        found.append({
            "path": local,
            "account": entry.name,
            "has_settings": has_settings,
            "snapshots": snapshots,
            "readable": readable,
        })
    found.sort(key=lambda item: (item["account"].lower(), item["path"].lower()))
    return found


def _legacy_data_roots() -> list[dict]:
    """当前数据文件夹为空时，返回可供提示的旧数据文件夹。"""
    if not _data_folder_is_empty():
        return []
    return _legacy_data_candidate_paths()


def legacy_data_candidates() -> list[dict]:
    """返回可以导入的旧数据文件夹（只读检测）。"""
    with _storage_lock:
        state = initialize_storage()
        if not state.get("ok"):
            return []
        return _legacy_data_roots()


def _copy_legacy_file(src: str, dst: str) -> None:
    """复制文件到目标位置，先写临时文件校验大小后再替换（复用 ``store_paths._copy_file_verified``）。"""
    store_paths._copy_file_verified(src, dst, os.path.getsize(src))


def _same_file_size(a: str, b: str) -> bool:
    try:
        return os.path.getsize(a) == os.path.getsize(b)
    except OSError:
        return False


def _same_file_content(a: str, b: str) -> bool:
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                ca = fa.read(65536)
                cb = fb.read(65536)
                if ca != cb:
                    return False
                if not ca:
                    return True
    except OSError:
        return False


def _conflict_entry(
    name: str, relative: str, legacy_path: str, current_path: str
) -> dict:
    def describe(path: str) -> dict:
        try:
            st = os.stat(path)
        except OSError:
            return {"size": 0, "mtime": 0}
        return {"size": st.st_size, "mtime": int(st.st_mtime)}

    return {
        "name": name,
        "relative": relative,
        "current": describe(current_path),
        "legacy": describe(legacy_path),
    }


def _legacy_conflicts(source: str, dest: str) -> dict:
    """找出导入时会与当前数据文件夹同名的文件。"""
    result = {"settings": [], "snapshots": []}
    for name in _LEGACY_IMPORT_FILES:
        src = os.path.join(source, name)
        dst = os.path.join(dest, name)
        if not os.path.isfile(src) or not os.path.isfile(dst):
            continue
        if _same_file_content(src, dst):
            continue
        result["settings"].append(_conflict_entry(name, name, src, dst))
    snap_src = os.path.join(source, "snapshots")
    snap_dst = os.path.join(dest, "snapshots")
    if os.path.isdir(snap_src) and os.path.isdir(snap_dst):
        try:
            with os.scandir(snap_src) as it:
                for item in it:
                    try:
                        if not item.is_file() or not is_snapshot_filename(item.name):
                            continue
                    except OSError:
                        continue
                    target = os.path.join(snap_dst, item.name)
                    if not os.path.isfile(target):
                        continue
                    if _same_file_size(item.path, target):
                        continue
                    result["snapshots"].append(
                        _conflict_entry(
                            item.name, f"snapshots/{item.name}", item.path, target
                        )
                    )
        except OSError:
            pass
    result["snapshots"].sort(key=lambda item: item["name"].lower())
    return result


def _legacy_source_or_raise(path: str) -> str:
    source = os.path.abspath(path or "")
    candidates = {
        os.path.normcase(os.path.abspath(item["path"]))
        for item in _legacy_data_candidate_paths()
    }
    if os.path.normcase(source) not in candidates:
        raise DataDirUnavailable(source, "not_legacy")
    return source


def scan_legacy_conflicts(path: str) -> dict:
    """扫描导入旧数据时会遇到的同名文件，供用户选择保留哪一份。"""
    with _storage_lock:
        state = initialize_storage()
        if not state.get("ok"):
            raise DataDirUnavailable(
                "", str(state.get("reason") or "storage_unavailable")
            )
        source = _legacy_source_or_raise(path)
        return _legacy_conflicts(source, _app_base_dir_path())


def import_legacy_data(path: str, choices: dict | None = None) -> dict:
    """把其他账户下的旧数据复制到当前数据文件夹。

    没有同名的文件直接复制。同名文件按 choices 选择保留哪一份：
    键是相对路径，值是 current 或 legacy。没有选择时保留当前版本。
    旧位置保持原样，不做移动或删除。
    """
    with _storage_lock:
        state = initialize_storage()
        if not state.get("ok"):
            raise DataDirUnavailable(
                "", str(state.get("reason") or "storage_unavailable")
            )
        source = _legacy_source_or_raise(path)
        dest = _app_base_dir_path()
        decisions = choices or {}
        result = {
            "copied": 0,
            "overwritten": 0,
            "skipped": 0,
            "failed": 0,
            "errors": [],
        }

        def import_file(src: str, dst: str, relative: str, compare) -> None:
            try:
                if not os.path.isfile(src):
                    return
            except OSError as exc:
                result["failed"] += 1
                result["errors"].append(f"{relative}: {type(exc).__name__}")
                return
            if os.path.isfile(dst):
                if compare(src, dst):
                    result["skipped"] += 1
                    return
                if decisions.get(relative) != "legacy":
                    result["skipped"] += 1
                    return
                try:
                    _copy_legacy_file(src, dst)
                    result["overwritten"] += 1
                except OSError as exc:
                    result["failed"] += 1
                    result["errors"].append(f"{relative}: {type(exc).__name__}")
                return
            try:
                _copy_legacy_file(src, dst)
                result["copied"] += 1
            except OSError as exc:
                result["failed"] += 1
                result["errors"].append(f"{relative}: {type(exc).__name__}")

        for name in _LEGACY_IMPORT_FILES:
            import_file(
                os.path.join(source, name),
                os.path.join(dest, name),
                name,
                _same_file_content,
            )
        snap_src = os.path.join(source, "snapshots")
        snap_dst = os.path.join(dest, "snapshots")
        if os.path.isdir(snap_src):
            try:
                os.makedirs(snap_dst, exist_ok=True)
            except OSError as exc:
                result["failed"] += 1
                result["errors"].append(f"snapshots: {type(exc).__name__}")
            else:
                try:
                    with os.scandir(snap_src) as it:
                        for item in it:
                            try:
                                if not item.is_file() or not is_snapshot_filename(
                                    item.name
                                ):
                                    continue
                            except OSError:
                                result["failed"] += 1
                                continue
                            import_file(
                                item.path,
                                os.path.join(snap_dst, item.name),
                                f"snapshots/{item.name}",
                                _same_file_size,
                            )
                except OSError as exc:
                    result["failed"] += 1
                    result["errors"].append(f"snapshots: {type(exc).__name__}")
        if result["copied"] or result["overwritten"]:
            try:
                had_traces = _has_existing_usage_traces(dest)
                _apply_loaded(
                    _recover_settings_document(settings_path()),
                    had_existing_traces=had_traces,
                )
            except OSError as exc:
                applog.exception("read settings after legacy import failed", exc)
        return result


def _ensure_dir(path: str) -> None:
    """创建目录。"""
    os.makedirs(path, exist_ok=True)


def _app_base_dir() -> str:
    """返回应用数据根目录（必要时创建）。默认快照目录就在这。

    目录已经按当前运行账户验证过；卸载 wipe 后本会话内不再创建。
    """
    path = _app_base_dir_path()
    if not _data_wiped:
        _ensure_dir(path)
    return path


def builtin_snapshot_dir() -> str:
    """内置快照目录（应用数据根下的 ``snapshots``，必要时创建）。"""
    path = os.path.join(_app_base_dir(), "snapshots")
    if not _data_wiped:
        _ensure_dir(path)
    return path


def default_snapshot_dir() -> str:
    """当前生效的快照存放目录（自定义或内置；必要时创建）。"""
    return get_snapshot_dir()


def settings_path() -> str:
    """``settings.yaml`` 绝对路径（位于应用数据根）。

    只解析路径，不创建目录；读取设置本身不产生目录副作用。
    """
    return os.path.join(_app_base_dir_path(), _SETTINGS_FILE)


def _recover_settings_document(path: str) -> dict:
    """读取设置文件；读取失败时先备份损坏副本，再返回空配置。"""
    global _settings_recovered_path, _settings_recovered_reason
    global _settings_recovered_backup
    data, reason = _read_settings_yaml(path)
    if not reason:
        return data
    if (
        _settings_recovered_path == path
        and _settings_recovered_reason
        and _settings_recovered_backup
        and os.path.isfile(_settings_recovered_backup)
    ):
        # 本次会话已经备份过同一份损坏文件，不再反复生成副本。
        return {}
    backup = backup_corrupt_file(path)
    _settings_recovered_path = path
    _settings_recovered_reason = reason
    _settings_recovered_backup = backup
    applog.warn(
        f"settings file unreadable | reason={reason} "
        f"backup={backup or '(none)'}"
    )
    return {}


def load_settings_document() -> dict:
    """读取当前 ``settings.yaml``，读取失败时使用默认设置并保留损坏副本。"""
    return _recover_settings_document(settings_path())


def settings_recovered() -> bool:
    """当前设置文件本次会话是否读取失败过；供设置页提示。"""
    if not _settings_recovered_reason:
        return False
    try:
        return _settings_recovered_path == settings_path()
    except OSError:
        return False


def _ensure_corrupt_settings_backup() -> None:
    """写入设置前确认损坏副本存在；做不出副本时拒绝覆盖唯一原件。"""
    global _settings_recovered_backup
    if not _settings_recovered_reason:
        return
    path = settings_path()
    if _settings_recovered_path != path:
        return
    if _settings_recovered_backup and os.path.isfile(_settings_recovered_backup):
        return
    if not os.path.isfile(path):
        return
    backup = backup_corrupt_file(path)
    if backup:
        _settings_recovered_backup = backup
        return
    raise OSError("corrupt settings backup unavailable")


def _delete_settings_yaml() -> None:
    # 删除前也要保证损坏副本存在：恢复默认不能把唯一原件直接丢掉。
    _ensure_corrupt_settings_backup()
    path = settings_path()
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


# 当前会话值。import 时先落默认，再若默认路径存在 settings.yaml 则按键覆盖。
# 记录该 settings.yaml 最后一次是由哪个版本的 wsmc 写入的；空串表示未写过该字段（新配置或历史旧版配置）。
_settings_wsmc_version = ""
# 1.2.5 新版 UI 升级提示判定阈值（严格小于此版本且有历史使用痕迹的老用户才弹窗）
_UI_V2_WELCOME_MIN_VERSION = (1, 2, 5)
# 用户上次确认/运行的软件版本：全新用户直接记录当前版本，升级老用户保留旧版本直至关闭欢迎提示。
_last_app_version = _version.__version__
# 是否已看过（或无需展示）1.2.5 新版 UI 升级提示：全新用户默认为 True，升级老用户加载后置为 False。
_ui_v2_welcome_seen = True
# 是否已完成或关闭「新版 / 旧版界面偏好」一次性反馈提问（新旧版界面共享该标记）
_ui_feedback_v1_done = False
_USAGE_TRACE_FILES = (
    _SETTINGS_FILE,
    "links.json",
    "migration_history.json",
    "schedules.json",
    "dir_watch.json",
)
_scan_workers = default_scan_workers()
_mft_procs = 0  # 0 = 按核数自动，其余为固定进程数
# 按盘参数：盘符 -> {mft_read, dir_threads, mft_procs}，0 表示跟随默认
_drive_perf: dict = {}
# 各盘上一次性能测试的实测结果：盘符 -> 测试数据（含模式、耗时、内存与测的时间）
_perf_tests: dict = {}
# 取设置快照与写盘整体串行（使用可重入锁支持写入口整体包住读-改-写回滚与 _persist）
_SETTINGS_PERSIST_LOCK = threading.RLock()
_compress_snapshots = True
_use_mft = True  # 默认开：盘符根 + NTFS 优先 MFT，失败回退 scandir
_search_memory_index = True  # 默认开：打开搜索时预热内存索引
_temp_cleanup = True  # 默认开：退出删除+启动清扫解压临时文件
_auto_check_updates = True  # 默认开：启动后台检查更新，有新版在标题栏提示
_perf_prompt = True  # 默认开：启动时发现性能参数没有本机数据，提示去做一次测试
_remember_window_size = True  # 默认开：记住窗口大小
_close_action = "ask"  # 关闭主窗口行为：ask（每次询问）/ tray（最小化到托盘）/ exit（退出软件）
_tray_keep_alive = False  # 默认关：最小化到托盘时销毁 GUI 省内存；开启后隐藏并休眠 WebView2 实现秒开
_path_picker_mode = "builtin"  # 路径选择器：builtin（软件内置）/ native（系统默认）
_cli_auto_approve_danger = False  # 默认关：允许外部 CLI 免确认执行高危操作（仅允许在桌面设置页开启，禁止外部 CLI 设为 true）
_ai_gui_allow_danger = False  # 默认关：允许 AI 操控界面直接点击业务高危按钮（仅允许在桌面设置页开启，禁止外部 CLI 开启）
_safety_risk_prompt = True  # 默认开：启动或外部调用前弹出数据安全风险确认窗（禁止外部 CLI 关闭）
_cli_confirm_timeout = _CLI_CONFIRM_TIMEOUT_DEFAULT  # 默认 180 秒：CLI 触发告警/高危确认窗最长等待秒数
_window_width = 0
_window_height = 0
_log_sanitize = True  # 默认开：写入应用日志时脱敏绝对路径
# None = YAML 未写明该键（可用环境变量兜底）；True/False = 用户/文件显式设定
_log_sanitize_explicit: bool | None = None
# 日志最低等级：DEBUG|INFO|WARN|ERROR；默认 INFO
_log_level = "INFO"
# None = YAML 未写明（可用 WSMC_LOG_LEVEL / WSMC_DEBUG 兜底）
_log_level_explicit: bool | None = None
# 启动时打开开发者工具（WebView2 可按 F12）；默认关
_dev_tools = False
_lang = "en"  # 启动时 app 会按系统语言再设；YAML 优先覆盖
_theme = "light"
# 文件大小来源：actual = 实际占用（默认），logical = 逻辑占用。
# 只管界面与对比拿哪一列数字，不改变已存快照的内容。
_size_source = "actual"
# 自定义快照目录；空串 = 使用 builtin_snapshot_dir()
_snapshot_dir = ""
# UI 设置（settings.yaml 的 ui: 节，设置页「界面」页签）
# 界面版本：v2（新版）| v1（经典旧版）；默认 v2
_ui_version = "v2"
# 新版 UI 自绘标题栏开关；默认开（切回旧版 v1 自动使用系统原生标题栏）
_ui_custom_titlebar = True
# 对比树展示风格：segmented/card/breadcrumb/spotlight/columns/legacy；默认 segmented（分段汇总）
_ui_tree_style = "segmented"
# 对比树展开动效：accordion/stagger/none；默认 accordion
_ui_tree_anim = "accordion"
# 一键关闭全站动画（尊重无障碍与低功耗偏好）；默认关
_ui_reduce_motion = False
# 动效时长倍率（0.25~2.5，默认 1.0）
_ui_anim_speed = 1.0
# 自定义色彩与圆角覆写（空 dict 表示全使用当前主题默认色）
_ui_colors: dict[str, str] = {}
# 用户保存的 UI 预设列表
_ui_presets: list[dict] = []
# 对比树父级行方向色背景；默认关
_ui_parent_row_bg = False
# 对比树父级行淡化；默认关
_ui_parent_row_dim = False
# 对比树悬停分组框（描边当前与同级目录）；默认关
_ui_hover_group_outline = False
# 悬停分组框：块内行数（自己+兄弟）超过该值才显示；0-50，默认 10
_ui_hover_group_min = 10
# 对比树层级引导线：子级块左侧竖线；默认开
_ui_tree_guide = True
# 展开父级下方间隔线：父行底边画分隔线；默认关
_ui_parent_sep = False
# 对比树多选：把选中项加入待删除后自动退出多选；默认开
_ui_multiselect_exit_after_add = True
# 对比树多选：连按两下 Esc 退出多选；默认开
_ui_multiselect_double_esc = True
# 提示停留时间（秒）：普通提示起始 2 秒、上限 20 秒；警告提示起始 5 秒、上限 30 秒
_ui_toast_info_base = 2
_ui_toast_info_max = 20
_ui_toast_warn_base = 5
_ui_toast_warn_max = 30
# 右侧工具侧栏是否展开；默认收起
_ui_tool_panel_open = False
# None = YAML 未写明该键（老配置，可用 localStorage 上报值迁移）；True/False = 已存过
_ui_tool_panel_open_explicit: bool | None = None
# 右侧工具侧栏宽度（像素，240-640）
_ui_tool_panel_width = wingeom.PANEL_W_DEFAULT
# 删除黑名单：[{path, mode}]，mode=exact|prefix|regex
_delete_blacklist: list[dict[str, str]] = _default_delete_blacklist()
# 置顶快照的路径列表（按置顶顺序；只在所属文件夹内排到最前）
_pinned_snapshots: list[str] = []
# 手动排序下的快照路径列表（按前端展示顺序）
_snapshot_order: list[str] = []
# 快照列表排序方式：time-desc|time-asc|name-asc|name-desc|manual
_snapshot_sort: str = "time-desc"


def _version_below_v2_welcome(ver: str | None) -> bool:
    """版本号缺失或语义版本严格小于 1.2.5 时返回 True。"""
    parsed = _version.parse_version(ver)
    if not parsed:
        return True
    a, b = _version._pad_versions(parsed, _UI_V2_WELCOME_MIN_VERSION)
    return a < b


def _has_existing_usage_traces(root: str) -> bool:
    """检查数据目录在本次加载前是否已存在任何历史使用痕迹。

    用于严格区分全新用户与从旧版本升级的老用户：
    存在 settings.yaml、链接/迁移/计划任务/监控持久化文件，或 snapshots 目录下
    （含一层归纳文件夹）存在任意 .db/.dbz 快照文件，即视为已有历史使用痕迹。
    """
    if not root or not os.path.isdir(root):
        return False
    # 存在 settings.yaml 时交由配置文档自身版本字段判定
    if os.path.isfile(os.path.join(root, _SETTINGS_FILE)):
        return True
    for name in _USAGE_TRACE_FILES:
        if name == _SETTINGS_FILE:
            continue
        try:
            if os.path.isfile(os.path.join(root, name)):
                return True
        except OSError:
            continue
    snap_dir = os.path.join(root, "snapshots")
    try:
        with os.scandir(snap_dir) as it:
            for item in it:
                try:
                    if item.is_file() and is_snapshot_filename(item.name):
                        return True
                    if item.is_dir(follow_symlinks=False):
                        with os.scandir(item.path) as sub_it:
                            for sub in sub_it:
                                try:
                                    if sub.is_file() and is_snapshot_filename(sub.name):
                                        return True
                                except OSError:
                                    continue
                except OSError:
                    continue
    except OSError:
        pass
    # 无旧痕迹且存在 1.2.5 新增历史文件时，说明已是 >=1.2.5 运行过的新目录
    try:
        if os.path.isfile(os.path.join(root, "schedule_history.json")) or os.path.isfile(
            os.path.join(root, "delete_history.json")
        ):
            return False
    except OSError:
        pass
    return False


def _apply_loaded(data: dict, *, had_existing_traces: bool | None = None) -> None:
    """用 YAML 字典覆盖内存设置。

    - 文件不存在 / 空 dict：全部保持调用前的默认值；若显式传入 ``had_existing_traces``，
      按是否有历史使用痕迹更新 ``_last_app_version`` 与 ``_ui_v2_welcome_seen``。
    - 通用字段读 ``common`` 节；旧扁平顶层键同样生效。
    - 只消费程序认识的键；历史 ``ai`` 节及未知键/节静默忽略，不再读入内存或写回。
    - 旧文件中的 ``persist`` 键忽略（已不再使用手动持久化开关）。
    """
    global _settings_wsmc_version, _last_app_version, _ui_v2_welcome_seen, _ui_feedback_v1_done
    global _scan_workers, _mft_procs, _compress_snapshots, _use_mft
    global _search_memory_index
    global _remember_window_size, _window_width, _window_height, _close_action, _tray_keep_alive, _path_picker_mode
    global _cli_auto_approve_danger, _ai_gui_allow_danger, _safety_risk_prompt, _cli_confirm_timeout
    global _log_sanitize, _log_sanitize_explicit
    global _log_level, _log_level_explicit
    global _dev_tools
    global _lang, _theme, _snapshot_dir, _delete_blacklist, _pinned_snapshots
    global _snapshot_order, _snapshot_sort
    global _size_source
    global _ui_version, _ui_custom_titlebar, _ui_tree_style, _ui_tree_anim
    global _ui_reduce_motion, _ui_anim_speed, _ui_colors, _ui_presets
    global _ui_parent_row_bg, _ui_parent_row_dim
    global _ui_hover_group_outline, _ui_hover_group_min, _ui_tree_guide, _ui_parent_sep
    global _ui_tool_panel_open, _ui_tool_panel_open_explicit, _ui_tool_panel_width
    global _ui_multiselect_exit_after_add, _ui_multiselect_double_esc
    global _ui_toast_info_base, _ui_toast_info_max, _ui_toast_warn_base, _ui_toast_warn_max
    global _temp_cleanup, _auto_check_updates, _perf_prompt
    if not data:
        if had_existing_traces is False:
            _last_app_version = _version.__version__
            _ui_v2_welcome_seen = True
        elif had_existing_traces is True:
            _last_app_version = ""
            _ui_v2_welcome_seen = False
        return
    common = _common_view(data)
    ui = _ui_view(data)
    raw_ver = data.get("wsmc_version") if "wsmc_version" in data else common.get("wsmc_version")
    _settings_wsmc_version = _version.normalize_version(_as_str(raw_ver, "")) if raw_ver is not None else ""
    has_last_ver = ("last_app_version" in data) or ("last_app_version" in common)
    raw_last_ver = data.get("last_app_version") if "last_app_version" in data else common.get("last_app_version")
    if has_last_ver:
        _last_app_version = _version.normalize_version(_as_str(raw_last_ver, "")) if raw_last_ver is not None else ""
    else:
        _last_app_version = _settings_wsmc_version
    raw_seen = ui.get("ui_v2_welcome_seen") if "ui_v2_welcome_seen" in ui else common.get("ui_v2_welcome_seen")
    parsed_seen = _as_bool(raw_seen) if raw_seen is not None else None
    if parsed_seen is not None:
        _ui_v2_welcome_seen = parsed_seen
    else:
        _ui_v2_welcome_seen = not _version_below_v2_welcome(_last_app_version)
    raw_fb_done = ui.get("ui_feedback_v1_done") if "ui_feedback_v1_done" in ui else common.get("ui_feedback_v1_done")
    parsed_fb_done = _as_bool(raw_fb_done) if raw_fb_done is not None else None
    if parsed_fb_done is not None:
        _ui_feedback_v1_done = parsed_fb_done
    if "scan_workers" in common:
        n = _as_int(common.get("scan_workers"))
        if n is not None:
            _scan_workers = _clamp_workers(n)
    if "mft_procs" in common:
        n = _as_int(common.get("mft_procs"))
        if n is not None:
            _mft_procs = _clamp_mft_procs(n)
    if "drives" in common:
        _drive_perf.clear()
        _drive_perf.update(_drive_perf_from_yaml(common.get("drives")))
    if "perf_tests" in common:
        _perf_tests.clear()
        _perf_tests.update(_perf_tests_from_yaml(common.get("perf_tests")))
    if "compress_snapshots" in common:
        b = _as_bool(common.get("compress_snapshots"))
        if b is not None:
            _compress_snapshots = b
    if "use_mft" in common:
        b = _as_bool(common.get("use_mft"))
        if b is not None:
            _use_mft = b
    if "search_memory_index" in common:
        b = _as_bool(common.get("search_memory_index"))
        if b is not None:
            _search_memory_index = b
    if "temp_cleanup" in common:
        b = _as_bool(common.get("temp_cleanup"))
        if b is not None:
            _temp_cleanup = b
    if "auto_check_updates" in common:
        b = _as_bool(common.get("auto_check_updates"))
        if b is not None:
            _auto_check_updates = b
    if "perf_prompt" in common:
        b = _as_bool(common.get("perf_prompt"))
        if b is not None:
            _perf_prompt = b
    if "remember_window_size" in common:
        b = _as_bool(common.get("remember_window_size"))
        if b is not None:
            _remember_window_size = b
    if "close_action" in common:
        _close_action = _normalize_close_action(common.get("close_action"))
    if "tray_keep_alive" in common:
        b = _as_bool(common.get("tray_keep_alive"))
        if b is not None:
            _tray_keep_alive = b
    if "path_picker_mode" in common:
        _path_picker_mode = _normalize_path_picker_mode(common.get("path_picker_mode"))
    if "cli_auto_approve_danger" in common:
        b = _as_bool(common.get("cli_auto_approve_danger"))
        if b is not None:
            _cli_auto_approve_danger = b
    if "ai_gui_allow_danger" in common:
        b = _as_bool(common.get("ai_gui_allow_danger"))
        if b is not None:
            _ai_gui_allow_danger = b
    if "safety_risk_prompt" in common:
        b = _as_bool(common.get("safety_risk_prompt"))
        if b is not None:
            _safety_risk_prompt = b
    if "cli_confirm_timeout" in common:
        n = _as_int(common.get("cli_confirm_timeout"))
        if n is not None:
            _cli_confirm_timeout = _clamp_cli_confirm_timeout(n)
    if "window_width" in common or "window_height" in common:
        w = _as_int(common.get("window_width"), 0) or 0
        h = _as_int(common.get("window_height"), 0) or 0
        if w >= 820 and h >= 560:
            _window_width, _window_height = _normalize_window_size(w, h)
    if "log_sanitize" in common:
        b = _as_bool(common.get("log_sanitize"))
        if b is not None:
            _log_sanitize = b
            _log_sanitize_explicit = b
    if "log_level" in common:
        _log_level = _normalize_log_level(common.get("log_level"))
        _log_level_explicit = True
    if "dev_tools" in common:
        b = _as_bool(common.get("dev_tools"))
        if b is not None:
            _dev_tools = b
    if "lang" in common:
        _lang = _normalize_lang(_as_str(common.get("lang"), "en"))
    if "theme" in common:
        _theme = _normalize_theme(_as_str(common.get("theme"), "light"))
    if "size_source" in common:
        _size_source = _normalize_size_source(
            _as_str(common.get("size_source"), "actual")
        )
    if "snapshot_dir" in common:
        _snapshot_dir = _normalize_snapshot_dir(_as_str(common.get("snapshot_dir"), ""))
    if "ui_version" in ui:
        _ui_version = _normalize_ui_version(ui.get("ui_version"))
    if "ui_custom_titlebar" in ui:
        b = _as_bool(ui.get("ui_custom_titlebar"))
        if b is not None:
            _ui_custom_titlebar = b
    needs_tree_style_persist = False
    if "ui_tree_style" in ui:
        raw_tree_style = ui.get("ui_tree_style")
        if not _is_valid_ui_tree_style(raw_tree_style):
            needs_tree_style_persist = True
        _ui_tree_style = _normalize_ui_tree_style(raw_tree_style)
    if "ui_tree_anim" in ui:
        _ui_tree_anim = _normalize_ui_tree_anim(ui.get("ui_tree_anim"))
    if "ui_reduce_motion" in ui:
        b = _as_bool(ui.get("ui_reduce_motion"))
        if b is not None:
            _ui_reduce_motion = b
    if "ui_anim_speed" in ui:
        _ui_anim_speed = _normalize_ui_anim_speed(ui.get("ui_anim_speed"))
    if "ui_colors" in ui:
        _ui_colors = _normalize_ui_colors(ui.get("ui_colors"))
    if "ui_presets" in ui:
        raw_presets = ui.get("ui_presets")
        if _has_invalid_preset_tree_style(raw_presets):
            needs_tree_style_persist = True
        _ui_presets = _normalize_ui_presets(raw_presets)
    if "ui_parent_row_bg" in ui:
        b = _as_bool(ui.get("ui_parent_row_bg"))
        if b is not None:
            _ui_parent_row_bg = b
    if "ui_parent_row_dim" in ui:
        b = _as_bool(ui.get("ui_parent_row_dim"))
        if b is not None:
            _ui_parent_row_dim = b
    if "ui_hover_group_outline" in ui:
        b = _as_bool(ui.get("ui_hover_group_outline"))
        if b is not None:
            _ui_hover_group_outline = b
    if "ui_hover_group_min" in ui:
        _ui_hover_group_min = _normalize_ui_hover_group_min(ui.get("ui_hover_group_min"))
    if "ui_tree_guide" in ui:
        b = _as_bool(ui.get("ui_tree_guide"))
        if b is not None:
            _ui_tree_guide = b
    if "ui_parent_sep" in ui:
        b = _as_bool(ui.get("ui_parent_sep"))
        if b is not None:
            _ui_parent_sep = b
    if "ui_multiselect_exit_after_add" in ui:
        b = _as_bool(ui.get("ui_multiselect_exit_after_add"))
        if b is not None:
            _ui_multiselect_exit_after_add = b
    if "ui_multiselect_double_esc" in ui:
        b = _as_bool(ui.get("ui_multiselect_double_esc"))
        if b is not None:
            _ui_multiselect_double_esc = b
    if "ui_toast_info_base" in ui:
        _ui_toast_info_base = _normalize_ui_toast_seconds(
            ui.get("ui_toast_info_base"), 2, 1, 20
        )
    if "ui_toast_info_max" in ui:
        _ui_toast_info_max = _normalize_ui_toast_seconds(
            ui.get("ui_toast_info_max"), 20, 1, 60
        )
    if "ui_toast_warn_base" in ui:
        _ui_toast_warn_base = _normalize_ui_toast_seconds(
            ui.get("ui_toast_warn_base"), 5, 1, 30
        )
    if "ui_toast_warn_max" in ui:
        _ui_toast_warn_max = _normalize_ui_toast_seconds(
            ui.get("ui_toast_warn_max"), 30, 1, 120
        )
    if _ui_toast_info_max < _ui_toast_info_base:
        _ui_toast_info_max = _ui_toast_info_base
    if _ui_toast_warn_max < _ui_toast_warn_base:
        _ui_toast_warn_max = _ui_toast_warn_base
    if "ui_tool_panel_open" in ui:
        b = _as_bool(ui.get("ui_tool_panel_open"))
        if b is not None:
            _ui_tool_panel_open = b
            _ui_tool_panel_open_explicit = b
    if "ui_tool_panel_width" in ui:
        _ui_tool_panel_width = _normalize_ui_tool_panel_width(
            ui.get("ui_tool_panel_width")
        )
    legacy_blacklist_cfg = _version_below_v2_welcome(_settings_wsmc_version)
    if "delete_blacklist" in common:
        # _put_raw_pair 已去引号，此处多为 JSON 字符串
        loaded_bl = _normalize_delete_blacklist(common.get("delete_blacklist"))
        if legacy_blacklist_cfg:
            _delete_blacklist = _normalize_delete_blacklist(
                _default_delete_blacklist() + loaded_bl
            )
        else:
            _delete_blacklist = loaded_bl
    elif legacy_blacklist_cfg:
        _delete_blacklist = _default_delete_blacklist()
    if "pinned_snapshots" in common:
        _pinned_snapshots = _normalize_pinned_snapshots(common.get("pinned_snapshots"))
    if "snapshot_order" in common:
        _snapshot_order = _normalize_snapshot_order(common.get("snapshot_order"))
    if "snapshot_sort" in common:
        _snapshot_sort = _normalize_snapshot_sort(_as_str(common.get("snapshot_sort"), "time-desc"))
    if needs_tree_style_persist:
        try:
            _persist()
        except OSError as exc:
            applog.warn(
                "persist normalized ui_tree_style failed"
                f" | reason={type(exc).__name__}"
            )

def _settings_payload(*, wsmc_version: str | None = None) -> dict:
    """当前内存设置（写 YAML / API 共用）。"""
    ver = (
        _version.normalize_version(wsmc_version)
        if wsmc_version is not None
        else (_settings_wsmc_version or _version.__version__)
    )
    return {
        "wsmc_version": ver or _version.__version__,
        "last_app_version": _last_app_version,
        "ui_v2_welcome_seen": bool(_ui_v2_welcome_seen),
        "ui_feedback_v1_done": bool(_ui_feedback_v1_done),
        "mft_procs": _mft_procs,
        "drives": _drive_perf_to_yaml(_drive_perf),
        "perf_tests": _perf_tests_to_yaml(_perf_tests),
        "scan_workers": _scan_workers,
        "compress_snapshots": _compress_snapshots,
        "use_mft": _use_mft,
        "search_memory_index": _search_memory_index,
        "temp_cleanup": _temp_cleanup,
        "auto_check_updates": bool(_auto_check_updates),
        "perf_prompt": bool(_perf_prompt),
        "remember_window_size": bool(_remember_window_size),
        "close_action": _normalize_close_action(_close_action),
        "tray_keep_alive": bool(_tray_keep_alive),
        "path_picker_mode": _normalize_path_picker_mode(_path_picker_mode),
        "cli_auto_approve_danger": bool(_cli_auto_approve_danger),
        "ai_gui_allow_danger": bool(_ai_gui_allow_danger),
        "safety_risk_prompt": bool(_safety_risk_prompt),
        "cli_confirm_timeout": _clamp_cli_confirm_timeout(_cli_confirm_timeout),
        "window_width": int(_window_width),
        "window_height": int(_window_height),
        "log_sanitize": _log_sanitize,
        "log_level": _normalize_log_level(_log_level),
        "dev_tools": bool(_dev_tools),
        "lang": _lang,
        "theme": _theme,
        "snapshot_dir": _snapshot_dir,
        "delete_blacklist": list(_delete_blacklist or []),
        "pinned_snapshots": list(_pinned_snapshots or []),
        "snapshot_order": list(_snapshot_order or []),
        "snapshot_sort": _normalize_snapshot_sort(_snapshot_sort),
        "size_source": _size_source,
        "ui_version": _normalize_ui_version(_ui_version),
        "ui_custom_titlebar": bool(_ui_custom_titlebar),
        "ui_tree_style": _normalize_ui_tree_style(_ui_tree_style),
        "ui_tree_anim": _normalize_ui_tree_anim(_ui_tree_anim),
        "ui_reduce_motion": bool(_ui_reduce_motion),
        "ui_anim_speed": _normalize_ui_anim_speed(_ui_anim_speed),
        "ui_colors": copy.deepcopy(_ui_colors or {}),
        "ui_presets": copy.deepcopy(_ui_presets or []),
        "ui_parent_row_bg": _ui_parent_row_bg,
        "ui_parent_row_dim": _ui_parent_row_dim,
        "ui_hover_group_outline": _ui_hover_group_outline,
        "ui_hover_group_min": _ui_hover_group_min,
        "ui_tree_guide": _ui_tree_guide,
        "ui_parent_sep": _ui_parent_sep,
        "ui_multiselect_exit_after_add": _ui_multiselect_exit_after_add,
        "ui_multiselect_double_esc": _ui_multiselect_double_esc,
        "ui_toast_info_base": _ui_toast_info_base,
        "ui_toast_info_max": _ui_toast_info_max,
        "ui_toast_warn_base": _ui_toast_warn_base,
        "ui_toast_warn_max": _ui_toast_warn_max,
        "ui_tool_panel_open": _ui_tool_panel_open,
        "ui_tool_panel_width": _ui_tool_panel_width,
    }


def _persist() -> None:
    """把当前内存全部设置写回 YAML（改设置后自动调用）。

    若本次会话曾从损坏的 settings.yaml 恢复，写之前先确认损坏副本仍在；
    做不出副本时抛出 OSError，宁可写入失败也不覆盖唯一原件。
    清空应用数据后不再写盘，否则窗口尺寸延迟保存之类的后台动作会把刚删掉
    的数据目录和设置文件重新建出来。
    """
    global _settings_wsmc_version
    if _data_wiped:
        return
    if not _app_data_root:
        _safe_app_base_path()
    # 取快照与写盘要作为一个整体：否则测试结果落盘与设置保存两路各自取快照时，
    # 后写的那份可能带着旧值，把先写的新值盖掉。
    cur_ver = _version.__version__
    with _SETTINGS_PERSIST_LOCK:
        _ensure_corrupt_settings_backup()
        _write_settings_yaml(settings_path(), _settings_payload(wsmc_version=cur_ver))
        _settings_wsmc_version = cur_ver


def _set_persisted_attr(
    attr_name: str,
    new_val: Any,
    *,
    rollback_on_oserror: bool = True,
) -> Any:
    """在 ``_SETTINGS_PERSIST_LOCK`` 下原子更新单个全局设置并落盘，失败时默认回滚。"""
    if not _app_data_root:
        _safe_app_base_path()
    g = globals()
    with _SETTINGS_PERSIST_LOCK:
        old_val = g[attr_name]
        if new_val != old_val:
            g[attr_name] = (
                copy.deepcopy(new_val)
                if isinstance(new_val, (dict, list))
                else new_val
            )
            try:
                _persist()
            except OSError:
                if rollback_on_oserror:
                    g[attr_name] = old_val
                raise
            except Exception:
                g[attr_name] = old_val
                raise
        val = g[attr_name]
        return copy.deepcopy(val) if isinstance(val, (dict, list)) else val


def get_settings_wsmc_version() -> str:
    """返回 ``settings.yaml`` 记录的最后修改版本号；未加载或历史旧配置未记录时为空串。"""
    return _settings_wsmc_version


def get_last_app_version() -> str:
    """返回用户上次确认/使用的软件版本号（全新用户为当前版本，历史升级用户保留旧版本或空串）。"""
    return _last_app_version


def get_ui_v2_welcome_seen() -> bool:
    """返回 1.2.5 新版 UI 升级提示是否已读（全新用户默认 True）。"""
    return bool(_ui_v2_welcome_seen)


def should_show_v2_welcome() -> bool:
    """是否应弹出 1.2.5 新版 UI 升级欢迎提示。

    仅当当前界面版本为 ``v2``、未读过提示、且记录的版本缺失或严格小于 ``1.2.5`` 时返回 True；
    全新用户、已读用户、以及已切回 ``v1`` 的用户一律返回 False。
    """
    if _normalize_ui_version(_ui_version) != "v2":
        return False
    if _ui_v2_welcome_seen:
        return False
    return _version_below_v2_welcome(_last_app_version)


def dismiss_v2_welcome(*, rollback_on_oserror: bool = True) -> dict:
    """标记用户已阅 1.2.5 新版 UI 升级提示，并将 ``last_app_version`` 持久化为当前版本。"""
    global _last_app_version, _ui_v2_welcome_seen
    if not _app_data_root:
        _safe_app_base_path()
    cur_ver = _version.__version__
    with _SETTINGS_PERSIST_LOCK:
        old_ver = _last_app_version
        old_seen = _ui_v2_welcome_seen
        _last_app_version = cur_ver
        _ui_v2_welcome_seen = True
        try:
            _persist()
        except OSError:
            if rollback_on_oserror:
                _last_app_version = old_ver
                _ui_v2_welcome_seen = old_seen
            raise
        except Exception:
            _last_app_version = old_ver
            _ui_v2_welcome_seen = old_seen
            raise
        return {
            "ok": True,
            "last_app_version": _last_app_version,
            "ui_v2_welcome_seen": bool(_ui_v2_welcome_seen),
            "should_show_v2_welcome": should_show_v2_welcome(),
        }


def get_ui_feedback_v1_done() -> bool:
    """返回「新版 / 旧版界面偏好」一次性反馈是否已提交或关闭。"""
    return bool(_ui_feedback_v1_done)


def set_ui_feedback_v1_done(done: bool = True, *, rollback_on_oserror: bool = True) -> dict:
    """持久化一次性 UI 偏好反馈的完成/关闭标记（新版与旧版界面共享）。"""
    global _ui_feedback_v1_done
    if not _app_data_root:
        _safe_app_base_path()
    target = bool(done)
    with _SETTINGS_PERSIST_LOCK:
        old = _ui_feedback_v1_done
        _ui_feedback_v1_done = target
        try:
            _persist()
        except OSError:
            if rollback_on_oserror:
                _ui_feedback_v1_done = old
            raise
        except Exception:
            _ui_feedback_v1_done = old
            raise
        return {
            "ok": True,
            "ui_feedback_v1_done": bool(_ui_feedback_v1_done),
        }


def reload_settings_from_disk() -> None:
    """从默认路径的 ``settings.yaml`` 重新加载。

    无文件则不改动内存；有文件则按键覆盖，缺项保留当前/默认值。
    读取失败时先备份损坏副本，再按空配置继续。
    """
    path = settings_path()
    with _SETTINGS_PERSIST_LOCK:
        had_traces = _has_existing_usage_traces(os.path.dirname(path))
        data = _recover_settings_document(path)
        _apply_loaded(data, had_existing_traces=had_traces)


# 模块加载时不读设置、不创建目录。启动入口先确定当前运行账户的数据目录并
# 验证访问，再由 initialize_storage 读取设置，避免把数据写进未经验证的位置。


def get_scan_workers() -> int:
    """返回当前生效的扫描线程数（默认 :func:`default_scan_workers`）。"""
    return _scan_workers


def _auto_mft_procs() -> int:
    """按核数估一个解析进程数，上限取与解析侧同一个值。

    真正的解析进程数还要看记录量（每进程至少五万条），设置页拿不到记录量，
    所以这里给出的是上限，界面按它估算内存。
    """
    cpu = max(1, os.cpu_count() or 1)
    return max(1, min(_MFT_PROCS_MAX, cpu - 1 if cpu > 1 else 1))


def _drive_key(drive: str) -> str:
    """把盘符根路径归一成单字母盘符，取不到字母时返回空串。"""
    text = str(drive or "").strip().upper()
    return text[:1] if text[:1].isalpha() else ""


def get_drive_perf(drive: str) -> dict:
    """取某个盘单独保存的性能参数，没有单独设置过的盘返回全 0。

    三项里的 0 表示跟随默认，界面据此显示「默认」而不是具体数值。
    """
    key = _drive_key(drive)
    item = _drive_perf.get(key) if key else None
    if not item:
        return {"mft_read": 0, "dir_threads": 0, "mft_procs": 0}
    return {
        "mft_read": int(item.get("mft_read") or 0),
        "dir_threads": int(item.get("dir_threads") or 0),
        "mft_procs": int(item.get("mft_procs") or 0),
    }


def _perf_test_kinds(item) -> dict:
    """把一条记录整理成 {procs, threads} 两组，兼容旧版只存一组的结构。"""
    if not isinstance(item, dict):
        return {}
    if "procs" in item or "threads" in item:
        return {
            "procs": dict(item.get("procs") or {}) if item.get("procs") else {},
            "threads": dict(item.get("threads") or {}) if item.get("threads") else {},
        }
    mode = item.get("mode")
    if mode == "procs":
        return {"procs": dict(item), "threads": {}}
    if mode == "threads":
        return {"procs": {}, "threads": dict(item)}
    return {}


def get_perf_test(drive: str) -> dict:
    """取某个盘上一次测试的结果，返回 {procs, threads} 两组，没测过就是空字典。"""
    key = _drive_key(drive)
    if not key:
        return {}
    return _perf_test_kinds(_perf_tests.get(key))


def get_perf_tests() -> dict:
    """取全部盘的测试结果，盘符为键，每项含 procs 与 threads 两组。"""
    out = {}
    for key, item in _perf_tests.items():
        kinds = _perf_test_kinds(item)
        if kinds:
            out[key] = kinds
    return out


def save_perf_test(drive: str, data: dict) -> bool:
    """把一次测试结果记到对应盘上并立即写盘。

    一次测试会同时得到处理进程数与目录遍历线程两组结果，两组分开存放，
    重测其中一组不会把另一组抹掉。实测数据不属于待确认的修改，
    测完就存下来，否则用户本次不改任何设置、关掉再打开就白测了。
    按盘参数仍然只在他点保存时写盘。
    """
    global _settings_wsmc_version
    key = _drive_key(drive)
    if not key or not isinstance(data, dict) or not data:
        return False
    kinds = _perf_test_kinds(data)
    if not kinds:
        return False
    # 先取路径：这一步会初始化存储，首次调用会把设置从文件重载一遍，
    # 若放在写入内存之后再取，刚写进去的结果会被重载覆盖掉。
    path = settings_path()
    stamp = int(time.time())
    with _SETTINGS_PERSIST_LOCK:
        if _data_wiped:
            return False
        current = _perf_test_kinds(_perf_tests.get(key))
        merged = {
            "procs": current.get("procs") or {},
            "threads": current.get("threads") or {},
        }
        for kind in ("procs", "threads"):
            item = kinds.get(kind) or {}
            if item:
                merged[kind] = dict(item, tested_at=stamp)
        had_prev = key in _perf_tests
        prev_val = copy.deepcopy(_perf_tests.get(key))
        _perf_tests[key] = merged
        try:
            # 与 _persist 同一套前置条件：清空数据后不再重建目录，
            # 曾从损坏文件恢复过就先确认副本还在，做不出副本宁可不写。
            _ensure_corrupt_settings_backup()
            # 一次测试可能跑两分多钟，期间用户可能换了数据文件夹；
            # 这时按旧路径写盘会把刚移走的目录重建出来，干脆放弃本次落盘。
            # 比路径用同一个目录判断，大小写或斜杠写法不同不算换过地方。
            if not _same_dir(settings_path(), path):
                if had_prev:
                    _perf_tests[key] = prev_val
                else:
                    _perf_tests.pop(key, None)
                return False
            # 磁盘已有可读设置时，先合并磁盘上的最新 perf_tests 再仅更新这一行，
            # 避免测速进程把另一进程（如开着的桌面窗口）刚保存的其他设置覆盖回旧值。
            disk_doc, disk_err = _read_settings_yaml(path)
            raw_disk_ver = (
                (
                    disk_doc.get("wsmc_version")
                    if "wsmc_version" in disk_doc
                    else _common_view(disk_doc).get("wsmc_version")
                )
                if disk_doc
                else None
            )
            disk_ver = (
                _version.normalize_version(_as_str(raw_disk_ver, ""))
                if raw_disk_ver is not None
                else ""
            )
            disk_upgraded = bool(disk_doc and not _version_below_v2_welcome(disk_ver))
            disk_has_welcome_seen = bool(
                disk_doc
                and (
                    "ui_v2_welcome_seen" in _ui_view(disk_doc)
                    or "ui_v2_welcome_seen" in _common_view(disk_doc)
                )
            )
            if (
                not disk_err
                and disk_doc
                and disk_upgraded
                and (_ui_v2_welcome_seen or disk_has_welcome_seen)
            ):
                disk_perf = _perf_tests_from_yaml(
                    _common_view(disk_doc).get("perf_tests")
                )
                disk_drive = _perf_test_kinds(disk_perf.get(key))
                merged_disk = {
                    "procs": disk_drive.get("procs") or merged.get("procs") or {},
                    "threads": disk_drive.get("threads") or merged.get("threads") or {},
                }
                for kind in ("procs", "threads"):
                    item = kinds.get(kind) or {}
                    if item:
                        merged_disk[kind] = dict(item, tested_at=stamp)
                disk_perf[key] = merged_disk
                _perf_tests[key] = merged_disk
                cur_ver = _version.__version__
                if _patch_settings_yaml_perf_tests(
                    path, _perf_tests_to_yaml(disk_perf), wsmc_version=cur_ver
                ):
                    _settings_wsmc_version = cur_ver
                    return True
            cur_ver = _version.__version__
            _write_settings_yaml(path, _settings_payload(wsmc_version=cur_ver))
            _settings_wsmc_version = cur_ver
        except OSError as exc:
            if had_prev:
                _perf_tests[key] = prev_val
            else:
                _perf_tests.pop(key, None)
            applog.warn("save perf test failed | %s" % exc)
            return False
    return True


def get_drive_effective(drive: str) -> dict:
    """把某个盘的参数补成扫描时真正使用的数值。

    MFT 读取线程没单独设过就用 1；目录遍历线程没设过就用全局扫描线程数；
    处理进程数没设过就用全局值，全局值为 0 时交给解析侧按核数推导。
    """
    raw = get_drive_perf(drive)
    return {
        "mft_read": raw["mft_read"] or 1,
        "dir_threads": raw["dir_threads"] or _scan_workers,
        "mft_procs": raw["mft_procs"] or _mft_procs,
    }


def resolve_scan_params(
    root: str,
    *,
    use_mft: bool | None = None,
    workers: int | None = None,
    mft_procs: int | None = None,
    mft_read: int | None = None,
) -> dict[str, Any]:
    """统一合并单盘性能参数与全局默认扫描参数。

    供主扫描、子进程 worker、反查链接扫盘、命令行扫描等所有扫盘入口共用，
    保证机械盘保护与单盘微调在每条入口一致生效。
    """
    perf = (
        get_drive_effective(root)
        if root
        else {
            "mft_read": 1,
            "dir_threads": _scan_workers,
            "mft_procs": _mft_procs,
        }
    )
    eff_workers = (
        int(workers)
        if (workers is not None and int(workers) > 0)
        else int(perf.get("dir_threads") or get_scan_workers() or 1)
    )
    eff_mft_procs = (
        int(mft_procs)
        if (mft_procs is not None and int(mft_procs) > 0)
        else int(perf.get("mft_procs") or 0)
    )
    eff_mft_read = (
        int(mft_read)
        if (mft_read is not None and int(mft_read) > 0)
        else int(perf.get("mft_read") or 1)
    )
    eff_use_mft = get_use_mft() if use_mft is None else bool(use_mft)
    return {
        "workers": eff_workers,
        "mft_procs": eff_mft_procs,
        "mft_read": eff_mft_read,
        "use_mft": eff_use_mft,
        "no_mft": not eff_use_mft,
    }


def set_drive_perf(drive: str, *, mft_read=None, dir_threads=None, mft_procs=None) -> dict:
    """写入某个盘的参数，传 None 的项保持原样，写 0 表示回到跟随默认。"""
    key = _drive_key(drive)
    if not key:
        return {}
    with _SETTINGS_PERSIST_LOCK:
        item = dict(_drive_perf.get(key) or {"mft_read": 1, "dir_threads": 0, "mft_procs": 0})
        if mft_read is not None:
            item["mft_read"] = _clamp_mft_read(mft_read)
        if dir_threads is not None:
            item["dir_threads"] = _clamp_workers(dir_threads) if int(dir_threads) else 0
        if mft_procs is not None:
            item["mft_procs"] = _clamp_mft_procs(mft_procs)
        _drive_perf[key] = item
        return dict(item)


def clear_drive_perf(drive: str) -> None:
    """删掉某个盘的单独设置，回到跟随默认。"""
    with _SETTINGS_PERSIST_LOCK:
        _drive_perf.pop(_drive_key(drive), None)


def get_mft_procs() -> int:
    """返回设置的解析进程数；0 表示按核数自动。"""
    return _mft_procs


def set_scan_workers(n: int) -> int:
    """设置扫描线程数（越界收拢），返回生效值；值变化时写 YAML。"""
    return int(_set_persisted_attr("_scan_workers", _clamp_workers(n)))


def get_compress_snapshots() -> bool:
    """返回是否在扫描完成后压缩快照（默认 True）。"""
    return _compress_snapshots


def set_compress_snapshots(enabled: bool) -> bool:
    """设置是否压缩快照；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_compress_snapshots", bool(enabled)))


def get_use_mft() -> bool:
    """是否对盘符根 NTFS 尝试 MFT 快路径（默认 True）。"""
    return _use_mft


def set_use_mft(enabled: bool) -> bool:
    """设置是否尝试 MFT；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_use_mft", bool(enabled)))


def get_search_memory_index() -> bool:
    """是否在打开搜索时预热内存索引（默认 True）。"""
    return _search_memory_index


def set_search_memory_index(enabled: bool) -> bool:
    """设置是否使用搜索内存索引；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_search_memory_index", bool(enabled)))


def get_temp_cleanup() -> bool:
    """是否自动清理对比解压产生的临时文件（默认 True）。"""
    return _temp_cleanup


def set_temp_cleanup(enabled: bool) -> bool:
    """设置是否自动清理临时解压文件；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_temp_cleanup", bool(enabled)))


def get_auto_check_updates() -> bool:
    """是否在启动时后台检查更新（默认 True）。"""
    return bool(_auto_check_updates)


def set_auto_check_updates(enabled: bool) -> bool:
    """设置是否自动检查更新；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_auto_check_updates", bool(enabled)))


def get_perf_prompt() -> bool:
    """启动时是否提示去做一次性能测试（默认 True）。"""
    return bool(_perf_prompt)


def get_remember_window_size() -> bool:
    """是否记住窗口大小（写入 settings.yaml）。"""
    return bool(_remember_window_size)


def set_remember_window_size(enabled: bool) -> bool:
    """设置是否记住窗口大小；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_remember_window_size", bool(enabled)))


def _normalize_close_action(value: object) -> str:
    s = str(value or "").strip().lower()
    return s if s in ("ask", "tray", "exit") else "ask"


def get_close_action() -> str:
    """关闭主窗口时的行为：``ask`` / ``tray`` / ``exit``（默认 ``ask``）。"""
    return _normalize_close_action(_close_action)


def set_close_action(action: str) -> str:
    """设置关闭主窗口时的行为；值变化时写 YAML。"""
    return str(_set_persisted_attr("_close_action", _normalize_close_action(action)))


def get_tray_keep_alive() -> bool:
    """最小化到托盘时是否保留并休眠窗口以实现秒开（默认关闭）。"""
    return bool(_tray_keep_alive)


def set_tray_keep_alive(enabled: bool) -> bool:
    """设置最小化到托盘时是否休眠保活窗口；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_tray_keep_alive", bool(enabled)))


def _normalize_path_picker_mode(value: object) -> str:
    s = str(value or "").strip().lower()
    return "native" if s == "native" else "builtin"


def get_path_picker_mode() -> str:
    """路径选择器模式：``builtin``（软件内置，默认）/ ``native``（系统默认）。"""
    return _normalize_path_picker_mode(_path_picker_mode)


def set_path_picker_mode(mode: str) -> str:
    """设置路径选择器模式；值变化时写 YAML。"""
    return str(_set_persisted_attr("_path_picker_mode", _normalize_path_picker_mode(mode)))


def get_cli_auto_approve_danger() -> bool:
    """是否允许外部 CLI 免确认直接执行高危写操作（默认 False）。"""
    return bool(_cli_auto_approve_danger)


def set_cli_auto_approve_danger(enabled: bool) -> bool:
    """设置是否允许外部 CLI 免确认执行高危操作；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_cli_auto_approve_danger", bool(enabled)))


def get_ai_gui_allow_danger() -> bool:
    """是否允许 AI 操控界面直接点击业务高危操作按钮（默认 False）。"""
    return bool(_ai_gui_allow_danger)


def set_ai_gui_allow_danger(enabled: bool) -> bool:
    """设置是否允许 AI 操控界面执行危险操作；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_ai_gui_allow_danger", bool(enabled)))


def get_safety_risk_prompt() -> bool:
    """启动主界面或外部 CLI 首次调用前是否显示数据安全风险确认窗（默认 True）。"""
    return bool(_safety_risk_prompt)


def set_safety_risk_prompt(enabled: bool) -> bool:
    """设置数据安全风险确认窗开关；值变化时写 YAML。"""
    return bool(_set_persisted_attr("_safety_risk_prompt", bool(enabled)))


def get_cli_confirm_timeout() -> int:
    """外部命令行触发桌面确认弹窗时的最长等待超时秒数（15–600，默认 180）。"""
    return _clamp_cli_confirm_timeout(_cli_confirm_timeout)


def set_cli_confirm_timeout(seconds: int) -> int:
    """设置外部命令行确认弹窗超时秒数；值变化时写 YAML。"""
    return int(_set_persisted_attr("_cli_confirm_timeout", _clamp_cli_confirm_timeout(seconds)))


def get_window_size() -> tuple[int, int]:
    """当前记住的窗口宽高（逻辑像素）；未记住过时可能为 (0, 0)。"""
    return int(_window_width), int(_window_height)


def has_saved_window_size() -> bool:
    """是否已有可用的记住尺寸（关闭「记住」后启动不用它）。"""
    w, h = int(_window_width), int(_window_height)
    return w >= 820 and h >= 560


def set_window_size(width: int, height: int, *, persist: bool = True) -> tuple[int, int]:
    """更新记住的窗口尺寸；``persist=True`` 且开启记住时写 YAML。

    防抖由调用方负责（尺寸稳定后再调本函数）。
    """
    global _window_width, _window_height
    if persist and not _app_data_root:
        _safe_app_base_path()
    w, h = _normalize_window_size(width, height)
    with _SETTINGS_PERSIST_LOCK:
        old_w, old_h = int(_window_width), int(_window_height)
        changed = w != old_w or h != old_h
        _window_width, _window_height = w, h
        if persist and _remember_window_size and changed:
            try:
                _persist()
            except Exception:
                _window_width, _window_height = old_w, old_h
                raise
        return w, h


def get_tool_panel_open() -> bool:
    """右侧工具侧栏是否展开。"""
    return bool(_ui_tool_panel_open)


def set_tool_panel_open(enabled: bool) -> bool:
    """设置侧栏展开状态；值变化时写 YAML。"""
    global _ui_tool_panel_open, _ui_tool_panel_open_explicit
    if not _app_data_root:
        _safe_app_base_path()
    val = bool(enabled)
    with _SETTINGS_PERSIST_LOCK:
        old_open, old_exp = _ui_tool_panel_open, _ui_tool_panel_open_explicit
        # explicit 为 None 时也要写一次，把老配置升级成显式记录
        if old_exp is None or val != bool(old_open):
            _ui_tool_panel_open = val
            _ui_tool_panel_open_explicit = val
            try:
                _persist()
            except Exception:
                _ui_tool_panel_open, _ui_tool_panel_open_explicit = old_open, old_exp
                raise
        return bool(_ui_tool_panel_open)


def get_tool_panel_width() -> int:
    """右侧工具侧栏宽度（像素，240-640）。"""
    return int(_ui_tool_panel_width)


def set_tool_panel_width(px: int) -> int:
    """设置侧栏宽度；夹到 240-640，值变化时写 YAML。"""
    return int(_set_persisted_attr("_ui_tool_panel_width", _normalize_ui_tool_panel_width(px)))


def has_explicit_tool_panel_open() -> bool:
    """YAML 里是否写过侧栏展开状态；为假说明是升级前的老配置。"""
    return _ui_tool_panel_open_explicit is not None


def migrate_tool_panel_state(open: bool, width: int) -> None:
    """把老版本 localStorage 里的侧栏状态搬进 YAML，只做一次。

    仅当 ``_ui_tool_panel_open_explicit`` 为 None（YAML 没写过该键）时执行。
    同时把 ``window_width`` 从老语义（当前实际宽度）折算成新语义
    （侧栏展开时的宽度），避免老用户升级后窗口宽度跳变。
    """
    global _ui_tool_panel_open, _ui_tool_panel_open_explicit, _ui_tool_panel_width
    global _window_width, _window_height
    if not _app_data_root:
        _safe_app_base_path()
    with _SETTINGS_PERSIST_LOCK:
        if _ui_tool_panel_open_explicit is not None:
            return
        old_open = _ui_tool_panel_open
        old_exp = _ui_tool_panel_open_explicit
        old_pw = _ui_tool_panel_width
        old_ww, old_wh = _window_width, _window_height
        _ui_tool_panel_open = bool(open)
        _ui_tool_panel_open_explicit = _ui_tool_panel_open
        _ui_tool_panel_width = _normalize_ui_tool_panel_width(width)
        if has_saved_window_size():
            _window_width, _window_height = _normalize_window_size(
                wingeom.to_stored_width(
                    _window_width,
                    panel_open=_ui_tool_panel_open,
                    panel_width=_ui_tool_panel_width,
                ),
                _window_height,
            )
        try:
            _persist()
        except Exception:
            _ui_tool_panel_open = old_open
            _ui_tool_panel_open_explicit = old_exp
            _ui_tool_panel_width = old_pw
            _window_width, _window_height = old_ww, old_wh
            raise


def get_delete_blacklist() -> list[dict[str, str]]:
    """删除黑名单副本：``[{path, mode}, ...]``。"""
    return [dict(x) for x in (_delete_blacklist or [])]


def set_delete_blacklist(entries) -> list[dict[str, str]]:
    """规范化并写入删除黑名单；值变化时落盘。"""
    res = _set_persisted_attr("_delete_blacklist", _normalize_delete_blacklist(entries))
    return [dict(x) for x in (res or [])]


def get_pinned_snapshots() -> list[str]:
    """置顶快照路径副本，按置顶先后的顺序。"""
    return list(_pinned_snapshots or [])


def set_pinned_snapshots(paths) -> list[str]:
    """整体替换置顶列表；值变化时落盘。"""
    return list(_set_persisted_attr("_pinned_snapshots", _normalize_pinned_snapshots(paths)) or [])


def get_snapshot_order() -> list[str]:
    """手动排序快照路径列表副本。"""
    return list(_snapshot_order or [])


def set_snapshot_order(paths) -> list[str]:
    """整体替换手动快照顺序列表；值变化时落盘。"""
    return list(_set_persisted_attr("_snapshot_order", _normalize_snapshot_order(paths)) or [])


def get_snapshot_sort() -> str:
    """快照列表排序模式，默认 time-desc。"""
    return _normalize_snapshot_sort(_snapshot_sort)


def set_snapshot_sort(mode: str) -> str:
    """设置快照列表排序模式；值变化时落盘，返回生效值。"""
    return str(_set_persisted_attr("_snapshot_sort", _normalize_snapshot_sort(mode)))


def set_snapshot_order_and_sort(paths, sort_mode: str | None = None) -> tuple[list[str], str]:
    """原子更新手动快照顺序（及可选排序模式）并落盘，失败时统一回滚。"""
    global _snapshot_order, _snapshot_sort
    if not _app_data_root:
        _safe_app_base_path()
    new_order = _normalize_snapshot_order(paths)
    has_sort = sort_mode is not None
    new_sort = _normalize_snapshot_sort(sort_mode) if has_sort else _normalize_snapshot_sort(_snapshot_sort)
    with _SETTINGS_PERSIST_LOCK:
        old_order = list(_snapshot_order or [])
        old_sort = _snapshot_sort
        changed = (new_order != old_order) or (has_sort and new_sort != old_sort)
        if changed:
            _snapshot_order = list(new_order)
            if has_sort:
                _snapshot_sort = new_sort
            try:
                _persist()
            except Exception:
                _snapshot_order = old_order
                _snapshot_sort = old_sort
                raise
        return list(_snapshot_order or []), _normalize_snapshot_sort(_snapshot_sort)


def _rewrite_snapshot_path_list(
    items: list[str],
    *,
    old_path: str = "",
    new_path: str = "",
    old_dir: str = "",
    new_dir: str = "",
    filename_renames: dict[str, str] | None = None,
    remove_path: str = "",
    remove_dir: str = "",
    verify_migrated_under: bool = False,
) -> list[str]:
    """按移动/重命名/删除规则映射快照路径列表并保持原顺序去重。"""
    if not items:
        return []
    out: list[str] = []
    old_dir_abs = os.path.abspath(old_dir) if old_dir else ""
    new_dir_abs = os.path.abspath(new_dir) if new_dir else ""
    renames = {
        os.path.normcase(str(k)): str(v)
        for k, v in (filename_renames or {}).items()
        if k and v
    }
    for raw in items:
        p = str(raw or "").strip()
        if not p:
            continue
        if remove_path and fs_paths.same_path(p, remove_path):
            continue
        if remove_dir and fs_paths.is_under_path(p, remove_dir):
            continue
        mapped = p
        if old_path and new_path and fs_paths.same_path(p, old_path):
            mapped = os.path.abspath(new_path)
        elif (
            old_dir_abs
            and new_dir_abs
            and fs_paths.is_under_path(p, old_dir_abs)
            and not fs_paths.same_path(p, old_dir_abs)
        ):
            rel = os.path.relpath(os.path.abspath(p), old_dir_abs)
            if renames:
                rel_key = os.path.normcase(rel)
                if rel_key in renames:
                    rel = renames[rel_key]
            cand = os.path.join(new_dir_abs, rel)
            if not verify_migrated_under or os.path.isfile(cand) or not os.path.exists(p):
                mapped = cand
        out.append(mapped)
    return _normalize_snapshot_order(out)


def remap_snapshot_path_refs(
    *,
    old_path: str = "",
    new_path: str = "",
    old_dir: str = "",
    new_dir: str = "",
    filename_renames: dict[str, str] | None = None,
    remove_path: str = "",
    remove_dir: str = "",
) -> None:
    """在持久化锁下同步映射 snapshot_order 与 pinned_snapshots 中的路径引用。"""
    global _snapshot_order, _pinned_snapshots
    if not _app_data_root:
        _safe_app_base_path()
    with _SETTINGS_PERSIST_LOCK:
        old_order = list(_snapshot_order or [])
        old_pinned = list(_pinned_snapshots or [])
        new_order = _rewrite_snapshot_path_list(
            old_order,
            old_path=old_path,
            new_path=new_path,
            old_dir=old_dir,
            new_dir=new_dir,
            filename_renames=filename_renames,
            remove_path=remove_path,
            remove_dir=remove_dir,
        )
        new_pinned = _rewrite_snapshot_path_list(
            old_pinned,
            old_path=old_path,
            new_path=new_path,
            old_dir=old_dir,
            new_dir=new_dir,
            filename_renames=filename_renames,
            remove_path=remove_path,
            remove_dir=remove_dir,
        )
        if new_order == old_order and new_pinned == old_pinned:
            return
        _snapshot_order = new_order
        _pinned_snapshots = new_pinned
        try:
            _persist()
        except OSError as exc:
            _snapshot_order = old_order
            _pinned_snapshots = old_pinned
            applog.warn(f"remap snapshot path refs persist failed: {exc}")


def sync_deleted_folder_refs(
    base_dir: str,
    folder_name: str,
    *,
    move_out: bool,
    force: bool,
    result: dict | None = None,
) -> None:
    """在删除文件夹（移出或强删）成功后同步更新顺序与置顶列表路径。"""
    if not base_dir or not folder_name:
        return
    folder_dir = os.path.join(base_dir, folder_name)
    if move_out:
        renames = {
            r["from"]: r["to"]
            for r in ((result or {}).get("renamed") or [])
            if isinstance(r, dict) and r.get("from") and r.get("to")
        }
        remap_snapshot_path_refs(
            old_dir=folder_dir,
            new_dir=base_dir,
            filename_renames=renames,
        )
    elif force:
        remap_snapshot_path_refs(remove_dir=folder_dir)


def get_log_sanitize() -> bool:
    """写入应用日志时是否脱敏绝对路径（默认 True）。"""
    return bool(_log_sanitize)


def is_log_sanitize_explicit() -> bool:
    """``settings.yaml`` / 设置页是否显式写过 ``log_sanitize``。

    False 时启动可用环境变量 ``WSMC_LOG_SANITIZE`` 兜底。
    """
    return _log_sanitize_explicit is not None


def set_log_sanitize(enabled: bool) -> bool:
    """设置日志路径脱敏；值变化时写 YAML（此后视为显式设定）。"""
    global _log_sanitize, _log_sanitize_explicit
    if not _app_data_root:
        _safe_app_base_path()
    new = bool(enabled)
    with _SETTINGS_PERSIST_LOCK:
        old_val, old_exp = _log_sanitize, _log_sanitize_explicit
        if new != old_val or old_exp is None:
            _log_sanitize = new
            _log_sanitize_explicit = new
            try:
                _persist()
            except Exception:
                _log_sanitize, _log_sanitize_explicit = old_val, old_exp
                raise
        return _log_sanitize


def get_log_level() -> str:
    """应用日志最低等级（DEBUG|INFO|WARN|ERROR），默认 INFO。"""
    return _normalize_log_level(_log_level)


def get_dev_tools() -> bool:
    """启动时是否打开开发者工具；默认关闭。"""
    return bool(_dev_tools)


def is_log_level_explicit() -> bool:
    """``settings.yaml`` / 设置页是否显式写过 ``log_level``。

    False 时启动可用 ``WSMC_LOG_LEVEL`` / ``WSMC_DEBUG`` 兜底。
    """
    return _log_level_explicit is not None


def set_log_level(level: str) -> str:
    """设置日志最低等级；值变化或首次显式设定时写 YAML。"""
    global _log_level, _log_level_explicit
    if not _app_data_root:
        _safe_app_base_path()
    new = _normalize_log_level(level)
    with _SETTINGS_PERSIST_LOCK:
        old_val, old_exp = _log_level, _log_level_explicit
        if new != _normalize_log_level(old_val) or old_exp is None:
            _log_level = new
            _log_level_explicit = True
            try:
                _persist()
            except Exception:
                _log_level, _log_level_explicit = old_val, old_exp
                raise
        return _log_level


def get_lang() -> str:
    """界面语言（``zh`` / ``en``），供 YAML 与启动恢复。"""
    return _lang


def set_lang(lang: str, *, rollback_on_oserror: bool = True) -> str:
    """设置界面语言；值变化时写 YAML（默认写盘失败回滚内存）。"""
    return str(
        _set_persisted_attr(
            "_lang",
            _normalize_lang(lang),
            rollback_on_oserror=rollback_on_oserror,
        )
    )


def init_runtime_language(explicit_lang: str | None = None) -> str:
    """统一初始化运行时界面语言（不写盘）。

    若未传入显式语言且配置文档中未显式指定 ``lang``，则探测操作系统界面语言，
    同时同步更新 ``store`` 内存默认值与 ``core.i18n``。
    """
    global _lang
    if explicit_lang:
        lang = _normalize_lang(explicit_lang)
        _lang = lang
        i18n.set_lang(lang)
        return lang
    try:
        disk = load_settings_document()
    except OSError:
        disk = {}
    common = _common_view(disk) if isinstance(disk, dict) else {}
    if "lang" in common:
        lang = _normalize_lang(_lang)
    else:
        lang = _normalize_lang(i18n.detect_system_lang())
        _lang = lang
    i18n.set_lang(lang)
    return lang


def get_theme() -> str:
    """界面主题（``dark`` / ``light``）。"""
    return _theme


def get_ui_version() -> str:
    """界面版本（``v2`` / ``v1``）。"""
    return _normalize_ui_version(_ui_version)


def get_ui_custom_titlebar() -> bool:
    """是否使用新版自绘标题栏（仅在新版 UI ``v2`` 下生效）。"""
    return _normalize_ui_version(_ui_version) == "v2" and bool(_ui_custom_titlebar)


def set_theme(theme: str) -> str:
    """设置主题；值变化时写 YAML，返回生效后的值。"""
    return str(_set_persisted_attr("_theme", _normalize_theme(theme)))


def get_size_source() -> str:
    """文件大小来源（``actual`` 实际占用 / ``logical`` 逻辑占用）。"""
    return _size_source


def set_size_source(source: str) -> str:
    """设置文件大小来源；值变化时写 YAML，返回生效后的值。"""
    return str(_set_persisted_attr("_size_source", _normalize_size_source(source)))


def get_snapshot_dir() -> str:
    """当前生效的快照目录（自定义或内置；必要时创建并验证可写）。

    自定义目录不可用时不再回退内置目录：回退会让界面显示自定义路径、
    快照却写进内置目录，用户无法发现两边不一致。此时抛出
    :class:`SnapshotDirUnavailable`，由调用方给出可读错误。
    """
    if _snapshot_dir:
        reason = _probe_writable_dir(_snapshot_dir)
        if reason:
            raise SnapshotDirUnavailable(_snapshot_dir, reason)
        return _snapshot_dir
    path = builtin_snapshot_dir()
    reason = _probe_writable_dir(path)
    if reason:
        raise SnapshotDirUnavailable(path, reason)
    return path


def snapshot_dir_writable(path: str) -> str:
    """按当前运行账户验证指定目录可写；返回空串或失败原因。"""
    return _probe_writable_dir(path)


def get_snapshot_dir_configured() -> str:
    """用户配置的自定义路径；空串表示使用内置目录。"""
    return _snapshot_dir


def set_snapshot_dir(path: str | None) -> str:
    """设置快照存放目录。

    空 / None 恢复内置目录；非空路径会 abspath 并验证当前账户可写。
    验证失败或写入设置失败时抛出 OSError，内存中的目录回到原来值，
    界面不会显示成已生效。
    """
    global _snapshot_dir
    if not _app_data_root:
        _safe_app_base_path()
    raw = _normalize_snapshot_dir(path)
    with _SETTINGS_PERSIST_LOCK:
        old = _snapshot_dir
        if not raw:
            builtin = builtin_snapshot_dir()
            reason = _probe_writable_dir(builtin)
            if reason:
                raise SnapshotDirUnavailable(builtin, reason)
            if old:
                _snapshot_dir = ""
                try:
                    _persist()
                except Exception:
                    _snapshot_dir = old
                    raise
            return builtin
        reason = _probe_writable_dir(raw)
        if reason:
            raise SnapshotDirUnavailable(raw, reason)
        if raw != old:
            _snapshot_dir = raw
            try:
                _persist()
            except Exception:
                _snapshot_dir = old
                raise
        return _snapshot_dir


_APPLY_SETTINGS_STATE_KEYS = (
    "_settings_wsmc_version",
    "_last_app_version",
    "_ui_v2_welcome_seen",
    "_ui_feedback_v1_done",
    "_scan_workers",
    "_mft_procs",
    "_drive_perf",
    "_perf_tests",
    "_compress_snapshots",
    "_use_mft",
    "_search_memory_index",
    "_temp_cleanup",
    "_auto_check_updates",
    "_perf_prompt",
    "_remember_window_size",
    "_close_action",
    "_tray_keep_alive",
    "_path_picker_mode",
    "_cli_auto_approve_danger",
    "_ai_gui_allow_danger",
    "_safety_risk_prompt",
    "_cli_confirm_timeout",
    "_window_width",
    "_window_height",
    "_log_sanitize",
    "_log_sanitize_explicit",
    "_log_level",
    "_log_level_explicit",
    "_dev_tools",
    "_snapshot_dir",
    "_delete_blacklist",
    "_pinned_snapshots",
    "_snapshot_order",
    "_snapshot_sort",
    "_ui_version",
    "_ui_custom_titlebar",
    "_ui_tree_style",
    "_ui_tree_anim",
    "_ui_reduce_motion",
    "_ui_anim_speed",
    "_ui_colors",
    "_ui_presets",
    "_ui_parent_row_bg",
    "_ui_parent_row_dim",
    "_ui_hover_group_outline",
    "_ui_hover_group_min",
    "_ui_tree_guide",
    "_ui_parent_sep",
    "_ui_multiselect_exit_after_add",
    "_ui_multiselect_double_esc",
    "_ui_toast_info_base",
    "_ui_toast_info_max",
    "_ui_toast_warn_base",
    "_ui_toast_warn_max",
    "_ui_tool_panel_open",
    "_ui_tool_panel_open_explicit",
    "_ui_tool_panel_width",
    "_size_source",
    "_lang",
    "_theme",
)


def _capture_apply_settings_state() -> dict:
    """保存批量设置会改动的内存值，供写入失败时整体回滚。

    字典项要取副本：按盘参数与测试结果都是原地改的，
    存引用的话回滚到的就是已经被改过的内容。
    """
    g = globals()
    return {
        name: (
            copy.deepcopy(g[name])
            if isinstance(g[name], (dict, list))
            else g[name]
        )
        for name in _APPLY_SETTINGS_STATE_KEYS
    }


def _restore_apply_settings_state(state: dict) -> None:
    """恢复批量设置前的内存值。"""
    globals().update(state)


def apply_settings(
    payload: dict,
    progress: Callable[[dict], None] | None = None,
) -> dict:
    """一次性应用多条设置（供设置页点「完成」时统一提交）。

    先更新内存中的各项，再写 ``settings.yaml``（设置页提交即自动持久化）。
    忽略旧版 ``persist_settings`` 键。

    若 ``snapshot_dir`` 变更，会把**原目录**中的 ``.db``/``.dbz`` 迁到新目录。
    ``progress`` 会在迁移过程中被调用（见 :func:`migrate_snapshots`）。

    可识别键：``scan_workers``、``compress_snapshots``、``use_mft``、
    ``search_memory_index``、``temp_cleanup``、``remember_window_size``、
    ``window_width``、``window_height``、``log_sanitize``、``log_level``、
    ``snapshot_dir``（空串=内置目录）、``delete_blacklist``、
    ``pinned_snapshots``（置顶快照路径列表）、
    ``ui_parent_row_bg``、``ui_parent_row_dim``、``ui_hover_group_outline``、
    ``ui_hover_group_min``、``ui_tree_guide``、``ui_parent_sep``、
    ``ui_multiselect_exit_after_add``、``ui_multiselect_double_esc``、
    ``ui_toast_info_base``、``ui_toast_info_max``、``ui_toast_warn_base``、
    ``ui_toast_warn_max``、``ui_tool_panel_open``、``ui_tool_panel_width``。
    缺省键保持当前值。
    """
    global _settings_wsmc_version
    global _scan_workers, _mft_procs, _compress_snapshots, _use_mft
    global _search_memory_index
    global _remember_window_size, _window_width, _window_height, _close_action, _tray_keep_alive, _path_picker_mode
    global _cli_auto_approve_danger, _ai_gui_allow_danger, _safety_risk_prompt, _cli_confirm_timeout
    global _log_sanitize, _log_sanitize_explicit
    global _log_level, _log_level_explicit
    global _dev_tools
    global _snapshot_dir, _delete_blacklist
    global _pinned_snapshots, _snapshot_order, _snapshot_sort
    global _ui_version, _ui_custom_titlebar, _ui_tree_style, _ui_tree_anim
    global _ui_reduce_motion, _ui_anim_speed, _ui_colors, _ui_presets
    global _ui_parent_row_bg, _ui_parent_row_dim
    global _ui_hover_group_outline, _ui_hover_group_min, _ui_tree_guide, _ui_parent_sep
    global _ui_tool_panel_open, _ui_tool_panel_open_explicit, _ui_tool_panel_width
    global _ui_multiselect_exit_after_add, _ui_multiselect_double_esc
    global _ui_toast_info_base, _ui_toast_info_max, _ui_toast_warn_base, _ui_toast_warn_max
    global _temp_cleanup, _auto_check_updates, _perf_prompt
    global _size_source, _lang, _theme

    if not isinstance(payload, dict):
        payload = {}

    if not _app_data_root:
        _safe_app_base_path()

    # 先把新快照目录验证完再改内存：不可写时直接拒绝，不搬任何文件。
    prepared_snapshot_dir: str | None = None
    if "snapshot_dir" in payload:
        prepared_snapshot_dir = _normalize_snapshot_dir(payload.get("snapshot_dir"))
        target = prepared_snapshot_dir or builtin_snapshot_dir()
        reason = _probe_writable_dir(target)
        if reason:
            raise SnapshotDirUnavailable(target, reason)

    with _SETTINGS_PERSIST_LOCK:
        old_configured_snapshot_dir = _snapshot_dir
        try:
            old_snap_dir = get_snapshot_dir()
        except OSError:
            # 原快照目录不可用不妨碍保存一个已验证可写的新目录；
            # 没有可迁移的来源时按空目录处理。
            old_snap_dir = ""

    dir_changed = False
    new_snap_dir = ""
    if prepared_snapshot_dir is not None:
        new_snap_dir = prepared_snapshot_dir or builtin_snapshot_dir()
        dir_changed = not _same_dir(old_snap_dir, new_snap_dir)

    migrate_info: dict = {
        "moved": 0,
        "skipped": 0,
        "failed": 0,
        "errors": [],
        "total": 0,
    }
    # 耗时目录迁移放在锁外执行，避免阻塞其他实时配置写入；随后进入临界区原子提交与回滚
    if dir_changed:
        migrate_info = migrate_snapshots(old_snap_dir, new_snap_dir, progress=progress)

    with _SETTINGS_PERSIST_LOCK:
        saved_state = _capture_apply_settings_state()
        try:
            if "scan_workers" in payload:
                _scan_workers = _clamp_workers(payload["scan_workers"])
            if "mft_procs" in payload:
                _mft_procs = _clamp_mft_procs(payload["mft_procs"])
            if "drives" in payload:
                next_perf = _drive_perf_from_yaml(payload["drives"])
                # 合并语义：前端只提交真改过的盘，没提交的盘（比如暂时没解锁的加密卷）
                # 保持已存参数。某一项发 0 就是显式回到跟随默认。
                _drive_perf.update(next_perf)
            if "perf_tests" in payload:
                # 测试结果只存在本次设置里：用户点保存才随其它设置落盘，
                # 关掉设置页或点取消都不写配置文件。按盘合并，不清掉没提交的盘。
                next_tests = _perf_tests_from_yaml(payload["perf_tests"])
                if next_tests:
                    stamp = int(time.time())
                    for key, val in next_tests.items():
                        kinds = _perf_test_kinds(val)
                        if not kinds:
                            continue
                        merged: dict = {}
                        for kind in ("procs", "threads"):
                            group = kinds.get(kind) or {}
                            if group:
                                merged[kind] = dict(
                                    group, tested_at=group.get("tested_at") or stamp
                                )
                        if merged:
                            _perf_tests[key] = merged
            if "compress_snapshots" in payload:
                _compress_snapshots = bool(_as_bool(payload["compress_snapshots"], _compress_snapshots))
            if "use_mft" in payload:
                _use_mft = bool(_as_bool(payload["use_mft"], _use_mft))
            if "search_memory_index" in payload:
                _search_memory_index = bool(_as_bool(payload["search_memory_index"], _search_memory_index))
            if "temp_cleanup" in payload:
                _temp_cleanup = bool(_as_bool(payload["temp_cleanup"], _temp_cleanup))
            if "auto_check_updates" in payload:
                _auto_check_updates = bool(_as_bool(payload["auto_check_updates"], _auto_check_updates))
            if "perf_prompt" in payload:
                _perf_prompt = bool(_as_bool(payload["perf_prompt"], _perf_prompt))
            if "remember_window_size" in payload:
                _remember_window_size = bool(_as_bool(payload["remember_window_size"], _remember_window_size))
            if "close_action" in payload:
                _close_action = _normalize_close_action(payload.get("close_action"))
            if "tray_keep_alive" in payload:
                _tray_keep_alive = bool(
                    _as_bool(payload.get("tray_keep_alive"), _tray_keep_alive)
                )
            if "path_picker_mode" in payload:
                _path_picker_mode = _normalize_path_picker_mode(payload.get("path_picker_mode"))
            if "cli_auto_approve_danger" in payload:
                _cli_auto_approve_danger = bool(
                    _as_bool(payload.get("cli_auto_approve_danger"), _cli_auto_approve_danger)
                )
            if "ai_gui_allow_danger" in payload:
                _ai_gui_allow_danger = bool(
                    _as_bool(payload.get("ai_gui_allow_danger"), _ai_gui_allow_danger)
                )
            if "safety_risk_prompt" in payload:
                _safety_risk_prompt = bool(
                    _as_bool(payload.get("safety_risk_prompt"), _safety_risk_prompt)
                )
            if "cli_confirm_timeout" in payload:
                n = _as_int(payload.get("cli_confirm_timeout"))
                if n is not None:
                    _cli_confirm_timeout = _clamp_cli_confirm_timeout(n)
            if "window_width" in payload or "window_height" in payload:
                w = payload.get("window_width", _window_width)
                h = payload.get("window_height", _window_height)
                _window_width, _window_height = _normalize_window_size(w, h)
            if "log_sanitize" in payload:
                _log_sanitize = bool(_as_bool(payload["log_sanitize"], _log_sanitize))
                _log_sanitize_explicit = _log_sanitize
            if "log_level" in payload:
                _log_level = _normalize_log_level(payload.get("log_level"))
                _log_level_explicit = True
            if "dev_tools" in payload:
                _dev_tools = bool(_as_bool(payload["dev_tools"], _dev_tools))
            if "delete_blacklist" in payload:
                _delete_blacklist = _normalize_delete_blacklist(payload.get("delete_blacklist"))
            if "pinned_snapshots" in payload:
                _pinned_snapshots = _normalize_pinned_snapshots(payload.get("pinned_snapshots"))
            if "snapshot_order" in payload:
                _snapshot_order = _normalize_snapshot_order(payload.get("snapshot_order"))
            if "snapshot_sort" in payload:
                _snapshot_sort = _normalize_snapshot_sort(payload.get("snapshot_sort"))
            if "size_source" in payload:
                _size_source = _normalize_size_source(payload.get("size_source"))
            if "lang" in payload:
                _lang = _normalize_lang(payload.get("lang"))
            if "theme" in payload:
                _theme = _normalize_theme(payload.get("theme"))
            if "ui_version" in payload:
                _ui_version = _normalize_ui_version(payload.get("ui_version"))
            if "ui_custom_titlebar" in payload:
                _ui_custom_titlebar = bool(_as_bool(payload.get("ui_custom_titlebar"), _ui_custom_titlebar))
            if "ui_tree_style" in payload:
                _ui_tree_style = _normalize_ui_tree_style(payload.get("ui_tree_style"))
            if "ui_tree_anim" in payload:
                _ui_tree_anim = _normalize_ui_tree_anim(payload.get("ui_tree_anim"))
            if "ui_reduce_motion" in payload:
                _ui_reduce_motion = bool(_as_bool(payload.get("ui_reduce_motion"), _ui_reduce_motion))
            if "ui_anim_speed" in payload:
                _ui_anim_speed = _normalize_ui_anim_speed(payload.get("ui_anim_speed"))
            if "ui_colors" in payload:
                _ui_colors = _normalize_ui_colors(payload.get("ui_colors"))
            if "ui_presets" in payload:
                _ui_presets = _normalize_ui_presets(payload.get("ui_presets"))
            if "ui_parent_row_bg" in payload:
                _ui_parent_row_bg = bool(_as_bool(payload["ui_parent_row_bg"], _ui_parent_row_bg))
            if "ui_parent_row_dim" in payload:
                _ui_parent_row_dim = bool(_as_bool(payload["ui_parent_row_dim"], _ui_parent_row_dim))
            if "ui_hover_group_outline" in payload:
                _ui_hover_group_outline = bool(
                    _as_bool(payload["ui_hover_group_outline"], _ui_hover_group_outline)
                )
            if "ui_hover_group_min" in payload:
                _ui_hover_group_min = _normalize_ui_hover_group_min(payload.get("ui_hover_group_min"))
            if "ui_tree_guide" in payload:
                _ui_tree_guide = bool(_as_bool(payload["ui_tree_guide"], _ui_tree_guide))
            if "ui_parent_sep" in payload:
                _ui_parent_sep = bool(_as_bool(payload["ui_parent_sep"], _ui_parent_sep))
            if "ui_multiselect_exit_after_add" in payload:
                _ui_multiselect_exit_after_add = bool(
                    _as_bool(payload["ui_multiselect_exit_after_add"], _ui_multiselect_exit_after_add)
                )
            if "ui_multiselect_double_esc" in payload:
                _ui_multiselect_double_esc = bool(
                    _as_bool(payload["ui_multiselect_double_esc"], _ui_multiselect_double_esc)
                )
            if "ui_toast_info_base" in payload:
                _ui_toast_info_base = _normalize_ui_toast_seconds(
                    payload.get("ui_toast_info_base"), 2, 1, 20
                )
            if "ui_toast_info_max" in payload:
                _ui_toast_info_max = _normalize_ui_toast_seconds(
                    payload.get("ui_toast_info_max"), 20, 1, 60
                )
            if "ui_toast_warn_base" in payload:
                _ui_toast_warn_base = _normalize_ui_toast_seconds(
                    payload.get("ui_toast_warn_base"), 5, 1, 30
                )
            if "ui_toast_warn_max" in payload:
                _ui_toast_warn_max = _normalize_ui_toast_seconds(
                    payload.get("ui_toast_warn_max"), 30, 1, 120
                )
            if _ui_toast_info_max < _ui_toast_info_base:
                _ui_toast_info_max = _ui_toast_info_base
            if _ui_toast_warn_max < _ui_toast_warn_base:
                _ui_toast_warn_max = _ui_toast_warn_base
            if "ui_tool_panel_open" in payload:
                _ui_tool_panel_open = bool(_as_bool(payload["ui_tool_panel_open"], _ui_tool_panel_open))
                _ui_tool_panel_open_explicit = _ui_tool_panel_open
            if "ui_tool_panel_width" in payload:
                _ui_tool_panel_width = _normalize_ui_tool_panel_width(
                    payload.get("ui_tool_panel_width")
                )
            if prepared_snapshot_dir is not None:
                _snapshot_dir = prepared_snapshot_dir
            if (
                dir_changed
                and old_snap_dir
                and new_snap_dir
                and int(migrate_info.get("moved") or 0) > 0
            ):
                _snapshot_order = _rewrite_snapshot_path_list(
                    _snapshot_order,
                    old_dir=old_snap_dir,
                    new_dir=new_snap_dir,
                    verify_migrated_under=True,
                )
                _pinned_snapshots = _rewrite_snapshot_path_list(
                    _pinned_snapshots,
                    old_dir=old_snap_dir,
                    new_dir=new_snap_dir,
                    verify_migrated_under=True,
                )

            _persist()
        except OSError as exc:
            # 设置没有写进去，所有已改的内存值都恢复原状，否则界面会显示成
            # 配置已生效，重启后又退回旧值。已经搬走的文件不回滚，由界面告知用户。
            _restore_apply_settings_state(saved_state)
            if dir_changed and int(migrate_info.get("moved") or 0) > 0:
                return {
                    "error": "snapshot_dir_not_saved",
                    "path": new_snap_dir,
                    "reason": _storage_reason(exc),
                    "migrate": migrate_info,
                    "snapshot_dir_changed": False,
                    "snapshot_dir_configured": old_configured_snapshot_dir,
                    "snapshot_dir_is_custom": bool(old_configured_snapshot_dir),
                }
            return {
                "error": "settings_write_failed",
                "reason": _storage_reason(exc),
                "migrate": migrate_info,
                "snapshot_dir_changed": False,
            }
        except Exception:
            _restore_apply_settings_state(saved_state)
            raise
        out = settings_dict()
    out["snapshot_dir_changed"] = dir_changed
    out["migrate"] = migrate_info
    return out


def _clear_settings_recovery() -> None:
    """清空设置文件读取失败的会话状态（换数据文件夹时用）。"""
    global _settings_recovered_path, _settings_recovered_reason
    global _settings_recovered_backup
    _settings_recovered_path = ""
    _settings_recovered_reason = ""
    _settings_recovered_backup = ""


def _reset_settings_in_memory(*, lang: str | None = None) -> None:
    """把内存设置全部回到内置默认（**不**碰磁盘上的任何文件）。"""
    global _settings_wsmc_version, _last_app_version, _ui_v2_welcome_seen, _ui_feedback_v1_done
    global _scan_workers, _mft_procs, _compress_snapshots, _use_mft
    global _search_memory_index
    global _remember_window_size, _window_width, _window_height, _close_action, _tray_keep_alive, _path_picker_mode
    global _cli_auto_approve_danger, _ai_gui_allow_danger, _safety_risk_prompt, _cli_confirm_timeout
    global _log_sanitize, _log_sanitize_explicit
    global _log_level, _log_level_explicit
    global _dev_tools
    global _lang, _theme, _snapshot_dir, _delete_blacklist, _pinned_snapshots
    global _snapshot_order, _snapshot_sort
    global _size_source
    global _ui_version, _ui_custom_titlebar, _ui_tree_style, _ui_tree_anim
    global _ui_reduce_motion, _ui_anim_speed, _ui_colors, _ui_presets
    global _ui_parent_row_bg, _ui_parent_row_dim
    global _ui_hover_group_outline, _ui_hover_group_min, _ui_tree_guide, _ui_parent_sep
    global _ui_multiselect_exit_after_add, _ui_multiselect_double_esc
    global _ui_tool_panel_open, _ui_tool_panel_open_explicit, _ui_tool_panel_width
    global _ui_toast_info_base, _ui_toast_info_max, _ui_toast_warn_base, _ui_toast_warn_max
    global _temp_cleanup, _auto_check_updates, _perf_prompt

    _settings_wsmc_version = ""
    _last_app_version = _version.__version__
    _ui_v2_welcome_seen = True
    _ui_feedback_v1_done = False
    _scan_workers = default_scan_workers()
    _mft_procs = 0
    _drive_perf.clear()
    _perf_tests.clear()
    _compress_snapshots = True
    _use_mft = True
    _search_memory_index = True
    _temp_cleanup = True
    _auto_check_updates = True
    _perf_prompt = True
    _remember_window_size = True
    _close_action = "ask"
    _tray_keep_alive = False
    _path_picker_mode = "builtin"
    _cli_auto_approve_danger = False
    _ai_gui_allow_danger = False
    _safety_risk_prompt = True
    _cli_confirm_timeout = _CLI_CONFIRM_TIMEOUT_DEFAULT
    _window_width = 0
    _window_height = 0
    _log_sanitize = True
    _log_sanitize_explicit = None
    _log_level = "INFO"
    _log_level_explicit = None
    _dev_tools = False
    _theme = "light"
    _size_source = "actual"
    _lang = _normalize_lang(lang) if lang is not None else "en"
    _snapshot_dir = ""
    _delete_blacklist = _default_delete_blacklist()
    _pinned_snapshots = []
    _snapshot_order = []
    _snapshot_sort = "time-desc"
    _ui_version = "v2"
    _ui_custom_titlebar = True
    _ui_tree_style = "segmented"
    _ui_tree_anim = "accordion"
    _ui_reduce_motion = False
    _ui_anim_speed = 1.0
    _ui_colors = {}
    _ui_presets = []
    _ui_parent_row_bg = False
    _ui_parent_row_dim = False
    _ui_hover_group_outline = False
    _ui_hover_group_min = 10
    _ui_tree_guide = True
    _ui_parent_sep = False
    _ui_multiselect_exit_after_add = True
    _ui_multiselect_double_esc = True
    _ui_toast_info_base = 2
    _ui_toast_info_max = 20
    _ui_toast_warn_base = 5
    _ui_toast_warn_max = 30
    _ui_tool_panel_open = False
    _ui_tool_panel_open_explicit = None
    _ui_tool_panel_width = wingeom.PANEL_W_DEFAULT


def reset_settings_to_defaults(*, lang: str | None = None) -> dict:
    """恢复内置默认设置并删除 ``settings.yaml``。

    不删除快照文件，仅清空自定义快照目录配置（回到内置目录）。
    ``lang`` 由调用方传入冷启动默认语言（系统语言）；省略则 ``en``。
    """
    if not _app_data_root:
        _safe_app_base_path()
    # 先确认损坏副本可做，再改内存与删文件，避免失败时界面看到默认值
    # 已经生效而原件仍处于不可读状态。
    with _SETTINGS_PERSIST_LOCK:
        _ensure_corrupt_settings_backup()
        saved_state = _capture_apply_settings_state()
        try:
            _reset_settings_in_memory(lang=lang)
            _delete_settings_yaml()
            _clear_settings_recovery()
            return settings_dict()
        except Exception:
            _restore_apply_settings_state(saved_state)
            raise


def app_data_dir() -> str:
    """应用数据根（当前运行账户的本地数据目录下的应用文件夹，必要时创建）。"""
    return _app_base_dir()


def storage_state() -> dict:
    """当前数据目录状态；供启动恢复界面读取。"""
    state = initialize_storage()
    return dict(state)


def set_data_root_for_tests(path: str) -> None:
    """仅测试用：把数据目录固定到临时路径，跳过当前账户解析。"""
    global _app_data_root, _storage_initialized, _storage_ok, _storage_state
    _app_data_root = os.path.abspath(path)
    _storage_initialized = True
    _storage_ok = True
    _storage_state = {
        "ok": True,
        "app_data_dir": _app_data_root,
        "account": "",
    }
    _clear_settings_recovery()


def _resolve_data_root(target: str) -> str:
    """把用户选定的目录转成实际数据根：在其下统一保留一层应用子目录。

    数据文件会平铺在数据根里，直接使用用户选中的目录会让设置与快照和别的
    文件混在一起，清理时也容易误伤。统一往下建一层后，盘符根、系统目录与
    个人主目录都不需要单独拦截；用户重新选回已有数据根时不重复叠加。
    """
    base = os.path.abspath(os.path.expanduser(str(target or "")))
    if os.path.basename(base).lower() == _APP_DIR_NAME.lower():
        return base
    return os.path.join(base, _APP_DIR_NAME)



def _is_app_data_like_root(path: str) -> bool:
    """排除盘符根这类明显不是应用数据目录的迁移来源。"""
    _drive, tail = os.path.splitdrive(os.path.abspath(path))
    return bool(tail.strip("\\/"))



def switch_data_root(path: str) -> dict:
    """把数据目录换到用户主动选择的 ``path``。"""
    with _storage_lock:
        return _switch_data_root_locked(path)


def _switch_data_root_locked(path: str) -> dict:
    """在锁内把数据目录换到用户主动选择的位置。

    用户选的是一个存放位置，实际数据根是它下面的应用子目录。目标目录先
    验证当前运行账户可写，再把当前数据目录里的设置、链接登记、迁移历史
    与快照移动到新位置。用户主动选择会写入当前账户本地数据下的指针文件，
    下次启动继续使用；指针写不进去时只对本次运行有效，并在结果里说明。

    Raises:
        DataDirUnavailable: 路径为空，当前账户不能写入，或新位置在现
            有数据文件夹内部。
    """
    global _app_data_root, _storage_ok, _storage_state, _data_wiped
    global _snapshot_dir

    initialize_storage()
    account = str(_storage_state.get("account") or "")

    raw = str(path or "").strip()
    if not raw:
        raise DataDirUnavailable("", "missing_parent")
    target = _resolve_data_root(raw)
    previous_root = _app_data_root
    if (
        previous_root
        and not _same_dir(previous_root, target)
        and _path_within(target, previous_root)
    ):
        raise DataDirUnavailable(target, "inside_source")
    reason = _probe_writable_dir(target)
    if reason:
        raise DataDirUnavailable(target, reason)

    settings_file = os.path.join(target, _SETTINGS_FILE)
    settings_found = os.path.isfile(settings_file)
    target_had_config = settings_found or any(
        os.path.exists(os.path.join(target, name))
        for name in ("links.json", "migration_history.json", "snapshots")
    )

    source = previous_root
    if not source or _same_dir(source, target) or not _is_app_data_like_root(source):
        source = ""
    old_root = source

    migration: dict = {}
    if source:
        try:
            migration = store_paths.migrate_data_root(
                source,
                target,
                (
                    _SETTINGS_FILE,
                    "links.json",
                    "migration_history.json",
                    "schedules.json",
                    "schedule_history.json",
                    "delete_history.json",
                    "dir_watch.json",
                    "dir_watch_events.json",
                    "install.json",
                ),
            )
        except Exception as exc:  # noqa: BLE001
            applog.exception("switch data folder move failed", exc)
            migration = {
                "moved": 0,
                "skipped": 0,
                "failed": 1,
                "errors": [type(exc).__name__],
            }
        # 数据文件已经移到新位置，旧的应用目录空了就一并删掉；
        # 里面若还有未移动的文件，删除失败，原目录保留。
        for empty in (os.path.join(source, "snapshots"), source):
            try:
                os.rmdir(empty)
            except OSError:
                pass

    with _SETTINGS_PERSIST_LOCK:
        _app_data_root = target
        _storage_ok = True
        _data_wiped = False
        _reset_settings_in_memory(lang=_lang)
        _clear_settings_recovery()
        from . import delete_history, migrate_history, migrate_links

        migrate_links._clear_registry_recovery()  # noqa: SLF001 - 同一会话状态，需一并重置
        migrate_history._clear_history_recovery()  # noqa: SLF001
        delete_history._clear_history_recovery()  # noqa: SLF001
        had_traces = _has_existing_usage_traces(target)
        _apply_loaded(
            _recover_settings_document(settings_file),
            had_existing_traces=had_traces,
        )
        # 目标位置已有设置时沿用目标设置；没有时用刚移入的设置。
        settings_found = settings_found or os.path.isfile(settings_file)
        snapshot_dir_reset = False
        old_builtin_snapshots = os.path.join(old_root, "snapshots") if old_root else ""
        if (
            _snapshot_dir
            and old_builtin_snapshots
            and _same_dir(_snapshot_dir, old_builtin_snapshots)
        ):
            # 内置快照目录已经随数据目录移到新位置，旧路径不再存在，改回新
            # 数据目录下的内置目录。旧根内其他自定义快照目录保留原配置。
            _snapshot_dir = ""
            snapshot_dir_reset = True
            try:
                _persist()
            except OSError as exc:
                applog.warn(
                    "reset snapshot dir after data folder switch failed"
                    f" | reason={type(exc).__name__}"
                )
    pointer_saved = _write_data_dir_pointer(target)
    try:
        snapshot_dir = builtin_snapshot_dir()
    except OSError:
        snapshot_dir = ""
    _storage_state = {
        "ok": True,
        "app_data_dir": target,
        "account": account,
        "pointer_invalid": False,
    }
    applog.info(
        "data folder switched"
        f" | target_had_config={target_had_config}"
        f" pointer_saved={pointer_saved}"
    )
    return {
        "app_data_dir": target,
        "settings_found": settings_found,
        "target_had_config": target_had_config,
        "snapshot_dir": snapshot_dir,
        "pointer_saved": pointer_saved,
        "snapshot_dir_reset": snapshot_dir_reset,
        "previous_root": (
            previous_root
            if previous_root and not _same_dir(previous_root, target)
            else ""
        ),
        "moved": int(migration.get("moved") or 0),
        "skipped": int(migration.get("skipped") or 0),
        "failed": int(migration.get("failed") or 0),
    }


def wipe_app_data(*, delete_data: bool = True) -> dict:
    """卸载清理：仅处理应用数据目录，不碰用户自定义快照路径。

    - ``delete_data=True``（默认）：删除整个应用数据文件夹
      （``WhoShitsOnMyC`` 目录本身及其内 snapshots、settings.yaml 等）。
      用 ``_app_base_dir_path()``，**不会**先 makedirs 再删。
    - ``delete_data=False``：仅删除 ``settings.yaml``（若存在）。

    **不会**删除用户自选的外部快照目录（即使其中有 .db/.dbz）。
    **不**删除程序本体。

    返回 ``{ok, deleted_data, path, removed, errors}``。
    """
    global _snapshot_dir, _data_wiped
    global _settings_recovered_path, _settings_recovered_reason
    global _settings_recovered_backup

    # 切勿调用 _app_base_dir()：它会 makedirs 把刚要删的目录又建出来
    base = _app_base_dir_path()
    result: dict = {
        "ok": True,
        "deleted_data": bool(delete_data),
        "path": base,
        "removed": [],
        "errors": [],
    }
    if not _is_app_data_like_root(base):
        # 清理目标必须是具体的应用目录：盘符根与共享根一旦被当作目标，
        # 整个卷或整个共享都会被删。走到这里说明记录或设置已经异常，直接拒绝。
        result["ok"] = False
        result["errors"].append("unsafe_root")
        applog.warn("wipe_app_data refused | reason=unsafe_root")
        return result
    if delete_data:
        # 整夹安全删除 WhoShitsOnMyC（含子目录），绝不跟随目录联接/符号链接/挂载点。
        # 整夹失败（例如单文件被占用）时逐项走同一套安全删除，再尝试 rmdir。
        try:
            base_exists = (
                os.path.lexists(base)
                if hasattr(os.path, "lexists")
                else os.path.exists(base)
            )
            if base_exists:
                base_label = os.path.basename(base.rstrip("\\/")) or base
                if os.path.isdir(base) and not fs_paths.is_reparse_point(base):
                    try:
                        fs_delete.delete_guarded(
                            base,
                            permanent=True,
                            channel=fs_delete.CHANNEL_PROGRAM,
                        )
                        result["removed"].append(base_label)
                    except (fs_delete.DeleteError, OSError):
                        for name in os.listdir(base):
                            p = os.path.join(base, name)
                            try:
                                fs_delete.delete_guarded(
                                    p,
                                    permanent=True,
                                    channel=fs_delete.CHANNEL_PROGRAM,
                                )
                                result["removed"].append(name)
                            except (fs_delete.DeleteError, OSError) as exc:
                                result["ok"] = False
                                result["errors"].append(f"{name}: {exc}")
                        try:
                            os.rmdir(base)
                            result["removed"].append(base_label)
                        except OSError as exc:
                            try:
                                os.chmod(base, 0o700)
                                os.rmdir(base)
                                result["removed"].append(base_label)
                            except OSError:
                                result["ok"] = False
                                result["errors"].append(f"rmdir: {exc}")
                else:
                    try:
                        fs_delete.delete_guarded(
                            base,
                            permanent=True,
                            channel=fs_delete.CHANNEL_PROGRAM,
                        )
                        result["removed"].append(base_label)
                    except (fs_delete.DeleteError, OSError) as exc:
                        result["ok"] = False
                        result["errors"].append(str(exc))
        except OSError as exc:
            result["ok"] = False
            result["errors"].append(str(exc))

        # 若曾自定义数据根目录，同步删除 %LOCALAPPDATA%\WhoShitsOnMyC.data-dir 指针文件
        ptr = _pointer_path()
        if ptr and os.path.isfile(ptr):
            try:
                os.remove(ptr)
                result["removed"].append(os.path.basename(ptr))
            except OSError as exc:
                result["ok"] = False
                result["errors"].append(f"{os.path.basename(ptr)}: {exc}")

        # 内存设置全部回默认，避免继续写已删目录；
        # 自定义快照路径、损坏备份记录等一并忘掉。
        with _SETTINGS_PERSIST_LOCK:
            _reset_settings_in_memory(lang=_lang)
            _settings_recovered_path = ""
            _settings_recovered_reason = ""
            _settings_recovered_backup = ""
            # 本会话禁止再 makedirs 重建应用数据根
            _data_wiped = True
    else:
        # 这里只拼路径、不建目录（走的是 _app_base_dir_path），路径本身就是 base
        conf = os.path.join(base, _SETTINGS_FILE)
        try:
            if os.path.isfile(conf):
                os.remove(conf)
                result["removed"].append(_SETTINGS_FILE)
        except OSError as exc:
            result["ok"] = False
            result["errors"].append(str(exc))
        if result["ok"]:
            # 仅删配置后，本会话不能再把 settings.yaml 写回来
            with _SETTINGS_PERSIST_LOCK:
                _reset_settings_in_memory(lang=_lang)
                _settings_recovered_path = ""
                _settings_recovered_reason = ""
                _settings_recovered_backup = ""
                _data_wiped = True
    return result


def _settings_dict_impl() -> dict:
    """当前设置快照的实际取值；目录不可用时由 :func:`settings_dict` 兜底。"""
    if not _app_data_root:
        _app_base_dir_path()
    with _SETTINGS_PERSIST_LOCK:
        try:
            builtin = builtin_snapshot_dir()
        except OSError:
            # 内置目录不可用只影响这一项展示信息，不能拖垮自定义目录的正常读写。
            builtin = ""
        snapshot_dir = builtin
        snapshot_dir_available = True
        try:
            snapshot_dir = get_snapshot_dir()
        except SnapshotDirUnavailable as exc:
            # 自定义目录配置保留原值，界面才能显示用户选过的位置并提示重新选择。
            snapshot_dir = exc.path or _snapshot_dir or builtin
            snapshot_dir_available = False
        return {
            "wsmc_version": _settings_wsmc_version,
            "last_app_version": _last_app_version,
            "ui_v2_welcome_seen": bool(_ui_v2_welcome_seen),
            "should_show_v2_welcome": should_show_v2_welcome(),
            "ui_feedback_v1_done": bool(_ui_feedback_v1_done),
            "scan_workers": _scan_workers,
            "compress_snapshots": _compress_snapshots,
            "use_mft": _use_mft,
            "search_memory_index": _search_memory_index,
            "temp_cleanup": _temp_cleanup,
            "auto_check_updates": bool(_auto_check_updates),
            "perf_prompt": bool(_perf_prompt),
            "remember_window_size": bool(_remember_window_size),
            "close_action": _normalize_close_action(_close_action),
            "tray_keep_alive": bool(_tray_keep_alive),
            "path_picker_mode": _normalize_path_picker_mode(_path_picker_mode),
            "cli_auto_approve_danger": bool(_cli_auto_approve_danger),
            "ai_gui_allow_danger": bool(_ai_gui_allow_danger),
            "safety_risk_prompt": bool(_safety_risk_prompt),
            "cli_confirm_timeout": _clamp_cli_confirm_timeout(_cli_confirm_timeout),
            "window_width": int(_window_width),
            "window_height": int(_window_height),
            "log_sanitize": bool(_log_sanitize),
            "log_sanitize_explicit": _log_sanitize_explicit is not None,
            "log_level": _normalize_log_level(_log_level),
            "log_level_explicit": _log_level_explicit is not None,
            "dev_tools": bool(_dev_tools),
            "mft_procs": _mft_procs,
            "mft_procs_auto": _auto_mft_procs(),
            "drives": dict(_drive_perf),
            "perf_tests": dict(_perf_tests),
            "settings_path": settings_path(),
            "settings_file_exists": os.path.isfile(settings_path()),
            "app_data_dir": app_data_dir(),
            "account": (_current_user.account if _current_user is not None else ""),
            "data_dir_pointer_invalid": bool(
                _storage_state.get("pointer_invalid")
            ),
            "lang": _lang,
            "theme": _theme,
            "snapshot_dir": snapshot_dir,
            "snapshot_dir_available": snapshot_dir_available,
            "snapshot_dir_unavailable": not snapshot_dir_available,
            "snapshot_dir_configured": _snapshot_dir,
            "snapshot_dir_builtin": builtin,
            "snapshot_dir_is_custom": bool(_snapshot_dir),
            "settings_recovered": settings_recovered(),
            "delete_blacklist": get_delete_blacklist(),
            "default_delete_blacklist": _default_delete_blacklist(),
            "pinned_snapshots": get_pinned_snapshots(),
            "snapshot_order": get_snapshot_order(),
            "snapshot_sort": get_snapshot_sort(),
            "size_source": _size_source,
            "ui_version": _normalize_ui_version(_ui_version),
            "ui_custom_titlebar": bool(_ui_custom_titlebar),
            "ui_tree_style": _normalize_ui_tree_style(_ui_tree_style),
            "ui_tree_anim": _normalize_ui_tree_anim(_ui_tree_anim),
            "ui_reduce_motion": bool(_ui_reduce_motion),
            "ui_anim_speed": _normalize_ui_anim_speed(_ui_anim_speed),
            "ui_colors": copy.deepcopy(_ui_colors or {}),
            "ui_presets": copy.deepcopy(_ui_presets or []),
            "ui_parent_row_bg": _ui_parent_row_bg,
            "ui_parent_row_dim": _ui_parent_row_dim,
            "ui_hover_group_outline": _ui_hover_group_outline,
            "ui_hover_group_min": _ui_hover_group_min,
            "ui_tree_guide": _ui_tree_guide,
            "ui_parent_sep": _ui_parent_sep,
            "ui_multiselect_exit_after_add": _ui_multiselect_exit_after_add,
            "ui_multiselect_double_esc": _ui_multiselect_double_esc,
            "ui_toast_info_base": _ui_toast_info_base,
            "ui_toast_info_max": _ui_toast_info_max,
            "ui_toast_warn_base": _ui_toast_warn_base,
            "ui_toast_warn_max": _ui_toast_warn_max,
            "ui_tool_panel_open": _ui_tool_panel_open,
            "ui_tool_panel_open_explicit": _ui_tool_panel_open_explicit is not None,
            "ui_tool_panel_width": _ui_tool_panel_width,
        }


def settings_dict() -> dict:
    """当前设置快照。

    应用数据目录不可用时返回错误对象；自定义快照目录不可写时仍返回完整
    设置，另带 ``snapshot_dir_unavailable``，界面据此提示重新选择。
    """
    try:
        return _settings_dict_impl()
    except OSError as exc:
        return storage_error_payload(exc)


def settings_schema(
    lang: str | None = None,
    *,
    category: str = "",
    include_ui: bool = True,
) -> dict:
    """返回全部可配置设置项的权威说明、类型、默认值与合法范围。"""
    from .settings_schema import get_settings_schema

    cur: dict | None = None
    try:
        snapshot = settings_dict()
        if isinstance(snapshot, dict) and not snapshot.get("error"):
            cur = snapshot
    except Exception:  # noqa: BLE001 - 存储未就绪时照常返回静态规格
        cur = None
    return get_settings_schema(
        lang or _lang,
        current_values=cur,
        category=category,
        include_ui=include_ui,
    )


# ---- 快照文件操作 ----
# 这块只依赖设置的只读部分；拆到 core/snapshots_store.py，此处转发旧名字，
# ``from core.store import list_snapshots`` 等旧导入路径继续可用。

from .snapshots_store import (  # noqa: E402,F401
    SnapshotInfo,
    create_snapshot_folder,
    delete_snapshot,
    delete_snapshot_folder,
    discard_snapshot_staging,
    list_snapshot_folders,
    list_snapshots,
    move_snapshot_to_folder,
    new_snapshot_path,
    publish_snapshot_staging,
    rename_snapshot_folder,
    reserve_snapshot_staging,
    sanitize_folder_name,
    set_note,
    snapshot_content_key,
    snapshot_info,
    sweep_stale_staging_files,
)

