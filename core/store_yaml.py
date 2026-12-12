"""settings.yaml 文件读写与分节视图（common / ui 两节）。"""

from __future__ import annotations

import os
# 用下划线别名：这个模块的公开名会被 core.store 的兼容再导出检查逐项比对，
# 多一个本模块专用的模块名会让那条检查失败。
import tempfile as _tempfile
import threading
import version as _version
from . import wingeom
from .store_values import (
    _clamp_cli_confirm_timeout,
    _delete_blacklist_to_yaml,
    _normalize_lang,
    _normalize_log_level,
    _normalize_theme,
    _normalize_size_source,
    _normalize_snapshot_sort,
    _normalize_ui_anim_speed,
    _normalize_ui_hover_group_min,
    _normalize_ui_tree_anim,
    _normalize_ui_tree_style,
    _normalize_ui_version,
    _pinned_snapshots_to_yaml,
    _put_raw_pair,
    _snapshot_order_to_yaml,
    _ui_colors_to_yaml,
    _ui_presets_to_yaml,
    _yaml_quote,
)


# 自动写入的 settings.yaml 首行。文件以这一行开头时，缺少结尾换行视为截断。
_SETTINGS_SIGNATURE = "# WhoShitsOnMyC settings"

# 测试结果落盘与设置保存可能同时发生，两处都会重写整个配置文件，
# 用同一把锁把它们排成先后，避免写出半截内容。
_WRITE_LOCK = threading.Lock()


def _parse_settings_text(text: str) -> dict:
    """把 settings.yaml 文本解析成字典；结构无法解析时抛 ValueError。"""
    out: dict = {}
    section: str | None = None
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        # 仅接受空格缩进（YAML 惯例）
        indent = len(raw) - len(raw.lstrip(" "))
        s = raw.strip()
        if ":" not in s:
            raise ValueError("missing colon")
        key, _, rest = s.partition(":")
        key = key.strip()
        if not key:
            raise ValueError("empty key")
        val = rest.strip()
        if indent == 0 and not val:
            section = key.lower()
            out.setdefault(section, {})
            if not isinstance(out[section], dict):
                out[section] = {}
            continue
        if indent == 0 and val:
            # 旧扁平：顶层 key: value
            section = None
            _put_raw_pair(out, key, val)
            continue
        if indent > 0:
            if section is None:
                _put_raw_pair(out, key, val)
            else:
                body = out.setdefault(section, {})
                if not isinstance(body, dict):
                    body = {}
                    out[section] = body
                _put_raw_pair(body, key, val)
    return out


def _read_settings_yaml(path: str) -> tuple[dict, str]:
    """读取并解析 settings.yaml，返回 ``(数据, 失败原因)``。

    文件不存在按正常空配置处理，失败原因为空串。读取失败包括无法打开、
    不是 UTF-8、内容结构无法解析，以及自动写入的文件缺少结尾换行（截断）。
    失败时数据为空字典，绝不把编码异常抛给模块导入阶段。
    """
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return {}, ""
    except OSError:
        return {}, "unreadable"
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {}, "encoding"
    if "\x00" in text:
        return {}, "malformed"
    try:
        out = _parse_settings_text(text)
    except ValueError:
        return {}, "malformed"
    if text.startswith(_SETTINGS_SIGNATURE) and not text.endswith("\n"):
        return {}, "truncated"
    return out, ""


def _load_settings_yaml(path: str) -> dict:
    """读 settings.yaml 并尽量原样收下键值；读取失败返回空字典。

    支持::

        # 按节（顶层分节）
        common:
          scan_workers: 4
        future_tab:
          foo: bar

        # 旧：顶层扁平（无节名）
        scan_workers: 4

    规则：
    - 忽略注释与空行
    - 值一律先当字符串（去引号）；类型转换在 :func:`_apply_loaded` 里做
    - 每个顶层节整段进 ``out[节名]`` 子 dict
    - 旧扁平键留在顶层；:func:`_apply_loaded` 会把它们当作 common 读
    - 未知键 / 未知节都会保留，由上层决定是否忽略

    失败或文件不存在返回空 dict。
    """
    data, _reason = _read_settings_yaml(path)
    return data


