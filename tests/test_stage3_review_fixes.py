"""阶段二 & 阶段三 Code Review 7 项实锤缺陷的 TDD 回归测试。"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
from pathlib import Path

import pytest

from backend import danger_confirm
from backend.service import create_backend_service
from backend.trigger_engine import TriggerEngine
from core import schedules, store


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    store._storage_initialized = False
    store._storage_ok = False
    store._data_wiped = False
    store.initialize_storage()
    yield tmp_path


def test_schedules_write_refuses_to_overwrite_when_file_unreadable_or_corrupt(isolated_env: Path):
    """缺陷 #5-1：schedules.json 损坏或读盘失败时，写操作不得用空列表覆盖清空原有规则。"""
    target = isolated_env / "watch_dir"
    target.mkdir()
    schedules.add_rule({"root": str(target), "kind": "free_below", "threshold_gb": 10})
    sched_path = Path(schedules._schedules_path())
    assert sched_path.is_file()

    # 模拟磁盘文件损坏（非法 JSON）
    corrupt_content = "{corrupt json"
    sched_path.write_text(corrupt_content, encoding="utf-8")

    # list_rules 只读降级返回空不崩
    assert schedules.list_rules() == []

    # 但写操作必须抛出 ScheduleError 并保留磁盘原文件不被覆盖清空！
    with pytest.raises(schedules.ScheduleError) as exc_info:
        schedules.add_rule({"root": str(target), "kind": "free_below", "threshold_gb": 5})
    assert exc_info.value.code == "STORAGE_READ_ERROR"
    assert sched_path.read_text(encoding="utf-8") == corrupt_content


def test_trigger_engine_fires_on_zero_free_bytes_and_skips_query_failure(isolated_env: Path):
    """缺陷 #5-2：真实剩余 0 字节（磁盘彻底写满）应触发 free_below；查询失败（None / <0）才跳过。"""
    target = isolated_env / "full_disk"
    target.mkdir()
    rule = schedules.add_rule({"root": str(target), "kind": "free_below", "threshold_gb": 5})
    dispatched: list[dict] = []

    def fake_dispatch(action, args, **_kw):
        dispatched.append({"action": action, "args": args})
        return {"ok": True, "data": {"task_id": "t1"}}

    # 1) 查询失败（返回 -1 或 None）：不应误触发
    eng_fail = TriggerEngine(
        dispatch_fn=fake_dispatch,
        is_idle_fn=lambda: True,
        free_bytes_fn=lambda _p: -1,
    )
    assert eng_fail.evaluate_once(now_dt=datetime.datetime(2026, 11, 29, 12, 0)) is None
    assert len(dispatched) == 0

    # 2) 真实剩余 0 字节：必须触发！
    eng_zero = TriggerEngine(
        dispatch_fn=fake_dispatch,
        is_idle_fn=lambda: True,
        free_bytes_fn=lambda _p: 0,
    )
    fired = eng_zero.evaluate_once(now_dt=datetime.datetime(2026, 11, 29, 12, 1))
    assert fired == rule["id"]
    assert len(dispatched) == 1


def test_danger_confirm_source_unregisters_class_and_supports_warn_palette_and_dynamic_btn():
    """缺陷 #4：原生确认窗关闭后必须注销窗口类，区分 warn/danger 配色，并动态测算长按钮宽度。"""
    src = Path(danger_confirm.__file__).read_text(encoding="utf-8")
    assert "UnregisterClassW" in src
    assert "GetTextExtentPoint32W" in src
    assert "col_warn" in src


def test_node_cli_schedule_contract_and_business_error_exit_code_e2e(isolated_env: Path):
    """缺陷 #1 + #3 跨进程真联调：CLI 定时任务字段精确落盘 + 重复规则等业务错误返回非零退出码。"""
    repo_root = Path(__file__).resolve().parent.parent
    cli_bin = repo_root / "packages" / "cli" / "bin" / "wsmc.js"
    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")
    watch = isolated_env / "watch_c"
    watch.mkdir()

    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
        danger_confirmer=lambda _req: "cancelled",
    )
    svc.start()

    def run_wsmc(*cli_args: str, json_mode: bool = True) -> tuple[int, str, str]:
        env = dict(os.environ)
        env["WSMC_RUNTIME_FILE"] = runtime_path
        env["WSMC_INSTALL_FILE"] = str(isolated_env / "WhoShitsOnMyC.install.json")
        args = ["node", str(cli_bin), *cli_args]
        if json_mode:
            args.append("--json")
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        return proc.returncode, proc.stdout, proc.stderr

    try:
        # 1) free_below 必须精确存成 kind=free_below, threshold_gb=12
        rc, out, _ = run_wsmc("schedule", "add", str(watch), "--type", "free_below", "--threshold-gb", "12")
        assert rc == 0
        body = json.loads(out)
        assert body["ok"] is True
        rule = body["data"]["rule"]
        assert rule["kind"] == "free_below"
        assert rule["threshold_gb"] == 12

        # 2) 重复添加同一规则 -> 后端返回业务错误 data.error，CLI 必须返回非零退出码且 ok=false
        rc, out, _ = run_wsmc("schedule", "add", str(watch), "--type", "free_below", "--threshold-gb", "12")
        assert rc != 0
        err_body = json.loads(out)
        assert err_body["ok"] is False
        assert err_body["error"]["code"] == "DUPLICATE_SCHEDULE"

        # 3) interval 规则必须精确存成 kind=time, mode=interval, hours=4
        rc, out, _ = run_wsmc("schedule", "add", str(watch), "--type", "time", "--mode", "interval", "--hours", "4")
        assert rc == 0
        r_int = json.loads(out)["data"]["rule"]
        assert r_int["kind"] == "time"
        assert r_int["mode"] == "interval"
        assert r_int["hours"] == 4

        # 4) daily 规则 --time 22:35 必须精确存成 hour=22, minute=35
        rc, out, _ = run_wsmc("schedule", "add", str(watch), "--type", "time", "--mode", "daily", "--time", "22:35")
        assert rc == 0
        r_daily = json.loads(out)["data"]["rule"]
        assert r_daily["kind"] == "time"
        assert r_daily["mode"] == "daily"
        assert r_daily["hour"] == 22
        assert r_daily["minute"] == 35

        # 5) 人类可读 schedule list 不得出现 undefined
        rc, out, _ = run_wsmc("schedule", "list", json_mode=False)
        assert rc == 0
        assert "undefined" not in out
        assert "12 GB" in out
        assert "4 小时" in out
        assert "22:35" in out

        # 6) 无活跃对比直接 diff ls -> 必须返回非零退出码
        rc, out, _ = run_wsmc("diff", "ls", "Users")
        assert rc != 0
        assert json.loads(out)["ok"] is False
    finally:
        svc.stop()


