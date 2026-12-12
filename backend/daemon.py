"""双进程 A3 守护与脱离拉起：纯后端托盘常驻进程 + 按需独立拉起 GUI 窗口进程。"""

from __future__ import annotations

import datetime
import os
import subprocess
import sys
import threading
import time
from typing import Any

from core import applog, i18n, logsync, memprobe, schedules, store
from core.compress import sweep_stale_temp_dbs
from core.snapshots_store import sweep_stale_staging_files
from version import __version__ as APP_VERSION

from .runtime_state import (
    DEFAULT_BACKEND_MUTEX,
    BackendMutex,
    discover_running_backend,
    request_handover_if_needed,
)
from .service import create_backend_service
from .tray import TrayController, _enable_tray_dpi_awareness

_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_CREATE_NO_WINDOW = 0x08000000


def _base_launch_cmd() -> list[str]:
    """返回当前程序（源码态或打包单文件态）的基础启动命令列表。"""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app_py = os.path.join(repo_root, "app.py")
    return [sys.executable, app_py]


_PYI_STRIP_EXACT = frozenset(("_MEIPASS", "_MEIPASS2"))
_PYI_STRIP_FROZEN = frozenset(("PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY"))


def _is_pyinstaller_env_key(key: str, *, is_frozen: bool) -> bool:
    if key.startswith("_PYI_") or key in _PYI_STRIP_EXACT:
        return True
    return is_frozen and key in _PYI_STRIP_FROZEN


def clean_pyinstaller_env(
    base_env: dict[str, str] | None = None,
    *,
    frozen: bool | None = None,
) -> dict[str, str]:
    """清理继承自父进程的 PyInstaller 运行环境，避免子进程复用已删除的临时解压目录。"""
    env = dict(os.environ if base_env is None else base_env)
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    for key in list(env.keys()):
        if _is_pyinstaller_env_key(key, is_frozen=is_frozen):
            env.pop(key, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _spawn_detached(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    no_window: bool = True,
) -> subprocess.Popen:
    """脱离父进程与作业对象绑定独立拉起子进程，防止一端关闭拖死另一端。"""
    kwargs: dict[str, Any] = {
        "close_fds": True,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": clean_pyinstaller_env(env),
    }
    if os.name == "nt":
        flags = _CREATE_NEW_PROCESS_GROUP | (_CREATE_NO_WINDOW if no_window else 0)
        try:
            return subprocess.Popen(
                cmd, creationflags=flags | _CREATE_BREAKAWAY_FROM_JOB, **kwargs
            )
        except OSError:
            return subprocess.Popen(cmd, creationflags=flags, **kwargs)
    return subprocess.Popen(cmd, start_new_session=True, **kwargs)


def spawn_detached_gui(
    backend_port: int | None = None,
    *,
    gui_token: str = "",
    extra_args: list[str] | None = None,
) -> subprocess.Popen:
    """独立拉起桌面 GUI 窗口进程连接指定后端端口（会话凭据经子进程环境变量传递，不暴露命令行）。"""
    cmd = _base_launch_cmd() + ["--gui"]
    if backend_port and int(backend_port) > 0:
        cmd += ["--backend-port", str(int(backend_port))]
    if extra_args:
        cmd += list(extra_args)
    env = None
    if gui_token:
        env = dict(os.environ)
        env["WSMC_GUI_TOKEN"] = str(gui_token)
    return _spawn_detached(cmd, env=env, no_window=False)


def spawn_detached_backend(
    *,
    no_tray: bool = False,
    extra_args: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.Popen:
    """独立拉起纯后端常驻托盘进程。"""
    cmd = _base_launch_cmd() + ["--backend"]
    if no_tray:
        cmd.append("--no-tray")
    if extra_args:
        cmd += list(extra_args)
    return _spawn_detached(cmd, env=env, no_window=True)


def is_process_in_job() -> bool:
    """判断当前进程是否位于 Windows 作业对象（Job Object）中。"""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.IsProcessInJob.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.BOOL),
        ]
        k32.IsProcessInJob.restype = wintypes.BOOL
        in_job = wintypes.BOOL(0)
        ok = k32.IsProcessInJob(k32.GetCurrentProcess(), None, ctypes.byref(in_job))
        return bool(ok and in_job.value)
    except Exception:  # noqa: BLE001
        return False


