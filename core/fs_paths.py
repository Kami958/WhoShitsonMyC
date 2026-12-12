"""文件系统路径、重解析点（Junction/Symlink）与空间探测公共工具。

集中收口全仓多处重复手写的路径逻辑，杜绝 Windows 目录联接漏判与大小写/相对路径漂移：
- ``is_reparse_point`` / ``is_reparse_entry``：权威三合一判断（符号链接、目录联接、挂载点）
- ``extended_path``：统一 Windows ``\\\\?\\`` 扩展长路径转换
- ``same_path`` / ``is_under_path``：严格基于绝对路径与 ``normcase`` 的同路径与子路径判断
- ``query_free_bytes``：向上最多 64 层查所在卷剩余字节数
"""

from __future__ import annotations

import os
import shutil
import stat
from typing import Any


def _stat_is_reparse(st: Any) -> bool:
    if stat.S_ISLNK(getattr(st, "st_mode", 0)):
        return True
    attrs = int(getattr(st, "st_file_attributes", 0))
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    if reparse_flag and (attrs & reparse_flag):
        return True
    return bool(int(getattr(st, "st_reparse_tag", 0) or 0))


def is_reparse_point(path: str) -> bool:
    """判断路径是否为符号链接、Windows 目录联接（junction）或卷挂载点。"""
    if not path:
        return False
    try:
        return _stat_is_reparse(os.lstat(path))
    except OSError:
        return False


def is_reparse_dir(path: str) -> bool:
    """判断路径是否为目录型重解析点（含悬空目录联接与悬空目录符号链接）。

    Windows 下悬空目录联接的 ``os.path.isdir`` 返回 ``False``，但 ``os.lstat`` 的
    ``FILE_ATTRIBUTE_DIRECTORY (0x10)`` 仍为真；删除此类路径必须用 ``os.rmdir``。
    """
    if not path:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not _stat_is_reparse(st):
        return False
    attrs = int(getattr(st, "st_file_attributes", 0))
    return stat.S_ISDIR(getattr(st, "st_mode", 0)) or bool(attrs & 0x10)


def is_reparse_entry(entry: os.DirEntry) -> bool:
    """判断 ``os.scandir`` 目录项是否为重解析点（不跟随链接目标）。"""
    try:
        if entry.is_symlink():
            return True
    except OSError:
        pass
    try:
        return _stat_is_reparse(entry.stat(follow_symlinks=False))
    except OSError:
        return False


def extended_path(path: str, *, always: bool = True) -> str:
    """在 Windows 上转换为 ``\\\\?\\`` 扩展长度路径（兼容 UNC）。

    ``always=False`` 时仅在路径接近 260 字符或某段以点/空格结尾时加前缀。
    """
    if os.name != "nt" or not path:
        return path
    if path.startswith("\\\\?\\"):
        return path
    if not always:
        need = len(path) >= 240 or any(
            part.endswith((".", " ")) for part in path.replace("/", "\\").split("\\") if part
        )
        if not need:
            return path
        full = path.replace("/", "\\")
        if not os.path.isabs(full):
            full = os.path.abspath(full)
    else:
        full = os.path.abspath(path)
    if full.startswith("\\\\"):
        return "\\\\?\\UNC\\" + full[2:]
    return "\\\\?\\" + full


def same_path(a: str, b: str) -> bool:
    """判断两个路径是否指向同一位置（Windows 下大小写与斜杠不敏感，先转绝对路径）。"""
    if not a or not b:
        return False
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def is_under_path(child: str, parent: str) -> bool:
    """判断 ``child`` 是否位于 ``parent`` 之内（含相等；按路径段边界比对防前缀误判）。"""
    if not child or not parent:
        return False
    c = os.path.normcase(os.path.abspath(child))
    p = os.path.normcase(os.path.abspath(parent))
    if c == p:
        return True
    prefix = p if p.endswith(os.sep) else p + os.sep
    return c.startswith(prefix)


def query_free_bytes(path: str) -> int | None:
    """查询路径所在卷的可用剩余空间（字节）；路径暂不存在或无权限时向上最多查找 64 层。"""
    if not path:
        return None
    cur = os.path.abspath(os.path.expanduser(path))
    for _ in range(64):
        try:
            return int(shutil.disk_usage(cur).free)
        except (OSError, ValueError):
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                return None
            cur = parent
    return None
