"""Windows 系统环境与原生壳层公共工具（零业务依赖，全部使用私有 WinDLL 避免污染全局 ctypes）。

集中收口跨模块重复实现的底层探测与原生能力：
- 管理员权限探测（``is_admin``）
- 高 DPI 感知三级降级与按 DPI 查系统度量（``enable_dpi_awareness`` / ``get_dpi`` / ``get_metric_for_dpi``）
- 磁盘卷介质、总线类型、物理磁盘编号与文件系统探测（``is_rotational_drive`` / ``drive_bus_info`` / ``is_removable_drive`` / ``volume_physical_disks`` / ``get_volume_filesystem``）
- 同登录会话跨权限互斥量安全属性（``make_shared_mutex_sa``）
- 唤起已打开的主窗口并突破前台锁（``matches_app_window_title`` / ``activate_existing_app_window``）
"""

from __future__ import annotations

import os
import threading
from typing import Any


def is_admin(*, default_non_win: bool = False) -> bool:
    """判断当前进程是否具有 Windows 管理员权限。

    非 Windows 平台返回 ``default_non_win``，由调用方按业务语义显式指定。
    """
    if os.name != "nt":
        return bool(default_non_win)
    try:
        import ctypes

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.IsUserAnAdmin.argtypes = []
        shell32.IsUserAnAdmin.restype = ctypes.c_int
        return bool(shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def enable_dpi_awareness(user32: Any = None) -> bool:
    """开启高 DPI 感知（Per-Monitor V2 → Per-Monitor → System 三级降级）。"""
    if os.name != "nt":
        return False
    import ctypes

    u32 = user32 if user32 is not None else ctypes.WinDLL("user32", use_last_error=True)
    try:
        u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u32.SetProcessDpiAwarenessContext.restype = ctypes.c_int
        if u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        shcore.SetProcessDpiAwareness(2)
        return True
    except Exception:  # noqa: BLE001
        pass
    try:
        u32.SetProcessDPIAware.argtypes = []
        u32.SetProcessDPIAware.restype = ctypes.c_int
        return bool(u32.SetProcessDPIAware())
    except Exception:  # noqa: BLE001
        return False


def get_dpi(user32: Any = None, hwnd: int = 0) -> int:
    """查询指定窗口或系统的当前 DPI（失败返回 0）。"""
    if os.name != "nt":
        return 0
    import ctypes
    from ctypes import wintypes

    u32 = user32 if user32 is not None else ctypes.WinDLL("user32", use_last_error=True)
    if hwnd:
        try:
            u32.GetDpiForWindow.argtypes = [wintypes.HWND]
            u32.GetDpiForWindow.restype = wintypes.UINT
            dpi = int(u32.GetDpiForWindow(hwnd) or 0)
            if dpi > 0:
                return dpi
        except Exception:  # noqa: BLE001
            pass
    try:
        u32.GetDpiForSystem.argtypes = []
        u32.GetDpiForSystem.restype = wintypes.UINT
        return int(u32.GetDpiForSystem() or 0)
    except Exception:  # noqa: BLE001
        return 0


def get_metric_for_dpi(
    index: int,
    dpi: int = 0,
    *,
    fallback: int = 16,
    user32: Any = None,
) -> int:
    """按指定物理 DPI 查系统度量（如 SM_CXSMICON=49）；老系统回退 GetSystemMetrics。"""
    if os.name != "nt":
        return fallback
    import ctypes
    from ctypes import wintypes

    u32 = user32 if user32 is not None else ctypes.WinDLL("user32", use_last_error=True)
    target_dpi = int(dpi or 0) or get_dpi(u32)
    if target_dpi > 0:
        try:
            u32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wintypes.UINT]
            u32.GetSystemMetricsForDpi.restype = ctypes.c_int
            val = int(u32.GetSystemMetricsForDpi(index, target_dpi) or 0)
            if val > 0:
                return val
        except Exception:  # noqa: BLE001
            pass
    try:
        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.GetSystemMetrics.restype = ctypes.c_int
        val = int(u32.GetSystemMetrics(index) or 0)
        if val > 0:
            return val
    except Exception:  # noqa: BLE001
        pass
    return fallback


