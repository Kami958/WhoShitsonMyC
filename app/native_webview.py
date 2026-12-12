"""原生轻量 Windows Win32 + WebView2 窗口外壳（零 .NET / 零 WinForms / 零 pywebview）。

直接通过 ctypes 调用系统 Win32 API 与微软官方 ``WebView2Loader.dll`` COM 接口：
- 彻底省去 .NET CLR 与 WinForms 冷启动开销（~600~700 ms）及打包体积膨胀；
- 支持延迟注入初始 URL（``load_url``），让 WebView2 内核初始化与后台进程启动完全并行；
- 原生支持 ``ICoreWebView2_3.TrySuspend`` / ``Resume``，实现托盘休眠保活与 100 ms 内秒开；
- 内置原生现代 COM 文件/目录对话框（``IFileOpenDialog`` / ``IFileSaveDialog``）；
- 对外提供与旧窗口层兼容的事件（``shown`` / ``loaded`` / ``resized`` / ``restored`` /
  ``closing`` / ``closed``）、JS 桥接（``window.pywebview.api`` + ``pywebviewready``）
  及方法接口，无缝承接既有前端与业务代码。
"""

from __future__ import annotations

import ctypes
import inspect
import json
import os
import queue
import re
import shutil
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from enum import IntEnum
from typing import Any, Callable

from core import applog

# 跨进程唤醒休眠托盘窗口与优雅关闭关联窗口的自定义消息名
WAKE_WINDOW_MSG_NAME = "WhoShitsOnMyC_WakeWindow_v1"
CLOSE_WINDOW_MSG_NAME = "WhoShitsOnMyC_CloseWindow_v1"
NATIVE_WINDOW_CLASS = "WhoShitsOnMyC_NativeMainWindow"

# ---- 对话框枚举（与 app/dialogs.py 兼容） -----------------------------------


class FileDialog(IntEnum):
    OPEN = 10
    FOLDER = 20
    SAVE = 30


OPEN_DIALOG = FileDialog.OPEN
FOLDER_DIALOG = FileDialog.FOLDER
SAVE_DIALOG = FileDialog.SAVE


# ---- 事件总线（兼容 += / -= 写法） ------------------------------------------


class _Event:
    def __init__(self) -> None:
        self._handlers: list[Callable[..., Any]] = []
        self._lock = threading.Lock()

    def __iadd__(self, fn: Callable[..., Any]) -> "_Event":
        if callable(fn):
            with self._lock:
                if fn not in self._handlers:
                    self._handlers.append(fn)
        return self

    def __isub__(self, fn: Callable[..., Any]) -> "_Event":
        with self._lock:
            if fn in self._handlers:
                self._handlers.remove(fn)
        return self

    def fire(self, *args: Any) -> list[Any]:
        with self._lock:
            handlers = list(self._handlers)
        results: list[Any] = []
        for fn in handlers:
            try:
                results.append(fn(*args))
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"native window event handler failed: {exc}")
        return results


class _WindowEvents:
    def __init__(self) -> None:
        self.shown = _Event()
        self.loaded = _Event()
        self.resized = _Event()
        self.restored = _Event()
        self.closing = _Event()
        self.closed = _Event()
        self.resumed = _Event()
        self.force_close = _Event()
        self.setting_changed = _Event()
        self.maximized_changed = _Event()


# ---- Win32 / COM 基础结构与工具 ---------------------------------------------


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> "_GUID":
        u = uuid.UUID(text)
        d4 = (ctypes.c_ubyte * 8).from_buffer_copy(u.bytes[8:])
        return cls(u.time_low, u.time_mid, u.time_hi_version, d4)


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [
        ("rgrc", _RECT * 3),
        ("lppos", ctypes.c_void_p),
    ]


class _APPBARDATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uCallbackMessage", wintypes.UINT),
        ("uEdge", wintypes.UINT),
        ("rc", _RECT),
        ("lParam", ctypes.c_ssize_t),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
    ]


class _MINMAXINFO(ctypes.Structure):
    _fields_ = [
        ("ptReserved", _POINT),
        ("ptMaxSize", _POINT),
        ("ptMaxPosition", _POINT),
        ("ptMinTrackSize", _POINT),
        ("ptMaxTrackSize", _POINT),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", _POINT),
    ]


class _COMDLG_FILTERSPEC(ctypes.Structure):
    _fields_ = [
        ("pszName", wintypes.LPCWSTR),
        ("pszSpec", wintypes.LPCWSTR),
    ]


if os.name == "nt":
    _WNDPROCTYPE = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROCTYPE),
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

    _QI_TYPE = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
    )
    _ADDREF_TYPE = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
    _RELEASE_TYPE = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)


# 常用 COM IID
_IID_IUNKNOWN = _GUID.from_str("00000000-0000-0000-C000-000000000046")
_IID_ICOREWEBVIEW2_ENVIRONMENT10 = _GUID.from_str("EE0EB9DF-6F12-46CE-B53F-3F47B9C928E0")
_IID_ICOREWEBVIEW2_CONTROLLER2 = _GUID.from_str("C979903E-D4CA-4228-92EB-47EE3FA96EAB")
_IID_ICOREWEBVIEW2_2 = _GUID.from_str("9E8F0CF8-E670-4B5E-B2BC-73E061E3184C")
_IID_ICOREWEBVIEW2_3 = _GUID.from_str("A0D6DF20-3B92-416D-AA0C-437A9C727857")
_IID_ICOREWEBVIEW2_SETTINGS3 = _GUID.from_str("FDB5AB74-AF33-4854-84F0-0A631DEB5EBA")
_IID_ICOREWEBVIEW2_SETTINGS5 = _GUID.from_str("183E7052-1D03-43A0-AB99-98E043B66B39")

_CLSID_FILE_OPEN_DIALOG = _GUID.from_str("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")
_IID_FILE_OPEN_DIALOG = _GUID.from_str("D57C7288-D4AD-4768-BE02-9D969532D960")
_CLSID_FILE_SAVE_DIALOG = _GUID.from_str("C0B4E2F3-BA21-4773-8DBA-335EC946EB8B")
_IID_FILE_SAVE_DIALOG = _GUID.from_str("84BCCD23-5FDE-4CDB-AEA4-AF64B83D78AB")
_IID_ISHELLITEM = _GUID.from_str("43826D1E-E718-42EE-BC55-A1E261C37BFE")

# Win32 消息与样式常量
_WM_DESTROY = 0x0002
_WM_MOVE = 0x0003
_WM_SIZE = 0x0005
_WM_CLOSE = 0x0010
_WM_ERASEBKGND = 0x0014
_WM_SETTINGCHANGE = 0x001A
_WM_GETMINMAXINFO = 0x0024
_WM_SETICON = 0x0080
_WM_NCCALCSIZE = 0x0083
_WM_NCHITTEST = 0x0084
_WM_NCLBUTTONDOWN = 0x00A1
_WM_MOVING = 0x0216
_WM_DPICHANGED = 0x02E0
_WM_APP_DISPATCH = 0x8000 + 0x101

_HTCAPTION = 2
_HTLEFT = 10
_HTRIGHT = 11
_HTTOP = 12
_HTTOPLEFT = 13
_HTTOPRIGHT = 14
_HTBOTTOM = 15
_HTBOTTOMLEFT = 16
_HTBOTTOMRIGHT = 17

_MONITOR_DEFAULTTONEAREST = 2
_ABM_GETSTATE = 0x00000004
_ABM_GETTASKBARPOS = 0x00000005
_ABS_AUTOHIDE = 0x00000001
_ABE_LEFT = 0
_ABE_TOP = 1
_ABE_RIGHT = 2
_ABE_BOTTOM = 3
_VK_LBUTTON = 0x01
_VK_RBUTTON = 0x02
_SM_SWAPBUTTON = 23

_SIZE_RESTORED = 0
_SIZE_MINIMIZED = 1
_SIZE_MAXIMIZED = 2

_WS_OVERLAPPEDWINDOW = 0x00CF0000
_WS_CLIPCHILDREN = 0x02000000
_WS_CLIPSIBLINGS = 0x04000000
_CW_USEDEFAULT = -0x80000000

_SW_HIDE = 0
_SW_MAXIMIZE = 3
_SW_SHOW = 5
_SW_MINIMIZE = 6
_SW_RESTORE = 9

_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x0010
_LR_DEFAULTSIZE = 0x0040
_IDC_ARROW = 32512
_ICON_SMALL = 0
_ICON_BIG = 1

_COINIT_APARTMENTTHREADED = 0x2
_CLSCTX_INPROC_SERVER = 0x1
_FOS_OVERWRITEPROMPT = 0x00000002
_FOS_PICKFOLDERS = 0x00000020
_FOS_FORCEFILESYSTEM = 0x00000040
_FOS_ALLOWMULTISELECT = 0x00000200
_FOS_PATHMUSTEXIST = 0x00000800
_FOS_FILEMUSTEXIST = 0x00001000
_SIGDN_FILESYSPATH = 0x80058000


def _vcall(ptr: ctypes.c_void_p | int, slot: int, restype: Any, *argtypes: Any):
    """按 COM 接口 vtable 槽位构造可调用函数。"""
    addr = int(ptr.value if isinstance(ptr, ctypes.c_void_p) else ptr)
    vtbl = ctypes.cast(addr, ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[slot]
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn_addr)


def _com_release(ptr: ctypes.c_void_p | int | None) -> None:
    if not ptr:
        return
    addr = int(ptr.value if isinstance(ptr, ctypes.c_void_p) else ptr)
    if not addr:
        return
    try:
        _vcall(addr, 2, wintypes.ULONG)(addr)
    except Exception:  # noqa: BLE001
        pass


def _com_qi(ptr: ctypes.c_void_p | int, iid: _GUID) -> ctypes.c_void_p | None:
    addr = int(ptr.value if isinstance(ptr, ctypes.c_void_p) else ptr)
    if not addr:
        return None
    out = ctypes.c_void_p()
    hr = _vcall(
        addr, 0, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
    )(addr, ctypes.byref(iid), ctypes.byref(out))
    if hr >= 0 and out.value:
        return out
    return None


def _parse_hex_rgb(color: str) -> tuple[int, int, int]:
    raw = str(color or "#14161a").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(c * 2 for c in raw)
    if len(raw) != 6:
        return (0x14, 0x16, 0x1A)
    try:
        return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
    except ValueError:
        return (0x14, 0x16, 0x1A)


def _rgb_to_colorref(color: str) -> int:
    r, g, b = _parse_hex_rgb(color)
    return (b << 16) | (g << 8) | r


