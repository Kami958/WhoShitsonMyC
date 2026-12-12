"""Windows 原生目录监控归因底座（零第三方依赖，纯私有 WinDLL）。

能力分层：
1. 进程信息缓存（``ProcessInfoCache``）：结合 PID 与进程启动时间防止 PID 复用串号，
   优先 ``QueryFullProcessImageNameW``，退回最近 ``SystemProcessInformation`` 快照。
2. 管理员精简 ETW（``KernelFileEtwTracer``）：基于独立命名的
   ``Microsoft-Windows-Kernel-File`` 会话，仅订阅「打开 + 新建 + 改名」，
   回调内用 ``ucrtbase._wcsnicmp`` 做零字符串分配路径前缀过滤，退出自动销毁会话。
3. 管理员写权限句柄核验（``find_write_holders_admin``）：先用
   ``FileProcessIdsUsingFileInformation`` 锁定持有文件的 PID，仅在确有占用时枚举
   ``SystemExtendedHandleInformation``，按写访问掩码与卷/文件索引精确核验，剔除只读杀软。
4. 普通权限占用查询与全机进程 I/O 写入字节快照（``find_holders_basic`` /
   ``snapshot_process_write_bytes``）。
"""

from __future__ import annotations

import collections
import ctypes
import os
import threading
import time
import uuid
from ctypes import wintypes
from typing import Any

from core import applog

# ---- Win32 / NT / ETW 常量 -----------------------------------------------

_INVALID_HANDLE = ctypes.c_void_p(-1).value
_INVALID_PROCESSTRACE_HANDLE = (
    0xFFFFFFFFFFFFFFFF if ctypes.sizeof(ctypes.c_void_p) == 8 else 0xFFFFFFFF
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_DUP_HANDLE = 0x0040
_DUPLICATE_SAME_ACCESS = 0x00000002

_FILE_READ_ATTRIBUTES = 0x0080
_FILE_SHARE_ALL = 0x0007
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_TYPE_DISK = 0x0001

_FILE_WRITE_DATA = 0x00000002
_FILE_APPEND_DATA = 0x00000004
_GENERIC_WRITE = 0x40000000
_WRITE_ACCESS_MASK = _FILE_WRITE_DATA | _FILE_APPEND_DATA | _GENERIC_WRITE

# 已知容易在同步命名管道上挂起的典型句柄访问掩码（兜底筛除；主力靠 GetFileType == FILE_TYPE_DISK）
_SUSPECT_PIPE_MASKS = frozenset((0x0012019F, 0x00120189, 0x001A019F, 0x00120089))

_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_SYSTEM_PROCESS_INFORMATION_CLASS = 5
_SYSTEM_EXTENDED_HANDLE_INFORMATION_CLASS = 64
_FILE_PROCESS_IDS_USING_FILE_INFO_CLASS = 47

# ETW
_WNODE_FLAG_TRACED_GUID = 0x00020000
_EVENT_TRACE_REAL_TIME_MODE = 0x00000100
_PROCESS_TRACE_MODE_REAL_TIME = 0x00000100
_PROCESS_TRACE_MODE_EVENT_RECORD = 0x10000000
_EVENT_TRACE_CONTROL_QUERY = 0
_EVENT_TRACE_CONTROL_STOP = 1
_EVENT_TRACE_CONTROL_FLUSH = 3
_EVENT_CONTROL_CODE_ENABLE_PROVIDER = 1
_TRACE_LEVEL_VERBOSE = 5
_ERROR_WMI_INSTANCE_NOT_FOUND = 4201

# Microsoft-Windows-Kernel-File 关键字（按本机 wevtutil / TDH Manifest 实测核验）：
# 0x80=CREATE, 0x400=DELETE_PATH（不订阅！）, 0x800=RENAME_SETLINK_PATH, 0x1000=CREATE_NEW_FILE
_KW_CREATE = 0x80
_KW_RENAME_SETLINK_PATH = 0x800
_KW_CREATE_NEW_FILE = 0x1000
_ETW_KEYWORDS = _KW_CREATE | _KW_RENAME_SETLINK_PATH | _KW_CREATE_NEW_FILE

# Microsoft-Windows-Kernel-File (EventId, Version) -> UserData UTF-16LE 设备路径偏移
# 64 位下 v0 含 8B ThreadId，v1 改为 4B IssuingThreadId；32 位下全部为 24 字节
_EVENT_PATH_OFFSETS_64 = {
    (12, 0): 36,
    (12, 1): 32,
    (30, 0): 36,
    (30, 1): 32,
    (27, 0): 44,
    (27, 1): 40,
    (28, 0): 44,
    (28, 1): 40,
}
_EVENT_PATH_FALLBACK_64 = {
    12: 32,
    30: 32,
    27: 40,
    28: 40,
}
_EVENT_PATH_FALLBACK_32 = {
    12: 24,
    30: 24,
    27: 24,
    28: 24,
}
_WRITE_INTENT_EIDS = frozenset((30, 27, 28))

# 若极罕见情况下 ProcessTrace 线程超时未退出，保留回调引用防 UAF 崩溃
_LEAKED_ETW_CALLBACKS: list[Any] = []

DEFAULT_ETW_SESSION_NAME = "WhoShitsOnMyC_DirWatch"
_MAX_ETW_RECORDS = 8000
_ETW_RECORD_TTL_S = 90.0

# 已知高频只读扫盘/索引进程（仅在同时存在其它真实写入候选时用于降权，绝不瞎删唯一候选）
KNOWN_READONLY_SCANNERS = frozenset(
    (
        "msmpeng.exe",
        "searchindexer.exe",
        "searchprotocolhost.exe",
        "searchfilterhost.exe",
        "tiworker.exe",
        "audiodg.exe",
    )
)


# ---- Win32 结构体定义 ----------------------------------------------------


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.ULONG),
        ("Data2", wintypes.USHORT),
        ("Data3", wintypes.USHORT),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _make_guid(text: str) -> _GUID:
    u = uuid.UUID(text)
    g = _GUID()
    g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
    tail = u.bytes[8:]
    for i in range(8):
        g.Data4[i] = tail[i]
    return g


_KERNEL_FILE_GUID = _make_guid("EDD08927-9CC4-4E65-B970-C2560FB5C289")
_KERNEL_PROCESS_GUID = _make_guid("22FB2CD6-0E7B-422B-A0C7-2FAD1FD0E716")
_KW_PROCESS = 0x10
_DEV_UTF16 = "\\Device\\".encode("utf-16le")


class _WNODE_HEADER(ctypes.Structure):
    _fields_ = [
        ("BufferSize", wintypes.ULONG),
        ("ProviderId", wintypes.ULONG),
        ("HistoricalContext", ctypes.c_uint64),
        ("TimeStamp", ctypes.c_int64),
        ("Guid", _GUID),
        ("ClientContext", wintypes.ULONG),
        ("Flags", wintypes.ULONG),
    ]


class _EVENT_TRACE_PROPERTIES(ctypes.Structure):
    _fields_ = [
        ("Wnode", _WNODE_HEADER),
        ("BufferSize", wintypes.ULONG),
        ("MinimumBuffers", wintypes.ULONG),
        ("MaximumBuffers", wintypes.ULONG),
        ("MaximumFileSize", wintypes.ULONG),
        ("LogFileMode", wintypes.ULONG),
        ("FlushTimer", wintypes.ULONG),
        ("EnableFlags", wintypes.ULONG),
        ("AgeLimit", wintypes.LONG),
        ("NumberOfBuffers", wintypes.ULONG),
        ("FreeBuffers", wintypes.ULONG),
        ("EventsLost", wintypes.ULONG),
        ("BuffersWritten", wintypes.ULONG),
        ("LogBuffersLost", wintypes.ULONG),
        ("RealTimeBuffersLost", wintypes.ULONG),
        ("LoggerThreadId", wintypes.HANDLE),
        ("LogFileNameOffset", wintypes.ULONG),
        ("LoggerNameOffset", wintypes.ULONG),
    ]