def _extract_drive_letter(drive_or_path: str | None) -> str:
    """从盘符、设备路径或扩展长路径中提取单字母盘符，UNC 或非法路径返回空串。"""
    raw = str(drive_or_path or "").strip()
    if not raw:
        return ""
    if raw[:8].upper() == "\\\\?\\UNC\\":
        return ""
    if raw.startswith("\\\\?\\") or raw.startswith("\\\\.\\"):
        raw = raw[4:]
    if raw.startswith("\\\\"):
        return ""
    drv = os.path.splitdrive(raw)[0]
    if drv and len(drv) >= 2 and drv[1] == ":":
        letter = drv[0].upper()
    else:
        letter = raw.rstrip(":\\/").upper()
    if len(letter) == 1 and "A" <= letter <= "Z":
        return letter
    return ""


_DRIVE_UNKNOWN = 0
_DRIVE_NO_ROOT_DIR = 1
_DRIVE_REMOVABLE = 2
_DRIVE_FIXED = 3
_DRIVE_REMOTE = 4
_DRIVE_CDROM = 5
_DRIVE_RAMDISK = 6
_NON_FIXED_DRIVE_TYPES = frozenset({_DRIVE_REMOVABLE, _DRIVE_REMOTE, _DRIVE_CDROM})
# BusType: 12=SD, 13=MMC（这类读卡器即使挂载为固定盘符也按可移动低并发介质兜底）
_REMOVABLE_CARD_BUS_TYPES = frozenset({12, 13})

_WIN_VOL_K32_LOCK = threading.Lock()
_WIN_VOL_K32: Any = None
_WIN_VOL_K32_FACTORY: Any = None
_WIN_VOL_STRUCTS: tuple[Any, ...] | None = None


def _get_volume_win32() -> tuple[Any, tuple[Any, ...]]:
    """惰性获取已配置卷探测原型的私有 kernel32 与只读 ctypes 结构定义。"""
    global _WIN_VOL_K32, _WIN_VOL_K32_FACTORY, _WIN_VOL_STRUCTS
    import ctypes
    from ctypes import wintypes

    cur_factory = ctypes.WinDLL
    k32 = _WIN_VOL_K32
    structs = _WIN_VOL_STRUCTS
    if k32 is not None and structs is not None and cur_factory is _WIN_VOL_K32_FACTORY:
        return k32, structs

    def _build_k32() -> Any:
        dll = cur_factory("kernel32", use_last_error=True)
        dll.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        dll.CreateFileW.restype = wintypes.HANDLE
        dll.DeviceIoControl.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        dll.DeviceIoControl.restype = wintypes.BOOL
        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        dll.CloseHandle.restype = wintypes.BOOL
        dll.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        dll.GetDriveTypeW.restype = wintypes.UINT
        dll.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
        dll.GetSystemDirectoryW.restype = wintypes.UINT
        return dll

    with _WIN_VOL_K32_LOCK:
        if _WIN_VOL_STRUCTS is None:
            class _STORAGE_PROPERTY_QUERY(ctypes.Structure):
                _fields_ = [
                    ("PropertyId", wintypes.DWORD),
                    ("QueryType", wintypes.DWORD),
                    ("AdditionalParameters", ctypes.c_byte * 1),
                ]

            class _DEVICE_SEEK_PENALTY_DESCRIPTOR(ctypes.Structure):
                _fields_ = [
                    ("Version", wintypes.DWORD),
                    ("Size", wintypes.DWORD),
                    ("IncursSeekPenalty", wintypes.BOOLEAN),
                ]

            class _STORAGE_DEVICE_DESCRIPTOR(ctypes.Structure):
                _fields_ = [
                    ("Version", wintypes.DWORD),
                    ("Size", wintypes.DWORD),
                    ("DeviceType", ctypes.c_ubyte),
                    ("DeviceTypeModifier", ctypes.c_ubyte),
                    ("RemovableMedia", ctypes.c_ubyte),
                    ("CommandQueueing", ctypes.c_ubyte),
                    ("VendorIdOffset", wintypes.DWORD),
                    ("ProductIdOffset", wintypes.DWORD),
                    ("ProductRevisionOffset", wintypes.DWORD),
                    ("SerialNumberOffset", wintypes.DWORD),
                    ("BusType", wintypes.DWORD),
                    ("RawPropertiesLength", wintypes.DWORD),
                ]

            class _DISK_EXTENT(ctypes.Structure):
                _fields_ = [
                    ("DiskNumber", wintypes.DWORD),
                    ("StartingOffset", ctypes.c_int64),
                    ("ExtentLength", ctypes.c_int64),
                ]

            _WIN_VOL_STRUCTS = (
                _STORAGE_PROPERTY_QUERY,
                _DEVICE_SEEK_PENALTY_DESCRIPTOR,
                _STORAGE_DEVICE_DESCRIPTOR,
                _DISK_EXTENT,
            )

        structs = _WIN_VOL_STRUCTS
        if (
            _WIN_VOL_K32 is not None
            and cur_factory is _WIN_VOL_K32_FACTORY
        ):
            return _WIN_VOL_K32, structs

        dll = _build_k32()
        is_native_factory = (
            getattr(cur_factory, "__module__", "") == "ctypes"
            and getattr(cur_factory, "__name__", "") == "WinDLL"
        )
        if is_native_factory:
            _WIN_VOL_K32_FACTORY = cur_factory
            _WIN_VOL_K32 = dll
        return dll, structs


