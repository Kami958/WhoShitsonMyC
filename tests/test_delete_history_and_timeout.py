"""删除日志持久化（delete_history.json）与 CLI 确认弹窗超时配置（cli_confirm_timeout）单测。"""

from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path

import pytest

from backend.danger_confirm import CLI_DANGER_ACTIONS, DEFAULT_CONFIRM_TIMEOUT_S
from backend.service import create_backend_service
from core import delete_history, store


def _post_json(port: int, path: str, body: dict, *, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers=hdrs,
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


@pytest.fixture()
def isolated_data_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    local_app = tmp_path / "local_app"
    local_app.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setenv("WSMC_RUNTIME_FILE", str(tmp_path / "WhoShitsOnMyC.runtime.json"))
    monkeypatch.setenv("WSMC_INSTALL_FILE", str(tmp_path / "WhoShitsOnMyC.install.json"))
    monkeypatch.setattr(
        store.user_dirs,
        "open_current_user",
        lambda: store.user_dirs.CurrentUser(
            account="test_user",
            local_app_data=str(local_app),
            home_dir=str(tmp_path),
            public_dir=str(tmp_path),
        ),
    )
    monkeypatch.setattr(store, "_app_data_root", "")
    monkeypatch.setattr(store, "_storage_initialized", False)
    monkeypatch.setattr(store, "_storage_ok", False)
    monkeypatch.setattr(store, "_data_wiped", False)
    delete_history._clear_history_recovery()
    store.initialize_storage()
    yield tmp_path
    delete_history._clear_history_recovery()


def test_delete_history_persistence_filter_cap_corrupt_and_clear(isolated_data_env: Path, monkeypatch: pytest.MonkeyPatch):
    """删除日志持久化到数据文件夹，支持过滤、上限裁剪、损坏备份恢复与清空。"""
    assert delete_history.list_history()["items"] == []

    delete_history.append_entries(
        [
            {
                "source": "gui",
                "op": "single",
                "mode": "recycle",
                "status": "ok",
                "path": r"C:\Temp\a.log",
                "root": r"C:\\",
                "rel_path": r"Temp\a.log",
                "size": 1024,
            },
            {
                "source": "cli",
                "op": "batch",
                "mode": "permanent",
                "status": "failed",
                "path": r"C:\Temp\locked.dat",
                "root": r"C:\\",
                "rel_path": r"Temp\locked.dat",
                "size": 4096,
                "batch_id": "batch-1",
                "code": "busy:locked.dat",
                "error": "文件正被占用",
            },
        ]
    )

    log_file = Path(delete_history.history_file_path())
    assert log_file.is_file()
    assert log_file.name == "delete_history.json"
    raw = json.loads(log_file.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert len(raw["items"]) == 2
    # 最新条目在前
    assert raw["items"][0]["source"] == "cli"
    assert raw["items"][0]["status"] == "failed"

    # 多维过滤查询
    res_cli = delete_history.list_history(source="cli", status="failed", mode="permanent", query="locked")
    assert res_cli["total"] == 2
    assert res_cli["matched"] == 1
    assert res_cli["items"][0]["code"] == "busy:locked.dat"

    # 上限裁剪
    monkeypatch.setattr(delete_history, "MAX_DELETE_HISTORY", 3)
    delete_history.append_entries(
        [
            {"source": "cli", "mode": "recycle", "status": "ok", "path": r"C:\Temp\c.txt"},
            {"source": "cli", "mode": "recycle", "status": "ok", "path": r"C:\Temp\d.txt"},
        ]
    )
    after_cap = delete_history.list_history(limit=10)
    assert after_cap["total"] == 3
    assert after_cap["items"][0]["path"] == r"C:\Temp\d.txt"

    # 损坏 JSON 自动备份并恢复
    log_file.write_text("{corrupt-json", encoding="utf-8")
    recovered = delete_history.list_history()
    assert recovered["items"] == []
    rec_info = delete_history.history_recovery()
    assert rec_info is not None and rec_info["backup"] and os.path.isfile(rec_info["backup"])

    # 恢复后允许继续写入并清空
    delete_history.record_entry({"source": "gui", "mode": "recycle", "status": "ok", "path": r"C:\Temp\after.txt"})
    assert delete_history.list_history()["total"] == 1
    cleared = delete_history.clear_history()
    assert cleared["ok"] is True and cleared["cleared"] == 1
    assert delete_history.list_history()["total"] == 0


def test_backend_delete_records_history_and_guards_cli_clear(isolated_data_env: Path):
    """GUI/CLI 单条与批量删除（成功与失败）均持久化写入删除日志，且 CLI 清空需高危确认。"""
    work_root = isolated_data_env / "sandbox"
    work_root.mkdir()
    f1 = work_root / "one.txt"
    f1.write_bytes(b"hello-world")
    f2 = work_root / "two.txt"
    f2.write_bytes(b"abcde")
    protected = work_root / "keep.txt"
    protected.write_bytes(b"safe")

    store.set_delete_blacklist([{"path": str(protected), "mode": "exact"}])
    store.set_cli_auto_approve_danger(False)

    confirm_reqs = []

    def fake_danger_confirm(req):
        confirm_reqs.append(req)
        if req.action == "delete.clear_history":
            return "cancelled"
        return "confirmed"

    svc = create_backend_service(
        runtime_file=str(isolated_data_env / "rt.json"),
        enable_trigger_engine=False,
        enable_dir_watch=False,
        danger_confirmer=fake_danger_confirm,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    svc.start()
    try:
        gui_hdr = {"X-Wsmc-Source": "gui", "X-Wsmc-Token": svc.gui_token}
        cli_hdr = {"X-Wsmc-Source": "cli"}

        # 1) CLI 单条删除（成功）
        st, body = _post_json(
            svc.port,
            "/api/cmd/compare.delete_path",
            {"root": str(work_root), "rel_path": "one.txt", "permanent": True},
            headers=cli_hdr,
        )
        assert st == 200 and body["ok"] is True and body["data"]["ok"] is True
        assert not f1.exists()

        # 2) GUI 单条删除命中白名单（失败）
        st, body = _post_json(
            svc.port,
            "/api/cmd/compare.delete_path",
            {"root": str(work_root), "rel_path": "keep.txt", "permanent": True},
            headers=gui_hdr,
        )
        assert body["ok"] is False and body["error"]["code"] == "blacklist"
        assert protected.exists()

        # 3) CLI 批量删除（1 成功 + 1 不存在失败）
        st, body = _post_json(
            svc.port,
            "/api/cmd/delete.start_batch",
            {
                "root": str(work_root),
                "items": [{"rel_path": "two.txt", "size": 5}, {"rel_path": "missing.txt"}],
                "permanent": True,
            },
            headers=cli_hdr,
        )
        assert st == 200 and body["ok"] is True
        # 等待批量长任务落盘完成
        import time

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            hist_st, hist_body = _post_json(svc.port, "/api/cmd/delete.history", {"limit": 50}, headers=cli_hdr)
            if hist_st == 200 and hist_body["data"]["total"] >= 4:
                break
            time.sleep(0.05)

        hist_st, hist_body = _post_json(svc.port, "/api/cmd/delete.history", {"limit": 50}, headers=cli_hdr)
        assert hist_st == 200 and hist_body["ok"] is True
        items = hist_body["data"]["items"]
        assert hist_body["data"]["total"] == 4
        assert any(i["rel_path"] == "one.txt" and i["source"] == "cli" and i["status"] == "ok" and i["size"] == 11 for i in items)
        assert any(i["rel_path"] == "keep.txt" and i["source"] == "gui" and i["status"] == "failed" and i["code"] == "blacklist" for i in items)
        assert any(i["rel_path"] == "two.txt" and i["op"] == "batch" and i["status"] == "ok" for i in items)
        assert any(i["rel_path"] == "missing.txt" and i["op"] == "batch" and i["status"] == "failed" and i["code"] == "missing" for i in items)

        # 4) 外部 CLI 清空删除日志必须触发高危确认，且拒绝时不被清空
        assert "delete.clear_history" in CLI_DANGER_ACTIONS
        st_clr, body_clr = _post_json(svc.port, "/api/cmd/delete.clear_history", {}, headers=cli_hdr)
        assert st_clr == 403 and body_clr["ok"] is False
        assert any(r.action == "delete.clear_history" for r in confirm_reqs)
        assert delete_history.list_history()["total"] == 4

        # 5) GUI 清空删除日志直接成功
        st_gui_clr, body_gui_clr = _post_json(svc.port, "/api/cmd/delete.clear_history", {}, headers=gui_hdr)
        assert st_gui_clr == 200 and body_gui_clr["data"]["cleared"] == 4
        assert delete_history.list_history()["total"] == 0
    finally:
        svc.stop()


def test_cli_confirm_timeout_default_180_and_configurable(isolated_data_env: Path):
    """CLI 告警确认窗默认超时 180 秒，且支持在设置项调整并实时传入风险/高危确认窗。"""
    assert DEFAULT_CONFIRM_TIMEOUT_S == 180
    assert store.get_cli_confirm_timeout() == 180
    assert store.settings_dict()["cli_confirm_timeout"] == 180

    # 修改并持久化 + 边界夹紧校验
    out = store.apply_settings({"cli_confirm_timeout": 240})
    assert out["cli_confirm_timeout"] == 240
    store._cli_confirm_timeout = 180
    store.reload_settings_from_disk()
    assert store.get_cli_confirm_timeout() == 240

    # 超界自动夹紧在 [15, 600]
    assert store.set_cli_confirm_timeout(5) == 15
    assert store.set_cli_confirm_timeout(9999) == 600
    assert store.set_cli_confirm_timeout(240) == 240

    # 后端实际弹窗请求与超时报错动态携带当前设置值（240 秒）
    seen_safety = []
    seen_danger = []

    def fake_safety(req):
        seen_safety.append(req.timeout_s)
        return {"decision": "accepted", "dont_remind": False}

    def fake_danger(req):
        seen_danger.append(req.timeout_s)
        return "timeout"

    svc = create_backend_service(
        runtime_file=str(isolated_data_env / "rt_timeout.json"),
        enable_trigger_engine=False,
        enable_dir_watch=False,
        safety_risk_confirmer=fake_safety,
        danger_confirmer=fake_danger,
    )
    svc.start()
    try:
        st, body = _post_json(
            svc.port,
            "/api/cmd/settings.reset",
            {},
            headers={"X-Wsmc-Source": "cli", "X-Wsmc-Lang": "zh"},
        )
        assert st == 408 and body["ok"] is False
        assert seen_safety == [240]
        assert seen_danger == [240]
        assert "240 秒" in body["error"]["message"]
    finally:
        svc.stop()

    # 恢复默认回到 180 秒
    store.reset_settings_to_defaults(lang="zh")
    assert store.get_cli_confirm_timeout() == 180

    # 兼容整值浮点（如 180.0 / 240.0）
    assert store.set_cli_confirm_timeout(240.0) == 240
    assert store.get_cli_confirm_timeout() == 240


def test_delete_history_recovery_clear_wipe_and_nan_guards(isolated_data_env: Path, monkeypatch: pytest.MonkeyPatch):
    """损坏恢复后清空/追加清除恢复标志、clear_history 捕获 OSError、卸载后不重建目录、过滤 NaN。"""
    import math

    log_file = Path(delete_history.history_file_path(create_dir=True))
    log_file.write_text("{corrupt", encoding="utf-8")
    assert delete_history.list_history()["items"] == []
    assert delete_history.history_recovery() is not None

    # clear_history 成功后必须清除恢复标志
    clr_res = delete_history.clear_history()
    assert clr_res["ok"] is True
    assert delete_history.history_recovery() is None

    # 再次损坏 -> append_entries 成功覆写后也应清除恢复标志
    log_file.write_text("{corrupt2", encoding="utf-8")
    assert delete_history.list_history()["items"] == []
    assert delete_history.history_recovery() is not None
    saved = delete_history.record_entry({"source": "gui", "status": "ok", "path": r"C:\Temp\good.txt", "ts": math.nan})
    assert saved is not None
    assert math.isfinite(saved["ts"]) and saved["ts"] > 0
    assert delete_history.history_recovery() is None

    # clear_history 遭遇 OSError 时返回结构化错误而非抛未捕获异常
    def _boom(*_a, **_kw):
        raise OSError("disk read-only")

    monkeypatch.setattr(delete_history, "_save_unlocked", _boom)
    err_res = delete_history.clear_history()
    assert err_res["ok"] is False
    assert "disk read-only" in err_res["error"]
    monkeypatch.undo()

    # wipe_app_data 之后（_data_wiped=True），追加删除日志不得重建已清空的数据目录
    app_dir = Path(store.app_base_dir_path())
    wipe = store.wipe_app_data(delete_data=True)
    assert wipe["ok"] is True
    assert not app_dir.exists()
    assert delete_history.record_entry({"source": "cli", "status": "ok", "path": r"C:\Temp\after_wipe.txt"}) is None
    assert not app_dir.exists()


def test_backend_blacklist_not_bypassed_on_storage_fail_and_link_backup_events(isolated_data_env: Path, monkeypatch: pytest.MonkeyPatch):
    """存储探测失败不降级白名单、非法 limit 不报 500、清除日志超时返回 408、迁移删除发完整进度与终态事件、CompareMixin 同步事件。"""
    import time
    from types import SimpleNamespace
    from app.api.compare import CompareMixin
    from core import fs_migrate

    work_root = isolated_data_env / "sandbox2"
    work_root.mkdir()
    kept = work_root / "kept.txt"
    kept.write_bytes(b"stay")
    del_ok = work_root / "ok.txt"
    del_ok.write_bytes(b"bye")

    store.set_delete_blacklist([{"path": str(kept), "mode": "exact"}])
    store.set_cli_auto_approve_danger(False)

    # 1) CompareMixin.delete_path 记日志并发射 delete-history-updated
    emitted_cm = []

    class _DummyCompare(CompareMixin):
        def __init__(self):
            self._diff = SimpleNamespace(new_meta=SimpleNamespace(root=str(work_root)))

        def _emit(self, event, payload=None):
            emitted_cm.append((event, payload))

    cm = _DummyCompare()
    res_bad = cm.delete_path("", "ok.txt", False)
    assert res_bad["code"] == "invalid_root"
    assert any(ev == "delete-history-updated" for ev, _ in emitted_cm)
    emitted_cm.clear()
    res_ok = cm.delete_path(str(work_root), "ok.txt", True)
    assert res_ok.get("ok") is True
    assert any(ev == "delete-history-updated" for ev, _ in emitted_cm)

    # 2) storage_status().ok 为 False 时不得绕过白名单
    monkeypatch.setattr(store, "storage_status", lambda: {"ok": False, "reason": "permission"})

    def _danger_cb(req):
        if req.action == "delete.clear_history":
            return "timeout"
        return "confirmed"

    svc = create_backend_service(
        runtime_file=str(isolated_data_env / "rt_events.json"),
        enable_trigger_engine=False,
        enable_dir_watch=False,
        danger_confirmer=_danger_cb,
        safety_risk_confirmer=lambda _r: {"decision": "accepted", "dont_remind": False},
    )
    events = []
    sub = svc.hub.subscribe(client_kind="gui")
    svc.start()
    try:
        cli_hdr = {"X-Wsmc-Source": "cli"}
        st_bl, body_bl = _post_json(
            svc.port,
            "/api/cmd/compare.delete_path",
            {"root": str(work_root), "rel_path": "kept.txt", "permanent": True},
            headers=cli_hdr,
        )
        assert body_bl["ok"] is False and body_bl["error"]["code"] == "blacklist"
        assert kept.exists()

        # 3) delete.history 非法 limit 不报 500
        st_lim, body_lim = _post_json(
            svc.port,
            "/api/cmd/delete.history",
            {"limit": "not-an-int"},
            headers=cli_hdr,
        )
        assert st_lim == 200 and body_lim["ok"] is True

        # 4) delete.clear_history 确认窗超时返回 408
        st_to, body_to = _post_json(svc.port, "/api/cmd/delete.clear_history", {}, headers=cli_hdr)
        assert st_to == 408 and body_to["ok"] is False

        # 5) migrate.delete_link_backup / migrate.delete_old_target 发射带 kind/path/permanent 的 progress 和 done 事件
        bkp_dir = isolated_data_env / "bkp_dir"
        bkp_dir.mkdir()
        (bkp_dir / "f.bin").write_bytes(b"123")
        old_dir = isolated_data_env / "old_dir"
        old_dir.mkdir()
        (old_dir / "g.bin").write_bytes(b"456")
        link_p = str(isolated_data_env / "fake_junc")
        fs_migrate.register_link(link_p, str(isolated_data_env / "cur_t"), str(bkp_dir), files=1, bytes_=3)
        fs_migrate.set_link_old_target(link_p, str(old_dir))

        st_bkp, body_bkp = _post_json(
            svc.port,
            "/api/cmd/migrate.delete_link_backup",
            {"link": link_p, "permanent": True},
            headers=cli_hdr,
        )
        assert st_bkp == 200 and body_bkp["ok"] is True

        st_old, body_old = _post_json(
            svc.port,
            "/api/cmd/migrate.delete_old_target",
            {"link": link_p, "permanent": True},
            headers=cli_hdr,
        )
        assert st_old == 200 and body_old["ok"] is True

        # 失败分支也必须发射 link-backup-done(ok=False)
        protected_bkp = isolated_data_env / "protected_bkp"
        protected_bkp.mkdir()
        link_p2 = str(isolated_data_env / "fake_junc_2")
        fs_migrate.register_link(link_p2, str(isolated_data_env / "cur_t2"), str(protected_bkp), files=0, bytes_=0)
        monkeypatch.setattr(
            "backend.service.fs_delete.delete_guarded",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("locked")),
        )
        st_fail, body_fail = _post_json(
            svc.port,
            "/api/cmd/migrate.delete_link_backup",
            {"link": link_p2, "permanent": True},
            headers=cli_hdr,
        )
        assert body_fail["ok"] is False

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                msg = sub.get(timeout=0.05)
            except Exception:
                break
            if msg is not None:
                events.append((msg.event, msg.payload))

        prog_evs = [p for ev, p in events if ev == "link-backup-progress"]
        done_evs = [p for ev, p in events if ev == "link-backup-done"]
        assert any(p.get("kind") == "delbackup" and p.get("path") == str(bkp_dir) and p.get("permanent") is True for p in prog_evs)
        assert any(p.get("kind") == "deloldtarget" and p.get("path") == str(old_dir) and p.get("permanent") is True for p in prog_evs)
        assert any(p.get("kind") == "delbackup" and p.get("link") == link_p and p.get("ok") is True for p in done_evs)
        assert any(p.get("kind") == "deloldtarget" and p.get("link") == link_p and p.get("ok") is True for p in done_evs)
        assert any(p.get("kind") == "delbackup" and p.get("link") == link_p2 and p.get("ok") is False for p in done_evs)
    finally:
        sub.close()
        svc.stop()

    # 6) switch_data_root 迁移 delete_history.json 并清空恢复态
    delete_history.record_entry({"source": "cli", "status": "ok", "path": r"C:\Temp\before_switch.txt"})
    new_root = isolated_data_env / "switched_root"
    new_root.mkdir()
    sw = store.switch_data_root(str(new_root))
    assert sw["app_data_dir"]
    assert delete_history.list_history()["total"] >= 1
    assert delete_history.history_recovery() is None
