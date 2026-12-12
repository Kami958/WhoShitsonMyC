"""应用内路径选择器只读文件系统浏览：常用目录、盘符枚举与受限安全列目录。

仅执行只读探测，绝不向磁盘写入或修改任何状态。
"""

from __future__ import annotations

import os
import shutil
import stat
from typing import Any

from core import i18n, store, user_dirs

_DRIVE_REMOVABLE = 2
_DRIVE_FIXED = 3
_DRIVE_REMOTE = 4
_BROWSE_DRIVE_TYPES = frozenset({_DRIVE_REMOVABLE, _DRIVE_FIXED, _DRIVE_REMOTE})
_FILE_ATTRIBUTE_HIDDEN = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x2)
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_DEFAULT_LIMIT = 500
_MIN_LIMIT = 50
_MAX_LIMIT = 2000

_FOLDER_DESKTOP = user_dirs._guid("B4BFCC3A-DB2C-424C-B029-7FE99A87C641")
_FOLDER_DOWNLOADS = user_dirs._guid("374DE290-123F-4565-9164-39C4925E467B")
_FOLDER_DOCUMENTS = user_dirs._guid("FDD39AD0-238F-46AF-ADB4-6C85480369C7")


def normalize_browse_path(raw: str, *, base_dir: str = "") -> str:
    """规范化用户或前端传入的路径：去引号空白、补全驱动器斜杠、基于 base_dir 解析相对路径。"""
    s = str(raw or "").strip().strip('"').strip("'").strip()
    if not s:
        return ""
    if os.name == "nt":
        s = s.replace("/", "\\")
        if len(s) == 2 and s[1] == ":" and s[0].isalpha():
            s = f"{s.upper()}\\"
        elif len(s) > 2 and s[1] == ":" and s[0].isalpha():
            if s[2] != "\\":
                s = f"{s[0].upper()}:\\{s[2:]}"
            else:
                s = f"{s[0].upper()}{s[1:]}"
    if base_dir and not os.path.isabs(s):
        base_norm = normalize_browse_path(base_dir)
        if base_norm:
            s = os.path.join(base_norm, s)
    try:
        return os.path.abspath(s)
    except (OSError, ValueError):
        return s


def _safe_parent(path: str) -> str:
    """安全取父目录，已达盘根或根路径时返回空串。"""
    norm = normalize_browse_path(path)
    if not norm:
        return ""
    parent = os.path.dirname(norm.rstrip("\\/") if len(norm) > 3 else norm)
    if os.name == "nt" and len(norm) <= 3 and norm.endswith(":\\"):
        return ""
    if parent == norm:
        return ""
    return parent


def _split_breadcrumbs(path: str) -> list[dict[str, str]]:
    """把绝对路径拆分成从根到当前目录的可点击面包屑列表。"""
    norm = normalize_browse_path(path)
    if not norm:
        return []
    crumbs: list[dict[str, str]] = []
    if os.name == "nt":
        drive, rest = os.path.splitdrive(norm)
        if drive:
            root = f"{drive}\\" if not rest or rest.startswith("\\") else drive
            crumbs.append({"label": root, "path": root})
            cur = root
            parts = [p for p in rest.strip("\\").split("\\") if p]
            for part in parts:
                cur = os.path.join(cur, part)
                crumbs.append({"label": part, "path": cur})
            return crumbs
    if norm == "/":
        return [{"label": "/", "path": "/"}]
    cur = ""
    if norm.startswith("/"):
        crumbs.append({"label": "/", "path": "/"})
        cur = "/"
    for part in [p for p in norm.strip("/").split("/") if p]:
        cur = os.path.join(cur, part) if cur else part
        crumbs.append({"label": part, "path": cur})
    return crumbs


def _list_drives() -> list[dict[str, Any]]:
    """枚举当前系统可访问磁盘；网络映射盘采用轻量条目避免离线超时卡顿。"""
    if os.name != "nt":
        return [{"kind": "drive", "id": "drive-root", "key": "drive", "label": "/", "path": "/"}]
    try:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetLogicalDrives.argtypes = []
        k32.GetLogicalDrives.restype = ctypes.c_uint32
        k32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
        k32.GetDriveTypeW.restype = ctypes.c_uint32
        k32.GetVolumeInformationW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        k32.GetVolumeInformationW.restype = ctypes.c_int
        mask = int(k32.GetLogicalDrives())
    except Exception:  # noqa: BLE001
        return []

    out: list[dict[str, Any]] = []
    for idx in range(26):
        if not (mask >> idx) & 1:
            continue
        letter = chr(ord("A") + idx)
        root = f"{letter}:\\"
        try:
            kind = int(k32.GetDriveTypeW(root))
        except Exception:  # noqa: BLE001
            continue
        if kind not in _BROWSE_DRIVE_TYPES:
            continue
        if kind == _DRIVE_REMOTE:
            out.append(
                {
                    "kind": "drive",
                    "id": f"drive-{letter}",
                    "key": "drive",
                    "drive_type": kind,
                    "volume_name": "",
                    "label": f"{letter}:",
                    "path": root,
                    "free_bytes": 0,
                    "total_bytes": 0,
                }
            )
            continue
        if not os.path.isdir(root):
            continue
        vol_name = ""
        try:
            buf = ctypes.create_unicode_buffer(260)
            if k32.GetVolumeInformationW(root, buf, 260, None, None, None, None, 0):
                vol_name = str(buf.value or "").strip()
        except Exception:  # noqa: BLE001
            vol_name = ""
        free_bytes = 0
        total_bytes = 0
        try:
            usage = shutil.disk_usage(root)
            free_bytes = int(usage.free)
            total_bytes = int(usage.total)
        except OSError:
            pass
        item: dict[str, Any] = {
            "kind": "drive",
            "id": f"drive-{letter}",
            "key": "drive",
            "drive_type": kind,
            "volume_name": vol_name,
            "label": f"{vol_name} ({letter}:)" if vol_name else f"{letter}:",
            "path": root,
            "free_bytes": free_bytes,
            "total_bytes": total_bytes,
        }
        out.append(item)
    return out


