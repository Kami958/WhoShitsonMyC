"""单实例互斥：抢锁、唤回已有窗口、已在运行的提示。"""

from __future__ import annotations

from core import applog, i18n
import os



_SINGLE_INSTANCE_MUTEX = "Local\\WhoShitsOnMyC_SingleInstance"


def _make_shared_mutex_sa():
    """构造允许同登录会话普通/管理员进程互访的 SECURITY_ATTRIBUTES（委托 ``core.win_env``）。"""
    from core.win_env import make_shared_mutex_sa

    return make_shared_mutex_sa()


def _acquire_single_instance() -> bool:
    """登记本进程为唯一实例；已有实例在运行返回 False。

    非 Windows 平台不做检测恒返回 True；若遇到 ERROR_ACCESS_DENIED (5)
    说明高权限实例已持有同名互斥量，必须返回 False。
    """
    global _single_instance_handle
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p, wintypes.BOOL, ctypes.c_wchar_p
        ]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = wintypes.BOOL
        sa, sd = _make_shared_mutex_sa()
        try:
            sa_ptr = ctypes.byref(sa) if sa is not None else None
            handle = kernel32.CreateMutexW(sa_ptr, True, _SINGLE_INSTANCE_MUTEX)
            err = ctypes.get_last_error()
        finally:
            if sd is not None and sd.value:
                try:
                    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
                    kernel32.LocalFree.restype = ctypes.c_void_p
                    kernel32.LocalFree(sd)
                except Exception:  # noqa: BLE001
                    pass
        if not handle:
            if err == 5:  # ERROR_ACCESS_DENIED: 高权限实例已持有互斥量
                return False
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return False
        _single_instance_handle = handle
        return True
    except Exception:  # noqa: BLE001
        return True


def _matches_app_window_title(title: str) -> bool:
    """判断窗口标题是否属于本程序主窗口（委托 ``core.win_env``）。"""
    from core.win_env import matches_app_window_title

    return matches_app_window_title(title)


def _activate_existing_window() -> bool:
    """把已运行实例的主窗口还原并带到前台；找不到返回 False（委托 ``core.win_env``）。"""
    from core.win_env import activate_existing_app_window

    return activate_existing_app_window(topmost_nudge=False)


_single_instance_handle = None


def _release_single_instance() -> None:
    """放弃单实例锁。

    仅用于「立即重启」：必须先把锁放掉再拉起新进程，否则新进程会被
    判定为重复启动而直接退出，用户看到的是窗口消失、什么都没恢复。
    """
    global _single_instance_handle
    if os.name != "nt" or not _single_instance_handle:
        return
    try:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle(ctypes.c_void_p(_single_instance_handle))
    except Exception as exc:  # noqa: BLE001 - 放锁失败不影响后续启动新进程
        applog.warn(f"release single instance failed: {exc}")
    _single_instance_handle = None


def _warn_already_running() -> None:
    """已有实例时弹原生提示：本次启动没有继续，且不改变已有窗口的权限。

    找到旧窗口能唤回也不能静默退出：用户以管理员方式重新启动时，看到的旧窗口
    仍是非管理员权限，没有提示会让人以为权限已经跟着改变。
    """
    msg = i18n.t(
        (
            "WhoShitsOnMyC 已经在运行，本次启动没有继续。\n\n"
            "已有窗口的权限不会因为本次启动而改变。如果需要在管理员权限下使用，"
            "请先关闭已有窗口，再重新启动程序。"
        ),
        (
            "WhoShitsOnMyC is already running, so this launch did not continue.\n\n"
            "This launch does not change the permissions of the existing window. "
            "If you need administrator rights, close the existing window first and "
            "then start the app again."
        ),
    )
    title = "WhoShitsOnMyC"
    from core.win_env import show_message_box

    if not show_message_box(msg, title, 0x30):
        applog.warn(f"already running (MessageBox failed): {msg}")
