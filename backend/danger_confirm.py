"""CLI 高危操作独立原生确认窗（纯 Win32 ctypes，零 WebView2，不拉起主界面）。"""

from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass, field
from typing import Any

from core import fs_delete, fs_migrate, fs_paths, store, win_env

# 凡来自外部 CLI 且会改动/删除真实磁盘数据、重置全局配置或清空软件数据的动作，均须经人工确认（除非开启免确认开关）
CLI_DANGER_ACTIONS = frozenset(
    {
        "compare.delete_path",
        "delete.start_batch",
        "delete.clear_history",
        "migrate.start",
        "migrate.remigrate",
        "migrate.restore",
        "migrate.delete_link",
        "migrate.delete_old_target",
        "migrate.delete_link_backup",
        "migrate.ask_reply",
        "settings.reset",
        "uninstall.wipe",
    }
)

DEFAULT_CONFIRM_TIMEOUT_S = 180


@dataclass(slots=True)
class DangerConfirmRequest:
    """独立原生确认窗的完整展示模型。"""

    action: str
    level: str  # "warn" | "danger"
    title: str
    subtitle: str
    banner: str
    items: list[str] = field(default_factory=list)
    confirm_label: str = "确认执行"
    cancel_label: str = "取消"
    setting_tip: str = "提示：可在“设置 → 通用”中开启“允许 CLI 免确认执行高危操作”"
    window_title: str = "WhoShitsOnMyC - 数据安全确认"
    timeout_s: int = DEFAULT_CONFIRM_TIMEOUT_S
    theme: str = "light"
    lang: str = "zh"