class _EVENT_DESCRIPTOR(ctypes.Structure):
    _fields_ = [
        ("Id", wintypes.USHORT),
        ("Version", ctypes.c_ubyte),
        ("Channel", ctypes.c_ubyte),
        ("Level", ctypes.c_ubyte),
        ("Opcode", ctypes.c_ubyte),
        ("Task", wintypes.USHORT),
        ("Keyword", ctypes.c_uint64),
    ]


class _EVENT_HEADER(ctypes.Structure):
    _fields_ = [
        ("Size", wintypes.USHORT),
        ("HeaderType", wintypes.USHORT),
        ("Flags", wintypes.USHORT),
        ("EventProperty", wintypes.USHORT),
        ("ThreadId", wintypes.ULONG),
        ("ProcessId", wintypes.ULONG),
        ("TimeStamp", ctypes.c_int64),
        ("ProviderId", _GUID),
        ("EventDescriptor", _EVENT_DESCRIPTOR),
        ("KernelTime", wintypes.ULONG),
        ("UserTime", wintypes.ULONG),
        ("ActivityId", _GUID),
    ]


class _ETW_BUFFER_CONTEXT(ctypes.Structure):
    _fields_ = [
        ("ProcessorNumber", ctypes.c_ubyte),
        ("Alignment", ctypes.c_ubyte),
        ("LoggerId", wintypes.USHORT),
    ]


class _EVENT_RECORD(ctypes.Structure):
    _fields_ = [
        ("EventHeader", _EVENT_HEADER),
        ("BufferContext", _ETW_BUFFER_CONTEXT),
        ("ExtendedDataCount", wintypes.USHORT),
        ("UserDataLength", wintypes.USHORT),
        ("ExtendedData", ctypes.c_void_p),
        ("UserData", ctypes.c_void_p),
        ("UserContext", ctypes.c_void_p),
    ]


_EVENT_RECORD_CALLBACK = (
    ctypes.WINFUNCTYPE(None, ctypes.POINTER(_EVENT_RECORD))
    if os.name == "nt"
    else None
)
_EVENT_BUFFER_CALLBACK = (
    ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
    if os.name == "nt"
    else None
)


class _TRACE_LOGFILE_HEADER(ctypes.Structure):
    _fields_ = [
        ("BufferSize", wintypes.ULONG),
        ("Version", wintypes.ULONG),
        ("ProviderVersion", wintypes.ULONG),
        ("NumberOfProcessors", wintypes.ULONG),
        ("EndTime", ctypes.c_int64),
        ("TimerResolution", wintypes.ULONG),
        ("MaximumFileSize", wintypes.ULONG),
        ("LogFileMode", wintypes.ULONG),
        ("BuffersWritten", wintypes.ULONG),
        ("StartBuffers", wintypes.ULONG),
        ("PointerSize", wintypes.ULONG),
        ("EventsLost", wintypes.ULONG),
        ("CpuSpeedInMHz", wintypes.ULONG),
        ("LoggerName", wintypes.LPWSTR),
        ("LogFileName", wintypes.LPWSTR),
        ("TimeZone", ctypes.c_ubyte * 172),
        ("BootTime", ctypes.c_int64),
        ("PerfFreq", ctypes.c_int64),
        ("StartTime", ctypes.c_int64),
        ("ReservedFlags", wintypes.ULONG),
        ("BuffersLost", wintypes.ULONG),
    ]


class _EVENT_TRACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("Size", wintypes.USHORT),
        ("FieldTypeFlags", wintypes.USHORT),
        ("Version", wintypes.ULONG),
        ("ThreadId", wintypes.ULONG),
        ("ProcessId", wintypes.ULONG),
        ("TimeStamp", ctypes.c_int64),
        ("Guid", _GUID),
        ("KernelTime", wintypes.ULONG),
        ("UserTime", wintypes.ULONG),
    ]


class _EVENT_TRACE(ctypes.Structure):
    _fields_ = [
        ("Header", _EVENT_TRACE_HEADER),
        ("InstanceId", wintypes.ULONG),
        ("ParentInstanceId", wintypes.ULONG),
        ("ParentGuid", _GUID),
        ("MofData", ctypes.c_void_p),
        ("MofLength", wintypes.ULONG),
        ("BufferContext", _ETW_BUFFER_CONTEXT),
    ]


class _EVENT_TRACE_LOGFILEW(ctypes.Structure):
    _fields_ = [
        ("LogFileName", wintypes.LPWSTR),
        ("LoggerName", wintypes.LPWSTR),
        ("CurrentTime", ctypes.c_int64),
        ("BuffersRead", wintypes.ULONG),
        ("ProcessTraceMode", wintypes.ULONG),
        ("CurrentEvent", _EVENT_TRACE),
        ("LogfileHeader", _TRACE_LOGFILE_HEADER),
        ("BufferCallback", _EVENT_BUFFER_CALLBACK or ctypes.c_void_p),
        ("BufferSize", wintypes.ULONG),
        ("Filled", wintypes.ULONG),
        ("EventsLost", wintypes.ULONG),
        ("EventRecordCallback", _EVENT_RECORD_CALLBACK or ctypes.c_void_p),
        ("IsKernelTrace", wintypes.ULONG),
        ("Context", ctypes.c_void_p),
    ]


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


class _SYSTEM_PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("NextEntryOffset", wintypes.ULONG),
        ("NumberOfThreads", wintypes.ULONG),
        ("WorkingSetPrivateSize", ctypes.c_int64),
        ("HardFaultCount", wintypes.ULONG),
        ("NumberOfThreadsHighWatermark", wintypes.ULONG),
        ("CycleTime", ctypes.c_uint64),
        ("CreateTime", ctypes.c_int64),
        ("UserTime", ctypes.c_int64),
        ("KernelTime", ctypes.c_int64),
        ("ImageName", _UNICODE_STRING),
        ("BasePriority", ctypes.c_long),
        ("UniqueProcessId", ctypes.c_void_p),
        ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ("HandleCount", wintypes.ULONG),
        ("SessionId", wintypes.ULONG),
        ("UniqueProcessKey", ctypes.c_size_t),
        ("PeakVirtualSize", ctypes.c_size_t),
        ("VirtualSize", ctypes.c_size_t),
        ("PageFaultCount", wintypes.ULONG),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivatePageCount", ctypes.c_size_t),
        ("ReadOperationCount", ctypes.c_int64),
        ("WriteOperationCount", ctypes.c_int64),
        ("OtherOperationCount", ctypes.c_int64),
        ("ReadTransferCount", ctypes.c_int64),
        ("WriteTransferCount", ctypes.c_int64),
        ("OtherTransferCount", ctypes.c_int64),
    ]


class _SYSTEM_HANDLE_TABLE_ENTRY_INFO_EX(ctypes.Structure):
    _fields_ = [
        ("Object", ctypes.c_void_p),
        ("UniqueProcessId", ctypes.c_size_t),
        ("HandleValue", ctypes.c_size_t),
        ("GrantedAccess", wintypes.ULONG),
        ("CreatorBackTraceIndex", wintypes.USHORT),
        ("ObjectTypeIndex", wintypes.USHORT),
        ("HandleAttributes", wintypes.ULONG),
        ("Reserved", wintypes.ULONG),
    ]


