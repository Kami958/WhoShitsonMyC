"""桌面端 AI 实时协同（双向界面桥接、无死锁、高危护栏与即时打断）回归测试。"""

from __future__ import annotations

import json
import os
import pathlib
import queue
import shutil
import subprocess
import threading
import urllib.error
import urllib.request

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _http_post_json_raw(
    port: int,
    path: str,
    body: dict,
    *,
    source: str = "cli",
    gui_token: str | None = None,
) -> tuple[int, dict]:
    from backend.server import get_local_gui_token

    raw = json.dumps(body).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Wsmc-Source": source,
        "X-Wsmc-Lang": "zh",
    }
    if source in ("gui", "schedule"):
        tok = get_local_gui_token(port) if gui_token is None else gui_token
        if tok:
            headers["X-Wsmc-Token"] = tok
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=raw,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return int(err.code), json.loads(err.read().decode("utf-8"))


def test_gui_snapshot_and_act_bridge_without_deadlock(tmp_path):
    """gui.snapshot / gui.act 必须走直通桥接不占串行锁，防止前端触发业务接口时死锁，且禁止 CLI 伪造 gui.reply。"""
    from backend.service import create_backend_service

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_ui1.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    port = svc.start()
    sub = svc.hub.subscribe(client_kind="gui")
    stop_flag = threading.Event()
    serial_results: list[tuple[int, dict]] = []

    def _gui_worker() -> None:
        while not stop_flag.is_set():
            try:
                ev = sub.get(timeout=0.1)
            except queue.Empty:
                continue
            if ev is None:
                break
            if ev.event != "gui-request":
                continue
            req_id = ev.payload["req_id"]
            op = ev.payload["op"]
            if op == "snapshot":
                _http_post_json_raw(
                    port,
                    "/api/cmd/gui.reply",
                    {
                        "req_id": req_id,
                        "result": {
                            "context": {"active_modal": None},
                            "elements": [{"ref": "e1", "label": "对比"}],
                            "element_count": 1,
                        },
                    },
                    source="gui",
                )
            elif op == "act":
                # 模拟用户界面点击后同时向后端发 MODE_SERIAL 请求，验证 gui.act 绝不持有 _biz_lock
                serial_results.append(
                    _http_post_json_raw(port, "/api/cmd/compare.close", {}, source="gui")
                )
                _http_post_json_raw(
                    port,
                    "/api/cmd/gui.reply",
                    {
                        "req_id": req_id,
                        "result": {
                            "ok": True,
                            "interrupted": False,
                            "completed_steps": len(ev.payload.get("steps") or []),
                            "results": [{"ok": True, "action": "click"}],
                            "snapshot": {"element_count": 1, "elements": []},
                        },
                    },
                    source="gui",
                )

    t = threading.Thread(target=_gui_worker, daemon=True)
    t.start()
    try:
        # 1) CLI 禁止伪造 gui.reply，且已删除旧 ui.* 接口（返回 UNKNOWN_ACTION）
        st_forbid, body_forbid = _http_post_json_raw(
            port,
            "/api/cmd/gui.reply",
            {"req_id": "fake", "result": {"ok": True}},
            source="cli",
        )
        assert st_forbid == 403
        assert body_forbid["error"]["code"] == "FORBIDDEN"

        st_old, body_old = _http_post_json_raw(port, "/api/cmd/ui.snapshot", {}, source="cli")
        assert st_old == 404 and body_old["error"]["code"] == "UNKNOWN_ACTION"

        # 2) gui.snapshot 正常获取前端快照
        st_snap, body_snap = _http_post_json_raw(port, "/api/cmd/gui.snapshot", {}, source="cli")
        assert st_snap == 200 and body_snap["ok"] is True
        assert body_snap["data"]["elements"][0]["ref"] == "e1"

        # 3) gui.act 执行期间前端可并发调用 MODE_SERIAL 动作而不死锁
        st_act, body_act = _http_post_json_raw(
            port,
            "/api/cmd/gui.act",
            {"steps": [{"action": "click", "ref": "e1"}]},
            source="cli",
        )
        assert st_act == 200 and body_act["ok"] is True
        assert body_act["data"]["completed_steps"] == 1
        assert serial_results and serial_results[0][0] == 200

        # 4) gui.done 正常广播完成事件并返回摘要
        st_done, body_done = _http_post_json_raw(
            port,
            "/api/cmd/gui.done",
            {"summary": "定位完成"},
            source="cli",
        )
        assert st_done == 200 and body_done["data"]["done"] is True
        assert body_done["data"]["summary"] == "定位完成"
    finally:
        stop_flag.set()
        sub.close()
        t.join(timeout=2.0)
        svc.stop()


def test_gui_auto_opens_and_handles_unavailable_or_interrupted(tmp_path):
    """GUI 离线时按需自动唤起并等待连入；不可用报 GUI_UNAVAILABLE；用户中断或 gui.stop 报 GUI_INTERRUPTED。"""
    import time
    from backend.service import create_backend_service

    # 1) 无 GUI 且不允许/无法唤起 -> GUI_UNAVAILABLE
    svc_no_gui = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_no_gui.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
        on_open_gui=None,
    )
    port0 = svc_no_gui.start()
    try:
        st_err, body_err = _http_post_json_raw(
            port0,
            "/api/cmd/gui.snapshot",
            {"open_gui": True, "timeout_s": 0.5},
            source="cli",
        )
        assert st_err == 503
        assert body_err["error"]["code"] == "GUI_UNAVAILABLE"
    finally:
        svc_no_gui.stop()

    # 2) GUI 初始离线，通过 on_open_gui 唤起并连入后可正常执行、支持用户中断与 gui.stop
    subs = []
    open_calls = []

    def _open_gui():
        open_calls.append(1)

        def _connect():
            time.sleep(0.05)
            sub = svc.hub.subscribe(client_kind="gui")
            subs.append(sub)
            while True:
                try:
                    ev = sub.get(timeout=0.1)
                except queue.Empty:
                    if getattr(svc.server, "_stopped").is_set():
                        break
                    continue
                if ev is None:
                    break
                if ev.event == "gui-request":
                    op = ev.payload["op"]
                    req_id = ev.payload["req_id"]
                    if op == "snapshot":
                        _http_post_json_raw(
                            svc.port,
                            "/api/cmd/gui.reply",
                            {"req_id": req_id, "result": {"elements": [], "element_count": 0}},
                            source="gui",
                        )
                    elif op == "act":
                        steps = ev.payload.get("steps") or []
                        if steps and steps[0].get("label") == "hang_until_stop":
                            continue
                        _http_post_json_raw(
                            svc.port,
                            "/api/cmd/gui.reply",
                            {
                                "req_id": req_id,
                                "result": {
                                    "interrupted": True,
                                    "interrupted_by": "user_esc",
                                    "completed_steps": 1,
                                    "results": [{"ok": True, "action": "point"}],
                                },
                            },
                            source="gui",
                        )

        threading.Thread(target=_connect, daemon=True).start()
        return True

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_auto_gui.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
        on_open_gui=_open_gui,
    )
    port1 = svc.start()
    try:
        st_ok, body_ok = _http_post_json_raw(port1, "/api/cmd/gui.snapshot", {"timeout_s": 3.0}, source="cli")
        assert st_ok == 200 and body_ok["ok"] is True
        assert len(open_calls) == 1

        # 前端回传用户打断
        st_int, body_int = _http_post_json_raw(
            port1,
            "/api/cmd/gui.act",
            {"steps": [{"action": "point", "ref": "e1"}]},
            source="cli",
        )
        assert st_int == 409
        assert body_int["error"]["code"] == "GUI_INTERRUPTED"
        assert body_int["error"]["details"]["interrupted_by"] == "user_esc"
        assert body_int["error"]["details"]["completed_steps"] == 1

        # gui.stop 唤醒阻塞中的 gui.act 并返回 GUI_INTERRUPTED
        act_holder = {}

        def _run_hanging_act():
            act_holder["res"] = _http_post_json_raw(
                port1,
                "/api/cmd/gui.act",
                {"steps": [{"action": "point", "ref": "e1", "label": "hang_until_stop"}], "timeout_s": 5.0},
                source="cli",
            )

        th = threading.Thread(target=_run_hanging_act, daemon=True)
        th.start()
        time.sleep(0.12)
        st_stop, body_stop = _http_post_json_raw(port1, "/api/cmd/gui.stop", {}, source="cli")
        assert st_stop == 200 and body_stop["data"]["stopped"] is True
        th.join(timeout=2.0)
        assert act_holder["res"][0] == 409
        assert act_holder["res"][1]["error"]["code"] == "GUI_INTERRUPTED"
        assert act_holder["res"][1]["error"]["details"]["interrupted_by"] == "cli_stop"

        # 2.5) 并发 gui.act 非阻塞返回 BUSY，防止队列等待触发排队饥饿
        hang2_holder = {}

        def _run_hang2():
            hang2_holder["res"] = _http_post_json_raw(
                port1,
                "/api/cmd/gui.act",
                {"steps": [{"action": "point", "ref": "e1", "label": "hang_until_stop"}], "timeout_s": 5.0},
                source="cli",
            )

        th2 = threading.Thread(target=_run_hang2, daemon=True)
        th2.start()
        time.sleep(0.12)
        t_busy_start = time.monotonic()
        st_busy, body_busy = _http_post_json_raw(
            port1,
            "/api/cmd/gui.act",
            {"steps": [{"action": "point", "ref": "e1"}], "open_gui": False},
            source="cli",
        )
        assert st_busy == 409
        assert body_busy["error"]["code"] == "BUSY"
        assert time.monotonic() - t_busy_start < 1.0
        _http_post_json_raw(port1, "/api/cmd/gui.stop", {}, source="cli")
        th2.join(timeout=2.0)

        # 3) GUI 在线接收请求后，等待回执中途关闭连接 -> 后端应在短时间内早退报 GUI_UNAVAILABLE
        drop_holder = {}

        def _run_wait_until_disconnect():
            drop_holder["res"] = _http_post_json_raw(
                port1,
                "/api/cmd/gui.act",
                {"steps": [{"action": "point", "ref": "e1", "label": "hang_until_stop"}], "open_gui": False, "timeout_s": 8.0},
                source="cli",
            )

        t_close_start = time.monotonic()
        th_drop = threading.Thread(target=_run_wait_until_disconnect, daemon=True)
        th_drop.start()
        time.sleep(0.15)
        for s in subs:
            s.close()
        subs.clear()
        th_drop.join(timeout=4.0)
        elapsed_drop = time.monotonic() - t_close_start
        st_drop, body_drop = drop_holder["res"]
        assert st_drop == 503
        assert body_drop["error"]["code"] == "GUI_UNAVAILABLE"
        assert elapsed_drop < 3.0
    finally:
        for s in subs:
            s.close()
        svc.stop()


def test_gui_step_failure_propagates_readable_error(tmp_path):
    """单步失败回传 ok=False 且无 error 字段时，后端必须补齐 GUI_STEP_FAILED 与可读错误详情。"""
    from backend.service import create_backend_service

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_ui_step_err.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    port = svc.start()
    sub = svc.hub.subscribe(client_kind="gui")
    stop_flag = threading.Event()

    def _gui_worker() -> None:
        while not stop_flag.is_set():
            try:
                ev = sub.get(timeout=0.1)
            except queue.Empty:
                continue
            if ev is None:
                break
            if ev.event == "gui-request":
                _http_post_json_raw(
                    port,
                    "/api/cmd/gui.reply",
                    {
                        "req_id": ev.payload["req_id"],
                        "result": {
                            "ok": False,
                            "interrupted": False,
                            "completed_steps": 0,
                            "results": [{"ok": False, "action": "click", "error": "blocked_by_modal"}],
                        },
                    },
                    source="gui",
                )

    t = threading.Thread(target=_gui_worker, daemon=True)
    t.start()
    try:
        st, body = _http_post_json_raw(
            port,
            "/api/cmd/gui.act",
            {"steps": [{"action": "click", "id": "sortMenuBtn"}]},
            source="cli",
        )
        assert st == 400
        assert body["ok"] is False
        assert body["error"]["code"] == "GUI_STEP_FAILED"
        assert "blocked_by_modal" in body["error"]["message"]
        assert body["error"]["details"]["results"][0]["error"] == "blocked_by_modal"
    finally:
        stop_flag.set()
        sub.close()
        t.join(timeout=2.0)
        svc.stop()


def test_gui_user_disconnect_and_resume_flow(tmp_path):
    """用户点停止操作断开控制后：禁止 CLI 伪造、冷却期直接拒、拒绝后拉长防骚扰冷却、允许后才恢复。"""
    import time
    from backend.service import create_backend_service

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_ui_disc.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    port = svc.start()
    sub = svc.hub.subscribe(client_kind="gui")
    stop_flag = threading.Event()
    resume_answer = {"allowed": False}
    resume_requests: list[str] = []

    def _gui_worker() -> None:
        while not stop_flag.is_set():
            try:
                ev = sub.get(timeout=0.1)
            except queue.Empty:
                continue
            if ev is None:
                break
            if ev.event == "gui-request":
                op = ev.payload["op"]
                req_id = ev.payload["req_id"]
                if op == "resume_confirm":
                    resume_requests.append(req_id)
                    _http_post_json_raw(port, "/api/cmd/gui.reply", {"req_id": req_id, "result": dict(resume_answer)}, source="gui")
                elif op == "act":
                    _http_post_json_raw(
                        port,
                        "/api/cmd/gui.reply",
                        {"req_id": req_id, "result": {"ok": True, "interrupted": False, "completed_steps": 1, "results": [{"ok": True, "action": "point"}]}},
                        source="gui",
                    )

    t = threading.Thread(target=_gui_worker, daemon=True)
    t.start()
    try:
        # 1) CLI 禁止伪造 gui.disconnect / gui.resume
        for act in ("gui.disconnect", "gui.resume"):
            st_f, body_f = _http_post_json_raw(port, f"/api/cmd/{act}", {}, source="cli")
            assert st_f == 403
            assert body_f["error"]["code"] == "FORBIDDEN"

        # 2) GUI 主动断开控制 -> 冷却期内直接拒绝并返回 403 GUI_DISCONNECTED
        st_d, body_d = _http_post_json_raw(port, "/api/cmd/gui.disconnect", {}, source="gui")
        assert st_d == 200 and body_d["data"]["disconnected"] is True

        st_blk, body_blk = _http_post_json_raw(port, "/api/cmd/gui.act", {"steps": [{"action": "point", "id": "sortMenuBtn"}]}, source="cli")
        assert st_blk == 403
        assert body_blk["error"]["code"] == "GUI_DISCONNECTED"

        # 3) 过首次冷却期触发 resume_confirm：拒绝后进入长冷却（防再次弹条骚扰）
        svc._gui_disconnect_cooldown_s = 0.05
        svc._gui_active_cooldown_s = 0.05
        svc._gui_reject_cooldown_s = 1.0
        time.sleep(0.08)
        st_deny, body_deny = _http_post_json_raw(port, "/api/cmd/gui.act", {"steps": [{"action": "point", "id": "sortMenuBtn"}]}, source="cli")
        assert st_deny == 403
        assert body_deny["error"]["code"] == "GUI_DISCONNECTED"
        assert len(resume_requests) == 1

        # 拒绝后紧接着再试：不该再弹出询问条，直接被长冷却挡回
        st_deny2, _ = _http_post_json_raw(port, "/api/cmd/gui.act", {"steps": [{"action": "point", "id": "sortMenuBtn"}]}, source="cli")
        assert st_deny2 == 403
        assert len(resume_requests) == 1

        # 等待短化的拒绝冷却过期后点击允许 -> 恢复控制
        svc._gui_active_cooldown_s = 0.05
        time.sleep(0.08)
        resume_answer["allowed"] = True
        st_allow, body_allow = _http_post_json_raw(port, "/api/cmd/gui.act", {"steps": [{"action": "point", "id": "sortMenuBtn"}]}, source="cli")
        assert st_allow == 200 and body_allow["ok"] is True
        assert body_allow["data"]["completed_steps"] == 1
    finally:
        stop_flag.set()
        sub.close()
        t.join(timeout=2.0)
        svc.stop()