def _fmt_bytes(n: int) -> str:
    val = float(max(0, int(n or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {unit}" if val < 100 else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def _is_reparse_path(path: str) -> bool:
    """判断路径是否为符号链接、Windows 目录联接（junction）或卷挂载点。"""
    return fs_paths.is_reparse_point(path)


def _stat_single_file_size(path: str) -> int | None:
    """仅对普通单文件执行 O(1) 大小读取；目录与链接绝不现场扫盘。"""
    if not path:
        return None
    try:
        if _is_reparse_path(path):
            return 0
        if os.path.isdir(path):
            return None
        if os.path.isfile(path):
            return int(os.path.getsize(path))
    except OSError:
        return None
    return None


def _norm_known_sizes(known_sizes: dict[str, int] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    if not isinstance(known_sizes, dict):
        return out
    for k, v in known_sizes.items():
        if not k or v is None:
            continue
        try:
            sz = int(v)
        except (TypeError, ValueError):
            continue
        if sz >= 0:
            out[os.path.normcase(os.path.normpath(str(k)))] = sz
    return out


def _resolve_size_for_confirm(
    path: str,
    known_map: dict[str, int],
) -> tuple[int, bool, bool]:
    """返回 ``(bytes, unindexed, from_snapshot)``。

    体积来源严格复用已有活跃快照索引：
    1. 命中活跃快照：直接返回精确体积，``unindexed=False, from_snapshot=True``；
    2. 未命中快照：若是普通单文件做一次 O(1) ``os.path.getsize``，若是重解析点返回 0，
       若是目录直接返回 ``(0, True, False)`` 标明未在当前快照中，绝不现场遍历目录树。
    """
    if path:
        key = os.path.normcase(os.path.normpath(path))
        if key in known_map:
            return known_map[key], False, True
    file_sz = _stat_single_file_size(path)
    if file_sz is not None:
        return file_sz, False, False
    return 0, True, False


def extract_delete_target_rels(action: str, args: dict[str, Any] | None) -> list[str]:
    """统一提取单条/批量删除请求的相对路径列表（同时兼容 ``rel_path`` 与 ``rel``）。

    体积查表、原生确认窗展示与真正执行必须共用本函数，杜绝字段名分叉导致的确认窗漏项。
    """
    payload = args if isinstance(args, dict) else {}
    if action == "compare.delete_path":
        rel = str(payload.get("rel_path") or payload.get("rel") or "").strip()
        return [rel] if rel else []
    if action == "delete.start_batch":
        rels: list[str] = []
        raw_items = payload.get("items")
        if not isinstance(raw_items, (list, tuple)):
            return []
        for item in raw_items:
            if isinstance(item, dict):
                rel = str(item.get("rel_path") or item.get("rel") or "").strip()
            else:
                rel = str(item or "").strip()
            if rel:
                rels.append(rel)
        return rels
    return []


def build_danger_confirm_request(
    action: str,
    args: dict[str, Any] | None = None,
    *,
    lang: str = "zh",
    theme: str = "light",
    timeout_s: int = DEFAULT_CONFIRM_TIMEOUT_S,
    known_sizes: dict[str, int] | None = None,
) -> DangerConfirmRequest:
    """按高危动作与参数构造严格对齐规范文案的确认窗数据模型。"""
    payload = dict(args or {})
    is_en = str(lang or "zh").lower() == "en"
    resolved_theme = "dark" if str(theme or "").lower() == "dark" else "light"
    known_map = _norm_known_sizes(known_sizes)

    setting_tip = (
        "Tip: You can enable \"Allow CLI high-risk actions without confirmation\" manually in desktop Settings -> General."
        if is_en
        else "提示：可在桌面端“设置 → 通用”中手动开启“允许 CLI 免确认执行高危操作”。"
    )
    cancel_label = "Cancel" if is_en else "取消"
    win_title = "WhoShitsOnMyC - Data Safety Confirmation" if is_en else "WhoShitsOnMyC - 数据安全确认"

    if action in ("compare.delete_path", "delete.start_batch"):
        root = str(payload.get("root") or "").strip()
        permanent = bool(payload.get("permanent", False))
        raw_paths: list[str] = []
        rels = extract_delete_target_rels(action, payload)
        if action == "compare.delete_path" and not rels and root:
            raw_paths.append(root)
        else:
            for rel in rels:
                try:
                    raw_paths.append(fs_delete.resolve_compare_target(root, rel) if root else rel)
                except Exception:  # noqa: BLE001
                    raw_paths.append(os.path.join(root, rel) if root else rel)

        items_lines: list[str] = []
        total_bytes = 0
        any_unindexed = False
        for p in raw_paths:
            sz, unindexed, _from_snap = _resolve_size_for_confirm(p, known_map)
            if unindexed:
                any_unindexed = True
                tag = "unindexed" if is_en else "未在快照"
                prefix = f"[{tag:>10}] "
            else:
                total_bytes += sz
                prefix = f"[{_fmt_bytes(sz):>10}] " if sz > 0 else "             "
            items_lines.append(f"{prefix}{p}")
        if not items_lines:
            items_lines = ["(empty)" if is_en else "（未提供具体路径）"]

        count = len(raw_paths)
        if total_bytes > 0:
            if any_unindexed:
                size_clause = (
                    f"known {_fmt_bytes(total_bytes)} (unindexed folder(s) not in active snapshot)"
                    if is_en
                    else f"已知 {_fmt_bytes(total_bytes)}（另有目录未在当前快照中）"
                )
            else:
                size_clause = (
                    f"approx. {_fmt_bytes(total_bytes)}"
                    if is_en
                    else f"合计约 {_fmt_bytes(total_bytes)}"
                )
        elif any_unindexed:
            size_clause = (
                "not in active snapshot" if is_en else "未在当前快照中"
            )
        else:
            size_clause = "0 B"
        if permanent:
            return DangerConfirmRequest(
                action=action,
                level="danger",
                title=(
                    "Data Safety Caution: External CLI requests permanent deletion"
                    if is_en
                    else "数据安全需谨慎：外部命令请求永久删除文件"
                ),
                subtitle=(
                    f"Source: CLI ({action})  |  Mode: Permanent delete  |  {count} item(s), {size_clause}"
                    if is_en
                    else f"来源：CLI ({action})  |  方式：永久删除（不进回收站）  |  共 {count} 项，{size_clause}"
                ),
                banner=(
                    "This action cannot be undone. Listed files and folders will be permanently erased without going to the Recycle Bin. Verify every path carefully."
                    if is_en
                    else "此操作不可撤销。所列文件与目录将被彻底抹除且无法从回收站找回，请务必逐条核对完整路径后再决定是否放行。"
                ),
                items=items_lines,
                confirm_label="Delete Permanently" if is_en else "确认永久删除",
                cancel_label=cancel_label,
                setting_tip=setting_tip,
                window_title=win_title,
                timeout_s=timeout_s,
                theme=resolved_theme,
                lang=lang,
            )
        return DangerConfirmRequest(
            action=action,
            level="warn",
            title=(
                "Data Safety Caution: External CLI requests deleting disk files"
                if is_en
                else "数据安全需谨慎：外部命令请求删除磁盘文件"
            ),
            subtitle=(
                f"Source: CLI ({action})  |  Mode: Recycle Bin  |  {count} item(s), {size_clause}"
                if is_en
                else f"来源：CLI ({action})  |  方式：移至回收站  |  共 {count} 项，{size_clause}"
            ),
            banner=(
                "An external CLI command is requesting to move the listed files and folders to the Recycle Bin. Review each path before approving."
                if is_en
                else "外部命令行正在请求将下方文件与目录移入回收站，请逐条核对路径与体积。若非本人发起或对列表有疑问，请立即点击“取消”。"
            ),
            items=items_lines,
            confirm_label="Move to Trash" if is_en else "确认移入回收站",
            cancel_label=cancel_label,
            setting_tip=setting_tip,
            window_title=win_title,
            timeout_s=timeout_s,
            theme=resolved_theme,
            lang=lang,
        )

    if action in ("migrate.start", "migrate.remigrate", "migrate.restore"):
        src = str(payload.get("source") or payload.get("link") or "")
        dst = str(payload.get("dest") or "")
        lines = [
            f"动作：{action}" if not is_en else f"Action: {action}",
            f"源路径：{src}" if not is_en else f"Source: {src}",
        ]
        if dst:
            lines.append(f"目标路径：{dst}" if not is_en else f"Destination: {dst}")
        size_target = src
        if action in ("migrate.remigrate", "migrate.restore") and src:
            rec = fs_migrate.get_link_record(src) or {}
            if rec.get("target"):
                size_target = str(rec.get("target") or src)
        if size_target:
            sz, unindexed, _ = _resolve_size_for_confirm(size_target, known_map)
            if unindexed:
                lines.append(
                    "Folder size: not in active snapshot"
                    if is_en
                    else "目录大小：未在当前快照中"
                )
            elif sz > 0:
                lines.append(
                    f"目录大小：{_fmt_bytes(sz)}"
                    if not is_en
                    else f"Folder size: {_fmt_bytes(sz)}"
                )
        if action == "migrate.start":
            lines.append(f"原目录备份策略：{payload.get('backup_action') or 'keep'}" if not is_en else f"Backup policy: {payload.get('backup_action') or 'keep'}")
        elif action == "migrate.remigrate":
            lines.append(f"旧目标处理：{payload.get('old_target_action') or 'keep'}" if not is_en else f"Old target policy: {payload.get('old_target_action') or 'keep'}")
        elif action == "migrate.restore":
            perm = bool(payload.get("permanent", False))
            lines.append(f"清理方式：{'永久删除' if perm else '移至回收站'}" if not is_en else f"Cleanup: {'permanent' if perm else 'recycle bin'}")

        op_cn = {
            "migrate.start": "迁移目录",
            "migrate.remigrate": "二次迁移软链目录",
            "migrate.restore": "还原已迁移目录",
        }[action]
        op_en = {
            "migrate.start": "directory migration",
            "migrate.remigrate": "re-migration",
            "migrate.restore": "directory restore",
        }[action]
        return DangerConfirmRequest(
            action=action,
            level="warn",
            title=(
                f"Data Safety Caution: External CLI requests {op_en}"
                if is_en
                else f"数据安全需谨慎：外部命令请求{op_cn}"
            ),
            subtitle=f"Source: CLI ({action})" if is_en else f"来源：CLI ({action})",
            banner=(
                "Make sure the source and destination paths are correct and no programs are locking files inside the directory."
                if is_en
                else "即将移动目录数据并调整目录联接，请先确认路径无误且占用该目录的程序已关闭。"
            ),
            items=lines,
            confirm_label="Confirm Migration" if is_en else "确认执行",
            cancel_label=cancel_label,
            setting_tip=setting_tip,
            window_title=win_title,
            timeout_s=timeout_s,
            theme=resolved_theme,
            lang=lang,
        )

    if action in ("migrate.delete_link", "migrate.delete_old_target", "migrate.delete_link_backup"):
        link = str(payload.get("link") or payload.get("path") or "")
        permanent = bool(payload.get("permanent", False))
        rec = fs_migrate.get_link_record(link) or {}
        lines = [f"软链路径：{link}" if not is_en else f"Link path: {link}"]
        size_target = ""
        if action == "migrate.delete_old_target" and rec.get("old_target"):
            size_target = str(rec.get("old_target") or "")
            lines.append(f"旧迁移目标：{size_target}" if not is_en else f"Old target: {size_target}")
        if action == "migrate.delete_link_backup" and rec.get("backup"):
            size_target = str(rec.get("backup") or "")
            lines.append(f"原目录备份：{size_target}" if not is_en else f"Backup path: {size_target}")
        if size_target:
            sz, unindexed, _ = _resolve_size_for_confirm(size_target, known_map)
            if unindexed:
                lines.append(
                    "Folder size: not in active snapshot"
                    if is_en
                    else "目录大小：未在当前快照中"
                )
            elif sz > 0:
                lines.append(
                    f"目录大小：{_fmt_bytes(sz)}"
                    if not is_en
                    else f"Folder size: {_fmt_bytes(sz)}"
                )
        level = "danger" if permanent else "warn"
        return DangerConfirmRequest(
            action=action,
            level=level,
            title=(
                "Data Safety Caution: External CLI requests deleting link or backup"
                if is_en
                else "数据安全需谨慎：外部命令请求删除软链或备份"
            ),
            subtitle=(
                f"Source: CLI ({action})  |  Mode: {'Permanent' if permanent else 'Recycle Bin / Unlink'}"
                if is_en
                else f"来源：CLI ({action})  |  方式：{'永久删除' if permanent else '安全删除/移除联接'}"
            ),
            banner=(
                "Please verify the link and backup path below before approving."
                if is_en
                else "请核对下方软链与关联备份路径，确认无误后再放行执行。"
            ),
            items=lines,
            confirm_label="Confirm Delete" if is_en else "确认删除",
            cancel_label=cancel_label,
            setting_tip=setting_tip,
            window_title=win_title,
            timeout_s=timeout_s,
            theme=resolved_theme,
            lang=lang,
        )

    if action == "migrate.ask_reply":
        ask_id = int(payload.get("ask_id") or payload.get("askId") or 0)
        ask_act = str(
            payload.get("ask_action") or payload.get("reply_action") or payload.get("action") or "continue"
        ).strip().lower()
        kind = str(payload.get("kind") or "").strip().lower()
        root = str(payload.get("root") or payload.get("source") or "").strip()
        procs = [str(x).strip() for x in (payload.get("procs") or []) if str(x).strip()]
        files = [str(x).strip() for x in (payload.get("files") or []) if str(x).strip()]
        files_total = int(payload.get("filesTotal") or len(files) or 0)
        attempt = int(payload.get("attempt") or 0)
        is_force = ask_act == "force"

        kind_desc_zh = {
            "locks": "迁移前检测到文件被程序占用（locks）",
            "loop": "多轮补齐时检测到源目录仍有持续写入（loop）",
            "switch": f"切换目录联接前检测到写入或监测告警（switch 第 {max(1, attempt)} 次）",
        }.get(kind, f"迁移暂停询问（{kind or 'unknown'}）")
        kind_desc_en = {
            "locks": "Files locked by running processes before migration (locks)",
            "loop": "Ongoing writes detected during catch-up rounds (loop)",
            "switch": f"Write/watch warning right before junction switch (switch #{max(1, attempt)})",
        }.get(kind, f"Paused migration prompt ({kind or 'unknown'})")

        lines = [
            f"询问编号：#{ask_id}  |  阶段：{kind_desc_zh}"
            if not is_en
            else f"Prompt ID: #{ask_id}  |  Stage: {kind_desc_en}",
        ]
        if root:
            lines.append(f"源目录：{root}" if not is_en else f"Source folder: {root}")
        lines.append(
            f"疑似占用进程：{', '.join(procs) if procs else '（未识别到具体进程名，请自行核对）'}"
            if not is_en
            else f"Processes holding files: {', '.join(procs) if procs else '(unknown; verify manually)'}"
        )
        if files_total > 0 or files:
            lines.append(
                f"变动文件总数：{max(files_total, len(files))}"
                if not is_en
                else f"Changed files count: {max(files_total, len(files))}"
            )
            for rel in files[:8]:
                lines.append(f"  · {rel}")
            extra = max(files_total, len(files)) - min(8, len(files))
            if extra > 0:
                lines.append(
                    f"  ……以及另外 {extra} 个文件"
                    if not is_en
                    else f"  ... and {extra} more files"
                )

        if is_force:
            return DangerConfirmRequest(
                action=action,
                level="danger",
                title=(
                    "High-Risk Warning: External CLI requests forced switch on active folder"
                    if is_en
                    else "数据安全高危警告：外部命令请求强制切换被占用目录"
                ),
                subtitle=(
                    f"Source: CLI (migrate.ask_reply)  |  Prompt #{ask_id} -> force"
                    if is_en
                    else f"来源：CLI (migrate.ask_reply)  |  询问 #{ask_id} -> 强制切换（force）"
                ),
                banner=(
                    "Active writes or monitor warnings were detected on the source folder. Forcing the junction switch may corrupt or lose data currently being written, and this check cannot be bypassed by auto-approve settings."
                    if is_en
                    else "源目录仍检测到写入或监测告警，强制切换可能导致正在写入的文件损坏或丢失；此高危操作不可被免确认开关跳过。"
                ),
                items=lines,
                confirm_label="Force Switch" if is_en else "确认强制切换",
                cancel_label=cancel_label,
                setting_tip=(
                    "Notice: Forced junction switch always requires manual desktop confirmation."
                    if is_en
                    else "安全提示：强制切换始终需要人工桌面确认，不受免确认设置影响"
                ),
                window_title=win_title,
                timeout_s=timeout_s,
                theme=resolved_theme,
                lang=lang,
            )

        return DangerConfirmRequest(
            action=action,
            level="warn",
            title=(
                "Data Safety Caution: External CLI requests continuing paused migration"
                if is_en
                else "数据安全需谨慎：外部命令请求继续被占用的目录迁移"
            ),
            subtitle=(
                f"Source: CLI (migrate.ask_reply)  |  Prompt #{ask_id} -> continue"
                if is_en
                else f"来源：CLI (migrate.ask_reply)  |  询问 #{ask_id} -> 继续迁移（continue）"
            ),
            banner=(
                "Please make sure all programs locking the source folder below have been closed before continuing."
                if is_en
                else "请先确认已关闭下方占用源目录的程序，再放行继续迁移与复检。"
            ),
            items=lines,
            confirm_label="Confirm Continue" if is_en else "确认继续迁移",
            cancel_label=cancel_label,
            setting_tip=setting_tip,
            window_title=win_title,
            timeout_s=timeout_s,
            theme=resolved_theme,
            lang=lang,
        )

    if action == "settings.reset":
        lines = (
            [
                "The following settings will be reset to built-in defaults:",
                "  1. Delete blacklist rules & safety options",
                "  2. Custom snapshot folder pointer & scan preferences",
                "  3. Window, theme, and tray preferences",
            ]
            if is_en
            else [
                "将把全部软件设置恢复为内置默认值：",
                "  1. 清除自定义删除黑名单规则与安全开关配置",
                "  2. 重置自定义快照目录与扫描参数设置",
                "  3. 重置窗口、主题与托盘偏好",
            ]
        )
        return DangerConfirmRequest(
            action=action,
            level="warn",
            title=(
                "Data Safety Caution: External CLI requests resetting all settings"
                if is_en
                else "数据安全需谨慎：外部命令请求重置全部软件设置"
            ),
            subtitle=(
                "Source: CLI (settings.reset)  |  Restore default settings"
                if is_en
                else "来源：CLI (settings.reset)  |  清空并恢复默认设置"
            ),
            banner=(
                "Resetting settings will erase your custom delete blacklist and preferences. Verify this action was initiated by you."
                if is_en
                else "重置设置将清空您自定义的删除黑名单和各项偏好配置，请确认该操作为您本人发起。"
            ),
            items=lines,
            confirm_label="Reset Settings" if is_en else "确认重置设置",
            cancel_label=cancel_label,
            setting_tip=setting_tip,
            window_title=win_title,
            timeout_s=timeout_s,
            theme=resolved_theme,
            lang=lang,
        )

    if action == "delete.clear_history":
        return DangerConfirmRequest(
            action=action,
            level="warn",
            title=(
                "Data Safety Caution: External CLI requests clearing delete log"
                if is_en
                else "数据安全需谨慎：外部命令请求清空删除日志"
            ),
            subtitle=(
                "Source: CLI (delete.clear_history)  |  Clears persistent deletion audit log"
                if is_en
                else "来源：CLI (delete.clear_history)  |  将清空持久化删除调查日志"
            ),
            banner=(
                "Clearing delete_history.json removes audit records of past deletions (deleted files are not restored). Confirm only if you initiated this."
                if is_en
                else "清空 delete_history.json 将移除历史删除审计记录（不会恢复已删除的文件）。请仅在您本人主动需要清空调查记录时确认。"
            ),
            items=[
                "Target: delete_history.json (app data folder)"
                if is_en
                else "目标文件：数据文件夹中的 delete_history.json"
            ],
            confirm_label="Confirm Clear" if is_en else "确认清空日志",
            cancel_label=cancel_label,
            setting_tip=setting_tip,
            window_title=win_title,
            timeout_s=timeout_s,
            theme=resolved_theme,
            lang=lang,
        )

    # uninstall.wipe
    delete_data = bool(payload.get("delete_data", True))
    app_dir = ""
    try:
        app_dir = store.app_base_dir_path()
    except Exception:  # noqa: BLE001
        app_dir = ""
    lines = (
        [
            "The following app data and system entries will be removed:",
            f"  1. App data root: {app_dir or '(default)'}",
            f"  2. Delete snapshots & settings: {'Yes' if delete_data else 'No'}",
            "  3. Windows AutoStart scheduled task (if registered)",
        ]
        if is_en
        else [
            "将清除以下软件数据目录与系统项：",
            f"  1. 数据根目录：{app_dir or '（默认目录）'}",
            f"  2. 清空历史快照与设置：{'是' if delete_data else '否'}",
            "  3. Windows 开机计划任务：WhoShitsOnMyC_AutoStart（若已登记）",
        ]
    )
    return DangerConfirmRequest(
        action=action,
        level="danger",
        title=(
            "Data Safety Caution: External CLI requests uninstall & wipe"
            if is_en
            else "数据安全需谨慎：外部命令请求卸载并清空数据"
        ),
        subtitle=(
            "Source: CLI (uninstall.wipe)  |  Removes settings, snapshots and scheduled task"
            if is_en
            else "来源：CLI (uninstall.wipe)  |  将清除全部软件配置、快照记录与计划任务"
        ),
        banner=(
            "This action cannot be undone. All snapshots, settings and scheduled tasks will be permanently removed (your real disk files are untouched)."
            if is_en
            else "此操作不可撤销。所有历史快照、设置项与开机自启计划任务都将被永久移除，不会删除你的真实业务磁盘文件。"
        ),
        items=lines,
        confirm_label="Confirm Wipe" if is_en else "确认清空卸载",
        cancel_label=cancel_label,
        setting_tip=setting_tip,
        window_title=win_title,
        timeout_s=timeout_s,
        theme=resolved_theme,
        lang=lang,
    )


_FLASHWINFO_CLS: Any = None


def _get_flashwinfo_cls() -> Any:
    """惰性创建并缓存 Win32 FLASHWINFO 结构体类，避免重复类定义触发 ctypes argtypes 冲突。"""
    global _FLASHWINFO_CLS
    if _FLASHWINFO_CLS is None:
        from ctypes import wintypes

        class _FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("hwnd", wintypes.HWND),
                ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT),
                ("dwTimeout", wintypes.DWORD),
            ]

        _FLASHWINFO_CLS = _FLASHWINFO
    return _FLASHWINFO_CLS


def _present_topmost_and_flash(user32: Any, hwnd: Any) -> None:
    """破除 SW_HIDE 启动覆写并刷新强置顶，配合任务栏闪烁提醒用户，绝不触碰鼠标。"""
    if not user32 or not hwnd:
        return
    from ctypes import wintypes

    swp_flags = 0x0002 | 0x0001 | 0x0040  # SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
    try:
        user32.ShowWindow(hwnd, 5)
        user32.ShowWindow(hwnd, 5)
        user32.SetWindowPos(hwnd, wintypes.HWND(-2), 0, 0, 0, 0, swp_flags)
        user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, swp_flags)
        user32.UpdateWindow(hwnd)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001
        pass

    flash_fn = getattr(user32, "FlashWindowEx", None)
    if not callable(flash_fn):
        return
    try:
        flash_cls = _get_flashwinfo_cls()
        if isinstance(user32, ctypes.CDLL) and hasattr(flash_fn, "argtypes"):
            flash_fn.argtypes = [ctypes.POINTER(flash_cls)]
            flash_fn.restype = wintypes.BOOL
        fi = flash_cls()
        fi.cbSize = ctypes.sizeof(flash_cls)
        fi.hwnd = hwnd
        fi.dwFlags = 0x00000003 | 0x0000000C  # FLASHW_ALL | FLASHW_TIMERNOFG
        fi.uCount = 5
        fi.dwTimeout = 0
        flash_fn(ctypes.byref(fi))
    except Exception:  # noqa: BLE001
        pass


def show_native_danger_confirm(req: DangerConfirmRequest) -> str:
    """在 Windows 桌面弹出纯 Win32 原生独立确认窗，返回 'confirmed' | 'cancelled' | 'timeout'。"""
    if os.name != "nt":
        return "cancelled"

    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
    except OSError:
        dwmapi = None

    LRESULT = ctypes.c_ssize_t
    ULONG_PTR = ctypes.c_size_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    def rgb(r: int, g: int, b: int) -> int:
        return (b << 16) | (g << 8) | r

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wintypes.HDC),
            ("fErase", wintypes.BOOL),
            ("rcPaint", wintypes.RECT),
            ("fRestore", wintypes.BOOL),
            ("fIncUpdate", wintypes.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    class DRAWITEMSTRUCT(ctypes.Structure):
        _fields_ = [
            ("CtlType", wintypes.UINT),
            ("CtlID", wintypes.UINT),
            ("itemID", wintypes.UINT),
            ("itemAction", wintypes.UINT),
            ("itemState", wintypes.UINT),
            ("hwndItem", wintypes.HWND),
            ("hDC", wintypes.HDC),
            ("rcItem", wintypes.RECT),
            ("itemData", ULONG_PTR),
        ]

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
            ("lPrivate", wintypes.DWORD),
        ]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetFocus.argtypes = [wintypes.HWND]
    user32.GetFocus.restype = wintypes.HWND
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = LRESULT
    user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.BeginPaint.restype = wintypes.HDC
    user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.SetTimer.argtypes = [wintypes.HWND, ULONG_PTR, wintypes.UINT, wintypes.LPVOID]
    user32.KillTimer.argtypes = [wintypes.HWND, ULONG_PTR]
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadCursorW.restype = wintypes.HANDLE
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int

    gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
    gdi32.CreatePen.restype = wintypes.HPEN
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetBkColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.RoundRect.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.Ellipse.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.MoveToEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.LPVOID]
    gdi32.LineTo.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.GetTextExtentPoint32W.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.SIZE)]
    gdi32.GetTextExtentPoint32W.restype = wintypes.BOOL
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    win_env.enable_dpi_awareness(user32)
    dpi = win_env.get_dpi(user32=user32)
    scale = max(1.0, dpi / 96.0)
    S = lambda v: int(round(v * scale))

    dark = req.theme == "dark"
    is_warn = str(req.level or "").lower() == "warn"
    if dark:
        col_bg = rgb(20, 22, 26)
        col_footer = rgb(16, 18, 22)
        col_border = rgb(44, 48, 56)
        col_list_bg = rgb(16, 18, 22)
        col_text = rgb(232, 237, 242)
        col_muted = rgb(182, 191, 201)
        col_danger = rgb(255, 107, 97)
        col_danger_pressed = rgb(224, 82, 74)
        col_danger_bg = rgb(45, 24, 26)
        col_danger_border = rgb(120, 52, 54)
        col_warn = rgb(227, 179, 65)
        col_warn_bg = rgb(46, 37, 20)
        col_warn_border = rgb(128, 96, 36)
        col_cancel_bg = rgb(28, 31, 37)
        col_cancel_pressed = rgb(36, 40, 48)
        col_cancel_border = rgb(62, 68, 78)
        col_focus_border = rgb(96, 104, 118)
    else:
        col_bg = rgb(255, 255, 255)
        col_footer = rgb(245, 246, 248)
        col_border = rgb(212, 217, 223)
        col_list_bg = rgb(245, 246, 248)
        col_text = rgb(28, 33, 40)
        col_muted = rgb(68, 76, 86)
        col_danger = rgb(207, 34, 46)
        col_danger_pressed = rgb(176, 28, 38)
        col_danger_bg = rgb(254, 242, 242)
        col_danger_border = rgb(242, 196, 198)
        col_warn = rgb(154, 103, 0)
        col_warn_bg = rgb(254, 249, 235)
        col_warn_border = rgb(235, 207, 148)
        col_cancel_bg = rgb(255, 255, 255)
        col_cancel_pressed = rgb(236, 238, 241)
        col_cancel_border = rgb(212, 217, 223)
        col_focus_border = rgb(176, 184, 194)

    br_bg = gdi32.CreateSolidBrush(col_bg)
    br_footer = gdi32.CreateSolidBrush(col_footer)
    br_list = gdi32.CreateSolidBrush(col_list_bg)
    br_danger = gdi32.CreateSolidBrush(col_danger)
    br_danger_pressed = gdi32.CreateSolidBrush(col_danger_pressed)
    br_badge = gdi32.CreateSolidBrush(col_warn if is_warn else col_danger)
    br_banner_bg = gdi32.CreateSolidBrush(col_warn_bg if is_warn else col_danger_bg)
    br_cancel = gdi32.CreateSolidBrush(col_cancel_bg)
    br_cancel_pressed = gdi32.CreateSolidBrush(col_cancel_pressed)

    pen_border = gdi32.CreatePen(0, 1, col_border)
    pen_banner_border = gdi32.CreatePen(0, 1, col_warn_border if is_warn else col_danger_border)
    pen_badge = gdi32.CreatePen(0, 1, col_warn if is_warn else col_danger)
    pen_danger = gdi32.CreatePen(0, 1, col_danger)
    pen_cancel_border = gdi32.CreatePen(0, 1, col_cancel_border)
    pen_focus = gdi32.CreatePen(0, 1, col_focus_border)

    def make_font_px(px: int, weight: int = 400, face: str = "Microsoft YaHei UI") -> wintypes.HFONT:
        return gdi32.CreateFontW(-S(px), 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, 5, 0, face)

    font_title = make_font_px(16, 700)
    font_body = make_font_px(14, 400)
    font_btn = make_font_px(14, 600)
    font_note = make_font_px(12, 400)
    font_mono = make_font_px(12, 400, "Consolas")
    font_icon = make_font_px(16, 700, "Segoe UI")

    ID_EDIT_LIST = 1001
    ID_BTN_CONFIRM = 1002
    ID_BTN_CANCEL = 1003
    TIMER_COUNTDOWN = 2001

    list_text = "\r\n".join(req.items)
    state = {
        "result": "cancelled",
        "remaining": max(5, int(req.timeout_s or DEFAULT_CONFIRM_TIMEOUT_S)),
        "hwnd_edit": 0,
        "hwnd_confirm": 0,
        "hwnd_cancel": 0,
        "confirm_x": S(420),
    }
    win_w = S(680)
    win_h = S(500)
    footer_h = S(60)
    pad = S(16)
    is_en = str(req.lang or "zh").lower() == "en"

    def draw_button(dis: DRAWITEMSTRUCT) -> None:
        hdc = dis.hDC
        rc = dis.rcItem
        pressed = bool(dis.itemState & 0x0001)
        focused = bool(dis.itemState & 0x0010)
        is_confirm = dis.CtlID == ID_BTN_CONFIRM
        user32.FillRect(hdc, ctypes.byref(rc), br_footer)
        if is_confirm:
            brush = br_danger_pressed if pressed else br_danger
            pen = pen_danger
            text_color = rgb(255, 255, 255)
            label = req.confirm_label
        else:
            brush = br_cancel_pressed if pressed else br_cancel
            pen = pen_focus if focused else pen_cancel_border
            text_color = col_text
            label = req.cancel_label
        old_b = gdi32.SelectObject(hdc, brush)
        old_p = gdi32.SelectObject(hdc, pen)
        gdi32.RoundRect(hdc, rc.left, rc.top, rc.right, rc.bottom, S(6), S(6))
        gdi32.SelectObject(hdc, old_b)
        gdi32.SelectObject(hdc, old_p)
        old_f = gdi32.SelectObject(hdc, font_btn)
        gdi32.SetBkMode(hdc, 1)
        gdi32.SetTextColor(hdc, text_color)
        user32.DrawTextW(hdc, label, -1, ctypes.byref(rc), 0x0001 | 0x0004 | 0x0020 | 0x0800)
        gdi32.SelectObject(hdc, old_f)

    hinst = kernel32.GetModuleHandleW(None)

    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == 0x0001:  # WM_CREATE
            rc = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rc))
            cw = rc.right - rc.left
            ch = rc.bottom - rc.top
            list_top = S(142)
            list_h = max(S(100), ch - footer_h - list_top - S(40))
            hwnd_edit = user32.CreateWindowExW(
                0,
                "EDIT",
                "",
                0x40000000 | 0x10000000 | 0x00800000 | 0x00200000 | 0x00100000 | 0x0004 | 0x0800 | 0x0040 | 0x0080,
                pad,
                list_top,
                cw - pad * 2,
                list_h,
                hwnd,
                wintypes.HMENU(ID_EDIT_LIST),
                hinst,
                None,
            )
            user32.SendMessageW(hwnd_edit, 0x0030, font_mono, 1)
            # EM_SETLIMITTEXT = 0x00C5，传 0 解除 Win32 多行 EDIT 默认 30KB 截断上限
            user32.SendMessageW(hwnd_edit, 0x00C5, 0, 0)
            user32.SendMessageW(hwnd_edit, 0x00D3, 3, (S(8) << 16) | S(8))
            # WM_SETTEXT = 0x000C，解除上限后再写入完整路径清单
            text_buf = ctypes.create_unicode_buffer(list_text)
            user32.SendMessageW(hwnd_edit, 0x000C, 0, ctypes.addressof(text_buf))
            state["hwnd_edit"] = hwnd_edit

            def _measure_btn_w(label: str, min_w: int) -> int:
                hdc_m = user32.GetDC(hwnd)
                if not hdc_m:
                    return max(min_w, S(16) + len(label) * S(12))
                try:
                    old_fm = gdi32.SelectObject(hdc_m, font_btn)
                    sz = wintypes.SIZE()
                    ok = gdi32.GetTextExtentPoint32W(hdc_m, label, len(label), ctypes.byref(sz))
                    gdi32.SelectObject(hdc_m, old_fm)
                    if ok:
                        return max(min_w, int(sz.cx) + S(28))
                finally:
                    user32.ReleaseDC(hwnd, hdc_m)
                return min_w

            btn_w = _measure_btn_w(req.confirm_label, S(104))
            cancel_w = _measure_btn_w(req.cancel_label, S(96))
            btn_h = S(34)
            btn_y = ch - footer_h + (footer_h - btn_h) // 2
            cancel_x = cw - pad - cancel_w
            confirm_x = cancel_x - S(10) - btn_w
            state["confirm_x"] = confirm_x

            state["hwnd_confirm"] = user32.CreateWindowExW(
                0, "BUTTON", req.confirm_label, 0x40000000 | 0x10000000 | 0x00010000 | 0x0000000B,
                confirm_x, btn_y, btn_w, btn_h, hwnd, wintypes.HMENU(ID_BTN_CONFIRM), hinst, None,
            )
            state["hwnd_cancel"] = user32.CreateWindowExW(
                0, "BUTTON", req.cancel_label, 0x40000000 | 0x10000000 | 0x00010000 | 0x0000000B,
                cancel_x, btn_y, cancel_w, btn_h, hwnd, wintypes.HMENU(ID_BTN_CANCEL), hinst, None,
            )
            user32.SetFocus(state["hwnd_cancel"])
            user32.SetTimer(hwnd, TIMER_COUNTDOWN, 1000, None)
            return 0

        if msg == 0x0138:  # WM_CTLCOLORSTATIC
            hdc = wintypes.HDC(wparam)
            if lparam == state["hwnd_edit"]:
                gdi32.SetBkColor(hdc, col_list_bg)
                gdi32.SetTextColor(hdc, col_text)
                return br_list

        if msg == 0x002B:  # WM_DRAWITEM
            dis = ctypes.cast(lparam, ctypes.POINTER(DRAWITEMSTRUCT)).contents
            draw_button(dis)
            return 1

        if msg == 0x000F:  # WM_PAINT
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            rc = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rc))
            cw = rc.right - rc.left
            ch = rc.bottom - rc.top
            user32.FillRect(hdc, ctypes.byref(rc), br_bg)

            icon_d = S(32)
            icon_x = pad
            icon_y = S(18)
            old_b = gdi32.SelectObject(hdc, br_badge)
            old_p = gdi32.SelectObject(hdc, pen_badge)
            gdi32.Ellipse(hdc, icon_x, icon_y, icon_x + icon_d, icon_y + icon_d)
            gdi32.SelectObject(hdc, old_b)
            gdi32.SelectObject(hdc, old_p)

            rc_icon = wintypes.RECT(icon_x, icon_y, icon_x + icon_d, icon_y + icon_d)
            old_f = gdi32.SelectObject(hdc, font_icon)
            gdi32.SetBkMode(hdc, 1)
            gdi32.SetTextColor(hdc, rgb(255, 255, 255))
            user32.DrawTextW(hdc, "!", -1, ctypes.byref(rc_icon), 0x0001 | 0x0004 | 0x0020)

            text_x = icon_x + icon_d + S(12)
            rc_title = wintypes.RECT(text_x, S(16), cw - pad, S(40))
            gdi32.SelectObject(hdc, font_title)
            gdi32.SetTextColor(hdc, col_danger)
            user32.DrawTextW(hdc, req.title, -1, ctypes.byref(rc_title), 0x0020 | 0x0800)

            rc_sub = wintypes.RECT(text_x, S(42), cw - pad, S(62))
            gdi32.SelectObject(hdc, font_note)
            gdi32.SetTextColor(hdc, col_muted)
            user32.DrawTextW(hdc, req.subtitle, -1, ctypes.byref(rc_sub), 0x0020 | 0x0800)

            ban_rect = wintypes.RECT(pad, S(72), cw - pad, S(130))
            old_b = gdi32.SelectObject(hdc, br_banner_bg)
            old_p = gdi32.SelectObject(hdc, pen_banner_border)
            gdi32.RoundRect(hdc, ban_rect.left, ban_rect.top, ban_rect.right, ban_rect.bottom, S(6), S(6))
            gdi32.SelectObject(hdc, old_b)
            gdi32.SelectObject(hdc, old_p)

            rc_warn = wintypes.RECT(ban_rect.left + S(12), ban_rect.top + S(10), ban_rect.right - S(12), ban_rect.bottom - S(8))
            gdi32.SelectObject(hdc, font_body)
            gdi32.SetTextColor(hdc, col_text)
            user32.DrawTextW(hdc, req.banner, -1, ctypes.byref(rc_warn), 0x0010 | 0x0800)

            rc_tip = wintypes.RECT(pad, ch - footer_h - S(34), cw - pad, ch - footer_h - S(6))
            gdi32.SelectObject(hdc, font_note)
            gdi32.SetTextColor(hdc, col_muted)
            user32.DrawTextW(hdc, req.setting_tip, -1, ctypes.byref(rc_tip), 0x0010 | 0x0800)

            rc_footer = wintypes.RECT(0, ch - footer_h, cw, ch)
            user32.FillRect(hdc, ctypes.byref(rc_footer), br_footer)
            old_p = gdi32.SelectObject(hdc, pen_border)
            gdi32.MoveToEx(hdc, 0, ch - footer_h, None)
            gdi32.LineTo(hdc, cw, ch - footer_h)
            gdi32.SelectObject(hdc, old_p)

            cd_text = (
                f"Auto-reject in {state['remaining']}s"
                if is_en
                else f"{state['remaining']} 秒内未确认将自动拒绝"
            )
            cd_right = max(pad + S(80), int(state["confirm_x"]) - S(12))
            rc_cd = wintypes.RECT(pad, ch - footer_h, cd_right, ch)
            gdi32.SelectObject(hdc, font_note)
            gdi32.SetTextColor(hdc, col_muted)
            user32.DrawTextW(hdc, cd_text, -1, ctypes.byref(rc_cd), 0x0004 | 0x0020 | 0x0800)

            gdi32.SelectObject(hdc, old_f)
            user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0

        if msg == 0x0111:  # WM_COMMAND
            cid = wparam & 0xFFFF
            if cid == ID_BTN_CONFIRM:
                state["result"] = "confirmed"
                user32.DestroyWindow(hwnd)
                return 0
            if cid == ID_BTN_CANCEL:
                state["result"] = "cancelled"
                user32.DestroyWindow(hwnd)
                return 0

        if msg == 0x0113:  # WM_TIMER
            if wparam == TIMER_COUNTDOWN:
                state["remaining"] -= 1
                if state["remaining"] <= 0:
                    state["result"] = "timeout"
                    user32.DestroyWindow(hwnd)
                    return 0
                rc = wintypes.RECT()
                user32.GetClientRect(hwnd, ctypes.byref(rc))
                cd_right = max(pad + S(80), int(state["confirm_x"]) - S(12))
                rc_cd = wintypes.RECT(0, rc.bottom - footer_h, cd_right, rc.bottom)
                user32.InvalidateRect(hwnd, ctypes.byref(rc_cd), False)
                return 0

        if msg == 0x0010:  # WM_CLOSE
            state["result"] = "cancelled"
            user32.DestroyWindow(hwnd)
            return 0

        if msg == 0x0002:  # WM_DESTROY
            user32.KillTimer(hwnd, TIMER_COUNTDOWN)
            user32.PostQuitMessage(0)
            return 0

        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    cls_name = f"WsmcDangerConfirm_{os.getpid()}_{id(req)}"
    wnd_proc_ref = WNDPROC(wnd_proc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = wnd_proc_ref
    wc.hInstance = hinst
    wc.hCursor = user32.LoadCursorW(None, ctypes.cast(32512, wintypes.LPCWSTR))
    wc.hbrBackground = br_bg
    wc.lpszClassName = cls_name
    registered = bool(user32.RegisterClassExW(ctypes.byref(wc)))

    scr_w = user32.GetSystemMetrics(0)
    scr_h = user32.GetSystemMetrics(1)
    pos_x = max(0, (scr_w - win_w) // 2)
    pos_y = max(0, (scr_h - win_h) // 2)

    try:
        hwnd = user32.CreateWindowExW(
            0x00000008 | 0x00000001 | 0x00040000,  # WS_EX_TOPMOST | WS_EX_DLGMODALFRAME | WS_EX_APPWINDOW
            cls_name,
            req.window_title,
            0x00C00000 | 0x00080000 | 0x02000000,  # WS_CAPTION | WS_SYSMENU | WS_CLIPCHILDREN
            pos_x,
            pos_y,
            win_w,
            win_h,
            None,
            None,
            hinst,
            None,
        )
        if hwnd:
            if dwmapi is not None:
                try:
                    pref = ctypes.c_int(2)
                    dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
                    if dark:
                        dark_val = ctypes.c_int(1)
                        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
                except Exception:
                    pass
            # 刷新置顶并闪烁任务栏提醒用户（兼容 windowsHide / SW_HIDE 启动）
            _present_topmost_and_flash(user32, hwnd)
            msg = MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0100:  # WM_KEYDOWN
                    if msg.wParam == 0x1B:  # VK_ESCAPE
                        user32.SendMessageW(hwnd, 0x0010, 0, 0)
                        continue
                    if msg.wParam == 0x0D:  # VK_RETURN
                        if user32.GetFocus() == state["hwnd_confirm"]:
                            state["result"] = "confirmed"
                        else:
                            state["result"] = "cancelled"
                        user32.DestroyWindow(hwnd)
                        continue
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        if registered:
            user32.UnregisterClassW(cls_name, hinst)
        for obj in (
            br_bg, br_footer, br_list, br_danger, br_danger_pressed, br_badge, br_banner_bg,
            br_cancel, br_cancel_pressed, pen_border, pen_banner_border, pen_badge, pen_danger,
            pen_cancel_border, pen_focus, font_title, font_note, font_body, font_mono,
            font_btn, font_icon,
        ):
            gdi32.DeleteObject(obj)

    return state["result"]


@dataclass(slots=True)
class SafetyRiskConfirmRequest:
    """数据安全风险与免责确认原生弹窗展示模型（供外部 CLI 首次调用触发）。"""

    window_title: str
    title: str
    subtitle: str
    banner: str
    bullets: list[str] = field(default_factory=list)
    checkbox_label: str = "下次不再提醒"
    accept_label: str = "我知道了"
    reject_label: str = "拒绝并退出"
    setting_tip: str = ""
    timeout_s: int = DEFAULT_CONFIRM_TIMEOUT_S
    theme: str = "light"
    lang: str = "zh"


def build_safety_risk_confirm_request(
    *,
    action: str = "",
    lang: str = "zh",
    theme: str = "light",
    timeout_s: int = DEFAULT_CONFIRM_TIMEOUT_S,
) -> SafetyRiskConfirmRequest:
    """构造数据安全风险与免责确认窗的中英文内容模型。"""
    is_en = str(lang or "zh").lower() == "en"
    resolved_theme = "dark" if str(theme or "").lower() == "dark" else "light"
    act_hint = str(action or "").strip()

    if is_en:
        subtitle = (
            f"Triggered by external CLI / AI request ({act_hint})"
            if act_hint
            else "Triggered by external CLI / AI request"
        )
        return SafetyRiskConfirmRequest(
            window_title="WhoShitsOnMyC - Data Safety Risk Notice",
            title="Data Safety Warning: Please Verify All Actions Yourself",
            subtitle=subtitle,
            banner=(
                "Using this app or letting AI assist with disk inspection, cleanup, or directory migration "
                "may carry irreversible data-loss risk. The app makes every reasonable effort to protect your data, "
                "but all risks and consequences are solely your responsibility."
            ),
            bullets=[
                "1. AI analysis and operation suggestions are NOT trustworthy and may contain misjudgments or mistakes. You must personally verify every path and action.",
                "2. Always back up important files before deleting data or migrating directories. Declining will exit WhoShitsOnMyC and stop AI immediately.",
                "3. Clicking \"I Understand\" means you acknowledge these risks and accept full responsibility for any outcome.",
            ],
            checkbox_label="Do not remind me again (can be re-enabled in Settings -> General)",
            accept_label="I Understand",
            reject_label="Decline & Exit",
            setting_tip="Security lock: External CLI/AI cannot disable this reminder; only you can toggle it in desktop UI.",
            timeout_s=timeout_s,
            theme=resolved_theme,
            lang="en",
        )

    subtitle = (
        f"触发来源：外部命令行 / AI 首次调用（{act_hint}）"
        if act_hint
        else "触发来源：外部命令行 / AI 首次调用"
    )
    return SafetyRiskConfirmRequest(
        window_title="WhoShitsOnMyC - 数据安全风险提示",
        title="数据无价，请务必自行辨认并审慎核实",
        subtitle=subtitle,
        banner=(
            "使用本软件或交由AI进行磁盘排查、清理与目录迁移均可能存在不可逆的数据丢失风险，"
            "软件会尽可能的保证但一切风险与后果均由您自行承担。"
        ),
        bullets=[
            "1. AI 的分析、判断与操作建议并不可信，随时可能出现误判或误操作，请务必由您本人逐项辨认核实。",
            "2. 请提前做好重要数据备份；若您点击“拒绝并退出”，软件将立即退出并阻止 AI 继续操作，直到您重新打开并同意。",
            "3. 点击“我知道了”即代表您已知悉上述风险，并同意自行承担由此产生的一切数据与操作风险。",
        ],
        checkbox_label="下次不再提醒（可在“设置 → 通用”中重新开启）",
        accept_label="我知道了",
        reject_label="拒绝并退出",
        setting_tip="安全限制：外部命令行与 AI 无法关闭此提醒，仅支持由您本人在桌面弹窗或软件设置页更改。",
        timeout_s=timeout_s,
        theme=resolved_theme,
        lang="zh",
    )


WM_WSMC_SAFETY_EXTERNAL = 0x8000 + 41  # WM_APP + 41：外部（如 GUI）同步决策并关闭当前原生窗


def close_native_safety_risk_window(hwnd: int, *, accepted: bool) -> bool:
    """从其他线程通知正在显示的原生安全风险确认窗立即按外部决议关闭。"""
    if os.name != "nt" or not hwnd:
        return False
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        return bool(user32.PostMessageW(wintypes.HWND(int(hwnd)), WM_WSMC_SAFETY_EXTERNAL, 1 if accepted else 0, 0))
    except Exception:  # noqa: BLE001
        return False


def show_native_safety_risk_confirm(
    req: SafetyRiskConfirmRequest,
    *,
    on_hwnd: Any = None,
) -> dict[str, Any]:
    """在独立 Win32 原生置顶模态窗中展示数据安全风险确认（含自绘深浅适配复选框）。

    返回值：``{"decision": "accepted" | "rejected" | "timeout", "dont_remind": bool}``。
    非 Windows 平台安全回退返回拒绝。
    """
    if os.name != "nt":
        return {"decision": "rejected", "dont_remind": False}

    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
    except OSError:
        dwmapi = None

    LRESULT = ctypes.c_ssize_t
    ULONG_PTR = ctypes.c_size_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    def rgb(r: int, g: int, b: int) -> int:
        return (b << 16) | (g << 8) | r

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wintypes.HDC),
            ("fErase", wintypes.BOOL),
            ("rcPaint", wintypes.RECT),
            ("fRestore", wintypes.BOOL),
            ("fIncUpdate", wintypes.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    class DRAWITEMSTRUCT(ctypes.Structure):
        _fields_ = [
            ("CtlType", wintypes.UINT),
            ("CtlID", wintypes.UINT),
            ("itemID", wintypes.UINT),
            ("itemAction", wintypes.UINT),
            ("itemState", wintypes.UINT),
            ("hwndItem", wintypes.HWND),
            ("hDC", wintypes.HDC),
            ("rcItem", wintypes.RECT),
            ("itemData", ULONG_PTR),
        ]

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
            ("lPrivate", wintypes.DWORD),
        ]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetFocus.argtypes = [wintypes.HWND]
    user32.GetFocus.restype = wintypes.HWND
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = LRESULT
    user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.BeginPaint.restype = wintypes.HDC
    user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.SetTimer.argtypes = [wintypes.HWND, ULONG_PTR, wintypes.UINT, wintypes.LPVOID]
    user32.KillTimer.argtypes = [wintypes.HWND, ULONG_PTR]
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadCursorW.restype = wintypes.HANDLE
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int

    gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
    gdi32.CreatePen.restype = wintypes.HPEN
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetBkColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.RoundRect.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.Ellipse.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.MoveToEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.LPVOID]
    gdi32.LineTo.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.GetTextExtentPoint32W.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.SIZE)]
    gdi32.GetTextExtentPoint32W.restype = wintypes.BOOL
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    win_env.enable_dpi_awareness(user32)
    dpi = win_env.get_dpi(user32=user32)
    scale = max(1.0, dpi / 96.0)
    S = lambda v: int(round(v * scale))

    dark = req.theme == "dark"
    if dark:
        col_bg = rgb(20, 22, 26)
        col_footer = rgb(16, 18, 22)
        col_border = rgb(44, 48, 56)
        col_card_bg = rgb(26, 29, 35)
        col_text = rgb(232, 237, 242)
        col_muted = rgb(182, 191, 201)
        col_warn = rgb(227, 179, 65)
        col_warn_bg = rgb(46, 37, 20)
        col_warn_border = rgb(128, 96, 36)
        col_primary = rgb(47, 129, 247)
        col_primary_pressed = rgb(31, 111, 235)
        col_reject_bg = rgb(28, 31, 37)
        col_reject_pressed = rgb(36, 40, 48)
        col_reject_border = rgb(62, 68, 78)
        col_focus_border = rgb(110, 122, 140)
        col_chk_bg = rgb(24, 27, 32)
    else:
        col_bg = rgb(255, 255, 255)
        col_footer = rgb(245, 246, 248)
        col_border = rgb(212, 217, 223)
        col_card_bg = rgb(248, 249, 251)
        col_text = rgb(28, 33, 40)
        col_muted = rgb(68, 76, 86)
        col_warn = rgb(154, 103, 0)
        col_warn_bg = rgb(254, 249, 235)
        col_warn_border = rgb(235, 207, 148)
        col_primary = rgb(31, 111, 235)
        col_primary_pressed = rgb(20, 90, 200)
        col_reject_bg = rgb(255, 255, 255)
        col_reject_pressed = rgb(236, 238, 241)
        col_reject_border = rgb(212, 217, 223)
        col_focus_border = rgb(140, 152, 168)
        col_chk_bg = rgb(255, 255, 255)

    br_bg = gdi32.CreateSolidBrush(col_bg)
    br_footer = gdi32.CreateSolidBrush(col_footer)
    br_card = gdi32.CreateSolidBrush(col_card_bg)
    br_badge = gdi32.CreateSolidBrush(col_warn)
    br_banner_bg = gdi32.CreateSolidBrush(col_warn_bg)
    br_primary = gdi32.CreateSolidBrush(col_primary)
    br_primary_pressed = gdi32.CreateSolidBrush(col_primary_pressed)
    br_reject = gdi32.CreateSolidBrush(col_reject_bg)
    br_reject_pressed = gdi32.CreateSolidBrush(col_reject_pressed)
    br_chk_bg = gdi32.CreateSolidBrush(col_chk_bg)

    pen_border = gdi32.CreatePen(0, 1, col_border)
    pen_banner_border = gdi32.CreatePen(0, 1, col_warn_border)
    pen_badge = gdi32.CreatePen(0, 1, col_warn)
    pen_primary = gdi32.CreatePen(0, 1, col_primary)
    pen_reject_border = gdi32.CreatePen(0, 1, col_reject_border)
    pen_focus = gdi32.CreatePen(0, 1, col_focus_border)
    pen_check = gdi32.CreatePen(0, max(2, S(2)), rgb(255, 255, 255))

    def make_font_px(px: int, weight: int = 400, face: str = "Microsoft YaHei UI") -> wintypes.HFONT:
        return gdi32.CreateFontW(-S(px), 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, 5, 0, face)

    font_title = make_font_px(16, 700)
    font_body = make_font_px(13, 400)
    font_btn = make_font_px(14, 600)
    font_note = make_font_px(12, 400)
    font_icon = make_font_px(16, 700, "Segoe UI")

    ID_CHK_DONT_REMIND = 1101
    ID_BTN_ACCEPT = 1102
    ID_BTN_REJECT = 1103
    TIMER_COUNTDOWN = 2101

    state: dict[str, Any] = {
        "decision": "rejected",
        "dont_remind": False,
        "remaining": max(5, int(req.timeout_s or DEFAULT_CONFIRM_TIMEOUT_S)),
        "hwnd_chk": 0,
        "hwnd_accept": 0,
        "hwnd_reject": 0,
        "accept_x": S(400),
    }
    win_w = S(660)
    win_h = S(490)
    footer_h = S(62)
    pad = S(18)
    is_en = str(req.lang or "zh").lower() == "en"

    def draw_control(dis: DRAWITEMSTRUCT) -> None:
        hdc = dis.hDC
        rc = dis.rcItem
        pressed = bool(dis.itemState & 0x0001)
        focused = bool(dis.itemState & 0x0010)
        if dis.CtlID == ID_CHK_DONT_REMIND:
            user32.FillRect(hdc, ctypes.byref(rc), br_bg)
            box_sz = S(16)
            box_x = rc.left + S(2)
            box_y = rc.top + max(0, (rc.bottom - rc.top - box_sz) // 2)
            checked = bool(state["dont_remind"])
            old_b = gdi32.SelectObject(hdc, br_primary if checked else br_chk_bg)
            old_p = gdi32.SelectObject(hdc, pen_primary if checked else (pen_focus if focused else pen_reject_border))
            gdi32.RoundRect(hdc, box_x, box_y, box_x + box_sz, box_y + box_sz, S(4), S(4))
            gdi32.SelectObject(hdc, old_b)
            gdi32.SelectObject(hdc, old_p)
            if checked:
                old_cp = gdi32.SelectObject(hdc, pen_check)
                gdi32.MoveToEx(hdc, box_x + S(3), box_y + S(8), None)
                gdi32.LineTo(hdc, box_x + S(7), box_y + S(12))
                gdi32.LineTo(hdc, box_x + S(13), box_y + S(4))
                gdi32.SelectObject(hdc, old_cp)
            rc_lbl = wintypes.RECT(box_x + box_sz + S(8), rc.top, rc.right, rc.bottom)
            old_f = gdi32.SelectObject(hdc, font_body)
            gdi32.SetBkMode(hdc, 1)
            gdi32.SetTextColor(hdc, col_text)
            user32.DrawTextW(hdc, req.checkbox_label, -1, ctypes.byref(rc_lbl), 0x0004 | 0x0020 | 0x0800)
            gdi32.SelectObject(hdc, old_f)
            return

        is_accept = dis.CtlID == ID_BTN_ACCEPT
        user32.FillRect(hdc, ctypes.byref(rc), br_footer)
        if is_accept:
            brush = br_primary_pressed if pressed else br_primary
            pen = pen_primary
            text_color = rgb(255, 255, 255)
            label = req.accept_label
        else:
            brush = br_reject_pressed if pressed else br_reject
            pen = pen_focus if focused else pen_reject_border
            text_color = col_text
            label = req.reject_label
        old_b = gdi32.SelectObject(hdc, brush)
        old_p = gdi32.SelectObject(hdc, pen)
        gdi32.RoundRect(hdc, rc.left, rc.top, rc.right, rc.bottom, S(6), S(6))
        gdi32.SelectObject(hdc, old_b)
        gdi32.SelectObject(hdc, old_p)
        old_f = gdi32.SelectObject(hdc, font_btn)
        gdi32.SetBkMode(hdc, 1)
        gdi32.SetTextColor(hdc, text_color)
        user32.DrawTextW(hdc, label, -1, ctypes.byref(rc), 0x0001 | 0x0004 | 0x0020 | 0x0800)
        gdi32.SelectObject(hdc, old_f)

    hinst = kernel32.GetModuleHandleW(None)

    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == 0x0001:  # WM_CREATE
            rc = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rc))
            cw = rc.right - rc.left
            ch = rc.bottom - rc.top

            chk_y = ch - footer_h - S(58)
            chk_h = S(26)
            state["hwnd_chk"] = user32.CreateWindowExW(
                0, "BUTTON", req.checkbox_label, 0x40000000 | 0x10000000 | 0x00010000 | 0x0000000B,
                pad, chk_y, cw - pad * 2, chk_h, hwnd, wintypes.HMENU(ID_CHK_DONT_REMIND), hinst, None,
            )

            def _measure_btn_w(label: str, min_w: int) -> int:
                hdc_m = user32.GetDC(hwnd)
                if not hdc_m:
                    return max(min_w, S(16) + len(label) * S(12))
                try:
                    old_fm = gdi32.SelectObject(hdc_m, font_btn)
                    sz = wintypes.SIZE()
                    ok = gdi32.GetTextExtentPoint32W(hdc_m, label, len(label), ctypes.byref(sz))
                    gdi32.SelectObject(hdc_m, old_fm)
                    if ok:
                        return max(min_w, int(sz.cx) + S(28))
                finally:
                    user32.ReleaseDC(hwnd, hdc_m)
                return min_w

            accept_w = _measure_btn_w(req.accept_label, S(104))
            reject_w = _measure_btn_w(req.reject_label, S(104))
            btn_h = S(34)
            btn_y = ch - footer_h + (footer_h - btn_h) // 2
            reject_x = cw - pad - reject_w
            accept_x = reject_x - S(10) - accept_w
            state["accept_x"] = accept_x

            state["hwnd_accept"] = user32.CreateWindowExW(
                0, "BUTTON", req.accept_label, 0x40000000 | 0x10000000 | 0x00010000 | 0x0000000B,
                accept_x, btn_y, accept_w, btn_h, hwnd, wintypes.HMENU(ID_BTN_ACCEPT), hinst, None,
            )
            state["hwnd_reject"] = user32.CreateWindowExW(
                0, "BUTTON", req.reject_label, 0x40000000 | 0x10000000 | 0x00010000 | 0x0000000B,
                reject_x, btn_y, reject_w, btn_h, hwnd, wintypes.HMENU(ID_BTN_REJECT), hinst, None,
            )
            # 默认焦点落在安全操作“拒绝并退出”，防止盲敲回车或空格误同意
            user32.SetFocus(state["hwnd_reject"])
            user32.SetTimer(hwnd, TIMER_COUNTDOWN, 1000, None)
            return 0

        if msg == 0x002B:  # WM_DRAWITEM
            dis = ctypes.cast(lparam, ctypes.POINTER(DRAWITEMSTRUCT)).contents
            draw_control(dis)
            return 1

        if msg == 0x000F:  # WM_PAINT
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            rc = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rc))
            cw = rc.right - rc.left
            ch = rc.bottom - rc.top
            user32.FillRect(hdc, ctypes.byref(rc), br_bg)

            icon_d = S(32)
            icon_x = pad
            icon_y = S(18)
            old_b = gdi32.SelectObject(hdc, br_badge)
            old_p = gdi32.SelectObject(hdc, pen_badge)
            gdi32.Ellipse(hdc, icon_x, icon_y, icon_x + icon_d, icon_y + icon_d)
            gdi32.SelectObject(hdc, old_b)
            gdi32.SelectObject(hdc, old_p)

            rc_icon = wintypes.RECT(icon_x, icon_y, icon_x + icon_d, icon_y + icon_d)
            old_f = gdi32.SelectObject(hdc, font_icon)
            gdi32.SetBkMode(hdc, 1)
            gdi32.SetTextColor(hdc, rgb(255, 255, 255))
            user32.DrawTextW(hdc, "!", -1, ctypes.byref(rc_icon), 0x0001 | 0x0004 | 0x0020)

            text_x = icon_x + icon_d + S(12)
            rc_title = wintypes.RECT(text_x, S(16), cw - pad, S(40))
            gdi32.SelectObject(hdc, font_title)
            gdi32.SetTextColor(hdc, col_warn)
            user32.DrawTextW(hdc, req.title, -1, ctypes.byref(rc_title), 0x0020 | 0x0800)

            rc_sub = wintypes.RECT(text_x, S(42), cw - pad, S(62))
            gdi32.SelectObject(hdc, font_note)
            gdi32.SetTextColor(hdc, col_muted)
            user32.DrawTextW(hdc, req.subtitle, -1, ctypes.byref(rc_sub), 0x0020 | 0x0800)

            ban_rect = wintypes.RECT(pad, S(72), cw - pad, S(132))
            old_b = gdi32.SelectObject(hdc, br_banner_bg)
            old_p = gdi32.SelectObject(hdc, pen_banner_border)
            gdi32.RoundRect(hdc, ban_rect.left, ban_rect.top, ban_rect.right, ban_rect.bottom, S(6), S(6))
            gdi32.SelectObject(hdc, old_b)
            gdi32.SelectObject(hdc, old_p)

            rc_warn = wintypes.RECT(ban_rect.left + S(12), ban_rect.top + S(10), ban_rect.right - S(12), ban_rect.bottom - S(8))
            gdi32.SelectObject(hdc, font_body)
            gdi32.SetTextColor(hdc, col_text)
            user32.DrawTextW(hdc, req.banner, -1, ctypes.byref(rc_warn), 0x0010 | 0x0800)

            card_top = S(144)
            card_bot = ch - footer_h - S(70)
            card_rect = wintypes.RECT(pad, card_top, cw - pad, card_bot)
            old_b = gdi32.SelectObject(hdc, br_card)
            old_p = gdi32.SelectObject(hdc, pen_border)
            gdi32.RoundRect(hdc, card_rect.left, card_rect.top, card_rect.right, card_rect.bottom, S(6), S(6))
            gdi32.SelectObject(hdc, old_b)
            gdi32.SelectObject(hdc, old_p)

            bullets_text = "\n\n".join(req.bullets)
            rc_bullets = wintypes.RECT(card_rect.left + S(14), card_rect.top + S(12), card_rect.right - S(14), card_rect.bottom - S(10))
            gdi32.SelectObject(hdc, font_body)
            gdi32.SetTextColor(hdc, col_text)
            user32.DrawTextW(hdc, bullets_text, -1, ctypes.byref(rc_bullets), 0x0010 | 0x0800)

            rc_tip = wintypes.RECT(pad, ch - footer_h - S(28), cw - pad, ch - footer_h - S(4))
            gdi32.SelectObject(hdc, font_note)
            gdi32.SetTextColor(hdc, col_muted)
            user32.DrawTextW(hdc, req.setting_tip, -1, ctypes.byref(rc_tip), 0x0010 | 0x0800)

            rc_footer = wintypes.RECT(0, ch - footer_h, cw, ch)
            user32.FillRect(hdc, ctypes.byref(rc_footer), br_footer)
            old_p = gdi32.SelectObject(hdc, pen_border)
            gdi32.MoveToEx(hdc, 0, ch - footer_h, None)
            gdi32.LineTo(hdc, cw, ch - footer_h)
            gdi32.SelectObject(hdc, old_p)

            cd_text = (
                f"Auto-decline in {state['remaining']}s"
                if is_en
                else f"{state['remaining']} 秒内未确认将自动拒绝并退出"
            )
            cd_right = max(pad + S(80), int(state["accept_x"]) - S(12))
            rc_cd = wintypes.RECT(pad, ch - footer_h, cd_right, ch)
            gdi32.SelectObject(hdc, font_note)
            gdi32.SetTextColor(hdc, col_muted)
            user32.DrawTextW(hdc, cd_text, -1, ctypes.byref(rc_cd), 0x0004 | 0x0020 | 0x0800)

            gdi32.SelectObject(hdc, old_f)
            user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0

        if msg == 0x0111:  # WM_COMMAND
            cid = wparam & 0xFFFF
            if cid == ID_CHK_DONT_REMIND:
                state["dont_remind"] = not bool(state["dont_remind"])
                user32.InvalidateRect(state["hwnd_chk"], None, False)
                return 0
            if cid == ID_BTN_ACCEPT:
                state["decision"] = "accepted"
                user32.DestroyWindow(hwnd)
                return 0
            if cid == ID_BTN_REJECT:
                state["decision"] = "rejected"
                user32.DestroyWindow(hwnd)
                return 0

        if msg == 0x0113:  # WM_TIMER
            if wparam == TIMER_COUNTDOWN:
                state["remaining"] -= 1
                if state["remaining"] <= 0:
                    state["decision"] = "timeout"
                    user32.DestroyWindow(hwnd)
                    return 0
                rc = wintypes.RECT()
                user32.GetClientRect(hwnd, ctypes.byref(rc))
                cd_right = max(pad + S(80), int(state["accept_x"]) - S(12))
                rc_cd = wintypes.RECT(0, rc.bottom - footer_h, cd_right, rc.bottom)
                user32.InvalidateRect(hwnd, ctypes.byref(rc_cd), False)
                return 0

        if msg == WM_WSMC_SAFETY_EXTERNAL:
            state["decision"] = "accepted" if int(wparam) == 1 else "rejected"
            state["dont_remind"] = False
            user32.DestroyWindow(hwnd)
            return 0

        if msg == 0x0010:  # WM_CLOSE
            state["decision"] = "rejected"
            user32.DestroyWindow(hwnd)
            return 0

        if msg == 0x0002:  # WM_DESTROY
            user32.KillTimer(hwnd, TIMER_COUNTDOWN)
            user32.PostQuitMessage(0)
            return 0

        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    cls_name = f"WsmcSafetyRiskConfirm_{os.getpid()}_{id(req)}"
    wnd_proc_ref = WNDPROC(wnd_proc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = wnd_proc_ref
    wc.hInstance = hinst
    wc.hCursor = user32.LoadCursorW(None, ctypes.cast(32512, wintypes.LPCWSTR))
    wc.hbrBackground = br_bg
    wc.lpszClassName = cls_name
    registered = bool(user32.RegisterClassExW(ctypes.byref(wc)))

    scr_w = user32.GetSystemMetrics(0)
    scr_h = user32.GetSystemMetrics(1)
    pos_x = max(0, (scr_w - win_w) // 2)
    pos_y = max(0, (scr_h - win_h) // 2)

    try:
        hwnd = user32.CreateWindowExW(
            0x00000008 | 0x00000001 | 0x00040000,  # WS_EX_TOPMOST | WS_EX_DLGMODALFRAME | WS_EX_APPWINDOW
            cls_name,
            req.window_title,
            0x00C00000 | 0x00080000 | 0x02000000,  # WS_CAPTION | WS_SYSMENU | WS_CLIPCHILDREN
            pos_x,
            pos_y,
            win_w,
            win_h,
            None,
            None,
            hinst,
            None,
        )
        if hwnd:
            if callable(on_hwnd):
                try:
                    on_hwnd(int(hwnd))
                except Exception:
                    pass
            if dwmapi is not None:
                try:
                    pref = ctypes.c_int(2)
                    dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
                    if dark:
                        dark_val = ctypes.c_int(1)
                        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
                except Exception:
                    pass
            # 刷新置顶并闪烁任务栏提醒用户（兼容 windowsHide / SW_HIDE 启动）
            _present_topmost_and_flash(user32, hwnd)
            msg = MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0100:  # WM_KEYDOWN
                    if msg.wParam == 0x1B:  # VK_ESCAPE
                        user32.SendMessageW(hwnd, 0x0010, 0, 0)
                        continue
                    if msg.wParam == 0x09:  # VK_TAB
                        order = [state["hwnd_chk"], state["hwnd_accept"], state["hwnd_reject"]]
                        cur_f = user32.GetFocus()
                        idx = order.index(cur_f) if cur_f in order else 0
                        user32.SetFocus(order[(idx + 1) % len(order)])
                        continue
                    if msg.wParam == 0x20 and user32.GetFocus() == state["hwnd_chk"]:  # VK_SPACE
                        state["dont_remind"] = not bool(state["dont_remind"])
                        user32.InvalidateRect(state["hwnd_chk"], None, False)
                        continue
                    if msg.wParam == 0x0D:  # VK_RETURN
                        focused = user32.GetFocus()
                        if focused == state["hwnd_chk"]:
                            state["dont_remind"] = not bool(state["dont_remind"])
                            user32.InvalidateRect(state["hwnd_chk"], None, False)
                            continue
                        if focused == state["hwnd_accept"]:
                            state["decision"] = "accepted"
                        else:
                            state["decision"] = "rejected"
                        user32.DestroyWindow(hwnd)
                        continue
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        if callable(on_hwnd):
            try:
                on_hwnd(0)
            except Exception:
                pass
        if registered:
            user32.UnregisterClassW(cls_name, hinst)
        for obj in (
            br_bg, br_footer, br_card, br_badge, br_banner_bg, br_primary, br_primary_pressed,
            br_reject, br_reject_pressed, br_chk_bg, pen_border, pen_banner_border, pen_badge,
            pen_primary, pen_reject_border, pen_focus, pen_check, font_title, font_note,
            font_body, font_btn, font_icon,
        ):
            gdi32.DeleteObject(obj)

    return {
        "decision": str(state["decision"]),
        "dont_remind": bool(state["dont_remind"]),
    }