class _IO_STATUS_BLOCK(ctypes.Structure):
    _fields_ = [
        ("Status", ctypes.c_void_p),
        ("Information", ctypes.c_size_t),
    ]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", wintypes.FILETIME),
        ("ftLastAccessTime", wintypes.FILETIME),
        ("ftLastWriteTime", wintypes.FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


# ---- 线程安全私有 WinDLL 缓存 --------------------------------------------

_WIN_LOCK = threading.Lock()
_WIN_LIBS: dict[str, Any] | None = None


def _get_win_libs() -> dict[str, Any]:
    """惰性初始化并缓存私有 Win32/NT/CRT 库句柄与完整 64 位签名。"""
    global _WIN_LIBS
    libs = _WIN_LIBS
    if libs is not None:
        return libs
    with _WIN_LOCK:
        if _WIN_LIBS is not None:
            return _WIN_LIBS
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        nt = ctypes.WinDLL("ntdll", use_last_error=True)
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        try:
            crt = ctypes.CDLL("ucrtbase")
        except OSError:
            crt = ctypes.CDLL("msvcrt")

        # kernel32
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.QueryDosDeviceW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        k32.QueryDosDeviceW.restype = wintypes.DWORD
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.GetFileInformationByHandle.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
        ]
        k32.GetFileInformationByHandle.restype = wintypes.BOOL
        k32.GetFileType.argtypes = [wintypes.HANDLE]
        k32.GetFileType.restype = wintypes.DWORD
        k32.GetCurrentThread.argtypes = []
        k32.GetCurrentThread.restype = wintypes.HANDLE
        k32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
        k32.CancelSynchronousIo.restype = wintypes.BOOL
        k32.DuplicateHandle.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        k32.DuplicateHandle.restype = wintypes.BOOL

        # ntdll
        nt.NtQuerySystemInformation.argtypes = [
            wintypes.ULONG,
            ctypes.c_void_p,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]
        nt.NtQuerySystemInformation.restype = ctypes.c_long
        nt.NtQueryInformationFile.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_IO_STATUS_BLOCK),
            ctypes.c_void_p,
            wintypes.ULONG,
            wintypes.ULONG,
        ]
        nt.NtQueryInformationFile.restype = ctypes.c_long

        # advapi32 ETW
        adv.StartTraceW.argtypes = [
            ctypes.POINTER(ctypes.c_uint64),
            wintypes.LPCWSTR,
            ctypes.c_void_p,
        ]
        adv.StartTraceW.restype = wintypes.ULONG
        adv.ControlTraceW.argtypes = [
            ctypes.c_uint64,
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            wintypes.ULONG,
        ]
        adv.ControlTraceW.restype = wintypes.ULONG
        adv.EnableTraceEx2.argtypes = [
            ctypes.c_uint64,
            ctypes.POINTER(_GUID),
            wintypes.ULONG,
            ctypes.c_ubyte,
            ctypes.c_uint64,
            ctypes.c_uint64,
            wintypes.ULONG,
            ctypes.c_void_p,
        ]
        adv.EnableTraceEx2.restype = wintypes.ULONG
        adv.OpenTraceW.argtypes = [ctypes.POINTER(_EVENT_TRACE_LOGFILEW)]
        adv.OpenTraceW.restype = ctypes.c_uint64
        adv.ProcessTrace.argtypes = [
            ctypes.POINTER(ctypes.c_uint64),
            wintypes.ULONG,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        adv.ProcessTrace.restype = wintypes.ULONG
        adv.CloseTrace.argtypes = [ctypes.c_uint64]
        adv.CloseTrace.restype = wintypes.ULONG

        # crt _wcsnicmp
        crt._wcsnicmp.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_size_t]
        crt._wcsnicmp.restype = ctypes.c_int

        _WIN_LIBS = {"k32": k32, "nt": nt, "adv": adv, "crt": crt}
        return _WIN_LIBS


# ---- 进程信息缓存与 I/O 快照 ---------------------------------------------


