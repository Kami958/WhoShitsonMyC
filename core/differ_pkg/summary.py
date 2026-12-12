"""对比总览与节点筛选规则（图形界面与命令行共用同一套口径）。"""

from __future__ import annotations

from typing import Any

from ..models import ChangeKind, DiffNode, SNAPSHOT_FORMAT_VERSION
from .diff import Diff


def fallback_reason_for_meta(meta: Any) -> str:
    """一侧缺少实际占用的原因：``version`` 版本过低，``unrecorded`` 本次未采集。"""
    if getattr(meta, "actual_size_recorded", False):
        return ""
    if int(getattr(meta, "format_version", 0) or 0) < SNAPSHOT_FORMAT_VERSION:
        return "version"
    return "unrecorded"


def build_diff_summary(diff: Diff) -> dict[str, Any]:
    """组装对比总览数据，图形界面顶部概览与命令行对比总览共用此实现。"""
    fallback = bool(getattr(diff, "_size_fallback", False))
    source = getattr(diff, "_size_source", "actual")
    old_reason = fallback_reason_for_meta(diff.old_meta)
    new_reason = fallback_reason_for_meta(diff.new_meta)
    wants_actual = fallback or source == "actual"
    old_missing = wants_actual and not bool(diff.old_meta.actual_size_recorded)
    new_missing = wants_actual and not bool(diff.new_meta.actual_size_recorded)
    old_free = int(getattr(diff.old_meta, "free_size", 0) or 0)
    new_free = int(getattr(diff.new_meta, "free_size", 0) or 0)
    return {
        "root": diff.new_meta.root or diff.old_meta.root,
        "old": {
            "root": diff.old_meta.root,
            "scanned_at": diff.old_meta.scanned_at,
            "total_size": diff.side_total(diff.old_meta),
            "free_size": old_free,
            "size_fallback": old_missing,
            "fallback_reason": old_reason,
            "format_version": diff.old_meta.format_version,
            "actual_recorded": bool(diff.old_meta.actual_size_recorded),
            "actual_unrecorded": int(diff.old_meta.actual_size_unrecorded or 0),
            "skipped_count": len(diff.old_meta.skipped),
            "skipped": list(diff.old_meta.skipped or []),
            "note": diff.old_meta.note or "",
        },
        "new": {
            "root": diff.new_meta.root,
            "scanned_at": diff.new_meta.scanned_at,
            "total_size": diff.side_total(diff.new_meta),
            "free_size": new_free,
            "size_fallback": new_missing,
            "fallback_reason": new_reason,
            "format_version": diff.new_meta.format_version,
            "actual_recorded": bool(diff.new_meta.actual_size_recorded),
            "actual_unrecorded": int(diff.new_meta.actual_size_unrecorded or 0),
            "skipped_count": len(diff.new_meta.skipped),
            "skipped": list(diff.new_meta.skipped or []),
            "note": diff.new_meta.note or "",
        },
        "total_delta": diff.total_delta,
        "free_delta": (new_free - old_free) if (old_free > 0 and new_free > 0) else None,
        "size_source": source,
        "size_fallback": fallback,
        "fallback_reason": (
            "version"
            if "version" in (old_reason, new_reason)
            else ("unrecorded" if (old_reason or new_reason) else "")
        ),
    }


def matches_diff_filter(node: DiffNode, kind_filter: str) -> bool:
    """判断对比节点是否命中筛选条件（与前端 ``web/js/compare.js`` 口径完全一致）。

    ``all`` 与图形界面一致：保留有实际容量变化或不可比较的条目，隐藏大小未变的噪声；
    ``changed`` 额外保留净变化为 0 但内部同时存在涨跌/增删的目录作为下钻入口。
    """
    if kind_filter == "all":
        return node.kind == ChangeKind.INCOMPARABLE or node.delta != 0
    if kind_filter == "changed":
        if node.kind == ChangeKind.INCOMPARABLE or node.kind != ChangeKind.UNCHANGED:
            return True
        return node.is_dir and (
            node.has_grew or node.has_shrank or node.has_added or node.has_removed
        )
    if kind_filter == "grew":
        if node.kind == ChangeKind.INCOMPARABLE:
            return True
        return node.delta > 0 or (node.is_dir and node.has_grew)
    if kind_filter == "shrank":
        if node.kind == ChangeKind.INCOMPARABLE:
            return True
        return node.delta < 0 or (node.is_dir and node.has_shrank)
    if kind_filter == "added":
        return node.kind == ChangeKind.ADDED or (node.is_dir and node.has_added)
    if kind_filter == "removed":
        return node.kind == ChangeKind.REMOVED or (node.is_dir and node.has_removed)
    if kind_filter == "incomparable":
        return node.kind == ChangeKind.INCOMPARABLE
    if kind_filter == "link":
        return bool(node.reparse_tag) or (node.is_dir and node.has_link)
    return True
