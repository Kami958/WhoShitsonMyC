"""唯一后台活跃对比会话启动同步弹窗、事件广播与技能下载地址回归测试。"""

from __future__ import annotations

import json
import os
import pathlib
import queue
import shutil
import subprocess
import urllib.request

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _make_snapshot(db_path: pathlib.Path, *, root: str, scanned_at: float, files: list[tuple[str, int]], note: str = "") -> str:
    from core.models import Entry, SnapshotMeta
    from core.snapshot import write_snapshot

    total = sum(sz for _, sz in files)
    entries = [
        Entry(id=1, parent_id=None, name="", size=total, is_dir=True, mtime=int(scanned_at), actual_size=total)
    ]
    dir_ids: dict[str, int] = {"": 1}
    dir_sizes: dict[str, int] = {"": total}
    next_id = 2
    for rel, sz in files:
        parts = rel.replace("\\", "/").strip("/").split("/")
        cur = ""
        for seg in parts[:-1]:
            nxt = f"{cur}/{seg}" if cur else seg
            dir_sizes[nxt] = dir_sizes.get(nxt, 0) + sz
            cur = nxt
    for rel, sz in files:
        parts = rel.replace("\\", "/").strip("/").split("/")
        cur = ""
        parent_id = 1
        for seg in parts[:-1]:
            nxt = f"{cur}/{seg}" if cur else seg
            if nxt not in dir_ids:
                dir_ids[nxt] = next_id
                dsz = dir_sizes.get(nxt, 0)
                entries.append(
                    Entry(
                        id=next_id,
                        parent_id=parent_id,
                        name=seg,
                        size=dsz,
                        is_dir=True,
                        mtime=int(scanned_at),
                        actual_size=dsz,
                    )
                )
                next_id += 1
            parent_id = dir_ids[nxt]
            cur = nxt
        entries.append(
            Entry(
                id=next_id,
                parent_id=parent_id,
                name=parts[-1],
                size=sz,
                is_dir=False,
                mtime=int(scanned_at),
                actual_size=sz,
            )
        )
        next_id += 1

    meta = SnapshotMeta(
        root=root,
        scanned_at=scanned_at,
        file_count=len(files),
        total_size=total,
        actual_size_recorded=True,
        actual_size_total=total,
        note=note,
    )
    write_snapshot(str(db_path), root, entries, meta)
    return str(db_path)