def test_frontend_ai_collab_snapshot_actions_safety_and_interrupt():
    """在 Node VM 中加载真实 web_shared/js/ai_collab.js，验证语义快照过滤、四类动作、高危确认保护与 Esc/鼠标打断。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const repo = process.env.WSMC_REPO_ROOT;

function mkClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    toggle: (x, force) => {
      if (force === undefined) {
        if (set.has(x)) { set.delete(x); return false; }
        set.add(x); return true;
      }
      if (force) set.add(x); else set.delete(x);
      return !!force;
    },
    contains: (x) => set.has(x),
  };
}

function mkEl({ id = "", tag = "BUTTON", classes = [], text = "", rect = null, hidden = false, value = "", type = "" } = {}) {
  const attrs = {};
  const listeners = new Map();
  let el;
  el = {
    id,
    tagName: tag.toUpperCase(),
    type,
    value,
    checked: false,
    disabled: false,
    hidden,
    innerText: text,
    textContent: text,
    title: "",
    placeholder: "",
    dataset: {},
    style: { setProperty: () => {} },
    classList: mkClassList(classes),
    children: [],
    parentElement: null,
    _clicks: 0,
    _scrolls: [],
    _events: [],
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] ?? "",
    hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
    removeAttribute: (k) => { delete attrs[k]; },
    closest: (sel) => {
      let cur = el;
      const parts = String(sel).split(",").map((s) => s.trim());
      while (cur) {
        for (const p of parts) {
          if (p.startsWith("#") && cur.id === p.slice(1)) return cur;
          if (p.startsWith(".") && cur.classList.contains(p.slice(1))) return cur;
          if (p === "[hidden]" && cur.hidden) return cur;
          if (p === "dialog" && cur.tagName === "DIALOG") return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector: () => null,
    querySelectorAll: () => [],
    getBoundingClientRect: () => rect || { top: 20, left: 20, right: 120, bottom: 44, width: 100, height: 24 },
    scrollIntoView: () => {},
    scrollBy: (opts) => { el._scrolls.push(opts); },
    focus: () => {},
    click: () => {
      el._clicks += 1;
      const list = listeners.get("click") || [];
      for (const fn of list) fn({ target: el, preventDefault: () => {}, stopPropagation: () => {} });
    },
    addEventListener: (ev, fn) => {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    removeEventListener: (ev, fn) => {
      if (!listeners.has(ev)) return;
      listeners.set(ev, listeners.get(ev).filter((f) => f !== fn));
    },
    dispatchEvent: (ev) => {
      el._events.push(ev.key ? `${ev.type}:${ev.key}` : (ev.type || "ev"));
      const list = listeners.get(ev.type) || [];
      for (const fn of list) fn(ev);
    },
  };
  return el;
}

const sortBtn = mkEl({ id: "sortMenuBtn", text: "排序" });
const searchInput = mkEl({ id: "treeSearchInput", tag: "INPUT", type: "text", placeholder: "搜索" });
const searchWrap = mkEl({ id: "treeSearchWrap", tag: "DIV" });
searchInput.parentElement = searchWrap;

const hiddenBtn = mkEl({ id: "hiddenBtn", text: "隐藏按钮", classes: ["hidden"] });
const offscreenRow = mkEl({
  tag: "DIV",
  classes: ["node"],
  text: "FarAway",
  rect: { top: 2500, left: 20, right: 200, bottom: 2524, width: 180, height: 24 },
});
offscreenRow.dataset.path = "FarAway";

const visRow = mkEl({ tag: "DIV", classes: ["node", "dir", "is-selected"], text: "Cache" });
visRow.dataset.path = "Users\\Alice\\Cache";

const pendingExecBtn = mkEl({ id: "pendingExecuteBtn", classes: ["btn-danger"], text: "执行删除" });
const bottomSettingsBtn = mkEl({
  id: "settingsBtn",
  text: "设置",
  rect: { top: 750, left: 20, right: 90, bottom: 782, width: 70, height: 32 },
});
const disabledBtn = mkEl({ id: "compareBtn", text: "对比" });
disabledBtn.disabled = true;
const confirmOverlay = mkEl({ id: "confirmOverlay", tag: "DIV", classes: ["overlay", "hidden"] });
const confirmOkBtn = mkEl({ id: "confirmOkBtn", classes: ["btn-danger"], text: "确认" });
confirmOkBtn.parentElement = confirmOverlay;
confirmOverlay.querySelectorAll = () => [confirmOkBtn];

const settingsOverlay = mkEl({ id: "settingsOverlay", tag: "DIV", classes: ["overlay", "hidden"] });
const cliAutoApproveChk = mkEl({ id: "cliAutoApproveDangerChk", tag: "INPUT", type: "checkbox" });
const safetyPromptChk = mkEl({ id: "safetyRiskPromptChk", tag: "INPUT", type: "checkbox" });
safetyPromptChk.checked = true;
cliAutoApproveChk.parentElement = settingsOverlay;
safetyPromptChk.parentElement = settingsOverlay;
settingsOverlay.querySelectorAll = () => [cliAutoApproveChk, safetyPromptChk];

const aiStopBar = mkEl({ id: "aiStopBar", tag: "DIV", hidden: true });
const aiStopTitle = mkEl({ id: "aiStopTitle", tag: "STRONG", text: "AI 正在操控界面" });
const aiStopText = mkEl({ id: "aiStopText", tag: "SPAN" });
const aiStopBtn = mkEl({ id: "aiStopBtn", text: "停止操作" });
const aiResumeBtn = mkEl({ id: "aiResumeBtn", text: "允许恢复", classes: ["hidden"] });
const aiCloseBtn = mkEl({ id: "aiCloseBtn", text: "关闭", classes: ["hidden"] });
aiStopTitle.parentElement = aiStopBar;
aiStopText.parentElement = aiStopBar;
aiStopBtn.parentElement = aiStopBar;
aiResumeBtn.parentElement = aiStopBar;
aiCloseBtn.parentElement = aiStopBar;
const aiCursorLayer = mkEl({ id: "aiCursorLayer", tag: "DIV", hidden: true });
const aiTargetHighlight = mkEl({ id: "aiTargetHighlight", tag: "DIV", hidden: true });
const aiCursor = mkEl({
  id: "aiCursor",
  tag: "DIV",
  hidden: true,
  rect: { top: 24, left: 24, right: 46, bottom: 46, width: 22, height: 22 },
});
const aiCursorRipple = mkEl({ id: "aiCursorRipple", tag: "SPAN" });
const aiCursorBubble = mkEl({
  id: "aiCursorBubble",
  tag: "DIV",
  rect: { top: 40, left: 40, right: 200, bottom: 72, width: 160, height: 32 },
});
const aiCursorLabel = mkEl({ id: "aiCursorLabel", tag: "SPAN" });
aiCursorBubble.parentElement = aiCursor;
aiCursorLabel.parentElement = aiCursorBubble;
let popoverOpens = 0;
let popoverCloses = 0;
aiCursorLayer.showPopover = () => { popoverOpens += 1; aiCursorLayer._popOpen = true; };
aiCursorLayer.hidePopover = () => { popoverCloses += 1; aiCursorLayer._popOpen = false; };
aiCursorLayer.matches = (sel) => (sel === ":popover-open" ? !!aiCursorLayer._popOpen : false);
aiCursorLayer.hasAttribute = (k) => k === "popover";
const treeWrap = mkEl({ id: "treeWrap", tag: "DIV" });
const tree = mkEl({ id: "tree", tag: "DIV" });
tree.querySelectorAll = () => [visRow, offscreenRow];
tree.querySelector = (sel) => (sel.includes("Users\\\\Alice\\\\Cache") ? visRow : null);
const sidebarResizer = mkEl({
  id: "sidebarResizer",
  tag: "DIV",
  classes: ["sidebar-resizer"],
  rect: { top: 60, left: 260, right: 266, bottom: 760, width: 6, height: 700 },
});
sidebarResizer.title = "拖动调整侧栏宽度";
sidebarResizer.setAttribute("role", "separator");
sidebarResizer.setAttribute("aria-orientation", "vertical");
const dragLogs = [];
sidebarResizer.addEventListener("pointerdown", (e) => {
  dragLogs.push({ target: "el", type: e.type, x: e.clientX, y: e.clientY, buttons: e.buttons });
});

const allById = {
  sortMenuBtn: sortBtn,
  treeSearchInput: searchInput,
  treeSearchWrap: searchWrap,
  hiddenBtn,
  pendingExecuteBtn: pendingExecBtn,
  settingsBtn: bottomSettingsBtn,
  compareBtn: disabledBtn,
  sidebarResizer,
  confirmOverlay,
  confirmOkBtn,
  settingsOverlay,
  cliAutoApproveDangerChk: cliAutoApproveChk,
  safetyRiskPromptChk: safetyPromptChk,
  aiStopBar,
  aiStopTitle,
  aiStopText,
  aiStopBtn,
  aiResumeBtn,
  aiCloseBtn,
  aiCursorLayer,
  aiTargetHighlight,
  aiCursor,
  aiCursorRipple,
  aiCursorBubble,
  aiCursorLabel,
  treeWrap,
  tree,
};

const docListeners = new Map();
const replies = [];
const eventHandlers = [];
const flashCalls = [];
let docHasFocus = true;
let openedSearch = 0;
let disconnectCalls = 0;
let resumeCalls = 0;

const nativeSetTimeout = setTimeout;
const nativeClearTimeout = clearTimeout;
let longTimerSeq = 1000000;
const longTimers = new Map();
const _setTimeout = (fn, ms, ...args) => {
  const dur = Number(ms) || 0;
  if (dur >= 8000) {
    const id = ++longTimerSeq;
    longTimers.set(id, { fn, ms: dur, args });
    return id;
  }
  return nativeSetTimeout(fn, dur, ...args);
};
const _clearTimeout = (id) => {
  if (longTimers.has(id)) {
    longTimers.delete(id);
    return;
  }
  return nativeClearTimeout(id);
};

const ctx = {
  console, Date, Math, Number, String, Array, Object, Set, Map, Promise, Error,
  setTimeout: _setTimeout,
  clearTimeout: _clearTimeout,
  LANG: "zh",
  t: (k, a) => (a ? `${k}:${a}` : k),
  state: {
    compared: true,
    treeMode: "compare",
    compareRoot: "C:\\",
    oldPath: "old.dbz",
    newPath: "new.dbz",
    sort: "delta-desc",
    filter: "all",
    _openPaths: { "Users\\Alice": true },
    treeSelected: { "users\\alice\\cache": { path: "Users\\Alice\\Cache" } },
    _pathNodeMap: { "users\\alice\\cache": { path: "Users\\Alice\\Cache", delta: 4096, new_size: 8192 } },
    api: {
      gui_reply: async (id, res) => { replies.push({ id, res }); },
      gui_disconnect: async () => { disconnectCalls += 1; return { ok: true }; },
      gui_resume: async () => { resumeCalls += 1; return { ok: true }; },
      flash_window_taskbar: async (cnt) => { flashCalls.push(cnt); return { ok: true, flashed: true }; },
    },
  },
  _pending: { items: [{ root: "C:\\", rel: "Temp\\x.log", size: 1024, delta: 1024, isDir: false }], permanent: false, executing: false },
  _toolPanel: { open: false, tab: "link" },
  isToolOpen: () => false,
  currentTreeSort: () => "delta-desc",
  cssEscapeAttr: (s) => String(s).replace(/\\/g, "\\\\"),
  openTreeSearch: async () => { openedSearch += 1; searchWrap.classList.add("is-open"); },
  wsmcEvents: { on: (fn) => eventHandlers.push(fn) },
  CSS: { supports: () => false },
  Event: function (type) { this.type = type; },
  KeyboardEvent: function (type, opts) { this.type = type; this.key = opts && opts.key; },
  innerWidth: 1200,
  innerHeight: 800,
  dispatchEvent: (ev) => {
    dragLogs.push({ target: "window", type: ev.type, x: ev.clientX, y: ev.clientY, buttons: ev.buttons });
    return true;
  },
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
  document: {
    documentElement: { getAttribute: () => "light" },
    body: mkEl({ tag: "BODY" }),
    hasFocus: () => docHasFocus,
    getElementById: (id) => allById[id] || null,
    querySelector: (sel) => (sel === "#treeWrap" ? treeWrap : sel === ".node" ? visRow : null),
    querySelectorAll: (sel) => {
      if (sel.includes("dialog[open]")) return [];
      return [sortBtn, searchInput, hiddenBtn, visRow, offscreenRow, pendingExecBtn, sidebarResizer];
    },
    addEventListener: (ev, fn) => {
      if (!docListeners.has(ev)) docListeners.set(ev, []);
      docListeners.get(ev).push(fn);
    },
    removeEventListener: (ev, fn) => {
      if (!docListeners.has(ev)) return;
      docListeners.set(ev, docListeners.get(ev).filter((f) => f !== fn));
    },
  },
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(repo, "web_shared", "js", "ai_collab.js"), "utf8"), ctx, { filename: "ai_collab.js" });

(async () => {
  // 1) collectSnapshot 过滤隐藏与视口外元素，采集选中与待删除队列，标记保护确认按钮
  const snap = ctx.wsmcAiUi.collectSnapshot({ maxElements: 50 });
  const ids = snap.elements.map((e) => e.id || e.path);
  assert.ok(ids.includes("sortMenuBtn"));
  assert.ok(ids.includes("Users\\Alice\\Cache"));
  assert.ok(!ids.includes("hiddenBtn"));
  assert.ok(!ids.includes("FarAway"));
  const execElem = snap.elements.find((e) => e.id === "pendingExecuteBtn");
  assert.equal(execElem.protected_confirm, true);
  assert.deepEqual(Array.from(snap.focus.selected_tree_paths), ["Users\\Alice\\Cache"]);
  assert.equal(snap.focus.pending_delete.count, 1);

  // 2) 打开模态弹窗时快照自动收敛到弹窗内控件
  confirmOverlay.classList.remove("hidden");
  const modalSnap = ctx.wsmcAiUi.collectSnapshot({ maxElements: 50 });
  assert.equal(modalSnap.context.active_modal.id, "confirmOverlay");
  assert.deepEqual(Array.from(modalSnap.elements, (e) => e.id), ["confirmOkBtn"]);
  confirmOverlay.classList.add("hidden");
  ctx.wsmcAiUi.collectSnapshot({ maxElements: 50 });

  // 3) 四类动作 + 高危按钮安全护栏绝不真正点击 + popover 顶层显示
  const actRes = await ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "sortMenuBtn", label: "排序菜单", wait_ms: 10 },
    { action: "click", id: "sortMenuBtn", wait_ms: 10 },
    { action: "input", id: "treeSearchInput", text: "Cache", enter: true, wait_ms: 10 },
    { action: "scroll", area: "tree", delta_y: 180, wait_ms: 10 },
    { action: "click", id: "pendingExecuteBtn", wait_ms: 10 },
    { action: "click", id: "sortMenuBtn", wait_ms: 10 },
  ]);
  assert.equal(actRes.interrupted, false);
  assert.equal(actRes.completed_steps, 5);
  assert.equal(actRes.results.length, 5);
  assert.equal(sortBtn._clicks, 1);
  assert.equal(openedSearch, 1);
  assert.equal(searchInput.value, "Cache");
  assert.ok(searchInput._events.includes("keydown:Enter"));
  assert.equal(treeWrap._scrolls.length, 1);
  assert.equal(pendingExecBtn._clicks, 0);
  assert.equal(actRes.results[4].requires_user_confirm, true);
  assert.ok(aiCursor.classList.contains("is-danger"));
  assert.ok(popoverOpens >= 1);

  // 3.0.1) 底边缘控件触发气泡上翻 flip-top，且常规步骤完成后底部控制条常驻显示「正在思考下一步…」
  const edgeRes = await ctx.wsmcAiUi.executeSteps([{ action: "point", id: "settingsBtn", wait_ms: 10 }]);
  assert.equal(edgeRes.ok, true);
  assert.ok(aiCursor.classList.contains("flip-top"));
  assert.equal(aiStopBar.hidden, false);
  assert.equal(aiStopTitle.textContent, "aiControlActive");
  assert.equal(aiStopText.textContent, "aiControlThinking");

  // 3.0.2) 点击底部条「停止操作」立即调用 gui_disconnect 并切至已断开态常驻，支持「允许恢复」与「关闭」及拖拽位置重置
  aiStopBtn.click();
  assert.equal(disconnectCalls, 1);
  assert.ok(aiStopBar.classList.contains("is-disconnected"));
  assert.equal(aiStopTitle.textContent, "aiControlDisconnected");
  assert.equal(aiResumeBtn.classList.contains("hidden"), false);
  assert.equal(aiCloseBtn.classList.contains("hidden"), false);

  aiResumeBtn.click();
  assert.equal(resumeCalls, 1);
  assert.equal(aiStopBar.hidden, true);

  // 3.0.3) 收到 gui-done 事件切为绿色完成态，常驻底部显示摘要，点「关闭」后隐藏并重置拖拽位置
  aiStopBar.style.left = "120px";
  aiStopBar.style.top = "80px";
  for (const fn of eventHandlers) fn("gui-done", { summary: "已定位目录" });
  assert.equal(aiStopBar.hidden, false);
  assert.ok(aiStopBar.classList.contains("is-done"));
  assert.equal(aiStopTitle.textContent, "aiControlDone");
  assert.equal(aiStopText.textContent, "已定位目录");
  assert.equal(aiCloseBtn.classList.contains("hidden"), false);
  aiCloseBtn.click();
  assert.equal(aiStopBar.hidden, true);
  assert.equal(aiStopBar.style.left, "");
  assert.equal(aiStopBar.style.top, "");

  // 3.1) 设置页安全开关在 input/click 下受护栏拦截
  settingsOverlay.classList.remove("hidden");
  const secRes = await ctx.wsmcAiUi.executeSteps([
    { action: "input", id: "cliAutoApproveDangerChk", text: "true", wait_ms: 10 },
    { action: "input", id: "safetyRiskPromptChk", text: "false", wait_ms: 10 },
  ]);
  assert.equal(secRes.results.length, 1);
  assert.equal(secRes.results[0].requires_user_confirm, true);
  assert.equal(cliAutoApproveChk.checked, false);
  assert.equal(safetyPromptChk.checked, true);

  // 3.2) 模态窗隔离、隐藏、禁用、非输入控件、AI 浮层自身拦截，单步失败立即截停并透传可读 error
  const blkRes = await ctx.wsmcAiUi.executeSteps([
    { action: "click", id: "sortMenuBtn", wait_ms: 10 },
    { action: "click", id: "pendingExecuteBtn", wait_ms: 10 },
  ]);
  assert.equal(blkRes.ok, false);
  assert.equal(blkRes.code, "GUI_STEP_FAILED");
  assert.equal(blkRes.completed_steps, 0);
  assert.equal(blkRes.results.length, 1);
  assert.equal(blkRes.results[0].error, "blocked_by_modal");
  assert.ok(String(blkRes.error || "").includes("settingsOverlay"));
  settingsOverlay.classList.add("hidden");

  const hidRes = await ctx.wsmcAiUi.executeSteps([{ action: "click", id: "hiddenBtn", wait_ms: 10 }]);
  assert.equal(hidRes.ok, false);
  assert.equal(hidRes.results[0].error, "target_hidden");

  const disRes = await ctx.wsmcAiUi.executeSteps([{ action: "click", id: "compareBtn", wait_ms: 10 }]);
  assert.equal(disRes.ok, false);
  assert.equal(disRes.results[0].error, "target_disabled");

  const nonInRes = await ctx.wsmcAiUi.executeSteps([{ action: "input", id: "sortMenuBtn", text: "x", wait_ms: 10 }]);
  assert.equal(nonInRes.ok, false);
  assert.equal(nonInRes.results[0].error, "not_inputtable");

  const selfRes = await ctx.wsmcAiUi.executeSteps([{ action: "click", id: "aiStopBtn", wait_ms: 10 }]);
  assert.equal(selfRes.ok, false);
  assert.equal(selfRes.results[0].error, "target_forbidden");

  // 4) 分级防误触：滚轮、空白容器、AI 倍速菜单均不打断也不暂停；点击业务控件改为温和暂停（可点继续）；Esc 立即终止
  const aiSpeedMenuStub = mkEl({ id: "aiSpeedMenu", tag: "DIV" });
  const aiSpeedOptStub = mkEl({ tag: "BUTTON", text: "1.5x" });
  aiSpeedOptStub.parentElement = aiSpeedMenuStub;
  allById.aiSpeedMenu = aiSpeedMenuStub;

  const clicksBeforePassive = sortBtn._clicks;
  const pPassive = ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "sortMenuBtn", wait_ms: 80 },
    { action: "click", id: "sortMenuBtn", wait_ms: 10 },
  ]);
  setTimeout(() => {
    for (const fn of docListeners.get("wheel") || []) {
      fn({ isTrusted: true, target: treeWrap });
    }
    for (const fn of docListeners.get("pointerdown") || []) {
      fn({ isTrusted: true, target: treeWrap });
      fn({ isTrusted: true, target: aiSpeedOptStub });
    }
  }, 20);
  const passiveRes = await pPassive;
  assert.equal(passiveRes.ok, true);
  assert.equal(passiveRes.interrupted, false);
  assert.equal(passiveRes.completed_steps, 2);
  assert.equal(sortBtn._clicks, clicksBeforePassive + 1);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().paused, false);
  delete allById.aiSpeedMenu;

  // 点击真实业务交互控件 -> 温和暂停，队列不作废，点继续恢复跑完
  const clicksBeforePause = sortBtn._clicks;
  const pPause = ctx.wsmcAiUi.executeSteps(
    [
      { action: "point", id: "sortMenuBtn", wait_ms: 80 },
      { action: "click", id: "sortMenuBtn", wait_ms: 10 },
    ],
    { pauseGraceMs: 2000 }
  );
  setTimeout(() => {
    for (const fn of docListeners.get("pointerdown") || []) {
      fn({ isTrusted: true, target: sortBtn });
    }
    setTimeout(() => {
      assert.equal(ctx.wsmcAiUi.getPlaybackState().paused, true);
      ctx.wsmcAiUi.togglePlayPause();
    }, 30);
  }, 20);
  const resumedRes = await pPause;
  assert.equal(resumedRes.ok, true);
  assert.equal(resumedRes.interrupted, false);
  assert.equal(resumedRes.completed_steps, 2);
  assert.equal(sortBtn._clicks, clicksBeforePause + 1);

  // 按 Escape 立即终止多步操作，后续步骤不执行
  const clicksBeforeEsc = sortBtn._clicks;
  const pEsc = ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "sortMenuBtn", wait_ms: 500 },
    { action: "click", id: "sortMenuBtn", wait_ms: 10 },
  ]);
  setTimeout(() => {
    for (const fn of docListeners.get("keydown") || []) {
      fn({ key: "Escape", isTrusted: true, preventDefault() {}, stopPropagation() {}, stopImmediatePropagation() {} });
    }
  }, 25);
  const intRes = await pEsc;
  assert.equal(intRes.interrupted, true);
  assert.equal(intRes.interrupted_by, "user_esc");
  assert.equal(intRes.completed_steps, 0);
  assert.equal(sortBtn._clicks, clicksBeforeEsc);
  assert.equal(aiStopBar.hidden, true);
  assert.equal(aiCursor.hidden, true);
  assert.ok(popoverCloses >= 1);

  // 5) 时序常量、长文案默认停留、按轮次首步无焦点置顶一次（同轮后续不重复）以及启动同步完成前阻塞 snapshot 回执
  assert.equal(ctx.wsmcAiUi.timing.idleDimMs, 10000);
  assert.equal(ctx.wsmcAiUi.timing.idleHideMs, 30000);
  const longWait = ctx.wsmcAiUi.defaultPointWaitMs("点击这里可以按目录净增长从大到小排序查看");
  assert.ok(longWait >= 2000 && longWait <= 3500);
  assert.equal(flashCalls.length, 0);

  for (const fn of eventHandlers) fn("gui-done", { summary: "round_reset" });
  docHasFocus = false;
  await ctx.wsmcAiUi.executeSteps([{ action: "point", id: "sortMenuBtn", wait_ms: 10 }]);
  assert.deepEqual(flashCalls, [3]);

  const presentCalls = [];
  ctx.state.api.present_window_for_ai = async (cnt) => {
    presentCalls.push(cnt);
    return { ok: true, presented: true, flashed: false };
  };
  // 同轮第 2 批步骤不再重复触发置顶
  await ctx.wsmcAiUi.executeSteps([{ action: "point", id: "sortMenuBtn", wait_ms: 10 }]);
  assert.deepEqual(presentCalls, []);

  // gui-done 收尾后再开启新轮次 -> 首步触发 1 次置顶
  for (const fn of eventHandlers) fn("gui-done", { summary: "round_end" });
  await ctx.wsmcAiUi.executeSteps([{ action: "point", id: "sortMenuBtn", wait_ms: 10 }]);
  assert.deepEqual(presentCalls, [3]);
  assert.deepEqual(flashCalls, [3]);
  delete ctx.state.api.present_window_for_ai;
  for (const fn of eventHandlers) fn("gui-done", { summary: "round_clean" });
  docHasFocus = true;

  let unlockSync = null;
  ctx.state._activeCompareSyncPromise = new Promise((r) => { unlockSync = r; });
  const repliesBefore = replies.length;
  for (const fn of eventHandlers) fn("gui-request", { req_id: "sync-wait-1", op: "snapshot", max_elements: 20 });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(replies.length, repliesBefore);
  unlockSync(true);
  ctx.state._activeCompareSyncPromise = null;
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(replies.length, repliesBefore + 1);
  assert.equal(replies.at(-1).id, "sync-wait-1");

  // 6) 分隔条快照采集、drag 平滑指针派发与无效零偏移拦截
  const snapWithSep = ctx.wsmcAiUi.collectSnapshot({ maxElements: 50 });
  const sepItem = snapWithSep.elements.find((e) => e.id === "sidebarResizer");
  assert.ok(sepItem);
  assert.equal(sepItem.role, "separator");
  assert.equal(sepItem.orientation, "vertical");

  dragLogs.length = 0;
  const dragOk = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", id: "sidebarResizer", dx: 60, dy: 0, wait_ms: 10 },
  ]);
  assert.equal(dragOk.ok, true);
  assert.equal(dragOk.results[0].dx, 60);
  assert.equal(dragOk.results[0].dy, 0);
  assert.equal(dragLogs[0].target, "el");
  assert.equal(dragLogs[0].type, "pointerdown");
  assert.equal(dragLogs[0].buttons, 1);
  assert.ok(dragLogs.some((ev) => ev.target === "window" && ev.type === "pointermove" && ev.buttons === 1));
  assert.equal(dragLogs.at(-1).target, "window");
  assert.equal(dragLogs.at(-1).type, "pointerup");
  assert.equal(dragLogs.at(-1).buttons, 0);

  const dragBad = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", id: "sidebarResizer", dx: 0, dy: 0, wait_ms: 10 },
  ]);
  assert.equal(dragBad.ok, false);
  assert.equal(dragBad.results[0].error, "invalid_drag_offset");

  // 7) 光标变虚后鼠标 hover 到光标/气泡上立即恢复实体并暂停倒数，移开后重新计数（10s/30s）
  await ctx.wsmcAiUi.executeSteps([{ action: "point", id: "sortMenuBtn", wait_ms: 10 }]);
  const getTimersByMs = (msVal) =>
    Array.from(longTimers.entries()).filter(([, entry]) => entry.ms === msVal);

  let dimTimers = getTimersByMs(10000);
  let hideTimers = getTimersByMs(30000);
  assert.equal(dimTimers.length, 1);
  assert.equal(hideTimers.length, 1);

  const [dimId1, dimObj1] = dimTimers[0];
  longTimers.delete(dimId1);
  dimObj1.fn(...(dimObj1.args || []));
  assert.equal(aiCursor.classList.contains("is-idle"), true);
  assert.equal(aiTargetHighlight.classList.contains("is-idle"), true);

  for (const fn of docListeners.get("pointermove") || []) {
    fn({ isTrusted: false, clientX: 80, clientY: 50 });
  }
  assert.equal(aiCursor.classList.contains("is-idle"), true);
  assert.equal(getTimersByMs(30000).length, 1);

  for (const fn of docListeners.get("pointermove") || []) {
    fn({ isTrusted: true, clientX: 80, clientY: 50 });
  }
  assert.equal(aiCursor.classList.contains("is-idle"), false);
  assert.equal(aiTargetHighlight.classList.contains("is-idle"), false);
  assert.equal(getTimersByMs(10000).length, 0);
  assert.equal(getTimersByMs(30000).length, 0);

  for (const fn of docListeners.get("pointermove") || []) {
    fn({ isTrusted: true, clientX: 900, clientY: 600 });
  }
  dimTimers = getTimersByMs(10000);
  hideTimers = getTimersByMs(30000);
  assert.equal(dimTimers.length, 1);
  assert.equal(hideTimers.length, 1);

  const [dimId2, dimObj2] = dimTimers[0];
  longTimers.delete(dimId2);
  dimObj2.fn(...(dimObj2.args || []));
  assert.equal(aiCursor.classList.contains("is-idle"), true);

  const [hideId2, hideObj2] = hideTimers[0];
  longTimers.delete(hideId2);
  hideObj2.fn(...(hideObj2.args || []));
  assert.equal(aiCursor.hidden, true);

  // 8) rAF 冻结由 setTimeout 兜底完成；单步卡死由看门狗超时截停并保底返回已执行结果
  ctx.requestAnimationFrame = () => 1;
  ctx.cancelAnimationFrame = () => {};
  const rafFrozenRes = await ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "settingsBtn", wait_ms: 10 },
  ]);
  assert.equal(rafFrozenRes.ok, true);
  assert.equal(rafFrozenRes.total_steps, 1);
  delete ctx.requestAnimationFrame;
  delete ctx.cancelAnimationFrame;

  const clicksBeforeWd = sortBtn._clicks;
  const wdRes = await ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "sortMenuBtn", wait_ms: 10 },
    { action: "point", id: "sortMenuBtn", wait_ms: 800, step_timeout_ms: 80 },
    { action: "click", id: "sortMenuBtn", wait_ms: 10 },
  ]);
  assert.equal(wdRes.ok, false);
  assert.equal(wdRes.code, "GUI_STEP_FAILED");
  assert.equal(wdRes.total_steps, 3);
  assert.equal(wdRes.completed_steps, 1);
  assert.equal(wdRes.failed_step_index, 1);
  assert.equal(wdRes.results.length, 2);
  assert.equal(wdRes.results[0].ok, true);
  assert.equal(wdRes.results[1].error, "step_timeout");
  assert.equal(sortBtn._clicks, clicksBeforeWd);

  for (const fn of eventHandlers) fn("gui-done", { summary: "done" });
  console.log("AI_COLLAB_FRONTEND_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_COLLAB_FRONTEND_OK" in proc.stdout


def test_gui_wait_timeout_auto_sync_and_taskbar_flash(tmp_path, monkeypatch):
    """验证 wait_ms 30s 上限、多步超时自适应、AI 唤起自动同步标记及无焦点任务栏温和闪烁。"""
    from types import SimpleNamespace
    import app.api.base as api_base_mod
    from backend.service import create_backend_service

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_wait_flash.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    norm_steps, err = svc._normalize_gui_steps(
        {
            "steps": [
                {"action": "point", "ref": "e1", "wait_ms": 25000},
                {"action": "click", "ref": "e2", "wait_ms": 99999},
                {"action": "drag", "id": "sidebarResizer", "dx": 80, "dy": -9999},
            ]
        }
    )
    assert err is None
    assert norm_steps[0]["wait_ms"] == 25000
    assert norm_steps[1]["wait_ms"] == 30000
    assert norm_steps[2]["dx"] == 80
    assert norm_steps[2]["dy"] == -4000

    recorded_timeouts: list[float] = []
    orig_bridge = svc._request_gui_bridge

    def _fake_bridge(op, payload, *, open_gui=True, timeout_s=15.0):
        recorded_timeouts.append(float(timeout_s))
        return {"ok": True, "interrupted": False, "completed_steps": len(payload.get("steps") or []), "results": []}

    svc._request_gui_bridge = _fake_bridge
    try:
        svc._act_gui_act(
            {
                "steps": [
                    {"action": "point", "ref": "e1", "wait_ms": 25000},
                    {"action": "point", "ref": "e2", "wait_ms": 20000},
                ]
            }
        )
        assert recorded_timeouts[-1] >= 60.0
        svc._act_gui_act({"steps": [{"action": "point", "ref": "e1"}], "timeout_s": 150.0})
        assert recorded_timeouts[-1] == 150.0
        svc._act_gui_act({"steps": [{"action": "point", "ref": "e1"}], "timeout_s": 999.0})
        assert recorded_timeouts[-1] == 180.0
    finally:
        svc._request_gui_bridge = orig_bridge

    # AI 仅在 gui 主动唤起主窗期间开放静默自动同步对比树标记
    svc._diff = SimpleNamespace(old_meta=None, new_meta=None, total_delta=0)
    svc._diff_key = ("old.dbz", "new.dbz", "actual")
    svc._diff_source = "cli"
    assert svc._status_extra()["gui_auto_sync_compare"] is False
    svc._on_open_gui = lambda: None
    svc._ensure_gui_connected(open_gui=True, timeout_s=0.5)
    assert svc._status_extra()["gui_auto_sync_compare"] is True

    # Win32 任务栏闪烁判定：聚焦本窗或其子弹窗时不闪；失焦时按 FLASHW_TRAY(0x2) 闪烁；3 秒内防抖
    flashed_records: list[tuple[int, int, int]] = []

    class _MockUser32:
        def __init__(self, fg_hwnd: int, ancestor_hwnd: int = 0) -> None:
            self.fg = fg_hwnd
            self.anc = ancestor_hwnd

        def GetForegroundWindow(self) -> int:
            return self.fg

        def GetAncestor(self, hwnd: int, flags: int) -> int:
            return self.anc if hwnd == self.fg and flags == 3 else 0

        def FlashWindowEx(self, ptr) -> int:
            obj = ptr._obj
            flashed_records.append((int(obj.hwnd), int(obj.dwFlags), int(obj.uCount)))
            return 1

    res_focus = api_base_mod._flash_taskbar_if_unfocused(1001, count=3, user32=_MockUser32(1001))
    assert res_focus["flashed"] is False and res_focus["reason"] == "focused"
    res_child = api_base_mod._flash_taskbar_if_unfocused(1001, count=3, user32=_MockUser32(2002, ancestor_hwnd=1001))
    assert res_child["flashed"] is False and res_child["reason"] == "focused"
    assert flashed_records == []

    res_bg = api_base_mod._flash_taskbar_if_unfocused(1001, count=3, user32=_MockUser32(9999))
    assert res_bg == {"ok": True, "flashed": True}
    assert flashed_records == [(1001, 0x00000002, 3)]

    api = api_base_mod.ApiBase()
    api._titlebar = SimpleNamespace(hwnd=lambda: 1001)
    monkeypatch.setattr(api_base_mod, "_flash_taskbar_if_unfocused", lambda hwnd, count=3: {"ok": True, "flashed": True})
    first = api.flash_window_taskbar(3)
    second = api.flash_window_taskbar(3)
    assert first["flashed"] is True
    assert second["flashed"] is False and second["reason"] == "throttled"

    # Win32 一次性置顶：聚焦时不打扰；失焦普通窗仅短暂置顶再取消（不破坏最大化），锁焦点时补闪烁；最小化窗先还原且拿到焦点不再闪烁；3 秒共用节流
    class _MockPresentUser32:
        def __init__(self, fg_hwnd: int, *, ancestor_hwnd: int = 0, iconic: bool = False, visible: bool = True, grant_fg_on_set: bool = False) -> None:
            self.fg = fg_hwnd
            self.anc = ancestor_hwnd
            self.iconic = iconic
            self.visible = visible
            self.grant_fg_on_set = grant_fg_on_set
            self.calls: list[tuple] = []

        def GetForegroundWindow(self) -> int:
            return self.fg

        def GetAncestor(self, hwnd: int, flags: int) -> int:
            return self.anc if hwnd == self.fg and flags == 3 else 0

        def IsIconic(self, hwnd: int) -> int:
            return 1 if self.iconic else 0

        def IsWindowVisible(self, hwnd: int) -> int:
            return 1 if self.visible else 0

        def ShowWindow(self, hwnd: int, cmd: int) -> int:
            self.calls.append(("ShowWindow", int(hwnd), int(cmd)))
            if cmd == 9:
                self.iconic = False
                self.visible = True
            return 1

        def SetWindowPos(self, hwnd: int, after: int, x: int, y: int, cx: int, cy: int, flags: int) -> int:
            self.calls.append(("SetWindowPos", int(hwnd), int(after), int(flags)))
            return 1

        def BringWindowToTop(self, hwnd: int) -> int:
            self.calls.append(("BringWindowToTop", int(hwnd)))
            return 1

        def SetForegroundWindow(self, hwnd: int) -> int:
            self.calls.append(("SetForegroundWindow", int(hwnd)))
            if self.grant_fg_on_set:
                self.fg = int(hwnd)
                return 1
            return 0

        def FlashWindowEx(self, ptr) -> int:
            obj = ptr._obj
            self.calls.append(("FlashWindowEx", int(obj.hwnd), int(obj.dwFlags), int(obj.uCount)))
            return 1

    mock_focused = _MockPresentUser32(1001)
    assert api_base_mod._present_window_if_unfocused(1001, flash_count=3, user32=mock_focused) == {
        "ok": True,
        "presented": False,
        "flashed": False,
        "reason": "focused",
    }
    assert mock_focused.calls == []

    mock_child = _MockPresentUser32(2002, ancestor_hwnd=1001)
    assert api_base_mod._present_window_if_unfocused(1001, flash_count=3, user32=mock_child) == {
        "ok": True,
        "presented": False,
        "flashed": False,
        "reason": "focused",
    }
    assert mock_child.calls == []

    mock_bg_locked = _MockPresentUser32(9999, iconic=False, visible=True, grant_fg_on_set=False)
    res_bg_present = api_base_mod._present_window_if_unfocused(1001, flash_count=3, user32=mock_bg_locked)
    assert res_bg_present == {"ok": True, "presented": True, "flashed": True}
    assert mock_bg_locked.calls == [
        ("SetWindowPos", 1001, -1, 0x0053),
        ("SetWindowPos", 1001, -2, 0x0053),
        ("BringWindowToTop", 1001),
        ("SetForegroundWindow", 1001),
        ("FlashWindowEx", 1001, 0x00000002, 3),
    ]

    mock_iconic_ok = _MockPresentUser32(9999, iconic=True, visible=True, grant_fg_on_set=True)
    res_iconic_present = api_base_mod._present_window_if_unfocused(1001, flash_count=3, user32=mock_iconic_ok)
    assert res_iconic_present == {"ok": True, "presented": True, "flashed": False}
    assert mock_iconic_ok.calls == [
        ("ShowWindow", 1001, 9),
        ("SetWindowPos", 1001, -1, 0x0053),
        ("SetWindowPos", 1001, -2, 0x0053),
        ("BringWindowToTop", 1001),
        ("SetForegroundWindow", 1001),
    ]

    api_present = api_base_mod.ApiBase()
    api_present._titlebar = SimpleNamespace(hwnd=lambda: 1001)
    monkeypatch.setattr(
        api_base_mod,
        "_present_window_if_unfocused",
        lambda hwnd, flash_count=3: {"ok": True, "presented": True, "flashed": False},
    )
    p1 = api_present.present_window_for_ai(3)
    p2 = api_present.present_window_for_ai(3)
    assert p1["presented"] is True
    assert p2 == {"ok": True, "presented": False, "flashed": False, "reason": "throttled"}

    css_text = (REPO_ROOT / "web" / "style.css").read_text(encoding="utf-8")
    bubble_css = css_text.split(".ai-cursor-bubble {", 1)[1].split("}", 1)[0]
    assert "width: max-content;" in bubble_css
    assert "max-width: min(300px, calc(100vw - 32px));" in bubble_css

    log_panel_css = css_text.split(".ai-log-panel {", 1)[1].split("\n.ai-log-head {", 1)[0]
    assert "transition-behavior: allow-discrete;" in log_panel_css
    assert "overlay" in log_panel_css
    assert "@starting-style" in log_panel_css

    log_recall_css = css_text.split(".ai-log-recall {", 1)[1].split("\n@media (prefers-reduced-motion: reduce)", 1)[0]
    assert "transition-behavior: allow-discrete;" in log_recall_css
    assert "overlay" in log_recall_css
    assert "@starting-style" in log_recall_css


def test_gui_paused_by_user_protocol_and_timeout_passthrough(tmp_path):
    """后端应透传 timeout_ms 并在前端回传 paused_by_user 时映射为 409 GUI_PAUSED_BY_USER。"""
    from backend.service import create_backend_service

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_paused.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    port = svc.start()
    sub = svc.hub.subscribe(client_kind="gui")
    stop_flag = threading.Event()
    seen_timeouts: list[int] = []

    def _gui_worker() -> None:
        while not stop_flag.is_set():
            try:
                ev = sub.get(timeout=0.1)
            except queue.Empty:
                continue
            if ev is None:
                break
            if ev.event == "gui-request" and ev.payload.get("op") == "act":
                seen_timeouts.append(int(ev.payload.get("timeout_ms") or 0))
                _http_post_json_raw(
                    port,
                    "/api/cmd/gui.reply",
                    {
                        "req_id": ev.payload["req_id"],
                        "result": {
                            "ok": False,
                            "paused_by_user": True,
                            "interrupted": False,
                            "total_steps": 5,
                            "completed_steps": 2,
                            "results": [
                                {"ok": True, "action": "point", "label": "设置1"},
                                {"ok": True, "action": "point", "label": "设置2"},
                            ],
                            "snapshot": {"element_count": 1, "elements": []},
                        },
                    },
                    source="gui",
                )

    t = threading.Thread(target=_gui_worker, daemon=True)
    t.start()
    try:
        st, body = _http_post_json_raw(
            port,
            "/api/cmd/gui.act",
            {
                "steps": [
                    {"action": "point", "ref": "e1", "wait_ms": 2000},
                    {"action": "point", "ref": "e2", "wait_ms": 2000},
                    {"action": "point", "ref": "e3", "wait_ms": 2000},
                    {"action": "point", "ref": "e4", "wait_ms": 2000},
                    {"action": "point", "ref": "e5", "wait_ms": 2000},
                ]
            },
            source="cli",
        )
        assert st == 409
        assert body["ok"] is False
        assert body["error"]["code"] == "GUI_PAUSED_BY_USER"
        details = body["error"]["details"]
        assert details["paused_by_user"] is True
        assert details["completed_steps"] == 2
        assert details["total_steps"] == 5
        assert len(details["results"]) == 2
        assert seen_timeouts and seen_timeouts[0] >= 30000
    finally:
        stop_flag.set()
        sub.close()
        t.join(timeout=2.0)
        svc.stop()


def test_frontend_ai_playback_and_ephemeral_log():
    """在完整播控 DOM 的 Node VM 中验证自动轮次分组、零副作用回指、可暂停看门狗、长暂停只读续播及跨页回看。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const repo = process.env.WSMC_REPO_ROOT;

function mkClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    clear: () => set.clear(),
    values: () => Array.from(set),
    toggle: (x, force) => {
      if (force === undefined) {
        if (set.has(x)) { set.delete(x); return false; }
        set.add(x); return true;
      }
      if (force) set.add(x); else set.delete(x);
      return !!force;
    },
    contains: (x) => set.has(x),
  };
}

const byId = Object.create(null);