def _filetime_u64(ft: wintypes.FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def snapshot_process_write_bytes() -> dict[int, tuple[str, int, int]]:
    """返回全机各进程 ``{pid: (image_name, write_transfer_bytes, create_time)}``（普通权限可用）。"""
    if os.name != "nt":
        return {}
    try:
        nt = _get_win_libs()["nt"]
        size = 1024 * 1024
        buf = None
        for _ in range(6):
            buf = (ctypes.c_ubyte * size)()
            ret_len = wintypes.ULONG(0)
            st = nt.NtQuerySystemInformation(
                _SYSTEM_PROCESS_INFORMATION_CLASS,
                buf,
                size,
                ctypes.byref(ret_len),
            )
            if st == 0:
                break
            if (st & 0xFFFFFFFF) == _STATUS_INFO_LENGTH_MISMATCH:
                size = max(size * 2, int(ret_len.value) + 65536)
                continue
            return {}
        else:
            return {}
        buf_len = len(buf)
        struct_sz = ctypes.sizeof(_SYSTEM_PROCESS_INFORMATION)
        base = ctypes.addressof(buf)
        off = 0
        out: dict[int, tuple[str, int, int]] = {}
        while off + struct_sz <= buf_len:
            info = _SYSTEM_PROCESS_INFORMATION.from_address(base + off)
            pid = int(info.UniqueProcessId or 0)
            if pid > 0:
                name = ""
                if info.ImageName.Buffer and info.ImageName.Length:
                    # 校验指针落在当前缓冲范围内，防脏数据越界
                    name_ptr = int(info.ImageName.Buffer)
                    name_bytes = int(info.ImageName.Length)
                    if base <= name_ptr and name_ptr + name_bytes <= base + buf_len:
                        name = ctypes.wstring_at(name_ptr, name_bytes // 2)
                out[pid] = (
                    name,
                    max(0, int(info.WriteTransferCount)),
                    int(info.CreateTime),
                )
            step = int(info.NextEntryOffset)
            if step <= 0 or off + step > buf_len:
                break
            off += step
        return out
    except Exception as exc:  # noqa: BLE001
        applog.debug(f"snapshot_process_write_bytes failed: {exc}")
        return {}


class ProcessInfoCache:
    """带启动时间校验的进程名称与可执行文件路径缓存（防 PID 复用串号）。"""

    def __init__(self, *, max_entries: int = 2048, refresh_ttl_s: float = 2.5) -> None:
        self._lock = threading.Lock()
        self._max = max(64, int(max_entries))
        self._ttl = max(0.3, float(refresh_ttl_s))
        # pid -> (name, exe, create_time_u64, checked_mono)
        self._cache: collections.OrderedDict[int, tuple[str, str, int, float]] = (
            collections.OrderedDict()
        )
        # pid -> (name, create_time_u64)，严格绑定 ctime 防止 PID 复用串号
        self._fallback_names: dict[int, tuple[str, int]] = {}

    def _get_fallback_locked(self, pid: int, expected_ctime: int = 0) -> str:
        fb = self._fallback_names.get(pid)
        if fb is None:
            return ""
        fb_name, fb_ctime = fb
        if expected_ctime > 0:
            # 期望启动时间明确指定时，仅允许 ctime 严格一致的兜底名，杜绝复用串号
            if fb_ctime > 0 and fb_ctime == expected_ctime:
                return fb_name
            return ""
        return fb_name

    def seed_fallback_names(self, snap: dict[int, tuple[Any, ...]]) -> None:
        if not snap:
            return
        with self._lock:
            for pid, entry in snap.items():
                name = str(entry[0] or "") if entry else ""
                ctime = int(entry[2]) if len(entry) >= 3 else 0
                if name:
                    pid_i = int(pid)
                    self._fallback_names[pid_i] = (name, ctime)
                    old = self._cache.get(pid_i)
                    # 若同一 PID 的启动时间已变化，立即淘汰过期缓存防串号
                    if old is not None and ctime > 0 and old[2] > 0 and old[2] != ctime:
                        self._cache.pop(pid_i, None)
            if len(self._fallback_names) > self._max * 2:
                self._fallback_names = {
                    int(p): (str(e[0]), int(e[2]) if len(e) >= 3 else 0)
                    for p, e in snap.items()
                    if e and e[0]
                }

    def _query_live(self, pid: int) -> tuple[str, str, int] | None:
        if os.name != "nt" or pid <= 0:
            return None
        if pid == 4:
            return ("System", "", 0)
        try:
            k32 = _get_win_libs()["k32"]
            h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return None
            try:
                ct = wintypes.FILETIME()
                et = wintypes.FILETIME()
                kt = wintypes.FILETIME()
                ut = wintypes.FILETIME()
                ctime = 0
                if k32.GetProcessTimes(
                    h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)
                ):
                    ctime = _filetime_u64(ct)
                buf_len = wintypes.DWORD(1024)
                buf = ctypes.create_unicode_buffer(1024)
                exe = ""
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(buf_len)):
                    exe = buf.value
                name = os.path.basename(exe) if exe else ""
                return (name, exe, ctime)
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return None

    def get_cached(self, pid: int) -> tuple[str, str] | None:
        """零系统调用读取已有缓存（供高并发回调内使用）。"""
        pid = int(pid or 0)
        if pid <= 0:
            return None
        if pid == 4:
            return ("System", "")
        with self._lock:
            hit = self._cache.get(pid)
            if hit is not None and hit[0]:
                return (hit[0], hit[1])
            fb = self._get_fallback_locked(pid, 0)
            if fb:
                return (fb, "")
        return None

    def warm(self, pid: int) -> tuple[str, str]:
        """在事件命中时轻量预热进程信息（短 TTL 内跳过重复系统调用）。"""
        pid = int(pid or 0)
        if pid <= 0:
            return ("", "")
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(pid)
            if hit is not None and (now - hit[3]) < self._ttl and hit[0]:
                return (hit[0], hit[1])
        return self.resolve(pid)

    def record_started(
        self,
        pid: int,
        name: str,
        exe: str = "",
        *,
        create_time: int = 0,
    ) -> None:
        """由 Kernel-Process ETW 进程启动事件注入进程名与路径，确保短命进程退出后仍可精准识别。"""
        pid = int(pid or 0)
        if pid <= 0:
            return
        clean_exe = str(exe or "").strip()
        clean_name = str(name or "").strip() or (os.path.basename(clean_exe) if clean_exe else "")
        if not clean_name:
            return
        now = time.monotonic()
        ct_int = int(create_time or 0)
        with self._lock:
            self._cache[pid] = (clean_name, clean_exe, ct_int, now)
            self._cache.move_to_end(pid)
            while len(self._cache) > self._max:
                self._cache.popitem(last=False)
            self._fallback_names[pid] = (clean_name, ct_int)

    def resolve(
        self,
        pid: int,
        *,
        fallback_name: str = "",
        expected_ctime: int = 0,
    ) -> tuple[str, str]:
        """解析 ``(name, exe)``；若提供 ``expected_ctime`` 则校验启动时间防 PID 复用串号。"""
        pid = int(pid or 0)
        if pid <= 0:
            return (fallback_name or "unknown", "")
        if pid == 4:
            return ("System", "")
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(pid)
            if cached is not None and (now - cached[3]) < self._ttl:
                if expected_ctime <= 0 or (cached[2] > 0 and cached[2] == expected_ctime):
                    self._cache.move_to_end(pid)
                    return (cached[0] or fallback_name or f"pid {pid}", cached[1])

        live = self._query_live(pid)
        with self._lock:
            if live is not None:
                name, exe, ctime = live
                # 若调用方给了期望启动时间且存活进程已换人（PID 复用），绝不误用新进程或无 ctime 兜底名
                if expected_ctime > 0 and ctime > 0 and ctime != expected_ctime:
                    fb = fallback_name or self._get_fallback_locked(pid, expected_ctime)
                    return (fb or f"pid {pid}", "")
                if not name:
                    name = (
                        fallback_name
                        or self._get_fallback_locked(pid, expected_ctime)
                        or f"pid {pid}"
                    )
                self._cache[pid] = (name, exe, ctime, now)
                self._cache.move_to_end(pid)
                while len(self._cache) > self._max:
                    self._cache.popitem(last=False)
                return (name, exe)
            # 进程可能已退出或受保护无法打开：优先用 ctime 匹配的缓存
            cached2 = self._cache.get(pid)
            if cached2 is not None:
                if expected_ctime <= 0 or (cached2[2] > 0 and cached2[2] == expected_ctime):
                    return (cached2[0] or fallback_name or f"pid {pid}", cached2[1])
            fb = fallback_name or self._get_fallback_locked(pid, expected_ctime)
            if fb:
                return (fb, "")
        return (f"pid {pid}", "")


# ---- 路径与设备前缀转换 --------------------------------------------------


def _drive_to_device(drive: str) -> str:
    if os.name != "nt" or not drive:
        return ""
    try:
        k32 = _get_win_libs()["k32"]
        buf = ctypes.create_unicode_buffer(1024)
        n = k32.QueryDosDeviceW(drive, buf, 1024)
        if n > 0:
            return buf.value.rstrip("\\")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _build_device_to_drive_map() -> dict[str, str]:
    """构建 ``{\\device\\harddiskvolumeX: 'C:'}`` 映射表，供将内核设备路径还原为 DOS 路径。"""
    if os.name != "nt":
        return {}
    mapping: dict[str, str] = {}
    for code in range(ord("A"), ord("Z") + 1):
        drv = f"{chr(code)}:"
        dev = _drive_to_device(drv)
        if dev:
            mapping[dev.casefold()] = drv
    return mapping


def _strip_extended_prefix(path: str) -> str:
    """剥离 ``\\\\?\\`` 扩展长路径前缀，便于盘符解析。"""
    s = str(path or "").strip()
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s


def _resolve_dos_to_device(path: str) -> str:
    """将 DOS 路径转换为内核设备路径，兼容 ``\\\\?\\`` 与 ``subst`` 虚拟盘（``\\??\\X:\\...``）。"""
    cur = _strip_extended_prefix(path)
    for _ in range(3):
        drive, rest = os.path.splitdrive(cur)
        if not drive or drive.startswith("\\\\"):
            return ""
        dev = _drive_to_device(drive)
        if not dev:
            return ""
        rest_clean = rest.replace("/", "\\").rstrip("\\")
        if dev.startswith("\\??\\"):
            # subst 虚拟盘：将 \??\D:\foo 拼上 rest 后再解析一层真实盘符
            cur = dev[4:].rstrip("\\") + rest_clean
            continue
        return f"{dev}{rest_clean}"
    return ""


def _device_path_to_dos(dev_path: str, dev_map: dict[str, str]) -> str:
    if not dev_path:
        return ""
    low = dev_path.casefold()
    for dev_pref, drv in dev_map.items():
        if low.startswith(dev_pref + "\\"):
            return drv + dev_path[len(dev_pref) :]
    # 遇到热插拔新卷时惰性刷新一次映射表
    fresh = _build_device_to_drive_map()
    if fresh:
        dev_map.clear()
        dev_map.update(fresh)
        for dev_pref, drv in dev_map.items():
            if low.startswith(dev_pref + "\\"):
                return drv + dev_path[len(dev_pref) :]
    return dev_path


