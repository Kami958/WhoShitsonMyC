"""第四轮深度对照审查（对比旧基线 633d5b5）的 TDD 回归测试。

所有用例均运行于 conftest 全局隔离的临时目录，不硬编码本机路径、不触碰真实用户目录。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request


def _wait_idle(svc, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if svc.scheduler.is_idle():
            return
        time.sleep(0.02)
    raise AssertionError("scheduler did not become idle in time")


def _http_post_raw(
    port: int,
    path: str,
    body_bytes: bytes,
    headers: dict[str, str],
    *,
    timeout: float = 3.0,
) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=body_bytes,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except Exception:
            return exc.code, {}


# 1. 长任务终态事件发出时，后端任务槽必须已经释放，避免队列下一项撞 409 BUSY
def test_long_task_releases_slot_before_terminal_event():
    from backend.events import EventHub
    from backend.protocol import MODE_LONG_TASK
    from backend.scheduler import BackendScheduler

    hub = EventHub()
    sched = BackendScheduler(hub)

    def _task_one(ctx, _args):
        ctx.emit("migrate-dir-done", {"ok": True, "seq": 1})
        return {"ok": True, "seq": 1}

    def _task_two(ctx, _args):
        ctx.emit("migrate-dir-done", {"ok": True, "seq": 2})
        return {"ok": True, "seq": 2}

    sched.register("demo.one", MODE_LONG_TASK, _task_one, task_kind="dir_migrate")
    sched.register("demo.two", MODE_LONG_TASK, _task_two, task_kind="dir_migrate")

    sub = hub.subscribe(client_kind="gui")
    try:
        r1 = sched.dispatch("demo.one", {})
        assert r1["ok"] is True

        seen_done = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            msg = sub.get(timeout=1.0)
            if msg and msg.event == "migrate-dir-done":
                seen_done = True
                # 收到终态事件的同一瞬间，槽位必须已空闲，且可立刻启动队列第 2 项
                assert sched.is_idle() is True
                r2 = sched.dispatch("demo.two", {})
                assert r2["ok"] is True, f"next queued task hit BUSY: {r2}"
                break
        assert seen_done is True
    finally:
        sub.close()


# 2. 长任务运行期间允许轻量配置保存（且支持 apply_settings 改 lang/theme），改 snapshot_dir 仍拦截 BUSY
def test_lightweight_settings_allowed_while_long_task_running(tmp_path):
    from backend.protocol import MODE_LONG_TASK
    from backend.service import create_backend_service
    from core import store

    gate = threading.Event()
    entered = threading.Event()
    svc = create_backend_service(enable_trigger_engine=False)

    def _blocking_task(ctx, _args):
        entered.set()
        gate.wait(timeout=5.0)
        ctx.emit("scan-done", {"snapshot": {}, "elapsed_s": 0.1})
        return {"ok": True}

    svc.scheduler.register("test.blocking_scan", MODE_LONG_TASK, _blocking_task, task_kind="scan")
    r_start = svc.scheduler.dispatch("test.blocking_scan", {})
    assert r_start["ok"] is True
    assert entered.wait(timeout=2.0)

    try:
        assert svc.scheduler.is_idle() is False

        assert svc.scheduler.dispatch("settings.set_window_size", {"width": 1200, "height": 800})["ok"] is True
        assert svc.scheduler.dispatch("settings.set_tool_panel", {"open": True, "width": 360})["ok"] is True
        assert svc.scheduler.dispatch("settings.set_theme", {"theme": "dark"})["ok"] is True
        assert svc.scheduler.dispatch("settings.set_language", {"lang": "en"})["ok"] is True
        assert svc.scheduler.dispatch("snapshots.set_pinned", {"paths": [str(tmp_path / "a.dbz")]})["ok"] is True

        r_sched = svc.scheduler.dispatch(
            "schedules.add",
            {"root": str(tmp_path), "kind": "time", "mode": "daily", "hour": 3, "minute": 0},
        )
        assert r_sched["ok"] is True

        r_apply = svc.scheduler.dispatch(
            "settings.apply",
            {"close_action": "tray", "lang": "en", "theme": "dark"},
        )
        assert r_apply["ok"] is True
        assert store.get_close_action() == "tray"
        assert store.get_lang() == "en"
        assert store.get_theme() == "dark"

        # 长任务期间试图搬迁快照目录仍必须拒绝 BUSY
        new_snap_dir = tmp_path / "other_snaps"
        new_snap_dir.mkdir()
        r_mig_dir = svc.scheduler.dispatch("settings.apply", {"snapshot_dir": str(new_snap_dir)})
        assert r_mig_dir["ok"] is False
        assert r_mig_dir["error"]["code"] == "BUSY"
    finally:
        gate.set()
        _wait_idle(svc)


# 3. linkfind.start / migrate.start / migrate.restore 前置同步预检、零竞态启动且不写脏历史
def test_linkfind_and_migrate_sync_precheck_without_dirty_history(tmp_path, monkeypatch):
    from backend.service import create_backend_service
    from core import fs_migrate, link_find

    svc = create_backend_service(enable_trigger_engine=False)

    # 3a) linkfind.start 不存在目录 -> 同步拒绝
    r_bad_lf = svc.scheduler.dispatch(
        "linkfind.start", {"target": str(tmp_path / "no_such_dir"), "mode": "scan", "drives": ["C:\\"]}
    )
    assert r_bad_lf["ok"] is False

    # 3b) linkfind.start 有效目录 -> 返回 ok=True 的瞬间 linkfind.status 必须立即为 running=True
    target_dir = tmp_path / "lf_target"
    target_dir.mkdir()
    hold = threading.Event()

    class _FakeLinkFind:
        def __init__(self, target, mode, *, drives=None, snapshot="", on_done=None):
            self.target = target
            self.mode = mode
            self._on_done = on_done
            self._running = False
            self._state = "running"

        def start(self):
            self._running = True

            def _run():
                hold.wait(timeout=2.0)
                self._running = False
                self._state = "done"
                if self._on_done:
                    self._on_done(
                        {
                            "state": "done",
                            "target": self.target,
                            "mode": self.mode,
                            "hits": [],
                            "total": 0,
                        }
                    )

            threading.Thread(target=_run, daemon=True).start()

        def cancel(self):
            hold.set()

        def status(self):
            return {"running": self._running, "state": self._state}

        def result(self):
            return {"state": self._state, "hits": [], "total": 0}

    import backend.service as svc_mod

    monkeypatch.setattr(svc_mod, "LinkFind", _FakeLinkFind)
    r_ok_lf = svc.scheduler.dispatch(
        "linkfind.start", {"target": str(target_dir), "mode": "scan", "drives": ["C:\\"]}
    )
    assert r_ok_lf["ok"] is True
    st_now = svc.scheduler.dispatch("linkfind.status", {})
    assert st_now["ok"] is True
    assert st_now["data"]["running"] is True
    hold.set()
    _wait_idle(svc)

    # 3c) migrate.start 空间不足 -> 同步返回 not_enough_space 且不污染迁移历史
    src = tmp_path / "mig_src"
    src.mkdir()
    dst = tmp_path / "mig_dst" / "mig_src"
    monkeypatch.setattr(fs_migrate, "free_space_ok", lambda *_a, **_k: False)
    r_space = svc.scheduler.dispatch("migrate.start", {"source": str(src), "dest": str(dst)})
    assert r_space["ok"] is False
    assert r_space["error"]["code"] == "not_enough_space"

    # 3d) migrate.restore 未知链接 -> 同步返回 unknown_link 且不污染迁移历史
    r_rest = svc.scheduler.dispatch("migrate.restore", {"link": str(tmp_path / "unknown_lnk")})
    assert r_rest["ok"] is False
    assert r_rest["error"]["code"] == "unknown_link"

    hist = svc.scheduler.dispatch("links.history", {})["data"]["history"]
    assert not any(h.get("code") in ("not_enough_space", "unknown_link") for h in hist)


# 4. Windows 下 CreateMutexW 遇 ERROR_ACCESS_DENIED (5) 必须判定为已有实例运行（返回 False）
def test_mutex_access_denied_treated_as_already_running(monkeypatch):
    import ctypes
    from app import singleinstance
    from backend import runtime_state

    class _FakeKernel32:
        def __init__(self):
            self.CreateMutexW = _FakeFn()
            self.CloseHandle = _FakeFn()

    class _FakeFn:
        restype = None
        argtypes = None

        def __call__(self, *args, **kwargs):
            return 0  # NULL handle

    fake_k32 = _FakeKernel32()
    orig_windll = ctypes.WinDLL

    def _patched_windll(name, *args, **kwargs):
        if str(name).lower() == "kernel32":
            return fake_k32
        return orig_windll(name, *args, **kwargs)

    monkeypatch.setattr(ctypes, "WinDLL", _patched_windll)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5)  # ERROR_ACCESS_DENIED
    monkeypatch.setattr(singleinstance, "_single_instance_handle", None)

    assert singleinstance._acquire_single_instance() is False
    mtx = runtime_state.BackendMutex("Local\\WSMC_TestAccessDenied")
    assert mtx.acquire() is False


# 5. perf.start 进度条严格单调递增不倒退，且超时时保留已测出的 read_s 部分数据
def test_perf_probe_monotonic_progress_and_timeout_keeps_partial_read(monkeypatch):
    from backend.service import create_backend_service
    from core import perf_probe

    # 5a) 进度单调不倒退
    svc = create_backend_service(enable_trigger_engine=False)
    pcts: list[int] = []

    def _fake_run_perf_probe(root, *, mode="all", cancel=None, on_progress=None, save=True):
        if on_progress:
            on_progress("read", 50, 100)
            on_progress("read", 100, 100)
            on_progress("parse_read", 10, 100)
            on_progress("parse", 50, 100)
            on_progress("parse_read", 90, 100)
            on_progress("parse", 100, 100)
            on_progress("threads", 50, 100)
        return {"drive": "C", "root": root, "mode": mode, "timed_out": False, "procs": {}, "threads": {}}

    with monkeypatch.context() as m:
        m.setattr(perf_probe, "run_perf_probe", _fake_run_perf_probe)
        sub = svc.hub.subscribe(client_kind="gui")
        try:
            r = svc.scheduler.dispatch("perf.start", {"root": "C:\\", "mode": "all", "save": False})
            assert r["ok"] is True
            _wait_idle(svc)
            while True:
                try:
                    msg = sub.get(timeout=0.05)
                except Exception:
                    break
                if msg and msg.event == "mft-proc-test-progress":
                    pcts.append(int(msg.payload.get("pct") or 0))
        finally:
            sub.close()

    assert len(pcts) >= 5
    assert pcts == sorted(pcts), f"progress regressed: {pcts}"

    # 5b) run_perf_probe 解析超时保留第一阶段测出的 read_s
    monkeypatch.setattr(perf_probe, "can_read_mft_volume", lambda _root: True)
    monkeypatch.setattr(perf_probe, "measure_mft_read_speed", lambda drive, evt, on_progress=None: (0.2, 1.5))

    def _slow_parse(drive, evt, on_progress=None):
        evt.wait(timeout=1.0)
        return (0.05, 4, 0, 0.0, 0.0)

    monkeypatch.setattr(perf_probe, "measure_mft_parse", _slow_parse)
    monkeypatch.setattr(perf_probe, "measure_dir_threads", lambda *_a, **_k: {})
    res_to = perf_probe.run_perf_probe("C:\\", mode="mft", save=False, timeout_s=0.03)
    assert res_to["timed_out"] is True
    assert res_to["procs"].get("timed_out") is True
    assert res_to["procs"].get("read_s") == 1.5


# 6. wipe_app_data 一并删除 .data-dir 指针文件；本地 HTTP 拦截跨源 CSRF 与非 JSON POST
def test_wipe_app_data_removes_pointer_and_csrf_blocked(tmp_path):
    from backend.service import create_backend_service
    from core import store

    # 切回正常指针模式（仍完全隔离在 conftest 设置的临时 WSMC_LOCAL_APPDATA 下）
    store._current_user = None
    store._storage_initialized = False
    store.initialize_storage()
    custom_parent = tmp_path / "custom_parent"
    custom_parent.mkdir()
    store.switch_data_root(str(custom_parent))
    ptr = store._pointer_path()
    assert ptr and os.path.isfile(ptr)

    res_wipe = store.wipe_app_data(delete_data=True)
    assert res_wipe["ok"] is True
    assert not os.path.exists(ptr)

    # HTTP CSRF 防护
    svc = create_backend_service(enable_trigger_engine=False, runtime_file=str(tmp_path / "rt.json"))
    port = svc.start()
    try:
        st_origin, _ = _http_post_raw(
            port,
            "/api/cmd/app.status",
            b"{}",
            {"Content-Type": "application/json", "Origin": "https://evil.example"},
        )
        assert st_origin == 403

        st_sec, _ = _http_post_raw(
            port,
            "/api/cmd/app.status",
            b"{}",
            {"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
        )
        assert st_sec == 403

        st_ct, _ = _http_post_raw(
            port,
            "/api/cmd/app.status",
            b'{"a":1}',
            {"Content-Type": "text/plain"},
        )
        assert st_ct == 415

        st_ok, body_ok = _http_post_raw(
            port,
            "/api/cmd/app.status",
            b"{}",
            {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
        )
        assert st_ok == 200 and body_ok["ok"] is True
    finally:
        svc.stop()


# 7. 存储错误文案本地化对齐 winmsgs，且 EventHub task_filter 严格过滤无 task_id 的全局广播
def test_storage_error_messages_localized_and_events_task_filter_strict(tmp_path, monkeypatch):
    from backend.events import EventHub
    from backend.service import create_backend_service
    from core import i18n, store

    i18n.set_lang("zh")
    svc = create_backend_service(enable_trigger_engine=False)

    monkeypatch.setattr(store, "snapshot_dir_writable", lambda _p: "permission")
    r_probe = svc.scheduler.dispatch("settings.probe_snapshot_dir", {"path": str(tmp_path)})
    assert r_probe["ok"] is False
    assert "permission" not in r_probe["error"]["message"]

    monkeypatch.setattr(
        store,
        "switch_data_root",
        lambda _p: (_ for _ in ()).throw(store.DataDirUnavailable(str(tmp_path), "inside_source")),
    )
    r_sw = svc.scheduler.dispatch("settings.switch_data_root", {"path": str(tmp_path)})
    assert r_sw["ok"] is False
    assert "inside_source" not in r_sw["error"]["message"]

    monkeypatch.setattr(
        store,
        "scan_legacy_conflicts",
        lambda _p: (_ for _ in ()).throw(store.DataDirUnavailable(str(tmp_path), "permission")),
    )
    r_leg = svc.scheduler.dispatch("settings.scan_legacy_conflicts", {"path": str(tmp_path)})
    assert r_leg["ok"] is False
    assert "旧数据文件夹无法读取" in r_leg["error"]["message"]

    # EventHub task_filter 严格过滤
    hub = EventHub()
    sub = hub.subscribe(client_kind="cli", task_filter="task-123")
    try:
        hub.emit("compare-changed", {"source": "gui"})  # 无 task_id，不应进入 task-123 订阅
        hub.emit("scan-done", {"task_id": "task-123", "ok": True})
        msg = sub.get(timeout=1.0)
        assert msg is not None
        assert msg.event == "scan-done"
    finally:
        sub.close()
