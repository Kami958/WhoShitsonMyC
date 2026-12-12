"""设置项的取值归一：把 YAML / 前端传来的任意值收敛成可用值，并规定各项在 YAML 里怎么写。"""

from __future__ import annotations

import math as _math
import os
import re
from . import wingeom


def _clamp_workers(n: int) -> int:
    return max(_WORKERS_MIN, min(_WORKERS_MAX, int(n)))


def _clamp_mft_procs(n: int) -> int:
    """解析进程数：0 表示按核数自动，其余限定在 1 到上限之间。"""
    return max(_MFT_PROCS_MIN, min(_MFT_PROCS_MAX, int(n)))


_CLI_CONFIRM_TIMEOUT_DEFAULT = 180
_CLI_CONFIRM_TIMEOUT_MIN = 15
_CLI_CONFIRM_TIMEOUT_MAX = 600


def _clamp_cli_confirm_timeout(val) -> int:
    """外部 CLI 确认弹窗超时秒数（15–600 秒，默认 180 秒）。"""
    n = _as_int(val)
    if n is None:
        return _CLI_CONFIRM_TIMEOUT_DEFAULT
    return max(_CLI_CONFIRM_TIMEOUT_MIN, min(_CLI_CONFIRM_TIMEOUT_MAX, n))



def _parse_bool(raw: str) -> bool | None:
    s = raw.strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return None


def _yaml_quote(val: str) -> str:
    """简单双引号转义，供路径/字符串写入 YAML（清除非常规行分隔符防截行）。"""
    s = (
        str(val)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace("\u2028", " ")
        .replace("\u2029", " ")
        .replace("\x85", " ")
    )
    return f'"{s}"'


def _yaml_unquote(val: str) -> str:
    """去掉一层引号并逐字符还原转义。

    必须逐字符读取：先替换换行再替换反斜杠会把 ``\\n`` 中的第二个反斜杠提前
    消费掉，让字面反斜杠加 n 的路径变成真实换行。逐字符处理一次只认一对转义，
    双反斜杠、转义引号与真实换行都能正确区分，未知转义原样保留。
    """
    s = (val or "").strip()
    quoted = False
    if len(s) >= 2 and (
        (s[0] == s[-1] == '"') or (s[0] == s[-1] == "'")
    ):
        s = s[1:-1]
        quoted = True
    if not quoted:
        # 未加引号的 YAML 标量里反斜杠就是字面字符，不应按转义处理。
        return s
    out: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= len(s):
            out.append("\\")
            break
        nxt = s[i + 1]
        if nxt == "\\":
            out.append("\\")
        elif nxt == '"':
            out.append('"')
        elif nxt == "n":
            out.append("\n")
        elif nxt == "r":
            out.append("\r")
        else:
            # 未知转义保持原样，不能让反斜杠消失。
            out.append("\\")
            out.append(nxt)
        i += 2
    return "".join(out)


def _normalize_delete_blacklist(raw) -> list[dict[str, str]]:
    """删除黑名单：委托 core.fs_delete，避免 store 膨胀正则细节。"""
    from core.fs_delete import normalize_delete_blacklist

    return normalize_delete_blacklist(raw)


def _default_delete_blacklist() -> list[dict[str, str]]:
    """预置默认删除保护白名单：委托 core.fs_delete 动态按系统环境变量生成。"""
    from core.fs_delete import default_delete_blacklist

    return default_delete_blacklist()


def _delete_blacklist_to_yaml(entries: list) -> str:
    """序列化为 JSON 字符串，供 mini-YAML 标量写入。"""
    import json

    data = _normalize_delete_blacklist(entries)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _normalize_pinned_snapshots(raw) -> list[str]:
    """置顶快照列表：保留置顶顺序，去空白去重（Windows 路径不区分大小写）。"""
    import json

    if isinstance(raw, str):
        # 从 YAML 读回来的 JSON 字符串
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = []
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        p = str(item or "").strip()
        if not p:
            continue
        key = os.path.normcase(os.path.abspath(p))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _pinned_snapshots_to_yaml(paths: list) -> str:
    """同上：置顶列表序列化为 JSON 字符串。"""
    import json

    data = _normalize_pinned_snapshots(paths)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _normalize_snapshot_order(raw) -> list[str]:
    """手动快照顺序列表：复用置顶快照的路径去空白与大小写不敏感去重规则。"""
    return _normalize_pinned_snapshots(raw)


def _snapshot_order_to_yaml(paths: list) -> str:
    """手动快照顺序列表序列化为 JSON 字符串。"""
    import json

    data = _normalize_snapshot_order(paths)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


_VALID_SNAPSHOT_SORTS = frozenset(
    {"time-desc", "time-asc", "name-asc", "name-desc", "manual"}
)