def _open_volume_for_query(
    drive_or_path: str | None, *, query_drive_type: bool = True
) -> tuple[Any, str, int, int | None] | None:
    """解析盘符、获取私有 kernel32 并按需打开卷设备句柄（无管理员权限优先）。"""
    import ctypes

    kernel32, _structs = _get_volume_win32()

    if drive_or_path is not None:
        letter = _extract_drive_letter(drive_or_path)
        if not letter:
            return None
        root = letter + ":"
    else:
        sys_dir = ctypes.create_unicode_buffer(260)
        if not kernel32.GetSystemDirectoryW(sys_dir, 260):
            return None
        root = os.path.splitdrive(sys_dir.value)[0]
        if not root:
            return None

    drive_type = _DRIVE_UNKNOWN
    if query_drive_type:
        drive_type = int(kernel32.GetDriveTypeW(root + "\\"))
        if drive_type == _DRIVE_NO_ROOT_DIR:
            return None

    volume_path = "\\\\.\\" + root.rstrip("\\/")
    GENERIC_READ = 0x80000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    handle = kernel32.CreateFileW(
        volume_path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None
    )
    if not handle or handle == INVALID_HANDLE_VALUE:
        handle = kernel32.CreateFileW(
            volume_path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None
        )
    if not handle or handle == INVALID_HANDLE_VALUE:
        return kernel32, root, drive_type, None
    return kernel32, root, drive_type, handle


def is_rotational_drive(drive_or_path: str | None = None) -> bool | None:
    """检测目标盘符或路径所在卷是否为机械盘（Windows SeekPenalty）。

    支持传入盘符（``'C'`` / ``'C:'``）、任意绝对路径（含 ``\\\\?\\``）或 ``None``（查系统盘）。
    返回 ``True``（HDD）、``False``（SSD/NVMe）或 ``None``（非 Windows / 无法判断）。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        opened = _open_volume_for_query(drive_or_path)
        if opened is None:
            return None
        kernel32, _root, _drive_type, handle = opened
        if handle is None:
            return None

        try:
            IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
            _STORAGE_PROPERTY_QUERY, _DEVICE_SEEK_PENALTY_DESCRIPTOR, _sdd, _de = (
                _get_volume_win32()[1]
            )
            query = _STORAGE_PROPERTY_QUERY(7, 0)  # StorageDeviceSeekPenaltyProperty
            seek = _DEVICE_SEEK_PENALTY_DESCRIPTOR()
            returned = wintypes.DWORD(0)
            ok = kernel32.DeviceIoControl(
                handle,
                IOCTL_STORAGE_QUERY_PROPERTY,
                ctypes.byref(query),
                ctypes.sizeof(query),
                ctypes.byref(seek),
                ctypes.sizeof(seek),
                ctypes.byref(returned),
                None,
            )
            if not ok or returned.value < ctypes.sizeof(_DEVICE_SEEK_PENALTY_DESCRIPTOR):
                return None
            return bool(seek.IncursSeekPenalty)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None


def drive_bus_info(drive_or_path: str | None = None) -> dict[str, Any] | None:
    """探测盘符或路径所在卷的总线类型与可移动属性（无需管理员权限）。

    返回 ``{"bus_type": int, "removable": bool, "drive_type": int}``；
    非 Windows、无效/不存在盘符或固定/未知卷查询失败返回 ``None``。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        opened = _open_volume_for_query(drive_or_path)
        if opened is None:
            return None
        kernel32, _root, drive_type, handle = opened
        if handle is None:
            if drive_type in _NON_FIXED_DRIVE_TYPES:
                return {"bus_type": 0, "removable": drive_type == _DRIVE_REMOVABLE, "drive_type": drive_type}
            return None

        try:
            IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
            _STORAGE_PROPERTY_QUERY, _dspd, _STORAGE_DEVICE_DESCRIPTOR, _de = (
                _get_volume_win32()[1]
            )
            query = _STORAGE_PROPERTY_QUERY(0, 0)
            buf = ctypes.create_string_buffer(1024)
            returned = wintypes.DWORD(0)
            ok = kernel32.DeviceIoControl(
                handle,
                IOCTL_STORAGE_QUERY_PROPERTY,
                ctypes.byref(query),
                ctypes.sizeof(query),
                buf,
                len(buf),
                ctypes.byref(returned),
                None,
            )
            if ok and returned.value >= ctypes.sizeof(_STORAGE_DEVICE_DESCRIPTOR):
                desc = _STORAGE_DEVICE_DESCRIPTOR.from_buffer_copy(buf)
                return {
                    "bus_type": int(desc.BusType),
                    "removable": bool(desc.RemovableMedia) or (drive_type == _DRIVE_REMOVABLE),
                    "drive_type": drive_type,
                }
            if drive_type in _NON_FIXED_DRIVE_TYPES:
                return {"bus_type": 0, "removable": drive_type == _DRIVE_REMOVABLE, "drive_type": drive_type}
            return None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None