def _backend_shell_parts(*, no_tray: bool = False) -> tuple[list[str], str, str, str]:
    cmd = _base_launch_cmd() + ["--backend"]
    if no_tray:
        cmd.append("--no-tray")
    exe = cmd[0]
    args_line = subprocess.list2cmdline(cmd[1:])
    cwd = os.path.dirname(os.path.abspath(exe))
    return cmd, exe, args_line, cwd


def try_explorer_relaunch(*, no_tray: bool = False) -> bool:
    """经桌面资源管理器 COM 接口代启动纯后端进程，彻底脱离终端作业对象。"""
    if os.name != "nt":
        return False
    from core.win_env import shell_execute_via_explorer

    _cmd, exe, args_line, cwd = _backend_shell_parts(no_tray=no_tray)
    return bool(shell_execute_via_explorer(exe, args_line, cwd, show=0))


def try_breakaway_relaunch(*, no_tray: bool = False) -> bool:
    """尝试以 BREAKAWAY 标志重新脱离宿主作业对象启动正式后台；失败时非管理员自动回退桌面代启。"""
    if os.name != "nt" or not is_process_in_job():
        return False
    cmd, _exe, _args_line, _cwd = _backend_shell_parts(no_tray=no_tray)
    flags = _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW | _CREATE_BREAKAWAY_FROM_JOB
    try:
        subprocess.Popen(
            cmd,
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=clean_pyinstaller_env(),
        )
        applog.debug("backend relaunched via job breakaway")
        return True
    except OSError:
        if not _is_current_admin() and try_explorer_relaunch(no_tray=no_tray):
            applog.debug("backend relaunched via explorer shell")
            return True
        return False


def elevate_backend_self(*, no_tray: bool = False) -> bool:
    """直接调用系统 ShellExecuteExW(runas) 弹 UAC 提权并启动独立后台，零 PowerShell。"""
    if os.name != "nt":
        return False
    from core.win_env import shell_execute_elevated

    if getattr(sys, "frozen", False):
        for key in list(os.environ.keys()):
            if _is_pyinstaller_env_key(key, is_frozen=True):
                os.environ.pop(key, None)
        os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    _cmd, exe, args_line, cwd = _backend_shell_parts(no_tray=no_tray)
    return bool(shell_execute_elevated(exe, args_line, cwd, show=0))


def _is_current_admin() -> bool:
    from core.win_env import is_admin

    return is_admin(default_non_win=False)


def ensure_backend_running(
    *,
    runtime_file: str | None = None,
    no_tray: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any] | None:
    """确保唯一纯后端进程正在运行并返回健康运行时信息；失败返回 None。"""
    existing = discover_running_backend(runtime_file, timeout=1.0)
    if existing:
        hand = request_handover_if_needed(
            existing,
            my_version=APP_VERSION,
            my_admin=_is_current_admin(),
            timeout=3.0,
        )
        if hand.get("status") != "handed_over":
            return existing

    try:
        spawn_detached_backend(no_tray=no_tray)
    except OSError as exc:
        applog.warn(f"spawn_detached_backend failed: {exc}")
        return None

    deadline = time.time() + max(1.0, float(timeout))
    while time.time() < deadline:
        found = discover_running_backend(runtime_file, timeout=0.4)
        if found:
            return found
        time.sleep(0.025)
    return None


def _activate_gui_window_only(backend_port: int = 0) -> bool:
    """仅激活已打开的桌面主窗口（零 pywebview 导入，委托 ``core.win_env``）。"""
    from core.win_env import activate_existing_app_window

    port_val = int(backend_port or 0)
    if port_val > 0:
        return activate_existing_app_window(topmost_nudge=True, backend_port=port_val)
    return activate_existing_app_window(topmost_nudge=True)


_TRAY_MEM_REFRESH_S = 3.0


