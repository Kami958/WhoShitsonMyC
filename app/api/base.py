"""Api 基类 —— 窗口引用、事件推送、线程/锁状态字段、可选模块调度。"""

from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from typing import TYPE_CHECKING, Any

from core import applog, i18n, store
from core.differ import Diff
from titlebar import TitleBarTheme

from app import bootstrap as _bootstrap
from app.bootstrap import _window_title

if TYPE_CHECKING:
    from app.native_webview import NativeWindow

_FLASHWINFO_CLS: Any = None


def _get_flashwinfo_cls() -> Any:
    """惰性创建并缓存 Win32 FLASHWINFO 结构体，避免重复定义触发 argtypes 冲突。"""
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


def _flash_taskbar_if_unfocused(hwnd: int, *, count: int = 3, user32: Any = None) -> dict:
    """当桌面主窗口处于无焦点状态时，通过 FLASHW_TRAY 温和闪烁底部任务栏图标提醒用户。"""
    if os.name != "nt" and user32 is None:
        return {"ok": True, "flashed": False, "reason": "non_windows"}
    try:
        hwnd_int = int(hwnd or 0)
    except (TypeError, ValueError):
        hwnd_int = 0
    if hwnd_int <= 0:
        return {"ok": True, "flashed": False, "reason": "no_hwnd"}

    try:
        u32 = user32 if user32 is not None else ctypes.WinDLL("user32", use_last_error=True)
    except Exception:  # noqa: BLE001
        return {"ok": True, "flashed": False, "reason": "api_failed"}

    try:
        if isinstance(u32, ctypes.CDLL):
            from ctypes import wintypes

            fg_fn = getattr(u32, "GetForegroundWindow", None)
            if callable(fg_fn):
                fg_fn.argtypes = []
                fg_fn.restype = wintypes.HWND
            ga_fn = getattr(u32, "GetAncestor", None)
            if callable(ga_fn):
                ga_fn.argtypes = [wintypes.HWND, wintypes.UINT]
                ga_fn.restype = wintypes.HWND

        fg_fn = getattr(u32, "GetForegroundWindow", None)
        fg = int((fg_fn() if callable(fg_fn) else 0) or 0)
        if fg == hwnd_int:
            return {"ok": True, "flashed": False, "reason": "focused"}
        ga_fn = getattr(u32, "GetAncestor", None)
        if fg and callable(ga_fn):
            try:
                if int(ga_fn(fg, 3) or 0) == hwnd_int:
                    return {"ok": True, "flashed": False, "reason": "focused"}
            except Exception:  # noqa: BLE001
                pass

        flash_fn = getattr(u32, "FlashWindowEx", None)
        if not callable(flash_fn):
            return {"ok": True, "flashed": False, "reason": "api_failed"}

        flash_cls = _get_flashwinfo_cls()
        if isinstance(u32, ctypes.CDLL) and hasattr(flash_fn, "argtypes"):
            from ctypes import wintypes

            flash_fn.argtypes = [ctypes.POINTER(flash_cls)]
            flash_fn.restype = wintypes.BOOL
        fi = flash_cls()
        fi.cbSize = ctypes.sizeof(flash_cls)
        fi.hwnd = hwnd_int
        fi.dwFlags = 0x00000002  # FLASHW_TRAY：仅温和闪烁底部任务栏图标
        fi.uCount = max(1, min(6, int(count)))
        fi.dwTimeout = 0
        flash_fn(ctypes.byref(fi))
        return {"ok": True, "flashed": True}
    except Exception:  # noqa: BLE001
        return {"ok": True, "flashed": False, "reason": "api_failed"}