def is_removable_drive(drive_or_path: str | None = None) -> bool | None:
    """判断卷是否为 U 盘、读卡器、网络盘或光驱等可移动/非固定介质。

    固定磁盘形态的 USB 外接固态盘返回 ``False``，交由 ``is_rotational_drive`` 决定并发策略；
    不存在或类型未知的卷返回 ``None``。
    """
    info = drive_bus_info(drive_or_path)
    if info is None:
        return None
    if (
        info["drive_type"] in _NON_FIXED_DRIVE_TYPES
        or info["removable"]
        or info["bus_type"] in _REMOVABLE_CARD_BUS_TYPES
    ):
        return True
    if info["drive_type"] in (_DRIVE_FIXED, _DRIVE_RAMDISK):
        return False
    return None


def volume_physical_disks(drive_or_path: str | None = None) -> frozenset[int] | None:
    """查询盘符或路径所在卷对应的物理磁盘编号集合（如 ``frozenset({0})``）。

    采用 Windows ``IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS``（无需管理员权限）。
    单块物理盘上的多个分区（例如同属盘 0 的 C: 与 D:）会返回相同的物理磁盘编号；
    跨区卷/条带卷会返回多个编号；非 Windows、UNC 或无法查询时返回 ``None``。
    """
    if os.name != "nt" or not drive_or_path:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        opened = _open_volume_for_query(drive_or_path, query_drive_type=False)
        if opened is None:
            return None
        kernel32, _root, _drive_type, handle = opened
        if handle is None:
            return None

        _q, _dspd, _sdd, _DISK_EXTENT = _get_volume_win32()[1]
        IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
        ERROR_MORE_DATA = 234

        def _query(vol_handle, slots: int):
            class _VOLUME_DISK_EXTENTS(ctypes.Structure):
                _fields_ = [
                    ("NumberOfDiskExtents", wintypes.DWORD),
                    ("Extents", _DISK_EXTENT * slots),
                ]

            buf = _VOLUME_DISK_EXTENTS()
            returned = wintypes.DWORD(0)
            ok = bool(
                kernel32.DeviceIoControl(
                    vol_handle,
                    IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
                    None,
                    0,
                    ctypes.byref(buf),
                    ctypes.sizeof(buf),
                    ctypes.byref(returned),
                    None,
                )
            )
            err = 0 if ok else int(ctypes.get_last_error() or 0)
            return ok, err, buf, int(returned.value or 0)

        try:
            slots = 8
            ok, err, buf, ret_bytes = _query(handle, slots)
            if not ok and err == ERROR_MORE_DATA and ret_bytes >= 4:
                need = int(buf.NumberOfDiskExtents or 0)
                if 0 < need <= 256:
                    slots = need
                    ok, err, buf, ret_bytes = _query(handle, slots)
            if not ok or ret_bytes < 8:
                return None
            count = min(int(buf.NumberOfDiskExtents or 0), slots)
            if count <= 0:
                return None
            if ret_bytes < 8 + count * ctypes.sizeof(_DISK_EXTENT):
                return None
            disks = frozenset(int(buf.Extents[i].DiskNumber) for i in range(count))
            return disks or None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None


