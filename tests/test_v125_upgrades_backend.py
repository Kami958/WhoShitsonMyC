"""1.2.5 后端升级专项测试：
- 需求 #2：区分全新用户与 <1.2.5 升级老用户的新版 UI 欢迎提示判定与 dismiss_v2_welcome 持久化；
- 需求 #4：计划任务运行态 running_runs、可真正中止（倒计时/扫盘/cancel_scan 互通）与 schedule_history.json 持久化及递增 run_id；
- 需求 #6：快照元信息 schedule_run_id 贯穿 .db / .dbz / 备注重写 / 独立子进程扫描与 snapshots.list 透出。
"""

from __future__ import annotations

import json
import os
import pathlib
import threading
import time
import urllib.error
import urllib.request

import pytest

import version
from core import schedule_history, schedules, store

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _http_json(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict]:
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class _FakeUser:
    def __init__(self, local_app: pathlib.Path) -> None:
        self.account = "tester"
        self.local_app_data = str(local_app)
        self.home_dir = str(local_app.parent)
        self.public_dir = str(local_app.parent)

    def accessible_dir(self, path: str) -> bool:
        return bool(path and os.path.isdir(path))


def _boot_storage_at(monkeypatch: pytest.MonkeyPatch, local_app: pathlib.Path) -> dict:
    monkeypatch.setattr(store.user_dirs, "open_current_user", lambda: _FakeUser(local_app))
    monkeypatch.setattr(store, "_app_data_root", "")
    monkeypatch.setattr(store, "_storage_initialized", False)
    monkeypatch.setattr(store, "_storage_ok", False)
    monkeypatch.setattr(store, "_storage_state", {})
    monkeypatch.setattr(store, "_current_user", None)
    monkeypatch.setattr(store, "_data_wiped", False)
    store._reset_settings_in_memory(lang="zh")
    return store.initialize_storage()


@pytest.fixture(autouse=True)
def _restore_store_after_test(tmp_path):
    yield
    store.set_data_root_for_tests(str(tmp_path / "_cleanup_root"))
    store._reset_settings_in_memory(lang="zh")


# ---------------------------------------------------------------------------
# 需求 #2：1.2.5 新版 UI 升级提示（新用户 vs 老用户判定）
# ---------------------------------------------------------------------------


def test_v2_welcome_fresh_new_user_never_prompts(tmp_path, monkeypatch):
    """全新用户（无 settings.yaml 且无历史快照/链接记录）绝不弹窗，不主动写盘且版本记为当前版。"""
    local_app = tmp_path / "local"
    local_app.mkdir()

    st = _boot_storage_at(monkeypatch, local_app)
    assert st["ok"] is True

    app_dir = local_app / store._APP_DIR_NAME
    assert not (app_dir / "settings.yaml").exists()

    d = store.settings_dict()
    assert d["should_show_v2_welcome"] is False
    assert d["ui_v2_welcome_seen"] is True
    assert d["last_app_version"] == version.__version__

    # 全新用户随后修改设置写盘再模拟重启，仍绝不弹窗
    store.set_theme("dark")
    assert (app_dir / "settings.yaml").is_file()

    st2 = _boot_storage_at(monkeypatch, local_app)
    assert st2["ok"] is True
    d2 = store.settings_dict()
    assert d2["should_show_v2_welcome"] is False
    assert d2["ui_v2_welcome_seen"] is True
    assert d2["last_app_version"] == version.__version__


