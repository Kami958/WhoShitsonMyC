"""纯后端原生 Windows 系统托盘（零第三方依赖，ctypes 调用 Shell_NotifyIconW）。

在独立 Win32 消息循环线程中托管系统托盘图标与右键菜单，不导入任何前端或 GUI 框架，
确保纯后端常驻内存维持在极低水平。非 Windows 或 headless 模式下自动退化为空操作。
"""

from __future__ import annotations

import os
import threading
from typing import Any, Callable

from core import applog, i18n

_WM_DESTROY = 0x0002
_WM_CLOSE = 0x0010
_WM_COMMAND = 0x0111
_WM_DPICHANGED = 0x02E0
_WM_USER = 0x0400
_WM_TRAYICON = _WM_USER + 20
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_RBUTTONUP = 0x0205

_SM_CXSMICON = 49
_SM_CYSMICON = 50


def _enable_tray_dpi_awareness(user32) -> None:
    """为纯后端托盘进程启用 Per-Monitor DPI Aware V2，委托 ``core.win_env``。"""
    from core.win_env import enable_dpi_awareness

    enable_dpi_awareness(user32)


def _resolve_tray_icon_size(user32, dpi: int = 0) -> tuple[int, int]:
    """按实际物理 DPI 解析系统托盘小图标像素尺寸（委托 ``core.win_env``）。"""
    from core.win_env import get_dpi, get_metric_for_dpi

    target_dpi = int(dpi or 0) or get_dpi(user32=user32)
    cx = get_metric_for_dpi(_SM_CXSMICON, target_dpi, fallback=16, user32=user32)
    cy = get_metric_for_dpi(_SM_CYSMICON, target_dpi, fallback=16, user32=user32)
    return max(16, cx), max(16, cy)

_NIM_ADD = 0x00000000
_NIM_MODIFY = 0x00000001
_NIM_DELETE = 0x00000002

_NIF_MESSAGE = 0x00000001
_NIF_ICON = 0x00000002
_NIF_TIP = 0x00000004
_NIF_INFO = 0x00000010

_NIIF_INFO = 0x00000001
_NIN_BALLOONUSERCLICK = 0x0405

_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x00000010
_LR_DEFAULTSIZE = 0x00000040
_IDI_APPLICATION = 32512

_MF_STRING = 0x00000000
_MF_GRAYED = 0x00000001
_MF_DISABLED = 0x00000002
_MF_SEPARATOR = 0x00000800
_TPM_LEFTALIGN = 0x0000
_TPM_BOTTOMALIGN = 0x0020
_TPM_RIGHTBUTTON = 0x0002
_TPM_NONOTIFY = 0x0080
_TPM_RETURNCMD = 0x0100

_CMD_OPEN_GUI = 1001
_CMD_EXIT = 1003

_NOTIFY_ICON_CLS: Any = None


def _get_notify_icon_data_cls():
    """惰性构建唯一模块级 NOTIFYICONDATAW（V2 布局，支持气泡通知与 128 字符提示）。"""
    global _NOTIFY_ICON_CLS
    if _NOTIFY_ICON_CLS is not None:
        return _NOTIFY_ICON_CLS
    import ctypes
    from ctypes import wintypes

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uTimeoutOrVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
        ]

    _NOTIFY_ICON_CLS = NOTIFYICONDATAW
    return _NOTIFY_ICON_CLS