def get_volume_filesystem(path: str) -> str:
    """返回路径所在卷的文件系统名称（如 ``'NTFS'``、``'FAT32'``），失败返回空串。"""
    if os.name != "nt" or not path:
        return ""
    letter = _extract_drive_letter(path)
    if not letter:
        letter = _extract_drive_letter(os.path.abspath(path))
    if not letter:
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetVolumeInformationW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        kernel32.GetVolumeInformationW.restype = wintypes.BOOL
        fs_buf = ctypes.create_unicode_buffer(64)
        ok = kernel32.GetVolumeInformationW(
            letter + ":\\", None, 0, None, None, None, fs_buf, len(fs_buf)
        )
        return fs_buf.value.upper() if ok else ""
    except Exception:  # noqa: BLE001
        return ""


def make_shared_mutex_sa():
    """构造允许同登录会话普通/管理员互访的 SECURITY_ATTRIBUTES（失败返回 ``(None, None)``）。"""
    if os.name != "nt":
        return None, None
    try:
        import ctypes
        from ctypes import wintypes

        class _SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL),
            ]

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        sd = ctypes.c_void_p()
        ok = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            "D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;IU)", 1, ctypes.byref(sd), None
        )
        if not ok or not sd.value:
            return None, None
        sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), sd.value, False)
        return sa, sd
    except Exception:  # noqa: BLE001
        return None, None


def matches_app_window_title(title: str) -> bool:
    """判断窗口标题是否属于本程序主窗口。"""
    s = str(title or "")
    if s == "WhoShitsOnMyC":
        return True
    return s.startswith(
        (
            "WhoShitsOnMyC ",
            "WhoShitsOnMyC-",
            "WhoShitsOnMyC—",
            "WhoShitsOnMyC(",
            "WhoShitsOnMyC（",
        )
    )


