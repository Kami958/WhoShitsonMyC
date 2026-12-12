"""pywebview 桥接层入口 —— 创建窗口并启动应用。

JS-API 实现在 ``app/`` 包（``from app import Api``）；引导/环境函数在
``app/bootstrap.py``。启动应用直接运行本文件::

    python app.py
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any

def _parse_backend_port_arg(argv: list[str]) -> int:
    for i, tok in enumerate(argv):
        if tok == "--backend-port" and i + 1 < len(argv):
            try:
                return int(argv[i + 1])
            except ValueError:
                return 0
    return 0


def _resolve_resource_paths() -> tuple[str, str]:
    """无需加载 pywebview 即可定位 web 静态目录与图标路径（供 --backend 纯后端模式使用）。"""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    web_dir = os.path.join(base, "web")
    icon_path = ""
    for candidate in (
        os.path.join(base, "logo.ico"),
        os.path.join(base, "assets", "logo.ico"),
        os.path.join(base, "assets", "icon.ico"),
        os.path.join(base, "icon.ico"),
    ):
        if os.path.isfile(candidate):
            icon_path = candidate
            break
    return web_dir, icon_path

_GUI_IMPORTS_LOADED = False
_GUI_EXPORT_NAMES = frozenset(
    {
        "webview",
        "applog",
        "i18n",
        "packenv",
        "store",
        "wingeom",
        "APP_VERSION",
        "bootstrap",
        "Api",
        "clear_webview_storage",
        "sweep_stale_webview_storage",
        "_ICON_PATH",
        "_WEB_DIR",
        "_acquire_single_instance",
        "_activate_existing_window",
        "_centered_xy",
        "_clamp_window_size",
        "_default_window_size",
        "_detect_lang",
        "_pick_ui_port",
        "_prepare_devtools_without_http_spam",
        "_start_temp_sweep",
        "_start_webview",
        "_sync_log_level_to_applog",
        "_sync_log_sanitize_to_applog",
        "_warn_already_running",
        "_warn_missing_webview2",
        "_watch_ui_server",
        "_webview2_installed",
        "_webview_storage_path",
        "_window_title",
        "_wire_bundled_webview2",
        "_wants_devtools",
    }
)


def _ensure_gui_imports() -> None:
    """延迟加载图形界面相关模块：后台守护模式（--backend-only）不调用此函数。"""
    global _GUI_IMPORTS_LOADED
    if _GUI_IMPORTS_LOADED:
        return
    from app import native_webview as webview
    from core import applog, i18n, packenv, store, wingeom
    from version import __version__ as APP_VERSION
    from app import bootstrap
    from app.api import Api
    from app.webview2 import clear_webview_storage, sweep_stale_webview_storage
    from app.bootstrap import (
        _ICON_PATH,
        _WEB_DIR,
        _acquire_single_instance,
        _activate_existing_window,
        _centered_xy,
        _clamp_window_size,
        _default_window_size,
        _detect_lang,
        _pick_ui_port,
        _prepare_devtools_without_http_spam,
        _start_temp_sweep,
        _start_webview,
        _sync_log_level_to_applog,
        _sync_log_sanitize_to_applog,
        _warn_already_running,
        _warn_missing_webview2,
        _watch_ui_server,
        _webview2_installed,
        _webview_storage_path,
        _window_title,
        _wire_bundled_webview2,
        _wants_devtools,
    )

    g = globals()
    for name, val in locals().items():
        if name in _GUI_EXPORT_NAMES:
            g.setdefault(name, val)
    _GUI_IMPORTS_LOADED = True


def __getattr__(name: str) -> Any:
    """按需暴露延迟导入的 GUI 符号（兼容入口冒烟测试的属性读取与 monkeypatch）。"""
    if name in _GUI_EXPORT_NAMES:
        _ensure_gui_imports()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _warn_webview_init_failed(exc: BaseException) -> None:
    """原生 WebView2 内核初始化失败时通过原生弹窗给出可读提示，避免无控制台打包态静默闪退。"""
    if os.name != "nt":
        return
    try:
        from core.win_env import show_message_box

        msg = i18n.t(
            f"程序界面内核初始化失败，无法打开主窗口。\n\n原因：{exc}\n\n请确认系统已安装 Microsoft Edge WebView2 运行时后重试。",
            f"Failed to initialize the application UI runtime.\n\nDetails: {exc}\n\nPlease make sure Microsoft Edge WebView2 Runtime is installed and try again.",
        )
        show_message_box(msg, "WhoShitsOnMyC", 0x10)
    except Exception:  # noqa: BLE001
        pass


def main(
    argv: list[str] | None = None,
    *,
    backend_port_override: int = 0,
    detach_backend: bool = False,
) -> int | None:
    """统一启动入口：--elevate-backend 原生提权，--backend 纯后端常驻，其余启动桌面窗口。"""
    if argv is not None and "--elevate-backend" in argv:
        from backend.daemon import elevate_backend_self

        return 0 if elevate_backend_self(no_tray="--no-tray" in argv) else 1
    if argv is not None and "--backend" in argv:
        from backend.daemon import run_backend_daemon

        web_dir, icon_path = _resolve_resource_paths()
        return run_backend_daemon(
            web_dir=web_dir,
            icon_path=icon_path,
            no_tray="--no-tray" in argv,
            breakaway="--breakaway" in argv,
        )
    if argv is not None and not backend_port_override:
        backend_port_override = _parse_backend_port_arg(argv)
    _ensure_gui_imports()
    wb = globals()["webview"]
    applog.note_startup(APP_VERSION)
    # 单实例检测须在临时文件清扫之前：第二个实例直接退出，
    # 不去碰第一个实例正在使用的解压临时文件。
    if not _acquire_single_instance():
        applog.warn("another instance is already running; exiting")
        i18n.set_lang(_detect_lang())
        # 托盘/后端内部拉起 --gui 若与在途启动撞锁，只静默唤回已有窗口，不弹阻塞告警框
        if not (argv and "--gui" in argv):
            _warn_already_running()
        _activate_existing_window()
        return

    # 优先用随包附带的固定版本运行时；没有再检测系统运行时，仍缺则尽早引导安装并退出，
    # 避免先拉起后台守护进程后 GUI 退出留下孤立后台。
    if not _wire_bundled_webview2() and not _webview2_installed():
        i18n.set_lang(_detect_lang())
        _warn_missing_webview2()
        return

    # 立即弹出父进程传入的桌面会话凭据，避免残留在子进程继承环境中
    _inherited_gui_token = os.environ.pop("WSMC_GUI_TOKEN", "").strip()
    # 双进程模式下尽早启动后台探测/拉起线程，与主线程的存储初始化、窗口创建及 WebView2 内核加载完全并行。
    backend_port = int(backend_port_override or 0)
    bootstrap._backend_is_admin = None  # noqa: SLF001
    _backend_boot_box: dict[str, Any] = {"rt": None, "done": threading.Event()}
    _backend_boot_started = False
    _no_tray_flag = bool(argv and "--no-tray" in argv)
    if backend_port <= 0 and detach_backend:
        _backend_boot_started = True

        def _boot_backend_bg() -> None:
            try:
                from backend.daemon import ensure_backend_running

                _backend_boot_box["rt"] = ensure_backend_running(no_tray=_no_tray_flag)
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"background ensure_backend_running failed: {exc}")
            finally:
                _backend_boot_box["done"].set()

        threading.Thread(
            target=_boot_backend_bg,
            daemon=True,
            name="wsmc-backend-boot",
        ).start()
    # 先确定当前运行账户的数据目录并验证可以访问，再读取设置。
    # 验证失败时不创建目录、不写设置，窗口照常建立，由启动恢复界面说明
    # 路径、原因和下一步；扫描与快照在存储恢复前保持停用。
    storage = store.initialize_storage()
    # 记下打包展开目录能否读取、所在磁盘还剩多少：日后出现「读不到运行
    # 环境」的反馈时，日志里直接能分清是目录被删还是磁盘紧张导致展开不全。
    applog.info(packenv.diagnostics_text())
    # 浏览器缓存放系统临时文件夹，先清掉上次异常退出留下的副本。
    try:
        sweep_stale_webview_storage()
    except Exception as exc:  # noqa: BLE001 - 清扫失败不影响启动
        applog.warn(f"startup webview sweep failed: {exc}")
    _sync_log_sanitize_to_applog()
    _sync_log_level_to_applog()
    if not storage.get("ok"):
        applog.warn(
            "app data folder unavailable at startup"
            f" | reason={storage.get('reason') or 'unknown'}"
        )
    # 统一复用 store.init_runtime_language 初始化运行时界面语言（不写盘）
    store.init_runtime_language()

    api = Api()
    # 开启「记住」且 YAML/内存里已有有效尺寸 → 用记住的；否则用屏幕推导默认。
    # 记住的值经 _clamp_window_size 压到工作区，防历史异常宽高把窗口撑出屏幕。
    # window_width 存的是「侧栏展开时」的宽度，收起态要减掉侧栏宽；
    # 老配置（YAML 没写过 ui_tool_panel_open）的 window_width 还是旧语义，
    # 首次启动不减，等前端 sync_tool_panel_state 迁移后再启用新语义。
    if store.get_remember_window_size() and store.has_saved_window_size():
        width, height = _clamp_window_size(*store.get_window_size())
        if store.has_explicit_tool_panel_open():
            width = _clamp_window_size(
                wingeom.to_launch_width(
                    width,
                    panel_open=store.get_tool_panel_open(),
                    panel_width=store.get_tool_panel_width(),
                ),
                height,
            )[0]
    else:
        width, height = _default_window_size()
    api._last_win_w, api._last_win_h = width, height  # noqa: SLF001
    # 启动宽度若已按展开态减过侧栏宽度，登记加宽量，运行期收起时才能收回
    api._panel_win_extra = (  # noqa: SLF001
        store.get_tool_panel_width()
        if (
            store.get_remember_window_size()
            and store.has_saved_window_size()
            and store.has_explicit_tool_panel_open()
            and store.get_tool_panel_open()
        )
        else 0
    )
    x, y = _centered_xy(width, height)
    # 窗口底色与页面主题都以 settings.yaml 为准，避免默认 light 先白后黑。
    # 主题经 URL 参数交给 index.html 首帧脚本，不写生成文件。
    # auto 在此解析一次系统深浅色（仅启动时判断，运行中不监听变化）。
    # v 参数用于破坏 WebView2 静态资源缓存：发版改版本号后强制重载 index.html。
    _boot_theme_pref = store.get_theme()
    _boot_theme = store.resolve_theme(_boot_theme_pref)
    if hasattr(api, "set_runtime_theme_pref"):
        api.set_runtime_theme_pref(_boot_theme_pref)
    _boot_ui_ver = store.get_ui_version()
    _web_v2_index = os.path.join(os.path.dirname(_WEB_DIR), "web_v2", "index.html")
    if _boot_ui_ver == "v2" and not os.path.isfile(_web_v2_index):
        applog.warning(
            f"web_v2 frontend missing ({_web_v2_index}); falling back to classic v1"
        )
        _boot_ui_ver = "v1"
        _boot_custom_tb = False
    else:
        _boot_custom_tb = store.get_ui_custom_titlebar() if _boot_ui_ver == "v2" else False
    if _boot_ui_ver == "v2":
        _boot_bg = "#eef2f6" if _boot_theme == "light" else "#0c0e12"
    else:
        _boot_bg = "#ffffff" if _boot_theme == "light" else "#14161a"
    # 优先连接外部常驻后端（--gui / --backend-port / 双进程模式）；
    # 单进程冒烟测试或拉起失败时平滑退回内嵌后端，确保窗口必能打开。
    backend_state: dict[str, Any] = {
        "service": None,
        "owns": False,
        "port": backend_port,
    }
    _watch_stop = threading.Event()
    _watch_started = {"done": False}

    def _start_backend_watchdog(port_val: int) -> None:
        if port_val <= 0 or backend_state["owns"] or _watch_started["done"]:
            return
        _watch_started["done"] = True

        def _watch_backend_alive() -> None:
            import urllib.error
            import urllib.request

            url = f"http://127.0.0.1:{port_val}/api/health"
            misses = 0
            while not _watch_stop.wait(1.5):
                if getattr(api, "_allow_close", False) or getattr(api, "_restarting", False):
                    return
                conn_refused = False
                try:
                    with urllib.request.urlopen(url, timeout=2.0) as resp:
                        if resp.status == 200:
                            misses = 0
                            continue
                except urllib.error.URLError as exc:
                    if isinstance(getattr(exc, "reason", None), ConnectionRefusedError):
                        conn_refused = True
                except ConnectionRefusedError:
                    conn_refused = True
                except Exception:  # noqa: BLE001
                    pass
                if conn_refused:
                    # 本地监听端口已拒绝连接，快速二次复核确认后立即收尾，避免休眠态长久占锁
                    if _watch_stop.wait(0.4):
                        return
                    try:
                        with urllib.request.urlopen(url, timeout=1.0) as resp:
                            if resp.status == 200:
                                misses = 0
                                continue
                    except Exception:  # noqa: BLE001
                        misses = 4
                else:
                    misses += 1
                if misses >= 4 and not getattr(api, "_allow_close", False):
                    api._allow_close = True  # noqa: SLF001
                    try:
                        window.destroy()
                    except Exception:  # noqa: BLE001
                        pass
                    return

        threading.Thread(
            target=_watch_backend_alive,
            daemon=True,
            name="wsmc-backend-watch",
        ).start()

    def _finalize_backend_binding() -> int:
        rt_iid = ""
        if backend_state["port"] <= 0 and _backend_boot_started:
            # 覆盖 ensure_backend_running 最坏路径（1s 探测 + 3s 交接 + 10s 拉起）
            _backend_boot_box["done"].wait(timeout=16.0)
            rt = _backend_boot_box.get("rt")
            if rt and int(rt.get("port") or 0) > 0:
                backend_state["port"] = int(rt["port"])
                rt_iid = str(rt.get("instance_id") or "")
                if "admin" in rt:
                    bootstrap._backend_is_admin = bool(rt["admin"])  # noqa: SLF001
        if backend_state["port"] <= 0:
            from backend.service import create_backend_service

            svc = create_backend_service(web_dir=_WEB_DIR)
            backend_state["service"] = svc
            backend_state["port"] = svc.start()
            backend_state["owns"] = True
        if backend_state["owns"] and store.get_temp_cleanup():
            _start_temp_sweep()
        gui_tok = ""
        if backend_state["service"] is not None:
            gui_tok = str(getattr(backend_state["service"], "gui_token", "") or "")
        if not gui_tok:
            gui_tok = _inherited_gui_token
        if not gui_tok and backend_state["port"] > 0:
            try:
                from backend.runtime_state import read_gui_token

                gui_tok = read_gui_token(
                    expected_port=int(backend_state["port"]),
                    expected_instance_id=rt_iid,
                )
            except Exception:  # noqa: BLE001
                gui_tok = ""
        if hasattr(api, "bind_backend"):
            api.bind_backend(
                backend_state["service"],
                port=backend_state["port"],
                owns_backend=backend_state["owns"],
                gui_token=gui_tok,
            )
        return int(backend_state["port"])

    def _make_boot_url(port_val: int) -> str:
        entry = "/v2/index.html" if _boot_ui_ver == "v2" else "/"
        ctb_flag = 1 if (_boot_ui_ver == "v2" and _boot_custom_tb) else 0
        return (
            f"http://127.0.0.1:{port_val}{entry}"
            f"?theme={_boot_theme}&ui={_boot_ui_ver}&ctb={ctb_flag}&v={APP_VERSION}&t={int(time.time())}"
        )

    # 原生外壳支持延迟加载 URL：双进程冷启动时不阻塞建窗，WebView2 初始化与后台自解压同时推进
    _can_defer_url = bool(
        _backend_boot_started
        and backend_state["port"] <= 0
        and hasattr(wb, "NativeWindow")
    )
    if _can_defer_url:
        _initial_url = None
    else:
        _p = _finalize_backend_binding()
        _initial_url = _make_boot_url(_p)

    window = wb.create_window(
        title=_window_title(),
        url=_initial_url,
        js_api=api,
        width=width,
        height=height,
        x=x,
        y=y,
        min_size=(820, 560),
        background_color=_boot_bg,
        # loaded 后再 show，导航过程不可见
        hidden=True,
        # 关掉 ExtendFrameIntoClientArea，避免 DWM 客户区首帧发白
        shadow=False,
        custom_titlebar=_boot_custom_tb,
    )
    api.set_window(window)
    if hasattr(window.events, "maximized_changed"):
        window.events.maximized_changed += lambda is_max: api._emit(
            "window-state", {"maximized": bool(is_max)}
        )

    if _can_defer_url:
        def _attach_and_navigate() -> None:
            try:
                if _watch_stop.is_set():
                    return
                port_val = _finalize_backend_binding()
                if _watch_stop.is_set():
                    if backend_state["owns"] and backend_state["service"] is not None:
                        try:
                            backend_state["service"].stop()
                        except Exception:  # noqa: BLE001
                            pass
                        backend_state["service"] = None
                    return
                try:
                    set_port_fn = getattr(window, "set_backend_port", None)
                    if callable(set_port_fn):
                        set_port_fn(port_val)
                    api._refresh_window_title()
                except Exception:  # noqa: BLE001
                    pass
                _start_backend_watchdog(port_val)
                load_fn = getattr(window, "load_url", None)
                if callable(load_fn):
                    load_fn(_make_boot_url(port_val))
            except Exception as exc:  # noqa: BLE001
                applog.exception("deferred backend bind failed", exc)

        threading.Thread(
            target=_attach_and_navigate,
            daemon=True,
            name="wsmc-backend-attach",
        ).start()
    else:
        _sync_port = int(backend_state["port"])
        set_port_fn = getattr(window, "set_backend_port", None)
        if callable(set_port_fn):
            set_port_fn(_sync_port)
        _start_backend_watchdog(_sync_port)

    _ui_shown = {"done": False}
    _fallback: list[threading.Timer] = []

    def _on_resized(w, h) -> None:
        try:
            iw, ih = int(w), int(h)
        except (TypeError, ValueError):
            iw, ih = 0, 0
        if iw and ih:
            api._last_win_w, api._last_win_h = iw, ih  # noqa: SLF001
        try:
            api._schedule_window_size_save(w, h)
        except Exception:  # noqa: BLE001
            pass

    try:
        window.events.resized += _on_resized
    except Exception:  # noqa: BLE001
        pass

    _close_lock = threading.Lock()
    _close_in_flight = {"active": False}

    def _handle_close_async() -> None:
        """在后台线程处理关闭逻辑，避免在 WinForms UI 线程同步 evaluate_js 死锁。"""
        try:
            if getattr(api, "_uninstalled", False) or not api.is_backend_safety_risk_accepted():
                api.request_backend_shutdown(force=True)
                api._allow_close = True
                window.destroy()
                return
            action = api.get_backend_close_action()
            if action == "tray":
                if (
                    hasattr(window, "suspend_to_tray")
                    and callable(getattr(api, "get_backend_tray_keep_alive", None))
                    and api.get_backend_tray_keep_alive()
                ):
                    window.suspend_to_tray()
                    return
                api._allow_close = True
                window.destroy()
                return
            if action == "exit":
                res = api.request_backend_shutdown()
                if res.get("code") == "BUSY":
                    api._emit("close-exit-busy", {})
                    return
                api._allow_close = True
                window.destroy()
                return
            api._emit("confirm-close-window", {})
        except Exception as exc:  # noqa: BLE001
            applog.exception("async close handling failed", exc)
            try:
                api._emit("confirm-close-window", {})
            except Exception:  # noqa: BLE001
                pass
        finally:
            with _close_lock:
                _close_in_flight["active"] = False

    def _on_closing():
        # 已显式确认退出/重启/卸载，或单进程内嵌模式直接放行关闭
        if getattr(api, "_allow_close", False) or backend_state["owns"]:
            return True
        # 立即放回 WinForms UI 线程，避免同步请求后端或 evaluate_js 导致主界面卡死无响应
        with _close_lock:
            if not _close_in_flight["active"]:
                _close_in_flight["active"] = True
                threading.Thread(
                    target=_handle_close_async,
                    daemon=True,
                    name="wsmc-close-dispatch",
                ).start()
        return False

    try:
        window.events.closing += _on_closing
    except Exception:  # noqa: BLE001
        pass

    # 标题栏主题先跟 store，避免窗口显示后先浅色标题栏再跳暗色
    try:
        api._titlebar.dark = _boot_theme != "light"
    except Exception:  # noqa: BLE001
        pass

    def _prepare_chrome() -> None:
        api._refresh_window_title()
        api._titlebar.hook()
        api._apply_icon(_ICON_PATH)
        # 首屏不要 force_nudge：尺寸 +1 微扰本身会造成可见闪动
        api._titlebar.apply(api._titlebar.dark, force_nudge=False)

    def _on_shown() -> None:
        # hidden 窗口内部也会走过 show/hide；这里只做壳准备，不主动显示
        _prepare_chrome()

    try:
        window.events.shown += _on_shown
    except Exception:  # noqa: BLE001
        pass
    try:
        window.events.restored += lambda: api._titlebar.apply(
            api._titlebar.dark, force_nudge=False
        )
    except Exception:  # noqa: BLE001
        pass
    try:
        def _on_resumed() -> None:
            try:
                api._titlebar.apply(api._titlebar.dark, force_nudge=False)
                api._refresh_window_title()
                api._emit("window-resumed", {})
            except Exception:  # noqa: BLE001
                pass

        if hasattr(window.events, "resumed"):
            window.events.resumed += _on_resumed
    except Exception:  # noqa: BLE001
        pass
    try:
        if hasattr(window.events, "force_close"):
            def _on_force_close():
                # 正在执行 restart_app 期间拒绝后端发来的强制关窗，保证新进程拉起与失败兜底完整完成
                if getattr(api, "_restarting", False):
                    return False
                api._allow_close = True  # noqa: SLF001
                return True

            window.events.force_close += _on_force_close
    except Exception:  # noqa: BLE001
        pass
    try:
        if hasattr(window.events, "setting_changed"):
            def _on_setting_changed() -> None:
                try:
                    pref = (
                        api.get_runtime_theme_pref()
                        if hasattr(api, "get_runtime_theme_pref")
                        else store.get_theme()
                    )
                    if pref != "auto":
                        return
                    resolved = store.resolve_theme("auto")
                    dark = resolved != "light"
                    if dark != api._titlebar.dark:
                        api._titlebar.set_theme(resolved)
                        api._emit("system-theme-changed", {"theme": resolved})
                except Exception:  # noqa: BLE001
                    pass

            window.events.setting_changed += _on_setting_changed
    except Exception:  # noqa: BLE001
        pass
    try:
        def _on_loaded() -> None:
            if _ui_shown["done"]:
                return
            _ui_shown["done"] = True
            for timer in _fallback:
                try:
                    timer.cancel()
                except Exception:  # noqa: BLE001
                    pass
            _prepare_chrome()
            try:
                window.show()
            except Exception as exc:  # noqa: BLE001
                applog.exception("window.show after loaded failed", exc)
            # 显示后再轻量补一次标题栏，仍不做首帧尺寸微扰
            api._titlebar.schedule_refresh(delays_ms=(200,), force_nudge=False)
            # 启动后台检查更新（设置开启时），有新版标题栏提示
            api.start_auto_update_check()

        window.events.loaded += _on_loaded
    except Exception as exc:  # noqa: BLE001
        applog.warn(
            f"window loaded event subscribe failed | reason={type(exc).__name__}"
        )

    def _fallback_show() -> None:
        """加载事件没送达时只负责把窗口显示出来，不重复做外壳准备。"""
        if _ui_shown["done"]:
            return
        applog.warn("window loaded event missing; showing window as fallback")
        _ui_shown["done"] = True
        for timer in _fallback:
            try:
                timer.cancel()
            except Exception:  # noqa: BLE001
                pass
        try:
            _prepare_chrome()
        except Exception as exc:  # noqa: BLE001
            applog.warn(
                f"window fallback chrome failed | reason={type(exc).__name__}"
            )
        try:
            window.show()
        except Exception as exc:  # noqa: BLE001
            applog.exception("window fallback show failed", exc)
        try:
            api.start_auto_update_check()
        except Exception:  # noqa: BLE001
            pass

    # 加载事件没送达时兜底显示，否则进程会一直藏着窗口并占着单实例锁
    try:
        fallback = threading.Timer(8.0, _fallback_show)
        fallback.daemon = True
        _fallback.append(fallback)
        fallback.start()
    except Exception as exc:  # noqa: BLE001
        applog.warn(
            f"window fallback show schedule failed | reason={type(exc).__name__}"
        )
    start_kwargs: dict = {
        # 隐私模式 + 固定数据目录：浏览器数据照样写进指定目录，退出时由 pywebview
        # 自己清除；数据文件夹只放设置、快照、链接登记与迁移历史。
        "private_mode": True,
    }
    storage_path = _webview_storage_path()
    if storage_path:
        start_kwargs["storage_path"] = storage_path
    else:
        applog.warn("webview storage path unavailable; using pywebview default")
    if os.path.exists(_ICON_PATH):
        start_kwargs["icon"] = _ICON_PATH  # 任务栏/GUI 图标
    # debug=True：WebView2 可 F12 / 右键检查；命令行与设置页任一开启即生效
    want_devtools = _wants_devtools()
    if not want_devtools:
        try:
            want_devtools = store.get_dev_tools()
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"read dev_tools setting failed: {exc}")
    if want_devtools:
        _prepare_devtools_without_http_spam()
        start_kwargs["debug"] = True
        applog.info("DevTools enabled")
    try:
        try:
            _start_webview(wb, start_kwargs)
        except (RuntimeError, OSError) as exc:
            applog.exception("native webview initialization failed", exc)
            _warn_webview_init_failed(exc)
    finally:
        _watch_stop.set()
        bootstrap._backend_is_admin = None  # noqa: SLF001
        # 仅内嵌模式由本进程停止后端；双进程常驻模式下关闭窗口只释放 GUI 进程内存
        if backend_state["owns"] and backend_state["service"] is not None:
            try:
                backend_state["service"].stop()
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"backend stop failed: {exc}")
        api._shutdown()
        # 浏览器缓存放在系统临时文件夹，退出时删掉；删不掉留给下次启动清扫。
        # 重启时跳过：新进程可能已经建好并用着同一个目录，删除会把它踹掉，
        # 残留交给新进程启动时的清扫处理。
        if not getattr(api, "_restarting", False):
            clear_webview_storage()


if __name__ == "__main__":
    raw_argv = list(sys.argv[1:])
    if len(raw_argv) >= 1 and raw_argv[0] == "--scan-worker":
        from backend.scan_worker import worker_main

        sys.exit(worker_main())
    if "--elevate-backend" in raw_argv:
        sys.exit(main(raw_argv) or 0)
    if "--backend" in raw_argv:
        sys.exit(main(raw_argv) or 0)
    # 桌面正常启动默认启用 A3 双进程拆分（纯后端常驻托盘 + 独立 GUI 窗口进程），
    # 设 WSMC_SINGLE_PROCESS=1 可切回单进程便于本地调试。
    _use_dual = os.environ.get("WSMC_SINGLE_PROCESS", "").strip() != "1"
    main(raw_argv, detach_backend=_use_dual)
