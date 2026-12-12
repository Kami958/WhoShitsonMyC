"""里程碑 5 验收测试（TDD）：免 UAC Windows 任务计划程序显式确认集成。

覆盖：
1. `core/win_task.py` XML 生成、解析（含省略默认 Enabled=true）、事前预览、路径变动检测。
2. 模拟 schtasks 的事前检查、登记后事后回查验真（拦截假成功）、卸载移除与路径变动更新。
3. 后端服务动作 `system.task_status`、`system.register_task`、`system.unregister_task` 与卸载同步清理。
4. 本机真实临时任务计划往返（隔离随机测试任务名，finally 必清理，绝不触碰真实任务名）。
5. 前端开机自启开关、路径漂移横幅、显式确认弹窗及 JS 语法校验。
"""

from __future__ import annotations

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
    timeout: float = 5.0,
) -> tuple[int, dict]:
    from backend.server import get_local_gui_token

    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json", "X-Wsmc-Source": "gui"}
    tok = get_local_gui_token(port)
    if tok:
        headers["X-Wsmc-Token"] = tok
    req = urllib.request.Request(
        url, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. XML 构建、解析（默认省略 Enabled=true）与路径漂移判定
# ---------------------------------------------------------------------------


def test_win_task_xml_build_and_parse_defaults():
    from core import win_task

    xml = win_task.build_task_xml(
        command=r"D:\Tools\WhoShitsOnMyC\wsmc-v1.2.1.exe",
        arguments="--backend",
        user_id=r"DESKTOP\Alice",
    )
    assert "HighestAvailable" in xml
    assert "<LogonTrigger>" in xml
    assert "<AllowStartOnDemand>true</AllowStartOnDemand>" in xml
    assert "--backend" in xml

    # 模拟 Windows 导出时省略默认 <Enabled>true</Enabled>
    exported_xml = xml.replace("<Enabled>true</Enabled>", "")
    parsed = win_task.parse_task_xml(exported_xml)
    assert parsed["command"] == r"D:\Tools\WhoShitsOnMyC\wsmc-v1.2.1.exe"
    assert parsed["arguments"] == "--backend"
    assert parsed["highest_privileges"] is True
    assert parsed["enabled"] is True
    assert parsed["has_logon_trigger"] is True

    # 显式 disabled 时必须识别为 False
    disabled_xml = xml.replace("<Enabled>true</Enabled>", "<Enabled>false</Enabled>")
    parsed_dis = win_task.parse_task_xml(disabled_xml)
    assert parsed_dis["enabled"] is False


# ---------------------------------------------------------------------------
# 2. 事后回查防安全软件静默拦截 & 路径漂移检测
# ---------------------------------------------------------------------------


def test_win_task_post_verify_and_path_drift(monkeypatch):
    from core import win_task

    fake_store: dict[str, str] = {}

    def fake_run(cmd, **_kw):
        op = cmd[1].lower()
        tn = cmd[cmd.index("/TN") + 1]
        if op == "/create":
            xml_path = cmd[cmd.index("/XML") + 1]
            # 模拟正常写入
            fake_store[tn] = pathlib.Path(xml_path).read_text(encoding="utf-16")
            return subprocess.CompletedProcess(cmd, 0, "SUCCESS", "")
        if op == "/query":
            if tn not in fake_store:
                return subprocess.CompletedProcess(cmd, 1, "", "ERROR: not found")
            return subprocess.CompletedProcess(cmd, 0, fake_store[tn], "")
        if op == "/delete":
            fake_store.pop(tn, None)
            return subprocess.CompletedProcess(cmd, 0, "SUCCESS", "")
        return subprocess.CompletedProcess(cmd, 1, "", "unsupported")

    monkeypatch.setattr(win_task, "_run_schtasks", fake_run)
    monkeypatch.setattr(win_task, "_is_admin", lambda: True)

    old_exe = r"D:\Old\wsmc.exe"
    new_exe = r"D:\New\wsmc.exe"

    # 登记成功并通过事后回查
    res = win_task.register_background_task(
        task_name="TestTask_Mock", command=old_exe, arguments="--backend"
    )
    assert res["ok"] is True
    assert res["verified"] is True
    assert res["status"]["installed"] is True
    assert res["status"]["path_mismatch"] is False

    # 换路径后查询应检出路径漂移
    st = win_task.query_task_status(
        task_name="TestTask_Mock", expected_command=new_exe, expected_arguments="--backend"
    )
    assert st["installed"] is True
    assert st["path_mismatch"] is True
    assert os.path.normcase(st["registered_command"]) == os.path.normcase(old_exe)

    # 模拟安全软件静默吞掉写入：Create 返回 0 但实际未写入
    def blocked_run(cmd, **_kw):
        op = cmd[1].lower()
        if op == "/create":
            return subprocess.CompletedProcess(cmd, 0, "SUCCESS", "")
        if op == "/query":
            return subprocess.CompletedProcess(cmd, 1, "", "ERROR: not found")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(win_task, "_run_schtasks", blocked_run)
    blocked = win_task.register_background_task(
        task_name="TestTask_Blocked", command=new_exe, arguments="--backend"
    )
    assert blocked["ok"] is False
    assert blocked["code"] == "VERIFY_FAILED"


# ---------------------------------------------------------------------------
# 3. 后端接口与卸载同步清理任务计划
# ---------------------------------------------------------------------------


def test_backend_system_task_actions_and_uninstall_cleanup(tmp_path, monkeypatch):
    from core import store, win_task
    from backend.service import create_backend_service

    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    monkeypatch.setattr(store, "_app_base_dir", lambda: str(data_dir))
    store._app_data_root = str(data_dir)
    store._storage_initialized = True
    store._storage_ok = True
    store._storage_state = {"ok": True, "path": str(data_dir)}
    store._data_wiped = False

    state = {"installed": False, "unregistered": 0}

    def fake_query(**_kw):
        return {
            "supported": True,
            "is_admin": True,
            "task_name": win_task.DEFAULT_TASK_NAME,
            "installed": state["installed"],
            "enabled": state["installed"],
            "highest_privileges": state["installed"],
            "registered_command": r"D:\App\wsmc.exe" if state["installed"] else "",
            "registered_arguments": "--backend" if state["installed"] else "",
            "expected_command": r"D:\App\wsmc.exe",
            "expected_arguments": "--backend",
            "path_mismatch": False,
        }

    def fake_register(**_kw):
        state["installed"] = True
        return {"ok": True, "verified": True, "status": fake_query()}

    def fake_unregister(**_kw):
        state["installed"] = False
        state["unregistered"] += 1
        return {"ok": True, "removed": True, "status": fake_query()}

    monkeypatch.setattr(win_task, "query_task_status", fake_query)
    monkeypatch.setattr(win_task, "register_background_task", fake_register)
    monkeypatch.setattr(win_task, "unregister_background_task", fake_unregister)

    svc = create_backend_service(
        web_dir=str(REPO_ROOT / "web"),
        cache_static=False,
        runtime_file=str(tmp_path / "m5_rt.json"),
    )
    svc.start()
    try:
        st, body = _http_json(svc.port, "POST", "/api/cmd/system.task_status", {})
        assert st == 200 and body["ok"] is True
        assert body["data"]["installed"] is False
        assert body["data"]["task_name"] == win_task.DEFAULT_TASK_NAME

        st, body = _http_json(svc.port, "POST", "/api/cmd/system.register_task", {})
        assert st == 200 and body["ok"] is True
        assert body["data"]["status"]["installed"] is True

        # 卸载清理必须同步移除已登记的任务计划
        st, body = _http_json(svc.port, "POST", "/api/cmd/uninstall.wipe", {"delete_data": True})
        assert st == 200 and body["ok"] is True
        assert state["installed"] is False
        assert state["unregistered"] == 1
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# 4. 本机真实隔离临时任务计划往返（管理员环境才执行，finally 必删除）
# ---------------------------------------------------------------------------


def test_real_windows_scheduled_task_roundtrip():
    from core import win_task

    if os.name != "nt" or not win_task._is_admin():
        pytest.skip("仅在 Windows 管理员环境下执行真实任务计划往返测试")

    tn = f"WhoShitsOnMyC_Test_{os.getpid()}_{int(time.time() * 1000)}"
    try:
        reg = win_task.register_background_task(
            task_name=tn,
            command=r"C:\Windows\System32\cmd.exe",
            arguments="/c exit 0",
        )
        assert reg["ok"] is True, reg
        assert reg["verified"] is True
        assert reg["status"]["installed"] is True
        assert reg["status"]["highest_privileges"] is True
        assert reg["status"]["path_mismatch"] is False

        unreg = win_task.unregister_background_task(task_name=tn)
        assert unreg["ok"] is True, unreg
        assert unreg["status"]["installed"] is False
    finally:
        # 无论测试成败都确保删除临时任务
        win_task.unregister_background_task(task_name=tn)


# ---------------------------------------------------------------------------
# 5. 前端开机自启开关、路径变动横幅、确认弹窗与 JS 语法校验
# ---------------------------------------------------------------------------


def test_frontend_task_confirm_ui_and_scripts():
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert 'id="autoStartChk"' in html
    assert 'id="autoStartDriftBanner"' in html
    assert 'id="taskConfirmOverlay"' in html

    for rel in (
        "web_shared/js/backend_client.js",
        "web_shared/js/app.js",
        "web/js/settings.js",
        "web_shared/js/i18n.js",
    ):
        p = REPO_ROOT / rel
        r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
        assert r.returncode == 0, f"{rel} 语法错误: {r.stderr}"