def _write_settings_yaml(path: str, data: dict) -> None:
    """写 settings.yaml（只序列化程序管理的字段）。

    解析层会保留未知键，但写回由程序覆盖整文件——扩展新设置时在这里补一行即可。
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    snap = data.get("snapshot_dir") or ""
    wsmc_ver = _version.normalize_version(data.get("wsmc_version")) or _version.__version__
    lines = [
        "# WhoShitsOnMyC settings — auto-written when settings change",
        "# Sections map to settings tabs (common = 通用, ui = 界面).",
        "# Missing keys use built-in defaults on load.",
        f"wsmc_version: {_yaml_quote(wsmc_ver)}",
        "common:",
        f"  scan_workers: {int(data['scan_workers'])}",
        f"  mft_procs: {int(data.get('mft_procs') or 0)}",
        f"  drives: {_yaml_quote(str(data.get('drives') or ''))}",
        f"  perf_tests: {_yaml_quote(str(data.get('perf_tests') or ''))}",
        f"  compress_snapshots: {'true' if data.get('compress_snapshots') else 'false'}",
        f"  use_mft: {'true' if data.get('use_mft') else 'false'}",
        f"  search_memory_index: {'true' if data.get('search_memory_index', True) else 'false'}",
        f"  temp_cleanup: {'true' if data.get('temp_cleanup', True) else 'false'}",
        f"  auto_check_updates: {'true' if data.get('auto_check_updates', True) else 'false'}",
        f"  perf_prompt: {'true' if data.get('perf_prompt', True) else 'false'}",
        f"  remember_window_size: {'true' if data.get('remember_window_size', True) else 'false'}",
        f"  close_action: {str(data.get('close_action') or 'ask')}",
        f"  tray_keep_alive: {'true' if data.get('tray_keep_alive', False) else 'false'}",
        f"  path_picker_mode: {str(data.get('path_picker_mode') or 'builtin')}",
        f"  cli_auto_approve_danger: {'true' if data.get('cli_auto_approve_danger', False) else 'false'}",
        f"  ai_gui_allow_danger: {'true' if data.get('ai_gui_allow_danger', False) else 'false'}",
        f"  safety_risk_prompt: {'true' if data.get('safety_risk_prompt', True) else 'false'}",
        f"  cli_confirm_timeout: {_clamp_cli_confirm_timeout(data.get('cli_confirm_timeout', 180))}",
        f"  window_width: {int(data.get('window_width') or 0)}",
        f"  window_height: {int(data.get('window_height') or 0)}",
        f"  log_sanitize: {'true' if data.get('log_sanitize', True) else 'false'}",
        f"  log_level: {_normalize_log_level(data.get('log_level', 'INFO'))}",
        f"  dev_tools: {'true' if data.get('dev_tools', False) else 'false'}",
        f"  lang: {_normalize_lang(data.get('lang', 'en'))}",
        f"  theme: {_normalize_theme(data.get('theme', 'light'))}",
        f"  size_source: {_normalize_size_source(data.get('size_source', 'actual'))}",
        f"  snapshot_dir: {_yaml_quote(snap)}",
        f"  delete_blacklist: {_yaml_quote(_delete_blacklist_to_yaml(data.get('delete_blacklist') or []))}",
        f"  pinned_snapshots: {_yaml_quote(_pinned_snapshots_to_yaml(data.get('pinned_snapshots') or []))}",
        f"  snapshot_order: {_yaml_quote(_snapshot_order_to_yaml(data.get('snapshot_order') or []))}",
        f"  snapshot_sort: {_normalize_snapshot_sort(data.get('snapshot_sort', 'time-desc'))}",
        f"  last_app_version: {_yaml_quote(_version.normalize_version(data.get('last_app_version')) or '')}",
        "ui:",
        f"  ui_version: {_normalize_ui_version(data.get('ui_version', 'v2'))}",
        f"  ui_v2_welcome_seen: {'true' if data.get('ui_v2_welcome_seen', True) else 'false'}",
        f"  ui_feedback_v1_done: {'true' if data.get('ui_feedback_v1_done', False) else 'false'}",
        f"  ui_custom_titlebar: {'true' if data.get('ui_custom_titlebar', True) else 'false'}",
        f"  ui_tree_style: {_normalize_ui_tree_style(data.get('ui_tree_style', 'segmented'))}",
        f"  ui_tree_anim: {_normalize_ui_tree_anim(data.get('ui_tree_anim', 'accordion'))}",
        f"  ui_reduce_motion: {'true' if data.get('ui_reduce_motion', False) else 'false'}",
        f"  ui_anim_speed: {_normalize_ui_anim_speed(data.get('ui_anim_speed', 1.0))}",
        f"  ui_colors: {_yaml_quote(_ui_colors_to_yaml(data.get('ui_colors')))}",
        f"  ui_presets: {_yaml_quote(_ui_presets_to_yaml(data.get('ui_presets')))}",
        f"  ui_parent_row_bg: {'true' if data.get('ui_parent_row_bg', False) else 'false'}",
        f"  ui_parent_row_dim: {'true' if data.get('ui_parent_row_dim', False) else 'false'}",
        f"  ui_hover_group_outline: {'true' if data.get('ui_hover_group_outline', False) else 'false'}",
        f"  ui_hover_group_min: {_normalize_ui_hover_group_min(data.get('ui_hover_group_min', 10))}",
        f"  ui_tree_guide: {'true' if data.get('ui_tree_guide', True) else 'false'}",
        f"  ui_parent_sep: {'true' if data.get('ui_parent_sep', False) else 'false'}",
        f"  ui_multiselect_exit_after_add: {'true' if data.get('ui_multiselect_exit_after_add', True) else 'false'}",
        f"  ui_multiselect_double_esc: {'true' if data.get('ui_multiselect_double_esc', True) else 'false'}",
        f"  ui_tool_panel_open: {'true' if data.get('ui_tool_panel_open', False) else 'false'}",
        f"  ui_tool_panel_width: {int(data.get('ui_tool_panel_width') or wingeom.PANEL_W_DEFAULT)}",
        "",
    ]
    # 两个后台线程可能同时写配置（测试结果落盘与设置保存），
    # 共用同一个临时文件名会互相截断，所以加锁并给每次写用独立的临时文件。
    with _WRITE_LOCK:
        fd, tmp = _tempfile.mkstemp(
            prefix=os.path.basename(path) + ".",
            suffix=".tmp",
            dir=os.path.dirname(path) or ".",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(lines))
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def _patch_settings_yaml_perf_tests(
    path: str,
    perf_tests_text: str,
    *,
    wsmc_version: str | None = None,
) -> bool:
    """原地原子更新磁盘 ``settings.yaml`` 中的 ``perf_tests`` 与 ``wsmc_version``。

    仅改写 ``common`` 节下的 ``perf_tests`` 字段及顶层 ``wsmc_version``，保留磁盘上其他所有配置
    （防止后台测速进程用启动时的旧配置覆盖另一个进程刚刚保存的新设置）。
    若文件不存在、结构不可解析或不是分节格式，返回 ``False`` 由调用方回退全量写盘。
    """
    with _WRITE_LOCK:
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            return False
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return False
        if "\x00" in text:
            return False
        try:
            _parse_settings_text(text)
        except ValueError:
            return False
        if text.startswith(_SETTINGS_SIGNATURE) and not text.endswith("\n"):
            return False

        new_line = f"  perf_tests: {_yaml_quote(str(perf_tests_text or ''))}"
        ver_str = _version.normalize_version(wsmc_version) or _version.__version__
        ver_line = f"wsmc_version: {_yaml_quote(ver_str)}"
        norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = norm_text.split("\n")
        if norm_text.endswith("\n") and lines and lines[-1] == "":
            lines.pop()
        in_common = False
        common_idx = -1
        ver_idx = -1
        replaced = False
        for i, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent == 0:
                key, sep, rest = stripped.partition(":")
                if sep and not rest.strip():
                    in_common = key.strip().lower() == "common"
                    if in_common and common_idx < 0:
                        common_idx = i
                else:
                    in_common = False
                    if sep and key.strip() == "wsmc_version" and ver_idx < 0:
                        ver_idx = i
                continue
            if in_common:
                key, sep, _rest = stripped.partition(":")
                if sep and key.strip() == "perf_tests":
                    lines[i] = new_line
                    replaced = True

        if ver_idx >= 0:
            lines[ver_idx] = ver_line
        if not replaced:
            if common_idx < 0:
                return False
            lines.insert(common_idx + 1, new_line)
        if ver_idx < 0 and common_idx >= 0:
            lines.insert(common_idx, ver_line)

        out_text = "\n".join(lines) + "\n"
        # 写盘前再校验一次解析结果，若原文件含手工多行续行导致替换后格式非法，退回全量规范写盘。
        try:
            _parse_settings_text(out_text)
        except ValueError:
            return False
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp = _tempfile.mkstemp(
            prefix=os.path.basename(path) + ".",
            suffix=".tmp",
            dir=parent or ".",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(out_text)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True


def _common_view(data: dict) -> dict:
    """取出通用设置视图：优先 ``common`` 节，再并入旧顶层扁平键。"""
    common: dict = {}
    if isinstance(data.get("common"), dict):
        common.update(data["common"])
    for k, v in data.items():
        if k == "common" or isinstance(v, dict):
            continue
        # 旧扁平键：节里没有时才用顶层
        if k not in common:
            common[k] = v
    return common


def _ui_view(data: dict) -> dict:
    """取出界面设置视图：优先 ``ui`` 节，兼容旧 common/顶层位置的 ``ui_*`` 键。"""
    ui: dict = {}
    if isinstance(data.get("ui"), dict):
        ui.update(data["ui"])
    for k, v in _common_view(data).items():
        if k.startswith("ui_") and k not in ui:
            ui[k] = v
    return ui