class TrayController:
    """轻量级 Windows 系统托盘控制器。"""

    def __init__(
        self,
        *,
        on_open_gui: Callable[[], object] | None = None,
        on_exit: Callable[[], object] | None = None,
        on_refresh_memory: Callable[[], object] | None = None,
        on_balloon_click: Callable[[], object] | None = None,
        icon_path: str = "",
        tooltip: str = "WhoShitsOnMyC",
        memory_text: str = "",
        task_text: str = "",
        watch_text: str = "",
        headless: bool = False,
    ) -> None:
        self._on_open_gui = on_open_gui
        self._on_exit = on_exit
        self._on_refresh_memory = on_refresh_memory
        self._on_balloon_click = on_balloon_click
        self._icon_path = str(icon_path or "")
        self._tooltip = str(tooltip or "WhoShitsOnMyC")[:127]
        self._mem_text = str(memory_text or "").strip()
        self._task_text = str(task_text or "").strip()
        self._watch_text = str(watch_text or "").strip()
        self._headless = bool(headless or os.name != "nt")
        self._hwnd: int = 0
        self._hicon: int = 0
        self._icon_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._wndproc_ref = None

    def start(self) -> None:
        if self._headless or self._thread is not None:
            return
        self._stopped.clear()
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="wsmc-tray"
        )
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def update_memory_text(self, text: str) -> None:
        """更新右键菜单顶部展示的内存占用文本（只读状态栏，按定时刷新）。"""
        self._mem_text = str(text or "").strip()

    def update_task_text(self, text: str) -> None:
        """更新右键菜单顶部展示的定时/扫描任务状态文本（只读状态栏）。"""
        self._task_text = str(text or "").strip()

    def update_watch_text(self, text: str) -> None:
        """更新右键菜单顶部展示的目录监控状态文本（只读状态栏）。"""
        self._watch_text = str(text or "").strip()

    def show_balloon(self, title: str, message: str) -> bool:
        """通过原生托盘图标发送 Windows 系统气泡通知（零第三方依赖）。"""
        if self._headless:
            return False
        with self._icon_lock:
            hwnd = self._hwnd
            if not hwnd:
                return False
            try:
                ok = self._modify_icon_balloon(hwnd, title, message)
                if not ok:
                    applog.warn("tray balloon Shell_NotifyIconW returned False")
                return bool(ok)
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"tray balloon notification failed: {exc}")
                return False

    def update_tooltip(self, text: str) -> None:
        self._tooltip = str(text or "WhoShitsOnMyC")[:127]
        if self._headless:
            return
        with self._icon_lock:
            hwnd = self._hwnd
            if not hwnd:
                return
            try:
                if not self._modify_icon_tip(hwnd, self._tooltip):
                    applog.debug("tray tooltip Shell_NotifyIconW returned False")
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"tray tooltip update failed: {exc}")

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()
        if self._headless:
            return
        hwnd = self._hwnd
        if hwnd:
            try:
                import ctypes
                from ctypes import wintypes

                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostMessageW.argtypes = [
                    wintypes.HWND,
                    wintypes.UINT,
                    wintypes.WPARAM,
                    wintypes.LPARAM,
                ]
                user32.PostMessageW.restype = wintypes.BOOL
                user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            except Exception:  # noqa: BLE001
                pass
        th = self._thread
        self._thread = None
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3.0)

    def _fire_async(self, fn: Callable[[], object] | None, name: str) -> None:
        if not callable(fn):
            return

        def _worker() -> None:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"tray action {name} failed: {exc}")

        threading.Thread(target=_worker, daemon=True, name=f"wsmc-tray-{name}").start()

    def _run_loop(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        # 在创建托盘窗口与加载图标前先开启高 DPI 感知，确保 125%/150%/200% 缩放下直接拿原生清晰帧
        _enable_tray_dpi_awareness(user32)

        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(
            LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HICON),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        NOTIFYICONDATAW = _get_notify_icon_data_cls()

        user32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.DefWindowProcW.restype = LRESULT
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32.LoadIconW.restype = wintypes.HICON
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_size_t,
            wintypes.LPCWSTR,
        ]
        user32.AppendMenuW.restype = wintypes.BOOL
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.DestroyMenu.restype = wintypes.BOOL
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            ctypes.c_void_p,
        ]
        user32.TrackPopupMenu.restype = wintypes.UINT
        user32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        shell32.Shell_NotifyIconW.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(NOTIFYICONDATAW),
        ]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        def _show_menu(hwnd: int) -> None:
            if callable(self._on_refresh_memory):
                try:
                    self._on_refresh_memory()
                except Exception:  # noqa: BLE001
                    pass
            menu = user32.CreatePopupMenu()
            if not menu:
                return
            try:
                mem_text = self._mem_text
                task_text = self._task_text
                watch_text = self._watch_text
                if mem_text:
                    user32.AppendMenuW(
                        menu,
                        _MF_STRING | _MF_GRAYED | _MF_DISABLED,
                        0,
                        mem_text,
                    )
                if task_text:
                    user32.AppendMenuW(
                        menu,
                        _MF_STRING | _MF_GRAYED | _MF_DISABLED,
                        0,
                        task_text,
                    )
                if watch_text:
                    user32.AppendMenuW(
                        menu,
                        _MF_STRING | _MF_GRAYED | _MF_DISABLED,
                        0,
                        watch_text,
                    )
                if mem_text or task_text or watch_text:
                    user32.AppendMenuW(menu, _MF_SEPARATOR, 0, None)
                user32.AppendMenuW(
                    menu, _MF_STRING, _CMD_OPEN_GUI, i18n.t("打开主界面", "Open Window")
                )
                user32.AppendMenuW(menu, _MF_SEPARATOR, 0, None)
                user32.AppendMenuW(
                    menu, _MF_STRING, _CMD_EXIT, i18n.t("退出软件", "Exit")
                )
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                user32.SetForegroundWindow(hwnd)
                cmd = int(
                    user32.TrackPopupMenu(
                        menu,
                        _TPM_LEFTALIGN
                        | _TPM_BOTTOMALIGN
                        | _TPM_RIGHTBUTTON
                        | _TPM_NONOTIFY
                        | _TPM_RETURNCMD,
                        pt.x,
                        pt.y,
                        0,
                        hwnd,
                        None,
                    )
                    or 0
                )
                user32.PostMessageW(hwnd, 0, 0, 0)
            finally:
                user32.DestroyMenu(menu)
            if cmd == _CMD_OPEN_GUI:
                self._fire_async(self._on_open_gui, "open-gui")
            elif cmd == _CMD_EXIT:
                self._fire_async(self._on_exit, "exit")

        user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterWindowMessageW.restype = wintypes.UINT
        taskbar_created_msg = int(user32.RegisterWindowMessageW("TaskbarCreated") or 0)
        nid_box: list[NOTIFYICONDATAW] = []
        icon_state = {"hicon": 0, "own": False}
        hinst = kernel32.GetModuleHandleW(None)

        def _load_tray_icon(dpi: int = 0) -> tuple[int, bool]:
            cx, cy = _resolve_tray_icon_size(user32, dpi)
            hi = 0
            owned = False
            if self._icon_path and os.path.isfile(self._icon_path):
                hi = int(
                    user32.LoadImageW(
                        0, self._icon_path, _IMAGE_ICON, cx, cy, _LR_LOADFROMFILE
                    )
                    or 0
                )
                owned = bool(hi)
            if not hi and hinst:
                # 兜底：从打包 exe 自身嵌入资源图标加载（PyInstaller --icon 写入资源 ID 1）
                hi = int(
                    user32.LoadImageW(
                        hinst,
                        ctypes.cast(ctypes.c_void_p(1), wintypes.LPCWSTR),
                        _IMAGE_ICON,
                        cx,
                        cy,
                        0,
                    )
                    or 0
                )
                owned = bool(hi)
            if not hi:
                hi = int(user32.LoadIconW(0, ctypes.c_void_p(_IDI_APPLICATION)) or 0)
                owned = False
            return hi, owned

        def _replace_tray_icon(dpi: int = 0, *, notify_mode: int | None = None) -> None:
            new_hicon, new_own = _load_tray_icon(dpi)
            if not new_hicon:
                return
            old_hicon = icon_state["hicon"]
            old_own = icon_state["own"]
            icon_state["hicon"] = new_hicon
            icon_state["own"] = new_own
            self._hicon = new_hicon
            if nid_box:
                nid_cur = nid_box[0]
                nid_cur.hIcon = new_hicon
                nid_cur.szTip = self._tooltip
                if notify_mode is not None:
                    try:
                        shell32.Shell_NotifyIconW(notify_mode, ctypes.byref(nid_cur))
                    except Exception:  # noqa: BLE001
                        pass
            if old_own and old_hicon and old_hicon != new_hicon:
                try:
                    user32.DestroyIcon(old_hicon)
                except Exception:  # noqa: BLE001
                    pass

        def _wnd_proc(hwnd, msg, wparam, lparam):
            if taskbar_created_msg and msg == taskbar_created_msg:
                if nid_box:
                    try:
                        _replace_tray_icon(0, notify_mode=_NIM_ADD)
                    except Exception:  # noqa: BLE001
                        pass
                return 0
            if msg == _WM_DPICHANGED:
                new_dpi = int(wparam) & 0xFFFF
                if nid_box:
                    try:
                        _replace_tray_icon(new_dpi, notify_mode=_NIM_MODIFY)
                    except Exception:  # noqa: BLE001
                        pass
                return 0
            if msg == _WM_TRAYICON:
                ev = int(lparam) & 0xFFFF
                # 仅响应左键抬起，避免双击时连发 UP -> DBLCLK -> UP 三次拉起重复窗口
                if ev == _WM_LBUTTONUP:
                    self._fire_async(self._on_open_gui, "open-gui")
                    return 0
                if ev == _WM_RBUTTONUP:
                    _show_menu(hwnd)
                    return 0
                if ev == _NIN_BALLOONUSERCLICK:
                    cb = self._on_balloon_click or self._on_open_gui
                    self._fire_async(cb, "balloon-click")
                    return 0
            elif msg == _WM_COMMAND:
                cmd = int(wparam) & 0xFFFF
                if cmd == _CMD_OPEN_GUI:
                    self._fire_async(self._on_open_gui, "open-gui")
                elif cmd == _CMD_EXIT:
                    self._fire_async(self._on_exit, "exit")
                return 0
            elif msg == _WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            elif msg == _WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_wnd_proc)
        cls_name = f"WhoShitsOnMyC_Tray_{os.getpid()}_{id(self)}"
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        user32.RegisterClassW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(
            0, cls_name, "WhoShitsOnMyC Tray", 0, 0, 0, 0, 0, 0, 0, hinst, None
        )
        if not hwnd:
            self._ready.set()
            return
        with self._icon_lock:
            self._hwnd = int(hwnd)
        hicon, own_icon = _load_tray_icon(0)
        icon_state["hicon"] = hicon
        icon_state["own"] = own_icon
        self._hicon = int(hicon or 0)

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
        nid.uCallbackMessage = _WM_TRAYICON
        nid.hIcon = hicon
        nid.szTip = self._tooltip
        nid_box.append(nid)
        with self._icon_lock:
            shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid))
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            with self._icon_lock:
                self._hwnd = 0
                try:
                    shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
                except Exception:  # noqa: BLE001
                    pass
            if icon_state["own"] and icon_state["hicon"]:
                try:
                    user32.DestroyIcon(icon_state["hicon"])
                except Exception:  # noqa: BLE001
                    pass
            try:
                user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
                user32.UnregisterClassW.restype = wintypes.BOOL
                user32.UnregisterClassW(cls_name, hinst)
            except Exception:  # noqa: BLE001
                pass
            self._hicon = 0

    def _modify_icon_tip(self, hwnd: int, tip: str) -> bool:
        import ctypes
        from ctypes import wintypes

        NOTIFYICONDATAW = _get_notify_icon_data_cls()
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.Shell_NotifyIconW.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(NOTIFYICONDATAW),
        ]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = _NIF_TIP
        nid.szTip = str(tip or "WhoShitsOnMyC")[:127]
        return bool(shell32.Shell_NotifyIconW(_NIM_MODIFY, ctypes.byref(nid)))

    def _modify_icon_balloon(self, hwnd: int, title: str, message: str) -> bool:
        import ctypes
        from ctypes import wintypes

        NOTIFYICONDATAW = _get_notify_icon_data_cls()
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.Shell_NotifyIconW.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(NOTIFYICONDATAW),
        ]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = _NIF_INFO
        nid.szInfoTitle = str(title or "WhoShitsOnMyC")[:63]
        nid.szInfo = str(message or "")[:255]
        nid.dwInfoFlags = _NIIF_INFO
        return bool(shell32.Shell_NotifyIconW(_NIM_MODIFY, ctypes.byref(nid)))
