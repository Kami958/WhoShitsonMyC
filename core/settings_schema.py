"""全部可配置设置项的权威元数据注册表（供后端直通接口与 CLI 动态帮助展示）。"""

from __future__ import annotations

from typing import Any

from . import store_paths, store_values, wingeom

_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("scan", "扫描与并发", "Scan & Concurrency"),
    ("compare", "对比与检索", "Compare & Search"),
    ("safety", "安全保护", "Safety & Protection"),
    ("storage", "存储与快照", "Storage & Snapshots"),
    ("general", "常规行为", "General Behavior"),
    ("diagnostics", "日志与诊断", "Logs & Diagnostics"),
    ("ui", "桌面界面细节", "Desktop UI Appearance"),
)


_DEFAULT_WORKERS_CACHE: int | None = None


def _norm_lang(lang: str | None) -> str:
    return "en" if str(lang or "").strip().lower() == "en" else "zh"


def _cached_default_scan_workers() -> int:
    """计算并缓存默认目录遍历线程数，同时按允许区间收口。"""
    global _DEFAULT_WORKERS_CACHE
    if _DEFAULT_WORKERS_CACHE is None:
        _DEFAULT_WORKERS_CACHE = store_values._clamp_workers(
            store_paths.default_scan_workers()
        )
    return _DEFAULT_WORKERS_CACHE