def test_stream_fast_failing_scan_never_hangs_on_lost_terminal_event(isolated_env: Path):
    """第二轮缺陷 #1：极快失败的流式任务（目录不存在秒发 scan-error）绝不丢终态事件而挂死。"""
    import urllib.request

    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")
    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
        danger_confirmer=lambda _req: "confirmed",
    )
    port = svc.start()
    try:
        # 连续跑 10 次秒失败的流式扫描，若存在先启后订竞态必然极易超时挂死
        for idx in range(10):
            data = json.dumps({"root": str(isolated_env / f"definitely_not_exists_{idx}")}).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/stream/scan",
                data=data,
                method="POST",
                headers={"Content-Type": "application/json", "X-Wsmc-Source": "cli"},
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                assert resp.status == 200
                raw = resp.read().decode("utf-8")
            assert "event: scan-error" in raw or "event: task-finished" in raw
    finally:
        svc.stop()


def test_danger_confirm_guard_rechecks_idle_inside_lock_and_resolves_system_theme(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
):
    """第二轮缺陷 #3：确认锁内重检空闲态避免并发白弹二次窗，且跟随系统主题正确解析 dark/light。"""
    import threading
    import time

    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")
    seen_themes: list[str] = []
    confirm_calls = 0
    first_entered = threading.Event()
    release_first = threading.Event()

    monkeypatch.setattr(store, "get_theme", lambda: "system")
    monkeypatch.setattr(store, "resolve_theme", lambda _v: "dark")

    def fake_confirmer(req) -> str:
        nonlocal confirm_calls
        confirm_calls += 1
        seen_themes.append(req.theme)
        if confirm_calls == 1:
            first_entered.set()
            release_first.wait(timeout=3)
        return "confirmed"

    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
        danger_confirmer=fake_confirmer,
    )
    # 模拟确认 1 放行后，后端立刻变为忙碌，此时排队进锁的请求 2 必须直接返回 BUSY 而不弹第二次窗
    busy_flag = {"busy": False}
    monkeypatch.setattr(svc.scheduler, "is_idle", lambda: not busy_flag["busy"])

    results: list[dict | None] = [None, None]

    def call_guard(idx: int) -> None:
        results[idx] = svc._guard_cli_danger_action(
            "compare.delete_path",
            {"root": str(isolated_env), "rel_path": f"f{idx}.tmp", "permanent": True},
            lang="zh",
            source="cli",
        )

    t1 = threading.Thread(target=call_guard, args=(0,))
    t2 = threading.Thread(target=call_guard, args=(1,))
    t1.start()
    assert first_entered.wait(timeout=2)
    t2.start()
    time.sleep(0.05)  # 让 t2 已经过了锁外空闲检查并阻塞在 _danger_confirm_lock 上
    busy_flag["busy"] = True
    release_first.set()
    t1.join(timeout=3)
    t2.join(timeout=3)

    assert results[0] is None  # 第 1 个获批
    assert results[1] is not None and results[1]["error"]["code"] == "BUSY"
    assert confirm_calls == 1  # 第 2 个在锁内重检发现忙碌，绝不白弹第二次窗
    assert seen_themes == ["dark"]  # system 主题被正确解析为 dark


def test_danger_confirm_lifts_edit_limit_and_uses_dynamic_countdown_right_bound():
    """第二轮缺陷 #4：原生确认窗解除 EDIT 30KB 字符上限，且倒计时右边界按 confirm_x 动态对齐。"""
    src = Path(danger_confirm.__file__).read_text(encoding="utf-8")
    assert "0x00C5" in src  # EM_SETLIMITTEXT
    assert "0x000C" in src  # WM_SETTEXT
    assert "confirm_x" in src and 'state["confirm_x"]' in src