def _resolve_known_dir(guid: Any, fallback: str) -> str:
    """优先读取 Windows 已知文件夹（适配重定位到非系统盘或 OneDrive），失败回退默认子目录。"""
    if os.name == "nt":
        try:
            resolved = str(user_dirs._known_folder(guid) or "").strip()
            if resolved:
                return resolved
        except Exception:  # noqa: BLE001
            pass
    return fallback


def list_quick_places() -> list[dict[str, Any]]:
    """返回常用文件夹与磁盘列表，供路径选择器左侧栏展示。"""
    places: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    home = os.path.expanduser("~")
    candidates = [
        ("desktop", _resolve_known_dir(_FOLDER_DESKTOP, os.path.join(home, "Desktop"))),
        ("downloads", _resolve_known_dir(_FOLDER_DOWNLOADS, os.path.join(home, "Downloads"))),
        ("documents", _resolve_known_dir(_FOLDER_DOCUMENTS, os.path.join(home, "Documents"))),
        ("home", home),
    ]
    try:
        snap_dir = store.get_snapshot_dir()
        if snap_dir:
            candidates.append(("snapshot_storage", snap_dir))
    except Exception:  # noqa: BLE001
        pass

    for key, raw_path in candidates:
        norm = normalize_browse_path(raw_path)
        if not norm or not os.path.isdir(norm):
            continue
        case_key = os.path.normcase(norm)
        if case_key in seen_paths:
            continue
        seen_paths.add(case_key)
        places.append(
            {
                "kind": "place",
                "id": f"place-{key}",
                "key": key,
                "path": norm,
            }
        )
    places.extend(_list_drives())
    return places


def list_snapshot_roots() -> list[dict[str, Any]]:
    """从已有快照元数据中去重聚合扫描根路径，避免同步磁盘探测引发阻塞。"""
    try:
        from core import snapshots_store

        infos = snapshots_store.list_snapshots()
    except Exception:  # noqa: BLE001
        return []

    grouped: dict[str, dict[str, Any]] = {}
    for info in infos or []:
        raw_root = str(getattr(info, "root", "") or "").strip()
        norm = normalize_browse_path(raw_root)
        if not norm:
            continue
        case_key = os.path.normcase(norm)
        scanned_at = int(getattr(info, "scanned_at", 0) or 0)
        entry = grouped.get(case_key)
        if entry is None:
            grouped[case_key] = {
                "path": norm,
                "snapshot_count": 1,
                "last_scanned_at": scanned_at,
            }
        else:
            entry["snapshot_count"] = int(entry["snapshot_count"]) + 1
            if scanned_at > int(entry["last_scanned_at"]):
                entry["last_scanned_at"] = scanned_at

    return sorted(grouped.values(), key=lambda item: os.path.normcase(str(item["path"])))


def _normalize_extensions(extensions: list[str] | tuple[str, ...] | str | None) -> set[str]:
    if not extensions:
        return set()
    if isinstance(extensions, str):
        raw_list = [part.strip() for part in extensions.split(",")]
    else:
        raw_list = [str(part or "").strip() for part in extensions]
    out: set[str] = set()
    for ext in raw_list:
        if not ext or ext in ("*", "*.*"):
            return set()
        low = ext.lower()
        if low.startswith("*."):
            low = low[1:]
        if not low.startswith("."):
            low = f".{low}"
        out.add(low)
    return out


def _default_browse_dir() -> str:
    home = normalize_browse_path(os.path.expanduser("~"))
    if home and os.path.isdir(home):
        return home
    for drv in _list_drives():
        p = str(drv.get("path") or "")
        if p and os.path.isdir(p):
            return p
    return normalize_browse_path(os.getcwd())