def _rgb_to_wv2_color(color: str, alpha: int = 255) -> int:
    """打包 COREWEBVIEW2_COLOR {BYTE A, R, G, B} 为 32 位按值参数。"""
    r, g, b = _parse_hex_rgb(color)
    return (alpha & 0xFF) | ((r & 0xFF) << 8) | ((g & 0xFF) << 16) | ((b & 0xFF) << 24)


_LIVE_COM_LOCK = threading.Lock()
_LIVE_COM_CALLBACKS: set["_ComCallback"] = set()


class _ComCallback:
    """通用单 Invoke 方法 COM 回调对象（引用计数归零前受全局集合保活，防悬空 thunk）。"""

    def __init__(self, invoke_proto: Any, py_invoke: Callable[..., int]) -> None:
        self._refcnt = 1
        self._py_released = False
        self._py_invoke = py_invoke

        class _Vtbl(ctypes.Structure):
            _fields_ = [
                ("QueryInterface", _QI_TYPE),
                ("AddRef", _ADDREF_TYPE),
                ("Release", _RELEASE_TYPE),
                ("Invoke", invoke_proto),
            ]

        class _Obj(ctypes.Structure):
            _fields_ = [("lpVtbl", ctypes.POINTER(_Vtbl))]

        def _qi(this_p: int, _riid: Any, ppv: Any) -> int:
            if not ppv:
                return -2147467261  # E_POINTER
            with _LIVE_COM_LOCK:
                self._refcnt += 1
            ppv[0] = this_p
            return 0

        def _addref(_this_p: int) -> int:
            with _LIVE_COM_LOCK:
                self._refcnt += 1
                return self._refcnt

        def _release(_this_p: int) -> int:
            with _LIVE_COM_LOCK:
                self._refcnt = max(0, self._refcnt - 1)
                cnt = self._refcnt
                if cnt == 0:
                    _LIVE_COM_CALLBACKS.discard(self)
                return cnt

        def _invoke(_this_p: int, *args: Any) -> int:
            try:
                return int(self._py_invoke(*args) or 0)
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"native webview COM callback failed: {exc}")
                return 0

        self._cb_qi = _QI_TYPE(_qi)
        self._cb_addref = _ADDREF_TYPE(_addref)
        self._cb_release = _RELEASE_TYPE(_release)
        self._cb_invoke = invoke_proto(_invoke)
        self._vtbl = _Vtbl(
            self._cb_qi, self._cb_addref, self._cb_release, self._cb_invoke
        )
        self._obj = _Obj(ctypes.pointer(self._vtbl))
        self.ptr = ctypes.c_void_p(ctypes.addressof(self._obj))
        with _LIVE_COM_LOCK:
            _LIVE_COM_CALLBACKS.add(self)

    def release_py_ref(self) -> None:
        """释放 Python 侧初始引用；若 COM 侧仍持有引用，则等待 COM Release 归零再回收。"""
        with _LIVE_COM_LOCK:
            if self._py_released:
                return
            self._py_released = True
            self._refcnt = max(0, self._refcnt - 1)
            if self._refcnt == 0:
                _LIVE_COM_CALLBACKS.discard(self)


def _find_webview2_loader_dll() -> str:
    """定位微软官方原生 ``WebView2Loader.dll``（正式单文件仅内嵌 win-x64 版本）。"""
    arch = "win-arm64" if "arm" in (os.environ.get("PROCESSOR_ARCHITECTURE", "").lower()) else (
        "win-x64" if sys.maxsize > 2**32 else "win-x86"
    )
    bases: list[str] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bases.append(str(meipass))
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    bases.append(repo_root)

    candidates: list[str] = []
    for base in bases:
        candidates.append(os.path.join(base, "assets", "webview2", arch, "WebView2Loader.dll"))
        if arch != "win-x64":
            candidates.append(os.path.join(base, "assets", "webview2", "win-x64", "WebView2Loader.dll"))
        candidates.append(os.path.join(base, "WebView2Loader.dll"))

    # 仅非打包源码开发态才回落检查环境包路径
    if not getattr(sys, "frozen", False):
        for sp in sys.path:
            if sp and os.path.isdir(sp):
                candidates.append(
                    os.path.join(sp, "webview", "lib", "runtimes", arch, "native", "WebView2Loader.dll")
                )

    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return "WebView2Loader.dll"


def wake_window_message_id() -> int:
    """返回跨进程唤醒休眠托盘窗口的 Windows 自定义消息号。"""
    if os.name != "nt":
        return 0
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        u32.RegisterWindowMessageW.restype = wintypes.UINT
        return int(u32.RegisterWindowMessageW(WAKE_WINDOW_MSG_NAME) or 0)
    except Exception:  # noqa: BLE001
        return 0


def close_window_message_id() -> int:
    """返回跨进程通知关联 GUI 窗口立即优雅关闭的 Windows 自定义消息号。"""
    if os.name != "nt":
        return 0
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        u32.RegisterWindowMessageW.restype = wintypes.UINT
        return int(u32.RegisterWindowMessageW(CLOSE_WINDOW_MSG_NAME) or 0)
    except Exception:  # noqa: BLE001
        return 0


# ---- 原生现代文件/文件夹选择对话框（COM IFileOpenDialog / IFileSaveDialog） ----


_FILE_TYPE_RE = re.compile(r"^(.*?)\s*\(([^()]+)\)\s*$")


def _parse_file_type_specs(
    file_types: tuple[str, ...] | list[str],
) -> list[tuple[str, str]]:
    """把 ``("快照文件 (*.db;*.dbz)", "所有文件 (*.*)")`` 解析为 COMDLG_FILTERSPEC 对。"""
    specs: list[tuple[str, str]] = []
    for raw in file_types or ():
        text = str(raw or "").strip()
        if not text:
            continue
        m = _FILE_TYPE_RE.match(text)
        if m:
            label = m.group(1).strip() or text
            pat = m.group(2).strip().replace(" ", ";")
            pat = re.sub(r";+", ";", pat)
            specs.append((label, pat or "*.*"))
        else:
            specs.append((text, "*.*"))
    return specs


def _show_native_file_dialog(
    owner_hwnd: int,
    dialog_type: int,
    *,
    directory: str = "",
    allow_multiple: bool = False,
    save_filename: str = "",
    file_types: tuple[str, ...] | list[str] = (),
) -> tuple[str, ...] | None:
    """打开 Windows 现代 COM 文件/目录对话框（零 .NET / WinForms）。"""
    if os.name != "nt":
        return None
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    shell32.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_long

    hr_init = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    need_uninit = hr_init in (0, 1)
    dlg = ctypes.c_void_p()
    folder_item = ctypes.c_void_p()
    try:
        is_save = int(dialog_type) == int(FileDialog.SAVE)
        is_folder = int(dialog_type) == int(FileDialog.FOLDER)
        clsid = _CLSID_FILE_SAVE_DIALOG if is_save else _CLSID_FILE_OPEN_DIALOG
        iid = _IID_FILE_SAVE_DIALOG if is_save else _IID_FILE_OPEN_DIALOG
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid), None, _CLSCTX_INPROC_SERVER, ctypes.byref(iid), ctypes.byref(dlg)
        )
        if hr < 0 or not dlg.value:
            raise OSError(f"CoCreateInstance file dialog failed: 0x{hr & 0xFFFFFFFF:08X}")

        opts = wintypes.DWORD(0)
        _vcall(dlg, 10, ctypes.c_long, ctypes.POINTER(wintypes.DWORD))(dlg, ctypes.byref(opts))
        new_opts = int(opts.value) | _FOS_FORCEFILESYSTEM | _FOS_PATHMUSTEXIST
        if is_folder:
            new_opts |= _FOS_PICKFOLDERS
        elif is_save:
            new_opts |= _FOS_OVERWRITEPROMPT
        else:
            new_opts |= _FOS_FILEMUSTEXIST
            if allow_multiple:
                new_opts |= _FOS_ALLOWMULTISELECT
        _vcall(dlg, 9, ctypes.c_long, wintypes.DWORD)(dlg, wintypes.DWORD(new_opts))

        if directory and os.path.isdir(directory):
            hr_sh = shell32.SHCreateItemFromParsingName(
                os.path.abspath(directory),
                None,
                ctypes.byref(_IID_ISHELLITEM),
                ctypes.byref(folder_item),
            )
            if hr_sh >= 0 and folder_item.value:
                _vcall(dlg, 12, ctypes.c_long, ctypes.c_void_p)(dlg, folder_item)

        if not is_folder and file_types:
            specs = _parse_file_type_specs(file_types)
            if specs:
                arr = (_COMDLG_FILTERSPEC * len(specs))()
                for idx, (lbl, pat) in enumerate(specs):
                    arr[idx].pszName = lbl
                    arr[idx].pszSpec = pat
                _vcall(
                    dlg,
                    4,
                    ctypes.c_long,
                    wintypes.UINT,
                    ctypes.POINTER(_COMDLG_FILTERSPEC),
                )(dlg, len(specs), arr)
                _vcall(dlg, 5, ctypes.c_long, wintypes.UINT)(dlg, 1)

        if is_save and save_filename:
            _vcall(dlg, 15, ctypes.c_long, wintypes.LPCWSTR)(dlg, str(save_filename))

        hr_show = _vcall(dlg, 3, ctypes.c_long, wintypes.HWND)(
            dlg, wintypes.HWND(owner_hwnd) if owner_hwnd else None
        )
        if hr_show == -2147023673:  # HRESULT_FROM_WIN32(ERROR_CANCELLED)
            return None
        if hr_show < 0:
            raise OSError(f"IFileDialog::Show failed: 0x{hr_show & 0xFFFFFFFF:08X}")

        def _item_path(shell_item: ctypes.c_void_p) -> str:
            psz = ctypes.c_void_p()
            hr_dn = _vcall(
                shell_item, 5, ctypes.c_long, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
            )(shell_item, wintypes.DWORD(_SIGDN_FILESYSPATH), ctypes.byref(psz))
            if hr_dn < 0 or not psz.value:
                return ""
            try:
                return ctypes.wstring_at(psz.value)
            finally:
                ole32.CoTaskMemFree(psz)

        results: list[str] = []
        if not is_save and not is_folder and allow_multiple:
            arr_ptr = ctypes.c_void_p()
            hr_res = _vcall(dlg, 27, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                dlg, ctypes.byref(arr_ptr)
            )
            if hr_res >= 0 and arr_ptr.value:
                try:
                    cnt = wintypes.DWORD(0)
                    _vcall(arr_ptr, 7, ctypes.c_long, ctypes.POINTER(wintypes.DWORD))(
                        arr_ptr, ctypes.byref(cnt)
                    )
                    for i in range(int(cnt.value)):
                        it = ctypes.c_void_p()
                        hr_at = _vcall(
                            arr_ptr, 8, ctypes.c_long, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
                        )(arr_ptr, wintypes.DWORD(i), ctypes.byref(it))
                        if hr_at >= 0 and it.value:
                            try:
                                p = _item_path(it)
                                if p:
                                    results.append(p)
                            finally:
                                _com_release(it)
                finally:
                    _com_release(arr_ptr)
        else:
            it = ctypes.c_void_p()
            hr_res = _vcall(dlg, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                dlg, ctypes.byref(it)
            )
            if hr_res >= 0 and it.value:
                try:
                    p = _item_path(it)
                    if p:
                        results.append(p)
                finally:
                    _com_release(it)
        return tuple(results) if results else None
    finally:
        _com_release(folder_item)
        _com_release(dlg)
        if need_uninit:
            ole32.CoUninitialize()


