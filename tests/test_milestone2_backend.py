"""里程碑 2 验收测试（TDD）：唯一后端调度内核、本地 HTTP/SSE、运行时状态文件与短命扫描进程隔离。

所有测试严格隔离在 ``tmp_path`` 内，绝不触碰本机真实 ``%LOCALAPPDATA%`` 或用户数据目录。
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest


def _http_json(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict]:
    from backend.server import get_local_gui_token

    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    src_val = str(req_headers.get("X-Wsmc-Source") or "").strip().lower()
    if src_val != "cli" and "X-Wsmc-Token" not in req_headers:
        tok = get_local_gui_token(port)
        if tok:
            req_headers["X-Wsmc-Token"] = tok
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw)


def _read_sse_events(
    conn: http.client.HTTPConnection,
    resp: http.client.HTTPResponse,
    *,
    count: int = 1,
    timeout: float = 5.0,
) -> list[tuple[str, dict]]:
    """从打开的 SSE 响应中读取指定数量的业务事件（自动跳过心跳注释行）。"""
    sock = conn.sock or getattr(getattr(resp, "fp", None), "raw", None)
    if sock is not None and hasattr(sock, "settimeout"):
        sock.settimeout(timeout)
    elif hasattr(sock, "_sock") and sock._sock is not None:
        sock._sock.settimeout(timeout)
    events: list[tuple[str, dict]] = []
    ev_name = "message"
    data_lines: list[str] = []
    while len(events) < count:
        line_bytes = resp.readline()
        if not line_bytes:
            break
        line = line_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
        if line.startswith(":"):
            continue
        if line == "":
            if data_lines:
                payload = json.loads("\n".join(data_lines))
                events.append((ev_name, payload))
                ev_name = "message"
                data_lines = []
            continue
        if line.startswith("event:"):
            ev_name = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())
    return events


# ---------------------------------------------------------------------------
# 1. 3 模式注册表、唯一活跃任务槽、取消收尾互斥、按 task_id 精确取消防误杀
# ---------------------------------------------------------------------------


def test_scheduler_three_modes_and_strict_cancel_guard():
    from backend.events import EventHub
    from backend.protocol import MODE_DIRECT, MODE_LONG_TASK, MODE_SERIAL
    from backend.scheduler import BackendScheduler

    hub = EventHub()
    sched = BackendScheduler(hub)

    started = threading.Event()
    allow_cleanup_finish = threading.Event()
    cleanup_entered = threading.Event()

    sched.register("sys.ping", MODE_DIRECT, lambda _args: {"pong": True})
    sched.register("snap.rename", MODE_SERIAL, lambda args: {"renamed": args["name"]})

    def long_job(ctx, _args):
        started.set()
        while not ctx.cancel_event.is_set():
            ctx.update_progress({"step": "running"})
            time.sleep(0.02)
        cleanup_entered.set()
        allow_cleanup_finish.wait(timeout=3.0)
        return {"cleaned": True}

    sched.register("scan.fake", MODE_LONG_TASK, long_job)

    # 1) 空闲时串行动作可正常执行
    r_ok = sched.dispatch("snap.rename", {"name": "a"})
    assert r_ok["ok"] is True
    assert r_ok["data"] == {"renamed": "a"}

    # 2) 启动长任务立即返回 task_id，且进入活跃槽
    r_long = sched.dispatch("scan.fake", {}, source="cli")
    assert r_long["ok"] is True
    task_id = r_long["data"]["task_id"]
    assert started.wait(timeout=2.0)

    # 3) 长任务运行中：直通动作放行，串行动作与第二个长任务均立刻被拒 BUSY
    r_dir = sched.dispatch("sys.ping", {})
    assert r_dir["ok"] is True and r_dir["data"] == {"pong": True}

    r_ser_busy = sched.dispatch("snap.rename", {"name": "b"})
    assert r_ser_busy["ok"] is False
    assert r_ser_busy["error"]["code"] == "BUSY"

    r_long2 = sched.dispatch("scan.fake", {})
    assert r_long2["ok"] is False
    assert r_long2["error"]["code"] == "BUSY"

    # 4) 错误的 task_id 取消请求不能误杀当前任务
    r_wrong = sched.cancel_task(task_id="wrong-task-id")
    assert r_wrong["ok"] is True
    assert r_wrong["data"]["matched"] is False
    assert sched.get_status()["active_task"]["state"] == "running"

    # 5) 正确 task_id 取消进入 cancelling 收尾态；清理完成前新任务仍必须被拒（防抢跑撞车）
    r_cancel = sched.cancel_task(task_id=task_id)
    assert r_cancel["ok"] is True
    assert r_cancel["data"]["matched"] is True
    assert cleanup_entered.wait(timeout=2.0)
    assert sched.get_status()["active_task"]["state"] == "cancelling"

    r_race = sched.dispatch("scan.fake", {})
    assert r_race["ok"] is False
    assert r_race["error"]["code"] == "BUSY"

    # 6) 清理完毕后槽位归空闲，可接受下一个任务
    allow_cleanup_finish.set()
    deadline = time.time() + 3.0
    while time.time() < deadline and sched.get_status()["active_task"] is not None:
        time.sleep(0.02)
    assert sched.get_status()["active_task"] is None

    r_after = sched.dispatch("snap.rename", {"name": "after"})
    assert r_after["ok"] is True and r_after["data"] == {"renamed": "after"}


# ---------------------------------------------------------------------------
# 2. 分步交互式确认（等待确认态、过期编号拒收、超时安全中止兜底、无 GUI 回调）
# ---------------------------------------------------------------------------


def test_scheduler_interactive_ask_reply_and_timeout():
    from backend.events import EventHub
    from backend.protocol import MODE_LONG_TASK
    from backend.scheduler import BackendScheduler

    hub = EventHub()
    no_gui_alerts: list[dict] = []
    sched = BackendScheduler(hub, on_no_gui_ask=lambda info: no_gui_alerts.append(info))

    results: list[str] = []

    def migrate_job(ctx, args):
        ans = ctx.ask_user("target_exists", {"path": "D:\\Demo"}, timeout_s=args["timeout_s"])
        results.append(ans)
        return {"answer": ans}

    sched.register("migrate.test", MODE_LONG_TASK, migrate_job)

    # 场景 A：正常弹窗答复 + 过期编号拒收 + 无 GUI 连接触发托盘气泡回调
    r1 = sched.dispatch("migrate.test", {"timeout_s": 5.0})
    assert r1["ok"] is True
    deadline = time.time() + 2.0
    ask_id = None
    while time.time() < deadline:
        st = sched.get_status()
        if st["pending_ask"] is not None:
            ask_id = st["pending_ask"]["ask_id"]
            break
        time.sleep(0.02)
    assert ask_id is not None
    assert len(no_gui_alerts) == 1
    assert sched.get_status()["active_task"]["state"] == "waiting_ask"

    # 错误的 ask_id 被拒
    bad = sched.answer_ask(ask_id + 99, "continue")
    assert bad["ok"] is False and bad["error"]["code"] == "ASK_EXPIRED"

    # 正确 ask_id 唤醒并完成
    good = sched.answer_ask(ask_id, "force")
    assert good["ok"] is True
    deadline = time.time() + 2.0
    while time.time() < deadline and sched.get_status()["active_task"] is not None:
        time.sleep(0.02)
    assert results == ["force"]

    # 场景 B：无人应答超时后自动返回 cancel 安全中止兜底
    results.clear()
    r2 = sched.dispatch("migrate.test", {"timeout_s": 0.15})
    assert r2["ok"] is True
    deadline = time.time() + 2.0
    while time.time() < deadline and sched.get_status()["active_task"] is not None:
        time.sleep(0.02)
    assert results == ["cancel"]
    assert sched.get_status()["pending_ask"] is None


# ---------------------------------------------------------------------------
# 3. 本地 HTTP RPC、请求级语言隔离、全局 SSE 首帧同步、静态页内存缓存免疫删盘
# ---------------------------------------------------------------------------


def test_http_server_rpc_lang_isolation_sse_snapshot_and_cached_static(tmp_path):
    from core import i18n
    from backend.events import EventHub
    from backend.protocol import MODE_DIRECT, MODE_LONG_TASK
    from backend.scheduler import BackendScheduler
    from backend.server import BackendHttpServer

    # 构造临时 web 目录并启用内存缓存，然后把磁盘目录删光验证零白屏
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "index.html").write_text("<html><body>WhoShitsOnMyC-OK</body></html>", encoding="utf-8")
    (web_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")

    hub = EventHub()
    sched = BackendScheduler(hub)

    # 验证请求级语言隔离不污染全局语言，且后台长任务线程保留发起请求时的语言
    i18n.set_lang("zh")
    sched.register(
        "i18n.echo",
        MODE_DIRECT,
        lambda _args: {"msg": i18n.t("中文", "English"), "lang": i18n.get_lang()},
    )

    hold = threading.Event()

    def lang_task(ctx, _args):
        ctx.emit("task-lang-check", {"msg": i18n.t("后台中文", "BgEnglish")})
        hold.wait(timeout=3.0)
        return {"ok": True}

    sched.register("i18n.bg", MODE_LONG_TASK, lang_task)

    runtime_file = tmp_path / "WhoShitsOnMyC.runtime.json"
    srv = BackendHttpServer(
        sched,
        hub,
        web_dir=str(web_dir),
        cache_static=True,
        runtime_file=str(runtime_file),
    )
    srv.start()
    try:
        # 1) 删掉磁盘上的 web/ 后依然能从内存缓存完整提供静态页，且阻拦路径穿越
        (web_dir / "index.html").unlink()
        (web_dir / "app.js").unlink()
        web_dir.rmdir()

        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/", timeout=3.0) as resp:
            assert resp.status == 200
            assert "WhoShitsOnMyC-OK" in resp.read().decode("utf-8")

        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3.0)
        conn.request("GET", "/../secret.txt")
        r_trav = conn.getresponse()
        r_trav.read()
        conn.close()
        assert r_trav.status in (400, 403, 404)

        # 2) 请求级 X-Wsmc-Lang 严格隔离，绝不污染全局语言
        st_en, body_en = _http_json(
            srv.port, "POST", "/api/cmd/i18n.echo", {}, headers={"X-Wsmc-Lang": "en"}
        )
        assert st_en == 200 and body_en["data"]["msg"] == "English"
        assert i18n.get_lang() == "zh"

        # 3) 先启动长任务，再连上全局 SSE，验证第一帧 state-snapshot 立刻包含活跃任务
        st_bg, body_bg = _http_json(
            srv.port, "POST", "/api/cmd/i18n.bg", {}, headers={"X-Wsmc-Lang": "en"}
        )
        assert st_bg == 200 and body_bg["ok"] is True
        task_id = body_bg["data"]["task_id"]

        sse_conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5.0)
        sse_conn.request("GET", f"/api/events?client=gui&token={srv.gui_token}")
        sse_resp = sse_conn.getresponse()
        assert sse_resp.status == 200
        first_events = _read_sse_events(sse_conn, sse_resp, count=1, timeout=3.0)
        assert first_events[0][0] == "state-snapshot"
        assert first_events[0][1]["active_task"]["task_id"] == task_id
        assert hub.gui_subscriber_count() >= 1

        hold.set()
        sse_resp.close()
        sse_conn.close()
    finally:
        hold.set()
        srv.stop()


# ---------------------------------------------------------------------------
# 4. 运行时状态文件落点、instance_id 验真、僵尸清理、新版/提权空闲优雅交接与忙碌拒绝
# ---------------------------------------------------------------------------


def test_runtime_file_discovery_zombie_and_graceful_handover(tmp_path):
    from backend.events import EventHub
    from backend.protocol import MODE_LONG_TASK
    from backend.runtime_state import discover_running_backend, request_handover_if_needed
    from backend.scheduler import BackendScheduler
    from backend.server import BackendHttpServer

    runtime_file = tmp_path / "WhoShitsOnMyC.runtime.json"

    # 1) 写入伪造僵尸文件（无服务监听）→ 验真返回 None
    runtime_file.write_text(
        json.dumps({"port": 59991, "pid": 999999, "instance_id": "dead-id"}),
        encoding="utf-8",
    )
    assert discover_running_backend(str(runtime_file), timeout=0.4) is None

    # 2) 启动真实旧版非管理员后端并启动一个长任务 → 交接必须被 BUSY 拒绝，绝不强杀
    hub = EventHub()
    sched = BackendScheduler(hub)
    release_job = threading.Event()
    started = threading.Event()

    def busy_job(ctx, _args):
        started.set()
        release_job.wait(timeout=5.0)
        return {"done": True}

    sched.register("work.busy", MODE_LONG_TASK, busy_job)

    srv = BackendHttpServer(
        sched,
        hub,
        runtime_file=str(runtime_file),
        app_version="1.2.0",
        is_admin=False,
    )
    srv.start()
    try:
        found = discover_running_backend(str(runtime_file), timeout=2.0)
        assert found is not None
        assert found["instance_id"] == srv.instance_id
        assert found["port"] == srv.port

        # 忙碌时发起新版/管理员交接 → 必须拒绝
        sched.dispatch("work.busy", {})
        assert started.wait(timeout=2.0)
        outcome_busy = request_handover_if_needed(
            found, my_version="1.2.1", my_admin=True, timeout=2.0
        )
        assert outcome_busy["status"] == "busy"
        assert discover_running_backend(str(runtime_file), timeout=1.0) is not None

        # 释放任务回到空闲 → 再次请求交接 → 旧后端优雅退出并释放运行时文件
        release_job.set()
        deadline = time.time() + 2.0
        while time.time() < deadline and sched.get_status()["active_task"] is not None:
            time.sleep(0.02)

        outcome_ok = request_handover_if_needed(
            found, my_version="1.2.1", my_admin=True, timeout=3.0
        )
        assert outcome_ok["status"] == "handed_over"
        assert discover_running_backend(str(runtime_file), timeout=0.5) is None
        assert not runtime_file.exists()
    finally:
        release_job.set()
        srv.stop()


# ---------------------------------------------------------------------------
# 5. CLI 流式扫描连接断开仅按自身 task_id 自动取消（不误杀其他任务）
# ---------------------------------------------------------------------------


def test_cli_stream_scan_disconnect_cancels_only_own_task(tmp_path):
    from backend.events import EventHub
    from backend.protocol import MODE_LONG_TASK
    from backend.scheduler import BackendScheduler
    from backend.server import BackendHttpServer

    hub = EventHub()
    sched = BackendScheduler(hub)
    cancelled_ids: list[str] = []
    scan_entered = threading.Event()

    def slow_scan(ctx, _args):
        scan_entered.set()
        for i in range(100):
            if ctx.cancel_event.is_set():
                cancelled_ids.append(ctx.task_id)
                ctx.emit("scan-cancelled", {"task_id": ctx.task_id})
                return {"cancelled": True}
            ctx.emit("scan-progress", {"files": i * 10, "current": f"dir/{i}"})
            time.sleep(0.05)
        ctx.emit("scan-done", {"snapshot": {"path": "x.db"}})
        return {"ok": True}

    sched.register("scan.start", MODE_LONG_TASK, slow_scan)

    srv = BackendHttpServer(
        sched,
        hub,
        runtime_file=str(tmp_path / "rt.json"),
    )
    srv.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5.0)
        conn.request(
            "POST",
            "/api/stream/scan",
            body=json.dumps({"root": str(tmp_path)}),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        assert resp.status == 200
        evs = _read_sse_events(conn, resp, count=2, timeout=3.0)
        assert evs[0][0] == "task-started"
        own_task_id = evs[0][1]["task_id"]
        assert scan_entered.wait(timeout=2.0)

        # 客户端突然断开连接 → 服务端自动取消该 task_id
        resp.close()
        conn.close()

        deadline = time.time() + 3.0
        while time.time() < deadline and own_task_id not in cancelled_ids:
            time.sleep(0.03)
        assert own_task_id in cancelled_ids
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# 6. 短命扫描工作进程隔离真实运行：扫描临时目录落盘、实时进度回调、退出即回收
# ---------------------------------------------------------------------------


def test_isolated_scan_worker_scans_temp_tree_and_exits_cleanly(tmp_path):
    from backend.scan_worker import run_isolated_scan

    target_dir = tmp_path / "sample_root"
    target_dir.mkdir()
    (target_dir / "a.txt").write_bytes(b"hello world" * 100)
    sub = target_dir / "sub"
    sub.mkdir()
    (sub / "b.bin").write_bytes(b"0123456789" * 200)

    out_dir = tmp_path / "snaps"
    out_dir.mkdir()

    progress_seen: list[dict] = []
    cancel_evt = threading.Event()

    result = run_isolated_scan(
        root=str(target_dir),
        out_dir=str(out_dir),
        compress=False,
        no_mft=True,
        lang="zh",
        cancel_event=cancel_evt,
        on_progress=lambda p: progress_seen.append(dict(p)),
    )

    assert result["ok"] is True
    snap = result["snapshot"]
    assert os.path.isfile(snap["path"])
    assert snap["file_count"] == 2
    assert snap["total_size"] == 1100 + 2000


# ---------------------------------------------------------------------------
# 7. 后端核心业务动作集成：批量待删除（长任务）与命令行切换对比广播同步事件
# ---------------------------------------------------------------------------


def test_backend_service_batch_delete_and_compare_change_broadcast(tmp_path, monkeypatch):
    from core import store
    from backend.service import create_backend_service

    # 严格隔离 store 到 tmp_path
    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    svc = create_backend_service(runtime_file=str(tmp_path / "rt.json"))
    svc.start()
    try:
        # 构造待删除目标文件（均在 tmp_path 下）
        root = tmp_path / "del_root"
        root.mkdir()
        f1 = root / "one.tmp"
        f2 = root / "two.tmp"
        f1.write_text("111", encoding="utf-8")
        f2.write_text("222", encoding="utf-8")

        # 订阅全局 SSE 监听 delete-done
        sse_conn = http.client.HTTPConnection("127.0.0.1", svc.port, timeout=5.0)
        sse_conn.request("GET", f"/api/events?client=gui&token={svc.gui_token}")
        sse_resp = sse_conn.getresponse()
        _read_sse_events(sse_conn, sse_resp, count=1, timeout=3.0)

        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/delete.start_batch",
            {
                "root": str(root),
                "items": [
                    {"rel_path": "one.tmp", "is_dir": False},
                    {"rel_path": "two.tmp", "is_dir": False},
                ],
                "permanent": True,
            },
        )
        assert st == 200 and body["ok"] is True

        # 等待 delete-done 事件
        done_payload = None
        deadline = time.time() + 5.0
        while time.time() < deadline and done_payload is None:
            evs = _read_sse_events(sse_conn, sse_resp, count=1, timeout=2.0)
            for name, payload in evs:
                if name == "delete-done":
                    done_payload = payload
                    break
        sse_resp.close()
        sse_conn.close()

        assert done_payload is not None
        assert done_payload["deleted"] == 2
        assert done_payload["failed"] == 0
        assert not f1.exists() and not f2.exists()

        # 验证命令行切换对比快照时，全局 SSE 收到带 source='cli' 的 compare-changed 广播
        snap_root = tmp_path / "cmp_root"
        snap_root.mkdir()
        (snap_root / "x.txt").write_bytes(b"12345")
        snaps_dir = tmp_path / "cmp_snaps"
        snaps_dir.mkdir()
        from core.scanner import scan_to_snapshot

        old_db = str(snaps_dir / "old.db")
        new_db = str(snaps_dir / "new.db")
        scan_to_snapshot(str(snap_root), old_db, no_mft=True)
        (snap_root / "y.txt").write_bytes(b"abcdefg")
        scan_to_snapshot(str(snap_root), new_db, no_mft=True)

        sse2_conn = http.client.HTTPConnection("127.0.0.1", svc.port, timeout=5.0)
        sse2_conn.request("GET", f"/api/events?client=gui&token={svc.gui_token}")
        sse2_resp = sse2_conn.getresponse()
        _read_sse_events(sse2_conn, sse2_resp, count=1, timeout=3.0)

        st_cmp, body_cmp = _http_json(
            svc.port,
            "POST",
            "/api/cmd/compare.open",
            {"old_path": old_db, "new_path": new_db},
            headers={"X-Wsmc-Source": "cli"},
        )
        assert st_cmp == 200 and body_cmp["ok"] is True

        cmp_ev = None
        deadline = time.time() + 3.0
        while time.time() < deadline and cmp_ev is None:
            evs = _read_sse_events(sse2_conn, sse2_resp, count=1, timeout=2.0)
            for name, payload in evs:
                if name == "compare-changed":
                    cmp_ev = payload
                    break
        sse2_resp.close()
        sse2_conn.close()

        assert cmp_ev is not None
        assert cmp_ev["source"] == "cli"
        assert os.path.abspath(cmp_ev["old_path"]) == os.path.abspath(old_db)
        assert os.path.abspath(cmp_ev["new_path"]) == os.path.abspath(new_db)
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# 8. 定时任务触发前向已打开 GUI 推送倒计时预警，且倒计时中途取消不启动扫描
# ---------------------------------------------------------------------------


def test_schedule_scan_emits_countdown_to_gui_and_supports_cancel_during_countdown(tmp_path):
    from backend.service import create_backend_service

    scan_dir = tmp_path / "sched_root"
    scan_dir.mkdir()
    (scan_dir / "f.txt").write_bytes(b"abc")
    out_dir = tmp_path / "sched_out"
    out_dir.mkdir()

    svc = create_backend_service(runtime_file=str(tmp_path / "rt_sched.json"))
    svc.start()
    try:
        sse_conn = http.client.HTTPConnection("127.0.0.1", svc.port, timeout=5.0)
        sse_conn.request("GET", f"/api/events?client=gui&token={svc.gui_token}")
        sse_resp = sse_conn.getresponse()
        _read_sse_events(sse_conn, sse_resp, count=1, timeout=3.0)

        st, body = _http_json(
            svc.port,
            "POST",
            "/api/cmd/scan.start",
            {
                "root": str(scan_dir),
                "out_dir": str(out_dir),
                "no_mft": True,
                "compress": False,
                "countdown_s": 5,
            },
            headers={"X-Wsmc-Source": "schedule"},
        )
        assert st == 200 and body["ok"] is True
        task_id = body["data"]["task_id"]

        # 应该先收到 schedule-countdown 事件
        countdown_ev = None
        deadline = time.time() + 3.0
        while time.time() < deadline and countdown_ev is None:
            evs = _read_sse_events(sse_conn, sse_resp, count=1, timeout=2.0)
            for name, payload in evs:
                if name == "schedule-countdown":
                    countdown_ev = payload
                    break
        assert countdown_ev is not None
        assert countdown_ev["seconds"] == 5

        # 倒计时中途取消 → 直接取消且输出目录不生成任何快照
        st_c, body_c = _http_json(
            svc.port, "POST", "/api/control/cancel", {"task_id": task_id}
        )
        assert st_c == 200 and body_c["data"]["matched"] is True

        cancelled_seen = False
        deadline = time.time() + 3.0
        while time.time() < deadline and not cancelled_seen:
            evs = _read_sse_events(sse_conn, sse_resp, count=1, timeout=2.0)
            for name, _payload in evs:
                if name in ("scan-cancelled", "task-cancelled"):
                    cancelled_seen = True
                    break
        sse_resp.close()
        sse_conn.close()

        assert cancelled_seen is True
        assert list(out_dir.iterdir()) == []
    finally:
        svc.stop()