def _is_entry_reparse_or_link(entry: os.DirEntry[str], attrs: int) -> bool:
    """识别 POSIX 符号链接以及 Windows NTFS Junction / ReparsePoint。"""
    try:
        if entry.is_symlink():
            return True
    except OSError:
        pass
    is_junc = getattr(os.path, "isjunction", None)
    if callable(is_junc):
        try:
            if is_junc(entry.path):
                return True
        except OSError:
            pass
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def list_directory(
    path: str = "",
    *,
    base_dir: str = "",
    mode: str = "folder",
    extensions: list[str] | tuple[str, ...] | str | None = None,
    show_hidden: bool = False,
    limit: int = _DEFAULT_LIMIT,
) -> dict[str, Any]:
    """只读枚举 ``path`` 下的子目录及匹配文件，失败返回可读错误码而不抛异常。"""
    mode_norm = "files" if str(mode or "").strip().lower() == "files" else "folder"
    try:
        cap = max(_MIN_LIMIT, min(_MAX_LIMIT, int(limit or _DEFAULT_LIMIT)))
    except (TypeError, ValueError):
        cap = _DEFAULT_LIMIT
    ext_set = _normalize_extensions(extensions)

    raw = str(path or "").strip()
    norm = normalize_browse_path(raw, base_dir=base_dir) if raw else _default_browse_dir()
    resolved_file = ""

    if norm and os.path.isfile(norm):
        if mode_norm == "files":
            resolved_file = norm
            norm = normalize_browse_path(os.path.dirname(norm))
        else:
            return {
                "ok": False,
                "code": "not_dir",
                "path": norm,
                "parent": _safe_parent(norm),
                "breadcrumbs": _split_breadcrumbs(os.path.dirname(norm)),
                "items": [],
                "error": i18n.t(
                    "该路径是文件，请选择文件夹",
                    "Path is a file; choose a folder",
                ),
            }

    if not norm or not os.path.isdir(norm):
        return {
            "ok": False,
            "code": "not_found",
            "path": norm,
            "parent": _safe_parent(norm),
            "breadcrumbs": _split_breadcrumbs(_safe_parent(norm)) if _safe_parent(norm) else [],
            "items": [],
            "error": i18n.t(
                f"目录不存在：{norm}",
                f"Folder does not exist: {norm}",
            ),
        }

    raw_items: list[dict[str, Any]] = []
    try:
        with os.scandir(norm) as it:
            for entry in it:
                name = entry.name
                size = 0
                mtime = 0
                attrs = 0
                is_hidden = name.startswith(".")
                try:
                    st = entry.stat(follow_symlinks=False)
                    mtime = int(getattr(st, "st_mtime", 0) or 0)
                    attrs = int(getattr(st, "st_file_attributes", 0) or 0)
                    size = int(getattr(st, "st_size", 0) or 0)
                    if attrs & _FILE_ATTRIBUTE_HIDDEN:
                        is_hidden = True
                except OSError:
                    pass

                is_link = _is_entry_reparse_or_link(entry, attrs)
                try:
                    is_dir = bool(entry.is_dir(follow_symlinks=False))
                except OSError:
                    is_dir = False
                if not is_dir and is_link:
                    try:
                        is_dir = bool(entry.is_dir(follow_symlinks=True))
                    except OSError:
                        is_dir = False

                if mode_norm == "folder" and not is_dir:
                    continue
                if mode_norm == "files" and not is_dir and ext_set:
                    _, ext = os.path.splitext(name)
                    if ext.lower() not in ext_set:
                        continue
                if is_hidden and not show_hidden:
                    continue

                raw_items.append(
                    {
                        "name": name,
                        "path": entry.path,
                        "is_dir": is_dir,
                        "size": 0 if is_dir else size,
                        "mtime": mtime,
                        "hidden": is_hidden,
                        "is_link": is_link,
                    }
                )
    except PermissionError:
        return {
            "ok": False,
            "code": "permission_denied",
            "path": norm,
            "parent": _safe_parent(norm),
            "breadcrumbs": _split_breadcrumbs(norm),
            "items": [],
            "error": i18n.t(
                f"没有权限访问目录：{norm}",
                f"Permission denied accessing folder: {norm}",
            ),
        }
    except OSError as exc:
        return {
            "ok": False,
            "code": "os_error",
            "path": norm,
            "parent": _safe_parent(norm),
            "breadcrumbs": _split_breadcrumbs(norm),
            "items": [],
            "error": i18n.t(
                f"无法读取目录：{exc}",
                f"Cannot read folder: {exc}",
            ),
        }

    raw_items.sort(key=lambda item: (0 if item["is_dir"] else 1, str(item["name"]).casefold()))
    total_count = len(raw_items)
    truncated = total_count > cap
    items = raw_items[:cap] if truncated else raw_items

    out: dict[str, Any] = {
        "ok": True,
        "path": norm,
        "parent": _safe_parent(norm),
        "breadcrumbs": _split_breadcrumbs(norm),
        "items": items,
        "truncated": truncated,
        "total_count": total_count,
    }
    if resolved_file:
        out["resolved_file"] = resolved_file
    return out