def _normalize_snapshot_sort(raw) -> str:
    """快照排序模式：time-desc|time-asc|name-asc|name-desc|manual；非法值回落 time-desc。"""
    v = str(raw or "").strip().lower()
    if v in _VALID_SNAPSHOT_SORTS:
        return v
    return "time-desc"


def _normalize_theme(raw: str) -> str:
    """主题偏好：light|dark|auto；非法值回落 light。"""
    v = str(raw or "").strip().lower()
    if v in ("dark", "auto"):
        return v
    return "light"


def _normalize_size_source(raw: str) -> str:
    """文件大小来源：actual（实际占用）|logical（逻辑占用）；非法值回落 actual。"""
    v = str(raw or "").strip().lower()
    if v == "logical":
        return "logical"
    return "actual"


def resolve_theme(preference: str) -> str:
    """把主题偏好解析成实际主题：auto 读系统深浅色，失败默认 light。"""
    pref = _normalize_theme(preference)
    if pref != "auto":
        return pref
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return "light" if int(val) else "dark"
    except Exception:
        return "light"


def _normalize_ui_hover_group_min(raw) -> int:
    """悬停分组框最少行数阈值：0-50 收拢，非法回落默认值 10。"""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 10
    return max(0, min(50, n))


def _normalize_ui_toast_seconds(raw, default: int, lo: int, hi: int) -> int:
    """提示停留秒数：夹到 lo-hi，非法回落默认值。"""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _normalize_ui_tool_panel_width(raw) -> int:
    """侧边栏宽度（像素）：夹到 240-640，非法回落 340。

    区间与默认值的权威定义在 ``core.wingeom``，前端 pending.js 另有同名常量。
    """
    return wingeom.clamp_panel_width(raw)


def _normalize_log_level(raw) -> str:
    """日志等级：DEBUG|INFO|WARN|ERROR；WARNING 视作 WARN；非法回落 INFO。"""
    s = str(raw or "").strip().upper()
    if s == "WARNING":
        s = "WARN"
    if s in ("DEBUG", "INFO", "WARN", "ERROR"):
        return s
    return "INFO"


def _normalize_lang(raw: str) -> str:
    return "zh" if str(raw).strip().lower() == "zh" else "en"


def _normalize_snapshot_dir(raw: str | None) -> str:
    """空串表示用内置目录；否则返回绝对路径（不强制目录已存在）。"""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    return os.path.abspath(os.path.expanduser(s))


def _as_bool(val, default: bool | None = None) -> bool | None:
    """把配置值收成 bool；无法识别时返回 default。

    注意：不能用内置 ``bool("false")``（非空字符串恒为 True）。
    """
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return bool(val)
    parsed = _parse_bool(str(val))
    return default if parsed is None else parsed


def _as_int(val, default: int | None = None) -> int | None:
    """把配置值收成 int（兼容有限整值浮点如 180.0）；失败返回 default。"""
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not _math.isfinite(val) or not val.is_integer():
            return default
        return int(val)
    if val is None:
        return default
    s = str(val).strip()
    if not s:
        return default
    try:
        return int(s)
    except ValueError:
        try:
            f = float(s)
            if _math.isfinite(f) and f.is_integer():
                return int(f)
        except ValueError:
            pass
        return default


def _as_str(val, default: str = "") -> str:
    if val is None:
        return default
    return str(val)


def _put_raw_pair(out: dict, key: str, val: str) -> None:
    """解析层：任意 key 都收下，值统一去引号后的字符串。"""
    k = (key or "").strip()
    if not k:
        return
    out[k] = _yaml_unquote((val or "").strip())


def _normalize_window_size(width, height) -> tuple[int, int]:
    """窗口宽高收到合理范围（与 create_window min_size 对齐）。"""
    try:
        w = int(width)
    except (TypeError, ValueError):
        w = 1100
    try:
        h = int(height)
    except (TypeError, ValueError):
        h = 720
    w = max(820, min(w, 10000))
    h = max(560, min(h, 10000))
    return w, h


_WORKERS_MIN, _WORKERS_MAX = 1, 128


# 解析进程数上限，与 core/mft/procs.py 的 _MAX_PROCS 保持一致，取本机逻辑核数；
# 0 是单独的含义（按核数自动），不是合法进程数。
_MFT_PROCS_MIN, _MFT_PROCS_MAX = 0, max(2, os.cpu_count() or 8)


_MFT_READ_MIN, _MFT_READ_MAX = 1, 8


def _clamp_mft_read(n) -> int:
    """单盘 MFT 读取线程数，至少 1。"""
    try:
        v = int(n)
    except (TypeError, ValueError):
        return 1
    return max(_MFT_READ_MIN, min(_MFT_READ_MAX, v))


