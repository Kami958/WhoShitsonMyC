"""阶段二验收测试（TDD）：自动快照定时任务引擎、二元唯一校验、空间阈值触发与快照来源标记。

覆盖：
1. `core/schedules.py` 规则模型与持久化：
   - 支持两种触发类型：`time`（interval 每隔 N 小时 / daily 每天 HH:MM / weekly 每周星期几 HH:MM）
     与 `free_below`（剩余空间小于 X GB 时扫描一次）。
   - 严格二元唯一约束：同一规范化路径 + 同一规范化规则禁止重复添加/修改，
     同一路径不同阈值（如 <10 GB 与 <5 GB）允许共存。
2. `backend/trigger_engine.py` 后台触发引擎：
   - `time` 规则到点判定（interval / daily / weekly），触发后记录上次触发时间防同分钟重复触发。
   - `free_below` 规则单次边沿触发：高于阈值武装 → 跌破阈值触发 1 次 → 保持低于阈值不重复刷屏 →
     恢复至阈值以上重新武装 → 再次跌破重新触发；同路径 <10 GB 与 <5 GB 两条独立触发互不干扰。
   - 后端忙碌时跳过本次触发，不排队、不撞车。
   - 触发扫描时向 `scan.start` 传入 `source="schedule"`、`countdown_s=10`、`trigger_kind`。
3. 快照元信息 `trigger_kind` 贯穿 `.db` 与 `.dbz` 读写与 `SnapshotInfo`，旧快照默认为空串。
4. 后端 HTTP 动作：`schedules.list`、`schedules.add`、`schedules.update`、`schedules.toggle`、`schedules.delete`。
5. 前端设置页「定时」页签、添加/编辑表单、快照列表来源角标与全部 JS 语法校验。
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import subprocess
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


# ---------------------------------------------------------------------------
# 1. 规则存储与二元唯一校验
# ---------------------------------------------------------------------------


def test_schedules_crud_and_binary_uniqueness(tmp_path, monkeypatch):
    from core import schedules, store

    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    assert schedules.list_rules() == []

    # 添加定时任务（每天 03:00）
    r1 = schedules.add_rule(
        {
            "root": r"C:\\",
            "kind": "time",
            "mode": "daily",
            "hour": 3,
            "minute": 0,
            "enabled": True,
        }
    )
    assert r1["id"]
    assert r1["kind"] == "time"

    # 同路径 + 同规则（哪怕路径大小写/尾部斜杠不同）必须被二元唯一拦截
    with pytest.raises(schedules.DuplicateScheduleError):
        schedules.add_rule(
            {
                "root": "c:/",
                "kind": "time",
                "mode": "daily",
                "hour": 3,
                "minute": 0,
            }
        )

    # 同路径不同阈值（<10 GB 与 <5 GB）允许并存
    r2 = schedules.add_rule(
        {"root": r"C:\\", "kind": "free_below", "threshold_gb": 10}
    )
    r3 = schedules.add_rule(
        {"root": r"C:\\", "kind": "free_below", "threshold_gb": 5}
    )
    assert r2["id"] != r3["id"]
    assert len(schedules.list_rules()) == 3

    # 再次添加 <10 GB 重复拦截
    with pytest.raises(schedules.DuplicateScheduleError):
        schedules.add_rule(
            {"root": r"C:\\", "kind": "free_below", "threshold_gb": 10}
        )

    # 更新 r3 成与 r2 相同规则也必须被二元唯一拦截
    with pytest.raises(schedules.DuplicateScheduleError):
        schedules.update_rule(
            r3["id"],
            {"root": r"C:\\", "kind": "free_below", "threshold_gb": 10},
        )

    # 停用与删除
    toggled = schedules.toggle_rule(r2["id"], False)
    assert toggled["enabled"] is False
    assert schedules.delete_rule(r3["id"]) is True
    assert len(schedules.list_rules()) == 2


# ---------------------------------------------------------------------------
# 2. 触发引擎判定逻辑（定时 + 空间低于阈值单次边沿触发 + 忙碌跳过）
# ---------------------------------------------------------------------------


def test_trigger_engine_time_and_free_below_edge_and_busy_skip(tmp_path, monkeypatch):
    from core import schedules, store
    from backend.trigger_engine import TriggerEngine

    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    scan_dir = tmp_path / "watch_root"
    scan_dir.mkdir()

    r_daily = schedules.add_rule(
        {
            "root": str(scan_dir),
            "kind": "time",
            "mode": "daily",
            "hour": 9,
            "minute": 30,
            "enabled": True,
        }
    )
    r_10g = schedules.add_rule(
        {"root": str(scan_dir), "kind": "free_below", "threshold_gb": 10, "enabled": True}
    )
    r_5g = schedules.add_rule(
        {"root": str(scan_dir), "kind": "free_below", "threshold_gb": 5, "enabled": True}
    )

    dispatched: list[tuple[str, dict, str]] = []
    busy_flag = {"busy": False}
    fake_free_gb = {"val": 20.0}

    def fake_dispatch(action: str, args: dict, *, source: str = "schedule"):
        dispatched.append((action, dict(args), source))
        return {"ok": True, "data": {"started": True}}

    eng = TriggerEngine(
        dispatch_fn=fake_dispatch,
        is_idle_fn=lambda: not busy_flag["busy"],
        free_bytes_fn=lambda _p: int(fake_free_gb["val"] * (1024**3)),
    )

    # 1) 09:29 且剩余 20 GB：不触发
    t_0929 = datetime.datetime(2026, 11, 28, 9, 29, 10)
    eng.evaluate_once(now_dt=t_0929)
    assert dispatched == []

    # 2) 09:30：触发 daily 定时，带 countdown_s=10 与 trigger_kind="time"
    t_0930 = datetime.datetime(2026, 11, 28, 9, 30, 5)
    eng.evaluate_once(now_dt=t_0930)
    assert len(dispatched) == 1
    assert dispatched[0][0] == "scan.start"
    assert dispatched[0][1]["countdown_s"] == 10
    assert dispatched[0][1]["trigger_kind"] == "time"
    assert dispatched[0][2] == "schedule"

    # 同一分钟内再次轮询不重复触发
    eng.evaluate_once(now_dt=datetime.datetime(2026, 11, 28, 9, 30, 45))
    assert len(dispatched) == 1

    # 3) 剩余空间跌到 8 GB：仅触发 r_10g 一次，不触发 r_5g
    fake_free_gb["val"] = 8.0
    eng.evaluate_once(now_dt=datetime.datetime(2026, 11, 28, 9, 35, 0))
    assert len(dispatched) == 2
    assert dispatched[1][1]["trigger_kind"] == "free_below"
    assert dispatched[1][1]["schedule_id"] == r_10g["id"]

    # 仍维持 8 GB 不重复刷屏
    eng.evaluate_once(now_dt=datetime.datetime(2026, 11, 28, 9, 36, 0))
    assert len(dispatched) == 2

    # 4) 继续跌到 4 GB：触发 r_5g 一次（与 r_10g 互不冲突）
    fake_free_gb["val"] = 4.0
    eng.evaluate_once(now_dt=datetime.datetime(2026, 11, 28, 9, 37, 0))
    assert len(dispatched) == 3
    assert dispatched[2][1]["schedule_id"] == r_5g["id"]

    # 5) 空间恢复到 12 GB 后再跌回 9 GB：r_10g 重新武装并再次触发
    fake_free_gb["val"] = 12.0
    eng.evaluate_once(now_dt=datetime.datetime(2026, 11, 28, 9, 38, 0))
    assert len(dispatched) == 3
    fake_free_gb["val"] = 9.0
    eng.evaluate_once(now_dt=datetime.datetime(2026, 11, 28, 9, 39, 0))
    assert len(dispatched) == 4
    assert dispatched[3][1]["schedule_id"] == r_10g["id"]

    # 6) 后端忙碌时跳过触发
    busy_flag["busy"] = True
    eng.evaluate_once(now_dt=datetime.datetime(2026, 11, 29, 9, 30, 5))
    assert len(dispatched) == 4
    _ = r_daily


# ---------------------------------------------------------------------------
# 3. 快照元信息 trigger_kind 写入与读取（.db 与 .dbz 均支持）
# ---------------------------------------------------------------------------


def test_snapshot_trigger_kind_roundtrip_db_and_dbz(tmp_path):
    from core.scanner import scan_to_snapshot
    from core.snapshots_store import publish_snapshot_staging, reserve_snapshot_staging, snapshot_info

    root = tmp_path / "src"
    root.mkdir()
    (root / "hello.txt").write_text("world", encoding="utf-8")

    # 1) 未压缩 .db（定时触发）
    db_path = str(tmp_path / "snap_time.db")
    meta = scan_to_snapshot(str(root), db_path, no_mft=True, trigger_kind="time")
    assert meta.trigger_kind == "time"
    info = snapshot_info(db_path)
    assert info.trigger_kind == "time"
    assert info.to_dict()["trigger_kind"] == "time"

    # 2) 压缩 .dbz（空间阈值触发）
    out_dir = tmp_path / "snaps_z"
    out_dir.mkdir()
    staging, final_db = reserve_snapshot_staging(str(root), out_dir=str(out_dir))
    meta2 = scan_to_snapshot(str(root), staging, no_mft=True, trigger_kind="free_below")
    final_path, compressed, _warn = publish_snapshot_staging(
        staging, final_db, meta2, compress=True
    )
    assert compressed is True
    info2 = snapshot_info(final_path, base_dir=str(out_dir))
    assert info2.trigger_kind == "free_below"


# ---------------------------------------------------------------------------
# 4. 后端 HTTP 动作（增删改查 + 重复拒绝）
# ---------------------------------------------------------------------------


def test_backend_schedule_http_actions(tmp_path, monkeypatch):
    from core import store
    from backend.service import create_backend_service

    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    target = tmp_path / "target"
    target.mkdir()

    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "rt_sched.json"),
    )
    svc.start()
    try:
        st, body = _http_json(svc.port, "POST", "/api/cmd/schedules.list", {})
        assert st == 200 and body["ok"] is True and body["data"]["rules"] == []

        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/schedules.add",
            {"root": str(target), "kind": "time", "mode": "interval", "hours": 6},
        )
        assert st == 200 and body["ok"] is True
        rid = body["data"]["rule"]["id"]

        # 重复添加同路径 + 同规则必须报错
        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/schedules.add",
            {"root": str(target), "kind": "time", "mode": "interval", "hours": 6},
        )
        assert body["ok"] is False
        assert body["error"]["code"] == "DUPLICATE_SCHEDULE"

        st, body = _http_json(
            svc.port, "POST", "/api/cmd/schedules.toggle", {"id": rid, "enabled": False}
        )
        assert st == 200 and body["ok"] is True and body["data"]["rule"]["enabled"] is False

        st, body = _http_json(svc.port, "POST", "/api/cmd/schedules.delete", {"id": rid})
        assert st == 200 and body["ok"] is True
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# 5. 前端设置页「定时」页签、快照来源角标与 JS 语法校验
# ---------------------------------------------------------------------------


def test_frontend_schedule_tab_and_snap_badge():
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert 'id="scheduleBtn"' in html
    assert 'id="scheduleOverlay"' in html
    assert 'data-settings-tab="schedule"' not in html
    assert 'data-settings-pane="schedule"' not in html
    assert 'id="schedAddBtn"' in html
    assert 'id="schedList"' in html

    snaps_js = (REPO_ROOT / "web" / "js" / "snapshots.js").read_text(encoding="utf-8")
    assert "snap-auto-tag" in snaps_js

    for rel in (
        "web_shared/js/backend_client.js",
        "web/js/settings.js",
        "web/js/snapshots.js",
        "web_shared/js/app.js",
        "web_shared/js/i18n.js",
    ):
        p = REPO_ROOT / rel
        r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
        assert r.returncode == 0, f"{rel} 语法错误: {r.stderr}"


def test_schedule_interval_units_minute_hour_day_and_equivalence(tmp_path, monkeypatch):
    """间隔周期支持 minute / hour / day，等价间隔（如 60 分钟与 1 小时）识别为重复并正确触发。"""
    import datetime
    from core import schedules, store
    from backend.trigger_engine import TriggerEngine

    monkeypatch.setattr(store, "_app_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(schedules, "_schedules_path", lambda: str(tmp_path / "schedules.json"))
    watch = tmp_path / "watch"
    watch.mkdir()

    # 校验范围
    with pytest.raises(schedules.ScheduleError):
        schedules.normalize_rule_payload(
            {"root": str(watch), "kind": "time", "mode": "interval", "interval_unit": "minute", "interval_value": 4}
        )
    with pytest.raises(schedules.ScheduleError):
        schedules.normalize_rule_payload(
            {"root": str(watch), "kind": "time", "mode": "interval", "interval_unit": "day", "interval_value": 400}
        )

    # 10 分钟与 2 天正常创建，且 60 分钟与 1 小时判定等价去重
    r_min = schedules.add_rule(
        {"root": str(watch), "kind": "time", "mode": "interval", "interval_unit": "minute", "interval_value": 10}
    )
    assert r_min["interval_unit"] == "minute" and r_min["interval_value"] == 10 and r_min["interval_minutes"] == 10
    r_day = schedules.add_rule(
        {"root": str(watch), "kind": "time", "mode": "interval", "interval_unit": "day", "interval_value": 2}
    )
    assert r_day["interval_minutes"] == 2880

    schedules.add_rule(
        {"root": str(watch), "kind": "time", "mode": "interval", "interval_unit": "hour", "interval_value": 1}
    )
    with pytest.raises(schedules.ScheduleError) as dup:
        schedules.add_rule(
            {"root": str(watch), "kind": "time", "mode": "interval", "interval_unit": "minute", "interval_value": 60}
        )
    assert dup.value.code == "DUPLICATE_SCHEDULE"

    # 触发引擎判定 10 分钟规则
    fired: list[str] = []
    engine = TriggerEngine(
        dispatch_fn=lambda action, args, *, source="schedule": fired.append(args.get("schedule_id")) or {"ok": True},
        is_idle_fn=lambda: True,
    )
    rules = schedules.list_rules()
    base_ts = max(float(r["created_at"]) for r in rules)
    # 过去 11 分钟：10 分钟规则触发，2 天和 1 小时不触发
    engine.evaluate_once(now_dt=datetime.datetime.fromtimestamp(base_ts + 11 * 60))
    assert fired == [r_min["id"]]
