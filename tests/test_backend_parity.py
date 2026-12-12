"""唯一后端与旧版单进程 API 对齐及测试隔离安全的 TDD 回归测试集。

所有用例严格运行于 ``tmp_path`` 隔离环境，禁止硬编码本机路径与真实用户名。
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


def _http_json(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "X-Wsmc-Source": "gui", "X-Wsmc-Lang": "zh"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _make_pair_dbz(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str, str]:
    from core.compress import compress_db
    from core.models import Entry, SnapshotMeta
    from core.snapshot import write_snapshot

    scan_root = tmp_path / "scan_root"
    scan_root.mkdir(parents=True, exist_ok=True)
    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir(parents=True, exist_ok=True)

    old_db = str(tmp_path / "old_raw.db")
    new_db = str(tmp_path / "new_raw.db")
    old_meta = SnapshotMeta(root=str(scan_root), scanned_at=100.0, total_size=100, file_count=1, dir_count=1)
    new_meta = SnapshotMeta(root=str(scan_root), scanned_at=200.0, total_size=612, file_count=2, dir_count=1)
    write_snapshot(
        old_db,
        str(scan_root),
        [
            Entry(id=1, parent_id=None, name="", size=100, is_dir=True),
            Entry(id=2, parent_id=1, name="base.bin", size=100, is_dir=False),
        ],
        old_meta,
    )
    write_snapshot(
        new_db,
        str(scan_root),
        [
            Entry(id=1, parent_id=None, name="", size=612, is_dir=True),
            Entry(id=2, parent_id=1, name="base.bin", size=100, is_dir=False),
            Entry(id=3, parent_id=1, name="growth.bin", size=512, is_dir=False),
        ],
        new_meta,
    )

    old_dbz = compress_db(old_db, old_meta, dest_path=str(snap_dir / "old.dbz"))
    new_dbz = compress_db(new_db, new_meta, dest_path=str(snap_dir / "new.dbz"))
    return scan_root, old_dbz, new_dbz


def _wait_task_idle(svc, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if svc.scheduler.is_idle():
            return
        time.sleep(0.02)
    raise AssertionError("backend task did not finish in time")


# 1. compare.start_preheat / preheat_status 在 .dbz 上正常预热与状态查询
def test_compare_search_preheat_and_status_on_dbz(tmp_path):
    from backend.service import create_backend_service
    from core import store
    from core.compress import is_session_cached

    store.set_search_memory_index(True)
    _, old_dbz, new_dbz = _make_pair_dbz(tmp_path)

    svc = create_backend_service(enable_trigger_engine=False)
    sub = svc.hub.subscribe(client_kind="gui")
    try:
        r_open = svc.scheduler.dispatch("compare.open", {"old_path": old_dbz, "new_path": new_dbz})
        assert r_open["ok"] is True

        r_pre = svc.scheduler.dispatch("compare.start_preheat", {"old_path": old_dbz, "new_path": new_dbz})
        assert r_pre["ok"] is True
        assert r_pre["data"].get("status") in ("started", "ready")
        assert r_pre["data"].get("enabled") is True

        r_st = svc.scheduler.dispatch("compare.preheat_status", {"old_path": old_dbz, "new_path": new_dbz})
        assert r_st["ok"] is True
        assert r_st["data"].get("status") in ("started", "ready", "idle")
        assert r_st["data"].get("enabled") is True

        r_search = svc.scheduler.dispatch("compare.search", {"query": "growth"})
        assert r_search["ok"] is True
        assert r_search["data"]["total"] >= 1

        # 关闭会话后即使 temp_cleanup=False 也立即释放本次解压缓存
        store.set_temp_cleanup(False)
        r_close = svc.scheduler.dispatch("compare.close", {})
        assert r_close["ok"] is True
        assert not is_session_cached(old_dbz)
        assert not is_session_cached(new_dbz)
    finally:
        sub.close()
        svc._close_diff_locked(drop_decompress_cache=True)


# 2. 扫描参数尊重 compress_snapshots / use_mft / scan_workers / 按盘性能配置
def test_scan_respects_compress_use_mft_and_drive_perf_settings(tmp_path, monkeypatch):
    import backend.service as svc_mod
    from backend.service import create_backend_service
    from core import store

    target = tmp_path / "scan_target"
    target.mkdir()
    (target / "sample.dat").write_bytes(b"X" * 1024)

    store.set_compress_snapshots(True)
    store.set_use_mft(False)
    store.set_scan_workers(3)
    captured = {}

    def _fake_scan(**kwargs):
        captured.update(kwargs)
        snap = os.path.join(kwargs["out_dir"], "fake.dbz")
        pathlib.Path(snap).write_bytes(b"zip")
        return {"ok": True, "snapshot": {"path": snap, "compressed": True}, "elapsed_s": 0.1}

    monkeypatch.setattr(svc_mod, "run_isolated_scan", _fake_scan)
    svc = create_backend_service(enable_trigger_engine=False)
    res = svc.scheduler.dispatch("scan.start", {"root": str(target)})
    assert res["ok"] is True
    _wait_task_idle(svc)

    assert captured["compress"] is True
    assert captured["no_mft"] is True
    assert captured["workers"] == 3

    # 再验证 scan_worker.worker_main 收到 out_dir + compress=True 时不会被 else 分支强行覆盖成 False
    from backend.scan_worker import run_isolated_scan

    real_res = run_isolated_scan(
        root=str(target),
        out_dir=str(tmp_path / "out_snaps"),
        compress=True,
        no_mft=True,
        workers=2,
    )
    assert real_res["ok"] is True
    assert real_res["snapshot"]["compressed"] is True
    assert str(real_res["snapshot"]["path"]).lower().endswith(".dbz")


# 3. perf_probe 支持 mode="procs" 别名并携带 timeout_s，且 backend_client 用 mft
def test_perf_probe_mode_procs_alias_and_timeout_field(tmp_path, monkeypatch):
    from core import perf_probe

    bc_text = (REPO_ROOT / "web_shared" / "js" / "backend_client.js").read_text(encoding="utf-8")
    assert 'test_mft_procs: (root) => cmd("perf.start", { root: root || "", mode: "mft"' in bc_text

    monkeypatch.setattr(perf_probe, "can_read_mft_volume", lambda _r: False)
    with pytest.raises(PermissionError):
        perf_probe.run_perf_probe("C:\\", mode="procs", save=False, timeout_s=5.0)

    monkeypatch.setattr(
        perf_probe,
        "measure_dir_threads",
        lambda *_a, **_kw: {"points": [], "levels": []},
    )
    res = perf_probe.run_perf_probe("C:\\", mode="threads", save=False, timeout_s=42.0)
    assert res["timeout_s"] == 42


# 4. state-snapshot 中的 pending_ask 与前端字段对齐，且 answer_ask 不把 abort 变成 continue
def test_pending_ask_snapshot_matches_frontend_and_abort_never_continues():
    from backend.events import EventHub
    from backend.protocol import MODE_LONG_TASK
    from backend.scheduler import BackendScheduler

    hub = EventHub()
    sched = BackendScheduler(hub)
    answer_box = {}

    def _ask_job(ctx, _args):
        ans = ctx.ask_user("locks", {"procs": ["app.exe"], "root": "Z:\\demo", "attempt": 2})
        answer_box["ans"] = ans
        return {"ans": ans}

    sched.register("migrate.fake", MODE_LONG_TASK, _ask_job)
    sched.dispatch("migrate.fake", {})

    deadline = time.monotonic() + 2.0
    snap = None
    while time.monotonic() < deadline:
        st = sched.get_status()
        if st.get("pending_ask"):
            snap = st["pending_ask"]
            break
        time.sleep(0.01)

    assert snap is not None
    assert snap["askId"] == snap["ask_id"]
    assert snap["procs"] == ["app.exe"]
    assert snap["root"] == "Z:\\demo"
    assert snap["attempt"] == 2

    reply = sched.answer_ask(snap["askId"], "abort")
    assert reply["ok"] is True
    assert reply["data"]["action"] == "cancel"

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and "ans" not in answer_box:
        time.sleep(0.01)
    assert answer_box["ans"] == "cancel"


# 5. snapshots.read_infos 与 snapshots.delete_folder 字段与异常契约对齐
def test_snapshots_read_infos_and_delete_folder_contract(tmp_path):
    from backend.service import create_backend_service
    from core import store
    from core.models import Entry, SnapshotMeta
    from core.snapshot import write_snapshot

    store.create_snapshot_folder("work")
    snap_path = os.path.join(store.get_snapshot_dir(), "work", "s1.db")
    write_snapshot(
        snap_path,
        str(tmp_path),
        [
            Entry(id=1, parent_id=None, name="", size=10, is_dir=True),
            Entry(id=2, parent_id=1, name="a.txt", size=10, is_dir=False),
        ],
        SnapshotMeta(root=str(tmp_path), scanned_at=1.0, total_size=10, file_count=1, dir_count=1),
    )
    bad = tmp_path / "broken.db"
    bad.write_text("not sqlite", encoding="utf-8")

    svc = create_backend_service(enable_trigger_engine=False)
    r_info = svc.scheduler.dispatch("snapshots.read_infos", {"paths": [snap_path, str(bad)]})
    assert r_info["ok"] is True
    assert len(r_info["data"]["items"]) == 1
    assert len(r_info["data"]["errors"]) == 1

    r_del = svc.scheduler.dispatch(
        "snapshots.delete_folder",
        {"name": "work", "force": False, "permanent": False, "move_out": True},
    )
    assert r_del["ok"] is True
    assert r_del["data"]["count"] == 1
    assert r_del["data"]["permanent"] is False
    assert isinstance(r_del["data"]["renamed"], list)

    # 非法文件夹名应返回可读业务 error，而不是 500 ERR_INTERNAL
    r_bad_folder = svc.scheduler.dispatch("snapshots.create_folder", {"name": "..\\bad"})
    assert r_bad_folder["ok"] is False
    assert r_bad_folder["error"]["code"] != "INTERNAL_ERROR"
    assert r_bad_folder["error"]["message"]


# 6. compare.check_pending_paths 返回 allowed / rejected / truncated，支持 rel 与 rel_path
def test_compare_check_pending_paths_contract(tmp_path):
    from backend.service import create_backend_service
    from core import store

    root = tmp_path / "drive"
    root.mkdir()
    blocked_dir = root / "System32"
    blocked_dir.mkdir()
    store.set_delete_blacklist([str(blocked_dir)])

    svc = create_backend_service(enable_trigger_engine=False)
    res = svc.scheduler.dispatch(
        "compare.check_pending_paths",
        {
            "items": [
                {"root": str(root), "rel": "ok.txt", "name": "ok.txt"},
                {"root": str(root), "rel_path": "System32\\a.dll", "name": "a.dll"},
                {"root": str(root), "rel": "..\\escape", "name": "escape"},
            ]
        },
    )
    assert res["ok"] is True
    data = res["data"]
    assert data["ok"] is True
    assert data["truncated"] is False
    assert len(data["allowed"]) == 1
    assert len(data["rejected"]) == 2
    assert all(r.get("error") for r in data["rejected"])


# 7. compare.delete_path 对 GUI 通道校对活跃对比根与返回 recycled 字段，同时兼容 CLI 通道
def test_compare_delete_path_gui_session_guard_and_recycled_field(tmp_path):
    from backend.service import create_backend_service

    scan_root, old_dbz, new_dbz = _make_pair_dbz(tmp_path)
    target_file = scan_root / "growth.bin"
    target_file.write_bytes(b"Z" * 128)
    other_root = tmp_path / "other_root"
    other_root.mkdir()
    (other_root / "growth.bin").write_bytes(b"O" * 128)

    svc = create_backend_service(enable_trigger_engine=False)

    # GUI 空 root 直接删：拒绝 invalid_root
    r_empty_root = svc.scheduler.dispatch(
        "compare.delete_path",
        {"root": "", "rel_path": "growth.bin", "permanent": True},
        source="gui",
    )
    assert r_empty_root["ok"] is False
    assert r_empty_root["error"]["code"] == "invalid_root"

    svc.scheduler.dispatch("compare.open", {"old_path": old_dbz, "new_path": new_dbz})

    # GUI 跨盘根不匹配：拒绝 root_mismatch
    r_mismatch = svc.scheduler.dispatch(
        "compare.delete_path",
        {"root": str(other_root), "rel_path": "growth.bin", "permanent": True},
        source="gui",
    )
    assert r_mismatch["ok"] is False
    assert r_mismatch["error"]["code"] == "root_mismatch"
    assert (other_root / "growth.bin").exists()

    # GUI 正常删除：成功且带 recycled 字段
    r_ok = svc.scheduler.dispatch(
        "compare.delete_path",
        {"root": str(scan_root), "rel_path": "growth.bin", "permanent": True},
        source="gui",
    )
    assert r_ok["data"]["ok"] is True
    assert r_ok["data"]["recycled"] is False
    assert not target_file.exists()


# 8. settings 同步 applog 级别与脱敏、拦截写盘 error、补全 storage_status 与 warning 字段
def test_settings_log_sync_error_intercept_and_warnings(tmp_path, monkeypatch):
    from backend.service import create_backend_service
    from core import applog, store

    svc = create_backend_service(enable_trigger_engine=False)
    sub = svc.hub.subscribe(client_kind="gui")
    try:
        r_apply = svc.scheduler.dispatch("settings.apply", {"log_level": "ERROR", "log_sanitize": False})
        assert r_apply["ok"] is True
        assert applog.get_min_level() == "ERROR"
        assert applog.get_sanitize_enabled() is False

        # 模拟 settings.yaml 写盘失败返回 error 标记（不抛异常）
        monkeypatch.setattr(
            store,
            "apply_settings",
            lambda *_a, **_k: {"error": "settings_write_failed", "reason": "permission"},
        )
        r_fail = svc.scheduler.dispatch("settings.apply", {"scan_workers": 2})
        # 不得把写盘失败当 ok=True 返回或广播
        assert r_fail["ok"] is False
        assert r_fail["error"]["code"] == "settings_write_failed"
    finally:
        sub.close()
        applog.set_min_level(None)
        applog.set_sanitize_enabled(True)

    # storage_status 在自定义快照目录不可用时应返回 problem_path 与可读 message
    monkeypatch.setattr(
        store,
        "storage_status",
        lambda: {
            "ok": False,
            "snapshot_dir_unavailable": True,
            "path": str(tmp_path / "bad_snaps"),
            "app_data_dir": str(tmp_path / "appdata"),
            "reason": "permission",
        },
    )
    st = svc.scheduler.dispatch("settings.storage_status", {})["data"]
    assert st["problem_path"] == str(tmp_path / "bad_snaps")
    assert st["path"] == str(tmp_path / "appdata")
    assert st["message"]


# 9. 双进程模式下导出日志和打开快照目录走后端权威状态
def test_dual_process_export_log_and_open_snapshot_dir_use_backend(tmp_path, monkeypatch):
    from app.api import Api
    from backend.service import create_backend_service
    from core import applog, store

    applog.set_min_level("INFO")
    applog.clear()
    applog.info("BACKEND_UNIQUE_LOG_MARKER_991")
    custom_snap = tmp_path / "backend_snaps"
    custom_snap.mkdir()
    store.set_snapshot_dir(str(custom_snap))

    svc = create_backend_service(enable_trigger_engine=False, runtime_file=str(tmp_path / "rt.json"))
    port = svc.start()
    try:
        r_exp = svc.scheduler.dispatch("log.format_export", {})
        assert r_exp["ok"] is True
        assert "BACKEND_UNIQUE_LOG_MARKER_991" in r_exp["data"]["text"]

        # 模拟 GUI 独立进程本地内存处于另一份旧日志与旧目录
        api = Api()
        api.bind_backend(None, port=port, owns_backend=False)
        opened_dirs = []
        import app.api.settings as settings_api_mod

        monkeypatch.setattr(settings_api_mod.os, "startfile", lambda p: opened_dirs.append(p), raising=False)
        monkeypatch.setattr(store, "default_snapshot_dir", lambda: str(tmp_path / "stale_gui_snaps"))

        res_open = api.open_snapshot_dir()
        assert res_open["ok"] is True
        assert os.path.abspath(opened_dirs[0]) == os.path.abspath(str(custom_snap))

        # export_app_log 通过 HTTP 走后端 log.format_export，而非 GUI 本地过期的 applog
        from backend.protocol import MODE_DIRECT

        out_log = tmp_path / "exported.txt"
        import app.dialogs as dialogs_mod

        api._window = object()
        monkeypatch.setattr(dialogs_mod, "create_file_dialog", lambda *_a, **_k: [str(out_log)])
        svc.scheduler.register(
            "log.format_export",
            MODE_DIRECT,
            lambda _a: {"ok": True, "text": "BACKEND_HTTP_EXPORT_991\n"},
        )
        monkeypatch.setattr(applog, "format_export", lambda: "STALE_GUI_LOG")
        res_log = api.export_app_log()
        assert res_log["ok"] is True
        assert "BACKEND_HTTP_EXPORT_991" in out_log.read_text(encoding="utf-8")
    finally:
        svc.stop()


# 10. 迁移空间预检同步拒绝不污染历史、反查前置同步校验与成功后历史落账
def test_migrate_space_precheck_history_and_linkfind_history(tmp_path, monkeypatch):
    from backend.service import create_backend_service
    from core import fs_migrate

    src = tmp_path / "mig_src"
    src.mkdir()
    (src / "f.bin").write_bytes(b"1" * 100)
    dst = tmp_path / "mig_dst" / "mig_src"

    monkeypatch.setattr(fs_migrate, "free_space_ok", lambda *_a, **_k: False)
    svc = create_backend_service(enable_trigger_engine=False)
    r_mig = svc.scheduler.dispatch("migrate.start", {"source": str(src), "dest": str(dst)})
    assert r_mig["ok"] is False
    assert r_mig["error"]["code"] == "not_enough_space"

    hist = svc.scheduler.dispatch("links.history", {})["data"]["history"]
    assert not any(h.get("op") == "migrate" and h.get("code") == "not_enough_space" for h in hist)

    # linkfind 前置同步校验拒绝非法目录或空盘列表
    r_lf_bad = svc.scheduler.dispatch("linkfind.start", {"target": str(tmp_path / "missing_dir"), "mode": "scan"})
    assert r_lf_bad["ok"] is False

    r_lf_empty_drives = svc.scheduler.dispatch("linkfind.start", {"target": str(src), "mode": "scan", "drives": []})
    assert r_lf_empty_drives["ok"] is False

    _, old_dbz, _ = _make_pair_dbz(tmp_path)
    r_lf_ok = svc.scheduler.dispatch(
        "linkfind.start",
        {"target": str(src), "mode": "snapshot", "snapshot": old_dbz},
    )
    assert r_lf_ok["ok"] is True
    _wait_task_idle(svc)
    hist2 = svc.scheduler.dispatch("links.history", {})["data"]["history"]
    assert any(h.get("op") == "linkfind" and h.get("status") == "success" for h in hist2)


# 11. 停服时调用 clear_session_cache 清理整个会话期间的临时解压缓存
def test_shutdown_clears_all_session_decompress_cache(tmp_path, monkeypatch):
    import backend.service as svc_mod
    from backend.service import create_backend_service
    from core import store

    cleared = []
    monkeypatch.setattr(svc_mod, "clear_session_cache", lambda: cleared.append(True), raising=False)
    store.set_temp_cleanup(True)

    svc = create_backend_service(enable_trigger_engine=False, runtime_file=str(tmp_path / "rt.json"))
    svc.start()
    svc.stop()
    assert cleared == [True]


# 12. 子进程在设置 WSMC_LOCAL_APPDATA 后绝不穿透到真实用户目录
def test_subprocess_isolation_never_touches_real_localappdata(tmp_path):
    fake_home = tmp_path / "fake_home"
    fake_local = fake_home / "AppData" / "Local"
    fake_local.mkdir(parents=True)

    env = os.environ.copy()
    env["WSMC_HOME_DIR"] = str(fake_home)
    env["WSMC_LOCAL_APPDATA"] = str(fake_local)

    probe = "import json; from core import user_dirs; u = user_dirs.open_current_user(); print(json.dumps({'local': u.local_app_data, 'home': u.home_dir}))"
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert os.path.abspath(out["local"]) == os.path.abspath(str(fake_local))
    assert os.path.abspath(out["home"]) == os.path.abspath(str(fake_home))


# 13. compare.start_preheat 不传路径时复用活跃会话，无会话报 NO_ACTIVE_COMPARE
def test_compare_start_preheat_reuses_active_session_and_rejects_empty(tmp_path):
    from backend.service import create_backend_service
    from core import store

    store.set_search_memory_index(True)
    svc = create_backend_service(enable_trigger_engine=False)
    try:
        r_empty = svc.scheduler.dispatch("compare.start_preheat", {})
        assert r_empty["ok"] is False
        assert r_empty["error"]["code"] == "NO_ACTIVE_COMPARE"

        _, old_dbz, new_dbz = _make_pair_dbz(tmp_path)
        r_open = svc.scheduler.dispatch(
            "compare.open", {"old_path": old_dbz, "new_path": new_dbz}
        )
        assert r_open["ok"] is True
        assert "error" not in r_open["data"]

        r_pre = svc.scheduler.dispatch("compare.start_preheat", {})
        assert r_pre["ok"] is True
        assert "error" not in r_pre["data"]
        assert r_pre["data"].get("status") in ("started", "ready")
    finally:
        svc._close_diff_locked(drop_decompress_cache=True)


# 14. perf_probe 的 walk 别名与 migrate 的 trash/permanent 动作别名归一化
def test_perf_walk_alias_and_migrate_backup_action_aliases(tmp_path, monkeypatch):
    from backend.service import create_backend_service
    from core import fs_migrate, perf_probe

    # perf_probe.run_perf_probe 将 mode="walk" 归一化为 "threads"
    monkeypatch.setattr(
        perf_probe,
        "measure_dir_threads",
        lambda root, evt, on_progress=None: {"points": [[4, 1200.0]], "mem": [[4, 50.0]], "levels": [4]},
    )
    res_walk = perf_probe.run_perf_probe("C:\\", mode="walk", save=False)
    assert res_walk.get("mode") == "threads"
    assert res_walk.get("threads", {}).get("points") == [[4, 1200.0]]

    # migrate.start / migrate.remigrate 将 trash -> recycle、permanent -> purge
    captured_mig: list[str] = []
    captured_remig: list[str] = []

    src = tmp_path / "src_alias"
    src.mkdir()
    dst = tmp_path / "dst_alias" / "src_alias"
    monkeypatch.setattr(fs_migrate, "validate_migrate", lambda s, d: {"ok": True, "source": s, "dest": d})
    monkeypatch.setattr(fs_migrate, "free_space_ok", lambda *_a, **_k: True)
    monkeypatch.setattr(
        fs_migrate,
        "migrate_directory",
        lambda s, d, *, backup_action="keep", **_k: (
            captured_mig.append(backup_action) or {"ok": True, "source": s, "dest": d, "aside": "", "files": 1, "bytes": 1}
        ),
    )
    monkeypatch.setattr(fs_migrate, "register_link", lambda *_a, **_k: None)

    monkeypatch.setattr(
        fs_migrate,
        "validate_remigrate",
        lambda lnk, d: {"ok": True, "link": lnk, "old_target": str(src), "dest": d},
    )
    monkeypatch.setattr(
        fs_migrate,
        "remigrate_link",
        lambda lnk, d, *, old_target_action="keep", **_k: (
            captured_remig.append(old_target_action) or {"ok": True, "link": lnk, "target": d, "files": 1, "bytes": 1}
        ),
    )

    svc = create_backend_service(enable_trigger_engine=False)
    svc.scheduler.dispatch("migrate.start", {"source": str(src), "dest": str(dst), "backup_action": "trash"})
    _wait_task_idle(svc)
    svc.scheduler.dispatch("migrate.start", {"source": str(src), "dest": str(dst), "backup_action": "permanent"})
    _wait_task_idle(svc)
    svc.scheduler.dispatch("migrate.remigrate", {"link": str(src), "dest": str(dst), "old_target_action": "trash"})
    _wait_task_idle(svc)
    svc.scheduler.dispatch("migrate.remigrate", {"link": str(src), "dest": str(dst), "old_target_action": "permanent"})
    _wait_task_idle(svc)

    assert captured_mig == ["recycle", "purge"]
    assert captured_remig == ["recycle", "purge"]


# 15. 双进程下普通权限 GUI 连接管理员后端时窗口标题应显示管理员模式
def test_dual_process_window_title_reflects_backend_admin_state(monkeypatch):
    from app import bootstrap
    from app.api import Api
    from core import i18n

    i18n.set_lang("zh")
    monkeypatch.setattr(bootstrap, "_is_admin", lambda: False)
    api = Api()
    try:
        assert "非管理员模式" in bootstrap._window_title()
        api.sync_window_chrome({"is_admin": True})
        assert "管理员模式" in bootstrap._window_title()
        assert "非管理员模式" not in bootstrap._window_title()
    finally:
        api.sync_window_chrome({"is_admin": None})
    assert "非管理员模式" in bootstrap._window_title()


# 16. uninstall.wipe 必须同步停止定时触发引擎，防止数据删空后继续触发扫盘
def test_uninstall_wipe_stops_trigger_engine(tmp_path, monkeypatch):
    from backend.service import create_backend_service
    from core import store, win_task

    monkeypatch.setattr(win_task, "query_task_status", lambda: {"installed": False})
    monkeypatch.setattr(store, "wipe_app_data", lambda delete_data=True: {"ok": True, "removed": [], "errors": []})

    svc = create_backend_service(enable_trigger_engine=True, runtime_file=str(tmp_path / "rt.json"))
    svc.start()
    try:
        assert svc.trigger_engine is not None
        th = svc.trigger_engine._thread
        assert th is not None and th.is_alive()

        res = svc.scheduler.dispatch("uninstall.wipe", {"delete_data": True})
        assert res["ok"] is True
        assert res["data"].get("ok") is True
        assert svc.trigger_engine._thread is None
        assert not th.is_alive()
    finally:
        svc.stop()


# 17. compare.search 默认过滤 delta==0、include_unchanged=True 与单快照 browse 模式放行
def test_compare_search_include_unchanged_and_browse_mode(tmp_path):
    from backend.service import create_backend_service
    from core import store

    store.set_search_memory_index(True)
    _, old_dbz, new_dbz = _make_pair_dbz(tmp_path)

    svc = create_backend_service(enable_trigger_engine=False)
    try:
        # 对比模式：_make_pair_dbz 内有 base.bin(delta=0) 与 growth.bin(delta>0)
        r_def = svc.scheduler.dispatch(
            "compare.search",
            {"old_path": old_dbz, "new_path": new_dbz, "query": ".bin"},
        )
        assert r_def["ok"] is True
        assert r_def["data"]["include_unchanged"] is False
        assert [n["name"] for n in r_def["data"]["nodes"]] == ["growth.bin"]
        assert r_def["data"]["total"] == 1

        r_inc = svc.scheduler.dispatch(
            "compare.search",
            {"old_path": old_dbz, "new_path": new_dbz, "query": ".bin", "include_unchanged": True},
        )
        assert r_inc["ok"] is True
        assert r_inc["data"]["include_unchanged"] is True
        assert {n["name"] for n in r_inc["data"]["nodes"]} == {"growth.bin", "base.bin"}
        assert r_inc["data"]["total"] == 2

        # 单快照浏览模式（同快照）：不受 include_unchanged=False 限制
        r_browse = svc.scheduler.dispatch(
            "compare.search",
            {"old_path": new_dbz, "new_path": new_dbz, "query": ".bin", "include_unchanged": False},
        )
        assert r_browse["ok"] is True
        assert {n["name"] for n in r_browse["data"]["nodes"]} == {"growth.bin", "base.bin"}
        assert r_browse["data"]["total"] == 2
    finally:
        svc._close_diff_locked(drop_decompress_cache=True)


# 18. gui.keepalive 支持悬停暂停长会话续期，且严禁外部 CLI 伪造
def test_gui_keepalive_extends_pending_request_and_blocks_cli(tmp_path):
    import threading
    import time
    from backend.service import create_backend_service

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_keepalive.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    svc.start()
    sub = svc.hub.subscribe(client_kind="gui")
    try:
        # 1) 外部 CLI 通过 HTTP 调用 gui.keepalive 必须被 403 拦截
        req_cli = urllib.request.Request(
            f"http://127.0.0.1:{svc.port}/api/cmd/gui.keepalive",
            data=json.dumps({"req_id": "fake", "paused": True}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Wsmc-Source": "cli", "X-Wsmc-Lang": "zh"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_cli, timeout=5.0)
        assert exc_info.value.code == 403
        err_body = json.loads(exc_info.value.read().decode("utf-8"))
        assert err_body["error"]["code"] == "FORBIDDEN"

        # 2) gui.act 以短 timeout_s=0.5s 挂起，GUI 端通过 gui.keepalive 续期后在 0.75s 后回复仍成功
        out_holder: list[dict] = []

        def _run_act():
            res = svc.scheduler.dispatch(
                "gui.act",
                {"steps": [{"action": "point", "ref": "e1"}], "open_gui": False, "timeout_s": 0.5},
                source="cli",
            )
            out_holder.append(res)

        th = threading.Thread(target=_run_act, daemon=True)
        th.start()

        req_id = ""
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                ev = sub.get(timeout=0.05)
                if ev is not None and ev.event == "gui-request":
                    req_id = str(ev.payload.get("req_id") or "")
                    break
            except Exception:
                pass
        assert req_id

        # 续期 5 秒（原 timeout_s 只有 0.5s）
        req_ka = urllib.request.Request(
            f"http://127.0.0.1:{svc.port}/api/cmd/gui.keepalive",
            data=json.dumps({"req_id": req_id, "paused": True, "extend_s": 5.0}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Wsmc-Source": "gui",
                "X-Wsmc-Token": svc.gui_token,
                "X-Wsmc-Lang": "zh",
            },
            method="POST",
        )
        with urllib.request.urlopen(req_ka, timeout=5.0) as resp_ka:
            r_ka = json.loads(resp_ka.read().decode("utf-8"))
        assert r_ka["ok"] is True
        assert r_ka["data"]["matched"] is True
        assert r_ka["data"]["remaining_s"] >= 3.0

        # 超过原 0.5s 期限后仍未超时
        time.sleep(0.75)
        assert not out_holder, "gui.act 不应被原始 0.5s 短超时提前掐断"

        # 此时前端回执，正常完成
        r_rep = svc.scheduler.dispatch(
            "gui.reply",
            {"req_id": req_id, "result": {"ok": True, "interrupted": False, "completed_steps": 1, "results": [{"ok": True}]}},
            source="gui",
        )
        assert r_rep["ok"] is True
        th.join(timeout=3.0)
        assert out_holder and out_holder[0]["ok"] is True
        assert out_holder[0]["data"]["completed_steps"] == 1
    finally:
        sub.close()
        svc.stop()