def _http_get_json(port: int, path: str, *, source: str = "gui") -> dict:
    from backend.server import get_local_gui_token

    headers = {"X-Wsmc-Source": source, "X-Wsmc-Lang": "zh"}
    if source in ("gui", "schedule"):
        tok = get_local_gui_token(port)
        if tok:
            headers["X-Wsmc-Token"] = tok
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        headers=headers,
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(port: int, path: str, body: dict, *, source: str = "cli") -> dict:
    from backend.server import get_local_gui_token

    raw = json.dumps(body).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Wsmc-Source": source,
        "X-Wsmc-Lang": "zh",
    }
    if source in ("gui", "schedule"):
        tok = get_local_gui_token(port)
        if tok:
            headers["X-Wsmc-Token"] = tok
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=raw,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_active_compare_metadata_and_close_event(tmp_path):
    """后台开启对比与浏览会话时，status/state-snapshot/compare-changed 应携带完整只读摘要，关闭时发 compare-closed。"""
    from backend.service import create_backend_service

    old_db = _make_snapshot(
        tmp_path / "old.db",
        root="C:\\TestRoot",
        scanned_at=1764500000.0,
        files=[("a.bin", 1024), ("sub/b.bin", 2048)],
        note="基准备份",
    )
    new_db = _make_snapshot(
        tmp_path / "new.db",
        root="C:\\TestRoot",
        scanned_at=1764600000.0,
        files=[("a.bin", 1024), ("sub/b.bin", 6144), ("sub/c.bin", 4096)],
        note="清理前状态",
    )

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "runtime.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    port = svc.start()
    sub = svc.hub.subscribe(client_kind="gui")
    try:
        # 1) CLI 打开双快照对比
        opened = _http_post_json(
            port,
            "/api/cmd/compare.open",
            {"old_path": old_db, "new_path": new_db},
            source="cli",
        )
        assert opened["ok"] is True

        # 实时广播 compare-changed 应携带摘要元数据
        ev = sub.get(timeout=2.0)
        assert ev is not None and ev.event == "compare-changed"
        assert ev.payload["source"] == "cli"
        assert ev.payload["is_browse"] is False
        assert ev.payload["root"] == "C:\\TestRoot"
        assert ev.payload["total_delta"] == 8192
        assert ev.payload["old_note"] == "基准备份"
        assert ev.payload["new_note"] == "清理前状态"
        assert ev.payload["old_total_size"] == 3072
        assert ev.payload["new_total_size"] == 11264

        # GET /api/status 返回同样完整的 active_compare
        st = _http_get_json(port, "/api/status", source="gui")
        assert st["ok"] is True
        ac = st["data"]["active_compare"]
        assert ac is not None
        assert ac["source"] == "cli"
        assert ac["is_browse"] is False
        assert ac["root"] == "C:\\TestRoot"
        assert ac["total_delta"] == 8192
        assert ac["old_scanned_at"] == pytest.approx(1764500000.0)
        assert ac["new_scanned_at"] == pytest.approx(1764600000.0)
        assert ac["old_note"] == "基准备份"
        assert ac["new_note"] == "清理前状态"
        assert os.path.normcase(ac["old_path"]) == os.path.normcase(old_db)
        assert os.path.normcase(ac["new_path"]) == os.path.normcase(new_db)

        # 新连入的 GUI 订阅首帧 state-snapshot 同样拿到 active_compare
        gui_sub = svc.hub.subscribe(client_kind="gui", initial_snapshot=svc.scheduler.get_status())
        try:
            snap_msg = gui_sub.get(timeout=2.0)
            assert snap_msg is not None and snap_msg.event == "state-snapshot"
            assert snap_msg.payload["active_compare"]["root"] == "C:\\TestRoot"
            assert snap_msg.payload["active_compare"]["total_delta"] == 8192
        finally:
            gui_sub.close()

        # 2) 切换为单快照浏览模式 -> is_browse=True
        browse = _http_post_json(
            port,
            "/api/cmd/compare.open",
            {"old_path": new_db, "new_path": new_db},
            source="gui",
        )
        assert browse["ok"] is True
        st2 = _http_get_json(port, "/api/status", source="gui")
        ac2 = st2["data"]["active_compare"]
        assert ac2["is_browse"] is True
        assert ac2["source"] == "gui"
        assert ac2["new_total_size"] == 11264

        # 清空已有队列消息，随后关闭对比会话 -> 应收到 compare-closed 且 active_compare 归零
        while True:
            try:
                sub.get(timeout=0.05)
            except queue.Empty:
                break

        closed = _http_post_json(port, "/api/cmd/compare.close", {}, source="cli")
        assert closed["ok"] is True
        close_ev = sub.get(timeout=2.0)
        assert close_ev is not None and close_ev.event == "compare-closed"
        assert close_ev.payload["source"] == "cli"

        st3 = _http_get_json(port, "/api/status", source="gui")
        assert st3["data"]["active_compare"] is None
    finally:
        sub.close()
        svc.stop()