def path_to_device_prefixes(path: str) -> list[tuple[str, str]]:
    """将目录路径转为 ``[(device_prefix_with_slash, dos_root_no_slash), ...]``。

    若目录或其父路径包含目录联接/符号链接/subst，同时返回原路径与 ``realpath`` 对应的前缀，
    确保内核事件无论走哪种路径都能命中并还原回监控目录口径。
    """
    raw = _strip_extended_prefix(path)
    if os.name != "nt" or not raw:
        return []
    candidates: list[str] = []
    abs_p = _strip_extended_prefix(os.path.abspath(raw)).rstrip("\\/")
    candidates.append(abs_p)
    try:
        real_p = _strip_extended_prefix(os.path.realpath(abs_p)).rstrip("\\/")
        if real_p and os.path.normcase(real_p) != os.path.normcase(abs_p):
            candidates.append(real_p)
    except OSError:
        pass

    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for p in candidates:
        dev_full = _resolve_dos_to_device(p)
        if not dev_full:
            continue
        dev_prefix = f"{dev_full}\\"
        key = dev_prefix.casefold()
        if key in seen:
            continue
        seen.add(key)
        # 还原映射一律指向逻辑监控根（abs_p），便于与 ReadDirectoryChangesW 路径统一比对
        out.append((dev_prefix, abs_p))
    return out


# ---- 管理员精简 ETW 追踪器 -----------------------------------------------


