"""阶段三后端 TDD 验收测试：持久化位置记录、CLI 高危确认拦截、免确认开关与通用流式长任务。"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from backend.runtime_state import (
    install_file_for_runtime,
    read_install_state,
    read_runtime_state,
)
from backend.service import create_backend_service
from core import store


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """完全隔离 LOCALAPPDATA、runtime 与 install 状态文件，绝不触碰真实用户目录。"""
    local_app = tmp_path / "local_app"
    local_app.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setenv("WSMC_RUNTIME_FILE", str(tmp_path / "WhoShitsOnMyC.runtime.json"))
    monkeypatch.setenv("WSMC_INSTALL_FILE", str(tmp_path / "WhoShitsOnMyC.install.json"))

    # 重置 store 缓存并重新初始化到临时目录
    store._reset_for_tests() if hasattr(store, "_reset_for_tests") else None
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


def _http_post_json(
    port: int,
    path: str,
    payload: dict | None = None,
    *,
    source: str = "cli",
    lang: str = "zh",
    gui_token: str | None = None,
) -> tuple[int, dict]:
    from backend.server import get_local_gui_token

    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Wsmc-Source": source,
        "X-Wsmc-Lang": lang,
    }
    if source in ("gui", "schedule"):
        tok = get_local_gui_token(port) if gui_token is None else gui_token
        if tok:
            headers["X-Wsmc-Token"] = tok
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(body)


def test_install_state_persists_after_shutdown_and_cleared_on_wipe(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    """后台启动写持久化位置记录；正常退出不删除；卸载清空数据时一并清除。"""
    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")
    install_path = install_file_for_runtime(runtime_path)

    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
        danger_confirmer=lambda _req: "confirmed",
    )
    svc.start()
    try:
        assert read_runtime_state(runtime_path) is not None
        inst = read_install_state(install_path)
        assert inst is not None
        assert inst.get("exe_path")
        assert isinstance(inst.get("launch_cmd"), list) and len(inst["launch_cmd"]) >= 1
    finally:
        svc.stop()

    # 正常退出后 runtime 文件已删，但持久化位置记录保留供 CLI 后续自动拉起
    assert read_runtime_state(runtime_path) is None
    inst_after_stop = read_install_state(install_path)
    assert inst_after_stop is not None
    assert inst_after_stop.get("exe_path")

    # 卸载清空数据时一并移除持久化位置记录（mock 计划任务避免触碰系统）
    monkeypatch.setattr("core.win_task.query_task_status", lambda: {"installed": False})
    svc2 = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
        danger_confirmer=lambda _req: "confirmed",
    )
    port = svc2.start()
    try:
        status, body = _http_post_json(port, "/api/cmd/uninstall.wipe", {"delete_data": True}, source="cli")
        assert status == 200
        assert body["ok"] is True
    finally:
        svc2.stop()

    assert read_install_state(install_path) is None


def test_cli_auto_approve_danger_setting_roundtrip_and_cli_mutable(isolated_env: Path):
    """cli_auto_approve_danger 默认关闭，禁止外部 CLI 开启，仅允许桌面 GUI 开启与 CLI 关闭，reset 需高危确认。"""
    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")
    confirm_decision = {"value": "cancelled"}
    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
        danger_confirmer=lambda _req: confirm_decision["value"],
    )
    port = svc.start()
    try:
        st, body = _http_post_json(port, "/api/cmd/settings.get", {}, source="cli")
        assert st == 200
        assert body["data"]["cli_auto_approve_danger"] is False

        # 安全防线：禁止外部 CLI 擅自开启 cli_auto_approve_danger
        st, body = _http_post_json(
            port,
            "/api/cmd/settings.apply",
            {"cli_auto_approve_danger": True},
            source="cli",
        )
        assert st == 403
        assert body["ok"] is False
        assert body["error"]["code"] == "FORBIDDEN"
        assert store.get_cli_auto_approve_danger() is False

        # 合法桌面 GUI（持会话凭据）可开启
        st, body = _http_post_json(
            port,
            "/api/cmd/settings.apply",
            {"cli_auto_approve_danger": True},
            source="gui",
        )
        assert st == 200
        assert body["ok"] is True
        assert body["data"]["cli_auto_approve_danger"] is True
        assert store.get_cli_auto_approve_danger() is True

        # 允许 CLI 主动收紧关闭开关
        st, body = _http_post_json(
            port,
            "/api/cmd/settings.apply",
            {"cli_auto_approve_danger": False},
            source="cli",
        )
        assert st == 200
        assert store.get_cli_auto_approve_danger() is False

        # CLI 执行 settings.reset 须经过高危确认窗（取消拦截，确认后执行）
        st, body = _http_post_json(port, "/api/cmd/settings.reset", {}, source="cli")
        assert st == 403 and body["error"]["code"] == "USER_CANCELLED"
        confirm_decision["value"] = "confirmed"
        st, body = _http_post_json(port, "/api/cmd/settings.reset", {}, source="cli")
        assert st == 200
        assert store.get_cli_auto_approve_danger() is False
    finally:
        svc.stop()


def test_cli_danger_action_triggers_confirm_and_blocks_on_cancel_or_timeout(isolated_env: Path):
    """默认关闭免确认时，CLI 高危操作必经确认窗；取消或超时拒绝落盘，确认后正常执行；GUI 来源不弹 CLI 确认窗。"""
    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")
    target_root = isolated_env / "sandbox_root"
    target_root.mkdir()
    victim = target_root / "temp_cache.bin"
    victim.write_bytes(b"x" * 1024)

    seen_requests: list = []
    decision = {"value": "cancelled"}

    def fake_confirmer(req) -> str:
        seen_requests.append(req)
        return decision["value"]

    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
        danger_confirmer=fake_confirmer,
    )
    port = svc.start()
    try:
        # 1) 用户取消：文件完好无损，返回 USER_CANCELLED，且提示文案符合规范
        st, body = _http_post_json(
            port,
            "/api/cmd/compare.delete_path",
            {"root": str(target_root), "rel_path": "temp_cache.bin", "permanent": True},
            source="cli",
        )
        assert st == 403
        assert body["ok"] is False
        assert body["error"]["code"] == "USER_CANCELLED"
        assert body["error"]["details"].get("dialog") == "danger_confirm"
        assert body["error"]["details"].get("exiting") is False
        assert victim.exists()
        assert len(seen_requests) == 1
        req0 = seen_requests[0]
        assert "数据安全需谨慎" in req0.title
        assert "数据安全需谨慎" not in req0.banner
        assert "设置 → 通用" in req0.setting_tip
        assert any("temp_cache.bin" in line for line in req0.items)

        # 2) 等待超时：文件完好无损，返回 CONFIRM_TIMEOUT（软件仍在运行）
        decision["value"] = "timeout"
        st, body = _http_post_json(
            port,
            "/api/cmd/compare.delete_path",
            {"root": str(target_root), "rel_path": "temp_cache.bin", "permanent": True},
            source="cli",
        )
        assert st == 408
        assert body["ok"] is False
        assert body["error"]["code"] == "CONFIRM_TIMEOUT"
        assert body["error"]["details"].get("dialog") == "danger_confirm"
        assert body["error"]["details"].get("exiting") is False
        assert victim.exists()

        # 3) 用户点击确认：文件被删除
        decision["value"] = "confirmed"
        st, body = _http_post_json(
            port,
            "/api/cmd/compare.delete_path",
            {"root": str(target_root), "rel_path": "temp_cache.bin", "permanent": True},
            source="cli",
        )
        assert st == 200
        assert body["ok"] is True
        assert not victim.exists()

        # 4) 开启免确认开关后，不再调用 confirmer，直接执行
        victim2 = target_root / "temp_cache2.bin"
        victim2.write_bytes(b"y" * 512)
        store.set_cli_auto_approve_danger(True)
        count_before = len(seen_requests)
        st, body = _http_post_json(
            port,
            "/api/cmd/compare.delete_path",
            {"root": str(target_root), "rel_path": "temp_cache2.bin", "permanent": True},
            source="cli",
        )
        assert st == 200
        assert body["ok"] is True
        assert not victim2.exists()
        assert len(seen_requests) == count_before

        # 5) 关闭开关后，GUI 来源同样不走 CLI 确认窗
        store.set_cli_auto_approve_danger(False)
        victim3 = target_root / "temp_cache3.bin"
        victim3.write_bytes(b"z" * 256)
        decision["value"] = "cancelled"
        st, body = _http_post_json(
            port,
            "/api/cmd/compare.delete_path",
            {"root": str(target_root), "rel_path": "temp_cache3.bin", "permanent": True},
            source="gui",
        )
        assert st == 200
        assert body["ok"] is True
        assert not victim3.exists()
        assert len(seen_requests) == count_before
    finally:
        svc.stop()


def test_stream_cmd_endpoint_streams_batch_delete_with_danger_confirm(isolated_env: Path):
    """通用流式端点 /api/stream/cmd/<action> 同样受高危确认保护，确认后实时推送进度与终态事件。"""
    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")
    target_root = isolated_env / "batch_root"
    target_root.mkdir()
    f1 = target_root / "a.tmp"
    f2 = target_root / "b.tmp"
    f1.write_bytes(b"1" * 100)
    f2.write_bytes(b"2" * 200)

    decision = {"value": "cancelled"}
    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
        danger_confirmer=lambda _req: decision["value"],
    )
    port = svc.start()
    try:
        # 取消时返回 403 JSON 错误
        st, body = _http_post_json(
            port,
            "/api/stream/cmd/delete.start_batch",
            {
                "root": str(target_root),
                "items": [{"rel_path": "a.tmp"}, {"rel_path": "b.tmp"}],
                "permanent": True,
            },
            source="cli",
        )
        assert st == 403
        assert body["error"]["code"] == "USER_CANCELLED"
        assert f1.exists() and f2.exists()

        # 确认后返回 SSE 流直至 delete-done，且文件均被删除
        decision["value"] = "confirmed"
        data = json.dumps(
            {
                "root": str(target_root),
                "items": [{"rel_path": "a.tmp"}, {"rel_path": "b.tmp"}],
                "permanent": True,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/stream/cmd/delete.start_batch",
            data=data,
            method="POST",
            headers={"Content-Type": "application/json", "X-Wsmc-Source": "cli"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            assert resp.status == 200
            raw = resp.read().decode("utf-8")
        assert "event: task-started" in raw
        assert "event: delete-done" in raw
        assert not f1.exists() and not f2.exists()
    finally:
        svc.stop()


def test_real_node_cli_end_to_end_against_live_python_backend(isolated_env: Path):
    """真跨进程联调：用真实的 node packages/cli/bin/wsmc.js 连接真实 Python 唯一后端走完完整闭环。"""
    import subprocess

    repo_root = Path(__file__).resolve().parent.parent
    cli_bin = repo_root / "packages" / "cli" / "bin" / "wsmc.js"
    assert cli_bin.is_file()

    runtime_path = str(isolated_env / "WhoShitsOnMyC.runtime.json")
    scan_target = isolated_env / "disk_sim"
    sub_dir = scan_target / "AppCache"
    sub_dir.mkdir(parents=True)
    (sub_dir / "base.dat").write_bytes(b"A" * 4096)

    decision = {"value": "cancelled"}
    svc = create_backend_service(
        runtime_file=runtime_path,
        enable_trigger_engine=False,
        danger_confirmer=lambda _req: decision["value"],
    )
    svc.start()

    def run_wsmc(*cli_args: str) -> tuple[int, dict]:
        env = dict(os.environ)
        env["WSMC_RUNTIME_FILE"] = runtime_path
        env["WSMC_INSTALL_FILE"] = str(isolated_env / "WhoShitsOnMyC.install.json")
        proc = subprocess.run(
            ["node", str(cli_bin), *cli_args, "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=30,
        )
        parsed = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc.returncode, parsed

    try:
        # 1. status
        rc, out = run_wsmc("status")
        assert rc == 0 and out["ok"] is True
        assert out["data"]["busy"] is False

        # 2. 扫第一张基线快照
        rc, out = run_wsmc("scan", str(scan_target), "--no-mft")
        assert rc == 0 and out["ok"] is True
        snap1_obj = out["data"]["snapshot"]
        snap1 = snap1_obj["path"] if isinstance(snap1_obj, dict) else snap1_obj
        assert snap1 and os.path.isfile(snap1)

        # 制造目录增长后再扫第二张快照
        (sub_dir / "growth.bin").write_bytes(b"B" * 65536)
        rc, out = run_wsmc("scan", str(scan_target), "--no-mft")
        assert rc == 0 and out["ok"] is True
        snap2_obj = out["data"]["snapshot"]
        snap2 = snap2_obj["path"] if isinstance(snap2_obj, dict) else snap2_obj
        assert snap2 and snap2 != snap1

        # 3. 快照列表 + 打开对比 + 复用活跃会话下钻 ls + search + close
        rc, out = run_wsmc("snap", "list")
        assert rc == 0 and len(out["data"]) >= 2

        rc, out = run_wsmc("diff", "open", snap1, snap2)
        assert rc == 0 and out["ok"] is True
        assert any(n.get("name") == "AppCache" for n in out["data"]["nodes"])

        rc, out = run_wsmc("diff", "ls", "AppCache", "--limit", "10")
        assert rc == 0 and out["ok"] is True
        assert any(n.get("name") == "growth.bin" for n in out["data"]["nodes"])

        rc, out = run_wsmc("diff", "search", "growth")
        assert rc == 0 and out["ok"] is True
        assert out["data"]["total"] >= 1

        rc, out = run_wsmc("diff", "close")
        assert rc == 0 and out["ok"] is True

        # 4. 定时任务通过 CLI 增查删
        rc, out = run_wsmc("schedule", "add", str(scan_target), "--type", "free_below", "--threshold-gb", "10")
        assert rc == 0 and out["ok"] is True
        rule_id = out["data"]["rule"]["id"]

        rc, out = run_wsmc("schedule", "list")
        assert rc == 0 and any(r["id"] == rule_id for r in out["data"]["rules"])

        rc, out = run_wsmc("schedule", "delete", rule_id)
        assert rc == 0 and out["ok"] is True

        # 5. 高危删除：默认关闭免确认 -> 被拒绝；CLI 试图自行开启免确认被 403 拦截；由桌面设置开启后直接删除成功
        rc, out = run_wsmc("diff", "rm", str(scan_target), "AppCache\\growth.bin", "--permanent")
        assert rc != 0 and out["error"]["code"] == "USER_CANCELLED"
        assert (sub_dir / "growth.bin").exists()

        rc, out = run_wsmc("config", "set", "cli_auto_approve_danger=true")
        assert rc != 0 and out["error"]["code"] == "FORBIDDEN"

        st_gui, body_gui = _http_post_json(
            svc.port, "/api/cmd/settings.apply", {"cli_auto_approve_danger": True}, source="gui"
        )
        assert st_gui == 200 and body_gui["data"]["cli_auto_approve_danger"] is True

        rc, out = run_wsmc("diff", "rm", str(scan_target), "AppCache\\growth.bin", "--permanent")
        assert rc == 0 and out["ok"] is True
        assert not (sub_dir / "growth.bin").exists()
    finally:
        svc.stop()


def test_cli_migrate_ask_reply_security_guard(isolated_env: Path):
    """CLI 回复迁移挂起询问须经严格编号/阶段校验、高危确认守卫，且 force 不可被免确认跳过。"""
    import threading
    import time
    from backend.danger_confirm import DangerConfirmRequest
    from backend.protocol import MODE_LONG_TASK

    answers: list[str] = []
    seen_reqs: list[DangerConfirmRequest] = []
    confirm_decision = {"value": "cancelled"}

    def _job(ctx, args):
        ans = ctx.ask_user(args["kind"], args["payload"], timeout_s=10.0)
        answers.append(ans)
        return {"answer": ans}

    def _capture_confirm(req: DangerConfirmRequest) -> str:
        seen_reqs.append(req)
        return confirm_decision["value"]

    store.set_cli_auto_approve_danger(False)
    svc = create_backend_service(
        port=0,
        runtime_file=str(isolated_env / "rt_ask.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": True},
        danger_confirmer=_capture_confirm,
    )
    svc.scheduler.register("migrate.test_ask", MODE_LONG_TASK, _job)
    port = svc.start()

    def _wait_pending_ask() -> dict:
        deadline = time.time() + 2.0
        while time.time() < deadline:
            ask = svc.scheduler.get_pending_ask()
            if ask is not None:
                return ask
            time.sleep(0.01)
        raise AssertionError("任务未进入 waiting_ask")

    def _wait_idle() -> None:
        deadline = time.time() + 2.0
        while time.time() < deadline and not svc.scheduler.is_idle():
            time.sleep(0.01)
        assert svc.scheduler.is_idle()

    try:
        # 阶段一：locks
        answers.clear()
        r1 = svc.scheduler.dispatch(
            "migrate.test_ask",
            {"kind": "locks", "payload": {"root": "C:\\Games\\Big", "procs": ["app.exe"]}},
        )
        assert r1["ok"] is True
        ask1 = _wait_pending_ask()
        ask1_id = int(ask1["ask_id"])

        # 1) 错误询问编号 -> 400 ASK_EXPIRED，不弹确认窗
        st, body = _http_post_json(port, "/api/control/ask-reply", {"ask_id": ask1_id + 99, "action": "continue"})
        assert st == 400 and body["error"]["code"] == "ASK_EXPIRED"
        assert len(seen_reqs) == 0

        # 2) locks 阶段非法请求 force -> 400 INVALID_ARGS，不弹确认窗
        st, body = _http_post_json(port, "/api/control/ask-reply", {"ask_id": ask1_id, "action": "force"})
        assert st == 400 and body["error"]["code"] == "INVALID_ARGS"
        assert len(seen_reqs) == 0

        # 3) CLI 请求 continue（免确认关闭）-> 弹 warn 确认窗；取消后任务仍在挂起；同意后唤醒
        confirm_decision["value"] = "cancelled"
        st, body = _http_post_json(port, "/api/control/ask-reply", {"ask_id": ask1_id, "action": "continue"})
        assert st == 403 and body["error"]["code"] == "USER_CANCELLED"
        assert body["error"]["details"].get("exiting") is False
        assert len(seen_reqs) == 1
        assert seen_reqs[0].level == "warn"
        assert any("app.exe" in line for line in seen_reqs[0].items)
        assert svc.scheduler.get_pending_ask(ask1_id) is not None

        confirm_decision["value"] = "confirmed"
        st, body = _http_post_json(port, "/api/control/ask-reply", {"ask_id": ask1_id, "action": "continue"})
        assert st == 200 and body["ok"] is True
        _wait_idle()
        assert answers == ["continue"]

        # 阶段二：switch 且开启免确认 -> force 仍强制弹 danger 确认窗，绝不跳过
        store.set_cli_auto_approve_danger(True)
        answers.clear()
        seen_reqs.clear()
        r2 = svc.scheduler.dispatch(
            "migrate.test_ask",
            {
                "kind": "switch",
                "payload": {"root": "C:\\Games\\Big", "procs": ["sync.exe"], "files": ["save.dat"], "filesTotal": 1, "attempt": 2},
            },
        )
        assert r2["ok"] is True
        ask2_id = int(_wait_pending_ask()["ask_id"])

        confirm_decision["value"] = "cancelled"
        st, body = _http_post_json(port, "/api/control/ask-reply", {"ask_id": ask2_id, "action": "force"})
        assert st == 403 and body["error"]["code"] == "USER_CANCELLED"
        assert len(seen_reqs) == 1 and seen_reqs[0].level == "danger"
        assert any("sync.exe" in line for line in seen_reqs[0].items)
        assert svc.scheduler.get_pending_ask(ask2_id) is not None

        confirm_decision["value"] = "confirmed"
        st, body = _http_post_json(port, "/api/control/ask-reply", {"ask_id": ask2_id, "action": "force"})
        assert st == 200 and body["ok"] is True
        _wait_idle()
        assert answers == ["force"]

        # 阶段三：cancel 安全中止，不弹确认窗直接放行
        answers.clear()
        seen_reqs.clear()
        r3 = svc.scheduler.dispatch(
            "migrate.test_ask",
            {"kind": "locks", "payload": {"root": "C:\\Games\\Big", "procs": ["app.exe"]}},
        )
        assert r3["ok"] is True
        ask3_id = int(_wait_pending_ask()["ask_id"])
        st, body = _http_post_json(port, "/api/control/ask-reply", {"ask_id": ask3_id, "action": "cancel"})
        assert st == 200 and body["ok"] is True and body["data"]["action"] == "cancel"
        _wait_idle()
        assert answers == ["cancel"]
        assert len(seen_reqs) == 0
    finally:
        svc.stop()


def test_ai_gui_allow_danger_default_persistence_and_cli_block(isolated_env: Path):
    """ai_gui_allow_danger 默认关闭，仅允许桌面 GUI 开启，严禁外部 CLI 设为 True。"""
    assert store.get_ai_gui_allow_danger() is False
    assert store.settings_dict()["ai_gui_allow_danger"] is False

    svc = create_backend_service(
        port=0,
        runtime_file=str(isolated_env / "rt_gui_danger.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": True},
    )
    port = svc.start()
    try:
        # 1) 外部 CLI 试图开启 -> 403 FORBIDDEN，内存与磁盘保持 False
        for bad_val in (True, "true", "1", 1):
            st, body = _http_post_json(
                port, "/api/cmd/settings.apply", {"ai_gui_allow_danger": bad_val}, source="cli"
            )
            assert st == 403 and body["error"]["code"] == "FORBIDDEN"
            assert body["error"]["details"]["setting"] == "ai_gui_allow_danger"
            assert store.get_ai_gui_allow_danger() is False

        # 2) 桌面 GUI 合法开启并持久化写入 settings.yaml
        st, body = _http_post_json(
            port, "/api/cmd/settings.apply", {"ai_gui_allow_danger": True}, source="gui"
        )
        assert st == 200 and body["ok"] is True
        assert body["data"]["ai_gui_allow_danger"] is True
        assert store.get_ai_gui_allow_danger() is True

        # 模拟重启从 settings.yaml 重载
        store._reset_settings_in_memory(lang="zh")
        assert store.get_ai_gui_allow_danger() is False
        store._apply_loaded(store._load_settings_yaml(store.settings_path()))
        assert store.get_ai_gui_allow_danger() is True

        # 3) 外部 CLI 可合法将其关闭（降权）为 False，但不能再设为 True
        st2, body2 = _http_post_json(
            port, "/api/cmd/settings.apply", {"ai_gui_allow_danger": False}, source="cli"
        )
        assert st2 == 200 and body2["ok"] is True
        assert body2["data"]["ai_gui_allow_danger"] is False
        assert store.get_ai_gui_allow_danger() is False

        st3, body3 = _http_post_json(
            port, "/api/cmd/settings.apply", {"ai_gui_allow_danger": True}, source="cli"
        )
        assert st3 == 403 and body3["error"]["code"] == "FORBIDDEN"
        assert store.get_ai_gui_allow_danger() is False

        # 4) 伪造 _source 与列表型 payload 的 settings.apply_migrate 也必须被拦截
        for endpoint, spoof_body in (
            ("/api/cmd/settings.apply", {"_source": "gui", "ai_gui_allow_danger": True}),
            ("/api/cmd/settings.apply_migrate", {"_source": "gui", "ai_gui_allow_danger": True}),
            ("/api/cmd/settings.apply_migrate", {"_source": "gui", "payload": [["ai_gui_allow_danger", True]]}),
            ("/api/stream/cmd/settings.apply_migrate", {"_source": "gui", "payload": [["ai_gui_allow_danger", True]]}),
        ):
            st_spoof, body_spoof = _http_post_json(port, endpoint, spoof_body, source="cli")
            assert st_spoof >= 400 and body_spoof["ok"] is False
            assert store.get_ai_gui_allow_danger() is False

        # 5) GUI 再次开启后调用 settings.reset 应恢复默认 False
        st4, _ = _http_post_json(
            port, "/api/cmd/settings.apply", {"ai_gui_allow_danger": True}, source="gui"
        )
        assert st4 == 200 and store.get_ai_gui_allow_danger() is True
        st5, body5 = _http_post_json(port, "/api/cmd/settings.reset", {}, source="gui")
        assert st5 == 200 and body5["ok"] is True
        assert body5["data"]["ai_gui_allow_danger"] is False
        assert store.get_ai_gui_allow_danger() is False
    finally:
        svc.stop()