def _build_specs() -> list[dict[str, Any]]:
    """构造与 core.store.apply_settings 严格对齐的设置元数据。"""
    default_workers = _cached_default_scan_workers()
    return [
        # ---- scan ---------------------------------------------------------
        {
            "key": "scan_workers",
            "category": "scan",
            "type": "int",
            "default": default_workers,
            "min": store_values._WORKERS_MIN,
            "max": store_values._WORKERS_MAX,
            "zh": "普通目录遍历的默认并发线程数。",
            "en": "Default worker thread count for directory traversal scans.",
        },
        {
            "key": "mft_procs",
            "category": "scan",
            "type": "int",
            "default": 0,
            "min": store_values._MFT_PROCS_MIN,
            "max": store_values._MFT_PROCS_MAX,
            "zh": "MFT 解析并发进程数，设为 0 时按处理器核心数自动分配。",
            "en": "MFT parser worker processes; 0 selects automatically based on CPU cores.",
        },
        {
            "key": "use_mft",
            "category": "scan",
            "type": "bool",
            "default": True,
            "zh": "扫描 NTFS 盘符根目录时是否优先尝试 MFT 极速扫描。",
            "en": "Prefer NTFS MFT fast scan when scanning a drive root.",
        },
        {
            "key": "compress_snapshots",
            "category": "scan",
            "type": "bool",
            "default": True,
            "zh": "扫描完成后是否将快照文件压缩保存为 .dbz 格式。",
            "en": "Compress generated snapshots into .dbz format after scanning.",
        },
        {
            "key": "drives",
            "category": "scan",
            "type": "string",
            "default": "",
            "zh": "按盘符独立的并发参数配置，格式为盘符与 MFT 读取线程、目录遍历线程、MFT 解析进程依次组合并用分号分隔多盘，例如 C|1|4|8;D|1|8|8，数字为 0 表示跟随默认，提交时按盘合并更新。",
            "en": "Per-drive concurrency overrides such as C|1|4|8;D|1|8|8 for MFT read, walk threads, and MFT procs; 0 follows default and updates merge per drive.",
        },
        # ---- compare ------------------------------------------------------
        {
            "key": "size_source",
            "category": "compare",
            "type": "enum",
            "default": "actual",
            "choices": ["actual", "logical"],
            "zh": "空间体积统计口径，actual 统计磁盘实际簇占用，logical 统计文件逻辑字节数。",
            "en": "File size accounting basis: actual allocated size on disk or logical byte length.",
        },
        {
            "key": "search_memory_index",
            "category": "compare",
            "type": "bool",
            "default": True,
            "zh": "快照对比搜索时是否预热内存索引以加快检索速度。",
            "en": "Preheat an in-memory search index during snapshot comparison.",
        },
        # ---- safety -------------------------------------------------------
        {
            "key": "delete_blacklist",
            "category": "safety",
            "type": "json_array",
            "default": store_values._default_delete_blacklist(),
            "zh": "删除保护白名单数组（默认预置 Windows 系统核心、升级残留与关键根路径保护规则，可自由增删），每项包含 path 与 mode 字段，mode 支持 exact、prefix 或 regex，上限 200 条。",
            "en": "Protected path list blocking deletion (prepopulated with Windows core, upgrade, and root folder rules; freely editable); JSON array of {path, mode} with exact, prefix, or regex up to 200 entries.",
        },
        {
            "key": "cli_auto_approve_danger",
            "category": "safety",
            "type": "bool",
            "default": False,
            "zh": "是否允许命令行工具跳过桌面安全确认窗直接执行高危写操作（仅允许在桌面设置页手动开启，禁止外部命令行设为 true）。",
            "en": "Allow CLI high-risk write commands to run without a desktop confirmation dialog (can only be enabled manually in desktop settings; blocked from CLI).",
        },
        {
            "key": "ai_gui_allow_danger",
            "category": "safety",
            "type": "bool",
            "default": False,
            "zh": "是否允许 AI 操控界面时直接点击删除、迁移、卸载、自启或重置等高风险操作按钮（仅允许在桌面设置页手动开启，禁止外部命令行设为 true）。",
            "en": "Allow AI GUI control to click high-risk action buttons such as delete, migrate, uninstall, auto-start, or reset (can only be enabled manually in desktop settings; blocked from CLI).",
        },
        {
            "key": "safety_risk_prompt",
            "category": "safety",
            "type": "bool",
            "default": True,
            "zh": "启动主界面或外部命令行首次调用前是否弹出数据安全风险确认窗（仅允许在桌面弹窗或设置页关闭，禁止外部命令行设为 false）。",
            "en": "Show data safety risk acknowledgement dialog on launch or first external CLI call (can only be disabled from desktop dialog or GUI settings; blocked from CLI).",
        },
        {
            "key": "cli_confirm_timeout",
            "category": "safety",
            "type": "int",
            "default": store_values._CLI_CONFIRM_TIMEOUT_DEFAULT,
            "min": store_values._CLI_CONFIRM_TIMEOUT_MIN,
            "max": store_values._CLI_CONFIRM_TIMEOUT_MAX,
            "zh": "外部命令行触发桌面安全风险提醒或高危操作确认弹窗时的最长等待超时秒数（15–600 秒，默认 180 秒）。",
            "en": "Timeout in seconds for desktop safety risk or high-risk confirmation dialogs triggered by external CLI (15-600s, default 180s).",
        },
        # ---- storage ------------------------------------------------------
        {
            "key": "snapshot_dir",
            "category": "storage",
            "type": "path",
            "default": "",
            "zh": "自定义快照存放目录，传入空字符串恢复内置默认目录。通过 config set 修改且路径变化时，后台会自动把旧目录中的已有快照异步迁往新目录；若仅改后续新快照存放位置而不迁移旧快照，可使用 config set-snapshot-dir。",
            "en": "Custom snapshot directory; empty string restores the built-in folder. Changing it via config set migrates existing snapshots asynchronously; use config set-snapshot-dir to change the target path without moving existing files.",
        },
        {
            "key": "temp_cleanup",
            "category": "storage",
            "type": "bool",
            "default": True,
            "zh": "软件启动与退出时是否自动清理快照解压产生的临时副本。",
            "en": "Automatically remove temporary decompressed snapshot caches on startup and exit.",
        },
        {
            "key": "pinned_snapshots",
            "category": "storage",
            "type": "json_array",
            "default": [],
            "zh": "置顶显示的快照文件路径列表，日常增删建议使用 snap pin 命令。",
            "en": "Ordered list of pinned snapshot file paths; prefer the snap pin command for updates.",
        },
        {
            "key": "snapshot_order",
            "category": "storage",
            "type": "json_array",
            "default": [],
            "zh": "手动排序模式下快照文件的自定义排列路径列表。",
            "en": "Ordered list of snapshot file paths in manual sort mode.",
        },
        {
            "key": "snapshot_sort",
            "category": "storage",
            "type": "enum",
            "default": "time-desc",
            "choices": ["time-desc", "time-asc", "name-asc", "name-desc", "manual"],
            "zh": "左侧快照列表的排序方式（time-desc、time-asc、name-asc、name-desc 或 manual 手动排序）。",
            "en": "Sort mode for the snapshot list (time-desc, time-asc, name-asc, name-desc, or manual).",
        },
        # ---- general ------------------------------------------------------
        {
            "key": "lang",
            "category": "general",
            "type": "enum",
            "default": "en",
            "choices": ["zh", "en"],
            "zh": "软件界面与默认提示文案语言，首次启动或恢复默认时按系统语言自动选择 zh 或 en。",
            "en": "Application UI and default message language; auto-detected as zh or en on first launch or reset.",
        },
        {
            "key": "theme",
            "category": "general",
            "type": "enum",
            "default": "light",
            "choices": ["light", "dark", "auto"],
            "zh": "桌面窗口主题偏好，auto 表示跟随系统深浅色。",
            "en": "Desktop window theme preference; auto follows the OS theme.",
        },
        {
            "key": "close_action",
            "category": "general",
            "type": "enum",
            "default": "ask",
            "choices": ["ask", "tray", "exit"],
            "zh": "关闭桌面主窗口时的动作，可选每次询问、最小化到托盘或直接退出后台。",
            "en": "Action when closing the desktop window: prompt every time, minimize to tray, or exit completely.",
        },
        {
            "key": "tray_keep_alive",
            "category": "general",
            "type": "bool",
            "default": False,
            "zh": "最小化到托盘时是否保留窗口进程并将界面内核置入系统休眠态，开启后从托盘再次打开可瞬间唤起，关闭则释放界面进程内存。",
            "en": "Keep the window process alive and suspend WebView2 when minimizing to tray for near-instant reopen; disable to release UI memory completely.",
        },
        {
            "key": "path_picker_mode",
            "category": "general",
            "type": "enum",
            "default": "builtin",
            "choices": ["builtin", "native"],
            "zh": "浏览文件夹或导入快照文件时使用的选择器：builtin 为软件内置窗口，native 为 Windows 系统默认对话框（AI 协同操作界面期间仍自动使用内置选择器以防阻塞）。",
            "en": "Picker used when browsing folders or importing snapshots: builtin (in-app dialog) or native (Windows OS dialog; AI GUI collaboration still uses builtin to avoid blocking).",
        },
        {
            "key": "auto_check_updates",
            "category": "general",
            "type": "bool",
            "default": True,
            "zh": "打开桌面主窗口时是否在后台自动检查新版本。",
            "en": "Check for application updates in the background when opening the desktop window.",
        },
        {
            "key": "perf_prompt",
            "category": "general",
            "type": "bool",
            "default": True,
            "zh": "尚未保存本机磁盘测速数据时，是否在桌面窗口提示执行性能测试。",
            "en": "Prompt to run a disk performance benchmark in the desktop window when no local data exists.",
        },
        # ---- diagnostics --------------------------------------------------
        {
            "key": "log_level",
            "category": "diagnostics",
            "type": "enum",
            "default": "INFO",
            "choices": ["DEBUG", "INFO", "WARN", "ERROR"],
            "zh": "应用运行日志的最低记录等级。",
            "en": "Minimum severity level recorded in runtime logs.",
        },
        {
            "key": "log_sanitize",
            "category": "diagnostics",
            "type": "bool",
            "default": True,
            "zh": "写入运行日志时是否对绝对路径进行脱敏处理。",
            "en": "Redact absolute file paths when writing runtime logs.",
        },
        {
            "key": "dev_tools",
            "category": "diagnostics",
            "type": "bool",
            "default": False,
            "zh": "是否允许在桌面窗口中启用内置浏览器开发者工具。",
            "en": "Enable WebView2 developer tools inside the desktop window.",
        },
        {
            "key": "perf_tests",
            "category": "diagnostics",
            "type": "json_object",
            "default": {},
            "zh": "各磁盘历史性能测速结果记录，通常由 perf run 命令自动写入。",
            "en": "Recorded per-drive performance probe results, normally updated by perf run.",
        },
        # ---- ui -----------------------------------------------------------
        {
            "key": "remember_window_size",
            "category": "ui",
            "type": "bool",
            "default": True,
            "zh": "是否记住桌面主窗口上次关闭时的尺寸。",
            "en": "Remember the last desktop window dimensions across launches.",
        },
        {
            "key": "window_width",
            "category": "ui",
            "type": "int",
            "default": 1100,
            "min": 820,
            "max": 10000,
            "zh": "记住的桌面主窗口宽度像素值，尚未记住尺寸时当前值为 0。",
            "en": "Saved desktop window width in pixels; current value is 0 before any size is saved.",
        },
        {
            "key": "window_height",
            "category": "ui",
            "type": "int",
            "default": 720,
            "min": 560,
            "max": 10000,
            "zh": "记住的桌面主窗口高度像素值，尚未记住尺寸时当前值为 0。",
            "en": "Saved desktop window height in pixels; current value is 0 before any size is saved.",
        },
        {
            "key": "ui_parent_row_bg",
            "category": "ui",
            "type": "bool",
            "default": False,
            "zh": "对比树中已展开父目录行是否显示浅底色。",
            "en": "Highlight expanded parent rows in the comparison tree.",
        },
        {
            "key": "ui_parent_row_dim",
            "category": "ui",
            "type": "bool",
            "default": False,
            "zh": "对比树中已展开父目录行文字是否降低对比度。",
            "en": "Dim text of expanded parent rows in the comparison tree.",
        },
        {
            "key": "ui_hover_group_outline",
            "category": "ui",
            "type": "bool",
            "default": False,
            "zh": "鼠标悬停在对比树节点时是否显示同级分组外框。",
            "en": "Draw a group outline around sibling items on hover in the comparison tree.",
        },
        {
            "key": "ui_hover_group_min",
            "category": "ui",
            "type": "int",
            "default": 10,
            "min": 0,
            "max": 50,
            "zh": "显示悬停同级分组外框所需的最少子项行数。",
            "en": "Minimum sibling row count before drawing the hover group outline.",
        },
        {
            "key": "ui_tree_guide",
            "category": "ui",
            "type": "bool",
            "default": True,
            "zh": "对比树是否显示层级缩进引导线。",
            "en": "Show vertical indentation guide lines in the comparison tree.",
        },
        {
            "key": "ui_parent_sep",
            "category": "ui",
            "type": "bool",
            "default": False,
            "zh": "对比树父子分组之间是否显示分隔线。",
            "en": "Show separator lines between parent groups in the comparison tree.",
        },
        {
            "key": "ui_multiselect_exit_after_add",
            "category": "ui",
            "type": "bool",
            "default": True,
            "zh": "多选条目加入待删除列表后是否自动退出多选模式。",
            "en": "Exit multi-select mode automatically after adding items to pending delete.",
        },
        {
            "key": "ui_multiselect_double_esc",
            "category": "ui",
            "type": "bool",
            "default": True,
            "zh": "多选模式下是否需要连续按两次 Esc 键才退出。",
            "en": "Require pressing Esc twice to exit multi-select mode.",
        },
        {
            "key": "ui_toast_info_base",
            "category": "ui",
            "type": "int",
            "default": 2,
            "min": 1,
            "max": 20,
            "zh": "普通界面提示条的最短停留秒数。",
            "en": "Minimum display duration in seconds for informational toasts.",
        },
        {
            "key": "ui_toast_info_max",
            "category": "ui",
            "type": "int",
            "default": 20,
            "min": 1,
            "max": 60,
            "zh": "普通界面提示条的最长停留秒数。",
            "en": "Maximum display duration in seconds for informational toasts.",
        },
        {
            "key": "ui_toast_warn_base",
            "category": "ui",
            "type": "int",
            "default": 5,
            "min": 1,
            "max": 30,
            "zh": "警告界面提示条的最短停留秒数。",
            "en": "Minimum display duration in seconds for warning toasts.",
        },
        {
            "key": "ui_toast_warn_max",
            "category": "ui",
            "type": "int",
            "default": 30,
            "min": 1,
            "max": 120,
            "zh": "警告界面提示条的最长停留秒数。",
            "en": "Maximum display duration in seconds for warning toasts.",
        },
        {
            "key": "ui_tool_panel_open",
            "category": "ui",
            "type": "bool",
            "default": False,
            "zh": "桌面窗口右侧工具栏默认是否保持展开。",
            "en": "Keep the desktop side tool panel expanded by default.",
        },
        {
            "key": "ui_tool_panel_width",
            "category": "ui",
            "type": "int",
            "default": wingeom.PANEL_W_DEFAULT,
            "min": wingeom.PANEL_W_MIN,
            "max": wingeom.PANEL_W_MAX,
            "zh": "桌面窗口右侧工具栏宽度像素值。",
            "en": "Width of the desktop side tool panel in pixels.",
        },
        {
            "key": "ui_version",
            "category": "ui",
            "type": "enum",
            "choices": ["v2", "v1"],
            "default": "v2",
            "zh": "桌面界面版本：v2 为新版现代界面，v1 为经典旧版界面。",
            "en": "Desktop UI version: v2 for modern redesign, v1 for classic UI.",
        },
        {
            "key": "ui_custom_titlebar",
            "category": "ui",
            "type": "bool",
            "default": True,
            "zh": "新版 UI 是否启用与主题融合的自绘标题栏（旧版自动回落原生标题栏）。",
            "en": "Enable custom-drawn titlebar in v2 UI (classic UI uses native titlebar).",
        },
        {
            "key": "ui_tree_style",
            "category": "ui",
            "type": "enum",
            "choices": ["segmented", "card", "breadcrumb", "spotlight", "columns", "legacy"],
            "default": "segmented",
            "zh": "对比树展示风格（segmented 分段汇总（默认）、card 容器卡片、breadcrumb 面包屑下钻、spotlight 吸顶聚光灯、columns 左右分栏、legacy 传统经典）。",
            "en": "Comparison tree display style (segmented default, card, breadcrumb drilldown, spotlight, columns split pane, or legacy).",
        },
        {
            "key": "ui_tree_anim",
            "category": "ui",
            "type": "enum",
            "choices": ["accordion", "stagger", "none"],
            "default": "accordion",
            "zh": "目录展开动效模式（accordion 手风琴、stagger 瀑布级联、none 零动效）。",
            "en": "Directory expand animation mode (accordion, stagger, or none).",
        },
        {
            "key": "ui_reduce_motion",
            "category": "ui",
            "type": "bool",
            "default": False,
            "zh": "一键关闭全站过渡与展开动画，降低 GPU/CPU 开销并减少视觉眩晕。",
            "en": "Disable all UI transitions and animations for lower resource usage and reduced motion.",
        },
        {
            "key": "ui_anim_speed",
            "category": "ui",
            "type": "float",
            "default": 1.0,
            "min": 0.25,
            "max": 2.5,
            "zh": "界面动效时长倍率（0.25 到 2.5，数值越小越紧凑利落）。",
            "en": "UI animation duration multiplier (0.25 to 2.5).",
        },
        {
            "key": "ui_colors",
            "category": "ui",
            "type": "json_object",
            "default": {},
            "zh": "自定义界面色值与圆角尺度覆写字典（空对象表示跟随当前主题默认配色）。",
            "en": "Custom UI color and border-radius overrides (empty object uses theme defaults).",
        },
        {
            "key": "ui_presets",
            "category": "ui",
            "type": "json_array",
            "default": [],
            "zh": "用户保存的自定义 UI 外观预设列表（最多 20 条）。",
            "en": "User-saved custom UI appearance presets (up to 20 entries).",
        },
    ]


