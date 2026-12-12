"""v1.2.1 新需求 TDD 回归测试。

覆盖：
1. 生产级扫描阶段耗时（walk / mft / compress / total）与进度 scan_mode 实时上报；
2. 定时任务下次触发时间精确计算（interval / daily / weekly / free_below）与托盘任务状态格式化；
3. 删除操作（单条 delete_path 与批量 delete.start_batch）广播 paths-deleted 事件以同步对比树临时删除标记。
"""

from __future__ import annotations

import datetime
import os
import queue
import time


def _wait_idle(svc, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if svc.scheduler.is_idle():
            return
        time.sleep(0.02)
    raise AssertionError("scheduler did not become idle in time")


def _drain_events(sub, target_event: str, *, timeout: float = 4.0) -> list[dict]:
    found: list[dict] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rem = max(0.05, deadline - time.monotonic())
        try:
            msg = sub.get(timeout=min(0.25, rem))
        except queue.Empty:
            if found:
                break
            continue
        if msg.event == target_event:
            found.append(dict(msg.payload or {}))
            break
    return found


def test_scan_timings_walk_and_compress(tmp_path):
    from backend.scan_worker import run_isolated_scan

    src = tmp_path / "data"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_bytes(b"hello" * 64)
    (src / "sub" / "b.bin").write_bytes(b"x" * 2048)
    out_dir = tmp_path / "snaps"
    out_dir.mkdir()

    progs: list[dict] = []
    res1 = run_isolated_scan(
        root=str(src),
        out_dir=str(out_dir),
        no_mft=True,
        compress=False,
        on_progress=lambda p: progs.append(dict(p)),
    )
    assert res1["ok"] is True
    assert "timings" in res1 and isinstance(res1["timings"], dict)
    tm1 = res1["timings"]
    assert tm1["mode"] == "walk"
    assert tm1["walk_s"] >= 0.0
    assert tm1["compress_s"] == 0.0
    assert tm1["compressed"] is False
    assert tm1["total_s"] >= 0.0
    assert any(p.get("scan_mode") == "walk" for p in progs)

    res2 = run_isolated_scan(
        root=str(src),
        out_dir=str(out_dir),
        no_mft=True,
        compress=True,
    )
    assert res2["ok"] is True
    tm2 = res2["timings"]
    assert tm2["mode"] == "walk"
    assert tm2["compressed"] is True
    assert tm2["compress_s"] >= 0.0
    assert tm2["total_s"] >= 0.0


def test_scan_timings_mft_meta_fields(monkeypatch, tmp_path):
    from backend import service as svc_mod
    from backend.service import create_backend_service
    from core.models import SnapshotMeta
    from core.snapshot import SnapshotWriter, read_meta

    # SnapshotMeta 具备运行时阶段统计字段，且不影响快照 SQLite 读写兼容性
    meta = SnapshotMeta(
        root=str(tmp_path),
        scanned_at=1700000000.0,
        scan_mode="mft",
        mft_read_s=0.42,
        mft_parse_s=1.18,
        walk_s=0.0,
    )
    assert meta.scan_mode == "mft"
    assert meta.mft_read_s == 0.42
    assert meta.mft_parse_s == 1.18
    assert meta.walk_s == 0.0

    db_file = tmp_path / "compat.db"
    with SnapshotWriter(str(db_file), root=str(tmp_path)) as writer:
        writer.finalize(meta)
    loaded = read_meta(str(db_file))
    assert loaded.root == str(tmp_path)

    # BackendService._task_scan 必须把 timings 透传到 scan-done 事件与返回值
    fake_timings = {
        "mode": "mft",
        "mft_read_s": 0.35,
        "mft_parse_s": 0.85,
        "walk_s": 0.0,
        "compress_s": 0.25,
        "compressed": True,
        "total_s": 1.45,
    }

    def _fake_run_isolated_scan(**kwargs):
        on_prog = kwargs.get("on_progress")
        if callable(on_prog):
            on_prog({"files": 100, "current": "MFT：解析记录 50%", "scan_mode": "mft", "root": kwargs["root"]})
        return {
            "ok": True,
            "snapshot": {"path": str(db_file), "root": kwargs["root"]},
            "elapsed_s": 1.45,
            "warning": "",
            "timings": fake_timings,
        }

    monkeypatch.setattr(svc_mod, "run_isolated_scan", _fake_run_isolated_scan)

    target_dir = tmp_path / "scan_target"
    target_dir.mkdir()
    svc = create_backend_service(enable_trigger_engine=False)
    sub = svc.hub.subscribe(client_kind="gui")
    try:
        r = svc.scheduler.dispatch("scan.start", {"root": str(target_dir), "out_dir": str(tmp_path)})
        assert r["ok"] is True
        done_events = _drain_events(sub, "scan-done", timeout=3.0)
        assert len(done_events) == 1
        assert done_events[0]["timings"] == fake_timings
        _wait_idle(svc)
    finally:
        sub.close()


def test_schedules_compute_next_trigger_and_tray_status():
    from backend.daemon import _format_tray_task_status
    from core import i18n, schedules

    # 2026-12-01 是周二 (weekday == 1)
    now_dt = datetime.datetime(2026, 12, 1, 14, 30, 0)
    now_ts = now_dt.timestamp()

    # 1) daily：今日未过 vs 已过 vs 当分钟已触发
    r_daily_later = {
        "id": "d1",
        "root": "C:\\",
        "kind": "time",
        "mode": "daily",
        "hour": 18,
        "minute": 0,
        "enabled": True,
    }
    info = schedules.compute_next_trigger_info([r_daily_later], now_dt=now_dt)
    assert info is not None
    assert info["kind"] == "time"
    assert info["next_dt"] == datetime.datetime(2026, 12, 1, 18, 0, 0)

    r_daily_past = {
        "id": "d2",
        "root": "D:\\",
        "kind": "time",
        "mode": "daily",
        "hour": 9,
        "minute": 0,
        "enabled": True,
    }
    info = schedules.compute_next_trigger_info([r_daily_past], now_dt=now_dt)
    assert info is not None
    assert info["next_dt"] == datetime.datetime(2026, 12, 2, 9, 0, 0)

    r_daily_fired_same_min = {
        "id": "d3",
        "root": "C:\\",
        "kind": "time",
        "mode": "daily",
        "hour": 14,
        "minute": 30,
        "last_trigger_key": "2026-12-01 14:30",
        "enabled": True,
    }
    info = schedules.compute_next_trigger_info([r_daily_fired_same_min], now_dt=now_dt)
    assert info is not None
    assert info["next_dt"] == datetime.datetime(2026, 12, 2, 14, 30, 0)

    # 2) weekly：本周四 vs 下周一
    r_weekly_thu = {
        "id": "w1",
        "root": "E:\\",
        "kind": "time",
        "mode": "weekly",
        "weekday": 3,
        "hour": 10,
        "minute": 15,
        "enabled": True,
    }
    info = schedules.compute_next_trigger_info([r_weekly_thu], now_dt=now_dt)
    assert info is not None
    assert info["next_dt"] == datetime.datetime(2026, 12, 3, 10, 15, 0)

    r_weekly_mon = {
        "id": "w2",
        "root": "E:\\",
        "kind": "time",
        "mode": "weekly",
        "weekday": 0,
        "hour": 8,
        "minute": 0,
        "enabled": True,
    }
    info = schedules.compute_next_trigger_info([r_weekly_mon], now_dt=now_dt)
    assert info is not None
    assert info["next_dt"] == datetime.datetime(2026, 12, 7, 8, 0, 0)

    # 3) interval：30 分钟间隔，10 分钟前触发过 -> 20 分钟后触发
    r_interval = {
        "id": "iv1",
        "root": "C:\\",
        "kind": "time",
        "mode": "interval",
        "interval_unit": "minute",
        "interval_value": 30,
        "interval_minutes": 30,
        "last_triggered_at": now_ts - 600,
        "enabled": True,
    }
    info = schedules.compute_next_trigger_info([r_interval], now_dt=now_dt)
    assert info is not None
    assert abs(info["next_ts"] - (now_ts + 1200)) < 1.0

    # 4) 多条共存选最近一条（iv1 在 14:50，早于 d1 的 18:00 和 w1 的周四）
    best = schedules.compute_next_trigger_info(
        [r_daily_later, r_weekly_thu, r_interval], now_dt=now_dt
    )
    assert best is not None
    assert best["rule"]["id"] == "iv1"

    # 5) 仅 free_below 与全部禁用
    r_space = {
        "id": "sp1",
        "root": "C:\\",
        "kind": "free_below",
        "threshold_gb": 15,
        "enabled": True,
    }
    sp_info = schedules.compute_next_trigger_info([r_space], now_dt=now_dt)
    assert sp_info is not None and sp_info["kind"] == "free_below"
    assert schedules.compute_next_trigger_info([{**r_daily_later, "enabled": False}], now_dt=now_dt) is None
    assert schedules.compute_next_trigger_info([], now_dt=now_dt) is None

    # 6) 托盘任务状态格式化（中/英文四种状态）
    scanning_status = {
        "active_task": {
            "kind": "scan",
            "progress": {"root": "C:\\", "files": 12345, "current": "C:\\Windows"},
        }
    }
    idle_status = {"active_task": None}

    i18n.set_lang("zh")
    s_scan_zh = _format_tray_task_status(scanning_status, [r_daily_later], now_dt=now_dt)
    assert "正在扫描" in s_scan_zh and "C:\\" in s_scan_zh and "12,345" in s_scan_zh
    s_next_zh = _format_tray_task_status(idle_status, [r_daily_later], now_dt=now_dt)
    assert "下次定时" in s_next_zh and "今天 18:00" in s_next_zh and "C:\\" in s_next_zh
    s_tom_zh = _format_tray_task_status(idle_status, [r_daily_past], now_dt=now_dt)
    assert "明天 09:00" in s_tom_zh and "D:\\" in s_tom_zh
    s_sp_zh = _format_tray_task_status(idle_status, [r_space], now_dt=now_dt)
    assert "空间监测" in s_sp_zh and "15 GB" in s_sp_zh
    s_off_zh = _format_tray_task_status(idle_status, [], now_dt=now_dt)
    assert "未启用" in s_off_zh

    i18n.set_lang("en")
    s_scan_en = _format_tray_task_status(scanning_status, [r_daily_later], now_dt=now_dt)
    assert "Scanning" in s_scan_en and "12,345" in s_scan_en
    s_next_en = _format_tray_task_status(idle_status, [r_daily_later], now_dt=now_dt)
    assert "Next scan" in s_next_en and "Today 18:00" in s_next_en
    s_sp_en = _format_tray_task_status(idle_status, [r_space], now_dt=now_dt)
    assert "Space watch" in s_sp_en and "15 GB" in s_sp_en
    s_off_en = _format_tray_task_status(idle_status, [], now_dt=now_dt)
    assert "Off" in s_off_en


def test_delete_emits_paths_deleted_event(tmp_path):
    from backend.service import create_backend_service

    root = tmp_path / "delroot"
    root.mkdir()
    f1 = root / "one.txt"
    f2 = root / "two.txt"
    f3 = root / "three.txt"
    f1.write_text("1", encoding="utf-8")
    f2.write_text("2", encoding="utf-8")
    f3.write_text("3", encoding="utf-8")

    svc = create_backend_service(enable_trigger_engine=False)
    sub = svc.hub.subscribe(client_kind="gui")
    try:
        # 1) 单条 compare.delete_path
        r1 = svc.scheduler.dispatch(
            "compare.delete_path",
            {"root": str(root), "rel_path": "one.txt", "permanent": True},
            source="cli",
        )
        assert r1["ok"] is True
        assert not os.path.exists(f1)
        evs1 = _drain_events(sub, "paths-deleted", timeout=2.0)
        assert len(evs1) == 1
        assert evs1[0]["root"] == str(root)
        assert evs1[0]["rel_paths"] == ["one.txt"]
        assert evs1[0]["permanent"] is True

        # 2) 批量 delete.start_batch（含一条不存在的项，只广播实际删成功的项）
        r2 = svc.scheduler.dispatch(
            "delete.start_batch",
            {
                "root": str(root),
                "permanent": True,
                "items": [
                    {"rel_path": "two.txt"},
                    {"rel_path": "missing_not_here.txt"},
                    {"rel_path": "three.txt"},
                ],
            },
            source="cli",
        )
        assert r2["ok"] is True
        evs2 = _drain_events(sub, "paths-deleted", timeout=3.0)
        assert len(evs2) == 1
        assert evs2[0]["root"] == str(root)
        assert evs2[0]["rel_paths"] == ["two.txt", "three.txt"]
        assert evs2[0]["permanent"] is True
        _wait_idle(svc)
    finally:
        sub.close()


def test_per_rule_next_trigger_and_schedule_api_attachment(tmp_path, monkeypatch):
    from backend.service import create_backend_service
    from core import schedules, store

    # 2026-12-01 14:30:00 (周二 weekday=1)
    now_dt = datetime.datetime(2026, 12, 1, 14, 30, 0)
    now_ts = now_dt.timestamp()

    r_daily = {
        "id": "t1",
        "root": "C:\\",
        "kind": "time",
        "mode": "daily",
        "hour": 18,
        "minute": 45,
        "enabled": True,
    }
    r_space = {
        "id": "s1",
        "root": "C:\\",
        "kind": "free_below",
        "threshold_gb": 10,
        "enabled": True,
    }
    r_off = {
        "id": "t2",
        "root": "D:\\",
        "kind": "time",
        "mode": "interval",
        "interval_unit": "hour",
        "interval_value": 2,
        "interval_minutes": 120,
        "created_at": now_ts - 600,
        "enabled": False,
    }

    info = schedules.compute_rule_next_trigger(r_daily, now_dt=now_dt)
    assert info is not None
    assert info["next_dt"] == datetime.datetime(2026, 12, 1, 18, 45, 0)
    assert abs(info["remaining_s"] - (4 * 3600 + 15 * 60)) < 1.0
    assert schedules.compute_rule_next_trigger(r_space, now_dt=now_dt) is None
    assert schedules.compute_rule_next_trigger(r_off, now_dt=now_dt) is None

    attached = schedules.attach_next_trigger([r_daily, r_space, r_off], now_dt=now_dt)
    assert len(attached) == 3
    assert attached[0]["next_trigger_at"] is not None
    assert attached[0]["next_trigger_in_s"] == 4 * 3600 + 15 * 60
    assert attached[1]["next_trigger_at"] is None
    assert attached[1]["next_trigger_in_s"] is None
    assert attached[2]["next_trigger_at"] is None
    assert attached[2]["next_trigger_in_s"] is None
    # 原规则对象不得被就地污染
    assert "next_trigger_at" not in r_daily

    # 验证后端接口 schedules.add / list / toggle 返回 next_trigger_at 且不落盘到 schedules.json
    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    svc = create_backend_service(enable_trigger_engine=False)
    add_res = svc.scheduler.dispatch(
        "schedules.add",
        {"root": "C:\\", "kind": "time", "mode": "daily", "hour": 3, "minute": 0},
    )
    assert add_res["ok"] is True
    rule_data = add_res["data"]["rule"]
    assert isinstance(rule_data["next_trigger_at"], float)
    assert isinstance(rule_data["next_trigger_in_s"], int)
    assert rule_data["next_trigger_in_s"] >= 0

    list_res = svc.scheduler.dispatch("schedules.list", {})
    assert list_res["ok"] is True
    assert list_res["data"]["rules"][0]["next_trigger_at"] is not None

    tog_res = svc.scheduler.dispatch(
        "schedules.toggle", {"id": rule_data["id"], "enabled": False}
    )
    assert tog_res["ok"] is True
    assert tog_res["data"]["rule"]["next_trigger_at"] is None
    assert tog_res["data"]["rules"][0]["next_trigger_at"] is None

    # 持久化层 schedules.list_rules() 不包含动态计算字段
    persisted = schedules.list_rules()
    assert len(persisted) == 1
    assert "next_trigger_at" not in persisted[0]


def test_autostart_deferred_to_settings_done_contract():
    import pathlib
    import re

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    js = (repo_root / "web" / "js" / "settings.js").read_text(encoding="utf-8")

    # handleAutoStartToggle 只能修改草稿，禁止直接调用后端注册/注销或弹窗
    m = re.search(r"function handleAutoStartToggle\([^)]*\)\s*\{([^}]*)\}", js)
    assert m is not None, "handleAutoStartToggle 未找到"
    body = m.group(1)
    assert "removeAutoStartTask" not in body
    assert "unregister_auto_start" not in body
    assert "register_auto_start" not in body
    assert "openTaskConfirmDialog" not in body

    # 真正提交入口必须在 _applySettingsAndCloseInner 中
    assert "openTaskConfirmDialog(false)" in js
    assert "removeAutoStartTask()" in js
    assert "desiredAutoStart !== _autoStartInitialEnabled" in js


def test_frontend_all_scripts_load_together_without_global_conflicts():
    """按 web/index.html 真实顺序在共享全局上下文中编译加载全部脚本，杜绝跨文件重名声明。"""
    import pathlib
    import subprocess

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    probe = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync("web/index.html", "utf8");
const srcs = [...html.matchAll(/<script\s+src="([^"?]+)/g)].map(m => {
  const s = m[1];
  return s.startsWith("/shared/") ? "web_shared/" + s.slice(8) : "web/" + s.replace(/^\//, "");
});
if (srcs.length < 10) throw new Error("unexpected script count: " + srcs.length);
const mkEl = () => ({
  dataset: {},
  style: { setProperty: () => {} },
  classList: { toggle: () => {}, add: () => {}, remove: () => {}, contains: () => true },
  setAttribute: () => {},
  removeAttribute: () => {},
  hasAttribute: () => false,
  getAttribute: () => "",
  contains: () => false,
  appendChild: () => {},
  addEventListener: () => {},
  removeEventListener: () => {},
  closest: () => null,
  focus: () => {},
  getBoundingClientRect: () => ({ width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0 }),
  querySelector: () => null,
  querySelectorAll: () => [],
  children: [],
  textContent: "",
  innerHTML: "",
  value: "",
  checked: false,
  disabled: false,
});
const docEl = mkEl();
const ctx = {
  console, Date, Math, Number, String, Array, Object, Set, Map, Promise, RegExp, JSON, Error,
  Intl, setTimeout, clearTimeout, setInterval, clearInterval,
  addEventListener: () => {},
  removeEventListener: () => {},
  requestAnimationFrame: () => 0,
  cancelAnimationFrame: () => {},
  performance: { now: () => 0 },
  navigator: { language: "zh-CN", languages: ["zh-CN"], hardwareConcurrency: 8 },
  location: { search: "", href: "http://127.0.0.1/" },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  ResizeObserver: function() { return { observe: () => {}, disconnect: () => {} }; },
  MutationObserver: function() { return { observe: () => {}, disconnect: () => {} }; },
  EventSource: function() { return { addEventListener: () => {}, close: () => {} }; },
  fetch: async () => ({ ok: true, json: async () => ({ ok: true, data: {} }) }),
  document: {
    documentElement: docEl,
    body: mkEl(),
    addEventListener: () => {},
    getElementById: () => mkEl(),
    querySelector: () => mkEl(),
    querySelectorAll: () => [],
    createElement: () => mkEl(),
    createDocumentFragment: () => mkEl(),
  },
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
for (const s of srcs) {
  vm.runInContext(fs.readFileSync(s, "utf8"), ctx, { filename: s });
}
console.log("ALL_SCRIPTS_SHARED_SCOPE_OK:" + srcs.length);
"""
    r = subprocess.run(
        ["node", "-e", probe],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"跨文件脚本加载失败:\n{r.stderr}\n{r.stdout}"
    assert "ALL_SCRIPTS_SHARED_SCOPE_OK:" in r.stdout


def test_scan_worker_forwards_debug_logs_to_main_applog(tmp_path):
    """短命扫描子进程在 DEBUG 级别下产生的运行日志必须实时回传到主后端 applog。"""
    from backend.scan_worker import run_isolated_scan
    from core import applog

    src = tmp_path / "logsrc"
    src.mkdir()
    (src / "sample.bin").write_bytes(b"abc" * 128)
    out_dir = tmp_path / "snaps"
    out_dir.mkdir()

    prev_level = applog.get_min_level()
    prev_san = applog.get_sanitize_enabled()
    try:
        applog.clear()
        applog.set_min_level("DEBUG")
        applog.set_sanitize_enabled(False)
        res = run_isolated_scan(
            root=str(src),
            out_dir=str(out_dir),
            no_mft=True,
            compress=False,
        )
        assert res["ok"] is True
        assert "db_write_s" in res["timings"]
        entries = applog.get_entries()
        msgs = [e["message"] for e in entries]
        assert any("scan started" in m for m in msgs), msgs
        assert any("directory walk started" in m for m in msgs), msgs
        assert any("directory walk finished" in m for m in msgs), msgs
        assert any("scan done" in m for m in msgs), msgs
    finally:
        applog.set_min_level(prev_level)
        applog.set_sanitize_enabled(prev_san)


def test_tray_refresh_task_status_uses_real_scheduler_and_time_rules(tmp_path, monkeypatch):
    """验证托盘刷新链路真实读取调度器状态与时间类型定时任务，不再因方法名错误吞错留空。"""
    from backend.daemon import _refresh_tray_task_status
    from backend.service import create_backend_service
    from backend.tray import TrayController
    from core import i18n, store

    data_dir = tmp_path / "tray_appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    prev_lang = i18n.get_lang()
    i18n.set_lang("zh")
    try:
        svc = create_backend_service(enable_trigger_engine=False)
        tray = TrayController(headless=True)

        # 未添加任务时应更新为未启用
        txt0 = _refresh_tray_task_status(tray, svc)
        assert "未启用" in txt0
        assert tray._task_text == txt0

        # 同时存在空间监测与时间类型任务时，托盘应优先展示最近一次时间类型定时任务
        r_space = svc.scheduler.dispatch(
            "schedules.add",
            {"root": "C:\\", "kind": "free_below", "threshold_gb": 10},
        )
        assert r_space["ok"] is True
        r_time = svc.scheduler.dispatch(
            "schedules.add",
            {"root": "D:\\", "kind": "time", "mode": "daily", "hour": 23, "minute": 55},
        )
        assert r_time["ok"] is True

        txt1 = _refresh_tray_task_status(tray, svc)
        assert "下次定时" in txt1
        assert "23:55" in txt1
        assert "D:\\" in txt1
        assert tray._task_text == txt1
    finally:
        i18n.set_lang(prev_lang)


def test_frontend_toast_close_button_and_scan_done_format():
    """验证所有类型 Toast 均带关闭按钮且扫描完成文案符合新格式。"""
    import pathlib
    import subprocess

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    probe = r"""
const fs = require("fs");
const vm = require("vm");
const createdBtns = [];
const makeEl = (tag) => {
  const el = {
    tagName: (tag || "div").toUpperCase(),
    className: "",
    dataset: {},
    style: { setProperty: () => {} },
    _classes: new Set(),
    classList: {
      toggle: (c, f) => { if (f === undefined) { el._classes.has(c) ? el._classes.delete(c) : el._classes.add(c); } else if (f) el._classes.add(c); else el._classes.delete(c); },
      add: (c) => el._classes.add(c),
      remove: (c) => el._classes.delete(c),
      contains: (c) => el._classes.has(c),
    },
    _children: [],
    get children() { return el._children; },
    appendChild: (ch) => { ch.parentElement = el; el._children.push(ch); return ch; },
    remove: () => { if (el.parentElement) el.parentElement._children = el.parentElement._children.filter(x => x !== el); },
    _listeners: {},
    addEventListener: (ev, fn) => { (el._listeners[ev] = el._listeners[ev] || []).push(fn); },
    removeEventListener: () => {},
    setAttribute: () => {},
    removeAttribute: () => {},
    getAttribute: () => "",
    querySelector: (sel) => {
      if (sel === ".toast-close") return el._children.find(c => c.className === "toast-close") || null;
      if (sel === ".toast-text") return el._children.find(c => c.className === "toast-text") || null;
      return null;
    },
    querySelectorAll: (sel) => {
      if (sel === ".toast:not(.toast-leaving)") {
        const res = [];
        for (const s of el._children) {
          for (const t of (s._children || [])) {
            if (!t._classes.has("toast-leaving")) res.push(t);
          }
        }
        return res;
      }
      return [];
    },
    getBoundingClientRect: () => ({ width: 120, height: 36, top: 0, left: 0, right: 120, bottom: 36 }),
    offsetWidth: 120,
    clientWidth: 120,
    clientHeight: 36,
    isConnected: true,
    textContent: "",
    innerHTML: "",
  };
  if (tag === "button") createdBtns.push(el);
  return el;
};
const toastStack = makeEl("div");
const toastClearBtn = makeEl("button");
toastClearBtn.classList.add("hidden");
const ctx = {
  console, Date, Math, Number, String, Array, Object, Set, Map, Promise, RegExp, JSON, Error, Intl,
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  requestAnimationFrame: () => 1,
  cancelAnimationFrame: () => {},
  performance: { now: () => 0 },
  navigator: { language: "zh-CN", languages: ["zh-CN"] },
  location: { search: "", href: "http://127.0.0.1/" },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  ResizeObserver: function() { return { observe: () => {}, disconnect: () => {} }; },
  document: {
    documentElement: makeEl("html"),
    body: makeEl("body"),
    addEventListener: () => {},
    getElementById: (id) => id === "toastClearBtn" ? toastClearBtn : makeEl("div"),
    querySelector: (sel) => sel === "#toastStack" ? toastStack : (sel === "#toastClearBtn" ? toastClearBtn : makeEl("div")),
    querySelectorAll: () => [],
    createElement: (tag) => makeEl(tag),
  },
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
for (const s of ["web_shared/js/i18n.js", "web_shared/js/state.js", "web/js/util.js", "web/js/scan.js"]) {
  vm.runInContext(fs.readFileSync(s, "utf8"), ctx, { filename: s });
}
vm.runInContext('LANG = "zh";', ctx);
// 1. 校验扫描完成简洁格式（仅显示总耗时，不把 MFT 读取/建树等技术细节暴露到前端提示；中英文全覆盖）
const mftPayload = {
  timings: { mode: "mft", mft_read_s: 0.4, mft_parse_s: 0.5, db_write_s: 0.8, compress_s: 0.8, compressed: true, total_s: 2.5 }
};
const mftMsg = ctx.formatScanDoneToast(mftPayload);
const expectedMft = "扫描完成，已保存快照，用时 2.5 秒";
if (mftMsg !== expectedMft) throw new Error("mft format mismatch: " + mftMsg);

const walkPayload = {
  timings: { mode: "walk", walk_s: 4.6, compress_s: 0.9, compressed: true, total_s: 5.5 }
};
const walkMsg = ctx.formatScanDoneToast(walkPayload);
const expectedWalk = "扫描完成，已保存快照，用时 5.5 秒";
if (walkMsg !== expectedWalk) throw new Error("walk format mismatch: " + walkMsg);
if (ctx.formatScanDoneToast({ elapsed_s: 12 }) !== "扫描完成，已保存快照，用时 12 秒") {
  throw new Error("elapsed_s fallback mismatch");
}
if (ctx.formatScanDoneToast({}) !== "扫描完成，已保存快照") {
  throw new Error("no time fallback mismatch");
}

vm.runInContext('LANG = "en";', ctx);
const mftMsgEn = ctx.formatScanDoneToast(mftPayload);
const expectedMftEn = "Scan complete, snapshot saved · took 2.5s";
if (mftMsgEn !== expectedMftEn) throw new Error("mft en mismatch: " + mftMsgEn);
const walkMsgEn = ctx.formatScanDoneToast(walkPayload);
if (walkMsgEn !== "Scan complete, snapshot saved · took 5.5s") {
  throw new Error("walk en mismatch: " + walkMsgEn);
}
vm.runInContext('LANG = "zh";', ctx);

// 2. 校验 info / warn / error 三类 Toast 都带右上角关闭按钮且可点击关闭
for (const kind of ["info", "warn", "error"]) {
  const el = ctx.toast("测试消息 " + kind, kind);
  const btn = el.querySelector(".toast-close");
  if (!btn) throw new Error("missing close button for kind: " + kind);
  let stopped = false;
  btn._listeners.click[0]({ stopPropagation: () => { stopped = true; } });
  if (!stopped) throw new Error("close click did not stopPropagation");
  if (!el._toastLeaving) throw new Error("close click did not dismiss toast for kind: " + kind);
}
// 3. 校验多条 Toast 时清除全部按钮与单条关闭联动
const five = [];
for (let i = 0; i < 5; i++) five.push(ctx.toast("第 " + i + " 条", "info"));
if (toastClearBtn.classList.contains("hidden")) throw new Error("toastClearBtn should be visible when > 4 toasts");
five[4].querySelector(".toast-close")._listeners.click[0]({ stopPropagation: () => {} });
if (!toastClearBtn.classList.contains("hidden")) throw new Error("toastClearBtn should hide once <= 4 toasts remain");
console.log("TOAST_AND_SCAN_DONE_OK");
"""
    r = subprocess.run(
        ["node", "-e", probe],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"前端 Toast / 扫描完成格式校验失败:\n{r.stderr}\n{r.stdout}"
    assert "TOAST_AND_SCAN_DONE_OK" in r.stdout


def test_reset_compare_view_hides_size_fallback_row():
    """清空对比/浏览视图时必须同步隐藏旧快照回落提示行并清空其文本。"""
    import pathlib
    import subprocess

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    probe = r"""
const fs = require("fs");
const vm = require("vm");
const elems = {};
const makeEl = (id) => {
  const classes = new Set();
  const el = {
    id,
    textContent: "",
    innerHTML: "",
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, f) => { if (f) classes.add(c); else classes.delete(c); },
      contains: (c) => classes.has(c),
    },
    setAttribute: () => {},
    removeAttribute: () => {},
  };
  elems["#" + id] = el;
  return el;
};
for (const id of ["summaryBar", "sizeFallbackRow", "sizeFallbackNote", "sizeSourceHint", "sortMenu", "filterMenu", "skipWarn", "tree", "emptyState"]) {
  makeEl(id);
}
elems["#sizeFallbackNote"].textContent = "这份快照版本过低，当前显示为逻辑占用";
elems["#sizeSourceHint"].classList.add("is-fallback");
const ctx = {
  console, Date, Math, Number, String, Array, Object, Set, Map, Promise, RegExp, JSON, Error,
  document: {
    getElementById: (id) => elems["#" + id] || null,
    querySelector: (sel) => elems[sel] || makeEl("anon"),
    querySelectorAll: () => [],
  },
  clearTreeSearch: () => {},
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
for (const s of ["web_shared/js/state.js", "web/js/util.js", "web/js/snapshots.js"]) {
  vm.runInContext(fs.readFileSync(s, "utf8"), ctx, { filename: s });
}
ctx.resetCompareView();
if (!elems["#sizeFallbackRow"].classList.contains("hidden")) throw new Error("sizeFallbackRow not hidden");
if (!elems["#sizeFallbackNote"].classList.contains("hidden")) throw new Error("sizeFallbackNote not hidden");
if (elems["#sizeFallbackNote"].textContent !== "") throw new Error("sizeFallbackNote text not cleared");
if (!elems["#sizeSourceHint"].classList.contains("hidden")) throw new Error("sizeSourceHint not hidden");
if (elems["#sizeSourceHint"].classList.contains("is-fallback")) throw new Error("sizeSourceHint is-fallback not cleared");
console.log("RESET_COMPARE_VIEW_FALLBACK_OK");
"""
    r = subprocess.run(
        ["node", "-e", probe],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"清空对比视图校验失败:\n{r.stderr}\n{r.stdout}"
    assert "RESET_COMPARE_VIEW_FALLBACK_OK" in r.stdout


def test_schedule_daemon_hint_warns_when_close_action_is_exit():
    """关闭主窗口方式设为退出软件时，定时任务界面必须给出明确黄色提醒。"""
    import pathlib
    import subprocess

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    probe = r"""
const fs = require("fs");
const vm = require("vm");
const hintEl = {
  textContent: "",
  _classes: new Set(),
  classList: {
    add: (c) => hintEl._classes.add(c),
    remove: (c) => hintEl._classes.delete(c),
    toggle: (c, f) => { if (f) hintEl._classes.add(c); else hintEl._classes.delete(c); },
    contains: (c) => hintEl._classes.has(c),
  },
};
const dummyEl = () => ({
  dataset: {},
  style: { setProperty: () => {} },
  classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => true },
  setAttribute: () => {},
  removeAttribute: () => {},
  getAttribute: () => "",
  addEventListener: () => {},
  querySelector: () => null,
  querySelectorAll: () => [],
  children: [],
  textContent: "",
  innerHTML: "",
});
const ctx = {
  console, Date, Math, Number, String, Array, Object, Set, Map, Promise, RegExp, JSON, Error, Intl,
  setTimeout, clearTimeout, setInterval, clearInterval,
  addEventListener: () => {},
  requestAnimationFrame: () => 0,
  cancelAnimationFrame: () => {},
  performance: { now: () => 0 },
  navigator: { language: "zh-CN", languages: ["zh-CN"] },
  location: { search: "", href: "http://127.0.0.1/" },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  document: {
    documentElement: dummyEl(),
    body: dummyEl(),
    addEventListener: () => {},
    getElementById: (id) => id === "schedDaemonHint" ? hintEl : dummyEl(),
    querySelector: (sel) => sel === "#schedDaemonHint" ? hintEl : dummyEl(),
    querySelectorAll: () => [],
    createElement: () => dummyEl(),
  },
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
for (const s of ["web_shared/js/i18n.js", "web_shared/js/state.js", "web/js/util.js", "web/js/settings.js"]) {
  vm.runInContext(fs.readFileSync(s, "utf8"), ctx, { filename: s });
}
vm.runInContext('LANG = "zh";', ctx);

// 1) 无任务 + 关闭主窗口=exit -> 仍需黄框提醒关闭会直接退出
vm.runInContext('state._settings = { close_action: "exit" }; _scheduleRules = []; _lastAutoStartStatus = { installed: true, enabled: true }; syncScheduleDaemonHint();', ctx);
if (!hintEl.classList.contains("is-warn") || !hintEl.textContent.includes("直接退出软件")) {
  throw new Error("case1 failed: " + hintEl.textContent);
}

// 2) 有启用任务 + 关闭主窗口=exit + 未开自启 -> 黄框同时提醒退出与未开自启
vm.runInContext('state._settings = { close_action: "exit" }; _scheduleRules = [{ id: "1", enabled: true }]; _lastAutoStartStatus = { installed: false, enabled: false }; syncScheduleDaemonHint();', ctx);
if (!hintEl.classList.contains("is-warn") || !hintEl.textContent.includes("直接退出软件") || !hintEl.textContent.includes("开机自动启动")) {
  throw new Error("case2 failed: " + hintEl.textContent);
}

// 3) 有启用任务 + 关闭主窗口=tray + 未开自启 -> 仅提醒未开自启
vm.runInContext('state._settings = { close_action: "tray" }; _scheduleRules = [{ id: "1", enabled: true }]; _lastAutoStartStatus = { installed: false, enabled: false }; syncScheduleDaemonHint();', ctx);
if (!hintEl.classList.contains("is-warn") || hintEl.textContent.includes("直接退出软件") || !hintEl.textContent.includes("开机自动启动")) {
  throw new Error("case3 failed: " + hintEl.textContent);
}

// 4) 有启用任务 + 关闭主窗口=tray + 已开自启 -> 正常灰框提示
vm.runInContext('state._settings = { close_action: "tray" }; _scheduleRules = [{ id: "1", enabled: true }]; _lastAutoStartStatus = { installed: true, enabled: true }; syncScheduleDaemonHint();', ctx);
if (hintEl.classList.contains("is-warn") || hintEl.textContent.includes("直接退出软件")) {
  throw new Error("case4 failed: " + hintEl.textContent);
}
console.log("SCHED_DAEMON_HINT_EXIT_OK");
"""
    r = subprocess.run(
        ["node", "-e", probe],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"定时界面关闭方式提醒校验失败:\n{r.stderr}\n{r.stdout}"
    assert "SCHED_DAEMON_HINT_EXIT_OK" in r.stdout