def _drive_perf_to_yaml(perf: dict) -> str:
    """把按盘参数编成一行字符串：``C|1|4|11;D|1|8|12``。

    三个数字依次是 MFT 读取线程、目录遍历线程、处理进程数，
    取 0 表示跟随默认（目录遍历跟全局扫描线程、进程数跟核数自动）。
    """
    parts = []
    for drive in sorted(perf or {}):
        item = perf.get(drive) or {}
        key = str(drive).strip().upper()[:1]
        if not key.isalpha():
            continue
        parts.append(
            "%s|%d|%d|%d"
            % (
                key,
                # 0 要原样写出去，夹成 1 会让「跟随默认」变成「自己设的」
                0
                if not item.get("mft_read")
                else _clamp_mft_read(item.get("mft_read")),
                max(0, _clamp_workers(item.get("dir_threads", 0)))
                if item.get("dir_threads")
                else 0,
                _clamp_mft_procs(item.get("mft_procs", 0)),
            )
        )
    return ";".join(parts)


def _drive_perf_from_yaml(text) -> dict:
    """解析 ``C|1|4|11;D|1|8|12``，坏条目跳过。"""
    out: dict = {}
    for chunk in str(text or "").split(";"):
        bits = chunk.split("|")
        if len(bits) != 4:
            continue
        key = bits[0].strip().upper()[:1]
        if not key.isalpha():
            continue
        try:
            mft_read = int(bits[1])
            dir_threads = int(bits[2])
            mft_procs = int(bits[3])
        except ValueError:
            continue
        out[key] = {
            # 0 表示这一项跟随默认。MFT 读取线程的默认值是 1，存 0 与存 1 用起来一样，
            # 但必须原样保留 0，否则界面分不清「自己设的」与「跟随默认」
            "mft_read": 0 if mft_read == 0 else _clamp_mft_read(mft_read),
            "dir_threads": _clamp_workers(dir_threads) if dir_threads else 0,
            "mft_procs": _clamp_mft_procs(mft_procs),
        }
    return out