def _format_tray_memory(mem_bytes: int) -> tuple[str, str]:
    """将软件全部进程当前专用工作集字节数格式化为 (右键菜单状态文本, 托盘悬停提示文本)。"""
    mb = max(0.0, float(mem_bytes or 0) / (1024.0 * 1024.0))
    size_str = f"{mb / 1024.0:.2f} GB" if mb >= 1024.0 else f"{mb:.1f} MB"
    menu_text = i18n.t(f"当前内存：{size_str}", f"Memory: {size_str}")
    tip_text = i18n.t(
        f"WhoShitsOnMyC v{APP_VERSION} · 内存 {size_str}",
        f"WhoShitsOnMyC v{APP_VERSION} · Mem {size_str}",
    )
    return menu_text, tip_text


def _format_tray_task_status(
    status_dict: dict[str, Any] | None,
    rules: list[dict[str, Any]] | None = None,
    *,
    now_dt: datetime.datetime | None = None,
) -> str:
    """格式化托盘右键菜单的任务状态行：优先显示正在执行的扫描任务，否则显示最近下次定时任务。"""
    active = (status_dict or {}).get("active_task")
    if isinstance(active, dict) and active.get("kind") == "scan":
        prog = active.get("progress") if isinstance(active.get("progress"), dict) else {}
        root = str(prog.get("root") or active.get("root") or "").strip()
        files = int(prog.get("files") or 0)
        cur = str(prog.get("current") or "")
        is_comp = ("压缩" in cur) or ("compress" in cur.lower())
        if is_comp:
            if root:
                return i18n.t(
                    f"正在扫描：{root}（正在压缩）",
                    f"Scanning: {root} (compressing)",
                )
            return i18n.t("正在扫描（正在压缩）", "Scanning (compressing)")
        if files > 0:
            if root:
                return i18n.t(
                    f"正在扫描：{root}（已扫 {files:,} 项）",
                    f"Scanning: {root} ({files:,} items)",
                )
            return i18n.t(
                f"正在扫描（已扫 {files:,} 项）",
                f"Scanning ({files:,} items)",
            )
        if root:
            return i18n.t(f"正在扫描：{root}", f"Scanning: {root}")
        return i18n.t("正在扫描…", "Scanning...")

    dt = now_dt or datetime.datetime.now()
    nxt = schedules.compute_next_trigger_info(rules, now_dt=dt)
    if nxt is None:
        return i18n.t("定时任务：未启用", "Scheduled scan: Off")
    if nxt.get("kind") == "time":
        nd: datetime.datetime = nxt["next_dt"]
        hm = nd.strftime("%H:%M")
        root = str(nxt.get("root") or "").strip()
        day_diff = (nd.date() - dt.date()).days
        if day_diff == 0:
            when = i18n.t(f"今天 {hm}", f"Today {hm}")
        elif day_diff == 1:
            when = i18n.t(f"明天 {hm}", f"Tomorrow {hm}")
        else:
            when = f"{nd.strftime('%m-%d')} {hm}"
        if root:
            return i18n.t(f"下次定时：{when} ({root})", f"Next scan: {when} ({root})")
        return i18n.t(f"下次定时：{when}", f"Next scan: {when}")

    root = str(nxt.get("root") or "").strip()
    gb = nxt.get("threshold_gb")
    return i18n.t(
        f"空间监测：{root} (< {gb} GB)",
        f"Space watch: {root} (< {gb} GB)",
    )


def _format_tray_watch_status(summary: dict[str, Any] | None) -> str:
    """格式化托盘右键菜单的目录监控状态行。"""
    if not isinstance(summary, dict):
        return i18n.t("目录监控：未启用", "Dir watch: Off")
    active = int(summary.get("active_count") or 0)
    if active <= 0:
        return i18n.t("目录监控：未启用", "Dir watch: Off")
    is_etw = str(summary.get("mode") or "") == "etw"
    mode_lbl = i18n.t("精准", "ETW") if is_etw else i18n.t("基础", "Basic")
    return i18n.t(
        f"目录监控：{active} 个目录（{mode_lbl}）",
        f"Dir watch: {active} folder(s) ({mode_lbl})",
    )