function mkEl({ id = "", tag = "BUTTON", classes = [], text = "", rect = null, hidden = false, value = "", type = "", checked = false } = {}) {
  const attrs = {};
  const listeners = new Map();
  const cl = mkClassList(classes);
  let el;
  el = {
    id,
    tagName: tag.toUpperCase(),
    type,
    value,
    checked: !!checked,
    disabled: false,
    hidden: !!hidden,
    innerText: text,
    textContent: text,
    title: "",
    placeholder: "",
    dataset: {},
    style: { setProperty: () => {} },
    classList: cl,
    get className() { return cl.values().join(" "); },
    set className(v) {
      cl.clear();
      String(v || "").split(/\s+/).filter(Boolean).forEach((c) => cl.add(c));
    },
    children: [],
    parentElement: null,
    _clicks: 0,
    _events: [],
    get firstChild() { return el.children[0] || null; },
    get childElementCount() { return el.children.length; },
    appendChild: (ch) => {
      if (!ch) return ch;
      ch.parentElement = el;
      el.children.push(ch);
      return ch;
    },
    removeChild: (ch) => {
      const idx = el.children.indexOf(ch);
      if (idx >= 0) {
        el.children.splice(idx, 1);
        ch.parentElement = null;
      }
      return ch;
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] ?? "",
    hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
    removeAttribute: (k) => { delete attrs[k]; },
    closest: (sel) => {
      let cur = el;
      const parts = String(sel).split(",").map((s) => s.trim());
      while (cur) {
        for (const p of parts) {
          if (p.startsWith("#") && cur.id === p.slice(1)) return cur;
          if (p.startsWith(".") && cur.classList.contains(p.slice(1))) return cur;
          if (p === "[hidden]" && cur.hidden) return cur;
          if (p === "dialog" && cur.tagName === "DIALOG") return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector: (sel) => {
      const all = el.querySelectorAll(sel);
      return all.length ? all[0] : null;
    },
    querySelectorAll: (sel) => {
      const matchOne = (node, part) => {
        if (!node || typeof part !== "string") return false;
        const p = part.trim();
        if (!p) return false;
        const attrRe = /\[([^=\]]+)(?:="([^"]*)")?\]/g;
        let base = p.replace(attrRe, "");
        let m;
        while ((m = attrRe.exec(p)) !== null) {
          const val = node.getAttribute ? node.getAttribute(m[1]) : "";
          if (m[2] !== undefined && val !== m[2]) return false;
          if (m[2] === undefined && (!node.hasAttribute || !node.hasAttribute(m[1]))) return false;
        }
        const clsRe = /\.([a-zA-Z0-9_-]+)/g;
        let cm;
        while ((cm = clsRe.exec(base)) !== null) {
          if (!node.classList || !node.classList.contains(cm[1])) return false;
        }
        base = base.replace(clsRe, "").trim();
        if (base && base.startsWith("#")) {
          if (node.id !== base.slice(1)) return false;
        } else if (base && base !== "*") {
          if (String(node.tagName || "").toUpperCase() !== base.toUpperCase()) return false;
        }
        return true;
      };
      const selectors = String(sel).split(",").map((s) => s.trim()).filter(Boolean);
      const out = [];
      const walk = (node) => {
        for (const ch of node.children || []) {
          if (selectors.some((s) => matchOne(ch, s))) out.push(ch);
          walk(ch);
        }
      };
      walk(el);
      return out;
    },
    getBoundingClientRect: () => rect || { top: 40, left: 40, right: 160, bottom: 72, width: 120, height: 32 },
    scrollIntoView: () => {},
    scrollBy: () => {},
    focus: () => {},
    click: () => {
      el._clicks += 1;
      for (const fn of listeners.get("click") || []) {
        fn({ target: el, preventDefault: () => {}, stopPropagation: () => {} });
      }
    },
    addEventListener: (ev, fn) => {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    removeEventListener: (ev, fn) => {
      if (!listeners.has(ev)) return;
      listeners.set(ev, listeners.get(ev).filter((f) => f !== fn));
    },
    dispatchEvent: (ev) => {
      el._events.push(ev.key ? `${ev.type}:${ev.key}` : (ev.type || "ev"));
      for (const fn of listeners.get(ev.type) || []) fn(ev);
    },
  };
  if (id) byId[id] = el;
  return el;
}

const sortMenuBtn = mkEl({ id: "sortMenuBtn", text: "排序" });
const newFolderBtn = mkEl({ id: "newFolderBtn", text: "" });
newFolderBtn.title = "新建文件夹以归纳快照";
newFolderBtn.setAttribute("aria-label", "New folder");
const snapSortMenuBtn = mkEl({ id: "snapSortMenuBtn", text: "\n    \n  " });
snapSortMenuBtn.title = "快照排序";
const searchWrap = mkEl({ id: "treeSearchWrap", tag: "DIV" });
const treeSearchInput = mkEl({ id: "treeSearchInput", tag: "INPUT", type: "text" });
searchWrap.appendChild(treeSearchInput);
const sidebarResizer = mkEl({ id: "sidebarResizer", tag: "DIV", rect: { top: 60, left: 260, right: 266, bottom: 760, width: 6, height: 700 } });
sidebarResizer.setAttribute("role", "separator");

const settingsOverlay = mkEl({ id: "settingsOverlay", tag: "DIV", classes: ["overlay", "hidden"] });
const settingsTitleEl = mkEl({ id: "settingsTitleEl", tag: "H2", classes: ["settings-title"], text: "设置" });
settingsOverlay.appendChild(settingsTitleEl);
const tabGeneralBtn = mkEl({ tag: "BUTTON", classes: ["settings-tab", "active"], text: "通用" });
tabGeneralBtn.setAttribute("data-settings-tab", "general");
const tabPerfBtn = mkEl({ tag: "BUTTON", classes: ["settings-tab"], text: "性能" });
tabPerfBtn.setAttribute("data-settings-tab", "perf");
settingsOverlay.appendChild(tabGeneralBtn);
settingsOverlay.appendChild(tabPerfBtn);
const paneGeneral = mkEl({ tag: "DIV", classes: ["settings-pane", "active"] });
paneGeneral.setAttribute("data-settings-pane", "general");
const panePerf = mkEl({ tag: "DIV", classes: ["settings-pane", "hidden"] });
panePerf.setAttribute("data-settings-pane", "perf");
const compressChk = mkEl({ id: "compressChk", tag: "INPUT", type: "checkbox", checked: true, rect: { top: 180, left: 320, right: 340, bottom: 200, width: 20, height: 20 } });
const cliAutoApproveDangerChk = mkEl({ id: "cliAutoApproveDangerChk", tag: "INPUT", type: "checkbox", checked: false });
paneGeneral.appendChild(compressChk);
paneGeneral.appendChild(cliAutoApproveDangerChk);
settingsOverlay.appendChild(paneGeneral);
settingsOverlay.appendChild(panePerf);

function switchSettingsTab(tabId) {
  const isGen = tabId === "general";
  tabGeneralBtn.classList.toggle("active", isGen);
  tabPerfBtn.classList.toggle("active", !isGen);
  paneGeneral.classList.toggle("hidden", !isGen);
  paneGeneral.classList.toggle("active", isGen);
  panePerf.classList.toggle("hidden", isGen);
  panePerf.classList.toggle("active", !isGen);
}

const aiStopBar = mkEl({ id: "aiStopBar", tag: "DIV", hidden: true, rect: { top: 740, left: 420, right: 860, bottom: 780, width: 440, height: 40 } });
const aiPlayerControls = mkEl({ id: "aiPlayerControls", tag: "DIV", classes: ["hidden"] });
const aiPrevBtn = mkEl({ id: "aiPrevBtn", tag: "BUTTON" });
const aiPlayPauseBtn = mkEl({ id: "aiPlayPauseBtn", tag: "BUTTON" });
const aiIcoPause = mkEl({ tag: "SVG", classes: ["ai-ico-pause"] });
const aiIcoPlay = mkEl({ tag: "SVG", classes: ["ai-ico-play", "hidden"] });
aiPlayPauseBtn.appendChild(aiIcoPause);
aiPlayPauseBtn.appendChild(aiIcoPlay);
const aiNextBtn = mkEl({ id: "aiNextBtn", tag: "BUTTON" });
const aiSpeedBtn = mkEl({ id: "aiSpeedBtn", tag: "BUTTON" });
const aiSpeedBtnLabel = mkEl({ id: "aiSpeedBtnLabel", tag: "SPAN", text: "1x" });
aiSpeedBtn.appendChild(aiSpeedBtnLabel);
aiPlayerControls.appendChild(aiPrevBtn);
aiPlayerControls.appendChild(aiPlayPauseBtn);
aiPlayerControls.appendChild(aiNextBtn);
aiPlayerControls.appendChild(aiSpeedBtn);
const aiSpeedMenu = mkEl({ id: "aiSpeedMenu", tag: "DIV", hidden: true });
const aiSpeedOpts = {};
for (const sp of ["0.5x", "1x", "1.5x", "2x"]) {
  const opt = mkEl({ tag: "BUTTON", classes: sp === "1x" ? ["ai-speed-opt", "is-active"] : ["ai-speed-opt"] });
  opt.setAttribute("data-speed", sp);
  aiSpeedMenu.appendChild(opt);
  aiSpeedOpts[sp] = opt;
}
const aiStopTitle = mkEl({ id: "aiStopTitle", tag: "STRONG", text: "AI 正在操控界面" });
const aiStepBadge = mkEl({ id: "aiStepBadge", tag: "SPAN", classes: ["hidden"] });
const aiStopText = mkEl({ id: "aiStopText", tag: "SPAN" });
const aiLogToggleBtn = mkEl({ id: "aiLogToggleBtn", tag: "BUTTON", classes: ["hidden"] });
const aiLogCountBadge = mkEl({ id: "aiLogCountBadge", tag: "SPAN", text: "0" });
aiLogToggleBtn.appendChild(aiLogCountBadge);
const aiStopBtn = mkEl({ id: "aiStopBtn", tag: "BUTTON", text: "停止操作" });
const aiResumeBtn = mkEl({ id: "aiResumeBtn", tag: "BUTTON", classes: ["hidden"] });
const aiCloseBtn = mkEl({ id: "aiCloseBtn", tag: "BUTTON", classes: ["hidden"] });
const aiStepProgress = mkEl({ id: "aiStepProgress", tag: "DIV", classes: ["hidden"] });
const aiStepProgressFill = mkEl({ id: "aiStepProgressFill", tag: "DIV" });
aiStepProgress.appendChild(aiStepProgressFill);
for (const c of [aiPlayerControls, aiStopTitle, aiStepBadge, aiStopText, aiLogToggleBtn, aiStopBtn, aiResumeBtn, aiCloseBtn, aiStepProgress]) {
  aiStopBar.appendChild(c);
}

const aiLogPanel = mkEl({ id: "aiLogPanel", tag: "DIV", hidden: true, rect: { top: 300, left: 480, right: 856, bottom: 720, width: 376, height: 420 } });
const aiLogChangesOnlyBtn = mkEl({ id: "aiLogChangesOnlyBtn", tag: "BUTTON" });
const aiLogClearBtn = mkEl({ id: "aiLogClearBtn", tag: "BUTTON" });
const aiLogCloseBtn = mkEl({ id: "aiLogCloseBtn", tag: "BUTTON" });
const aiLogReplayNotice = mkEl({ id: "aiLogReplayNotice", tag: "DIV", classes: ["hidden"] });
const aiLogBody = mkEl({ id: "aiLogBody", tag: "DIV" });
aiLogPanel.appendChild(aiLogChangesOnlyBtn);
aiLogPanel.appendChild(aiLogClearBtn);
aiLogPanel.appendChild(aiLogCloseBtn);
aiLogPanel.appendChild(aiLogReplayNotice);
aiLogPanel.appendChild(aiLogBody);

const aiLogRecallBtn = mkEl({ id: "aiLogRecallBtn", tag: "DIV", hidden: true });
const aiLogRecallOpenBtn = mkEl({ id: "aiLogRecallOpenBtn", tag: "BUTTON" });
const aiLogRecallCount = mkEl({ id: "aiLogRecallCount", tag: "SPAN", text: "0" });
const aiLogRecallDismissBtn = mkEl({ id: "aiLogRecallDismissBtn", tag: "BUTTON" });
aiLogRecallOpenBtn.appendChild(aiLogRecallCount);
aiLogRecallBtn.appendChild(aiLogRecallOpenBtn);
aiLogRecallBtn.appendChild(aiLogRecallDismissBtn);

const aiCursorLayer = mkEl({ id: "aiCursorLayer", tag: "DIV", hidden: true });
const aiTargetHighlight = mkEl({ id: "aiTargetHighlight", tag: "DIV", hidden: true });
const aiCursor = mkEl({ id: "aiCursor", tag: "DIV", hidden: true });
const aiCursorRipple = mkEl({ id: "aiCursorRipple", tag: "SPAN" });
const aiCursorBubble = mkEl({ id: "aiCursorBubble", tag: "DIV" });
const aiCursorBadge = mkEl({ id: "aiCursorBadge", tag: "SPAN", text: "AI" });
const aiCursorLabel = mkEl({ id: "aiCursorLabel", tag: "SPAN" });
const aiCursorMeta = mkEl({ id: "aiCursorMeta", tag: "SPAN", classes: ["hidden"] });
aiCursorBubble.appendChild(aiCursorBadge);
aiCursorBubble.appendChild(aiCursorLabel);
aiCursorBubble.appendChild(aiCursorMeta);
aiCursor.appendChild(aiCursorRipple);
aiCursor.appendChild(aiCursorBubble);
aiCursorLayer.appendChild(aiTargetHighlight);
aiCursorLayer.appendChild(aiCursor);

const docListeners = new Map();
const eventHandlers = [];
const nativeSetTimeout = setTimeout;
const nativeClearTimeout = clearTimeout;
let longTimerSeq = 1000000;
const longTimers = new Map();
const _setTimeout = (fn, ms, ...args) => {
  const dur = Number(ms) || 0;
  if (dur >= 8000) {
    const id = ++longTimerSeq;
    longTimers.set(id, { fn, ms: dur, args });
    return id;
  }
  return nativeSetTimeout(fn, dur, ...args);
};
const _clearTimeout = (id) => {
  if (longTimers.has(id)) {
    longTimers.delete(id);
    return;
  }
  return nativeClearTimeout(id);
};

const treeWrap = mkEl({ id: "treeWrap", tag: "DIV" });

const ctx = {
  console, Date, Math, Number, String, Array, Object, Set, Map, Promise, Error,
  setTimeout: _setTimeout,
  clearTimeout: _clearTimeout,
  LANG: "zh",
  t: (k, ...args) => {
    if (k === "aiChangeCheckedOff") return "已勾选 → 未勾选";
    if (k === "aiChangeCheckedOn") return "未勾选 → 已勾选";
    if (k === "aiChangeInput") return `输入 "${args[0]}"`;
    return args.length ? `${k}:${args[0]}` : k;
  },
  switchSettingsTab,
  state: {
    compared: false,
    api: {
      gui_reply: async () => {},
      gui_disconnect: async () => ({ ok: true }),
      gui_resume: async () => ({ ok: true }),
      flash_window_taskbar: async () => ({ ok: true }),
    },
  },
  wsmcEvents: { on: (fn) => eventHandlers.push(fn) },
  CSS: { supports: () => false },
  Event: function (type) { this.type = type; },
  KeyboardEvent: function (type, opts) { this.type = type; this.key = opts && opts.key; },
  innerWidth: 1280,
  innerHeight: 800,
  dispatchEvent: () => true,
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
  document: {
    documentElement: { getAttribute: () => "light", addEventListener: () => {} },
    body: mkEl({ tag: "BODY" }),
    hasFocus: () => true,
    createElement: (tag) => mkEl({ tag }),
    getElementById: (id) => byId[id] || null,
    querySelector: (sel) => (sel === "#treeWrap" ? treeWrap : null),
    querySelectorAll: (sel) => {
      if (sel.includes("dialog[open]")) return [];
      return [sortMenuBtn, newFolderBtn, snapSortMenuBtn, treeSearchInput, sidebarResizer, compressChk, cliAutoApproveDangerChk];
    },
    addEventListener: (ev, fn) => {
      if (!docListeners.has(ev)) docListeners.set(ev, []);
      docListeners.get(ev).push(fn);
    },
    removeEventListener: (ev, fn) => {
      if (!docListeners.has(ev)) return;
      docListeners.set(ev, docListeners.get(ev).filter((f) => f !== fn));
    },
  },
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(repo, "web_shared", "js", "ai_collab.js"), "utf8"), ctx, { filename: "ai_collab.js" });

async function waitUntil(pred, timeoutMs = 2000) {
  const end = Date.now() + timeoutMs;
  while (!pred()) {
    if (Date.now() > end) throw new Error("waitUntil timeout");
    await new Promise((r) => nativeSetTimeout(r, 5));
  }
}

(async () => {
  // 1) 第 1 轮（设置弹窗内）：状态变更留痕 + 护栏拦截 + gui-done 自动封组 + 关闭底栏显露召回胶囊
  settingsOverlay.classList.remove("hidden");
  const r1 = await ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "compressChk", label: "压缩快照说明", wait_ms: 10 },
    { action: "input", id: "compressChk", text: "false", wait_ms: 10 },
    { action: "click", id: "cliAutoApproveDangerChk", wait_ms: 10 },
  ]);
  assert.equal(r1.completed_steps, 3);
  assert.equal(compressChk.checked, false);
  for (const fn of eventHandlers) fn("gui-done", { summary: "设置检查完" });

  let hist = ctx.wsmcAiUi.getHistory();
  assert.equal(hist.groups.length, 1);
  assert.equal(hist.groups[0].status, "done");
  assert.equal(hist.groups[0].summary, "设置检查完");
  assert.equal(hist.entries[0].context.settingsTab, "general");
  assert.equal(hist.entries[1].changeText, "已勾选 → 未勾选");
  assert.equal(hist.entries[2].verbKey, "confirm");

  aiCloseBtn.click();
  assert.equal(aiStopBar.hidden, true);
  assert.equal(aiLogRecallBtn.hidden, false);
  assert.equal(aiLogRecallCount.textContent, "3");

  // 2) 第 2 轮（主界面）：自动开新组、旧组折叠；仅看改动过滤；播控 ◀ 零副作用回指 + 日志面版滚轮免打断 + 看门狗暂停冻结 + ⏭ 跳回最新
  settingsOverlay.classList.add("hidden");
  const clicksBefore = sortMenuBtn._clicks;
  const run2Promise = ctx.wsmcAiUi.executeSteps([
    { action: "click", id: "sortMenuBtn", label: "先点击排序", wait_ms: 15 },
    { action: "point", id: "sidebarResizer", label: "拖动可调宽度", wait_ms: 220, step_timeout_ms: 320 },
    { action: "click", id: "sortMenuBtn", label: "再点击排序", wait_ms: 10 },
  ]);

  await waitUntil(() => ctx.wsmcAiUi.getHistory().entries.length >= 5);
  assert.equal(sortMenuBtn._clicks, clicksBefore + 1);
  aiPrevBtn.click();
  await waitUntil(() => ctx.wsmcAiUi.getPlaybackState().paused === true && aiCursor.classList.contains("is-replay"));

  assert.equal(sortMenuBtn._clicks, clicksBefore + 1);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().reviewIndex, 3);

  // 回看状态下：点击 ⏭（下一步）单步前进 1 条并仍保持暂停，不直接跳最新或跳过执行
  aiNextBtn.click();
  await waitUntil(() => ctx.wsmcAiUi.getPlaybackState().reviewIndex === 4);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().paused, true);
  assert.equal(sortMenuBtn._clicks, clicksBefore + 1);

  // 退回后检验日志滚轮免打断 + 看门狗暂停冻结，再模拟鼠标悬停底栏后点 ▶（播放）从当前步骤带倒数条继续播放，并在播完后无缝接续第 2/3 步
  aiPrevBtn.click();
  await waitUntil(() => ctx.wsmcAiUi.getPlaybackState().reviewIndex === 3);

  aiLogToggleBtn.click();
  assert.equal(aiLogPanel.hidden, false);
  for (const fn of docListeners.get("pointerdown") || []) fn({ isTrusted: true, target: aiLogPanel });
  for (const fn of docListeners.get("wheel") || []) fn({ isTrusted: true, target: aiLogPanel });

  // 暂停超过单步看门狗总预算(320ms) 仍不超时，也不被打断
  await new Promise((r) => nativeSetTimeout(r, 360));
  assert.equal(ctx.wsmcAiUi.getPlaybackState().paused, true);

  // 鼠标停在底栏上点 ▶：不能瞬间跳回 -1，也不能因底栏悬停被误冻结，应显示 .is-replaying 与倒数进度条
  for (const fn of docListeners.get("pointermove") || []) {
    fn({ isTrusted: true, clientX: 520, clientY: 755 });
  }
  aiPlayPauseBtn.click();
  const pbMid = ctx.wsmcAiUi.getPlaybackState();
  assert.equal(pbMid.reviewIndex, 3);
  assert.equal(pbMid.paused, false);
  assert.equal(pbMid.replaying, true);
  assert.equal(pbMid.hoverPaused, false);
  assert.equal(aiStopBar.classList.contains("is-replaying"), true);
  await waitUntil(() => !aiStepProgress.classList.contains("hidden"));
  assert.ok(String(aiStepProgressFill.style.transform || "").includes("scaleX("));
  assert.notEqual(aiStepProgressFill.style.transform, "scaleX(0)");

  // 移开底栏鼠标，等待回放无缝接续实时步骤完成
  for (const fn of docListeners.get("pointermove") || []) {
    fn({ isTrusted: true, clientX: 10, clientY: 10 });
  }
  const r2 = await run2Promise;
  assert.equal(r2.ok, true);
  assert.equal(r2.completed_steps, 3);
  assert.equal(sortMenuBtn._clicks, clicksBefore + 2);

  hist = ctx.wsmcAiUi.getHistory();
  assert.equal(hist.groups.length, 2);
  assert.equal(hist.groups[0].collapsed, true);
  assert.equal(hist.groups[1].collapsed, false);

  aiLogChangesOnlyBtn.click();
  assert.equal(ctx.wsmcAiUi.getPlaybackState().changesOnly, true);
  const filteredCount = aiLogBody.querySelectorAll(".ai-log-item").length;
  assert.ok(filteredCount > 0 && filteredCount < hist.entries.length);
  aiLogChangesOnlyBtn.click();
  assert.equal(ctx.wsmcAiUi.getPlaybackState().changesOnly, false);

  // 3) 长暂停防超时回执 + 本地剩余纯只读步骤续播
  const countBeforeTail = ctx.wsmcAiUi.getHistory().entries.length;
  const run3Promise = ctx.wsmcAiUi.executeSteps(
    [
      { action: "point", id: "sortMenuBtn", label: "只读第1步", wait_ms: 400 },
      { action: "point", id: "sidebarResizer", label: "只读第2步", wait_ms: 15 },
      { action: "point", id: "treeSearchInput", label: "只读第3步", wait_ms: 15 },
    ],
    { pauseGraceMs: 60 }
  );
  await waitUntil(() => ctx.wsmcAiUi.getHistory().entries.length >= countBeforeTail + 1);
  aiPlayPauseBtn.click();
  const r3 = await run3Promise;
  assert.equal(r3.ok, false);
  assert.equal(r3.paused_by_user, true);
  assert.equal(r3.completed_steps, 1);
  assert.equal(aiStopBar.hidden, false);
  assert.equal(aiStopBar.classList.contains("is-paused"), true);
  assert.equal(aiCursor.hidden, false);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().hasLocalTail, true);

  aiPlayPauseBtn.click();
  await waitUntil(() => ctx.wsmcAiUi.getHistory().entries.length === countBeforeTail + 3 && aiStopBar.classList.contains("is-done"));
  assert.equal(ctx.wsmcAiUi.getPlaybackState().hasLocalTail, false);

  // 本轮已结束后回看旧步骤，点 ▶（播放）应带倒数条从当前步播放到本轮结束，结束后收起倒数条
  for (const fn of eventHandlers) fn("gui-done", { summary: "round2_done" });
  assert.equal(ctx.wsmcAiUi.getPlaybackState().reviewIndex, -1);
  aiSpeedBtn.click();
  aiSpeedOpts["2x"].click();
  aiPrevBtn.click();
  await waitUntil(() => ctx.wsmcAiUi.getPlaybackState().reviewIndex >= 0);
  aiPrevBtn.click();
  const revStartIdx = ctx.wsmcAiUi.getPlaybackState().reviewIndex;
  assert.ok(revStartIdx >= 3);
  aiPlayPauseBtn.click();
  assert.equal(ctx.wsmcAiUi.getPlaybackState().reviewIndex, revStartIdx);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().replaying, true);
  await waitUntil(() => !aiStepProgress.classList.contains("hidden"));
  await waitUntil(() => ctx.wsmcAiUi.getPlaybackState().replaying === false && ctx.wsmcAiUi.getPlaybackState().reviewIndex === -1, 3000);
  assert.equal(aiStepProgress.classList.contains("hidden"), true);
  aiSpeedBtn.click();
  aiSpeedOpts["1x"].click();

  // 4) 跨页与隐藏控件安全回看：虚线残影 + 手动点「切到此页查看」切 Tab 恢复真实高亮
  settingsOverlay.classList.remove("hidden");
  switchSettingsTab("perf");
  const generalEntry = ctx.wsmcAiUi.getHistory().entries[0];
  ctx.wsmcAiUi.previewEntry(generalEntry.id);
  await waitUntil(() => !aiLogReplayNotice.classList.contains("hidden"));
  assert.equal(aiTargetHighlight.classList.contains("is-ghost"), true);
  const swBtn = aiLogReplayNotice.querySelector(".ai-log-switch-btn");
  assert.ok(swBtn);
  swBtn.click();
  await waitUntil(() => aiTargetHighlight.classList.contains("is-ghost") === false && paneGeneral.classList.contains("active"));

  settingsOverlay.classList.add("hidden");
  ctx.wsmcAiUi.previewEntry(generalEntry.id);
  await waitUntil(() => aiTargetHighlight.classList.contains("is-ghost") === true);
  assert.equal(aiLogReplayNotice.querySelector(".ai-log-switch-btn"), null);

  // 5) 标签净化 + 面板序号轻分组渲染校验 + 倍速菜单(0.5x/1x/1.5x/2x) + 召回真关闭 ✕ + 新操作自动复位 + 回看自动唤回底栏
  const snapInfo = ctx.wsmcAiUi.collectSnapshot();
  assert.equal(snapInfo.elements.find((e) => e.id === "newFolderBtn").label, "新建文件夹以归纳快照");
  assert.equal(snapInfo.elements.find((e) => e.id === "snapSortMenuBtn").label, "快照排序");

  assert.ok(aiLogBody.querySelectorAll(".ai-log-ctx-sep").length >= 1);
  assert.ok(aiLogBody.querySelectorAll(".ai-log-change").length >= 1);
  assert.equal(aiLogBody.querySelectorAll(".ai-log-rail").length, 0);
  const logNums = aiLogBody.querySelectorAll(".ai-log-num").map((n) => n.textContent);
  assert.deepEqual(logNums.slice(0, 3), ["1", "2", "3"]);

  assert.equal(aiSpeedBtnLabel.textContent, "1x");
  assert.equal(aiSpeedMenu.hidden, true);
  for (const sp of ["0.5x", "1.5x", "2x", "1x"]) {
    aiSpeedBtn.click();
    assert.equal(aiSpeedMenu.hidden, false);
    assert.equal(aiSpeedBtn.classList.contains("is-open"), true);
    aiSpeedOpts[sp].click();
    assert.equal(aiSpeedMenu.hidden, true);
    assert.equal(aiSpeedBtnLabel.textContent, sp);
    assert.equal(ctx.wsmcAiUi.getPlaybackState().speedKey, sp);
  }
  aiSpeedBtn.click();
  assert.equal(aiSpeedMenu.hidden, false);
  for (const fn of docListeners.get("pointerdown") || []) fn({ isTrusted: true, target: sortMenuBtn });
  assert.equal(aiSpeedMenu.hidden, true);

  // 关闭底栏显露召回胶囊，点 ✕ 真实关闭后不删除历史记录
  aiCloseBtn.click();
  assert.equal(aiLogRecallBtn.hidden, false);
  const countBeforeDismiss = ctx.wsmcAiUi.getHistory().entries.length;
  aiLogRecallDismissBtn.click();
  assert.equal(aiLogRecallBtn.hidden, true);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().recallDismissed, true);
  assert.equal(ctx.wsmcAiUi.getHistory().entries.length, countBeforeDismiss);

  // 新一轮操作到来时 recallDismissed 自动复位（且检查 DOM ID 与前导符号清洗）；再关闭底栏召回恢复可见
  await ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "snapSortMenuBtn", label: "快照排序：调整左侧快照列表的排列顺序", wait_ms: 10 },
    { action: "point", id: "newFolderBtn", label: "新建文件夹以归纳快照：在左侧创建分组", wait_ms: 10 },
  ]);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().recallDismissed, false);
  for (const fn of eventHandlers) fn("gui-done", { summary: "new_round" });
  const targetTitles = aiLogBody.querySelectorAll(".ai-log-target").map((el) => el.textContent);
  assert.ok(targetTitles.includes("快照排序"));
  assert.ok(targetTitles.includes("新建文件夹以归纳快照"));
  assert.equal(targetTitles.includes("New folder"), false);
  assert.equal(targetTitles.includes("snapSortMenuBtn"), false);
  aiCloseBtn.click();
  assert.equal(aiStopBar.hidden, true);
  assert.equal(aiLogRecallBtn.hidden, false);

  // 召回态下打开日志并点条目回看：自动唤回底栏并隐藏召回胶囊
  aiLogRecallOpenBtn.click();
  assert.equal(aiLogPanel.hidden, false);
  ctx.wsmcAiUi.previewEntry(generalEntry.id);
  assert.equal(aiStopBar.hidden, false);
  assert.equal(aiLogRecallBtn.hidden, true);

  // 清空记录后关闭底栏：无历史时不显示召回胶囊
  aiLogClearBtn.click();
  assert.equal(ctx.wsmcAiUi.getHistory().entries.length, 0);
  aiCloseBtn.click();
  assert.equal(aiLogRecallBtn.hidden, true);

  for (const fn of eventHandlers) fn("gui-done", { summary: "all_ok" });
  console.log("AI_PLAYBACK_LOG_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_PLAYBACK_LOG_OK" in proc.stdout


def test_gui_normalize_right_click_and_range_and_frontend_context_menus(tmp_path):
    """验证 right_click / range 归一化、树右键菜单与分组右键菜单派发、模态下菜单放行与 #pathPickerDialog 作用域护栏。"""
    from backend.service import create_backend_service

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_rc.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    norm_steps, err = svc._normalize_gui_steps(
        {
            "steps": [
                {"action": "right_click", "path": "Users\\Alice\\Cache"},
                {"action": "right-click", "id": "snapFolder1"},
                {"action": "contextmenu", "ref": "e3"},
                {"action": "click", "path": "Users\\Alice\\Temp", "select": True, "range": True},
            ]
        }
    )
    assert err is None
    assert [s["action"] for s in norm_steps] == ["right_click", "right_click", "right_click", "click"]
    assert norm_steps[3]["select"] is True
    assert norm_steps[3]["range"] is True

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not installed")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const aiSrc = fs.readFileSync(path.join(root, "web_shared/js/ai_collab.js"), "utf8");
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");

function mkClassList(initial = []) {
  const s = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => s.add(x)),
    remove: (...c) => c.forEach((x) => s.delete(x)),
    toggle: (x, f) => {
      if (f === undefined) { if (s.has(x)) s.delete(x); else s.add(x); }
      else if (f) s.add(x); else s.delete(x);
    },
    contains: (x) => s.has(x),
  };
}