def _perf_tests_to_yaml(data: dict) -> str:
    """把各盘测试数据压成一个 JSON 串，如 {"C": {...}}，空表给空串。"""
    import json
    try:
        return json.dumps(data or {}, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return ""


def _perf_tests_from_yaml(text) -> dict:
    """解析各盘测试数据；能接受 JSON 串，也能接受已经拆好的字典。

    从界面提交过来的是字典，从配置文件读回来的是 JSON 串，两路都走这里。
    坏串或非字典一律当空。
    """
    import json
    if not text:
        return {}
    if isinstance(text, dict):
        obj = text
    else:
        try:
            obj = json.loads(str(text))
        except (TypeError, ValueError):
            return {}
    if not isinstance(obj, dict):
        return {}
    out: dict = {}
    for key, val in obj.items():
        letter = str(key or "").strip().upper()[:1]
        if not letter.isalpha() or not isinstance(val, dict):
            continue
        out[letter] = val
    return out


_UI_VERSIONS = ("v2", "v1")
_UI_TREE_STYLES = ("segmented", "card", "breadcrumb", "spotlight", "columns", "legacy")
_UI_TREE_ANIMS = ("accordion", "stagger", "none")
_UI_COLOR_KEYS = ("accent", "grow", "shrink", "surface", "app_bg")
_UI_RADIUS_VALUES = ("compact", "default", "round")
_UI_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_UI_PRESET_MAX = 20


def _normalize_ui_version(val) -> str:
    """界面版本：v2（新版）| v1（经典旧版），默认 v2。"""
    s = str(val or "").strip().lower()
    return s if s in _UI_VERSIONS else "v2"


def _is_valid_ui_tree_style(val) -> bool:
    """值是否为 6 个正式语义对比树风格之一（大小写不敏感）。"""
    return isinstance(val, str) and val.strip().lower() in _UI_TREE_STYLES


def _normalize_ui_tree_style(val) -> str:
    """对比树展示风格：segmented/card/breadcrumb/spotlight/columns/legacy，默认 segmented（分段汇总）。"""
    s = str(val or "").strip().lower()
    return s if s in _UI_TREE_STYLES else "segmented"


def _has_invalid_preset_tree_style(val) -> bool:
    """检测预设列表中是否存在非合法语义名的 ui_tree_style 字段。"""
    import json

    if not val:
        return False
    if isinstance(val, list):
        raw_list = val
    else:
        try:
            raw_list = json.loads(str(val))
        except (TypeError, ValueError):
            return False
    if not isinstance(raw_list, list):
        return False
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        cfg = item.get("config")
        if isinstance(cfg, dict) and "ui_tree_style" in cfg:
            if not _is_valid_ui_tree_style(cfg.get("ui_tree_style")):
                return True
    return False


def _normalize_ui_tree_anim(val) -> str:
    """对比树展开动效：accordion/stagger/none，默认 accordion。"""
    s = str(val or "").strip().lower()
    return s if s in _UI_TREE_ANIMS else "accordion"


def _normalize_ui_anim_speed(val) -> float:
    """动效时长倍率：0.25 ~ 2.5，默认 1.0（拦截 NaN 与 Infinity）。"""
    try:
        n = float(val)
    except (TypeError, ValueError):
        return 1.0
    if not _math.isfinite(n):
        return 1.0
    return round(max(0.25, min(2.5, n)), 2)


def _normalize_ui_colors(val) -> dict[str, str]:
    """自定义界面色值与圆角覆写（合法 HEX 色或圆角枚举；空 dict 表示全默认）。"""
    import json

    if not val:
        return {}
    if isinstance(val, dict):
        obj = val
    else:
        try:
            obj = json.loads(str(val))
        except (TypeError, ValueError):
            return {}
    if not isinstance(obj, dict):
        return {}
    out: dict[str, str] = {}
    for k in _UI_COLOR_KEYS:
        raw = str(obj.get(k) or "").strip()
        if raw and _UI_HEX_RE.match(raw):
            out[k] = raw.lower()
    rad = str(obj.get("radius") or "").strip().lower()
    if rad in _UI_RADIUS_VALUES and rad != "default":
        out["radius"] = rad
    return out


def _ui_colors_to_yaml(data: dict | None) -> str:
    """把自定义色值序列化为单行 JSON，空时返回空串。"""
    import json

    norm = _normalize_ui_colors(data)
    if not norm:
        return ""
    return json.dumps(norm, ensure_ascii=False, separators=(",", ":"))


def _normalize_ui_preset_config(cfg) -> dict:
    """规范单条 UI 预设内的配置字典。"""
    if not isinstance(cfg, dict):
        return {}
    out: dict = {}
    if "theme" in cfg:
        out["theme"] = _normalize_theme(cfg.get("theme"))
    if "ui_version" in cfg:
        out["ui_version"] = _normalize_ui_version(cfg.get("ui_version"))
    if "ui_custom_titlebar" in cfg:
        b = _as_bool(cfg.get("ui_custom_titlebar"))
        if b is not None:
            out["ui_custom_titlebar"] = b
    if "ui_tree_style" in cfg:
        out["ui_tree_style"] = _normalize_ui_tree_style(cfg.get("ui_tree_style"))
    if "ui_tree_anim" in cfg:
        out["ui_tree_anim"] = _normalize_ui_tree_anim(cfg.get("ui_tree_anim"))
    if "ui_reduce_motion" in cfg:
        b = _as_bool(cfg.get("ui_reduce_motion"))
        if b is not None:
            out["ui_reduce_motion"] = b
    if "ui_anim_speed" in cfg:
        out["ui_anim_speed"] = _normalize_ui_anim_speed(cfg.get("ui_anim_speed"))
    for bk in (
        "ui_parent_row_bg",
        "ui_parent_row_dim",
        "ui_parent_sep",
        "ui_tree_guide",
        "ui_hover_group_outline",
    ):
        if bk in cfg:
            b = _as_bool(cfg.get(bk))
            if b is not None:
                out[bk] = b
    if "ui_hover_group_min" in cfg:
        out["ui_hover_group_min"] = _normalize_ui_hover_group_min(cfg.get("ui_hover_group_min"))
    if "ui_colors" in cfg:
        out["ui_colors"] = _normalize_ui_colors(cfg.get("ui_colors"))
    return out


def _normalize_ui_presets(val) -> list[dict]:
    """解析并校验自定义 UI 预设列表（最多保留 20 条）。"""
    import json

    if not val:
        return []
    if isinstance(val, list):
        raw_list = val
    else:
        try:
            raw_list = json.loads(str(val))
        except (TypeError, ValueError):
            return []
    if not isinstance(raw_list, list):
        return []
    out: list[dict] = []
    seen_ids: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()[:48]
        name = (
            str(item.get("name") or "")
            .replace("\r", " ")
            .replace("\n", " ")
            .replace("\u2028", " ")
            .replace("\u2029", " ")
            .replace("\x85", " ")
            .strip()[:40]
        )
        if not pid or not name or pid in seen_ids:
            continue
        seen_ids.add(pid)
        try:
            updated_at = int(item.get("updated_at") or 0)
        except (TypeError, ValueError):
            updated_at = 0
        out.append(
            {
                "id": pid,
                "name": name,
                "updated_at": max(0, updated_at),
                "config": _normalize_ui_preset_config(item.get("config")),
            }
        )
        if len(out) >= _UI_PRESET_MAX:
            break
    return out


def _ui_presets_to_yaml(data: list | None) -> str:
    """把 UI 预设列表序列化为单行 JSON，空列表返回空串。"""
    import json

    norm = _normalize_ui_presets(data)
    if not norm:
        return ""
    return json.dumps(norm, ensure_ascii=False, separators=(",", ":"))