def test_v2_welcome_legacy_user_without_version_prompts_and_dismiss_persists(tmp_path, monkeypatch):
    """老用户无版本字段的 settings.yaml 必弹；普通写盘不冲掉标记；dismiss 后重启永不复弹。"""
    from app.api import Api
    from backend.service import create_backend_service

    local_app = tmp_path / "local"
    app_dir = local_app / store._APP_DIR_NAME
    app_dir.mkdir(parents=True)
    (app_dir / "settings.yaml").write_text(
        "# WhoShitsOnMyC settings — old\ncommon:\n  lang: zh\n  scan_workers: 6\n",
        encoding="utf-8",
    )

    st = _boot_storage_at(monkeypatch, local_app)
    assert st["ok"] is True
    d = store.settings_dict()
    assert d["last_app_version"] == ""
    assert d["ui_v2_welcome_seen"] is False
    assert d["should_show_v2_welcome"] is True

    # 在用户关闭欢迎窗之前发生普通设置写盘（如记住窗口尺寸 / 修改线程数），不应冲掉待弹窗状态
    store.set_scan_workers(5)
    assert store.settings_dict()["should_show_v2_welcome"] is True

    # 模拟未点关闭直接重启：仍应弹出
    _boot_storage_at(monkeypatch, local_app)
    assert store.settings_dict()["should_show_v2_welcome"] is True

    # 通过后端 HTTP 接口 dismiss_v2_welcome 落盘
    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "rt_welcome.json"),
        enable_trigger_engine=False,
        enable_dir_watch=False,
    )
    svc.start()
    try:
        headers = {"X-Wsmc-Source": "gui", "X-Wsmc-Token": svc.gui_token}
        code, resp = _http_json(svc.port, "POST", "/api/cmd/settings.get", {}, headers=headers)
        assert code == 200 and resp["ok"] is True
        assert resp["data"]["should_show_v2_welcome"] is True

        code, dis = _http_json(
            svc.port, "POST", "/api/cmd/settings.dismiss_v2_welcome", {}, headers=headers
        )
        assert code == 200 and dis["ok"] is True
        assert dis["data"]["should_show_v2_welcome"] is False
        assert dis["data"]["ui_v2_welcome_seen"] is True
        assert dis["data"]["last_app_version"] == version.__version__
    finally:
        svc.stop()

    # 再次模拟重启：永久不再弹窗
    _boot_storage_at(monkeypatch, local_app)
    d_after = store.settings_dict()
    assert d_after["should_show_v2_welcome"] is False
    assert d_after["ui_v2_welcome_seen"] is True
    assert d_after["last_app_version"] == version.__version__

    # 桌面直连 Api.dismiss_v2_welcome 同样可用
    api = Api()
    api_res = api.dismiss_v2_welcome()
    assert api_res["ok"] is True
    assert api_res["should_show_v2_welcome"] is False


def test_v2_welcome_legacy_user_below_125_vs_125_and_v1_switch(tmp_path, monkeypatch):
    """< 1.2.5 老用户弹窗；>= 1.2.5 不弹；已切回 v1 的老用户不弹。"""
    local_app = tmp_path / "local"
    app_dir = local_app / store._APP_DIR_NAME
    app_dir.mkdir(parents=True)
    cfg = app_dir / "settings.yaml"

    # 1) 1.2.4 老配置 -> 弹
    cfg.write_text(
        '# WhoShitsOnMyC settings\nwsmc_version: "1.2.4"\ncommon:\n  lang: zh\n',
        encoding="utf-8",
    )
    _boot_storage_at(monkeypatch, local_app)
    assert store.settings_dict()["last_app_version"] == "1.2.4"
    assert store.settings_dict()["should_show_v2_welcome"] is True

    # 2) 老用户已切回 v1 -> 不弹
    store.apply_settings({"ui_version": "v1"})
    assert store.settings_dict()["should_show_v2_welcome"] is False
    _boot_storage_at(monkeypatch, local_app)
    assert store.settings_dict()["ui_version"] == "v1"
    assert store.settings_dict()["should_show_v2_welcome"] is False

    # 3) 已是 1.2.5 配置 -> 不弹
    cfg.write_text(
        '# WhoShitsOnMyC settings\nwsmc_version: "1.2.5"\ncommon:\n  lang: zh\nui:\n  ui_version: v2\n',
        encoding="utf-8",
    )
    _boot_storage_at(monkeypatch, local_app)
    assert store.settings_dict()["should_show_v2_welcome"] is False