def activate_existing_app_window(
    *, topmost_nudge: bool = True, backend_port: int = 0
) -> bool:
    """枚举并激活已打开的桌面主窗口，找不到返回 ``False``。

    ``topmost_nudge=True`` 时短暂置顶再取消置顶，以突破后台进程切换前台限制。
    ``backend_port > 0`` 时仅唤醒与该本地后端端口配对的原生窗口，避免多实例误唤醒。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL

        expected_port = int(backend_port or 0)
        found: list[int] = []
        native_woken = False
        saw_native_window = False

        # 优先枚举本程序的原生窗口类（含托盘隐藏休眠态），以同步 SendMessageTimeoutW
        # 校验端口配对与存活状态并透传 topmost_nudge，窗口已挂死或端口不匹配时不误判成功。
        try:
            user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW.restype = ctypes.c_int
            user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
            user32.RegisterWindowMessageW.restype = wintypes.UINT
            user32.SendMessageTimeoutW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
                wintypes.UINT,
                wintypes.UINT,
                ctypes.POINTER(ctypes.c_size_t),
            ]
            user32.SendMessageTimeoutW.restype = ctypes.c_size_t

            wake_msg = int(
                user32.RegisterWindowMessageW("WhoShitsOnMyC_WakeWindow_v1") or 0
            )
            if wake_msg:
                cls_buf = ctypes.create_unicode_buffer(64)
                SMTO_BLOCK_ABORT = 0x0003  # SMTO_BLOCK | SMTO_ABORTIFHUNG

                @WNDENUMPROC
                def on_native_window(hwnd, _lparam):
                    nonlocal native_woken, saw_native_window
                    clen = user32.GetClassNameW(hwnd, cls_buf, 64)
                    if clen <= 0 or cls_buf.value != "WhoShitsOnMyC_NativeMainWindow":
                        return True
                    tlen = user32.GetWindowTextLengthW(hwnd)
                    if tlen <= 0:
                        return True
                    tbuf = ctypes.create_unicode_buffer(tlen + 1)
                    user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
                    if not matches_app_window_title(tbuf.value):
                        return True
                    saw_native_window = True
                    res = ctypes.c_size_t(0)
                    ok = user32.SendMessageTimeoutW(
                        hwnd,
                        wake_msg,
                        1 if topmost_nudge else 0,
                        expected_port,
                        SMTO_BLOCK_ABORT,
                        400,
                        ctypes.byref(res),
                    )
                    if ok and res.value == 1:
                        native_woken = True
                        return False
                    return True

                user32.EnumWindows(on_native_window, 0)
                if native_woken:
                    return True
                # 若明确指定了后端端口，仅认端口配对成功的原生窗口，不回落误激活其他实例
                if expected_port > 0 or saw_native_window:
                    return False
        except Exception:  # noqa: BLE001
            pass

        @WNDENUMPROC
        def on_window(hwnd, _lparam):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0 and user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if matches_app_window_title(buf.value):
                    found.append(int(hwnd))
                    return False
            return True

        if not found:
            user32.EnumWindows(on_window, 0)
        if not found:
            return False
        hwnd = wintypes.HWND(found[0])
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        elif topmost_nudge:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
        if topmost_nudge:
            user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0003)
            user32.SetWindowPos(hwnd, wintypes.HWND(-2), 0, 0, 0, 0, 0x0003)
            user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


def close_existing_app_window(
    *, backend_port: int = 0, timeout_ms: int = 500
) -> bool:
    """向关联的原生主窗口（含托盘休眠隐藏态）发送同步关闭消息，令其立刻释放单实例锁。"""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterWindowMessageW.restype = wintypes.UINT
        user32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        user32.SendMessageTimeoutW.restype = ctypes.c_size_t

        close_msg = int(
            user32.RegisterWindowMessageW("WhoShitsOnMyC_CloseWindow_v1") or 0
        )
        if not close_msg:
            return False

        expected_port = int(backend_port or 0)
        closed_any = False
        cls_buf = ctypes.create_unicode_buffer(64)
        SMTO_BLOCK_ABORT = 0x0003

        @WNDENUMPROC
        def on_native_window(hwnd, _lparam):
            nonlocal closed_any
            clen = user32.GetClassNameW(hwnd, cls_buf, 64)
            if clen <= 0 or cls_buf.value != "WhoShitsOnMyC_NativeMainWindow":
                return True
            tlen = user32.GetWindowTextLengthW(hwnd)
            if tlen <= 0:
                return True
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            if not matches_app_window_title(tbuf.value):
                return True
            res = ctypes.c_size_t(0)
            ok = user32.SendMessageTimeoutW(
                hwnd,
                close_msg,
                expected_port,
                0,
                SMTO_BLOCK_ABORT,
                max(50, int(timeout_ms)),
                ctypes.byref(res),
            )
            if ok and res.value == 1:
                closed_any = True
                if expected_port > 0:
                    return False
            return True

        user32.EnumWindows(on_native_window, 0)
        return closed_any
    except Exception:  # noqa: BLE001
        return False


def show_message_box(msg: str, title: str = "WhoShitsOnMyC", flags: int = 0x30) -> int:
    """通过私有 user32 WinDLL 弹出原生消息框（不污染全局 ctypes.windll）。"""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        # 兼容单测中替换 ctypes.windll 拦截消息框的桩对象；生产环境走私有 WinDLL 不污染全局
        windll = getattr(ctypes, "windll", None)
        if windll is not None and not isinstance(windll, ctypes.LibraryLoader):
            u32_stub = getattr(windll, "user32", None)
            if u32_stub is not None:
                return int(u32_stub.MessageBoxW(0, str(msg or ""), str(title or ""), int(flags)) or 0)

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MessageBoxW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.UINT,
        ]
        user32.MessageBoxW.restype = ctypes.c_int
        return int(user32.MessageBoxW(None, str(msg or ""), str(title or ""), int(flags)) or 0)
    except Exception:  # noqa: BLE001
        return 0


def shell_execute_via_explorer(
    exe: str,
    args: str = "",
    cwd: str = "",
    *,
    show: int = 0,
) -> bool:
    """经桌面 Windows Explorer 壳层 COM 接口代启动目标程序（脱离终端作业对象，零 PowerShell）。"""
    if os.name != "nt" or not exe:
        return False
    try:
        import ctypes
        import uuid
        from ctypes import wintypes

        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)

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

        class _VariantData(ctypes.Union):
            _fields_ = [
                ("lVal", ctypes.c_long),
                ("bstrVal", ctypes.c_void_p),
                ("_pad", ctypes.c_void_p * 2),
            ]

        class _VARIANT(ctypes.Structure):
            _fields_ = [
                ("vt", wintypes.WORD),
                ("wReserved1", wintypes.WORD),
                ("wReserved2", wintypes.WORD),
                ("wReserved3", wintypes.WORD),
                ("data", _VariantData),
            ]

        class _DISPPARAMS(ctypes.Structure):
            _fields_ = [
                ("rgvarg", ctypes.POINTER(_VARIANT)),
                ("rgdispidNamedArgs", ctypes.POINTER(ctypes.c_long)),
                ("cArgs", wintypes.UINT),
                ("cNamedArgs", wintypes.UINT),
            ]

        def _vcall(ptr: ctypes.c_void_p, idx: int, restype: Any, *argtypes: Any):
            vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p)).contents.value
            fn_addr = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[idx]
            return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn_addr)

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

        oleaut32.SysAllocString.argtypes = [wintypes.LPCWSTR]
        oleaut32.SysAllocString.restype = ctypes.c_void_p
        oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
        oleaut32.SysFreeString.restype = None

        hr_init = int(ole32.CoInitializeEx(None, 2))  # COINIT_APARTMENTTHREADED
        need_uninit = hr_init in (0, 1)
        if hr_init < 0 and (hr_init & 0xFFFFFFFF) != 0x80010106:
            return False

        ptrs: list[ctypes.c_void_p] = []
        bstrs: list[int] = []
        try:
            clsid_sw = _GUID.from_str("{9BA05972-F6A8-11CF-A442-00A0C90A8F39}")
            iid_sw = _GUID.from_str("{85CB6900-4D95-11CF-960C-0080C7F4EE85}")
            iid_sp = _GUID.from_str("{6D5140C1-7436-11CE-8034-00AA006009FA}")
            sid_tlb = _GUID.from_str("{4C96BE40-915C-11CF-99D3-00AA004AE837}")
            iid_sb = _GUID.from_str("{000214E2-0000-0000-C000-000000000046}")
            iid_disp = _GUID.from_str("{00020400-0000-0000-C000-000000000046}")
            iid_sfvd = _GUID.from_str("{E7A1AF80-4D96-11CF-960C-0080C7F4EE85}")
            iid_null = _GUID.from_str("{00000000-0000-0000-0000-000000000000}")

            p_sw = ctypes.c_void_p()
            hr = ole32.CoCreateInstance(
                ctypes.byref(clsid_sw),
                None,
                4,  # CLSCTX_LOCAL_SERVER
                ctypes.byref(iid_sw),
                ctypes.byref(p_sw),
            )
            if hr < 0 or not p_sw.value:
                return False
            ptrs.append(p_sw)

            v_loc = _VARIANT(vt=3)
            v_loc.data.lVal = 0
            v_root = _VARIANT(vt=0)
            hwnd = ctypes.c_long(0)
            p_disp = ctypes.c_void_p()
            hr = _vcall(
                p_sw,
                15,
                ctypes.c_long,
                ctypes.POINTER(_VARIANT),
                ctypes.POINTER(_VARIANT),
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_long),
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_void_p),
            )(p_sw, ctypes.byref(v_loc), ctypes.byref(v_root), 8, ctypes.byref(hwnd), 1, ctypes.byref(p_disp))
            if hr < 0 or not p_disp.value:
                return False
            ptrs.append(p_disp)

            p_sp = ctypes.c_void_p()
            hr = _vcall(p_disp, 0, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
                p_disp, ctypes.byref(iid_sp), ctypes.byref(p_sp)
            )
            if hr < 0 or not p_sp.value:
                return False
            ptrs.append(p_sp)

            p_sb = ctypes.c_void_p()
            hr = _vcall(
                p_sp,
                3,
                ctypes.c_long,
                ctypes.POINTER(_GUID),
                ctypes.POINTER(_GUID),
                ctypes.POINTER(ctypes.c_void_p),
            )(p_sp, ctypes.byref(sid_tlb), ctypes.byref(iid_sb), ctypes.byref(p_sb))
            if hr < 0 or not p_sb.value:
                return False
            ptrs.append(p_sb)

            p_sv = ctypes.c_void_p()
            hr = _vcall(p_sb, 15, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                p_sb, ctypes.byref(p_sv)
            )
            if hr < 0 or not p_sv.value:
                return False
            ptrs.append(p_sv)

            # 必须先按 IID_IDispatch 取桌面视图对象，再 QueryInterface 到 IShellFolderViewDual
            p_bg = ctypes.c_void_p()
            hr = _vcall(
                p_sv,
                15,
                ctypes.c_long,
                wintypes.UINT,
                ctypes.POINTER(_GUID),
                ctypes.POINTER(ctypes.c_void_p),
            )(p_sv, 0, ctypes.byref(iid_disp), ctypes.byref(p_bg))
            if hr < 0 or not p_bg.value:
                return False
            ptrs.append(p_bg)

            p_sfvd = ctypes.c_void_p()
            hr = _vcall(p_bg, 0, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
                p_bg, ctypes.byref(iid_sfvd), ctypes.byref(p_sfvd)
            )
            if hr < 0 or not p_sfvd.value:
                return False
            ptrs.append(p_sfvd)

            p_app = ctypes.c_void_p()
            hr = _vcall(p_sfvd, 7, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                p_sfvd, ctypes.byref(p_app)
            )
            if hr < 0 or not p_app.value:
                return False
            ptrs.append(p_app)

            fn_name = wintypes.LPCWSTR("ShellExecute")
            dispid = ctypes.c_long(0)
            hr = _vcall(
                p_app,
                5,
                ctypes.c_long,
                ctypes.POINTER(_GUID),
                ctypes.POINTER(wintypes.LPCWSTR),
                wintypes.UINT,
                wintypes.DWORD,
                ctypes.POINTER(ctypes.c_long),
            )(p_app, ctypes.byref(iid_null), ctypes.byref(fn_name), 1, 0x0400, ctypes.byref(dispid))
            if hr < 0:
                return False

            def _alloc_bstr(val: str) -> int:
                ptr = oleaut32.SysAllocString(str(val or ""))
                if ptr:
                    bstrs.append(int(ptr))
                return int(ptr or 0)

            b_exe = _alloc_bstr(exe)
            b_args = _alloc_bstr(args)
            b_cwd = _alloc_bstr(cwd)
            b_verb = _alloc_bstr("open")
            if not b_exe or not b_verb:
                return False

            # IDispatch::Invoke 参数须按逆序传入：vShow, vOperation, vDirectory, vArgs, sFile
            rgvarg = (_VARIANT * 5)()
            rgvarg[0].vt = 3  # VT_I4
            rgvarg[0].data.lVal = int(show)
            rgvarg[1].vt = 8  # VT_BSTR
            rgvarg[1].data.bstrVal = b_verb
            rgvarg[2].vt = 8
            rgvarg[2].data.bstrVal = b_cwd
            rgvarg[3].vt = 8
            rgvarg[3].data.bstrVal = b_args
            rgvarg[4].vt = 8
            rgvarg[4].data.bstrVal = b_exe

            dp = _DISPPARAMS(rgvarg=rgvarg, rgdispidNamedArgs=None, cArgs=5, cNamedArgs=0)
            hr = _vcall(
                p_app,
                6,
                ctypes.c_long,
                ctypes.c_long,
                ctypes.POINTER(_GUID),
                wintypes.DWORD,
                wintypes.WORD,
                ctypes.POINTER(_DISPPARAMS),
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )(p_app, dispid.value, ctypes.byref(iid_null), 0x0400, 1, ctypes.byref(dp), None, None, None)
            return hr >= 0
        finally:
            for b in bstrs:
                if b:
                    try:
                        oleaut32.SysFreeString(ctypes.c_void_p(b))
                    except Exception:  # noqa: BLE001
                        pass
            for ptr in reversed(ptrs):
                if ptr.value:
                    try:
                        _vcall(ptr, 2, wintypes.ULONG)(ptr)
                    except Exception:  # noqa: BLE001
                        pass
            if need_uninit:
                try:
                    ole32.CoUninitialize()
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        return False


def shell_execute_elevated(
    exe: str,
    args: str = "",
    cwd: str = "",
    *,
    show: int = 0,
) -> bool:
    """直接调用系统 ShellExecuteExW(runas) 触发原生 UAC 提权（零 PowerShell）。"""
    if os.name != "nt" or not exe:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class _SHELLEXECUTEINFOW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("fMask", wintypes.ULONG),
                ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR),
                ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", wintypes.LPCWSTR),
                ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD),
                ("hIconOrMonitor", wintypes.HANDLE),
                ("hProcess", wintypes.HANDLE),
            ]

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL

        sei = _SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
        sei.fMask = 0
        sei.hwnd = None
        sei.lpVerb = "runas"
        sei.lpFile = str(exe)
        sei.lpParameters = str(args) if args else None
        sei.lpDirectory = str(cwd) if cwd else None
        sei.nShow = int(show)
        return bool(shell32.ShellExecuteExW(ctypes.byref(sei)))
    except Exception:  # noqa: BLE001
        return False
