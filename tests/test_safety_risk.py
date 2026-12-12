"""数据安全风险确认弹窗、GUI/CLI 状态共享、拒绝自动退出与防 CLI 绕过全链路测试。"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from backend.danger_confirm import (
    _get_flashwinfo_cls,
    _present_topmost_and_flash,
    build_safety_risk_confirm_request,
)
from backend.service import create_backend_service
from core import store


def _http_req(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    *,
    source: str = "cli",
    lang: str = "zh",
    extra_headers: dict[str, str] | None = None,
    gui_token: str | None = None,
) -> tuple[int, dict]:
    from backend.server import get_local_gui_token

    headers = {
        "X-Wsmc-Source": source,
        "X-Wsmc-Lang": lang,
    }
    if source in ("gui", "schedule"):
        tok = get_local_gui_token(port) if gui_token is None else gui_token
        if tok:
            headers["X-Wsmc-Token"] = tok
    data = None
    if method != "GET":
        headers["Content-Type"] = "application/json"
        data = json.dumps(body if body is not None else {}).encode("utf-8")
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_safety_risk_prompt_default_and_yaml_persistence():
    """默认开启安全风险提醒，写入 YAML 后可正确重载，恢复默认回到开启态。"""
    assert store.get_safety_risk_prompt() is True
    assert store.settings_dict()["safety_risk_prompt"] is True

    store.set_safety_risk_prompt(False)
    assert store.get_safety_risk_prompt() is False
    # 模拟重启重新加载 YAML
    store._reset_settings_in_memory(lang="zh")
    assert store.get_safety_risk_prompt() is True
    store._apply_loaded(store._load_settings_yaml(store.settings_path()))
    assert store.get_safety_risk_prompt() is False

    store.reset_settings_to_defaults(lang="zh")
    assert store.get_safety_risk_prompt() is True


def test_build_safety_risk_confirm_request_bilingual():
    zh = build_safety_risk_confirm_request(action="app.status", lang="zh", theme="light")
    assert "不可信" in "\n".join(zh.bullets)
    assert "自行承担" in zh.banner
    assert zh.accept_label == "我知道了"
    assert "拒绝" in zh.reject_label
    assert "下次不再提醒" in zh.checkbox_label

    en = build_safety_risk_confirm_request(action="scan.start", lang="en", theme="dark")
    assert en.theme == "dark"
    assert "NOT trustworthy" in "\n".join(en.bullets)
    assert en.accept_label == "I Understand"


def test_cli_accept_session_only_and_dont_remind_persistence(tmp_path: Path):
    """CLI 首次调用触发确认：未勾不再提醒仅本会话免弹；勾选不再提醒永久落盘。"""
    calls = []

    def confirmer_session_only(req):
        calls.append(req.subtitle)
        return {"decision": "accepted", "dont_remind": False}

    svc1 = create_backend_service(
        enable_trigger_engine=False,
        runtime_file=str(tmp_path / "rt1.json"),
        safety_risk_confirmer=confirmer_session_only,
    )
    port1 = svc1.start()
    try:
        st, body = _http_req(port1, "GET", "/api/status", source="cli")
        assert st == 200 and body["ok"] is True
        assert len(calls) == 1
        assert store.get_safety_risk_prompt() is True

        # 同一后台运行期间再次调用不再重复弹窗
        st2, body2 = _http_req(port1, "POST", "/api/cmd/snapshots.list", {}, source="cli")
        assert st2 == 200 and body2["ok"] is True
        assert len(calls) == 1
    finally:
        svc1.stop()

    # 重启新后端实例：因为上次未勾不再提醒，会再弹一次；这次勾选“下次不再提醒”
    calls2 = []

    def confirmer_persist(req):
        calls2.append(req.subtitle)
        return {"decision": "accepted", "dont_remind": True}

    svc2 = create_backend_service(
        enable_trigger_engine=False,
        runtime_file=str(tmp_path / "rt2.json"),
        safety_risk_confirmer=confirmer_persist,
    )
    port2 = svc2.start()
    try:
        st, body = _http_req(port2, "GET", "/api/status", source="cli")
        assert st == 200 and body["ok"] is True
        assert len(calls2) == 1
        assert store.get_safety_risk_prompt() is False
    finally:
        svc2.stop()

    # 再次重启：已勾选不再提醒，零弹窗直接放行
    calls3 = []
    svc3 = create_backend_service(
        enable_trigger_engine=False,
        runtime_file=str(tmp_path / "rt3.json"),
        safety_risk_confirmer=lambda req: (calls3.append(req), {"decision": "rejected", "dont_remind": False})[1],
    )
    port3 = svc3.start()
    try:
        st, body = _http_req(port3, "GET", "/api/status", source="cli")
        assert st == 200 and body["ok"] is True
        assert len(calls3) == 0
    finally:
        svc3.stop()


def test_cli_reject_and_timeout_shutdown_backend(tmp_path: Path):
    """用户在 CLI 风险弹窗点拒绝或超时时，立即返回错误并自动关闭后台服务。"""
    for decision, expected_status, expected_code in (
        ("rejected", 403, "SAFETY_RISK_REJECTED"),
        ("timeout", 408, "SAFETY_RISK_TIMEOUT"),
    ):
        stopped_evt = threading.Event()
        svc = create_backend_service(
            enable_trigger_engine=False,
            runtime_file=str(tmp_path / f"rt_{decision}.json"),
            on_shutdown=stopped_evt.set,
            safety_risk_confirmer=lambda _req, d=decision: {"decision": d, "dont_remind": False},
        )
        port = svc.start()
        try:
            st, body = _http_req(port, "GET", "/api/status", source="cli")
            assert st == expected_status
            assert body["ok"] is False
            assert body["error"]["code"] == expected_code
            msg = str(body["error"]["message"])
            assert "禁止自行重试" in msg
            assert ("再试一次" in msg) or ("重新发起" in msg)
            assert body["error"]["details"].get("dialog") == "safety_risk"
            assert body["error"]["details"].get("exiting") is True
            # 后端在短暂延迟后自动退出并触发 on_shutdown
            assert stopped_evt.wait(timeout=3.0), f"{decision} 后后端未自动关闭"
        finally:
            svc.stop()


def test_cli_cannot_bypass_safety_risk_setting_or_ack(tmp_path: Path):
    """防 AI 绕过门禁：外部 CLI 严禁调用 safety.ack 或关闭 safety_risk_prompt。"""
    popped = []
    svc = create_backend_service(
        enable_trigger_engine=False,
        runtime_file=str(tmp_path / "rt_forbid.json"),
        safety_risk_confirmer=lambda _req: (popped.append(1), {"decision": "accepted", "dont_remind": False})[1],
    )
    port = svc.start()
    try:
        # 1) CLI 伪造 safety.ack -> 403 FORBIDDEN 且不弹窗
        st1, b1 = _http_req(
            port, "POST", "/api/cmd/safety.ack", {"accepted": True, "dont_remind": True}, source="cli"
        )
        assert st1 == 403 and b1["error"]["code"] == "FORBIDDEN"
        assert store.get_safety_risk_prompt() is True
        assert len(popped) == 0

        # 2) CLI 试图用 settings.apply 关闭 safety_risk_prompt -> 403 FORBIDDEN
        for bad_val in (False, "false", "0", 0):
            st2, b2 = _http_req(
                port, "POST", "/api/cmd/settings.apply", {"safety_risk_prompt": bad_val}, source="cli"
            )
            assert st2 == 403 and b2["error"]["code"] == "FORBIDDEN"
            assert store.get_safety_risk_prompt() is True

        # 3) GUI 合法同意且不勾不再提醒 -> 共享给 CLI，CLI 直接通过不再弹窗
        st3, b3 = _http_req(
            port, "POST", "/api/cmd/safety.ack", {"accepted": True, "dont_remind": False}, source="gui"
        )
        assert st3 == 200 and b3["ok"] is True and b3["data"]["accepted"] is True

        st4, b4 = _http_req(port, "GET", "/api/status", source="cli")
        assert st4 == 200 and b4["ok"] is True
        assert len(popped) == 0

        # 4) 已同意后，CLI 试图再把 safety_risk_prompt 设为 False 依然被禁止；设为 True 允许
        st5, b5 = _http_req(
            port, "POST", "/api/cmd/settings.apply", {"safety_risk_prompt": False}, source="cli"
        )
        assert st5 == 403 and b5["error"]["code"] == "FORBIDDEN"

        st6, b6 = _http_req(
            port, "POST", "/api/cmd/settings.apply", {"safety_risk_prompt": True}, source="cli"
        )
        assert st6 == 200 and b6["ok"] is True
    finally:
        svc.stop()


def test_help_probe_never_pops_dialog_and_node_cli_end_to_end(tmp_path: Path):
    """wsmc help config 只读探测不弹窗不退后台；真实 wsmc config schema 拒绝时报错并退出后端。"""
    popped = []
    stopped_evt = threading.Event()
    rt_file = tmp_path / "rt_cli_e2e.json"

    svc = create_backend_service(
        enable_trigger_engine=False,
        runtime_file=str(rt_file),
        on_shutdown=stopped_evt.set,
        safety_risk_confirmer=lambda _req: (popped.append(1), {"decision": "rejected", "dont_remind": False})[1],
    )
    svc.start()
    try:
        repo_root = Path(__file__).resolve().parent.parent
        wsmc_bin = repo_root / "packages" / "cli" / "bin" / "wsmc.js"
        env = dict(os.environ, WSMC_RUNTIME_FILE=str(rt_file))

        # 1) wsmc help config --json：只读探测，绝不弹窗、绝不退后台，返回 pending_risk
        p_help = subprocess.run(
            ["node", str(wsmc_bin), "help", "config", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert p_help.returncode == 0, p_help.stderr
        help_payload = json.loads(p_help.stdout)
        assert help_payload["ok"] is True
        assert help_payload["data"]["settings_schema_status"] == "pending_risk"
        assert len(popped) == 0
        assert not stopped_evt.is_set()

        # 2) wsmc config schema --json：正式业务命令触发弹窗，拒绝后返回 SAFETY_RISK_REJECTED 并退出后端
        p_schema = subprocess.run(
            ["node", str(wsmc_bin), "config", "schema", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert p_schema.returncode == 1
        err_payload = json.loads(p_schema.stdout)
        assert err_payload["ok"] is False
        assert err_payload["error"]["code"] == "SAFETY_RISK_REJECTED"
        assert len(popped) == 1
        assert stopped_evt.wait(timeout=3.0)
    finally:
        svc.stop()


def test_gui_ack_never_deadlocks_while_cli_confirm_blocking(tmp_path: Path):
    """复现防回归：CLI 正阻塞在原生风险窗时，GUI 点拒绝或同意必须瞬间响应不死锁。"""
    # 1) 并发场景 A：CLI 弹窗阻塞中，GUI 点拒绝 -> 瞬间返回、关闭后台、CLI 同步被拒
    entered = threading.Event()
    release_cli = threading.Event()
    stopped_evt = threading.Event()
    cli_result: dict = {}

    def blocking_confirmer(_req):
        entered.set()
        release_cli.wait(timeout=5.0)
        return {"decision": "rejected", "dont_remind": False}

    svc = create_backend_service(
        enable_trigger_engine=False,
        runtime_file=str(tmp_path / "rt_deadlock_reject.json"),
        on_shutdown=stopped_evt.set,
        safety_risk_confirmer=blocking_confirmer,
    )
    port = svc.start()
    try:
        t_cli = threading.Thread(
            target=lambda: cli_result.update(
                zip(("st", "body"), _http_req(port, "GET", "/api/status", source="cli"))
            ),
            daemon=True,
        )
        t_cli.start()
        assert entered.wait(timeout=2.0)

        t0 = time.monotonic()
        st_gui, b_gui = _http_req(
            port, "POST", "/api/cmd/safety.ack", {"accepted": False, "dont_remind": False}, source="gui"
        )
        elapsed = time.monotonic() - t0
        assert st_gui == 200 and b_gui["ok"] is True and b_gui["data"]["exiting"] is True
        assert elapsed < 1.0, f"GUI 点拒绝被 CLI 弹窗锁阻塞了 {elapsed:.2f}s"

        release_cli.set()
        t_cli.join(timeout=3.0)
        assert cli_result["st"] == 403
        assert cli_result["body"]["error"]["code"] == "SAFETY_RISK_REJECTED"
        assert stopped_evt.wait(timeout=3.0)
    finally:
        release_cli.set()
        svc.stop()

    # 2) 并发场景 B：CLI 弹窗阻塞中，GUI 点同意 -> 瞬间返回且 CLI 同步放行
    entered2 = threading.Event()
    release_cli2 = threading.Event()
    cli_result2: dict = {}

    def blocking_confirmer2(_req):
        entered2.set()
        release_cli2.wait(timeout=5.0)
        return {"decision": "rejected", "dont_remind": False}

    svc2 = create_backend_service(
        enable_trigger_engine=False,
        runtime_file=str(tmp_path / "rt_deadlock_accept.json"),
        safety_risk_confirmer=blocking_confirmer2,
    )
    port2 = svc2.start()
    try:
        t_cli2 = threading.Thread(
            target=lambda: cli_result2.update(
                zip(("st", "body"), _http_req(port2, "GET", "/api/status", source="cli"))
            ),
            daemon=True,
        )
        t_cli2.start()
        assert entered2.wait(timeout=2.0)

        t0 = time.monotonic()
        st_gui2, b_gui2 = _http_req(
            port2, "POST", "/api/cmd/safety.ack", {"accepted": True, "dont_remind": False}, source="gui"
        )
        elapsed2 = time.monotonic() - t0
        assert st_gui2 == 200 and b_gui2["ok"] is True and b_gui2["data"]["accepted"] is True
        assert elapsed2 < 1.0

        release_cli2.set()
        t_cli2.join(timeout=3.0)
        assert cli_result2["st"] == 200 and cli_result2["body"]["ok"] is True
    finally:
        release_cli2.set()
        svc2.stop()


def test_native_safety_risk_dialog_visible_when_spawned_hidden():
    """Windows 防回归：子进程以 SW_HIDE 启动时，原生风险确认窗仍必须真实可见且支持外部关闭。"""
    if os.name != "nt":
        return
    import sys

    repo_root = Path(__file__).resolve().parent.parent
    script = (
        "import ctypes, json, threading, time\n"
        "from ctypes import wintypes\n"
        "from backend.danger_confirm import (\n"
        "    build_safety_risk_confirm_request,\n"
        "    close_native_safety_risk_window,\n"
        "    show_native_safety_risk_confirm,\n"
        ")\n"
        "u = ctypes.WinDLL('user32')\n"
        "u.IsWindowVisible.argtypes = [wintypes.HWND]\n"
        "seen = {'hwnd': 0, 'visible': False}\n"
        "def on_hwnd(h):\n"
        "    if h and not seen['hwnd']:\n"
        "        seen['hwnd'] = h\n"
        "        def _check():\n"
        "            time.sleep(0.15)\n"
        "            seen['visible'] = bool(u.IsWindowVisible(wintypes.HWND(h)))\n"
        "            close_native_safety_risk_window(h, accepted=True)\n"
        "        threading.Thread(target=_check, daemon=True).start()\n"
        "req = build_safety_risk_confirm_request(action='app.status', lang='zh', theme='light', timeout_s=10)\n"
        "res = show_native_safety_risk_confirm(req, on_hwnd=on_hwnd)\n"
        "print(json.dumps({'visible': seen['visible'], 'res': res}))\n"
    )
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE，与 Node spawn({windowsHide: true}) 完全一致
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(repo_root),
        startupinfo=si,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip())
    assert data["visible"] is True, f"隐藏启动的子进程中原弹窗不可见: {data}"
    assert data["res"]["decision"] == "accepted"


def test_present_topmost_and_flash_uses_topmost_and_flash_without_mouse():
    """原生弹窗展示辅助函数必须刷新置顶并触发任务栏闪烁，且严禁调用任何鼠标 API。"""
    import ctypes

    calls: list[tuple] = []
    flash_records: list[dict[str, int]] = []
    flash_cls = _get_flashwinfo_cls()

    class _FakeUser32:
        def __getattr__(self, name: str):
            if any(tok in name.lower() for tok in ("cursor", "mouse", "input")):
                raise AssertionError(f"forbidden mouse/input API accessed: {name}")
            raise AttributeError(name)

        def ShowWindow(self, hwnd, cmd):
            calls.append(("ShowWindow", hwnd, cmd))
            return 1

        def SetWindowPos(self, hwnd, insert_after, x, y, cx, cy, flags):
            val = getattr(insert_after, "value", insert_after)
            calls.append(("SetWindowPos", hwnd, val, flags))
            return 1

        def UpdateWindow(self, hwnd):
            calls.append(("UpdateWindow", hwnd))
            return 1

        def BringWindowToTop(self, hwnd):
            calls.append(("BringWindowToTop", hwnd))
            return 1

        def SetForegroundWindow(self, hwnd):
            calls.append(("SetForegroundWindow", hwnd))
            return 1

        def FlashWindowEx(self, ptr):
            info = ctypes.cast(ptr, ctypes.POINTER(flash_cls)).contents
            flash_records.append(
                {
                    "cbSize": int(info.cbSize),
                    "hwnd": int(info.hwnd or 0),
                    "dwFlags": int(info.dwFlags),
                    "uCount": int(info.uCount),
                    "dwTimeout": int(info.dwTimeout),
                }
            )
            calls.append(("FlashWindowEx", int(info.hwnd or 0)))
            return 1

    fake = _FakeUser32()
    _present_topmost_and_flash(fake, 12345)

    show_calls = [c for c in calls if c[0] == "ShowWindow"]
    assert show_calls == [("ShowWindow", 12345, 5), ("ShowWindow", 12345, 5)]

    ptr_mask = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
    swp_calls = [c for c in calls if c[0] == "SetWindowPos"]
    assert len(swp_calls) == 2
    assert swp_calls[0][2] in (-2, (-2) & ptr_mask)
    assert swp_calls[1][2] in (-1, (-1) & ptr_mask)
    assert swp_calls[0][3] & 0x0040
    assert swp_calls[1][3] & 0x0040

    assert ("UpdateWindow", 12345) in calls
    assert ("BringWindowToTop", 12345) in calls
    assert ("SetForegroundWindow", 12345) in calls

    assert len(flash_records) == 1
    assert flash_records[0]["hwnd"] == 12345
    assert flash_records[0]["dwFlags"] == (0x00000003 | 0x0000000C)
    assert flash_records[0]["uCount"] == 5
    assert flash_records[0]["dwTimeout"] == 0