def test_frontend_compare_sync_dialog_flow():
    """在 Node VM 中加载真实前端脚本，验证启动同步弹窗（确认/暂不同步/中途关闭）与 compare-changed 联动。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = r"""
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const repo = process.env.WSMC_REPO_ROOT;
const html = fs.readFileSync(path.join(repo, "web", "index.html"), "utf8");
for (const id of [
  "compareSyncDialog",
  "compareSyncTitle",
  "compareSyncSubtitle",
  "compareSyncCloseBtn",
  "compareSyncRoot",
  "compareSyncModeTag",
  "compareSyncDelta",
  "compareSyncOldCard",
  "compareSyncOldRole",
  "compareSyncOldLine",
  "compareSyncOldNote",
  "compareSyncNewCard",
  "compareSyncNewLine",
  "compareSyncNewNote",
  "compareSyncSkipBtn",
  "compareSyncOkBtn",
]) {
  if (!html.includes(`id="${id}"`)) {
    throw new Error(`index.html missing id=${id}`);
  }
}

function makeEl(id = "") {
  const cls = new Set();
  const listeners = new Map();
  const attrs = new Map();
  return {
    id,
    dataset: {},
    style: {},
    textContent: "",
    innerHTML: "",
    title: "",
    open: false,
    returnValue: "",
    disabled: false,
    onclick: null,
    classList: {
      add(...xs) { xs.forEach((x) => cls.add(x)); },
      remove(...xs) { xs.forEach((x) => cls.delete(x)); },
      toggle(x, force) {
        if (force === undefined) { cls.has(x) ? cls.delete(x) : cls.add(x); }
        else if (force) cls.add(x);
        else cls.delete(x);
      },
      contains(x) { return cls.has(x); },
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) || null; },
    removeAttribute(k) { attrs.delete(k); },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    removeEventListener(ev, fn) {
      const arr = listeners.get(ev) || [];
      listeners.set(ev, arr.filter((x) => x !== fn));
    },
    dispatch(ev, payload) {
      for (const fn of [...(listeners.get(ev) || [])]) fn(payload || {});
    },
    showModal() {
      this.open = true;
      if (this._onShow) this._onShow(this);
    },
    close(val) {
      if (val !== undefined) this.returnValue = String(val);
      this.open = false;
      this.dispatch("close", {});
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}

const els = new Map();
for (const id of [
  "compareSyncDialog",
  "compareSyncTitle",
  "compareSyncSubtitle",
  "compareSyncCloseBtn",
  "compareSyncRoot",
  "compareSyncModeTag",
  "compareSyncDelta",
  "compareSyncOldCard",
  "compareSyncOldRole",
  "compareSyncOldLine",
  "compareSyncOldNote",
  "compareSyncNewCard",
  "compareSyncNewLine",
  "compareSyncNewNote",
  "compareSyncSkipBtn",
  "compareSyncOkBtn",
  "safetyRiskDialog",
  "tree",
  "compareBusy",
  "emptyState",
  "compareBtn",
  "swapBtn",
  "clearPickBtn",
  "pickOld",
  "pickNew",
  "summaryBar",
]) {
  els.set(`#${id}`, makeEl(id));
}

const busListeners = new Set();
const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  Date,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Set,
  Map,
  Promise,
  HTMLDialogElement: function HTMLDialogElement() {},
  window: {
    wsmcEvents: {
      on(fn) { busListeners.add(fn); return () => busListeners.delete(fn); },
      off(fn) { busListeners.delete(fn); },
      emit(ev, p) { for (const fn of [...busListeners]) fn(ev, p); },
    },
  },
  document: {
    querySelector(sel) { return els.get(sel) || null; },
    querySelectorAll() { return []; },
    getElementById(id) { return els.get(`#${id}`) || null; },
  },
  navigator: { language: "zh-CN" },
};
sandbox.HTMLDialogElement.prototype = { closedBy: "any" };
sandbox.globalThis = sandbox;
const ctx = vm.createContext(sandbox);

for (const rel of [
  "web_shared/js/state.js",
  "web_shared/js/i18n.js",
  "web/js/util.js",
  "web/js/compare.js",
  "web/js/scan.js",
]) {
  const code = fs.readFileSync(path.join(repo, rel), "utf8");
  vm.runInContext(code, ctx, { filename: rel });
}

