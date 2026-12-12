"""目录监控规则持久化、窗口净增统计、管理员 ETW / 写句柄核验、普通降级与后端接口测试。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid

import pytest

from backend.daemon import _format_tray_watch_status, _format_watch_balloon
from backend.service import create_backend_service
from core import dir_watch_store, store
from core.dir_watch import DirWatchEngine
from core.dir_watch_win import (
    KernelFileEtwTracer,
    ProcessInfoCache,
    find_write_holders_admin,
)
from core.migrate_watch import (
    FILE_ACTION_ADDED,
    FILE_ACTION_MODIFIED,
    FILE_ACTION_REMOVED,
    FILE_ACTION_RENAMED_NEW_NAME,
    FILE_ACTION_RENAMED_OLD_NAME,
    ChangeWatcher,
)
from core.win_env import is_admin as win_is_admin


@pytest.fixture()
def isolated_app_data(tmp_path, monkeypatch):
    data_dir = tmp_path / "appdata"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(store, "app_data_dir", lambda: str(data_dir))
    return data_dir


# ---- 1. 规则与记录持久化测试 --------------------------------------------


def test_store_rules_crud_and_validation(isolated_app_data, tmp_path):
    d1 = tmp_path / "watch_a"
    d2 = tmp_path / "watch_b"
    d1.mkdir()
    d2.mkdir()

    # 禁止盘符根
    if os.name == "nt":
        drive = os.path.splitdrive(str(d1))[0] + "\\"
        with pytest.raises(dir_watch_store.DirWatchError) as exc_root:
            dir_watch_store.add_rule({"path": drive})
        assert exc_root.value.code == "DRIVE_ROOT_FORBIDDEN"

    # 不存在路径报错
    with pytest.raises(dir_watch_store.DirWatchError) as exc_miss:
        dir_watch_store.add_rule({"path": str(tmp_path / "missing_dir")})
    assert exc_miss.value.code == "PATH_NOT_FOUND"

    # 非法阈值
    with pytest.raises(dir_watch_store.DirWatchError) as exc_thr:
        dir_watch_store.add_rule({"path": str(d1), "threshold_mb": 0})
    assert exc_thr.value.code == "INVALID_THRESHOLD"

    # 正常新增
    r1 = dir_watch_store.add_rule(
        {"path": str(d1), "threshold_mb": 30, "notify": True, "note": "缓存目录"}
    )
    assert r1["threshold_mb"] == 30
    assert r1["enabled"] is True
    assert r1["notify"] is True
    assert r1["note"] == "缓存目录"

    # 同路径去重（大小写不敏感）
    with pytest.raises(dir_watch_store.DirWatchError) as exc_dup:
        dir_watch_store.add_rule({"path": str(d1).upper()})
    assert exc_dup.value.code == "DUPLICATE_WATCH"

    # 编辑、启停、删除
    r1_upd = dir_watch_store.update_rule(
        r1["id"], {"path": str(d2), "threshold_mb": 80, "notify": False, "note": "新备注"}
    )
    assert r1_upd["path"] == str(d2)
    assert r1_upd["threshold_mb"] == 80
    assert r1_upd["notify"] is False

    r1_off = dir_watch_store.toggle_rule(r1["id"], False)
    assert r1_off["enabled"] is False
    assert dir_watch_store.list_rules()[0]["enabled"] is False

    assert dir_watch_store.delete_rule(r1["id"]) is True
    assert dir_watch_store.delete_rule(r1["id"]) is False
    assert dir_watch_store.list_rules() == []


def test_store_rules_unlimited_and_events_prune(isolated_app_data, tmp_path):
    # 支持添加超过 20 个监控目录，不再截断或报数量上限错误
    for i in range(25):
        sub = tmp_path / f"dir_{i}"
        sub.mkdir()
        dir_watch_store.add_rule({"path": str(sub)})
    assert len(dir_watch_store.list_rules()) == 25

    now_ts = 1_800_000_000.0
    # 超过 30 天甚至数年的旧记录也必须永久保留，不得自动淘汰
    ev_old = dir_watch_store.append_event(
        {
            "rule_id": "r1",
            "watch_path": str(tmp_path / "dir_0"),
            "timestamp": now_ts - 400 * 86400,
            "net_bytes": 100 * 1024 * 1024,
        },
        now_ts=now_ts,
    )
    assert [e["id"] for e in dir_watch_store.list_events(now_ts=now_ts)] == [ev_old["id"]]

    ev1 = dir_watch_store.append_event(
        {
            "rule_id": "r1",
            "watch_path": str(tmp_path / "dir_0"),
            "timestamp": now_ts - 10,
            "net_bytes": 60 * 1024 * 1024,
            "processes": [{"pid": 123, "name": "demo.exe", "confidence": "exact", "bytes": 60 * 1024 * 1024}],
        },
        now_ts=now_ts,
    )
    ev2 = dir_watch_store.append_event(
        {
            "rule_id": "r2",
            "watch_path": str(tmp_path / "dir_1"),
            "timestamp": now_ts,
            "net_bytes": 70 * 1024 * 1024,
        },
        now_ts=now_ts,
    )
    listed = dir_watch_store.list_events(now_ts=now_ts)
    assert [e["id"] for e in listed] == [ev2["id"], ev1["id"], ev_old["id"]]
    assert len(dir_watch_store.list_events(rule_id="r1", now_ts=now_ts)) == 2

    # 按写入程序与时间区间筛选
    by_proc = dir_watch_store.query_events(process="DEMO.EXE")
    assert [e["id"] for e in by_proc["events"]] == [ev1["id"]]
    assert by_proc["total_count"] == 3
    assert by_proc["process_options"] == ["demo.exe"]
    assert by_proc["has_unknown_process"] is True

    by_unk = dir_watch_store.query_events(process=dir_watch_store.UNKNOWN_PROCESS_FILTER)
    assert [e["id"] for e in by_unk["events"]] == [ev2["id"], ev_old["id"]]

    by_time = dir_watch_store.query_events(since_ts=now_ts - 20, until_ts=now_ts - 5)
    assert [e["id"] for e in by_time["events"]] == [ev1["id"]]

    # 按 rule_id 清空只清对应规则
    assert dir_watch_store.clear_events(rule_id="r1") == 2
    assert [e["id"] for e in dir_watch_store.list_events(now_ts=now_ts)] == [ev2["id"]]
    assert dir_watch_store.clear_events() == 1
    assert dir_watch_store.list_events(now_ts=now_ts) == []


# ---- 2. ChangeWatcher 扩展回调兼容测试 -----------------------------------


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_change_watcher_on_events_callback_and_compat(tmp_path):
    got_batches: list[tuple[int, str]] = []
    w = ChangeWatcher(
        buffer_bytes=128 * 1024,
        on_events=lambda batch: got_batches.extend(batch),
    )
    assert w.start(str(tmp_path))
    try:
        p1 = tmp_path / "a.txt"
        p2 = tmp_path / "b.txt"
        p1.write_bytes(b"hello" * 100)
        os.replace(p1, p2)
        p2.unlink()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and len(got_batches) < 3:
            time.sleep(0.05)
    finally:
        w.stop()

    assert w.event_count() >= 3
    paths = w.take()
    assert any("a.txt" in p or "b.txt" in p for p in paths)
    actions = {a for a, _rel in got_batches}
    assert FILE_ACTION_ADDED in actions
    assert FILE_ACTION_REMOVED in actions


# ---- 3. DirWatchEngine 核心窗口聚合、嵌套去重与双模式归因测试 ------------


class _DummyWatcher:
    def __init__(self, on_events, on_overflow):
        self.on_events = on_events
        self.on_overflow = on_overflow
        self.started_root = ""
        self.stopped = False

    def start(self, root: str) -> bool:
        self.started_root = root
        return True

    def stop(self) -> None:
        self.stopped = True


class _FakeEtw:
    def __init__(self, actors_map: dict[str, list[tuple[int, bool, float]]]):
        self.actors_map = {
            os.path.normcase(os.path.abspath(k)): v for k, v in actors_map.items()
        }
        self.started = False
        self.roots: list[str] = []
        self.stopped_count = 0

    def start(self, roots: list[str]) -> bool:
        self.roots = list(roots)
        self.started = True
        return True

    def set_watch_roots(self, roots: list[str]) -> None:
        self.roots = list(roots)

    def stop(self) -> None:
        self.started = False
        self.stopped_count += 1

    def query_path_actors(self, abs_paths: list[str], *, since_mono: float):
        out = {}
        for p in abs_paths:
            k = os.path.normcase(os.path.abspath(p))
            if k in self.actors_map:
                out[k] = list(self.actors_map[k])
        return out


def test_engine_temp_delete_cancel_out_and_slow_accumulate(isolated_app_data, tmp_path):
    watch_dir = tmp_path / "mon"
    watch_dir.mkdir()
    rule = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 2})

    emitted: list[dict] = []
    notified: list[dict] = []
    io_state = {"snap": {9001: ("writer.exe", 10 * 1024 * 1024)}}

    engine = DirWatchEngine(
        is_admin_fn=lambda: False,
        watcher_factory=lambda oe, oo: _DummyWatcher(oe, oo),
        basic_holders_fn=lambda paths, cache: [],
        proc_io_fn=lambda: dict(io_state["snap"]),
        on_event=emitted.append,
        on_notify=notified.append,
        settle_quiet_s=3.0,
        settle_max_hold_s=8.0,
        idle_expire_s=60.0,
        notify_cooldown_s=300.0,
        tick_interval_s=10.0,
    )
    engine.start()
    try:
        # 1) 写完 3MB 临时文件立刻删除 -> 净增抵消为 0，绝不误报
        tmp_f = watch_dir / "ephemeral.tmp"
        tmp_f.write_bytes(b"0" * (3 * 1024 * 1024))
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_ADDED, "ephemeral.tmp")], now_mono=100.0)
        tmp_f.unlink()
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_REMOVED, "ephemeral.tmp")], now_mono=100.5)
        assert engine.poll_settle_once(now_mono=105.0) == []
        assert emitted == []

        # 2) 慢速分批累积：第 1 批 1.2MB（未达 2MB），10 秒后再写 1.2MB -> 合计 2.4MB 应触发
        f1 = watch_dir / "chunk1.dat"
        f1.write_bytes(b"A" * (1200 * 1024))
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_ADDED, "chunk1.dat")], now_mono=200.0)
        assert engine.poll_settle_once(now_mono=210.0) == []  # 未超 60s 不应清零

        f2 = watch_dir / "chunk2.dat"
        f2.write_bytes(b"B" * (1200 * 1024))
        io_state["snap"] = {9001: ("writer.exe", 13 * 1024 * 1024)}
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_ADDED, "chunk2.dat")], now_mono=212.0)

        # 静默满 3 秒结算
        settled = engine.poll_settle_once(now_mono=216.0)
        assert len(settled) == 1
        ev = settled[0]
        assert ev["mode"] == "basic"
        assert ev["net_bytes"] >= 2 * 1024 * 1024
        assert ev["processes"][0]["pid"] == 9001
        assert ev["processes"][0]["name"] == "writer.exe"
        assert ev["processes"][0]["confidence"] == "inferred"
        assert len(notified) == 1

        # 3) 同目录内改名不双算（chunk1.dat -> final.dat）
        f1_ren = watch_dir / "final.dat"
        f1.rename(f1_ren)
        engine.handle_fs_events(
            rule["id"],
            [
                (FILE_ACTION_RENAMED_OLD_NAME, "chunk1.dat"),
                (FILE_ACTION_RENAMED_NEW_NAME, "final.dat"),
            ],
            now_mono=220.0,
        )
        assert engine.poll_settle_once(now_mono=225.0) == []

        # 4) 5 分钟冷却内再触发 1 次增长：记入记录但不重复弹通知
        f3 = watch_dir / "chunk3.dat"
        f3.write_bytes(b"C" * (2500 * 1024))
        engine.handle_fs_events(rule["id"], [(FILE_ACTION_ADDED, "chunk3.dat")], now_mono=250.0)
        settled2 = engine.poll_settle_once(now_mono=255.0)
        assert len(settled2) == 1
        assert len(notified) == 1  # 冷却生效，仍只有 1 次通知
    finally:
        engine.stop()


def test_engine_nested_rules_dedup_and_admin_etw_attribution(isolated_app_data, tmp_path):
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)

    r_parent = dir_watch_store.add_rule({"path": str(parent), "threshold_mb": 1})
    r_child = dir_watch_store.add_rule({"path": str(child), "threshold_mb": 1})

    target_file = child / "dump.bin"
    target_file.write_bytes(b"Z" * (2 * 1024 * 1024))
    fake_etw = _FakeEtw(
        {
            str(target_file): [
                # 先发生真实新建（is_write_intent=True），紧接着 MsMpEng 只读扫盘
                (4444, True, 50.0),
                (5555, False, 50.1),
            ]
        }
    )

    engine = DirWatchEngine(
        is_admin_fn=lambda: True,
        watcher_factory=lambda oe, oo: _DummyWatcher(oe, oo),
        etw_factory=lambda cache: fake_etw,
        write_holders_fn=lambda paths, cache: [],
        settle_quiet_s=1.0,
        tick_interval_s=10.0,
    )
    engine._proc_cache.seed_fallback_names({4444: ("app_writer.exe", 0), 5555: ("MsMpEng.exe", 0)})
    engine.start()
    try:
        assert engine.mode == "etw"
        assert fake_etw.started is True
        # 父目录与子目录同时收到事件，父目录必须自动跳过子目录前缀
        engine.handle_fs_events(
            r_parent["id"], [(FILE_ACTION_ADDED, os.path.join("child", "dump.bin"))], now_mono=51.0
        )
        engine.handle_fs_events(
            r_child["id"], [(FILE_ACTION_ADDED, "dump.bin")], now_mono=51.0
        )
        settled = engine.poll_settle_once(now_mono=53.0)
        assert len(settled) == 1
        assert settled[0]["rule_id"] == r_child["id"]
        assert settled[0]["mode"] == "etw"
        assert settled[0]["processes"][0]["pid"] == 4444
        assert settled[0]["processes"][0]["confidence"] == "exact"

        # 全部规则暂停后 ETW 会话应自动停止释放
        dir_watch_store.toggle_rule(r_parent["id"], False)
        dir_watch_store.toggle_rule(r_child["id"], False)
        engine.reload_rules()
        assert fake_etw.started is False
        assert fake_etw.stopped_count >= 1
    finally:
        engine.stop()


def test_engine_admin_fallback_to_write_holders_for_preopened_file(isolated_app_data, tmp_path):
    watch_dir = tmp_path / "preopen"
    watch_dir.mkdir()
    r = dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 1})
    log_f = watch_dir / "app.log"
    log_f.write_bytes(b"0" * (100 * 1024))

    fake_etw = _FakeEtw({})  # 启动监控前已打开，ETW 无 Create 记录
    engine = DirWatchEngine(
        is_admin_fn=lambda: True,
        watcher_factory=lambda oe, oo: _DummyWatcher(oe, oo),
        etw_factory=lambda cache: fake_etw,
        write_holders_fn=lambda paths, cache: [
            {"pid": 7777, "name": "logger.exe", "exe": r"C:\Tools\logger.exe", "paths": [str(log_f)]}
        ],
        settle_quiet_s=1.0,
        tick_interval_s=10.0,
    )
    engine._proc_cache.seed_fallback_names({7777: ("logger.exe", 0)})
    engine.start()
    try:
        # 首次 MODIFIED 建立 100KB 基线，随后追加 1.5MB
        engine.handle_fs_events(r["id"], [(FILE_ACTION_MODIFIED, "app.log")], now_mono=10.0)
        with open(log_f, "ab") as fh:
            fh.write(b"1" * (1500 * 1024))
        engine.handle_fs_events(r["id"], [(FILE_ACTION_MODIFIED, "app.log")], now_mono=11.0)
        settled = engine.poll_settle_once(now_mono=13.0)
        assert len(settled) == 1
        assert settled[0]["processes"][0]["pid"] == 7777
        assert settled[0]["processes"][0]["confidence"] == "exact"
    finally:
        engine.stop()


# ---- 4. Windows 管理员真机测试（ETW 实抓子进程 + 会话零残留 + 写句柄过滤只读）----


@pytest.mark.skipif(os.name != "nt" or not win_is_admin(), reason="Requires Windows admin")
def test_real_admin_etw_captures_writer_and_cleans_session(isolated_app_data, tmp_path):
    watch_dir = tmp_path / "real_etw_watch"
    watch_dir.mkdir()
    dir_watch_store.add_rule({"path": str(watch_dir), "threshold_mb": 2, "notify": False})
    sess_name = f"WsmcTestEtw_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    captured: list[dict] = []

    engine = DirWatchEngine(
        on_event=captured.append,
        settle_quiet_s=1.3,
        settle_max_hold_s=3.0,
        tick_interval_s=0.2,
        etw_session_name=sess_name,
    )
    engine.start()
    etw_ref = engine._etw
    try:
        assert engine.mode == "etw"
        assert etw_ref is not None and etw_ref.started
        time.sleep(0.3)

        # 启动独立子进程写入 150 个 16KB 碎文件（写完即关）+ 1 个 1.5MB 大文件（合计 ~3.9MB）
        code = (
            f'import os\n'
            f'd = r"{watch_dir}"\n'
            f'blk = b"W" * 16384\n'
            f'for i in range(150):\n'
            f'    with open(os.path.join(d, f"s{{i}}.tmp"), "wb") as f: f.write(blk)\n'
            f'with open(os.path.join(d, "big.bin"), "wb") as f: f.write(b"B" * (1536 * 1024))\n'
        )
        child = subprocess.Popen([sys.executable, "-c", code])
        child.wait(timeout=15)

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not captured:
            time.sleep(0.15)

        assert len(captured) >= 1
        ev = captured[0]
        assert ev["mode"] == "etw"
        assert ev["net_bytes"] >= 2 * 1024 * 1024
        pids = [p["pid"] for p in ev["processes"]]
        assert child.pid in pids
        matched = next(p for p in ev["processes"] if p["pid"] == child.pid)
        assert matched["confidence"] == "exact"
        assert "python" in matched["name"].lower()
    finally:
        engine.stop()

    # 停止后内核 ETW 会话必须彻底释放，零残留
    stats_after = etw_ref.query_session_stats()
    assert stats_after["active"] is False


@pytest.mark.skipif(os.name != "nt" or not win_is_admin(), reason="Requires Windows admin")
def test_real_admin_write_holders_excludes_readonly_process(tmp_path):
    target = tmp_path / "shared_rw.bin"
    target.write_bytes(b"init" * 1024)

    # 进程 A 仅以只读方式打开，进程 B 以追加写方式打开同一文件
    reader = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f'import time; f=open(r"{target}", "rb"); f.read(16); print("R_OK", flush=True); time.sleep(10)',
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    writer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f'import time; f=open(r"{target}", "ab"); f.write(b"x"*64); f.flush(); print("W_OK", flush=True); time.sleep(10)',
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert reader.stdout.readline().strip() == "R_OK"
        assert writer.stdout.readline().strip() == "W_OK"
        cache = ProcessInfoCache()
        res = find_write_holders_admin([str(target)], cache)
        pids = {r["pid"] for r in res}
        assert writer.pid in pids
        assert reader.pid not in pids
    finally:
        reader.terminate()
        writer.terminate()
        reader.wait(timeout=5)
        writer.wait(timeout=5)


# ---- 5. 后端服务动作与托盘文案测试 ---------------------------------------


def test_backend_service_dirwatch_actions_and_tray_format(isolated_app_data, tmp_path):
    watch_dir = tmp_path / "svc_mon"
    watch_dir.mkdir()
    svc = create_backend_service(
        port=0,
        enable_trigger_engine=False,
        enable_dir_watch=False,
    )
    try:
        st0 = svc.scheduler.dispatch("dirwatch.status", {})
        assert st0["ok"] is True
        assert st0["data"]["total_count"] == 0

        add_res = svc.scheduler.dispatch(
            "dirwatch.rules_add",
            {"path": str(watch_dir), "threshold_mb": 25, "note": "测试", "notify": True},
        )
        assert add_res["ok"] is True
        rid = add_res["data"]["rule"]["id"]
        assert add_res["data"]["total_count"] == 1

        upd_res = svc.scheduler.dispatch(
            "dirwatch.rules_update",
            {"id": rid, "threshold_mb": 40, "notify": False},
        )
        assert upd_res["ok"] is True
        assert upd_res["data"]["rule"]["threshold_mb"] == 40
        assert upd_res["data"]["rule"]["notify"] is False

        tog_res = svc.scheduler.dispatch("dirwatch.rules_toggle", {"id": rid, "enabled": False})
        assert tog_res["ok"] is True
        assert tog_res["data"]["rule"]["enabled"] is False

        dir_watch_store.append_event(
            {
                "rule_id": rid,
                "watch_path": str(watch_dir),
                "net_bytes": 60 * 1024 * 1024,
                "processes": [{"pid": 100, "name": "app.exe", "confidence": "exact", "bytes": 60 * 1024 * 1024}],
            }
        )
        ev_res = svc.scheduler.dispatch("dirwatch.events_list", {"rule_id": rid})
        assert ev_res["ok"] is True
        assert ev_res["data"]["count"] == 1

        # 气泡点击唤起标记：消费一次后清空
        svc.request_open_dir_watch_ui("events")
        open1 = svc.scheduler.dispatch("dirwatch.consume_open_panel", {})
        open2 = svc.scheduler.dispatch("dirwatch.consume_open_panel", {})
        assert open1["data"]["tab"] == "events"
        assert open2["data"]["tab"] == ""

        clr_res = svc.scheduler.dispatch("dirwatch.events_clear", {"rule_id": rid})
        assert clr_res["ok"] is True
        assert clr_res["data"]["removed"] == 1

        del_res = svc.scheduler.dispatch("dirwatch.rules_delete", {"id": rid})
        assert del_res["ok"] is True
        assert del_res["data"]["removed"] is True

        # 托盘文案格式化校验
        assert "2" in _format_tray_watch_status({"active_count": 2, "mode": "etw"})
        title, body = _format_watch_balloon(
            {
                "watch_path": str(watch_dir),
                "net_bytes": 120 * 1024 * 1024,
                "processes": [{"name": "WeChat.exe", "confidence": "exact"}],
            }
        )
        assert "120.0 MB" in title
        assert "WeChat.exe" in body
    finally:
        svc.stop()