function mkEl({ id = "", tag = "DIV", type = "", text = "", classes = [], rect = null, hidden = false } = {}) {
  const attrs = {};
  const listeners = new Map();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    type,
    innerText: text,
    textContent: text,
    value: "",
    disabled: false,
    hidden,
    open: false,
    dataset: {},
    style: { setProperty: () => {} },
    classList: mkClassList(classes),
    children: [],
    parentElement: null,
    appendChild(ch) {
      this.children.push(ch);
      ch.parentElement = this;
      return ch;
    },
    removeChild(ch) {
      const idx = this.children.indexOf(ch);
      if (idx >= 0) this.children.splice(idx, 1);
      return ch;
    },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] ?? ""; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    removeAttribute(k) { delete attrs[k]; },
    closest(sel) {
      let cur = el;
      const parts = String(sel).split(",").map((s) => s.trim());
      while (cur) {
        for (const p of parts) {
          if (p.startsWith("#") && cur.id === p.slice(1)) return cur;
          if (p.startsWith(".") && cur.classList.contains(p.slice(1))) return cur;
          if (p === "[hidden]" && cur.hidden) return cur;
          if (p === "dialog" && cur.tagName === "DIALOG") return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector: () => null,
    querySelectorAll: () => [],
    getBoundingClientRect: () => rect || { top: 40, left: 40, right: 180, bottom: 68, width: 140, height: 28 },
    scrollIntoView: () => {},
    focus: () => {},
    showPopover: () => {},
    hidePopover: () => {},
    contains(other) {
      let cur = other;
      while (cur) {
        if (cur === el) return true;
        cur = cur.parentElement;
      }
      return false;
    },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    removeEventListener(ev, fn) {
      if (!listeners.has(ev)) return;
      listeners.set(ev, listeners.get(ev).filter((f) => f !== fn));
    },
    click() {
      for (const fn of listeners.get("click") || []) fn({ target: el, preventDefault() {}, stopPropagation() {} });
      if (typeof el.onclick === "function") el.onclick({ target: el, preventDefault() {}, stopPropagation() {} });
    },
    // 模拟浏览器行为：dispatchEvent 同时触发 addEventListener 与 inline on<type>
    dispatchEvent(ev) {
      const evObj = Object.assign({ target: el, preventDefault() {}, stopPropagation() {} }, ev);
      for (const fn of listeners.get(evObj.type) || []) fn(evObj);
      const inlineHandler = el["on" + evObj.type];
      if (typeof inlineHandler === "function") inlineHandler(evObj);
      return true;
    },
  };
  return el;
}

const allElements = [];
const reg = (el) => { allElements.push(el); return el; };

const ctxMenu = reg(mkEl({ id: "ctxMenu", tag: "DIV", classes: ["ctx-menu", "hidden"] }));
const ctxAddPendingItem = reg(mkEl({ id: "ctxAddPending", tag: "DIV", classes: ["ctx-item", "ctx-skipped-hide"], text: "加入待删除列表" }));
const ctxLocateItem = reg(mkEl({ id: "ctxLocate", tag: "DIV", classes: ["ctx-item"], text: "定位到目录" }));
ctxMenu.appendChild(ctxAddPendingItem);
ctxMenu.appendChild(ctxLocateItem);
ctxMenu.querySelectorAll = () => [ctxAddPendingItem, ctxLocateItem];

const folderCtxMenu = reg(mkEl({ id: "folderCtxMenu", tag: "DIV", classes: ["ctx-menu", "hidden"] }));
const folderRenameItem = reg(mkEl({ id: "folderRename", tag: "DIV", classes: ["ctx-item"], text: "重命名文件夹" }));
folderCtxMenu.appendChild(folderRenameItem);
folderCtxMenu.querySelectorAll = () => [folderRenameItem];

const treeWrap = reg(mkEl({ id: "treeWrap", tag: "DIV" }));
const treeEl = reg(mkEl({ id: "tree", tag: "DIV" }));
treeWrap.appendChild(treeEl);
const rowA = reg(mkEl({ id: "rowA", tag: "DIV", classes: ["node", "dir"], text: "Cache" }));
rowA.dataset.path = "Users\\Alice\\Cache";
const rowB = reg(mkEl({ id: "rowB", tag: "DIV", classes: ["node", "file"], text: "Temp.log" }));
rowB.dataset.path = "Users\\Alice\\Temp.log";
treeEl.appendChild(rowA);
treeEl.appendChild(rowB);
treeEl.querySelectorAll = () => [rowA, rowB];

let ctxOpenedFor = null;
let ctxActions = [];
let folderMenuCount = 0;
rowA.oncontextmenu = (ev) => {
  assert.equal(ev.button, 2);
  ctxOpenedFor = rowA.dataset.path;
  ctxAddPendingItem.classList.remove("ctx-skipped-hide");
  ctxMenu.classList.remove("hidden");
};
ctxAddPendingItem.addEventListener("click", () => {
  ctxActions.push("add-pending");
  ctxMenu.classList.add("hidden");
});
ctxLocateItem.addEventListener("click", () => {
  ctxActions.push("locate");
  ctxMenu.classList.add("hidden");
});

const snapFolderHead = reg(mkEl({ id: "snapFolderHead1", tag: "DIV", classes: ["snap-folder-head"], text: "常用快照" }));
snapFolderHead.addEventListener("contextmenu", (ev) => {
  assert.equal(ev.button, 2);
  folderMenuCount += 1;
  folderCtxMenu.classList.remove("hidden");
});

const skippedOverlay = reg(mkEl({ id: "skippedOverlay", tag: "DIV", classes: ["overlay", "hidden"] }));
const skippedTitle = reg(mkEl({ tag: "H2", text: "已跳过项目" }));
const skippedRow = reg(mkEl({ id: "skippedRow1", tag: "DIV", classes: ["node"], text: "System Volume Information" }));
skippedRow.dataset.path = "System Volume Information";
skippedRow.oncontextmenu = () => {
  ctxOpenedFor = skippedRow.dataset.path;
  ctxAddPendingItem.classList.add("ctx-skipped-hide");
  ctxMenu.classList.remove("hidden");
};
skippedOverlay.appendChild(skippedTitle);
skippedOverlay.appendChild(skippedRow);
skippedOverlay.querySelectorAll = () => [skippedRow];
skippedOverlay.querySelector = () => skippedTitle;

const pathPickerDialog = reg(mkEl({ id: "pathPickerDialog", tag: "DIALOG", classes: ["path-picker-dialog"] }));
const ppTitle = reg(mkEl({ id: "pathPickerTitle", tag: "H1", classes: ["pp-title"], text: "选择文件夹" }));
const ppInput = reg(mkEl({ id: "pathPickerPathInput", tag: "INPUT", type: "text" }));
ppInput.value = "F:\\个人项目\\WhoShitsonMyC";
const ppSortNameBtn = reg(mkEl({ id: "pathPickerSortNameBtn", tag: "BUTTON", classes: ["pp-col-name", "pp-sort-btn"], text: "名称" }));
ppSortNameBtn.setAttribute("aria-sort", "none");
const ppSortTimeBtn = reg(mkEl({ id: "pathPickerSortTimeBtn", tag: "BUTTON", classes: ["pp-col-time", "pp-sort-btn", "is-active"], text: "修改时间" }));
ppSortTimeBtn.setAttribute("aria-sort", "descending");
const ppSelection = reg(mkEl({ id: "pathPickerSelection", tag: "SPAN", classes: ["pp-selection"], text: "将选择：F:\\个人项目\\WhoShitsonMyC" }));
const ppError = reg(mkEl({ id: "pathPickerError", tag: "DIV", classes: ["pp-error"], text: "测试提示：目录不可写" }));
const ppRowExpanded = reg(mkEl({ tag: "BUTTON", classes: ["pp-row", "is-dir", "is-expanded"], text: "个人项目" }));
ppRowExpanded.dataset = { path: "F:\\个人项目", isDir: "1", depth: "1" };
ppRowExpanded.setAttribute("aria-expanded", "true");
ppRowExpanded.setAttribute("aria-selected", "true");
const ppRowLeaf = reg(mkEl({ tag: "BUTTON", classes: ["pp-row", "is-dir", "is-leaf-snap"], text: "WhoShitsonMyC" }));
ppRowLeaf.dataset = { path: "F:\\个人项目\\WhoShitsonMyC", isDir: "1", depth: "2" };
const ppMetaNotice = reg(mkEl({ tag: "DIV", classes: ["pp-row-meta-line"], text: "无子文件夹" }));
const ppList = reg(mkEl({ id: "pathPickerList", tag: "DIV", classes: ["pp-list"] }));
ppList.appendChild(ppRowExpanded);
ppList.appendChild(ppRowLeaf);
ppList.appendChild(ppMetaNotice);
ppList.querySelectorAll = (sel) => (String(sel).includes("pp-row-meta-line") ? [ppMetaNotice] : []);
const ppNativeBtn = reg(mkEl({ id: "pathPickerNativeBtn", tag: "BUTTON", classes: ["pp-native-btn"], text: "系统对话框" }));
const ppOkBtn = reg(mkEl({ id: "pathPickerOkBtn", tag: "BUTTON", text: "选择此目录" }));
pathPickerDialog.appendChild(ppTitle);
pathPickerDialog.appendChild(ppInput);
pathPickerDialog.appendChild(ppSortNameBtn);
pathPickerDialog.appendChild(ppSortTimeBtn);
pathPickerDialog.appendChild(ppList);
pathPickerDialog.appendChild(ppSelection);
pathPickerDialog.appendChild(ppError);
pathPickerDialog.appendChild(ppNativeBtn);
pathPickerDialog.appendChild(ppOkBtn);
pathPickerDialog.querySelectorAll = () => [ppInput, ppSortNameBtn, ppSortTimeBtn, ppRowExpanded, ppRowLeaf, ppNativeBtn, ppOkBtn];
pathPickerDialog.querySelector = () => ppTitle;

// 最小 AI UI 容器占位
for (const aid of [
  "aiStopBar", "aiStopTitle", "aiStopText", "aiStopStepBadge", "aiStopProgress", "aiStopProgressFill",
  "aiPrevStepBtn", "aiPauseResumeBtn", "aiNextStepBtn", "aiSpeedBtn", "aiSpeedBtnLabel", "aiSpeedMenu",
  "aiStopBtn", "aiResumeBtn", "aiCloseBtn", "aiLogPanel", "aiLogPanelTitle", "aiLogChangesOnlyBtn",
  "aiLogClearBtn", "aiLogCloseBtn", "aiLogReplayNotice", "aiLogBody", "aiLogRecallBtn", "aiLogRecallLabel",
  "aiLogRecallCount", "aiLogRecallOpenBtn", "aiLogRecallDismissBtn", "aiCursorLayer", "aiTargetHighlight",
  "aiCursor", "aiCursorLabel", "aiCursorMeta",
]) {
  reg(mkEl({ id: aid, tag: "DIV", hidden: true }));
}

const byId = new Map(allElements.map((e) => [e.id, e]));
const doc = {
  getElementById: (id) => byId.get(id) || null,
  querySelector: (sel) => (sel === "#tree" ? treeEl : null),
  querySelectorAll: (sel) => {
    if (String(sel).includes("dialog[open]")) {
      return allElements.filter((e) => (e.tagName === "DIALOG" && e.open) || (e.classList.contains("overlay") && !e.classList.contains("hidden")));
    }
    if (String(sel).includes("rd-cselect-menu")) {
      return allElements.filter((e) => e.classList.contains("rd-cselect-menu") && !e.classList.contains("hidden"));
    }
    return allElements;
  },
  addEventListener: () => {},
  removeEventListener: () => {},
  createElement: (tag) => mkEl({ tag }),
  body: mkEl({ tag: "BODY" }),
  documentElement: { getAttribute: () => "light" },
};

const selectionCalls = [];
const longTimers = new Map();
let longSeq = 0;
const fakeSetTimeout = (fn, dur, ...args) => {
  if (Number(dur) >= 8000) {
    const tid = ++longSeq;
    longTimers.set(tid, true);
    return tid;
  }
  return setTimeout(fn, dur, ...args);
};
const fakeClearTimeout = (tid) => {
  if (longTimers.has(tid)) {
    longTimers.delete(tid);
    return;
  }
  return clearTimeout(tid);
};

const ctx = {
  innerWidth: 1280,
  innerHeight: 800,
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1", overflowY: "visible" }),
  addEventListener: () => {},
  removeEventListener: () => {},
  document: doc,
  localStorage: { getItem: () => "zh", setItem: () => {} },
  navigator: { language: "zh-CN" },
  MouseEvent: function MouseEvent(type, init) { return Object.assign({ type }, init); },
  Event: function Event(type, init) { return Object.assign({ type }, init); },
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  setInterval,
  clearInterval,
  requestAnimationFrame: (fn) => fakeSetTimeout(fn, 0),
  cancelAnimationFrame: (id) => fakeClearTimeout(id),
  performance: { now: () => Date.now() },
  console,
  LANG: "zh",
  state: {
    treeSelected: {},
    _openPaths: {},
    _pathNodeMap: {
      "users\\alice\\cache": { path: "Users\\Alice\\Cache", name: "Cache", isDir: true, delta: 2048 },
      "users\\alice\\temp.log": { path: "Users\\Alice\\Temp.log", name: "Temp.log", isDir: false, delta: 512 },
    },
    api: {
      gui_reply: async () => ({ ok: true }),
      gui_event: async () => ({ ok: true }),
    },
  },
  _pending: { items: [], permanent: false, executing: false },
  toggleTreeSelection: (node, opts) => { selectionCalls.push({ path: node.path, opts }); },
  addCompareNodeToPending: () => {},
  waitForChildrenLoaded: async () => {},
  subscribeBackendEvents: () => () => {},
  isToolOpen: () => false,
  currentTreeSort: () => "delta-desc",
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);

vm.runInContext(i18nSrc, ctx);
vm.runInContext(aiSrc, ctx);

(async () => {
  // 1) 右键树节点唤起 #ctxMenu，验证 context.context_menu 及点击菜单项
  const r1 = await ctx.wsmcAiUi.executeSteps([
    { action: "right_click", path: "Users\\Alice\\Cache", wait_ms: 10 },
  ]);
  assert.equal(r1.ok, true);
  assert.equal(ctxOpenedFor, "Users\\Alice\\Cache");
  const snap1 = ctx.wsmcAiUi.collectSnapshot();
  assert.deepEqual(snap1.context.context_menu, { id: "ctxMenu" });
  const addRef = snap1.elements.find((e) => e.id === "ctxAddPending");
  assert.ok(addRef);
  assert.equal(addRef.role, "menuitem");

  const rClickItem = await ctx.wsmcAiUi.executeSteps([
    { action: "click", ref: addRef.ref, wait_ms: 10 },
  ]);
  assert.equal(rClickItem.ok, true);
  assert.deepEqual(ctxActions, ["add-pending"]);

  // 2) #skippedOverlay 模态开启时，右键其中条目唤起 #ctxMenu：隐藏项 .ctx-skipped-hide 应被剔除，但可见项 #ctxLocate 允许被点击（不被 blocked_by_modal 拦截）
  skippedOverlay.classList.remove("hidden");
  const r2 = await ctx.wsmcAiUi.executeSteps([
    { action: "right_click", id: "skippedRow1", wait_ms: 10 },
  ]);
  assert.equal(r2.ok, true);
  const snap2 = ctx.wsmcAiUi.collectSnapshot();
  assert.equal(snap2.context.active_modal.id, "skippedOverlay");
  assert.equal(snap2.context.context_menu.id, "ctxMenu");
  assert.equal(snap2.elements.find((e) => e.id === "ctxAddPending"), undefined);
  const locRef = snap2.elements.find((e) => e.id === "ctxLocate");
  assert.ok(locRef);
  const rLoc = await ctx.wsmcAiUi.executeSteps([{ action: "click", ref: locRef.ref, wait_ms: 10 }]);
  assert.equal(rLoc.ok, true);
  assert.deepEqual(ctxActions, ["add-pending", "locate"]);
  skippedOverlay.classList.add("hidden");

  // 3) 对快照分组头 .snap-folder-head 执行 right_click 唤起 #folderCtxMenu
  const r3 = await ctx.wsmcAiUi.executeSteps([{ action: "right_click", id: "snapFolderHead1", wait_ms: 10 }]);
  assert.equal(r3.ok, true);
  assert.equal(folderMenuCount, 1);
  assert.deepEqual(ctx.wsmcAiUi.collectSnapshot().context.context_menu, { id: "folderCtxMenu" });
  folderCtxMenu.classList.add("hidden");

  // 4) click + select + range: true 正确透传 { range: true } 到 toggleTreeSelection
  const r4 = await ctx.wsmcAiUi.executeSteps([
    { action: "click", path: "Users\\Alice\\Temp.log", select: true, range: true, wait_ms: 10 },
  ]);
  assert.equal(r4.ok, true);
  assert.deepEqual(selectionCalls[0], { path: "Users\\Alice\\Temp.log", opts: { range: true } });

  // 5) #pathPickerDialog 打开时，弹窗隔离作用域、#pathPickerNativeBtn 触发 requires_user_confirm 护栏，且透出结构化状态
  pathPickerDialog.open = true;
  const snapModal = ctx.wsmcAiUi.collectSnapshot();
  assert.deepEqual(snapModal.context.active_modal, { id: "pathPickerDialog", title: "选择文件夹" });
  assert.deepEqual(snapModal.context.path_picker, {
    path_input: "F:\\个人项目\\WhoShitsonMyC",
    selection: "将选择：F:\\个人项目\\WhoShitsonMyC",
    error: "测试提示：目录不可写",
    sort: "mtime:descending",
    notices: ["无子文件夹"],
  });
  assert.equal(snapModal.elements.find((e) => e.id === "rowA"), undefined);
  const expRowMeta = snapModal.elements.find((e) => e.path === "F:\\个人项目");
  assert.equal(expRowMeta.role, "directory-item");
  assert.equal(expRowMeta.depth, 1);
  assert.equal(expRowMeta.expanded, true);
  assert.equal(expRowMeta.selected, true);
  const leafRowMeta = snapModal.elements.find((e) => e.path === "F:\\个人项目\\WhoShitsonMyC");
  assert.equal(leafRowMeta.depth, 2);
  assert.equal(leafRowMeta.leaf, true);
  assert.equal(leafRowMeta.expanded, undefined);
  const sortTimeMeta = snapModal.elements.find((e) => e.id === "pathPickerSortTimeBtn");
  assert.equal(sortTimeMeta.sort, "descending");
  const nativeMeta = snapModal.elements.find((e) => e.id === "pathPickerNativeBtn");
  assert.ok(nativeMeta && nativeMeta.protected_confirm === true);

  const rOut = await ctx.wsmcAiUi.executeSteps([{ action: "click", id: "rowA", wait_ms: 10 }]);
  assert.equal(rOut.ok, false);
  assert.equal(rOut.results[0].error, "blocked_by_modal");

  const rNative = await ctx.wsmcAiUi.executeSteps([{ action: "click", id: "pathPickerNativeBtn", wait_ms: 10 }]);
  assert.equal(rNative.results[0].requires_user_confirm, true);

  pathPickerDialog.open = false;
  const snapClosed = ctx.wsmcAiUi.collectSnapshot();
  assert.equal(snapClosed.context.path_picker, undefined);

  console.log("AI_RIGHT_CLICK_PATH_PICKER_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_RIGHT_CLICK_PATH_PICKER_OK" in proc.stdout


def test_ai_gui_allow_danger_guard_and_permanent_locks():
    """ai_gui_allow_danger 关闭时拦业务高危按钮，开启后仅放行业务高危按钮，安全开关与系统文件框永远锁定。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not installed")

    html_src = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    settings_src = (REPO_ROOT / "web" / "js" / "settings.js").read_text(encoding="utf-8")
    scan_src = (REPO_ROOT / "web" / "js" / "scan.js").read_text(encoding="utf-8")
    assert 'id="aiGuiAllowDangerChk"' in html_src
    assert "ai_gui_allow_danger" in settings_src
    assert '"ai_gui_allow_danger"' in scan_src

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const aiSrc = fs.readFileSync(path.join(root, "web_shared/js/ai_collab.js"), "utf8");
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");
const scanSrc = fs.readFileSync(path.join(root, "web/js/scan.js"), "utf8");

function mkClassList(initial = []) {
  const s = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => s.add(x)),
    remove: (...c) => c.forEach((x) => s.delete(x)),
    toggle: (x, f) => {
      if (f === undefined) { if (s.has(x)) s.delete(x); else s.add(x); }
      else if (f) s.add(x); else s.delete(x);
    },
    contains: (x) => s.has(x),
  };
}

const byId = new Map();
const allEls = [];

function mkEl({ id = "", tag = "BUTTON", type = "", text = "", classes = [], rect = null, hidden = false, checked = false } = {}) {
  const attrs = {};
  const listeners = new Map();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    type,
    innerText: text,
    textContent: text,
    value: "",
    checked,
    disabled: false,
    hidden,
    open: false,
    dataset: {},
    style: { setProperty: () => {} },
    classList: mkClassList(classes),
    children: [],
    parentElement: null,
    _clicks: 0,
    appendChild(ch) {
      this.children.push(ch);
      ch.parentElement = this;
      return ch;
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] ?? "",
    hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
    closest(sel) {
      let cur = this;
      const parts = String(sel).split(",").map((s) => s.trim());
      while (cur) {
        for (const p of parts) {
          if (p.startsWith("#") && cur.id === p.slice(1)) return cur;
          if (p.startsWith(".") && cur.classList.contains(p.slice(1))) return cur;
          if (p === "[hidden]" && cur.hidden) return cur;
          if (p === "dialog" && cur.tagName === "DIALOG") return cur;
          if (/^[a-z]+$/i.test(p) && String(cur.tagName || "").toUpperCase() === p.toUpperCase()) return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelectorAll(sel) {
      const tags = new Set(String(sel).split(",").map((s) => s.trim().toUpperCase()).filter(Boolean));
      const out = [];
      const walk = (n) => {
        for (const ch of n.children || []) {
          if (tags.has(ch.tagName)) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
    querySelector: () => null,
    getBoundingClientRect: () => rect || { top: 100, left: 100, right: 240, bottom: 132, width: 140, height: 32 },
    scrollIntoView: () => {},
    focus: () => {},
    click() {
      this._clicks += 1;
      for (const fn of listeners.get("click") || []) {
        fn({ target: this, preventDefault: () => {}, stopPropagation: () => {} });
      }
    },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    removeEventListener(ev, fn) {
      if (!listeners.has(ev)) return;
      listeners.set(ev, listeners.get(ev).filter((f) => f !== fn));
    },
    dispatchEvent(ev) {
      for (const fn of listeners.get(ev.type) || []) fn(ev);
    },
  };
  allEls.push(el);
  if (id) byId.set(id, el);
  return el;
}

const pendingExecuteBtn = mkEl({ id: "pendingExecuteBtn", classes: ["btn-danger"], text: "执行删除" });
const pendingExecSpan = mkEl({ tag: "SPAN", text: "执行" });
pendingExecuteBtn.appendChild(pendingExecSpan);
const queueStartBtn = mkEl({ id: "queueStartBtn", classes: ["btn-primary"], text: "开始迁移" });

const settingsOverlay = mkEl({ id: "settingsOverlay", tag: "DIV", classes: ["overlay", "hidden"] });
const cliAutoApproveDangerChk = mkEl({ id: "cliAutoApproveDangerChk", tag: "INPUT", type: "checkbox", checked: false });
const cliAutoApproveLbl = mkEl({ tag: "LABEL", text: "允许 CLI 免确认执行高危操作" });
cliAutoApproveLbl.setAttribute("for", "cliAutoApproveDangerChk");
const aiGuiAllowDangerChk = mkEl({ id: "aiGuiAllowDangerChk", tag: "INPUT", type: "checkbox", checked: false });
const aiGuiAllowLbl = mkEl({ tag: "LABEL", text: "允许 AI 操控界面执行危险操作" });
aiGuiAllowLbl.setAttribute("for", "aiGuiAllowDangerChk");
const aiGuiAllowLblSpan = mkEl({ tag: "SPAN", text: "允许 AI" });
aiGuiAllowLbl.appendChild(aiGuiAllowLblSpan);
const safetyRiskPromptChk = mkEl({ id: "safetyRiskPromptChk", tag: "INPUT", type: "checkbox", checked: true });
const safetyRiskLbl = mkEl({ tag: "LABEL", text: "风险提醒" });
safetyRiskLbl.setAttribute("for", "safetyRiskPromptChk");
settingsOverlay.appendChild(cliAutoApproveDangerChk);
settingsOverlay.appendChild(cliAutoApproveLbl);
settingsOverlay.appendChild(aiGuiAllowDangerChk);
settingsOverlay.appendChild(aiGuiAllowLbl);
settingsOverlay.appendChild(safetyRiskPromptChk);
settingsOverlay.appendChild(safetyRiskLbl);
settingsOverlay.querySelectorAll = () => [cliAutoApproveDangerChk, aiGuiAllowDangerChk, safetyRiskPromptChk];

const confirmOverlay = mkEl({ id: "confirmOverlay", tag: "DIV", classes: ["overlay", "hidden"] });
const confirmOkBtn = mkEl({ id: "confirmOkBtn", classes: ["btn-danger"], text: "确认执行" });
confirmOverlay.appendChild(confirmOkBtn);
confirmOverlay.querySelectorAll = () => [confirmOkBtn];

const safetyRiskDialog = mkEl({ id: "safetyRiskDialog", tag: "DIALOG" });
const safetyRiskAcceptBtn = mkEl({ id: "safetyRiskAcceptBtn", classes: ["btn-primary"], text: "我知道了" });
const safetyRiskRejectBtn = mkEl({ id: "safetyRiskRejectBtn", text: "拒绝" });
const safetyRiskDontRemindChk = mkEl({ id: "safetyRiskDontRemindChk", tag: "INPUT", type: "checkbox", checked: false });
const safetyRiskDontRemindLbl = mkEl({ tag: "LABEL", text: "下次不再提醒" });
safetyRiskDontRemindLbl.setAttribute("for", "safetyRiskDontRemindChk");
safetyRiskDontRemindLbl.appendChild(safetyRiskDontRemindChk);
safetyRiskDialog.appendChild(safetyRiskAcceptBtn);
safetyRiskDialog.appendChild(safetyRiskRejectBtn);
safetyRiskDialog.appendChild(safetyRiskDontRemindLbl);
safetyRiskDialog.querySelectorAll = () => [safetyRiskAcceptBtn, safetyRiskRejectBtn, safetyRiskDontRemindChk];

const pathPickerDialog = mkEl({ id: "pathPickerDialog", tag: "DIALOG" });
const pathPickerNativeBtn = mkEl({ id: "pathPickerNativeBtn", text: "系统对话框" });
pathPickerDialog.appendChild(pathPickerNativeBtn);
pathPickerDialog.querySelectorAll = () => [pathPickerNativeBtn];

for (const aid of [
  "aiStopBar", "aiStopResizeLeft", "aiStopResizeRight", "aiStopTitle", "aiStopText",
  "aiStopBtn", "aiResumeBtn", "aiCloseBtn", "aiCursorLayer", "aiTargetHighlight",
  "aiCursor", "aiCursorBubble", "aiCursorLabel", "aiCursorRipple"
]) {
  mkEl({ id: aid, tag: "DIV", hidden: true });
}

const pyListeners = [];
const doc = {
  getElementById: (id) => byId.get(id) || null,
  querySelectorAll: (sel) => {
    if (String(sel).includes("dialog[open]")) {
      return allEls.filter((e) => (e.tagName === "DIALOG" && e.open) || (e.classList.contains("overlay") && !e.classList.contains("hidden")));
    }
    return allEls;
  },
  querySelector: (sel) => {
    const m = String(sel || "").match(/^label\[for=['"]([^'"]+)['"]\]$/i);
    if (m) return allEls.find((e) => e.tagName === "LABEL" && e.getAttribute("for") === m[1]) || null;
    if (sel === "#aiGuiAllowLabelSpan") return aiGuiAllowLblSpan;
    if (sel === "#pendingExecSpan") return pendingExecSpan;
    if (sel === "#safetyDontRemindLbl") return safetyRiskDontRemindLbl;
    return null;
  },
  addEventListener: () => {},
  removeEventListener: () => {},
  createElement: (tag) => mkEl({ tag }),
  hasFocus: () => true,
  body: mkEl({ tag: "BODY" }),
  documentElement: { getAttribute: () => "light", addEventListener: () => {} },
};

const ctx = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise, JSON,
  setTimeout: (fn, ms, ...a) => {
    const t = setTimeout(fn, ms, ...a);
    if (Number(ms) >= 5000 && t && typeof t.unref === "function") t.unref();
    return t;
  },
  clearTimeout,
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  document: doc,
  Event: class { constructor(t) { this.type = t; } },
  wsmcEvents: { on: (fn) => pyListeners.push(fn) },
  api: { gui_control_reply: async () => ({ ok: true }) },
};
ctx.window = ctx;
ctx.globalThis = ctx;

// 在真浏览器中 const state 不挂到 window 上，这里用顶层词法声明模拟验证！
vm.createContext(ctx);
vm.runInContext("let state = { _settings: { ai_gui_allow_danger: false }, api: null };", ctx);
vm.runInContext(i18nSrc, ctx);
vm.runInContext("state.api = api;", ctx);
vm.runInContext(scanSrc, ctx);
vm.runInContext(aiSrc, ctx);

(async () => {
  // 1) 默认关闭：业务高危按钮及其子 span 均被拦截且标注 protected_confirm
  const snapOff = ctx.wsmcAiUi.collectSnapshot();
  assert.equal(snapOff.context.ai_gui_allow_danger, false);
  const pendMetaOff = snapOff.elements.find((e) => e.id === "pendingExecuteBtn");
  assert.equal(pendMetaOff.protected_confirm, true);

  const resOff = await ctx.wsmcAiUi.executeSteps([{ action: "click", selector: "#pendingExecSpan", wait_ms: 5 }]);
  assert.equal(resOff.results[0].requires_user_confirm, true);
  assert.equal(pendingExecuteBtn._clicks, 0);

  // 2) 通过 scan.js 真实处理 settings-applied 事件开启 ai_gui_allow_danger 后：业务高危按钮及子元素放行
  for (const fn of pyListeners) fn("settings-applied", { ok: true, ai_gui_allow_danger: true });
  const snapOn = ctx.wsmcAiUi.collectSnapshot();
  assert.equal(snapOn.context.ai_gui_allow_danger, true);
  const pendMetaOn = snapOn.elements.find((e) => e.id === "pendingExecuteBtn");
  assert.equal(pendMetaOn.protected_confirm, undefined);

  const resPend = await ctx.wsmcAiUi.executeSteps([
    { action: "click", id: "pendingExecuteBtn", wait_ms: 5 },
    { action: "click", id: "queueStartBtn", wait_ms: 5 },
  ]);
  assert.equal(resPend.ok, true);
  assert.equal(resPend.completed_steps, 2);
  assert.equal(pendingExecuteBtn._clicks, 1);
  assert.equal(queueStartBtn._clicks, 1);

  confirmOverlay.classList.remove("hidden");
  const resConf = await ctx.wsmcAiUi.executeSteps([{ action: "click", id: "confirmOkBtn", wait_ms: 5 }]);
  assert.equal(resConf.ok, true);
  assert.equal(resConf.results[0].requires_user_confirm, undefined);
  assert.equal(confirmOkBtn._clicks, 1);
  confirmOverlay.classList.add("hidden");

  // 3) 即使已开启 ai_gui_allow_danger，安全开关本身及其 <label>/子元素、风险弹窗、系统文件框永远锁定
  settingsOverlay.classList.remove("hidden");
  for (const id of ["aiGuiAllowDangerChk", "cliAutoApproveDangerChk", "safetyRiskPromptChk"]) {
    const r = await ctx.wsmcAiUi.executeSteps([{ action: "input", id, text: id === "safetyRiskPromptChk" ? "false" : "true", wait_ms: 5 }]);
    assert.equal(r.results[0].requires_user_confirm, true, `${id} must stay protected`);
    const rl = await ctx.wsmcAiUi.executeSteps([{ action: "click", selector: `label[for='${id}']`, wait_ms: 5 }]);
    assert.equal(rl.results[0].requires_user_confirm, true, `label[for=${id}] must stay protected`);
  }
  const rLblSpan = await ctx.wsmcAiUi.executeSteps([{ action: "click", selector: "#aiGuiAllowLabelSpan", wait_ms: 5 }]);
  assert.equal(rLblSpan.results[0].requires_user_confirm, true);
  assert.equal(aiGuiAllowDangerChk.checked, false);
  assert.equal(cliAutoApproveDangerChk.checked, false);
  assert.equal(safetyRiskPromptChk.checked, true);
  settingsOverlay.classList.add("hidden");

  safetyRiskDialog.open = true;
  for (const step of [
    { action: "click", id: "safetyRiskAcceptBtn", wait_ms: 5 },
    { action: "click", id: "safetyRiskRejectBtn", wait_ms: 5 },
    { action: "click", selector: "#safetyDontRemindLbl", wait_ms: 5 },
  ]) {
    const rRisk = await ctx.wsmcAiUi.executeSteps([step]);
    assert.equal(rRisk.results[0].requires_user_confirm, true);
  }
  assert.equal(safetyRiskAcceptBtn._clicks, 0);
  assert.equal(safetyRiskRejectBtn._clicks, 0);
  safetyRiskDialog.open = false;

  pathPickerDialog.open = true;
  const rNative = await ctx.wsmcAiUi.executeSteps([{ action: "click", id: "pathPickerNativeBtn", wait_ms: 5 }]);
  assert.equal(rNative.results[0].requires_user_confirm, true);
  assert.equal(pathPickerNativeBtn._clicks, 0);
  pathPickerDialog.open = false;

  // 4) 收到 settings-applied 降权关闭后立即恢复拦截
  for (const fn of pyListeners) fn("settings-applied", { ok: true, ai_gui_allow_danger: false });
  const resOffAgain = await ctx.wsmcAiUi.executeSteps([{ action: "click", id: "pendingExecuteBtn", wait_ms: 5 }]);
  assert.equal(resOffAgain.results[0].requires_user_confirm, true);
  assert.equal(pendingExecuteBtn._clicks, 1);

  console.log("AI_GUI_DANGER_LOCK_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_GUI_DANGER_LOCK_OK" in proc.stdout


def test_ai_stop_bar_compact_width_resize_handles_and_zero_min_text():
    """验证播控条默认宽度缩窄、#aiStopText 最小宽度可缩至 0、左右拖拽/键盘调宽与位置互斥及边界钳制。"""
    import re

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not installed")

    css_src = (REPO_ROOT / "web" / "style.css").read_text(encoding="utf-8")
    html_src = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")

    # 1) 静态 CSS/HTML 契约检查
    bar_block = re.search(r"\.ai-stop-bar\s*\{([^}]+)\}", css_src)
    assert bar_block, "缺少 .ai-stop-bar 样式"
    w_match = re.search(r"width:\s*min\((\d+)px", bar_block.group(1))
    assert w_match and int(w_match.group(1)) < 680, f"默认宽度未缩窄: {bar_block.group(1)}"
    assert "touch-action: none" in bar_block.group(1)

    text_block = re.search(r"\.ai-stop-text\s*\{([^}]+)\}", css_src)
    assert text_block, "缺少 .ai-stop-text 样式"
    assert "flex: 1 1 0" in text_block.group(1)
    assert "min-width: 0" in text_block.group(1)

    handle_block = re.search(r"\.ai-stop-resize-handle\s*\{([^}]+)\}", css_src)
    assert handle_block, "缺少 .ai-stop-resize-handle 样式"
    assert "cursor: ew-resize" in handle_block.group(1)
    assert "touch-action: none" in handle_block.group(1)
    assert 'id="aiStopResizeLeft"' in html_src and 'id="aiStopResizeRight"' in html_src

    # 2) 动态交互与边界数学检查
    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const aiSrc = fs.readFileSync(path.join(root, "web_shared/js/ai_collab.js"), "utf8");
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");

function mkClassList(initial = []) {
  const s = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => s.add(x)),
    remove: (...c) => c.forEach((x) => s.delete(x)),
    toggle: (x, f) => {
      if (f === undefined) { if (s.has(x)) s.delete(x); else s.add(x); }
      else if (f) s.add(x); else s.delete(x);
    },
    contains: (x) => s.has(x),
  };
}

const byId = new Map();
const winListeners = new Map();

function mkEl({ id = "", tag = "DIV", text = "", classes = [], fixedWidth = 0, hidden = false } = {}) {
  const attrs = {};
  const listeners = new Map();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    innerText: text,
    textContent: text,
    disabled: false,
    hidden,
    dataset: {},
    style: { left: "", top: "", bottom: "", right: "", translate: "", width: "", setProperty: () => {} },
    classList: mkClassList(classes),
    children: [],
    parentElement: null,
    _fixedWidth: fixedWidth,
    appendChild(ch) {
      this.children.push(ch);
      ch.parentElement = this;
      return ch;
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] ?? "",
    hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
    closest(sel) {
      let cur = this;
      const parts = String(sel).split(",").map((s) => s.trim());
      while (cur) {
        for (const p of parts) {
          if (p.startsWith("#") && cur.id === p.slice(1)) return cur;
          if (p.startsWith(".") && cur.classList.contains(p.slice(1))) return cur;
          if (p === "button" && cur.tagName === "BUTTON") return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector: () => null,
    querySelectorAll: () => [],
    setPointerCapture: () => {},
    releasePointerCapture: () => {},
    getBoundingClientRect() {
      return { top: 740, left: 380, right: 900, bottom: 778, width: this._fixedWidth, height: 38 };
    },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    removeEventListener(ev, fn) {
      if (!listeners.has(ev)) return;
      listeners.set(ev, listeners.get(ev).filter((f) => f !== fn));
    },
    dispatchEvent(ev) {
      const e = ev || {};
      if (!e.target) e.target = this;
      e.preventDefault = e.preventDefault || (() => {});
      e.stopPropagation = e.stopPropagation || (() => {});
      for (const fn of listeners.get(e.type) || []) fn(e);
    },
    click() {
      this.dispatchEvent({ type: "click" });
    },
  };
  if (id) byId.set(id, el);
  return el;
}

const aiStopBar = mkEl({ id: "aiStopBar", tag: "DIV", hidden: true });
const aiStopResizeLeft = mkEl({ id: "aiStopResizeLeft", tag: "DIV", classes: ["ai-stop-resize-handle", "is-left"] });
aiStopResizeLeft.dataset.resizeEdge = "left";
const aiStopDot = mkEl({ tag: "SPAN", classes: ["ai-stop-dot"], fixedWidth: 7 });
const aiPlayerControls = mkEl({ id: "aiPlayerControls", tag: "DIV", classes: ["hidden"], fixedWidth: 124 });
const aiStopTitle = mkEl({ id: "aiStopTitle", tag: "STRONG", text: "AI 已完成界面操控", fixedWidth: 112 });
const aiStepBadge = mkEl({ id: "aiStepBadge", tag: "SPAN", classes: ["hidden"], fixedWidth: 28 });
const aiStopText = mkEl({ id: "aiStopText", tag: "SPAN", text: "" });
const aiLogToggleBtn = mkEl({ id: "aiLogToggleBtn", tag: "BUTTON", classes: ["hidden"], fixedWidth: 54 });
const aiStopBtn = mkEl({ id: "aiStopBtn", tag: "BUTTON", text: "停止操作", fixedWidth: 68 });
const aiResumeBtn = mkEl({ id: "aiResumeBtn", tag: "BUTTON", classes: ["hidden"], fixedWidth: 68 });
const aiCloseBtn = mkEl({ id: "aiCloseBtn", tag: "BUTTON", classes: ["hidden"], fixedWidth: 48 });
const aiStepProgress = mkEl({ id: "aiStepProgress", tag: "DIV", classes: ["hidden"] });
const aiStopResizeRight = mkEl({ id: "aiStopResizeRight", tag: "DIV", classes: ["ai-stop-resize-handle", "is-right"] });
aiStopResizeRight.dataset.resizeEdge = "right";

for (const ch of [
  aiStopResizeLeft, aiStopDot, aiPlayerControls, aiStopTitle, aiStepBadge,
  aiStopText, aiLogToggleBtn, aiStopBtn, aiResumeBtn, aiCloseBtn,
  aiStepProgress, aiStopResizeRight,
]) {
  aiStopBar.appendChild(ch);
}

// 模拟真实 flex 排版几何：#aiStopBar 宽 = 自定义宽度或默认 520px；#aiStopText 宽 = max(0, 剩余空间)
function getVisibleFixedSumAndGaps() {
  let sum = 0;
  let count = 0;
  for (const ch of aiStopBar.children) {
    if (ch.hidden || ch.id === "aiStepProgress" || ch.classList.contains("ai-stop-resize-handle")) continue;
    const isText = ch.id === "aiStopText";
    if (!isText && ch.classList.contains("hidden")) continue;
    count += 1;
    if (!isText) sum += ch._fixedWidth;
  }
  const gapTotal = Math.max(0, count - 1) * 6;
  return { minBarW: sum + gapTotal + 26, fixedSum: sum, gapTotal };
}

aiStopBar.getBoundingClientRect = () => {
  const vw = ctx.window.innerWidth || 1280;
  const w = parseFloat(aiStopBar.style.width) || Math.min(520, vw - 24);
  const l = parseFloat(aiStopBar.style.left);
  const left = Number.isFinite(l) ? l : Math.round((vw - w) * 0.5);
  const t = parseFloat(aiStopBar.style.top);
  const top = Number.isFinite(t) ? t : 740;
  return { top, left, right: left + w, bottom: top + 38, width: w, height: 38 };
};

aiStopText.getBoundingClientRect = () => {
  const bw = aiStopBar.getBoundingClientRect().width;
  const { minBarW } = getVisibleFixedSumAndGaps();
  const tw = Math.max(0, bw - minBarW);
  return { top: 746, left: 500, right: 500 + tw, bottom: 772, width: tw, height: 26 };
};

for (const aid of [
  "aiPrevBtn", "aiPlayPauseBtn", "aiNextBtn", "aiSpeedBtn", "aiSpeedBtnLabel", "aiSpeedMenu",
  "aiLogCountBadge", "aiStepProgressFill", "aiLogPanel", "aiLogCloseBtn", "aiLogClearBtn",
  "aiLogChangesOnlyBtn", "aiLogRecallBtn", "aiLogRecallOpenBtn", "aiLogRecallDismissBtn",
  "aiCursorLayer", "aiTargetHighlight", "aiCursor", "aiCursorBubble", "aiCursorLabel", "aiCursorRipple"
]) {
  mkEl({ id: aid, tag: "DIV", hidden: true });
}
const demoTargetBtn = mkEl({ id: "demoTargetBtn", tag: "BUTTON", text: "扫描", fixedWidth: 80 });
demoTargetBtn.getBoundingClientRect = () => ({ top: 80, left: 80, right: 160, bottom: 112, width: 80, height: 32 });

const eventHandlers = [];
const doc = {
  getElementById: (id) => byId.get(id) || null,
  querySelectorAll: () => [],
  querySelector: () => null,
  addEventListener: () => {},
  removeEventListener: () => {},
  createElement: (tag) => mkEl({ tag }),
  hasFocus: () => true,
  body: mkEl({ tag: "BODY" }),
  documentElement: { getAttribute: () => "light", addEventListener: () => {} },
};

const ctx = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise, JSON,
  parseFloat, Number,
  setTimeout: (fn, ms, ...a) => {
    const t = setTimeout(fn, ms, ...a);
    if (Number(ms) >= 5000 && t && typeof t.unref === "function") t.unref();
    return t;
  },
  clearTimeout,
  innerWidth: 1280,
  innerHeight: 800,
  document: doc,
  addEventListener: (ev, fn) => {
    if (!winListeners.has(ev)) winListeners.set(ev, []);
    winListeners.get(ev).push(fn);
  },
  removeEventListener: (ev, fn) => {
    if (!winListeners.has(ev)) return;
    winListeners.set(ev, winListeners.get(ev).filter((f) => f !== fn));
  },
  dispatchWindowResize(w, h) {
    ctx.innerWidth = w;
    ctx.innerHeight = h;
    for (const fn of winListeners.get("resize") || []) fn({ type: "resize" });
  },
  getComputedStyle: (el) => {
    if (el === aiStopBar) {
      return { paddingLeft: "12px", paddingRight: "12px", borderLeftWidth: "1px", borderRightWidth: "1px", columnGap: "6px", gap: "6px" };
    }
    if (el === aiStopText) return { display: "block" };
    return { display: el.classList.contains("hidden") ? "none" : "inline-flex" };
  },
  wsmcEvents: { on: (fn) => eventHandlers.push(fn) },
  api: { gui_control_reply: async () => ({ ok: true }) },
};
ctx.window = ctx;
ctx.globalThis = ctx;

vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
vm.runInContext(aiSrc, ctx);

(async () => {
// 激活播控条到完成态（可见：dot + title + aiStopText + closeBtn）
for (const fn of eventHandlers) fn("gui-done", { summary: "已完成检查，路径较长需要观察省略情况" });
assert.equal(aiStopBar.hidden, false);
assert.equal(aiStopBar.getBoundingClientRect().width, 520);

const expectedMin = getVisibleFixedSumAndGaps().minBarW;
// 1) 右手柄：拖宽到 640，再极窄向左拖 -400 -> 精确卡在 expectedMin，且 #aiStopText 宽度降为 0
aiStopResizeRight.dispatchEvent({ type: "pointerdown", button: 0, pointerId: 1, clientX: 900, clientY: 760 });
assert.equal(aiStopBar.classList.contains("is-resizing"), true);
assert.equal(aiStopBar.classList.contains("is-dragging"), false);
aiStopResizeRight.dispatchEvent({ type: "pointermove", pointerId: 1, clientX: 1020, clientY: 760 });
assert.equal(aiStopBar.style.width, "640px");
assert.equal(aiStopBar.style.left, "380px");

aiStopResizeRight.dispatchEvent({ type: "pointermove", pointerId: 1, clientX: 400, clientY: 760 });
assert.equal(parseFloat(aiStopBar.style.width), expectedMin);
assert.equal(aiStopText.getBoundingClientRect().width, 0);
aiStopResizeRight.dispatchEvent({ type: "pointerup", pointerId: 1, clientX: 400, clientY: 760 });
assert.equal(aiStopBar.classList.contains("is-resizing"), false);

// 2) 点手柄拖竖直位移也不触发主体位置拖拽
aiStopResizeLeft.dispatchEvent({ type: "pointerdown", button: 0, pointerId: 2, clientX: 382, clientY: 760 });
const origRight = aiStopBar.getBoundingClientRect().right;
aiStopResizeLeft.dispatchEvent({ type: "pointermove", pointerId: 2, clientX: 322, clientY: 700 });
assert.equal(aiStopBar.classList.contains("is-dragging"), false);
assert.equal(aiStopBar.style.top, "740px");
assert.equal(aiStopBar.getBoundingClientRect().right, origRight);
assert.equal(parseFloat(aiStopBar.style.width), expectedMin + 60);
assert.equal(parseFloat(aiStopBar.style.left), 380 - 60);
aiStopResizeLeft.dispatchEvent({ type: "lostpointercapture", pointerId: 2 });
assert.equal(aiStopBar.classList.contains("is-resizing"), false);

// 3) 双击手柄恢复默认宽度
aiStopResizeRight.dispatchEvent({ type: "dblclick" });
assert.equal(aiStopBar.style.width, "");
assert.equal(aiStopBar.getBoundingClientRect().width, 520);

// 4) 键盘方向键调宽（立加 is-positioned 防 translate 跳动）与 Home 恢复
aiStopResizeRight.dispatchEvent({ type: "keydown", key: "ArrowRight", shiftKey: true });
assert.equal(aiStopBar.classList.contains("is-positioned"), true);
assert.equal(aiStopBar.style.translate, "0px 0px");
assert.equal(aiStopBar.style.width, "560px");
aiStopResizeRight.dispatchEvent({ type: "keydown", key: "ArrowLeft", shiftKey: false });
assert.equal(aiStopBar.style.width, "544px");
aiStopResizeRight.dispatchEvent({ type: "keydown", key: "Home" });
assert.equal(aiStopBar.style.width, "");

// 5) 窄宽 done 态切回多控件态自动扩宽防溢出，切回少控件态尊重原窄宽度
aiStopResizeRight.dispatchEvent({ type: "pointerdown", button: 0, pointerId: 3, clientX: 900, clientY: 760 });
aiStopResizeRight.dispatchEvent({ type: "pointermove", pointerId: 3, clientX: 600, clientY: 760 });
aiStopResizeRight.dispatchEvent({ type: "pointerup", pointerId: 3, clientX: 600, clientY: 760 });
assert.equal(parseFloat(aiStopBar.style.width), 220);

const actingRun = ctx.wsmcAiUi.executeSteps([
  { action: "point", id: "demoTargetBtn", wait_ms: 40 },
  { action: "point", id: "demoTargetBtn", wait_ms: 10 },
]);
await new Promise((r) => setTimeout(r, 15));
const minActingW = getVisibleFixedSumAndGaps().minBarW;
assert.ok(minActingW > 220);
assert.ok(parseFloat(aiStopBar.style.width) >= minActingW);
await actingRun;

ctx.wsmcAiUi.clearHistory();
for (const fn of eventHandlers) fn("gui-done", { summary: "完成" });
assert.equal(parseFloat(aiStopBar.style.width), 220);

// 6) 拖拽或调宽途中隐藏播控条：立即终止进行中交互，后续移动鼠标不得回写脏样式
aiStopResizeRight.dispatchEvent({ type: "pointerdown", button: 0, pointerId: 4, clientX: 600, clientY: 760 });
assert.equal(aiStopBar.classList.contains("is-resizing"), true);
ctx.wsmcAiUi.hideStopBar();
assert.equal(aiStopBar.hidden, true);
assert.equal(aiStopBar.style.left, "");
assert.equal(aiStopBar.classList.contains("is-resizing"), false);
assert.equal(aiStopBar.classList.contains("is-positioned"), false);
aiStopResizeRight.dispatchEvent({ type: "pointermove", pointerId: 4, clientX: 999, clientY: 760 });
assert.equal(aiStopBar.style.left, "");
assert.equal(aiStopBar.style.width, "220px");

// 7) 窗口 resize 缩窄时自动将宽和坐标钳制回视口内
for (const fn of eventHandlers) fn("gui-done", { summary: "再检" });
assert.equal(aiStopBar.style.width, "220px");
aiStopResizeRight.dispatchEvent({ type: "keydown", key: "Home" });
assert.equal(aiStopBar.style.width, "");
aiStopResizeRight.dispatchEvent({ type: "pointerdown", button: 0, pointerId: 5, clientX: 900, clientY: 760 });
aiStopResizeRight.dispatchEvent({ type: "pointermove", pointerId: 5, clientX: 960, clientY: 760 });
aiStopResizeRight.dispatchEvent({ type: "pointerup", pointerId: 5, clientX: 960, clientY: 760 });
assert.equal(aiStopBar.style.width, "580px");
ctx.dispatchWindowResize(420, 600);
assert.ok(parseFloat(aiStopBar.style.width) <= 420 - 16);
assert.ok(parseFloat(aiStopBar.style.left) >= 8);
assert.ok(parseFloat(aiStopBar.style.left) + parseFloat(aiStopBar.style.width) <= 420 - 8);
assert.ok(parseFloat(aiStopBar.style.top) <= 600 - 38 - 8);

console.log("AI_STOP_BAR_RESIZE_OK");
process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_STOP_BAR_RESIZE_OK" in proc.stdout


def test_gui_act_normalize_drag_drop_target_params():
    """后端 gui.act 参数归一化放行语义拖放目标与 position，且保留空串 to_folder（未归类）。"""
    from backend.service import BackendService

    svc = BackendService.__new__(BackendService)
    steps, err = svc._normalize_gui_steps(
        {
            "steps": [
                {
                    "action": "drag",
                    "ref": "e3",
                    "to_ref": "e5",
                    "position": "AFTER",
                },
                {
                    "action": "drag",
                    "path": r"C:\snaps\a.db",
                    "to_folder": "",
                    "position": "inside",
                },
                {
                    "action": "drag",
                    "id": "x",
                    "to_path": r"C:\snaps\b.db",
                    "position": "invalid-pos",
                },
            ]
        }
    )
    assert err is None
    assert steps[0] == {"action": "drag", "ref": "e3", "to_ref": "e5", "position": "after"}
    assert steps[1] == {"action": "drag", "path": r"C:\snaps\a.db", "to_folder": "", "position": "inside"}
    assert steps[2] == {"action": "drag", "id": "x", "to_path": r"C:\snaps\b.db"}


def test_frontend_ai_collab_v2_titlebar_protection_and_snapshot_html5_drag():
    """验证新版自绘标题栏始终过滤且硬保护，并支持 AI 对可拖拽快照卡片执行 HTML5 拖放。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js unavailable")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const aiSrc = fs.readFileSync(path.join(root, "web_shared/js/ai_collab.js"), "utf8");
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");

const byId = new Map();
function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    toggle: (x, f) => {
      const next = f === undefined ? !set.has(x) : !!f;
      if (next) set.add(x); else set.delete(x);
      return next;
    },
    contains: (x) => set.has(x),
  };
}

function mkEl({ id = "", tag = "DIV", classes = [], text = "", rect = null, dataset = {}, draggable = false, attrs = {} } = {}) {
  const listeners = new Map();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    classList: makeClassList(classes),
    dataset: Object.assign({}, dataset),
    style: {},
    hidden: false,
    disabled: false,
    draggable: !!draggable,
    isConnected: true,
    parentElement: null,
    children: [],
    textContent: text,
    innerText: text,
    _attrs: Object.assign({}, attrs),
    _rect: rect || { left: 10, top: 10, width: 100, height: 32, right: 110, bottom: 42 },
    getBoundingClientRect() { return this._rect; },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this._attrs, k) ? this._attrs[k] : null; },
    setAttribute(k, v) { this._attrs[k] = String(v); },
    removeAttribute(k) { delete this._attrs[k]; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this._attrs, k); },
    appendChild(child) {
      child.parentElement = this;
      this.children.push(child);
      return child;
    },
    contains(node) {
      let cur = node;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentElement;
      }
      return false;
    },
    closest(sel) {
      const parts = String(sel || "").split(",").map((s) => s.trim()).filter(Boolean);
      const matchSimple = (node, expr) => {
        const tokens = expr.match(/(#[A-Za-z0-9_-]+|\.[A-Za-z0-9_-]+|\[[A-Za-z0-9_-]+\]|[A-Za-z0-9_-]+)/g) || [];
        if (!tokens.length) return false;
        for (const tok of tokens) {
          if (tok.startsWith("#")) {
            if (node.id !== tok.slice(1)) return false;
          } else if (tok.startsWith(".")) {
            if (!node.classList.contains(tok.slice(1))) return false;
          } else if (tok.startsWith("[") && tok.endsWith("]")) {
            if (!node.hasAttribute(tok.slice(1, -1))) return false;
          } else if (tok.toUpperCase() !== node.tagName) {
            return false;
          }
        }
        return true;
      };
      let cur = this;
      while (cur) {
        for (const p of parts) {
          if (matchSimple(cur, p)) return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector(sel) {
      const all = this.querySelectorAll(sel);
      return all[0] || null;
    },
    querySelectorAll(sel) {
      const parts = String(sel || "").split(",").map((s) => s.trim()).filter(Boolean);
      const out = [];
      const walk = (node) => {
        for (const ch of node.children) {
          for (const p of parts) {
            if (
              (p.startsWith("#") && ch.id === p.slice(1)) ||
              (p.startsWith(".") && ch.classList.contains(p.slice(1))) ||
              (p === "button" && ch.tagName === "BUTTON")
            ) {
              out.push(ch);
              break;
            }
          }
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      if (!listeners.has(type)) return;
      listeners.set(type, listeners.get(type).filter((f) => f !== fn));
    },
    dispatchEvent(ev) {
      ev.target = ev.target || this;
      let cur = this;
      while (cur) {
        for (const fn of (cur._listeners.get(ev.type) || [])) {
          fn.call(cur, ev);
        }
        if (!ev.bubbles) break;
        cur = cur.parentElement;
      }
      return !ev.defaultPrevented;
    },
    _listeners: listeners,
    click() {
      this._clicked = (this._clicked || 0) + 1;
      if (typeof this.onclick === "function") this.onclick({ type: "click", target: this });
    },
    focus() {},
    scrollIntoView() {},
  };
  if (id) byId.set(id, el);
  return el;
}

const body = mkEl({ tag: "BODY" });
const titlebar = mkEl({ id: "v2Titlebar", tag: "HEADER", rect: { left: 0, top: 0, width: 1280, height: 36, right: 1280, bottom: 36 } });
const minBtn = mkEl({ id: "v2WinMinBtn", tag: "BUTTON", text: "最小化", rect: { left: 1160, top: 0, width: 40, height: 36, right: 1200, bottom: 36 } });
const maxBtn = mkEl({ id: "v2WinMaxBtn", tag: "BUTTON", text: "最大化", rect: { left: 1200, top: 0, width: 40, height: 36, right: 1240, bottom: 36 } });
const closeBtn = mkEl({ id: "v2WinCloseBtn", tag: "BUTTON", text: "关闭", rect: { left: 1240, top: 0, width: 40, height: 36, right: 1280, bottom: 36 } });
titlebar.appendChild(minBtn);
titlebar.appendChild(maxBtn);
titlebar.appendChild(closeBtn);
body.appendChild(titlebar);

const sidebar = mkEl({ id: "sidebar", tag: "ASIDE", rect: { left: 0, top: 36, width: 280, height: 700, right: 280, bottom: 736 } });
const snapshotList = mkEl({ id: "snapshotList", tag: "DIV", rect: { left: 8, top: 80, width: 264, height: 600, right: 272, bottom: 680 } });
sidebar.appendChild(snapshotList);
body.appendChild(sidebar);

const unfiledSec = mkEl({ tag: "DIV", classes: ["snap-folder"], dataset: { folder: "" }, rect: { left: 8, top: 80, width: 264, height: 220, right: 272, bottom: 300 } });
const cardA = mkEl({
  tag: "DIV",
  classes: ["snap"],
  draggable: true,
  dataset: { path: "C:\\snaps\\a.db" },
  rect: { left: 12, top: 100, width: 256, height: 70, right: 268, bottom: 170 },
});
cardA.appendChild(mkEl({ tag: "SPAN", classes: ["snap-root-path"], text: "C:\\Alpha" }));
const cardB = mkEl({
  tag: "DIV",
  classes: ["snap", "is-pinned"],
  draggable: true,
  dataset: { path: "C:\\snaps\\b.db" },
  rect: { left: 12, top: 180, width: 256, height: 70, right: 268, bottom: 250 },
});
cardB.appendChild(mkEl({ tag: "SPAN", classes: ["snap-root-path"], text: "D:\\Beta" }));
unfiledSec.appendChild(cardA);
unfiledSec.appendChild(cardB);

const workSec = mkEl({ tag: "DIV", classes: ["snap-folder"], dataset: { folder: "Work" }, rect: { left: 8, top: 310, width: 264, height: 80, right: 272, bottom: 390 } });
const collapsedBody = mkEl({
  tag: "DIV",
  classes: ["snap-folder-body", "is-collapsed"],
  rect: { left: 8, top: 340, width: 264, height: 0, right: 272, bottom: 340 },
});
const hiddenCard = mkEl({
  tag: "DIV",
  classes: ["snap"],
  draggable: true,
  dataset: { path: "C:\\snaps\\hidden.db" },
  rect: { left: 12, top: 340, width: 256, height: 70, right: 268, bottom: 410 },
});
hiddenCard.appendChild(mkEl({ tag: "SPAN", classes: ["snap-root-path"], text: "E:\\Hidden" }));
collapsedBody.appendChild(hiddenCard);
workSec.appendChild(collapsedBody);

const offscreenCard = mkEl({
  tag: "DIV",
  classes: ["snap"],
  draggable: true,
  dataset: { path: "C:\\snaps\\offscreen.db" },
  rect: { left: 12, top: 1200, width: 256, height: 70, right: 268, bottom: 1270 },
});
offscreenCard.scrollIntoView = function () {
  this._scrolled = true;
  this._rect = { left: 12, top: 420, width: 256, height: 70, right: 268, bottom: 490 };
};
offscreenCard.appendChild(mkEl({ tag: "SPAN", classes: ["snap-root-path"], text: "F:\\FarDown" }));
unfiledSec.appendChild(offscreenCard);

const modalEl = mkEl({ id: "settingsOverlay", tag: "DIV", classes: ["overlay", "hidden"], rect: { left: 100, top: 100, width: 600, height: 500, right: 700, bottom: 600 } });
const modalDragSrc = mkEl({ id: "modalDragSrc", tag: "DIV", draggable: true, rect: { left: 120, top: 140, width: 120, height: 40, right: 240, bottom: 180 } });
modalEl.appendChild(modalDragSrc);
body.appendChild(modalEl);

snapshotList.appendChild(unfiledSec);
snapshotList.appendChild(workSec);

const allSelectable = [minBtn, maxBtn, closeBtn, cardA, cardB, hiddenCard, offscreenCard];

const dragLog = [];
cardA.addEventListener("dragstart", (e) => {
  e.dataTransfer.setData("text/plain", cardA.dataset.path);
  dragLog.push({ type: "dragstart", path: e.dataTransfer.getData("text/plain"), y: e.clientY });
});
cardA.addEventListener("dragend", () => {
  dragLog.push({ type: "dragend" });
});
snapshotList.addEventListener("dragover", (e) => {
  e.preventDefault();
  dragLog.push({ type: "dragover", targetPath: e.target.dataset && e.target.dataset.path, folder: e.target.closest(".snap-folder")?.dataset.folder, y: e.clientY });
});
snapshotList.addEventListener("drop", (e) => {
  e.preventDefault();
  const srcPath = e.dataTransfer.getData("text/plain");
  const targetFolder = e.target.closest(".snap-folder");
  const targetCard = e.target.closest(".snap");
  const srcCard = [cardA, cardB, offscreenCard].find((c) => c.dataset.path === srcPath);
  if (srcCard && !snapshotList._noopDrop) {
    const oldParent = srcCard.parentElement;
    if (oldParent && Array.isArray(oldParent.children)) {
      oldParent.children = oldParent.children.filter((x) => x !== srcCard);
    }
    if (targetCard && targetCard !== srcCard && targetCard.parentElement) {
      const p = targetCard.parentElement;
      const idx = p.children.indexOf(targetCard);
      const rect = targetCard.getBoundingClientRect();
      const posAfter = e.clientY >= rect.top + rect.height * 0.5;
      const ins = idx >= 0 ? (posAfter ? idx + 1 : idx) : p.children.length;
      srcCard.parentElement = p;
      p.children.splice(ins, 0, srcCard);
    } else if (targetFolder) {
      srcCard.parentElement = targetFolder;
      targetFolder.children.push(srcCard);
    }
  }
  dragLog.push({
    type: "drop",
    src: srcPath,
    targetPath: e.target.dataset && e.target.dataset.path,
    folder: targetFolder ? targetFolder.dataset.folder : undefined,
    y: e.clientY,
  });
});

const doc = {
  body,
  documentElement: { getAttribute: () => "light", addEventListener: () => {} },
  getElementById: (id) => byId.get(id) || null,
  querySelectorAll: (sel) => {
    if (String(sel).includes(".rd-cselect-menu")) return [];
    if (String(sel).includes("dialog[open]")) return [];
    return allSelectable;
  },
  querySelector: () => null,
  elementFromPoint: (x, y) => {
    if (y >= 180 && y <= 250) return cardB;
    if (y >= 310 && y <= 390) return workSec;
    return cardA;
  },
  addEventListener: () => {},
  removeEventListener: () => {},
  createElement: (tag) => mkEl({ tag }),
  hasFocus: () => true,
};

const ctx = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise, JSON,
  parseFloat,
  setTimeout, clearTimeout,
  innerWidth: 1280,
  innerHeight: 800,
  document: doc,
  state: { _settings: { ai_gui_allow_danger: true } },
  addEventListener: () => {},
  removeEventListener: () => {},
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
  wsmcEvents: { on: () => {} },
  api: { gui_control_reply: async () => ({ ok: true }) },
};
ctx.window = ctx;
ctx.globalThis = ctx;

vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
vm.runInContext(aiSrc, ctx);

(async () => {
  // 1) collectSnapshot 自动过滤新版自绘标题栏按钮，且正确采集新版 .snap 卡片语义与 draggable 标记
  const snap = ctx.wsmcAiUi.collectSnapshot();
  const ids = snap.elements.map((e) => e.id).filter(Boolean);
  assert.ok(!ids.includes("v2WinMinBtn"), "快照不得暴露最小化按钮");
  assert.ok(!ids.includes("v2WinMaxBtn"), "快照不得暴露最大化按钮");
  assert.ok(!ids.includes("v2WinCloseBtn"), "快照不得暴露关闭按钮");

  const snapItems = snap.elements.filter((e) => e.role === "snapshot-item");
  assert.equal(snapItems.length, 2, "折叠文件夹内与离屏卡片不得泄漏进可见快照");
  assert.ok(!snapItems.some((e) => e.path === "C:\\snaps\\hidden.db"), "折叠夹内卡片不得出现在快照中");
  const itemA = snapItems.find((e) => e.path === "C:\\snaps\\a.db");
  const itemB = snapItems.find((e) => e.path === "C:\\snaps\\b.db");
  assert.ok(itemA && itemA.draggable === true && itemA.folder === "");
  assert.ok(itemB && itemB.draggable === true && itemB.pinned === true);

  // 2) 即使开启 ai_gui_allow_danger=true，直接按 id 点击/拖动自绘标题栏关闭与最小化按钮仍必须被硬保护拦截
  const closeRun = await ctx.wsmcAiUi.executeSteps([
    { action: "click", id: "v2WinCloseBtn", wait_ms: 10 },
  ]);
  assert.equal(closeRun.results[0].requires_user_confirm, true);
  assert.equal(closeBtn._clicked || 0, 0);

  const minDragRun = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", id: "v2WinMinBtn", dx: 20, dy: 0, wait_ms: 10 },
  ]);
  assert.equal(minDragRun.results[0].requires_user_confirm, true);

  // 3) 语义目标拖拽：将 cardA 拖到 cardB 下半区（position: "after"）
  const snapBeforeDrag = ctx.wsmcAiUi.collectSnapshot();
  const dragItems1 = snapBeforeDrag.elements.filter((e) => e.role === "snapshot-item");
  const curA1 = dragItems1.find((e) => e.path === "C:\\snaps\\a.db");
  const curB1 = dragItems1.find((e) => e.path === "C:\\snaps\\b.db");
  dragLog.length = 0;
  const r1 = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", ref: curA1.ref, to_ref: curB1.ref, position: "after", wait_ms: 10 },
  ]);
  assert.equal(r1.ok, true, JSON.stringify(r1));
  assert.equal(r1.results[0].dropped, true);
  const drop1 = dragLog.find((x) => x.type === "drop");
  assert.ok(drop1 && drop1.src === "C:\\snaps\\a.db" && drop1.targetPath === "C:\\snaps\\b.db");
  assert.ok(drop1.y > 215, `expected lower half of cardB (>215), got ${drop1.y}`);
  assert.equal(dragLog[0].type, "dragstart");
  assert.equal(dragLog[dragLog.length - 1].type, "dragend");

  // 4) 跨文件夹拖拽：按 path 与 to_folder 拖入 Work 文件夹
  dragLog.length = 0;
  const r2 = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", path: "C:\\snaps\\a.db", to_folder: "Work", wait_ms: 10 },
  ]);
  assert.equal(r2.ok, true, JSON.stringify(r2));
  const drop2 = dragLog.find((x) => x.type === "drop");
  assert.ok(drop2 && drop2.folder === "Work");

  // 复位 cardA 到 unfiledSec 顶部，用于继续测试像素偏移与离屏目标拖拽
  workSec.children = workSec.children.filter((x) => x !== cardA);
  cardA.parentElement = unfiledSec;
  unfiledSec.children = [cardA, cardB, offscreenCard];

  // 5) 兼容像素偏移拖拽：dx=0, dy=80 经 elementFromPoint 落到 cardB
  const snapBeforeOffset = ctx.wsmcAiUi.collectSnapshot();
  const curA2 = snapBeforeOffset.elements.find((e) => e.role === "snapshot-item" && e.path === "C:\\snaps\\a.db");
  dragLog.length = 0;
  const r3 = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", ref: curA2.ref, dx: 0, dy: 80, wait_ms: 10 },
  ]);
  assert.equal(r3.ok, true, JSON.stringify(r3));
  const drop3 = dragLog.find((x) => x.type === "drop");
  assert.ok(drop3 && drop3.targetPath === "C:\\snaps\\b.db");

  // 6) 折叠文件夹内卡片：拖出报 target_hidden，拖入作为落点报 drop_target_hidden
  const rHiddenSrc = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", path: "C:\\snaps\\hidden.db", to_path: "C:\\snaps\\b.db", wait_ms: 10 },
  ]);
  assert.equal(rHiddenSrc.ok, false);
  assert.equal(rHiddenSrc.results[0].error, "target_hidden");

  const rHiddenDst = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", path: "C:\\snaps\\a.db", to_path: "C:\\snaps\\hidden.db", wait_ms: 10 },
  ]);
  assert.equal(rHiddenDst.ok, false);
  assert.equal(rHiddenDst.results[0].error, "drop_target_hidden");

  // 7) 离屏落点目标先滚入视口再算坐标：position="after" 不得因视口钳制翻转为 before
  dragLog.length = 0;
  const rOff = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", path: "C:\\snaps\\a.db", to_path: "C:\\snaps\\offscreen.db", position: "after", wait_ms: 10 },
  ]);
  assert.equal(rOff.ok, true, JSON.stringify(rOff));
  assert.equal(offscreenCard._scrolled, true, "离屏 dropTarget 必须先滚入视口");
  const dropOff = dragLog.find((x) => x.type === "drop");
  assert.ok(dropOff && dropOff.targetPath === "C:\\snaps\\offscreen.db");
  assert.ok(dropOff.y > 455, `滚入视口后应落在下半区 (>455)，实际 ${dropOff.y}`);

  // 8) 模态弹窗打开时，拖放落点指向弹窗外背景元素必须拦截 blocked_by_modal
  modalEl.classList.remove("hidden");
  const rModalBlock = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", id: "modalDragSrc", to_path: "C:\\snaps\\b.db", wait_ms: 10 },
  ]);
  assert.equal(rModalBlock.ok, false);
  assert.equal(rModalBlock.results[0].error, "blocked_by_modal");
  modalEl.classList.add("hidden");

  // 9) 拖放后 DOM 顺序与文件夹均未变化时不得假成功，必须报错 drag_no_effect
  snapshotList._noopDrop = true;
  const rNoop = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", path: "C:\\snaps\\a.db", to_path: "C:\\snaps\\b.db", position: "before", wait_ms: 10 },
  ]);
  assert.equal(rNoop.ok, false);
  assert.equal(rNoop.results[0].error, "drag_no_effect");
  snapshotList._noopDrop = false;

  console.log("AI_V2_TITLEBAR_AND_SNAP_DRAG_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_V2_TITLEBAR_AND_SNAP_DRAG_OK" in proc.stdout


def test_frontend_ai_stop_bar_bottom_signal_and_hover_watchdog():
    """验证 #5 底部播控条 Toast 避让信号同步与 #8 悬停暂停同步冻结单步看门狗（含播控条/气泡/日志面板）。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js unavailable")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const aiSrc = fs.readFileSync(path.join(root, "web_shared/js/ai_collab.js"), "utf8");
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");

const byId = new Map();
function mkClassList(init = []) {
  const set = new Set(init);
  return {
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    toggle: (x, f) => { const n = f === undefined ? !set.has(x) : !!f; if (n) set.add(x); else set.delete(x); return n; },
    contains: (x) => set.has(x),
  };
}
function mkEl({ id = "", tag = "DIV", hidden = false, classes = [], rect = null, text = "" } = {}) {
  const listeners = new Map();
  const attrs = {};
  const el = {
    id,
    tagName: tag.toUpperCase(),
    hidden,
    classList: mkClassList(classes),
    style: {},
    dataset: {},
    textContent: text,
    innerText: text,
    parentElement: null,
    children: [],
    _rect: rect || { left: 10, top: 10, width: 100, height: 32, right: 110, bottom: 42 },
    getBoundingClientRect() { return this._rect; },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    appendChild(ch) { ch.parentElement = this; this.children.push(ch); return ch; },
    contains(n) { let c = n; while (c) { if (c === this) return true; c = c.parentElement; } return false; },
    closest(sel) {
      const parts = String(sel || "").split(",").map((s) => s.trim()).filter(Boolean);
      let cur = this;
      while (cur) {
        for (const p of parts) {
          if (p.startsWith("#") && cur.id === p.slice(1)) return cur;
          if (p.startsWith(".") && cur.classList.contains(p.slice(1))) return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener(t, fn) { if (!listeners.has(t)) listeners.set(t, []); listeners.get(t).push(fn); },
    removeEventListener(t, fn) { if (listeners.has(t)) listeners.set(t, listeners.get(t).filter((f) => f !== fn)); },
    dispatchEvent(ev) { for (const fn of (listeners.get(ev.type) || [])) fn.call(this, ev); return true; },
    click() { if (typeof this.onclick === "function") this.onclick({ preventDefault() {}, stopPropagation() {} }); for (const fn of (listeners.get("click") || [])) fn({ preventDefault() {}, stopPropagation() {} }); },
    focus() {},
    scrollIntoView() {},
  };
  if (id) byId.set(id, el);
  return el;
}

const rootAttrs = {};
const rootCssProps = {};
const docListeners = new Map();
const aiStopBar = mkEl({ id: "aiStopBar", hidden: true, rect: { left: 320, top: 736, width: 640, height: 48, right: 960, bottom: 784 } });
const aiStopTitle = mkEl({ id: "aiStopTitle", tag: "STRONG" });
const aiStopText = mkEl({ id: "aiStopText", tag: "SPAN" });
const aiStopBtn = mkEl({ id: "aiStopBtn", tag: "BUTTON" });
const aiCloseBtn = mkEl({ id: "aiCloseBtn", tag: "BUTTON", classes: ["hidden"] });
const aiLogToggleBtn = mkEl({ id: "aiLogToggleBtn", tag: "BUTTON", classes: ["hidden"] });
const aiLogPanel = mkEl({ id: "aiLogPanel", hidden: true, rect: { left: 400, top: 320, width: 520, height: 390, right: 920, bottom: 710 } });
const aiLogBody = mkEl({ id: "aiLogBody" });
const aiCursorLayer = mkEl({ id: "aiCursorLayer", hidden: true });
const aiCursor = mkEl({ id: "aiCursor", hidden: true, rect: { left: 100, top: 100, width: 22, height: 22, right: 122, bottom: 122 } });
const aiCursorBubble = mkEl({ id: "aiCursorBubble", rect: { left: 120, top: 105, width: 160, height: 32, right: 280, bottom: 137 } });
const aiCursorLabel = mkEl({ id: "aiCursorLabel", tag: "SPAN" });
const aiTargetHighlight = mkEl({ id: "aiTargetHighlight", hidden: true });
const aiStepProgress = mkEl({ id: "aiStepProgress", classes: ["hidden"] });
const aiStepProgressFill = mkEl({ id: "aiStepProgressFill" });
const targetBtn = mkEl({ id: "sortMenuBtn", tag: "BUTTON", text: "排序", rect: { left: 80, top: 80, width: 80, height: 30, right: 160, bottom: 110 } });
aiStopBar.appendChild(aiStopTitle);
aiStopBar.appendChild(aiStopText);
aiStopBar.appendChild(aiStopBtn);
aiStopBar.appendChild(aiCloseBtn);
aiStopBar.appendChild(aiLogToggleBtn);
aiCursor.appendChild(aiCursorBubble);
aiCursorBubble.appendChild(aiCursorLabel);
aiCursorLayer.appendChild(aiCursor);
aiCursorLayer.appendChild(aiTargetHighlight);
aiLogPanel.appendChild(aiLogBody);

const keepaliveCalls = [];
const guiReplies = [];
const eventHandlers = [];

const ctx = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise, Error,
  parseFloat,
  setTimeout, clearTimeout, setInterval, clearInterval,
  innerWidth: 1280,
  innerHeight: 800,
  LANG: "zh",
  state: {
    api: {
      gui_reply: async (id, res) => { guiReplies.push({ id, res }); },
      gui_keepalive: async (id, opts) => { keepaliveCalls.push({ id, opts }); return { ok: true }; },
    },
  },
  wsmcEvents: { on: (fn) => eventHandlers.push(fn) },
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1", paddingLeft: "12px", paddingRight: "12px", borderLeftWidth: "1px", borderRightWidth: "1px", columnGap: "6px" }),
  CSS: { supports: () => false },
  Event: function (t) { this.type = t; this.preventDefault = () => { this.defaultPrevented = true; }; },
  document: {
    documentElement: {
      getAttribute: (k) => rootAttrs[k] || null,
      setAttribute: (k, v) => { rootAttrs[k] = String(v); },
      removeAttribute: (k) => { delete rootAttrs[k]; },
      style: {
        setProperty: (k, v) => { rootCssProps[k] = String(v); },
        removeProperty: (k) => { delete rootCssProps[k]; },
        getPropertyValue: (k) => rootCssProps[k] || "",
      },
      addEventListener: () => {},
    },
    body: mkEl({ tag: "BODY" }),
    getElementById: (id) => byId.get(id) || null,
    querySelectorAll: () => [],
    querySelector: () => null,
    addEventListener: (t, fn) => { if (!docListeners.has(t)) docListeners.set(t, []); docListeners.get(t).push(fn); },
    removeEventListener: (t, fn) => { if (docListeners.has(t)) docListeners.set(t, docListeners.get(t).filter((f) => f !== fn)); },
    hasFocus: () => true,
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
vm.runInContext(aiSrc, ctx);

const moveMouse = (x, y) => {
  for (const fn of docListeners.get("pointermove") || []) {
    fn({ isTrusted: true, clientX: x, clientY: y });
  }
};

(async () => {
  // 1) #5：显示底部播控条设置 data-ai-bar-bottom="1" 与精确 --ai-bar-safe-bottom；拖离底部清除，拖回恢复，隐藏清除
  await ctx.wsmcAiUi.executeSteps([{ action: "point", id: "sortMenuBtn", wait_ms: 15 }]);
  assert.equal(rootAttrs["data-ai-bar-bottom"], "1");
  assert.equal(rootCssProps["--ai-bar-safe-bottom"], "64px");

  // 模拟拖动播控条至窗口顶部 (top=40, bottom=88) -> 应清除底部信号
  aiStopBar.dispatchEvent({ type: "pointerdown", button: 0, pointerId: 1, clientX: 500, clientY: 750 });
  aiStopBar._rect = { left: 320, top: 40, width: 640, height: 48, right: 960, bottom: 88 };
  aiStopBar.dispatchEvent({ type: "pointermove", pointerId: 1, clientX: 500, clientY: 50 });
  assert.equal(rootAttrs["data-ai-bar-bottom"], undefined, "拖至窗口顶部后必须清除 data-ai-bar-bottom");
  assert.equal(rootCssProps["--ai-bar-safe-bottom"], undefined);

  // 拖回底部附近 (top=720, bottom=768) -> 应恢复底部信号与新高度 80px
  aiStopBar._rect = { left: 320, top: 720, width: 640, height: 48, right: 960, bottom: 768 };
  aiStopBar.dispatchEvent({ type: "pointermove", pointerId: 1, clientX: 500, clientY: 730 });
  aiStopBar.dispatchEvent({ type: "pointerup", pointerId: 1, clientX: 500, clientY: 730 });
  assert.equal(rootAttrs["data-ai-bar-bottom"], "1");
  assert.equal(rootCssProps["--ai-bar-safe-bottom"], "80px");

  // 无 rect 时兜底 68px，关闭/隐藏后立即清除
  aiStopBar._rect = null;
  ctx.wsmcAiUi.hideStopBar();
  assert.equal(rootAttrs["data-ai-bar-bottom"], undefined);
  assert.equal(rootCssProps["--ai-bar-safe-bottom"], undefined);

  // 2) #8：悬停播控条、气泡或日志面板超过单步看门狗预算期间，看门狗必须暂停冻结，移开后继续完成，绝不 step_timeout
  aiStopBar._rect = { left: 320, top: 736, width: 640, height: 48, right: 960, bottom: 784 };
  const runBarHover = ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "sortMenuBtn", wait_ms: 90, step_timeout_ms: 140 },
  ]);
  await new Promise((r) => setTimeout(r, 40));
  // 鼠标悬停到播控条上，持续 220ms（远超 step_timeout_ms=140ms）
  moveMouse(500, 760);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().hoverPaused, true);
  await new Promise((r) => setTimeout(r, 220));
  assert.equal(ctx.wsmcAiUi.getPlaybackState().hoverPaused, true);
  // 移开鼠标恢复计时，顺利完成
  moveMouse(10, 10);
  const resBar = await runBarHover;
  assert.equal(resBar.ok, true, "悬停播控条不得触发看门狗超时: " + JSON.stringify(resBar));

  // 悬停光标气泡超出看门狗预算也不得超时
  const runBubbleHover = ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "sortMenuBtn", wait_ms: 90, step_timeout_ms: 140 },
  ]);
  await new Promise((r) => setTimeout(r, 40));
  aiCursor._rect = { left: 100, top: 100, width: 22, height: 22, right: 122, bottom: 122 };
  aiCursorBubble._rect = { left: 120, top: 105, width: 160, height: 32, right: 280, bottom: 137 };
  moveMouse(180, 120);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().hoverPaused, true);
  await new Promise((r) => setTimeout(r, 220));
  moveMouse(10, 10);
  const resBubble = await runBubbleHover;
  assert.equal(resBubble.ok, true, "悬停气泡不得触发看门狗超时: " + JSON.stringify(resBubble));

  // 悬停在打开的操作记录面板 #aiLogPanel 上同样冻结看门狗
  aiLogToggleBtn.click();
  assert.equal(aiLogPanel.hidden, false);
  const runLogHover = ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "sortMenuBtn", wait_ms: 90, step_timeout_ms: 140 },
  ]);
  await new Promise((r) => setTimeout(r, 40));
  moveMouse(600, 500);
  assert.equal(ctx.wsmcAiUi.getPlaybackState().hoverPaused, true);
  await new Promise((r) => setTimeout(r, 220));
  moveMouse(10, 10);
  const resLog = await runLogHover;
  assert.equal(resLog.ok, true, "悬停操作记录面板不得触发看门狗超时: " + JSON.stringify(resLog));

  console.log("AI_BAR_SIGNAL_AND_HOVER_WATCHDOG_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_BAR_SIGNAL_AND_HOVER_WATCHDOG_OK" in proc.stdout


def test_frontend_ai_drag_detach_no_effect_and_async_rollback():
    """验证 #9：拖拽前/中脱离 DOM 按凭据重查或报 target_detached（禁回退窗口中心）；分隔条与 HTML5 快照拖拽假成功及异步回滚校验。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js unavailable")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const aiSrc = fs.readFileSync(path.join(root, "web_shared/js/ai_collab.js"), "utf8");
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");

const byId = new Map();
function mkClassList(init = []) {
  const set = new Set(init);
  return {
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    toggle: (x, f) => { const n = f === undefined ? !set.has(x) : !!f; if (n) set.add(x); else set.delete(x); return n; },
    contains: (x) => set.has(x),
  };
}
function mkEl({ id = "", tag = "DIV", classes = [], rect = null, dataset = {}, draggable = false, text = "" } = {}) {
  const listeners = new Map();
  const attrs = {};
  const el = {
    id,
    tagName: tag.toUpperCase(),
    classList: mkClassList(classes),
    dataset: Object.assign({}, dataset),
    style: {},
    hidden: false,
    disabled: false,
    draggable: !!draggable,
    isConnected: true,
    parentElement: null,
    children: [],
    textContent: text,
    innerText: text,
    _rect: rect || { left: 10, top: 10, width: 100, height: 32, right: 110, bottom: 42 },
    getBoundingClientRect() { return this._rect; },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    appendChild(ch) { ch.parentElement = this; this.children.push(ch); return ch; },
    contains(n) { let c = n; while (c) { if (c === this) return true; c = c.parentElement; } return false; },
    closest(sel) {
      const parts = String(sel || "").split(",").map((s) => s.trim()).filter(Boolean);
      let cur = this;
      while (cur) {
        for (const p of parts) {
          if (p.startsWith("#") && cur.id === p.slice(1)) return cur;
          if (p.startsWith(".") && cur.classList.contains(p.slice(1))) return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const parts = String(sel || "").split(",").map((s) => s.trim()).filter(Boolean);
      const out = [];
      const walk = (n) => {
        for (const ch of n.children) {
          for (const p of parts) {
            if ((p.startsWith("#") && ch.id === p.slice(1)) || (p.startsWith(".") && ch.classList.contains(p.slice(1)))) {
              out.push(ch); break;
            }
          }
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
    addEventListener(t, fn) { if (!listeners.has(t)) listeners.set(t, []); listeners.get(t).push(fn); },
    removeEventListener(t, fn) { if (listeners.has(t)) listeners.set(t, listeners.get(t).filter((f) => f !== fn)); },
    dispatchEvent(ev) {
      ev.target = ev.target || this;
      let cur = this;
      while (cur) {
        for (const fn of (cur._listeners.get(ev.type) || [])) fn.call(cur, ev);
        if (!ev.bubbles) break;
        cur = cur.parentElement;
      }
      return !ev.defaultPrevented;
    },
    _listeners: listeners,
    focus() {},
    scrollIntoView() {},
  };
  if (id) byId.set(id, el);
  return el;
}

const rootCss = {};
const winListeners = new Map();
const sidebar = mkEl({ id: "sidebar", rect: { left: 0, top: 0, width: 250, height: 800, right: 250, bottom: 800 } });
sidebar.style.width = "250px";
rootCss["--sidebar-w"] = "250px";
const sidebarResizer = mkEl({
  id: "sidebarResizer",
  classes: ["sidebar-resizer"],
  rect: { left: 250, top: 40, width: 6, height: 700, right: 256, bottom: 740 },
});
sidebarResizer.setAttribute("role", "separator");

const searchPanel = mkEl({ id: "searchPanel", rect: { left: 260, top: 60, width: 600, height: 220, right: 860, bottom: 280 } });
searchPanel.style.height = "220px";
rootCss["--search-panel-h"] = "220px";
const searchPanelResizer = mkEl({
  id: "searchPanelResizer",
  classes: ["search-panel-resizer"],
  rect: { left: 260, top: 280, width: 600, height: 6, right: 860, bottom: 286 },
});
searchPanelResizer.setAttribute("role", "separator");

const snapshotList = mkEl({ id: "snapshotList", rect: { left: 8, top: 80, width: 240, height: 600, right: 248, bottom: 680 } });
const sec = mkEl({ classes: ["snap-folder"], dataset: { folder: "" } });
const snap1 = mkEl({ classes: ["snap"], draggable: true, dataset: { path: "C:\\snaps\\1.db" }, rect: { left: 12, top: 90, width: 230, height: 60, right: 242, bottom: 150 } });
const snap2 = mkEl({ classes: ["snap"], draggable: true, dataset: { path: "C:\\snaps\\2.db" }, rect: { left: 12, top: 160, width: 230, height: 60, right: 242, bottom: 220 } });
sec.appendChild(snap1);
sec.appendChild(snap2);
snapshotList.appendChild(sec);

const toastStack = mkEl({ id: "toastStack" });
const pointerLog = [];
let resizerShouldApply = true;
let dragStartX = 0;
let startSidebarW = 250;
sidebarResizer.addEventListener("pointerdown", (e) => {
  pointerLog.push({ x: e.clientX, y: e.clientY });
  dragStartX = e.clientX;
  startSidebarW = parseFloat(sidebar.style.width);
});
const onWinMove = (e) => {
  if (!dragStartX || !resizerShouldApply) return;
  const w = Math.max(180, Math.min(520, startSidebarW + (e.clientX - dragStartX)));
  sidebar.style.width = `${w}px`;
  sidebar._rect = { left: 0, top: 0, width: w, height: 800, right: w, bottom: 800 };
  rootCss["--sidebar-w"] = `${w}px`;
};
const onWinUp = () => { dragStartX = 0; };
winListeners.set("pointermove", [onWinMove]);
winListeners.set("pointerup", [onWinUp]);

let forceDetachOnScroll = false;
let canReacquire = false;
sidebarResizer.scrollIntoView = () => {
  if (forceDetachOnScroll) {
    sidebarResizer.isConnected = false;
    sidebarResizer._rect = { left: 0, top: 0, width: 0, height: 0, right: 0, bottom: 0 };
    if (canReacquire) {
      const fresh = mkEl({ id: "sidebarResizer", classes: ["sidebar-resizer"], rect: { left: 300, top: 40, width: 6, height: 700, right: 306, bottom: 740 } });
      fresh.setAttribute("role", "separator");
      fresh.addEventListener("pointerdown", (e) => {
        pointerLog.push({ x: e.clientX, y: e.clientY });
        dragStartX = e.clientX;
        startSidebarW = parseFloat(sidebar.style.width);
      });
      byId.set("sidebarResizer", fresh);
    }
  }
};

// 模拟异步保存失败并回滚 DOM 顺序 + 弹 error toast
let failOrderSave = false;
snapshotList.addEventListener("drop", async (e) => {
  e.preventDefault();
  // 乐观重排
  sec.children = [snap2, snap1];
  await ctx.state.api.set_snapshot_order(["C:\\snaps\\2.db", "C:\\snaps\\1.db"], "manual");
});

const ctx = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise, Error,
  parseFloat,
  setTimeout, clearTimeout,
  innerWidth: 1280,
  innerHeight: 800,
  LANG: "zh",
  state: {
    _settings: { snapshot_order: ["C:\\snaps\\1.db", "C:\\snaps\\2.db"] },
    api: {
      set_snapshot_order: async () => {
        await new Promise((r) => setTimeout(r, 25));
        if (failOrderSave) {
          sec.children = [snap1, snap2];
          const errToast = mkEl({ classes: ["toast", "error"], text: "保存快照顺序失败" });
          toastStack.appendChild(errToast);
          return { error: "disk full" };
        }
        return { ok: true };
      },
    },
  },
  wsmcEvents: { on: () => {} },
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
  CSS: { supports: () => false },
  Event: function (t) { this.type = t; this.preventDefault = () => { this.defaultPrevented = true; }; },
  addEventListener: () => {},
  removeEventListener: () => {},
  dispatchEvent: (ev) => {
    for (const fn of (winListeners.get(ev.type) || [])) fn(ev);
    return true;
  },
  document: {
    documentElement: {
      getAttribute: () => "light",
      style: {
        getPropertyValue: (k) => rootCss[k] || "",
        setProperty: (k, v) => { rootCss[k] = String(v); },
        removeProperty: (k) => { delete rootCss[k]; },
      },
    },
    body: mkEl({ tag: "BODY" }),
    getElementById: (id) => byId.get(id) || null,
    querySelectorAll: (sel) => {
      if (String(sel).includes(".rd-cselect-menu") || String(sel).includes("dialog[open]")) return [];
      return [sidebarResizer, searchPanelResizer, snap1, snap2];
    },
    querySelector: () => null,
    addEventListener: () => {},
    removeEventListener: () => {},
    hasFocus: () => true,
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
vm.runInContext(aiSrc, ctx);

(async () => {
  // 1) 分隔条有效拖拽 -> ok: true
  const rOk = await ctx.wsmcAiUi.executeSteps([{ action: "drag", id: "sidebarResizer", dx: 40, dy: 0, wait_ms: 10 }]);
  assert.equal(rOk.ok, true, JSON.stringify(rOk));
  assert.equal(sidebar.style.width, "290px");

  // 2) 分隔条未达极值且纹丝不动（例如 searchPanelResizer 没有绑定有效响应）-> 必须报 drag_no_effect 而非假成功
  const rSearchNoop = await ctx.wsmcAiUi.executeSteps([{ action: "drag", id: "searchPanelResizer", dx: 0, dy: 80, wait_ms: 10 }]);
  assert.equal(rSearchNoop.ok, false);
  assert.equal(rSearchNoop.results[0].error, "drag_no_effect");

  resizerShouldApply = false;
  const rSideNoop = await ctx.wsmcAiUi.executeSteps([{ action: "drag", id: "sidebarResizer", dx: 40, dy: 0, wait_ms: 10 }]);
  assert.equal(rSideNoop.ok, false);
  assert.equal(rSideNoop.results[0].error, "drag_no_effect");

  // 3) 处于最小边界(180px)继续左拖允许通过
  sidebar.style.width = "180px";
  sidebar._rect = { left: 0, top: 0, width: 180, height: 800, right: 180, bottom: 800 };
  rootCss["--sidebar-w"] = "180px";
  const rBoundary = await ctx.wsmcAiUi.executeSteps([{ action: "drag", id: "sidebarResizer", dx: -40, dy: 0, wait_ms: 10 }]);
  assert.equal(rBoundary.ok, true, JSON.stringify(rBoundary));
  resizerShouldApply = true;
  sidebar.style.width = "250px";
  sidebar._rect = { left: 0, top: 0, width: 250, height: 800, right: 250, bottom: 800 };
  rootCss["--sidebar-w"] = "250px";

  // 4) 目标脱离 DOM 且无法重查 -> 报 target_detached，绝不回退窗口中心 (640, 400)
  pointerLog.length = 0;
  sidebarResizer._rect = { left: 250, top: 1200, width: 6, height: 700, right: 256, bottom: 1900 };
  forceDetachOnScroll = true;
  canReacquire = false;
  const rDetachFail = await ctx.wsmcAiUi.executeSteps([{ action: "drag", id: "sidebarResizer", dx: 40, dy: 0, wait_ms: 10 }]);
  assert.equal(rDetachFail.ok, false);
  assert.equal(rDetachFail.results[0].error, "target_detached");
  assert.equal(pointerLog.length, 0, "脱离 DOM 后不得从窗口中心发起拖拽");

  // 5) 脱离后可按 id 重新定位到新坐标 (left=300) -> 应从新位置(303)拖拽而非窗口中心(640)
  canReacquire = true;
  byId.set("sidebarResizer", sidebarResizer);
  sidebarResizer.isConnected = true;
  sidebarResizer._rect = { left: 250, top: 1200, width: 6, height: 700, right: 256, bottom: 1900 };
  const rReacq = await ctx.wsmcAiUi.executeSteps([{ action: "drag", id: "sidebarResizer", dx: 40, dy: 0, wait_ms: 10 }]);
  assert.equal(rReacq.ok, true, JSON.stringify(rReacq));
  assert.equal(pointerLog.length, 1);
  assert.equal(pointerLog[0].x, 303);

  // 6) 新版快照卡片拖拽异步持久化回滚 -> 必须识别回滚报错 drag_no_effect
  failOrderSave = true;
  const rRollback = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", path: "C:\\snaps\\1.db", to_path: "C:\\snaps\\2.db", position: "after", wait_ms: 10 },
  ]);
  assert.equal(rRollback.ok, false, "异步持久化回滚不得返回 ok:true");
  assert.equal(rRollback.results[0].error, "drag_no_effect");

  failOrderSave = false;
  toastStack.children = [];
  const rPersistOk = await ctx.wsmcAiUi.executeSteps([
    { action: "drag", path: "C:\\snaps\\1.db", to_path: "C:\\snaps\\2.db", position: "after", wait_ms: 10 },
  ]);
  assert.equal(rPersistOk.ok, true, JSON.stringify(rPersistOk));

  console.log("AI_DRAG_DETACH_AND_NO_EFFECT_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_DRAG_DETACH_AND_NO_EFFECT_OK" in proc.stdout


def test_frontend_ai_snapshot_elements_columns_and_preheat_input():
    """验证 #10 语义快照完整性（文件夹折叠去重、备注、常态透明图钉、顶部下拉候选、定制胶囊单选）、#13 columns 左右主从分栏与 #15 搜索预热只读轮询兼容。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js unavailable")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const aiSrc = fs.readFileSync(path.join(root, "web_shared/js/ai_collab.js"), "utf8");
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");

const byId = new Map();
function mkClassList(init = []) {
  const set = new Set(init);
  return {
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    toggle: (x, f) => { const n = f === undefined ? !set.has(x) : !!f; if (n) set.add(x); else set.delete(x); return n; },
    contains: (x) => set.has(x),
  };
}
function mkEl({ id = "", tag = "DIV", type = "", name = "", value = "", classes = [], rect = null, dataset = {}, text = "", attrs = {} } = {}) {
  const listeners = new Map();
  const _attrs = Object.assign({}, attrs);
  const el = {
    id,
    tagName: tag.toUpperCase(),
    type,
    name,
    value,
    checked: false,
    hidden: false,
    disabled: false,
    readOnly: false,
    isConnected: true,
    classList: mkClassList(classes),
    dataset: Object.assign({}, dataset),
    style: {},
    parentElement: null,
    children: [],
    textContent: text,
    innerText: text,
    title: "",
    _rect: rect || { left: 10, top: 10, width: 120, height: 28, right: 130, bottom: 38 },
    getBoundingClientRect() { return this._rect; },
    setAttribute(k, v) { _attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(_attrs, k) ? _attrs[k] : null; },
    removeAttribute(k) { delete _attrs[k]; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(_attrs, k); },
    appendChild(ch) { ch.parentElement = this; this.children.push(ch); return ch; },
    contains(n) { let c = n; while (c) { if (c === this) return true; c = c.parentElement; } return false; },
    closest(sel) {
      const parts = String(sel || "").split(",").map((s) => s.trim()).filter(Boolean);
      const matchSimple = (node, expr) => {
        const toks = expr.match(/(#[A-Za-z0-9_-]+|\.[A-Za-z0-9_-]+|\[[A-Za-z0-9_-]+\]|[A-Za-z0-9_-]+)/g) || [];
        if (!toks.length) return false;
        for (const t of toks) {
          if (t.startsWith("#") && node.id !== t.slice(1)) return false;
          else if (t.startsWith(".") && !node.classList.contains(t.slice(1))) return false;
          else if (t.startsWith("[") && !node.hasAttribute(t.slice(1, -1))) return false;
          else if (!t.startsWith("#") && !t.startsWith(".") && !t.startsWith("[") && t.toUpperCase() !== node.tagName) return false;
        }
        return true;
      };
      let cur = this;
      while (cur) {
        for (const p of parts) { if (matchSimple(cur, p)) return cur; }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const parts = String(sel || "").split(",").map((s) => s.trim()).filter(Boolean);
      const matchOne = (ch, p) => {
        if (p.includes("input[type=\"radio\"]") || p.includes("input[type='radio']")) {
          return ch.tagName === "INPUT" && ch.type === "radio";
        }
        const toks = p.match(/(#[A-Za-z0-9_-]+|\.[A-Za-z0-9_-]+|\[[A-Za-z0-9_-]+\]|[A-Za-z0-9_-]+)/g) || [];
        if (!toks.length) return false;
        for (const t of toks) {
          if (t.startsWith("#") && ch.id !== t.slice(1)) return false;
          else if (t.startsWith(".") && !ch.classList.contains(t.slice(1))) return false;
          else if (t.startsWith("[") && !ch.hasAttribute(t.slice(1, -1))) return false;
          else if (!t.startsWith("#") && !t.startsWith(".") && !t.startsWith("[") && t.toUpperCase() !== ch.tagName) return false;
        }
        return true;
      };
      const out = [];
      const walk = (n) => {
        for (const ch of n.children) {
          for (const p of parts) { if (matchOne(ch, p)) { out.push(ch); break; } }
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
    addEventListener(t, fn) { if (!listeners.has(t)) listeners.set(t, []); listeners.get(t).push(fn); },
    dispatchEvent(ev) {
      ev.target = ev.target || this;
      this._events = this._events || [];
      this._events.push(ev.type);
      for (const fn of (listeners.get(ev.type) || [])) fn.call(this, ev);
      return true;
    },
    click() {
      this._clicked = (this._clicked || 0) + 1;
      if (typeof this.onclick === "function") this.onclick({ type: "click", target: this, preventDefault() {}, stopPropagation() {} });
      for (const fn of (listeners.get("click") || [])) fn.call(this, { type: "click", target: this, preventDefault() {}, stopPropagation() {} });
    },
    focus() { this._focused = true; },
    scrollIntoView() {},
  };
  if (id) byId.set(id, el);
  return el;
}

// 1) 文件夹头与内层折叠按钮、卡片备注、常态透明图钉、折叠夹内图钉
const snapshotList = mkEl({ id: "snapshotList", rect: { left: 0, top: 40, width: 260, height: 700, right: 260, bottom: 740 } });
const folderOpen = mkEl({ classes: ["snap-folder"], dataset: { folder: "工作区" } });
const folderHead = mkEl({ classes: ["snap-folder-head"], text: "工作区 1 项" });
const folderToggle = mkEl({ tag: "BUTTON", classes: ["snap-folder-toggle", "is-open"], text: "工作区 1 项", attrs: { "aria-expanded": "true" } });
let folderClicked = 0;
folderToggle.onclick = () => { folderClicked += 1; };
folderHead.appendChild(folderToggle);
const folderBody = mkEl({ classes: ["snap-folder-body"] });
const cardVis = mkEl({ classes: ["snap"], dataset: { path: "C:\\snaps\\vis.db" }, rect: { left: 8, top: 80, width: 240, height: 80, right: 248, bottom: 160 } });
const pinVis = mkEl({ id: "pinVisBtn", tag: "BUTTON", classes: ["snap-pin"], attrs: { "aria-pressed": "false" }, rect: { left: 220, top: 84, width: 20, height: 20, right: 240, bottom: 104 } });
pinVis.title = "置顶快照";
let pinHovered = false;
cardVis.addEventListener("mouseenter", () => { pinHovered = true; });
let pinClicked = 0;
pinVis.onclick = () => { pinClicked += 1; };
const noteVis = mkEl({ id: "noteVisEl", classes: ["snap-note"], text: "升级前备份", attrs: { role: "button" } });
cardVis.appendChild(pinVis);
cardVis.appendChild(noteVis);
folderBody.appendChild(cardVis);
folderOpen.appendChild(folderHead);
folderOpen.appendChild(folderBody);

const folderClosed = mkEl({ classes: ["snap-folder"], dataset: { folder: "归档" } });
const folderBodyCollapsed = mkEl({ classes: ["snap-folder-body", "is-collapsed"] });
const cardHidden = mkEl({ classes: ["snap"], dataset: { path: "C:\\snaps\\hid.db" } });
const pinHidden = mkEl({ id: "pinHiddenBtn", tag: "BUTTON", classes: ["snap-pin"] });
pinHidden.title = "置顶快照";
cardHidden.appendChild(pinHidden);
folderBodyCollapsed.appendChild(cardHidden);
folderClosed.appendChild(folderBodyCollapsed);
snapshotList.appendChild(folderOpen);
snapshotList.appendChild(folderClosed);

// 2) 顶部基准/当前下拉列表 #dropdown，以及弹窗内触发场景
const dropdown = mkEl({ id: "dropdown", classes: ["dropdown"] });
const ddItem1 = mkEl({ classes: ["dd-item", "is-current-old"], text: "2026-12-08 · C:\\" });
let ddPicked = 0;
ddItem1.onclick = () => { ddPicked += 1; };
dropdown.appendChild(ddItem1);
const linkFindOverlay = mkEl({ id: "linkFindOverlay", classes: ["overlay", "hidden"] });

// 3) 定制胶囊单选框（原生 radio opacity:0 & rect 0x0）
const schedRadioGroup = mkEl({ classes: ["migrate-radio-group", "is-row"] });
const lblTime = mkEl({ id: "lblSchedTime", tag: "LABEL", classes: ["migrate-radio"], text: "定时执行", rect: { left: 100, top: 200, width: 90, height: 28, right: 190, bottom: 228 } });
const radTime = mkEl({ id: "radSchedTime", tag: "INPUT", type: "radio", name: "schedKindRadio", value: "time", rect: { left: 0, top: 0, width: 0, height: 0, right: 0, bottom: 0 } });
radTime.checked = true;
lblTime.appendChild(radTime);
const lblFree = mkEl({ id: "lblSchedFree", tag: "LABEL", classes: ["migrate-radio"], text: "剩余空间低于阈值", rect: { left: 200, top: 200, width: 130, height: 28, right: 330, bottom: 228 } });
const radFree = mkEl({ id: "radSchedFree", tag: "INPUT", type: "radio", name: "schedKindRadio", value: "free_below", rect: { left: 0, top: 0, width: 0, height: 0, right: 0, bottom: 0 } });
lblFree.appendChild(radFree);
schedRadioGroup.appendChild(lblTime);
schedRadioGroup.appendChild(lblFree);

// 4) columns 左右主从分栏 #v2MillerWrap (#tree display:none)
const tree = mkEl({ id: "tree" });
tree.style.display = "none";
const v2MillerWrap = mkEl({ id: "v2MillerWrap", classes: ["v2-miller-wrap"] });
const v2MillerLeft = mkEl({ id: "v2MillerLeft", rect: { left: 260, top: 80, width: 220, height: 600, right: 480, bottom: 680 } });
const v2MillerRight = mkEl({ id: "v2MillerRight", rect: { left: 480, top: 80, width: 520, height: 600, right: 1000, bottom: 680 } });
const mLeftRoot = mkEl({ tag: "BUTTON", classes: ["v2-miller-item"], dataset: { path: "" }, rect: { left: 264, top: 88, width: 210, height: 30, right: 474, bottom: 118 } });
mLeftRoot.appendChild(mkEl({ tag: "SPAN", classes: ["v2-miller-item-name"], text: "C:\\" }));
mLeftRoot.appendChild(mkEl({ tag: "SPAN", classes: ["v2-miller-item-val"], text: "+907.5 MB" }));
const mLeftUsers = mkEl({ tag: "BUTTON", classes: ["v2-miller-item", "is-selected"], dataset: { path: "Users" }, rect: { left: 264, top: 122, width: 210, height: 30, right: 474, bottom: 152 } });
mLeftUsers.appendChild(mkEl({ tag: "SPAN", classes: ["v2-miller-item-name"], text: "Users" }));
mLeftUsers.appendChild(mkEl({ tag: "SPAN", classes: ["v2-miller-item-val"], text: "+794.4 MB" }));
let mUsersClicked = 0;
mLeftUsers.onclick = () => { mUsersClicked += 1; };
v2MillerLeft.appendChild(mLeftRoot);
v2MillerLeft.appendChild(mLeftUsers);

const mRightHeadPath = mkEl({ classes: ["v2-miller-head-path"], text: "Users" });
const mRightNode = mkEl({ classes: ["node", "dir", "is-selected"], dataset: { path: "Users\\666" }, rect: { left: 486, top: 120, width: 480, height: 32, right: 966, bottom: 152 } });
mRightNode.appendChild(mkEl({ tag: "SPAN", classes: ["node-name"], text: "666" }));
mRightNode.appendChild(mkEl({ tag: "SPAN", classes: ["delta-val"], text: "+794.4 MB" }));
v2MillerRight.appendChild(mRightHeadPath);
v2MillerRight.appendChild(mRightNode);
v2MillerWrap.appendChild(v2MillerLeft);
v2MillerWrap.appendChild(v2MillerRight);

// 5) 搜索框预热窗口期 readOnly 与普通 readOnly
const treeSearchWrap = mkEl({ id: "treeSearchWrap", classes: ["is-open", "is-preheating"] });
const treeSearchInput = mkEl({ id: "treeSearchInput", tag: "INPUT", type: "text", classes: ["is-preheating"] });
treeSearchInput.readOnly = true;
treeSearchWrap.appendChild(treeSearchInput);
const plainReadonlyInput = mkEl({ id: "plainReadonly", tag: "INPUT", type: "text" });
plainReadonlyInput.readOnly = true;

const allDom = [
  folderHead, folderToggle, cardVis, pinVis, noteVis, pinHidden,
  ddItem1, lblTime, radTime, lblFree, radFree,
  mLeftRoot, mLeftUsers, mRightNode, treeSearchInput, plainReadonlyInput,
];

const ctx = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise, Error,
  setTimeout, clearTimeout,
  innerWidth: 1280,
  innerHeight: 800,
  LANG: "zh",
  state: {
    compared: true,
    searchPreheat: "started",
    _pathNodeMap: {
      "users": { path: "Users", delta: 832988774, new_size: 2000000000 },
      "users\\666": { path: "Users\\666", delta: 832988774, new_size: 2000000000 },
    },
  },
  wsmcEvents: { on: () => {} },
  getComputedStyle: (el) => {
    if (el === pinVis || el === pinHidden || el === radTime || el === radFree) {
      return { display: "block", visibility: "visible", opacity: "0" };
    }
    return { display: "block", visibility: "visible", opacity: "1" };
  },
  CSS: { supports: () => false },
  Event: function (t) { this.type = t; this.preventDefault = () => { this.defaultPrevented = true; }; },
  document: {
    documentElement: { getAttribute: () => "light" },
    body: mkEl({ tag: "BODY" }),
    getElementById: (id) => byId.get(id) || null,
    querySelectorAll: (sel) => {
      if (String(sel).includes(".rd-cselect-menu")) return [];
      if (String(sel).includes("dialog[open]")) return [];
      return allDom;
    },
    querySelector: () => null,
    addEventListener: () => {},
    removeEventListener: () => {},
    hasFocus: () => true,
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
vm.runInContext(aiSrc, ctx);

(async () => {
  const snap = ctx.wsmcAiUi.collectSnapshot({ maxElements: 160 });

  // 验证 #10：文件夹头只暴露内层 folder-toggle 不重复
  const toggles = snap.elements.filter((e) => e.role === "folder-toggle");
  const headers = snap.elements.filter((e) => e.role === "folder-header");
  assert.equal(toggles.length, 1);
  assert.equal(headers.length, 0, "有内层折叠按钮时不得再暴露外层 folder-header 造成歧义");
  assert.equal(toggles[0].expanded, true);

  // 验证 #10：备注区与下拉列表暴露
  const notes = snap.elements.filter((e) => e.role === "snapshot-note");
  assert.equal(notes.length, 1);
  assert.equal(notes[0].label, "升级前备份");
  assert.equal(notes[0].path, "C:\\snaps\\vis.db");

  const ddOpts = snap.elements.filter((e) => e.role === "snapshot-option");
  assert.equal(ddOpts.length, 1);
  assert.equal(ddOpts[0].selected, true);

  // 验证 #10：可见卡片的常态透明图钉被暴露且可触发悬停+点击；折叠夹内图钉仍被屏蔽
  const pins = snap.elements.filter((e) => e.role === "snapshot-pin");
  assert.equal(pins.length, 1);
  assert.equal(pins[0].id, "pinVisBtn");
  const rPin = await ctx.wsmcAiUi.executeSteps([{ action: "click", ref: pins[0].ref, wait_ms: 10 }]);
  assert.equal(rPin.ok, true);
  assert.equal(pinHovered, true, "点击常态透明图钉前应派发悬停显现");
  assert.equal(pinClicked, 1);

  // 验证 #10：模态框打开时仍可点击挂载于 body 的 #dropdown 候选
  linkFindOverlay.classList.remove("hidden");
  const snapInModal = ctx.wsmcAiUi.collectSnapshot({ maxElements: 160 });
  const modalDdOpt = snapInModal.elements.find((e) => e.role === "snapshot-option");
  assert.ok(modalDdOpt, "模态框打开时可见的 #dropdown 候选仍需暴露");
  const rDdClick = await ctx.wsmcAiUi.executeSteps([{ action: "click", ref: modalDdOpt.ref, wait_ms: 10 }]);
  assert.equal(rDdClick.ok, true, JSON.stringify(rDdClick));
  assert.equal(ddPicked, 1);
  linkFindOverlay.classList.add("hidden");

  // 验证 #10：定制胶囊单选框（原生 input opacity:0, 0x0）通过宿主清晰暴露并可切换选中
  const snapAfterModal = ctx.wsmcAiUi.collectSnapshot({ maxElements: 160 });
  const radios = snapAfterModal.elements.filter((e) => e.role === "radio");
  assert.equal(radios.length, 2);
  const radFreeItem = radios.find((e) => e.value === "free_below");
  assert.ok(radFreeItem && radFreeItem.checked === false && radFreeItem.label === "剩余空间低于阈值");
  const rRadClick = await ctx.wsmcAiUi.executeSteps([{ action: "click", ref: radFreeItem.ref, wait_ms: 10 }]);
  assert.equal(rRadClick.ok, true);
  assert.equal(radFree.checked, true, "点击胶囊单选框必须同步切换内部原生 radio 状态");

  // 验证 #13：columns 左右主从分栏 visible_tree_rows 采集与按 path 点击
  assert.equal(snap.focus.tree_style, "columns");
  assert.equal(snap.focus.miller_current_path, "Users");
  assert.equal(snap.focus.visible_tree_rows.length, 3);
  const masterRow = snap.focus.visible_tree_rows.find((r) => r.pane === "master" && r.path === "Users");
  const detailRow = snap.focus.visible_tree_rows.find((r) => r.pane === "detail" && r.path === "Users\\666");
  assert.ok(masterRow && masterRow.name === "Users" && masterRow.val_text === "+794.4 MB" && masterRow.selected === true);
  assert.ok(detailRow && detailRow.name === "666" && detailRow.val_text === "+794.4 MB" && detailRow.delta === 832988774);
  const rMillerClick = await ctx.wsmcAiUi.executeSteps([{ action: "click", path: "Users", wait_ms: 10 }]);
  assert.equal(rMillerClick.ok, true);
  assert.equal(mUsersClicked, 1);

  // 验证 #15：普通 readonly 输入框立即报错；预热中搜索框等待解除 readonly 后成功输入
  const rPlainRo = await ctx.wsmcAiUi.executeSteps([{ action: "input", id: "plainReadonly", text: "abc", wait_ms: 10 }]);
  assert.equal(rPlainRo.ok, false);
  assert.equal(rPlainRo.results[0].error, "target_readonly");

  setTimeout(() => {
    treeSearchInput.readOnly = false;
    treeSearchInput.classList.remove("is-preheating");
    treeSearchWrap.classList.remove("is-preheating");
    ctx.state.searchPreheat = "ready";
  }, 110);
  const rPreheatOk = await ctx.wsmcAiUi.executeSteps([
    { action: "input", id: "treeSearchInput", text: "System32", preheat_wait_ms: 800, wait_ms: 10 },
  ]);
  assert.equal(rPreheatOk.ok, true, JSON.stringify(rPreheatOk));
  assert.equal(treeSearchInput.value, "System32");

  // 预热超时尚未解除 readonly 仍明确报错 target_readonly
  treeSearchInput.readOnly = true;
  treeSearchInput.classList.add("is-preheating");
  ctx.state.searchPreheat = "started";
  const rPreheatTimeout = await ctx.wsmcAiUi.executeSteps([
    { action: "input", id: "treeSearchInput", text: "Temp", preheat_wait_ms: 70, wait_ms: 10 },
  ]);
  assert.equal(rPreheatTimeout.ok, false);
  assert.equal(rPreheatTimeout.results[0].error, "target_readonly");

  console.log("AI_SNAPSHOT_STYLE_E_AND_PREHEAT_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_SNAPSHOT_STYLE_E_AND_PREHEAT_OK" in proc.stdout


def test_frontend_ai_collab_skeleton_welcome_schedule_and_auto_tag():
    """验证 AI 协同引擎：过滤启动骨架屏、识别新版欢迎弹窗、计划任务双页签与停止按钮，以及快照卡片 定时 #N 入口。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const repo = process.env.WSMC_REPO_ROOT;
const i18nSrc = fs.readFileSync(path.join(repo, "web_shared/js/i18n.js"), "utf8");
const aiSrc = fs.readFileSync(path.join(repo, "web_shared/js/ai_collab.js"), "utf8");

function mkClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    toggle: (x, force) => {
      if (force === undefined) {
        if (set.has(x)) { set.delete(x); return false; }
        set.add(x); return true;
      }
      if (force) set.add(x); else set.delete(x);
      return !!force;
    },
    contains: (x) => set.has(x),
  };
}

const byId = new Map();
function mkEl({ id = "", tag = "DIV", classes = [], text = "", rect = null, attrs = {}, dataset = {} } = {}) {
  const attrMap = Object.assign({}, attrs);
  const listeners = new Map();
  let el;
  el = {
    id,
    tagName: tag.toUpperCase(),
    hidden: false,
    disabled: false,
    open: false,
    innerText: text,
    textContent: text,
    title: "",
    dataset: Object.assign({}, dataset),
    style: { setProperty: () => {} },
    classList: mkClassList(classes),
    children: [],
    parentElement: null,
    onclick: null,
    setAttribute: (k, v) => { attrMap[k] = String(v); },
    getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrMap, k) ? attrMap[k] : ""),
    hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrMap, k),
    removeAttribute: (k) => { delete attrMap[k]; },
    appendChild: (c) => {
      c.parentElement = el;
      el.children.push(c);
      return c;
    },
    closest: (sel) => {
      const parts = String(sel).split(",").map((s) => s.trim());
      let cur = el;
      while (cur) {
        for (const p of parts) {
          if (p.startsWith("#") && cur.id === p.slice(1)) return cur;
          if (p.startsWith(".") && cur.classList.contains(p.slice(1))) return cur;
          if (p === "[hidden]" && cur.hidden) return cur;
          if (p === "[aria-hidden='true']" && cur.getAttribute("aria-hidden") === "true") return cur;
          if (p === "dialog" && cur.tagName === "DIALOG") return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector: (sel) => {
      const list = el.querySelectorAll(sel);
      return list[0] || null;
    },
    querySelectorAll: (sel) => {
      const parts = String(sel).split(",").map((s) => s.trim());
      const out = [];
      const matchOne = (node, p) => {
        if (p === "button" && node.tagName === "BUTTON") return true;
        if (p === "[role='tab']" && node.getAttribute("role") === "tab") return true;
        if (p === "[role='tab'][aria-selected='true']" && node.getAttribute("role") === "tab" && node.getAttribute("aria-selected") === "true") return true;
        if (p === "h2" && node.tagName === "H2") return true;
        if (p === "h3" && node.tagName === "H3") return true;
        if (p.startsWith(".") && node.classList.contains(p.slice(1))) return true;
        if (p === ".snap-auto-tag[data-run-id]" && node.classList.contains("snap-auto-tag") && node.hasAttribute("data-run-id")) return true;
        return false;
      };
      const walk = (n) => {
        for (const c of n.children) {
          if (parts.some((p) => matchOne(c, p))) out.push(c);
          walk(c);
        }
      };
      walk(el);
      return out;
    },
    getBoundingClientRect: () => rect || { top: 40, left: 40, right: 200, bottom: 72, width: 160, height: 32 },
    scrollIntoView: () => {},
    focus: () => {},
    click: () => {
      const ev = { target: el, preventDefault: () => {}, stopPropagation: () => {} };
      if (typeof el.onclick === "function") el.onclick(ev);
      for (const fn of listeners.get("click") || []) fn(ev);
    },
    addEventListener: (ev, fn) => {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    removeEventListener: () => {},
    dispatchEvent: () => {},
  };
  if (id) byId.set(id, el);
  return el;
}

// 1) 启动骨架屏（aria-hidden="true"）及其伪卡片/伪按钮，绝不可混入 AI 快照
const bootSkeleton = mkEl({ id: "bootSkeleton", classes: ["boot-skeleton"], attrs: { "aria-hidden": "true" } });
const skelCard = mkEl({ classes: ["snap", "snap-skeleton"], text: "占位卡片" });
const skelBtn = mkEl({ tag: "BUTTON", text: "骨架内假按钮" });
skelCard.appendChild(skelBtn);
bootSkeleton.appendChild(skelCard);

// 2) 真实快照卡片 + 定时 #12 可点击跳转徽章
const realSnap = mkEl({
  classes: ["snap"],
  dataset: { path: "C:\\snaps\\auto_12.dbz" },
  rect: { top: 100, left: 16, right: 240, bottom: 170, width: 224, height: 70 },
});
const autoTagBtn = mkEl({
  id: "autoTag12",
  tag: "BUTTON",
  classes: ["snap-auto-tag"],
  text: "定时 #12",
  attrs: { "data-run-id": "12" },
  dataset: { runId: "12" },
  rect: { top: 108, left: 120, right: 184, bottom: 128, width: 64, height: 20 },
});
let jumpedRunId = 0;
autoTagBtn.onclick = () => { jumpedRunId = 12; };
realSnap.appendChild(autoTagBtn);

// 3) 新版欢迎弹窗 #v2WelcomeOverlay
const v2WelcomeOverlay = mkEl({ id: "v2WelcomeOverlay", classes: ["overlay", "hidden"] });
const v2WelcomeTitle = mkEl({ tag: "H2", classes: ["v2-welcome-title"], text: "欢迎体验新版界面" });
const v2WelcomeSettingsBtn = mkEl({ id: "v2WelcomeGoSettingsBtn", tag: "BUTTON", classes: ["btn-primary"], text: "前往设置" });
const v2WelcomeOkBtn = mkEl({ id: "v2WelcomeGotItBtn", tag: "BUTTON", classes: ["btn-ghost"], text: "知道了" });
let welcomeGoSettingsClicks = 0;
v2WelcomeSettingsBtn.onclick = () => { welcomeGoSettingsClicks += 1; };
v2WelcomeOverlay.appendChild(v2WelcomeTitle);
v2WelcomeOverlay.appendChild(v2WelcomeSettingsBtn);
v2WelcomeOverlay.appendChild(v2WelcomeOkBtn);

// 4) 自动扫描任务弹窗 #scheduleOverlay（任务列表 / 触发历史切页 + 停止扫描按钮）
const scheduleOverlay = mkEl({ id: "scheduleOverlay", classes: ["overlay", "hidden"] });
const schedTitle = mkEl({ tag: "H2", classes: ["settings-title"], text: "自动扫描任务" });
const tabTasks = mkEl({ id: "schedTabTasks", tag: "BUTTON", text: "任务列表", attrs: { role: "tab", "aria-selected": "true" } });
const tabHistory = mkEl({ id: "schedTabHistory", tag: "BUTTON", text: "触发历史", attrs: { role: "tab", "aria-selected": "false" } });
const stopScanBtn = mkEl({ id: "schedStopRunBtn", tag: "BUTTON", classes: ["btn-ghost", "sched-stop-btn"], text: "停止扫描" });
let switchedHistory = 0;
let stoppedRun = 0;
tabHistory.onclick = () => {
  switchedHistory += 1;
  tabTasks.setAttribute("aria-selected", "false");
  tabHistory.setAttribute("aria-selected", "true");
};
stopScanBtn.onclick = () => { stoppedRun += 1; };
scheduleOverlay.appendChild(schedTitle);
scheduleOverlay.appendChild(tabTasks);
scheduleOverlay.appendChild(tabHistory);
scheduleOverlay.appendChild(stopScanBtn);

const rootCandidates = [bootSkeleton, skelCard, skelBtn, realSnap, autoTagBtn];

const ctx = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise, Error,
  setTimeout, clearTimeout,
  innerWidth: 1280,
  innerHeight: 800,
  LANG: "zh",
  state: { compared: false },
  wsmcEvents: { on: () => {} },
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
  CSS: { supports: () => false },
  Event: function (t) { this.type = t; this.preventDefault = () => {}; },
  document: {
    documentElement: { getAttribute: () => "light" },
    body: mkEl({ tag: "BODY" }),
    getElementById: (id) => byId.get(id) || null,
    querySelectorAll: (sel) => {
      if (String(sel).includes(".rd-cselect-menu")) return [];
      if (String(sel).includes("dialog[open]")) return [];
      return rootCandidates;
    },
    querySelector: () => null,
    addEventListener: () => {},
    removeEventListener: () => {},
    hasFocus: () => true,
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
vm.runInContext(aiSrc, ctx);

(async () => {
  // 验证 1：主页面快照绝不包含骨架屏及其子元素，且准确暴露 定时 #12 入口
  const mainSnap = ctx.wsmcAiUi.collectSnapshot({ maxElements: 100 });
  assert.equal(mainSnap.elements.some((e) => e.label.includes("骨架") || e.label.includes("占位")), false, "骨架屏元素不得混入 AI 快照");
  const autoTag = mainSnap.elements.find((e) => e.role === "snapshot-auto-tag");
  assert.ok(autoTag, "应暴露快照卡片 定时 #12 入口");
  assert.equal(autoTag.label, "定时 #12");
  assert.equal(autoTag.run_id, 12);
  assert.equal(autoTag.path, "C:\\snaps\\auto_12.dbz");
  const rJump = await ctx.wsmcAiUi.executeSteps([{ action: "click", ref: autoTag.ref, wait_ms: 5 }]);
  assert.equal(rJump.ok, true);
  assert.equal(jumpedRunId, 12);

  // 验证 2：新版欢迎弹窗可被识别且两个按钮均可正常点击（无高危误拦）
  v2WelcomeOverlay.classList.remove("hidden");
  const welcomeSnap = ctx.wsmcAiUi.collectSnapshot({ maxElements: 100 });
  assert.equal(welcomeSnap.context.active_modal && welcomeSnap.context.active_modal.id, "v2WelcomeOverlay");
  assert.equal(welcomeSnap.context.active_modal.title, "欢迎体验新版界面");
  const goSet = welcomeSnap.elements.find((e) => e.id === "v2WelcomeGoSettingsBtn");
  const gotIt = welcomeSnap.elements.find((e) => e.id === "v2WelcomeGotItBtn");
  assert.ok(goSet && !goSet.protected_confirm);
  assert.ok(gotIt && !gotIt.protected_confirm);
  const rGoSet = await ctx.wsmcAiUi.executeSteps([{ action: "click", ref: goSet.ref, wait_ms: 5 }]);
  assert.equal(rGoSet.ok, true);
  assert.equal(welcomeGoSettingsClicks, 1);
  v2WelcomeOverlay.classList.add("hidden");

  // 验证 3：自动扫描任务双页签与停止扫描按钮均可识别并交互
  scheduleOverlay.classList.remove("hidden");
  const schedSnap = ctx.wsmcAiUi.collectSnapshot({ maxElements: 100 });
  assert.equal(schedSnap.context.active_modal && schedSnap.context.active_modal.id, "scheduleOverlay");
  const histTab = schedSnap.elements.find((e) => e.id === "schedTabHistory");
  const stopBtn = schedSnap.elements.find((e) => e.id === "schedStopRunBtn");
  assert.ok(histTab && histTab.role === "tab" && !histTab.selected);
  assert.ok(stopBtn && !stopBtn.protected_confirm);
  const rSched = await ctx.wsmcAiUi.executeSteps([
    { action: "click", ref: histTab.ref, wait_ms: 5 },
    { action: "click", ref: stopBtn.ref, wait_ms: 5 },
  ]);
  assert.equal(rSched.ok, true);
  assert.equal(switchedHistory, 1);
  assert.equal(stoppedRun, 1);

  console.log("AI_SKELETON_WELCOME_SCHED_AUTO_TAG_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_SKELETON_WELCOME_SCHED_AUTO_TAG_OK" in proc.stdout


def test_frontend_shared_bridge_welcome_skeleton_and_schedule_toast():
    """验证共用层：backend_client 新接口与 SSE、骨架屏兜底卸载、欢迎弹窗仅 v2 触发、计划任务 Toast 与去 AI 味 DOM。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const repo = process.env.WSMC_REPO_ROOT;
const load = (rel) => fs.readFileSync(path.join(repo, rel), "utf8");

const fetchCalls = [];
const sseListeners = new Set();

function mkClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    toggle: (x, force) => {
      if (force === undefined) {
        if (set.has(x)) { set.delete(x); return false; }
        set.add(x); return true;
      }
      if (force) set.add(x); else set.delete(x);
      return !!force;
    },
    contains: (x) => set.has(x),
  };
}

function mkNode(tag = "DIV", id = "", classes = []) {
  const listeners = new Map();
  let node;
  node = {
    id,
    tagName: tag.toUpperCase(),
    className: classes.join(" "),
    classList: mkClassList(classes),
    children: [],
    parentElement: null,
    isConnected: true,
    disabled: false,
    textContent: "",
    innerHTML: "",
    title: "",
    dataset: {},
    style: {},
    onclick: null,
    appendChild: (c) => {
      c.parentElement = node;
      c.isConnected = true;
      node.children.push(c);
      return c;
    },
    insertBefore: (c, ref) => {
      c.parentElement = node;
      c.isConnected = true;
      const idx = node.children.indexOf(ref);
      if (idx >= 0) node.children.splice(idx, 0, c);
      else node.children.push(c);
      return c;
    },
    remove: () => {
      node.isConnected = false;
      if (node.parentElement) {
        node.parentElement.children = node.parentElement.children.filter((x) => x !== node);
        node.parentElement = null;
      }
    },
    setAttribute: () => {},
    getAttribute: () => "",
    addEventListener: (ev, fn) => {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    querySelector: (sel) => node.querySelectorAll(sel)[0] || null,
    querySelectorAll: (sel) => {
      const cls = String(sel).trim().startsWith(".") ? String(sel).trim().slice(1) : "";
      const out = [];
      const walk = (cur) => {
        for (const c of cur.children) {
          const hit = cls && (c.classList.contains(cls) || String(c.className || "").split(/\s+/).includes(cls));
          if (hit) out.push(c);
          walk(c);
        }
      };
      walk(node);
      return out;
    },
    click: () => {
      const ev = { target: node, stopPropagation: () => {}, preventDefault: () => {} };
      if (typeof node.onclick === "function") node.onclick(ev);
      for (const fn of listeners.get("click") || []) fn(ev);
    },
  };
  return node;
}

const byId = new Map();
const rootBody = mkNode("BODY");
const bootSkeleton = mkNode("DIV", "bootSkeleton", ["boot-skeleton"]);
const snapSkel = mkNode("DIV", "", ["snap-skeleton"]);
rootBody.appendChild(bootSkeleton);
rootBody.appendChild(snapSkel);
byId.set("bootSkeleton", bootSkeleton);

const scheduleBtn = mkNode("BUTTON", "scheduleBtn");
byId.set("scheduleBtn", scheduleBtn);
const toastStack = mkNode("DIV", "toastStack");
byId.set("toastStack", toastStack);
const dirWatchRulesList = mkNode("DIV", "dirWatchRulesList");
byId.set("dirWatchRulesList", dirWatchRulesList);

const createdToasts = [];
let welcomeOpened = 0;
let hideBootCalled = 0;
let refreshPanelCalls = [];
let openScheduleCalls = 0;

function FakeEventSource(url) {
  this.url = url;
  this.readyState = 1;
  this.addEventListener = (name) => { sseListeners.add(name); };
  this.close = () => {};
}

const ctx = {
  console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Promise, Error,
  setTimeout, clearTimeout,
  navigator: { language: "zh-CN", languages: ["zh-CN"] },
  EventSource: FakeEventSource,
  fetch: async (url, init) => {
    const body = init && init.body ? JSON.parse(init.body) : {};
    fetchCalls.push({ url, body });
    if (url.endsWith("/api/cmd/settings.dismiss_v2_welcome")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, data: { ok: true, last_app_version: "1.2.5", ui_v2_welcome_seen: true, should_show_v2_welcome: false } }) };
    }
    if (url.endsWith("/api/cmd/schedules.cancel_run")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, data: { ok: true, cancelled: true, matched: true, run_ids: [7], running_runs: [] } }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, data: { ok: true, items: [], cleared: 0 } }) };
  },
  $: (sel) => {
    if (String(sel).startsWith("#")) return byId.get(String(sel).slice(1)) || null;
    return null;
  },
  escapeHtml: (s) => String(s || ""),
  fmtBytes: (n) => `${n} B`,
  fmtDelta: (n) => `+${n} B`,
  restoreThemePreference: () => {},
  applyThemeButton: () => {},
  scheduleTitlebarSync: () => {},
  hideBootSkeleton: () => { hideBootCalled += 1; },
  openV2WelcomeDialog: () => { welcomeOpened += 1; },
  openScheduleDialog: () => { openScheduleCalls += 1; },
  refreshSchedulePanelState: (ev, p) => { refreshPanelCalls.push({ ev, p }); },
  toast: (msg, kind, opts) => {
    const el = mkNode("DIV", "", ["toast", `toast-${kind || "info"}`]);
    const textEl = mkNode("SPAN", "", ["toast-text"]);
    textEl.textContent = msg;
    const closeBtn = mkNode("BUTTON", "", ["toast-close"]);
    closeBtn.onclick = () => { el.remove(); };
    el.appendChild(textEl);
    el.appendChild(closeBtn);
    el._opts = opts;
    toastStack.appendChild(el);
    createdToasts.push(el);
    return el;
  },
  _dismissToast: (el) => { if (el) el.remove(); },
  document: {
    documentElement: { lang: "zh-CN", dataset: {}, style: { setProperty: () => {} } },
    body: rootBody,
    getElementById: (id) => byId.get(id) || null,
    createElement: (tag) => mkNode(tag),
    querySelector: () => null,
    querySelectorAll: (sel) => {
      if (String(sel).includes(".snap-skeleton")) {
        return rootBody.children.filter((c) => c.classList.contains("snap-skeleton") || c.classList.contains("boot-skeleton"));
      }
      return [];
    },
    addEventListener: () => {},
  },
  addEventListener: () => {},
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(load("web_shared/js/state.js"), ctx);
vm.runInContext(load("web_shared/js/backend_client.js"), ctx);
vm.runInContext(load("web_shared/js/i18n.js"), ctx);
vm.runInContext(load("web_shared/js/dirwatch.js"), ctx);
vm.runInContext(load("web_shared/js/migrate.js"), ctx);
vm.runInContext(load("web_shared/js/app.js"), ctx);

(async () => {
  // 1) 验证 SSE 事件注册与 4 个新增 HTTP 接口契约
  ctx.connectBackendEvents("http://127.0.0.1:9999");
  assert.equal(sseListeners.has("schedule-run-updated"), true, "SSE 必须监听 schedule-run-updated");
  const api = ctx.createBackendApiProxy({}, { baseUrl: "http://127.0.0.1:9999" });
  ctx.state.api = api;
  ctx.state._settings = { should_show_v2_welcome: true };

  const dRes = await api.dismiss_v2_welcome();
  assert.equal(dRes.ok, true);
  assert.equal(ctx.state._settings.should_show_v2_welcome, false, "dismiss_v2_welcome 应同步清空本地标记");
  await api.list_schedule_history(50);
  await api.clear_schedule_history();
  await api.cancel_schedule_run(7, "rule-1");

  const paths = fetchCalls.map((c) => c.url);
  assert.ok(paths.some((u) => u.endsWith("/api/cmd/settings.dismiss_v2_welcome")));
  assert.ok(paths.some((u) => u.endsWith("/api/cmd/schedules.history")));
  assert.ok(paths.some((u) => u.endsWith("/api/cmd/schedules.history_clear")));
  const cancelCall = fetchCalls.find((c) => c.url.endsWith("/api/cmd/schedules.cancel_run"));
  assert.deepEqual(cancelCall.body, { run_id: 7, task_id: "rule-1" });

  // 2) 验证启动骨架屏卸载兜底
  ctx._ensureBootSkeletonHidden();
  assert.equal(hideBootCalled, 1);
  assert.equal(bootSkeleton.isConnected, false, "#bootSkeleton 必须被卸载");
  assert.equal(snapSkel.isConnected, false, ".snap-skeleton 必须被卸载");

  // 3) 验证 1.2.5 新版欢迎弹窗仅在 v2 且 should_show_v2_welcome===true 时触发
  ctx.state._settings = { should_show_v2_welcome: true };
  ctx.document.documentElement.dataset.ui = "";
  assert.equal(ctx._maybeShowV2WelcomeDialog(), false, "经典版绝不能触发新版欢迎弹窗");
  assert.equal(welcomeOpened, 0);
  ctx.document.documentElement.dataset.ui = "v2";
  ctx.state._settings.should_show_v2_welcome = false;
  assert.equal(ctx._maybeShowV2WelcomeDialog(), false);
  ctx.state._settings.should_show_v2_welcome = true;
  assert.equal(ctx._maybeShowV2WelcomeDialog(), true);
  assert.equal(welcomeOpened, 1);

  // 4) 验证自动扫描进行中 Toast：task-started 绝不抢跑弹冲突 Toast、倒计时清旧运行 Toast、关闭 Toast 不中止后台
  const prevCancelCount = fetchCalls.filter((c) => c.url.endsWith("/api/cmd/schedules.cancel_run")).length;
  // 先到达调度器 task-started（携带 job UUID 而非规则 ID）：严禁抢跑弹 Toast 或污染 running runs
  ctx._handleScheduleBackendEvent("task-started", {
    kind: "scan",
    source: "schedule",
    task_id: "job-uuid-must-not-leak",
  });
  assert.equal(createdToasts.length, 0, "task-started 不得抢跑弹出无编号无路径的冲突 Toast");
  assert.equal(ctx.state._runningScheduleRuns.length, 0);

  ctx._handleScheduleBackendEvent("schedule-run-updated", {
    action: "scanning",
    run_id: 7,
    task_id: "rule-1",
    path: "C:\\",
    running_runs: [{ run_id: 7, task_id: "rule-1", path: "C:\\", phase: "scanning" }],
  });
  assert.equal(ctx.state._runningScheduleRuns.length, 1);
  assert.equal(scheduleBtn.classList.contains("is-running"), true);
  assert.equal(createdToasts.length, 1);
  assert.ok(refreshPanelCalls.length >= 1);

  // schedule-countdown 到达时主动收起旧运行中 Toast，防止双 Toast 冲突
  ctx._handleScheduleBackendEvent("schedule-countdown", {
    seconds: 10,
    root: "C:\\",
    run_id: 9,
    task_id: "rule-9",
  });
  assert.equal(createdToasts[0].isConnected, false, "schedule-countdown 到达时应主动收起旧运行中 Toast");

  // 恢复 run_id=7 进行中 Toast 测试交互
  ctx._handleScheduleBackendEvent("schedule-run-updated", {
    action: "scanning",
    run_id: 7,
    task_id: "rule-1",
    path: "C:\\",
    running_runs: [{ run_id: 7, task_id: "rule-1", path: "C:\\", phase: "scanning" }],
  });
  assert.equal(createdToasts.length, 2);

  // 查看进度入口
  const activeToast7 = createdToasts[1];
  const viewBtn = activeToast7.querySelector(".sched-toast-view-btn");
  assert.ok(viewBtn);
  viewBtn.click();
  assert.equal(openScheduleCalls, 1);

  // 关闭 Toast 绝不中止后台扫描
  const closeBtn = activeToast7.querySelector(".toast-close");
  closeBtn.click();
  assert.equal(ctx.state._runningScheduleRuns.length, 1, "关掉 Toast 后运行态仍应保留");
  assert.equal(fetchCalls.filter((c) => c.url.endsWith("/api/cmd/schedules.cancel_run")).length, prevCancelCount);

  // 新任务 run_id=8 弹出新 Toast，点击「停止扫描」真实调用 cancel_schedule_run（携带权威 run_id/task_id）
  ctx._handleScheduleBackendEvent("schedule-run-updated", {
    action: "scanning",
    run_id: 8,
    task_id: "rule-2",
    path: "D:\\",
    running_runs: [{ run_id: 8, task_id: "rule-2", path: "D:\\", phase: "scanning" }],
  });
  const stopBtn = createdToasts[createdToasts.length - 1].querySelector(".sched-toast-stop-btn");
  assert.ok(stopBtn);
  stopBtn.click();
  await new Promise((r) => setTimeout(r, 10));
  const cancelCallsAfterStop = fetchCalls.filter((c) => c.url.endsWith("/api/cmd/schedules.cancel_run"));
  assert.equal(cancelCallsAfterStop.length, prevCancelCount + 1);
  assert.deepEqual(cancelCallsAfterStop[cancelCallsAfterStop.length - 1].body, { run_id: 8, task_id: "rule-2" });

  // 任务完成后清空运行态与 Toast
  ctx._handleScheduleBackendEvent("schedule-run-updated", {
    action: "finished",
    run_id: 8,
    task_id: "rule-2",
    running_runs: [],
  });
  assert.equal(ctx.state._runningScheduleRuns.length, 0);
  assert.equal(scheduleBtn.classList.contains("is-running"), false);

  // 5) 验证去 AI 味共用 DOM：不再包含装饰彩点 .link-card-dot / .link-queue-dot / .panel-dot
  const cardHtml = ctx.linkCard({ link: "C:\\a", target: "D:\\a", state: "ok", files: 12, bytes: 1024, is_link: true, target_exists: true }, 0);
  assert.equal(cardHtml.includes("link-card-dot"), false, "迁移卡片不得再包含 link-card-dot 彩点");
  assert.equal(cardHtml.includes("link-card-state"), true, "迁移卡片应使用清晰的文字状态节点");
  const qHtml = ctx.queueItemHtml({ id: 1, source: "C:\\a", dest: "D:\\a", status: "pending", backupAction: "keep" }, 0);
  assert.equal(qHtml.includes("link-queue-dot"), false, "迁移队列项不得再包含 link-queue-dot 彩点");

  ctx._dwStatus = { rules: [{ id: "dw1", path: "C:\\Temp", threshold_mb: 50, enabled: true, notify: true }] };
  ctx.renderDirWatchRules();
  const hasPanelDot = dirWatchRulesList.querySelectorAll(".panel-dot").length > 0;
  assert.equal(hasPanelDot, false, "目录监控规则行不得再包含 panel-dot 彩点");

  console.log("SHARED_BRIDGE_WELCOME_SCHED_AND_DOM_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "SHARED_BRIDGE_WELCOME_SCHED_AND_DOM_OK" in proc.stdout


def test_ai_collab_pause_blocks_incoming_act_until_user_resumes():
    """用户暂停 AI 演示后，外部 AI 下发新一批命令必须被拦截返回 GUI_PAUSED_BY_USER，直到用户亲自点继续才放行。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");
const aiSrc = fs.readFileSync(path.join(root, "web_shared/js/ai_collab.js"), "utf8");

function makeClassList(initial = []) {
  const s = new Set(initial);
  return {
    add: (...xs) => xs.forEach((x) => s.add(x)),
    remove: (...xs) => xs.forEach((x) => s.delete(x)),
    toggle: (x, f) => { const on = f === undefined ? !s.has(x) : !!f; on ? s.add(x) : s.delete(x); return on; },
    contains: (x) => s.has(x),
  };
}
function mkEl(id, tag = "DIV", extra = {}) {
  const listeners = {};
  return Object.assign({
    id, tagName: tag, hidden: false, disabled: false, textContent: "", innerHTML: "",
    children: [],
    style: { setProperty() {}, removeProperty() {} },
    dataset: {}, attributes: {},
    classList: makeClassList(extra.classes || []),
    getAttribute(k) { return this.attributes[k] || ""; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    removeEventListener() {},
    appendChild(c) { this.children.push(c); return c; },
    append(...cs) { cs.forEach((c) => this.children.push(c)); },
    click() { for (const fn of (listeners.click || [])) fn({ preventDefault() {}, stopPropagation() {} }); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
    contains() { return false; },
    getBoundingClientRect() { return { left: 100, top: 100, width: 120, height: 32, right: 220, bottom: 132 }; },
    scrollIntoView() {},
    focus() {},
    isConnected: true,
  }, extra);
}

let btnClicks = 0;
const targetBtn = mkEl("demoBtn", "BUTTON", { textContent: "示例按钮" });
targetBtn.click = () => { btnClicks += 1; };

const byId = new Map([["demoBtn", targetBtn]]);
for (const aid of [
  "aiStopBar", "aiStopTitle", "aiStopText", "aiStepBadge", "aiStepProgress", "aiStepProgressFill",
  "aiPlayerControls", "aiPrevBtn", "aiPlayPauseBtn", "aiNextBtn", "aiSpeedBtn", "aiSpeedBtnLabel", "aiSpeedMenu",
  "aiStopBtn", "aiResumeBtn", "aiCloseBtn", "aiLogToggleBtn", "aiLogCountBadge", "aiLogPanel",
  "aiLogChangesOnlyBtn", "aiLogClearBtn", "aiLogCloseBtn", "aiLogBody", "aiLogRecallBtn", "aiLogRecallCount",
  "aiCursorLayer", "aiTargetHighlight", "aiCursor", "aiCursorLabel", "aiCursorMeta",
]) {
  byId.set(aid, mkEl(aid, "DIV", { hidden: true }));
}

const doc = {
  getElementById: (id) => byId.get(id) || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
  removeEventListener: () => {},
  createElement: (tag) => mkEl("", tag),
  body: mkEl("body", "BODY"),
  documentElement: {
    getAttribute: () => "light",
    setAttribute() {},
    removeAttribute() {},
    style: { setProperty() {}, removeProperty() {} },
  },
};

const ctx = {
  innerWidth: 1280, innerHeight: 800,
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1", overflowY: "visible" }),
  addEventListener: () => {}, removeEventListener: () => {},
  document: doc,
  localStorage: { getItem: () => "zh", setItem: () => {} },
  navigator: { language: "zh-CN" },
  MouseEvent: function MouseEvent(t, i) { return Object.assign({ type: t }, i); },
  Event: function Event(t, i) { return Object.assign({ type: t }, i); },
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  cancelAnimationFrame: (id) => clearTimeout(id),
  performance: { now: () => Date.now() },
  console, LANG: "zh",
  state: { api: { gui_reply: async () => ({ ok: true }), gui_event: async () => ({ ok: true }) } },
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
vm.runInContext(aiSrc, ctx);

(async () => {
  // 1) 跑第 1 批演示，在执行中点击暂停按钮，等待短 pauseGraceMs 交还控制权
  const p1 = ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "demoBtn", label: "第 1 步", wait_ms: 400 },
    { action: "click", id: "demoBtn", label: "第 2 步", wait_ms: 50 },
  ], { returnSnapshot: false, pauseGraceMs: 40 });
  await new Promise((r) => setTimeout(r, 30));
  ctx.wsmcAiUi.togglePlayPause();
  const r1 = await p1;
  assert.equal(r1.ok, false);
  assert.equal(r1.paused_by_user, true);
  assert.equal(btnClicks, 0);
  // 暂停交还后仍应保留「停止操作」按钮（不可只剩 × 导致点 × 静默解除暂停）
  assert.equal(byId.get("aiStopBtn").classList.contains("hidden"), false);
  assert.equal(byId.get("aiCloseBtn").classList.contains("hidden"), true);

  // 2) 用户仍处于暂停态，AI 强行发来新一组命令：必须直接拒绝且 0 步执行
  const rBlocked = await ctx.wsmcAiUi.executeSteps([
    { action: "click", id: "demoBtn", label: "试图绕过暂停", wait_ms: 20 },
  ], { returnSnapshot: false });
  assert.equal(rBlocked.ok, false);
  assert.equal(rBlocked.paused_by_user, true);
  assert.equal(rBlocked.code, "GUI_PAUSED_BY_USER");
  assert.equal(rBlocked.completed_steps, 0);
  assert.equal(btnClicks, 0, "暂停态下绝不可执行 AI 新命令");

  // 3) 用户亲自点击继续解除暂停后，AI 再次下发命令正常执行；
  //    并在 160ms 点击前窗口中再次触发暂停，确认真实 DOM 点击绝不逃逸
  ctx.wsmcAiUi.togglePlayPause();
  const pMidPause = ctx.wsmcAiUi.executeSteps([
    { action: "click", id: "demoBtn", label: "点击前瞬间暂停", wait_ms: 20 },
  ], { returnSnapshot: false, pauseGraceMs: 40 });
  await new Promise((r) => setTimeout(r, 20));
  ctx.wsmcAiUi.togglePlayPause();
  const rMidPause = await pMidPause;
  assert.equal(rMidPause.ok, false);
  assert.equal(rMidPause.paused_by_user, true);
  assert.equal(btnClicks, 0, "160ms 点击前窗口触发暂停后绝不可发生点击逃逸");

  ctx.wsmcAiUi.togglePlayPause();
  const rAllowed = await ctx.wsmcAiUi.executeSteps([
    { action: "click", id: "demoBtn", label: "用户继续后执行", wait_ms: 20 },
  ], { returnSnapshot: false });
  assert.equal(rAllowed.ok, true);
  assert.equal(rAllowed.completed_steps, 1);
  assert.equal(btnClicks, 1);

  console.log("AI_PAUSE_GUARD_NEW_ACT_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_PAUSE_GUARD_NEW_ACT_OK" in proc.stdout


def test_ai_collab_log_scrolls_latest_and_review_continues_seamlessly():
    """操作记录打开应默认滚动到最新条目；演示期间点开历史回看应显示「继续」按钮，新 AI 命令挂起等待并在点「继续」后无缝执行。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");
const collabSrc = fs.readFileSync(path.join(root, "web_shared/js/ai_collab.js"), "utf8");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    toggle: (x, force) => {
      if (force === undefined) {
        if (set.has(x)) { set.delete(x); return false; }
        set.add(x); return true;
      }
      if (force) set.add(x); else set.delete(x);
      return !!force;
    },
    contains: (x) => set.has(x),
  };
}

const byId = new Map();
let scrolledActiveItem = null;
function makeEl(tag, id = "", opts = {}) {
  const listeners = new Map();
  const children = [];
  const el = {
    tagName: tag.toUpperCase(),
    id,
    hidden: !!opts.hidden,
    textContent: opts.text || "",
    className: "",
    style: { setProperty() {}, removeProperty() {} },
    dataset: {},
    classList: makeClassList(opts.classes || []),
    attributes: new Map(),
    children,
    scrollTop: 0,
    clientHeight: opts.clientHeight || 0,
    offsetTop: opts.offsetTop || 0,
    offsetHeight: opts.offsetHeight || 36,
    get firstChild() { return children[0] || null; },
    get childElementCount() { return children.length; },
    setAttribute(k, v) { this.attributes.set(k, String(v)); },
    getAttribute(k) { return this.attributes.get(k) || null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener() {},
    appendChild(ch) { children.push(ch); ch.parentElement = el; return ch; },
    removeChild(ch) { const i = children.indexOf(ch); if (i >= 0) children.splice(i, 1); },
    querySelector(sel) {
      const find = (node) => {
        for (const c of node.children || []) {
          if (sel === ".ai-log-item.is-active" && c.className && c.className.includes("ai-log-item") && c.className.includes("is-active")) {
            return c;
          }
          const hit = find(c);
          if (hit) return hit;
        }
        return null;
      };
      return find(el);
    },
    querySelectorAll() { return []; },
    closest() { return null; },
    contains(other) { return other === el; },
    getBoundingClientRect() {
      return { left: 100, top: 100, right: 220, bottom: 132, width: 120, height: 32 };
    },
    scrollIntoView(arg) {
      const collectText = (node) =>
        (node.textContent || "") + (node.children || []).map(collectText).join(" ");
      scrolledActiveItem = { text: collectText(el), arg };
    },
    focus() {},
    click() {
      for (const fn of listeners.get("click") || []) fn({ preventDefault() {}, stopPropagation() {} });
    },
  };
  if (id) byId.set(id, el);
  return el;
}

const doc = {
  documentElement: {
    setAttribute() {},
    removeAttribute() {},
    style: { setProperty() {}, removeProperty() {} },
    addEventListener() {},
  },
  body: makeEl("body"),
  getElementById: (id) => byId.get(id) || null,
  createElement: (tag) => makeEl(tag),
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};

for (const id of [
  "aiStopBar", "aiStopTitle", "aiStopText", "aiContinueBtn", "aiStopBtn", "aiResumeBtn", "aiCloseBtn",
  "aiPlayerControls", "aiPrevBtn", "aiPlayPauseBtn", "aiNextBtn", "aiSpeedBtn", "aiSpeedBtnLabel",
  "aiSpeedMenu", "aiStepBadge", "aiStepProgress", "aiStepProgressFill", "aiLogToggleBtn",
  "aiLogCountBadge", "aiLogPanel", "aiLogCloseBtn", "aiLogClearBtn",
  "aiLogChangesOnlyBtn", "aiLogReplayNotice", "aiLogRecallBtn", "aiLogRecallOpenBtn",
  "aiLogRecallCount", "aiLogRecallDismissBtn", "aiCursorLayer", "aiTargetHighlight",
  "aiCursor", "aiCursorRipple", "aiCursorBubble", "aiCursorBadge", "aiCursorLabel", "aiCursorMeta",
]) {
  makeEl("div", id, { hidden: id === "aiStopBar" || id === "aiLogPanel" || id === "aiCursorLayer" || id === "aiCursor" || id === "aiTargetHighlight" || id === "aiLogRecallBtn" });
}
makeEl("div", "aiLogBody", { clientHeight: 240 });
byId.get("aiContinueBtn").classList.add("hidden");
byId.get("aiCloseBtn").classList.add("hidden");
byId.get("aiResumeBtn").classList.add("hidden");

let btnClicks = 0;
const demoBtn = makeEl("button", "demoBtn", { text: "测试按钮" });
demoBtn.addEventListener("click", () => { btnClicks += 1; });

const ctx = {
  console,
  setTimeout,
  clearTimeout,
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  cancelAnimationFrame: clearTimeout,
  document: doc,
  state: { api: {} },
  LANG: "zh",
  innerWidth: 1280,
  innerHeight: 800,
  addEventListener() {},
  removeEventListener() {},
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1", pointerEvents: "auto" }),
};
ctx.window = ctx;
ctx.globalThis = ctx;

vm.runInNewContext(i18nSrc + "\n" + collabSrc, ctx);

(async () => {
  // 1) 执行两步后打开操作记录面板，验证自动滚动到最新一条（而不是在 hidden 态提前跳过）
  const r0 = await ctx.wsmcAiUi.executeSteps([
    { action: "point", id: "demoBtn", label: "第一步", wait_ms: 10 },
    { action: "point", id: "demoBtn", label: "最新第二步", wait_ms: 10 },
  ], { returnSnapshot: false });
  assert.equal(r0.ok, true);

  scrolledActiveItem = null;
  ctx.wsmcAiUi.toggleLogPanel(true);
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(scrolledActiveItem, "打开操作记录后应触发滚动到最新条目");
  assert.ok(scrolledActiveItem.text.includes("最新第二步"), "应滚动到最新一条记录而非停在第一条");

  // 2) 用户点击第一条历史记录回看：底栏应显示「继续」按钮
  const entries = ctx.wsmcAiUi.getHistory().entries;
  assert.equal(entries.length, 2);
  ctx.wsmcAiUi.previewEntry(entries[0].id);
  assert.equal(byId.get("aiContinueBtn").classList.contains("hidden"), false, "回看历史步骤时必须显示「继续」按钮");

  // 3) 此时 AI 发来下一批命令：不得 0ms 秒杀，也不得跳过回看执行，而是温柔挂起等待
  const nextPromise = ctx.wsmcAiUi.executeSteps([
    { action: "click", id: "demoBtn", label: "回看后无缝继续", wait_ms: 15 },
  ], { returnSnapshot: false, pauseGraceMs: 600 });
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(btnClicks, 0, "用户未点继续前绝不可执行挂起中的新命令");

  // 4) 用户点击「继续」按钮：挂起的新命令应立即无缝恢复并执行完成
  byId.get("aiContinueBtn").click();
  const rNext = await nextPromise;
  assert.equal(rNext.ok, true, "点继续后挂起的 AI 命令应无缝完成");
  assert.equal(rNext.completed_steps, 1);
  assert.equal(btnClicks, 1);
  assert.equal(byId.get("aiContinueBtn").classList.contains("hidden"), true, "恢复后应隐藏「继续」按钮");

  console.log("AI_LOG_LATEST_AND_REVIEW_CONTINUE_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    env = dict(os.environ)
    env["WSMC_REPO_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "AI_LOG_LATEST_AND_REVIEW_CONTINUE_OK" in proc.stdout







