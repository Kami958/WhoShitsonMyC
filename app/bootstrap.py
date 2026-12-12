"""应用引导层 —— app.py 拆出的模块级启动/环境函数。

内容按职责分节：管理员检测与错误文案、窗口标题、窗口几何、WebView2
运行时检测、DevTools、日志同步、设置变更日志、单实例互斥量、临时文件
清扫。被 app/api 各 Mixin 与入口 app.py 共同引用。
"""

from __future__ import annotations

import os
import sys
import threading

from core import applog, i18n, store
from core.compress import sweep_stale_temp_dbs
from core.snapshots_store import sweep_stale_staging_files

# 下面这些名字的实现已拆到 paths / winmsgs / wingeometry / webview2 / logsync / singleinstance，这里再导入一遍，旧的引用路径继续可用。
from .paths import (
    _ICON_PATH,
    _RES_DIR,
    _WEB_DIR,
)

from .winmsgs import (
    _data_dir_choice_error_message,
    _data_dir_unavailable_message,
    _delete_error_message,
    _history_read_failed_message,
    _history_recovered_message,
    _history_write_failed_message,
    _import_link_failed_message,
    _link_registry_recovered_message,
    _link_registry_write_failed_message,
    _migrate_error_message,
    _settings_recovered_message,
    _settings_write_failed_message,
    _snapshot_dir_choice_error_message,
    _snapshot_dir_error_message,
    _snapshot_dir_not_saved_message,
    _snapshot_dir_reset_error_message,
)

from .wingeometry import (
    _centered_xy,
    _clamp_window_size,
    _default_window_size,
    _primary_work_area,
    _window_is_maximized,
)

from .webview2 import (
    _WEBVIEW2_BUNDLE_DIR,
    _WEBVIEW2_GUID,
    _WEBVIEW2_URL,
    _find_fixed_runtime,
    _pick_ui_port,
    _start_webview,
    _warn_missing_webview2,
    _warn_webview_start_failed,
    _watch_ui_server,
    _webview2_installed,
    _webview_storage_path,
    _wire_bundled_webview2,
    clear_webview_storage,
)

from .logsync import (
    _diff_common_settings,
    _settings_field_log_value,
    _sync_log_level_to_applog,
    _sync_log_sanitize_to_applog,
)

from .singleinstance import (
    _SINGLE_INSTANCE_MUTEX,
    _acquire_single_instance,
    _activate_existing_window,
    _release_single_instance,
    _single_instance_handle,
    _warn_already_running,
)

# 资源根目录：PyInstaller --onefile 会把打包数据解到 sys._MEIPASS；
# 未打包时就是项目根目录。web/ 与 logo.ico 都属于打包资源。

# 本次运行内是否已发现可升级的新版本；为真时窗口标题栏追加提示。
_update_available = False
# 双进程模式下后端的实际管理员状态（由启动探活或 settings.get 同步；为 None 时回落当前进程权限）。
_backend_is_admin: bool | None = None


def _is_admin() -> bool:
    """当前进程是否以管理员权限运行（委托 ``core.win_env.is_admin``）。"""
    from core.win_env import is_admin

    return is_admin(default_non_win=True)


def _window_title() -> str:
    """窗口标题：程序名后面用括号跟当前权限状态（状态文案随界面语言）。

    非管理员时在括号里同时给出提权建议，方便一眼看见；运行中发现新版本时
    也在括号里再添一句。双进程模式下以实际承担扫盘的后端权限为准。
    """
    is_admin = _backend_is_admin if _backend_is_admin is not None else _is_admin()
    if is_admin:
        mode = i18n.t("管理员模式", "Administrator mode")
    else:
        mode = i18n.t(
            "非管理员模式，建议以管理员身份启动",
            "Not administrator, run as administrator recommended",
        )
    if _update_available:
        mode += "，" + i18n.t("有新版本更新", "new version available")
    return f"WhoShitsOnMyC({mode})"


# WebView2 常青运行时（Evergreen Runtime）的固定注册表 GUID。
# 随包附带「固定版本(Fixed Version)」运行时时，约定解压到资源目录下这个文件夹。


def _detect_lang() -> str:
    """按操作系统语言判定界面语言（委托 ``core.i18n.detect_system_lang``）。"""
    return i18n.detect_system_lang()


def _wants_devtools(argv: list[str] | None = None) -> bool:
    """是否打开前端 DevTools（F12 / 右键检查）。

    任一条满足即开启：
    - 命令行 ``--devtools`` / ``--debug``
    - 环境变量 ``WSMC_DEVTOOLS=1``（或 true/yes/on）
    """
    args = list(argv if argv is not None else sys.argv[1:])
    if "--devtools" in args or "--debug" in args:
        return True
    flag = (
        os.environ.get("WSMC_DEVTOOLS") or os.environ.get("WSMC_DEBUG") or ""
    ).strip().lower()
    return flag in ("1", "true", "yes", "on")


def _prepare_devtools_without_http_spam() -> None:
    """开启 DevTools 时的兼容钩子（原生窗口外壳自带静默本地 HTTP，无需额外环境变量）。"""
    return


# ---- 单实例（Windows 命名互斥量） ---------------------------------------

# 互斥量句柄持有到进程退出，由 OS 回收，无需显式释放。


def _start_temp_sweep() -> None:
    """后台清扫上次异常退出遗留的临时解压快照与过期扫描暂存文件。"""

    def _run() -> None:
        try:
            removed = sweep_stale_temp_dbs()
            if removed:
                applog.info(f"startup temp sweep removed {removed} stale db(s)")
        except Exception as exc:  # noqa: BLE001 - 清扫失败不影响启动
            applog.warn(f"startup temp sweep failed: {exc}")
        try:
            staged = sweep_stale_staging_files()
            if staged:
                applog.info(f"startup staging sweep removed {staged} stale file(s)")
        except Exception as exc:  # noqa: BLE001 - 清扫失败不影响启动
            applog.warn(f"startup staging sweep failed: {exc}")

    threading.Thread(target=_run, daemon=True, name="temp-sweep").start()
