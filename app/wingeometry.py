"""窗口几何：默认尺寸、居中坐标、最大化判断。"""

from __future__ import annotations

import os


def _dpi_scale_if_aware() -> float:
    """若当前线程已处于 DPI 感知态，返回主屏缩放倍数以便将物理像素归一化为逻辑像素。"""
    if os.name != "nt":
        return 1.0
    try:
        import ctypes
        from ctypes import wintypes

        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.GetThreadDpiAwarenessContext.argtypes = []
        u32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        u32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        ctx = u32.GetThreadDpiAwarenessContext()
        awareness = int(u32.GetAwarenessFromDpiAwarenessContext(ctx))
        if awareness <= 0:  # DPI_AWARENESS_UNAWARE
            return 1.0
        u32.GetDpiForSystem.argtypes = []
        u32.GetDpiForSystem.restype = wintypes.UINT
        dpi = int(u32.GetDpiForSystem() or 96)
        return max(1.0, dpi / 96.0)
    except Exception:  # noqa: BLE001
        return 1.0


def _centered_xy(width: int, height: int) -> tuple[int | None, int | None]:
    """算出让窗口落在主屏正中的逻辑左上角坐标；非 Windows 返回 (None, None)。"""
    if os.name != "nt":
        return None, None
    try:
        import ctypes

        scale = _dpi_scale_if_aware()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        sw = int(round(user32.GetSystemMetrics(0) / scale))  # 主屏逻辑宽
        sh = int(round(user32.GetSystemMetrics(1) / scale))  # 主屏逻辑高
        return max(0, (sw - width) // 2), max(0, (sh - height) // 2)
    except Exception:  # noqa: BLE001
        return None, None


def _clamp_window_size(w: int, h: int) -> tuple[int, int]:
    """把恢复的窗口尺寸压到主屏工作区内（下限 min_size）。

    防止历史保存的异常宽高——例如旧版工具侧栏把侧栏宽度记进窗口宽度——
    在下一次启动时把窗口撑得超出屏幕。
    """
    try:
        w = int(w)
        h = int(h)
    except (TypeError, ValueError):
        return _default_window_size()
    work = _primary_work_area()
    if work is None:
        return w, h
    _x, _y, sw, sh = work
    return max(820, min(w, max(820, sw))), max(560, min(h, max(560, sh)))


def _default_window_size() -> tuple[int, int]:
    """未记住尺寸时的默认窗口：高度取主屏工作区约一半，宽度按 1100:720 比例。"""
    work = _primary_work_area()
    if work is not None:
        _x, _y, sw, sh = work
    elif os.name == "nt":
        try:
            import ctypes

            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.GetSystemMetrics.argtypes = [ctypes.c_int]
            u32.GetSystemMetrics.restype = ctypes.c_int
            sw = int(u32.GetSystemMetrics(0))
            sh = int(u32.GetSystemMetrics(1))
        except Exception:  # noqa: BLE001
            sw, sh = 1280, 800
    else:
        sw, sh = 1280, 800

    # 高度 = 工作区高度的 50%，并夹在 min_size 与屏幕之间
    h = int(round(sh * 0.5))
    h = max(560, min(h, max(560, sh - 40)))
    # 宽随高保持约 11:7.2，且不超过工作区
    w = int(round(h * 1100 / 720))
    w = max(820, min(w, max(820, sw - 40)))
    return w, h


def _primary_work_area() -> tuple[int, int, int, int] | None:
    """主屏工作区 (x, y, w, h)；失败返回 None。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", wintypes.LONG),
                ("top", wintypes.LONG),
                ("right", wintypes.LONG),
                ("bottom", wintypes.LONG),
            ]

        # SPI_GETWORKAREA = 0x0030
        rect = RECT()
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.SystemParametersInfoW.argtypes = [
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            wintypes.UINT,
        ]
        u32.SystemParametersInfoW.restype = wintypes.BOOL
        if not u32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return None
        scale = _dpi_scale_if_aware()
        return (
            int(round(rect.left / scale)),
            int(round(rect.top / scale)),
            int(round((rect.right - rect.left) / scale)),
            int(round((rect.bottom - rect.top) / scale)),
        )
    except Exception:  # noqa: BLE001
        return None


def _window_is_maximized(win: object) -> bool:
    """当前窗口是否最大化（优先使用 Win32 IsZoomed，零 .NET 依赖）。"""
    if win is None:
        return False
    hwnd = 0
    try:
        raw_hwnd = getattr(win, "hwnd", 0)
        if raw_hwnd:
            hwnd = int(raw_hwnd)
        else:
            native = getattr(win, "native", None)
            handle = getattr(native, "Handle", None) if native is not None else None
            if handle is not None:
                hwnd = int(handle)
    except Exception:  # noqa: BLE001
        hwnd = 0
    if hwnd > 0 and os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.IsZoomed.argtypes = [wintypes.HWND]
            u32.IsZoomed.restype = wintypes.BOOL
            return bool(u32.IsZoomed(wintypes.HWND(hwnd)))
        except Exception:  # noqa: BLE001
            pass
    try:
        native = getattr(win, "native", None)
        state = getattr(native, "WindowState", None) if native is not None else None
        if state is not None:
            return str(state).endswith("Maximized") or int(state) == 2
    except Exception:  # noqa: BLE001
        pass
    return False