class KernelFileEtwTracer:
    """管理员精简版 ``Microsoft-Windows-Kernel-File`` 实时追踪器。

    - 仅订阅 ``Create (0x80) | Rename (0x400) | CreateNewFile (0x1000)``；
    - 回调内直接用 ``_wcsnicmp`` 对不可变前缀元组过滤，不命中监控目录零字符串分配；
    - 支持 ``set_watch_roots`` 运行期热更新，``stop()`` 彻底销毁内核会话零残留。
    """

    def __init__(
        self,
        proc_cache: ProcessInfoCache,
        *,
        session_name: str = DEFAULT_ETW_SESSION_NAME,
        max_records: int = _MAX_ETW_RECORDS,
        record_ttl_s: float = _ETW_RECORD_TTL_S,
    ) -> None:
        self._proc_cache = proc_cache
        self._session_name = str(session_name or DEFAULT_ETW_SESSION_NAME)
        self._max_records = max(256, int(max_records))
        self._record_ttl_s = max(5.0, float(record_ttl_s))
        self._lock = threading.Lock()
        self._rec_lock = threading.Lock()
        # 不可变元组：(dev_prefix, len_chars, len_bytes, dos_root)
        self._prefixes: tuple[tuple[str, int, int, str], ...] = ()
        # (mono_ts, norm_dos_path, pid, is_write_intent, eid, proc_name, proc_exe)
        self._records: collections.deque[
            tuple[float, str, int, bool, int, str, str]
        ] = collections.deque(maxlen=self._max_records)
        self._session_handle: int = 0
        self._trace_handle: int = 0
        self._thread: threading.Thread | None = None
        self._callback_ref: Any = None
        self._buf_callback_ref: Any = None
        self._buf_cond = threading.Condition()
        self._buffer_seq: int = 0
        self._started = False
        self._matched_count = 0
        self._total_count = 0

    @property
    def started(self) -> bool:
        return self._started

    @property
    def session_name(self) -> str:
        return self._session_name

    def set_watch_roots(self, paths: list[str]) -> None:
        """热更新监控目录前缀表（原子替换不可变元组，回调无锁读取）。"""
        entries: list[tuple[str, int, int, str]] = []
        seen: set[str] = set()
        for p in paths or ():
            for dev_prefix, dos_root in path_to_device_prefixes(p):
                key = dev_prefix.casefold()
                if key in seen:
                    continue
                seen.add(key)
                entries.append(
                    (dev_prefix, len(dev_prefix), len(dev_prefix) * 2, dos_root)
                )
        # 更长的前缀排在前面，嵌套目录优先归属最具体根
        entries.sort(key=lambda item: item[1], reverse=True)
        self._prefixes = tuple(entries)

    def _make_props(self) -> tuple[Any, _EVENT_TRACE_PROPERTIES]:
        buf_size = ctypes.sizeof(_EVENT_TRACE_PROPERTIES) + 1024
        raw = (ctypes.c_ubyte * buf_size)()
        p = _EVENT_TRACE_PROPERTIES.from_buffer(raw)
        p.Wnode.BufferSize = buf_size
        p.Wnode.Flags = _WNODE_FLAG_TRACED_GUID
        p.Wnode.ClientContext = 1
        p.BufferSize = 64
        p.MinimumBuffers = 4
        p.MaximumBuffers = 32
        p.LogFileMode = _EVENT_TRACE_REAL_TIME_MODE
        p.FlushTimer = 1
        p.LoggerNameOffset = ctypes.sizeof(_EVENT_TRACE_PROPERTIES)
        return raw, p

    def _stop_handles_unlocked(
        self,
        h_trace: int,
        h_sess: int,
        th: threading.Thread | None,
        cb_ref: Any,
        buf_cb_ref: Any = None,
    ) -> None:
        """在锁外按安全顺序停止 ETW 会话并回收消费线程（超时存活时不释放回调防 UAF）。"""
        if os.name == "nt" and (h_sess or h_trace):
            try:
                adv = _get_win_libs()["adv"]
                # 先 STOP 刷出缓冲并通知消费者结束，再 CloseTrace 打断等待
                if h_sess:
                    raw_stop, _ = self._make_props()
                    adv.ControlTraceW(
                        h_sess, self._session_name, raw_stop, _EVENT_TRACE_CONTROL_STOP
                    )
                if h_trace:
                    adv.CloseTrace(h_trace)
            except Exception as exc:  # noqa: BLE001
                applog.debug(f"dir_watch ETW stop cleanup: {exc}")
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3.0)
        if th is not None and th.is_alive():
            if cb_ref is not None:
                _LEAKED_ETW_CALLBACKS.append(cb_ref)
            if buf_cb_ref is not None:
                _LEAKED_ETW_CALLBACKS.append(buf_cb_ref)

    def start(self, watch_roots: list[str] | None = None) -> bool:
        """启动实时 ETW 会话；非 Windows 或权限不足返回 False。"""
        if os.name != "nt" or _EVENT_RECORD_CALLBACK is None:
            return False
        cleanup_args: tuple[int, int, threading.Thread | None, Any, Any] | None = None
        with self._lock:
            if watch_roots is not None:
                self.set_watch_roots(watch_roots)
            if self._started:
                return True
            h_sess_val = 0
            h_trace_val = 0
            th_started: threading.Thread | None = None
            cb_created: Any = None
            buf_cb_created: Any = None
            try:
                libs = _get_win_libs()
                adv = libs["adv"]
                wcsnicmp = libs["crt"]._wcsnicmp
                is_64 = ctypes.sizeof(ctypes.c_void_p) == 8

                # 先清理上次进程强杀可能残留的同名会话
                raw_stop, _ = self._make_props()
                adv.ControlTraceW(0, self._session_name, raw_stop, _EVENT_TRACE_CONTROL_STOP)

                raw_start, _ = self._make_props()
                h_sess = ctypes.c_uint64(0)
                rc = int(
                    adv.StartTraceW(ctypes.byref(h_sess), self._session_name, raw_start)
                )
                if rc != 0:
                    applog.warn(f"dir_watch ETW StartTraceW failed: rc={rc}")
                    return False
                h_sess_val = int(h_sess.value)

                rc_en = int(
                    adv.EnableTraceEx2(
                        h_sess_val,
                        ctypes.byref(_KERNEL_FILE_GUID),
                        _EVENT_CONTROL_CODE_ENABLE_PROVIDER,
                        _TRACE_LEVEL_VERBOSE,
                        _ETW_KEYWORDS,
                        0,
                        0,
                        None,
                    )
                )
                if rc_en != 0:
                    cleanup_args = (0, h_sess_val, None, None, None)
                    applog.warn(f"dir_watch ETW EnableTraceEx2 failed: rc={rc_en}")
                else:
                    # 同会话顺带订阅进程启动事件（全机每秒约 0~2 条，几乎零开销），
                    # 确保毫秒级写完即退的短命进程在缓冲刷出时依然能拿到完整程序名与路径。
                    adv.EnableTraceEx2(
                        h_sess_val,
                        ctypes.byref(_KERNEL_PROCESS_GUID),
                        _EVENT_CONTROL_CODE_ENABLE_PROVIDER,
                        _TRACE_LEVEL_VERBOSE,
                        _KW_PROCESS,
                        0,
                        0,
                        None,
                    )

                    dev_to_drive = _build_device_to_drive_map()
                    proc_prov_d1 = int(_KERNEL_PROCESS_GUID.Data1)
                    file_prov_d1 = int(_KERNEL_FILE_GUID.Data1)
                    self_ref = self

                    @_EVENT_RECORD_CALLBACK
                    def _on_record(rec_ptr) -> None:
                        try:
                            rec = rec_ptr.contents
                            prov_d1 = int(rec.EventHeader.ProviderId.Data1)
                            eid = int(rec.EventHeader.EventDescriptor.Id)
                            if prov_d1 == proc_prov_d1:
                                if eid == 1:
                                    ud = rec.UserData
                                    ulen = int(rec.UserDataLength)
                                    if ud and ulen >= 16:
                                        raw = ctypes.string_at(ud, ulen)
                                        started_pid = int.from_bytes(raw[0:4], "little")
                                        ctime = int.from_bytes(raw[4:12], "little")
                                        dpos = raw.find(_DEV_UTF16)
                                        if started_pid > 0 and dpos >= 0:
                                            img_dev = (
                                                raw[dpos:]
                                                .decode("utf-16le", errors="ignore")
                                                .split("\x00", 1)[0]
                                            )
                                            dos_exe = _device_path_to_dos(img_dev, dev_to_drive)
                                            self_ref._proc_cache.record_started(
                                                started_pid,
                                                os.path.basename(dos_exe),
                                                dos_exe,
                                                create_time=ctime,
                                            )
                                return
                            if prov_d1 != file_prov_d1:
                                return
                            prefixes = self_ref._prefixes
                            if not prefixes:
                                return
                            if is_64:
                                ver = int(rec.EventHeader.EventDescriptor.Version)
                                off = _EVENT_PATH_OFFSETS_64.get(
                                    (eid, ver), _EVENT_PATH_FALLBACK_64.get(eid)
                                )
                            else:
                                off = _EVENT_PATH_FALLBACK_32.get(eid)
                            if off is None:
                                return
                            ud = rec.UserData
                            ulen = int(rec.UserDataLength)
                            if not ud or ulen <= off + 2:
                                return
                            path_ptr = ud + off
                            matched_entry = None
                            for entry in prefixes:
                                if (
                                    ulen >= off + entry[2]
                                    and wcsnicmp(path_ptr, entry[0], entry[1]) == 0
                                ):
                                    matched_entry = entry
                                    break
                            if matched_entry is None:
                                return
                            max_chars = (ulen - off) // 2
                            raw_str = ctypes.wstring_at(path_ptr, max_chars)
                            nul = raw_str.find("\x00")
                            dev_path = raw_str[:nul] if nul >= 0 else raw_str
                            if len(dev_path) <= matched_entry[1]:
                                return
                            rel_part = dev_path[matched_entry[1] :].lstrip("\\")
                            if not rel_part:
                                return
                            dos_path = os.path.normcase(
                                os.path.join(matched_entry[3], rel_part)
                            )
                            pid = int(rec.EventHeader.ProcessId)
                            now_m = time.monotonic()
                            is_write = eid in _WRITE_INTENT_EIDS
                            # 立即绑定捕获瞬间的进程身份（优先走缓存，未命中再短查询）
                            pname, pexe = ("", "")
                            if pid > 0:
                                cached_p = self_ref._proc_cache.get_cached(pid)
                                if cached_p is not None:
                                    pname, pexe = cached_p
                                else:
                                    pname, pexe = self_ref._proc_cache.warm(pid)
                            with self_ref._rec_lock:
                                self_ref._records.append(
                                    (now_m, dos_path, pid, is_write, eid, pname, pexe)
                                )
                                self_ref._matched_count += 1
                                self_ref._total_count += 1
                        except Exception:  # noqa: BLE001
                            # 回调中绝不能向原生 ProcessTrace 抛出 Python 异常
                            return

                    cb_created = _on_record

                    @_EVENT_BUFFER_CALLBACK
                    def _on_buffer(_logfile_ptr) -> int:
                        try:
                            with self_ref._buf_cond:
                                self_ref._buffer_seq += 1
                                self_ref._buf_cond.notify_all()
                        except Exception:  # noqa: BLE001
                            pass
                        return 1

                    buf_cb_created = _on_buffer
                    lf = _EVENT_TRACE_LOGFILEW()
                    lf.LoggerName = self._session_name
                    lf.ProcessTraceMode = (
                        _PROCESS_TRACE_MODE_REAL_TIME | _PROCESS_TRACE_MODE_EVENT_RECORD
                    )
                    lf.EventRecordCallback = _on_record
                    lf.BufferCallback = _on_buffer
                    h_trace_val = int(adv.OpenTraceW(ctypes.byref(lf)))
                    if h_trace_val == _INVALID_PROCESSTRACE_HANDLE or h_trace_val == 0:
                        h_trace_val = 0
                        cleanup_args = (0, h_sess_val, None, None, None)
                        applog.warn("dir_watch ETW OpenTraceW failed")
                    else:
                        self._callback_ref = cb_created
                        self._buf_callback_ref = buf_cb_created
                        self._session_handle = h_sess_val
                        self._trace_handle = h_trace_val
                        self._started = True

                        def _consume_loop() -> None:
                            try:
                                arr = ctypes.c_uint64(h_trace_val)
                                adv.ProcessTrace(ctypes.byref(arr), 1, None, None)
                            except Exception as exc:  # noqa: BLE001
                                applog.debug(f"dir_watch ETW ProcessTrace ended: {exc}")

                        th_started = threading.Thread(
                            target=_consume_loop,
                            daemon=True,
                            name=f"wsmc-etw-{self._session_name}",
                        )
                        self._thread = th_started
                        th_started.start()
                        return True
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"dir_watch ETW start failed: {exc}")
                self._started = False
                self._session_handle = 0
                self._trace_handle = 0
                self._thread = None
                self._callback_ref = None
                self._buf_callback_ref = None
                cleanup_args = (h_trace_val, h_sess_val, th_started, cb_created, buf_cb_created)

        if cleanup_args is not None:
            self._stop_handles_unlocked(*cleanup_args)
        return False

    def flush(self, *, wait_timeout_s: float = 0.35) -> bool:
        """主动刷出内核 ETW 缓冲区，并等待实时消费线程完成该批回调交付。"""
        if os.name != "nt":
            return False
        with self._lock:
            h_sess = self._session_handle
            started = self._started
        if not started or not h_sess:
            return False
        try:
            adv = _get_win_libs()["adv"]
            with self._buf_cond:
                seq0 = self._buffer_seq
            raw_f, _ = self._make_props()
            rc = int(
                adv.ControlTraceW(
                    h_sess, self._session_name, raw_f, _EVENT_TRACE_CONTROL_FLUSH
                )
            )
            if rc != 0:
                return False
            timeout = max(0.0, float(wait_timeout_s))
            if timeout > 0.0:
                deadline = time.monotonic() + timeout
                with self._buf_cond:
                    while self._buffer_seq == seq0 and self._started:
                        rem = deadline - time.monotonic()
                        if rem <= 0.0:
                            break
                        self._buf_cond.wait(timeout=rem)
            return True
        except Exception:  # noqa: BLE001
            return False

    def stop(self) -> None:
        """停止实时消费并销毁本实例启动的内核 ETW 会话（幂等、绝不误杀其它实例会话）。"""
        with self._lock:
            h_trace = self._trace_handle
            h_sess = self._session_handle
            th = self._thread
            cb_ref = self._callback_ref
            buf_cb_ref = self._buf_callback_ref
            self._trace_handle = 0
            self._session_handle = 0
            self._thread = None
            self._callback_ref = None
            self._buf_callback_ref = None
            self._started = False
        with self._buf_cond:
            self._buf_cond.notify_all()
        if not h_trace and not h_sess and th is None:
            return
        self._stop_handles_unlocked(h_trace, h_sess, th, cb_ref, buf_cb_ref)

    def query_session_stats(self) -> dict[str, Any]:
        """查询当前 ETW 内核会话统计信息（供状态检查与测试验证零丢包/已销毁）。"""
        if os.name != "nt":
            return {"active": False, "events_lost": 0, "buffers_lost": 0}
        try:
            adv = _get_win_libs()["adv"]
            with self._lock:
                h_sess = self._session_handle
            raw_q, props = self._make_props()
            rc = int(
                adv.ControlTraceW(
                    h_sess,
                    self._session_name,
                    raw_q,
                    _EVENT_TRACE_CONTROL_QUERY,
                )
            )
            if rc == _ERROR_WMI_INSTANCE_NOT_FOUND:
                return {"active": False, "events_lost": 0, "buffers_lost": 0}
            with self._rec_lock:
                tot = int(self._total_count)
                mat = int(self._matched_count)
            return {
                "active": rc == 0,
                "rc": rc,
                "events_lost": int(props.EventsLost),
                "buffers_lost": int(props.RealTimeBuffersLost),
                "kernel_buf_kb": int(props.NumberOfBuffers) * int(props.BufferSize),
                "total_events": tot,
                "matched_events": mat,
            }
        except Exception:  # noqa: BLE001
            return {"active": False, "events_lost": 0, "buffers_lost": 0}

    def query_path_actors(
        self,
        abs_paths: list[str],
        *,
        since_mono: float,
    ) -> dict[str, list[tuple[int, bool, float, str, str]]]:
        """查询指定绝对路径在 ``since_mono`` 之后的命中记录。

        返回 ``{norm_abs_path: [(pid, is_write_intent, mono_ts, name, exe), ...]}``，
        按 ``is_write_intent`` 降序、时间升序排列（创建/改名者最先，后续只读扫描靠后）。
        """
        if not abs_paths:
            return {}
        target_keys = {os.path.normcase(os.path.abspath(p)) for p in abs_paths if p}
        now_m = time.monotonic()
        cutoff = max(float(since_mono), now_m - self._record_ttl_s)
        found: dict[str, list[tuple[int, bool, float, str, str]]] = {}
        with self._rec_lock:
            expire_before = now_m - self._record_ttl_s
            while self._records and self._records[0][0] < expire_before:
                self._records.popleft()
            for ts, dpath, pid, is_write, _eid, pname, pexe in self._records:
                if ts < cutoff or pid <= 0:
                    continue
                if dpath in target_keys:
                    found.setdefault(dpath, []).append((pid, is_write, ts, pname, pexe))
        for k, items in found.items():
            items.sort(key=lambda x: (0 if x[1] else 1, x[2]))
        return found