def test_v2_welcome_legacy_user_with_snapshots_or_links_without_settings_yaml(tmp_path, monkeypatch):
    """没有 settings.yaml 但已有旧快照或 links.json 历史痕迹的老用户应弹窗，dismiss 后不复弹。"""
    local_app = tmp_path / "local"
    app_dir = local_app / store._APP_DIR_NAME
    (app_dir / "snapshots").mkdir(parents=True)
    (app_dir / "snapshots" / "legacy.db").write_bytes(b"old")

    _boot_storage_at(monkeypatch, local_app)
    assert store.settings_dict()["should_show_v2_welcome"] is True

    store.dismiss_v2_welcome()
    _boot_storage_at(monkeypatch, local_app)
    assert store.settings_dict()["should_show_v2_welcome"] is False

    # 仅存在 links.json 的老用户同样识别为老用户
    local_app2 = tmp_path / "local2"
    app_dir2 = local_app2 / store._APP_DIR_NAME
    app_dir2.mkdir(parents=True)
    (app_dir2 / "links.json").write_text("[]", encoding="utf-8")
    _boot_storage_at(monkeypatch, local_app2)
    assert store.settings_dict()["should_show_v2_welcome"] is True

    # 无 settings.yaml 但仅含 1.2.5 新增的 schedule_history.json：不应被误判为 <1.2.5 老用户
    local_app3 = tmp_path / "local3"
    app_dir3 = local_app3 / store._APP_DIR_NAME
    app_dir3.mkdir(parents=True)
    (app_dir3 / "schedule_history.json").write_text(
        '{"version": 1, "next_run_id": 2, "items": []}', encoding="utf-8"
    )
    _boot_storage_at(monkeypatch, local_app3)
    assert store.settings_dict()["should_show_v2_welcome"] is False
    assert store.settings_dict()["ui_v2_welcome_seen"] is True


# ---------------------------------------------------------------------------
# 需求 #4：计划任务触发历史持久化 + 递增 run_id + 真正中止
# ---------------------------------------------------------------------------


def test_schedule_history_persistence_cap_and_monotonic_run_id(tmp_path):
    """触发历史持久化倒序最多 200 条；清空历史后 next_run_id 绝不回退；孤儿 running 自动收口。"""
    store.set_data_root_for_tests(str(tmp_path))
    store._reset_settings_in_memory(lang="zh")

    snap_file = tmp_path / "demo.dbz"
    snap_file.write_bytes(b"ok")

    r1 = schedule_history.start_run(
        task_id="rule-a",
        path="C:\\",
        trigger_type="threshold",
        trigger_kind="free_below",
        trigger_detail="剩余空间 7.29 GB < 阈值 10 GB",
    )
    assert r1["run_id"] == 1
    assert r1["status"] == "running"

    r1_done = schedule_history.finish_run(
        1,
        status="ok",
        elapsed_s=3.45,
        snapshot_path=str(snap_file),
    )
    assert r1_done is not None
    assert r1_done["status"] == "ok"
    assert r1_done["snapshot_path"] == str(snap_file)

    r2 = schedule_history.start_run(
        task_id="rule-b",
        path="D:\\Work",
        trigger_kind="time",
        mode="daily",
        trigger_detail="每天 03:00 定时扫描",
    )
    assert r2["run_id"] == 2
    assert r2["trigger_type"] == "daily"

    # 不在 active_run_ids 集合中的孤儿 running 在查询时自动收口为 cancelled
    listed = schedule_history.list_history(limit=50, active_run_ids=set())
    assert listed["total"] == 2
    assert [it["run_id"] for it in listed["items"]] == [2, 1]
    assert listed["items"][0]["status"] == "cancelled"
    assert listed["items"][1]["snapshot_exists"] is True

    # 删除快照文件后，snapshot_exists 动态变为 False
    snap_file.unlink()
    listed2 = schedule_history.list_history(limit=50, active_run_ids=set())
    assert listed2["items"][1]["snapshot_exists"] is False

    # 写入超过 200 条时仅保留最近 200 条
    for i in range(205):
        rec = schedule_history.start_run(
            task_id="rule-bulk",
            path="C:\\",
            trigger_type="interval",
            trigger_detail=f"run {i}",
        )
        schedule_history.finish_run(rec["run_id"], status="ok", elapsed_s=0.1)
    bulk_list = schedule_history.list_history(limit=250)
    assert bulk_list["total"] == schedule_history.MAX_HISTORY_ITEMS
    assert len(bulk_list["items"]) == schedule_history.MAX_HISTORY_ITEMS
    highest_before_clear = bulk_list["items"][0]["run_id"]
    assert highest_before_clear == 207

    # 清空历史后条目归零，但 next_run_id 绝不回退
    cleared = schedule_history.clear_history()
    assert cleared["cleared"] == schedule_history.MAX_HISTORY_ITEMS
    assert cleared["next_run_id"] == highest_before_clear + 1
    assert schedule_history.list_history()["items"] == []

    r_after = schedule_history.start_run(
        task_id="rule-after",
        path="C:\\",
        trigger_type="cron",
        trigger_detail="清空后的新任务",
    )
    assert r_after["run_id"] == highest_before_clear + 1


