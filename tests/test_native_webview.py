"""原生轻量 Win32 + WebView2 外壳、并行启动与托盘窗口休眠保活回归测试。"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time


def test_native_gui_modules_do_not_import_pywebview_or_clr():
    """原生窗口外壳与相关模块导入后，不应拉入 pywebview / pythonnet / clr。"""
    code = (
        "import sys; "
        "import app.native_webview, app.dialogs, app.wingeometry, titlebar, app.api.base; "
        "bad = [m for m in ('webview', 'clr', 'pythonnet', 'clr_loader', 'bottle') if m in sys.modules]; "
        "assert not bad, f'unexpected legacy modules loaded: {bad}'"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr


def test_native_webview_helpers_and_file_type_parsing():
    """颜色编码、文件类型过滤器解析与 JS 桥接脚本生成行为准确。"""
    from app import native_webview as nwv

    assert nwv._parse_hex_rgb("#14161a") == (0x14, 0x16, 0x1A)
    assert nwv._parse_hex_rgb("#fff") == (255, 255, 255)
    assert nwv._rgb_to_colorref("#14161a") == ((0x1A << 16) | (0x16 << 8) | 0x14)
    assert nwv._rgb_to_wv2_color("#14161a", 255) == (
        255 | (0x14 << 8) | (0x16 << 16) | (0x1A << 24)
    )

    specs = nwv._parse_file_type_specs(
        ("快照文件 (*.db;*.dbz)", "所有文件 (*.*)", "纯文本")
    )
    assert specs == [
        ("快照文件", "*.db;*.dbz"),
        ("所有文件", "*.*"),
        ("纯文本", "*.*"),
    ]

    js = nwv._build_bridge_script(["get_settings", "quit_app"])
    assert "window.pywebview" in js
    assert "pywebviewready" in js
    assert '"get_settings"' in js and '"quit_app"' in js


def test_tray_keep_alive_setting_roundtrip_and_reset(tmp_path, monkeypatch):
    """tray_keep_alive 设置项支持读写、YAML 持久化与恢复默认。"""
    from core import settings_schema, store

    schema_keys = {it["key"]: it for it in settings_schema.get_settings_schema()["items"]}
    assert "tray_keep_alive" in schema_keys
    assert schema_keys["tray_keep_alive"]["type"] == "bool"
    assert schema_keys["tray_keep_alive"]["default"] is False

    monkeypatch.setenv("WSMC_DATA_DIR", str(tmp_path / "data"))
    store.initialize_storage()
    assert store.get_tray_keep_alive() is False

    store.apply_settings({"tray_keep_alive": True})
    assert store.get_tray_keep_alive() is True
    assert store.settings_dict()["tray_keep_alive"] is True

    # 重新从磁盘 YAML 载入仍为 True
    store._reset_settings_in_memory()
    assert store.get_tray_keep_alive() is False
    store._apply_loaded(store._load_settings_yaml(store.settings_path()))
    assert store.get_tray_keep_alive() is True

    store.reset_settings_to_defaults()
    assert store.get_tray_keep_alive() is False


def test_confirm_close_action_suspends_when_tray_keep_alive_enabled():
    """开启 tray_keep_alive 时点击最小化到托盘调用 suspend_to_tray，关闭时调用 destroy。"""
    from app.api.misc import MiscMixin

    class _StubWin:
        def __init__(self) -> None:
            self.suspended = 0
            self.destroyed = 0

        def suspend_to_tray(self) -> None:
            self.suspended += 1

        def destroy(self) -> None:
            self.destroyed += 1

    class _StubApi(MiscMixin):
        def __init__(self, keep_alive: bool) -> None:
            self._window = _StubWin()
            self._keep_alive = keep_alive
            self._allow_close = False

        def get_backend_tray_keep_alive(self) -> bool:
            return self._keep_alive

        def request_backend_shutdown(self, **kwargs) -> dict:
            return {"ok": True}

    api_keep = _StubApi(True)
    res1 = api_keep.confirm_close_action("tray", True)
    assert res1["ok"] is True and res1.get("suspended") is True
    assert api_keep._window.suspended == 1
    assert api_keep._window.destroyed == 0
    assert api_keep._allow_close is False

    api_drop = _StubApi(False)
    res2 = api_drop.confirm_close_action("tray", False)
    assert res2["ok"] is True and not res2.get("suspended")
    assert api_drop._window.suspended == 0
    assert api_drop._window.destroyed == 1
    assert api_drop._allow_close is True


def test_dual_process_startup_defers_url_for_native_window(monkeypatch, tmp_path):
    """原生窗口双进程冷启动应立即建窗与进入消息循环，不串行干等后端拉起。"""
    import importlib.util
    import pathlib
    import types
    from core import store

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("wsmc_parallel_entry_test", repo_root / "app.py")
    assert spec is not None and spec.loader is not None
    entry = types.ModuleType(spec.name)
    entry.__file__ = str(repo_root / "app.py")
    sys.modules[spec.name] = entry
    spec.loader.exec_module(entry)

    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("WSMC_RUNTIME_FILE", str(tmp_path / "rt.json"))
    monkeypatch.setattr(entry, "sweep_stale_webview_storage", lambda: 0)
    monkeypatch.setattr(entry, "_wire_bundled_webview2", lambda: True)
    monkeypatch.setattr(entry, "_acquire_single_instance", lambda: True)
    monkeypatch.setattr(store, "get_temp_cleanup", lambda: False)

    backend_release = threading.Event()
    nav_urls: list[str] = []
    nav_done = threading.Event()

    from backend import daemon as daemon_mod

    def _slow_backend(**kwargs):
        backend_release.wait(timeout=3.0)
        return {"port": 45678, "admin": True}

    monkeypatch.setattr(daemon_mod, "ensure_backend_running", _slow_backend)

    class _MockNativeWindow:
        def __init__(self, kwargs: dict) -> None:
            self.kwargs = kwargs
            self.backend_ports: list[int] = []
            self.events = types.SimpleNamespace(
                resized=types.SimpleNamespace(__iadd__=lambda s, f: s),
                closing=types.SimpleNamespace(__iadd__=lambda s, f: s),
                shown=types.SimpleNamespace(__iadd__=lambda s, f: s),
                restored=types.SimpleNamespace(__iadd__=lambda s, f: s),
                resumed=types.SimpleNamespace(__iadd__=lambda s, f: s),
                force_close=types.SimpleNamespace(__iadd__=lambda s, f: s),
                setting_changed=types.SimpleNamespace(__iadd__=lambda s, f: s),
                loaded=types.SimpleNamespace(__iadd__=lambda s, f: s),
            )
            self.native = None
            self.hwnd = 0

        def set_backend_port(self, port: int) -> None:
            self.backend_ports.append(int(port))

        def load_url(self, url: str) -> None:
            nav_urls.append(url)
            nav_done.set()

        def show(self) -> None:
            pass

        def destroy(self) -> None:
            pass

    class _MockNativeModule:
        NativeWindow = _MockNativeWindow

        def __init__(self) -> None:
            self.created: list[_MockNativeWindow] = []

        def create_window(self, **kwargs):
            w = _MockNativeWindow(kwargs)
            self.created.append(w)
            return w

        def start(self, **kwargs):
            # 进入 start 时后台故意尚未返回，验证主线程没有被串行阻塞
            assert not backend_release.is_set()
            backend_release.set()
            assert nav_done.wait(timeout=3.0), "后台就绪后未触发延迟 load_url"

    mock_wb = _MockNativeModule()
    monkeypatch.setattr(entry, "webview", mock_wb)

    entry.main([], detach_backend=True)

    assert len(mock_wb.created) == 1
    assert mock_wb.created[0].kwargs["url"] is None
    assert mock_wb.created[0].backend_ports == [45678]
    assert nav_urls and "http://127.0.0.1:45678/" in nav_urls[0]


def test_missing_webview2_exits_before_spawning_backend(monkeypatch, tmp_path):
    """[M2] 缺少 WebView2 时必须在启动后台探测/拉起线程之前退出，避免遗留孤立后台进程。"""
    import importlib.util
    import pathlib
    import types

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("wsmc_missing_wv2_entry_test", repo_root / "app.py")
    assert spec is not None and spec.loader is not None
    entry = types.ModuleType(spec.name)
    entry.__file__ = str(repo_root / "app.py")
    sys.modules[spec.name] = entry
    spec.loader.exec_module(entry)

    monkeypatch.setenv("WSMC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(entry, "_acquire_single_instance", lambda: True)
    monkeypatch.setattr(entry, "_wire_bundled_webview2", lambda: False)
    monkeypatch.setattr(entry, "_webview2_installed", lambda: False)
    warned: list[bool] = []
    monkeypatch.setattr(entry, "_warn_missing_webview2", lambda: warned.append(True))

    backend_called: list[bool] = []
    from backend import daemon as daemon_mod

    monkeypatch.setattr(
        daemon_mod,
        "ensure_backend_running",
        lambda **kwargs: backend_called.append(True),
    )

    entry.main([], detach_backend=True)
    time.sleep(0.05)

    assert warned == [True]
    assert backend_called == [], "缺 WebView2 时不应触发 ensure_backend_running"


def test_create_file_dialog_dispatches_to_ui_thread_and_blocks_reentry(monkeypatch):
    """[H1] create_file_dialog 必须派发到主 UI 线程执行并阻止并发重入死锁。"""
    from app import native_webview as nwv

    win = nwv.NativeWindow(title="DialogTest", url=None)
    win.hwnd = 12345
    ui_thread_ident = threading.get_ident()
    win._ui_thread_id = ui_thread_ident

    dispatched_on_ui: list[int] = []
    entered = threading.Event()
    release = threading.Event()

    def _fake_run_on_ui(fn):
        # 模拟主 UI 线程执行回调
        dispatched_on_ui.append(threading.get_ident())
        t = threading.Thread(target=fn, daemon=True)
        t.start()

    def _fake_show(hwnd, dialog_type, **kwargs):
        entered.set()
        release.wait(timeout=3.0)
        return ("C:\\picked.txt",)

    monkeypatch.setattr(win, "run_on_ui", _fake_run_on_ui)
    monkeypatch.setattr(nwv, "_show_native_file_dialog", _fake_show)

    result_box: list[object] = []

    def _worker_call():
        result_box.append(win.create_file_dialog(nwv.OPEN_DIALOG))

    t1 = threading.Thread(target=_worker_call, daemon=True)
    t1.start()
    assert entered.wait(timeout=2.0), "首次弹窗未派发进入"

    # 重入调用应立即返回 None 而非阻塞或死锁
    reentry_res = win.create_file_dialog(nwv.OPEN_DIALOG)
    assert reentry_res is None

    release.set()
    t1.join(timeout=2.0)
    assert result_box == [("C:\\picked.txt",)]
    assert len(dispatched_on_ui) == 1


def test_com_callback_refcount_keeps_alive_until_released():
    """[M1] COM 回调对象在引用计数归零前应常驻全局存活集合，防止 GC 回收悬空指针。"""
    import ctypes
    from ctypes import wintypes
    from app import native_webview as nwv

    proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_long)
    cb = nwv._ComCallback(proto, lambda hr: 0)
    assert cb in nwv._LIVE_COM_CALLBACKS

    # 通过真实 COM vtable 模拟 AddRef，之后释放 Python 初始引用仍应存活
    assert nwv._vcall(cb.ptr, 1, wintypes.ULONG)(cb.ptr) == 2
    cb.release_py_ref()
    assert cb in nwv._LIVE_COM_CALLBACKS

    # COM 侧 Release 归零后从存活集合移除
    assert nwv._vcall(cb.ptr, 2, wintypes.ULONG)(cb.ptr) == 0
    assert cb not in nwv._LIVE_COM_CALLBACKS


def test_real_native_webview2_lifecycle_bridge_suspend_wake_and_close(tmp_path):
    """[H3/H2/L1] 真机加载仓库 WebView2Loader.dll，跑通建窗/隐私模式/JS桥接/休眠/端口配对唤醒与关闭。"""
    import pytest

    if os.name != "nt":
        pytest.skip("Windows only")

    from app import native_webview as nwv
    from app.webview2 import _webview2_installed
    from core import win_env
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    if not _webview2_installed():
        pytest.skip("WebView2 runtime not installed")

    # 确认使用的是仓库随附的 WebView2Loader.dll
    loader_path = nwv._find_webview2_loader_dll()
    assert os.path.isfile(loader_path)
    assert loader_path.lower().endswith("webview2loader.dll")

    bridge_result: list[str] = []
    bridge_done = threading.Event()
    loaded_evt = threading.Event()
    resumed_events: list[float] = []
    force_closed: list[bool] = []
    run_errors: list[BaseException] = []

    html_page = (
        "<!doctype html><html><head><meta charset='utf-8'></head><body>"
        "<script>"
        "async function runTest(){"
        "  const r = await window.pywebview.api.echo('hello-wv2');"
        "  await window.pywebview.api.report_result(r);"
        "}"
        "if (window.pywebview && window.pywebview.api) { runTest(); }"
        "else { window.addEventListener('pywebviewready', runTest); }"
        "</script></body></html>"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_page)))
            self.end_headers()
            self.wfile.write(html_page)

        def log_message(self, format, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    test_port = int(httpd.server_address[1])
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    class _TestApi:
        def echo(self, text: str) -> str:
            return f"echo:{text}"

        def report_result(self, value: str) -> dict:
            bridge_result.append(str(value))
            bridge_done.set()
            return {"ok": True}

    storage_dir = str(tmp_path / "wv2_real_profile")
    win = nwv.NativeWindow(
        title="WhoShitsOnMyC - NativeTest",
        url=f"http://127.0.0.1:{test_port}/",
        js_api=_TestApi(),
        width=640,
        height=420,
        x=-32000,
        y=-32000,
        min_size=(320, 240),
        hidden=True,
    )
    win.set_backend_port(test_port)
    win.events.loaded += lambda: loaded_evt.set()
    win.events.resumed += lambda: resumed_events.append(time.monotonic())
    block_force_close = {"block": True}

    def _on_force_close():
        if block_force_close["block"]:
            return False
        force_closed.append(True)
        return True

    win.events.force_close += _on_force_close

    def _run_ui():
        try:
            win.run(debug=False, private_mode=True, storage_path=storage_dir)
        except BaseException as exc:  # noqa: BLE001
            run_errors.append(exc)

    ui_thread = threading.Thread(target=_run_ui, daemon=True, name="test-native-wv2-ui")
    ui_thread.start()

    try:
        assert loaded_evt.wait(timeout=15.0), f"WebView2 未触发 loaded | err={run_errors}"
        assert bridge_done.wait(timeout=10.0), "JS -> Python -> JS 桥接往返超时"
        assert bridge_result == ["echo:hello-wv2"]
        assert win.hwnd > 0

        # 休眠到托盘
        win.suspend_to_tray()
        deadline = time.monotonic() + 3.0
        while not win.is_suspended_in_tray and time.monotonic() < deadline:
            time.sleep(0.02)
        assert win.is_suspended_in_tray is True

        # 错误端口不能误唤醒
        assert win_env.activate_existing_app_window(
            topmost_nudge=False, backend_port=test_port + 1
        ) is False
        assert len(resumed_events) == 0

        # 正确端口唤醒并触发一次 resumed
        assert win_env.activate_existing_app_window(
            topmost_nudge=False, backend_port=test_port
        ) is True
        deadline = time.monotonic() + 2.0
        while len(resumed_events) < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(resumed_events) == 1
        assert win.is_suspended_in_tray is False

        # 未休眠态再次激活不应重复触发 resumed
        assert win_env.activate_existing_app_window(
            topmost_nudge=False, backend_port=test_port
        ) is True
        time.sleep(0.1)
        assert len(resumed_events) == 1

        # 错误端口不能误关闭
        assert win_env.close_existing_app_window(backend_port=test_port + 1) is False
        assert ui_thread.is_alive()

        # 处于重启保护态（force_close 返回 False）时拒绝外部强制关窗
        assert win_env.close_existing_app_window(backend_port=test_port) is False
        assert ui_thread.is_alive()
        assert force_closed == []

        # 解除保护后正确端口同步关闭，立即触发 force_close 并退出消息循环
        block_force_close["block"] = False
        assert win_env.close_existing_app_window(backend_port=test_port) is True
        ui_thread.join(timeout=8.0)
        assert not ui_thread.is_alive(), "窗口未在关闭消息后退出消息循环"
        assert force_closed == [True]
        assert run_errors == []
    finally:
        if ui_thread.is_alive():
            win.destroy()
            ui_thread.join(timeout=5.0)
        httpd.shutdown()
        httpd.server_close()


def test_restart_shutdown_skips_close_gui_and_preserves_fallback(monkeypatch, tmp_path):
    """[高危回归] restart_app 关后端必须带 close_gui=False/reason=restart，后端 stop 不得误关当前窗口。"""
    from app.api.misc import MiscMixin
    from backend.events import EventHub
    from backend.scheduler import BackendScheduler
    from backend.server import BackendHttpServer
    from core import win_env
    import json
    import urllib.request

    # 1) 验证 /api/control/shutdown 携带 close_gui=False / reason="restart" 时跳过关窗，正常退出才关窗
    close_calls: list[int] = []
    emitted: list[tuple[str, dict]] = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(
        win_env,
        "close_existing_app_window",
        lambda *, backend_port=0, timeout_ms=500: (close_calls.append(int(backend_port)), True)[1],
    )

    hub1 = EventHub()
    orig_emit1 = hub1.emit
    hub1.emit = lambda ev, data=None: (emitted.append((ev, dict(data or {}))), orig_emit1(ev, data))[1]
    srv1 = BackendHttpServer(
        BackendScheduler(hub1),
        hub1,
        web_dir="",
        runtime_file=str(tmp_path / "rt1.json"),
    )
    p1 = srv1.start()
    req = urllib.request.Request(
        f"http://127.0.0.1:{p1}/api/control/shutdown",
        data=json.dumps({"reason": "restart", "close_gui": False}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        assert resp.status == 200
    assert srv1._stopped.wait(timeout=3.0)
    time.sleep(0.05)
    assert close_calls == []
    assert any(ev == "backend-shutdown" and d.get("reason") == "restart" for ev, d in emitted)

    hub2 = EventHub()
    srv2 = BackendHttpServer(
        BackendScheduler(hub2),
        hub2,
        web_dir="",
        runtime_file=str(tmp_path / "rt2.json"),
    )
    p2 = srv2.start()
    srv2.stop()
    assert close_calls == [p2] and p1 != p2

    # 2) 验证 MiscMixin.restart_app 调用 request_backend_shutdown 传 reason="restart", close_gui=False，
    # 且 Popen 失败时不会销毁窗口并恢复状态与单实例锁
    from app import bootstrap as bs_mod

    sd_calls: list[dict] = []
    reacquired: list[bool] = []

    class _StubWin:
        def __init__(self) -> None:
            self.destroyed = 0

        def destroy(self) -> None:
            self.destroyed += 1

    class _StubRestartApi(MiscMixin):
        def __init__(self) -> None:
            self._window = _StubWin()
            self._owns_backend = False
            self._backend_port = 0
            self._restarting = False
            self._allow_close = False

        def request_backend_shutdown(self, **kwargs) -> dict:
            sd_calls.append(dict(kwargs))
            return {"ok": True}

    monkeypatch.setattr(bs_mod, "_release_single_instance", lambda: None)
    monkeypatch.setattr(bs_mod, "_acquire_single_instance", lambda: (reacquired.append(True), True)[1])
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: (_ for _ in ()).throw(OSError("spawn fail")))

    api = _StubRestartApi()
    res = api.restart_app()
    assert "error" in res
    assert sd_calls and sd_calls[0].get("reason") == "restart" and sd_calls[0].get("close_gui") is False
    assert api._window.destroyed == 0
    assert api._restarting is False
    assert api._allow_close is False
    assert reacquired == [True]


def test_sync_window_chrome_tracks_runtime_theme_pref_without_disk_write(monkeypatch):
    """[中危回归] 双进程模式下 sync_window_chrome 必须实时更新 GUI 内存态主题偏好，确保跟随系统开关准确。"""
    from app.api import Api
    from core import store

    store.set_theme("light")
    api = Api()
    seen_titlebar: list[str] = []
    monkeypatch.setattr(api._titlebar, "set_theme", lambda t: seen_titlebar.append(t) or {"ok": True})
    monkeypatch.setattr(api, "_refresh_window_title", lambda: None)
    monkeypatch.setattr(store, "resolve_theme", lambda pref: "dark" if pref in ("dark", "auto") else "light")

    assert api.get_runtime_theme_pref() == "light"
    # 运行中用户在后端切换为跟随系统，前端通过 sync_window_chrome 通知 GUI 进程
    api.sync_window_chrome({"theme": "auto"})
    assert api.get_runtime_theme_pref() == "auto"
    assert seen_titlebar[-1] == "dark"

    # 再切换为固定浅色后，运行时偏好必须同步更新为 light，防止系统主题变更误覆盖
    api.sync_window_chrome({"theme": "light"})
    assert api.get_runtime_theme_pref() == "light"
    assert seen_titlebar[-1] == "light"


def test_webview_init_runtime_error_triggers_friendly_warning(monkeypatch, tmp_path):
    """[低危回归] 原生 WebView2 初始化抛出 RuntimeError 时必须弹出友好提示而非静默退出。"""
    import importlib.util
    import pathlib
    import types
    from core import store

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("wsmc_init_err_entry_test", repo_root / "app.py")
    assert spec is not None and spec.loader is not None
    entry = types.ModuleType(spec.name)
    entry.__file__ = str(repo_root / "app.py")
    sys.modules[spec.name] = entry
    spec.loader.exec_module(entry)

    monkeypatch.setenv("WSMC_RUNTIME_FILE", str(tmp_path / "rt.json"))
    monkeypatch.setattr(entry, "_acquire_single_instance", lambda: True)
    monkeypatch.setattr(entry, "_wire_bundled_webview2", lambda: True)
    monkeypatch.setattr(entry, "sweep_stale_webview_storage", lambda: 0)
    monkeypatch.setattr(store, "get_temp_cleanup", lambda: False)

    warned_msgs: list[str] = []
    monkeypatch.setattr(entry, "_warn_webview_init_failed", lambda exc: warned_msgs.append(str(exc)))
    monkeypatch.setattr(
        entry,
        "_start_webview",
        lambda wb, kwargs: (_ for _ in ()).throw(RuntimeError("get_CoreWebView2 failed | hr=0x80004005")),
    )

    class _DummyWin:
        def __init__(self) -> None:
            self.hwnd = 0
            self.native = None
            self.events = types.SimpleNamespace(
                resized=types.SimpleNamespace(__iadd__=lambda s, f: s),
                closing=types.SimpleNamespace(__iadd__=lambda s, f: s),
                shown=types.SimpleNamespace(__iadd__=lambda s, f: s),
                restored=types.SimpleNamespace(__iadd__=lambda s, f: s),
                resumed=types.SimpleNamespace(__iadd__=lambda s, f: s),
                force_close=types.SimpleNamespace(__iadd__=lambda s, f: s),
                setting_changed=types.SimpleNamespace(__iadd__=lambda s, f: s),
                loaded=types.SimpleNamespace(__iadd__=lambda s, f: s),
            )

        def set_backend_port(self, port: int) -> None:
            pass

        def destroy(self) -> None:
            pass

    monkeypatch.setattr(
        entry,
        "webview",
        types.SimpleNamespace(create_window=lambda **kw: _DummyWin(), start=lambda **kw: None),
    )

    entry.main([], detach_backend=False)
    assert warned_msgs and "get_CoreWebView2 failed" in warned_msgs[0]

    # DLL 被误删、损坏或架构不匹配时抛出 OSError 同样必须弹出友好提示而非静默退出
    warned_msgs.clear()
    monkeypatch.setattr(
        entry,
        "_start_webview",
        lambda wb, kwargs: (_ for _ in ()).throw(OSError("WebView2Loader.dll missing")),
    )
    entry.main([], detach_backend=False)
    assert warned_msgs and "WebView2Loader.dll missing" in warned_msgs[0]