# ---- 原生句柄兼容适配层（供 titlebar.py / wingeometry.py 使用） --------------


class _NativeHandleAdapter:
    """轻量窗口句柄适配器，提供 ``Handle`` 与跨线程派发，替代 WinForms Form。"""

    def __init__(self, win: "NativeWindow") -> None:
        self._win = win

    @property
    def Handle(self) -> int:  # noqa: N802
        return int(self._win.hwnd or 0)

    @property
    def InvokeRequired(self) -> bool:  # noqa: N802
        return threading.get_ident() != self._win._ui_thread_id

    def BeginInvoke(self, fn: Callable[[], Any]) -> None:  # noqa: N802
        self._win.run_on_ui(fn)


# ---- JS 桥接注入脚本 --------------------------------------------------------


def _build_bridge_script(method_names: list[str]) -> str:
    """生成注入到 WebView2 文档首帧前的 ``window.pywebview.api`` 桥接脚本。"""
    methods_json = json.dumps(method_names, ensure_ascii=True)
    return f"""(function(){{
  if (window.__wsmcNativeBridgeInstalled) return;
  window.__wsmcNativeBridgeInstalled = true;
  var pending = Object.create(null);
  var seq = 0;
  var api = {{}};
  var names = {methods_json};
  for (var i = 0; i < names.length; i++) {{
    (function(name){{
      api[name] = function(){{
        var args = Array.prototype.slice.call(arguments);
        return new Promise(function(resolve, reject){{
          var id = ++seq;
          pending[id] = [resolve, reject];
          try {{
            window.chrome.webview.postMessage(JSON.stringify({{id: id, method: name, args: args}}));
          }} catch (e) {{
            delete pending[id];
            reject(e);
          }}
        }});
      }};
    }})(names[i]);
  }}
  window.pywebview = {{
    api: api,
    _resolve: function(id, value){{
      var cb = pending[id];
      if (!cb) return;
      delete pending[id];
      cb[0](value);
    }},
    _reject: function(id, message){{
      var cb = pending[id];
      if (!cb) return;
      delete pending[id];
      cb[1](new Error(String(message || 'Bridge error')));
    }}
  }};
  function fireReady(){{
    if (window.__wsmcPywebviewReadyFired) return;
    window.__wsmcPywebviewReadyFired = true;
    try {{ window.dispatchEvent(new CustomEvent('pywebviewready')); }} catch (e) {{}}
  }}
  if (document.readyState === 'loading') {{
    document.addEventListener('DOMContentLoaded', fireReady, {{ once: true }});
  }} else {{
    setTimeout(fireReady, 0);
  }}
}})();"""


def _collect_js_api_methods(js_api: Any) -> list[str]:
    if js_api is None:
        return []
    names: list[str] = []
    for name in dir(js_api):
        if name.startswith("_"):
            continue
        try:
            attr = getattr(js_api, name)
        except Exception:  # noqa: BLE001
            continue
        if callable(attr):
            names.append(name)
    return names


# ---- 原生 Win32 + WebView2 窗口 ---------------------------------------------


