"""Windows 原生目录时间戳、常规属性与 NTFS 安全描述符（ACL）同步工具。

直接通过私有 ``ctypes.WinDLL`` 调用 ``advapi32`` / ``kernel32`` 接口，
不依赖 ``robocopy`` / ``icacls`` 等外部命令行工具，也不污染全局 ``ctypes.windll``。

核心策略：
1. 复制与校验全部通过后再施加元数据，避免迁移中途先锁死目标目录写入权限；
2. 目录时间戳（CreationTime / LastAccessTime / LastWriteTime）与常规属性默认始终
   自底向上还原，避免写子项冲刷父目录修改时间；
3. 非管理员模式仅处理显式 DACL 与继承保护标志，跳过需要提权的 Owner / Group /
   SACL；管理员模式自动按需启用令牌特权并按 ``DACL -> SACL -> Owner/Group``
   顺序完整保留；
4. 遇到纯继承且未启用继承保护的对象直接跳过写入，压低大目录树元数据同步耗时；
   含拒绝规则（Deny）、继承保护或改写所有者的目录延后到子树处理完后再自底向上收口。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
import os
import threading
from typing import Any

from .migrate_fs import _fs_path, _is_reparse, _volume_fs
from .win_env import is_admin

# ---- Win32 安全与文件属性常量 ----------------------------------------------

SE_FILE_OBJECT = 1

OWNER_SECURITY_INFORMATION = 0x00000001
GROUP_SECURITY_INFORMATION = 0x00000002
DACL_SECURITY_INFORMATION = 0x00000004
SACL_SECURITY_INFORMATION = 0x00000008

UNPROTECTED_SACL_SECURITY_INFORMATION = 0x10000000
UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
PROTECTED_SACL_SECURITY_INFORMATION = 0x40000000
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000

SE_DACL_PRESENT = 0x0004
SE_SACL_PRESENT = 0x0010
SE_DACL_PROTECTED = 0x1000
SE_SACL_PROTECTED = 0x2000

ACL_REVISION_INFORMATION = 1
ACL_SIZE_INFORMATION = 2
ACL_REVISION = 2
ACL_REVISION_DS = 4
_MAX_ACL_BYTES = 65532
_ACL_HEADER_BYTES = 8

INHERITED_ACE = 0x10
_DENY_ACE_TYPES = frozenset({1, 6, 10, 12})

TOKEN_ADJUST_PRIVILEGES = 0x0020
TOKEN_QUERY = 0x0008
SE_PRIVILEGE_ENABLED = 0x00000002
_ERROR_SUCCESS = 0
_ERROR_NOT_ALL_ASSIGNED = 1300
_MAXDWORD = 0xFFFFFFFF

_SECURITY_PRIVILEGES: tuple[str, ...] = (
    "SeBackupPrivilege",
    "SeRestorePrivilege",
    "SeTakeOwnershipPrivilege",
    "SeSecurityPrivilege",
)

_TOKEN_OWNER = 4
_TOKEN_PRIMARY_GROUP = 5

_PRIV_SCOPE_LOCK = threading.Lock()
_PRIV_REFCOUNTS: dict[str, int] = {}
_PRIV_RESTORE_LUIDS: dict[str, tuple[int, int]] = {}

FILE_READ_ATTRIBUTES = 0x0080
FILE_WRITE_ATTRIBUTES = 0x0100
FILE_SHARE_ALL = 0x0007
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

_FILE_ATTRIBUTE_READONLY = 0x00000001
_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
_DIR_ATTR_COPY_MASK = (
    0x00000001  # READONLY
    | 0x00000002  # HIDDEN
    | 0x00000004  # SYSTEM
    | 0x00000020  # ARCHIVE
    | 0x00002000  # NOT_CONTENT_INDEXED
)

# 重置目标副本 ACL（用于回滚删不掉的限制性目录）：启用保护并授予所有者/管理员/系统/当前登录用户完全控制
# 目录必须带 (OI)(CI) 继承标记：否则 SetNamedSecurityInfoW 重算子项继承权限时，
# 会把被跳过未单独写显式 ACE 的子目录链接（Junction）清空为空 DACL，导致连管理员也拒绝访问。
_CLEANUP_SDDL = "D:P(A;;GA;;;OW)(A;;GA;;;BA)(A;;GA;;;SY)(A;;GA;;;IU)"
_CLEANUP_DIR_SDDL = "D:P(A;OICI;GA;;;OW)(A;OICI;GA;;;BA)(A;OICI;GA;;;SY)(A;OICI;GA;;;IU)"

_ACL_BATCH_SIZE = 64

# ---- 线程安全的 Win32 接口与结构体惰性绑定 ---------------------------------

_ACL_W32_LOCK = threading.Lock()
_ACL_W32_FACTORY: Any = None
_ACL_W32_BUNDLE: tuple[Any, Any, dict[str, Any]] | None = None


def _get_acl_win32() -> tuple[Any, Any, dict[str, Any]]:
    """惰性获取私有 ``advapi32``、``kernel32`` 与只读 ctypes 结构体（线程安全）。"""
    global _ACL_W32_FACTORY, _ACL_W32_BUNDLE
    import ctypes
    from ctypes import wintypes

    cur_factory = ctypes.WinDLL
    bundle = _ACL_W32_BUNDLE
    if bundle is not None and cur_factory is _ACL_W32_FACTORY:
        return bundle

    def _build_structs() -> dict[str, Any]:
        class _ACL_REVISION_INFORMATION(ctypes.Structure):
            _fields_ = [("AclRevision", wintypes.DWORD)]

        class _ACL_SIZE_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("AceCount", wintypes.DWORD),
                ("AclBytesInUse", wintypes.DWORD),
                ("AclBytesFree", wintypes.DWORD),
            ]

        class _ACE_HEADER(ctypes.Structure):
            _fields_ = [
                ("AceType", ctypes.c_ubyte),
                ("AceFlags", ctypes.c_ubyte),
                ("AceSize", wintypes.WORD),
            ]

        class _LUID(ctypes.Structure):
            _fields_ = [
                ("LowPart", wintypes.DWORD),
                ("HighPart", ctypes.c_long),
            ]

        class _LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [
                ("Luid", _LUID),
                ("Attributes", wintypes.DWORD),
            ]

        class _TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [
                ("PrivilegeCount", wintypes.DWORD),
                ("Privileges", _LUID_AND_ATTRIBUTES * 1),
            ]

        return {
            "ACL_REVISION_INFORMATION": _ACL_REVISION_INFORMATION,
            "ACL_SIZE_INFORMATION": _ACL_SIZE_INFORMATION,
            "ACE_HEADER": _ACE_HEADER,
            "LUID": _LUID,
            "LUID_AND_ATTRIBUTES": _LUID_AND_ATTRIBUTES,
            "TOKEN_PRIVILEGES": _TOKEN_PRIVILEGES,
            "INVALID_HANDLE_VALUE": ctypes.c_void_p(-1).value,
        }

    def _build_dlls(structs: dict[str, Any]) -> tuple[Any, Any]:
        adv = cur_factory("advapi32", use_last_error=True)
        adv.GetNamedSecurityInfoW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        adv.GetNamedSecurityInfoW.restype = wintypes.DWORD

        adv.SetNamedSecurityInfoW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        adv.SetNamedSecurityInfoW.restype = wintypes.DWORD

        adv.GetSecurityDescriptorControl.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.WORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        adv.GetSecurityDescriptorControl.restype = wintypes.BOOL

        adv.GetSecurityDescriptorDacl.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.BOOL),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.BOOL),
        ]
        adv.GetSecurityDescriptorDacl.restype = wintypes.BOOL

        adv.GetAclInformation.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        adv.GetAclInformation.restype = wintypes.BOOL

        adv.GetAce.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        adv.GetAce.restype = wintypes.BOOL

        adv.InitializeAcl.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        adv.InitializeAcl.restype = wintypes.BOOL

        adv.AddAce.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        adv.AddAce.restype = wintypes.BOOL

        adv.IsValidSid.argtypes = [ctypes.c_void_p]
        adv.IsValidSid.restype = wintypes.BOOL

        adv.GetLengthSid.argtypes = [ctypes.c_void_p]
        adv.GetLengthSid.restype = wintypes.DWORD

        adv.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        adv.EqualSid.restype = wintypes.BOOL

        adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
        ]
        adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

        adv.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        adv.OpenProcessToken.restype = wintypes.BOOL

        adv.LookupPrivilegeValueW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.POINTER(structs["LUID"]),
        ]
        adv.LookupPrivilegeValueW.restype = wintypes.BOOL

        adv.AdjustTokenPrivileges.argtypes = [
            wintypes.HANDLE,
            wintypes.BOOL,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        adv.AdjustTokenPrivileges.restype = wintypes.BOOL

        adv.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        adv.GetTokenInformation.restype = wintypes.BOOL

        k32 = cur_factory("kernel32", use_last_error=True)
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree.restype = ctypes.c_void_p

        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = wintypes.HANDLE

        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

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

        k32.GetFileTime.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.GetFileTime.restype = wintypes.BOOL

        k32.SetFileTime.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.SetFileTime.restype = wintypes.BOOL

        k32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
        k32.GetFileAttributesW.restype = wintypes.DWORD

        k32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
        k32.SetFileAttributesW.restype = wintypes.BOOL

        return adv, k32

    with _ACL_W32_LOCK:
        if _ACL_W32_BUNDLE is not None and cur_factory is _ACL_W32_FACTORY:
            return _ACL_W32_BUNDLE
        existing_structs = _ACL_W32_BUNDLE[2] if _ACL_W32_BUNDLE is not None else _build_structs()
        adv, k32 = _build_dlls(existing_structs)
        built = (adv, k32, existing_structs)
        is_native_factory = (
            getattr(cur_factory, "__module__", "") == "ctypes"
            and getattr(cur_factory, "__name__", "") == "WinDLL"
        )
        if is_native_factory:
            _ACL_W32_FACTORY = cur_factory
            _ACL_W32_BUNDLE = built
        return built


def _as_path(path: str | os.PathLike[str] | None) -> str:
    """统一将 ``str`` / ``PathLike`` 转为字符串，空值返回空串。"""
    if not path:
        return ""
    return os.fspath(path)


def _free_sd(kernel32: Any, sd: Any) -> None:
    """安全释放 Win32 安全 API 分配的安全描述符缓冲。"""
    val = getattr(sd, "value", None)
    if val:
        kernel32.LocalFree(val)


def _is_ntfs_pair(src_root: str | os.PathLike[str], dst_root: str | os.PathLike[str]) -> bool:
    """仅当源和目标所在卷均为 NTFS 时返回真。"""
    if os.name != "nt":
        return False
    s_root = _as_path(src_root)
    d_root = _as_path(dst_root)
    return bool(s_root and d_root and _volume_fs(s_root) == "NTFS" and _volume_fs(d_root) == "NTFS")


# ---- 特权管理与 SID 工具 ---------------------------------------------------


def _restore_scoped_privileges(
    names: list[str],
    *,
    admin_override: bool | None,
) -> None:
    """退出特权作用域时按引用计数把本次新开启的特权还原为关闭状态。"""
    if not names or os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        to_disable: list[tuple[str, tuple[int, int]]] = []
        with _PRIV_SCOPE_LOCK:
            for name in names:
                cur = _PRIV_REFCOUNTS.get(name, 0)
                if cur <= 1:
                    _PRIV_REFCOUNTS.pop(name, None)
                    luid_pair = _PRIV_RESTORE_LUIDS.pop(name, None)
                    if luid_pair is not None:
                        to_disable.append((name, luid_pair))
                else:
                    _PRIV_REFCOUNTS[name] = cur - 1
        if not to_disable:
            return

        admin = is_admin() if admin_override is None else bool(admin_override)
        if not admin:
            return
        advapi32, kernel32, structs = _get_acl_win32()
        TOKEN_PRIVILEGES = structs["TOKEN_PRIVILEGES"]
        token = wintypes.HANDLE()
        proc = kernel32.GetCurrentProcess()
        if not advapi32.OpenProcessToken(
            proc, TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, ctypes.byref(token)
        ):
            return
        try:
            for _name, (low_part, high_part) in to_disable:
                tp = TOKEN_PRIVILEGES()
                tp.PrivilegeCount = 1
                tp.Privileges[0].Luid.LowPart = low_part
                tp.Privileges[0].Luid.HighPart = high_part
                tp.Privileges[0].Attributes = 0
                ctypes.set_last_error(0)
                advapi32.AdjustTokenPrivileges(
                    token,
                    False,
                    ctypes.byref(tp),
                    ctypes.sizeof(tp),
                    None,
                    None,
                )
        finally:
            if token.value:
                kernel32.CloseHandle(token)
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def security_privilege_scope(
    *, is_admin_override: bool | None = None
) -> Iterator[frozenset[str]]:
    """按需临时启用安全特权，并在离开作用域时精准还原原本关闭的特权。"""
    if os.name != "nt":
        yield frozenset()
        return
    admin = is_admin() if is_admin_override is None else bool(is_admin_override)
    if not admin:
        yield frozenset()
        return

    enabled: set[str] = set()
    scoped_owned: list[str] = []
    try:
        import ctypes
        from ctypes import wintypes

        advapi32, kernel32, structs = _get_acl_win32()
        LUID = structs["LUID"]
        TOKEN_PRIVILEGES = structs["TOKEN_PRIVILEGES"]

        token = wintypes.HANDLE()
        proc = kernel32.GetCurrentProcess()
        if advapi32.OpenProcessToken(
            proc, TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, ctypes.byref(token)
        ):
            try:
                with _PRIV_SCOPE_LOCK:
                    for name in _SECURITY_PRIVILEGES:
                        if _PRIV_REFCOUNTS.get(name, 0) > 0:
                            _PRIV_REFCOUNTS[name] += 1
                            scoped_owned.append(name)
                            enabled.add(name)
                            continue
                        luid = LUID()
                        if not advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
                            continue
                        tp = TOKEN_PRIVILEGES()
                        tp.PrivilegeCount = 1
                        tp.Privileges[0].Luid = luid
                        tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
                        prev = TOKEN_PRIVILEGES()
                        ret_len = wintypes.DWORD(0)
                        ctypes.set_last_error(0)
                        ok = bool(
                            advapi32.AdjustTokenPrivileges(
                                token,
                                False,
                                ctypes.byref(tp),
                                ctypes.sizeof(prev),
                                ctypes.byref(prev),
                                ctypes.byref(ret_len),
                            )
                        )
                        err = int(ctypes.get_last_error() or 0)
                        if ok and err == _ERROR_SUCCESS:
                            enabled.add(name)
                            if (
                                int(prev.PrivilegeCount) >= 1
                                and not (int(prev.Privileges[0].Attributes) & SE_PRIVILEGE_ENABLED)
                            ):
                                _PRIV_REFCOUNTS[name] = 1
                                _PRIV_RESTORE_LUIDS[name] = (
                                    int(prev.Privileges[0].Luid.LowPart),
                                    int(prev.Privileges[0].Luid.HighPart),
                                )
                                scoped_owned.append(name)
            finally:
                if token.value:
                    kernel32.CloseHandle(token)
    except Exception:  # noqa: BLE001
        pass

    try:
        yield frozenset(enabled)
    finally:
        _restore_scoped_privileges(scoped_owned, admin_override=is_admin_override)


def enable_security_privileges(*, is_admin_override: bool | None = None) -> frozenset[str]:
    """在管理员模式下按需启用备份、还原、接管与审计特权，返回实际生效集合。"""
    if os.name != "nt":
        return frozenset()
    admin = is_admin() if is_admin_override is None else bool(is_admin_override)
    if not admin:
        return frozenset()

    try:
        import ctypes
        from ctypes import wintypes

        advapi32, kernel32, structs = _get_acl_win32()
        LUID = structs["LUID"]
        TOKEN_PRIVILEGES = structs["TOKEN_PRIVILEGES"]

        token = wintypes.HANDLE()
        proc = kernel32.GetCurrentProcess()
        if not advapi32.OpenProcessToken(
            proc, TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, ctypes.byref(token)
        ):
            return frozenset()

        enabled: set[str] = set()
        try:
            for name in _SECURITY_PRIVILEGES:
                luid = LUID()
                if not advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
                    continue
                tp = TOKEN_PRIVILEGES()
                tp.PrivilegeCount = 1
                tp.Privileges[0].Luid = luid
                tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
                ctypes.set_last_error(0)
                ok = bool(
                    advapi32.AdjustTokenPrivileges(
                        token,
                        False,
                        ctypes.byref(tp),
                        ctypes.sizeof(tp),
                        None,
                        None,
                    )
                )
                err = int(ctypes.get_last_error() or 0)
                if ok and err == _ERROR_SUCCESS:
                    enabled.add(name)
        finally:
            if token.value:
                kernel32.CloseHandle(token)
        return frozenset(enabled)
    except Exception:  # noqa: BLE001
        return frozenset()


def _copy_sid_buffer(advapi32: Any, p_sid: Any) -> Any | None:
    """将安全描述符中的 SID 拷贝到独立的 ctypes 字节缓冲中（脱离 ``sd`` 生命周期）。"""
    import ctypes

    sid_val = getattr(p_sid, "value", None)
    if not sid_val:
        return None
    try:
        if not advapi32.IsValidSid(sid_val):
            return None
        length = int(advapi32.GetLengthSid(sid_val) or 0)
        if length <= 0 or length > 1024:
            return None
        raw = ctypes.string_at(sid_val, length)
        return ctypes.create_string_buffer(raw, length)
    except Exception:  # noqa: BLE001
        return None


def _sid_ptr(sid: Any) -> int | None:
    """安全提取 SID 指针或缓冲的真实内存地址，避免 Array.value 遇到空字节被截断。"""
    import ctypes

    if sid is None:
        return None
    if isinstance(sid, int):
        return sid or None
    if isinstance(sid, ctypes.c_void_p):
        return int(sid.value) if sid.value else None
    try:
        return int(ctypes.addressof(sid))
    except TypeError:
        val = getattr(sid, "value", None)
        return int(val) if isinstance(val, int) and val else None


def _sids_equal(advapi32: Any, sid_a: Any, sid_b: Any) -> bool:
    """比对两个 SID（指针或缓冲）是否相等。"""
    ptr_a = _sid_ptr(sid_a)
    ptr_b = _sid_ptr(sid_b)
    if not ptr_a or not ptr_b:
        return False
    return bool(advapi32.EqualSid(ptr_a, ptr_b))


def _read_token_default_owner_group() -> tuple[Any | None, Any | None]:
    """直接从当前进程令牌查询默认新建对象的 Owner / PrimaryGroup SID 缓冲。"""
    if os.name != "nt":
        return None, None
    try:
        import ctypes
        from ctypes import wintypes

        advapi32, kernel32, _structs = _get_acl_win32()
        token = wintypes.HANDLE()
        proc = kernel32.GetCurrentProcess()
        if not advapi32.OpenProcessToken(proc, TOKEN_QUERY, ctypes.byref(token)):
            return None, None

        def _query_sid(info_class: int) -> Any | None:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, info_class, None, 0, ctypes.byref(needed))
            size = int(needed.value or 0)
            if size < ctypes.sizeof(ctypes.c_void_p) or size > 4096:
                return None
            buf = ctypes.create_string_buffer(size)
            if not advapi32.GetTokenInformation(
                token, info_class, buf, size, ctypes.byref(needed)
            ):
                return None
            sid_ptr = ctypes.c_void_p.from_buffer(buf)
            return _copy_sid_buffer(advapi32, sid_ptr)

        try:
            return _query_sid(_TOKEN_OWNER), _query_sid(_TOKEN_PRIMARY_GROUP)
        finally:
            if token.value:
                kernel32.CloseHandle(token)
    except Exception:  # noqa: BLE001
        return None, None


def _read_default_owner_group(
    dst_root: str | os.PathLike[str] | None = None,
) -> tuple[Any | None, Any | None]:
    """获取默认新建项 Owner / Group SID 缓冲（优先查询进程令牌，不受目标改权影响）。"""
    if os.name != "nt":
        return None, None
    tok_owner, tok_group = _read_token_default_owner_group()
    root_path = _as_path(dst_root)
    if (tok_owner is not None and tok_group is not None) or not root_path or _is_reparse(root_path):
        return tok_owner, tok_group
    try:
        import ctypes

        advapi32, kernel32, _structs = _get_acl_win32()
        p_owner = ctypes.c_void_p()
        p_group = ctypes.c_void_p()
        p_sd = ctypes.c_void_p()
        code = advapi32.GetNamedSecurityInfoW(
            _fs_path(root_path),
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION,
            ctypes.byref(p_owner),
            ctypes.byref(p_group),
            None,
            None,
            ctypes.byref(p_sd),
        )
        try:
            if code != _ERROR_SUCCESS:
                return tok_owner, tok_group
            owner_buf = tok_owner if tok_owner is not None else _copy_sid_buffer(advapi32, p_owner)
            group_buf = tok_group if tok_group is not None else _copy_sid_buffer(advapi32, p_group)
            return owner_buf, group_buf
        finally:
            _free_sd(kernel32, p_sd)
    except Exception:  # noqa: BLE001
        return tok_owner, tok_group


# ---- ACL 提取、检查与写入 --------------------------------------------------


def _extract_acl_plan(
    advapi32: Any,
    structs: dict[str, Any],
    p_acl: Any,
    *,
    present: bool,
    protected: bool,
    allow_null_acl: bool = True,
) -> dict[str, Any]:
    """从源 ACL 中剥离未保护继承项，构造独立保活的新 ACL 二进制缓冲。"""
    import ctypes

    empty = {
        "need_write": False,
        "acl_buf": None,
        "is_null_acl": False,
        "has_deny": False,
        "explicit_count": 0,
    }
    if not present:
        return empty

    acl_ptr = getattr(p_acl, "value", None)
    if not acl_ptr:
        if allow_null_acl:
            return {
                "need_write": True,
                "acl_buf": None,
                "is_null_acl": True,
                "has_deny": False,
                "explicit_count": 0,
            }
        if not protected:
            return empty
        empty_acl = ctypes.create_string_buffer(_ACL_HEADER_BYTES)
        if not advapi32.InitializeAcl(empty_acl, _ACL_HEADER_BYTES, ACL_REVISION):
            return empty
        return {
            "need_write": True,
            "acl_buf": empty_acl,
            "is_null_acl": False,
            "has_deny": False,
            "explicit_count": 0,
        }

    ACL_REVISION_INFORMATION_CLS = structs["ACL_REVISION_INFORMATION"]
    ACL_SIZE_INFORMATION_CLS = structs["ACL_SIZE_INFORMATION"]
    ACE_HEADER_CLS = structs["ACE_HEADER"]

    rev_info = ACL_REVISION_INFORMATION_CLS()
    acl_rev = ACL_REVISION
    if advapi32.GetAclInformation(
        acl_ptr,
        ctypes.byref(rev_info),
        ctypes.sizeof(rev_info),
        ACL_REVISION_INFORMATION,
    ):
        cand_rev = int(rev_info.AclRevision)
        if cand_rev in (ACL_REVISION, ACL_REVISION_DS):
            acl_rev = cand_rev

    size_info = ACL_SIZE_INFORMATION_CLS()
    if not advapi32.GetAclInformation(
        acl_ptr,
        ctypes.byref(size_info),
        ctypes.sizeof(size_info),
        ACL_SIZE_INFORMATION,
    ):
        return empty

    ace_count = int(size_info.AceCount)
    if ace_count < 0 or ace_count > 65535:
        return empty

    kept_aces: list[bytes] = []
    has_deny = False
    header_size = ctypes.sizeof(ACE_HEADER_CLS)
    for idx in range(ace_count):
        p_ace = ctypes.c_void_p()
        if not advapi32.GetAce(acl_ptr, idx, ctypes.byref(p_ace)) or not p_ace.value:
            return empty
        hdr = ACE_HEADER_CLS.from_address(p_ace.value)
        ace_size = int(hdr.AceSize)
        if ace_size < header_size:
            return empty
        is_inherited = bool(int(hdr.AceFlags) & INHERITED_ACE)
        if not protected and is_inherited:
            continue
        raw = bytearray(ctypes.string_at(p_ace.value, ace_size))
        if is_inherited:
            raw[1] &= ~INHERITED_ACE
        if int(hdr.AceType) in _DENY_ACE_TYPES:
            has_deny = True
        kept_aces.append(bytes(raw))

    if not protected and not kept_aces:
        return empty

    total_bytes = _ACL_HEADER_BYTES + sum(len(item) for item in kept_aces)
    aligned_size = ((total_bytes + 3) // 4) * 4
    if aligned_size < _ACL_HEADER_BYTES or aligned_size > _MAX_ACL_BYTES:
        return empty

    acl_buf = ctypes.create_string_buffer(aligned_size)
    if not advapi32.InitializeAcl(acl_buf, aligned_size, acl_rev):
        return empty

    for ace_bytes in kept_aces:
        ace_buf = ctypes.create_string_buffer(ace_bytes, len(ace_bytes))
        if not advapi32.AddAce(acl_buf, acl_rev, _MAXDWORD, ace_buf, len(ace_bytes)):
            return empty

    return {
        "need_write": True,
        "acl_buf": acl_buf,
        "is_null_acl": False,
        "has_deny": has_deny,
        "explicit_count": len(kept_aces),
    }


def inspect_security_plan(
    src: str | os.PathLike[str],
    *,
    admin_mode: bool,
    privileges: frozenset[str],
    default_owner: Any = None,
    default_group: Any = None,
) -> dict[str, Any] | None:
    """只读采集源路径的安全描述符差异；无任何需写字段时同样返回具体 plan 标记。"""
    src_path = _as_path(src)
    if os.name != "nt" or not src_path or _is_reparse(src_path):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        advapi32, kernel32, structs = _get_acl_win32()
        src_fs = _fs_path(src_path)

        want_owner_group = bool(admin_mode)
        want_sacl = bool(admin_mode and ("SeSecurityPrivilege" in privileges))
        query_flags = DACL_SECURITY_INFORMATION
        if want_owner_group:
            query_flags |= OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION
        if want_sacl:
            query_flags |= SACL_SECURITY_INFORMATION

        p_owner = ctypes.c_void_p()
        p_group = ctypes.c_void_p()
        p_dacl = ctypes.c_void_p()
        p_sacl = ctypes.c_void_p()
        p_sd = ctypes.c_void_p()

        code = advapi32.GetNamedSecurityInfoW(
            src_fs,
            SE_FILE_OBJECT,
            query_flags,
            ctypes.byref(p_owner) if want_owner_group else None,
            ctypes.byref(p_group) if want_owner_group else None,
            ctypes.byref(p_dacl),
            ctypes.byref(p_sacl) if want_sacl else None,
            ctypes.byref(p_sd),
        )
        fetched_sacl = want_sacl
        if code != _ERROR_SUCCESS and want_sacl:
            _free_sd(kernel32, p_sd)
            p_owner = ctypes.c_void_p()
            p_group = ctypes.c_void_p()
            p_dacl = ctypes.c_void_p()
            p_sacl = ctypes.c_void_p()
            p_sd = ctypes.c_void_p()
            query_flags &= ~SACL_SECURITY_INFORMATION
            fetched_sacl = False
            code = advapi32.GetNamedSecurityInfoW(
                src_fs,
                SE_FILE_OBJECT,
                query_flags,
                ctypes.byref(p_owner) if want_owner_group else None,
                ctypes.byref(p_group) if want_owner_group else None,
                ctypes.byref(p_dacl),
                None,
                ctypes.byref(p_sd),
            )

        try:
            if code != _ERROR_SUCCESS or not p_sd.value:
                return None

            control = wintypes.WORD(0)
            rev = wintypes.DWORD(0)
            if not advapi32.GetSecurityDescriptorControl(
                p_sd.value, ctypes.byref(control), ctypes.byref(rev)
            ):
                return None

            ctrl_bits = int(control.value)
            dacl_present = bool(ctrl_bits & SE_DACL_PRESENT)
            dacl_protected = bool(ctrl_bits & SE_DACL_PROTECTED)
            dacl_plan = _extract_acl_plan(
                advapi32,
                structs,
                p_dacl,
                present=dacl_present,
                protected=dacl_protected,
                allow_null_acl=True,
            )

            sacl_present = bool(fetched_sacl and (ctrl_bits & SE_SACL_PRESENT))
            sacl_protected = bool(fetched_sacl and (ctrl_bits & SE_SACL_PROTECTED))
            sacl_plan = (
                _extract_acl_plan(
                    advapi32,
                    structs,
                    p_sacl,
                    present=sacl_present,
                    protected=sacl_protected,
                    allow_null_acl=False,
                )
                if fetched_sacl
                else {"need_write": False, "acl_buf": None, "is_null_acl": False, "has_deny": False, "explicit_count": 0}
            )

            owner_buf = None
            group_buf = None
            if want_owner_group:
                if p_owner.value and not _sids_equal(advapi32, p_owner, default_owner):
                    owner_buf = _copy_sid_buffer(advapi32, p_owner)
                if p_group.value and not _sids_equal(advapi32, p_group, default_group):
                    group_buf = _copy_sid_buffer(advapi32, p_group)

            need_dacl = bool(dacl_plan["need_write"])
            need_sacl = bool(sacl_plan["need_write"])
            need_owner = owner_buf is not None
            need_group = group_buf is not None
            dacl_buf = dacl_plan["acl_buf"]
            if (
                not need_dacl
                and (need_owner or need_group or need_sacl)
                and dacl_present
                and not dacl_protected
            ):
                # 裸写 Owner/Group/SACL 给 CopyFileExW 新建的 auto_inherited=False 对象时，
                # Windows 会把 DACL 翻成 SE_DACL_PROTECTED；先补写空显式 UNPROTECTED_DACL 保住继承。
                empty_acl = ctypes.create_string_buffer(_ACL_HEADER_BYTES)
                if advapi32.InitializeAcl(empty_acl, _ACL_HEADER_BYTES, ACL_REVISION):
                    need_dacl = True
                    dacl_buf = empty_acl
            restrictive = bool(
                dacl_protected
                or dacl_plan["has_deny"]
                or dacl_plan["is_null_acl"]
                or need_sacl
                or need_owner
                or need_group
            )

            return {
                "need_any": bool(need_dacl or need_sacl or need_owner or need_group),
                "need_dacl": need_dacl,
                "dacl_protected": dacl_protected,
                "dacl_buf": dacl_buf,
                "dacl_has_deny": bool(dacl_plan["has_deny"]),
                "need_sacl": need_sacl,
                "sacl_protected": sacl_protected,
                "sacl_buf": sacl_plan["acl_buf"],
                "need_owner": need_owner,
                "owner_buf": owner_buf,
                "need_group": need_group,
                "group_buf": group_buf,
                "defer_dir": restrictive,
                "defer_file": restrictive,
            }
        finally:
            _free_sd(kernel32, p_sd)
    except Exception:  # noqa: BLE001
        return None


def apply_security_plan(
    dst: str | os.PathLike[str],
    plan: dict[str, Any] | None,
    *,
    admin_mode: bool,
    privileges: frozenset[str],
) -> tuple[bool, bool]:
    """按分段安全顺序将 plan 写入目标路径，返回 ``(applied_any, had_error)``。"""
    dst_path = _as_path(dst)
    if os.name != "nt" or not dst_path or not plan or not plan.get("need_any") or _is_reparse(dst_path):
        return False, False

    applied = False
    had_error = False
    try:
        advapi32, _k32, _structs = _get_acl_win32()
        dst_fs = _fs_path(dst_path)

        if plan.get("need_dacl"):
            dacl_flags = DACL_SECURITY_INFORMATION | (
                PROTECTED_DACL_SECURITY_INFORMATION
                if plan.get("dacl_protected")
                else UNPROTECTED_DACL_SECURITY_INFORMATION
            )
            code = int(
                advapi32.SetNamedSecurityInfoW(
                    dst_fs,
                    SE_FILE_OBJECT,
                    dacl_flags,
                    None,
                    None,
                    plan.get("dacl_buf"),
                    None,
                )
            )
            if code == _ERROR_SUCCESS:
                applied = True
            else:
                had_error = True

        if admin_mode and ("SeSecurityPrivilege" in privileges) and plan.get("need_sacl"):
            sacl_flags = SACL_SECURITY_INFORMATION | (
                PROTECTED_SACL_SECURITY_INFORMATION
                if plan.get("sacl_protected")
                else UNPROTECTED_SACL_SECURITY_INFORMATION
            )
            code = int(
                advapi32.SetNamedSecurityInfoW(
                    dst_fs,
                    SE_FILE_OBJECT,
                    sacl_flags,
                    None,
                    None,
                    None,
                    plan.get("sacl_buf"),
                )
            )
            if code == _ERROR_SUCCESS:
                applied = True
            else:
                had_error = True

        need_owner = bool(admin_mode and plan.get("need_owner") and plan.get("owner_buf") is not None)
        need_group = bool(admin_mode and plan.get("need_group") and plan.get("group_buf") is not None)
        if need_owner or need_group:
            og_flags = 0
            if need_owner:
                og_flags |= OWNER_SECURITY_INFORMATION
            if need_group:
                og_flags |= GROUP_SECURITY_INFORMATION
            code = int(
                advapi32.SetNamedSecurityInfoW(
                    dst_fs,
                    SE_FILE_OBJECT,
                    og_flags,
                    plan.get("owner_buf") if need_owner else None,
                    plan.get("group_buf") if need_group else None,
                    None,
                    None,
                )
            )
            if code == _ERROR_SUCCESS:
                applied = True
            elif need_owner and need_group:
                code_o = int(
                    advapi32.SetNamedSecurityInfoW(
                        dst_fs,
                        SE_FILE_OBJECT,
                        OWNER_SECURITY_INFORMATION,
                        plan.get("owner_buf"),
                        None,
                        None,
                        None,
                    )
                )
                code_g = int(
                    advapi32.SetNamedSecurityInfoW(
                        dst_fs,
                        SE_FILE_OBJECT,
                        GROUP_SECURITY_INFORMATION,
                        None,
                        plan.get("group_buf"),
                        None,
                        None,
                    )
                )
                if code_o == _ERROR_SUCCESS or code_g == _ERROR_SUCCESS:
                    applied = True
                if code_o != _ERROR_SUCCESS or code_g != _ERROR_SUCCESS:
                    had_error = True
            else:
                had_error = True

        return applied, had_error
    except Exception:  # noqa: BLE001
        return applied, True


def copy_item_security(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    admin_mode: bool,
    privileges: frozenset[str],
    default_owner: Any = None,
    default_group: Any = None,
) -> str:
    """读取并按需同步单个文件或目录的 NTFS 安全描述符。"""
    src_path = _as_path(src)
    dst_path = _as_path(dst)
    plan = inspect_security_plan(
        src_path,
        admin_mode=admin_mode,
        privileges=privileges,
        default_owner=default_owner,
        default_group=default_group,
    )
    if plan is None:
        return "skipped"
    if not plan.get("need_any"):
        return "unchanged"
    applied, had_error = apply_security_plan(
        dst_path, plan, admin_mode=admin_mode, privileges=privileges
    )
    if had_error:
        return "failed"
    return "applied"


# ---- 目录时间戳与属性同步 -------------------------------------------------


def copy_dir_times_and_attrs(
    src_dir: str | os.PathLike[str], dst_dir: str | os.PathLike[str]
) -> bool:
    """还原目录的创建时间、访问时间、修改时间与常规目录属性位。"""
    src_path = _as_path(src_dir)
    dst_path = _as_path(dst_dir)
    if not src_path or not dst_path:
        return False
    if os.name != "nt":
        try:
            st = os.stat(src_path, follow_symlinks=False)
            os.utime(dst_path, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)
            return True
        except OSError:
            return False

    if _is_reparse(src_path) or _is_reparse(dst_path):
        return False
    try:
        import ctypes
        from ctypes import wintypes

        _advapi32, kernel32, structs = _get_acl_win32()
        INVALID_HANDLE = structs["INVALID_HANDLE_VALUE"]
        src_fs = _fs_path(src_path)
        dst_fs = _fs_path(dst_path)
        dir_flags = FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT

        h_src = kernel32.CreateFileW(
            src_fs, FILE_READ_ATTRIBUTES, FILE_SHARE_ALL, None, OPEN_EXISTING, dir_flags, None
        )
        if not h_src or h_src == INVALID_HANDLE:
            return False

        ctime = wintypes.FILETIME()
        atime = wintypes.FILETIME()
        mtime = wintypes.FILETIME()
        try:
            if not kernel32.GetFileTime(
                h_src, ctypes.byref(ctime), ctypes.byref(atime), ctypes.byref(mtime)
            ):
                return False
        finally:
            kernel32.CloseHandle(h_src)

        src_attrs = int(kernel32.GetFileAttributesW(src_fs))
        dst_attrs = int(kernel32.GetFileAttributesW(dst_fs))

        h_dst = kernel32.CreateFileW(
            dst_fs, FILE_WRITE_ATTRIBUTES, FILE_SHARE_ALL, None, OPEN_EXISTING, dir_flags, None
        )
        if (not h_dst or h_dst == INVALID_HANDLE) and (
            dst_attrs != _INVALID_FILE_ATTRIBUTES and (dst_attrs & _FILE_ATTRIBUTE_READONLY)
        ):
            kernel32.SetFileAttributesW(dst_fs, dst_attrs & ~_FILE_ATTRIBUTE_READONLY)
            h_dst = kernel32.CreateFileW(
                dst_fs, FILE_WRITE_ATTRIBUTES, FILE_SHARE_ALL, None, OPEN_EXISTING, dir_flags, None
            )
        if not h_dst or h_dst == INVALID_HANDLE:
            return False

        try:
            ok = bool(
                kernel32.SetFileTime(
                    h_dst, ctypes.byref(ctime), ctypes.byref(atime), ctypes.byref(mtime)
                )
            )
        finally:
            kernel32.CloseHandle(h_dst)

        if (
            src_attrs != _INVALID_FILE_ATTRIBUTES
            and dst_attrs != _INVALID_FILE_ATTRIBUTES
        ):
            new_attrs = (dst_attrs & ~_DIR_ATTR_COPY_MASK) | (src_attrs & _DIR_ATTR_COPY_MASK)
            if new_attrs != dst_attrs:
                kernel32.SetFileAttributesW(dst_fs, new_attrs)
        return ok
    except Exception:  # noqa: BLE001
        return False


# ---- 失败回滚清理重置 ------------------------------------------------------


def reset_path_for_cleanup(path: str | os.PathLike[str]) -> bool:
    """重置失败迁移副本（仅目标树）的保护权限与只读位，便于回滚彻底删净。"""
    if os.name != "nt" or not path:
        return False
    path = os.fspath(path)
    if _is_reparse(path):
        return False
    try:
        import ctypes
        from ctypes import wintypes

        advapi32, kernel32, _structs = _get_acl_win32()
        target_fs = _fs_path(path)
        attrs = int(kernel32.GetFileAttributesW(target_fs))
        is_dir = attrs != _INVALID_FILE_ATTRIBUTES and bool(attrs & _FILE_ATTRIBUTE_DIRECTORY)
        sddl = _CLEANUP_DIR_SDDL if is_dir else _CLEANUP_SDDL

        p_sd = ctypes.c_void_p()
        ok = bool(
            advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(p_sd), None
            )
        )
        if not ok or not p_sd.value:
            return False

        wrote = False
        try:
            present = wintypes.BOOL(0)
            defaulted = wintypes.BOOL(0)
            p_dacl = ctypes.c_void_p()
            if advapi32.GetSecurityDescriptorDacl(
                p_sd.value,
                ctypes.byref(present),
                ctypes.byref(p_dacl),
                ctypes.byref(defaulted),
            ):
                code = int(
                    advapi32.SetNamedSecurityInfoW(
                        target_fs,
                        SE_FILE_OBJECT,
                        DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                        None,
                        None,
                        p_dacl.value if present.value else None,
                        None,
                    )
                )
                wrote = code == _ERROR_SUCCESS
        finally:
            _free_sd(kernel32, p_sd)

        if attrs != _INVALID_FILE_ATTRIBUTES and (attrs & _FILE_ATTRIBUTE_READONLY):
            kernel32.SetFileAttributesW(target_fs, attrs & ~_FILE_ATTRIBUTE_READONLY)
        return wrote
    except Exception:  # noqa: BLE001
        return False


# ---- 整树与增量元数据同步 --------------------------------------------------


def _collect_tree_pairs(
    src_root: str,
    dst_root: str,
    *,
    cancel: Callable[[], bool] | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """一次遍历收集两侧共同存在的普通目录（自顶向下）与普通文件（严格跳过重解析点）。"""
    if not src_root or not dst_root:
        return [], []
    if _is_reparse(src_root) or _is_reparse(dst_root):
        return [], []
    if not os.path.isdir(_fs_path(src_root)) or not os.path.isdir(_fs_path(dst_root)):
        return [], []

    from .fs_paths import _stat_is_reparse, is_reparse_entry

    dirs_top_down: list[tuple[str, str]] = [(src_root, dst_root)]
    files: list[tuple[str, str]] = []
    stack: list[tuple[str, str]] = [(src_root, dst_root)]

    while stack:
        if cancel and cancel():
            raise InterruptedError("cancelled")
        s_dir, d_dir = stack.pop()
        try:
            with os.scandir(_fs_path(s_dir)) as it:
                entries = list(it)
        except OSError:
            continue

        sub_dirs: list[tuple[str, str]] = []
        for entry in entries:
            if cancel and cancel():
                raise InterruptedError("cancelled")
            name = entry.name
            s_path = os.path.join(s_dir, name)
            d_path = os.path.join(d_dir, name)
            try:
                st = entry.stat(follow_symlinks=False)
                is_rep = _stat_is_reparse(st)
                attrs = int(getattr(st, "st_file_attributes", 0))
                is_dir = bool(attrs & 0x10) or entry.is_dir(follow_symlinks=False)
            except OSError:
                is_rep = is_reparse_entry(entry)
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False

            if is_rep:
                continue
            d_fs = _fs_path(d_path)
            if not os.path.lexists(d_fs) or _is_reparse(d_path):
                continue
            if is_dir:
                if os.path.isdir(d_fs):
                    dirs_top_down.append((s_path, d_path))
                    sub_dirs.append((s_path, d_path))
                continue
            if not os.path.isdir(d_fs):
                files.append((s_path, d_path))

        for pair in reversed(sub_dirs):
            stack.append(pair)

    return dirs_top_down, files


def _rel_pair(root: str, item_path: str) -> tuple[str, str]:
    """将完整路径转为相对于根目录的 ``(规范相对路径, normcase 键)``。"""
    try:
        rel_raw = os.path.relpath(item_path, root)
    except ValueError:
        return "", ""
    if rel_raw == ".":
        return "", ""
    rel_raw = rel_raw.replace("/", "\\").strip("\\")
    return rel_raw, os.path.normcase(rel_raw)


def _sync_files_acl(
    files: list[tuple[str, str]],
    *,
    src_root: str,
    workers: int,
    admin_mode: bool,
    privileges: frozenset[str],
    default_owner: Any,
    default_group: Any,
    cancel: Callable[[], bool] | None,
    defer_restrictive: bool = False,
) -> tuple[int, int, int, list[tuple[str, str, str, dict[str, Any]]]]:
    """单线程或多线程分批检查并写入普通文件的 ACL，限制性文件可按需延后收口。"""
    applied = 0
    unchanged = 0
    failed = 0
    pending_files: list[tuple[str, str, str, dict[str, Any]]] = []
    if not files:
        return applied, unchanged, failed, pending_files

    def _run_batch(
        batch: list[tuple[str, str]],
    ) -> tuple[int, int, int, list[tuple[str, str, str, dict[str, Any]]]]:
        b_applied = 0
        b_unchanged = 0
        b_failed = 0
        b_pending: list[tuple[str, str, str, dict[str, Any]]] = []
        for s_path, d_path in batch:
            if cancel and cancel():
                break
            if not defer_restrictive:
                status = copy_item_security(
                    s_path,
                    d_path,
                    admin_mode=admin_mode,
                    privileges=privileges,
                    default_owner=default_owner,
                    default_group=default_group,
                )
                if status == "applied":
                    b_applied += 1
                elif status == "unchanged":
                    b_unchanged += 1
                elif status == "failed":
                    b_failed += 1
                continue

            plan = inspect_security_plan(
                s_path,
                admin_mode=admin_mode,
                privileges=privileges,
                default_owner=default_owner,
                default_group=default_group,
            )
            if plan is None:
                continue
            if not plan.get("need_any"):
                b_unchanged += 1
                continue
            if plan.get("defer_file"):
                rel_raw, rel_norm = _rel_pair(src_root, s_path)
                b_pending.append((rel_norm, rel_raw, d_path, plan))
                continue
            ok_app, had_err = apply_security_plan(
                d_path, plan, admin_mode=admin_mode, privileges=privileges
            )
            if had_err:
                b_failed += 1
            elif ok_app:
                b_applied += 1
        return b_applied, b_unchanged, b_failed, b_pending

    max_w = max(1, int(workers or 1))
    if max_w <= 1 or len(files) < _ACL_BATCH_SIZE:
        for idx in range(0, len(files), _ACL_BATCH_SIZE):
            if cancel and cancel():
                raise InterruptedError("cancelled")
            a, u, f, pend = _run_batch(files[idx : idx + _ACL_BATCH_SIZE])
            applied += a
            unchanged += u
            failed += f
            if pend:
                pending_files.extend(pend)
        if cancel and cancel():
            raise InterruptedError("cancelled")
        return applied, unchanged, failed, pending_files

    batches = [files[i : i + _ACL_BATCH_SIZE] for i in range(0, len(files), _ACL_BATCH_SIZE)]
    max_pending = max(16, max_w * 4)
    pending: set[Future[tuple[int, int, int, list[tuple[str, str, str, dict[str, Any]]]]]] = set()
    pool = ThreadPoolExecutor(max_workers=max_w, thread_name_prefix="migrate-acl")
    try:
        for batch in batches:
            if cancel and cancel():
                raise InterruptedError("cancelled")
            pending.add(pool.submit(_run_batch, batch))
            while len(pending) >= max_pending:
                if cancel and cancel():
                    raise InterruptedError("cancelled")
                done, pending = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
                for fut in done:
                    a, u, f, pend = fut.result()
                    applied += a
                    unchanged += u
                    failed += f
                    if pend:
                        pending_files.extend(pend)
        while pending:
            if cancel and cancel():
                raise InterruptedError("cancelled")
            done, pending = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
            for fut in done:
                a, u, f, pend = fut.result()
                applied += a
                unchanged += u
                failed += f
                if pend:
                    pending_files.extend(pend)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)

    if cancel and cancel():
        raise InterruptedError("cancelled")
    return applied, unchanged, failed, pending_files


def sync_tree_metadata(
    src_root: str | os.PathLike[str],
    dst_root: str | os.PathLike[str],
    *,
    cancel: Callable[[], bool] | None = None,
    workers: int = 1,
    include_security: bool = True,
    is_admin_override: bool | None = None,
    defer_restrictive: bool = False,
    default_owner: Any = None,
    default_group: Any = None,
) -> dict[str, Any]:
    """在复制与校验通过后，同步目录时间戳、常规属性及（NTFS 下）安全描述符。

    ``defer_restrictive=True`` 时仅立即写入非限制性 DACL，所有含继承保护、
    拒绝规则或改写所有者的条目暂存至返回字典的 ``pending_dirs`` / ``pending_files``，
    待切换及收尾补齐结束后由 :func:`finalize_deferred_security` 统一收口。
    """
    from .migrate_fs import MigrateError

    src_path = _as_path(src_root)
    dst_path = _as_path(dst_root)
    try:
        dirs_top_down, files = _collect_tree_pairs(src_path, dst_path, cancel=cancel)
    except InterruptedError as exc:
        raise MigrateError("cancelled") from exc

    dirs_timed = 0
    for s_dir, d_dir in reversed(dirs_top_down):
        if cancel and cancel():
            raise MigrateError("cancelled")
        if copy_dir_times_and_attrs(s_dir, d_dir):
            dirs_timed += 1

    acl_enabled = bool(include_security and _is_ntfs_pair(src_path, dst_path))
    if not acl_enabled:
        return {
            "dirs_timed": dirs_timed,
            "acl_applied": 0,
            "acl_unchanged": 0,
            "acl_failed": 0,
            "acl_enabled": False,
            "include_security": bool(include_security),
            "admin_mode": False,
            "defer_restrictive": bool(defer_restrictive),
            "default_owner": None,
            "default_group": None,
            "pending_dirs": [],
            "pending_files": [],
            "refreshed_rels": set(),
        }

    admin_mode = is_admin() if is_admin_override is None else bool(is_admin_override)
    acl_applied = 0
    acl_unchanged = 0
    acl_failed = 0
    pending_dirs: list[tuple[str, str, str, dict[str, Any]]] = []
    pending_files: list[tuple[str, str, str, dict[str, Any]]] = []
    eff_owner = default_owner
    eff_group = default_group

    with security_privilege_scope(is_admin_override=admin_mode) as privileges:
        if admin_mode and eff_owner is None and eff_group is None:
            eff_owner, eff_group = _read_default_owner_group(dst_path)

        # 1. 非限制性且未启用继承保护的目录自顶向下应用，让子项自然承接新继承权限
        for s_dir, d_dir in dirs_top_down:
            if cancel and cancel():
                raise MigrateError("cancelled")
            plan = inspect_security_plan(
                s_dir,
                admin_mode=admin_mode,
                privileges=privileges,
                default_owner=eff_owner,
                default_group=eff_group,
            )
            if plan is None:
                continue
            if not plan.get("need_any"):
                acl_unchanged += 1
                continue
            if plan.get("defer_dir"):
                rel_raw, rel_norm = _rel_pair(src_path, s_dir)
                pending_dirs.append((rel_norm, rel_raw, d_dir, plan))
                continue
            applied, had_err = apply_security_plan(
                d_dir, plan, admin_mode=admin_mode, privileges=privileges
            )
            if had_err:
                acl_failed += 1
            elif applied:
                acl_applied += 1

        # 2. 并发检查并同步普通文件 ACL（纯继承文件已自动跳过写入）
        try:
            f_app, f_unch, f_fail, f_pend = _sync_files_acl(
                files,
                src_root=src_path,
                workers=workers,
                admin_mode=admin_mode,
                privileges=privileges,
                default_owner=eff_owner,
                default_group=eff_group,
                cancel=cancel,
                defer_restrictive=defer_restrictive,
            )
        except InterruptedError as exc:
            raise MigrateError("cancelled") from exc
        acl_applied += f_app
        acl_unchanged += f_unch
        acl_failed += f_fail
        if f_pend:
            pending_files.extend(f_pend)

        # 3. 一步到位模式：当场自底向上收口限制性目录
        if not defer_restrictive:
            for _rel_norm, _rel_raw, d_dir, plan in reversed(pending_dirs):
                if cancel and cancel():
                    raise MigrateError("cancelled")
                applied, had_err = apply_security_plan(
                    d_dir, plan, admin_mode=admin_mode, privileges=privileges
                )
                if had_err:
                    acl_failed += 1
                elif applied:
                    acl_applied += 1
            pending_dirs.clear()

    if cancel and cancel():
        raise MigrateError("cancelled")

    return {
        "dirs_timed": dirs_timed,
        "acl_applied": acl_applied,
        "acl_unchanged": acl_unchanged,
        "acl_failed": acl_failed,
        "acl_enabled": True,
        "include_security": True,
        "admin_mode": admin_mode,
        "defer_restrictive": bool(defer_restrictive),
        "default_owner": eff_owner,
        "default_group": eff_group,
        "pending_dirs": pending_dirs,
        "pending_files": pending_files,
        "refreshed_rels": set(),
    }


def _dedup_pending_items(
    items: list[tuple[str, str, str, dict[str, Any]]],
) -> list[tuple[str, str, str, dict[str, Any]]]:
    """按相对路径键去重（后者覆盖前者）并保留原有相对顺序。"""
    order: dict[str, tuple[str, str, str, dict[str, Any]]] = {}
    for rel_norm, rel_raw, d_path, plan in items:
        key = rel_norm or os.path.normcase(os.path.normpath(d_path))
        order[key] = (rel_norm, rel_raw, d_path, plan)
    return list(order.values())


def _depth_key(rel_norm: str) -> int:
    """计算相对路径层级深度（根目录为 0），供自底向上按深度收口排序。"""
    if not rel_norm:
        return 0
    return rel_norm.count("\\") + 1


def finalize_deferred_security(
    meta_ctx: dict[str, Any] | None,
    *,
    src_root: str | os.PathLike[str] = "",
    dst_root: str | os.PathLike[str] = "",
    is_admin_override: bool | None = None,
) -> dict[str, int]:
    """在切换及收尾静默后统一施加被延后的限制性文件与目录 ACL。"""
    if not meta_ctx or not meta_ctx.get("acl_enabled"):
        return {"acl_applied": 0, "acl_failed": 0}

    p_files = list(meta_ctx.get("pending_files") or [])
    p_dirs = list(meta_ctx.get("pending_dirs") or [])
    if not p_files and not p_dirs:
        return {"acl_applied": 0, "acl_failed": 0}

    src_base = _as_path(src_root)
    dst_base = _as_path(dst_root)
    admin_mode = (
        bool(meta_ctx.get("admin_mode"))
        if is_admin_override is None
        else bool(is_admin_override)
    )
    default_owner = meta_ctx.get("default_owner")
    default_group = meta_ctx.get("default_group")
    if admin_mode and default_owner is None and default_group is None:
        default_owner, default_group = _read_default_owner_group(dst_base)
    refreshed: set[str] = set(meta_ctx.get("refreshed_rels") or ())

    applied_count = 0
    failed_count = 0

    resolved_files = [
        (
            rel_norm,
            rel_raw,
            (os.path.join(dst_base, rel_raw) if rel_raw else dst_base)
            if dst_base
            else d_path,
            plan,
        )
        for rel_norm, rel_raw, d_path, plan in p_files
    ]
    resolved_dirs = [
        (
            rel_norm,
            rel_raw,
            (os.path.join(dst_base, rel_raw) if rel_raw else dst_base)
            if dst_base
            else d_dir,
            plan,
        )
        for rel_norm, rel_raw, d_dir, plan in p_dirs
    ]

    with security_privilege_scope(is_admin_override=admin_mode) as privileges:
        # 1. 先写入所有延后的限制性文件
        for rel_norm, rel_raw, d_path, plan in _dedup_pending_items(resolved_files):
            if not d_path or _is_reparse(d_path) or not os.path.lexists(_fs_path(d_path)):
                continue
            cur_plan = plan
            if rel_norm in refreshed and src_base:
                s_item = os.path.join(src_base, rel_raw) if rel_raw else src_base
                if os.path.lexists(_fs_path(s_item)) and not _is_reparse(s_item):
                    fresh = inspect_security_plan(
                        s_item,
                        admin_mode=admin_mode,
                        privileges=privileges,
                        default_owner=default_owner,
                        default_group=default_group,
                    )
                    if fresh is None:
                        continue
                    cur_plan = fresh
            if not cur_plan or not cur_plan.get("need_any"):
                continue
            ok_app, had_err = apply_security_plan(
                d_path, cur_plan, admin_mode=admin_mode, privileges=privileges
            )
            if had_err:
                failed_count += 1
            elif ok_app:
                applied_count += 1

        # 2. 再按层级由深到浅（自底向上）写入延后的限制性/改所有者目录
        dedup_dirs = _dedup_pending_items(resolved_dirs)
        dedup_dirs.sort(key=lambda item: _depth_key(item[0]), reverse=True)
        for rel_norm, rel_raw, d_dir, plan in dedup_dirs:
            if not d_dir or _is_reparse(d_dir) or not os.path.isdir(_fs_path(d_dir)):
                continue
            cur_plan = plan
            if rel_norm in refreshed and src_base:
                s_item = os.path.join(src_base, rel_raw) if rel_raw else src_base
                if os.path.isdir(_fs_path(s_item)) and not _is_reparse(s_item):
                    fresh = inspect_security_plan(
                        s_item,
                        admin_mode=admin_mode,
                        privileges=privileges,
                        default_owner=default_owner,
                        default_group=default_group,
                    )
                    if fresh is None:
                        continue
                    cur_plan = fresh
            if not cur_plan or not cur_plan.get("need_any"):
                continue
            ok_app, had_err = apply_security_plan(
                d_dir, cur_plan, admin_mode=admin_mode, privileges=privileges
            )
            if had_err:
                failed_count += 1
            elif ok_app:
                applied_count += 1

    meta_ctx["pending_files"] = []
    meta_ctx["pending_dirs"] = []
    meta_ctx["acl_applied"] = int(meta_ctx.get("acl_applied") or 0) + applied_count
    meta_ctx["acl_failed"] = int(meta_ctx.get("acl_failed") or 0) + failed_count
    return {"acl_applied": applied_count, "acl_failed": failed_count}


def sync_changed_entries_metadata(
    src_root: str | os.PathLike[str],
    dst_root: str | os.PathLike[str],
    rels: Iterable[str],
    *,
    include_security: bool = True,
    is_admin_override: bool | None = None,
    default_owner: Any = None,
    default_group: Any = None,
    synced_info: dict[str, set[str]] | None = None,
    meta_ctx: dict[str, Any] | None = None,
) -> dict[str, int]:
    """对切换后补齐的增量条目同步 ACL 与中间目录元数据，并自底向上还原受影响父目录时间戳。"""
    src_path = _as_path(src_root)
    dst_path = _as_path(dst_root)
    if not src_path or not dst_path or _is_reparse(src_path) or _is_reparse(dst_path):
        return {"acl_applied": 0, "acl_failed": 0}
    if not os.path.isdir(_fs_path(src_path)) or not os.path.isdir(_fs_path(dst_path)):
        return {"acl_applied": 0, "acl_failed": 0}

    from .fs_paths import is_under_path

    # 1. 统一规范化并去重相对路径
    norm_rels: dict[str, str] = {}
    for raw in rels or ():
        text = str(raw or "").strip().replace("/", "\\").strip("\\")
        if not text or text == ".":
            continue
        norm_rels.setdefault(os.path.normcase(text), text)

    new_dirs_norm: set[str] = set()
    for raw in (synced_info or {}).get("new_dirs") or ():
        text = str(raw or "").strip().replace("/", "\\").strip("\\")
        if text and text != ".":
            k = os.path.normcase(text)
            new_dirs_norm.add(k)
            norm_rels.setdefault(k, text)

    if not norm_rels:
        return {"acl_applied": 0, "acl_failed": 0}

    # 仅新整棵创建的子目录需要全子树同步（合并去重只保留最顶层新目录，防嵌套重扫）
    new_subtree_roots: dict[str, str] = {}
    for k in sorted(new_dirs_norm, key=_depth_key):
        raw = norm_rels.get(k, k)
        s_dir = os.path.join(src_path, raw)
        d_dir = os.path.join(dst_path, raw)
        if not is_under_path(d_dir, dst_path):
            continue
        if (
            not os.path.isdir(_fs_path(s_dir))
            or not os.path.isdir(_fs_path(d_dir))
            or _is_reparse(s_dir)
            or _is_reparse(d_dir)
        ):
            continue
        covered = False
        parent_k = os.path.dirname(k)
        while parent_k:
            if parent_k in new_subtree_roots:
                covered = True
                break
            parent_k = os.path.dirname(parent_k)
        if not covered:
            new_subtree_roots[k] = raw

    def _under_new_subtree(key: str) -> bool:
        if key in new_subtree_roots:
            return True
        cur = os.path.dirname(key)
        while cur:
            if cur in new_subtree_roots:
                return True
            cur = os.path.dirname(cur)
        return False

    defer_mode = bool(meta_ctx and meta_ctx.get("defer_restrictive"))
    acl_enabled = bool(include_security and _is_ntfs_pair(src_path, dst_path))
    admin_mode = is_admin() if is_admin_override is None else bool(is_admin_override)

    eff_owner = default_owner if default_owner is not None else (
        meta_ctx.get("default_owner") if meta_ctx is not None else None
    )
    eff_group = default_group if default_group is not None else (
        meta_ctx.get("default_group") if meta_ctx is not None else None
    )
    if acl_enabled and admin_mode and eff_owner is None and eff_group is None:
        eff_owner, eff_group = _read_token_default_owner_group()

    applied_total = 0
    failed_total = 0

    # 3. 先确定所有受影响祖先目录、新子树外文件等范围前，统一以单次特权作用域包裹新子树同步与增量写，
    #    避免每棵新建子树重复开关特权或重复查令牌默认 SID
    affected_dirs: dict[str, tuple[str, str, str]] = {"": ("", src_path, dst_path)}
    acl_dir_candidates: dict[str, tuple[str, str, str]] = {}
    file_targets: list[tuple[str, str, str, str]] = []
    seen_files: set[str] = set()

    def _collect_ancestors(rel_raw: str) -> None:
        parts = [p for p in rel_raw.replace("/", "\\").split("\\") if p and p != "."]
        cur_raw = ""
        for part in parts:
            cur_raw = os.path.join(cur_raw, part) if cur_raw else part
            cur_norm = os.path.normcase(cur_raw)
            s_d = os.path.join(src_path, cur_raw)
            d_d = os.path.join(dst_path, cur_raw)
            if (
                os.path.isdir(_fs_path(s_d))
                and os.path.isdir(_fs_path(d_d))
                and not _is_reparse(s_d)
                and not _is_reparse(d_d)
            ):
                affected_dirs.setdefault(cur_norm, (cur_raw, s_d, d_d))
                if not _under_new_subtree(cur_norm):
                    acl_dir_candidates.setdefault(cur_norm, (cur_raw, s_d, d_d))

    for k, rel_raw in norm_rels.items():
        if _under_new_subtree(k):
            parent_raw = os.path.dirname(rel_raw).strip("\\")
            if parent_raw:
                _collect_ancestors(parent_raw)
            continue
        s_item = os.path.join(src_path, rel_raw)
        d_item = os.path.join(dst_path, rel_raw)
        if not is_under_path(d_item, dst_path):
            continue
        if not os.path.lexists(_fs_path(s_item)) or not os.path.lexists(_fs_path(d_item)):
            parent_raw = os.path.dirname(rel_raw).strip("\\")
            if parent_raw:
                _collect_ancestors(parent_raw)
            continue
        if _is_reparse(s_item) or _is_reparse(d_item):
            continue
        if os.path.isdir(_fs_path(s_item)) and os.path.isdir(_fs_path(d_item)):
            # 仅为目录自身与祖先补齐时间戳与自身 ACL，绝不整树重扫已有子项
            _collect_ancestors(rel_raw)
            continue
        if not os.path.isdir(_fs_path(d_item)):
            if k not in seen_files:
                seen_files.add(k)
                file_targets.append((k, rel_raw, s_item, d_item))
            parent_raw = os.path.dirname(rel_raw).strip("\\")
            if parent_raw:
                _collect_ancestors(parent_raw)

    # 4. 自底向上恢复受影响老目录/祖先目录（含根目录）的时间戳与常规属性
    for cur_norm in sorted(affected_dirs, key=_depth_key, reverse=True):
        if _under_new_subtree(cur_norm):
            continue
        _raw, s_d, d_d = affected_dirs[cur_norm]
        copy_dir_times_and_attrs(s_d, d_d)

    local_deferred_dirs: list[tuple[str, str, dict[str, Any]]] = []
    priv_cm = (
        security_privilege_scope(is_admin_override=admin_mode)
        if acl_enabled
        else nullcontext(frozenset())
    )
    with priv_cm as privileges:
        # 2. 对真正整棵新建出来的子树执行元数据同步（共享外层特权作用域与默认 Owner/Group）
        for _k, raw in new_subtree_roots.items():
            s_sub = os.path.join(src_path, raw)
            d_sub = os.path.join(dst_path, raw)
            sub_stats = sync_tree_metadata(
                s_sub,
                d_sub,
                include_security=include_security,
                is_admin_override=admin_mode,
                defer_restrictive=defer_mode,
                default_owner=eff_owner,
                default_group=eff_group,
            )
            applied_total += int(sub_stats.get("acl_applied") or 0)
            failed_total += int(sub_stats.get("acl_failed") or 0)
            if defer_mode and meta_ctx is not None:
                refreshed = meta_ctx.setdefault("refreshed_rels", set())
                for _rn, child_rel_raw, child_dst, child_plan in sub_stats.get("pending_files") or ():
                    full_raw = os.path.join(raw, child_rel_raw) if child_rel_raw else raw
                    full_norm = os.path.normcase(full_raw.replace("/", "\\").strip("\\"))
                    # 新采出的 child_plan 已是最新状态，无需在 finalize 时再次 inspect
                    refreshed.discard(full_norm)
                    meta_ctx.setdefault("pending_files", []).append(
                        (full_norm, full_raw, child_dst, child_plan)
                    )
                for _rn, child_rel_raw, child_dst, child_plan in sub_stats.get("pending_dirs") or ():
                    full_raw = os.path.join(raw, child_rel_raw) if child_rel_raw else raw
                    full_norm = os.path.normcase(full_raw.replace("/", "\\").strip("\\"))
                    refreshed.discard(full_norm)
                    meta_ctx.setdefault("pending_dirs", []).append(
                        (full_norm, full_raw, child_dst, child_plan)
                    )

        if acl_enabled:
            refreshed = meta_ctx.setdefault("refreshed_rels", set()) if meta_ctx is not None else None
            # 5.1 自浅到深检查非根中间/受影响目录自身 ACL
            for cur_norm in sorted(acl_dir_candidates, key=_depth_key):
                cur_raw, s_d, d_d = acl_dir_candidates[cur_norm]
                plan = inspect_security_plan(
                    s_d,
                    admin_mode=admin_mode,
                    privileges=privileges,
                    default_owner=eff_owner,
                    default_group=eff_group,
                )
                if plan is None or not plan.get("need_any"):
                    if defer_mode and refreshed is not None:
                        refreshed.add(cur_norm)
                    continue
                if plan.get("defer_dir"):
                    if defer_mode and meta_ctx is not None:
                        if refreshed is not None:
                            refreshed.discard(cur_norm)
                        meta_ctx.setdefault("pending_dirs", []).append(
                            (cur_norm, cur_raw, d_d, plan)
                        )
                    else:
                        local_deferred_dirs.append((cur_norm, d_d, plan))
                    continue
                if defer_mode and refreshed is not None:
                    refreshed.add(cur_norm)
                ok_app, had_err = apply_security_plan(
                    d_d, plan, admin_mode=admin_mode, privileges=privileges
                )
                if had_err:
                    failed_total += 1
                elif ok_app:
                    applied_total += 1

            # 5.2 同步变动普通文件的 ACL（限制性文件按模式决定延后或即时写）
            for k, rel_raw, s_f, d_f in file_targets:
                plan = inspect_security_plan(
                    s_f,
                    admin_mode=admin_mode,
                    privileges=privileges,
                    default_owner=eff_owner,
                    default_group=eff_group,
                )
                if plan is None or not plan.get("need_any"):
                    if defer_mode and refreshed is not None:
                        refreshed.add(k)
                    continue
                if defer_mode and meta_ctx is not None and plan.get("defer_file"):
                    if refreshed is not None:
                        refreshed.discard(k)
                    meta_ctx.setdefault("pending_files", []).append((k, rel_raw, d_f, plan))
                    continue
                if defer_mode and refreshed is not None:
                    refreshed.add(k)
                ok_app, had_err = apply_security_plan(
                    d_f, plan, admin_mode=admin_mode, privileges=privileges
                )
                if had_err:
                    failed_total += 1
                elif ok_app:
                    applied_total += 1

            # 5.3 非两段式模式下，本地自底向上收口受限中间目录
            for _cur_norm, d_d, plan in sorted(
                local_deferred_dirs, key=lambda item: _depth_key(item[0]), reverse=True
            ):
                ok_app, had_err = apply_security_plan(
                    d_d, plan, admin_mode=admin_mode, privileges=privileges
                )
                if had_err:
                    failed_total += 1
                elif ok_app:
                    applied_total += 1

    if meta_ctx is not None:
        meta_ctx["acl_applied"] = int(meta_ctx.get("acl_applied") or 0) + applied_total
        meta_ctx["acl_failed"] = int(meta_ctx.get("acl_failed") or 0) + failed_total
    return {"acl_applied": applied_total, "acl_failed": failed_total}