def get_settings_schema(
    lang: str | None = None,
    *,
    current_values: dict[str, Any] | None = None,
    category: str = "",
    include_ui: bool = True,
) -> dict[str, Any]:
    """返回本地化的设置项元数据清单，支持按分组或是否含桌面 UI 项过滤。"""
    code = _norm_lang(lang)
    cat_filter = str(category or "").strip().lower()
    cat_labels = {cid: (en if code == "en" else zh) for cid, zh, en in _CATEGORIES}

    items: list[dict[str, Any]] = []
    used_cats: set[str] = set()
    cur = current_values if isinstance(current_values, dict) and not current_values.get("error") else None

    for spec in _build_specs():
        cid = spec["category"]
        if not include_ui and cid == "ui":
            continue
        if cat_filter and cid != cat_filter:
            continue
        entry: dict[str, Any] = {
            "key": spec["key"],
            "category": cid,
            "category_label": cat_labels.get(cid, cid),
            "type": spec["type"],
            "default": spec["default"],
            "description": spec[code],
        }
        if "choices" in spec:
            entry["choices"] = list(spec["choices"])
        if "min" in spec:
            entry["min"] = spec["min"]
        if "max" in spec:
            entry["max"] = spec["max"]
        if cur is not None and spec["key"] in cur:
            val = cur[spec["key"]]
            if spec["key"] == "drives" and isinstance(val, dict):
                val = store_values._drive_perf_to_yaml(val)
            entry["current"] = val
        items.append(entry)
        used_cats.add(cid)

    categories = [
        {"id": cid, "label": (en if code == "en" else zh)}
        for cid, zh, en in _CATEGORIES
        if cid in used_cats
    ]
    return {
        "lang": code,
        "categories": categories,
        "items": items,
        "total": len(items),
    }
