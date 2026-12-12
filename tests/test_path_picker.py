"""应用内路径选择器（core.fs_browse、后端 fs 接口与前端 path_picker.js）测试。"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import urllib.request

import pytest

from core import fs_browse

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _http_post_json(port: int, path: str, body: dict) -> tuple[int, dict]:
    raw = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=raw,
        headers={"Content-Type": "application/json", "X-Wsmc-Source": "gui", "X-Wsmc-Lang": "zh"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return int(resp.status), json.loads(resp.read().decode("utf-8"))


def test_fs_browse_quick_places_and_normalize():
    raw_home = os.path.expanduser("~")
    norm = fs_browse.normalize_browse_path(f'  "{raw_home}"  ')
    assert norm == os.path.abspath(raw_home)

    if os.name == "nt":
        assert fs_browse.normalize_browse_path("c:") == "C:\\"
        assert fs_browse.normalize_browse_path("d:/Temp") == "D:\\Temp"

    places = fs_browse.list_quick_places()
    assert isinstance(places, list)
    assert len(places) >= 1
    assert all("kind" in p and "path" in p for p in places)


def test_fs_browse_list_directory_modes_filters_and_truncation(tmp_path):
    base = tmp_path / "sample"
    base.mkdir()
    (base / "zeta").mkdir()
    (base / "Alpha").mkdir()
    (base / ".hidden_dir").mkdir()
    (base / "snap_b.dbz").write_bytes(b"dbz")
    (base / "snap_a.db").write_bytes(b"db")
    (base / "readme.txt").write_text("hi", encoding="utf-8")
    (base / ".secret.dbz").write_bytes(b"sec")

    # 1) folder 模式：仅返回非隐藏目录，按名称不区分大小写排序
    res_dir = fs_browse.list_directory(str(base), mode="folder")
    assert res_dir["ok"] is True
    assert res_dir["path"] == os.path.abspath(str(base))
    assert [it["name"] for it in res_dir["items"]] == ["Alpha", "zeta"]
    assert all(it["is_dir"] is True for it in res_dir["items"])
    assert res_dir["breadcrumbs"]

    # 2) files 模式 + 扩展名过滤：包含目录 + .db/.dbz 文件，隐藏项受 show_hidden 控制
    res_files = fs_browse.list_directory(str(base), mode="files", extensions=[".db", ".dbz"])
    assert res_files["ok"] is True
    assert [it["name"] for it in res_files["items"]] == ["Alpha", "zeta", "snap_a.db", "snap_b.dbz"]

    res_all_hidden = fs_browse.list_directory(str(base), mode="files", extensions=None, show_hidden=True)
    names_all = {it["name"] for it in res_all_hidden["items"]}
    assert {".hidden_dir", ".secret.dbz", "readme.txt"}.issubset(names_all)

    # 3) 直接传入文件路径：files 模式自动跳转父目录并返回 resolved_file；folder 模式报 not_dir
    snap_path = base / "snap_a.db"
    res_file_hit = fs_browse.list_directory(str(snap_path), mode="files")
    assert res_file_hit["ok"] is True
    assert res_file_hit["path"] == os.path.abspath(str(base))
    assert res_file_hit["resolved_file"] == os.path.abspath(str(snap_path))

    res_file_in_folder_mode = fs_browse.list_directory(str(snap_path), mode="folder")
    assert res_file_in_folder_mode["ok"] is False
    assert res_file_in_folder_mode["code"] == "not_dir"

    # 4) 不存在目录
    res_missing = fs_browse.list_directory(str(base / "does_not_exist"), mode="folder")
    assert res_missing["ok"] is False
    assert res_missing["code"] == "not_found"

    # 5) 超过 limit（最低 50）时正确截断
    many_dir = base / "many"
    many_dir.mkdir()
    for idx in range(60):
        (many_dir / f"d_{idx:03d}").mkdir()
    res_trunc = fs_browse.list_directory(str(many_dir), mode="folder", limit=50)
    assert res_trunc["ok"] is True
    assert res_trunc["truncated"] is True
    assert res_trunc["total_count"] == 60
    assert len(res_trunc["items"]) == 50


def test_backend_service_fs_quick_places_and_list_dir_http(tmp_path):
    from backend.service import create_backend_service

    sub = tmp_path / "Work"
    sub.mkdir()
    (sub / "snap.dbz").write_bytes(b"z")
    (sub / "ignore.log").write_text("x", encoding="utf-8")

    svc = create_backend_service(
        port=0,
        runtime_file=str(tmp_path / "rt_fs.json"),
        enable_trigger_engine=False,
        safety_risk_confirmer=lambda _req: {"decision": "accepted", "dont_remind": False},
    )
    port = svc.start()
    try:
        st_q, body_q = _http_post_json(port, "/api/cmd/fs.quick_places", {})
        assert st_q == 200
        assert body_q["ok"] is True
        assert isinstance(body_q["data"]["places"], list)
        assert isinstance(body_q["data"]["snapshot_roots"], list)
        place_keys = {p.get("key") for p in body_q["data"]["places"]}
        assert "snapshots" not in place_keys

        st_l, body_l = _http_post_json(
            port,
            "/api/cmd/fs.list_dir",
            {"path": str(sub), "mode": "files", "extensions": [".dbz"]},
        )
        assert st_l == 200
        assert body_l["ok"] is True
        data = body_l["data"]
        assert data["ok"] is True
        assert [it["name"] for it in data["items"]] == ["snap.dbz"]
    finally:
        svc.stop()


def test_fs_browse_list_snapshot_roots_dedup_and_quick_places(tmp_path, monkeypatch):
    """验证 list_snapshot_roots 对不同收纳子文件夹中的已有快照扫描根进行大小写/斜杠去重汇总。"""
    from core import snapshots_store

    SnapshotInfo = snapshots_store.SnapshotInfo

    fake_snaps = [
        SnapshotInfo(
            path=str(tmp_path / "E" / "a.dbz"),
            root="f:/个人项目/WhoShitsonMyC/",
            scanned_at=100,
            total_size=10,
            file_count=1,
            skipped_count=0,
        ),
        SnapshotInfo(
            path=str(tmp_path / "F" / "b.dbz"),
            root="F:\\个人项目\\WhoShitsonMyC",
            scanned_at=300,
            total_size=10,
            file_count=1,
            skipped_count=0,
        ),
        SnapshotInfo(
            path=str(tmp_path / "F" / "c.dbz"),
            root="E:\\Backups",
            scanned_at=200,
            total_size=10,
            file_count=1,
            skipped_count=0,
        ),
        SnapshotInfo(
            path=str(tmp_path / "bad.dbz"),
            root="   ",
            scanned_at=50,
            total_size=0,
            file_count=0,
            skipped_count=0,
        ),
    ]
    monkeypatch.setattr(snapshots_store, "list_snapshots", lambda: fake_snaps)

    roots = fs_browse.list_snapshot_roots()
    assert len(roots) == 2
    by_path = {os.path.normcase(r["path"]): r for r in roots}
    wsmc_key = os.path.normcase(fs_browse.normalize_browse_path("F:\\个人项目\\WhoShitsonMyC"))
    bak_key = os.path.normcase(fs_browse.normalize_browse_path("E:\\Backups"))
    assert by_path[wsmc_key]["snapshot_count"] == 2
    assert by_path[wsmc_key]["last_scanned_at"] == 300
    assert by_path[bak_key]["snapshot_count"] == 1
    assert by_path[bak_key]["last_scanned_at"] == 200


def test_frontend_path_picker_interactions_ime_and_return_value():
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not installed")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");
const pickerSrc = fs.readFileSync(path.join(root, "web_shared/js/path_picker.js"), "utf8");

function mkClassList(initial = []) {
  const s = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => s.add(x)),
    remove: (...c) => c.forEach((x) => s.delete(x)),
    toggle: (x, f) => { if (f === undefined) { if (s.has(x)) s.delete(x); else s.add(x); } else if (f) s.add(x); else s.delete(x); },
    contains: (x) => s.has(x),
    _set: (v) => { s.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach((x) => s.add(x)); },
    _get: () => Array.from(s).join(" "),
  };
}

function mkEl({ id = "", tag = "DIV", type = "", classes = [] } = {}) {
  const attrs = {};
  const listeners = new Map();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    type,
    value: "",
    textContent: "",
    title: "",
    disabled: false,
    checked: false,
    hidden: false,
    open: false,
    returnValue: "",
    dataset: {},
    style: {},
    classList: mkClassList(classes),
    get className() { return el.classList._get(); },
    set className(v) { el.classList._set(v); },
    children: [],
    parentElement: null,
    appendChild(child) {
      this.children.push(child);
      child.parentElement = this;
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) this.children.splice(idx, 1);
      return child;
    },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] ?? ""; },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    dispatchEvent(ev) {
      const list = listeners.get(ev.type) || [];
      for (const fn of list) fn(ev);
      return true;
    },
    click() {
      if (el.disabled) return;
      for (const fn of listeners.get("click") || []) fn({ target: el, preventDefault() {} });
    },
    showModal() { el.open = true; },
    close(ret = "") {
      el.returnValue = String(ret);
      el.open = false;
      el.dispatchEvent({ type: "close", target: el });
    },
  };
  return el;
}

const byId = new Map();
for (const [id, tag, type] of [
  ["pathPickerDialog", "DIALOG", ""],
  ["pathPickerTitle", "H1", ""],
  ["pathPickerSubtitle", "P", ""],
  ["pathPickerCloseBtn", "BUTTON", ""],
  ["pathPickerUpBtn", "BUTTON", ""],
  ["pathPickerOpenDirBtn", "BUTTON", ""],
  ["pathPickerRefreshBtn", "BUTTON", ""],
  ["pathPickerPathInput", "INPUT", "text"],
  ["pathPickerGoBtn", "BUTTON", ""],
  ["pathPickerFilterInput", "INPUT", "search"],
  ["pathPickerCrumbs", "DIV", ""],
  ["pathPickerShortcuts", "DIV", ""],
  ["pathPickerExtSel", "SELECT", ""],
  ["pathPickerHiddenChk", "INPUT", "checkbox"],
  ["pathPickerError", "DIV", ""],
  ["pathPickerList", "DIV", ""],
  ["pathPickerNativeBtn", "BUTTON", ""],
  ["pathPickerSelection", "SPAN", ""],
  ["pathPickerCancelBtn", "BUTTON", ""],
  ["pathPickerOkBtn", "BUTTON", ""],
]) {
  byId.set(id, mkEl({ id, tag, type }));
}
byId.get("pathPickerDialog").setAttribute("closedby", "any");

const apiCalls = [];
const fsTree = {
  "c:\\users\\alice": {
    parent: "C:\\Users",
    breadcrumbs: [{ label: "C:\\", path: "C:\\" }, { label: "Users", path: "C:\\Users" }, { label: "Alice", path: "C:\\Users\\Alice" }],
    items: [
      { name: "Desktop", path: "C:\\Users\\Alice\\Desktop", is_dir: true, size: 0, mtime: 1700000000 },
      { name: "Downloads", path: "C:\\Users\\Alice\\Downloads", is_dir: true, size: 0, mtime: 1700000100 },
    ],
  },
  "c:\\users\\alice\\desktop": {
    parent: "C:\\Users\\Alice",
    breadcrumbs: [{ label: "C:\\", path: "C:\\" }, { label: "Desktop", path: "C:\\Users\\Alice\\Desktop" }],
    items: [
      { name: "SubA", path: "C:\\Users\\Alice\\Desktop\\SubA", is_dir: true, size: 0, mtime: 1700000200 },
    ],
  },
  "c:\\snapshots": {
    parent: "C:\\",
    breadcrumbs: [{ label: "C:\\", path: "C:\\" }, { label: "Snapshots", path: "C:\\Snapshots" }],
    items: [
      { name: "s1.dbz", path: "C:\\Snapshots\\s1.dbz", is_dir: false, size: 1024, mtime: 1700000300 },
      { name: "s2.db", path: "C:\\Snapshots\\s2.db", is_dir: false, size: 2048, mtime: 1700000400 },
      { name: "notes.txt", path: "C:\\Snapshots\\notes.txt", is_dir: false, size: 120, mtime: 1700000500 },
    ],
  },
};

function normKey(p) {
  return String(p || "").trim().replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
}

const doc = {
  getElementById: (id) => byId.get(id) || null,
  createElement: (tag) => mkEl({ tag }),
  querySelectorAll: () => [],
  documentElement: { setAttribute() {}, getAttribute: () => "light" },
};

const win = { document: doc };
const ctx = vm.createContext({
  window: win,
  document: doc,
  localStorage: { getItem: () => "zh", setItem() {} },
  navigator: { language: "zh-CN" },
  HTMLDialogElement: function HTMLDialogElement() {},
  console,
  Set,
  state: {
    api: {
      fs_quick_places: async () => ({
        ok: true,
        places: [{ kind: "place", key: "home", path: "C:\\Users\\Alice" }],
      }),
      fs_list_dir: async (req) => {
        apiCalls.push(req);
        const key = normKey(req.path) || "c:\\users\\alice";
        const node = fsTree[key];
        if (!node) return { ok: false, code: "not_found", error: "not_found" };
        let items = node.items.slice();
        if (req.mode === "folder") items = items.filter((x) => x.is_dir);
        else if (Array.isArray(req.extensions) && req.extensions.length) {
          items = items.filter((x) => x.is_dir || req.extensions.some((ext) => x.name.toLowerCase().endsWith(ext)));
        }
        return {
          ok: true,
          path: node.breadcrumbs[node.breadcrumbs.length - 1].path,
          parent: node.parent,
          breadcrumbs: node.breadcrumbs,
          items,
          truncated: false,
          total_count: items.length,
        };
      },
    },
  },
});
ctx.HTMLDialogElement.prototype = { closedBy: "any" };

vm.runInContext(i18nSrc, ctx);
vm.runInContext('LANG = "zh";', ctx);
vm.runInContext(pickerSrc, ctx);

(async () => {
  // 1) 目录模式：单击选中后确定
  const p1 = win.openPathPicker({ mode: "folder", initialPath: "C:\\Users\\Alice" });
  await new Promise((r) => setTimeout(r, 15));
  const dlg = byId.get("pathPickerDialog");
  assert.equal(dlg.open, true);
  const rows1 = byId.get("pathPickerList").children;
  assert.equal(rows1.length, 2);
  rows1[0].click(); // Desktop
  byId.get("pathPickerOkBtn").click();
  const res1 = await p1;
  assert.deepEqual(res1, { path: "C:\\Users\\Alice\\Desktop" });
  assert.equal(dlg.open, false);
  assert.equal(dlg.returnValue, "");

  // 2) IME 组字态下按 Enter 不得 preventDefault 也不得跳转；确认 Enter 则导航
  const p2 = win.openPathPicker({ mode: "folder", initialPath: "C:\\Users\\Alice" });
  await new Promise((r) => setTimeout(r, 15));
  const inp = byId.get("pathPickerPathInput");
  inp.value = "C:\\Users\\Alice\\Desktop";
  const callsBeforeIme = apiCalls.length;
  let preventedIme = false;
  inp.dispatchEvent({ type: "keydown", key: "Enter", isComposing: true, keyCode: 229, preventDefault: () => { preventedIme = true; } });
  assert.equal(preventedIme, false);
  assert.equal(apiCalls.length, callsBeforeIme);

  let preventedReal = false;
  inp.dispatchEvent({ type: "keydown", key: "Enter", isComposing: false, keyCode: 13, preventDefault: () => { preventedReal = true; } });
  assert.equal(preventedReal, true);
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(byId.get("pathPickerList").children[0].dataset.path, "C:\\Users\\Alice\\Desktop\\SubA");
  dlg.close("cancel"); // 模拟 Esc/关闭：returnValue 应在 close 后被清空
  const res2 = await p2;
  assert.deepEqual(res2, { path: "" });
  assert.equal(dlg.returnValue, "");

  // 3) 多选快照文件模式 + 切换全部扩展名 + nativeFallback
  const p3 = win.openPathPicker({ mode: "files", initialPath: "C:\\Snapshots", extensions: [".db", ".dbz"] });
  await new Promise((r) => setTimeout(r, 15));
  const rows3 = byId.get("pathPickerList").children;
  assert.equal(rows3.length, 2); // notes.txt 被过滤
  rows3[0].click();
  rows3[1].click();
  byId.get("pathPickerOkBtn").click();
  const res3 = await p3;
  assert.deepEqual(res3, { paths: ["C:\\Snapshots\\s1.dbz", "C:\\Snapshots\\s2.db"] });

  const p4 = win.openPathPicker({
    mode: "files",
    initialPath: "C:\\Snapshots",
    extensions: [".db", ".dbz"],
    nativeFallback: async () => ({ paths: ["C:\\Native\\custom.dbz"] }),
  });
  await new Promise((r) => setTimeout(r, 15));
  const extSel = byId.get("pathPickerExtSel");
  extSel.value = "all";
  extSel.dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(byId.get("pathPickerList").children.length, 3);
  byId.get("pathPickerNativeBtn").click();
  const res4 = await p4;
  assert.deepEqual(res4, { paths: ["C:\\Native\\custom.dbz"] });

  console.log("PATH_PICKER_FRONTEND_OK");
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
    assert "PATH_PICKER_FRONTEND_OK" in proc.stdout


def test_path_picker_mode_setting_roundtrip_and_reset(tmp_path, monkeypatch):
    """验证 path_picker_mode 的默认值、设置与非法值回退、apply_settings 持久化、重新载入及 reset 复位。"""
    from core import store

    local_app = tmp_path / "pp_local"
    local_app.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setattr(
        store.user_dirs,
        "open_current_user",
        lambda: store.user_dirs.CurrentUser(
            account="pp_tester",
            local_app_data=str(local_app),
            home_dir=str(tmp_path),
            public_dir=str(tmp_path),
        ),
    )
    monkeypatch.setattr(store, "_app_data_root", "")
    monkeypatch.setattr(store, "_storage_initialized", False)
    monkeypatch.setattr(store, "_storage_ok", False)
    monkeypatch.setattr(store, "_data_wiped", False)
    store.initialize_storage()

    assert store.get_path_picker_mode() == "builtin"
    assert store.settings_dict()["path_picker_mode"] == "builtin"

    assert store.set_path_picker_mode("native") == "native"
    assert store.get_path_picker_mode() == "native"
    assert store.set_path_picker_mode("invalid_picker") == "builtin"

    res = store.apply_settings({"path_picker_mode": "native"})
    assert res["path_picker_mode"] == "native"
    assert store.get_path_picker_mode() == "native"

    # 从磁盘重新初始化配置，确认已写入 YAML 并读回 "native"
    monkeypatch.setattr(store, "_app_data_root", "")
    monkeypatch.setattr(store, "_storage_initialized", False)
    store.initialize_storage()
    assert store.get_path_picker_mode() == "native"

    store.reset_settings_to_defaults()
    assert store.get_path_picker_mode() == "builtin"


def test_backend_client_respects_path_picker_mode_and_ai_override():
    """验证 backend_client 在 builtin / native 与 AI 协同运行期间的路径选择器分流行为。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not installed")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const src = fs.readFileSync(path.join(root, "web_shared/js/backend_client.js"), "utf8");