def test_schedule_run_running_state_and_cancel_endpoints(tmp_path, monkeypatch):
    """计划任务在倒计时与扫描中均暴露 running_runs，并可通过 cancel_schedule_run / cancel_scan 真实中止。"""
    import backend.service as service_mod
    from app.api import Api
    from backend.service import create_backend_service

    store.set_data_root_for_tests(str(tmp_path / "appdata"))
    store._reset_settings_in_memory(lang="zh")

    target = tmp_path / "scan_root"
    target.mkdir()
    (target / "file.txt").write_text("hello", encoding="utf-8")

    rule = schedules.add_rule({"root": str(target), "kind": "free_below", "threshold_gb": 10})

    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "rt_sched_cancel.json"),
        enable_trigger_engine=False,
        enable_dir_watch=False,
    )
    svc.start()
    try:
        headers = {"X-Wsmc-Source": "gui", "X-Wsmc-Token": svc.gui_token}

        # 1) 订阅一个假 GUI 通道让倒计时生效，并在倒计时阶段用 schedules.cancel_run(run_id) 中止
        sub = svc.hub.subscribe(client_kind="gui")
        try:
            disp = svc.scheduler.dispatch(
                "scan.start",
                {
                    "root": str(target),
                    "countdown_s": 10,
                    "trigger_kind": "free_below",
                    "trigger_type": "threshold",
                    "trigger_detail": "剩余空间 7.29 GB < 阈值 10 GB",
                    "schedule_id": rule["id"],
                },
                source="schedule",
            )
            assert disp["ok"] is True

            # 等待 running_runs 出现
            deadline = time.monotonic() + 3.0
            running = []
            while time.monotonic() < deadline:
                code, body = _http_json(svc.port, "POST", "/api/cmd/schedules.list", {}, headers=headers)
                assert code == 200 and body["ok"] is True
                running = body["data"].get("running_runs") or []
                if running:
                    break
                time.sleep(0.05)

            assert len(running) == 1
            run1_id = running[0]["run_id"]
            assert run1_id == 1
            assert running[0]["task_id"] == rule["id"]
            assert running[0]["path"] == str(target)
            assert running[0]["trigger_type"] == "threshold"
            assert "7.29 GB" in running[0]["reason"]
            assert running[0]["phase"] == "countdown"

            # /api/status 同步暴露 running_schedule_runs
            st_code, st_body = _http_json(svc.port, "GET", "/api/status", headers=headers)
            assert st_code == 200
            assert len(st_body["data"]["running_schedule_runs"]) == 1

            # 按 run_id 中止
            c_code, c_body = _http_json(
                svc.port,
                "POST",
                "/api/cmd/schedules.cancel_run",
                {"run_id": run1_id},
                headers=headers,
            )
            assert c_code == 200 and c_body["ok"] is True
            assert c_body["data"]["cancelled"] is True
            assert c_body["data"]["run_ids"] == [run1_id]

            # 远小于 10 秒即彻底退出，无残留运行态
            idle_deadline = time.monotonic() + 3.0
            while not svc.scheduler.is_idle() and time.monotonic() < idle_deadline:
                time.sleep(0.03)
            assert svc.scheduler.is_idle() is True

            h_code, h_body = _http_json(
                svc.port, "POST", "/api/cmd/schedules.history", {"limit": 20}, headers=headers
            )
            assert h_code == 200 and h_body["ok"] is True
            assert h_body["data"]["items"][0]["run_id"] == run1_id
            assert h_body["data"]["items"][0]["status"] == "cancelled"

            # 验证 SSE 流发出了 schedule-countdown（带 run_id）与 schedule-run-updated
            seen_events: list[tuple[str, dict]] = []
            while True:
                try:
                    msg = sub.get(timeout=0.02)
                except Exception:  # noqa: BLE001
                    break
                if msg is None:
                    break
                seen_events.append((msg.event, msg.payload))
            countdown_ev = next((p for ev, p in seen_events if ev == "schedule-countdown"), None)
            assert countdown_ev is not None
            assert countdown_ev["run_id"] == run1_id
            assert countdown_ev["task_id"] == rule["id"]
            assert "7.29 GB" in countdown_ev["reason"]
            run_updated_actions = [p.get("action") for ev, p in seen_events if ev == "schedule-run-updated"]
            assert "started" in run_updated_actions
            assert "cancelling" in run_updated_actions
            assert "finished" in run_updated_actions
        finally:
            sub.close()

        # 2) 进入实际扫描阶段后，不传 run_id 调用 schedules.cancel_run 真实触发 cancel_event 中止
        scan_entered = threading.Event()
        scan_saw_cancel = threading.Event()

        def _fake_blocking_scan(*, cancel_event=None, **_kwargs):
            scan_entered.set()
            if cancel_event is not None and cancel_event.wait(timeout=5.0):
                scan_saw_cancel.set()
                return {"ok": False, "cancelled": True}
            return {"ok": True, "snapshot": {}}

        monkeypatch.setattr(service_mod, "run_isolated_scan", _fake_blocking_scan)

        disp2 = svc.scheduler.dispatch(
            "scan.start",
            {
                "root": str(target),
                "countdown_s": 0,
                "trigger_kind": "time",
                "trigger_type": "daily",
                "trigger_detail": "每天 03:00 定时扫描",
                "schedule_id": rule["id"],
            },
            source="schedule",
        )
        assert disp2["ok"] is True
        assert scan_entered.wait(timeout=3.0)

        code2, list2 = _http_json(svc.port, "POST", "/api/cmd/schedules.list", {}, headers=headers)
        assert code2 == 200
        assert len(list2["data"]["running_runs"]) == 1
        assert list2["data"]["running_runs"][0]["run_id"] == 2
        assert list2["data"]["running_runs"][0]["phase"] == "scanning"

        # 显式传入非正整数 / 布尔 / 非法 run_id 必须拒绝为 INVALID_ARGS，绝不误取消运行中任务
        for bad_val in (0, -1, True, "abc"):
            b_code, b_body = _http_json(
                svc.port,
                "POST",
                "/api/cmd/schedules.cancel_run",
                {"run_id": bad_val},
                headers=headers,
            )
            assert b_code == 400 and b_body["ok"] is False
            assert b_body["error"]["code"] == "INVALID_ARGS"
        assert not scan_saw_cancel.is_set()

        # 桌面直连 Api 转发失败信封时完整透传 error 与 code，不丢失错误文案
        api_err = Api()
        api_err._backend = svc
        bad_api_res = api_err.cancel_schedule_run(0)
        assert bad_api_res["ok"] is False
        assert bad_api_res.get("code") == "INVALID_ARGS"
        assert bad_api_res.get("error")

        c_code2, c_body2 = _http_json(
            svc.port, "POST", "/api/cmd/schedules.cancel_run", {}, headers=headers
        )
        assert c_code2 == 200 and c_body2["data"]["cancelled"] is True
        assert scan_saw_cancel.wait(timeout=3.0)

        idle_deadline = time.monotonic() + 3.0
        while not svc.scheduler.is_idle() and time.monotonic() < idle_deadline:
            time.sleep(0.03)
        assert svc.scheduler.is_idle() is True

        # 3) 通过 /api/control/cancel（即 cancel_scan）同样能取消计划任务
        scan_entered.clear()
        scan_saw_cancel.clear()
        disp3 = svc.scheduler.dispatch(
            "scan.start",
            {"root": str(target), "countdown_s": 0, "schedule_id": rule["id"]},
            source="schedule",
        )
        assert disp3["ok"] is True
        assert scan_entered.wait(timeout=3.0)
        cc_code, cc_body = _http_json(svc.port, "POST", "/api/control/cancel", {}, headers=headers)
        assert cc_code == 200 and cc_body["ok"] is True
        assert scan_saw_cancel.wait(timeout=3.0)
        idle_deadline = time.monotonic() + 3.0
        while not svc.scheduler.is_idle() and time.monotonic() < idle_deadline:
            time.sleep(0.03)
        assert svc.scheduler.is_idle() is True

        # 4) 验证桌面桥接 Api 与清空历史后递增编号不回退
        api = Api()
        api._backend = svc
        hist_api = api.list_schedule_history(10)
        assert [it["run_id"] for it in hist_api["items"]] == [3, 2, 1]
        clr_api = api.clear_schedule_history()
        assert clr_api["ok"] is True and clr_api["cleared"] == 3 and clr_api["next_run_id"] == 4
        assert api.list_schedule_history(10)["items"] == []
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# 需求 #6：快照元信息 schedule_run_id 全链路透出与旧快照兼容
# ---------------------------------------------------------------------------