# ---- 文件占用与管理员写权限句柄核验 --------------------------------------


def _get_file_id_and_pids(path: str) -> tuple[tuple[int, int, int] | None, list[int]]:
    """打开文件属性句柄一次同时拿到 ``(vol_serial, idx_hi, idx_lo)`` 与持有者 PID 列表。"""
    if os.name != "nt" or not path:
        return None, []
    try:
        libs = _get_win_libs()
        k32 = libs["k32"]
        nt = libs["nt"]
        h = k32.CreateFileW(
            path,
            _FILE_READ_ATTRIBUTES,
            _FILE_SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
        if not h or h == _INVALID_HANDLE:
            return None, []
        try:
            fid: tuple[int, int, int] | None = None
            fi = _BY_HANDLE_FILE_INFORMATION()
            if k32.GetFileInformationByHandle(h, ctypes.byref(fi)):
                fid = (
                    int(fi.dwVolumeSerialNumber),
                    int(fi.nFileIndexHigh),
                    int(fi.nFileIndexLow),
                )
            iosb = _IO_STATUS_BLOCK()
            buf = (ctypes.c_ubyte * 4096)()
            st = nt.NtQueryInformationFile(
                h, ctypes.byref(iosb), buf, 4096, _FILE_PROCESS_IDS_USING_FILE_INFO_CLASS
            )
            pids: list[int] = []
            if st == 0:
                ptr_size = ctypes.sizeof(ctypes.c_size_t)
                cnt = int(ctypes.c_size_t.from_address(ctypes.addressof(buf)).value)
                max_cnt = (4096 - ptr_size) // ptr_size
                base = ctypes.addressof(buf) + ptr_size
                my_pid = os.getpid()
                seen: set[int] = set()
                for i in range(min(cnt, max_cnt)):
                    pid = int(
                        ctypes.c_size_t.from_address(base + i * ptr_size).value
                    )
                    if pid > 0 and pid != my_pid and pid not in seen:
                        seen.add(pid)
                        pids.append(pid)
            return fid, pids
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return None, []


def query_file_pids(path: str) -> list[int]:
    """查询当前打开指定文件的进程号列表（普通权限可用）。"""
    _, pids = _get_file_id_and_pids(path)
    return pids


def _enum_system_handles_raw() -> tuple[Any, int] | None:
    if os.name != "nt":
        return None
    nt = _get_win_libs()["nt"]
    size = 8 * 1024 * 1024
    for _ in range(5):
        buf = (ctypes.c_ubyte * size)()
        rlen = wintypes.ULONG(0)
        st = nt.NtQuerySystemInformation(
            _SYSTEM_EXTENDED_HANDLE_INFORMATION_CLASS,
            buf,
            size,
            ctypes.byref(rlen),
        )
        if st == 0:
            return buf, int(rlen.value)
        if (st & 0xFFFFFFFF) == _STATUS_INFO_LENGTH_MISMATCH:
            size = max(size * 2, int(rlen.value) + 1024 * 1024)
            continue
        return None
    return None


def _detect_file_object_type_index(buf: Any, probe_handle: int) -> int | None:
    """利用当前进程打开的真实文件句柄，精确查出本机内核 File 对象类型编号。"""
    buf_len = len(buf)
    base = ctypes.addressof(buf)
    ptr_size = ctypes.sizeof(ctypes.c_size_t)
    if buf_len < ptr_size * 2:
        return None
    count = int(ctypes.c_size_t.from_address(base).value)
    entry_size = ctypes.sizeof(_SYSTEM_HANDLE_TABLE_ENTRY_INFO_EX)
    max_entries = (buf_len - ptr_size * 2) // entry_size
    entries_base = base + ptr_size * 2
    my_pid = os.getpid()
    probe_val = int(probe_handle)
    for i in range(min(count, max_entries)):
        e = _SYSTEM_HANDLE_TABLE_ENTRY_INFO_EX.from_address(entries_base + i * entry_size)
        if int(e.UniqueProcessId) == my_pid and int(e.HandleValue) == probe_val:
            return int(e.ObjectTypeIndex)
    return None


def _query_disk_file_id_safe(dup_handle: int) -> tuple[int, int, int] | None:
    """零线程泄漏地核验已复制磁盘文件句柄的卷序列号与文件索引，并负责关闭句柄。

    先调非阻塞 ``GetFileType(dup)`` 直接剔除管道（``FILE_TYPE_PIPE``）、控制台等会挂起的句柄，
    仅对 ``FILE_TYPE_DISK`` 调用 ``GetFileInformationByHandle``。
    """
    k32 = _get_win_libs()["k32"]
    try:
        # GetFileType 直接读取内核对象类型字段，不向设备发 IRP，对管道绝对不阻塞
        if int(k32.GetFileType(dup_handle)) != _FILE_TYPE_DISK:
            return None
        fi = _BY_HANDLE_FILE_INFORMATION()
        if k32.GetFileInformationByHandle(dup_handle, ctypes.byref(fi)):
            return (
                int(fi.dwVolumeSerialNumber),
                int(fi.nFileIndexHigh),
                int(fi.nFileIndexLow),
            )
        return None
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            k32.CloseHandle(dup_handle)
        except Exception:  # noqa: BLE001
            pass


def find_write_holders_admin(
    paths: list[str],
    proc_cache: ProcessInfoCache,
    *,
    max_paths: int = 8,
) -> list[dict[str, Any]]:
    """管理员精确写权限句柄查询：只返回真正带写权限打开目标文件的进程，剔除只读杀软。"""
    if os.name != "nt" or not paths:
        return []
    target_fids: dict[tuple[int, int, int], str] = {}
    candidate_pids: set[int] = set()
    probe_path = ""
    for raw in paths[: max(1, int(max_paths))]:
        if not raw or not os.path.isfile(raw):
            continue
        fid, pids = _get_file_id_and_pids(raw)
        if fid is not None and pids:
            target_fids[fid] = raw
            candidate_pids.update(pids)
            if not probe_path:
                probe_path = raw
    if not candidate_pids or not target_fids:
        return []

    libs = _get_win_libs()
    k32 = libs["k32"]
    cur_proc = k32.GetCurrentProcess()
    probe_h = k32.CreateFileW(
        probe_path,
        _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if not probe_h or probe_h == _INVALID_HANDLE:
        return []

    try:
        enum_res = _enum_system_handles_raw()
        if enum_res is None:
            return []
        buf, _ = enum_res
        file_type_idx = _detect_file_object_type_index(buf, int(probe_h))
    finally:
        k32.CloseHandle(probe_h)

    if file_type_idx is None:
        return []

    buf_len = len(buf)
    base = ctypes.addressof(buf)
    ptr_size = ctypes.sizeof(ctypes.c_size_t)
    if buf_len < ptr_size * 2:
        return []
    count = int(ctypes.c_size_t.from_address(base).value)
    entry_size = ctypes.sizeof(_SYSTEM_HANDLE_TABLE_ENTRY_INFO_EX)
    max_entries = (buf_len - ptr_size * 2) // entry_size
    entries_base = base + ptr_size * 2

    # 按命中 PID 收集带写权限的 File 句柄
    pid_write_handles: dict[int, list[int]] = {}
    for i in range(min(count, max_entries)):
        e = _SYSTEM_HANDLE_TABLE_ENTRY_INFO_EX.from_address(entries_base + i * entry_size)
        pid = int(e.UniqueProcessId)
        if pid not in candidate_pids:
            continue
        if int(e.ObjectTypeIndex) != file_type_idx:
            continue
        acc = int(e.GrantedAccess)
        if not (acc & _WRITE_ACCESS_MASK):
            continue
        if acc in _SUSPECT_PIPE_MASKS:
            continue
        pid_write_handles.setdefault(pid, []).append(int(e.HandleValue))

    confirmed: list[dict[str, Any]] = []
    seen_pids: set[int] = set()
    total_targets = len(target_fids)
    for pid, handles in pid_write_handles.items():
        if pid in seen_pids:
            continue
        h_proc = k32.OpenProcess(_PROCESS_DUP_HANDLE, False, pid)
        if not h_proc:
            continue
        matched_paths: list[str] = []
        matched_fids: set[tuple[int, int, int]] = set()
        try:
            # 经 ObjectTypeIndex + 写掩码 + GetFileType 过滤后单句柄微秒级，上限 2048 覆盖浏览器/IDE等高句柄进程
            for hv in handles[:2048]:
                dup = wintypes.HANDLE(0)
                if not k32.DuplicateHandle(
                    h_proc,
                    wintypes.HANDLE(hv),
                    cur_proc,
                    ctypes.byref(dup),
                    0,
                    False,
                    _DUPLICATE_SAME_ACCESS,
                ):
                    continue
                fid = _query_disk_file_id_safe(int(dup.value))
                if fid is not None and fid in target_fids and fid not in matched_fids:
                    matched_fids.add(fid)
                    matched_paths.append(target_fids[fid])
                    if len(matched_fids) >= total_targets:
                        break
        finally:
            k32.CloseHandle(h_proc)
        if matched_paths:
            seen_pids.add(pid)
            name, exe = proc_cache.resolve(pid)
            confirmed.append(
                {
                    "pid": pid,
                    "name": name,
                    "exe": exe,
                    "paths": matched_paths,
                }
            )
    return confirmed


def find_holders_basic(
    paths: list[str],
    proc_cache: ProcessInfoCache,
    *,
    max_paths: int = 10,
) -> list[dict[str, Any]]:
    """普通权限在途文件占用查询（优先快速 FileProcessIds，再辅以重启管理器取名称）。"""
    if os.name != "nt" or not paths:
        return []
    existing = [p for p in paths[: max(1, int(max_paths))] if p and os.path.isfile(p)]
    if not existing:
        return []

    active_paths: list[str] = []
    pid_set: list[int] = []
    seen: set[int] = set()
    for p in existing:
        pids = query_file_pids(p)
        if pids:
            active_paths.append(p)
            for pid in pids:
                if pid not in seen:
                    seen.add(pid)
                    pid_set.append(pid)

    rm_names: dict[int, str] = {}
    if active_paths:
        try:
            from core.migrate_locks import find_holders

            for item in find_holders(active_paths):
                pid = int(item.get("pid") or 0)
                if pid > 0:
                    rm_names[pid] = str(item.get("name") or "").strip()
                    if pid not in seen and pid != os.getpid():
                        seen.add(pid)
                        pid_set.append(pid)
        except Exception:  # noqa: BLE001
            pass

    out: list[dict[str, Any]] = []
    for pid in pid_set:
        name, exe = proc_cache.resolve(pid, fallback_name=rm_names.get(pid, ""))
        out.append({"pid": pid, "name": name, "exe": exe})
    return out