def _format_watch_balloon(event: dict[str, Any]) -> tuple[str, str]:
    """将一条目录暴涨事件格式化为 (通知标题, 通知正文)。"""
    watch_path = str(event.get("watch_path") or "")
    folder = os.path.basename(watch_path.rstrip("\\/")) or watch_path
    net_mb = max(0.0, float(event.get("net_bytes") or 0) / (1024.0 * 1024.0))
    size_str = f"{net_mb / 1024.0:.2f} GB" if net_mb >= 1024.0 else f"{net_mb:.1f} MB"
    procs = event.get("processes") if isinstance(event.get("processes"), list) else []
    if procs:
        first = procs[0]
        pname = str(first.get("name") or "").strip()
        conf = str(first.get("confidence") or "")
        if conf == "inferred":
            who = i18n.t(f"疑似写入：{pname}", f"Suspected: {pname}")
        else:
            who = i18n.t(f"写入进程：{pname}", f"Writer: {pname}")
    else:
        who = i18n.t("写入进程：未捕获", "Writer: Unknown")
    title = i18n.t(f"目录空间增长 +{size_str}", f"Folder grew +{size_str}")
    body = i18n.t(
        f"{folder}（{who}）\n点击查看详情与一键迁移",
        f"{folder} ({who})\nClick to inspect or migrate",
    )
    return title, body


def _refresh_tray_task_status(tray: TrayController | None, svc: Any) -> str:
    """从真实调度器与磁盘定时规则刷新托盘右键菜单的任务状态行。"""
    st_dict = svc.scheduler.get_status() if svc is not None else None
    task_txt = _format_tray_task_status(st_dict)
    if tray is not None:
        tray.update_task_text(task_txt)
        watch_sum = svc.dir_watch.get_summary() if (svc is not None and svc.dir_watch is not None) else None
        tray.update_watch_text(_format_tray_watch_status(watch_sum))
    return task_txt


def _warn_native_busy() -> None:
    if os.name != "nt":
        return
    from core.win_env import show_message_box

    msg = i18n.t(
        "后台仍有正在执行的任务，请等待完成或取消后再退出软件。",
        "A background task is still running. Wait for it to finish or cancel it before exiting.",
    )
    show_message_box(msg, "WhoShitsOnMyC", 0x30)


