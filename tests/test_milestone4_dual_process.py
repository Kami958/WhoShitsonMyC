"""里程碑 4 验收测试（TDD）：双进程 A3（纯后端托盘常驻 + 按需独立 GUI + 关闭行为与双锁唤醒）。

覆盖：
1. 关闭主窗口行为配置项 `close_action`（ask / tray / exit）落盘、校验、重置与前端设置/弹窗元素。
2. `singleinstance.py` 窗口标题前缀匹配修复（带版本号/连字符/括号都能匹配）。
3. 真实双进程隔离运行：独立拉起 `--backend --no-tray` 子进程，验证运行时文件、健康验真、
   `/api/control/open-gui` 接口与 `/api/control/shutdown` 优雅退出闭环（测试全程隔离在 tmp_path）。
4. GUI 关闭拦截策略：`tray` 只关窗不停后端，`exit` 同时通知后端退出（忙碌时阻止），`ask` 触发确认弹窗。
5. `backend/tray.py` 纯 ctypes 托盘控制器模块导入与无头模式安全退化。
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _http_json(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    timeout: float = 5.0,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    from backend.server import get_local_gui_token

    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    if "X-Wsmc-Token" not in req_headers and str(req_headers.get("X-Wsmc-Source") or "").lower() != "cli":
        tok = get_local_gui_token(port)
        if tok:
            req_headers["X-Wsmc-Token"] = tok
    req = urllib.request.Request(
        url, data=data, headers=req_headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. close_action 设置项持久化与校验
# ---------------------------------------------------------------------------


def test_close_action_setting_roundtrip_and_reset(tmp_path, monkeypatch):
    from core import store

    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    store.reset_settings_to_defaults()
    assert store.get_close_action() == "ask"
    assert store.settings_dict()["close_action"] == "ask"

    # 合法值均可写入
    assert store.set_close_action("tray") == "tray"
    assert store.get_close_action() == "tray"
    assert store.settings_dict()["close_action"] == "tray"

    # 非法值回落到 ask
    assert store.set_close_action("invalid_value") == "ask"

    # apply_settings 支持更新并持久化
    d = store.apply_settings({"close_action": "exit"})
    assert d["close_action"] == "exit"
    assert store.get_close_action() == "exit"

    # 恢复默认回到 ask
    store.reset_settings_to_defaults()
    assert store.get_close_action() == "ask"


# ---------------------------------------------------------------------------
# 2. singleinstance 窗口标题匹配修复
# ---------------------------------------------------------------------------


def test_singleinstance_title_matching():
    from app.singleinstance import _matches_app_window_title

    assert _matches_app_window_title("WhoShitsOnMyC") is True
    assert _matches_app_window_title("WhoShitsOnMyC v1.2.1") is True
    assert _matches_app_window_title("WhoShitsOnMyC-v1.2.1") is True
    assert _matches_app_window_title("WhoShitsOnMyC (Admin)") is True
    assert _matches_app_window_title("WhoShitsOnMyC（管理员）") is True
    assert _matches_app_window_title("WhoShitsOnMyCBackup") is False
    assert _matches_app_window_title("Notepad") is False


# ---------------------------------------------------------------------------
# 3. 真实独立 `--backend --no-tray` 子进程启动、验真与优雅退出
# ---------------------------------------------------------------------------


def test_real_backend_subprocess_lifecycle(tmp_path):
    rt_file = tmp_path / "daemon_rt.json"
    inst_file = tmp_path / "daemon_install.json"
    fake_home = tmp_path / "home"
    local_app = fake_home / "AppData" / "Local"
    local_app.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["WSMC_RUNTIME_FILE"] = str(rt_file)
    env["WSMC_INSTALL_FILE"] = str(inst_file)
    env["WSMC_BACKEND_MUTEX"] = f"Local\\WSMC_Test_Backend_{os.getpid()}_{int(time.time() * 1000)}"
    env["WSMC_HOME_DIR"] = str(fake_home)
    env["WSMC_LOCAL_APPDATA"] = str(local_app)
    env["LOCALAPPDATA"] = str(local_app)

    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "app.py"), "--backend", "--no-tray"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # 等待运行时状态文件生成且健康检查通过
        deadline = time.time() + 15.0
        state = None
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                pytest.fail(
                    f"--backend 进程提前退出 code={proc.returncode}\n"
                    f"stdout={out.decode('utf-8', 'replace')}\n"
                    f"stderr={err.decode('utf-8', 'replace')}"
                )
            if rt_file.is_file():
                try:
                    raw = json.loads(rt_file.read_text(encoding="utf-8"))
                    port = int(raw.get("port") or 0)
                    if port > 0:
                        st, body = _http_json(port, "GET", "/api/health", timeout=1.0)
                        if st == 200 and body.get("ok"):
                            state = raw
                            break
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(0.1)

        assert state is not None, "后端子进程未能在超时内写出健康运行时文件"
        port = int(state["port"])
        assert int(state["pid"]) == proc.pid

        from backend.runtime_state import gui_token_file_for_runtime, read_gui_token

        gui_tok = read_gui_token(str(rt_file), expected_port=port)
        assert gui_tok, "后端子进程启动后应写出匹配的 .gui-token 凭据文件"
        gui_hdrs = {"X-Wsmc-Source": "gui", "X-Wsmc-Token": gui_tok}

        # 确认该后端正常响应桌面凭据业务接口
        st, body = _http_json(port, "POST", "/api/cmd/settings.get", {}, headers=gui_hdrs)
        assert st == 200 and body["ok"] is True
        assert body["data"]["close_action"] in ("ask", "tray", "exit")

        # 优雅退出：/api/control/shutdown 后子进程自动退出并清理运行时状态与凭据文件
        st, body = _http_json(port, "POST", "/api/control/shutdown", {"reason": "test"}, headers=gui_hdrs)
        assert st == 200 and body["ok"] is True
        exit_code = proc.wait(timeout=10.0)
        assert exit_code == 0
        assert not rt_file.exists(), "后端优雅退出后必须清理自己的运行时状态文件"
        assert not os.path.exists(gui_token_file_for_runtime(str(rt_file))), "后端退出后必须清理 .gui-token"
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()


# ---------------------------------------------------------------------------
# 4. 托盘模块与双进程关闭/卸载/打开界面闭环
# ---------------------------------------------------------------------------


def test_tray_controller_headless_safe_and_open_gui_endpoint(tmp_path, monkeypatch):
    from backend.service import create_backend_service
    from backend.tray import TrayController

    # 无头模式启动/更新/停止均安全不抛异常
    tray = TrayController(
        on_open_gui=lambda: None,
        on_exit=lambda: None,
        headless=True,
    )
    tray.start()
    tray.update_tooltip("WhoShitsOnMyC - Running")
    tray.stop()

    opened: list[int] = []
    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "open_gui_rt.json"),
        on_open_gui=lambda: opened.append(1) or True,
    )
    svc.start()
    try:
        st, body = _http_json(svc.port, "POST", "/api/control/open-gui", {})
        assert st == 200 and body["ok"] is True
        assert opened == [1]
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# 5. 前端关闭主窗口弹窗、设置项与 JS 语法检查
# ---------------------------------------------------------------------------


def test_frontend_close_choice_ui_and_scripts():
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert 'id="closeChoiceOverlay"' in html
    assert 'name="closeActionSetting"' in html
    assert 'id="closeChoiceRememberChk"' in html

    for rel in (
        "web_shared/js/backend_client.js",
        "web_shared/js/app.js",
        "web/js/settings.js",
        "web/js/scan.js",
        "web_shared/js/i18n.js",
    ):
        p = REPO_ROOT / rel
        r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
        assert r.returncode == 0, f"{rel} 语法错误: {r.stderr}"


def test_scan_worker_utf8_progress_under_gbk_env(tmp_path):
    """即使子进程继承 GBK 环境变量，_configure_utf8_stdio + ensure_ascii 也能无损写出中文进度。"""
    import json
    import sys

    sample = "MFT：解析记录 29%（408216/1365248）"
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "gbk"
    env["PYTHONUTF8"] = "0"
    code = (
        "from backend.scan_worker import _configure_utf8_stdio, _emit_line; "
        "_configure_utf8_stdio(); "
        f"_emit_line({{'event': 'progress', 'files': 408216, 'current': {sample!r}}})"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")
    raw_line = res.stdout.decode("utf-8").strip()
    assert raw_line.isascii()
    parsed = json.loads(raw_line)
    assert parsed["current"] == sample


def test_app_on_closing_dispatches_async_without_sync_emit():
    """WinForms on_closing 不应在 UI 线程同步阻塞调用 evaluate_js / get_backend_close_action。"""
    import ast

    src = (REPO_ROOT / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    on_closing_src = ""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_on_closing":
            on_closing_src = ast.get_source_segment(src, node) or ""
            break
    assert on_closing_src, "未找到 _on_closing 定义"
    assert "_handle_close_async" in on_closing_src
    assert "_emit(" not in on_closing_src
    assert "get_backend_close_action" not in on_closing_src
    assert "request_backend_shutdown" not in on_closing_src


def test_clean_pyinstaller_env_isolates_frozen_child_process():
    """打包态独立拉起子进程时必须清除父进程 _PYI_* / PYTHONHOME 并设置环境重置标志。"""
    from backend.daemon import clean_pyinstaller_env

    sample = {
        "PATH": "C:\\Windows",
        "_PYI_APPLICATION_HOME_DIR": "C:\\Temp\\_MEI9999",
        "_PYI_ARCHIVE_FILE": "C:\\wsmc.exe",
        "_PYI_PARENT_PROCESS_LEVEL": "1",
        "_MEIPASS": "C:\\Temp\\_MEI9999",
        "PYTHONHOME": "C:\\Temp\\_MEI9999",
        "PYTHONPATH": "C:\\Temp\\_MEI9999",
    }
    cleaned = clean_pyinstaller_env(sample, frozen=True)
    assert cleaned["PATH"] == "C:\\Windows"
    assert cleaned["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    for forbidden in (
        "_PYI_APPLICATION_HOME_DIR",
        "_PYI_ARCHIVE_FILE",
        "_PYI_PARENT_PROCESS_LEVEL",
        "_MEIPASS",
        "PYTHONHOME",
        "PYTHONPATH",
    ):
        assert forbidden not in cleaned


def test_tray_memory_text_formatting_and_headless_update():
    """托盘右键菜单与悬停提示内存格式化在 MB / GB 下正确，headless 模式更新安全。"""
    from backend.daemon import _format_tray_memory
    from backend.tray import TrayController
    from core import i18n

    old_lang = i18n.get_lang()
    try:
        i18n.set_lang("zh")
        menu_mb, tip_mb = _format_tray_memory(int(38.4 * 1024 * 1024))
        assert "38.4 MB" in menu_mb and "38.4 MB" in tip_mb
        menu_gb, tip_gb = _format_tray_memory(int(1.25 * 1024 * 1024 * 1024))
        assert "1.25 GB" in menu_gb and "1.25 GB" in tip_gb
    finally:
        i18n.set_lang(old_lang)

    tray = TrayController(headless=True)
    tray.start()
    tray.update_memory_text(menu_mb)
    assert tray._mem_text == menu_mb
    tray.stop()


def test_tray_refresh_memory_callback_wiring():
    """托盘控制器支持绑定 on_refresh_memory 并在弹出菜单前调用实时刷新内存回调。"""
    import inspect
    from backend.tray import TrayController

    called: list[int] = []
    tray = TrayController(
        on_refresh_memory=lambda: called.append(1) or tray.update_memory_text("当前内存：42.0 MB"),
        headless=True,
    )
    assert callable(tray._on_refresh_memory)
    tray._on_refresh_memory()
    assert called == [1]
    assert tray._mem_text == "当前内存：42.0 MB"

    src = inspect.getsource(TrayController._run_loop)
    assert "self._on_refresh_memory()" in src


def test_app_private_working_set_bytes_and_clean_format(monkeypatch):
    """专用工作集统计可正确读取本进程内存（不高于总工作集），且托盘文本简洁无括号。"""
    from backend.daemon import _format_tray_memory
    from core import i18n, memprobe

    pid = os.getpid()
    pws = memprobe._private_working_set_of(pid)
    ws = memprobe._memory_of(pid, working_set=True)
    assert pws > 0
    assert pws <= ws
    assert memprobe.app_private_working_set_bytes() > 0

    # 确定性验证全进程树（含子进程与孙进程）专用工作集求和，不受单次 GC 抖动影响
    monkeypatch.setattr(
        memprobe,
        "_process_pairs",
        lambda: [(pid, 1, "python.exe"), (pid + 1001, pid, "child.exe"), (pid + 1002, pid + 1001, "grandchild.exe")],
    )
    monkeypatch.setattr(
        memprobe,
        "_private_working_set_of",
        lambda target_pid: {pid: 50_000_000, pid + 1001: 30_000_000, pid + 1002: 20_000_000}.get(int(target_pid), 0),
    )
    assert memprobe.app_private_working_set_bytes() == 100_000_000

    old_lang = i18n.get_lang()
    try:
        i18n.set_lang("zh")
        menu_txt, tip_txt = _format_tray_memory(237 * 1024 * 1024)
        assert menu_txt == "当前内存：237.0 MB"
        assert "(" not in menu_txt and "（" not in menu_txt
        assert "237.0 MB" in tip_txt
    finally:
        i18n.set_lang(old_lang)


def test_runtime_and_install_files_live_inside_active_data_dir(tmp_path, monkeypatch):
    """runtime.json 与 install.json 必须落在生效的数据目录内，不散落到 LocalAppData 外层，且跟随 .data-dir 指针。"""
    from backend import runtime_state

    local_app = tmp_path / "Local"
    local_app.mkdir()
    monkeypatch.delenv("WSMC_RUNTIME_FILE", raising=False)
    monkeypatch.delenv("WSMC_INSTALL_FILE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))

    class _FakeUser:
        local_app_data = str(local_app)

    monkeypatch.setattr(runtime_state.user_dirs, "open_current_user", lambda: _FakeUser())

    rt_default = runtime_state.default_runtime_file_path()
    ins_default = runtime_state.install_file_for_runtime(rt_default)
    assert rt_default == str(local_app / "WhoShitsOnMyC" / "runtime.json")
    assert ins_default == str(local_app / "WhoShitsOnMyC" / "install.json")

    custom_parent = tmp_path / "CustomData"
    (local_app / "WhoShitsOnMyC.data-dir").write_text(str(custom_parent) + "\n", encoding="utf-8")
    rt_custom = runtime_state.default_runtime_file_path()
    ins_custom = runtime_state.install_file_for_runtime(rt_custom)
    assert rt_custom == str(custom_parent / "WhoShitsOnMyC" / "runtime.json")
    assert ins_custom == str(custom_parent / "WhoShitsOnMyC" / "install.json")


def test_backend_shutdown_broadcasts_sse_and_gui_auto_close_wiring(tmp_path):
    """后端服务退出时推送 backend-shutdown SSE 事件，前端与桌面壳均有联动销毁窗口逻辑。"""
    import queue
    from backend.service import create_backend_service

    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "rt.json"),
    )
    svc.start()
    sub = svc.hub.subscribe(client_kind="gui")
    try:
        svc.stop()
        events = []
        while True:
            try:
                item = sub.get(timeout=0.05)
            except queue.Empty:
                break
            if item is None:
                break
            events.append(item.event)
        assert "backend-shutdown" in events
    finally:
        sub.close()

    bc_js = (REPO_ROOT / "web_shared" / "js" / "backend_client.js").read_text(encoding="utf-8")
    assert '"backend-shutdown"' in bc_js
    assert "quit_app(false)" in bc_js
    r = subprocess.run(
        ["node", "--check", str(REPO_ROOT / "web_shared" / "js" / "backend_client.js")],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr

    app_src = (REPO_ROOT / "app.py").read_text(encoding="utf-8")
    assert "_watch_backend_alive" in app_src


def test_tray_menu_uses_sync_returncmd_and_no_scan_c():
    """托盘右键菜单应移除「立即扫描 C 盘」项，并用 TPM_RETURNCMD 同步捕获菜单命令避免点击失效。"""
    import inspect
    from backend.tray import TrayController

    src = inspect.getsource(TrayController)
    assert "立即扫描 C 盘" not in src
    assert "Scan Drive C:" not in src
    assert "_TPM_RETURNCMD" in src
    assert "self._on_open_gui" in src


def test_compare_open_compressed_dbz_snapshots_via_backend(tmp_path):
    """后端对比会话打开 .dbz 压缩快照时必须先解压再建 Diff，绝不能报 file is not a database。"""
    from backend.service import create_backend_service
    from core.compress import compress_db
    from core.scanner import scan_to_snapshot

    root_dir = tmp_path / "target"
    root_dir.mkdir()
    (root_dir / "a.txt").write_text("hello", encoding="utf-8")
    db1 = tmp_path / "s1.db"
    scan_to_snapshot(str(root_dir), str(db1), no_mft=True)
    dbz1 = compress_db(str(db1))

    (root_dir / "b.txt").write_text("world" * 20, encoding="utf-8")
    db2 = tmp_path / "s2.db"
    scan_to_snapshot(str(root_dir), str(db2), no_mft=True)
    dbz2 = compress_db(str(db2))

    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "rt_dbz.json"),
    )
    svc.start()
    try:
        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/compare.open",
            {"old_path": dbz1, "new_path": dbz2},
        )
        assert st == 200 and body["ok"] is True, body
        assert body["data"]["summary"] is not None
        assert len(body["data"]["nodes"]) >= 1

        st2, body2 = _http_json(svc.port, "POST", "/api/cmd/compare.close", {})
        assert st2 == 200 and body2["ok"] is True
    finally:
        svc.stop()


def test_daemon_try_breakaway_relaunch_and_app_forwarding(monkeypatch):
    """--backend --breakaway 在受管作业对象内仅以 BREAKAWAY 标志重新脱离；不支持脱离时直接返回 False。"""
    import importlib.util
    import subprocess
    import types
    from backend import daemon

    # 1) 不在 Job Object 内：直接返回 False，不派生子进程
    spawned = []
    monkeypatch.setattr(daemon.os, "name", "nt")
    monkeypatch.setattr(daemon, "is_process_in_job", lambda: False)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: spawned.append((a, kw)))
    assert daemon.try_breakaway_relaunch() is False
    assert spawned == []

    # 2) 在 Job Object 内且支持 BREAKAWAY：仅用 BREAKAWAY 派生且剥除 --breakaway 后返回 True
    monkeypatch.setattr(daemon, "is_process_in_job", lambda: True)
    assert daemon.try_breakaway_relaunch(no_tray=True) is True
    assert len(spawned) == 1
    cmd_arg = spawned[0][0][0]
    flags_arg = spawned[0][1]["creationflags"]
    assert "--backend" in cmd_arg and "--no-tray" in cmd_arg
    assert "--breakaway" not in cmd_arg
    assert flags_arg & daemon._CREATE_BREAKAWAY_FROM_JOB

    # 3) 作业对象禁止 BREAKAWAY 抛 OSError：普通权限回退桌面代启，管理员绝不降权回退桌面代启
    calls_on_err = []
    explorer_calls = []

    def _raise_os_err(*a, **kw):
        calls_on_err.append((a, kw))
        raise OSError("access denied")

    monkeypatch.setattr(subprocess, "Popen", _raise_os_err)
    monkeypatch.setattr(
        daemon,
        "try_explorer_relaunch",
        lambda **kw: explorer_calls.append(kw) or True,
    )
    monkeypatch.setattr(daemon, "_is_current_admin", lambda: False)
    assert daemon.try_breakaway_relaunch(no_tray=True) is True
    assert len(calls_on_err) == 1
    assert explorer_calls == [{"no_tray": True}]

    explorer_calls.clear()
    monkeypatch.setattr(daemon, "_is_current_admin", lambda: True)
    assert daemon.try_breakaway_relaunch(no_tray=True) is False
    assert explorer_calls == []

    # 4) app.py 透传 --breakaway 给 run_backend_daemon，且 --elevate-backend 委托 elevate_backend_self
    spec = importlib.util.spec_from_file_location("wsmc_app_entry_m4_test", REPO_ROOT / "app.py")
    assert spec is not None and spec.loader is not None
    app_entry = types.ModuleType(spec.name)
    app_entry.__file__ = str(REPO_ROOT / "app.py")
    spec.loader.exec_module(app_entry)

    forwarded = {}
    monkeypatch.setattr(
        daemon,
        "run_backend_daemon",
        lambda **kw: forwarded.update(kw) or 0,
    )
    rc = app_entry.main(["--backend", "--no-tray", "--breakaway"])
    assert rc == 0
    assert forwarded["no_tray"] is True
    assert forwarded["breakaway"] is True

    elevate_calls = []
    monkeypatch.setattr(
        daemon,
        "elevate_backend_self",
        lambda **kw: elevate_calls.append(kw) or False,
    )
    assert app_entry.main(["--elevate-backend", "--no-tray"]) == 1
    assert elevate_calls == [{"no_tray": True}]
    monkeypatch.setattr(daemon, "elevate_backend_self", lambda **kw: True)
    assert app_entry.main(["--elevate-backend"]) == 0


def test_win_env_shell_execute_elevated_uses_runas(monkeypatch):
    """原生提权接口须直接经 ShellExecuteExW(runas, nShow=0) 发起 UAC，不启动壳层脚本。"""
    import ctypes
    import types
    from core import win_env

    captured = {}

    def _fake_exec(sei_ptr):
        sei = sei_ptr.contents
        captured["cbSize"] = sei.cbSize
        captured["lpVerb"] = sei.lpVerb
        captured["lpFile"] = sei.lpFile
        captured["lpParameters"] = sei.lpParameters
        captured["lpDirectory"] = sei.lpDirectory
        captured["nShow"] = sei.nShow
        return 1 if captured.get("allow", True) else 0

    fake_shell32 = types.SimpleNamespace(ShellExecuteExW=_fake_exec)

    def _fake_windll(name, **kwargs):
        if name == "shell32":
            return fake_shell32
        raise AssertionError(f"unexpected WinDLL: {name}")

    monkeypatch.setattr(win_env.os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", _fake_windll)
    monkeypatch.setattr(ctypes, "byref", ctypes.pointer)

    captured["allow"] = True
    assert win_env.shell_execute_elevated("C:\\app\\wsmc.exe", "--backend", "C:\\app", show=0) is True
    assert captured["lpVerb"] == "runas"
    assert captured["lpFile"] == "C:\\app\\wsmc.exe"
    assert captured["lpParameters"] == "--backend"
    assert captured["lpDirectory"] == "C:\\app"
    assert captured["nShow"] == 0
    assert captured["cbSize"] > 0

    captured["allow"] = False
    assert win_env.shell_execute_elevated("C:\\app\\wsmc.exe", "--backend", "C:\\app", show=0) is False


def test_run_isolated_scan_retries_fresh_unpack_when_reused_env_crashes(tmp_path, monkeypatch):
    """单文件打包态复用展开目录若未完成握手即崩退出，须自动清理环境重解并重试一次。"""
    import sys
    import threading
    from backend import scan_worker
    from core import packenv

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("_MEIPASS", str(tmp_path / "_MEI_STALE"))
    monkeypatch.setattr(packenv, "check_pack_env", lambda retry=False: (True, ""))

    seen_envs: list[dict[str, str]] = []

    def _fake_subproc(cmd, req, *, env, creationflags, cancel_event, on_progress):
        seen_envs.append(dict(env))
        if len(seen_envs) == 1:
            # 模拟展开目录里动态库被误删：未产出任何协议行即非零退出
            return None, 3221225781, "DLL load failed", False
        return (
            {
                "event": "done",
                "snapshot": {"path": str(tmp_path / "ok.db")},
                "elapsed_s": 0.12,
                "warning": "",
                "timings": {},
            },
            0,
            "",
            True,
        )

    monkeypatch.setattr(scan_worker, "_run_scan_subprocess", _fake_subproc)
    res = scan_worker.run_isolated_scan(root=str(tmp_path), out_dir=str(tmp_path))
    assert res["ok"] is True
    assert len(seen_envs) == 2
    assert "_MEIPASS" in seen_envs[0]
    assert seen_envs[0].get("PYINSTALLER_RESET_ENVIRONMENT") is None
    assert "_MEIPASS" not in seen_envs[1]
    assert seen_envs[1].get("PYINSTALLER_RESET_ENVIRONMENT") == "1"

    # 若用户已主动取消，即使未握手退出也不应误重试
    seen_envs.clear()
    cancel_evt = threading.Event()
    cancel_evt.set()
    res_cancel = scan_worker.run_isolated_scan(
        root=str(tmp_path), out_dir=str(tmp_path), cancel_event=cancel_evt
    )
    assert res_cancel.get("cancelled") is True
    assert len(seen_envs) == 1


def test_run_scan_subprocess_catches_popen_oserror_for_retry(tmp_path, monkeypatch):
    """subprocess.Popen 抛 OSError 时不应穿透，应返回失败元组供复用环境回退重试。"""
    import subprocess as sp
    from backend import scan_worker

    monkeypatch.setattr(
        sp, "Popen", lambda *a, **kw: (_ for _ in ()).throw(OSError("file locked"))
    )
    final_res, rc, err_txt, had_proto = scan_worker._run_scan_subprocess(
        ["dummy.exe"],
        {"root": str(tmp_path)},
        env=dict(os.environ),
        creationflags=0,
        cancel_event=None,
        on_progress=None,
    )
    assert final_res is None
    assert rc is None
    assert "file locked" in err_txt
    assert had_proto is False


def test_cli_launch_file_respects_wsmc_cli_launch_file_env(tmp_path, monkeypatch):
    """cli_launch_file_for_runtime 与 clear_cli_launch_state 须优先识别 WSMC_CLI_LAUNCH_FILE。"""
    from backend import runtime_state

    rt_dir = tmp_path / "rt_dir"
    rt_dir.mkdir()
    rt_file = rt_dir / "runtime.json"
    default_launch = rt_dir / "cli-launch.json"
    default_launch.write_text(json.dumps({"instance_id": "old-inst"}), encoding="utf-8")

    custom_dir = tmp_path / "custom_launch"
    custom_dir.mkdir()
    custom_launch = custom_dir / "my-cli-launch.json"
    custom_launch.write_text(json.dumps({"instance_id": "inst-custom"}), encoding="utf-8")

    monkeypatch.setenv("WSMC_CLI_LAUNCH_FILE", str(custom_launch))
    assert runtime_state.cli_launch_file_for_runtime(str(rt_file)) == os.path.abspath(str(custom_launch))
    assert runtime_state.cli_launch_file_for_runtime("") == os.path.abspath(str(custom_launch))

    # 匹配 expected_instance_id 时仅清理环境变量指向的自定义 cli-launch 文件，不误删默认目录同级文件
    assert runtime_state.clear_cli_launch_state(str(rt_file), expected_instance_id="wrong") is False
    assert custom_launch.exists()
    assert runtime_state.clear_cli_launch_state(str(rt_file), expected_instance_id="inst-custom") is True
    assert not custom_launch.exists()
    assert default_launch.exists()

    # 未设置 WSMC_CLI_LAUNCH_FILE 时回退到 runtime_file 同级 cli-launch.json；空 runtime_file 返回空串
    monkeypatch.delenv("WSMC_CLI_LAUNCH_FILE", raising=False)
    assert runtime_state.cli_launch_file_for_runtime("") == ""
    assert runtime_state.cli_launch_file_for_runtime(str(rt_file)) == os.path.abspath(str(default_launch))
    assert runtime_state.clear_cli_launch_state(str(rt_file), expected_instance_id="old-inst") is True
    assert not default_launch.exists()


def test_detect_scan_stage_never_misclassifies_folder_paths():
    """_detect_scan_stage 严禁对普通磁盘目录路径做裸子串撞词误判。"""
    from backend.scan_worker import _detect_scan_mode, _detect_scan_stage

    # 含“压缩 / compress / building tree / building index / 建立索引 / 构建目录树”的真实路径一律判 read
    tricky_paths = [
        r"D:\备份\压缩包",
        r"C:\proj\compress-lib",
        r"C:\work\building tree\src",
        r"D:\data\building index\cache",
        r"E:\目录\正在建立索引_backup",
        r"E:\目录\正在压缩快照_old",
        r"E:\目录\正在汇总目录_tmp",
        r"D:\MFT：建立索引",
        r"压缩包",
        r"compress-lib",
        r"building tree",
    ]
    for p in tricky_paths:
        assert _detect_scan_mode(p) == "walk", f"unexpected mode for {p}"
        assert _detect_scan_stage(p) == "read", f"misclassified folder path: {p}"
        assert _detect_scan_stage(p, mode="walk") == "read"

    # 精确 walk 系统状态文案才判定 build / save
    assert _detect_scan_stage("正在汇总目录", mode="walk") == "build"
    assert _detect_scan_stage("Aggregating folders", mode="walk") == "build"
    assert _detect_scan_stage("正在建立索引", mode="walk") == "save"
    assert _detect_scan_stage("Building index", mode="walk") == "save"
    assert _detect_scan_stage("正在保存快照", mode="walk") == "save"
    assert _detect_scan_stage("Saving snapshot", mode="walk") == "save"
    assert _detect_scan_stage("正在压缩快照", mode="walk") == "save"
    assert _detect_scan_stage("Compressing snapshot", mode="walk") == "save"

    # MFT 固定前缀文案
    assert _detect_scan_mode("MFT：构建目录树") == "mft"
    assert _detect_scan_stage("MFT：读取元数据表 42%") == "read"
    assert _detect_scan_stage("MFT: parsing records 80%") == "read"
    assert _detect_scan_stage("MFT：构建目录树") == "build"
    assert _detect_scan_stage("MFT: building tree") == "build"
    assert _detect_scan_stage("MFT：构建并写入 12345") == "build"
    assert _detect_scan_stage("MFT: building & writing 12345") == "build"
    assert _detect_scan_stage("MFT：建立索引") == "save"
    assert _detect_scan_stage("MFT: building index") == "save"
    assert _detect_scan_stage("MFT：完成") == "save"
    assert _detect_scan_stage("MFT: done") == "save"


def test_walk_scan_and_worker_emit_read_build_save_stages(tmp_path, monkeypatch):
    """walk 扫描（无论开不开压缩）必须完整经历 read -> build -> save 三步流转。"""
    import io
    from backend import scan_worker
    from core import i18n
    from core.scanner import scan_to_snapshot

    scan_root = tmp_path / "scan_target"
    (scan_root / "压缩包").mkdir(parents=True)
    (scan_root / "compress-lib").mkdir(parents=True)
    (scan_root / "压缩包" / "a.bin").write_bytes(b"1234")
    (scan_root / "compress-lib" / "b.bin").write_bytes(b"56789")

    old_lang = i18n.get_lang()
    try:
        i18n.set_lang("zh")
        seen_cb: list[tuple[int, str]] = []
        db_direct = tmp_path / "direct.db"
        meta = scan_to_snapshot(
            str(scan_root),
            str(db_direct),
            no_mft=True,
            progress=lambda n, cur: seen_cb.append((n, cur)),
        )
        assert meta.file_count == 2
        assert seen_cb[0][1] == os.path.abspath(str(scan_root))
        assert any(cur == "正在汇总目录" for _, cur in seen_cb)
        assert any(cur == "正在建立索引" for _, cur in seen_cb)
        idx_build = next(i for i, (_, cur) in enumerate(seen_cb) if cur == "正在汇总目录")
        idx_save = next(i for i, (_, cur) in enumerate(seen_cb) if cur == "正在建立索引")
        assert idx_build < idx_save
    finally:
        i18n.set_lang(old_lang)

    # 通过 worker_main 端到端检验 compress=False 与 compress=True 均输出 read -> build -> save
    for compress_flag in (False, True):
        out_dir = tmp_path / f"out_{int(compress_flag)}"
        out_dir.mkdir()
        req = {
            "root": str(scan_root),
            "out_dir": str(out_dir),
            "no_mft": True,
            "compress": compress_flag,
            "workers": 1,
            "lang": "zh",
        }
        fake_in = io.StringIO(json.dumps(req) + "\n")
        fake_out = io.StringIO()
        monkeypatch.setattr(scan_worker.sys, "stdin", fake_in)
        monkeypatch.setattr(scan_worker.sys, "stdout", fake_out)
        rc = scan_worker.worker_main()
        assert rc == 0

        events = [
            json.loads(line)
            for line in fake_out.getvalue().splitlines()
            if line.strip()
        ]
        progs = [ev for ev in events if ev.get("event") == "progress"]
        stages = [ev.get("stage") for ev in progs]
        assert stages[0] == "read"
        assert "build" in stages
        assert "save" in stages
        assert stages.index("read") < stages.index("build") < stages.index("save")
        for ev in progs:
            cur = str(ev.get("current") or "")
            if "压缩包" in cur or "compress-lib" in cur:
                assert ev.get("stage") == "read"
        assert any(ev.get("event") == "done" for ev in events)


def test_web_v2_resolve_scan_step_index_guards_paths():
    """web_v2/js/scan.js 的 resolveScanStepIndex 优先信任 stage，绝不对普通目录路径误跳步骤。"""
    scan_js = (REPO_ROOT / "web_v2" / "js" / "scan.js").read_text(encoding="utf-8")
    node_script = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const src = fs.readFileSync(process.argv[1], "utf8");
const ctx = {
  window: {},
  document: { querySelectorAll: () => [], documentElement: {} },
  performance: { now: () => 0 },
  requestAnimationFrame: () => 0,
  cancelAnimationFrame: () => {},
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  $: () => null,
  t: (k) => k,
  state: {},
};
vm.runInNewContext(src, ctx);
const fn = ctx.resolveScanStepIndex;
assert.equal(typeof fn, "function");

// 普通路径（含敏感关键词）不跳步
assert.equal(fn({ stage: "read", current: "D:\\备份\\压缩包" }), 0);
assert.equal(fn({ current: "D:\\备份\\压缩包" }), 0);
assert.equal(fn({ current: "C:\\proj\\compress-lib" }), 0);
assert.equal(fn({ current: "C:\\proj\\building tree" }), 0);
assert.equal(fn({ current: "D:\\MFT：完成", scan_mode: "walk" }), 0);

// 精确系统文案与 stage 正确流转 0 -> 1 -> 2
assert.equal(fn({ stage: "build", current: "正在汇总目录" }), 1);
assert.equal(fn({ current: "正在汇总目录" }), 1);
assert.equal(fn({ current: "Aggregating folders" }), 1);
assert.equal(fn({ stage: "save" }), 2);
assert.equal(fn({ current: "正在建立索引" }), 2);
assert.equal(fn({ current: "Building index" }), 2);
assert.equal(fn({ current: "正在保存快照" }), 2);
assert.equal(fn({ current: "Saving snapshot" }), 2);
assert.equal(fn({ current: "正在压缩快照" }), 2);
assert.equal(fn({ current: "Compressing snapshot" }), 2);
assert.equal(fn({ current: "MFT：构建并写入 12345", scan_mode: "mft" }), 1);
assert.equal(fn({ current: "MFT：建立索引", scan_mode: "mft" }), 2);
assert.equal(fn({ current: "MFT：完成", scan_mode: "mft" }), 2);
"""
    res = subprocess.run(
        ["node", "-e", node_script, str(REPO_ROOT / "web_v2" / "js" / "scan.js")],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"web_v2/js/scan.js 检查失败: {res.stderr}\n{res.stdout}"
    assert "resolveScanStepIndex" in scan_js