def test_snapshot_schedule_run_id_roundtrip_db_dbz_and_legacy_compat(tmp_path):
    """schedule_run_id 在 .db / .dbz / 备注修改后均无损保留，手动与老快照向后兼容为 None。"""
    from core.scanner import scan_to_snapshot
    from core.snapshots_store import (
        publish_snapshot_staging,
        reserve_snapshot_staging,
        set_note,
        snapshot_info,
    )

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("abc", encoding="utf-8")

    # 1) 未压缩 .db（带 schedule_run_id）
    db_path = str(tmp_path / "auto_run.db")
    meta = scan_to_snapshot(
        str(src), db_path, no_mft=True, trigger_kind="free_below", schedule_run_id=12
    )
    assert meta.schedule_run_id == 12
    info = snapshot_info(db_path, base_dir=str(tmp_path))
    d = info.to_dict()
    assert d["schedule_run_id"] == 12
    assert d["trigger_kind"] == "free_below"
    assert d["auto_source"] == "free_below"

    # 2) 压缩 .dbz + 备注更新后 schedule_run_id 依然无损保留
    out_dir = tmp_path / "snaps"
    out_dir.mkdir()
    staging, final_db = reserve_snapshot_staging(str(src), out_dir=str(out_dir))
    meta2 = scan_to_snapshot(
        str(src), staging, no_mft=True, trigger_kind="time", schedule_run_id=25
    )
    final_path, compressed, _warn = publish_snapshot_staging(
        staging, final_db, meta2, compress=True
    )
    assert compressed is True
    assert snapshot_info(final_path, base_dir=str(out_dir)).to_dict()["schedule_run_id"] == 25

    set_note(final_path, "每周归档")
    info_after_note = snapshot_info(final_path, base_dir=str(out_dir)).to_dict()
    assert info_after_note["note"] == "每周归档"
    assert info_after_note["schedule_run_id"] == 25
    assert info_after_note["auto_source"] == "time"

    # 3) 兼容旧快照（无 schedule_run_id，仅保留 trigger_kind="free_below"）
    legacy_db = str(tmp_path / "legacy_auto.db")
    scan_to_snapshot(str(src), legacy_db, no_mft=True, trigger_kind="free_below")
    legacy_info = snapshot_info(legacy_db, base_dir=str(tmp_path)).to_dict()
    assert legacy_info["schedule_run_id"] is None
    assert legacy_info["trigger_kind"] == "free_below"
    assert legacy_info["auto_source"] == "free_below"