def _present_window_if_unfocused(hwnd: int, *, flash_count: int = 3, user32: Any = None) -> dict:
    """当桌面主窗口未获焦点时，执行一次性置顶抬到前台再立即释放常驻置顶，最小化时先行还原。"""
    if os.name != "nt" and user32 is None:
        return {"ok": True, "presented": False, "flashed": False, "reason": "non_windows"}
    try:
        hwnd_int = int(hwnd or 0)
    except (TypeError, ValueError):
        hwnd_int = 0
    if hwnd_int <= 0:
        return {"ok": True, "presented": False, "flashed": False, "reason": "no_hwnd"}

    try:
        u32 = user32 if user32 is not None else ctypes.WinDLL("user32", use_last_error=True)
    except Exception:  # noqa: BLE001
        return {"ok": True, "presented": False, "flashed": False, "reason": "api_failed"}

    try:
        is_cdll = isinstance(u32, ctypes.CDLL)
        if is_cdll:
            from ctypes import wintypes

            for attr_name, argtypes, restype in (
                ("GetForegroundWindow", [], wintypes.HWND),
                ("GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
                ("IsIconic", [wintypes.HWND], wintypes.BOOL),
                ("IsWindowVisible", [wintypes.HWND], wintypes.BOOL),
                ("ShowWindow", [wintypes.HWND, ctypes.c_int], wintypes.BOOL),
                (
                    "SetWindowPos",
                    [
                        wintypes.HWND,
                        wintypes.HWND,
                        ctypes.c_int,
                        ctypes.c_int,
                        ctypes.c_int,
                        ctypes.c_int,
                        wintypes.UINT,
                    ],
                    wintypes.BOOL,
                ),
                ("BringWindowToTop", [wintypes.HWND], wintypes.BOOL),
                ("SetForegroundWindow", [wintypes.HWND], wintypes.BOOL),
            ):
                fn_cfg = getattr(u32, attr_name, None)
                if callable(fn_cfg):
                    fn_cfg.argtypes = argtypes
                    fn_cfg.restype = restype

        fg_fn = getattr(u32, "GetForegroundWindow", None)
        fg = int((fg_fn() if callable(fg_fn) else 0) or 0)
        if fg == hwnd_int:
            return {"ok": True, "presented": False, "flashed": False, "reason": "focused"}
        ga_fn = getattr(u32, "GetAncestor", None)
        if fg and callable(ga_fn):
            try:
                if int(ga_fn(fg, 3) or 0) == hwnd_int:
                    return {"ok": True, "presented": False, "flashed": False, "reason": "focused"}
            except Exception:  # noqa: BLE001
                pass

        if is_cdll:
            from ctypes import wintypes

            hwnd_arg: Any = wintypes.HWND(hwnd_int)
            topmost_arg: Any = wintypes.HWND(-1)
            notopmost_arg: Any = wintypes.HWND(-2)
        else:
            hwnd_arg = hwnd_int
            topmost_arg = -1
            notopmost_arg = -2

        is_iconic_fn = getattr(u32, "IsIconic", None)
        is_visible_fn = getattr(u32, "IsWindowVisible", None)
        show_win_fn = getattr(u32, "ShowWindow", None)
        if callable(show_win_fn):
            if callable(is_iconic_fn) and is_iconic_fn(hwnd_arg):
                show_win_fn(hwnd_arg, 9)  # SW_RESTORE
            elif callable(is_visible_fn) and not is_visible_fn(hwnd_arg):
                show_win_fn(hwnd_arg, 5)  # SW_SHOW

        set_pos_fn = getattr(u32, "SetWindowPos", None)
        if callable(set_pos_fn):
            swp_flags = 0x0001 | 0x0002 | 0x0010 | 0x0040  # SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_SHOWWINDOW
            set_pos_fn(hwnd_arg, topmost_arg, 0, 0, 0, 0, swp_flags)
            set_pos_fn(hwnd_arg, notopmost_arg, 0, 0, 0, 0, swp_flags)

        bring_top_fn = getattr(u32, "BringWindowToTop", None)
        if callable(bring_top_fn):
            bring_top_fn(hwnd_arg)
        set_fg_fn = getattr(u32, "SetForegroundWindow", None)
        if callable(set_fg_fn):
            set_fg_fn(hwnd_arg)

        flashed = False
        fg_after = int((fg_fn() if callable(fg_fn) else 0) or 0)
        if fg_after != hwnd_int and int(flash_count) > 0:
            flash_fn = getattr(u32, "FlashWindowEx", None)
            if callable(flash_fn):
                flash_cls = _get_flashwinfo_cls()
                if is_cdll and hasattr(flash_fn, "argtypes"):
                    from ctypes import wintypes

                    flash_fn.argtypes = [ctypes.POINTER(flash_cls)]
                    flash_fn.restype = wintypes.BOOL
                fi = flash_cls()
                fi.cbSize = ctypes.sizeof(flash_cls)
                fi.hwnd = hwnd_arg
                fi.dwFlags = 0x00000002  # FLASHW_TRAY
                fi.uCount = max(1, min(6, int(flash_count)))
                fi.dwTimeout = 0
                flash_fn(ctypes.byref(fi))
                flashed = True
        return {"ok": True, "presented": True, "flashed": flashed}
    except Exception:  # noqa: BLE001
        return {"ok": True, "presented": False, "flashed": False, "reason": "api_failed"}


class ApiBase:
    """暴露给前端 JS 的接口基类。所有方法的返回值都会被 pywebview 序列化为 JSON。

    约定：正常返回业务数据；可预期的错误以 ``{"error": "...消息..."}`` 返回，
    让前端弹友好提示而非崩溃。
    各功能域方法在同级 Mixin 中（snapshots/scan/compare/migrate/settings/
    window/linkfind/misc），最终在 ``app.api`` 组装成 :class:`Api`。
    """

    def __init__(self) -> None:
        self._window: Any = None
        self._scan_thread: threading.Thread | None = None
        self._cancel = threading.Event()
        # 解析进程数的本机测试：只跑读取与解析，不落盘
        self._mft_test_thread: threading.Thread | None = None
        self._mft_test_cancel = threading.Event()
        # 超时收尾要区分「用户点的取消」与「跑满时限自动停」，并把已量到的数据留下
        self._mft_test_timed_out = False
        self._mft_test_partial: dict = {}
        # 目录迁移类作业（迁移 / 再次迁移 / 还原）一次只跑一个，进度经事件推送。
        # 占位记的是「作业有没有在动文件」，不是「后台线程有没有退出」：
        # 线程把终态推给界面之前先放开，界面收到结果就能接着开下一项。
        self._link_job_lock = threading.Lock()
        self._link_job: str = ""
        # 当前占位的运行编号：释放只认编号，避免上一项的收尾清掉下一项的占位
        self._link_job_token = 0
        self._link_seq = 0
        self._migrate_cancel = threading.Event()
        self._remigrate_cancel = threading.Event()
        self._restore_cancel = threading.Event()
        # 设置应用 / 快照目录迁移（后台线程，避免阻塞 JS bridge 导致进度画不出来）
        self._settings_thread: threading.Thread | None = None
        # 迁移过程中的「后端问用户」：后端线程挂起等前端把选择送回来
        self._ask_lock = threading.Lock()
        self._ask_id = 0
        self._ask_result: str | None = None
        self._ask_event = threading.Event()
        # 当前对比会话，按需在多次下钻之间复用（避免每次重开连接）。
        # pywebview 的每次 JS-API 调用可能在不同线程执行，
        # SQLite 连接跨线程复用必须串行化，故加锁。
        self._diff: Diff | None = None
        self._diff_key: tuple[str, str, str] | None = None
        self._diff_lock = threading.Lock()
        self._window_size_timer: threading.Timer | None = None
        self._window_size_lock = threading.Lock()
        self._pending_window_size: tuple[int, int] | None = None
        # resized 事件最近一次上报的窗口尺寸；侧栏开合用它算目标宽度。
        # create_window 后由启动代码填入初值。
        self._last_win_w = 0
        self._last_win_h = 0
        # 侧栏为窗口加宽的量（运行期记账）：展开登记、收起收回。
        # resize_window_for_panel 靠它做幂等伸缩，快速开合不叠加漂移。
        self._panel_win_extra = 0
        self._panel_win_lock = threading.Lock()
        # 搜索是否进行中：cancel_search 只在此期间打断连接，避免误伤其他查询
        self._search_active = False
        # 独立反查任务（扫盘或查快照），同一时刻只允许一个
        self._link_find = None
        # 搜索预热回调代际：换会话后丢弃旧线程的 UI 推送
        self._preheat_token = 0
        # 标题栏主题（Windows 原生暗/浅色）；实现见 titlebar.py。
        self._titlebar = TitleBarTheme(
            get_window=lambda: self._window,
            get_title_candidates=lambda: (_window_title(), "WhoShitsOnMyC"),
        )
        self._backend = None
        self._backend_port: int = 0
        self._owns_backend: bool = True
        self._gui_token: str = ""
        self._allow_close: bool = False
        self._last_taskbar_flash_at: float = 0.0
        # 双进程模式下 GUI 进程内存态实时追踪当前主题偏好（light/dark/auto），不写盘
        self._runtime_theme_pref: str = ""

    def bind_backend(
        self,
        backend_service: object | None,
        *,
        port: int = 0,
        owns_backend: bool = True,
        gui_token: str = "",
    ) -> None:
        """绑定唯一后端服务实例或外部常驻后端端口及桌面会话凭据。"""
        self._backend = backend_service
        self._backend_port = int(port or getattr(backend_service, "port", 0) or 0)
        self._owns_backend = bool(owns_backend)
        tok = str(gui_token or getattr(backend_service, "gui_token", "") or "").strip()
        if not tok and self._backend_port > 0:
            try:
                from backend.runtime_state import read_gui_token

                tok = read_gui_token(expected_port=self._backend_port)
            except Exception:  # noqa: BLE001
                tok = ""
        self._gui_token = tok

    def get_gui_token(self) -> str:
        """返回本桌面窗口进程与后端通信的会话凭据（仅本地原生桥接可见）。"""
        return str(self._gui_token or "")

    def _post_backend_json(
        self, path: str, body: dict | None = None, *, timeout: float = 3.0
    ) -> tuple[int, dict]:
        """向当前绑定的本地后端发 JSON POST 请求。"""
        import json
        import urllib.error
        import urllib.request

        port = int(self._backend_port or getattr(self._backend, "port", 0) or 0)
        if port <= 0:
            return 0, {}
        url = f"http://127.0.0.1:{port}{path}"
        data = json.dumps(body or {}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-Wsmc-Source": "gui",
            "X-Wsmc-Lang": i18n.get_lang(),
        }
        if self._gui_token:
            headers["X-Wsmc-Token"] = self._gui_token
        req = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                return exc.code, {}
        except Exception:  # noqa: BLE001
            return 0, {}

    def is_backend_safety_risk_accepted(self) -> bool:
        """查询当前后端是否已通过数据安全风险确认（未同意时关闭主窗口应直接退出软件）。"""
        if self._owns_backend and self._backend is not None and hasattr(self._backend, "is_safety_risk_accepted"):
            return bool(self._backend.is_safety_risk_accepted())
        if not self._owns_backend and self._backend_port > 0:
            st, body = self._post_backend_json("/api/cmd/safety.status", {}, timeout=1.5)
            if st == 200 and body.get("ok"):
                return bool((body.get("data") or {}).get("accepted", False))
        return not bool(store.get_safety_risk_prompt())

    def get_backend_close_action(self) -> str:
        """读取后端权威的关闭主窗口行为（避免双进程下 GUI 进程读到旧内存缓存）。"""
        if not self._owns_backend and self._backend_port > 0:
            st, body = self._post_backend_json("/api/cmd/settings.get", {}, timeout=1.5)
            if st == 200 and body.get("ok"):
                val = str((body.get("data") or {}).get("close_action") or "ask").lower()
                if val in ("ask", "tray", "exit"):
                    return val
        return store.get_close_action()

    def get_backend_tray_keep_alive(self) -> bool:
        """读取后端权威的托盘窗口休眠保活开关（避免双进程下 GUI 进程读到旧缓存）。"""
        if not self._owns_backend and self._backend_port > 0:
            st, body = self._post_backend_json("/api/cmd/settings.get", {}, timeout=1.5)
            if st == 200 and body.get("ok"):
                return bool((body.get("data") or {}).get("tray_keep_alive", False))
        return bool(store.get_tray_keep_alive())

    def set_runtime_theme_pref(self, theme: str) -> None:
        """仅更新 GUI 进程内存中的当前主题偏好（light/dark/auto），供系统主题变更回调判断。"""
        val = str(theme or "").strip().lower()
        if val in ("light", "dark", "auto"):
            self._runtime_theme_pref = val

    def get_runtime_theme_pref(self) -> str:
        """返回 GUI 进程当前生效的主题偏好；未显式同步过时回落 store.get_theme()。"""
        if self._runtime_theme_pref in ("light", "dark", "auto"):
            return self._runtime_theme_pref
        return store.get_theme()

    def request_backend_shutdown(
        self,
        *,
        timeout: float = 3.0,
        force: bool = False,
        reason: str = "user_exit",
        close_gui: bool = True,
    ) -> dict:
        """请求唯一后端优雅退出；若有活跃长任务则默认拒绝并返回 BUSY，force=True 时强制取消任务并退出。"""
        if self._owns_backend and self._backend is not None:
            sched = getattr(self._backend, "scheduler", None)
            if sched is not None and not sched.is_idle():
                if force:
                    try:
                        sched.cancel_task()
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    return {
                        "code": "BUSY",
                        "error": i18n.t(
                            "后台仍有正在执行的任务，请等待完成或取消后再退出软件。",
                            "A background task is still running. Wait for it to finish or cancel it before exiting.",
                        ),
                    }
            return {"ok": True}
        if self._backend_port <= 0:
            return {"ok": True}
        st, body = self._post_backend_json(
            "/api/control/shutdown",
            {
                "reason": str(reason or "user_exit"),
                "force": bool(force),
                "close_gui": bool(close_gui),
            },
            timeout=timeout,
        )
        if not force and (st == 409 or (body.get("error") or {}).get("code") == "BUSY"):
            return {
                "code": "BUSY",
                "error": i18n.t(
                    "后台仍有正在执行的任务，请等待完成或取消后再退出软件。",
                    "A background task is still running. Wait for it to finish or cancel it before exiting.",
                ),
            }
        return {"ok": True}

    def sync_window_chrome(
        self,
        theme: str | dict | None = None,
        lang: str | None = None,
        open_devtools: bool = False,
        is_admin: bool | None = None,
    ) -> dict:
        """前端经后端更新主题/语言/开发者工具或权限状态后，同步本地窗口原生外观。

        兼容前端薄适配层传入单个选项字典 ``{theme, lang, open_devtools/dev_tools, is_admin}``
        或按位置依次传参两种调用方式。
        """
        has_is_admin = is_admin is not None
        custom_tb: bool | None = None
        bg_color: str = ""
        if isinstance(theme, dict):
            opts = theme
            theme = opts.get("theme")
            lang = opts.get("lang")
            if "open_devtools" in opts:
                open_devtools = bool(opts.get("open_devtools"))
            elif "dev_tools" in opts:
                open_devtools = bool(opts.get("dev_tools"))
            if "is_admin" in opts:
                raw_admin = opts.get("is_admin")
                is_admin = None if raw_admin is None else bool(raw_admin)
                has_is_admin = True
            if "custom_titlebar" in opts and opts.get("custom_titlebar") is not None:
                parsed_ctb = store._as_bool(opts.get("custom_titlebar"))
                if parsed_ctb is not None:
                    custom_tb = parsed_ctb
            if "bg_color" in opts and opts.get("bg_color"):
                bg_color = str(opts.get("bg_color") or "").strip()
        if has_is_admin:
            _bootstrap._backend_is_admin = is_admin  # noqa: SLF001
        if lang:
            i18n.set_lang(str(lang))
        if theme:
            self.set_runtime_theme_pref(str(theme))
            try:
                self._titlebar.set_theme(store.resolve_theme(str(theme)))
            except Exception:  # noqa: BLE001
                pass
        try:
            self._refresh_window_title()
        except Exception:  # noqa: BLE001
            pass
        if custom_tb is not None:
            sync_tb = getattr(self, "_sync_custom_titlebar_mode", None)
            if callable(sync_tb):
                try:
                    sync_tb(custom_tb)
                except Exception:  # noqa: BLE001
                    pass
        if bg_color:
            set_bg = getattr(self, "set_window_bg_color", None)
            if callable(set_bg):
                try:
                    set_bg(bg_color)
                except Exception:  # noqa: BLE001
                    pass
        if open_devtools:
            self._open_devtools()
        return {"ok": True}

    def flash_window_taskbar(self, count: int = 3) -> dict:
        """若桌面主窗口当前未获焦点，则通过任务栏温和闪烁提醒用户注意（含 3 秒节流）。"""
        now = time.monotonic()
        if now - float(self._last_taskbar_flash_at or 0.0) < 3.0:
            return {"ok": True, "flashed": False, "reason": "throttled"}
        hwnd = 0
        try:
            if getattr(self, "_titlebar", None) is not None:
                hwnd = int(self._titlebar.hwnd() or 0)
        except Exception:  # noqa: BLE001
            hwnd = 0
        res = _flash_taskbar_if_unfocused(hwnd, count=count)
        if res.get("flashed"):
            self._last_taskbar_flash_at = now
        return res

    def present_window_for_ai(self, count: int = 3) -> dict:
        """当 AI 开始操控或请求恢复界面且主窗口未获焦点时，进行一次性置顶抬到前台再释放常驻置顶（含 3 秒节流）。"""
        now = time.monotonic()
        if now - float(self._last_taskbar_flash_at or 0.0) < 3.0:
            return {"ok": True, "presented": False, "flashed": False, "reason": "throttled"}
        hwnd = 0
        try:
            if getattr(self, "_titlebar", None) is not None:
                hwnd = int(self._titlebar.hwnd() or 0)
        except Exception:  # noqa: BLE001
            hwnd = 0
        res = _present_window_if_unfocused(hwnd, flash_count=count)
        if res.get("presented") or res.get("flashed"):
            self._last_taskbar_flash_at = now
        return res

    def set_window(self, window: Any) -> None:
        """由启动代码注入窗口引用，用于向前端推事件、开原生对话框。"""
        self._window = window

    def _close_diff_locked(self) -> None:
        """在持有对比会话锁的前提下关闭活跃 Diff 与预热索引，释放全部文件句柄。"""
        with self._diff_lock:
            self._close_diff()

    def _close_diff_if_matches(self, path: str) -> None:
        """若活跃 Diff 持有 ``path``（按规范化路径忽略大小写与斜杠差异），则先关闭它。"""
        raw = str(path or "").strip()
        if not raw:
            return
        norm_target = os.path.normcase(os.path.abspath(raw))
        with self._diff_lock:
            key = self._diff_key
            if not key:
                return
            for side in key[:2]:
                if side and os.path.normcase(os.path.abspath(str(side))) == norm_target:
                    self._close_diff()
                    return

    def _emit(self, event: str, payload: dict) -> None:
        """向前端推送一个事件（调用前端注册的 ``window.__onPyEvent``）。"""
        if self._window is None:
            return
        data = json.dumps(payload, ensure_ascii=False)
        # 事件名与数据都经 JSON 编码，避免注入与转义问题。
        self._window.evaluate_js(
            f"window.__onPyEvent && window.__onPyEvent({json.dumps(event)}, {data})"
        )

    def _open_devtools(self) -> bool:
        """在当前窗口打开开发者工具面板；拿不到内核控件时返回 False。"""
        window = self._window
        if window is None:
            return False
        native_open = getattr(window, "open_devtools", None)
        if callable(native_open):
            try:
                return bool(native_open())
            except Exception as exc:  # noqa: BLE001
                applog.exception("open devtools failed", exc)
                return False
        return False

    # ---- 迁移过程中问用户 -------------------------------------------------

    def _ask(self, kind: str, payload: dict, cancel: threading.Event | None) -> str:
        """向前端问一句并向当前线程要一个答复，没答就挂在这里等。

        ``kind`` 决定前端弹哪种框，``payload`` 是框里要显示的内容。返回
        ``continue`` / ``cancel`` / ``force``。迁移被别处取消了（用户点了
        队列上的取消）时不等答复，直接返回 ``cancel``，免得线程永远挂在
        一个没人理的弹窗上。pywebview 的 JS 调用与迁移线程不是同一个线程，
        所以这中间不需要释放任何锁。
        """
        with self._ask_lock:
            self._ask_id += 1
            ask_id = self._ask_id
            self._ask_result = None
            self._ask_event.clear()
        self._emit(
            "migrate-dir-ask",
            {"askId": int(ask_id), "kind": str(kind), **dict(payload or {})},
        )
        while True:
            if self._ask_event.wait(0.2):
                break
            if cancel is not None and cancel.is_set():
                with self._ask_lock:
                    self._ask_result = None
                    # 下一位询问重新发号，旧弹窗里再点一次也不会误伤新的那次
                    self._ask_id += 1
                return "cancel"
        with self._ask_lock:
            result = str(self._ask_result or "continue")
            self._ask_result = None
        return result

    def answer_migrate_ask(self, ask_id: int = 0, action: str = "continue") -> dict:
        """前端对 ``migrate-dir-ask`` 的回答；过期的编号一律忽略。"""
        act = str(action or "").strip().lower()
        if act not in ("continue", "cancel", "force"):
            act = "continue"
        with self._ask_lock:
            if int(ask_id or 0) != self._ask_id:
                return {
                    "error": i18n.t("这次询问已经过期", "This prompt has expired")
                }
            self._ask_result = act
            self._ask_event.set()
        return {"ok": True}

    # ---- 快照列举 / 选择目录 -------------------------------------------