(async () => {
  const appState = vm.runInContext("state", ctx);
  vm.runInContext('LANG = "zh";', ctx);

  const toasts = [];
  let doCompareCalls = 0;
  let updatePickersCalls = 0;
  let renderListCalls = 0;
  let clearPendingCalls = 0;
  let closeBackendCalls = 0;
  let readInfoRequests = [];

  ctx.toast = (m) => toasts.push(String(m));
  ctx.toastWarn = (m) => toasts.push(String(m));
  ctx.updatePickers = () => { updatePickersCalls += 1; };
  ctx.renderSnapshotList = () => { renderListCalls += 1; };
  ctx.clearPendingList = () => { clearPendingCalls += 1; };
  ctx._normPath = (p) => String(p || "").replace(/\//g, "\\");
  ctx.doCompare = async () => {
    doCompareCalls += 1;
    appState.compared = true;
  };

  const activeCli = {
    old_path: "D:\\ExtSnaps\\old.db",
    new_path: "D:\\ExtSnaps\\new.db",
    source: "cli",
    is_browse: false,
    root: "C:\\",
    total_delta: 3 * 1024 * 1024 * 1024,
    old_scanned_at: 1764500000,
    new_scanned_at: 1764600000,
    old_total_size: 100 * 1024 * 1024 * 1024,
    new_total_size: 103 * 1024 * 1024 * 1024,
    old_note: "昨日基准",
    new_note: "今日当前",
  };

  appState.api = {
    get_backend_status: async () => ({ active_compare: activeCli }),
    read_snapshot_infos: async (paths) => {
      readInfoRequests.push(paths);
      return {
        items: paths.map((p) => ({
          path: p,
          root: "C:\\",
          scanned_at: p.includes("old") ? 1764500000 : 1764600000,
          total_size: 1000,
          note: p.includes("old") ? "昨日基准" : "今日当前",
        })),
      };
    },
    close_diff_session: async () => { closeBackendCalls += 1; },
  };

  const dlg = els.get("#compareSyncDialog");

  // 场景 1：点击「暂不同步」（或按 Esc 留空 returnValue）-> 不触发 doCompare、不关后台对比
  dlg._onShow = (d) => {
    if (!els.get("#compareSyncRoot").textContent.includes("C:\\")) {
      throw new Error("dialog root not populated");
    }
    if (!els.get("#compareSyncDelta").classList.contains("is-grow")) {
      throw new Error("delta grow class missing");
    }
    if (els.get("#compareSyncNewCard").classList.contains("hidden")) {
      throw new Error("new card should be visible in compare mode");
    }
    d.close("");
  };
  await ctx.checkActiveCompareAtStartup();
  if (doCompareCalls !== 0 || closeBackendCalls !== 0 || appState.compared) {
    throw new Error("skip should not compare or close backend");
  }

  // 场景 2：弹窗打开期间后台发 compare-closed -> 自动关闭弹窗并提示
  dlg._onShow = () => {
    sandbox.window.wsmcEvents.emit("compare-closed", { source: "cli" });
  };
  await ctx.checkActiveCompareAtStartup();
  if (dlg.open || doCompareCalls !== 0 || !toasts.some((m) => m.includes("已关闭"))) {
    throw new Error("compare-closed should auto-dismiss dialog");
  }

  // 场景 3：用户点击「同步到主界面」-> 自动导入外部快照、更新选择条并触发 doCompare
  dlg._onShow = (d) => d.close("sync");
  await ctx.checkActiveCompareAtStartup();
  if (doCompareCalls !== 1) throw new Error(`expected 1 doCompare call, got ${doCompareCalls}`);
  if (updatePickersCalls < 1 || renderListCalls < 1 || clearPendingCalls < 1) {
    throw new Error("expected pickers/list/pending sync");
  }
  if (readInfoRequests.length !== 1 || readInfoRequests[0].length !== 2) {
    throw new Error("expected external snapshots imported via read_snapshot_infos");
  }
  if (appState.oldPath !== activeCli.old_path || appState.newPath !== activeCli.new_path) {
    throw new Error("oldPath/newPath mismatch after sync");
  }

  // 场景 4：单快照浏览模式 -> 隐藏当前行、角色显示“快照”
  appState.compared = false;
  appState.api.get_backend_status = async () => ({
    active_compare: {
      old_path: "D:\\ExtSnaps\\new.db",
      new_path: "D:\\ExtSnaps\\new.db",
      source: "gui",
      is_browse: true,
      root: "C:\\",
      new_scanned_at: 1764600000,
      new_total_size: 103 * 1024 * 1024 * 1024,
    },
  });
  dlg._onShow = (d) => {
    if (!els.get("#compareSyncNewCard").classList.contains("hidden")) {
      throw new Error("browse mode should hide new card");
    }
    if (els.get("#compareSyncOldRole").textContent !== "快照") {
      throw new Error(`browse mode old role mismatch: ${els.get("#compareSyncOldRole").textContent}`);
    }
    d.close("skip");
  };
  await ctx.checkActiveCompareAtStartup();

  // 场景 5：运行期收到 CLI compare-changed -> 走 syncCompareFromBackend（不再依赖不存在的 renderPick）
  const prevDo = doCompareCalls;
  ctx.onPyEvent("compare-changed", {
    old_path: "D:\\ExtSnaps\\old.db",
    new_path: "D:\\ExtSnaps\\new.db",
    source: "cli",
  });
  await new Promise((r) => setTimeout(r, 30));
  if (doCompareCalls !== prevDo + 1) {
    throw new Error("compare-changed event should trigger syncCompareFromBackend");
  }

  console.log("COMPARE_SYNC_FRONTEND_OK");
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
    assert "COMPARE_SYNC_FRONTEND_OK" in proc.stdout


def test_skill_and_cli_github_download_guidance():
    """Skill 与 CLI 应给出项目 GitHub 主页与本体下载地址，且不越界规定下载方式。"""
    repo_url = "https://github.com/Kami958/WhoShitsonMyC"
    releases_url = "https://github.com/Kami958/WhoShitsonMyC/releases"

    skill_text = (REPO_ROOT / "skills" / "whoshitsonmyc" / "SKILL.md").read_text(encoding="utf-8")
    trouble_text = (
        REPO_ROOT / "skills" / "whoshitsonmyc" / "references" / "troubleshooting.md"
    ).read_text(encoding="utf-8")
    discover_text = (REPO_ROOT / "packages" / "cli" / "lib" / "discover.js").read_text(encoding="utf-8")

    # 剥离 frontmatter 后正文也必须显式包含 GitHub 主页与 Releases 地址
    body = skill_text.split("---", 2)[2]
    assert repo_url in body
    assert releases_url in body
    assert "不包含" in body and "npm" in body

    assert repo_url in trouble_text
    assert releases_url in trouble_text

    # 不越界指定“请用浏览器下载 / 仅在用户明确要求时再协助下载”
    for forbidden in ("请用户用浏览器下载", "仅在用户明确要求时再协助下载", "仅当用户明确提出希望代劳时"):
        assert forbidden not in skill_text
        assert forbidden not in trouble_text

    # CLI 找不到本体报错包含官方 Releases 下载地址
    assert releases_url in discover_text

    # 正向唯一入口原则、去人设标题、禁止绕盘硬扫/直接删文件、无管理员说明、迁移回复与清晰分流（保持正文精简）
    assert "# WhoShitsOnMyC" in skill_text
    assert "磁盘空间管家" not in skill_text
    assert "唯一磁盘工具入口" in skill_text
    assert "临时脚本" in skill_text
    assert "禁止使用 `ls`、`dir`、`du`、`find`、`Get-ChildItem`" in skill_text
    assert "Remove-Item" in skill_text and "除非用户明确许可" in skill_text
    assert "缺少管理员权限" in skill_text and "--elevate" in skill_text
    assert "wsmc migrate reply" in skill_text and "禁止擅自回复" in skill_text
    assert "BACKEND_DISCONNECTED" in skill_text
    assert "BACKEND_KILLED_BY_HOST" in skill_text
    assert "BACKEND_KILLED_BY_HOST" in trouble_text
    assert "SAFETY_RISK_TIMEOUT" in skill_text
    assert "保持当前活跃对比会话开启" in skill_text
    assert "不要轻易关闭对比会话" in skill_text
    assert "重新解压" in skill_text
    assert "30 分钟" in skill_text
    assert "powershell" not in discover_text.lower()
    assert "wsmc help diff" in skill_text
    assert "wsmc help <命令> <子命令>" in skill_text
    assert "npm install -g whoshitsonmyc" in skill_text
    assert "npx -y whoshitsonmyc" not in skill_text
    assert "wsmc config schema" in skill_text
    assert "references/gui.md" in skill_text
    assert len(skill_text.splitlines()) <= 100

    # GUI 操控手册独立存在并承载队列演示与异常处理细节
    gui_ref_path = REPO_ROOT / "skills" / "whoshitsonmyc" / "references" / "gui.md"
    assert gui_ref_path.is_file()
    gui_ref_text = gui_ref_path.read_text(encoding="utf-8")
    for token in ("wsmc gui act", "wsmc gui done", "requires_user_confirm", "GUI_INTERRUPTED"):
        assert token in gui_ref_text

    # CLI 内置帮助明确说明单快照占用浏览与 --sort size
    help_text = (REPO_ROOT / "packages" / "cli" / "lib" / "help.js").read_text(encoding="utf-8")
    assert "单快照占用浏览" in help_text
    assert "--sort size" in help_text


def test_danger_confirm_prefers_active_snapshot_size_and_marks_truncation(tmp_path):
    """高危删除确认窗应优先复用活跃对比快照精确体积；未命中时绝不现场扫盘并明示未在当前快照中。"""
    from backend import danger_confirm as dc
    from backend.service import create_backend_service
    from core import store

    scan_root = tmp_path / "root"
    target_dir = scan_root / "sub" / "big_project"
    target_dir.mkdir(parents=True)
    # 磁盘上只放 10 字节，但快照里记录 1.25 GB，可明确证明确认窗直接读快照而非重扫磁盘
    (target_dir / "tiny.txt").write_bytes(b"0123456789")

    snap_bytes = int(1.25 * 1024 * 1024 * 1024)
    old_db = _make_snapshot(
        tmp_path / "old.db",
        root=str(scan_root),
        scanned_at=1764500000.0,
        files=[("sub/big_project/tiny.txt", 1024)],
    )
    new_db = _make_snapshot(
        tmp_path / "new.db",
        root=str(scan_root),
        scanned_at=1764600000.0,
        files=[("sub/big_project/tiny.txt", snap_bytes)],
    )

    captured: list[dc.DangerConfirmRequest] = []

    def _capture_confirm(req: dc.DangerConfirmRequest) -> str:
        captured.append(req)
        return "cancelled"

    store.set_cli_auto_approve_danger(False)
    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "runtime.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
        danger_confirmer=_capture_confirm,
    )
    port = svc.start()
    try:
        opened = _http_post_json(
            port,
            "/api/cmd/compare.open",
            {"old_path": old_db, "new_path": new_db},
            source="cli",
        )
        assert opened["ok"] is True

        # 通过 CLI 请求删除该目录 -> 拦截进确认窗（用户取消，不真删）
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _http_post_json(
                port,
                "/api/cmd/compare.delete_path",
                {"root": str(scan_root), "rel_path": "sub\\BIG_PROJECT"},
                source="cli",
            )
        assert exc_info.value.code == 403
        assert len(captured) == 1
        req = captured[0]
        assert "1.25 GB" in req.subtitle
        assert "至少" not in req.subtitle
        assert any("1.25 GB" in line and "≥" not in line for line in req.items)
    finally:
        svc.stop()

    # 未命中快照的目录 -> 绝不现场扫盘，直接明示未在当前快照中（中/英双语）
    many_dir = tmp_path / "many"
    many_dir.mkdir()
    for i in range(15):
        (many_dir / f"f{i}.bin").write_bytes(b"a" * 2048)

    req_zh = dc.build_danger_confirm_request(
        "compare.delete_path",
        {"root": str(tmp_path), "rel_path": "many"},
        lang="zh",
    )
    assert "未在当前快照中" in req_zh.subtitle
    assert "30.00 KB" not in req_zh.subtitle
    assert any("未在快照" in line for line in req_zh.items)

    req_en = dc.build_danger_confirm_request(
        "compare.delete_path",
        {"root": str(tmp_path), "rel_path": "many"},
        lang="en",
    )
    assert "not in active snapshot" in req_en.subtitle
    assert any("unindexed" in line for line in req_en.items)


def test_tray_high_dpi_icon_resolution():
    """在独立子进程中验证开启高 DPI 感知后托盘按实际物理 DPI 尺寸无损加载 logo.ico。"""
    if os.name != "nt":
        pytest.skip("Windows only")

    import sys

    code = r"""
import ctypes, os
from ctypes import wintypes
from backend.tray import _enable_tray_dpi_awareness, _resolve_tray_icon_size

u = ctypes.WinDLL("user32", use_last_error=True)
g = ctypes.WinDLL("gdi32", use_last_error=True)
_enable_tray_dpi_awareness(u)
cx, cy = _resolve_tray_icon_size(u, 0)
assert cx >= 16 and cy >= 16, (cx, cy)

class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]
class BITMAP(ctypes.Structure):
    _fields_ = [
        ("bmType", ctypes.c_long),
        ("bmWidth", ctypes.c_long),
        ("bmHeight", ctypes.c_long),
        ("bmWidthBytes", ctypes.c_long),
        ("bmPlanes", wintypes.WORD),
        ("bmBitsPixel", wintypes.WORD),
        ("bmBits", ctypes.c_void_p),
    ]

u.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
u.LoadImageW.restype = wintypes.HANDLE
u.GetIconInfo.argtypes = [wintypes.HICON, ctypes.POINTER(ICONINFO)]
u.GetIconInfo.restype = wintypes.BOOL
u.DestroyIcon.argtypes = [wintypes.HICON]
g.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
g.GetObjectW.restype = ctypes.c_int
g.DeleteObject.argtypes = [wintypes.HANDLE]
h = u.LoadImageW(0, os.path.abspath("logo.ico"), 1, cx, cy, 0x10)
assert h, "LoadImageW failed"
ii = ICONINFO()
assert u.GetIconInfo(h, ctypes.byref(ii))
bm = BITMAP()
g.GetObjectW(ii.hbmColor, ctypes.sizeof(BITMAP), ctypes.byref(bm))
assert (bm.bmWidth, bm.bmHeight) == (cx, cy), ((bm.bmWidth, bm.bmHeight), (cx, cy))
g.DeleteObject(ii.hbmColor)
g.DeleteObject(ii.hbmMask)
u.DestroyIcon(h)
print(f"TRAY_HIDPI_OK {cx}x{cy}")
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "TRAY_HIDPI_OK" in proc.stdout


def test_cli_compare_session_idle_auto_close_does_not_affect_gui(tmp_path):
    """CLI 对比会话空闲超时后自动关闭，访问可续期；GUI 打开或同步接管后绝不自动关闭。"""
    import time
    from backend.service import DEFAULT_CLI_COMPARE_IDLE_TTL_S, create_backend_service

    assert DEFAULT_CLI_COMPARE_IDLE_TTL_S == 1800.0

    old_db = _make_snapshot(
        tmp_path / "old_ttl.db",
        root="C:\\TtlRoot",
        scanned_at=1764500000.0,
        files=[("a.bin", 1024), ("sub/b.bin", 2048)],
    )
    new_db = _make_snapshot(
        tmp_path / "new_ttl.db",
        root="C:\\TtlRoot",
        scanned_at=1764600000.0,
        files=[("a.bin", 1024), ("sub/b.bin", 4096)],
    )

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "runtime_ttl.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
        cli_compare_idle_ttl_s=0.18,
    )
    port = svc.start()
    sub = svc.hub.subscribe(client_kind="gui")

    def _drain_events() -> list:
        out = []
        while True:
            try:
                out.append(sub.get(timeout=0.03))
            except queue.Empty:
                return out

    try:
        # 1) CLI 打开对比会话 -> 含 auto_close_after_s；超 TTL 后自动关闭并发 compare-closed
        opened = _http_post_json(port, "/api/cmd/compare.open", {"old_path": old_db, "new_path": new_db}, source="cli")
        assert opened["ok"] is True
        st1 = _http_get_json(port, "/api/status", source="gui")
        assert st1["data"]["active_compare"] is not None
        assert "auto_close_after_s" in st1["data"]["active_compare"]

        _drain_events()
        deadline = time.monotonic() + 2.0
        close_ev = None
        while time.monotonic() < deadline:
            try:
                ev = sub.get(timeout=0.2)
            except queue.Empty:
                continue
            if ev is not None and ev.event == "compare-closed":
                close_ev = ev
                break
        assert close_ev is not None
        assert close_ev.payload["source"] == "cli"
        assert close_ev.payload["reason"] == "idle_timeout"
        st_after = _http_get_json(port, "/api/status", source="gui")
        assert st_after["data"]["active_compare"] is None

        # 2) CLI 打开后持续调用 compare.children 续期 -> 跨越多次 TTL 保持活跃，停止后再自动关闭
        _drain_events()
        opened2 = _http_post_json(port, "/api/cmd/compare.open", {"old_path": old_db, "new_path": new_db}, source="cli")
        assert opened2["ok"] is True
        for _ in range(4):
            time.sleep(0.08)
            ch = _http_post_json(port, "/api/cmd/compare.children", {"parent": "sub"}, source="cli")
            assert ch["ok"] is True
        assert _http_get_json(port, "/api/status", source="gui")["data"]["active_compare"] is not None

        _drain_events()
        deadline2 = time.monotonic() + 2.0
        close_ev2 = None
        while time.monotonic() < deadline2:
            try:
                ev = sub.get(timeout=0.2)
            except queue.Empty:
                continue
            if ev is not None and ev.event == "compare-closed":
                close_ev2 = ev
                break
        assert close_ev2 is not None and close_ev2.payload["reason"] == "idle_timeout"

        # 3) GUI 直接打开对比会话 -> 超过 2.5 倍 TTL 仍保持活跃
        opened_gui = _http_post_json(port, "/api/cmd/compare.open", {"old_path": old_db, "new_path": new_db}, source="gui")
        assert opened_gui["ok"] is True
        assert "auto_close_after_s" not in _http_get_json(port, "/api/status", source="gui")["data"]["active_compare"]
        time.sleep(0.45)
        assert _http_get_json(port, "/api/status", source="gui")["data"]["active_compare"] is not None
        _http_post_json(port, "/api/cmd/compare.close", {}, source="gui")

        # 4) CLI 打开后 GUI 同步访问 -> 撤掉空闲计时器，超过 2.5 倍 TTL 仍保持活跃
        _http_post_json(port, "/api/cmd/compare.open", {"old_path": old_db, "new_path": new_db}, source="cli")
        _http_post_json(port, "/api/cmd/compare.children", {"parent": ""}, source="gui")
        ac_synced = _http_get_json(port, "/api/status", source="gui")["data"]["active_compare"]
        assert ac_synced is not None and "auto_close_after_s" not in ac_synced
        time.sleep(0.45)
        assert _http_get_json(port, "/api/status", source="gui")["data"]["active_compare"] is not None
    finally:
        sub.close()
        svc.stop()