def run_backend_daemon(
    *,
    web_dir: str,
    icon_path: str = "",
    no_tray: bool = False,
    runtime_file: str | None = None,
    breakaway: bool = False,
) -> int:
    """运行唯一纯后端常驻进程（HTTP + SSE + 原生系统托盘），不加载 WebView2。"""
    if os.name == "nt":
        try:
            import ctypes

            _enable_tray_dpi_awareness(ctypes.WinDLL("user32", use_last_error=True))
        except Exception:  # noqa: BLE001
            pass
    if breakaway and try_breakaway_relaunch(no_tray=no_tray):
        return 0
    applog.note_startup(APP_VERSION)
    mutex_name = os.environ.get("WSMC_BACKEND_MUTEX", "").strip() or DEFAULT_BACKEND_MUTEX
    mutex = BackendMutex(mutex_name)

    reopen_gui = False
    if not mutex.acquire():
        existing = discover_running_backend(runtime_file, timeout=1.0)
        if existing:
            hand = request_handover_if_needed(
                existing,
                my_version=APP_VERSION,
                my_admin=_is_current_admin(),
                timeout=3.0,
            )
            if hand.get("status") == "handed_over":
                reopen_gui = bool(hand.get("had_gui"))
                # 覆盖旧进程托盘 stop(join=3s) + 服务收尾总耗时，防止交接期过早放弃接管
                for _ in range(120):
                    if mutex.acquire():
                        break
                    time.sleep(0.05)
                else:
                    applog.warn("backend handover mutex acquire timed out after 6.0s; exiting")
                    return 0
            else:
                return 0
        else:
            # 旧后端可能刚关闭 HTTP 端口正在停托盘/释锁，预留足够重试窗避免重启时误自杀
            for _ in range(90):
                time.sleep(0.06)
                if mutex.acquire():
                    break
            else:
                applog.warn("backend mutex acquire timed out after 5.4s without healthy peer; exiting")
                return 0

    stop_event = threading.Event()
    tray: TrayController | None = None
    svc = None

    try:
        store.initialize_storage()
        logsync.sync_log_sanitize_to_applog()
        logsync.sync_log_level_to_applog()
        # 首次冷启动或无 lang 配置时按系统语言初始化（复用 store.init_runtime_language）
        store.init_runtime_language()

        if store.get_temp_cleanup():
            def _sweep_stale_files() -> None:
                try:
                    removed = sweep_stale_temp_dbs()
                    if removed:
                        applog.info(f"daemon temp sweep removed {removed} stale db(s)")
                except Exception as exc:  # noqa: BLE001
                    applog.warn(f"daemon temp sweep failed: {exc}")
                try:
                    staged = sweep_stale_staging_files()
                    if staged:
                        applog.info(f"daemon staging sweep removed {staged} stale file(s)")
                except Exception as exc:  # noqa: BLE001
                    applog.warn(f"daemon staging sweep failed: {exc}")

            threading.Thread(
                target=_sweep_stale_files,
                daemon=True,
                name="wsmc-daemon-temp-sweep",
            ).start()

        gui_spawn_lock = threading.Lock()
        gui_spawn_state: dict[str, Any] = {"proc": None, "at": 0.0}

        def _open_gui() -> bool:
            port_val = int(svc.port) if (svc is not None and svc.port > 0) else 0
            if _activate_gui_window_only(port_val):
                return True
            with gui_spawn_lock:
                if _activate_gui_window_only(port_val):
                    return True
                prev_proc = gui_spawn_state.get("proc")
                prev_at = float(gui_spawn_state.get("at") or 0.0)
                if (
                    prev_proc is not None
                    and prev_proc.poll() is None
                    and (time.monotonic() - prev_at) < 8.0
                ):
                    return True
                if svc is not None and svc.port > 0:
                    gui_spawn_state["proc"] = spawn_detached_gui(
                        svc.port, gui_token=getattr(svc, "gui_token", "")
                    )
                    gui_spawn_state["at"] = time.monotonic()
                    return True
                return False

        def _request_exit() -> None:
            if svc is not None and not svc.scheduler.is_idle():
                _warn_native_busy()
                return
            stop_event.set()

        def _on_service_shutdown() -> None:
            stop_event.set()

        def _on_dir_watch_notify(event: dict[str, Any]) -> None:
            if tray is None or no_tray:
                return
            title, body = _format_watch_balloon(event)
            tray.show_balloon(title, body)

        def _on_balloon_click() -> None:
            if svc is not None:
                svc.request_open_dir_watch_ui("events")
            _open_gui()

        svc = create_backend_service(
            web_dir=web_dir,
            runtime_file=runtime_file,
            on_no_gui_ask=lambda _ask: _open_gui(),
            on_open_gui=_open_gui,
            on_shutdown=_on_service_shutdown,
            on_dir_watch_notify=_on_dir_watch_notify,
        )
        svc.start()
        if reopen_gui:
            t_reopen = threading.Timer(0.6, _open_gui)
            t_reopen.daemon = True
            t_reopen.start()

        def _refresh_tray_memory() -> None:
            if tray is None or no_tray:
                return
            try:
                mem_bytes = memprobe.app_private_working_set_bytes()
                menu_txt, tip_txt = _format_tray_memory(mem_bytes)
                tray.update_memory_text(menu_txt)
                tray.update_tooltip(tip_txt)
            except Exception as exc:  # noqa: BLE001
                applog.debug(f"tray memory refresh failed: {exc}")
            try:
                _refresh_tray_task_status(tray, svc)
            except Exception as exc:  # noqa: BLE001
                applog.debug(f"tray task status refresh failed: {exc}")

        tray = TrayController(
            on_open_gui=_open_gui,
            on_exit=_request_exit,
            on_refresh_memory=_refresh_tray_memory,
            on_balloon_click=_on_balloon_click,
            icon_path=icon_path,
            tooltip=f"WhoShitsOnMyC v{APP_VERSION}",
            headless=bool(no_tray),
        )
        tray.start()

        _refresh_tray_memory()
        last_mem_refresh = time.monotonic()

        while not stop_event.wait(0.25):
            now = time.monotonic()
            if now - last_mem_refresh >= _TRAY_MEM_REFRESH_S:
                last_mem_refresh = now
                _refresh_tray_memory()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if tray is not None:
            try:
                tray.stop()
            except Exception:  # noqa: BLE001
                pass
        if svc is not None:
            try:
                svc.stop()
            except Exception:  # noqa: BLE001
                pass
        mutex.release()