let builtinFolderCalls = 0;
let builtinFileCalls = 0;
let nativeFolderCalls = 0;
let nativeFileCalls = 0;
let aiActing = false;

const ctx = {
  LANG: "zh",
  t: (k) => k,
  console,
  state: { _settings: { path_picker_mode: "builtin" } },
  wsmcAiUi: { isActing: () => aiActing },
  openPathPicker: async (opts) => {
    if (opts && opts.mode === "files") {
      builtinFileCalls += 1;
      return { paths: ["builtin.dbz"] };
    }
    builtinFolderCalls += 1;
    return { path: "C:\\Builtin" };
  },
  fetch: async () => ({ json: async () => ({ ok: true, data: {} }) }),
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(src, ctx);

const api = ctx.window.createBackendApiProxy({
  choose_folder: () => {
    nativeFolderCalls += 1;
    return { path: "C:\\NativeDir" };
  },
  choose_snapshot_files: () => {
    nativeFileCalls += 1;
    return { paths: ["C:\\Native\\snap.dbz"] };
  },
});

(async () => {
  // 1) builtin：走内置选择器
  assert.deepEqual(await api.choose_folder(), { path: "C:\\Builtin" });
  assert.deepEqual(await api.choose_snapshot_files(), { paths: ["builtin.dbz"] });
  assert.equal(builtinFolderCalls, 1);
  assert.equal(builtinFileCalls, 1);
  assert.equal(nativeFolderCalls, 0);
  assert.equal(nativeFileCalls, 0);

  // 2) native + 真人操作：直接调系统原生对话框
  ctx.state._settings.path_picker_mode = "native";
  aiActing = false;
  assert.deepEqual(await api.choose_folder(), { path: "C:\\NativeDir" });
  assert.deepEqual(await api.choose_snapshot_files(), { paths: ["C:\\Native\\snap.dbz"] });
  assert.equal(nativeFolderCalls, 1);
  assert.equal(nativeFileCalls, 1);

  // 3) native + AI 协同操控中：自动强制走内置选择器防止原生阻塞
  aiActing = true;
  assert.deepEqual(await api.choose_folder(), { path: "C:\\Builtin" });
  assert.deepEqual(await api.choose_snapshot_files(), { paths: ["builtin.dbz"] });
  assert.equal(builtinFolderCalls, 2);
  assert.equal(builtinFileCalls, 2);
  assert.equal(nativeFolderCalls, 1);
  assert.equal(nativeFileCalls, 1);

  console.log("BACKEND_CLIENT_PICKER_MODE_OK");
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
    assert "BACKEND_CLIENT_PICKER_MODE_OK" in proc.stdout


def test_fs_browse_base_dir_drive_slash_remote_skip_and_reparse(tmp_path, monkeypatch):
    """验证 base_dir 相对解析、驱动器漏斜杠规范化、网络盘免阻塞跳过及重解析点识别。"""
    base = tmp_path / "broot"
    sub = base / "child"
    sib = base / "sibling"
    sub.mkdir(parents=True)
    sib.mkdir(parents=True)

    # 1) base_dir 相对路径解析（.. 与子目录）
    res_up = fs_browse.list_directory("..", base_dir=str(sub), mode="folder")
    assert res_up["ok"] is True
    assert res_up["path"] == os.path.abspath(str(base))
    assert [it["name"] for it in res_up["items"]] == ["child", "sibling"]

    if os.name == "nt":
        assert fs_browse.normalize_browse_path("c:Users") == "C:\\Users"

        # 2) _DRIVE_REMOTE 绝不触发 disk_usage / GetVolumeInformationW
        import ctypes

        used_drives = []
        monkeypatch.setattr(
            fs_browse.shutil,
            "disk_usage",
            lambda p: used_drives.append(p) or type("U", (), {"free": 100, "total": 200})(),
        )

        class _FakeFn:
            def __init__(self, fn):
                self._fn = fn
                self.argtypes = []
                self.restype = None

            def __call__(self, *args, **kwargs):
                return self._fn(*args, **kwargs)

        class _FakeK32:
            def __init__(self):
                self.GetLogicalDrives = _FakeFn(lambda: 1 << 25)
                self.GetDriveTypeW = _FakeFn(lambda _root: fs_browse._DRIVE_REMOTE)
                self.GetVolumeInformationW = _FakeFn(lambda *a, **kw: 0)

        monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: _FakeK32())
        drives = fs_browse._list_drives()
        assert len(drives) == 1
        assert drives[0]["path"] == "Z:\\"
        assert drives[0]["free_bytes"] == 0
        assert used_drives == []

    # 3) NTFS ReparsePoint 目录联接属性识别（is_symlink=False 时仍识别 is_link=True）
    class _FakeStat:
        st_size = 0
        st_mtime = 1700000000
        st_file_attributes = fs_browse._FILE_ATTRIBUTE_REPARSE_POINT

    class _FakeEntry:
        name = "FakeJunction"
        path = str(base / "FakeJunction")

        def is_symlink(self):
            return False

        def is_dir(self, follow_symlinks=True):
            return True

        def stat(self, follow_symlinks=False):
            return _FakeStat()

    class _FakeScanCtx:
        def __enter__(self):
            return iter([_FakeEntry()])

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(fs_browse.os, "scandir", lambda _p: _FakeScanCtx())
    res_junc = fs_browse.list_directory(str(base), mode="folder")
    assert res_junc["ok"] is True
    assert res_junc["items"][0]["name"] == "FakeJunction"
    assert res_junc["items"][0]["is_link"] is True


def test_frontend_path_picker_review_fixes():
    """回归覆盖 P0-1 原地更新防双击失效、P0-2 重入 close 竞态、P1-5 脏地址栏与跨目录勾选清理、Alt+Up 及去省略号。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not installed")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");
const pickerSrc = fs.readFileSync(path.join(root, "web_shared/js/path_picker.js"), "utf8");

function mkClassList(initial = []) {
  const s = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => s.add(x)),
    remove: (...c) => c.forEach((x) => s.delete(x)),
    toggle: (x, f) => { if (f === undefined) { if (s.has(x)) s.delete(x); else s.add(x); } else if (f) s.add(x); else s.delete(x); },
    contains: (x) => s.has(x),
    _set: (v) => { s.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach((x) => s.add(x)); },
    _get: () => Array.from(s).join(" "),
  };
}

function mkEl({ id = "", tag = "DIV", type = "", classes = [] } = {}) {
  const attrs = {};
  const listeners = new Map();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    type,
    value: "",
    textContent: "",
    title: "",
    disabled: false,
    checked: false,
    hidden: false,
    open: false,
    returnValue: "",
    dataset: {},
    style: {},
    classList: mkClassList(classes),
    get className() { return el.classList._get(); },
    set className(v) { el.classList._set(v); },
    children: [],
    parentElement: null,
    appendChild(child) {
      this.children.push(child);
      child.parentElement = this;
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) this.children.splice(idx, 1);
      return child;
    },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] ?? ""; },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    dispatchEvent(ev) {
      const list = listeners.get(ev.type) || [];
      for (const fn of list) fn(ev);
      return true;
    },
    click() {
      if (el.disabled) return;
      for (const fn of listeners.get("click") || []) fn({ target: el, preventDefault() {} });
    },
    showModal() { el.open = true; },
    close(ret = "") {
      el.returnValue = String(ret);
      el.open = false;
      el.dispatchEvent({ type: "close", target: el });
    },
  };
  return el;
}

const byId = new Map();
for (const [id, tag, type] of [
  ["pathPickerDialog", "DIALOG", ""],
  ["pathPickerTitle", "H1", ""],
  ["pathPickerSubtitle", "P", ""],
  ["pathPickerCloseBtn", "BUTTON", ""],
  ["pathPickerUpBtn", "BUTTON", ""],
  ["pathPickerOpenDirBtn", "BUTTON", ""],
  ["pathPickerRefreshBtn", "BUTTON", ""],
  ["pathPickerPathInput", "INPUT", "text"],
  ["pathPickerGoBtn", "BUTTON", ""],
  ["pathPickerFilterInput", "INPUT", "search"],
  ["pathPickerCrumbs", "DIV", ""],
  ["pathPickerShortcuts", "DIV", ""],
  ["pathPickerExtSel", "SELECT", ""],
  ["pathPickerHiddenChk", "INPUT", "checkbox"],
  ["pathPickerError", "DIV", ""],
  ["pathPickerList", "DIV", ""],
  ["pathPickerNativeBtn", "BUTTON", ""],
  ["pathPickerSelection", "SPAN", ""],
  ["pathPickerCancelBtn", "BUTTON", ""],
  ["pathPickerOkBtn", "BUTTON", ""],
]) {
  byId.set(id, mkEl({ id, tag, type }));
}
byId.get("pathPickerDialog").setAttribute("closedby", "any");

const baseDirs = [];
const fsTree = {
  "c:\\users\\alice": {
    parent: "C:\\Users",
    breadcrumbs: [{ label: "C:\\", path: "C:\\" }, { label: "Users", path: "C:\\Users" }, { label: "Alice", path: "C:\\Users\\Alice" }],
    items: [
      { name: "Desktop", path: "C:\\Users\\Alice\\Desktop", is_dir: true, size: 0, mtime: 1700000000 },
    ],
  },
  "c:\\users\\alice\\desktop": {
    parent: "C:\\Users\\Alice",
    breadcrumbs: [{ label: "C:\\", path: "C:\\" }, { label: "Desktop", path: "C:\\Users\\Alice\\Desktop" }],
    items: [
      { name: "Inside", path: "C:\\Users\\Alice\\Desktop\\Inside", is_dir: true, size: 0, mtime: 1700000100 },
    ],
  },
  "c:\\users": {
    parent: "C:\\",
    breadcrumbs: [{ label: "C:\\", path: "C:\\" }, { label: "Users", path: "C:\\Users" }],
    items: [
      { name: "Alice", path: "C:\\Users\\Alice", is_dir: true, size: 0, mtime: 1700000150 },
    ],
  },
  "c:\\snapshots": {
    parent: "C:\\",
    breadcrumbs: [{ label: "C:\\", path: "C:\\" }, { label: "Snapshots", path: "C:\\Snapshots" }],
    items: [
      { name: "sub", path: "C:\\Snapshots\\sub", is_dir: true, size: 0, mtime: 1700000200 },
      { name: "s1.dbz", path: "C:\\Snapshots\\s1.dbz", is_dir: false, size: 1024, mtime: 1700000300 },
    ],
  },
  "c:\\snapshots\\sub": {
    parent: "C:\\Snapshots",
    breadcrumbs: [{ label: "C:\\", path: "C:\\" }, { label: "sub", path: "C:\\Snapshots\\sub" }],
    items: [
      { name: "s2.dbz", path: "C:\\Snapshots\\sub\\s2.dbz", is_dir: false, size: 2048, mtime: 1700000400 },
    ],
  },
};

function normKey(p) {
  return String(p || "").trim().replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
}

const doc = {
  getElementById: (id) => byId.get(id) || null,
  createElement: (tag) => mkEl({ tag }),
  querySelectorAll: () => [],
  activeElement: null,
  documentElement: { setAttribute() {}, getAttribute: () => "light" },
};
const win = { document: doc };
const ctx = vm.createContext({
  window: win,
  document: doc,
  localStorage: { getItem: () => "zh", setItem() {} },
  navigator: { language: "zh-CN" },
  HTMLDialogElement: function HTMLDialogElement() {},
  console,
  Set,
  Map,
  state: {
    api: {
      fs_quick_places: async () => ({
        ok: true,
        places: [{ kind: "place", key: "home", path: "C:\\Users\\Alice" }],
      }),
      fs_list_dir: async (req) => {
        baseDirs.push(req.base_dir || "");
        const k = normKey(req.path) || "c:\\users\\alice";
        if (k === "c:\\other\\picked.dbz") {
          return {
            ok: true,
            path: "C:\\Other",
            parent: "C:\\",
            breadcrumbs: [{ label: "C:\\", path: "C:\\" }],
            items: [{ name: "picked.dbz", path: "C:\\Other\\picked.dbz", is_dir: false, size: 512, mtime: 1700000500 }],
            resolved_file: "C:\\Other\\picked.dbz",
            truncated: false,
            total_count: 1,
          };
        }
        const node = fsTree[k];
        if (!node) return { ok: false, code: "not_found", error: "目录不存在" };
        let items = node.items.slice();
        if (req.mode === "folder") items = items.filter((x) => x.is_dir);
        return {
          ok: true,
          path: node.breadcrumbs[node.breadcrumbs.length - 1].path,
          parent: node.parent,
          breadcrumbs: node.breadcrumbs,
          items,
          truncated: false,
          total_count: items.length,
        };
      },
    },
  },
});
ctx.HTMLDialogElement.prototype = { closedBy: "any" };

vm.runInContext(i18nSrc, ctx);
vm.runInContext('LANG = "zh";', ctx);
vm.runInContext(pickerSrc, ctx);

(async () => {
  // 0) 验证按钮文案无多余省略号且自定义扩展名渲染正确
  const i18nDict = vm.runInContext("I18N", ctx);
  assert.equal(i18nDict.zh.pathPickerUseNative, "系统对话框");
  assert.equal(i18nDict.en.pathPickerUseNative, "System dialog");

  // 1) 单页原地展开 + 防 detail=2 惯性双击误折叠 + Alt+Up 返回上级
  const p1 = win.openPathPicker({ mode: "folder", initialPath: "C:\\Users\\Alice" });
  await new Promise((r) => setTimeout(r, 20));
  const list = byId.get("pathPickerList");
  list.children[0].click(); // 单击 Desktop：选中并原地展开
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(list.children.length, 2); // Desktop + 原地展开的 Inside
  assert.equal(list.children[0].classList.contains("is-expanded"), true);
  assert.equal(list.children[0].classList.contains("is-selected"), true);
  assert.equal(list.children[1].dataset.path, "C:\\Users\\Alice\\Desktop\\Inside");
  assert.equal(list.children[1].style.paddingLeft, "30px");

  // 惯性双击第 2 下到达已展开节点，不误折叠且页面不跳走
  list.children[0].dispatchEvent({ type: "click", detail: 2, target: list.children[0], preventDefault() {} });
  assert.equal(list.children.length, 2);
  assert.equal(byId.get("pathPickerPathInput").value, "C:\\Users\\Alice\\Desktop");

  // P1-5: 地址栏输入无效路径报错后，再单击有效行应清除脏地址栏并正常选择该目录
  byId.get("pathPickerPathInput").value = "C:\\BadPath";
  byId.get("pathPickerGoBtn").click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(byId.get("pathPickerError").classList.contains("hidden"), false);
  list.children[1].click(); // 单击展开后的子目录 Inside
  assert.equal(byId.get("pathPickerPathInput").value, "C:\\Users\\Alice\\Desktop\\Inside");
  byId.get("pathPickerOkBtn").click();
  assert.deepEqual(await p1, { path: "C:\\Users\\Alice\\Desktop\\Inside" });

  // 验证 Alt+ArrowUp 返回上级目录（dir 视图）
  const pAlt = win.openPathPicker({ mode: "folder", initialPath: "C:\\Users\\Alice" });
  await new Promise((r) => setTimeout(r, 20));
  byId.get("pathPickerDialog").dispatchEvent({ type: "keydown", key: "ArrowUp", altKey: true, preventDefault() {} });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(byId.get("pathPickerPathInput").value, "C:\\Users");
  byId.get("pathPickerCloseBtn").click();
  assert.deepEqual(await pAlt, { path: "" });

  // 2) P0-2: 重复调用 openPathPicker 时即使收到延迟的旧 close 事件，新会话也不会被取消
  const pOld = win.openPathPicker({ mode: "folder", initialPath: "C:\\Users\\Alice" });
  const pNew = win.openPathPicker({ mode: "files", initialPath: "C:\\Snapshots", extensions: [".json"] });
  assert.deepEqual(await pOld, { path: "" });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(byId.get("pathPickerExtSel").children[0].textContent, "匹配文件 (.json)");

  // 模拟滞后到达的旧 close（弹窗处于打开态 dlg.open === true）
  byId.get("pathPickerDialog").dispatchEvent({ type: "close" });

  // 3) P0-1 & P1-5: files 模式原地勾选 + 单击目录原地展开支持跨层级勾选 + 切换视图清理旧勾选 + 粘贴路径优先返回
  const snapFileRow = byId.get("pathPickerList").children[1];
  snapFileRow.click();
  assert.strictEqual(byId.get("pathPickerList").children[1], snapFileRow);
  assert.equal(snapFileRow.classList.contains("is-selected"), true);

  // 单击 sub 原地展开出 s2.dbz，保留同一列表并保持 s1.dbz 勾选
  byId.get("pathPickerList").children[0].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(byId.get("pathPickerList").children.length, 3);
  assert.equal(byId.get("pathPickerList").children[1].dataset.path, "C:\\Snapshots\\sub\\s2.dbz");
  byId.get("pathPickerList").children[1].click(); // 跨目录加选 s2.dbz
  assert.equal(byId.get("pathPickerSelection").textContent, "已选择 2 个文件");

  // 切换到其他目录浏览时自动清理先前目录勾选
  byId.get("pathPickerPathInput").value = "C:\\Users\\Alice";
  byId.get("pathPickerGoBtn").click();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(byId.get("pathPickerSelection").textContent, "");

  // 粘贴 C:\Other\picked.dbz 点确定 -> 优先确认地址栏文件
  byId.get("pathPickerPathInput").value = "C:\\Other\\picked.dbz";
  byId.get("pathPickerOkBtn").click();
  const resNew = await pNew;
  assert.deepEqual(resNew, { paths: ["C:\\Other\\picked.dbz"] });
  assert.ok(baseDirs.includes("C:\\Snapshots"));

  console.log("PATH_PICKER_REVIEW_FIXES_OK");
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
    assert "PATH_PICKER_REVIEW_FIXES_OK" in proc.stdout


def test_frontend_path_picker_snapshot_prefix_tree_and_inplace_expand():
    """验证快照视图禁止叶节点展开磁盘子目录、移除大小列并支持名称/修改时间表头排序。"""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not installed")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.env.WSMC_REPO_ROOT;
const i18nSrc = fs.readFileSync(path.join(root, "web_shared/js/i18n.js"), "utf8");
const pickerSrc = fs.readFileSync(path.join(root, "web_shared/js/path_picker.js"), "utf8");

function mkClassList(initial = []) {
  const s = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => s.add(x)),
    remove: (...c) => c.forEach((x) => s.delete(x)),
    toggle: (x, f) => { if (f === undefined) { if (s.has(x)) s.delete(x); else s.add(x); } else if (f) s.add(x); else s.delete(x); },
    contains: (x) => s.has(x),
    _set: (v) => { s.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach((x) => s.add(x)); },
    _get: () => Array.from(s).join(" "),
  };
}

let docActive = null;
function mkEl({ id = "", tag = "DIV", type = "", classes = [] } = {}) {
  const attrs = {};
  const listeners = new Map();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    type,
    value: "",
    textContent: "",
    title: "",
    disabled: false,
    checked: false,
    hidden: false,
    open: false,
    returnValue: "",
    dataset: {},
    style: {},
    classList: mkClassList(classes),
    get className() { return el.classList._get(); },
    set className(v) { el.classList._set(v); },
    children: [],
    parentElement: null,
    appendChild(child) {
      this.children.push(child);
      child.parentElement = this;
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) this.children.splice(idx, 1);
      return child;
    },
    get firstChild() { return this.children[0] || null; },
    querySelector(sel) {
      if (sel && sel.startsWith(".")) {
        const cls = sel.slice(1);
        return this.children.find((ch) => ch.classList && ch.classList.contains(cls)) || null;
      }
      return null;
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] ?? ""; },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    dispatchEvent(ev) {
      const list = listeners.get(ev.type) || [];
      for (const fn of list) fn(ev);
      return true;
    },
    focus() { docActive = el; },
    click() {
      if (el.disabled) return;
      for (const fn of listeners.get("click") || []) fn({ target: el, detail: 1, preventDefault() {} });
    },
    showModal() { el.open = true; },
    close(ret = "") {
      el.returnValue = String(ret);
      el.open = false;
      el.dispatchEvent({ type: "close", target: el });
    },
  };
  return el;
}

const byId = new Map();
for (const [id, tag, type] of [
  ["pathPickerDialog", "DIALOG", ""],
  ["pathPickerTitle", "H1", ""],
  ["pathPickerSubtitle", "P", ""],
  ["pathPickerCloseBtn", "BUTTON", ""],
  ["pathPickerUpBtn", "BUTTON", ""],
  ["pathPickerRefreshBtn", "BUTTON", ""],
  ["pathPickerPathInput", "INPUT", "text"],
  ["pathPickerGoBtn", "BUTTON", ""],
  ["pathPickerFilterInput", "INPUT", "search"],
  ["pathPickerCrumbs", "DIV", ""],
  ["pathPickerShortcuts", "DIV", ""],
  ["pathPickerExtSel", "SELECT", ""],
  ["pathPickerHiddenChk", "INPUT", "checkbox"],
  ["pathPickerSortNameBtn", "BUTTON", ""],
  ["pathPickerSortTimeBtn", "BUTTON", ""],
  ["pathPickerError", "DIV", ""],
  ["pathPickerList", "DIV", ""],
  ["pathPickerNativeBtn", "BUTTON", ""],
  ["pathPickerSelection", "SPAN", ""],
  ["pathPickerCancelBtn", "BUTTON", ""],
  ["pathPickerOkBtn", "BUTTON", ""],
]) {
  byId.set(id, mkEl({ id, tag, type }));
}
byId.get("pathPickerDialog").setAttribute("closedby", "any");
const nameInd = mkEl({ tag: "SPAN", classes: ["pp-sort-ind"] });
byId.get("pathPickerSortNameBtn").appendChild(nameInd);
const timeInd = mkEl({ tag: "SPAN", classes: ["pp-sort-ind"] });
byId.get("pathPickerSortTimeBtn").appendChild(timeInd);

const diskTree = {
  "f:\\": {
    parent: "",
    breadcrumbs: [{ label: "F:\\", path: "F:\\" }],
    items: [
      { name: "个人项目", path: "F:\\个人项目", is_dir: true, size: 0, mtime: 1700000100 },
    ],
  },
  "c:\\": {
    parent: "",
    breadcrumbs: [{ label: "C:\\", path: "C:\\" }],
    items: [
      { name: "Windows", path: "C:\\Windows", is_dir: true, size: 0, mtime: 1700000100 },
      { name: "Users", path: "C:\\Users", is_dir: true, size: 0, mtime: 1700000200 },
    ],
  },
  "f:\\个人项目": {
    parent: "F:\\",
    breadcrumbs: [{ label: "F:\\", path: "F:\\" }, { label: "个人项目", path: "F:\\个人项目" }],
    items: [
      { name: "DemoTool", path: "F:\\个人项目\\DemoTool", is_dir: true, size: 0, mtime: 1700000100 },
      { name: "NewRepo", path: "F:\\个人项目\\NewRepo", is_dir: true, size: 0, mtime: 1700000500 },
      { name: "WhoShitsonMyC", path: "F:\\个人项目\\WhoShitsonMyC", is_dir: true, size: 0, mtime: 1700000300 },
    ],
  },
  "f:\\个人项目\\whoshitsonmyc": {
    parent: "F:\\个人项目",
    breadcrumbs: [{ label: "F:\\", path: "F:\\" }, { label: "WhoShitsonMyC", path: "F:\\个人项目\\WhoShitsonMyC" }],
    items: [
      { name: "core", path: "F:\\个人项目\\WhoShitsonMyC\\core", is_dir: true, size: 0, mtime: 1700000400 },
      { name: "app.py", path: "F:\\个人项目\\WhoShitsonMyC\\app.py", is_dir: false, size: 120, mtime: 1700000900 },
    ],
  },
};

function normKey(p) {
  const s = String(p || "").trim().replace(/\//g, "\\");
  if (/^[a-zA-Z]:\\*$/.test(s)) return `${s.slice(0, 2).toLowerCase()}\\`;
  return s.replace(/\\+$/, "").toLowerCase();
}

let listDirCalls = 0;
const doc = {
  getElementById: (id) => byId.get(id) || null,
  createElement: (tag) => mkEl({ tag }),
  querySelectorAll: () => [],
  get activeElement() { return docActive; },
  documentElement: { setAttribute() {}, getAttribute: () => "light" },
};
const win = { document: doc };
const ctx = vm.createContext({
  window: win,
  document: doc,
  localStorage: { getItem: () => "zh", setItem() {} },
  navigator: { language: "zh-CN" },
  HTMLDialogElement: function HTMLDialogElement() {},
  console,
  Set,
  Map,
  state: {
    snapshots: [
      { path: "D:\\Snaps\\C\\s0.dbz", root: "C:\\", scanned_at: 1700000400 },
      { path: "D:\\Snaps\\E\\s1.dbz", root: "E:\\Backups\\Daily", scanned_at: 1700000050 },
      { path: "D:\\Snaps\\F\\s2.dbz", root: "f:/个人项目/WhoShitsonMyC/", scanned_at: 1700000200 },
      { path: "D:\\Snaps\\F\\s3.dbz", root: "F:\\个人项目\\DemoTool", scanned_at: 1700000150 },
    ],
    api: {
      fs_quick_places: async () => ({
        ok: true,
        places: [
          { kind: "place", key: "desktop", path: "C:\\Users\\Alice\\Desktop" },
          { kind: "place", key: "snapshot_storage", path: "D:\\Snaps" },
          { kind: "drive", key: "drive", path: "F:\\", free_bytes: 1024 },
        ],
        snapshot_roots: [
          { path: "C:\\", snapshot_count: 3, last_scanned_at: 1700000400 },
          { path: "F:\\个人项目\\WhoShitsonMyC", snapshot_count: 2, last_scanned_at: 1700000300 },
        ],
      }),
      fs_list_dir: async (req) => {
        listDirCalls++;
        const k = normKey(req.path);
        const node = diskTree[k];
        if (!node) return { ok: false, code: "not_found", error: "not_found" };
        return {
          ok: true,
          path: node.breadcrumbs[node.breadcrumbs.length - 1].path,
          parent: node.parent,
          breadcrumbs: node.breadcrumbs,
          items: node.items.slice(),
          truncated: false,
          total_count: node.items.length,
        };
      },
    },
  },
});
ctx.HTMLDialogElement.prototype = { closedBy: "any" };

vm.runInContext(i18nSrc, ctx);
vm.runInContext('LANG = "zh";', ctx);
vm.runInContext(pickerSrc, ctx);

(async () => {
  const p = win.openPathPicker({ mode: "folder" });
  await new Promise((r) => setTimeout(r, 25));

  // 1) 左侧最上方分类「快照目录」->「已扫描目录」（4 条去重扫描根）
  const sideKids = byId.get("pathPickerShortcuts").children;
  assert.equal(sideKids[0].textContent, "快照目录");
  assert.equal(sideKids[1].children[0].textContent, "已扫描目录");
  assert.equal(sideKids[1].children[1].textContent, "4");
  assert.equal(sideKids[1].classList.contains("is-active"), true);

  // 2) 默认按名称升序：C:\, E:\, F:\；列表行绝不包含 pp-row-size
  const list = byId.get("pathPickerList");
  const nameBtn = byId.get("pathPickerSortNameBtn");
  const timeBtn = byId.get("pathPickerSortTimeBtn");
  assert.equal(nameBtn.getAttribute("aria-sort"), "ascending");
  assert.equal(nameInd.textContent, "↑");
  assert.deepEqual(list.children.map((r) => r.dataset.path), ["C:\\", "E:\\", "F:\\"]);
  for (const row of list.children) {
    assert.equal(row.children.some((c) => c.classList.contains("pp-row-size")), false);
  }

  // 3) 独立单层快照根 C:\ 为不可展开叶节点（• + is-leaf-snap），左键单击仅选中、绝不调用 fs_list_dir 展开 C:\ 盘下文件夹
  const cRow = list.children[0];
  assert.equal(cRow.classList.contains("is-leaf-snap"), true);
  assert.equal(cRow.children[0].textContent, "•");
  assert.equal(cRow.getAttribute("aria-expanded"), "");
  cRow.click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(listDirCalls, 0);
  assert.equal(byId.get("pathPickerPathInput").value, "C:\\");
  assert.deepEqual(list.children.map((r) => r.dataset.path), ["C:\\", "E:\\", "F:\\"]);
  cRow.focus();
  byId.get("pathPickerDialog").dispatchEvent({ type: "keydown", key: "ArrowRight", preventDefault() {} });
  assert.equal(listDirCalls, 0);

  // 4) F:\ -> 个人项目 属于中间前缀节点（可逐层单击展开）；到达叶节点 WhoShitsonMyC 后不再渲染「展开全部」，单击亦不加载磁盘子目录
  list.children[2].click(); // 展开 F:\
  assert.equal(list.children[3].dataset.path, "F:\\个人项目");
  list.children[3].click(); // 展开 个人项目
  assert.equal(list.children[4].dataset.path, "F:\\个人项目\\DemoTool");
  assert.equal(list.children[5].dataset.path, "F:\\个人项目\\WhoShitsonMyC");
  assert.equal(list.children.some((r) => r.classList && r.classList.contains("pp-row-expand-disk")), false);
  assert.equal(list.children[5].classList.contains("is-leaf-snap"), true);
  assert.equal(list.children[5].children[0].textContent, "•");
  list.children[5].click(); // 单击叶节点仅选中
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(listDirCalls, 0);
  assert.equal(byId.get("pathPickerPathInput").value, "F:\\个人项目\\WhoShitsonMyC");

  // 5) 点击「名称」表头切换降序：顶层与已展开层级均同步重排为降序
  nameBtn.click();
  assert.equal(nameBtn.getAttribute("aria-sort"), "descending");
  assert.equal(nameInd.textContent, "↓");
  assert.deepEqual(
    list.children.map((r) => r.dataset.path),
    ["F:\\", "F:\\个人项目", "F:\\个人项目\\WhoShitsonMyC", "F:\\个人项目\\DemoTool", "E:\\", "C:\\"]
  );

  // 6) 点击「修改时间」表头默认降序（最新 C:\ 1700000400 > F:\ 1700000300 > E:\ 1700000050），再点翻升序
  timeBtn.click();
  assert.equal(timeBtn.classList.contains("is-active"), true);
  assert.equal(timeBtn.getAttribute("aria-sort"), "descending");
  assert.equal(timeInd.textContent, "↓");
  assert.equal(nameInd.textContent, "");
  assert.equal(list.children[0].dataset.path, "C:\\");
  assert.equal(list.children[1].dataset.path, "F:\\");
  assert.equal(list.children[list.children.length - 1].dataset.path, "E:\\");

  timeBtn.click();
  assert.equal(timeBtn.getAttribute("aria-sort"), "ascending");
  assert.equal(timeInd.textContent, "↑");
  assert.equal(list.children[0].dataset.path, "E:\\");
  assert.equal(list.children[list.children.length - 1].dataset.path, "C:\\");

  // 7) 筛选过滤保留祖先链并受当前排序约束，清空恢复
  const filterInp = byId.get("pathPickerFilterInput");
  filterInp.value = "WhoShits";
  filterInp.dispatchEvent({ type: "input" });
  assert.ok(list.children.some((r) => r.dataset && r.dataset.path === "F:\\个人项目\\WhoShitsonMyC"));
  assert.ok(!list.children.some((r) => r.dataset && r.dataset.path === "C:\\"));
  filterInp.value = "";
  filterInp.dispatchEvent({ type: "input" });

  // 8) 切换到普通磁盘视图（左侧 F:\ 驱动器）测试正常磁盘原地展开与文件夹始终排在文件前
  byId.get("pathPickerShortcuts").children.find((k) => k.title === "F:\\").click();
  await new Promise((r) => setTimeout(r, 20));
  list.children[0].click(); // 单击 F:\个人项目 原地展开真实磁盘子目录
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(list.children.some((r) => r.dataset && r.dataset.path === "F:\\个人项目\\NewRepo"));
  assert.equal(listDirCalls >= 2, true);

  // 点击 NewRepo 确认选择
  list.children.find((r) => r.dataset && r.dataset.path === "F:\\个人项目\\NewRepo").click();
  byId.get("pathPickerOkBtn").click();
  assert.deepEqual(await p, { path: "F:\\个人项目\\NewRepo" });

  // 9) files 模式下验证无大小列且修改时间排序时文件夹始终排在文件前
  const pFiles = win.openPathPicker({ mode: "files", initialPath: "F:\\个人项目\\WhoShitsonMyC" });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(list.children[0].dataset.isDir, "1"); // core (dir)
  assert.equal(list.children[1].dataset.isDir, "0"); // app.py (file)
  assert.equal(list.children[1].children.some((c) => c.classList.contains("pp-row-size")), false);
  timeBtn.click(); // 按时间降序：app.py (900) > core (400)，但文件夹 core 仍在前
  assert.equal(list.children[0].dataset.path, "F:\\个人项目\\WhoShitsonMyC\\core");
  assert.equal(list.children[1].dataset.path, "F:\\个人项目\\WhoShitsonMyC\\app.py");
  byId.get("pathPickerCloseBtn").click();
  assert.deepEqual(await pFiles, { paths: [] });

  console.log("PATH_PICKER_SNAPSHOT_PREFIX_OK");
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
    assert "PATH_PICKER_SNAPSHOT_PREFIX_OK" in proc.stdout
    assert "PATH_PICKER_SNAPSHOT_PREFIX_OK" in proc.stdout

