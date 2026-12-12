"""唯一后端互斥锁、固定落点运行时状态文件、健康验真与新版/提权优雅交接。"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

from core import applog, user_dirs
from version import compare_versions

DEFAULT_BACKEND_MUTEX = "Local\\WhoShitsOnMyC_Backend"
_APP_DIR_NAME = "WhoShitsOnMyC"
_DATA_DIR_POINTER = "WhoShitsOnMyC.data-dir"
RUNTIME_FILENAME = "runtime.json"
INSTALL_FILENAME = "install.json"
GUI_TOKEN_FILENAME = ".gui-token"
CLI_LAUNCH_FILENAME = "cli-launch.json"


_SID_RE = re.compile(r"^S-1-\d+(?:-\d+)+$")


def _get_current_user_sid_windows() -> str:
    """获取当前进程令牌对应的用户 SID 字符串（UAC 提权态下仍为当前登录用户的个人 SID）。"""
    if os.name != "nt":
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        advapi32.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

        TOKEN_QUERY = 0x0008
        TOKEN_USER = 1
        htok = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(htok)
        ):
            return ""
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(htok, TOKEN_USER, None, 0, ctypes.byref(needed))
            if needed.value <= 0:
                return ""
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(
                htok, TOKEN_USER, buf, needed.value, ctypes.byref(needed)
            ):
                return ""
            sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p)).contents.value
            if not sid_ptr:
                return ""
            str_ptr = ctypes.c_void_p()
            if not advapi32.ConvertSidToStringSidW(
                ctypes.c_void_p(sid_ptr), ctypes.byref(str_ptr)
            ):
                return ""
            if not str_ptr.value:
                return ""
            try:
                sid = ctypes.wstring_at(str_ptr.value).strip()
            finally:
                kernel32.LocalFree(str_ptr)
            return sid if _SID_RE.match(sid) else ""
        finally:
            kernel32.CloseHandle(htok)
    except Exception:  # noqa: BLE001
        return ""


def _build_gui_token_sddl(user_sid: str = "") -> str:
    """构造 .gui-token 的保护 DACL SDDL。

    在 Windows UAC 提权后台下，新建文件的默认属主是 BUILTIN\\Administrators（BA），
    仅授予 SY/BA/OW 会把独立启动的普通权限桌面 GUI 拒之门外；显式授予当前登录用户
    SID（TokenUser）访问权限可确保同用户普通/管理员进程互通且不暴露给本机其他账户。
    若后台运行在 SYSTEM 账户或无法取得用户 SID，则回退授予当前交互登录用户（IU）只读。
    """
    base = "D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)"
    sid = str(user_sid or "").strip()
    if sid and _SID_RE.match(sid) and sid not in ("S-1-5-18", "S-1-5-32-544"):
        return f"{base}(A;;FA;;;{sid})"
    return f"{base}(A;;FR;;;IU)"


def _restrict_file_acl_windows(path: str) -> None:
    """在 Windows 上收紧凭据文件 DACL，阻止继承且仅向系统/管理员/当前用户开放访问。"""
    if os.name != "nt" or not path:
        return
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        advapi32.SetFileSecurityW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        advapi32.SetFileSecurityW.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        sddl = _build_gui_token_sddl(_get_current_user_sid_windows())
        sd = ctypes.c_void_p()
        ok = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(sd), None
        )
        if not ok or not sd.value:
            return
        try:
            DACL_SECURITY_INFORMATION = 0x00000004
            PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
            advapi32.SetFileSecurityW(
                os.path.abspath(path),
                DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                sd,
            )
        finally:
            kernel32.LocalFree(sd)
    except Exception:  # noqa: BLE001
        pass


def gui_token_file_for_runtime(runtime_path: str | None = None) -> str:
    """计算与 runtime.json 同级的桌面 GUI 会话凭据文件路径。"""
    base_runtime = os.path.abspath(runtime_path or default_runtime_file_path())
    parent = os.path.dirname(base_runtime)
    return os.path.join(parent, GUI_TOKEN_FILENAME)


def write_gui_token_state(path: str, payload: dict[str, Any]) -> str:
    """原子写入受权限保护的桌面会话凭据文件，供本机可信桌面进程与同源交接使用。"""
    target = os.path.abspath(path or gui_token_file_for_runtime())
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{target}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        _restrict_file_acl_windows(tmp)
        os.replace(tmp, target)
        _restrict_file_acl_windows(target)
        return target
    except OSError as exc:
        applog.warn(f"write gui token state failed | {exc}")
        return ""
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def read_gui_token_state(runtime_path: str | None = None) -> dict[str, Any] | None:
    """读取桌面会话凭据文件；不存在或损坏返回 None。"""
    candidates = [gui_token_file_for_runtime(runtime_path)]
    if not runtime_path:
        fallback = os.path.abspath(
            os.path.join(tempfile.gettempdir(), _APP_DIR_NAME, GUI_TOKEN_FILENAME)
        )
        if os.path.normcase(fallback) != os.path.normcase(candidates[0]):
            candidates.append(fallback)
    for cand in candidates:
        if not os.path.isfile(cand):
            continue
        try:
            with open(cand, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            if isinstance(obj, dict):
                return obj
        except PermissionError as exc:
            applog.warn(f"read gui token state permission denied | {exc}")
            continue
        except (OSError, ValueError):
            continue
    return None


def read_gui_token(
    runtime_path: str | None = None,
    *,
    expected_port: int = 0,
    expected_instance_id: str = "",
) -> str:
    """读取与目标后端实例匹配的桌面会话凭据；不匹配或缺失返回空串。"""
    obj = read_gui_token_state(runtime_path)
    if not obj:
        return ""
    if expected_port and int(obj.get("port") or 0) != int(expected_port):
        return ""
    if expected_instance_id and str(obj.get("instance_id") or "") != str(expected_instance_id):
        return ""
    return str(obj.get("token") or "").strip()


def remove_gui_token_state(path: str, expected_instance_id: str) -> None:
    """仅当凭据文件中的 instance_id 与当前实例一致时删除，防误删继任后端凭据。"""
    if not path or not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cur = json.load(fh)
        if not isinstance(cur, dict):
            return
        if str(cur.get("instance_id") or "") != str(expected_instance_id or ""):
            return
        os.remove(path)
    except (OSError, ValueError):
        pass


def resolve_effective_data_dir() -> str:
    """按当前运行账户与 ``WhoShitsOnMyC.data-dir`` 指针定位生效的数据目录。

    统一委托 :func:`core.store.resolve_effective_data_dir`，消除双份指针解析逻辑。
    """
    from core import store

    return store.resolve_effective_data_dir()


def install_file_for_runtime(runtime_path: str | None = None) -> str:
    """计算持久化程序位置记录文件路径（正常退出不删除，仅卸载时清理）。"""
    override = os.environ.get("WSMC_INSTALL_FILE", "").strip()
    if override:
        return os.path.abspath(override)
    base_runtime = os.path.abspath(runtime_path or default_runtime_file_path())
    parent = os.path.dirname(base_runtime)
    return os.path.join(parent, INSTALL_FILENAME)


def current_launch_cmd() -> list[str]:
    """返回当前程序用于重新拉起后台的基础命令列表（兼容打包单文件态与源码态）。"""
    if getattr(sys, "frozen", False):
        return [os.path.abspath(sys.executable or "")]
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app_py = os.path.join(repo_root, "app.py")
    if os.path.isfile(app_py):
        return [os.path.abspath(sys.executable or ""), app_py]
    return [os.path.abspath(sys.executable or "")]


def write_install_state(path: str, payload: dict[str, Any]) -> str:
    """原子写入持久化程序位置记录（供软件关闭后外部 CLI 自动拉起后台）。"""
    target = os.path.abspath(path or install_file_for_runtime())
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{target}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, target)
        return target
    except OSError as exc:
        applog.warn(f"write install state failed | {exc}")
        return ""
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def read_install_state(path: str | None = None) -> dict[str, Any] | None:
    """读取持久化程序位置记录；不存在或损坏返回 None。"""
    target = os.path.abspath(path or install_file_for_runtime())
    if not os.path.isfile(target):
        return None
    try:
        with open(target, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def remove_install_state(path: str | None = None) -> None:
    """移除持久化程序位置记录（仅在卸载并清空数据时调用）。"""
    target = os.path.abspath(path or install_file_for_runtime())
    try:
        if os.path.isfile(target):
            os.remove(target)
    except OSError:
        pass


def default_runtime_file_path() -> str:
    """计算运行时状态文件路径：位于当前生效的数据目录内（与 settings.yaml 同级）。

    优先级：环境变量 ``WSMC_RUNTIME_FILE`` → 当前生效数据目录 ``runtime.json``。
    """
    override = os.environ.get("WSMC_RUNTIME_FILE", "").strip()
    if override:
        return os.path.abspath(override)
    return os.path.join(resolve_effective_data_dir(), RUNTIME_FILENAME)


def write_runtime_state(path: str, payload: dict[str, Any]) -> str:
    """原子写入运行时状态文件；主目录不可写时回退系统临时子目录。"""
    target = os.path.abspath(path or default_runtime_file_path())
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

    def _atomic_write(dst: str) -> None:
        parent = os.path.dirname(dst)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{dst}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, dst)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    try:
        _atomic_write(target)
        return target
    except OSError as exc:
        applog.warn(f"write runtime state failed, falling back to temp | {exc}")
        fallback = os.path.join(tempfile.gettempdir(), _APP_DIR_NAME, RUNTIME_FILENAME)
        _atomic_write(fallback)
        return fallback


def read_runtime_state(path: str | None = None) -> dict[str, Any] | None:
    """读取运行时状态文件；不存在或损坏返回 None。"""
    target = os.path.abspath(path or default_runtime_file_path())
    candidates = [target]
    if not path:
        fallback = os.path.abspath(os.path.join(tempfile.gettempdir(), _APP_DIR_NAME, RUNTIME_FILENAME))
        if os.path.normcase(fallback) != os.path.normcase(target):
            candidates.append(fallback)
    for cand in candidates:
        if not os.path.isfile(cand):
            continue
        try:
            with open(cand, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            if isinstance(obj, dict):
                return obj
        except PermissionError as exc:
            applog.warn(f"read gui token state permission denied | {exc}")
            continue
        except (OSError, ValueError):
            continue
    return None


def cli_launch_file_for_runtime(runtime_file: str | None = None) -> str:
    """计算与 runtime.json 同级的 CLI 自动拉起记录文件路径。

    优先级：环境变量 ``WSMC_CLI_LAUNCH_FILE`` → 与 ``runtime_file`` 同级的 ``cli-launch.json``。
    """
    override = os.environ.get("WSMC_CLI_LAUNCH_FILE", "").strip()
    if override:
        return os.path.abspath(override)
    if not runtime_file:
        return ""
    return os.path.join(os.path.dirname(os.path.abspath(runtime_file)), CLI_LAUNCH_FILENAME)


def clear_cli_launch_state(
    runtime_file: str,
    *,
    expected_instance_id: str | None = None,
    not_instance_id: str | None = None,
) -> bool:
    """清理同目录的 cli-launch.json。

    - 指定 ``expected_instance_id`` 时，仅当文件内 ``instance_id`` 与之匹配时删除；
    - 指定 ``not_instance_id`` 时，仅当文件内 ``instance_id`` 与之不同时删除（清理陈旧实例残留）。
    """
    target = cli_launch_file_for_runtime(runtime_file)
    if not target or not os.path.isfile(target):
        return False
    try:
        if expected_instance_id is not None or not_instance_id is not None:
            with open(target, encoding="utf-8") as f:
                data = json.load(f)
            file_iid = str((data or {}).get("instance_id") or "") if isinstance(data, dict) else ""
            if expected_instance_id is not None and file_iid != str(expected_instance_id):
                return False
            if not_instance_id is not None and file_iid == str(not_instance_id):
                return False
        os.remove(target)
        return True
    except (OSError, ValueError):
        return False


def remove_runtime_state(path: str, expected_instance_id: str) -> None:
    """仅当状态文件中的 ``instance_id`` 与自己一致时删除，防误删继任后端的文件。"""
    if not path:
        return
    try:
        cur = read_runtime_state(path)
        if cur is None:
            return
        if str(cur.get("instance_id") or "") != str(expected_instance_id or ""):
            return
        os.remove(path)
    except OSError:
        pass


def probe_backend_health(
    port: int,
    *,
    expected_instance_id: str | None = None,
    timeout: float = 1.5,
) -> dict[str, Any] | None:
    """通过本地回环健康检查验真运行中的后端。"""
    if not port or port <= 0 or port > 65535:
        return None
    url = f"http://127.0.0.1:{int(port)}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(body, dict) or not body.get("ok"):
        return None
    data = body.get("data")
    if not isinstance(data, dict):
        return None
    if expected_instance_id and str(data.get("instance_id") or "") != str(expected_instance_id):
        return None
    return data


def discover_running_backend(
    runtime_path: str | None = None,
    *,
    timeout: float = 1.5,
) -> dict[str, Any] | None:
    """发现并验真正在运行的唯一后端；遇到僵尸状态文件返回 None。"""
    state = read_runtime_state(runtime_path)
    if not state:
        return None
    try:
        port = int(state.get("port") or 0)
    except (TypeError, ValueError):
        return None
    iid = str(state.get("instance_id") or "")
    if not port or not iid:
        return None
    health = probe_backend_health(port, expected_instance_id=iid, timeout=timeout)
    if health is None:
        return None
    merged = dict(state)
    merged.update(health)
    merged["port"] = port
    return merged


def should_request_handover(
    existing: dict[str, Any],
    *,
    my_version: str,
    my_admin: bool,
) -> bool:
    """判断新启动进程是否应请求旧后端优雅交接（版本更高，或从非管理员提权为管理员）。"""
    old_ver = str(existing.get("app_version") or "0.0.0")
    old_admin = bool(existing.get("admin"))
    if my_admin and not old_admin:
        return True
    try:
        if compare_versions(my_version, old_ver) > 0:
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def request_handover_if_needed(
    existing: dict[str, Any],
    *,
    my_version: str,
    my_admin: bool,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """新版或提权进程启动时尝试优雅交接旧后端。

    Returns:
        ``{"status": "keep"}`` 不需要交接；
        ``{"status": "handed_over"}`` 旧后端已优雅退出；
        ``{"status": "busy", "error": ...}`` 旧后端正在执行长任务，拒绝强杀；
        ``{"status": "failed", "error": ...}`` 通信失败或等待超时。
    """
    if not should_request_handover(existing, my_version=my_version, my_admin=my_admin):
        return {"status": "keep"}

    port = int(existing.get("port") or 0)
    iid = str(existing.get("instance_id") or "")
    gui_tok = str(existing.get("gui_token") or "").strip()
    if not gui_tok:
        gui_tok = read_gui_token(expected_port=port, expected_instance_id=iid)
    url = f"http://127.0.0.1:{port}/api/control/shutdown"
    headers = {"Content-Type": "application/json", "X-Wsmc-Source": "gui"}
    if gui_tok:
        headers["X-Wsmc-Token"] = gui_tok
    req = urllib.request.Request(
        url,
        data=json.dumps({"reason": "handover"}).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    had_gui = False
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if not body.get("ok"):
                err = body.get("error") or {}
                if err.get("code") == "BUSY":
                    return {"status": "busy", "error": err}
                return {"status": "failed", "error": err}
            had_gui = bool((body.get("data") or {}).get("had_gui"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = {}
        err = (body or {}).get("error") or {"code": "HTTP_ERROR", "message": str(exc)}
        if exc.code == 409 or err.get("code") == "BUSY":
            return {"status": "busy", "error": err}
        return {"status": "failed", "error": err}
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "error": {"code": "CONN_ERROR", "message": str(exc)}}

    # 轮询确认旧后端确实已停止服务并释放端口
    deadline = time.time() + max(0.5, float(timeout))
    while time.time() < deadline:
        if probe_backend_health(port, expected_instance_id=iid, timeout=0.3) is None:
            return {"status": "handed_over", "had_gui": had_gui}
        time.sleep(0.05)
    return {"status": "failed", "error": {"code": "TIMEOUT", "message": "old backend did not exit in time"}}


def _make_shared_mutex_sa():
    """构造允许同登录会话普通/管理员互访的 SECURITY_ATTRIBUTES（委托 ``core.win_env``）。"""
    from core.win_env import make_shared_mutex_sa

    return make_shared_mutex_sa()


class BackendMutex:
    """唯一后端实例互斥锁（Windows 命名互斥量，非 Windows 平台为空操作）。"""

    def __init__(self, name: str = DEFAULT_BACKEND_MUTEX) -> None:
        self._name = name
        self._handle: int | None = None

    def acquire(self) -> bool:
        if os.name != "nt":
            return True
        if self._handle is not None:
            return True
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.restype = ctypes.c_void_p
            k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, ctypes.c_wchar_p]
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            sa, sd = _make_shared_mutex_sa()
            try:
                sa_ptr = ctypes.byref(sa) if sa is not None else None
                handle = k32.CreateMutexW(sa_ptr, True, self._name)
                err = ctypes.get_last_error()
            finally:
                if sd is not None and sd.value:
                    try:
                        k32.LocalFree.argtypes = [ctypes.c_void_p]
                        k32.LocalFree.restype = ctypes.c_void_p
                        k32.LocalFree(sd)
                    except Exception:  # noqa: BLE001
                        pass
            if not handle:
                if err == 5:  # ERROR_ACCESS_DENIED: 高权限后端已持有互斥量
                    return False
                return True
            if err == 183:  # ERROR_ALREADY_EXISTS
                k32.CloseHandle(ctypes.c_void_p(handle))
                return False
            self._handle = int(handle)
            return True
        except Exception:  # noqa: BLE001
            return True

    def release(self) -> None:
        if os.name != "nt" or self._handle is None:
            return
        try:
            import ctypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle(ctypes.c_void_p(self._handle))
        except Exception:  # noqa: BLE001
            pass
        self._handle = None


def current_exe_path() -> str:
    """当前可执行程序绝对路径。"""
    return os.path.abspath(sys.executable or "")