def test_backend_scheduled_scan_e2e_writes_schedule_run_id_into_snapshot(tmp_path):
    """端到端真实独立子进程计划任务扫描：产出快照透出 schedule_run_id，清空历史后新快照编号继续递增。"""
    from backend.service import create_backend_service

    store.set_data_root_for_tests(str(tmp_path / "appdata"))
    store._reset_settings_in_memory(lang="zh")
    store.set_compress_snapshots(True)

    target = tmp_path / "target_dir"
    target.mkdir()
    (target / "demo.bin").write_bytes(b"x" * 2048)

    rule = schedules.add_rule({"root": str(target), "kind": "free_below", "threshold_gb": 10})

    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "rt_e2e_sched.json"),
        enable_trigger_engine=False,
        enable_dir_watch=False,
    )
    svc.start()
    try:
        headers = {"X-Wsmc-Source": "gui", "X-Wsmc-Token": svc.gui_token}

        def _run_scheduled_once() -> None:
            disp = svc.scheduler.dispatch(
                "scan.start",
                {
                    "root": str(target),
                    "countdown_s": 0,
                    "no_mft": True,
                    "trigger_kind": "free_below",
                    "trigger_type": "threshold",
                    "trigger_detail": "剩余空间 8.50 GB < 阈值 10 GB",
                    "schedule_id": rule["id"],
                },
                source="schedule",
            )
            assert disp["ok"] is True
            deadline = time.monotonic() + 30.0
            while not svc.scheduler.is_idle() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert svc.scheduler.is_idle() is True

        _run_scheduled_once()

        st_h, h_body = _http_json(
            svc.port, "POST", "/api/cmd/schedules.history", {"limit": 10}, headers=headers
        )
        assert st_h == 200 and h_body["ok"] is True
        items = h_body["data"]["items"]
        assert len(items) == 1
        assert items[0]["run_id"] == 1
        assert items[0]["status"] == "ok"
        assert items[0]["snapshot_exists"] is True
        snap1_path = items[0]["snapshot_path"]
        assert os.path.isfile(snap1_path)

        st_s, s_body = _http_json(svc.port, "POST", "/api/cmd/snapshots.list", {}, headers=headers)
        assert st_s == 200 and s_body["ok"] is True
        snaps = s_body["data"]
        snap1 = next(x for x in snaps if os.path.abspath(x["path"]) == os.path.abspath(snap1_path))
        assert snap1["schedule_run_id"] == 1
        assert snap1["auto_source"] == "free_below"

        # 清空历史后再跑一次：新快照 run_id 必须为 2（绝不复用 1）
        st_c, c_body = _http_json(
            svc.port, "POST", "/api/cmd/schedules.history_clear", {}, headers=headers
        )
        assert st_c == 200 and c_body["data"]["next_run_id"] == 2

        _run_scheduled_once()
        st_h2, h_body2 = _http_json(
            svc.port, "POST", "/api/cmd/schedules.history", {"limit": 10}, headers=headers
        )
        assert st_h2 == 200
        assert h_body2["data"]["items"][0]["run_id"] == 2
        snap2_path = h_body2["data"]["items"][0]["snapshot_path"]

        st_s2, s_body2 = _http_json(svc.port, "POST", "/api/cmd/snapshots.list", {}, headers=headers)
        assert st_s2 == 200
        snap2 = next(
            x for x in s_body2["data"] if os.path.abspath(x["path"]) == os.path.abspath(snap2_path)
        )
        assert snap2["schedule_run_id"] == 2
    finally:
        svc.stop()