class NativeWindow:
    """原生 Win32 顶层窗口 + 微软 WebView2 控件封装。"""

    def __init__(
        self,
        title: str = "WhoShitsOnMyC",
        url: str | None = None,
        *,
        html: str | None = None,
        js_api: Any = None,
        width: int = 1100,
        height: int = 720,
        x: int | None = None,
        y: int | None = None,
        min_size: tuple[int, int] = (820, 560),
        background_color: str = "#14161a",
        hidden: bool = True,
        shadow: bool = False,
        dark_titlebar: bool | None = None,
        custom_titlebar: bool = False,
    ) -> None:
        self.uid = uuid.uuid4().hex
        self.title = str(title or "WhoShitsOnMyC")
        self._initial_url: str | None = url
        self._initial_html: str | None = html
        self._js_api = js_api
        self._width = int(width or 1100)
        self._height = int(height or 720)
        self._x = x
        self._y = y
        self._min_size = (int(min_size[0]), int(min_size[1]))
        self.background_color = str(background_color or "#14161a")
        self._hidden = bool(hidden)
        self._shadow = bool(shadow)
        self._custom_titlebar = bool(custom_titlebar)
        self._is_maximized = False
        self._dark_titlebar = (
            (self.background_color.lower() != "#ffffff")
            if dark_titlebar is None
            else bool(dark_titlebar)
        )

        self.events = _WindowEvents()
        self.hwnd: int = 0
        self.native = _NativeHandleAdapter(self)

        self._ui_thread_id: int = 0
        self._dispatch_q: queue.SimpleQueue[Callable[[], Any]] = queue.SimpleQueue()
        self._u32: Any = None
        self._gdi32: Any = None
        self._ole32: Any = None
        self._k32: Any = None
        self._shell32: Any = None
        self._wake_msg: int = 0
        self._close_msg: int = 0
        self._backend_port: int = 0

        self._bg_brush: int = 0
        self._hicon_big: int = 0
        self._hicon_small: int = 0
        self._wndproc_ref: Any = None

        self._env_ptr: ctypes.c_void_p | None = None
        self._ctrl_ptr: ctypes.c_void_p | None = None
        self._ctrl2_ptr: ctypes.c_void_p | None = None
        self._wv_ptr: ctypes.c_void_p | None = None
        self._wv2_ptr: ctypes.c_void_p | None = None
        self._wv3_ptr: ctypes.c_void_p | None = None
        self._com_refs: list[_ComCallback] = []
        self._init_error: str = ""

        self._state_lock = threading.Lock()
        self._dialog_lock = threading.Lock()
        self._core_ready = False
        self._navigated = False
        self._pending_url: str | None = url
        self._pending_html: str | None = html
        self._destroyed = False
        self._was_minimized = False
        self._suspended_in_tray = False
        self._debug = False
        self._storage_path = ""
        self._private_mode = False
        self._skip_storage_cleanup = False
        self._browser_pid = 0
        self._dpi = 96

        self._bridge_pool = ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="wsmc-jsbridge"
        )
        self._js_method_set = set(_collect_js_api_methods(js_api))

    # ---- 线程安全派发 -------------------------------------------------------

    def run_on_ui(self, fn: Callable[[], Any]) -> None:
        if not callable(fn):
            return
        if self._destroyed:
            return
        if self._ui_thread_id and threading.get_ident() == self._ui_thread_id:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"native ui callback failed: {exc}")
            return
        self._dispatch_q.put(fn)
        hwnd = self.hwnd
        u32 = self._u32
        if hwnd and u32 is not None:
            try:
                u32.PostMessageW(wintypes.HWND(hwnd), _WM_APP_DISPATCH, 0, 0)
            except Exception:  # noqa: BLE001
                pass

    def _drain_dispatch(self) -> None:
        while True:
            try:
                fn = self._dispatch_q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"native ui queued callback failed: {exc}")

    # ---- 窗口公开方法（与 pywebview.Window 对齐） ---------------------------

    def set_backend_port(self, port: int) -> None:
        """登记当前窗口绑定的本地后端端口，用于跨进程唤醒与关闭消息的精确配对校验。"""
        with self._state_lock:
            self._backend_port = int(port or 0)

    def set_skip_storage_cleanup(self, skip: bool) -> None:
        """控制退出消息循环时是否跳过清理 WebView2 缓存目录（重启场景由新进程继续复用）。"""
        with self._state_lock:
            self._skip_storage_cleanup = bool(skip)

    def load_url(self, url: str) -> None:
        """设置或切换页面 URL（支持在 WebView2 尚未就绪前调用，就绪后自动导航）。"""
        target = str(url or "")
        if not target:
            return
        with self._state_lock:
            self._pending_url = target
            self._pending_html = None
            ready = self._core_ready
        if ready:
            self.run_on_ui(lambda: self._navigate_now(target))

    def show(self) -> None:
        def _do() -> None:
            if not self.hwnd or self._destroyed:
                return
            self._hidden = False
            self._u32.ShowWindow(wintypes.HWND(self.hwnd), _SW_SHOW)
            self._u32.UpdateWindow(wintypes.HWND(self.hwnd))
            if self._ctrl_ptr is not None:
                try:
                    _vcall(self._ctrl_ptr, 4, ctypes.c_long, wintypes.BOOL)(
                        self._ctrl_ptr, 1
                    )
                    self._sync_bounds()
                except Exception:  # noqa: BLE001
                    pass

        self.run_on_ui(_do)

    def set_custom_titlebar(self, enabled: bool) -> None:
        """动态切换自绘标题栏（新版 UI）与 Windows 原生标题栏（旧版 UI），严格幂等。"""
        val = bool(enabled)

        def _do() -> None:
            if self._destroyed:
                return
            if self._custom_titlebar == val:
                return
            self._custom_titlebar = val
            if not self.hwnd:
                return
            try:
                self._u32.SetWindowPos(
                    wintypes.HWND(self.hwnd),
                    None,
                    0,
                    0,
                    0,
                    0,
                    _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
                )
                if val:
                    self._u32.InvalidateRect(wintypes.HWND(self.hwnd), None, 1)
            except Exception:  # noqa: BLE001
                pass
            self._sync_bounds()

        self.run_on_ui(_do)

    def set_background_color(self, color: str) -> None:
        """更新窗口客户区背景画刷与 WebView2 默认底色（仅接受合法 HEX）。"""
        hex_c = str(color or "").strip()
        if not hex_c.startswith("#") or len(hex_c) not in (4, 7):
            return
        try:
            int(hex_c[1:], 16)
        except ValueError:
            return

        def _do() -> None:
            if self._destroyed or self._gdi32 is None:
                return
            try:
                r, g, b = _parse_hex_rgb(hex_c)
                new_brush = int(self._gdi32.CreateSolidBrush(r | (g << 8) | (b << 16)) or 0)
                if new_brush:
                    old_brush = self._bg_brush
                    self._bg_brush = new_brush
                    self.background_color = hex_c
                    if old_brush:
                        self._gdi32.DeleteObject(wintypes.HGDIOBJ(old_brush))
                    if self._ctrl2_ptr is not None:
                        try:
                            color_u32 = _rgb_to_wv2_color(hex_c, 255)
                            _vcall(self._ctrl2_ptr, 27, ctypes.c_long, ctypes.c_uint32)(
                                self._ctrl2_ptr, color_u32
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    if self.hwnd:
                        self._u32.InvalidateRect(wintypes.HWND(self.hwnd), None, 1)
            except Exception:  # noqa: BLE001
                pass

        self.run_on_ui(_do)

    def minimize(self) -> None:
        """最小化窗口。"""
        def _do() -> None:
            if self.hwnd and not self._destroyed:
                self._u32.ShowWindow(wintypes.HWND(self.hwnd), _SW_MINIMIZE)

        self.run_on_ui(_do)

    def toggle_maximize(self) -> None:
        """切换最大化与还原。"""
        def _do() -> None:
            if not self.hwnd or self._destroyed:
                return
            zoomed = bool(self._u32.IsZoomed(wintypes.HWND(self.hwnd)))
            self._u32.ShowWindow(
                wintypes.HWND(self.hwnd),
                _SW_RESTORE if zoomed else _SW_MAXIMIZE,
            )

        self.run_on_ui(_do)

    def is_maximized(self) -> bool:
        """查询当前窗口是否处于最大化状态（线程安全读状态位）。"""
        with self._state_lock:
            return bool(self._is_maximized)

    def start_drag(self) -> None:
        """由自绘标题栏按下触发原生窗口拖拽（校验左键态并用 PostMessage 避免阻塞）。"""
        def _do() -> None:
            if not self.hwnd or self._destroyed:
                return
            try:
                primary_vk = _VK_RBUTTON if self._u32.GetSystemMetrics(_SM_SWAPBUTTON) else _VK_LBUTTON
                if not (self._u32.GetAsyncKeyState(primary_vk) & 0x8000):
                    return
                pt = _POINT()
                lparam = 0
                if self._u32.GetCursorPos(ctypes.byref(pt)):
                    lparam = (pt.x & 0xFFFF) | ((pt.y & 0xFFFF) << 16)
                self._u32.ReleaseCapture()
                self._u32.PostMessageW(
                    wintypes.HWND(self.hwnd),
                    _WM_NCLBUTTONDOWN,
                    _HTCAPTION,
                    lparam,
                )
            except Exception:  # noqa: BLE001
                pass

        self.run_on_ui(_do)

    def request_close(self) -> None:
        """发送标准 WM_CLOSE，走完整的关闭行为选择与托盘拦截流程。"""
        def _do() -> None:
            if self.hwnd and not self._destroyed:
                self._u32.PostMessageW(wintypes.HWND(self.hwnd), _WM_CLOSE, 0, 0)

        self.run_on_ui(_do)

    def hide(self) -> None:
        def _do() -> None:
            if not self.hwnd or self._destroyed:
                return
            self._hidden = True
            self._u32.ShowWindow(wintypes.HWND(self.hwnd), _SW_HIDE)
            if self._ctrl_ptr is not None:
                try:
                    _vcall(self._ctrl_ptr, 4, ctypes.c_long, wintypes.BOOL)(
                        self._ctrl_ptr, 0
                    )
                except Exception:  # noqa: BLE001
                    pass

        self.run_on_ui(_do)

    def suspend_to_tray(self) -> None:
        """隐藏主窗口并调用 WebView2 原生 TrySuspend 休眠内核，托盘再次点开可秒开。"""
        def _do() -> None:
            if not self.hwnd or self._destroyed:
                return
            self._suspended_in_tray = True
            self._hidden = True
            self._u32.ShowWindow(wintypes.HWND(self.hwnd), _SW_HIDE)
            if self._ctrl_ptr is not None:
                try:
                    _vcall(self._ctrl_ptr, 4, ctypes.c_long, wintypes.BOOL)(
                        self._ctrl_ptr, 0
                    )
                except Exception:  # noqa: BLE001
                    pass
            if self._wv3_ptr is not None:
                try:
                    proto = ctypes.WINFUNCTYPE(
                        ctypes.c_long, ctypes.c_void_p, ctypes.c_long, wintypes.BOOL
                    )

                    cb_box: list[_ComCallback] = []

                    def _on_suspended(hr: int, is_ok: int) -> int:
                        applog.debug(
                            f"webview2 TrySuspend completed | hr={hr} ok={bool(is_ok)}"
                        )
                        self._trim_working_set()
                        if cb_box:
                            done_cb = cb_box[0]
                            done_cb.release_py_ref()
                            try:
                                self._com_refs.remove(done_cb)
                            except ValueError:
                                pass
                        return 0

                    cb = _ComCallback(proto, _on_suspended)
                    cb_box.append(cb)
                    self._com_refs.append(cb)
                    hr_sus = _vcall(self._wv3_ptr, 68, ctypes.c_long, ctypes.c_void_p)(
                        self._wv3_ptr, cb.ptr
                    )
                    if hr_sus < 0:
                        cb.release_py_ref()
                        try:
                            self._com_refs.remove(cb)
                        except ValueError:
                            pass
                        self._trim_working_set()
                except Exception as exc:  # noqa: BLE001
                    applog.warn(f"webview2 TrySuspend failed: {exc}")
                    self._trim_working_set()
            else:
                self._trim_working_set()

        self.run_on_ui(_do)

    def resume_from_tray(self, *, topmost_nudge: bool = True) -> None:
        """激活主窗口；若处于托盘休眠态则同步调用 WebView2 Resume 并触发 resumed 事件。"""
        def _do() -> None:
            if not self.hwnd or self._destroyed:
                return
            was_suspended = self._suspended_in_tray
            self._suspended_in_tray = False
            self._hidden = False
            if was_suspended:
                if self._wv3_ptr is not None:
                    try:
                        _vcall(self._wv3_ptr, 69, ctypes.c_long)(self._wv3_ptr)  # Resume()
                    except Exception as exc:  # noqa: BLE001
                        applog.warn(f"webview2 Resume failed: {exc}")
                if self._ctrl_ptr is not None:
                    try:
                        _vcall(self._ctrl_ptr, 4, ctypes.c_long, wintypes.BOOL)(
                            self._ctrl_ptr, 1
                        )
                    except Exception:  # noqa: BLE001
                        pass
            hw = wintypes.HWND(self.hwnd)
            if self._u32.IsIconic(hw):
                self._u32.ShowWindow(hw, _SW_RESTORE)
            elif was_suspended or topmost_nudge:
                self._u32.ShowWindow(hw, _SW_SHOW)
            if was_suspended:
                self._sync_bounds()
            if topmost_nudge:
                self._u32.SetWindowPos(
                    hw, wintypes.HWND(-1), 0, 0, 0, 0, _SWP_NOSIZE | _SWP_NOMOVE
                )
                self._u32.SetWindowPos(
                    hw, wintypes.HWND(-2), 0, 0, 0, 0, _SWP_NOSIZE | _SWP_NOMOVE
                )
                self._u32.BringWindowToTop(hw)
            self._u32.SetForegroundWindow(hw)
            self._u32.UpdateWindow(hw)
            if was_suspended:
                self.events.resumed.fire()

        self.run_on_ui(_do)

    @property
    def is_suspended_in_tray(self) -> bool:
        return bool(self._suspended_in_tray)

    def destroy(self) -> None:
        def _do() -> None:
            if self._destroyed:
                return
            self._destroyed = True
            if self.hwnd:
                try:
                    self._u32.DestroyWindow(wintypes.HWND(self.hwnd))
                except Exception:  # noqa: BLE001
                    pass

        self.run_on_ui(_do)

    def set_title(self, title: str) -> None:
        self.title = str(title or "")

        def _do() -> None:
            if self.hwnd and not self._destroyed:
                self._u32.SetWindowTextW(wintypes.HWND(self.hwnd), self.title)

        self.run_on_ui(_do)

    def resize(self, width: int, height: int) -> None:
        w_log = max(self._min_size[0], int(width))
        h_log = max(self._min_size[1], int(height))

        def _do() -> None:
            if not self.hwnd or self._destroyed:
                return
            scale = self._dpi / 96.0
            pw = max(1, int(round(w_log * scale)))
            ph = max(1, int(round(h_log * scale)))
            self._u32.SetWindowPos(
                wintypes.HWND(self.hwnd),
                None,
                0,
                0,
                pw,
                ph,
                _SWP_NOMOVE | _SWP_NOZORDER | _SWP_NOACTIVATE,
            )

        self.run_on_ui(_do)

    def evaluate_js(self, script: str) -> None:
        code = str(script or "")
        if not code:
            return

        def _do() -> None:
            if self._wv_ptr is None or self._destroyed:
                return
            try:
                _vcall(
                    self._wv_ptr, 29, ctypes.c_long, wintypes.LPCWSTR, ctypes.c_void_p
                )(self._wv_ptr, code, None)
            except Exception as exc:  # noqa: BLE001
                applog.debug(f"native ExecuteScript failed: {exc}")

        self.run_on_ui(_do)

    def open_devtools(self) -> bool:
        if self._destroyed:
            return False

        def _do() -> None:
            if self._wv_ptr is None or self._destroyed:
                return
            try:
                self._apply_webview_settings(debug=True)
                _vcall(self._wv_ptr, 51, ctypes.c_long)(self._wv_ptr)  # OpenDevToolsWindow
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"native OpenDevToolsWindow failed: {exc}")

        self.run_on_ui(_do)
        return True

    def create_file_dialog(
        self,
        dialog_type: int = FileDialog.OPEN,
        directory: str = "",
        allow_multiple: bool = False,
        save_filename: str = "",
        file_types: tuple[str, ...] | list[str] = (),
    ) -> tuple[str, ...] | None:
        """在主 UI 线程同线程弹出原生现代文件/目录选择对话框，防止跨线程模态死锁与重入。"""
        if self._destroyed:
            return None
        if not self._dialog_lock.acquire(blocking=False):
            applog.debug("native file dialog already open; ignoring duplicate call")
            return None
        try:
            if not self.hwnd or not self._ui_thread_id or threading.get_ident() == self._ui_thread_id:
                return _show_native_file_dialog(
                    int(self.hwnd or 0) if threading.get_ident() == self._ui_thread_id else 0,
                    int(dialog_type),
                    directory=directory,
                    allow_multiple=bool(allow_multiple),
                    save_filename=save_filename,
                    file_types=file_types,
                )

            done = threading.Event()
            box: dict[str, Any] = {"result": None, "err": None}

            def _run_on_owner_thread() -> None:
                try:
                    if not self._destroyed and self.hwnd:
                        box["result"] = _show_native_file_dialog(
                            int(self.hwnd),
                            int(dialog_type),
                            directory=directory,
                            allow_multiple=bool(allow_multiple),
                            save_filename=save_filename,
                            file_types=file_types,
                        )
                except BaseException as exc:  # noqa: BLE001
                    box["err"] = exc
                finally:
                    done.set()

            self.run_on_ui(_run_on_owner_thread)
            while not done.wait(0.2):
                if self._destroyed:
                    return None
            if box["err"] is not None:
                raise box["err"]
            return box["result"]
        finally:
            self._dialog_lock.release()

    # ---- 内部 Win32 & WebView2 生命周期 ------------------------------------

    def _trim_working_set(self) -> None:
        try:
            k32 = self._k32
            if k32 is None:
                return
            hproc = k32.GetCurrentProcess()
            k32.SetProcessWorkingSetSize(
                hproc, ctypes.c_size_t(-1), ctypes.c_size_t(-1)
            )
        except Exception:  # noqa: BLE001
            pass

    def _init_win32_libs(self) -> None:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        u32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        u32.RegisterClassExW.restype = wintypes.ATOM
        u32.CreateWindowExW.argtypes = [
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
            ctypes.c_void_p,
        ]
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        u32.DefWindowProcW.restype = ctypes.c_ssize_t
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.UpdateWindow.argtypes = [wintypes.HWND]
        u32.UpdateWindow.restype = wintypes.BOOL
        u32.DestroyWindow.argtypes = [wintypes.HWND]
        u32.DestroyWindow.restype = wintypes.BOOL
        u32.PostQuitMessage.argtypes = [ctypes.c_int]
        u32.PostQuitMessage.restype = None
        u32.GetMessageW.argtypes = [
            ctypes.POINTER(_MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        u32.GetMessageW.restype = wintypes.BOOL
        u32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
        u32.TranslateMessage.restype = wintypes.BOOL
        u32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
        u32.DispatchMessageW.restype = ctypes.c_ssize_t
        u32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        u32.PostMessageW.restype = wintypes.BOOL
        u32.SendMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        u32.SendMessageW.restype = ctypes.c_ssize_t
        u32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
        u32.GetClientRect.restype = wintypes.BOOL
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
        u32.GetWindowRect.restype = wintypes.BOOL
        u32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        u32.SetWindowTextW.restype = wintypes.BOOL
        u32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.IsZoomed.argtypes = [wintypes.HWND]
        u32.IsZoomed.restype = wintypes.BOOL
        u32.ReleaseCapture.argtypes = []
        u32.ReleaseCapture.restype = wintypes.BOOL
        u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u32.GetAsyncKeyState.restype = ctypes.c_short
        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.GetSystemMetrics.restype = ctypes.c_int
        u32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        u32.GetCursorPos.restype = wintypes.BOOL
        u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u32.MonitorFromWindow.restype = wintypes.HANDLE
        u32.MonitorFromRect.argtypes = [ctypes.POINTER(_RECT), wintypes.DWORD]
        u32.MonitorFromRect.restype = wintypes.HANDLE
        u32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
        u32.GetMonitorInfoW.restype = wintypes.BOOL
        u32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT), wintypes.BOOL]
        u32.InvalidateRect.restype = wintypes.BOOL
        u32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        u32.UnregisterClassW.restype = wintypes.BOOL
        u32.BringWindowToTop.argtypes = [wintypes.HWND]
        u32.BringWindowToTop.restype = wintypes.BOOL
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL
        u32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        u32.LoadCursorW.restype = wintypes.HANDLE
        u32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        u32.LoadImageW.restype = wintypes.HANDLE
        u32.DestroyIcon.argtypes = [wintypes.HICON]
        u32.DestroyIcon.restype = wintypes.BOOL
        u32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(_RECT), wintypes.HBRUSH]
        u32.FillRect.restype = ctypes.c_int
        u32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        u32.RegisterWindowMessageW.restype = wintypes.UINT

        gdi32.CreateSolidBrush.argtypes = [wintypes.DWORD]
        gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL

        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k32.GetModuleHandleW.restype = wintypes.HMODULE
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetProcessWorkingSetSize.argtypes = [
            wintypes.HANDLE,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        k32.SetProcessWorkingSetSize.restype = wintypes.BOOL
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        self._u32 = u32
        self._gdi32 = gdi32
        self._ole32 = ole32
        self._k32 = k32
        shell32 = None
        try:
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            shell32.SHAppBarMessage.argtypes = [
                wintypes.DWORD,
                ctypes.POINTER(_APPBARDATA),
            ]
            shell32.SHAppBarMessage.restype = ctypes.c_size_t
        except Exception:  # noqa: BLE001
            shell32 = None
        self._shell32 = shell32
        self._wake_msg = int(u32.RegisterWindowMessageW(WAKE_WINDOW_MSG_NAME) or 0)
        self._close_msg = int(u32.RegisterWindowMessageW(CLOSE_WINDOW_MSG_NAME) or 0)

    def _apply_initial_dwm_dark(self) -> None:
        if not self.hwnd:
            return
        try:
            dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
            dwm.DwmSetWindowAttribute.argtypes = [
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            dwm.DwmSetWindowAttribute.restype = ctypes.c_long
            val = ctypes.c_int(1 if self._dark_titlebar else 0)
            for attr in (20, 19):
                dwm.DwmSetWindowAttribute(
                    wintypes.HWND(self.hwnd), attr, ctypes.byref(val), ctypes.sizeof(val)
                )
        except Exception:  # noqa: BLE001
            pass

    def _apply_window_icon(self, icon_path: str) -> None:
        if not self.hwnd or not icon_path or not os.path.isfile(icon_path):
            return
        try:
            from core.win_env import get_metric_for_dpi

            cx_big = get_metric_for_dpi(11, self._dpi, fallback=32, user32=self._u32)
            cy_big = get_metric_for_dpi(12, self._dpi, fallback=32, user32=self._u32)
            cx_sm = get_metric_for_dpi(49, self._dpi, fallback=16, user32=self._u32)
            cy_sm = get_metric_for_dpi(50, self._dpi, fallback=16, user32=self._u32)
            h_big = self._u32.LoadImageW(
                None, icon_path, _IMAGE_ICON, cx_big, cy_big, _LR_LOADFROMFILE
            )
            h_sm = self._u32.LoadImageW(
                None, icon_path, _IMAGE_ICON, cx_sm, cy_sm, _LR_LOADFROMFILE
            )
            if h_big:
                self._hicon_big = int(h_big)
                self._u32.SendMessageW(wintypes.HWND(self.hwnd), _WM_SETICON, _ICON_BIG, h_big)
            if h_sm:
                self._hicon_small = int(h_sm)
                self._u32.SendMessageW(wintypes.HWND(self.hwnd), _WM_SETICON, _ICON_SMALL, h_sm)
        except Exception:  # noqa: BLE001
            pass

    def _resize_border_pad(self) -> int:
        """非最大化自绘无边框时留给父窗口命中 WM_NCHITTEST 缩放热区的最小物理边距。

        WebView2 子窗口若覆盖 100% 客户区会拦截边缘鼠标消息，使父窗口无法命中
        四边/四角拖拽缩放；此处将边距克制地收窄到 2px（高 DPI 下至多 3px），配合
        与网页底色同步的客户区画刷，在保证拖拽缩放可用的同时实现视觉无缝。
        """
        scale = max(1.0, self._dpi / 96.0)
        return min(3, max(2, int(round(2 * scale))))

    def _sync_bounds(self) -> None:
        if not self.hwnd or self._ctrl_ptr is None or self._destroyed:
            return
        rc = _RECT()
        if self._u32.GetClientRect(wintypes.HWND(self.hwnd), ctypes.byref(rc)):
            if self._custom_titlebar:
                try:
                    zoomed = bool(self._u32.IsZoomed(wintypes.HWND(self.hwnd)))
                except Exception:  # noqa: BLE001
                    zoomed = False
                if not zoomed:
                    pad = self._resize_border_pad()
                    if rc.right - rc.left > pad * 2 + 100 and rc.bottom - rc.top > pad * 2 + 100:
                        rc.left += pad
                        rc.top += pad
                        rc.right -= pad
                        rc.bottom -= pad
            try:
                _vcall(self._ctrl_ptr, 6, ctypes.c_long, _RECT)(self._ctrl_ptr, rc)
            except Exception:  # noqa: BLE001
                pass

    def _apply_webview_settings(self, *, debug: bool) -> None:
        if self._wv_ptr is None:
            return
        settings_ptr = ctypes.c_void_p()
        hr = _vcall(self._wv_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
            self._wv_ptr, ctypes.byref(settings_ptr)
        )
        if hr < 0 or not settings_ptr.value:
            return
        s3_ptr = None
        s5_ptr = None
        try:
            _vcall(settings_ptr, 4, ctypes.c_long, wintypes.BOOL)(settings_ptr, 1)  # IsScriptEnabled
            _vcall(settings_ptr, 6, ctypes.c_long, wintypes.BOOL)(settings_ptr, 1)  # IsWebMessageEnabled
            _vcall(settings_ptr, 10, ctypes.c_long, wintypes.BOOL)(settings_ptr, 0)  # IsStatusBarEnabled
            _vcall(settings_ptr, 12, ctypes.c_long, wintypes.BOOL)(
                settings_ptr, 1 if debug else 0
            )  # AreDevToolsEnabled
            _vcall(settings_ptr, 14, ctypes.c_long, wintypes.BOOL)(
                settings_ptr, 1 if debug else 0
            )  # AreDefaultContextMenusEnabled
            # 桌面应用禁用网页缩放（避免 Ctrl+滚轮多选/触控板捏合误触发缩放与字虚）
            _vcall(settings_ptr, 18, ctypes.c_long, wintypes.BOOL)(
                settings_ptr, 0
            )  # IsZoomControlEnabled
            s3_ptr = _com_qi(settings_ptr, _IID_ICOREWEBVIEW2_SETTINGS3)
            if s3_ptr is not None:
                _vcall(s3_ptr, 24, ctypes.c_long, wintypes.BOOL)(
                    s3_ptr, 1 if debug else 0
                )  # AreBrowserAcceleratorKeysEnabled
            s5_ptr = _com_qi(settings_ptr, _IID_ICOREWEBVIEW2_SETTINGS5)
            if s5_ptr is not None:
                _vcall(s5_ptr, 30, ctypes.c_long, wintypes.BOOL)(
                    s5_ptr, 0
                )  # IsPinchZoomEnabled
            if self._ctrl_ptr is not None:
                _vcall(self._ctrl_ptr, 8, ctypes.c_long, ctypes.c_double)(
                    self._ctrl_ptr, 1.0
                )  # put_ZoomFactor
        except Exception:  # noqa: BLE001
            pass
        finally:
            _com_release(s5_ptr)
            _com_release(s3_ptr)
            _com_release(settings_ptr)

    def _navigate_now(self, url: str) -> None:
        if self._wv_ptr is None or self._destroyed:
            return
        with self._state_lock:
            self._navigated = True
        try:
            _vcall(self._wv_ptr, 5, ctypes.c_long, wintypes.LPCWSTR)(self._wv_ptr, url)
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"native webview Navigate failed: {exc}")

    def _navigate_html_now(self, html: str) -> None:
        if self._wv_ptr is None or self._destroyed:
            return
        with self._state_lock:
            self._navigated = True
        try:
            _vcall(self._wv_ptr, 6, ctypes.c_long, wintypes.LPCWSTR)(self._wv_ptr, html)
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"native webview NavigateToString failed: {exc}")

    def _handle_web_message(self, raw_json: str) -> None:
        if not raw_json or self._js_api is None:
            return
        try:
            # postMessage(JSON.stringify(...)) 经 get_webMessageAsJson 会拿到 JSON 字符串字面量
            msg = json.loads(raw_json)
            if isinstance(msg, str):
                msg = json.loads(msg)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        call_id = msg.get("id")
        method = str(msg.get("method") or "")
        args = msg.get("args")
        if not isinstance(args, list):
            args = []
        if not method or method.startswith("_") or method not in self._js_method_set:
            self._reply_js_bridge(call_id, ok=False, payload=f"Method unavailable: {method}")
            return

        def _invoke() -> None:
            try:
                fn = getattr(self._js_api, method)
                res = fn(*args)
                self._reply_js_bridge(call_id, ok=True, payload=res)
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"js bridge call {method} failed: {exc}")
                self._reply_js_bridge(call_id, ok=False, payload=str(exc))

        try:
            self._bridge_pool.submit(_invoke)
        except RuntimeError:
            pass

    def _reply_js_bridge(self, call_id: Any, *, ok: bool, payload: Any) -> None:
        if self._destroyed or call_id is None:
            return
        try:
            cid = int(call_id)
        except (TypeError, ValueError):
            return
        if ok:
            encoded = json.dumps(payload, ensure_ascii=False, default=str)
            js = f"window.pywebview&&window.pywebview._resolve({cid},{encoded});"
        else:
            encoded = json.dumps(str(payload or "Bridge error"), ensure_ascii=False)
            js = f"window.pywebview&&window.pywebview._reject({cid},{encoded});"
        self.evaluate_js(js)

    def _start_webview2(self) -> None:
        """异步初始化 WebView2 环境与控制器（不阻塞 Win32 消息循环）。"""
        dll_path = _find_webview2_loader_dll()
        try:
            loader = ctypes.WinDLL(dll_path)
        except OSError as exc:
            raise RuntimeError(
                f"Failed to load WebView2Loader.dll ({dll_path}): {exc}"
            ) from exc
        loader.CreateCoreWebView2EnvironmentWithOptions.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        loader.CreateCoreWebView2EnvironmentWithOptions.restype = ctypes.c_long

        browser_folder = os.environ.get("WEBVIEW2_BROWSER_EXECUTABLE_FOLDER") or None
        user_data_folder = self._storage_path or None

        env_proto = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p
        )
        ctrl_proto = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p
        )
        evt_proto = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
        )

        def _fail_init(reason: str) -> None:
            applog.warn(reason)
            if not self._init_error:
                self._init_error = reason
            if not self._destroyed:
                self.destroy()

        def _on_controller_created(hr: int, ctrl_raw: int) -> int:
            if hr < 0 or not ctrl_raw:
                _fail_init(f"CreateCoreWebView2Controller failed | hr=0x{hr & 0xFFFFFFFF:08X}")
                return 0
            if self._destroyed:
                return 0
            # AddRef 保留长生命周期引用
            _vcall(ctrl_raw, 1, wintypes.ULONG)(ctrl_raw)
            self._ctrl_ptr = ctypes.c_void_p(ctrl_raw)

            # 设置默认底色，彻底防止暗色模式首帧闪白
            ctrl2 = _com_qi(ctrl_raw, _IID_ICOREWEBVIEW2_CONTROLLER2)
            if ctrl2 is not None:
                self._ctrl2_ptr = ctrl2
                try:
                    color_u32 = _rgb_to_wv2_color(self.background_color, 255)
                    _vcall(ctrl2, 27, ctypes.c_long, ctypes.c_uint32)(ctrl2, color_u32)
                except Exception:  # noqa: BLE001
                    pass

            self._sync_bounds()
            try:
                _vcall(ctrl_raw, 4, ctypes.c_long, wintypes.BOOL)(
                    ctrl_raw, 0 if self._hidden else 1
                )
            except Exception:  # noqa: BLE001
                pass

            wv_ptr = ctypes.c_void_p()
            hr_wv = _vcall(ctrl_raw, 25, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                ctrl_raw, ctypes.byref(wv_ptr)
            )
            if hr_wv < 0 or not wv_ptr.value:
                _fail_init(f"get_CoreWebView2 failed | hr=0x{hr_wv & 0xFFFFFFFF:08X}")
                return 0
            self._wv_ptr = wv_ptr
            self._wv2_ptr = _com_qi(wv_ptr, _IID_ICOREWEBVIEW2_2)
            self._wv3_ptr = _com_qi(wv_ptr, _IID_ICOREWEBVIEW2_3)

            # 记录浏览器子进程 PID，退出清理缓存目录时可短暂等待其释放文件锁
            try:
                bpid = wintypes.UINT(0)
                if _vcall(wv_ptr, 37, ctypes.c_long, ctypes.POINTER(wintypes.UINT))(
                    wv_ptr, ctypes.byref(bpid)
                ) >= 0:
                    self._browser_pid = int(bpid.value)
            except Exception:  # noqa: BLE001
                pass

            self._apply_webview_settings(debug=self._debug)

            # 1) 注入 JS 桥接脚本（任何页面脚本执行之前就绪）
            bridge_js = _build_bridge_script(sorted(self._js_method_set))
            try:
                _vcall(
                    wv_ptr, 27, ctypes.c_long, wintypes.LPCWSTR, ctypes.c_void_p
                )(wv_ptr, bridge_js, None)
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"AddScriptToExecuteOnDocumentCreated failed: {exc}")

            # 2) 注册 WebMessageReceived（前端调用 window.pywebview.api.*）
            def _on_web_msg(_sender: int, args_raw: int) -> int:
                if not args_raw or self._destroyed:
                    return 0
                psz = ctypes.c_void_p()
                hr_m = _vcall(
                    args_raw, 4, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)
                )(args_raw, ctypes.byref(psz))
                if hr_m >= 0 and psz.value:
                    try:
                        raw = ctypes.wstring_at(psz.value)
                    finally:
                        self._ole32.CoTaskMemFree(psz)
                    self._handle_web_message(raw)
                return 0

            msg_cb = _ComCallback(evt_proto, _on_web_msg)
            self._com_refs.append(msg_cb)
            tok = ctypes.c_int64(0)
            _vcall(
                wv_ptr, 34, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int64)
            )(wv_ptr, msg_cb.ptr, ctypes.byref(tok))

            # 3) 拦截意外新窗口弹出（target=_blank 等）
            def _on_new_window(_sender: int, args_raw: int) -> int:
                if args_raw:
                    try:
                        _vcall(args_raw, 6, ctypes.c_long, wintypes.BOOL)(args_raw, 1)
                    except Exception:  # noqa: BLE001
                        pass
                return 0

            nw_cb = _ComCallback(evt_proto, _on_new_window)
            self._com_refs.append(nw_cb)
            tok_nw = ctypes.c_int64(0)
            _vcall(
                wv_ptr, 44, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int64)
            )(wv_ptr, nw_cb.ptr, ctypes.byref(tok_nw))

            # 4) 监听 DOMContentLoaded 与 NavigationCompleted 触发 loaded
            loaded_fired = {"done": False}

            def _emit_loaded() -> None:
                if loaded_fired["done"] or self._destroyed:
                    return
                loaded_fired["done"] = True
                self.events.loaded.fire()

            if self._wv2_ptr is not None:
                def _on_dom_loaded(_sender: int, _args_raw: int) -> int:
                    _emit_loaded()
                    return 0

                dom_cb = _ComCallback(evt_proto, _on_dom_loaded)
                self._com_refs.append(dom_cb)
                tok_dom = ctypes.c_int64(0)
                _vcall(
                    self._wv2_ptr,
                    64,
                    ctypes.c_long,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_int64),
                )(self._wv2_ptr, dom_cb.ptr, ctypes.byref(tok_dom))

            def _on_nav_done(_sender: int, _args_raw: int) -> int:
                _emit_loaded()
                return 0

            nav_cb = _ComCallback(evt_proto, _on_nav_done)
            self._com_refs.append(nav_cb)
            tok_nav = ctypes.c_int64(0)
            _vcall(
                wv_ptr, 15, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int64)
            )(wv_ptr, nav_cb.ptr, ctypes.byref(tok_nav))

            # 5) 标记内核就绪并触发已到达的 URL/HTML 导航
            with self._state_lock:
                self._core_ready = True
                url_now = self._pending_url
                html_now = self._pending_html
            self.events.shown.fire()
            if url_now:
                self._navigate_now(url_now)
            elif html_now is not None:
                self._navigate_html_now(html_now)
            return 0

        def _on_env_created(hr: int, env_raw: int) -> int:
            if hr < 0 or not env_raw:
                _fail_init(
                    f"CreateCoreWebView2EnvironmentWithOptions failed | hr=0x{hr & 0xFFFFFFFF:08X}"
                )
                return 0
            if self._destroyed:
                return 0
            _vcall(env_raw, 1, wintypes.ULONG)(env_raw)
            self._env_ptr = ctypes.c_void_p(env_raw)
            ctrl_cb = _ComCallback(ctrl_proto, _on_controller_created)
            self._com_refs.append(ctrl_cb)

            # 隐私模式透传：优先通过 ICoreWebView2Environment10 启用 IsInPrivateModeEnabled，
            # 较老运行时不支持该接口时平滑回落到 CreateCoreWebView2Controller。
            hr2 = -1
            if self._private_mode:
                env10 = _com_qi(env_raw, _IID_ICOREWEBVIEW2_ENVIRONMENT10)
                if env10 is not None:
                    opts_ptr = ctypes.c_void_p()
                    try:
                        # ICoreWebView2Environment10:
                        # slot 20 = CreateCoreWebView2ControllerOptions (Env4 含 GetAutomationProviderForWindow 占 slot 11)
                        # slot 21 = CreateCoreWebView2ControllerWithOptions
                        hr_opt = _vcall(
                            env10, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)
                        )(env10, ctypes.byref(opts_ptr))
                        if hr_opt >= 0 and opts_ptr.value:
                            _vcall(opts_ptr, 6, ctypes.c_long, wintypes.BOOL)(opts_ptr, 1)
                            hr2 = _vcall(
                                env10,
                                21,
                                ctypes.c_long,
                                wintypes.HWND,
                                ctypes.c_void_p,
                                ctypes.c_void_p,
                            )(env10, wintypes.HWND(self.hwnd), opts_ptr, ctrl_cb.ptr)
                    except Exception:  # noqa: BLE001
                        hr2 = -1
                    finally:
                        _com_release(opts_ptr)
                        _com_release(env10)
            if hr2 < 0:
                hr2 = _vcall(
                    env_raw, 3, ctypes.c_long, wintypes.HWND, ctypes.c_void_p
                )(env_raw, wintypes.HWND(self.hwnd), ctrl_cb.ptr)
            if hr2 < 0:
                _fail_init(
                    f"CreateCoreWebView2Controller call failed | hr=0x{hr2 & 0xFFFFFFFF:08X}"
                )
            return 0

        env_cb = _ComCallback(env_proto, _on_env_created)
        self._com_refs.append(env_cb)
        hr_call = loader.CreateCoreWebView2EnvironmentWithOptions(
            browser_folder,
            user_data_folder,
            None,
            env_cb.ptr,
        )
        if hr_call < 0:
            raise RuntimeError(
                f"CreateCoreWebView2EnvironmentWithOptions failed: 0x{hr_call & 0xFFFFFFFF:08X}"
            )

    def _cleanup_com(self) -> None:
        if self._ctrl_ptr is not None:
            try:
                _vcall(self._ctrl_ptr, 24, ctypes.c_long)(self._ctrl_ptr)  # Close()
            except Exception:  # noqa: BLE001
                pass
        for attr in (
            "_wv3_ptr",
            "_wv2_ptr",
            "_wv_ptr",
            "_ctrl2_ptr",
            "_ctrl_ptr",
            "_env_ptr",
        ):
            ptr = getattr(self, attr, None)
            setattr(self, attr, None)
            _com_release(ptr)

    def _release_com_callbacks(self) -> None:
        """在 COM 套间彻底退出后释放 Python 侧回调初始引用，杜绝在途回调悬空访问。"""
        refs = list(self._com_refs)
        self._com_refs.clear()
        for cb in refs:
            try:
                cb.release_py_ref()
            except Exception:  # noqa: BLE001
                pass

    def _wait_browser_exit_for_cleanup(self, timeout_ms: int = 2000) -> None:
        pid = self._browser_pid
        if not pid or self._k32 is None:
            return
        try:
            SYNCHRONIZE = 0x00100000
            h = self._k32.OpenProcess(SYNCHRONIZE, False, pid)
            if h:
                try:
                    self._k32.WaitForSingleObject(h, int(timeout_ms))
                finally:
                    self._k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            pass

    def _handle_wake_msg(self, wparam: int, lparam: int) -> int:
        if self._destroyed:
            return 0
        req_port = int(lparam or 0)
        if req_port > 0 and self._backend_port > 0 and req_port != self._backend_port:
            return 0
        self.resume_from_tray(topmost_nudge=bool(wparam & 1))
        return 1

    def _handle_close_msg(self, hwnd: int, wparam: int) -> int:
        req_port = int(wparam or 0)
        if req_port > 0 and self._backend_port > 0 and req_port != self._backend_port:
            return 0
        res = self.events.force_close.fire()
        if any(r is False for r in res):
            return 0
        self._destroyed = True
        self._u32.DestroyWindow(wintypes.HWND(hwnd))
        return 1

    def _adjust_autohide_taskbar_edge(
        self,
        params: _NCCALCSIZE_PARAMS,
        hmon: int,
        work: _RECT,
        mon: _RECT,
    ) -> None:
        """仅在当前显示器存在自动隐藏任务栏时，给对应停靠边留 1px 唤出热区。"""
        shell32 = self._shell32
        if shell32 is None:
            return
        if (
            work.left != mon.left
            or work.top != mon.top
            or work.right != mon.right
            or work.bottom != mon.bottom
        ):
            return
        try:
            abd = _APPBARDATA()
            abd.cbSize = ctypes.sizeof(_APPBARDATA)
            state_bits = shell32.SHAppBarMessage(_ABM_GETSTATE, ctypes.byref(abd))
            if not (state_bits & _ABS_AUTOHIDE):
                return
            if not shell32.SHAppBarMessage(_ABM_GETTASKBARPOS, ctypes.byref(abd)):
                return
            tb_mon = self._u32.MonitorFromRect(
                ctypes.byref(abd.rc), _MONITOR_DEFAULTTONEAREST
            )
            if tb_mon != hmon:
                return
            if abd.uEdge == _ABE_BOTTOM:
                params.rgrc[0].bottom -= 1
            elif abd.uEdge == _ABE_TOP:
                params.rgrc[0].top += 1
            elif abd.uEdge == _ABE_LEFT:
                params.rgrc[0].left += 1
            elif abd.uEdge == _ABE_RIGHT:
                params.rgrc[0].right -= 1
        except Exception:  # noqa: BLE001
            pass

    def _handle_nccalcsize(self, hwnd: int, wparam: int, lparam: int) -> int:
        if not wparam or not lparam:
            return 0
        params = ctypes.cast(lparam, ctypes.POINTER(_NCCALCSIZE_PARAMS)).contents
        try:
            if not self._u32.IsZoomed(wintypes.HWND(hwnd)):
                return 0
            hmon = self._u32.MonitorFromRect(
                ctypes.byref(params.rgrc[0]), _MONITOR_DEFAULTTONEAREST
            )
            if not hmon:
                hmon = self._u32.MonitorFromWindow(
                    wintypes.HWND(hwnd), _MONITOR_DEFAULTTONEAREST
                )
            if not hmon:
                return 0
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            if self._u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                work = mi.rcWork
                params.rgrc[0].left = work.left
                params.rgrc[0].top = work.top
                params.rgrc[0].right = work.right
                params.rgrc[0].bottom = work.bottom
                self._adjust_autohide_taskbar_edge(params, hmon, work, mi.rcMonitor)
        except Exception:  # noqa: BLE001
            pass
        return 0

    def _handle_nchittest(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if not self._u32.IsZoomed(wintypes.HWND(hwnd)):
                wrc = _RECT()
                if self._u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(wrc)):
                    x = ctypes.c_short(lparam & 0xFFFF).value
                    y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                    if wrc.left <= x < wrc.right and wrc.top <= y < wrc.bottom:
                        bw = max(5, int(round(6 * max(1.0, self._dpi / 96.0))))
                        on_left = x < wrc.left + bw
                        on_right = x >= wrc.right - bw
                        on_top = y < wrc.top + bw
                        on_bottom = y >= wrc.bottom - bw
                        if on_top and on_left:
                            return _HTTOPLEFT
                        if on_top and on_right:
                            return _HTTOPRIGHT
                        if on_bottom and on_left:
                            return _HTBOTTOMLEFT
                        if on_bottom and on_right:
                            return _HTBOTTOMRIGHT
                        if on_left:
                            return _HTLEFT
                        if on_right:
                            return _HTRIGHT
                        if on_top:
                            return _HTTOP
                        if on_bottom:
                            return _HTBOTTOM
        except Exception:  # noqa: BLE001
            pass
        return int(self._u32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _handle_erasebkgnd(self, hwnd: int, wparam: int) -> int | None:
        rc = _RECT()
        if self._u32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
            self._u32.FillRect(wintypes.HDC(wparam), ctypes.byref(rc), self._bg_brush)
            return 1
        return None

    def _handle_getminmaxinfo(self, lparam: int) -> int:
        mmi = ctypes.cast(lparam, ctypes.POINTER(_MINMAXINFO)).contents
        scale = self._dpi / 96.0
        mmi.ptMinTrackSize.x = max(1, int(round(self._min_size[0] * scale)))
        mmi.ptMinTrackSize.y = max(1, int(round(self._min_size[1] * scale)))
        return 0

    def _handle_dpichanged(self, hwnd: int, wparam: int, lparam: int) -> int:
        new_dpi = wparam & 0xFFFF
        if new_dpi > 0:
            self._dpi = int(new_dpi)
        if lparam:
            suggested = ctypes.cast(lparam, ctypes.POINTER(_RECT)).contents
            self._u32.SetWindowPos(
                wintypes.HWND(hwnd),
                None,
                int(suggested.left),
                int(suggested.top),
                max(1, int(suggested.right - suggested.left)),
                max(1, int(suggested.bottom - suggested.top)),
                _SWP_NOZORDER | _SWP_NOACTIVATE,
            )
        self._sync_bounds()
        return 0

    def _handle_size(self, hwnd: int, wparam: int) -> int:
        self._sync_bounds()
        if wparam == _SIZE_MINIMIZED:
            self._was_minimized = True
        elif wparam == _SIZE_MAXIMIZED:
            self._was_minimized = False
            with self._state_lock:
                changed = not self._is_maximized
                self._is_maximized = True
            if changed:
                self.events.maximized_changed.fire(True)
        else:
            with self._state_lock:
                changed = bool(self._is_maximized)
                self._is_maximized = False
            if changed:
                self.events.maximized_changed.fire(False)
            if self._was_minimized and wparam == _SIZE_RESTORED:
                self._was_minimized = False
                self.events.restored.fire()
            wrc = _RECT()
            if self._u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(wrc)):
                scale = max(1.0, self._dpi / 96.0)
                lw = int(round((wrc.right - wrc.left) / scale))
                lh = int(round((wrc.bottom - wrc.top) / scale))
                if lw > 0 and lh > 0:
                    self.events.resized.fire(lw, lh)
        return 0

    def _handle_move(self) -> int:
        if self._ctrl_ptr is not None:
            try:
                _vcall(self._ctrl_ptr, 23, ctypes.c_long)(self._ctrl_ptr)
            except Exception:  # noqa: BLE001
                pass
        return 0

    def _handle_close(self, hwnd: int) -> int:
        res = self.events.closing.fire()
        if any(r is False for r in res):
            return 0
        self._destroyed = True
        self._u32.DestroyWindow(wintypes.HWND(hwnd))
        return 0

    def _handle_destroy(self) -> int:
        self._destroyed = True
        self._cleanup_com()
        self.events.closed.fire()
        self._u32.PostQuitMessage(0)
        return 0

    def _dispatch_wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == _WM_APP_DISPATCH:
            self._drain_dispatch()
            return 0
        if self._wake_msg and msg == self._wake_msg:
            return self._handle_wake_msg(wparam, lparam)
        if self._close_msg and msg == self._close_msg:
            return self._handle_close_msg(hwnd, wparam)
        if msg == _WM_SETTINGCHANGE:
            self.events.setting_changed.fire()
            return 0
        if msg == _WM_NCCALCSIZE and self._custom_titlebar:
            return self._handle_nccalcsize(hwnd, wparam, lparam)
        if msg == _WM_NCHITTEST and self._custom_titlebar:
            return self._handle_nchittest(hwnd, msg, wparam, lparam)
        if msg == _WM_ERASEBKGND and self._bg_brush:
            handled = self._handle_erasebkgnd(hwnd, wparam)
            if handled is not None:
                return handled
        if msg == _WM_GETMINMAXINFO and lparam:
            return self._handle_getminmaxinfo(lparam)
        if msg == _WM_DPICHANGED:
            return self._handle_dpichanged(hwnd, wparam, lparam)
        if msg == _WM_SIZE:
            return self._handle_size(hwnd, wparam)
        if msg in (_WM_MOVE, _WM_MOVING):
            return self._handle_move()
        if msg == _WM_CLOSE:
            return self._handle_close(hwnd)
        if msg == _WM_DESTROY:
            return self._handle_destroy()
        return int(self._u32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def run(
        self,
        *,
        debug: bool = False,
        private_mode: bool = True,
        storage_path: str = "",
        icon: str = "",
    ) -> None:
        """创建原生 Win32 窗口、异步拉起 WebView2 并进入消息循环直到窗口关闭。"""
        if os.name != "nt":
            raise RuntimeError("Native WebView2 shell is only supported on Windows")

        from core.win_env import enable_dpi_awareness, get_dpi

        self._debug = bool(debug)
        self._private_mode = bool(private_mode)
        self._storage_path = str(storage_path or "")
        self._ui_thread_id = threading.get_ident()

        self._init_win32_libs()
        enable_dpi_awareness(self._u32)

        hr_co = self._ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
        need_co_uninit = hr_co in (0, 1)

        try:
            hinst = self._k32.GetModuleHandleW(None)
            self._bg_brush = int(
                self._gdi32.CreateSolidBrush(_rgb_to_colorref(self.background_color)) or 0
            )

            def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                return self._dispatch_wndproc(hwnd, msg, wparam, lparam)

            self._wndproc_ref = _WNDPROCTYPE(_wndproc)
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.style = 0x0003  # CS_HREDRAW | CS_VREDRAW
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.hCursor = self._u32.LoadCursorW(None, ctypes.c_void_p(_IDC_ARROW))
            # 客户区背景擦除统一由 WM_ERASEBKGND 配合 self._bg_brush 接管，避免窗口类持有悬空画刷句柄
            wc.hbrBackground = None
            wc.lpszClassName = NATIVE_WINDOW_CLASS
            self._u32.RegisterClassExW(ctypes.byref(wc))

            self._dpi = int(get_dpi(self._u32) or 96)
            dpi_scale = max(1.0, self._dpi / 96.0)
            pw = max(1, int(round(self._width * dpi_scale)))
            ph = max(1, int(round(self._height * dpi_scale)))
            px = _CW_USEDEFAULT if self._x is None else int(round(self._x * dpi_scale))
            py = _CW_USEDEFAULT if self._y is None else int(round(self._y * dpi_scale))

            style = _WS_OVERLAPPEDWINDOW | _WS_CLIPCHILDREN | _WS_CLIPSIBLINGS
            hwnd = self._u32.CreateWindowExW(
                0,
                NATIVE_WINDOW_CLASS,
                self.title,
                style,
                px,
                py,
                pw,
                ph,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                raise RuntimeError(f"CreateWindowExW failed: err={ctypes.get_last_error()}")
            self.hwnd = int(hwnd)

            win_dpi = int(get_dpi(self._u32, self.hwnd) or self._dpi)
            if win_dpi > 0:
                self._dpi = win_dpi

            self._apply_initial_dwm_dark()
            if self._custom_titlebar:
                try:
                    self._u32.SetWindowPos(
                        wintypes.HWND(self.hwnd),
                        None,
                        0,
                        0,
                        0,
                        0,
                        _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
                    )
                except Exception:  # noqa: BLE001
                    pass
            # 放行跨权限进程发来的托盘唤醒与优雅关闭自定义消息
            for custom_msg in (self._wake_msg, self._close_msg):
                if custom_msg:
                    try:
                        self._u32.ChangeWindowMessageFilterEx.argtypes = [
                            wintypes.HWND,
                            wintypes.UINT,
                            wintypes.DWORD,
                            ctypes.c_void_p,
                        ]
                        self._u32.ChangeWindowMessageFilterEx.restype = wintypes.BOOL
                        self._u32.ChangeWindowMessageFilterEx(
                            wintypes.HWND(self.hwnd), custom_msg, 1, None
                        )
                    except Exception:  # noqa: BLE001
                        pass
            if icon:
                self._apply_window_icon(icon)
            if not self._hidden:
                self._u32.ShowWindow(wintypes.HWND(self.hwnd), _SW_SHOW)
                self._u32.UpdateWindow(wintypes.HWND(self.hwnd))

            self._start_webview2()

            msg = _MSG()
            while True:
                ret = self._u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                self._u32.TranslateMessage(ctypes.byref(msg))
                self._u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._destroyed = True
            self._cleanup_com()
            self._bridge_pool.shutdown(wait=False)
            if self._bg_brush and self._gdi32 is not None:
                try:
                    self._gdi32.DeleteObject(wintypes.HGDIOBJ(self._bg_brush))
                except Exception:  # noqa: BLE001
                    pass
                self._bg_brush = 0
            for ico_attr in ("_hicon_big", "_hicon_small"):
                h_ico = getattr(self, ico_attr, 0)
                if h_ico and self._u32 is not None:
                    try:
                        self._u32.DestroyIcon(wintypes.HICON(h_ico))
                    except Exception:  # noqa: BLE001
                        pass
                setattr(self, ico_attr, 0)
            if self._u32 is not None and hinst:
                try:
                    self._u32.UnregisterClassW(NATIVE_WINDOW_CLASS, hinst)
                except Exception:  # noqa: BLE001
                    pass
            if need_co_uninit and self._ole32 is not None:
                try:
                    self._ole32.CoUninitialize()
                except Exception:  # noqa: BLE001
                    pass
            self._release_com_callbacks()
            if (
                not self._skip_storage_cleanup
                and self._private_mode
                and self._storage_path
                and os.path.isdir(self._storage_path)
            ):
                self._wait_browser_exit_for_cleanup(timeout_ms=1500)
                try:
                    shutil.rmtree(self._storage_path, ignore_errors=True)
                except Exception:  # noqa: BLE001
                    pass
        if self._init_error:
            raise RuntimeError(self._init_error)


# ---- 模块级兼容接口（直接替换 import webview） ------------------------------

_ACTIVE_WINDOWS: list[NativeWindow] = []


def create_window(
    title: str = "WhoShitsOnMyC",
    url: str | None = None,
    *,
    html: str | None = None,
    js_api: Any = None,
    width: int = 1100,
    height: int = 720,
    x: int | None = None,
    y: int | None = None,
    min_size: tuple[int, int] = (820, 560),
    background_color: str = "#14161a",
    hidden: bool = True,
    shadow: bool = False,
    dark_titlebar: bool | None = None,
    custom_titlebar: bool = False,
    **_extra: Any,
) -> NativeWindow:
    """创建一个原生 Win32 + WebView2 窗口并登记到启动列表。"""
    win = NativeWindow(
        title=title,
        url=url,
        html=html,
        js_api=js_api,
        width=width,
        height=height,
        x=x,
        y=y,
        min_size=min_size,
        background_color=background_color,
        hidden=hidden,
        shadow=shadow,
        dark_titlebar=dark_titlebar,
        custom_titlebar=custom_titlebar,
    )
    _ACTIVE_WINDOWS.clear()
    _ACTIVE_WINDOWS.append(win)
    return win


def start(
    *,
    debug: bool = False,
    private_mode: bool = True,
    storage_path: str = "",
    icon: str = "",
    **_extra: Any,
) -> None:
    """启动原生窗口主循环（接口签名兼容 pywebview.start）。"""
    if not _ACTIVE_WINDOWS:
        raise RuntimeError("No native window created before start()")
    win = _ACTIVE_WINDOWS[-1]
    try:
        win.run(
            debug=debug,
            private_mode=private_mode,
            storage_path=storage_path,
            icon=icon,
        )
    finally:
        if win in _ACTIVE_WINDOWS:
            _ACTIVE_WINDOWS.remove(win)


# 类型别名（供类型标注兼容）
Window = NativeWindow

__all__ = [
    "FileDialog",
    "OPEN_DIALOG",
    "FOLDER_DIALOG",
    "SAVE_DIALOG",
    "NATIVE_WINDOW_CLASS",
    "WAKE_WINDOW_MSG_NAME",
    "CLOSE_WINDOW_MSG_NAME",
    "NativeWindow",
    "Window",
    "create_window",
    "start",
    "wake_window_message_id",
    "close_window_message_id",
]
